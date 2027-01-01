"""Validated, read-only tools backed by the existing BMTC data services."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from enum import StrEnum
import re
import sqlite3
from app.transit.database import connect_timetable
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.transit.journey_service import JourneyService
from app.transit.planner import (
    IST,
    WEEKDAY_COLUMNS,
    AmbiguousStop,
    NoSuchStop,
    is_service_active_on,
    parse_gtfs_time,
    to_ist,
)

STATIC_SOURCE = "imported GTFS SQLite database"


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SearchStopsInput(StrictInput):
    query: str = Field(min_length=2, max_length=120)


class SearchRoutesInput(StrictInput):
    query: str = Field(min_length=1, max_length=80)


class ServiceRouteCheckInput(StrictInput):
    service_query: str = Field(min_length=2, max_length=80)
    origin: str = Field(min_length=2, max_length=120)
    destination: str = Field(min_length=2, max_length=120)
    departure_at: str | None = Field(default=None, min_length=10, max_length=64)


class RoutesAtStopInput(StrictInput):
    stop_name: str = Field(min_length=2, max_length=120)


class Preference(StrEnum):
    balanced = "balanced"
    quickest = "quickest"
    earliest = "earliest"
    fewest_transfers = "fewest_transfers"
    direct = "direct"
    cheapest = "cheapest"
    ac = "ac"


class PlanJourneyInput(StrictInput):
    origin: str = Field(min_length=2, max_length=120)
    destination: str = Field(min_length=2, max_length=120)
    departure_at: str | None = Field(default=None,min_length=10,max_length=64)
    via_stop: str | None = Field(default=None,min_length=2,max_length=120)
    max_transfers: int = Field(default=2, ge=0, le=3)
    max_transfer_wait_minutes: int = Field(default=30, ge=1, le=45)
    max_walk_m: Literal[300,600,900] = 600


class RouteDetailsInput(StrictInput):
    route_id: str = Field(min_length=2, max_length=100)
    boarding_stop: str | None = Field(default=None, max_length=120)
    destination_stop: str | None = Field(default=None, max_length=120)


class LiveArrivalsInput(StrictInput):
    stop_name: str = Field(min_length=2, max_length=120)
    route_id: str | None = Field(default=None, max_length=100)


class LiveVehiclesInput(StrictInput):
    route_id: str = Field(min_length=2, max_length=100)
    boarding_stop: str = Field(min_length=2, max_length=120)
    destination_stop: str = Field(min_length=2, max_length=120)


class StopScheduleInput(StrictInput):
    stop_name: str = Field(min_length=2, max_length=120)
    route_id: str | None = Field(default=None, max_length=100)
    service_date: str | None = Field(default=None, min_length=10, max_length=10)


class CompareJourneysInput(StrictInput):
    origin: str = Field(min_length=2, max_length=120)
    destination: str = Field(min_length=2, max_length=120)
    departure_at: str | None = Field(default=None,min_length=10,max_length=64)
    preference: Preference = Preference.balanced
    max_transfers: int = Field(default=2, ge=0, le=3)
    max_transfer_wait_minutes: int = Field(default=30, ge=1, le=45)
    max_walk_m: Literal[300,600,900] = 600


class FleetGuideInput(StrictInput):
    service: str | None = Field(default=None, max_length=80)


class BmtcReferenceInput(StrictInput):
    topic: Literal["overview", "history", "stations", "services", "passes", "fares", "contact", "all"] = "all"


class ToolEnvelope(BaseModel):
    """Stable output boundary returned to Gemini and the UI."""
    tool: str
    status: Literal["ok", "ambiguous", "not_found", "unavailable", "unsupported", "invalid"]
    data_type: str
    source: str
    retrieved_at: str
    data: dict[str, Any]
    caveats: list[str] = Field(default_factory=list)


class TypedPayload(BaseModel):
    model_config=ConfigDict(extra="allow")


class StopSearchPayload(TypedPayload):
    query: str | None = None
    matches: list[dict[str,Any]] = Field(default_factory=list)
    candidates: list[dict[str,Any]] = Field(default_factory=list)
    error: str | None = None


class RoutesPayload(TypedPayload):
    query: str | None = None
    stop_name: str | None = None
    origin: str | None = None
    destination: str | None = None
    service_query: str | None = None
    departure_at: str | None = None
    unmatched_terms: list[str] = Field(default_factory=list)
    matching_routes: list[dict[str, Any]] = Field(default_factory=list)
    label_matches: list[dict[str, Any]] = Field(default_factory=list)
    routes: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class JourneyPayload(TypedPayload):
    journey_search: dict[str,Any] | None = None
    options: list[dict[str,Any]] = Field(default_factory=list)
    error: str | None = None


class RouteDetailsPayload(TypedPayload):
    route_id: str | None = None
    route_number: str | None = None
    route_name: str | None = None
    ordered_stops: list[dict[str,Any]] = Field(default_factory=list)
    direction_id: str | None = None
    requested_segment: dict[str,Any] | None = None
    error: str | None = None


class LiveArrivalsPayload(TypedPayload):
    stop_name: str | None = None
    classification: str | None = None
    arrivals: list[dict[str,Any]] = Field(default_factory=list)
    upcoming_scheduled_departures: list[dict[str,Any]] = Field(default_factory=list)
    buses_near_stop: list[dict[str,Any]] = Field(default_factory=list)
    feed_timestamp: str | None = None
    error: str | None = None


class LiveVehiclesPayload(TypedPayload):
    route_id: str | None = None
    boarding_stop: str | None = None
    destination_stop: str | None = None
    vehicles: list[dict[str,Any]] = Field(default_factory=list)
    feed_timestamp: str | None = None
    error: str | None = None


class StopSchedulePayload(TypedPayload):
    stop_name: str | None = None
    service_date: str | None = None
    first_departure: dict[str,Any] | None = None
    last_departure: dict[str,Any] | None = None
    next_departures: list[dict[str,Any]] = Field(default_factory=list)
    fare: str | None = None
    bus_type: str | None = None
    error: str | None = None


class ComparisonPayload(TypedPayload):
    preference: str | None = None
    options: list[dict[str,Any]] = Field(default_factory=list)
    upcoming_scheduled_departures: list[dict[str,Any]] = Field(default_factory=list)
    reason: str | None = None
    comparison: str | None = None


class FleetGuidePayload(TypedPayload):
    services: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class BmtcReferencePayload(TypedPayload):
    references: dict[str, dict[str, Any]] = Field(default_factory=dict)


OUTPUT_PAYLOAD_MODELS={"search_stops":StopSearchPayload,"plan_journey":JourneyPayload,
    "get_route_details":RouteDetailsPayload,"get_live_arrivals":LiveArrivalsPayload,
    "get_live_vehicles":LiveVehiclesPayload,"get_stop_schedule":StopSchedulePayload,
    "compare_journeys":ComparisonPayload,"get_fleet_guide":FleetGuidePayload,
    "search_routes":RoutesPayload,"check_service_routes":RoutesPayload,"get_routes_at_stop":RoutesPayload,
    "get_bmtc_reference":BmtcReferencePayload}


TOOL_DECLARATIONS: list[dict[str, Any]] = [
    {"type":"function", "name":"get_bmtc_reference", "description":"Look up dated government-source notes about BMTC, services, passes, fares and contact information. Cite the source and date. Current ticket prices and eligibility are not verified.",
     "parameters":{"type":"object","properties":{"topic":{"type":"string","enum":["overview","history","stations","services","passes","fares","contact","all"]}}}},
    {"type":"function", "name":"search_stops", "description":"Find likely BMTC stops from a name, partial name or small spelling error. If ambiguous, return candidates and ask the user which stop they mean.",
     "parameters":{"type":"object","properties":{"query":{"type":"string","description":"Stop name or phrase from the user"}},"required":["query"]}},
    {"type":"function", "name":"plan_journey", "description":"Plan a journey using the same Reclaim City live stop board and deterministic GTFS planner as the Plan screen. Check the upcoming live arrivals at the origin, then return exact-ID and feed-direction-to-ordered-GTFS matched live-first routes with direct or feasible scheduled continuations, alongside scheduled direct and up to three-change options. The result includes live_arrivals_at_origin for route-specific questions. Never map by route number alone: Reclaim route IDs are usable only when the static feed version matches the recorded ID map, and direction is usable only when feed 'towards' matches the terminal of one unambiguous ordered GTFS pattern. Such matches are route-level; no GTFS trip ID is supplied. Keep the live bus ETA separate from timetable running-time estimates; onward legs and transfer connections are scheduled and not guaranteed. Use when the user asks how to travel, what live option serves a stop, for an end-to-end route, or whether a named GTFS service such as FLYOVER serves two named stops. Report FLYOVER only as an exact route label; do not claim a physical flyover is used. If they ask to go via a place, pass it as via_stop and rely on returned ordered stops. If a departure date/time is requested, pass departure_at as ISO-8601 with Asia/Kolkata offset; this runs a scheduled-only search for that time. Ask whether they mean AM or PM when ambiguous. Use compare_journeys for earliest, quickest or fewest changes.",
     "parameters":{"type":"object","properties":{"origin":{"type":"string"},"destination":{"type":"string"},"departure_at":{"type":"string","description":"Optional ISO-8601 local departure date/time, for example 2026-12-17T07:00:00+05:30; explicit-time searches are scheduled-only"},"via_stop":{"type":"string","description":"Optional required BMTC stop/interchange the journey must pass through"},"max_transfers":{"type":"integer","description":"Maximum 0 to 3 changes; default 2"},"max_transfer_wait_minutes":{"type":"integer","description":"Preferred maximum transfer wait, default 30 minutes; at most 45 when no option fits"},"max_walk_m":{"type":"integer","enum":[300,600,900],"description":"Maximum straight-line walk between stop groups; default 600 metres"}},"required":["origin","destination"]}},
    {"type":"function", "name":"search_routes", "description":"Find BMTC routes by route number or text in a route short name, such as 335E, 600-F or FLYOVER. Returns route IDs and ordered-pattern endpoints; use get_route_details for a full stop list.",
     "parameters":{"type":"object","properties":{"query":{"type":"string","description":"Route number or short name"}},"required":["query"]}},
    {"type":"function", "name":"check_service_routes", "description":"Check whether a named service label (for example EXPRESS or FLYOVER) has a GTFS route whose ordered stop pattern goes from the user's origin to destination. Use for questions such as 'is there an express or flyover from A to B?'. Return a clear no when none match; if one matches, report its exact route label, ordered stop segment and scheduled departure when available. A label does not prove the physical road used. Do not ask again for stops already supplied.",
     "parameters":{"type":"object","properties":{"service_query":{"type":"string","description":"Service words from the question, such as express flyover"},"origin":{"type":"string"},"destination":{"type":"string"},"departure_at":{"type":"string","description":"Optional ISO-8601 local departure time with Asia/Kolkata offset"}},"required":["service_query","origin","destination"]}},
    {"type":"function", "name":"get_routes_at_stop", "description":"List distinct BMTC route numbers serving a named stop or stop group. Use when asked which buses go through a stop.",
     "parameters":{"type":"object","properties":{"stop_name":{"type":"string","description":"BMTC stop name"}},"required":["stop_name"]}},
    {"type":"function", "name":"get_route_details", "description":"Inspect a route ID returned by search_routes or plan_journey: full ordered GTFS stop sequence, endpoints, direction_id and the relevant timetable segment when stops are provided. Do not infer road or flyover paths from stop order.",
     "parameters":{"type":"object","properties":{"route_id":{"type":"string"},"boarding_stop":{"type":"string"},"destination_stop":{"type":"string"}},"required":["route_id"]}},
    {"type":"function", "name":"get_live_arrivals", "description":"Check Reclaim City's Bengaluru BMTC stop-wide live departures for the named stop, plus GTFS scheduled departures. Use this when someone asks what buses are coming now or asks about a particular route. Each row has its source ETA in minutes when supplied, plate if available, and direction status. Only treat a bus as direction-matched when route_mapping.confidence is VERIFIED; that means exact static route ID/version plus the feed destination matching one ordered GTFS pattern terminal, not exact trip identity. Keep unmatched arrivals visible as feed-reported but do not use them to promise a destination or transfer.",
     "parameters":{"type":"object","properties":{"stop_name":{"type":"string"},"route_id":{"type":"string"}},"required":["stop_name"]}},
    {"type":"function", "name":"get_live_vehicles", "description":"Fetch fresh Reclaim City BMTC vehicle positions for a route and requested journey direction. Only use exact compatible route/trip IDs or a unique, fresh match to a complete ordered GTFS pattern; otherwise leave the route or direction unverified. The feed may not identify the exact GTFS trip.",
     "parameters":{"type":"object","properties":{"route_id":{"type":"string"},"boarding_stop":{"type":"string"},"destination_stop":{"type":"string"}},"required":["route_id","boarding_stop","destination_stop"]}},
    {"type":"function", "name":"get_stop_schedule", "description":"Get the GTFS scheduled first and last bus at a stop for a service date, plus upcoming departures. Use for scheduled first/last bus questions. Optionally filter by an exact route ID already returned by another transit tool. These values are scheduled, not live. Fare and bus class are not available from this data.",
     "parameters":{"type":"object","properties":{"stop_name":{"type":"string"},"route_id":{"type":"string"},"service_date":{"type":"string","description":"Optional ISO date YYYY-MM-DD; defaults to Bengaluru today"}},"required":["stop_name"]}},
    {"type":"function", "name":"compare_journeys", "description":"Compare actual GTFS journey candidates. Supports scheduled-duration, upcoming scheduled departure, fewest-transfer and balanced comparisons. An explicit departure_at uses scheduled data only. Fare and AC preferences are explicitly unsupported by current data.",
     "parameters":{"type":"object","properties":{"origin":{"type":"string"},"destination":{"type":"string"},"departure_at":{"type":"string","description":"Optional ISO-8601 departure date/time in Asia/Kolkata; explicit-time searches are scheduled-only"},"preference":{"type":"string","enum":[p.value for p in Preference]},"max_transfers":{"type":"integer","description":"Maximum 0 to 3 changes; default 2"},"max_transfer_wait_minutes":{"type":"integer","description":"Preferred maximum transfer wait, default 30 minutes; at most 45 when no option fits"},"max_walk_m":{"type":"integer","enum":[300,600,900],"description":"Maximum straight-line walk between stop groups; default 600 metres"}},"required":["origin","destination","preference"]}},
    {"type":"function", "name":"get_fleet_guide", "description":"Answer general questions about BMTC Companion's locally displayed fleet guide (Bengaluru Sarige, Astra, Vajra and Vayu Vajra). This is curated local guide content, not a live vehicle classification or authoritative route-specific fleet assignment. Say fares and AC status for an individual route are not verified.",
     "parameters":{"type":"object","properties":{"service":{"type":"string","description":"Optional service name such as Astra or Vayu Vajra"}}}},
]

INPUT_MODELS = {
    "get_bmtc_reference": BmtcReferenceInput,
    "search_stops": SearchStopsInput,
    "search_routes": SearchRoutesInput,
    "check_service_routes": ServiceRouteCheckInput,
    "get_routes_at_stop": RoutesAtStopInput,
    "plan_journey": PlanJourneyInput,
    "get_route_details": RouteDetailsInput,
    "get_live_arrivals": LiveArrivalsInput,
    "get_live_vehicles": LiveVehiclesInput,
    "get_stop_schedule": StopScheduleInput,
    "compare_journeys": CompareJourneysInput,
    "get_fleet_guide": FleetGuideInput,
}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "model_dump"):
        return _jsonable(value.model_dump(mode="json"))
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return value


class TransitToolRegistry:
    def __init__(self, service: JourneyService, *, now_fn=None):
        self.service = service
        self.database = service.database
        self.now_fn = now_fn or (lambda: datetime.now(IST))

    def _envelope(self, name: str, status: str, data_type: str, source: str,
                  data: dict[str, Any], caveats: list[str] | None = None) -> dict[str, Any]:
        payload=OUTPUT_PAYLOAD_MODELS[name].model_validate(data).model_dump(mode="json",exclude_unset=True)
        envelope = ToolEnvelope(tool=name, status=status, data_type=data_type, source=source,
            retrieved_at=self.now_fn().isoformat(), data=_jsonable(payload), caveats=caveats or [])
        return envelope.model_dump(mode="json")

    @staticmethod
    def _stop_dict(stop):
        return {"id":stop.id,"name":stop.name,"latitude":stop.lat,"longitude":stop.lon}

    def _matches(self, name: str, query: str):
        try:
            return self.service.planner._resolve_stop_group(query), None
        except AmbiguousStop as exc:
            with connect_timetable(self.database) as db:
                db.row_factory = sqlite3.Row
                marks = ",".join("?" for _ in exc.matches)
                rows = db.execute(f"SELECT stop_id,name,lat,lon FROM stops WHERE name IN ({marks}) ORDER BY name,stop_id", exc.matches).fetchall()
            candidates = [{"id":r["stop_id"],"name":r["name"],"latitude":r["lat"],"longitude":r["lon"]} for r in rows]
            return None, self._envelope(name,"ambiguous","static_gtfs",STATIC_SOURCE,
                {"query":query,"candidates":candidates},["Do not choose among these candidates without user clarification."])
        except NoSuchStop:
            compact_query=re.sub(r"[^a-z0-9]+","",query.casefold())
            if len(compact_query)>=6:
                with connect_timetable(self.database) as db:
                    labels=[str(row[0]) for row in db.execute("SELECT DISTINCT name FROM stops").fetchall()]
                canonical={re.sub(r"\s+-\s+platform\s+[^-]+$","",label,flags=re.I) for label in labels
                           if re.sub(r"[^a-z0-9]+","",label.casefold()).endswith(compact_query)}
                if len(canonical)==1:
                    return self.service.planner._resolve_stop_group(next(iter(canonical))),None
                if len(canonical)>1:
                    candidates=sorted(canonical)
                    rows=[{"id":str(stop.id),"name":stop.name,"latitude":stop.lat,"longitude":stop.lon}
                          for label in candidates for stop in self.service.planner._resolve_stop_group(label)]
                    return None,self._envelope(name,"ambiguous","static_gtfs",STATIC_SOURCE,
                        {"query":query,"candidates":rows},["Do not choose among these candidates without user clarification."])
            return None, self._envelope(name,"not_found","static_gtfs",STATIC_SOURCE,{"query":query,"candidates":[]})

    def search_stops(self, args: SearchStopsInput) -> dict[str, Any]:
        matches, error = self._matches("search_stops", args.query)
        if error:
            return error
        return self._envelope("search_stops","ok","static_gtfs",STATIC_SOURCE,
            {"query":args.query,"matches":[self._stop_dict(s) for s in matches or []]})

    def _route_pattern_endpoints(self, route_id: str) -> list[dict[str, str | None]]:
        patterns=self.service._route_patterns(route_id)
        stop_ids=tuple(dict.fromkeys(stop_id for pattern in patterns for _seq,stop_id in pattern))
        if not stop_ids:
            return []
        marks=",".join("?" for _ in stop_ids)
        with connect_timetable(self.database) as db:
            names={str(stop_id):str(name) for stop_id,name in db.execute(
                f"SELECT stop_id,name FROM stops WHERE stop_id IN ({marks})",stop_ids).fetchall()}
        endpoints=[]
        seen=set()
        for pattern in patterns:
            if not pattern:
                continue
            first,last=pattern[0][1],pattern[-1][1]
            key=(first,last,tuple(stop_id for _seq,stop_id in pattern))
            if key in seen:
                continue
            seen.add(key)
            endpoints.append({"first_stop":names.get(first),"last_stop":names.get(last)})
        return endpoints

    def search_routes(self,args:SearchRoutesInput)->dict[str,Any]:
        query_key=re.sub(r"[^a-z0-9]+","",args.query.casefold())
        with connect_timetable(self.database) as db:
            rows=db.execute("SELECT route_id,short_name,long_name FROM routes WHERE short_name IS NOT NULL ORDER BY short_name,route_id").fetchall()
        matches=[]
        for route_id,short_name,long_name in rows:
            name=str(short_name)
            number_match=re.match(r"^[a-z]*\d+[a-z0-9]*(?:-[a-z0-9]+)?",name.casefold())
            route_number_key=re.sub(r"[^a-z0-9]+","",number_match.group(0)) if number_match else ""
            full_name_key=re.sub(r"[^a-z0-9]+","",name.casefold())
            if query_key not in {route_number_key,full_name_key} and query_key not in full_name_key:
                continue
            matches.append({"route_id":str(route_id),"route_number":name,
                "route_name":long_name,"patterns":self._route_pattern_endpoints(str(route_id))})
            if len(matches)>=10:
                break
        return self._envelope("search_routes","ok" if matches else "not_found","static_gtfs",STATIC_SOURCE,
            {"query":args.query,"routes":matches})

    def check_service_routes(self,args:ServiceRouteCheckInput)->dict[str,Any]:
        """Verify service-labelled routes against ordered GTFS stops and schedules."""
        origins,error=self._matches("check_service_routes",args.origin)
        if error:
            return error
        destinations,error=self._matches("check_service_routes",args.destination)
        if error:
            return error
        origin_ids={str(stop.id) for stop in origins or []}
        destination_ids={str(stop.id) for stop in destinations or []}
        if not origin_ids or not destination_ids:
            return self._envelope("check_service_routes","not_found","scheduled_gtfs",STATIC_SOURCE,
                {"service_query":args.service_query,"origin":args.origin,"destination":args.destination,
                 "matching_routes":[],"label_matches":[]})

        ignored={"and","or","bus","buses","route","routes","service","services","the","any"}
        terms=list(dict.fromkeys(term for term in re.findall(r"[a-z0-9]+",args.service_query.casefold())
                                 if len(term)>=3 and term not in ignored))
        if not terms:
            terms=[re.sub(r"[^a-z0-9]+","",args.service_query.casefold())]
        with connect_timetable(self.database) as db:
            db.row_factory=sqlite3.Row
            route_rows=db.execute("SELECT route_id,short_name,long_name FROM routes WHERE short_name IS NOT NULL ORDER BY short_name,route_id").fetchall()
            stop_ids=tuple(dict.fromkeys(origin_ids|destination_ids))
            marks=",".join("?" for _ in stop_ids)
            stop_names={str(row["stop_id"]):str(row["name"]) for row in db.execute(
                f"SELECT stop_id,name FROM stops WHERE stop_id IN ({marks})",stop_ids).fetchall()}

        label_matches=[]
        matching_routes=[]
        matched_terms=set()
        for route in route_rows:
            route_name=str(route["short_name"])
            normalized=re.sub(r"[^a-z0-9]+","",route_name.casefold())
            route_terms=[term for term in terms if term in normalized]
            if not route_terms:
                continue
            matched_terms.update(route_terms)
            patterns=self.service._route_patterns(str(route["route_id"]))
            pattern_stop_ids=tuple(dict.fromkeys(stop_id for pattern in patterns for _seq,stop_id in pattern))
            if pattern_stop_ids:
                pattern_marks=",".join("?" for _ in pattern_stop_ids)
                with connect_timetable(self.database) as db:
                    stop_names.update({str(stop_id):str(name) for stop_id,name in db.execute(
                        f"SELECT stop_id,name FROM stops WHERE stop_id IN ({pattern_marks})",pattern_stop_ids).fetchall()})
            segments=[]
            seen_segments=set()
            for pattern in patterns:
                for start,(start_seq,start_id) in enumerate(pattern):
                    if start_id not in origin_ids:
                        continue
                    for end in range(start+1,len(pattern)):
                        end_seq,end_id=pattern[end]
                        if end_id not in destination_ids:
                            continue
                        segment=tuple(stop_id for _seq,stop_id in pattern[start:end+1])
                        if segment in seen_segments:
                            continue
                        seen_segments.add(segment)
                        segments.append({"boarding_sequence":start_seq,"alighting_sequence":end_seq,
                            "ordered_stops":[stop_names.get(stop_id,stop_id) for stop_id in segment]})
            label_entry={"route_id":str(route["route_id"]),"route_number":route_name,
                "route_name":route["long_name"],"serves_origin_to_destination":bool(segments)}
            label_matches.append(label_entry)
            if not segments:
                continue

            departures=[]
            requested=None
            try:
                if args.departure_at:
                    requested=datetime.fromisoformat(args.departure_at)
                    if requested.tzinfo is None:
                        requested=requested.replace(tzinfo=IST)
                    requested=to_ist(requested)
            except ValueError:
                return self._envelope("check_service_routes","invalid","scheduled_gtfs",STATIC_SOURCE,
                    {"service_query":args.service_query,"origin":args.origin,"destination":args.destination,
                     "matching_routes":[],"label_matches":[],"error":"departure_at must be an ISO-8601 date and time"})
            target=to_ist(requested or self.now_fn())
            service_dates=[target.date()] if requested else [target.date()+timedelta(days=offset) for offset in range(8)]
            query_marks_origin=",".join("?" for _ in origin_ids)
            query_marks_destination=",".join("?" for _ in destination_ids)
            with connect_timetable(self.database) as db:
                db.row_factory=sqlite3.Row
                rows=db.execute(f"""SELECT t.trip_id,t.service_id,o.stop_id AS boarding_stop_id,
                        o.seq AS boarding_sequence,o.departure AS scheduled_departure,
                        d.stop_id AS alighting_stop_id,d.seq AS alighting_sequence,d.arrival AS scheduled_arrival,
                        c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,c.start_date,c.end_date
                    FROM trips t
                    JOIN stop_times o ON o.trip_id=t.trip_id
                    JOIN stop_times d ON d.trip_id=t.trip_id AND d.seq>o.seq
                    JOIN service_calendar c ON c.service_id=t.service_id
                    WHERE t.route_id=? AND o.stop_id IN ({query_marks_origin})
                      AND d.stop_id IN ({query_marks_destination})""",
                    (str(route["route_id"]),*origin_ids,*destination_ids)).fetchall()
                seen_departures=set()
                for row in rows:
                    departure_offset=parse_gtfs_time(row["scheduled_departure"])
                    arrival_offset=parse_gtfs_time(row["scheduled_arrival"])
                    if departure_offset is None or arrival_offset is None:
                        continue
                    for service_date in service_dates:
                        if not is_service_active_on(row,service_date):
                            continue
                        midnight=datetime.combine(service_date,time.min,IST)
                        departure=midnight+departure_offset
                        arrival=midnight+arrival_offset
                        if arrival<departure:
                            arrival+=timedelta(days=1)
                        if departure<target:
                            continue
                        departure_key=(str(row["trip_id"]),service_date.isoformat(),
                            str(row["boarding_stop_id"]),str(row["scheduled_departure"]))
                        if departure_key in seen_departures:
                            continue
                        seen_departures.add(departure_key)
                        departures.append({"service_date":service_date.isoformat(),
                            "departure_at":departure.isoformat(),"arrival_at":arrival.isoformat(),
                            "boarding_stop":stop_names.get(str(row["boarding_stop_id"]),str(row["boarding_stop_id"])),
                            "alighting_stop":stop_names.get(str(row["alighting_stop_id"]),str(row["alighting_stop_id"]))})
            departures.sort(key=lambda item:item["departure_at"])
            matching_routes.append({**label_entry,"matching_patterns":segments[:5],"next_departures":departures[:3]})

        unmatched_terms=[term.upper() for term in terms if term not in matched_terms]
        matching_routes.sort(key=lambda item:(item["next_departures"][0]["departure_at"] if item["next_departures"] else "9999",item["route_number"]))
        status="ok" if matching_routes else "not_found"
        return self._envelope("check_service_routes",status,"scheduled_gtfs",STATIC_SOURCE,
            {"service_query":args.service_query,"origin":args.origin,"destination":args.destination,
             "departure_at":args.departure_at,
             "unmatched_terms":unmatched_terms,"matching_routes":matching_routes,"label_matches":label_matches},
            ["Route labels and ordered timetable stops do not prove which physical road or flyover a bus uses.",
             "The imported GTFS calendar has no calendar_dates exceptions."])

    def get_routes_at_stop(self,args:RoutesAtStopInput)->dict[str,Any]:
        stops,error=self._matches("get_routes_at_stop",args.stop_name)
        if error:
            return error
        stop_ids=tuple(stop.id for stop in stops or [])
        if not stop_ids:
            return self._envelope("get_routes_at_stop","not_found","static_gtfs",STATIC_SOURCE,
                {"stop_name":args.stop_name,"routes":[]})
        marks=",".join("?" for _ in stop_ids)
        with connect_timetable(self.database) as db:
            rows=db.execute(f"""SELECT DISTINCT r.route_id,r.short_name,r.long_name
                FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id
                JOIN routes r ON r.route_id=t.route_id
                WHERE st.stop_id IN ({marks}) ORDER BY r.short_name,r.route_id""",stop_ids).fetchall()
        routes=[]; seen_names=set()
        for route_id,short_name,long_name in rows:
            number=str(short_name or "")
            key=number.casefold()
            if key in seen_names:
                continue
            seen_names.add(key)
            routes.append({"route_id":str(route_id),"route_number":number,
                "route_name":long_name,"patterns":self._route_pattern_endpoints(str(route_id))})
            if len(routes)>=25:
                break
        return self._envelope("get_routes_at_stop","ok" if routes else "not_found","static_gtfs",STATIC_SOURCE,
            {"stop_name":args.stop_name,"routes":routes})

    def _plan(self, origin: str, destination: str, max_transfers: int,
              max_transfer_wait_minutes: int = 30,max_walk_m: int = 600,
              via_stop: str | None = None,departure_at: str | None = None) -> dict[str, Any]:
        result = self.service.search(origin,destination,include_transfers=max_transfers > 0,
                                     max_transfers=max_transfers,
                                     max_transfer_wait_seconds=max_transfer_wait_minutes*60,
                                     max_walk_m=max_walk_m,via_stop=via_stop,
                                     departure_at=departure_at)
        result["options"] = [o for o in result["options"] if o["transfers"] <= max_transfers]
        result["supported_max_transfers"] = 3
        result["scheduled_data_source"] = STATIC_SOURCE
        return result

    def plan_journey(self, args: PlanJourneyInput) -> dict[str, Any]:
        try:
            result = self._plan(args.origin,args.destination,args.max_transfers,args.max_transfer_wait_minutes,
                                args.max_walk_m,args.via_stop,args.departure_at)
        except AmbiguousStop as exc:
            return self._ambiguity("plan_journey",exc)
        except NoSuchStop as exc:
            return self._envelope("plan_journey","not_found","scheduled_gtfs",STATIC_SOURCE,
                {"error":f"No BMTC stop matched {exc.args[0]}."})
        except ValueError as exc:
            return self._envelope("plan_journey","invalid","scheduled_gtfs",STATIC_SOURCE,{"error":str(exc)})
        return self._envelope("plan_journey","ok",result["data_type"],STATIC_SOURCE,
            {"journey_search":result},
            ["Fare and bus type are not present in the imported route data.",
             "Transfers are scheduled feasibility only; walking and real-time connection feasibility are unverified."])

    def _route_details(self, args: RouteDetailsInput) -> dict[str, Any]:
        if args.boarding_stop and args.destination_stop:
            origins, error = self._matches("get_route_details",args.boarding_stop)
            if error:
                return error
            destinations, error = self._matches("get_route_details",args.destination_stop)
            if error:
                return error
        else:
            origins = destinations = None
        with connect_timetable(self.database) as db:
            db.row_factory = sqlite3.Row
            route = db.execute("SELECT route_id,short_name,long_name FROM routes WHERE route_id=?",(args.route_id,)).fetchone()
            if not route:
                return self._envelope("get_route_details","not_found","static_gtfs",STATIC_SOURCE,{"route_id":args.route_id})
            now_ist = to_ist(self.now_fn())
            checked_dates=[now_ist.date()+timedelta(days=i) for i in range(8)]
            weekday_columns=WEEKDAY_COLUMNS
            active_parts=[]; active_params=[]
            for service_date in checked_dates:
                day=weekday_columns[service_date.weekday()]
                stamp=service_date.strftime("%Y%m%d")
                active_parts.append(f"(c.{day}=1 AND c.start_date<=? AND c.end_date>=?)")
                active_params.extend([stamp,stamp])
            params: list[Any] = [args.route_id,*active_params]
            pair_sql = " AND a.seq < b.seq"
            if origins and destinations:
                origin_ids=[s.id for s in origins]; dest_ids=[s.id for s in destinations]
                pair_sql += f" AND a.stop_id IN ({','.join('?' for _ in origin_ids)}) AND b.stop_id IN ({','.join('?' for _ in dest_ids)})"
                params.extend(origin_ids+dest_ids)
            row = db.execute(f"""SELECT t.trip_id,t.direction_id,t.shape_id,a.stop_id board_id,a.seq board_seq,a.departure board_time,
                       b.stop_id alight_id,b.seq alight_seq,b.arrival alight_time,t.service_id,
                       c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,c.start_date,c.end_date
                FROM routes r JOIN trips t ON t.route_id=r.route_id JOIN service_calendar c ON c.service_id=t.service_id
                JOIN stop_times a ON a.trip_id=t.trip_id JOIN stop_times b ON b.trip_id=t.trip_id
                WHERE r.route_id=? AND ({' OR '.join(active_parts)}) {pair_sql} ORDER BY t.trip_id LIMIT 1""",params).fetchone()
            if not row:
                return self._envelope("get_route_details","not_found","static_gtfs",STATIC_SOURCE,
                    {"route_id":args.route_id,"message":"No active direction-matching trip was found for the requested stops."})
            stops = self.service.planner._trip_sequence(db,row["trip_id"],0,100000)
            selected_service_date=next((d.isoformat() for d in checked_dates
                if row[weekday_columns[d.weekday()]] and row["start_date"]<=d.strftime("%Y%m%d")<=row["end_date"]),None)
            shape=[]
            if row["shape_id"]:
                shape_rows=db.execute("SELECT lat,lon FROM shapes WHERE shape_id=? ORDER BY seq",(row["shape_id"],)).fetchall()
                shape=[{"latitude":p["lat"],"longitude":p["lon"]} for p in shape_rows if p["lat"] is not None and p["lon"] is not None]
        return self._envelope("get_route_details","ok","scheduled_gtfs",STATIC_SOURCE,
            {"route_id":route["route_id"],"route_number":route["short_name"],"route_name":route["long_name"],
             "trip_id":row["trip_id"],"direction_id":row["direction_id"],
             "service_id":row["service_id"],"service_date_checked":selected_service_date,
             "direction_from":self._stop_dict(stops[0]) if stops else None,"direction_to":self._stop_dict(stops[-1]) if stops else None,
             "ordered_stops":[self._stop_dict(s) for s in stops],"requested_segment":{
                 "boarding_stop_id":row["board_id"],"boarding_stop_sequence":row["board_seq"],"scheduled_departure":row["board_time"],
                 "destination_stop_id":row["alight_id"],"destination_stop_sequence":row["alight_seq"],"scheduled_arrival":row["alight_time"]},
             "gtfs_shape_points":shape,"bus_type":"unknown","fare":"not_available"},
            ["The timetable segment is from a representative trip whose calendar is active within the next 7 days; it is not necessarily the next departure. Use compare_journeys for upcoming departures.",
             "The stop sequence is not proof of a specific road, flyover, or current path.",
             "GTFS shape geometry, when present, is publisher data and is not independently road-verified.",
             "AC/non-AC classification and reliable fares are not available in this imported schema."])

    def get_route_details(self,args:RouteDetailsInput)->dict[str,Any]:
        try:
            return self._route_details(args)
        except AmbiguousStop as exc:
            return self._ambiguity("get_route_details",exc)

    def get_live_arrivals(self,args:LiveArrivalsInput)->dict[str,Any]:
        matches,error=self._matches("get_live_arrivals",args.stop_name)
        if error:
            return error
        try:
            result=self.service.arrivals_at(args.stop_name)
        except (AmbiguousStop,NoSuchStop) as exc:
            return self._ambiguity("get_live_arrivals",exc) if isinstance(exc,AmbiguousStop) else self._envelope("get_live_arrivals","not_found","live_gtfs_realtime",STATIC_SOURCE,{"stop_name":args.stop_name})
        wanted={s.id for s in matches or []}
        arrivals=[a for a in result.get("arrivals",[]) if a.get("stop_id") in wanted and
                  (not args.route_id or a.get("route_id")==args.route_id)]
        try:
            nearby_method=getattr(self.service,"nearby_live_buses_at_stop",None)
            nearby_result=nearby_method(args.stop_name) if nearby_method else {"status":"unavailable","buses":[]}
            nearby_buses=nearby_result.get("buses",[])
        except (AmbiguousStop,NoSuchStop):
            nearby_result={"status":"unavailable","error":"nearby_stop_resolution_failed"}
            nearby_buses=[]
        # Keep timetable departures alongside live rows so the commuter and
        # the assistant can compare the next scheduled service even when a
        # route-level live ETA is present.
        scheduled=self._upcoming_at_stop(wanted,args.route_id)
        status="ok" if arrivals or nearby_buses or scheduled else "unavailable"
        data_type=result.get("data_type") or ("mixed_route_level_live_and_scheduled" if arrivals and scheduled else ("live_route_level" if arrivals else "scheduled_gtfs"))
        classification="route_level_live" if arrivals or nearby_buses else ("live_unavailable" if scheduled else "unavailable")
        caveats=[]
        if scheduled:
            caveats.extend(["Scheduled departures are GTFS timetable values at the named stop, not live predictions.",
                            "GTFS calendar_dates exceptions are absent; eligibility uses service_calendar only."])
        if arrivals:
            caveats.extend(["Reclaim City stop-board records are route-level unless an exact GTFS trip match is explicitly supplied.",
                            "The displayed arrival minutes come from the feed's `in_min` field; the feed generation age is not an individual bus GPS-fix age."])
        if nearby_buses:
            caveats.extend(["Nearby GPS positions are fresh live-feed records, but the feed does not identify their GTFS trip.",
                            "Distance from the stop is straight-line distance, not walking or road distance."])
        if not arrivals:caveats.append("No scheduled time is substituted for a live arrival prediction.")
        if not arrivals and not nearby_buses and scheduled:
            data_type="scheduled_gtfs"
        elif nearby_buses and scheduled:
            data_type="live_nearby_gps_and_scheduled_fallback"
        elif nearby_buses:
            data_type="live_nearby_gps"
        return self._envelope("get_live_arrivals",status,data_type,
            result.get("source") if arrivals or nearby_buses else STATIC_SOURCE,
            {"stop_name":args.stop_name,"feed_status":result.get("status"),"classification":classification,
             "feed_timestamp":result.get("feed_timestamp"),"retrieved_at":result.get("retrieved_at"),
             "feed_age_seconds":result.get("feed_age_seconds"),
             "source_feed_version":result.get("source_feed_version"),
             "arrivals":arrivals,"buses_near_stop":nearby_buses,
             "nearby_live_status":nearby_result.get("status"),"nearby_retrieved_at":nearby_result.get("retrieved_at"),
             "upcoming_scheduled_departures":scheduled,"error":result.get("error") or nearby_result.get("error")},caveats)

    def _upcoming_at_stop(self,stop_ids:set[str],route_id:str|None,days:int=7)->list[dict[str,Any]]:
        if not stop_ids:return []
        now=to_ist(self.now_fn())
        service_start=now.date()-timedelta(days=1)
        service_end=now.date()+timedelta(days=max(1,min(days,7)))
        weekday_columns=WEEKDAY_COLUMNS
        date_windows=[];date_params=[];service_date=service_start
        while service_date<=service_end:
            stamp=service_date.strftime("%Y%m%d");day=weekday_columns[service_date.weekday()]
            date_windows.append(f"(c.{day}=1 AND c.start_date<=? AND c.end_date>=?)")
            date_params.extend([stamp,stamp]);service_date+=timedelta(days=1)
        route_clause=" AND t.route_id=?" if route_id else ""
        params:list[Any]=list(stop_ids)+([route_id] if route_id else [])+date_params
        with connect_timetable(self.database) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute(f"""SELECT t.trip_id,t.route_id,t.direction_id,st.stop_id,st.seq,st.arrival,st.departure,
                    r.short_name,r.long_name,c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,c.start_date,c.end_date
                FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id JOIN routes r ON r.route_id=t.route_id
                JOIN service_calendar c ON c.service_id=t.service_id
                WHERE st.stop_id IN ({','.join('?' for _ in stop_ids)}){route_clause}
                  AND ({' OR '.join(date_windows)})""",params).fetchall()
            found=[]
            for row in rows:
                service_date=service_start
                dep_off=parse_gtfs_time(row["departure"] or row["arrival"])
                arr_off=parse_gtfs_time(row["arrival"] or row["departure"])
                if dep_off is None:
                    continue
                if arr_off is not None and arr_off < dep_off:
                    arr_off += timedelta(days=1)
                while service_date<=service_end:
                    if is_service_active_on(row, service_date):
                        base=datetime.combine(service_date,time.min,IST)
                        dep=base+dep_off
                        arr=(base+arr_off) if arr_off is not None else None
                        if dep>=now:
                            found.append({"route_id":row["route_id"],"route_number":row["short_name"],"route_name":row["long_name"],
                                "trip_id":row["trip_id"],"direction_id":row["direction_id"],"stop_id":row["stop_id"],
                                "stop_sequence":row["seq"],"service_date":service_date.isoformat(),
                                "scheduled_arrival_at_stop":arr.isoformat() if arr else None,
                                "scheduled_departure_at_stop":dep.isoformat(),"classification":"scheduled","data_type":"scheduled_gtfs"})
                    service_date+=timedelta(days=1)
            found.sort(key=lambda item:item["scheduled_departure_at_stop"])
            found=found[:30]
            for item in found:
                sequence=self.service.planner._trip_sequence(db,item["trip_id"],0,100000)
                item["direction_from"]=sequence[0].name if sequence else None
                item["direction_to"]=sequence[-1].name if sequence else None
        return found

    def get_live_vehicles(self,args:LiveVehiclesInput)->dict[str,Any]:
        try:
            result=self.service.search(args.boarding_stop,args.destination_stop,include_transfers=False,
                                       max_transfers=0,limit=200,return_limit=200)
        except AmbiguousStop as exc:
            return self._ambiguity("get_live_vehicles",exc)
        except NoSuchStop as exc:
            return self._envelope("get_live_vehicles","not_found","live_gtfs_realtime",STATIC_SOURCE,{"error":str(exc)})
        matching=[option for option in result.get("options",[]) if option.get("route_id")==args.route_id]
        vehicles=[]
        for option in matching:
            live=option.get("live",{})
            for vehicle in live.get("vehicles",[]):
                vehicles.append({**vehicle,"journey_direction":{"from":option.get("origin"),"to":option.get("destination")},
                                 "live_status":live.get("status")})
        source="Reclaim City Bengaluru BMTC feed"
        status="ok" if vehicles else "unavailable"
        return self._envelope("get_live_vehicles",status,"live_route_level",source,
            {"route_id":args.route_id,"boarding_stop":args.boarding_stop,"destination_stop":args.destination_stop,
             "journey_classification":result.get("classification"),"vehicles":vehicles,
             "feed_timestamps":[option.get("live",{}).get("feed_timestamps") for option in matching],
             "retrieved_at":result.get("retrieved_at")},
            ["Live feed records do not contain a GTFS trip ID; results are route-level and not trip-verified."] if vehicles else
            ["No vehicle passed the dynamically discovered route, complete ordered-stop, direction and freshness checks."])

    def get_stop_schedule(self,args:StopScheduleInput)->dict[str,Any]:
        stops,error=self._matches("get_stop_schedule",args.stop_name)
        if error:
            return error
        now=to_ist(self.now_fn())
        try:
            service_date=datetime.strptime(args.service_date,"%Y-%m-%d").date() if args.service_date else now.date()
        except ValueError:
            return self._envelope("get_stop_schedule","invalid","scheduled_gtfs",STATIC_SOURCE,
                {"stop_name":args.stop_name,"error":"service_date must use YYYY-MM-DD"})
        stop_ids=[stop.id for stop in stops or []]
        day_column=WEEKDAY_COLUMNS[service_date.weekday()]
        route_clause=" AND t.route_id=?" if args.route_id else ""
        params:list[Any]=[*stop_ids]
        if args.route_id:
            params.append(args.route_id)
        params.extend([service_date.strftime("%Y%m%d")]*2)
        with connect_timetable(self.database) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute(f"""SELECT t.trip_id,t.route_id,t.direction_id,st.stop_id,st.arrival,st.departure,
                    r.short_name,r.long_name,c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                    c.start_date,c.end_date
                FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id JOIN routes r ON r.route_id=t.route_id
                JOIN service_calendar c ON c.service_id=t.service_id
                WHERE st.stop_id IN ({','.join('?' for _ in stop_ids)}){route_clause}
                  AND c.{day_column}=1 AND c.start_date<=? AND c.end_date>=?""",params).fetchall()
            base=datetime.combine(service_date,time.min,IST)
            departures=[]
            for row in rows:
                if not is_service_active_on(row,service_date):
                    continue
                offset=parse_gtfs_time(row["departure"] or row["arrival"])
                if offset is None:
                    continue
                departure=base+offset
                departures.append({"route_id":row["route_id"],"route_number":row["short_name"],
                    "route_name":row["long_name"],"trip_id":row["trip_id"],
                    "stop_id":row["stop_id"],"scheduled_departure_at_stop":departure.isoformat(),
                    "classification":"scheduled"})
        departures.sort(key=lambda item:item["scheduled_departure_at_stop"])
        next_departures=[item for item in departures if datetime.fromisoformat(item["scheduled_departure_at_stop"])>=now]
        selected={item["trip_id"]:item for item in
            ([departures[0],departures[-1]] if departures else [])+next_departures[:10]}
        with connect_timetable(self.database) as db:
            for item in selected.values():
                sequence=self.service.planner._trip_sequence(db,item["trip_id"],0,100000)
                item["direction_from"]=sequence[0].name if sequence else None
                item["direction_to"]=sequence[-1].name if sequence else None
        return self._envelope("get_stop_schedule","ok" if departures else "not_found","scheduled_gtfs",STATIC_SOURCE,
            {"stop_name":(stops or [None])[0].name if stops else args.stop_name,
             "service_date":service_date.isoformat(),"first_departure":departures[0] if departures else None,
             "last_departure":departures[-1] if departures else None,"next_departures":next_departures[:10],
             "fare":"not_available","bus_type":"not_available"},
            ["First/last and upcoming times are GTFS scheduled departures, not live predictions.",
             "Calendar exceptions are absent from this imported GTFS dataset.",
             "Fare and AC/non-AC/electric class are not provided by a verified source."])

    def _ambiguity(self,tool:str,exc:AmbiguousStop)->dict[str,Any]:
        return self._envelope(tool,"ambiguous","static_gtfs",STATIC_SOURCE,
            {"query":str(exc),"candidates":[{"name":n} for n in exc.matches]},
            ["Ask the user to choose a stop; do not guess."])

    def _upcoming(self, origin:str,destination:str,route_ids:list[str],days:int=7)->list[dict[str,Any]]:
        if not route_ids:
            return []
        origins,error=self._matches("compare_journeys",origin)
        if error:return []
        destinations,error=self._matches("compare_journeys",destination)
        if error:return []
        origin_ids=[s.id for s in origins or []]; dest_ids=[s.id for s in destinations or []]
        route_ids=[r for r in route_ids if "+" not in r]
        if not route_ids:return []
        now=to_ist(self.now_fn()); service_start=now.date()-timedelta(days=1)
        end=now.date()+timedelta(days=max(1,min(days,7)))
        cols=",".join("c."+d for d in WEEKDAY_COLUMNS)
        route_marks=','.join('?' for _ in route_ids); origin_marks=','.join('?' for _ in origin_ids); dest_marks=','.join('?' for _ in dest_ids)
        sql=f"""SELECT r.route_id,r.short_name,r.long_name,t.trip_id,t.direction_id,t.shape_id,
                       a.stop_id board_id,a.seq board_seq,a.departure,b.stop_id dest_id,b.seq dest_seq,b.arrival,{cols},c.start_date,c.end_date
                FROM trips t JOIN routes r ON r.route_id=t.route_id
                JOIN service_calendar c ON c.service_id=t.service_id
                JOIN stop_times a ON a.trip_id=t.trip_id JOIN stop_times b ON b.trip_id=t.trip_id
                WHERE t.route_id IN ({route_marks}) AND a.stop_id IN ({origin_marks}) AND b.stop_id IN ({dest_marks})
                  AND a.seq<b.seq AND a.departure IS NOT NULL AND b.arrival IS NOT NULL"""
        with connect_timetable(self.database) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute(sql,(*route_ids,*origin_ids,*dest_ids)).fetchall()
        found=[]
        for r in rows:
            dep_off=parse_gtfs_time(r["departure"])
            arr_off=parse_gtfs_time(r["arrival"])
            if dep_off is None or arr_off is None:
                continue
            if arr_off < dep_off:
                arr_off += timedelta(days=1)
            # Yesterday's service can contain GTFS times above 24:00 that are
            # physically due after local midnight today.
            service_date=service_start
            while service_date<=end:
                if is_service_active_on(r, service_date):
                    base=datetime.combine(service_date,time.min,IST)
                    dep=base+dep_off
                    arr=base+arr_off
                    if dep>=now:
                        diff=int((arr-dep).total_seconds())
                        found.append({"route_id":r["route_id"],"route_number":r["short_name"],"route_name":r["long_name"],
                            "trip_id":r["trip_id"],"direction_id":r["direction_id"],"boarding_stop_id":r["board_id"],
                            "destination_stop_id":r["dest_id"],"service_date":service_date.isoformat(),
                            "scheduled_departure":dep.isoformat(),"scheduled_arrival":arr.isoformat(),
                            "duration_seconds":diff if diff>=0 else diff%86400,
                            "data_type":"scheduled_gtfs"})
                service_date+=timedelta(days=1)
        found.sort(key=lambda item:item["scheduled_departure"])
        return found[:40]

    def compare_journeys(self,args:CompareJourneysInput)->dict[str,Any]:
        try:
            result=self._plan(args.origin,args.destination,args.max_transfers,args.max_transfer_wait_minutes,args.max_walk_m,departure_at=args.departure_at)
        except AmbiguousStop as exc:
            return self._ambiguity("compare_journeys",exc)
        except NoSuchStop as exc:
            return self._envelope("compare_journeys","not_found","scheduled_gtfs",STATIC_SOURCE,{"error":str(exc)})
        except ValueError as exc:
            return self._envelope("compare_journeys","invalid","scheduled_gtfs",STATIC_SOURCE,{"error":str(exc)})
        if args.preference in {Preference.cheapest,Preference.ac}:
            return self._envelope("compare_journeys","unsupported",result["data_type"],STATIC_SOURCE,
                {"options":result["options"],"preference":args.preference.value,
                 "reason":"Reliable fare and AC/non-AC classification fields are absent from the imported data."},
                ["Do not claim cheapest or AC service; show options without that filter if the user wants to continue."])
        options=result["options"]
        if args.preference==Preference.earliest:
            upcoming=[] if args.departure_at else self._upcoming(args.origin,args.destination,[o["route_id"] for o in options])
            first_by_route={}
            if args.departure_at:
                for option in options:
                    scheduled=option.get("scheduled",{})
                    if scheduled.get("departure_at"):
                        first_by_route.setdefault(option["route_id"],{"scheduled_departure":scheduled["departure_at"]})
            else:
                for departure in upcoming:first_by_route.setdefault(departure["route_id"],departure)
            def next_live(option):
                live=option.get("live",{})
                board=option.get("origin",{}).get("id")
                predictions=[x.get("predicted_arrival") for x in live.get("arrivals",[])
                             if x.get("stop_id")==board and x.get("predicted_arrival")]
                return min(predictions) if predictions else None
            options.sort(key=lambda o:(0 if next_live(o) else 1,
                next_live(o) or first_by_route.get(o["route_id"],{}).get("scheduled_departure") or o.get("scheduled",{}).get("departure_at") or "9999",o["transfers"]))
            data={"preference":args.preference.value,"options":options,"upcoming_scheduled_departures":upcoming,
                  "live_arrival_predictions_checked":not bool(args.departure_at),"comparison":"scheduled departures at the requested departure time" if args.departure_at else "fresh verified live boarding predictions first; otherwise earliest upcoming scheduled departure using Asia/Kolkata and GTFS service_calendar"}
            caveats=["GTFS has no calendar_dates.txt; exceptional holiday/service changes are not represented.",
                     "Upcoming departures are scheduled, not live predictions."]
        elif args.preference==Preference.fewest_transfers or args.preference==Preference.direct:
            options.sort(key=lambda o:(o["transfers"],o["scheduled"].get("duration_seconds") or 10**9))
            data={"preference":args.preference.value,"options":options,"comparison":"fewest timetable transfers then scheduled duration"}
            caveats=["Transfers use the planner's same-stop and scheduled-time feasibility checks; walking and real-time connection feasibility are unverified."]
        else:
            options.sort(key=lambda o:(o["scheduled"].get("duration_seconds") if o["scheduled"].get("duration_seconds") is not None else 10**9,o["transfers"]))
            data={"preference":args.preference.value,"options":options,"comparison":"scheduled in-vehicle duration then transfers"}
            caveats=["Quickest is ranked by representative scheduled trip duration, not an end-to-end traffic-aware estimate."]
        return self._envelope("compare_journeys","ok",result["data_type"],STATIC_SOURCE,data,caveats)

    def get_bmtc_reference(self,args:BmtcReferenceInput)->dict[str,Any]:
        from app.agent.bmtc_reference import REFERENCE
        references=REFERENCE if args.topic=="all" else {args.topic:REFERENCE[args.topic]}
        return self._envelope("get_bmtc_reference","ok","dated_reference_notes",
            "Government of Karnataka publications and BMTC website",{"references":references},[
                "Reference notes are historical. Confirm current fares, passes, eligibility and contact details with BMTC."])

    def get_fleet_guide(self,args:FleetGuideInput)->dict[str,Any]:
        services=[
            {"name":"Bengaluru Sarige","powertrain":"diesel","air_conditioning":"non-AC guide classification","variants":["older BS4 dark blue and white livery","newer BS6 light blue and white livery"],"typical_use":"ordinary city service"},
            {"name":"Astra","powertrain":"electric","air_conditioning":"non-AC guide classification","variants":["Ashok Leyland violet and white","Tata Starbus EV blue","JBM EV mini bus turquoise"],"typical_use":"electric city service"},
            {"name":"Vajra","powertrain":"diesel","air_conditioning":"AC guide classification","variants":["Volvo city bus"],"typical_use":"AC city service"},
            {"name":"Vayu Vajra","powertrain":"electric","air_conditioning":"AC guide classification","variants":["Switch EiV12"],"typical_use":"airport service"},
        ]
        if args.service:
            query=" ".join(args.service.casefold().split())
            services=[item for item in services if query in item["name"].casefold() or item["name"].casefold() in query]
        return self._envelope("get_fleet_guide","ok" if services else "not_found","curated_local_fleet_guide",
            "BMTC Companion local fleet guide",{"services":services},[
                "Fleet descriptions are curated local guide content, not verified assignments for a particular route or bus.",
                "Fares and AC status per route are not verified in this app.",
            ])

    def execute(self,name:str,arguments:dict[str,Any])->dict[str,Any]:
        if name not in INPUT_MODELS:
            raise ValueError("Tool is not allowlisted")
        model=INPUT_MODELS[name].model_validate(arguments)
        function=getattr(self,name)
        try:
            output=function(model)
        except (AmbiguousStop,NoSuchStop) as exc:
            output=self._ambiguity(name,exc) if isinstance(exc,AmbiguousStop) else self._envelope(name,"not_found","static_gtfs",STATIC_SOURCE,{"error":str(exc)})
        except Exception as exc:
            output=self._envelope(name,"unavailable","unknown","local transit service",{"error":type(exc).__name__},["The transit lookup failed; no result was inferred."])
        return _jsonable(output)

