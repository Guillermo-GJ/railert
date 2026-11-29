"""Users and alerts, stored in SQLite so the Telegram bot and the web app share them.

An alert is one search a user asked for (route, day, filters, companies). Its details are kept as
a JSON "context" (the same dict the Telegram bot builds while asking), plus a few columns to find
alerts quickly. Everything runs in the bot's process, so a single connection is enough.
"""

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel

from models import StationRecord

DB_PATH = "renfe-bot.sqlite3"

ACTIVE, FOUND, CANCELLED, FAILED, EXPIRED = "active", "found", "cancelled", "failed", "expired"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    telegram_chat_id INTEGER UNIQUE,
    google_sub TEXT UNIQUE,
    email TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    channel TEXT NOT NULL,              -- where to send the alert: telegram, web
    status TEXT NOT NULL,               -- active, found, cancelled, failed, expired
    ctx TEXT NOT NULL,                  -- JSON with route, dates, filters, companies...
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT                     -- free web alerts last 24 h; NULL = until found
);
CREATE INDEX IF NOT EXISTS alerts_by_status ON alerts(status);
CREATE INDEX IF NOT EXISTS alerts_by_user ON alerts(user_id, created_at);
"""


def serialize(ctx: Dict[str, Any]) -> str:
    out = {}
    for key, value in ctx.items():
        if isinstance(value, BaseModel):
            out[key] = {"__station__": value.model_dump()}
        elif isinstance(value, datetime):
            out[key] = {"__datetime__": value.isoformat()}
        else:
            out[key] = value
    return json.dumps(out, ensure_ascii=False)


def deserialize_dict(data: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for key, value in data.items():
        if isinstance(value, dict) and "__station__" in value:
            out[key] = StationRecord(**value["__station__"])
        elif isinstance(value, dict) and "__datetime__" in value:
            out[key] = datetime.fromisoformat(value["__datetime__"])
        else:
            out[key] = value
    return out


def deserialize(text: str) -> Dict[str, Any]:
    return deserialize_dict(json.loads(text))


@dataclass
class Alert:
    id: int
    user_id: int
    channel: str
    status: str
    ctx: Dict[str, Any]
    created_at: datetime
    expires_at: Optional[datetime]
    telegram_chat_id: Optional[int] = None


class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()

    def close(self) -> None:
        self._conn.close()

    def _now(self) -> str:
        return datetime.now().isoformat(timespec="seconds")

    # ---------- Users ----------

    def telegram_user(self, chat_id: int) -> int:
        """Id of the user behind a Telegram chat, creating it the first time."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT id FROM users WHERE telegram_chat_id = ?",
                                     (chat_id,)).fetchone()
            if row:
                return row["id"]
            return self._conn.execute(
                "INSERT INTO users (telegram_chat_id, created_at) VALUES (?, ?)",
                (chat_id, self._now())).lastrowid

    # ---------- Alerts ----------

    def create_alert(self, user_id: int, ctx: Dict[str, Any], channel: str = "telegram",
                     expires_at: Optional[datetime] = None) -> int:
        with self._lock, self._conn:
            now = self._now()
            return self._conn.execute(
                "INSERT INTO alerts (user_id, channel, status, ctx, created_at, updated_at, "
                "expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, channel, ACTIVE, serialize(ctx), now, now,
                 expires_at.isoformat(timespec="seconds") if expires_at else None)).lastrowid

    def update_ctx(self, alert_id: int, ctx: Dict[str, Any]) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE alerts SET ctx = ?, updated_at = ? WHERE id = ?",
                               (serialize(ctx), self._now(), alert_id))

    def set_status(self, alert_id: int, status: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE alerts SET status = ?, updated_at = ? WHERE id = ?",
                               (status, self._now(), alert_id))

    def _alerts(self, where: str, params: tuple = ()) -> List[Alert]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT alerts.*, users.telegram_chat_id FROM alerts "
                f"JOIN users ON users.id = alerts.user_id WHERE {where}", params).fetchall()
        return [Alert(id=r["id"], user_id=r["user_id"], channel=r["channel"], status=r["status"],
                      ctx=deserialize(r["ctx"]),
                      created_at=datetime.fromisoformat(r["created_at"]),
                      expires_at=(datetime.fromisoformat(r["expires_at"])
                                  if r["expires_at"] else None),
                      telegram_chat_id=r["telegram_chat_id"]) for r in rows]

    def get_alert(self, alert_id: int) -> Optional[Alert]:
        found = self._alerts("alerts.id = ?", (alert_id,))
        return found[0] if found else None

    def active_alerts(self) -> List[Alert]:
        return self._alerts("alerts.status = ? ORDER BY alerts.id", (ACTIVE,))

    def active_alerts_of(self, user_id: int) -> List[Alert]:
        return self._alerts("alerts.status = ? AND alerts.user_id = ? ORDER BY alerts.id",
                            (ACTIVE, user_id))

    def last_alert_of(self, user_id: int) -> Optional[Alert]:
        found = self._alerts("alerts.user_id = ? ORDER BY alerts.id DESC LIMIT 1", (user_id,))
        return found[0] if found else None

    # ---------- Moving from the old JSON files ----------

    def import_json_files(self, searches_path: str, last_searches_path: str) -> int:
        """Bring the searches saved by older versions of the bot (one JSON file with the running
        searches, another with each chat's last search). The files are renamed to *.migrated so
        it only happens once. Returns how many running searches were imported."""
        imported = 0

        def read(path: str) -> Dict[str, Any]:
            if not os.path.exists(path):
                return {}
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                return {}

        running, last = read(searches_path), read(last_searches_path)
        # Last searches first (as finished alerts), so /repetir keeps working
        for chat_id, raw in last.items():
            if chat_id in running:
                continue
            alert_id = self.create_alert(self.telegram_user(int(chat_id)), deserialize_dict(raw))
            self.set_status(alert_id, FOUND)
        for chat_id, raw in running.items():
            self.create_alert(self.telegram_user(int(chat_id)), deserialize_dict(raw))
            imported += 1
        for path in (searches_path, last_searches_path):
            if os.path.exists(path):
                os.replace(path, path + ".migrated")
        return imported
