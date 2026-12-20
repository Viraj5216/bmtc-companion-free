"""Targeted Namma BMTC 2.0 route matching and live snapshots.

Only routes needed by an already selected GTFS journey are discovered. A live
route is accepted only after its complete ordered stop sequence maps to the
selected GTFS trip; route-name equality is candidate filtering, never proof.
"""
from __future__ import annotations

from datetime import datetime, timezone
from math import isfinite
import json
import os
import re
import threading
import time
from typing import Any
from zoneinfo import ZoneInfo
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4
from app.integrations.live_sources import RequestBudget

import sqlite3


BASE_URL = "https://production.zophop.com"
GEOQUERY_URL = "https://geoquery.zophop.com"
SOURCE = "Namma BMTC 2.0 live feed"
MAX_RECORD_AGE_SECONDS = 120


def _norm(value: Any) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split())


def _parse_json_string(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def _pace_live_request() -> None:
    # Shared process-wide with the Reclaim City adapter.
    from app.integrations.live_sources import RequestBudget
    RequestBudget.pace()


class NammaBmtcLiveService:
    """One cached, bounded HTTP + Socket.IO service shared by planner and tools."""
    def __init__(self, database: str, *, timeout_seconds: float | None = None,
                 http_get=None, http_post=None, socketio_factory=None, now_fn=None,
                 request_budget: RequestBudget | None = None):
        self.database = database
        self.timeout = max(1.0, min(8.0, timeout_seconds or float(os.getenv("BMTC_LIVE_HTTP_TIMEOUT_SECONDS", "5"))))
        self.http_get = http_get or self._http_get
        self.http_post = http_post or self._http_post
        self.socketio_factory = socketio_factory
        self.request_budget=request_budget or RequestBudget()
        self.now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self._config_cache: tuple[float, dict[str, Any]] | None = None
        self._routes: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}
        self._details: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._mapping: dict[tuple[str, str, str, str], tuple[float, dict[str, Any]]] = {}
        self._route_mapping: dict[str, tuple[float, dict[str, Any]]] = {}

    @staticmethod
    def _http_get(url: str, timeout: float) -> Any:
        _pace_live_request()
        request = Request(url, headers={"Accept": "application/json", "User-Agent": "BMTC-Companion/1.0"})
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            return json.loads(response.read(2_000_000))

    @staticmethod
    def _http_post(url: str, body: dict[str, Any], timeout: float) -> Any:
        _pace_live_request()
        request = Request(url, data=json.dumps(body).encode(), headers={
            "Accept": "application/json", "Content-Type": "application/json",
            "User-Agent": "BMTC-Companion/1.0"}, method="POST")
        with urlopen(request, timeout=timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            return json.loads(response.read(2_000_000))

    def nearby_buses(self, latitude: float, longitude: float, radius_m: int = 1200) -> dict[str, Any]:
        """Fetch actual buses around one stop using the documented public geo-query."""
        body={"metaData":{"appVer":1340,"deviceId":"generic-client","locale":"en","userId":""},
              "requiredFields":{"nearbyBuses":{"lat":str(latitude),"lng":str(longitude),
                                                 "radius":str(max(250,min(3000,int(radius_m))))}}}
        try:
            key=f"{GEOQUERY_URL}/nearbybus/v2/city/bengaluru:{body['requiredFields']['nearbyBuses']}"
            response=self.request_budget.fetch("bmtc_direct",key,
                lambda:self.http_post(f"{GEOQUERY_URL}/nearbybus/v2/city/bengaluru",body,self.timeout),timeout=self.timeout+1)
            if response is None:
                raise RuntimeError("live_source_circuit_open_or_request_failed")
            raw=response.get("buses",[]) if isinstance(response,dict) else []
            now=self.now_fn().astimezone(timezone.utc)
            buses=[]
            for item in raw if isinstance(raw,list) else []:
                if not isinstance(item,dict):
                    continue
                params=item.get("parameters") or {}; session=item.get("session") or {}
                try:
                    lat=float(params.get("lat")); lon=float(params.get("lon"))
                    stamp_value=float(params.get("time"))
                    # OpenAPI gives epoch timestamps as integers in observed data;
                    # accept seconds only for a seconds-scale epoch.
                    stamp=datetime.fromtimestamp(stamp_value/1000 if stamp_value>10**11 else stamp_value,timezone.utc)
                    age=(now-stamp).total_seconds()
                    if not (isfinite(lat) and isfinite(lon) and -90<=lat<=90 and -180<=lon<=180):
                        continue
                    if not -30<=age<=MAX_RECORD_AGE_SECONDS:
                        continue
                except (TypeError,ValueError,OverflowError,OSError):
                    continue
                buses.append({"vehicle_id":session.get("_vehicleId"),"registration":session.get("_vehicleId"),
                    "route_id":session.get("_routeId"),"route_name":session.get("_routeName"),
                    "from_name":session.get("_fromName"),"to_name":session.get("_toName"),
                    "latitude":lat,"longitude":lon,"gps_timestamp":stamp.isoformat(),
                    "gps_age_seconds":max(0,int(age)),"next_stop_id":params.get("nextStopId"),
                    "next_stop_name":params.get("nextStopName"),"next_stop_eta_value":params.get("nextStopEta"),
                    "bearing":params.get("bearing",params.get("heading")),
                    "next_stop_eta_unit":None,"is_halted":params.get("isHalted"),"verification_level":"live_feed_position"})
            return {"status":"available" if buses else "empty","source":SOURCE,
                    "http_status":response.get("__http_status"),
                    "retrieved_at":now.isoformat(),"search_radius_m":body["requiredFields"]["nearbyBuses"]["radius"],
                    "buses":buses,"error":None}
        except HTTPError as exc:
            return {"status":"unavailable","source":SOURCE,
                    "retrieved_at":self.now_fn().astimezone(timezone.utc).isoformat(),
                    "search_radius_m":body["requiredFields"]["nearbyBuses"]["radius"],"buses":[],
                    "http_status":exc.code,"error":f"HTTP {exc.code}:nearby_live_feed_unavailable"}
        except Exception as exc:
            source_state=self.request_budget.status_for("bmtc_direct")
            return {"status":"unavailable","source":SOURCE,
                    "retrieved_at":self.now_fn().astimezone(timezone.utc).isoformat(),
                    "search_radius_m":body["requiredFields"]["nearbyBuses"]["radius"],"buses":[],
                    "http_status":source_state.get("last_http_status"),
                    "error":f"{type(exc).__name__}:nearby_live_feed_unavailable"}

    def public_status(self) -> dict[str, Any]:
        """Check the documented unauthenticated live configuration endpoint."""
        try:
            config=self._config()
            connection=config.get("connection",{})
            subscriptions=config.get("subscriptions",{})
            return {"status":"available","source":SOURCE,
                "retrieved_at":self.now_fn().astimezone(timezone.utc).isoformat(),
                "socket_base_url":connection.get("baseUrl"),"socket_path":connection.get("path"),
                "subscriptions":sorted(subscriptions) if isinstance(subscriptions,dict) else [],
                "error":None}
        except HTTPError as exc:
            return {"status":"unavailable","source":SOURCE,"http_status":exc.code,
                "retrieved_at":self.now_fn().astimezone(timezone.utc).isoformat(),
                "error":f"HTTP {exc.code}:live_configuration_unavailable"}
        except Exception as exc:
            source_state=self.request_budget.status_for("bmtc_direct")
            return {"status":"unavailable","source":SOURCE,
                "http_status":source_state.get("last_http_status"),
                "retrieved_at":self.now_fn().astimezone(timezone.utc).isoformat(),
                "error":f"{type(exc).__name__}:live_configuration_unavailable"}

    def route_vehicles(self, live_route_id: str) -> dict[str, Any]:
        """Fetch one bounded route-channel snapshot using its live feed ID."""
        ref=f"routes:{live_route_id}"
        payloads,error=self._socket_snapshot([ref])
        retrieved=self.now_fn().astimezone(timezone.utc)
        vehicles=[]
        for key,record in self._records(payloads.get(ref)):
            try:
                latitude=float(record.get("_latitude",(record.get("lP") or {}).get("lt")))
                longitude=float(record.get("_longitude",(record.get("lP") or {}).get("ln")))
                timestamp=float(record.get("psTime") or record.get("tS") or (record.get("lP") or {}).get("tS"))
                stamp=datetime.fromtimestamp(timestamp/1000 if timestamp>10**11 else timestamp,timezone.utc)
                age=(retrieved-stamp).total_seconds()
                if not (isfinite(latitude) and isfinite(longitude) and -90<=latitude<=90 and -180<=longitude<=180):
                    continue
                if not -30<=age<=MAX_RECORD_AGE_SECONDS:
                    continue
                vehicles.append({"vehicle_id":key,"registration":record.get("vNo"),
                    "route_id":live_route_id,"latitude":latitude,"longitude":longitude,
                    "bearing":record.get("bearing"),"gps_timestamp":stamp.isoformat(),
                    "gps_age_seconds":max(0,round(age)),"source":SOURCE,
                    "trip_id_mapping":"UNMATCHED","verification_level":"route_level"})
            except (TypeError,ValueError,OverflowError,OSError):
                continue
        return {"status":"available" if vehicles else "empty" if not error else "unavailable",
            "source":SOURCE,"route_id":live_route_id,"retrieved_at":retrieved.isoformat(),
            "vehicles":vehicles,"error":error}

    def _get(self, path: str, params: dict[str, Any]) -> Any:
        url=f"{BASE_URL}{path}?{urlencode(params)}"
        result=self.request_budget.fetch("bmtc_direct",url,lambda:self.http_get(url,self.timeout),timeout=self.timeout+1)
        if result is None:
            raise RuntimeError("live_source_circuit_open_or_request_failed")
        return result

    def _config(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            if self._config_cache and now < self._config_cache[0]:
                return self._config_cache[1]
            meta = {"androidModel": "generic-client", "androidVersionCode": 1,
                    "city": "bengaluru", "language": "en", "osVersion": 35}
            result = self._get("/configuration/crts/live/v2/cities/bengaluru", {"meta": json.dumps(meta, separators=(",", ":"))})
            connection = result.get("connection") if isinstance(result, dict) else None
            if not isinstance(connection, dict) or not connection.get("baseUrl") or not connection.get("path"):
                raise RuntimeError("live_socket_configuration_missing")
            self._config_cache = (now + 3600, result)
            return result

    def _route_candidates(self, origin_id: str, destination_id: str) -> list[dict[str, Any]]:
        key = (origin_id, destination_id)
        with self._lock:
            now = time.monotonic()
            if key in self._routes and now < self._routes[key][0]:
                return self._routes[key][1]
        result = self._get(f"/scheduler_v4/v5/bengaluru/routesbetweenstops", {
            "fromStopId": origin_id, "toStopId": destination_id, "mTicketEnabled": "false"})
        candidates = result if isinstance(result, list) else []
        with self._lock:
            self._routes[key] = (time.monotonic() + 300, candidates)
        return candidates

    def _route_details(self, live_route_id: str) -> list[dict[str, Any]]:
        with self._lock:
            now = time.monotonic()
            if live_route_id in self._details and now < self._details[live_route_id][0]:
                return self._details[live_route_id][1]
        day = self.now_fn().astimezone(ZoneInfo("Asia/Kolkata")).strftime("%A")
        meta = {"city": "bengaluru", "osVersion": 35, "language": "en",
                "androidModel": "generic-client", "androidVersionCode": 1}
        result = self._get("/scheduler_v4/v4/bengaluru/routedetails", {
            "route_id": live_route_id, "day": day,
            "meta": json.dumps(meta, separators=(",", ":"))})
        route = result.get("route") if isinstance(result, dict) else None
        stops = route.get("stopSequenceWithDetails") if isinstance(route, dict) else None
        details = stops if isinstance(stops, list) else []
        with self._lock:
            self._details[live_route_id] = (time.monotonic() + 3600, details)
        return details

    @staticmethod
    def _live_stop_id(stop: dict[str, Any]) -> str | None:
        value = stop.get("stop_id") or stop.get("id")
        return str(value) if value else None

    def _local_trip_sequence(self, trip_id: str, route_id: str) -> list[tuple[str, str, float | None, float | None]]:
        with sqlite3.connect(self.database) as db:
            row = db.execute("SELECT route_id FROM trips WHERE trip_id=?", (trip_id,)).fetchone()
            if not row or row[0] != route_id:
                return []
            return [(str(sid), str(name), lat, lon) for sid, name, lat, lon in db.execute(
                """SELECT st.stop_id,s.name,s.lat,s.lon FROM stop_times st
                   JOIN stops s ON s.stop_id=st.stop_id WHERE st.trip_id=? ORDER BY st.seq""", (trip_id,))]

    def _map_live_sequence(self, live_stops: list[dict[str, Any]], local_sequence) -> list[tuple[str, str | None]] | None:
        if not live_stops or not local_sequence:
            return None
        with sqlite3.connect(self.database) as db:
            rows = db.execute("SELECT stop_id,name,lat,lon FROM stops").fetchall()
        by_id = {str(row[0]): row for row in rows}
        mapped=[]
        for live in live_stops:
            live_id=self._live_stop_id(live)
            name=live.get("stop_name") or live.get("name")
            lat=live.get("stop_lat", live.get("lat")); lon=live.get("stop_lon", live.get("lon"))
            if not name:
                return None
            if live_id in by_id:
                row=by_id[live_id]
                if _norm(row[1]) != _norm(name):
                    return None
                mapped.append((live_id, live_id))
                continue
            try:
                lat, lon = float(lat), float(lon)
            except (TypeError, ValueError):
                return None
            matches=[]
            for sid, local_name, local_lat, local_lon in rows:
                if _norm(local_name) != _norm(name) or local_lat is None or local_lon is None:
                    continue
                # Coordinates corroborate the name; neither is sufficient alone.
                distance=((float(local_lat)-lat)**2 + (float(local_lon)-lon)**2)**0.5 * 111_000
                if distance <= 30:
                    matches.append(str(sid))
            if len(matches) != 1:
                return None
            mapped.append((matches[0], live_id))
        return mapped

    def match_live_route(self, live_route_id: str, live_route_name: str | None = None) -> dict[str, Any]:
        """Map one dynamic live direction only when its full ordered stops match GTFS."""
        with self._lock:
            cached=self._route_mapping.get(str(live_route_id))
            if cached and time.monotonic()<cached[0]:
                return cached[1]
        details=self._route_details(str(live_route_id))
        failure={"confidence":"UNMATCHED","reason":"no_complete_ordered_gtfs_route_match"}
        if not details:
            return failure
        mapped=None
        with sqlite3.connect(self.database) as db:
            routes=db.execute("SELECT route_id,short_name,long_name FROM routes").fetchall()
        wanted=_norm(live_route_name)
        possible_routes={str(route) for route,short,long in routes
            if wanted and wanted in {_norm(short),_norm(long)}}
        # Name only narrows the search. Every stop and its order must still match.
        matches=[]
        for route_id in possible_routes:
            with sqlite3.connect(self.database) as db:
                trip_rows=db.execute("""SELECT st.trip_id,st.stop_id,s.name,s.lat,s.lon
                    FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id
                    JOIN stops s ON s.stop_id=st.stop_id WHERE t.route_id=?
                    ORDER BY st.trip_id,st.seq""",(route_id,)).fetchall()
            patterns={}
            for trip_id,stop_id,name,lat,lon in trip_rows:
                patterns.setdefault(str(trip_id),[]).append((str(stop_id),str(name),lat,lon))
            unique_patterns=set()
            for sequence in patterns.values():
                ids=tuple(row[0] for row in sequence)
                if not ids or ids in unique_patterns:
                    continue
                unique_patterns.add(ids)
                candidate=self._map_live_sequence(details,sequence)
                if candidate and tuple(local for local,_ in candidate)==ids:
                    matches.append((route_id,candidate,ids))
                    break
        route_ids={route for route,_,_ in matches}
        if len(route_ids)==1:
            route_id=next(iter(route_ids))
            selected=next(item for item in matches if item[0]==route_id)
            mapped={"confidence":"VERIFIED","local_route_id":route_id,
                "route_name":live_route_name,"stop_sequence":[
                    {"local_stop_id":local,"live_stop_id":live} for local,live in selected[1]],
                "reason":"exact_complete_ordered_stop_sequence"}
        elif len(route_ids)>1:
            mapped={"confidence":"AMBIGUOUS","reason":"multiple_gtfs_route_sequences_match",
                    "candidate_route_ids":sorted(route_ids)}
        else:
            mapped=failure
        with self._lock:
            self._route_mapping[str(live_route_id)]=(time.monotonic()+600,mapped)
        return mapped

    def _match_route(self, route_id: str, route_name: str, trip_id: str,
                     origin_id: str, destination_id: str) -> dict[str, Any]:
        key=(route_id, trip_id, origin_id, destination_id)
        with self._lock:
            now=time.monotonic()
            if key in self._mapping and now < self._mapping[key][0]:
                return self._mapping[key][1]
        local_sequence=self._local_trip_sequence(trip_id, route_id)
        failure={"confidence":"UNMATCHED","reason":"no_exact_ordered_sequence_match"}
        if not local_sequence:
            result={**failure,"reason":"gtfs_trip_sequence_missing"}
            with self._lock: self._mapping[key]=(time.monotonic()+60,result)
            return result
        local_ids=[row[0] for row in local_sequence]
        if origin_id not in local_ids or destination_id not in local_ids or local_ids.index(origin_id) >= local_ids.index(destination_id):
            result={**failure,"reason":"gtfs_direction_does_not_serve_segment"}
            with self._lock: self._mapping[key]=(time.monotonic()+300,result)
            return result
        matches=[]
        for candidate in self._route_candidates(origin_id,destination_id):
            live_id=candidate.get("routeId") or candidate.get("route_id")
            live_name=candidate.get("routeName") or candidate.get("route_name")
            if not live_id or _norm(live_name) != _norm(route_name):
                continue
            # routesbetweenstops may return route-specific platform IDs for a
            # query made with a nearby canonical stop ID. The complete ordered
            # route details below must still map every stop (including both
            # requested endpoints) to this exact GTFS trip before acceptance.
            details=self._route_details(str(live_id))
            mapped=self._map_live_sequence(details,local_sequence)
            if mapped is None or [local_id for local_id, _ in mapped] != local_ids:
                continue
            origin_index=local_ids.index(origin_id)
            if origin_index >= local_ids.index(destination_id):
                continue
            matches.append((str(live_id),mapped[origin_index][1],mapped))
        result=({"confidence":"VERIFIED","local_route_id":route_id,
                 "live_route_id":matches[0][0],
                 "live_origin_stop_id":matches[0][1],
                 "stop_sequence":[{"local_stop_id":local_id,"live_stop_id":live_id}
                                  for local_id,live_id in matches[0][2]],
                 "reason":"exact_complete_ordered_gtfs_trip_sequence"}
                if len(matches)==1 else {"confidence":"AMBIGUOUS" if matches else "UNMATCHED",
                    "reason":"multiple_exact_live_route_matches" if matches else failure["reason"],
                    "candidate_ids":[match[0] for match in matches]})
        with self._lock: self._mapping[key]=(time.monotonic()+600,result)
        return result

    def _socket_snapshot(self, refs: list[str]) -> tuple[dict[str, Any], str | None]:
        if not refs:
            return {}, None
        try:
            import socketio
            factory=self.socketio_factory or socketio.Client
            config=self._config()["connection"]
            # python-socketio 4.x has no connect(wait_timeout=...) argument;
            # Engine.IO's request_timeout bounds the initial handshake instead.
            client=factory(reconnection=False, request_timeout=self.timeout,
                           logger=False, engineio_logger=False)
            results={}
            received=threading.Event()
            def on_message(message):
                message=_parse_json_string(message)
                if not isinstance(message,dict):
                    return
                ref=message.get("ref")
                if ref in refs:
                    results[str(ref)]=_parse_json_string(message.get("res"))
                    received.set()
            client.on("message",on_message)
            RequestBudget.pace()
            client.connect(config["baseUrl"],socketio_path=str(config["path"]).strip("/"),
                           transports=["websocket"])
            for ref in refs:
                client.emit("once",json.dumps({"requestId":str(uuid4()),"ref":ref},separators=(",",":")))
            deadline=time.monotonic()+min(8.0,self.timeout)
            while len(results)<len(refs) and time.monotonic()<deadline:
                received.wait(max(0.0,deadline-time.monotonic()))
                received.clear()
            client.disconnect()
            return results,None
        except Exception as exc:
            status_code=getattr(exc,"code",None) or getattr(exc,"status_code",None)
            if status_code in (403,429):
                self.request_budget.block("bmtc_direct",status_code=int(status_code),seconds=300)
            try:
                if "client" in locals() and client.connected:
                    client.disconnect()
            except Exception:
                pass
            return {}, f"{type(exc).__name__}:live_socket_unavailable"

    @staticmethod
    def _records(response: Any) -> list[tuple[str, dict[str, Any]]]:
        response=_parse_json_string(response)
        if not isinstance(response,dict):
            return []
        records=[]
        for key,value in response.items():
            value=_parse_json_string(value)
            if isinstance(value,dict):
                records.append((str(key),value))
        return records

    def enrich_legs(self, legs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Verify each route against a complete GTFS trip, then fetch its channel snapshots."""
        prepared=[]
        refs=[]
        for leg in legs:
            try:
                mapping=self._match_route(str(leg["route_id"]),str(leg["route_name"]),str(leg["trip_id"]),
                                          str(leg["origin"]["id"]),str(leg["destination"]["id"]))
            except Exception as exc:
                mapping={"confidence":"UNMATCHED","reason":"live_route_discovery_unavailable",
                         "error":type(exc).__name__}
                with self._lock:
                    self._mapping[(str(leg["route_id"]),str(leg["trip_id"]),str(leg["origin"]["id"]),
                                   str(leg["destination"]["id"]))]=(time.monotonic()+30,mapping)
            entry={"leg":leg,"mapping":mapping,"route_ref":None,"eta_ref":None}
            if mapping.get("confidence")=="VERIFIED":
                live_id=mapping["live_route_id"]
                entry["route_ref"]=f"routes:{live_id}"
                live_stop_id=mapping.get("live_origin_stop_id")
                if live_stop_id:
                    entry["eta_ref"]=f"etas:{live_stop_id}:{live_id}"
                refs.append(entry["route_ref"])
                if entry["eta_ref"]:
                    refs.append(entry["eta_ref"])
            prepared.append(entry)
        try:
            payloads,socket_error=self._socket_snapshot(list(dict.fromkeys(refs))) if refs else ({},None)
            retrieved=self.now_fn().astimezone(timezone.utc)
        except Exception as exc:
            payloads,socket_error={},f"{type(exc).__name__}:live_lookup_unavailable"
            retrieved=self.now_fn().astimezone(timezone.utc)
        output=[]
        for entry in prepared:
            mapping=entry["mapping"]
            vehicles=[]; arrivals=[]; stale=False
            if mapping.get("confidence")=="VERIFIED":
                for key,record in self._records(payloads.get(entry["route_ref"])):
                    try:
                        latitude=float(record.get("_latitude",(record.get("lP") or {}).get("lt")))
                        longitude=float(record.get("_longitude",(record.get("lP") or {}).get("ln")))
                        stamp_ms=int(record.get("psTime") or record.get("tS") or (record.get("lP") or {}).get("tS"))
                        stamp=datetime.fromtimestamp(stamp_ms/1000,timezone.utc)
                        age=(retrieved-stamp).total_seconds()
                        if not (isfinite(latitude) and isfinite(longitude) and -90<=latitude<=90 and -180<=longitude<=180):
                            continue
                        if not -30<=age<=MAX_RECORD_AGE_SECONDS:
                            stale=True; continue
                        vehicles.append({"vehicle_id":key,"registration":record.get("vNo"),"latitude":latitude,
                            "longitude":longitude,"bearing":record.get("bearing"),"gps_timestamp":stamp.isoformat(),
                            "gps_age_seconds":max(0,int(age)),"trip_id_mapping":"UNMATCHED",
                            "verification_level":"route_level"})
                    except (TypeError,ValueError,OverflowError):
                        continue
                expected_route_name=str(entry["leg"]["route_name"])
                for key,record in self._records(payloads.get(entry["eta_ref"])):
                    try:
                        eta=float(record.get("eta")); stamp_ms=int(record.get("tS"))
                        stamp=datetime.fromtimestamp(stamp_ms/1000,timezone.utc)
                        age=(retrieved-stamp).total_seconds()
                        if not isfinite(eta) or eta<0 or _norm(record.get("rN"))!=_norm(expected_route_name):
                            continue
                        if not -30<=age<=MAX_RECORD_AGE_SECONDS:
                            stale=True; continue
                        arrivals.append({"stop_id":entry["leg"]["origin"]["id"],
                            "route_id":entry["leg"]["route_id"],"live_route_id":mapping["live_route_id"],
                            # A local 12-minute capture of repeated stop-ETA
                            # records showed a typical ~40–80 count/minute
                            # decay. Treat seconds as a provisional inference
                            # for this field only; nearby nextStopEta remains
                            # uncalibrated and is not converted.
                            "vehicle_id":key,"registration":record.get("vNo"),"eta_value":eta,
                            "eta_unit":"seconds_provisional",
                            "eta_unit_evidence":{"status":"provisional","sample":"local repeated-vehicle capture; arrival not independently observed"},
                            "timestamp":stamp.isoformat(),"age_seconds":max(0,int(age)),
                            "trip_id_mapping":"UNMATCHED","verification_level":"route_level"})
                    except (TypeError,ValueError,OverflowError):
                        continue
            status=("available" if vehicles or arrivals else "stale" if stale else
                    "unavailable" if socket_error or mapping.get("reason")=="live_route_discovery_unavailable" else
                    "no_matching_live_records" if mapping.get("confidence")=="VERIFIED" else "unmatched_route")
            output.append({"status":status,"classification":"route_level_live" if vehicles or arrivals else "scheduled",
                "source":SOURCE,"retrieved_at":retrieved.isoformat(),"route_mapping":mapping,
                "vehicles":vehicles,"arrivals":arrivals,"error":socket_error,
                "caveats":["Namma feed supplies no GTFS trip ID; records are route-level only.",
                    "ETA is retained as the feed value; its unit is not defined by the published schema."]})
        return output

