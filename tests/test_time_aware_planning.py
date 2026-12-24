import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.agent.runtime import AgentSettings, GeminiTransitAgent
from app.agent.tools import TransitToolRegistry
from app.integrations.reclaim_city.schemas import FeedResult, FeedStatus, LiveArrival
from app.transit.gtfs import import_gtfs
from app.transit.journey_service import IdRegistry, JourneyService, LiveSnapshotCache
from app.transit.planner import IST, Planner


def _build_time_fixture(root: Path):
    archive = root / "feed.zip"
    files = {
        "stops.txt": (
            "stop_id,stop_name,stop_lat,stop_lon\n"
            "s1,Origin Stop,12.90,77.60\n"
            "s2,Earlier Stop,12.91,77.61\n"
            "s3,Mid Hub,12.92,77.62\n"
            "s4,Dest Stop,12.93,77.63\n"
        ),
        "routes.txt": (
            "route_id,route_short_name,route_long_name\n"
            "r_morning,101,Morning Route\n"
            "r_afternoon,102,Afternoon Route\n"
            "r_evening,103,Evening Route\n"
            "r_night,104,Night Route\n"
            "r_wknd,105,Weekend Route\n"
            "r_leg1,201,Leg One\n"
            "r_leg2,202,Leg Two\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,direction_id\n"
            "r_morning,weekday,t_morning,0\n"
            "r_afternoon,daily,t_afternoon_past,0\n"
            "r_afternoon,daily,t_afternoon_next,0\n"
            "r_evening,daily,t_evening,0\n"
            "r_night,weekday,t_night_24,0\n"
            "r_wknd,weekend,t_weekend,0\n"
            "r_leg1,daily,t_l1_late,0\n"
            "r_leg2,daily,t_l2_past,0\n"
            "r_leg2,daily,t_l2_valid,0\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "daily,1,1,1,1,1,1,1,20261201,20261231\n"
            "weekday,1,1,1,1,1,0,0,20261201,20261231\n"
            "weekend,0,0,0,0,0,1,1,20261201,20261231\n"
        ),
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
            "t_morning,09:00:00,09:00:00,s1,1\n"
            "t_morning,09:30:00,09:30:00,s4,2\n"
            "t_afternoon_past,14:00:00,14:00:00,s1,1\n"
            "t_afternoon_past,14:30:00,14:30:00,s4,2\n"
            "t_afternoon_next,16:30:00,16:30:00,s1,1\n"
            "t_afternoon_next,17:00:00,17:00:00,s4,2\n"
            "t_evening,16:15:00,16:15:00,s2,1\n"
            "t_evening,16:40:00,16:40:00,s1,2\n"
            "t_evening,17:10:00,17:10:00,s4,3\n"
            "t_night_24,23:50:00,23:50:00,s2,1\n"
            "t_night_24,24:25:00,24:25:00,s1,2\n"
            "t_night_24,24:55:00,24:55:00,s4,3\n"
            "t_weekend,16:20:00,16:20:00,s1,1\n"
            "t_weekend,16:45:00,16:45:00,s4,2\n"
            "t_l1_late,23:50:00,23:50:00,s1,1\n"
            "t_l1_late,24:05:00,24:05:00,s3,2\n"
            "t_l2_past,00:00:00,00:00:00,s3,1\n"
            "t_l2_past,00:20:00,00:20:00,s4,2\n"
            "t_l2_valid,00:20:00,00:20:00,s3,1\n"
            "t_l2_valid,00:45:00,00:45:00,s4,2\n"
        ),
    }
    with zipfile.ZipFile(archive, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    db = root / "feed.sqlite"
    import_gtfs(archive, db)
    mapping = root / "ids.json"
    mapping.write_text(json.dumps({
        "sources": {},
        "routes": {"r_afternoon": {"local_id": "r_afternoon", "confidence": "VERIFIED"}},
        "stops": {"s1": {"local_id": "s1", "confidence": "VERIFIED"}, "s4": {"local_id": "s4", "confidence": "VERIFIED"}},
        "trips": {},
    }))
    return db, mapping


def test_direct_journeys_exclude_past_and_order_chronologically_in_ist(tmp_path):
    db, _ = _build_time_fixture(tmp_path)
    # Friday 2026-12-11 16:25 IST (10:55 UTC)
    utc_now = datetime(2026, 12, 11, 10, 55, tzinfo=timezone.utc)
    planner = Planner(str(db), now_fn=lambda: utc_now)
    journeys = planner.direct_journeys("Origin Stop", "Dest Stop", limit=10)

    # At 16:25 IST on Friday:
    # - r_afternoon: 14:00 passed, next is 16:30 today (2026-12-11)
    # - r_evening: started at s2 at 16:15 (already passed s2), ongoing and departs s1 at 16:40 today!
    # - r_night: 24:25 today (00:25 tomorrow, 2026-12-12)
    # - r_wknd: Saturday 16:20 (2026-12-12)
    # - r_morning: weekday-only, 09:00 passed Friday -> next is Monday 2026-12-14 09:00
    assert [j.route_id for j in journeys] == ["r_afternoon", "r_evening", "r_night", "r_wknd", "r_morning"]
    assert journeys[0].departure_at == "2026-12-11T16:30:00+05:30"
    assert journeys[1].departure_at == "2026-12-11T16:40:00+05:30"
    assert journeys[2].departure_at == "2026-12-12T00:25:00+05:30"
    assert journeys[3].service_date == "2026-12-12"
    assert journeys[4].service_date == "2026-12-14"


def test_utc_midnight_boundary_uses_asia_kolkata_service_date_and_24h_gtfs_times(tmp_path):
    db, _ = _build_time_fixture(tmp_path)
    # 2026-12-10 18:45 UTC == 2026-12-11 00:15 IST (Friday in Bengaluru, Thursday in UTC)
    utc_now = datetime(2026, 12, 10, 18, 45, tzinfo=timezone.utc)
    planner = Planner(str(db), now_fn=lambda: utc_now)
    journeys = planner.direct_journeys("Origin Stop", "Dest Stop", limit=10)

    # Thursday (2026-12-10) service r_night runs 23:50 at s2 -> 24:25 at s1 -> 24:55 at s4
    # At 00:15 IST Friday, 24:25 on Thursday service == 00:25 IST Friday (10 minutes from now!).
    # Meanwhile Thursday's 09:00, 14:00, 16:30, 16:40 must NOT appear as upcoming today.
    first = journeys[0]
    assert first.route_id == "r_night"
    assert first.service_date == "2026-12-10"
    assert first.departure_time == "24:25:00"
    assert first.departure_at == "2026-12-11T00:25:00+05:30"
    assert first.arrival_at == "2026-12-11T00:55:00+05:30"
    assert all(datetime.fromisoformat(j.departure_at) >= utc_now.astimezone(IST) for j in journeys)


def test_cross_midnight_transfer_respects_connection_feasibility(tmp_path):
    db, _ = _build_time_fixture(tmp_path)
    # Friday 2026-12-11 23:30 IST
    now_ist = datetime(2026, 12, 11, 23, 30, tzinfo=IST)
    planner = Planner(str(db), now_fn=lambda: now_ist)
    transfers = planner.one_transfer_journeys("Origin Stop", "Dest Stop", limit=5)

    assert transfers
    match = next(t for t in transfers if t.route_id == "r_leg1+r_leg2")
    # Leg 1 leaves 23:50 (Dec 11) -> arrives Mid Hub 24:05 (00:05 Dec 12).
    # t_l2_past (00:00 Dec 12) already departed before 00:05, so t_l2_valid (00:20 Dec 12) must be chosen!
    assert match.departure_at == "2026-12-11T23:50:00+05:30"
    assert match.arrival_at == "2026-12-12T00:45:00+05:30"
    assert [s.id for s in match.stop_sequence] == ["s1", "s3", "s4"]


def test_stale_live_predictions_are_not_labeled_live_and_scheduled_fallback_remains(tmp_path):
    db, mapping = _build_time_fixture(tmp_path)
    now_ist = datetime(2026, 12, 11, 16, 0, tzinfo=IST)
    stale_time = now_ist - timedelta(minutes=25)

    stale_arrival = LiveArrival(
        source="fixture",
        route_id="r_afternoon",
        trip_id="t_afternoon_next",
        stop_id="s1",
        stop_sequence=1,
        predicted_arrival=stale_time,
        trip_update_timestamp=stale_time,
        trip_update_age_seconds=1500,
        vehicle_id="KA01F1234",
    )

    class StaleFeedClient:
        def get_status(self):
            return FeedStatus(
                source="fixture", retrieved_at=now_ist, generated_at=now_ist,
                input_age_seconds=0, newest_fix_age_seconds=0, ok=True, status="available",
            )

        def get_vehicle_positions(self):
            return FeedResult(
                source="fixture", retrieved_at=now_ist, feed_timestamp=now_ist,
                feed_version="test", status="available", records=[],
            )

        def get_trip_updates(self):
            return FeedResult(
                source="fixture", retrieved_at=now_ist, feed_timestamp=now_ist,
                feed_version="test", status="available", records=[stale_arrival],
            )

    service = JourneyService(str(db), IdRegistry(mapping), LiveSnapshotCache(StaleFeedClient()), now_fn=lambda: now_ist)
    result = service.search("Origin Stop", "Dest Stop")
    assert result["timezone"] == "Asia/Kolkata"
    assert "calendar_dates.txt" in result["calendar_note"]
    assert result["classification"] != "live"
    assert result["live_data"] is False
    assert result["scheduled_fallback"] is True
    afternoon = next(opt for opt in result["options"] if opt["route_id"] == "r_afternoon")
    assert afternoon["live"]["status"] == "stale"
    assert afternoon["live"]["arrivals"] == []
    assert afternoon["scheduled"]["departure_at"] == "2026-12-11T16:30:00+05:30"

    arrivals_res = service.arrivals_at("Origin Stop")
    assert arrivals_res["arrivals"] == []
    assert arrivals_res["classification"] == "unavailable"
    assert arrivals_res["upcoming_scheduled_departures"]
    assert arrivals_res["upcoming_scheduled_departures"][0]["scheduled_departure_at_stop"] == "2026-12-11T16:30:00+05:30"


def test_deterministic_query_and_gemini_agent_use_time_aware_service(tmp_path, monkeypatch):
    from app import main

    db, mapping = _build_time_fixture(tmp_path)
    now_ist = datetime(2026, 12, 11, 16, 25, tzinfo=IST)
    service = JourneyService(str(db), IdRegistry(mapping), live_enabled=False, now_fn=lambda: now_ist)
    monkeypatch.setattr(main, "journey_service", service)

    class FakeGemini:
        def __init__(self):
            self.step = 0

        def create(self, **kwargs):
            self.step += 1
            if self.step == 1:
                return {"steps": [{"type": "function_call", "id": "c1", "name": "plan_journey",
                                   "arguments": {"origin": "Origin Stop", "destination": "Dest Stop"}}], "output_text": ""}
            return {"steps": [{"type": "model_output", "content": [{"type": "text",
                               "text": "Next scheduled option is 102 Afternoon Route departing at 16:30."}]}],
                    "output_text": "Next scheduled option is 102 Afternoon Route departing at 16:30."}

    registry = TransitToolRegistry(service, now_fn=lambda: now_ist)
    agent = GeminiTransitAgent(registry, provider=FakeGemini(), settings=AgentSettings(
        api_key="test", model="gemini-3.5-flash-lite", timeout_seconds=5, max_tool_rounds=2, max_response_tokens=256))
    monkeypatch.setattr(main, "transit_agent", agent)

    client = TestClient(main.app)
    det = client.post("/query", json={"text": "from Origin Stop to Dest Stop"})
    assert det.status_code == 200
    options = det.json()["result"]["options"]
    assert options[0]["route_id"] == "r_afternoon"
    assert options[0]["scheduled"]["departure_at"] == "2026-12-11T16:30:00+05:30"

    chat = client.post("/agent/chat", json={"message": "Bus from Origin Stop to Dest Stop"})
    assert chat.status_code == 200
    body = chat.json()
    assert body["status"] == "ok"
    assert "16:30" in body["answer"]
    assert body["journeys"][0]["scheduled"]["departure_at"] == "2026-12-11T16:30:00+05:30"
