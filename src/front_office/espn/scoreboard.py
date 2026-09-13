"""NFL kickoff times from ESPN's public scoreboard. No auth. Keyed by NFL team abbreviation."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import httpx

log = logging.getLogger(__name__)

SCOREBOARD = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"


def kickoffs(season: int, week: int, http: httpx.Client | None = None) -> dict[str, datetime]:
    """Map NFL team abbreviation -> kickoff (UTC) for the given week. Empty dict on failure."""
    client = http or httpx.Client(timeout=15)
    try:
        r = client.get(SCOREBOARD, params={"seasontype": 2, "week": week, "dates": season})
        r.raise_for_status()
        data = r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("scoreboard unavailable: %s", e)
        return {}
    out: dict[str, datetime] = {}
    for ev in data.get("events", []):
        when = datetime.fromisoformat(ev["date"].replace("Z", "+00:00")).astimezone(UTC)
        for comp in ev.get("competitions", []):
            for c in comp.get("competitors", []):
                abbr = c.get("team", {}).get("abbreviation")
                if abbr:
                    out[abbr.upper()] = when
    # ESPN uses WSH for Washington in fantasy data and WSH/WAS in scoreboards
    if "WAS" in out and "WSH" not in out:
        out["WSH"] = out["WAS"]
    return out
