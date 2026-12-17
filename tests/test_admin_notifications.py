import asyncio
from types import SimpleNamespace

import handlers.admin as admin_handlers


class FakeCallback:
    def __init__(self, data):
        self.data = data
        self.message = SimpleNamespace()
        self.answers = []

    async def answer(self, text="", **kwargs):
        self.answers.append((text, kwargs))


class FakeDatabase:
    def __init__(self):
        self.ticket = {
            "id": 7,
            "public_id": "FB-000007",
            "status": "NEW",
            "user_id": 123456,
        }
        self.reset_count = 2
        self.retried = False

    async def get_ticket(self, ticket_id):
        return self.ticket if ticket_id == self.ticket["id"] else None

    async def retry_notification_outbox(self, ticket_id):
        assert ticket_id == self.ticket["id"]
        return self.reset_count


def test_admin_can_manually_retry_failed_notification_outbox(monkeypatch):
    callback = FakeCallback("adm:retry_notification:7:all:0")
    database = FakeDatabase()
    calls = []

    async def fake_deliver(bot, db):
        calls.append(("deliver", bot, db))
        database.retried = True

    async def fake_prepare(ticket, db, settings, filter_key, page):
        calls.append(("prepare", ticket["id"], filter_key, page))
        return "ticket view", "keyboard"

    async def fake_edit(message, text, markup):
        calls.append(("edit", text, markup))

    monkeypatch.setattr(admin_handlers, "deliver_pending_admin_notifications", fake_deliver)
    monkeypatch.setattr(admin_handlers, "prepare_ticket_view", fake_prepare)
    monkeypatch.setattr(admin_handlers, "_edit_or_send", fake_edit)

    bot = object()
    settings = object()
    asyncio.run(
        admin_handlers.retry_admin_notifications(callback, database, bot, settings)
    )

    assert database.retried
    assert any(item[0] == "deliver" for item in calls)
    assert ("prepare", 7, "all", 0) in calls
    assert ("edit", "ticket view", "keyboard") in calls
    assert "Повторная отправка запущена" in callback.answers[0][0]


def test_admin_retry_notification_reports_when_nothing_failed():
    callback = FakeCallback("adm:retry_notification:7:all:0")
    database = FakeDatabase()
    database.reset_count = 0

    asyncio.run(
        admin_handlers.retry_admin_notifications(callback, database, object(), object())
    )

    assert callback.answers[0][1].get("show_alert") is True
    assert "Нет неудачных уведомлений" in callback.answers[0][0]



def test_render_ticket_shows_escaped_delivery_error_and_retry_schedule():
    from types import SimpleNamespace

    ticket = {
        "public_id": "FB-000007",
        "category": "bug",
        "status": "NEW",
        "site_username": "@tester",
        "telegram_username": None,
        "user_id": 123456,
        "telegram_name": "Test User",
        "assigned_admin_id": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "context": "Тест",
        "attachment_file_id": None,
        "message": "Сообщение участника",
    }
    message = {
        "sender_type": "admin",
        "body": "Ответ администрации",
        "delivery_status": "failed",
        "delivery_attempts": 3,
        "delivery_error": "Bad Request: <blocked>",
        "next_attempt_at": "2026-01-01T00:05:00+00:00",
    }
    failed_notification = {
        "event_type": "ticket_created",
        "recipient_id": 111,
        "attempts": 2,
        "last_error": "Forbidden: <chat not found>",
        "next_attempt_at": "2026-01-01T00:06:00+00:00",
    }

    text = admin_handlers.render_ticket(
        ticket,
        [message],
        SimpleNamespace(utc_offset_minutes=0),
        notification_failures=1,
        failed_notifications=[failed_notification],
    )

    assert "попыток: 3" in text
    assert "попыток: 2" in text
    assert "Следующая попытка: 2026-01-01 00:05 UTC+00:00" in text
    assert "Следующая попытка: 2026-01-01 00:06 UTC+00:00" in text
    assert "&lt;blocked&gt;" in text
    assert "&lt;chat not found&gt;" in text
    assert "<blocked>" not in text
    assert "<chat not found>" not in text
