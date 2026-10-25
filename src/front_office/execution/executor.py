"""The executor (DESIGN 11.2-11.4): claim, lock, recheck, intent, send once, read back, reconcile.

Only this module calls the ESPN write client. Every transition is committed before the next step.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from front_office.chat.cards import post_ops, update_card
from front_office.db.models import (
    Approval,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    Proposal,
    Team,
)
from front_office.db.session import get_engine, session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.store import store_snapshot
from front_office.espn.writes import (
    EspnWriteClient,
    EspnWriteError,
    LineupMove,
    add_drop_request_body,
    lineup_request_body,
    refusal_messages,
    sanitized,
    waiver_request_body,
)
from front_office.execution.guards import (
    NOT_SENT,
    UNSETTLED,
    conflicting_execution,
    guard_reason,
)
from front_office.jobs.queue import EXECUTION_KINDS, URGENT, enqueue
from front_office.projections.ingest import roster_players
from front_office.proposals.service import ZERO_SLOT
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

LOCK_WAIT_SECONDS = 90
SPACING_SECONDS = 10


class Ctx:
    def __init__(self, execution_id: int):
        self.execution_id = execution_id


def _proposal_for(session, ex: Execution) -> Proposal:
    if ex.authorization_kind == "policy":
        from front_office.db.models import PolicyFiring

        firing = session.get(PolicyFiring, ex.authorization_ref)
        return session.get(Proposal, int(firing.event_ref.split(":")[1]))
    approval = session.get(Approval, ex.authorization_ref)
    return session.get(Proposal, approval.proposal_id)


def _load(session, execution_id: int) -> tuple[Execution, Proposal, Team, EspnAccount]:
    ex = session.execute(
        select(Execution).where(Execution.id == execution_id).with_for_update()
    ).scalar_one()
    proposal = _proposal_for(session, ex)
    team = session.get(Team, ex.team_id)
    account = session.get(EspnAccount, ex.account_id)
    return ex, proposal, team, account


def _set_state(execution_id: int, owner_token: str, **values) -> bool:
    with session_scope() as session:
        res = session.execute(
            update(Execution)
            .where(Execution.id == execution_id, Execution.owner_token == owner_token)
            .values(**values)
        )
        return res.rowcount == 1


def queue_reconcile(session, execution_id: int, why: str, run_at: datetime | None = None) -> None:
    """Read an unsettled execution back from ESPN (D63). Keyed per execution and minute, so
    the callers that notice it in the same minute queue it once."""
    enqueue(
        session,
        "reconcile",
        {"execution_id": execution_id},
        idempotency_key=f"reconcile:{execution_id}:{why}-{datetime.now(UTC):%Y%m%dT%H%M}",
        priority=URGENT,
        run_at=run_at or datetime.now(UTC),
        max_attempts=1,
    )


def _comes_back(p: Proposal) -> bool:
    """A lineup card, or a free-agent card for a hole, is made again by itself once the move it
    waited on is settled; another add/drop or claim is made only when asked for (D64)."""
    return p.kind == "lineup" or p.origin == ZERO_SLOT


def _again(p: Proposal) -> str:
    if _comes_back(p):
        return "a fresh card follows if still useful"
    return "ask the GM to card it again if you still want it"


def _blocked_text(p: Proposal, blocker_id: int, state: str, told: bool) -> str:
    """What a card blocked by an unsettled execution says (D63). Once a reconciliation could not
    tell, the owner is told how to settle it, here as in #ops (D64)."""
    check = (
        f"ESPN could not confirm it: check ESPN, then say `!settle {blocker_id} applied` or "
        f"`!settle {blocker_id} not_applied`"
        if told
        else "Checking it against ESPN now"
    )
    then = (
        "a fresh card follows once it is settled"
        if _comes_back(p)
        else "nothing was sent; once it is settled, ask the GM to card this move again"
    )
    return (
        f"Not executed: execution {blocker_id}, an earlier move on this team, is not settled "
        f"yet ({state}). {check}; {then}."
    )


def _blocked_by(session, team: Team, execution_id: int) -> list[Proposal]:
    """The cards whose approval this execution blocked (D63)."""
    rows = session.execute(
        select(Execution).where(
            Execution.team_id == team.id,
            Execution.reconciliation["blocker"].as_integer() == execution_id,
        )
    ).scalars()
    return [_proposal_for(session, ex) for ex in rows.all()]


