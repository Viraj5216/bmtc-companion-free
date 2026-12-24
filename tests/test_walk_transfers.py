import json
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.transit.gtfs import import_gtfs
from app.transit.journey_service import IdRegistry, JourneyService
from app.transit.planner import Planner


NOW=datetime(2026,12,13,7,0,tzinfo=ZoneInfo("Asia/Kolkata"))


def build_walk_db(root: Path, *, second_departure: str="08:34:00", second_arrival: str="08:50:00"):
    archive=root/"walk-feed.zip"
    files={
        "stops.txt":("stop_id,stop_name,stop_lat,stop_lon\n"
            "origin,Huskur Gate,12.8000,77.7000\n"
            "alight,Roopena Agrahara,12.9000,77.6000\n"
            "board,Central Silk Board,12.90428,77.6000\n"
            "dest,New Horizon College,12.9500,77.6500\n"),
        "routes.txt":"route_id,route_short_name,route_long_name\nr600,600-F,First bus\nr500,500-D,Second bus\n",
        "trips.txt":"route_id,service_id,trip_id,direction_id\nr600,svc,t600,0\nr500,svc,t500,0\n",
        "calendar.txt":"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nsvc,1,1,1,1,1,1,1,20260101,20271231\n",
        "stop_times.txt":("trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "t600,08:00:00,08:00:00,origin,1\nt600,08:20:00,08:20:00,alight,2\n"
            f"t500,{second_departure},{second_departure},board,1\n"
            f"t500,{second_arrival},{second_arrival},dest,2\n"),
    }
    with zipfile.ZipFile(archive,"w") as output:
        for name,content in files.items(): output.writestr(name,content)
    db=root/"walk.sqlite"
    import_gtfs(archive,db)
    return db


def test_walk_transfer_uses_straight_line_estimate_and_keeps_route_legs(tmp_path):
    db=build_walk_db(tmp_path)
    planner=Planner(str(db),now_fn=lambda:NOW)
    journeys=planner.one_transfer_journeys("Huskur Gate","New Horizon College",now=NOW,max_walk_m=600)
    result=next(journey for journey in journeys if journey.route_id=="r600+r500")

    assert result.transfers==1
    assert [leg.trip_id for leg in result.legs]==["t600","t500"]
    transfer=result.transfer_details[0]
    assert transfer["type"]=="walk"
    assert 470 <= transfer["distance_m"] <= 480
    assert transfer["walk_minutes"]==9
    assert "Crossings and flyovers not verified" in transfer["walk_label"]
    assert result.stop_sequence[-2].id=="board"


def test_user_walk_radius_and_wait_caps_are_enforced(tmp_path):
    db=build_walk_db(tmp_path)
    planner=Planner(str(db),now_fn=lambda:NOW)
    assert not planner.one_transfer_journeys("Huskur Gate","New Horizon College",now=NOW,max_walk_m=300)
    assert planner.one_transfer_journeys("Huskur Gate","New Horizon College",now=NOW,max_walk_m=600)
    late_dir=tmp_path/"late"; late_dir.mkdir()
    late_db=build_walk_db(late_dir,second_departure="09:00:00",second_arrival="09:20:00")
    late_planner=Planner(str(late_db),now_fn=lambda:NOW)
    assert not late_planner.one_transfer_journeys("Huskur Gate","New Horizon College",now=NOW,
        max_walk_m=600,max_transfer_wait_seconds=1800)
    zero_dir=tmp_path/"zero"; zero_dir.mkdir()
    zero_db=build_walk_db(zero_dir,second_departure="08:20:00",second_arrival="08:50:00")
    zero_planner=Planner(str(zero_db),now_fn=lambda:NOW)
    assert not zero_planner.one_transfer_journeys("Huskur Gate","New Horizon College",now=NOW,
        max_walk_m=600)


def test_walk_is_visible_in_api_shape_and_uses_minimum_change_time(tmp_path):
    db=build_walk_db(tmp_path)
    mapping=tmp_path/"ids.json"
    mapping.write_text(json.dumps({"sources":{},"routes":{},"stops":{},"trips":{}}))
    service=JourneyService(str(db),IdRegistry(mapping),live_enabled=False,now_fn=lambda:NOW)
    result=service.search("Huskur Gate","New Horizon College",max_transfers=1,max_walk_m=600)
    option=next(item for item in result["options"] if item["route_id"]=="r600+r500")
    walk=option["legs"][0]["transfer_after"]
    assert walk["type"]=="walk"
    assert walk["minimum_change_seconds"]>180
    assert option["walking_distance_m"]==walk["distance_m"]
    assert option["walking_minutes"]==9
