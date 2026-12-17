import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage

from db import Database
from notifications import (
    _deliver_outbox_event,
    _safe_delivery_error,
    deliver_pending_admin_notifications,
    deliver_pending_admin_replies,
)


def make_database(path):
    database = Database(path, "test-secret-" + "x" * 24)
    asyncio.run(database.init())
    return database


def make_ticket(database, notification_recipients=()):
    return asyncio.run(
        database.create_ticket(
            user_id=123456,
            telegram_username="tester",
            telegram_name="Test User",
            site_username="@tester",
            category="bug",
            context="Test context",
            message="Test message body",
            notification_recipients=notification_recipients,
        )
    )


def retry_after_error(seconds=37):
    return TelegramRetryAfter(
        method=SendMessage(chat_id=111, text="test"),
        message=f"Too Many Requests: retry after {seconds}",
        retry_after=seconds,
    )


def assert_retry_time(value, seconds):
    retry_at = datetime.fromisoformat(value)
    remaining = (retry_at - datetime.now(timezone.utc)).total_seconds()
    assert seconds - 0.1 <= remaining <= seconds + 1.5


@pytest.mark.parametrize("queue_kind", ["outbox", "reply"])
def test_delivery_queues_honor_telegram_retry_after(tmp_path, queue_kind):
    database = make_database(tmp_path / f"{queue_kind}.sqlite3")
    ticket = make_ticket(
        database,
        notification_recipients=(111,) if queue_kind == "outbox" else (),
    )
    if queue_kind == "reply":
        message_id = asyncio.run(
            database.queue_admin_reply(ticket["id"], 777, "Test admin reply")
        )

    bot = SimpleNamespace(
        send_message=AsyncMock(side_effect=retry_after_error()),
        send_photo=AsyncMock(),
        send_document=AsyncMock(),
    )

    if queue_kind == "reply":
        delivered = asyncio.run(deliver_pending_admin_replies(bot, database))
        with sqlite3.connect(database.path) as connection:
            status, attempts, next_attempt_at = connection.execute(
                "SELECT delivery_status, delivery_attempts, next_attempt_at FROM ticket_messages WHERE id = ?",
                (message_id,),
            ).fetchone()
    else:
        delivered = asyncio.run(deliver_pending_admin_notifications(bot, database))
        with sqlite3.connect(database.path) as connection:
            status, attempts, next_attempt_at = connection.execute(
                "SELECT status, attempts, next_attempt_at FROM notification_outbox ORDER BY id LIMIT 1"
            ).fetchone()

    assert delivered == 0
    assert status == "failed"
    assert attempts == 1
    assert_retry_time(next_attempt_at, 37)


def test_outbox_does_not_mark_missing_attachment_as_sent(tmp_path):
    database = make_database(tmp_path / "missing-attachment.sqlite3")
    ticket = make_ticket(database)
    bot = SimpleNamespace(send_photo=AsyncMock(), send_document=AsyncMock())

    with pytest.raises(ValueError, match="отсутствует file_id вложения"):
        asyncio.run(
            _deliver_outbox_event(
                bot,
                database,
                {
                    "ticket_id": ticket["id"],
                    "recipient_id": 111,
                    "event_type": "ticket_attachment",
                },
            )
        )

    bot.send_photo.assert_not_awaited()
    bot.send_document.assert_not_awaited()


def test_delivery_error_redacts_bot_token():
    error = RuntimeError(
        "request failed for https://api.telegram.org/bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890/sendMessage"
    )

    safe = _safe_delivery_error(error)

    assert "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890" not in safe
    assert "[BOT_TOKEN_REDACTED]" in safe