def _wake_blocked(session, team: Team, execution_id: int) -> None:
    """Once an execution settles, the cards it blocked come back fresh (D63): a lineup run,
    whose inline fill also re-cards a hole. Any other card it blocked says it is free now."""
    cards = _blocked_by(session, team, execution_id)
    if any(_comes_back(p) for p in cards):
        enqueue(
            session,
            "lineup_proposal",
            {"slug": team.slug, "scheduled": False},
            idempotency_key=f"lineup_proposal:{team.slug}:after-blocker-{execution_id}",
            priority=URGENT,
        )
    for p in cards:
        if not _comes_back(p):
            _card(
                team,
                p,
                f"Not executed: execution {execution_id} was in the way and is settled now. "
                "Nothing was sent for this card; ask the GM to card it again if you still want "
                "it.",
            )


def close_stalled(session, execution_id: int, state: str) -> int:
    """A job its worker died running is left 'stalled' (never rerun blindly). Once its execution
    is settled it is closed, so the watchdog's stalled alert means one still unsettled (D64)."""
    jobs = session.execute(
        select(Job).where(
            Job.status == "stalled",
            Job.kind.in_(EXECUTION_KINDS),
            Job.payload["execution_id"].as_integer() == execution_id,
        )
    ).scalars()
    closed = 0
    for job in jobs.all():
        job.status = "failed"
        job.finished_at = job.lease_expires_at or datetime.now(UTC)
        job.last_error = f"{job.last_error or 'stalled'}; execution {execution_id} is {state} now"
        closed += 1
    return closed


def _card(team: Team, proposal: Proposal, text_: str) -> None:
    if team.discord_channel_id and proposal.discord_message_id:
        head = (proposal.reasoning or "").split("\n")[0]
        update_card(team.discord_channel_id, proposal.discord_message_id, f"{head}\n{text_}")


def _moves(proposal: Proposal) -> list[LineupMove]:
    if proposal.kind != "lineup":
        return []
    return [
        LineupMove(int(i["player_id"]), int(i["from_slot"]), int(i["to_slot"]))
        for i in proposal.items
    ]


def _add_drop_ids(proposal: Proposal) -> tuple[int | None, int | None]:
    add = next((int(i["player_id"]) for i in proposal.items if i.get("type") == "ADD"), None)
    drop = next((int(i["player_id"]) for i in proposal.items if i.get("type") == "DROP"), None)
    return add, drop


def _check_add_drop(
    reads: EspnReadClient,
    payload: dict[str, Any],
    league_id: int,
    espn_team_id: int,
    period: int,
    add_id: int | None,
    drop_id: int | None,
    before: bool,
    add_status: str = "FREEAGENT",
) -> list[str]:
    """Before: add has the expected status, drop is ours and unlocked. After: swapped."""
    roster = {p.player_id: p for p in roster_players(payload, espn_team_id)}
    problems: list[str] = []
    ids = [i for i in (add_id, drop_id) if i is not None]
    status = {}
    if ids:
        status = {int(e["player"]["id"]): e for e in reads.player_entries(league_id, period, ids)}
    if add_id is not None:
        e = status.get(add_id)
        if before:
            if e is None:
                problems.append(f"player {add_id} not found")
            elif e.get("status") != add_status:
                problems.append(f"add {add_id} is {e.get('status')} (team {e.get('onTeamId')})")
        elif add_id not in roster:
            problems.append(f"add {add_id} is not on our roster after the move")
    if drop_id is not None:
        p = roster.get(drop_id)
        if before:
            if p is None:
                problems.append(f"drop {drop_id} is not on our roster")
            elif p.lineup_locked or p.roster_locked:
                problems.append(f"{p.name} is locked")
        elif p is not None:
            problems.append(f"drop {drop_id} is still on our roster")
    return problems


def _check_roster(
    payload: dict[str, Any], espn_team_id: int, moves: list[LineupMove], want_from: bool
) -> list[str]:
    players = {p.player_id: p for p in roster_players(payload, espn_team_id)}
    problems = []
    for mv in moves:
        p = players.get(mv.player_id)
        expect = mv.from_slot if want_from else mv.to_slot
        if p is None:
            problems.append(f"player {mv.player_id} not on roster")
        elif p.slot != expect:
            problems.append(f"{p.name} at slot {p.slot}, expected {expect}")
        elif want_from and p.lineup_locked:
            problems.append(f"{p.name} is locked")
    return problems


def _pending_claim(
    reads: EspnReadClient,
    league_id: int,
    espn_team_id: int,
    add_id: int | None,
    drop_id: int | None,
) -> dict[str, Any] | None:
    """The league's PENDING WAIVER transaction matching our items, if any."""
    payload = reads.league(league_id, views=("mSettings", "mTransactions2"))
    return _claim_in(payload, espn_team_id, add_id, drop_id)


