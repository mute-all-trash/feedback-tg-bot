import asyncio
import sqlite3

import pytest

from db import ArchivedTicketError, Database, UserBlockedError, format_local, utc_offset_label


def init_database(path):
    database = Database(path, "test-secret-" + "x" * 24)
    asyncio.run(database.init())
    return database


def create_ticket(database, **overrides):
    values = {
        "user_id": 123456,
        "telegram_username": "tester",
        "telegram_name": "Test User",
        "site_username": "@tester",
        "category": "bug",
        "context": "Test context",
        "message": "Test message body",
    }
    values.update(overrides)
    return asyncio.run(database.create_ticket(**values))


def test_database_schema_initializes_and_is_idempotent(tmp_path) -> None:
    database_path = tmp_path / "feedback.sqlite3"

    async def initialize_twice() -> None:
        database = Database(database_path, "test-secret-" + "x" * 24)
        await database.init()
        await database.init()

    asyncio.run(initialize_twice())

    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {
            "tickets",
            "ticket_messages",
            "user_blocks",
            "user_block_events",
            "suspicious_activity",
            "notification_outbox",
        }.issubset(tables)

        foreign_keys = connection.execute(
            "PRAGMA foreign_key_list(ticket_messages)"
        ).fetchall()
        assert any(row[2] == "tickets" for row in foreign_keys)


