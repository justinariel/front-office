from front_office.jobs.scheduler import build_scheduler


def test_all_recurring_jobs_are_registered():
    ids = {j.id for j in build_scheduler().get_jobs()}
    assert {
        "league_sync_all",
        "cookie_health",
        "news_ingest",
        "lineup_thu",
        "lineup_sun",
        "research_flagged",
    } <= ids
