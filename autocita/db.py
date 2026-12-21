"""SQLite storage for users, their booking requests and their appointments.

Every call opens its own short-lived connection: queries are tiny, so running them
synchronously from the bot's async handlers doesn't hold the event loop noticeably.
"""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo

from autocita.config import DATABASE_PATH

# DGT offices are in Spain, so "today" and booking times are Spanish time
TIMEZONE = ZoneInfo("Europe/Madrid")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY,
    first_name  TEXT NOT NULL,
    last_name   TEXT NOT NULL,
    dni         TEXT NOT NULL,
    email       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- What the user wants: acceptable offices (by priority) and dates.
-- A user has at most one active request (pending or searching) at a time.
CREATE TABLE IF NOT EXISTS booking_requests (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id INTEGER NOT NULL REFERENCES users (telegram_id) ON DELETE CASCADE,
    office_ids  TEXT NOT NULL,  -- JSON array of DGT office IDs, most preferred first
    init_date   TEXT NOT NULL,  -- YYYY-MM-DD, earliest acceptable date
    end_date    TEXT NOT NULL,  -- YYYY-MM-DD, latest acceptable date
    strategy    TEXT CHECK (strategy IN
                    ('OFFICE_PRIORITY', 'DATE_PRIORITY', 'OFFICE_AND_DATE_PRIORITY')),
    preferred_time TEXT,        -- HH:MM, book the free time closest to it; NULL: earliest
    status      TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                    ('pending', 'searching', 'booked', 'stopped')),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS booking_requests_user_status
    ON booking_requests (telegram_id, status);

-- Appointments booked on the DGT site for a user.
CREATE TABLE IF NOT EXISTS appointments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id  INTEGER NOT NULL REFERENCES users (telegram_id) ON DELETE CASCADE,
    office_id    INTEGER NOT NULL,
    date         TEXT NOT NULL,  -- YYYY-MM-DD
    time         TEXT NOT NULL,  -- HH:MM
    status       TEXT NOT NULL DEFAULT 'booked' CHECK (status IN ('booked', 'cancelled')),
    booked_at    TEXT NOT NULL,
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS appointments_user_status
    ON appointments (telegram_id, status, date);
"""


class Strategy(StrEnum):
    """How to decide whether a slot beats the user's existing appointment."""

    OFFICE_PRIORITY = "OFFICE_PRIORITY"
    DATE_PRIORITY = "DATE_PRIORITY"
    OFFICE_AND_DATE_PRIORITY = "OFFICE_AND_DATE_PRIORITY"


class RequestStatus(StrEnum):
    PENDING = "pending"  # collected, search not started yet
    SEARCHING = "searching"
    BOOKED = "booked"
    STOPPED = "stopped"  # stopped by the user or replaced by a newer request


ACTIVE_REQUEST_STATUSES = (RequestStatus.PENDING, RequestStatus.SEARCHING)


@dataclass(frozen=True)
class User:
    telegram_id: int
    first_name: str
    last_name: str
    dni: str
    email: str


@dataclass(frozen=True)
class BookingRequest:
    id: int
    telegram_id: int
    office_ids: list[int]
    init_date: date
    end_date: date
    strategy: Strategy | None
    status: RequestStatus
    preferred_time: time | None = None


@dataclass(frozen=True)
class Appointment:
    id: int
    telegram_id: int
    office_id: int
    date: date
    time: time
    status: str


def today() -> date:
    return datetime.now(TIMEZONE).date()


def _now() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="seconds")


@contextmanager
def _connect(path: Path | None = None):
    """Open a connection, commit on success, roll back on error, always close."""
    conn = sqlite3.connect(path or DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db(path: Path | None = None):
    path = path or DATABASE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection):
    """Bring databases created by older versions up to the current schema."""
    columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(booking_requests)")
    }
    if "preferred_time" not in columns:
        conn.execute("ALTER TABLE booking_requests ADD COLUMN preferred_time TEXT")


# ---------------------------------------------------------------------------- #
#                                     Users                                    #
# ---------------------------------------------------------------------------- #


def get_user(telegram_id: int) -> User | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT telegram_id, first_name, last_name, dni, email"
            " FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()
    return User(**row) if row else None


