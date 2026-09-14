"""Bounded judgment over the optimizer: near-tie options and the Head Coach's adjustments."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from front_office.espn.snapshot import SLOT_LABELS
from front_office.optimizer.lineup import OptimizerResult
from front_office.projections.ingest import BENCH, IR, RosterPlayer

NEAR_TIE = 3.0  # points per player: the band inside which judgment may overrule the projection


def near_tie_options(
    result: OptimizerResult, players: list[RosterPlayer], margin: float = NEAR_TIE
) -> list[dict[str, Any]]:
    """For each proposed starter, the bench players close enough that judgment may decide."""
    starting = {a.player.player_id for a in result.assignments if a.player}
    out = []
    for a in result.assignments:
        if not a.player or a.player.lineup_locked:
            continue
        base = a.player.projection or 0.0
        alts = []
        for p in players:
            if (
                p.player_id in starting
                or p.slot == IR
                or not p.playable
                or (p.lineup_locked and p.slot == BENCH)
                or a.slot not in p.eligible_slots
            ):
                continue
            proj = p.projection or 0.0
            if proj >= base - margin:
                alts.append(
                    {
                        "name": p.name,
                        "projection": proj,
                        "nfl_team": p.nfl_team,
                        "gap": round(proj - base, 1),
                    }
                )
        if alts:
            alts.sort(key=lambda x: -x["projection"])
            out.append(
                {
                    "slot": SLOT_LABELS.get(a.slot, str(a.slot)),
                    "starter": a.player.name,
                    "starter_projection": base,
                    "alternatives": alts[:3],
                }
            )
    return out


def apply_adjustments(
    players: list[RosterPlayer], adjustments: list[Any], margin: float = NEAR_TIE
) -> tuple[list[RosterPlayer], list[dict[str, Any]], list[str]]:
    """Copies of the players with bounded deltas applied. Unknown names and oversized deltas are
    rejected, never clamped, so a rejected adjustment is visible."""
    by_name = {p.name.lower(): p for p in players}
    applied: list[dict[str, Any]] = []
    rejected: list[str] = []
    deltas: dict[int, float] = {}
    for adj in adjustments:
        name = str(getattr(adj, "player", "") or "").strip()
        delta = float(getattr(adj, "delta", 0) or 0)
        reason = str(getattr(adj, "reason", "") or "")
        p = by_name.get(name.lower())
        if p is None:
            rejected.append(f"{name}: not on the roster")
            continue
        if abs(delta) > margin or delta == 0:
            rejected.append(f"{name}: delta {delta:+.1f} outside the ±{margin:.0f} band")
            continue
        if p.projection is None or not p.playable:
            rejected.append(f"{name}: no projection or not playable")
            continue
        deltas[p.player_id] = deltas.get(p.player_id, 0.0) + delta
        applied.append({"player": p.name, "delta": delta, "reason": reason})
    out = [
        replace(p, projection=round((p.projection or 0.0) + deltas[p.player_id], 2))
        if p.player_id in deltas
        else p
        for p in players
    ]
    return out, applied, rejected


def espn_total(result: OptimizerResult, original: dict[int, float | None]) -> float:
    """The projected total of a lineup on ESPN's numbers, whatever numbers chose it."""
    return round(
        sum((original.get(a.player.player_id) or 0.0) for a in result.assignments if a.player), 2
    )
