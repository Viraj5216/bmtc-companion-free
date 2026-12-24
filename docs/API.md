# Frontend API contract

The Vite app uses the existing FastAPI service. Examples below show field shapes and are illustrative; returned journey and live-feed values come from the backend, not frontend fixtures.

Base URL: `http://127.0.0.1:8000` by default. Override with `VITE_API_URL` at build/dev time.

## `GET /agent/status`

Used to show whether Gemini chat is enabled.

```json
{"available":true,"model":"gemini-3.5-flash-lite","mode":"gemini_tool_agent","request_timeout_seconds":105.0,"reason":null}
```

## `GET /stops/search?q={text}`

Fuzzy-resolves one GTFS stop name. `q` is URL-encoded.

```json
{"stop":{"stop_id":"…","stop_name":"Roopena Agrahara","stop_lat":12.91,"stop_lon":77.62},"data_type":"static_gtfs"}
```

HTTP 409 contains `detail.matches` for ambiguous names; HTTP 404 indicates no match.

## `GET /stops/suggest?q={text}&limit={n}`

Lightweight autocomplete lookup over the local GTFS stop table. The frontend debounces requests and shows the returned names; route planning still resolves the selected text through the existing journey service.

```json
{"query":"roopena agraha","data_type":"static_gtfs","suggestions":[{"id":"…","name":"Roopena Agrahara","lat":12.91,"lon":77.62,"score":0.91}]}
```

## `POST /journeys`

Plans against the imported GTFS network and returns schedule options with live information only where the backend validates it.

Request:

```json
{"origin":"Huskur Gate","destination":"Central Silk Board","departure_at":"2026-12-17T07:00:00+05:30"}
```

Optional search controls are `max_transfers` (0–3, default 2),
`max_transfer_wait_minutes` (default 30; the service may use a 45-minute
fallback only if its preferred search found no journey), and `max_walk_m`
(300, 600, or 900; default 600). A walking transfer is based on straight-line
stop coordinates, uses `ceil(distance_m × 1.3 / 1.2)` seconds, and does not
verify sidewalks, crossings, or flyovers. At most one walk is used and its
total distance is capped at 1 km. The response labels the connection as a
straight-line estimate.

Optional `departure_at` is an ISO-8601 date/time. Naive values are interpreted
in Asia/Kolkata; values in the past are rejected. When supplied, the planner
uses it as the earliest departure time and performs a scheduled-only search:
current live positions and ETAs are not forecasts for that time. The response
includes `requested_departure_at` and `planning_time_basis` to make this clear.

Transfer journeys contain ordered `legs` and `transfer_details`. Each leg
retains its GTFS trip and ordered stop sequence. A transfer's `wait_seconds`
is the scheduled wait after its minimum-change and walking time; walk details
include stop names, straight-line distance, and walking time. `guidance` can
include next scheduled departure on the same connecting route, a last-bus
warning, and `arrives_tomorrow`. These are schedule-derived guidance, not live
predictions. The Ask AI tool repeats such numbers only when returned by this
journey service.

Results are ranked using validated live boarding/destination predictions
first, then the scheduled score (in-vehicle minutes + 1.5×wait minutes +
2×walk minutes + 10 minutes per change), with transfer-hub route count as a
tie-breaker. The service prefers fewer changes when scores are close and
returns at most five diverse journey options. Same-stop-group changes are
preferred to walking when other criteria are comparable. No walking feasibility
or transfer guarantee is implied.

The response's `candidate_limits` reports direct SQL truncation, the configured
round-search candidate cap, `round_candidate_truncated`, and whether the
display result list omitted options. A true truncation flag means additional
journeys may have been excluded; the result is not exhaustive. A small cap
protects request latency but can hide valid connections, so do not describe
the options as all available services.

