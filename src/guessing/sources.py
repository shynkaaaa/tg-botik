"""Public catalog clients. Provider credentials never appear in progress/errors."""

import hashlib
import html
import logging
import os
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

logger = logging.getLogger(__name__)


class SourceError(Exception):
    pass


def clean_name(value):
    return " ".join(html.unescape(str(value or "")).split())[:160]


def make_session(retries=3):
    session = requests.Session()
    session.headers.update({"User-Agent": "tg-botik/0.1 (film and anime quiz)"})
    retry = Retry(total=retries, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
                  respect_retry_after_header=True)
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


class JsonSource:
    def __init__(self):
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self.headers = {}
        self.last_request = 0.0

    @property
    def session(self):
        if not hasattr(self._local, "session"):
            self._local.session = make_session()
            self._local.session.headers.update(self.headers)
        return self._local.session

    def get(self, url, *, params=None, delay=0):
        with self._rate_lock:
            remaining = self.last_request + delay - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
            self.last_request = time.monotonic()
        try:
            response = self.session.get(url, params=params, timeout=(10, 35))
            if not response.ok:
                raise SourceError(f"{self.__class__.__name__}: HTTP {response.status_code}")
            return response.json()
        except (requests.RequestException, ValueError) as exc:
            raise SourceError(f"{self.__class__.__name__}: {type(exc).__name__}") from None


class ShikimoriSource(JsonSource):
    source = "shikimori"
    kind = "anime"
    base = "https://shikimori.one"

    def candidates(self, pages=30):
        for page in range(1, pages + 1):
            data = self.get(f"{self.base}/api/animes", delay=0.85, params={
                "page": page, "limit": 50, "order": "popularity", "kind": "tv,movie",
                "status": "released", "score": 6, "censored": "true",
            })
            if not isinstance(data, list) or not data:
                return
            yield from data

    def details(self, candidate, skip_franchise=None):
        external_id = candidate["id"]
        data = self.get(f"{self.base}/api/animes/{external_id}", delay=0.85)
        if skip_franchise and skip_franchise(data.get("franchise")):
            return None
        screenshots = self.get(f"{self.base}/api/animes/{external_id}/screenshots", delay=0.85)
        aliases = [data.get("name"), data.get("russian")]
        for field in ("english", "japanese", "synonyms"):
            values = data.get(field) or []
            aliases.extend(values if isinstance(values, list) else [values])
        aired = data.get("aired_on") or ""
        return {
            "kind": self.kind, "source": self.source, "external_id": external_id,
            "name": clean_name(data.get("russian") or data.get("name")),
            "aliases": [clean_name(a) for a in aliases if a],
            "franchise": data.get("franchise"),
            "year": int(aired[:4]) if aired[:4].isdigit() else None,
            "source_url": urljoin(self.base, data.get("url") or f"/animes/{external_id}"),
            "images": [urljoin(self.base, frame["original"]) for frame in screenshots
                       if frame.get("original")],
        }


class TmdbSource(JsonSource):
    source = "tmdb"
    kind = "movie"
    base = "https://api.themoviedb.org/3"

    def __init__(self, api_key=None, access_token=None):
        super().__init__()
        self.api_key = api_key
        if access_token:
            self.headers["Authorization"] = f"Bearer {access_token}"
        elif not api_key:
            raise SourceError("Для TMDB нужен TMDB_API_KEY или TMDB_ACCESS_TOKEN в .env.")

    def api(self, path, **params):
        if self.api_key and "Authorization" not in self.headers:
            params["api_key"] = self.api_key
        return self.get(f"{self.base}/{path}", params=params, delay=0.15)

    def candidates(self, pages=50):
        for page in range(1, pages + 1):
            data = self.api("discover/movie", page=page, language="ru-RU", include_adult="false",
                            sort_by="popularity.desc", **{"vote_count.gte": 200})
            movies = data.get("results", [])
            if not movies:
                return
            yield from movies

    def details(self, candidate):
        external_id = candidate["id"]
        data = self.api(f"movie/{external_id}", language="ru-RU",
                        append_to_response="images,alternative_titles",
                        include_image_language="null,en,ru")
        aliases = [data.get("title"), data.get("original_title")]
        aliases.extend(item.get("title") for item in
                       data.get("alternative_titles", {}).get("titles", [])
                       if item.get("iso_3166_1") in {"RU", "US", "GB"})
        backdrops = data.get("images", {}).get("backdrops", [])
        backdrops = sorted(backdrops, key=lambda f: f.get("vote_count", 0), reverse=True)
        images = [f"https://image.tmdb.org/t/p/w780{frame['file_path']}"
                  for frame in backdrops if frame.get("file_path")
                  and frame.get("width", 0) >= 500
                  and 1.1 <= frame.get("aspect_ratio", 0) <= 2.8]
        released = data.get("release_date") or ""
        return {
            "kind": self.kind, "source": self.source, "external_id": external_id,
            "name": clean_name(data.get("title") or data.get("original_title")),
            "aliases": [clean_name(a) for a in aliases if a],
            "year": int(released[:4]) if released[:4].isdigit() else None,
            "source_url": f"https://www.themoviedb.org/movie/{external_id}",
            "images": images,
        }


