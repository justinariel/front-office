from front_office.analysis.intel import (
    Intel,
    cached_entry,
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
    assert env["WSH"]["weather"] == "dome" and env["WSH"]["spread"] == 0.0
    assert env["WSH"]["implied_total"] == env["DAL"]["implied_total"] == 25.0, "pick'em: O/U / 2"
    assert env["WSH"]["favorite"] is None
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


def _game(details, home="LAR", away="SF", ou=40.0, **comp):
    return {
        "events": [
            {
                "date": "2026-10-04T20:25Z",
                "competitions": [
                    {
                        "venue": {"indoor": False},
                        "odds": [{"details": details, "overUnder": ou}],
                        "competitors": [
                            {"homeAway": "home", "team": {"abbreviation": home}},
                            {"homeAway": "away", "team": {"abbreviation": away}},
                        ],
                        **comp,
                    }
                ],
            }
        ]
    }


def test_a_favorite_that_is_neither_team_is_no_line_not_two_underdogs():
    env = parse_scoreboard(_game("LA -3"))
    for team in ("LAR", "SF"):
        assert env[team]["spread"] is None and env[team]["implied_total"] is None
        assert env[team]["favorite"] is None and env[team]["over_under"] == 40.0


def test_pickem_spellings_split_the_total():
    for details in ("EVEN", "Even", "PK", "Pick", "PICK'EM"):
        env = parse_scoreboard(_game(details, ou=38.0))
        assert env["LAR"]["implied_total"] == env["SF"]["implied_total"] == 19.0, details


def test_neutral_site_game_has_no_home_team():
    env = parse_scoreboard(_game("LAR -3.5", neutralSite=True))
    assert env["LAR"]["home"] is False and env["SF"]["home"] is False
    assert env["LAR"]["neutral_site"] is True
    assert env["LAR"]["implied_total"] == 21.8 and env["SF"]["implied_total"] == 18.2
    home = parse_scoreboard(_game("LAR -3.5"))
    assert home["LAR"]["home"] is True and home["LAR"]["neutral_site"] is False


def test_cached_entry_reports_age_and_marks_a_failed_refresh_stale(db):
    from datetime import UTC, datetime, timedelta

    from front_office.db.session import set_setting

    calls = []

    def ok():
        calls.append(1)
        return {"KC": {"spread": -3.0}}

    def boom():
        raise RuntimeError("espn down")

    value, at, stale = cached_entry(db, "t:key", 1, boom)
    assert value == {} and at is None and stale is True, "nothing stored yet"
    value, at, stale = cached_entry(db, "t:key", 1, ok)
    assert value == {"KC": {"spread": -3.0}} and at and stale is False and calls == [1]
    value, again, stale = cached_entry(db, "t:key", 1, ok)
    assert again == at and stale is False and calls == [1], "fresh: served from cache"
    old = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    set_setting(db, "t:key", {"at": old, "value": {"KC": {"spread": -7.0}}})
    value, at, stale = cached_entry(db, "t:key", 1, boom)
    assert value == {"KC": {"spread": -7.0}} and at == old and stale is True


def test_profile_carries_the_line_age_and_stale_flag():
    env = {"KC": {"spread": -3.0, "implied_total": 25.0}}
    player = {"id": 1, "proTeamId": 12, "fullName": "X", "stats": []}
    fresh = Intel(season=2026, period=4, env=env, env_as_of="2026-10-04T15:00:00+00:00")
    game = fresh.profile(player)["this_game"]
    assert game["lines_as_of"] == "2026-10-04T15:00:00+00:00" and "stale" not in game
    assert "lines_as_of" not in env["KC"], "the shared env dict is not mutated"
    stale = Intel(season=2026, period=4, env=env, env_as_of="x", env_stale=True)
    assert stale.profile(player)["this_game"]["stale"] is True
    assert Intel(season=2026, period=4).profile(player)["this_game"] is None


def test_first_seen_line_survives_refreshes_so_a_move_is_visible():
    from front_office.analysis.intel import carry_first_seen

    week_open = carry_first_seen({"KC": {"spread": -3.0, "over_under": 47.5}}, {})
    assert week_open["KC"]["spread_first_seen"] == -3.0
    assert week_open["KC"]["total_first_seen"] == 47.5
    later = carry_first_seen({"KC": {"spread": -6.5, "over_under": 44.0}}, week_open)
    assert later["KC"]["spread"] == -6.5 and later["KC"]["spread_first_seen"] == -3.0
    assert later["KC"]["total_first_seen"] == 47.5
    # A team whose first read had no line picks one up once the line appears.
    late = carry_first_seen({"NE": {"spread": 2.0, "over_under": 41.0}}, {"NE": {"spread": None}})
    assert late["NE"]["spread_first_seen"] == 2.0


def test_byes_come_from_the_schedule_then_a_nearly_whole_kickoff_map(db, monkeypatch):
    """D62: the bye week, or a filled-in game map with no game this week; without a schedule,
    the teams missing from a kickoff map that holds most of the league; else unknown."""
    from datetime import UTC, datetime

    from front_office.agents.context import PRO_TEAMS
    from front_office.analysis import intel
    from front_office.db.session import set_setting

    now = datetime.now(UTC).isoformat()
    assert intel.bye_teams_or_none(db, 2026, 7, fetch=False) is None
    league = [a for a in PRO_TEAMS.values() if a != "FA"]
    set_setting(db, "kickoffs:2026:7", {"at": now, "map": {a: now for a in league[:20]}})
    assert intel.bye_teams_or_none(db, 2026, 7, fetch=False) is None, "20 teams is not a week"
    most = {a: now for a in league if a not in ("DET", "LAR")}
    set_setting(db, "kickoffs:2026:7", {"at": now, "map": most})
    assert intel.teams_on_bye(db, 2026, 7, fetch=False) == {"DET", "LAR"}
    schedule = {
        "DET": {"bye": 7, "opponents": {}},
        "SEA": {"bye": 8, "opponents": {"6": "vs KC", "8": "@ LAR"}},  # no week-7 game
        "KC": {"bye": 10, "opponents": {}},  # nothing filled in: not read as a bye
        "GB": {"bye": 5, "opponents": {"6": "vs KC", "7": "@ DET"}},
    }
    set_setting(db, "pro_schedule:v2:2026", {"at": now, "value": schedule})
    assert intel.teams_on_bye(db, 2026, 7, fetch=False) == {"DET", "SEA"}
