"""Live-aware enrichment around the deterministic SQLite GTFS planner."""
from __future__ import annotations

from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from app.integrations.reclaim_city.client import ReclaimCityClient
from app.integrations.reclaim_city.departures import ReclaimCityDeparturesClient
from app.integrations.reclaim_city.schemas import FeedResult, FeedStatus, LiveArrival, LiveVehicle
from app.integrations.namma_bmtc import NammaBmtcLiveService, SOURCE as NAMMA_SOURCE
from app.integrations.live_sources import (DirectNammaSource, DisabledOfficialGtfsRt,
    LiveSourceSelector, ReclaimCitySource, RequestBudget)
from app.transit.models import Journey, JourneyLeg, Stop
from app.transit.planner import (
    IST,
    Planner,
    is_service_active_on,
    parse_gtfs_time,
    service_dates_for_window,
    to_ist,
)
from app.transit.multileg import RoundBasedPlanner
from app.transit.live_variant_matcher import EtaUnitCalibrator, GTFSVariantIndex, VehicleVariantMatcher

MAX_LIVE_FEED_AGE_SECONDS = 75
MAX_LIVE_RECORD_AGE_SECONDS = 120
MAX_PASSED_ARRIVAL_SECONDS = 60
MIN_LIVE_MULTILEG_BUDGET_SECONDS = 0.20
MOVING_AWAY_TOLERANCE_M = 150
LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS = 15 * 60
logger = logging.getLogger(__name__)


ARRIVING_NOW_SECONDS = 60
MAX_NEXT_BUSES_PER_CARD = 3


def option_journey_type(option: dict[str, Any]) -> str:
    """direct = destination stop group is on the pattern; ride_walk = alight, then walk; else transfer."""
    if int(option.get("transfers") or 0) > 0:
        return "transfer"
    return "ride_walk" if float(option.get("walking_distance_m") or 0) > 0 else "direct"


def _boarding_catchable(option: dict[str, Any]) -> bool:
    eta = (option.get("live_first_leg") or {}).get("boarding_eta_seconds")
    return eta is None or eta >= ARRIVING_NOW_SECONDS


def merge_live_options(options: list[dict[str, Any]], group_key) -> list[dict[str, Any]]:
    """One card per (first route, alight/interchange stop group, journey type, onward departure).

    ``options`` must already be ordered best-first. The representative is the first bus
    that can still be caught (falling back to the first bus); the other buses on the
    same plan are attached as ``live_first_leg["next_buses"]`` with their ETAs.
    """
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for option in options:
        legs = option.get("legs") or [{}]
        first = legs[0]
        onward = ((legs[1].get("scheduled") or {}).get("departure_at")) if len(legs) > 1 else None
        stop_id = str((first.get("destination") or {}).get("id") or "")
        key = (first.get("route_id") or option.get("route_id"),
               group_key(stop_id) if stop_id else None, option_journey_type(option), onward)
        groups.setdefault(key, []).append(option)
    merged = []
    for members in groups.values():
        representative = next((item for item in members if _boarding_catchable(item)), members[0])
        others = [item for item in members if item is not representative and item.get("live_first_leg")]
        if representative.get("live_first_leg") and others:
            others.sort(key=lambda item: (item["live_first_leg"].get("boarding_eta_seconds")
                                          if item["live_first_leg"].get("boarding_eta_seconds") is not None
                                          else float("inf")))
            representative["live_first_leg"] = {**representative["live_first_leg"], "next_buses": [
                {"vehicle_id": item["live_first_leg"].get("vehicle_id"),
                 "registration": item["live_first_leg"].get("registration"),
                 "boarding_eta_seconds": item["live_first_leg"].get("boarding_eta_seconds")}
                for item in others[:MAX_NEXT_BUSES_PER_CARD]]}
        merged.append(representative)
    return merged


def drop_pointless_transfers(options: list[dict[str, Any]], pool: list[dict[str, Any]], arrival_epoch) -> list[dict[str, Any]]:
    """Drop a transfer when a catchable option with fewer changes arrives no later."""
    kept = []
    for item in options:
        changes = int(item.get("transfers") or 0)
        if changes >= 1:
            arrival = arrival_epoch(item)
            if any(int(other.get("transfers") or 0) < changes and arrival_epoch(other) <= arrival
                   and _boarding_catchable(other) for other in pool if other is not item):
                continue
        kept.append(item)
    return kept