def test_create_ticket_adds_admin_notification_outbox_events(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(
        database,
        attachment_type="photo",
        attachment_file_id="telegram-file-id",
        notification_recipients=(111, 222, 111),
    )

    async def inspect():
        events = await database.claim_notification_outbox(limit=10)
        return events

    events = asyncio.run(inspect())
    assert len(events) == 4
    assert {item["recipient_id"] for item in events} == {111, 222}
    assert {item["event_type"] for item in events} == {"ticket_created", "ticket_attachment"}
    assert all(item["ticket_id"] == ticket["id"] for item in events)


def test_user_cannot_append_message_to_another_users_ticket(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def attempt():
        await database.add_message(ticket["id"], "user", 999999, "Попытка чужого ответа")

    with pytest.raises(ValueError, match="принадлежит другому"):
        asyncio.run(attempt())


def test_user_cannot_reply_to_archived_or_blocked_ticket(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def archive_and_reply():
        await database.set_status(ticket["id"], "ARCHIVED")
        await database.add_message(ticket["id"], "user", ticket["user_id"], "Новый ответ")

    with pytest.raises(ArchivedTicketError):
        asyncio.run(archive_and_reply())

    ticket2 = create_ticket(database, user_id=234567)
    async def block_and_reply():
        await database.block_user(ticket2["user_id"], 999, "Проверка блокировки")
        await database.add_message(ticket2["id"], "user", ticket2["user_id"], "Новый ответ")

    with pytest.raises(UserBlockedError):
        asyncio.run(block_and_reply())


def test_admin_reply_is_queued_and_marks_ticket_answered_after_delivery(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def flow():
        message_id = await database.queue_admin_reply(ticket["id"], 777, "Ответ администрации")
        pending = await database.get_pending_admin_replies()
        claimed = next(item for item in pending if item["message_id"] == message_id)
        await database.mark_admin_reply_delivery(message_id, True)
        saved = await database.get_ticket_message(message_id)
        updated_ticket = await database.get_ticket(ticket["id"])
        return claimed, saved, updated_ticket

    claimed, saved, updated = asyncio.run(flow())
    assert claimed["user_id"] == ticket["user_id"]
    assert saved["delivery_status"] == "sent"
    assert updated["status"] == "ANSWERED"


def test_backup_to_creates_integrity_checked_database_copy(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    create_ticket(database)
    destination = tmp_path / "backups" / "copy.sqlite3"

    result = asyncio.run(database.backup_to(destination))

    assert result == destination
    with sqlite3.connect(destination) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 1
    assert list(destination.parent.glob(f".{destination.name}.*.tmp")) == []


def test_backup_to_refuses_to_create_a_backup_from_a_missing_database(tmp_path) -> None:
    database = Database(tmp_path / "missing.sqlite3", "test-secret-" + "x" * 24)
    destination = tmp_path / "backups" / "copy.sqlite3"

    with pytest.raises(FileNotFoundError, match="Рабочая база SQLite не найдена"):
        asyncio.run(database.backup_to(destination))

    assert not destination.exists()
    assert list(destination.parent.glob(f".{destination.name}.*.tmp")) == []


def test_backup_to_preserves_previous_destination_when_source_is_corrupt(tmp_path) -> None:
    source_path = tmp_path / "broken.sqlite3"
    source_path.write_bytes(b"not a SQLite database")
    database = Database(source_path, "test-secret-" + "x" * 24)
    destination = tmp_path / "backups" / "copy.sqlite3"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"previous verified backup placeholder")

    with pytest.raises(sqlite3.DatabaseError):
        asyncio.run(database.backup_to(destination))

    assert destination.read_bytes() == b"previous verified backup placeholder"
    assert list(destination.parent.glob(f".{destination.name}.*.tmp")) == []


def test_export_csv_neutralizes_spreadsheet_formula_cells(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    create_ticket(database, site_username="=HYPERLINK(\"https://example.com\")")

    content = asyncio.run(database.export_csv()).decode("utf-8-sig")

    assert "'=HYPERLINK(" in content


def test_utc_offset_label_formats_positive_and_negative_offsets() -> None:
    assert utc_offset_label(180) == "UTC+03:00"
    assert utc_offset_label(-210) == "UTC-03:30"


def test_format_local_converts_utc_timestamp() -> None:
    assert format_local("2024-01-02T12:30:00+00:00", 180) == "2024-01-02 15:30 UTC+03:00"


def test_format_local_preserves_unparseable_input() -> None:
    assert format_local("not-a-date", 0) == "not-a-date"


def test_list_tickets_treats_category_filter_as_parameter_not_sql(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    create_ticket(database)

    tickets, total = asyncio.run(database.list_tickets("cat_bug' OR 1=1 --", page=0))

    assert tickets == []
    assert total == 0



def test_set_status_rejects_unknown_status_without_changing_ticket(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    with pytest.raises(ValueError, match="Недопустимый статус"):
        asyncio.run(database.set_status(ticket["id"], "BROKEN"))

    saved = asyncio.run(database.get_ticket(ticket["id"]))
    assert saved["status"] == "NEW"


def test_notification_outbox_failure_obeys_retry_backoff(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    create_ticket(database, notification_recipients=(111,))

    async def fail_first_event():
        claimed = await database.claim_notification_outbox(limit=1)
        assert len(claimed) == 1
        await database.mark_notification_outbox(claimed[0]["id"], False, "temporary Telegram error")
        return claimed[0]["id"]

    event_id = asyncio.run(fail_first_event())
    with sqlite3.connect(database.path) as connection:
        status, attempts, next_attempt_at = connection.execute(
            "SELECT status, attempts, next_attempt_at FROM notification_outbox WHERE id = ?",
            (event_id,),
        ).fetchone()

    assert status == "failed"
    assert attempts == 1
    assert next_attempt_at is not None
    assert asyncio.run(database.claim_notification_outbox(limit=1)) == []


def test_admin_reply_failure_waits_for_backoff_and_manual_retry_resets_it(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def fail_and_retry():
        message_id = await database.queue_admin_reply(ticket["id"], 777, "Ответ администрации")
        claimed = await database.get_pending_admin_replies(limit=10)
        assert len(claimed) == 1
        await database.mark_admin_reply_delivery(message_id, False, "temporary Telegram error")
        failed = await database.get_ticket_message(message_id)
        pending_during_backoff = await database.get_pending_admin_replies(limit=10)
        ticket_after_failure = await database.get_ticket(ticket["id"])

        reset_count = await database.retry_admin_replies(ticket["id"])
        claimed_again = await database.get_pending_admin_replies(limit=10)
        retried = await database.get_ticket_message(message_id)
        return failed, pending_during_backoff, ticket_after_failure, reset_count, claimed_again, retried

    failed, pending_during_backoff, ticket_after_failure, reset_count, claimed_again, retried = asyncio.run(fail_and_retry())
    assert failed["delivery_status"] == "failed"
    assert failed["delivery_attempts"] == 1
    assert failed["next_attempt_at"] is not None
    assert pending_during_backoff == []
    assert ticket_after_failure["status"] == "NEW"
    assert reset_count == 1
    assert len(claimed_again) == 1
    assert claimed_again[0]["message_id"] == failed["id"]
    assert retried["delivery_status"] == "sending"
    assert retried["delivery_attempts"] == 1



def test_retry_notification_outbox_resets_failed_events_only(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database, notification_recipients=(111,))

    async def fail_and_retry():
        claimed = await database.claim_notification_outbox(limit=1)
        assert len(claimed) == 1
        event_id = claimed[0]["id"]
        await database.mark_notification_outbox(event_id, False, "temporary error")
        failed_count = await database.count_failed_notification_outbox(ticket["id"])
        reset_count = await database.retry_notification_outbox(ticket["id"])
        event = await database.claim_notification_outbox(limit=1)
        return failed_count, reset_count, event

    failed_count, reset_count, event = asyncio.run(fail_and_retry())

    assert failed_count == 1
    assert reset_count == 1
    assert len(event) == 1
    assert event[0]["status"] == "processing"
    assert event[0]["attempts"] == 1


def test_retry_notification_outbox_does_not_reset_active_delivery(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database, notification_recipients=(111,))

    async def claim_and_retry():
        claimed = await database.claim_notification_outbox(limit=1)
        assert len(claimed) == 1
        reset_count = await database.retry_notification_outbox(ticket["id"])
        with sqlite3.connect(database.path) as connection:
            status = connection.execute(
                "SELECT status FROM notification_outbox WHERE id = ?",
                (claimed[0]["id"],),
            ).fetchone()[0]
        return reset_count, status

    reset_count, status = asyncio.run(claim_and_retry())

    assert reset_count == 0
    assert status == "processing"



def test_retry_admin_replies_does_not_reset_active_delivery(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def claim_and_retry():
        message_id = await database.queue_admin_reply(ticket["id"], 777, "Ответ администрации")
        claimed = await database.get_pending_admin_replies(limit=10)
        assert len(claimed) == 1
        reset_count = await database.retry_admin_replies(ticket["id"])
        saved = await database.get_ticket_message(message_id)
        return reset_count, saved

    reset_count, saved = asyncio.run(claim_and_retry())

    assert reset_count == 0
    assert saved["delivery_status"] == "sending"
    assert saved["delivery_locked_until"] is not None



def test_get_failed_notification_outbox_returns_retry_diagnostics(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database, notification_recipients=(111, 222))

    async def fail_one():
        events = await database.claim_notification_outbox(limit=2)
        assert len(events) == 2
        await database.mark_notification_outbox(events[0]["id"], False, "Forbidden: chat not found")
        count = await database.count_failed_notification_outbox(ticket["id"])
        failures = await database.get_failed_notification_outbox(ticket["id"], limit=3)
        return count, failures

    count, failures = asyncio.run(fail_one())

    assert count == 1
    assert len(failures) == 1
    assert failures[0]["event_type"] == "ticket_created"
    assert failures[0]["recipient_id"] == 111
    assert failures[0]["attempts"] == 1
    assert failures[0]["last_error"] == "Forbidden: chat not found"
    assert failures[0]["next_attempt_at"] is not None



def test_database_migrates_legacy_schema_without_losing_delivery_data(tmp_path) -> None:
    database_path = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.executescript(
            """
            CREATE TABLE tickets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL DEFAULT 'bug',
                created_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE ticket_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticket_id INTEGER NOT NULL,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO tickets(id, user_id, category, created_at, updated_at)
            VALUES (17, 2222, 'bug', '2025-01-01T00:00:00+00:00', '2025-01-01T00:00:00+00:00');
            INSERT INTO ticket_messages(id, ticket_id, body, created_at)
            VALUES (31, 17, 'Legacy conversation message', '2025-01-01T00:01:00+00:00');
            """
        )

    database = Database(database_path, "test-secret-" + "x" * 24)
    asyncio.run(database.init())
    asyncio.run(database.init())

    with sqlite3.connect(database_path) as connection:
        ticket = connection.execute(
            "SELECT public_id, user_id, status, site_username, message FROM tickets WHERE id = 17"
        ).fetchone()
        message = connection.execute(
            "SELECT sender_type, sender_id, body, delivery_status, delivery_attempts, delivery_locked_until "
            "FROM ticket_messages WHERE id = 31"
        ).fetchone()
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        indexes = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }

    assert ticket[0] == "FB-000017"
    assert ticket[1] == 2222
    assert ticket[2] == "NEW"
    assert message[:5] == ("user", 0, "Legacy conversation message", "sent", 0)
    assert message[5] is None
    assert version == 4
    assert {
        "idx_ticket_messages_delivery",
        "idx_notification_outbox_delivery",
        "idx_tickets_public_id",
    }.issubset(indexes)


@pytest.mark.parametrize("queue_kind", ["outbox", "reply"])
def test_expired_delivery_lease_is_reclaimed_after_database_restart(tmp_path, queue_kind) -> None:
    database_path = tmp_path / f"{queue_kind}.sqlite3"
    database = init_database(database_path)
    ticket = create_ticket(
        database,
        notification_recipients=(111,) if queue_kind == "outbox" else (),
    )

    async def claim_first_attempt():
        if queue_kind == "outbox":
            claimed = await database.claim_notification_outbox(limit=1)
            assert len(claimed) == 1
            row_id = claimed[0]["id"]
            update_sql = "UPDATE notification_outbox SET locked_until = ? WHERE id = ?"
        else:
            row_id = await database.queue_admin_reply(ticket["id"], 777, "Admin reply")
            claimed = await database.get_pending_admin_replies(limit=1)
            assert len(claimed) == 1
            update_sql = "UPDATE ticket_messages SET delivery_locked_until = ? WHERE id = ?"

        with sqlite3.connect(database_path) as connection:
            connection.execute(update_sql, ("2000-01-01T00:00:00+00:00", row_id))
            connection.commit()
        return row_id

    row_id = asyncio.run(claim_first_attempt())

    # A new Database object and init() model a process restart over the same file.
    restarted = Database(database_path, "test-secret-" + "x" * 24)
    asyncio.run(restarted.init())

    if queue_kind == "outbox":
        recovered = asyncio.run(restarted.claim_notification_outbox(limit=1))
        assert len(recovered) == 1
        assert recovered[0]["id"] == row_id
        assert recovered[0]["status"] == "processing"
        assert recovered[0]["attempts"] == 2
    else:
        recovered = asyncio.run(restarted.get_pending_admin_replies(limit=1))
        assert len(recovered) == 1
        assert recovered[0]["message_id"] == row_id
        assert recovered[0]["delivery_attempts"] == 2



def test_set_status_requires_existing_ticket_and_ignores_duplicate_transition(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def flow():
        first_change = await database.set_status(ticket["id"], "ARCHIVED")
        duplicate_change = await database.set_status(ticket["id"], "ARCHIVED", admin_id=888)
        saved = await database.get_ticket(ticket["id"])
        return first_change, duplicate_change, saved

    first_change, duplicate_change, saved = asyncio.run(flow())

    assert first_change is True
    assert duplicate_change is False
    assert saved["status"] == "ARCHIVED"
    # A duplicate click must not silently reassign an already archived ticket.
    assert saved["assigned_admin_id"] is None

    with pytest.raises(ValueError, match="Обращение не найдено"):
        asyncio.run(database.set_status(ticket["id"] + 999, "NEW"))


def test_archive_and_restore_preserve_message_history_and_pending_notifications(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database, notification_recipients=(111,))

    async def lifecycle():
        await database.add_message(
            ticket["id"], "user", ticket["user_id"], "Первое дополнительное сообщение",
            notification_recipients=(111,),
        )
        before = await database.get_all_messages(ticket["id"])
        with sqlite3.connect(database.path) as connection:
            pending_before = connection.execute(
                "SELECT id, event_type, status FROM notification_outbox WHERE ticket_id = ? ORDER BY id",
                (ticket["id"],),
            ).fetchall()
        await database.set_status(ticket["id"], "ARCHIVED")
        archived = await database.get_ticket(ticket["id"])
        with pytest.raises(ArchivedTicketError):
            await database.add_message(
                ticket["id"], "user", ticket["user_id"], "Сообщение в архив",
                notification_recipients=(111,),
            )
        await database.set_status(ticket["id"], "IN_PROGRESS", admin_id=777)
        restored = await database.get_ticket(ticket["id"])
        after = await database.get_all_messages(ticket["id"])
        with sqlite3.connect(database.path) as connection:
            pending_after = connection.execute(
                "SELECT id, event_type, status FROM notification_outbox WHERE ticket_id = ? ORDER BY id",
                (ticket["id"],),
            ).fetchall()
        return before, pending_before, archived, restored, after, pending_after

    before, pending_before, archived, restored, after, pending_after = asyncio.run(lifecycle())

    assert archived["status"] == "ARCHIVED"
    assert restored["status"] == "IN_PROGRESS"
    assert restored["assigned_admin_id"] == 777
    assert [item["body"] for item in after] == [item["body"] for item in before]
    assert len(after) == 1
    assert pending_after == pending_before
    assert len(pending_after) == 2


def test_late_admin_delivery_does_not_mark_ticket_answered_after_newer_user_message(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def flow():
        message_id = await database.queue_admin_reply(ticket["id"], 777, "Ответ администрации")
        await database.get_pending_admin_replies(limit=10)
        await database.add_message(
            ticket["id"], "user", ticket["user_id"], "Новое сообщение после ответа",
            notification_recipients=(111,),
        )
        await database.mark_admin_reply_delivery(message_id, True)
        saved_message = await database.get_ticket_message(message_id)
        saved_ticket = await database.get_ticket(ticket["id"])
        history = await database.get_all_messages(ticket["id"])
        return saved_message, saved_ticket, history

    saved_message, saved_ticket, history = asyncio.run(flow())

    assert saved_message["delivery_status"] == "sent"
    assert saved_ticket["status"] == "NEW"
    assert [item["sender_type"] for item in history] == ["admin", "user"]
    assert [item["body"] for item in history] == [
        "Ответ администрации",
        "Новое сообщение после ответа",
    ]


def test_late_admin_delivery_does_not_unarchive_ticket(tmp_path) -> None:
    database = init_database(tmp_path / "feedback.sqlite3")
    ticket = create_ticket(database)

    async def flow():
        message_id = await database.queue_admin_reply(ticket["id"], 777, "Ответ до архива")
        await database.get_pending_admin_replies(limit=10)
        await database.set_status(ticket["id"], "ARCHIVED")
        await database.mark_admin_reply_delivery(message_id, True)
        return await database.get_ticket(ticket["id"]), await database.get_ticket_message(message_id)

    saved_ticket, saved_message = asyncio.run(flow())

    assert saved_message["delivery_status"] == "sent"
    assert saved_ticket["status"] == "ARCHIVED"
