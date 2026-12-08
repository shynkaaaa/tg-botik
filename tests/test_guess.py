import asyncio
import hashlib
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from guessing.catalog import Catalog, EmptyCatalog
from guessing.game import GameError, GameService, Player, mask_title, normalize_answer
from guessing.sources import ShikimoriSource, SourceError, TmdbSeriesSource, TmdbSource, import_source


class FakeBot:
    id = 123456

    def __init__(self):
        self.photos = []
        self.messages = []
        self.edits = []
        self.fail_photo = False

    async def send_photo(self, **kwargs):
        if self.fail_photo:
            raise OSError("test transport failure")
        self.photos.append(kwargs)
        return SimpleNamespace(message_id=len(self.photos), photo=[SimpleNamespace(file_id=f"file-{len(self.photos)}")])

    async def send_message(self, chat_id, text, **kwargs):
        self.messages.append(text)

    async def edit_message_reply_markup(self, **kwargs):
        self.edits.append(kwargs)

    async def edit_message_caption(self, **kwargs):
        self.edits.append(kwargs)


class CatalogFixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.catalog = Catalog(root / "catalog.sqlite3", root / "media")

    def tearDown(self):
        self.tmp.cleanup()

    def add_title(self, number, kind="movie", name=None, aliases=(), frame_count=3):
        images = []
        for index in range(frame_count):
            content = f"{kind}-{number}-{index}".encode()
            digest = hashlib.sha256(content).hexdigest()
            filename = f"{kind}-{number}-{index}.jpg"
            (self.catalog.media_dir / filename).write_bytes(content)
            images.append((filename, "https://example.com/frame.jpg", digest))
        return self.catalog.import_title(
            kind=kind, source="fixture", external_id=number,
            name=name or f"Фильм {number}", aliases=list(aliases),
            source_url="https://example.com/title", images=images,
        )


