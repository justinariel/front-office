"""Turn an ESPN league payload into hashes and a human-checkable summary (AT-24)."""

from __future__ import annotations

import difflib
import hashlib
import json
from typing import Any

SLOT_LABELS: dict[int, str] = {
    0: "QB",
    1: "TQB",
    2: "RB",
    3: "RB/WR",
    4: "WR",
    5: "WR/TE",
    6: "TE",
    7: "OP (superflex)",
    8: "DT",
    9: "DE",
    10: "LB",
    11: "DL",
    12: "CB",
    13: "S",
    14: "DB",
    15: "DP",
    16: "D/ST",
    17: "K",
    18: "P",
    19: "HC",
    20: "Bench",
    21: "IR",
    22: "Unknown-22",
    23: "FLEX (RB/WR/TE)",
    24: "ER",
    25: "Rookie",
}
POSITION_LABELS: dict[int, str] = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 16: "D/ST"}
STAT_LABELS: dict[int, str] = {
    3: "Passing yards",
    4: "Passing TD",
    19: "2-pt pass",
    20: "Interception thrown",
    24: "Rushing yards",
    25: "Rushing TD",
    26: "2-pt rush",
    42: "Receiving yards",
    43: "Receiving TD",
    44: "2-pt reception",
    53: "Reception",
    72: "Fumble lost",
    74: "FG 50+",
    77: "FG 40-49",
    80: "FG 0-39",
    85: "FG missed",
    86: "XP made",
    88: "XP missed",
    89: "D/ST 0 points allowed",
    95: "D/ST interception",
    96: "D/ST fumble recovery",
    97: "D/ST blocked kick",
    98: "D/ST safety",
    99: "D/ST sack",
    101: "Kick return TD",
    102: "Punt return TD",
    103: "Fumble return TD",
    104: "INT return TD",
}
INJURY_LABELS = {
    "ACTIVE": "",
    "QUESTIONABLE": "Q",
    "DOUBTFUL": "D",
    "OUT": "OUT",
    "INJURY_RESERVE": "IR",
    "SUSPENSION": "SUSP",
}


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def content_hash(payload: dict[str, Any]) -> str:
    return sha256(canonical(payload))


def settings_hash(payload: dict[str, Any]) -> str:
    """Hash of the parts of settings that change what a projection or lineup means."""
    s = payload.get("settings", {})
    subset = {
        "scoringSettings": s.get("scoringSettings"),
        "rosterSettings": s.get("rosterSettings"),
        "acquisitionSettings": s.get("acquisitionSettings"),
    }
    return sha256(canonical(subset))


def roster_hash(payload: dict[str, Any], espn_team_id: int | None = None) -> str:
    """Hash of what decisions depend on: every roster's players, slots, status and locks, plus
    scoring period and settings. Ownership and projection drift do not change it."""
    teams = payload.get("teams", [])
    if espn_team_id is not None:
        teams = [t for t in teams if t.get("id") == espn_team_id] or teams
    rows = []
    for t in teams:
        for e in t.get("roster", {}).get("entries", []):
            pe = e.get("playerPoolEntry", {})
            rows.append(
                (
                    t.get("id"),
                    e.get("playerId"),
                    e.get("lineupSlotId"),
                    (pe.get("player") or {}).get("injuryStatus"),
                    pe.get("lineupLocked"),
                    pe.get("rosterLocked"),
                )
            )
    rows.sort(key=lambda r: (r[0] or 0, r[1] or 0))
    subset = {
        "period": payload.get("scoringPeriodId"),
        "settings": settings_hash(payload),
        "rows": rows,
    }
    return sha256(canonical(subset))


def team_display_name(team: dict[str, Any]) -> str:
    name = team.get("name")
    if name:
        return str(name).strip()
    return f"{team.get('location', '').strip()} {team.get('nickname', '').strip()}".strip()


