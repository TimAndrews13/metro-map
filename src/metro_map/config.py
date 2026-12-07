"""Configuration and shared paths for the metro-map project."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
FIXTURES_DIR = PROJECT_ROOT / "fixtures"

load_dotenv(PROJECT_ROOT / ".env")

WMATA_BASE_URL = "https://api.wmata.com"
USER_AGENT = "metro-map/0.1 (Phase 1 probe)"

RAIL_STATIC_URL = f"{WMATA_BASE_URL}/gtfs/rail-gtfs-static.zip"
RAIL_STATIC_FILENAME = "rail-gtfs-static.zip"
RAIL_STATIC_PATH = DATA_DIR / RAIL_STATIC_FILENAME
STATIC_DIR = DATA_DIR / "static"

RAIL_VEHICLE_POSITIONS_PATH = "/gtfs/rail-gtfsrt-vehiclepositions.pb"
RAIL_ALERTS_PATH = "/gtfs/rail-gtfsrt-alerts.pb"


def get_api_key() -> str | None:
    """Return the WMATA API key from the environment, if set."""
    key = os.getenv("WMATA_API_KEY", "").strip()
    return key or None
