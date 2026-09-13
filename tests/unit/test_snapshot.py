import copy
import json
from pathlib import Path

from front_office.espn.snapshot import (
    find_team,
    ppr_value,
    roster_slots,
    settings_hash,
    summarize,
)

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


def test_settings_hash_is_stable_and_sensitive():
    h1 = settings_hash(FIXTURE)
    assert h1 == settings_hash(copy.deepcopy(FIXTURE))
    changed = copy.deepcopy(FIXTURE)
    changed["settings"]["scoringSettings"]["scoringItems"][7]["points"] = 0.5
    assert settings_hash(changed) != h1
    reordered = copy.deepcopy(FIXTURE)
    reordered["teams"].reverse()
    assert settings_hash(reordered) == h1, "roster changes must not change the settings hash"


def test_roster_slots_are_labeled():
    slots = roster_slots(FIXTURE)
    assert slots["QB"] == 1 and slots["RB"] == 2 and slots["FLEX (RB/WR/TE)"] == 1
    assert slots["Bench"] == 6 and slots["IR"] == 1


def test_find_team_exact_fuzzy_and_legacy_names():
    assert find_team(FIXTURE, "Justin's Juggernauts")["id"] == 1
    assert find_team(FIXTURE, "justins juggernauts")["id"] == 1
    assert find_team(FIXTURE, "River City Rivals")["id"] == 2
    assert find_team(FIXTURE, "Nobody's Team") is None


def test_summary_contents():
    s = summarize(FIXTURE, "Justin's Juggernauts")
    assert s["league_name"] == "Test League of Record"
    assert ppr_value(s) == 1.0
    assert s["acquisition"]["uses_faab"] and s["acquisition"]["budget"] == 100
    assert s["my_team"]["record"] == "1-0-0"
    names = [r["name"] for r in s["my_team"]["roster"]]
    assert names[-1] == "Bench Three", "bench sorts after starters"
    assert any(r["label"] == "stat-999" for r in s["scoring"]), "unknown stats kept raw"


def test_roster_hash_ignores_ownership_and_projection_drift():
    from front_office.espn.snapshot import roster_hash

    base = roster_hash(FIXTURE)
    drifted = copy.deepcopy(FIXTURE)
    entry = drifted["teams"][0]["roster"]["entries"][0]["playerPoolEntry"]["player"]
    entry["ownership"] = {"percentOwned": 1.0}
    entry["stats"] = [
        {"statSourceId": 1, "statSplitTypeId": 1, "scoringPeriodId": 2, "appliedTotal": 99}
    ]
    assert roster_hash(drifted) == base
    moved = copy.deepcopy(FIXTURE)
    moved["teams"][0]["roster"]["entries"][0]["lineupSlotId"] = 20
    assert roster_hash(moved) != base
    hurt = copy.deepcopy(FIXTURE)
    hurt["teams"][0]["roster"]["entries"][0]["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    assert roster_hash(hurt) != base
