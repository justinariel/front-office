"""Read-only ESPN league API client. Cookies are passed per request and never logged."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import httpx

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
)
DEFAULT_VIEWS: tuple[str, ...] = ("mSettings", "mTeam", "mRoster", "mMatchup", "mStandings")


class EspnError(RuntimeError):
    pass


class CookieError(EspnError):
    """ESPN refused the request: cookies missing, expired, or not a member of this league."""


class LeagueNotFound(EspnError):
    pass


class EspnReadClient:
    def __init__(
        self,
        base_url: str,
        season: int,
        cookies: dict[str, str] | None = None,
        http: httpx.Client | None = None,
        timeout: float | httpx.Timeout = 20.0,
        total_seconds: float | None = None,
    ):
        """`timeout` bounds each phase (connect, each read); `total_seconds`, when set, bounds
        each whole read, since a body that trickles in never trips a per-read timeout (D59)."""
        self.base_url = base_url.rstrip("/")
        self.season = season
        self.cookies = cookies or {}
        self.total_seconds = total_seconds
        self.http = http or httpx.Client(timeout=timeout)
        self.http.cookies.update(self.cookies)

    def close(self) -> None:
        self.http.close()

    def __enter__(self) -> EspnReadClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _get_json(self, url: str, params: list[tuple[str, str]], headers: dict) -> tuple[int, Any]:
        """(status, parsed body), streamed so a total time budget can cut a slow body off."""
        deadline = time.monotonic() + self.total_seconds if self.total_seconds else None
        with self.http.stream("GET", url, params=params, headers=headers) as r:
            if r.status_code >= 400:
                return r.status_code, None
            body = bytearray()
            for chunk in r.iter_bytes():
                body += chunk
                if deadline and time.monotonic() > deadline:
                    raise EspnError(f"ESPN read took over {self.total_seconds:.0f}s")
        return r.status_code, json.loads(body)

    def league_url(self, league_id: int) -> str:
        return f"{self.base_url}/seasons/{self.season}/segments/0/leagues/{league_id}"

    def league(
        self,
        league_id: int,
        views: tuple[str, ...] = DEFAULT_VIEWS,
        scoring_period: int | None = None,
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = [("view", v) for v in views]
        if scoring_period is not None:
            params.append(("scoringPeriodId", str(scoring_period)))
        status, data = self._get_json(
            self.league_url(league_id),
            params,
            {"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        if status in (401, 403):
            raise CookieError(f"ESPN returned {status} for league {league_id}")
        if status == 404:
            raise LeagueNotFound(f"league {league_id} not found for season {self.season}")
        if status >= 400:
            raise EspnError(f"ESPN returned {status} for league {league_id}")
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict) or "settings" not in data:
            raise EspnError("unexpected ESPN response shape (no settings)")
        return data

    def free_agents(
        self,
        league_id: int,
        scoring_period: int,
        slot_ids: list[int] | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """Free agents and waiver-pending players, most owned first (the kona_player_info view)."""
        players: dict[str, Any] = {
            "filterStatus": {"value": ["FREEAGENT", "WAIVERS"]},
            "limit": limit,
            "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
        }
        if slot_ids:
            players["filterSlotIds"] = {"value": slot_ids}
        return self._players(league_id, scoring_period, players, "free agents")

    def player_entries(
        self, league_id: int, scoring_period: int, player_ids: list[int]
    ) -> list[dict[str, Any]]:
        """Current status for specific players: ONTEAM (with onTeamId), FREEAGENT, or WAIVERS."""
        flt = {"filterIds": {"value": player_ids}}
        return self._players(league_id, scoring_period, flt, "player lookup")

    def _players(
        self, league_id: int, scoring_period: int, flt: dict[str, Any], what: str
    ) -> list[dict[str, Any]]:
        """A kona_player_info read, streamed like the league read so its budget holds (D62)."""
        status, data = self._get_json(
            self.league_url(league_id),
            [("view", "kona_player_info"), ("scoringPeriodId", str(scoring_period))],
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "X-Fantasy-Filter": json.dumps({"players": flt}),
            },
        )
        if status in (401, 403):
            raise CookieError(f"ESPN returned {status} for {what}")
        if status >= 400:
            raise EspnError(f"ESPN returned {status} for {what}")
        return (data or {}).get("players", [])

    def probe(self, league_id: int) -> dict[str, Any]:
        """Cheapest authenticated read: settings only."""
        return self.league(league_id, views=("mSettings",))
