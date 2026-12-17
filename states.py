from aiogram.fsm.state import State, StatesGroup


class FeedbackForm(StatesGroup):
    site_username = State()
    context = State()
    message = State()
    attachment = State()
    confirm = State()


class AdminReply(StatesGroup):
    waiting = State()


class AdminSearch(StatesGroup):
    waiting = State()


class UserReply(StatesGroup):
    waiting = State()


class AdminBlockReason(StatesGroup):
    waiting = State()


class AdminManualBlock(StatesGroup):
    user_id = State()


class AdminManualBlockReason(StatesGroup):
    waiting = State()


class AdminManualUnblock(StatesGroup):
    user_id = State()
