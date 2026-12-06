"""One search over every company the bot watches: Renfe (with Avlo) and Ouigo.

Iryo blocks automated access, so it's never queried: the bot only offers a link to Iryo's own
search page for the same trip.
"""

import json
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime
from typing import Iterable, List, Optional, Tuple
from urllib.parse import quote

import ouigo
from errors import InvalidTrainRideFilter, OuigoUnavailable
from models import StationRecord, TrainRideFilter, TrainRideRecord
from scraper import Scraper


# Ouigo is read in the background while Renfe is queried. If it takes longer than this (other
# searches are queued for the browser), Renfe's trains don't wait: Ouigo's arrive in a later check.
OUIGO_WAIT_S = 20

ALL_OPERATORS = ("RENFE", "OUIGO")



def route_operators(origin: StationRecord, destination: StationRecord) -> Tuple[str, ...]:
    """The companies worth asking for this route: Ouigo only where it has both stations."""
    return tuple(op for op in ALL_OPERATORS
                 if op != "OUIGO" or ouigo.serves_route(origin, destination))


_ouigo_threads = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ouigo-wait")


class TrainSearch:
    """Same interface as Scraper. Renfe errors are raised as before. Ouigo never stops Renfe's
    trains: if it fails or is slow, the Renfe trains are returned and `complete` is False."""

    def __init__(self, origin: StationRecord, destination: StationRecord,
                 departure_date: datetime, return_date: Optional[datetime] = None,
                 operators: Optional[Iterable[str]] = None):
        operators = set(operators or ALL_OPERATORS)
        self.renfe = (Scraper(origin, destination, departure_date, return_date)
                      if "RENFE" in operators else None)
        self.ouigo = (ouigo.OuigoScraper(origin, destination, departure_date, return_date)
                      if "OUIGO" in operators and ouigo.serves_route(origin, destination)
                      else None)
        self.ouigo_error: Optional[str] = None
        # False when this check has no fresh Ouigo trains (failed or still loading)
        self.complete = True
        self._ouigo_pending: Optional[Future] = None
        self._last_ouigo: List[TrainRideRecord] = []

    def get_trainrides(self) -> List[TrainRideRecord]:
        if self.ouigo is not None and self._ouigo_pending is None:
            self._ouigo_pending = _ouigo_threads.submit(self.ouigo.get_trainrides)
        rides = list(self.renfe.get_trainrides()) if self.renfe is not None else []
        if self.ouigo is not None:
            rides += self._collect_ouigo()
        return sorted(rides, key=lambda r: r.departure_time)

    def _collect_ouigo(self) -> List[TrainRideRecord]:
        assert self._ouigo_pending is not None
        try:
            fresh = self._ouigo_pending.result(timeout=OUIGO_WAIT_S)
        except FutureTimeout:
            # Still loading: keep waiting for it in the next check
            self.complete = False
            self.ouigo_error = "Ouigo todavía está cargando"
            return self._stale_ouigo()
        except OuigoUnavailable as e:
            self._ouigo_pending = None
            print(f"No he podido consultar Ouigo: {e!r}")
            return self._failed_ouigo(str(e))
        except Exception as e:  # Ouigo changed its page: keep watching Renfe anyway
            self._ouigo_pending = None
            print(f"Error inesperado consultando Ouigo: {e!r}")
            return self._failed_ouigo(repr(e))

        self._ouigo_pending = None
        self._last_ouigo = fresh
        self.complete = True
        self.ouigo_error = None
        return fresh

    def _failed_ouigo(self, error: str) -> List[TrainRideRecord]:
        self.complete = False
        self.ouigo_error = error
        return self._stale_ouigo()

    def _stale_ouigo(self) -> List[TrainRideRecord]:
        """The last Ouigo trains seen, as not available: they still exist (so a search for an
        exact Ouigo train isn't dropped) but old data must never trigger an alert."""
        return [ride.model_copy(update={"available": False}) for ride in self._last_ouigo]


