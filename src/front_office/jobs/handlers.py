"""Job handlers. Each runs in a worker thread with its own database session."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.db.models import EspnAccount, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import CookieError, EspnReadClient
from front_office.espn.snapshot import summarize
from front_office.espn.store import mark_account, store_snapshot
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _client_for(session, account: EspnAccount) -> EspnReadClient:
    settings = get_settings()
    vault = Vault(settings.secret_key)
    return EspnReadClient(
        settings.espn_reads_base, settings.season, espn_cookies(session, vault, account.name)
    )


def league_sync(payload: dict[str, Any]) -> dict[str, Any]:
    slug = payload["slug"]
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        client = _client_for(session, account)
        try:
            data = client.league(team.league_id)
        except CookieError as e:
            mark_account(session, account, ok=False, error=str(e))
            raise
        mark_account(session, account, ok=True)
        snap, inserted = store_snapshot(session, team, data)
        summary = summarize(data, team.team_name)
        if inserted:
            _maybe_propose(session, team, data)
        return {
            "snapshot_id": snap.id,
            "inserted": inserted,
            "scoring_period": snap.scoring_period,
            "settings_hash": snap.settings_hash,
            "my_team": (summary.get("my_team") or {}).get("name"),
        }


MIN_GAIN = 1.0
URGENT_GAIN = 5.0
PROPOSE_GAP = timedelta(hours=3)
URGENT_STATUSES = {"OUT", "INJURY_RESERVE", "SUSPENSION"}


def _maybe_propose(session, team: Team, payload: dict[str, Any]) -> None:
    """Event-driven cards: when a fresh snapshot shows a worthwhile move, queue a proposal.

    Throttled per team: projection jitter re-crosses MIN_GAIN with a new move-set digest
    on ordinary 10-minute syncs, and every proposal costs a head-coach + two reviewer
    runs. A sidelined starter or a large gain bypasses the gap — but only when no lineup
    card is already open: while the owner has a card in hand, superseding it every sync
    over jitter is exactly the churn the gap exists to stop.
    """
    from front_office.jobs.queue import NORMAL, enqueue
    from front_office.optimizer.lineup import optimize
    from front_office.projections.ingest import BENCH, IR, roster_players
    from front_office.proposals.binding import canonical_items
    from front_office.proposals.service import open_proposal

    if not team.espn_team_id:
        return
    players = roster_players(payload, team.espn_team_id)
    result = optimize(players, payload["settings"]["rosterSettings"]["lineupSlotCounts"])
    if not result.moves or result.gain < MIN_GAIN:
        return
    items = [
        {"player_id": m.player_id, "from_slot": m.from_slot, "to_slot": m.to_slot}
        for m in result.moves
    ]
    current = open_proposal(session, team.id, "lineup")
    if current and canonical_items(current.items) == canonical_items(items):
        return
    urgent = current is None and (
        result.gain >= URGENT_GAIN
        or any(
            p.slot not in (BENCH, IR) and (p.injury_status or "").upper() in URGENT_STATUSES
            for p in players
        )
    )
    now = datetime.now(UTC)
    if not urgent:
        last = get_setting(session, f"lineup_propose_at:{team.slug}")
        if last and datetime.fromisoformat(last) > now - PROPOSE_GAP:
            log.info("lineup gain %.1f for %s inside propose gap; holding", result.gain, team.slug)
            return
    import hashlib

    digest = hashlib.sha256(str(canonical_items(items)).encode()).hexdigest()[:12]
    key = f"lineup_proposal:{team.slug}:sync-{payload.get('scoringPeriodId')}-{digest}"
    job = enqueue(
        session,
        "lineup_proposal",
        {"slug": team.slug, "scheduled": False},
        idempotency_key=key,
        priority=NORMAL,
    )
    if job:
        set_setting(session, f"lineup_propose_at:{team.slug}", now.isoformat())
    log.info("lineup change worth %.1f for %s; proposal queued", result.gain, team.slug)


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


def post_card_job(payload: dict[str, Any]) -> dict[str, Any]:
    """Retry a failed decision-card post. The model work is already paid for and stored;
    only the Discord side is redone here, so a flaky post never re-runs agents.

    Posts only if the card is still the live one: during an outage a newer version may
    supersede it (or a standing rule may decide it), and a stale card with live buttons
    must not land below the current card.
    """
    from front_office.chat.cards import LAST_THREAD, post_decision_card, update_card
    from front_office.db.models import Proposal

    with session_scope() as session:
        prop = session.get(Proposal, payload["proposal_id"])
        stale = (
            prop is None
            or prop.status != "open"
            or prop.version != payload["version"]
            or prop.discord_message_id is not None
        )
    if stale:
        return {"skipped": "card is no longer the live open version"}
    if payload.get("old_msg"):
        update_card(payload["channel_id"], payload["old_msg"], "Superseded by a newer card below.")
    message_id = post_decision_card(
        payload["channel_id"],
        payload["card"],
        payload["detail"],
        proposal_id=payload["proposal_id"],
        version=payload["version"],
        role=payload.get("role", "gm"),
        thread_name=payload.get("thread_name") or "Decision",
    )
    with session_scope() as session:
        prop = session.get(Proposal, payload["proposal_id"])
        if prop:
            prop.discord_message_id = message_id
            if payload.get("set_thread"):
                prop.discord_thread_id = LAST_THREAD.get("id")
        then = payload.get("then_explain")
        if then:
            from front_office.jobs.queue import NORMAL, enqueue

            enqueue(
                session,
                "lineup_explain",
                {"proposal_id": then["proposal_id"], "context": then["context"]},
                idempotency_key=f"lineup_explain:{then['proposal_id']}",
                priority=NORMAL,
            )
    return {"posted": True, "message_id": message_id}


def post_text_job(payload: dict[str, Any]) -> dict[str, Any]:
    """Retry a failed plain post (note, game update, briefing) without re-running agents."""
    from front_office.chat.cards import channel_id_for, log_channel_post
    from front_office.chat.surface import post_message

    settings = get_settings()
    role = payload.get("role", "gm")
    channel_id = payload.get("channel_id") or channel_id_for(payload["channel_name"])
    post_message(settings.discord_bot_token, channel_id, payload["text"], role=role)
    if payload.get("log", True):
        log_channel_post(channel_id, payload["text"], role=role)
    return {"posted": True}


HANDLERS = {
    "post_card": post_card_job,
    "post_text": post_text_job,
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
    "execute": execute,
    "reconcile": reconcile_job,
    "waiver_result": waiver_result_job,
}
