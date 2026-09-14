from datetime import UTC, datetime
from pathlib import Path

from front_office.news.ingest import resolve_player_ids
from front_office.news.sources import fantasypros_stamp, parse_fantasypros

SAMPLE = (Path(__file__).parent.parent / "recorded_espn" / "fantasypros_sample.html").read_text()

NOW = datetime(2026, 9, 14, 12, 0, tzinfo=UTC)


def test_parse_items_with_player_position_team_body_and_impact():
    items = parse_fantasypros(SAMPLE, now=NOW)
    assert [i.source_id for i in items] == ["607800", "607756"]
    a, b = items
    assert a.headline == "Bucky Irving takes over backfield"
    assert (
        a.meta["player"] == "Bucky Irving" and a.meta["position"] == "RB" and a.meta["team"] == "TB"
    )
    assert a.body.startswith("Bucky Irving (RB, TB). Irving handled 18 of 22")
    assert "Fantasy impact: The backfield is his" in a.body and "&amp;" not in a.body
    assert a.meta["category"] == "Usage" and a.meta["link"].endswith(
        "/607800/bucky-irving-takes-over-backfield.php"
    )
    assert a.published_at == datetime(2026, 9, 14, 5, 29, tzinfo=UTC)
    assert b.meta["player"] == "MIN D/ST" and "Fantasy impact" not in b.body


def test_stamp_rolls_back_a_year_when_it_would_be_in_the_future():
    jan = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    # Dec 31 2026, 11pm New York is Jan 1 2027 04:00 UTC: rolled back from a 2027 reading
    assert fantasypros_stamp("Wed, Dec 31st 11:00pm EST", now=jan) == datetime(
        2027, 1, 1, 4, 0, tzinfo=UTC
    )
    assert fantasypros_stamp("Fri, Jan 1st 9:00am EST", now=jan) == datetime(
        2027, 1, 1, 14, 0, tzinfo=UTC
    )
    assert fantasypros_stamp("garbage") is None


def test_resolve_player_ids_by_unique_name():
    items = parse_fantasypros(SAMPLE, now=NOW)
    n = resolve_player_ids(items, {"bucky irving": 4596448})
    assert n == 1 and items[0].player_ids == [4596448] and items[1].player_ids == []
