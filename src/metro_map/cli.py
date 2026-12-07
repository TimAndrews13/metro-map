"""Command-line entry points for metro-map."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from metro_map.probe import run_probe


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

    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
