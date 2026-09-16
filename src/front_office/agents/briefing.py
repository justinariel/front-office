"""The 7:30am briefing: per team, what changed, what is pending, how the week looks."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import func, select

from front_office.agents.base import ROLE_MODELS, build_model, ctx_json, load_prompt, run_recorded
from front_office.analysis.league import landscape
from front_office.chat.cards import channel_id_for
from front_office.chat.surface import post_message
from front_office.db.models import Execution, LeagueSnapshot, ModelCall, NewsItem, Proposal, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.news.kickoff import cached_kickoffs
from front_office.projections.ingest import BENCH, IR, roster_players
from front_office.settings import get_settings


class TeamBrief(BaseModel):
    team: str
    headline: str = Field(description="one line, under 16 words")
    bullets: list[str] = Field(max_length=4)


class Briefing(BaseModel):
    teams: list[TeamBrief]


def personnel_today(session, slug: str, tz: str, now: datetime | None = None) -> dict | None:
    """The Personnel Director's most recent call, if it was made today (owner's time zone)."""
    row = get_setting(session, f"personnel_today:{slug}")
    if not row:
        return None
    now = now or datetime.now(UTC)
    at = datetime.fromisoformat(row["at"])
    if at.astimezone(ZoneInfo(tz)).date() != now.astimezone(ZoneInfo(tz)).date():
        return None
    return {k: v for k, v in row.items() if k != "at" and v is not None}


def _team_context(session, team: Team, since: datetime, tz: str) -> dict[str, Any]:
    snap = session.execute(
        select(LeagueSnapshot)
        .where(LeagueSnapshot.team_id == team.id)
        .order_by(LeagueSnapshot.taken_at.desc())
        .limit(1)
    ).scalar_one()
    payload = snap.payload
    roster = roster_players(payload, team.espn_team_id)
    pids = {p.player_id for p in roster}
    news = []
    for r in session.execute(
        select(NewsItem)
        .where(NewsItem.fetched_at >= since)
        .order_by(NewsItem.published_at.desc().nullslast())
    ).scalars():
        v = (r.triage or {}).get("verdict") or {}
        if v.get("severity") in ("none", None) and r.source != "web_research":
            continue
        if not (set(int(x) for x in (r.player_ids or [])) & pids):
            continue
        news.append(
            {
                "source": r.source,
                "headline": r.headline,
                "summary": v.get("summary"),
                "severity": v.get("severity"),
            }
        )
        if len(news) >= 10:
            break
    open_cards = [
        {
            "proposal_id": p.id,
            "kind": p.kind,
            "summary": (p.reasoning or "").split("\n")[0],
            "expires": p.expires_at.astimezone(ZoneInfo(tz)).strftime("%a %-I:%M%p"),
        }
        for p in session.execute(
            select(Proposal).where(Proposal.team_id == team.id, Proposal.status == "open")
        ).scalars()
    ]
    pending = [
        {"execution": e.id, "state": e.state}
        for e in session.execute(
            select(Execution).where(
                Execution.team_id == team.id, Execution.state.in_(("pending_waiver", "uncertain"))
            )
        ).scalars()
    ]
    ours = {
        x.espn_team_id
        for x in session.execute(select(Team).where(Team.league_id == team.league_id)).scalars()
    }
    L = landscape(payload, ours)
    me = next((t for t in L["teams"] if t["team_id"] == team.espn_team_id), {})
    matchup = next((m for m in L["matchups"] if team.espn_team_id in (m["home"], m["away"])), None)
    season, week = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    ko = cached_kickoffs(session, season, week)
    now = datetime.now(UTC)
    today = [
        {
            "player": p.name,
            "kickoff": ko[p.nfl_team].astimezone(ZoneInfo(tz)).strftime("%a %-I:%M%p"),
        }
        for p in roster
        if p.slot not in (BENCH, IR)
        and p.nfl_team in ko
        and 0 <= (ko[p.nfl_team] - now).total_seconds() <= 36 * 3600
    ]
    flagged = [
        {"player": p.name, "status": p.injury_status, "slot": p.slot}
        for p in roster
        if p.injury_status != "ACTIVE"
    ]
    return {
        "team": team.team_name,
        "week": week,
        "record": me.get("record"),
        "power_rank": me.get("power_rank"),
        "espn_playoff_pct": me.get("espn_playoff_pct"),
        "matchup": matchup,
        "open_cards": open_cards,
        "pending_executions": pending,
        "roster": [
            {
                "name": p.name,
                "pos": p.position,
                "slot": "bench" if p.slot == BENCH else "IR" if p.slot == IR else "starter",
                "status": p.injury_status,
            }
            for p in roster
        ],
        "flagged_players": flagged,
        "kickoffs_next_36h": today[:6],
        "news_since_last_briefing": news,
        "personnel_today": personnel_today(session, team.slug, tz),
    }


def morning_briefing() -> dict[str, Any]:
    settings = get_settings()
    with session_scope() as session:
        last = get_setting(session, "briefing_at")
        since = datetime.fromisoformat(last) if last else datetime.now(UTC) - timedelta(hours=24)
        teams = (
            session.execute(select(Team).where(Team.validated_at.is_not(None)).order_by(Team.id))
            .scalars()
            .all()
        )
        ctx = {"teams": [_team_context(session, t, since, settings.timezone) for t in teams]}
        day_ago = datetime.now(UTC) - timedelta(hours=24)
        ctx["spend_last_24h_usd"] = float(
            session.execute(
                select(func.coalesce(func.sum(ModelCall.cost_usd), 0)).where(
                    ModelCall.created_at >= day_ago
                )
            ).scalar_one()
        )
    instructions, prompt_hash = load_prompt("briefing")
    model, ms = build_model(ROLE_MODELS["scout_briefing"])
    agent = Agent(model, output_type=Briefing, instructions=instructions)
    brief, report_id = run_recorded(
        "scout_briefing",
        agent,
        "TODAY:\n" + ctx_json(ctx),
        team_id=None,
        stage="briefing",
        prompt_hash=prompt_hash,
        input_ref={"teams": [t["team"] for t in ctx["teams"]]},
        model_settings=ms,
    )
    lines = [f"**Morning briefing · {datetime.now(ZoneInfo(settings.timezone)):%a %b %-d}**"]
    for tb in brief.teams:
        lines.append(f"\n**{tb.team}: {tb.headline}**")
        lines += [f"• {b}" for b in tb.bullets[:4]]
    text = "\n".join(lines)
    posted = False
    if settings.discord_bot_token:
        try:
            post_message(
                settings.discord_bot_token, channel_id_for("briefings"), text, role="scout"
            )
            posted = True
        except Exception:  # noqa: BLE001 - the briefing is paid for; retry only the post
            logging.getLogger(__name__).warning("briefing post failed; queuing retry")
            from front_office.jobs.queue import URGENT, enqueue

            with session_scope() as session:
                enqueue(
                    session,
                    "post_text",
                    {"channel_name": "briefings", "text": text, "role": "scout", "log": False},
                    idempotency_key=f"post_text:briefing:{report_id}",
                    priority=URGENT,
                    max_attempts=5,
                )
    with session_scope() as session:
        set_setting(session, "briefing_at", datetime.now(UTC).isoformat())
    return {
        "posted": posted,
        "report_id": report_id,
        "teams": len(brief.teams),
    }
