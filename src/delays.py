"""Delays of Renfe's long-distance trains (AVE, Avlo, Alvia, Intercity, Media Distancia...),
gathered every minute from two public Renfe sources, for delay predictions:

- the GTFS-Realtime feed of trip updates (Renfe's open data): delay in seconds and cancellations
- the live map of trains (tiempo-real.largorecorrido.renfe.com): delay in minutes, train type,
  origin, destination and next station
- Renfe's service alerts (works, incidents), stored with schedule.parse_alerts
- optionally, the GTFS-Realtime feed of Cercanías (commuter trains), only for some networks
  (núcleos: 30 Sevilla, 31 Cádiz, 32 Málaga...). Their trip id is the run itself
  ("3139D23434T1": network, service, train number, line), so it's stored whole as the train.

Only changes are stored (see Database.record_delays). Ouigo and Iryo don't publish their delays.
"""

import asyncio
import re
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Optional

import requests

from db import Database, DelayObservation
from schedule import ALERTS, parse_alerts

GTFS_TRIP_UPDATES = "https://gtfsrt.renfe.com/trip_updates_LD.json"
CERCANIAS_TRIP_UPDATES = "https://gtfsrt.renfe.com/trip_updates.json"
LIVE_MAP = "https://tiempo-real.largorecorrido.renfe.com/renfe-visor/flotaLD.json"
EVERY_S = 60
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def train_number(value: Any) -> Optional[str]:
    """Renfe's commercial train number, always with five digits ("299" -> "00299")."""
    text = str(value or "").strip()
    return text.zfill(5) if text.isdigit() else None


def parse_trip_updates(data: Dict[str, Any]) -> List[DelayObservation]:
    """GTFS-RT trip ids are the train number, a digit and a date: "0029912026-12-05"."""
    rows = []
    for entity in data.get("entity") or []:
        update = entity.get("tripUpdate") or {}
        trip = update.get("trip") or {}
        number = train_number(str(trip.get("tripId", ""))[:5])
        if number is None:
            continue
        stops = update.get("stopTimeUpdate") or []
        cancelled = trip.get("scheduleRelationship") == "CANCELED"
        delay = update.get("delay")
        if delay is None and stops:
            delay = (stops[-1].get("arrival") or stops[-1].get("departure") or {}).get("delay")
        rows.append(DelayObservation(
            train=number, source="gtfs", delay_s=None if delay is None else int(delay),
            stop=stops[-1].get("stopId") if stops else None, cancelled=cancelled))
    return rows


CERCANIAS_TRIP = re.compile(r"^(\d{2})\w{3}(\d{5})([A-Z]\w*)$")


def parse_cercanias(data: Dict[str, Any], networks: Iterable[str]) -> List[DelayObservation]:
    """Cercanías trip updates of the given networks. Trip ids look like "3139D23434T1"."""
    networks = set(networks)
    rows = []
    for entity in data.get("entity") or []:
        update = entity.get("tripUpdate") or {}
        trip = update.get("trip") or {}
        trip_id = str(trip.get("tripId", "")).strip()
        match = CERCANIAS_TRIP.match(trip_id)
        if match is None or match.group(1) not in networks:
            continue
        stops = update.get("stopTimeUpdate") or []
        delay = update.get("delay")
        if delay is None and stops:
            delay = (stops[-1].get("arrival") or stops[-1].get("departure") or {}).get("delay")
        rows.append(DelayObservation(
            train=trip_id, source="cercanias", delay_s=None if delay is None else int(delay),
            stop=stops[-1].get("stopId") if stops else None,
            cancelled=trip.get("scheduleRelationship") == "CANCELED", line=match.group(3)))
    return rows


def parse_live_map(data: Dict[str, Any]) -> List[DelayObservation]:
    rows = []
    for train in data.get("trenes") or []:
        number = train_number(train.get("codComercial"))
        if number is None:
            continue
        try:
            delay = int(str(train.get("ultRetraso")).strip()) * 60
        except ValueError:
            delay = None
        try:
            lat, lon = float(train["latitud"]), float(train["longitud"])
        except (KeyError, TypeError, ValueError):
            lat = lon = None
        rows.append(DelayObservation(
            train=number, source="mapa", delay_s=delay, stop=train.get("codEstSig"),
            product=train.get("codProduct"), origin=train.get("codOrigen"),
            destination=train.get("codDestino"), lat=lat, lon=lon,
            previous_stop=train.get("codEstAnt")))
    return rows


def fetch(url: str, session: Optional[requests.Session] = None) -> Dict[str, Any]:
    response = (session or requests).get(url, headers=HEADERS, timeout=20)
    response.raise_for_status()
    return response.json()


class DelayRecorder:
    """Reads both sources once a minute and stores what changed. With `networks`, also the
    Cercanías of those networks."""

    def __init__(self, db: Database, fetcher: Callable[[str], Dict[str, Any]] = fetch,
                 every_s: float = EVERY_S, clock: Callable[[], datetime] = datetime.now,
                 networks: Iterable[str] = ()):
        self.db = db
        self.networks = tuple(networks)
        self.fetcher = fetcher
        self.every_s = every_s
        self.clock = clock
        # Trains running now, by number, from the live map's last read
        self.live: Dict[str, DelayObservation] = {}
        self.live_at: Optional[datetime] = None
        self.cancelled: set = set()

    def check_once(self) -> int:
        """Returns how many changes were stored. A failing source doesn't stop the other one."""
        stored = 0
        for url, parse in ((GTFS_TRIP_UPDATES, parse_trip_updates), (LIVE_MAP, parse_live_map)):
            try:
                rows = parse(self.fetcher(url))
            except Exception as e:  # no internet, Renfe changed the format...: try next minute
                print(f"[retrasos] No he podido leer {url}: {e!r}")
                continue
            stored += self.db.record_delays(rows, self.clock())
            if url == LIVE_MAP:
                self.live = {o.train: o for o in rows if o.lat is not None}
                self.live_at = self.clock()
            else:
                self.cancelled = {o.train for o in rows if o.cancelled}
        if self.networks:
            try:
                rows = parse_cercanias(self.fetcher(CERCANIAS_TRIP_UPDATES), self.networks)
                stored += self.db.record_delays(rows, self.clock())
            except Exception as e:
                print(f"[retrasos] No he podido leer {CERCANIAS_TRIP_UPDATES}: {e!r}")
        try:  # Renfe's service alerts, in the same minute
            self.db.record_renfe_alerts(parse_alerts(self.fetcher(ALERTS)), self.clock())
        except Exception as e:
            print(f"[retrasos] No he podido leer los avisos: {e!r}")
        return stored

    async def run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.check_once)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"Error inesperado guardando retrasos: {e!r}")
            await asyncio.sleep(self.every_s)
