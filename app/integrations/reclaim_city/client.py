from __future__ import annotations
from datetime import datetime, timezone, timedelta
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from .schemas import FeedResult, FeedStatus
from .trip_updates import parse_trip_updates
from .vehicle_positions import parse_vehicle_positions
from app.integrations.live_sources import RequestBudget

class ReclaimCityClient:
    """One-shot read-only client; no retries or polling."""
    def __init__(self, *, timeout_seconds=15, max_feed_age_seconds=60,
                 max_position_age_seconds=900, max_trip_update_age_seconds=900):
        self.timeout_seconds=timeout_seconds
        self.max_feed_age_seconds=max_feed_age_seconds
        self.max_position_age_seconds=max_position_age_seconds
        self.max_trip_update_age_seconds=max_trip_update_age_seconds
        self.realtime_base="https://maps.reclaim.city/bengaluru/rt"
        self.request_budget=RequestBudget()
    def _get_json(self,url):
        payload,metadata=self._get_json_observed(url)
        return payload,datetime.fromisoformat(metadata["response_received_at_utc"])
    def _get_json_observed(self,url):
        result=self.request_budget.fetch("reclaim_city",url,
            lambda:self._fetch_json_observed(url),timeout=self.timeout_seconds+1)
        if result is None:
            raise RuntimeError("reclaim_city_circuit_open_or_request_failed")
        return result
    def _fetch_json_observed(self,url):
        RequestBudget.pace()
        requested=datetime.now(timezone.utc)
        request=Request(url,headers={"User-Agent":"BMTC-data-layer/1.0","Accept":"application/json"})
        with urlopen(request,timeout=self.timeout_seconds) as response:
            status=response.status
            headers=response.headers
            body=response.read()
        received=datetime.now(timezone.utc)
        if status!=200: raise RuntimeError(f"HTTP {status} from {url}")
        payload=json.loads(body)
        if not isinstance(payload,dict): raise ValueError(f"Expected JSON object from {url}")
        ist=timezone(timedelta(hours=5,minutes=30))
        metadata={"url":url,"http_status":status,"request_started_at_utc":requested.isoformat(),
            "request_started_at_ist":requested.astimezone(ist).isoformat(),
            "response_received_at_utc":received.isoformat(),
            "response_received_at_ist":received.astimezone(ist).isoformat(),
            "response_bytes":len(body),
            "headers":{key:headers.get(key) for key in ("Date","Age","Cache-Control","Content-Type","Content-Length","ETag","Last-Modified") if headers.get(key) is not None}}
        return payload,metadata
    def get_status(self):
        url=f"{self.realtime_base}/status.json"
        try:
            data,metadata=self._get_json_observed(url); retrieved=datetime.fromisoformat(metadata["response_received_at_utc"])
            epoch=data.get("feed_time",data.get("generated"))
            generated=datetime.fromtimestamp(int(epoch),timezone.utc) if epoch else None
            age=(retrieved-generated).total_seconds() if generated else None
            state="unavailable" if data.get("ok") is not True else ("stale" if age is None or age < -30 or age > self.max_feed_age_seconds else "available")
            return FeedStatus(source=url,retrieved_at=retrieved,generated_at=generated,
                input_age_seconds=data.get("input_age_s"),newest_fix_age_seconds=data.get("newest_fix_age_s"),
                ok=bool(data.get("ok")),error=data.get("error"),vehicles=data.get("vehicles"),
                on_trip=data.get("on_trip"),on_route=data.get("on_route"),trip_updates=data.get("trip_updates"),
                consecutive_failures=data.get("consecutive_failures"),static_feed_version=data.get("static_feed_version"),
                request_metadata=metadata,status=state)
        except (HTTPError,URLError,TimeoutError,ValueError,RuntimeError,OSError) as exc:
            return FeedStatus(source=url,retrieved_at=datetime.now(timezone.utc),generated_at=None,
                input_age_seconds=None,newest_fix_age_seconds=None,ok=False,error=f"{type(exc).__name__}: {exc}",status="unavailable")
    def get_vehicle_positions(self,*,local_route_ids=None,local_trip_ids=None,local_stop_ids=None,now=None):
        url=f"{self.realtime_base}/vehicle_positions.json"
        try:
            payload,metadata=self._get_json_observed(url)
            retrieved=datetime.fromisoformat(metadata["response_received_at_utc"])
            result=parse_vehicle_positions(payload,now=now or retrieved,max_feed_age_seconds=self.max_feed_age_seconds,
                max_fix_age_seconds=self.max_position_age_seconds,local_route_ids=local_route_ids,
                local_trip_ids=local_trip_ids,local_stop_ids=local_stop_ids)
            return result.model_copy(update={"request_metadata":metadata})
        except (HTTPError,URLError,TimeoutError,ValueError,RuntimeError,OSError) as exc:
            return FeedResult(source=url,retrieved_at=datetime.now(timezone.utc),feed_timestamp=None,
                feed_version=None,status="unavailable",error=f"{type(exc).__name__}: {exc}")
    def get_trip_updates(self,*,local_route_ids=None,local_trip_ids=None,local_stop_ids=None,now=None):
        url=f"{self.realtime_base}/trip_updates.json"
        try:
            payload,metadata=self._get_json_observed(url)
            retrieved=datetime.fromisoformat(metadata["response_received_at_utc"])
            result=parse_trip_updates(payload,now=now or retrieved,max_feed_age_seconds=self.max_feed_age_seconds,
                max_update_age_seconds=self.max_trip_update_age_seconds,local_route_ids=local_route_ids,
                local_trip_ids=local_trip_ids,local_stop_ids=local_stop_ids)
            return result.model_copy(update={"request_metadata":metadata})
        except (HTTPError,URLError,TimeoutError,ValueError,RuntimeError,OSError) as exc:
            return FeedResult(source=url,retrieved_at=datetime.now(timezone.utc),feed_timestamp=None,
                feed_version=None,status="unavailable",error=f"{type(exc).__name__}: {exc}")
