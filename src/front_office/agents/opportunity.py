"""Daily roster scan: the Personnel Director decides; a decision becomes one reviewed card."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.agents.base import REPO_ROOT
from front_office.agents.context import roster_context
from front_office.agents.personnel import decide_roster_move
from front_office.analysis.league import landscape
from front_office.analysis.upgrades import scan
from front_office.db.models import EspnAccount, LeagueSnapshot, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def personnel_context(slug: str) -> dict[str, Any]:
    """Everything the Personnel Director looks at: scan, roster, landscape, playbook, notes."""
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
        team_name = team.team_name
        playbook = (REPO_ROOT / "playbook" / f"{slug}.md").read_text()[:5000]
        notes = get_setting(s, f"playbook_notes:{slug}", [])
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    result = scan(reads, payload, league_id, espn_team_id)
    return {
        "team": team_name,
        "opportunities": result["opportunities"][:8],
        "drop_candidates": result.get("drop_candidates", []),
        "roster": roster_context(payload, espn_team_id)["roster"],
        "landscape_summary": [
            {k: t[k] for k in ("name", "ours", "power_rank", "season_top", "espn_playoff_pct")}
            for t in landscape(payload, ours)["teams"]
        ],
        "playbook": playbook,
        "owner_notes": notes,
    }


def roster_scan(slug: str) -> dict[str, Any]:
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == slug)).scalar_one()
        team_id = team.id
        recent = get_setting(s, f"opportunity_notes:{slug}", {})
    ctx = personnel_context(slug)
    fresh_cutoff = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    ctx["opportunities"] = [
        o for o in ctx["opportunities"] if recent.get(o["add"], "") < fresh_cutoff
    ]
    if not ctx["opportunities"]:
        return {"opportunities": 0, "posted": False, "reason": "none new"}
    opportunities = ctx["opportunities"]
    decision, report_id = decide_roster_move(team_id, ctx)
    if decision.decision != "propose" or not decision.add:
        log.info("personnel holds for %s: %s", slug, decision.what_would_change_my_mind)
        return {
            "opportunities": len(opportunities),
            "posted": False,
            "reason": "personnel holds",
            "report_id": report_id,
        }
    with session_scope() as s:
        recent = dict(get_setting(s, f"opportunity_notes:{slug}", {}))
        recent[decision.add] = datetime.now(UTC).isoformat()
        set_setting(s, f"opportunity_notes:{slug}", recent)
    from front_office.proposals.roster import propose_add_drop

    out = propose_add_drop(
        slug,
        decision.add,
        decision.drop,
        [f"[{decision.horizon}] " + r for r in decision.reasons[:3]],
        staff_confidence=decision.confidence,
    )
    out.pop("card", None)
    return {
        "opportunities": len(opportunities),
        "posted": out.get("ok", False),
        "report_id": report_id,
        **out,
    }
