import os
import re
import sqlite3
from app.transit.database import connect_timetable
import threading
import time
from difflib import SequenceMatcher
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.transit.planner import AmbiguousStop, NoSuchStop
from app.transit.journey_service import make_default_service
from app.transit.natural_language import interpret_transit_query
from app.agent.runtime import AgentChatRequest, GeminiTransitAgent
from app.agent.tools import TransitToolRegistry

DATABASE = os.getenv("BMTC_DATABASE", "data/bmtc.sqlite")
app = FastAPI(title="BMTC AI Transit API", version="0.1.0")
cors_origins=[origin.strip() for origin in os.getenv(
    "BMTC_CORS_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173,http://localhost:4173,http://127.0.0.1:4173",
).split(",") if origin.strip()]
app.add_middleware(CORSMiddleware,allow_origins=cors_origins,allow_credentials=False,
                   allow_methods=["GET","POST"],allow_headers=["Accept","Content-Type"])
journey_service = make_default_service()
transit_agent = GeminiTransitAgent(TransitToolRegistry(journey_service))


class AgentRateLimiter:
    """Small per-process IP window for the optional, billable model endpoint."""
    def __init__(self, limit: int = 12, window_seconds: float = 60):
        self.limit=limit
        self.window_seconds=window_seconds
        self._events={}
        self._lock=threading.Lock()

    def allow(self, key: str) -> bool:
        now=time.monotonic()
        with self._lock:
            events=[t for t in self._events.get(key,[]) if now-t<self.window_seconds]
            if len(events)>=self.limit:
                self._events[key]=events
                return False
            events.append(now)
            self._events[key]=events
            return True


agent_rate_limiter=AgentRateLimiter()

_stop_suggestion_lock=threading.Lock()
_stop_suggestion_index: tuple[tuple[int, int], list[tuple[str, str, float | None, float | None, str, tuple[str, ...]]], dict[str, set[int]]] | None = None


def _stop_search_grams(value: str) -> set[str]:
    padded=f"  {value}  "
    return {padded[index:index+3] for index in range(max(0,len(padded)-2))}


def _get_stop_suggestion_index():
    global _stop_suggestion_index
    stat=os.stat(journey_service.database)
    version=(stat.st_mtime_ns,stat.st_size)
    if _stop_suggestion_index and _stop_suggestion_index[0]==version:
        return _stop_suggestion_index[1],_stop_suggestion_index[2]
    with _stop_suggestion_lock:
        if _stop_suggestion_index and _stop_suggestion_index[0]==version:
            return _stop_suggestion_index[1],_stop_suggestion_index[2]
        with connect_timetable(journey_service.database) as db:
            source_rows=db.execute("SELECT stop_id,name,lat,lon FROM stops").fetchall()
        rows=[]
        postings: dict[str,set[int]]={}
        for stop_id,name,lat,lon in source_rows:
            normalized=" ".join(str(name).casefold().replace("-"," ").split())
            tokens=tuple(re.findall(r"[a-z0-9]+",normalized))
            index=len(rows)
            rows.append((stop_id,name,lat,lon,normalized,tokens))
            for gram in _stop_search_grams(normalized):
                postings.setdefault(gram,set()).add(index)
        _stop_suggestion_index=(version,rows,postings)
        return rows,postings


class PlanRequest(BaseModel):
    origin: str = Field(min_length=2)
    destination: str = Field(min_length=2)
    departure_at: str | None = Field(default=None,min_length=10,max_length=64)
    via_stop: str | None = Field(default=None,min_length=2,max_length=120)
    max_transfers: int = Field(default=2, ge=0, le=3)
    max_transfer_wait_minutes: int = Field(default=30, ge=1, le=45)
    max_walk_m: Literal[300,600,900] = 600


class NaturalLanguageRequest(BaseModel):
    text: str = Field(min_length=5)


class TransitQueryRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    previous_origin: str | None = None
    previous_destination: str | None = None


