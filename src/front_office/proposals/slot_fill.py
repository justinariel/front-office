"""Zero-slot cards (D62): a starting slot that will score 0 gets one free-agent card, in time.

When it runs: on each new league snapshot (enqueue_slot_fill, which makes no ESPN read and queues
nothing for a hole already settled), at the Wednesday 10:00 PT pass after the league's waiver
run, inline in every lineup run, from the kickoff fast path (slot_fill_fast), and after a hole
card fails at ESPN. Nothing here calls a model; the Reviewer looks at a card only when it has
hours to spare.

The ledger is the proposals table. A hole's history is this team's add_drop cards with origin
zero_slot in the same scoring period whose sources[0].zero_slot.key is the hole's key. A hole is
settled by an open card, a card that expired unanswered, one the owner approved or rejected
(D52: final for the event), and one that went through. One more card, with the next-best free
agent, follows a card ESPN or the market voided, never one the owner said no to.
"""

from __future__ import annotations

import logging
import re
import zlib
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from front_office.analysis import holes as H
from front_office.analysis.intel import NFL_REGULAR_WEEKS, bye_teams_or_none
from front_office.db.models import Approval, EspnAccount, Execution, Proposal, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.execution.guards import UNSETTLED
from front_office.jobs.queue import URGENT, enqueue
from front_office.news.kickoff import READ_BUDGET_SECONDS, READ_TIMEOUT
from front_office.optimizer.lineup import optimize
from front_office.projections.ingest import BENCH, RosterPlayer, mark_byes, roster_players
from front_office.proposals.service import ZERO_SLOT
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

IN_FLIGHT = ("open", "approved", "pending")  # cards that may still change a roster
RETRY = frozenset({"stale", "not_applied", "rejected_by_espn"})  # voided by ESPN or the market
MAX_CHAINS = 2
# An approved card that never reached ESPN: an earlier move on the team was unsettled, or its
# job ended before the send, or the account lock never came. Nothing declined its add, and its
# chain is not used up (D64).
NOT_TRIED = frozenset({"blocked", "abandoned", "lock_timeout"})
FIRST_PASS_HOUR = 10  # Wednesday, after the league's waiver run, when the pool is settled
FIRST_PASS_CUTOFF = 22  # a hole whose deadline comes before Wednesday 22:00 is carded at once
QUIET_START, QUIET_END = 22, 7
URGENT_WITHIN = timedelta(hours=12)  # quiet hours give way to a deadline this close
CARD_LEAD = timedelta(minutes=15)  # room for the execution and the start card before the lock
STRUCTURAL = re.compile(r"roster|limit|injured reserve|\bIR\b|full|acquisition", re.I)
ROSTER_FULL = re.compile(r"too many players on (the )?roster", re.I)  # a drop answers it
SEASON_ENDING = re.compile(
    r"season[- ]ending|for the season|rest of the season|out for season|next season", re.I
)


# ---- cards and the ledger ----------------------------------------------------------------


def card_need(p: Proposal | None) -> dict[str, Any]:
    if p is None:
        return {}
    return ((p.sources or [{}])[0] or {}).get("zero_slot") or {}


def card_key(p: Proposal) -> str | None:
    return card_need(p).get("key")


def _item(p: Proposal | None, kind: str) -> dict[str, Any] | None:
    return next((i for i in (p.items if p else []) if i.get("type") == kind), None)


def card_add(p: Proposal | None) -> int | None:
    i = _item(p, "ADD")
    return int(i["player_id"]) if i else None


def card_drop(p: Proposal | None) -> int | None:
    i = _item(p, "DROP")
    return int(i["player_id"]) if i else None


def card_read_at(p: Proposal) -> datetime | None:
    at = ((p.sources or [{}])[0] or {}).get("read_at")
    return datetime.fromisoformat(at) if at else None


def mark(p: Proposal | None) -> tuple[int, str] | None:
    """What the planner saw of a hole's latest card, checked again under the lock."""
    return (p.id, p.status) if p is not None else None


def hole_cards(session, team_id: int, period: int) -> list[Proposal]:
    """This team's zero-slot cards this scoring period, oldest first."""
    return list(
        session.execute(
            select(Proposal)
            .where(
                Proposal.team_id == team_id,
                Proposal.kind == "add_drop",
                Proposal.origin == ZERO_SLOT,
                Proposal.scoring_period == period,
            )
            .order_by(Proposal.id)
        ).scalars()
    )


def live(c: Proposal, now: datetime) -> bool:
    """A card that may still change a roster: in flight, and not an open card past its expiry."""
    return c.status in IN_FLIGHT and (c.status != "open" or c.expires_at > now)


def shares(a: int | None, b: int | None) -> bool:
    """Two zero slots one add can trade between: the same slot, or FLEX and a slot it covers."""
    return a == b or (H.FLEX in (a, b) and {a, b} <= H.FLEX_FAMILY)


def resolve_keys(
    found: list[H.Hole], cards: list[Proposal], rostered: set[int] | frozenset = frozenset()
) -> None:
    """Give each hole the key its cards know it by. A hole keeps its own key when a card has it;
    otherwise an empty slot takes the key of this period's card for the same slot whose hole is
    gone (the owner benched the dead starter, leaving the slot empty), and a dead starter put
    into a slot that was empty takes that slot's card: still the one hole, one line of cards.
    Another starter ruled out in the same slot is a new event with cards of its own (D52), and so
    is a starter put into an empty slot whose card is settled. A card whose add is on our roster
    filled its hole: its key is never given to another.

    A hole whose own card's add is on our roster (`rostered`) was filled by that card: when it
    is still a zero, the add closed another zero it could trade with (two backs on bye, a FLEX),
    and this one is the hole a still-pending card of that other zero is for. It takes that key,
    so the card that still holds is neither withdrawn nor left without its hole."""
    now = datetime.now(UTC)
    keyed = {card_key(c) for c in cards}
    current = {h.key for h in found}
    latest = {card_key(c): c for c in cards}
    done = {k for k, c in latest.items() if card_add(c) in rostered}
    spare = [k for k in dict.fromkeys(card_key(c) for c in reversed(cards)) if k not in current]
    slot_of = {card_key(c): card_need(c).get("slot") for c in cards}
    for h in found:
        if h.key in keyed and h.key not in done:
            continue
        if h.key in keyed:
            fits = [k for k in spare if k not in done and shares(slot_of.get(k), h.slot)]
        else:
            fits = [
                k
                for k in spare
                if k not in done
                and (
                    (
                        slot_of.get(k) == h.slot
                        and (
                            h.starter_id is None
                            or (str(k).startswith("empty:") and live(latest[k], now))
                        )
                    )
                    # A zero may move between RB and FLEX: an empty slot takes a pending card of
                    # the slot it shares, when that card's add can play here.
                    or (
                        h.starter_id is None
                        and shares(slot_of.get(k), h.slot)
                        and live(latest[k], now)
                        and _plays(latest[k], h.slot)
                    )
                )
            ]
            fits.sort(key=lambda k: slot_of.get(k) != h.slot)  # the slot's own card first
        if fits:
            h.key = fits[0]
            spare.remove(fits[0])


