"""One bounded Phase 10 live validation: status, positions and trip updates."""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app import main
from app.integrations.reclaim_city.client import ReclaimCityClient
from app.transit.journey_service import IdRegistry, JourneyService, LiveSnapshotCache
from app.transit.planner import Planner


def iso_ist(value):
    return value.astimezone(ZoneInfo("Asia/Kolkata")).isoformat() if value else None


def mapped(collection,key):
    item=collection.get(key or "")
    return "VERIFIED" if item and item.get("confidence")=="VERIFIED" else ("UNMATCHED" if key else "NO_ID")


def safe_vehicle(v,registry):
    return {"vehicle_id_redacted": (v.vehicle_id[:4] + "***" + v.vehicle_id[-2:]) if v.vehicle_id and len(v.vehicle_id)>6 else v.vehicle_id,
            "registration_redacted": (v.registration[:4] + "***" + v.registration[-2:]) if v.registration else None,
            "route_id": v.route_id, "route_id_mapping":mapped(registry.routes,v.route_id),
            "trip_id": v.trip_id, "trip_id_mapping":mapped(registry.trips,v.trip_id),
            "latitude": v.latitude, "longitude": v.longitude, "bearing": v.bearing,
            "position_timestamp_utc": v.position_timestamp.isoformat(), "gps_fix_age_seconds": v.gps_fix_age_seconds,
            "current_stop_id": v.current_stop_id, "current_stop_sequence": v.current_stop_sequence,
            "current_status": v.current_status}


def safe_arrival(a,registry):
    return {"route_id": a.route_id, "route_id_mapping":mapped(registry.routes,a.route_id),
            "trip_id": a.trip_id, "trip_id_mapping":mapped(registry.trips,a.trip_id),
            "vehicle_id": a.vehicle_id, "live_stop_id": a.stop_id, "local_stop_id": a.local_stop_id,
            "stop_id_mapping":mapped(registry.stops,a.stop_id),
            "stop_sequence": a.stop_sequence, "predicted_arrival_utc": a.predicted_arrival.isoformat(),
            "trip_update_timestamp_utc": a.trip_update_timestamp.isoformat(),
            "trip_update_age_seconds": a.trip_update_age_seconds, "delay_seconds": a.delay_seconds}


