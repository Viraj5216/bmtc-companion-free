"""Read-only stop departures from Reclaim City's Bengaluru BMTC API."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from app.integrations.live_sources import RequestBudget


class ReclaimCityDeparturesClient:
    """Fetch a bounded stop board; public endpoint, no credentials or retries."""

    source = "Reclaim City Bengaluru BMTC live + GTFS"

    def __init__(self, *, timeout_seconds: float = 8.0,
                 request_budget: RequestBudget | None = None):
        self.timeout_seconds = timeout_seconds
        self.request_budget = request_budget or RequestBudget(cache_seconds=20.0)
        self.base_url = "https://api.reclaim.city/transit/v1/departures"

    def get_departures(self, latitude: float, longitude: float, *, now: datetime,
                       window_minutes: int = 60) -> tuple[dict, datetime]:
        params = urlencode({
            "system": "bmtc",
            "stop": f"{latitude:.5f},{longitude:.5f}",
            "time": now.strftime("%H:%M"),
            "window_min": max(1, min(int(window_minutes), 120)),
        })
        url = f"{self.base_url}?{params}"

        def fetch():
            RequestBudget.pace()
            request = Request(url, headers={
                "User-Agent": "BMTC-Companion/1.0 (read-only transit lookup)",
                "Accept": "application/json",
            })
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read())
                if response.status != 200:
                    raise RuntimeError(f"HTTP {response.status}")
            if not isinstance(payload, dict):
                raise ValueError("Invalid departures response")
            return {"payload": payload, "received_at": datetime.now(timezone.utc).isoformat()}

        result = self.request_budget.fetch("reclaim_city_departures", url, fetch,
                                           timeout=self.timeout_seconds + 1)
        if result is None:
            raise RuntimeError("departures_feed_unavailable_or_rate_limited")
        payload = result.get("payload")
        received_at = datetime.fromisoformat(result["received_at"])
        if not isinstance(payload, dict) or not isinstance(payload.get("live", {}), dict):
            raise ValueError("Invalid departures response structure")
        return payload, received_at
