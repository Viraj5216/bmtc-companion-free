"""Shared read-only live source selection for near-stop and route queries.

The provider responses stay source-tagged. Records are only coalesced when the
providers expose the same vehicle identifier; this module never manufactures a
position or arrival estimate.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import os
import logging
import threading
import time
from typing import Any, Protocol

logger=logging.getLogger(__name__)


class LiveSource(Protocol):
    name: str

    def near_stop(self, latitude: float, longitude: float, radius_m: int) -> dict[str, Any]: ...
    def route_vehicles(self, route_id: str) -> dict[str, Any]: ...
    def status(self) -> dict[str, Any]: ...


class RequestBudget:
    """Process-wide request pacing plus short per-key cache/single-flight."""
    _pace_lock = threading.Lock()
    _last_request = 0.0

    def __init__(self, cache_seconds: float = 20.0):
        self.cache_seconds = cache_seconds
        self._lock = threading.RLock()
        self._cache: dict[tuple[str, str], tuple[float, Any]] = {}
        self._pending: dict[tuple[str, str], threading.Event] = {}
        self._blocked_until: dict[str, float] = {}
        self._failures: dict[str, int] = {}
        self._stats: dict[str, deque[dict[str, Any]]] = {}
        self._last_http_status: dict[str, int | None] = {}
        self._last_error_type: dict[str, str | None] = {}

    @classmethod
    def pace(cls) -> None:
        # 2 requests/second total across both providers and all clients.
        with cls._pace_lock:
            delay = .5 - (time.monotonic() - cls._last_request)
            if delay > 0:
                time.sleep(delay)
            cls._last_request = time.monotonic()

    def fetch(self, source: str, key: str, call, *, timeout: float = 10.0):
        cache_key = (source, key)
        while True:
            with self._lock:
                now = time.monotonic()
                cached = self._cache.get(cache_key)
                if cached and now < cached[0]:
                    return cached[1]
                if self._blocked_until.get(source, 0) > now:
                    return None
                event = self._pending.get(cache_key)
                if event is None:
                    event = threading.Event()
                    self._pending[cache_key] = event
                    break
            if not event.wait(timeout):
                return None
        started = time.monotonic()
        try:
            result = call()
            status = str(result.get("status", "available")) if isinstance(result, dict) else "available"
            code = result.get("http_status") if isinstance(result, dict) else None
            error_text = str(result.get("error", "")) if isinstance(result, dict) else ""
            if code is None:
                code = 403 if "403" in error_text else 429 if "429" in error_text else None
            if code in (403, 429):
                with self._lock:
                    self._blocked_until[source] = time.monotonic() + 300
            if code is not None:
                with self._lock:
                    self._last_http_status[source]=int(code)
                    self._last_error_type[source]=None if int(code)<400 else "HTTPError"
            if status in ("unavailable", "stale"):
                with self._lock:
                    failures = self._failures.get(source, 0) + 1
                    self._failures[source] = failures
                    self._blocked_until[source] = max(self._blocked_until.get(source, 0),
                        time.monotonic() + min(300, 2 ** min(failures, 8)))
            else:
                with self._lock:
                    self._failures[source] = 0
            with self._lock:
                self._cache[cache_key] = (time.monotonic() + self.cache_seconds, result)
                samples = self._stats.setdefault(source, deque(maxlen=100))
                samples.append({"ok": status not in ("unavailable", "stale"),
                    "latency_ms": round((time.monotonic() - started) * 1000),
                    "empty": not bool(result.get("buses")) if isinstance(result, dict) else True,
                    "gps_age_seconds": min((b.get("gps_age_seconds", 10**9) for b in result.get("buses", [])), default=None)
                        if isinstance(result, dict) else None})
            return result
        except Exception as exc:
            response_code=getattr(exc,"code",None)
            with self._lock:
                if response_code is not None:
                    self._last_http_status[source]=int(response_code)
                self._last_error_type[source]=type(exc).__name__
                failures = self._failures.get(source, 0) + 1
                self._failures[source] = failures
                cooldown=300 if response_code in (403,429) else min(300, 2 ** min(failures, 8))
                self._blocked_until[source] = time.monotonic() + cooldown
                self._stats.setdefault(source, deque(maxlen=100)).append({"ok": False,
                    "latency_ms": round((time.monotonic() - started) * 1000), "empty": True,
                    "gps_age_seconds": None})
            return None
        finally:
            with self._lock:
                self._pending.pop(cache_key, None)
                event.set()

    def health(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            result = {}
            for source, samples in self._stats.items():
                values = list(samples)
                latencies = sorted(row["latency_ms"] for row in values)
                ages = sorted(row["gps_age_seconds"] for row in values if row["gps_age_seconds"] is not None)
                median = lambda rows: rows[len(rows) // 2] if rows else None
                result[source] = {"samples": len(values),
                    "success_rate": round(sum(row["ok"] for row in values) / len(values), 3) if values else None,
                    "median_latency_ms": median(latencies), "median_gps_age_seconds": median(ages),
                    "empty_rate": round(sum(row["empty"] for row in values) / len(values), 3) if values else None,
                    "last_http_status":self._last_http_status.get(source),
                    "last_error_type":self._last_error_type.get(source),
                    "circuit_open": self._blocked_until.get(source, 0) > now,
                    "circuit_retry_after_seconds": max(0, round(self._blocked_until.get(source, 0) - now))}
            return {"retrieved_at": datetime.now(timezone.utc).isoformat(), "sources": result}

    def status_for(self, source: str) -> dict[str, Any]:
        with self._lock:
            return {"last_http_status":self._last_http_status.get(source),
                "last_error_type":self._last_error_type.get(source),
                "circuit_open":self._blocked_until.get(source,0)>time.monotonic()}

    def block(self, source: str, *, status_code: int | None = None, seconds: int = 300) -> None:
        with self._lock:
            self._blocked_until[source]=max(self._blocked_until.get(source,0),time.monotonic()+seconds)
            if status_code is not None:
                self._last_http_status[source]=status_code
                self._last_error_type[source]="HTTPError"


DEFAULT_REQUEST_BUDGET=RequestBudget()


class DirectNammaSource:
    name = "bmtc_direct"

    def __init__(self, service):
        self.service = service

    def near_stop(self, latitude: float, longitude: float, radius_m: int) -> dict[str, Any]:
        return self.service.nearby_buses(latitude, longitude, radius_m)

    def status(self) -> dict[str, Any]:
        return self.service.public_status()

    def route_vehicles(self, route_id: str) -> dict[str, Any]:
        return self.service.route_vehicles(route_id)


class ReclaimCitySource:
    """Adapter for the published Bengaluru GTFS-Realtime JSON feeds."""
    name = "reclaim_city"

    def __init__(self, snapshot_cache, registry, database: str):
        self.snapshot_cache = snapshot_cache
        self.registry = registry
        self.database = database

    def status(self) -> dict[str, Any]:
        snapshot = self.snapshot_cache.get()
        status = snapshot.get("status")
        source_state=self.snapshot_cache.client.request_budget.status_for("reclaim_city")
        return {"source": self.name, "status": status.status if status else "unavailable",
            "retrieved_at": status.retrieved_at.isoformat() if status else None,
            "feed_timestamp": status.generated_at.isoformat() if status and status.generated_at else None,
            "static_feed_version": status.static_feed_version if status else None,
            "http_status":source_state.get("last_http_status"),
            "error": status.error if status else "status_missing"}

    def route_vehicles(self, route_id: str) -> dict[str, Any]:
        snapshot=self.snapshot_cache.get()
        feed=snapshot.get("vehicles")
        now=datetime.now(timezone.utc)
        if not feed or feed.status!="available":
            return {"status":"unavailable","source":self.name,"vehicles":[],"error":"vehicle_feed_unavailable"}
        vehicles=[]
        for item in feed.records:
            age=(now-item.position_timestamp.astimezone(timezone.utc)).total_seconds()
            if self.registry.local_route_id(item.route_id or "")!=route_id or age>120 or item.gps_fix_age_seconds>120:
                continue
            vehicles.append(item.model_dump(mode="json"))
        return {"status":"available" if vehicles else "empty","source":self.name,
            "retrieved_at":feed.retrieved_at.isoformat(),"vehicles":vehicles,"error":None}

    def near_stop(self, latitude: float, longitude: float, radius_m: int) -> dict[str, Any]:
        from app.transit.planner import Planner
        snapshot = self.snapshot_cache.get()
        feed = snapshot.get("vehicles")
        status = snapshot.get("status")
        now = datetime.now(timezone.utc)
        expected_version=(self.registry.sources.get("reclaim_city_static_gtfs",{}) or {}).get("feed_version")
        observed_version=status.static_feed_version if status else None
        version_compatible=bool(expected_version and observed_version and expected_version==observed_version)
        if not feed or feed.status != "available":
            source_state=self.snapshot_cache.client.request_budget.status_for("reclaim_city")
            return {"status": "unavailable", "source": self.name, "buses": [],
                "retrieved_at": feed.retrieved_at.isoformat() if feed else now.isoformat(),
                "http_status":source_state.get("last_http_status"),
                "error": feed.error if feed else "vehicle_feed_missing"}
        buses = []
        for vehicle in feed.records:
            age = (now - vehicle.position_timestamp.astimezone(timezone.utc)).total_seconds()
            if age < -30 or age > 120 or vehicle.gps_fix_age_seconds > 120:
                continue
            distance = Planner._distance_m(latitude, longitude, vehicle.latitude, vehicle.longitude)
            if distance > radius_m:
                continue
            local_route = self.registry.local_route_id(vehicle.route_id) if vehicle.route_id else None
            local_trip = self.registry.local_trip_id(vehicle.trip_id) if vehicle.trip_id else None
            local_stop = self.registry.local_stop_id(vehicle.current_stop_id) if vehicle.current_stop_id else None
            sequence_valid=False
            position_consistent=False
            if local_trip and local_route and local_stop and vehicle.current_stop_sequence is not None:
                import sqlite3
                with sqlite3.connect(self.database) as db:
                    trip_row=db.execute("SELECT route_id FROM trips WHERE trip_id=?",(local_trip,)).fetchone()
                    stop_row=db.execute("SELECT lat,lon FROM stops WHERE stop_id=?",(local_stop,)).fetchone()
                    route_stops=db.execute("""SELECT s.stop_id,s.lat,s.lon FROM stop_times st
                        JOIN trips t ON t.trip_id=st.trip_id JOIN stops s ON s.stop_id=st.stop_id
                        WHERE st.trip_id=? ORDER BY st.seq""",(local_trip,)).fetchall()
                seq_index=int(vehicle.current_stop_sequence)-1
                sequence_valid=bool(trip_row and trip_row[0]==local_route and 0<=seq_index<len(route_stops)
                    and route_stops[seq_index][0]==local_stop)
                if sequence_valid and route_stops[seq_index][1] is not None and route_stops[seq_index][2] is not None:
                    from app.transit.planner import Planner
                    start=max(0,seq_index-1); end=min(len(route_stops),seq_index+2)
                    nearest=min((Planner._distance_m(vehicle.latitude,vehicle.longitude,float(row[1]),float(row[2]))
                        for row in route_stops[start:end] if row[1] is not None and row[2] is not None),default=float("inf"))
                    position_consistent=nearest<=1500
            route_name = None
            if local_route:
                import sqlite3
                with sqlite3.connect(self.database) as db:
                    row = db.execute("SELECT short_name,long_name FROM routes WHERE route_id=?", (local_route,)).fetchone()
                route_name = (row[0] or row[1]) if row else None
            buses.append({"vehicle_id": vehicle.vehicle_id or vehicle.entity_id,
                "registration": vehicle.registration, "route_id": vehicle.route_id,
                "local_route_id": local_route, "route_name": route_name or vehicle.route_id,
                "trip_id": vehicle.trip_id, "local_trip_id": local_trip,
                "trip_mapping": "VERIFIED" if local_trip and local_route and version_compatible and sequence_valid and position_consistent else "UNMATCHED",
                "latitude": vehicle.latitude, "longitude": vehicle.longitude,
                "bearing": vehicle.bearing, "gps_timestamp": vehicle.position_timestamp.isoformat(),
                "gps_age_seconds": max(0, round(age)), "distance_to_stop_m": round(distance),
                "current_stop_id": vehicle.current_stop_id, "local_stop_id": local_stop,
                "current_stop_sequence": vehicle.current_stop_sequence,
                "direction_status": "direction_unverified", "source": self.name,
                "static_feed_version":observed_version,
                "mapping_warning":None if version_compatible else "static_feed_version_unknown_or_mismatched",
                "position_consistent_with_sequence":position_consistent,
                "verification_level": "trip_verified" if local_trip and version_compatible and sequence_valid and position_consistent else "route_level"})
        return {"status": "available" if buses else "empty", "source": self.name,
            "retrieved_at": feed.retrieved_at.isoformat(),
            "feed_timestamp": feed.feed_timestamp.isoformat() if feed.feed_timestamp else None,
            "static_feed_version": feed.feed_version,
            "feed_static_version": status.static_feed_version if status else None,
            "buses": buses, "error": None}


class DisabledOfficialGtfsRt:
    """Configuration-only placeholder until BMTC publishes an official URL."""
    name = "official_gtfs_rt"

    def near_stop(self, latitude: float, longitude: float, radius_m: int) -> dict[str, Any]:
        return {"status": "disabled", "source": self.name, "buses": [], "error": "official_feed_not_configured"}

    def status(self) -> dict[str, Any]:
        return {"status": "disabled", "source": self.name}

    def route_vehicles(self, route_id: str) -> dict[str, Any]:
        return {"status":"disabled","source":self.name,"vehicles":[],"error":"official_feed_not_configured"}


class LiveSourceSelector:
    """Use source order as a tie-break; prefer fresh and more complete data."""
    def __init__(self, sources: dict[str, LiveSource], budget: RequestBudget | None = None):
        self.sources = sources
        self.budget = budget or RequestBudget()
        configured = os.getenv("LIVE_SOURCE_ORDER", "bmtc_direct").split(",")
        # Environment configuration may prioritize configured sources, but it
        # cannot activate a provider that production did not register.
        self.order = [name.strip() for name in configured if name.strip() in sources]

    def _ready(self,name: str,source: LiveSource) -> bool:
        state=self.budget.fetch(name,"status",source.status,timeout=10)
        return bool(state and state.get("status")=="available")

    def near_stop(self, latitude: float, longitude: float, radius_m: int) -> dict[str, Any]:
        results = []
        for name in self.order:
            if os.getenv(f"LIVE_{name.upper()}_ENABLED", "true").casefold() != "true":
                continue
            source = self.sources.get(name)
            if source is None or not self._ready(name,source):
                continue
            key = f"{latitude:.5f}:{longitude:.5f}:{radius_m}"
            result = self.budget.fetch(name, key,
                lambda src=source: src.near_stop(latitude, longitude, radius_m))
            if result:
                results.append(result)
        if not results:
            return {"status": "unavailable", "buses": [], "error": "live_sources_unavailable"}
        # Prefer the set with fresh fixes and coverage. Don't combine distinct
        # IDs across providers; for exact duplicate IDs preserve the fresher.
        def score(result):
            buses = result.get("buses", [])
            fresh = [b for b in buses if b.get("gps_age_seconds", 10**9) <= 120]
            age = min((b.get("gps_age_seconds", 10**9) for b in fresh), default=10**9)
            return (bool(fresh), len(fresh), -age)
        results.sort(key=score, reverse=True)
        chosen = dict(results[0])
        chosen_buses = {bus.get("vehicle_id"): dict(bus) for bus in chosen.get("buses", [])}
        for other in results[1:]:
            for bus in other.get("buses", []):
                current_key=next((key for key,current_bus in chosen_buses.items()
                    if (current_bus.get("vehicle_id") and bus.get("vehicle_id") and
                        str(current_bus["vehicle_id"])==str(bus["vehicle_id"])) or
                       (current_bus.get("registration") and bus.get("registration") and
                        str(current_bus["registration"])==str(bus["registration"]))),None)
                if current_key is not None:
                    current = chosen_buses[current_key]
                    # A fresh, exact vehicle identity from Reclaim may add a
                    # trip hint to Namma. Keep its provenance explicit and
                    # never join on route label, coordinates, or fuzzy plates.
                    current_source=str(current.get("source") or chosen.get("source") or "")
                    other_source=str(bus.get("source") or other.get("source") or "")
                    if "namma" in current_source.casefold() and other_source == "reclaim_city":
                        same_identity=(current.get("vehicle_id") and bus.get("vehicle_id") and
                            str(current["vehicle_id"])==str(bus["vehicle_id"])) or (
                            current.get("registration") and bus.get("registration") and
                            str(current["registration"])==str(bus["registration"]))
                        reclaim_age=bus.get("gps_age_seconds")
                        try: reclaim_fresh=reclaim_age is not None and 0<=float(reclaim_age)<=120
                        except (TypeError,ValueError): reclaim_fresh=False
                        try: namma_fresh=0<=float(current.get("gps_age_seconds",10**9))<=120
                        except (TypeError,ValueError): namma_fresh=False
                        if (same_identity and reclaim_fresh and namma_fresh and
                                bus.get("trip_mapping")=="VERIFIED" and bus.get("local_trip_id")):
                            current["reclaim_trip_identity"]={
                                "local_trip_id":str(bus["local_trip_id"]),
                                "source_trip_id":bus.get("trip_id"),
                                "source_route_id":bus.get("route_id"),
                                "local_stop_id":bus.get("local_stop_id"),
                                "current_stop_sequence":bus.get("current_stop_sequence"),
                                "gps_age_seconds":float(reclaim_age),
                                "evidence_label":"trip inferred by Reclaim City",
                                "evidence_status":"verified_in_source"}
                        elif same_identity and bus.get("local_trip_id"):
                            current.setdefault("cross_source_evidence_rejected",[]).append(
                                "Reclaim City identity was stale or its trip mapping was not verified")
                    # Preserve prior coalescing semantics: only replace a
                    # duplicate feed record when vehicle IDs themselves match.
                    same_vehicle_id=bool(current.get("vehicle_id") and bus.get("vehicle_id") and
                        str(current["vehicle_id"])==str(bus["vehicle_id"]))
                    if same_vehicle_id and bus.get("gps_age_seconds", 10**9) < current.get("gps_age_seconds", 10**9):
                        chosen_buses[current_key] = dict(bus)
                        chosen_buses[current_key]["duplicate_sources"] = [current.get("source"), bus.get("source")]
        chosen["buses"] = list(chosen_buses.values())
        chosen["source_selection"] = {"queried": [r.get("source") for r in results],
            "selected": chosen.get("source"), "fallback_used": len(results) > 1,
            "comparison": "freshness_then_vehicle_count; exact vehicle IDs only"}
        logger.info("live_source_response type=near_stop source=%s status=%s buses=%d queried=%s",
            chosen.get("source"),chosen.get("status"),len(chosen.get("buses",[])),
            ",".join(str(item.get("source")) for item in results))
        return chosen

    def route_vehicles(self, route_id: str) -> dict[str, Any]:
        results=[]
        for name in self.order:
            if os.getenv(f"LIVE_{name.upper()}_ENABLED", "true").casefold()!="true":
                continue
            source=self.sources.get(name)
            if source is None or not self._ready(name,source):
                continue
            result=self.budget.fetch(name,f"route:{route_id}",lambda src=source:src.route_vehicles(route_id))
            if result:
                results.append(result)
        if not results:
            return {"status":"unavailable","vehicles":[],"error":"live_sources_unavailable"}
        results.sort(key=lambda item:(bool(item.get("vehicles")),len(item.get("vehicles",[]))),reverse=True)
        logger.info("live_source_response type=route_vehicles source=%s status=%s vehicles=%d queried=%s",
            results[0].get("source"),results[0].get("status"),len(results[0].get("vehicles",[])),
            ",".join(str(item.get("source")) for item in results))
        return {**results[0],"source_selection":{"queried":[item.get("source") for item in results],
            "selected":results[0].get("source")}}

