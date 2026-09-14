from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from front_office.agents.briefing import personnel_today
from front_office.db.models import EspnAccount, Job, Team
from front_office.db.session import set_setting
from front_office.news.triage import schedule_event_scans


def _teams(db):
    acct = EspnAccount(name="a", secret_ref="espn:a")
    db.add(acct)
    db.flush()
    for slug in ("one", "two"):
        db.add(
            Team(
                slug=slug,
                league_id=1,
                espn_team_id=1,
                team_name=slug,
                account_id=acct.id,
                validated_at=datetime.now(UTC),
            )
        )
    db.flush()


def test_event_scans_queue_once_per_team_per_three_hours(db):
    _teams(db)
    now = datetime(2026, 9, 13, 21, 5, tzinfo=UTC)
    assert sorted(schedule_event_scans(db, [1, 2], now=now)) == ["one", "two"]
    assert schedule_event_scans(db, [3], now=now + timedelta(hours=1)) == []
    assert sorted(schedule_event_scans(db, [4], now=now + timedelta(hours=3, minutes=1))) == [
        "one",
        "two",
    ]
    jobs = db.execute(select(Job).where(Job.kind == "roster_scan")).scalars().all()
    assert len(jobs) == 4 and all(j.payload["trigger"] == "news" for j in jobs)


def test_personnel_today_only_counts_a_call_made_today(db):
    tz = "America/Los_Angeles"
    now = datetime(2026, 9, 14, 14, 50, tzinfo=UTC)  # 7:50am PT
    set_setting(
        db,
        "personnel_today:one",
        {
            "at": datetime(2026, 9, 14, 14, 5, tzinfo=UTC).isoformat(),
            "decision": "hold",
            "closest_call": "Bucky Irving for Addison; held because Addison clears waivers",
            "trigger": None,
        },
    )
    assert personnel_today(db, "one", tz, now=now) == {
        "decision": "hold",
        "closest_call": "Bucky Irving for Addison; held because Addison clears waivers",
    }
    set_setting(
        db,
        "personnel_today:one",
        {"at": datetime(2026, 9, 13, 23, 0, tzinfo=UTC).isoformat(), "decision": "hold"},
    )
    assert personnel_today(db, "one", tz, now=now) is None, "yesterday evening PT does not count"
