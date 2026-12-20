"""Import core GTFS files into a compact SQLite database."""
from __future__ import annotations
import csv
import sqlite3
import zipfile
from pathlib import Path
import io


SCHEMA = """
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS stops(stop_id TEXT PRIMARY KEY, name TEXT NOT NULL, lat REAL, lon REAL);
CREATE TABLE IF NOT EXISTS routes(route_id TEXT PRIMARY KEY, short_name TEXT NOT NULL, long_name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS trips(trip_id TEXT PRIMARY KEY, route_id TEXT NOT NULL, service_id TEXT NOT NULL,
 direction_id TEXT, shape_id TEXT, FOREIGN KEY(route_id) REFERENCES routes(route_id));
CREATE TABLE IF NOT EXISTS stop_times(trip_id TEXT NOT NULL, stop_id TEXT NOT NULL, seq INTEGER NOT NULL,
 arrival TEXT, departure TEXT, PRIMARY KEY(trip_id, seq),
 FOREIGN KEY(trip_id) REFERENCES trips(trip_id), FOREIGN KEY(stop_id) REFERENCES stops(stop_id));
CREATE INDEX IF NOT EXISTS ix_stop_times_stop ON stop_times(stop_id);
CREATE INDEX IF NOT EXISTS ix_stop_times_stop_trip_seq ON stop_times(stop_id,trip_id,seq);
CREATE INDEX IF NOT EXISTS ix_stop_times_stop_departure ON stop_times(
    stop_id, COALESCE(NULLIF(departure,''),arrival));
CREATE INDEX IF NOT EXISTS ix_trips_route ON trips(route_id);
CREATE INDEX IF NOT EXISTS ix_trips_shape ON trips(shape_id);
CREATE TABLE IF NOT EXISTS shapes(shape_id TEXT NOT NULL, seq INTEGER NOT NULL, lat REAL, lon REAL,
 dist REAL, PRIMARY KEY(shape_id,seq));
CREATE TABLE IF NOT EXISTS feed_metadata(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS service_calendar(service_id TEXT PRIMARY KEY, monday INTEGER,tuesday INTEGER,wednesday INTEGER,
 thursday INTEGER,friday INTEGER,saturday INTEGER,sunday INTEGER,start_date TEXT,end_date TEXT);
"""


def _rows(zf: zipfile.ZipFile, name: str):
    """Yield rows without materializing large GTFS tables in memory."""
    with zf.open(name) as stream:
        wrapper = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
        yield from csv.DictReader(wrapper)


def _insert_batches(db, sql, rows, convert, batch_size=10000):
    batch=[]
    count=0
    for row in rows:
        batch.append(convert(row))
        if len(batch) >= batch_size:
            db.executemany(sql,batch)
            count += len(batch)
            batch=[]
    if batch:
        db.executemany(sql,batch)
        count += len(batch)
    return count


def import_gtfs(archive: str | Path, database: str | Path) -> dict[str, int]:
    """Import a GTFS ZIP transactionally and return counts plus basic quality indicators."""
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
        required = {"stops.txt", "routes.txt", "trips.txt", "stop_times.txt"}
        if not required <= names:
            raise ValueError(f"GTFS archive missing: {', '.join(sorted(required - names))}")
        Path(database).parent.mkdir(parents=True,exist_ok=True)
        db = sqlite3.connect(database)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            trip_columns={row[1] for row in db.execute("PRAGMA table_info(trips)")}
            if "shape_id" not in trip_columns:
                db.execute("ALTER TABLE trips ADD COLUMN shape_id TEXT")
            with db:
                for table in ("stop_times", "shapes", "trips", "routes", "stops", "feed_metadata", "service_calendar"):
                    db.execute(f"DELETE FROM {table}")
                counts={}
                counts["stops"]=_insert_batches(db,"INSERT INTO stops VALUES(?,?,?,?)",_rows(zf,"stops.txt"),
                    lambda r:(r["stop_id"],r.get("stop_name", ""),_float(r.get("stop_lat")),_float(r.get("stop_lon"))))
                counts["routes"]=_insert_batches(db,"INSERT INTO routes VALUES(?,?,?)",_rows(zf,"routes.txt"),
                    lambda r:(r["route_id"],r.get("route_short_name", ""),r.get("route_long_name", "")))
                counts["trips"]=_insert_batches(db,"INSERT INTO trips VALUES(?,?,?,?,?)",_rows(zf,"trips.txt"),
                    lambda r:(r["trip_id"],r["route_id"],r.get("service_id", ""),r.get("direction_id"),r.get("shape_id")))
                counts["stop_times"]=_insert_batches(db,"INSERT INTO stop_times VALUES(?,?,?,?,?)",_rows(zf,"stop_times.txt"),
                    lambda r:(r["trip_id"],r["stop_id"],int(r["stop_sequence"]),r.get("arrival_time"),r.get("departure_time")))
                if "shapes.txt" in names:
                    counts["shape_points"]=_insert_batches(db,"INSERT INTO shapes VALUES(?,?,?,?,?)",_rows(zf,"shapes.txt"),
                        lambda r:(r["shape_id"],int(r["shape_pt_sequence"]),_float(r.get("shape_pt_lat")),_float(r.get("shape_pt_lon")),_float(r.get("shape_dist_traveled"))))
                else:
                    counts["shape_points"]=0
                if "feed_info.txt" in names:
                    for row in _rows(zf,"feed_info.txt"):
                        db.executemany("INSERT INTO feed_metadata VALUES(?,?)",row.items())
                if "calendar.txt" in names:
                    def calendar_row(r):
                        return (r["service_id"],*(int(r.get(day,0) or 0) for day in
                            ("monday","tuesday","wednesday","thursday","friday","saturday","sunday")),
                            r.get("start_date"),r.get("end_date"))
                    _insert_batches(db,"INSERT INTO service_calendar VALUES(?,?,?,?,?,?,?,?,?,?)",_rows(zf,"calendar.txt"),calendar_row)
                counts["routes_with_ordered_stops"]=db.execute("""
                    SELECT COUNT(*) FROM (SELECT t.route_id FROM trips t JOIN stop_times st USING(trip_id)
                    GROUP BY t.route_id HAVING COUNT(DISTINCT st.stop_id)>=2)
                """).fetchone()[0]
                counts["stops_missing_coordinates"]=db.execute("SELECT COUNT(*) FROM stops WHERE lat IS NULL OR lon IS NULL").fetchone()[0]
                counts["stop_times_missing_time"]=db.execute("SELECT COUNT(*) FROM stop_times WHERE arrival IS NULL OR arrival='' ").fetchone()[0]
                counts["trips_without_stop_times"]=db.execute("SELECT COUNT(*) FROM trips t LEFT JOIN stop_times s USING(trip_id) WHERE s.trip_id IS NULL").fetchone()[0]
            return counts
        finally:
            db.close()


def _float(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None