class NearbyStopRequest(BaseModel):
    latitude: float = Field(ge=-90,le=90,allow_inf_nan=False)
    longitude: float = Field(ge=-180,le=180,allow_inf_nan=False)
    radius_m: float = Field(default=1500,ge=100,le=5000,allow_inf_nan=False)
    limit: int = Field(default=8,ge=1,le=20)


@app.get("/health")
def health():
    return {"status": "ok", "database": DATABASE,
            "gemini_agent_configured":transit_agent.configured,"gemini_model":transit_agent.model}


@app.get("/agent/status")
def agent_status():
    transit_agent.initialize_provider()
    return {"available":transit_agent.available,"model":transit_agent.model,
            "configured":transit_agent.configured,
            "mode":"gemini_tool_agent" if transit_agent.available else "deterministic_only",
            "provider_state":transit_agent.provider_state,
            "request_timeout_seconds":transit_agent.settings.max_request_seconds,
            "reason":transit_agent.diagnostic_reason}


@app.post("/agent/chat")
def agent_chat(body: AgentChatRequest, request: Request):
    client_ip=request.client.host if request.client else "unknown"
    if not agent_rate_limiter.allow(client_ip):
        raise HTTPException(429,"AI request limit reached. Use the deterministic journey and arrival tools while it resets.",
                            headers={"Retry-After":"60"})
    return transit_agent.chat(body)


@app.get("/stops/search")
def search_stop(q: str):
    try:
        stop = journey_service.planner.resolve_stop(q)
        return {"stop": stop.__dict__, "data_type": "static_gtfs"}
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches})
    except NoSuchStop:
        raise HTTPException(404, "No matching stop in the imported dataset")


@app.get("/stops/suggest")
def suggest_stops(q: str = Query(min_length=2,max_length=80), limit: int = Query(default=8,ge=1,le=12)):
    """Read-only autocomplete suggestions; journey matching remains in Planner."""
    query=" ".join(q.casefold().replace("-"," ").split())
    tokens=re.findall(r"[a-z0-9]+",query)
    rows,postings=_get_stop_suggestion_index()
    # Substring matches are cheap over the cached names. For misspellings,
    # use shared trigrams to narrow the edit-distance work to likely names.
    candidate_indexes={index for index,(_,_,_,_,normalized,_) in enumerate(rows) if query in normalized}
    if len(query)>=4:
        query_grams=_stop_search_grams(query)
        overlap_counts: dict[int,int]={}
        for gram in query_grams:
            for index in postings.get(gram,()):
                overlap_counts[index]=overlap_counts.get(index,0)+1
        minimum_overlap=max(1,min(3,(len(query_grams)+3)//4))
        candidate_indexes.update(index for index,count in overlap_counts.items() if count>=minimum_overlap)
    elif not candidate_indexes:
        candidate_indexes.update(index for index,(_,_,_,_,normalized,_) in enumerate(rows) if normalized.startswith(query))
    best_by_name={}
    for index in candidate_indexes:
        stop_id,name,lat,lon,normalized,name_tokens=rows[index]
        ratio=SequenceMatcher(None,query,normalized).ratio()
        if normalized.startswith(query):ratio=max(ratio,.98)
        elif query in normalized:ratio=max(ratio,.90)
        if len(tokens)>1 and all(any(SequenceMatcher(None,token,item).ratio()>=.72 for item in name_tokens) for token in tokens):
            ratio=max(ratio,.82)
        if ratio<.38:continue
        candidate={"id":stop_id,"name":name,"lat":lat,"lon":lon,"score":round(ratio,3)}
        if name not in best_by_name or candidate["score"]>best_by_name[name]["score"]:
            best_by_name[name]=candidate
    suggestions=sorted(best_by_name.values(),key=lambda item:(-item["score"],item["name"]))[:limit]
    return {"query":q,"data_type":"static_gtfs","suggestions":suggestions}


@app.post("/stops/nearby")
def nearby_stops(body: NearbyStopRequest):
    return {"data_type":"static_gtfs","distance_type":"straight_line_gps",
            "radius_m":body.radius_m,"stops":journey_service.planner.nearby_stops(
                body.latitude,body.longitude,radius_m=body.radius_m,limit=body.limit),
            "coordinates_persisted":False}


@app.post("/journeys")
def journeys(body: PlanRequest):
    try:
        return journey_service.search(body.origin, body.destination, max_transfers=body.max_transfers,
            max_transfer_wait_seconds=body.max_transfer_wait_minutes*60,max_walk_m=body.max_walk_m,
            via_stop=body.via_stop,departure_at=body.departure_at)
    except ValueError as e:
        raise HTTPException(422,str(e))
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches})
    except NoSuchStop as e:
        raise HTTPException(404, str(e))


