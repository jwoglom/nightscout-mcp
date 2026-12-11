"""Glucose units. Everything is computed in mg/dL and converted on output."""

from __future__ import annotations

from typing import Any

# Nightscout itself converts with 18.
MGDL_PER_MMOL = 18.0

MGDL = "mg/dL"
MMOL = "mmol/L"


def normalize_units(u: Any, default: str = MGDL) -> str:
    if u is None or str(u).strip() == "":
        return default
    s = str(u).strip().lower().replace(" ", "")
    if s.startswith("mmol"):
        return MMOL
    if s.startswith("mg"):
        return MGDL
    raise ValueError("units must be 'mg/dL' or 'mmol/L'")


def out_bg(v: float | None, units: str) -> float | int | None:
    """Format an mg/dL value in the requested units."""
    if v is None:
        return None
    if units == MMOL:
        return round(v / MGDL_PER_MMOL, 1)
    return int(round(v))


def out_delta(v: float | None, units: str) -> float | int | None:
    if v is None:
        return None
    if units == MMOL:
        return round(v / MGDL_PER_MMOL, 1)
    return int(round(v))


def in_bg(v: float | None, units: str) -> float | None:
    """Convert a threshold given in `units` to mg/dL."""
    if v is None:
        return None
    return float(v) * MGDL_PER_MMOL if units == MMOL else float(v)


def to_mgdl(v: float | None, source_units: str) -> float | None:
    if v is None:
        return None
    return float(v) * MGDL_PER_MMOL if source_units == MMOL else float(v)
