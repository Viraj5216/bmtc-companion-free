import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.agent.tools import PlanJourneyInput, TransitToolRegistry
from app.transit.journey_service import IdRegistry, JourneyService, make_default_service


NOW = datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc)


def make_db(path: Path):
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
        CREATE TABLE shapes(shape_id TEXT,seq INTEGER,lat REAL,lon REAL);
        INSERT INTO routes VALUES('r1','10','Alpha-Beta');
        INSERT INTO routes VALUES('r2','10','Gamma-Alpha');
        INSERT INTO stops VALUES('a','Alpha',12.0,77.0);
        INSERT INTO stops VALUES('b','Beta',12.1,77.1);
        INSERT INTO stops VALUES('c','Gamma',12.2,77.2);
        INSERT INTO trips VALUES('t1','r1','svc','0',NULL);
        INSERT INTO trips VALUES('t2','r2','svc','1',NULL);
        INSERT INTO service_calendar VALUES('svc',1,1,1,1,1,1,1,'20200101','20301231');
        INSERT INTO stop_times VALUES('t1','a',1,'08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t1','b',2,'08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t1','c',3,'08:20:00','08:20:00');
        INSERT INTO stop_times VALUES('t2','c',1,'08:00:00','08:00:00');
        INSERT INTO stop_times VALUES('t2','b',2,'08:10:00','08:10:00');
        INSERT INTO stop_times VALUES('t2','a',3,'08:20:00','08:20:00');
        """)
    mapping=path.with_name("ids.json")
    mapping.write_text(json.dumps({"sources":{},"routes":{},"stops":{},"trips":{}}))
    return mapping


def test_production_service_registers_reclaim_gps_and_stop_board(tmp_path,monkeypatch):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    monkeypatch.setenv("BMTC_DATABASE",str(tmp_path/"bmtc.sqlite"))
    monkeypatch.setenv("BMTC_ID_MAP",str(mapping))
    service=make_default_service()

    assert service.live_source_selector.order==["reclaim_city"]
    assert set(service.live_sources)=={"reclaim_city"}
    assert service.live_sources["reclaim_city"].snapshot_cache is not None
    assert service.reclaim_departures_client is not None


def test_reclaim_stop_board_returns_all_upcoming_routes_and_deduplicates_exact_plates(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    mapping_data=json.loads(mapping.read_text())
    mapping_data["sources"]["reclaim_city_static_gtfs"]={"feed_version":"20261109"}
    mapping_data["routes"]["rc-route"]={"local_id":"r1","confidence":"VERIFIED"}
    mapping.write_text(json.dumps(mapping_data))

    class Departures:
        def __init__(self): self.calls=[]
        def get_departures(self,latitude,longitude,*,now,window_minutes):
            self.calls.append((latitude,longitude,now,window_minutes))
            return ({"system":"bengaluru","source":"Bengaluru (BMTC) timetable (GTFS bengaluru.zip 20261109)",
                "stop":{"name":"Alpha","stop_ids":["a"]},
                "live":{"feed_age_s":8,"buses":[
                    {"at":"13:03","route":"600-F","route_id":"rc-route","stop_id":"a",
                     "bus":"KA01AA0001","towards":"Banashankari","trip":"timetabled","in_min":3},
                    {"at":"13:05","route":"600-F","route_id":"rc-route","stop_id":"a",
                     "bus":"KA01AA0001","towards":"Banashankari","trip":"timetabled","in_min":5},
                    {"at":"13:06","route":"353-A","route_id":"rc-other","stop_id":"a",
                     "bus":"KA01AA0002","towards":"Silk Board","trip":"extra","in_min":6},
                    {"at":"13:00","route":"old","stop_id":"a","bus":"KA01AA0003","in_min":-1},
                    {"at":"13:02","route":"wrong-stop","stop_id":"foreign","bus":"KA01AA0004","in_min":2},
                ]}},NOW)

    client=Departures()
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=client,now_fn=lambda:NOW)
    result=service.arrivals_at("Alpha")

    assert result["status"]=="available"
    assert result["source"]=="Reclaim City Bengaluru BMTC live + GTFS"
    assert [row["route_name"] for row in result["arrivals"]]==["600-F","353-A"]
    assert result["arrivals"][0]["eta_value"]==3
    assert result["arrivals"][0]["eta_unit"]=="minutes"
    assert result["arrivals"][0]["towards"]=="Banashankari"
    assert result["arrivals"][0]["route_id"]=="r1"
    assert result["arrivals"][0]["route_mapping_confidence"]=="VERIFIED"
    assert result["arrivals"][1]["trip_status"]=="extra"
    assert client.calls[0][3]==60


def test_reclaim_arrival_anchors_live_direct_option_from_exact_route_and_headsign(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    mapping_data=json.loads(mapping.read_text())
    mapping_data["sources"]["reclaim_city_static_gtfs"]={"feed_version":"20261109"}
    mapping_data["routes"]["rc-route"]={"local_id":"r1","confidence":"VERIFIED"}
    mapping_data["stops"]["rc-stop"]={"local_id":"a","confidence":"VERIFIED"}
    mapping.write_text(json.dumps(mapping_data))

    class Departures:
        def get_departures(self,*args,**kwargs):
            return ({"source":"Bengaluru (BMTC) timetable (GTFS bengaluru.zip 20261109)",
                "stop":{"name":"Alpha","stop_ids":["rc-stop"]},
                "live":{"feed_age_s":8,"buses":[{"route":"10","route_id":"rc-route",
                    "stop_id":"rc-stop","bus":"KA01AA0001","towards":"Gamma","in_min":3}]}},NOW)

    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=Departures(),now_fn=lambda:NOW)
    board=service.arrivals_at("Alpha")
    row=board["arrivals"][0]
    assert row["verification_level"]=="route_level"
    assert row["direction_status"]=="headsign_matched_gtfs"
    assert [item["local_stop_id"] for item in row["route_mapping"]["stop_sequence"]]==["a","b","c"]

    options=service._live_first_bus_continuations(
        service.planner._resolve_stop_group("Alpha"),"Gamma",{"buses":[]},NOW,
        route_eta_arrivals=board["arrivals"],max_transfers=0,
        max_transfer_wait_seconds=1800,max_walk_m=600)
    assert len(options)==1
    assert options[0]["classification"]=="route_level_live"
    assert options[0]["live_first_leg"]["boarding_eta_seconds"]==180
    assert options[0]["live_first_leg"]["registration"]=="KA01AA0001"
    assert options[0]["journey_estimate"]["destination_arrival_basis"]=="GTFS scheduled running time; not a live prediction"

    planned=service.search("Alpha","Gamma",include_transfers=False,max_transfers=0)
    live_option=next(item for item in planned["options"] if item.get("classification")=="route_level_live")
    assert live_option["live_first_leg"]["route_id"]=="r1"
    assert planned["live_stop_board"]["arrivals"][0]["registration"]=="KA01AA0001"
    assert planned["live_data"] is True


def test_verified_live_route_can_finish_with_a_bounded_walk(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('d','Delta',12.101,77.101)")
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),now_fn=lambda:NOW)
    sequence=[{"local_stop_id":stop_id,"live_stop_id":None} for stop_id in ("a","b","c")]
    arrival={"route_id":"r1","live_route_id":"verified-live-r1","route_name":"10",
        "stop_id":"a","vehicle_id":"KA01AA0001","eta_value":300,
        "eta_unit":"seconds_provisional","age_seconds":10,"verification_level":"route_level",
        "route_mapping":{"confidence":"VERIFIED","local_route_id":"r1",
            "live_route_id":"verified-live-r1","live_origin_stop_id":"a","stop_sequence":sequence}}

    options=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Delta",{"buses":[]},NOW,route_eta_arrivals=[arrival],max_transfers=0,
        max_transfer_wait_seconds=1800,max_walk_m=300)

    option=next(item for item in options if item.get("final_walk"))
    assert option["classification"]=="route_level_live"
    assert [leg["route_id"] for leg in option["legs"]]==["r1"]
    assert option["legs"][0]["destination"]["name"]=="Beta"
    assert option["destination"]["name"]=="Delta"
    assert option["final_walk"]["from_stop"]["name"]=="Beta"
    assert option["final_walk"]["to_stop"]["name"]=="Delta"
    assert 0<option["final_walk"]["distance_m"]<=300
    assert option["final_walk"]["walk_minutes"]>0
    assert option["scheduled"]["arrival_at"] > option["legs"][0]["scheduled"]["arrival_at"]


def test_ride_then_walk_uses_other_route_and_stop_names_and_selected_walk_limit(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("DELETE FROM stop_times")
        db.execute("DELETE FROM trips")
        db.execute("DELETE FROM routes")
        db.execute("DELETE FROM stops")
        db.execute("INSERT INTO routes VALUES('route-orchid','Q7','Orchid Gate-Jasmine Point')")
        db.executemany("INSERT INTO stops VALUES(?,?,?,?)",[
            ("orchid-gate","Orchid Gate",12.0,77.0),
            ("lotus-junction","Lotus Junction",12.08,77.08),
            ("jasmine-point","Jasmine Point",12.083,77.083)])
        db.execute("INSERT INTO trips VALUES('orchid-trip','route-orchid','svc','0',NULL)")
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("orchid-trip","orchid-gate",1,"08:00:00","08:00:00"),
            ("orchid-trip","lotus-junction",2,"08:10:00","08:10:00")])
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),now_fn=lambda:NOW)
    sequence=[{"local_stop_id":stop_id,"live_stop_id":None}
        for stop_id in ("orchid-gate","lotus-junction")]
    arrival={"route_id":"route-orchid","live_route_id":"live-orchid-route","route_name":"Q7",
        "stop_id":"orchid-gate","vehicle_id":"KA00ZZ0007","eta_value":120,
        "eta_unit":"seconds_provisional","age_seconds":8,"verification_level":"route_level",
        "route_mapping":{"confidence":"VERIFIED","local_route_id":"route-orchid",
            "live_route_id":"live-orchid-route","live_origin_stop_id":"orchid-gate",
            "stop_sequence":sequence}}

    def search(walk_limit):
        return service._live_first_bus_continuations(
            service.planner._resolve_stop_group("Orchid Gate"),"Jasmine Point",{"buses":[]},NOW,
            route_eta_arrivals=[arrival],max_transfers=0,max_transfer_wait_seconds=1800,
            max_walk_m=walk_limit)

    option=next(item for item in search(600) if item.get("final_walk"))
    assert option["route_name"]=="Q7"
    assert option["legs"][0]["destination"]["name"]=="Lotus Junction"
    assert option["destination"]["name"]=="Jasmine Point"
    assert 300<option["final_walk"]["distance_m"]<600
    assert "straight-line" in option["final_walk"]["label"]
    assert not any(item.get("final_walk") for item in search(300))


def test_reclaim_intermediate_headsign_maps_only_to_one_ordered_pattern(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    mapping_data=json.loads(mapping.read_text())
    mapping_data["sources"]["reclaim_city_static_gtfs"]={"feed_version":"20261109"}
    mapping_data["routes"]["rc-route"]={"local_id":"r1","confidence":"VERIFIED"}
    mapping.write_text(json.dumps(mapping_data))
    class Departures:
        def get_departures(self,*args,**kwargs):
            return ({"source":"Bengaluru (BMTC) timetable (GTFS bengaluru.zip 20261109)",
                "stop":{"name":"Alpha","stop_ids":["a"]},"live":{"feed_age_s":8,"buses":[
                    {"route":"10","route_id":"rc-route","stop_id":"a","bus":"KA01AA0001",
                     "towards":"Beta","in_min":3}]}},NOW)
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=Departures(),now_fn=lambda:NOW)
    row=service.arrivals_at("Alpha")["arrivals"][0]
    assert row["route_id"]=="r1"
    assert row["route_mapping"]["confidence"]=="VERIFIED"
    assert [item["local_stop_id"] for item in row["route_mapping"]["stop_sequence"]]==["a","b","c"]

    # A different feed version disables exact IDs, but the label plus a unique
    # ordered pattern can still establish the route direction.
    class NewVersion(Departures):
        def get_departures(self,*args,**kwargs):
            payload,received=super().get_departures(*args,**kwargs)
            payload["source"]="Bengaluru (BMTC) timetable (GTFS bengaluru.zip 20261201)"
            payload["live"]["buses"][0]["towards"]="Gamma"
            return payload,received
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=NewVersion(),now_fn=lambda:NOW)
    row=service.arrivals_at("Alpha")["arrivals"][0]
    assert row["route_mapping_confidence"]=="VERIFIED"
    assert row["route_mapping"]["mapping_method"]=="feed_route_label_towards_unique_ordered_gtfs_pattern"


def test_reclaim_intermediate_headsign_is_ambiguous_across_forward_and_reverse_patterns(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),live_enabled=False)
    diagnostics={}
    # Route 10 has Alpha→Beta→Gamma and Gamma→Beta→Alpha patterns. Given the
    # two possible boarding endpoints, Beta is downstream on both directions.
    matched=service._reclaim_gtfs_direction_from_label("10","Beta",{"a","c"},diagnostics)
    assert matched is None
    assert diagnostics["reject_reason"]=="ambiguous_multiple_patterns"


def test_reclaim_stale_stop_board_keeps_scheduled_fallback(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    class Departures:
        def get_departures(self,*args,**kwargs):
            return ({"live":{"feed_age_s":180,"buses":[]}},NOW)
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=Departures(),now_fn=lambda:NOW)
    result=service.arrivals_at("Alpha")
    assert result["status"]=="stale"
    assert result["arrivals"]==[]
    assert result["data_type"]=="scheduled_gtfs_fallback"
    assert "reclaim_live_feed_missing_or_stale"==result["error"]


def leg(route_id="r1",trip_id="t1",origin="a",destination="b"):
    return {"route_id":route_id,"route_name":"10","trip_id":trip_id,
            "origin":{"id":origin,"name":origin},"destination":{"id":destination,"name":destination}}














def test_concurrent_journey_and_stop_board_share_one_arrivals_refresh(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        now_fn=lambda:datetime(2026,12,13,7,0,tzinfo=timezone(timedelta(hours=5,minutes=30))))
    count=0
    count_lock=threading.Lock()
    def slow_lookup(stops):
        nonlocal count
        with count_lock:
            count+=1
        time.sleep(0.05)
        return {"status":"available","arrivals":[],"stop":{"name":stops[0].name}}
    service._arrivals_at_stops=slow_lookup

    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(service.arrivals_at,["Alpha","Alpha"]))

    assert count==1
    assert results[0] is results[1]












def test_verified_route_eta_without_nearby_gps_can_anchor_scheduled_continuation(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('d','Delta',12.3,77.3)")
        db.execute("INSERT INTO routes VALUES('r3','20','Beta-Delta')")
        db.execute("INSERT INTO trips VALUES('t3','r3','svc','0',NULL)")
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t3","b",1,"19:00:00","19:00:00"),("t3","d",2,"19:20:00","19:20:00")])
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    class Client:
        request_budget=None
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=Client(),now_fn=lambda:now)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1",
        "live_route_id":"discovered-live-route","live_origin_stop_id":"live-a",
        "reason":"exact_complete_ordered_gtfs_trip_sequence",
        "stop_sequence":[{"local_stop_id":local,"live_stop_id":f"live-{local}"}
                         for local in ("a","b","c")]}
    arrivals=[{"route_id":"r1","live_route_id":"discovered-live-route","route_name":"10",
        "stop_id":"a","vehicle_id":"KA01AA0001","eta_value":300,
        "eta_unit":"seconds_provisional","age_seconds":10,
        "verification_level":"route_level","route_mapping":route_mapping}]

    options=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Delta",{"buses":[]},now,route_eta_arrivals=arrivals,max_transfers=1,
        max_transfer_wait_seconds=1800,max_walk_m=300)

    option=next(item for item in options if item.get("live_first_leg"))
    assert [leg["route_id"] for leg in option["legs"]]==["r1","r3"]
    assert [leg["classification"] for leg in option["legs"]]==["route_level_live","scheduled"]
    assert option["live_first_leg"]["boarding_eta_seconds"]==300
    assert "ordered GTFS pattern" in option["live_first_leg"]["direction_basis"]
    assert option["journey_estimate"]["connection_guaranteed"] is False

    direct=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Gamma",{"buses":[]},now,route_eta_arrivals=arrivals,max_transfers=0,
        max_transfer_wait_seconds=1800,max_walk_m=300)
    direct_option=next(item for item in direct if item.get("live_first_leg"))
    assert direct_option["transfers"]==0
    assert direct_option["classification"]=="route_level_live"
    assert direct_option["scheduled"]["departure_at"] is None
    assert direct_option["live_first_leg"]["estimated_destination_arrival_at"]
    assert "not a live arrival prediction" in direct_option["live_first_leg"]["estimate_basis"]


def test_stale_or_unknown_unit_route_eta_cannot_anchor_continuation(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),now_fn=lambda:now)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1",
        "live_route_id":"discovered-live-route","live_origin_stop_id":"live-a",
        "stop_sequence":[{"local_stop_id":local,"live_stop_id":f"live-{local}"}
                         for local in ("a","b","c")]}
    base={"route_id":"r1","live_route_id":"discovered-live-route","route_name":"10",
        "stop_id":"a","vehicle_id":"KA01AA0001","eta_value":300,"age_seconds":10,
        "verification_level":"route_level","route_mapping":route_mapping}
    invalid=[{**base,"eta_unit":"unknown"},{**base,"eta_unit":"seconds_provisional","age_seconds":121}]

    options=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Gamma",{"buses":[]},now,route_eta_arrivals=invalid,max_transfers=1,
        max_transfer_wait_seconds=1800,max_walk_m=300)

    assert options==[]


def test_journey_search_uses_stop_eta_when_no_live_gps_bus_is_nearby(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('d','Delta',12.3,77.3)")
        db.execute("INSERT INTO routes VALUES('r3','20','Beta-Delta')")
        db.execute("INSERT INTO trips VALUES('t3','r3','svc','0',NULL)")
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t3","b",1,"19:00:00","19:00:00"),("t3","d",2,"19:20:00","19:20:00")])
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    class Client:
        request_budget=None
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        reclaim_departures_client=Client(),now_fn=lambda:now)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1",
        "live_route_id":"discovered-live-route","live_origin_stop_id":"live-a",
        "stop_sequence":[{"local_stop_id":local,"live_stop_id":f"live-{local}"}
                         for local in ("a","b","c")]}
    service.arrivals_at=lambda _stop:{"arrivals":[{"route_id":"r1",
        "live_route_id":"discovered-live-route","route_name":"10","stop_id":"a",
        "vehicle_id":"KA01AA0001","eta_value":300,"eta_unit":"seconds_provisional",
        "age_seconds":10,"verification_level":"route_level","route_mapping":route_mapping}]}

    result=service.search("Alpha","Delta",max_transfers=1,max_walk_m=300)

    option=next(item for item in result["options"] if item.get("live_first_leg"))
    assert [leg["route_id"] for leg in option["legs"]]==["r1","r3"]
    assert option["classification"]=="route_level_live"
    assert option["legs"][1]["classification"]=="scheduled"


def test_journey_search_checks_stop_board_without_downloading_citywide_feeds(tmp_path, monkeypatch):
    from app.transit.journey_service import LiveSnapshotCache

    mapping=make_db(tmp_path/"bmtc.sqlite")
    cache=LiveSnapshotCache(client=object())
    def unexpected_download():
        raise AssertionError("A cold journey search must not download the citywide feeds")
    monkeypatch.setattr(cache,"get",unexpected_download)
    class Client:
        request_budget=None
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),
        live_cache=cache,reclaim_city_cache=cache,reclaim_departures_client=Client(),
        now_fn=lambda:NOW)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1","live_route_id":"live-r1",
        "live_origin_stop_id":"a","stop_sequence":[{"local_stop_id":stop} for stop in ("a","b","c")]}
    monkeypatch.setattr(service,"arrivals_at",lambda _stop:{"status":"available","arrivals":[{
        "route_id":"r1","live_route_id":"live-r1","route_name":"10","stop_id":"a",
        "registration":"KA01AA0001","eta_value":3,"eta_unit":"minutes","age_seconds":10,
        "verification_level":"route_level","route_mapping":route_mapping}]})

    result=service.search("Alpha","Gamma",max_transfers=0)

    assert any(option.get("classification")=="route_level_live" for option in result["options"])
    assert result["live_stop_board"]["arrivals"][0]["journey_check"]["status"]=="journey_found"


def test_live_eta_can_expand_one_route_to_scheduled_two_leg_continuation(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('d','Delta',12.3,77.3)")
        db.execute("INSERT INTO routes VALUES('r3','20','Gamma-Delta')")
        db.execute("INSERT INTO trips VALUES('t3','r3','svc','0',NULL)")
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t3","c",1,"19:00:00","19:00:00"),("t3","d",2,"19:20:00","19:20:00")])
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),now_fn=lambda:now)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1",
        "live_route_id":"discovered-live-route","live_origin_stop_id":"live-a",
        "stop_sequence":[{"local_stop_id":local,"live_stop_id":f"live-{local}"}
                         for local in ("a","b","c")]}
    arrivals=[{"route_id":"r1","live_route_id":"discovered-live-route","route_name":"10",
        "stop_id":"a","vehicle_id":"KA01AA0001","eta_value":300,
        "eta_unit":"seconds_provisional","age_seconds":10,
        "verification_level":"route_level","route_mapping":route_mapping}]

    options=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Delta",{"buses":[]},now,route_eta_arrivals=arrivals,max_transfers=2,
        max_transfer_wait_seconds=1800,max_walk_m=300)

    option=next(item for item in options if [leg["route_id"] for leg in item["legs"]]==["r1","r3"])
    assert [leg["classification"] for leg in option["legs"]]==["route_level_live","scheduled"]
    assert option["legs"][0]["destination"]["name"]=="Gamma"
    assert option["legs"][1]["origin"]["name"]=="Gamma"
    assert option["legs"][0]["transfer_after"]["connection_guaranteed"] is False


def test_live_eta_transfer_rejects_walk_back_to_a_previously_visited_stop_group(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('d','Delta',12.3,77.3)")
        db.execute("INSERT INTO routes VALUES('r3','20','Beta-Delta')")
        db.execute("INSERT INTO trips VALUES('t3','r3','svc','0',NULL)")
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t3","b",1,"19:00:00","19:00:00"),("t3","d",2,"19:20:00","19:20:00")])
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),now_fn=lambda:now)
    route_mapping={"confidence":"VERIFIED","local_route_id":"r1",
        "live_route_id":"discovered-live-route","live_origin_stop_id":"live-a",
        "stop_sequence":[{"local_stop_id":local,"live_stop_id":f"live-{local}"}
                         for local in ("a","b","c")]}
    arrivals=[{"route_id":"r1","live_route_id":"discovered-live-route","route_name":"10",
        "stop_id":"a","vehicle_id":"KA01AA0001","eta_value":300,
        "eta_unit":"seconds_provisional","age_seconds":10,
        "verification_level":"route_level","route_mapping":route_mapping}]
    service.planner.walk_connections=lambda stop_id,max_walk_m:[("a",184,True)]

    options=service._live_first_bus_continuations(service.planner._resolve_stop_group("Alpha"),
        "Delta",{"buses":[]},now,route_eta_arrivals=arrivals,max_transfers=1,
        max_transfer_wait_seconds=1800,max_walk_m=300)

    assert options==[]


def test_journey_loop_filter_allows_interchange_but_rejects_return_to_origin_alias(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("INSERT INTO stops VALUES('a-platform-2','Alpha',12.0,77.0)")
        db.execute("INSERT INTO stops VALUES('b-platform-2','Beta',12.1,77.1)")
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),live_enabled=False)
    valid=[{"stop_sequence":[{"id":"a"},{"id":"b"}]},
        {"stop_sequence":[{"id":"b-platform-2"},{"id":"c"}]}]
    loops_back=[{"stop_sequence":[{"id":"a"},{"id":"b"}]},
        {"stop_sequence":[{"id":"b-platform-2"},{"id":"a-platform-2"}]}]

    assert service._journey_group_order_is_simple(valid)
    assert not service._journey_group_order_is_simple(loops_back)












def test_journeys_returns_partial_live_board_within_shared_deadline(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    mapping=make_db(tmp_path/"bmtc.sqlite")
    with sqlite3.connect(tmp_path/"bmtc.sqlite") as db:
        db.execute("DELETE FROM stop_times WHERE trip_id='t1'")
        db.execute("INSERT INTO stops VALUES('d','Delta',12.8,77.8)")
        db.execute("INSERT INTO routes VALUES('r3','30','S1-Delta')")
        db.execute("INSERT INTO trips VALUES('t3','r3','svc','0',NULL)")
        for index in range(1,6):
            db.execute("INSERT INTO stops VALUES(?,?,?,?)",
                (f"s{index}",f"Stop {index}",12.0+index*0.03,77.0+index*0.03))
        pattern=["a",*(f"s{index}" for index in range(1,6))]
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t1",stop_id,index,f"08:{(index-1)*5:02d}:00",f"08:{(index-1)*5:02d}:00")
            for index,stop_id in enumerate(pattern,1)])
        db.executemany("INSERT INTO stop_times VALUES(?,?,?,?,?)",[
            ("t3","s1",1,"19:00:00","19:00:00"),("t3","d",2,"19:20:00","19:20:00")])
    now=datetime(2026,12,13,18,30,tzinfo=timezone(timedelta(hours=5,minutes=30)))
    class Client:
        request_budget=None
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping),live_enabled=True,
        reclaim_departures_client=Client(),now_fn=lambda:now)
    sequence=[{"local_stop_id":stop_id,"live_stop_id":None} for stop_id in pattern]
    board={"status":"available","arrivals":[{"route_id":"r1","live_route_id":"live-r1",
        "route_name":"10","stop_id":"a","vehicle_id":"KA01AA0001","eta_value":60,
        "eta_unit":"seconds_provisional","age_seconds":10,"verification_level":"route_level",
        "route_mapping":{"confidence":"VERIFIED","local_route_id":"r1","live_route_id":"live-r1",
            "live_origin_stop_id":"a","stop_sequence":sequence}}]}
    monkeypatch.setattr(service,"arrivals_at",lambda _stop:board)
    calls=[]
    real_planner_search=service.multileg_planner.search
    def slow_planner(_origin,_destination,**kwargs):
        if kwargs.get("start_points") is None:
            return [],{"candidate_truncated":False,"time_budget_exceeded":False,
                "time_budget_seconds":2.0,"limit_hit":None}
        remaining=float(kwargs.get("time_budget_seconds",0))
        calls.append(remaining)
        result,stats=real_planner_search(_origin,_destination,**kwargs)
        return result,{**stats,"time_budget_exceeded":True,"limit_hit":"time_budget_seconds"}
    monkeypatch.setattr(service.multileg_planner,"search",slow_planner)
    monkeypatch.setattr(main,"journey_service",service)
    monkeypatch.setenv("BMTC_JOURNEY_DEADLINE_SECONDS","1")

    started=time.monotonic()
    response=TestClient(main.app).post("/journeys",json={"origin":"Alpha","destination":"Delta",
        "max_transfers":3,"max_transfer_wait_minutes":30,"max_walk_m":300})
    elapsed=time.monotonic()-started

    assert response.status_code==200
    result=response.json()
    assert elapsed<1.0
    assert result["live_stop_board"]["status"]==board["status"]
    assert result["live_stop_board"]["arrivals"][0]["vehicle_id"]=="KA01AA0001"
    assert "journey_check" not in board["arrivals"][0]
    assert result["live_matching_partial"] is True
    assert result["live_matching_limit_hit"]=="live_matching_deadline"
    assert any([leg["route_id"] for leg in option["legs"]]==["r1","r3"]
        for option in result["options"])
    assert len(calls)>=1


def test_near_stop_widens_empty_search_once_and_reports_the_radius(tmp_path):
    mapping=make_db(tmp_path/"bmtc.sqlite")
    service=JourneyService(str(tmp_path/"bmtc.sqlite"),IdRegistry(mapping))
    calls=[]
    class EmptySelector:
        def near_stop(self,latitude,longitude,radius):
            calls.append(radius)
            return {"status":"empty","source":"test","buses":[],"search_radius_m":radius}
    service.live_source_selector=EmptySelector()

    result=service.nearby_live_buses_at_stop("Alpha",600)

    assert calls==[600,1200]
    assert result["radius_m"]==1200
    assert result["radius_widened"]=={
        "from_m":600,"to_m":1200,
        "message":"No live bus was reported within the initial radius; checked once at 1.2 km."}
