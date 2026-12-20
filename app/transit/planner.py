"""Deterministic, direction-aware journey lookup over imported GTFS trips."""
from bisect import bisect_left
from collections import defaultdict
import sqlite3
import math
import os
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
import re
from zoneinfo import ZoneInfo

from app.transit.models import Journey, JourneyLeg, Stop

IST = ZoneInfo("Asia/Kolkata")
WEEKDAY_COLUMNS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def to_ist(now: datetime | None = None) -> datetime:
    """Convert any datetime (or current instant) to Asia/Kolkata."""
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def parse_gtfs_time(value: str | None) -> timedelta | None:
    """Parse GTFS HH:MM[:SS] (including >=24:00:00) into a timedelta from service midnight."""
    if not value:
        return None
    parts = value.strip().split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = int(parts[2]) if len(parts) == 3 else 0
    except ValueError:
        return None
    if hours < 0 or not (0 <= minutes < 60) or not (0 <= seconds < 60):
        return None
    return timedelta(hours=hours, minutes=minutes, seconds=seconds)


def service_dates_for_window(now_ist: datetime, lookahead_days: int = 7) -> list[date]:
    """Return service dates from yesterday (for post-midnight 24:xx trips) through lookahead_days."""
    today = now_ist.date()
    days = max(0, lookahead_days)
    return [today + timedelta(days=offset) for offset in range(-1, days + 1)]


def is_service_active_on(row: sqlite3.Row, service_date: date) -> bool:
    """Check GTFS service_calendar weekday flag and start/end date bounds."""
    day_col = WEEKDAY_COLUMNS[service_date.weekday()]
    stamp = service_date.strftime("%Y%m%d")
    start_date = row["start_date"] or ""
    end_date = row["end_date"] or ""
    return bool(row[day_col]) and start_date <= stamp <= end_date


class AmbiguousStop(ValueError):
    def __init__(self, query: str, matches: list[str]):
        super().__init__(f"Ambiguous stop '{query}': {', '.join(matches)}")
        self.matches = matches


class NoSuchStop(LookupError):
    pass


