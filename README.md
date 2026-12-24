# BMTC AI data layer

Offline-first, deterministic BMTC route and schedule data layer. It imports a local GTFS feed into SQLite and never substitutes scheduled records for live arrivals.

## Imported feed

Downloaded 2026-12-09 from the publisher's [GTFS ZIP](https://raw.githubusercontent.com/Vonter/bmtc-gtfs/main/gtfs/bmtc.zip). `feed_info.txt` identifies version/start date `20261204` and end date `20271204`. Source files include `routes.txt`, `stops.txt` (coordinates), `trips.txt`, `stop_times.txt`, `shapes.txt` (route geometry), `calendar.txt`, fares, translations, attributions and feed info.

The import produced 5,005 routes, 10,171 stops, 67,343 trips, 2,126,568 stop-time rows and 4,247,587 shape points. All 5,005 imported route IDs have trips with at least two ordered stops. No missing stop coordinates, stop times, or trip stop-time sets were found; there are no foreign-key violations. One trip repeats a stop ID; 18 short route names appear more than once, so use route IDs and ordered stops to distinguish services.

This is **not a complete current BMTC network guarantee**. The GTFS publisher says the source app has inaccurate stop/timetable data and excludes routes without functional live tracking; a missing route may still operate. The feed has no `calendar_dates.txt`, so service exceptions are not represented. The publisher's feed license, required attribution and share-alike notice are documented in [data/ATTRIBUTION.md](data/ATTRIBUTION.md).

## Journey checks on imported records

Run `python scripts/validate_journeys.py` for reproducible output. All four requested pairs have direct, direction-valid scheduled trips in this feed:

| Origin → destination | Direct route IDs returned | Example route and ordered sequence |
|---|---:|---|
| Huskur Gate → Silk Board | 34 | 353 CSB-RJP: Huskur Gate → Veerasandra → Electronic City → … → Central Silk Board |
| Electronic City → Majestic | 58 | 346-E KBS-MLS: Electronic City → Konappana Agarhara → … → Kempegowda Bus Station (Majestic/KBS) |
| Silk Board → Majestic | 2 | 348-F: Central Silk Board → Madivala → … → Kempegowda Bus Station (Majestic/KBS) |
| Huskur Gate → Electronic City | 151 | 328-H: Huskur Gate → Veerasandra → Electronic City |

These are scheduled feed results, not current departures or live vehicles. Each direct match checks that the boarding stop occurs before the destination in a trip's stop sequence. When there is no direct match, transfer candidates require the same GTFS stop ID and scheduled arrival before the second service's departure on today's active calendar; this is a timetable feasibility check, not a guarantee of real-world punctuality or walking connection. None of the four example pairs needed a transfer because direct options were present.

## Live data source

Production live lookups use Reclaim City's public Bengaluru BMTC data: stop departures, vehicle positions, and GTFS-Realtime trip updates. Vehicle positions older than 120 seconds are discarded. Route and trip identity is only used when the Reclaim static-feed ID map and ordered GTFS sequence validate it; unknown routes or directions remain labelled unverified. Timetable continuations remain scheduled estimates, not live predictions. The upstream feed is community-maintained and does not guarantee complete fleet coverage.

## Run the commuter application (macOS)

The commuter interface is the responsive React/Vite app in `frontend/web`. For a fresh setup, from the project root:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
(cd frontend/web && npm ci)
```

Start the API in one terminal from the project root:

```sh
.venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

Start the web app in a second terminal:

```sh
cd frontend/web
VITE_API_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173`. The browser app uses the same FastAPI journey service and SQLite database as the existing application. For another frontend origin, set `BMTC_CORS_ORIGINS` to a comma-separated allowlist before starting FastAPI. The default allows the local Vite development and preview ports only.

To force scheduled-only behavior, start the API with:

