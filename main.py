import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

from config import settings
from database import db_handler as db
from handlers import admin, client
from webapp import create_app


async def validate_telegram_setup(bot: Bot) -> None:
    group = await bot.get_chat(settings.admin_group_id)
    if not group.is_forum:
        raise RuntimeError(
            "ADMIN_GROUP_ID must point to a supergroup with Topics enabled. "
            "Enable Topics in the Telegram group settings."
        )

    bot_member = await bot.get_chat_member(settings.admin_group_id, bot.id)
    if bot_member.status != "administrator" or not getattr(bot_member, "can_manage_topics", False):
        raise RuntimeError(
            "The bot must be an administrator in the support group and must have Manage Topics permission."
        )


async def main() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    logger = logging.getLogger("support_bot")

    await db.connect(settings.database_url)
    try:
        await db.init_db()
        logger.info("Neon PostgreSQL connected and schema is ready")

        bot = Bot(token=settings.bot_token)
        try:
            await validate_telegram_setup(bot)
            await bot.set_my_commands(
                [
                    BotCommand(command="start", description="Open main menu"),
                    BotCommand(command="help", description="Frequently asked questions"),
                ]
            )

            dp = Dispatcher()
            dp.include_router(admin.router)
            dp.include_router(client.router)

            app_runner = web.AppRunner(create_app())
            await app_runner.setup()
            site = web.TCPSite(app_runner, host="0.0.0.0", port=settings.port)
            await site.start()
            logger.info("Health server is listening on port %s", settings.port)

            try:
                await bot.delete_webhook(drop_pending_updates=False)
                logger.info("Telegram support bot started")
                await dp.start_polling(bot, close_bot_session=False)
            finally:
                await app_runner.cleanup()
        finally:
            await bot.session.close()
    finally:
        await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.getLogger("support_bot").info("Bot stopped")