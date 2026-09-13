"""Scout triage job: batch in-scope items, record verdicts, and tell the GM what to do with them."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from front_office.agents.scout import triage
from front_office.db.models import LeagueSnapshot, NewsItem, Player, Team
from front_office.db.session import session_scope
from front_office.espn.snapshot import SLOT_LABELS
from front_office.jobs.queue import NORMAL, URGENT, enqueue

log = logging.getLogger(__name__)

BATCH = 12


def _roster_context(session) -> dict[int, dict[str, Any]]:
    """player_id -> {name, position, teams: [{slug, slot, projection}]} from latest snapshots."""
    out: dict[int, dict[str, Any]] = {}
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not snap:
            continue
        t = next((t for t in snap.payload["teams"] if t["id"] == team.espn_team_id), None)
        for e in (t or {}).get("roster", {}).get("entries", []):
            p = e["playerPoolEntry"]["player"]
            entry = out.setdefault(
                int(e["playerId"]),
                {"name": p.get("fullName"), "position": p.get("defaultPositionId"), "teams": []},
            )
            entry["teams"].append(
                {
                    "team": team.team_name,
                    "slot": SLOT_LABELS.get(e["lineupSlotId"], e["lineupSlotId"]),
                    "status": p.get("injuryStatus"),
                }
            )
    return out


def run_triage(news_ids: list[int]) -> dict[str, Any]:
    with session_scope() as session:
        rows = session.execute(select(NewsItem).where(NewsItem.id.in_(news_ids))).scalars().all()
        rows = [r for r in rows if not (r.triage or {}).get("verdict")]
        if not rows:
            return {"triaged": 0}
        roster = _roster_context(session)
        players = {
            p.espn_id: p
            for p in session.execute(
                select(Player).where(
                    Player.espn_id.in_([pid for r in rows for pid in (r.player_ids or [])])
                )
            ).scalars()
        }
        payload = []
        for r in rows:
            pl = []
            for pid in r.player_ids or []:
                info = roster.get(int(pid))
                p = players.get(int(pid))
                pl.append(
                    {
                        "name": (info or {}).get("name") or (p.name if p else str(pid)),
                        "nfl_team": p.nfl_team if p else None,
                        "depth_chart": f"{p.depth_chart_position}{p.depth_chart_order}"
                        if p and p.depth_chart_position
                        else None,
                        "on_our_teams": (info or {}).get("teams", []),
                    }
                )
            payload.append(
                {
                    "news_id": r.id,
                    "source": r.source,
                    "published": r.published_at.isoformat() if r.published_at else None,
                    "headline": r.headline,
                    "body": (r.body or "")[:600],
                    "players": pl,
                    "scope": (r.triage or {}).get("scope"),
                }
            )
        by_id = {r.id: r for r in rows}
        team_ids_for = {
            r.id: set((r.triage or {}).get("scope", {}).get("team_ids", [])) for r in rows
        }

    notify: dict[int, list[int]] = {}  # team_id -> news ids worth the GM's attention
    triaged = 0
    for i in range(0, len(payload), BATCH):
        batch = payload[i : i + BATCH]
        result, report_id = triage(batch)
        with session_scope() as session:
            for v in result.items:
                row = session.get(NewsItem, v.news_id)
                if not row:
                    continue
                row.triage = {
                    **(row.triage or {}),
                    "verdict": v.model_dump(),
                    "report_id": report_id,
                    "triaged_at": datetime.now(UTC).isoformat(),
                }
                triaged += 1
                if v.severity in ("medium", "high") or v.action_needed:
                    for tid in team_ids_for.get(v.news_id, set()) or [0]:
                        notify.setdefault(tid, []).append(v.news_id)
    with session_scope() as session:
        for tid, ids in notify.items():
            key = f"gm_notes:{tid}:{min(ids)}-{max(ids)}"
            enqueue(
                session,
                "gm_notes",
                {"team_id": tid, "news_ids": ids},
                idempotency_key=key,
                priority=URGENT if any(by_id[i].source == "espn_player" for i in ids) else NORMAL,
            )
    return {"triaged": triaged, "notify": {k: len(v) for k, v in notify.items()}}
