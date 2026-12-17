from __future__ import annotations

import logging
from html import escape

from aiogram import Bot, F, Router
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, FSInputFile, CallbackQuery, Message

from config import Settings, settings
from constants import CATEGORIES, STATUSES, MESSAGE_PREVIEW_CHARS, HISTORY_MESSAGE_PREVIEW_CHARS
from backup_utils import new_backup_path, prune_backup_files
from db import ArchivedTicketError, Database, format_local
from keyboards import (
    admin_dashboard_keyboard,
    admin_list_keyboard,
    admin_ticket_keyboard,
    cancel_admin_keyboard,
    search_results_keyboard,
    admin_suspicious_list_keyboard,
    admin_suspicious_detail_keyboard,
)
from states import (
    AdminBlockReason, AdminReply, AdminSearch,
    AdminManualBlock, AdminManualBlockReason, AdminManualUnblock,
)
from text_utils import escape_limited, split_plain_text
from notifications import deliver_pending_admin_notifications, deliver_pending_admin_replies

logger = logging.getLogger(__name__)
router = Router(name="admin")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
ADMIN_PAGE_SIZE = 6
CONTEXT_PREVIEW_CHARS = 300
MAX_TELEGRAM_ID = 9_223_372_036_854_775_807


def _is_admin(event) -> bool:
    user = getattr(event, "from_user", None)
    return bool(user and user.id in settings.admin_ids)


class AdminCallbackStateResetMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        if _is_admin(event):
            state = data.get("state")
            if state is not None:
                await state.clear()
        return await handler(event, data)


router.callback_query.outer_middleware(AdminCallbackStateResetMiddleware())


def _category_label(key: str) -> str:
    return CATEGORIES.get(key, {}).get("title", key)


def _parse_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def dashboard_text(counts: dict[str, int], suspicious_count: int = 0) -> str:
    return (
        "<b>🛠 Панель администрации</b>\n\n"
        f"🆕 Новые: <b>{counts['NEW']}</b>\n"
        f"🛠 В работе: <b>{counts['IN_PROGRESS']}</b>\n"
        f"✅ Отвеченные: <b>{counts['ANSWERED']}</b>\n"
        f"📦 В архиве: <b>{counts['ARCHIVED']}</b>\n"
        f"<b>Всего обращений: {counts['ALL']}</b>\n"
        f"🛡 Непроверенные события антиспама: <b>{suspicious_count}</b>\n\n"
        "Выберите очередь, категорию или действие."
    )


async def show_dashboard(message: Message, db: Database) -> None:
    counts = await db.get_counts()
    suspicious_count = await db.count_unreviewed_suspicious_activity()
    await message.answer(
        dashboard_text(counts, suspicious_count),
        reply_markup=admin_dashboard_keyboard(suspicious_count),
    )


async def _edit_or_send(target, text: str, markup) -> None:
    if hasattr(target, "edit_text"):
        try:
            await target.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc):
                return
            logger.debug("Не удалось обновить сообщение на месте: %s", exc)
        except TelegramAPIError as exc:
            logger.debug("Не удалось обновить сообщение на месте: %s", exc)
    await target.answer(text, reply_markup=markup)


