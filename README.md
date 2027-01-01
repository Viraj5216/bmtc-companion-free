<div align="center">

# BMTC Companion

<p>
  <img src="frontend/web/public/images/bmtc-fleet-lineup.webp" alt="AI-generated illustrative lineup of BMTC-style buses in Bengaluru" width="100%">
</p>

<p><em>Illustrative fleet artwork; not a verified BMTC fleet inventory.</em></p>

### Plan a BMTC ride across Bengaluru

**Compare routes, check live arrivals and ask about your journey.**

[Hosted app](https://bmtc-companion-free.onrender.com/) · [Local setup](#run-locally) · [Screenshots](#screenshots)

</div>

## About

BMTC Companion brings Bengaluru bus schedules, live stop arrivals and journey planning into one app. Search between stops to compare direct and transfer options, check the direction of an approaching bus, or ask the assistant a question in everyday language.

The web app uses React and TypeScript. A FastAPI backend searches the GTFS timetable in SQLite and combines it with Reclaim City live data. Gemini can explain the results through the same journey tools.

> This is an independent project. It is not operated by or affiliated with BMTC.

## Screenshots

### Live buses

See upcoming arrivals, the reported direction and how a route could reach your selected destination.

![Live buses showing route directions, arrival estimates and journey types](docs/screenshots/live-buses.png)

### Journey Planner

Compare direct and transfer options, boarding estimates, destination arrival estimates and bus plates.

![Journey Planner showing live route cards from Huskur Gate to Central Silk Board](docs/screenshots/journey-planner.png)

### Ask BMTC AI

Ask about journeys in everyday language, including future departures and flyover services.

![Ask BMTC AI answering a journey question and a follow-up about flyover buses](docs/screenshots/ask-bmtc-ai.png)

## What you can do

- **Live buses:** see route arrivals and fresh GPS positions reported near a selected stop. The live board refreshes while open.
- **Journey planning:** find direct journeys and timetable-based transfers, including ordered stops and estimated interchange details.
- **Ask BMTC AI:** ask about a journey or stop in natural language. The assistant uses the same read-only journey and live-data tools as the planner. Gemini is optional; deterministic planning remains available without it.
- **Find nearby stops:** optionally share a one-time location fix and choose a nearby GTFS stop. Coordinates are not saved.
- **English and Kannada:** switch the commuter interface language.

## Example questions

```text
When does the next bus from Huskur Gate to Central Silk Board leave?
Is there a direct bus from Jayanagar to Whitefield?
Are there any flyover buses from Huskur Gate to Silk Board at 8 am?
What is the fastest way from Banashankari to Hebbal?
```

The planner also works through the stop search form. The interface supports English and Kannada.

## How to read the results

- **Live** means the feed provided information that passed the app's freshness and matching checks. A route-level match does not identify the exact bus trip.
- **Scheduled** means the time comes from the timetable. It is not a live arrival prediction.
- Transfer legs are timetable estimates unless the live feed independently verifies them. A transfer is never guaranteed.
- An empty live list means the feed reported no matching bus at that check. It does not prove that no bus is operating.

The planner keeps route and stop identity checks explicit. If direction, trip identity, freshness, or ETA units cannot be established, the app labels that uncertainty instead of presenting it as verified.

## How it works

```mermaid
flowchart LR
    Rider[Commuter] --> Web[React web app]
    Web --> API[FastAPI journey service]
    API --> GTFS[(GTFS SQLite timetable)]
    API --> Live[Reclaim City live feed]
    API --> Gemini[Optional Gemini assistant]
    Gemini --> API
```

The deterministic backend owns stop resolution, route search, transfer feasibility, and result ranking. Gemini can interpret a question and explain the tool results; it does not create routes or live predictions.

## Data and limitations

- **Timetables:** the app uses the attributed GTFS database from [Vonter's BMTC GTFS project](https://github.com/Vonter/bmtc-gtfs). The compressed, checksummed database snapshot is in [data/snapshot](data/snapshot/); its attribution and license notes are in [data/ATTRIBUTION.md](data/ATTRIBUTION.md).
- **Live information:** the app uses Reclaim City's community-published Bengaluru BMTC feeds. This is an independent source, not an official BMTC live API. The local route-ID crosswalk is [data/mappings/reclaim_city_ids.json](data/mappings/reclaim_city_ids.json).
- GPS positions older than 120 seconds are excluded from fresh-position results. Live coverage can be incomplete, and feed records may not include a GTFS trip ID or a documented ETA unit.
- The GTFS publisher warns that timetable and stop data can be inaccurate and that some operating routes may be missing. See the source attribution before redistributing the database.
- Fare and vehicle-class information are not reliably available, so the app does not promise fare or AC-status answers.

## Run locally

Requirements: Python 3.13 and Node.js 22.

From the repository root, reconstruct and verify the local timetable database:

```sh
cat data/snapshot/*.gzpart | gzip -dc > data/bmtc.sqlite
shasum -a 256 -c data/snapshot/sha256.txt
```

Install the backend and frontend dependencies:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cd frontend/web
npm ci
```

Start the backend in **Terminal 1**, from the repository root:

```sh
.venv/bin/python -m uvicorn app.main:app --reload --port 8000
```

Start the frontend in **Terminal 2**:

```sh
cd frontend/web
VITE_API_URL=http://127.0.0.1:8000 npm run dev -- --host 127.0.0.1
```

Open [http://127.0.0.1:5173](http://127.0.0.1:5173). The API and interactive API docs are at [http://127.0.0.1:8000](http://127.0.0.1:8000) and [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs).

To run without live feed requests, start the backend with `BMTC_LIVE_ENABLED=false`.

### Optional: enable Gemini

Set `GEMINI_API_KEY` in a project-root `.env` file for local use, or in the hosting provider's secret settings for deployment. Never commit the key or put it in frontend variables. Without a configured key, the app keeps its deterministic journey and scheduled fallback.

On Render, add the key under the service's **Environment** settings. The service reports its agent configuration at `/agent/status`.

## Deploy

The repository includes a Render Blueprint and a multi-stage Dockerfile. The Docker build installs the dependencies, builds the React app, restores the checksummed timetable snapshot, and serves the app and API from one service.

Pushes to `main` deploy automatically when Auto Deploy is enabled. The free Render service may sleep when idle, so its first request after sleeping can take longer to respond. Set `GEMINI_API_KEY` in Render's environment settings if you want Gemini enabled; do not add it to the repository.

## Checks

Run the backend tests:

```sh
.venv/bin/python -m pytest -q
```

Run the frontend checks from `frontend/web`:

```sh
npm run lint
npm run build
```

## Project map

| Path | Purpose |
| --- | --- |
| `app/` | FastAPI endpoints, deterministic planner, live-feed integration, and optional Gemini tools |
| `frontend/web/` | React, TypeScript, and Vite commuter interface |
| `data/snapshot/` | Compressed timetable snapshot used by the local setup and Docker build |
| `data/mappings/` | Auditable Reclaim City to GTFS identifier mapping |
| `docs/API.md` | API request and response guide |
| `scripts/` | GTFS import, validation, and planning utilities |
| `tests/` | Backend and integration regression tests |

## Credits

BMTC route and timetable data is compiled and published by Vonter; see [data/ATTRIBUTION.md](data/ATTRIBUTION.md) for the required notice. Live data is published by Reclaim City. Fleet and hero image credits are listed in [frontend/web/public/CREDITS.md](frontend/web/public/CREDITS.md).

## License

The original application code and project documentation are available under the [MIT License](LICENSE). You can use, modify and redistribute them with the license notice included.

The MIT License does not cover third party datasets, photos or other assets. The GTFS database is published under [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/). See [data attribution](data/ATTRIBUTION.md) and [image credits](frontend/web/public/CREDITS.md) for source terms and images whose licenses remain unconfirmed.
