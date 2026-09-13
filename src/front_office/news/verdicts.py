"""Latest research verdict per player, so roster views and the optimizer see the real world."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from front_office.db.models import NewsItem

UNAVAILABLE = {"out", "suspended", "exempt"}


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
                    "as_of": r.fetched_at.isoformat(),
                    "summary": (r.body or "")[:300],
                }
    return out


def apply_to_players(session: Session, players: list[Any]) -> list[dict[str, Any]]:
    """Mark players the research says are unavailable as OUT so the optimizer benches them."""
    verdicts = latest_verdicts(session, [p.player_id for p in players])
    changed = []
    for p in players:
        v = verdicts.get(p.player_id)
        if (
            v
            and (v.get("availability") or "").lower() in UNAVAILABLE
            and p.injury_status == "ACTIVE"
            or (
                v
                and (v.get("availability") or "").lower() in UNAVAILABLE
                and p.injury_status == "DAY_TO_DAY"
            )
        ):
            p.injury_status = "OUT"
            changed.append({"player": p.name, "reason": v.get("reason")})
    return changed
