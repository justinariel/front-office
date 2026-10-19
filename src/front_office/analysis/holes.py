"""Zero slots and the free agents who can fill them (D62). Pure: no database, no network.

A hole is a starting slot that will score 0 this scoring period in the best lineup our own
players allow: its starter is on bye, ruled out, suspended, on IR or without an NFL team, or the
slot is empty, and no rearrangement of our unlocked players fills it. A zero a bench player can
fill is the lineup card's job, not a hole. Callers mark research verdicts (apply_to_players) and
byes (mark_byes) on the players first, and set each player's kickoff.

Each hole gets at most one free-agent card, picked here without a model: the free agent who adds
the most to this week's lineup, and a drop that costs the season nothing a free agent could not
give back (DOCTRINE: never drop for a one-week streamer unless the player has no rest-of-season
role).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from front_office.agents.context import PRO_TEAMS
from front_office.analysis.upgrades import (
    MIN_SEASON_GAIN,
    MIN_WEEK_GAIN,
    _proj,
    clears_waivers_likelihood,
    drop_cost,
)
from front_office.espn.snapshot import POSITION_LABELS, SLOT_LABELS
from front_office.optimizer.lineup import (
    SHORT_LABELS,
    OptimizerResult,
    _value,
    expand_slots,
    optimize,
)
from front_office.projections.ingest import BENCH, IR, RosterPlayer

# A card needs two taps and an execution before the lock: nothing closer than this is offered.
LEAD = timedelta(minutes=30)
FLEX = 23
FLEX_FAMILY = {2, 3, 4, 5, 6, FLEX}  # RB, RB/WR, WR, WR/TE, TE, FLEX: one FLEX read covers them
SLOT_FOR = {"QB": 0, "RB": 2, "WR": 4, "TE": 6, "D/ST": 16, "K": 17}
POOL_LIMIT = 50
FILL_BAND = 1.0  # adds this close on the week are told apart by the season, then the kickoff
DROP_BAND = 5.0  # drops this close in cost: the later kickoff, which keeps the card open longer
NOT_ADDABLE = {"OUT", "INJURY_RESERVE", "SUSPENSION", "DOUBTFUL"}
IR_ELIGIBLE = {"OUT", "INJURY_RESERVE"}


@dataclass
class Hole:
    key: str  # p<starter id> for a zero starter (stable when he moves RB to FLEX), else empty:...
    slot: int
    ordinal: int
    label: str
    starter_id: int | None
    starter: str | None
    reason: str
    deadline: datetime | None  # the starter's kickoff, after which he is pinned; None on a bye
    fixable: bool
    position: str | None = None
    research: dict[str, Any] | None = None
    locked: bool = False  # his game has started (not fixable for that reason alone)

    def why(self) -> str:
        """'Sam LaPorta is on bye', for 'TE scores 0 as set: ...'."""
        if self.starter is None:
            return "the slot is empty"
        if self.research is not None:
            when = (self.research.get("as_of") or "")[:10] or "recently"
            espn = self.research.get("espn_status") or "ACTIVE"
            return (
                f"{self.starter} is ruled out per our research ({when}, "
                f"{self.research.get('reason') or 'no reason given'}); ESPN still has {espn}"
            )
        if self.reason == "has no NFL team":
            return f"{self.starter} has no NFL team"
        return f"{self.starter} is {self.reason}"

    def need(self) -> dict[str, Any]:
        """What a card for this hole carries in sources[0].zero_slot (JSON)."""
        return {
            "key": self.key,
            "slot": self.slot,
            "label": self.label,
            "starter": self.starter,
            "starter_id": self.starter_id,
            "reason": self.reason,
            "why": self.why(),
            "deadline": self.deadline.isoformat() if self.deadline else None,
        }


def holes(result: OptimizerResult, now: datetime) -> list[Hole]:
    """The zero slots of the optimizer's best lineup, as holes."""
    out = []
    for z in result.zero_slots:
        p = z.player
        deadline = p.kickoff if p is not None else None
        out.append(
            Hole(
                key=f"p{p.player_id}" if p is not None else f"empty:{z.slot}#{z.ordinal}",
                slot=z.slot,
                ordinal=z.ordinal,
                label=z.label,
                starter_id=p.player_id if p is not None else None,
                starter=p.name if p is not None else None,
                reason=z.reason,
                deadline=deadline,
                fixable=not z.locked and (deadline is None or deadline > now + LEAD),
                position=p.position if p is not None else None,
                research=p.research_out if p is not None else None,
                locked=z.locked,
            )
        )
    return out


def best_total(result: OptimizerResult) -> float:
    """Points of the optimizer's lineup, whether or not it keeps its moves."""
    return sum(_value(a.player) for a in result.assignments if a.player)


