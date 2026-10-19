"""Add/drop proposals: one card, one decision, the drop's cost stated (DOCTRINE)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.agents.base import REPO_ROOT
from front_office.analysis.intel import Intel
from front_office.analysis.upgrades import _proj, clears_waivers_likelihood
from front_office.chat.cards import post_decision_card
from front_office.db.models import Approval, EspnAccount, Proposal, Team
from front_office.db.session import get_setting, session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.store import store_snapshot
from front_office.projections.ingest import roster_players
from front_office.proposals.service import create_or_supersede
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

REFUSAL_DAYS = 14


def refused_moves(session, team_id: int, days: int = REFUSAL_DAYS) -> list[dict[str, Any]]:
    """Add/drop and waiver cards the owner rejected in the last `days`, newest first."""
    since = datetime.now(UTC) - timedelta(days=days)
    rows = session.execute(
        select(Proposal, Approval.created_at)
        .join(Approval, Approval.proposal_id == Proposal.id)
        .where(
            Proposal.team_id == team_id,
            Proposal.kind.in_(("add_drop", "waiver")),
            Approval.decision == "reject",
            Approval.created_at >= since,
        )
        .order_by(Approval.created_at.desc())
    ).all()
    out = []
    for proposal, refused_at in rows:
        add = next((i for i in proposal.items if i.get("type") == "ADD"), {})
        drop = next((i for i in proposal.items if i.get("type") == "DROP"), {})
        out.append(
            {
                "add": add.get("name"),
                "drop": drop.get("name"),
                "drop_status": drop.get("status"),
                "refused": refused_at.date().isoformat(),
            }
        )
    return out


def refused_drop(
    drop_name: str | None, refused: list[dict[str, Any]], roster: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """The owner's recent refusal of dropping this player, unless the player's status changed
    since. A refusal recorded without a status (cards before D52) holds for the whole window."""
    if not drop_name:
        return None
    wanted = drop_name.strip().lower()
    now_status = next(
        (p.get("injury_status") for p in roster if (p.get("name") or "").lower() == wanted), None
    )
    for r in refused:
        if (r.get("drop") or "").lower() != wanted:
            continue
        if r.get("drop_status") and now_status and r["drop_status"] != now_status:
            continue
        return r
    return None


def untouchables(slug: str) -> set[str]:
    """Names under '## Untouchables' in the team playbook."""
    text = (REPO_ROOT / "playbook" / f"{slug}.md").read_text()
    m = re.search(r"## Untouchables\n(.*?)(?:\n## |\Z)", text, re.S)
    if not m:
        return set()
    names = set()
    for line in m.group(1).splitlines():
        mm = re.match(r"- \*\*([^*]+)\*\*", line.strip())
        if mm:
            names.add(mm.group(1).strip().lower())
    return names


def find_free_agent(
    reads: EspnReadClient, league_id: int, period: int, name: str
) -> dict[str, Any] | None:
    wanted = name.strip().lower()
    if not wanted:  # "" is a substring of every name: it would match the most-owned player
        return None
    pool = reads.free_agents(league_id, period, None, limit=300)
    for e in pool:
        if (e["player"].get("fullName") or "").lower() == wanted:
            return e
    for e in pool:
        if wanted in (e["player"].get("fullName") or "").lower():
            return e
    return None


def propose_add_drop(
    slug: str,
    add_name: str | None,
    drop_name: str | None,
    why: list[str],
    staff_confidence: int | None = None,
    review_it: bool = True,
    owner_named: bool = False,
) -> dict[str, Any]:
    """Validate the move against live data and post a decision card. Returns what happened.

    `add_name` None is a drop-only card. `owner_named`: the owner named this move himself, so a
    playbook untouchable is stated on the card rather than refused (the owner decides moves)."""
    if add_name is not None and not add_name.strip():
        return {"ok": False, "reason": "add_name is blank: name the add, or none for a drop alone"}
    if add_name is None and not drop_name:
        return {"ok": False, "reason": "name an add, a drop, or both"}
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, vault, account.name)
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        payload = reads.league(team.league_id)
        snap, _ = store_snapshot(session, team, payload)
        period, season = int(payload["scoringPeriodId"]), int(payload["seasonId"])
        players = roster_players(payload, team.espn_team_id)
        counts = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
        max_roster = sum(int(c) for s_, c in counts.items() if int(s_) != 21)
        roster_full = len([p for p in players if p.slot != 21]) >= max_roster
        team_id, channel_id, team_name, league_id, espn_team_id = (
            team.id,
            team.discord_channel_id,
            team.team_name,
            team.league_id,
            team.espn_team_id,
        )
        snapshot_id, settings_hash = snap.id, snap.settings_hash
        owner_notes = get_setting(session, f"playbook_notes:{slug}", [])
        intel = Intel.load(session, season, period)

    fa = None
    if add_name is not None:
        fa = find_free_agent(reads, league_id, period, add_name)
        if fa is None:
            return {"ok": False, "reason": f"{add_name} is not in the free-agent pool"}
    kind = "waiver" if fa and fa.get("status") == "WAIVERS" else "add_drop"
    add_wk = add_ssn = add_owned = None
    if fa:
        add_wk, add_ssn = _proj(fa["player"], season, period)
        add_owned = (fa["player"].get("ownership") or {}).get("percentOwned")

    drop = None
    if drop_name:
        wanted = drop_name.strip().lower()
        drop = next((p for p in players if p.name.lower() == wanted), None) or next(
            (p for p in players if wanted in p.name.lower()), None
        )
        if drop is None:
            return {"ok": False, "reason": f"{drop_name} is not on {team_name}"}
        if drop.name.lower() in untouchables(slug):
            if not owner_named:
                reason = f"{drop.name} is untouchable in the playbook; not proposing that drop"
                return {"ok": False, "reason": reason}
            why = [f"{drop.name} is an untouchable in the playbook; you named this drop."] + why
        if drop.lineup_locked or drop.roster_locked:
            return {"ok": False, "reason": f"{drop.name} is locked (his game has started)"}
    elif roster_full:
        return {"ok": False, "reason": "roster is full; name the drop"}

    drop_owned = None
    drop_ssn = None
    drop_profile = None
    if drop:
        entry = next(
            e
            for e in next(t for t in payload["teams"] if t["id"] == espn_team_id)["roster"][
                "entries"
            ]
            if e["playerId"] == drop.player_id
        )
        drop_owned = (entry["playerPoolEntry"]["player"].get("ownership") or {}).get("percentOwned")
        _, drop_ssn = _proj(entry["playerPoolEntry"]["player"], season, period)
        drop_profile = intel.profile(entry["playerPoolEntry"]["player"])

    items = (
        [{"type": "ADD", "player_id": int(fa["player"]["id"]), "name": fa["player"]["fullName"]}]
        if fa
        else []
    )
    if drop:
        # The status rides along so a refused drop can be re-proposed once it changes.
        items.append(
            {
                "type": "DROP",
                "player_id": drop.player_id,
                "name": drop.name,
                "status": drop.injury_status,
            }
        )
    expires_at = datetime.now(UTC) + timedelta(hours=24)
    gain = round((add_ssn or 0) - (drop_ssn or 0), 1)
    verb = "Claim" if kind == "waiver" else "Add"
    if fa:
        move = f"{verb} {fa['player']['fullName']}" + (f", drop {drop.name}" if drop else "")
    else:
        move = f"Drop {drop.name}"
    headline = move + f" ({'+' if gain >= 0 else ''}{gain} season)"
    confidence: dict[str, Any] = {"staff": staff_confidence}
    if review_it:
        try:
            from front_office.agents.reviewer import review

            verdict = review(
                team_id=team_id,
                kind=kind,
                evidence={
                    "roster": [
                        {
                            "name": p.name,
                            "pos": p.position,
                            "slot": p.slot,
                            "proj_week": p.projection,
                            "status": p.injury_status,
                        }
                        for p in players
                    ],
                    "add": {
                        "name": fa["player"]["fullName"],
                        "status": fa.get("status"),
                        "proj_week": add_wk,
                        "proj_season": add_ssn,
                        "pct_owned": add_owned,
                        "outlook": (fa["player"].get("seasonOutlook") or "")[:400],
                        "intel": intel.profile(fa["player"]),
                    }
                    if fa
                    else None,
                    "drop": {
                        "name": drop.name,
                        "proj_season": drop_ssn,
                        "pct_owned": drop_owned,
                        "recoverable": clears_waivers_likelihood(drop_owned),
                        "intel": drop_profile,
                    }
                    if drop
                    else None,
                    "owner_notes": owner_notes,
                    "staff_lenses": [w for w in why if ":" in w and not w.startswith("[")],
                },
                options=[
                    {"label": headline},
                    {"label": "do nothing"},
                ],
                proposal={"headline": headline, "reasons": why[:3], "confidence": staff_confidence},
            )
            confidence["second_opinion"] = {
                k: verdict[k]
                for k in ("model", "verdict", "confidence", "one_line", "concerns", "better_option")
            }
        except Exception as e:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).warning("reviewer unavailable for roster card: %r", e)
    lines = [f"**Decision: {headline}**"]
    for w in why[:2]:
        lines.append(f"• {w}")
    if drop:
        lines.append(
            f"• Drop cost: {drop.name} projects {drop_ssn or 0:.0f}, {drop_owned or 0:.0f}% owned, "
            f"{clears_waivers_likelihood(drop_owned)}."
        )
    if fa:
        lines.append(
            f"• {fa['player']['fullName']}: {add_ssn or 0:.0f} season, {add_wk or 0:.1f} this "
            f"week, {add_owned or 0:.0f}% owned, status {fa['player'].get('injuryStatus')}."
        )
    if kind == "waiver":
        lines.append(
            "• On waivers: the claim processes at the league's next waiver run, by priority."
        )
    from front_office.analysis.confidence import confidence_line

    lines.append("• " + confidence_line(confidence))
    so = confidence.get("second_opinion") or {}
    if so.get("verdict") == "dissent":
        lines.append(f"• Reviewer dissents: {so.get('one_line')}")
    lines.append("Expires in 24h. Detail in the thread.")
    card = "\n".join(lines)
    detail = "\n".join(
        ["Roster move for " + team_name, ""]
        + [f"- {i['type']}: {i['name']}" for i in items]
        + ["", "Why:"]
        + [f"- {w}" for w in why]
        + ["", "Owner notes: " + ("; ".join(owner_notes) if owner_notes else "none")]
    )

    with session_scope() as session:
        proposal, outcome = create_or_supersede(
            session,
            team_id=team_id,
            kind=kind,
            scoring_period=period,
            items=items,
            reasoning=card,
            expected_gain=gain,
            sources=[
                {
                    "source": "espn_snapshot",
                    "snapshot_id": snapshot_id,
                    "scoring_period": period,
                    "settings_hash": settings_hash,
                }
            ],
            expires_at=expires_at,
            report_id=None,
            confidence=confidence,
        )
        if outcome == "unchanged" and proposal.discord_message_id:
            return {"ok": True, "proposal_id": proposal.id, "outcome": "unchanged"}
        proposal_id, version = proposal.id, proposal.version
        old_msg = None
        if outcome == "superseded" and proposal.supersedes_id:
            old = session.get(Proposal, proposal.supersedes_id)
            old_msg = old.discord_message_id if old else None
    if channel_id and settings.discord_bot_token:
        from front_office.chat.cards import update_card

        if old_msg:
            update_card(channel_id, old_msg, "Superseded by a newer card below.")
        message_id = post_decision_card(
            channel_id,
            card,
            detail,
            proposal_id=proposal_id,
            version=version,
            role="gm",
            thread_name=f"Roster move: {headline[:60]}",
        )
        with session_scope() as session:
            session.get(Proposal, proposal_id).discord_message_id = message_id
    return {
        "ok": True,
        "kind": kind,
        "proposal_id": proposal_id,
        "version": version,
        "outcome": outcome,
        "card": card,
    }
