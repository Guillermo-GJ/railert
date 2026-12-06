"""The alert engine: checks the active alerts and tells their owners when there are seats.
Alerts that need the same query (same route, days and companies) share one query, so many
users watching the same train cost the same as one. Trips that are still far away are checked
less often (see `check_interval_s`): seats rarely free up weeks ahead, and it means far fewer
requests to the companies.

The engine doesn't know about Telegram or the web: it calls a Notifier, and each channel
implements one.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Tuple

import requests

from db import EXPIRED, FAILED, FOUND, Alert, Database, TrainObservation
from errors import InvalidDWRToken, InvalidTrainRideFilter
from models import StationRecord, TrainRideFilter, TrainRideRecord
from trains import ALL_OPERATORS, TrainSearch, booking_links, filter_rides, route_operators

CHECK_EVERY_S = 60
FAILURES_TO_WARN = 10  # consecutive failed checks (~10 minutes) before telling the user
MAX_PARALLEL_QUERIES = 4
# How often a query is repeated, by days left until the trip: (less than N days, every S seconds)
SPACING = ((3, 0), (30, 5 * 60))  # 0 = on every pass of the engine (once a minute)
FAR_AWAY_EVERY_S = 15 * 60


class Notifier(Protocol):
    """How a channel (Telegram, web push...) talks to the user. `leg` is "ida" or "vuelta"."""

    async def found(self, alert: Alert, leg: str, trains: List[TrainRideRecord],
                    origin: StationRecord, destination: StationRecord, day: datetime) -> None: ...

    async def failing(self, alert: Alert) -> None: ...

    async def no_such_trains(self, alert: Alert) -> None: ...

    async def site_changed(self, alert: Alert) -> None: ...

    async def unexpected(self, alert: Alert, error: Exception) -> None: ...

    async def expired(self, alert: Alert) -> None: ...


QueryKey = Tuple[str, str, str, Optional[str], Tuple[str, ...]]


def check_interval_s(ctx: Dict[str, Any], today: date) -> int:
    """Seconds between two checks of this alert's query: every minute if the trip is today, tomorrow
    or the day after, every 5 minutes if it's within a month, every 15 minutes beyond that."""
    pending = ctx.get("return_date") if ctx.get("departure_done") else ctx["departure_date"]
    days = ((pending or ctx["departure_date"]).date() - today).days
    for under, every in SPACING:
        if days < under:
            return every
    return FAR_AWAY_EVERY_S


def query_key(ctx: Dict[str, Any]) -> QueryKey:
    """What has to be asked to the companies for this alert. Alerts with the same key share it."""
    return_date = ctx.get("return_date")
    return (ctx["origin"].code, ctx["destination"].code, f"{ctx['departure_date']:%Y-%m-%d}",
            f"{return_date:%Y-%m-%d}" if return_date else None,
            tuple(sorted(ctx.get("operators") or ALL_OPERATORS)))


def train_key(train: TrainRideRecord) -> str:
    """One train of a check, to notice when it gets seats again: company and departure."""
    return f"{train.operator} {train.departure_time:%Y-%m-%dT%H:%M}"


def departure_over(ctx: Dict[str, Any], now: datetime) -> bool:
    """Whether the last outward train the alert wants has already left."""
    day = ctx["departure_date"]
    if ctx.get("times"):
        h, m = map(int, max(ctx["times"]).split(":"))
        last = day.replace(hour=h, minute=m)
    elif ctx.get("exact_time"):
        last = day
    else:
        last = day.replace(hour=23, minute=59)
    return last < now


def return_over(ctx: Dict[str, Any], now: datetime) -> bool:
    """Whether the return day has gone by (any train that day is wanted)."""
    return ctx["return_date"].replace(hour=23, minute=59) < now


def trip_over(ctx: Dict[str, Any], now: datetime) -> bool:
    return departure_over(ctx, now) and (not ctx.get("return_date") or return_over(ctx, now))


@dataclass
class AlertStatus:
    """What an alert has done so far, for /estado."""
    since: datetime = field(default_factory=datetime.now)
    checks: int = 0
    last_check: Optional[datetime] = None
    last_result: str = "todavía no he consultado los trenes"
    failures: int = 0


