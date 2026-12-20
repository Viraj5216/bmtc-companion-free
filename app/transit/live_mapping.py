"""Conservative helpers for matching GTFS directions to live route entries.

These helpers intentionally require independent direction and stop-sequence
evidence before assigning VERIFIED. Route-number equality alone is never enough.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
import re
from typing import Any


CONFIDENCE = {"VERIFIED", "PROBABLE", "AMBIGUOUS", "UNMATCHED"}


def normalize(value: str | None) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).split())


def _similarity(a: str | None, b: str | None) -> float:
    na, nb = normalize(a), normalize(b)
    return SequenceMatcher(None, na, nb).ratio() if na and nb else 0.0


@dataclass(frozen=True)
class RouteDirection:
    route_id: str
    route_name: str
    origin: str
    destination: str
    stops: tuple[str, ...]
    direction: str | None = None


@dataclass(frozen=True)
class MappingResult:
    confidence: str
    live_route_id: str | None
    reason: str
    candidate_ids: tuple[str, ...] = ()


def classify_route(gtfs: RouteDirection, candidates: list[RouteDirection]) -> MappingResult:
    """Classify plausible live route candidates without guessing on route names."""
    plausible = []
    reverse_seen = False
    gtfs_number = normalize(gtfs.route_name)
    for live in candidates:
        number_match = bool(gtfs_number and gtfs_number == normalize(live.route_name))
        endpoint_forward = (normalize(gtfs.origin) == normalize(live.origin) and
                            normalize(gtfs.destination) == normalize(live.destination))
        endpoint_reverse = (normalize(gtfs.origin) == normalize(live.destination) and
                            normalize(gtfs.destination) == normalize(live.origin))
        if endpoint_reverse and not endpoint_forward:
            reverse_seen = True
            continue
        # Route numbers are useful for candidate generation, never sufficient
        # evidence by themselves.
        if not (number_match or endpoint_forward):
            continue
        stop_similarity = _similarity(" | ".join(gtfs.stops), " | ".join(live.stops))
        exact_sequence = (len(gtfs.stops) >= 2 and len(live.stops) >= 2 and
                          tuple(map(normalize, gtfs.stops)) == tuple(map(normalize, live.stops)))
        direction_match = (not gtfs.direction or not live.direction or
                           normalize(gtfs.direction) == normalize(live.direction))
        score = (int(number_match) + int(endpoint_forward) + int(exact_sequence) +
                 int(stop_similarity >= 0.8) + int(direction_match))
        plausible.append((score, live, number_match, endpoint_forward,
                          exact_sequence, stop_similarity, direction_match))

    if not plausible:
        reason = "direction_mismatch" if reverse_seen else "no_reliable_candidate"
        return MappingResult("UNMATCHED", None, reason)
    plausible.sort(key=lambda item: (-item[0], item[1].route_id))
    best = plausible[0]
    tied = [item for item in plausible if item[0] == best[0]]
    if len(tied) > 1:
        return MappingResult("AMBIGUOUS", None, "multiple_equally_supported_candidates",
                             tuple(item[1].route_id for item in tied))
    _, live, number_match, endpoints, exact_sequence, stop_similarity, direction_match = best
    if endpoints and exact_sequence and direction_match:
        return MappingResult("VERIFIED", live.route_id, "matching_direction_and_exact_ordered_stops",
                             (live.route_id,))
    if (endpoints and direction_match and (number_match or stop_similarity >= 0.8)):
        return MappingResult("PROBABLE", live.route_id, "direction_and_multiple_fields_match_but_sequence_incomplete",
                             (live.route_id,))
    return MappingResult("UNMATCHED", None, "insufficient_independent_evidence",
                         tuple(item[1].route_id for item in plausible))


@dataclass(frozen=True)
class VehicleValidation:
    valid: bool
    stale: bool
    reason: str


@dataclass(frozen=True)
class StopCandidate:
    stop_id: str
    name: str
    lat: float
    lon: float
    distance_m: float
    confidence: str


def resolve_live_stops(gtfs_name: str, gtfs_lat: float, gtfs_lon: float,
                       live_candidates: list[dict[str, Any]],
                       exact_distance_m: float = 25.0) -> list[StopCandidate]:
    """Score nearby API stops while retaining every returned candidate.

    An exact stop name and near-identical coordinates are strong evidence; names
    alone never establish a verified stop ID mapping. Tied close matches are
    deliberately returned as AMBIGUOUS instead of selecting one.
    """
    ranked = []
    for candidate in live_candidates:
        try:
            stop_id = candidate["stop_id"]
            name = candidate["stop_name"]
            lat, lon = float(candidate["stop_lat"]), float(candidate["stop_lon"])
            distance = float(candidate.get("distance", _haversine_m(gtfs_lat, gtfs_lon, lat, lon)))
        except (KeyError, TypeError, ValueError):
            continue
        exact_name = normalize(gtfs_name) == normalize(name)
        close = distance <= exact_distance_m
        confidence = "VERIFIED" if exact_name and close else (
            "PROBABLE" if distance <= 250 and _similarity(gtfs_name, name) >= 0.75 else "UNMATCHED")
        ranked.append(StopCandidate(str(stop_id), str(name), lat, lon, distance, confidence))
    close_matches = [x for x in ranked if x.confidence == "VERIFIED"]
    if len(close_matches) > 1:
        ranked = [StopCandidate(x.stop_id, x.name, x.lat, x.lon, x.distance_m,
                                "AMBIGUOUS" if x in close_matches else x.confidence) for x in ranked]
    return sorted(ranked, key=lambda x: (x.distance_m, x.stop_id))


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    from math import asin, cos, radians, sin, sqrt
    dlat, dlon = radians(lat2-lat1), radians(lon2-lon1)
    a = sin(dlat/2)**2 + cos(radians(lat1))*cos(radians(lat2))*sin(dlon/2)**2
    return 6_371_000 * 2 * asin(sqrt(a))


def validate_vehicle_record(record: Any, now: datetime | None = None,
                            max_age_seconds: int = 120) -> VehicleValidation:
    """Validate a normalized live vehicle record; never infer from schedules."""
    if not isinstance(record, dict):
        return VehicleValidation(False, False, "record_not_object")
    vehicle = record.get("vNo")
    position = record.get("position")
    timestamp = record.get("timestamp")
    if not isinstance(vehicle, str) or not vehicle.strip():
        return VehicleValidation(False, False, "missing_vehicle_number")
    if not isinstance(position, dict):
        return VehicleValidation(False, False, "missing_position")
    try:
        lat, lon = float(position["lat"]), float(position["lon"])
    except (KeyError, TypeError, ValueError):
        return VehicleValidation(False, False, "invalid_position")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return VehicleValidation(False, False, "invalid_position")
    try:
        if isinstance(timestamp, (int, float)):
            observed = datetime.fromtimestamp(timestamp / 1000 if timestamp > 10**11 else timestamp,
                                              tz=timezone.utc)
        elif isinstance(timestamp, str):
            observed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            observed = observed.replace(tzinfo=timezone.utc) if observed.tzinfo is None else observed
        else:
            raise ValueError("missing timestamp")
    except (ValueError, OverflowError, OSError):
        return VehicleValidation(False, False, "missing_or_invalid_timestamp")
    current = now or datetime.now(timezone.utc)
    current = current.replace(tzinfo=timezone.utc) if current.tzinfo is None else current
    age = (current - observed).total_seconds()
    if age < -30:
        return VehicleValidation(False, False, "timestamp_in_future")
    if age > max_age_seconds:
        return VehicleValidation(True, True, "stale_live_record")
    return VehicleValidation(True, False, "fresh_live_record")
