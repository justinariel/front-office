"""Daily roster scan: the Personnel Director decides; a decision becomes one reviewed card."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from front_office.agents.base import REPO_ROOT
from front_office.agents.context import roster_context
from front_office.agents.personnel import decide_roster_move
from front_office.analysis.intel import Intel
from front_office.analysis.league import landscape
from front_office.analysis.upgrades import scan
from front_office.db.models import EspnAccount, LeagueSnapshot, NewsItem, Player, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.proposals.roster import refused_drop, refused_moves
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def watchlist(session: Any, days: int = 3, limit: int = 20) -> dict[int | str, str]:
    """Players worth a look for reasons a projection cannot show: trending adds across the
    fantasy market, and names the Scout flagged as gaining opportunity in the news. Keys are
    ESPN ids where known, otherwise names for the scan to resolve against the pool."""
    from front_office.news.ingest import active_candidate_ids

    why_trend = "trending add across fantasy leagues"
    out: dict[int | str, str] = {pid: why_trend for pid in active_candidate_ids(session)}
    for name in get_setting(session, "trending_names", {}) or {}:
        out.setdefault(name, why_trend)
    since = datetime.now(UTC) - timedelta(days=days)
    names: dict[str, str] = {}
    rows = session.execute(
        select(NewsItem).where(NewsItem.fetched_at >= since).order_by(NewsItem.fetched_at.desc())
    ).scalars()
    for r in rows:
        v = (r.triage or {}).get("verdict") or {}
        if v.get("severity") not in ("medium", "high"):
            continue
        for name in v.get("opportunity_for") or []:
            names.setdefault(str(name).strip(), (r.headline or "")[:90])
        if len(names) >= limit:
            break
    for name, why in names.items():
        p = (
            session.execute(select(Player).where(func.lower(Player.name) == name.lower()))
            .scalars()
            .first()
        )
        out.setdefault(int(p.espn_id) if p is not None else name, f"news: {why}")
    return out


def personnel_context(slug: str) -> dict[str, Any]:
    """Everything the Personnel Director looks at: scan, roster with intel, landscape, playbook,
    notes. Intel (usage, depth chart, age, schedule, game environment) rides on every player."""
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
        intel = Intel.load(s, int(payload["seasonId"]), int(payload["scoringPeriodId"]))
        roster = roster_context(payload, espn_team_id, session=s, intel=intel)["roster"]
        watch = watchlist(s)
        refused = refused_moves(s, team.id)
        # The zero-slot cards are the deterministic answer for this week's holes (D62): the
        # Personnel Director sees them, and does not chase an add already on a card of ours.
        from front_office.proposals.slot_fill import (
            in_flight,
            league_teams,
            open_hole_cards,
            zero_slots_view,
        )

        zero_slots = zero_slots_view(s, team, payload)
        hole_cards = open_hole_cards(s, team.id)
        on_cards = {
            (i.get("name") or "").lower()
            for c in in_flight(s, league_teams(s, team.league_id), datetime.now(UTC))
            if c.status == "open"
            for i in c.items
            if i.get("type") == "ADD"
        }
    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    result = scan(reads, payload, league_id, espn_team_id, intel=intel, extra=watch)
    fresh = [o for o in result["opportunities"] if (o.get("add") or "").lower() not in on_cards]
    return {
        "team": team_name,
        "week": result["week"],
        "opportunities": fresh[:10],
        "scan_note": result.get("note"),
        "drop_candidates": result.get("drop_candidates", []),
        "roster": roster,
        "landscape_summary": [
            {k: t[k] for k in ("name", "ours", "power_rank", "season_top", "espn_playoff_pct")}
            for t in landscape(payload, ours)["teams"]
        ],
        "playbook": playbook,
        "owner_notes": notes,
        "owner_refused": refused,
        "zero_slots": zero_slots,
        "open_hole_cards": hole_cards,
    }


TRIGGER_NOTES = {
    "news": (
        "This scan was triggered by high-severity news in the last hour, not by the clock. Look "
        "first at the news-flagged candidates: if a role just opened, the rival who moves tonight "
        "gets him. Hold if the news does not create a real starter for us."
    ),
    "waiver_window": (
        "Tuesday waiver window: claims placed now process at the league's next waiver run and the "
        "pool holds this week's drops. This is the best claim window of the week; a claim that a "
        "rival would otherwise win is worth priority. Free-agent adds still execute immediately."
    ),
}


def record_personnel(slug: str, entry: dict[str, Any]) -> None:
    """What the Personnel Director decided most recently, for the briefing's one line."""
    with session_scope() as s:
        set_setting(s, f"personnel_today:{slug}", {"at": datetime.now(UTC).isoformat(), **entry})


