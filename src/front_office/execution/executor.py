"""The executor (DESIGN 11.2-11.4): claim, lock, recheck, intent, send once, read back, reconcile.

Only this module calls the ESPN write client. Every transition is committed before the next step.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import select, text, update

from front_office.chat.cards import post_ops, update_card
from front_office.db.models import Approval, EspnAccount, Execution, LeagueSnapshot, Proposal, Team
from front_office.db.session import get_engine, session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.store import store_snapshot
from front_office.espn.writes import (
    EspnWriteClient,
    EspnWriteError,
    LineupMove,
    lineup_request_body,
    sanitized,
)
from front_office.execution.guards import conflicting_execution, guard_reason
from front_office.jobs.queue import URGENT, enqueue
from front_office.projections.ingest import roster_players
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

LOCK_WAIT_SECONDS = 90
SPACING_SECONDS = 10


class Ctx:
    def __init__(self, execution_id: int):
        self.execution_id = execution_id


def _load(session, execution_id: int) -> tuple[Execution, Proposal, Team, EspnAccount]:
    ex = session.execute(
        select(Execution).where(Execution.id == execution_id).with_for_update()
    ).scalar_one()
    approval = session.get(Approval, ex.authorization_ref)
    proposal = session.get(Proposal, approval.proposal_id)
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


def _card(team: Team, proposal: Proposal, text_: str) -> None:
    if team.discord_channel_id and proposal.discord_message_id:
        head = (proposal.reasoning or "").split("\n")[0]
        update_card(team.discord_channel_id, proposal.discord_message_id, f"{head}\n{text_}")


def _moves(proposal: Proposal) -> list[LineupMove]:
    return [
        LineupMove(int(i["player_id"]), int(i["from_slot"]), int(i["to_slot"]))
        for i in proposal.items
    ]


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


def run_execution(execution_id: int, job_token: str) -> dict[str, Any]:
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        ex, proposal, team, account = _load(session, execution_id)
        if ex.state in ("intent_persisted", "sent", "uncertain"):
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
        period = int(proposal.scoring_period)
        snap_settings = None
        src = (proposal.sources or [{}])[0]
        if src.get("snapshot_id"):
            snap = session.get(LeagueSnapshot, int(src["snapshot_id"]))
            snap_settings = snap.settings_hash if snap else None
        team_db_id, proposal_id = team.id, proposal.id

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
            _set_state(
                execution_id, job_token, state="failed", reconciliation={"reason": "lock_timeout"}
            )
            return {"failed": "lock_timeout"}
        _set_state(execution_id, job_token, state="locked")

        # ---- recheck under the lock
        payload = reads.league(league_id)
        with session_scope() as session:
            t = session.get(Team, team_db_id)
            snap, _ = store_snapshot(session, t, payload)
            fresh_settings = snap.settings_hash
            conflict = conflicting_execution(
                session, team_db_id, {m.player_id for m in moves}, execution_id
            )
        problems = _check_roster(payload, espn_team_id, moves, want_from=True)
        if snap_settings and fresh_settings != snap_settings:
            problems.append("league settings changed since the proposal")
        if conflict:
            problems.append(f"execution {conflict.id} on this team is unsettled ({conflict.state})")
        if int(payload.get("scoringPeriodId", period)) != period:
            problems.append("scoring period changed")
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
                _card(t, p, "Not executed: the roster changed. A fresh card will follow.")
                enqueue(
                    session,
                    "lineup_proposal",
                    {"slug": t.slug, "scheduled": False},
                    idempotency_key=f"lineup_proposal:{t.slug}:after-exec-{execution_id}",
                    priority=URGENT,
                )
            return {"failed": "state_changed", "problems": problems}

        # ---- persist intent before any network call
        member = cookies["SWID"]
        body = lineup_request_body(espn_team_id, period, member, moves)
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
                    "Shadow mode: validated, nothing sent. Flip lineup to live to execute.",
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
            result = writes.lineup(league_id, espn_team_id, period, moves)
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

        time.sleep(2)
        after = reads.league(league_id)
        problems = _check_roster(after, espn_team_id, moves, want_from=False)
        with session_scope() as session:
            t = session.get(Team, team_db_id)
            snap_after, _ = store_snapshot(session, t, after)
            readback = {
                "snapshot_id": snap_after.id,
                "problems": problems,
                "espn_status": (result.body or {}).get("status")
                if isinstance(result.body, dict)
                else None,
            }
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
                _card(session.get(Team, team_db_id), p, "✅ Executed and verified on ESPN.")
            return {"verified": True}
        if (
            not result.executed
            and result.status_code < 500
            and not _check_roster(after, espn_team_id, moves, want_from=True)
        ):
            msg = (result.body or {}).get("messages") if isinstance(result.body, dict) else None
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
                _card(
                    session.get(Team, team_db_id),
                    p,
                    f"ESPN refused the move: {msg or result.status_code}. "
                    "A fresh card will follow if still useful.",
                )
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
            conn.execute(text("select pg_advisory_unlock(:k)"), {"k": account_id})
        conn.close()


def reconcile(execution_id: int) -> dict[str, Any]:
    """Read back twice, decide applied / not applied / still uncertain. Never resends."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        ex, proposal, team, account = _load(session, execution_id)
        if ex.state not in ("intent_persisted", "sent", "uncertain"):
            return {"skipped": ex.state}
        cookies = espn_cookies(session, vault, account.name)
        league_id, espn_team_id = team.league_id, team.espn_team_id
        moves = _moves(proposal)
        team_db_id, proposal_id = team.id, proposal.id
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    verdicts = []
    for _ in range(2):
        payload = reads.league(league_id)
        applied = not _check_roster(payload, espn_team_id, moves, want_from=False)
        not_applied = not _check_roster(payload, espn_team_id, moves, want_from=True)
        verdicts.append("applied" if applied else "not_applied" if not_applied else "ambiguous")
        time.sleep(5)
    verdict = verdicts[-1] if verdicts[0] == verdicts[1] else "ambiguous"
    with session_scope() as session:
        ex = session.get(Execution, execution_id)
        p = session.get(Proposal, proposal_id)
        t = session.get(Team, team_db_id)
        ex.reconciliation = {
            **(ex.reconciliation or {}),
            "verdicts": verdicts,
            "at": datetime.now(UTC).isoformat(),
        }
        if verdict == "applied":
            ex.state, ex.finished_at, p.status = "verified", datetime.now(UTC), "executed"
            _card(t, p, "✅ Executed and verified on ESPN (confirmed by reconciliation).")
        elif verdict == "not_applied":
            ex.state, ex.finished_at, p.status = "not_applied", datetime.now(UTC), "not_applied"
            _card(
                t,
                p,
                "Not applied at ESPN. Nothing is resent automatically; "
                "a fresh card will follow if still useful.",
            )
            enqueue(
                session,
                "lineup_proposal",
                {"slug": t.slug, "scheduled": False},
                idempotency_key=f"lineup_proposal:{t.slug}:after-exec-{execution_id}",
                priority=URGENT,
            )
        else:
            ex.state = "uncertain"
            post_ops(
                f"Execution {execution_id} still uncertain after reconciliation; "
                "check ESPN by hand. Conflicting moves stay blocked."
            )
    return {"verdict": verdict}
