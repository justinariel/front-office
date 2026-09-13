import copy
import json
from pathlib import Path

from front_office.projections.ingest import roster_players
from front_office.reports.review import actual_points, hindsight_optimal, lineup_points

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


def _with_actuals(payload, points):
    p = copy.deepcopy(payload)
    team = next(t for t in p["teams"] if t["id"] == 1)
    for e in team["roster"]["entries"]:
        pid = e["playerId"]
        e["playerPoolEntry"]["player"].setdefault("stats", []).append(
            {
                "statSourceId": 0,
                "statSplitTypeId": 1,
                "scoringPeriodId": 2,
                "seasonId": 2026,
                "appliedTotal": points.get(pid, 0.0),
            }
        )
    return p


def test_actual_started_and_hindsight():
    payload = _with_actuals(FIXTURE, {1001: 20.0, 1002: 5.0, 1003: 15.0})
    actual = actual_points(payload, 1, 2)
    assert actual == {1001: 20.0, 1002: 5.0, 1003: 15.0}
    players = roster_players(payload, 1)
    assert lineup_points(players, actual) == 25.0  # QB1 + RB2 started; Bench Three sat
    best = hindsight_optimal(
        players, actual, FIXTURE["settings"]["rosterSettings"]["lineupSlotCounts"]
    )
    assert best == 40.0, "hindsight puts the 15-point bench player in the flex"