def observations(origin: StationRecord, destination: StationRecord,
                 trains: List[TrainRideRecord], complete: bool = True) -> List[TrainObservation]:
    """The trains of a query (both legs, if it had a return) as rows for the train history."""
    rows = []
    for t in trains:
        # Without fresh Ouigo data, its trains are old copies marked as full: don't store them
        if t.operator == "OUIGO" and not complete:
            continue
        outward = t.origin == origin.name
        rows.append(TrainObservation(
            (origin if outward else destination).code, (destination if outward else origin).code,
            t.departure_time, t.operator, t.train_type, t.price, t.available,
            not t.not_on_sale_yet, tuple(t.train_numbers), t.from_station, t.to_station,
            t.fares, t.seats_left, t.unavailable_reason))
    return rows


class AlertEngine:
    def __init__(self, db: Database, notifiers: Dict[str, Notifier],
                 search_factory: Callable[..., Any] = TrainSearch,
                 check_every_s: float = CHECK_EVERY_S,
                 clock: Callable[[], datetime] = datetime.now):
        self.db = db
        self.notifiers = notifiers
        self.search_factory = search_factory
        self.check_every_s = check_every_s
        self.status: Dict[int, AlertStatus] = {}
        self._searches: Dict[QueryKey, Any] = {}
        self._last_checked: Dict[QueryKey, datetime] = {}
        self.clock = clock
        self._wake = asyncio.Event()
        self._limit = asyncio.Semaphore(MAX_PARALLEL_QUERIES)
        # For the route watcher: when each leg (origin, destination, day, company) was last read
        # by an alert, when the websites last failed, and whether a round of checks is running
        self.legs_asked: Dict[Tuple[str, str, date, str], datetime] = {}
        self.failures: List[datetime] = []
        self.busy = False

    def wake(self) -> None:
        """Check now (e.g. a new alert was created) instead of waiting for the next minute."""
        self._wake.set()

    async def run(self) -> None:
        while True:
            self._wake.clear()
            try:
                await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # never let one bad check stop every alert
                print(f"Error inesperado en el motor de alertas: {e!r}")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.check_every_s)
            except asyncio.TimeoutError:
                pass

    async def check_once(self) -> None:
        alerts = [a for a in self.db.active_alerts() if not await self._expire(a)]
        groups: Dict[QueryKey, List[Alert]] = {}
        for alert in alerts:
            groups.setdefault(query_key(alert.ctx), []).append(alert)

        # Forget queries and statuses nobody needs any more
        for key in set(self._searches) - set(groups):
            del self._searches[key]
        for key in set(self._last_checked) - set(groups):
            del self._last_checked[key]
        active_ids = {a.id for a in alerts}
        for alert_id in set(self.status) - active_ids:
            del self.status[alert_id]

        now = self.clock()
        for leg in [k for k in self.legs_asked if k[2] < now.date()]:
            del self.legs_asked[leg]
        due = {key: group for key, group in groups.items() if self._due(key, group, now)}
        self.busy = bool(due)
        try:
            await asyncio.gather(*(self._check_group(key, group) for key, group in due.items()))
        finally:
            self.busy = False

    def failing_recently(self, now: datetime, window_s: int = 600, count: int = 3) -> bool:
        """Whether the websites failed `count` times in the last `window_s` seconds."""
        self.failures = [t for t in self.failures if (now - t).total_seconds() < window_s]
        return len(self.failures) >= count

    def leg_asked(self, origin: str, destination: str, day: date, operator: str
                  ) -> Optional[datetime]:
        return self.legs_asked.get((origin, destination, day, operator))

    def _note_legs(self, ctx: Dict[str, Any], search: Any, when: datetime) -> None:
        operators = ctx.get("operators") or ALL_OPERATORS
        complete = getattr(search, "complete", True)
        legs = [(ctx["origin"].code, ctx["destination"].code, ctx["departure_date"].date())]
        if ctx.get("return_date"):
            legs.append((ctx["destination"].code, ctx["origin"].code, ctx["return_date"].date()))
        for origin, destination, day in legs:
            for op in operators:
                if op == "OUIGO" and not complete:
                    continue
                self.legs_asked[(origin, destination, day, op)] = when

    def _due(self, key: QueryKey, group: List[Alert], now: datetime) -> bool:
        last = self._last_checked.get(key)
        # A new alert (or one that failed last time) is checked at once
        if last is None:
            return True
        # Its alerts can have different "done" states (one already found the outward train):
        # the most urgent one decides
        every = min(check_interval_s(a.ctx, now.date()) for a in group)
        return (now - last).total_seconds() >= every

    async def _expire(self, alert: Alert) -> bool:
        if alert.ctx.get("until_bought") and trip_over(alert.ctx, self.clock()):
            # Kept until bought, but its trains have left: nothing more to watch
            print(f"[alerta {alert.id}] Ya han salido sus trenes, fin de la búsqueda")
            self._finish(alert, EXPIRED)
            return True
        if alert.expires_at is None or alert.expires_at > datetime.now():
            return False
        self.db.set_status(alert.id, EXPIRED)
        await self._notify(alert, "expired")
        return True

    async def _check_group(self, key: QueryKey, group: List[Alert]) -> None:
        ctx = group[0].ctx
        search = self._searches.get(key)
        if search is None:
            search = self._searches[key] = self.search_factory(
                ctx["origin"], ctx["destination"], ctx["departure_date"], ctx.get("return_date"),
                operators=ctx.get("operators"))

        async with self._limit:
            try:
                # The companies are queried with blocking code: run it outside the event loop
                trains = await asyncio.to_thread(search.get_trainrides)
                self._last_checked[key] = self.clock()
                self._note_legs(ctx, search, self._last_checked[key])
            except (requests.RequestException, AssertionError) as e:
                # No internet or a website failing for a moment: try again next minute
                print(f"Error consultando los trenes ({e!r}), lo reintento en el siguiente minuto")
                self.failures.append(self.clock())
                for alert in group:
                    st = self.status.setdefault(alert.id, AlertStatus())
                    st.failures += 1
                    st.last_check = datetime.now()
                    st.last_result = "no he podido consultar los trenes (sin internet o la web falla)"
                    if st.failures == FAILURES_TO_WARN:
                        await self._notify(alert, "failing")
                return
            except InvalidDWRToken:
                for alert in group:
                    self._finish(alert, FAILED)
                    await self._notify(alert, "site_changed")
                return

        self._record(ctx, trains, search)
        for alert in group:
            await self._evaluate(alert, trains, search)

    def _record(self, ctx: Dict[str, Any], trains: List[TrainRideRecord], search: Any) -> None:
        """Keep what this check saw, for predictions. Never stops the alerts if it fails."""
        try:
            self.db.record_trains(observations(ctx["origin"], ctx["destination"], trains,
                                               getattr(search, "complete", True)), self.clock())
        except Exception as e:
            print(f"No he podido guardar el historial de trenes: {e!r}")

    async def _evaluate(self, alert: Alert, trains: List[TrainRideRecord], search: Any) -> None:
        ctx = alert.ctx
        st = self.status.setdefault(alert.id, AlertStatus())
        st.checks += 1
        st.failures = 0
        st.last_check = datetime.now()
        now = self.clock()
        try:
            if not ctx.get("departure_done") and not (
                    ctx.get("until_bought") and departure_over(ctx, now)):
                wanted = TrainRideFilter(origin=ctx["origin"].name,
                                         destination=ctx["destination"].name,
                                         departure_date=ctx["departure_date"],
                                         max_duration_minutes=ctx.get("max_duration_minutes"),
                                         max_price=ctx.get("max_price"),
                                         exact_time=ctx.get("exact_time", False),
                                         times=ctx.get("times"))
                found = filter_rides(wanted, trains, search)
                st.last_result = "¡hay plaza!" if found else "sigue completo, sin plazas"
                await self._found(alert, "ida", "departure", found, ctx["origin"],
                                  ctx["destination"], ctx["departure_date"])

            if ctx.get("return_date") and not ctx.get("return_done") and not (
                    ctx.get("until_bought") and return_over(ctx, now)):
                wanted = TrainRideFilter(origin=ctx["destination"].name,
                                         destination=ctx["origin"].name,
                                         departure_date=ctx["return_date"],
                                         max_duration_minutes=ctx.get("max_duration_minutes"),
                                         max_price=ctx.get("max_price"))
                found = filter_rides(wanted, trains, search)
                await self._found(alert, "vuelta", "return", found, ctx["destination"],
                                  ctx["origin"], ctx["return_date"])
        except InvalidTrainRideFilter:
            print(f"[alerta {alert.id}] Ningún tren encaja con el filtro, fin de la búsqueda")
            self._finish(alert, FAILED)
            await self._notify(alert, "no_such_trains")
            return
        except Exception as e:
            print(f"[alerta {alert.id}] Error inesperado: {e!r}")
            self._finish(alert, FAILED)
            await self._notify(alert, "unexpected", e)
            return

        if ctx.get("departure_done") and (not ctx.get("return_date") or ctx.get("return_done")):
            print(f"[alerta {alert.id}] Encontrados los trenes buscados, fin de la búsqueda")
            self._finish(alert, FOUND)

    async def _found(self, alert: Alert, leg: str, key: str, found: List[TrainRideRecord],
                     origin: StationRecord, destination: StationRecord, day: datetime) -> None:
        """Tell the user about the seats of one leg. A normal alert is done with that leg at the
        first seat. One kept "until bought" goes on watching: it tells again only when a train
        gets seats it didn't have on the last check (a seat freed again after someone took it)."""
        ctx = alert.ctx
        if not ctx.get("until_bought"):
            if found:
                ctx[f"{key}_done"] = True
                self.db.update_ctx(alert.id, ctx)
                await self._notify(alert, "found", leg, found, origin, destination, day)
            return
        seen = set(ctx.get(f"{key}_seen") or [])
        now_seen = {train_key(t) for t in found}
        if now_seen != seen:
            ctx[f"{key}_seen"] = sorted(now_seen)
            self.db.update_ctx(alert.id, ctx)
        if now_seen - seen:
            await self._notify(alert, "found", leg, found, origin, destination, day)

    def _finish(self, alert: Alert, status: str) -> None:
        self.db.set_status(alert.id, status)
        self.status.pop(alert.id, None)

    def cancel(self, alert_id: int, status: str) -> None:
        """Stop watching an alert (the user cancelled it)."""
        self.db.set_status(alert_id, status)
        self.status.pop(alert_id, None)

    async def _notify(self, alert: Alert, event: str, *args) -> None:
        notifier = self.notifiers.get(alert.channel)
        if notifier is None:
            print(f"[alerta {alert.id}] No hay forma de avisar por {alert.channel}")
            return
        try:
            await getattr(notifier, event)(alert, *args)
        except Exception as e:  # e.g. the user blocked the bot: the other alerts go on
            print(f"[alerta {alert.id}] No he podido avisar ({event}): {e!r}")




