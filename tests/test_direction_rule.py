import json
import sqlite3
from datetime import datetime, timezone

import pytest

from app.transit.journey_service import IdRegistry, JourneyService, route_gets_closer


NOW = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(("distances", "origin_index", "expected"), [
    ([500.0, 700.0, 900.0], 0, False),  # Continues farther from the destination.
    ([1200.0, 700.0, 0.0], 0, True),  # Reaches the destination.
    ([0.0, 700.0, 1200.0], 0, False),  # Reversing the order reverses progress.
    ([1000.0, 1400.0, 800.0], 0, True),  # A loop turns back and gets closer.
    ([1000.0, 900.0, 851.0], 0, False),  # Only 149 m closer: below tolerance.
    ([None, 500.0], 0, None),
    ([500.0], 0, None),
    ([500.0], -1, None),
    ([500.0], 1, None),
])
def test_route_gets_closer(distances, origin_index, expected):
    assert route_gets_closer(distances, origin_index) is expected


def _make_transfer_network(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE routes(route_id TEXT PRIMARY KEY, short_name TEXT NOT NULL, long_name TEXT NOT NULL);
        CREATE TABLE stops(stop_id TEXT PRIMARY KEY, name TEXT NOT NULL, lat REAL, lon REAL);
        CREATE TABLE trips(trip_id TEXT PRIMARY KEY, route_id TEXT NOT NULL, service_id TEXT NOT NULL,
            direction_id TEXT, shape_id TEXT);
        CREATE TABLE stop_times(trip_id TEXT NOT NULL, stop_id TEXT NOT NULL, seq INTEGER NOT NULL,
            arrival TEXT, departure TEXT, PRIMARY KEY(trip_id,seq));
        CREATE TABLE service_calendar(service_id TEXT PRIMARY KEY, monday INTEGER,tuesday INTEGER,wednesday INTEGER,
            thursday INTEGER,friday INTEGER,saturday INTEGER,sunday INTEGER,start_date TEXT,end_date TEXT);

        INSERT INTO routes VALUES('route-east','ED44','Willow Point to Juniper Gate');
        INSERT INTO routes VALUES('route-west-connector','W18','Juniper Gate to Cedar Quay');
        INSERT INTO routes VALUES('route-east-connector','E27','Juniper Gate to Maple Terminal');
        INSERT INTO stops VALUES('willow','Willow Point',12.0,77.0000);
        INSERT INTO stops VALUES('birch','Birch Junction',12.0,77.0100);
        INSERT INTO stops VALUES('juniper','Juniper Gate',12.0,77.0200);
        INSERT INTO stops VALUES('cedar','Cedar Quay',12.0,76.9800);
        INSERT INTO stops VALUES('maple','Maple Terminal',12.0,77.0500);
        INSERT INTO service_calendar VALUES('daily',1,1,1,1,1,1,1,'20200101','20301231');

        INSERT INTO trips VALUES('east-trip','route-east','daily','0',NULL);
        INSERT INTO stop_times VALUES('east-trip','willow',1,'18:00:00','18:00:00');
        INSERT INTO stop_times VALUES('east-trip','birch',2,'18:10:00','18:10:00');
        INSERT INTO stop_times VALUES('east-trip','juniper',3,'18:20:00','18:20:00');

        INSERT INTO trips VALUES('west-trip','route-west-connector','daily','0',NULL);
        INSERT INTO stop_times VALUES('west-trip','juniper',1,'19:00:00','19:00:00');
        INSERT INTO stop_times VALUES('west-trip','cedar',2,'19:20:00','19:20:00');

        INSERT INTO trips VALUES('east-connector-trip','route-east-connector','daily','0',NULL);
        INSERT INTO stop_times VALUES('east-connector-trip','juniper',1,'19:00:00','19:00:00');
        INSERT INTO stop_times VALUES('east-connector-trip','maple',2,'19:20:00','19:20:00');
        """)
    mapping_path=path.with_name("direction-rule-ids.json")
    mapping_path.write_text(json.dumps({"sources":{},"routes":{},"stops":{},"trips":{}}))
    return mapping_path


def _live_eta_for_eastbound_bus(sequence=None):
    sequence = sequence or ["willow", "birch", "juniper"]
    return {
        "route_id": "route-east",
        "live_route_id": "live-route-east",
        "route_name": "ED44",
        "stop_id": "willow",
        "vehicle_id": "BUS-ED44-01",
        "registration": "KA00ED0044",
        "eta_value": 2,
        "eta_unit": "minutes",
        "age_seconds": 5,
        "verification_level": "route_level",
        "direction_status": "headsign_matched_gtfs",
        "route_mapping": {
            "confidence": "VERIFIED",
            "local_route_id": "route-east",
            "live_route_id": "live-route-east",
            "live_origin_stop_id": "willow",
            "stop_sequence": [{"local_stop_id": stop_id, "live_stop_id": None} for stop_id in sequence],
        },
    }


def _continuations(service, destination, moving_away):
    options = service._live_first_bus_continuations(
        service.planner._resolve_stop_group("Willow Point"), destination,
        {"buses": []}, NOW, route_eta_arrivals=[_live_eta_for_eastbound_bus()],
        max_transfers=1, max_transfer_wait_seconds=1800, max_walk_m=300,
        live_matching_status=moving_away,
    )
    return options


def test_eastbound_live_bus_cannot_ride_away_then_transfer_back_west(tmp_path):
    mapping = _make_transfer_network(tmp_path / "bmtc.sqlite")
    service = JourneyService(str(tmp_path / "bmtc.sqlite"), IdRegistry(mapping), now_fn=lambda: NOW)
    moving_away = {}

    options = _continuations(service, "Cedar Quay", moving_away)

    assert options == []
    assert moving_away["moving_away"] == ["BUS-ED44-01"]


def test_search_marks_unconnected_verified_vehicle_away_when_it_was_filtered(tmp_path, monkeypatch):
    mapping = _make_transfer_network(tmp_path / "bmtc.sqlite")
    class Departures:
        request_budget = None

    service = JourneyService(str(tmp_path / "bmtc.sqlite"), IdRegistry(mapping),
        live_enabled=True, reclaim_departures_client=Departures(), now_fn=lambda: NOW)
    arrival = _live_eta_for_eastbound_bus()
    arrival["towards"] = "Juniper Gate"
    monkeypatch.setattr(service, "arrivals_at", lambda _stop: {"status": "available", "arrivals": [arrival]})

    result = service.search("Willow Point", "Cedar Quay", include_transfers=False, max_transfers=1)

    check = result["live_stop_board"]["arrivals"][0]["journey_check"]
    assert check["status"] == "no_feasible_journey"
    assert check["reject_reason"] == "away_from_destination"
    assert check["direction_relation"] == "away_from_destination"


def test_eastbound_live_bus_can_transfer_toward_eastern_destination(tmp_path):
    mapping = _make_transfer_network(tmp_path / "bmtc.sqlite")
    service = JourneyService(str(tmp_path / "bmtc.sqlite"), IdRegistry(mapping), now_fn=lambda: NOW)
    moving_away = {}

    options = _continuations(service, "Maple Terminal", moving_away)

    assert len(options) == 1
    assert options[0]["classification"] == "route_level_live"
    assert options[0]["live_first_leg"]["route_id"] == "route-east"
    assert options[0]["legs"][1]["route_id"] == "route-east-connector"
    assert moving_away.get("moving_away", []) == []


def test_destination_before_boarding_marks_live_bus_away_in_journey_check(tmp_path, monkeypatch):
    mapping = _make_transfer_network(tmp_path / "bmtc.sqlite")
    class Departures:
        request_budget = None

    service = JourneyService(str(tmp_path / "bmtc.sqlite"), IdRegistry(mapping),
        live_enabled=True, reclaim_departures_client=Departures(), now_fn=lambda: NOW)
    arrival = _live_eta_for_eastbound_bus(["cedar", "willow", "birch", "juniper"])
    monkeypatch.setattr(service, "arrivals_at", lambda _stop: {"status": "available", "arrivals": [arrival]})

    result = service.search("Willow Point", "Cedar Quay", include_transfers=False, max_transfers=1)

    check = result["live_stop_board"]["arrivals"][0]["journey_check"]
    assert check["reject_reason"] == "away_from_destination"
    assert check["direction_relation"] == "away_from_destination"


def test_downstream_destination_without_feasible_journey_is_not_marked_away(tmp_path, monkeypatch):
    mapping = _make_transfer_network(tmp_path / "bmtc.sqlite")
    class Departures:
        request_budget = None

    service = JourneyService(str(tmp_path / "bmtc.sqlite"), IdRegistry(mapping),
        live_enabled=True, reclaim_departures_client=Departures(), now_fn=lambda: NOW)
    arrival = _live_eta_for_eastbound_bus(["willow", "birch", "maple"])
    monkeypatch.setattr(service, "arrivals_at", lambda _stop: {"status": "available", "arrivals": [arrival]})

    result = service.search("Willow Point", "Maple Terminal", include_transfers=False, max_transfers=0)

    check = result["live_stop_board"]["arrivals"][0]["journey_check"]
    assert check["reject_reason"] == "no_feasible_path"
    assert check["direction_relation"] == "toward_destination"
