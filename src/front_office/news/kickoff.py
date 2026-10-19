"""Kickoff windows: thirty-second status checks on starters, and a deterministic swap card."""

from __future__ import annotations

import logging
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from front_office.db.models import EspnAccount, LeagueSnapshot, Setting, Team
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
# A status check's ESPN read gets this long in all (D59). Connecting gets 10 seconds, and the
# wait for the headers or the next chunk 20, the same as league sync's, since ESPN at its
# busiest can take over 10 to start answering; a read ends within about 50 seconds.
READ_BUDGET_SECONDS = 30
READ_TIMEOUT = httpx.Timeout(10.0, read=20.0)
# The check compares each read with a record of the statuses already acted on (D59), not with
# the latest snapshot: league sync, lineup cards and the executor rewrite that, and a check that
# saved a new snapshot and then failed before its card left every later check seeing no change.
# The record moves on only when a check finds nothing to card or a lineup card goes out (from
# any lane, in the card's own transaction), so a change a failed check could not card is found
# again however long the gap, and one a card already put to the owner is not asked again.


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
    """Teams with a starter whose game kicks off within two hours, from the latest snapshot."""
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


def roster_statuses(payload: dict[str, Any], espn_team_id: int) -> dict[str, list[Any]]:
    """player id -> [ESPN tag, projection] for a team's roster."""
    return {
        str(p.player_id): [p.injury_status, p.projection]
        for p in roster_players(payload, espn_team_id)
    }


def _worse(prev: list[Any] | None, now: list[Any]) -> bool:
    """[ESPN tag, projection] `now` is a ruling `prev` was not: newly doubtful or worse, or
    such a tag whose projection has just gone to zero."""
    prev_status = prev[0] if prev else "ACTIVE"
    worse = now[0] in BAD and prev_status not in BAD
    zeroed = now[1] == 0 and bool(prev) and (prev[1] or 0) > 0 and now[0] in BAD
    return worse or zeroed


def changes_since(
    before: dict[str, list[Any]], new_payload: dict[str, Any], espn_team_id: int
) -> list[dict[str, Any]]:
    """Starters whose availability flag worsened since `before` (roster_statuses)."""
    changes = []
    for p in roster_players(new_payload, espn_team_id):
        if p.slot in (BENCH, IR):
            continue
        prev = before.get(str(p.player_id))
        if _worse(prev, [p.injury_status, p.projection]):
            changes.append(
                {
                    "player_id": p.player_id,
                    "name": p.name,
                    "from": prev[0] if prev else "ACTIVE",
                    "to": p.injury_status,
                }
            )
    return changes


def status_changes(
    old_payload: dict[str, Any], new_payload: dict[str, Any], espn_team_id: int
) -> list[dict[str, Any]]:
    """Starters whose availability flag worsened between two snapshots."""
    return changes_since(roster_statuses(old_payload, espn_team_id), new_payload, espn_team_id)


def _baseline(session, team: Team) -> dict[str, list[Any]]:
    """The statuses already acted on. The first record is taken from the latest snapshot and
    saved at once, before this check stores a newer snapshot, so a check that then fails cannot
    take the change with it. After that, a snapshot newer than the record lends it everything
    but a worsening: a player back from a ruling (last week's OUT, healthy since) must not hide
    the next one, and a worsening no one has acted on stays a change until a card goes out."""
    key = f"status_baseline:{team.id}"
    row = session.get(Setting, key, with_for_update=True)
    last = session.execute(
        select(LeagueSnapshot)
        .where(LeagueSnapshot.team_id == team.id)
        .order_by(LeagueSnapshot.taken_at.desc())
        .limit(1)
    ).scalar_one()
    seen = roster_statuses(last.payload, team.espn_team_id)
    if row is None:
        set_setting(session, key, {"at": datetime.now(UTC).isoformat(), "players": seen})
        return seen
    stored = row.value["v"]
    if last.taken_at <= datetime.fromisoformat(stored["at"]):
        return stored["players"]
    players = dict(stored["players"])
    for pid, now in seen.items():
        if not _worse(players.get(pid), now):
            players[pid] = now
    if players != stored["players"]:
        set_setting(session, key, {**stored, "players": players})
    return players


