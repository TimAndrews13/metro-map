# CLAUDE.md

Project instructions for the metro-map repository.

## What this is

A live map of the WMATA (DC) Metrorail and Metrobus systems. The project is
built in phases. **We are currently in Phase 2: the live rail map. Still rail only.**

## Current scope

Phase 1 (done): static rail GTFS ingest, live rail vehicle positions and service
alerts, normalization into our own models, and a local HTTP API.

Phase 2 (current): a browser map of the rail system served by the same app.

- One page in `src/metro_map/web/` (vanilla ES modules, no build step), using
  MapLibre GL JS from unpkg at a pinned exact version and OpenFreeMap street
  tiles (no key).
- Lines and stations styled after WMATA's printed system map: lines side by
  side on shared track, bullseye transfer stations, lettered terminal badges.
  Do not copy WMATA branding (logo or wordmark).
- The browser calls only this server's `/api/*`, never WMATA.
- Arrival predictions, styled like the station platform signs: hovering a
  station shows its next trains per track (clicking pins the sign); clicking a
  train shows its next three stops.

Do **not** add any of the following unless the user explicitly asks:

- Bus data or bus feeds.
- WebSocket/SSE streaming, deployment, or databases.
- A front-end build toolchain (Node, bundlers, frameworks).

## Commands

```sh
uv sync                       # install project + dev dependencies
cp .env.example .env          # then add your WMATA key
uv run metro-map probe        # hit every rail endpoint once
uv run metro-map probe --dry-run
uv run metro-map fetch-static  # download the rail GTFS archive
uv run metro-map build-static  # write static GeoJSON/index artifacts
uv run metro-map refresh-static  # fetch+build+promote a new feed only if WMATA has one
uv run metro-map run           # refresh static, poll WMATA, serve the map at http://127.0.0.1:8000
uv run ruff check .
uv run ruff format --check .
uv run mypy src
uv run pytest
```

`uv` manages `.venv`. If you need a dependency that is not declared, add it to
`pyproject.toml` rather than installing it ad hoc.

## Secrets

- `WMATA_API_KEY` lives in `.env` (gitignored). Never print it, log it, commit
  it, or send it to a browser.
- The WMATA API expects the key in the `api_key` request header.
- Do not use the public `Guests` demo key for anything but a one-off smoke test.
- Redact request headers from any diagnostic output.

## Conventions

- Python 3.11+, `src/` layout, type hints everywhere, Pydantic v2 models.
- Use `httpx` for HTTP; `requests` appears only in the user's scratch script.
- Store timestamps in UTC; convert to `America/New_York` only for display.
- GeoJSON coordinates are `(lon, lat)`.
- One physical rail station per node. Merge WMATA's per-platform records
  (`StationTogether1/2`) before exposing stations.
- Prefer small, focused modules under `src/metro_map/`.

## Data layout

- `data/` — downloaded archives and generated artifacts (gitignored).
- `fixtures/` — captured raw responses for offline tests (gitignored).
- Never commit `.zip`, `.pb`, or real API responses.

## HTTP API

- `GET /api/static`: stations, lines, corridors (GeoJSON), routes and platforms
  lookups, and `static_status`. Fetch once; re-fetch when
  `static_status.archive_sha256` changes.
- `GET /api/live`: vehicles, alerts, freshness (`stale`, `vehicle_status`,
  `alert_status`) and `static_status`. Polled every 15 s by the page.
- `GET /api/stations/{station_id}/board`: the station's platform signs, one
  per track per level (Metro Center has four), from WMATA's `GetPrediction`
  sign feed: line, cars, destination, minutes or `ARR`/`BRD`.
- `GET /api/trains/{vehicle_id}/next`: a train's destination and next three
  stops, from GTFS-RT trip updates (the only feed tied to a train).
- `GET /`: the map page.

`run` polls vehicles every 15 s, the sign feed every 20 s, trip updates every
30 s and alerts every 60 s (about 14,400 WMATA calls a day, well under the
50,000 limit). Sign or trip-update failures show in `prediction_status` and
`trip_update_status` on `/api/live`; they do not set the live `stale` flag.
Trip updates keep stops a train has already passed, so next stops are trimmed
by the vehicle's stop sequence (or by time when it has none).

Corridors (`rail-corridors.geojson`) split the canonical shapes into
station-to-station segments, one feature per route, with a `slot` for drawing
shared track side by side. Segments are drawn in the direction-0 travel
direction, so offsets keep each line on the same side along a corridor. A
station `is_transfer` where lines meet or split, not merely where several lines
pass through.

## Definition of done

Phase 1 (met): `uv run metro-map run` polls WMATA and serves current rail
vehicle positions and alerts, with fixed station/line layers. A failed upstream
poll keeps the last good snapshot and marks it stale instead of crashing.

Phase 2: http://127.0.0.1:8000 shows the six lines (side by side on shared
track) and all stations on a street map, with live trains that update every
15 s, a status bar (update time in New York time, stale and schedule warnings),
an alerts panel, a legend, station signs on hover and train next stops on
click. If the server stops, the page keeps the last
data and says the connection was lost.

## Static feed freshness

WMATA's rail GTFS feed covers only about ten days (`feed_info.txt`). `run`
refreshes it at startup and every 6 hours with a conditional GET (WMATA returns
304 when unchanged). A new feed is built in strict mode in a staging directory
and promoted only if the build succeeds; otherwise the previous feed keeps
serving. A build from older code that lacks an artifact the current code serves
is rebuilt even when WMATA reports no change. `/api/live` and `/api/static`
report all this in `static_status`, separately from the live `stale` flag.
