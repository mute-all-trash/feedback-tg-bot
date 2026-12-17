from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

DEFAULT_UTC_OFFSET = "+03:00"


class ConfigError(RuntimeError):
    pass


def _parse_ids(raw: str) -> tuple[int, ...]:
    values: list[int] = []
    for item in raw.split(","):
        item = item.strip()
        if item:
            try:
                values.append(int(item))
            except ValueError as exc:
                raise ConfigError(f"ADMIN_IDS содержит некорректный ID: {item}") from exc
    return tuple(dict.fromkeys(values))


def _parse_utc_offset(raw: str) -> int:
    value = raw.strip()
    if not value:
        return _parse_utc_offset(DEFAULT_UTC_OFFSET)
    match = re.fullmatch(r"([+-])(\d{2}):(\d{2})", value)
    if not match or int(match.group(3)) >= 60:
        raise ConfigError(
            f"UTC_OFFSET должен быть в формате +HH:MM или -HH:MM в диапазоне от -14:00 до +14:00, получено: {value}"
        )
    minutes = int(match.group(2)) * 60 + int(match.group(3))
    if minutes > 14 * 60:
        raise ConfigError(
            f"UTC_OFFSET должен быть в формате +HH:MM или -HH:MM в диапазоне от -14:00 до +14:00, получено: {value}"
        )
    return minutes if match.group(1) == "+" else -minutes


@dataclass(frozen=True)
class Settings:
    bot_token: str
    admin_ids_raw: str
    admin_chat_id_raw: str
    utc_offset_raw: str
    site_name: str
    database_path: Path
    support_email: str
    antispam_hmac_key: str

    @classmethod
    def from_env(cls) -> "Settings":
        token = os.getenv("BOT_TOKEN", "").strip()
        database_value = os.getenv("DATABASE_PATH", "").strip()
        raw_db = Path(database_value or "data/feedback.sqlite3")
        database_path = raw_db if raw_db.is_absolute() else BASE_DIR / raw_db
        return cls(
            bot_token=token,
            admin_ids_raw=os.getenv("ADMIN_IDS", ""),
            admin_chat_id_raw=os.getenv("ADMIN_CHAT_ID", ""),
            utc_offset_raw=os.getenv("UTC_OFFSET", DEFAULT_UTC_OFFSET),
            site_name=os.getenv("SITE_NAME", "").strip() or "Feedback Telegram Bot",
            database_path=database_path,
            support_email=os.getenv("SUPPORT_EMAIL", "").strip() or "141tv@inbox.ru",
            antispam_hmac_key=os.getenv("ANTISPAM_HMAC_KEY", token).strip() or token,
        )

    @property
    def admin_ids(self) -> tuple[int, ...]:
        return _parse_ids(self.admin_ids_raw)

    @property
    def admin_chat_id(self) -> int | None:
        raw = self.admin_chat_id_raw.strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise ConfigError(f"ADMIN_CHAT_ID должен быть целым числом, получено: {raw}") from exc

    @property
    def utc_offset_minutes(self) -> int:
        return _parse_utc_offset(self.utc_offset_raw)

    def validate(self) -> None:
        if not self.bot_token or self.bot_token.startswith("PASTE_"):
            raise ConfigError("Не задан BOT_TOKEN. Вставьте токен от @BotFather в файл .env")
        admin_ids = self.admin_ids
        if not admin_ids:
            raise ConfigError("Не заданы ADMIN_IDS. Укажите Telegram ID хотя бы одного администратора в .env")
        _ = self.admin_chat_id
        _ = self.utc_offset_minutes
        if len(self.antispam_hmac_key) < 24:
            raise ConfigError("ANTISPAM_HMAC_KEY должен содержать не менее 24 символов или быть пустым для использования BOT_TOKEN.")


settings = Settings.from_env()