Reclaim City live arrivals can anchor a live-first option only when their route ID and destination direction map to one complete ordered GTFS pattern. Reclaim vehicle positions are limited to 120 seconds of GPS age; exact trip identity is shown only when the feed trip ID, route, stop sequence, feed version, and position are consistent with the local timetable. Estimated first-leg running time comes from GTFS when the live feed does not provide a verified prediction. Onward legs use scheduled trips, and the connection is not guaranteed. Walking transfers retain the straight-line caveat. When route, direction, freshness, or pattern identity is ambiguous, the vehicle remains labelled unverified and no live itinerary is invented.
An optional `via_stop` on `POST /journeys` and the `plan_journey` tool requires
returned route sequences to pass that stop. If no verified itinerary does so,
the response reports `via_status: no_verified_journey_through_stop`.

Response shape:

```json
{"origin":"Huskur Gate","destination":"Central Silk Board","classification":"scheduled","candidate_limits":{"round_candidate_truncated":false,"returned_results_truncated":false},"options":[{"route_id":"…","route_name":"…","transfers":0,"origin":{"id":"…","name":"…"},"destination":{"id":"…","name":"…"},"stop_sequence":[{"id":"…","name":"…"}],"scheduled":{"departure_time":"14:16:57","arrival_time":"14:51:24","duration_seconds":2067,"arrives_tomorrow":false},"guidance":{"last_bus_of_day":false,"arrives_tomorrow":false},"classification":"scheduled","live":{"status":"not_requested","vehicles":[],"arrivals":[]}}]}
```

`classification`, `live.status`, and each option's `classification` are authoritative; a scheduled timetable time is never an ETA.

## `GET /live/arrivals?stop={text}`

Returns validated live arrival predictions where available. Otherwise the response may indicate unavailable live data and include separately labeled scheduled departures.

```json
{"stop":{"id":"…","name":"Central Silk Board"},"classification":"unavailable","arrivals":[],"upcoming_scheduled_departures":[],"error":"…"}
```

## `GET /live/near-stop?stop={text}&radius_m=600&include_passed=false`

Shows fresh vehicle-position records near any resolved GTFS stop group. It checks the requested radius and, if the feed reports no buses, performs one wider check at 1.2 km. `radius_widened` explains that second check. An empty list means no vehicle was reported by the feed; it does not mean that no buses are operating. `distance_to_stop_m` is straight-line GPS distance.

Records come from Reclaim City and carry GPS age, source IDs, coordinates, and any supplied trip/current-stop fields. Positions over 120 seconds old are excluded. Route or direction identity is shown only when exact mapped IDs and ordered GTFS sequence evidence support it; otherwise it remains unverified. `estimate_minutes_from_timetable` is a separate scheduled running-time estimate, never a live ETA. Already-passed vehicles are hidden unless `include_passed=true`.

Production configures Reclaim City as the live source through `LIVE_SOURCE_ORDER=reclaim_city`. `GET /live/health` reports source health observed by this process and makes no upstream request. Reclaim City supplies nearby vehicle positions and stop-level route arrivals; exact trip identity is only reported when its GTFS-Realtime trip, stop sequence, and version map validate against the local timetable. The community feed is not operated by BMTC and does not guarantee complete-fleet coverage. The application applies a process-wide request limit, cache/single-flight, and a five-minute circuit after HTTP 403/429.

## `POST /agent/chat`

Sends a user query and optional recent conversation history to the Gemini tool agent. Tool results and any journeys are returned as structured fields.

Request:

```json
{"message":"Plan a trip from Huskur Gate to Central Silk Board","history":[]}
```

Response shape:

```json
{"status":"ok","mode":"gemini_tool_agent","answer":"…","activities":[{"name":"Inspecting scheduled routes","status":"done","tool":"plan_journey"}],"tool_results":[{"tool":"plan_journey","result":{"status":"ok","data":{"journey_search":{"origin":"Huskur Gate","destination":"Central Silk Board","options":[]}}}}],"tool_calls":1,"journeys":[]}
```

When the agent is unavailable, the frontend falls back to the deterministic `/query` interface or `/journeys` endpoint; it never generates transit facts itself.

## `POST /stops/nearby`

Used only after the commuter explicitly requests browser location. Coordinates are not persisted by the backend.

Request: `{"latitude":12.91,"longitude":77.62,"radius_m":1500,"limit":8}`

Response: `{"data_type":"static_gtfs","distance_type":"straight_line_gps","radius_m":1500,"stops":[{"name":"…","distance_m":123}],"coordinates_persisted":false}`
