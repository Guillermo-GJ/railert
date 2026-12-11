"""Tests for the alerts database and the alert engine, with fake trains and a fake notifier."""

import asyncio
import json
from datetime import datetime, timedelta

import pytest
import requests

from db import ACTIVE, CANCELLED, EXPIRED, FAILED, FOUND, Database
from engine import (FAILURES_TO_WARN, AlertEngine, RouteWatcher, check_interval_s, query_key,
                    watch_interval_s)
from errors import InvalidDWRToken
from models import StationRecord, TrainRideRecord

MADRID = StationRecord(name="MADRID (TODAS)", code="0071,MADRI,null")
ZARAGOZA = StationRecord(name="ZARAGOZA-DELICIAS", code="0071,04040,04040")
DAY = datetime(2027, 3, 14, 9, 30)


def ride(hour=9, minute=30, available=True, origin=MADRID, destination=ZARAGOZA, day=DAY):
    when = day.replace(hour=hour, minute=minute)
    return TrainRideRecord(origin=origin.name, destination=destination.name, departure_time=when,
                           arrival_time=when + timedelta(hours=1, minutes=20), duration=80,
                           price=25.0, available=available, train_type="AVE")


def search_ctx(**changes):
    ctx = {"origin": MADRID, "destination": ZARAGOZA, "departure_date": DAY, "exact_time": True}
    ctx.update(changes)
    return ctx


class FakeSearch:
    """Stands in for TrainSearch: returns whatever the test puts in `results`."""
    created = []

    def __init__(self, origin, destination, departure_date, return_date=None, operators=None):
        self.calls = 0
        self.complete = True
        self.day = departure_date
        self.operators = operators
        FakeSearch.created.append(self)

    def get_trainrides(self):
        self.calls += 1
        result = FakeSearch.results
        if callable(result):
            result = result(self)
        if isinstance(result, BaseException):
            raise result
        return list(result)


class FakeNotifier:
    def __init__(self):
        self.events = []

    async def found(self, alert, leg, trains, origin, destination, day):
        self.events.append(("found", alert.id, leg, [t.departure_time.hour for t in trains]))

    async def failing(self, alert):
        self.events.append(("failing", alert.id))

    async def no_such_trains(self, alert):
        self.events.append(("no_such_trains", alert.id))

    async def site_changed(self, alert):
        self.events.append(("site_changed", alert.id))

    async def unexpected(self, alert, error):
        self.events.append(("unexpected", alert.id))

    async def expired(self, alert):
        self.events.append(("expired", alert.id))


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.sqlite3"))
    yield database
    database.close()


@pytest.fixture
def setup(db):
    FakeSearch.created = []
    FakeSearch.results = [ride(available=False)]
    notifier = FakeNotifier()
    # The day before the trip: near trips are checked on every pass
    engine = AlertEngine(db, {"telegram": notifier}, search_factory=FakeSearch,
                         clock=lambda: DAY - timedelta(days=1))
    return db, engine, notifier


# ---------- Database ----------

def test_users_and_alerts_round_trip(db):
    user = db.telegram_user(111)
    assert db.telegram_user(111) == user  # same chat, same user
    alert_id = db.create_alert(user, search_ctx(max_price=40.0, operators=["RENFE"]))
    alert = db.get_alert(alert_id)
    assert alert.status == ACTIVE and alert.telegram_chat_id == 111
    assert alert.ctx["origin"] == MADRID and alert.ctx["departure_date"] == DAY
    assert alert.ctx["max_price"] == 40.0 and alert.ctx["operators"] == ["RENFE"]
    assert [a.id for a in db.active_alerts_of(user)] == [alert_id]

    db.set_status(alert_id, CANCELLED)
    assert db.active_alerts() == []
    assert db.last_alert_of(user).id == alert_id


