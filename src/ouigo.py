"""Ouigo España trains, read from Ouigo's own public search page.

Ouigo's website loads its trains from its backend after the page opens, so a headless browser
opens the same public search link a person would open and reads the trains the page receives.
No own API calls, no logins and no bot-check evasion: if Ouigo shows a challenge or blocks us,
we stop and report it.

Approach and response format based on zheng2026/ouigo-iryo (MIT licence):
https://github.com/zheng2026/ouigo-iryo
"""

import json
import queue
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from errors import OuigoBlocked, OuigoUnavailable
from models import StationRecord, TrainRideRecord

DEEPLINK = ("https://ventas.ouigo.com/es-ES/_deeplink/journey-search?origin={origin}"
            "&destination={destination}&outboundDate={date}&passengers%5B0%5D%5Btype%5D=A")

# Renfe "(TODAS)" groups -> Ouigo station. Ouigo only has a city-wide entry for Madrid.
GROUP_CODES = {
    "MADRI": "MT1",
    "BARCE": "7171801",
    "VALEN": "7103216",
    "ZARAG": "7104040",
    "SEGOV": "7108004",
    "TARRA": "7104104",
    "CUENC": "7103208",
}

# Ouigo España stations, by Renfe station code (Ouigo uses the UIC code: "71" + Renfe's code)
STATIONS = {
    "60600": "Albacete - Los Llanos",
    "60911": "Alicante - Terminal",
    "71801": "Barcelona - Sants",
    "50500": "Córdoba - Julio Anguita",
    "03208": "Cuenca - Fernando Zóbel",
    "03410": "Elche - ELX AV",
    "60000": "Madrid - Puerta de Atocha - Almudena Grandes",
    "17000": "Madrid - Chamartín - Clara Campoamor",
    "54413": "Málaga - María Zambrano",
    "61200": "Murcia - Murcia Del Carmen",
    "08004": "Segovia - Guiomar",
    "51003": "Sevilla - Santa Justa",
    "04104": "Tarragona - Camp de Tarragona",
    "03216": "Valencia - Joaquín Sorolla",
    "10600": "Valladolid - Campo Grande",
    "04040": "Zaragoza - Delicias",
}

PAGE_TIMEOUT_S = 30
CACHE_SECONDS = 50  # several users watching the same trip share one page load
MIN_GAP_S = 2.0  # never open Ouigo's page more often than this
IDLE_CLOSE_S = 300  # close the browser after 5 minutes without searches, to free the RAM
RESTART_EVERY = 200  # open a fresh browser every N searches, so memory doesn't keep growing

def renfe_station_id(station: StationRecord) -> str:
    """'0071,60000,00600' -> '60000'. Saved searches may hold the bare id already."""
    parts = station.code.split(",")
    return parts[1] if len(parts) > 1 else station.code


def ouigo_code(station: StationRecord) -> Optional[str]:
    """Ouigo code for a Renfe station, or None if Ouigo doesn't stop there."""
    station_id = renfe_station_id(station)
    if station_id in GROUP_CODES:
        return GROUP_CODES[station_id]
    if station_id in STATIONS:
        return "71" + station_id
    return None


def serves_route(origin: StationRecord, destination: StationRecord) -> bool:
    """Whether both stations have Ouigo trains (the pair itself may still have none)."""
    origin_code, destination_code = ouigo_code(origin), ouigo_code(destination)
    return None not in (origin_code, destination_code) and origin_code != destination_code


def search_link(origin: StationRecord, destination: StationRecord, day: datetime) -> str:
    """Ouigo's public search page with the trip already filled in."""
    origin_code, destination_code = ouigo_code(origin), ouigo_code(destination)
    assert origin_code and destination_code
    return DEEPLINK.format(origin=quote(origin_code), destination=quote(destination_code),
                           date=f"{day:%Y-%m-%d}")


def _renfe_code(uic: Optional[str]) -> Optional[str]:
    """Ouigo uses UIC codes with the country first ('7117000'): Renfe's code is the rest."""
    text = str(uic or "")
    return text[2:] if len(text) == 7 and text.startswith("71") else (text or None)


