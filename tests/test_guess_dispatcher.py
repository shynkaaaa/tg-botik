import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User

from commands import faceit, guess, schedule, start
from guessing.catalog import Catalog
from guessing.game import GameService
from middlewares.antispam_middleware import AntiSpamMiddleware, user_timestamps_callback
from middlewares.checkowner_middleware import CheckOwnerMiddleware


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetMe":
            return User(id=123456, is_bot=True, first_name="Quiz", username="test_bot")
        if name in {"AnswerCallbackQuery", "EditMessageReplyMarkup"}:
            return True
        return Message(
            message_id=1000 + len(self.calls), date=0,
            chat=Chat(id=method.chat_id, type="supergroup"),
            text=getattr(method, "text", None), caption=getattr(method, "caption", None),
            photo=[PhotoSize(file_id=f"file-{len(self.calls)}", file_unique_id="u", width=780, height=440)]
            if name == "SendPhoto" else None,
        )

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        yield b""


class DispatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_routers_route_game_buttons_and_keep_metro_working(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            catalog = Catalog(root / "quiz.sqlite3", root / "media")
            for number, title, kind in [
                (1, "Начало", "movie"), (2, "Матрица", "movie"),
                (3, "Тетрадь смерти", "anime"), (4, "Наруто", "anime"),
                (5, "Во все тяжкие", "series"), (6, "Шерлок", "series"),
            ]:
                images = []
                for index in range(2):
                    content = f"{number}-{index}".encode()
                    filename = f"{number}-{index}.jpg"
                    (catalog.media_dir / filename).write_bytes(content)
                    images.append((filename, "https://example.com", hashlib.sha256(content).hexdigest()))
                catalog.import_title(kind=kind, source="fixture", external_id=number,
                                     name=title, aliases=[], source_url="https://example.com", images=images)
            now = [100.0]
            game = GameService(catalog, clock=lambda: now[0])
            session = RecordingSession()
            bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
            dp = Dispatcher()
            dp.message.middleware(AntiSpamMiddleware())
            dp.callback_query.middleware(CheckOwnerMiddleware())
            dp.callback_query.middleware(AntiSpamMiddleware())
            # Same routers and order as app.py: an earlier broad callback handler
            # must not swallow a button belonging to the guessing game.
            start.register_start_handlers(dp)
            schedule.register_schedule_handlers(dp)
            faceit.register_faceit_handlers(dp)
            guess.register_guess_handlers(dp)
            chat = Chat(id=-100001, type="supergroup")
            starter = User(id=71001, is_bot=False, first_name="Starter")
            winner = User(id=71002, is_bot=False, first_name="Winner")

            update_id = 0

            async def message(text, user=starter):
                nonlocal update_id
                update_id += 1
                return await dp.feed_update(bot, Update(update_id=update_id, message=Message(
                    message_id=update_id, date=0, chat=chat, from_user=user, text=text,
                )))

            async def button(data, user=starter):
                nonlocal update_id
                update_id += 1
                return await dp.feed_update(bot, Update(update_id=update_id, callback_query=CallbackQuery(
                    id=f"callback-{update_id}", from_user=user, chat_instance="test",
                    message=Message(message_id=1000, date=0, chat=chat), data=data,
                )))

            metro_rows = [
                {"station": "Первая", "time_to": "10:00", "time_from": "10:05"},
                {"station": "Вторая", "time_to": "10:02", "time_from": "10:07"},
            ]
            with patch.object(guess, "service", return_value=game), patch.object(
                schedule, "parse_schedule", return_value=metro_rows
            ) as parse_metro:
                await message("/series")
                self.assertEqual(game.rooms[chat.id].current.title.kind, "series")
                await button(f"guess:stop:{game.rooms[chat.id].current.token}")
                for mode in ("anime", "movie", "series", "mixed"):
                    await message("/guess")
                    menu = session.calls[-1].reply_markup
                    data = next(
                        item.callback_data for row in menu.inline_keyboard for item in row
                        if item.callback_data.startswith(f"guess:mode:{mode}:")
                    )
                    await button(data)
                    self.assertTrue(game.active(chat.id), f"{mode} button did not start a game")
                    self.assertEqual(game.rooms[chat.id].mode, mode)
                    round_ = game.rooms[chat.id].current
                    if mode != "mixed":
                        self.assertEqual(round_.title.kind, mode)

                    now[0] = round_.started_at + 5
                    await button(f"guess:frame:{round_.token}")
                    self.assertTrue(round_.frame_used)
                    now[0] = round_.started_at + 11
                    await button(f"guess:letters:{round_.token}")
                    self.assertTrue(round_.letters_used)
                    now[0] = round_.started_at + 30
                    await button(f"guess:skip:{round_.token}")
                    self.assertNotEqual(game.rooms[chat.id].current.token, round_.token)
                    parse_metro.assert_not_called()
                    if mode != "mixed":
                        await button(f"guess:stop:{game.rooms[chat.id].current.token}")
                        self.assertFalse(game.active(chat.id))

                answer = game.rooms[chat.id].current.title.name
                await message("неправильный ответ")
                await message("ещё неправильный ответ")
                await message(answer, winner)
                self.assertEqual(game.rooms[chat.id].leader.id, winner.id)
                self.assertEqual(catalog.leaderboard(chat.id)[0]["wins"], 1)
                await message("/guess_sources")
                self.assertTrue(any(
                    "not endorsed or certified by TMDB" in (getattr(m, "caption", None) or "")
                    for m in session.calls
                ))
                round_ = game.rooms[chat.id].current
                await button(f"guess:skip:{round_.token}")
                parse_metro.assert_not_called()

                await message("/schedule")
                user_timestamps_callback.pop(starter.id, None)
                await button(f"station_0:{starter.id}")
                self.assertEqual(parse_metro.call_count, 1)
                self.assertIn("Первая", session.calls[-2].text)
                user_timestamps_callback.pop(starter.id, None)
                await button(f"general_schedule:{starter.id}")
                self.assertEqual(parse_metro.call_count, 2)
                self.assertIn("Первая", session.calls[-2].text)
                self.assertIn("Вторая", session.calls[-2].text)

                user_timestamps_callback.pop(starter.id, None)
                await button(f"settings:{starter.id}")
                await button("station_bad:71001")
                self.assertEqual(parse_metro.call_count, 2)
            callbacks = [m for m in session.calls if type(m).__name__ == "AnswerCallbackQuery"]
            self.assertTrue(any("только ведущему" in (m.text or "") for m in callbacks))
            texts = [getattr(m, "text", "") or "" for m in session.calls]
            self.assertFalse(any("Падажди" in text for text in texts))
            await bot.session.close()
