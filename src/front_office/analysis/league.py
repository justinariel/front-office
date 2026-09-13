"""The league as competition: every roster's strength, this week's matchup, and ESPN's own odds."""

from __future__ import annotations

import math
from typing import Any

from front_office.espn.snapshot import team_display_name
from front_office.optimizer.lineup import optimize
from front_office.projections.ingest import BENCH, IR, roster_players

MARGIN_SD = 31.0  # points; rough std dev of a weekly head-to-head margin in a PPR league


def team_strength(payload: dict[str, Any], espn_team_id: int) -> dict[str, Any]:
    """Optimal projected points this week and top-9 season projection, from that team's roster."""
    players = roster_players(payload, espn_team_id)
    slots = payload["settings"]["rosterSettings"]["lineupSlotCounts"]
    res = optimize(players, slots)
    season = []
    for e in next(t for t in payload["teams"] if t["id"] == espn_team_id)["roster"]["entries"]:
        p = e["playerPoolEntry"]["player"]
        for r in p.get("stats", []):
            if (
                r.get("statSourceId") == 1
                and r.get("statSplitTypeId") == 0
                and r.get("seasonId") == payload["seasonId"]
            ):
                v = r.get("appliedTotal")
                if isinstance(v, int | float):
                    season.append(float(v))
    season.sort(reverse=True)
    starters = sum(1 for s, c in slots.items() if int(s) not in (BENCH, IR) for _ in range(int(c)))
    return {
        "week_optimal": res.total_projected,
        "week_current": res.current_projected,
        "season_top": round(sum(season[:starters]), 1),
        "bench_depth": round(sum(season[starters : starters + 4]), 1),
    }


def landscape(payload: dict[str, Any], our_team_ids: set[int]) -> dict[str, Any]:
    period = int(payload["status"].get("currentMatchupPeriod") or payload["scoringPeriodId"])
    teams = []
    strength = {}
    for t in payload["teams"]:
        st = team_strength(payload, t["id"])
        strength[t["id"]] = st
        rec = t.get("record", {}).get("overall", {})
        sim = t.get("currentSimulationResults") or {}
        teams.append(
            {
                "team_id": t["id"],
                "name": team_display_name(t),
                "ours": t["id"] in our_team_ids,
                "record": f"{rec.get('wins', 0)}-{rec.get('losses', 0)}-{rec.get('ties', 0)}",
                "points_for": rec.get("pointsFor"),
                "waiver_rank": t.get("waiverRank"),
                "espn_projected_rank": t.get("currentProjectedRank"),
                "espn_playoff_pct": sim.get("playoffPct"),
                "espn_division_win_pct": sim.get("divisionWinPct"),
                **st,
            }
        )
    teams.sort(key=lambda x: -x["season_top"])
    for i, t in enumerate(teams, 1):
        t["power_rank"] = i
    matchups = []
    for m in payload.get("schedule", []):
        if m.get("matchupPeriodId") != period or "away" not in m:
            continue
        h, a = m["home"]["teamId"], m["away"]["teamId"]
        margin = strength[h]["week_optimal"] - strength[a]["week_optimal"]
        p_home = 0.5 * (1 + math.erf(margin / (MARGIN_SD * math.sqrt(2))))
        matchups.append(
            {
                "home": h,
                "away": a,
                "home_proj": strength[h]["week_optimal"],
                "away_proj": strength[a]["week_optimal"],
                "home_win_prob": round(p_home, 2),
                "involves_us": h in our_team_ids or a in our_team_ids,
                "both_ours": h in our_team_ids and a in our_team_ids,
            }
        )
    return {
        "week": period,
        "teams": teams,
        "matchups": matchups,
        "note": (
            "win probabilities are a normal approximation on projected margin (sd 31); "
            "ESPN percentages are ESPN's own simulation"
        ),
    }


def rival_needs(payload: dict[str, Any], our_team_ids: set[int]) -> list[dict[str, Any]]:
    """Where each rival is thin, by position, from season projections: who competes for what."""
    out = []
    for t in payload["teams"]:
        if t["id"] in our_team_ids:
            continue
        by_pos: dict[str, list[float]] = {}
        for p in roster_players(payload, t["id"]):
            season = None
            for e in t["roster"]["entries"]:
                if e["playerId"] == p.player_id:
                    for r in e["playerPoolEntry"]["player"].get("stats", []):
                        if (
                            r.get("statSourceId") == 1
                            and r.get("statSplitTypeId") == 0
                            and r.get("seasonId") == payload["seasonId"]
                        ):
                            season = r.get("appliedTotal")
            by_pos.setdefault(p.position, []).append(float(season or 0))
        weak = sorted(
            (
                (pos, sorted(v, reverse=True)[:2])
                for pos, v in by_pos.items()
                if pos in ("QB", "RB", "WR", "TE")
            ),
            key=lambda x: sum(x[1]),
        )
        out.append(
            {
                "team_id": t["id"],
                "name": team_display_name(t),
                "thinnest": [f"{pos} ({sum(v):.0f})" for pos, v in weak[:2]],
                "waiver_rank": t.get("waiverRank"),
            }
        )
    return out
