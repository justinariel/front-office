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
}


def test_all_recurring_jobs_are_registered():
    ids = {j.id for j in build_scheduler().get_jobs()}
    assert EXPECTED <= ids
