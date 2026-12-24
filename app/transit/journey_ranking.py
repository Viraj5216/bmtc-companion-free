"""Journey card grouping and ranking over already verified candidates."""
from __future__ import annotations

from datetime import datetime
from typing import Any

ARRIVING_NOW_SECONDS = 60
MAX_NEXT_BUSES_PER_CARD = 3
LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS = 15 * 60

def option_journey_type(option: dict[str, Any]) -> str:
    """direct = destination stop group is on the pattern; ride_walk = alight, then walk; else transfer."""
    if int(option.get("transfers") or 0) > 0:
        return "transfer"
    return "ride_walk" if float(option.get("walking_distance_m") or 0) > 0 else "direct"

def _boarding_catchable(option: dict[str, Any]) -> bool:
    eta = (option.get("live_first_leg") or {}).get("boarding_eta_seconds")
    return eta is None or eta >= ARRIVING_NOW_SECONDS

def merge_live_options(options: list[dict[str, Any]], group_key) -> list[dict[str, Any]]:
    """One card per (first route, alight/interchange stop group, journey type, onward departure).

    ``options`` must already be ordered best-first. The representative is the first bus
    that can still be caught (falling back to the first bus); the other buses on the
    same plan are attached as ``live_first_leg["next_buses"]`` with their ETAs.
    """
    groups: dict[tuple, list[dict[str, Any]]] = {}
    for option in options:
        legs = option.get("legs") or [{}]
        first = legs[0]
        onward = ((legs[1].get("scheduled") or {}).get("departure_at")) if len(legs) > 1 else None
        stop_id = str((first.get("destination") or {}).get("id") or "")
        key = (first.get("route_id") or option.get("route_id"),
               group_key(stop_id) if stop_id else None, option_journey_type(option), onward)
        groups.setdefault(key, []).append(option)
    merged = []
    for members in groups.values():
        representative = next((item for item in members if _boarding_catchable(item)), members[0])
        others = [item for item in members if item is not representative and item.get("live_first_leg")]
        if representative.get("live_first_leg") and others:
            others.sort(key=lambda item: (item["live_first_leg"].get("boarding_eta_seconds")
                                          if item["live_first_leg"].get("boarding_eta_seconds") is not None
                                          else float("inf")))
            seen_identities = {
                str(representative["live_first_leg"].get("registration") or
                    representative["live_first_leg"].get("vehicle_id") or "").strip().upper()
            }
            next_buses = []
            for item in others:
                leg = item["live_first_leg"]
                identity = str(leg.get("registration") or leg.get("vehicle_id") or "").strip().upper()
                if identity and identity in seen_identities:
                    continue
                if identity:
                    seen_identities.add(identity)
                next_buses.append({
                    "vehicle_id": leg.get("vehicle_id"),
                    "registration": leg.get("registration"),
                    "boarding_eta_seconds": leg.get("boarding_eta_seconds")})
                if len(next_buses) >= MAX_NEXT_BUSES_PER_CARD:
                    break
            representative["live_first_leg"] = {**representative["live_first_leg"], "next_buses": [
                *next_buses]}
        merged.append(representative)
    return merged

def drop_pointless_transfers(options: list[dict[str, Any]], pool: list[dict[str, Any]], arrival_epoch) -> list[dict[str, Any]]:
    """Drop a transfer when a catchable option with fewer changes arrives no later."""
    kept = []
    for item in options:
        changes = int(item.get("transfers") or 0)
        if changes >= 1:
            arrival = arrival_epoch(item)
            if any(int(other.get("transfers") or 0) < changes and arrival_epoch(other) <= arrival
                   and _boarding_catchable(other) for other in pool if other is not item):
                continue
        kept.append(item)
    return kept

