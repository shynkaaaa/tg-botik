import asyncio
import html
import logging
import math
import random
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Dict, Optional, Set

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from guessing.catalog import Catalog, EmptyCatalog, Title

logger = logging.getLogger(__name__)

FRAME_AFTER = 5
LETTERS_AFTER = 11
SKIP_AFTER = 30

RULES = (
    "🎞 <b>Угадай фильм, аниме или сериал по кадру</b>\n\n"
    "Пиши название обычным сообщением. Принимаются названия на русском, "
    "английском и доступные альтернативные названия. Регистр, пробелы и знаки "
    "препинания не важны.\n\n"
    "Ведущий — тот, кто начал игру, затем тот, кто угадал предыдущий кадр. "
    "Угадывать могут все, включая ведущего. Только ведущий управляет кнопками:\n"
    "• с 5-й секунды — ещё один кадр;\n"
    "• с 11-й секунды — открыть часть букв;\n"
    "• с 30-й секунды — пропустить произведение.\n"
    "Оба вида подсказки доступны по одному разу за раунд. "
    "Время считается от начала раунда. После пропуска ведущий остаётся прежним.\n\n"
    "/guess — выбор режима\n/anime — аниме\n/movie — фильмы\n/series — сериалы\n"
    "/guess_top — счёт этого чата\n/guess_stop — остановить игру\n"
    "/guess_sources — источники базы\n\n"
    "В группе бот должен видеть сообщения: назначь его администратором "
    "или отключи Group Privacy через @BotFather и заново добавь бота в группу. "
    "Пока это не настроено, можно отвечать реплаем на кадр бота."
)


class GameError(Exception):
    """A short, safe message to display to a player."""


def normalize_answer(value: str) -> str:
    value = unicodedata.normalize("NFKC", html.unescape(value)).casefold().replace("ё", "е")
    return "".join(char for char in value if char.isalnum())


def mask_title(name: str, revealed: Set[int]) -> str:
    words = []
    for word in re.finditer(r"\S+", name):
        words.append(" ".join(
            char if not char.isalnum() or index in revealed else "□"
            for index, char in enumerate(name[word.start():word.end()], word.start())
        ))
    return " │ ".join(words)


@dataclass(frozen=True)
class Player:
    id: int
    name: str

    @property
    def mention(self):
        return f'<a href="tg://user?id={self.id}">{html.escape(self.name[:64])}</a>'


@dataclass
class Round:
    title: Title
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    started_at: float = 0
    message_ids: list = field(default_factory=list)
    revealed: Set[int] = field(default_factory=set)
    frame_used: bool = False
    letters_used: bool = False


@dataclass
class Room:
    chat_id: int
    mode: str
    leader: Player
    token: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    current: Optional[Round] = None