class CatalogTests(CatalogFixture, unittest.TestCase):
    def test_only_titles_with_two_distinct_frames_are_counted(self):
        self.assertFalse(self.add_title(1, frame_count=1))
        self.assertTrue(self.add_title(2, kind="anime", frame_count=2))
        self.assertEqual(self.catalog.counts(), {"anime": 1, "movie": 0, "series": 0, "frames": 2})

    def test_movie_and_series_can_have_the_same_provider_id(self):
        self.assertTrue(self.add_title(1, kind="movie", name="Фильм"))
        self.assertTrue(self.add_title(1, kind="series", name="Сериал"))
        self.assertTrue(self.catalog.has_title("fixture", 1, "movie"))
        self.assertTrue(self.catalog.has_title("fixture", 1, "series"))
        self.assertFalse(self.catalog.has_title("fixture", 1, "anime"))
        movie = self.catalog.choose("movie", 10)
        series = self.catalog.choose("series", 10)
        self.assertNotEqual(movie.id, series.id)
        self.assertEqual(series.name, "Сериал")

    def test_legacy_migration_preserves_frames_aliases_history_scores_and_cache(self):
        self.add_title(1, name="Матрица", aliases=["The Matrix"])
        old = self.catalog.choose("movie", 10)
        self.catalog.remember(10, old.id)
        self.catalog.add_win(10, 7, "Игрок")
        self.catalog.cache_file(99, old.frames[0].id, "existing-file")
        # Reproduce the schema deployed before series existed, retaining real child rows.
        with closing(sqlite3.connect(self.catalog.database)) as db, db:
            db.execute("""
                CREATE TABLE old_titles (
                    id INTEGER PRIMARY KEY,
                    kind TEXT NOT NULL CHECK(kind IN ('anime', 'movie')),
                    source TEXT NOT NULL, external_id TEXT NOT NULL, name TEXT NOT NULL,
                    year INTEGER, franchise TEXT, source_url TEXT NOT NULL,
                    UNIQUE(source, external_id)
                )
            """)
            db.execute("""INSERT INTO old_titles
                SELECT id, kind, source, external_id, name, year, franchise, source_url FROM guess_titles""")
            db.execute("DROP TABLE guess_titles")
            db.execute("ALTER TABLE old_titles RENAME TO guess_titles")
        migrated = Catalog(self.catalog.database, self.catalog.media_dir)
        current = migrated.choose("movie", 10)
        self.assertEqual(current.id, old.id)
        self.assertEqual({f.id for f in current.frames}, {f.id for f in old.frames})
        self.assertIn("The Matrix", current.aliases)
        self.assertEqual(migrated.leaderboard(10)[0]["wins"], 1)
        self.assertEqual(migrated.cached_file(99, old.frames[0].id), "existing-file")
        with migrated.connect() as db:
            self.assertEqual(db.execute("SELECT title_id FROM guess_history").fetchone()[0], old.id)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(len(list(migrated.database.parent.glob("*.before-series-*.sqlite3"))), 1)
        # A second initialization is idempotent and does not create another backup.
        Catalog(migrated.database, migrated.media_dir)
        self.assertEqual(len(list(migrated.database.parent.glob("*.before-series-*.sqlite3"))), 1)
        self.assertTrue(self.add_title(1, kind="series", name="Новый сериал"))

    def test_excluded_title_is_not_reenabled_by_file_verification(self):
        self.add_title(1, kind="series", name="Не сериал")
        first = self.catalog.choose("series", 10)
        self.add_title(2, kind="series", name="Настоящий сериал")
        self.catalog.set_title_enabled(first.id, False)
        broken, counts = self.catalog.verify()
        self.assertEqual(broken, 0)
        self.assertEqual(counts["series"], 1)
        self.assertEqual(counts["frames"], 3)
        self.assertEqual(self.catalog.choose("series", 10).name, "Настоящий сериал")

    def test_import_requires_the_requested_number_of_downloaded_frames(self):
        provider = TmdbSeriesSource(access_token="test-secret")
        downloaded = {}
        for number, amount in [(1, 2), (2, 3)]:
            images = []
            for index in range(amount):
                content = f"candidate-{number}-{index}".encode()
                filename = f"candidate-{number}-{index}.jpg"
                (self.catalog.media_dir / filename).write_bytes(content)
                images.append((filename, "https://example.com/image.jpg", hashlib.sha256(content).hexdigest()))
            downloaded[str(number)] = images
        def details(candidate):
            number = candidate["id"]
            return {"kind": "series", "source": "tmdb", "external_id": number,
                    "name": f"Сериал {number}", "aliases": [],
                    "source_url": "https://example.com/title", "images": [str(number)]}
        with patch.object(provider, "candidates", return_value=iter([{"id": 1}, {"id": 2}])), \
                patch.object(provider, "details", side_effect=details), \
                patch("guessing.sources.download_frames", side_effect=lambda urls, *_: downloaded[urls[0]]):
            result = import_source(self.catalog, provider, target=1, frames_per_title=3, workers=1)
        self.assertEqual(result, 1)
        self.assertFalse(self.catalog.has_title("tmdb", 1, "series"))
        self.assertTrue(self.catalog.has_title("tmdb", 2, "series"))

    def test_recent_title_is_not_repeated_and_modes_are_isolated(self):
        self.add_title(1)
        self.add_title(2)
        self.add_title(3, kind="anime")
        first = self.catalog.choose("movie", 10)
        self.catalog.remember(10, first.id)
        self.assertNotEqual(self.catalog.choose("movie", 10).id, first.id)
        self.assertEqual(self.catalog.choose("anime", 10).kind, "anime")

    def test_missing_and_corrupt_files_are_detected(self):
        self.add_title(1)
        for path in self.catalog.media_dir.glob("*.jpg"):
            path.write_bytes(b"corrupt")
        broken, counts = self.catalog.verify()
        self.assertEqual(broken, 3)
        self.assertEqual(counts["movie"], 0)
        with self.assertRaises(EmptyCatalog):
            self.catalog.choose("movie", 10)

    def test_file_ids_are_scoped_to_bot(self):
        self.add_title(1)
        frame = self.catalog.choose("movie", 10).frames[0]
        self.catalog.cache_file(1, frame.id, "cached")
        self.assertEqual(self.catalog.cached_file(1, frame.id), "cached")
        self.assertIsNone(self.catalog.cached_file(2, frame.id))


class TextTests(unittest.TestCase):
    def test_normalization_preserves_title_identity(self):
        self.assertEqual(normalize_answer("Ёжик: В ТУМАНЕ!"), normalize_answer("ежик в тумане"))
        self.assertEqual(normalize_answer("ＳＴＡＲ　ＷＡＲＳ"), "starwars")
        self.assertNotEqual(normalize_answer("Дюна"), normalize_answer("Дюна 2"))

    def test_mask_preserves_words_and_punctuation(self):
        self.assertEqual(mask_title("Твоё имя", set()), "□ □ □ □ │ □ □ □")
        self.assertEqual(mask_title("А-Б 2", {0}), "А - □ │ □")

    def test_mask_has_separate_symbols_and_visible_word_boundaries(self):
        name = "Девочка-волшебница Мадока★Магика"
        revealed = {0, 7, 19}
        masked = mask_title(name, revealed)
        hidden = sum(c.isalnum() and i not in revealed for i, c in enumerate(name))
        self.assertEqual(masked.count("□"), hidden)
        self.assertNotIn("_", masked)
        self.assertIn(" │ ", masked)
        self.assertIn("★", masked)


