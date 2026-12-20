from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .schemas import FeedMessage, FeedResult, LiveArrival

SOURCE = "https://maps.reclaim.city/bengaluru/rt/trip_updates.json"


def _epoch(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_trip_updates(
    payload: dict[str, Any], *, now: datetime | None = None,
    max_feed_age_seconds: int = 60, max_update_age_seconds: int = 900,
    local_route_ids: set[str] | None = None,
    local_trip_ids: set[str] | None = None,
    local_stop_ids: set[str] | None = None,
) -> FeedResult:
    """Extract only timestamped realtime predictions; never create scheduled ETAs."""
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

    records: list[LiveArrival] = []
    invalid_count = stale_count = malformed_count = future_count = 0
    for entity in feed.entity:
        update = entity.trip_update
        if update is None:
            continue
        update_epoch = _epoch(update.timestamp)
        if not update_epoch:
            count=len(update.stop_time_update) or 1
            invalid_count += count
            malformed_count += count
            continue
        update_time = datetime.fromtimestamp(update_epoch, timezone.utc)
        update_age = (current - update_time).total_seconds()
        if update_age < -30:
            count=len(update.stop_time_update) or 1
            invalid_count += count
            future_count += count
            continue
        if update_age > max_update_age_seconds:
            stale_count += len(update.stop_time_update) or 1
            continue
        trip = update.trip
        descriptor = update.vehicle
        for stop_update in update.stop_time_update:
            # Keep arrival semantics strict: a departure prediction is not an arrival ETA.
            event = stop_update.arrival
            event_epoch = _epoch(event.time) if event else None
            stop_id = stop_update.stop_id
            if not stop_id or not event_epoch:
                invalid_count += 1
                malformed_count += 1
                continue
            arrival = datetime.fromtimestamp(event_epoch, timezone.utc)
            if (current - arrival).total_seconds() > 60:
                stale_count += 1
                continue
            trip_id = trip.trip_id if trip else None
            route_id = trip.route_id if trip else None
            records.append(LiveArrival(
                source=SOURCE, entity_id=entity.id,
                vehicle_id=(descriptor.id or descriptor.label) if descriptor else None,
                trip_id=trip_id, local_trip_id=trip_id if trip_id in (local_trip_ids or set()) else None,
                route_id=route_id, local_route_id=route_id if route_id in (local_route_ids or set()) else None,
                start_date=trip.start_date if trip else None,
                schedule_relationship=trip.schedule_relationship if trip else None,
                stop_id=stop_id, local_stop_id=stop_id if stop_id in (local_stop_ids or set()) else None,
                stop_sequence=stop_update.stop_sequence, predicted_arrival=arrival,
                delay_seconds=event.delay if event else None,
                trip_update_timestamp=update_time, trip_update_age_seconds=round(update_age, 3),
            ))
    return FeedResult(source=SOURCE, retrieved_at=current, feed_timestamp=feed_time,
                      feed_version=feed.header.feed_version, status="available",
                      raw_entity_count=len(feed.entity), record_count=len(records),
                      rejected_invalid_count=invalid_count, rejected_stale_count=stale_count,
                      rejected_malformed_count=malformed_count,
                      rejected_future_timestamp_count=future_count,
                      records=records)
