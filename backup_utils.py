from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

BACKUP_GLOB = "feedback-telegram-bot-*.sqlite3"


def prune_backup_files(directory: Path, keep: int = 5) -> list[Path]:
    """Keep the newest local SQLite backups and remove older matching files.

    Symlinks and unrelated files are deliberately ignored. A minimum of one
    backup is always retained to avoid accidental removal of every copy.
    """
    if keep < 1:
        raise ValueError("Нужно сохранить хотя бы одну резервную копию.")

    candidates: list[tuple[int, str, Path]] = []
    for path in directory.glob(BACKUP_GLOB):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
        except FileNotFoundError:
            continue
        candidates.append((stat.st_mtime_ns, path.name, path))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    removed: list[Path] = []
    for _, _, path in candidates[keep:]:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        removed.append(path)
    return removed


def new_backup_path(directory: Path) -> Path:
    """Return a timestamped backup path that is unique across rapid invocations."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    unique_suffix = uuid4().hex[:8]
    return directory / f"feedback-telegram-bot-{timestamp}-{unique_suffix}.sqlite3"
