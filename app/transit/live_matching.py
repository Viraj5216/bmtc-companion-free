"""Live feed identity, direction and continuation matching for journeys."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time as dt_time, timedelta, timezone
import math
import re
import sqlite3
from app.transit.database import connect_timetable
import time
from typing import Any

from app.integrations.reclaim_city.schemas import FeedResult, LiveArrival, LiveVehicle
from app.transit.journey_helpers import _stop
from app.transit.journey_ranking import option_journey_type
from app.transit.models import Journey, JourneyLeg, Stop
from app.transit.planner import is_service_active_on, parse_gtfs_time, to_ist

MAX_LIVE_FEED_AGE_SECONDS = 75
MAX_LIVE_RECORD_AGE_SECONDS = 120
MAX_PASSED_ARRIVAL_SECONDS = 60
MIN_LIVE_MULTILEG_BUDGET_SECONDS = 0.20
MOVING_AWAY_TOLERANCE_M = 150

def route_gets_closer(distances_m: list[float | None], origin_index: int,
                      tolerance_m: float = MOVING_AWAY_TOLERANCE_M) -> bool | None:
    """Return whether a later pattern stop gets meaningfully closer to a destination.

    ``None`` means the pattern cannot be judged from the available coordinates.
    """
    if (origin_index < 0 or origin_index >= len(distances_m) or
            distances_m[origin_index] is None):
        return None
    later = [distance for distance in distances_m[origin_index + 1:] if distance is not None]
    if not later:
        return None
    return distances_m[origin_index] - min(later) >= tolerance_m


class LiveJourneyMatching:
    @staticmethod
    def _normalize_headsign(value: str | None) -> str:
        return re.sub(r"[^a-z0-9]+", " ", (value or "").casefold()).strip()

    def _reclaim_gtfs_direction(self, route_id: str, towards: str | None,
                                boarding_stop_ids: set[str] | None = None,
                                diagnostics: dict[str, str] | None = None) -> list[dict[str, str]] | None:
        """Resolve an exact local route and feed headsign to one ordered GTFS path.

        The headsign may identify an intermediate stop. It must occur after a
        selected boarding stop in exactly one non-circular GTFS pattern.
        """
        if not towards:
            if diagnostics is not None: diagnostics["reject_reason"] = "no_towards_value"
            return None
        if not route_id:
            if diagnostics is not None: diagnostics["reject_reason"] = "label_not_in_gtfs"
            return None
        if not boarding_stop_ids:
            if diagnostics is not None: diagnostics["reject_reason"] = "no_feasible_path"
            return None
        wanted = self._normalize_headsign(towards)
        boarding_key=tuple(sorted(boarding_stop_ids))
        cache_key=(route_id,wanted,boarding_key)
        if cache_key in self._reclaim_direction_cache:
            if diagnostics is not None and self._reclaim_direction_cache[cache_key] is None:
                diagnostics["reject_reason"] = self._reclaim_direction_reject_cache.get(cache_key, "towards_not_a_pattern_terminal")
            return self._reclaim_direction_cache[cache_key]
        candidates = {tuple(stop_id for _seq, stop_id in pattern)
                      for pattern in self._route_patterns(route_id)}
        candidates = {pattern for pattern in candidates if len(pattern) >= 2 and
                      len(pattern) == len(set(pattern))}
        if not candidates:
            self._reclaim_direction_cache[cache_key]=None
            self._reclaim_direction_reject_cache[cache_key]="label_not_in_gtfs"
            if diagnostics is not None: diagnostics["reject_reason"]="label_not_in_gtfs"
            return None
        all_ids = tuple(dict.fromkeys(stop_id for pattern in candidates for stop_id in pattern))
        placeholders = ",".join("?" for _ in all_ids)
        with connect_timetable(self.database) as db:
            names = {str(stop_id): str(name) for stop_id, name in db.execute(
                f"SELECT stop_id,name FROM stops WHERE stop_id IN ({placeholders})", all_ids).fetchall()}
        matching = []
        for pattern in candidates:
            board_indexes=[i for i,stop_id in enumerate(pattern) if stop_id in boarding_stop_ids]
            towards_indexes=[]
            for index,stop_id in enumerate(pattern):
                candidate=self._normalize_headsign(names.get(stop_id))
                if candidate and (candidate==wanted or (min(len(candidate),len(wanted))>=7 and
                        (candidate in wanted or wanted in candidate))):
                    towards_indexes.append(index)
            if any(board_index < towards_index for board_index in board_indexes
                   for towards_index in towards_indexes):
                matching.append(pattern)
        if len(matching) != 1:
            self._reclaim_direction_cache[cache_key]=None
            reason="ambiguous_multiple_patterns" if len(matching)>1 else "towards_not_a_pattern_terminal"
            self._reclaim_direction_reject_cache[cache_key]=reason
            if diagnostics is not None: diagnostics["reject_reason"]=reason
            return None
        result=[{"local_stop_id": stop_id, "live_stop_id": None} for stop_id in matching[0]]
        self._reclaim_direction_cache[cache_key]=result
        return result

    def _reclaim_gtfs_direction_from_label(self, route_label: str | None, towards: str | None,
                                            boarding_stop_ids: set[str],
                                            diagnostics: dict[str, str] | None = None) -> tuple[str, list[dict[str, str]]] | None:
        """Resolve a feed route label + its explicit ``towards`` headsign to GTFS.

        This is a conservative fallback for different static-feed versions. It
        never treats a route number by itself as proof: the feed headsign must
        identify one ordered pattern, and that pattern must run from the
        locally selected boarding stop. If variants remain, the record stays
        unmatched rather than choosing one by name similarity.
        """
        label = self._normalize_headsign(route_label)
        wanted = self._normalize_headsign(towards)
        if not wanted:
            if diagnostics is not None: diagnostics["reject_reason"]="no_towards_value"
            return None
        if not label:
            if diagnostics is not None: diagnostics["reject_reason"]="label_not_in_gtfs"
            return None
        if not boarding_stop_ids:
            if diagnostics is not None: diagnostics["reject_reason"]="no_feasible_path"
            return None

        if self._route_short_names_cache is None:
            with connect_timetable(self.database) as db:
                rows = db.execute("SELECT route_id,short_name FROM routes WHERE short_name IS NOT NULL").fetchall()
            self._route_short_names_cache = [(str(route_id), self._normalize_headsign(str(short_name)))
                                             for route_id, short_name in rows]
        normalized_routes = self._route_short_names_cache
        # Prefer exact full-label matches. Only consider a longer service
        # variant (for example, a feed omitting a suffix) when no exact
        # candidate can satisfy both the headsign and boarding-stop evidence.
        route_groups = [
            [route_id for route_id, name in normalized_routes if name == label],
            [route_id for route_id, name in normalized_routes if name.startswith(label + " ")],
        ]
        saw_route=False
        saw_ambiguous=False
        for route_ids in route_groups:
            saw_route = saw_route or bool(route_ids)
            patterns: dict[tuple[str, tuple[str, ...]], None] = {}
            for route_id in route_ids:
                for raw_pattern in self._route_patterns(route_id):
                    pattern = tuple(stop_id for _seq, stop_id in raw_pattern)
                    if len(pattern) < 2 or len(pattern) != len(set(pattern)):
                        continue
                    if not boarding_stop_ids.intersection(pattern):
                        continue
                    patterns[(route_id, pattern)] = None
            pattern_stop_ids = tuple(dict.fromkeys(stop_id for _route_id, pattern in patterns for stop_id in pattern))
            if not pattern_stop_ids:
                continue
            with connect_timetable(self.database) as db:
                stop_names = {str(stop_id): str(name) for stop_id, name in db.execute(
                    "SELECT stop_id,name FROM stops WHERE stop_id IN (%s)" %
                    ",".join("?" for _ in pattern_stop_ids), pattern_stop_ids).fetchall()}
            matches: dict[tuple[str, tuple[str, ...]], list[dict[str, str]]] = {}
            for route_id, pattern in patterns:
                board_indexes=[i for i,stop_id in enumerate(pattern) if stop_id in boarding_stop_ids]
                towards_indexes=[]
                for index,stop_id in enumerate(pattern):
                    candidate=self._normalize_headsign(stop_names.get(stop_id))
                    if candidate and (candidate==wanted or (min(len(candidate),len(wanted))>=7 and
                            (candidate in wanted or wanted in candidate))):
                        towards_indexes.append(index)
                if not any(board_index < towards_index for board_index in board_indexes
                           for towards_index in towards_indexes):
                    continue
                matches[(route_id, pattern)] = [
                    {"local_stop_id": stop_id, "live_stop_id": None} for stop_id in pattern]
            if len(matches) == 1:
                (route_id, _pattern), sequence = next(iter(matches.items()))
                return route_id, sequence
            if matches:
                # An exact label exists but still identifies multiple service
                # patterns. A suffix fallback cannot safely resolve that.
                saw_ambiguous=True
                break
        if diagnostics is not None:
            diagnostics["reject_reason"] = ("ambiguous_multiple_patterns" if saw_ambiguous else
                "towards_not_a_pattern_terminal" if saw_route else "label_not_in_gtfs")
        return None

    def _sequence_matches(self, route_id: str, sequence: int | None, stop_id: str,
                          origin_id: str | None = None, destination_id: str | None = None) -> bool:
        for pattern in self._route_patterns(route_id):
            if sequence is None:
                if origin_id is None or destination_id is None:
                    continue
                origins = [seq for seq, sid in pattern if sid == origin_id]
                destinations = [seq for seq, sid in pattern if sid == destination_id]
                target = [seq for seq, sid in pattern if sid == stop_id]
                if any(o < d and any((stop_id == origin_id and x == o) or
                                     (stop_id == destination_id and x == d)
                                     for x in target)
                       for o in origins for d in destinations):
                    return True
                continue
            at = [seq for seq, sid in pattern if seq == sequence and sid == stop_id]
            if not at:
                continue
            if origin_id is None or destination_id is None:
                return True
            origins = [seq for seq, sid in pattern if sid == origin_id]
            destinations = [seq for seq, sid in pattern if sid == destination_id]
            for target_seq in at:
                if stop_id == origin_id and target_seq in origins and any(target_seq < d for d in destinations):
                    return True
                if stop_id == destination_id and target_seq in destinations and any(o < target_seq for o in origins):
                    return True
                # A live vehicle can still be approaching the boarding stop;
                # accept it only if the same trip pattern places it before the
                # destination in the verified journey direction.
                if stop_id not in {origin_id, destination_id} and any(target_seq < d for d in destinations):
                    return True
        return False

    def _vehicle_approaches_boarding(self, route_id: str, current_sequence: int | None,
                                    current_stop_id: str | None, origin_id: str,
                                    destination_id: str) -> bool:
        if current_sequence is None or not current_stop_id:
            return False
        for pattern in self._route_patterns(route_id):
            by_sequence = {seq: sid for seq, sid in pattern}
            if by_sequence.get(current_sequence) != current_stop_id:
                continue
            origins = [seq for seq, sid in pattern if sid == origin_id]
            destinations = [seq for seq, sid in pattern if sid == destination_id]
            # Vehicle stop_sequence identifies the stop it is approaching.
            # Once that sequence is beyond the boarding stop it cannot serve
            # this request, even if it remains before the destination.
            if any(current_sequence <= origin < destination
                   for origin in origins for destination in destinations):
                return True
        return False

    def _mapped_trip_supports_segment(self, trip_id: str, route_id: str, origin_id: str,
                                      destination_id: str, stop_id: str | None = None,
                                      stop_sequence: int | None = None) -> bool:
        """Verify a mapped live trip against route, ordered stops and its feed sequence."""
        with connect_timetable(self.database) as db:
            trip=db.execute("SELECT route_id FROM trips WHERE trip_id=?",(trip_id,)).fetchone()
            if not trip or trip[0]!=route_id:
                return False
            records=db.execute("SELECT stop_id,seq FROM stop_times WHERE trip_id=? ORDER BY seq",(trip_id,)).fetchall()
        origins=[int(seq) for sid,seq in records if sid==origin_id]
        destinations=[int(seq) for sid,seq in records if sid==destination_id]
        if not any(o<d for o in origins for d in destinations):
            return False
        if stop_id is not None and not any(sid==stop_id for sid,_ in records):
            return False
        if stop_id is None or stop_sequence is None:
            return True
        return any(sid==stop_id and int(seq)==stop_sequence for sid,seq in records) and any(
            stop_sequence<=o<d for o in origins for d in destinations)

    def _mapped_trip_has_stop(self, trip_id: str, route_id: str, stop_id: str,
                              stop_sequence: int | None) -> bool:
        with connect_timetable(self.database) as db:
            row=db.execute("SELECT route_id FROM trips WHERE trip_id=?",(trip_id,)).fetchone()
            if not row or row[0]!=route_id:
                return False
            if stop_sequence is None:
                return db.execute("SELECT 1 FROM stop_times WHERE trip_id=? AND stop_id=? LIMIT 1",
                                  (trip_id,stop_id)).fetchone() is not None
            return db.execute("SELECT 1 FROM stop_times WHERE trip_id=? AND stop_id=? AND seq=? LIMIT 1",
                              (trip_id,stop_id,stop_sequence)).fetchone() is not None

    @staticmethod
    def _as_model(record):
        return record.model_dump(mode="json") if hasattr(record, "model_dump") else record

    @staticmethod
    def _is_feed_timestamp_fresh(feed_time: datetime | None, now_utc: datetime) -> bool:
        if feed_time is None:
            return True
        age = (now_utc - feed_time.astimezone(timezone.utc)).total_seconds()
        return -30 <= age <= MAX_LIVE_FEED_AGE_SECONDS

    @staticmethod
    def _is_vehicle_fresh(vehicle: LiveVehicle, now_utc: datetime) -> bool:
        age = (now_utc - vehicle.position_timestamp.astimezone(timezone.utc)).total_seconds()
        return (
            vehicle.gps_fix_age_seconds <= MAX_LIVE_RECORD_AGE_SECONDS
            and -30 <= age <= MAX_LIVE_RECORD_AGE_SECONDS
        )

    @staticmethod
    def _is_arrival_fresh(arrival: LiveArrival, now_utc: datetime) -> bool:
        update_age = (now_utc - arrival.trip_update_timestamp.astimezone(timezone.utc)).total_seconds()
        passed = (now_utc - arrival.predicted_arrival.astimezone(timezone.utc)).total_seconds()
        return (
            arrival.trip_update_age_seconds <= MAX_LIVE_RECORD_AGE_SECONDS
            and -30 <= update_age <= MAX_LIVE_RECORD_AGE_SECONDS
            and passed <= MAX_PASSED_ARRIVAL_SECONDS
        )

    def _candidate_live(self, journey: Journey, snapshot: dict[str, FeedResult]) -> dict[str, Any]:
        now_utc = to_ist(self.now_fn()).astimezone(timezone.utc)
        route_ids = journey.route_id.split("+")
        if len(route_ids) != 1:
            # Transfer options remain scheduled until each distinct leg has a
            # separately evidenced live direction and a feasible live connection.
            return {"status": "unavailable_for_transfer", "vehicles": [], "arrivals": [],
                    "reason": "live_leg_and_connection_matching_not_established"}
        route_id = route_ids[0]
        if not self.registry.route_is_verified(route_id):
            return {"status": "unmapped_route", "vehicles": [], "arrivals": []}
        feed_health = snapshot.get("status")
        if feed_health and (feed_health.status != "available" or not self._is_feed_timestamp_fresh(feed_health.generated_at, now_utc)):
            health_status = "unavailable" if feed_health.status == "unavailable" else "stale"
            return {"status": health_status,
                    "vehicles": [], "arrivals": [],
                    "feed_health": {"status": health_status, "ok": feed_health.ok if health_status == "available" else False,
                        "error": feed_health.error or ("stale_feed_health" if health_status == "stale" else None),
                        "feed_time": feed_health.generated_at.isoformat() if feed_health.generated_at else None,
                        "retrieved_at": feed_health.retrieved_at.isoformat(),
                        "request_metadata": feed_health.request_metadata}}
        vehicles_feed, arrivals_feed = snapshot["vehicles"], snapshot["trip_updates"]
        vehicles_fresh = vehicles_feed.status == "available" and self._is_feed_timestamp_fresh(vehicles_feed.feed_timestamp, now_utc)
        arrivals_fresh = arrivals_feed.status == "available" and self._is_feed_timestamp_fresh(arrivals_feed.feed_timestamp, now_utc)
        if not vehicles_fresh and not arrivals_fresh:
            any_stale = vehicles_feed.status in {"available", "stale"} or arrivals_feed.status in {"available", "stale"}
            return {"status": "stale" if any_stale else "unavailable", "vehicles": [], "arrivals": [],
                    "feed_status": {
                        "vehicles": "stale" if vehicles_feed.status == "available" and not vehicles_fresh else vehicles_feed.status,
                        "trip_updates": "stale" if arrivals_feed.status == "available" and not arrivals_fresh else arrivals_feed.status,
                    }}
        local_origin, local_dest = journey.origin.id, journey.destination.id
        arrivals = []
        vehicle_by_trip = {}
        vehicle_by_id = {}
        stale_rejected = False
        checked_trip_ids: dict[str,bool] = {}
        for vehicle in vehicles_feed.records if vehicles_fresh else []:
            if not isinstance(vehicle, LiveVehicle) or self.registry.local_route_id(vehicle.route_id) != route_id:
                continue
            if not self._is_vehicle_fresh(vehicle, now_utc):
                stale_rejected = True
                continue
            local_current_stop = self.registry.local_stop_id(vehicle.current_stop_id) if vehicle.current_stop_id else None
            mapped_trip=self.registry.local_trip_id(vehicle.trip_id) if vehicle.trip_id else None
            if mapped_trip:
                valid=checked_trip_ids.get(mapped_trip)
                if valid is None:
                    valid=self._mapped_trip_supports_segment(mapped_trip,route_id,local_origin,local_dest,
                        local_current_stop,vehicle.current_stop_sequence)
                    checked_trip_ids[mapped_trip]=valid
                if not valid:
                    continue
            # An unmatched trip ID may inform a position only when the live
            # route/stop identifiers and this vehicle's sequence match GTFS.
            if self._vehicle_approaches_boarding(route_id, vehicle.current_stop_sequence,
                                                 local_current_stop, local_origin, local_dest):
                vehicle_by_trip[(vehicle.trip_id, vehicle.vehicle_id)] = vehicle
                if vehicle.vehicle_id:
                    vehicle_by_id[vehicle.vehicle_id] = vehicle
        for arrival in arrivals_feed.records if arrivals_fresh else []:
            if not isinstance(arrival, LiveArrival) or self.registry.local_route_id(arrival.route_id) != route_id:
                continue
            if not self._is_arrival_fresh(arrival, now_utc):
                stale_rejected = True
                continue
            mapped_stop = self.registry.local_stop_id(arrival.stop_id)
            if mapped_stop not in {local_origin, local_dest}:
                continue
            if not self._sequence_matches(route_id, arrival.stop_sequence, mapped_stop, local_origin, local_dest):
                continue
            matched_trip = self.registry.local_trip_id(arrival.trip_id) if arrival.trip_id else None
            if matched_trip:
                valid=checked_trip_ids.get(matched_trip)
                if valid is None:
                    valid=self._mapped_trip_supports_segment(matched_trip,route_id,local_origin,local_dest,
                        mapped_stop,arrival.stop_sequence)
                    checked_trip_ids[matched_trip]=valid
                elif valid:
                    valid=self._mapped_trip_supports_segment(matched_trip,route_id,local_origin,local_dest,
                        mapped_stop,arrival.stop_sequence)
                if not valid:
                    continue
            linked_vehicle = vehicle_by_id.get(arrival.vehicle_id) if arrival.vehicle_id else None
            if linked_vehicle is None and arrival.trip_id:
                linked_vehicle = next((v for v in vehicle_by_trip.values() if v.trip_id == arrival.trip_id), None)
            item = {"source": arrival.source, "stop_id": mapped_stop, "live_stop_id": arrival.stop_id,
                    "vehicle_id": arrival.vehicle_id, "live_trip_id": arrival.trip_id,
                    "local_trip_id": matched_trip, "trip_id_mapping": "VERIFIED" if matched_trip else "UNMATCHED",
                    "prediction_usable": bool(matched_trip),
                    "predicted_arrival": arrival.predicted_arrival.isoformat(),
                    "delay_seconds": arrival.delay_seconds,
                    "prediction_timestamp": arrival.trip_update_timestamp.isoformat(),
                    "prediction_age_seconds": arrival.trip_update_age_seconds,
                    "vehicle_position_match": "same_vehicle_or_trip" if linked_vehicle else "no_matching_fresh_vehicle_position",
                    "vehicle_position": ({"vehicle_id": linked_vehicle.vehicle_id,
                        "registration": linked_vehicle.registration,"latitude": linked_vehicle.latitude,
                        "longitude": linked_vehicle.longitude,"bearing": linked_vehicle.bearing,
                        "gps_timestamp": linked_vehicle.position_timestamp.isoformat(),
                        "gps_age_seconds": linked_vehicle.gps_fix_age_seconds} if linked_vehicle else None)}
            arrivals.append(item)
        vehicles = []
        for vehicle in vehicle_by_trip.values():
            vehicles.append({"source": vehicle.source, "vehicle_id": vehicle.vehicle_id,
                "registration": vehicle.registration, "latitude": vehicle.latitude, "longitude": vehicle.longitude,
                "bearing": vehicle.bearing, "gps_timestamp": vehicle.position_timestamp.isoformat(),
                "gps_age_seconds": vehicle.gps_fix_age_seconds,
                "live_trip_id": vehicle.trip_id,
                "local_trip_id": self.registry.local_trip_id(vehicle.trip_id) if vehicle.trip_id else None,
                "trip_id_mapping": "VERIFIED" if vehicle.trip_id and self.registry.local_trip_id(vehicle.trip_id) else "UNMATCHED",
                "current_stop_id": self.registry.local_stop_id(vehicle.current_stop_id) if vehicle.current_stop_id else None,
                "current_stop_sequence": vehicle.current_stop_sequence,
                "current_status": vehicle.current_status})
        arrivals.sort(key=lambda r: r["predicted_arrival"])
        live_status = "available" if (arrivals or vehicles) else ("stale" if stale_rejected else "no_matching_live_records")
        return {"status": live_status,
                "vehicles": vehicles, "arrivals": arrivals,
                "feed_status": {"vehicles": vehicles_feed.status, "trip_updates": arrivals_feed.status},
                "feed_timestamps": {"vehicles": vehicles_feed.feed_timestamp.isoformat() if vehicles_feed.feed_timestamp else None,
                                    "trip_updates": arrivals_feed.feed_timestamp.isoformat() if arrivals_feed.feed_timestamp else None},
                "retrieved_at": {"vehicles": vehicles_feed.retrieved_at.isoformat(),
                                 "trip_updates": arrivals_feed.retrieved_at.isoformat()},
                "feed_health": {"status": feed_health.status if feed_health else "not_checked",
                                "ok": feed_health.ok if feed_health else None,
                                "error": feed_health.error if feed_health else None,
                                "retrieved_at": feed_health.retrieved_at.isoformat() if feed_health else None},
                "request_metadata": {"vehicles": vehicles_feed.request_metadata,
                                     "trip_updates": arrivals_feed.request_metadata}}
    def _live_first_bus_continuations(self, origins: list[Stop], destination: str,
            nearby_live: dict[str, Any], now_ist: datetime, *, max_transfers: int,
            route_eta_arrivals: list[dict[str, Any]] | None = None,
            max_transfer_wait_seconds: int, max_walk_m: int,
            deadline: float | None = None,
            live_matching_status: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Build live-first, scheduled-next options only from exact route sequences.

        Reclaim route-level arrivals do not identify a GTFS trip. Their
        interchange time is a GTFS running-time estimate, never a live ETA;
        downstream buses are real scheduled GTFS departures.
        """
        if not route_eta_arrivals and not nearby_live.get("buses"):
            return []
        deadline=deadline if deadline is not None else float("inf")
        matching_status=live_matching_status if live_matching_status is not None else {}
        def mark_partial(reason: str) -> None:
            matching_status["partial"]=True
            if (not matching_status.get("limit_hit") or
                    reason in {"live_matching_deadline","overall_deadline"}):
                matching_status["limit_hit"]=reason
        def deadline_reached() -> bool:
            if time.monotonic()>=deadline:
                mark_partial("live_matching_deadline")
                return True
            return False
        origin_ids={stop.id for stop in origins}
        destination_stops=self.planner._resolve_stop_group(destination)
        destination_ids={stop.id for stop in destination_stops}
        buses=list(nearby_live.get("buses",[]))
        # A route-level stop ETA is independent of GPS. Use it as a live
        # boarding-time anchor only when the connector already verified that
        # exact live route against a complete ordered GTFS trip pattern.
        for arrival in route_eta_arrivals or []:
            mapping=arrival.get("route_mapping") or {}
            sequence=mapping.get("stop_sequence") or []
            try:
                eta_value=float(arrival.get("eta_value"))
            except (TypeError,ValueError,OverflowError):
                continue
            feed_age=arrival.get("age_seconds",arrival.get("feed_age_seconds",10**9))
            eta_unit=arrival.get("eta_unit")
            eta_seconds=eta_value*60 if eta_unit=="minutes" else eta_value
            if (arrival.get("verification_level")!="route_level" or
                    eta_unit not in {"minutes","seconds_provisional"} or
                    feed_age>90 or
                    not math.isfinite(eta_seconds) or eta_seconds<0 or eta_seconds>60*60 or
                    mapping.get("confidence")!="VERIFIED" or not sequence or
                    str(mapping.get("local_route_id") or "")!=str(arrival.get("route_id") or "") or
                    str(arrival.get("stop_id") or "") not in origin_ids):
                continue
            live_route_id=arrival.get("live_route_id") or mapping.get("live_route_id")
            if not live_route_id:
                continue
            buses.append({
                "route_eta_anchor":True,
                "route_id":str(live_route_id),
                "route_name":arrival.get("route_name"),
                "local_route_id":str(mapping.get("local_route_id") or arrival.get("route_id") or ""),
                "route_mapping_confidence":"VERIFIED",
                "route_mapping":mapping,
                "next_stop_id":mapping.get("live_origin_stop_id"),
                "vehicle_id":arrival.get("vehicle_id"),
                "registration":arrival.get("registration"),
                "gps_age_seconds":feed_age,
                "distance_to_stop_m":None,
                "boarding_eta_seconds":eta_seconds,
                "boarding_eta_unit":"seconds",
                "boarding_eta_source_unit":eta_unit,
                "arrival_record":arrival,
                "source":arrival.get("source","Reclaim City GTFS-Realtime"),
            })
        # One closest fresh vehicle per verified route/direction avoids identical
        # plans when several buses on the same line appear in the same radius.
        by_route={}
        for bus in buses:
            match=bus.get("variant_match") or {}
            remaining=match.get("remaining_candidates") or []
            evidence_candidate=(remaining[0] if len(remaining)==1 and
                match.get("gps_fresh") and match.get("direction_verified") and
                match.get("confidence")=="verified_direction" else None)
            route_id=bus.get("local_route_id") or (evidence_candidate or {}).get("route_id")
            live_id=bus.get("route_id")
            exact_route_verified=bus.get("route_mapping_confidence")=="VERIFIED"
            if not route_id or not live_id or (not exact_route_verified and not evidence_candidate):
                continue
            if (bus.get("gps_age_seconds",10**9)>120 or
                    (not bus.get("route_eta_anchor") and bus.get("distance_to_stop_m",10**9)>600)):
                continue
            route_key=(str(route_id),str(live_id),str(bus.get("registration") or bus.get("vehicle_id") or ""))
            old=by_route.get(route_key)
            def quality(candidate):
                distance=candidate.get("distance_to_stop_m")
                return (float(distance) if isinstance(distance,(int,float)) else float("inf"),
                    candidate.get("gps_age_seconds",10**9))
            if old is None or quality(bus)<quality(old):
                by_route[route_key]=bus

        output=[]
        now_ist=to_ist(now_ist)
        for (local_route_id,_live_route_id,_vehicle_identity),bus in sorted(by_route.items(),key=lambda item:(
                item[1].get("boarding_eta_seconds") if item[1].get("boarding_eta_seconds") is not None else float("inf"),
                item[1].get("gps_age_seconds",10**9),str(item[0]))):
            if deadline_reached():
                break
            match=bus.get("variant_match") or {}
            remaining=match.get("remaining_candidates") or []
            evidence_candidate=(remaining[0] if len(remaining)==1 and
                match.get("gps_fresh") and match.get("direction_verified") and
                match.get("confidence")=="verified_direction" else None)
            if bus.get("route_eta_anchor"):
                mapping=bus.get("route_mapping") or {}
            elif evidence_candidate and evidence_candidate.get("route_id")==local_route_id:
                mapping={"confidence":"VERIFIED","local_route_id":local_route_id,
                    "live_route_id":bus.get("route_id"),"stop_sequence":[
                        {"local_stop_id":stop_id,"live_stop_id":None}
                        for stop_id in evidence_candidate.get("ordered_stop_ids",[])]}
            else:
                continue
            sequence=mapping.get("stop_sequence",[]) if mapping.get("confidence")=="VERIFIED" and mapping.get("local_route_id")==local_route_id else []
            direction_basis=("feed-reported towards destination and route label matched one ordered GTFS pattern at this stop; trip identity remains unknown"
                if bus.get("route_eta_anchor") else
                "exact next-stop ID and verified ordered GTFS route sequence")
            if not sequence and evidence_candidate and evidence_candidate.get("route_id")==local_route_id:
                sequence=[{"local_stop_id":stop_id,"live_stop_id":None}
                    for stop_id in evidence_candidate.get("ordered_stop_ids",[])]
                direction_basis="unique fresh GTFS pattern supported by vehicle direction evidence"
            if not sequence:
                continue
            local_ids=[str(item.get("local_stop_id") or "") for item in sequence]
            next_id=str(bus.get("next_stop_id") or "")
            next_indexes=([i for i,stop_id in enumerate(local_ids) if stop_id in origin_ids]
                if bus.get("route_eta_anchor") else
                [i for i,item in enumerate(sequence) if item.get("live_stop_id") and str(item["live_stop_id"])==next_id])
            if not next_indexes and evidence_candidate:
                candidate_next=evidence_candidate.get("next_pattern_stop_index")
                if candidate_next is not None:
                    next_indexes=[int(candidate_next)]
            origin_indexes=[i for i,stop_id in enumerate(local_ids) if stop_id in origin_ids]
            # The feed's exact next-stop ID plus the complete mapped route order
            # is the direction evidence. Missing/ambiguous identities are skipped.
            if len(next_indexes)!=1 or len(origin_indexes)!=1:
                continue
            next_index=next_indexes[0]
            origin_index=origin_indexes[0]
            if any(stop_id in destination_ids and index < origin_index
                   for index,stop_id in enumerate(local_ids)):
                # The feed's explicit headsign identifies a pattern that has
                # already passed the requested destination before this stop.
                # Do not propose riding away and transferring back.
                identity=bus.get("vehicle_id") or bus.get("registration")
                if identity:
                    moving_away=matching_status.setdefault("moving_away",[])
                    identity=str(identity)
                    if identity not in moving_away:
                        moving_away.append(identity)
                continue
            if bus.get("route_eta_anchor"):
                next_indexes=[origin_index]
                next_index=origin_index
            else:
                next_index=next_indexes[0]
            if next_index>origin_index:
                destination_indexes=[index for index,stop_id in enumerate(local_ids)
                    if stop_id in destination_ids]
                # A vehicle that passed the boarding point can be marked away
                # only when every occurrence of the requested destination is
                # also behind its exact next stop in this ordered pattern.
                if (destination_indexes and not any(index>=next_index for index in destination_indexes)):
                    identity=bus.get("vehicle_id") or bus.get("registration")
                    if identity:
                        moving_away=matching_status.setdefault("moving_away",[])
                        identity=str(identity)
                        if identity not in moving_away:
                            moving_away.append(identity)
                continue  # vehicle has already passed this origin on this route
            with connect_timetable(self.database) as db:
                db.row_factory=sqlite3.Row
                rows=db.execute("SELECT stop_id,name,lat,lon FROM stops WHERE stop_id IN (%s)" %
                    ",".join("?" for _ in set(local_ids)),tuple(dict.fromkeys(local_ids))).fetchall()
                stop_by_id={str(row["stop_id"]):Stop(str(row["stop_id"]),str(row["name"]),row["lat"],row["lon"]) for row in rows}
                route_row=db.execute("SELECT short_name,long_name FROM routes WHERE route_id=?",(local_route_id,)).fetchone()
            stops=[stop_by_id.get(stop_id) for stop_id in local_ids]
            if any(stop is None for stop in stops) or route_row is None:
                continue
            first_route_name=route_row["short_name"] or route_row["long_name"] or local_route_id
            boarding_eta_seconds=(float(bus.get("boarding_eta_seconds") or 0)
                if bus.get("route_eta_anchor") else 0.0)
            boarding_at=now_ist+timedelta(seconds=boarding_eta_seconds)
            # A route-level stop ETA can anchor a direct option only when the
            # dynamically mapped ordered GTFS pattern reaches the destination
            # after this boarding stop. The destination time remains a
            # timetable running-time estimate, never a live prediction.
            if bus.get("route_eta_anchor"):
                destination_indexes=[i for i,stop_id in enumerate(local_ids)
                    if stop_id in destination_ids and i>origin_index]
                if destination_indexes:
                    destination_index=min(destination_indexes)
                    ride_minutes=self._scheduled_running_estimate(local_route_id,local_ids,next_index,
                        destination_index,start_index=origin_index)
                    if ride_minutes is not None:
                        estimated_arrival_at=boarding_at+timedelta(minutes=ride_minutes)
                        journey_leg=JourneyLeg(local_route_id,str(first_route_name),"",stops[origin_index],
                            stops[destination_index],departure_at=boarding_at.isoformat(),
                            arrival_at=estimated_arrival_at.isoformat(),
                            stop_sequence=tuple(stops[origin_index:destination_index+1]),
                            service_date=now_ist.date().isoformat())
                        journey=Journey(local_route_id,str(first_route_name),journey_leg.origin,
                            journey_leg.destination,0,stop_sequence=journey_leg.stop_sequence,
                            departure_at=boarding_at.isoformat(),arrival_at=estimated_arrival_at.isoformat(),
                            service_date=now_ist.date().isoformat(),legs=(journey_leg,))
                        option=self._journey_dict(journey,None)
                        first=option["legs"][0]
                        vehicle={key:bus.get(key) for key in ("vehicle_id","registration","latitude","longitude",
                            "bearing","gps_timestamp","gps_age_seconds","distance_to_stop_m","next_stop_name",
                            "live_label","remaining_variant_count","variant_confidence","variant_match",
                            "next_stop_eta_value","next_stop_eta_unit","next_stop_eta_at","next_stop_eta_calibration")}
                        vehicle.update({"boarding_eta_seconds":boarding_eta_seconds,
                            "boarding_eta_unit":bus.get("boarding_eta_unit","seconds_provisional"),
                            "boarding_eta_source_unit":bus.get("boarding_eta_source_unit"),"verification_level":"route_level",
                            "trip_id_mapping":"UNMATCHED","route_id":local_route_id,
                            "route_mapping_confidence":"VERIFIED"})
                        first.update({"trip_id":None,"classification":"route_level_live",
                            "route_identity_verified":True,"live_identity_verified":False,
                            "scheduled":{"departure_at":None,"departure_time":None,
                                "arrival_at":estimated_arrival_at.isoformat(),"arrival_time":None,
                                "duration_seconds":None,"service_date":now_ist.date().isoformat()},
                            "live":{"status":"available","classification":"route_level_live",
                                "source":bus.get("source"),"vehicles":[vehicle],
                                "arrivals":[bus["arrival_record"]],"trip_id_mapping":"UNMATCHED",
                                "route_mapping":{"confidence":"VERIFIED","local_route_id":local_route_id,
                                    "live_route_id":bus.get("route_id")},
                                "estimate_minutes_from_next_stop":ride_minutes,
                                "estimated_destination_arrival_at":estimated_arrival_at.isoformat(),
                                "estimate_basis":"GTFS scheduled running time; not a live arrival prediction"}})
                        option["classification"]="route_level_live"
                        option["data_type"]="live_route_level_direct_with_timetable_estimate"
                        option["live_identity_verified"]=False
                        option["live"]={"status":"available","classification":"route_level_live",
                            "source":bus.get("source"),"vehicles":[vehicle],
                            "arrivals":[bus["arrival_record"]],"connection_guaranteed":False,
                            "estimate_basis":"GTFS scheduled running time; not a live arrival prediction"}
                        option["scheduled"]["departure_at"]=None
                        option["scheduled"]["departure_time"]=None
                        option["scheduled"]["duration_seconds"]=None
                        option["live_first_leg"]={"route_id":local_route_id,"route_name":first_route_name,
                            "vehicle_id":bus.get("vehicle_id"),"registration":bus.get("registration"),
                            "boarding_eta_seconds":boarding_eta_seconds,"boarding_eta_unit":bus.get("boarding_eta_unit","seconds_provisional"),
                            "boarding_eta_source_unit":bus.get("boarding_eta_source_unit"),
                            "trip_identity":"not supplied by feed","direction_basis":direction_basis,
                            "direction_towards":(bus.get("arrival_record") or {}).get("towards"),
                            "estimated_destination_arrival_at":estimated_arrival_at.isoformat(),
                            "estimate_basis":"GTFS scheduled running time; not a live arrival prediction"}
                        option["journey_estimate"]={"first_leg_boarding_at":boarding_at.isoformat(),
                            "boarding_eta_seconds":boarding_eta_seconds,"boarding_eta_unit":bus.get("boarding_eta_unit","seconds_provisional"),
                            "boarding_eta_source_unit":bus.get("boarding_eta_source_unit"),
                            "destination_arrival_at":estimated_arrival_at.isoformat(),
                            "destination_arrival_basis":"GTFS scheduled running time; not a live prediction",
                            "connection_guaranteed":None}
                        output.append(option)
            destination_group_keys={self.planner.stop_group_key(stop.id) for stop in destination_stops}
            route_reaches_destination=any(
                local_ids[index] in destination_ids or
                self.planner.stop_group_key(stops[index].id) in destination_group_keys
                for index in range(origin_index+1,len(stops)) if stops[index] is not None)
            if not route_reaches_destination:
                coordinate_targets=[stop for stop in destination_stops
                    if stop.lat is not None and stop.lon is not None]
                walk_candidates=[]
                for alight_index in range(origin_index+1,len(stops)):
                    if deadline_reached():
                        break
                    alight_stop=stops[alight_index]
                    if (alight_stop is None or alight_stop.lat is None or alight_stop.lon is None or
                            self.planner.stop_group_key(alight_stop.id) in destination_group_keys):
                        continue
                    target_distance=min(((self.planner._distance_m(float(alight_stop.lat),float(alight_stop.lon),
                        float(target.lat),float(target.lon)),target) for target in coordinate_targets),
                        key=lambda item:(item[0],item[1].name.casefold(),item[1].id)) if coordinate_targets else None
                    if target_distance is not None and target_distance[0]<=max_walk_m:
                        distance,target=target_distance
                        walk_candidates.append((distance,alight_index,target.name.casefold(),target.id,target,alight_stop))
                if walk_candidates and not deadline_reached():
                    distance,alight_index,_target_name,_target_id,target_stop,alight_stop=min(walk_candidates)
                    ride_minutes=self._scheduled_running_estimate(local_route_id,local_ids,next_index,alight_index,
                        start_index=origin_index if bus.get("route_eta_anchor") else None)
                    if ride_minutes is not None:
                        boarding_eta_seconds=(float(bus.get("boarding_eta_seconds") or 0)
                            if bus.get("route_eta_anchor") else 0.0)
                        boarding_at=now_ist+timedelta(seconds=boarding_eta_seconds)
                        estimated_alight_at=boarding_at+timedelta(minutes=ride_minutes)
                        walk_seconds=math.ceil(distance*1.3/1.2)
                        walk_minutes=math.ceil(walk_seconds/60)
                        estimated_destination_at=estimated_alight_at+timedelta(seconds=walk_seconds)
                        bus_leg=JourneyLeg(local_route_id,str(first_route_name),"",stops[origin_index],alight_stop,
                            departure_at=boarding_at.isoformat(),arrival_at=estimated_alight_at.isoformat(),
                            stop_sequence=tuple(stops[origin_index:alight_index+1]),
                            service_date=now_ist.date().isoformat())
                        journey=Journey(local_route_id,str(first_route_name),stops[origin_index],target_stop,0,
                            stop_sequence=bus_leg.stop_sequence,departure_at=boarding_at.isoformat(),
                            arrival_at=estimated_destination_at.isoformat(),service_date=now_ist.date().isoformat(),
                            legs=(bus_leg,))
                        option=self._journey_dict(journey,None)
                        vehicle={key:bus.get(key) for key in ("vehicle_id","registration","latitude","longitude",
                            "bearing","gps_timestamp","gps_age_seconds","distance_to_stop_m","next_stop_name",
                            "live_label","remaining_variant_count","variant_confidence","variant_match",
                            "next_stop_eta_value","next_stop_eta_unit","next_stop_eta_at","next_stop_eta_calibration")}
                        vehicle.update({"boarding_eta_seconds":boarding_eta_seconds if bus.get("route_eta_anchor") else None,
                            "boarding_eta_unit":bus.get("boarding_eta_unit") if bus.get("route_eta_anchor") else None,
                            "boarding_eta_source_unit":bus.get("boarding_eta_source_unit") if bus.get("route_eta_anchor") else None,
                            "verification_level":"route_level","trip_id_mapping":"UNMATCHED","route_id":local_route_id,
                            "route_mapping_confidence":"VERIFIED"})
                        first=option["legs"][0]
                        first.update({"trip_id":None,"classification":"route_level_live",
                            "route_identity_verified":True,"live_identity_verified":False})
                        first["scheduled"].update({"departure_at":None,"departure_time":None})
                        first["live"]={"status":"available","classification":"route_level_live",
                            "source":bus.get("source"),"vehicles":[vehicle],
                            "arrivals":[bus["arrival_record"]] if bus.get("route_eta_anchor") else [],
                            "route_mapping":{"confidence":"VERIFIED","local_route_id":local_route_id,
                                "live_route_id":bus.get("route_id")},
                            "estimated_alight_at":estimated_alight_at.isoformat(),
                            "estimate_minutes_from_next_stop":ride_minutes,
                            "estimate_basis":"GTFS scheduled running time; not a live ETA",
                            "trip_id_mapping":"UNMATCHED"}
                        option["classification"]="route_level_live"
                        option["data_type"]="live_route_level_bus_with_final_walk"
                        option["live_identity_verified"]=False
                        option["live"]={"status":"available","classification":"route_level_live",
                            "source":bus.get("source"),"vehicles":[vehicle],
                            "arrivals":[bus["arrival_record"]] if bus.get("route_eta_anchor") else [],
                            "route_mapping":{"confidence":"VERIFIED","local_route_id":local_route_id,
                                "live_route_id":bus.get("route_id")},"future_legs":"walking_estimate",
                            "connection_guaranteed":None}
                        option["scheduled"].update({"arrival_at":estimated_destination_at.isoformat(),
                            "arrival_time":estimated_destination_at.strftime("%H:%M:%S"),
                            "duration_seconds":max(0,int((estimated_destination_at-boarding_at).total_seconds()))})
                        option["live_first_leg"]={"route_id":local_route_id,"route_name":first_route_name,
                            "vehicle_id":bus.get("vehicle_id"),"registration":bus.get("registration"),
                            "gps_timestamp":bus.get("gps_timestamp"),
                            "distance_to_origin_m":bus.get("distance_to_stop_m"),
                            "boarding_eta_seconds":boarding_eta_seconds if bus.get("route_eta_anchor") else None,
                            "boarding_eta_unit":bus.get("boarding_eta_unit") if bus.get("route_eta_anchor") else None,
                            "boarding_eta_source_unit":bus.get("boarding_eta_source_unit") if bus.get("route_eta_anchor") else None,
                            "trip_identity":"not supplied by feed","direction_basis":direction_basis,
                            "direction_towards":((bus.get("arrival_record") or {}).get("towards") if bus.get("route_eta_anchor") else None),
                            "estimated_alight_at":estimated_alight_at.isoformat(),
                            "estimate_basis":"GTFS scheduled running time; not live"}
                        option["journey_estimate"]={"first_leg_boarding_at":boarding_at.isoformat(),
                            "first_leg_arrival_at":estimated_alight_at.isoformat(),
                            "first_leg_basis":"GTFS scheduled running time, not live ETA",
                            "destination_arrival_at":estimated_destination_at.isoformat(),
                            "destination_arrival_basis":"GTFS running-time estimate plus straight-line walking estimate",
                            "connection_guaranteed":None}
                        option["final_walk"]={"from_stop":_stop(alight_stop),"to_stop":_stop(target_stop),
                            "distance_m":round(distance),"walk_seconds":walk_seconds,"walk_minutes":walk_minutes,
                            "straight_line_estimate":True,"pedestrian_path_verified":False,
                            "label":f"Walk about {round(distance)} m straight-line (about {walk_minutes} min). Crossings and flyovers not verified."}
                        option["walking_distance_m"]=round(distance)
                        option["walking_minutes"]=walk_minutes
                        output.append(option)
            destination_coordinates=[stop for stop in destination_stops
                if stop.lat is not None and stop.lon is not None]
            distances_to_destination: list[float | None]=[]
            for pattern_stop in stops:
                if (pattern_stop is None or pattern_stop.lat is None or pattern_stop.lon is None or
                        not destination_coordinates):
                    distances_to_destination.append(None)
                    continue
                distances_to_destination.append(min(
                    self.planner._distance_m(float(pattern_stop.lat),float(pattern_stop.lon),
                        float(target.lat),float(target.lon))
                    for target in destination_coordinates))
            if route_gets_closer(distances_to_destination,origin_index) is False:
                identity=bus.get("vehicle_id") or bus.get("registration")
                if identity:
                    moving_away=matching_status.setdefault("moving_away",[])
                    identity=str(identity)
                    if identity not in moving_away:
                        moving_away.append(identity)
                continue
            if max_transfers < 1:
                continue

            source_points=[]
            sources_by_board=defaultdict(list)
            seen_source_points=set()
            source_point_priority={}
            origin_groups={self.planner.stop_group_key(item.id) for item in origins}
            seen_pattern_groups=set(origin_groups)
            for transfer_index in range(origin_index+1,len(stops)):
                if deadline_reached():
                    break
                transfer_stop=stops[transfer_index]
                if transfer_stop is None:
                    continue
                interchange_group=self.planner.stop_group_key(transfer_stop.id)
                if interchange_group in seen_pattern_groups:
                    continue
                previously_visited_groups={self.planner.stop_group_key(stop.id)
                    for stop in stops[origin_index:transfer_index] if stop is not None}
                ride_minutes=self._scheduled_running_estimate(local_route_id,local_ids,next_index,transfer_index,
                    start_index=origin_index if bus.get("route_eta_anchor") else None)
                if ride_minutes is None:
                    seen_pattern_groups.add(interchange_group)
                    continue
                estimated_transfer_at=boarding_at+timedelta(minutes=ride_minutes)
                destination_distance=min((self.planner._distance_m(
                    float(transfer_stop.lat),float(transfer_stop.lon),
                    float(target.lat),float(target.lon))
                    for target in destination_stops
                    if transfer_stop.lat is not None and transfer_stop.lon is not None
                    and target.lat is not None and target.lon is not None),default=None)
                if deadline_reached():
                    break
                onward_boardings=self.planner.walk_connections(transfer_stop.id,max_walk_m)
                if deadline_reached():
                    break
                for board_stop_id,distance_m,is_walk in onward_boardings:
                    board_group=self.planner.stop_group_key(board_stop_id)
                    # Never walk back to a group already traversed on the live
                    # leg or to the original boarding group.
                    if board_group in previously_visited_groups or board_group in origin_groups:
                        continue
                    board_stop=self.planner.stop_name(board_stop_id)
                    if not board_stop:
                        continue
                    walk_seconds=math.ceil(distance_m*1.3/1.2) if is_walk else 0
                    # The multi-source planner receives the actual earliest
                    # boarding time: scheduled arrival + walk + minimum
                    # change time. It must not add the minimum a second time.
                    source_ready_at=estimated_transfer_at+timedelta(seconds=walk_seconds+180)
                    source_key=(board_stop_id,source_ready_at.isoformat(),bool(is_walk),int(distance_m if is_walk else 0))
                    source={
                        "transfer_index":transfer_index,
                        "transfer_stop":transfer_stop,
                        "board_stop_id":board_stop_id,
                        "board_stop_name":board_stop,
                        "is_walk":bool(is_walk),
                        "distance_m":int(distance_m if is_walk else 0),
                        "walk_seconds":walk_seconds,
                        "estimated_transfer_at":estimated_transfer_at,
                        "source_ready_at":source_ready_at,
                        "ride_minutes":ride_minutes,
                        "interchange_distance_to_destination_m":destination_distance,
                    }
                    sources_by_board[board_stop_id].append(source)
                    if source_key not in seen_source_points:
                        seen_source_points.add(source_key)
                        source_points.append((board_stop_id,source_ready_at,bool(is_walk),
                            int(distance_m if is_walk else 0)))
                    # Prefer progress along the bus pattern. Straight-line
                    # distance to the destination can increase on a useful route.
                    priority=(-transfer_index,bool(is_walk),
                        int(distance_m if is_walk else 0),source_ready_at)
                    if source_key not in source_point_priority or priority<source_point_priority[source_key]:
                        source_point_priority[source_key]=priority
                seen_pattern_groups.add(interchange_group)

            if not source_points:
                continue
            source_points.sort(key=lambda point:source_point_priority.get((
                point[0],point[1].isoformat(),bool(point[2]),int(point[3])),
                (0,bool(point[2]),int(point[3]),point[1])))
            remaining_budget=deadline-time.monotonic()
            if remaining_budget<=MIN_LIVE_MULTILEG_BUDGET_SECONDS:
                mark_partial("live_matching_deadline")
                continue
            # Check all later stops for a scheduled onward ride in one indexed
            # scan before the more expensive multi-change search.
            onward_journeys,direct_partial=self._scheduled_onward_from_sources(
                sources_by_board,destination_stops,stops,origin_index,local_route_id,
                max_transfer_wait_seconds,deadline)
            continuation_stats={}
            if direct_partial:
                mark_partial("live_matching_deadline")
            if max_transfers>1:
                remaining_budget=deadline-time.monotonic()
                if remaining_budget>MIN_LIVE_MULTILEG_BUDGET_SECONDS:
                    multileg_budget=min(remaining_budget,0.35) if onward_journeys else remaining_budget
                    more,continuation_stats=self.multileg_planner.search(
                        stops[origin_index].name,destination,now=boarding_at,
                        max_transfers=max(0,min(2,max_transfers-1)),
                        max_transfer_wait_seconds=max_transfer_wait_seconds,max_walk_m=max_walk_m,
                        max_walks=1,start_points=source_points,time_budget_seconds=multileg_budget)
                    onward_journeys.extend(more)
                else:
                    mark_partial("live_matching_deadline")
            if continuation_stats.get("time_budget_exceeded"):
                mark_partial("live_matching_deadline")
            elif continuation_stats.get("candidate_truncated"):
                mark_partial("live_planner_candidate_cap")
            if time.monotonic()>=deadline:
                mark_partial("live_matching_deadline")

            for onward in onward_journeys:
                scheduled_legs=list(onward.legs)
                if not scheduled_legs or str(onward.route_id)==str(local_route_id):
                    continue
                try:
                    onward_departure=datetime.fromisoformat(scheduled_legs[0].departure_at)
                except (TypeError,ValueError):
                    continue
                possible_sources=[]
                for source in sources_by_board.get(scheduled_legs[0].origin.id,[]):
                    wait_seconds=int((onward_departure-source["estimated_transfer_at"]).total_seconds())-source["walk_seconds"]
                    if 180<=wait_seconds<=max_transfer_wait_seconds:
                        visited={self.planner.stop_group_key(stop.id)
                            for stop in stops[origin_index:source["transfer_index"]+1]}
                        groups=[self.planner.stop_group_key(stop.id) for stop in scheduled_legs[0].stop_sequence]
                        if groups and groups[0]==self.planner.stop_group_key(source["transfer_stop"].id):
                            groups=groups[1:]
                        if visited.intersection(groups):
                            continue
                        destination_distance=source.get("interchange_distance_to_destination_m")
                        possible_sources.append((-source["transfer_index"],wait_seconds,source["walk_seconds"],
                            destination_distance if destination_distance is not None else float("inf"),source))
                if not possible_sources:
                    continue
                _,wait_seconds,_,_,source=min(possible_sources,key=lambda item:item[:-1])
                walk_seconds=source["walk_seconds"]
                distance_m=source["distance_m"]
                transfer_stop=source["transfer_stop"]
                board_stop_id=source["board_stop_id"]
                walk_minutes=math.ceil(walk_seconds/60) if walk_seconds else 0
                detail={"type":"walk" if source["is_walk"] else "same_stop_group",
                    "from_stop_id":transfer_stop.id,"from_stop_name":transfer_stop.name,
                    "to_stop_id":board_stop_id,"to_stop_name":source["board_stop_name"],
                    "distance_m":distance_m,"walk_minutes":walk_minutes,
                    "walk_label":(f"Walk about {walk_minutes} min ({distance_m} m, straight-line estimate). Crossings and flyovers not verified." if source["is_walk" ] else None),
                    "wait_seconds":wait_seconds,"minimum_change_seconds":180+walk_seconds,
                    "hub_score":self.planner.stop_group_hub_score(board_stop_id),
                    "hub_score_basis":"distinct GTFS routes serving this stop group",
                    "first_leg_arrival_basis":"GTFS scheduled running-time estimate from the live vehicle's boarding stop; not a live ETA",
                    "connection_guaranteed":False}
                estimated_transfer_at=source["estimated_transfer_at"]
                ride_minutes=source["ride_minutes"]
                transfer_index=source["transfer_index"]
                first_leg=JourneyLeg(local_route_id,str(first_route_name),"",stops[origin_index],transfer_stop,
                    departure_at=boarding_at.isoformat(),arrival_at=estimated_transfer_at.isoformat(),
                    stop_sequence=tuple(stops[origin_index:transfer_index+1]),
                    service_date=now_ist.date().isoformat())
                journey_legs=(first_leg,*scheduled_legs)
                journey_stops=[]
                for journey_leg in journey_legs:
                    if journey_stops and journey_stops[-1].id==journey_leg.stop_sequence[0].id:
                        journey_stops.extend(journey_leg.stop_sequence[1:])
                    else:
                        journey_stops.extend(journey_leg.stop_sequence)
                if len({stop.id for stop in journey_stops})!=len(journey_stops):
                    continue
                journey=Journey("+".join(item.route_id for item in journey_legs),
                    " → ".join(item.route_name for item in journey_legs),
                    first_leg.origin,journey_legs[-1].destination,len(journey_legs)-1,
                    stop_sequence=tuple(journey_stops),departure_at=boarding_at.isoformat(),
                    arrival_at=journey_legs[-1].arrival_at,service_date=now_ist.date().isoformat(),
                    legs=journey_legs,transfer_details=(detail,)+tuple(onward.transfer_details))
                option=self._journey_dict(journey,None)
                if not self._journey_group_order_is_simple(option.get("legs",[])):
                    continue
                vehicle={key:bus.get(key) for key in (
                    "vehicle_id","registration","latitude","longitude","bearing","gps_timestamp",
                    "gps_age_seconds","distance_to_stop_m","next_stop_name","live_label",
                    "remaining_variant_count","variant_confidence","variant_match","downstream_guarantees",
                    "reclaim_trip_identity","next_stop_eta_value","next_stop_eta_unit","next_stop_eta_at",
                    "next_stop_eta_calibration")}
                vehicle.update({"boarding_eta_seconds":boarding_eta_seconds if bus.get("route_eta_anchor") else None,
                    "boarding_eta_unit":bus.get("boarding_eta_unit") if bus.get("route_eta_anchor") else None,
                    "boarding_eta_source_unit":bus.get("boarding_eta_source_unit") if bus.get("route_eta_anchor") else None,
                    "trip_id_mapping":"UNMATCHED","route_id":local_route_id,
                    "route_mapping_confidence":"VERIFIED","verification_level":"route_level"})
                first=option["legs"][0]
                first["trip_id"]=None
                first["classification"]="route_level_live"
                first["route_identity_verified"]=True
                first["live_identity_verified"]=False
                first["scheduled"]["departure_at"]=None
                first["scheduled"]["departure_time"]=None
                first["scheduled"]["arrival_at"]=None
                first["scheduled"]["arrival_time"]=None
                first["scheduled"]["duration_seconds"]=None
                first["live"]={"status":"available","classification":"route_level_live",
                    "source":bus.get("source"),"vehicles":[vehicle],
                    "arrivals":[bus["arrival_record"]] if bus.get("route_eta_anchor") else [],
                    "route_mapping":{"confidence":"VERIFIED","local_route_id":local_route_id,
                        "live_route_id":bus.get("route_id")},
                    "estimated_transfer_arrival_at":estimated_transfer_at.isoformat(),
                    "estimate_minutes_from_next_stop":ride_minutes,
                    "estimate_basis":"GTFS route running-time estimate, not a live ETA",
                    "trip_id_mapping":"UNMATCHED"}
                first["guidance"]={"last_bus_of_day":False,"last_bus_warning":None}
                option["classification"]="route_level_live"
                option["data_type"]="live_route_level_first_leg_with_scheduled_continuation"
                option["live_identity_verified"]=False
                option["live_first_leg"]={"route_id":local_route_id,"route_name":first_route_name,
                    "vehicle_id":bus.get("vehicle_id"),"registration":bus.get("registration"),
                    "gps_timestamp":bus.get("gps_timestamp"),
                    "distance_to_origin_m":bus.get("distance_to_stop_m"),
                    "boarding_eta_seconds":boarding_eta_seconds if bus.get("route_eta_anchor") else None,
                    "boarding_eta_unit":bus.get("boarding_eta_unit") if bus.get("route_eta_anchor") else None,
                    "boarding_eta_source_unit":bus.get("boarding_eta_source_unit") if bus.get("route_eta_anchor") else None,
                    "trip_identity":"not supplied by feed","direction_basis":direction_basis,
                    "direction_towards":((bus.get("arrival_record") or {}).get("towards") if bus.get("route_eta_anchor") else None),
                    "estimated_transfer_arrival_at":estimated_transfer_at.isoformat(),
                    "interchange_distance_to_destination_m":source.get("interchange_distance_to_destination_m"),
                    "interchange_pattern_index":transfer_index,
                    "estimate_basis":"GTFS scheduled running time; not live"}
                option["live"]={"status":"available","classification":"route_level_live",
                    "source":bus.get("source"),"vehicles":[vehicle],"arrivals":[],
                    "route_mapping":{"confidence":"VERIFIED","local_route_id":local_route_id,
                        "live_route_id":bus.get("route_id")},"future_legs":"scheduled",
                    "connection_guaranteed":False}
                option["scheduled"]["duration_seconds"]=None
                option["scheduled"]["departure_at"]=None
                option["scheduled"]["departure_time"]=None
                option["journey_estimate"]={"first_leg_boarding_at":boarding_at.isoformat(),
                    "boarding_eta_seconds":boarding_eta_seconds if bus.get("route_eta_anchor") else None,
                    "boarding_eta_unit":bus.get("boarding_eta_unit") if bus.get("route_eta_anchor") else None,
                    "boarding_eta_source_unit":bus.get("boarding_eta_source_unit") if bus.get("route_eta_anchor") else None,
                    "first_leg_arrival_at":estimated_transfer_at.isoformat(),
                    "first_leg_basis":"GTFS schedule running time, not live ETA",
                    "continuation_departure_at":scheduled_legs[0].departure_at,
                    "connection_guaranteed":False}
                output.append(option)
        # Merge repeated results for one vehicle, interchange and onward
        # departure. Keep the earliest arrival, then fewer changes and less wait.
        deduped={}
        for item in output:
            details=item.get("transfer_details") or []
            transfer=details[0] if details else {}
            legs=item.get("legs") or []
            onward_departure=legs[1].get("scheduled",{}).get("departure_at") if len(legs)>1 else None
            identity=(item.get("live_first_leg") or {}).get("vehicle_id") or (item.get("live_first_leg") or {}).get("registration")
            interchange_from=transfer.get("from_stop_id") or (legs[0].get("destination") or {}).get("id")
            interchange_to=transfer.get("to_stop_id") or interchange_from
            key=(identity or (item.get("route_id"),item.get("live_first_leg",{}).get("boarding_eta_seconds")),
                self.planner.stop_group_key(str(interchange_from)) if interchange_from else None,
                self.planner.stop_group_key(str(interchange_to)) if interchange_to else None,onward_departure)
            old=deduped.get(key)
            def result_rank(candidate):
                try: arrival=datetime.fromisoformat(candidate.get("scheduled",{}).get("arrival_at") or "")
                except (TypeError,ValueError): arrival=datetime.max.replace(tzinfo=now_ist.tzinfo)
                total_wait=sum(int(detail.get("wait_seconds") or 0) for detail in candidate.get("transfer_details",[]))
                live_first=candidate.get("live_first_leg") or {}
                distance=live_first.get("interchange_distance_to_destination_m")
                journey_type=option_journey_type(candidate)
                type_priority={"direct":0,"ride_walk":1,"transfer":2}.get(journey_type,3)
                return (arrival,type_priority,
                    float(distance) if distance is not None and journey_type=="transfer" else 0,
                    -int(live_first.get("interchange_pattern_index") or 0),
                    int(candidate.get("transfers") or 0),total_wait)
            if old is None or result_rank(item)<result_rank(old):
                deduped[key]=item
        return sorted(deduped.values(),key=lambda item:(
            item.get("scheduled",{}).get("arrival_at") or "\uffff",
            int(item.get("transfers") or 0),
            sum(int(detail.get("wait_seconds") or 0) for detail in item.get("transfer_details",[]))))


    def _discover_live_journeys(self, origins: list[Stop], destinations: list[Stop],
                                snapshot: dict[str, FeedResult], now_ist: datetime) -> list[Journey]:
        """Discover direct candidates from fresh vehicles and exact mapped GTFS trips."""
        feed = snapshot.get("vehicles")
        health = snapshot.get("status")
        now_utc = now_ist.astimezone(timezone.utc)
        if not feed or feed.status != "available" or not self._is_feed_timestamp_fresh(feed.feed_timestamp, now_utc):
            return []
        if health and (health.status != "available" or not self._is_feed_timestamp_fresh(health.generated_at, now_utc)):
            return []
        origin_ids, destination_ids = {s.id for s in origins}, {s.id for s in destinations}
        found: dict[tuple[str, str, str, str], Journey] = {}
        with connect_timetable(self.database) as db:
            db.row_factory = sqlite3.Row
            for vehicle in feed.records:
                if not isinstance(vehicle, LiveVehicle) or not self._is_vehicle_fresh(vehicle, now_utc):
                    continue
                trip_id = self.registry.local_trip_id(vehicle.trip_id) if vehicle.trip_id else None
                route_id = self.registry.local_route_id(vehicle.route_id) if vehicle.route_id else None
                current_stop_id = self.registry.local_stop_id(vehicle.current_stop_id) if vehicle.current_stop_id else None
                if not trip_id or not route_id or not current_stop_id or vehicle.current_stop_sequence is None:
                    continue
                trip = db.execute("""SELECT t.route_id,t.service_id,r.short_name,r.long_name,c.*
                    FROM trips t JOIN routes r ON r.route_id=t.route_id
                    JOIN service_calendar c ON c.service_id=t.service_id WHERE t.trip_id=?""", (trip_id,)).fetchone()
                if not trip or trip["route_id"] != route_id:
                    continue
                rows = db.execute("""SELECT st.stop_id,st.seq,st.arrival,st.departure,s.name,s.lat,s.lon
                    FROM stop_times st JOIN stops s ON s.stop_id=st.stop_id
                    WHERE st.trip_id=? ORDER BY st.seq""", (trip_id,)).fetchall()
                current_indices = [i for i,r in enumerate(rows)
                    if r["stop_id"] == current_stop_id and int(r["seq"]) == vehicle.current_stop_sequence]
                for current_index in current_indices:
                    for start_index, start in enumerate(rows):
                        if start["stop_id"] not in origin_ids or current_index > start_index:
                            continue
                        for end_index in range(start_index+1, len(rows)):
                            end=rows[end_index]
                            if end["stop_id"] not in destination_ids:
                                continue
                            service_date=now_ist.date()
                            if vehicle.start_date:
                                try: service_date=datetime.strptime(vehicle.start_date,"%Y%m%d").date()
                                except ValueError: continue
                            if not is_service_active_on(trip,service_date):
                                continue
                            stops=tuple(Stop(id=r["stop_id"],name=r["name"],lat=r["lat"],lon=r["lon"])
                                for r in rows[start_index:end_index+1])
                            if len({s.id for s in stops}) != len(stops):
                                continue
                            dep,arr=start["departure"] or start["arrival"],end["arrival"] or end["departure"]
                            dep_off,arr_off=parse_gtfs_time(dep),parse_gtfs_time(arr)
                            if dep_off is None or arr_off is None: continue
                            base=datetime.combine(service_date,dt_time.min,now_ist.tzinfo)
                            dep_at,arr_at=base+dep_off,base+arr_off
                            if arr_at<dep_at: arr_at+=timedelta(days=1)
                            journey=Journey(route_id,trip["short_name"] or trip["long_name"] or route_id,
                                stops[0],stops[-1],stop_sequence=stops,departure_time=dep,arrival_time=arr,
                                service_date=service_date.isoformat(),departure_at=dep_at.isoformat(),arrival_at=arr_at.isoformat())
                            found[(route_id,trip_id,stops[0].id,stops[-1].id)]=journey
        return list(found.values())