def parse_search(body: str | Dict[str, Any], origin: StationRecord, destination: StationRecord
                 ) -> List[TrainRideRecord]:
    """Ouigo's journeysearch response -> train rides named with the user's Renfe stations, so the
    same TrainRideFilter works for Renfe and Ouigo."""
    data = json.loads(body) if isinstance(body, (str, bytes)) else body
    origin_code, destination_code = ouigo_code(origin), ouigo_code(destination)
    rides = []
    for journey in data.get("outbound") or []:
        segments = journey.get("segments") or []
        if not segments:
            continue
        departure_station = journey["departure_station"]
        arrival_station = journey["arrival_station"]
        # A single station was asked for: skip trains from the other stations of that city
        if origin_code != "MT1" and departure_station["_u_i_c_station_code"] != origin_code:
            continue
        if destination_code != "MT1" and arrival_station["_u_i_c_station_code"] != destination_code:
            continue

        departure = datetime.fromisoformat(departure_station["departure_timestamp"])
        arrival = datetime.fromisoformat(arrival_station["arrival_timestamp"])
        prices = [p["price"] for p in journey.get("packages") or [] if p.get("price") is not None]
        if journey.get("price") is not None:
            prices.append(journey["price"])

        rides.append(TrainRideRecord(
            origin=origin.name,
            destination=destination.name,
            # Naive local times, like the Renfe rides
            departure_time=departure.replace(tzinfo=None),
            arrival_time=arrival.replace(tzinfo=None),
            duration=int((arrival - departure).total_seconds() // 60),
            price=min(prices) if prices else float("nan"),
            available=not journey.get("full") and bool(prices),
            train_type="OUIGO",
            operator="OUIGO",
            transfer_stations=[s["arrival_station"]["name"] for s in segments[:-1]],
            train_numbers=[str(s["service_name"]).zfill(5) for s in segments
                           if str(s.get("service_name") or "").isdigit()],
            from_station=_renfe_code(departure_station.get("_u_i_c_station_code")),
            to_station=_renfe_code(arrival_station.get("_u_i_c_station_code")),
            fares={p.get("name") or p.get("product_family_id"): float(p["price"])
                   for p in journey.get("packages") or [] if p.get("price") is not None},
            seats_left=journey.get("remaining_seats"),
        ))
    return rides


class _BrowserWorker:
    """Keeps one headless browser open in its own thread and loads Ouigo's search pages there,
    one at a time. Starting a browser is the slow and heavy part, so it's reused between searches
    (Playwright objects can only be used from the thread that created them)."""

    def __init__(self):
        self._jobs: "queue.Queue[Tuple[Optional[str], Future]]" = queue.Queue()
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self.loads = 0  # pages loaded by the current browser
        self.launches = 0  # browsers started since the bot started

    def warm_up(self) -> None:
        """Start the browser now, so the next search doesn't wait for it."""
        self.submit(None)

    def submit(self, url: Optional[str]) -> Future:
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="ouigo-browser",
                                                daemon=True)
                self._thread.start()
        future: Future = Future()
        self._jobs.put((url, future))
        return future

    def _run(self) -> None:
        playwright = browser = page = None
        last_load = 0.0

        def close():
            nonlocal playwright, browser, page
            try:
                if browser is not None:
                    browser.close()
                if playwright is not None:
                    playwright.stop()
            except Exception:
                pass
            playwright = browser = page = None
            self.loads = 0

        while True:
            try:
                url, future = self._jobs.get(timeout=IDLE_CLOSE_S)
            except queue.Empty:
                close()
                continue
            if not future.set_running_or_notify_cancel():
                continue
            try:
                if page is None:
                    playwright, browser, page = _open_browser()
                    self.launches += 1
                if url is None:  # just warming up
                    future.set_result("")
                    continue
                gap = MIN_GAP_S - (time.monotonic() - last_load)
                if gap > 0:
                    time.sleep(gap)
                try:
                    body = _load_search_page(page, url)
                finally:
                    last_load = time.monotonic()
                self.loads += 1
                future.set_result(body)
                if self.loads >= RESTART_EVERY:
                    close()
            except BaseException as e:  # the browser may be broken: start a fresh one next time
                close()
                future.set_exception(e if isinstance(e, Exception) else OuigoUnavailable(repr(e)))


