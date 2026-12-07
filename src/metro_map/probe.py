"""Validate WMATA access by exercising every rail endpoint once."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from google.transit import gtfs_realtime_pb2

from metro_map.config import (
    RAIL_ALERTS_PATH,
    RAIL_VEHICLE_POSITIONS_PATH,
    get_api_key,
)
from metro_map.wmata.client import WmataClient

ProbeKind = Literal["json", "protobuf", "zip"]


@dataclass(frozen=True)
class Endpoint:
    """One WMATA endpoint the probe knows how to exercise."""

    name: str
    path: str
    kind: ProbeKind
    description: str


ENDPOINTS: tuple[Endpoint, ...] = (
    Endpoint("rail.stations", "/Rail.svc/json/jStations", "json", "Station list"),
    Endpoint("rail.lines", "/Rail.svc/json/jLines", "json", "Line definitions"),
    Endpoint(
        "rail.predictions",
        "/StationPrediction.svc/json/GetPrediction/All",
        "json",
        "Next-train predictions",
    ),
    Endpoint("rail.incidents", "/Incidents.svc/json/Incidents", "json", "Rail incidents"),
    Endpoint(
        "rt.rail.vehicles",
        RAIL_VEHICLE_POSITIONS_PATH,
        "protobuf",
        "Rail vehicle positions",
    ),
    Endpoint(
        "rt.rail.tripupdates",
        "/gtfs/rail-gtfsrt-tripupdates.pb",
        "protobuf",
        "Rail trip updates",
    ),
    Endpoint("rt.rail.alerts", RAIL_ALERTS_PATH, "protobuf", "Rail alerts"),
    Endpoint("static.rail", "/gtfs/rail-gtfs-static.zip", "zip", "Rail GTFS archive"),
)


@dataclass
class ProbeResult:
    name: str
    status: int | None
    latency_ms: int | None
    ok: bool
    detail: str


def _elapsed_ms(started: float) -> int:
    return round((time.perf_counter() - started) * 1000)


def _summarize_json(payload: Any) -> str:
    if isinstance(payload, dict):
        parts: list[str] = []
        for key, value in payload.items():
            parts.append(f"{key}[{len(value)}]" if isinstance(value, list) else key)
        return ", ".join(parts) if parts else "object"
    if isinstance(payload, list):
        return f"array[{len(payload)}]"
    return type(payload).__name__


def _summarize_protobuf(data: bytes) -> str:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.ParseFromString(data)

    counts = {"vehicle": 0, "trip_update": 0, "alert": 0}
    for entity in feed.entity:
        if entity.HasField("vehicle"):
            counts["vehicle"] += 1
        if entity.HasField("trip_update"):
            counts["trip_update"] += 1
        if entity.HasField("alert"):
            counts["alert"] += 1

    populated = ", ".join(f"{name}={count}" for name, count in counts.items() if count)
    timestamp = feed.header.timestamp
    when = (
        datetime.fromtimestamp(timestamp, tz=UTC).isoformat() if timestamp else "no feed timestamp"
    )
    return f"entities={len(feed.entity)} ({populated or 'empty'}), feed_ts={when}"


def _probe_endpoint(client: WmataClient, endpoint: Endpoint) -> ProbeResult:
    started = time.perf_counter()
    try:
        if endpoint.kind == "json":
            response, payload = client.get_json(endpoint.path)
            latency = _elapsed_ms(started)
            if response.status_code >= 400:
                return ProbeResult(
                    endpoint.name, response.status_code, latency, False, "HTTP error"
                )
            return ProbeResult(
                endpoint.name, response.status_code, latency, True, _summarize_json(payload)
            )

        if endpoint.kind == "protobuf":
            response, body = client.get_bytes(endpoint.path)
            latency = _elapsed_ms(started)
            if response.status_code >= 400:
                return ProbeResult(
                    endpoint.name, response.status_code, latency, False, "HTTP error"
                )
            return ProbeResult(
                endpoint.name, response.status_code, latency, True, _summarize_protobuf(body)
            )

        status, size, content_type = client.stream_headers(endpoint.path)
        latency = _elapsed_ms(started)
        size_text = f"{size:,} bytes" if size is not None else "size unknown"
        return ProbeResult(
            endpoint.name,
            status,
            latency,
            status < 400,
            f"{size_text}, {content_type or 'no content type'}",
        )
    except Exception as exc:  # noqa: BLE001 - a probe reports failures and keeps going
        return ProbeResult(
            endpoint.name,
            None,
            _elapsed_ms(started),
            False,
            f"{type(exc).__name__}: {exc}",
        )


def _print_result(result: ProbeResult) -> None:
    marker = "ok  " if result.ok else "FAIL"
    status = str(result.status) if result.status is not None else "---"
    latency = f"{result.latency_ms}ms" if result.latency_ms is not None else "---"
    print(f"  [{marker}] {result.name:<22} {status:>3} {latency:>7}  {result.detail}")


def run_probe(
    *,
    dry_run: bool = False,
    as_json: bool = False,
    name_filter: str | None = None,
    timeout: float = 20.0,
) -> int:
    """Exercise the rail endpoints and return a process exit code."""
    endpoints = [
        endpoint
        for endpoint in ENDPOINTS
        if not name_filter or name_filter.lower() in endpoint.name.lower()
    ]
    if not endpoints:
        print(f"No endpoints matched filter {name_filter!r}.", file=sys.stderr)
        return 2

    if dry_run:
        if as_json:
            print(json.dumps([asdict(endpoint) for endpoint in endpoints], indent=2))
        else:
            print(f"{len(endpoints)} WMATA rail endpoints:")
            for endpoint in endpoints:
                print(f"  {endpoint.name:<22} {endpoint.kind:<9} {endpoint.path}")
                print(f"  {'':<22} {endpoint.description}")
        return 0

    api_key = get_api_key()
    if api_key is None:
        print(
            "WMATA_API_KEY is not set. Copy .env.example to .env and add your key, "
            "or export WMATA_API_KEY before running this command.",
            file=sys.stderr,
        )
        return 2

    results: list[ProbeResult] = []
    with WmataClient(api_key, timeout=timeout) as client:
        for index, endpoint in enumerate(endpoints):
            result = _probe_endpoint(client, endpoint)
            results.append(result)
            if not as_json:
                _print_result(result)
            if index < len(endpoints) - 1:
                time.sleep(0.1)

    if as_json:
        print(json.dumps([asdict(result) for result in results], indent=2))

    failures = [result for result in results if not result.ok]
    if not as_json:
        print()
        print(f"{len(results) - len(failures)}/{len(results)} endpoints OK")
        if failures:
            print("Failures:", ", ".join(result.name for result in failures))
    return 0 if not failures else 1
