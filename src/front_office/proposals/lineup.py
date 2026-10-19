"""Lineup proposal pipeline: fresh read, optimizer, Head Coach, one card with two buttons."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from front_office.agents.head_coach import explain
from front_office.agents.reviewer import review
from front_office.analysis.confidence import confidence_line, lineup_odds
from front_office.analysis.holes import Hole, holes
from front_office.analysis.intel import Intel, teams_on_bye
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
    espn_total,
    judge,
    near_tie_options,
    starters,
)
from front_office.optimizer.lineup import describe_moves, optimize
from front_office.projections.ingest import (
    BENCH,
    IR,
    mark_byes,
    roster_players,
    store_projections,
)
from front_office.proposals.service import create_or_supersede, open_proposal
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _fmt_pt(dt: datetime | None, tz: str) -> str:
    if not dt:
        return "unknown"
    return (
        dt.astimezone(ZoneInfo(tz)).strftime("%a %-I:%M%p").replace("AM", "am").replace("PM", "pm")
    )


def _t20_check_if_out(session, proposal: Proposal, moved, trigger) -> None:
    """A fast card that moves a starter just ruled out is checked again shortly before kickoff.
    The standing rule covers that swap only: a card that leaves them where they are (no one can
    take the slot) stays the owner's call."""
    from front_office.execution.policy import schedule_policy_check

    bad = {"OUT", "INJURY_RESERVE", "SUSPENSION"}
    ruled_out = {c.get("player_id") for c in (trigger or []) if c.get("to") in bad}
    kicks = [p.kickoff for p in moved if p.kickoff]
    if ruled_out & {p.player_id for p in moved} and kicks:
        schedule_policy_check(session, proposal, min(kicks))


def _queue_fast_fill(
    slug: str, season: int, period: int, found: list[Hole], trigger, read_at: datetime
) -> list[dict[str, Any]]:
    """A starter just ruled out with no one on the bench to take his slot: the free-agent check
    runs in the kickoff lane now, and the caller says so in #alerts (D62)."""
    from front_office.jobs.queue import URGENT, enqueue

    to = {c.get("player_id"): c.get("to") for c in (trigger or []) if c.get("player_id")}
    hit = [h for h in found if h.fixable and h.starter_id in to]
    if not hit:
        return []
    with session_scope() as session:
        session.execute(text("SET LOCAL lock_timeout = '5s'"))
        for h in hit:
            enqueue(
                session,
                "slot_fill_fast",
                {"slug": slug},
                idempotency_key=f"slot_fill_fast:{slug}:{season}-{period}:{h.key}:{to[h.starter_id]}",
                priority=URGENT,
                deadline=read_at + timedelta(minutes=5),
                max_attempts=2,
            )
    return [
        {"key": h.key, "starter": h.starter, "label": h.label, "to": to[h.starter_id]} for h in hit
    ]


def _fill_inline(slug: str, payload: dict[str, Any], read_at: datetime) -> list[dict[str, Any]]:
    """The zero-slot fill on this run's own read, before the Head Coach (D62). A failure here
    must not cost the lineup card; the post says the check failed."""
    from front_office.proposals.slot_fill import fill_zero_slots

    try:
        return fill_zero_slots(slug, payload, read_at)["holes"]
    except Exception as e:  # noqa: BLE001
        log.warning("zero-slot fill for %s failed: %r", slug, e)
        _retry_fill(slug, read_at)
        return []


def _retry_fill(slug: str, read_at: datetime) -> None:
    """The failed inline check runs again as a job, so a card it filed but could not post is
    posted then: no snapshot may come to queue one (D62)."""
    from front_office.jobs.queue import URGENT, enqueue

    try:
        with session_scope() as session:
            enqueue(
                session,
                "slot_fill",
                {"slug": slug},
                idempotency_key=f"slot_fill:{slug}:inline-{read_at:%Y%m%dT%H%M}",
                priority=URGENT,
                deadline=read_at + timedelta(minutes=30),
                max_attempts=2,
            )
    except Exception as e:  # noqa: BLE001
        log.warning("zero-slot fill retry for %s not queued: %r", slug, e)


def _hole_lines(
    found: list[Hole], fills: list[dict[str, Any]], queued: list[dict[str, Any]], ran: bool
) -> list[tuple[str, str]]:
    """(the zero, what became of it) per hole: the inline fill's outcomes when it ran, the
    holes the kickoff lane is checking now, and otherwise the zero alone. Never a promise."""
    from front_office.proposals.slot_fill import outcome_line

    def head(o) -> str:
        return f"{o['label']} scores 0: {o['why']}; no one on the bench can play {o['label']}."

    if fills:
        return [(head(o), outcome_line(o)) for o in fills]
    if queued:
        keys = {q["key"] for q in queued}
        rows = [{"label": h.label, "why": h.why()} for h in found if h.key in keys]
        return [(head(o), "Free-agent check running.") for o in rows]
    tail = "The free-agent check failed this run." if ran else ""
    return [(head({"label": h.label, "why": h.why()}), tail) for h in found]