def pick_distinct_routes(options: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Best option per first route first; extra plans for a route only fill remaining slots."""
    chosen, seen = [], set()
    for item in options:
        route = ((item.get("legs") or [{}])[0].get("route_id")) or item.get("route_id")
        if route not in seen:
            seen.add(route)
            chosen.append(item)
        if len(chosen) >= limit:
            return chosen
    for item in options:
        if item not in chosen:
            chosen.append(item)
        if len(chosen) >= limit:
            break
    return chosen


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


class IdRegistry:
    """Explicit, evidence-backed source ID maps. No runtime fuzzy ID guesses."""
    def __init__(self, mapping_path: str | Path):
        data = json.loads(Path(mapping_path).read_text())
        self.sources = data["sources"]
        self.routes = data["routes"]
        self.stops = data["stops"]
        self.trips = data["trips"]

    def route_is_verified(self, local_id: str) -> bool:
        return self.routes.get(local_id, {}).get("local_id") == local_id and self.routes[local_id].get("confidence") == "VERIFIED"

    def live_route_id(self, local_id: str) -> str | None:
        return local_id if self.route_is_verified(local_id) else None

    def local_route_id(self, live_id: str) -> str | None:
        item = self.routes.get(live_id)
        return item.get("local_id") if item and item.get("confidence") == "VERIFIED" else None

    def local_stop_id(self, live_id: str) -> str | None:
        item = self.stops.get(live_id)
        return item.get("local_id") if item and item.get("confidence") == "VERIFIED" else None

    def local_trip_id(self, live_id: str) -> str | None:
        item = self.trips.get(live_id)
        return item.get("local_id") if item and item.get("confidence") == "VERIFIED" else None


class LiveSnapshotCache:
    """Cache even failures to prevent request storms during a feed outage."""
    def __init__(self, client: Any | None = None, ttl_seconds: float = 15):
        try:
            http_timeout=float(os.getenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS", "5"))
        except ValueError:
            http_timeout=5.0
        # The three published feed GETs are sequential. Bound their combined
        # worst case below the React journey request timeout.
        self.client = client or ReclaimCityClient(timeout_seconds=max(1.0,min(10.0,http_timeout)))
        # Reclaim City documents a 10-second cache age and advises against
        # polling faster than roughly 10–15 seconds; enforce a 15s floor.
        self.ttl_seconds = max(15.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._expires = 0.0
        self._snapshot: dict[str, FeedResult] | None = None

    def get(self) -> dict[str, FeedResult]:
        with self._lock:
            now = time.monotonic()
            if self._snapshot is not None and now < self._expires:
                return self._snapshot
            # One bounded request per published feed, then filter locally.
            try:
                status = self.client.get_status()
                vehicles = self.client.get_vehicle_positions()
                updates = self.client.get_trip_updates()
            except Exception as exc:
                retrieved = datetime.now(timezone.utc)
                status = FeedStatus(source="https://maps.reclaim.city/bengaluru/rt/status.json",
                    retrieved_at=retrieved,generated_at=None,input_age_seconds=None,newest_fix_age_seconds=None,
                    ok=False,error=f"{type(exc).__name__}: {exc}",status="unavailable")
                vehicles = FeedResult(source="https://maps.reclaim.city/bengaluru/rt/vehicle_positions.json",
                    retrieved_at=retrieved,feed_timestamp=None,feed_version=None,status="unavailable",
                    error=f"refresh_failed: {type(exc).__name__}: {exc}")
                updates = FeedResult(source="https://maps.reclaim.city/bengaluru/rt/trip_updates.json",
                    retrieved_at=retrieved,feed_timestamp=None,feed_version=None,status="unavailable",
                    error=f"refresh_failed: {type(exc).__name__}: {exc}")
            self._snapshot = {"status": status, "vehicles": vehicles, "trip_updates": updates}
            self._expires = time.monotonic() + self.ttl_seconds
            return self._snapshot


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


class JourneyService:
    def __init__(self, database: str, registry: IdRegistry, live_cache: LiveSnapshotCache | None = None,
                 *, live_enabled: bool = True, now_fn=None,
                 namma_live_service: NammaBmtcLiveService | None = None,
                 reclaim_city_cache: LiveSnapshotCache | None = None,
                 reclaim_departures_client: ReclaimCityDeparturesClient | None = None,
                 variant_matcher: VehicleVariantMatcher | None = None):
        self.database = database
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        self.planner = Planner(database, now_fn=self.now_fn)
        self.multileg_planner=RoundBasedPlanner(self.planner)
        self.registry = registry
        self.live_request_budget = RequestBudget()
        # Production uses Namma BMTC. The injectable legacy cache remains only
        # for existing isolated regression fixtures; make_default_service never
        # constructs it.
        self.live_cache = live_cache
        self.namma_live_service = None if live_cache is not None else (namma_live_service or
            NammaBmtcLiveService(database, now_fn=lambda:self.now_fn().astimezone(timezone.utc)))
        self.live_enabled = live_enabled
        if self.namma_live_service is not None:
            self.namma_live_service.request_budget=self.live_request_budget
        self.reclaim_departures_client = reclaim_departures_client
        if self.reclaim_departures_client is not None:
            self.reclaim_departures_client.request_budget = self.live_request_budget
        if reclaim_city_cache is not None and hasattr(reclaim_city_cache.client,"request_budget"):
            reclaim_city_cache.client.request_budget=self.live_request_budget
        self.live_sources = {}
        if self.namma_live_service is not None:
            self.live_sources["bmtc_direct"] = DirectNammaSource(self.namma_live_service)
        if reclaim_city_cache is not None:
            self.live_sources["reclaim_city"] = ReclaimCitySource(reclaim_city_cache, registry, database)
        self.live_sources["official_gtfs_rt"]=DisabledOfficialGtfsRt()
        self.live_source_selector = LiveSourceSelector(self.live_sources, self.live_request_budget)
        self._vehicle_progress_history = defaultdict(lambda: deque(maxlen=3))
        self._patterns: dict[str, list[list[tuple[int, str]]]] = {}
        self._trip_schedule_cache: dict[str, list[list[tuple[str, str | None, str | None]]]] = {}
        self._reclaim_direction_cache: dict[tuple[str, str, tuple[str, ...]], list[dict[str, str]] | None] = {}
        self._reclaim_direction_reject_cache: dict[tuple[str, str, tuple[str, ...]], str] = {}
        self._route_short_names_cache: list[tuple[str, str]] | None = None
        self.variant_matcher=variant_matcher
        self.eta_calibrator=EtaUnitCalibrator()
        self._stop_arrivals_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
        self._stop_arrivals_lock = threading.RLock()
        self._stop_arrivals_inflight: dict[tuple[str, ...], threading.Lock] = {}

    def _get_variant_matcher(self) -> VehicleVariantMatcher:
        if self.variant_matcher is None:
            self.variant_matcher=VehicleVariantMatcher(GTFSVariantIndex(self.database))
        return self.variant_matcher

    def _journey_group_order_is_simple(self, legs) -> bool:
        """Reject loops by audited stop group while allowing a shared interchange."""
        visited=set()
        previous_end=None
        for leg in legs:
            sequence=(leg.get("stop_sequence",[]) if isinstance(leg,dict)
                else getattr(leg,"stop_sequence",()))
            groups=[]
            for stop in sequence or ():
                stop_id=(stop.get("id") if isinstance(stop,dict) else getattr(stop,"id",None))
                if not stop_id:
                    continue
                groups.append(self.planner.stop_group_key(str(stop_id)))
            for index,group in enumerate(groups):
                if index==0 and previous_end==group:
                    continue  # same stop or validated stop group at the transfer
                if group in visited:
                    return False
                visited.add(group)
            if groups:
                previous_end=groups[-1]
        return True

    def _route_patterns(self, route_id: str) -> list[list[tuple[int, str]]]:
        if route_id not in self._patterns:
            with sqlite3.connect(self.database) as db:
                rows = db.execute("""select st.trip_id,st.seq,st.stop_id from stop_times st
                    join trips t on t.trip_id=st.trip_id where t.route_id=? order by st.trip_id,st.seq""",
                    (route_id,)).fetchall()
            grouped: dict[str, list[tuple[int, str]]] = {}
            for trip_id, seq, stop_id in rows:
                grouped.setdefault(trip_id, []).append((int(seq), stop_id))
            unique = {tuple(pairs) for pairs in grouped.values() if pairs}
            patterns = [list(pairs) for pairs in unique]
            self._patterns[route_id] = patterns
        return self._patterns[route_id]

    def _scheduled_running_estimate(self, route_id: str, stop_ids: list[str],
                                    next_index: int, target_index: int,
                                    *, start_index: int | None = None) -> int | None:
        """A clearly-labelled timetable estimate; never presented as live ETA."""
        if target_index < next_index or not stop_ids:
            return None
        samples=[]
        if route_id not in self._trip_schedule_cache:
            with sqlite3.connect(self.database) as db:
                raw_rows=db.execute("""SELECT t.trip_id,st.stop_id,st.arrival,st.departure
                    FROM trips t JOIN stop_times st ON st.trip_id=t.trip_id
                    WHERE t.route_id=? ORDER BY t.trip_id,st.seq""", (route_id,)).fetchall()
            grouped: dict[str, list[tuple[str, str | None, str | None]]] = {}
            for trip_id, stop_id, arrival, departure in raw_rows:
                grouped.setdefault(str(trip_id), []).append((str(stop_id), arrival, departure))
            self._trip_schedule_cache[route_id]=list(grouped.values())
        for rows in self._trip_schedule_cache[route_id]:
            if [row[0] for row in rows] != stop_ids:
                continue
            scheduled_start_index=max(0,next_index-1) if start_index is None else start_index
            start=parse_gtfs_time(rows[scheduled_start_index][2] or rows[scheduled_start_index][1])
            end=parse_gtfs_time(rows[target_index][1] or rows[target_index][2])
            if start is None or end is None:
                continue
            seconds=(end-start).total_seconds()
            if seconds<0:
                seconds+=24*60*60
            if 0<=seconds<=6*60*60:
                samples.append(seconds)
        if not samples:
            return None
        samples.sort()
        middle=len(samples)//2
        seconds=samples[middle] if len(samples)%2 else (samples[middle-1]+samples[middle])/2
        return max(0,round(seconds/60))

    def _scheduled_direct_connections(self, board_stop_id: str, destination_stops: list[Stop],
                                      earliest: datetime, latest: datetime) -> list[Journey]:
        """Find scheduled onward legs with stop-indexed SQL for a live interchange."""
        if not destination_stops or latest < earliest:
            return []
        destination_ids = tuple(dict.fromkeys(stop.id for stop in destination_stops))
        marks = ",".join("?" for _ in destination_ids)
        dates=[]
        day=earliest.date()-timedelta(days=1)
        while day<=latest.date():
            dates.append(day); day+=timedelta(days=1)
        best: dict[str, tuple[tuple, sqlite3.Row, date, datetime, datetime]] = {}
        with sqlite3.connect(self.database) as db:
            db.row_factory=sqlite3.Row
            for service_date in dates:
                midnight=datetime.combine(service_date,dt_time.min,tzinfo=earliest.tzinfo)
                lower=max(0,int((earliest-midnight).total_seconds()))
                upper=int((latest-midnight).total_seconds())
                if upper<0:
                    continue
                def clock(seconds: int) -> str:
                    return f"{seconds//3600:02d}:{(seconds%3600)//60:02d}:{seconds%60:02d}"
                calendar_sql,calendar_params=self.planner._calendar_window_sql("c",[service_date])
                rows=db.execute(f"""
                    SELECT r.route_id,r.short_name,r.long_name,t.trip_id,
                           a.stop_id from_id,a.seq from_seq,COALESCE(NULLIF(a.departure,''),a.arrival) from_time,
                           b.stop_id to_id,b.seq to_seq,COALESCE(NULLIF(b.arrival,''),b.departure) to_time,
                           sf.name from_name,sf.lat from_lat,sf.lon from_lon,
                           st.name to_name,st.lat to_lat,st.lon to_lon,
                           c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                           c.start_date,c.end_date
                    FROM stop_times a INDEXED BY ix_stop_times_stop_departure
                    JOIN stop_times b ON a.trip_id=b.trip_id AND a.seq<b.seq
                    JOIN trips t ON t.trip_id=a.trip_id JOIN routes r ON r.route_id=t.route_id
                    JOIN service_calendar c ON c.service_id=t.service_id
                    JOIN stops sf ON sf.stop_id=a.stop_id JOIN stops st ON st.stop_id=b.stop_id
                    WHERE a.stop_id=? AND b.stop_id IN ({marks}) AND ({calendar_sql})
                      AND COALESCE(NULLIF(a.departure,''),a.arrival)>=?
                      AND COALESCE(NULLIF(a.departure,''),a.arrival)<=?
                """,(board_stop_id,*destination_ids,*calendar_params,clock(lower),clock(upper))).fetchall()
                for row in rows:
                    if not is_service_active_on(row,service_date):
                        continue
                    departure_offset=parse_gtfs_time(row["from_time"])
                    arrival_offset=parse_gtfs_time(row["to_time"])
                    if departure_offset is None or arrival_offset is None:
                        continue
                    if arrival_offset<departure_offset:
                        arrival_offset+=timedelta(days=1)
                    departure=midnight+departure_offset
                    arrival=midnight+arrival_offset
                    if departure<earliest or departure>latest:
                        continue
                    key=(departure,arrival,row["short_name"] or row["long_name"] or "",
                         row["route_id"],row["trip_id"],row["from_seq"],row["to_seq"])
                    existing=best.get(str(row["route_id"]))
                    if existing is None or key<existing[0]:
                        best[str(row["route_id"])]=(key,row,service_date,departure,arrival)
            output=[]
            for _key,row,service_date,departure,arrival in sorted(
                    best.values(),key=lambda item:(item[4],item[3],item[1]["short_name"] or ""))[:1]:
                sequence=self.planner._trip_sequence(db,str(row["trip_id"]),int(row["from_seq"]),int(row["to_seq"]))
                output.append(Journey(str(row["route_id"]),row["short_name"] or row["long_name"],
                    Stop(str(row["from_id"]),str(row["from_name"]),row["from_lat"],row["from_lon"]),
                    Stop(str(row["to_id"]),str(row["to_name"]),row["to_lat"],row["to_lon"]),
                    stop_sequence=sequence,departure_time=row["from_time"],arrival_time=row["to_time"],
                    service_date=service_date.isoformat(),departure_at=departure.isoformat(),
                    arrival_at=arrival.isoformat()))
        return output

    def _scheduled_onward_from_sources(self, sources_by_board: dict, destination_stops: list[Stop],
            live_stops: list[Stop], origin_index: int, live_route_id: str,
            max_wait_seconds: int, deadline: float) -> tuple[list[Journey], bool]:
        """Find one-change connections in one indexed timetable scan.

        Source times include walking and the minimum change time. Each result
        must be catchable from an actual later stop on the live pattern.
        """
        if not sources_by_board or not destination_stops or max_wait_seconds<180:
            return [],False
        board_ids=list(sources_by_board)
        destination_ids=list(dict.fromkeys(stop.id for stop in destination_stops))
        sources=[source for items in sources_by_board.values() for source in items]
        earliest=min(source["source_ready_at"] for source in sources)
        latest=max(source["source_ready_at"] for source in sources)+timedelta(seconds=max_wait_seconds-180)
        best={}
        partial=False
        with sqlite3.connect(self.database) as db:
            db.row_factory=sqlite3.Row
            if math.isfinite(deadline):
                db.set_progress_handler(lambda: int(time.monotonic()>=deadline),10000)
            sequence_cache={}
            day=earliest.date()-timedelta(days=1)
            while day<=latest.date():
                if time.monotonic()>=deadline:
                    partial=True
                    break
                midnight=datetime.combine(day,dt_time.min,tzinfo=earliest.tzinfo)
                low=max(0,int((earliest-midnight).total_seconds()))
                high=int((latest-midnight).total_seconds())
                def clock(seconds):
                    return f"{seconds//3600:02d}:{(seconds%3600)//60:02d}:{seconds%60:02d}"
                calendar_sql,calendar_params=self.planner._calendar_window_sql("c",[day])
                if high>=0:
                    for offset in range(0,len(board_ids),400):
                        batch=board_ids[offset:offset+400]
                        marks=",".join("?" for _ in batch)
                        dest_marks=",".join("?" for _ in destination_ids)
                        try:
                            rows=db.execute(f"""SELECT a.stop_id from_id,a.seq from_seq,a.trip_id,
                                COALESCE(NULLIF(a.departure,''),a.arrival) from_time,
                                b.stop_id to_id,b.seq to_seq,COALESCE(NULLIF(b.arrival,''),b.departure) to_time,
                                t.route_id,COALESCE(NULLIF(r.short_name,''),r.long_name) route_name,
                                c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                                c.start_date,c.end_date
                                FROM stop_times a INDEXED BY ix_stop_times_stop_departure
                                JOIN stop_times b ON b.trip_id=a.trip_id AND b.seq>a.seq
                                JOIN trips t ON t.trip_id=a.trip_id JOIN routes r ON r.route_id=t.route_id
                                JOIN service_calendar c ON c.service_id=t.service_id
                                WHERE a.stop_id IN ({marks}) AND b.stop_id IN ({dest_marks}) AND ({calendar_sql})
                                AND COALESCE(NULLIF(a.departure,''),a.arrival)>=?
                                AND COALESCE(NULLIF(a.departure,''),a.arrival)<=?""",
                                (*batch,*destination_ids,*calendar_params,clock(low),clock(high))).fetchall()
                        except sqlite3.OperationalError as exc:
                            if "interrupted" not in str(exc).lower():
                                raise
                            partial=True
                            break
                        for row in rows:
                            if time.monotonic()>=deadline:
                                partial=True
                                break
                            if str(row["route_id"])==str(live_route_id) or not is_service_active_on(row,day):
                                continue
                            dep=parse_gtfs_time(row["from_time"]); arr=parse_gtfs_time(row["to_time"])
                            if dep is None or arr is None:
                                continue
                            if arr<dep:
                                arr+=timedelta(days=1)
                            departure=midnight+dep; arrival=midnight+arr
                            eligible=[source for source in sources_by_board[row["from_id"]]
                                if source["source_ready_at"]<=departure<=source["source_ready_at"]+
                                timedelta(seconds=max_wait_seconds-180)]
                            if not eligible:
                                continue
                            for source in sorted(eligible,key=lambda item:-item["transfer_index"]):
                                # The same scheduled trip can be boarded at several
                                # later stops. Keep the furthest feasible point on
                                # the live bus for that onward trip.
                                key=(row["trip_id"],day)
                                rank=(-source["transfer_index"],source["walk_seconds"],departure,arrival)
                                if key in best and best[key][0]<=rank:
                                    continue
                                seq_key=(row["trip_id"],row["from_seq"],row["to_seq"])
                                if seq_key not in sequence_cache:
                                    sequence_cache[seq_key]=self.planner._trip_sequence(db,*seq_key)
                                sequence=sequence_cache[seq_key]
                                if not sequence:
                                    continue
                                visited={self.planner.stop_group_key(stop.id)
                                    for stop in live_stops[origin_index:source["transfer_index"]+1]}
                                groups=[self.planner.stop_group_key(stop.id) for stop in sequence]
                                if groups and groups[0]==self.planner.stop_group_key(source["transfer_stop"].id):
                                    groups=groups[1:]
                                if len(groups)!=len(set(groups)) or visited.intersection(groups):
                                    continue
                                leg=JourneyLeg(str(row["route_id"]),str(row["route_name"] or row["route_id"]),
                                    str(row["trip_id"]),sequence[0],sequence[-1],row["from_time"],row["to_time"],
                                    departure.isoformat(),arrival.isoformat(),sequence,day.isoformat())
                                best[key]=(rank,Journey(leg.route_id,leg.route_name,leg.origin,leg.destination,
                                    stop_sequence=sequence,departure_time=leg.departure_time,arrival_time=leg.arrival_time,
                                    service_date=day.isoformat(),departure_at=leg.departure_at,arrival_at=leg.arrival_at,
                                    legs=(leg,)))
                                break
                        if partial:
                            break
                if partial:
                    break
                day+=timedelta(days=1)
        if not best:
            return [],partial
        # Keep useful onward routes, favouring the furthest feasible stop when
        # destination arrivals are within the same progress ranking window.
        fastest=min(datetime.fromisoformat(item[1].arrival_at) for item in best.values())
        by_route={}
        for rank,journey in best.values():
            if datetime.fromisoformat(journey.arrival_at)>fastest+timedelta(seconds=LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS):
                continue
            previous=by_route.get(journey.route_id)
            if previous is None or rank<previous[0]:
                by_route[journey.route_id]=(rank,journey)
        return [item[1] for item in by_route.values()],partial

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
        with sqlite3.connect(self.database) as db:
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
            with sqlite3.connect(self.database) as db:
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
            with sqlite3.connect(self.database) as db:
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
        with sqlite3.connect(self.database) as db:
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
        with sqlite3.connect(self.database) as db:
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

    def _journey_dict(self, journey: Journey, live: dict[str, Any] | None,
                      snapshot: dict[str, FeedResult] | None = None) -> dict[str, Any]:
        live_status = live.get("status") if live else "not_requested"
        verified_live = bool(live and (any(a.get("trip_id_mapping")=="VERIFIED" for a in live.get("arrivals",[])) or
                                       any(v.get("trip_id_mapping")=="VERIFIED" for v in live.get("vehicles",[]))))
        classification = ("live" if verified_live else
                         "unavailable" if live_status in {"unavailable", "stale"} else "scheduled")
        scheduled: dict[str, Any] = {
            "departure_time": journey.departure_time,
            "arrival_time": journey.arrival_time,
            "duration_seconds": _duration_seconds(journey),
        }
        if journey.service_date:
            scheduled["service_date"] = journey.service_date
        if journey.departure_at:
            scheduled["departure_at"] = journey.departure_at
        if journey.arrival_at:
            scheduled["arrival_at"] = journey.arrival_at
        arrives_tomorrow=False
        try:
            arrives_tomorrow=bool(journey.departure_at and journey.arrival_at and
                datetime.fromisoformat(journey.arrival_at).date()>datetime.fromisoformat(journey.departure_at).date())
        except ValueError:
            pass
        scheduled["arrives_tomorrow"]=arrives_tomorrow
        leg_refs=list(journey.legs)
        enriched_transfers=[]
        for transfer_index, raw_detail in enumerate(journey.transfer_details):
            detail=dict(raw_detail)
            following=leg_refs[transfer_index+1] if transfer_index+1<len(leg_refs) else None
            if following and following.departure_at:
                next_departure=self.planner.next_route_departure(following.origin.id,following.route_id,
                    following.departure_at)
                if next_departure:
                    minutes=max(1,math.ceil((next_departure-datetime.fromisoformat(following.departure_at)).total_seconds()/60))
                    detail.update({"next_bus_if_missed_minutes":minutes,
                        "next_bus_if_missed_route_id":following.route_id,
                        "next_bus_if_missed_route_name":following.route_name,
                        "next_bus_if_missed_stop_id":following.origin.id,
                        "next_bus_if_missed_stop_name":following.origin.name,
                        "next_bus_if_missed_status":"scheduled"})
                else:
                    detail.update({"next_bus_if_missed_minutes":None,
                        "next_bus_if_missed_route_id":following.route_id,
                        "next_bus_if_missed_route_name":following.route_name,
                        "next_bus_if_missed_stop_id":following.origin.id,
                        "next_bus_if_missed_stop_name":following.origin.name,
                        "next_bus_if_missed_status":"not_found_in_calendar"})
            enriched_transfers.append(detail)
        legs = []
        for leg_index,leg in enumerate(leg_refs):
            leg_journey = Journey(leg.route_id, leg.route_name, leg.origin, leg.destination,
                stop_sequence=leg.stop_sequence, departure_time=leg.departure_time,
                arrival_time=leg.arrival_time, departure_at=leg.departure_at,
                arrival_at=leg.arrival_at)
            leg_live = self._candidate_live(leg_journey, snapshot) if snapshot else {"status":"not_requested","vehicles":[],"arrivals":[]}
            leg_verified = bool(any(a.get("trip_id_mapping")=="VERIFIED" for a in leg_live.get("arrivals",[])) or
                                any(v.get("trip_id_mapping")=="VERIFIED" for v in leg_live.get("vehicles",[])))
            leg_duration = _duration_seconds(leg_journey)
            service_date=None
            if leg.service_date:
                try: service_date=datetime.strptime(leg.service_date,"%Y-%m-%d").date()
                except ValueError: service_date=None
            if service_date is None and leg_index==0 and journey.service_date:
                try: service_date=datetime.strptime(journey.service_date,"%Y-%m-%d").date()
                except ValueError: service_date=None
            if service_date is None and leg.departure_at:
                try:
                    actual_departure=datetime.fromisoformat(leg.departure_at)
                    offset=parse_gtfs_time(leg.departure_time)
                    service_date=actual_departure.date()-timedelta(days=offset.days if offset else 0)
                except ValueError:
                    service_date=None
            same_day_next=self.planner.next_route_departure(leg.origin.id,leg.route_id,leg.departure_at,
                service_date=service_date) if leg.departure_at and service_date else None
            last_bus=bool(leg.departure_at and service_date and same_day_next is None)
            arrives_next_day=False
            try:
                arrives_next_day=bool(leg.departure_at and leg.arrival_at and
                    datetime.fromisoformat(leg.arrival_at).date()>datetime.fromisoformat(leg.departure_at).date())
            except ValueError:
                pass
            legs.append({"route_id":leg.route_id,"route_name":leg.route_name,"trip_id":leg.trip_id,
                "origin":_stop(leg.origin),"destination":_stop(leg.destination),
                "scheduled":{"departure_time":leg.departure_time,"arrival_time":leg.arrival_time,
                    "departure_at":leg.departure_at,"arrival_at":leg.arrival_at,"duration_seconds":leg_duration,
                    "service_date":service_date.isoformat() if service_date else None,
                    "arrives_tomorrow":arrives_next_day},
                "guidance":{"last_bus_of_day":last_bus,
                    "last_bus_warning":f"Last scheduled {leg.route_name} departure from this stop on this service day." if last_bus else None},
                "stop_sequence":[_stop(stop) for stop in leg.stop_sequence],
                "classification":"live" if leg_verified else "scheduled",
                "live_identity_verified":leg_verified,
                "transfer_after":enriched_transfers[leg_index] if leg_index<len(enriched_transfers) else None,
                "live":leg_live})
        journey_service_date=None
        if journey.service_date:
            try: journey_service_date=datetime.strptime(journey.service_date,"%Y-%m-%d").date()
            except ValueError: journey_service_date=None
        first_next=self.planner.next_route_departure(journey.origin.id,journey.route_id,journey.departure_at,
            service_date=journey_service_date) if not journey.legs and journey.departure_at and journey_service_date else None
        first_is_last=bool(not journey.legs and journey.departure_at and journey_service_date and first_next is None)
        first_last_warning=(f"Last scheduled {journey.route_name} departure from this stop on this service day."
            if first_is_last else None)
        return {"route_id": journey.route_id, "route_name": journey.route_name,
                "origin": _stop(journey.origin), "destination": _stop(journey.destination),
                "transfers": journey.transfers,
                "stop_sequence": [_stop(stop) for stop in journey.stop_sequence],
                "legs": legs,
                "transfer_details":enriched_transfers,
                "guidance":{"arrives_tomorrow":arrives_tomorrow,
                    "last_bus_of_day":bool(legs[0]["guidance"]["last_bus_of_day"] if legs else first_is_last),
                    "last_bus_warning":(legs[0]["guidance"]["last_bus_warning"] if legs else first_last_warning)},
                "walking_distance_m":sum(int(item.get("distance_m",0)) for item in enriched_transfers),
                "walking_minutes":sum(int(item.get("walk_minutes",0)) for item in enriched_transfers),
                "scheduled": scheduled,
                "classification": classification,
                "data_type": "scheduled_gtfs_with_live_enrichment" if verified_live else "scheduled_gtfs",
                "live_identity_verified": verified_live,
                "live": live or {"status": "not_requested", "vehicles": [], "arrivals": []}}

    def _enrich_namma_options(self, options: list[dict[str, Any]], nearby_live: dict[str, Any] | None = None) -> None:
        if not self.namma_live_service or not self.live_enabled or not options:
            return
        refs=[]
        for option in options:
            legs=option.get("legs") or []
            if not legs and "+" not in str(option.get("route_id", "")):
                direct=self._direct_live_leg(option)
                if direct:
                    option["legs"]=[direct]
                    legs=option["legs"]
            for leg in legs[:1]:
                refs.append({"route_id":leg["route_id"],"route_name":leg["route_name"],
                    "trip_id":leg["trip_id"],"origin":leg["origin"],"destination":leg["destination"]})
        live_results=self.namma_live_service.enrich_legs(refs) if refs else []
        index=0
        board_buses=(nearby_live or {}).get("buses",[])
        for option in options:
            legs=option.get("legs") or []
            if not legs:
                continue
            first=legs[0]
            live=live_results[index] if index<len(live_results) else {
                "status":"unmatched_route","classification":"scheduled","vehicles":[],"arrivals":[],
                "route_mapping":{"confidence":"UNMATCHED","reason":"no_exact_live_route_match"}}
            index+=1
            mapping=live.get("route_mapping",{})
            live_route_id=mapping.get("live_route_id")
            approaching=[bus for bus in board_buses if bus.get("route_id")==live_route_id
                and bus.get("direction_status")=="approaching"
                and bus.get("gps_age_seconds",10**9)<=120]
            matching_vehicle_ids={str(bus.get("vehicle_id")) for bus in approaching if bus.get("vehicle_id")}
            live["vehicles"]=[vehicle for vehicle in live.get("vehicles",[])
                if str(vehicle.get("vehicle_id")) in matching_vehicle_ids
                and vehicle.get("gps_age_seconds",10**9)<=120]
            live["arrivals"]=[arrival for arrival in live.get("arrivals",[])
                if arrival.get("stop_id")==first.get("origin",{}).get("id")
                and arrival.get("age_seconds",10**9)<=120]
            eligible=(mapping.get("confidence")=="VERIFIED" and
                live.get("status")=="available" and (live.get("vehicles") or live.get("arrivals")))
            live["status"]="available" if eligible else (live.get("status") if live.get("status") in {"stale","unavailable"} else "direction_unverified")
            live["classification"]="route_level_live" if eligible else "scheduled"
            live["caveats"]=["No GTFS trip ID is supplied by this live source.",
                "Only a fresh vehicle whose route sequence shows it approaching the boarding stop, or a fresh ETA for the exact route and stop, qualifies as route-level live."]
            first["live"]=live
            first["route_identity_verified"]=mapping.get("confidence")=="VERIFIED"
            first["live_identity_verified"]=False
            first["classification"]="route_level_live" if eligible else "scheduled"
            # Current positions on later legs cannot predict where a bus will be
            # when the passenger reaches an interchange. Keep those legs on the
            # timetable and never imply a live connection guarantee.
            for later in legs[1:]:
                later["live"]={"status":"not_requested_for_future_leg","vehicles":[],"arrivals":[],
                    "classification":"scheduled"}
                later["classification"]="scheduled"
                later["live_identity_verified"]=False
            option["classification"]="route_level_live" if eligible else "scheduled"
            option["data_type"]="scheduled_gtfs_with_live_first_leg" if eligible else "scheduled_gtfs"
            option["live_identity_verified"]=False
            option["live"]={"status":"available" if eligible else live["status"],
                "classification":option["classification"],"source":live.get("source"),
                "vehicles":live.get("vehicles",[]),"arrivals":live.get("arrivals",[]),
                "route_mapping":mapping,"retrieved_at":live.get("retrieved_at"),
                "future_legs":"scheduled" if len(legs)>1 else None}
            if eligible:
                continue
            # If the route directory cannot map Namma's opaque route ID, a
            # fresh, unique label+GPS+direction match can still verify this
            # complete GTFS pattern for a direct option. Never promote by the
            # route label alone, and never attach a live vehicle to a different
            # scheduled stop pattern.
            direct_sequence=[str(stop.get("id")) for stop in first.get("stop_sequence",[])]
            matched=[]
            for bus in board_buses:
                match=bus.get("variant_match") or {}
                candidates=match.get("remaining_candidates") or []
                if (not match.get("gps_fresh") or not match.get("direction_verified") or
                        match.get("confidence")!="verified_direction" or len(candidates)!=1 or
                        bus.get("gps_age_seconds",10**9)>120 or bus.get("distance_to_stop_m",10**9)>600):
                    continue
                candidate=candidates[0]
                if str(candidate.get("route_id"))!=str(first.get("route_id")):
                    continue
                pattern_ids=[str(stop_id) for stop_id in candidate.get("ordered_stop_ids",[])]
                trip_ids={str(value) for value in candidate.get("trip_ids",[])}
                if not (direct_sequence==pattern_ids or
                        (first.get("trip_id") and str(first["trip_id"]) in trip_ids)):
                    continue
                origin_id=str(first.get("origin",{}).get("id") or "")
                destination_id=str(first.get("destination",{}).get("id") or "")
                offsets={int(key):float(value) for key,value in candidate.get("stop_offsets_m",{}).items()}
                origin_indexes=[i for i,stop_id in enumerate(pattern_ids) if stop_id==origin_id]
                destination_indexes=[i for i,stop_id in enumerate(pattern_ids) if stop_id==destination_id]
                position=float(candidate.get("position_along_pattern_m",float("inf")))
                if (len(origin_indexes)!=1 or not any(index>origin_indexes[0] for index in destination_indexes) or
                        origin_indexes[0] not in offsets or position>offsets[origin_indexes[0]]+60):
                    continue
                matched.append((float(bus.get("distance_to_stop_m",10**9)),
                    float(bus.get("gps_age_seconds",10**9)),bus,candidate))
            if matched:
                _,_,bus,candidate=min(matched,key=lambda item:(item[0],item[1]))
                vehicle={key:bus.get(key) for key in (
                    "vehicle_id","registration","latitude","longitude","bearing","gps_timestamp",
                    "gps_age_seconds","distance_to_stop_m","live_label","remaining_variant_count",
                    "variant_confidence","variant_match","downstream_guarantees","next_stop_name")}
                vehicle.update({"trip_id_mapping":"UNMATCHED","route_id":first["route_id"],
                    "route_mapping_confidence":"VERIFIED","verification_level":"route_level"})
                route_mapping={"confidence":"VERIFIED","local_route_id":first["route_id"],
                    "live_route_id":bus.get("route_id"),
                    "reason":"unique_fresh_gtfs_pattern_with_direction_evidence",
                    "mapping_method":"normalized_route_label_gps_and_direction",
                    "variant_id":candidate.get("variant_id")}
                live_value={"status":"available","classification":"route_level_live",
                    "source":bus.get("source"),"vehicles":[vehicle],"arrivals":[],
                    "route_mapping":route_mapping,"trip_id_mapping":"UNMATCHED",
                    "caveats":["The feed does not supply a GTFS trip ID.",
                        "Scheduled departure and arrival remain timetable values, not live predictions."]}
                first["live"]=live_value
                first["route_identity_verified"]=True
                first["live_identity_verified"]=False
                first["classification"]="route_level_live"
                option["classification"]="route_level_live"
                option["data_type"]="scheduled_gtfs_with_live_route_level_vehicle"
                option["live_identity_verified"]=False
                option["live"]=live_value

    def _live_first_bus_continuations(self, origins: list[Stop], destination: str,
            nearby_live: dict[str, Any], now_ist: datetime, *, max_transfers: int,
            route_eta_arrivals: list[dict[str, Any]] | None = None,
            max_transfer_wait_seconds: int, max_walk_m: int,
            deadline: float | None = None,
            live_matching_status: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Build live-first, scheduled-next options only from exact route sequences.

        Namma's nearby feed has no trip ID. The live leg is therefore route-level
        only. Its interchange time is a GTFS running-time estimate, never a live
        ETA; downstream buses are real scheduled GTFS departures.
        """
        if not self.namma_live_service and not route_eta_arrivals:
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
                "source":arrival.get("source",NAMMA_SOURCE),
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
            route_key=(str(route_id),str(live_id),str(bus.get("vehicle_id") or bus.get("registration") or ""))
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
            elif self.namma_live_service:
                try:
                    mapping=self.namma_live_service.match_live_route(str(bus["route_id"]),bus.get("route_name"))
                except Exception:
                    continue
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
            with sqlite3.connect(self.database) as db:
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

    def _direct_live_leg(self, option: dict[str, Any]) -> dict[str, Any] | None:
        """Recover the exact scheduled GTFS trip behind a direct planner result."""
        route_id=option.get("route_id")
        origin=option.get("origin",{}); destination=option.get("destination",{})
        scheduled=option.get("scheduled",{})
        if not route_id or not origin.get("id") or not destination.get("id"):
            return None
        with sqlite3.connect(self.database) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute("""SELECT t.trip_id,r.short_name,a.departure,b.arrival
                FROM trips t JOIN routes r ON r.route_id=t.route_id
                JOIN stop_times a ON a.trip_id=t.trip_id JOIN stop_times b ON b.trip_id=t.trip_id
                WHERE t.route_id=? AND a.stop_id=? AND b.stop_id=? AND a.seq<b.seq
                  AND a.departure=? AND b.arrival=?""", (route_id,origin["id"],destination["id"],scheduled.get("departure_time"),scheduled.get("arrival_time"))).fetchall()
        trip_ids={row["trip_id"] for row in rows}
        if len(trip_ids)!=1:
            return None
        trip_id=next(iter(trip_ids)); route_name=rows[0]["short_name"]
        with sqlite3.connect(self.database) as db:
            db.row_factory=sqlite3.Row
            sequence=self.planner._trip_sequence(db,trip_id,0,100000)
        return {"route_id":route_id,"route_name":route_name,"trip_id":trip_id,
            "origin":origin,"destination":destination,"scheduled":scheduled,
            "stop_sequence":[_stop(stop) for stop in sequence],"classification":"scheduled"}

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
        with sqlite3.connect(self.database) as db:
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

    def search(self, origin: str, destination: str, *, include_transfers: bool = True,
               scheduled_only: bool = False, limit: int = 200, return_limit: int = 10,
               max_transfers: int = 2, max_transfer_wait_seconds: int = 1800,
               max_walk_m: int = 600, via_stop: str | None = None) -> dict[str, Any]:
        search_started = time.monotonic()
        try:
            overall_budget = max(1.0, min(19.0, float(os.getenv("BMTC_JOURNEY_DEADLINE_SECONDS", "12"))))
        except ValueError:
            overall_budget = 12.0
        deadline = search_started + overall_budget
        now_ist = to_ist(self.now_fn())
        max_transfers=max(0,min(3,int(max_transfers)))
        preferred_transfer_wait=min(1800,max(0,int(max_transfer_wait_seconds)))
        origins=self.planner._resolve_stop_group(origin)
        destinations=self.planner._resolve_stop_group(destination)
        via_groups={self.planner.stop_group_key(stop.id) for stop in self.planner._resolve_stop_group(via_stop)} if via_stop else set()
        # Live discovery is feed-first and independent of the scheduled search
        # result set. The cache bounds the three public feed reads.
        snapshot = self.live_cache.get() if self.live_cache and self.live_enabled and not scheduled_only and time.monotonic() < deadline else None
        live_direct=self._discover_live_journeys(origins,destinations,snapshot,now_ist) if snapshot else []
        direct_limit = min(limit, 40)
        direct_candidates = self.planner.direct_journeys(origin, destination, limit=direct_limit + 1, now=now_ist)
        direct_candidates_truncated = len(direct_candidates) > direct_limit
        direct = direct_candidates[:direct_limit]
        transfers = []
        round_stats={}
        if include_transfers and max_transfers>=1:
            direct_durations=[_duration_seconds(item) for item in direct]
            direct_durations=[value for value in direct_durations if value is not None]
            journey_horizon=(int(min(direct_durations)*1.5+20*60) if direct_durations else 6*60*60)
            round_candidates,round_stats=self.multileg_planner.search(origin,destination,now=now_ist,
                max_transfers=max_transfers,max_transfer_wait_seconds=preferred_transfer_wait,
                max_walk_m=max_walk_m,max_walks=1,max_journey_seconds=journey_horizon)
            transfers.extend(item for item in round_candidates if item.transfers>0)
        relaxed_wait_fallback=False
        if not direct and not transfers and include_transfers and max_transfers>=1 and preferred_transfer_wait<2700:
            fallback_candidates,fallback_stats=self.multileg_planner.search(origin,destination,now=now_ist,
                max_transfers=max_transfers,max_transfer_wait_seconds=2700,max_walk_m=max_walk_m,max_walks=1,
                max_journey_seconds=journey_horizon)
            fallback_candidates=[item for item in fallback_candidates if item.transfers>0]
            if fallback_candidates:
                transfers.extend(fallback_candidates)
                round_stats={**fallback_stats,"relaxed_wait_fallback":True}
                relaxed_wait_fallback=True
        # Finish the ordinary scheduled search with its original search budget
        # before doing the bounded live-board lookup. The board is ready before
        # per-vehicle live matching starts, so partial live results survive a
        # slow matching phase without shortening scheduled transfer discovery.
        live_stop_board={"arrivals":[]}
        if (self.namma_live_service or self.reclaim_departures_client) and self.live_enabled and not scheduled_only:
            try:
                live_stop_board=self.arrivals_at(origin)
            except Exception:
                live_stop_board={"arrivals":[]}
        journeys = live_direct + direct + transfers
        if via_groups:
            journeys=[journey for journey in journeys if any(
                self.planner.stop_group_key(stop.id) in via_groups for stop in journey.stop_sequence)]
        unique={}
        for j in journeys:
            unique.setdefault((j.route_id,tuple(s.id for s in j.stop_sequence),j.departure_time,j.arrival_time),j)
        journeys=list(unique.values())
        journeys=[journey for journey in journeys if self._journey_group_order_is_simple(journey.legs or [journey])]
        results = []
        for journey in journeys:
            live = self._candidate_live(journey, snapshot) if snapshot else None
            results.append(self._journey_dict(journey, live, snapshot))
        def rank(item):
            live_arrivals = item["live"].get("arrivals", [])
            boarding = [a["predicted_arrival"] for a in live_arrivals if a["stop_id"] == item["origin"]["id"] and a.get("trip_id_mapping")=="VERIFIED"]
            destination_live = [a["predicted_arrival"] for a in live_arrivals if a["stop_id"] == item["destination"]["id"] and a.get("trip_id_mapping")=="VERIFIED"]
            scheduled = item["scheduled"]
            departure_sort = scheduled.get("departure_at") or scheduled.get("departure_time") or "~"
            duration = scheduled.get("duration_seconds") or 0
            in_vehicle_seconds=sum((leg.get("scheduled",{}).get("duration_seconds") or 0)
                                   for leg in item.get("legs",[])) or duration
            wait_minutes=sum((detail.get("wait_seconds",0) for detail in item.get("transfer_details",[])))/60
            walk_minutes=sum((detail.get("walk_minutes",0) for detail in item.get("transfer_details",[])))
            score=in_vehicle_seconds/60 + 1.5*wait_minutes + 2*walk_minutes + 10*item["transfers"]
            hub_score=sum((detail.get("hub_score",0) for detail in item.get("transfer_details",[])))
            # Verified live predictions retain priority. Scheduled candidates
            # use the explicit in-vehicle/wait/walk/change score and GTFS hub
            # tie-breaker, then earlier departure and actual arrival.
            return (0 if item.get("live_identity_verified") else 1,
                    0 if boarding else 1, min(boarding) if boarding else "~",
                    0 if destination_live else 1, min(destination_live) if destination_live else "~",
                    score, -hub_score, item["transfers"], departure_sort,
                    scheduled.get("arrival_at") or scheduled.get("arrival_time") or "~")

        # Apply journey realism against the earliest usable departure so a
        # tomorrow-night schedule can never displace a reasonable bus tonight.
        def parse_instant(item,key):
            value=item.get("scheduled",{}).get(key)
            try: return datetime.fromisoformat(value) if value else None
            except (TypeError,ValueError): return None
        future=[parse_instant(item,"departure_at") for item in results]
        future=[value for value in future if value and value>=now_ist]
        earliest_departure=min(future) if future else None
        if earliest_departure:
            departure_limit=earliest_departure+timedelta(minutes=90)
            results=[item for item in results if (parse_instant(item,"departure_at") or earliest_departure)<=departure_limit]
        if results:
            best_duration=min((item.get("scheduled",{}).get("duration_seconds") or 0) for item in results)
            duration_limit=best_duration*1.5+20*60
            results=[item for item in results if (item.get("scheduled",{}).get("duration_seconds") or 0)<=duration_limit]
        results.sort(key=rank)

        # Remove dominated journeys and near-identical timetable alternatives.
        def path_key(item):
            return tuple((leg.get("route_id"),leg.get("origin",{}).get("id"),leg.get("destination",{}).get("id"))
                         for leg in item.get("legs",[])) or (item.get("route_id"),)
        nondominated=[]
        for item in results:
            dep=parse_instant(item,"departure_at")
            arr=parse_instant(item,"arrival_at")
            walk=item.get("walking_distance_m",0)
            dominated=False
            for other in results:
                if other is item: continue
                odep=parse_instant(other,"departure_at"); oarr=parse_instant(other,"arrival_at")
                if dep and arr and odep and oarr and odep<=dep and oarr<=arr and other["transfers"]<=item["transfers"] and other.get("walking_distance_m",0)<=walk and (odep<dep or oarr<arr or other["transfers"]<item["transfers"] or other.get("walking_distance_m",0)<walk):
                    dominated=True; break
            if not dominated: nondominated.append(item)
        results=nondominated
        diverse=[]
        def add_best(pool):
            for candidate in pool:
                dep=parse_instant(candidate,"departure_at")
                if any(path_key(candidate)==path_key(item) and dep and parse_instant(item,"departure_at") and
                       abs((dep-parse_instant(item,"departure_at")).total_seconds())<=300 for item in diverse):
                    continue
                diverse.append(candidate); return
        if results:
            add_best([item for item in results if item["transfers"]==0])
            add_best([item for item in results if item["transfers"]==1])
            add_best([item for item in results if item.get("walking_distance_m",0)>0])
            add_best(sorted(results,key=lambda item:(item["transfers"],rank(item))))
            add_best(sorted(results,key=lambda item:(parse_instant(item,"arrival_at") or datetime.max.replace(tzinfo=now_ist.tzinfo))))
        for item in results:
            if len(diverse)>=min(5,return_limit): break
            if item not in diverse: diverse.append(item)
        returned_results=sorted(diverse[:min(5,return_limit)],key=rank)
        returned_results_truncated=len(results)>len(returned_results)
        nearby_live={"status":"not_requested","buses":[]}
        has_usable_stop_eta=False
        if (self.namma_live_service or self.reclaim_departures_client) and self.live_enabled and not scheduled_only:
            # Load the route ETA board first. If it already contains a fresh,
            # exact route-to-GTFS mapping for this boarding stop, use that
            # same snapshot to build live-first options below instead of
            # making a second per-option Socket.IO lookup.
            origin_ids={stop.id for stop in origins}
            has_usable_stop_eta=any(
                item.get("verification_level")=="route_level" and
                item.get("eta_unit") in {"seconds_provisional","minutes"} and
                item.get("age_seconds",item.get("feed_age_seconds",10**9))<=90 and
                str(item.get("stop_id") or "") in origin_ids and
                (item.get("route_mapping") or {}).get("confidence")=="VERIFIED" and
                str((item.get("route_mapping") or {}).get("local_route_id") or "")==str(item.get("route_id") or "")
                for item in live_stop_board.get("arrivals",[]))
            nearby_live=(self.nearby_live_buses_at_stop(origin)
                         if self.namma_live_service and not self.reclaim_departures_client and time.monotonic() < deadline
                         else {"status":"not_requested","buses":[]})
            if not has_usable_stop_eta and self.namma_live_service and not self.reclaim_departures_client and time.monotonic() < deadline:
                self._enrich_namma_options(returned_results,nearby_live)
                returned_results.sort(key=lambda item:(
                    0 if item.get("classification")=="route_level_live" else
                    1,
                    item.get("scheduled",{}).get("departure_at") or item.get("scheduled",{}).get("departure_time") or "~",
                    item.get("scheduled",{}).get("duration_seconds") or 10**9,item.get("transfers",0)))
        live_continuations=[]
        live_candidates_truncated=False
        live_matching_status={"partial":False,"limit_hit":None}
        live_matching_enabled=(self.namma_live_service or self.reclaim_departures_client) and self.live_enabled and not scheduled_only
        if live_matching_enabled and time.monotonic() < deadline:
            live_continuations=self._live_first_bus_continuations(origins,destination,nearby_live,now_ist,
                route_eta_arrivals=live_stop_board.get("arrivals",[]),
                max_transfers=max_transfers,max_transfer_wait_seconds=preferred_transfer_wait,max_walk_m=max_walk_m,
                deadline=deadline,live_matching_status=live_matching_status)
            if via_groups:
                live_continuations=[item for item in live_continuations if any(
                    self.planner.stop_group_key(str(stop.get("id"))) in via_groups
                    for stop in item.get("stop_sequence",[]))]
        elif live_matching_enabled:
            live_matching_status.update({"partial":True,"limit_hit":"live_matching_deadline"})
        if live_continuations:
            def arrival_epoch(item):
                value=item.get("scheduled",{}).get("arrival_at")
                try: return datetime.fromisoformat(value).timestamp() if value else float("inf")
                except (TypeError,ValueError): return float("inf")
            route_fastest_arrival={}
            for item in live_continuations:
                route_key=(item.get("legs") or [{}])[0].get("route_id") or (item.get("live_first_leg") or {}).get("route_id")
                if route_key is not None:
                    route_fastest_arrival[route_key]=min(route_fastest_arrival.get(route_key,float("inf")),
                        arrival_epoch(item))
            def live_journey_rank(item):
                arrival=arrival_epoch(item)
                eta=item.get("live_first_leg",{}).get("boarding_eta_seconds")
                total_wait=sum(int(detail.get("wait_seconds") or 0) for detail in item.get("transfer_details",[]))
                live_first=item.get("live_first_leg") or {}
                route_key=(item.get("legs") or [{}])[0].get("route_id") or live_first.get("route_id")
                journey_type=option_journey_type(item)
                type_priority={"direct":0,"ride_walk":1,"transfer":2}.get(journey_type,3)
                route_fastest=route_fastest_arrival.get(route_key,float("inf"))
                within_reasonable_arrival_window=arrival<=route_fastest+LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS
                prefer_progress=within_reasonable_arrival_window and journey_type=="transfer"
                return (0 if within_reasonable_arrival_window else 1,
                    type_priority if within_reasonable_arrival_window else 0,
                    -int(live_first.get("interchange_pattern_index") or 0) if prefer_progress else 0,
                    arrival,item.get("transfers",0),total_wait,
                    item.get("walking_distance_m",0),eta if eta is not None else float("inf"),
                    item.get("route_name") or "")
            live_continuations.sort(key=live_journey_rank)
            base_results=returned_results
            best_direct=next((item for item in base_results if item.get("transfers")==0),None)
            selected=[]
            # One card per route and plan (other buses become "next buses"), no
            # transfer that a catchable option with fewer changes beats, then the
            # best option per route first so every live route has a card.
            for item in live_continuations:
                item["journey_type"]=option_journey_type(item)
            for item in base_results:
                item.setdefault("journey_type",option_journey_type(item))
            merged_live=merge_live_options(
                drop_pointless_transfers(live_continuations,live_continuations+base_results,arrival_epoch),
                self.planner.stop_group_key)
            # One preferred continuation per live first route. Otherwise an
            # earlier interchange on the same bus can reappear ahead of the
            # later, more useful one when the final cards are sorted.
            preferred_live={}
            for item in merged_live:
                first_route=(item.get("legs") or [{}])[0].get("route_id") or item.get("route_id")
                preferred_live.setdefault(first_route,item)
            merged_live=list(preferred_live.values())
            base_results=[item for item in base_results if not (
                item.get("transfers",0)>0 and
                (first_route:=(item.get("legs") or [{}])[0].get("route_id")) in preferred_live and
                arrival_epoch(preferred_live[first_route])<=arrival_epoch(item)+LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS)]
            selected=pick_distinct_routes(merged_live,4)
            # Direct scheduled services remain ahead of transfer options; when
            # a live direct bus exists, the live one wins among direct choices.
            scheduled_direct=next((item for item in base_results
                if item.get("transfers")==0),None)
            if selected and selected[0].get("transfers",0)>0 and scheduled_direct:
                selected.insert(0,scheduled_direct)
            if best_direct and best_direct not in selected:
                selected.append(best_direct)
            for item in base_results+merged_live:
                if len(selected)>=5:
                    break
                if item not in selected:
                    selected.append(item)
            live_candidates_truncated=len(base_results)+len(live_continuations)>len(selected)
            returned_results=selected[:5]
            fastest_arrival=min((arrival_epoch(item) for item in returned_results),default=float("inf"))
            def journey_rank(item):
                arrival=arrival_epoch(item)
                close_to_fastest=arrival<=fastest_arrival+600
                eta=item.get("live_first_leg",{}).get("boarding_eta_seconds")
                return ((0,item.get("transfers",0),arrival) if close_to_fastest else
                    (1,arrival,item.get("transfers",0))) + (
                    0 if item.get("classification")=="route_level_live" else 1,
                    eta if eta is not None else float("inf"),item.get("route_name") or "")
            returned_results.sort(key=journey_rank)
        live_options_by_vehicle={}
        for option in live_continuations:
            first_leg=option.get("legs",[{}])[0]
            summary={
                "route_names":[leg.get("route_name") for leg in option.get("legs",[])],
                "transfers":option.get("transfers",0),
                "interchange":first_leg.get("destination",{}).get("name"),
                "destination":option.get("destination",{}).get("name"),
                "connection_guaranteed":False,
                "journey_type":option_journey_type(option),
                "alight_stop":first_leg.get("destination",{}).get("name"),
                "walking_distance_m":option.get("walking_distance_m",0),
                "walking_minutes":option.get("walking_minutes"),
            }
            for vehicle in first_leg.get("live",{}).get("vehicles",[]):
                identity=str(vehicle.get("vehicle_id") or vehicle.get("registration") or "")
                if identity:
                    live_options_by_vehicle.setdefault(identity,[]).append({**summary,
                        "interchange_stop_id":first_leg.get("destination",{}).get("id"),
                        "routes":[leg.get("route_name") for leg in option.get("legs",[])[1:]]})
            live_first=option.get("live_first_leg") or {}
            identity=str(live_first.get("vehicle_id") or live_first.get("registration") or "")
            if identity and not first_leg.get("live",{}).get("vehicles"):
                live_options_by_vehicle.setdefault(identity,[]).append(summary)
        if self.reclaim_departures_client and live_stop_board.get("arrivals"):
            for arrival in live_stop_board["arrivals"]:
                identity=str(arrival.get("vehicle_id") or arrival.get("registration") or "")
                matches=live_options_by_vehicle.get(identity,[]) if identity else []
                if matches:
                    arrival["journey_check"]={"status":"journey_found","options":matches[:3],
                        "reject_reason":None,
                        "message":"The feed route label and towards destination matched an ordered GTFS direction; onward connections use timetable information."}
                elif arrival.get("direction_status")!="headsign_matched_gtfs":
                    arrival["journey_check"]={"status":"direction_unverified",
                        "reject_reason":arrival.get("reject_reason") or "no_feasible_path",
                        "message":"The feed route label and towards destination did not identify one ordered GTFS pattern at this stop; this bus is excluded from journey recommendations."}
                else:
                    sequence=[str(item.get("local_stop_id")) for item in
                              (arrival.get("route_mapping") or {}).get("stop_sequence",[])]
                    boarding_id=str(arrival.get("stop_id") or "")
                    boarding_index=next((index for index,stop_id in enumerate(sequence)
                                         if stop_id==boarding_id),None)
                    destination_ids={stop.id for stop in destinations}
                    serves_destination_after=bool(boarding_index is not None and any(
                        stop_id in destination_ids for stop_id in sequence[boarding_index+1:]))
                    identity=str(arrival.get("vehicle_id") or arrival.get("registration") or "")
                    heading_away=(identity in {str(item) for item in live_matching_status.get("moving_away",[])}
                        and not serves_destination_after)
                    reject_reason="away_from_destination" if heading_away else "no_feasible_path"
                    arrival["journey_check"]={"status":"no_feasible_journey",
                        "direction_relation":"away_from_destination" if heading_away else "toward_destination",
                        "reject_reason":reject_reason,
                        "message":"The route direction matches GTFS, but no feasible direct or scheduled transfer was found within the current search settings."}
        for bus in nearby_live.get("buses",[]):
            variant_result=bus.get("variant_match") or {}
            if variant_result.get("remaining_candidates"):
                matcher=self._get_variant_matcher()
                boarding_name=(nearby_live.get("stop") or {}).get("name") or origin
                targets={destination:(destination,[item.id for item in destinations])}
                for continuation in live_options_by_vehicle.get(str(bus.get("vehicle_id") or bus.get("registration") or ""),[]):
                    if continuation.get("interchange") and continuation.get("interchange_stop_id"):
                        targets[str(continuation["interchange"])]=(str(continuation["interchange"]),[str(continuation["interchange_stop_id"])])
                guarantees=[]
                for target in sorted(targets):
                    target_name,target_ids=targets[target]
                    guarantee=matcher.downstream_guarantee(variant_result,boarding_name,target_name,
                        boarding_stop_ids=[item.id for item in origins],target_stop_ids=target_ids)
                    guarantee["display_target"]=target
                    guarantees.append(guarantee)
                bus["downstream_guarantees"]=guarantees
            identity=str(bus.get("vehicle_id") or bus.get("registration") or "")
            matches=live_options_by_vehicle.get(identity,[])
            if matches:
                bus["journey_check"]={"status":"scheduled_continuation_found","options":matches[:3],
                    "message":"Verified route sequence reaches the listed interchange; onward buses are scheduled and the connection is not guaranteed."}
            elif bus.get("route_mapping_confidence")=="VERIFIED":
                if bus.get("source")==NAMMA_SOURCE and not bus.get("next_stop_direction_verified"):
                    bus["journey_check"]={"status":"direction_unverified",
                        "message":"The route matched GTFS, but the feed did not provide a next-stop ID that verifies this bus direction."}
                elif via_stop:
                    bus["journey_check"]={"status":"no_verified_journey_through_requested_stop",
                        "message":f"No verified itinerary through {via_stop} was found within the configured wait and change limits."}
                else:
                    bus["journey_check"]={"status":"no_feasible_continuation_found",
                        "message":"The live route matched GTFS, but no scheduled continuation within the configured wait and change limits was found."}
            elif bus.get("journey_check",{}).get("status")=="variant_match_direction_verified":
                bus["journey_check"]={"status":"no_feasible_continuation_found",
                    "message":"Fresh GPS and direction evidence match one GTFS pattern, but no scheduled continuation was found within the configured wait and change limits."}
        # Carry the same variant-level downstream proof onto every live-anchored
        # card. Scheduled continuation legs remain explicitly scheduled.
        for option in returned_results:
            legs=option.get("legs") or []
            if not legs or legs[0].get("classification")!="route_level_live":
                continue
            first=legs[0]
            vehicles=first.get("live",{}).get("vehicles",[])
            identity=str((vehicles[0].get("vehicle_id") or vehicles[0].get("registration") or "") if vehicles else "")
            bus=next((item for item in nearby_live.get("buses",[]) if identity and
                str(item.get("vehicle_id") or item.get("registration") or "")==identity),None)
            if not bus:
                continue
            matcher=self._get_variant_matcher()
            variant_result=bus.get("variant_match") or {}
            boarding_name=(nearby_live.get("stop") or {}).get("name") or origin
            targets={
                str(first.get("destination",{}).get("name") or ""):([str(first.get("destination",{}).get("id"))] if first.get("destination",{}).get("id") else []),
                str(destination):[item.id for item in destinations]}
            proofs=[]
            for target in sorted(item for item in targets if item):
                proof=matcher.downstream_guarantee(variant_result,boarding_name,target,
                    boarding_stop_ids=[item.id for item in origins],target_stop_ids=targets[target])
                proof["display_target"]=target
                proofs.append(proof)
            first["downstream_guarantees"]=proofs
            first["live"]["downstream_guarantees"]=proofs
            option["downstream_guarantees"]=proofs
        # Top-level status describes the options actually returned to the
        # commuter. A verified vehicle on an omitted alternative must not
        # cause a scheduled-only result page to be labeled live.
        live_available = any(item.get("classification") in {"route_level_live","partially_live"}
                             if (self.namma_live_service or self.reclaim_departures_client) and not scheduled_only else item.get("live_identity_verified")
                             for item in returned_results)
        has_live_failure = any(item["live"].get("status") in {"unavailable", "stale"} for item in returned_results)
        if self.namma_live_service and self.live_enabled and not scheduled_only:
            verified_first_routes={}
            for option in returned_results:
                legs=option.get("legs") or []
                if not legs:
                    continue
                mapping=legs[0].get("live",{}).get("route_mapping",{})
                if mapping.get("confidence")=="VERIFIED":
                    live_id=mapping.get("live_route_id")
                    if not live_id:
                        for arrival in legs[0].get("live",{}).get("arrivals",[]):
                            arrival_mapping=arrival.get("route_mapping") or {}
                            if arrival_mapping.get("confidence")=="VERIFIED":
                                live_id=(arrival.get("live_route_id") or
                                    arrival_mapping.get("live_route_id"))
                                if live_id:
                                    break
                    if live_id:
                        verified_first_routes.setdefault(live_id,[]).append(option.get("route_name") or legs[0].get("route_name"))
            for bus in nearby_live.get("buses",[]):
                bus["matching_journey_routes"]=sorted({name for name in verified_first_routes.get(bus.get("route_id"),[]) if name})
                match=bus.get("variant_match",{})
                bus["direction_matched_to_gtfs"]=bool(match.get("gps_fresh") and
                    match.get("direction_verified") and
                    len(match.get("remaining_candidates",[]))==1)
        nearby_live_available=bool(nearby_live.get("buses"))
        classification = ("route_level_live" if (self.namma_live_service or self.reclaim_departures_client) and live_available else
                          "nearby_live" if nearby_live_available else
                          "live" if live_available else ("unavailable" if has_live_failure else "scheduled"))
        overall_deadline_hit = time.monotonic() >= deadline
        overall_time_exceeded = overall_deadline_hit or round_stats.get("time_budget_exceeded", False)
        if overall_deadline_hit:
            if live_matching_enabled:
                live_matching_status.update({"partial":True,"limit_hit":"overall_deadline"})
            round_stats.update({"time_budget_exceeded": True, "time_budget_seconds": overall_budget,
                                "limit_hit": "overall_deadline"})
        live_matching_partial=bool(live_matching_status.get("partial"))
        for item in returned_results:
            item.setdefault("journey_type", option_journey_type(item))
        return {"origin": origin, "destination": destination,"via_stop":via_stop,
                "via_status":"matched" if not via_groups or returned_results else "no_verified_journey_through_stop",
                "retrieved_at": now_ist.isoformat(),
                "timezone": "Asia/Kolkata", "service_date": now_ist.date().isoformat(),
                "classification": classification,
                "data_type": "live_nearby_gps_and_scheduled_gtfs" if nearby_live_available else "mixed_live_and_scheduled" if live_available else "scheduled_gtfs_fallback",
                "live_data": live_available, "scheduled_fallback": not live_available,
                "nearby_live":nearby_live,
                "live_stop_board":live_stop_board,
                "live_arrivals_at_origin":live_stop_board.get("arrivals",[]),
                "live_matching_partial":live_matching_partial,
                "live_matching_limit_hit":live_matching_status.get("limit_hit"),
                "ranking": "live boarding ETA, live destination prediction, upcoming scheduled departure, scheduled duration, then transfer count; scheduled times are never presented as live predictions",
                "options": returned_results,
                "candidate_limits": {"direct": direct_limit, "direct_truncated": direct_candidates_truncated,
                    "one_transfer_truncated":round_stats.get("candidate_truncated",False),
                    "two_transfer_truncated":round_stats.get("candidate_truncated",False),
                    "three_transfer_truncated":round_stats.get("candidate_truncated",False),
                    "round_based":round_stats.get("labels_generated",0),
                    "round_candidate_truncated":round_stats.get("candidate_truncated",False),
                    "live_matching_partial":live_matching_partial,
                    "live_matching_limit_hit":live_matching_status.get("limit_hit"),
                    "time_budget_exceeded":round_stats.get("time_budget_exceeded",False),
                    "time_budget_seconds":overall_budget if overall_deadline_hit else round_stats.get("time_budget_seconds",overall_budget),
                    "limit_hit":round_stats.get("limit_hit"),
                    "round_based_stats":round_stats,
                    "returned_results":len(returned_results),"result_limit":min(5,return_limit),
                    "returned_results_truncated":returned_results_truncated or live_candidates_truncated,
                    "live_route_transfer_candidates":len(live_continuations),
                    "note":"Direct SQL candidates, the round-search label budget, and the five-option display limit are reported. A truncation flag means additional candidates may have been excluded."},
                "walking_policy":{"max_walk_m":max_walk_m,"max_walks_per_journey":1,
                    "walk_time":"ceil(straight_line_m * 1.3 / 1.2 m/s)",
                    "caveat":"Walking distance is a straight-line estimate; crossings and flyovers are not verified."},
                "transfer_wait_policy":{"preferred_max_minutes":preferred_transfer_wait//60,
                    "relaxed_max_minutes":45 if relaxed_wait_fallback else None,
                    "relaxed_fallback_used":relaxed_wait_fallback,
                    "minimum_change_minutes":3},
                "search_completeness":"time_budget_exceeded" if overall_time_exceeded else
                    "within_configured_candidate_limits",
                "calendar_note": "Schedules use GTFS service_calendar in Asia/Kolkata; calendar_dates.txt exceptions are absent from this feed.",
                "note": ("Reclaim City live arrivals are matched by exact compatible IDs when available, or by the feed route label and 'towards' destination when those uniquely match an ordered GTFS pattern at the selected stop. The feed does not identify a GTFS trip. Interchange running time and onward buses use schedules, and live connections are not guaranteed." if self.reclaim_departures_client else
                    "Namma records do not supply GTFS trip IDs. A verified route-level live first leg may be paired with a timetable-estimated interchange and scheduled continuation; the connection is not guaranteed.")}

    def _upcoming_scheduled_at_stop(self, stops: list[Stop], now_ist: datetime, limit: int = 20) -> list[dict[str, Any]]:
        if not stops:
            return []
        stop_ids = [s.id for s in stops]
        dates = service_dates_for_window(now_ist, 7)
        window_sql, window_params = Planner._calendar_window_sql("c", dates)
        marks = ",".join("?" for _ in stop_ids)
        with sqlite3.connect(self.database) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(f"""
                SELECT t.trip_id,t.route_id,t.direction_id,st.stop_id,st.seq,st.arrival,st.departure,
                       r.short_name,r.long_name,c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                       c.start_date,c.end_date
                FROM stop_times st
                JOIN trips t ON t.trip_id=st.trip_id
                JOIN routes r ON r.route_id=t.route_id
                JOIN service_calendar c ON c.service_id=t.service_id
                WHERE st.stop_id IN ({marks}) AND ({window_sql})
            """, (*stop_ids, *window_params)).fetchall()
            found: list[tuple[datetime, dict[str, Any]]] = []
            for row in rows:
                dep_off = parse_gtfs_time(row["departure"] or row["arrival"])
                arr_off = parse_gtfs_time(row["arrival"] or row["departure"])
                if dep_off is None:
                    continue
                for service_date in dates:
                    if not is_service_active_on(row, service_date):
                        continue
                    base = datetime.combine(service_date, dt_time.min, IST)
                    dep_dt = base + dep_off
                    if dep_dt < now_ist:
                        continue
                    arr_dt = (base + arr_off) if arr_off is not None else None
                    found.append((dep_dt, {
                        "route_id": row["route_id"],
                        "route_number": row["short_name"],
                        "route_name": row["long_name"],
                        "trip_id": row["trip_id"],
                        "direction_id": row["direction_id"],
                        "stop_id": row["stop_id"],
                        "stop_sequence": row["seq"],
                        "service_date": service_date.isoformat(),
                        "scheduled_arrival_at_stop": arr_dt.isoformat() if arr_dt else None,
                        "scheduled_departure_at_stop": dep_dt.isoformat(),
                        "classification": "scheduled",
                        "data_type": "scheduled_gtfs",
                    }))
                    break
            found.sort(key=lambda item: item[0])
            top = [item[1] for item in found[:limit]]
            for item in top:
                sequence = self.planner._trip_sequence(db, item["trip_id"], 0, 100000)
                item["direction_from"] = sequence[0].name if sequence else None
                item["direction_to"] = sequence[-1].name if sequence else None
            return top

    def arrivals_at(self, stop_query: str) -> dict[str, Any]:
        stops = self.planner._resolve_stop_group(stop_query)
        key=tuple(sorted(stop.id for stop in stops))
        with self._stop_arrivals_lock:
            cached=self._stop_arrivals_cache.get(key)
            if cached and time.monotonic()<cached[0]:
                return cached[1]
            flight=self._stop_arrivals_inflight.setdefault(key,threading.Lock())
        # Journey search and its visible stop board are requested in parallel.
        # A cache alone does not coalesce those first misses, so each request
        # could independently discover routes and open a Socket.IO snapshot.
        # Serialize just this stop's first refresh; the waiter then reuses the
        # result populated by the first caller.
        with flight:
            with self._stop_arrivals_lock:
                cached=self._stop_arrivals_cache.get(key)
                if cached and time.monotonic()<cached[0]:
                    return cached[1]
            try:
                result=self._arrivals_at_stops(stops)
                with self._stop_arrivals_lock:
                    self._stop_arrivals_cache[key]=(time.monotonic()+15,result)
                return result
            finally:
                with self._stop_arrivals_lock:
                    if self._stop_arrivals_inflight.get(key) is flight:
                        self._stop_arrivals_inflight.pop(key,None)

    def _reclaim_departures_at_stops(self, stops: list[Stop], now_ist: datetime,
                                     stop_info: dict[str, Any]) -> dict[str, Any]:
        """Return Reclaim City's bounded, stop-wide live board and GTFS fallback."""
        scheduled = self._upcoming_scheduled_at_stop(stops, now_ist, limit=30)
        source = ReclaimCityDeparturesClient.source
        if not self.live_enabled:
            return {"status": "disabled", "classification": "unavailable",
                    "data_type": "scheduled_gtfs", "source": source, "stop": stop_info,
                    "timezone": "Asia/Kolkata", "retrieved_at": now_ist.isoformat(),
                    "arrivals": [], "upcoming_scheduled_departures": scheduled}
        if stop_info.get("lat") is None or stop_info.get("lon") is None:
            return {"status": "unavailable", "classification": "unavailable",
                    "data_type": "scheduled_gtfs_fallback", "source": source, "stop": stop_info,
                    "timezone": "Asia/Kolkata", "retrieved_at": now_ist.isoformat(),
                    "arrivals": [], "upcoming_scheduled_departures": scheduled,
                    "error": "stop_coordinates_unavailable"}
        try:
            payload, received_at = self.reclaim_departures_client.get_departures(
                float(stop_info["lat"]), float(stop_info["lon"]), now=now_ist,
                window_minutes=60)
            live = payload.get("live") or {}
            reported_feed_age = live.get("feed_age_s")
            if not isinstance(reported_feed_age, (int, float)) or not math.isfinite(float(reported_feed_age)) or reported_feed_age < 0:
                feed_age = None
            else:
                cache_age = max(0.0, (now_ist.astimezone(timezone.utc) - received_at.astimezone(timezone.utc)).total_seconds())
                feed_age = float(reported_feed_age) + cache_age
            if feed_age is None or feed_age > 90:
                return {"status": "stale", "classification": "unavailable",
                        "data_type": "scheduled_gtfs_fallback", "source": source,
                        "stop": stop_info, "timezone": "Asia/Kolkata",
                        "retrieved_at": received_at.astimezone(IST).isoformat(),
                        "feed_age_seconds": round(feed_age) if feed_age is not None else None, "arrivals": [],
                        "upcoming_scheduled_departures": scheduled,
                        "error": "reclaim_live_feed_missing_or_stale"}
            stop_ids = set((payload.get("stop") or {}).get("stop_ids") or [])
            source_text = str(payload.get("source") or "")
            source_version_match = re.search(r"bengaluru\.zip\s+(\d{8})", source_text, re.IGNORECASE)
            source_version = source_version_match.group(1) if source_version_match else None
            mapped_feed_version = (self.registry.sources.get("reclaim_city_static_gtfs", {}) or {}).get("feed_version")
            version_compatible = bool(source_version and mapped_feed_version == source_version)
            arrivals = []
            for item in live.get("buses") or []:
                if not isinstance(item, dict):
                    continue
                eta_minutes = item.get("in_min")
                try:
                    eta_minutes = float(eta_minutes)
                except (TypeError, ValueError):
                    continue
                # Exclude buses whose ETA has already passed; keep only upcoming.
                if not math.isfinite(eta_minutes) or eta_minutes < 0 or eta_minutes > 60:
                    continue
                live_stop_id = item.get("stop_id")
                if stop_ids and live_stop_id not in stop_ids:
                    continue
                live_route_id = item.get("route_id")
                local_route_id = (self.registry.local_route_id(str(live_route_id))
                                  if live_route_id and version_compatible else None)
                local_stop_id = (self.registry.local_stop_id(str(live_stop_id))
                                 if live_stop_id and version_compatible else None)
                registration = item.get("bus")
                route_label = item.get("route") or "BMTC bus"
                boarding_candidates={local_stop_id} if local_stop_id else {stop.id for stop in stops}
                direction_diagnostics: dict[str, str] = {}
                ordered_sequence = (self._reclaim_gtfs_direction(
                    local_route_id, item.get("towards"), boarding_candidates, direction_diagnostics)
                                    if local_route_id else None)
                route_sequence_matches_stop = bool(ordered_sequence and local_stop_id and
                    any(entry["local_stop_id"] == local_stop_id for entry in ordered_sequence))
                mapping_method = "exact_static_route_id_and_terminal_name" if route_sequence_matches_stop else None
                if not route_sequence_matches_stop:
                    resolved = self._reclaim_gtfs_direction_from_label(
                        route_label, item.get("towards"), boarding_candidates, direction_diagnostics)
                    if resolved:
                        local_route_id, ordered_sequence = resolved
                        local_stop_id = next((stop.id for stop in stops if any(
                            entry["local_stop_id"] == stop.id for entry in ordered_sequence)), None)
                        route_sequence_matches_stop = local_stop_id is not None
                        if route_sequence_matches_stop:
                            mapping_method = "feed_route_label_towards_unique_ordered_gtfs_pattern"
                route_mapping = ({"confidence": "VERIFIED", "local_route_id": local_route_id,
                    "live_route_id": live_route_id,
                    "reason": ("exact_feed_route_id_version_and_ordered_headsign_stop"
                               if mapping_method == "exact_static_route_id_and_terminal_name"
                               else "feed_route_label_and_towards_match_one_ordered_gtfs_pattern_at_selected_stop"),
                    "mapping_method": mapping_method,
                    "stop_sequence": ordered_sequence}
                    if route_sequence_matches_stop else None)
                arrival_at = now_ist + timedelta(minutes=eta_minutes)
                arrivals.append({
                    "source": source,
                    "stop_id": local_stop_id or live_stop_id or stops[0].id,
                    "live_stop_id": live_stop_id,
                    "route_id": local_route_id,
                    "live_route_id": live_route_id,
                    "route_mapping_confidence": "VERIFIED" if local_route_id else "UNMATCHED",
                    "route_mapping": route_mapping,
                    "verification_level": "route_level" if route_mapping else None,
                    "route_name": route_label,
                    "towards": item.get("towards"),
                    "registration": registration,
                    "vehicle_id": registration,
                    "eta_value": eta_minutes,
                    "eta_unit": "minutes",
                    "eta_unit_evidence": "Reclaim API in_min field",
                    "predicted_arrival": arrival_at.isoformat(),
                    "delay_minutes": item.get("delay_min"),
                    "trip_status": item.get("trip"),
                    "trip_id_mapping": "UNMATCHED",
                    "prediction_usable": True,
                    "direction_status": "headsign_matched_gtfs" if route_mapping else "feed_reported_unverified",
                    "reject_reason": None if route_mapping else direction_diagnostics.get("reject_reason", "label_not_in_gtfs"),
                    "feed_age_seconds": round(feed_age),
                    "source_feed_version": source_version,
                    "timestamp": received_at.astimezone(IST).isoformat(),
                    "stop_map_url": item.get("map"),
                })
            # Reclaim may list the same registration at more than one stop alias.
            # Collapse only exact vehicle identities, retaining the soonest call.
            by_vehicle = {}
            unidentified = []
            for item in arrivals:
                identity = item.get("registration")
                if not identity:
                    unidentified.append(item)
                    continue
                old = by_vehicle.get(identity)
                if old is None or item["eta_value"] < old["eta_value"]:
                    by_vehicle[identity] = item
            arrivals = sorted([*by_vehicle.values(), *unidentified],
                              key=lambda item: (item["eta_value"], item.get("route_name", "")))
            return {"status": "available" if arrivals else "empty",
                    "classification": "route_level_live" if arrivals else "unavailable",
                    "data_type": "live_stop_board", "source": source,
                    "stop": payload.get("stop") or stop_info,
                    "timezone": "Asia/Kolkata", "retrieved_at": received_at.astimezone(IST).isoformat(),
                    "feed_age_seconds": feed_age, "source_feed_version": source_version,
                    "route_id_mapping_version_compatible": version_compatible, "arrivals": arrivals,
                    "upcoming_scheduled_departures": scheduled,
                    "error": None if arrivals else "No upcoming live arrivals were returned for this stop."}
        except Exception as exc:
            logger.warning("Reclaim City stop departures unavailable (%s)", type(exc).__name__)
            return {"status": "unavailable", "classification": "unavailable",
                    "data_type": "scheduled_gtfs_fallback", "source": source,
                    "stop": stop_info, "timezone": "Asia/Kolkata",
                    "retrieved_at": to_ist(self.now_fn()).isoformat(), "arrivals": [],
                    "upcoming_scheduled_departures": scheduled,
                    "error": f"reclaim_departures_unavailable:{type(exc).__name__}"}

    def _arrivals_at_stops(self, stops: list[Stop]) -> dict[str, Any]:
        now_ist = to_ist(self.now_fn())
        stop_info = _stop(stops[0])
        if self.reclaim_departures_client is not None:
            return self._reclaim_departures_at_stops(stops, now_ist, stop_info)
        if self.namma_live_service is not None:
            scheduled=self._upcoming_scheduled_at_stop(stops,now_ist,limit=30)
            legs=[]
            seen=set()
            with sqlite3.connect(self.database) as db:
                db.row_factory=sqlite3.Row
                for item in scheduled:
                    key=(item["route_id"],item["trip_id"],item["stop_id"],item["stop_sequence"])
                    if key in seen:
                        continue
                    seen.add(key)
                    next_row=db.execute("SELECT stop_id FROM stop_times WHERE trip_id=? AND seq>? ORDER BY seq LIMIT 1",
                                        (item["trip_id"],item["stop_sequence"])).fetchone()
                    next_stop=db.execute("SELECT stop_id,name,lat,lon FROM stops WHERE stop_id=?",
                                         (next_row[0],)).fetchone() if next_row else None
                    origin=db.execute("SELECT stop_id,name,lat,lon FROM stops WHERE stop_id=?",(item["stop_id"],)).fetchone()
                    if not next_stop or not origin:
                        continue
                    legs.append({"route_id":item["route_id"],"route_name":item["route_number"],
                        "trip_id":item["trip_id"],"origin":{"id":origin[0],"name":origin[1],"lat":origin[2],"lon":origin[3]},
                        "destination":{"id":next_stop[0],"name":next_stop[1],"lat":next_stop[2],"lon":next_stop[3]}})
                    if len(legs)>=12:
                        break
            live_results=self.namma_live_service.enrich_legs(legs) if self.live_enabled else []
            arrivals=[]
            for item,live in zip(legs,live_results):
                mapping=live.get("route_mapping") or {}
                for arrival in live.get("arrivals",[]):
                    arrivals.append({**arrival,"route_name":item["route_name"],
                        "route_mapping":mapping,"source":live.get("source"),
                        "classification":"route_level_live"})
            # Merge only records with an identity; route labels and similar ETA
            # values alone do not prove that two rows are the same vehicle.
            by_vehicle={}
            unidentified=[]
            for item in arrivals:
                identity=item.get("registration") or item.get("vehicle_id")
                if not identity:
                    unidentified.append(item)
                    continue
                old=by_vehicle.get(str(identity))
                if old is None or (item.get("age_seconds",10**9),item.get("eta_value",10**9)) < \
                        (old.get("age_seconds",10**9),old.get("eta_value",10**9)):
                    by_vehicle[str(identity)]=item
            arrivals=[*by_vehicle.values(),*unidentified]
            def arrival_order(item):
                value=item.get("eta_value")
                unit=item.get("eta_unit")
                if item.get("predicted_arrival"):
                    return (0,item["predicted_arrival"],item.get("age_seconds",10**9))
                if value is not None and unit in {"seconds","seconds_provisional"}:
                    return (1,float(value),item.get("age_seconds",10**9))
                if value is not None and unit=="minutes":
                    return (1,float(value)*60,item.get("age_seconds",10**9))
                return (2,item.get("age_seconds",10**9),0)
            arrivals.sort(key=arrival_order)
            return {"status":"available" if arrivals else "unavailable",
                "classification":"route_level_live" if arrivals else "unavailable",
                "data_type":"live_route_level" if arrivals else "scheduled_gtfs_fallback",
                "source":NAMMA_SOURCE,"stop":stop_info,"timezone":"Asia/Kolkata",
                "retrieved_at":now_ist.isoformat(),"arrivals":arrivals,
                "upcoming_scheduled_departures":scheduled,
                "search_completeness":"limited_to_next_12_scheduled_route_patterns" if len(legs)>=12 else "complete_for_checked_patterns",
                "error":None if arrivals else "No fresh route-level ETA passed the dynamic route and ordered-stop checks."}
        now_utc = now_ist.astimezone(timezone.utc)
        if not self.live_enabled:
            scheduled = self._upcoming_scheduled_at_stop(stops, now_ist)
            return {"status": "disabled", "classification": "unavailable", "data_type": "scheduled_gtfs",
                    "stop": stop_info, "timezone": "Asia/Kolkata", "retrieved_at": now_ist.isoformat(),
                    "arrivals": [], "upcoming_scheduled_departures": scheduled}
        snapshot = self.live_cache.get()
        feeds = snapshot["trip_updates"]
        health = snapshot.get("status")
        if health and (health.status != "available" or not self._is_feed_timestamp_fresh(health.generated_at, now_utc)):
            health_status = "unavailable" if health.status == "unavailable" else "stale"
            scheduled = self._upcoming_scheduled_at_stop(stops, now_ist)
            return {"status": health_status, "classification": "unavailable", "data_type": "live_only",
                    "stop": stop_info, "timezone": "Asia/Kolkata", "source": feeds.source,
                    "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                    "retrieved_at": feeds.retrieved_at.isoformat(), "request_metadata": feeds.request_metadata,
                    "arrivals": [], "upcoming_scheduled_departures": scheduled,
                    "error": health.error or ("stale_feed_health" if health_status == "stale" else "feed_health_check_failed")}
        if feeds.status != "available" or not self._is_feed_timestamp_fresh(feeds.feed_timestamp, now_utc):
            feed_status = "stale" if feeds.status == "available" else feeds.status
            scheduled = self._upcoming_scheduled_at_stop(stops, now_ist)
            return {"status": feed_status, "classification": "unavailable", "data_type": "live_only",
                    "stop": stop_info, "timezone": "Asia/Kolkata", "source": feeds.source,
                    "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                    "retrieved_at": feeds.retrieved_at.isoformat(), "request_metadata": feeds.request_metadata,
                    "arrivals": [], "upcoming_scheduled_departures": scheduled,
                    "error": feeds.error or ("stale_feed_header" if feed_status == "stale" else None)}
        wanted = {s.id for s in stops}
        arrivals = []
        unverified_count = 0
        for rec in feeds.records:
            if not isinstance(rec, LiveArrival):
                continue
            local_stop=self.registry.local_stop_id(rec.stop_id)
            local_route=self.registry.local_route_id(rec.route_id) if rec.route_id else None
            if local_stop not in wanted:
                continue
            if not self._is_arrival_fresh(rec, now_utc):
                continue
            local_trip=self.registry.local_trip_id(rec.trip_id) if rec.trip_id else None
            if not local_route or not local_trip or not self._mapped_trip_has_stop(local_trip,local_route,local_stop,rec.stop_sequence):
                unverified_count+=1
                continue
            arrivals.append({"live_stop_id": rec.stop_id, "stop_id": local_stop,
                "route_id": local_route,
                "live_trip_id": rec.trip_id, "local_trip_id": local_trip,
                "trip_id_mapping": "VERIFIED", "prediction_usable": True,
                "vehicle_id": rec.vehicle_id, "predicted_arrival": rec.predicted_arrival.isoformat(),
                "delay_seconds": rec.delay_seconds, "timestamp": rec.trip_update_timestamp.isoformat(),
                "age_seconds": rec.trip_update_age_seconds})
        arrivals.sort(key=lambda item: item["predicted_arrival"])
        scheduled = [] if arrivals else self._upcoming_scheduled_at_stop(stops, now_ist)
        return {"status": feeds.status,
                "classification": "live" if arrivals else "unavailable",
                "data_type": "live_gtfs_realtime", "stop": stop_info, "timezone": "Asia/Kolkata",
                "source": feeds.source,
                "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                "retrieved_at": feeds.retrieved_at.isoformat(), "request_metadata": feeds.request_metadata,
                "feed_health": {"status": health.status if health else "not_checked",
                                "ok": health.ok if health else None,
                                "retrieved_at": health.retrieved_at.isoformat() if health else None},
                "arrivals": arrivals, "upcoming_scheduled_departures": scheduled,
                "unverified_prediction_count": unverified_count,
                "error": ("Live predictions were received but their trip IDs did not map to a matching GTFS trip; scheduled departures are shown instead." if unverified_count and not arrivals else feeds.error)}

    def nearby_live_buses_at_stop(self, stop_query: str, radius_m: int = 600,
                                  include_passed: bool = False) -> dict[str, Any]:
        """Show fresh feed vehicles around any resolved GTFS stop group."""
        stops=self.planner._resolve_stop_group(stop_query)
        located=[item for item in stops if item.lat is not None and item.lon is not None]
        if not located:
            return {"status":"unavailable","buses":[],"error":"stop_coordinates_unavailable"}
        # Platform IDs for one displayed stop are searched around their centroid.
        latitude=sum(float(item.lat) for item in located)/len(located)
        longitude=sum(float(item.lon) for item in located)/len(located)
        stop=located[0]
        if not self.live_enabled:
            return {"status":"disabled","source":NAMMA_SOURCE,"stop":_stop(stop),"buses":[],
                    "error":"Live tracking is disabled."}
        result=self.live_source_selector.near_stop(latitude,longitude,radius_m)
        if result.get("status") in {"empty", "available"} and not result.get("buses") and radius_m < 1200:
            wider=self.live_source_selector.near_stop(latitude,longitude,1200)
            if wider.get("status") in {"empty","available"}:
                result=wider
                result["radius_widened"]={"from_m":radius_m,"to_m":1200,
                    "message":"No live bus was reported within the initial radius; checked once at 1.2 km."}
            else:
                result["radius_widen_error"]="The initial radius was empty; the wider-radius check was unavailable."
        passed_count=0
        visible_buses=[]
        for bus in result.get("buses",[]):
            bus.setdefault("source",result.get("source"))
            bus["distance_to_stop_m"]=round(self.planner._distance_m(latitude,longitude,
                                                                        bus["latitude"],bus["longitude"]))
            bus.setdefault("service_class","not verified")
            bus.setdefault("direction_status","direction_unverified")
            progress=None
            sequence=[]
            route_map={}
            if bus.get("source")==NAMMA_SOURCE and bus.get("route_id") and self.namma_live_service:
                route_map=self.namma_live_service.match_live_route(str(bus["route_id"]),bus.get("route_name"))
                bus["route_mapping_confidence"]=route_map.get("confidence","UNMATCHED")
                bus["route_mapping_reason"]=route_map.get("reason")
                bus["journey_check"]={"status":"route_unverified",
                    "message":"This live bus cannot be used to confirm a route or transfer because its complete ordered route does not match GTFS."}
                if route_map.get("confidence")=="VERIFIED":
                    bus["local_route_id"]=route_map["local_route_id"]
                    bus["route_mapping_confidence"]="VERIFIED"
                    sequence=route_map.get("stop_sequence",[])
            elif bus.get("trip_mapping")=="VERIFIED" and bus.get("local_trip_id"):
                with sqlite3.connect(self.database) as db:
                    rows=db.execute("""SELECT st.stop_id,s.name FROM stop_times st JOIN stops s ON s.stop_id=st.stop_id
                        WHERE st.trip_id=? ORDER BY st.seq""",(bus["local_trip_id"],)).fetchall()
                sequence=[{"local_stop_id":row[0],"live_stop_id":None,"name":row[1]} for row in rows]
                current=bus.get("local_stop_id")
                progress=next((i for i,item in enumerate(sequence) if item["local_stop_id"]==current),None)
                if progress is None and bus.get("current_stop_sequence") is not None:
                    progress=max(0,int(bus["current_stop_sequence"])-1)
            if sequence:
                target_ids={item.id for item in stops}
                target_index=next((i for i,item in enumerate(sequence) if item.get("local_stop_id") in target_ids),None)
                if bus.get("source")==NAMMA_SOURCE:
                    next_stop=bus.get("next_stop_id")
                    progress=next((i for i,item in enumerate(sequence) if item.get("live_stop_id")==next_stop),None)
                    bus["next_stop_direction_verified"]=progress is not None
                if target_index is not None and progress is not None:
                    if target_index<progress:
                        bus["direction_status"]="already_passed"
                        bus["stops_away"]=0
                        passed_count+=1
                    else:
                        bus["stops_away"]=max(0,target_index-progress)
                        if bus.get("local_route_id") and sequence and bus.get("next_stop_eta_value") is None:
                            local_ids=[item.get("local_stop_id") for item in sequence]
                            estimate=self._scheduled_running_estimate(bus["local_route_id"],local_ids,
                                progress,target_index)
                            if estimate is not None:
                                bus["estimate_minutes_from_timetable"]=estimate
                                bus["estimate_basis"]="full scheduled running time from the previous GTFS stop; exact bus position within that segment is unknown"
                                bus["estimated_not_live"]=True
                        identity=bus.get("vehicle_id") or bus.get("registration")
                        if identity:
                            history=self._vehicle_progress_history[(str(identity),str(stop.id))]
                            now_tick=time.monotonic()
                            if history and 0 < now_tick-history[-1][0] <= 120 and progress>history[-1][1] and progress<=target_index:
                                bus["direction_status"]="approaching"
                            history.append((now_tick,progress))
                    bus["direction_evidence"]="live next-stop/current-stop index compared with verified ordered GTFS sequence"
            exact_routes=GTFSVariantIndex.exact_map_from_registry(self.registry)
            exact_stops={str(live_id):str(item["local_id"]) for live_id,item in self.registry.stops.items()
                if isinstance(item,dict) and item.get("confidence")=="VERIFIED" and item.get("local_id")}
            if bus.get("source")==NAMMA_SOURCE and sequence:
                exact_routes={**exact_routes,str(bus.get("route_id")):str(route_map.get("local_route_id"))}
                exact_stops.update({str(item["live_stop_id"]):str(item["local_stop_id"])
                    for item in sequence if item.get("live_stop_id") and item.get("local_stop_id")})
            variant_match=self._get_variant_matcher().match(bus,now=self.now_fn(),
                exact_live_route_map=exact_routes,exact_live_stop_map=exact_stops)
            observation_time=result.get("retrieved_at") or self.now_fn()
            if isinstance(observation_time,str):
                try: observation_time=datetime.fromisoformat(observation_time.replace("Z","+00:00"))
                except ValueError: observation_time=self.now_fn()
            eta_calibration=self.eta_calibrator.observe(
                str(bus.get("vehicle_id") or bus.get("registration") or "") or None,
                bus.get("next_stop_eta_value"),observation_time)
            bus["next_stop_eta_calibration"]=eta_calibration
            bus["next_stop_eta_unit"]=eta_calibration.get("unit") if eta_calibration.get("status")=="confirmed" else None
            if eta_calibration.get("unit")=="timestamp" and eta_calibration.get("value_at"):
                bus["next_stop_eta_at"]=eta_calibration["value_at"]
            bus["variant_match"]=variant_match
            bus["remaining_variant_count"]=len(variant_match.get("remaining_candidates",[]))
            bus["variant_confidence"]=variant_match.get("confidence")
            bus["direction_matched_to_gtfs"]=bool(variant_match.get("gps_fresh") and
                variant_match.get("direction_verified") and
                len(variant_match.get("remaining_candidates",[]))==1)
            bus["live_label"]=("LIVE_VERIFIED" if variant_match.get("gps_fresh") and
                variant_match.get("confidence")=="verified_direction" and
                len(variant_match.get("remaining_candidates",[]))==1 else
                "LIVE_ROUTE" if variant_match.get("gps_fresh") and variant_match.get("remaining_candidates") else
                "SCHEDULED")
            # A normalized route label can identify candidate timetable patterns
            # without identifying which direction this particular vehicle takes.
            # Report that distinction instead of claiming no GTFS pattern matched.
            if (route_map.get("confidence")!="VERIFIED" and
                    variant_match.get("remaining_candidates")):
                candidate_variants=variant_match["remaining_candidates"]
                is_direction_verified=(len(candidate_variants)==1 and
                    variant_match.get("confidence")=="verified_direction" and
                    variant_match.get("direction_verified"))
                bus["journey_check"]={
                    "status":"variant_match_direction_verified" if is_direction_verified else
                        "variant_candidates_direction_unverified",
                    "message":(
                        "Fresh GPS and direction evidence identify one GTFS timetable pattern; checking scheduled connections."
                        if is_direction_verified else
                        f"The live route label matches {len(candidate_variants)} GTFS timetable pattern(s), "
                        "but this feed record does not verify the vehicle's direction. "
                        "A live transfer itinerary cannot be confirmed until direction is known."
                    ),
                    "candidate_variants":[{
                        "route_id":item.get("route_id"),
                        "route_label":item.get("short_name"),
                        "direction_id":item.get("direction_id"),
                        "pattern_start":(item.get("ordered_stop_names") or [None])[0],
                        "pattern_end":(item.get("ordered_stop_names") or [None])[-1],
                    } for item in candidate_variants],
                    "direction_verified":False,
                }
            if bus.get("direction_status")=="already_passed" and not include_passed:
                continue
            visible_buses.append(bus)
        result["buses"]=visible_buses
        result["buses"].sort(key=lambda bus:(0 if bus.get("direction_status")=="approaching" else
            1 if bus.get("direction_status")=="direction_unverified" else 2,
            bus.get("distance_to_stop_m",10**9),bus.get("gps_age_seconds",10**9),bus.get("route_name") or ""))
        result["stop"]=_stop(stop)
        result["radius_m"]=int(result.get("search_radius_m",radius_m))
        result["passed_buses_hidden_count"]=0 if include_passed else passed_count
        result["include_passed"]=include_passed
        result["distance_type"]="straight_line_from_stop_coordinates"
        if not result.get("buses") and result.get("status") in {"empty", "available"}:
            if passed_count:
                result["empty_message"]="Live vehicles were reported nearby but had already passed this stop; they are hidden unless requested."
            else:
                result["status"]="empty"
                result["empty_message"]="No live bus was reported within the checked radius. This does not mean no bus is operating."
        result["caveats"]=["An empty live list means no live bus was reported, not that no bus is operating.",
            "Only exact source identifiers are coalesced across feeds.",
            "Direction stays unverified unless the vehicle can be placed on a matching ordered GTFS route.",
            "Distance is straight-line GPS distance, not walking distance."]
        return result

    def live_health(self) -> dict[str, Any]:
        return {**self.live_request_budget.health(),
            "configured_order":self.live_source_selector.order,
            "enabled_sources":sorted(self.live_sources),
            "note":"Health metrics reflect calls made by this process; no live-source request is made by this endpoint."}

    def vehicles_on_route(self, local_route_id: str) -> dict[str, Any]:
        if not self.live_enabled:
            return {"status": "disabled", "data_type": "live_only", "route_id": local_route_id, "vehicles": []}
        if self.namma_live_service is not None:
            return {"status":"unavailable","classification":"scheduled",
                "route_id":local_route_id,"vehicles":[],"source":NAMMA_SOURCE,
                "error":"A journey direction is required to discover and verify the live route ID."}
        live_id = self.registry.live_route_id(local_route_id)
        if not live_id:
            return {"status": "unmapped_route", "route_id": local_route_id, "vehicles": []}
        now_utc = to_ist(self.now_fn()).astimezone(timezone.utc)
        snapshot = self.live_cache.get()
        feeds = snapshot["vehicles"]
        health = snapshot.get("status")
        if health and (health.status != "available" or not self._is_feed_timestamp_fresh(health.generated_at, now_utc)):
            health_status = "unavailable" if health.status == "unavailable" else "stale"
            return {"status": health_status, "classification": "unavailable", "data_type": "live_only", "route_id": local_route_id,
                    "live_route_id": live_id, "source": feeds.source,
                    "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                    "retrieved_at": feeds.retrieved_at.isoformat(), "vehicles": [],
                    "error": health.error or ("stale_feed_health" if health_status == "stale" else "feed_health_check_failed")}
        if feeds.status != "available" or not self._is_feed_timestamp_fresh(feeds.feed_timestamp, now_utc):
            feed_status = "stale" if feeds.status == "available" else feeds.status
            return {"status": feed_status, "classification": "unavailable", "data_type": "live_only", "route_id": local_route_id,
                    "live_route_id": live_id, "source": feeds.source,
                    "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                    "retrieved_at": feeds.retrieved_at.isoformat(), "vehicles": [],
                    "error": feeds.error or ("stale_feed_header" if feed_status == "stale" else None)}
        records = [r for r in feeds.records if isinstance(r, LiveVehicle) and r.route_id == live_id and self._is_vehicle_fresh(r, now_utc)]
        return {"status": feeds.status,
                "classification": "live" if records else "unavailable",
                "data_type": "live_gtfs_realtime", "route_id": local_route_id,
                "live_route_id": live_id, "source": feeds.source,
                "feed_timestamp": feeds.feed_timestamp.isoformat() if feeds.feed_timestamp else None,
                "retrieved_at": feeds.retrieved_at.isoformat(), "request_metadata": feeds.request_metadata,
                "feed_health": {"status": health.status if health else "not_checked",
                                "ok": health.ok if health else None,
                                "retrieved_at": health.retrieved_at.isoformat() if health else None},
                "vehicles": [self._as_model(r) for r in records], "error": feeds.error}

    def scheduled_search(self, origin: str, destination: str, *, limit: int = 10, max_transfers: int = 2,
                         max_transfer_wait_seconds: int = 1800,max_walk_m: int = 600,
                         via_stop: str | None = None):
        return self.search(origin, destination, scheduled_only=True, limit=limit, max_transfers=max_transfers,
            max_transfer_wait_seconds=max_transfer_wait_seconds,max_walk_m=max_walk_m,via_stop=via_stop)


def make_default_service() -> JourneyService:
    root = Path(__file__).resolve().parents[2]
    db = os.getenv("BMTC_DATABASE", str(root / "data/bmtc.sqlite"))
    map_path = os.getenv("BMTC_ID_MAP", str(root / "data/mappings/reclaim_city_ids.json"))
    # Warm the route-pattern index once during application startup. Unit tests
    # that construct JourneyService directly may inject or lazily create it.
    variant_matcher=VehicleVariantMatcher(GTFSVariantIndex(db))
    try:
        live_timeout=max(1.0,min(10.0,float(os.getenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS","5"))))
    except ValueError:
        live_timeout=5.0
    return JourneyService(db, IdRegistry(map_path),
        live_enabled=os.getenv("BMTC_LIVE_ENABLED", "true").casefold() == "true",
        variant_matcher=variant_matcher,
        reclaim_departures_client=ReclaimCityDeparturesClient(timeout_seconds=live_timeout))
