import json
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.integrations.reclaim_city.schemas import FeedResult, FeedStatus, LiveArrival, LiveVehicle
from app.integrations.reclaim_city.trip_updates import parse_trip_updates
from app.integrations.reclaim_city.vehicle_positions import parse_vehicle_positions
from app.transit.journey_service import IdRegistry, JourneyService, LiveSnapshotCache
from app.transit.gtfs import import_gtfs
from app.transit.planner import AmbiguousStop
from app.transit.models import Journey


def make_fixture(root: Path):
    archive = root / "feed.zip"
    files = {
        "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\na,Alpha,12,77\nb,Beta,12.1,77.1\nc,Gamma,12.2,77.2\nd,Delta,12.25,77.25\nx,Central,12.3,77.3\ny,Centrak,12.4,77.4\np,Before Alpha,11.99,76.99\nq,After Beta,12.11,77.11\n",
        "routes.txt": "route_id,route_short_name,route_long_name\nr1,10,Alpha-Beta\nr2,20,Beta-Gamma\nr3,30,Alpha-Gamma direct\nr4,40,Gamma-Delta\n",
        "trips.txt": "route_id,service_id,trip_id,direction_id\nr1,svc,t1,0\nr2,svc,t2,0\nr3,svc,t3,0\nr4,svc,t4,0\nr1,svc,t5,0\n",
        "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nsvc,1,1,1,1,1,1,1,20200101,20301231\n",
        "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,08:00:00,08:00:00,a,1\nt1,08:10:00,08:10:00,b,2\nt2,08:20:00,08:20:00,b,1\nt2,08:30:00,08:30:00,c,2\nt3,08:05:00,08:05:00,a,1\nt3,08:25:00,08:25:00,c,2\nt4,08:40:00,08:40:00,c,1\nt4,08:50:00,08:50:00,d,2\nt5,08:00:00,08:00:00,p,1\nt5,08:05:00,08:05:00,a,2\nt5,08:15:00,08:15:00,b,3\nt5,08:20:00,08:20:00,q,4\n",
    }
    with zipfile.ZipFile(archive, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    database = root / "feed.sqlite"
    import_gtfs(archive, database)
    mapping = root / "ids.json"
    mapping.write_text(json.dumps({
        "sources": {},
        "routes": {rid: {"local_id": rid, "confidence": "VERIFIED"} for rid in ("r1", "r2", "r3", "r4")},
        "stops": {sid: {"local_id": sid, "confidence": "VERIFIED"} for sid in ("a", "b", "c", "d", "p", "q")},
        "trips": {"t1": {"local_id": "t1", "confidence": "VERIFIED"},
                  "t5": {"local_id": "t5", "confidence": "VERIFIED"},
                  "t2": {"local_id": "t2", "confidence": "VERIFIED"}},
    }))
    return database, mapping


def feeds(now, *, status="available", arrivals=None, vehicles=None):
    source = "fixture"
    timestamp = now
    return {
        "status": FeedStatus(source=source,retrieved_at=now,generated_at=now,input_age_seconds=0,
            newest_fix_age_seconds=0,ok=status=="available",status=status),
        "vehicles": FeedResult(source=source, retrieved_at=now, feed_timestamp=timestamp,
                               feed_version="test", status=status, records=vehicles or []),
        "trip_updates": FeedResult(source=source, retrieved_at=now, feed_timestamp=timestamp,
                                   feed_version="test", status=status, records=arrivals or []),
    }


class FakeClient:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.calls = 0

    def get_status(self):
        self.calls += 1
        return self.snapshot["status"]

    def get_vehicle_positions(self):
        self.calls += 1
        return self.snapshot["vehicles"]

    def get_trip_updates(self):
        self.calls += 1
        return self.snapshot["trip_updates"]


def test_live_journey_accepts_route_stop_sequence_but_keeps_unmatched_trip_unmapped():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        arrival = LiveArrival(source="fixture", route_id="r1", trip_id="live-new-trip",
            stop_id="b", stop_sequence=2, predicted_arrival=now,
            trip_update_timestamp=now, trip_update_age_seconds=2, vehicle_id="KA00AA0000")
        vehicle = LiveVehicle(source="fixture", route_id="r1", trip_id="live-new-trip",
            vehicle_id="KA00AA0000", registration="KA00AA0000", latitude=12.05, longitude=77.05,
            bearing=180, position_timestamp=now, gps_fix_age_seconds=2,
            current_stop_id="a", local_stop_id="a", current_stop_sequence=1)
        cache = LiveSnapshotCache(FakeClient(feeds(now, arrivals=[arrival], vehicles=[vehicle])))
        service = JourneyService(str(db), IdRegistry(mapping), cache)
        result = service.search("Alpha", "Beta")
        option = result["options"][0]
        assert result["live_data"] is False
        assert option["live"]["arrivals"][0]["local_trip_id"] is None
        assert option["live"]["arrivals"][0]["trip_id_mapping"] == "UNMATCHED"
        assert option["live"]["arrivals"][0]["vehicle_position_match"] == "same_vehicle_or_trip"
        assert option["live"]["arrivals"][0]["vehicle_position"]["vehicle_id"] == "KA00AA0000"
        assert option["live"]["vehicles"][0]["registration"] == "KA00AA0000"
        assert option["data_type"] == "scheduled_gtfs"
        assert option["live_identity_verified"] is False


def test_missing_or_unavailable_live_records_fall_back_to_scheduled():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        client = FakeClient(feeds(now, status="unavailable"))
        result = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(client)).search("Alpha", "Beta")
        assert result["scheduled_fallback"] is True
        assert result["live_data"] is False
        assert result["options"][0]["data_type"] == "scheduled_gtfs"
        assert result["options"][0]["scheduled"]["arrival_time"] == "08:10:00"
        assert result["options"][0]["live"]["status"] == "unavailable"


