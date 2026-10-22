"""Job handlers. Each runs in a worker thread with its own database session."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from front_office.db.models import EspnAccount, Team
from front_office.db.session import session_scope
from front_office.espn.reads import CookieError, EspnReadClient
from front_office.espn.snapshot import summarize
from front_office.espn.store import mark_account, store_snapshot
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _client_for(session, account: EspnAccount, fast: bool = False) -> EspnReadClient:
    """`fast`: a kickoff-lane read, with the status check's time budget (D59)."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    budget = {}
    if fast:
        from front_office.news.kickoff import READ_BUDGET_SECONDS, READ_TIMEOUT

        budget = {"timeout": READ_TIMEOUT, "total_seconds": READ_BUDGET_SECONDS}
    return EspnReadClient(
        settings.espn_reads_base,
        settings.season,
        espn_cookies(session, vault, account.name),
        **budget,
    )


def league_sync(payload: dict[str, Any]) -> dict[str, Any]:
    slug = payload["slug"]
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        client = _client_for(session, account)
        read_at = datetime.now(UTC)
        try:
            data = client.league(team.league_id)
        except CookieError as e:
            mark_account(session, account, ok=False, error=str(e))
            raise
        mark_account(session, account, ok=True)
        snap, inserted = store_snapshot(session, team, data, read_at)
        summary = summarize(data, team.team_name)
        edits = _maybe_propose(session, team, data, read_at) if inserted else []
        out = {
            "snapshot_id": snap.id,
            "inserted": inserted,
            "scoring_period": snap.scoring_period,
            "settings_hash": snap.settings_hash,
            "my_team": (summary.get("my_team") or {}).get("name"),
        }
    if edits:  # withdrawn hole cards, edited once their status is committed (D62)
        from front_office.proposals.slot_fill import apply_edits

        apply_edits(edits)
    return out


MIN_GAIN = 1.0


def _maybe_propose(
    session, team: Team, payload: dict[str, Any], read_at: datetime | None = None
) -> list:
    """Event-driven cards. A starting slot that will score 0 with no one to fill it queues the
    free-agent check first (D62); then a worthwhile lineup move queues a proposal, and so does
    any move that takes a sure zero out of the lineup, whatever it gains on paper. Returns the
    card edits to make once the caller commits."""
    from front_office.jobs.queue import NORMAL, enqueue
    from front_office.optimizer.lineup import optimize
    from front_office.proposals.binding import canonical_items
    from front_office.proposals.service import open_proposal
    from front_office.proposals.slot_fill import enqueue_slot_fill

    if not team.espn_team_id:
        return []
    state, edits = enqueue_slot_fill(session, team, payload, read_at=read_at)
    result = optimize(state.players, state.slots)  # byes and research verdicts marked
    fewer_zeros = len(result.zero_slots) < result.current_zero
    if not result.moves or (result.gain < MIN_GAIN and not fewer_zeros):
        return edits
    items = [
        {"player_id": m.player_id, "from_slot": m.from_slot, "to_slot": m.to_slot}
        for m in result.moves
    ]
    current = open_proposal(session, team.id, "lineup")
    if (
        current
        and current.expires_at > datetime.now(UTC)
        and canonical_items(current.items) == canonical_items(items)
    ):
        return edits
    import hashlib

    digest = hashlib.sha256(str(canonical_items(items)).encode()).hexdigest()[:12]
    key = f"lineup_proposal:{team.slug}:sync-{payload.get('scoringPeriodId')}-{digest}"
    enqueue(
        session,
        "lineup_proposal",
        {"slug": team.slug, "scheduled": False},
        idempotency_key=key,
        priority=NORMAL,
    )
    log.info("lineup change worth %.1f for %s; proposal queued", result.gain, team.slug)
    return edits


def prune_snapshots(payload: dict[str, Any]) -> dict[str, Any]:
    """Keep the last snapshot per team per scoring period plus the newest 40 per team; drop the rest
    once they are older than two days. Executions and decisions reference ids that we keep."""
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import text

    keep_days = int(payload.get("keep_days", 2))
    with session_scope() as session:
        res = session.execute(
            text(
                """
                delete from league_snapshots s
                where s.taken_at < :cutoff
                  and s.id not in (
                    select max(id) from league_snapshots group by team_id, scoring_period
                  )
                  and s.id not in (
                    select id from (
                      select id, row_number() over (partition by team_id order by taken_at desc) rn
                      from league_snapshots
                    ) r where r.rn <= 40
                  )
                  and s.id not in (select snapshot_id from decision_records)
                  and s.id not in (select snapshot_id from projections)
                """
            ),
            {"cutoff": datetime.now(UTC) - timedelta(days=keep_days)},
        )
        return {"deleted": res.rowcount}