def _claim_in(
    payload: dict[str, Any], espn_team_id: int, add_id: int | None, drop_id: int | None
) -> dict[str, Any] | None:
    """Our WAIVER transaction with these items in a league read, a pending one first."""
    found = []
    for tx in payload.get("transactions", []):
        if tx.get("type") != "WAIVER" or tx.get("teamId") != espn_team_id:
            continue
        adds = {i["playerId"] for i in tx.get("items", []) if i.get("type") == "ADD"}
        drops = {i["playerId"] for i in tx.get("items", []) if i.get("type") == "DROP"}
        if add_id in adds and (drop_id is None or drop_id in drops):
            found.append(tx)
    return next((t for t in found if t.get("status") == "PENDING"), found[0] if found else None)


def _bid(proposal: Proposal) -> int | None:
    return next((i.get("bid") for i in proposal.items if i.get("type") == "ADD"), None)


def _after_add(session, proposal: Proposal, team: Team, execution_id: int) -> None:
    """A verified add sits on the bench until a lineup card starts him. After a zero-slot card
    the start card is deterministic and comes in the kickoff lane at once; after any other add
    the usual lineup run follows (D62)."""
    if proposal.kind != "add_drop":
        return
    if proposal.origin == ZERO_SLOT:
        add = next((i.get("name") for i in proposal.items if i.get("type") == "ADD"), None)
        enqueue(
            session,
            "lineup_start",
            {"slug": team.slug, "added": add},
            idempotency_key=f"lineup_start:{team.slug}:after-add-{execution_id}",
            priority=URGENT,
            deadline=datetime.now(UTC) + timedelta(minutes=5),
            max_attempts=2,
        )
    else:
        enqueue(
            session,
            "lineup_proposal",
            {"slug": team.slug, "scheduled": False},
            idempotency_key=f"lineup_proposal:{team.slug}:after-add-{execution_id}",
            priority=URGENT,
        )


def _refill(session, proposal: Proposal, team: Team, execution_id: int) -> None:
    """A zero-slot card that ESPN or the market voided (the add was taken, nothing applied, a
    refusal): the hole is checked again, and gets one more card or an info line (D62)."""
    if proposal.origin != ZERO_SLOT:
        return
    enqueue(
        session,
        "slot_fill",
        {"slug": team.slug},
        idempotency_key=f"slot_fill:{team.slug}:retry-{execution_id}",
        priority=URGENT,
        deadline=datetime.now(UTC) + timedelta(minutes=30),
        max_attempts=2,
    )


def _redo(session, proposal: Proposal, team: Team, execution_id: int) -> None:
    """A card that went nowhere comes back if it is one that does (_comes_back)."""
    if proposal.kind == "lineup":
        enqueue(
            session,
            "lineup_proposal",
            {"slug": team.slug, "scheduled": False},
            idempotency_key=f"lineup_proposal:{team.slug}:after-exec-{execution_id}",
            priority=URGENT,
        )
    _refill(session, proposal, team, execution_id)


def _untouched(
    payload: dict[str, Any],
    espn_team_id: int,
    moves: list[LineupMove],
    add_id: int | None,
    drop_id: int | None,
) -> bool:
    """ESPN has not applied the move: each lineup player is still in the slot it moved from, or
    the add is still off our roster and the drop still on it. A lock is no evidence either way:
    a move that never applied stays not applied after a game kicks off (D64)."""
    roster = {p.player_id: p for p in roster_players(payload, espn_team_id)}
    if moves:
        return all(m.player_id in roster and roster[m.player_id].slot == m.from_slot for m in moves)
    return (add_id is None or add_id not in roster) and (drop_id is None or drop_id in roster)


class NotNeeded(str):
    """Why a zero-slot card was not sent; `reason` goes in the execution's record. One not sent
    for an add ESPN would refuse ('add_blocked') keeps its add for the next card (D62)."""

    def __new__(cls, text: str, reason: str = "no_longer_needed"):
        out = super().__new__(cls, text)
        out.reason = reason
        return out


