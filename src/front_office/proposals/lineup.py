"""Lineup proposal pipeline: fresh read, optimizer, Head Coach, one card with two buttons."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from front_office.agents.head_coach import explain
from front_office.agents.reviewer import review
from front_office.analysis.confidence import confidence_line, lineup_odds
from front_office.chat.cards import post_decision_card
from front_office.chat.surface import post_message
from front_office.db.models import DecisionRecord, EspnAccount, Proposal, Team
from front_office.db.session import session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.scoreboard import kickoffs
from front_office.espn.snapshot import SLOT_LABELS
from front_office.espn.store import store_snapshot
from front_office.optimizer.lineup import describe_moves, optimize
from front_office.projections.ingest import roster_players, store_projections
from front_office.proposals.service import create_or_supersede
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _fmt_pt(dt: datetime | None, tz: str) -> str:
    if not dt:
        return "unknown"
    return (
        dt.astimezone(ZoneInfo(tz)).strftime("%a %-I:%M%p").replace("AM", "am").replace("PM", "pm")
    )


def propose_lineup(
    slug: str,
    scheduled: bool = False,
    post: bool = True,
    review_it: bool = True,
    fast: bool = False,
    trigger: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, vault, account.name)
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        payload = reads.league(team.league_id)
        snap, _ = store_snapshot(session, team, payload)
        players = roster_players(payload, team.espn_team_id)
        from front_office.news.verdicts import apply_to_players

        research_overrides = apply_to_players(session, players)
        period = int(payload["scoringPeriodId"])
        ko = kickoffs(int(payload["seasonId"]), period)
        for p in players:
            p.kickoff = ko.get(p.nfl_team)
        slots = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
        result = optimize(players, slots)
        projection_ids = store_projections(session, snap, players)
        team_id, channel_id, team_name = team.id, team.discord_channel_id, team.team_name
        snapshot_id, settings_hash = snap.id, snap.settings_hash

    if not result.moves:
        if post and scheduled and channel_id and settings.discord_bot_token:
            post_message(
                settings.discord_bot_token,
                channel_id,
                f"**No action needed.** Lineup already optimal: {result.total_projected} projected."
                + (" Flags: " + "; ".join(result.flags) if result.flags else ""),
                role="head_coach",
            )
        return {"moves": 0, "projected": result.total_projected, "flags": result.flags}

    names = {p.player_id: p for p in players}
    moved = [names[m.player_id] for m in result.moves if m.player_id in names]
    kicks = [p.kickoff for p in moved if p.kickoff]
    expires_at = (
        (min(kicks) - timedelta(minutes=5)) if kicks else datetime.now(UTC) + timedelta(hours=12)
    )
    if expires_at <= datetime.now(UTC):
        return {"moves": len(result.moves), "skipped": "kickoff already passed for a moved player"}

    items = [
        {
            "player_id": m.player_id,
            "from_slot": m.from_slot,
            "to_slot": m.to_slot,
            "name": names[m.player_id].name,
        }
        for m in result.moves
    ]
    context = {
        "team": team_name,
        "scoring_period": period,
        "snapshot_id": snapshot_id,
        "sources": [{"source": "espn_snapshot", "id": snapshot_id, "scoring_period": period}],
        "moves": describe_moves(result.moves, players),
        "projected_after": result.total_projected,
        "projected_before": result.current_projected,
        "gain": result.gain,
        "players_involved": [
            {
                "name": p.name,
                "position": p.position,
                "nfl_team": p.nfl_team,
                "projection": p.projection,
                "status": p.injury_status,
                "kickoff_pt": _fmt_pt(p.kickoff, settings.timezone),
            }
            for p in moved
        ],
        "flags": result.flags
        + [f"{o['player']}: OUT per research ({o['reason']})" for o in research_overrides],
        "expires_pt": _fmt_pt(expires_at, settings.timezone),
    }
    if fast:
        from front_office.agents.head_coach import LineupExplanation

        why = "; ".join(f"{c['name']} now {c['to']}" for c in (trigger or [])) or "status change"
        explanation = LineupExplanation(
            headline=f"{context['moves'][0]} (+{result.gain})"
            if context["moves"]
            else "Lineup change",
            bullets=[
                f"Trigger: {why}.",
                f"Projected {result.current_projected} → {result.total_projected}.",
            ],
            flags=result.flags,
            confidence=lineup_odds(result.gain, len(result.moves)),
        )
        report_id = None
        review_it = False
    else:
        explanation, report_id = explain(team_id, context)

    confidence: dict[str, Any] = {
        "staff": explanation.confidence,
        "projection_odds": lineup_odds(result.gain, len(result.moves)),
    }
    if review_it:
        try:
            verdict = review(
                team_id=team_id,
                kind="lineup",
                evidence={
                    "players_involved": context["players_involved"],
                    "current_lineup": [
                        {
                            "slot": SLOT_LABELS.get(p.slot, p.slot),
                            "name": p.name,
                            "proj": p.projection,
                        }
                        for p in players
                        if p.slot not in (20, 21)
                    ],
                    "proposed_lineup": [
                        {
                            "slot": SLOT_LABELS.get(a.slot, a.slot),
                            "name": a.player.name if a.player else None,
                        }
                        for a in result.assignments
                    ],
                    "gain": result.gain,
                    "flags": result.flags,
                },
                options=[
                    {
                        "label": "proposed lineup",
                        "moves": context["moves"],
                        "projected": result.total_projected,
                    },
                    {"label": "keep current lineup", "projected": result.current_projected},
                ],
                proposal={
                    "headline": explanation.headline,
                    "bullets": explanation.bullets,
                    "confidence": explanation.confidence,
                },
            )
            confidence["second_opinion"] = {
                k: verdict[k]
                for k in ("model", "verdict", "confidence", "one_line", "concerns", "better_option")
            }
        except Exception as e:  # noqa: BLE001
            log.warning("reviewer unavailable for lineup card: %r", e)

    card_lines = [f"**Decision: {explanation.headline}**"]
    card_lines += [f"• {b}" for b in explanation.bullets[:3]]
    card_lines.append("• " + confidence_line(confidence))
    so = confidence.get("second_opinion") or {}
    if so.get("verdict") == "dissent":
        card_lines.append(f"• Reviewer dissents: {so.get('one_line')}")
    card_lines.append(f"Expires {context['expires_pt']} PT. Detail in the thread.")
    card = "\n".join(card_lines)
    detail_lines = [f"Lineup change for {team_name}, week {period}", ""]
    detail_lines += [f"- {m}" for m in context["moves"]]
    detail_lines += [
        "",
        f"Projected: {result.current_projected} → {result.total_projected} (+{result.gain})",
        "",
    ]
    detail_lines += ["Lineup after the change:"]
    for a in result.assignments:
        who = a.player.name if a.player else "EMPTY"
        pts = a.player.projection if a.player else 0
        detail_lines.append(f"- {SLOT_LABELS.get(a.slot, a.slot)}: {who} ({pts})")
    if explanation.flags or result.flags:
        detail_lines += ["", "Flags:"] + [f"- {f}" for f in explanation.flags + result.flags]
    detail = "\n".join(detail_lines)

    with session_scope() as session:
        proposal, outcome = create_or_supersede(
            session,
            team_id=team_id,
            kind="lineup",
            scoring_period=period,
            items=items,
            reasoning=card,
            expected_gain=result.gain,
            sources=[
                {
                    "source": "espn_snapshot",
                    "snapshot_id": snapshot_id,
                    "scoring_period": period,
                    "settings_hash": settings_hash,
                    "projection_ids": projection_ids,
                }
            ],
            expires_at=expires_at,
            report_id=report_id,
            confidence=confidence,
            origin="fast_path" if fast else "agent",
        )
        if outcome == "unchanged" and proposal.discord_message_id:
            return {"moves": len(result.moves), "proposal_id": proposal.id, "outcome": "unchanged"}
        session.add(
            DecisionRecord(
                team_id=team_id,
                proposal_id=proposal.id,
                snapshot_id=snapshot_id,
                projection_ids=projection_ids,
                news_ids=[],
                feasible_set=[],
                staff_choice={
                    "lineup": {
                        SLOT_LABELS.get(a.slot, a.slot): (a.player.player_id if a.player else None)
                        for a in result.assignments
                    }
                },
                unchanged_choice={
                    "lineup": {p.player_id: p.slot for p in players if p.slot not in (20, 21)}
                },
                optimizer_choice={
                    "lineup": {
                        SLOT_LABELS.get(a.slot, a.slot): (a.player.player_id if a.player else None)
                        for a in result.assignments
                    }
                },
                expected_points={
                    "staff": result.total_projected,
                    "unchanged": result.current_projected,
                    "optimizer": result.total_projected,
                },
            )
        )
        proposal_id, version = proposal.id, proposal.version
        old_msg = None
        if outcome == "superseded" and proposal.supersedes_id:
            old = session.get(Proposal, proposal.supersedes_id)
            old_msg = old.discord_message_id if old else None

    if post and channel_id and settings.discord_bot_token:
        from front_office.chat.cards import update_card

        if old_msg:
            update_card(channel_id, old_msg, "Superseded by a newer card below.")
        message_id = post_decision_card(
            channel_id,
            card,
            detail,
            proposal_id=proposal_id,
            version=version,
            role="head_coach",
            thread_name=f"Lineup week {period}: {team_name}",
        )
        from front_office.chat.cards import LAST_THREAD

        with session_scope() as session:
            prop = session.get(Proposal, proposal_id)
            prop.discord_message_id = message_id
            prop.discord_thread_id = LAST_THREAD.get("id")
            if fast:
                from front_office.execution.policy import schedule_policy_check
                from front_office.jobs.queue import NORMAL, enqueue

                bad = {"OUT", "INJURY_RESERVE", "SUSPENSION"}
                if any(c.get("to") in bad for c in (trigger or [])) and kicks:
                    schedule_policy_check(session, prop, min(kicks))
                enqueue(
                    session,
                    "lineup_explain",
                    {"proposal_id": proposal_id, "context": context},
                    idempotency_key=f"lineup_explain:{proposal_id}",
                    priority=NORMAL,
                )
    return {
        "moves": len(result.moves),
        "proposal_id": proposal_id,
        "version": version,
        "outcome": outcome,
        "gain": result.gain,
    }


def explain_in_thread(proposal_id: int, context: dict[str, Any]) -> dict[str, Any]:
    """After a fast card: the Head Coach's explanation lands in the card's thread."""
    from front_office.chat.surface import post_chunks

    settings = get_settings()
    with session_scope() as session:
        prop = session.get(Proposal, proposal_id)
        if prop is None or not prop.discord_thread_id:
            return {"skipped": "no thread"}
        team_id, thread_id = prop.team_id, prop.discord_thread_id
    explanation, report_id = explain(team_id, context)
    text = "\n".join(
        [f"**{explanation.headline}**"]
        + [f"• {b}" for b in explanation.bullets[:4]]
        + [f"Coach confidence: {explanation.confidence}%"]
    )
    if settings.discord_bot_token:
        post_chunks(settings.discord_bot_token, thread_id, text, role="head_coach")
    with session_scope() as session:
        prop = session.get(Proposal, proposal_id)
        conf = dict(prop.confidence or {})
        conf["staff"] = explanation.confidence
        prop.confidence = conf
    return {"report_id": report_id}
