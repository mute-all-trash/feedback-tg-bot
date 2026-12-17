from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton

from constants import CATEGORIES, STATUSES


def main_menu(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="✍️ Написать обращение")],
        [KeyboardButton(text="📨 Мои обращения"), KeyboardButton(text="ℹ️ Помощь")],
    ]
    if is_admin:
        rows.append([KeyboardButton(text="🛠 Режим администратора")])
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        input_field_placeholder="Выберите действие...",
    )


def categories_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=CATEGORIES[key]["button"], callback_data=f"form:category:{key}")]
        for key in CATEGORIES
    ]
    rows.append([InlineKeyboardButton(text="↩️ В меню", callback_data="user:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def skip_context_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пропустить", callback_data=f"form:skip_context:{token}")],
        [InlineKeyboardButton(text="Отменить", callback_data=f"form:cancel:{token}")],
    ])


def attachment_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Без вложения", callback_data=f"form:skip_attachment:{token}")],
        [InlineKeyboardButton(text="Отменить", callback_data=f"form:cancel:{token}")],
    ])


def confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Отправить администрации", callback_data=f"form:submit:{token}")],
        [InlineKeyboardButton(text="✖️ Отменить", callback_data=f"form:cancel:{token}")],
    ])


def after_submit_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📨 Мои обращения", callback_data="user:my")],
        [InlineKeyboardButton(text="✍️ Новое обращение", callback_data="user:new")],
    ])


