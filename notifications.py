from __future__ import annotations

import asyncio
import logging
import re
from html import escape

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import Settings
from constants import CATEGORIES, STATUSES
from db import Database
from keyboards import user_ticket_keyboard
from text_utils import MAX_TELEGRAM_TEXT, escape_limited, utf16_len

logger = logging.getLogger(__name__)

_BOT_TOKEN_PATTERN = re.compile(r"(?<![A-Za-z0-9_])(?:bot)?\d{5,}:[A-Za-z0-9_-]{20,}\b")


def _safe_delivery_error(error: Exception) -> str:
    message = str(error).strip()
    message = _BOT_TOKEN_PATTERN.sub("[BOT_TOKEN_REDACTED]", message)
    details = f"{type(error).__name__}: {message}" if message else type(error).__name__
    return details[:500]


def ticket_notification_text(ticket: dict) -> str:
    category = CATEGORIES.get(ticket["category"], {}).get("title", ticket["category"])
    tg_username = f"@{escape(ticket['telegram_username'])}" if ticket.get("telegram_username") else "не указан"
    prefix = (
        f"📥 <b>Новое обращение · {escape(ticket['public_id'])}</b>\n\n"
        f"<b>Тема:</b> {escape(category)}\n"
        f"<b>Ник на сайте:</b> {escape(ticket['site_username'])}\n"
        f"<b>Telegram:</b> {tg_username} · <code>{ticket['user_id']}</code>\n"
        f"<b>Контекст:</b> "
    )
    middle = "\n\n<b>Сообщение:</b>\n"
    suffix = f"\n\n<b>Статус:</b> {STATUSES['NEW']}"
    available = (
        MAX_TELEGRAM_TEXT
        - utf16_len(prefix)
        - utf16_len(middle)
        - utf16_len(suffix)
    )
    context_budget = max(80, min(1200, available // 3))
    context = escape_limited(ticket.get("context") or "Не указано", 300, context_budget)
    body_budget = max(120, available - utf16_len(context))
    body = escape_limited(ticket.get("message") or "", 1200, body_budget)
    return prefix + context + middle + body + suffix


def ticket_admin_keyboard(ticket_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть обращение", callback_data=f"adm:view:{ticket_id}:new:0")
    ]])


def admin_recipients(settings: Settings) -> list[int]:
    recipients = [settings.admin_chat_id] if settings.admin_chat_id is not None else list(settings.admin_ids)
    return list(dict.fromkeys(int(item) for item in recipients))


def _delivery_error_hint(recipient_id: int, error: Exception) -> str | None:
    message = str(error).casefold()
    if "chat not found" in message:
        if recipient_id > 0:
            return (
                "Проверьте ADMIN_IDS: получатель должен открыть личный чат с этим "
                "ботом и отправить /start. После этого очередь повторит доставку."
            )
        return (
            "Проверьте ADMIN_CHAT_ID и убедитесь, что бот добавлен в указанную "
            "группу и имеет право отправлять сообщения."
        )
    if "bot was blocked by the user" in message or "bot is blocked" in message:
        return "Получатель заблокировал бота; он должен разблокировать бота и отправить /start."
    return None


async def notify_new_ticket(bot: Bot, settings: Settings, ticket: dict, db: Database) -> None:
    await deliver_pending_admin_notifications(bot, db)


async def notify_user_followup_to_admins(
    bot: Bot, settings: Settings, ticket: dict, body: str, db: Database
) -> None:
    await deliver_pending_admin_notifications(bot, db)


_delivery_lock = asyncio.Lock()


