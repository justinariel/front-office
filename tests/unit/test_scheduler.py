from front_office.jobs.scheduler import build_scheduler

EXPECTED = {
    "league_sync_all",
    "cookie_health",
    "news_ingest",
    "lineup_thu",
    "lineup_sun",
    "research_flagged",
    "roster_scan",
    "kickoff_tick",
    "briefing",
    "weekly_review",
    "spend_report",
    "prune_snapshots",
    "plan_game_day",
    "claim_pass_tue",
    "provider_check",
    "slot_fill_all",  # the Wednesday 10:00 zero-slot pass, after waivers (D62)
}


def test_all_recurring_jobs_are_registered():
    ids = {j.id for j in build_scheduler().get_jobs()}
    assert EXPECTED <= ids


def test_cron_jobs_fire_in_the_league_timezone():
    """A CronTrigger without a timezone uses the host's (UTC on Render), not the scheduler's."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from apscheduler.triggers.cron import CronTrigger

    from front_office.settings import get_settings

    tz = ZoneInfo(get_settings().timezone)
    jobs = {j.id: j for j in build_scheduler().get_jobs()}
    crons = [j for j in jobs.values() if isinstance(j.trigger, CronTrigger)]
    assert crons
    for job in crons:
        assert str(job.trigger.timezone) == str(tz), job.id
    after = datetime(2026, 10, 5, 12, 0, tzinfo=tz)
    nxt = jobs["roster_scan"].trigger.get_next_fire_time(None, after)
    assert (nxt.astimezone(tz).hour, nxt.astimezone(tz).minute) == (7, 0)
    nxt = jobs["slot_fill_all"].trigger.get_next_fire_time(None, after)
    assert nxt.astimezone(tz).strftime("%a %H:%M") == "Wed 10:00"
