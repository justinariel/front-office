"""Scout triage job: batch in-scope items, record verdicts, and tell the GM what to do with them."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.agents.scout import triage
from front_office.analysis.intel import norm_name
from front_office.db.models import LeagueSnapshot, NewsItem, Player, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.snapshot import SLOT_LABELS
from front_office.jobs.queue import NORMAL, URGENT, enqueue

log = logging.getLogger(__name__)

BATCH = 12
EVENT_SCAN_GAP = timedelta(hours=3)  # at most one news-triggered Personnel decision per team


def worth_a_note(verdict: Any, scope_reason: str | None) -> bool:
    """Rostered and watchlist news: medium or higher, or action needed. News about players on
    nobody's roster: only high severity that names who benefits, so the channels stay quiet."""
    severity = getattr(verdict, "severity", None)
    if scope_reason == "nfl":
        return severity == "high" and bool(getattr(verdict, "opportunity_for", None))
    return severity in ("medium", "high") or bool(getattr(verdict, "action_needed", False))


def schedule_event_scans(session, news_ids: list[int], now: datetime | None = None) -> list[str]:
    """High-severity news that opens a role gets a Personnel decision now, not at 7am. Throttled
    per team so a busy Sunday costs a handful of decisions, not one per headline."""
    now = now or datetime.now(UTC)
    queued = []
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        last = get_setting(session, f"event_scan_at:{team.slug}")
        if last and datetime.fromisoformat(last) > now - EVENT_SCAN_GAP:
            continue
        job = enqueue(
            session,
            "roster_scan",
            {"slug": team.slug, "trigger": "news", "news_ids": news_ids[:10]},
            idempotency_key=f"roster_scan:news:{team.slug}:{now:%Y%m%d%H}",
            priority=URGENT,
        )
        if job:
            set_setting(session, f"event_scan_at:{team.slug}", now.isoformat())
            queued.append(team.slug)
    return queued


def _ours_by_name(session) -> dict[str, set[int]]:
    """Normalized name -> our team ids rostering that player (any slot, bench and IR included),
    for names that match one player only (league rosters and Sleeper's active players)."""
    from front_office.news.ingest import name_index

    by_id: dict[int, set[int]] = {}
    names: dict[int, str] = {}
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        t = next(
            (t for t in (snap.payload["teams"] if snap else []) if t["id"] == team.espn_team_id),
            None,
        )
        for e in (t or {}).get("roster", {}).get("entries", []):
            pid = int(e["playerId"])
            by_id.setdefault(pid, set()).add(team.id)
            names[pid] = e["playerPoolEntry"]["player"].get("fullName") or ""
    index = name_index(session, names)
    return {name: by_id[pid] for name, pid in index.items() if pid in by_id}


def _roster_context(session) -> dict[int, dict[str, Any]]:
    """player_id -> {name, position, teams: [{slug, slot, projection}]} from latest snapshots."""
    out: dict[int, dict[str, Any]] = {}
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not snap:
            continue
        t = next((t for t in snap.payload["teams"] if t["id"] == team.espn_team_id), None)
        for e in (t or {}).get("roster", {}).get("entries", []):
            p = e["playerPoolEntry"]["player"]
            entry = out.setdefault(
                int(e["playerId"]),
                {"name": p.get("fullName"), "position": p.get("defaultPositionId"), "teams": []},
            )
            entry["teams"].append(
                {
                    "team": team.team_name,
                    "slot": SLOT_LABELS.get(e["lineupSlotId"], e["lineupSlotId"]),
                    "status": p.get("injuryStatus"),
                }
            )
    return out


def run_triage(news_ids: list[int]) -> dict[str, Any]:
    with session_scope() as session:
        rows = session.execute(select(NewsItem).where(NewsItem.id.in_(news_ids))).scalars().all()
        rows = [r for r in rows if not (r.triage or {}).get("verdict")]
        if not rows:
            return {"triaged": 0}
        roster = _roster_context(session)
        ours = _ours_by_name(session)
        players = {
            p.espn_id: p
            for p in session.execute(
                select(Player).where(
                    Player.espn_id.in_([pid for r in rows for pid in (r.player_ids or [])])
                )
            ).scalars()
        }
        payload = []
        for r in rows:
            pl = []
            for pid in r.player_ids or []:
                info = roster.get(int(pid))
                p = players.get(int(pid))
                pl.append(
                    {
                        "name": (info or {}).get("name") or (p.name if p else str(pid)),
                        "nfl_team": p.nfl_team if p else None,
                        "depth_chart": f"{p.depth_chart_position}{p.depth_chart_order}"
                        if p and p.depth_chart_position
                        else None,
                        "on_our_teams": (info or {}).get("teams", []),
                    }
                )
            payload.append(
                {
                    "news_id": r.id,
                    "source": r.source,
                    "published": r.published_at.isoformat() if r.published_at else None,
                    "headline": r.headline,
                    "body": (r.body or "")[:600],
                    "players": pl,
                    "scope": (r.triage or {}).get("scope"),
                }
            )
        by_id = {r.id: r for r in rows}
        team_ids_for = {
            r.id: set((r.triage or {}).get("scope", {}).get("team_ids", [])) for r in rows
        }
        reason_for = {r.id: ((r.triage or {}).get("scope") or {}).get("reason") for r in rows}

    notify: dict[int, list[int]] = {}  # team_id -> news ids worth the GM's attention
    urgent: list[int] = []  # a role opened somewhere: the Personnel Director looks now
    triaged = 0
    for i in range(0, len(payload), BATCH):
        batch = payload[i : i + BATCH]
        result, report_id = triage(batch)
        with session_scope() as session:
            for v in result.items:
                row = session.get(NewsItem, v.news_id)
                if not row:
                    continue
                row.triage = {
                    **(row.triage or {}),
                    "verdict": v.model_dump(),
                    "report_id": report_id,
                    "triaged_at": datetime.now(UTC).isoformat(),
                }
                triaged += 1
                if worth_a_note(v, reason_for.get(v.news_id)):
                    # News that names none of our players can still open a job for one of them
                    # (our backup takes over): that team's note can start them; #front-office
                    # (team 0) gets the rest (D58).
                    gains = set().union(*(ours.get(norm_name(n), set()) for n in v.opportunity_for))
                    for tid in team_ids_for.get(v.news_id, set()) or gains or [0]:
                        notify.setdefault(tid, []).append(v.news_id)
                if v.severity == "high" and (v.action_needed or v.opportunity_for):
                    urgent.append(v.news_id)
    with session_scope() as session:
        scans = schedule_event_scans(session, urgent) if urgent else []
        for tid, ids in notify.items():
            key = f"gm_notes:{tid}:{min(ids)}-{max(ids)}"
            enqueue(
                session,
                "gm_notes",
                {"team_id": tid, "news_ids": ids},
                idempotency_key=key,
                priority=URGENT if any(by_id[i].source == "espn_player" for i in ids) else NORMAL,
            )
    return {
        "triaged": triaged,
        "notify": {k: len(v) for k, v in notify.items()},
        "event_scans": scans,
    }
