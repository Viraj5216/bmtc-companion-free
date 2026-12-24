"""Exercise commuter-facing FastAPI endpoints without live network calls."""
from pathlib import Path

from fastapi.testclient import TestClient

from app import main
from app.transit.journey_service import IdRegistry, JourneyService, LiveSnapshotCache


ROOT = Path(__file__).resolve().parents[1]


def test_query_endpoint_returns_scheduled_fallback_when_live_is_disabled(monkeypatch):
    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"), LiveSnapshotCache(), live_enabled=False)
    monkeypatch.setattr(main, "journey_service", service)
    response = TestClient(main.app).post("/query", json={
        "text":"I want to travel from Huskur Gate to Silk Board"})
    assert response.status_code == 200
    body = response.json()
    assert body["intent"] == "journey"
    assert body["result"]["classification"] == "scheduled"
    assert body["result"]["scheduled_fallback"] is True
    assert body["result"]["options"]
    assert all(option["data_type"] == "scheduled_gtfs" for option in body["result"]["options"])


def test_query_endpoint_surfaces_stop_ambiguity_for_clarification(monkeypatch):
    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"), LiveSnapshotCache(), live_enabled=False)
    monkeypatch.setattr(main, "journey_service", service)
    response = TestClient(main.app).post("/query", json={
        "text":"I want to travel from Electronic City Hosur to Huskur Gate"})
    assert response.status_code == 409
    body = response.json()
    assert body["detail"]["matches"]
    assert body["detail"]["clarification"]


def test_query_endpoint_clarifies_location_and_unverified_ac_preferences(monkeypatch):
    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"), LiveSnapshotCache(), live_enabled=False)
    monkeypatch.setattr(main, "journey_service", service)
    with TestClient(main.app) as client:
        location=client.post("/query",json={"text":"Is there a bus from here to Electronic City?"})
        ac=client.post("/query",json={"text":"Find an AC bus"})
        ac_journey=client.post("/query",json={"text":"Find an AC bus from Huskur Gate to Silk Board"})
    assert location.status_code==200 and location.json()["intent"]=="clarify"
    assert "location automatically" in location.json()["clarification"]
    assert ac.json()["intent"]=="unsupported"
    assert ac.json()["unsupported_preference"]=="ac"
    assert ac_journey.json()["intent"]=="journey"
    assert ac_journey.json()["preference_caveat"]
    assert ac_journey.json()["result"]["options"]


def test_nearby_location_returns_ranked_gtfs_stops_without_persisting_coordinates(monkeypatch):
    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"), LiveSnapshotCache(), live_enabled=False)
    monkeypatch.setattr(main, "journey_service", service)
    stop=service.planner.resolve_stop("Central Silk Board")
    with TestClient(main.app) as client:
        response=client.post("/stops/nearby",json={"latitude":stop.lat,"longitude":stop.lon,"radius_m":500,"limit":5})
        invalid=client.post("/stops/nearby",json={"latitude":91,"longitude":stop.lon})
    assert response.status_code==200
    body=response.json()
    assert body["distance_type"]=="straight_line_gps" and body["coordinates_persisted"] is False
    assert body["stops"][0]["name"]==stop.name and body["stops"][0]["distance_m"]==0
    assert invalid.status_code==422


def test_agent_status_exposes_bounded_full_tool_cycle_timeout():
    with TestClient(main.app) as client:
        response=client.get("/agent/status")
    assert response.status_code==200
    assert response.json()["request_timeout_seconds"] == main.transit_agent.settings.max_request_seconds
    assert response.json()["request_timeout_seconds"] > main.transit_agent.settings.timeout_seconds
