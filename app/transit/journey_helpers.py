"""Serialization and duration helpers shared by journey services."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.transit.models import Journey, Stop
from app.transit.planner import parse_gtfs_time

def _stop(stop: Stop) -> dict[str, Any]:
    return {"id": stop.id, "name": stop.name, "lat": stop.lat, "lon": stop.lon}


def _duration_seconds(journey: Journey) -> int | None:
    if journey.departure_at and journey.arrival_at:
        try:
            start = datetime.fromisoformat(journey.departure_at)
            end = datetime.fromisoformat(journey.arrival_at)
            seconds = int((end - start).total_seconds())
            if seconds >= 0:
                return seconds
        except ValueError:
            pass
    start_off = parse_gtfs_time(journey.departure_time)
    end_off = parse_gtfs_time(journey.arrival_time)
    if start_off is None or end_off is None:
        return None
    diff = int((end_off - start_off).total_seconds())
    return diff if diff >= 0 else diff % (24 * 3600)