class TmdbSeriesSource(TmdbSource):
    kind = "series"

    def candidates(self, pages=100):
        for page in range(1, pages + 1):
            data = self.api(
                "discover/tv", page=page, language="ru-RU", include_adult="false",
                sort_by="popularity.desc", without_genres="16,10763,10764,10767",
                **{"vote_count.gte": 100},
            )
            shows = data.get("results", [])
            if not shows:
                return
            yield from shows

    def details(self, candidate):
        external_id = candidate["id"]
        data = self.api(f"tv/{external_id}", language="ru-RU",
                        append_to_response="alternative_titles")
        if data.get("type") not in {"Scripted", "Miniseries"} or any(
            genre.get("id") == 16 for genre in data.get("genres", [])
        ):
            return None
        aliases = [data.get("name"), data.get("original_name")]
        aliases.extend(item.get("title") for item in
                       data.get("alternative_titles", {}).get("results", [])
                       if item.get("iso_3166_1") in {"RU", "US", "GB"})
        seasons = sorted(
            (s for s in data.get("seasons", [])
             if s.get("season_number", 0) > 0 and s.get("episode_count", 0) > 0),
            key=lambda s: s["season_number"],
        )
        # Episode stills are actual scenes; posters and promotional series backdrops
        # are deliberately not used as a fallback for this category.
        images = []
        for season in seasons[:3]:
            details = self.api(f"tv/{external_id}/season/{season['season_number']}", language="ru-RU")
            images.extend(
                f"https://image.tmdb.org/t/p/w780{episode['still_path']}"
                for episode in details.get("episodes", []) if episode.get("still_path")
            )
            if len(set(images)) >= 3:
                break
        aired = data.get("first_air_date") or ""
        return {
            "kind": self.kind, "source": self.source, "external_id": external_id,
            "name": clean_name(data.get("name") or data.get("original_name")),
            "aliases": [clean_name(a) for a in aliases if a],
            "year": int(aired[:4]) if aired[:4].isdigit() else None,
            "source_url": f"https://www.themoviedb.org/tv/{external_id}",
            "images": list(dict.fromkeys(images)),
        }


def download_frames(urls, media_dir, wanted=3):
    """Spread candidates across a gallery; store content-addressed JPEG/PNG originals."""
    urls = list(dict.fromkeys(urls))
    if len(urls) < 2:
        return []
    # Try separated frames first, then remaining images when a URL is broken.
    positions = [round(i * (len(urls) - 1) / max(1, wanted - 1)) for i in range(wanted)]
    order = list(dict.fromkeys(positions + list(range(len(urls)))))[:max(12, wanted * 3)]
    media_dir = Path(media_dir)
    session = make_session(retries=1)
    images, seen = [], set()
    try:
        for index in order:
            url = urls[index]
            try:
                with session.get(url, timeout=(6, 15), stream=True) as response:
                    if not response.ok or not response.headers.get("Content-Type", "").startswith("image/"):
                        continue
                    chunks, size = [], 0
                    for chunk in response.iter_content(65536):
                        size += len(chunk)
                        if size > 8 * 1024 * 1024:
                            break
                        chunks.append(chunk)
                    else:
                        content = b"".join(chunks)
                        extension = ".jpg" if content.startswith(b"\xff\xd8\xff") else (
                            ".png" if content.startswith(b"\x89PNG\r\n\x1a\n") else None)
                        if extension is None or len(content) < 4096:
                            continue
                        digest = hashlib.sha256(content).hexdigest()
                        if digest in seen:
                            continue
                        filename = digest[:2] + "/" + digest + extension
                        path = media_dir / filename
                        path.parent.mkdir(parents=True, exist_ok=True)
                        if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                            temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".part")
                            temporary.write_bytes(content)
                            os.replace(temporary, path)
                        images.append((filename, url, digest))
                        seen.add(digest)
                        if len(images) >= wanted:
                            return images
            except requests.RequestException:
                continue
    finally:
        session.close()
    return images


def import_source(catalog, provider, target, frames_per_title=3, workers=4):
    existing = catalog.counts()[provider.kind]
    if existing >= target:
        logger.info("%s: %s/%s already available", provider.source, existing, target)
        return existing
    def prepare(candidate):
        if catalog.has_title(provider.source, candidate["id"], provider.kind):
            return None
        if provider.kind == "anime":
            data = provider.details(candidate, skip_franchise=catalog.has_franchise)
        else:
            data = provider.details(candidate)
        if data is None:
            return None
        if provider.kind == "anime" and catalog.has_franchise(data.get("franchise")):
            return None
        urls = data.pop("images")
        images = download_frames(urls, catalog.media_dir, frames_per_title)
        if len(images) < frames_per_title:
            return None
        return data, images

    failures, exhausted = 0, False
    candidates = iter(provider.candidates())
    with ThreadPoolExecutor(max_workers=workers) as executor:
        pending = {}
        try:
            while existing < target:
                while len(pending) < workers and not exhausted:
                    try:
                        candidate = next(candidates)
                    except StopIteration:
                        exhausted = True
                        break
                    if not catalog.has_title(provider.source, candidate["id"], provider.kind):
                        pending[executor.submit(prepare, candidate)] = candidate["id"]
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    external_id = pending.pop(future)
                    try:
                        result = future.result()
                    except SourceError as exc:
                        failures += 1
                        logger.warning("%s (title id %s)", exc, external_id)
                        if failures >= 10:
                            raise SourceError(f"{provider.source}: слишком много ошибок; импорт можно продолжить позже.")
                        continue
                    failures = 0
                    if result is None or existing >= target:
                        continue
                    data, images = result
                    if provider.kind == "anime" and catalog.has_franchise(data.get("franchise")):
                        continue
                    if catalog.import_title(**data, images=images):
                        existing = catalog.counts()[provider.kind]
                        logger.info("%s: %s/%s | %s | %s frames", provider.source, existing,
                                    target, data["name"], len(images))
        finally:
            for future in pending:
                future.cancel()
    return existing
