import asyncio

import handlers.admin as admin_handlers


class FakeState:
    def __init__(self, state=None, data=None):
        self.current_state = state
        self.data = dict(data or {})

    async def get_state(self):
        return self.current_state

    async def clear(self):
        self.current_state = None
        self.data.clear()


class FakeMessage:
    def __init__(self):
        self.answers = []

    async def answer(self, text):
        self.answers.append(text)


def test_admin_cancel_preempts_pending_reply_and_returns_to_dashboard(monkeypatch):
    state = FakeState("AdminReply:waiting", {"ticket_id": 123})
    message = FakeMessage()
    dashboard_calls = []

    async def fake_dashboard(target, db):
        dashboard_calls.append((target, db))

    monkeypatch.setattr(admin_handlers, "show_dashboard", fake_dashboard)

    asyncio.run(admin_handlers.cancel_admin_action(message, state, object()))

    assert state.current_state is None
    assert state.data == {}
    assert dashboard_calls and dashboard_calls[0][0] is message
    assert "отменено" in message.answers[0].casefold()


def test_admin_cancel_without_active_state_does_not_open_dashboard(monkeypatch):
    state = FakeState()
    message = FakeMessage()
    dashboard_calls = []

    async def fake_dashboard(target, db):
        dashboard_calls.append((target, db))

    monkeypatch.setattr(admin_handlers, "show_dashboard", fake_dashboard)

    asyncio.run(admin_handlers.cancel_admin_action(message, state, object()))

    assert not dashboard_calls
    assert "нет активного действия" in message.answers[0].casefold()