def find_team(payload: dict[str, Any], team_name: str) -> dict[str, Any] | None:
    teams = payload.get("teams", [])
    wanted = team_name.strip().lower()
    for t in teams:
        if team_display_name(t).lower() == wanted or str(t.get("abbrev", "")).lower() == wanted:
            return t
    names = {team_display_name(t): t for t in teams}
    close = difflib.get_close_matches(team_name, list(names), n=1, cutoff=0.6)
    return names[close[0]] if close else None


def roster_slots(payload: dict[str, Any]) -> dict[str, int]:
    counts = payload.get("settings", {}).get("rosterSettings", {}).get("lineupSlotCounts", {})
    out: dict[str, int] = {}
    for slot_id, count in counts.items():
        if int(count) > 0:
            out[SLOT_LABELS.get(int(slot_id), f"slot-{slot_id}")] = int(count)
    return out


def scoring_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items = payload.get("settings", {}).get("scoringSettings", {}).get("scoringItems", [])
    rows = []
    for it in items:
        sid = int(it.get("statId"))
        rows.append(
            {
                "stat_id": sid,
                "label": STAT_LABELS.get(sid, f"stat-{sid}"),
                "points": it.get("points"),
            }
        )
    rows.sort(key=lambda r: (r["label"].startswith("stat-"), r["stat_id"]))
    return rows


def acquisition(payload: dict[str, Any]) -> dict[str, Any]:
    a = payload.get("settings", {}).get("acquisitionSettings", {})
    return {
        "type": a.get("acquisitionType"),
        "uses_faab": bool(a.get("isUsingAcquisitionBudget")),
        "budget": a.get("acquisitionBudget"),
        "minimum_bid": a.get("minimumBid"),
        "waiver_hours": a.get("waiverHours"),
        "waiver_process_days": a.get("waiverProcessDays"),
    }


def roster_rows(team: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for e in team.get("roster", {}).get("entries", []):
        p = e.get("playerPoolEntry", {}).get("player", {})
        rows.append(
            {
                "slot": SLOT_LABELS.get(int(e.get("lineupSlotId", -1)), str(e.get("lineupSlotId"))),
                "slot_id": e.get("lineupSlotId"),
                "player_id": p.get("id", e.get("playerId")),
                "name": p.get("fullName"),
                "position": POSITION_LABELS.get(
                    p.get("defaultPositionId"), str(p.get("defaultPositionId"))
                ),
                "pro_team_id": p.get("proTeamId"),
                "injury": INJURY_LABELS.get(p.get("injuryStatus", "ACTIVE"), p.get("injuryStatus")),
            }
        )
    rows.sort(key=lambda r: (r["slot"] in ("Bench", "IR"), r["slot"] == "IR", r["slot_id"] or 0))
    return rows


def summarize(payload: dict[str, Any], team_name: str | None = None) -> dict[str, Any]:
    s = payload.get("settings", {})
    status = payload.get("status", {})
    out: dict[str, Any] = {
        "league_id": payload.get("id"),
        "league_name": s.get("name"),
        "season": payload.get("seasonId"),
        "team_count": s.get("size", len(payload.get("teams", []))),
        "scoring_period": payload.get("scoringPeriodId"),
        "matchup_period": status.get("currentMatchupPeriod"),
        "roster_slots": roster_slots(payload),
        "scoring": scoring_items(payload),
        "acquisition": acquisition(payload),
        "settings_hash": settings_hash(payload),
        "content_hash": content_hash(payload),
        "teams": [
            {"id": t.get("id"), "name": team_display_name(t)} for t in payload.get("teams", [])
        ],
        "my_team": None,
    }
    if team_name:
        t = find_team(payload, team_name)
        if t:
            rec = t.get("record", {}).get("overall", {})
            out["my_team"] = {
                "id": t.get("id"),
                "name": team_display_name(t),
                "record": f"{rec.get('wins', 0)}-{rec.get('losses', 0)}-{rec.get('ties', 0)}",
                "roster": roster_rows(t),
            }
    return out


def ppr_value(summary: dict[str, Any]) -> float | None:
    for row in summary.get("scoring", []):
        if row["stat_id"] == 53:
            return float(row["points"])
    return None
