from datetime import datetime, timedelta, timezone
import json
import sqlite3
from types import SimpleNamespace

from app.integrations.reclaim_city.schemas import FeedResult, FeedStatus, LiveVehicle
from app.transit.journey_service import IdRegistry, JourneyService


NOW = datetime.now(timezone.utc)


def make_db(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE routes(route_id TEXT PRIMARY KEY,short_name TEXT,long_name TEXT);
        CREATE TABLE stops(stop_id TEXT PRIMARY KEY,name TEXT,lat REAL,lon REAL);
        CREATE TABLE trips(trip_id TEXT PRIMARY KEY,route_id TEXT,service_id TEXT,direction_id TEXT,shape_id TEXT);
        CREATE TABLE stop_times(trip_id TEXT,stop_id TEXT,seq INTEGER,arrival TEXT,departure TEXT,
            PRIMARY KEY(trip_id,seq));
        CREATE TABLE service_calendar(service_id TEXT PRIMARY KEY,monday INTEGER,tuesday INTEGER,
            wednesday INTEGER,thursday INTEGER,friday INTEGER,saturday INTEGER,sunday INTEGER,
            start_date TEXT,end_date TEXT);
        CREATE TABLE shapes(shape_id TEXT,seq INTEGER,lat REAL,lon REAL);
        INSERT INTO routes VALUES('route-a','A1','Alpha service');
        INSERT INTO stops VALUES('alpha','Alpha',12.0,77.0);
        INSERT INTO stops VALUES('beta','Beta',12.01,77.01);
        INSERT INTO trips VALUES('trip-a','route-a','svc','0',NULL);
        INSERT INTO stop_times VALUES('trip-a','alpha',1,'08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('trip-a','beta',2,'08:10:00','08:10:00');
        """)
    mapping = path.with_name("ids.json")
    mapping.write_text(json.dumps({
        "sources": {"reclaim_city_static_gtfs": {"feed_version": "20261109"}},
        "routes": {"route-a": {"local_id": "route-a", "confidence": "VERIFIED"}},
        "stops": {"alpha": {"local_id": "alpha", "confidence": "VERIFIED"}},
        "trips": {"trip-a": {"local_id": "trip-a", "route_id": "route-a", "confidence": "VERIFIED"}},
    }))
    return mapping


def vehicle(identity, route_id, trip_id, age, *, stop_id="alpha", sequence=1):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
    return LiveVehicle(source="reclaim_city", entity_id=identity, vehicle_id=identity,
        registration=identity, latitude=12.0, longitude=77.0, bearing=90,
        position_timestamp=stamp, gps_fix_age_seconds=age, route_id=route_id, trip_id=trip_id,
        current_stop_id=stop_id, current_stop_sequence=sequence)


class FakeCache:
    def __init__(self, records):
        retrieved_at=datetime.now(timezone.utc)
        self.client = SimpleNamespace(request_budget=SimpleNamespace(
            status_for=lambda _source: {"last_http_status": 200}))
        status = FeedStatus(source="reclaim_city", retrieved_at=retrieved_at, generated_at=retrieved_at,
            input_age_seconds=0, newest_fix_age_seconds=5, ok=True,
            static_feed_version="20261109", status="available")
        positions = FeedResult(source="reclaim_city", retrieved_at=retrieved_at, feed_timestamp=retrieved_at,
            feed_version="20261109", status="available", records=records)
        self.snapshot = {"status": status, "vehicles": positions, "trip_updates": None}

    def get(self):
        return self.snapshot


def test_near_stop_uses_reclaim_gps_filters_stale_and_labels_unmapped(tmp_path,monkeypatch):
    mapping = make_db(tmp_path / "transit.sqlite")
    cache = FakeCache([
        vehicle("KA01AA1001", "route-a", "trip-a", 30),
        vehicle("KA01AA1002", "route-a", "trip-a", 121),
        vehicle("KA01AA1003", "unknown-route", "unknown-trip", 20),
    ])
    service = JourneyService(str(tmp_path / "transit.sqlite"), IdRegistry(mapping),
        live_cache=object(), reclaim_city_cache=cache, now_fn=lambda: NOW)

    class MustNotUseSelector:
        def near_stop(self, *_args):
            raise AssertionError("near-stop should use the Reclaim City source directly")

    service.live_source_selector = MustNotUseSelector()
    service.variant_matcher = SimpleNamespace(match=lambda *_args, **_kwargs: {
        "remaining_candidates": [], "confidence": "unknown", "gps_fresh": True,
        "direction_verified": False,
    })

    from fastapi.testclient import TestClient
    from app import main
    monkeypatch.setattr(main,"journey_service",service)
    response=TestClient(main.app).get("/live/near-stop",params={"stop":"Alpha","radius_m":600})
    assert response.status_code==200
    result=response.json()

    assert {bus["registration"] for bus in result["buses"]} == {"KA01AA1001", "KA01AA1003"}
    matched = next(bus for bus in result["buses"] if bus["registration"] == "KA01AA1001")
    assert matched["source"] == "reclaim_city"
    assert matched["trip_mapping"] == "VERIFIED"
    assert matched["verification_level"] == "trip_verified"
    assert 29 <= matched["gps_age_seconds"] <= 31
    assert matched["current_stop_sequence"] == 1
    unmatched = next(bus for bus in result["buses"] if bus["registration"] == "KA01AA1003")
    assert unmatched["trip_mapping"] == "UNMATCHED"
    assert unmatched["direction_status"] == "direction_unverified"
    assert unmatched["verification_level"] == "route_level"


def test_near_stop_shows_a_registration_once_and_marks_conflicting_routes_unverified(tmp_path):
    mapping=make_db(tmp_path/"transit.sqlite")
    known=vehicle("feed-1","route-a","trip-a",10)
    conflict=vehicle("feed-2","unknown-route","unknown-trip",20)
    known.registration="KA01AA1001"
    conflict.registration="KA01AA1001"
    cache=FakeCache([known,conflict])
    service=JourneyService(str(tmp_path/"transit.sqlite"),IdRegistry(mapping),
        reclaim_city_cache=cache,now_fn=lambda:NOW)
    service.variant_matcher=SimpleNamespace(match=lambda *_args,**_kwargs:{
        "remaining_candidates":[],"confidence":"unknown","gps_fresh":True,
        "direction_verified":False})

    result=service.nearby_live_buses_at_stop("Alpha",600)

    buses=[bus for bus in result["buses"] if bus["registration"]=="KA01AA1001"]
    assert len(buses)==1
    assert buses[0]["route_mapping_confidence"]=="AMBIGUOUS"
    assert buses[0]["direction_status"]=="direction_unverified"
