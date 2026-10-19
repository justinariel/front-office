"""Add/drop proposals: one card, one decision, the drop's cost stated (DOCTRINE)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from front_office.agents.base import REPO_ROOT
from front_office.analysis.intel import Intel
from front_office.analysis.upgrades import _proj, clears_waivers_likelihood
from front_office.chat.cards import post_decision_card
from front_office.db.models import Approval, EspnAccount, Proposal, Team
from front_office.db.session import get_setting, session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.store import store_snapshot
from front_office.projections.ingest import roster_players
from front_office.proposals.service import ZERO_SLOT, create_or_supersede
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

REFUSAL_DAYS = 14


def refused_moves(session, team_id: int, days: int = REFUSAL_DAYS) -> list[dict[str, Any]]:
    """Add/drop and waiver cards the owner rejected in the last `days`, newest first. A rejected
    zero-slot card counts: it refused that drop as much as a Personnel card would (D62)."""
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


def playbook_names(slug: str, section: str) -> set[str]:
    """Lowercased bold names under '## <section>' in the team playbook ('Untouchables',
    'Handcuffs to protect'). A team with no playbook file has none."""
    path = REPO_ROOT / "playbook" / f"{slug}.md"
    if not path.exists():
        return set()
    m = re.search(rf"## {re.escape(section)}\n(.*?)(?:\n## |\Z)", path.read_text(), re.S)
    if not m:
        return set()
    names = set()
    for line in m.group(1).splitlines():
        mm = re.match(r"- \*\*([^*]+)\*\*", line.strip())
        if mm:
            names.add(mm.group(1).strip().lower())
    return names


def untouchables(slug: str) -> set[str]:
    """Names under '## Untouchables' in the team playbook."""
    return playbook_names(slug, "Untouchables")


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


def _fmt_pt(dt: datetime | None, tz: str) -> str:
    if dt is None:
        return "unknown"
    out = dt.astimezone(ZoneInfo(tz)).strftime("%a %-I:%M%p")
    return out.replace("AM", "am").replace("PM", "pm")


def _need_card(
    need: dict[str, Any],
    fa: dict[str, Any],
    add_wk: float | None,
    add_ssn: float | None,
    add_owned: float | None,
    drop: Any,
    drop_ssn: float | None,
    drop_owned: float | None,
    confidence: dict[str, Any],
    shadow: bool,
    expires_at: datetime,
    tz: str,
) -> list[str]:
    """A zero-slot card (D62): the ask, then at most five bullets, with the drop's cost stated
    beside the add's gain (DOCTRINE)."""
    from front_office.agents.context import PRO_TEAMS
    from front_office.analysis.confidence import confidence_line

    label, add = need["label"], fa["player"]["fullName"]
    ask = f"Add {add}" + (f", drop {drop.name}" if drop else "")
    lines = [f"**Decision: {ask} for this week's {label}?**"]
    lines.append(f"• {label} scores 0 as set: {need['why']}; no one on the bench can play {label}.")
    kick = need.get("add_kickoff")
    team = PRO_TEAMS.get(fa["player"].get("proTeamId"), "?")
    when = _fmt_pt(datetime.fromisoformat(kick), tz) + " PT" if kick else "kickoff unknown"
    add_line = (
        f"• {add}: {add_wk or 0:.1f} this week ({team}, {when}), {add_ssn or 0:.0f} season, "
        f"{add_owned or 0:.0f}% owned."
    )
    if need.get("passed_over"):
        add_line += f" {need['passed_over']}; this is the next best."
    lines.append(add_line)
    if drop:
        cost = (
            f"• Drop cost: {drop.name} projects {drop_ssn or 0:.0f}, {drop_owned or 0:.0f}% owned, "
            f"{clears_waivers_likelihood(drop_owned)}"
        )
        if need.get("drop_out_for_season"):
            cost += "; out for the season, so no rest-of-season role to keep."
        elif need.get("level") is not None:
            cost += f"; free-agent {drop.position}s project up to {need['level']:.0f}."
        else:
            cost += "."
        lines.append(cost)
    else:
        lines.append("• No drop: a roster spot is open.")
    if shadow:
        by = expires_at.astimezone(ZoneInfo(tz)).strftime("%-I:%M%p")
        by = by.replace("AM", "am").replace("PM", "pm")
        start = need.get("start") or [f"{add} at {label}"]
        how = (
            f"add and start {add} at {label}"
            if start == [f"{add} at {label}"]
            else f"add {add} and set {', '.join(start)}"
        )
        lines.append(f"• Shadow mode: approving sends nothing; {how} in the ESPN app by {by}.")
    else:
        lines.append("• Approve and the start card follows within a minute.")
    conf = confidence_line(confidence)
    so = confidence.get("second_opinion") or {}
    if so.get("verdict") == "dissent":
        conf += f"; Reviewer dissents: {so.get('one_line')}"
    lines.append("• " + conf)
    lines.append(f"Expires {_fmt_pt(expires_at, tz)} PT. Detail in the thread.")
    return lines


