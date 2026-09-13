import json
from pathlib import Path

from front_office.analysis.league import landscape, team_strength
from front_office.analysis.upgrades import clears_waivers_likelihood

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


def test_team_strength_and_landscape_shape():
    st = team_strength(FIXTURE, 1)
    assert st["week_optimal"] >= st["week_current"] >= 0
    L = landscape(FIXTURE, {1})
    assert [t["team_id"] for t in L["teams"]] and L["teams"][0]["power_rank"] == 1
    assert any(t["ours"] for t in L["teams"])


def test_waiver_recovery_bands():
    assert clears_waivers_likelihood(10) == "likely clears"
    assert clears_waivers_likelihood(55) == "coin flip"
    assert clears_waivers_likelihood(90) == "will be claimed"
    assert clears_waivers_likelihood(None) == "unknown"
