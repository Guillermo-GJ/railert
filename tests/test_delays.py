"""Tests for the delay recorder, with fake Renfe feeds."""

from datetime import datetime, timedelta

import pytest

from db import Database, DelayObservation
from delays import (GTFS_TRIP_UPDATES, LIVE_MAP, DelayRecorder, parse_live_map,
                    parse_trip_updates, train_number)

NOW = datetime(2027, 3, 14, 9, 0)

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
        assert url == LIVE_MAP
        return LIVE
    recorder = DelayRecorder(db, fetcher=fetcher, clock=lambda: NOW)
    assert recorder.check_once() == 2
    assert db.delay_size() == {"runs": 2, "changes": 2}


def test_a_train_listed_twice_by_one_source_is_not_a_change_every_minute(db):
    twice = [DelayObservation("00299", "gtfs", 300), DelayObservation("00299", "gtfs", 0)]
    assert db.record_delays(twice, NOW) == 1
    assert db.record_delays(twice, NOW + timedelta(minutes=1)) == 0
    assert db.delays_of("00299")[0]["last_delay_s"] == 300