def test_scheduled_journey_options_include_explicit_journey_type():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime(2026, 12, 12, 7, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
        service = JourneyService(str(db), IdRegistry(mapping), live_enabled=False, now_fn=lambda: now)
        result = service.search("Alpha", "Gamma", scheduled_only=True, max_transfers=1)

        direct = next(item for item in result["options"] if item["route_id"] == "r3")
        transfer = next(item for item in result["options"] if item["transfers"] == 1)
        assert direct["journey_type"] == "direct"
        assert transfer["journey_type"] == "transfer"


def test_search_live_classification_only_describes_returned_options(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(feeds(now))))
        origin=service.planner.resolve_stop("Alpha")
        destination=service.planner.resolve_stop("Beta")
        shorter=Journey("r1","Alpha-Beta",origin,destination,departure_time="08:00:00",arrival_time="08:10:00")
        longer=Journey("r2","Beta-Gamma",origin,destination,departure_time="08:00:00",arrival_time="08:30:00")
        monkeypatch.setattr(service.planner,"direct_journeys",lambda *a,**k:[shorter,longer])
        monkeypatch.setattr(service,"_candidate_live",lambda journey,snapshot:
            {"status":"available","vehicles":[{"vehicle_id":"v1"}],"arrivals":[]}
            if journey.route_id=="r2" else {"status":"no_matching_live_records","vehicles":[],"arrivals":[]})
        result=service.search("Alpha","Beta",return_limit=1)
        assert result["options"][0]["route_id"]=="r1"
        assert result["classification"]=="scheduled"
        assert result["live_data"] is False
        assert result["scheduled_fallback"] is True


def test_direct_candidate_cap_remains_diagnostic_without_candidate_cap_warning(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(FakeClient(feeds(now))))
        origin = service.planner.resolve_stop("Alpha")
        destination = service.planner.resolve_stop("Beta")
        candidates = [Journey(f"r{i}", f"route-{i}", origin, destination,
                              departure_time="08:00:00", arrival_time="08:10:00")
                      for i in range(41)]
        monkeypatch.setattr(service.planner, "direct_journeys", lambda *a, **k: candidates[:k["limit"]])
        result = service.search("Alpha", "Beta", scheduled_only=True)
        assert len(result["options"]) == 5
        assert result["candidate_limits"]["direct"] == 40
        assert result["candidate_limits"]["direct_truncated"] is True
        assert result["search_completeness"] == "within_configured_candidate_limits"
        assert result["candidate_limits"]["time_budget_exceeded"] is False


def test_time_budget_stop_is_explicit_in_journey_response(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(feeds(datetime.now(timezone.utc)))))
        monkeypatch.setattr(service.multileg_planner,"search",lambda *args,**kwargs:([],{
            "candidate_truncated":False,"time_budget_exceeded":True,"time_budget_seconds":2.0,
            "limit_hit":"time_budget_seconds","candidate_cap":3000}))
        result=service.search("Alpha","Beta",scheduled_only=True)
        assert result["search_completeness"]=="time_budget_exceeded"
        assert result["candidate_limits"]["time_budget_exceeded"] is True
        assert result["candidate_limits"]["limit_hit"]=="time_budget_seconds"


def test_round_search_reports_its_explicit_candidate_budget():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(FakeClient(feeds(now))))
        service.multileg_planner.candidate_cap = 100
        result = service.search("Alpha", "Gamma", scheduled_only=True, max_transfers=1)
        assert result["candidate_limits"]["round_based_stats"]["candidate_cap"] == 100
        assert result["candidate_limits"]["round_candidate_truncated"] is False


def test_transfer_candidates_require_feasible_connection_and_stay_scheduled():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        client = FakeClient(feeds(now))
        result = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(client)).search("Alpha", "Gamma")
        transfer = next(option for option in result["options"] if option["transfers"] == 1)
        assert transfer["route_id"] == "r1+r2"
        assert [stop["id"] for stop in transfer["stop_sequence"]] == ["a", "b", "c"]
        assert transfer["live"]["status"] == "unavailable_for_transfer"
        assert transfer["scheduled"]["departure_time"] == "08:00:00"
        assert transfer["scheduled"]["arrival_time"] == "08:30:00"


