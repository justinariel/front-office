"""Player intel: the evidence a front office weighs beyond a projection.

Usage and role from ESPN's raw stat lines, depth chart and age from the Sleeper dump, the NFL
schedule (bye, next opponents, fantasy playoff weeks) and this week's game environment (spread,
total, implied points, weather) from ESPN's public endpoints. Everything here is free; the network
reads are cached in the settings table.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

log = logging.getLogger(__name__)

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15) Gecko/20100101 Firefox/155.0"}
SEASON_URL = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
PLAYOFF_WEEKS = (15, 16, 17)
LAST_REGULAR_WEEK = 17
NFL_REGULAR_WEEKS = 18  # a week with no game for a team inside these is its bye
SLEEPER_TEAM = {"WAS": "WSH"}  # Sleeper abbreviations that differ from ESPN's
_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}


def norm_name(name: str | None) -> str:
    """'Michael Pittman Jr.' and 'michael pittman' meet in the middle."""
    tokens = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace(".", "")).split()
    return " ".join(t for t in tokens if t not in _SUFFIXES)


# ESPN stat ids in player["stats"][i]["stats"]. Verified against 2025 season lines.
STAT_IDS = {
    "pass_att": "0",
    "completions": "1",
    "pass_yds": "3",
    "pass_td": "4",
    "int": "20",
    "carries": "23",
    "rush_yds": "24",
    "rush_td": "25",
    "targets": "58",
    "receptions": "53",
    "rec_yds": "42",
    "rec_td": "43",
    "fumbles_lost": "72",
    "games": "210",
}
USAGE_KEYS = ("targets", "receptions", "carries", "pass_att")
PRODUCTION_KEYS = ("rec_yds", "rush_yds", "pass_yds", "rec_td", "rush_td", "pass_td")


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) else None


def _line(row: dict[str, Any]) -> dict[str, float]:
    raw = row.get("stats") or {}
    out = {}
    for key, sid in STAT_IDS.items():
        v = _num(raw.get(sid))
        if v:
            out[key] = v
    return out


def usage_from_stats(player: dict[str, Any], season: int, period: int) -> dict[str, Any]:
    """Last season per game, this season week by week, and the direction of the trend."""
    rows = player.get("stats") or []
    out: dict[str, Any] = {}
    last = next(
        (
            r
            for r in rows
            if r.get("statSourceId") == 0
            and r.get("statSplitTypeId") == 0
            and r.get("seasonId") == season - 1
        ),
        None,
    )
    if last:
        line = _line(last)
        games = line.get("games") or 0
        pts = _num(last.get("appliedTotal")) or 0.0
        if games:
            ls = {"games": int(games), "ppg": round(pts / games, 1)}
            for k in USAGE_KEYS:
                if line.get(k):
                    ls[f"{k}_pg"] = round(line[k] / games, 1)
            for k in PRODUCTION_KEYS:
                if line.get(k):
                    ls[k] = int(line[k])
            out["last_season"] = ls
    weekly = sorted(
        (
            r
            for r in rows
            if r.get("statSourceId") == 0
            and r.get("statSplitTypeId") == 1
            and r.get("seasonId") == season
            and isinstance(r.get("scoringPeriodId"), int)
            and 0 < r["scoringPeriodId"] <= period
            and _num(r.get("appliedTotal")) is not None
        ),
        key=lambda r: r["scoringPeriodId"],
    )
    log_: list[dict[str, Any]] = []
    for r in weekly:
        line = _line(r)
        entry: dict[str, Any] = {
            "week": r["scoringPeriodId"],
            "pts": round(_num(r.get("appliedTotal")) or 0.0, 1),
        }
        for k in USAGE_KEYS:
            if line.get(k):
                entry[k] = int(line[k])
        if r["scoringPeriodId"] == period:
            entry["in_progress"] = True
        log_.append(entry)
    out["this_season"] = log_[-6:]
    done = [e for e in log_ if not e.get("in_progress")]
    if done:
        pts = [e["pts"] for e in done]
        out["ppg"] = round(sum(pts) / len(pts), 1)
        if len(pts) >= 3:
            recent = sum(pts[-3:]) / 3
            out["trend"] = (
                "up"
                if recent > out["ppg"] * 1.15
                else ("down" if recent < out["ppg"] * 0.85 else "flat")
            )
        for k in ("targets", "carries"):
            vals = [e.get(k, 0) for e in done]
            if any(vals):
                out[f"{k}_pg"] = round(sum(vals) / len(vals), 1)
                if len(vals) >= 3:
                    out[f"{k}_last3"] = round(sum(vals[-3:]) / 3, 1)
    else:
        out["note"] = "no completed games this season yet"
    return out


def fetch_pro_schedule(season: int, http: httpx.Client | None = None) -> dict[str, dict[str, Any]]:
    """NFL team abbreviation -> {bye, opponents: {week: 'vs KC' | '@ KC'}} for the season.

    Keyed by the abbreviations every lookup uses (PRO_TEAMS, by ESPN's pro team id), not the
    schedule's own `abbrev`, which ESPN writes in mixed case for city names ('Chi', 'Wsh')."""
    from front_office.agents.context import PRO_TEAMS

    client = http or httpx.Client(timeout=30)
    r = client.get(
        SEASON_URL.format(season=season), params={"view": "proTeamSchedules_wl"}, headers=UA
    )
    r.raise_for_status()
    teams = r.json().get("settings", {}).get("proTeams", [])
    by_id = {t["id"]: PRO_TEAMS.get(t["id"]) or (t.get("abbrev") or "").upper() for t in teams}
    out: dict[str, dict[str, Any]] = {}
    for t in teams:
        abbr = by_id[t["id"]]
        if not abbr or abbr == "FA":
            continue
        opponents: dict[int, str] = {}
        for wk, games in (t.get("proGamesByScoringPeriod") or {}).items():
            for g in games:
                home = g.get("homeProTeamId") == t["id"]
                other = g.get("awayProTeamId") if home else g.get("homeProTeamId")
                opponents[int(wk)] = ("vs " if home else "@ ") + str(by_id.get(other, "?"))
        out[abbr] = {"bye": t.get("byeWeek"), "opponents": opponents}
    return out


def pro_schedule(session: Any, season: int) -> dict[str, dict[str, Any]]:
    """The season's NFL schedule (fetch_pro_schedule), cached for a day. The key's v2 marks the
    PRO_TEAMS keying; entries stored before it used ESPN's mixed-case abbreviations."""
    return cached(session, f"pro_schedule:v2:{season}", 24, lambda: fetch_pro_schedule(season))


# Kickoffs are the fallback for byes only when the week's map is nearly whole: a scoreboard read
# that lists a few games would otherwise put most of the league on bye.
MIN_KICKOFF_TEAMS = 26


def bye_teams_or_none(
    session: Any, season: int, period: int, *, fetch: bool = True
) -> set[str] | None:
    """NFL teams with no game this scoring period (D62), or None when no source can say.

    From the season's schedule: the team's bye week, or a filled-in game map with no game this
    week. Without a schedule, the teams missing from this week's cached kickoffs, when that map
    holds most of the league. A team named here benches only players ESPN gives no positive
    projection (projections.ingest.mark_byes), so a wrong entry cannot cost a real start.
    `fetch=False` reads only what is cached, for a caller that must not wait on ESPN."""
    from front_office.agents.context import PRO_TEAMS
    from front_office.db.session import get_setting

    if fetch:
        schedule = pro_schedule(session, season)
    else:
        schedule = (get_setting(session, f"pro_schedule:v2:{season}") or {}).get("value") or {}
    if schedule:
        out = set()
        for abbr, t in schedule.items():
            weeks = {int(w) for w in (t.get("opponents") or {})}
            if t.get("bye") == period or (
                weeks and 1 <= period <= NFL_REGULAR_WEEKS and period not in weeks
            ):
                out.add(abbr)
        return out
    cached_ko = (get_setting(session, f"kickoffs:{season}:{period}") or {}).get("map") or {}
    league = {abbr for abbr in PRO_TEAMS.values() if abbr != "FA"}
    playing = league & {k.upper() for k in cached_ko}
    if len(playing) >= MIN_KICKOFF_TEAMS:
        return league - playing
    return None


def teams_on_bye(session: Any, season: int, period: int, *, fetch: bool = True) -> set[str]:
    """bye_teams_or_none, with unknown read as no byes (the behaviour before D62)."""
    return bye_teams_or_none(session, season, period, fetch=fetch) or set()


def schedule_view(
    schedule: dict[str, dict[str, Any]], abbr: str | None, period: int, horizon: int = 4
) -> dict[str, Any] | None:
    t = schedule.get(abbr or "")
    if not t:
        return None
    opp = {int(k): v for k, v in (t.get("opponents") or {}).items()}
    bye = t.get("bye")
    nxt = [
        f"W{w} {opp[w]}" if w in opp else f"W{w} BYE"
        for w in range(period, min(period + horizon, LAST_REGULAR_WEEK + 1))
    ]
    playoffs = [f"W{w} {opp.get(w, 'BYE')}" for w in PLAYOFF_WEEKS]
    return {
        "bye": bye,
        "bye_ahead": bool(bye and bye >= period),
        "next": nxt,
        "playoff_weeks": playoffs,
        "games_left_through_w17": sum(1 for w in opp if period <= w <= LAST_REGULAR_WEEK),
    }


_DETAILS = re.compile(r"^([A-Z]{2,4})\s+(-?\d+(?:\.\d+)?)")
_PICKEM = re.compile(r"^(EVEN|PK|PICK|PICK'?EM)\b", re.I)


def parse_scoreboard(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """NFL team abbreviation -> this week's game environment, from a scoreboard response."""
    env: dict[str, dict[str, Any]] = {}
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        sides = {}
        for c in comp.get("competitors", []):
            abbr = (c.get("team") or {}).get("abbreviation", "").upper()
            if abbr:
                sides[c.get("homeAway")] = "WSH" if abbr == "WAS" else abbr
        if len(sides) != 2:
            continue
        odds = (comp.get("odds") or [{}])[0]
        ou = _num(odds.get("overUnder"))
        details = str(odds.get("details") or "").strip()
        fav, line, pickem = None, None, bool(_PICKEM.match(details))
        m = _DETAILS.match(details)
        if m:
            fav = "WSH" if m.group(1) == "WAS" else m.group(1)
            line = float(m.group(2))
            if fav not in sides.values():
                fav, line = None, None  # a favorite we cannot place is no line at all
        neutral = bool(comp.get("neutralSite"))
        weather = ev.get("weather") or comp.get("weather") or {}
        indoor = bool((comp.get("venue") or {}).get("indoor"))
        wx = (
            "dome"
            if indoor
            else (
                ", ".join(
                    s
                    for s in [
                        weather.get("displayValue"),
                        f"{weather.get('temperature')}F"
                        if weather.get("temperature") is not None
                        else None,
                    ]
                    if s
                )
                or None
            )
        )
        state = ((ev.get("status") or {}).get("type") or {}).get("state")
        for side, abbr in sides.items():
            other = sides["away" if side == "home" else "home"]
            spread = None
            if pickem:
                spread = 0.0
            elif fav is not None and line is not None:
                spread = line if abbr == fav else -line
            implied = round((ou - spread) / 2, 1) if ou is not None and spread is not None else None
            env[abbr] = {
                "opponent": other,
                "home": side == "home" and not neutral,
                "neutral_site": neutral,
                "kickoff": ev.get("date"),
                "spread": spread,
                "over_under": ou,
                "implied_total": implied,
                "favorite": abbr == fav if fav else None,
                "weather": wx,
                "state": state,
            }
    return env


def carry_first_seen(
    new: dict[str, dict[str, Any]], previous: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Keep the first spread and total we saw for each team this week beside the current ones,
    so a line move is visible. Each refresh otherwise overwrites the last."""
    for abbr, game in new.items():
        before = previous.get(abbr) or {}
        game["spread_first_seen"] = before.get("spread_first_seen", before.get("spread"))
        game["total_first_seen"] = before.get("total_first_seen", before.get("over_under"))
        if game["spread_first_seen"] is None:
            game["spread_first_seen"] = game.get("spread")
        if game["total_first_seen"] is None:
            game["total_first_seen"] = game.get("over_under")
    return new


def fetch_game_environment(
    season: int, week: int, http: httpx.Client | None = None
) -> dict[str, dict[str, Any]]:
    client = http or httpx.Client(timeout=20)
    r = client.get(
        SCOREBOARD_URL, params={"seasontype": 2, "week": week, "dates": season}, headers=UA
    )
    r.raise_for_status()
    return parse_scoreboard(r.json())


def cached_entry(
    session: Any, key: str, hours: float, fetch: Callable[[], Any]
) -> tuple[Any, str | None, bool]:
    """Settings-table cache with a TTL: (value, fetched_at, stale). A failed fetch returns the
    last stored value marked stale, or an empty dict when there is none."""
    from front_office.db.session import get_setting, set_setting

    row = get_setting(session, key)
    if row and datetime.fromisoformat(row["at"]) > datetime.now(UTC) - timedelta(hours=hours):
        return row["value"], row["at"], False
    try:
        value = fetch()
    except Exception as e:  # noqa: BLE001
        log.warning("intel fetch %s failed: %r", key, e)
        return (row or {}).get("value") or {}, (row or {}).get("at"), True
    at = datetime.now(UTC).isoformat()
    set_setting(session, key, {"at": at, "value": value})
    return value, at, False


def cached(session: Any, key: str, hours: float, fetch: Callable[[], Any]) -> Any:
    return cached_entry(session, key, hours, fetch)[0]


@dataclass
class Intel:
    """Everything beyond the projection, loaded once and applied to any ESPN player dict."""

    season: int
    period: int
    schedule: dict[str, dict[str, Any]] = field(default_factory=dict)
    env: dict[str, dict[str, Any]] = field(default_factory=dict)
    players: dict[int, dict[str, Any]] = field(default_factory=dict)  # by ESPN id
    by_name: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # by norm_name
    env_as_of: str | None = None  # when the game lines were fetched
    env_stale: bool = False  # the last refresh failed; the lines are older than they should be

    @classmethod
    def load(cls, session: Any, season: int, period: int, env_hours: float = 1.0) -> Intel:
        """env_hours is how old the game lines may be before a refetch; lineup calls ask for
        fresher lines than roster calls."""
        from sqlalchemy import select

        from front_office.db.models import SleeperPlayer
        from front_office.db.session import get_setting

        schedule = pro_schedule(session, season)
        env_key = f"game_env:{season}:{period}"
        previous = (get_setting(session, env_key) or {}).get("value") or {}
        env, env_as_of, env_stale = cached_entry(
            session,
            env_key,
            env_hours,
            lambda: carry_first_seen(fetch_game_environment(season, period), previous),
        )
        players: dict[int, dict[str, Any]] = {}
        by_name: dict[str, list[dict[str, Any]]] = {}
        rows = session.execute(
            select(SleeperPlayer).where(SleeperPlayer.nfl_team.is_not(None))
        ).scalars()
        for p in rows:
            meta = p.meta or {}
            row: dict[str, Any] = {
                "_team": SLEEPER_TEAM.get(p.nfl_team, p.nfl_team),
                "_position": p.position,
            }
            if p.depth_chart_position and p.depth_chart_order:
                row["depth_chart"] = f"{p.depth_chart_position}{p.depth_chart_order}"
            for k in ("age", "years_exp", "injury_body_part", "practice_participation"):
                if meta.get(k) is not None:
                    row[k] = meta[k]
            if p.status and p.status not in ("Active",):
                row["sleeper_status"] = p.status
            if p.espn_id:
                players[int(p.espn_id)] = row
            by_name.setdefault(norm_name(p.name), []).append(row)
        return cls(
            season=season,
            period=period,
            schedule=schedule,
            env=env,
            players=players,
            by_name=by_name,
            env_as_of=env_as_of,
            env_stale=env_stale,
        )

    def detail(self, player: dict[str, Any]) -> dict[str, Any]:
        """Sleeper's view of one ESPN player: by id, else by name and team, else a unique name."""
        from front_office.agents.context import PRO_TEAMS

        row = None
        try:
            row = self.players.get(int(player.get("id", 0)))
        except (TypeError, ValueError):
            row = None
        if row is None:
            abbr = PRO_TEAMS.get(player.get("proTeamId"))
            cands = self.by_name.get(norm_name(player.get("fullName")), [])
            same_team = [c for c in cands if c["_team"] == abbr]
            if len(same_team) == 1:
                row = same_team[0]
            elif len(cands) == 1:
                row = cands[0]
        return {k: v for k, v in (row or {}).items() if not k.startswith("_")}

    def profile(self, player: dict[str, Any]) -> dict[str, Any]:
        from front_office.agents.context import PRO_TEAMS

        abbr = PRO_TEAMS.get(player.get("proTeamId"))
        game = self.env.get(abbr or "")
        if game:
            game = {**game, "lines_as_of": self.env_as_of}
            if self.env_stale:
                game["stale"] = True
        prof: dict[str, Any] = {
            "usage": usage_from_stats(player, self.season, self.period),
            "schedule": schedule_view(self.schedule, abbr, self.period),
            "this_game": game,
        }
        prof.update(self.detail(player))
        return prof
