"""Persist league snapshots and account health."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from front_office.db.models import EspnAccount, LeagueSnapshot, Team
from front_office.espn.snapshot import content_hash, roster_hash, settings_hash

log = logging.getLogger(__name__)


def latest_snapshot(session: Session, team_id: int) -> LeagueSnapshot | None:
    return session.execute(
        select(LeagueSnapshot)
        .where(LeagueSnapshot.team_id == team_id)
        .order_by(LeagueSnapshot.taken_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def store_snapshot(
    session: Session, team: Team, payload: dict[str, Any], read_at: datetime | None = None
) -> tuple[LeagueSnapshot, bool]:
    """Insert a new snapshot unless the payload is byte-identical to the latest one.

    `read_at`, when the caller knows it, is when the ESPN read began, and becomes the
    snapshot's time: a slow read stored late must not pass for newer than a read that began
    after it (D59). Without it the row takes the database's clock at the store."""
    chash = content_hash(payload)
    rhash = roster_hash(payload)
    last = latest_snapshot(session, team.id)
    if last and read_at is not None and last.taken_at > read_at:
        if last.content_hash == chash or last.roster_hash == rhash:
            return last, False  # the latest row is from a newer read: keep its payload
    elif last and (last.content_hash == chash or last.roster_hash == rhash):
        # Nothing a decision depends on changed: refresh the payload in place, keep one row.
        last.payload = payload
        last.content_hash = chash
        last.last_seen_at = datetime.now(UTC)
        if read_at is not None:  # the row now holds this read; it only moves forward (above)
            last.taken_at = read_at
        session.flush()
        return last, False
    snap = LeagueSnapshot(
        team_id=team.id,
        season=int(payload.get("seasonId") or 0),
        scoring_period=int(payload.get("scoringPeriodId") or 0),
        payload=payload,
        content_hash=chash,
        settings_hash=settings_hash(payload),
        roster_hash=rhash,
        last_seen_at=datetime.now(UTC),
        **({"taken_at": read_at} if read_at is not None else {}),
    )
    session.add(snap)
    session.flush()
    return snap, True


def mark_account(
    session: Session, account: EspnAccount, ok: bool, error: str | None = None
) -> None:
    now = datetime.now(UTC)
    if ok:
        account.last_ok_at = now
        account.last_error = None
    else:
        account.last_error = f"{now.isoformat()}: {error}"
    session.flush()
