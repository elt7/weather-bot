"""Persistência leve em SQLite para o bot de clima.

Guarda cidade favorita, fuso, alerta diário, alertas de mudança,
último snapshot do clima e cooldowns por usuário.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

DEFAULT_DB_PATH = "./bot_data.db"
DEFAULT_TIMEZONE = "America/Manaus"
DEFAULT_DAILY_TIME = "07:00"

_LOCK = threading.RLock()
_CONN: sqlite3.Connection | None = None
_DB_PATH: str | None = None


def db_path() -> str:
    return (os.getenv("DB_PATH") or DEFAULT_DB_PATH).strip() or DEFAULT_DB_PATH


def _connect(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str | None = None) -> str:
    """Abre (ou reabre) o banco e garante o schema."""
    global _CONN, _DB_PATH
    target = path or db_path()
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
            _CONN = None
        _CONN = _connect(target)
        _DB_PATH = target
        _CONN.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                chat_id INTEGER NOT NULL,
                city_name TEXT,
                admin1 TEXT,
                country TEXT,
                lat REAL,
                lon REAL,
                timezone TEXT,
                daily_alert_enabled INTEGER NOT NULL DEFAULT 0,
                daily_alert_time TEXT NOT NULL DEFAULT '07:00',
                change_alerts_enabled INTEGER NOT NULL DEFAULT 0,
                last_daily_sent_date TEXT,
                last_temp REAL,
                last_feels REAL,
                last_weather_code INTEGER,
                last_wind REAL,
                last_precip REAL,
                last_raining INTEGER,
                last_checked_at TEXT,
                last_view_json TEXT
            );

            CREATE TABLE IF NOT EXISTS alert_cooldowns (
                user_id INTEGER NOT NULL,
                alert_type TEXT NOT NULL,
                last_sent_at TEXT NOT NULL,
                PRIMARY KEY (user_id, alert_type)
            );
            """
        )
        _CONN.commit()
        return target


def close_db() -> None:
    global _CONN, _DB_PATH
    with _LOCK:
        if _CONN is not None:
            try:
                _CONN.close()
            except sqlite3.Error:
                pass
        _CONN = None
        _DB_PATH = None


def _conn() -> sqlite3.Connection:
    if _CONN is None:
        init_db()
    assert _CONN is not None
    return _CONN


def _row_to_user(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["daily_alert_enabled"] = bool(data.get("daily_alert_enabled"))
    data["change_alerts_enabled"] = bool(data.get("change_alerts_enabled"))
    data["last_raining"] = (
        None if data.get("last_raining") is None else bool(data.get("last_raining"))
    )
    raw_view = data.get("last_view_json")
    if raw_view:
        try:
            data["last_view"] = json.loads(raw_view)
        except json.JSONDecodeError:
            data["last_view"] = None
    else:
        data["last_view"] = None
    return data


def ensure_user(user_id: int, chat_id: int) -> dict[str, Any]:
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            INSERT INTO users (user_id, chat_id)
            VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET chat_id = excluded.chat_id
            """,
            (int(user_id), int(chat_id)),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
    user = _row_to_user(row)
    assert user is not None
    return user


def get_user(user_id: int) -> dict[str, Any] | None:
    with _LOCK:
        row = _conn().execute(
            "SELECT * FROM users WHERE user_id = ?", (int(user_id),)
        ).fetchone()
    return _row_to_user(row)


def save_favorite(
    user_id: int,
    chat_id: int,
    place: dict[str, Any],
    lat: float,
    lon: float,
    timezone_name: str | None,
) -> dict[str, Any]:
    ensure_user(user_id, chat_id)
    tz = (timezone_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            UPDATE users SET
                chat_id = ?,
                city_name = ?,
                admin1 = ?,
                country = ?,
                lat = ?,
                lon = ?,
                timezone = ?
            WHERE user_id = ?
            """,
            (
                int(chat_id),
                place.get("name"),
                place.get("admin1"),
                place.get("country"),
                float(lat),
                float(lon),
                tz,
                int(user_id),
            ),
        )
        conn.commit()
    user = get_user(user_id)
    assert user is not None
    return user


