"""Ingest news from every source, dedupe, resolve players, and mark items in triage scope."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from front_office.db.models import (
    Candidate,
    EspnAccount,
    LeagueSnapshot,
    NewsItem,
    Player,
    SleeperPlayer,
    Team,
)
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.espn.snapshot import team_display_name
from front_office.news.sources import (
    Item,
    espn_nfl_news,
    espn_player_news,
    fantasypros_news,
    league_transactions,
    sleeper_players,
    sleeper_trending,
)
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

POSITIONS = {"QB", "RB", "WR", "TE", "K", "DEF"}


def _hash(item: Item) -> str:
    """Same story from two feeds counts once: normalized headline plus publish day."""
    if item.source == "league":
        key = f"league|{item.source_id}"
    else:
        head = re.sub(r"[^a-z0-9 ]+", "", item.headline.lower())[:120]
        day = item.published_at.strftime("%Y-%m-%d") if item.published_at else ""
        key = f"{head}|{day}"
    return hashlib.sha256(key.encode()).hexdigest()


def rostered_player_ids(session: Session) -> dict[int, set[int]]:
    """player_id -> our team ids that roster him, from the latest snapshot per team."""
    out: dict[int, set[int]] = {}
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if not snap:
            continue
        t = next((t for t in snap.payload["teams"] if t["id"] == team.espn_team_id), None)
        for e in (t or {}).get("roster", {}).get("entries", []):
            out.setdefault(int(e["playerId"]), set()).add(team.id)
    return out


def store_items(session: Session, items: list[Item]) -> list[NewsItem]:
    new: list[NewsItem] = []
    seen_hashes: set[str] = set()
    for it in items:
        if not it.headline:
            continue
        h = _hash(it)
        if h in seen_hashes:
            continue
        seen_hashes.add(h)
        if session.execute(select(NewsItem.id).where(NewsItem.content_hash == h)).first():
            continue
        if session.execute(
            select(NewsItem.id).where(
                NewsItem.source == it.source, NewsItem.source_id == it.source_id
            )
        ).first():
            continue
        row = NewsItem(
            source=it.source,
            source_id=it.source_id,
            published_at=it.published_at,
            headline=it.headline[:2000],
            body=it.body,
            player_ids=it.player_ids,
            content_hash=h,
            triage={"meta": it.meta},
        )
        session.add(row)
        session.flush()
        new.append(row)
    return new


def in_scope(item: NewsItem, rostered: dict[int, set[int]], candidates: set[int]) -> dict[str, Any]:
    pids = {int(p) for p in (item.player_ids or [])}
    teams: set[int] = set()
    for pid in pids:
        teams |= rostered.get(pid, set())
    reason = None
    if teams:
        reason = "rostered"
    elif pids & candidates:
        reason = "candidate"
    elif item.source == "league":
        reason = "league"
    elif (item.source == "espn_nfl" and pids) or item.source == "fantasypros":
        reason = "nfl"  # a player nobody rosters yet; the Scout decides if a role just opened
    return {"reason": reason, "team_ids": sorted(teams), "player_ids": sorted(pids)}


META_KEYS = (
    "age",
    "years_exp",
    "injury_body_part",
    "injury_notes",
    "injury_start_date",
    "practice_participation",
    "practice_description",
    "height",
    "weight",
    "college",
    "number",
)


def refresh_sleeper_dump(session: Session, http: httpx.Client) -> int:
    """Daily: identity map, depth chart, and injury fields into `players`. Its 15 MB download is
    the biggest single read the worker makes, so an attempt is recorded before it starts: a
    worker that dies in the middle does not try again on every restart (D60)."""
    now = datetime.now(UTC)
    last = get_setting(session, "sleeper_dump_at")
    if last and datetime.fromisoformat(last) > now - timedelta(hours=20):
        return 0
    tried = get_setting(session, "sleeper_dump_tried_at")
    if tried and datetime.fromisoformat(tried) > now - timedelta(hours=2):
        return 0
    with session_scope() as attempt:  # its own transaction, committed before the download
        set_setting(attempt, "sleeper_dump_tried_at", now.isoformat())
    data = sleeper_players(http)
    log.info("sleeper dump: %d entries", len(data))
    n = 0
    for sid, p in data.items():
        espn_id = p.get("espn_id")
        if not espn_id or p.get("position") not in POSITIONS:
            continue
        fields = dict(
            sleeper_id=str(sid),
            name=p.get("full_name")
            or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip(),
            nfl_team=p.get("team"),
            position=p.get("position"),
            status=p.get("injury_status") or p.get("status"),
            depth_chart_position=p.get("depth_chart_position"),
            depth_chart_order=p.get("depth_chart_order"),
        )
        row = session.get(Player, int(espn_id))
        if row:
            for k, v in fields.items():
                setattr(row, k, v)
        else:
            session.add(Player(espn_id=int(espn_id), **fields))
        n += 1
        if n % 500 == 0:
            session.flush()
    if n == 0:
        log.warning("sleeper dump returned no usable players; will retry next pass")
        return 0
    # Every active player with a team, mapped or not, so intel can match by name and team.
    seen: set[str] = set()
    for sid, p in data.items():
        if not p.get("team") or p.get("position") not in POSITIONS:
            continue
        seen.add(str(sid))
        fields = dict(
            espn_id=int(p["espn_id"]) if p.get("espn_id") else None,
            name=p.get("full_name")
            or f"{p.get('first_name', '')} {p.get('last_name', '')}".strip(),
            nfl_team=p.get("team"),
            position=p.get("position"),
            status=p.get("injury_status") or p.get("status"),
            depth_chart_position=p.get("depth_chart_position"),
            depth_chart_order=p.get("depth_chart_order"),
            meta={k: p[k] for k in META_KEYS if p.get(k) is not None},
        )
        row = session.get(SleeperPlayer, str(sid))
        if row:
            for k, v in fields.items():
                setattr(row, k, v)
        else:
            session.add(SleeperPlayer(sleeper_id=str(sid), **fields))
    session.flush()
    if seen:
        session.execute(
            update(SleeperPlayer)
            .where(SleeperPlayer.sleeper_id.not_in(seen), SleeperPlayer.nfl_team.is_not(None))
            .values(nfl_team=None)
        )
    set_setting(session, "sleeper_dump_at", datetime.now(UTC).isoformat())
    return n


def trending_candidates(session: Session, http: httpx.Client) -> int:
    """Hourly: top trending adds become candidates for three days. Players Sleeper cannot map to
    an ESPN id are kept by name in the `trending_names` setting for the scan to resolve."""
    rows = sleeper_trending(http)
    sleeper_ids = [str(r["player_id"]) for r in rows]
    players = (
        session.execute(select(Player).where(Player.sleeper_id.in_(sleeper_ids))).scalars().all()
    )
    n = 0
    now = datetime.now(UTC)
    mapped = {p.sleeper_id for p in players}
    names = {
        k: v
        for k, v in (get_setting(session, "trending_names", {}) or {}).items()
        if datetime.fromisoformat(v["at"]) > now - timedelta(days=3)
    }
    for sp in session.execute(
        select(SleeperPlayer).where(
            SleeperPlayer.sleeper_id.in_([s for s in sleeper_ids if s not in mapped]),
            SleeperPlayer.nfl_team.is_not(None),
        )
    ).scalars():
        names.setdefault(
            sp.name, {"team": sp.nfl_team, "position": sp.position, "at": now.isoformat()}
        )
    set_setting(session, "trending_names", names)
    for p in players:
        exists = session.execute(
            select(Candidate.id).where(Candidate.player_id == p.espn_id, Candidate.expires_at > now)
        ).first()
        if not exists:
            session.add(
                Candidate(
                    player_id=p.espn_id, reason="trending", expires_at=now + timedelta(days=3)
                )
            )
            n += 1
    return n


def name_index(session: Session, roster_names: dict[int, str]) -> dict[str, int]:
    """norm_name -> ESPN id where the name is unique among active players and league rosters."""
    from front_office.analysis.intel import norm_name

    ids: dict[str, set[int]] = {}
    for sp in session.execute(
        select(SleeperPlayer).where(
            SleeperPlayer.espn_id.is_not(None), SleeperPlayer.nfl_team.is_not(None)
        )
    ).scalars():
        ids.setdefault(norm_name(sp.name), set()).add(int(sp.espn_id))
    for pid, name in roster_names.items():
        ids.setdefault(norm_name(name), set()).add(int(pid))
    return {k: next(iter(v)) for k, v in ids.items() if len(v) == 1}


def resolve_player_ids(items: list[Item], index: dict[str, int]) -> int:
    """Feeds that name players in text rather than ids get an ESPN id when the name is unique."""
    from front_office.analysis.intel import norm_name

    n = 0
    for it in items:
        if it.player_ids or not (it.meta or {}).get("player"):
            continue
        pid = index.get(norm_name(it.meta["player"]))
        if pid:
            it.player_ids = [pid]
            n += 1
    return n


def active_candidate_ids(session: Session) -> set[int]:
    now = datetime.now(UTC)
    return {
        c.player_id
        for c in session.execute(select(Candidate).where(Candidate.expires_at > now)).scalars()
    }


def ingest_all(kickoff_window: bool = False) -> dict[str, Any]:
    """One pass: NFL feed, per-player news for rostered players, league transactions, trending."""
    settings = get_settings()
    http = httpx.Client(timeout=20)
    stats: dict[str, Any] = {"new": 0, "in_scope": 0}
    try:  # its own transaction, so its thousands of rows are released before the news pass
        with session_scope() as session:
            stats["sleeper_dump"] = refresh_sleeper_dump(session, http)
    except Exception as e:  # noqa: BLE001
        log.warning("sleeper dump failed: %s", e)
    with session_scope() as session:
        try:
            stats["trending_new"] = trending_candidates(session, http)
        except Exception as e:  # noqa: BLE001
            log.warning("trending failed: %s", e)
        rostered = rostered_player_ids(session)
        candidates = active_candidate_ids(session)
        names = {
            p.espn_id: p.name
            for p in session.execute(
                select(Player).where(Player.espn_id.in_(list(rostered)))
            ).scalars()
        }

        items: list[Item] = []
        counts: dict[str, int] = {}
        try:
            got = espn_nfl_news(http)
            counts["espn_nfl"] = len(got)
            items += got
        except Exception as e:  # noqa: BLE001
            log.warning("espn nfl news failed: %r", e)
        try:
            got = fantasypros_news(http)
            counts["fantasypros"] = len(got)
            items += got
        except Exception as e:  # noqa: BLE001
            log.warning("fantasypros news failed: %r", e)
        player_items = 0
        player_fail = 0
        for pid in list(rostered):
            try:
                got = espn_player_news(http, pid, limit=3)
                player_items += len(got)
                items += got
            except Exception as e:  # noqa: BLE001
                player_fail += 1
                if player_fail <= 2:
                    log.warning("player news %s failed: %r", pid, e)
        counts["espn_player"] = player_items
        counts["espn_player_failures"] = player_fail
        counts["rostered"] = len(rostered)
        seen_leagues: set[int] = set()
        roster_names_all: dict[int, str] = {}
        for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
            if team.league_id in seen_leagues:
                continue
            seen_leagues.add(team.league_id)
            account = session.get(EspnAccount, team.account_id)
            try:
                cookies = espn_cookies(session, Vault(settings.secret_key), account.name)
                reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
                payload = reads.league(
                    team.league_id, views=("mSettings", "mTransactions2", "mTeam", "mRoster")
                )
                team_names = {t["id"]: team_display_name(t) for t in payload.get("teams", [])}
                player_names = dict(names)
                for t in payload.get("teams", []):
                    for e in t.get("roster", {}).get("entries", []):
                        p = e["playerPoolEntry"]["player"]
                        player_names[int(e["playerId"])] = p.get("fullName", str(e["playerId"]))
                roster_names_all.update(player_names)
                items += league_transactions(payload, team_names, player_names)
                try:  # the top of the pool by ownership: ids for the players a feed might name
                    for e in reads.free_agents(
                        team.league_id, int(payload["scoringPeriodId"]), None, limit=300
                    ):
                        q = e["player"]
                        roster_names_all[int(q["id"])] = q.get("fullName", str(q["id"]))
                except Exception as e:  # noqa: BLE001
                    log.warning("pool names failed: %s", e)
            except Exception as e:  # noqa: BLE001
                log.warning("league transactions failed: %s", e)

        counts["names_resolved"] = resolve_player_ids(items, name_index(session, roster_names_all))
        new_rows = store_items(session, items)
        stats["new"] = len(new_rows)
        stats["fetched"] = {**counts, "total": len(items)}
        scoped_ids = []
        for row in new_rows:
            scope = in_scope(row, rostered, candidates)
            row.triage = {**(row.triage or {}), "scope": scope}
            if scope["reason"]:
                scoped_ids.append(row.id)
        stats["in_scope"] = len(scoped_ids)
        if scoped_ids:
            from front_office.jobs.queue import NORMAL, URGENT, enqueue

            enqueue(
                session,
                "scout_triage",
                {"news_ids": scoped_ids},
                idempotency_key=f"scout_triage:{min(scoped_ids)}-{max(scoped_ids)}",
                priority=URGENT if kickoff_window else NORMAL,
            )
    return stats
