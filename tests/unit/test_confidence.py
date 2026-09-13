from front_office.analysis.confidence import confidence_line, lineup_odds


def test_lineup_odds_monotone_and_bounded():
    assert lineup_odds(0.0, 2) == 50
    assert 60 <= lineup_odds(3.0, 2) <= 70
    assert lineup_odds(30.0, 2) >= 99
    assert lineup_odds(3.0, 4) < lineup_odds(3.0, 2), "more swaps, more variance"


def test_confidence_line_renders_all_parts():
    line = confidence_line(
        {
            "staff": 72,
            "projection_odds": 63,
            "second_opinion": {"model": "gpt-5.6-sol", "verdict": "concur", "confidence": 70},
        }
    )
    assert line == "Confidence: staff 72% · projection odds 63% · gpt-5.6-sol: concur 70%"
    assert confidence_line({}) == ""
