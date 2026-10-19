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
# A player who cannot play may stay where he is, but at a cost: any playable player who can take
# the slot, even one with no projection, wins it, so a sure zero never holds it on a tie (D62).
DEAD_PENALTY = 0.01
SHORT_LABELS = {7: "OP", 23: "FLEX"}  # for "this week's FLEX" on a card


@dataclass
class Assignment:
    slot: int
    player: RosterPlayer | None


@dataclass
class ZeroSlot:
    """A starting slot that scores 0 in the best lineup our own players allow (D62)."""

    slot: int
    ordinal: int  # its index among the lineup's slots with the same id (RB #0, RB #1)
    player: RosterPlayer | None  # None: nobody can be put there at all
    reason: (
        str  # on bye | OUT | OUT per research: ... | on IR | suspended | has no NFL team | empty
    )
    locked: bool  # his game has started: he is pinned, the zero stands

    @property
    def label(self) -> str:
        return SHORT_LABELS.get(self.slot) or SLOT_LABELS.get(self.slot, str(self.slot))


@dataclass
class OptimizerResult:
    assignments: list[Assignment]
    total_projected: float
    current_projected: float
    moves: list[LineupMove]
    flags: list[str] = field(default_factory=list)
    unfilled_slots: list[int] = field(default_factory=list)
    missing_projection: list[str] = field(default_factory=list)
    zero_slots: list[ZeroSlot] = field(default_factory=list)
    current_zero: int = 0  # starting slots the lineup as set leaves at 0 (empty or dead)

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


def zero_reason(p: RosterPlayer | None) -> str:
    """Why a starter will score 0, in the words the owner reads (D62)."""
    if p is None:
        return "empty"
    if p.nfl_team == "FA":
        return "has no NFL team"
    if p.on_bye:
        return "on bye"
    if p.research_out is not None:
        return f"OUT per research: {p.research_out.get('reason') or 'no reason given'}"
    if p.injury_status == "INJURY_RESERVE" or p.slot == IR:
        return "on IR"
    if p.injury_status == "SUSPENSION":
        return "suspended"
    return p.injury_status


def _zero_slots(assignments: list[Assignment]) -> list[ZeroSlot]:
    out, seen = [], {}
    for a in assignments:
        ordinal = seen.get(a.slot, 0)
        seen[a.slot] = ordinal + 1
        if a.player is None or not a.player.playable:
            locked = bool(a.player and a.player.lineup_locked)
            out.append(ZeroSlot(a.slot, ordinal, a.player, zero_reason(a.player), locked))
    return out


def _zero_flag(z: ZeroSlot) -> str:
    label = SLOT_LABELS.get(z.slot, z.slot)
    if z.player is None:
        return f"{label}: no playable replacement"
    return f"{label}: no playable replacement ({z.player.name} {z.reason})"


def _thin_flags(assignments: list[Assignment], bench: list[RosterPlayer]) -> list[str]:
    """A starter who can play but projects 0.0, or is DOUBTFUL, with no one on the bench who can
    take the slot: said in the flags, but not a zero slot (D62)."""
    out = []
    for a in assignments:
        p = a.player
        if p is None or not p.playable or p.lineup_locked:
            continue
        if p.projection != 0.0 and p.injury_status != "DOUBTFUL":
            continue
        if any(a.slot in b.eligible_slots for b in bench):
            continue
        tag = "" if p.injury_status == "ACTIVE" else f" ({p.injury_status})"
        pts = f"{p.projection:.1f}" if p.projection is not None else "nothing"
        label = SLOT_LABELS.get(a.slot, a.slot)
        out.append(f"{label}: {p.name} projects {pts}{tag}; no bench replacement")
    return out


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
            if not p.playable:
                # A dead player never enters a slot; he may keep his own at a small cost (D62).
                if sid == p.slot:
                    cost[i, j] = -STAY_BONUS + DEAD_PENALTY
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
    zeros = _zero_slots(assignments)
    flags += [_zero_flag(z) for z in zeros]
    starting = {a.player.player_id for a in assignments if a.player}
    bench = [
        p
        for p in candidates
        if p.player_id not in starting and p.player_id not in excluded and p.playable
    ]
    flags += _thin_flags(assignments, bench)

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
    # If the gain is zero or negative, keep the lineup as it is, unless the moves take a sure
    # zero out of the lineup: a tie on points is not a tie with a player who cannot play (D62).
    current_zero = len(slots) - sum(1 for p in candidates if p.slot != BENCH and p.playable)
    if total - current <= 1e-9 and len(zeros) >= current_zero:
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
        zero_slots=zeros,
        current_zero=current_zero,
    )


def describe_moves(moves: list[LineupMove], players: list[RosterPlayer]) -> list[str]:
    names = {p.player_id: p.name for p in players}
    out = []
    for mv in moves:
        frm = SLOT_LABELS.get(mv.from_slot, str(mv.from_slot))
        to = SLOT_LABELS.get(mv.to_slot, str(mv.to_slot))
        out.append(f"{names.get(mv.player_id, mv.player_id)}: {frm} → {to}")
    return out
