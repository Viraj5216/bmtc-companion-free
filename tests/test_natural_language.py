from app.transit.natural_language import interpret_transit_query
from app.transit.planner import NoSuchStop, Planner


def test_natural_language_journey_phrasings_are_deterministic():
    examples = [
        "I want to travel from Huskur Gate to Silk Board.",
        "Show buses from Electronic City to Majestic",
        "from Silk Board to Majestic",
    ]
    for query in examples:
        intent = interpret_transit_query(query)
        assert intent.kind == "journey"
        assert intent.origin and intent.destination
    assert interpret_transit_query(examples[1]).origin == "Electronic City"


def test_fast_arrival_phrase_is_not_part_of_the_stop_name():
    intent = interpret_transit_query("whihc bus can i take from silk baord to nhce to reach fast")
    assert intent.kind == "journey" and intent.fastest
    assert intent.origin == "silk baord" and intent.destination == "nhce"


def test_arrival_question_and_unknown_my_stop_ask_for_clarification():
    intent = interpret_transit_query("When will a bus come at Huskur Gate?")
    assert intent.kind == "arrivals" and intent.stop == "Huskur Gate"
    clarify = interpret_transit_query("Show me buses arriving at my stop")
    assert clarify.kind == "clarify"
    assert "location automatically" in clarify.clarification


def test_missing_location_never_resolves_here_or_nearest_stop_implicitly():
    for query in (
        "Is there a bus from here to Electronic City?",
        "What is the nearest BMTC stop?",
    ):
        intent=interpret_transit_query(query)
        assert intent.kind=="clarify"
        assert "location automatically" in (intent.clarification or "")


def test_unsupported_bus_type_and_fare_preferences_are_explicit():
    ac=interpret_transit_query("Find an AC bus")
    assert ac.kind=="unsupported" and ac.unsupported_preference=="ac"
    assert "can’t verify" in ac.clarification
    fare=interpret_transit_query("What is the cheapest fare?")
    assert fare.kind=="unsupported" and fare.unsupported_preference=="fare"


def test_ac_journey_keeps_route_request_but_marks_unverified_preference():
    intent=interpret_transit_query("Find an AC bus from Huskur Gate to Silk Board")
    assert intent.kind=="journey"
    assert intent.origin=="Huskur Gate" and intent.destination=="Silk Board"
    assert intent.unsupported_preference=="ac"


def test_fastest_followup_uses_previous_journey_or_requests_stops():
    assert interpret_transit_query("Which journey is fastest?").kind == "clarify"
    followup = interpret_transit_query("Which journey is fastest?", previous_origin="Huskur Gate",
                                       previous_destination="Silk Board")
    assert followup.kind == "journey" and followup.fastest
    assert followup.origin == "Huskur Gate" and followup.destination == "Silk Board"


def test_via_stop_is_understood_for_new_and_followup_journeys():
    direct=interpret_transit_query("I want to go from Huskur Gate to New Horizon College through Silk Board")
    assert direct.kind=="journey"
    assert direct.origin=="Huskur Gate" and direct.destination=="New Horizon College"
    assert direct.via_stop=="Silk Board"
    followup=interpret_transit_query("I want to go through Silk Board",previous_origin="Huskur Gate",
        previous_destination="New Horizon College")
    assert followup.kind=="journey" and followup.via_stop=="Silk Board"


def test_real_gtfs_stop_typo_resolution_and_invalid_location():
    planner = Planner("data/bmtc.sqlite")
    assert planner.resolve_stop("Huskur Gte").name == "Huskur Gate (Hosur Road)"
    assert planner.resolve_stop("Central Sil Board").name == "Central Silk Board"
    try:
        planner.resolve_stop("Nowhereville")
    except NoSuchStop:
        pass
    else:
        raise AssertionError("Unknown location should not resolve to a stop")
