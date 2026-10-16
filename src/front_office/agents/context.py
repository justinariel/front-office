"""Build compact, factual context for agents from stored snapshots."""

from __future__ import annotations

from typing import Any

from front_office.espn.snapshot import (
    INJURY_LABELS,
    POSITION_LABELS,
    SLOT_LABELS,
    acquisition,
    roster_slots,
)

PRO_TEAMS = {
    1: "ATL",
    2: "BUF",
    3: "CHI",
    4: "CIN",
    5: "CLE",
    6: "DAL",
    7: "DEN",
    8: "DET",
    9: "GB",
    10: "TEN",
    11: "IND",
    12: "KC",
    13: "LV",
    14: "LAR",
    15: "MIA",
    16: "MIN",
    17: "NE",
    18: "NO",
    19: "NYG",
    20: "NYJ",
    21: "PHI",
    22: "ARI",
    23: "PIT",
    24: "LAC",
    25: "SF",
    26: "SEA",
    27: "TB",
    28: "WSH",
    29: "CAR",
    30: "JAX",
    33: "BAL",
    34: "HOU",
    0: "FA",
}


def _stat(
    rows: list[dict[str, Any]], source: int, split: int, season: int, period: int | None = None
):
    for r in rows:
        if (
            r.get("statSourceId") == source
            and r.get("statSplitTypeId") == split
            and r.get("seasonId") == season
        ):
            if period is None or r.get("scoringPeriodId") == period:
                return r.get("appliedTotal")
    return None


def roster_context(
    payload: dict[str, Any],
    espn_team_id: int,
    session: Any | None = None,
    intel: Any | None = None,
) -> dict[str, Any]:
    season = int(payload["seasonId"])
    period = int(payload["scoringPeriodId"])
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    players = []
    for e in team["roster"]["entries"]:
        p = e["playerPoolEntry"]["player"]
        rows = p.get("stats", [])
        own = p.get("ownership", {}) or {}
        players.append(
            {
                "name": p.get("fullName"),
                "position": POSITION_LABELS.get(
                    p.get("defaultPositionId"), str(p.get("defaultPositionId"))
                ),
                "nfl_team": PRO_TEAMS.get(p.get("proTeamId"), str(p.get("proTeamId"))),
                "slot": SLOT_LABELS.get(e.get("lineupSlotId"), str(e.get("lineupSlotId"))),
                "injury_status": p.get("injuryStatus", "ACTIVE"),
                "injury_label": INJURY_LABELS.get(
                    p.get("injuryStatus", "ACTIVE"), p.get("injuryStatus")
                ),
                "proj_this_week": _r(_stat(rows, 1, 1, season, period)),
                "proj_season": _r(_stat(rows, 1, 0, season)),
                "actual_last_season": _r(_stat(rows, 0, 0, season - 1)),
                "pct_owned": own.get("percentOwned"),
                "pct_started": own.get("percentStarted"),
                "adp": own.get("averageDraftPosition"),
                "eligible_slots": [
                    SLOT_LABELS.get(s, str(s))
                    for s in p.get("eligibleSlots", [])
                    if s not in (20, 21)
                ],
                "lineup_locked": e["playerPoolEntry"].get("lineupLocked"),
                "espn_outlook": (p.get("seasonOutlook") or "")[:600],
            }
        )
    if session is not None:
        from front_office.news.verdicts import UNAVAILABLE, latest_verdicts, ruled_out

        ids = [int(e["playerId"]) for e in team["roster"]["entries"]]
        verdicts = latest_verdicts(session, ids)
        for row, e in zip(players, team["roster"]["entries"], strict=True):
            v = verdicts.get(int(e["playerId"]))
            if v:
                row["research"] = v
                status = e["playerPoolEntry"]["player"].get("injuryStatus")
                if ruled_out(v, status):
                    row["injury_label"] = f"OUT per research: {v.get('reason')}"
                elif (v.get("availability") or "").lower() in UNAVAILABLE:
                    # ESPN activated the player after the check: its tag stands until the next one.
                    row["research"] = {**v, "superseded_by_espn": True}
    if intel is None and session is not None:
        from front_office.analysis.intel import Intel

        intel = Intel.load(session, season, period)
    if intel is not None:
        for row, e in zip(players, team["roster"]["entries"], strict=True):
            row["intel"] = intel.profile(e["playerPoolEntry"]["player"])
    order = {
        "QB": 0,
        "RB": 1,
        "WR": 2,
        "TE": 3,
        "FLEX (RB/WR/TE)": 4,
        "D/ST": 5,
        "K": 6,
        "Bench": 7,
        "IR": 8,
    }
    players.sort(key=lambda r: (order.get(r["slot"], 9), -(r["proj_season"] or 0)))
    acq = acquisition(payload)
    return {
        "season": season,
        "scoring_period": period,
        "league": {
            "name": payload["settings"].get("name"),
            "teams": payload["settings"].get("size"),
            "roster_slots": roster_slots(payload),
            "ppr": 1.0,
            "waivers": {
                "type": acq["type"],
                "faab": acq["uses_faab"],
                "waiver_hours": acq["waiver_hours"],
            },
        },
        "team": {"id": espn_team_id, "name": team.get("name")},
        "roster": players,
    }


def _r(v):
    return round(float(v), 1) if isinstance(v, (int, float)) else None
