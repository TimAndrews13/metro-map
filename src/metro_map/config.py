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


def get_api_key() -> str | None:
    """Return the WMATA API key from the environment, if set."""
    key = os.getenv("WMATA_API_KEY", "").strip()
    return key or None
