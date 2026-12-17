from __future__ import annotations

import logging
import secrets
from html import escape

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery, Message

from config import Settings
from constants import (
    CATEGORIES, STATUSES, SUBMIT_COOLDOWN_SECONDS, FOLLOWUP_COOLDOWN_SECONDS,
    FOLLOWUP_WINDOW_SECONDS, FOLLOWUP_MAX_MESSAGES, FOLLOWUP_DUPLICATE_WINDOW_SECONDS,
    USER_TICKETS_PAGE_SIZE, MESSAGE_PREVIEW_CHARS, HISTORY_MESSAGE_PREVIEW_CHARS,
)
from db import ArchivedTicketError, Database, SubmissionRateLimitError, UserBlockedError
from handlers.middleware import UserBlockMiddleware
from keyboards import (
    after_submit_keyboard,
    attachment_keyboard,
    categories_keyboard,
    confirm_keyboard,
    main_menu,
    skip_context_keyboard,
    user_ticket_keyboard,
    user_tickets_keyboard,
)
from notifications import admin_recipients, notify_new_ticket, notify_user_followup_to_admins
from attachments import (
    MAX_ATTACHMENT_BYTES,
    attachment_too_large as _attachment_too_large,
    document_rejection_reason as _document_rejection_reason,
    document_content_matches,
)
from io import BytesIO
from states import FeedbackForm, UserReply
from text_utils import escape_limited, split_plain_text

router = Router(name="user")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")
logger = logging.getLogger(__name__)
router.message.outer_middleware(UserBlockMiddleware())
router.callback_query.outer_middleware(UserBlockMiddleware())


async def _verify_document_attachment(bot: Bot, document) -> str | None:
    rejection = _document_rejection_reason(document)
    if rejection:
        return rejection
    try:
        file_info = await bot.get_file(document.file_id)
        if not file_info.file_path:
            return "Telegram не предоставил путь к документу. Отправьте файл ещё раз."
        buffer = BytesIO()
        await bot.download_file(file_info.file_path, destination=buffer, timeout=30)
        content = buffer.getvalue()
    except Exception:
        logger.exception("Не удалось загрузить документ Telegram для проверки")
        return "Не удалось проверить документ через Telegram. Попробуйте отправить его ещё раз."
    if len(content) > MAX_ATTACHMENT_BYTES:
        return "Файл превышает ограничение 10 МБ."
    if not document_content_matches(document.file_name or "", content):
        return "Содержимое файла не соответствует расширению или файл повреждён. Отправьте корректный документ."
    return None


async def _verify_photo_attachment(bot: Bot, photo) -> str | None:
    if _attachment_too_large(photo.file_size):
        return "Размер фото превышает 10 МБ."
    if photo.file_size is not None:
        return None

    try:
        file_info = await bot.get_file(photo.file_id)
        if _attachment_too_large(file_info.file_size):
            return "Размер фото превышает 10 МБ."
        if file_info.file_size is not None:
            return None
        if not file_info.file_path:
            return "Telegram не предоставил путь к фото. Отправьте изображение ещё раз."

        buffer = BytesIO()
        await bot.download_file(file_info.file_path, destination=buffer, timeout=30)
        actual_size = buffer.tell()
    except Exception:
        logger.exception("Не удалось загрузить фото Telegram для проверки размера")
        return "Не удалось проверить фото через Telegram. Попробуйте отправить его ещё раз."

    if actual_size > MAX_ATTACHMENT_BYTES:
        return "Размер фото превышает 10 МБ."
    return None


def _category_label(key: str) -> str:
    return CATEGORIES.get(key, {}).get("title", key)


def _parse_int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _new_form_token() -> str:
    return secrets.token_hex(4)


def _form_base_ready(data: dict) -> bool:
    return data.get("category") in CATEGORIES and bool(data.get("site_username")) and bool(data.get("form_token"))


def _form_complete(data: dict) -> bool:
    return _form_base_ready(data) and bool(data.get("message"))


def _callback_token(callback: CallbackQuery) -> str | None:
    parts = (callback.data or "").split(":", 2)
    return parts[2] if len(parts) > 2 and parts[2] else None


async def _answer_stale(callback: CallbackQuery, text: str = "Кнопка устарела. Начните действие заново.") -> None:
    await callback.answer(text, show_alert=True)


async def _restart_form(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Форма устарела или была отменена. Начните обращение заново.",
        reply_markup=categories_keyboard(),
    )


