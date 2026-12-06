"""Tests for the delay recorder, with fake Renfe feeds."""

from datetime import datetime, timedelta

import pytest

from db import Database, DelayObservation
from schedule import ALERTS, TimetableRecorder, parse_alerts, parse_timetable
from delays import (CERCANIAS_TRIP_UPDATES, GTFS_TRIP_UPDATES, LIVE_MAP, DelayRecorder,
                    parse_cercanias, parse_live_map, parse_trip_updates, train_number)

NOW = datetime(2027, 3, 14, 9, 0)

ALERT_FEED = {"entity": [{"id": "AVISO_1", "alert": {
    "activePeriod": [{"start": "1800000000", "end": "1800086400"}],
    "informedEntity": [{"stopId": "60000"}],
    "descriptionText": {"translation": [{"text": "Obras entre Madrid y Toledo", "language": "es"}]}}}]}

GTFS = {"entity": [
    {"tripUpdate": {"trip": {"tripId": "0029912027-03-14", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"delay": 300}, "stopId": "35105"}],
                    "delay": 300}},
    {"tripUpdate": {"trip": {"tripId": "1390812027-03-14", "scheduleRelationship": "CANCELED"}}},
    {"tripUpdate": {"trip": {"tripId": "bad"}}},
]}
LIVE = {"trenes": [
    {"codComercial": "299", "ultRetraso": "6", "codEstSig": "35200", "codProduct": 2,
     "codOrigen": "60000", "codDestino": "35105"},
    {"codComercial": "18775", "ultRetraso": "-1", "codEstSig": "51003"},
    {"codComercial": "", "ultRetraso": "3"},
]}


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "d.sqlite3"))
    yield database
    database.close()


def test_train_numbers_have_five_digits():
    assert train_number("299") == "00299"
    assert train_number(" 18775 ") == "18775"
    assert train_number("") is None and train_number("x1") is None


def test_parse_both_sources():
    gtfs = parse_trip_updates(GTFS)
    assert [(o.train, o.delay_s, o.stop, o.cancelled) for o in gtfs] == [
        ("00299", 300, "35105", False), ("13908", None, None, True)]
    live = parse_live_map(LIVE)
    assert [(o.train, o.delay_s, o.product) for o in live] == [("00299", 360, 2), ("18775", -60, None)]


def test_only_changes_are_stored_and_both_sources_share_the_run(db):
    seen = [DelayObservation("00299", "gtfs", 300, "35105")]
    assert db.record_delays(seen, NOW) == 1
    assert db.record_delays(seen, NOW + timedelta(minutes=1)) == 0
    assert db.record_delays([DelayObservation("00299", "mapa", 360, "35200", product=2,
                                              origin="60000")], NOW + timedelta(minutes=2)) == 1
    assert db.record_delays([DelayObservation("00299", "gtfs", 900, "35200")],
                            NOW + timedelta(minutes=10)) == 1
    [run] = db.delays_of("00299")
    assert run["day"] == "2027-03-14" and run["product"] == 2 and run["origin"] == "60000"
    assert run["max_delay_s"] == 900 and run["last_delay_s"] == 900
    assert [c["delay_s"] for c in run["changes"]] == [300, 360, 900]


def test_a_run_past_midnight_keeps_its_day_and_next_day_is_a_new_run(db):
    late = NOW.replace(hour=23, minute=50)
    db.record_delays([DelayObservation("00299", "gtfs", 0)], late)
    db.record_delays([DelayObservation("00299", "gtfs", 120)], late + timedelta(minutes=20))
    db.record_delays([DelayObservation("00299", "gtfs", 0)], late + timedelta(hours=20))
    runs = db.delays_of("00299")
    assert [r["day"] for r in runs] == ["2027-03-15", "2027-03-14"]
    assert runs[1]["max_delay_s"] == 120


def test_cancellations_are_kept(db):
    db.record_delays(parse_trip_updates(GTFS), NOW)
    [run] = db.delays_of("13908")
    assert run["cancelled"] is True