def roster_scan(slug: str, trigger: str | None = None) -> dict[str, Any]:
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == slug)).scalar_one()
        team_id = team.id
        recent = get_setting(s, f"opportunity_notes:{slug}", {})
    ctx = personnel_context(slug)
    if trigger in TRIGGER_NOTES:
        ctx["trigger"] = TRIGGER_NOTES[trigger]
    fresh_cutoff = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    ctx["opportunities"] = [
        o for o in ctx["opportunities"] if recent.get(o["add"], "") < fresh_cutoff
    ]
    if not ctx["opportunities"]:
        record_personnel(slug, {"decision": "hold", "trigger": trigger, "closest_call": None})
        return {"opportunities": 0, "posted": False, "reason": "none new"}
    opportunities = ctx["opportunities"]
    decision, report_id = decide_roster_move(team_id, ctx)
    if decision.decision != "propose" or not decision.add:
        log.info("personnel holds for %s: %s", slug, decision.what_would_change_my_mind)
        record_personnel(
            slug,
            {
                "decision": "hold",
                "trigger": trigger,
                "closest_call": decision.closest_call,
                "what_would_change_my_mind": decision.what_would_change_my_mind,
                "confidence": decision.confidence,
            },
        )
        return {
            "opportunities": len(opportunities),
            "posted": False,
            "reason": "personnel holds",
            "report_id": report_id,
        }
    # Checked before the add is marked seen, so it can return with another drop.
    refusal = refused_drop(decision.drop, ctx["owner_refused"], ctx["roster"])
    held = None
    if decision.drop and not refusal:
        from front_office.proposals.slot_fill import open_hole_cards

        # Every open hole card, posted or not (one whose post failed goes out again as filed),
        # read again now: one may have been filed while the Personnel Director decided.
        with session_scope() as s:
            wanted = decision.drop.strip().lower()
            held = next(
                (
                    c
                    for c in open_hole_cards(s, team_id, posted_only=False)
                    if (c.get("drop") or "").lower() == wanted
                ),
                None,
            )
    if refusal or held:
        if refusal:
            reason = f"the owner refused dropping {decision.drop} on {refusal['refused']}"
        else:  # one player is never the drop on two open cards (D62)
            reason = f"{decision.drop} is the drop on open card #{held['proposal_id']}"
        record_personnel(
            slug,
            {
                "decision": "hold",
                "trigger": trigger,
                "add": decision.add,
                "drop": decision.drop,
                "confidence": decision.confidence,
                "reason": decision.reasons[0] if decision.reasons else None,
                "not_posted": reason,
            },
        )
        return {
            "opportunities": len(opportunities),
            "posted": False,
            "reason": reason,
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
        [f"[{decision.horizon}] " + r for r in decision.reasons[:3]] + list(decision.lenses),
        staff_confidence=decision.confidence,
    )
    out.pop("card", None)
    record_personnel(
        slug,
        {
            "decision": "propose" if out.get("ok") else "hold",
            "trigger": trigger,
            "add": decision.add,
            "drop": decision.drop,
            "confidence": decision.confidence,
            "reason": decision.reasons[0] if decision.reasons else None,
            "not_posted": None if out.get("ok") else out.get("reason"),
        },
    )
    return {
        "opportunities": len(opportunities),
        "posted": out.get("ok", False),
        "report_id": report_id,
        **out,
    }
