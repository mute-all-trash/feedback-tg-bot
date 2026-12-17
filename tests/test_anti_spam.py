from types import SimpleNamespace

from anti_spam import message_fingerprint_source


def test_text_fingerprint_contains_content_type_and_text() -> None:
    message = SimpleNamespace(
        content_type="text",
        text="Повторное обращение",
        caption=None,
        message_id=42,
    )
    assert message_fingerprint_source(message) == "type:text|text:Повторное обращение"


def test_photo_fingerprint_uses_stable_file_unique_id() -> None:
    photo = SimpleNamespace(file_unique_id="photo-unique-id")
    message = SimpleNamespace(
        content_type="photo",
        text=None,
        caption="Подпись",
        photo=[photo],
    )
    assert message_fingerprint_source(message) == "type:photo|text:Подпись|photo:photo-unique-id"


def test_fingerprint_falls_back_to_message_id_for_empty_message() -> None:
    message = SimpleNamespace(content_type="sticker", message_id=17)
    assert message_fingerprint_source(message) == "type:sticker|message_id:17"
