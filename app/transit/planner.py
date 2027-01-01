"""Deterministic, direction-aware journey lookup over imported GTFS trips."""
from bisect import bisect_left
from collections import defaultdict
import sqlite3
from app.transit.database import connect_timetable
import math
import os
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
from functools import lru_cache
import re
from threading import RLock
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
    def __init__(self, database: str, *, now_fn=None,
                 one_transfer_endpoint_candidate_cap: int | None = None):
        self.database = database
        self._cached_stop_group = lru_cache(maxsize=512)(self._resolve_stop_group_uncached)
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        if one_transfer_endpoint_candidate_cap is None:
            try:
                one_transfer_endpoint_candidate_cap=int(os.getenv("BMTC_ONE_TRANSFER_ENDPOINT_CAP", "1800"))
            except ValueError:
                one_transfer_endpoint_candidate_cap=1800
        self.one_transfer_endpoint_candidate_cap=max(1,min(100000,int(one_transfer_endpoint_candidate_cap)))
        self._walk_graph_by_stop: dict[str, list[tuple[str, int]]] | None = None
        self._walk_index_lock = RLock()
        self._walk_groups = []
        self._walk_grid = {}
        self._stop_group_by_id: dict[str, str] = {}
        self._stop_groups_by_id: dict[str, list[str]] = {}
        self._stop_name_by_id: dict[str, str] = {}
        self._hub_score_by_group: dict[str, int] = {}
        self.next_route_departure=lru_cache(maxsize=512)(self._next_route_departure)
        # Migrate existing imported databases with the covering index needed
        # for stop-anchored transfer expansion. This is idempotent and never
        # rewrites GTFS records.
        if os.getenv("BMTC_IMMUTABLE_DATABASE") != "1":
            db=connect_timetable(database)
            try:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stop_times'").fetchone():
                    db.execute("CREATE INDEX IF NOT EXISTS ix_stop_times_stop_trip_seq ON stop_times(stop_id,trip_id,seq)")
                    db.execute("CREATE INDEX IF NOT EXISTS ix_stop_times_stop_departure ON stop_times(stop_id, COALESCE(NULLIF(departure,''),arrival))")
            finally:
                db.close()

    def _db(self):
        db = connect_timetable(self.database)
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
        """Build the spatial index on demand, without materializing every walk edge."""
        with self._walk_index_lock:
            self._build_walk_index()

    def _build_walk_index(self) -> None:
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
        stop_groups={}
        for group_id,group in enumerate(groups):
            for member in group["members"]:
                stop_groups[member]=str(group_id)
        self._stop_group_by_id=stop_groups
        members: dict[str,list[str]]=defaultdict(list)
        for stop_id,group_id in stop_groups.items():
            members[group_id].append(stop_id)
        self._stop_groups_by_id=members
        self._walk_groups=groups
        self._walk_grid=grid
        self._hub_score_by_group.clear()
        self._walk_graph_by_stop={}

    def _walk_links(self, stop_id: str) -> list[tuple[str,int]]:
        with self._walk_index_lock:
            group_id=self._stop_group_by_id.get(stop_id)
            if group_id is None:
                return []
            cached=self._walk_graph_by_stop
            if stop_id in cached:
                return cached[stop_id]
            group=self._walk_groups[int(group_id)]
            links=[(target,0) for target in group["members"] if target!=stop_id]
            lat_cell=math.floor(group["lat"]/0.005); lon_cell=math.floor(group["lon"]/0.005)
            for lat_offset in range(-2,3):
                for lon_offset in range(-2,3):
                    for other_id in self._walk_grid.get((lat_cell+lat_offset,lon_cell+lon_offset),()):
                        other=self._walk_groups[other_id]
                        if other_id==int(group_id) or other["name"]==group["name"]:
                            continue
                        distance=math.ceil(self._distance_m(group["lat"],group["lon"],other["lat"],other["lon"]))
                        if distance<=900:
                            links.extend((target,distance) for target in other["members"])
            if len(cached)>=512:
                cached.pop(next(iter(cached)))
            cached[stop_id]=links
            return links

    def stop_group_key(self, stop_id: str) -> str:
        self._warm_walk_graph()
        return self._stop_group_by_id.get(stop_id,stop_id)

    def stop_name(self, stop_id: str) -> str | None:
        self._warm_walk_graph()
        return self._stop_name_by_id.get(stop_id) or None

    def stop_group_hub_score(self, stop_id: str) -> int:
        """Number of distinct GTFS routes serving the normalized coordinate stop group."""
        group_id=self.stop_group_key(stop_id)
        with self._walk_index_lock:
            if group_id not in self._hub_score_by_group:
                members=self._stop_groups_by_id.get(group_id,[stop_id])
                placeholders=','.join('?' for _ in members)
                with self._db() as db:
                    score=db.execute(f"""SELECT COUNT(DISTINCT t.route_id) FROM stop_times st
                        JOIN trips t ON t.trip_id=st.trip_id WHERE st.stop_id IN ({placeholders})""",members).fetchone()[0]
                if len(self._hub_score_by_group)>=512:
                    self._hub_score_by_group.pop(next(iter(self._hub_score_by_group)))
                self._hub_score_by_group[group_id]=score
            return self._hub_score_by_group[group_id]

    def _next_route_departure(self, stop_id: str, route_id: str, after_at: str | datetime,
                             *, service_date: date | None = None) -> datetime | None:
        """Next active scheduled departure for this exact route and boarding stop."""
        after=to_ist(datetime.fromisoformat(after_at) if isinstance(after_at,str) else after_at)
        dates=[service_date] if service_date is not None else service_dates_for_window(after,2)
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
        return earliest

    def walk_connections(self, stop_id: str, max_walk_m: int = 600) -> list[tuple[str,int,bool]]:
        """Return same-group platform links and bounded straight-line walk links."""
        if max_walk_m not in {300,600,900}:
            raise ValueError("max_walk_m must be 300, 600 or 900")
        self._warm_walk_graph()
        links=[(target,distance,distance>0) for target,distance in self._walk_links(stop_id)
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
        # Include the database and WAL revisions so imported changes invalidate lookups.
        try:
            stat = os.stat(self.database)
            try:
                wal = os.stat(str(self.database) + "-wal")
                wal_revision = (wal.st_ino, wal.st_size, wal.st_mtime_ns)
            except FileNotFoundError:
                wal_revision = None
            revision = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, wal_revision)
        except OSError:
            return self._resolve_stop_group_uncached(query)
        return list(self._cached_stop_group(query, revision))

    def _resolve_stop_group_uncached(self, query: str, revision=None) -> list[Stop]:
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