class GameTests(CatalogFixture, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.add_title(1, name="Твоё имя", aliases=["Your Name", "Kimi no Na wa"])
        self.add_title(2, name="Унесённые призраками", aliases=["Spirited Away"])
        self.bot = FakeBot()
        self.now = 100.0
        self.game = GameService(self.catalog, clock=lambda: self.now)
        self.leader = Player(1, "Первый <игрок>")
        await self.game.start(self.bot, 10, self.leader, "movie")

    async def test_frame_gate_and_single_use(self):
        round_ = self.game.rooms[10].current
        self.now = round_.started_at + 4.999
        with self.assertRaisesRegex(GameError, "рано"):
            await self.game.act(self.bot, 10, self.leader, "frame", round_.token)
        self.now = round_.started_at + 5
        original = self.bot.photos[0]["photo"].path
        await self.game.act(self.bot, 10, self.leader, "frame", round_.token)
        self.assertEqual(len(self.bot.photos), 2)
        self.assertNotEqual(original, self.bot.photos[1]["photo"].path)
        with self.assertRaisesRegex(GameError, "уже"):
            await self.game.act(self.bot, 10, self.leader, "frame", round_.token)

    async def test_letters_gate_and_never_reveals_entire_answer(self):
        round_ = self.game.rooms[10].current
        self.now = round_.started_at + 10.999
        with self.assertRaisesRegex(GameError, "рано"):
            await self.game.act(self.bot, 10, self.leader, "letters", round_.token)
        self.now = round_.started_at + 11
        await self.game.act(self.bot, 10, self.leader, "letters", round_.token)
        self.assertTrue(round_.revealed)
        self.assertIn("□", mask_title(round_.title.name, round_.revealed))
        with self.assertRaisesRegex(GameError, "уже"):
            await self.game.act(self.bot, 10, self.leader, "letters", round_.token)

    async def test_skip_at_thirty_keeps_leader(self):
        round_ = self.game.rooms[10].current
        self.now = round_.started_at + 29.999
        with self.assertRaisesRegex(GameError, "рано"):
            await self.game.act(self.bot, 10, self.leader, "skip", round_.token)
        self.now = round_.started_at + 30
        await self.game.act(self.bot, 10, self.leader, "skip", round_.token)
        self.assertEqual(self.game.rooms[10].leader, self.leader)
        self.assertNotEqual(self.game.rooms[10].current.token, round_.token)
        self.assertEqual(self.catalog.leaderboard(10), [])

    async def test_other_user_cannot_control_round(self):
        round_ = self.game.rooms[10].current
        self.now += 60
        for action in ("frame", "letters", "skip", "stop"):
            with self.assertRaisesRegex(GameError, "только ведущему"):
                await self.game.act(self.bot, 10, Player(2, "Другой"), action, round_.token)

    async def test_winner_becomes_leader_and_old_buttons_expire(self):
        old = self.game.rooms[10].current
        winner = Player(2, "Угадавший")
        alias = old.title.aliases[-1]
        self.assertTrue(await self.game.guess(self.bot, 10, winner, alias.upper()))
        self.assertEqual(self.game.rooms[10].leader, winner)
        self.assertEqual(self.catalog.leaderboard(10)[0]["wins"], 1)
        with self.assertRaisesRegex(GameError, "прошлого"):
            await self.game.act(self.bot, 10, winner, "skip", old.token)

    async def test_simultaneous_correct_answers_award_once(self):
        name = self.game.rooms[10].current.title.name
        results = await asyncio.gather(
            self.game.guess(self.bot, 10, Player(2, "А"), name),
            self.game.guess(self.bot, 10, Player(3, "Б"), name),
        )
        self.assertEqual(sum(results), 1)
        self.assertEqual(sum(r["wins"] for r in self.catalog.leaderboard(10)), 1)

    async def test_failed_frame_hint_can_be_retried(self):
        round_ = self.game.rooms[10].current
        self.now += 5
        self.bot.fail_photo = True
        with self.assertRaises(OSError):
            await self.game.act(self.bot, 10, self.leader, "frame", round_.token)
        self.assertFalse(round_.frame_used)
        self.bot.fail_photo = False
        await self.game.act(self.bot, 10, self.leader, "frame", round_.token)
        self.assertTrue(round_.frame_used)

    async def test_failed_next_round_preserves_winner_and_score(self):
        old = self.game.rooms[10].current
        self.bot.fail_photo = True
        winner = Player(2, "Победитель")
        await self.game.guess(self.bot, 10, winner, old.title.name)
        self.assertIsNone(self.game.rooms[10].current)
        self.assertEqual(self.catalog.leaderboard(10)[0]["wins"], 1)
        self.bot.fail_photo = False
        await self.game.start(self.bot, 10, winner, "movie")
        self.assertIsNotNone(self.game.rooms[10].current)

    async def test_separate_chats_and_stop(self):
        await self.game.start(self.bot, 20, Player(4, "Другой чат"), "movie")
        await self.game.stop(self.bot, 10, self.leader)
        self.assertFalse(self.game.active(10))
        self.assertTrue(self.game.active(20))

    async def test_caption_hides_answer_and_escapes_player(self):
        caption = self.bot.photos[0]["caption"]
        self.assertNotIn(self.game.rooms[10].current.title.name, caption)
        self.assertIn("&lt;игрок&gt;", caption)

    async def test_series_mode_uses_its_own_category(self):
        self.add_title(5, kind="series", name="Во все тяжкие")
        await self.game.start(self.bot, 20, self.leader, "series")
        self.assertEqual(self.game.rooms[20].current.title.kind, "series")
        self.assertTrue(self.bot.photos[-1]["caption"].startswith("📺 Сериал"))


class SourceTests(unittest.TestCase):
    def test_existing_anime_franchise_skips_the_screenshot_request(self):
        source = ShikimoriSource()
        with patch.object(source, "get", return_value={"franchise": "naruto"}) as get:
            result = source.details({"id": 20}, skip_franchise=lambda value: value == "naruto")
        self.assertIsNone(result)
        self.assertEqual(get.call_count, 1)

    def test_series_uses_episode_stills_and_tv_alternative_titles(self):
        source = TmdbSeriesSource(access_token="test-secret")
        show = {
            "name": "Во все тяжкие", "original_name": "Breaking Bad", "first_air_date": "2008-01-20",
            "type": "Scripted", "genres": [{"id": 18}],
            "alternative_titles": {"results": [{"iso_3166_1": "RU", "title": "Альтернативное название"}]},
            "seasons": [{"season_number": 0, "episode_count": 10},
                        {"season_number": 1, "episode_count": 2},
                        {"season_number": 2, "episode_count": 3}],
            "images": {"backdrops": [{"file_path": "/promo.jpg"}]},
        }
        def response(path, **kwargs):
            if path == "tv/1396":
                return show
            if path == "tv/1396/season/1":
                return {"episodes": [{"still_path": "/scene1.jpg"}, {"still_path": None}]}
            if path == "tv/1396/season/2":
                return {"episodes": [{"still_path": "/scene2.jpg"}, {"still_path": "/scene3.jpg"}]}
            self.fail(f"Unexpected endpoint: {path}")
        with patch.object(source, "api", side_effect=response):
            result = source.details({"id": 1396})
        self.assertEqual(result["kind"], "series")
        self.assertEqual(result["year"], 2008)
        self.assertIn("Breaking Bad", result["aliases"])
        self.assertIn("Альтернативное название", result["aliases"])
        self.assertEqual(len(result["images"]), 3)
        self.assertFalse(any("promo" in image for image in result["images"]))

    def test_series_excludes_talk_reality_and_animation_before_loading_episodes(self):
        for show_type, genres in [("Talk Show", []), ("Reality", []), ("Scripted", [{"id": 16}])]:
            with self.subTest(type=show_type, genres=genres):
                source = TmdbSeriesSource(access_token="test-secret")
                with patch.object(source, "api", return_value={"type": show_type, "genres": genres}) as api:
                    self.assertIsNone(source.details({"id": 1}))
                self.assertEqual(api.call_count, 1)

    def test_tmdb_authorization_is_available_in_worker_threads(self):
        source = TmdbSource(access_token="test-secret")
        with ThreadPoolExecutor(max_workers=1) as executor:
            authorization = executor.submit(lambda: source.session.headers.get("Authorization")).result()
        self.assertEqual(authorization, "Bearer test-secret")

    def test_missing_tmdb_key_is_explicit(self):
        with self.assertRaisesRegex(SourceError, "TMDB_API_KEY"):
            TmdbSource()

    def test_tmdb_extracts_backdrops_and_russian_and_original_names(self):
        source = TmdbSource(access_token="test-secret")
        data = {
            "title": "Начало", "original_title": "Inception", "release_date": "2010-07-15",
            "images": {"backdrops": [{"file_path": "/frame.jpg", "width": 1920,
                                        "aspect_ratio": 1.78, "vote_count": 3}]},
            "alternative_titles": {"titles": [{"iso_3166_1": "US", "title": "Alternative"}]},
        }
        with patch.object(source, "api", return_value=data):
            result = source.details({"id": 27205})
        self.assertIn("Начало", result["aliases"])
        self.assertIn("Inception", result["aliases"])
        self.assertEqual(len(result["images"]), 1)
        self.assertNotIn("test-secret", repr(result))


if __name__ == "__main__":
    unittest.main()