def record_acted_on(
    session, team_id: int, payload: dict[str, Any], espn_team_id: int, read_at: datetime
) -> None:
    """Move the record to the statuses of a read that was acted on (a check that found nothing
    to card, or a posted lineup card), unless it already holds a newer read."""
    key = f"status_baseline:{team_id}"
    row = session.get(Setting, key, with_for_update=True)
    if row and datetime.fromisoformat(row.value["v"]["at"]) >= read_at:
        return
    set_setting(
        session,
        key,
        {"at": read_at.isoformat(), "players": roster_statuses(payload, espn_team_id)},
    )


def _save_baseline(
    team_id: int, payload: dict[str, Any], espn_team_id: int, read_at: datetime
) -> None:
    with session_scope() as session:
        record_acted_on(session, team_id, payload, espn_team_id, read_at)


def _store_unless_busy(team_id: int, payload: dict[str, Any], read_at: datetime) -> None:
    """Keep the latest snapshot fresh, but never wait on it: a general-lane job (league sync, a
    lineup card) may hold its row across network calls, and its own read is as fresh."""
    try:
        with session_scope() as session:
            session.execute(text("SET LOCAL lock_timeout = '3s'"))
            store_snapshot(session, session.get(Team, team_id), payload, read_at)
    except OperationalError as e:
        log.info("status check left the snapshot to the job holding it: %s", type(e).__name__)


def status_check(slug: str) -> dict[str, Any]:
    """One check: fresh roster read, diff against the statuses already acted on, fast card if
    needed. No database connection is held while ESPN answers (D59)."""
    settings = get_settings()
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, Vault(settings.secret_key), account.name)
        before = _baseline(session, team)
        team_id, espn_team_id, league_id, channel_id, team_name = (
            team.id,
            team.espn_team_id,
            team.league_id,
            team.discord_channel_id,
            team.team_name,
        )
    read_at = datetime.now(UTC)
    with EspnReadClient(
        settings.espn_reads_base,
        settings.season,
        cookies,
        timeout=READ_TIMEOUT,
        total_seconds=READ_BUDGET_SECONDS,
    ) as reads:
        payload = reads.league(league_id)
    changes = changes_since(before, payload, espn_team_id)
    _store_unless_busy(team_id, payload, read_at)
    if not changes:
        _save_baseline(team_id, payload, espn_team_id, read_at)
        return {"changes": 0}
    from front_office.proposals.lineup import propose_lineup

    # A posted card moves the record in its own transaction. If anything before that fails, the
    # record is left as it was, so the next check sees the same change and tries again.
    out = propose_lineup(
        slug,
        scheduled=False,
        post=True,
        review_it=False,
        fast=True,
        trigger=changes,
        payload=payload,
        read_at=read_at,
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
                # One alert per change: a retried check repeats it, a new one (DOUBTFUL, then
                # OUT) gets its own, even when the card stays the same.
                nonce=f"alert-{out['proposal_id']}-{zlib.crc32(names.encode()):x}",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("alert post failed: %r", e)
    # A starter ruled out with no one on the bench for his slot is not a quiet zero: #alerts
    # says so while the free-agent check runs in the kickoff lane (D62).
    for h in out.get("holes_queued") or []:
        if not settings.discord_bot_token:
            break
        from front_office.chat.cards import channel_id_for
        from front_office.chat.surface import post_message

        line = (
            f"⚠️ {team_name}: {h['starter']} {h['to']}; no one on the bench can play "
            f"{h['label']}. Free-agent check running."
        )
        try:
            post_message(
                settings.discord_bot_token,
                channel_id_for("alerts"),
                line,
                role="head_coach",
                nonce=f"hole-{team_id}-{zlib.crc32((h['key'] + h['to']).encode()):x}",
            )
        except Exception as e:  # noqa: BLE001
            log.warning("hole alert post failed: %r", e)
    # A card from a newer read stands ('stale'): it moved the record if it went out, and if it
    # did not, the next check must still see the change, to post it or replace it.
    if out.get("outcome") != "stale":
        _save_baseline(team_id, payload, espn_team_id, read_at)
    return {"changes": changes, **{k: v for k, v in out.items() if k not in ("card", "detail")}}
