from __future__ import annotations

import logging
from html import escape
from typing import Any, Awaitable, Callable

from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.types import CallbackQuery, Message

from db import Database, format_local
from anti_spam import message_fingerprint_source

logger = logging.getLogger(__name__)


class UserBlockMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        if user is None:
            return await handler(event, data)
        chat = getattr(event, "chat", None)
        if chat is None and isinstance(event, CallbackQuery) and event.message is not None:
            chat = getattr(event.message, "chat", None)
        if chat is not None and getattr(chat, "type", None) != "private":
            return await handler(event, data)

        settings = data.get("settings")
        if settings and user.id in settings.admin_ids:
            return await handler(event, data)

        db: Database | None = data.get("db")
        if db is None:
            return await handler(event, data)

        try:
            block = await db.get_user_block(user.id)
        except Exception:
            logger.exception("Не удалось проверить блокировку пользователя %s", user.id)
            notice = "Сервис временно недоступен. Попробуйте обратиться позже."
            if isinstance(event, Message):
                await event.answer(notice)
            elif isinstance(event, CallbackQuery):
                await event.answer(notice, show_alert=True)
            return None

        state = data.get("state")

        if not block:
            try:
                restriction = await db.get_user_temp_restriction(user.id)
            except Exception:
                logger.exception("Не удалось проверить временное ограничение пользователя %s", user.id)
                notice = "Сервис временно недоступен. Попробуйте обратиться позже."
                if isinstance(event, Message):
                    await event.answer(notice)
                elif isinstance(event, CallbackQuery):
                    await event.answer(notice, show_alert=True)
                return None
            if restriction:
                if state is not None:
                    try:
                        await state.clear()
                    except Exception:
                        logger.debug("Не удалось очистить FSM временно ограниченного пользователя", exc_info=True)
                until = format_local(restriction.get("restricted_until"), getattr(settings, "utc_offset_minutes", 0))
                notice = (
                    "⏳ <b>Доступ временно ограничен антиспам-системой.</b>\n\n"
                    f"<b>Причина:</b> {escape(str(restriction.get('reason') or 'Подозрительная активность'))}\n"
                    f"<b>Ограничение действует до:</b> {escape(until)}"
                )
                if isinstance(event, Message):
                    await event.answer(notice)
                elif isinstance(event, CallbackQuery):
                    await event.answer("Доступ временно ограничен антиспам-системой.", show_alert=True)
                return None

            if isinstance(event, Message):
                fingerprint_source = message_fingerprint_source(event)
                try:
                    check = await db.check_incoming_message_flood(user.id, fingerprint_source)
                except Exception:
                    logger.exception("Не удалось проверить частоту сообщений пользователя %s", user.id)
                    await event.answer("Сервис временно недоступен. Попробуйте позже.")
                    return None
                if not check.get("allowed", True):
                    await event.answer(
                        "⚠️ " + escape(str(check.get("reason") or "Слишком много одинаковых сообщений."))
                        + "\nПожалуйста, прекратите повторную отправку."
                    )
                    return None
            elif isinstance(event, CallbackQuery):
                try:
                    check = await db.check_user_callback_flood(user.id, event.data or "")
                except Exception:
                    logger.exception("Не удалось проверить нажатия кнопок пользователя %s", user.id)
                    await event.answer("Сервис временно недоступен. Попробуйте позже.", show_alert=True)
                    return None
                if not check.get("allowed", True):
                    await event.answer(
                        str(check.get("reason") or "Слишком частые нажатия."), show_alert=True
                    )
                    return None
            return await handler(event, data)

        if state is not None:
            try:
                await state.clear()
            except Exception:
                logger.debug("Не удалось очистить FSM заблокированного пользователя", exc_info=True)

        reason = escape(str(block.get("reason") or "Не указана"))
        support_email = escape(getattr(settings, "support_email", "") or "")
        notice = (
            "🚫 <b>Доступ к боту ограничен администрацией.</b>\n\n"
            f"<b>Причина:</b> {reason}"
        )
        if support_email:
            notice += f"\n\nПо вопросам блокировки: <code>{support_email}</code>"

        if isinstance(event, Message):
            await event.answer(notice)
        elif isinstance(event, CallbackQuery):
            await event.answer("Доступ к боту ограничен администрацией.", show_alert=True)
        return None
