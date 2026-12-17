from pathlib import Path

import pytest

from config import ConfigError, Settings, _parse_ids, _parse_utc_offset


def make_settings(
    *,
    bot_token: str = "123456789:abcdefghijklmnopqrstuvwxyzABCDE",
    admin_ids_raw: str = "123456789",
    admin_chat_id_raw: str = "",
    utc_offset_raw: str = "",
    antispam_hmac_key: str = "a" * 32,
) -> Settings:
    return Settings(
        bot_token=bot_token,
        admin_ids_raw=admin_ids_raw,
        admin_chat_id_raw=admin_chat_id_raw,
        utc_offset_raw=utc_offset_raw,
        site_name="Test project",
        database_path=Path("test.sqlite3"),
        support_email="support@example.com",
        antispam_hmac_key=antispam_hmac_key,
    )


def test_parse_admin_ids_strips_spaces_and_removes_duplicates() -> None:
    assert _parse_ids(" 123, 456,123 ,, 789 ") == (123, 456, 789)


@pytest.mark.parametrize("value", ["not-an-id", "123,abc", "1.5"])
def test_parse_admin_ids_rejects_non_integer_values(value: str) -> None:
    with pytest.raises(ConfigError):
        _parse_ids(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", 180),
        ("+00:00", 0),
        ("+03:00", 180),
        ("-03:30", -210),
        ("+14:00", 840),
        ("-14:00", -840),
    ],
)
def test_parse_utc_offset(value: str, expected: int) -> None:
    assert _parse_utc_offset(value) == expected


@pytest.mark.parametrize("value", ["14:00", "+15:00", "-14:01", "+03:60", "+3:00", "abc"])
def test_parse_utc_offset_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ConfigError):
        _parse_utc_offset(value)


def test_settings_validation_accepts_valid_configuration() -> None:
    make_settings().validate()


def test_settings_validation_requires_bot_token() -> None:
    with pytest.raises(ConfigError, match="BOT_TOKEN"):
        make_settings(bot_token="").validate()


def test_settings_validation_requires_at_least_one_admin() -> None:
    with pytest.raises(ConfigError, match="ADMIN_IDS"):
        make_settings(admin_ids_raw=" , ").validate()


def test_settings_validation_rejects_invalid_admin_chat_id() -> None:
    with pytest.raises(ConfigError, match="ADMIN_CHAT_ID"):
        make_settings(admin_chat_id_raw="group").validate()


def test_settings_validation_requires_long_enough_antispam_key() -> None:
    with pytest.raises(ConfigError, match="ANTISPAM_HMAC_KEY"):
        make_settings(antispam_hmac_key="too-short").validate()


def test_settings_from_env_uses_defaults_for_empty_optional_values(monkeypatch) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456789:abcdefghijklmnopqrstuvwxyzABCDE")
    monkeypatch.setenv("ADMIN_IDS", "123456789")
    monkeypatch.setenv("DATABASE_PATH", "")
    monkeypatch.setenv("SITE_NAME", "   ")
    monkeypatch.setenv("SUPPORT_EMAIL", "   ")

    settings = Settings.from_env()

    from config import BASE_DIR

    assert settings.database_path == BASE_DIR / "data" / "feedback.sqlite3"
    assert settings.site_name == "Feedback Telegram Bot"
    assert settings.support_email == "141tv@inbox.ru"
