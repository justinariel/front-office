"""Tuesday review: decision quality at decision time, realized outcomes, and hindsight, per team."""

from __future__ import annotations

from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.orm import aliased

from front_office.chat.cards import log_channel_post
from front_office.chat.surface import post_message
from front_office.db.models import (
    Approval,
    DecisionRecord,
    EspnAccount,
    Execution,
    LeagueSnapshot,
    Outcome,
    Proposal,
    Team,
)
from front_office.db.session import session_scope
from front_office.espn.reads import EspnReadClient
from front_office.optimizer.lineup import optimize
from front_office.projections.ingest import BENCH, IR, RosterPlayer, roster_players
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings


def actual_points(payload: dict[str, Any], espn_team_id: int, period: int) -> dict[int, float]:
    """Actual fantasy points (ESPN stat source 0) per rostered player for a scoring period."""
    out: dict[int, float] = {}
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    for e in team["roster"]["entries"]:
        p = e["playerPoolEntry"]["player"]
        for r in p.get("stats", []):
            if (
                r.get("statSourceId") == 0
                and r.get("statSplitTypeId") == 1
                and r.get("scoringPeriodId") == period
            ):
                v = r.get("appliedTotal")
                if isinstance(v, int | float):
                    out[int(p["id"])] = float(v)
    return out


def lineup_points(
    players: list[RosterPlayer],
    actual: dict[int, float],
    slots_by_player: dict[int, int] | None = None,
) -> float:
    total = 0.0
    for p in players:
        slot = slots_by_player.get(p.player_id, p.slot) if slots_by_player else p.slot
        if slot not in (BENCH, IR):
            total += actual.get(p.player_id, 0.0)
    return round(total, 1)


def record_starters(record: DecisionRecord, proposal: Proposal) -> tuple[set[int], set[int] | None]:
    """(staff starters, optimizer starters) of a decision record.

    Records store starters keyed by player. Older records keyed them by slot label, which
    dropped one of two RBs and one of two WRs; for those the staff lineup is rebuilt from the
    unchanged lineup plus the card's moves, and the optimizer lineup cannot be recovered.
    """
    staff = (record.staff_choice or {}).get("starters")
    if staff is not None:
        opt = (record.optimizer_choice or {}).get("starters")
        return {int(pid) for pid in staff}, ({int(pid) for pid in opt} if opt is not None else None)
    unchanged = (record.unchanged_choice or {}).get("lineup") or {}
    slots = {int(k): int(v) for k, v in unchanged.items()}
    for item in proposal.items or []:
        if "player_id" in item and "to_slot" in item:
            slots[int(item["player_id"])] = int(item["to_slot"])
    return {pid for pid, slot in slots.items() if slot not in (BENCH, IR)}, None


def _signed(x: float) -> str:
    return f"{round(x, 1) + 0.0:+.1f}"  # + 0.0 turns -0.0 into 0.0


def hindsight_optimal(
    players: list[RosterPlayer], actual: dict[int, float], slot_counts: dict
) -> float:
    replay = [
        RosterPlayer(
            p.player_id,
            p.name,
            p.position,
            p.nfl_team,
            p.slot,
            p.eligible_slots,
            actual.get(p.player_id, 0.0),
            "ACTIVE",
            False,
        )
        for p in players
    ]
    return optimize(replay, slot_counts).total_projected


