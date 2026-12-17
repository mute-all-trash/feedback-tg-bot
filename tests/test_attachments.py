import asyncio
import io
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

from handlers.user import _verify_photo_attachment

from attachments import (
    MAX_ATTACHMENT_BYTES,
    attachment_too_large,
    document_content_matches,
    document_rejection_reason,
)


def make_document(
    *,
    filename: str = "report.pdf",
    size: int | None = 128,
    mime_type: str = "application/pdf",
) -> SimpleNamespace:
    return SimpleNamespace(file_name=filename, file_size=size, mime_type=mime_type)


def test_attachment_size_limit_allows_unknown_size_and_checks_known_boundary() -> None:
    assert not attachment_too_large(None)
    assert attachment_too_large(MAX_ATTACHMENT_BYTES + 1)
    assert not attachment_too_large(MAX_ATTACHMENT_BYTES)


def test_document_rejection_reason_accepts_supported_pdf() -> None:
    assert document_rejection_reason(make_document()) is None


def test_document_rejection_reason_rejects_unsupported_extension() -> None:
    reason = document_rejection_reason(make_document(filename="payload.exe"))
    assert reason is not None
    assert "не поддерживается" in reason


def test_document_rejection_reason_rejects_mismatched_mime_type() -> None:
    reason = document_rejection_reason(make_document(mime_type="image/png"))
    assert reason is not None
    assert "MIME" in reason


def test_document_rejection_reason_accepts_generic_mime_type() -> None:
    assert document_rejection_reason(
        make_document(filename="notes.txt", mime_type="application/octet-stream")
    ) is None


def test_document_content_matches_known_file_signatures() -> None:
    assert document_content_matches("file.pdf", b"%PDF-1.7 content")
    assert document_content_matches("file.png", b"\x89PNG\r\n\x1a\ncontent")
    assert document_content_matches("file.jpg", b"\xff\xd8\xffcontent")
    assert document_content_matches("file.txt", "Привет".encode("utf-8"))


def test_document_content_rejects_wrong_signature_and_empty_data() -> None:
    assert not document_content_matches("file.pdf", b"not a pdf")
    assert not document_content_matches("file.png", b"")
    assert not document_content_matches("file.exe", b"anything")


def test_docx_requires_expected_archive_members() -> None:
    valid_buffer = io.BytesIO()
    with zipfile.ZipFile(valid_buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")

    assert document_content_matches("report.docx", valid_buffer.getvalue())
    assert not document_content_matches("report.docx", b"not a zip file")


def test_document_rejection_reason_accepts_missing_file_size() -> None:
    assert document_rejection_reason(make_document(size=None)) is None



def test_photo_with_unknown_size_accepts_telegram_file_metadata_under_limit() -> None:
    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_size=1024, file_path="photo/path")),
        download_file=AsyncMock(),
    )
    photo = SimpleNamespace(file_id="photo-id", file_size=None)

    rejection = asyncio.run(_verify_photo_attachment(bot, photo))

    assert rejection is None
    bot.get_file.assert_awaited_once_with("photo-id")
    bot.download_file.assert_not_awaited()


def test_photo_with_unknown_size_rejects_telegram_file_metadata_over_limit() -> None:
    bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(file_size=MAX_ATTACHMENT_BYTES + 1, file_path="photo/path")
        ),
        download_file=AsyncMock(),
    )
    photo = SimpleNamespace(file_id="photo-id", file_size=None)

    rejection = asyncio.run(_verify_photo_attachment(bot, photo))

    assert rejection is not None
    assert "10 МБ" in rejection
    bot.download_file.assert_not_awaited()


def test_photo_with_unknown_telegram_size_checks_downloaded_bytes() -> None:
    async def download_file(file_path, destination, timeout):
        destination.write(b"x" * (MAX_ATTACHMENT_BYTES + 1))

    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_size=None, file_path="photo/path")),
        download_file=AsyncMock(side_effect=download_file),
    )
    photo = SimpleNamespace(file_id="photo-id", file_size=None)

    rejection = asyncio.run(_verify_photo_attachment(bot, photo))

    assert rejection is not None
    assert "10 МБ" in rejection
    bot.download_file.assert_awaited_once()