```sh
BMTC_LIVE_ENABLED=false .venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

### Enable the Gemini transit agent

Copy `.env.example` to `.env` and add a Gemini API key from Google AI Studio. The API loads `.env` from the project root before initializing settings, independent of the shell's current directory. Existing process environment variables take precedence, which preserves Docker/Compose configuration. Do not place the key in frontend configuration or commit `.env`.

```sh
cp .env.example .env
.venv/bin/python -m uvicorn app.main:app --reload
```

The initial model is `gemini-3.5-flash-lite`, currently listed by Google as a stable model with native function calling support. The project uses Google's maintained `google-genai` SDK (`>=3.9,<4`) and its Interactions API. Model name, 20-second default timeout, four tool-call rounds, and 700-token output limit are configurable with `GEMINI_MODEL`, `GEMINI_TIMEOUT_SECONDS`, `GEMINI_MAX_TOOL_ROUNDS`, and `GEMINI_MAX_RESPONSE_TOKENS`. `/agent/chat` is limited to 12 requests per minute per client IP (per API process). The agent sends recent conversation turns statelessly (`store=false`), validates a maximum of 12 prior turns, and can execute only its six declared, read-only transit tools. Google account quota, billing and data terms apply; configure account limits before a public pilot.

Google model and function-calling references: [Gemini 3.5 Flash-Lite](https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite), [function calling](https://ai.google.dev/gemini-api/docs/function-calling), [official Python SDK](https://github.com/googleapis/python-genai).

### Deployment

`render.yaml` and `deploy/Dockerfile` define the hosted deployment. The Docker image builds the React app and serves it with FastAPI from one origin. Configure `GEMINI_API_KEY` in the hosting provider's secret settings; the database and Reclaim City mapping are built into the image from the attributed GTFS source archive.

API: `/health`, `/stops/search?q=...`, `POST /journeys`, `POST /query`, `POST /journeys/ask`, `POST /journeys/scheduled`, `/live/arrivals?stop=...`, and `/live/routes/{local_route_id}/vehicles`. CLI: `python scripts/plan.py "Huskur Gate" "Silk Board"`; add `--scheduled-only`, use `--ask "from Huskur Gate to Silk Board"`, `--arrivals-at "Huskur Gate"`, or `--vehicles-on BMTC:76cc672bf8bc`. Journey validation: `python scripts/validate_journeys.py`. Tests: `python -m pytest -q`.

## Remaining limits

- Natural-language handling intentionally covers a narrow set of journey and arrival phrases. Unsupported phrasing asks for clarification; it does not infer routes or use an LLM.
- Targeted route mappings are journey-specific; network-wide route coverage remains unverified.
- Public status in reverse-engineered docs is not an official permission, rate-limit policy or service guarantee. Live use should remain minimal until BMTC/Chalo provides usage terms and support guidance.
- Scheduled data can be inaccurate and is incomplete by the publisher's own caveat; show source and scheduled/live classification to users.

## Phase 12: Gemini-powered BMTC Companion

The React chat calls `POST /agent/chat`. One Gemini agent receives a bounded recent history and can call only `search_stops`, `plan_journey`, `get_route_details`, `get_live_arrivals`, `get_live_vehicles`, and `compare_journeys`. Each call has strict Pydantic arguments and a common validated output envelope. Unknown tools are rejected; SQL, shell, arbitrary filesystem and arbitrary network actions are not available. Agent requests are stateless at Gemini (`store=false`); conversation history remains in the browser session.

The optional **Use my current location** control requests a one-time browser location only after the commuter presses it. Nearby stops come from the local GTFS database and show straight-line GPS distance, not walking distance. Coordinates are sent once in the POST body to `/stops/nearby`, are not stored in the database, and are not stored in the database. Permission denial, timeout, unsupported browser, and unavailable location all leave manual stop entry available. Selecting a nearby stop lets the commuter plan from it.

The browser agent request timeout is read from `/agent/status` and covers the maximum configured Gemini tool cycle (one request per tool round plus a final response), with a small transport margin. If Gemini still fails, the UI uses the deterministic planner and labels the returned timetable as scheduled.

The tools reuse the existing `JourneyService`, planner, SQLite data and Reclaim City ID registry. Live vehicle lookups require a verified route and a named journey direction, then reuse the current-stop-sequence guard. Earliest comparisons prioritize verified live boarding predictions and otherwise use upcoming scheduled departure times for the next seven service dates in Asia/Kolkata, respecting `service_calendar` and excluding already-passed departures. General stop-arrival questions show verified live predictions when available and separately list upcoming scheduled arrivals/departures at that stop when live data is missing. The feed lacks `calendar_dates.txt`; service exceptions are not modeled. Cheapest and AC filters are returned as unsupported because reliable fare and vehicle-classification fields are absent. GTFS stop-order maps show stop points only; they do not depict a verified road path. Flyover use and walking routes remain unverified.

Gemini errors, missing keys and timeouts return an explicit unavailable result. The UI then tries the existing deterministic `/query` endpoint for the limited phrases it supports. It does not fabricate a Gemini answer. Production stop arrivals and nearby-bus lookups use the Reclaim City feed and its mapped GTFS identifiers. The deterministic planner continues to provide scheduled fallback when live data is unavailable. The feed does not guarantee complete fleet coverage.

The backend health response exposes only whether the agent is configured and the model name; it never returns the API key. Keep provider credentials in the backend environment. The frontend can still use deterministic functionality without the model dependency being configured.

## Phase 9: live-aware journey service

`app/transit/journey_service.py` keeps the deterministic SQLite planner and uses Reclaim City for live stop arrivals and nearby GPS positions. Exact compatible IDs and complete ordered GTFS sequences are required before route or trip identity is treated as verified. Unknown route or direction information stays unverified.

Near-stop lookup works for resolved GTFS stop groups at any stop: it checks a default 600 m radius and widens once to 1.2 km when empty. It shows source, GPS age, straight-line distance, and direction status; direction is marked approaching only after progress along an ordered GTFS sequence is observed across samples. A feed ETA is kept in its original units. A timetable running-time estimate is separately named and never presented as a live ETA. Journey results can anchor the first leg to relevant fresh route-level live information; later transfer legs remain scheduled. Every option falls back to scheduled GTFS when live data is missing or stale. The feed does not provide an official all-buses coverage guarantee, and transfers do not imply real-world punctuality or verified walking connectivity.

`LIVE_SOURCE_ORDER=reclaim_city` is the production source order. Reclaim City is enabled in the example environment. Requests use a process-wide rate limit, keyed cache/single-flight, and exponential error backoff; HTTP 403/429 opens a five-minute circuit. These are client safeguards, not upstream permission or service guarantees. The community feed is not operated by BMTC.

The three feed reads run sequentially with a configurable per-request timeout: `BMTC_LIVE_HTTP_TIMEOUT_SECONDS` defaults to 5 seconds (bounded to 1–10), keeping their combined worst case below the React journey request timeout. One-transfer endpoint scans use `BMTC_ONE_TRANSFER_ENDPOINT_CAP` (default 1800, bounded to 1–100000); if the initial scan finds no valid result, the planner makes one wider scan up to 100000. Multi-transfer planning uses the round-based GTFS planner and reports when its search time budget is reached; results are marked partial instead of being presented as exhaustive.

## Phase 10: real-feed validation

`scripts/phase10_live_validation.py` performs one bounded validation cycle (status, VehiclePositions, TripUpdates), exercises the actual FastAPI endpoints against that captured snapshot without refetching, and writes a redacted report to `data/reports/phase10_live_validation.json`. The Dec 10, 2026 run received HTTP 200 from all three public feeds with `ok=true`; the feed header was about 25–40 seconds old at retrieval. Three of four sample journeys had direction and stop-sequence verified live matches; Silk Board → Majestic correctly remained scheduled-only. The run's observed route and bus data is saved with UTC/IST timestamps; vehicle registrations are redacted. Later code hardening checks the vehicle's numeric `current_stop_sequence` against GTFS and links predictions to positions by vehicle/trip identity. That final stricter path is unit/API tested, while the report clearly marks that no second live feed request was made after the hardening.