async def deliver_pending_admin_replies(bot: Bot, db: Database, limit: int = 20) -> int:
    delivered = 0
    async with _delivery_lock:
        pending = await db.get_pending_admin_replies(limit=limit)
        for item in pending:
            try:
                current_ticket = await db.get_ticket(int(item["ticket_id"]))
                if not current_ticket:
                    await db.mark_admin_reply_delivery(int(item["message_id"]), False, "Обращение не найдено")
                    continue
                is_archived = current_ticket["status"] == "ARCHIVED"
                suffix = (
                    "\n\n📦 Это обращение уже закрыто и находится в архиве. Ответы по нему не принимаются."
                    if is_archived else "\n\nВы можете продолжить диалог прямо здесь."
                )
                text = f"💬 Ответ администрации · {item['public_id']}\n\n{item['body']}{suffix}"
                await bot.send_message(
                    item["user_id"],
                    text,
                    parse_mode=None,
                    reply_markup=user_ticket_keyboard(
                        item["ticket_id"],
                        has_attachment=bool(item.get("attachment_file_id")),
                        show_history=True,
                        can_reply=not is_archived,
                    ),
                )
            except TelegramRetryAfter as exc:
                error_text = _safe_delivery_error(exc)
                logger.warning(
                    "Telegram ограничил частоту доставки ответа по обращению %s; повтор через %s сек.",
                    item["public_id"], exc.retry_after,
                )
                await db.mark_admin_reply_delivery(
                    item["message_id"],
                    False,
                    error_text,
                    retry_after_seconds=exc.retry_after,
                )
            except Exception as exc:
                error_text = _safe_delivery_error(exc)
                logger.warning(
                    "Не удалось доставить ответ по обращению %s пользователю %s: %s",
                    item["public_id"], item["user_id"], error_text,
                )
                await db.mark_admin_reply_delivery(item["message_id"], False, error_text)
            else:
                await db.mark_admin_reply_delivery(item["message_id"], True)
                delivered += 1
    return delivered

_notification_delivery_lock = asyncio.Lock()


async def _deliver_outbox_event(bot: Bot, db: Database, item: dict) -> None:
    ticket = await db.get_ticket(int(item["ticket_id"]))
    if not ticket:
        raise ValueError(f"Обращение #{item['ticket_id']} не найдено для события очереди уведомлений.")

    recipient_id = int(item["recipient_id"])
    event_type = item["event_type"]
    if event_type == "ticket_created":
        keyboard = ticket_admin_keyboard(int(ticket["id"])) if recipient_id > 0 else None
        await bot.send_message(recipient_id, ticket_notification_text(ticket), reply_markup=keyboard)
        return

    if event_type == "ticket_attachment":
        file_id = ticket.get("attachment_file_id")
        if not file_id:
            raise ValueError(
                f"Для обращения {ticket['public_id']} отсутствует file_id вложения."
            )
        caption = f"📎 Вложение к {escape(ticket['public_id'])}"
        if ticket.get("attachment_type") == "photo":
            await bot.send_photo(recipient_id, file_id, caption=caption)
        else:
            await bot.send_document(recipient_id, file_id, caption=caption)
        return

    if event_type == "ticket_followup":
        prefix = (
            f"💬 <b>Новое сообщение по обращению {escape(ticket['public_id'])}</b>\n"
            f"<b>Тема:</b> {escape(CATEGORIES.get(ticket['category'], {}).get('title', ticket['category']))}\n"
            f"<b>Ник на сайте:</b> {escape(ticket['site_username'])}\n\n"
        )
        body = escape_limited(
            item.get("body") or "",
            1800,
            max(120, MAX_TELEGRAM_TEXT - utf16_len(prefix)),
        )
        await bot.send_message(recipient_id, prefix + body)
        return

    raise ValueError(f"Неизвестный тип события notification outbox: {event_type}")


async def deliver_pending_admin_notifications(bot: Bot, db: Database, limit: int = 50) -> int:
    delivered = 0
    async with _notification_delivery_lock:
        outbox_items = await db.claim_notification_outbox(limit=limit)
        for item in outbox_items:
            try:
                await _deliver_outbox_event(bot, db, item)
            except TelegramRetryAfter as exc:
                error_text = _safe_delivery_error(exc)
                logger.warning(
                    "Telegram ограничил частоту outbox-события %s; повтор через %s сек.",
                    item["id"], exc.retry_after,
                )
                await db.mark_notification_outbox(
                    int(item["id"]),
                    False,
                    error_text,
                    retry_after_seconds=exc.retry_after,
                )
            except Exception as exc:
                error_text = _safe_delivery_error(exc)
                hint = _delivery_error_hint(int(item["recipient_id"]), exc)
                logger.warning(
                    "Не удалось доставить outbox-событие %s для обращения %s в чат %s: %s%s",
                    item["id"], item["ticket_id"], item["recipient_id"], error_text,
                    f". {hint}" if hint else "",
                )
                await db.mark_notification_outbox(int(item["id"]), False, error_text)
            else:
                await db.mark_notification_outbox(int(item["id"]), True)
                delivered += 1
    return delivered