def test_transfer_guidance_uses_next_same_route_bus_and_service_end(tmp_path):
    db,mapping=make_fixture(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("INSERT INTO trips VALUES(?,?,?,?,?)",("t6","r2","svc","0",None))
        connection.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t6","b",1,"08:40:00","08:40:00"),("t6","c",2,"08:50:00","08:50:00")])
    now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=lambda:now)
    result=service.search("Alpha","Gamma",max_transfers=1)
    transfer=next(item for item in result["options"] if item["transfers"]==1)
    detail=transfer["transfer_details"][0]
    assert detail["next_bus_if_missed_minutes"]==20
    assert detail["next_bus_if_missed_route_id"]=="r2"
    assert detail["next_bus_if_missed_status"]=="scheduled"
    assert detail["hub_score"]==2
    direct=next(item for item in result["options"] if item["route_id"]=="r3")
    assert direct["guidance"]["last_bus_of_day"] is True


def test_journey_card_data_marks_arrival_after_midnight_as_tomorrow(tmp_path):
    archive=tmp_path/"overnight.zip"
    files={
        "stops.txt":"stop_id,stop_name,stop_lat,stop_lon\na,Alpha,12,77\nb,Beta,12.1,77.1\n",
        "routes.txt":"route_id,route_short_name,route_long_name\nr1,10,Alpha-Beta\n",
        "trips.txt":"route_id,service_id,trip_id,direction_id\nr1,svc,t1,0\n",
        "calendar.txt":"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nsvc,1,1,1,1,1,1,1,20260101,20271231\n",
        "stop_times.txt":"trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,23:50:00,23:50:00,a,1\nt1,24:10:00,24:10:00,b,2\n",
    }
    with zipfile.ZipFile(archive,"w") as zf:
        for name,content in files.items(): zf.writestr(name,content)
    db=tmp_path/"overnight.sqlite";import_gtfs(archive,db)
    mapping=tmp_path/"ids.json";mapping.write_text(json.dumps({"sources":{},"routes":{},"stops":{},"trips":{}}))
    now=datetime(2026,12,12,23,0,tzinfo=ZoneInfo("Asia/Kolkata"))
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=lambda:now)
    option=service.search("Alpha","Beta",scheduled_only=True)["options"][0]
    assert option["scheduled"]["arrives_tomorrow"] is True
    assert option["guidance"]["arrives_tomorrow"] is True


def test_direct_and_transfer_candidates_are_both_returned():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp))
        service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False)
        result=service.search("Alpha","Gamma",max_transfers=2)
        assert {option["transfers"] for option in result["options"]} >= {0,1}
        transfer=next(option for option in result["options"] if option["transfers"]==1)
        assert [leg["route_id"] for leg in transfer["legs"]]==["r1","r2"]
        assert all(leg["classification"]=="scheduled" for leg in transfer["legs"])


def test_near_duplicate_direct_departures_are_collapsed():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping=make_fixture(Path(temp))
        with sqlite3.connect(db) as conn:
            conn.execute("INSERT INTO trips(route_id,service_id,trip_id,direction_id) VALUES('r3','svc','t6','0')")
            conn.executemany("INSERT INTO stop_times(trip_id,arrival,departure,stop_id,seq) VALUES(?,?,?,?,?)",[
                ("t6","08:06:00","08:06:00","a",1),("t6","08:26:00","08:26:00","c",2)])
        now=datetime(2026,12,13,7,50,tzinfo=ZoneInfo("Asia/Kolkata"))
        service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=lambda:now)
        direct=[item for item in service.search("Alpha","Gamma",scheduled_only=True,max_transfers=1)["options"]
                if item["route_id"]=="r3"]
        assert len(direct)==1


def test_two_transfer_search_builds_legs_and_drops_dominated_option():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp))
        now=lambda:datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=now)
        result=service.search("Alpha","Delta",max_transfers=2)
        assert not any(option["transfers"]==2 for option in result["options"])
        # The engine still constructs the two-change trip sequence. It is
        # removed from commuter results because the one-change journey has
        # identical departure/arrival and is strictly simpler.
        candidates,_=service.multileg_planner.search("Alpha","Delta",now=now(),max_transfers=2)
        transfer=next(option for option in candidates if option.transfers==2)
        assert [leg.route_id for leg in transfer.legs]==["r1","r2","r4"]
        assert transfer.legs[0].trip_id in {"t1","t5"}
        assert [leg.trip_id for leg in transfer.legs[1:]]==["t2","t4"]
        assert [leg.origin.id for leg in transfer.legs]==["a","b","c"]
        assert [leg.destination.id for leg in transfer.legs]==["b","c","d"]


def test_ambiguous_stop_is_preserved_by_journey_service():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(FakeClient(feeds(now))), live_enabled=False)
        with pytest.raises(AmbiguousStop):
            service.search("Centra", "Alpha")


def test_live_snapshot_cache_caches_success_and_failure_for_ttl():
    with tempfile.TemporaryDirectory():
        now = datetime.now(timezone.utc)
        client = FakeClient(feeds(now, status="unavailable"))
        cache = LiveSnapshotCache(client, ttl_seconds=60)
        first, second = cache.get(), cache.get()
        assert first is second
        assert client.calls == 3
        assert LiveSnapshotCache(client, ttl_seconds=1).ttl_seconds == 15


