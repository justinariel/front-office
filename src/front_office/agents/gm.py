"""The General Manager. First duty: draft each team's playbook sections for owner approval."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import REPO_ROOT, ROLE_MODELS, build_model, load_prompt, run_recorded
from front_office.agents.context import roster_context
from front_office.db.models import LeagueSnapshot, Team
from front_office.db.session import session_scope


class PlayerCall(BaseModel):
    player: str
    reason: str = Field(description="one sentence, citing a number or fact from the data")


class SlotPosture(BaseModel):
    slot: str
    posture: str = Field(description="floor or upside")
    reason: str


class Brief(BaseModel):
    ask: str = Field(description="one line under 12 words: what the owner must decide")
    bullets: list[str] = Field(
        min_length=3,
        max_length=5,
        description="three to five lines, each under 14 words, the calls that matter most",
    )


class PlaybookDraft(BaseModel):
    brief: Brief
    team_assessment: str = Field(
        description="two to four sentences on strengths, weaknesses, and how this roster wins"
    )
    untouchables: list[PlayerCall]
    handcuffs_to_protect: list[PlayerCall] = Field(
        description="backups to our top backs; say 'acquire' if not rostered"
    )
    watchlist: list[PlayerCall] = Field(
        description="rostered players to watch closely, or types of free agents to look for"
    )
    risk_posture: list[SlotPosture]
    first_two_weeks: list[str] = Field(description="concrete priorities, each one sentence")
    unknowns: list[str] = Field(description="what you could not assess from the data given")


def _agent() -> tuple[Agent, object, str]:
    instructions, prompt_hash = load_prompt("gm")
    doctrine = (REPO_ROOT / "playbook" / "DOCTRINE.md").read_text()
    model, settings = build_model(ROLE_MODELS["gm"])
    agent = Agent(
        model, output_type=PlaybookDraft, instructions=instructions + "\n\nDOCTRINE:\n" + doctrine
    )
    return agent, settings, prompt_hash


def draft_playbook(slug: str) -> tuple[PlaybookDraft, int, dict]:
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one()
        ctx = roster_context(snap.payload, team.espn_team_id)
        team_id, snapshot_id, taken = team.id, snap.id, snap.taken_at.isoformat()
    agent, settings, prompt_hash = _agent()
    prompt = (
        "Draft the owner-specific playbook sections for this team. Use only the data below.\n\n"
        f"DATA (from ESPN snapshot taken {taken}):\n{json.dumps(ctx, indent=1)}"
    )
    draft, report_id = run_recorded(
        "gm",
        agent,
        prompt,
        team_id=team_id,
        stage="playbook_draft",
        prompt_hash=prompt_hash,
        input_ref={
            "snapshot_id": snapshot_id,
            "sources": [{"source": "espn_snapshot", "id": snapshot_id, "taken_at": taken}],
        },
        model_settings=settings,
    )
    return draft, report_id, ctx


def render_playbook(team_name: str, draft: PlaybookDraft, report_id: int) -> str:
    lines = [
        f"# {team_name} — playbook draft (GM report {report_id})",
        "",
        draft.team_assessment,
        "",
    ]

    def section(title, items):
        lines.append(f"## {title}")
        lines.extend(f"- **{i.player}**: {i.reason}" for i in items) if items else lines.append(
            "- none"
        )
        lines.append("")

    section("Untouchables", draft.untouchables)
    section("Handcuffs to protect", draft.handcuffs_to_protect)
    section("Watchlist", draft.watchlist)
    lines.append("## Risk posture by slot")
    lines.extend(f"- **{s.slot}**: {s.posture}. {s.reason}" for s in draft.risk_posture)
    lines.append("")
    lines.append("## First two weeks")
    lines.extend(f"- {p}" for p in draft.first_two_weeks)
    lines.append("")
    lines.append("## Unknowns")
    lines.extend(f"- {u}" for u in draft.unknowns)
    lines.append("")
    return "\n".join(lines)


def latest_draft_report(slug: str) -> tuple[int, str, dict]:
    from front_office.db.models import AgentReport

    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        report = session.execute(
            select(AgentReport)
            .where(AgentReport.team_id == team.id, AgentReport.stage == "playbook_draft")
            .order_by(AgentReport.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if report is None:
            raise RuntimeError(f"no playbook draft stored for {slug}; run `fo playbook draft`")
        return report.id, team.team_name, report.output


def render_card(slug: str, draft: PlaybookDraft) -> str:
    """One card, one decision: confirm the untouchables. Everything else is context in the thread."""
    names = ", ".join(c.player for c in draft.untouchables)
    lines = [
        f"**Decision: are these untouchable? {names}**",
        "Untouchable means the staff never proposes trading or dropping them.",
        "Reply `yes` or `no`, or name who to add or remove.",
        f"Context in the thread. File: `playbook/{slug}.proposed.md`",
    ]
    return "\n".join(lines)


def write_proposed(slug: str, text: str) -> Path:
    path = REPO_ROOT / "playbook" / f"{slug}.proposed.md"
    path.write_text(text)
    return path