def _not_needed(team_db_id: int, payload: dict[str, Any], proposal_id: int) -> NotNeeded | None:
    """Why a zero-slot card must not be sent, from the read just made under the account lock,
    or None to send it. Its hole is gone (the owner may have filled it in the app since he
    approved), or its add no longer fills it: a starter the fill moved has locked since, say.
    With no source for this week's byes, a bye card is taken as still needed: missing data is
    not a filled slot, and the owner approved the move."""
    from front_office.analysis.holes import evaluate
    from front_office.proposals.slot_fill import (
        add_from_need,
        card_drop,
        card_key,
        card_need,
        hole_state,
        keyed_cards,
    )

    with session_scope() as session:
        t = session.get(Team, team_db_id)
        p = session.get(Proposal, proposal_id)
        need = card_need(p)
        state = hole_state(session, t.espn_team_id, payload, datetime.now(UTC))
        if state.byes is None and need.get("reason") == "on bye":
            return None
        keyed_cards(session, t.id, state)
        hole = next((h for h in state.holes if h.key == card_key(p)), None)
        label = need.get("label") or "the slot"
        if hole is None:
            return NotNeeded(f"No longer needed: {label} is filled.")
        from front_office.analysis.holes import add_blocked
        from front_office.proposals.slot_fill import blocked_line

        blocked = add_blocked(payload, t.espn_team_id, state.players)
        if blocked:  # ESPN would refuse it: not sent, and the hole is checked again
            return NotNeeded(f"Not sent: {blocked_line(blocked)}", "add_blocked")
        add = add_from_need(need, state.kickoffs)
        if add is None:
            return None
        if not evaluate(state.players, state.slots, add, drop=card_drop(p), hole=hole).fills:
            return NotNeeded(f"Not sent: {add.name} can no longer fill {label} in time.")
        return None