# Route watcher: how often each day is asked, by days left (less than N days, every S seconds)
WATCH_SPACING = ((7, 2 * 3600), (30, 6 * 3600))
WATCH_FAR_EVERY_S = 24 * 3600
# Each company is asked only up to the last day it sells plus this many days. Those few days are
# enough to see a new date open for sale, and when they have trains the watcher goes further, so
# it finds out how far each company sells by itself (Renfe ~2 months, Ouigo 4 or more).
WATCH_PROBE_DAYS = 7
WATCH_MAX_DAYS = 365  # never further than this
WATCH_PAUSE_S = 5  # between two queries: one at a time and slowly, to be gentle with the websites
# When the website fails several times in a row (Renfe's nightly maintenance) stop for a while
# instead of spending queries that will fail too. A failed day is tried again later.
WATCH_FAILURES_TO_REST = 3
WATCH_REST_S = 30 * 60
WATCH_RETRY_S = 30 * 60
# Busy routes, where full trains often get seats back, are asked more often in the last days:
# with the usual 2 hours most freed seats would be bought again before we see them
WATCH_FAST_DAYS = 3
WATCH_FAST_EVERY_S = 30 * 60


def watch_interval_s(days_left: int) -> int:
    for under, every in WATCH_SPACING:
        if days_left < under:
            return every
    return WATCH_FAR_EVERY_S


