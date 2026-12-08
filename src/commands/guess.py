import html
import logging
from functools import lru_cache
from pathlib import Path

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, Filter
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config.config import BASE_DIR, Config
from guessing.catalog import Catalog
from guessing.game import GameError, GameService, Player, RULES

logger = logging.getLogger(__name__)
router = Router(name="guess")


@lru_cache(maxsize=1)
def service():
    return GameService(Catalog(Config.GUESS_DB_PATH, Config.GUESS_MEDIA_PATH))


def player(user):
    return Player(user.id, user.full_name)


async def game_error(message, exc):
    if isinstance(exc, GameError):
        await message.answer(str(exc))
    else:
        logger.warning("Quiz action failed: %s", type(exc).__name__)
        await message.answer("Не удалось отправить кадр. Попробуй ещё раз через /guess.")


@router.message(Command("guess", "anime", "movie", "series"), flags={"guess_game": True})
async def start_game(message: Message):
    if not message.from_user or message.from_user.is_bot or message.sender_chat:
        await message.answer("Начни игру от своего пользователя, без анонимного режима.")
        return
    command = message.text.split(maxsplit=1)[0].partition("@")[0]
    game = service()
    if command in {"/anime", "/movie", "/series"} or game.active(message.chat.id):
        mode = {"/anime": "anime", "/movie": "movie", "/series": "series"}.get(command, "mixed")
        try:
            await game.start(message.bot, message.chat.id, player(message.from_user), mode)
        except (GameError, TelegramAPIError, OSError) as exc:
            await game_error(message, exc)
        return
    counts = game.catalog.counts()
    buttons = [[InlineKeyboardButton(text=label, callback_data=f"guess:mode:{mode}:{message.from_user.id}")]
               for mode, label in [("anime", "🎌 Аниме"), ("movie", "🎬 Фильмы"),
                                   ("series", "📺 Сериалы"), ("mixed", "🎲 Всё вместе")]]
    await message.answer(
        "🎞 <b>Угадай по кадру</b>\n\nВыбери режим. Ты станешь первым ведущим, "
        "а угадывать смогут все участники чата.\n"
        "Ещё кадр — через 5 с, буквы — через 11 с, пропуск — через 30 с.\n\n"
        f"В базе: {counts['anime']} аниме, {counts['movie']} фильмов и {counts['series']} сериалов.\n"
        "Правила: /guess_rules",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )


@router.message(Command("guess_rules"), flags={"guess_game": True})
async def rules(message: Message):
    await message.answer(RULES)


@router.message(Command("guess_top"), flags={"guess_game": True})
async def top(message: Message):
    rows = service().catalog.leaderboard(message.chat.id)
    if not rows:
        await message.answer("В этом чате ещё никто не угадал кадр. Начать: /guess")
        return
    lines = ["🏆 <b>Кто больше угадал в этом чате</b>\n"]
    for place, row in enumerate(rows, 1):
        lines.append(f"{place}. {html.escape(row['name'][:64])} — {row['wins']}")
    await message.answer("\n".join(lines))


@router.message(Command("guess_stop"), flags={"guess_game": True})
async def stop(message: Message):
    if not message.from_user or message.sender_chat:
        return
    try:
        await service().stop(message.bot, message.chat.id, player(message.from_user))
    except (GameError, TelegramAPIError) as exc:
        await game_error(message, exc)


@router.message(Command("guess_sources"), flags={"guess_game": True})
async def sources(message: Message):
    counts = service().catalog.counts()
    text = (
        "<b>Источники игры</b>\n\n"
        'Фильмы и сериалы: <a href="https://www.themoviedb.org/">TMDB</a>.\n'
        "This product uses the TMDB API but is not endorsed or certified by TMDB.\n\n"
        'Аниме: <a href="https://shikimori.one/">Shikimori</a>.\n'
        "Изображения принадлежат соответствующим правообладателям.\n\n"
        f"Загружено: {counts['anime']} аниме, {counts['movie']} фильмов, "
        f"{counts['series']} сериалов, {counts['frames']} кадров."
    )
    logo = Path(BASE_DIR) / "assets" / "tmdb.png"
    if logo.is_file():
        await message.answer_photo(FSInputFile(logo), caption=text)
    else:
        await message.answer(text)


@router.callback_query(F.data.startswith("guess:"), flags={"guess_game": True})
async def game_button(query: CallbackQuery):
    if not isinstance(query.message, Message):
        await query.answer("Открой игру в чате с ботом.")
        return
    parts = query.data.split(":")
    try:
        if len(parts) == 4 and parts[1] == "mode":
            if str(query.from_user.id) != parts[3]:
                raise GameError("Режим выбирает тот, кто вызвал /guess. Угадывать смогут все.")
            await query.answer()
            await service().start(query.bot, query.message.chat.id, player(query.from_user), parts[2])
            try:
                await query.message.edit_reply_markup(reply_markup=None)
            except TelegramAPIError:
                pass
        elif len(parts) == 3:
            await service().act(query.bot, query.message.chat.id, player(query.from_user), parts[1], parts[2])
            await query.answer()
        else:
            await query.answer("Эта кнопка устарела. Начать: /guess")
    except GameError as exc:
        await query.answer(str(exc), show_alert=True)
    except (TelegramAPIError, OSError) as exc:
        logger.warning("Quiz button failed: %s", type(exc).__name__)
        try:
            await query.answer("Не удалось выполнить действие. Попробуй ещё раз.", show_alert=True)
        except TelegramAPIError:
            pass


class ActiveGame(Filter):
    async def __call__(self, message: Message):
        return service().active(message.chat.id)


@router.message(ActiveGame(), F.text, ~F.text.startswith("/"), flags={"guess_game": True})
async def answer(message: Message):
    if not message.from_user or message.from_user.is_bot or message.sender_chat:
        return
    try:
        await service().guess(message.bot, message.chat.id, player(message.from_user), message.text)
    except (TelegramAPIError, OSError) as exc:
        logger.warning("Quiz guess failed: %s", type(exc).__name__)


def register_guess_handlers(dp):
    dp.include_router(router)
