import asyncio
import logging
from collections import defaultdict
from datetime import datetime
from html import escape

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from config import settings
from database import db_handler as db
from language_str import TEXTS

router = Router(name="client")
_user_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


class SupportStates(StatesGroup):
    waiting_for_message = State()


def _lang_keyboard(show_back: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="🇺🇦 Українська", callback_data="language:uk"),
            InlineKeyboardButton(text="🇬🇧 English", callback_data="language:en"),
        ]
    ]
    if show_back:
        rows.append([InlineKeyboardButton(text="⬅️ Назад / Back", callback_data="menu:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _main_menu(lang: str) -> InlineKeyboardMarkup:
    text = TEXTS[lang]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text["btn_support"], callback_data="support:start")],
            [InlineKeyboardButton(text=text["btn_website"], callback_data="website:confirm")],
            [InlineKeyboardButton(text=text["btn_faq"], callback_data="faq:open")],
            [InlineKeyboardButton(text=text["btn_language"], callback_data="language:choose")],
        ]
    )


def _back_keyboard(lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=TEXTS[lang]["btn_back"], callback_data="menu:back")]]
    )


def _rating_keyboard(ticket_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=str(score), callback_data=f"rating:{ticket_id}:{score}") for score in range(1, 6)]
        ]
    )


def _is_support_open() -> bool:
    current_time = datetime.now(settings.support_timezone)
    return settings.support_start_hour <= current_time.hour < settings.support_end_hour


async def _get_lang(user_id: int) -> str:
    return await db.get_user_lang(user_id) or "uk"


async def _create_or_get_ticket(message: Message, bot: Bot) -> tuple[dict, bool]:
    user = message.from_user
    async with _user_locks[user.id]:
        existing = await db.get_active_ticket(user.id)
        if existing:
            return existing, False

        topic_name = f"{user.full_name} ({user.id})"[:128]
        topic = await bot.create_forum_topic(
            chat_id=settings.admin_group_id,
            name=topic_name,
        )
        try:
            ticket = await db.create_ticket(
                user_id=user.id,
                forum_chat_id=settings.admin_group_id,
                forum_thread_id=topic.message_thread_id,
            )
        except Exception:
            try:
                await bot.close_forum_topic(
                    chat_id=settings.admin_group_id,
                    message_thread_id=topic.message_thread_id,
                )
            except Exception:
                logging.exception("Could not close an orphaned Telegram topic")
            raise

        username = f"@{user.username}" if user.username else "не вказано / not set"
        full_name = escape(user.full_name)
        username_html = escape(username)
        mention_html = user.mention_html()
        lang = await _get_lang(user.id)
        header = (
            "📥 <b>Нове звернення / New support ticket</b>\n"
            f"👤 <b>Ім'я / Name:</b> {mention_html} ({full_name})\n"
            f"🔗 <b>Username:</b> <code>{username_html}</code>\n"
            f"🆔 <b>Telegram ID:</b> <code>{user.id}</code>\n"
            f"🌐 <b>Мова / Language:</b> {lang.upper()}\n"
            f"🎫 <b>Ticket:</b> <code>#{ticket['id']}</code>"
        )
        await bot.send_message(
            chat_id=settings.admin_group_id,
            message_thread_id=topic.message_thread_id,
            text=header,
            parse_mode="HTML",
        )
        return ticket, True


