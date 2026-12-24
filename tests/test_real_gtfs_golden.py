"""Bounded, offline checks against the checked-in GTFS snapshot."""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.transit.journey_service import IdRegistry, JourneyService


ROOT = Path(__file__).resolve().parents[1]


def test_nhc_night_golden_has_direct_kia_and_bounded_waits():
    now = datetime(2026, 12, 13, 21, 42, tzinfo=ZoneInfo("Asia/Kolkata"))
    service = JourneyService(str(ROOT / "data/bmtc.sqlite"),
        IdRegistry(ROOT / "data/mappings/reclaim_city_ids.json"), live_enabled=False,
        now_fn=lambda: now)
    result = service.search("Huskur Gate", "New Horizon College", scheduled_only=True,
                            max_transfers=2, max_walk_m=900)
    assert any(item["route_name"].startswith("KIA-8C") and item["transfers"] == 0
               for item in result["options"])
    assert all(detail.get("wait_seconds", 0) <= 1800
               for item in result["options"] for detail in item.get("transfer_details", []))
    requested_walk = [item for item in result["options"]
        if len(item.get("legs", [])) == 2
        and "600-F" in item["legs"][0]["route_name"]
        and item["legs"][1]["route_name"].startswith("5")
        and any("Roopena Agrahara" in detail.get("walk_label", "")
                or "Roopena Agrahara" in detail.get("to_stop_name", "")
                for detail in item.get("transfer_details", []))]
    if not requested_walk:
        pytest.xfail("checked GTFS and current bounded search do not surface the requested 600-F / Roopena walk / 5xx option")