def test_recorder_goes_on_when_a_source_fails(db):
    def fetcher(url):
        if url == GTFS_TRIP_UPDATES:
            raise OSError("sin internet")
        if url == ALERTS:
            return ALERT_FEED
        assert url == LIVE_MAP
        return LIVE
    recorder = DelayRecorder(db, fetcher=fetcher, clock=lambda: NOW)
    assert recorder.check_once() == 2
    assert db.delay_size() == {"runs": 2, "changes": 2, "planned": 0, "alerts": 1}


def test_a_train_listed_twice_by_one_source_is_not_a_change_every_minute(db):
    twice = [DelayObservation("00299", "gtfs", 300), DelayObservation("00299", "gtfs", 0)]
    assert db.record_delays(twice, NOW) == 1
    assert db.record_delays(twice, NOW + timedelta(minutes=1)) == 0
    assert db.delays_of("00299")[0]["last_delay_s"] == 300


def timetable_zip() -> bytes:
    """A tiny GTFS like Renfe's, with its padded lines."""
    import io, zipfile
    pad = " " * 20
    files = {
        "calendar.txt": ["service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,"
                         "start_date,end_date",
                         "S1,1,1,1,1,1,1,1,20270314,20270320",   # every day
                         "S2,0,0,0,0,0,0,0,20270314,20270320"],  # only by exception
        "calendar_dates.txt": ["service_id,date,exception_type",
                               "S1,20270315,2", "S2,20270316,1"],
        "routes.txt": ["route_id,agency_id,route_short_name", "R1,1071,AVE"],
        "trips.txt": ["route_id,service_id,trip_id,trip_short_name",
                      "R1,S1,0029912027-03-14,00299", "R1,S2,0510012027-03-16,05100"],
        "stop_times.txt": ["trip_id,arrival_time,departure_time,stop_id,stop_sequence",
                           "0029912027-03-14,9:10:00,9:10:00,60000,01",
                           "0029912027-03-14,11:05:00,11:05:00,03216,02",
                           "0510012027-03-16,23:30:00,23:30:00,17000,01",
                           "0510012027-03-16,25:10:00,25:10:00,71801,02"],
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, lines in files.items():
            z.writestr(name, "\n".join(line + pad for line in lines) + "\n")
    return out.getvalue()


def test_timetable_runs_follow_the_calendar_and_its_exceptions():
    timetable = parse_timetable(timetable_zip(), NOW.date(), days=4)
    assert sorted(timetable["runs"]) == [
        ("2027-03-14", "0029912027-03-14"), ("2027-03-16", "0029912027-03-14"),
        ("2027-03-16", "0510012027-03-16"), ("2027-03-17", "0029912027-03-14")]
    trip = timetable["trips"]["0029912027-03-14"]
    assert trip["train"] == "00299" and trip["product"] == "AVE"
    assert [s[1] for s in trip["stops"]] == ["60000", "03216"]


def test_timetable_is_stored_once_per_trip_and_run(db):
    recorder = TimetableRecorder(db, downloader=lambda url: timetable_zip(), clock=lambda: NOW)
    assert recorder.check_once() == 7  # a week: 00299 every day but the 15th, plus 05100
    assert recorder.check_once() == 0
    [late] = [r for r in db.planned_runs("2027-03-16") if r["train"] == "05100"]
    assert (late["origin"], late["destination"], late["arrival"]) == ("17000", "71801", "25:10:00")


def test_renfe_alerts_are_added_once(db):
    alerts = parse_alerts(ALERT_FEED)
    assert alerts[0]["text"] == "Obras entre Madrid y Toledo" and alerts[0]["start"] == "1800000000"
    assert db.record_renfe_alerts(alerts, NOW) == 1
    assert db.record_renfe_alerts(alerts, NOW + timedelta(minutes=20)) == 0


def test_recorder_keeps_where_each_train_is_now(db):
    live = {"trenes": [{"codComercial": "299", "ultRetraso": "4", "codEstSig": "35200",
                        "codEstAnt": "60000", "latitud": 40.1, "longitud": -3.2}]}
    feeds = {GTFS_TRIP_UPDATES: GTFS, LIVE_MAP: live, ALERTS: ALERT_FEED}
    recorder = DelayRecorder(db, fetcher=feeds.__getitem__, clock=lambda: NOW)
    recorder.check_once()
    now = recorder.live["00299"]
    assert (now.lat, now.lon, now.previous_stop, now.stop, now.delay_s) == (40.1, -3.2, "60000", "35200", 240)
    assert recorder.live_at == NOW and recorder.cancelled == {"13908"}


def test_train_on_a_day_joins_timetable_delays_and_prices(db):
    from db import TrainObservation
    TimetableRecorder(db, downloader=lambda url: timetable_zip(), clock=lambda: NOW).check_once()
    db.record_delays([DelayObservation("00299", "gtfs", 420)], NOW)
    db.record_trains([TrainObservation("60000", "03216", NOW.replace(hour=9, minute=10), "RENFE",
                                       "AVE", 25.0, True, True, ("00299",), "60000", "03216",
                                       {"Básico": 25.0}, None, "")], NOW)
    info = db.train_on("00299", "2027-03-14")
    assert info["product"] == "AVE" and [s["stop"] for s in info["stops"]] == ["60000", "03216"]
    assert info["delay_s"] == 420 and info["cancelled"] is False
    assert info["fares"] == {"Básico": 25.0} and info["available"] is True
    assert db.train_on("00299", "2027-03-15") is None  # not planned that day


CERCANIAS = {"entity": [
    {"tripUpdate": {"trip": {"tripId": "3139D23434T1", "scheduleRelationship": "SCHEDULED"},
                    "stopTimeUpdate": [{"arrival": {"delay": 120}, "stopId": "51407"}],
                    "delay": 120}},
    {"tripUpdate": {"trip": {"tripId": "3139D23207C1", "scheduleRelationship": "CANCELED"}}},
    {"tripUpdate": {"trip": {"tripId": "1039D23534C5"}, "delay": 60}},  # Madrid: not watched
    {"tripUpdate": {"trip": {"tripId": "bad"}}},
]}


def test_parse_cercanias_keeps_only_the_watched_networks():
    rows = parse_cercanias(CERCANIAS, ["31"])
    assert [(r.train, r.line, r.delay_s, r.stop, r.cancelled) for r in rows] == [
        ("3139D23434T1", "T1", 120, "51407", False), ("3139D23207C1", "C1", None, None, True)]


def test_recorder_reads_cercanias_only_when_asked(db):
    feeds = {GTFS_TRIP_UPDATES: {}, LIVE_MAP: {}, ALERTS: {}, CERCANIAS_TRIP_UPDATES: CERCANIAS}
    asked = []

    def fetcher(url):
        asked.append(url)
        return feeds[url]

    DelayRecorder(db, fetcher=fetcher, clock=lambda: NOW).check_once()
    assert CERCANIAS_TRIP_UPDATES not in asked
    assert DelayRecorder(db, fetcher=fetcher, clock=lambda: NOW, networks=["31"]).check_once() == 2
    row = db._conn.execute("SELECT line, day FROM delay_trains WHERE train = '3139D23434T1'").fetchone()
    assert tuple(row) == ("T1", "2027-03-14")


def test_price_history_per_stretch(db):
    from db import TrainObservation
    seen = TrainObservation("A", "B", datetime(2027, 3, 20, 9, 30), "RENFE", "AVE", 30.0, True,
                            True, ("02135",), "51405", "60000", {}, None, None)
    db.record_trains([seen], NOW)
    db.record_trains([seen._replace(price=45.0)], NOW + timedelta(days=1))
    db.record_trains([seen._replace(price=45.0, available=False)], NOW + timedelta(days=2))
    short = seen._replace(destination="C", to_station="51003", price=12.0)
    db.record_trains([short], NOW)
    [main, other] = db.price_history("02135", "2027-03-20")
    assert (main["from"], main["to"]) == ("51405", "60000")
    assert [(p["price"], p["available"]) for p in main["points"]] == [
        (30.0, True), (45.0, True), (45.0, False)]
    assert main["until"] >= main["points"][-1]["at"]
    assert other["to"] == "51003" and len(other["points"]) == 1
    assert db.price_history("99999", "2027-03-20") == []