def _open_count(hole: Hole, result: OptimizerResult) -> int:
    """Zeros in the hole's slot. Two zeros in one slot (two backs on bye, a back ruled out
    beside an empty RB slot) are the same to an add: which of them closes is the optimizer's
    tie, so a hole is filled when its slot has one zero fewer, not when its own starter left."""
    return sum(1 for z in result.zero_slots if z.slot == hole.slot)


def placed(
    players: list[RosterPlayer],
    cand: RosterPlayer,
    hole: Hole | None = None,
    drop: int | None = None,
) -> list[RosterPlayer]:
    """The roster once the add is made and started as the card intends: `drop` gone, the add in
    the hole's slot (a preference the optimizer may overrule for more points, as when an RB at
    FLEX moves over and a WR takes FLEX), the hole's dead starter on the bench."""
    out = []
    for p in players:
        if p.player_id == drop:
            continue
        if hole is not None and p.player_id == hole.starter_id and not p.lineup_locked:
            p = replace(p, slot=BENCH)
        out.append(p)
    return out + [replace(cand, slot=hole.slot if hole is not None else BENCH)]


def as_set(players: list[RosterPlayer], result: OptimizerResult) -> list[RosterPlayer]:
    """The roster with `result`'s lineup set, as the lineup card would leave it: a solve from
    there keeps it on a tie, so only the moves an add needs differ from it."""
    at = {a.player.player_id: a.slot for a in result.assignments if a.player}
    return [
        p if p.slot == IR or p.lineup_locked else replace(p, slot=at.get(p.player_id, BENCH))
        for p in players
    ]


@dataclass
class Evaluation:
    gain: float
    fills: bool
    result: OptimizerResult
    deadline: datetime | None = None  # the first kickoff among the players the fill moves
    start: list[str] = field(default_factory=list)  # 'Pool WR at FLEX', the add first


def slot_label(slot: int) -> str:
    return SHORT_LABELS.get(slot) or SLOT_LABELS.get(slot, str(slot))


def evaluate(
    players: list[RosterPlayer],
    slot_counts: dict,
    cand: RosterPlayer,
    drop: int | None = None,
    hole: Hole | None = None,
    base: OptimizerResult | None = None,
) -> Evaluation:
    """The lineup with `cand` added (placed) and `drop` gone, against today's best. The
    optimizer does the rearranging, so an RB hole with an RB at FLEX can be filled by a WR, and
    pins and locks hold. It fills when the zero count drops (and, given a hole, its slot has one
    zero fewer). `deadline`: the earliest kickoff of anyone whose slot differs from today's best
    lineup, the add included: once one of them locks, the fill no longer works as planned."""
    base = base or optimize(players, slot_counts)
    after = optimize(placed(as_set(players, base), cand, hole, drop), slot_counts)
    fills = len(after.zero_slots) < len(base.zero_slots)
    if hole is not None:
        fills = fills and _open_count(hole, after) < _open_count(hole, base)
    was = {a.player.player_id: a.slot for a in base.assignments if a.player}
    now_in = {a.player.player_id: a.slot for a in after.assignments if a.player}
    moved = [
        a.player.kickoff
        for a in after.assignments
        if a.player and was.get(a.player.player_id) != a.slot and a.player.kickoff
    ]
    moved += [
        p.kickoff for p in players if p.player_id in was and p.player_id not in now_in and p.kickoff
    ]
    gain = round(best_total(after) - best_total(base), 2)
    start = sorted(
        (
            a
            for a in after.assignments
            if a.player
            and (a.player.player_id == cand.player_id or was.get(a.player.player_id) != a.slot)
        ),
        key=lambda a: a.player.player_id != cand.player_id,
    )
    starts = [f"{a.player.name} at {slot_label(a.slot)}" for a in start]
    return Evaluation(gain, fills, after, min(moved, default=None), starts)


def candidate(
    entry: dict[str, Any], season: int, period: int, kickoffs: dict[str, datetime]
) -> RosterPlayer:
    """A free agent as he would sit on our bench this week."""
    q = entry["player"]
    team = PRO_TEAMS.get(q.get("proTeamId"), "?")
    week, _ = _proj(q, season, period)
    return RosterPlayer(
        player_id=int(q["id"]),
        name=q.get("fullName", str(q["id"])),
        position=POSITION_LABELS.get(q.get("defaultPositionId"), "?"),
        nfl_team=team,
        slot=BENCH,
        eligible_slots=[int(s) for s in q.get("eligibleSlots", [])],
        projection=week,
        injury_status=q.get("injuryStatus") or "ACTIVE",
        lineup_locked=False,
        kickoff=kickoffs.get(team),
    )


