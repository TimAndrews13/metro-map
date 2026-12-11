"""Normalize WMATA's next-train predictions (the station platform signs).

Source: ``GET /StationPrediction.svc/json/GetPrediction/All``, a JSON object
``{"Trains": [...]}`` with one row per sign line. Quirks seen in real data:

* ``Min`` is a number of minutes, ``ARR``, ``BRD``, or a placeholder such as
  ``---`` or an empty string. Placeholder rows are skipped.
* ``Line`` is a legacy line code, or ``No``/``--`` for trains not in passenger
  service; those rows are kept with ``route_id=None`` ("No Passenger").
* ``Car`` is ``6``, ``8``, ``-``, or missing.
* ``Destination`` is the sign's abbreviated text (``Shady Grv``). For
  no-passenger rows it is truncated (``ssenger``), so ``DestinationName`` is
  used instead.

The feed carries no timestamp, so the fetch time stands in for one.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast

from pydantic import ValidationError

from metro_map.models import (
    LINE_TO_ROUTE,
    PredictionFeed,
    PredictionStatus,
    RouteId,
    TrainPrediction,
)


class PredictionError(Exception):
    """A prediction payload is not the expected shape."""


def parse_predictions(payload: Any, *, received_at: datetime | None = None) -> PredictionFeed:
    """Normalize a decoded ``GetPrediction/All`` JSON payload."""
    if not isinstance(payload, dict) or not isinstance(payload.get("Trains"), list):
        raise PredictionError("prediction payload lacks a Trains list")

    received = _as_utc(received_at)
    predictions: list[TrainPrediction] = []
    skipped = 0
    for row in payload["Trains"]:
        prediction = _normalize_row(row) if isinstance(row, dict) else None
        if prediction is None:
            skipped += 1
            continue
        predictions.append(prediction)

    return PredictionFeed(
        feed_timestamp=received,
        received_at=received,
        stale=False,
        age_seconds=0.0,
        skipped=skipped,
        predictions=tuple(predictions),
    )


def _normalize_row(row: dict[str, Any]) -> TrainPrediction | None:
    minutes, status = _parse_min(row.get("Min"))
    if minutes is None and status is None:
        return None

    route_id = _route(row.get("Line"))
    destination_name = _text(row.get("DestinationName"))
    destination = _text(row.get("Destination")) if route_id is not None else None
    destination = destination or destination_name
    if destination is None:
        return None

    try:
        return TrainPrediction.model_validate(
            {
                "location_code": _text(row.get("LocationCode")),
                "group": _text(row.get("Group")),
                "route_id": route_id,
                "cars": _cars(row.get("Car")),
                "destination": destination,
                "destination_name": destination_name,
                "destination_code": _text(row.get("DestinationCode")),
                "minutes": minutes,
                "status": status,
            }
        )
    except ValidationError:
        return None


def _parse_min(value: Any) -> tuple[int | None, PredictionStatus | None]:
    text = _text(value)
    if text is None:
        return None, None
    if text in ("ARR", "BRD"):
        return None, cast(PredictionStatus, text)
    if text.isdigit():
        return int(text), None
    return None, None


def _route(value: Any) -> RouteId | None:
    text = _text(value)
    if text in LINE_TO_ROUTE:
        return LINE_TO_ROUTE[text]
    return None


def _cars(value: Any) -> int | None:
    text = _text(value)
    return int(text) if text is not None and text.isdigit() and 0 < int(text) <= 10 else None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = ["PredictionError", "parse_predictions"]