def test_default_live_connector_timeout_is_configurable_and_bounded(monkeypatch):
    monkeypatch.setenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS","7")
    assert LiveSnapshotCache().client.timeout_seconds==7
    monkeypatch.setenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS","99")
    assert LiveSnapshotCache().client.timeout_seconds==10
    monkeypatch.setenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS","invalid")
    assert LiveSnapshotCache().client.timeout_seconds==5


def test_fresh_vehicle_positions_survive_unavailable_trip_updates():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        vehicle = LiveVehicle(source="fixture", route_id="r1", vehicle_id="bus",
            latitude=12.02, longitude=77.02, position_timestamp=now, gps_fix_age_seconds=1,
            current_stop_id="a", current_stop_sequence=1)
        snapshot = feeds(now, status="available", vehicles=[vehicle])
        snapshot["trip_updates"].status = "unavailable"
        service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(FakeClient(snapshot)))
        option = service.search("Alpha", "Beta")["options"][0]
        assert option["live"]["status"] == "available"
        assert option["live"]["vehicles"][0]["vehicle_id"] == "bus"
        assert option["live"]["feed_status"]["trip_updates"] == "unavailable"


def test_vehicle_past_boarding_stop_is_not_attached_to_journey():
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        vehicle = LiveVehicle(source="fixture", route_id="r1", vehicle_id="already-passed",
            latitude=12.05, longitude=77.05, position_timestamp=now, gps_fix_age_seconds=1,
            current_stop_id="b", current_stop_sequence=2)
        service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(FakeClient(feeds(now, vehicles=[vehicle]))))
        option = service.search("Alpha", "Beta")["options"][0]
        assert option["live"]["vehicles"] == []


def test_vehicle_stop_sequence_must_match_the_local_route_pattern():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        vehicle=LiveVehicle(source="fixture",route_id="r1",vehicle_id="wrong-sequence",
            latitude=12.01,longitude=77.01,position_timestamp=now,gps_fix_age_seconds=1,
            current_stop_id="a",current_stop_sequence=9)
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,vehicles=[vehicle]))))
        option=service.search("Alpha","Beta")["options"][0]
        assert option["live"]["vehicles"]==[]


def test_missing_current_stop_sequence_is_not_treated_as_live_vehicle():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        vehicle=LiveVehicle(source="fixture",route_id="r1",vehicle_id="no-sequence",
            latitude=12.01,longitude=77.01,position_timestamp=now,gps_fix_age_seconds=1,
            current_stop_id="a",current_stop_sequence=None)
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,vehicles=[vehicle]))))
        option=service.search("Alpha","Beta")["options"][0]
        assert option["live"]["vehicles"]==[]


def test_live_feed_discovers_intermediate_stop_journey_before_scheduled_candidates(monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp))
        now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        vehicle=LiveVehicle(source="fixture",route_id="r1",trip_id="t5",vehicle_id="intermediate",
            latitude=12.0,longitude=77.0,position_timestamp=now.astimezone(timezone.utc),gps_fix_age_seconds=1,
            current_stop_id="p",current_stop_sequence=1,start_date="20261212")
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),vehicles=[vehicle]))),now_fn=lambda:now)
        # Prove live discovery is not a ranking tweak over scheduled candidates.
        monkeypatch.setattr(service.planner,"direct_journeys",lambda *a,**k:[])
        monkeypatch.setattr(service.planner,"one_transfer_journeys",lambda *a,**k:[])
        result=service.search("Alpha","Beta")
        assert len(result["options"])==1
        option=result["options"][0]
        assert [s["id"] for s in option["stop_sequence"]]==["a","b"]
        assert option["classification"]=="live"
        assert option["live_identity_verified"] is True
        assert option["live"]["vehicles"][0]["local_trip_id"]=="t5"


@pytest.mark.parametrize("trip_id,route_id,current_stop,sequence,expected_live",[
    ("t3","r3","a",1,False), # serving A but not destination B
    ("t5","r1","q",4,False), # direction has passed the requested boarding stop
    ("unmapped-trip","r1","p",1,False), # route number/ID alone cannot verify a trip
])
def test_live_journey_rejects_missing_destination_wrong_direction_and_unmapped_trip(
        trip_id,route_id,current_stop,sequence,expected_live,monkeypatch):
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        vehicle=LiveVehicle(source="fixture",route_id=route_id,trip_id=trip_id,vehicle_id="candidate",
            latitude=12,longitude=77,position_timestamp=now.astimezone(timezone.utc),gps_fix_age_seconds=1,
            current_stop_id=current_stop,current_stop_sequence=sequence,start_date="20261212")
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),vehicles=[vehicle]))),now_fn=lambda:now)
        monkeypatch.setattr(service.planner,"direct_journeys",lambda *a,**k:[])
        monkeypatch.setattr(service.planner,"one_transfer_journeys",lambda *a,**k:[])
        result=service.search("Alpha","Beta")
        assert result["options"]==[]
        assert expected_live is False