def test_import_old_json_files(db, tmp_path):
    def saved(ctx):
        return {"origin": {"__station__": ctx["origin"].model_dump()},
                "destination": {"__station__": ctx["destination"].model_dump()},
                "departure_date": {"__datetime__": ctx["departure_date"].isoformat()}}
    running, last = tmp_path / "searches.json", tmp_path / "last_searches.json"
    running.write_text(json.dumps({"111": saved(search_ctx())}))
    last.write_text(json.dumps({"111": saved(search_ctx()), "222": saved(search_ctx())}))

    assert db.import_json_files(str(running), str(last)) == 1
    assert [a.telegram_chat_id for a in db.active_alerts()] == [111]
    assert db.last_alert_of(db.telegram_user(222)).status == FOUND  # kept for /repetir
    assert not running.exists() and (tmp_path / "searches.json.migrated").exists()
    assert db.import_json_files(str(running), str(last)) == 0  # only once


# ---------- Engine ----------

def test_alerts_for_the_same_trip_share_one_query(setup):
    db, engine, _ = setup
    for chat_id in (1, 2, 3):
        db.create_alert(db.telegram_user(chat_id), search_ctx())
    db.create_alert(db.telegram_user(4), search_ctx(departure_date=DAY + timedelta(days=1)))
    asyncio.run(engine.check_once())
    assert len(FakeSearch.created) == 2
    assert sorted(s.calls for s in FakeSearch.created) == [1, 1]


def test_found_seat_notifies_once_and_finishes(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx())
    asyncio.run(engine.check_once())
    assert notifier.events == [] and db.get_alert(alert_id).status == ACTIVE
    assert engine.status[alert_id].last_result == "sigue completo, sin plazas"

    FakeSearch.results = [ride(available=True)]
    asyncio.run(engine.check_once())
    assert notifier.events == [("found", alert_id, "ida", [9])]
    assert db.get_alert(alert_id).status == FOUND

    asyncio.run(engine.check_once())  # finished: no second alert
    assert len(notifier.events) == 1


def test_alert_kept_until_bought_tells_each_time_a_seat_frees(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx(until_bought=True))
    FakeSearch.results = [ride(available=True)]
    asyncio.run(engine.check_once())
    assert notifier.events == [("found", alert_id, "ida", [9])]
    assert db.get_alert(alert_id).status == ACTIVE  # goes on until the user bought it

    asyncio.run(engine.check_once())  # the same seat still there: no second notice
    assert len(notifier.events) == 1

    FakeSearch.results = [ride(available=False)]  # someone took it
    asyncio.run(engine.check_once())
    assert len(notifier.events) == 1 and db.get_alert(alert_id).ctx["departure_seen"] == []

    FakeSearch.results = [ride(available=True)]  # freed again: tell again
    asyncio.run(engine.check_once())
    assert notifier.events[-1] == ("found", alert_id, "ida", [9]) and len(notifier.events) == 2
    assert db.get_alert(alert_id).status == ACTIVE


def test_alert_kept_until_bought_tells_about_another_train(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx(
        until_bought=True, exact_time=False, times=["09:30", "12:00"]))
    FakeSearch.results = [ride(available=True), ride(hour=12, minute=0, available=False)]
    asyncio.run(engine.check_once())
    FakeSearch.results = [ride(available=True), ride(hour=12, minute=0, available=True)]
    asyncio.run(engine.check_once())
    assert notifier.events == [("found", alert_id, "ida", [9]), ("found", alert_id, "ida", [9, 12])]


def test_alert_kept_until_bought_ends_when_its_trains_left(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx(
        until_bought=True, exact_time=False, times=["09:30", "12:00"]))
    FakeSearch.results = [ride(available=False), ride(hour=12, minute=0, available=False)]
    engine.clock = lambda: DAY.replace(hour=11)  # the 9:30 left, the 12:00 is still to go
    asyncio.run(engine.check_once())
    assert db.get_alert(alert_id).status == ACTIVE
    engine.clock = lambda: DAY.replace(hour=12, minute=1)
    asyncio.run(engine.check_once())
    assert db.get_alert(alert_id).status == EXPIRED and notifier.events == []