def save_user(user: User):
    """Create the user, or replace their personal data if they already exist."""
    now = _now()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO users
                (telegram_id, first_name, last_name, dni, email, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (telegram_id) DO UPDATE SET
                first_name = excluded.first_name,
                last_name  = excluded.last_name,
                dni        = excluded.dni,
                email      = excluded.email,
                updated_at = excluded.updated_at
            """,
            (
                user.telegram_id,
                user.first_name,
                user.last_name,
                user.dni,
                user.email,
                now,
                now,
            ),
        )


# ---------------------------------------------------------------------------- #
#                               Booking requests                               #
# ---------------------------------------------------------------------------- #


def _booking_request(row: sqlite3.Row) -> BookingRequest:
    return BookingRequest(
        id=row["id"],
        telegram_id=row["telegram_id"],
        office_ids=json.loads(row["office_ids"]),
        init_date=date.fromisoformat(row["init_date"]),
        end_date=date.fromisoformat(row["end_date"]),
        strategy=Strategy(row["strategy"]) if row["strategy"] else None,
        status=RequestStatus(row["status"]),
        preferred_time=(
            time.fromisoformat(row["preferred_time"]) if row["preferred_time"] else None
        ),
    )


def create_booking_request(
    telegram_id: int,
    office_ids: list[int],
    init_date: date,
    end_date: date,
    strategy: Strategy | None = None,
    preferred_time: time | None = None,
) -> BookingRequest:
    """Save a new pending request, stopping any request the user still had active."""
    now = _now()
    with _connect() as conn:
        conn.execute(
            f"UPDATE booking_requests SET status = ?, updated_at = ?"
            f" WHERE telegram_id = ? AND status IN"
            f" ({', '.join('?' * len(ACTIVE_REQUEST_STATUSES))})",
            (RequestStatus.STOPPED, now, telegram_id, *ACTIVE_REQUEST_STATUSES),
        )
        cursor = conn.execute(
            """
            INSERT INTO booking_requests
                (telegram_id, office_ids, init_date, end_date, strategy,
                 preferred_time, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                telegram_id,
                json.dumps(office_ids),
                init_date.isoformat(),
                end_date.isoformat(),
                strategy,
                preferred_time.strftime("%H:%M") if preferred_time else None,
                RequestStatus.PENDING,
                now,
                now,
            ),
        )
        row = conn.execute(
            "SELECT * FROM booking_requests WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _booking_request(row)


def get_active_booking_request(telegram_id: int) -> BookingRequest | None:
    with _connect() as conn:
        row = conn.execute(
            f"SELECT * FROM booking_requests WHERE telegram_id = ? AND status IN"
            f" ({', '.join('?' * len(ACTIVE_REQUEST_STATUSES))})"
            f" ORDER BY id DESC LIMIT 1",
            (telegram_id, *ACTIVE_REQUEST_STATUSES),
        ).fetchone()
    return _booking_request(row) if row else None


def get_booking_request(request_id: int) -> BookingRequest | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM booking_requests WHERE id = ?", (request_id,)
        ).fetchone()
    return _booking_request(row) if row else None


def get_booking_requests_with_status(status: RequestStatus) -> list[BookingRequest]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM booking_requests WHERE status = ? ORDER BY id", (status,)
        ).fetchall()
    return [_booking_request(row) for row in rows]


def set_booking_request_status(request_id: int, status: RequestStatus):
    with _connect() as conn:
        conn.execute(
            "UPDATE booking_requests SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), request_id),
        )


# ---------------------------------------------------------------------------- #
#                                 Appointments                                 #
# ---------------------------------------------------------------------------- #


def get_upcoming_appointment(telegram_id: int) -> Appointment | None:
    """The user's booked appointment from today on, if any (DGT allows only one)."""
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT id, telegram_id, office_id, date, time, status FROM appointments
            WHERE telegram_id = ? AND status = 'booked' AND date >= ?
            ORDER BY date, time LIMIT 1
            """,
            (telegram_id, today().isoformat()),
        ).fetchone()
    if not row:
        return None
    return Appointment(
        id=row["id"],
        telegram_id=row["telegram_id"],
        office_id=row["office_id"],
        date=date.fromisoformat(row["date"]),
        time=time.fromisoformat(row["time"]),
        status=row["status"],
    )


def create_appointment(
    telegram_id: int, office_id: int, day: date, slot_time: time
) -> Appointment:
    """Save an appointment just booked on the DGT site."""
    with _connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO appointments (telegram_id, office_id, date, time, booked_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                telegram_id,
                office_id,
                day.isoformat(),
                slot_time.strftime("%H:%M"),
                _now(),
            ),
        )
    return Appointment(
        id=cursor.lastrowid,
        telegram_id=telegram_id,
        office_id=office_id,
        date=day,
        time=slot_time,
        status="booked",
    )


def cancel_appointment(appointment_id: int):
    """Mark an appointment as cancelled on the DGT site."""
    with _connect() as conn:
        conn.execute(
            "UPDATE appointments SET status = 'cancelled', cancelled_at = ?"
            " WHERE id = ?",
            (_now(), appointment_id),
        )
