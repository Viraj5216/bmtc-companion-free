import sqlite3
import json
from datetime import datetime,timedelta,timezone
from pathlib import Path

from app.transit.live_variant_matcher import EtaUnitCalibrator, GTFSVariantIndex, VehicleVariantMatcher, normalize_route_label

SYNTHETIC=Path(__file__).parent/"fixtures/live/synthetic_variant_tracks.json"


def test_default_service_defers_large_variant_index_until_live_lookup(monkeypatch):
    import app.transit.journey_service as journey_service
    project=Path(__file__).resolve().parents[1]
    monkeypatch.setenv("BMTC_DATABASE",str(project/"data/bmtc.sqlite"))
    monkeypatch.setenv("BMTC_ID_MAP",str(project/"data/mappings/reclaim_city_ids.json"))
    def unexpected_index(_database):
        raise AssertionError("variant index should be created on the first live lookup")
    monkeypatch.setattr(journey_service,"GTFSVariantIndex",unexpected_index)
    service=journey_service.make_default_service()
    assert service.variant_matcher is None


def _variant_db(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE routes(route_id TEXT PRIMARY KEY,short_name TEXT,long_name TEXT);
        CREATE TABLE stops(stop_id TEXT PRIMARY KEY,name TEXT,lat REAL,lon REAL);
        CREATE TABLE trips(trip_id TEXT PRIMARY KEY,route_id TEXT,direction_id TEXT);
        CREATE TABLE stop_times(trip_id TEXT,seq INTEGER,stop_id TEXT,arrival TEXT,departure TEXT,PRIMARY KEY(trip_id,seq));
        INSERT INTO routes VALUES('r-main','600-F','Synthetic Trunk');
        INSERT INTO routes VALUES('r-branch','600 F','Synthetic Branch');
        INSERT INTO routes VALUES('r-other','600-FX','Different Label');
        INSERT INTO stops VALUES('a','Stop A',0.0,0.0);
        INSERT INTO stops VALUES('b','Stop B',0.0,0.01);
        INSERT INTO stops VALUES('c','Stop C',0.0,0.02);
        INSERT INTO stops VALUES('d','Stop D',0.01,0.02);
        INSERT INTO trips VALUES('t1','r-main','0');
        INSERT INTO trips VALUES('t2','r-main','0');
        INSERT INTO trips VALUES('t3','r-main','1');
        INSERT INTO trips VALUES('t4','r-branch','0');
        INSERT INTO trips VALUES('t5','r-other','0');
        INSERT INTO stop_times VALUES('t1',1,'a','08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t1',2,'b','08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t1',3,'c','08:20:00','08:20:00');
        INSERT INTO stop_times VALUES('t2',1,'a','08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t2',2,'b','08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t2',3,'c','08:20:00','08:20:00');
        INSERT INTO stop_times VALUES('t3',1,'c','08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t3',2,'b','08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t3',3,'a','08:20:00','08:20:00');
        INSERT INTO stop_times VALUES('t4',1,'a','08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t4',2,'b','08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t4',3,'d','08:20:00','08:20:00');
        INSERT INTO stop_times VALUES('t5',1,'a','08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t5',2,'d','08:10:00','08:10:00');
        """)


def test_route_label_normalization_only_removes_punctuation_and_spacing():
    assert normalize_route_label("600F")==normalize_route_label("600-F")==normalize_route_label("600 F")
    assert normalize_route_label("600-FX")!=normalize_route_label("600-F")


def test_variant_candidates_collapse_identical_trip_patterns_but_keep_direction_and_branch(tmp_path):
    path=tmp_path/"variants.sqlite"
    _variant_db(path)
    index=GTFSVariantIndex(str(path))
    candidates=index.candidates("600 F")
    assert len(candidates)==3
    main_forward=next(item for item in candidates if item.route_id=="r-main" and item.direction_id=="0")
    assert main_forward.trip_ids==("t1","t2")
    assert main_forward.pattern_key==("a","b","c")
    assert main_forward.variant_id
    assert {item.pattern_key for item in candidates}=={
        ("a","b","c"),("c","b","a"),("a","b","d")}


def test_variant_index_loads_only_requested_routes(tmp_path,monkeypatch):
    path=tmp_path/"lazy-variants.sqlite"
    _variant_db(path)
    loaded=[]
    original=GTFSVariantIndex._load
    def track_load(self,route_id):
        loaded.append(route_id)
        return original(self,route_id)
    monkeypatch.setattr(GTFSVariantIndex,"_load",track_load)
    index=GTFSVariantIndex(str(path))
    assert loaded==[]
    assert index.candidates("600-F")
    assert set(loaded)=={"r-main","r-branch"}
    index.candidates("600-F")
    assert len(loaded)==2
    assert index.stop_ids_for_name("Stop A")=={"a"}
    assert index._route_variants.cache_info().maxsize==24


def test_variant_index_streams_stop_times_without_fetching_entire_table(tmp_path, monkeypatch):
    path=tmp_path/"variants.sqlite"
    _variant_db(path)
    real_connect=sqlite3.connect

    class StreamingRows:
        def __init__(self, cursor):
            self.cursor=cursor
        def __iter__(self):
            return self
        def __next__(self):
            return next(self.cursor)
        def fetchall(self):
            raise AssertionError("GTFS stop times must be streamed")

    class StreamingConnection:
        def __init__(self, database):
            self.connection=real_connect(database)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return self.connection.__exit__(*args)
        def execute(self, query, *args):
            if "JOIN stop_times" in query:
                assert "ORDER BY r.route_id,t.direction_id,t.trip_id,st.seq" in query
                assert "WHERE r.route_id=?" in query
            return StreamingRows(self.connection.execute(query, *args))

    monkeypatch.setattr("app.transit.live_variant_matcher.sqlite3.connect", StreamingConnection)
    index=GTFSVariantIndex(str(path))
    main_forward=next(item for item in index.candidates("600-F")
                      if item.route_id=="r-main" and item.direction_id=="0")
    assert main_forward.trip_ids==("t1","t2")
    assert main_forward.scheduled_starts==(("t1","08:00:00"),("t2","08:00:00"))


def test_exact_route_id_mapping_beats_same_name_sibling_routes(tmp_path):
    path=tmp_path/"variants.sqlite"
    _variant_db(path)
    index=GTFSVariantIndex(str(path))
    mapped=index.candidates("600-F",live_route_id="live-x",exact_live_route_map={"live-x":"r-branch"})
    assert {item.route_id for item in mapped}=={"r-branch"}


def test_literal_gtfs_route_id_is_used_without_name_only_guess(tmp_path):
    path=tmp_path/"variants.sqlite"
    _variant_db(path)
    index=GTFSVariantIndex(str(path))
    mapped=index.candidates("not a matching label",live_route_id="r-main")
    assert {item.route_id for item in mapped}=={"r-main"}


def _track_db(path):
    fixture=json.loads(SYNTHETIC.read_text())
    assert fixture["fixture_type"]=="synthetic_only"
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE routes(route_id TEXT PRIMARY KEY,short_name TEXT,long_name TEXT);
        CREATE TABLE stops(stop_id TEXT PRIMARY KEY,name TEXT,lat REAL,lon REAL);
        CREATE TABLE trips(trip_id TEXT PRIMARY KEY,route_id TEXT,direction_id TEXT);
        CREATE TABLE stop_times(trip_id TEXT,seq INTEGER,stop_id TEXT,arrival TEXT,departure TEXT,PRIMARY KEY(trip_id,seq));
        """)
        for route in fixture["routes"]:
            db.execute("INSERT OR IGNORE INTO routes VALUES(?,?,?)",(route["route_id"],route["short_name"],route["long_name"]))
            db.execute("INSERT INTO trips VALUES(?,?,?)",(route["trip_id"],route["route_id"],route["direction_id"]))
            db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
                (route["trip_id"],index+1,stop_id,"08:00:00","08:00:00")
                for index,stop_id in enumerate(route["stops"])])
        db.executemany("INSERT INTO stops VALUES(?,?,?,?)",[
            (stop["id"],stop["name"],stop["lat"],stop["lon"]) for stop in fixture["stops"]])
    return fixture


