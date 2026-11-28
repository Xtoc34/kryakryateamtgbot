import asyncio
import logging
from collections import defaultdict

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import settings
from database import db_handler as db
from handlers.client import _rating_keyboard
from language_str import TEXTS

router = Router(name="admin")
_ticket_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def _is_manager(bot: Bot, user_id: int) -> bool:
    if user_id in settings.admin_user_ids:
        return True
    try:
        member = await bot.get_chat_member(settings.admin_group_id, user_id)
    except TelegramBadRequest:
        return False
    return member.status in {"administrator", "creator"}


async def _close_and_request_rating(
    bot: Bot,
    ticket: dict,
    manager_id: int | None,
    notify_text_key: str = "rate_prompt",
) -> None:
    closed_ticket = await db.close_ticket(ticket["id"], manager_id)
    if not closed_ticket:
        return
    lang = await db.get_user_lang(ticket["user_id"]) or "uk"
    text = TEXTS[lang][notify_text_key]
    await bot.send_message(
        chat_id=ticket["user_id"],
        text=text,
        reply_markup=_rating_keyboard(ticket["id"], lang),
    )
    try:
        await bot.close_forum_topic(
            chat_id=settings.admin_group_id,
            message_thread_id=ticket["forum_thread_id"],
        )
    except TelegramBadRequest:
        logging.exception("Could not close Telegram topic for ticket %s", ticket["id"])


@router.message(F.chat.id == settings.admin_group_id, Command("close"))
async def close_ticket_command(message: Message, bot: Bot) -> None:
    if not message.from_user or not await _is_manager(bot, message.from_user.id):
        await message.answer("⛔ У вас немає прав для цієї дії.")
        return
    if not message.message_thread_id:
        await message.answer("Команду /close потрібно використовувати всередині топіка звернення.")
        return
    ticket = await db.get_ticket_by_thread(settings.admin_group_id, message.message_thread_id)
    if not ticket or ticket["status"] != "open":
        await message.answer("Активне звернення для цього топіка не знайдено або воно вже закрите.")
        return
    async with _ticket_locks[ticket["id"]]:
        ticket = await db.get_ticket_by_thread(settings.admin_group_id, message.message_thread_id)
        if not ticket or ticket["status"] != "open":
            await message.answer("Це звернення вже закрите.")
            return
        await _close_and_request_rating(bot, ticket, message.from_user.id, "manual_closed")
        await message.answer("✅ Звернення закрито. Користувачу надіслано запит на оцінку.")


@router.message(F.chat.id == settings.admin_group_id, F.message_thread_id.is_not(None), F.reply_to_message.is_not(None))
async def manager_reply(message: Message, bot: Bot) -> None:
    if not message.from_user or message.from_user.is_bot:
        return
    if not await _is_manager(bot, message.from_user.id):
        await message.reply("⛔ У вас немає прав для відповіді користувачам.")
        return

    ticket = await db.get_ticket_by_thread(settings.admin_group_id, message.message_thread_id)
    if not ticket:
        await message.reply("Не вдалося знайти звернення для цього топіка.")
        return

    parent = await db.get_ticket_message(settings.admin_group_id, message.reply_to_message.message_id)
    if not parent or parent["ticket_id"] != ticket["id"] or parent["direction"] != "user":
        await message.reply("Щоб відповісти користувачу, натисніть Reply безпосередньо на його повідомленні в цьому топіку.")
        return

    async with _ticket_locks[ticket["id"]]:
        ticket = await db.get_ticket_by_thread(settings.admin_group_id, message.message_thread_id)
        if not ticket or ticket["status"] != "open":
            await message.reply("Це звернення вже закрите.")
            return

        lang = await db.get_user_lang(ticket["user_id"]) or "uk"
        prefix = TEXTS[lang]["manager_prefix"]
        try:
            await bot.send_message(chat_id=ticket["user_id"], text=prefix, parse_mode="HTML")
            copied = await bot.copy_message(
                chat_id=ticket["user_id"],
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
            copied_message_id = copied.message_id

            await db.add_ticket_message(
                ticket_id=ticket["id"],
                direction="manager",
                forum_chat_id=settings.admin_group_id,
                group_message_id=message.message_id,
                source_chat_id=message.chat.id,
                source_message_id=message.message_id,
                copied_to_user_message_id=copied_message_id,
            )
            await _close_and_request_rating(bot, ticket, message.from_user.id)
            await message.reply("✅ Відповідь надіслано користувачу. Звернення закрито, запит на оцінку надіслано.")
        except TelegramForbiddenError:
            logging.exception("The user %s blocked the bot", ticket["user_id"])
            await message.reply("Не вдалося надіслати повідомлення: користувач заблокував бота або не відкрив діалог.")
        except TelegramBadRequest:
            logging.exception("Telegram API rejected manager reply for ticket %s", ticket["id"])
            await message.reply("Не вдалося надіслати відповідь користувачу. Перевірте тип повідомлення та спробуйте ще раз.")
        except Exception:
            logging.exception("Unexpected error while sending manager reply for ticket %s", ticket["id"])
            await message.reply("Сталася внутрішня помилка під час надсилання відповіді.")
