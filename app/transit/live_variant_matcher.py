"""Conservative GTFS route-variant index for interpreting live bus records."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha1
from collections import defaultdict, deque
from itertools import groupby
from functools import lru_cache
from datetime import datetime, timezone
import math
import re
import sqlite3
from app.transit.database import connect_timetable


def normalize_route_label(value: str | None) -> str:
    """Normalize punctuation/spacing only: 600F, 600-F and 600 F compare equal."""
    return "".join(re.findall(r"[a-z0-9]+", (value or "").casefold()))


@dataclass(frozen=True)
class PatternStop:
    stop_id: str
    name: str
    latitude: float | None
    longitude: float | None


@dataclass(frozen=True)
class RouteVariant:
    route_id: str
    short_name: str
    long_name: str
    direction_id: str | None
    stops: tuple[PatternStop, ...]
    trip_ids: tuple[str, ...]
    scheduled_starts: tuple[tuple[str,str], ...] = ()

    @property
    def pattern_key(self) -> tuple[str, ...]:
        return tuple(stop.stop_id for stop in self.stops)

    @property
    def variant_id(self) -> str:
        direction = self.direction_id if self.direction_id is not None else "unknown"
        digest=sha1("\x1f".join(self.pattern_key).encode()).hexdigest()[:12]
        return f"{self.route_id}:{direction}:{digest}"


class GTFSVariantIndex:
    """Load and cache ordered patterns for the routes being matched."""

    def __init__(self, database: str):
        self.database = database
        self._by_label: dict[str, list[str]] = {}
        with connect_timetable(database) as db:
            self._route_ids={str(row[0]) for row in db.execute("SELECT route_id FROM routes")}
            for route_id,short_name in db.execute("SELECT route_id,short_name FROM routes"):
                label=normalize_route_label(short_name)
                if label:
                    self._by_label.setdefault(label,[]).append(str(route_id))
            self._stop_ids_by_name: dict[str,set[str]] = defaultdict(set)
            for stop_id,name in db.execute("SELECT stop_id,name FROM stops"):
                self._stop_ids_by_name[_norm_stop(name)].add(str(stop_id))
        self._route_variants=lru_cache(maxsize=24)(self._load)

    def _load(self, route_id: str) -> tuple[RouteVariant, ...]:
        grouped: dict[tuple, dict] = {}
        with connect_timetable(self.database) as db:
            rows = db.execute("""SELECT r.route_id,r.short_name,r.long_name,t.direction_id,t.trip_id,
                    st.seq,st.stop_id,s.name,s.lat,s.lon,st.departure,st.arrival
                FROM routes r JOIN trips t ON t.route_id=r.route_id
                JOIN stop_times st ON st.trip_id=t.trip_id
                JOIN stops s ON s.stop_id=st.stop_id
                WHERE r.route_id=?
                ORDER BY r.route_id,t.direction_id,t.trip_id,st.seq""",(route_id,))
            # Keep only one trip's stop sequence in memory at a time. The full
            # GTFS stop_times table has millions of rows on the deployed feed.
            for identity, trip_rows in groupby(rows, key=lambda row: row[:5]):
                route_id, short, long_name, direction, trip_id = identity
                route_id = str(route_id)
                short = str(short or "")
                long_name = str(long_name or "")
                trip_id = str(trip_id)
                direction = str(direction) if direction is not None else None
                raw_stops = list(trip_rows)
                if len(raw_stops) < 2:
                    continue
                stops = tuple(PatternStop(str(row[6]), str(row[7]), row[8], row[9])
                              for row in raw_stops)
                key = (route_id, direction, tuple(stop.stop_id for stop in stops))
                start = raw_stops[0][10] or raw_stops[0][11] or ""
                item = grouped.setdefault(key, {"short": short, "long": long_name,
                    "stops": stops, "trips": [], "starts": []})
                item["trips"].append(trip_id)
                if start:
                    item["starts"].append((trip_id, str(start)))
        variants=[RouteVariant(route_id,values["short"],values["long"],direction,
                    values["stops"],tuple(sorted(values["trips"])),tuple(sorted(values["starts"])))
            for (route_id,direction,_),values in grouped.items()]
        return tuple(sorted(variants,key=lambda item:(normalize_route_label(item.short_name),
            item.route_id,item.direction_id or "",item.pattern_key)))

    def candidates(self, route_label: str | None, *, live_route_id: str | None = None,
                   exact_live_route_map: dict[str, str] | None = None) -> tuple[RouteVariant, ...]:
        """Return label candidates, or exact mapped route variants when available.

        `exact_live_route_map` must contain evidence-backed ID mappings. A live
        route label is never treated as a unique variant identity by itself.
        """
        mapped_id=(exact_live_route_map or {}).get(str(live_route_id)) if live_route_id else None
        if mapped_id and str(mapped_id) in self._route_ids:
            return self._route_variants(str(mapped_id))
        # Identical IDs are safe only if they are literally GTFS route IDs.
        if live_route_id and str(live_route_id) in self._route_ids:
            return self._route_variants(str(live_route_id))
        key=normalize_route_label(route_label)
        return tuple(variant for route_id in self._by_label.get(key,())
                     for variant in self._route_variants(route_id))

    def stop_ids_for_name(self, name: str | None) -> set[str]:
        return self._stop_ids_by_name.get(_norm_stop(name),set())

    def variants_for_routes(self, route_ids) -> tuple[RouteVariant, ...]:
        return tuple(variant for route_id in sorted(set(map(str,route_ids)))
                     if route_id in self._route_ids for variant in self._route_variants(route_id))

    @staticmethod
    def exact_map_from_registry(registry) -> dict[str,str]:
        """Extract only explicit VERIFIED source->local route entries."""
        result={}
        for source_id,item in registry.routes.items():
            if (isinstance(item,dict) and item.get("confidence")=="VERIFIED"
                    and item.get("local_id")):
                result[str(source_id)]=str(item["local_id"])
        return result


def _norm_stop(value: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+",(value or "").casefold()))


def _timestamp(value) -> float | None:
    if value is None or value=="": return None
    try:
        number=float(value)
        if number>10**11: number/=1000
        if number>10**8: return number
    except (TypeError,ValueError):
        pass
    try:
        return datetime.fromisoformat(str(value).replace("Z","+00:00")).astimezone(timezone.utc).timestamp()
    except (ValueError,OverflowError):
        return None


def _gtfs_seconds(value: str | None) -> int | None:
    if not value: return None
    try:
        hours,minutes,seconds=(int(part) for part in value.split(":"))
        if hours<0 or not 0<=minutes<60 or not 0<=seconds<60: return None
        return hours*3600+minutes*60+seconds
    except (ValueError,TypeError): return None


def _bounded_history(histories, key, limit=2048):
    if key not in histories and len(histories)>=limit:
        histories.pop(next(iter(histories)),None)
    return histories[key]


class VehicleVariantMatcher:
    """Score route-label variants against fresh positions and per-vehicle motion."""

    def __init__(self,index: GTFSVariantIndex, *, history_seconds: int=600,
                 history_size: int=5, max_pattern_distance_m: float=300):
        self.index=index
        self.history_seconds=history_seconds
        self.max_pattern_distance_m=max_pattern_distance_m
        self.history=defaultdict(lambda:deque(maxlen=max(3,min(5,history_size))))

    @staticmethod
    def _project(variant: RouteVariant, latitude: float, longitude: float) -> dict | None:
        if any(stop.latitude is None or stop.longitude is None for stop in variant.stops): return None
        points=[(index,stop) for index,stop in enumerate(variant.stops)]
        if len(points)<2: return None
        earth=6371000.0
        coslat=math.cos(math.radians(latitude))
        xy=[((float(stop.longitude)-longitude)*math.pi/180*earth*coslat,
             (float(stop.latitude)-latitude)*math.pi/180*earth) for _,stop in points]
        cumulative=0.0; best=None
        for index in range(len(points)-1):
            ax,ay=xy[index]; bx,by=xy[index+1]
            vx,vy=bx-ax,by-ay; length2=vx*vx+vy*vy; length=math.sqrt(length2)
            if length2<=1e-8: continue
            frac=max(0.0,min(1.0,-(ax*vx+ay*vy)/length2))
            px,py=ax+frac*vx,ay+frac*vy
            distance=math.hypot(px,py)
            segment_bearing=math.degrees(math.atan2(vx,vy))%360
            item={"distance_m":distance,"along_m":cumulative+frac*length,
                "segment_index":points[index][0],"next_index":points[index+1][0],
                "next_stop":points[index+1][1],"segment_bearing":segment_bearing,"points":points}
            if best is None or (distance,item["along_m"])<(best["distance_m"],best["along_m"]): best=item
            cumulative+=length
        if best is None: return None
        total=0.0
        offsets={points[0][0]:0.0}
        for (a_index,a),(b_index,b) in zip(points,points[1:]):
            segment_length=math.hypot((float(b.longitude)-float(a.longitude))*math.pi/180*earth*coslat,
                                      (float(b.latitude)-float(a.latitude))*math.pi/180*earth)
            total+=segment_length
            offsets[b_index]=total
        best["total_m"]=total
        best["stop_offsets_m"]=offsets
        return best

    def match(self,record: dict, *, now: datetime | float | None=None,
              exact_live_route_map: dict[str,str] | None=None,
              exact_live_stop_map: dict[str,str] | None=None) -> dict:
        """Return a candidate set and evidence; route label alone is never verified."""
        now_ts=(now.timestamp() if isinstance(now,datetime) else float(now) if now is not None else datetime.now(timezone.utc).timestamp())
        stamp=_timestamp(record.get("gps_timestamp") or record.get("position_timestamp") or record.get("timestamp") or record.get("time"))
        fallback_age=record.get("gps_age_seconds",record.get("gps_fix_age_seconds"))
        if stamp is None and fallback_age is not None:
            stamp=now_ts-float(fallback_age)
        age=max(0.0,now_ts-stamp) if stamp is not None else None
        vehicle=str(record.get("vehicle_id") or record.get("registration") or record.get("plate") or "").strip()
        route_label=record.get("route_name") or record.get("route_label")
        live_route_id=record.get("route_id")
        candidates=self.index.candidates(str(route_label) if route_label else None,
            live_route_id=str(live_route_id) if live_route_id else None,
            exact_live_route_map=exact_live_route_map)
        reclaim_identity=record.get("reclaim_trip_identity") or {}
        reclaim_trip_id=(str(reclaim_identity.get("local_trip_id"))
            if reclaim_identity.get("evidence_status")=="verified_in_source" and reclaim_identity.get("local_trip_id") else None)
        trip_identity_matched=False
        trip_identity_conflict=False
        if reclaim_trip_id:
            matching=[candidate for candidate in candidates if reclaim_trip_id in candidate.trip_ids]
            if matching:
                candidates=tuple(matching)
                trip_identity_matched=True
            elif candidates:
                trip_identity_conflict=True
        try:
            lat=float(record.get("latitude",record.get("lat"))); lon=float(record.get("longitude",record.get("lon")))
            if not (math.isfinite(lat) and math.isfinite(lon) and -90<=lat<=90 and -180<=lon<=180): raise ValueError
        except (TypeError,ValueError):
            lat=lon=None
        identity=vehicle or None
        if identity:
            history=_bounded_history(self.history,identity)
            while history and now_ts-history[-1]["timestamp"]>self.history_seconds:
                history.pop()
        else: history=()
        next_name=record.get("next_stop_name") or record.get("next_stop")
        next_id=record.get("next_stop_id")
        mapped_next=(exact_live_stop_map or {}).get(str(next_id)) if next_id else None
        if mapped_next is None and next_id and any(stop.stop_id==str(next_id) for v in candidates for stop in v.stops):
            mapped_next=str(next_id)
        recognized_board=_norm_stop(record.get("to_name") or record.get("destination"))
        board_is_gtfs_stop=bool(self.index.stop_ids_for_name(recognized_board)) if recognized_board else False
        scheduled_start=record.get("scheduled_start_time") or record.get("start_time")
        start_seconds=_gtfs_seconds(str(scheduled_start)) if scheduled_start else None
        sequence_value=record.get("current_stop_sequence")
        if sequence_value is None and reclaim_trip_id:
            sequence_value=reclaim_identity.get("current_stop_sequence")
        try: current_sequence=int(sequence_value) if sequence_value is not None else None
        except (ValueError,TypeError): current_sequence=None
        current_stop_id=(record.get("local_stop_id") or
            (reclaim_identity.get("local_stop_id") if reclaim_trip_id else None) or
            (exact_live_stop_map or {}).get(str(record.get("current_stop_id") or "")))
        current_name=record.get("current_stop_name")
        try:
            bearing=float(record.get("bearing",record.get("heading")))
            if not math.isfinite(bearing) or not 0<=bearing<=360: bearing=None
            elif bearing==360: bearing=0.0
        except (TypeError,ValueError):
            bearing=None
        evaluated=[]; rejected=[]; progress_by_variant={}
        for candidate in candidates:
            projection=self._project(candidate,lat,lon) if lat is not None else None
            if projection is None:
                rejected.append({"variant_id":candidate.variant_id,"reason":"coordinates_or_pattern_geometry_missing"}); continue
            reasons=[]
            if projection["distance_m"]>self.max_pattern_distance_m:
                rejected.append({"variant_id":candidate.variant_id,"reason":"gps_off_pattern",
                    "distance_m":round(projection["distance_m"],1)}); continue
            upcoming=projection["next_stop"]
            if current_sequence is not None and current_sequence>0:
                sequence_index=current_sequence-1
                if sequence_index>=len(candidate.stops):
                    rejected.append({"variant_id":candidate.variant_id,"reason":"current_stop_sequence_out_of_range"}); continue
                indexed_stop=candidate.stops[sequence_index]
                if current_stop_id and indexed_stop.stop_id!=str(current_stop_id):
                    rejected.append({"variant_id":candidate.variant_id,"reason":"current_stop_sequence_id_contradiction",
                        "expected_stop_id":indexed_stop.stop_id,"observed_stop_id":str(current_stop_id)}); continue
                if current_name and _norm_stop(current_name)!=_norm_stop(indexed_stop.name):
                    rejected.append({"variant_id":candidate.variant_id,"reason":"current_stop_sequence_name_contradiction",
                        "expected_stop_name":indexed_stop.name,"observed_stop_name":str(current_name)}); continue
            if mapped_next and upcoming.stop_id!=mapped_next:
                rejected.append({"variant_id":candidate.variant_id,"reason":"next_stop_id_contradicts_pattern",
                    "expected_stop_id":upcoming.stop_id,"observed_stop_id":mapped_next}); continue
            if next_name and _norm_stop(next_name)!=_norm_stop(upcoming.name):
                rejected.append({"variant_id":candidate.variant_id,"reason":"next_stop_name_contradicts_pattern",
                    "expected_stop_name":upcoming.name,"observed_next_stop_name":str(next_name)}); continue
            bearing_difference=None
            if bearing is not None:
                bearing_difference=abs((bearing-projection["segment_bearing"]+180)%360-180)
                # A supplied next-stop/current-stop identity is stronger than
                # straight-line segment bearing on curving city roads. Otherwise
                # use heading to distinguish opposite-direction candidates.
                explicit_direction=bool(next_name or mapped_next or
                    (current_sequence is not None and current_sequence>0))
                if bearing_difference>60 and not explicit_direction:
                    rejected.append({"variant_id":candidate.variant_id,
                        "reason":"vehicle_bearing_contradicts_pattern_direction",
                        "bearing_degrees":round(bearing,1),
                        "pattern_segment_bearing_degrees":round(projection["segment_bearing"],1),
                        "bearing_difference_degrees":round(bearing_difference,1)}); continue
            if next_name or mapped_next:
                reasons.append("next_stop_matches_ordered_pattern")
            if bearing is not None:
                reasons.append("vehicle_bearing_matches_pattern_direction" if bearing_difference<=60 else
                    "vehicle_bearing_disagrees_but_explicit_stop_evidence_matches")
            if current_sequence is not None and current_sequence>0:
                reasons.append("current_stop_sequence_matches_pattern")
            if trip_identity_matched:
                reasons.append("trip_inferred_by_reclaim_city_exact_vehicle_id")
            if board_is_gtfs_stop and recognized_board not in {
                    _norm_stop(candidate.stops[0].name),_norm_stop(candidate.stops[-1].name)}:
                rejected.append({"variant_id":candidate.variant_id,"reason":"destination_board_contradicts_variant_end",
                    "observed_destination":record.get("to_name") or record.get("destination"),
                    "variant_endpoints":[candidate.stops[0].name,candidate.stops[-1].name]}); continue
            if recognized_board and recognized_board in {
                    _norm_stop(candidate.stops[0].name),_norm_stop(candidate.stops[-1].name)}:
                reasons.append("destination_board_matches_variant_endpoint")
            prior=[item["progress"].get(candidate.variant_id) for item in history if candidate.variant_id in item["progress"]]
            if prior:
                delta=projection["along_m"]-prior[-1]
                if delta < -35:
                    rejected.append({"variant_id":candidate.variant_id,"reason":"vehicle_progressed_backwards",
                        "progress_delta_m":round(delta,1)}); continue
                if delta>10: reasons.append("progress_increased_between_polls")
            start_agreement=None
            if start_seconds is not None:
                start_agreement=any(_gtfs_seconds(value) is not None and
                    abs(_gtfs_seconds(value)-start_seconds)<=180 for _,value in candidate.scheduled_starts)
                reasons.append("scheduled_start_matches" if start_agreement else "scheduled_start_not_matched")
            progress_by_variant[candidate.variant_id]=projection["along_m"]
            evaluated.append({"variant_id":candidate.variant_id,"route_id":candidate.route_id,
                "short_name":candidate.short_name,"long_name":candidate.long_name,
                "direction_id":candidate.direction_id,"trip_ids":list(candidate.trip_ids),
                "pattern_stop_count":len(candidate.stops),"ordered_stop_ids":list(candidate.pattern_key),
                "ordered_stop_names":[stop.name for stop in candidate.stops],
                "distance_to_pattern_m":round(projection["distance_m"],1),
                "position_along_pattern_m":round(projection["along_m"],1),
                "pattern_segment_bearing_degrees":round(projection["segment_bearing"],1),
                "vehicle_bearing_degrees":round(bearing,1) if bearing is not None else None,
                "bearing_difference_degrees":round(bearing_difference,1) if bearing_difference is not None else None,
                "current_segment_index":projection["segment_index"],
                "next_pattern_stop_index":projection["next_index"],
                "stop_offsets_m":{str(key):round(value,1) for key,value in projection["stop_offsets_m"].items()},
                "next_pattern_stop_id":upcoming.stop_id,"next_pattern_stop_name":upcoming.name,
                "evidence":reasons,"scheduled_start_agreement":start_agreement})
        fresh=age is not None and age<=120
        progression=any("progress_increased_between_polls" in item["evidence"] for item in evaluated)
        next_confirmed=any("next_stop_matches_ordered_pattern" in item["evidence"] for item in evaluated)
        # A single GPS heading can point along a nearby parallel road or a
        # chord between curved stops. Treat heading as supporting evidence;
        # verify direction only with ordered-stop evidence or observed motion.
        direction_verified=bool(fresh and evaluated and all(
            "next_stop_matches_ordered_pattern" in item["evidence"] or
            "progress_increased_between_polls" in item["evidence"] or
            "current_stop_sequence_matches_pattern" in item["evidence"] for item in evaluated))
        if not candidates or not evaluated or not fresh:
            confidence="unknown"
        elif len(evaluated)>1:
            confidence="ambiguous"
        elif next_confirmed or progression or trip_identity_matched or any(
                "current_stop_sequence_matches_pattern" in item["evidence"] for item in evaluated):
            confidence="verified_direction"
        elif any("vehicle_bearing_matches_pattern_direction" in item["evidence"] for item in evaluated):
            confidence="likely"
        else:
            confidence="likely"
        result={"vehicle_id":identity,"route_label":route_label,"live_route_id":live_route_id,
            "gps_age_seconds":round(age,1) if age is not None else None,"gps_fresh":fresh,
            "remaining_candidates":evaluated,"rejected_candidates":rejected,
            "confidence":confidence,"direction_verified":direction_verified,
            "reasons":sorted({reason for item in evaluated for reason in item["evidence"]}),
            "trip_identity":{"status":"matched" if trip_identity_matched else
                "conflict" if trip_identity_conflict else "not_available",
                "local_trip_id":reclaim_trip_id if trip_identity_matched else None,
                "evidence_label":reclaim_identity.get("evidence_label") if trip_identity_matched else None},
            "history_samples":len(history)}
        if identity and stamp is not None and fresh and progress_by_variant:
            history.append({"timestamp":stamp,"progress":progress_by_variant})
        return result

    def downstream_guarantee(self, match_result: dict, boarding_stop: str,
                             target_stop: str, *, boarding_stop_ids: list[str] | None=None,
                             target_stop_ids: list[str] | None=None) -> dict:
        """Check whether each still-matching variant serves X after S."""
        boarding_key=_norm_stop(boarding_stop)
        target_key=_norm_stop(target_stop)
        if not match_result.get("gps_fresh") or not match_result.get("direction_verified"):
            return {"boarding_stop":boarding_stop,"target_stop":target_stop,"guarantee":"unknown",
                "remaining_variant_count":len(match_result.get("remaining_candidates",[])),
                "serving_variant_count":0,"nonserving_variants":[],"variants":[],"claim_allowed":False,
                "reason":"fresh_position_and_direction_evidence_required"}
        candidate_data={item["variant_id"]:item for item in match_result.get("remaining_candidates",[])}
        target_ids={str(value) for value in target_stop_ids} if target_stop_ids is not None else self.index.stop_ids_for_name(target_key)
        boarding_ids={str(value) for value in boarding_stop_ids} if boarding_stop_ids is not None else None
        rows=[]; passed_variants=[]
        for variant in self.index.variants_for_routes(item["route_id"] for item in candidate_data.values()):
            evidence=candidate_data.get(variant.variant_id)
            if evidence is None: continue
            possible_boardings=[i for i,stop in enumerate(variant.stops)
                if (stop.stop_id in boarding_ids if boarding_ids is not None else _norm_stop(stop.name)==boarding_key)]
            current=float(evidence.get("position_along_pattern_m",0))
            offsets={int(key):float(value) for key,value in evidence.get("stop_offsets_m",{}).items()}
            future_boardings=[i for i in possible_boardings if i in offsets and offsets[i]>=current-15]
            board_index=min(future_boardings,key=lambda i:offsets[i]) if future_boardings else None
            boarding_passed=bool(possible_boardings and board_index is None)
            if boarding_passed:
                passed_variants.append(variant.variant_id)
            target_indexes=[i for i,stop in enumerate(variant.stops) if stop.stop_id in target_ids]
            target_index=min((i for i in target_indexes if board_index is not None and i>board_index),default=None)
            serves=board_index is not None and target_index is not None
            rows.append({"variant_id":variant.variant_id,"route_id":variant.route_id,
                "route_label":variant.short_name,"long_name":variant.long_name,
                "direction_id":variant.direction_id,"end_stop":variant.stops[-1].name,
                "serves_target_after_boarding":bool(serves),
                "boarding_status":"passed" if boarding_passed else "ahead" if board_index is not None else "not_on_variant",
                "boarding_sequence_index":board_index,"target_sequence_index":target_index,
                "stops_from_boarding_to_target":(target_index-board_index if serves else None)})
        count=len(rows)
        served=sum(item["serves_target_after_boarding"] for item in rows)
        if not count or passed_variants:
            guarantee="unknown"
        elif served==count:
            guarantee="serves_all_matching_variants"
        elif served:
            guarantee="serves_some_matching_variants"
        else:
            guarantee="does_not_serve_target"
        return {"boarding_stop":boarding_stop,"target_stop":target_stop,
            "guarantee":guarantee,"remaining_variant_count":count,
            "serving_variant_count":served,
            "passed_boarding_variants":passed_variants,
            "nonserving_variants":[{key:value for key,value in row.items() if key in {
                "route_id","route_label","long_name","direction_id","end_stop"}}
                for row in rows if not row["serves_target_after_boarding"]],
            "variants":rows,
            "claim_allowed":guarantee=="serves_all_matching_variants",
            "reason":"vehicle_has_passed_boarding_stop_on_a_matching_variant" if passed_variants else None}


class EtaUnitCalibrator:
    """Infer an ETA unit only after repeated same-vehicle observations."""

    def __init__(self, *, history_seconds: int=600, history_size: int=5):
        self.history_seconds=history_seconds
        self.history=defaultdict(lambda:deque(maxlen=max(3,min(5,history_size))))

    def observe(self, vehicle_id: str | None, value, observed_at: datetime | float) -> dict:
        now_ts=(observed_at.timestamp() if isinstance(observed_at,datetime) else float(observed_at))
        if value is None or not vehicle_id:
            return {"status":"unknown","unit":None,"sample_size":0,"reason":"vehicle_or_eta_missing"}
        # ISO and epoch values near the observation time are timestamps, not
        # countdowns. Numeric ETA magnitudes are otherwise left unclassified.
        parsed=_timestamp(value)
        if isinstance(value,str) and parsed is not None and any(char in value for char in ("T","Z","-",":")):
            return {"status":"confirmed","unit":"timestamp","sample_size":1,
                "value_at":datetime.fromtimestamp(parsed,timezone.utc).isoformat(),"reason":"explicit_timestamp_value"}
        if parsed is not None and abs(parsed-now_ts)<=2*60*60 and parsed>10**8:
            return {"status":"confirmed","unit":"timestamp","sample_size":1,
                "value_at":datetime.fromtimestamp(parsed,timezone.utc).isoformat(),"reason":"epoch_timestamp_near_observation"}
        try: numeric=float(value)
        except (TypeError,ValueError):
            return {"status":"unknown","unit":None,"sample_size":0,"reason":"eta_not_numeric_or_timestamp"}
        if not math.isfinite(numeric) or numeric<0:
            return {"status":"unknown","unit":None,"sample_size":0,"reason":"invalid_eta_value"}
        history=_bounded_history(self.history,str(vehicle_id))
        while history and now_ts-history[-1]["timestamp"]>self.history_seconds:
            history.pop()
        if not history or now_ts>history[-1]["timestamp"]:
            history.append({"timestamp":now_ts,"value":numeric})
        samples=list(history)
        if len(samples)<3:
            return {"status":"pending","unit":None,"sample_size":len(samples),"reason":"need_three_distinct_observations"}
        rates=[]
        for older,newer in zip(samples,samples[1:]):
            elapsed=(newer["timestamp"]-older["timestamp"])/60
            if elapsed<=0 or newer["value"]>older["value"]:
                return {"status":"unknown","unit":None,"sample_size":len(samples),"reason":"eta_did_not_decrease_consistently"}
            rates.append((older["value"]-newer["value"])/elapsed)
        minute_match=all(0.65<=rate<=1.35 for rate in rates)
        second_match=all(39<=rate<=81 for rate in rates)
        if minute_match and not second_match:
            return {"status":"confirmed","unit":"minutes","sample_size":len(samples),
                "observed_decrease_per_minute":round(sum(rates)/len(rates),2),"reason":"countdown_rate_matches_minutes"}
        if second_match and not minute_match:
            return {"status":"confirmed","unit":"seconds","sample_size":len(samples),
                "observed_decrease_per_minute":round(sum(rates)/len(rates),2),"reason":"countdown_rate_matches_seconds"}
        return {"status":"unknown","unit":None,"sample_size":len(samples),"reason":"countdown_rate_not_calibrated"}

