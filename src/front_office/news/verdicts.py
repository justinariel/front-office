"""Latest research verdict per player, so roster views and the optimizer see the real world."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from front_office.db.models import NewsItem

UNAVAILABLE = {"out", "suspended", "exempt"}
# ESPN's injury tags from playing to not: a lower rank is closer to playing.
STATUS_RANK = {
    "ACTIVE": 0,
    "PROBABLE": 0,
    "DAY_TO_DAY": 1,
    "QUESTIONABLE": 1,
    "DOUBTFUL": 2,
    "OUT": 3,
    "INJURY_RESERVE": 4,
    "IR": 4,
    "SUSPENSION": 4,
}


def latest_verdicts(
    session: Session, player_ids: list[int], days: int = 7
) -> dict[int, dict[str, Any]]:
    since = datetime.now(UTC) - timedelta(days=days)
    out: dict[int, dict[str, Any]] = {}
    rows = session.execute(
        select(NewsItem)
        .where(NewsItem.source == "web_research", NewsItem.fetched_at >= since)
        .order_by(NewsItem.fetched_at.desc())
    ).scalars()
    wanted = set(player_ids)
    for r in rows:
        meta = dict((r.triage or {}).get("meta") or {})
        if not meta.get("availability"):
            m = re.match(r"Research: .+? is (\w+) \((.+)\)$", r.headline or "")
            if m:
                meta["availability"], meta["reason"] = m.group(1), m.group(2)
        for pid in r.player_ids or []:
            pid = int(pid)
            if pid in wanted and pid not in out:
                out[pid] = {
                    "availability": meta.get("availability"),
                    "reason": meta.get("reason"),
                    "expected_return": meta.get("expected_return"),
                    "espn_status": meta.get("espn_status"),
                    "as_of": r.fetched_at.isoformat(),
                    "summary": (r.body or "")[:300],
                }
    return out


def espn_cleared_since(verdict: dict[str, Any], status: str | None) -> bool:
    """ESPN has moved the player toward playing since the web check that ruled them out: its
    tag is newer than the verdict. Unknown for checks stored before the tag was recorded."""
    then = STATUS_RANK.get((verdict.get("espn_status") or "").upper())
    now = STATUS_RANK.get((status or "").upper())
    return then is not None and now is not None and now < then


def ruled_out(verdict: dict[str, Any] | None, status: str | None) -> bool:
    """The research still has the player unavailable: out, suspended or exempt, and ESPN has not
    moved them toward playing since the check. The lineup and the staff's roster view share it."""
    return (
        bool(verdict)
        and (verdict.get("availability") or "").lower() in UNAVAILABLE
        and not espn_cleared_since(verdict, status)
    )


def as_seen_by_staff(verdict: dict[str, Any] | None, status: str | None) -> dict[str, Any] | None:
    """A verdict as the GM and the Personnel Director read it: one that ESPN has overtaken since
    the check (ruled out then, activated now) is marked superseded_by_espn."""
    if verdict and (verdict.get("availability") or "").lower() in UNAVAILABLE:
        if not ruled_out(verdict, status):
            return {**verdict, "superseded_by_espn": True}
    return verdict


def apply_to_players(session: Session, players: list[Any]) -> list[dict[str, Any]]:
    """Mark players the research says are unavailable as OUT so the optimizer benches them.

    This is for ESPN running behind the news (a suspension or exempt list ESPN still tags as
    active), so it gives way when ESPN's tag has improved since the check: a player ruled out
    on Wednesday and activated on Friday plays (D58). The daily sweep checks them again."""
    verdicts = latest_verdicts(session, [p.player_id for p in players])
    changed = []
    for p in players:
        v = verdicts.get(p.player_id)
        if p.injury_status not in ("ACTIVE", "DAY_TO_DAY") or not ruled_out(v, p.injury_status):
            continue
        # The zero-slot check says where the OUT came from, and what ESPN says instead (D62).
        p.research_out = {
            "reason": v.get("reason"),
            "as_of": v.get("as_of"),
            "espn_status": p.injury_status,
        }
        p.injury_status = "OUT"
        changed.append({"player": p.name, "reason": v.get("reason")})
    return changed
