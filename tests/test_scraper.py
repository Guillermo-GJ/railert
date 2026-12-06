import pytest
from datetime import datetime
from unittest.mock import patch, MagicMock
from src.scraper import Scraper, extract_dwr_token, extract_train_list, create_search_id, create_session_script_id, tokenify
from models import StationRecord, TrainRideRecord
from errors import InvalidDWRToken, InvalidTrainRideFilter

@pytest.fixture
def scraper():
    origin = StationRecord(name="Madrid", code="MAD")
    destination = StationRecord(name="Barcelona", code="BCN")
    departure_date = datetime(2023, 12, 25)
    return Scraper(origin, destination, departure_date)

def test_create_search_id():
    search_id = create_search_id()
    assert len(search_id) == 5
    assert search_id.startswith("_")

def test_create_session_script_id():
    dwr_token = "test_token"
    session_script_id = create_session_script_id(dwr_token)
    assert session_script_id.startswith(dwr_token)

def test_tokenify():
    number = 123456
    token = tokenify(number)
    assert isinstance(token, str)

def test_extract_dwr_token():
    response_text = 'r.handleCallback("0","0","test_token")'
    token = extract_dwr_token(response_text)
    assert token == "test_token"

def test_extract_dwr_token_invalid():
    response_text = 'invalid response'
    with pytest.raises(InvalidDWRToken):
        extract_dwr_token(response_text)

def test_extract_train_list():
    response_text = 'r.handleCallback(0,0,{"listadoTrenes":[]});'
    train_list = extract_train_list(response_text)
    assert "listadoTrenes" in train_list

def test_invalid_return_date():
    origin = StationRecord(name="Madrid", code="MAD")
    destination = StationRecord(name="Barcelona", code="BCN")
    departure_date = datetime(2023, 12, 25)
    return_date = datetime(2023, 12, 24)
    with pytest.raises(InvalidTrainRideFilter):
        Scraper(origin, destination, departure_date, return_date)

@patch('src.scraper.requests.Session.post')
def test_do_search(mock_post, scraper):
    mock_post.return_value.ok = True
    scraper._do_search()
    assert mock_post.called

@patch('src.scraper.requests.Session.post')
def test_do_get_dwr_token(mock_post, scraper):
    mock_post.return_value.ok = True
    mock_post.return_value.text = 'r.handleCallback("0","0","test_token")'
    scraper._do_get_dwr_token()
    assert scraper.dwr_token == "test_token"

@patch('src.scraper.requests.Session.post')
def test_do_update_session_objects(mock_post, scraper):
    mock_post.return_value.ok = True
    scraper.dwr_token = "test_token"
    scraper.script_session_id = "test_script_session_id"
    scraper._do_update_session_objects()
    assert mock_post.called

@patch('src.scraper.requests.Session.post')
def test_do_get_train_list(mock_post, scraper):
    mock_post.return_value.ok = True
    mock_post.return_value.text = 'r.handleCallback(0,0,{"listadoTrenes":[]});'
    train_list = scraper._do_get_train_list()
    assert "listadoTrenes" in train_list

def test_change_datetime_hour():
    date = datetime(2023, 12, 25)
    hour = "14:30"
    new_date = Scraper._change_datetime_hour(hour, date)
    assert new_date.hour == 14
    assert new_date.minute == 30

def test_is_train_available():
    train = {
        "completo": False,
        "razonNoDisponible": "",
        "tarifaMinima": "10.00",
        "soloPlazaH": False
    }
    assert Scraper._is_train_available(train)

def test_is_train_not_available():
    train = {
        "completo": True,
        "razonNoDisponible": "1",
        "tarifaMinima": "10.00",
        "soloPlazaH": False
    }
    assert not Scraper._is_train_available(train)

def test_is_train_not_available_only_handicapped():
    train = {
        "completo": False,
        "razonNoDisponible": "1",
        "tarifaMinima": "20.25",
        "soloPlazaH": True
    }
    assert not Scraper._is_train_available(train)

