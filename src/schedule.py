"""Renfe's official long-distance timetable (AVE, Avlo, Alvia, Intercity, Media Distancia...)
and its service alerts, from Renfe's open data, for delay predictions.

The timetable tells which trains were planned each day, so a train that ran on time (or never
ran) counts too, not only the late ones the realtime feeds show. It is a GTFS file Renfe updates
every day; it's read once a day. Each trip's stops are stored once, and each day only says which
trips run. Alerts (works, incidents, changes) are read every minute with the delays.
"""

import asyncio
import csv
import io
import zipfile
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests

from db import Database

TIMETABLE = "https://ssl.renfe.com/gtransit/Fichero_AV_LD/google_transit.zip"
ALERTS = "https://gtfsrt.renfe.com/alerts.json"
DAYS_AHEAD = 7  # days stored from each timetable: later ones are stored by later downloads
EVERY_S = 24 * 3600
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def _rows(archive: zipfile.ZipFile, name: str) -> Iterable[Dict[str, str]]:
    """Renfe pads every line with spaces: strip them."""
    with archive.open(name) as raw:
        for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig")):
            yield {k.strip(): (v or "").strip() for k, v in row.items() if k}


def _day(text: str) -> date:
    return datetime.strptime(text, "%Y%m%d").date()


def parse_timetable(content: bytes, first: date, days: int = DAYS_AHEAD) -> Dict[str, Any]:
    """The trips running from `first` for `days` days: their train numbers, types and stops."""
    archive = zipfile.ZipFile(io.BytesIO(content))
    wanted = {first + timedelta(days=n) for n in range(days)}

    running: Dict[str, set] = {}
    for row in _rows(archive, "calendar.txt"):
        start, end = _day(row["start_date"]), _day(row["end_date"])
        weekdays = [row[d] == "1" for d in ("monday", "tuesday", "wednesday", "thursday",
                                            "friday", "saturday", "sunday")]
        running[row["service_id"]] = {d for d in wanted if start <= d <= end and weekdays[d.weekday()]}
    for row in _rows(archive, "calendar_dates.txt"):
        day = _day(row["date"])
        if day not in wanted:
            continue
        days_of = running.setdefault(row["service_id"], set())
        if row["exception_type"] == "1":
            days_of.add(day)
        else:
            days_of.discard(day)

    route_type = {r["route_id"]: r["route_short_name"] for r in _rows(archive, "routes.txt")}
    trips: Dict[str, Dict[str, Any]] = {}
    runs: List[Tuple[str, str]] = []
    for row in _rows(archive, "trips.txt"):
        days_of = running.get(row["service_id"])
        if not days_of:
            continue
        number = row.get("trip_short_name") or row["trip_id"][:5]
        trips[row["trip_id"]] = {"train": number.zfill(5),
                                 "product": route_type.get(row["route_id"]), "stops": []}
        runs += [(f"{d:%Y-%m-%d}", row["trip_id"]) for d in sorted(days_of)]

    for row in _rows(archive, "stop_times.txt"):
        trip = trips.get(row["trip_id"])
        if trip is not None:
            trip["stops"].append((int(row["stop_sequence"]), row["stop_id"],
                                  row["arrival_time"], row["departure_time"]))
    for trip in trips.values():
        trip["stops"].sort()
    return {"trips": trips, "runs": runs}


def parse_alerts(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    alerts = []
    for entity in data.get("entity") or []:
        alert = entity.get("alert") or {}
        texts = (alert.get("descriptionText") or alert.get("headerText") or {}).get("translation") or []
        text = next((t.get("text") for t in texts if t.get("language") == "es"),
                    texts[0].get("text") if texts else None)
        periods = alert.get("activePeriod") or [{}]
        alerts.append({
            "id": str(entity.get("id")),
            "text": text,
            "start": periods[0].get("start"),
            "end": periods[-1].get("end"),
            "entities": alert.get("informedEntity") or [],
        })
    return alerts


def download(url: str) -> bytes:
    response = requests.get(url, headers=HEADERS, timeout=60)
    response.raise_for_status()
    return response.content


class TimetableRecorder:
    """Downloads the timetable once a day and stores the next days' planned trains."""

    def __init__(self, db: Database, downloader: Callable[[str], bytes] = download,
                 every_s: float = EVERY_S, clock: Callable[[], datetime] = datetime.now):
        self.db = db
        self.downloader = downloader
        self.every_s = every_s
        self.clock = clock

    def check_once(self) -> int:
        """Returns how many planned runs were stored."""
        timetable = parse_timetable(self.downloader(TIMETABLE), self.clock().date())
        return self.db.record_timetable(timetable["trips"], timetable["runs"], self.clock())

    async def run(self) -> None:
        while True:
            try:
                runs = await asyncio.to_thread(self.check_once)
                print(f"[horario] {runs} trenes programados guardados")
                wait = self.every_s
            except asyncio.CancelledError:
                raise
            except Exception as e:  # Renfe down or the file changed: try again in an hour
                print(f"[horario] No he podido leer el horario: {e!r}")
                wait = 3600
            await asyncio.sleep(wait)
