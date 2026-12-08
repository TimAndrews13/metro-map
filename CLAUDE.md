# CLAUDE.md

Project instructions for the metro-map repository.

## What this is

A live map of the WMATA (DC) Metrorail and Metrobus systems. The project is
built in phases. **We are currently in Phase 1, rail only.**

## Current scope (Phase 1)

- Static rail GTFS ingest.
- Live rail vehicle positions and service alerts.
- Normalize WMATA data into our own models.
- Serve a local snapshot over HTTP.

Do **not** add any of the following unless the user explicitly asks:

- Bus data or bus feeds.
- Arrival predictions (deferred until vehicle positions and alerts work).
- Map rendering, basemaps, or front-end code.
- WebSocket/SSE streaming, deployment, or databases.

## Commands

```sh
uv sync                       # install project + dev dependencies
cp .env.example .env          # then add your WMATA key
uv run metro-map probe        # hit every rail endpoint once
uv run metro-map probe --dry-run
uv run metro-map fetch-static  # download the rail GTFS archive
uv run metro-map build-static  # write static GeoJSON/index artifacts
uv run metro-map refresh-static  # fetch+build+promote a new feed only if WMATA has one
uv run metro-map run           # refresh static, poll WMATA, serve GET /api/live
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

## Definition of done for Phase 1

`uv run metro-map run` polls WMATA, and `GET /api/live` returns current rail
vehicle positions plus alerts with a fixed station/line GeoJSON layer. A failed
upstream poll must keep the last good snapshot and mark it stale instead of
crashing.

## Static feed freshness

WMATA's rail GTFS feed covers only about ten days (`feed_info.txt`). `run`
refreshes it at startup and every 6 hours with a conditional GET (WMATA returns
304 when unchanged). A new feed is built in strict mode in a staging directory
and promoted only if the build succeeds; otherwise the previous feed keeps
serving. `/api/live` reports this in `static_status`, separately from the live
`stale` flag.
