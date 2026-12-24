import tempfile
import unittest
import zipfile
import sqlite3
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from app.transit.gtfs import import_gtfs
from app.transit.planner import AmbiguousStop, NoSuchStop, Planner


class TransitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        archive = root / "feed.zip"
        files = {
            "stops.txt": "stop_id,stop_name,stop_lat,stop_lon\na,Alpha Gate,1,1\nb,Central,1.1,1.1\nd,Centrak,1.3,1.3\nc,Omega,1.2,1.2\n",
            "routes.txt": "route_id,route_short_name,route_long_name\nr1,10,Alpha-Omega\nr2,20,Central-Omega\n",
            "trips.txt": "route_id,service_id,trip_id,direction_id\nr1,svc,t1,0\nr2,svc,t2,0\n",
            "calendar.txt": "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nsvc,1,1,1,1,1,1,1,20260101,20271231\n",
            "stop_times.txt": "trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,08:00:00,08:00:00,a,1\nt1,08:10:00,08:10:00,b,2\nt1,08:30:00,08:30:00,c,3\nt2,08:15:00,08:15:00,b,1\nt2,08:25:00,08:25:00,c,2\n",
        }
        with zipfile.ZipFile(archive, "w") as zf:
            for name, data in files.items(): zf.writestr(name, data)
        db = root / "feed.sqlite"
        counts = import_gtfs(archive, db)
        self.assertEqual(counts["routes"], 2)
        self.planner = Planner(str(db))

    def tearDown(self):
        self.temp.cleanup()

    def test_direct_journey_respects_direction(self):
        self.assertEqual([j.route_id for j in self.planner.direct_journeys("alpha gate", "Omega")], ["r1"])
        # Both stops may be intermediate points in the trip; only their order
        # in the same trip matters, and the displayed sequence is the segment.
        self.assertEqual([s.name for s in self.planner.direct_journeys("Alpha Gate", "Central")[0].stop_sequence],
                         ["Alpha Gate", "Central"])
        self.assertEqual([s.name for s in self.planner.direct_journeys("Central", "Omega")[0].stop_sequence],
                         ["Central", "Omega"])
        self.assertEqual(self.planner.direct_journeys("Omega", "Alpha Gate"), [])

    def test_one_transfer_candidate(self):
        options = self.planner.one_transfer_journeys("Alpha Gate", "Omega")
        self.assertTrue(options)
        self.assertEqual(options[0].transfers, 1)
        self.assertEqual([s.name for s in options[0].stop_sequence], ["Alpha Gate", "Central", "Omega"])

    def test_transfer_rejected_when_second_bus_leaves_too_early(self):
        with sqlite3.connect(self.planner.database) as db:
            db.execute("UPDATE stop_times SET departure='08:05:00' WHERE trip_id='t2' AND stop_id='b'")
        self.assertEqual(self.planner.one_transfer_journeys("Alpha Gate", "Omega"), [])


    def test_ambiguous_stop(self):
        with self.assertRaises(AmbiguousStop): self.planner.resolve_stop("Centra")

    def test_unknown_stop(self):
        with self.assertRaises(NoSuchStop): self.planner.resolve_stop("Nowhere")

    def test_journey_service_uses_requested_departure_time_and_skips_current_live_feed(self):
        from app.transit.journey_service import IdRegistry, JourneyService
        root=Path(self.temp.name)
        mapping=root/"ids.json"
        mapping.write_text('{"sources":{},"routes":{},"stops":{},"trips":{}}')
        class UnexpectedLiveCache:
            def get(self):
                raise AssertionError("future schedule search must not query current live data")
        checked_at=datetime(2026,12,12,6,0,tzinfo=ZoneInfo("Asia/Kolkata"))
        service=JourneyService(self.planner.database,IdRegistry(mapping),live_cache=UnexpectedLiveCache(),
            live_enabled=True,now_fn=lambda:checked_at)
        result=service.search("Alpha Gate","Omega",departure_at="2026-12-13T07:00:00+05:30")
        self.assertEqual(result["requested_departure_at"],"2026-12-13T07:00:00+05:30")
        self.assertEqual(result["planning_time_basis"],"requested_departure")
        self.assertEqual(result["retrieved_at"],checked_at.isoformat())
        self.assertTrue(any(option["scheduled"]["departure_at"].startswith("2026-12-13T08:00:00")
                            for option in result["options"]))
        with self.assertRaisesRegex(ValueError,"ISO-8601"):
            service.search("Alpha Gate","Omega",departure_at="tomorrow at 7")



if __name__ == "__main__":
    unittest.main()
