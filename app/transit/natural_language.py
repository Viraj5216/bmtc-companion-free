"""Deterministic intent parsing for common BMTC commuter questions."""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class TransitIntent:
    kind: str
    origin: str | None = None
    destination: str | None = None
    via_stop: str | None = None
    stop: str | None = None
    fastest: bool = False
    clarification: str | None = None
    unsupported_preference: str | None = None


def _clean(value: str) -> str:
    value = re.sub(r"\b(?:please|right now|today|for today)\b", " ", value, flags=re.IGNORECASE)
    return " ".join(value.strip(" \t\n?!.;,:").split())


def interpret_transit_query(text: str, *, previous_origin: str | None = None,
                            previous_destination: str | None = None) -> TransitIntent:
    """Parse a narrow, reliable language surface; never infer route results."""
    query = " ".join(text.split()).strip()
    if not query:
        return TransitIntent("clarify", clarification="Tell me a stop or an origin and destination.")
    fastest = bool(re.search(r"\b(fastest|quickest|shortest time|to reach fast|quickly)\b", query, re.IGNORECASE))
    unsupported_preference = None
    if re.search(r"\b(?:AC|air[ -]?conditioned|aircon)\b",query,re.I):
        unsupported_preference="ac"
    elif re.search(r"\b(?:cheapest|fare|price|how much|cost)\b",query,re.I):
        unsupported_preference="fare"

    route = re.search(r"\bfrom\s+(.+?)\s+to\s+(.+?)(?:[?.!]|$)", query, re.IGNORECASE)
    if not route:
        route = re.fullmatch(r"\s*(?:travel\s+)?(.+?)\s+to\s+(.+?)\s*[?.!]*\s*", query, re.IGNORECASE)
    if route:
        origin, destination = _clean(route.group(1)), _clean(route.group(2))
        destination = re.sub(r"\s+(?:to reach fast|quickly|as soon as possible)$", "", destination, flags=re.I)
        via_match=re.search(r"\s+(?:via|through)\s+(.+)$",destination,re.I)
        via_stop=_clean(via_match.group(1)) if via_match else None
        if via_match:
            destination=_clean(destination[:via_match.start()])
        if origin and destination:
            if origin.casefold() in {"here","near me","my location","current location","my stop"}:
                return TransitIntent("clarify",fastest=fastest,
                    clarification="I can’t determine your location automatically. Tell me a BMTC stop name to plan from.",
                    unsupported_preference=unsupported_preference)
            return TransitIntent("journey", origin, destination, via_stop=via_stop,fastest=fastest,
                                 unsupported_preference=unsupported_preference)

    via_followup=re.search(r"\b(?:via|through)\s+(.+?)[?.!]*$",query,re.I)
    if via_followup and previous_origin and previous_destination:
        return TransitIntent("journey",previous_origin,previous_destination,
            via_stop=_clean(via_followup.group(1)),fastest=fastest,
            unsupported_preference=unsupported_preference)

    if unsupported_preference:
        name="AC/non-AC bus type" if unsupported_preference=="ac" else "fares"
        return TransitIntent("unsupported",unsupported_preference=unsupported_preference,
            clarification=f"I can’t verify {name} from the available BMTC data. I can still show unfiltered timetable options if you give me both stops.")

    if re.search(r"\b(?:nearest|closest)\s+(?:BMTC\s+)?stop\b",query,re.I):
        return TransitIntent("clarify",clarification="I can’t determine your location automatically. Tell me an area or stop name, or enable location access in a future version.")

    if fastest:
        if previous_origin and previous_destination:
            return TransitIntent("journey", previous_origin, previous_destination, fastest=True)
        return TransitIntent("clarify", fastest=True,
            clarification="Which two stops should I compare? Enter an origin and destination first.")

    if re.search(r"\bmy\s+stop\b|\bmy\s+location\b", query, re.IGNORECASE):
        return TransitIntent("clarify", clarification="Which BMTC stop name should I check? I can’t determine your location automatically.")

    arrival = re.search(r"\b(?:arriv(?:e|es|ing|al)|come|coming|reach|reaching)\s+(?:at|to)\s+(.+?)(?:[?.!]|$)", query, re.IGNORECASE)
    if not arrival:
        arrival = re.search(r"\b(?:at|near)\s+(.+?)(?:[?.!]|$)", query, re.IGNORECASE)
    if arrival:
        stop = _clean(arrival.group(1))
        if stop:
            return TransitIntent("arrivals", stop=stop)

    if re.search(r"\b(from|to)\b", query, re.IGNORECASE):
        return TransitIntent("clarify", clarification="Please give both stops, for example: ‘from Huskur Gate to Silk Board’. ")
    return TransitIntent("clarify", clarification="Ask for a journey (‘from A to B’) or live arrivals (‘when will a bus come at A?’).")