class Planner:
    def __init__(self, database: str, *, now_fn=None, two_transfer_endpoint_candidate_cap: int | None = None,
                 two_transfer_join_candidate_cap: int | None = None,
                 one_transfer_endpoint_candidate_cap: int | None = None):
        self.database = database
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        if two_transfer_endpoint_candidate_cap is None:
            try:
                two_transfer_endpoint_candidate_cap=int(os.getenv("BMTC_TWO_TRANSFER_ENDPOINT_CAP", "128"))
            except ValueError:
                two_transfer_endpoint_candidate_cap=128
        # Permit operator tuning while retaining an upper bound against runaway
        # endpoint materialization on unusually broad stop aliases.
        self.two_transfer_endpoint_candidate_cap=max(1,min(5000,int(two_transfer_endpoint_candidate_cap)))
        if two_transfer_join_candidate_cap is None:
            try:
                two_transfer_join_candidate_cap=int(os.getenv("BMTC_TWO_TRANSFER_COMBINATION_CAP", "2000"))
            except ValueError:
                two_transfer_join_candidate_cap=2000
        self.two_transfer_join_candidate_cap=max(1,min(100000,int(two_transfer_join_candidate_cap)))
        if one_transfer_endpoint_candidate_cap is None:
            try:
                one_transfer_endpoint_candidate_cap=int(os.getenv("BMTC_ONE_TRANSFER_ENDPOINT_CAP", "1800"))
            except ValueError:
                one_transfer_endpoint_candidate_cap=1800
        self.one_transfer_endpoint_candidate_cap=max(1,min(100000,int(one_transfer_endpoint_candidate_cap)))
        self._walk_graph_by_stop: dict[str, list[tuple[str, int]]] | None = None
        self._stop_groups_by_id: dict[str, list[str]] = {}
        self._stop_name_by_id: dict[str, str] = {}
        self._hub_score_by_group: dict[str, int] = {}
        self._next_departure_cache: dict[tuple, datetime | None] = {}
        # Migrate existing imported databases with the covering index needed
        # for stop-anchored transfer expansion. This is idempotent and never
        # rewrites GTFS records.
        db=sqlite3.connect(database)
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_times'").fetchone():
                db.execute("CREATE INDEX IF NOT EXISTS ix_stop_times_stop_trip_seq ON stop_times(stop_id,trip_id,seq)")
                db.execute("CREATE INDEX IF NOT EXISTS ix_stop_times_stop_departure ON stop_times(stop_id, COALESCE(NULLIF(departure,''),arrival))")
        finally:
            db.close()
        self._warm_walk_graph()
        self._warm_hub_scores()

    def _db(self):
        db = sqlite3.connect(self.database)
        db.row_factory = sqlite3.Row
        return db

    def nearby_stops(self, latitude: float, longitude: float, *, radius_m: float = 1500,
                     limit: int = 8) -> list[dict]:
        """Return straight-line nearby GTFS stops; coordinates are not persisted."""
        if not math.isfinite(latitude) or not -90 <= latitude <= 90:
            raise ValueError("latitude must be between -90 and 90")
        if not math.isfinite(longitude) or not -180 <= longitude <= 180:
            raise ValueError("longitude must be between -180 and 180")
        if not math.isfinite(radius_m) or not 100 <= radius_m <= 5000:
            raise ValueError("radius_m must be between 100 and 5000")
        if not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        with self._db() as db:
            rows = db.execute("SELECT stop_id,name,lat,lon FROM stops WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchall()
        nearby = []
        for row in rows:
            lat, lon = float(row["lat"]), float(row["lon"])
            if not math.isfinite(lat) or not math.isfinite(lon):
                continue
            distance = self._distance_m(latitude, longitude, lat, lon)
            if distance <= radius_m:
                nearby.append({"stop_id":row["stop_id"],"name":row["name"],
                               "latitude":lat,"longitude":lon,"distance_m":round(distance)})
        return sorted(nearby,key=lambda item:(item["distance_m"],item["name"],item["stop_id"]))[:limit]

    @staticmethod
    def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
        earth_radius = 6_371_000
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp, dl = math.radians(lat2-lat1), math.radians(lon2-lon1)
        haversine = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
        return 2 * earth_radius * math.asin(min(1,math.sqrt(haversine)))

    def _warm_walk_graph(self) -> None:
        """Build a compact, coordinate-backed index of possible stop-group walks."""
        if self._walk_graph_by_stop is not None:
            return
        with self._db() as db:
            rows=db.execute("SELECT stop_id,name,lat,lon FROM stops WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchall()
        self._stop_name_by_id={str(row["stop_id"]):str(row["name"] or "") for row in rows}
        groups=[]
        by_name: dict[str,list[int]]={}
        for row in rows:
            name=self._norm(str(row["name"] or ""))
            lat,lon=float(row["lat"]),float(row["lon"])
            candidates=by_name.setdefault(name,[])
            group_id=next((candidate for candidate in candidates
                if self._distance_m(lat,lon,groups[candidate]["lat"],groups[candidate]["lon"])<=100),None)
            if group_id is None:
                group_id=len(groups); groups.append({"name":name,"lat":lat,"lon":lon,"members":[]})
                candidates.append(group_id)
            group=groups[group_id]
            group["members"].append(str(row["stop_id"]))
            count=len(group["members"])
            group["lat"]+=(lat-group["lat"])/count
            group["lon"]+=(lon-group["lon"])/count
        cell_size=0.005
        grid: dict[tuple[int,int],list[int]]=defaultdict(list)
        for group_id,group in enumerate(groups):
            cell=(math.floor(group["lat"]/cell_size),math.floor(group["lon"]/cell_size))
            grid[cell].append(group_id)
        edges: dict[str,list[tuple[str,int]]]={}
        stop_groups={}
        for group_id,group in enumerate(groups):
            for member in group["members"]:
                stop_groups[member]=str(group_id)
            lat_cell=math.floor(group["lat"]/cell_size); lon_cell=math.floor(group["lon"]/cell_size)
            for lat_offset in range(-2,3):
                for lon_offset in range(-2,3):
                    for other_id in grid.get((lat_cell+lat_offset,lon_cell+lon_offset),()):
                        if other_id==group_id or groups[other_id]["name"]==group["name"]:
                            continue
                        other=groups[other_id]
                        distance=math.ceil(self._distance_m(group["lat"],group["lon"],other["lat"],other["lon"]))
                        if distance>900:
                            continue
                        for source in group["members"]:
                            for target in other["members"]:
                                edges.setdefault(source,[]).append((target,distance))
        for group in groups:
            for source in group["members"]:
                edges.setdefault(source,[]).extend((target,0) for target in group["members"] if target!=source)
        self._walk_graph_by_stop=edges
        self._stop_group_by_id=stop_groups
        members: dict[str,list[str]]=defaultdict(list)
        for stop_id,group_id in stop_groups.items():
            members[group_id].append(stop_id)
        self._stop_groups_by_id=members

    def _warm_hub_scores(self) -> None:
        """Index distinct scheduled routes per stop group; no named hubs are hardcoded."""
        if self._hub_score_by_group:
            return
        route_sets: dict[str,set[str]]=defaultdict(set)
        with self._db() as db:
            for stop_id,route_id in db.execute("""SELECT DISTINCT st.stop_id,t.route_id
                FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id"""):
                group_id=self._stop_group_by_id.get(str(stop_id),str(stop_id))
                route_sets[group_id].add(str(route_id))
        self._hub_score_by_group={group_id:len(route_ids) for group_id,route_ids in route_sets.items()}

    def stop_group_key(self, stop_id: str) -> str:
        self._warm_walk_graph()
        return self._stop_group_by_id.get(stop_id,stop_id)

    def stop_name(self, stop_id: str) -> str | None:
        return self._stop_name_by_id.get(stop_id) or None

    def stop_group_hub_score(self, stop_id: str) -> int:
        """Number of distinct GTFS routes serving the normalized coordinate stop group."""
        return self._hub_score_by_group.get(self.stop_group_key(stop_id),0)

    def next_route_departure(self, stop_id: str, route_id: str, after_at: str | datetime,
                             *, service_date: date | None = None) -> datetime | None:
        """Next active scheduled departure for this exact route and boarding stop."""
        after=to_ist(datetime.fromisoformat(after_at) if isinstance(after_at,str) else after_at)
        dates=[service_date] if service_date is not None else service_dates_for_window(after,2)
        cache_key=(stop_id,route_id,after.isoformat(),service_date.isoformat() if service_date else None)
        if cache_key in self._next_departure_cache:
            return self._next_departure_cache[cache_key]
        if not dates:
            return None
        earliest=None
        with self._db() as db:
            rows=db.execute("""SELECT COALESCE(NULLIF(st.departure,''),st.arrival) departure,
                c.service_id,c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                c.start_date,c.end_date
                FROM stop_times st JOIN trips t ON t.trip_id=st.trip_id
                JOIN service_calendar c ON c.service_id=t.service_id
                WHERE st.stop_id=? AND t.route_id=?""",(stop_id,route_id)).fetchall()
        for row in rows:
            offset=parse_gtfs_time(row["departure"])
            if offset is None:
                continue
            for scheduled_date in dates:
                if not is_service_active_on(row,scheduled_date):
                    continue
                candidate=datetime.combine(scheduled_date,time.min,IST)+offset
                if candidate>after and (earliest is None or candidate<earliest):
                    earliest=candidate
        self._next_departure_cache[cache_key]=earliest
        return earliest

    def walk_connections(self, stop_id: str, max_walk_m: int = 600) -> list[tuple[str,int,bool]]:
        """Return same-group platform links and bounded straight-line walk links."""
        if max_walk_m not in {300,600,900}:
            raise ValueError("max_walk_m must be 300, 600 or 900")
        self._warm_walk_graph()
        links=[(target,distance,distance>0) for target,distance in self._walk_graph_by_stop.get(stop_id,[])
            if distance<=max_walk_m]
        links.append((stop_id,0,False))
        return sorted(links,key=lambda item:(item[2],item[1],item[0]))

    @staticmethod
    def _norm(s: str) -> str:
        return " ".join(s.casefold().replace("-", " ").split())

    @staticmethod
    def _edit_distance(a: str, b: str) -> int:
        """Small Levenshtein distance with adjacent transposition support."""
        if a == b:
            return 0
        if len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 2:
            changed = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
            if changed[1] == changed[0] + 1 and a[changed[0]] == b[changed[1]] and a[changed[1]] == b[changed[0]]:
                return 1
        previous = list(range(len(b) + 1))
        for i, left in enumerate(a, 1):
            current = [i]
            for j, right in enumerate(b, 1):
                current.append(min(current[-1] + 1, previous[j] + 1,
                                   previous[j - 1] + (left != right)))
            previous = current
        return previous[-1]

    def resolve_stop(self, query: str) -> Stop:
        return self._resolve_stop_group(query)[0]

    def _resolve_stop_group(self, query: str) -> list[Stop]:
        with self._db() as db:
            rows = db.execute("SELECT stop_id,name,lat,lon FROM stops").fetchall()
        q = self._norm(query)
        exact=[row for row in rows if self._norm(row["name"])==q]
        if exact:
            label_key=q
            matching=[row for row in rows if self._norm(row["name"])==label_key or
                      self._norm(row["name"]).startswith(label_key+" - platform")]
            return [Stop(row["stop_id"],row["name"],row["lat"],row["lon"]) for row in matching]
        # Correct a small number of misspellings by comparing whole name
        # tokens. This avoids matching "Huskur Gte" to a different stop such
        # as "Huskur Bare" based on a high character-only similarity score.
        query_tokens = re.findall(r"[a-z0-9]+", q)
        typo_candidates = []
        if len(query_tokens) >= 2:
            for row in rows:
                name_tokens = re.findall(r"[a-z0-9]+", self._norm(row["name"]))
                remaining = list(name_tokens)
                total_distance = 0
                for token in query_tokens:
                    candidates = [(self._edit_distance(token, other), index)
                                  for index, other in enumerate(remaining)]
                    if not candidates:
                        break
                    distance, index = min(candidates)
                    if distance > 1:
                        break
                    total_distance += distance
                    remaining.pop(index)
                else:
                    typo_candidates.append((total_distance, len(name_tokens) - len(query_tokens), row))
        if typo_candidates:
            best_rank = min((distance, extra) for distance, extra, _ in typo_candidates)
            best = [(distance, extra, row) for distance, extra, row in typo_candidates
                    if (distance, extra) == best_rank]
            best_names = {self._norm(row["name"]) for _, _, row in best}
            if len(best_names) > 1:
                raise AmbiguousStop(query, sorted(row["name"] for _, _, row in best)[:8])
            label_key = next(iter(best_names))
            matching = [row for row in rows if self._norm(row["name"]) == label_key or
                        self._norm(row["name"]).startswith(label_key + " - platform")]
            return [Stop(row["stop_id"], row["name"], row["lat"], row["lon"]) for row in matching]
        scored = []
        for r in rows:
            name = self._norm(r["name"])
            score = 1.0 if name == q else (0.9 if q in name else SequenceMatcher(None, q, name).ratio())
            if score >= 0.72:
                scored.append((score, r))
        if not scored:
            raise NoSuchStop(query)
        # Repeated stop names are common: the feed uses a distinct stop ID for
        # route-specific boarding points. Keep those IDs together when their
        # normalized display name is the same, but ask when distinct names tie.
        by_name={}
        for score,row in scored:
            key=self._norm(row["name"])
            if key not in by_name or score>by_name[key][0]:
                by_name[key]=(score,row)
        contains=[pair for pair in by_name.values() if q in self._norm(pair[1]["name"])]
        if contains:
            # Prefer the core station name over its platform-specific variants.
            shortest=min(len(self._norm(pair[1]["name"])) for pair in contains)
            ranked=[pair for pair in contains if len(self._norm(pair[1]["name"]))==shortest]
        else:
            ranked=sorted(by_name.values(),key=lambda pair:(-pair[0],pair[1]["name"]))
            top=ranked[0][0]
            ranked=[pair for pair in ranked if pair[0]>=max(0.82,top-0.12)]
        labels=[pair[1]["name"] for pair in ranked]
        if len(labels)>1:
            raise AmbiguousStop(query,labels[:8])
        label_key=self._norm(ranked[0][1]["name"])
        matching=[row for row in rows if self._norm(row["name"])==label_key or
                  self._norm(row["name"]).startswith(label_key+" - platform")]
        return [Stop(row["stop_id"],row["name"],row["lat"],row["lon"]) for row in matching]

    def _trip_sequence(self, db, trip_id: str, start_seq: int, end_seq: int) -> tuple[Stop, ...]:
        rows=db.execute("""SELECT s.stop_id,s.name,s.lat,s.lon FROM stop_times st
            JOIN stops s ON s.stop_id=st.stop_id WHERE st.trip_id=? AND st.seq BETWEEN ? AND ? ORDER BY st.seq""",
            (trip_id,start_seq,end_seq)).fetchall()
        return tuple(Stop(r["stop_id"],r["name"],r["lat"],r["lon"]) for r in rows)

    @staticmethod
    def _calendar_window_sql(alias: str, dates: list[date]) -> tuple[str, list[str]]:
        parts = []
        params: list[str] = []
        for service_date in dates:
            day_col = WEEKDAY_COLUMNS[service_date.weekday()]
            stamp = service_date.strftime("%Y%m%d")
            parts.append(f"({alias}.{day_col}=1 AND {alias}.start_date<=? AND {alias}.end_date>=?)")
            params.extend([stamp, stamp])
        return " OR ".join(parts), params

    def direct_journeys(self, origin: str, destination: str, limit: int = 10, *,
                        now: datetime | None = None, lookahead_days: int = 7) -> list[Journey]:
        if limit <= 0:
            return []
        origins, destinations = self._resolve_stop_group(origin), self._resolve_stop_group(destination)
        a_ids = [s.id for s in origins]
        b_ids = [s.id for s in destinations]
        marks_a = ",".join("?" for _ in a_ids)
        marks_b = ",".join("?" for _ in b_ids)
        now_ist = to_ist(now if now is not None else self.now_fn())
        dates = service_dates_for_window(now_ist, lookahead_days)
        window_sql, window_params = self._calendar_window_sql("c", dates)
        with self._db() as db:
            rows = db.execute(f"""
                SELECT r.route_id,r.short_name,r.long_name,t.trip_id,
                       a.stop_id from_id,a.seq from_seq,COALESCE(NULLIF(a.departure,''),a.arrival) from_time,
                       b.stop_id to_id,b.seq to_seq,COALESCE(NULLIF(b.arrival,''),b.departure) to_time,
                       sf.name from_name,sf.lat from_lat,sf.lon from_lon,
                       st.name to_name,st.lat to_lat,st.lon to_lon,
                       c.monday,c.tuesday,c.wednesday,c.thursday,c.friday,c.saturday,c.sunday,
                       c.start_date,c.end_date
                FROM stop_times a JOIN stop_times b ON a.trip_id=b.trip_id AND a.seq < b.seq
                JOIN trips t ON t.trip_id=a.trip_id JOIN routes r ON r.route_id=t.route_id
                JOIN service_calendar c ON c.service_id=t.service_id
                JOIN stops sf ON sf.stop_id=a.stop_id JOIN stops st ON st.stop_id=b.stop_id
                WHERE a.stop_id IN ({marks_a}) AND b.stop_id IN ({marks_b})
                  AND ({window_sql})
            """, (*a_ids, *b_ids, *window_params)).fetchall()

            best_by_route: dict[str, tuple[tuple, sqlite3.Row, date, datetime, datetime]] = {}
            for r in rows:
                dep_off = parse_gtfs_time(r["from_time"])
                arr_off = parse_gtfs_time(r["to_time"])
                if dep_off is None or arr_off is None:
                    continue
                if arr_off < dep_off:
                    arr_off += timedelta(days=1)
                for service_date in dates:
                    if not is_service_active_on(r, service_date):
                        continue
                    base = datetime.combine(service_date, time.min, IST)
                    dep_dt = base + dep_off
                    if dep_dt < now_ist:
                        continue
                    arr_dt = base + arr_off
                    sort_key = (dep_dt, arr_dt, r["short_name"] or r["long_name"] or "", r["route_id"], r["trip_id"], r["from_seq"], r["to_seq"])
                    existing = best_by_route.get(r["route_id"])
                    if existing is None or sort_key < existing[0]:
                        best_by_route[r["route_id"]] = (sort_key, r, service_date, dep_dt, arr_dt)
                    break

            chosen = sorted(best_by_route.values(), key=lambda item: item[0])[:limit]
            out = []
            for _, r, service_date, dep_dt, arr_dt in chosen:
                seq = self._trip_sequence(db, r["trip_id"], r["from_seq"], r["to_seq"])
                out.append(Journey(
                    r["route_id"],
                    r["short_name"] or r["long_name"],
                    Stop(r["from_id"], r["from_name"], r["from_lat"], r["from_lon"]),
                    Stop(r["to_id"], r["to_name"], r["to_lat"], r["to_lon"]),
                    stop_sequence=seq,
                    departure_time=r["from_time"],
                    arrival_time=r["to_time"],
                    service_date=service_date.isoformat(),
                    departure_at=dep_dt.isoformat(),
                    arrival_at=arr_dt.isoformat(),
                ))
        return out

    def one_transfer_journeys(self, origin: str, destination: str, limit: int = 10, *,
                              now: datetime | None = None, lookahead_days: int = 7,
                              max_transfer_wait_seconds: int = 1800,
                              min_transfer_seconds: int = 180,
                              max_walk_m: int = 600,
                              _candidate_limit: int | None = None,
                              search_stats: dict | None = None) -> list[Journey]:
        if limit <= 0:
            return []
        if _candidate_limit is None:
            _candidate_limit=self.one_transfer_endpoint_candidate_cap
        if search_stats is not None:
            search_stats.setdefault("attempts", [])
        origins, destinations = self._resolve_stop_group(origin), self._resolve_stop_group(destination)
        a_ids = [s.id for s in origins]
        b_ids = [s.id for s in destinations]
        marks_a = ",".join("?" for _ in a_ids)
        marks_b = ",".join("?" for _ in b_ids)
        now_ist = to_ist(now if now is not None else self.now_fn())
        leg1_dates = service_dates_for_window(now_ist, lookahead_days)
        leg2_dates = service_dates_for_window(now_ist, lookahead_days + 1)
        w1_sql, w1_params = self._calendar_window_sql("c1", leg1_dates)
        w2_sql, w2_params = self._calendar_window_sql("c2", leg2_dates)
        with self._db() as db:
            leg1_rows = db.execute(f"""
                SELECT r1.route_id id1, COALESCE(NULLIF(r1.short_name,''), r1.long_name) n1,
                       t1.trip_id trip1, a.seq aseq, x.seq xseq, x.stop_id mid,
                       COALESCE(NULLIF(a.departure,''), a.arrival) depart,
                       COALESCE(NULLIF(x.arrival,''), x.departure) arrive,
                       c1.monday,c1.tuesday,c1.wednesday,c1.thursday,c1.friday,c1.saturday,c1.sunday,
                       c1.start_date,c1.end_date
                FROM stop_times a
                JOIN stop_times x ON a.trip_id=x.trip_id AND a.seq < x.seq
                JOIN trips t1 ON t1.trip_id=a.trip_id
                JOIN routes r1 ON r1.route_id=t1.route_id
                JOIN service_calendar c1 ON c1.service_id=t1.service_id
                WHERE a.stop_id IN ({marks_a}) AND ({w1_sql})
                ORDER BY CASE WHEN depart>=? THEN 0 ELSE 1 END,depart LIMIT {_candidate_limit + 1}
            """, (*a_ids, now_ist.strftime("%H:%M:%S"), *w1_params)).fetchall()
            leg1_truncated=len(leg1_rows)>_candidate_limit
            leg1_rows=leg1_rows[:_candidate_limit]
            if search_stats is not None:
                search_stats["attempts"].append({"candidate_cap":_candidate_limit,
                    "first_endpoint_rows":len(leg1_rows),"first_endpoint_truncated":leg1_truncated})
                search_stats["first_endpoint_truncated"] = search_stats.get("first_endpoint_truncated",False) or leg1_truncated
            if not leg1_rows:
                return []
            leg2_rows = db.execute(f"""
                SELECT r2.route_id id2, COALESCE(NULLIF(r2.short_name,''), r2.long_name) n2,
                       t2.trip_id trip2, y.seq yseq, b.seq bseq, y.stop_id mid,
                       COALESCE(NULLIF(y.departure,''), y.arrival) onward,
                       COALESCE(NULLIF(b.arrival,''), b.departure) finish,
                       c2.monday,c2.tuesday,c2.wednesday,c2.thursday,c2.friday,c2.saturday,c2.sunday,
                       c2.start_date,c2.end_date
                FROM stop_times b
                JOIN stop_times y ON y.trip_id=b.trip_id AND y.seq < b.seq
                JOIN trips t2 ON t2.trip_id=b.trip_id
                JOIN routes r2 ON r2.route_id=t2.route_id
                JOIN service_calendar c2 ON c2.service_id=t2.service_id
                WHERE b.stop_id IN ({marks_b}) AND ({w2_sql})
                ORDER BY CASE WHEN onward>=? THEN 0 ELSE 1 END,onward LIMIT {_candidate_limit + 1}
            """, (*b_ids, now_ist.strftime("%H:%M:%S"), *w2_params)).fetchall()
            leg2_truncated=len(leg2_rows)>_candidate_limit
            leg2_rows=leg2_rows[:_candidate_limit]
            if search_stats is not None:
                attempt=search_stats["attempts"][-1]
                attempt.update({"last_endpoint_rows":len(leg2_rows),"last_endpoint_truncated":leg2_truncated})
                search_stats["last_endpoint_truncated"] = search_stats.get("last_endpoint_truncated",False) or leg2_truncated

            leg2_by_mid_route: dict[str, dict[str, list[tuple[datetime, datetime, sqlite3.Row]]]] = {}
            for r2 in leg2_rows:
                mid = r2["mid"]
                onward_off = parse_gtfs_time(r2["onward"])
                finish_off = parse_gtfs_time(r2["finish"])
                if onward_off is None or finish_off is None:
                    continue
                if finish_off < onward_off:
                    finish_off += timedelta(days=1)
                for service_date in leg2_dates:
                    if not is_service_active_on(r2, service_date):
                        continue
                    base = datetime.combine(service_date, time.min, IST)
                    dep2_dt = base + onward_off
                    if dep2_dt < now_ist:
                        continue
                    arr2_dt = base + finish_off
                    leg2_by_mid_route.setdefault(mid, {}).setdefault(r2["id2"], []).append((dep2_dt, arr2_dt, r2))

            if not leg2_by_mid_route:
                if _candidate_limit < 100000:
                    return self.one_transfer_journeys(origin,destination,limit,now=now_ist,
                        lookahead_days=lookahead_days,max_transfer_wait_seconds=max_transfer_wait_seconds,
                        min_transfer_seconds=min_transfer_seconds,max_walk_m=max_walk_m,
                        _candidate_limit=100000,search_stats=search_stats)
                return []

            leg2_index: dict[str, dict[str, tuple[list[datetime], list[tuple[datetime, datetime, sqlite3.Row]]]]] = {}
            for mid, by_route in leg2_by_mid_route.items():
                route_index = {}
                for route2_id, entries in by_route.items():
                    entries.sort(key=lambda item: (item[0], item[1], item[2]["trip2"]))
                    route_index[route2_id] = ([item[0] for item in entries], entries)
                leg2_index[mid] = route_index

            best_by_pair: dict[tuple[str, str, str, str], tuple[tuple, sqlite3.Row, sqlite3.Row, date, datetime, datetime, dict]] = {}
            for service_date in leg1_dates:
                # Branch-and-bound: once we already have `limit` distinct route pairs
                # departing before the earliest possible midnight of `service_date`,
                # no later service date can produce an earlier first-leg departure.
                day_floor = datetime.combine(service_date, time.min, IST)
                if len(best_by_pair) >= limit:
                    nth_dep = sorted(item[4] for item in best_by_pair.values())[limit - 1]
                    if day_floor >= nth_dep:
                        break
                for r1 in leg1_rows:
                    if not is_service_active_on(r1, service_date):
                        continue
                    dep1_off = parse_gtfs_time(r1["depart"])
                    arr1_off = parse_gtfs_time(r1["arrive"])
                    if dep1_off is None or arr1_off is None:
                        continue
                    if arr1_off < dep1_off:
                        arr1_off += timedelta(days=1)
                    dep1_dt = day_floor + dep1_off
                    if dep1_dt < now_ist:
                        continue
                    arr1_dt = day_floor + arr1_off
                    for board_stop_id,distance_m,is_walk in self.walk_connections(r1["mid"],max_walk_m):
                        if board_stop_id not in leg2_index:
                            continue
                        walk_seconds=math.ceil(distance_m*1.3/1.2) if is_walk else 0
                        walk_minutes=math.ceil(walk_seconds/60) if walk_seconds else 0
                        earliest_departure=arr1_dt+timedelta(seconds=walk_seconds+min_transfer_seconds)
                        for route2_id, (dep2_times, entries) in leg2_index[board_stop_id].items():
                            if route2_id == r1["id1"]:
                                continue
                            idx = bisect_left(dep2_times, earliest_departure)
                            while idx < len(entries):
                                dep2_dt, arr2_dt, r2 = entries[idx]
                                wait_after_walk=(dep2_dt-arr1_dt).total_seconds()-walk_seconds
                                if wait_after_walk>max_transfer_wait_seconds:
                                    break
                                if wait_after_walk>=min_transfer_seconds:
                                    transfer={"type":"walk" if is_walk else "same_stop_group",
                                        "from_stop_id":r1["mid"],"to_stop_id":board_stop_id,
                                        "distance_m":distance_m if is_walk else 0,
                                        "walk_minutes":walk_minutes,
                                        "walk_label":(f"Walk about {walk_minutes} min ({distance_m} m, straight-line estimate). Crossings and flyovers not verified." if is_walk else None),
                                        "wait_seconds":max(0,int(wait_after_walk)),
                                        "minimum_change_seconds":min_transfer_seconds+walk_seconds}
                                    sort_key = (dep1_dt, arr2_dt, 0 if not is_walk else 1, r1["n1"] or "", r2["n2"] or "", r1["id1"], route2_id)
                                    pair_key = (r1["id1"],route2_id,r1["mid"],board_stop_id)
                                    existing = best_by_pair.get(pair_key)
                                    if existing is None or sort_key < existing[0]:
                                        best_by_pair[pair_key] = (sort_key,r1,r2,service_date,dep1_dt,arr2_dt,transfer)
                                    break
                                idx+=1

            if search_stats is not None:
                search_stats["journey_candidates"] = len(best_by_pair)
                search_stats["journeys_truncated"] = len(best_by_pair)>limit
            chosen = sorted(best_by_pair.values(), key=lambda item: item[0])[:limit]
            out = []
            for _, r1, r2, service_date, dep1_dt, arr2_dt, transfer in chosen:
                route1 = self._trip_sequence(db, r1["trip1"], r1["aseq"], r1["xseq"])
                route2 = self._trip_sequence(db, r2["trip2"], r2["yseq"], r2["bseq"])
                flattened=route1+(route2 if route1[-1].id!=route2[0].id else route2[1:])
                if len({stop.id for stop in flattened})!=len(flattened):
                    continue
                dep2_off = parse_gtfs_time(r2["onward"])
                arr1_off = parse_gtfs_time(r1["arrive"])
                dep2_dt = None
                arr1_dt = None
                if dep2_off is not None and arr1_off is not None:
                    arr1_dt = datetime.combine(service_date, time.min, IST) + arr1_off
                    if arr1_off < (parse_gtfs_time(r1["depart"]) or arr1_off):
                        arr1_dt += timedelta(days=1)
                    dep2_dt = datetime.combine(service_date, time.min, IST) + dep2_off
                    while dep2_dt < arr1_dt:
                        dep2_dt += timedelta(days=1)
                leg1 = JourneyLeg(r1["id1"], r1["n1"] or r1["id1"], r1["trip1"],
                    route1[0], route1[-1], r1["depart"], r1["arrive"],
                    dep1_dt.isoformat(), arr1_dt.isoformat() if arr1_dt else None, route1)
                leg2 = JourneyLeg(r2["id2"], r2["n2"] or r2["id2"], r2["trip2"],
                    route2[0], route2[-1], r2["onward"], r2["finish"],
                    dep2_dt.isoformat() if dep2_dt else None, arr2_dt.isoformat(), route2)
                out.append(Journey(
                    f'{r1["id1"]}+{r2["id2"]}',
                    f'{r1["n1"]} → {r2["n2"]}',
                    route1[0],
                    route2[-1],
                    1,
                    stop_sequence=flattened,
                    departure_time=r1["depart"],
                    arrival_time=r2["finish"],
                    service_date=service_date.isoformat(),
                    departure_at=dep1_dt.isoformat(),
                    arrival_at=arr2_dt.isoformat(),
                    legs=(leg1, leg2),
                    transfer_details=(transfer,),
                ))
        if not out and _candidate_limit < 100000:
            return self.one_transfer_journeys(origin,destination,limit,now=now_ist,
                lookahead_days=lookahead_days,max_transfer_wait_seconds=max_transfer_wait_seconds,
                min_transfer_seconds=min_transfer_seconds,max_walk_m=max_walk_m,
                _candidate_limit=100000,search_stats=search_stats)
        return out

    def two_transfer_journeys(self, origin: str, destination: str, limit: int = 10, *,
                              now: datetime | None = None, lookahead_days: int = 7,
                              max_transfer_wait_seconds: int = 3 * 3600,
                              search_stats: dict | None = None) -> list[Journey]:
        """Find feasible two-change paths through exact stop IDs.

        Indexed endpoint joins build service segments. Endpoint selection and
        feasible join rows have separately configurable, observable caps for
        large feeds; all returned candidates are still checked in Python for
        active service dates, exact sequence order and transfer waits.
        """
        if limit <= 0:
            return []
        origins, destinations = self._resolve_stop_group(origin), self._resolve_stop_group(destination)
        a_ids, b_ids = [s.id for s in origins], [s.id for s in destinations]
        marks_a, marks_b = ",".join("?" for _ in a_ids), ",".join("?" for _ in b_ids)
        now_ist = to_ist(now if now is not None else self.now_fn())
        dates = service_dates_for_window(now_ist, lookahead_days)
        leg_dates=dates+[dates[-1]+timedelta(days=1)]
        w1,p1=self._calendar_window_sql("c1",dates)
        w2,p2=self._calendar_window_sql("c2",leg_dates)
        w3,p3=self._calendar_window_sql("c3",leg_dates)
        wf,pf=self._calendar_window_sql("ca",dates)
        wl,pl=self._calendar_window_sql("cb",leg_dates)
        with self._db() as db:
            # Count active endpoint segments first. CTE capacities are set to
            # these exact counts, so no transfer point can be dropped.
            first_count=db.execute(f"""SELECT COUNT(*) FROM stop_times a
                JOIN stop_times x ON x.trip_id=a.trip_id AND x.seq>a.seq
                JOIN trips t ON t.trip_id=a.trip_id JOIN service_calendar c ON c.service_id=t.service_id
                WHERE a.stop_id IN ({marks_a}) AND ({self._calendar_window_sql('c',dates)[0]})""",
                (*a_ids,*self._calendar_window_sql('c',dates)[1])).fetchone()[0]
            last_count=db.execute(f"""SELECT COUNT(*) FROM stop_times b
                JOIN stop_times p ON p.trip_id=b.trip_id AND p.seq<b.seq
                JOIN trips t ON t.trip_id=b.trip_id JOIN service_calendar c ON c.service_id=t.service_id
                WHERE b.stop_id IN ({marks_b}) AND ({self._calendar_window_sql('c',leg_dates)[0]})""",
                (*b_ids,*self._calendar_window_sql('c',leg_dates)[1])).fetchone()[0]
            endpoint_cap=self.two_transfer_endpoint_candidate_cap
            combination_cap=self.two_transfer_join_candidate_cap
            if search_stats is not None:
                search_stats.update({"first_endpoint_segments":first_count,"last_endpoint_segments":last_count,
                    "endpoint_candidate_cap":endpoint_cap,
                    "combination_candidate_cap":combination_cap,
                    "truncated":first_count>endpoint_cap or last_count>endpoint_cap,
                    "combinations_truncated":False,"combinations_returned":0})
            if not first_count or not last_count:
                return []
            first_cap=min(first_count,endpoint_cap)
            last_cap=min(last_count,endpoint_cap)
            row_cap=combination_cap
            query=f"""
              WITH first_legs AS (
                SELECT a.trip_id,a.seq aseq,x.seq xseq,x.stop_id mid1,
                       COALESCE(NULLIF(a.departure,''),a.arrival) dep1,
                       COALESCE(NULLIF(x.arrival,''),x.departure) arr1
                FROM stop_times a JOIN stop_times x ON x.trip_id=a.trip_id AND x.seq>a.seq
                JOIN trips ta ON ta.trip_id=a.trip_id JOIN service_calendar ca ON ca.service_id=ta.service_id
                WHERE a.stop_id IN ({marks_a}) AND ({wf})
                ORDER BY CASE WHEN dep1>='{now_ist.strftime('%H:%M:%S')}' THEN 0 ELSE 1 END,
                         dep1,a.trip_id,a.seq,x.seq LIMIT {first_cap}
              ), last_legs AS (
                SELECT p.trip_id,p.seq pseq,b.seq bseq,p.stop_id mid2,
                       COALESCE(NULLIF(p.departure,''),p.arrival) dep3,
                       COALESCE(NULLIF(b.arrival,''),b.departure) arr3
                FROM stop_times b JOIN stop_times p ON p.trip_id=b.trip_id AND p.seq<b.seq
                JOIN trips tb ON tb.trip_id=b.trip_id JOIN service_calendar cb ON cb.service_id=tb.service_id
                WHERE b.stop_id IN ({marks_b}) AND ({wl})
                ORDER BY arr3,b.trip_id,p.seq,b.seq LIMIT {last_cap}
              )
              SELECT r1.route_id rid1,COALESCE(NULLIF(r1.short_name,''),r1.long_name) rn1,t1.trip_id tid1,
                     f.aseq aseq,f.xseq xseq,f.mid1 mid1,f.dep1 dep1,f.arr1 arr1,
                     c1.monday m1,c1.tuesday tu1,c1.wednesday w1,c1.thursday th1,c1.friday f1,c1.saturday sa1,c1.sunday su1,c1.start_date sd1,c1.end_date ed1,
                     r2.route_id rid2,COALESCE(NULLIF(r2.short_name,''),r2.long_name) rn2,t2.trip_id tid2,
                     y.seq yseq,z.seq zseq,z.stop_id mid2,
                     COALESCE(NULLIF(y.departure,''),y.arrival) dep2,COALESCE(NULLIF(z.arrival,''),z.departure) arr2,
                     c2.monday m2,c2.tuesday tu2,c2.wednesday w2,c2.thursday th2,c2.friday f2,c2.saturday sa2,c2.sunday su2,c2.start_date sd2,c2.end_date ed2,
                     r3.route_id rid3,COALESCE(NULLIF(r3.short_name,''),r3.long_name) rn3,t3.trip_id tid3,
                     l.pseq pseq,l.bseq bseq,l.dep3 dep3,l.arr3 arr3,
                     c3.monday m3,c3.tuesday tu3,c3.wednesday w3,c3.thursday th3,c3.friday f3,c3.saturday sa3,c3.sunday su3,c3.start_date sd3,c3.end_date ed3
              FROM first_legs f
              JOIN trips t1 ON t1.trip_id=f.trip_id JOIN routes r1 ON r1.route_id=t1.route_id
              JOIN service_calendar c1 ON c1.service_id=t1.service_id
              JOIN stop_times y ON y.stop_id=f.mid1
              JOIN stop_times z ON z.trip_id=y.trip_id AND z.seq>y.seq
              JOIN trips t2 ON t2.trip_id=y.trip_id JOIN routes r2 ON r2.route_id=t2.route_id
              JOIN service_calendar c2 ON c2.service_id=t2.service_id
              JOIN last_legs l ON l.mid2=z.stop_id
              JOIN trips t3 ON t3.trip_id=l.trip_id JOIN routes r3 ON r3.route_id=t3.route_id
              JOIN service_calendar c3 ON c3.service_id=t3.service_id
              WHERE r1.route_id<>r2.route_id AND r2.route_id<>r3.route_id AND r1.route_id<>r3.route_id
                AND f.mid1<>z.stop_id AND ({w1}) AND ({w2}) AND ({w3})
                -- Prune infeasible transfer pairs in SQL before materializing
                -- the many possible three-trip combinations. Modulo one day
                -- retains ordinary post-midnight GTFS schedules; Python below
                -- still validates actual calendar dates and exact wait times.
                AND (((CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),1,
                              instr(COALESCE(NULLIF(y.departure,''),y.arrival),':')-1) AS INTEGER)*3600
                        +CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),
                              instr(COALESCE(NULLIF(y.departure,''),y.arrival),':')+1,2) AS INTEGER)*60
                        +CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),length(COALESCE(NULLIF(y.departure,''),y.arrival))-1,2) AS INTEGER))
                     -(CAST(substr(f.arr1,1,instr(f.arr1,':')-1) AS INTEGER)*3600
                        +CAST(substr(f.arr1,instr(f.arr1,':')+1,2) AS INTEGER)*60
                        +CAST(substr(f.arr1,length(f.arr1)-1,2) AS INTEGER))) BETWEEN 0 AND ?
                   OR (CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),1,
                              instr(COALESCE(NULLIF(y.departure,''),y.arrival),':')-1) AS INTEGER)*3600
                        +CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),
                              instr(COALESCE(NULLIF(y.departure,''),y.arrival),':')+1,2) AS INTEGER)*60
                        +CAST(substr(COALESCE(NULLIF(y.departure,''),y.arrival),length(COALESCE(NULLIF(y.departure,''),y.arrival))-1,2) AS INTEGER)+86400
                     -(CAST(substr(f.arr1,1,instr(f.arr1,':')-1) AS INTEGER)*3600
                        +CAST(substr(f.arr1,instr(f.arr1,':')+1,2) AS INTEGER)*60
                        +CAST(substr(f.arr1,length(f.arr1)-1,2) AS INTEGER))) BETWEEN 0 AND ?)
                AND (((CAST(substr(l.dep3,1,instr(l.dep3,':')-1) AS INTEGER)*3600
                        +CAST(substr(l.dep3,instr(l.dep3,':')+1,2) AS INTEGER)*60
                        +CAST(substr(l.dep3,length(l.dep3)-1,2) AS INTEGER))
                     -(CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),1,
                              instr(COALESCE(NULLIF(z.arrival,''),z.departure),':')-1) AS INTEGER)*3600
                        +CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),
                              instr(COALESCE(NULLIF(z.arrival,''),z.departure),':')+1,2) AS INTEGER)*60
                        +CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),length(COALESCE(NULLIF(z.arrival,''),z.departure))-1,2) AS INTEGER))) BETWEEN 0 AND ?
                   OR (CAST(substr(l.dep3,1,instr(l.dep3,':')-1) AS INTEGER)*3600
                        +CAST(substr(l.dep3,instr(l.dep3,':')+1,2) AS INTEGER)*60
                        +CAST(substr(l.dep3,length(l.dep3)-1,2) AS INTEGER)+86400
                     -(CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),1,
                              instr(COALESCE(NULLIF(z.arrival,''),z.departure),':')-1) AS INTEGER)*3600
                        +CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),
                              instr(COALESCE(NULLIF(z.arrival,''),z.departure),':')+1,2) AS INTEGER)*60
                        +CAST(substr(COALESCE(NULLIF(z.arrival,''),z.departure),length(COALESCE(NULLIF(z.arrival,''),z.departure))-1,2) AS INTEGER))) BETWEEN 0 AND ?)
              ORDER BY f.dep1,t1.trip_id,t2.trip_id,t3.trip_id,f.aseq,y.seq,l.pseq LIMIT {row_cap}
            """
            params=(*a_ids,*pf,*b_ids,*pl,*p1,*p2,*p3,
                max_transfer_wait_seconds,max_transfer_wait_seconds,
                max_transfer_wait_seconds,max_transfer_wait_seconds)
            rows=db.execute(query,params).fetchall()
            if search_stats is not None:
                search_stats["combinations_returned"]=len(rows)
                search_stats["combinations_truncated"]=len(rows)>=row_cap
            best={}
            for row in rows:
                dep_offsets=[parse_gtfs_time(row[f"dep{i}"]) for i in (1,2,3)]
                arr_offsets=[parse_gtfs_time(row[f"arr{i}"]) for i in (1,2,3)]
                if any(v is None for v in (*dep_offsets,*arr_offsets)):
                    continue
                for d1 in dates:
                    if not _active_from_prefixed(row,"1",d1): continue
                    dep1=datetime.combine(d1,time.min,IST)+dep_offsets[0]
                    if dep1<now_ist: continue
                    arr1=datetime.combine(d1,time.min,IST)+arr_offsets[0]
                    while arr1<dep1: arr1+=timedelta(days=1)
                    for d2 in (d1,d1+timedelta(days=1)):
                        if not _active_from_prefixed(row,"2",d2): continue
                        dep2=datetime.combine(d2,time.min,IST)+dep_offsets[1]
                        while dep2<arr1: dep2+=timedelta(days=1)
                        wait1=(dep2-arr1).total_seconds()
                        if wait1>max_transfer_wait_seconds: continue
                        duration2=arr_offsets[1]-dep_offsets[1]
                        if duration2<timedelta(0): duration2+=timedelta(days=1)
                        arr2=dep2+duration2
                        for d3 in (d2,d2+timedelta(days=1)):
                            if not _active_from_prefixed(row,"3",d3): continue
                            dep3=datetime.combine(d3,time.min,IST)+dep_offsets[2]
                            while dep3<arr2: dep3+=timedelta(days=1)
                            wait2=(dep3-arr2).total_seconds()
                            if wait2>max_transfer_wait_seconds: continue
                            duration3=arr_offsets[2]-dep_offsets[2]
                            if duration3<timedelta(0): duration3+=timedelta(days=1)
                            arr3=dep3+duration3
                            key=(row["rid1"],row["rid2"],row["rid3"])
                            score=(dep1,arr3,wait1+wait2,key,row["tid1"],row["tid2"],row["tid3"],row["aseq"],row["yseq"],row["pseq"])
                            if key not in best or score<best[key][0]:
                                best[key]=(score,row,d1,dep1,arr1,dep2,arr2,dep3,arr3)
            selected=sorted(best.values(),key=lambda item:item[0])[:limit]
            output=[]
            for _,row,d1,dep1,arr1,dep2,arr2,dep3,arr3 in selected:
                sequences=[self._trip_sequence(db,row[f"tid{i}"],row[f"{'a' if i==1 else 'y' if i==2 else 'p'}seq"],row[f"{'x' if i==1 else 'z' if i==2 else 'b'}seq"]) for i in (1,2,3)]
                flattened=tuple(sequences[0])+tuple(sequences[1][1:])+tuple(sequences[2][1:])
                ids=[stop.id for stop in flattened]
                if len(ids)!=len(set(ids)):
                    continue
                legs=(JourneyLeg(row["rid1"],row["rn1"] or row["rid1"],row["tid1"],sequences[0][0],sequences[0][-1],row["dep1"],row["arr1"],dep1.isoformat(),arr1.isoformat(),sequences[0]),
                      JourneyLeg(row["rid2"],row["rn2"] or row["rid2"],row["tid2"],sequences[1][0],sequences[1][-1],row["dep2"],row["arr2"],dep2.isoformat(),arr2.isoformat(),sequences[1]),
                      JourneyLeg(row["rid3"],row["rn3"] or row["rid3"],row["tid3"],sequences[2][0],sequences[2][-1],row["dep3"],row["arr3"],dep3.isoformat(),arr3.isoformat(),sequences[2]))
                output.append(Journey("+".join(leg.route_id for leg in legs)," → ".join(leg.route_name for leg in legs),
                    sequences[0][0],sequences[-1][-1],2,stop_sequence=flattened,
                    departure_time=row["dep1"],arrival_time=row["arr3"],service_date=d1.isoformat(),
                    departure_at=dep1.isoformat(),arrival_at=arr3.isoformat(),legs=legs))
            return output


def _active_from_prefixed(row: sqlite3.Row, suffix: str, service_date: date) -> bool:
    day_col = WEEKDAY_COLUMNS[service_date.weekday()]
    # Column aliases encode compact day flags. Keep this mapping explicit to
    # avoid interpolating identifiers from input values.
    alias = {"monday":"m", "tuesday":"tu", "wednesday":"w", "thursday":"th",
             "friday":"f", "saturday":"sa", "sunday":"su"}[day_col]
    stamp = service_date.strftime("%Y%m%d")
    return bool(row[f"{alias}{suffix}"]) and row[f"sd{suffix}"] <= stamp <= row[f"ed{suffix}"]

