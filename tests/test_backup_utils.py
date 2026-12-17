from pathlib import Path

import pytest

from backup_utils import prune_backup_files


def create_backup(directory: Path, name: str, timestamp: int) -> Path:
    path = directory / name
    path.write_bytes(b"sqlite test backup")
    path.touch()
    import os
    os.utime(path, ns=(timestamp, timestamp))
    return path


def test_prune_backup_files_keeps_newest_five_and_deletes_older(tmp_path: Path) -> None:
    backups = [
        create_backup(tmp_path, f"feedback-telegram-bot-{index:02}.sqlite3", index)
        for index in range(1, 8)
    ]
    unrelated = tmp_path / "do-not-delete.sqlite3"
    unrelated.write_bytes(b"keep")

    removed = prune_backup_files(tmp_path, keep=5)

    assert {path.name for path in removed} == {
        "feedback-telegram-bot-01.sqlite3",
        "feedback-telegram-bot-02.sqlite3",
    }
    assert all(path.exists() for path in backups[2:])
    assert unrelated.exists()


def test_prune_backup_files_keeps_everything_when_under_limit(tmp_path: Path) -> None:
    backup = create_backup(tmp_path, "feedback-telegram-bot-one.sqlite3", 1)
    assert prune_backup_files(tmp_path, keep=5) == []
    assert backup.exists()


def test_prune_backup_files_rejects_zero_or_negative_keep_count(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        prune_backup_files(tmp_path, keep=0)


def test_prune_backup_files_does_not_follow_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "external.sqlite3"
    target.write_bytes(b"external")
    link = tmp_path / "feedback-telegram-bot-link.sqlite3"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable on this platform")

    assert prune_backup_files(tmp_path, keep=1) == []
    assert link.is_symlink()
    assert target.exists()


def test_new_backup_path_is_unique_and_matches_retention_pattern(tmp_path: Path) -> None:
    from backup_utils import BACKUP_GLOB, new_backup_path

    first = new_backup_path(tmp_path)
    second = new_backup_path(tmp_path)

    assert first != second
    assert first.parent == tmp_path
    assert second.parent == tmp_path
    assert first.match(BACKUP_GLOB)
    assert second.match(BACKUP_GLOB)


def test_prune_backup_files_can_free_space_before_new_backup(tmp_path: Path) -> None:
    backups = [
        create_backup(tmp_path, f"feedback-telegram-bot-{index:02}.sqlite3", index)
        for index in range(1, 4)
    ]

    removed = prune_backup_files(tmp_path, keep=1)

    assert {path.name for path in removed} == {
        "feedback-telegram-bot-01.sqlite3",
        "feedback-telegram-bot-02.sqlite3",
    }
    assert backups[2].exists()
