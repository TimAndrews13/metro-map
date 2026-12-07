"""Command-line entry points for metro-map."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from metro_map.api import LiveConfigError, run_live_server
from metro_map.probe import run_probe
from metro_map.wmata.static import StaticError, build_static, fetch_static


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metro-map",
        description="Tooling for the WMATA live map project.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe = subparsers.add_parser(
        "probe",
        help="Call each WMATA rail endpoint once and report status.",
    )
    probe.add_argument(
        "--dry-run",
        action="store_true",
        help="List the endpoints without calling WMATA.",
    )
    probe.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON instead of a table.",
    )
    probe.add_argument(
        "--filter",
        metavar="TEXT",
        help="Only probe endpoints whose name contains TEXT.",
    )
    probe.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Per-request timeout in seconds (default: 20).",
    )

    fetch = subparsers.add_parser(
        "fetch-static",
        help="Download the rail GTFS archive.",
    )
    fetch.add_argument(
        "--dest",
        type=Path,
        default=None,
        help="Destination path (default: data/rail-gtfs-static.zip).",
    )
    fetch.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if the archive already exists.",
    )
    fetch.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="Download timeout in seconds (default: 60).",
    )

    build = subparsers.add_parser(
        "build-static",
        help="Parse the rail GTFS archive and write static artifacts.",
    )
    build.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="Archive to parse (default: data/rail-gtfs-static.zip).",
    )
    build.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Artifact directory (default: data/static).",
    )
    build.add_argument(
        "--no-strict",
        action="store_false",
        dest="strict",
        help="Skip whole-feed checks; intended for partial fixtures.",
    )
    build.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit the manifest as JSON.",
    )

    run = subparsers.add_parser(
        "run",
        help="Poll WMATA and serve GET /api/live.",
    )
    run.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host (default: 127.0.0.1).",
    )
    run.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Bind port (default: 8000).",
    )
    run.add_argument(
        "--static-dir",
        type=Path,
        default=None,
        help="Static artifact directory (default: data/static).",
    )
    run.add_argument(
        "--vehicle-interval",
        type=float,
        default=15.0,
        help="Vehicle poll interval in seconds (default: 15).",
    )
    run.add_argument(
        "--alert-interval",
        type=float,
        default=60.0,
        help="Alert poll interval in seconds (default: 60).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "probe":
        return run_probe(
            dry_run=args.dry_run,
            as_json=args.as_json,
            name_filter=args.filter,
            timeout=args.timeout,
        )

    if args.command == "fetch-static":
        try:
            path = fetch_static(dest=args.dest, force=args.force, timeout=args.timeout)
        except StaticError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(f"static archive: {path}")
        return 0

    if args.command == "build-static":
        try:
            dataset = build_static(
                args.archive,
                output_dir=args.output,
                strict=args.strict,
            )
        except StaticError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.as_json:
            print(json.dumps(dataset.manifest.model_dump(mode="json"), indent=2))
        else:
            counts = dataset.manifest.counts
            print(f"stations:        {counts.stations}")
            print(f"platforms:       {counts.platforms}")
            print(f"routes:          {counts.routes}")
            print(f"canonical lines: {len(dataset.shapes)}")
            print(f"trips:           {counts.trips}")
            print(f"stop times:      {counts.stop_times}")
            print(f"output:          {args.output or 'data/static'}")
        return 0

    if args.command == "run":
        try:
            return run_live_server(
                host=args.host,
                port=args.port,
                static_dir=args.static_dir,
                vehicle_interval=args.vehicle_interval,
                alert_interval=args.alert_interval,
            )
        except LiveConfigError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