def pick_distinct_routes(options: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Best option per first route first; extra plans for a route only fill remaining slots."""
    chosen, seen = [], set()
    for item in options:
        route = ((item.get("legs") or [{}])[0].get("route_id")) or item.get("route_id")
        if route not in seen:
            seen.add(route)
            chosen.append(item)
        if len(chosen) >= limit:
            return chosen
    for item in options:
        if item not in chosen:
            chosen.append(item)
        if len(chosen) >= limit:
            break
    return chosen

def rank_live_options(live_continuations, base_results, group_key):
    returned_results=base_results
    live_candidates_truncated=False
    if live_continuations:
        def arrival_epoch(item):
            value=item.get("scheduled",{}).get("arrival_at")
            try: return datetime.fromisoformat(value).timestamp() if value else float("inf")
            except (TypeError,ValueError): return float("inf")
        route_fastest_arrival={}
        for item in live_continuations:
            route_key=(item.get("legs") or [{}])[0].get("route_id") or (item.get("live_first_leg") or {}).get("route_id")
            if route_key is not None:
                route_fastest_arrival[route_key]=min(route_fastest_arrival.get(route_key,float("inf")),
                    arrival_epoch(item))
        def live_journey_rank(item):
            arrival=arrival_epoch(item)
            eta=item.get("live_first_leg",{}).get("boarding_eta_seconds")
            total_wait=sum(int(detail.get("wait_seconds") or 0) for detail in item.get("transfer_details",[]))
            live_first=item.get("live_first_leg") or {}
            route_key=(item.get("legs") or [{}])[0].get("route_id") or live_first.get("route_id")
            journey_type=option_journey_type(item)
            type_priority={"direct":0,"ride_walk":1,"transfer":2}.get(journey_type,3)
            route_fastest=route_fastest_arrival.get(route_key,float("inf"))
            within_reasonable_arrival_window=arrival<=route_fastest+LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS
            prefer_progress=within_reasonable_arrival_window and journey_type=="transfer"
            return (0 if within_reasonable_arrival_window else 1,
                type_priority if within_reasonable_arrival_window else 0,
                -int(live_first.get("interchange_pattern_index") or 0) if prefer_progress else 0,
                arrival,item.get("transfers",0),total_wait,
                item.get("walking_distance_m",0),eta if eta is not None else float("inf"),
                item.get("route_name") or "")
        live_continuations.sort(key=live_journey_rank)
        best_direct=next((item for item in base_results if item.get("transfers")==0),None)
        selected=[]
        # One card per route and plan (other buses become "next buses"), no
        # transfer that a catchable option with fewer changes beats, then the
        # best option per route first so every live route has a card.
        for item in live_continuations:
            item["journey_type"]=option_journey_type(item)
        for item in base_results:
            item.setdefault("journey_type",option_journey_type(item))
        merged_live=merge_live_options(
            drop_pointless_transfers(live_continuations,live_continuations+base_results,arrival_epoch),
            group_key)
        # One preferred continuation per live first route. Otherwise an
        # earlier interchange on the same bus can reappear ahead of the
        # later, more useful one when the final cards are sorted.
        preferred_live={}
        for item in merged_live:
            first_route=(item.get("legs") or [{}])[0].get("route_id") or item.get("route_id")
            preferred_live.setdefault(first_route,item)
        merged_live=list(preferred_live.values())
        base_results=[item for item in base_results if not (
            item.get("transfers",0)>0 and
            (first_route:=(item.get("legs") or [{}])[0].get("route_id")) in preferred_live and
            arrival_epoch(preferred_live[first_route])<=arrival_epoch(item)+LIVE_TRANSFER_ARRIVAL_WINDOW_SECONDS)]
        selected=pick_distinct_routes(merged_live,4)
        # Direct scheduled services remain ahead of transfer options; when
        # a live direct bus exists, the live one wins among direct choices.
        scheduled_direct=next((item for item in base_results
            if item.get("transfers")==0),None)
        if selected and selected[0].get("transfers",0)>0 and scheduled_direct:
            selected.insert(0,scheduled_direct)
        if best_direct and best_direct not in selected:
            selected.append(best_direct)
        for item in base_results+merged_live:
            if len(selected)>=5:
                break
            if item not in selected:
                selected.append(item)
        live_candidates_truncated=len(base_results)+len(live_continuations)>len(selected)
        returned_results=selected[:5]
        fastest_arrival=min((arrival_epoch(item) for item in returned_results),default=float("inf"))
        def journey_rank(item):
            arrival=arrival_epoch(item)
            close_to_fastest=arrival<=fastest_arrival+600
            eta=item.get("live_first_leg",{}).get("boarding_eta_seconds")
            return ((0,item.get("transfers",0),arrival) if close_to_fastest else
                (1,arrival,item.get("transfers",0))) + (
                0 if item.get("classification")=="route_level_live" else 1,
                eta if eta is not None else float("inf"),item.get("route_name") or "")
        returned_results.sort(key=journey_rank)
    return returned_results, live_candidates_truncated


