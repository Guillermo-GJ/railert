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
from datetime import date, datetime
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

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
-- Delays of Renfe's long-distance trains, for delay predictions. One row per train and day
-- (a train running past midnight keeps its day), plus a row each time its delay changes.
CREATE TABLE IF NOT EXISTS delay_trains (
    id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,                  -- YYYY-MM-DD, when it was first seen running
    train TEXT NOT NULL,                -- commercial number, five digits (Cercanías: trip id)
    product INTEGER,                    -- Renfe's train type code (AVE, Alvia...), if known
    origin TEXT,                        -- station codes, if known
    destination TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,            -- updated at most every 10 minutes if nothing changes
    last_delay_s INTEGER,
    max_delay_s INTEGER,
    cancelled INTEGER NOT NULL DEFAULT 0,
    UNIQUE (day, train)
);
CREATE INDEX IF NOT EXISTS delay_trains_by_train ON delay_trains(train, last_seen);
CREATE TABLE IF NOT EXISTS delay_changes (
    train_id INTEGER NOT NULL REFERENCES delay_trains(id),
    seen_at TEXT NOT NULL,
    source TEXT NOT NULL,               -- gtfs (Renfe open data) or mapa (Renfe's live map)
    delay_s INTEGER,                    -- seconds, negative = early, NULL = unknown
    stop TEXT,                          -- station it refers to (gtfs) or next station (mapa)
    PRIMARY KEY (train_id, source, seen_at)
) WITHOUT ROWID;
-- Renfe's official long-distance timetable: each trip's stops once, and which day it runs
CREATE TABLE IF NOT EXISTS timetable_trips (
    trip_id TEXT PRIMARY KEY,           -- Renfe's id: train number, a digit and a date
    train TEXT NOT NULL,                -- commercial number, five digits
    product TEXT,                       -- AVE, AVLO, ALVIA, Intercity, MD...
    origin TEXT,                        -- first and last station codes
    destination TEXT,
    departure TEXT,                     -- HH:MM:SS, may go past 24:00
    arrival TEXT
);
CREATE TABLE IF NOT EXISTS timetable_stops (
    trip_id TEXT NOT NULL REFERENCES timetable_trips(trip_id),
    seq INTEGER NOT NULL,
    stop TEXT NOT NULL,
    arrival TEXT,
    departure TEXT,
    PRIMARY KEY (trip_id, seq)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS timetable_runs (
    day TEXT NOT NULL,                  -- YYYY-MM-DD
    trip_id TEXT NOT NULL REFERENCES timetable_trips(trip_id),
    train TEXT NOT NULL,
    first_seen TEXT NOT NULL,           -- in which download it first appeared
    PRIMARY KEY (day, trip_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS timetable_runs_by_train ON timetable_runs(train, day);
-- Renfe's service alerts (works, incidents, changes), as they were published
CREATE TABLE IF NOT EXISTS renfe_alerts (
    id TEXT PRIMARY KEY,
    text TEXT,
    active_start TEXT,                  -- unix seconds, as Renfe gives them
    active_end TEXT,
    entities TEXT,                      -- JSON: routes, stops or trips it affects
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL             -- updated at most every 10 minutes
);
-- The route watcher's memory, so a restart goes on where it was instead of asking everything again
CREATE TABLE IF NOT EXISTS watch_asked (
    origin TEXT NOT NULL,               -- station codes, as the route is configured
    destination TEXT NOT NULL,
    operator TEXT NOT NULL,
    day TEXT NOT NULL,                  -- YYYY-MM-DD asked for
    asked_at TEXT NOT NULL,             -- when (a failed day gets an earlier time: asked again soon)
    PRIMARY KEY (origin, destination, operator, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS watch_reach (
    origin TEXT NOT NULL,
    destination TEXT NOT NULL,
    operator TEXT NOT NULL,
    last_day TEXT NOT NULL,             -- furthest day this company was seen selling on this route
    PRIMARY KEY (origin, destination, operator)
) WITHOUT ROWID;
"""

# A train seen in a check: (origin code, destination code, departure, operator, train type,
# price or None, available, on sale)
@dataclass
class DelayObservation:
    """A train's delay as one source reported it. For Cercanías, `train` is the trip id."""
    train: str
    source: str
    delay_s: Optional[int]
    stop: Optional[str] = None
    cancelled: bool = False
    product: Optional[int] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    line: Optional[str] = None  # Cercanías line ("C1", "T1"); None for long distance
    # Only from Renfe's live map, kept in memory (not stored): where the train is now
    lat: Optional[float] = None
    lon: Optional[float] = None
    previous_stop: Optional[str] = None


# A train seen again within this time is the same run (it may have crossed midnight)
SAME_RUN_S = 6 * 3600
DELAY_LAST_SEEN_EVERY_S = 600

class TrainObservation(NamedTuple):
    """A train seen in a check, for the train history."""
    origin: str                         # station codes of the query, in this train's direction
    destination: str
    departure: datetime
    operator: str
    train_type: str
    price: Optional[float]
    available: bool
    on_sale: bool
    train_numbers: Tuple[str, ...] = ()
    from_station: Optional[str] = None  # the real stations (a query can be a whole city)
    to_station: Optional[str] = None
    fares: Optional[Dict[str, float]] = None
    seats_left: Optional[int] = None
    reason: Optional[str] = None        # Renfe's raw code for why it can't be bought


# Columns added after the first version of these tables: (table, column, type)
MIGRATIONS = (
    ("seen_trains", "train_number", "TEXT"),     # numbers of every leg, joined with "+"
    ("seen_trains", "from_station", "TEXT"),
    ("seen_trains", "to_station", "TEXT"),
    ("train_states", "fares", "TEXT"),           # JSON {fare name: price}
    ("train_states", "seats_left", "INTEGER"),
    ("train_states", "reason", "TEXT"),
    ("delay_trains", "line", "TEXT"),            # Cercanías line, NULL for long distance
)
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
        for table, column, kind in MIGRATIONS:
            columns = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        self._conn.execute("CREATE INDEX IF NOT EXISTS seen_trains_by_number "
                           "ON seen_trains(train_number, departure)")
        self._lock = threading.Lock()
        # Last state stored per train id: (price, available, on_sale, last_seen written)
        self._train_states: Dict[int, Tuple[Optional[float], bool, bool, datetime]] = {}
        # Last delay stored per (run id, source): (delay, stop, cancelled, last_seen written)
        self._delays: Dict[Tuple[int, str], Tuple[Optional[int], Optional[str], bool, datetime]] = {}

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
            for o in observations:
                o = o if isinstance(o, TrainObservation) else TrainObservation(*o)
                price = None if o.price is None or o.price != o.price else round(o.price, 2)
                departure_text = o.departure.isoformat(timespec="minutes")
                number = "+".join(o.train_numbers) or None
                self._conn.execute(
                    "INSERT OR IGNORE INTO seen_trains (origin, destination, departure, operator,"
                    " train_type, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (o.origin, o.destination, departure_text, o.operator, o.train_type, stamp,
                     stamp))
                row = self._conn.execute(
                    "SELECT id, train_number, from_station, to_station, last_seen FROM seen_trains WHERE "
                    "origin = ? AND destination = ? AND departure = ? AND operator = ? AND "
                    "train_type = ?",
                    (o.origin, o.destination, departure_text, o.operator, o.train_type)
                ).fetchone()
                train_id = row["id"]
                if (number, o.from_station, o.to_station) != (
                        row["train_number"], row["from_station"], row["to_station"]) and number:
                    self._conn.execute(
                        "UPDATE seen_trains SET train_number = ?, from_station = ?, to_station = ?"
                        " WHERE id = ?", (number, o.from_station, o.to_station, train_id))

                fares = (json.dumps({k: round(v, 2) for k, v in sorted(o.fares.items())},
                                    ensure_ascii=False) if o.fares else None)
                state = (price, bool(o.available), bool(o.on_sale), fares, o.seats_left, o.reason)
                last = self._train_states.get(train_id)
                if last is None:
                    prev = self._conn.execute(
                        "SELECT price, available, on_sale, fares, seats_left, reason FROM "
                        "train_states WHERE train_id = ? ORDER BY seen_at DESC LIMIT 1",
                        (train_id,)).fetchone()
                    if prev is not None:
                        last = (prev["price"], bool(prev["available"]), bool(prev["on_sale"]),
                                prev["fares"], prev["seats_left"], prev["reason"],
                                # when last_seen was written, not now: otherwise after a restart an
                                # unchanged train never gets its last_seen moved forward again
                                datetime.fromisoformat(row["last_seen"]))

                if last is None or last[:6] != state:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO train_states (train_id, seen_at, price, available,"
                        " on_sale, fares, seats_left, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (train_id, stamp, price, int(o.available), int(o.on_sale), fares,
                         o.seats_left, o.reason))
                    self._conn.execute("UPDATE seen_trains SET last_seen = ? WHERE id = ?",
                                       (stamp, train_id))
                    self._train_states[train_id] = (*state, now)
                    added += 1
                elif (now - last[6]).total_seconds() >= LAST_SEEN_EVERY_S:
                    self._conn.execute("UPDATE seen_trains SET last_seen = ? WHERE id = ?",
                                       (stamp, train_id))
                    self._train_states[train_id] = (*state, now)
        return added

    def record_delays(self, observations: List[DelayObservation],
                      now: Optional[datetime] = None) -> int:
        """Store the delays a source reported. Only changes are written; returns how many."""
        now = now or datetime.now()
        stamp = now.isoformat(timespec="seconds")
        recent = datetime.fromtimestamp(now.timestamp() - SAME_RUN_S).isoformat(timespec="seconds")
        added = 0
        # A source may list a train twice (two trip ids for the same number): keep the biggest delay,
        # otherwise it would look like a change on every check
        unique: Dict[Tuple[str, str], DelayObservation] = {}
        for o in observations:
            current = unique.get((o.train, o.source))
            if current is None or (o.delay_s or 0) >= (current.delay_s or 0) or current.cancelled:
                unique[(o.train, o.source)] = o
        with self._lock, self._conn:
            for o in unique.values():
                row = self._conn.execute(
                    "SELECT id, max_delay_s FROM delay_trains WHERE train = ? AND last_seen >= ? "
                    "ORDER BY last_seen DESC LIMIT 1", (o.train, recent)).fetchone()
                if row is None:
                    run_id = self._conn.execute(
                        "INSERT INTO delay_trains (day, train, product, origin, destination, "
                        "first_seen, last_seen, line) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (day, train) DO UPDATE SET last_seen = excluded.last_seen "
                        "RETURNING id",
                        (f"{now:%Y-%m-%d}", o.train, o.product, o.origin, o.destination,
                         stamp, stamp, o.line)).fetchone()[0]
                    max_delay = None
                else:
                    run_id, max_delay = row["id"], row["max_delay_s"]

                key = (run_id, o.source)
                state = (o.delay_s, o.stop, o.cancelled)
                last = self._delays.get(key)
                if last is None:
                    prev = self._conn.execute(
                        "SELECT delay_s, stop FROM delay_changes WHERE train_id = ? AND source = ?"
                        " ORDER BY seen_at DESC LIMIT 1", (run_id, o.source)).fetchone()
                    if prev is not None:
                        last = (prev["delay_s"], prev["stop"], o.cancelled, now)

                if last is None or last[:3] != state:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO delay_changes (train_id, seen_at, source, delay_s,"
                        " stop) VALUES (?, ?, ?, ?, ?)",
                        (run_id, stamp, o.source, o.delay_s, o.stop))
                    if o.delay_s is not None:
                        max_delay = o.delay_s if max_delay is None else max(max_delay, o.delay_s)
                    self._conn.execute(
                        "UPDATE delay_trains SET last_seen = ?, last_delay_s = COALESCE(?, "
                        "last_delay_s), max_delay_s = ?, cancelled = MAX(cancelled, ?), "
                        "product = COALESCE(product, ?), origin = COALESCE(origin, ?), "
                        "destination = COALESCE(destination, ?) WHERE id = ?",
                        (stamp, o.delay_s, max_delay, int(o.cancelled), o.product, o.origin,
                         o.destination, run_id))
                    self._delays[key] = (*state, now)
                    added += 1
                elif (now - last[3]).total_seconds() >= DELAY_LAST_SEEN_EVERY_S:
                    self._conn.execute("UPDATE delay_trains SET last_seen = ? WHERE id = ?",
                                       (stamp, run_id))
                    self._delays[key] = (*state, now)
            # Forget runs nobody reports any more
            for key in [k for k, v in self._delays.items()
                        if (now - v[3]).total_seconds() > SAME_RUN_S]:
                del self._delays[key]
        return added

    def record_timetable(self, trips: Dict[str, Dict[str, Any]], runs: List[Tuple[str, str]],
                         now: Optional[datetime] = None) -> int:
        """Store a timetable download. Trips already stored are kept as they were; a planned run
        that disappears from a later download stays (it may have been cancelled: the realtime
        feeds say so). Returns how many runs are new."""
        stamp = (now or datetime.now()).isoformat(timespec="seconds")
        with self._lock, self._conn:
            known = {r[0] for r in self._conn.execute("SELECT trip_id FROM timetable_trips")}
            for trip_id, trip in trips.items():
                if trip_id in known:
                    continue
                stops = trip["stops"]
                self._conn.execute(
                    "INSERT INTO timetable_trips (trip_id, train, product, origin, destination, "
                    "departure, arrival) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (trip_id, trip["train"], trip.get("product"),
                     stops[0][1] if stops else None, stops[-1][1] if stops else None,
                     stops[0][3] if stops else None, stops[-1][2] if stops else None))
                self._conn.executemany(
                    "INSERT OR IGNORE INTO timetable_stops (trip_id, seq, stop, arrival, departure)"
                    " VALUES (?, ?, ?, ?, ?)", [(trip_id, *stop) for stop in stops])
            before = self._conn.total_changes
            self._conn.executemany(
                "INSERT OR IGNORE INTO timetable_runs (day, trip_id, train, first_seen) "
                "VALUES (?, ?, ?, ?)",
                [(day, trip_id, trips[trip_id]["train"], stamp) for day, trip_id in runs])
            return self._conn.total_changes - before

    def train_number_at(self, origin: str, destination: str, departure: datetime) -> Optional[str]:
        """The commercial number of the train leaving at that time on that route, as the train
        history saw it (first leg if it has several). None if it hasn't been seen."""
        with self._lock:
            row = self._conn.execute(
                "SELECT train_number FROM seen_trains WHERE origin = ? AND destination = ? AND "
                "departure = ? AND train_number IS NOT NULL ORDER BY last_seen DESC LIMIT 1",
                (origin, destination, departure.isoformat(timespec="minutes"))).fetchone()
        return row["train_number"].split("+")[0] if row else None

    def train_on(self, train: str, day: str) -> Optional[Dict[str, Any]]:
        """Everything known about a train on a day: its planned stops (timetable), its delay
        and cancellation (realtime feeds) and its latest prices and seats (searches).
        None if the timetable doesn't have it that day."""
        with self._lock:
            trip = self._conn.execute(
                "SELECT t.* FROM timetable_runs r JOIN timetable_trips t USING (trip_id) "
                "WHERE r.train = ? AND r.day = ? LIMIT 1", (train, day)).fetchone()
            if trip is None:
                return None
            stops = self._conn.execute(
                "SELECT seq, stop, arrival, departure FROM timetable_stops WHERE trip_id = ? "
                "ORDER BY seq", (trip["trip_id"],)).fetchall()
            run = self._conn.execute(
                "SELECT last_delay_s, max_delay_s, cancelled, last_seen FROM delay_trains "
                "WHERE train = ? AND day = ?", (train, day)).fetchone()
            seen = self._conn.execute(
                "SELECT s.price, s.available, s.fares, s.seats_left, s.seen_at FROM seen_trains t "
                "JOIN train_states s ON s.train_id = t.id WHERE (t.train_number = ? OR "
                "t.train_number LIKE ? OR t.train_number LIKE ?) AND t.departure LIKE ? "
                "ORDER BY s.seen_at DESC LIMIT 1",
                (train, f"{train}+%", f"%+{train}", f"{day}T%")).fetchone()
        return {
            "train": train, "day": day, "product": trip["product"],
            "stops": [{"stop": r["stop"], "arrival": r["arrival"], "departure": r["departure"]}
                      for r in stops],
            "delay_s": run["last_delay_s"] if run else None,
            "max_delay_s": run["max_delay_s"] if run else None,
            "cancelled": bool(run["cancelled"]) if run else False,
            "delay_seen": run["last_seen"] if run else None,
            "price": seen["price"] if seen else None,
            "available": bool(seen["available"]) if seen else None,
            "fares": json.loads(seen["fares"]) if seen and seen["fares"] else {},
            "seats_left": seen["seats_left"] if seen else None,
            "prices_seen": seen["seen_at"] if seen else None,
            "price_history": self.price_history(train, day),
        }

    def price_history(self, train: str, day: str) -> List[Dict[str, Any]]:
        """How a train's price changed, per stretch it was searched for (from, to), the stretch
        with most changes first. Only changes are stored, so each point lasts until the next one;
        `until` is the last time the price was seen unchanged."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.from_station, t.to_station, t.last_seen, s.seen_at, s.price, "
                "s.available FROM seen_trains t JOIN train_states s ON s.train_id = t.id "
                "WHERE (t.train_number = ? OR t.train_number LIKE ? OR t.train_number LIKE ?) "
                "AND t.departure LIKE ? ORDER BY s.seen_at",
                (train, f"{train}+%", f"%+{train}", f"{day}T%")).fetchall()
        stretches: Dict[Tuple[Any, Any], Dict[str, Any]] = {}
        for r in rows:
            stretch = stretches.setdefault((r["from_station"], r["to_station"]), {
                "from": r["from_station"], "to": r["to_station"], "until": r["last_seen"],
                "points": []})
            stretch["until"] = max(stretch["until"], r["last_seen"], r["seen_at"])
            points = stretch["points"]
            point = {"at": r["seen_at"], "price": r["price"], "available": bool(r["available"])}
            # Two searches (e.g. "Madrid (todas)" and Atocha) may see the same stretch: keep
            # only real changes
            if points and (points[-1]["price"], points[-1]["available"]) == (
                    point["price"], point["available"]):
                continue
            points.append(point)
        return sorted(stretches.values(), key=lambda s: -len(s["points"]))

    def planned_runs(self, day: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT r.day, t.* FROM timetable_runs r JOIN timetable_trips t USING (trip_id) "
                "WHERE r.day = ? ORDER BY t.departure", (day,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- The route watcher's memory ----------

    def save_watch_asked(self, rows: List[Tuple[str, str, str, date, datetime]]) -> None:
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO watch_asked (origin, destination, operator, day, asked_at)"
                " VALUES (?, ?, ?, ?, ?)",
                [(o, d, op, day.isoformat(), at.isoformat(timespec="seconds"))
                 for o, d, op, day, at in rows])

    def save_watch_reach(self, origin: str, destination: str, operator: str, last_day: date) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO watch_reach (origin, destination, operator, last_day) "
                "VALUES (?, ?, ?, ?)", (origin, destination, operator, last_day.isoformat()))

    def load_watch_state(self, today: date) -> Tuple[Dict[Tuple[str, str, str, date], datetime],
                                                     Dict[Tuple[str, str, str], date]]:
        """What the watcher asked (from today on) and how far each company sells. Days already
        gone are deleted."""
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM watch_asked WHERE day < ?", (today.isoformat(),))
            asked = self._conn.execute(
                "SELECT origin, destination, operator, day, asked_at FROM watch_asked").fetchall()
            reach = self._conn.execute(
                "SELECT origin, destination, operator, last_day FROM watch_reach").fetchall()
        return ({(r[0], r[1], r[2], date.fromisoformat(r[3])): datetime.fromisoformat(r[4])
                 for r in asked},
                {(r[0], r[1], r[2]): date.fromisoformat(r[3]) for r in reach})

    def record_renfe_alerts(self, alerts: List[Dict[str, Any]],
                            now: Optional[datetime] = None) -> int:
        """Store Renfe's alerts: new ones are added, the rest only get their last_seen moved
        (at most every 10 minutes). Returns how many are new."""
        now = now or datetime.now()
        stamp = now.isoformat(timespec="seconds")
        stale = datetime.fromtimestamp(now.timestamp() - DELAY_LAST_SEEN_EVERY_S
                                       ).isoformat(timespec="seconds")
        added = 0
        with self._lock, self._conn:
            for a in alerts:
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO renfe_alerts (id, text, active_start, active_end, "
                    "entities, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (a["id"], a.get("text"), a.get("start"), a.get("end"),
                     json.dumps(a.get("entities") or [], ensure_ascii=False), stamp, stamp))
                if cursor.rowcount:
                    added += 1
                else:
                    self._conn.execute("UPDATE renfe_alerts SET last_seen = ?, text = ?, "
                                       "active_end = ? WHERE id = ? AND last_seen < ?",
                                       (stamp, a.get("text"), a.get("end"), a["id"], stale))
        return added

    def delays_of(self, train: str) -> List[Dict[str, Any]]:
        """Every run of a train, newest first, with its delay changes in order."""
        with self._lock:
            runs = self._conn.execute(
                "SELECT * FROM delay_trains WHERE train = ? ORDER BY first_seen DESC",
                (train,)).fetchall()
            out = []
            for r in runs:
                changes = self._conn.execute(
                    "SELECT seen_at, source, delay_s, stop FROM delay_changes WHERE train_id = ? "
                    "ORDER BY seen_at, source", (r["id"],)).fetchall()
                out.append({**dict(r), "cancelled": bool(r["cancelled"]),
                            "changes": [dict(c) for c in changes]})
        return out

    def delay_size(self) -> Dict[str, int]:
        with self._lock:
            runs = self._conn.execute("SELECT COUNT(*) FROM delay_trains").fetchone()[0]
            changes = self._conn.execute("SELECT COUNT(*) FROM delay_changes").fetchone()[0]
            planned = self._conn.execute("SELECT COUNT(*) FROM timetable_runs").fetchone()[0]
            alerts = self._conn.execute("SELECT COUNT(*) FROM renfe_alerts").fetchone()[0]
        return {"runs": runs, "changes": changes, "planned": planned, "alerts": alerts}

    def train_history(self, origin: str, destination: str, day: datetime
                      ) -> List[Dict[str, Any]]:
        """Every train of a route on a day, with its states in order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.id, t.departure, t.operator, t.train_type, t.train_number, "
                "t.from_station, t.to_station, s.seen_at, s.price, s.available, s.on_sale, "
                "s.fares, s.seats_left, s.reason FROM seen_trains t JOIN train_states s "
                "ON s.train_id = t.id WHERE t.origin = ? AND t.destination = ? AND "
                "t.departure LIKE ? ORDER BY t.departure, t.id, s.seen_at",
                (origin, destination, f"{day:%Y-%m-%d}T%")).fetchall()
        trains: Dict[int, Dict[str, Any]] = {}
        for r in rows:
            train = trains.setdefault(r["id"], {
                "departure": r["departure"], "operator": r["operator"],
                "train_type": r["train_type"], "train_number": r["train_number"],
                "from_station": r["from_station"], "to_station": r["to_station"], "states": []})
            train["states"].append({"seen_at": r["seen_at"], "price": r["price"],
                                    "available": bool(r["available"]),
                                    "on_sale": bool(r["on_sale"]),
                                    "fares": json.loads(r["fares"]) if r["fares"] else {},
                                    "seats_left": r["seats_left"], "reason": r["reason"]})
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
