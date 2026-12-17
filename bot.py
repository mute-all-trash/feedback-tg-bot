from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramConflictError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeDefault, ErrorEvent

from config import ConfigError, settings
from db import Database
from handlers import admin_router, user_router
from notifications import deliver_pending_admin_notifications, deliver_pending_admin_replies

logger = logging.getLogger("feedback_bot")


async def _reply_delivery_worker(bot: Bot, db: Database) -> None:
    while True:
        try:
            await deliver_pending_admin_replies(bot, db)
            await deliver_pending_admin_notifications(bot, db)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка фоновой повторной доставки ответов администрации")
        await asyncio.sleep(15)


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[logging.StreamHandler()],
    )
    settings.validate()
    db = Database(settings.database_path, settings.antispam_hmac_key)
    await db.init()

    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage())
    dp["db"] = db
    dp["settings"] = settings
    dp.include_router(admin_router)
    dp.include_router(user_router)

    @dp.errors()
    async def handle_error(event: ErrorEvent) -> bool:
        logger.error("Ошибка при обработке обновления: %s", event.exception, exc_info=event.exception)
        return True

    delivery_task: asyncio.Task | None = None
    try:
        try:
            user_commands = [
                BotCommand(command="start", description="Начать"),
                BotCommand(command="help", description="Помощь"),
                BotCommand(command="my", description="Мои обращения"),
                BotCommand(command="cancel", description="Отменить действие"),
            ]
            await bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
        except Exception as exc:
            logger.warning("Не удалось установить список команд: %s", exc)
        me = await bot.get_me()
        logger.info("Бот запущен: @%s", me.username)
        logger.info("Администраторов: %s", len(settings.admin_ids))
        logger.info("База данных: %s", settings.database_path)
        await deliver_pending_admin_replies(bot, db)
        await deliver_pending_admin_notifications(bot, db)
        delivery_task = asyncio.create_task(_reply_delivery_worker(bot, db), name="reply-delivery-worker")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    except TelegramConflictError:
        logger.error("С тем же BOT_TOKEN уже работает другой экземпляр бота. Остановите его и запустите снова.")
        raise SystemExit(1)
    except TelegramUnauthorizedError:
        logger.error("Telegram отклонил BOT_TOKEN. Проверьте токен в файле .env.")
        raise SystemExit(1)
    finally:
        if delivery_task is not None:
            delivery_task.cancel()
            try:
                await delivery_task
            except asyncio.CancelledError:
                pass
        await bot.session.close()


def run() -> int:
    try:
        asyncio.run(main())
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}")
        return 1
    except KeyboardInterrupt:
        print("Бот остановлен.")
        return 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 0
        if code == 0:
            print("Бот остановлен.")
        return code
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