@app.get("/debug/live-rejects")
def debug_live_rejects(stop: str = Query(...), destination: str = Query(...)):
    if os.getenv("BMTC_DEBUG") != "1":
        raise HTTPException(404, "Not found")
    try:
        result=journey_service.search(stop, destination, max_transfers=0)
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches})
    except NoSuchStop as e:
        raise HTTPException(404, str(e))
    arrivals=(result.get("live_stop_board") or {}).get("arrivals") or []
    return {"stop": result.get("origin"), "destination": result.get("destination"),
        "arrivals":[{"route_label":item.get("route_name"), "towards":item.get("towards"),
            "direction_status":item.get("direction_status"),
            "reject_reason":(item.get("journey_check") or {}).get("reject_reason") or item.get("reject_reason")}
            for item in arrivals]}


@app.post("/journeys/scheduled")
def scheduled_journeys(body: PlanRequest):
    """Explicit scheduled-only fallback; this endpoint makes no live-feed calls."""
    try:
        return journey_service.scheduled_search(body.origin, body.destination, max_transfers=body.max_transfers,
            max_transfer_wait_seconds=body.max_transfer_wait_minutes*60,max_walk_m=body.max_walk_m,
            via_stop=body.via_stop,departure_at=body.departure_at)
    except ValueError as e:
        raise HTTPException(422,str(e))
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches})
    except NoSuchStop as e:
        raise HTTPException(404, str(e))


@app.post("/journeys/ask")
def natural_language_journey(body: NaturalLanguageRequest):
    """Deterministic extraction only; all route results come from JourneyService."""
    match = re.search(r"\bfrom\s+(.+?)\s+to\s+(.+?)[?.!]*$", body.text.strip(), re.IGNORECASE)
    if not match:
        raise HTTPException(422, "Use a request containing 'from <origin> to <destination>'.")
    destination=match.group(2).strip()
    via_match=re.search(r"\s+(?:via|through)\s+(.+)$",destination,re.I)
    via_stop=via_match.group(1).strip() if via_match else None
    if via_match:destination=destination[:via_match.start()].strip()
    return journeys(PlanRequest(origin=match.group(1).strip(), destination=destination,via_stop=via_stop))