def test_round_trip_waits_for_both_legs(setup):
    db, engine, notifier = setup
    back = DAY + timedelta(days=2, hours=8)
    alert_id = db.create_alert(db.telegram_user(1), search_ctx(return_date=back))
    FakeSearch.results = [ride(available=True),
                          ride(hour=17, minute=30, available=False, origin=ZARAGOZA,
                               destination=MADRID, day=back)]
    asyncio.run(engine.check_once())
    assert notifier.events == [("found", alert_id, "ida", [9])]
    alert = db.get_alert(alert_id)
    assert alert.status == ACTIVE and alert.ctx["departure_done"]

    FakeSearch.results = [ride(hour=17, minute=30, available=True, origin=ZARAGOZA,
                               destination=MADRID, day=back)]
    engine.clock = lambda: back - timedelta(days=1)  # the return is now near: checked each pass
    asyncio.run(engine.check_once())
    assert notifier.events[-1] == ("found", alert_id, "vuelta", [17])
    assert db.get_alert(alert_id).status == FOUND


def test_network_errors_retry_and_warn_after_ten(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx())
    FakeSearch.results = requests.ConnectionError("no internet")
    for _ in range(FAILURES_TO_WARN + 2):
        asyncio.run(engine.check_once())
    assert notifier.events == [("failing", alert_id)]
    assert db.get_alert(alert_id).status == ACTIVE


def test_no_matching_train_ends_the_alert(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx())
    FakeSearch.results = [ride(hour=11)]  # no 09:30 train that day
    asyncio.run(engine.check_once())
    assert notifier.events == [("no_such_trains", alert_id)]
    assert db.get_alert(alert_id).status == FAILED


def test_site_changed_ends_every_alert_of_the_query(setup):
    db, engine, notifier = setup
    ids = [db.create_alert(db.telegram_user(chat), search_ctx()) for chat in (1, 2)]
    FakeSearch.results = InvalidDWRToken()
    asyncio.run(engine.check_once())
    assert sorted(e[1] for e in notifier.events) == ids
    assert all(db.get_alert(i).status == FAILED for i in ids)


def test_expired_alerts_stop(setup):
    db, engine, notifier = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx(), channel="telegram",
                               expires_at=datetime.now() - timedelta(minutes=1))
    asyncio.run(engine.check_once())
    assert notifier.events == [("expired", alert_id)]
    assert db.get_alert(alert_id).status == EXPIRED
    assert FakeSearch.created == []


def test_cancelled_alert_is_not_checked(setup):
    db, engine, _ = setup
    alert_id = db.create_alert(db.telegram_user(1), search_ctx())
    engine.cancel(alert_id, CANCELLED)
    asyncio.run(engine.check_once())
    assert FakeSearch.created == []


def test_query_key_ignores_time_and_filters():
    early = search_ctx(max_price=10.0)
    late = search_ctx(departure_date=DAY.replace(hour=20), exact_time=False)
    assert query_key(early) == query_key(late)
    assert query_key(early) != query_key(search_ctx(operators=["RENFE"]))


# ---------- Web: Google users and notifications stored for the web app ----------

def test_google_users(db):
    user = db.google_user("google-sub-1", "a@example.com")
    assert db.google_user("google-sub-1", "a@example.com") == user
    db.google_user("google-sub-1", "b@example.com")
    assert db.user_email(user) == "b@example.com"
    assert db.google_user("google-sub-2") != user


