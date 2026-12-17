from __future__ import annotations

from html import escape

MAX_TELEGRAM_TEXT = 4096
DEFAULT_SUFFIX = "..."


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def escape_limited(
    text: object,
    max_raw: int | None = None,
    max_html: int | None = None,
    suffix: str = DEFAULT_SUFFIX,
) -> str:
    raw = "" if text is None else str(text)
    cut = False
    if max_raw is not None and len(raw) > max_raw:
        raw = raw[:max_raw]
        cut = True

    escaped = escape(raw)
    if max_html is None:
        if cut:
            escaped += escape(suffix)
        return escaped

    suffix_html = escape(suffix)
    suffix_len = utf16_len(suffix_html)
    budget = max(0, max_html - suffix_len)
    if utf16_len(escaped) > max_html - (suffix_len if cut else 0):
        cut = True
        low, high = 0, len(raw)
        while low < high:
            mid = (low + high + 1) // 2
            if utf16_len(escape(raw[:mid])) <= budget:
                low = mid
            else:
                high = mid - 1
        escaped = escape(raw[:low])

    if cut:
        escaped += suffix_html
    return escaped


def split_plain_text(text: str, limit: int = 4000) -> list[str]:
    if limit < 1:
        raise ValueError("Лимит длины части должен быть положительным.")
    if not text:
        return [""]
    chunks: list[str] = []
    start = 0
    units = 0
    for index, char in enumerate(text):
        char_units = 2 if ord(char) > 0xFFFF else 1
        if units + char_units > limit and index > start:
            chunks.append(text[start:index])
            start = index
            units = 0
        units += char_units
    chunks.append(text[start:])
    return chunks
