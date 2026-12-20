"""Round-based, time-feasible GTFS search for two or more bus legs.

The static walk-group index is warmed by Planner at process startup. Timetable
rows are read through stop/trip indexes and memoized only for the stops and
trips touched during one request, avoiding a several-hundred-megabyte Python
copy of the complete GTFS feed.
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import os
import time as clocktime
from typing import Any

from app.transit.models import Journey, JourneyLeg, Stop
from app.transit.planner import IST, WEEKDAY_COLUMNS, parse_gtfs_time, service_dates_for_window, to_ist


@dataclass(frozen=True)
class Departure:
    trip_id: str
    route_id: str
    route_name: str
    service_id: str
    sequence: int
    departure_text: str
    service_date: date
    departure_at: datetime


@dataclass(frozen=True)
class TripStop:
    sequence: int
    stop: Stop
    arrival_text: str
    departure_text: str


@dataclass(frozen=True)
class Label:
    stop_id: str
    arrival_at: datetime
    legs: tuple[JourneyLeg, ...]
    transfer_details: tuple[dict[str, Any], ...]
    visited_groups: frozenset[str]
    walked: bool
    walk_meters: int


class RoundBasedPlanner:
    """Expand feasible scheduled trips by number of boardings, with dominance pruning."""
    def __init__(self, planner, *, candidate_cap: int | None = None):
        self.planner=planner
        if candidate_cap is None:
            try: candidate_cap=int(os.getenv("BMTC_ROUND_CANDIDATE_CAP","3000"))
            except ValueError: candidate_cap=3000
        self.candidate_cap=max(100,min(100000,candidate_cap))
        try: self.time_budget_seconds=max(0.05,min(30.0,float(os.getenv("BMTC_SEARCH_TIME_BUDGET_SECONDS","2.0"))))
        except ValueError: self.time_budget_seconds=2.0

    def search(self, origin: str, destination: str, *, now: datetime, max_transfers: int,
               max_transfer_wait_seconds: int=1800, max_walk_m: int=600,
               max_walks: int=1, max_journey_seconds: int=21600,
               start_points: list[tuple[str,datetime,bool,int]] | None = None,
               time_budget_seconds: float | None = None) -> tuple[list[Journey],dict[str,Any]]:
        started_at=clocktime.monotonic()
        try:
            budget_seconds=(self.time_budget_seconds if time_budget_seconds is None else
                max(0.0,min(30.0,float(time_budget_seconds))))
        except (TypeError,ValueError):
            budget_seconds=self.time_budget_seconds
        deadline=started_at+budget_seconds
        now_ist=to_ist(now)
        if max_transfers<1 and not start_points:
            return [],{"rounds":0,"candidate_cap":self.candidate_cap,"candidate_truncated":False,
                "time_budget_seconds":budget_seconds,"time_budget_exceeded":False,"limit_hit":None}
        if budget_seconds<=0:
            return [],{"rounds":0,"candidate_cap":self.candidate_cap,"candidate_truncated":False,
                "time_budget_seconds":budget_seconds,"time_budget_exceeded":True,
                "limit_hit":"time_budget_seconds"}
        if max_walk_m not in {300,600,900}:
            raise ValueError("max_walk_m must be 300, 600 or 900")
        max_transfers=max(0,min(3,int(max_transfers)))
        origins=self.planner._resolve_stop_group(origin) if start_points is None else []
        if start_points:
            stop_ids=list(dict.fromkeys(str(item[0]) for item in start_points))
            marks=",".join("?" for _ in stop_ids)
            with self.planner._db() as db:
                rows=db.execute(f"SELECT stop_id,name,lat,lon FROM stops WHERE stop_id IN ({marks})",stop_ids).fetchall()
            by_id={str(row["stop_id"]):Stop(str(row["stop_id"]),str(row["name"]),row["lat"],row["lon"]) for row in rows}
            if set(stop_ids)!=set(by_id):
                return [],{"rounds":0,"candidate_cap":self.candidate_cap,"candidate_truncated":False,
                    "time_budget_seconds":budget_seconds,"time_budget_exceeded":False,
                    "limit_hit":None,"error":"start_point_stop_missing"}
            # The first departure window is relative to each supplied transfer
            # stop, not to the original journey start.
            start_points=[(stop_id,to_ist(at),walked,int(meters)) for stop_id,at,walked,meters in start_points]
            now_ist=min(now_ist,min(item[1] for item in start_points))
            origins=[by_id[stop_id] for stop_id in stop_ids]
        destinations=self.planner._resolve_stop_group(destination)
        destination_ids={stop.id for stop in destinations}
        destination_groups={self.planner.stop_group_key(stop.id) for stop in destinations}
        # A 90-minute first-departure window plus bounded transfer waits can
        # touch the previous service date (GTFS 24:xx trips), today and
        # tomorrow. Loading a full ten-day schedule for every transfer stop
        # adds work without producing an eligible first leg.
        dates=service_dates_for_window(now_ist,1)
        with self.planner._db() as db:
            calendars={row["service_id"]:row for row in db.execute("SELECT * FROM service_calendar")}
            departures_by_stop: dict[tuple[str,int,int],list[Departure]]={}
            departure_times_by_stop: dict[tuple[str,int,int],list[datetime]]={}
            trip_cache: dict[str,list[TripStop]]={}

            active_cache: dict[tuple[str,date],bool]={}
            def active(service_id: str, service_date: date) -> bool:
                key=(service_id,service_date)
                if key in active_cache: return active_cache[key]
                row=calendars.get(service_id)
                if row is None:
                    active_cache[key]=False
                    return False
                stamp=service_date.strftime("%Y%m%d")
                result=bool(row[WEEKDAY_COLUMNS[service_date.weekday()]]) and row["start_date"]<=stamp<=row["end_date"]
                active_cache[key]=result
                return result

            def departures(stop_id: str, window_start: datetime, window_end: datetime) -> list[Departure]:
                cache_key=(stop_id,int(window_start.timestamp()),int(window_end.timestamp()))
                cached=departures_by_stop.get(cache_key)
                if cached is not None: return cached
                found=[]
                for service_date in dates:
                    base=datetime.combine(service_date,time.min,IST)
                    low_seconds=(window_start-base).total_seconds()
                    high_seconds=(window_end-base).total_seconds()
                    if high_seconds<0 or low_seconds>4*24*3600: continue
                    low_text=f"{max(0,int(low_seconds))//3600:02d}:{(max(0,int(low_seconds))%3600)//60:02d}:{max(0,int(low_seconds))%60:02d}"
                    high=max(0,int(high_seconds))
                    high_text=f"{high//3600:02d}:{(high%3600)//60:02d}:{high%60:02d}"
                    rows=db.execute("""SELECT st.trip_id,st.seq,COALESCE(NULLIF(st.departure,''),st.arrival) departure,
                    t.route_id,t.service_id,COALESCE(NULLIF(r.short_name,''),r.long_name) route_name
                    FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id
                    JOIN routes r ON r.route_id=t.route_id WHERE st.stop_id=?
                    AND COALESCE(NULLIF(st.departure,''),st.arrival)>=?
                    AND COALESCE(NULLIF(st.departure,''),st.arrival)<=?""",(stop_id,low_text,high_text)).fetchall()
                    for row in rows:
                        offset=parse_gtfs_time(row["departure"])
                        if offset is None: continue
                        if not active(row["service_id"],service_date): continue
                        at=base+offset
                        if not window_start<=at<=window_end: continue
                        found.append(Departure(row["trip_id"],row["route_id"],row["route_name"] or row["route_id"],
                            row["service_id"],int(row["seq"]),row["departure"],service_date,at))
                found.sort(key=lambda event:(event.departure_at,event.route_id,event.trip_id,event.sequence))
                departures_by_stop[cache_key]=found
                departure_times_by_stop[cache_key]=[event.departure_at for event in found]
                return found

            def trip_stops(trip_id: str) -> list[TripStop]:
                cached=trip_cache.get(trip_id)
                if cached is not None: return cached
                rows=db.execute("""SELECT st.seq,s.stop_id,s.name,s.lat,s.lon,st.arrival,st.departure
                    FROM stop_times st JOIN stops s ON s.stop_id=st.stop_id
                    WHERE st.trip_id=? ORDER BY st.seq""",(trip_id,)).fetchall()
                result=[TripStop(int(row["seq"]),Stop(row["stop_id"],row["name"],row["lat"],row["lon"]),
                    row["arrival"] or row["departure"] or "",row["departure"] or row["arrival"] or "") for row in rows]
                trip_cache[trip_id]=result
                return result

            signature_cache: dict[tuple[str,datetime,bool,int,str],frozenset[tuple]]={}
            def feasible_next_events(label: Label) -> frozenset[tuple]:
                """Exact next-boarding signature used for safe time-dependent dominance."""
                previous_trip=label.legs[-1].trip_id if label.legs else ""
                key=(label.stop_id,label.arrival_at,label.walked,label.walk_meters,previous_trip)
                if key in signature_cache: return signature_cache[key]
                found=set()
                for stop_id,distance,is_walk in self.planner.walk_connections(label.stop_id,max_walk_m):
                    if is_walk and (label.walked or label.walk_meters+distance>1000 or max_walks<1):
                        continue
                    walk_seconds=__import__("math").ceil(distance*1.3/1.2) if is_walk else 0
                    lower=label.arrival_at+timedelta(seconds=walk_seconds+180)
                    upper=label.arrival_at+timedelta(seconds=walk_seconds+max_transfer_wait_seconds)
                    cache_key=(stop_id,int(now_ist.timestamp()),int(journey_deadline.timestamp()))
                    events=departures(stop_id,now_ist,journey_deadline)
                    start_index=bisect_left(departure_times_by_stop[cache_key],lower)
                    for event in events[start_index:]:
                        if event.departure_at>upper: break
                        if event.trip_id!=previous_trip:
                            found.add((stop_id,event.trip_id,event.sequence,event.departure_at))
                signature=frozenset(found)
                signature_cache[key]=signature
                return signature

            destination_coordinates=[(float(stop.lat),float(stop.lon)) for stop in destinations
                if stop.lat is not None and stop.lon is not None]
            progress_cache: dict[tuple[str,int],float]={}
            def destination_progress(event: Departure) -> float:
                key=(event.trip_id,event.sequence)
                if key in progress_cache: return progress_cache[key]
                pattern=trip_stops(event.trip_id)
                start=next((i for i,item in enumerate(pattern) if item.sequence==event.sequence),len(pattern))
                distances=[self.planner._distance_m(item.stop.lat,item.stop.lon,lat,lon)
                    for item in pattern[start:] if item.stop.lat is not None and item.stop.lon is not None
                    for lat,lon in destination_coordinates]
                result=min(distances) if distances else float("inf")
                progress_cache[key]=result
                return result

            origin_events=[]
            if start_points:
                # Start-point timestamps are ready-to-board times, including
                # the three-minute change buffer and any walk to the platform.
                # Keep the overall interchange wait cap measured from the
                # scheduled live-leg arrival (walking is excluded there).
                source_wait_window=max(0,int(max_transfer_wait_seconds)-180)
                for stop_id,start_at,_,_ in start_points:
                    if max_transfer_wait_seconds>=180:
                        origin_events.extend(departures(stop_id,start_at,
                            start_at+timedelta(seconds=source_wait_window)))
            else:
                for stop in origins:
                    origin_events.extend(departures(stop.id,now_ist,now_ist+timedelta(days=2)))
            if not origin_events:
                return [],{"rounds":0,"candidate_cap":self.candidate_cap,"candidate_truncated":False,
                    "time_budget_seconds":budget_seconds,
                    "time_budget_exceeded":clocktime.monotonic()>=deadline,
                    "limit_hit":"time_budget_seconds" if clocktime.monotonic()>=deadline else None,
                    "departure_window_end":None,"events_loaded":sum(map(len,departures_by_stop.values()))}
            earliest=min(event.departure_at for event in origin_events)
            departure_deadline=(max(to_ist(start_at)+timedelta(seconds=source_wait_window)
                for _,start_at,_,_ in start_points) if start_points else earliest+timedelta(minutes=90))
            journey_deadline=departure_deadline+timedelta(seconds=max(0,int(max_journey_seconds)))
            if start_points:
                frontier=[Label(stop_id,start_at,(),(),frozenset({self.planner.stop_group_key(stop_id)}),walked,meters)
                    for stop_id,start_at,walked,meters in start_points]
            else:
                frontier=[Label(stop.id,now_ist,(),(),frozenset({self.planner.stop_group_key(stop.id)}),False,0)
                    for stop in origins]
            candidates: dict[tuple,Journey]={}
            stats={"rounds":0,"candidate_cap":self.candidate_cap,"candidate_truncated":False,
            "time_budget_seconds":budget_seconds,"time_budget_exceeded":False,"limit_hit":None,
                "labels_generated":0,"labels_pruned":0,"labels_peak":len(frontier),
                "events_examined":0,
                "departure_window_start":earliest.isoformat(),"departure_window_end":departure_deadline.isoformat()}
            per_round_seen: dict[tuple,list[Label]]={}
            for round_index in range(max_transfers+1):
                if clocktime.monotonic()>=deadline:
                    stats["time_budget_exceeded"]=True; stats["limit_hit"]="time_budget_seconds"; break
                if not frontier: break
                stats["rounds"]=round_index+1
                next_frontier=[]
                for label in frontier:
                    if clocktime.monotonic()>=deadline:
                        stats["time_budget_exceeded"]=True; stats["limit_hit"]="time_budget_seconds"; break
                    initial=not label.legs
                    connections=([(label.stop_id,0,False)] if initial else
                        self.planner.walk_connections(label.stop_id,max_walk_m))
                    for board_stop_id,distance_m,is_walk in connections:
                        current_group=self.planner.stop_group_key(label.stop_id)
                        board_group=self.planner.stop_group_key(board_stop_id)
                        # A short walk may connect platforms, but it must not
                        # send a passenger back to an already visited stop
                        # group (commonly the journey's original stop).
                        if not initial and board_group in label.visited_groups and board_group!=current_group:
                            continue
                        if is_walk and (label.walked or label.walk_meters+distance_m>1000 or max_walks<1):
                            continue
                        walk_seconds=__import__("math").ceil(distance_m*1.3/1.2) if is_walk else 0
                        lower=(label.arrival_at if initial and start_points else
                            now_ist if initial else label.arrival_at+timedelta(seconds=walk_seconds+180))
                        upper=(label.arrival_at+timedelta(seconds=source_wait_window) if initial and start_points else
                            departure_deadline if initial else label.arrival_at+timedelta(seconds=walk_seconds+max_transfer_wait_seconds))
                        events=departures(board_stop_id,now_ist,journey_deadline)
                        cache_key=(board_stop_id,int(now_ist.timestamp()),int(journey_deadline.timestamp()))
                        start=bisect_left(departure_times_by_stop[cache_key],lower)
                        eligible_events=[]
                        for event in events[start:]:
                            if event.departure_at>upper: break
                            if initial and event.departure_at>departure_deadline: break
                            eligible_events.append(event)
                        if initial:
                            # The transfer search is candidate-capped. Spend
                            # that budget first on trip directions whose actual
                            # ordered GTFS stops progress toward the requested
                            # destination; this changes search order only.
                            eligible_events.sort(key=lambda item:(destination_progress(item),item.departure_at,
                                item.route_id,item.trip_id,item.sequence))
                        for event in eligible_events:
                            if clocktime.monotonic()>=deadline:
                                stats["time_budget_exceeded"]=True; stats["limit_hit"]="time_budget_seconds"; break
                            stats["events_examined"]+=1
                            if stats["events_examined"]>self.candidate_cap:
                                stats["candidate_truncated"]=True
                                stats["limit_hit"]="candidate_cap"
                                break
                            pattern=trip_stops(event.trip_id)
                            if label.legs and event.trip_id==label.legs[-1].trip_id:
                                continue
                            board_index=next((i for i,item in enumerate(pattern) if item.sequence==event.sequence),None)
                            if board_index is None or board_index>=len(pattern)-1: continue
                            serves_destination=any(self.planner.stop_group_key(item.stop.id) in destination_groups
                                for item in pattern[board_index+1:])
                            departure_offset=parse_gtfs_time(event.departure_text)
                            if departure_offset is None: continue
                            base=datetime.combine(event.service_date,time.min,IST)
                            departure_at=base+departure_offset
                            leg_stops=[pattern[board_index].stop]
                            segment_groups=[]
                            seen_in_segment=set()
                            for downstream in pattern[board_index+1:]:
                                group=self.planner.stop_group_key(downstream.stop.id)
                                if group in label.visited_groups or group in seen_in_segment:
                                    break
                                seen_in_segment.add(group); segment_groups.append(group)
                                leg_stops.append(downstream.stop)
                                arrival_offset=parse_gtfs_time(downstream.arrival_text)
                                if arrival_offset is None: continue
                                arrival_at=base+arrival_offset
                                while arrival_at<departure_at: arrival_at+=timedelta(days=1)
                                leg=JourneyLeg(event.route_id,event.route_name,event.trip_id,
                                    leg_stops[0],leg_stops[-1],event.departure_text,downstream.arrival_text,
                                    departure_at.isoformat(),arrival_at.isoformat(),tuple(leg_stops),
                                    event.service_date.isoformat())
                                transfer_details=label.transfer_details
                                if label.legs:
                                    wait=(event.departure_at-label.arrival_at).total_seconds()-walk_seconds
                                    walk_minutes=__import__("math").ceil(walk_seconds/60) if walk_seconds else 0
                                    detail={"type":"walk" if is_walk else "same_stop_group",
                                        "from_stop_id":label.stop_id,"to_stop_id":board_stop_id,
                                        "from_stop_name":self.planner.stop_name(label.stop_id),
                                        "to_stop_name":self.planner.stop_name(board_stop_id),
                                        "distance_m":distance_m if is_walk else 0,"walk_minutes":walk_minutes,
                                        "walk_label":(f"Walk about {walk_minutes} min ({distance_m} m, straight-line estimate). Crossings and flyovers not verified." if is_walk else None),
                                        "hub_score":self.planner.stop_group_hub_score(board_stop_id),
                                        "hub_score_basis":"distinct GTFS routes serving this stop group",
                                        "wait_seconds":max(0,int(wait)),"minimum_change_seconds":180+walk_seconds}
                                    transfer_details=transfer_details+(detail,)
                                legs=label.legs+(leg,)
                                is_destination=downstream.stop.id in destination_ids or group in destination_groups
                                if is_destination:
                                    all_stops=[]
                                    for route_leg in legs:
                                        if all_stops and all_stops[-1].id==route_leg.stop_sequence[0].id:
                                            all_stops.extend(route_leg.stop_sequence[1:])
                                        else:
                                            all_stops.extend(route_leg.stop_sequence)
                                    if len({stop.id for stop in all_stops})==len(all_stops):
                                        first_leg=legs[0]
                                        journey=Journey("+".join(item.route_id for item in legs),
                                            " → ".join(item.route_name for item in legs),legs[0].origin,legs[-1].destination,
                                            len(legs)-1,stop_sequence=tuple(all_stops),
                                            departure_time=first_leg.departure_time,arrival_time=legs[-1].arrival_time,
                                            service_date=event.service_date.isoformat(),departure_at=first_leg.departure_at,
                                            arrival_at=legs[-1].arrival_at,legs=legs,transfer_details=transfer_details)
                                        key=(tuple((item.trip_id,item.origin.id,item.destination.id,item.departure_at) for item in legs),
                                             tuple((item.get("from_stop_id"),item.get("to_stop_id")) for item in transfer_details))
                                        candidates.setdefault(key,journey)
                                # A trip that reaches the destination is already
                                # represented by the direct SQL search. Do not
                                # fill the transfer expansion budget with its
                                # intermediate stops; those stops remain usable
                                # when reached on a trip that does not serve the
                                # destination.
                                if len(legs)<max_transfers+1 and not is_destination and not serves_destination:
                                    next_label=Label(downstream.stop.id,arrival_at,legs,transfer_details,
                                        label.visited_groups.union(segment_groups).union({board_group}),label.walked or is_walk,
                                        label.walk_meters+(distance_m if is_walk else 0))
                                    state_key=(self.planner.stop_group_key(next_label.stop_id),len(next_label.legs),
                                        next_label.walked,next_label.walk_meters)
                                    existing=per_round_seen.setdefault(state_key,[])
                                    new_signature=None
                                    dominated=False
                                    for old in existing:
                                        if old.arrival_at<=next_label.arrival_at and old.visited_groups.issubset(next_label.visited_groups):
                                            if new_signature is None: new_signature=feasible_next_events(next_label)
                                            if new_signature.issubset(feasible_next_events(old)):
                                                dominated=True; break
                                    if dominated:
                                        stats["labels_pruned"]+=1
                                        continue
                                    survivors=[]
                                    for old in existing:
                                        if next_label.arrival_at<=old.arrival_at and next_label.visited_groups.issubset(old.visited_groups):
                                            if new_signature is None: new_signature=feasible_next_events(next_label)
                                            if feasible_next_events(old).issubset(new_signature): continue
                                        survivors.append(old)
                                    survivors.append(next_label); per_round_seen[state_key]=survivors
                                    next_frontier.append(next_label); stats["labels_generated"]+=1
                                    if stats["labels_generated"]>=self.candidate_cap:
                                        stats["candidate_truncated"]=True
                                        stats["limit_hit"]="candidate_cap"
                                        break
                            if stats["time_budget_exceeded"]: break
                            if stats["candidate_truncated"]: break
                        if stats["time_budget_exceeded"]: break
                        if stats["candidate_truncated"]: break
                    if stats["time_budget_exceeded"]: break
                    if stats["candidate_truncated"]: break
                stats["labels_peak"]=max(stats["labels_peak"],len(next_frontier))
                if stats["candidate_truncated"] or stats["time_budget_exceeded"]: break
                frontier=next_frontier
            stats["journey_candidates"]=len(candidates)
            stats["events_loaded"]=sum(map(len,departures_by_stop.values()))
            return list(candidates.values()),stats