def test_web_alert_found_goes_to_the_outbox(db):
    from engine import OutboxNotifier
    FakeSearch.created = []
    FakeSearch.results = [ride(available=True)]
    engine = AlertEngine(db, {"web": OutboxNotifier(db, "web")}, search_factory=FakeSearch)
    user = db.google_user("sub")
    alert_id = db.create_alert(user, search_ctx(operators=["RENFE"]), channel="web")
    asyncio.run(engine.check_once())

    pending = db.pending_notifications("web")
    assert len(pending) == 1
    note = pending[0]
    assert (note.user_id, note.alert_id, note.kind) == (user, alert_id, "found")
    assert note.payload["trains"][0]["departure"] == "2027-03-14T09:30"
    assert note.payload["links"]["renfe"].startswith("https://www.renfe.com/")
    assert "ouigo" not in note.payload["links"]
    assert db.notifications_of(user)[0].id == note.id

    db.mark_notification_sent(note.id)
    assert db.pending_notifications("web") == []
    assert db.notifications_of(user, after_id=note.id) == []


def test_alerts_of_newest_first(db):
    user = db.telegram_user(1)
    first = db.create_alert(user, search_ctx())
    second = db.create_alert(user, search_ctx())
    assert [a.id for a in db.alerts_of(user)] == [second, first]


def test_database_is_shared_between_processes(tmp_path):
    """The bot and the web API open the same file: what one writes, the other sees."""
    path = str(tmp_path / "shared.sqlite3")
    bot_side, web_side = Database(path), Database(path)
    alert_id = web_side.create_alert(web_side.google_user("sub"), search_ctx(), channel="web")
    assert [a.id for a in bot_side.active_alerts()] == [alert_id]
    bot_side.close()
    web_side.close()


# ---------- Far-away trips are checked less often ----------

def test_check_interval_by_days_left():
    today = DAY.date()
    assert check_interval_s(search_ctx(), today) == 0                              # today
    assert check_interval_s(search_ctx(), today - timedelta(days=1)) == 0          # tomorrow
    assert check_interval_s(search_ctx(), today - timedelta(days=2)) == 0          # day after
    assert check_interval_s(search_ctx(), today - timedelta(days=3)) == 5 * 60
    assert check_interval_s(search_ctx(), today - timedelta(days=29)) == 5 * 60
    assert check_interval_s(search_ctx(), today - timedelta(days=30)) == 15 * 60
    # Outward train already found: the return day is what counts
    back = search_ctx(departure_done=True, return_date=DAY + timedelta(days=40))
    assert check_interval_s(back, today) == 15 * 60


def test_far_away_trip_is_checked_every_fifteen_minutes(db):
    FakeSearch.created = []
    FakeSearch.results = [ride(available=False)]
    now = [DAY - timedelta(days=60)]
    engine = AlertEngine(db, {"telegram": FakeNotifier()}, search_factory=FakeSearch,
                         clock=lambda: now[0])
    db.create_alert(db.telegram_user(1), search_ctx())
    asyncio.run(engine.check_once())  # a new alert is checked at once
    for minutes in (1, 5, 14):
        now[0] = DAY - timedelta(days=60) + timedelta(minutes=minutes)
        asyncio.run(engine.check_once())
    assert FakeSearch.created[0].calls == 1
    now[0] = DAY - timedelta(days=60) + timedelta(minutes=15)
    asyncio.run(engine.check_once())
    assert FakeSearch.created[0].calls == 2


def test_a_failed_check_is_retried_on_the_next_pass(db):
    FakeSearch.created = []
    FakeSearch.results = requests.ConnectionError()
    now = [DAY - timedelta(days=60)]
    engine = AlertEngine(db, {"telegram": FakeNotifier()}, search_factory=FakeSearch,
                         clock=lambda: now[0])
    db.create_alert(db.telegram_user(1), search_ctx())
    asyncio.run(engine.check_once())
    FakeSearch.results = [ride(available=False)]
    now[0] += timedelta(minutes=1)
    asyncio.run(engine.check_once())
    assert FakeSearch.created[0].calls == 2


# ---------- Train history ----------

