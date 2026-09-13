"""News sources. Each returns normalized items with source, id, time, headline, body, players."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)

ESPN_NFL_NEWS = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/news"
ESPN_PLAYER_NEWS = "https://site.web.api.espn.com/apis/fantasy/v2/games/ffl/news/players"
SLEEPER_TRENDING = "https://api.sleeper.app/v1/players/nfl/trending/add"
SLEEPER_PLAYERS = "https://api.sleeper.app/v1/players/nfl"
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15) Gecko/20100101 Firefox/155.0"}

LEAGUE_TX_LABELS = {
    "FREEAGENT": "free-agent move",
    "WAIVER": "waiver claim",
    "TRADE_PROPOSAL": "trade proposal",
    "TRADE_ACCEPT": "trade accepted",
    "ROSTER": "lineup change",
    "DRAFT": "draft pick",
}


@dataclass
class Item:
    source: str
    source_id: str
    published_at: datetime | None
    headline: str
    body: str | None = None
    player_ids: list[int] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


def _ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def espn_nfl_news(http: httpx.Client, limit: int = 50) -> list[Item]:
    r = http.get(ESPN_NFL_NEWS, params={"limit": limit}, headers=UA)
    r.raise_for_status()
    out = []
    for a in r.json().get("articles", []):
        ids = [
            int(c["athleteId"])
            for c in a.get("categories", [])
            if c.get("type") == "athlete" and c.get("athleteId")
        ]
        link = (a.get("links", {}).get("web", {}) or {}).get("href")
        out.append(
            Item(
                source="espn_nfl",
                source_id=str(a.get("id") or a.get("nowId") or a.get("contentKey")),
                published_at=_ts(a.get("published")),
                headline=a.get("headline", "").strip(),
                body=(a.get("description") or "").strip() or None,
                player_ids=ids,
                meta={"type": a.get("type"), "link": link},
            )
        )
    return out


def espn_player_news(http: httpx.Client, player_id: int, limit: int = 5) -> list[Item]:
    r = http.get(ESPN_PLAYER_NEWS, params={"playerId": player_id, "limit": limit}, headers=UA)
    if r.status_code != 200:
        raise RuntimeError(f"player news {player_id}: HTTP {r.status_code} {r.text[:80]!r}")
    out = []
    for x in r.json().get("feed", []):
        out.append(
            Item(
                source="espn_player",
                source_id=str(x.get("id") or x.get("nowId")),
                published_at=_ts(x.get("published")),
                headline=(x.get("headline") or "").strip(),
                body=(x.get("description") or "").strip() or None,
                player_ids=[int(x.get("playerId") or player_id)],
                meta={"type": x.get("type")},
            )
        )
    return out


def sleeper_trending(http: httpx.Client, hours: int = 24, limit: int = 25) -> list[dict[str, Any]]:
    r = http.get(SLEEPER_TRENDING, params={"lookback_hours": hours, "limit": limit})
    r.raise_for_status()
    return r.json()


def sleeper_players(http: httpx.Client) -> dict[str, Any]:
    """The full dump (~5 MB). Once a day, as Sleeper asks."""
    r = http.get(SLEEPER_PLAYERS, timeout=60)
    r.raise_for_status()
    return r.json()


def league_transactions(
    payload: dict[str, Any], team_names: dict[int, str], player_names: dict[int, str]
) -> list[Item]:
    """Turn the league's mTransactions2 view into items. One item per non-draft transaction."""
    out = []
    for tx in payload.get("transactions", []):
        if tx.get("type") == "DRAFT" or tx.get("status") not in ("EXECUTED", "PENDING"):
            continue
        verbs, pids = [], []
        for it in tx.get("items", []):
            pid = int(it.get("playerId", 0))
            pids.append(pid)
            name = player_names.get(pid, str(pid))
            kind = it.get("type")
            verb = {"ADD": "added", "DROP": "dropped", "LINEUP": "moved"}.get(kind, kind)
            verbs.append(f"{verb} {name}")
        team = team_names.get(int(tx.get("teamId", 0)), f"team {tx.get('teamId')}")
        label = LEAGUE_TX_LABELS.get(tx.get("type"), tx.get("type"))
        when = None
        if tx.get("proposedDate"):
            when = datetime.fromtimestamp(int(tx["proposedDate"]) / 1000, tz=UTC)
        out.append(
            Item(
                source="league",
                source_id=str(tx.get("id")),
                published_at=when,
                headline=f"{team}: {label} ({tx.get('status').lower()}): " + ", ".join(verbs),
                player_ids=pids,
                meta={
                    "type": tx.get("type"),
                    "status": tx.get("status"),
                    "team_id": tx.get("teamId"),
                    "bid": tx.get("bidAmount"),
                },
            )
        )
    return out
