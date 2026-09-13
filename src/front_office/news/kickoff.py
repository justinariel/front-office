"""Kickoff windows: thirty-second status checks on starters, and a deterministic swap card."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.db.models import EspnAccount, LeagueSnapshot, Team
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.espn.scoreboard import kickoffs
from front_office.espn.store import store_snapshot
from front_office.projections.ingest import BENCH, IR, roster_players
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

WINDOW_BEFORE = timedelta(minutes=120)
BAD = {"OUT", "INJURY_RESERVE", "SUSPENSION", "DOUBTFUL"}


def cached_kickoffs(session, season: int, week: int) -> dict[str, datetime]:
    key = f"kickoffs:{season}:{week}"
    cached = get_setting(session, key)
    if cached and datetime.fromisoformat(cached["at"]) > datetime.now(UTC) - timedelta(hours=1):
        return {k: datetime.fromisoformat(v) for k, v in cached["map"].items()}
    ko = kickoffs(season, week)
    if ko:
        set_setting(
            session,
            key,
            {"at": datetime.now(UTC).isoformat(), "map": {k: v.isoformat() for k, v in ko.items()}},
        )
    return ko


def active_windows(now: datetime | None = None) -> list[dict[str, Any]]:
    """Teams with a starter whose game kicks off within the next two hours (from the latest snapshot)."""
    now = now or datetime.now(UTC)
    out = []
    with session_scope() as session:
        for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
            snap = session.execute(
                select(LeagueSnapshot)
                .where(LeagueSnapshot.team_id == team.id)
                .order_by(LeagueSnapshot.taken_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if not snap:
                continue
            season, week = int(snap.payload["seasonId"]), int(snap.payload["scoringPeriodId"])
            ko = cached_kickoffs(session, season, week)
            starters = [
                p
                for p in roster_players(snap.payload, team.espn_team_id)
                if p.slot not in (BENCH, IR)
            ]
            soon = []
            for p in starters:
                k = ko.get(p.nfl_team)
                if k and k - WINDOW_BEFORE <= now <= k:
                    soon.append({"player": p.name, "nfl_team": p.nfl_team, "kickoff": k})
            if soon:
                out.append(
                    {
                        "slug": team.slug,
                        "starters": soon,
                        "next_kickoff": min(s["kickoff"] for s in soon),
                    }
                )
    return out


def status_changes(
    old_payload: dict[str, Any], new_payload: dict[str, Any], espn_team_id: int
) -> list[dict[str, Any]]:
    """Starters whose availability flag worsened between two snapshots."""
    old = {p.player_id: p for p in roster_players(old_payload, espn_team_id)}
    changes = []
    for p in roster_players(new_payload, espn_team_id):
        if p.slot in (BENCH, IR):
            continue
        prev = old.get(p.player_id)
        prev_status = prev.injury_status if prev else "ACTIVE"
        if p.injury_status in BAD and prev_status not in BAD:
            changes.append(
                {
                    "player_id": p.player_id,
                    "name": p.name,
                    "from": prev_status,
                    "to": p.injury_status,
                }
            )
        elif p.projection == 0 and prev and (prev.projection or 0) > 0 and p.injury_status in BAD:
            changes.append(
                {
                    "player_id": p.player_id,
                    "name": p.name,
                    "from": prev_status,
                    "to": p.injury_status,
                }
            )
    return changes


def status_check(slug: str) -> dict[str, Any]:
    """One thirty-second check: fresh roster read, diff against the last snapshot, fast card if needed."""
    settings = get_settings()
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, Vault(settings.secret_key), account.name)
        last = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one()
        old_payload, espn_team_id, league_id, channel_id = (
            last.payload,
            team.espn_team_id,
            team.league_id,
            team.discord_channel_id,
        )
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        payload = reads.league(league_id)
        changes = status_changes(old_payload, payload, espn_team_id)
        store_snapshot(session, team, payload)
        team_name = team.team_name
    if not changes:
        return {"changes": 0}
    from front_office.proposals.lineup import propose_lineup

    out = propose_lineup(
        slug, scheduled=False, post=True, review_it=False, fast=True, trigger=changes
    )
    if channel_id and settings.discord_bot_token and out.get("proposal_id"):
        from front_office.chat.cards import channel_id_for
        from front_office.chat.surface import post_message

        names = ", ".join(f"{c['name']} {c['to']}" for c in changes)
        try:
            post_message(
                settings.discord_bot_token,
                channel_id_for("alerts"),
                f"⚠️ {team_name}: {names}. Swap card posted in the team channel.",
                role="head_coach",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("alert post failed: %r", e)
    return {"changes": changes, **{k: v for k, v in out.items() if k not in ("card", "detail")}}
