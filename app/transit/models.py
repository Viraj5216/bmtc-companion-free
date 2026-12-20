from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Stop:
    id: str
    name: str
    lat: float | None = None
    lon: float | None = None


@dataclass(frozen=True)
class JourneyLeg:
    route_id: str
    route_name: str
    trip_id: str
    origin: Stop
    destination: Stop
    departure_time: str | None = None
    arrival_time: str | None = None
    departure_at: str | None = None
    arrival_at: str | None = None
    stop_sequence: tuple[Stop, ...] = ()
    service_date: str | None = None


@dataclass(frozen=True)
class Journey:
    route_id: str
    route_name: str
    origin: Stop
    destination: Stop
    transfers: int = 0
    scheduled: bool = True
    stop_sequence: tuple[Stop, ...] = ()
    departure_time: str | None = None
    arrival_time: str | None = None
    service_date: str | None = None
    departure_at: str | None = None
    arrival_at: str | None = None
    legs: tuple[JourneyLeg, ...] = ()
    transfer_details: tuple[dict, ...] = ()

