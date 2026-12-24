"""Build a conservative crosswalk from the local and Reclaim City GTFS feeds.

The Reclaim archive is read-only input. The generated crosswalk preserves each
feed's original IDs and includes only mappings supported by exact identifiers
and matching static evidence.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sqlite3
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_DB = ROOT / "data/bmtc.sqlite"
RECLAIM_ZIP = Path("/private/tmp/bmtc_phase8_compare/bengaluru.zip")
OUTPUT = ROOT / "data/mappings/reclaim_city_ids.json"


def read_csv(zf: zipfile.ZipFile, name: str):
    with zf.open(name) as raw:
        yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))


def sequences_from_zip(zf):
    routes = {r["route_id"] for r in read_csv(zf, "routes.txt")}
    trip_info = {}
    for row in read_csv(zf, "trips.txt"):
        trip_info[row["trip_id"]] = (row["route_id"], row.get("direction_id") or "")
    trip_sequences = defaultdict(list)
    for row in read_csv(zf, "stop_times.txt"):
        trip_id = row["trip_id"]
        if trip_id not in trip_info:
            continue
        route_id, direction_id = trip_info[trip_id]
        stop_id = row["stop_id"]
        seq = int(row["stop_sequence"])
        trip_sequences[trip_id].append((seq, stop_id))
    seqs = defaultdict(lambda: defaultdict(set))
    for trip_id, pairs in trip_sequences.items():
        route_id, direction_id = trip_info[trip_id]
        seqs[route_id][direction_id].add(tuple(s for _, s in sorted(pairs)))
    route_sequences = {}
    for route_id, directions in seqs.items():
        route_sequences[route_id] = {direction: set(sequences) for direction, sequences in directions.items()}
    trips = {tid: (trip_info[tid][0], trip_info[tid][1], tuple(s for _, s in sorted(pairs)))
             for tid, pairs in trip_sequences.items()}
    return routes, route_sequences, trips


def read_local(db_path):
    db = sqlite3.connect(db_path)
    routes = {r[0] for r in db.execute("select route_id from routes")}
    trip_info = {r[0]: (r[1], r[2] or "") for r in db.execute("select trip_id,route_id,direction_id from trips")}
    trip_sequences = defaultdict(list)
    for trip_id, seq, stop_id in db.execute("select trip_id,seq,stop_id from stop_times order by trip_id,seq"):
        if trip_id not in trip_info:
            continue
        route_id, direction_id = trip_info[trip_id]
        trip_sequences[trip_id].append((seq, stop_id))
    seqs = defaultdict(lambda: defaultdict(set))
    for trip_id, pairs in trip_sequences.items():
        route_id, direction_id = trip_info[trip_id]
        seqs[route_id][direction_id].add(tuple(s for _, s in pairs))
    route_sequences = {}
    for route_id, directions in seqs.items():
        route_sequences[route_id] = {direction: set(sequences) for direction, sequences in directions.items()}
    trips = {tid: (trip_info[tid][0], trip_info[tid][1], tuple(s for _, s in pairs))
             for tid, pairs in trip_sequences.items()}
    stops = {r[0]: {"name": r[1], "lat": r[2], "lon": r[3]}
             for r in db.execute("select stop_id,name,lat,lon from stops")}
    metadata = dict(db.execute("select key,value from feed_metadata"))
    db.close()
    return routes, route_sequences, trips, stops, metadata


def normalized_name(s):
    return " ".join((s or "").casefold().replace("-", " ").split())


def distance_m(a, b):
    if None in (a.get("lat"), a.get("lon"), b.get("lat"), b.get("lon")):
        return None
    p1, p2 = math.radians(a["lat"]), math.radians(b["lat"])
    dp = math.radians(b["lat"] - a["lat"])
    dl = math.radians(b["lon"] - a["lon"])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def main():
    if not RECLAIM_ZIP.is_file():
        raise SystemExit(f"Reclaim GTFS archive not found: {RECLAIM_ZIP}")
    digest = hashlib.sha256(RECLAIM_ZIP.read_bytes()).hexdigest()
    with zipfile.ZipFile(RECLAIM_ZIP) as zf:
        reclaim_routes, reclaim_sequences, reclaim_trips = sequences_from_zip(zf)
        reclaim_stops = {r["stop_id"]: {"name": r["stop_name"], "lat": float(r["stop_lat"]),
                                           "lon": float(r["stop_lon"])}
                         for r in read_csv(zf, "stops.txt")}
        info = next(read_csv(zf, "feed_info.txt"))
        reclaim_version = info.get("feed_version") or "unknown"
    local_routes, local_sequences, local_trips, local_stops, local_meta = read_local(LOCAL_DB)

    route_map = {}
    for route_id in sorted(reclaim_routes & local_routes):
        remote = reclaim_sequences.get(route_id, {})
        local = local_sequences.get(route_id, {})
        # Direction IDs are labels; the ordered stop sequences define direction.
        remote_groups = sorted(tuple(sorted(v)) for v in remote.values())
        local_groups = sorted(tuple(sorted(v)) for v in local.values())
        if remote_groups and remote_groups == local_groups:
            route_map[route_id] = {
                "reclaim_id": route_id, "local_id": route_id,
                "confidence": "VERIFIED", "method": "exact_route_id_and_all_direction_ordered_stop_sequences",
                "direction_sequence_count": sum(len(v) for v in local.values()),
                "direction_sequence_sha256": sorted(hashlib.sha256("\0".join(seq).encode()).hexdigest()
                    for groups in local.values() for seq in groups),
            }

    stop_map = {}
    for stop_id in sorted(reclaim_stops.keys() & local_stops.keys()):
        remote, local = reclaim_stops[stop_id], local_stops[stop_id]
        dist = distance_m(remote, local)
        if (normalized_name(remote["name"]) == normalized_name(local["name"])
                and dist is not None and dist <= 50):
            stop_map[stop_id] = {"reclaim_id": stop_id, "local_id": stop_id,
                                 "confidence": "VERIFIED", "method": "exact_stop_id_name_and_coordinates",
                                 "distance_m": round(dist, 2)}

    trip_map = {}
    for trip_id in sorted(reclaim_trips.keys() & local_trips.keys()):
        rr, rd, rs = reclaim_trips[trip_id]
        lr, ld, ls = local_trips[trip_id]
        if rr in route_map and rr == lr and rs == ls:
            trip_map[trip_id] = {"reclaim_id": trip_id, "local_id": trip_id,
                                 "route_id": rr, "confidence": "VERIFIED",
                                 "method": "exact_trip_id_route_id_and_full_ordered_stop_sequence",
                                 "direction_id_reclaim": rd, "direction_id_local": ld,
                                 "stop_count": len(rs)}

    result = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "sources": {
            "reclaim_city_static_gtfs": {"url": "https://maps.reclaim.city/gtfs/bengaluru.zip",
                "feed_version": reclaim_version, "sha256": digest, "license": "ODbL-1.0",
                "archive_provenance": "Reclaim City archive; Phase 8 report records the source as Vonter/bmtc-gtfs plus routes from BMTC app added by Reclaim City."},
            "local_gtfs": {"url": local_meta.get("feed_publisher_url"),
                "feed_version": local_meta.get("feed_version"), "license": "ODbL-1.0"},
        },
        "mapping_policy": "Only exact identifiers are retained. Routes additionally require every direction's complete ordered stop-sequence groups to match. Stops require normalized names and coordinates within 50 metres. Trips require exact ID, route, and complete ordered stops. No name/suffix/time-based ID invention.",
        "routes": route_map, "stops": stop_map, "trips": trip_map,
        "counts": {"reclaim_routes": len(reclaim_routes), "local_routes": len(local_routes),
                   "verified_routes": len(route_map), "reclaim_stops": len(reclaim_stops),
                   "local_stops": len(local_stops), "verified_stops": len(stop_map),
                   "reclaim_trips": len(reclaim_trips), "local_trips": len(local_trips),
                   "verified_trips": len(trip_map)},
    }
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(result["counts"], indent=2))


if __name__ == "__main__":
    main()
