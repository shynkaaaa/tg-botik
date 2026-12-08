"""Download and verify the quiz catalog; safe to resume after interruption."""

import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from config.config import Config
from guessing.catalog import Catalog
from guessing.sources import ShikimoriSource, SourceError, TmdbSeriesSource, TmdbSource, import_source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--anime", type=int, default=300, help="Target number of anime (0: skip)")
    parser.add_argument("--movies", type=int, default=300, help="Target number of movies (0: skip)")
    parser.add_argument("--series", type=int, default=300, help="Target number of TV series (0: skip)")
    parser.add_argument("--frames", type=int, default=3, help="Images per title (at least 2)")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent downloads (1 to 8)")
    parser.add_argument("--verify", action="store_true", help="Verify existing files without downloading")
    args = parser.parse_args()
    if min(args.anime, args.movies, args.series) < 0 or args.frames < 2 or not 1 <= args.workers <= 8:
        parser.error("Counts must be non-negative, --frames >= 2 and 1 <= --workers <= 8.")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # Retry warnings can include a request URL containing a v3 API key.
    logging.getLogger("urllib3.connectionpool").setLevel(logging.ERROR)
    catalog = Catalog(Config.GUESS_DB_PATH, Config.GUESS_MEDIA_PATH)
    if args.verify:
        broken, counts = catalog.verify()
        print(f"Broken files: {broken}; catalog: {counts}")
        return int(broken > 0)
    failed = False
    # Anime can be downloaded even while a TMDB key is still missing.
    if args.anime:
        try:
            import_source(catalog, ShikimoriSource(), args.anime, args.frames, args.workers)
        except SourceError as exc:
            logging.error("%s", exc)
            failed = True
    if args.movies:
        try:
            import_source(catalog, TmdbSource(Config.TMDB_API_KEY, Config.TMDB_ACCESS_TOKEN),
                          args.movies, args.frames, args.workers)
        except SourceError as exc:
            logging.error("%s", exc)
            failed = True
    if args.series:
        try:
            import_source(catalog, TmdbSeriesSource(Config.TMDB_API_KEY, Config.TMDB_ACCESS_TOKEN),
                          args.series, args.frames, args.workers)
        except SourceError as exc:
            logging.error("%s", exc)
            failed = True
    broken, counts = catalog.verify()
    print(f"Catalog: {counts}; broken files: {broken}")
    complete = (counts["anime"] >= args.anime and counts["movie"] >= args.movies
                and counts["series"] >= args.series)
    return int(failed or broken > 0 or not complete)


if __name__ == "__main__":
    raise SystemExit(main())