def favorite_place(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user or user.get("lat") is None or user.get("lon") is None:
        return None
    if not user.get("city_name"):
        return None
    return {
        "name": user.get("city_name"),
        "admin1": user.get("admin1"),
        "country": user.get("country"),
        "latitude": float(user["lat"]),
        "longitude": float(user["lon"]),
        "timezone": user.get("timezone") or DEFAULT_TIMEZONE,
    }


def save_last_view(
    user_id: int,
    chat_id: int,
    place: dict[str, Any],
    lat: float,
    lon: float,
    timezone_name: str | None = None,
) -> None:
    ensure_user(user_id, chat_id)
    payload = {
        "name": place.get("name"),
        "admin1": place.get("admin1"),
        "country": place.get("country"),
        "latitude": float(lat),
        "longitude": float(lon),
        "timezone": timezone_name or place.get("timezone") or DEFAULT_TIMEZONE,
    }
    with _LOCK:
        conn = _conn()
        conn.execute(
            "UPDATE users SET last_view_json = ?, chat_id = ? WHERE user_id = ?",
            (json.dumps(payload, ensure_ascii=False), int(chat_id), int(user_id)),
        )
        conn.commit()


def set_daily_alert(
    user_id: int,
    chat_id: int,
    *,
    enabled: bool | None = None,
    time_hhmm: str | None = None,
) -> dict[str, Any]:
    user = ensure_user(user_id, chat_id)
    new_enabled = user["daily_alert_enabled"] if enabled is None else bool(enabled)
    new_time = user.get("daily_alert_time") or DEFAULT_DAILY_TIME
    if time_hhmm is not None:
        new_time = time_hhmm
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            UPDATE users SET
                chat_id = ?,
                daily_alert_enabled = ?,
                daily_alert_time = ?
            WHERE user_id = ?
            """,
            (int(chat_id), 1 if new_enabled else 0, new_time, int(user_id)),
        )
        conn.commit()
    updated = get_user(user_id)
    assert updated is not None
    return updated


def mark_daily_sent(user_id: int, local_date: str) -> None:
    with _LOCK:
        conn = _conn()
        conn.execute(
            "UPDATE users SET last_daily_sent_date = ? WHERE user_id = ?",
            (local_date, int(user_id)),
        )
        conn.commit()


def set_change_alerts(user_id: int, chat_id: int, enabled: bool) -> dict[str, Any]:
    ensure_user(user_id, chat_id)
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            UPDATE users SET chat_id = ?, change_alerts_enabled = ?
            WHERE user_id = ?
            """,
            (int(chat_id), 1 if enabled else 0, int(user_id)),
        )
        conn.commit()
    updated = get_user(user_id)
    assert updated is not None
    return updated


def save_weather_snapshot(user_id: int, snapshot: dict[str, Any]) -> None:
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            UPDATE users SET
                last_temp = ?,
                last_feels = ?,
                last_weather_code = ?,
                last_wind = ?,
                last_precip = ?,
                last_raining = ?,
                last_checked_at = ?
            WHERE user_id = ?
            """,
            (
                snapshot.get("temp"),
                snapshot.get("feels"),
                snapshot.get("weather_code"),
                snapshot.get("wind"),
                snapshot.get("precip"),
                None
                if snapshot.get("raining") is None
                else (1 if snapshot.get("raining") else 0),
                snapshot.get("checked_at")
                or datetime.now(timezone.utc).isoformat(),
                int(user_id),
            ),
        )
        conn.commit()


def snapshot_from_user(user: dict[str, Any] | None) -> dict[str, Any] | None:
    if not user or user.get("last_checked_at") is None:
        return None
    return {
        "temp": user.get("last_temp"),
        "feels": user.get("last_feels"),
        "weather_code": user.get("last_weather_code"),
        "wind": user.get("last_wind"),
        "precip": user.get("last_precip"),
        "raining": user.get("last_raining"),
        "checked_at": user.get("last_checked_at"),
    }


def get_cooldown(user_id: int, alert_type: str) -> datetime | None:
    with _LOCK:
        row = _conn().execute(
            """
            SELECT last_sent_at FROM alert_cooldowns
            WHERE user_id = ? AND alert_type = ?
            """,
            (int(user_id), alert_type),
        ).fetchone()
    if row is None:
        return None
    try:
        return datetime.fromisoformat(row["last_sent_at"])
    except (TypeError, ValueError):
        return None


def set_cooldown(user_id: int, alert_type: str, when: datetime | None = None) -> None:
    stamp = (when or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    with _LOCK:
        conn = _conn()
        conn.execute(
            """
            INSERT INTO alert_cooldowns (user_id, alert_type, last_sent_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, alert_type) DO UPDATE SET last_sent_at = excluded.last_sent_at
            """,
            (int(user_id), alert_type, stamp),
        )
        conn.commit()


def cooldown_active(
    user_id: int,
    alert_type: str,
    *,
    hours: float = 3.0,
    now: datetime | None = None,
) -> bool:
    last = get_cooldown(user_id, alert_type)
    if last is None:
        return False
    current = now or datetime.now(timezone.utc)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return (current - last).total_seconds() < hours * 3600.0


def users_with_daily_alerts() -> list[dict[str, Any]]:
    with _LOCK:
        rows = _conn().execute(
            """
            SELECT * FROM users
            WHERE daily_alert_enabled = 1
              AND lat IS NOT NULL AND lon IS NOT NULL
            """
        ).fetchall()
    return [user for user in (_row_to_user(row) for row in rows) if user]


def users_with_change_alerts() -> list[dict[str, Any]]:
    with _LOCK:
        rows = _conn().execute(
            """
            SELECT * FROM users
            WHERE change_alerts_enabled = 1
              AND lat IS NOT NULL AND lon IS NOT NULL
            """
        ).fetchall()
    return [user for user in (_row_to_user(row) for row in rows) if user]


def is_favorite_coords(user: dict[str, Any] | None, lat: float, lon: float) -> bool:
    if not user or user.get("lat") is None or user.get("lon") is None:
        return False
    return round(float(user["lat"]), 4) == round(float(lat), 4) and round(
        float(user["lon"]), 4
    ) == round(float(lon), 4)