def test_verified_live_options_rank_before_scheduled_only_options():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        vehicle=LiveVehicle(source="fixture",route_id="r1",trip_id="t5",vehicle_id="current",
            latitude=12,longitude=77,position_timestamp=now.astimezone(timezone.utc),gps_fix_age_seconds=1,
            current_stop_id="p",current_stop_sequence=1,start_date="20261212")
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),vehicles=[vehicle]))),now_fn=lambda:now)
        result=service.search("Alpha","Beta")
        assert result["options"][0]["live_identity_verified"] is True
        assert result["options"][0]["live"]["vehicles"][0]["local_trip_id"]=="t5"


@pytest.mark.parametrize("live_trips,stale_trips,expected",[
    ({"t1","t2"},set(),{"t1":"live","t2":"live"}),
    ({"t1"},set(),{"t1":"live","t2":"scheduled"}),
    ({"t2"},set(),{"t1":"scheduled","t2":"live"}),
    (set(),set(),{"t1":"scheduled","t2":"scheduled"}),
    ({"t1","t2"},{"t1"},{"t1":"scheduled","t2":"live"}),
    ({"t1","t2"},{"t2"},{"t1":"live","t2":"scheduled"}),
])
def test_transfer_live_classification_is_per_leg_and_staleness_is_respected(live_trips,stale_trips,expected):
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        records=[]
        for trip,route,stop,seq in (("t1","r1","a",1),("t2","r2","b",1)):
            if trip not in live_trips: continue
            timestamp=now.astimezone(timezone.utc)-(timedelta(seconds=121) if trip in stale_trips else timedelta(seconds=2))
            records.append(LiveVehicle(source="fixture",route_id=route,trip_id=trip,vehicle_id=trip,
                latitude=12,longitude=77,position_timestamp=timestamp,gps_fix_age_seconds=121 if trip in stale_trips else 2,
                current_stop_id=stop,current_stop_sequence=seq,start_date="20261212"))
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),vehicles=records))),now_fn=lambda:now)
        transfer=next(x for x in service.search("Alpha","Gamma",max_transfers=1)["options"] if x["transfers"]==1)
        status={leg["trip_id"]:leg["classification"] for leg in transfer["legs"]}
        assert status==expected
        assert transfer["classification"]=="scheduled"
        assert transfer["live_identity_verified"] is False


def test_transfer_live_without_trip_identity_or_with_wrong_direction_is_not_verified():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        records=[LiveVehicle(source="fixture",route_id="r1",trip_id=None,vehicle_id="missing-id",
            latitude=12,longitude=77,position_timestamp=now.astimezone(timezone.utc),gps_fix_age_seconds=1,
            current_stop_id="a",current_stop_sequence=1,start_date="20261212"),
            LiveVehicle(source="fixture",route_id="r2",trip_id="t2",vehicle_id="wrong-seq",
            latitude=12,longitude=77,position_timestamp=now.astimezone(timezone.utc),gps_fix_age_seconds=1,
            current_stop_id="b",current_stop_sequence=9,start_date="20261212")]
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),vehicles=records))),now_fn=lambda:now)
        transfer=next(x for x in service.search("Alpha","Gamma",max_transfers=1)["options"] if x["transfers"]==1)
        assert all(leg["classification"]=="scheduled" for leg in transfer["legs"])
        assert transfer["classification"]=="scheduled"


@pytest.mark.parametrize("stale_trip,expected_status",[("t1","stale"),("t2","stale")])
def test_stale_trip_update_on_either_transfer_leg_is_rejected(stale_trip,expected_status):
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        records=[]
        for trip,route,stop,seq in (("t1","r1","a",1),("t2","r2","b",1)):
            stamp=now.astimezone(timezone.utc)-(timedelta(seconds=121) if trip==stale_trip else timedelta(seconds=2))
            records.append(LiveArrival(source="fixture",route_id=route,trip_id=trip,stop_id=stop,
                stop_sequence=seq,predicted_arrival=now.astimezone(timezone.utc)+timedelta(minutes=5),
                trip_update_timestamp=stamp,trip_update_age_seconds=(121 if trip==stale_trip else 2)))
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now.astimezone(timezone.utc),arrivals=records))),now_fn=lambda:now)
        transfer=next(x for x in service.search("Alpha","Gamma",max_transfers=1)["options"] if x["transfers"]==1)
        target=next(x for x in transfer["legs"] if x["trip_id"]==stale_trip)
        assert target["live"]["status"]==expected_status
        assert target["live"]["arrivals"]==[]
        assert target["classification"]=="scheduled"
        assert transfer["classification"]=="scheduled"


