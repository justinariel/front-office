"""Deterministic lineup optimizer (DESIGN 8): assignment over expanded slots plus rules."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import linear_sum_assignment

from front_office.espn.snapshot import SLOT_LABELS
from front_office.espn.writes import LineupMove
from front_office.projections.ingest import BENCH, IR, RosterPlayer

FORBIDDEN = 1e6
STAY_BONUS = 1e-3


@dataclass
class Assignment:
    slot: int
    player: RosterPlayer | None


@dataclass
class OptimizerResult:
    assignments: list[Assignment]
    total_projected: float
    current_projected: float
    moves: list[LineupMove]
    flags: list[str] = field(default_factory=list)
    unfilled_slots: list[int] = field(default_factory=list)
    missing_projection: list[str] = field(default_factory=list)

    @property
    def gain(self) -> float:
        return round(self.total_projected - self.current_projected, 2)


def expand_slots(lineup_slot_counts: dict[str, int] | dict[int, int]) -> list[int]:
    slots: list[int] = []
    for sid, count in lineup_slot_counts.items():
        sid = int(sid)
        if sid in (BENCH, IR):
            continue
        slots.extend([sid] * int(count))
    return slots


def _value(p: RosterPlayer) -> float:
    if not p.playable:
        return 0.0
    return p.projection if p.projection is not None else 0.0


def optimize(players: list[RosterPlayer], lineup_slot_counts: dict) -> OptimizerResult:
    slots = expand_slots(lineup_slot_counts)
    flags: list[str] = []
    missing = [p.name for p in players if p.projection is None and p.playable and p.slot != IR]
    for name in missing:
        flags.append(f"{name}: no projection; treated as 0 and flagged")

    # Candidates: never IR. A locked bench player cannot enter; a locked starter is pinned.
    candidates = [p for p in players if p.slot != IR]
    pinned = {p.player_id: p.slot for p in candidates if p.lineup_locked and p.slot != BENCH}
    excluded = {p.player_id for p in candidates if p.lineup_locked and p.slot == BENCH}
    for p in candidates:
        if p.player_id in excluded:
            flags.append(f"{p.name}: locked on bench; cannot be started")

    n, m = len(candidates), len(slots)
    cost = np.full((n, m), FORBIDDEN)
    for i, p in enumerate(candidates):
        if p.player_id in excluded:
            continue
        for j, sid in enumerate(slots):
            if p.player_id in pinned:
                if pinned[p.player_id] == sid:
                    cost[i, j] = -1e5 - _value(p)  # force the pin
                continue
            if sid in p.eligible_slots:
                # Tiny preference for staying put: equal-point lineups resolve to fewer moves.
                cost[i, j] = -_value(p) - (STAY_BONUS if sid == p.slot else 0.0)
    rows, cols = linear_sum_assignment(cost)
    chosen: dict[int, RosterPlayer] = {}
    for i, j in zip(rows, cols, strict=True):
        if cost[i, j] < FORBIDDEN:
            chosen[j] = candidates[i]

    assignments = [Assignment(slot=slots[j], player=chosen.get(j)) for j in range(m)]
    unfilled = [slots[j] for j in range(m) if j not in chosen]
    for sid in unfilled:
        flags.append(f"{SLOT_LABELS.get(sid, sid)}: no playable replacement")

    # Deterministic tie-break: among equal-value choices keep the current starter (fewer moves).
    total = sum(_value(a.player) for a in assignments if a.player)
    current = sum(_value(p) for p in candidates if p.slot != BENCH)

    # Moves: every player whose slot changes. Slot per player after optimization:
    target: dict[int, int] = {a.player.player_id: a.slot for a in assignments if a.player}
    moves: list[LineupMove] = []
    for p in candidates:
        new_slot = target.get(p.player_id, BENCH)
        if new_slot != p.slot:
            moves.append(LineupMove(p.player_id, p.slot, new_slot))
    # If the gain is zero or negative, keep the lineup as it is.
    if total - current <= 1e-9:
        moves = []
        total = current
    return OptimizerResult(
        assignments=assignments,
        total_projected=round(total, 2),
        current_projected=round(current, 2),
        moves=moves,
        flags=flags,
        unfilled_slots=unfilled,
        missing_projection=missing,
    )


def describe_moves(moves: list[LineupMove], players: list[RosterPlayer]) -> list[str]:
    names = {p.player_id: p.name for p in players}
    out = []
    for mv in moves:
        frm = SLOT_LABELS.get(mv.from_slot, str(mv.from_slot))
        to = SLOT_LABELS.get(mv.to_slot, str(mv.to_slot))
        out.append(f"{names.get(mv.player_id, mv.player_id)}: {frm} → {to}")
    return out
