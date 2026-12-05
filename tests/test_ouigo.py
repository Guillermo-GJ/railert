"""Tests for the Ouigo trains, the Iryo link and the combined Renfe + Ouigo search."""

import json
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

import ouigo
from errors import InvalidTrainRideFilter, OuigoBlocked
from models import StationRecord, TrainRideFilter, TrainRideRecord
from storage import load_json, STATIONS_PATH
from trains import TrainSearch, filter_rides, iryo_link

FIXTURE = Path(__file__).parent / "fixtures" / "ouigo_search.json"  # Madrid -> Valencia, 04/12/2026

MADRID = StationRecord(name="MADRID (TODAS)", code="0071,MADRI,null")
ATOCHA = StationRecord(name="MADRID PTA. ATOCHA - ALMUDENA GRANDES", code="0071,60000,00600")
CHAMARTIN = StationRecord(name="MADRID-CHAMARTÍN-CLARA CAMPOAMOR", code="0071,17000,17000")
VALENCIA = StationRecord(name="VALENCIA JOAQUÍN SOROLLA", code="0071,03216,03216")
MALAGA = StationRecord(name="MÁLAGA MARÍA ZAMBRANO", code="0071,54413,54413")
BADAJOZ = StationRecord(name="BADAJOZ", code="0071,37606,37606")


def renfe_ride(**changes) -> TrainRideRecord:
    values = dict(origin=MADRID.name, destination=VALENCIA.name,
                  departure_time=datetime(2026, 12, 4, 8, 0), arrival_time=datetime(2026, 12, 4, 10, 0),
                  duration=120, price=30.0, available=False, train_type="AVE")
    values.update(changes)
    return TrainRideRecord(**values)


def test_ouigo_codes():
    assert ouigo.ouigo_code(MADRID) == "MT1"
    assert ouigo.ouigo_code(ATOCHA) == "7160000"
    assert ouigo.ouigo_code(VALENCIA) == "7103216"
    assert ouigo.ouigo_code(StationRecord(name="VALENCIA (TODAS)", code="0071,VALEN,null")) == "7103216"
    assert ouigo.ouigo_code(BADAJOZ) is None


def test_every_ouigo_station_exists_in_renfe_stations():
    renfe_ids = {s["cdgoEstacion"] for s in load_json(STATIONS_PATH).values()}
    assert set(ouigo.STATIONS) <= renfe_ids
    assert set(ouigo.GROUP_CODES) <= renfe_ids


def test_serves_route():
    assert ouigo.serves_route(MADRID, VALENCIA)
    assert not ouigo.serves_route(MADRID, BADAJOZ)
    assert not ouigo.serves_route(VALENCIA, StationRecord(name="VALENCIA (TODAS)",
                                                          code="0071,VALEN,null"))


def test_search_link():
    link = ouigo.search_link(MADRID, VALENCIA, datetime(2026, 12, 15))
    assert "origin=MT1" in link and "destination=7103216" in link
    assert "outboundDate=2026-12-15" in link


def test_parse_search_fixture():
    rides = ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)
    assert len(rides) == 5
    first = rides[0]
    assert first.operator == "OUIGO" and first.train_type == "OUIGO"
    # Named with the user's Renfe stations so the same filter works
    assert first.origin == MADRID.name and first.destination == VALENCIA.name
    assert first.departure_time == datetime(2026, 12, 4, 7, 15)
    assert first.departure_time.tzinfo is None
    assert first.duration == 114
    assert first.price == 17.0  # cheapest fare (Esencial)
    assert first.available
    assert first.is_direct
    # Extra details for the train history
    assert first.train_numbers == ["06472"]
    assert (first.from_station, first.to_station) == ("17000", "03216")
    assert first.fares == {"Ouigo FULL": 34.0, "OUIGO Plus": 23.0, "OUIGO Esencial": 17.0}


def test_parse_search_full_train_and_station_filter():
    data = json.loads(FIXTURE.read_text())
    data["outbound"][0]["full"] = True
    rides = ouigo.parse_search(data, MADRID, VALENCIA)
    assert not rides[0].available

    # The fixture's trains leave from Chamartín: asking for Atocha only must skip them
    assert ouigo.parse_search(data, ATOCHA, VALENCIA) == []
    assert len(ouigo.parse_search(data, CHAMARTIN, VALENCIA)) == 5


def test_filter_works_with_ouigo_rides():
    rides = ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)
    wanted = TrainRideFilter(origin=MADRID.name, destination=VALENCIA.name,
                             departure_date=datetime(2026, 12, 4, 7, 15), exact_time=True)
    found = wanted.filter_rides(rides + [renfe_ride()])
    assert [r.departure_time.hour for r in found] == [7]


def done(body: str) -> Future:
    future: Future = Future()
    future.set_result(body)
    return future


@pytest.fixture
def worker():
    """Fake browser: never opens a real one in tests."""
    ouigo._cache.clear()
    with patch("ouigo._worker.submit", side_effect=lambda url: done('{"outbound": []}')) as submit:
        yield submit
    ouigo._cache.clear()


def test_fetch_search_reuses_recent_result(worker):
    ouigo.fetch_search("MT1", "7103216", datetime(2026, 12, 4))
    ouigo.fetch_search("MT1", "7103216", datetime(2026, 12, 4))
    assert worker.call_count == 1


