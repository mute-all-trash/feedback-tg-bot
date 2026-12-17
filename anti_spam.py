from __future__ import annotations

from typing import Any


def message_fingerprint_source(message: Any) -> str:
    content_type = str(getattr(message, "content_type", "message"))
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    parts: list[str] = [f"type:{content_type}"]
    if text:
        parts.append(f"text:{text}")

    for attribute in (
        "photo", "document", "animation", "audio", "video", "video_note",
        "voice", "sticker",
    ):
        item = getattr(message, attribute, None)
        if item:
            if isinstance(item, (list, tuple)):
                item = item[-1]
            unique_id = getattr(item, "file_unique_id", None)
            if unique_id:
                parts.append(f"{attribute}:{unique_id}")
                break

    contact = getattr(message, "contact", None)
    if contact:
        parts.append("contact:" + ":".join(
            str(getattr(contact, key, "") or "")
            for key in ("phone_number", "first_name", "last_name", "vcard")
        ))

    location = getattr(message, "location", None)
    if location:
        parts.append(f"location:{getattr(location, 'latitude', '')}:{getattr(location, 'longitude', '')}")

    venue = getattr(message, "venue", None)
    if venue:
        parts.append("venue:" + ":".join(
            str(getattr(venue, key, "") or "")
            for key in ("title", "address", "foursquare_id", "google_place_id")
        ))

    poll = getattr(message, "poll", None)
    if poll:
        parts.append(f"poll:{getattr(poll, 'id', '')}")

    dice = getattr(message, "dice", None)
    if dice:
        parts.append(f"dice:{getattr(dice, 'emoji', '')}:{getattr(dice, 'value', '')}")

    if len(parts) == 1:
        parts.append(f"message_id:{getattr(message, 'message_id', '')}")
    return "|".join(parts)