def filter_rides(ride_filter: TrainRideFilter, trains: List[TrainRideRecord], search: TrainSearch
                 ) -> List[TrainRideRecord]:
    """The wanted trains with seats. If Ouigo couldn't be read in this check, a missing Ouigo
    train isn't a wrong filter yet: wait for the next check instead of ending the search."""
    try:
        return ride_filter.filter_rides(trains)
    except InvalidTrainRideFilter:
        if search.complete:
            raise
        return []


def renfe_link(origin: StationRecord, destination: StationRecord, day: datetime) -> str:
    """renfe.com search already filled in with the stations and the day."""
    return ("https://www.renfe.com/es/es/buscador-billetes"
            f"?origin={ouigo.renfe_station_id(origin)}"
            f"&destination={ouigo.renfe_station_id(destination)}&departure-date={day:%Y-%m-%d}")


def booking_links(origin: StationRecord, destination: StationRecord, day: datetime,
                  operators: Iterable[str]) -> dict:
    """Where to book: one search page per company with seats, plus Iryo's to compare."""
    operators = set(operators)
    links = {}
    if "RENFE" in operators:
        links["renfe"] = renfe_link(origin, destination, day)
    if "OUIGO" in operators and ouigo.serves_route(origin, destination):
        links["ouigo"] = ouigo.search_link(origin, destination, day)
    if (iryo := iryo_link(origin, destination, day)) is not None:
        links["iryo"] = iryo
    return links


# Iryo stations, by Renfe station code. "X0000" is Iryo's "Madrid (all stations)".
IRYO_GROUP_CODES = {"MADRI": "X0000", "BARCE": "71801", "VALEN": "03216", "ZARAG": "04040",
                    "TARRA": "04104", "CUENC": "03208", "ANTEQ": "02003"}
IRYO_STATIONS = {"60000", "17000", "03216", "03208", "04040", "50500", "51003", "60911", "71801",
                 "60600", "02003", "04104", "54413"}
IRYO_URL = "https://iryo.eu/es/booking/travels"
# base64 of {"clientId":"b2c","channel":"","isRequestParam":true}, sent by Iryo's own website
IRYO_CLIENT = "eyJjbGllbnRJZCI6ImIyYyIsImNoYW5uZWwiOiIiLCJpc1JlcXVlc3RQYXJhbSI6dHJ1ZX0%3D"


def iryo_code(station: StationRecord) -> Optional[str]:
    station_id = ouigo.renfe_station_id(station)
    if station_id in IRYO_GROUP_CODES:
        return IRYO_GROUP_CODES[station_id]
    return station_id if station_id in IRYO_STATIONS else None


def iryo_link(origin: StationRecord, destination: StationRecord, day: datetime) -> Optional[str]:
    """Iryo's search page with the trip filled in, or None if Iryo doesn't stop at a station.
    Nothing is sent to Iryo: the user opens the link."""
    origin_code, destination_code = iryo_code(origin), iryo_code(destination)
    if origin_code is None or destination_code is None or origin_code == destination_code:
        return None

    def param(value) -> str:
        return quote(json.dumps(value, separators=(",", ":")), safe=":,")

    def station(code: str):
        return {"uicStationCode": code, "uicCountryCode": "71"}

    passengers = [{"type": "AD", "discountCards": [], "id": "passenger_1"}]
    travels = [{"origin": origin_code, "destination": destination_code,
                "direction": "outbound", "departure": f"{day:%Y-%m-%d}"}]
    return (f"{IRYO_URL}?passengers={param(passengers)}&origin={param(station(origin_code))}"
            f"&destination={param(station(destination_code))}&discount=%5B%5D"
            f"&payWithPoints=false&currency=&travels={param(travels)}&tripDirection=outbound"
            f"&tripIntention=forLeisure&passengerHSelected=false&client={IRYO_CLIENT}")
