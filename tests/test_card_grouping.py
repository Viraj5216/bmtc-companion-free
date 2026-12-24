"""Journey type labels, one card per route plan, and pointless-transfer removal.

Pure helpers only; no route, stop or place is special-cased.
"""
from app.transit.journey_service import (drop_pointless_transfers, merge_live_options,
                                         option_journey_type, pick_distinct_routes)


def group_key(stop_id: str) -> str:
    return stop_id.split("#")[0]          # platform ids "x#1" and "x#2" are one stop group


def option(route, alight, eta, arrival, *, transfers=0, walk=0, onward=None, bus="bus"):
    legs = [{"route_id": route, "destination": {"id": alight, "name": alight}}]
    if transfers:
        legs.append({"route_id": "onward", "scheduled": {"departure_at": onward}})
    return {"route_id": route, "transfers": transfers, "walking_distance_m": walk, "legs": legs,
            "scheduled": {"arrival_at": arrival}, "route_name": route,
            "live_first_leg": {"vehicle_id": bus, "boarding_eta_seconds": eta}}


def arrival_epoch(item):
    return float(item["scheduled"]["arrival_at"])


def test_journey_types_never_call_a_walk_direct():
    assert option_journey_type({"transfers": 0}) == "direct"
    assert option_journey_type({"transfers": 0, "walking_distance_m": 0}) == "direct"
    assert option_journey_type({"transfers": 0, "walking_distance_m": 290}) == "ride_walk"
    assert option_journey_type({"transfers": 1, "walking_distance_m": 290}) == "transfer"


def test_three_buses_on_one_route_become_one_card_with_next_buses():
    cards = merge_live_options([option("R1", "stop#1", 90, 1000, bus="a"),
                                option("R1", "stop#2", 90, 1001, bus="b"),   # same stop group
                                option("R1", "stop#1", 300, 1004, bus="c")], group_key)
    assert len(cards) == 1
    assert cards[0]["live_first_leg"]["vehicle_id"] == "a"
    assert [b["vehicle_id"] for b in cards[0]["live_first_leg"]["next_buses"]] == ["b", "c"]


def test_same_registration_is_listed_only_once_in_a_route_plan_card():
    first = option("R1", "stop", 60, 1000, bus="feed-a")
    duplicate = option("R1", "stop", 120, 1001, bus="feed-b")
    other = option("R1", "stop", 180, 1002, bus="feed-c")
    first["live_first_leg"]["registration"] = "KA01AA0001"
    duplicate["live_first_leg"]["registration"] = "KA01AA0001"
    other["live_first_leg"]["registration"] = "KA01AA0002"

    cards = merge_live_options([first, duplicate, other], group_key)

    registrations = [cards[0]["live_first_leg"]["registration"],
        *(item["registration"] for item in cards[0]["live_first_leg"]["next_buses"])]
    assert registrations == ["KA01AA0001", "KA01AA0002"]


def test_a_bus_arriving_now_is_not_the_card_when_a_catchable_one_exists():
    cards = merge_live_options([option("R1", "s", 0, 1000, bus="gone"),
                                option("R1", "s", 240, 1004, bus="next")], group_key)
    assert cards[0]["live_first_leg"]["vehicle_id"] == "next"
    cards = merge_live_options([option("R2", "s", 0, 1000, bus="only")], group_key)
    assert cards[0]["live_first_leg"]["vehicle_id"] == "only"   # still shown when nothing else exists


def test_different_stops_types_or_onward_buses_stay_separate_cards():
    cards = merge_live_options([option("R1", "s", 60, 1000, walk=300),
                                option("R1", "s", 60, 1010, walk=0),
                                option("R1", "t", 60, 1020, transfers=1, onward="19:00"),
                                option("R1", "t", 60, 1030, transfers=1, onward="19:30")], group_key)
    assert len(cards) == 4


def test_transfer_that_a_catchable_option_with_fewer_changes_beats_is_dropped():
    direct = option("D", "x", 240, 1000)
    pointless = option("T", "e", 120, 1005, transfers=1, onward="19:00")
    useful = option("U", "e", 120, 995, transfers=1, onward="19:00")
    kept = drop_pointless_transfers([pointless, useful], [direct, pointless, useful], arrival_epoch)
    assert kept == [useful]                                    # later than the direct bus -> dropped
    uncatchable = option("D", "x", 10, 1000)
    assert drop_pointless_transfers([pointless], [uncatchable, pointless], arrival_epoch) == [pointless]


def test_every_route_gets_a_card_before_a_second_plan_for_one_route():
    options = [option("A", "s1", 60, 100), option("A", "s2", 60, 101, walk=200),
               option("B", "s3", 60, 105), option("C", "s4", 60, 110)]
    chosen = pick_distinct_routes(options, 3)
    assert [o["route_id"] for o in chosen] == ["A", "B", "C"]
    assert [o["route_id"] for o in pick_distinct_routes(options, 4)] == ["A", "B", "C", "A"]
