import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.transit.planner import Planner

DB=Path(__file__).resolve().parents[1]/"data"/"bmtc.sqlite"
planner=Planner(str(DB))
pairs=[("Huskur Gate","Silk Board"),("Electronic City","Majestic"),
       ("Silk Board","Majestic"),("Huskur Gate","Electronic City")]
for origin,destination in pairs:
    journeys=planner.direct_journeys(origin,destination,1000)
    print(f"{origin} -> {destination}: {len(journeys)} direct routes")
    for journey in journeys[:3]:
        names=" > ".join(stop.name for stop in journey.stop_sequence)
        print(f"  {journey.route_name} [{journey.route_id}] {journey.departure_time}–{journey.arrival_time}")
        print(f"    {names}")
    if not journeys:
        transfers=planner.one_transfer_journeys(origin,destination,5)
        print(f"  schedule-feasible transfers today: {len(transfers)}")
        for journey in transfers:
            print(f"  {journey.route_name} [{journey.route_id}] {journey.departure_time}–{journey.arrival_time}")
