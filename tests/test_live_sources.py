from app.integrations.live_sources import LiveSourceSelector, RequestBudget


class FakeSource:
    def __init__(self, name, result):
        self.name = name
        self.result = result
        self.near_calls = 0

    def near_stop(self, latitude, longitude, radius_m):
        self.near_calls += 1
        return {**self.result, "source": self.name}

    def route_vehicles(self, route_id):
        return {"status": "empty", "source": self.name, "vehicles": []}

    def status(self):
        return {"status": "available", "source": self.name}


def test_live_selector_uses_only_reclaim_city():
    reclaim = FakeSource("reclaim_city", {"status": "available", "buses": [{
        "vehicle_id": "KA01", "gps_age_seconds": 10, "latitude": 12.0, "longitude": 77.0}]})
    selector = LiveSourceSelector({"reclaim_city": reclaim}, RequestBudget())

    result = selector.near_stop(12.0, 77.0, 600)

    assert selector.order == ["reclaim_city"]
    assert result["source"] == "reclaim_city"
    assert result["buses"][0]["vehicle_id"] == "KA01"


def test_403_opens_reclaim_circuit_and_does_not_repeat_that_request():
    reclaim = FakeSource("reclaim_city", {"status": "unavailable", "http_status": 403,
                                           "error": "HTTP 403", "buses": []})
    selector = LiveSourceSelector({"reclaim_city": reclaim}, RequestBudget())

    first = selector.near_stop(12.1, 77.1, 600)
    second = selector.near_stop(12.1, 77.1, 600)

    assert first["status"] == "unavailable"
    assert second["status"] == "unavailable"
    assert reclaim.near_calls == 1
    assert selector.budget.health()["sources"]["reclaim_city"]["circuit_open"] is True