def test_is_train_not_available_when_every_fare_is_wheelchair_only():
    # Seen on a real regional train: the train says soloPlazaH false, but its only fare
    # is wheelchair-only and those spaces are gone too; Renfe's website shows it as full
    train = {
        "completo": False,
        "razonNoDisponible": "8",
        "tarifaMinima": "16,65",
        "soloPlazaH": False,
        "plazaHDisponible": False,
        "tarifasDisponibles": [{"titulo": "Adulto ida", "soloPlazasH": True, "plazaH": False}],
    }
    assert not Scraper._is_train_available(train)

def test_is_train_available_when_some_fare_is_for_everyone():
    train = {
        "completo": False,
        "razonNoDisponible": "8",
        "tarifaMinima": "16,65",
        "soloPlazaH": False,
        "tarifasDisponibles": [{"titulo": "Adulto ida", "soloPlazasH": False, "plazaH": True}],
    }
    assert Scraper._is_train_available(train)

def test_get_transfer_stations_direct():
    train = {
        "tipoTrenDos": None,
        "trayectos": [
            {"descripcionEstacionOrigen": "MADRID", "descripcionEstacionDestino": "BARCELONA"}
        ],
    }
    assert Scraper._get_transfer_stations(train) == []

def test_get_transfer_stations_same_station():
    train = {
        "tipoTrenDos": "AVANT",
        "trayectos": [
            {"descripcionEstacionOrigen": "BARCELONA", "descripcionEstacionDestino": "CORDOBA"},
            {"descripcionEstacionOrigen": "CORDOBA", "descripcionEstacionDestino": "SEVILLA"},
        ],
    }
    assert Scraper._get_transfer_stations(train) == ["CORDOBA"]

def test_get_transfer_stations_station_change():
    train = {
        "tipoTrenDos": "MD",
        "trayectos": [
            {"descripcionEstacionOrigen": "BARCELONA", "descripcionEstacionDestino": "MADRID-PTA"},
            {"descripcionEstacionOrigen": "MADRID-CERC", "descripcionEstacionDestino": "SEVILLA"},
        ],
    }
    assert Scraper._get_transfer_stations(train) == ["MADRID-PTA → MADRID-CERC"]

def test_get_transfer_stations_without_legs():
    assert Scraper._get_transfer_stations({"tipoTrenDos": "MD"}) == ["N/A"]
    assert Scraper._get_transfer_stations({}) == []

def test_is_train_not_on_sale_yet():
    train = {"completo": False, "razonNoDisponible": "4", "tarifaMinima": None, "soloPlazaH": False}
    assert Scraper._is_train_not_on_sale_yet(train)
    assert not Scraper._is_train_available(train)

def test_sold_out_train_is_not_flagged_as_not_on_sale_yet():
    train = {"completo": True, "razonNoDisponible": "1", "tarifaMinima": None, "soloPlazaH": False}
    assert not Scraper._is_train_not_on_sale_yet(train)


def test_extra_details_of_a_renfe_train():
    train = {
        "codigoEstacionOrigen": "17000", "codigoEstacionDestino": "03216", "razonNoDisponible": "8",
        "trayectos": [{"cdgoTren": "5064"}, {"cdgoTren": "00299"}],
        "tarifasDisponibles": [{"titulo": "Básica", "precioTarifa": "9,0"},
                               {"titulo": "Elige", "precioTarifa": "20,35"},
                               {"titulo": "Rara", "precioTarifa": None}],
    }
    details = Scraper._extra_details(train)
    assert details["train_numbers"] == ["05064", "00299"]
    assert (details["from_station"], details["to_station"]) == ("17000", "03216")
    assert details["fares"] == {"Básica": 9.0, "Elige": 20.35}
    assert details["unavailable_reason"] == "8"