def pool_slots(
    hole_slots: list[int], slot_counts: dict, drop_needed: bool, bench: list[str]
) -> list[int]:
    """The free-agent reads a run makes, once, for every hole: each hole's slot, the FLEX read
    when a hole is in the FLEX family, and, when a drop is needed, the bench players' positions,
    so the drop's replacement level is read rather than assumed."""
    has_flex = FLEX in expand_slots(slot_counts)
    out: list[int] = []
    for s in hole_slots:
        out.append(s)
        if s in FLEX_FAMILY and has_flex:
            out.append(FLEX)
    if drop_needed:
        for pos in bench:
            s = SLOT_FOR.get(pos)
            if s is None:
                continue
            out.append(FLEX if has_flex and s in FLEX_FAMILY else s)
    return list(dict.fromkeys(out))


def merge_pool(*reads: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: dict[int, dict[str, Any]] = {}
    for read in reads:
        for e in read:
            seen.setdefault(int(e["player"]["id"]), e)
    return list(seen.values())


@dataclass
class Fill:
    entry: dict[str, Any]
    player: RosterPlayer
    gain: float
    season: float
    owned: float | None
    deadline: datetime  # the earliest of the add's kickoff, the hole's, and a moved starter's
    passed_over: str | None = None  # 'Hunter Henry is on The Mambas' card'
    start: list[str] = field(default_factory=list)  # the lineup the fill needs, add first


def _season(entry: dict[str, Any], season: int, period: int) -> float:
    return _proj(entry["player"], season, period)[1] or 0.0


def _rank(fills: list[Fill]) -> Fill | None:
    if not fills:
        return None
    best = max(f.gain for f in fills)
    close = [f for f in fills if f.gain >= best - FILL_BAND]
    return max(close, key=lambda f: (f.season, f.player.kickoff.timestamp()))


def pick_fill(
    hole: Hole,
    players: list[RosterPlayer],
    slot_counts: dict,
    pool: list[dict[str, Any]],
    *,
    season: int,
    period: int,
    kickoffs: dict[str, datetime],
    byes: set[str],
    now: datetime,
    excluded: set[int],
    others: dict[int, str],
) -> Fill | None:
    """The free agent who fills the hole and adds the most this week. `excluded`: adds already
    on a card of this team or earlier ones for this hole; `others`: adds on our other teams'
    cards (id -> team name), skipped and named so the owner sees the shared chase (DOCTRINE)."""
    base = optimize(players, slot_counts)
    fills = []
    for e in pool:
        if e.get("status") != "FREEAGENT" or int(e["player"]["id"]) in excluded:
            continue
        cand = candidate(e, season, period, kickoffs)
        if cand.injury_status in NOT_ADDABLE or cand.nfl_team in byes or cand.nfl_team == "FA":
            continue
        if not (cand.projection or 0) > 0 or cand.kickoff is None:
            continue
        if min(cand.kickoff, hole.deadline or cand.kickoff) <= now + LEAD:
            continue
        ev = evaluate(players, slot_counts, cand, hole=hole, base=base)
        if not ev.fills:
            continue
        # A fill that moves a starter (an RB from FLEX to RB) works only until his game locks.
        deadline = min(k for k in (cand.kickoff, hole.deadline, ev.deadline) if k)
        if deadline <= now + LEAD:
            continue
        owned = (e["player"].get("ownership") or {}).get("percentOwned")
        season_pts = _season(e, season, period)
        fills.append(Fill(e, cand, ev.gain, season_pts, owned, deadline, start=ev.start))
    top = _rank(fills)
    if top is None or top.player.player_id not in others:
        return top
    pick = _rank([f for f in fills if f.player.player_id not in others])
    if pick is not None:
        team = others[top.player.player_id]
        owner = team + ("'" if team.endswith("s") else "'s")
        pick.passed_over = f"{top.player.name} is on {owner} card"
    return pick


def roster_values(
    payload: dict[str, Any], espn_team_id: int
) -> dict[int, tuple[float, float | None]]:
    """player id -> (season projection, percent owned) for our roster."""
    season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    out = {}
    for e in team["roster"]["entries"]:
        q = e["playerPoolEntry"]["player"]
        out[int(q["id"])] = (
            _proj(q, season, period)[1] or 0.0,
            (q.get("ownership") or {}).get("percentOwned"),
        )
    return out


def replacement_levels(pool: list[dict[str, Any]], season: int, period: int) -> dict[str, float]:
    """The best season projection among free agents at each position, from the reads made."""
    out: dict[str, float] = {}
    for e in pool:
        q = e["player"]
        if e.get("status") != "FREEAGENT" or (q.get("injuryStatus") or "ACTIVE") in NOT_ADDABLE:
            continue
        pos = POSITION_LABELS.get(q.get("defaultPositionId"))
        if pos:
            out[pos] = max(out.get(pos, 0.0), _season(e, season, period))
    return out


def open_spots(players: list[RosterPlayer], slot_counts: dict, add_only_in_flight: int) -> int:
    """Roster spots free for an add: non-IR slots less non-IR players less the add-only cards
    still in flight, which will take one each."""
    capacity = sum(int(c) for s, c in slot_counts.items() if int(s) != IR)
    return capacity - sum(1 for p in players if p.slot != IR) - add_only_in_flight


@dataclass
class Drop:
    player: RosterPlayer | None  # None: no drop needed (an open spot), or none qualifies
    needed: bool
    gain: float = 0.0
    season: float = 0.0
    owned: float | None = None
    level: float | None = None  # the best free agent at his position, season projection
    blocked: str | None = None  # no_drop | small_gain: no card
    cheapest: dict[str, Any] | None = None  # for the no_drop line

    @property
    def band(self) -> str:
        return clears_waivers_likelihood(self.owned)


def pick_drop(
    hole: Hole,
    fill: Fill,
    players: list[RosterPlayer],
    slot_counts: dict,
    *,
    spots: int,
    values: dict[int, tuple[float, float | None]],
    levels: dict[str, float],
    protected: set[str],
    refused: set[str],
    busy: set[int],
    out_for_season: set[int],
    now: datetime,
) -> Drop:
    """The bench player this add replaces, or none needed. A drop must be free to go: on the
    bench after the add, unlocked, not protected in the playbook (Untouchables, Handcuffs to
    protect), not refused by the owner in the last 14 days, not on another card. And it must
    cost the season nothing the pool could not give back: the best free agent at his position
    projects within MIN_SEASON_GAIN of him, or he is out for the season (D55). Among those, the
    lowest drop cost; a needed drop also asks MIN_WEEK_GAIN of the week. A player whose game
    starts within LEAD cannot be dropped in time, as the add cannot be made in time."""
    if spots > 0:
        return Drop(None, needed=False, gain=fill.gain)
    after = evaluate(players, slot_counts, fill.player, hole=hole).result
    starting = {a.player.player_id for a in after.assignments if a.player}
    free = []
    for p in players:
        swap = p.player_id == hole.starter_id and p.position == fill.player.position
        if p.slot != BENCH and not swap:
            continue
        if p.player_id in starting or p.lineup_locked or p.roster_locked:
            continue
        if p.kickoff is not None and p.kickoff <= now + LEAD:
            continue
        if p.name.lower() in protected or p.name.lower() in refused or p.player_id in busy:
            continue
        free.append(p)
    qualified, held = [], []
    for p in free:
        season, owned = values.get(p.player_id, (0.0, None))
        level = levels.get(p.position)
        row = Drop(p, True, season=season, owned=owned, level=level)
        replaceable = level is not None and level >= season - MIN_SEASON_GAIN
        (qualified if replaceable or p.player_id in out_for_season else held).append(row)
    if not qualified:
        cheapest = min(held, key=lambda d: drop_cost(d.season, d.owned), default=None)
        info = None
        if cheapest is not None:
            info = {
                "name": cheapest.player.name,
                "season": cheapest.season,
                "band": cheapest.band,
                "level": cheapest.level,
            }
        return Drop(None, True, blocked="no_drop", cheapest=info)
    low = min(drop_cost(d.season, d.owned) for d in qualified)
    close = [d for d in qualified if drop_cost(d.season, d.owned) <= low + DROP_BAND]
    late = datetime.max.replace(tzinfo=fill.deadline.tzinfo)
    choice = max(
        close,
        key=lambda d: (d.player.kickoff or late, -drop_cost(d.season, d.owned)),
    )
    choice.gain = evaluate(
        players, slot_counts, fill.player, drop=choice.player.player_id, hole=hole
    ).gain
    if choice.gain < MIN_WEEK_GAIN:
        choice.blocked = "small_gain"
    return choice


def add_blocked(
    payload: dict[str, Any], espn_team_id: int, players: list[RosterPlayer]
) -> dict | None:
    """Why ESPN would refuse any add for this team now, or None. An IR-slot player whose tag no
    longer allows IR blocks every add until he leaves the slot (done in the app). A league
    acquisition limit the team has reached blocks it too; those field names are not confirmed
    from a capture, so the check is skipped when they are absent."""
    for p in players:
        if p.slot == IR and p.injury_status not in IR_ELIGIBLE:
            return {"kind": "ir_blocked", "player": p.name, "status": p.injury_status}
    limit = ((payload.get("settings") or {}).get("acquisitionSettings") or {}).get(
        "acquisitionLimit"
    )
    team = next((t for t in payload.get("teams", []) if t.get("id") == espn_team_id), {})
    count = (team.get("transactionCounter") or {}).get("acquisitions")
    if isinstance(limit, int) and isinstance(count, int) and 0 <= limit <= count:
        return {"kind": "acq_limit", "limit": limit}
    return None