@pytest.mark.parametrize("age_seconds,expected",[(120,True),(121,False)])
def test_live_record_freshness_uses_two_minute_limit(age_seconds,expected):
    now=datetime(2026,12,12,7,0,tzinfo=timezone.utc)
    timestamp=now-timedelta(seconds=age_seconds)
    vehicle=LiveVehicle(source="fixture",vehicle_id="bus",latitude=12,longitude=77,
        position_timestamp=timestamp,gps_fix_age_seconds=age_seconds)
    arrival=LiveArrival(source="fixture",trip_id="trip",route_id="route",stop_id="stop",
        predicted_arrival=now+timedelta(minutes=5),trip_update_timestamp=timestamp,
        trip_update_age_seconds=age_seconds)

    assert JourneyService._is_vehicle_fresh(vehicle,now) is expected
    assert JourneyService._is_arrival_fresh(arrival,now) is expected


def test_plan_api_and_gemini_plan_tool_use_same_journey_service_results(monkeypatch):
    from app import main
    from app.agent.tools import TransitToolRegistry, PlanJourneyInput
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime(2026,12,12,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=lambda:now)
        monkeypatch.setattr(main,"journey_service",service)
        api=TestClient(main.app).post("/journeys",json={"origin":"Alpha","destination":"Gamma",
            "max_transfers":1,"max_transfer_wait_minutes":30}).json()
        tool=TransitToolRegistry(service,now_fn=lambda:now).plan_journey(PlanJourneyInput(
            origin="Alpha",destination="Gamma",max_transfers=1,max_transfer_wait_minutes=30))
        assert tool["status"]=="ok"
        assert tool["data"]["journey_search"]["options"]==api["options"]


def test_vehicle_sequence_in_opposite_direction_is_not_matched():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        # This sequence is absent from every imported r1 pattern.
        vehicle=LiveVehicle(source="fixture",route_id="r1",vehicle_id="wrong-direction",
            latitude=12.01,longitude=77.01,position_timestamp=now,gps_fix_age_seconds=1,
            current_stop_id="a",current_stop_sequence=9)
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,vehicles=[vehicle]))))
        option=service.search("Alpha","Beta")["options"][0]
        assert option["live"]["vehicles"]==[]


def test_api_endpoints_return_live_scheduled_unavailable_and_stop_route_results(monkeypatch):
    from app import main
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        vehicle = LiveVehicle(source="fixture", route_id="r1", vehicle_id="bus",
            latitude=12.01, longitude=77.01, position_timestamp=now, gps_fix_age_seconds=2,
            current_stop_id="a", current_stop_sequence=1)
        arrival = LiveArrival(source="fixture", route_id="r1", trip_id="unknown-trip", stop_id="a",
            stop_sequence=1, predicted_arrival=now, trip_update_timestamp=now,
            trip_update_age_seconds=1, vehicle_id="bus")
        live_service = JourneyService(str(db), IdRegistry(mapping),
            LiveSnapshotCache(FakeClient(feeds(now, arrivals=[arrival], vehicles=[vehicle]))))
        monkeypatch.setattr(main, "journey_service", live_service)
        client = TestClient(main.app)
        live = client.post("/journeys", json={"origin":"Alpha","destination":"Beta"})
        assert live.status_code == 200
        assert live.json()["live_data"] is False
        assert live.json()["options"][0]["data_type"] == "scheduled_gtfs"
        assert live.json()["options"][0]["live"]["arrivals"][0]["trip_id_mapping"] == "UNMATCHED"
        stop_arrivals=client.get("/live/arrivals", params={"stop":"Alpha"}).json()
        assert stop_arrivals["arrivals"]==[] and stop_arrivals["unverified_prediction_count"]==1
        assert client.get("/live/routes/r1/vehicles").json()["vehicles"][0]["vehicle_id"] == "bus"
        scheduled = client.post("/journeys/scheduled", json={"origin":"Alpha","destination":"Beta"})
        assert scheduled.status_code == 200 and scheduled.json()["scheduled_fallback"] is True

        failed_feeds = feeds(now, status="unavailable")
        monkeypatch.setattr(main, "journey_service", JourneyService(str(db), IdRegistry(mapping),
            LiveSnapshotCache(FakeClient(failed_feeds))))
        unavailable = client.post("/journeys", json={"origin":"Alpha","destination":"Beta"})
        assert unavailable.status_code == 200
        assert unavailable.json()["options"][0]["live"]["status"] == "unavailable"
        assert unavailable.json()["classification"] == "unavailable"
        assert unavailable.json()["options"][0]["data_type"] == "scheduled_gtfs"

        stale_feeds = feeds(now, status="stale")
        monkeypatch.setattr(main, "journey_service", JourneyService(str(db), IdRegistry(mapping),
            LiveSnapshotCache(FakeClient(stale_feeds))))
        stale = client.post("/journeys", json={"origin":"Alpha","destination":"Beta"})
        assert stale.status_code == 200
        assert stale.json()["classification"] == "unavailable"
        assert stale.json()["options"][0]["live"]["status"] == "stale"


