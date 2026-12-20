from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class GTFSRTModel(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True, alias_generator=to_camel)


class FeedHeader(GTFSRTModel):
    gtfs_realtime_version: str | None = None
    incrementality: str | None = None
    timestamp: str | int | None = None
    feed_version: str | None = None


class Position(GTFSRTModel):
    latitude: float | None = None
    longitude: float | None = None
    bearing: float | None = None
    speed: float | None = None


class VehicleDescriptor(GTFSRTModel):
    id: str | None = None
    label: str | None = None
    license_plate: str | None = None


class TripDescriptor(GTFSRTModel):
    trip_id: str | None = None
    route_id: str | None = None
    start_date: str | None = None
    start_time: str | None = None
    schedule_relationship: str | None = None


class VehicleRecord(GTFSRTModel):
    trip: TripDescriptor | None = None
    position: Position | None = None
    current_stop_sequence: int | None = None
    current_status: str | None = None
    timestamp: str | int | None = None
    stop_id: str | None = None
    vehicle: VehicleDescriptor | None = None


class StopTimeEvent(GTFSRTModel):
    delay: int | None = None
    time: str | int | None = None
    uncertainty: int | None = None


class StopTimeUpdate(GTFSRTModel):
    stop_sequence: int | None = None
    arrival: StopTimeEvent | None = None
    departure: StopTimeEvent | None = None
    stop_id: str | None = None
    schedule_relationship: str | None = None


class TripUpdateRecord(GTFSRTModel):
    trip: TripDescriptor | None = None
    stop_time_update: list[StopTimeUpdate] = Field(default_factory=list)
    vehicle: VehicleDescriptor | None = None
    timestamp: str | int | None = None


class FeedEntity(GTFSRTModel):
    id: str | None = None
    vehicle: VehicleRecord | None = None
    trip_update: TripUpdateRecord | None = None


class FeedMessage(GTFSRTModel):
    header: FeedHeader
    entity: list[FeedEntity] = Field(default_factory=list)


class FeedStatus(BaseModel):
    source: str
    retrieved_at: datetime
    generated_at: datetime | None
    input_age_seconds: float | None
    newest_fix_age_seconds: float | None
    ok: bool
    error: str | None = None
    vehicles: int | None = None
    on_trip: int | None = None
    on_route: int | None = None
    trip_updates: int | None = None
    consecutive_failures: int | None = None
    static_feed_version: str | None = None
    request_metadata: dict[str, Any] = Field(default_factory=dict)
    status: Literal["available", "stale", "unavailable"]


class LiveVehicle(BaseModel):
    source: str
    entity_id: str | None = None
    vehicle_id: str | None = None
    registration: str | None = None
    latitude: float
    longitude: float
    bearing: float | None = None
    speed: float | None = None
    position_timestamp: datetime
    gps_fix_age_seconds: float
    trip_id: str | None = None
    local_trip_id: str | None = None
    route_id: str | None = None
    local_route_id: str | None = None
    start_date: str | None = None
    schedule_relationship: str | None = None
    current_status: str | None = None
    current_stop_id: str | None = None
    current_stop_sequence: int | None = None
    local_stop_id: str | None = None


class LiveArrival(BaseModel):
    source: str
    entity_id: str | None = None
    vehicle_id: str | None = None
    trip_id: str | None = None
    local_trip_id: str | None = None
    route_id: str | None = None
    local_route_id: str | None = None
    start_date: str | None = None
    schedule_relationship: str | None = None
    stop_id: str
    local_stop_id: str | None = None
    stop_sequence: int | None = None
    predicted_arrival: datetime
    delay_seconds: int | None = None
    trip_update_timestamp: datetime
    trip_update_age_seconds: float


class FeedResult(BaseModel):
    source: str
    retrieved_at: datetime
    feed_timestamp: datetime | None
    feed_version: str | None
    status: Literal["available", "stale", "unavailable"]
    raw_entity_count: int = 0
    record_count: int = 0
    rejected_invalid_count: int = 0
    rejected_stale_count: int = 0
    rejected_malformed_count: int = 0
    rejected_invalid_coordinate_count: int = 0
    rejected_future_timestamp_count: int = 0
    error: str | None = None
    request_metadata: dict[str, Any] = Field(default_factory=dict)
    records: list[Any] = Field(default_factory=list)
