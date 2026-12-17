import asyncio
from pathlib import Path
from types import SimpleNamespace

import handlers.admin as admin_handlers
from db import Database
from handlers.user import _owned_ticket


class FakeCallback:
    def __init__(self, user_id: int, ticket_id: int):
        self.from_user = SimpleNamespace(id=user_id)
        self.data = f"user:view:{ticket_id}"
        self.answers: list[tuple[tuple, dict]] = []

    async def answer(self, *args, **kwargs):
        self.answers.append((args, kwargs))


def test_admin_guard_checks_configured_telegram_ids(monkeypatch) -> None:
    monkeypatch.setattr(admin_handlers, "settings", SimpleNamespace(admin_ids=(100, 200)))

    assert admin_handlers._is_admin(SimpleNamespace(from_user=SimpleNamespace(id=100)))
    assert not admin_handlers._is_admin(SimpleNamespace(from_user=SimpleNamespace(id=300)))
    assert not admin_handlers._is_admin(SimpleNamespace(from_user=None))


def test_user_can_open_only_their_own_ticket(tmp_path: Path) -> None:
    database = Database(tmp_path / "feedback.sqlite3", "access-test-secret-" + "x" * 24)

    async def scenario():
        await database.init()
        ticket = await database.create_ticket(
            user_id=111,
            telegram_username="owner",
            telegram_name="Owner",
            site_username="@owner",
            category="bug",
            context="",
            message="Проверка доступа",
        )
        owner = FakeCallback(111, ticket["id"])
        stranger = FakeCallback(222, ticket["id"])
        owner_result = await _owned_ticket(owner, database)
        stranger_result = await _owned_ticket(stranger, database)
        return ticket, owner_result, stranger_result, stranger.answers

    ticket, owner_result, stranger_result, stranger_answers = asyncio.run(scenario())

    assert owner_result["id"] == ticket["id"]
    assert stranger_result is None
    assert stranger_answers
    assert stranger_answers[0][1].get("show_alert") is True
