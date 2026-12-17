from text_utils import escape_limited, split_plain_text, utf16_len


def test_escape_limited_escapes_html_characters() -> None:
    assert escape_limited("<admin & user>") == "&lt;admin &amp; user&gt;"


def test_escape_limited_handles_none() -> None:
    assert escape_limited(None) == ""


def test_escape_limited_adds_suffix_when_raw_text_is_truncated() -> None:
    assert escape_limited("<admin>", max_raw=3) == "&lt;ad..."


def test_escape_limited_respects_html_length_limit() -> None:
    result = escape_limited("<" * 100, max_html=20)
    assert len(result) <= 20
    assert result.endswith("...")


def test_split_plain_text_splits_into_chunks() -> None:
    assert split_plain_text("abcdefgh", limit=3) == ["abc", "def", "gh"]


def test_split_plain_text_returns_one_empty_chunk_for_empty_input() -> None:
    assert split_plain_text("") == [""]


def test_escape_limited_counts_utf16_units_for_emoji() -> None:
    result = escape_limited("😀" * 10, max_html=10)

    assert utf16_len(result) <= 10
    assert result == "😀😀😀..."


def test_escape_limited_counts_utf16_units_for_escaped_html() -> None:
    result = escape_limited("😀<" * 10, max_html=12)

    assert utf16_len(result) <= 12
    assert result == "😀&lt;😀..."
    assert result.count("&lt;") == 1


def test_split_plain_text_counts_utf16_units_without_breaking_emoji() -> None:
    chunks = split_plain_text("😀" * 5, limit=4)

    assert chunks == ["😀😀", "😀😀", "😀"]
    assert all(utf16_len(chunk) <= 4 for chunk in chunks)


def test_escape_limited_handles_utf16_overflow_in_prefix_budget() -> None:
    from notifications import ticket_notification_text
    from text_utils import MAX_TELEGRAM_TEXT

    text = ticket_notification_text(
        {
            "public_id": "FB-000001",
            "category": "bug",
            "site_username": "😀" * 50,
            "telegram_username": "😀" * 16,
            "user_id": 123,
            "context": "😀" * 300,
            "message": "😀" * 1200,
        }
    )

    assert utf16_len(text) <= MAX_TELEGRAM_TEXT
