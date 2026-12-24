"""Bounded integration checks against the already imported local GTFS and a
small historical sample captured from the genuine Reclaim City feeds in Phase 8.
No network access is performed by this module.
"""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.integrations.reclaim_city.trip_updates import parse_trip_updates
from app.integrations.reclaim_city.vehicle_positions import parse_vehicle_positions
from app.transit.journey_service import IdRegistry, JourneyService
from app.transit.planner import Planner


ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data/bmtc.sqlite"


def test_requested_journeys_exist_in_imported_gtfs_in_correct_order():
    planner = Planner(str(DB))
    examples = [
        ("Huskur Gate", "Central Silk Board"),
        ("Electronic City", "Majestic"),
        ("Silk Board", "Majestic"),
        ("Huskur Gate", "Electronic City"),
    ]
    found = {}
    for origin, destination in examples:
        journeys = planner.direct_journeys(origin, destination, limit=100)
        if not journeys:
            journeys = planner.one_transfer_journeys(origin, destination, limit=10)
        assert journeys, f"No imported GTFS journey: {origin} -> {destination}"
        for journey in journeys:
            assert journey.stop_sequence[0].id == journey.origin.id
            assert journey.stop_sequence[-1].id == journey.destination.id
            assert journey.origin.id != journey.destination.id
        found[(origin, destination)] = journeys
    direct = found[("Huskur Gate", "Central Silk Board")]
    six_hundred_f = next(j for j in direct if j.route_name == "600-F")
    ids = [s.id for s in six_hundred_f.stop_sequence]
    assert ids.index("hJXilkKA") < ids.index("lBIC04me")
    assert [s.name for s in six_hundred_f.stop_sequence][:3] == [
        "Huskur Gate (Hosur Road)", "Veerasandra Hosur Road", "Electronic City"]
    assert found[("Electronic City", "Majestic")][0].destination.name == "Kempegowda Bus Station(Majestic/KBS)"


def test_actual_transfer_is_operationally_feasible_at_same_stop_or_walk_connection():
    planner = Planner(str(DB))
    options = planner.one_transfer_journeys("Huskur Gate", "Yelahanka", limit=5)
    transfer = options[0]
    first_route, second_route = transfer.route_id.split("+")
    with sqlite3.connect(DB) as db:
        for leg,route_id in zip(transfer.legs,(first_route,second_route)):
            row=db.execute("""select t.route_id,a.seq,b.seq from trips t
                join stop_times a on a.trip_id=t.trip_id join stop_times b on b.trip_id=t.trip_id
                where t.trip_id=? and a.stop_id=? and b.stop_id=? and a.seq<b.seq""",
                (leg.trip_id,leg.origin.id,leg.destination.id)).fetchone()
            assert row is not None and row[0]==route_id
    detail=transfer.transfer_details[0]
    assert detail["from_stop_id"]==transfer.legs[0].destination.id
    assert detail["to_stop_id"]==transfer.legs[1].origin.id
    assert detail["wait_seconds"]>=180
    assert detail["wait_seconds"]<=1800
    assert datetime.fromisoformat(transfer.legs[1].departure_at)>=datetime.fromisoformat(transfer.legs[0].arrival_at)
    if detail["type"]=="walk":
        assert 0<detail["distance_m"]<=600
        assert detail["walk_minutes"]>0
    else:
        assert detail["distance_m"]==0
    assert transfer.transfers == 1


def test_phase8_actual_vehicle_and_predictions_enrich_verified_local_journey():
    fixture = json.loads((ROOT / "tests/fixtures/reclaim_city_real_sample.json").read_text())
    now = datetime.fromtimestamp(int(fixture["feeds"]["vehicle_positions"]["header"]["timestamp"]), timezone.utc)
    vp = fixture["feeds"]["vehicle_positions"]
    tu = fixture["feeds"]["trip_updates"]
    vehicles = parse_vehicle_positions({"header": vp["header"], "entity": [vp["entity"]]}, now=now)
    updates = parse_trip_updates({"header": tu["header"], "entity": [tu["entity"]]}, now=now)
    registry = IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json")
    service = JourneyService(str(DB), registry, live_enabled=False, now_fn=lambda: now)
    planned = service.planner.direct_journeys("Huskur Gate", "Central Silk Board", limit=100)
    journey = next(j for j in planned if j.route_id == "BMTC:76cc672bf8bc")
    # This is a historical fixture from the recorded Phase 8 retrieval, fed
    # through the Phase 9 matching code; it is not represented as current.
    matching = service._candidate_live(journey, {"vehicles": vehicles, "trip_updates": updates})
    assert matching["status"] == "available"
    assert any(a["stop_id"] == "hJXilkKA" and a["live_trip_id"] == "Fk40DcsN:59Qf9Rrv" for a in matching["arrivals"])
    assert any(a["stop_id"] == "lBIC04me" and a["delay_seconds"] == -294 for a in matching["arrivals"])
    vehicle = next(v for v in matching["vehicles"] if v["vehicle_id"] == "KA51AL6057")
    assert (vehicle["latitude"], vehicle["longitude"], vehicle["bearing"]) == (12.83364, 77.68001, 162.0)
    assert vehicle["local_trip_id"] is None
