"""Game-day updates: after the day's games, the GM tells the owner where things stand."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import build_role_model, ctx_json, load_prompt, run_recorded
from front_office.analysis.gameday import GAME_LENGTH
from front_office.analysis.live import LIVE_VIEWS, live_matchup
from front_office.chat.cards import log_channel_post
from front_office.chat.surface import post_message
from front_office.db.models import EspnAccount, LeagueSnapshot, Proposal, Team
from front_office.db.session import session_scope
from front_office.espn.reads import EspnReadClient
from front_office.news.kickoff import cached_kickoffs
from front_office.projections.ingest import roster_players
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

UPDATE_INSTRUCTIONS = (
    "\n\nYou are writing the owner's game-day update after today's games. Lead with the score and "
    "the state of the matchup (final, or what is still to play for both sides). Name who carried "
    "us and who fell short against projection, with numbers. If a player got hurt or a starter's "
    "status changed, that is the concern line. No decision is asked here unless a card is open."
)


class Update(BaseModel):
    headline: str = Field(description="one line under 16 words: score and the state of the matchup")
    bullets: list[str] = Field(
        max_length=4, description="who carried, who fell short, what's left, next"
    )
    concern: str | None = Field(default=None, description="one line if something needs watching")


def game_day_update(slug: str, label: str) -> dict[str, Any]:
    settings = get_settings()
    zone = ZoneInfo(settings.timezone)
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
        season, week = int(snap.payload["seasonId"]), int(snap.payload["scoringPeriodId"])
        ko = cached_kickoffs(s, season, week)
        roster = roster_players(snap.payload, team.espn_team_id)
        open_cards = [
            (p.reasoning or "").split("\n")[0]
            for p in s.execute(
                select(Proposal).where(Proposal.team_id == team.id, Proposal.status == "open")
            ).scalars()
        ]
        team_id, channel_id, team_name, league_id, espn_team_id = (
            team.id,
            team.discord_channel_id,
            team.team_name,
            team.league_id,
            team.espn_team_id,
        )
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    live = live_matchup(reads.league(league_id, views=LIVE_VIEWS), espn_team_id)
    if not live:
        return {"skipped": "no matchup"}
    now = datetime.now(UTC)
    nfl_by_name = {p.name: p.nfl_team for p in roster}
    for p in live["our_players"]:
        k = ko.get(nfl_by_name.get(p["name"], ""))
        if k is None:
            p["game"] = "unknown"
        elif now > k + GAME_LENGTH:
            p["game"] = "final"
        elif now >= k:
            p["game"] = "in progress"
        else:
            p["game"] = f"kicks {k.astimezone(zone):%a %-I:%M%p}"
    ctx = {
        "team": team_name,
        "label": label,
        "now": now.astimezone(zone).strftime("%a %-I:%M%p"),
        "matchup": live,
        "open_cards": open_cards,
    }
    instructions, prompt_hash = load_prompt("gm")
    model, ms = build_role_model("game_update")
    agent = Agent(
        model,
        output_type=Update,
        instructions=instructions + UPDATE_INSTRUCTIONS,
    )
    upd, report_id = run_recorded(
        "game_update",
        agent,
        "UPDATE CONTEXT:\n" + ctx_json(ctx),
        team_id=team_id,
        stage="game_update",
        prompt_hash=prompt_hash,
        input_ref={"label": label, "week": week},
        model_settings=ms,
    )
    text = f"**{upd.headline}**\n" + "\n".join(f"• {b}" for b in upd.bullets[:4])
    if upd.concern:
        text += f"\n• Watch: {upd.concern}"
    if open_cards:
        text += f"\nDecision pending: {open_cards[0]}"
    posted = False
    if channel_id and settings.discord_bot_token:
        try:
            post_message(settings.discord_bot_token, channel_id, text, role="gm")
            log_channel_post(channel_id, text)
            posted = True
        except Exception:  # noqa: BLE001 - the update is paid for; retry only the post
            logging.getLogger(__name__).warning("game update post failed; queuing retry")
            from front_office.jobs.queue import URGENT, enqueue

            with session_scope() as s:
                enqueue(
                    s,
                    "post_text",
                    {"channel_id": channel_id, "text": text, "role": "gm"},
                    idempotency_key=f"post_text:update:{report_id}",
                    priority=URGENT,
                    max_attempts=5,
                )
    return {
        "posted": posted,
        "report_id": report_id,
        "label": label,
        "score": (live["us"]["points"], live["them"]["points"]),
    }