@app.post("/query")
def commuter_query(body: TransitQueryRequest):
    """Deterministic commuter intent handling backed by GTFS and live APIs."""
    intent = interpret_transit_query(body.text, previous_origin=body.previous_origin,
                                     previous_destination=body.previous_destination)
    if intent.kind == "clarify":
        return {"intent": "clarify", "classification": "scheduled",
                "fastest": intent.fastest, "clarification": intent.clarification,
                "unsupported_preference":intent.unsupported_preference}
    if intent.kind == "unsupported":
        return {"intent":"unsupported","classification":"unavailable",
                "unsupported_preference":intent.unsupported_preference,"clarification":intent.clarification}
    if intent.kind == "arrivals":
        try:
            result = journey_service.arrivals_at(intent.stop or "")
            nearby_result=journey_service.nearby_live_buses_at_stop(intent.stop or "")
            result["nearby_vehicles"]=nearby_result.get("buses",[])
            result["nearby_status"]=nearby_result.get("status")
            result["nearby_error"]=nearby_result.get("error")
            result["nearby_retrieved_at"]=nearby_result.get("retrieved_at")
            result["nearby_radius_m"]=int(nearby_result.get("search_radius_m",1200))
            result["nearby_radius_widened"]=nearby_result.get("radius_widened")
            return {"intent": "arrivals", "stop": intent.stop, "result": result}
        except AmbiguousStop as e:
            raise HTTPException(409, {"error": str(e), "matches": e.matches, "clarification": "Choose the stop that matches your boarding point."})
        except NoSuchStop:
            raise HTTPException(404, {"error": f"I could not find a BMTC stop matching '{intent.stop}'.", "classification": "unavailable"})
    try:
        if intent.fastest:
            result = journey_service.search(intent.origin or "", intent.destination or "", return_limit=200,
                                            via_stop=intent.via_stop)
            options = sorted(result["options"], key=lambda option:
                option["scheduled"].get("duration_seconds") if option["scheduled"].get("duration_seconds") is not None else 10**9)
            result["options"] = options[:10]
            if len(options)>10:
                result.setdefault("candidate_limits",{})["returned_results_truncated"] = True
                result["candidate_limits"]["result_limit"] = 10
                result["candidate_limits"]["returned_results"] = 10
                result["search_completeness"] = "incomplete"
            result["sort_mode"] = "shortest scheduled journey duration"
            result["fastest_note"] = "Fastest is ranked by the imported timetable duration; live arrivals remain separately labeled."
        else:
            result = journey_service.search(intent.origin or "", intent.destination or "",via_stop=intent.via_stop)
        return {"intent": "journey", "fastest": intent.fastest,
                "unsupported_preference":intent.unsupported_preference,
                "preference_caveat":("AC/non-AC classification is not available; these options are unfiltered."
                    if intent.unsupported_preference=="ac" else
                    "Reliable fare data is not available; these options are not ranked by price."
                    if intent.unsupported_preference=="fare" else None),
                "result": result}
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches,
                                  "clarification": "Choose the stop that matches your boarding point."})
    except NoSuchStop as e:
        raise HTTPException(404, {"error": f"I could not find a BMTC stop matching '{e.args[0]}'.", "classification": "unavailable"})


@app.get("/live/arrivals")
def live_arrivals(stop: str):
    try:
        return journey_service.arrivals_at(stop)
    except AmbiguousStop as e:
        raise HTTPException(409, {"error": str(e), "matches": e.matches})
    except NoSuchStop as e:
        raise HTTPException(404, str(e))


@app.get("/live/nearby-buses")
def live_nearby_buses(stop: str, radius_m: int = Query(default=1200, ge=250, le=3000)):
    """Current Reclaim City vehicle positions within a bounded radius of a BMTC stop."""
    try:
        return journey_service.nearby_live_buses_at_stop(stop,radius_m)
    except AmbiguousStop as e:
        raise HTTPException(409,{"error":str(e),"matches":e.matches})
    except NoSuchStop:
        raise HTTPException(404,"No matching BMTC stop")


@app.get("/live/near-stop")
def live_near_stop(stop: str, radius_m: int = Query(default=600, ge=250, le=3000),
                   include_passed: bool = False):
    """Live vehicles around any imported stop, with one bounded radius widening."""
    try:
        return journey_service.nearby_live_buses_at_stop(stop,radius_m,include_passed=include_passed)
    except AmbiguousStop as e:
        raise HTTPException(409,{"error":str(e),"matches":e.matches})
    except NoSuchStop:
        raise HTTPException(404,"No matching BMTC stop")




@app.get("/live/health")
def live_health():
    return journey_service.live_health()


@app.get("/live/routes/{route_id}/vehicles")
def live_vehicles(route_id: str):
    return journey_service.vehicles_on_route(route_id)

