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
from typing import Any, Dict, List, Optional, Tuple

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
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    alert_id INTEGER REFERENCES alerts(id),
    channel TEXT NOT NULL,              -- who has to deliver it: web...
    kind TEXT NOT NULL,                 -- found, failing, no_such_trains, expired...
    payload TEXT NOT NULL,              -- JSON with what to show
    created_at TEXT NOT NULL,
    sent_at TEXT                        -- NULL until the channel delivers it
);
CREATE INDEX IF NOT EXISTS notifications_pending ON notifications(channel, sent_at);
CREATE INDEX IF NOT EXISTS notifications_by_user ON notifications(user_id, id);
-- Train history, for predictions (when sales open, price trends, how fast trains fill up).
-- Each train the engine sees is stored once; a new state row is only added when its price,
-- seats or on-sale flag change, so a train checked every minute for weeks costs a few rows.
CREATE TABLE IF NOT EXISTS seen_trains (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL,               -- station codes, in the direction of this train
    destination TEXT NOT NULL,
    departure TEXT NOT NULL,            -- YYYY-MM-DDTHH:MM
    operator TEXT NOT NULL,
    train_type TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,            -- updated at most once an hour if nothing changes
    UNIQUE (origin, destination, departure, operator, train_type)
);
CREATE TABLE IF NOT EXISTS train_states (
    train_id INTEGER NOT NULL REFERENCES seen_trains(id),
    seen_at TEXT NOT NULL,              -- when this state was first seen
    price REAL,                         -- euros, NULL if unknown
    available INTEGER NOT NULL,         -- 1 if there were seats
    on_sale INTEGER NOT NULL,           -- 0 if the company hadn't opened sales yet
    PRIMARY KEY (train_id, seen_at)
) WITHOUT ROWID;
"""

# A train seen in a check: (origin code, destination code, departure, operator, train type,
# price or None, available, on sale)
TrainObservation = Tuple[str, str, datetime, str, str, Optional[float], bool, bool]
LAST_SEEN_EVERY_S = 3600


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
    updated_at: Optional[datetime] = None


@dataclass
class Notification:
    id: int
    user_id: int
    alert_id: Optional[int]
    channel: str
    kind: str
    payload: Dict[str, Any]
    created_at: datetime
    sent_at: Optional[datetime]


class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        # The bot and the web API use the same file from two processes: WAL lets one write while
        # the other reads, and busy_timeout waits instead of failing if both write at once
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA busy_timeout = 10000")
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._lock = threading.Lock()
        # Last state stored per train id: (price, available, on_sale, last_seen written)
        self._train_states: Dict[int, Tuple[Optional[float], bool, bool, datetime]] = {}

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

    def google_user(self, google_sub: str, email: Optional[str] = None) -> int:
        """Id of the user behind a Google account (its stable 'sub' id), creating it the first
        time. The email is only kept to show it back to the user."""
        with self._lock, self._conn:
            row = self._conn.execute("SELECT id, email FROM users WHERE google_sub = ?",
                                     (google_sub,)).fetchone()
            if row:
                if email and email != row["email"]:
                    self._conn.execute("UPDATE users SET email = ? WHERE id = ?",
                                       (email, row["id"]))
                return row["id"]
            return self._conn.execute(
                "INSERT INTO users (google_sub, email, created_at) VALUES (?, ?, ?)",
                (google_sub, email, self._now())).lastrowid

    def user_email(self, user_id: int) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT email FROM users WHERE id = ?",
                                     (user_id,)).fetchone()
        return row["email"] if row else None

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
                      telegram_chat_id=r["telegram_chat_id"],
                      updated_at=datetime.fromisoformat(r["updated_at"])) for r in rows]

    def get_alert(self, alert_id: int) -> Optional[Alert]:
        found = self._alerts("alerts.id = ?", (alert_id,))
        return found[0] if found else None

    def active_alerts(self) -> List[Alert]:
        return self._alerts("alerts.status = ? ORDER BY alerts.id", (ACTIVE,))

    def active_alerts_of(self, user_id: int) -> List[Alert]:
        return self._alerts("alerts.status = ? AND alerts.user_id = ? ORDER BY alerts.id",
                            (ACTIVE, user_id))

    def alerts_of(self, user_id: int, limit: int = 50) -> List[Alert]:
        """A user's alerts, newest first (any status)."""
        return self._alerts("alerts.user_id = ? ORDER BY alerts.id DESC LIMIT ?",
                            (user_id, limit))

    def last_alert_of(self, user_id: int) -> Optional[Alert]:
        found = self._alerts("alerts.user_id = ? ORDER BY alerts.id DESC LIMIT 1", (user_id,))
        return found[0] if found else None

    # ---------- Notifications for channels that run in another process (web) ----------

    def add_notification(self, user_id: int, alert_id: Optional[int], channel: str, kind: str,
                         payload: Dict[str, Any]) -> int:
        with self._lock, self._conn:
            return self._conn.execute(
                "INSERT INTO notifications (user_id, alert_id, channel, kind, payload, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, alert_id, channel, kind, json.dumps(payload, ensure_ascii=False),
                 self._now())).lastrowid

    def _notifications(self, where: str, params: tuple = ()) -> List[Notification]:
        with self._lock:
            rows = self._conn.execute(f"SELECT * FROM notifications WHERE {where}",
                                      params).fetchall()
        return [Notification(id=r["id"], user_id=r["user_id"], alert_id=r["alert_id"],
                             channel=r["channel"], kind=r["kind"],
                             payload=json.loads(r["payload"]),
                             created_at=datetime.fromisoformat(r["created_at"]),
                             sent_at=(datetime.fromisoformat(r["sent_at"])
                                      if r["sent_at"] else None)) for r in rows]

    def pending_notifications(self, channel: str, limit: int = 100) -> List[Notification]:
        return self._notifications("channel = ? AND sent_at IS NULL ORDER BY id LIMIT ?",
                                   (channel, limit))

    def mark_notification_sent(self, notification_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE notifications SET sent_at = ? WHERE id = ?",
                               (self._now(), notification_id))

    def notifications_of(self, user_id: int, after_id: int = 0, limit: int = 50
                         ) -> List[Notification]:
        """A user's notifications newer than `after_id`, oldest first."""
        return self._notifications("user_id = ? AND id > ? ORDER BY id LIMIT ?",
                                   (user_id, after_id, limit))

    # ---------- Train history ----------

    def record_trains(self, observations: List[TrainObservation],
                      now: Optional[datetime] = None) -> int:
        """Store what a check saw. Only changes are written. Returns how many state rows were
        added."""
        now = now or datetime.now()
        stamp = now.isoformat(timespec="seconds")
        added = 0
        with self._lock, self._conn:
            for origin, destination, departure, operator, train_type, price, available, \
                    on_sale in observations:
                price = None if price is None or price != price else round(price, 2)
                departure_text = departure.isoformat(timespec="minutes")
                self._conn.execute(
                    "INSERT OR IGNORE INTO seen_trains (origin, destination, departure, operator,"
                    " train_type, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (origin, destination, departure_text, operator, train_type, stamp, stamp))
                train_id = self._conn.execute(
                    "SELECT id FROM seen_trains WHERE origin = ? AND destination = ? AND "
                    "departure = ? AND operator = ? AND train_type = ?",
                    (origin, destination, departure_text, operator, train_type)).fetchone()["id"]

                last = self._train_states.get(train_id)
                if last is None:
                    row = self._conn.execute(
                        "SELECT price, available, on_sale FROM train_states WHERE train_id = ? "
                        "ORDER BY seen_at DESC LIMIT 1", (train_id,)).fetchone()
                    if row is not None:
                        last = (row["price"], bool(row["available"]), bool(row["on_sale"]), now)

                state = (price, bool(available), bool(on_sale))
                if last is None or last[:3] != state:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO train_states (train_id, seen_at, price, available,"
                        " on_sale) VALUES (?, ?, ?, ?, ?)",
                        (train_id, stamp, price, int(available), int(on_sale)))
                    self._conn.execute("UPDATE seen_trains SET last_seen = ? WHERE id = ?",
                                       (stamp, train_id))
                    self._train_states[train_id] = (*state, now)
                    added += 1
                elif (now - last[3]).total_seconds() >= LAST_SEEN_EVERY_S:
                    self._conn.execute("UPDATE seen_trains SET last_seen = ? WHERE id = ?",
                                       (stamp, train_id))
                    self._train_states[train_id] = (*state, now)
        return added

    def train_history(self, origin: str, destination: str, day: datetime
                      ) -> List[Dict[str, Any]]:
        """Every train of a route on a day, with its states in order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.departure, t.operator, t.train_type, s.seen_at, s.price, "
                "s.available, s.on_sale FROM seen_trains t JOIN train_states s "
                "ON s.train_id = t.id WHERE t.origin = ? AND t.destination = ? AND "
                "t.departure LIKE ? ORDER BY t.departure, t.id, s.seen_at",
                (origin, destination, f"{day:%Y-%m-%d}T%")).fetchall()
        trains: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            train = trains.setdefault(r["id"], {
                "departure": r["departure"], "operator": r["operator"],
                "train_type": r["train_type"], "states": []})
            train["states"].append({"seen_at": r["seen_at"], "price": r["price"],
                                    "available": bool(r["available"]),
                                    "on_sale": bool(r["on_sale"])})
        return list(trains.values())

    def history_size(self) -> Dict[str, int]:
        """How big the train history is: trains, state rows and bytes on disk (approx.)."""
        with self._lock:
            trains = self._conn.execute("SELECT COUNT(*) FROM seen_trains").fetchone()[0]
            states = self._conn.execute("SELECT COUNT(*) FROM train_states").fetchone()[0]
            try:
                size = self._conn.execute(
                    "SELECT SUM(pgsize) FROM dbstat WHERE name IN ('seen_trains', 'train_states',"
                    " 'sqlite_autoindex_seen_trains_1')").fetchone()[0] or 0
            except sqlite3.OperationalError:  # SQLite built without the dbstat table
                size = -1
        return {"trains": trains, "states": states, "bytes": size}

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
