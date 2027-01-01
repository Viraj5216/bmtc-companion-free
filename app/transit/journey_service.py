"""Live-aware enrichment around the deterministic SQLite GTFS planner."""
from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
import json
import logging
import math
import os
import re
import sqlite3
from app.transit.database import connect_timetable
import threading
import time
from functools import lru_cache
from collections import OrderedDict, defaultdict, deque
from copy import deepcopy
from pathlib import Path
from typing import Any

from app.integrations.reclaim_city.client import ReclaimCityClient
from app.integrations.reclaim_city.departures import ReclaimCityDeparturesClient
from app.integrations.reclaim_city.schemas import FeedResult, FeedStatus, LiveArrival, LiveVehicle
from app.integrations.live_sources import LiveSourceSelector, ReclaimCitySource, RequestBudget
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

from app.transit.journey_helpers import _stop, _duration_seconds
from app.transit.journey_ranking import (
    option_journey_type, rank_live_options, LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS,
    merge_live_options as merge_live_options, drop_pointless_transfers as drop_pointless_transfers,
    pick_distinct_routes as pick_distinct_routes,
)
from app.transit.live_matching import (
    LiveJourneyMatching, route_gets_closer as route_gets_closer,
    MAX_LIVE_FEED_AGE_SECONDS as MAX_LIVE_FEED_AGE_SECONDS,
    MAX_LIVE_RECORD_AGE_SECONDS as MAX_LIVE_RECORD_AGE_SECONDS,
    MAX_PASSED_ARRIVAL_SECONDS as MAX_PASSED_ARRIVAL_SECONDS,
    MIN_LIVE_MULTILEG_BUDGET_SECONDS as MIN_LIVE_MULTILEG_BUDGET_SECONDS,
    MOVING_AWAY_TOLERANCE_M as MOVING_AWAY_TOLERANCE_M,
)