def grade_week(session: Any, team_id: int, week: int, actual: dict[int, float]) -> dict[str, Any]:
    """Grade the week's lineup decision records against actual points and store one Outcome
    per record (re-running a week updates it). Staff is compared with the unchanged lineup, and
    wherever the Head Coach adjusted, with the optimizer's lineup."""
    # Decision quality from frozen records for cards made during that week: one decision per
    # card, graded from its newest record. A card replaced by a newer version the same week is
    # the same decision; grading both counts it twice. A card superseded by the next week's
    # card was still this week's decision.
    newer = aliased(Proposal)
    replaced_same_week = exists().where(
        newer.supersedes_id == Proposal.id, newer.scoring_period == Proposal.scoring_period
    )
    newest = (
        select(func.max(DecisionRecord.id))
        .where(DecisionRecord.team_id == team_id)
        .group_by(DecisionRecord.proposal_id)
    )
    rows = session.execute(
        select(DecisionRecord, Proposal)
        .join(Proposal, Proposal.id == DecisionRecord.proposal_id)
        .where(
            DecisionRecord.team_id == team_id,
            DecisionRecord.id.in_(newest),
            Proposal.scoring_period == week,
            Proposal.kind == "lineup",
            ~replaced_same_week,
        )
    ).all()
    decisions = {
        a.proposal_id: a.decision
        for a in session.execute(
            select(Approval).where(Approval.proposal_id.in_([p.id for _, p in rows]))
        ).scalars()
    }
    records = [r for r, _ in rows]
    expected_delta = sum(
        float(r.expected_points.get("staff", 0)) - float(r.expected_points.get("unchanged", 0))
        for r in records
    )
    realized_delta = 0.0
    coach_expected = coach_realized = 0.0
    coach_graded = 0
    for r, prop in rows:
        unchanged = {int(k): int(v) for k, v in (r.unchanged_choice.get("lineup") or {}).items()}
        staff_ids, optimizer_ids = record_starters(r, prop)
        staff_pts = round(sum(actual.get(pid, 0.0) for pid in staff_ids), 2)
        unchanged_pts = round(
            sum(actual.get(pid, 0.0) for pid, slot in unchanged.items() if slot not in (BENCH, IR)),
            2,
        )
        realized_delta += staff_pts - unchanged_pts
        realized = {"staff": staff_pts, "unchanged": unchanged_pts}
        if optimizer_ids is not None:
            realized["optimizer"] = round(sum(actual.get(pid, 0.0) for pid in optimizer_ids), 2)
            if (r.staff_choice or {}).get("coach_adjustments"):
                coach_graded += 1
                coach_realized += staff_pts - realized["optimizer"]
                coach_expected += float(r.expected_points.get("staff", 0)) - float(
                    r.expected_points.get("optimizer", 0)
                )
        # Earlier reviews appended a new Outcome on every run; update whatever rows exist.
        existing = (
            session.execute(select(Outcome).where(Outcome.decision_record_id == r.id))
            .scalars()
            .all()
        )
        # The owner's decision, not the card's status: an approved card moves on to executed,
        # shadow or stale before Tuesday. None when the owner never decided.
        decision = decisions.get(prop.id)
        accepted = None if decision is None else decision == "approve"
        for out in existing:
            out.realized_points = realized
            out.accepted = accepted
        if not existing:
            session.add(
                Outcome(decision_record_id=r.id, realized_points=realized, accepted=accepted)
            )
    session.flush()
    # Season to date: every graded coach call for this team, this week included, one per card.
    graded: dict[int, tuple[int, float]] = {}
    for rec, out in session.execute(
        select(DecisionRecord, Outcome)
        .join(Outcome, Outcome.decision_record_id == DecisionRecord.id)
        .where(DecisionRecord.team_id == team_id)
    ).all():
        pts = out.realized_points or {}
        if (rec.staff_choice or {}).get("coach_adjustments") and "optimizer" in pts:
            if rec.id >= graded.get(rec.proposal_id, (0, 0.0))[0]:
                graded[rec.proposal_id] = (rec.id, float(pts["staff"]) - float(pts["optimizer"]))
    season_coach = sum(v for _, v in graded.values())
    season_calls = len(graded)
    return {
        "records": len(records),
        "expected_delta": expected_delta,
        "realized_delta": realized_delta,
        "coach_graded": coach_graded,
        "coach_expected": coach_expected,
        "coach_realized": coach_realized,
        "season_coach": season_coach,
        "season_calls": season_calls,
    }


