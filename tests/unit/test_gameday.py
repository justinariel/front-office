from datetime import UTC, datetime, timedelta

from front_office.analysis.gameday import plan_updates

TZ = "America/Los_Angeles"


def _pt(day: datetime, h: int, m: int = 0) -> datetime:
    from zoneinfo import ZoneInfo

    return (
        day.astimezone(ZoneInfo(TZ))
        .replace(hour=h, minute=m, second=0, microsecond=0)
        .astimezone(UTC)
    )


def test_sunday_gets_afternoon_and_final_updates():
    sunday = datetime(2026, 9, 13, 18, 0, tzinfo=UTC)
    ko = {
        "IND": _pt(sunday, 10),
        "MIA": _pt(sunday, 13, 25),
        "KC": _pt(sunday, 17, 20),
        "NYJ": _pt(sunday + timedelta(days=1), 17, 15),
    }
    plan = plan_updates(ko, {"IND", "MIA", "KC"}, sunday, TZ)
    assert [label for label, _ in plan] == ["afternoon", "final"]
    assert plan[0][1] == _pt(sunday, 13, 25) + timedelta(hours=3, minutes=30)
    assert plan[1][1] == _pt(sunday, 17, 20) + timedelta(hours=3, minutes=30)


def test_no_update_when_nobody_we_care_about_plays():
    sunday = datetime(2026, 9, 13, 18, 0, tzinfo=UTC)
    ko = {"IND": _pt(sunday, 10)}
    assert plan_updates(ko, {"KC"}, sunday, TZ) == []


def test_single_night_game_day_gets_one_final():
    monday = datetime(2026, 9, 14, 18, 0, tzinfo=UTC)
    ko = {"NYJ": _pt(monday, 17, 15)}
    plan = plan_updates(ko, {"NYJ"}, monday, TZ)
    assert [label for label, _ in plan] == ["final"]
