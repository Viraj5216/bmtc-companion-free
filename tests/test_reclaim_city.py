from datetime import datetime, timezone

from app.integrations.reclaim_city.trip_updates import parse_trip_updates
from app.integrations.reclaim_city.vehicle_positions import parse_vehicle_positions


NOW = datetime.fromtimestamp(1_700_000_010, timezone.utc)


def header(timestamp=1_700_000_010):
    return {"gtfsRealtimeVersion": "2.0", "incrementality": "FULL_DATASET",
            "timestamp": str(timestamp), "feedVersion": "20261109"}


def test_vehicle_position_exact_id_mapping_and_timestamp_are_preserved():
    payload = {"header": header(), "entity": [{"id": "bus-1", "vehicle": {
        "trip": {"tripId": "trip-1", "routeId": "route-1", "startDate": "20261210",
                 "scheduleRelationship": "SCHEDULED"},
        "position": {"latitude": 12.8, "longitude": 77.6, "bearing": 270},
        "timestamp": "1700000005", "stopId": "stop-1",
        "vehicle": {"id": "bus-1", "licensePlate": "KA00AA0000"}}}]}
    result = parse_vehicle_positions(payload, now=NOW, local_route_ids={"route-1"},
                                     local_trip_ids={"trip-1"}, local_stop_ids={"stop-1"})
    record = result.records[0]
    assert result.status == "available"
    assert record.position_timestamp == datetime.fromtimestamp(1_700_000_005, timezone.utc)
    assert record.gps_fix_age_seconds == 5
    assert (record.local_route_id, record.local_trip_id, record.local_stop_id) == (
        "route-1", "trip-1", "stop-1")


def test_vehicle_parser_rejects_invalid_and_stale_positions():
    payload = {"header": header(), "entity": [
        {"id": "bad", "vehicle": {"position": {"latitude": 99, "longitude": 77},
                                  "timestamp": "1700000000"}},
        {"id": "old", "vehicle": {"position": {"latitude": 12, "longitude": 77},
                                  "timestamp": "1699999000"}},
    ]}
    result = parse_vehicle_positions(payload, now=NOW, max_fix_age_seconds=120)
    assert result.record_count == 0
    assert result.rejected_invalid_count == 1
    assert result.rejected_stale_count == 1
    assert result.rejected_invalid_coordinate_count == 1


def test_vehicle_parser_classifies_future_timestamps_separately():
    payload={"header":header(),"entity":[{"id":"future","vehicle":{
        "position":{"latitude":12.8,"longitude":77.6},"timestamp":"1700001000"}},
        {"id":"missing-coordinates","vehicle":{"timestamp":"1700000000"}}]}
    result=parse_vehicle_positions(payload,now=NOW)
    assert result.record_count==0
    assert result.rejected_future_timestamp_count==1
    assert result.rejected_malformed_count==1


def test_old_feed_header_is_stale_even_if_records_are_present():
    payload = {"header": header(1_699_999_900), "entity": []}
    result = parse_vehicle_positions(payload, now=NOW, max_feed_age_seconds=60)
    assert result.status == "stale"


def test_trip_update_returns_only_actual_timestamped_predictions():
    payload = {"header": header(), "entity": [{"id": "tu-bus-1", "tripUpdate": {
        "trip": {"tripId": "trip-1", "routeId": "route-1", "scheduleRelationship": "SCHEDULED"},
        "vehicle": {"id": "bus-1"},
        "timestamp": "1700000005",
        "stopTimeUpdate": [
            {"stopId": "stop-1", "stopSequence": 7,
             "arrival": {"time": "1700000300", "delay": 45}},
            {"stopId": "stop-2", "stopSequence": 8,
             "departure": {"time": "1700000400"}},
        ],
    }}]}
    result = parse_trip_updates(payload, now=NOW, local_route_ids={"route-1"},
                                local_trip_ids={"trip-1"}, local_stop_ids={"stop-1"})
    assert result.status == "available"
    assert result.record_count == 1
    prediction = result.records[0]
    assert prediction.predicted_arrival == datetime.fromtimestamp(1_700_000_300, timezone.utc)
    assert prediction.delay_seconds == 45
    assert prediction.local_route_id == "route-1"
    assert prediction.local_stop_id == "stop-1"
    assert result.rejected_invalid_count == 1
