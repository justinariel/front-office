"""Live scoring during games: running score, projected finals, and per-player points."""

from __future__ import annotations

from typing import Any

from front_office.espn.snapshot import SLOT_LABELS, team_display_name

LIVE_VIEWS = ("mMatchupScore", "mScoreboard", "mTeam")


def _side_players(side: dict[str, Any], period: int) -> list[dict[str, Any]]:
    out = []
    roster = side.get("rosterForCurrentScoringPeriod") or {}
    for e in roster.get("entries", []):
        p = e["playerPoolEntry"]["player"]
        actual = proj = None
        for r in p.get("stats", []):
            if r.get("scoringPeriodId") != period:
                continue
            if r.get("statSourceId") == 0:
                actual = r.get("appliedTotal")
            elif r.get("statSourceId") == 1:
                proj = r.get("appliedTotal")
        slot = int(e.get("lineupSlotId", -1))
        out.append(
            {
                "name": p.get("fullName"),
                "slot": SLOT_LABELS.get(slot, str(slot)),
                "starter": slot not in (20, 21),
                "points": round(actual, 1) if isinstance(actual, int | float) else 0.0,
                "projected": round(proj, 1) if isinstance(proj, int | float) else None,
            }
        )
    out.sort(key=lambda r: (not r["starter"], -(r["points"] or 0)))
    return out


def live_matchup(payload: dict[str, Any], espn_team_id: int) -> dict[str, Any] | None:
    period = int(payload.get("scoringPeriodId") or 0)
    names = {t["id"]: team_display_name(t) for t in payload.get("teams", [])}
    for m in payload.get("schedule", []):
        if m.get("matchupPeriodId") != period or "away" not in m:
            continue
        h, a = m["home"], m["away"]
        if espn_team_id not in (h["teamId"], a["teamId"]):
            continue
        us, them = (h, a) if h["teamId"] == espn_team_id else (a, h)
        return {
            "week": period,
            "us": {
                "team": names.get(us["teamId"]),
                "points": round(us.get("totalPointsLive") or us.get("totalPoints") or 0, 2),
                "projected_final": round(us.get("totalProjectedPointsLive") or 0, 2),
            },
            "them": {
                "team": names.get(them["teamId"]),
                "points": round(them.get("totalPointsLive") or them.get("totalPoints") or 0, 2),
                "projected_final": round(them.get("totalProjectedPointsLive") or 0, 2),
            },
            "winner": m.get("winner"),
            "our_players": _side_players(us, period),
            "their_starters": [p for p in _side_players(them, period) if p["starter"]],
        }
    return None