def _now(): return datetime(2026,1,1,12,1,tzinfo=timezone.utc)


def test_shared_trunk_is_ambiguous_then_branch_and_direction_resolve(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    trunk=matcher.match(fixture["observations"]["shared_trunk"][0],now=_now())
    assert trunk["confidence"]=="ambiguous"
    assert len(trunk["remaining_candidates"])==2
    first,second=fixture["observations"]["branch_resolved"]
    matcher.match(first,now=_now())
    resolved=matcher.match(second,now=_now())
    assert resolved["confidence"]=="verified_direction"
    assert len(resolved["remaining_candidates"])==1
    assert resolved["remaining_candidates"][0]["ordered_stop_ids"]==["a","b","c","e"]
    assert "progress_increased_between_polls" in resolved["remaining_candidates"][0]["evidence"]


def test_two_buses_same_label_opposite_directions_match_distinct_sequences(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    forward,reverse=fixture["observations"]["opposite_directions"]
    f=matcher.match(forward,now=_now()); r=matcher.match(reverse,now=_now())
    assert {item["direction_id"] for item in f["remaining_candidates"]}=={"0"}
    assert r["confidence"]=="verified_direction"
    assert {item["direction_id"] for item in r["remaining_candidates"]}=={"1"}


def test_heading_alone_is_not_enough_to_verify_direction(tmp_path):
    _track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    eastbound={"vehicle_id":"heading-east","route_name":"Line X","latitude":12.0,
        "longitude":77.0005,"bearing":90,"gps_timestamp":"2026-01-01T12:00:00Z"}
    westbound={**eastbound,"vehicle_id":"heading-west","bearing":270}

    east=matcher.match(eastbound,now=_now())
    west=matcher.match(westbound,now=_now())

    assert east["direction_verified"] is False
    assert east["confidence"] in {"likely","ambiguous"}
    assert west["direction_verified"] is False
    assert west["confidence"] in {"likely","ambiguous"}
    assert east["remaining_candidates"]
    assert west["remaining_candidates"]
    assert "vehicle_bearing_matches_pattern_direction" in west["reasons"]


def test_stale_and_far_off_records_never_verify_a_variant(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    stale=matcher.match(fixture["observations"]["stale"],now=_now())
    far=matcher.match(fixture["observations"]["far_off_pattern"],now=_now())
    assert stale["confidence"]=="unknown" and stale["gps_fresh"] is False
    assert far["confidence"]=="unknown" and far["remaining_candidates"]==[]
    assert far["rejected_candidates"][0]["reason"]=="gps_off_pattern"


def test_backward_vehicle_progress_rejects_direction_candidate(tmp_path):
    _track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    first={"vehicle_id":"backwards","route_name":"Line X","latitude":12.0,"longitude":77.0008,
        "next_stop_name":"Stop B","gps_timestamp":"2026-01-01T12:00:00Z"}
    second={**first,"longitude":77.0002,"gps_timestamp":"2026-01-01T12:00:20Z"}
    matcher.match(first,now=_now()); result=matcher.match(second,now=_now())
    assert result["confidence"]=="unknown"
    assert any(item["reason"]=="vehicle_progressed_backwards" for item in result["rejected_candidates"])


def test_downstream_guarantee_distinguishes_all_some_and_none(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    observation=fixture["observations"]["shared_trunk"][0]
    matched=matcher.match(observation,now=_now())
    assert matched["direction_verified"] is True
    some=matcher.downstream_guarantee(matched,"Stop B","Stop E")
    all_shared=matcher.downstream_guarantee(matched,"Stop B","Stop C")
    none=matcher.downstream_guarantee(matched,"Stop D","Stop A")
    assert some["guarantee"]=="serves_some_matching_variants"
    assert some["claim_allowed"] is False
    assert all_shared["guarantee"]=="serves_all_matching_variants"
    assert all_shared["claim_allowed"] is True
    assert none["guarantee"]=="does_not_serve_target"


def test_unique_branch_variant_guarantees_its_downstream_stop(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    observation={**fixture["observations"]["shared_trunk"][0],"to_name":"Stop E"}
    matched=matcher.match(observation,now=_now())
    assert len(matched["remaining_candidates"])==1
    guarantee=matcher.downstream_guarantee(matched,"Stop C","Stop E")
    assert guarantee["guarantee"]=="serves_all_matching_variants"
    assert guarantee["claim_allowed"] is True


def test_verified_reclaim_trip_hint_narrows_matching_vehicle_variant(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    observation={**fixture["observations"]["shared_trunk"][0],"reclaim_trip_identity":{
        "evidence_status":"verified_in_source","local_trip_id":"sx-branch",
        "local_stop_id":"b","current_stop_sequence":2,
        "evidence_label":"trip inferred by Reclaim City"}}
    matched=matcher.match(observation,now=_now())
    assert len(matched["remaining_candidates"])==1
    assert matched["trip_identity"]["status"]=="matched"
    assert matched["remaining_candidates"][0]["trip_ids"]==["sx-branch"]
    assert matched["direction_verified"] is True
    assert "current_stop_sequence_matches_pattern" in matched["reasons"]
    assert "trip_inferred_by_reclaim_city_exact_vehicle_id" in matched["reasons"]


def test_eta_calibrator_confirms_only_repeated_minute_or_second_countdowns():
    minute=EtaUnitCalibrator()
    second=EtaUnitCalibrator()
    base=datetime(2026,1,1,12,0,tzinfo=timezone.utc)
    minute_results=[minute.observe("bus-min",value,base.replace(second=0)+timedelta(seconds=offset))
        for value,offset in ((12,0),(11,60),(10,120))]
    second_results=[second.observe("bus-sec",value,base+timedelta(seconds=offset))
        for value,offset in ((720,0),(660,60),(600,120))]
    assert minute_results[-1]["unit"]=="minutes" and minute_results[-1]["sample_size"]==3
    assert second_results[-1]["unit"]=="seconds" and second_results[-1]["sample_size"]==3


def test_eta_calibrator_leaves_unconfirmed_value_unknown_and_recognizes_timestamp():
    calibrator=EtaUnitCalibrator()
    base=datetime(2026,1,1,12,0,tzinfo=timezone.utc)
    pending=calibrator.observe("unknown",85,base)
    timestamp=calibrator.observe("timestamp",(base+timedelta(minutes=4)).isoformat(),base)
    assert pending["status"]=="pending" and pending["unit"] is None
    assert timestamp["unit"]=="timestamp" and timestamp["status"]=="confirmed"


def test_vehicle_moving_away_after_boarding_stop_never_gets_downstream_claim(tmp_path):
    _track_db(tmp_path/"tracks.sqlite")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    first={"vehicle_id":"synthetic-away","route_name":"Line X","latitude":12.0,"longitude":77.0022,
        "next_stop_name":"Stop D","gps_timestamp":"2026-01-01T12:00:00Z"}
    second={**first,"longitude":77.0028,"gps_timestamp":"2026-01-01T12:00:20Z"}
    matcher.match(first,now=_now())
    result=matcher.match(second,now=_now())
    proof=matcher.downstream_guarantee(result,"Stop B","Stop D")
    assert proof["guarantee"]=="unknown"
    assert proof["claim_allowed"] is False
    assert proof["reason"]=="vehicle_has_passed_boarding_stop_on_a_matching_variant"


def test_downstream_matching_uses_resolved_stop_ids_when_names_repeat(tmp_path):
    fixture=_track_db(tmp_path/"tracks.sqlite")
    with sqlite3.connect(tmp_path/"tracks.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('e2','Stop E',12.0011,77.0021)")
    matcher=VehicleVariantMatcher(GTFSVariantIndex(str(tmp_path/"tracks.sqlite")))
    observed={**fixture["observations"]["shared_trunk"][0],"to_name":"Stop E"}
    matched=matcher.match(observed,now=_now())
    by_exact_id=matcher.downstream_guarantee(matched,"Stop C","Stop E",
        boarding_stop_ids=["c"],target_stop_ids=["e2"])
    assert by_exact_id["guarantee"]=="does_not_serve_target"
    assert by_exact_id["claim_allowed"] is False
