import asyncio
from types import SimpleNamespace

import handlers.admin as admin_handlers
import handlers.user as user_handlers


class FakeState:
    def __init__(self, state=None, data=None):
        self.current_state = state
        self.data = dict(data or {})
        self.cleared = False

    async def get_state(self):
        return self.current_state

    async def clear(self):
        self.current_state = None
        self.data.clear()
        self.cleared = True


class FakeMessage:
    def __init__(self):
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs))


def test_admin_start_delegates_to_normal_start_handler(monkeypatch):
    state = FakeState("AdminReply:waiting", {"ticket_id": 7})
    message = FakeMessage()
    calls = []

    async def fake_start(*args):
        calls.append(args)

    monkeypatch.setattr(user_handlers, "start", fake_start)

    asyncio.run(admin_handlers.admin_start_command(message, state, object(), object(), object()))

    assert len(calls) == 1
    assert calls[0][0] is message
    assert calls[0][1] is state


def test_admin_help_delegates_to_help_handler(monkeypatch):
    state = FakeState("AdminBlockReason:waiting", {"ticket_id": 7})
    message = FakeMessage()
    calls = []

    async def fake_help(*args):
        calls.append(args)

    monkeypatch.setattr(user_handlers, "help_message", fake_help)

    asyncio.run(admin_handlers.admin_help_command(message, state, object()))

    assert len(calls) == 1
    assert calls[0][0] is message
    assert calls[0][1] is state


def test_admin_callback_middleware_clears_stale_admin_state(monkeypatch) -> None:
    monkeypatch.setattr(admin_handlers, "settings", SimpleNamespace(admin_ids=(100,)))
    state = FakeState("AdminReply:waiting", {"ticket_id": 7})
    seen_states = []

    async def handler(event, data):
        seen_states.append(state.current_state)
        return "handled"

    result = asyncio.run(
        admin_handlers.AdminCallbackStateResetMiddleware()(
            handler,
            SimpleNamespace(from_user=SimpleNamespace(id=100), data="adm:list:all:0"),
            {"state": state},
        )
    )

    assert result == "handled"
    assert state.cleared
    assert seen_states == [None]


def test_admin_callback_middleware_keeps_non_admin_state(monkeypatch) -> None:
    monkeypatch.setattr(admin_handlers, "settings", SimpleNamespace(admin_ids=(100,)))
    state = FakeState("FeedbackForm:message", {"category": "bug"})

    async def handler(event, data):
        return state.current_state

    result = asyncio.run(
        admin_handlers.AdminCallbackStateResetMiddleware()(
            handler,
            SimpleNamespace(from_user=SimpleNamespace(id=200), data="adm:list:all:0"),
            {"state": state},
        )
    )

    assert result == "FeedbackForm:message"
    assert not state.cleared


def test_unknown_admin_command_is_not_consumed_as_form_input():
    message = FakeMessage()

    asyncio.run(admin_handlers.unknown_admin_command(message))

    assert len(message.answers) == 1
    assert "неизвестная команда" in message.answers[0][0].casefold()


def test_admin_my_tickets_command_delegates_to_user_handler(monkeypatch):
    state = FakeState("AdminReply:waiting", {"ticket_id": 7})
    message = FakeMessage()
    calls = []

    async def fake_my_tickets(*args):
        calls.append(args)

    monkeypatch.setattr(user_handlers, "my_tickets", fake_my_tickets)

    db = object()
    asyncio.run(admin_handlers.admin_user_tickets(message, state, db))

    assert len(calls) == 1
    assert calls[0][0] is message
    assert calls[0][1] is state
    assert calls[0][2] is db
    assert state.current_state == "AdminReply:waiting"


def test_admin_new_ticket_button_delegates_to_user_handler(monkeypatch):
    state = FakeState("AdminReply:waiting", {"ticket_id": 7})
    message = FakeMessage()
    calls = []

    async def fake_new_ticket(*args):
        calls.append(args)

    monkeypatch.setattr(user_handlers, "new_ticket_from_menu", fake_new_ticket)

    asyncio.run(admin_handlers.admin_new_ticket(message, state))

    assert calls == [(message, state)]
