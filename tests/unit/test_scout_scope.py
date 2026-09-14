from types import SimpleNamespace

from front_office.news.ingest import in_scope
from front_office.news.triage import worth_a_note


def _item(source, pids):
    return SimpleNamespace(source=source, player_ids=pids)


def test_espn_feed_items_about_anyone_reach_the_scout():
    rostered = {10: {1}}
    assert in_scope(_item("espn_nfl", [10]), rostered, set())["reason"] == "rostered"
    assert in_scope(_item("espn_nfl", [99]), rostered, {99})["reason"] == "candidate"
    assert in_scope(_item("espn_nfl", [42]), rostered, set())["reason"] == "nfl"
    assert in_scope(_item("espn_nfl", []), rostered, set())["reason"] is None
    assert in_scope(_item("league", [42]), rostered, set())["reason"] == "league"


def test_unrostered_news_becomes_a_note_only_when_high_and_someone_benefits():
    v = SimpleNamespace(severity="high", action_needed=False, opportunity_for=["Backup RB"])
    assert worth_a_note(v, "nfl") and worth_a_note(v, "rostered")
    quiet = SimpleNamespace(severity="high", action_needed=True, opportunity_for=[])
    assert not worth_a_note(quiet, "nfl") and worth_a_note(quiet, "rostered")
    medium = SimpleNamespace(severity="medium", action_needed=False, opportunity_for=["X"])
    assert not worth_a_note(medium, "nfl") and worth_a_note(medium, "rostered")
