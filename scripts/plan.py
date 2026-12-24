import argparse
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.transit.planner import AmbiguousStop, NoSuchStop
from app.transit.journey_service import make_default_service

parser = argparse.ArgumentParser(description="Query scheduled and live BMTC transit data")
parser.add_argument("origin", nargs="?")
parser.add_argument("destination", nargs="?")
parser.add_argument("--database", default=None)
parser.add_argument("--scheduled-only", action="store_true")
parser.add_argument("--arrivals-at", help="Return live arrivals at a stop")
parser.add_argument("--vehicles-on", help="Return live vehicles on a local GTFS route ID")
parser.add_argument("--ask", help="Journey request such as 'from Huskur Gate to Silk Board'")
args = parser.parse_args()
try:
    if args.database:
        import os
        os.environ["BMTC_DATABASE"] = args.database
    service = make_default_service()
    if args.arrivals_at:
        result = service.arrivals_at(args.arrivals_at)
    elif args.vehicles_on:
        result = service.vehicles_on_route(args.vehicles_on)
    else:
        if args.ask:
            import re
            match = re.search(r"\bfrom\s+(.+?)\s+to\s+(.+?)[?.!]*$", args.ask.strip(), re.IGNORECASE)
            if not match:
                parser.error("--ask must contain 'from <origin> to <destination>'")
            origin, destination = match.group(1).strip(), match.group(2).strip()
        else:
            origin, destination = args.origin, args.destination
        if not origin or not destination:
            parser.error("provide ORIGIN DESTINATION, --ask, --arrivals-at, or --vehicles-on")
        result = service.scheduled_search(origin, destination) if args.scheduled_only else service.search(origin, destination)
    print(json.dumps(result, indent=2, ensure_ascii=False))
except (AmbiguousStop, NoSuchStop) as exc:
    print(exc)
    raise SystemExit(2)