def test_history_only_stores_changes(db):
    seen = [("A", "B", DAY, "RENFE", "AVE", 25.0, False, True)]
    start = DAY - timedelta(days=10)
    assert db.record_trains(seen, start) == 1
    for minutes in range(1, 60):  # same state every minute: nothing new
        assert db.record_trains(seen, start + timedelta(minutes=minutes)) == 0
    assert db.record_trains([("A", "B", DAY, "RENFE", "AVE", 31.5, True, True)],
                            start + timedelta(hours=2)) == 1
    assert db.record_trains([("A", "B", DAY, "RENFE", "AVE", float("nan"), True, True)],
                            start + timedelta(hours=3)) == 1
    [train] = db.train_history("A", "B", DAY)
    assert [(s["price"], s["available"]) for s in train["states"]] == [
        (25.0, False), (31.5, True), (None, True)]
    size = db.history_size()
    assert size["trains"] == 1 and size["states"] == 3


def test_history_survives_a_restart(tmp_path):
    path = str(tmp_path / "h.sqlite3")
    seen = [("A", "B", DAY, "RENFE", "AVE", 25.0, True, True)]
    first = Database(path)
    first.record_trains(seen, DAY - timedelta(days=1))
    first.close()
    again = Database(path)
    assert again.record_trains(seen, DAY - timedelta(hours=20)) == 0
    again.close()


def test_last_seen_keeps_moving_after_a_restart(tmp_path):
    path = str(tmp_path / "h.sqlite3")
    seen = [("A", "B", DAY, "RENFE", "AVE", 25.0, True, True)]
    first = Database(path)
    first.record_trains(seen, DAY - timedelta(days=2))
    first.close()
    again = Database(path)  # nothing cached: the unchanged train must still be marked as seen
    later = DAY - timedelta(days=1)
    again.record_trains(seen, later)
    [(last_seen,)] = again._conn.execute("SELECT last_seen FROM seen_trains").fetchall()
    again.close()
    assert last_seen == later.isoformat(timespec="seconds")


def test_engine_records_both_legs_and_skips_stale_ouigo(setup):
    db, engine, _ = setup
    back = DAY + timedelta(days=2)
    ouigo = ride(hour=11).model_copy(update={"operator": "OUIGO", "train_type": "OUIGO"})
    FakeSearch.results = [ride(available=False), ouigo,
                          ride(hour=18, origin=ZARAGOZA, destination=MADRID, day=back,
                               available=False)]
    db.create_alert(db.telegram_user(1), search_ctx(return_date=back, exact_time=False,
                                                    max_price=1))
    asyncio.run(engine.check_once())
    outward = db.train_history(MADRID.code, ZARAGOZA.code, DAY)
    assert [t["operator"] for t in outward] == ["RENFE", "OUIGO"]
    assert len(db.train_history(ZARAGOZA.code, MADRID.code, back)) == 1

    # Ouigo couldn't be read: its old copy (marked full) mustn't look like a change
    FakeSearch.created[0].complete = False
    FakeSearch.results = [ride(available=False), ouigo.model_copy(update={"available": False})]
    engine._last_checked.clear()
    asyncio.run(engine.check_once())
    [_, ouigo_seen] = db.train_history(MADRID.code, ZARAGOZA.code, DAY)
    assert [s["available"] for s in ouigo_seen["states"]] == [True]


def test_watch_interval_by_days_left():
    assert watch_interval_s(0) == 2 * 3600
    assert watch_interval_s(10) == 6 * 3600
    assert watch_interval_s(60) == 24 * 3600


def test_route_watcher_fills_the_history_and_spaces_its_queries(db):
    FakeSearch.created = []
    back = ride(hour=18, origin=ZARAGOZA, destination=MADRID, available=False)
    now = [DAY - timedelta(days=3)]
    FakeSearch.results = [ride(day=DAY), back.model_copy(update={"departure_time": DAY.replace(hour=18)})]
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, probe_days=7,
                           pause_s=0, clock=lambda: now[0])
    # Renfe was seen selling 3 days ahead: today and the 10 days after it
    assert asyncio.run(watcher.check_once()) == 11
    assert len(db.train_history(MADRID.code, ZARAGOZA.code, DAY)) == 1
    assert len(db.train_history(ZARAGOZA.code, MADRID.code, DAY)) == 1
    now[0] += timedelta(hours=1)
    assert asyncio.run(watcher.check_once()) == 0
    now[0] += timedelta(hours=1)
    assert asyncio.run(watcher.check_once()) == 7  # only the days less than a week away