Route = Tuple[StationRecord, StationRecord]
WatchKey = Tuple[str, str, str]  # origin code, destination code, operator


class RouteWatcher:
    """Watches some routes with no alert behind them, only to fill the train history (prices,
    seats, when sales open) that predictions need. Each query asks for both directions of one day.
    Near days are asked more often than far ones, one query at a time with a pause in between.

    How far to look adapts to each company and route: up to the last day it was seen selling plus
    WATCH_PROBE_DAYS. So no queries are spent on dates that aren't on sale yet, and when a company
    opens new dates (or sells further than expected) the watcher follows it on the same pass."""

    def __init__(self, db: Database, routes: List[Route],
                 search_factory: Callable[..., Any] = TrainSearch,
                 max_days: int = WATCH_MAX_DAYS, probe_days: int = WATCH_PROBE_DAYS,
                 pause_s: float = WATCH_PAUSE_S,
                 clock: Callable[[], datetime] = datetime.now,
                 fast_routes: Iterable[Route] = (), alerts: Optional["AlertEngine"] = None):
        self.db = db
        # The alert engine goes first: what it already reads isn't asked again, the watcher waits
        # while it's checking and rests when the websites fail it
        self.alerts = alerts
        self.routes = routes
        # Asked every WATCH_FAST_EVERY_S in their first WATCH_FAST_DAYS days (either direction)
        self.fast = {frozenset((o.code, d.code)) for o, d in fast_routes}
        self.search_factory = search_factory
        self.max_days = max_days
        self.probe_days = probe_days
        self.pause_s = pause_s
        self.clock = clock
        self._last: Dict[Tuple[str, str, str, date], datetime] = {}
        self.last_day_on_sale: Dict[WatchKey, date] = {}
        self.resting_until: Optional[datetime] = None
        self._failures = 0
        # Go on where it was before a restart
        try:
            self._last, self.last_day_on_sale = db.load_watch_state(clock().date())
        except Exception as e:
            print(f"[vigía] No he podido leer lo que ya había preguntado: {e!r}")

    def interval(self, origin: StationRecord, destination: StationRecord, days_left: int) -> int:
        if days_left < WATCH_FAST_DAYS and frozenset((origin.code, destination.code)) in self.fast:
            return WATCH_FAST_EVERY_S
        return watch_interval_s(days_left)

    def reach(self, origin: StationRecord, destination: StationRecord, operator: str,
              today: date) -> date:
        """The furthest day worth asking this company for on this route."""
        # (see interval() for how often each day is asked)
        last = self.last_day_on_sale.get((origin.code, destination.code, operator))
        start = max(last, today - timedelta(days=1)) if last else today - timedelta(days=1)
        return min(start + timedelta(days=self.probe_days), today + timedelta(days=self.max_days))

    def due(self) -> List[Tuple[StationRecord, StationRecord, date, Tuple[str, ...]]]:
        """What has to be asked now, nearest days first, with the companies to ask."""
        now = self.clock()
        if self.resting_until and now < self.resting_until:
            return []
        today = now.date()
        operators = {(o.code, d.code): route_operators(o, d) for o, d in self.routes}
        reach = {(o.code, d.code, op): self.reach(o, d, op, today)
                 for o, d in self.routes for op in operators[(o.code, d.code)]}
        furthest = max(reach.values(), default=today)
        wanted = []
        for offset in range((furthest - today).days + 1):
            day = today + timedelta(days=offset)
            for origin, destination in self.routes:
                ask = []
                for op in operators[(origin.code, destination.code)]:
                    if day > reach[(origin.code, destination.code, op)]:
                        continue
                    last = self._last_asked(origin, destination, op, day)
                    if last is None or (now - last).total_seconds() >= self.interval(
                            origin, destination, offset):
                        ask.append(op)
                if ask:
                    wanted.append((origin, destination, day, tuple(ask)))
        # Forget days already gone
        for key in [k for k in self._last if k[3] < today]:
            del self._last[key]
        return wanted

    def _last_asked(self, origin: StationRecord, destination: StationRecord, operator: str,
                    day: date) -> Optional[datetime]:
        """When this day was last read, by the watcher or by alerts (both directions needed)."""
        last = self._last.get((origin.code, destination.code, operator, day))
        if self.alerts is not None:
            out = self.alerts.leg_asked(origin.code, destination.code, day, operator)
            back = self.alerts.leg_asked(destination.code, origin.code, day, operator)
            if out and back:
                last = max(last, min(out, back)) if last else min(out, back)
        return last

    def _alerts_first(self) -> bool:
        """False when the watcher must stop: the websites are failing the alerts."""
        if self.alerts is not None and self.alerts.failing_recently(self.clock()):
            self.resting_until = self.clock() + timedelta(seconds=WATCH_REST_S)
            print(f"[vigía] Las alertas tienen fallos: descanso hasta {self.resting_until:%H:%M}")
            return False
        return True

    async def check_once(self) -> int:
        """Ask everything that's due, always the nearest day first. Returns how many queries were
        made. What's due is worked out again after each query: asking a day can open further days
        (new dates on sale), and with many routes a long round of far days must not keep the near
        ones (asked every 2 hours) waiting."""
        done = 0
        while True:
            wanted = self.due()
            if not wanted:
                return done
            origin, destination, day, operators = wanted[0]
            if done:
                await asyncio.sleep(self.pause_s)
            while self.alerts is not None and self.alerts.busy:  # alerts go first
                await asyncio.sleep(1)
            if not self._alerts_first():
                return done
            done += 1
            if not await self._ask(origin, destination, day, operators):
                return done  # resting

    async def _ask(self, origin: StationRecord, destination: StationRecord, day: date,
                   operators: Tuple[str, ...]) -> bool:
        """One query. Returns False when the watcher has to rest after too many failures."""
        now = self.clock()
        for op in operators:
            self._last[(origin.code, destination.code, op, day)] = now
        self._save(origin, destination, day, operators)
        when = datetime.combine(day, datetime.min.time())
        try:
            search = self.search_factory(origin, destination, when, when, operators=operators)
            trains = await asyncio.to_thread(search.get_trainrides)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a website failing...: try this day again later
            print(f"[vigía] {origin.name} - {destination.name} {day}: {e!r}")
            self._retry_later(origin, destination, day, operators, now)
            self._failures += 1
            if self._failures >= WATCH_FAILURES_TO_REST:
                self._failures = 0
                self.resting_until = now + timedelta(seconds=WATCH_REST_S)
                print(f"[vigía] Demasiados fallos seguidos: descanso hasta {self.resting_until:%H:%M}")
                return False
            return True
        self._failures = 0
        complete = getattr(search, "complete", True)
        self.db.record_trains(observations(origin, destination, trains, complete), now)
        for op in operators:
            if op == "OUIGO" and not complete:  # no fresh Ouigo trains: ask it again later
                self._retry_later(origin, destination, day, (op,), now)
                continue
            days = [t.departure_time.date() for t in trains if t.operator == op]
            key = (origin.code, destination.code, op)
            if days and max(days) > self.last_day_on_sale.get(key, date.min):
                self.last_day_on_sale[key] = max(days)
                try:
                    self.db.save_watch_reach(*key, max(days))
                except Exception as e:
                    print(f"[vigía] No he podido guardar hasta dónde se vende: {e!r}")
        return True

    def _retry_later(self, origin: StationRecord, destination: StationRecord, day: date,
                     operators: Tuple[str, ...], now: datetime) -> None:
        interval = self.interval(origin, destination, (day - now.date()).days)
        again = now - timedelta(seconds=max(interval - WATCH_RETRY_S, 0))
        for op in operators:
            self._last[(origin.code, destination.code, op, day)] = again
        self._save(origin, destination, day, operators)

    def _save(self, origin: StationRecord, destination: StationRecord, day: date,
              operators: Tuple[str, ...]) -> None:
        try:
            self.db.save_watch_asked([
                (origin.code, destination.code, op, day,
                 self._last[(origin.code, destination.code, op, day)]) for op in operators])
        except Exception as e:  # the watcher goes on; at worst a restart asks it again
            print(f"[vigía] No he podido guardar lo preguntado: {e!r}")

    async def run(self) -> None:
        while True:
            try:
                made = await self.check_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"Error inesperado en el vigía de rutas: {e!r}")
                made = 0
            if not made:
                await asyncio.sleep(60)


