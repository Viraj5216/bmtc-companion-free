from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import Any

from .schemas import FeedMessage, FeedResult, LiveVehicle

SOURCE = "https://maps.reclaim.city/bengaluru/rt/vehicle_positions.json"


def _epoch(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_vehicle_positions(
    payload: dict[str, Any], *, now: datetime | None = None,
    max_feed_age_seconds: int = 60, max_fix_age_seconds: int = 900,
    local_route_ids: set[str] | None = None,
    local_trip_ids: set[str] | None = None,
    local_stop_ids: set[str] | None = None,
) -> FeedResult:
    """Validate one GTFS-RT snapshot and drop invalid, future, or stale positions."""
    current = now or datetime.now(timezone.utc)
    current = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current.astimezone(timezone.utc)
    try:
        feed = FeedMessage.model_validate(payload)
    except Exception as exc:
        return FeedResult(source=SOURCE, retrieved_at=current, feed_timestamp=None,
                          feed_version=None, status="unavailable", rejected_malformed_count=1,
                          error=f"invalid_feed: {exc}")
    feed_epoch = _epoch(feed.header.timestamp)
    feed_time = datetime.fromtimestamp(feed_epoch, timezone.utc) if feed_epoch else None
    feed_age = (current - feed_time).total_seconds() if feed_time else None
    if feed_age is None or feed_age < -30:
        return FeedResult(source=SOURCE, retrieved_at=current, feed_timestamp=feed_time,
                          feed_version=feed.header.feed_version, status="unavailable",
                          raw_entity_count=len(feed.entity), rejected_future_timestamp_count=int(feed_age is not None and feed_age < -30),
                          rejected_malformed_count=int(feed_age is None), error="missing_or_invalid_feed_timestamp")
    if feed_age > max_feed_age_seconds:
        return FeedResult(source=SOURCE, retrieved_at=current, feed_timestamp=feed_time,
                          feed_version=feed.header.feed_version, status="stale",
                          raw_entity_count=len(feed.entity), rejected_stale_count=len(feed.entity),
                          error="stale_feed_header")

    valid: list[LiveVehicle] = []
    invalid_count = stale_count = malformed_count = coordinate_count = future_count = 0
    for entity in feed.entity:
        vehicle = entity.vehicle
        position = vehicle.position if vehicle else None
        trip = vehicle.trip if vehicle else None
        descriptor = vehicle.vehicle if vehicle else None
        ts = _epoch(vehicle.timestamp) if vehicle else None
        lat, lon = (position.latitude, position.longitude) if position else (None, None)
        if lat is None or lon is None or not ts:
            malformed_count += 1
            invalid_count += 1
            continue
        if (not math.isfinite(lat) or not math.isfinite(lon) or not -90 <= lat <= 90
                or not -180 <= lon <= 180 or (lat == 0 and lon == 0)):
            coordinate_count += 1
            invalid_count += 1
            continue
        observed = datetime.fromtimestamp(ts, timezone.utc)
        age = (current - observed).total_seconds()
        if age < -30:
            future_count += 1
            invalid_count += 1
            continue
        if age > max_fix_age_seconds:
            stale_count += 1
            continue
        route_id = trip.route_id if trip else None
        trip_id = trip.trip_id if trip else None
        stop_id = vehicle.stop_id if vehicle else None
        valid.append(LiveVehicle(
            source=SOURCE, entity_id=entity.id,
            vehicle_id=(descriptor.id or descriptor.label) if descriptor else entity.id,
            registration=(descriptor.license_plate or descriptor.label) if descriptor else None,
            latitude=lat, longitude=lon, bearing=position.bearing, speed=position.speed,
            position_timestamp=observed, gps_fix_age_seconds=round(age, 3),
            trip_id=trip_id, local_trip_id=trip_id if trip_id in (local_trip_ids or set()) else None,
            route_id=route_id, local_route_id=route_id if route_id in (local_route_ids or set()) else None,
            start_date=trip.start_date if trip else None,
            schedule_relationship=trip.schedule_relationship if trip else None,
            current_status=vehicle.current_status if vehicle else None,
            current_stop_sequence=vehicle.current_stop_sequence if vehicle else None,
            current_stop_id=stop_id,
            local_stop_id=stop_id if stop_id in (local_stop_ids or set()) else None,
        ))
    return FeedResult(source=SOURCE, retrieved_at=current, feed_timestamp=feed_time,
                      feed_version=feed.header.feed_version, status="available",
                      raw_entity_count=len(feed.entity), record_count=len(valid),
                      rejected_invalid_count=invalid_count, rejected_stale_count=stale_count,
                      rejected_malformed_count=malformed_count,
                      rejected_invalid_coordinate_count=coordinate_count,
                      rejected_future_timestamp_count=future_count,
                      records=valid)
