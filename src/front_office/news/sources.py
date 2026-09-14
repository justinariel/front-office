"""News sources. Each returns normalized items with source, id, time, headline, body, players."""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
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


# FantasyPros republishes beat-writer reports within minutes, with a "Fantasy Impact" line.
FANTASYPROS_NEWS = "https://www.fantasypros.com/nfl/player-news.php"
_FP_ITEM = re.compile(r'<div class="player-news-item">(.*?)<!-- \.player-news-item -->', re.S)
_FP_HEAD = re.compile(r'/nfl/news/(\d+)/([^"]*)\.php"[^>]*>(.*?)</a>', re.S)
_FP_BODY = re.compile(
    r"player-news-header.*?</div>\s*</div>\s*<p>(.*?)</p>"
    r"(?:\s*<p><b><em>Fantasy Impact:</em></b>(.*?)</p>)?",
    re.S,
)
_FP_WHEN = re.compile(r"<p>([^<]+?)<br>\s*By <a")
_FP_STAMP = re.compile(
    r"\w{3}, (\w{3}) (\d{1,2})(?:st|nd|rd|th) (\d{1,2}):(\d{2})([ap]m) [A-Z]{2,4}"
)


def _clean(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def fantasypros_stamp(text: str, now: datetime | None = None) -> datetime | None:
    """'Mon, Sep 14th 1:29am EDT' -> UTC. The page omits the year; the stamp is never in the
    future, so a January read of a December item rolls back a year."""
    from zoneinfo import ZoneInfo

    m = _FP_STAMP.search(text or "")
    if not m:
        return None
    now = now or datetime.now(UTC)
    mon, day, hh, mm, ap = m.groups()
    local = datetime.strptime(f"{now.year} {mon} {day} {hh}:{mm}{ap}", "%Y %b %d %I:%M%p")
    local = local.replace(tzinfo=ZoneInfo("America/New_York"))
    if local.astimezone(UTC) > now + timedelta(days=2):
        local = local.replace(year=now.year - 1)
    return local.astimezone(UTC)


def parse_fantasypros(page: str, now: datetime | None = None) -> list[Item]:
    out: list[Item] = []
    for blk in _FP_ITEM.findall(page):
        head = _FP_HEAD.search(blk)
        if not head:
            continue
        nid, slug, headline = head.group(1), head.group(2), _clean(head.group(3))
        alt = re.search(r'alt="([^"]+)"', blk)
        pt = re.search(r">\s*([A-Z/]{1,4})\s*-\s*([A-Z]{2,4})\s*<", blk)
        position, team = (pt.group(1), pt.group(2)) if pt else (None, None)
        name = alt.group(1) if alt else (f"{team} D/ST" if position == "DST" and team else None)
        body = _FP_BODY.search(blk)
        text = _clean(body.group(1)) if body else ""
        impact = _clean(body.group(2)) if body and body.group(2) else ""
        when = _FP_WHEN.search(blk)
        cat = re.search(r"Category: <a[^>]*>(.*?)</a>", blk)
        who = f"{name} ({position}, {team}). " if name else ""
        out.append(
            Item(
                source="fantasypros",
                source_id=nid,
                published_at=fantasypros_stamp(when.group(1), now) if when else None,
                headline=headline,
                body=(who + text + (f" Fantasy impact: {impact}" if impact else "")).strip()
                or None,
                player_ids=[],
                meta={
                    "player": name,
                    "position": position,
                    "team": team,
                    "category": _clean(cat.group(1)) if cat else None,
                    "link": f"https://www.fantasypros.com/nfl/news/{nid}/{slug}.php",
                },
            )
        )
    return out


def fantasypros_news(http: httpx.Client) -> list[Item]:
    r = http.get(FANTASYPROS_NEWS, headers=UA, follow_redirects=True)
    r.raise_for_status()
    return parse_fantasypros(r.text)
