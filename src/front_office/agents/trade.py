"""Trade evaluation: the Personnel Director judges an offer, the Reviewer challenges it."""

from __future__ import annotations

import json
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
from front_office.agents.context import PRO_TEAMS, roster_context
from front_office.agents.reviewer import review
from front_office.analysis.intel import Intel
from front_office.analysis.league import landscape, rival_needs
from front_office.analysis.upgrades import _proj
from front_office.db.models import EspnAccount, Team
from front_office.db.session import get_setting, session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.snapshot import POSITION_LABELS, team_display_name
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

TRADE_INSTRUCTIONS = (
    "\n\nYou are judging a trade offer the way a personnel executive would. Work through the "
    "doctrine's evaluation lenses for every player on both sides (role and opportunity, "
    "situation, health, schedule including playoff weeks, market, roster fit), then weigh our "
    "starting lineup after the trade, roster slots freed or used, and the partner's needs (a "
    "counter should hit them). Research any player whose role is uncertain; cite dates. Give "
    "accept, decline, or counter with the exact ask, and one line per lens under `lenses`."
)


class TradeVerdict(BaseModel):
    verdict: str = Field(description="accept | decline | counter")
    confidence: int = Field(ge=0, le=100)
    reasons: list[str] = Field(max_length=4, description="one line each, with numbers")
    counter: str | None = Field(default=None, description="if counter: the exact ask")
    horizon: str = Field(default="season", description="week | month | season")
    lenses: list[str] = Field(
        default_factory=list, max_length=7, description="one line per evaluation lens"
    )


def _find_players(
    payload: dict[str, Any], names: list[str], intel: Intel | None = None
) -> list[dict[str, Any]]:
    """Locate players by name across every roster in the league, with intel when given."""
    season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    out = []
    wanted = [n.strip().lower() for n in names]
    for t in payload.get("teams", []):
        for e in t.get("roster", {}).get("entries", []):
            p = e["playerPoolEntry"]["player"]
            full = (p.get("fullName") or "").lower()
            if any(w == full or w in full for w in wanted):
                wk, ssn = _proj(p, season, period)
                out.append(
                    {
                        "name": p.get("fullName"),
                        "position": POSITION_LABELS.get(p.get("defaultPositionId")),
                        "nfl_team": PRO_TEAMS.get(p.get("proTeamId")),
                        "on_team": team_display_name(t),
                        "on_team_id": t.get("id"),
                        "proj_week": round(wk, 1) if wk is not None else None,
                        "proj_season": round(ssn, 1) if ssn is not None else None,
                        "status": p.get("injuryStatus"),
                        "pct_owned": (p.get("ownership") or {}).get("percentOwned"),
                        "outlook": (p.get("seasonOutlook") or "")[:300],
                        **({"intel": intel.profile(p)} if intel is not None else {}),
                    }
                )
    return out


def evaluate_trade(
    slug: str, we_give: list[str], we_get: list[str], other_team: str | None
) -> dict[str, Any]:
    settings = get_settings()
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == slug)).scalar_one()
        acct = s.get(EspnAccount, team.account_id)
        cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
        ours = {
            x.espn_team_id
            for x in s.execute(select(Team).where(Team.league_id == team.league_id)).scalars()
        }
        playbook = (REPO_ROOT / "playbook" / f"{slug}.md").read_text()[:5000]
        notes = get_setting(s, f"playbook_notes:{slug}", [])
        team_id, espn_team_id, league_id = team.id, team.espn_team_id, team.league_id
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    payload = reads.league(league_id)
    with session_scope() as s:
        intel = Intel.load(s, int(payload["seasonId"]), int(payload["scoringPeriodId"]))
    give = _find_players(payload, we_give, intel)
    get = _find_players(payload, we_get, intel)
    missing = [
        n
        for n in we_give + we_get
        if not any(n.lower() in (p["name"] or "").lower() for p in give + get)
    ]
    partner_ids = {p["on_team_id"] for p in get}
    if partner_ids & ours:
        return {
            "verdict": "decline",
            "confidence": 100,
            "reasons": ["That is one of our own teams; the staff never trades between them."],
        }
    L = landscape(payload, ours)
    needs = rival_needs(payload, ours)
    partner = next((n for n in needs if n["team_id"] in partner_ids), None)
    ctx = {
        "team": slug,
        "we_give": give,
        "we_get": get,
        "unresolved_names": missing,
        "partner": partner,
        "partner_roster_top": [
            {"name": p["name"], "position": p["position"], "proj_season": p["proj_season"]}
            for p in _find_players(payload, [""])
            if p["on_team_id"] in partner_ids
        ][:16],
        "our_roster": roster_context(payload, espn_team_id, intel=intel)["roster"],
        "league": [
            {k: t[k] for k in ("name", "ours", "power_rank", "season_top", "espn_playoff_pct")}
            for t in L["teams"]
        ],
        "playbook": playbook,
        "owner_notes": notes,
    }
    instructions, prompt_hash = load_prompt("personnel")
    model, ms = build_model(ROLE_MODELS["personnel"])
    agent = Agent(
        model,
        output_type=TradeVerdict,
        instructions=instructions + TRADE_INSTRUCTIONS,
        capabilities=[web_search(max_uses=3)],
    )
    verdict, report_id = run_recorded(
        "personnel",
        agent,
        "TRADE:\n" + json.dumps(ctx, indent=1, default=str),
        team_id=team_id,
        stage="trade",
        prompt_hash=prompt_hash,
        input_ref={"give": we_give, "get": we_get},
        model_settings=ms,
    )
    second = None
    try:
        counter_label = f"counter: {verdict.counter}" if verdict.counter else "counter"
        second = review(
            team_id=team_id,
            kind="trade",
            evidence={
                "we_give": give,
                "we_get": get,
                "our_roster": ctx["our_roster"],
                "partner": partner,
            },
            options=[
                {"label": "accept as offered"},
                {"label": "decline"},
                {"label": counter_label},
            ],
            proposal={
                "verdict": verdict.verdict,
                "reasons": verdict.reasons,
                "lenses": verdict.lenses,
                "counter": verdict.counter,
                "confidence": verdict.confidence,
            },
        )
    except Exception as e:  # noqa: BLE001
        second = {"error": repr(e)}
    return {
        **verdict.model_dump(),
        "report_id": report_id,
        "model": ROLE_MODELS["personnel"],
        "second_opinion": second,
        "unresolved_names": missing,
    }
