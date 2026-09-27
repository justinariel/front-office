"""Bounded judgment over the optimizer: near-tie options and the Head Coach's adjustments."""

from __future__ import annotations

from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any

from front_office.espn.snapshot import SLOT_LABELS
from front_office.optimizer.lineup import OptimizerResult, optimize
from front_office.projections.ingest import BENCH, IR, RosterPlayer

NEAR_TIE = 3.0  # points: judgment's budget per decision, in relative moves and projected cost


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


def near_tie_pool(near: list[dict[str, Any]]) -> set[str]:
    """Lowercased names of every starter and alternative in the near-ties: the only players
    judgment may adjust."""
    names = {str(n["starter"]).lower() for n in near}
    for n in near:
        names |= {str(a["name"]).lower() for a in n["alternatives"]}
    return names


def apply_adjustments(
    players: list[RosterPlayer],
    adjustments: list[Any],
    margin: float = NEAR_TIE,
    *,
    allowed: set[str],
) -> tuple[list[RosterPlayer], list[dict[str, Any]], list[str]]:
    """Copies of the players with bounded deltas applied.

    The band binds the whole decision, not each adjustment: one adjustment per player, only on
    players in `allowed` (the near-tie pool), and the accepted deltas may move no two players more
    than `margin` points relative to each other — an unadjusted player counts as 0, so a +2 and a
    -2 is a 4-point swing. Adjustments are taken in order; one that would break a rule is
    rejected, never clamped, so a rejected adjustment is visible.
    """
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
        if p.name.lower() not in allowed:
            rejected.append(f"{name}: not in the near-ties")
            continue
        if p.player_id in deltas:
            rejected.append(f"{name}: already adjusted; one adjustment per player")
            continue
        if abs(delta) > margin or delta == 0:
            rejected.append(f"{name}: delta {delta:+.1f} outside the ±{margin:.0f} band")
            continue
        if p.projection is None or not p.playable:
            rejected.append(f"{name}: no projection or not playable")
            continue
        trial = [*deltas.values(), delta]
        swing = max(0.0, *trial) - min(0.0, *trial)
        if swing > margin:
            rejected.append(
                f"{name}: {delta:+.1f} would move two players {swing:.1f} points apart, "
                f"beyond the ±{margin:.0f} band"
            )
            continue
        deltas[p.player_id] = delta
        applied.append({"player": p.name, "delta": delta, "reason": reason})
    out = [
        replace(p, projection=round((p.projection or 0.0) + deltas[p.player_id], 2))
        if p.player_id in deltas
        else p
        for p in players
    ]
    return out, applied, rejected


@dataclass
class CoachOutcome:
    """What the Head Coach's adjustments did to the optimizer's lineup."""

    staff: OptimizerResult  # the coach's lineup; the optimizer's when no call changed a slot
    card: OptimizerResult  # the lineup a card should propose
    calls: list[dict[str, Any]]  # applied adjustments, empty when none changed a slot
    rejected: list[str]
    vetoed: bool  # the calls keep out every player the optimizer brought in: the card
    # proposes the optimizer's lineup with the coach's dissent; leaving it alone keeps yours


def judge(
    pure: OptimizerResult,
    players: list[RosterPlayer],
    slot_counts: dict,
    adjustments: list[Any],
    near: list[dict[str, Any]],
    margin: float = NEAR_TIE,
) -> CoachOutcome:
    """Apply the coach's adjustments and decide what the card proposes.

    Besides the per-adjustment rules in apply_adjustments, the calls together may give up at
    most `margin` projected points against the optimizer: three separate -3 fades each flip a
    near-tie, but together they would spend 9 points of ESPN's projection. Calls are dropped
    from the end until the lineup fits.
    """
    adjusted, calls, rejected = apply_adjustments(
        players, adjustments, margin, allowed=near_tie_pool(near)
    )
    original = {p.player_id: p.projection for p in players}
    judged = pure
    while calls:
        judged = optimize(adjusted, slot_counts)
        cost = round(espn_total(pure, original) - espn_total(judged, original), 2)
        if cost <= margin:
            break
        dropped = calls.pop()
        rejected.append(
            f"{dropped['player']}: dropped; together the calls gave up {cost:.1f} projected "
            f"points, beyond the ±{margin:.0f} band"
        )
        kept = [SimpleNamespace(**c) for c in calls]
        adjusted, calls, _ = apply_adjustments(players, kept, margin, allowed=near_tie_pool(near))
    if not calls or starter_ids(judged) == starter_ids(pure):
        return CoachOutcome(pure, pure, [], rejected, False)  # nothing changed a slot
    current = {p.player_id for p in players if p.slot not in (BENCH, IR)}
    brought_in = starter_ids(pure) - current
    if brought_in and not brought_in & starter_ids(judged):
        return CoachOutcome(judged, pure, calls, rejected, True)
    return CoachOutcome(judged, judged, calls, rejected, False)


def starter_ids(result: OptimizerResult) -> set[int]:
    return {a.player.player_id for a in result.assignments if a.player}


def starters(result: OptimizerResult) -> dict[str, str]:
    """player_id -> slot label for every starter. Keyed by player, because slot labels repeat
    (two RB slots are both 'RB') and a slot-keyed dict silently drops a starter."""
    return {
        str(a.player.player_id): SLOT_LABELS.get(a.slot, str(a.slot))
        for a in result.assignments
        if a.player
    }


def espn_total(result: OptimizerResult, original: dict[int, float | None]) -> float:
    """The projected total of a lineup on ESPN's numbers, whatever numbers chose it."""
    return round(
        sum((original.get(a.player.player_id) or 0.0) for a in result.assignments if a.player), 2
    )
