"""Daily research sweep: every rostered player with a status flag or no projection gets a web check.

Findings are stored as news items (source web_research) so they flow through triage and GM notes.
A finding that repeats the player's last one is stored (it keeps the verdict current) but not
triaged again, so an unchanged "still out" does not cost a triage and a GM note every day (D58).
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import load_prompt, role_model, run_recorded, web_search
from front_office.db.models import LeagueSnapshot, NewsItem, Team
from front_office.db.session import session_scope
from front_office.news.verdicts import UNAVAILABLE, latest_verdicts
from front_office.projections.ingest import roster_players

log = logging.getLogger(__name__)


class Availability(BaseModel):
    availability: str = Field(description="available | out | doubtful | questionable | unknown")
    reason: str = Field(description="one line: injury, suspension, exempt list, holdout, none")
    expected_return: str = Field(description="week or date if reported, else 'unknown'")
    summary: str = Field(description="two or three short sentences with the key facts and dates")
    sources: list[str] = Field(default_factory=list, description="source names with dates")


def _agent() -> tuple[Agent, Any, str]:
    instructions, prompt_hash = load_prompt("scout")
    model, settings = role_model("research")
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


def _teams_on_bye(session, season: int, period: int) -> set[str]:
    """NFL teams on bye this scoring period, from the cached ESPN schedule; empty if unknown."""
    from front_office.analysis.intel import cached, fetch_pro_schedule

    schedule = cached(session, f"pro_schedule:{season}", 24, lambda: fetch_pro_schedule(season))
    return {abbr for abbr, t in (schedule or {}).items() if t.get("bye") == period}


def flagged_players(session) -> list[tuple[int, str, str, str, int]]:
    """(player_id, name, nfl_team, status, team_id) for rostered players worth a look: a status
    tag, or no projection, unless the player is healthy and the team is on bye (no game is why
    there is no projection); and any player ESPN calls active whom a research verdict still has
    out, so the override that benches them is checked again (D58)."""
    rows = []
    byes: dict[tuple[int, int], set[str]] = {}
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not snap:
            continue
        key = (int(snap.payload["seasonId"]), int(snap.payload["scoringPeriodId"]))
        if key not in byes:
            byes[key] = _teams_on_bye(session, *key)
        rows += [(p, team.id, byes[key]) for p in roster_players(snap.payload, team.espn_team_id)]
    verdicts = latest_verdicts(session, [p.player_id for p, _, _ in rows])
    out = []
    seen: set[int] = set()
    for p, team_id, on_bye in rows:
        if p.player_id in seen or p.position in ("K", "D/ST"):
            continue
        no_projection = p.projection is None or p.projection == 0
        ruled_out = (verdicts.get(p.player_id) or {}).get("availability") or ""
        flagged = (
            p.injury_status != "ACTIVE"
            or (no_projection and p.nfl_team not in on_bye)
            or ruled_out.lower() in UNAVAILABLE
        )
        if flagged:
            seen.add(p.player_id)
            out.append((p.player_id, p.name, p.nfl_team, p.injury_status, team_id))
    return out


def _norm(text: str | None) -> str:
    return " ".join("".join(c for c in (text or "").lower() if c.isalnum() or c == " ").split())


def same_verdict(previous: dict[str, Any] | None, verdict: Availability) -> bool:
    """The new finding says what the last one said: same availability, reason and return."""
    return bool(previous) and all(
        _norm(previous.get(k)) == _norm(getattr(verdict, k))
        for k in ("availability", "reason", "expected_return")
    )


def research_flagged(max_players: int = 8, min_age_hours: int = 20) -> dict[str, Any]:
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
        targets = [t for t in targets if t[0] not in fresh][:max_players]
        before = latest_verdicts(session, [t[0] for t in targets])
    if not targets:
        return {"researched": 0}
    agent, settings, prompt_hash = _agent()
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    stored, unchanged = [], 0
    for pid, name, nfl_team, status, team_id in targets:
        prompt = (
            f"Player: {name} ({nfl_team}). ESPN fantasy status tag: {status}. Today is {today}. "
            "Is he available to play this week and going forward? Why or why not?"
        )
        try:
            verdict, report_id = run_recorded(
                "research",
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
        repeat = same_verdict(before.get(pid), verdict)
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
                        # ESPN's tag when checked: a later, better tag outranks this (D58).
                        "espn_status": status,
                        **({"unchanged": True} if repeat else {}),
                    },
                    "scope": {"reason": "rostered", "team_ids": [team_id], "player_ids": [pid]},
                },
            )
            session.add(row)
            session.flush()
            if repeat:
                unchanged += 1
            else:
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
    return {"researched": len(targets), "stored": len(stored), "unchanged": unchanged}