def _form_data_for_state(state_value: str | None, step, data: dict, token: str | None) -> bool:
    return state_value == step.state and bool(token) and data.get("form_token") == token


async def show_categories(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "<b>О чём хотите написать?</b>\n\n"
        "Выберите тему. Я задам несколько коротких вопросов и передам обращение администрации.",
        reply_markup=categories_keyboard(),
    )


async def ask_for_context(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    category = data.get("category")
    token = data.get("form_token")
    if category not in CATEGORIES or not token:
        await _restart_form(message, state)
        return
    prompt = CATEGORIES[category]["prompt"]
    await state.set_state(FeedbackForm.context)
    await message.answer(prompt, reply_markup=skip_context_keyboard(token))


async def ask_for_message(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("form_token"):
        await _restart_form(message, state)
        return
    await state.set_state(FeedbackForm.message)
    await message.answer(
        "<b>Опишите обращение подробно</b>\n\n"
        "Напишите, что произошло, чего вы ожидаете и какую помощь хотите получить. "
        "Не отправляйте пароли и другие конфиденциальные данные."
    )


async def show_confirmation(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    if not _form_complete(data):
        await _restart_form(message, state)
        return
    token = data["form_token"]
    await state.set_state(FeedbackForm.confirm)
    attachment = "Есть вложение" if data.get("attachment_file_id") else "Нет"
    summary = (
        "<b>Проверьте обращение</b>\n\n"
        f"<b>Тема:</b> {escape(_category_label(data['category']))}\n"
        f"<b>Ваш ник на сайте:</b> {escape(data['site_username'])}\n"
        f"<b>Дополнительная информация:</b> {escape((data.get('context') or '-')[:300])}\n"
        f"<b>Сообщение:</b>\n{escape_limited(data['message'], 1000)}\n\n"
        f"<b>Вложение:</b> {attachment}\n\n"
        "Нажмите «Отправить администрации», чтобы создать обращение."
    )
    await message.answer(summary, reply_markup=confirm_keyboard(token))


@router.message(CommandStart())
async def start(message: Message, state: FSMContext, settings: Settings, bot: Bot, db: Database) -> None:
    await state.clear()
    if message.from_user:
        await db.mark_user_greeted(message.from_user.id)
    await message.answer(
        f"<b>{escape(settings.site_name)} · Центр обратной связи</b>\n\n"
        f"Здравствуйте! Здесь можно напрямую обратиться к администрации {escape(settings.site_name)}.\n\n"
        "Выберите тему: сообщите об ошибке, предложите улучшение, задайте вопрос, "
        "обжалуйте решение модерации или отправьте предложение о сотрудничестве.\n\n"
        "Ваши обращения получают номер, а ответы администрации сохраняются в этом боте.",
        reply_markup=main_menu(is_admin=bool(message.from_user and message.from_user.id in settings.admin_ids)),
    )
    if message.from_user and message.from_user.id in settings.admin_ids:
        admin_commands = [
            BotCommand(command="start", description="Начать"),
            BotCommand(command="help", description="Помощь"),
            BotCommand(command="my", description="Мои обращения"),
            BotCommand(command="cancel", description="Отменить действие"),
            BotCommand(command="admin", description="Панель администрации"),
            BotCommand(command="search", description="Поиск по Telegram ID или номеру обращения"),
            BotCommand(command="backup", description="Создать резервную копию базы данных"),
        ]
        try:
            await bot.set_my_commands(
                admin_commands,
                scope=BotCommandScopeChat(chat_id=message.chat.id),
            )
        except TelegramAPIError:
            logger.exception(
                "Не удалось установить команды администратора %s после /start",
                message.from_user.id,
            )


@router.message(Command("help"))
@router.message(F.text == "ℹ️ Помощь")
async def help_message(message: Message, state: FSMContext, settings: Settings) -> None:
    await state.clear()
    await message.answer(
        "<b>Как это работает</b>\n\n"
        "1. Выберите тему обращения.\n"
        "2. Укажите ник на сайте, это обязательное поле.\n"
        "3. Опишите вопрос или ситуацию и при необходимости приложите скриншот или файл.\n"
        "4. Администрация получит обращение в своей панели и сможет ответить вам здесь.\n\n"
        "Посмотреть отправленные обращения можно через «Мои обращения».\n\n"
        f"Если бот недоступен, можно написать на почту: <code>{escape(settings.support_email)}</code>."
    )


@router.message(Command("cancel"))
async def cancel_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Текущее действие отменено. Вы можете начать заново.", reply_markup=main_menu())


async def show_user_tickets(target: Message, db: Database, user_id: int, page: int = 0) -> None:
    total = await db.count_user_tickets(user_id)
    if total == 0:
        await target.answer(
            "Пока у вас нет обращений. Нажмите «Написать обращение», чтобы создать первое.",
            reply_markup=main_menu(),
        )
        return
    last_page = (total - 1) // USER_TICKETS_PAGE_SIZE
    page = min(max(0, page), last_page)
    tickets = await db.user_tickets(
        user_id,
        limit=USER_TICKETS_PAGE_SIZE,
        offset=page * USER_TICKETS_PAGE_SIZE,
    )
    text = "<b>Ваши обращения</b>\n"
    if total > USER_TICKETS_PAGE_SIZE:
        text += f"Страница: {page + 1} из {last_page + 1}\n"
    text += "Выберите обращение, чтобы посмотреть статус и ответы администрации:"
    await target.answer(
        text,
        reply_markup=user_tickets_keyboard(tickets, page, total, USER_TICKETS_PAGE_SIZE),
    )


@router.message(Command("my"))
@router.message(F.text == "📨 Мои обращения")
async def my_tickets(message: Message, state: FSMContext, db: Database) -> None:
    await state.clear()
    await show_user_tickets(message, db, message.from_user.id, 0)


@router.message(F.text == "✍️ Написать обращение")
async def new_ticket_from_menu(message: Message, state: FSMContext) -> None:
    await show_categories(message, state)


@router.callback_query(F.data == "user:new")
async def new_ticket_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    await show_categories(callback.message, state)


@router.callback_query(F.data == "user:home")
async def user_home(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await callback.answer()
    await callback.message.answer("Главное меню. Выберите действие ниже.", reply_markup=main_menu())


@router.callback_query(F.data.startswith("form:category:"))
async def choose_category(callback: CallbackQuery, state: FSMContext) -> None:
    category = callback.data.split(":", 2)[2]
    if category not in CATEGORIES:
        await callback.answer("Неизвестная тема", show_alert=True)
        return
    await state.clear()
    await state.update_data(category=category, form_token=_new_form_token())
    await state.set_state(FeedbackForm.site_username)
    await callback.answer()
    await callback.message.answer(
        "<b>Укажите ваш ник на сайте</b>\n\n"
        "Это обязательное поле, чтобы администрация могла найти ваш профиль. "
        "Например: <code>@username</code>"
    )


@router.message(FeedbackForm.site_username)
async def receive_site_username(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if not value:
        await message.answer("Пожалуйста, отправьте ник текстом, например <code>@username</code>.")
        return
    if len(value) > 100:
        await message.answer("Ник слишком длинный. Укажите ник на сайте длиной до 100 символов.")
        return
    if not value.startswith("@") and " " not in value and not value.startswith("http"):
        value = "@" + value
    await state.update_data(site_username=value)
    await ask_for_context(message, state)


@router.message(FeedbackForm.context)
async def receive_context(message: Message, state: FSMContext) -> None:
    value = (message.text or "").strip()
    if not value:
        await message.answer("Отправьте короткий текст или нажмите «Пропустить».")
        return
    if len(value) > 1500:
        value = value[:1500]
        await message.answer("Дополнительная информация сокращена до 1500 символов.")
    await state.update_data(context=value)
    await ask_for_message(message, state)


@router.callback_query(F.data.startswith("form:skip_context"))
async def skip_context(callback: CallbackQuery, state: FSMContext) -> None:
    token = _callback_token(callback)
    data = await state.get_data()
    current = await state.get_state()
    if not _form_data_for_state(current, FeedbackForm.context, data, token) or not _form_base_ready(data):
        await _answer_stale(callback)
        return
    await state.update_data(context="")
    await callback.answer()
    await ask_for_message(callback.message, state)


@router.message(FeedbackForm.message)
async def receive_message(message: Message, state: FSMContext, bot: Bot) -> None:
    value = (message.text or message.caption or "").strip()
    if len(value) < 4:
        await message.answer("Добавьте немного подробностей. Сообщение должно содержать хотя бы 4 символа.")
        return
    if len(value) > 3500:
        await message.answer("Сообщение слишком длинное. Пожалуйста, сократите его до 3500 символов.")
        return
    data = await state.get_data()
    token = data.get("form_token")
    if not token:
        await _restart_form(message, state)
        return
    await state.update_data(message=value)
    attachment_type = None
    attachment_file_id = None
    if message.photo:
        photo = message.photo[-1]
        rejection = await _verify_photo_attachment(bot, photo)
        if rejection:
            await message.answer(rejection + " Отправьте фото меньшего размера.")
            await state.set_state(FeedbackForm.attachment)
            await message.answer("Добавить вложение?", reply_markup=attachment_keyboard(token))
            return
        attachment_type = "photo"
        attachment_file_id = photo.file_id
    elif message.document:
        rejection = await _verify_document_attachment(bot, message.document)
        if rejection:
            await message.answer(rejection + " Отправьте разрешённый документ или продолжите без вложения.")
            await state.set_state(FeedbackForm.attachment)
            await message.answer("Добавить вложение?", reply_markup=attachment_keyboard(token))
            return
        attachment_type = "document"
        attachment_file_id = message.document.file_id
    if attachment_file_id:
        await state.update_data(attachment_type=attachment_type, attachment_file_id=attachment_file_id)
        await show_confirmation(message, state)
        return
    await state.set_state(FeedbackForm.attachment)
    await message.answer(
        "<b>Добавить вложение?</b>\n\n"
        "Можно отправить один скриншот или документ PDF, PNG, JPG, TXT, DOCX (до 10 МБ). Это необязательно.",
        reply_markup=attachment_keyboard(token),
    )


@router.message(FeedbackForm.attachment)
async def receive_attachment(message: Message, state: FSMContext, bot: Bot) -> None:
    data = await state.get_data()
    token = data.get("form_token")
    if not token:
        await _restart_form(message, state)
        return
    if message.photo:
        photo = message.photo[-1]
        rejection = await _verify_photo_attachment(bot, photo)
        if rejection:
            await message.answer(rejection + " Отправьте изображение меньшего размера или нажмите «Без вложения».")
            return
        await state.update_data(attachment_type="photo", attachment_file_id=photo.file_id)
        await show_confirmation(message, state)
        return
    if message.document:
        doc = message.document
        rejection = await _verify_document_attachment(bot, doc)
        if rejection:
            await message.answer(rejection + " Отправьте разрешённый документ или нажмите «Без вложения».")
            return
        await state.update_data(attachment_type="document", attachment_file_id=doc.file_id)
        await show_confirmation(message, state)
        return
    await message.answer("Прикрепите фото или документ либо нажмите «Без вложения».", reply_markup=attachment_keyboard(token))


@router.callback_query(F.data.startswith("form:skip_attachment"))
async def skip_attachment(callback: CallbackQuery, state: FSMContext) -> None:
    token = _callback_token(callback)
    data = await state.get_data()
    current = await state.get_state()
    if not _form_data_for_state(current, FeedbackForm.attachment, data, token) or not _form_complete(data):
        await _answer_stale(callback)
        return
    await callback.answer()
    await state.update_data(attachment_type=None, attachment_file_id=None)
    await show_confirmation(callback.message, state)


@router.callback_query(F.data.startswith("form:cancel"))
async def cancel_form(callback: CallbackQuery, state: FSMContext) -> None:
    token = _callback_token(callback)
    data = await state.get_data()
    if not token or data.get("form_token") != token:
        await _answer_stale(callback, "Форма уже закрыта или устарела.")
        return
    await state.clear()
    await callback.answer("Обращение не отправлено")
    await callback.message.answer("Создание обращения отменено. Вы можете начать заново.", reply_markup=main_menu())


@router.callback_query(F.data.startswith("form:submit"))
async def submit_form(callback: CallbackQuery, state: FSMContext, db: Database, bot: Bot, settings: Settings) -> None:
    token = _callback_token(callback)
    data = await state.get_data()
    current = await state.get_state()
    if not _form_data_for_state(current, FeedbackForm.confirm, data, token) or not _form_complete(data):
        await _answer_stale(callback, "Форма устарела или уже отправлена. Начните обращение заново.")
        return
    try:
        ticket = await db.create_ticket(
            user_id=callback.from_user.id,
            telegram_username=callback.from_user.username,
            telegram_name=callback.from_user.full_name,
            site_username=data["site_username"],
            category=data["category"],
            context=data.get("context", ""),
            message=data["message"],
            attachment_type=data.get("attachment_type"),
            attachment_file_id=data.get("attachment_file_id"),
            cooldown_seconds=SUBMIT_COOLDOWN_SECONDS,
            notification_recipients=admin_recipients(settings),
        )
    except SubmissionRateLimitError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    except UserBlockedError as exc:
        await callback.answer(f"Доступ ограничен: {str(exc)[:180]}", show_alert=True)
        await state.clear()
        return
    except Exception:
        logger.exception("Не удалось сохранить обращение пользователя %s", callback.from_user.id)
        await callback.answer("Не удалось сохранить обращение. Попробуйте позже.", show_alert=True)
        return
    await state.clear()
    await callback.answer("Обращение отправлено")
    await callback.message.answer(
        "✅ <b>Обращение принято</b>\n\n"
        f"Номер: <code>{escape(ticket['public_id'])}</code>\n"
        f"Тема: <b>{escape(_category_label(ticket['category']))}</b>\n\n"
        "Оно появилось в панели администрации. Ответ придёт сюда, в Telegram. "
        "Сохраните номер обращения: по нему удобно ориентироваться.",
        reply_markup=after_submit_keyboard(),
    )
    await notify_new_ticket(bot, settings, ticket, db)


@router.callback_query(F.data.startswith("user:my"))
async def my_tickets_callback(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    parts = (callback.data or "").split(":")
    page = _parse_int(parts[2]) if len(parts) > 2 else 0
    if page is None:
        page = 0
    await state.clear()
    await callback.answer()
    await show_user_tickets(callback.message, db, callback.from_user.id, page)


async def _owned_ticket(callback: CallbackQuery, db: Database) -> dict | None:
    parts = (callback.data or "").split(":")
    ticket_id = _parse_int(parts[2]) if len(parts) > 2 else None
    if ticket_id is None:
        await callback.answer("Обращение не найдено", show_alert=True)
        return None
    ticket = await db.get_ticket(ticket_id)
    if not ticket or ticket["user_id"] != callback.from_user.id:
        await callback.answer("Обращение не найдено", show_alert=True)
        return None
    return ticket


@router.callback_query(F.data.startswith("user:view:"))
async def view_user_ticket(callback: CallbackQuery, db: Database) -> None:
    ticket = await _owned_ticket(callback, db)
    if not ticket:
        return
    messages = await db.get_all_messages(ticket["id"])
    history = ""
    for item in messages[-4:]:
        who = "Администрация" if item["sender_type"] == "admin" else "Вы"
        history += f"\n\n<b>{who}:</b> {escape_limited(item['body'], HISTORY_MESSAGE_PREVIEW_CHARS)}"
    text = (
        f"<b>{escape(ticket['public_id'])} · {escape(_category_label(ticket['category']))}</b>\n"
        f"<b>Статус:</b> {escape(STATUSES.get(ticket['status'], ticket['status']))}\n"
        f"<b>Ник на сайте:</b> {escape(ticket['site_username'])}\n\n"
        f"{escape_limited(ticket['message'], MESSAGE_PREVIEW_CHARS)}"
        f"{history}"
    )
    await callback.answer()
    await callback.message.answer(
        text,
        reply_markup=user_ticket_keyboard(
            ticket["id"],
            has_attachment=bool(ticket.get("attachment_file_id")),
            show_full=len(ticket["message"]) > MESSAGE_PREVIEW_CHARS,
            show_history=bool(messages),
            can_reply=ticket["status"] != "ARCHIVED",
        ),
    )


@router.callback_query(F.data.startswith("user:full:"))
async def view_user_ticket_full(callback: CallbackQuery, db: Database) -> None:
    ticket = await _owned_ticket(callback, db)
    if not ticket:
        return
    await callback.answer()
    header = (
        f"{ticket['public_id']}\n"
        f"Тема: {_category_label(ticket['category'])}\n"
    )
    context = ticket.get("context") or ""
    if context:
        header += f"\nДополнительная информация:\n{context}\n"
    text = header + f"\nСообщение:\n{ticket['message']}"
    for chunk in split_plain_text(text):
        await callback.message.answer(chunk, parse_mode=None)


@router.callback_query(F.data.startswith("user:history:"))
async def view_user_ticket_history(callback: CallbackQuery, db: Database) -> None:
    ticket = await _owned_ticket(callback, db)
    if not ticket:
        return
    messages = await db.get_all_messages(ticket["id"])
    if not messages:
        await callback.answer("Переписки по обращению пока нет.", show_alert=True)
        return
    await callback.answer()
    lines = [f"{ticket['public_id']} · переписка"]
    for item in messages:
        who = "Администрация" if item["sender_type"] == "admin" else "Вы"
        lines.append(f"\n{who}:\n{item['body']}")
    for chunk in split_plain_text("\n".join(lines)):
        await callback.message.answer(chunk, parse_mode=None)


@router.callback_query(F.data.startswith("user:attach:"))
async def view_user_ticket_attachment(callback: CallbackQuery, db: Database, bot: Bot) -> None:
    ticket = await _owned_ticket(callback, db)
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


@router.callback_query(F.data.startswith("user:reply:"))
async def start_user_reply(callback: CallbackQuery, state: FSMContext, db: Database) -> None:
    ticket = await _owned_ticket(callback, db)
    if not ticket:
        return
    if ticket["status"] == "ARCHIVED":
        await state.clear()
        await callback.answer("Обращение в архиве. Ответить по нему больше нельзя.", show_alert=True)
        return
    await state.clear()
    await state.update_data(ticket_id=ticket["id"])
    await state.set_state(UserReply.waiting)
    await callback.answer()
    await callback.message.answer(f"Напишите дополнительное сообщение по обращению <code>{escape(ticket['public_id'])}</code>. Оно попадёт администрации.")


@router.message(UserReply.waiting)
async def receive_user_reply(message: Message, state: FSMContext, db: Database, bot: Bot, settings: Settings) -> None:
    data = await state.get_data()
    ticket_id = data.get("ticket_id")
    ticket = await db.get_ticket(ticket_id) if ticket_id else None
    if not ticket or ticket["user_id"] != message.from_user.id:
        await state.clear()
        await message.answer("Не удалось найти обращение. Откройте «Мои обращения» и попробуйте снова.")
        return
    if ticket["status"] == "ARCHIVED":
        await state.clear()
        await message.answer(
            f"📦 Обращение <code>{escape(ticket['public_id'])}</code> закрыто и находится в архиве. "
            "Ответы по нему больше не принимаются. Для продолжения создайте новое обращение.",
            reply_markup=main_menu(is_admin=message.from_user.id in settings.admin_ids),
        )
        return
    body = (message.text or message.caption or "").strip()
    if len(body) < 2:
        await message.answer("Отправьте текстовое сообщение хотя бы из 2 символов.")
        return
    if len(body) > 1800:
        await message.answer("Сообщение слишком длинное. Ограничение: 1800 символов.")
        return
    rate = await db.check_user_followup_rate(
        message.from_user.id,
        body,
        cooldown_seconds=FOLLOWUP_COOLDOWN_SECONDS,
        window_seconds=FOLLOWUP_WINDOW_SECONDS,
        max_messages=FOLLOWUP_MAX_MESSAGES,
        duplicate_window_seconds=FOLLOWUP_DUPLICATE_WINDOW_SECONDS,
    )
    if not rate.get("allowed", True):
        restriction = await db.get_user_temp_restriction(message.from_user.id)
        notice = "⚠️ " + escape(str(rate.get("reason") or "Сработало ограничение антиспама."))
        if restriction:
            notice += "\n\nИз-за повторных срабатываний доступ временно ограничен."
        await message.answer(notice)
        return
    try:
        await db.add_message(
            ticket_id,
            "user",
            message.from_user.id,
            body,
            notification_recipients=admin_recipients(settings),
        )
    except UserBlockedError as exc:
        await state.clear()
        await message.answer(f"🚫 Доступ к боту ограничен администрацией. Причина: {escape(str(exc))}")
        return
    except ArchivedTicketError:
        await state.clear()
        await message.answer(
            f"📦 Обращение <code>{escape(ticket['public_id'])}</code> уже перенесено в архив. "
            "Ответы по нему больше не принимаются. Для продолжения создайте новое обращение.",
            reply_markup=main_menu(is_admin=message.from_user.id in settings.admin_ids),
        )
        return
    await state.clear()
    await message.answer(f"✅ Сообщение добавлено к обращению <code>{escape(ticket['public_id'])}</code> и передано администрации.")
    await notify_user_followup_to_admins(bot, settings, ticket, body, db)


@router.message()
async def fallback_message(message: Message, db: Database, settings: Settings) -> None:
    if not message.from_user:
        return
    first_contact = await db.mark_user_greeted(message.from_user.id)
    markup = main_menu(is_admin=message.from_user.id in settings.admin_ids)
    if first_contact:
        await message.answer(
            f"Здравствуйте! 👋 Добро пожаловать в центр обратной связи {escape(settings.site_name)}.\n\n"
            "Здесь можно отправить обращение администрации и получать ответы прямо в Telegram. "
            "Выберите действие в меню ниже.",
            reply_markup=markup,
        )
        return
    await message.answer(
        "Не удалось распознать сообщение. Выберите действие в меню ниже или отправьте /start.",
        reply_markup=markup,
    )
