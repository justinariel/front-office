from front_office.analysis.intel import (
    Intel,
    fetch_pro_schedule,
    norm_name,
    parse_scoreboard,
    schedule_view,
    usage_from_stats,
)


def _row(source, split, season, period=None, applied=0.0, stats=None):
    r = {
        "statSourceId": source,
        "statSplitTypeId": split,
        "seasonId": season,
        "appliedTotal": applied,
    }
    if period is not None:
        r["scoringPeriodId"] = period
    if stats:
        r["stats"] = stats
    return r


def test_usage_last_season_per_game_and_weekly_trend():
    player = {
        "id": 1,
        "proTeamId": 25,
        "stats": [
            _row(
                0,
                0,
                2025,
                applied=211.4,
                stats={"210": 17, "58": 122, "53": 70, "42": 1014, "43": 7},
            ),
            _row(1, 1, 2026, period=4, applied=14.8),
            _row(0, 1, 2026, period=1, applied=10.0, stats={"58": 6, "53": 4}),
            _row(0, 1, 2026, period=2, applied=20.0, stats={"58": 10, "53": 8}),
            _row(0, 1, 2026, period=3, applied=24.0, stats={"58": 12, "53": 9}),
            _row(0, 1, 2026, period=4, applied=3.0, stats={"58": 2}),
        ],
    }
    u = usage_from_stats(player, 2026, 4)
    assert u["last_season"] == {
        "games": 17,
        "ppg": 12.4,
        "targets_pg": 7.2,
        "receptions_pg": 4.1,
        "rec_yds": 1014,
        "rec_td": 7,
    }
    assert [w["week"] for w in u["this_season"]] == [1, 2, 3, 4]
    assert u["this_season"][-1]["in_progress"] is True
    assert u["ppg"] == 18.0 and u["trend"] == "flat"
    assert u["targets_pg"] == 9.3 and u["targets_last3"] == 9.3


def test_usage_with_no_games_says_so():
    u = usage_from_stats({"id": 2, "stats": [_row(1, 1, 2026, period=1, applied=9.0)]}, 2026, 1)
    assert u["this_season"] == [] and "no completed games" in u["note"]


class _Resp:
    def __init__(self, data):
        self._d = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._d


class _Http:
    def __init__(self, data):
        self.data = data

    def get(self, *a, **k):
        return _Resp(self.data)


def test_schedule_parse_and_view():
    data = {
        "settings": {
            "proTeams": [
                {
                    "id": 25,
                    "abbrev": "SF",
                    "byeWeek": 8,
                    "proGamesByScoringPeriod": {
                        "1": [{"homeProTeamId": 14, "awayProTeamId": 25}],
                        "2": [{"homeProTeamId": 25, "awayProTeamId": 15}],
                        "15": [{"homeProTeamId": 25, "awayProTeamId": 12}],
                        "17": [{"homeProTeamId": 26, "awayProTeamId": 25}],
                    },
                },
                {"id": 14, "abbrev": "LAR", "byeWeek": 11, "proGamesByScoringPeriod": {}},
                {"id": 15, "abbrev": "MIA", "byeWeek": 6, "proGamesByScoringPeriod": {}},
                {"id": 12, "abbrev": "KC", "byeWeek": 5, "proGamesByScoringPeriod": {}},
                {"id": 26, "abbrev": "SEA", "byeWeek": 11, "proGamesByScoringPeriod": {}},
                {"id": 0, "abbrev": "FA", "byeWeek": 0, "proGamesByScoringPeriod": {}},
            ]
        }
    }
    sched = fetch_pro_schedule(2026, http=_Http(data))
    assert "FA" not in sched and sched["SF"]["bye"] == 8
    assert sched["SF"]["opponents"][1] == "@ LAR" and sched["SF"]["opponents"][2] == "vs MIA"
    # round-trip through JSON turns week keys into strings; the view must cope
    sched_json = {
        k: {"bye": v["bye"], "opponents": {str(w): o for w, o in v["opponents"].items()}}
        for k, v in sched.items()
    }
    view = schedule_view(sched_json, "SF", 1)
    assert view["next"] == ["W1 @ LAR", "W2 vs MIA", "W3 BYE", "W4 BYE"]
    assert view["playoff_weeks"] == ["W15 vs KC", "W16 BYE", "W17 @ SEA"]
    assert view["bye_ahead"] is True and view["games_left_through_w17"] == 4
    assert schedule_view(sched, None, 1) is None


def test_scoreboard_environment_implied_totals_and_weather():
    data = {
        "events": [
            {
                "date": "2026-09-13T20:25Z",
                "weather": {"displayValue": "Mostly sunny", "temperature": 85},
                "status": {"type": {"state": "pre"}},
                "competitions": [
                    {
                        "venue": {"indoor": False},
                        "odds": [{"details": "KC -2.5", "overUnder": 43.5, "spread": -2.5}],
                        "competitors": [
                            {"homeAway": "home", "team": {"abbreviation": "KC"}},
                            {"homeAway": "away", "team": {"abbreviation": "DEN"}},
                        ],
                    }
                ],
            },
            {
                "date": "2026-09-14T00:20Z",
                "competitions": [
                    {
                        "venue": {"indoor": True},
                        "odds": [{"details": "EVEN", "overUnder": 50.0}],
                        "competitors": [
                            {"homeAway": "home", "team": {"abbreviation": "WAS"}},
                            {"homeAway": "away", "team": {"abbreviation": "DAL"}},
                        ],
                    }
                ],
            },
        ]
    }
    env = parse_scoreboard(data)
    assert env["KC"]["implied_total"] == 23.0 and env["KC"]["favorite"] is True
    assert env["DEN"]["implied_total"] == 20.5 and env["DEN"]["spread"] == 2.5
    assert env["KC"]["weather"] == "Mostly sunny, 85F" and env["KC"]["opponent"] == "DEN"
    assert env["WSH"]["weather"] == "dome" and env["WSH"]["spread"] is None
    assert env["DAL"]["home"] is False and env["DAL"]["over_under"] == 50.0


def test_norm_name_drops_suffixes_and_punctuation():
    assert norm_name("Michael Pittman Jr.") == norm_name("michael pittman") == "michael pittman"
    assert norm_name("Ja'Marr Chase") == "ja marr chase"
    assert norm_name("Kenneth Walker III") == "kenneth walker"


def test_detail_matches_by_espn_id_then_name_and_team():
    row_id = {"_team": "IND", "_position": "RB", "depth_chart": "RB1", "age": 27}
    row_a = {"_team": "TB", "_position": "RB", "depth_chart": "RB1", "age": 24}
    row_b = {"_team": "WSH", "_position": "RB", "depth_chart": "RB3", "age": 30}
    intel = Intel(
        season=2026,
        period=2,
        players={4242335: row_id},
        by_name={"bucky irving": [row_a], "brian robinson": [row_b, dict(row_b, _team="SF")]},
    )
    assert intel.detail({"id": 4242335, "fullName": "Jonathan Taylor", "proTeamId": 11}) == {
        "depth_chart": "RB1",
        "age": 27,
    }
    assert intel.detail({"id": 1, "fullName": "Bucky Irving", "proTeamId": 27})["age"] == 24
    assert intel.detail({"id": 2, "fullName": "Brian Robinson Jr.", "proTeamId": 28}) == {
        "depth_chart": "RB3",
        "age": 30,
    }
    assert intel.detail({"id": 3, "fullName": "Brian Robinson", "proTeamId": 12}) == {}
    assert intel.detail({"id": 4, "fullName": "Nobody", "proTeamId": 12}) == {}