def test_fetch_search_waits_for_the_same_trip_in_flight():
    ouigo._cache.clear()
    pending: Future = Future()
    with patch("ouigo._worker.submit", return_value=pending) as submit:
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            ouigo.fetch_search("MT1", "7103216", datetime(2026, 12, 4)))) for _ in range(3)]
        for t in threads:
            t.start()
        time.sleep(0.2)
        pending.set_result('{"outbound": []}')
        for t in threads:
            t.join(timeout=5)
    assert submit.call_count == 1
    assert results == ['{"outbound": []}'] * 3
    ouigo._cache.clear()


def test_ouigo_scraper_queries_both_directions(worker):
    ouigo.OuigoScraper(MADRID, VALENCIA, datetime(2026, 12, 4),
                       datetime(2026, 12, 6)).get_trainrides()
    urls = [call.args[0] for call in worker.call_args_list]
    assert any("origin=MT1" in u and "2026-12-04" in u for u in urls)
    assert any("origin=7103216" in u and "2026-12-06" in u for u in urls)


@patch("trains.Scraper")
def test_train_search_merges_renfe_and_ouigo(renfe):
    renfe.return_value.get_trainrides.return_value = [renfe_ride()]
    with patch("ouigo.OuigoScraper.get_trainrides",
               return_value=ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)):
        search = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4))
        rides = search.get_trainrides()
    assert {r.operator for r in rides} == {"RENFE", "OUIGO"}
    assert rides == sorted(rides, key=lambda r: r.departure_time)


@patch("trains.Scraper")
def test_train_search_keeps_renfe_if_ouigo_fails(renfe):
    renfe.return_value.get_trainrides.return_value = [renfe_ride()]
    with patch("ouigo.OuigoScraper.get_trainrides", side_effect=OuigoBlocked("HTTP 403")):
        search = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4))
        rides = search.get_trainrides()
    assert [r.operator for r in rides] == ["RENFE"]
    assert search.ouigo_error == "HTTP 403"
    assert not search.complete


@patch("trains.Scraper")
def test_train_search_old_ouigo_trains_never_alert(renfe):
    """After a good check, a failed one keeps Ouigo's trains as not available."""
    renfe.return_value.get_trainrides.return_value = []
    fixture_rides = ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)
    with patch("ouigo.OuigoScraper.get_trainrides",
               side_effect=[fixture_rides, OuigoBlocked("HTTP 403")]):
        search = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4))
        assert any(r.available for r in search.get_trainrides())
        assert search.complete
        stale = search.get_trainrides()
    assert len(stale) == len(fixture_rides)
    assert not any(r.available for r in stale)
    assert not search.complete


@patch("trains.Scraper")
def test_train_search_doesnt_wait_for_slow_ouigo(renfe):
    renfe.return_value.get_trainrides.return_value = [renfe_ride()]
    release = threading.Event()

    def slow():
        release.wait(5)
        return ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)

    with patch("trains.OUIGO_WAIT_S", 0.1), patch("ouigo.OuigoScraper.get_trainrides",
                                                  side_effect=slow) as ouigo_load:
        search = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4))
        started = time.monotonic()
        rides = search.get_trainrides()
        assert time.monotonic() - started < 2
        assert [r.operator for r in rides] == ["RENFE"] and not search.complete
        release.set()
        time.sleep(0.2)
        rides = search.get_trainrides()  # the same load, now finished: no new one
    assert {r.operator for r in rides} == {"RENFE", "OUIGO"} and search.complete
    assert ouigo_load.call_count == 1


def test_bot_waits_instead_of_dropping_search_when_ouigo_missing():
    wanted = TrainRideFilter(origin=MADRID.name, destination=VALENCIA.name,
                             departure_date=datetime(2026, 12, 4, 7, 15), exact_time=True)

    class Search:
        complete = False
    assert filter_rides(wanted, [renfe_ride()], Search()) == []
    Search.complete = True
    with pytest.raises(InvalidTrainRideFilter):
        filter_rides(wanted, [renfe_ride()], Search())


@patch("trains.Scraper")
def test_train_search_skips_ouigo_off_its_network(renfe):
    renfe.return_value.get_trainrides.return_value = []
    search = TrainSearch(MADRID, BADAJOZ, datetime(2026, 12, 4))
    assert search.ouigo is None


def test_iryo_link():
    link = iryo_link(MADRID, VALENCIA, datetime(2026, 12, 15))
    assert link is not None and link.startswith("https://iryo.eu/es/booking/travels?")
    assert "X0000" in link and "03216" in link and "2026-12-15" in link
    assert iryo_link(MADRID, BADAJOZ, datetime(2026, 12, 15)) is None
    assert iryo_link(MALAGA, ATOCHA, datetime(2026, 12, 15)) is not None


@patch("trains.Scraper")
def test_train_search_only_the_chosen_companies(renfe):
    renfe.return_value.get_trainrides.return_value = [renfe_ride()]
    only_renfe = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4), operators=["RENFE"])
    assert only_renfe.ouigo is None and only_renfe.renfe is not None

    with patch("ouigo.OuigoScraper.get_trainrides",
               return_value=ouigo.parse_search(FIXTURE.read_text(), MADRID, VALENCIA)):
        only_ouigo = TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4), operators=["OUIGO"])
        rides = only_ouigo.get_trainrides()
    assert only_ouigo.renfe is None
    assert {r.operator for r in rides} == {"OUIGO"}

    # Old saved searches have no choice: watch everything
    assert TrainSearch(MADRID, VALENCIA, datetime(2026, 12, 4)).ouigo is not None


def test_warm_up_opens_the_browser_without_a_search():
    with patch("ouigo._worker.submit") as submit:
        ouigo.warm_up()
    submit.assert_called_once_with(None)