async def show_ticket_list(target, db: Database, filter_key: str, page: int, edit: bool = True) -> None:
    page = max(0, page)
    tickets, total = await db.list_tickets(filter_key, page, page_size=ADMIN_PAGE_SIZE)
    if not tickets and page > 0 and total > 0:
        page = (total - 1) // ADMIN_PAGE_SIZE
        tickets, total = await db.list_tickets(filter_key, page, page_size=ADMIN_PAGE_SIZE)
    title_map = {
        "new": "Новые обращения",
        "progress": "Обращения в работе",
        "answered": "Отвеченные обращения",
        "archive": "Архив обращений",
        "all": "Все обращения",
    }
    title = title_map.get(filter_key, f"Тема: {_category_label(filter_key[4:])}" if filter_key.startswith("cat_") else "Обращения")
    if not tickets:
        text = f"<b>{escape(title)}</b>\n\nВ этой очереди пока нет обращений."
    else:
        text = f"<b>{escape(title)}</b>\nНайдено: {total} · Страница: {page + 1}\n\nВыберите обращение:"
    markup = admin_list_keyboard(tickets, filter_key, page, total, ADMIN_PAGE_SIZE)
    if edit:
        await _edit_or_send(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


def render_ticket(
    ticket: dict, messages: list[dict], settings: Settings,
    user_block: dict | None = None, user_temp: dict | None = None,
    notification_failures: int = 0,
    failed_notifications: list[dict] | None = None,
) -> str:
    history_lines = []
    for item in messages[-4:]:
        sender = "👤 Участник" if item["sender_type"] == "user" else "🛡 Администрация"
        delivery_note = ""
        if item["sender_type"] == "admin" and item.get("delivery_status") != "sent":
            delivery_status = item.get("delivery_status")
            if delivery_status == "failed":
                delivery_note = (
                    f"\n⚠️ <i>Ответ не доставлен · попыток: "
                    f"{max(0, int(item.get('delivery_attempts') or 0))}</i>"
                )
                if item.get("delivery_error"):
                    delivery_note += f"\nПричина: {escape_limited(item['delivery_error'], 160)}"
                if item.get("next_attempt_at"):
                    retry_at = format_local(
                        item["next_attempt_at"], settings.utc_offset_minutes
                    )
                    delivery_note += f"\nСледующая попытка: {escape(retry_at)}"
            elif delivery_status == "sending":
                delivery_note = "\n⏳ <i>Ответ сейчас отправляется</i>"
            else:
                delivery_note = "\n⏳ <i>Ответ ожидает отправки</i>"
        history_lines.append(
            f"\n\n<b>{sender}:</b>\n{escape_limited(item['body'], HISTORY_MESSAGE_PREVIEW_CHARS)}{delivery_note}"
        )
    tg_username = f"@{escape(ticket['telegram_username'])}" if ticket.get("telegram_username") else "не указан"
    attachment = "Да" if ticket.get("attachment_file_id") else "Нет"
    access_status = "\n<b>Доступ к боту:</b> 🚫 Заблокирован"
    if user_block:
        access_status += f"\n<b>Причина:</b> {escape_limited(user_block.get('reason') or 'Не указана', 400)}"
    elif user_temp:
        until = format_local(user_temp.get("restricted_until"), settings.utc_offset_minutes)
        access_status = f"\n<b>Доступ к боту:</b> ⏳ Временно ограничен до {escape(until)}"
    else:
        access_status = "\n<b>Доступ к боту:</b> ✅ Активен"
    text = (
        f"<b>📨 {escape(ticket['public_id'])}</b>\n\n"
        f"<b>Тема:</b> {escape(_category_label(ticket['category']))}\n"
        f"<b>Статус:</b> {escape(STATUSES.get(ticket['status'], ticket['status']))}\n"
        f"<b>Ник на сайте:</b> {escape(ticket['site_username'])}\n"
        f"<b>Telegram:</b> {tg_username} · <code>{ticket['user_id']}</code>\n"
        f"<b>Имя:</b> {escape(ticket.get('telegram_name') or 'не указано')}"
        f"{access_status}\n"
        f"<b>Ответственный admin ID:</b> {('<code>' + str(ticket['assigned_admin_id']) + '</code>') if ticket.get('assigned_admin_id') else 'не назначен'}\n"
        f"<b>Создано:</b> {escape(format_local(ticket['created_at'], settings.utc_offset_minutes))}\n"
        f"<b>Контекст:</b> {escape_limited(ticket.get('context') or '-', CONTEXT_PREVIEW_CHARS)}\n"
        f"<b>Вложение:</b> {attachment}\n\n"
        f"<b>Сообщение участника:</b>\n{escape_limited(ticket['message'], MESSAGE_PREVIEW_CHARS)}"
        + "".join(history_lines)
    )
    if notification_failures:
        text += (
            f"\n\n⚠️ <i>Не доставлено уведомлений администраторам: "
            f"{notification_failures}. Нажмите кнопку ниже для повтора.</i>"
        )
        event_labels = {
            "ticket_created": "Новое обращение",
            "ticket_attachment": "Вложение",
            "ticket_followup": "Дополнительное сообщение",
        }
        details = []
        for item in (failed_notifications or [])[:3]:
            event_label = event_labels.get(item.get("event_type"), "Уведомление")
            line = (
                f"\n• {event_label} · получатель "
                f"<code>{escape(str(item.get('recipient_id', 'не указан')))}</code> · "
                f"попыток: {max(0, int(item.get('attempts') or 0))}"
            )
            if item.get("last_error"):
                line += f"\n  Причина: {escape_limited(item['last_error'], 160)}"
            if item.get("next_attempt_at"):
                retry_at = format_local(
                    item["next_attempt_at"], settings.utc_offset_minutes
                )
                line += f"\n  Следующая попытка: {escape(retry_at)}"
            details.append(line)
        if details:
            text += "\n\n<b>Подробности ошибок:</b>" + "".join(details)
        if notification_failures > len(details):
            text += f"\n… и ещё {notification_failures - len(details)}"
    return text


async def prepare_ticket_view(
    ticket: dict,
    db: Database,
    settings: Settings,
    filter_key: str,
    page: int,
) -> tuple[str, object]:
    messages = await db.get_all_messages(ticket["id"])
    user_block = await db.get_user_block(ticket["user_id"])
    user_temp = await db.get_user_temp_restriction(ticket["user_id"])
    notification_failures = await db.count_failed_notification_outbox(ticket["id"])
    failed_notifications = await db.get_failed_notification_outbox(ticket["id"], limit=3)
    text = render_ticket(
        ticket, messages, settings, user_block, user_temp,
        notification_failures=notification_failures,
        failed_notifications=failed_notifications,
    )
    markup = admin_ticket_keyboard(
        ticket["id"],
        filter_key,
        page,
        ticket["status"],
        has_attachment=bool(ticket.get("attachment_file_id")),
        show_full=(
            len(ticket.get("message") or "") > MESSAGE_PREVIEW_CHARS
            or len(ticket.get("context") or "") > CONTEXT_PREVIEW_CHARS
        ),
        show_history=bool(messages),
        user_blocked=bool(user_block),
        temp_restricted=bool(user_temp),
        has_failed_reply=any(
            item["sender_type"] == "admin" and item.get("delivery_status") == "failed"
            for item in messages
        ),
        has_failed_notification=notification_failures > 0,
    )
    return text, markup


async def _get_callback_ticket(callback: CallbackQuery, db: Database) -> dict | None:
    parts = (callback.data or "").split(":")
    ticket_id = _parse_int(parts[2]) if len(parts) > 2 else None
    if ticket_id is None:
        await callback.answer("Обращение не найдено", show_alert=True)
        return None
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await callback.answer("Обращение не найдено", show_alert=True)
        return None
    return ticket


async def _send_plain_chunks(target: Message, text: str) -> None:
    for chunk in split_plain_text(text):
        await target.answer(chunk, parse_mode=None)


@router.message(Command("admin"), _is_admin)
async def admin_command(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await show_dashboard(message, db)


@router.message(F.text == "🛠 Режим администратора", _is_admin)
async def admin_mode_button(message: Message, db: Database, state: FSMContext) -> None:
    await state.clear()
    await show_dashboard(message, db)


@router.message(Command("cancel"), _is_admin)
async def cancel_admin_action(message: Message, state: FSMContext, db: Database) -> None:
    """Cancel an in-progress admin form before FSM input handlers can consume it."""
    if await state.get_state() is None:
        await message.answer("Сейчас нет активного действия для отмены.")
        return
    await state.clear()
    await message.answer("Текущее действие отменено.")
    await show_dashboard(message, db)


@router.message(Command("backup"), _is_admin)
async def admin_backup_command(message: Message, db: Database, settings: Settings) -> None:
    backup_directory = settings.database_path.parent / "backups"
    backup_path = new_backup_path(backup_directory)

    # Free space before the full database copy is created. If creation fails,
    # one previous verified backup is still retained.
    try:
        prune_backup_files(backup_directory, keep=1)
    except OSError:
        logger.exception("Не удалось освободить место перед созданием резервной копии")
        await message.answer("Не удалось подготовить место для резервной копии. Старые копии не удалены полностью; проверьте свободное место и права доступа.")
        return

    try:
        await db.backup_to(backup_path)
    except Exception:
        logger.exception("Не удалось создать резервную копию SQLite по запросу администратора %s", message.from_user.id)
        await message.answer("Не удалось создать или проверить резервную копию. Подробности записаны в журнал.")
        return

    try:
        removed = prune_backup_files(backup_path.parent, keep=2)
        if removed:
            logger.info("Удалено старых резервных копий SQLite: %s", len(removed))
    except OSError:
        # Cleanup must never turn a valid new backup into a failed backup.
        logger.exception("Не удалось очистить старые резервные копии SQLite")

    try:
        await message.answer_document(
            FSInputFile(backup_path, filename=backup_path.name),
            caption=(
                "✅ Резервная копия SQLite создана через Online Backup API и прошла integrity_check / foreign_key_check.\n"
                "Храните этот файл в защищённом месте: он содержит обращения и переписку пользователей."
            ),
        )
    except Exception:
        logger.exception("Не удалось отправить резервную копию администратору %s", message.from_user.id)
        await message.answer(
            "Резервная копия создана и проверена, но Telegram не принял файл для отправки. "
            f"Она сохранена локально: {backup_path}"
        )


@router.message(Command("search"), _is_admin)
async def admin_search_command(message: Message, state: FSMContext, db: Database, settings: Settings) -> None:
    await state.clear()
    raw = (message.text or "").partition(" ")[2].strip()
    if not raw:
        await message.answer(
            "🔎 <b>Поиск обращений</b>\n\n"
            "Использование:\n"
            "<code>/search 123456789</code> - все обращения пользователя по Telegram ID.\n"
            "<code>/search FB-000042</code> - обращение по номеру.\n"
            "<code>/search ticket 42</code> - обращение по внутреннему номеру.\n\n"
            "Команда доступна только администраторам."
        )
        return

    parts = raw.split(maxsplit=1)
    mode = parts[0].casefold()
    value = parts[1].strip() if len(parts) > 1 else ""

    if mode in {"user", "id", "userid"}:
        if not value.isdigit() or not (0 < int(value) <= MAX_TELEGRAM_ID):
            await message.answer("Укажите корректный Telegram ID: <code>/search user 123456789</code>")
            return
        user_id = int(value)
        tickets = await db.search_tickets_by_user_id(user_id, limit=10)
        if not tickets:
            block = await db.get_user_block(user_id)
            temp = await db.get_user_temp_restriction(user_id)
            status = "🚫 Пользователь заблокирован вручную." if block else (
                "⏳ Пользователь временно ограничен антиспамом." if temp else "Пользователь не заблокирован."
            )
            await message.answer(
                f"Для Telegram ID <code>{user_id}</code> обращений не найдено.\n{status}\n\n"
                "Для ручной блокировки без обращения используйте пункт «Блокировать по Telegram ID» в /admin."
            )
            return
        count = await db.count_user_tickets(user_id)
        block = await db.get_user_block(user_id)
        temp = await db.get_user_temp_restriction(user_id)
        status = "🚫 Ручная блокировка" if block else ("⏳ Временное ограничение" if temp else "✅ Доступ активен")
        await message.answer(
            f"🔎 <b>Обращения пользователя</b>\nTelegram ID: <code>{user_id}</code>\n"
            f"Всего обращений: <b>{count}</b> · Доступ: {status}\n"
            "Показаны последние 10 обращений:",
            reply_markup=search_results_keyboard(tickets),
        )
        return

    if mode in {"ticket", "appeal", "номер"}:
        if not value:
            await message.answer("Укажите номер: <code>/search ticket 42</code> или <code>/search FB-000042</code>.")
            return
        ticket_query = value.strip().upper()
        if ticket_query.isdigit():
            if len(ticket_query) > 19 or int(ticket_query) > MAX_TELEGRAM_ID:
                await message.answer("Внутренний номер обращения должен быть целым числом не больше 19 цифр.")
                return
            ticket = await db.get_ticket(int(ticket_query))
        else:
            ticket = await db.get_ticket_by_public_id(ticket_query)
        if not ticket:
            await message.answer(f"Обращение <code>{escape(value)}</code> не найдено.")
            return
        text, markup = await prepare_ticket_view(ticket, db, settings, "all", 0)
        await message.answer(text, reply_markup=markup)
        return

    if raw.isdigit():
        user_id = int(raw)
        if not (0 < user_id <= MAX_TELEGRAM_ID):
            await message.answer("Telegram ID должен быть положительным числом не больше 19 цифр.")
            return
        tickets = await db.search_tickets_by_user_id(user_id, limit=10)
        if not tickets:
            block = await db.get_user_block(user_id)
            temp = await db.get_user_temp_restriction(user_id)
            status = "🚫 Пользователь заблокирован вручную." if block else (
                "⏳ Пользователь временно ограничен антиспамом." if temp else "Пользователь не заблокирован."
            )
            await message.answer(
                f"Для Telegram ID <code>{user_id}</code> обращений не найдено.\n{status}\n\n"
                "Для ручной блокировки без обращения используйте пункт «Блокировать по Telegram ID» в /admin."
            )
            return
        count = await db.count_user_tickets(user_id)
        block = await db.get_user_block(user_id)
        temp = await db.get_user_temp_restriction(user_id)
        status = "🚫 Ручная блокировка" if block else ("⏳ Временное ограничение" if temp else "✅ Доступ активен")
        await message.answer(
            f"🔎 <b>Обращения пользователя</b>\nTelegram ID: <code>{user_id}</code>\n"
            f"Всего обращений: <b>{count}</b> · Доступ: {status}\n"
            "Показаны последние 10 обращений:",
            reply_markup=search_results_keyboard(tickets),
        )
        return

    ticket = await db.get_ticket_by_public_id(raw.upper())
    if ticket:
        text, markup = await prepare_ticket_view(ticket, db, settings, "all", 0)
        await message.answer(text, reply_markup=markup)
        return

    tickets = await db.search_tickets(raw, limit=10)
    if tickets:
        await message.answer(
            f"🔎 Найдено обращений: <b>{len(tickets)}</b> (показаны первые 10).",
            reply_markup=search_results_keyboard(tickets),
        )
        return
    await message.answer(
        "Ничего не найдено. Для поиска по Telegram ID используйте /search 123456789, "
        "по номеру обращения - /search FB-000042."
    )


@router.message(Command("start"), _is_admin)
async def admin_start_command(message: Message, state: FSMContext, settings: Settings, bot: Bot, db: Database) -> None:
    """Let /start reset an admin FSM instead of treating it as user input."""
    from handlers.user import start as user_start

    await user_start(message, state, settings, bot, db)


@router.message(F.text == "ℹ️ Помощь", _is_admin)
@router.message(Command("help"), _is_admin)
async def admin_help_command(message: Message, state: FSMContext, settings: Settings) -> None:
    """Route /help before broad administrative FSM input handlers."""
    from handlers.user import help_message

    await help_message(message, state, settings)


@router.message(Command("my"), _is_admin)
@router.message(F.text == "📨 Мои обращения", _is_admin)
async def admin_user_tickets(message: Message, state: FSMContext, db: Database) -> None:
    """Keep the user's own-ticket menu action out of administrative FSM input."""
    from handlers.user import my_tickets

    await my_tickets(message, state, db)


@router.message(F.text == "✍️ Написать обращение", _is_admin)
async def admin_new_ticket(message: Message, state: FSMContext) -> None:
    """Start the regular user form instead of treating its button as an admin reply."""
    from handlers.user import new_ticket_from_menu

    await new_ticket_from_menu(message, state)


@router.message(F.text.startswith("/"), _is_admin)
async def unknown_admin_command(message: Message) -> None:
    await message.answer(
        "Неизвестная команда. Используйте /help для справки или /cancel, "
        "чтобы отменить текущее действие."
    )


@router.callback_query(F.data == "adm:home", _is_admin)
async def admin_home(callback: CallbackQuery, db: Database, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    counts = await db.get_counts()
    suspicious_count = await db.count_unreviewed_suspicious_activity()
    text = dashboard_text(counts, suspicious_count)
    await _edit_or_send(callback.message, text, admin_dashboard_keyboard(suspicious_count))


@router.callback_query(F.data.startswith("adm:suspicious:"), _is_admin)
async def admin_suspicious_list(callback: CallbackQuery, db: Database) -> None:
    parts = (callback.data or "").split(":")
    show_all = len(parts) >= 4 and parts[2] == "all"
    page = _parse_int(parts[3] if show_all and len(parts) > 3 else parts[2] if len(parts) > 2 else "0") or 0
    events, total = await db.list_suspicious_activity(page, 8, unreviewed_only=not show_all)
    title = "🛡 <b>Подозрительная активность</b>"
    if show_all:
        title += "\n<i>Включая уже проверенные события</i>"
    title += f"\nСобытий: <b>{total}</b> · Страница: <b>{page + 1}</b>\n\n"
    if events:
        lines = []
        for item in events:
            label = {
                "rapid_ticket_submission": "Частая отправка обращений",
                "repeated_message_flood": "Повтор одинаковых сообщений",
                "button_flood": "Флуд кнопками",
                "duplicate_followup": "Повтор дополнительного сообщения",
                "followup_message_flood": "Слишком частые сообщения",
                "followup_message_quota": "Превышен лимит сообщений",
                "incoming_message_quota": "Слишком много входящих сообщений",
                "callback_rate_flood": "Флуд inline-кнопками",
            }.get(item["event_type"], item["event_type"])
            review = "проверено" if item.get("reviewed") else "требует проверки"
            severity = "высокий риск" if item.get("severity") == "high" else "средний риск"
            lines.append(
                f"• <code>#{item['id']}</code> · ID <code>{item['user_id']}</code> · "
                f"{escape(label)} · {escape(severity)} · {escape(review)}"
            )
        title += "\n".join(lines) + "\n\nВыберите событие для просмотра и действий."
    else:
        title += "Новых событий нет."
    await callback.answer()
    await _edit_or_send(
        callback.message, title,
        admin_suspicious_list_keyboard(events, page, total, 8, show_all),
    )


@router.callback_query(F.data.startswith("adm:spam:view:"), _is_admin)
async def admin_suspicious_detail(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    event_id = _parse_int(parts[3]) if len(parts) > 3 else None
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    event = await db.get_suspicious_activity(event_id) if event_id else None
    if not event:
        await callback.answer("Событие не найдено.", show_alert=True)
        return
    user_id = int(event["user_id"])
    summary = await db.get_user_security_summary(user_id)
    user_block = await db.get_user_block(user_id)
    temp = await db.get_user_temp_restriction(user_id)
    created = format_local(event["created_at"], settings.utc_offset_minutes)
    event_names = {
        "rapid_ticket_submission": "Повторная отправка обращения до истечения лимита",
        "repeated_message_flood": "Повтор одинаковых сообщений",
        "button_flood": "Слишком частые нажатия одной кнопки",
        "duplicate_followup": "Повтор дополнительного сообщения",
        "followup_message_flood": "Превышение интервала между сообщениями",
        "followup_message_quota": "Превышение лимита сообщений за период",
        "incoming_message_quota": "Слишком много входящих сообщений за короткий период",
        "callback_rate_flood": "Более 20 нажатий inline-кнопок за 10 секунд",
    }
    status = "✅ Проверено" if event.get("reviewed") else "⚠️ Ожидает проверки"
    severity = "Высокий" if event.get("severity") == "high" else "Средний"
    restriction_text = "Нет"
    if temp:
        restriction_text = f"До {format_local(temp['restricted_until'], settings.utc_offset_minutes)}"
    elif event.get("restriction_seconds"):
        restriction_text = f"Срабатывало ранее: {int(event['restriction_seconds']) // 60} мин."
    block_text = "🚫 Постоянная блокировка активна" if user_block else "✅ Не заблокирован вручную"
    lines = [
        "🛡 <b>Карточка подозрительной активности</b>",
        f"Событие: <code>#{event['id']}</code>",
        f"Пользователь: <code>{user_id}</code>",
        f"Тип: <b>{escape(event_names.get(event['event_type'], event['event_type']))}</b>",
        f"Подробности: {escape(event['details'])}",
        f"Приоритет: <b>{severity}</b>",
        f"Время: {escape(created)}",
        f"Статус проверки: {status}",
        "",
        "<b>Сводка пользователя</b>",
        f"Срабатываний антиспама за 24 часа: <b>{summary['events_24h']}</b>",
        f"Обращений в базе: <b>{summary['tickets']}</b>",
        f"Ручная блокировка: {block_text}",
        f"Автоматическое ограничение: {escape(restriction_text)}",
    ]
    if user_block:
        lines.append(f"Причина ручной блокировки: {escape(user_block.get('reason') or 'не указана')}")
    lines.append("\nПоследние события:")
    for item in summary["events"][:5]:
        item_time = format_local(item["created_at"], settings.utc_offset_minutes)
        lines.append(f"• #{item['id']} · {escape(item['event_type'])} · {escape(item_time)}")
    await callback.answer()
    await _edit_or_send(
        callback.message, "\n".join(lines),
        admin_suspicious_detail_keyboard(user_id, event_id, max(0, page or 0), bool(user_block), bool(temp)),
    )


@router.callback_query(F.data == "adm:block_id", _is_admin)
async def start_manual_block_by_id(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AdminManualBlock.user_id)
    await callback.answer()
    await callback.message.answer(
        "🚫 <b>Ручная блокировка пользователя</b>\n\n"
        "Отправьте числовой Telegram ID пользователя. Это можно сделать даже без существующего обращения.",
        reply_markup=cancel_admin_keyboard(),
    )


@router.message(AdminManualBlock.user_id, _is_admin)
async def receive_manual_block_user_id(message: Message, state: FSMContext, settings: Settings) -> None:
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit() or int(raw_id) <= 0 or int(raw_id) > 9_223_372_036_854_775_807:
        await message.answer("Отправьте корректный положительный Telegram ID (не более 19 цифр).")
        return
    user_id = int(raw_id)
    if user_id in settings.admin_ids:
        await state.clear()
        await message.answer("Блокировка администратора запрещена.")
        return
    await state.update_data(manual_block_user_id=user_id, manual_block_origin="dashboard")
    await state.set_state(AdminManualBlockReason.waiting)
    await message.answer(
        f"Пользователь <code>{user_id}</code>. Теперь укажите причину блокировки (3-500 символов)."
    )


@router.callback_query(F.data.startswith("adm:spam:block:"), _is_admin)
async def start_manual_block_from_suspicious(callback: CallbackQuery, state: FSMContext, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    user_id = _parse_int(parts[3]) if len(parts) > 3 else None
    event_id = _parse_int(parts[4]) if len(parts) > 4 else None
    page = _parse_int(parts[5]) if len(parts) > 5 else 0
    if user_id is None or user_id in settings.admin_ids:
        await callback.answer("Нельзя блокировать администратора или неизвестного пользователя.", show_alert=True)
        return
    await state.clear()
    await state.update_data(
        manual_block_user_id=user_id,
        manual_block_origin="suspicious",
        spam_event_id=event_id,
        spam_page=max(0, page or 0),
    )
    await state.set_state(AdminManualBlockReason.waiting)
    await callback.answer()
    await callback.message.answer(
        f"🚫 Укажите причину ручной блокировки пользователя <code>{user_id}</code> (3-500 символов)."
    )


@router.message(AdminManualBlockReason.waiting, _is_admin)
async def complete_manual_block(message: Message, state: FSMContext, db: Database, bot: Bot, settings: Settings) -> None:
    reason = (message.text or "").strip()
    if len(reason) < 3 or len(reason) > 500:
        await message.answer("Причина должна содержать от 3 до 500 символов.")
        return
    data = await state.get_data()
    user_id = _parse_int(str(data.get("manual_block_user_id", "")))
    if user_id is None or user_id in settings.admin_ids:
        await state.clear()
        await message.answer("Пользователь не найден или это администратор. Начните заново.")
        return
    try:
        changed = await db.block_user(user_id, message.from_user.id, reason)
    except Exception:
        logger.exception("Не удалось вручную заблокировать пользователя %s", user_id)
        await state.clear()
        await message.answer("Не удалось сохранить блокировку. Попробуйте ещё раз.")
        return
    await state.clear()
    if not changed:
        await message.answer(f"Пользователь <code>{user_id}</code> уже заблокирован.")
    else:
        try:
            await bot.send_message(
                user_id,
                "🚫 <b>Доступ к боту ограничен администрацией.</b>\n\n"
                f"<b>Причина:</b> {escape(reason)}\n\n"
                f"По вопросам блокировки: <code>{escape(settings.support_email)}</code>",
            )
        except Exception as exc:
            logger.info("Не удалось уведомить пользователя %s о ручной блокировке: %s", user_id, exc)
        await message.answer(f"✅ Пользователь <code>{user_id}</code> заблокирован вручную. Причина записана в журнал.")
    if data.get("manual_block_origin") == "suspicious" and data.get("spam_event_id"):
        event_id = int(data["spam_event_id"])
        event = await db.get_suspicious_activity(event_id)
        if event:
            await message.answer(
                "Карточка подозрительной активности:",
                reply_markup=admin_suspicious_detail_keyboard(
                    user_id, event_id, int(data.get("spam_page", 0)), True,
                    bool(await db.get_user_temp_restriction(user_id)),
                ),
            )


@router.callback_query(F.data.startswith("adm:spam:unblock:"), _is_admin)
async def admin_unblock_from_suspicious(callback: CallbackQuery, db: Database, bot: Bot, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    user_id = _parse_int(parts[3]) if len(parts) > 3 else None
    event_id = _parse_int(parts[4]) if len(parts) > 4 else None
    page = _parse_int(parts[5]) if len(parts) > 5 else 0
    if user_id is None or user_id in settings.admin_ids:
        await callback.answer("Некорректный пользователь.", show_alert=True)
        return
    changed = await db.unblock_user(user_id, callback.from_user.id)
    cleared_temp = await db.clear_user_temp_restriction(user_id)
    if changed or cleared_temp:
        try:
            await bot.send_message(user_id, "✅ Доступ к боту восстановлен администрацией.")
        except Exception as exc:
            logger.info("Не удалось уведомить пользователя %s о разблокировке: %s", user_id, exc)
    await callback.answer(
        "Доступ пользователя восстановлен." if (changed or cleared_temp)
        else "Активных ограничений нет."
    )
    event = await db.get_suspicious_activity(event_id) if event_id else None
    if event:
        await _show_suspicious_event_again(callback.message, event, page or 0, db, settings)


@router.callback_query(F.data.startswith("adm:spam:clear:"), _is_admin)
async def admin_clear_temp_from_suspicious(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    user_id = _parse_int(parts[3]) if len(parts) > 3 else None
    event_id = _parse_int(parts[4]) if len(parts) > 4 else None
    page = _parse_int(parts[5]) if len(parts) > 5 else 0
    if user_id is None or user_id in settings.admin_ids:
        await callback.answer("Некорректный пользователь.", show_alert=True)
        return
    changed = await db.clear_user_temp_restriction(user_id)
    await callback.answer("Временное ограничение снято." if changed else "Активного ограничения нет.")
    event = await db.get_suspicious_activity(event_id) if event_id else None
    if event:
        await _show_suspicious_event_again(callback.message, event, page or 0, db, settings)


@router.callback_query(F.data.startswith("adm:spam:review:"), _is_admin)
async def admin_review_suspicious_event(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    event_id = _parse_int(parts[3]) if len(parts) > 3 else None
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    if event_id is None:
        await callback.answer("Событие не найдено.", show_alert=True)
        return
    await db.mark_suspicious_activity_reviewed(event_id)
    await callback.answer("Событие отмечено как проверенное.")
    events, total = await db.list_suspicious_activity(max(0, page or 0), 8, True)
    await _edit_or_send(
        callback.message,
        f"🛡 <b>Подозрительная активность</b>\nНепроверенных событий: <b>{total}</b>",
        admin_suspicious_list_keyboard(events, max(0, page or 0), total),
    )


async def _show_suspicious_event_again(target, event: dict, page: int, db: Database, settings: Settings) -> None:
    user_id = int(event["user_id"])
    summary = await db.get_user_security_summary(user_id)
    user_block = await db.get_user_block(user_id)
    temp = await db.get_user_temp_restriction(user_id)
    created = format_local(event["created_at"], settings.utc_offset_minutes)
    lines = [
        "🛡 <b>Подозрительная активность</b>",
        f"Событие: <code>#{event['id']}</code>",
        f"Пользователь: <code>{user_id}</code>",
        f"Причина: {escape(event['details'])}",
        f"Приоритет: {'высокий' if event.get('severity') == 'high' else 'средний'}",
        f"Время: {escape(created)}",
        f"Срабатываний за 24 часа: <b>{summary['events_24h']}</b>",
        f"Ручная блокировка: {'активна' if user_block else 'нет'}",
        f"Временное ограничение: {'активно' if temp else 'нет'}",
    ]
    await _edit_or_send(
        target, "\n".join(lines),
        admin_suspicious_detail_keyboard(user_id, int(event["id"]), page, bool(user_block), bool(temp)),
    )


@router.callback_query(F.data == "adm:unblock_id", _is_admin)
async def start_manual_unblock_by_id(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AdminManualUnblock.user_id)
    await callback.answer()
    await callback.message.answer(
        "🔓 <b>Разблокировка пользователя</b>\n\nОтправьте числовой Telegram ID пользователя.",
        reply_markup=cancel_admin_keyboard(),
    )


@router.message(AdminManualUnblock.user_id, _is_admin)
async def complete_manual_unblock_by_id(message: Message, state: FSMContext, db: Database, bot: Bot, settings: Settings) -> None:
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit() or int(raw_id) <= 0 or int(raw_id) > 9_223_372_036_854_775_807:
        await message.answer("Отправьте корректный положительный Telegram ID (не более 19 цифр).")
        return
    user_id = int(raw_id)
    if user_id in settings.admin_ids:
        await state.clear()
        await message.answer("Это администратор бота.")
        return
    changed = await db.unblock_user(user_id, message.from_user.id)
    cleared = await db.clear_user_temp_restriction(user_id)
    await state.clear()
    if changed or cleared:
        try:
            await bot.send_message(user_id, "✅ Доступ к боту восстановлен администрацией.")
        except Exception as exc:
            logger.info("Не удалось уведомить пользователя %s о восстановлении доступа: %s", user_id, exc)
        await message.answer(f"✅ Доступ пользователя <code>{user_id}</code> восстановлен.")
    else:
        await message.answer(f"Для пользователя <code>{user_id}</code> нет активной блокировки или временного ограничения.")


@router.callback_query(F.data.startswith("adm:list:"), _is_admin)
async def admin_list(callback: CallbackQuery, db: Database) -> None:
    parts = (callback.data or "").split(":", 3)
    if len(parts) < 4:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return
    filter_key = parts[2]
    page = _parse_int(parts[3])
    if page is None:
        await callback.answer("Некорректная страница", show_alert=True)
        return
    await callback.answer()
    await show_ticket_list(callback.message, db, filter_key, max(0, page))


@router.callback_query(F.data.startswith("adm:view:"), _is_admin)
async def admin_view_ticket(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    if page is None:
        page = 0
    await callback.answer()
    text, markup = await prepare_ticket_view(ticket, db, settings, filter_key, page)
    await _edit_or_send(callback.message, text, markup)


@router.callback_query(F.data.startswith("adm:status:"), _is_admin)
async def change_ticket_status(callback: CallbackQuery, db: Database, bot: Bot, settings: Settings) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) < 6:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return
    ticket_id = _parse_int(parts[2])
    page = _parse_int(parts[5])
    status, filter_key = parts[3], parts[4]
    if ticket_id is None or page is None:
        await callback.answer("Некорректная кнопка", show_alert=True)
        return
    if status not in STATUSES:
        await callback.answer("Неизвестный статус", show_alert=True)
        return
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await callback.answer("Обращение не найдено", show_alert=True)
        return
    changed = await db.set_status(
        ticket_id, status, callback.from_user.id if status == "IN_PROGRESS" else None
    )
    updated = await db.get_ticket(ticket_id) or ticket
    await callback.answer(
        f"Статус: {STATUSES[status]}" if changed else "Этот статус уже установлен."
    )
    if changed and status in {"IN_PROGRESS", "ANSWERED", "ARCHIVED"}:
        if status == "ARCHIVED":
            user_text = (
                f"📦 Обращение <code>{escape(ticket['public_id'])}</code> закрыто и перенесено в архив.\n\n"
                "Ответы по этому обращению больше не принимаются. Если вопрос остаётся актуальным, "
                "создайте новое обращение через меню бота."
            )
        else:
            user_text = (
                f"ℹ️ Статус вашего обращения <code>{escape(ticket['public_id'])}</code> изменён.\n"
                f"Новый статус: <b>{STATUSES[status]}</b>"
            )
        try:
            await bot.send_message(ticket["user_id"], user_text)
        except Exception as exc:
            logger.warning("Не удалось сообщить участнику %s о смене статуса: %s", ticket["user_id"], exc)
    text, markup = await prepare_ticket_view(updated, db, settings, filter_key, page)
    await _edit_or_send(callback.message, text, markup)


@router.callback_query(F.data.startswith("adm:reply:"), _is_admin)
async def start_admin_reply(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    await state.clear()
    if ticket["status"] == "ARCHIVED":
        await callback.answer("Обращение в архиве. Сначала верните его в работу.", show_alert=True)
        return
    await state.update_data(ticket_id=ticket["id"])
    await state.set_state(AdminReply.waiting)
    await callback.answer()
    await callback.message.answer(
        f"💬 Напишите ответ участнику по обращению <code>{escape(ticket['public_id'])}</code>.\n\n"
        "Следующее текстовое сообщение будет отправлено участнику от имени администрации.",
        reply_markup=cancel_admin_keyboard(),
    )


@router.message(AdminReply.waiting, _is_admin)
async def send_admin_reply(message: Message, state: FSMContext, db: Database, bot: Bot) -> None:
    body = (message.text or message.caption or "").strip()
    if len(body) < 2:
        await message.answer("Отправьте текстовый ответ хотя бы из 2 символов.")
        return
    if len(body) > 1800:
        await message.answer("Ответ слишком длинный. Ограничение: 1800 символов.")
        return
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    ticket = await db.get_ticket(ticket_id) if ticket_id else None
    if not ticket:
        await state.clear()
        await message.answer("Обращение не найдено. Откройте панель и выберите его заново.")
        return
    try:
        message_id = await db.queue_admin_reply(ticket["id"], message.from_user.id, body)
        await deliver_pending_admin_replies(bot, db)
        saved = await db.get_ticket_message(message_id)
    except ArchivedTicketError:
        await state.clear()
        await message.answer("📦 Обращение уже находится в архиве. Сначала верните его в работу в карточке обращения.")
        return
    except Exception:
        logger.exception("Не удалось сохранить ответ по обращению %s", ticket["public_id"])
        await state.clear()
        await message.answer("Не удалось сохранить ответ. Проверьте соединение с базой данных и попробуйте снова.")
        return
    await state.clear()
    if saved and saved.get("delivery_status") == "sent":
        await message.answer(
            f"✅ Ответ доставлен участнику. Обращение <code>{escape(ticket['public_id'])}</code> отмечено как отвеченное."
        )
    else:
        await message.answer(
            f"📥 Ответ по обращению <code>{escape(ticket['public_id'])}</code> сохранён, но Telegram пока не подтвердил доставку. "
            "Бот будет повторять отправку автоматически. Статус можно проверить в карточке обращения."
        )


@router.callback_query(F.data.startswith("adm:block:"), _is_admin)
async def start_user_block(callback: CallbackQuery, state: FSMContext, db: Database, settings: Settings) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    if ticket["user_id"] in settings.admin_ids:
        await callback.answer("Нельзя блокировать администратора этого бота.", show_alert=True)
        return
    existing = await db.get_user_block(ticket["user_id"])
    if existing:
        await callback.answer("Пользователь уже заблокирован.", show_alert=True)
        return
    await state.clear()
    parts = (callback.data or "").split(":")
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    await state.update_data(
        block_ticket_id=ticket["id"],
        block_filter_key=filter_key,
        block_page=max(0, page or 0),
        block_source_chat_id=callback.message.chat.id,
        block_source_message_id=callback.message.message_id,
    )
    await state.set_state(AdminBlockReason.waiting)
    await callback.answer()
    await callback.message.answer(
        f"🚫 <b>Блокировка пользователя</b>\n\n"
        f"Telegram ID: <code>{ticket['user_id']}</code>\n"
        "Укажите причину блокировки (от 3 до 500 символов). Она будет показана пользователю.",
        reply_markup=cancel_admin_keyboard(),
    )


@router.message(AdminBlockReason.waiting, _is_admin)
async def complete_user_block(message: Message, state: FSMContext, db: Database, bot: Bot, settings: Settings) -> None:
    reason = (message.text or "").strip()
    if len(reason) < 3:
        await message.answer("Укажите причину блокировки длиной не менее 3 символов.")
        return
    if len(reason) > 500:
        await message.answer("Причина слишком длинная. Максимум 500 символов.")
        return
    data = await state.get_data()
    ticket_id = data.get("block_ticket_id")
    ticket = await db.get_ticket(ticket_id) if ticket_id else None
    if not ticket:
        await state.clear()
        await message.answer("Обращение не найдено. Откройте его заново из панели администрации.")
        return
    user_id = int(ticket["user_id"])
    if user_id in settings.admin_ids:
        await state.clear()
        await message.answer("Блокировка администратора запрещена.")
        return
    try:
        changed = await db.block_user(user_id, message.from_user.id, reason)
    except Exception:
        logger.exception("Не удалось заблокировать пользователя %s", user_id)
        await state.clear()
        await message.answer("Не удалось сохранить блокировку. Попробуйте ещё раз.")
        return
    await state.clear()
    if not changed:
        await message.answer("Пользователь уже был заблокирован другим администратором.")
    else:
        try:
            await bot.send_message(
                user_id,
                "🚫 <b>Доступ к боту ограничен администрацией.</b>\n\n"
                f"<b>Причина:</b> {escape(reason)}\n\n"
                f"По вопросам блокировки: <code>{escape(settings.support_email)}</code>",
            )
        except Exception as exc:
            logger.info("Не удалось отдельно уведомить заблокированного пользователя %s: %s", user_id, exc)
        await message.answer(f"✅ Пользователь <code>{user_id}</code> заблокирован. Причина сохранена в журнале.")
    await _refresh_ticket_after_user_access_change(bot, data, ticket, db, settings)


@router.callback_query(F.data.startswith("adm:unblock:"), _is_admin)
async def unblock_ticket_user(callback: CallbackQuery, db: Database, bot: Bot, settings: Settings) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    if ticket["user_id"] in settings.admin_ids:
        await callback.answer("Это администратор бота.", show_alert=True)
        return
    changed = await db.unblock_user(ticket["user_id"], callback.from_user.id)
    cleared_temp = await db.clear_user_temp_restriction(ticket["user_id"])
    if not changed and not cleared_temp:
        await callback.answer("Пользователь уже не заблокирован.", show_alert=True)
        return
    try:
        await bot.send_message(
            ticket["user_id"],
            "✅ <b>Доступ к боту восстановлен администрацией.</b> Теперь вы снова можете отправлять обращения и сообщения.",
        )
    except Exception as exc:
        logger.info("Не удалось уведомить пользователя %s о снятии блокировки: %s", ticket["user_id"], exc)
    await callback.answer("Пользователь разблокирован.")
    parts = (callback.data or "").split(":")
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    text, markup = await prepare_ticket_view(ticket, db, settings, filter_key, max(0, page or 0))
    await _edit_or_send(callback.message, text, markup)


async def _refresh_ticket_after_user_access_change(bot: Bot, data: dict, ticket: dict, db: Database, settings: Settings) -> None:
    chat_id = data.get("block_source_chat_id")
    message_id = data.get("block_source_message_id")
    if not chat_id or not message_id:
        return
    try:
        updated = await db.get_ticket(ticket["id"]) or ticket
        filter_key = data.get("block_filter_key", "all")
        page = int(data.get("block_page", 0))
        text, markup = await prepare_ticket_view(updated, db, settings, filter_key, page)
        await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except Exception as exc:
        logger.debug("Не удалось обновить карточку после изменения блокировки: %s", exc)


@router.callback_query(F.data.startswith("adm:tempclear:"), _is_admin)
async def admin_clear_temp_from_ticket(callback: CallbackQuery, db: Database, bot: Bot) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    changed = await db.clear_user_temp_restriction(ticket["user_id"])
    if changed:
        try:
            await bot.send_message(ticket["user_id"], "✅ Администратор снял временное ограничение. Доступ к боту восстановлен.")
        except Exception as exc:
            logger.info("Не удалось уведомить пользователя %s о снятии временного ограничения: %s", ticket["user_id"], exc)
    await callback.answer("Временное ограничение снято." if changed else "Активного ограничения нет.")
    parts = (callback.data or "").split(":")
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    text, markup = await prepare_ticket_view(ticket, db, settings, filter_key, max(0, page or 0))
    await _edit_or_send(callback.message, text, markup)


@router.callback_query(F.data.startswith("adm:retry_notification:"), _is_admin)
async def retry_admin_notifications(callback: CallbackQuery, db: Database, bot: Bot, settings: Settings) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    reset_count = await db.retry_notification_outbox(ticket["id"])
    if not reset_count:
        await callback.answer("Нет неудачных уведомлений для повтора.", show_alert=True)
        return
    await deliver_pending_admin_notifications(bot, db)
    await callback.answer("Повторная отправка запущена. Проверьте обновлённую карточку обращения.")
    updated = await db.get_ticket(ticket["id"]) or ticket
    parts = (callback.data or "").split(":")
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    text, markup = await prepare_ticket_view(updated, db, settings, filter_key, max(0, page or 0))
    await _edit_or_send(callback.message, text, markup)


@router.callback_query(F.data.startswith("adm:retry_reply:"), _is_admin)
async def retry_admin_reply(callback: CallbackQuery, db: Database, bot: Bot, settings: Settings) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    reset_count = await db.retry_admin_replies(ticket["id"])
    if not reset_count:
        await callback.answer("Нет недоставленных ответов.", show_alert=True)
        return
    await deliver_pending_admin_replies(bot, db)
    await callback.answer("Повторная отправка выполнена. Проверьте статус ответа в карточке.")
    updated = await db.get_ticket(ticket["id"]) or ticket
    parts = (callback.data or "").split(":")
    filter_key = parts[3] if len(parts) > 3 and parts[3] else "all"
    page = _parse_int(parts[4]) if len(parts) > 4 else 0
    text, markup = await prepare_ticket_view(updated, db, settings, filter_key, max(0, page or 0))
    await _edit_or_send(callback.message, text, markup)


@router.callback_query(F.data.startswith("adm:full:"), _is_admin)
async def admin_full_text(callback: CallbackQuery, db: Database) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    await callback.answer()
    lines = [
        ticket["public_id"],
        f"Тема: {_category_label(ticket['category'])}",
        f"Статус: {STATUSES.get(ticket['status'], ticket['status'])}",
    ]
    context = ticket.get("context") or ""
    if context:
        lines.append(f"\nКонтекст:\n{context}")
    lines.append(f"\nСообщение:\n{ticket['message']}")
    await _send_plain_chunks(callback.message, "\n".join(lines))


@router.callback_query(F.data.startswith("adm:history:"), _is_admin)
async def admin_full_history(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    messages = await db.get_all_messages(ticket["id"])
    if not messages:
        await callback.answer("Переписки по обращению пока нет.", show_alert=True)
        return
    await callback.answer()
    lines = [f"Переписка по обращению {ticket['public_id']}"]
    for item in messages:
        sender = "Участник" if item["sender_type"] == "user" else "Администрация"
        created = format_local(item["created_at"], settings.utc_offset_minutes)
        lines.append(f"\n[{created}] {sender}:\n{item['body']}")
    await _send_plain_chunks(callback.message, "\n".join(lines))


@router.callback_query(F.data.startswith("adm:attach:"), _is_admin)
async def admin_view_attachment(callback: CallbackQuery, db: Database, bot: Bot) -> None:
    ticket = await _get_callback_ticket(callback, db)
    if not ticket:
        return
    if not ticket.get("attachment_file_id"):
        await callback.answer("У обращения нет вложения.", show_alert=True)
        return
    await callback.answer()
    caption = f"📎 Вложение к {ticket['public_id']}"
    try:
        if ticket.get("attachment_type") == "photo":
            await bot.send_photo(callback.message.chat.id, ticket["attachment_file_id"], caption=caption, parse_mode=None)
        else:
            await bot.send_document(callback.message.chat.id, ticket["attachment_file_id"], caption=caption, parse_mode=None)
    except Exception as exc:
        logger.warning("Не удалось отправить вложение по обращению %s: %s", ticket["public_id"], exc)
        await callback.message.answer("Не удалось отправить вложение. Попробуйте позже.")


@router.callback_query(F.data == "adm:search", _is_admin)
async def start_search(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await state.set_state(AdminSearch.waiting)
    await callback.answer()
    await callback.message.answer(
        "🔎 <b>Поиск обращений</b>\n\n"
        "Введите номер обращения (например FB-000042), Telegram ID пользователя, ник или слово из текста обращения/переписки.\n"
        "Также доступна команда /search.",
        reply_markup=cancel_admin_keyboard(),
    )


@router.message(AdminSearch.waiting, _is_admin)
async def perform_search(message: Message, state: FSMContext, db: Database) -> None:
    query = (message.text or "").strip()
    if len(query) < 2:
        await message.answer("Введите не менее двух символов для поиска.")
        return
    tickets = await db.search_tickets(query, limit=10)
    await state.clear()
    if not tickets:
        await message.answer("Ничего не найдено. Попробуйте другой запрос или откройте панель: /admin")
        return
    await message.answer(f"🔎 Найдено обращений: <b>{len(tickets)}</b> (показаны первые 10).", reply_markup=search_results_keyboard(tickets))


@router.callback_query(F.data == "adm:export", _is_admin)
async def export_csv(callback: CallbackQuery, db: Database, settings: Settings) -> None:
    await callback.answer("Готовлю выгрузку...")
    try:
        content = await db.export_csv(settings.utc_offset_minutes)
        file = BufferedInputFile(content, filename="feedback-telegram-bot-tickets.csv")
        await callback.message.answer_document(
            file,
            caption="📤 Экспорт обращений в CSV. Файл можно открыть в Excel или Google Sheets.",
        )
    except Exception:
        logger.exception("Не удалось сформировать или отправить CSV")
        await callback.message.answer(
            "Не удалось сформировать или отправить CSV. Проверьте размер базы и попробуйте позже."
        )


@router.callback_query(F.data == "adm:cancel_state", _is_admin)
async def cancel_admin_state(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer("Действие отменено")
    await callback.message.answer("Действие отменено. Откройте панель заново: /admin")


@router.callback_query(F.data.startswith("adm:"))
async def admin_access_denied(callback: CallbackQuery) -> None:
    if _is_admin(callback):
        await callback.answer("Кнопка устарела. Откройте панель заново: /admin", show_alert=True)
    else:
        await callback.answer("Недостаточно прав для этого действия.", show_alert=True)
