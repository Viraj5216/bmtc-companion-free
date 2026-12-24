import argparse
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.transit.gtfs import import_gtfs

parser = argparse.ArgumentParser(description="Import a local GTFS zip into SQLite")
parser.add_argument("archive")
parser.add_argument("--database", default="data/bmtc.sqlite")
args = parser.parse_args()
print(import_gtfs(args.archive, args.database))

