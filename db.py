from __future__ import annotations

import csv
import hashlib
import hmac
import io
import math
import os
import sqlite3
import time
import asyncio
from uuid import uuid4
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from constants import STATUSES


class UserBlockedError(RuntimeError):
    pass


class ArchivedTicketError(RuntimeError):
    pass


class SubmissionRateLimitError(RuntimeError):
    def __init__(self, remaining_seconds: int):
        self.remaining_seconds = max(1, int(remaining_seconds))
        super().__init__(f"Повторно отправить обращение можно через {self.remaining_seconds} сек.")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_offset_label(offset_minutes: int) -> str:
    sign = "+" if offset_minutes >= 0 else "-"
    total = abs(offset_minutes)
    return f"UTC{sign}{total // 60:02d}:{total % 60:02d}"


def format_local(iso_value: str | None, offset_minutes: int) -> str:
    if not iso_value:
        return ""
    try:
        dt = datetime.fromisoformat(iso_value)
    except (TypeError, ValueError):
        return str(iso_value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(timezone(timedelta(minutes=offset_minutes)))
    return f"{local.strftime('%Y-%m-%d %H:%M')} {utc_offset_label(offset_minutes)}"


def _casefold(value: Any) -> str:
    return str(value or "").casefold()


def _next_delivery_attempt_at(
    attempts: int, retry_after_seconds: int | float | None = None
) -> str:
    if retry_after_seconds is None:
        delay = min(3600, 30 * (2 ** min(max(1, int(attempts)) - 1, 7)))
    else:
        try:
            requested_delay = float(retry_after_seconds)
        except (TypeError, ValueError):
            requested_delay = 0
        if not math.isfinite(requested_delay):
            requested_delay = 0
        delay = max(1, math.ceil(requested_delay))
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
    # The queue compares ISO timestamps at second precision. Round upward so
    # a retry_after value is never shortened by truncating fractional seconds.
    if retry_at.microsecond:
        retry_at = retry_at.replace(microsecond=0) + timedelta(seconds=1)
    return retry_at.isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path, fingerprint_secret: str):
        if not fingerprint_secret or len(fingerprint_secret) < 24:
            raise ValueError("Для HMAC антиспама нужен секрет длиной не менее 24 символов.")
        self.path = path
        self._fingerprint_secret = fingerprint_secret.encode("utf-8")

    @asynccontextmanager
    async def _connect(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            await db.create_function("CASEFOLD", 1, _casefold)
            yield db

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA foreign_keys=ON")
            await db.executescript(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    public_id TEXT UNIQUE,
                    user_id INTEGER NOT NULL,
                    telegram_username TEXT,
                    telegram_name TEXT,
                    site_username TEXT NOT NULL,
                    category TEXT NOT NULL,
                    context TEXT,
                    message TEXT NOT NULL,
                    attachment_type TEXT,
                    attachment_file_id TEXT,
                    status TEXT NOT NULL DEFAULT 'NEW',
                    assigned_admin_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ticket_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id INTEGER NOT NULL,
                    sender_type TEXT NOT NULL,
                    sender_id INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    delivery_status TEXT NOT NULL DEFAULT 'sent',
                    delivery_error TEXT,
                    delivery_attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    delivery_locked_until TEXT,
                    FOREIGN KEY(ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS user_blocks (
                    user_id INTEGER PRIMARY KEY,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    blocked_by INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    blocked_at TEXT NOT NULL,
                    unblocked_by INTEGER,
                    unblocked_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_block_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL CHECK(action IN ('blocked', 'unblocked')),
                    admin_id INTEGER NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS submit_limits (
                    user_id INTEGER PRIMARY KEY,
                    last_submitted_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_greetings (
                    user_id INTEGER PRIMARY KEY,
                    greeted_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS suspicious_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    details TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'medium',
                    created_at TEXT NOT NULL,
                    reviewed INTEGER NOT NULL DEFAULT 0,
                    restriction_seconds INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS user_temp_restrictions (
                    user_id INTEGER PRIMARY KEY,
                    restricted_until TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notification_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL CHECK(event_type IN ('ticket_created', 'ticket_attachment', 'ticket_followup')),
                    recipient_id INTEGER NOT NULL,
                    ticket_id INTEGER NOT NULL,
                    body TEXT,
                    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'processing', 'failed', 'sent')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT,
                    locked_until TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    sent_at TEXT,
                    FOREIGN KEY(ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_tickets_user_id ON tickets(user_id);
                CREATE INDEX IF NOT EXISTS idx_ticket_messages_ticket_id ON ticket_messages(ticket_id);
                CREATE INDEX IF NOT EXISTS idx_user_block_events_user_id ON user_block_events(user_id);
                CREATE INDEX IF NOT EXISTS idx_user_activity_lookup ON user_activity(user_id, action, created_at);
                CREATE INDEX IF NOT EXISTS idx_suspicious_activity_created ON suspicious_activity(created_at, reviewed);
                CREATE INDEX IF NOT EXISTS idx_suspicious_activity_user ON suspicious_activity(user_id, created_at);
                """
            )
            cursor = await db.execute("PRAGMA table_info(tickets)")
            ticket_columns = {row[1] for row in await cursor.fetchall()}
            ticket_migrations = {
                "public_id": "ALTER TABLE tickets ADD COLUMN public_id TEXT",
                "telegram_username": "ALTER TABLE tickets ADD COLUMN telegram_username TEXT",
                "telegram_name": "ALTER TABLE tickets ADD COLUMN telegram_name TEXT NOT NULL DEFAULT ''",
                "site_username": "ALTER TABLE tickets ADD COLUMN site_username TEXT NOT NULL DEFAULT ''",
                "context": "ALTER TABLE tickets ADD COLUMN context TEXT",
                "message": "ALTER TABLE tickets ADD COLUMN message TEXT NOT NULL DEFAULT ''",
                "attachment_type": "ALTER TABLE tickets ADD COLUMN attachment_type TEXT",
                "attachment_file_id": "ALTER TABLE tickets ADD COLUMN attachment_file_id TEXT",
                "status": "ALTER TABLE tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'NEW'",
                "assigned_admin_id": "ALTER TABLE tickets ADD COLUMN assigned_admin_id INTEGER",
                "created_at": "ALTER TABLE tickets ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
                "updated_at": "ALTER TABLE tickets ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''",
            }
            for column, statement in ticket_migrations.items():
                if column not in ticket_columns:
                    await db.execute(statement)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tickets_category ON tickets(category)")
            await db.execute(
                """INSERT OR IGNORE INTO user_greetings(user_id, greeted_at)
                   SELECT user_id, MIN(created_at) FROM user_activity
                   WHERE action = 'greeted' GROUP BY user_id"""
            )

            cursor = await db.execute("PRAGMA table_info(ticket_messages)")
            columns = {row[1] for row in await cursor.fetchall()}
            base_message_migrations = {
                "ticket_id": "ALTER TABLE ticket_messages ADD COLUMN ticket_id INTEGER NOT NULL DEFAULT 0",
                "sender_type": "ALTER TABLE ticket_messages ADD COLUMN sender_type TEXT NOT NULL DEFAULT 'user'",
                "sender_id": "ALTER TABLE ticket_messages ADD COLUMN sender_id INTEGER NOT NULL DEFAULT 0",
                "body": "ALTER TABLE ticket_messages ADD COLUMN body TEXT NOT NULL DEFAULT ''",
                "created_at": "ALTER TABLE ticket_messages ADD COLUMN created_at TEXT NOT NULL DEFAULT ''",
            }
            for column, statement in base_message_migrations.items():
                if column not in columns:
                    await db.execute(statement)
            cursor = await db.execute("PRAGMA table_info(ticket_messages)")
            columns = {row[1] for row in await cursor.fetchall()}
            message_migrations = {
                "delivery_status": "ALTER TABLE ticket_messages ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'sent'",
                "delivery_error": "ALTER TABLE ticket_messages ADD COLUMN delivery_error TEXT",
                "delivery_attempts": "ALTER TABLE ticket_messages ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0",
                "next_attempt_at": "ALTER TABLE ticket_messages ADD COLUMN next_attempt_at TEXT",
                "delivery_locked_until": "ALTER TABLE ticket_messages ADD COLUMN delivery_locked_until TEXT",
            }
            for column, statement in message_migrations.items():
                if column not in columns:
                    await db.execute(statement)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_ticket_messages_delivery ON ticket_messages(delivery_status, next_attempt_at, delivery_locked_until)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_outbox_delivery ON notification_outbox(status, next_attempt_at, locked_until)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_outbox_ticket ON notification_outbox(ticket_id, event_type)"
            )
            fallback_timestamp = now_iso()
            await db.execute(
                "UPDATE tickets SET public_id = 'FB-' || printf('%06d', id) WHERE public_id IS NULL OR public_id = ''"
            )
            public_id_rows = await (await db.execute(
                "SELECT id, public_id FROM tickets ORDER BY id ASC"
            )).fetchall()
            reserved_public_ids = {
                str(row[1]).strip() for row in public_id_rows if row[1] is not None and str(row[1]).strip()
            }
            used_public_ids: set[str] = set()
            for ticket_row in public_id_rows:
                ticket_id = int(ticket_row[0])
                current_public_id = str(ticket_row[1] or "").strip()
                if current_public_id and current_public_id not in used_public_ids:
                    used_public_ids.add(current_public_id)
                    continue
                candidate = f"FB-{ticket_id:06d}"
                suffix = 1
                while candidate in used_public_ids or (candidate in reserved_public_ids and candidate != current_public_id):
                    candidate = f"FB-{ticket_id:06d}-MIG{suffix}"
                    suffix += 1
                await db.execute(
                    "UPDATE tickets SET public_id = ? WHERE id = ?",
                    (candidate, ticket_id),
                )
                used_public_ids.add(candidate)
            await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tickets_public_id ON tickets(public_id)")
            await db.execute("UPDATE tickets SET created_at = ? WHERE created_at IS NULL OR created_at = ''", (fallback_timestamp,))
            await db.execute("UPDATE tickets SET updated_at = created_at WHERE updated_at IS NULL OR updated_at = ''")
            await db.execute("UPDATE ticket_messages SET created_at = ? WHERE created_at IS NULL OR created_at = ''", (fallback_timestamp,))
            await db.execute("PRAGMA user_version = 4")
            await db.commit()

    async def create_ticket(
        self,
        *,
        user_id: int,
        telegram_username: str | None,
        telegram_name: str,
        site_username: str,
        category: str,
        context: str,
        message: str,
        attachment_type: str | None = None,
        attachment_file_id: str | None = None,
        cooldown_seconds: int | None = None,
        notification_recipients: tuple[int, ...] | list[int] = (),
    ) -> dict[str, Any]:
        created = now_iso()
        now_timestamp = time.time()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            db.row_factory = aiosqlite.Row
            block = await (await db.execute(
                "SELECT reason FROM user_blocks WHERE user_id = ? AND is_active = 1",
                (user_id,),
            )).fetchone()
            if block:
                raise UserBlockedError(str(block["reason"] or "Доступ ограничен администрацией."))
            temporary = await (await db.execute(
                "SELECT reason FROM user_temp_restrictions WHERE user_id = ? AND restricted_until > ?",
                (user_id, now_iso()),
            )).fetchone()
            if temporary:
                raise UserBlockedError(str(temporary["reason"] or "Доступ временно ограничен антиспам-системой."))
            if cooldown_seconds and cooldown_seconds > 0:
                last = await (await db.execute(
                    "SELECT last_submitted_at FROM submit_limits WHERE user_id = ?", (user_id,)
                )).fetchone()
                if last:
                    elapsed = now_timestamp - float(last[0])
                    if elapsed < cooldown_seconds:
                        remaining = max(1, math.ceil(cooldown_seconds - max(0.0, elapsed)))
                        await self._insert_suspicious_event(
                            db, user_id, "rapid_ticket_submission",
                            f"Повторная попытка создания обращения раньше лимита; осталось {remaining} сек.",
                            "medium",
                        )
                        await db.commit()
                        raise SubmissionRateLimitError(remaining)
                await db.execute(
                    """INSERT INTO submit_limits(user_id, last_submitted_at) VALUES (?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET last_submitted_at = excluded.last_submitted_at""",
                    (user_id, now_timestamp),
                )
            cursor = await db.execute(
                """INSERT INTO tickets (
                    user_id, telegram_username, telegram_name, site_username,
                    category, context, message, attachment_type, attachment_file_id,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?)""",
                (
                    user_id, telegram_username, telegram_name, site_username,
                    category, context, message, attachment_type, attachment_file_id,
                    created, created,
                ),
            )
            ticket_id = cursor.lastrowid
            public_id = f"FB-{ticket_id:06d}"
            await db.execute("UPDATE tickets SET public_id = ? WHERE id = ?", (public_id, ticket_id))
            for recipient_id in dict.fromkeys(int(item) for item in notification_recipients):
                await db.execute(
                    """INSERT INTO notification_outbox(event_type, recipient_id, ticket_id, status, created_at)
                       VALUES ('ticket_created', ?, ?, 'pending', ?)""",
                    (recipient_id, ticket_id, created),
                )
                if attachment_file_id:
                    await db.execute(
                        """INSERT INTO notification_outbox(event_type, recipient_id, ticket_id, status, created_at)
                           VALUES ('ticket_attachment', ?, ?, 'pending', ?)""",
                        (recipient_id, ticket_id, created),
                    )
            await db.commit()
            row = await (await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))).fetchone()
            return dict(row)

    async def _insert_suspicious_event(
        self,
        db: aiosqlite.Connection,
        user_id: int,
        event_type: str,
        details: str,
        severity: str = "medium",
    ) -> int:
        timestamp = now_iso()
        cursor = await db.execute(
            "INSERT INTO suspicious_activity(user_id, event_type, details, severity, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, event_type, details[:500], severity, timestamp),
        )
        event_id = int(cursor.lastrowid)
        ten_min_ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(timespec="seconds")
        hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
        counts = []
        for cutoff in (ten_min_ago, hour_ago, day_ago):
            row = await (await db.execute(
                "SELECT COUNT(*) FROM suspicious_activity WHERE user_id = ? AND created_at >= ?",
                (user_id, cutoff),
            )).fetchone()
            counts.append(int(row[0]))
        seconds = 0
        if counts[2] >= 10:
            seconds = 24 * 60 * 60
        elif counts[1] >= 6:
            seconds = 30 * 60
        elif counts[0] >= 3:
            seconds = 5 * 60
        if seconds:
            until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
            reason = "Автоматическое временное ограничение: повторные срабатывания антиспама."
            current = await (await db.execute(
                "SELECT restricted_until FROM user_temp_restrictions WHERE user_id = ?", (user_id,)
            )).fetchone()
            if current and str(current[0]) > until:
                until = str(current[0])
            await db.execute(
                """INSERT INTO user_temp_restrictions(user_id, restricted_until, reason, updated_at)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET restricted_until = excluded.restricted_until,
                       reason = excluded.reason, updated_at = excluded.updated_at""",
                (user_id, until, reason, timestamp),
            )
            await db.execute(
                "UPDATE suspicious_activity SET restriction_seconds = ? WHERE id = ?",
                (seconds, event_id),
            )
        return event_id

    def _fingerprint(self, value: str) -> str:
        normalized = " ".join((value or "").casefold().split())
        return hmac.new(
            self._fingerprint_secret,
            normalized.encode("utf-8", errors="replace"),
            hashlib.sha256,
        ).hexdigest()

    async def mark_user_greeted(self, user_id: int) -> bool:
        timestamp = time.time()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "INSERT OR IGNORE INTO user_greetings(user_id, greeted_at) VALUES (?, ?)",
                (user_id, timestamp),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def check_incoming_message_flood(self, user_id: int, value: str) -> dict[str, Any]:
        now = time.time()
        fingerprint = self._fingerprint(value[:4000])
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT COUNT(*) FROM user_activity WHERE user_id = ? AND action = 'incoming_message' AND fingerprint = ? AND created_at >= ?",
                (user_id, fingerprint, now - 10),
            )).fetchone()
            repeats = int(row[0])
            total_row = await (await db.execute(
                "SELECT COUNT(*) FROM user_activity WHERE user_id = ? AND action = 'incoming_message' AND created_at >= ?",
                (user_id, now - 60),
            )).fetchone()
            total_recent = int(total_row[0])
            if repeats >= 4:
                await self._insert_suspicious_event(
                    db, user_id, "repeated_message_flood",
                    "Одинаковое сообщение отправлено более четырёх раз за 10 секунд.", "high",
                )
                await db.commit()
                return {"allowed": False, "reason": "Повторяющиеся сообщения отправляются слишком часто.", "remaining": 10}
            if total_recent >= 30:
                await self._insert_suspicious_event(
                    db, user_id, "incoming_message_quota",
                    "Получено более 30 входящих сообщений за 60 секунд.", "high",
                )
                await db.commit()
                return {"allowed": False, "reason": "Слишком много сообщений за короткий период. Подождите минуту.", "remaining": 60}
            await db.execute(
                "INSERT INTO user_activity(user_id, action, fingerprint, created_at) VALUES (?, 'incoming_message', ?, ?)",
                (user_id, fingerprint, now),
            )
            await db.execute("DELETE FROM user_activity WHERE created_at < ?", (now - 86400,))
            await db.commit()
            return {"allowed": True, "reason": None, "remaining": 0}

    async def check_user_callback_flood(self, user_id: int, callback_data: str) -> dict[str, Any]:
        now = time.time()
        fingerprint = self._fingerprint(callback_data[:256])
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT COUNT(*) FROM user_activity WHERE user_id = ? AND action = 'callback' AND fingerprint = ? AND created_at >= ?",
                (user_id, fingerprint, now - 8),
            )).fetchone()
            repeats = int(row[0])
            global_row = await (await db.execute(
                "SELECT COUNT(*) FROM user_activity WHERE user_id = ? AND action = 'callback' AND created_at >= ?",
                (user_id, now - 10),
            )).fetchone()
            global_clicks = int(global_row[0])
            if global_clicks >= 20:
                await self._insert_suspicious_event(
                    db, user_id, "callback_rate_flood",
                    "Более 20 нажатий inline-кнопок за 10 секунд.", "high",
                )
                await db.commit()
                return {"allowed": False, "reason": "Слишком много нажатий кнопок. Подождите 10 секунд.", "remaining": 10}
            if repeats >= 5:
                await self._insert_suspicious_event(
                    db, user_id, "button_flood",
                    "Одна и та же кнопка нажата более пяти раз за 8 секунд.", "medium",
                )
                await db.commit()
                return {"allowed": False, "reason": "Слишком частые нажатия. Подождите несколько секунд.", "remaining": 8}
            await db.execute(
                "INSERT INTO user_activity(user_id, action, fingerprint, created_at) VALUES (?, 'callback', ?, ?)",
                (user_id, fingerprint, now),
            )
            await db.execute("DELETE FROM user_activity WHERE created_at < ?", (now - 86400,))
            await db.commit()
            return {"allowed": True, "reason": None, "remaining": 0}

    async def check_user_followup_rate(
        self,
        user_id: int,
        body: str,
        cooldown_seconds: int = 5,
        window_seconds: int = 300,
        max_messages: int = 10,
        duplicate_window_seconds: int = 60,
    ) -> dict[str, Any]:
        now = time.time()
        fingerprint = self._fingerprint(body[:4000])
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            duplicate = await (await db.execute(
                "SELECT 1 FROM user_activity WHERE user_id = ? AND action = 'followup_message' AND fingerprint = ? AND created_at >= ? LIMIT 1",
                (user_id, fingerprint, now - duplicate_window_seconds),
            )).fetchone()
            latest = await (await db.execute(
                "SELECT MAX(created_at) FROM user_activity WHERE user_id = ? AND action = 'followup_message'",
                (user_id,),
            )).fetchone()
            count_row = await (await db.execute(
                "SELECT COUNT(*) FROM user_activity WHERE user_id = ? AND action = 'followup_message' AND created_at >= ?",
                (user_id, now - window_seconds),
            )).fetchone()
            reason = None
            remaining = 0
            event_type = ""
            if duplicate:
                reason = "Повтор такого же сообщения временно запрещён."
                remaining = duplicate_window_seconds
                event_type = "duplicate_followup"
            elif latest and latest[0] is not None and now - float(latest[0]) < cooldown_seconds:
                remaining = max(1, math.ceil(cooldown_seconds - (now - float(latest[0]))))
                reason = f"Слишком часто. Следующее сообщение можно отправить через {remaining} сек."
                event_type = "followup_message_flood"
            elif int(count_row[0]) >= max_messages:
                reason = f"Достигнут лимит: не более {max_messages} сообщений за {window_seconds // 60} минут."
                remaining = max(1, window_seconds)
                event_type = "followup_message_quota"
            if reason:
                await self._insert_suspicious_event(db, user_id, event_type, reason, "high" if duplicate else "medium")
                await db.commit()
                return {"allowed": False, "reason": reason, "remaining": remaining}
            await db.execute(
                "INSERT INTO user_activity(user_id, action, fingerprint, created_at) VALUES (?, 'followup_message', ?, ?)",
                (user_id, fingerprint, now),
            )
            await db.execute("DELETE FROM user_activity WHERE created_at < ?", (now - 86400,))
            await db.commit()
            return {"allowed": True, "reason": None, "remaining": 0}

    async def get_user_temp_restriction(self, user_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM user_temp_restrictions WHERE user_id = ? AND restricted_until > ?",
                (user_id, now_iso()),
            )).fetchone()
            return dict(row) if row else None

    async def clear_user_temp_restriction(self, user_id: int) -> bool:
        async with self._connect() as db:
            cursor = await db.execute("DELETE FROM user_temp_restrictions WHERE user_id = ?", (user_id,))
            await db.commit()
            return cursor.rowcount > 0

    async def count_unreviewed_suspicious_activity(self) -> int:
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT COUNT(*) FROM suspicious_activity WHERE reviewed = 0"
            )).fetchone()
            return int(row[0])

    async def list_suspicious_activity(
        self, page: int = 0, page_size: int = 8, unreviewed_only: bool = True
    ) -> tuple[list[dict[str, Any]], int]:
        where = "WHERE reviewed = 0" if unreviewed_only else ""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            total_row = await (await db.execute(
                f"SELECT COUNT(*) FROM suspicious_activity {where}"
            )).fetchone()
            rows = await (await db.execute(
                f"SELECT * FROM suspicious_activity {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (page_size, max(0, page) * page_size),
            )).fetchall()
            return [dict(row) for row in rows], int(total_row[0])

    async def get_suspicious_activity(self, event_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM suspicious_activity WHERE id = ?", (event_id,)
            )).fetchone()
            return dict(row) if row else None

    async def get_user_security_summary(self, user_id: int) -> dict[str, Any]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            events = await (await db.execute(
                "SELECT * FROM suspicious_activity WHERE user_id = ? ORDER BY id DESC LIMIT 10", (user_id,)
            )).fetchall()
            count = await (await db.execute(
                "SELECT COUNT(*) FROM suspicious_activity WHERE user_id = ? AND created_at >= ?",
                (user_id, (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")),
            )).fetchone()
            tickets = await (await db.execute(
                "SELECT COUNT(*) FROM tickets WHERE user_id = ?", (user_id,)
            )).fetchone()
            return {
                "events": [dict(row) for row in events],
                "events_24h": int(count[0]),
                "tickets": int(tickets[0]),
            }

    async def mark_suspicious_activity_reviewed(self, event_id: int) -> bool:
        async with self._connect() as db:
            cursor = await db.execute(
                "UPDATE suspicious_activity SET reviewed = 1 WHERE id = ? AND reviewed = 0", (event_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_user_block(self, user_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM user_blocks WHERE user_id = ? AND is_active = 1", (user_id,)
            )).fetchone()
            return dict(row) if row else None

    async def block_user(self, user_id: int, admin_id: int, reason: str) -> bool:
        timestamp = now_iso()
        clean_reason = reason.strip()[:500]
        if not clean_reason:
            raise ValueError("Для блокировки необходимо указать причину.")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            current = await (await db.execute(
                "SELECT is_active FROM user_blocks WHERE user_id = ?", (user_id,)
            )).fetchone()
            if current and int(current[0]) == 1:
                await db.rollback()
                return False
            await db.execute(
                """INSERT INTO user_blocks(
                       user_id, is_active, blocked_by, reason, blocked_at,
                       unblocked_by, unblocked_at, updated_at
                   ) VALUES (?, 1, ?, ?, ?, NULL, NULL, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                       is_active = 1, blocked_by = excluded.blocked_by,
                       reason = excluded.reason, blocked_at = excluded.blocked_at,
                       unblocked_by = NULL, unblocked_at = NULL, updated_at = excluded.updated_at""",
                (user_id, admin_id, clean_reason, timestamp, timestamp),
            )
            await db.execute(
                "INSERT INTO user_block_events(user_id, action, admin_id, reason, created_at) VALUES (?, 'blocked', ?, ?, ?)",
                (user_id, admin_id, clean_reason, timestamp),
            )
            await db.commit()
            return True

    async def unblock_user(self, user_id: int, admin_id: int) -> bool:
        timestamp = now_iso()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT is_active, reason FROM user_blocks WHERE user_id = ?", (user_id,)
            )).fetchone()
            if not row or int(row[0]) != 1:
                await db.rollback()
                return False
            await db.execute(
                "UPDATE user_blocks SET is_active = 0, unblocked_by = ?, unblocked_at = ?, updated_at = ? WHERE user_id = ?",
                (admin_id, timestamp, timestamp, user_id),
            )
            await db.execute(
                "INSERT INTO user_block_events(user_id, action, admin_id, reason, created_at) VALUES (?, 'unblocked', ?, ?, ?)",
                (user_id, admin_id, str(row[1] or ""), timestamp),
            )
            await db.commit()
            return True

    async def claim_notification_outbox(self, limit: int = 50) -> list[dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        lease_until = (now_dt + timedelta(minutes=5)).isoformat(timespec="seconds")
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            rows = await (await db.execute(
                """SELECT id FROM notification_outbox
                   WHERE (
                     (status IN ('pending', 'failed') AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                     OR (status = 'processing' AND (locked_until IS NULL OR locked_until <= ?))
                   )
                   ORDER BY id ASC LIMIT ?""",
                (now, now, max(1, min(int(limit), 100))),
            )).fetchall()
            ids = [int(row[0]) for row in rows]
            for event_id in ids:
                await db.execute(
                    """UPDATE notification_outbox
                       SET status = 'processing', attempts = attempts + 1,
                           locked_until = ?, next_attempt_at = NULL
                       WHERE id = ?""",
                    (lease_until, event_id),
                )
            if not ids:
                await db.commit()
                return []
            placeholders = ",".join("?" for _ in ids)
            claimed = await (await db.execute(
                f"SELECT * FROM notification_outbox WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            )).fetchall()
            await db.commit()
            return [dict(row) for row in claimed]

    async def mark_notification_outbox(
        self,
        event_id: int,
        success: bool,
        error: str | None = None,
        retry_after_seconds: int | float | None = None,
    ) -> None:
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT attempts FROM notification_outbox WHERE id = ?",
                (event_id,),
            )).fetchone()
            if not row:
                return
            if success:
                await db.execute(
                    """UPDATE notification_outbox
                       SET status = 'sent', sent_at = ?, last_error = NULL,
                           locked_until = NULL, next_attempt_at = NULL
                       WHERE id = ?""",
                    (now_iso(), event_id),
                )
            else:
                attempts = max(1, int(row[0]))
                retry_at = _next_delivery_attempt_at(attempts, retry_after_seconds)
                await db.execute(
                    """UPDATE notification_outbox
                       SET status = 'failed', last_error = ?, locked_until = NULL, next_attempt_at = ?
                       WHERE id = ?""",
                    ((error or "Ошибка доставки")[:500], retry_at, event_id),
                )
            await db.commit()

    async def count_failed_notification_outbox(self, ticket_id: int) -> int:
        async with self._connect() as db:
            row = await (await db.execute(
                "SELECT COUNT(*) FROM notification_outbox WHERE ticket_id = ? AND status = 'failed'",
                (ticket_id,),
            )).fetchone()
            return int(row[0]) if row else 0

    async def get_failed_notification_outbox(
        self, ticket_id: int, limit: int = 3
    ) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                """SELECT event_type, recipient_id, attempts, last_error, next_attempt_at
                   FROM notification_outbox
                   WHERE ticket_id = ? AND status = 'failed'
                   ORDER BY id ASC LIMIT ?""",
                (ticket_id, max(1, min(int(limit), 10))),
            )).fetchall()
            return [dict(row) for row in rows]

    async def retry_notification_outbox(self, ticket_id: int) -> int:
        timestamp = now_iso()
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE notification_outbox
                   SET status = 'pending', attempts = 0, last_error = NULL,
                       locked_until = NULL, next_attempt_at = ?
                   WHERE ticket_id = ? AND status = 'failed'""",
                (timestamp, ticket_id),
            )
            await db.commit()
            return int(cursor.rowcount or 0)

    async def get_ticket(self, ticket_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,))).fetchone()
            return dict(row) if row else None

    async def get_ticket_by_public_id(self, public_id: str) -> dict[str, Any] | None:
        normalized = public_id.strip().upper()
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT * FROM tickets WHERE UPPER(public_id) = ?", (normalized,)
            )).fetchone()
            return dict(row) if row else None

    async def search_tickets_by_user_id(self, user_id: int, limit: int = 10) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT * FROM tickets WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, max(1, min(int(limit), 50))),
            )).fetchall()
            return [dict(row) for row in rows]

    async def list_tickets(self, filter_key: str = "all", page: int = 0, page_size: int = 6) -> tuple[list[dict[str, Any]], int]:
        where = ""
        params: list[Any] = []
        if filter_key in {"new", "progress", "answered", "archive"}:
            status = {"new": "NEW", "progress": "IN_PROGRESS", "answered": "ANSWERED", "archive": "ARCHIVED"}[filter_key]
            where = "WHERE status = ?"
            params.append(status)
        elif filter_key.startswith("cat_"):
            where = "WHERE category = ?"
            params.append(filter_key[4:])

        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            total_row = await (await db.execute(f"SELECT COUNT(*) AS n FROM tickets {where}", params)).fetchone()
            total = int(total_row["n"])
            rows = await (await db.execute(
                f"SELECT * FROM tickets {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, page_size, page * page_size),
            )).fetchall()
            return [dict(row) for row in rows], total

    async def user_tickets(self, user_id: int, limit: int = 10, offset: int = 0) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT * FROM tickets WHERE user_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (user_id, limit, max(0, offset)),
            )).fetchall()
            return [dict(row) for row in rows]

    async def count_user_tickets(self, user_id: int) -> int:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute(
                "SELECT COUNT(*) AS n FROM tickets WHERE user_id = ?", (user_id,)
            )).fetchone()
            return int(row["n"])

    async def get_counts(self) -> dict[str, int]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute("SELECT status, COUNT(*) AS n FROM tickets GROUP BY status")).fetchall()
            result = {key: 0 for key in ("NEW", "IN_PROGRESS", "ANSWERED", "ARCHIVED")}
            for row in rows:
                result[row["status"]] = int(row["n"])
            total = await (await db.execute("SELECT COUNT(*) AS n FROM tickets")).fetchone()
            result["ALL"] = int(total["n"])
            return result

    async def set_status(self, ticket_id: int, status: str, admin_id: int | None = None) -> bool:
        if status not in STATUSES:
            raise ValueError(f"Недопустимый статус обращения: {status}")
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT status FROM tickets WHERE id = ?", (ticket_id,)
            )).fetchone()
            if not row:
                raise ValueError("Обращение не найдено.")
            if str(row[0]) == status:
                await db.commit()
                return False
            await db.execute(
                "UPDATE tickets SET status = ?, updated_at = ?, assigned_admin_id = COALESCE(?, assigned_admin_id) WHERE id = ?",
                (status, now_iso(), admin_id, ticket_id),
            )
            await db.commit()
            return True

    async def add_message(
        self,
        ticket_id: int,
        sender_type: str,
        sender_id: int,
        body: str,
        notification_recipients: tuple[int, ...] | list[int] = (),
    ) -> None:
        timestamp = now_iso()
        async with self._connect() as db:
            if sender_type == "user":
                await db.execute("BEGIN IMMEDIATE")
                ticket_row = await (await db.execute(
                    "SELECT user_id, status FROM tickets WHERE id = ?", (ticket_id,)
                )).fetchone()
                if not ticket_row:
                    raise ValueError("Обращение не найдено.")
                if int(ticket_row[0]) != int(sender_id):
                    raise ValueError("Обращение принадлежит другому пользователю.")
                if str(ticket_row[1]) == "ARCHIVED":
                    raise ArchivedTicketError("Обращение находится в архиве. Ответы по нему закрыты.")
                block = await (await db.execute(
                    "SELECT reason FROM user_blocks WHERE user_id = ? AND is_active = 1", (sender_id,)
                )).fetchone()
                if block:
                    raise UserBlockedError(str(block[0] or "Доступ ограничен администрацией."))
                temporary = await (await db.execute(
                    "SELECT reason FROM user_temp_restrictions WHERE user_id = ? AND restricted_until > ?",
                    (sender_id, now_iso()),
                )).fetchone()
                if temporary:
                    raise UserBlockedError(str(temporary[0] or "Доступ временно ограничен антиспам-системой."))
            await db.execute(
                "INSERT INTO ticket_messages (ticket_id, sender_type, sender_id, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (ticket_id, sender_type, sender_id, body, timestamp),
            )
            if sender_type == "user":
                await db.execute(
                    """UPDATE tickets
                       SET status = CASE WHEN status = 'ANSWERED' THEN 'NEW' ELSE status END,
                           assigned_admin_id = CASE WHEN status = 'ANSWERED' THEN NULL ELSE assigned_admin_id END,
                           updated_at = ?
                       WHERE id = ?""",
                    (timestamp, ticket_id),
                )
            else:
                await db.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (timestamp, ticket_id))
            if sender_type == "user":
                for recipient_id in dict.fromkeys(int(item) for item in notification_recipients):
                    await db.execute(
                        """INSERT INTO notification_outbox(
                               event_type, recipient_id, ticket_id, body, status, created_at
                           ) VALUES ('ticket_followup', ?, ?, ?, 'pending', ?)""",
                        (recipient_id, ticket_id, body, timestamp),
                    )
            await db.commit()

    async def queue_admin_reply(self, ticket_id: int, admin_id: int, body: str) -> int:
        timestamp = now_iso()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            ticket = await (await db.execute(
                "SELECT status FROM tickets WHERE id = ?", (ticket_id,)
            )).fetchone()
            if not ticket:
                raise ValueError("Обращение не найдено.")
            if str(ticket[0]) == "ARCHIVED":
                raise ArchivedTicketError("Обращение находится в архиве. Сначала верните его в работу.")
            cursor = await db.execute(
                """INSERT INTO ticket_messages(
                       ticket_id, sender_type, sender_id, body, created_at,
                       delivery_status, delivery_attempts, next_attempt_at
                   ) VALUES (?, 'admin', ?, ?, ?, 'pending', 0, ?)""",
                (ticket_id, admin_id, body, timestamp, timestamp),
            )
            await db.execute(
                "UPDATE tickets SET assigned_admin_id = ?, updated_at = ? WHERE id = ? AND status != 'ARCHIVED'",
                (admin_id, timestamp, ticket_id),
            )
            await db.commit()
            return int(cursor.lastrowid)

    async def get_pending_admin_replies(self, limit: int = 20) -> list[dict[str, Any]]:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="seconds")
        lease_until = (now_dt + timedelta(minutes=5)).isoformat(timespec="seconds")
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            rows = await (await db.execute(
                """SELECT m.id AS message_id
                   FROM ticket_messages m
                   WHERE m.sender_type = 'admin'
                     AND (
                       (m.delivery_status IN ('pending', 'failed') AND (m.next_attempt_at IS NULL OR m.next_attempt_at <= ?))
                       OR (m.delivery_status = 'sending' AND (m.delivery_locked_until IS NULL OR m.delivery_locked_until <= ?))
                     )
                   ORDER BY m.id ASC LIMIT ?""",
                (now, now, max(1, min(int(limit), 100))),
            )).fetchall()
            ids = [int(row[0]) for row in rows]
            for message_id in ids:
                await db.execute(
                    """UPDATE ticket_messages
                       SET delivery_status = 'sending', delivery_attempts = delivery_attempts + 1,
                           delivery_locked_until = ?, next_attempt_at = NULL
                       WHERE id = ?""",
                    (lease_until, message_id),
                )
            if not ids:
                await db.commit()
                return []
            placeholders = ",".join("?" for _ in ids)
            claimed = await (await db.execute(
                f"""SELECT m.id AS message_id, m.ticket_id, m.sender_id AS admin_id,
                           m.body, m.delivery_attempts, t.user_id, t.public_id, t.status,
                           t.attachment_file_id, t.attachment_type
                    FROM ticket_messages m
                    JOIN tickets t ON t.id = m.ticket_id
                    WHERE m.id IN ({placeholders})
                    ORDER BY m.id ASC""",
                ids,
            )).fetchall()
            await db.commit()
            return [dict(row) for row in claimed]

    async def mark_admin_reply_delivery(
        self,
        message_id: int,
        success: bool,
        error: str | None = None,
        retry_after_seconds: int | float | None = None,
    ) -> None:
        timestamp = now_iso()
        async with self._connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (await db.execute(
                "SELECT ticket_id, sender_id, delivery_attempts FROM ticket_messages WHERE id = ? AND sender_type = 'admin'",
                (message_id,),
            )).fetchone()
            if not row:
                await db.commit()
                return
            attempts = max(1, int(row[2]))
            if success:
                await db.execute(
                    "UPDATE ticket_messages SET delivery_status = 'sent', delivery_error = NULL, delivery_locked_until = NULL, next_attempt_at = NULL WHERE id = ?",
                    (message_id,),
                )
                await db.execute(
                    """UPDATE tickets
                       SET status = 'ANSWERED', assigned_admin_id = ?, updated_at = ?
                       WHERE id = ?
                         AND status != 'ARCHIVED'
                         AND NOT EXISTS (
                             SELECT 1
                             FROM ticket_messages newer
                             WHERE newer.ticket_id = tickets.id
                               AND newer.sender_type = 'user'
                               AND newer.id > ?
                         )""",
                    (int(row[1]), timestamp, int(row[0]), int(message_id)),
                )
            else:
                retry_at = _next_delivery_attempt_at(attempts, retry_after_seconds)
                await db.execute(
                    "UPDATE ticket_messages SET delivery_status = 'failed', delivery_error = ?, delivery_locked_until = NULL, next_attempt_at = ? WHERE id = ?",
                    ((error or "Ошибка доставки")[:500], retry_at, message_id),
                )
            await db.commit()

    async def retry_admin_replies(self, ticket_id: int) -> int:
        timestamp = now_iso()
        async with self._connect() as db:
            cursor = await db.execute(
                """UPDATE ticket_messages
                   SET delivery_status = 'pending', delivery_attempts = 0,
                       delivery_error = NULL, delivery_locked_until = NULL, next_attempt_at = ?
                   WHERE ticket_id = ? AND sender_type = 'admin' AND delivery_status = 'failed'""",
                (timestamp, ticket_id),
            )
            await db.commit()
            return int(cursor.rowcount or 0)

    async def get_ticket_message(self, message_id: int) -> dict[str, Any] | None:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT * FROM ticket_messages WHERE id = ?", (message_id,))).fetchone()
            return dict(row) if row else None

    async def get_all_messages(self, ticket_id: int) -> list[dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                "SELECT * FROM ticket_messages WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,),
            )).fetchall()
            return [dict(row) for row in rows]

    async def search_tickets(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        escaped = (
            query.strip()
            .replace("\\", "\\\\")
            .replace("%", "\\%")
            .replace("_", "\\_")
        )
        needle = f"%{escaped}%"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute(
                """SELECT * FROM tickets WHERE CASEFOLD(public_id) LIKE CASEFOLD(?) ESCAPE '\\'
                   OR CASEFOLD(site_username) LIKE CASEFOLD(?) ESCAPE '\\'
                   OR CASEFOLD(telegram_username) LIKE CASEFOLD(?) ESCAPE '\\'
                   OR CASEFOLD(message) LIKE CASEFOLD(?) ESCAPE '\\'
                   OR CASEFOLD(context) LIKE CASEFOLD(?) ESCAPE '\\'
                   OR EXISTS (
                       SELECT 1 FROM ticket_messages
                       WHERE ticket_messages.ticket_id = tickets.id
                         AND CASEFOLD(ticket_messages.body) LIKE CASEFOLD(?) ESCAPE '\\'
                   )
                   ORDER BY id DESC LIMIT ?""",
                (needle, needle, needle, needle, needle, needle, limit),
            )).fetchall()
            return [dict(row) for row in rows]

    async def backup_to(self, destination: Path) -> Path:
        source_path = self.path.resolve()
        destination_path = destination.resolve()
        if source_path == destination_path:
            raise ValueError("Файл резервной копии не может совпадать с рабочей базой.")
        if not source_path.is_file():
            raise FileNotFoundError(f"Рабочая база SQLite не найдена: {source_path}")
        destination_path.parent.mkdir(parents=True, exist_ok=True)

        # Build and verify the copy beside the destination, then replace it
        # atomically. A failed backup must never leave a partial final file.
        temporary_path = destination_path.with_name(
            f".{destination_path.name}.{uuid4().hex}.tmp"
        )

        def _perform_backup() -> None:
            source = None
            target = None
            try:
                source = sqlite3.connect(source_path)
                target = sqlite3.connect(temporary_path)
                source.backup(target)
                integrity = target.execute("PRAGMA integrity_check").fetchone()
                if not integrity or integrity[0] != "ok":
                    raise sqlite3.DatabaseError(f"Проверка резервной копии не пройдена: {integrity}")
                foreign_key_errors = target.execute("PRAGMA foreign_key_check").fetchall()
                if foreign_key_errors:
                    raise sqlite3.DatabaseError("Резервная копия содержит ошибки внешних ключей.")
            finally:
                try:
                    if target is not None:
                        target.close()
                finally:
                    if source is not None:
                        source.close()

            os.replace(temporary_path, destination_path)

        try:
            await asyncio.to_thread(_perform_backup)
        except Exception:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                # Preserve the original backup failure; the hidden temp file
                # can be inspected and removed by an operator if necessary.
                pass
            raise
        return destination_path

    async def export_csv(self, utc_offset_minutes: int = 0) -> bytes:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            rows = await (await db.execute("SELECT * FROM tickets ORDER BY id DESC")).fetchall()
            message_rows = await (await db.execute(
                "SELECT ticket_id, sender_type, body, created_at, delivery_status FROM ticket_messages ORDER BY id ASC"
            )).fetchall()
        histories: dict[int, list[str]] = {}
        for row in message_rows:
            sender = "Администрация" if row["sender_type"] == "admin" else "Участник"
            status_note = " [не доставлено]" if row["sender_type"] == "admin" and row["delivery_status"] != "sent" else ""
            histories.setdefault(int(row["ticket_id"]), []).append(
                f"[{format_local(row['created_at'], utc_offset_minutes)}] {sender}{status_note}: {row['body']}"
            )

        offset_label = utc_offset_label(utc_offset_minutes)
        output = io.StringIO(newline="")
        writer = csv.writer(output, delimiter=";")
        writer.writerow([
            "ID", "Номер", "Telegram ID", "Telegram username", "Имя Telegram",
            "Ник на сайте", "Категория", "Контекст", "Сообщение", "История переписки", "Статус",
            "Ответственный admin ID", f"Создано ({offset_label})", f"Обновлено ({offset_label})",
        ])

        def safe_cell(value: Any) -> Any:
            if isinstance(value, str):
                probe = value.lstrip(" \t\r\n\v\f\ufeff")
                if probe.startswith(("=", "+", "-", "@")):
                    return "'" + value
            return value

        for row in rows:
            item = dict(row)
            writer.writerow([safe_cell(value) for value in [
                item.get("id"), item.get("public_id"), item.get("user_id"),
                item.get("telegram_username"), item.get("telegram_name"),
                item.get("site_username"), item.get("category"), item.get("context"),
                item.get("message"), "\n".join(histories.get(int(item["id"]), [])), item.get("status"),
                item.get("assigned_admin_id"),
                format_local(item.get("created_at"), utc_offset_minutes),
                format_local(item.get("updated_at"), utc_offset_minutes),
            ]])
        return output.getvalue().encode("utf-8-sig")
