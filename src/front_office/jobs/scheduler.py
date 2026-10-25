"""Cron-style enqueuing with durable occurrence ids (DESIGN.md section 9)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor as APThreadPoolExecutor
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from front_office.db.models import Job, Team
from front_office.db.session import session_scope
from front_office.jobs.queue import (
    BACKGROUND,
    EXECUTION_KINDS,
    NORMAL,
    URGENT,
    enqueue,
    occurrence_key,
)
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _enqueue_occurrence(kind: str, scope: str, payload: dict, priority: int) -> None:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    with session_scope() as session:
        job = enqueue(
            session,
            kind,
            payload,
            idempotency_key=occurrence_key(kind, scope, now),
            priority=priority,
        )
        if job:
            log.info("scheduled %s for %s", kind, scope)


def enqueue_league_sync_all() -> None:
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for slug in slugs:
        _enqueue_occurrence("league_sync", slug, {"slug": slug}, NORMAL)


def enqueue_lineup_proposals(scheduled: bool = True) -> None:
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for slug in slugs:
        _enqueue_occurrence("lineup_proposal", slug, {"slug": slug, "scheduled": scheduled}, NORMAL)


def enqueue_news_ingest() -> None:
    _enqueue_occurrence("news_ingest", "all", {}, NORMAL)


def enqueue_research() -> None:
    _enqueue_occurrence("research_flagged", "all", {}, NORMAL)


def enqueue_roster_scans() -> None:
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for slug in slugs:
        _enqueue_occurrence("roster_scan", slug, {"slug": slug}, NORMAL)


def enqueue_claim_pass() -> None:
    """Tuesday afternoon: the richest pool of the week, before the league's waiver run."""
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for slug in slugs:
        _enqueue_occurrence(
            "roster_scan", f"claims:{slug}", {"slug": slug, "trigger": "waiver_window"}, NORMAL
        )


def enqueue_slot_fill_all() -> None:
    """Wednesday 10:00 PT, after the league's waiver run: the zero-slot pass for every team, the
    backstop for holes already there at the period flip (D62). Snapshots are not hourly, so this
    is the one run each week that is sure to come."""
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    for slug in slugs:
        _enqueue_occurrence("slot_fill", slug, {"slug": slug}, URGENT)


def enqueue_status_check(session, slug: str, now: datetime):
    """Queue a status check unless one for the team is already waiting: that one reads fresh data
    when it runs, so a second only adds to the line. It keeps its own deadline, so a stuck lane
    still shows on the watchdog."""
    waiting = session.execute(
        select(Job.id)
        .where(
            Job.kind == "status_check",
            Job.status == "queued",
            Job.payload["slug"].astext == slug,
        )
        .limit(1)
    ).scalar_one_or_none()
    if waiting:
        return None
    bucket = now.strftime("%Y%m%dT%H%M") + ("a" if now.second < 30 else "b")
    return enqueue(
        session,
        "status_check",
        {"slug": slug},
        idempotency_key=f"status_check:{slug}:{bucket}",
        priority=URGENT,
        deadline=now + timedelta(seconds=90),
        max_attempts=1,
    )


def kickoff_tick() -> None:
    """Every 30 seconds: queue a status check for each team with a starter near kickoff."""
    from front_office.news.kickoff import active_windows

    now = datetime.now(UTC)
    for w in active_windows(now):
        with session_scope() as session:
            enqueue_status_check(session, w["slug"], now)


def enqueue_briefing() -> None:
    _enqueue_occurrence("briefing", "all", {}, NORMAL)


def enqueue_weekly_review() -> None:
    _enqueue_occurrence("weekly_review", "all", {}, BACKGROUND)


def enqueue_spend_report() -> None:
    _enqueue_occurrence("spend_report", "all", {}, BACKGROUND)


def enqueue_prune() -> None:
    _enqueue_occurrence("prune_snapshots", "all", {}, BACKGROUND)


