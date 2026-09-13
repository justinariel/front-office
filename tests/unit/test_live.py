from front_office.analysis.live import live_matchup


def test_live_matchup_parses_running_score_and_players():
    payload = {
        "scoringPeriodId": 1,
        "teams": [{"id": 7, "name": "Us"}, {"id": 8, "name": "Them"}],
        "schedule": [
            {
                "matchupPeriodId": 1,
                "winner": "UNDECIDED",
                "home": {
                    "teamId": 8,
                    "totalPoints": 0.0,
                    "totalPointsLive": 44.5,
                    "totalProjectedPointsLive": 130.2,
                    "rosterForCurrentScoringPeriod": {
                        "entries": [
                            {
                                "lineupSlotId": 0,
                                "playerPoolEntry": {
                                    "player": {
                                        "fullName": "QB",
                                        "stats": [
                                            {
                                                "scoringPeriodId": 1,
                                                "statSourceId": 0,
                                                "appliedTotal": 20.0,
                                            },
                                            {
                                                "scoringPeriodId": 1,
                                                "statSourceId": 1,
                                                "appliedTotal": 22.4,
                                            },
                                        ],
                                    }
                                },
                            },
                        ]
                    },
                },
                "away": {
                    "teamId": 7,
                    "totalPoints": 0.0,
                    "totalPointsLive": 30.8,
                    "totalProjectedPointsLive": 117.7,
                    "rosterForCurrentScoringPeriod": {
                        "entries": [
                            {
                                "lineupSlotId": 2,
                                "playerPoolEntry": {
                                    "player": {
                                        "fullName": "RB",
                                        "stats": [
                                            {
                                                "scoringPeriodId": 1,
                                                "statSourceId": 0,
                                                "appliedTotal": 13.1,
                                            }
                                        ],
                                    }
                                },
                            },
                            {
                                "lineupSlotId": 20,
                                "playerPoolEntry": {"player": {"fullName": "Bench", "stats": []}},
                            },
                        ]
                    },
                },
            }
        ],
    }
    m = live_matchup(payload, 7)
    assert m["us"]["team"] == "Us" and m["us"]["points"] == 30.8 and m["them"]["points"] == 44.5
    assert m["us"]["projected_final"] == 117.7
    assert m["our_players"][0] == {
        "name": "RB",
        "slot": "RB",
        "starter": True,
        "points": 13.1,
        "projected": None,
    }
    assert m["their_starters"][0]["name"] == "QB" and m["their_starters"][0]["projected"] == 22.4
    assert live_matchup(payload, 99) is None