def team_review(slug: str, period: int | None = None) -> dict[str, Any]:
    settings = get_settings()
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        acct = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, Vault(settings.secret_key), acct.name)
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one()
        current = int(snap.payload["scoringPeriodId"])
        week = period or max(1, current - 1)
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        payload = reads.league(team.league_id, scoring_period=week)
        players = roster_players(payload, team.espn_team_id)
        actual = actual_points(payload, team.espn_team_id, week)
        started = lineup_points(players, actual)
        best = hindsight_optimal(
            players, actual, payload["settings"]["rosterSettings"]["lineupSlotCounts"]
        )
        match = next(
            (
                m
                for m in payload.get("schedule", [])
                if m.get("matchupPeriodId") == week
                and team.espn_team_id
                in (m.get("home", {}).get("teamId"), m.get("away", {}).get("teamId"))
            ),
            None,
        )
        result = None
        if match:
            side = "home" if match["home"]["teamId"] == team.espn_team_id else "away"
            other = "away" if side == "home" else "home"
            us, them = match[side].get("totalPoints"), match[other].get("totalPoints")
            result = {
                "us": us,
                "them": them,
                "won": match.get("winner", "").upper() == side.upper(),
            }
        graded = grade_week(session, team.id, week, actual)
        props = (
            session.execute(
                select(Proposal).where(Proposal.team_id == team.id, Proposal.scoring_period == week)
            )
            .scalars()
            .all()
        )
        execs = (
            session.execute(select(Execution).where(Execution.team_id == team.id)).scalars().all()
        )
        exec_ok = sum(1 for e in execs if e.state == "verified")
        proj_err = [
            abs((p.projection or 0.0) - actual.get(p.player_id, 0.0))
            for p in players
            if p.slot not in (BENCH, IR) and p.projection is not None
        ]
        mae = round(sum(proj_err) / len(proj_err), 1) if proj_err else None
        channel_id, team_name = team.discord_channel_id, team.team_name
    if result:
        outcome = "W" if result["won"] else "L"
        score = f"{result['us']}–{result['them']}"
    else:
        outcome, score = "?", f"{started}–?"
    lines = [f"**Week {week} review: {outcome} {score}**"]
    lines.append(
        f"• Started {started} · best possible {best} · left on bench {round(best - started, 1)}."
    )
    if graded["records"]:
        lines.append(
            f"• Staff cards: expected {_signed(graded['expected_delta'])} at decision time, "
            f"realized {_signed(graded['realized_delta'])} vs your unchanged lineup."
        )
        if graded["coach_graded"]:
            lines.append(
                f"• Coach calls: {graded['coach_graded']} · "
                f"{_signed(graded['coach_expected'])} on ESPN projections, "
                f"{_signed(graded['coach_realized'])} in actual points vs the optimizer's lineup "
                f"(season: {_signed(graded['season_coach'])} over {graded['season_calls']})."
            )
    else:
        lines.append(
            "• No lineup card was needed this week; the lineup was already optimal on projections."
        )
    by_status: dict[str, int] = {}
    for p in props:
        by_status[p.status] = by_status.get(p.status, 0) + 1
    statuses = ", ".join(f"{k} {v}" for k, v in by_status.items()) or "none"
    lines.append(
        f"• Cards: {len(props)} ({statuses}) · executions verified {exec_ok}/{len(execs)}."
    )
    if mae is not None:
        lines.append(f"• Projection error on starters: {mae} pts per player (ESPN).")
    text = "\n".join(lines)
    if channel_id and settings.discord_bot_token:
        post_message(settings.discord_bot_token, channel_id, text, role="gm")
        log_channel_post(channel_id, text)
    return {
        "week": week,
        "started": started,
        "best": best,
        "result": result,
        "expected_delta": graded["expected_delta"],
        "realized_delta": graded["realized_delta"],
        "coach_calls": graded["coach_graded"],
        "coach_realized_vs_optimizer": graded["coach_realized"],
        "cards": len(props),
        "mae": mae,
        "team": team_name,
    }


def weekly_reviews() -> dict[str, Any]:
    with session_scope() as session:
        slugs = [
            t.slug
            for t in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars()
        ]
    return {slug: team_review(slug) for slug in slugs}