def selling_until(last_day, operator="RENFE"):
    """Fake results: one train a day, up to the last day this company sells."""
    def results(search):
        if search.day.date() > last_day.date() or operator not in search.operators:
            return []
        return [ride(day=search.day).model_copy(update={"operator": operator})]
    return results


def test_route_watcher_only_asks_as_far_as_the_company_sells(db):
    FakeSearch.created = []
    today = DAY.replace(hour=12)
    FakeSearch.results = selling_until(today + timedelta(days=50))
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, probe_days=7,
                           pause_s=0, clock=lambda: today)
    asyncio.run(watcher.check_once())
    asked = {s.day.date() for s in FakeSearch.created}
    assert max(asked) == (today + timedelta(days=57)).date()  # 7 days past the last on sale
    assert watcher.last_day_on_sale[(MADRID.code, ZARAGOZA.code, "RENFE")] == (
        today + timedelta(days=50)).date()
    # Ouigo has nothing here: it's only asked for the first week
    ouigo_days = {s.day.date() for s in FakeSearch.created if "OUIGO" in s.operators}
    assert max(ouigo_days) == (today + timedelta(days=6)).date()


def test_route_watcher_follows_new_dates_on_sale(db):
    FakeSearch.created = []
    now = [DAY.replace(hour=12)]
    FakeSearch.results = selling_until(now[0] + timedelta(days=20))
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, probe_days=7,
                           pause_s=0, clock=lambda: now[0])
    asyncio.run(watcher.check_once())
    # Next day the company opens two more months: the watcher follows them on the same pass
    now[0] += timedelta(days=1)
    FakeSearch.results = selling_until(now[0] + timedelta(days=80))
    FakeSearch.created = []
    asyncio.run(watcher.check_once())
    assert max(s.day.date() for s in FakeSearch.created) == (now[0] + timedelta(days=87)).date()


def test_route_watcher_never_goes_beyond_its_limit(db):
    FakeSearch.created = []
    today = DAY.replace(hour=12)
    FakeSearch.results = selling_until(today + timedelta(days=500))
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, max_days=30,
                           pause_s=0, clock=lambda: today)
    assert asyncio.run(watcher.check_once()) == 31


def test_route_watcher_skips_ouigo_where_it_has_no_trains(db):
    FakeSearch.created = []
    cadiz = StationRecord(name="CÁDIZ", code="0071,51405,51405")
    sevilla = StationRecord(name="SEVILLA-SANTA JUSTA", code="0071,51003,51003")
    FakeSearch.results = []
    watcher = RouteWatcher(db, [(cadiz, sevilla)], search_factory=FakeSearch, pause_s=0,
                           clock=lambda: DAY)
    asyncio.run(watcher.check_once())
    assert FakeSearch.created and all(s.operators == ("RENFE",) for s in FakeSearch.created)


def test_route_watcher_rests_after_failing_in_a_row(db):
    FakeSearch.created = []
    now = [DAY]
    FakeSearch.results = requests.ConnectionError()
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, probe_days=7,
                           pause_s=0, clock=lambda: now[0])
    assert asyncio.run(watcher.check_once()) == 3
    now[0] += timedelta(minutes=10)
    assert asyncio.run(watcher.check_once()) == 0  # resting
    # The website is back: the failed days are asked again, and then the rest
    now[0] += timedelta(minutes=25)
    FakeSearch.results = []
    FakeSearch.created = []
    assert asyncio.run(watcher.check_once()) == 7  # nothing on sale seen: the first week
    assert sorted(s.day.date() for s in FakeSearch.created) == [
        (DAY + timedelta(days=d)).date() for d in range(7)]