@router.message(CommandStart())
async def command_start(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private" or not message.from_user:
        return
    await state.clear()
    user = message.from_user
    await db.upsert_user(user.id, user.username, user.full_name)
    lang = await db.get_user_lang(user.id)
    if lang not in TEXTS:
        await message.answer(TEXTS["uk"]["choose_language"], reply_markup=_lang_keyboard())
        return
    await message.answer(TEXTS[lang]["main_menu"], reply_markup=_main_menu(lang), parse_mode="HTML")


@router.message(Command("help"))
async def command_help(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private" or not message.from_user:
        return
    await state.clear()
    lang = await _get_lang(message.from_user.id)
    await message.answer(TEXTS[lang]["faq"], reply_markup=_back_keyboard(lang), parse_mode="HTML")


@router.callback_query(F.data == "language:choose")
async def choose_language(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    lang = await _get_lang(callback.from_user.id)
    await callback.message.edit_text(TEXTS[lang]["choose_language"], reply_markup=_lang_keyboard(show_back=True))
    await callback.answer()


@router.callback_query(F.data.startswith("language:"))
async def set_language(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    lang = callback.data.split(":", 1)[1]
    if lang not in TEXTS:
        await callback.answer("Unsupported language", show_alert=True)
        return
    user = callback.from_user
    await db.set_user_lang(user.id, user.username, user.full_name, lang)
    await callback.message.edit_text(TEXTS[lang]["main_menu"], reply_markup=_main_menu(lang), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "menu:back")
async def back_to_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    await state.clear()
    lang = await _get_lang(callback.from_user.id)
    await callback.message.edit_text(TEXTS[lang]["main_menu"], reply_markup=_main_menu(lang), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "faq:open")
async def open_faq(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    lang = await _get_lang(callback.from_user.id)
    await callback.message.edit_text(TEXTS[lang]["faq"], reply_markup=_back_keyboard(lang), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "website:confirm")
async def confirm_website(callback: CallbackQuery) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    lang = await _get_lang(callback.from_user.id)
    text = TEXTS[lang]
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=text["btn_open"], url=settings.website_url)],
            [InlineKeyboardButton(text=text["btn_cancel"], callback_data="menu:back")],
        ]
    )
    await callback.message.edit_text(
        text["website_confirm"].format(url=escape(settings.website_url)),
        reply_markup=keyboard,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "support:start")
async def start_support(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    lang = await _get_lang(callback.from_user.id)
    active_ticket = await db.get_active_ticket(callback.from_user.id)
    if active_ticket:
        prompt = TEXTS[lang]["ticket_already_open"]
    else:
        prompt = TEXTS[lang]["support_prompt"]
    await callback.message.edit_text(prompt, reply_markup=_back_keyboard(lang), parse_mode="HTML")
    await state.set_state(SupportStates.waiting_for_message)
    await callback.answer()


@router.message(F.text.regexp(r"^[1-5]$"))
async def submit_rating_as_text(message: Message, state: FSMContext) -> None:
    if message.chat.type != "private" or not message.from_user:
        return UNHANDLED
    if await db.get_active_ticket(message.from_user.id):
        return UNHANDLED
    pending_ticket = await db.get_unrated_ticket(message.from_user.id)
    if not pending_ticket:
        return UNHANDLED
    success = await db.save_rating(pending_ticket["id"], message.from_user.id, int(message.text))
    if not success:
        return UNHANDLED
    await state.clear()
    lang = await _get_lang(message.from_user.id)
    await message.answer(TEXTS[lang]["rate_thanks"])


@router.message(SupportStates.waiting_for_message)
async def receive_support_message(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.chat.type != "private" or not message.from_user:
        return
    user = message.from_user
    await db.upsert_user(user.id, user.username, user.full_name)
    lang = await _get_lang(user.id)

    active_ticket = await db.get_active_ticket(user.id)
    if not active_ticket:
        pending_ticket = await db.get_unrated_ticket(user.id)
        if pending_ticket:
            await state.clear()
            await message.answer(
                TEXTS[lang]["rate_prompt"],
                reply_markup=_rating_keyboard(pending_ticket["id"], lang),
            )
            return

    try:
        ticket, is_new = await _create_or_get_ticket(message, bot)
        try:
            copied = await bot.copy_message(
                chat_id=settings.admin_group_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                message_thread_id=ticket["forum_thread_id"],
            )
        except TelegramBadRequest as exc:
            error_text = str(exc).lower()
            recoverable_topic_errors = (
                "thread not found",
                "topic not found",
                "topic closed",
                "topic_closed",
                "topic was closed",
            )
            if not any(marker in error_text for marker in recoverable_topic_errors):
                raise
            await db.close_ticket(ticket["id"], None)
            ticket, is_new = await _create_or_get_ticket(message, bot)
            copied = await bot.copy_message(
                chat_id=settings.admin_group_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
                message_thread_id=ticket["forum_thread_id"],
            )

        await db.add_ticket_message(
            ticket_id=ticket["id"],
            direction="user",
            forum_chat_id=settings.admin_group_id,
            group_message_id=copied.message_id,
            source_chat_id=message.chat.id,
            source_message_id=message.message_id,
        )
        await message.answer(TEXTS[lang]["message_received"])
        if is_new and not _is_support_open():
            await message.answer(TEXTS[lang]["after_hours"])
    except (TelegramForbiddenError, TelegramBadRequest):
        logging.exception("Telegram rejected a support message from user %s", user.id)
        await message.answer(TEXTS[lang]["message_error"])
    except Exception:
        logging.exception("Failed to process support message from user %s", user.id)
        await message.answer(TEXTS[lang]["message_error"])


@router.callback_query(F.data.startswith("rating:"))
async def submit_rating(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.message or callback.message.chat.type != "private":
        await callback.answer()
        return
    try:
        _, ticket_id_raw, score_raw = callback.data.split(":")
        ticket_id = int(ticket_id_raw)
        score = int(score_raw)
    except (ValueError, AttributeError):
        await callback.answer("Invalid rating", show_alert=True)
        return

    success = await db.save_rating(ticket_id, callback.from_user.id, score)
    lang = await _get_lang(callback.from_user.id)
    if not success:
        await callback.answer(TEXTS[lang]["rating_already"], show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(TEXTS[lang]["rate_thanks"])
    await callback.answer()

