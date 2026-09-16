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
from front_office.analysis.intel import Intel
from front_office.chat.cards import log_channel_post, post_decision_card
from front_office.chat.surface import post_message
from front_office.db.models import DecisionRecord, EspnAccount, Proposal, Team
from front_office.db.session import session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.scoreboard import kickoffs
from front_office.espn.snapshot import SLOT_LABELS
from front_office.espn.store import store_snapshot
from front_office.optimizer.judgment import (
    NEAR_TIE,
    apply_adjustments,
    espn_total,
    near_tie_options,
)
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
        season = int(payload["seasonId"])
        ko = kickoffs(season, period)
        for p in players:
            p.kickoff = ko.get(p.nfl_team)
        slots = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
        result = optimize(players, slots)
        projection_ids = store_projections(session, snap, players)
        team_id, channel_id, team_name = team.id, team.discord_channel_id, team.team_name
        snapshot_id, settings_hash = snap.id, snap.settings_hash
        intel = None if fast else Intel.load(session, season, period)
        raw_players = {
            int(e["playerId"]): e["playerPoolEntry"]["player"]
            for t in payload["teams"]
            if t["id"] == team.espn_team_id
            for e in t["roster"]["entries"]
        }

    pure = result
    original = {p.player_id: p.projection for p in players}
    near = [] if fast else near_tie_options(result, players)

    def no_action(note: str = "") -> dict[str, Any]:
        if post and scheduled and channel_id and settings.discord_bot_token:
            text = (
                f"**No action needed.** Lineup already optimal: {pure.total_projected} projected."
                + (f" {note}" if note else "")
                + (" Flags: " + "; ".join(pure.flags) if pure.flags else "")
            )
            post_message(settings.discord_bot_token, channel_id, text, role="head_coach")
            log_channel_post(channel_id, text, role="head_coach")
        return {"moves": 0, "projected": pure.total_projected, "flags": pure.flags}

    if not result.moves and not near:
        return no_action()

    names = {p.player_id: p for p in players}

    def involved(res) -> list:
        return [names[m.player_id] for m in res.moves if m.player_id in names]

    def expiry(res) -> datetime:
        kicks = [p.kickoff for p in involved(res) if p.kickoff]
        return (
            (min(kicks) - timedelta(minutes=5))
            if kicks
            else datetime.now(UTC) + timedelta(hours=12)
        )

    def player_row(p) -> dict[str, Any]:
        row = {
            "name": p.name,
            "position": p.position,
            "nfl_team": p.nfl_team,
            "projection": p.projection,
            "status": p.injury_status,
            "kickoff_pt": _fmt_pt(p.kickoff, settings.timezone),
        }
        if intel is not None and p.player_id in raw_players:
            row["intel"] = intel.profile(raw_players[p.player_id])
        return row

    watched = {p.player_id for p in involved(pure)}
    for n in near:
        watched |= {p.player_id for p in players if p.name == n["starter"]}
        watched |= {
            p.player_id for p in players if p.name in {a["name"] for a in n["alternatives"]}
        }
    context = {
        "team": team_name,
        "scoring_period": period,
        "snapshot_id": snapshot_id,
        "sources": [{"source": "espn_snapshot", "id": snapshot_id, "scoring_period": period}],
        "moves": describe_moves(pure.moves, players),
        "projected_after": pure.total_projected,
        "projected_before": pure.current_projected,
        "gain": pure.gain,
        "players_involved": [player_row(p) for p in involved(pure)],
        "near_ties": near,
        "coach_margin": NEAR_TIE,
        "judgment_pool": [player_row(names[pid]) for pid in sorted(watched) if pid in names],
        "flags": pure.flags
        + [f"{o['player']}: OUT per research ({o['reason']})" for o in research_overrides],
        "expires_pt": _fmt_pt(expiry(pure), settings.timezone),
    }
    coach_calls: list[dict[str, Any]] = []
    rejected: list[str] = []
    final = pure
    if fast:
        from front_office.agents.head_coach import LineupExplanation

        why = "; ".join(f"{c['name']} now {c['to']}" for c in (trigger or [])) or "status change"
        explanation = LineupExplanation(
            headline=f"{context['moves'][0]} (+{pure.gain})"
            if context["moves"]
            else "Lineup change",
            bullets=[
                f"Trigger: {why}.",
                f"Projected {pure.current_projected} → {pure.total_projected}.",
            ],
            flags=pure.flags,
            confidence=lineup_odds(pure.gain, len(pure.moves)),
        )
        report_id = None
        review_it = False
    else:
        explanation, report_id = explain(team_id, context)
        if explanation.adjustments:
            adjusted, coach_calls, rejected = apply_adjustments(
                players, explanation.adjustments, NEAR_TIE
            )
            if coach_calls:
                judged = optimize(adjusted, slots)
                same = {a.player.player_id for a in judged.assignments if a.player} == {
                    a.player.player_id for a in pure.assignments if a.player
                }
                if same:
                    coach_calls = []  # judgment that changes nobody's slot is not a call
                else:
                    final = judged
        for r in rejected:
            log.warning("coach adjustment rejected for %s: %s", slug, r)

    if not final.moves:
        return no_action("Coach reviewed the near-ties; no change.")

    moved = involved(final)
    expires_at = expiry(final)
    if expires_at <= datetime.now(UTC):
        return {"moves": len(final.moves), "skipped": "kickoff already passed for a moved player"}

    staff_total = espn_total(final, original)
    gain = round(staff_total - pure.current_projected, 2)
    items = [
        {
            "player_id": m.player_id,
            "from_slot": m.from_slot,
            "to_slot": m.to_slot,
            "name": names[m.player_id].name,
        }
        for m in final.moves
    ]
    context["expires_pt"] = _fmt_pt(expires_at, settings.timezone)
    final_moves = describe_moves(final.moves, players)

    confidence: dict[str, Any] = {
        "staff": explanation.confidence,
        "projection_odds": lineup_odds(gain, len(final.moves)),
    }
    if review_it:
        try:
            options = [
                {"label": "proposed lineup", "moves": final_moves, "projected_espn": staff_total},
                {"label": "keep current lineup", "projected": pure.current_projected},
            ]
            if coach_calls:
                options.append(
                    {
                        "label": "optimizer lineup without the coach's adjustments",
                        "moves": context["moves"],
                        "projected": pure.total_projected,
                    }
                )
            verdict = review(
                team_id=team_id,
                kind="lineup",
                evidence={
                    "players_involved": [player_row(p) for p in moved],
                    "judgment_pool": context["judgment_pool"],
                    "near_ties": near,
                    "coach_adjustments": coach_calls,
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
                        for a in final.assignments
                    ],
                    "gain_on_espn_numbers": gain,
                    "flags": pure.flags,
                },
                options=options,
                proposal={
                    "headline": explanation.headline,
                    "bullets": explanation.bullets,
                    "coach_adjustments": coach_calls,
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
    card_lines += [f"• {b}" for b in explanation.bullets[: 2 if coach_calls else 3]]
    if coach_calls:
        c = coach_calls[0]
        card_lines.append(f"• Coach call: {c['player']} {c['delta']:+.1f}: {c['reason']}")
    card_lines.append("• " + confidence_line(confidence))
    so = confidence.get("second_opinion") or {}
    if so.get("verdict") == "dissent":
        card_lines.append(f"• Reviewer dissents: {so.get('one_line')}")
    card_lines.append(f"Expires {context['expires_pt']} PT. Detail in the thread.")
    card = "\n".join(card_lines)
    detail_lines = [f"Lineup change for {team_name}, week {period}", ""]
    detail_lines += [f"- {m}" for m in final_moves]
    detail_lines += [
        "",
        f"Projected on ESPN numbers: {pure.current_projected} → {staff_total} (+{gain})",
        "",
    ]
    detail_lines += ["Lineup after the change:"]
    for a in final.assignments:
        who = a.player.name if a.player else "EMPTY"
        pts = original.get(a.player.player_id) if a.player else 0
        detail_lines.append(f"- {SLOT_LABELS.get(a.slot, a.slot)}: {who} ({pts})")
    if coach_calls:
        detail_lines += ["", "Coach judgment inside the near-tie band:"]
        detail_lines += [f"- {c['player']} {c['delta']:+.1f}: {c['reason']}" for c in coach_calls]
        detail_lines += [
            "",
            f"Optimizer alone ({pure.total_projected} projected): "
            + ("; ".join(context["moves"]) or "no change"),
        ]
    if rejected:
        detail_lines += ["", "Coach adjustments rejected:"] + [f"- {r}" for r in rejected]
    if explanation.flags or pure.flags:
        detail_lines += ["", "Flags:"] + [f"- {f}" for f in explanation.flags + pure.flags]
    detail = "\n".join(detail_lines)

    with session_scope() as session:
        proposal, outcome = create_or_supersede(
            session,
            team_id=team_id,
            kind="lineup",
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
                    "projection_ids": projection_ids,
                }
            ],
            expires_at=expires_at,
            report_id=report_id,
            confidence=confidence,
            origin="fast_path" if fast else "agent",
        )
        if outcome == "unchanged" and proposal.discord_message_id:
            return {"moves": len(final.moves), "proposal_id": proposal.id, "outcome": "unchanged"}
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
                        for a in final.assignments
                    },
                    "coach_adjustments": coach_calls,
                },
                unchanged_choice={
                    "lineup": {p.player_id: p.slot for p in players if p.slot not in (20, 21)}
                },
                optimizer_choice={
                    "lineup": {
                        SLOT_LABELS.get(a.slot, a.slot): (a.player.player_id if a.player else None)
                        for a in pure.assignments
                    }
                },
                expected_points={
                    "staff": staff_total,
                    "unchanged": pure.current_projected,
                    "optimizer": pure.total_projected,
                },
            )
        )
        proposal_id, version = proposal.id, proposal.version
        old_msg = None
        if outcome == "superseded" and proposal.supersedes_id:
            old = session.get(Proposal, proposal.supersedes_id)
            old_msg = old.discord_message_id if old else None

    if post and channel_id and settings.discord_bot_token:
        from front_office.chat.cards import LAST_THREAD, update_card

        card_payload = {
            "channel_id": channel_id,
            "card": card,
            "detail": detail,
            "proposal_id": proposal_id,
            "version": version,
            "role": "head_coach",
            "thread_name": f"Lineup week {period}: {team_name}",
            "old_msg": old_msg,
            "set_thread": True,
        }
        message_id = None
        try:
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
        except Exception:  # noqa: BLE001 - the agents already ran; retry only the post
            log.warning("card post failed for proposal %s; queuing retry", proposal_id)
        with session_scope() as session:
            prop = session.get(Proposal, proposal_id)
            if message_id:
                prop.discord_message_id = message_id
                prop.discord_thread_id = LAST_THREAD.get("id")
            if fast:
                from front_office.execution.policy import schedule_policy_check
                from front_office.jobs.queue import NORMAL, enqueue

                bad = {"OUT", "INJURY_RESERVE", "SUSPENSION"}
                kicks = [p.kickoff for p in moved if p.kickoff]
                if any(c.get("to") in bad for c in (trigger or [])) and kicks:
                    schedule_policy_check(session, prop, min(kicks))
                if message_id:
                    enqueue(
                        session,
                        "lineup_explain",
                        {"proposal_id": proposal_id, "context": context},
                        idempotency_key=f"lineup_explain:{proposal_id}",
                        priority=NORMAL,
                    )
                else:
                    # No thread exists yet, so explain_in_thread would skip for good;
                    # post_card_job enqueues the explanation once the card lands.
                    card_payload["then_explain"] = {
                        "proposal_id": proposal_id,
                        "context": context,
                    }
            if not message_id:
                from front_office.jobs.queue import URGENT, enqueue

                enqueue(
                    session,
                    "post_card",
                    card_payload,
                    idempotency_key=f"post_card:{proposal_id}:{version}",
                    priority=URGENT,
                    max_attempts=5,
                )
    return {
        "moves": len(final.moves),
        "proposal_id": proposal_id,
        "version": version,
        "outcome": outcome,
        "gain": gain,
        "coach_calls": len(coach_calls),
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
    posted = True
    if settings.discord_bot_token:
        try:
            post_chunks(settings.discord_bot_token, thread_id, text, role="head_coach")
        except Exception:  # noqa: BLE001 - the explanation is paid for; retry only the post
            posted = False
            log.warning("explanation post failed for proposal %s; queuing retry", proposal_id)
    with session_scope() as session:
        prop = session.get(Proposal, proposal_id)
        conf = dict(prop.confidence or {})
        conf["staff"] = explanation.confidence
        prop.confidence = conf
        if not posted:
            from front_office.jobs.queue import URGENT, enqueue

            enqueue(
                session,
                "post_text",
                {"channel_id": thread_id, "text": text, "role": "head_coach", "log": False},
                idempotency_key=f"post_text:explain:{proposal_id}",
                priority=URGENT,
                max_attempts=5,
            )
    return {"report_id": report_id}