def cookie_health(payload: dict[str, Any]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    with session_scope() as session:
        for account in session.execute(select(EspnAccount)).scalars():
            team = session.execute(
                select(Team).where(Team.account_id == account.id).order_by(Team.id).limit(1)
            ).scalar_one_or_none()
            if not team:
                results[account.name] = "no teams configured"
                continue
            try:
                _client_for(session, account).probe(team.league_id)
                mark_account(session, account, ok=True)
                results[account.name] = "ok"
            except Exception as e:  # noqa: BLE001 - recorded, not swallowed
                mark_account(session, account, ok=False, error=str(e))
                results[account.name] = f"error: {type(e).__name__}"
    return results


def lineup_proposal(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.proposals.lineup import propose_lineup

    return propose_lineup(payload["slug"], scheduled=bool(payload.get("scheduled")))


def slot_fill_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.proposals.slot_fill import fill_zero_slots

    return fill_zero_slots(payload["slug"])


def slot_fill_fast_job(payload: dict[str, Any]) -> dict[str, Any]:
    """The kickoff lane's free-agent check for a starter ruled out with no one behind him: no
    model, no Reviewer (D62)."""
    from front_office.proposals.slot_fill import fill_zero_slots

    return fill_zero_slots(payload["slug"], fast=True)


def lineup_start_job(payload: dict[str, Any]) -> dict[str, Any]:
    """After a hole card's add is verified: the deterministic card that starts him, in the
    kickoff lane, from a read made with no session held; the Head Coach's explanation follows
    in its thread (D62)."""
    from front_office.proposals.lineup import propose_lineup

    slug = payload["slug"]
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        client = _client_for(session, account, fast=True)
        league_id = team.league_id
    read_at = datetime.now(UTC)
    with client:
        data = client.league(league_id)
    return propose_lineup(
        slug,
        review_it=False,
        fast=True,
        trigger=[{"name": payload.get("added") or "the new player", "to": "ADDED"}],
        payload=data,
        read_at=read_at,
    )


def execute(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.execution.executor import run_execution

    return run_execution(int(payload["execution_id"]), payload["_job_token"])


def waiver_result_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.execution.executor import waiver_result

    return waiver_result(int(payload["execution_id"]))


def reconcile_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.execution.executor import reconcile

    return reconcile(int(payload["execution_id"]))


def news_ingest(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.news.ingest import ingest_all

    return ingest_all(kickoff_window=bool(payload.get("kickoff_window")))


def scout_triage(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.news.triage import run_triage

    return run_triage([int(i) for i in payload["news_ids"]])


def gm_notes_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.agents.notes import gm_notes

    return gm_notes(int(payload.get("team_id") or 0), [int(i) for i in payload["news_ids"]])


def research_flagged_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.news.research import research_flagged

    return research_flagged()


def roster_scan_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.agents.opportunity import roster_scan

    return roster_scan(payload["slug"], trigger=payload.get("trigger"))


def status_check_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.news.kickoff import status_check

    return status_check(payload["slug"])


def policy_check_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.execution.policy import policy_check

    return policy_check(int(payload["proposal_id"]), int(payload["policy_version_id"]))


def lineup_explain_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.proposals.lineup import explain_in_thread

    return explain_in_thread(int(payload["proposal_id"]), payload["context"])


def briefing_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.agents.briefing import morning_briefing

    return morning_briefing()


def weekly_review_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.reports.review import weekly_reviews

    return weekly_reviews()


def spend_report_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.reports.spend import post_spend_report

    return post_spend_report()


def game_day_update_job(payload: dict[str, Any]) -> dict[str, Any]:
    from front_office.agents.game_update import game_day_update

    return game_day_update(payload["slug"], payload.get("label", "final"))


HANDLERS = {
    "game_day_update": game_day_update_job,
    "briefing": briefing_job,
    "weekly_review": weekly_review_job,
    "spend_report": spend_report_job,
    "status_check": status_check_job,
    "policy_check": policy_check_job,
    "lineup_explain": lineup_explain_job,
    "roster_scan": roster_scan_job,
    "research_flagged": research_flagged_job,
    "news_ingest": news_ingest,
    "scout_triage": scout_triage,
    "gm_notes": gm_notes_job,
    "league_sync": league_sync,
    "prune_snapshots": prune_snapshots,
    "cookie_health": cookie_health,
    "lineup_proposal": lineup_proposal,
    "slot_fill": slot_fill_job,
    "slot_fill_fast": slot_fill_fast_job,
    "lineup_start": lineup_start_job,
    "execute": execute,
    "reconcile": reconcile_job,
    "waiver_result": waiver_result_job,
}