def _open_browser():
    """Start Playwright and a headless browser with one page ready for Ouigo."""
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError as e:
        raise OuigoUnavailable("Playwright isn't installed (pip install playwright)") from e

    playwright = sync_playwright().start()
    try:
        try:
            browser = playwright.chromium.launch(headless=True)  # from `playwright install`
        except PlaywrightError:
            try:
                browser = playwright.chromium.launch(channel="chrome", headless=True)
            except PlaywrightError as e:
                raise OuigoUnavailable("No browser for Playwright "
                                       "(run: playwright install chromium)") from e
        page = browser.new_page()
        # Images, fonts and videos aren't needed to get the trains
        page.route("**/*", lambda route: route.abort()
                   if route.request.resource_type in ("image", "font", "media")
                   else route.continue_())
        return playwright, browser, page
    except BaseException:
        playwright.stop()
        raise


def _load_search_page(page, url: str) -> str:
    """Open Ouigo's search page in the given browser page and return the trains JSON it receives."""
    from playwright.sync_api import Error as PlaywrightError

    hits: List[str] = []
    blocked: List[str] = []

    def on_response(response):
        if response.request.is_navigation_request() and response.status in (403, 429, 503):
            blocked.append(f"HTTP {response.status}")
        elif "/api/Sale/journeysearch" in response.url and response.status == 200:
            try:
                hits.append(response.text())
            except PlaywrightError:
                pass

    page.on("response", on_response)
    try:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_S * 1000)
            end = time.monotonic() + PAGE_TIMEOUT_S
            while not hits and not blocked and time.monotonic() < end:
                page.wait_for_timeout(200)
        except PlaywrightError:
            pass
        try:
            title = page.title().lower()
        except PlaywrightError:
            title = ""
    finally:
        page.remove_listener("response", on_response)

    if blocked or "just a moment" in title or "captcha" in title:
        raise OuigoBlocked(blocked[0] if blocked else f"challenge page: {title!r}")
    if not hits:
        raise OuigoUnavailable(f"Ouigo didn't send the trains within {PAGE_TIMEOUT_S} s")
    return hits[0]


_worker = _BrowserWorker()


def warm_up() -> None:
    """Open the browser in the background (e.g. while the user picks a day), if it's closed."""
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
    except ImportError:
        return
    _worker.warm_up()
_cache: Dict[Tuple[str, str, str], Tuple[float, str]] = {}
_in_flight: Dict[Tuple[str, str, str], Future] = {}
_cache_lock = threading.RLock()  # the callback may run while we hold it


def fetch_search(origin_code: str, destination_code: str, day: datetime) -> str:
    """Trains JSON for one direction and day. A recent result for the same trip is reused, and
    if someone is already loading it, we wait for that load instead of starting another."""
    key = (origin_code, destination_code, f"{day:%Y-%m-%d}")
    with _cache_lock:
        now = time.monotonic()
        for old_key in [k for k, (when, _) in _cache.items() if now - when > CACHE_SECONDS]:
            _cache.pop(old_key, None)
        if key in _cache:
            return _cache[key][1]
        future = _in_flight.get(key)
        if future is None:
            url = DEEPLINK.format(origin=quote(origin_code), destination=quote(destination_code),
                                  date=key[2])
            future = _in_flight[key] = _worker.submit(url)

            def remember(done: Future, key=key):
                with _cache_lock:
                    _in_flight.pop(key, None)
                    if done.exception() is None:
                        _cache[key] = (time.monotonic(), done.result())
            future.add_done_callback(remember)
    # Generous: there may be other searches queued before this one
    return future.result(timeout=PAGE_TIMEOUT_S * 10)


class OuigoScraper:
    """Same interface as the Renfe Scraper: get_trainrides() returns outbound and return rides."""

    def __init__(self, origin: StationRecord, destination: StationRecord,
                 departure_date: datetime, return_date: Optional[datetime] = None):
        self.origin = origin
        self.destination = destination
        self.departure_date = departure_date
        self.return_date = return_date

    def get_trainrides(self) -> List[TrainRideRecord]:
        trips = [(self.origin, self.destination, self.departure_date)]
        if self.return_date is not None:
            trips.append((self.destination, self.origin, self.return_date))

        rides: List[TrainRideRecord] = []
        for origin, destination, day in trips:
            origin_code, destination_code = ouigo_code(origin), ouigo_code(destination)
            if origin_code is None or destination_code is None:
                continue
            body = fetch_search(origin_code, destination_code, day)
            rides += parse_search(body, origin, destination)
        return rides
