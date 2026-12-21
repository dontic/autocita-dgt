"""Settings read from environment variables (and a .env file, if present)."""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# Users, booking requests and appointments are stored here (mount ./data as a volume)
DATABASE_PATH = Path("data/autocita.db")


@dataclass(frozen=True)
class Config:
    debug: bool
    telegram_bot_token: str
    # Empty means everyone may use the bot
    telegram_allowed_ids: frozenset[int]
    availability_check_wait_time_minutes: int


def _parse_allowed_ids(raw: str) -> frozenset[int]:
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            raise SystemExit(
                f"TELEGRAM_ALLOWED_IDS must be a comma-separated list of numeric "
                f"Telegram user IDs, got {part!r}"
            )
    return frozenset(ids)


def load_config() -> Config:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is required")

    raw_wait = os.getenv("AVAILABILITY_CHECK_WAIT_TIME_MINUTES", "10").strip()
    try:
        wait = int(raw_wait)
    except ValueError:
        wait = 0
    if wait < 1:
        raise SystemExit(
            f"AVAILABILITY_CHECK_WAIT_TIME_MINUTES must be a whole number of minutes "
            f"(1 or more), got {raw_wait!r}"
        )

    return Config(
        debug=os.getenv("DEBUG", "").strip().lower() == "true",
        telegram_bot_token=token,
        telegram_allowed_ids=_parse_allowed_ids(os.getenv("TELEGRAM_ALLOWED_IDS", "")),
        availability_check_wait_time_minutes=wait,
    )


def setup_logging(debug: bool):
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs every request URL at INFO, and Telegram API URLs contain the bot token
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # DEBUG is for our own logs; the Telegram library logs every poll at DEBUG
    logging.getLogger("telegram").setLevel(logging.INFO)
