import copy
import json
from pathlib import Path

from front_office.news.kickoff import status_changes

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


def _set_status(payload, pid, status, proj=None):
    team = next(t for t in payload["teams"] if t["id"] == 1)
    for e in team["roster"]["entries"]:
        if e["playerId"] == pid:
            e["playerPoolEntry"]["player"]["injuryStatus"] = status


def test_starter_ruled_out_is_detected_once():
    before = copy.deepcopy(FIXTURE)
    after = copy.deepcopy(FIXTURE)
    _set_status(after, 1002, "OUT")  # Runner Two, a starter (slot 2)
    ch = status_changes(before, after, 1)
    assert [(c["name"], c["to"]) for c in ch] == [("Runner Two", "OUT")]
    assert status_changes(after, after, 1) == [], "no repeat once already OUT"


def test_bench_changes_are_ignored():
    before = copy.deepcopy(FIXTURE)
    after = copy.deepcopy(FIXTURE)
    _set_status(before, 1003, "ACTIVE")
    _set_status(after, 1003, "OUT")  # Bench Three is on the bench
    assert status_changes(before, after, 1) == []


def test_research_overlay_marks_out(monkeypatch):
    from front_office.news import verdicts
    from front_office.projections.ingest import RosterPlayer

    players = [
        RosterPlayer(1, "Tagged", "RB", "GB", 20, [2, 20], 0.0, "DAY_TO_DAY", False),
        RosterPlayer(2, "Fine", "RB", "GB", 2, [2, 20], 12.0, "ACTIVE", False),
    ]
    monkeypatch.setattr(
        verdicts,
        "latest_verdicts",
        lambda s, ids, days=7: {1: {"availability": "out", "reason": "exempt list"}},
    )
    changed = verdicts.apply_to_players(None, players)
    assert [c["player"] for c in changed] == ["Tagged"] and players[0].injury_status == "OUT"
    assert players[1].injury_status == "ACTIVE"
