"""Confidence on cards: projection-based odds plus the staff's and the reviewer's numbers."""

from __future__ import annotations

import math
from typing import Any

PAIR_SD = 9.0  # points; rough std dev of the weekly difference between two comparable starters


def lineup_odds(gain: float, n_moves: int) -> int:
    """Probability (0-100) that the proposed lineup outscores the current one this week."""
    pairs = max(1, n_moves // 2)
    sd = PAIR_SD * math.sqrt(pairs)
    return int(round(100 * 0.5 * (1 + math.erf(gain / (sd * math.sqrt(2))))))


def confidence_line(conf: dict[str, Any]) -> str:
    parts = []
    if conf.get("staff") is not None:
        parts.append(f"staff {conf['staff']}%")
    if conf.get("coach_hold") is not None:
        parts.append(f"coach says hold {conf['coach_hold']}%")
    if conf.get("projection_odds") is not None:
        parts.append(f"projection odds {conf['projection_odds']}%")
    so = conf.get("second_opinion") or {}
    if so:
        label = so.get("model", "second opinion")
        parts.append(f"{label}: {so.get('verdict', '?')} {so.get('confidence', '?')}%")
    return "Confidence: " + " · ".join(parts) if parts else ""
