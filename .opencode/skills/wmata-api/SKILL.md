---
name: WMATA Rail API
description: Reference for WMATA rail endpoints, GTFS-RT feeds, authentication, rate limits, field mappings, and Phase 1 conventions. Use when fetching, decoding, or normalizing WMATA rail data.
---

# WMATA Rail API

Use this skill whenever work touches WMATA data. Phase 1 is rail only: vehicle
positions and service alerts first; predictions and bus are deferred.

## Authentication

Every request needs the key in a header:

```
api_key: <WMATA_API_KEY>
```

- Keep the key server-side. Never log it, return it, or ship it to a browser.
- The key comes from <https://developer.wmata.com/products> after subscribing to
  the relevant products.
- The public `Guests` demo key is rate-limited and may rotate; do not build on it.

## Endpoints

Base URL: `https://api.wmata.com`

### Static rail GTFS

```
GET /gtfs/rail-gtfs-static.zip
```

Contains `agency.txt`, `routes.txt`, `trips.txt`, `stop_times.txt`, `stops.txt`,
`shapes.txt`, `calendar.txt`, `calendar_dates.txt`, `feed_info.txt`.

### Rail GTFS-Realtime (protobuf)

```
GET /gtfs/rail-gtfsrt-vehiclepositions.pb
GET /gtfs/rail-gtfsrt-tripupdates.pb
GET /gtfs/rail-gtfsrt-alerts.pb
```

### Legacy REST (JSON)

```
GET /Rail.svc/json/jStations
GET /Rail.svc/json/jLines
GET /Rail.svc/json/jStationInfo?StationCode=A01
GET /Rail.svc/json/jPath?FromStationCode=A01&ToStationCode=C01
GET /Rail.svc/json/jStationTimes?StationCode=A01
GET /StationPrediction.svc/json/GetPrediction/All
GET /Incidents.svc/json/Incidents
```

`/TrainPositions/TrainPositions?contentType=json` also exists and is what the
user's `fetch-wmata.py` scratch script calls. Prefer GTFS-RT vehicle positions
for the live map.

## Rate limits and polling

The free/default tier is roughly **10 requests/second and 50,000 requests/day**.
Confirm on the Products page before changing cadence.

Rail-only budget used by this project:

| Feed | Cadence | Calls/day |
| --- | --- | --- |
| `rail-gtfsrt-vehiclepositions.pb` | 15s | 5,760 |
| `rail-gtfsrt-tripupdates.pb` | 30s | 2,880 |
| `rail-gtfsrt-alerts.pb` | 60s | 1,440 |
| static + station list | daily | ~3 |

Total: ~10,000/day, well under the quota. Keep at least 100 ms between calls.

## Decoding GTFS-RT

```python
from google.transit import gtfs_realtime_pb2

feed = gtfs_realtime_pb2.FeedMessage()
feed.ParseFromString(raw_bytes)

for entity in feed.entity:
    if entity.HasField("vehicle"):
        v = entity.vehicle
        # v.trip.trip_id, v.trip.route_id, v.trip.direction_id
        # v.vehicle.id, v.vehicle.label
        # v.position.latitude, v.position.longitude,
        # v.position.bearing, v.position.speed
        # v.timestamp, v.occupancy_status
```

Feed header `feed.header.timestamp` is Unix seconds. Feed staleness is
`now - header.timestamp`; mark a snapshot stale when it exceeds ~90 seconds.

## Field mappings

| Domain model | Source | Fields |
| --- | --- | --- |
| `Station` / `Platform` | `stops.txt` or `/Rail.svc/json/jStations` | `Code`, `Name`, `Lat`, `Lon`, `LineCode1..4`, `StationTogether1`, `Address` |
| `RailLine` | `/Rail.svc/json/jLines` | `LineCode`, `DisplayName`, `StartStationCode`, `EndStationCode` |
| `Shape` | `shapes.txt` | `shape_id`, `shape_pt_lat`, `shape_pt_lon`, `shape_pt_sequence` |
| `VehiclePosition` | GTFS-RT vehicle positions | `vehicle.trip.*`, `vehicle.vehicle.id`, `position.*`, `timestamp`, `occupancy_status` |
| `ServiceAlert` | GTFS-RT alerts | `header_text`, `description_text`, `effect`, `severity_level`, `informed_entity` |
| `ArrivalPrediction` | GTFS-RT trip updates or `GetPrediction` | stop-time updates, or `Line`, `DestinationName`, `Min`, `Car`, `Group` |

## Gotchas

- **Platforms are not stations.** WMATA returns Metro Center as `A01` (Red) and
  `C01` (Blue/Orange/Silver), Gallery Place as `B01`/`F01`, Fort Totten as
  `B06`/`E06`. Merge via `StationTogether1/2` (or `parent_station`) so the map
  renders one node.
- **Line codes** are `RD`, `BL`, `YL`, `GR`, `OR`, `SV`.
- **Bus route variants** (`V7`, `V7c`, `V7v1`) collapse to a base route later;
  not relevant until bus work starts.
- **Time** is UTC internally; render `America/New_York`.
- **GTFS churn**: re-download static data daily and on feed-version change.
- **No upstream push**: "live" means we poll and fan out. The browser never
  calls WMATA directly.
- **Stale snapshots**: keep the last good payload and flag it; never blank the
  map on one failed poll.

## Repo commands

```sh
uv run metro-map probe --dry-run
uv run metro-map probe
uv run ruff check .
uv run mypy src
```

## Phase 1 guardrails

Do not add bus feeds, arrival predictions, map rendering, streaming, or a
database until the user asks. The current deliverable is a normalized rail
snapshot served from `/api/live`.
