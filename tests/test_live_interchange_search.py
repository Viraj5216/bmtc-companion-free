from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
import time
import zipfile
from zoneinfo import ZoneInfo

from app.transit.gtfs import import_gtfs
from app.transit.journey_service import IdRegistry, JourneyService


IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 21, 8, 0, tzinfo=IST)


def _time_after(start_minutes: int, offset_minutes: int) -> str:
    total = start_minutes + offset_minutes
    return f"{total // 60:02d}:{total % 60:02d}:00"


def _make_network(tmp_path: Path, *, early=(27, 120), later=(35, 60),
                  walk_departure: int | None = None, pattern_size: int = 5):
    tmp_path.mkdir(parents=True, exist_ok=True)
    if pattern_size == 5:
        pattern_ids = ["p0", "p1", "p2", "p3", "p4"]
        pattern_names = ["Mica Point", "Quartz Bend", "Topaz Park", "Jade Cross", "Opal Reach"]
        spacing = 0.002
        target_lon = 77.014
        target_name = "Cobalt End"
    else:
        pattern_ids = [f"p{index}" for index in range(pattern_size)]
        pattern_names = [f"Quartz Junction {index}" for index in range(pattern_size)]
        spacing = 0.002
        target_lon = 77.0 + spacing * (pattern_size + 3)
        target_name = "Cobalt Terminal"
    stops = [(stop_id, name, 12.0, 77.0 + index * spacing)
             for index, (stop_id, name) in enumerate(zip(pattern_ids, pattern_names))]
    stops.append(("target", target_name, 12.0, target_lon))
    if walk_departure is not None:
        stops.append(("p3walk", "Jade Cross Platform", 12.0, 77.0 + 3 * spacing + 0.0007))

    route_rows = [("live-route", "L-EX", "Mica Point to Opal Reach"),
                  ("early-route", "E-12", "Early interchange to Cobalt"),
                  ("later-route", "D-24", "Later interchange to Cobalt")]
    trip_rows = [("live-trip", "live-route", "daily", "0", ""),
                 ("early-trip", "early-route", "daily", "0", ""),
                 ("later-trip", "later-route", "daily", "0", "")]
    if walk_departure is not None:
        route_rows.append(("walk-route", "W-31", "Walk link to Cobalt"))
        trip_rows.append(("walk-trip", "walk-route", "daily", "0", ""))

    stop_times = []
    for index, stop_id in enumerate(pattern_ids):
        minute = index * 10 if pattern_size == 5 else index * 2
        stamp = _time_after(8 * 60, minute)
        stop_times.append(("live-trip", stop_id, index + 1, stamp, stamp))

    early_board = pattern_ids[1]
    later_board = pattern_ids[3]
    early_start = 8 * 60 + early[0]
    later_start = 8 * 60 + later[0]
    stop_times.extend([
        ("early-trip", early_board, 1, _time_after(0, early_start), _time_after(0, early_start)),
        ("early-trip", "target", 2, _time_after(0, early_start + early[1]),
         _time_after(0, early_start + early[1])),
        ("later-trip", later_board, 1, _time_after(0, later_start), _time_after(0, later_start)),
        ("later-trip", "target", 2, _time_after(0, later_start + later[1]),
         _time_after(0, later_start + later[1])),
    ])
    if walk_departure is not None:
        walk_start = 8 * 60 + walk_departure
        stop_times.extend([
            ("walk-trip", "p3walk", 1, _time_after(0, walk_start), _time_after(0, walk_start)),
            ("walk-trip", "target", 2, _time_after(0, walk_start + 12),
             _time_after(0, walk_start + 12)),
        ])

    archive = tmp_path / "synthetic-live-interchanges.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("stops.txt", "stop_id,stop_name,stop_lat,stop_lon\n" + "".join(
            f"{sid},{name},{lat},{lon}\n" for sid, name, lat, lon in stops))
        zf.writestr("routes.txt", "route_id,route_short_name,route_long_name\n" + "".join(
            f"{rid},{short},{long}\n" for rid, short, long in route_rows))
        zf.writestr("trips.txt", "route_id,service_id,trip_id,direction_id\n" + "".join(
            f"{rid},{service},{trip},{direction}\n" for trip, rid, service, direction, _ in trip_rows))
        zf.writestr("calendar.txt", "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "daily,1,1,1,1,1,1,1,20200101,20301231\n")
        zf.writestr("stop_times.txt", "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n" + "".join(
            f"{trip},{arrival},{departure},{stop_id},{sequence}\n"
            for trip, stop_id, sequence, arrival, departure in stop_times))
    database = tmp_path / "transit.sqlite"
    import_gtfs(archive, database)
    mapping = tmp_path / "ids.json"
    mapping.write_text(json.dumps({"sources": {}, "routes": {}, "stops": {}, "trips": {}}))
    return database, mapping, pattern_ids, target_name


def _arrival(pattern_ids: list[str], *, eta_seconds: int = 120):
    return {
        "route_id": "live-route",
        "live_route_id": "reclaim-live-route",
        "route_name": "L-EX",
        "stop_id": pattern_ids[0],
        "vehicle_id": "BUS-LIVE-01",
        "eta_value": eta_seconds,
        "eta_unit": "seconds_provisional",
        "age_seconds": 5,
        "verification_level": "route_level",
        "route_mapping": {
            "confidence": "VERIFIED",
            "local_route_id": "live-route",
            "live_route_id": "reclaim-live-route",
            "live_origin_stop_id": pattern_ids[0],
            "stop_sequence": [{"local_stop_id": stop_id, "live_stop_id": None}
                              for stop_id in pattern_ids],
        },
    }


def _search(tmp_path: Path, *, early=(27, 120), later=(35, 60), walk_departure=None,
            pattern_size=5, deadline=None):
    database, mapping, pattern_ids, target_name = _make_network(
        tmp_path, early=early, later=later, walk_departure=walk_departure,
        pattern_size=pattern_size)
    service = JourneyService(str(database), IdRegistry(mapping), live_enabled=True, now_fn=lambda: NOW)
    status = {}
    started = time.monotonic()
    options = service._live_first_bus_continuations(
        service.planner._resolve_stop_group("Mica Point"), target_name, {"buses": []}, NOW,
        route_eta_arrivals=[_arrival(pattern_ids)], max_transfers=1,
        max_transfer_wait_seconds=1800, max_walk_m=300, deadline=deadline,
        live_matching_status=status)
    return service, options, status, time.monotonic() - started


def test_live_transfer_search_prefers_best_later_interchange(tmp_path):
    _, options, _, _ = _search(tmp_path)

    best = options[0]
    assert best["legs"][0]["destination"]["name"] == "Jade Cross"
    assert best["legs"][1]["route_name"] == "D-24"
    assert best["legs"][0]["live"]["estimated_transfer_arrival_at"].endswith("08:32:00+05:30")
    assert best["legs"][1]["scheduled"]["departure_at"].endswith("08:35:00+05:30")
    assert best["transfer_details"][0]["wait_seconds"] == 180
    assert best["scheduled"]["arrival_at"].endswith("09:35:00+05:30")


def test_live_transfer_search_keeps_early_interchange_when_it_arrives_sooner(tmp_path):
    _, options, _, _ = _search(tmp_path, early=(15, 35), later=(35, 55))

    best = options[0]
    assert best["legs"][0]["destination"]["name"] == "Quartz Bend"
    assert best["legs"][1]["route_name"] == "E-12"
    assert best["scheduled"]["arrival_at"].endswith("08:50:00+05:30")


def test_live_transfer_prefers_closer_later_interchange_when_arrivals_are_close(tmp_path):
    _, options, _, _ = _search(tmp_path, early=(27, 60), later=(35, 52))

    best = options[0]
    assert best["legs"][0]["destination"]["name"] == "Jade Cross"
    assert best["legs"][1]["route_name"] == "D-24"
    assert best["scheduled"]["arrival_at"].endswith("09:27:00+05:30")
    assert best["live_first_leg"]["interchange_distance_to_destination_m"] < 1000


def test_later_feasible_interchange_wins_even_if_earlier_is_geographically_closer(tmp_path):
    database, mapping, pattern_ids, target_name = _make_network(tmp_path)
    with sqlite3.connect(database) as db:
        db.execute("UPDATE stops SET lat=12.02,lon=77.002 WHERE stop_id='target'")
        db.execute("UPDATE stops SET lon=76.98 WHERE stop_id='p0'")
    service = JourneyService(str(database), IdRegistry(mapping), live_enabled=True, now_fn=lambda: NOW)
    options = service._live_first_bus_continuations(
        service.planner._resolve_stop_group("Mica Point"), target_name, {"buses": []}, NOW,
        route_eta_arrivals=[_arrival(pattern_ids)], max_transfers=1,
        max_transfer_wait_seconds=1800, max_walk_m=300, deadline=None,
        live_matching_status={})
    later = next(option for option in options if option["legs"][1]["route_name"] == "D-24")
    assert later["legs"][0]["destination"]["name"] == "Jade Cross"
    assert (service.planner._distance_m(12, 77.002, 12.02, 77.002) <
            service.planner._distance_m(12, 77.006, 12.02, 77.002))


def test_search_selects_later_feasible_interchange_for_card(tmp_path):
    database, mapping, pattern_ids, target_name = _make_network(tmp_path, early=(27, 60), later=(35, 60))
    with sqlite3.connect(database) as db:
        db.execute("UPDATE stops SET lat=12.02,lon=77.002 WHERE stop_id='target'")
        db.execute("UPDATE stops SET lon=76.98 WHERE stop_id='p0'")
    class ReclaimDepartures:
        request_budget = None

    service = JourneyService(str(database), IdRegistry(mapping), live_enabled=True,
        reclaim_departures_client=ReclaimDepartures(), now_fn=lambda: NOW)
    service.arrivals_at = lambda _: {"arrivals": [_arrival(pattern_ids)]}
    service.nearby_live_buses_at_stop = lambda _: {"buses": []}
    result = service.search("Mica Point", target_name, max_transfers=1, max_walk_m=300)
    live = next(option for option in result["options"] if option.get("live_first_leg"))
    assert live["legs"][0]["destination"]["name"] == "Jade Cross"
    assert live["legs"][1]["route_name"] == "D-24"


def test_live_transfer_search_adds_walk_time_to_nearby_onward_boarding_stop(tmp_path):
    _, options, _, _ = _search(tmp_path, walk_departure=38)

    walked = next(option for option in options
        if option["transfer_details"][0]["type"] == "walk")
    detail = walked["transfer_details"][0]
    assert detail["from_stop_name"] == "Jade Cross"
    assert detail["to_stop_name"] == "Jade Cross Platform"
    assert 0 < detail["distance_m"] <= 300
    assert detail["wait_seconds"] >= 180


def test_large_live_pattern_uses_indexed_onward_search_with_deadline(tmp_path):
    database, mapping, pattern_ids, target_name = _make_network(
        tmp_path, pattern_size=70, later=(30, 20))
    service = JourneyService(str(database), IdRegistry(mapping), live_enabled=True, now_fn=lambda: NOW)
    calls = []
    actual_search = service.multileg_planner.search

    def counted_search(origin, destination, **kwargs):
        result = actual_search(origin, destination, **kwargs)
        calls.append(result[1].get("time_budget_seconds"))
        return result

    service.multileg_planner.search = counted_search
    started = time.monotonic()
    options = service._live_first_bus_continuations(
        service.planner._resolve_stop_group("Quartz Junction 0"), target_name, {"buses": []}, NOW,
        route_eta_arrivals=[_arrival(pattern_ids)], max_transfers=1,
        max_transfer_wait_seconds=1800, max_walk_m=300, deadline=started + 12,
        live_matching_status={})

    assert time.monotonic() - started < 12
    assert not calls  # A single onward ride needs no round-based expansion.
    assert options


def test_scheduled_and_live_search_reuse_timetable_candidates(tmp_path):
    from unittest.mock import patch

    database, mapping, _, target = _make_network(tmp_path)
    service = JourneyService(str(database), IdRegistry(mapping), live_enabled=False, now_fn=lambda: NOW)
    with patch.object(service.planner, "direct_journeys", wraps=service.planner.direct_journeys) as direct, \
         patch.object(service.multileg_planner, "search", wraps=service.multileg_planner.search) as transfers:
        scheduled = service.scheduled_search("Mica Point", target)
        calls = (direct.call_count, transfers.call_count)
        refreshed = service.search("Mica Point", target)
    assert scheduled["options"] == refreshed["options"]
    assert calls[0] == 1 and calls[1] >= 1
    assert (direct.call_count, transfers.call_count) == calls
