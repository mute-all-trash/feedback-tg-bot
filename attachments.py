from __future__ import annotations

import io
import zipfile
from pathlib import PurePosixPath
from typing import Any

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
ALLOWED_DOCUMENT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".txt", ".docx"}
EXPECTED_MIME_BY_EXTENSION = {
    ".pdf": {"application/pdf"},
    ".png": {"image/png"},
    ".jpg": {"image/jpeg"},
    ".jpeg": {"image/jpeg"},
    ".txt": {"text/plain"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
}
GENERIC_MIME_TYPES = {"", "application/octet-stream", "binary/octet-stream", "application/zip"}


def attachment_too_large(file_size: int | None) -> bool:
    return file_size is not None and file_size > MAX_ATTACHMENT_BYTES


def document_rejection_reason(document: Any) -> str | None:
    if attachment_too_large(getattr(document, "file_size", None)):
        return "Размер документа превышает 10 МБ."
    filename = (getattr(document, "file_name", None) or "").strip()
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.casefold()
    mime_type = (getattr(document, "mime_type", None) or "").split(";", 1)[0].strip().casefold()
    if suffix not in ALLOWED_DOCUMENT_EXTENSIONS:
        return "Формат документа не поддерживается. Разрешены PDF, PNG, JPG, TXT и DOCX."
    expected_mime_types = EXPECTED_MIME_BY_EXTENSION[suffix]
    if mime_type not in expected_mime_types and mime_type not in GENERIC_MIME_TYPES:
        return "MIME-тип документа не соответствует его расширению."
    return None


def document_content_matches(filename: str, data: bytes) -> bool:
    suffix = PurePosixPath((filename or "").replace("\\", "/")).suffix.casefold()
    if not data or len(data) > MAX_ATTACHMENT_BYTES:
        return False
    if suffix == ".pdf":
        return data.startswith(b"%PDF-")
    if suffix == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if suffix == ".txt":
        if b"\x00" in data:
            return False
        try:
            data.decode("utf-8-sig")
            return True
        except UnicodeDecodeError:
            try:
                data.decode("utf-16")
                return True
            except UnicodeDecodeError:
                return False
    if suffix == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                names = set(archive.namelist())
                if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                    return False
                total_uncompressed = sum(item.file_size for item in archive.infolist())
                return total_uncompressed <= 25 * 1024 * 1024
        except (OSError, zipfile.BadZipFile, RuntimeError):
            return False
    return False