def test_journey_deadline_keeps_prefetched_live_board_and_marks_partial(tmp_path,monkeypatch):
    db,mapping=make_fixture(tmp_path)
    class Client:
        request_budget=None
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=True,
        reclaim_departures_client=Client())
    board={"status":"available","arrivals":[{"route_name":"10","eta_value":2}]}
    monkeypatch.setattr(service,"arrivals_at",lambda _stop:board)
    def slow_live_matching(*args,**kwargs):
        time.sleep(1.05)
        return []
    monkeypatch.setattr(service,"_live_first_bus_continuations",slow_live_matching)
    monkeypatch.setenv("BMTC_JOURNEY_DEADLINE_SECONDS","1")
    result=service.search("Alpha","Beta",max_transfers=0)
    assert result["live_stop_board"]["status"]==board["status"]
    assert result["live_stop_board"]["arrivals"][0]["route_name"]=="10"
    assert "journey_check" not in board["arrivals"][0]
    assert result["candidate_limits"]["time_budget_exceeded"] is True
    assert result["candidate_limits"]["limit_hit"]=="overall_deadline"


def test_debug_live_rejects_is_disabled_by_default_and_returns_safe_fields(monkeypatch):
    from app import main
    from types import SimpleNamespace
    monkeypatch.delenv("BMTC_DEBUG",raising=False)
    client=TestClient(main.app)
    assert client.get("/debug/live-rejects",params={"stop":"Alpha","destination":"Beta"}).status_code==404
    monkeypatch.setenv("BMTC_DEBUG","1")
    monkeypatch.setattr(main,"journey_service",SimpleNamespace(search=lambda *args,**kwargs:{
        "origin":"Alpha","destination":"Beta","live_stop_board":{"arrivals":[{
            "route_name":"10","towards":"Beta","direction_status":"headsign_matched_gtfs",
            "journey_check":{"reject_reason":"no_feasible_path"},"registration":"redacted"}]}}))
    response=client.get("/debug/live-rejects",params={"stop":"Alpha","destination":"Beta"})
    assert response.status_code==200
    assert response.json()["arrivals"]==[{"route_label":"10","towards":"Beta",
        "direction_status":"headsign_matched_gtfs","reject_reason":"no_feasible_path"}]


def test_direction_diagnostics_separate_toward_path_failure_from_away_vehicle(tmp_path,monkeypatch):
    db,mapping=make_fixture(tmp_path)
    class Client:
        request_budget=None
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=True,
        reclaim_departures_client=Client())
    board={"status":"available","arrivals":[{"route_name":"10","route_id":"r1",
        "vehicle_id":"bus-a","registration":"bus-a","direction_status":"headsign_matched_gtfs",
        "route_mapping":{"confidence":"VERIFIED","stop_sequence":[
            {"local_stop_id":"a"},{"local_stop_id":"b"}]}}]}
    monkeypatch.setattr(service,"arrivals_at",lambda _stop:board)
    monkeypatch.setattr(service,"_live_first_bus_continuations",lambda *args,**kwargs:[])
    result=service.search("Alpha","Gamma",max_transfers=0)
    check=result["live_stop_board"]["arrivals"][0]["journey_check"]
    assert check["status"]=="no_feasible_journey"
    assert check["direction_relation"]=="toward_destination"
    assert check["reject_reason"]=="no_feasible_path"


def test_direction_diagnostics_mark_geometry_away_bus_without_stubbing_continuations(tmp_path,monkeypatch):
    db,mapping=make_fixture(tmp_path)
    with sqlite3.connect(db) as connection:
        connection.execute("INSERT INTO stops VALUES(?,?,?,?)",
            ("west-target","West Target",11.9,76.9))
    class Client:
        request_budget=None
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=True,
        reclaim_departures_client=Client())
    arrival={"route_name":"10","route_id":"r1","live_route_id":"live-r1",
        "vehicle_id":"bus-westbound","registration":"bus-westbound","stop_id":"a",
        "eta_value":2,"eta_unit":"minutes","age_seconds":5,"verification_level":"route_level",
        "direction_status":"headsign_matched_gtfs",
        "route_mapping":{"confidence":"VERIFIED","local_route_id":"r1",
            "live_route_id":"live-r1","live_origin_stop_id":"a",
            "stop_sequence":[{"local_stop_id":stop_id} for stop_id in ("p","a","b","q")]}}
    board={"status":"available","arrivals":[arrival]}
    monkeypatch.setattr(service,"arrivals_at",lambda _stop:board)

    result=service.search("Alpha","West Target",max_transfers=0)

    check=result["live_stop_board"]["arrivals"][0]["journey_check"]
    assert check["status"]=="no_feasible_journey"
    assert check["direction_relation"]=="away_from_destination"
    assert check["reject_reason"]=="away_from_destination"


def test_route_sequence_mismatch_yields_scheduled_api_result():
    from app import main
    with tempfile.TemporaryDirectory() as temp:
        db, mapping = make_fixture(Path(temp))
        now = datetime.now(timezone.utc)
        wrong_direction = LiveArrival(source="fixture",route_id="r1",trip_id="wrong-dir",stop_id="b",
            stop_sequence=99,predicted_arrival=now,trip_update_timestamp=now,trip_update_age_seconds=1)
        service = JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,arrivals=[wrong_direction]))))
        old=main.journey_service
        main.journey_service=service
        try:
            response=TestClient(main.app).post("/journeys",json={"origin":"Alpha","destination":"Beta"})
        finally:
            main.journey_service=old
        assert response.status_code==200
        assert response.json()["classification"]=="scheduled"
        assert response.json()["options"][0]["live"]["status"]=="no_matching_live_records"