def plan_game_day() -> None:
    """Each morning (and at startup): book today's game-day updates from real kickoff times."""
    from front_office.analysis.gameday import plan_updates
    from front_office.db.models import LeagueSnapshot
    from front_office.news.kickoff import cached_kickoffs
    from front_office.projections.ingest import BENCH, IR, roster_players

    tz = get_settings().timezone
    now = datetime.now(UTC)
    with session_scope() as session:
        teams = session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars().all()
        for team in teams:
            snap = session.execute(
                select(LeagueSnapshot)
                .where(LeagueSnapshot.team_id == team.id)
                .order_by(LeagueSnapshot.taken_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if not snap:
                continue
            payload = snap.payload
            season, week = int(payload["seasonId"]), int(payload["scoringPeriodId"])
            ko = cached_kickoffs(session, season, week)
            involved: set[str] = set()
            opponent = None
            for m in payload.get("schedule", []):
                if m.get("matchupPeriodId") == week and "away" in m:
                    if m["home"]["teamId"] == team.espn_team_id:
                        opponent = m["away"]["teamId"]
                    elif m["away"]["teamId"] == team.espn_team_id:
                        opponent = m["home"]["teamId"]
            for tid in (team.espn_team_id, opponent):
                if tid is None:
                    continue
                involved |= {
                    p.nfl_team for p in roster_players(payload, tid) if p.slot not in (BENCH, IR)
                }
            for label, when in plan_updates(ko, involved, now, tz):
                if when <= now:
                    continue
                enqueue(
                    session,
                    "game_day_update",
                    {"slug": team.slug, "label": label},
                    idempotency_key=f"game_day_update:{team.slug}:{when.astimezone(UTC):%Y%m%d}:{label}",
                    priority=NORMAL,
                    run_at=when,
                    max_attempts=1,
                )


STUCK_AFTER = timedelta(minutes=5)  # an execution's own job reads back within a minute


def enqueue_stuck_reconciles(now: datetime | None = None) -> int:
    """An unsettled execution blocks every later move on its team (D63). One left mid-send
    (its worker died, or its read-back failed before D63) is read back from ESPN once no job
    is working on it; an uncertain one is read again each hour. One left before the send (its
    job ended with nothing sent) is failed and its card says so, and a job a dead worker left
    'stalled' is closed once its execution is settled (D64). Returns how many it acted on."""
    from front_office.db.models import Execution
    from front_office.execution.executor import abandon, close_stalled
    from front_office.execution.guards import NOT_SENT, UNSETTLED

    now = now or datetime.now(UTC)
    queued = 0
    dropped: list[int] = []
    with session_scope() as session:
        rows = session.execute(
            select(Execution).where(Execution.state.in_(UNSETTLED + NOT_SENT))
        ).scalars()
        for ex in rows.all():
            jobs = (
                session.execute(
                    select(Job).where(
                        Job.kind.in_(EXECUTION_KINDS),
                        Job.payload["execution_id"].as_integer() == ex.id,
                    )
                )
                .scalars()
                .all()
            )
            if any(
                j.status == "queued"
                or (
                    j.status == "running"
                    and j.lease_expires_at is not None
                    and j.lease_expires_at > now
                )
                for j in jobs
            ):
                continue
            since = (
                ex.sent_at
                or ex.intent_persisted_at
                or ex.started_at
                or max((j.created_at for j in jobs), default=None)
            )
            if since is None or now - since < STUCK_AFTER:
                continue
            if ex.state in NOT_SENT:
                dropped.append(ex.id)
                continue
            every = f"{now:%Y%m%dT%H}" if ex.state == "uncertain" else f"{now:%Y%m%dT%H%M}"
            if enqueue(
                session,
                "reconcile",
                {"execution_id": ex.id},
                idempotency_key=f"reconcile:{ex.id}:sweep-{every}",
                priority=URGENT,
                max_attempts=1,
            ):
                queued += 1
        stalled = session.execute(
            select(Job).where(Job.status == "stalled", Job.kind.in_(EXECUTION_KINDS))
        ).scalars()
        for job in stalled.all():
            ex_id = (job.payload or {}).get("execution_id")
            ex = session.get(Execution, int(ex_id)) if ex_id is not None else None
            if ex is None:
                job.status, job.finished_at = "failed", job.lease_expires_at or now
            elif ex.state not in UNSETTLED + NOT_SENT:
                close_stalled(session, ex.id, ex.state)
    for ex_id in dropped:
        try:
            if "abandoned" in abandon(ex_id):
                queued += 1
        except Exception:  # noqa: BLE001 - one bad row must not keep the rest stuck
            log.exception("could not fail abandoned execution %s", ex_id)
    return queued


def enqueue_cookie_health() -> None:
    _enqueue_occurrence("cookie_health", "all", {}, BACKGROUND)


def build_scheduler() -> AsyncIOScheduler:
    tz = get_settings().timezone
    # Every CronTrigger takes tz itself: a trigger built without one uses the host zone, not the
    # scheduler's, so on Render (UTC) the 7:00 scan ran at midnight Pacific.
    # Sync jobs on threads of their own, not the event loop's default executor; a job may start
    # up to a minute late instead of being skipped when the worker is busy (D59).
    sched = AsyncIOScheduler(
        timezone=tz,
        executors={"default": APThreadPoolExecutor(4)},
        job_defaults={"coalesce": True, "misfire_grace_time": 60},
    )
    sched.add_job(
        enqueue_league_sync_all,
        IntervalTrigger(minutes=10),
        id="league_sync_all",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_stuck_reconciles,
        IntervalTrigger(minutes=2),
        next_run_time=datetime.now(UTC) + timedelta(seconds=30),
        id="stuck_reconciles",
        replace_existing=True,
    )
    # A dead or expired model key is found within the hour, and a minute after a restart, even
    # when no job calls the model (D57). Runs on the scheduler, not a job lane, so a stuck lane
    # cannot hide it; the check is a free model listing.
    from front_office.agents.provider_health import check_providers

    sched.add_job(
        check_providers,
        IntervalTrigger(hours=1),
        next_run_time=datetime.now(UTC) + timedelta(minutes=1),
        id="provider_check",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_prune,
        CronTrigger(timezone=tz, hour=3, minute=0),
        id="prune_snapshots",
        replace_existing=True,
    )
    sched.add_job(
        plan_game_day,
        CronTrigger(timezone=tz, hour=6, minute=5),
        id="plan_game_day",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_cookie_health,
        CronTrigger(timezone=tz, hour=6, minute=0),
        id="cookie_health",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_news_ingest, IntervalTrigger(hours=1), id="news_ingest", replace_existing=True
    )
    sched.add_job(
        enqueue_news_ingest,
        CronTrigger(timezone=tz, day_of_week="sun", hour="9-20", minute="15,30,45"),
        id="news_ingest_sunday",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_research,
        CronTrigger(timezone=tz, hour=6, minute=30),
        id="research_flagged",
        replace_existing=True,
    )
    sched.add_job(
        kickoff_tick, IntervalTrigger(seconds=30), id="kickoff_tick", replace_existing=True
    )
    # The Personnel Director decides at 7:00 so the 7:45 briefing can carry his call in one line.
    sched.add_job(
        enqueue_briefing,
        CronTrigger(timezone=tz, hour=7, minute=45),
        id="briefing",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_claim_pass,
        CronTrigger(timezone=tz, day_of_week="tue", hour=16, minute=0),
        id="claim_pass_tue",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_weekly_review,
        CronTrigger(timezone=tz, day_of_week="tue", hour=9, minute=0),
        id="weekly_review",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_spend_report,
        CronTrigger(timezone=tz, day_of_week="mon", hour=9, minute=0),
        id="spend_report",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_roster_scans,
        CronTrigger(timezone=tz, hour=7, minute=0),
        id="roster_scan",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_slot_fill_all,
        CronTrigger(timezone=tz, day_of_week="wed", hour=10, minute=0),
        id="slot_fill_all",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_lineup_proposals,
        CronTrigger(timezone=tz, day_of_week="thu", hour=9, minute=0),
        id="lineup_thu",
        replace_existing=True,
    )
    sched.add_job(
        enqueue_lineup_proposals,
        CronTrigger(timezone=tz, day_of_week="sun", hour=8, minute=45),
        id="lineup_sun",
        replace_existing=True,
    )
    return sched
