"""Daily upgrade scan -> one GM note per team when a move clears doctrine thresholds."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import (
    REPO_ROOT,
    ROLE_MODELS,
    build_model,
    load_prompt,
    run_recorded,
    web_search,
)
from front_office.agents.context import roster_context
from front_office.analysis.league import landscape
from front_office.analysis.upgrades import scan
from front_office.chat.surface import post_message
from front_office.db.models import EspnAccount, LeagueSnapshot, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

INSTRUCTIONS = (
    "\n\nYou are reviewing today's upgrade scan for one team. Decide whether any move is worth the "
    "owner's attention. Research the add on the web if his role or availability is uncertain. "
    "Apply the doctrine on drops: state the drop's cost and whether we could get him back. "
    "Say which horizon the move serves. If nothing clears the bar, set worth_telling false."
)


class OpportunityNote(BaseModel):
    worth_telling: bool
    headline: str = Field(description="one line under 16 words, naming the add and the drop")
    bullets: list[str] = Field(
        max_length=4, description="gain, drop cost, horizon, risk; one line each"
    )
    add: str | None = None
    drop: str | None = None
    horizon: str = Field(description="week | month | season | none")


def roster_scan(slug: str) -> dict[str, Any]:
    settings = get_settings()
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == slug)).scalar_one()
        acct = s.get(EspnAccount, team.account_id)
        cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
        snap = s.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one()
        ours = {
            x.espn_team_id
            for x in s.execute(select(Team).where(Team.league_id == team.league_id)).scalars()
        }
        payload, league_id, espn_team_id = snap.payload, team.league_id, team.espn_team_id
        team_id, channel_id, team_name = team.id, team.discord_channel_id, team.team_name
        recent = get_setting(s, f"opportunity_notes:{slug}", {})
        playbook = (REPO_ROOT / "playbook" / f"{slug}.md").read_text()[:5000]
        notes = get_setting(s, f"playbook_notes:{slug}", [])
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    result = scan(reads, payload, league_id, espn_team_id)
    fresh_cutoff = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    opportunities = [o for o in result["opportunities"] if recent.get(o["add"], "") < fresh_cutoff]
    if not opportunities:
        return {
            "opportunities": len(result["opportunities"]),
            "posted": False,
            "reason": "none new",
        }
    ctx = {
        "team": team_name,
        "opportunities": opportunities[:6],
        "roster": roster_context(payload, espn_team_id)["roster"],
        "landscape_summary": [
            {k: t[k] for k in ("name", "ours", "power_rank", "season_top", "espn_playoff_pct")}
            for t in landscape(payload, ours)["teams"]
        ],
        "playbook": playbook,
        "owner_notes": notes,
    }
    instructions, prompt_hash = load_prompt("gm")
    model, ms = build_model(ROLE_MODELS["gm"])
    agent = Agent(
        model,
        output_type=OpportunityNote,
        instructions=instructions + INSTRUCTIONS,
        capabilities=[web_search(max_uses=3)],
    )
    note, report_id = run_recorded(
        "gm",
        agent,
        "SCAN:\n" + json.dumps(ctx, indent=1, default=str),
        team_id=team_id,
        stage="opportunity",
        prompt_hash=prompt_hash,
        input_ref={"adds": [o["add"] for o in opportunities[:6]]},
        model_settings=ms,
    )
    if not note.worth_telling:
        return {
            "opportunities": len(opportunities),
            "posted": False,
            "reason": "gm declined",
            "report_id": report_id,
        }
    with session_scope() as s:
        recent = dict(get_setting(s, f"opportunity_notes:{slug}", {}))
        if note.add:
            recent[note.add] = datetime.now(UTC).isoformat()
        set_setting(s, f"opportunity_notes:{slug}", recent)
    if channel_id and settings.discord_bot_token:
        text = f"**Opportunity ({note.horizon}): {note.headline}**\n" + "\n".join(
            f"• {b}" for b in note.bullets[:4]
        )
        text += "\nSay `do it` and I log it; the add/drop card follows once roster moves execute."
        post_message(settings.discord_bot_token, channel_id, text, role="gm")
    return {
        "opportunities": len(opportunities),
        "posted": True,
        "add": note.add,
        "drop": note.drop,
        "report_id": report_id,
    }
