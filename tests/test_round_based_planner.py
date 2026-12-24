import zipfile
from datetime import datetime
from pathlib import Path
import random
import sqlite3
import time
from zoneinfo import ZoneInfo

from app.transit.gtfs import import_gtfs
from app.transit.multileg import RoundBasedPlanner
from app.transit.planner import Planner


IST = ZoneInfo("Asia/Kolkata")


def make_db(root: Path, times: list[tuple[str, str]], *, names: list[str] | None = None):
    root.mkdir(parents=True, exist_ok=True)
    names = names or ["A", "X", "Y", "Z", "D"]
    stops = "stop_id,stop_name,stop_lat,stop_lon\n" + "".join(
        f"{i},{name},{12 + index * .01},{77 + index * .01}\n" for index, (i, name) in enumerate(zip("axyzd", names)))
    route_rows = "route_id,route_short_name,route_long_name\n" + "".join(
        f"r{i},5{i}x,Route {i}\n" for i in range(len(times)))
    trips = "route_id,service_id,trip_id,direction_id\n" + "".join(
        f"r{i},svc,t{i},0\n" for i in range(len(times)))
    calendar = "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nsvc,1,1,1,1,1,1,1,20260101,20271231\n"
    stop_times = ["trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"]
    ids = "axyzd"
    for trip_index, (departure, arrival) in enumerate(times):
        stop_times.append(f"t{trip_index},{departure},{departure},{ids[trip_index]},{trip_index + 1}\n")
        stop_times.append(f"t{trip_index},{arrival},{arrival},{ids[trip_index + 1]},{trip_index + 2}\n")
    archive = root / "fixture.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for name, value in {"stops.txt": stops, "routes.txt": route_rows, "trips.txt": trips,
                            "calendar.txt": calendar, "stop_times.txt": "".join(stop_times)}.items():
            zf.writestr(name, value)
    database = root / "fixture.sqlite"
    import_gtfs(archive, database)
    return database


def test_round_search_discovers_three_changes_and_keeps_valid_trip_segments(tmp_path):
    db = make_db(tmp_path, [("08:00:00", "08:10:00"), ("08:15:00", "08:25:00"),
                            ("08:30:00", "08:40:00"), ("08:45:00", "08:55:00")])
    planner = Planner(str(db))
    engine = RoundBasedPlanner(planner)
    now = datetime(2026, 12, 13, 7, 0, tzinfo=IST)
    options, stats = engine.search("A", "D", now=now, max_transfers=3)
    option = next(item for item in options if item.transfers == 3)
    assert [leg.trip_id for leg in option.legs] == ["t0", "t1", "t2", "t3"]
    assert option.transfers == 3
    assert stats["candidate_truncated"] is False


def test_round_search_rejects_zero_and_over_cap_connections(tmp_path):
    now = datetime(2026, 12, 13, 7, 0, tzinfo=IST)
    zero_db = make_db(tmp_path / "zero", [("08:00:00", "08:10:00"), ("08:10:00", "08:20:00")])
    zero, _ = RoundBasedPlanner(Planner(str(zero_db))).search("A", "Y", now=now, max_transfers=1)
    assert not any(item.transfers == 1 for item in zero)

    late_root = tmp_path / "late"; late_root.mkdir()
    late_db = make_db(late_root, [("08:00:00", "08:10:00"), ("08:41:00", "08:50:00")])
    late, _ = RoundBasedPlanner(Planner(str(late_db))).search("A", "Y", now=now, max_transfers=1,
                                                               max_transfer_wait_seconds=1800)
    assert not any(item.transfers == 1 for item in late)


def test_round_search_handles_gtfs_after_midnight_times(tmp_path):
    db = make_db(tmp_path, [("23:50:00", "24:05:00"), ("24:10:00", "24:30:00")])
    now = datetime(2026, 12, 13, 23, 0, tzinfo=IST)
    options, _ = RoundBasedPlanner(Planner(str(db))).search("A", "Y", now=now, max_transfers=1)
    option = next(item for item in options if item.transfers == 1)
    assert datetime.fromisoformat(option.legs[1].departure_at) >= datetime.fromisoformat(option.legs[0].arrival_at)


def test_hub_score_comes_from_distinct_gtfs_routes(tmp_path):
    db=make_db(tmp_path,[("08:00:00","08:10:00"),("08:15:00","08:25:00")])
    planner=Planner(str(db))
    assert planner.stop_group_hub_score("x")==2


def test_seeded_200_pair_searches_return_only_sql_verified_legs_under_two_seconds(tmp_path):
    db = make_db(tmp_path, [("08:00:00", "08:10:00"), ("08:15:00", "08:25:00"),
                            ("08:30:00", "08:40:00"), ("08:45:00", "08:55:00")])
    engine = RoundBasedPlanner(Planner(str(db)))
    rng = random.Random(1847)
    stop_ids = ["a", "x", "y", "z", "d"]
    now = datetime(2026, 12, 13, 7, 0, tzinfo=IST)
    with sqlite3.connect(db) as conn:
        for _ in range(200):
            origin, destination = rng.sample(stop_ids, 2)
            started = time.perf_counter()
            journeys, _ = engine.search(origin, destination, now=now, max_transfers=3,
                                        max_transfer_wait_seconds=1800)
            assert time.perf_counter() - started < 2
            for journey in journeys:
                for leg in journey.legs:
                    rows = conn.execute("""SELECT stop_id FROM stop_times
                        WHERE trip_id=? AND seq BETWEEN
                          (SELECT seq FROM stop_times WHERE trip_id=? AND stop_id=? LIMIT 1) AND
                          (SELECT seq FROM stop_times WHERE trip_id=? AND stop_id=? LIMIT 1)
                        ORDER BY seq""", (leg.trip_id, leg.trip_id, leg.origin.id,
                            leg.trip_id, leg.destination.id)).fetchall()
                    assert rows
                    assert rows[0][0] == leg.origin.id and rows[-1][0] == leg.destination.id
                for transfer in journey.transfer_details:
                    assert 180 <= transfer["wait_seconds"] <= 1800


def test_round_search_reports_time_budget_as_distinct_stop_reason(tmp_path,monkeypatch):
    db=make_db(tmp_path,[("08:00:00","08:10:00"),("08:15:00","08:25:00")])
    engine=RoundBasedPlanner(Planner(str(db)))
    engine.time_budget_seconds=0.5
    samples=iter((0.0,1.0,1.0,1.0,1.0))
    monkeypatch.setattr("app.transit.multileg.clocktime.monotonic",lambda:next(samples,1.0))
    _,stats=engine.search("A","Y",now=datetime(2026,12,13,7,0,tzinfo=IST),max_transfers=1)
    assert stats["time_budget_exceeded"] is True
    assert stats["limit_hit"]=="time_budget_seconds"


def test_walk_connection_adds_walk_time_and_obeys_single_walk_limit(tmp_path):
    db = make_db(tmp_path, [("08:00:00", "08:10:00"), ("08:20:00", "08:30:00")])
    planner = Planner(str(db))
    # Replace the fixture geometry with a validated pair 120m apart.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE stops SET lat=12.0, lon=77.0 WHERE stop_id='x'")
        conn.execute("UPDATE stops SET lat=12.001, lon=77.0 WHERE stop_id='y'")
    planner._walk_graph_by_stop = None
    planner._warm_walk_graph()
    links = planner.walk_connections("x", 300)
    assert any(stop_id == "y" and is_walk and distance <= 120 for stop_id, distance, is_walk in links)
    assert not planner.walk_connections("x", 600)[0][2]  # same-stop link is preferred first