def propose_lineup(
    slug: str,
    scheduled: bool = False,
    post: bool = True,
    review_it: bool = True,
    fast: bool = False,
    trigger: list[dict[str, Any]] | None = None,
    payload: dict[str, Any] | None = None,
    read_at: datetime | None = None,
) -> dict[str, Any]:
    """`payload` is a league read the caller just made at `read_at` (a kickoff status check), so
    the fast path does not read ESPN twice at its busiest hour (D59)."""
    settings = get_settings()
    read_at = read_at or datetime.now(UTC)
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        if fast:
            # The kickoff lane never queues behind a general-lane job holding the snapshot row
            # or the card lock: a failure here is retried by the next check, 30 seconds on.
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        if payload is None:
            account = session.get(EspnAccount, team.account_id)
            cookies = espn_cookies(session, vault, account.name)
            with EspnReadClient(settings.espn_reads_base, settings.season, cookies) as reads:
                payload = reads.league(team.league_id)
        snap, _ = store_snapshot(session, team, payload, read_at)
        players = roster_players(payload, team.espn_team_id)
        from front_office.news.verdicts import apply_to_players

        research_overrides = apply_to_players(session, players)
        period = int(payload["scoringPeriodId"])
        season = int(payload["seasonId"])
        if fast:
            from front_office.news.kickoff import cached_kickoffs

            ko = cached_kickoffs(session, season, period)
        else:
            ko = kickoffs(season, period)
            if ko:  # the zero-slot fill below reuses this read (D62)
                from front_office.db.session import set_setting

                at = datetime.now(UTC).isoformat()
                ko_map = {k: v.isoformat() for k, v in ko.items()}
                set_setting(session, f"kickoffs:{season}:{period}", {"at": at, "map": ko_map})
        for p in players:
            p.kickoff = ko.get(p.nfl_team)
        # Intel.load refreshes the season schedule; byes are then read from that cache alone.
        intel = None if fast else Intel.load(session, season, period, env_hours=0.25)
        # A starter on bye is a sure zero, not a missing projection (D62).
        mark_byes(players, teams_on_bye(session, season, period, fetch=False))
        slots = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
        result = optimize(players, slots)
        projection_ids = store_projections(session, snap, players)
        team_id, channel_id, team_name = team.id, team.discord_channel_id, team.team_name
        espn_team_id = team.espn_team_id
        snapshot_id, settings_hash = snap.id, snap.settings_hash
        raw_players = {
            int(e["playerId"]): e["playerPoolEntry"]["player"]
            for t in payload["teams"]
            if t["id"] == team.espn_team_id
            for e in t["roster"]["entries"]
        }

    pure = result
    original = {p.player_id: p.projection for p in players}
    near = [] if fast else near_tie_options(result, players)
    # Zero slots: the free-agent card is checked for here, on this read and before the Head
    # Coach, so the post can say what became of it (D62).
    found = holes(pure, datetime.now(UTC))
    queued = _queue_fast_fill(slug, season, period, found, trigger, read_at) if fast else []
    # A run that posts nothing (post=False) posts no hole card either.
    ran = bool(found) and post and not fast
    fills = _fill_inline(slug, payload, read_at) if ran else []
    hole_lines = _hole_lines(found, fills, queued, ran) if not fast or queued else []
    extra = {"zero_slots": fills, **({"holes_queued": queued} if queued else {})}

    def no_action(note: str = "") -> dict[str, Any]:
        if post and scheduled and channel_id and settings.discord_bot_token:
            if hole_lines:
                # A slot at 0 is never "no action needed": say it, and what became of it.
                rest = [f for f in pure.flags if "no playable replacement" not in f]
                lines = [f"**{head}** {tail}".rstrip() for head, tail in hole_lines]
                lines.append(
                    f"Rest of the lineup is set: {pure.total_projected} projected."
                    + (f" {note}" if note else "")
                    + (" Flags: " + "; ".join(rest) if rest else "")
                )
                text = "\n".join(lines)
            else:
                text = (
                    f"**No action needed.** Lineup already optimal: {pure.total_projected} "
                    "projected."
                    + (f" {note}" if note else "")
                    + (" Flags: " + "; ".join(pure.flags) if pure.flags else "")
                )
            post_message(settings.discord_bot_token, channel_id, text, role="head_coach")
            log_channel_post(channel_id, text, role="head_coach")
        return {"moves": 0, "projected": pure.total_projected, "flags": pure.flags, **extra}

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
        "zero_slots": [{"zero": head, "done": tail} for head, tail in hole_lines],
    }
    coach_calls: list[dict[str, Any]] = []
    rejected: list[str] = []
    final = staff = pure  # final: what the card proposes; staff: the coach's own lineup
    vetoed = False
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
            call = judge(pure, players, slots, explanation.adjustments, near, NEAR_TIE)
            final, staff, coach_calls, rejected, vetoed = (
                call.card,
                call.staff,
                call.calls,
                call.rejected,
                call.vetoed,
            )
        for r in rejected:
            log.warning("coach adjustment rejected for %s: %s", slug, r)

    if not final.moves:
        return no_action("Coach reviewed the near-ties; no change.")

    moved = involved(final)
    expires_at = expiry(final)
    if expires_at <= datetime.now(UTC):
        return {"moves": len(final.moves), "skipped": "kickoff already passed for a moved player"}

    card_total = espn_total(final, original)
    coach_total = espn_total(staff, original)
    gain = round(card_total - pure.current_projected, 2)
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

    def swap_text(res) -> str:
        ins = [names[m.player_id].name for m in res.moves if m.from_slot in (BENCH, IR)]
        outs = [names[m.player_id].name for m in res.moves if m.to_slot in (BENCH, IR)]
        if ins and outs:
            return f"Start {', '.join(ins)} over {', '.join(outs)}"
        return "; ".join(describe_moves(res.moves, players))

    # The coach wrote his headline, bullets and confidence for the lineup after all of his
    # adjustments. If any was rejected, that text describes a lineup the card does not propose.
    coach_text = not rejected and not vetoed
    if rejected and not vetoed:
        explanation.headline = f"{swap_text(final)} (+{gain})"
        explanation.bullets = [
            f"Projected {pure.current_projected} → {card_total} on ESPN numbers.",
            f"The Coach's call did not stand: {rejected[0]}",
        ]

    # On a veto the coach's confidence is in his own lineup, not in the card's move.
    confidence: dict[str, Any] = {
        "staff": explanation.confidence if coach_text else None,
        "coach_hold": explanation.confidence if vetoed else None,
        "projection_odds": lineup_odds(gain, len(final.moves)),
    }
    if review_it:
        try:
            options = [
                {
                    "label": "optimizer lineup" if vetoed else "proposed lineup",
                    "moves": final_moves,
                    "projected_espn": card_total,
                },
                {
                    "label": "keep current lineup (the Head Coach's call)"
                    if vetoed
                    else "keep current lineup",
                    "projected": pure.current_projected,
                },
            ]
            if coach_calls and not vetoed:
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
                    # On a veto the card carries the optimizer's lineup while the staff's
                    # proposal is the coach's; label both so concur/dissent cannot be misread.
                    ("optimizer_lineup" if vetoed else "proposed_lineup"): [
                        {
                            "slot": SLOT_LABELS.get(a.slot, a.slot),
                            "name": a.player.name if a.player else None,
                        }
                        for a in final.assignments
                    ],
                    **(
                        {
                            "staff_lineup": [
                                {
                                    "slot": SLOT_LABELS.get(a.slot, a.slot),
                                    "name": a.player.name if a.player else None,
                                }
                                for a in staff.assignments
                            ]
                        }
                        if vetoed
                        else {}
                    ),
                    "gain_on_espn_numbers": gain,
                    "flags": pure.flags,
                },
                options=options,
                proposal={
                    "headline": (
                        "The Head Coach's lineup (staff_lineup) over the optimizer's move"
                        if staff.moves
                        else "Hold: keep the current lineup over the optimizer's move"
                    )
                    if vetoed
                    else explanation.headline,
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

    so = confidence.get("second_opinion") or {}
    if vetoed:
        # The coach kept out everyone the optimizer brought in. The owner decides: the card
        # carries the optimizer's move, and leaving it alone keeps the current lineup.
        c = coach_calls[0]
        stance = "disagrees" if staff.moves else "says hold"
        card_lines = [
            f"**Decision: {swap_text(final)} (+{gain} projected)? The Head Coach {stance}.**"
        ]
        card_lines.append(f"• Coach: {c['player']} {c['delta']:+.1f}: {c['reason']}")
        card_lines.append(
            "• Approve to make the optimizer's move; leave the card alone to keep your lineup."
        )
        card_lines.append("• " + confidence_line(confidence))
        if so.get("verdict") in ("concur", "dissent"):
            side = "the Coach" if so["verdict"] == "concur" else "the optimizer"
            card_lines.append(f"• Reviewer backs {side}: {so.get('one_line')}")
        card_lines += [f"• {head} {tail}".rstrip() for head, tail in hole_lines[:1]]
    else:
        card_lines = [f"**Decision: {explanation.headline}**"]
        keep = (2 if coach_calls else 3) - (1 if hole_lines else 0)  # five bullets at most
        card_lines += [f"• {b}" for b in explanation.bullets[:keep]]
        card_lines += [f"• {head} {tail}".rstrip() for head, tail in hole_lines[:1]]
        if coach_calls:
            c = coach_calls[0]
            card_lines.append(f"• Coach call: {c['player']} {c['delta']:+.1f}: {c['reason']}")
        card_lines.append("• " + confidence_line(confidence))
        if so.get("verdict") == "dissent":
            card_lines.append(f"• Reviewer dissents: {so.get('one_line')}")
    card_lines.append(f"Expires {context['expires_pt']} PT. Detail in the thread.")
    card = "\n".join(card_lines)
    detail_lines = [f"Lineup change for {team_name}, week {period}", ""]
    detail_lines += [f"- {m}" for m in final_moves]
    detail_lines += [
        "",
        f"Projected on ESPN numbers: {pure.current_projected} → {card_total} (+{gain})",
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
        if vetoed:
            coach_moves = "; ".join(describe_moves(staff.moves, players))
            detail_lines += [
                "",
                f"The Coach's lineup ({coach_total} projected): {coach_moves}"
                if staff.moves
                else f"The Coach's lineup keeps everyone where they are ({coach_total} projected).",
                "",
                "Coach's read:",
            ]
            detail_lines += [f"- {b}" for b in explanation.bullets]
        else:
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
        if fast:
            session.execute(text("SET LOCAL lock_timeout = '10s'"))
        existing = open_proposal(session, team_id, "lineup")
        was_veto = bool(existing) and (existing.confidence or {}).get("coach_hold") is not None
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
                    "read_at": read_at.isoformat(),
                }
            ],
            expires_at=expires_at,
            report_id=report_id,
            confidence=confidence,
            origin="fast_path" if fast else "agent",
            force=existing is not None and was_veto != vetoed,
            read_at=read_at,
        )
        if outcome == "stale":
            log.info(
                "lineup card for %s skipped: open card %s is from a newer read", slug, proposal.id
            )
            return {"moves": len(final.moves), "outcome": "stale"}
        if outcome == "unchanged" and proposal.discord_message_id:
            if fast:  # the card is out, but its starter may only now be ruled out (D59)
                _t20_check_if_out(session, proposal, moved, trigger)
            return {
                "moves": len(final.moves),
                "proposal_id": proposal.id,
                "outcome": "unchanged",
                **extra,
            }
        # Re-posting an unchanged card (its first post failed) keeps its one record.
        if outcome != "unchanged":
            session.add(
                DecisionRecord(
                    team_id=team_id,
                    proposal_id=proposal.id,
                    snapshot_id=snapshot_id,
                    projection_ids=projection_ids,
                    news_ids=[],
                    feasible_set=near,
                    staff_choice={
                        "starters": starters(staff),
                        "coach_adjustments": coach_calls,
                        "coach_veto": vetoed,
                    },
                    unchanged_choice={
                        "lineup": {p.player_id: p.slot for p in players if p.slot not in (20, 21)}
                    },
                    optimizer_choice={"starters": starters(pure)},
                    expected_points={
                        "staff": coach_total,
                        "unchanged": pure.current_projected,
                        "optimizer": pure.total_projected,
                        "card": card_total,
                    },
                    inputs={
                        "judgment_pool": context["judgment_pool"],
                        "game_lines_as_of": intel.env_as_of if intel else None,
                        "game_lines_stale": intel.env_stale if intel else None,
                        "research_overrides": research_overrides,
                        "coach_rejected": rejected,
                        "fast": fast,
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

        thread_id = getattr(LAST_THREAD, "id", None)
        # The card's record, the statuses it acted on and its follow-ups commit together, tried
        # again over a blip. If they still fail, none of it is kept: the next status check sees
        # the change, posts the card again (its nonce returns the same message) and redoes them.
        for attempt in range(3):
            try:
                with session_scope() as session:
                    from front_office.news.kickoff import record_acted_on

                    prop = session.get(Proposal, proposal_id)
                    prop.discord_message_id = message_id
                    prop.discord_thread_id = thread_id
                    record_acted_on(session, team_id, payload, espn_team_id, read_at)
                    if fast:
                        from front_office.jobs.queue import NORMAL, enqueue

                        _t20_check_if_out(session, prop, moved, trigger)
                        enqueue(
                            session,
                            "lineup_explain",
                            {"proposal_id": proposal_id, "context": context},
                            idempotency_key=f"lineup_explain:{proposal_id}",
                            priority=NORMAL,
                        )
                break
            except Exception:  # noqa: BLE001
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)
    return {
        "moves": len(final.moves),
        "proposal_id": proposal_id,
        "version": version,
        "outcome": outcome,
        "gain": gain,
        "coach_calls": len(coach_calls),
        **extra,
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
