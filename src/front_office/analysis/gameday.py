"""Game-day planning: when to send updates, from real kickoff times and who is actually playing."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

GAME_LENGTH = timedelta(hours=3, minutes=30)
EVENING_CUTOFF_HOUR = 17  # Pacific: a kickoff at or after 5pm is the night game


def plan_updates(
    kickoffs: dict[str, datetime],
    involved_nfl_teams: set[str],
    day: datetime,
    tz: str,
) -> list[tuple[str, datetime]]:
    """Update times for one calendar day: (label, when). Empty if nobody we care about plays."""
    zone = ZoneInfo(tz)
    local_day = day.astimezone(zone).date()
    todays = sorted(
        {
            k
            for t, k in kickoffs.items()
            if t in involved_nfl_teams and k.astimezone(zone).date() == local_day
        }
    )
    if not todays:
        return []
    out: list[tuple[str, datetime]] = []
    day_games = [k for k in todays if k.astimezone(zone).hour < EVENING_CUTOFF_HOUR]
    night_games = [k for k in todays if k.astimezone(zone).hour >= EVENING_CUTOFF_HOUR]
    if day_games and night_games:
        out.append(("afternoon", max(day_games) + GAME_LENGTH))
    out.append(("final", max(todays) + GAME_LENGTH))
    return out
