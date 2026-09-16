"""Daily research sweep: every rostered player with a status flag or no projection gets a web check.

Findings are stored as news items (source web_research) so they flow through triage and GM notes.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import build_model, load_prompt, run_recorded, web_search
from front_office.db.models import LeagueSnapshot, NewsItem, Team
from front_office.db.session import session_scope
from front_office.projections.ingest import roster_players

log = logging.getLogger(__name__)

RESEARCH_MODEL = "anthropic:claude-sonnet-5"


class Availability(BaseModel):
    availability: str = Field(description="available | out | doubtful | questionable | unknown")
    reason: str = Field(description="one line: injury, suspension, exempt list, holdout, none")
    expected_return: str = Field(description="week or date if reported, else 'unknown'")
    summary: str = Field(description="two or three short sentences with the key facts and dates")
    sources: list[str] = Field(default_factory=list, description="source names with dates")


def _agent() -> tuple[Agent, Any, str]:
    instructions, prompt_hash = load_prompt("scout")
    model, settings = build_model(RESEARCH_MODEL, cache_messages="5m")
    agent = Agent(
        model,
        output_type=Availability,
        instructions=instructions
        + "\n\nYou are researching one player's real-world availability on the web: injuries, "
        "suspensions, exempt list, legal matters, holdouts, trades. Search before answering. "
        "Report only what sources say, with dates. If nothing is reported, say unknown.",
        capabilities=[web_search(max_uses=3)],
    )
    return agent, settings, prompt_hash


def flagged_players(session) -> list[tuple[int, str, str, str, int]]:
    """(player_id, name, nfl_team, status, team_id) for rostered players worth a look."""
    out = []
    seen: set[int] = set()
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not snap:
            continue
        for p in roster_players(snap.payload, team.espn_team_id):
            if p.player_id in seen:
                continue
            flagged = p.injury_status != "ACTIVE" or p.projection is None or p.projection == 0
            if flagged and p.position not in ("K", "D/ST"):
                seen.add(p.player_id)
                out.append((p.player_id, p.name, p.nfl_team, p.injury_status, team.id))
    return out


def research_flagged(max_players: int = 8, min_age_hours: int = 20) -> dict[str, Any]:
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    with session_scope() as session:
        targets = flagged_players(session)
        since = datetime.now(UTC) - timedelta(hours=min_age_hours)
        fresh = {
            int(pid)
            for r in session.execute(
                select(NewsItem).where(
                    NewsItem.source == "web_research", NewsItem.fetched_at >= since
                )
            ).scalars()
            for pid in (r.player_ids or [])
        }
        # A retry after a mid-loop failure must not re-bill players already researched
        # today, so the dedupe runs before any model call, not after.
        done_today = {
            sid
            for (sid,) in session.execute(
                select(NewsItem.source_id).where(
                    NewsItem.source == "web_research",
                    NewsItem.source_id.in_([f"{t[0]}:{today}" for t in targets]),
                )
            )
        }
        targets = [t for t in targets if t[0] not in fresh and f"{t[0]}:{today}" not in done_today][
            :max_players
        ]
    if not targets:
        return {"researched": 0}
    agent, settings, prompt_hash = _agent()
    stored = []
    for pid, name, nfl_team, status, team_id in targets:
        prompt = (
            f"Player: {name} ({nfl_team}). ESPN fantasy status tag: {status}. Today is {today}. "
            "Is he available to play this week and going forward? Why or why not?"
        )
        try:
            verdict, report_id = run_recorded(
                "scout_briefing",
                agent,
                prompt,
                team_id=team_id,
                stage="research",
                prompt_hash=prompt_hash,
                input_ref={"player_id": pid},
                model_settings=settings,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("research for %s failed: %r", name, e)
            continue
        headline = f"Research: {name} is {verdict.availability} ({verdict.reason})"
        body = verdict.summary + (
            " Sources: " + "; ".join(verdict.sources) if verdict.sources else ""
        )
        h = hashlib.sha256(
            f"web_research|{pid}|{today}|{verdict.availability}".encode()
        ).hexdigest()
        with session_scope() as session:
            if session.execute(select(NewsItem.id).where(NewsItem.content_hash == h)).first():
                continue
            row = NewsItem(
                source="web_research",
                source_id=f"{pid}:{today}",
                published_at=datetime.now(UTC),
                headline=headline,
                body=body,
                player_ids=[pid],
                content_hash=h,
                triage={
                    "meta": {
                        "report_id": report_id,
                        "availability": verdict.availability,
                        "reason": verdict.reason,
                        "expected_return": verdict.expected_return,
                    },
                    "scope": {"reason": "rostered", "team_ids": [team_id], "player_ids": [pid]},
                },
            )
            session.add(row)
            session.flush()
            stored.append(row.id)
    if stored:
        from front_office.jobs.queue import URGENT, enqueue

        with session_scope() as session:
            enqueue(
                session,
                "scout_triage",
                {"news_ids": stored},
                idempotency_key=f"scout_triage:research:{min(stored)}-{max(stored)}",
                priority=URGENT,
            )
    return {"researched": len(targets), "stored": len(stored)}
