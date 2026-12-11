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

# GTFS calendar dates are local service days in this time zone.
SERVICE_TIMEZONE = "America/New_York"
# How often `run` asks WMATA whether a new static feed has been published. The
# check is a conditional GET, so an unchanged feed costs an empty 304 response.
STATIC_CHECK_INTERVAL_SECONDS = 6 * 60 * 60
# A static feed whose end date is this many days away or fewer is "expiring".
STATIC_EXPIRING_WITHIN_DAYS = 2

RAIL_VEHICLE_POSITIONS_PATH = "/gtfs/rail-gtfsrt-vehiclepositions.pb"
RAIL_ALERTS_PATH = "/gtfs/rail-gtfsrt-alerts.pb"
RAIL_TRIP_UPDATES_PATH = "/gtfs/rail-gtfsrt-tripupdates.pb"
# The station platform signs' next-train data (legacy JSON API).
RAIL_PREDICTIONS_PATH = "/StationPrediction.svc/json/GetPrediction/All"


def get_api_key() -> str | None:
    """Return the WMATA API key from the environment, if set."""
    key = os.getenv("WMATA_API_KEY", "").strip()
    return key or None