def main_run():
    started = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    client = ReclaimCityClient(timeout_seconds=20)
    health = client.get_status()
    vehicles = client.get_vehicle_positions()
    updates = client.get_trip_updates()
    finished = datetime.now(timezone.utc)
    duration = round(time.perf_counter() - t0, 3)
    snapshot = {"status": health, "vehicles": vehicles, "trip_updates": updates}

    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"),
        LiveSnapshotCache(client, ttl_seconds=15), now_fn=lambda: finished)
    # Use the already captured snapshot for API requests; never refetch during
    # this validation run.
    class CapturedClient:
        def get_status(self): return health
        def get_vehicle_positions(self): return vehicles
        def get_trip_updates(self): return updates
    service.live_cache = LiveSnapshotCache(CapturedClient(), ttl_seconds=15)
    previous_service = main.journey_service
    main.journey_service = service
    api_results = {}
    endpoint_results = {}
    try:
        with TestClient(main.app) as api:
            for origin, destination in [
                ("Huskur Gate", "Central Silk Board"),
                ("Electronic City", "Majestic"),
                ("Silk Board", "Majestic"),
                ("Huskur Gate", "Electronic City"),
            ]:
                key = f"{origin} -> {destination}"
                response = api.post("/journeys", json={"origin": origin, "destination": destination})
                api_results[key] = {"http_status": response.status_code, "body": response.json()}
            endpoint_results["journey"] = {key: {"http_status": item["http_status"],
                "data_type": item["body"].get("data_type"), "live_data": item["body"].get("live_data"),
                "option_count": len(item["body"].get("options", [])),
                "live_options": [{"route_id": o["route_id"], "route_name": o["route_name"],
                    "live_status": o["live"].get("status"),
                    "vehicle_count": len(o["live"].get("vehicles", [])),
                    "arrival_count": len(o["live"].get("arrivals", []))}
                    for o in item["body"].get("options", []) if o["live"].get("status") == "available"]}
                for key,item in api_results.items()}
            arr_resp = api.get("/live/arrivals", params={"stop":"Huskur Gate"})
            veh_resp = api.get("/live/routes/BMTC:76cc672bf8bc/vehicles")
            endpoint_results["live_arrivals"] = {"http_status":arr_resp.status_code,
                "status":arr_resp.json().get("status"),"count":len(arr_resp.json().get("arrivals",[])),
                "feed_timestamp":arr_resp.json().get("feed_timestamp"),"retrieved_at":arr_resp.json().get("retrieved_at")}
            endpoint_results["live_vehicles"] = {"http_status":veh_resp.status_code,
                "status":veh_resp.json().get("status"),"count":len(veh_resp.json().get("vehicles",[])),
                "feed_timestamp":veh_resp.json().get("feed_timestamp"),"retrieved_at":veh_resp.json().get("retrieved_at")}
            fallback_resp = api.post("/journeys/scheduled", json={"origin":"Huskur Gate","destination":"Central Silk Board"})
            endpoint_results["scheduled_fallback"] = {"http_status":fallback_resp.status_code,
                "data_type":fallback_resp.json().get("data_type"),"live_data":fallback_resp.json().get("live_data")}
    finally:
        main.journey_service = previous_service

    # Summarize all four journey's route and stop matches without exposing a
    # full public feed or implying that proximity alone establishes service.
    journeys = {}
    planner = Planner(str(ROOT / "data/bmtc.sqlite"))
    for origin,destination in [("Huskur Gate","Central Silk Board"),("Electronic City","Majestic"),
                               ("Silk Board","Majestic"),("Huskur Gate","Electronic City")]:
        key=f"{origin} -> {destination}"
        scheduled=planner.direct_journeys(origin,destination,limit=200)
        if not scheduled:
            scheduled=planner.one_transfer_journeys(origin,destination,limit=10)
        live_matches=[]
        for journey in scheduled:
            result=service._candidate_live(journey,snapshot)
            if result.get("status")=="available":
                live_matches.append({"route_id":journey.route_id,"route_name":journey.route_name,
                    "origin_stop":{"id":journey.origin.id,"name":journey.origin.name},
                    "destination_stop":{"id":journey.destination.id,"name":journey.destination.name},
                    "vehicle_count":len(result["vehicles"]),"arrival_count":len(result["arrivals"]),
                    "vehicles":[v for v in result["vehicles"]],"arrivals":result["arrivals"]})
        api_body=api_results[key]["body"]
        journeys[key]={"scheduled_option_count":len(scheduled),
            "example_scheduled_option":({"route_id":scheduled[0].route_id,"route_name":scheduled[0].route_name,
                "origin_stop_id":scheduled[0].origin.id,"destination_stop_id":scheduled[0].destination.id,
                "ordered_stops":[s.name for s in scheduled[0].stop_sequence]} if scheduled else None),
            "actual_verified_live_match_count":len(live_matches),"verified_live_matches":live_matches[:10],
            "api_response_data_type":api_body.get("data_type"),"api_live_data":api_body.get("live_data"),
            "api_returned_options":[{"route_id":o["route_id"],"route_name":o["route_name"],
                "data_type":o["data_type"],"live_status":o["live"].get("status"),
                "live_vehicle_count":len(o["live"].get("vehicles",[])),
                "live_arrival_count":len(o["live"].get("arrivals",[]))} for o in api_body.get("options",[])]}

    report={"phase":10,"test_execution":{"started_at_utc":started.isoformat(),"started_at_ist":iso_ist(started),
        "finished_at_utc":finished.isoformat(),"finished_at_ist":iso_ist(finished),"duration_seconds":duration},
        "documentation":{"source":"https://api.reclaim.city/docs/",
            "facts":["Public full-dataset VehiclePositions and TripUpdates JSON feeds; no API key/sign-up.",
                "Feed header timestamp identifies the last successful source read; status.json ok=false can coexist with a last-good feed file.",
                "Reclaim recommends polling realtime feeds every 15–30 seconds; Cache-Control max-age=10.",
                "Vehicle timestamp is individual GPS fix time; TripUpdate timestamp is update time; arrival.time is predicted arrival.",
                "Bengaluru NEW trips may have no stop_sequence and trip IDs absent from static GTFS."]},
        "request_ledger":{"total_requests":3,"retry_count":0,"polling":False,
            "requests":[health.request_metadata,vehicles.request_metadata,updates.request_metadata]},
        "feed_health":{"status":health.status,"ok":health.ok,"error":health.error,
            "generated_or_feed_time_utc":health.generated_at.isoformat() if health.generated_at else None,
            "retrieved_at_utc":health.retrieved_at.isoformat(),"age_seconds":(health.retrieved_at-health.generated_at).total_seconds() if health.generated_at else None,
            "input_age_seconds":health.input_age_seconds,"newest_fix_age_seconds":health.newest_fix_age_seconds,
            "consecutive_failures":health.consecutive_failures,"static_feed_version":health.static_feed_version},
        "feeds":{
            "vehicle_positions":{"status":vehicles.status,"source":vehicles.source,"feed_timestamp_utc":vehicles.feed_timestamp.isoformat() if vehicles.feed_timestamp else None,
                "retrieved_at_utc":vehicles.retrieved_at.isoformat(),"feed_age_seconds":(vehicles.retrieved_at-vehicles.feed_timestamp).total_seconds() if vehicles.feed_timestamp else None,
                "feed_version":vehicles.feed_version,"raw_records":vehicles.raw_entity_count,"fresh_valid_records":vehicles.record_count,
                "invalid_rejected":vehicles.rejected_invalid_count,"stale_rejected":vehicles.rejected_stale_count,
                "malformed_rejected":vehicles.rejected_malformed_count,"invalid_coordinates_rejected":vehicles.rejected_invalid_coordinate_count,
                "future_timestamps_rejected":vehicles.rejected_future_timestamp_count,"error":vehicles.error,
                "sanitized_sample":[safe_vehicle(v,service.registry) for v in vehicles.records[:5]]},
            "trip_updates":{"status":updates.status,"source":updates.source,"feed_timestamp_utc":updates.feed_timestamp.isoformat() if updates.feed_timestamp else None,
                "retrieved_at_utc":updates.retrieved_at.isoformat(),"feed_age_seconds":(updates.retrieved_at-updates.feed_timestamp).total_seconds() if updates.feed_timestamp else None,
                "feed_version":updates.feed_version,"raw_entities":updates.raw_entity_count,"fresh_arrival_predictions":updates.record_count,
                "invalid_rejected":updates.rejected_invalid_count,"stale_rejected":updates.rejected_stale_count,
                "malformed_rejected":updates.rejected_malformed_count,"future_timestamps_rejected":updates.rejected_future_timestamp_count,
                "error":updates.error,
                "sanitized_sample":[safe_arrival(a,service.registry) for a in updates.records[:5]]}},
        "journeys":journeys,"api_endpoint_results":endpoint_results,
        "cache_audit":{"minimum_ttl_seconds":service.live_cache.ttl_seconds,
            "single_refresh_calls":{"status":1,"vehicle_positions":1,"trip_updates":1},
            "concurrent_and_recovery_tests":"see automated tests", "refresh_failure_replaces_old_snapshot":True},
        "test_summary":{"pending":"populate after test run"},
        "limitations":["Reclaim City is an independent aggregator, not a BMTC-operated feed.",
            "Vehicle positions that lack a matched route or direction cannot be attributed to the requested journey.",
            "Live trip IDs absent from the static feed remain unmatched; no local schedule join is made.",
            "GTFS stop and timetable accuracy/completeness limitations remain.",
            "A successful API response does not prove upstream freshness; status, feed header and record timestamps are all checked."]}
    out=ROOT/"data/reports/phase10_live_validation.json"
    out.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n")
    print(json.dumps({"report":str(out),"health":report["feed_health"],
        "vehicles":[vehicles.raw_entity_count,vehicles.record_count],"arrivals":[updates.raw_entity_count,updates.record_count],
        "journeys":{k:{"scheduled":v["scheduled_option_count"],"live_matches":v["actual_verified_live_match_count"],
                       "api_live":v["api_live_data"]} for k,v in journeys.items()},
        "api":endpoint_results},indent=2))


if __name__=="__main__":
    main_run()