def test_new_trip_without_sequence_uses_exact_stop_and_ordered_route_evidence():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        update=LiveArrival(source="fixture",route_id="r1",trip_id="new-r1-bus",stop_id="b",
            stop_sequence=None,predicted_arrival=now,trip_update_timestamp=now,
            trip_update_age_seconds=2,vehicle_id="bus")
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,arrivals=[update]))))
        option=service.search("Alpha","Beta")["options"][0]
        assert option["classification"]=="scheduled"
        assert option["live_identity_verified"] is False
        assert option["live"]["arrivals"][0]["stop_id"]=="b"


def test_mapped_trip_from_another_route_is_rejected():
    with tempfile.TemporaryDirectory() as temp:
        db,mapping=make_fixture(Path(temp)); now=datetime.now(timezone.utc)
        wrong_trip=LiveVehicle(source="fixture",route_id="r1",trip_id="t2",vehicle_id="wrong-trip",
            latitude=12.01,longitude=77.01,position_timestamp=now,gps_fix_age_seconds=1,
            current_stop_id="a",current_stop_sequence=1)
        service=JourneyService(str(db),IdRegistry(mapping),LiveSnapshotCache(FakeClient(
            feeds(now,vehicles=[wrong_trip]))))
        option=service.search("Alpha","Beta")["options"][0]
        assert option["live"]["vehicles"]==[]
        assert option["live_identity_verified"] is False


def test_cache_concurrent_requests_and_failure_recovery(monkeypatch):
    import threading
    import app.transit.journey_service as service_module
    with tempfile.TemporaryDirectory():
        now = datetime.now(timezone.utc)
        client = FakeClient(feeds(now, status="unavailable"))
        cache = LiveSnapshotCache(client)
        responses = []
        threads = [threading.Thread(target=lambda: responses.append(cache.get())) for _ in range(8)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        assert len(responses) == 8
        assert client.calls == 3

        ticks = iter([0,0,16,16])
        monkeypatch.setattr(service_module.time, "monotonic", lambda: next(ticks))
        class RecoveringClient:
            def __init__(self): self.calls = 0; self.refreshes = 0
            def get_status(self):
                self.refreshes += 1
                return FeedStatus(source="fixture",retrieved_at=now,generated_at=now,input_age_seconds=0,
                    newest_fix_age_seconds=0,ok=self.refreshes>1,
                    status="available" if self.refreshes>1 else "unavailable")
            def get_vehicle_positions(self):
                self.calls += 1
                return FeedResult(source="fixture",retrieved_at=now,feed_timestamp=now,feed_version="x",
                    status="unavailable" if self.calls == 1 else "available")
            def get_trip_updates(self):
                return FeedResult(source="fixture",retrieved_at=now,feed_timestamp=now,feed_version="x",
                    status="unavailable" if self.calls == 1 else "available")
        recovering = RecoveringClient()
        recovering_cache = LiveSnapshotCache(recovering)
        first = recovering_cache.get()
        assert first["vehicles"].status == "unavailable"
        second = recovering_cache.get()
        assert second["vehicles"].status == "available"
        assert recovering.calls == 2

        monkeypatch.undo()
        class RaisingClient:
            calls=0
            def get_status(self):
                self.calls+=1
                raise OSError("offline")
        raising=RaisingClient()
        failed_cache=LiveSnapshotCache(raising)
        failed1=failed_cache.get(); failed2=failed_cache.get()
        assert failed1 is failed2
        assert failed1["status"].status=="unavailable"
        assert raising.calls==1


def test_phase8_real_feed_sample_parses_as_historical_genuine_data():
    fixture = json.loads((Path(__file__).parent / "fixtures/reclaim_city_real_sample.json").read_text())
    current = datetime.fromtimestamp(int(fixture["feeds"]["vehicle_positions"]["header"]["timestamp"]), timezone.utc)
    vehicle_feed = fixture["feeds"]["vehicle_positions"]
    update_feed = fixture["feeds"]["trip_updates"]
    vehicles = parse_vehicle_positions({"header": vehicle_feed["header"], "entity": [vehicle_feed["entity"]]}, now=current)
    updates = parse_trip_updates({"header": update_feed["header"], "entity": [update_feed["entity"]]}, now=current)
    vehicle = vehicles.records[0]
    arrivals = updates.records
    assert vehicles.status == updates.status == "available"
    assert vehicle.route_id == "BMTC:76cc672bf8bc"
    assert vehicle.trip_id == "Fk40DcsN:59Qf9Rrv"
    assert vehicle.latitude == 12.83364 and vehicle.longitude == 77.68001
    assert vehicle.gps_fix_age_seconds == 104
    assert any(a.stop_id == "hJXilkKA" and a.stop_sequence == 15 for a in arrivals)
    assert any(a.stop_id == "lBIC04me" and a.stop_sequence == 29 and a.delay_seconds == -294 for a in arrivals)