class OutboxNotifier:
    """For channels that deliver from another process (the web app sends push notifications):
    each event is stored in the database's notifications table, and that process delivers it."""

    def __init__(self, db: Database, channel: str):
        self.db = db
        self.channel = channel

    def _add(self, alert: Alert, kind: str, payload: Dict[str, Any]) -> None:
        self.db.add_notification(alert.user_id, alert.id, self.channel, kind, payload)

    async def found(self, alert: Alert, leg: str, trains: List[TrainRideRecord],
                    origin: StationRecord, destination: StationRecord, day: datetime) -> None:
        self._add(alert, "found", {
            "leg": leg,
            "origin": origin.name,
            "destination": destination.name,
            "day": f"{day:%Y-%m-%d}",
            "trains": [{"operator": t.operator, "train_type": t.train_type,
                        "departure": t.departure_time.isoformat(timespec="minutes"),
                        "arrival": t.arrival_time.isoformat(timespec="minutes"),
                        "price": None if t.price != t.price else t.price}  # NaN -> unknown
                       for t in trains],
            "links": booking_links(origin, destination, day, {t.operator for t in trains}),
        })

    async def failing(self, alert: Alert) -> None:
        self._add(alert, "failing", {})

    async def no_such_trains(self, alert: Alert) -> None:
        self._add(alert, "no_such_trains", {})

    async def site_changed(self, alert: Alert) -> None:
        self._add(alert, "site_changed", {})

    async def unexpected(self, alert: Alert, error: Exception) -> None:
        self._add(alert, "unexpected", {"error": type(error).__name__})

    async def expired(self, alert: Alert) -> None:
        self._add(alert, "expired", {})
