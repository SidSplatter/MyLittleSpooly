"""Environment configuration loader for My Little Spooly."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _parse_bool(value: str, default: bool = False) -> bool:
    if value == "":
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")


def _parse_int(value: str, default: int) -> int:
    if value.strip() == "":
        return default
    return int(value)


def _parse_float(value: str, default: float) -> float:
    if value.strip() == "":
        return default
    return float(value)


def _parse_chat_ids(value: str) -> set[int]:
    ids: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        ids.add(int(part))
    return ids


@dataclass(frozen=True)
class Config:
    p1s_ip: str
    p1s_serial: str
    p1s_access_code: str
    p1s_ftps_port: int
    p1s_mqtt_port: int
    telegram_bot_token: str
    telegram_allowed_chat_ids: set[int]
    db_path: Path
    default_low_warn_g: float
    log_level: str
    dry_run: bool

    @property
    def mqtt_report_topic(self) -> str:
        return f"device/{self.p1s_serial}/report"

    @property
    def mqtt_request_topic(self) -> str:
        return f"device/{self.p1s_serial}/request"


def load_config(env_file: str | Path | None = None, *, require_telegram: bool = False) -> Config:
    """Load and validate configuration from .env/environment variables."""
    if env_file is None:
        load_dotenv()
    else:
        load_dotenv(Path(env_file))

    p1s_ip = os.getenv("P1S_IP", "").strip()
    p1s_serial = os.getenv("P1S_SERIAL", "").strip()
    p1s_access_code = os.getenv("P1S_ACCESS_CODE", "").strip()

    missing = [
        name
        for name, value in (
            ("P1S_IP", p1s_ip),
            ("P1S_SERIAL", p1s_serial),
            ("P1S_ACCESS_CODE", p1s_access_code),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

    telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_allowed_chat_ids = _parse_chat_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", ""))
    if require_telegram:
        missing_telegram: list[str] = []
        if not telegram_bot_token:
            missing_telegram.append("TELEGRAM_BOT_TOKEN")
        if not telegram_allowed_chat_ids:
            missing_telegram.append("TELEGRAM_ALLOWED_CHAT_IDS")
        if missing_telegram:
            raise ValueError(
                "Missing required Telegram environment variables: " + ", ".join(missing_telegram)
            )

    db_path = Path(os.getenv("DB_PATH", "./filament.db").strip() or "./filament.db")
    return Config(
        p1s_ip=p1s_ip,
        p1s_serial=p1s_serial,
        p1s_access_code=p1s_access_code,
        p1s_ftps_port=_parse_int(os.getenv("P1S_FTPS_PORT", "990"), 990),
        p1s_mqtt_port=_parse_int(os.getenv("P1S_MQTT_PORT", "8883"), 8883),
        telegram_bot_token=telegram_bot_token,
        telegram_allowed_chat_ids=telegram_allowed_chat_ids,
        db_path=db_path,
        default_low_warn_g=_parse_float(os.getenv("DEFAULT_LOW_WARN_G", "150"), 150.0),
        log_level=(os.getenv("LOG_LEVEL", "INFO").strip() or "INFO").upper(),
        dry_run=_parse_bool(os.getenv("DRY_RUN", "false"), False),
    )
