"""A Mambas-like week-7 payload: Sam LaPorta (DET, on bye) is the only TE on the roster (D62).

Synthetic, not recorded ESPN. ESPN publishes no week projection for a player whose NFL team is on
bye, so LaPorta's projected stat row for scoring period 7 is simply absent. The free-agent pool is
plausible for an 8-team league in week 7, most owned first per position (ESPN's sort).
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any

SEASON, WEEK = 2026, 7
SLOTS = {"0": 1, "2": 2, "4": 2, "6": 1, "23": 1, "16": 1, "17": 1, "20": 7, "21": 1}
POS = {"QB": 1, "RB": 2, "WR": 3, "TE": 4, "K": 5, "D/ST": 16}
ELIG = {
    "QB": [0, 7, 20, 21],
    "RB": [2, 3, 23, 7, 20, 21],
    "WR": [3, 4, 5, 23, 7, 20, 21],
    "TE": [5, 6, 23, 7, 20, 21],
    "K": [17, 20, 21],
    "D/ST": [16, 20, 21],
}
TEAM = {
    "BAL": 33,
    "NYJ": 20,
    "LAR": 14,
    "MIN": 16,
    "DET": 8,
    "HOU": 34,
    "JAX": 30,
    "CAR": 29,
    "TEN": 10,
    "TB": 27,
    "DEN": 7,
    "SF": 25,
    "KC": 12,
    "LV": 13,
    "ATL": 1,
    "CHI": 3,
    "SEA": 26,
    "NO": 18,
    "GB": 9,
    "CLE": 5,
    "IND": 11,
    "PIT": 23,
    "CIN": 4,
    "MIA": 15,
}
LAPORTA, SPEARS, LITTLE, TEXANS = 6, 12, 9, 8
HENRY_TE, KMET = 602, 601


def stats(week: float | None, season: float | None) -> list[dict]:
    rows = []
    if week is not None:
        rows.append(
            {
                "statSourceId": 1,
                "statSplitTypeId": 1,
                "seasonId": SEASON,
                "scoringPeriodId": WEEK,
                "appliedTotal": week,
            }
        )
    if season is not None:
        rows.append(
            {
                "statSourceId": 1,
                "statSplitTypeId": 0,
                "seasonId": SEASON,
                "scoringPeriodId": 0,
                "appliedTotal": season,
            }
        )
    return rows


def player(pid, name, pos, nfl, week, season, owned=99.0, status="ACTIVE") -> dict:
    return {
        "id": pid,
        "fullName": name,
        "defaultPositionId": POS[pos],
        "proTeamId": TEAM[nfl],
        "injuryStatus": status,
        "eligibleSlots": ELIG[pos],
        "ownership": {"percentOwned": owned},
        "stats": stats(week, season),
    }


ROSTER = [
    # pid, name, pos, nfl, slot, week, season, owned
    (1, "Lamar Jackson", "QB", "BAL", 0, 22.4, 331.5, 99.9),
    (2, "Derrick Henry", "RB", "BAL", 2, 17.1, 277.8, 99.9),
    (3, "Breece Hall", "RB", "NYJ", 2, 15.9, 274.6, 99.8),
    (4, "Puka Nacua", "WR", "LAR", 4, 19.8, 353.7, 99.9),
    (5, "Justin Jefferson", "WR", "MIN", 4, 17.2, 293.9, 99.9),
    (6, "Sam LaPorta", "TE", "DET", 6, None, 189.3, 97.0),  # DET on bye in week 7
    (7, "Davante Adams", "WR", "LAR", 23, 13.8, 210.0, 98.0),
    (8, "Texans D/ST", "D/ST", "HOU", 16, 6.1, 110.0, 80.0),
    (9, "Cam Little", "K", "JAX", 17, 8.3, 146.9, 85.0),
    (10, "Rico Dowdle", "RB", "CAR", 20, 12.5, 188.0, 75.0),
    (11, "Tony Pollard", "RB", "TEN", 20, 10.2, 176.0, 70.0),
    (12, "Tyjae Spears", "RB", "TEN", 20, 6.1, 150.0, 41.0),
    (13, "Rachaad White", "RB", "TB", 20, 9.0, 164.0, 64.0),
    (14, "Jonathon Brooks", "RB", "CAR", 20, 7.4, 179.3, 84.3),
    (15, "Jaylen Waddle", "WR", "DEN", 20, 11.9, 213.5, 92.0),
    (16, "Makai Lemon", "WR", "SF", 20, 8.8, 155.2, 48.0),
]


def payload() -> dict:
    entries = []
    for pid, name, pos, nfl, slot, wk, ssn, owned in ROSTER:
        entries.append(
            {
                "playerId": pid,
                "lineupSlotId": slot,
                "playerPoolEntry": {
                    "player": player(pid, name, pos, nfl, wk, ssn, owned),
                    "lineupLocked": False,
                    "rosterLocked": False,
                },
            }
        )
    return {
        "id": 1,
        "seasonId": SEASON,
        "scoringPeriodId": WEEK,
        "status": {"currentMatchupPeriod": WEEK, "isActive": True, "latestScoringPeriod": WEEK},
        "settings": {
            "name": "League",
            "size": 8,
            "rosterSettings": {"lineupSlotCounts": dict(SLOTS)},
            "scoringSettings": {"scoringItems": []},
            "acquisitionSettings": {
                "acquisitionType": "WAIVERS_TRADITIONAL",
                "isUsingAcquisitionBudget": False,
                "waiverHours": 24,
            },
        },
        "teams": [
            {
                "id": 1,
                "abbrev": "MAM",
                "name": "The Mambas",
                "record": {"overall": {"wins": 4, "losses": 2, "ties": 0}},
                "roster": {"entries": entries},
            },
            {
                "id": 2,
                "abbrev": "RIV",
                "name": "Rivals",
                "record": {"overall": {"wins": 2, "losses": 4, "ties": 0}},
                "roster": {"entries": []},
            },
        ],
        "schedule": [],
    }


def entry(p: dict, pid: int) -> dict:
    """Our roster entry for player `pid` (to change his slot, tag or locks in a test)."""
    team = next(t for t in p["teams"] if t["id"] == 1)
    return next(e for e in team["roster"]["entries"] if e["playerId"] == pid)


def on_bye(p: dict, pid: int) -> None:
    """ESPN publishes no week projection for a player whose team is on bye."""
    q = entry(p, pid)["playerPoolEntry"]["player"]
    q["stats"] = [r for r in q["stats"] if r["statSplitTypeId"] != 1]


def fa(pid, name, pos, nfl, week, season, owned, status="FREEAGENT", tag="ACTIVE") -> dict:
    return {"status": status, "player": player(pid, name, pos, nfl, week, season, owned, tag)}


POOL = {
    0: [fa(101, "Backup QB", "QB", "CHI", 15.0, 240.0, 40.0)],
    2: [  # two are behind our own Henry (BAL) and Hall (NYJ): handcuffs
        fa(201, "Justice Hill", "RB", "BAL", 4.0, 70.0, 30.0),
        fa(202, "Keaton Mitchell", "RB", "BAL", 2.5, 55.0, 12.0),
        fa(203, "Braelon Allen", "RB", "NYJ", 5.1, 95.0, 35.0),
        fa(204, "Isaiah Davis", "RB", "NYJ", 2.0, 40.0, 8.0),
        fa(205, "Jaylen Wright", "RB", "MIA", 8.5, 175.0, 45.0),
        fa(206, "Tyler Allgeier", "RB", "ATL", 8.0, 172.0, 44.0),
    ],
    4: [
        fa(401, "Rashod Bateman", "WR", "BAL", 9.5, 178.0, 40.0),
        fa(402, "Romeo Doubs", "WR", "GB", 9.1, 176.0, 38.0),
        fa(403, "Demario Douglas", "WR", "CLE", 8.6, 174.0, 30.0),
        fa(404, "Josh Downs", "WR", "IND", 10.0, 185.0, 52.0),
    ],
    6: [  # any of them beats a zero this week
        fa(601, "Cole Kmet", "TE", "CHI", 7.9, 118.0, 33.0),
        fa(602, "Hunter Henry", "TE", "SEA", 8.4, 126.0, 41.0),
        fa(603, "Pat Freiermuth", "TE", "PIT", 7.2, 112.0, 29.0),
        fa(604, "Cade Otton", "TE", "TB", 6.8, 105.0, 22.0, status="WAIVERS"),
    ],
    16: [
        fa(1601, "Steelers D/ST", "D/ST", "PIT", 9.4, 115.0, 50.0),
        fa(1602, "Bears D/ST", "D/ST", "CHI", 8.9, 104.0, 30.0),
    ],
    17: [fa(1701, "Spare K", "K", "CIN", 8.0, 130.0, 20.0)],
}


def pool(slot_ids: list[int] | None = None, source: dict | None = None) -> list[dict]:
    """ESPN's free-agent read: the FLEX filter (23) returns every RB, WR and TE."""
    source = POOL if source is None else source
    wanted: list[int] = []
    for s in slot_ids or list(source):
        wanted += [2, 4, 6] if s == 23 else [s]
    out = [e for s in dict.fromkeys(wanted) for e in source.get(s, [])]
    return sorted(out, key=lambda e: -e["player"]["ownership"]["percentOwned"])


