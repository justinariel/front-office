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


class _Reads:
    """Fake ESPN reads: an empty projection pool and one watchlist player in the pool."""

    def free_agents(self, league_id, period, slot_ids=None, limit=40):
        if slot_ids is None and limit == 300:  # the pool search for names without an ESPN id
            return [
                {
                    "status": "WAIVERS",
                    "player": {
                        "id": 9003,
                        "fullName": "Bucky Irving",
                        "defaultPositionId": 2,
                        "proTeamId": 27,
                        "ownership": {"percentOwned": 30.0},
                        "stats": [],
                    },
                }
            ]
        return []

    def player_entries(self, league_id, period, player_ids):
        return [
            {
                "status": "FREEAGENT",
                "player": {
                    "id": pid,
                    "fullName": f"Watch {pid}",
                    "defaultPositionId": 3,
                    "proTeamId": 25,
                    "ownership": {"percentOwned": 4.0},
                    "stats": [],
                },
            }
            for pid in player_ids
        ]


def test_scan_surfaces_watchlist_candidates_regardless_of_projection():
    from front_office.analysis.upgrades import scan

    out = scan(
        _Reads(),
        FIXTURE,
        1,
        1,
        extra={9001: "news: role change", 9002: "trending add", "bucky irving": "trending add"},
    )
    adds = {o["add"]: o for o in out["opportunities"]}
    assert set(adds) == {"Watch 9001", "Watch 9002", "Bucky Irving"}
    assert adds["Bucky Irving"]["status"] == "WAIVERS", "resolved by name against the pool"
    assert adds["Watch 9001"]["why_flagged"] == "news: role change"
    assert adds["Watch 9001"]["add_season"] is None, "no projection, still surfaced"
    assert out["opportunities"][0]["why_flagged"].startswith(("news", "trending"))