def _plays(c: Proposal, slot: int | None) -> bool:
    """The card's add can start in this slot (a card that did not record it: assume so)."""
    slots = (card_need(c).get("add_player") or {}).get("eligible_slots")
    return slots is None or slot in slots


def keyed_cards(session, team_id: int, state: State) -> list[Proposal]:
    """This period's hole cards, with the holes in `state` given the keys their cards know."""
    cards = hole_cards(session, team_id, state.period)
    resolve_keys(state.holes, cards, {p.player_id for p in state.players})
    return cards


@dataclass
class Ledger:
    state: str  # new | open | settled | retry | structural | waiting
    latest: Proposal | None = None
    chains: int = 0
    adds: set[int] = field(default_factory=set)
    seen: int = 0  # earlier versions of the latest card that reached Discord
    # The latest card's add was never declined: ESPN wanted room for it (a full roster), or it
    # was not sent while ESPN would refuse every add. The next card may offer it again.
    keep_add: bool = False


def _reconciliation(session, p: Proposal) -> dict[str, Any]:
    """The record of this card's latest execution."""
    row = session.execute(
        select(Execution.reconciliation)
        .join(Approval, Approval.id == Execution.authorization_ref)
        .where(Approval.proposal_id == p.id, Execution.authorization_kind == "exact_move")
        .order_by(Execution.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    return row or {}


def _refusal(session, p: Proposal) -> list[str]:
    """ESPN's words when it refused this card's execution."""
    messages = _reconciliation(session, p).get("messages") or []
    return [str(m) for m in (messages if isinstance(messages, list) else [messages])]


def structural(messages: list[str]) -> bool:
    """A refusal about the roster, not the player: another free agent would be refused too. A
    full roster is not one: the same add with a drop goes through."""
    return any(STRUCTURAL.search(m) and not ROSTER_FULL.search(m) for m in messages)


def _unsettled(session, execution_id: int) -> bool:
    ex = session.get(Execution, int(execution_id))
    return ex is not None and ex.state in UNSETTLED


def ledger_for(session, cards: list[Proposal], now: datetime, posts: bool = False) -> Ledger:
    """Where a hole stands, from its cards (one hole's, oldest first). `posts`: cards go to
    Discord, so one with no message there is one the owner never saw."""
    if not cards:
        return Ledger("new")
    latest = cards[-1]
    untried = {
        c.proposal_key
        for c in cards
        if c.status == "stale" and _reconciliation(session, c).get("reason") in NOT_TRIED
    }
    chains = len({c.proposal_key for c in cards} - untried)
    adds = {a for a in (card_add(c) for c in cards) if a}
    seen = sum(
        1 for c in cards[:-1] if c.proposal_key == latest.proposal_key and c.discord_message_id
    )
    status = latest.status
    if status == "open":
        # An open card past its expiry settles the hole too: silence is not answered by another.
        # One never posted was never seen, so its expiry settles nothing.
        if latest.expires_at > now:
            state = "open"
        else:
            state = "retry" if posts and latest.discord_message_id is None else "settled"
    elif status == "withdrawn":
        state = "new"  # the slot was filled, then emptied again: the zero is back
    elif status in RETRY:
        said = _refusal(session, latest) if status == "rejected_by_espn" else []
        record = _reconciliation(session, latest) if status == "stale" else {}
        keep_add = any(ROSTER_FULL.search(m) for m in said) or (
            record.get("reason") in NOT_TRIED | {"add_blocked"}
        )
        blocker = record.get("blocker") if record.get("reason") == "blocked" else None
        if blocker is not None and _unsettled(session, blocker):
            state = "waiting"  # approved, and held until the move in its way settles (D64)
        elif structural(said):
            state = "structural"
        else:
            state = "retry" if chains < MAX_CHAINS else "settled"
    else:  # approved, shadow, executed, blocked, rejected, expired
        state = "settled"
    return Ledger(state, latest, chains, adds, seen, keep_add if status in RETRY else False)


def league_teams(session, league_id: int) -> dict[int, str]:
    """Our teams in this league, id -> name."""
    rows = session.execute(select(Team).where(Team.league_id == league_id)).scalars()
    return {t.id: t.team_name for t in rows}


def in_flight(session, team_ids, now: datetime) -> list[Proposal]:
    """Add/drop and waiver cards of these teams that may still change a roster."""
    rows = session.execute(
        select(Proposal).where(
            Proposal.team_id.in_(list(team_ids)),
            Proposal.kind.in_(("add_drop", "waiver")),
            Proposal.status.in_(IN_FLIGHT),
        )
    ).scalars()
    return [p for p in rows if p.status != "open" or p.expires_at > now]


def still_open_for(
    session,
    team_id: int,
    period: int,
    key: str,
    expect: tuple | None,
    add_id: int,
    drop_id: int | None = None,
) -> bool:
    """Run under the card lock in the creating transaction: the hole's latest card is still the
    one the planner saw, and no card of our teams in this league took the add, nor one of this
    team its drop, meanwhile. A league-wide lock serializes our two teams, so they never card
    the same free agent."""
    team = session.get(Team, team_id)
    session.execute(
        text("select pg_advisory_xact_lock(hashtext(:league), hashtext('zero_slot'))"),
        {"league": str(team.league_id)},
    )
    cards = [c for c in hole_cards(session, team_id, period) if card_key(c) == key]
    latest = cards[-1] if cards else None
    if mark(latest) != (tuple(expect) if expect else None):
        return False
    now = datetime.now(UTC)
    for c in in_flight(session, league_teams(session, team.league_id), now):
        if latest is not None and c.id == latest.id:
            continue
        if card_add(c) == add_id:
            return False
        if drop_id is not None and c.team_id == team_id and card_drop(c) == drop_id:
            return False
    return True


def withdraw_filled(
    session,
    team_id: int,
    channel_id: int | None,
    state: State,
    now: datetime,
    read_at: datetime | None = None,
) -> list[tuple[int, int, str]]:
    """Open hole cards whose hole is gone (the owner filled it in the app, or a lineup move did)
    become 'withdrawn'. Returns the card edits to make once this commits. A withdrawn card does
    not settle the hole: the zero can come back. A bye card stays while no source can say who
    is on bye: missing data is not a filled slot. A card made from a read that began after this
    one (`read_at`) stands: an older read cannot say its hole is gone."""
    edits = []
    keys = {h.key for h in state.holes}
    for c in hole_cards(session, team_id, state.period):
        if c.status != "open" or c.expires_at <= now or card_key(c) in keys:
            continue
        if state.byes is None and card_need(c).get("reason") == "on bye":
            continue
        made = card_read_at(c)
        if read_at is not None and made is not None and made > read_at:
            continue
        c.status = "withdrawn"
        if channel_id and c.discord_message_id:
            head = (c.reasoning or "").split("\n")[0]
            label = card_need(c).get("label") or "the slot"
            edits.append(
                (channel_id, c.discord_message_id, f"{head}\nNo longer needed: {label} is filled.")
            )
    session.flush()
    return edits


def apply_edits(edits: list[tuple[int, int, str]]) -> None:
    from front_office.chat.cards import update_card

    for channel_id, message_id, content in edits:
        try:
            update_card(channel_id, message_id, content)
        except Exception as e:  # noqa: BLE001 - the card's record already says withdrawn
            log.warning("withdrawn card %s not edited: %r", message_id, e)


# ---- the holes in a read -------------------------------------------------------------------


@dataclass
class State:
    players: list[RosterPlayer]
    slots: dict
    holes: list[H.Hole]
    kickoffs: dict[str, datetime]
    byes: set[str] | None  # None: no source can say this week
    season: int
    period: int


def cached_kickoffs_map(session, season: int, period: int) -> dict[str, datetime]:
    """This week's kickoffs as last cached, whatever their age: no network here."""
    row = get_setting(session, f"kickoffs:{season}:{period}") or {}
    return {k: datetime.fromisoformat(v) for k, v in (row.get("map") or {}).items()}


def hole_state(session, espn_team_id: int, payload: dict[str, Any], now: datetime) -> State:
    """The holes in this read, from what is cached (no network): research verdicts, byes and
    kickoffs marked on the players, then the optimizer's best lineup."""
    from front_office.news.verdicts import apply_to_players

    season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    players = roster_players(payload, espn_team_id)
    apply_to_players(session, players)
    ko = cached_kickoffs_map(session, season, period)
    for p in players:
        p.kickoff = ko.get(p.nfl_team)
    byes = bye_teams_or_none(session, season, period, fetch=False)
    mark_byes(players, byes or set())
    slots = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
    found = H.holes(optimize(players, slots), now)
    return State(players, slots, found, ko, byes, season, period)


def first_pass(now: datetime, tz: ZoneInfo) -> datetime:
    """This NFL week's Wednesday 10:00 local: the week runs Tuesday through Monday."""
    local = now.astimezone(tz)
    tuesday = (local - timedelta(days=(local.weekday() - 1) % 7)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return tuesday + timedelta(days=1, hours=FIRST_PASS_HOUR)


def waits(hole: H.Hole, now: datetime, tz: ZoneInfo) -> str | None:
    """Why a hole's first card is not due yet, or None. A hole that exists at the period flip is
    first carded at the Wednesday pass, after the waiver run settles the pool, unless its deadline
    comes before Wednesday 22:00; later holes at once. Quiet hours 22:00 to 7:00 hold a card
    unless the deadline is within 12 hours."""
    soon = hole.deadline is not None and hole.deadline - now <= URGENT_WITHIN
    wednesday = first_pass(now, tz)
    if now < wednesday:
        cutoff = wednesday.replace(hour=FIRST_PASS_CUTOFF)
        if hole.deadline is None or hole.deadline >= cutoff:
            return "wednesday"
    hour = now.astimezone(tz).hour
    if (hour >= QUIET_START or hour < QUIET_END) and not soon:
        return "quiet"
    return None


# ---- the snapshot hook ---------------------------------------------------------------------


def enqueue_slot_fill(
    session,
    team: Team,
    payload: dict[str, Any],
    now: datetime | None = None,
    read_at: datetime | None = None,
) -> tuple[State, list[tuple[int, int, str]]]:
    """On a new snapshot: withdraw hole cards whose hole is gone, and queue a fill when a
    fixable hole is unsettled and its first card is due. No ESPN read: a settled hole costs
    nothing. Returns the holes (players marked) and the card edits to make after the caller
    commits. `read_at`: when the read behind `payload` began."""
    now = now or datetime.now(UTC)
    state = hole_state(session, team.espn_team_id, payload, now)
    cards = keyed_cards(session, team.id, state)
    edits = withdraw_filled(session, team.id, team.discord_channel_id, state, now, read_at)
    tz = ZoneInfo(get_settings().timezone)
    notes = get_setting(session, _notes_key(team.id, state.season, state.period), {}) or {}
    posts = bool(team.discord_channel_id and get_settings().discord_bot_token)
    work = quiet = False
    again: int | None = None  # a card to post again: not held to the hour's one fill
    for h in state.holes:
        if not h.fixable:
            continue
        led = ledger_for(session, [c for c in cards if card_key(c) == h.key], now, posts)
        # A card whose post failed is posted again by a fill, in the hours a first card would be.
        unposted = led.state == "open" and posts and led.latest.discord_message_id is None
        if not (
            unposted
            or led.state in ("new", "retry")
            or (led.state == "structural" and "structural" not in _kinds(notes.get(h.key)))
        ):
            continue
        wait = waits(h, now, tz)
        work = work or wait is None
        quiet = quiet or wait == "quiet"
        if unposted and wait is None:
            again = led.latest.id
    if work:
        _queue_fill(session, team.slug, state, now, again=again)
    elif quiet:
        defer(session, team.slug, state, now, tz)
    return state, edits


def _queue_fill(
    session,
    slug: str,
    state: State,
    at: datetime,
    run_at: datetime | None = None,
    again: int | None = None,
):
    key = f"slot_fill:{slug}:{state.season}-{state.period}:{at:%Y%m%dT%H}"
    if again is not None:  # a card whose post failed: each snapshot may post it again
        key += f":post-{again}-{at:%M}"
    enqueue(
        session,
        "slot_fill",
        {"slug": slug},
        idempotency_key=key,
        priority=URGENT,
        run_at=run_at,
        deadline=(run_at or at) + timedelta(minutes=30),
        max_attempts=2,
    )


def defer(session, slug: str, state: State, now: datetime, tz: ZoneInfo) -> datetime:
    """A hole found in quiet hours is carded at 7:00, by a fill queued for then: no snapshot
    may come before the deadline to queue it."""
    local = now.astimezone(tz)
    morning = local.replace(hour=QUIET_END, minute=0, second=0, microsecond=0)
    if local.hour >= QUIET_END:
        morning += timedelta(days=1)
    at = morning.astimezone(UTC)
    _queue_fill(session, slug, state, at, run_at=at)
    return at


# ---- the fill ------------------------------------------------------------------------------


def _notes_key(team_id: int, season: int, period: int) -> str:
    return f"zero_slot_note:{team_id}:{season}:{period}"


def _kinds(said: Any) -> list[str]:
    """The kinds of line already posted for a hole this week."""
    if isinstance(said, list):
        return said
    return [said] if said else []


def _note(team: dict[str, Any], season: int, period: int, hole: H.Hole, kind: str, body: str):
    """One info line per hole and kind per week, in the team channel: a kind said once is not
    said again that week, whatever came between."""
    settings = get_settings()
    key = _notes_key(team["id"], season, period)
    with session_scope() as s:
        if kind in _kinds((get_setting(s, key, {}) or {}).get(hole.key)):
            return
    line = f"{hole.label} scores 0: {hole.why()}. {body}"
    if team["channel_id"] and settings.discord_bot_token:
        from front_office.chat.cards import log_channel_post
        from front_office.chat.surface import post_message

        nonce = f"zs{team['id']}-{period}-{zlib.crc32((hole.key + kind).encode()):x}"
        post_message(settings.discord_bot_token, team["channel_id"], line, role="gm", nonce=nonce)
        log_channel_post(team["channel_id"], line, role="gm")
    with session_scope() as s:
        notes = dict(get_setting(s, key, {}) or {})
        notes[hole.key] = sorted(set(_kinds(notes.get(hole.key))) | {kind})
        set_setting(s, key, notes)


def _ops_once(key: str, line: str) -> None:
    with session_scope() as s:
        if get_setting(s, key):
            return
        set_setting(s, key, datetime.now(UTC).isoformat())
    try:
        from front_office.chat.cards import post_ops

        post_ops(line)
    except Exception as e:  # noqa: BLE001
        log.warning("ops note failed: %r", e)


def _refresh_week_data(season: int, period: int, fast: bool = False) -> None:
    """Kickoffs and the season schedule for the fill, read with no database session held and
    then cached, so hole_state (which never reads the network) sees this week. The kickoff lane
    (`fast`) reads kickoffs only when none are cached, and never the season schedule."""
    from front_office.analysis.intel import fetch_pro_schedule
    from front_office.espn.scoreboard import kickoffs

    with session_scope() as s:
        ko_row = get_setting(s, f"kickoffs:{season}:{period}")
        have_schedule = bool((get_setting(s, f"pro_schedule:v2:{season}") or {}).get("value"))
    fresh = ko_row and datetime.fromisoformat(ko_row["at"]) > datetime.now(UTC) - timedelta(hours=1)
    ko = {} if fresh or (fast and ko_row) else kickoffs(season, period)
    schedule = None
    if not have_schedule and not fast:
        try:
            schedule = fetch_pro_schedule(season)
        except Exception as e:  # noqa: BLE001 - the kickoff map is the fallback
            log.warning("pro schedule unavailable: %r", e)
    if not ko and not schedule:
        return
    at = datetime.now(UTC).isoformat()
    with session_scope() as s:
        if ko:
            set_setting(
                s,
                f"kickoffs:{season}:{period}",
                {"at": at, "map": {k: v.isoformat() for k, v in ko.items()}},
            )
        if schedule:
            set_setting(s, f"pro_schedule:v2:{season}", {"at": at, "value": schedule})


def _out_for_season(verdicts: dict[int, dict[str, Any]]) -> set[int]:
    """Players our research has out for the season (D55): no rest-of-season role to protect."""
    from front_office.news.verdicts import UNAVAILABLE

    out = set()
    for pid, v in verdicts.items():
        said = f"{v.get('expected_return') or ''} {v.get('reason') or ''}"
        if (v.get("availability") or "").lower() in UNAVAILABLE and SEASON_ENDING.search(said):
            out.add(pid)
    return out


def settled_outcome(led: Ledger) -> dict[str, Any]:
    p = led.latest
    add = (_item(p, "ADD") or {}).get("name")
    kind = {
        "open": "open",
        "rejected": "passed",
        "expired": "expired",
        "approved": "approved",
        "pending": "approved",
        "shadow": "shadow",
        "executed": "executed",
        "withdrawn": "withdrawn",
    }.get(p.status, "failed")
    if p.status == "open" and p.expires_at <= datetime.now(UTC):
        kind = "expired"
    # A card filed minutes ago with no message: its post failed (a fresh one may be posting).
    filed = p.created_at and p.created_at < datetime.now(UTC) - timedelta(minutes=2)
    if p.status == "open" and p.discord_message_id is None and filed:
        if get_settings().discord_bot_token:
            kind = "unposted" if kind == "open" else "never_posted"
    return {"kind": kind, "proposal_id": p.id, "add": add}


def outcome_line(o: dict[str, Any]) -> str:
    """What the inline fill did for a hole, in one line for the lineup post (D62). It says what
    happened; it never promises anything."""
    n, add = o.get("proposal_id"), o.get("add")
    return {
        "card": f"Free-agent card #{n} ({add}) is up.",
        "open": f"Free-agent card #{n} ({add}) is up.",
        "passed": f"You passed on card #{n}.",
        "expired": f"Card #{n} ({add}) expired unanswered.",
        "unposted": f"Card #{n} ({add}) is not posted yet: its Discord post failed.",
        "never_posted": f"Card #{n} ({add}) was never posted: its Discord post failed.",
        "approved": f"Card #{n} ({add}) is approved.",
        "shadow": f"Card #{n} ({add}) was approved in shadow mode; nothing was sent.",
        "executed": f"Card #{n} ({add}) went through.",
        "failed": f"Card #{n} ({add}) did not go through.",
        "waiting": f"Card #{n} ({add}) is approved and waits on an earlier move on this team.",
        "withdrawn": f"Card #{n} ({add}) was withdrawn: the slot was filled.",
        "none": "No free agent can fill it before kickoff.",
        "wednesday": "The free-agent card comes Wednesday after waivers.",
        "quiet": "The free-agent check runs at 7am.",
        "locked": "That game has started; the slot stays at 0.",
        "too_late": "That game kicks off too soon for a free-agent add; the slot stays at 0.",
        "pool_waivers": "No free agent can be added yet: the pool is on waivers.",
    }.get(o["kind"], o.get("text") or "No free-agent card is possible; see the note.")


def _covering(
    hole: H.Hole,
    own: list[Proposal],
    entries: dict[int, dict[str, Any]],
    state: State,
    now: datetime,
    tz: ZoneInfo,
    players: list[RosterPlayer] | None = None,
) -> tuple[Proposal, str] | None:
    """A card of this team already in flight whose add fills the hole in time: a free-agent add,
    or a pending claim that processes at this week's waiver run, before the hole's deadline."""
    for c in own:
        e = entries.get(card_add(c) or -1)
        if c.origin == ZERO_SLOT or e is None or e.get("status") not in ("FREEAGENT", "WAIVERS"):
            continue
        if c.kind == "waiver":
            wednesday = first_pass(now, tz)
            if now >= wednesday or (hole.deadline is not None and hole.deadline <= wednesday):
                continue
        cand = H.candidate(e, state.season, state.period, state.kickoffs)
        if cand.kickoff is None or cand.kickoff <= now + H.LEAD:
            continue
        ev = H.evaluate(players or state.players, state.slots, cand, drop=card_drop(c), hole=hole)
        if ev.fills:
            return c, cand.name
    return None


def fill_zero_slots(
    slug: str,
    payload: dict[str, Any] | None = None,
    read_at: datetime | None = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Recompute the holes and post a card for each one that is fixable, unsettled and due:
    the fill (holes.pick_fill), the drop (holes.pick_drop), then propose_add_drop. ESPN is read
    with no session held; `payload` reuses a read the caller just made. `fast`: the kickoff
    lane, no Reviewer. Returns each hole's outcome."""
    settings = get_settings()
    tz = ZoneInfo(settings.timezone)
    with session_scope() as session:
        row = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, row.account_id)
        cookies = espn_cookies(session, Vault(settings.secret_key), account.name)
        team = {
            "id": row.id,
            "league_id": row.league_id,
            "espn_team_id": row.espn_team_id,
            "channel_id": row.discord_channel_id,
        }
    # The kickoff lane holds up every status check while this runs: its reads have the status
    # check's budget, and its row waits are short (D59).
    budget = {"timeout": READ_TIMEOUT, "total_seconds": READ_BUDGET_SECONDS} if fast else {}
    with EspnReadClient(settings.espn_reads_base, settings.season, cookies, **budget) as reads:
        return _fill(slug, team, reads, payload, read_at, fast, tz)


def _short_waits(session, fast: bool) -> None:
    if fast:
        session.execute(text("SET LOCAL lock_timeout = '5s'"))


def _fill(
    slug: str,
    team: dict[str, Any],
    reads: EspnReadClient,
    payload: dict[str, Any] | None,
    read_at: datetime | None,
    fast: bool,
    tz: ZoneInfo,
) -> dict[str, Any]:
    from front_office.proposals.roster import (
        playbook_names,
        propose_add_drop,
        refused_drop,
        refused_moves,
    )

    if payload is None:
        read_at = datetime.now(UTC)
        payload = reads.league(team["league_id"])
    now = datetime.now(UTC)
    read_at = read_at or now
    season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    _refresh_week_data(season, period, fast)
    posts = bool(team["channel_id"] and get_settings().discord_bot_token)
    with session_scope() as session:
        _short_waits(session, fast)
        state = hole_state(session, team["espn_team_id"], payload, now)
        cards = keyed_cards(session, team["id"], state)
        edits = withdraw_filled(session, team["id"], team["channel_id"], state, now, read_at)
        plans = {
            h.key: ledger_for(session, [c for c in cards if card_key(c) == h.key], now, posts)
            for h in state.holes
        }
        ours = league_teams(session, team["league_id"])
        flights = in_flight(session, ours, now)
        protected = playbook_names(slug, "Untouchables") | playbook_names(
            slug, "Handcuffs to protect"
        )
        refused = refused_moves(session, team["id"])
        from front_office.news.verdicts import latest_verdicts

        gone = _out_for_season(latest_verdicts(session, [p.player_id for p in state.players]))
    apply_edits(edits)
    if state.byes is None and 1 <= period <= NFL_REGULAR_WEEKS:
        _ops_once(
            f"byes_unknown:{season}:{period}",
            f"Week {period}: no NFL schedule and no full kickoff map, so starters on bye are "
            "not found as zero slots this week.",
        )
    # A refusal holds until ESPN's tag changes (D52): compare ESPN's tag, not a research OUT.
    roster = [
        {
            "name": p.name,
            "injury_status": (p.research_out or {}).get("espn_status") or p.injury_status,
        }
        for p in state.players
    ]
    refused_names = {p.name.lower() for p in state.players if refused_drop(p.name, refused, roster)}

    outcomes: list[dict[str, Any]] = []
    todo: list[H.Hole] = []
    for h in state.holes:
        led = plans[h.key]
        base = {"key": h.key, "label": h.label, "why": h.why()}
        if not h.fixable:
            outcomes.append({**base, "kind": "locked" if h.locked else "too_late"})
        elif led.state == "settled":
            outcomes.append({**base, **settled_outcome(led)})
        elif led.state == "waiting":
            outcomes.append({**base, **settled_outcome(led), "kind": "waiting"})
        elif led.state == "structural":
            msg = "; ".join(_refusal_text(led.latest))
            _note(
                team,
                season,
                period,
                h,
                "structural",
                f"ESPN refused card #{led.latest.id}'s "
                f"add ({msg or 'no reason given'}); no other free-agent card for it this week.",
            )
            outcomes.append(
                {**base, "kind": "note", "text": f"ESPN refused card #{led.latest.id}."}
            )
        elif (led.state != "open" or _unposted(led, posts)) and waits(h, now, tz):
            outcomes.append({**base, "kind": waits(h, now, tz)})
        else:
            todo.append(h)
    if any(o["kind"] == "quiet" for o in outcomes):
        with session_scope() as session:  # what the post says ("after 7am") is then true
            _short_waits(session, fast)
            defer(session, slug, state, now, tz)
    if not todo:
        return {"holes": outcomes}

    def done(h: H.Hole, kind: str, **extra) -> None:
        outcomes.append({"key": h.key, "label": h.label, "why": h.why(), "kind": kind, **extra})

    blocked = H.add_blocked(payload, team["espn_team_id"], state.players)
    if blocked:
        body = blocked_line(blocked)
        for h in todo:
            # Said beside a posted card too: approving it now would be refused at ESPN.
            _note(team, season, period, h, blocked["kind"], body)
            if plans[h.key].state == "open" and not _unposted(plans[h.key], posts):
                done(h, **settled_outcome(plans[h.key]))
                continue
            done(h, "note", text="No free-agent card: " + body)
        return {"holes": outcomes}

    own = [c for c in flights if c.team_id == team["id"]]
    lookup = {card_add(plans[h.key].latest) for h in todo if plans[h.key].state == "open"}
    lookup |= {card_add(c) for c in own if c.origin != ZERO_SLOT}
    lookup.discard(None)
    entries = {}
    if lookup:
        found = reads.player_entries(team["league_id"], period, sorted(lookup))
        entries = {int(e["player"]["id"]): e for e in found}
    # A Personnel card whose post failed is never approved as it stands: it holds no roster
    # spot. A hole card's is posted again as filed, or replaced (which frees its spot below).
    holds = [
        c
        for c in own
        if c.status != "open" or c.discord_message_id or not posts or c.origin == ZERO_SLOT
    ]
    add_only = sum(1 for c in holds if card_add(c) and not card_drop(c))
    spots = H.open_spots(state.players, state.slots, add_only)
    bench = [p.position for p in state.players if p.slot == BENCH]
    # A run with more holes than open spots needs a drop for some: read the bench positions'
    # pools, so each drop's replacement level is read rather than assumed.
    pool = H.merge_pool(
        *(
            reads.free_agents(team["league_id"], period, [s], H.POOL_LIMIT)
            for s in H.pool_slots([h.slot for h in todo], state.slots, spots < len(todo), bench)
        )
    )
    levels = H.replacement_levels(pool, season, period)
    values = H.roster_values(payload, team["espn_team_id"])
    busy = {i for c in own for i in (card_add(c), card_drop(c)) if i}
    excluded = {a for a in (card_add(c) for c in own) if a}
    others = {
        card_add(c): ours[c.team_id] for c in flights if c.team_id != team["id"] and card_add(c)
    }
    # Each card is planned on the roster the cards before it leave: two zeros one add could
    # close are then two cards with two adds, never one add counted twice. The starter a card
    # benches is not another card's drop: that drop would hold only if the first card did. The
    # plan starts from the best lineup as set, so later solves keep the ties state.holes saw.
    players = H.as_set(state.players, optimize(state.players, state.slots))
    # A drop sits on ESPN's bench: a playable player the owner starts would leave a slot empty
    # until the start card is tapped (one who cannot play leaves a slot that scores 0 anyway).
    # The hole's own starter is still swapped (a D/ST on bye).
    espn_starting = {p.player_id for p in state.players if p.slot != BENCH and p.playable}

    def replaced(h: H.Hole) -> set[int]:
        return {h.starter_id} if h.starter_id is not None else set()

    used: set[int] = set()  # in-flight cards already covering a hole this run: one hole each
    for h in todo:
        led = plans[h.key]
        free_busy, free_spot = busy, spots
        skip = excluded | led.adds
        if led.state == "retry" and (led.latest.status == "open" or led.keep_add):
            # It expired unseen, ESPN wanted room for it, or it waited on a block: its add was
            # never declined (pick_fill skips one too late, and a drop makes room).
            skip = excluded | (led.adds - {card_add(led.latest)})
        if led.state == "open":
            e = entries.get(card_add(led.latest))
            in_pool = e is None or e.get("status") == "FREEAGENT"
            unposted = _unposted(led, posts)
            if in_pool and unposted and e is not None:
                # Its post failed: the same card is posted again under its own nonce, unless it
                # has no time left to be answered (by the clock now, not the plan's).
                late = led.latest.expires_at <= datetime.now(UTC) + (H.LEAD - CARD_LEAD)
                out = None if late else _repost(slug, led.latest, e, payload, read_at, fast)
                if not late and (out is None or out["kind"] == "card"):
                    done(h, **(out or _after_race(team["id"], period, h, led.latest)))
                    players = _planned_open(players, led.latest, e, h, state)
                    busy = busy | replaced(h)
                    continue
                # Too late, or refused as it stands (its drop left the roster, say): the owner
                # never saw it, so a card planned on this read replaces it. Its add stays a
                # candidate unless the add itself is what plays too soon: when the drop does,
                # pick_drop now skips that drop, so the replacement is never the same card.
                was = card_drop(led.latest)
                d = next((p for p in state.players if p.player_id == was), None)
                drop_late = was is not None and (
                    d is None or (d.kickoff is not None and d.kickoff <= now + H.LEAD)
                )
                if not late or drop_late:
                    skip = skip - {card_add(led.latest)}
                free_busy = busy - {card_add(led.latest), card_drop(led.latest)}
                free_spot = spots + (0 if card_drop(led.latest) else 1)
            # Still in the pool (or not looked up): the open card stands. Gone: one supersede of
            # a card the owner saw (an unseen one is replaced as often as it must be), which
            # frees what the card it replaces was holding.
            elif in_pool or (not unposted and (led.seen if posts else led.latest.version > 1)):
                done(h, **settled_outcome(led))
                if in_pool and e is not None:  # an add still to be had is planned as made
                    players = _planned_open(players, led.latest, e, h, state)
                    busy = busy | replaced(h)
                continue
            else:
                free_busy = busy - {card_add(led.latest), card_drop(led.latest)}
                free_spot = spots + (0 if card_drop(led.latest) else 1)
        # Only a card the owner can see covers a hole (an unposted Personnel card is not reposted).
        mine = [c for c in own if c.id not in used and (c.discord_message_id or not posts)]
        covering = _covering(h, mine, entries, state, now, tz, players)
        if covering:
            c, name = covering
            used.add(c.id)  # its add closes this zero, and is planned as made
            players = _planned_open(players, c, entries[card_add(c)], h, state)
            busy = busy | replaced(h)
            _note(
                team,
                season,
                period,
                h,
                "covered",
                f"Card #{c.id}'s add ({name}) covers {h.label} this week.",
            )
            done(h, "note", text=f"Card #{c.id}'s add ({name}) covers it.")
            continue
        fill = H.pick_fill(
            h,
            players,
            state.slots,
            pool,
            season=season,
            period=period,
            kickoffs=state.kickoffs,
            byes=state.byes or set(),
            now=now,
            excluded=skip,
            others=others,
        )
        if fill is None:
            if any(e.get("status") == "FREEAGENT" for e in pool):
                _note(
                    team, season, period, h, "no_fill", "No free agent can fill it before kickoff."
                )
                done(h, "none")
            else:  # the pool is still on waivers: nothing to say or record yet
                done(h, "pool_waivers")
            continue
        drop = H.pick_drop(
            h,
            fill,
            players,
            state.slots,
            spots=free_spot,
            values=values,
            levels=levels,
            protected=protected,
            refused=refused_names,
            busy=free_busy | (espn_starting - replaced(h)),
            out_for_season=gone,
            now=now,
        )
        if drop.blocked == "no_drop":
            c = drop.cheapest
            role = (
                f"Every bench player has a rest-of-season role (cheapest: {c['name']}, "
                f"{c['season']:.0f}, {c['band']})."
                if c
                else "Every bench player is protected in the playbook, on another card, or "
                "plays too soon to drop."
            )
            say = f"add {fill.player.name}, drop {c['name'] if c else '<player>'}"
            body = (
                f"Best free agent {fill.player.name} ({fill.player.projection:.1f}). {role} "
                f"Say '{say}' and the GM posts it."
            )
            _note(team, season, period, h, "no_drop", body)
            done(h, "note", text="No free-agent card: " + role)
            continue
        if drop.blocked == "small_gain":
            body = (
                f"Best free agent {fill.player.name} adds {drop.gain:.1f}, too little to drop "
                "a player for."
            )
            _note(team, season, period, h, "small_gain", body)
            done(h, "note", text="No free-agent card: " + body)
            continue
        kicks = [fill.deadline, drop.player.kickoff if drop.player else None]
        expires_at = min(k for k in kicks if k) - CARD_LEAD
        if expires_at <= now + (H.LEAD - CARD_LEAD):  # never a card with no time to answer it
            done(h, "too_late")
            continue
        need = {
            **h.need(),
            "gain": drop.gain,
            "add_kickoff": fill.player.kickoff.isoformat(),
            "add_player": _as_need(fill.player),
            "start": fill.start,
            "level": drop.level,
            "drop_out_for_season": bool(drop.player and drop.player.player_id in gone),
            "passed_over": fill.passed_over,
        }
        why = [f"{h.label} scores 0 as set: {h.why()}."]
        why.append(
            f"{fill.player.name} adds {drop.gain:.1f} to this week's lineup, the most among free "
            "agents who fill the slot and play in time."
        )
        if drop.player is None:
            why.append("A roster spot is open; nothing is dropped.")
        elif need["drop_out_for_season"]:
            why.append(f"{drop.player.name} is out for the season (our research).")
        else:
            why.append(
                f"{drop.player.name} is replaceable: free-agent {drop.player.position}s project "
                f"up to {drop.level:.0f} for the season against {drop.season:.0f}."
            )
        need["reasons"] = why  # the thread's detail, again if the post must be made again
        drop_id = drop.player.player_id if drop.player else None
        out = propose_add_drop(
            slug,
            None,
            None,
            why,
            review_it=not fast,
            payload=payload,
            read_at=read_at,
            add_entry=fill.entry,
            drop_id=drop_id,
            need=need,
            expires_at=expires_at,
            origin=ZERO_SLOT,
            expect=mark(led.latest),
            fast=fast,
        )
        if out.get("ok"):
            done(h, "card", proposal_id=out.get("proposal_id"), add=fill.player.name)
            taken = {fill.player.player_id} | ({drop_id} if drop_id else set()) | replaced(h)
            busy = free_busy | taken
            excluded.add(fill.player.player_id)
            spots = free_spot - (0 if drop.needed else 1)
            players = H.placed(players, fill.player, h, drop_id)
        elif out.get("outcome") == "settled":
            done(h, **_after_race(team["id"], period, h, led.latest, fill.player.name))
        else:
            done(h, "note", text=f"No free-agent card: {out.get('reason')}.")
    return {"holes": outcomes}


def blocked_line(blocked: dict[str, Any]) -> str:
    """Why ESPN refuses every add for the team now, and what clears it."""
    if blocked["kind"] == "ir_blocked":
        who = blocked["player"]
        return (
            f"ESPN refuses every add while {who} sits in the IR slot tagged "
            f"{blocked['status']}; move {who} off IR in the ESPN app and the free-agent card "
            "can follow."
        )
    return f"The team is at the league's acquisition limit ({blocked['limit']})."


def _unposted(led: Ledger, posts: bool) -> bool:
    """The hole's open card never reached Discord: the owner has not seen it."""
    return posts and led.state == "open" and led.latest.discord_message_id is None


def _as_need(p: RosterPlayer) -> dict[str, Any]:
    """The add as a card records it, so a later read can ask whether the add still fills it."""
    return {
        "id": p.player_id,
        "name": p.name,
        "position": p.position,
        "nfl_team": p.nfl_team,
        "eligible_slots": p.eligible_slots,
        "projection": p.projection,
    }


def add_from_need(need: dict[str, Any], kickoffs: dict[str, datetime]) -> RosterPlayer | None:
    q = need.get("add_player")
    if not q:
        return None
    return RosterPlayer(
        player_id=int(q["id"]),
        name=q["name"],
        position=q["position"],
        nfl_team=q["nfl_team"],
        slot=BENCH,
        eligible_slots=[int(s) for s in q["eligible_slots"]],
        projection=q["projection"],
        injury_status="ACTIVE",
        lineup_locked=False,
        kickoff=kickoffs.get(q["nfl_team"]),
    )


def _planned_open(
    players: list[RosterPlayer], card: Proposal, entry: dict[str, Any], h: H.Hole, state: State
) -> list[RosterPlayer]:
    """The roster with an open card for this hole made, for the holes planned after it."""
    add = H.candidate(entry, state.season, state.period, state.kickoffs)
    return H.placed(players, add, h, card_drop(card))


def _repost(
    slug: str,
    card: Proposal,
    entry: dict[str, Any],
    payload: dict[str, Any],
    read_at: datetime,
    fast: bool,
) -> dict[str, Any] | None:
    """Post an open hole card whose first post failed, as it stands. None: another worker
    changed the hole's cards meanwhile."""
    from front_office.proposals.roster import propose_add_drop

    need = card_need(card)
    out = propose_add_drop(
        slug,
        None,
        None,
        need.get("reasons") or [f"{need.get('label')} scores 0 as set: {need.get('why')}."],
        review_it=False,
        payload=payload,
        read_at=read_at,
        add_entry=entry,
        drop_id=card_drop(card),
        need=need,
        expires_at=card.expires_at,
        origin=ZERO_SLOT,
        expect=mark(card),
        fast=fast,
    )
    if out.get("outcome") == "settled":
        return None
    if not out.get("ok"):
        why = out.get("reason")
        return {"kind": "note", "text": f"Card #{card.id} could not be posted: {why}."}
    add = (_item(card, "ADD") or {}).get("name")
    return {"kind": "card", "proposal_id": out.get("proposal_id"), "add": add}


def _after_race(
    team_id: int, period: int, h: H.Hole, seen: Proposal | None, add: str | None = None
) -> dict[str, Any]:
    """What a hole has after another worker carded it, or carded our add, while this run
    planned: its card as it now stands, read again."""
    with session_scope() as s:
        cards = [c for c in hole_cards(s, team_id, period) if card_key(c) == h.key]
        if cards and mark(cards[-1]) != mark(seen):
            return settled_outcome(ledger_for(s, cards, datetime.now(UTC)))
    who = f"{add} or the drop is" if add else "its add or drop is"
    return {"kind": "note", "text": f"No free-agent card this run: {who} on another of our cards."}


def _refusal_text(p: Proposal | None) -> list[str]:
    if p is None:
        return []
    with session_scope() as s:
        return _refusal(s, p)


# ---- what other roles see ------------------------------------------------------------------


def zero_slots_view(session, team: Team, payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The holes in a snapshot, deterministically, for the briefing and the Personnel Director."""
    state = hole_state(session, team.espn_team_id, payload, datetime.now(UTC))
    keyed_cards(session, team.id, state)
    return [
        {"slot": h.label, "starter": h.starter, "why": h.why(), "fixable": h.fixable, "key": h.key}
        for h in state.holes
    ]


def open_hole_cards(session, team_id: int, posted_only: bool = True) -> list[dict[str, Any]]:
    """The team's open zero-slot cards: the add, the drop, the slot they fill. `posted_only`:
    what the owner can see; a guard on drops reads them all."""
    query = select(Proposal).where(
        Proposal.team_id == team_id,
        Proposal.origin == ZERO_SLOT,
        Proposal.status == "open",
        Proposal.expires_at > datetime.now(UTC),
    )
    if posted_only and get_settings().discord_bot_token:  # a failed post is not up for him
        query = query.where(Proposal.discord_message_id.is_not(None))
    rows = session.execute(query).scalars()
    return [
        {
            "proposal_id": p.id,
            "slot": card_need(p).get("label"),
            "add": (_item(p, "ADD") or {}).get("name"),
            "drop": (_item(p, "DROP") or {}).get("name"),
        }
        for p in rows
    ]