def kickoffs(at: datetime, skip: tuple[str, ...] = ("DET",)) -> dict[str, datetime]:
    """Every team in the fixture kicks off at `at`, but DET, which is on bye."""
    return {t: at for t in TEAM if t not in skip}


class Reads:
    """ESPN reads for the fixture, counted. `league_payload` and `source` may be swapped."""

    league_payload: dict[str, Any] | None = None
    source: dict | None = None
    league_reads = 0
    pool_reads = 0
    entry_reads = 0

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    @classmethod
    def reset(cls, league_payload: dict | None = None, source: dict | None = None) -> None:
        cls.league_payload = league_payload
        cls.source = copy.deepcopy(POOL) if source is None else source
        cls.league_reads = cls.pool_reads = cls.entry_reads = 0

    def league(self, league_id, views=None, **kw):
        Reads.league_reads += 1
        return copy.deepcopy(Reads.league_payload or payload())

    def free_agents(self, league_id, period, slot_ids=None, limit=40):
        Reads.pool_reads += 1
        return copy.deepcopy(pool(slot_ids, Reads.source)[:limit])

    def player_entries(self, league_id, period, player_ids):
        Reads.entry_reads += 1
        league = Reads.league_payload or payload()
        ours = {
            e["playerId"]: (t["id"], e) for t in league["teams"] for e in t["roster"]["entries"]
        }
        known = {e["player"]["id"]: e for e in pool(None, Reads.source)}
        out = []
        for pid in player_ids:
            if pid in ours:
                team_id, e = ours[pid]
                out.append(
                    {
                        "status": "ONTEAM",
                        "onTeamId": team_id,
                        "player": copy.deepcopy(e["playerPoolEntry"]["player"]),
                    }
                )
            elif pid in known:
                out.append(copy.deepcopy(known[pid]))
        return out