def test_history_keeps_train_numbers_fares_and_reasons(db):
    from db import TrainObservation
    seen = TrainObservation("A", "B", DAY, "RENFE", "AVLO", 9.0, True, True, ("05064",), "17000",
                            "03216", {"Básica": 9.0, "Elige": 20.35}, None, "8")
    assert db.record_trains([seen], DAY - timedelta(days=5)) == 1
    assert db.record_trains([seen], DAY - timedelta(days=5, minutes=-1)) == 0
    # The cheap fare sells out: same minimum price is gone, that's a change
    gone = seen._replace(price=20.35, fares={"Elige": 20.35})
    assert db.record_trains([gone], DAY - timedelta(days=4)) == 1
    [train] = db.train_history("A", "B", DAY)
    assert train["train_number"] == "05064" and train["from_station"] == "17000"
    assert [s["fares"] for s in train["states"]] == [{"Básica": 9.0, "Elige": 20.35}, {"Elige": 20.35}]
    assert train["states"][0]["reason"] == "8"


def test_old_history_tables_get_the_new_columns(tmp_path):
    import sqlite3
    path = str(tmp_path / "old.sqlite3")
    old = sqlite3.connect(path)
    old.executescript("""
        CREATE TABLE seen_trains (id INTEGER PRIMARY KEY, origin TEXT NOT NULL,
            destination TEXT NOT NULL, departure TEXT NOT NULL, operator TEXT NOT NULL,
            train_type TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            UNIQUE (origin, destination, departure, operator, train_type));
        CREATE TABLE train_states (train_id INTEGER NOT NULL, seen_at TEXT NOT NULL, price REAL,
            available INTEGER NOT NULL, on_sale INTEGER NOT NULL,
            PRIMARY KEY (train_id, seen_at)) WITHOUT ROWID;
        INSERT INTO seen_trains VALUES (1, 'A', 'B', '2027-03-14T09:30', 'RENFE', 'AVE', 'x', 'x');
        INSERT INTO train_states VALUES (1, '2027-03-01T10:00:00', 25.0, 1, 1);
    """)
    old.close()
    database = Database(path)
    [train] = database.train_history("A", "B", DAY)
    assert train["train_number"] is None and train["states"][0]["fares"] == {}
    database.close()


def test_train_number_at_a_time_comes_from_the_history(db):
    from db import TrainObservation
    seen = TrainObservation("A", "B", DAY, "RENFE", "AVE", 25.0, True, True, ("05064", "00299"))
    db.record_trains([seen], DAY - timedelta(days=1))
    assert db.train_number_at("A", "B", DAY) == "05064"
    assert db.train_number_at("A", "B", DAY + timedelta(hours=1)) is None


def test_route_watcher_asks_near_days_first_even_in_the_middle_of_far_ones(db):
    FakeSearch.created = []
    now = [DAY.replace(hour=12)]
    FakeSearch.results = selling_until(now[0] + timedelta(days=50))
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, probe_days=7,
                           pause_s=0, clock=lambda: now[0])

    # Time goes by while far days are asked: after two hours today is due again, and it goes
    # before the far days still waiting
    def slow(search):
        now[0] += timedelta(minutes=4)
        return selling_until(DAY.replace(hour=12) + timedelta(days=50))(search)
    FakeSearch.results = slow
    asyncio.run(watcher.check_once())
    asked = [s.day.date() for s in FakeSearch.created]
    first_far = asked.index((DAY + timedelta(days=40)).date())
    today_again = [i for i, d in enumerate(asked) if d == DAY.date()][1]
    assert today_again < first_far