def propose_add_drop(
    slug: str,
    add_name: str | None,
    drop_name: str | None,
    why: list[str],
    staff_confidence: int | None = None,
    review_it: bool = True,
    owner_named: bool = False,
    *,
    payload: dict[str, Any] | None = None,
    read_at: datetime | None = None,
    add_entry: dict[str, Any] | None = None,
    add_id: int | None = None,
    drop_id: int | None = None,
    need: dict[str, Any] | None = None,
    expires_at: datetime | None = None,
    origin: str = "agent",
    expect: Any = None,
    fast: bool = False,
) -> dict[str, Any]:
    """Validate the move against live data and post a decision card. Returns what happened.

    `add_name` None is a drop-only card. `owner_named`: the owner named this move himself, so a
    playbook untouchable is stated on the card rather than refused (the owner decides moves).

    The zero-slot check (D62) names its move exactly and reuses its own read: `payload` and
    `read_at` are a league read the caller made (no second read, no session held during one),
    `add_entry` is the free agent's pool entry (or `add_id`, looked up by id), `drop_id` the
    player to drop, `need` the hole the card fills (sources[0].zero_slot), and `expect` the
    hole's latest card as the caller saw it, checked again under the card lock. `fast`: the
    kickoff lane, where a row held by a general-lane job is not waited on for long (D59)."""
    hole = need is not None
    if not hole:
        if add_name is not None and not add_name.strip():
            reason = "add_name is blank: name the add, or none for a drop alone"
            return {"ok": False, "reason": reason}
        if add_name is None and not drop_name:
            return {"ok": False, "reason": "name an add, a drop, or both"}
    elif add_entry is None and add_id is None:
        return {"ok": False, "reason": "a zero-slot card names its add"}
    settings = get_settings()
    vault = Vault(settings.secret_key)
    now = datetime.now(UTC)
    with session_scope() as session:
        if fast:
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, vault, account.name)
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        if payload is None:
            payload = reads.league(team.league_id)
        snap, _ = store_snapshot(session, team, payload, read_at)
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
        shadow = get_setting(session, "execution_mode:add_drop", "shadow") != "live"
        if hole:  # a hole card is close to its deadline: the Reviewer only with hours to spare
            review_it = review_it and (expires_at or now) > now + timedelta(hours=3)
        intel = Intel.load(session, season, period) if review_it or not hole else None

    fa = add_entry
    if fa is None and add_id is not None:
        found = reads.player_entries(league_id, period, [add_id])
        fa = next((e for e in found if int(e["player"]["id"]) == add_id), None)
        if fa is None:
            return {"ok": False, "reason": f"player {add_id} was not found"}
    if fa is None and add_name is not None:
        fa = find_free_agent(reads, league_id, period, add_name)
        if fa is None:
            return {"ok": False, "reason": f"{add_name} is not in the free-agent pool"}
    if hole and fa.get("status") != "FREEAGENT":
        name = fa["player"].get("fullName")
        if fa.get("status") == "WAIVERS":
            reason = f"{name} is on waivers; a claim cannot fill this week's {need['label']}"
        else:
            reason = f"{name} is not a free agent ({fa.get('status')})"
        return {"ok": False, "reason": reason}
    kind = "waiver" if fa and fa.get("status") == "WAIVERS" else "add_drop"
    add_wk = add_ssn = add_owned = None
    if fa:
        add_wk, add_ssn = _proj(fa["player"], season, period)
        add_owned = (fa["player"].get("ownership") or {}).get("percentOwned")

    drop = None
    if drop_id is not None:
        drop = next((p for p in players if p.player_id == drop_id), None)
        if drop is None:
            return {"ok": False, "reason": f"player {drop_id} is not on {team_name}"}
    elif drop_name:
        wanted = drop_name.strip().lower()
        drop = next((p for p in players if p.name.lower() == wanted), None) or next(
            (p for p in players if wanted in p.name.lower()), None
        )
        if drop is None:
            return {"ok": False, "reason": f"{drop_name} is not on {team_name}"}
    if drop is not None:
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
        if intel is not None:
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
    confidence: dict[str, Any] = {"staff": staff_confidence}
    if hole:
        from front_office.analysis.confidence import lineup_odds

        expires_at = expires_at or now + timedelta(hours=24)
        gain = round(float(need.get("gain") or 0), 1)
        ask = f"Add {fa['player']['fullName']}" + (f", drop {drop.name}" if drop else "")
        headline = f"{ask} for this week's {need['label']}"
        # The line is never blank: the projection odds of the gain stand in for a staff number.
        confidence["projection_odds"] = lineup_odds(gain, 2)
    else:
        expires_at = now + timedelta(hours=24)
        gain = round((add_ssn or 0) - (drop_ssn or 0), 1)
        verb = "Claim" if kind == "waiver" else "Add"
        if fa:
            move = f"{verb} {fa['player']['fullName']}" + (f", drop {drop.name}" if drop else "")
        else:
            move = f"Drop {drop.name}"
        headline = move + f" ({'+' if gain >= 0 else ''}{gain} season)"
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
                    **({"zero_slot": need} if hole else {}),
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
    from front_office.analysis.confidence import confidence_line

    if hole:
        lines = _need_card(
            need,
            fa,
            add_wk,
            add_ssn,
            add_owned,
            drop,
            drop_ssn,
            drop_owned,
            confidence,
            shadow,
            expires_at,
            settings.timezone,
        )
    else:
        lines = [f"**Decision: {headline}**"]
        for w in why[:2]:
            lines.append(f"• {w}")
        if drop:
            lines.append(
                f"• Drop cost: {drop.name} projects {drop_ssn or 0:.0f}, "
                f"{drop_owned or 0:.0f}% owned, {clears_waivers_likelihood(drop_owned)}."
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
    source: dict[str, Any] = {
        "source": "espn_snapshot",
        "snapshot_id": snapshot_id,
        "scoring_period": period,
        "settings_hash": settings_hash,
    }
    settled = None
    held: dict[str, int] = {}
    if not hole and drop is not None and not owner_named:  # the owner decides moves (D61)
        drop_pid = drop.player_id

        def settled(s) -> bool:
            """One player is never the drop on two open cards (D62): checked again under the
            team's add/drop card lock, which every hole card is filed under."""
            s.execute(
                text("select pg_advisory_xact_lock(:team, hashtext('add_drop'))"),
                {"team": team_id},
            )
            for c in s.execute(
                select(Proposal).where(
                    Proposal.team_id == team_id,
                    Proposal.origin == ZERO_SLOT,
                    Proposal.status == "open",
                    Proposal.expires_at > datetime.now(UTC),
                )
            ).scalars():
                if any(i.get("type") == "DROP" and i.get("player_id") == drop_pid for i in c.items):
                    held["card"] = c.id
                    return True
            return False

    if hole:
        # sources[0]: open_proposal and the executor read the hole from the first source.
        source.update({"read_at": (read_at or now).isoformat(), "zero_slot": need})
        from front_office.proposals.slot_fill import still_open_for

        add_pid = int(fa["player"]["id"])

        drop_pid = drop.player_id if drop is not None else None

        def settled(s) -> bool:
            return not still_open_for(s, team_id, period, need["key"], expect, add_pid, drop_pid)

    with session_scope() as session:
        if fast:
            session.execute(text("SET LOCAL lock_timeout = '5s'"))
        proposal, outcome = create_or_supersede(
            session,
            team_id=team_id,
            kind=kind,
            scoring_period=period,
            items=items,
            reasoning=card,
            expected_gain=gain,
            sources=[source],
            expires_at=expires_at,
            report_id=None,
            confidence=confidence,
            origin=origin,
            supersede_key=need["key"] if hole else None,
            settled=settled,
        )
        if outcome == "settled":
            if held:
                reason = f"{drop.name} is the drop on open card #{held['card']}"
                return {"ok": False, "reason": reason, "outcome": "held"}
            return {"ok": False, "reason": "settled", "outcome": "settled"}
        if outcome == "unchanged" and proposal.discord_message_id:
            return {"ok": True, "proposal_id": proposal.id, "outcome": "unchanged"}
        if outcome == "unchanged":  # its post failed: the card goes out as it was filed
            card = proposal.reasoning or card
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