def user_ticket_keyboard(
    ticket_id: int,
    has_attachment: bool = False,
    show_full: bool = False,
    show_history: bool = False,
    can_reply: bool = True,
) -> InlineKeyboardMarkup:
    rows = []
    if can_reply:
        rows.append([
            InlineKeyboardButton(text="💬 Ответить администрации", callback_data=f"user:reply:{ticket_id}")
        ])
    extras = []
    if has_attachment:
        extras.append(InlineKeyboardButton(text="📎 Вложение", callback_data=f"user:attach:{ticket_id}"))
    if show_full:
        extras.append(InlineKeyboardButton(text="📄 Полный текст", callback_data=f"user:full:{ticket_id}"))
    if show_history:
        extras.append(InlineKeyboardButton(text="💬 Вся переписка", callback_data=f"user:history:{ticket_id}"))
    if extras:
        rows.append(extras)
    rows.append([InlineKeyboardButton(text="📨 К моим обращениям", callback_data="user:my")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def user_tickets_keyboard(tickets: list[dict], page: int, total: int, page_size: int = 6) -> InlineKeyboardMarkup:
    rows = []
    for ticket in tickets:
        category = CATEGORIES.get(ticket["category"], {}).get("title", ticket["category"])
        status = STATUSES.get(ticket["status"], ticket["status"])
        label = f"{ticket['public_id']} · {category} · {status}"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"user:view:{ticket['id']}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"user:my:{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"user:my:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_dashboard_keyboard(suspicious_count: int = 0) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="🆕 Новые", callback_data="adm:list:new:0"), InlineKeyboardButton(text="🛠 В работе", callback_data="adm:list:progress:0")],
        [InlineKeyboardButton(text="✅ Отвеченные", callback_data="adm:list:answered:0"), InlineKeyboardButton(text="📦 Архив", callback_data="adm:list:archive:0")],
        [InlineKeyboardButton(text="📚 Все обращения", callback_data="adm:list:all:0")],
        [InlineKeyboardButton(text=f"🛡 Подозрительная активность · {suspicious_count}", callback_data="adm:suspicious:0")],
        [InlineKeyboardButton(text="🚫 Блокировать по Telegram ID", callback_data="adm:block_id")],
        [InlineKeyboardButton(text="🔓 Разблокировать по Telegram ID", callback_data="adm:unblock_id")],
        [InlineKeyboardButton(text="🔎 Поиск", callback_data="adm:search"), InlineKeyboardButton(text="📤 Выгрузить CSV", callback_data="adm:export")],
    ]
    for key in CATEGORIES:
        rows.append([InlineKeyboardButton(text=f"{CATEGORIES[key]['button']} · тема", callback_data=f"adm:list:cat_{key}:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_list_keyboard(tickets: list[dict], filter_key: str, page: int, total: int, page_size: int = 6) -> InlineKeyboardMarkup:
    rows = []
    for ticket in tickets:
        category = CATEGORIES.get(ticket["category"], {}).get("title", ticket["category"])
        status = STATUSES.get(ticket["status"], ticket["status"])
        label = f"{ticket['public_id']} · {category} · {status}"
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"adm:view:{ticket['id']}:{filter_key}:{page}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:list:{filter_key}:{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:list:{filter_key}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="🏠 Панель", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_ticket_keyboard(
    ticket_id: int,
    filter_key: str,
    page: int,
    status: str,
    has_attachment: bool = False,
    show_full: bool = False,
    show_history: bool = False,
    user_blocked: bool = False,
    has_failed_reply: bool = False,
    temp_restricted: bool = False,
    has_failed_notification: bool = False,
) -> InlineKeyboardMarkup:
    rows = []
    if status != "ARCHIVED":
        rows.append([InlineKeyboardButton(text="💬 Ответить пользователю", callback_data=f"adm:reply:{ticket_id}")])
    if user_blocked:
        rows.append([InlineKeyboardButton(text="🔓 Разблокировать пользователя", callback_data=f"adm:unblock:{ticket_id}:{filter_key}:{page}")])
    else:
        rows.append([InlineKeyboardButton(text="🚫 Заблокировать пользователя", callback_data=f"adm:block:{ticket_id}:{filter_key}:{page}")])
    if temp_restricted:
        rows.append([InlineKeyboardButton(text="⏱ Снять временное ограничение", callback_data=f"adm:tempclear:{ticket_id}:{filter_key}:{page}")])
    if has_failed_reply:
        rows.append([InlineKeyboardButton(text="🔁 Повторить недоставленный ответ", callback_data=f"adm:retry_reply:{ticket_id}:{filter_key}:{page}")])
    if has_failed_notification:
        rows.append([InlineKeyboardButton(text="🔔 Повторить уведомления", callback_data=f"adm:retry_notification:{ticket_id}:{filter_key}:{page}")])
    extras = []
    if has_attachment:
        extras.append(InlineKeyboardButton(text="📎 Вложение", callback_data=f"adm:attach:{ticket_id}"))
    if show_full:
        extras.append(InlineKeyboardButton(text="📄 Полный текст", callback_data=f"adm:full:{ticket_id}"))
    if show_history:
        extras.append(InlineKeyboardButton(text="💬 Переписка", callback_data=f"adm:history:{ticket_id}"))
    if extras:
        rows.append(extras)
    if status == "ARCHIVED":
        rows.append([InlineKeyboardButton(text="♻️ Вернуть из архива", callback_data=f"adm:status:{ticket_id}:IN_PROGRESS:{filter_key}:{page}")])
    else:
        if status != "IN_PROGRESS":
            rows.append([InlineKeyboardButton(text="🛠 Взять в работу", callback_data=f"adm:status:{ticket_id}:IN_PROGRESS:{filter_key}:{page}")])
        if status != "ANSWERED":
            rows.append([InlineKeyboardButton(text="✅ Отметить отвеченным", callback_data=f"adm:status:{ticket_id}:ANSWERED:{filter_key}:{page}")])
        rows.append([InlineKeyboardButton(text="📦 В архив", callback_data=f"adm:status:{ticket_id}:ARCHIVED:{filter_key}:{page}")])
    rows.append([InlineKeyboardButton(text="↩️ К списку", callback_data=f"adm:list:{filter_key}:{page}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Отмена", callback_data="adm:cancel_state")]
    ])


def search_results_keyboard(tickets: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for ticket in tickets:
        category = CATEGORIES.get(ticket["category"], {}).get("title", ticket["category"])
        status = STATUSES.get(ticket["status"], ticket["status"])
        rows.append([InlineKeyboardButton(
            text=f"{ticket['public_id']} · {category} · {status}"[:64],
            callback_data=f"adm:view:{ticket['id']}:all:0",
        )])
    rows.append([InlineKeyboardButton(text="🏠 Панель", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)



def admin_suspicious_list_keyboard(
    events: list[dict], page: int, total: int, page_size: int = 8, show_all: bool = False
) -> InlineKeyboardMarkup:
    rows = []
    for event in events:
        event_label = {
            "rapid_ticket_submission": "частая отправка обращений",
            "repeated_message_flood": "повтор сообщений",
            "button_flood": "флуд кнопками",
            "duplicate_followup": "дубликат сообщения",
            "followup_message_flood": "частые сообщения",
            "followup_message_quota": "лимит сообщений",
            "incoming_message_quota": "много входящих сообщений",
            "callback_rate_flood": "флуд кнопками",
        }.get(event["event_type"], event["event_type"])
        status = "✓" if event.get("reviewed") else "•"
        label = f"{status} {event['user_id']} · {event_label} · #{event['id']}"
        rows.append([InlineKeyboardButton(
            text=label[:64], callback_data=f"adm:spam:view:{event['id']}:{page}"
        )])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:suspicious:{'all:' if show_all else ''}{page - 1}"))
    if (page + 1) * page_size < total:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:suspicious:{'all:' if show_all else ''}{page + 1}"))
    if nav:
        rows.append(nav)
    if not show_all:
        rows.append([InlineKeyboardButton(text="📜 Показать проверенные тоже", callback_data="adm:suspicious:all:0")])
    rows.append([InlineKeyboardButton(text="🚫 Блокировать по Telegram ID", callback_data="adm:block_id")])
    rows.append([InlineKeyboardButton(text="🏠 Панель", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_suspicious_detail_keyboard(
    user_id: int,
    event_id: int,
    page: int,
    user_blocked: bool,
    temp_restricted: bool,
) -> InlineKeyboardMarkup:
    rows = []
    if user_blocked:
        rows.append([InlineKeyboardButton(text="🔓 Разблокировать пользователя", callback_data=f"adm:spam:unblock:{user_id}:{event_id}:{page}")])
    else:
        rows.append([InlineKeyboardButton(text="🚫 Заблокировать пользователя", callback_data=f"adm:spam:block:{user_id}:{event_id}:{page}")])
    if temp_restricted:
        rows.append([InlineKeyboardButton(text="⏱ Снять временное ограничение", callback_data=f"adm:spam:clear:{user_id}:{event_id}:{page}")])
    rows.append([InlineKeyboardButton(text="✅ Отметить событие проверенным", callback_data=f"adm:spam:review:{event_id}:{page}")])
    rows.append([InlineKeyboardButton(text="↩️ К подозрительной активности", callback_data=f"adm:suspicious:{page}")])
    rows.append([InlineKeyboardButton(text="🏠 Панель", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