class GameService:
    def __init__(self, catalog: Catalog, clock=time.monotonic):
        self.catalog = catalog
        self.clock = clock
        self.rooms: Dict[int, Room] = {}
        self.locks: Dict[int, asyncio.Lock] = {}

    def lock(self, chat_id):
        return self.locks.setdefault(chat_id, asyncio.Lock())

    def active(self, chat_id):
        return chat_id in self.rooms

    @staticmethod
    def caption(room, round_):
        category = {"anime": "🎌 Аниме", "movie": "🎬 Фильм", "series": "📺 Сериал"}[round_.title.kind]
        mask = html.escape(mask_title(round_.title.name, round_.revealed))
        return (
            f"{category}\n\n<code>{mask}</code>\n\n"
            f"Ведущий: {room.leader.mention}\n"
            "Пиши название в чат.\n"
            "Подсказки и пропуск — по кнопкам ведущего."
        )

    @staticmethod
    def keyboard(round_):
        def button(text, action):
            return InlineKeyboardButton(text=text, callback_data=f"guess:{action}:{round_.token}")
        buttons = []
        hints = []
        if not round_.frame_used:
            hints.append(button("🖼 Ещё кадр · 5 с", "frame"))
        if not round_.letters_used:
            hints.append(button("🔤 Буквы · 11 с", "letters"))
        if hints:
            buttons.append(hints)
        buttons.append([button("⏭ Пропустить · 30 с", "skip"), button("⏹ Стоп", "stop")])
        return InlineKeyboardMarkup(inline_keyboard=buttons)

    @staticmethod
    def resume_keyboard(room):
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="▶️ Продолжить", callback_data=f"guess:resume:{room.token}"),
            InlineKeyboardButton(text="⏹ Стоп", callback_data=f"guess:stop:{room.token}"),
        ]])

    async def send_frame(self, bot, room, round_, frame):
        cached = self.catalog.cached_file(bot.id, frame.id)
        kwargs = {"chat_id": room.chat_id, "caption": self.caption(room, round_),
                  "reply_markup": self.keyboard(round_), "parse_mode": "HTML"}
        if cached:
            try:
                message = await bot.send_photo(photo=cached, **kwargs)
            except TelegramBadRequest:
                message = await bot.send_photo(photo=FSInputFile(frame.path, filename="frame.jpg"), **kwargs)
        else:
            message = await bot.send_photo(photo=FSInputFile(frame.path, filename="frame.jpg"), **kwargs)
        if message.photo:
            self.catalog.cache_file(bot.id, frame.id, message.photo[-1].file_id)
        return message

    async def clear_buttons(self, bot, chat_id, round_):
        for message_id in round_.message_ids:
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
            except TelegramAPIError:
                # Deleted/old messages must not interrupt a won or skipped round.
                pass

    async def next_round(self, bot, room):
        title = self.catalog.choose(room.mode, room.chat_id)
        round_ = Round(title)
        message = await self.send_frame(bot, room, round_, title.frames[0])
        round_.message_ids.append(message.message_id)
        round_.started_at = self.clock()
        room.current = round_
        self.catalog.remember(room.chat_id, title.id)

    async def continue_game(self, bot, room):
        try:
            await self.next_round(bot, room)
        except (TelegramAPIError, EmptyCatalog, OSError) as exc:
            logger.warning("Quiz round could not start: %s", type(exc).__name__)
            await bot.send_message(
                room.chat_id,
                "Не удалось отправить следующий кадр. Ведущий может продолжить игру кнопкой ниже "
                "или командой /guess. Счёт сохранён.",
                reply_markup=self.resume_keyboard(room),
            )

    async def start(self, bot, chat_id, player, mode):
        if mode not in {"anime", "movie", "series", "mixed"}:
            raise GameError("Неизвестный режим игры.")
        async with self.lock(chat_id):
            room = self.rooms.get(chat_id)
            if room:
                if room.current is not None:
                    raise GameError("Игра уже идёт. Отвечай на текущий кадр!")
                self.require_leader(room, player)
                await self.continue_game(bot, room)
                return
            room = Room(chat_id, mode, player)
            self.rooms[chat_id] = room
            try:
                await self.next_round(bot, room)
            except EmptyCatalog as exc:
                self.rooms.pop(chat_id, None)
                raise GameError(str(exc)) from None
            except Exception:
                self.rooms.pop(chat_id, None)
                raise

    @staticmethod
    def require_leader(room, player):
        if player.id != room.leader.id:
            raise GameError("Эти кнопки доступны только ведущему. Угадай кадр, чтобы получить ход.")

    def require_elapsed(self, round_, seconds):
        remaining = math.ceil(seconds - (self.clock() - round_.started_at))
        if remaining > 0:
            raise GameError(f"Ещё рано — подожди {remaining} сек.")

    async def act(self, bot, chat_id, player, action, token):
        async with self.lock(chat_id):
            room = self.rooms.get(chat_id)
            if not room:
                raise GameError("Эта игра уже закончилась. Начать новую: /guess")
            current = room.current
            valid_tokens = {room.token}
            if current:
                valid_tokens.add(current.token)
            if token not in valid_tokens:
                raise GameError("Это кнопка от прошлого раунда.")
            self.require_leader(room, player)
            if action == "stop":
                if current:
                    await self.clear_buttons(bot, chat_id, current)
                self.rooms.pop(chat_id, None)
                answer = f" Ответ: <b>{html.escape(current.title.name)}</b>." if current else ""
                await bot.send_message(chat_id, "Игра остановлена." + answer + "\nНовая игра: /guess")
                return
            if action == "resume":
                if current:
                    raise GameError("Раунд уже идёт.")
                await self.continue_game(bot, room)
                return
            if not current or token != current.token:
                raise GameError("Нет активного раунда. Продолжить: /guess")
            if action == "frame":
                if current.frame_used:
                    raise GameError("Дополнительный кадр уже показан.")
                self.require_elapsed(current, FRAME_AFTER)
                current.frame_used = True
                try:
                    message = await self.send_frame(bot, room, current, current.title.frames[1])
                except (TelegramAPIError, OSError):
                    current.frame_used = False
                    raise
                await self.clear_buttons(bot, chat_id, current)
                current.message_ids.append(message.message_id)
            elif action == "letters":
                if current.letters_used:
                    raise GameError("Буквенная подсказка уже использована.")
                self.require_elapsed(current, LETTERS_AFTER)
                hidden = [i for i, c in enumerate(current.title.name)
                          if c.isalnum() and i not in current.revealed]
                if len(hidden) <= 1:
                    raise GameError("Название слишком короткое для буквенной подсказки.")
                count = min(len(hidden) - 1, max(1, math.ceil(len(hidden) / 5)))
                previous = current.revealed.copy()
                current.revealed.update(random.sample(hidden, count))
                current.letters_used = True
                try:
                    await bot.edit_message_caption(
                        chat_id=chat_id, message_id=current.message_ids[-1],
                        caption=self.caption(room, current), reply_markup=self.keyboard(current),
                        parse_mode="HTML",
                    )
                except TelegramAPIError:
                    current.revealed = previous
                    current.letters_used = False
                    raise
            elif action == "skip":
                self.require_elapsed(current, SKIP_AFTER)
                room.current = None
                await self.clear_buttons(bot, chat_id, current)
                await bot.send_message(chat_id, f"⏭ Пропуск. Ответ: <b>{html.escape(current.title.name)}</b>.")
                await self.continue_game(bot, room)
            else:
                raise GameError("Неизвестное действие.")

    async def guess(self, bot, chat_id, player, text):
        answer = normalize_answer(text)
        if not answer:
            return False
        async with self.lock(chat_id):
            room = self.rooms.get(chat_id)
            if not room or not room.current:
                return False
            current = room.current
            if answer not in {normalize_answer(name) for name in current.title.aliases + [current.title.name]}:
                return False
            # Invalidate the round while holding the lock before awarding a point.
            room.current = None
            room.leader = player
            self.catalog.add_win(chat_id, player.id, player.name)
            await self.clear_buttons(bot, chat_id, current)
            await bot.send_message(
                chat_id, f"✅ {player.mention} угадал: <b>{html.escape(current.title.name)}</b>!\n"
                "+1 очко. Теперь он ведущий следующего раунда.", parse_mode="HTML",
            )
            await self.continue_game(bot, room)
            return True

    async def stop(self, bot, chat_id, player):
        room = self.rooms.get(chat_id)
        if not room:
            raise GameError("Сейчас игры нет. Начать: /guess")
        token = room.current.token if room.current else room.token
        await self.act(bot, chat_id, player, "stop", token)