def run_execution(execution_id: int, job_token: str) -> dict[str, Any]:
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        ex, proposal, team, account = _load(session, execution_id)
        if ex.state in UNSETTLED:
            session.commit()
            return reconcile(execution_id)
        if ex.state != "queued":
            return {"skipped": ex.state}
        ex.owner_token = job_token
        ex.state = "claimed"
        ex.started_at = datetime.now(UTC)
        ex.attempts += 1
        reason = guard_reason(session, account.id)
        if reason:
            ex.state = "failed"
            ex.reconciliation = {"reason": reason}
            ex.finished_at = datetime.now(UTC)
            proposal.status = "blocked"
            _card(team, proposal, f"Not executed: {reason}.")
            return {"failed": reason}
        cookies = espn_cookies(session, vault, account.name)
        league_id, espn_team_id, account_id, mode = (
            team.league_id,
            team.espn_team_id,
            account.id,
            ex.mode,
        )
        moves = _moves(proposal)
        kind = proposal.kind
        add_id, drop_id = _add_drop_ids(proposal)
        period = int(proposal.scoring_period)
        snap_settings = None
        src = (proposal.sources or [{}])[0]
        if src.get("snapshot_id"):
            snap = session.get(LeagueSnapshot, int(src["snapshot_id"]))
            snap_settings = snap.settings_hash if snap else None
        team_db_id, proposal_id = team.id, proposal.id
        origin = proposal.origin

    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    writes = EspnWriteClient(settings.season, cookies)

    # ---- lock the account (session-level advisory lock on a dedicated connection)
    conn = get_engine().connect()
    acquired = False
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    try:
        while time.monotonic() < deadline:
            acquired = conn.execute(
                text("select pg_try_advisory_lock(:k)"), {"k": account_id}
            ).scalar_one()
            if acquired:
                break
            time.sleep(2)
        if not acquired:
            if not _set_state(
                execution_id,
                job_token,
                state="failed",
                reconciliation={"reason": "lock_timeout"},
                finished_at=datetime.now(UTC),
            ):
                return {"aborted": "lost ownership while waiting for the lock"}
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "stale"
                t = session.get(Team, team_db_id)
                _card(
                    t,
                    p,
                    "Not executed: another move on this ESPN account was still running after "
                    f"{LOCK_WAIT_SECONDS} seconds. Nothing was sent; {_again(p)}.",
                )
                _redo(session, p, t, execution_id)
            return {"failed": "lock_timeout"}
        _set_state(execution_id, job_token, state="locked")

        # ---- recheck under the lock
        recheck_at = datetime.now(UTC)  # snapshots are timed by when their read began (D59)
        payload = reads.league(league_id)
        with session_scope() as session:
            t = session.get(Team, team_db_id)
            snap, _ = store_snapshot(session, t, payload, recheck_at)
            fresh_settings = snap.settings_hash
            touched = {m.player_id for m in moves} | {i for i in (add_id, drop_id) if i}
            conflict = conflicting_execution(session, team_db_id, touched, execution_id)
            told = bool(conflict and (conflict.reconciliation or {}).get("told"))
        if kind == "lineup":
            problems = _check_roster(payload, espn_team_id, moves, want_from=True)
        else:
            problems = _check_add_drop(
                reads,
                payload,
                league_id,
                espn_team_id,
                period,
                add_id,
                drop_id,
                before=True,
                add_status="WAIVERS" if kind == "waiver" else "FREEAGENT",
            )
        if snap_settings and fresh_settings != snap_settings:
            problems.append("league settings changed since the proposal")
        if conflict:
            problems.append(f"execution {conflict.id} on this team is unsettled ({conflict.state})")
        if int(payload.get("scoringPeriodId", period)) != period:
            problems.append("scoring period changed")
        why_not = (
            _not_needed(team_db_id, payload, proposal_id)
            if not problems and origin == ZERO_SLOT
            else None
        )
        if why_not:
            # The slot was filled since the card went out, or the add no longer fills it:
            # nothing to send. A hole still there is checked again for another free agent.
            _set_state(
                execution_id,
                job_token,
                state="failed",
                reconciliation={"reason": why_not.reason, "detail": str(why_not)},
                finished_at=datetime.now(UTC),
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "stale"
                t = session.get(Team, team_db_id)
                _card(t, p, why_not)
                if why_not.startswith("Not sent"):
                    _refill(session, p, t, execution_id)
            return {"failed": "no_longer_needed"}
        if problems and conflict:
            # An earlier move on this team is not settled: a fresh card now would be blocked
            # the same way. Its check runs now, and the card comes back once it settles (D63).
            _set_state(
                execution_id,
                job_token,
                state="failed",
                reconciliation={
                    "reason": "blocked",
                    "blocker": conflict.id,
                    "problems": problems,
                },
                finished_at=datetime.now(UTC),
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "stale"
                t = session.get(Team, team_db_id)
                _card(t, p, _blocked_text(p, conflict.id, conflict.state, told))
                queue_reconcile(session, conflict.id, "blocker")
            return {"failed": "blocked", "blocker": conflict.id}
        if problems:
            _set_state(
                execution_id,
                job_token,
                state="failed",
                reconciliation={"reason": "state_changed", "problems": problems},
                finished_at=datetime.now(UTC),
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "stale"
                t = session.get(Team, team_db_id)
                _card(t, p, "Not executed: the situation changed. " + "; ".join(problems)[:300])
                _redo(session, p, t, execution_id)
            return {"failed": "state_changed", "problems": problems}

        # ---- persist intent before any network call
        member = cookies["SWID"]
        if kind == "lineup":
            body = lineup_request_body(espn_team_id, period, member, moves)
        elif kind == "waiver":
            body = waiver_request_body(
                espn_team_id, period, member, add_id, drop_id, _bid(proposal)
            )
        else:
            body = add_drop_request_body(espn_team_id, period, member, add_id, drop_id)
        _set_state(
            execution_id,
            job_token,
            state="intent_persisted",
            intent_persisted_at=datetime.now(UTC),
            request=sanitized(body),
        )

        if mode == "shadow":
            _set_state(execution_id, job_token, state="shadow", finished_at=datetime.now(UTC))
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "shadow"
                _card(
                    session.get(Team, team_db_id),
                    p,
                    f"Shadow mode: validated, nothing sent. Go live on {kind} moves to execute.",
                )
            return {"shadow": True}

        # ---- compare-and-set to sent, then exactly one request
        with session_scope() as session:
            res = session.execute(
                update(Execution)
                .where(
                    Execution.id == execution_id,
                    Execution.owner_token == job_token,
                    Execution.state == "intent_persisted",
                )
                .values(state="sent", sent_at=datetime.now(UTC))
            )
            if res.rowcount != 1:
                return {"aborted": "lost ownership before send"}
        try:
            if kind == "lineup":
                result = writes.lineup(league_id, espn_team_id, period, moves)
            elif kind == "waiver":
                result = writes.waiver_claim(
                    league_id, espn_team_id, period, add_id, drop_id, _bid(proposal)
                )
            else:
                result = writes.add_drop(league_id, espn_team_id, period, add_id, drop_id)
        except (httpx.TimeoutException, httpx.TransportError, EspnWriteError) as e:
            _set_state(
                execution_id,
                job_token,
                state="uncertain",
                reconciliation={"reason": f"send_error: {type(e).__name__}"},
            )
            with session_scope() as session:
                enqueue(
                    session,
                    "reconcile",
                    {"execution_id": execution_id},
                    idempotency_key=f"reconcile:{execution_id}:{int(time.time())}",
                    priority=URGENT,
                    run_at=datetime.now(UTC),
                )
            post_ops(f"Execution {execution_id} uncertain after send error; reconciling.")
            return {"uncertain": True}
        _set_state(
            execution_id,
            job_token,
            response=result.body
            if isinstance(result.body, dict)
            else {"text": str(result.body)[:2000]},
        )

        try:
            time.sleep(2)
            after_at = datetime.now(UTC)
            after = reads.league(league_id)
            claim = None
            if kind == "lineup":
                problems = _check_roster(after, espn_team_id, moves, want_from=False)
                still_before = _untouched(after, espn_team_id, moves, None, None)
            elif kind == "waiver":
                claim = _pending_claim(reads, league_id, espn_team_id, add_id, drop_id)
                problems = [] if claim else ["no pending claim found on the league's books"]
                still_before = not claim
            else:
                problems = _check_add_drop(
                    reads, after, league_id, espn_team_id, period, add_id, drop_id, before=False
                )
                still_before = _untouched(after, espn_team_id, [], add_id, drop_id)
            with session_scope() as session:
                t = session.get(Team, team_db_id)
                snap_after, _ = store_snapshot(session, t, after, after_at)
                readback = {
                    "snapshot_id": snap_after.id,
                    "problems": problems,
                    "espn_status": (result.body or {}).get("status")
                    if isinstance(result.body, dict)
                    else None,
                }
        except Exception as e:  # noqa: BLE001 - sent, but not read back: never left as 'sent'
            # Left 'sent', it would block every later move on the team for good (D63).
            _set_state(
                execution_id,
                job_token,
                state="uncertain",
                reconciliation={"reason": f"readback_error: {type(e).__name__}"},
            )
            with session_scope() as session:
                queue_reconcile(
                    session, execution_id, "readback", datetime.now(UTC) + timedelta(seconds=30)
                )
            post_ops(f"Execution {execution_id} sent but not read back ({e!r}); reconciling.")
            return {"uncertain": True, "readback_error": type(e).__name__}
        if kind == "waiver" and result.pending and claim:
            _set_state(
                execution_id,
                job_token,
                state="pending_waiver",
                readback={**readback, "claim_id": claim.get("id")},
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "pending"
                _card(
                    session.get(Team, team_db_id),
                    p,
                    "⏳ Claim submitted. It processes at the league's next waiver run; "
                    "I'll update this card with the result.",
                )
                enqueue(
                    session,
                    "waiver_result",
                    {"execution_id": execution_id},
                    idempotency_key=f"waiver_result:{execution_id}:0",
                    priority=URGENT,
                    run_at=datetime.now(UTC) + timedelta(minutes=30),
                    max_attempts=1,
                )
            return {"pending": True, "claim_id": claim.get("id")}
        if result.executed and not problems:
            _set_state(
                execution_id,
                job_token,
                state="verified",
                readback=readback,
                finished_at=datetime.now(UTC),
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "executed"
                t = session.get(Team, team_db_id)
                _card(t, p, "✅ Executed and verified on ESPN.")
                _after_add(session, p, t, execution_id)
            return {"verified": True}
        if not result.executed and result.status_code < 500 and still_before:
            msg = refusal_messages(result.body) or None
            _set_state(
                execution_id,
                job_token,
                state="failed",
                readback=readback,
                reconciliation={"reason": "espn_rejected", "messages": msg},
                finished_at=datetime.now(UTC),
            )
            with session_scope() as session:
                p = session.get(Proposal, proposal_id)
                p.status = "rejected_by_espn"
                t = session.get(Team, team_db_id)
                _card(
                    t,
                    p,
                    f"ESPN refused the move: {msg or result.status_code}. "
                    "A fresh card will follow if still useful.",
                )
                _refill(session, p, t, execution_id)
            post_ops(f"Execution {execution_id}: ESPN refused ({msg or result.status_code}).")
            return {"failed": "espn_rejected"}
        _set_state(
            execution_id,
            job_token,
            state="uncertain",
            readback=readback,
            reconciliation={
                "reason": "readback_mismatch" if result.executed else "unexpected_response"
            },
        )
        with session_scope() as session:
            enqueue(
                session,
                "reconcile",
                {"execution_id": execution_id},
                idempotency_key=f"reconcile:{execution_id}:{int(time.time())}",
                priority=URGENT,
            )
        post_ops(
            f"Execution {execution_id} uncertain (readback problems: {problems}); reconciling."
        )
        return {"uncertain": True, "problems": problems}
    finally:
        if acquired:
            try:
                conn.execute(text("select pg_advisory_unlock(:k)"), {"k": account_id})
            except DBAPIError as e:
                # A dead lock connection: the server drops the session, and its lock, itself.
                # Do not let this replace the execution's own result or error.
                log.warning("account lock connection lost before unlock: %s", e)
        conn.close()


def _settle(session, ex: Execution, p: Proposal, t: Team, applied: bool, by_owner: bool) -> None:
    """Record whether an unsettled execution reached ESPN, and do what follows either way. The
    owner's word (!settle) gets the same follow-ups as a reconciliation's verdict (D64)."""
    now = datetime.now(UTC)
    how = "settled by the owner" if by_owner else "confirmed by reconciliation"
    if applied and p.kind == "waiver":
        ex.state, p.status = "pending_waiver", "pending"
        _card(t, p, f"⏳ Claim is on the league's books ({how}).")
        enqueue(
            session,
            "waiver_result",
            {"execution_id": ex.id},
            idempotency_key=f"waiver_result:{ex.id}:0",
            priority=URGENT,
            run_at=now + timedelta(minutes=30),
            max_attempts=1,
        )
    elif applied:
        ex.state, ex.finished_at, p.status = "verified", now, "executed"
        _card(
            t,
            p,
            "✅ Went through on ESPN (settled by the owner)."
            if by_owner
            else "✅ Executed and verified on ESPN (confirmed by reconciliation).",
        )
        _after_add(session, p, t, ex.id)
    else:
        ex.state, ex.finished_at, p.status = "not_applied", now, "not_applied"
        _card(t, p, f"Not applied at ESPN ({how}). Nothing is resent automatically; {_again(p)}.")
        _redo(session, p, t, ex.id)
    _wake_blocked(session, t, ex.id)
    close_stalled(session, ex.id, ex.state)


def reconcile(execution_id: int) -> dict[str, Any]:
    """Read back twice, decide applied / not applied / still uncertain. Never resends."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        ex, proposal, team, account = _load(session, execution_id)
        if ex.state not in UNSETTLED:
            return {"skipped": ex.state}
        cookies = espn_cookies(session, vault, account.name)
        league_id, espn_team_id = team.league_id, team.espn_team_id
        moves = _moves(proposal)
        kind = proposal.kind
        add_id, drop_id = _add_drop_ids(proposal)
        period = int(proposal.scoring_period)
        team_db_id, proposal_id = team.id, proposal.id
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    verdicts = []
    claim = None
    for _ in range(2):
        payload = reads.league(league_id)
        if kind == "lineup":
            applied = not _check_roster(payload, espn_team_id, moves, want_from=False)
            not_applied = _untouched(payload, espn_team_id, moves, None, None)
        elif kind == "waiver":
            claim = _pending_claim(reads, league_id, espn_team_id, add_id, drop_id)
            applied, not_applied = bool(claim), not claim
        else:
            args = (reads, payload, league_id, espn_team_id, period, add_id, drop_id)
            applied = not _check_add_drop(*args, before=False)
            not_applied = _untouched(payload, espn_team_id, [], add_id, drop_id)
        verdicts.append("applied" if applied else "not_applied" if not_applied else "ambiguous")
        time.sleep(5)
    verdict = verdicts[-1] if verdicts[0] == verdicts[1] else "ambiguous"
    with session_scope() as session:
        # Locked and read again: the owner may have settled it by hand while ESPN was read, and
        # their word stands (D64).
        ex = session.execute(
            select(Execution).where(Execution.id == execution_id).with_for_update()
        ).scalar_one()
        if ex.state not in UNSETTLED:
            return {"verdict": verdict, "skipped": ex.state}
        p = session.get(Proposal, proposal_id)
        t = session.get(Team, team_db_id)
        ex.reconciliation = {
            **(ex.reconciliation or {}),
            "verdicts": verdicts,
            "at": datetime.now(UTC).isoformat(),
        }
        if verdict in ("applied", "not_applied"):
            if verdict == "applied" and kind == "waiver" and claim:
                # waiver_result follows the claim by its id
                ex.readback = {**(ex.readback or {}), "claim_id": claim.get("id")}
            _settle(session, ex, p, t, verdict == "applied", by_owner=False)
        else:
            first = ex.state != "uncertain" or not ex.reconciliation.get("told")
            ex.state = "uncertain"
            ex.reconciliation = {**ex.reconciliation, "told": True}
            if first:  # said once; the sweep keeps checking it (D63)
                post_ops(
                    f"Execution {execution_id} still uncertain after reconciliation, and moves "
                    "on that team stay blocked. Check ESPN, then say "
                    f"`!settle {execution_id} applied` or `!settle {execution_id} not_applied`."
                )
                # The cards it blocked say so too, where the owner approved them (D64).
                for bp in _blocked_by(session, t, execution_id):
                    _card(t, bp, _blocked_text(bp, execution_id, "uncertain", told=True))
    return {"verdict": verdict}


def settle_by_hand(execution_id: int, applied: bool) -> str:
    """The owner checked ESPN and says whether an unsettled execution went through (D63)."""
    with session_scope() as session:
        # Locked before its state is read: a reconciliation finishing now waits, then skips it.
        ex = session.execute(
            select(Execution).where(Execution.id == execution_id).with_for_update()
        ).scalar_one_or_none()
        if ex is None:
            return f"no execution {execution_id}"
        if ex.state not in UNSETTLED:
            return f"execution {execution_id} is already settled ({ex.state})"
        sending = session.execute(
            select(Job.id).where(
                Job.kind == "execute",
                Job.payload["execution_id"].as_integer() == execution_id,
                Job.status == "running",
                Job.lease_expires_at > datetime.now(UTC),
            )
        ).first()
        if sending:  # its own read-back decides, and would write over the owner's word
            return f"execution {execution_id} is still being sent; its result comes in a minute"
        _, proposal, team, _ = _load(session, execution_id)
        verdict = "applied" if applied else "not_applied"
        ex.reconciliation = {
            **(ex.reconciliation or {}),
            "settled_by": "owner",
            "verdict": verdict,
            "at": datetime.now(UTC).isoformat(),
        }
        _settle(session, ex, proposal, team, applied, by_owner=True)
        claim = ex.state == "pending_waiver"
    if claim:
        return (
            f"execution {execution_id} settled as applied: the claim is followed until the "
            "league's waiver run; moves on that team are unblocked"
        )
    return f"execution {execution_id} settled as {verdict}; moves on that team are unblocked"


def abandon(execution_id: int) -> dict[str, Any]:
    """An execution whose job ended before the send (its worker died, or it failed before then)
    is never run again: nothing reached ESPN, so it fails and its card says so (D64). The caller
    checked that no job is working on it. Its owner token is cleared, so a worker that only
    seemed dead can no longer send it."""
    with session_scope() as session:
        ex, p, t, _ = _load(session, execution_id)
        if ex.state not in NOT_SENT:
            return {"skipped": ex.state}
        was = ex.state
        ex.state, ex.finished_at, ex.owner_token = "failed", datetime.now(UTC), None
        ex.reconciliation = {**(ex.reconciliation or {}), "reason": "abandoned", "was": was}
        p.status = "stale"
        _card(
            t,
            p,
            f"Not executed: its job stopped before anything was sent to ESPN; {_again(p)}.",
        )
        _redo(session, p, t, execution_id)
        close_stalled(session, execution_id, "failed")
    post_ops(
        f"Execution {execution_id} was left {was} by a job that ended before the send; nothing "
        "was sent, and its card says so."
    )
    return {"abandoned": was}


def waiver_result(execution_id: int) -> dict[str, Any]:
    """Follow a pending claim until the league processes it: won (on our roster) or lost."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        ex, proposal, team, account = _load(session, execution_id)
        if ex.state != "pending_waiver":
            return {"skipped": ex.state}
        cookies = espn_cookies(session, vault, account.name)
        league_id, espn_team_id = team.league_id, team.espn_team_id
        add_id, drop_id = _add_drop_ids(proposal)
        claim_id = (ex.readback or {}).get("claim_id")
        team_db_id, proposal_id = team.id, proposal.id
        attempts = int((ex.reconciliation or {}).get("result_checks", 0)) + 1
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    payload = reads.league(league_id, views=("mSettings", "mTransactions2", "mTeam", "mRoster"))
    roster = {p.player_id for p in roster_players(payload, espn_team_id)}
    if claim_id is None:  # settled by the owner's !settle: found by its items (D64)
        tx = _claim_in(payload, espn_team_id, add_id, drop_id)
    else:
        tx = next((t for t in payload.get("transactions", []) if t.get("id") == claim_id), None)
    status = tx.get("status") if tx else None
    with session_scope() as session:
        ex = session.get(Execution, execution_id)
        p = session.get(Proposal, proposal_id)
        t = session.get(Team, team_db_id)
        ex.reconciliation = {
            **(ex.reconciliation or {}),
            "result_checks": attempts,
            "last_status": status,
        }
        if claim_id is None and tx is not None:  # kept, so an older claim is never matched
            ex.readback = {**(ex.readback or {}), "claim_id": tx.get("id")}
        if status == "EXECUTED" or (add_id in roster and status != "PENDING"):
            ex.state, ex.finished_at, p.status = "verified", datetime.now(UTC), "executed"
            _card(t, p, "✅ Claim won. The player is on our roster.")
            enqueue(
                session,
                "lineup_proposal",
                {"slug": t.slug, "scheduled": False},
                idempotency_key=f"lineup_proposal:{t.slug}:after-waiver-{execution_id}",
                priority=URGENT,
            )
            return {"won": True}
        if status in ("PENDING", None) and attempts < 96 and add_id not in roster:
            enqueue(
                session,
                "waiver_result",
                {"execution_id": execution_id},
                idempotency_key=f"waiver_result:{execution_id}:{attempts}",
                priority=URGENT,
                run_at=datetime.now(UTC) + timedelta(minutes=30),
                max_attempts=1,
            )
            return {"pending": True, "checks": attempts}
        ex.state, ex.finished_at, p.status = "waiver_lost", datetime.now(UTC), "lost"
        _card(
            t,
            p,
            f"Claim did not go through ({status or 'no longer pending'}). Nothing else changed.",
        )
        return {"won": False, "status": status}
