import asyncio
import hashlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from guessing.catalog import Catalog, EmptyCatalog
from guessing.game import GameError, GameService, Player, mask_title, normalize_answer
from guessing.sources import SourceError, TmdbSource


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
            content = f"{number}-{index}".encode()
            digest = hashlib.sha256(content).hexdigest()
            filename = f"{number}-{index}.jpg"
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
        self.assertEqual(self.catalog.counts(), {"anime": 1, "movie": 0, "frames": 2})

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
        self.assertEqual(mask_title("Твоё имя", set()), "_ _ _ _   _ _ _")
        self.assertEqual(mask_title("А-Б 2", {0}), "А - _   _")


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
        self.assertIn("_", mask_title(round_.title.name, round_.revealed))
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


class SourceTests(unittest.TestCase):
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