def test_fast_routes_are_asked_every_half_hour_in_their_last_days(db):
    FakeSearch.created = []
    sevilla = StationRecord(name="SEVILLA-SANTA JUSTA", code="0071,51003,51003")
    now = [DAY.replace(hour=12)]
    FakeSearch.results = []
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA), (MADRID, sevilla)], search_factory=FakeSearch,
                           pause_s=0, clock=lambda: now[0], fast_routes=[(sevilla, MADRID)])
    asyncio.run(watcher.check_once())
    now[0] += timedelta(minutes=31)
    FakeSearch.created = []
    asyncio.run(watcher.check_once())
    # Only the fast route (given in the other direction), and only its first 3 days
    assert sorted((s.day.date() - DAY.date()).days for s in FakeSearch.created) == [0, 1, 2]


def test_route_watcher_goes_on_where_it_was_after_a_restart(db):
    FakeSearch.created = []
    today = DAY.replace(hour=12)
    FakeSearch.results = selling_until(today + timedelta(days=20))
    first = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, pause_s=0,
                         clock=lambda: today)
    asked = asyncio.run(first.check_once())
    assert asked > 20
    # A new watcher (the server restarted ten minutes later) has nothing to ask yet...
    later = today + timedelta(minutes=10)
    again = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, pause_s=0,
                         clock=lambda: later)
    assert asyncio.run(again.check_once()) == 0
    # ...and still knows how far Renfe sells
    assert again.last_day_on_sale[(MADRID.code, ZARAGOZA.code, "RENFE")] == (
        today + timedelta(days=20)).date()


class FakeAlerts:
    def __init__(self):
        self.legs, self.busy, self.failing = {}, False, False

    def leg_asked(self, origin, destination, day, operator):
        return self.legs.get((origin, destination, day, operator))

    def failing_recently(self, now):
        return self.failing


def test_route_watcher_skips_days_the_alerts_already_read(db):
    FakeSearch.created = []
    today = DAY.replace(hour=12)
    alerts = FakeAlerts()
    for op in ("RENFE", "OUIGO"):
        alerts.legs[(MADRID.code, ZARAGOZA.code, today.date(), op)] = today
        alerts.legs[(ZARAGOZA.code, MADRID.code, today.date(), op)] = today
        # Only one direction of tomorrow: the watcher still needs the other one
        alerts.legs[(MADRID.code, ZARAGOZA.code, (today + timedelta(days=1)).date(), op)] = today
    FakeSearch.results = []
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, pause_s=0,
                           clock=lambda: today, alerts=alerts)
    asyncio.run(watcher.check_once())
    asked = {s.day.date() for s in FakeSearch.created}
    assert today.date() not in asked and (today + timedelta(days=1)).date() in asked


def test_route_watcher_rests_when_the_alerts_are_failing(db):
    FakeSearch.created = []
    alerts = FakeAlerts()
    alerts.failing = True
    watcher = RouteWatcher(db, [(MADRID, ZARAGOZA)], search_factory=FakeSearch, pause_s=0,
                           clock=lambda: DAY, alerts=alerts)
    assert asyncio.run(watcher.check_once()) == 0
    assert watcher.resting_until is not None and not FakeSearch.created


def test_alert_engine_tells_which_legs_it_read_and_when_it_failed(setup):
    db, engine, _ = setup
    user = db.telegram_user(1)
    db.create_alert(user, search_ctx(return_date=DAY + timedelta(days=2), operators=["RENFE"],
                                     exact_time=False))
    asyncio.run(engine.check_once())
    now = DAY - timedelta(days=1)
    assert engine.leg_asked(MADRID.code, ZARAGOZA.code, DAY.date(), "RENFE") == now
    assert engine.leg_asked(ZARAGOZA.code, MADRID.code, (DAY + timedelta(days=2)).date(), "RENFE") == now
    assert engine.leg_asked(MADRID.code, ZARAGOZA.code, DAY.date(), "OUIGO") is None
    assert not engine.busy and not engine.failing_recently(now)
    db.create_alert(user, search_ctx(departure_date=DAY + timedelta(days=1)))
    FakeSearch.results = requests.ConnectionError()
    for _ in range(3):
        engine._last_checked.clear()
        asyncio.run(engine.check_once())
    assert engine.failing_recently(now)
