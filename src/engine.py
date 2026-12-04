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
from datetime import date, datetime
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

import requests

from db import EXPIRED, FAILED, FOUND, Alert, Database
from errors import InvalidDWRToken, InvalidTrainRideFilter
from models import StationRecord, TrainRideFilter, TrainRideRecord
from trains import ALL_OPERATORS, TrainSearch, booking_links, filter_rides

CHECK_EVERY_S = 60
FAILURES_TO_WARN = 10  # consecutive failed checks (~10 minutes) before telling the user
MAX_PARALLEL_QUERIES = 4
# How often a query is repeated, by days left until the trip: (less than N days, every S seconds)
SPACING = ((2, 0), (30, 5 * 60))  # 0 = on every pass of the engine (once a minute)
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
    """Seconds between two checks of this alert's query: every minute if the trip is today or
    tomorrow, every 5 minutes if it's within a month, every 15 minutes beyond that."""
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


@dataclass
class AlertStatus:
    """What an alert has done so far, for /estado."""
    since: datetime = field(default_factory=datetime.now)
    checks: int = 0
    last_check: Optional[datetime] = None
    last_result: str = "todavía no he consultado los trenes"
    failures: int = 0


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
        due = {key: group for key, group in groups.items() if self._due(key, group, now)}
        await asyncio.gather(*(self._check_group(key, group) for key, group in due.items()))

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
            except (requests.RequestException, AssertionError) as e:
                # No internet or a website failing for a moment: try again next minute
                print(f"Error consultando los trenes ({e!r}), lo reintento en el siguiente minuto")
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
        complete = getattr(search, "complete", True)
        origin, destination = ctx["origin"], ctx["destination"]
        rows = []
        for t in trains:
            # Without fresh Ouigo data, its trains are old copies marked as full: don't store them
            if t.operator == "OUIGO" and not complete:
                continue
            outward = t.origin == origin.name
            rows.append(((origin if outward else destination).code,
                         (destination if outward else origin).code,
                         t.departure_time, t.operator, t.train_type,
                         t.price, t.available, not t.not_on_sale_yet))
        try:
            self.db.record_trains(rows, self.clock())
        except Exception as e:
            print(f"No he podido guardar el historial de trenes: {e!r}")

    async def _evaluate(self, alert: Alert, trains: List[TrainRideRecord], search: Any) -> None:
        ctx = alert.ctx
        st = self.status.setdefault(alert.id, AlertStatus())
        st.checks += 1
        st.failures = 0
        st.last_check = datetime.now()
        try:
            if not ctx.get("departure_done"):
                wanted = TrainRideFilter(origin=ctx["origin"].name,
                                         destination=ctx["destination"].name,
                                         departure_date=ctx["departure_date"],
                                         max_duration_minutes=ctx.get("max_duration_minutes"),
                                         max_price=ctx.get("max_price"),
                                         exact_time=ctx.get("exact_time", False))
                found = filter_rides(wanted, trains, search)
                st.last_result = "¡hay plaza!" if found else "sigue completo, sin plazas"
                if found:
                    ctx["departure_done"] = True
                    self.db.update_ctx(alert.id, ctx)
                    await self._notify(alert, "found", "ida", found, ctx["origin"],
                                       ctx["destination"], ctx["departure_date"])

            if ctx.get("return_date") and not ctx.get("return_done"):
                wanted = TrainRideFilter(origin=ctx["destination"].name,
                                         destination=ctx["origin"].name,
                                         departure_date=ctx["return_date"],
                                         max_duration_minutes=ctx.get("max_duration_minutes"),
                                         max_price=ctx.get("max_price"))
                found = filter_rides(wanted, trains, search)
                if found:
                    ctx["return_done"] = True
                    self.db.update_ctx(alert.id, ctx)
                    await self._notify(alert, "found", "vuelta", found, ctx["destination"],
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