logger = logging.getLogger(__name__)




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

    def peek(self) -> dict[str, FeedResult] | None:
        """Use an already fresh snapshot without waiting for network I/O."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._snapshot if time.monotonic() < self._expires else None
        finally:
            self._lock.release()


class JourneyService(LiveJourneyMatching):
    def __init__(self, database: str, registry: IdRegistry, live_cache: LiveSnapshotCache | None = None,
                 *, live_enabled: bool = True, now_fn=None,
                 reclaim_city_cache: LiveSnapshotCache | None = None,
                 reclaim_departures_client: ReclaimCityDeparturesClient | None = None,
                 variant_matcher: VehicleVariantMatcher | None = None):
        self.database = database
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        self.planner = Planner(database, now_fn=self.now_fn)
        self.multileg_planner=RoundBasedPlanner(self.planner)
        self.registry = registry
        self.live_request_budget = RequestBudget()
        # Reclaim City supplies both vehicle positions and route-level stop
        # arrivals. A shared snapshot cache avoids redundant feed requests.
        self.live_cache = live_cache
        self.reclaim_city_cache = reclaim_city_cache
        self.live_enabled = live_enabled
        self.reclaim_departures_client = reclaim_departures_client
        if self.reclaim_departures_client is not None:
            self.reclaim_departures_client.request_budget = self.live_request_budget
        if reclaim_city_cache is not None and hasattr(reclaim_city_cache.client,"request_budget"):
            reclaim_city_cache.client.request_budget=self.live_request_budget
        self.live_sources = {}
        if reclaim_city_cache is not None:
            self.live_sources["reclaim_city"] = ReclaimCitySource(reclaim_city_cache, registry, database)
        self.live_source_selector = LiveSourceSelector(self.live_sources, self.live_request_budget)
        self._vehicle_progress_history = defaultdict(lambda: deque(maxlen=3))
        self._route_patterns=lru_cache(maxsize=24)(self._load_route_patterns)
        self._trip_schedules=lru_cache(maxsize=12)(self._load_trip_schedules)
        self._variant_lock=threading.Lock()
        self._reclaim_direction_cache: dict[tuple[str, str, tuple[str, ...]], list[dict[str, str]] | None] = {}
        self._reclaim_direction_reject_cache: dict[tuple[str, str, tuple[str, ...]], str] = {}
        self._route_short_names_cache: list[tuple[str, str]] | None = None
        self.variant_matcher=variant_matcher
        self.eta_calibrator=EtaUnitCalibrator()
        self._stop_arrivals_cache: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
        self._stop_arrivals_lock = threading.RLock()
        self._stop_arrivals_inflight: dict[tuple[str, ...], threading.Lock] = {}
        self._scheduled_candidates_cache: OrderedDict[tuple, tuple] = OrderedDict()
        self._scheduled_candidates_lock = threading.Lock()

    def _get_variant_matcher(self) -> VehicleVariantMatcher:
        if self.variant_matcher is None:
            with self._variant_lock:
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

    def _load_route_patterns(self, route_id: str) -> list[list[tuple[int, str]]]:
        with connect_timetable(self.database) as db:
            rows = db.execute("""select st.trip_id,st.seq,st.stop_id from stop_times st
                join trips t on t.trip_id=st.trip_id where t.route_id=? order by st.trip_id,st.seq""", (route_id,))
            grouped: dict[str, list[tuple[int, str]]] = {}
            for trip_id, seq, stop_id in rows:
                grouped.setdefault(trip_id, []).append((int(seq), stop_id))
        unique = {tuple(pairs) for pairs in grouped.values() if pairs}
        return [list(pairs) for pairs in unique]

    def _load_trip_schedules(self, route_id: str):
        with connect_timetable(self.database) as db:
            rows=db.execute("""SELECT t.trip_id,st.stop_id,st.arrival,st.departure
                FROM trips t JOIN stop_times st ON st.trip_id=t.trip_id
                WHERE t.route_id=? ORDER BY t.trip_id,st.seq""", (route_id,))
            grouped: dict[str,list[tuple[str,str | None,str | None]]] = {}
            for trip_id,stop_id,arrival,departure in rows:
                grouped.setdefault(str(trip_id),[]).append((str(stop_id),arrival,departure))
        return list(grouped.values())

    def _scheduled_running_estimate(self, route_id: str, stop_ids: list[str],
                                    next_index: int, target_index: int,
                                    *, start_index: int | None = None) -> int | None:
        """A clearly-labelled timetable estimate; never presented as live ETA."""
        if target_index < next_index or not stop_ids:
            return None
        samples=[]
        for rows in self._trip_schedules(route_id):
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
        with connect_timetable(self.database) as db:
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


    def _scheduled_candidates(self, origin: str, destination: str, *, now: datetime,
                              requested_time: bool, include_transfers: bool, direct_limit: int,
                              max_transfers: int, transfer_wait: int, max_walk_m: int):
        """Reuse static timetable search briefly while live matching runs independently."""
        key=(origin,destination,now.date(),now.isoformat() if requested_time else None,
             include_transfers,direct_limit,max_transfers,transfer_wait,max_walk_m)
        tick=time.monotonic()
        with self._scheduled_candidates_lock:
            cached=self._scheduled_candidates_cache.get(key)
            if cached and tick-cached[0]<30 and now>=cached[1]:
                _,_,direct,transfers,stats,relaxed,truncated=cached
                def upcoming(journey):
                    return not journey.departure_at or datetime.fromisoformat(journey.departure_at)>=now
                current_direct=[item for item in direct if upcoming(item)]
                current_transfers=[item for item in transfers if upcoming(item)]
                if current_direct or current_transfers or not (direct or transfers):
                    self._scheduled_candidates_cache.move_to_end(key)
                    return current_direct,current_transfers,deepcopy(stats),relaxed,truncated
            if cached:
                self._scheduled_candidates_cache.pop(key,None)

        direct_candidates=self.planner.direct_journeys(origin,destination,limit=direct_limit+1,now=now)
        truncated=len(direct_candidates)>direct_limit
        direct=direct_candidates[:direct_limit]
        transfers=[]
        stats={}
        relaxed=False
        if include_transfers and max_transfers>=1:
            durations=[value for item in direct if (value:=_duration_seconds(item)) is not None]
            horizon=int(min(durations)*1.5+20*60) if durations else 6*60*60
            candidates,stats=self.multileg_planner.search(origin,destination,now=now,
                max_transfers=max_transfers,max_transfer_wait_seconds=transfer_wait,
                max_walk_m=max_walk_m,max_walks=1,max_journey_seconds=horizon)
            transfers.extend(item for item in candidates if item.transfers>0)
            if not direct and not transfers and transfer_wait<2700:
                candidates,fallback_stats=self.multileg_planner.search(origin,destination,now=now,
                    max_transfers=max_transfers,max_transfer_wait_seconds=2700,max_walk_m=max_walk_m,
                    max_walks=1,max_journey_seconds=horizon)
                transfers.extend(item for item in candidates if item.transfers>0)
                if transfers:
                    stats={**fallback_stats,"relaxed_wait_fallback":True}
                    relaxed=True
        with self._scheduled_candidates_lock:
            self._scheduled_candidates_cache[key]=(tick,now,tuple(direct),tuple(transfers),deepcopy(stats),relaxed,truncated)
            self._scheduled_candidates_cache.move_to_end(key)
            while len(self._scheduled_candidates_cache)>64:
                self._scheduled_candidates_cache.popitem(last=False)
        return direct,transfers,stats,relaxed,truncated

    def search(self, origin: str, destination: str, *, include_transfers: bool = True,
               scheduled_only: bool = False, limit: int = 200, return_limit: int = 10,
               max_transfers: int = 2, max_transfer_wait_seconds: int = 1800,
               max_walk_m: int = 600, via_stop: str | None = None,
               departure_at: datetime | str | None = None) -> dict[str, Any]:
        search_started = time.monotonic()
        try:
            overall_budget = max(1.0, min(19.0, float(os.getenv("BMTC_JOURNEY_DEADLINE_SECONDS", "12"))))
        except ValueError:
            overall_budget = 12.0
        deadline = search_started + overall_budget
        checked_at = to_ist(self.now_fn())
        now_ist = checked_at
        if departure_at is not None:
            try:
                if isinstance(departure_at, str) and "T" not in departure_at:
                    raise ValueError("departure_at must include both a date and time")
                requested = datetime.fromisoformat(departure_at.replace("Z", "+00:00")) if isinstance(departure_at, str) else departure_at
            except ValueError as exc:
                raise ValueError("departure_at must be an ISO-8601 date and time") from exc
            now_ist = to_ist(requested)
            if now_ist < checked_at:
                raise ValueError("departure_at must be now or in the future in Asia/Kolkata")
            # A requested future departure is a timetable query. Current live
            # positions and ETAs cannot predict service at that future time.
            scheduled_only = True
        max_transfers=max(0,min(3,int(max_transfers)))
        preferred_transfer_wait=min(1800,max(0,int(max_transfer_wait_seconds)))
        origins=self.planner._resolve_stop_group(origin)
        destinations=self.planner._resolve_stop_group(destination)
        via_groups={self.planner.stop_group_key(stop.id) for stop in self.planner._resolve_stop_group(via_stop)} if via_stop else set()
        # The stop board is the cheapest live source for a journey. Do not
        # download the city-wide GPS and trip feeds on every cold search.
        live_enabled=self.live_enabled and not scheduled_only
        snapshot=None
        if self.live_cache and live_enabled:
            snapshot=(self.live_cache.peek() if self.reclaim_departures_client
                      else self.live_cache.get())
        live_direct=(self._discover_live_journeys(origins,destinations,snapshot,now_ist)
                     if snapshot and not self.reclaim_departures_client else [])
        live_stop_board={"arrivals":[]}
        if (self.live_cache or self.reclaim_departures_client) and self.live_enabled and not scheduled_only:
            try:
                # Journey checks are destination-specific; never mutate the
                # shared stop-board cache while decorating this response.
                live_stop_board=deepcopy(self.arrivals_at(origin))
            except Exception:
                live_stop_board={"arrivals":[]}
        nearby_live={"status":"not_requested","buses":[]}
        if (self.reclaim_city_cache or self.reclaim_departures_client or self.live_cache) and self.live_enabled and not scheduled_only:
            # Load the route ETA board first. If it already contains a fresh,
            # exact route-to-GTFS mapping for this boarding stop, combine it
            # with the nearby Reclaim GPS records for live-first options.
            nearby_live=(self.nearby_live_buses_at_stop(origin, snapshot=snapshot)
                         if self.reclaim_city_cache and snapshot and time.monotonic() < deadline
                         else {"status":"not_requested","buses":[]})
        live_continuations=[]
        live_candidates_truncated=False
        live_matching_status={"partial":False,"limit_hit":None}
        live_matching_enabled=(self.reclaim_city_cache or self.reclaim_departures_client or self.live_cache) and self.live_enabled and not scheduled_only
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
        direct_limit = min(limit, 40)
        direct,transfers,round_stats,relaxed_wait_fallback,direct_candidates_truncated=self._scheduled_candidates(
            origin,destination,now=now_ist,requested_time=departure_at is not None,
            include_transfers=include_transfers,direct_limit=direct_limit,max_transfers=max_transfers,
            transfer_wait=preferred_transfer_wait,max_walk_m=max_walk_m)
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
        returned_results,live_candidates_truncated=rank_live_options(
            live_continuations,returned_results,self.planner.stop_group_key)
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
                if via_stop:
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
                             if (self.reclaim_city_cache or self.reclaim_departures_client or self.live_cache) and not scheduled_only else item.get("live_identity_verified")
                             for item in returned_results)
        has_live_failure = any(item["live"].get("status") in {"unavailable", "stale"} for item in returned_results)
        if self.reclaim_city_cache and self.live_enabled and not scheduled_only:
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
        classification = ("route_level_live" if (self.reclaim_city_cache or self.reclaim_departures_client or self.live_cache) and live_available else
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
                "retrieved_at": checked_at.isoformat(),
                "timezone": "Asia/Kolkata", "service_date": now_ist.date().isoformat(),
                "requested_departure_at": now_ist.isoformat() if departure_at is not None else None,
                "planning_time_basis": "requested_departure" if departure_at is not None else "current_time",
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
                "note": "Reclaim City live arrivals are matched by exact compatible IDs when available, or by the feed route label and 'towards' destination when those uniquely match an ordered GTFS pattern at the selected stop. The feed does not always identify a GTFS trip. Interchange running time and onward buses use schedules, and live connections are not guaranteed."}

    def _upcoming_scheduled_at_stop(self, stops: list[Stop], now_ist: datetime, limit: int = 20) -> list[dict[str, Any]]:
        if not stops:
            return []
        stop_ids = [s.id for s in stops]
        dates = service_dates_for_window(now_ist, 7)
        window_sql, window_params = Planner._calendar_window_sql("c", dates)
        marks = ",".join("?" for _ in stop_ids)
        with connect_timetable(self.database) as db:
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
        # could independently query another live route source.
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
                    if len(self._stop_arrivals_cache)>=128:
                        now=time.monotonic()
                        self._stop_arrivals_cache={k:v for k,v in self._stop_arrivals_cache.items() if v[0]>now}
                        if len(self._stop_arrivals_cache)>=128:
                            self._stop_arrivals_cache.pop(next(iter(self._stop_arrivals_cache)))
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
                identity = item.get("registration") or item.get("vehicle_id")
                if not identity:
                    unidentified.append(item)
                    continue
                identity = re.sub(r"[^A-Z0-9]", "", str(identity).upper())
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
        if self.live_cache is None:
            return {"status":"unavailable","classification":"unavailable",
                "data_type":"scheduled_gtfs_fallback","stop":stop_info,
                "timezone":"Asia/Kolkata","retrieved_at":now_ist.isoformat(),
                "arrivals":[],"upcoming_scheduled_departures":self._upcoming_scheduled_at_stop(stops,now_ist),
                "error":"reclaim_city_feed_not_configured"}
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
                                  include_passed: bool = False, *, snapshot=None) -> dict[str, Any]:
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
            return {"status":"disabled","source":"reclaim_city","stop":_stop(stop),"buses":[],
                    "error":"Live tracking is disabled."}
        reclaim_source=self.live_sources.get("reclaim_city")
        def near_reclaim(radius):
            if snapshot is not None:
                return reclaim_source.near_stop(latitude,longitude,radius,snapshot=snapshot)
            return reclaim_source.near_stop(latitude,longitude,radius)
        result=(near_reclaim(radius_m)
                if reclaim_source else self.live_source_selector.near_stop(latitude,longitude,radius_m))
        if result.get("status") in {"empty", "available"} and not result.get("buses") and radius_m < 1200:
            wider=(near_reclaim(1200)
                   if reclaim_source else self.live_source_selector.near_stop(latitude,longitude,1200))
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
            bus["route_mapping_confidence"]="VERIFIED" if bus.get("local_route_id") else "UNMATCHED"
            if not bus.get("local_route_id"):
                bus["route_mapping_reason"]="no_exact_reclaim_route_id_mapping"
            progress=None
            sequence=[]
            if bus.get("trip_mapping")=="VERIFIED" and bus.get("local_trip_id"):
                with connect_timetable(self.database) as db:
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
                            history_key=(str(identity),str(stop.id))
                            if history_key not in self._vehicle_progress_history and len(self._vehicle_progress_history)>=2048:
                                self._vehicle_progress_history.pop(next(iter(self._vehicle_progress_history)),None)
                            history=self._vehicle_progress_history[history_key]
                            now_tick=time.monotonic()
                            if history and 0 < now_tick-history[-1][0] <= 120 and progress>history[-1][1] and progress<=target_index:
                                bus["direction_status"]="approaching"
                            history.append((now_tick,progress))
                    bus["direction_evidence"]="live next-stop/current-stop index compared with verified ordered GTFS sequence"
            exact_routes=GTFSVariantIndex.exact_map_from_registry(self.registry)
            exact_stops={str(live_id):str(item["local_id"]) for live_id,item in self.registry.stops.items()
                if isinstance(item,dict) and item.get("confidence")=="VERIFIED" and item.get("local_id")}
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
            if (bus.get("route_mapping_confidence")!="VERIFIED" and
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
        # Reclaim can return a vehicle more than once when it is attached to
        # multiple nearby stop aliases. Keep one fresh record per identity.
        unique_buses={}
        unidentified=[]
        for bus in visible_buses:
            registration=re.sub(r"[^A-Z0-9]", "", str(bus.get("registration") or "").upper())
            identity=registration or str(bus.get("vehicle_id") or "").strip()
            if not identity:
                unidentified.append(bus)
                continue
            key=identity.casefold()
            previous=unique_buses.get(key)
            if previous is None:
                unique_buses[key]=bus
                continue
            previous_route=previous.get("local_route_id") or previous.get("route_id")
            current_route=bus.get("local_route_id") or bus.get("route_id")
            if previous_route != current_route:
                previous["route_mapping_confidence"]="AMBIGUOUS"
                previous["route_mapping_reason"]="duplicate_registration_has_conflicting_route_records"
                previous["local_route_id"]=None
                previous["direction_status"]="direction_unverified"
                previous["direction_matched_to_gtfs"]=False
                previous["live_label"]="LIVE_ROUTE"
                previous_match=previous.get("variant_match") or {}
                previous["variant_match"]={**previous_match,"confidence":"ambiguous",
                    "direction_verified":False,"gps_fresh":True}
                previous["journey_check"]={"status":"route_unverified",
                    "message":"This registration appeared with conflicting live route IDs; its route and direction are not confirmed."}
            if (bus.get("gps_age_seconds",10**9),bus.get("distance_to_stop_m",10**9)) < (
                    previous.get("gps_age_seconds",10**9),previous.get("distance_to_stop_m",10**9)):
                if previous_route == current_route:
                    bus["duplicate_records_collapsed"]=previous.get("duplicate_records_collapsed",1)+1
                    unique_buses[key]=bus
            else:
                previous["duplicate_records_collapsed"]=previous.get("duplicate_records_collapsed",1)+1
        result["buses"]=[*unique_buses.values(),*unidentified]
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
        if self.live_cache is None:
            return {"status":"unavailable","classification":"unavailable",
                "data_type":"live_only","route_id":local_route_id,"vehicles":[],
                "source":"reclaim_city","error":"reclaim_city_feed_not_configured"}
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

    def scheduled_search(self, origin: str, destination: str, *, limit: int = 40, max_transfers: int = 2,
                         max_transfer_wait_seconds: int = 1800,max_walk_m: int = 600,
                         via_stop: str | None = None,departure_at: datetime | str | None = None):
        return self.search(origin, destination, scheduled_only=True, limit=limit, max_transfers=max_transfers,
            max_transfer_wait_seconds=max_transfer_wait_seconds,max_walk_m=max_walk_m,via_stop=via_stop,
            departure_at=departure_at)


def make_default_service() -> JourneyService:
    root = Path(__file__).resolve().parents[2]
    db = os.getenv("BMTC_DATABASE", str(root / "data/bmtc.sqlite"))
    map_path = os.getenv("BMTC_ID_MAP", str(root / "data/mappings/reclaim_city_ids.json"))
    # The route-pattern index is large. JourneyService builds it on the first
    # live lookup, after the web process has started and Render can retire the
    # previous instance.
    try:
        live_timeout=max(1.0,min(10.0,float(os.getenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS","5"))))
    except ValueError:
        live_timeout=5.0
    live_cache=LiveSnapshotCache()
    return JourneyService(db, IdRegistry(map_path),
        live_enabled=os.getenv("BMTC_LIVE_ENABLED", "true").casefold() == "true",
        live_cache=live_cache,
        reclaim_city_cache=live_cache,
        reclaim_departures_client=ReclaimCityDeparturesClient(timeout_seconds=live_timeout))
