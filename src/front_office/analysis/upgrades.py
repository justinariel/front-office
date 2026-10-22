"""Upgrade scan: every available player against our roster, with the drop and its cost stated."""

from __future__ import annotations

import logging
from typing import Any

from front_office.agents.context import PRO_TEAMS
from front_office.analysis.intel import norm_name
from front_office.espn.reads import EspnReadClient
from front_office.espn.snapshot import POSITION_LABELS
from front_office.projections.ingest import BENCH, IR, roster_players

log = logging.getLogger(__name__)

SLOT_FOR = {"QB": 0, "RB": 2, "WR": 4, "TE": 6, "K": 17, "D/ST": 16}
FLEX_POS = {"RB", "WR", "TE"}
# Doctrine thresholds: a bench-spot upgrade must be worth it for the season, or clearly this week.
MIN_SEASON_GAIN = 10.0
MIN_WEEK_GAIN = 3.0


def _proj(player: dict[str, Any], season: int, period: int) -> tuple[float | None, float | None]:
    wk = ssn = None
    for r in player.get("stats", []):
        if r.get("statSourceId") != 1 or r.get("seasonId") != season:
            continue
        v = r.get("appliedTotal")
        if not isinstance(v, int | float):
            continue
        if r.get("statSplitTypeId") == 1 and r.get("scoringPeriodId") == period:
            wk = float(v)
        elif r.get("statSplitTypeId") == 0:
            ssn = float(v)
    return wk, ssn


def clears_waivers_likelihood(pct_owned: float | None) -> str:
    if pct_owned is None:
        return "unknown"
    if pct_owned < 40:
        return "likely clears"
    if pct_owned < 70:
        return "coin flip"
    return "will be claimed"


# A drop a rival is likely to claim costs more than his projection: he is not coming back.
CLAIM_PREMIUM = {"will be claimed": 30, "coin flip": 15}


def drop_cost(season: float, pct_owned: float | None) -> float:
    """What dropping a player gives up: his season projection, plus a premium when he is
    unlikely to clear waivers back to us. The scan and the zero-slot drop share it (D62)."""
    return season + CLAIM_PREMIUM.get(clears_waivers_likelihood(pct_owned), 0)


def scan(
    reads: EspnReadClient,
    payload: dict[str, Any],
    league_id: int,
    espn_team_id: int,
    per_position: int = 12,
    intel: Any | None = None,
    extra: dict[int | str, str] | None = None,
) -> dict[str, Any]:
    """Candidates come from four directions: projection upgrades, handcuffs, and (via `extra`)
    trending adds and players the Scout flagged in the news. `intel` attaches each candidate's
    usage, depth chart, age, schedule, and game environment so the decision is not a projection
    delta."""
    season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
    ours = roster_players(payload, espn_team_id)
    my_entries = {
        e["playerId"]: e
        for e in next(t for t in payload["teams"] if t["id"] == espn_team_id)["roster"]["entries"]
    }

    def my_season(pid: int) -> float:
        _, s = _proj(my_entries[pid]["playerPoolEntry"]["player"], season, period)
        return s or 0.0

    def my_owned(pid: int) -> float | None:
        return (my_entries[pid]["playerPoolEntry"]["player"].get("ownership") or {}).get(
            "percentOwned"
        )

    opportunities = []
    raw_players: dict[str, dict[str, Any]] = {}
    bench_all = [p for p in ours if p.slot == BENCH and p.position not in ("K", "D/ST")]
    drop_candidates = []
    for p in sorted(bench_all, key=lambda p: my_season(p.player_id))[:4]:
        row = {
            "name": p.name,
            "position": p.position,
            "season": round(my_season(p.player_id), 1),
            "pct_owned": my_owned(p.player_id),
            "recoverable": clears_waivers_likelihood(my_owned(p.player_id)),
        }
        if intel is not None:
            row["intel"] = intel.profile(my_entries[p.player_id]["playerPoolEntry"]["player"])
        drop_candidates.append(row)
    for pos, slot in SLOT_FOR.items():
        pool = reads.free_agents(league_id, period, [slot], limit=per_position)
        our_pos = [p for p in ours if p.position == pos and p.slot != IR]
        starters = [p for p in our_pos if p.slot != BENCH]
        worst_starter_week = min((p.projection or 0.0 for p in starters), default=None)
        single_slot = pos not in FLEX_POS  # QB, K, D/ST: a backup has no lineup value
        # drop candidate: lowest season value on the bench, preferring one we could get back
        drop_pool = [p for p in ours if p.slot == BENCH and p.position not in ("K", "D/ST")]

        def cost(p):
            return drop_cost(my_season(p.player_id), my_owned(p.player_id))

        drop = min(drop_pool, key=cost, default=None)
        starter_season = max((my_season(p.player_id) for p in starters), default=0.0)
        for e in pool:
            q = e["player"]
            wk, ssn = _proj(q, season, period)
            if ssn is None:
                continue
            own = (q.get("ownership") or {}).get("percentOwned")
            week_gain = (wk or 0.0) - (
                worst_starter_week if worst_starter_week is not None else 0.0
            )
            if single_slot:
                season_gain = ssn - starter_season  # a backup QB/K/DST has no lineup value
            else:
                season_gain = ssn - (my_season(drop.player_id) if drop else 0.0)
            if season_gain < MIN_SEASON_GAIN and week_gain < MIN_WEEK_GAIN:
                continue
            opportunities.append(
                {
                    "add": q.get("fullName"),
                    "position": pos,
                    "nfl_team": PRO_TEAMS.get(q.get("proTeamId")),
                    "status": e.get("status"),
                    "injury": q.get("injuryStatus"),
                    "add_week": round(wk, 1) if wk is not None else None,
                    "add_season": round(ssn, 1),
                    "pct_owned": own,
                    "drop": drop.name if drop else None,
                    "drop_season": round(my_season(drop.player_id), 1) if drop else None,
                    "drop_pct_owned": my_owned(drop.player_id) if drop else None,
                    "drop_recoverable": clears_waivers_likelihood(my_owned(drop.player_id))
                    if drop
                    else None,
                    "season_gain": round(season_gain, 1),
                    "week_gain_vs_worst_starter": round(week_gain, 1),
                    "outlook": (q.get("seasonOutlook") or "")[:200],
                    "why_flagged": "projection",
                }
            )
            raw_players[q.get("fullName")] = q
    # Handcuffs: insurance value the projection does not show. Flag FA backs on the same NFL team
    # as our top two backs, against the lowest-value bench player of any position.
    top_backs = sorted(
        (p for p in ours if p.position == "RB" and p.slot != IR),
        key=lambda p: -my_season(p.player_id),
    )[:2]
    bench_any = [p for p in ours if p.slot == BENCH and p.position not in ("K", "D/ST")]
    cheapest = min(bench_any, key=lambda p: my_season(p.player_id), default=None)
    if top_backs:
        pool = reads.free_agents(league_id, period, [SLOT_FOR["RB"]], limit=40)
        for e in pool:
            q = e["player"]
            team_abbr = PRO_TEAMS.get(q.get("proTeamId"))
            for back in top_backs:
                if team_abbr == back.nfl_team and q.get("fullName") != back.name:
                    wk, ssn = _proj(q, season, period)
                    own = (q.get("ownership") or {}).get("percentOwned")
                    opportunities.append(
                        {
                            "add": q.get("fullName"),
                            "position": "RB",
                            "nfl_team": team_abbr,
                            "status": e.get("status"),
                            "injury": q.get("injuryStatus"),
                            "add_week": round(wk, 1) if wk is not None else None,
                            "add_season": round(ssn, 1) if ssn is not None else None,
                            "pct_owned": own,
                            "handcuff_to": back.name,
                            "drop": cheapest.name if cheapest else None,
                            "drop_season": round(my_season(cheapest.player_id), 1)
                            if cheapest
                            else None,
                            "drop_pct_owned": my_owned(cheapest.player_id) if cheapest else None,
                            "drop_recoverable": clears_waivers_likelihood(
                                my_owned(cheapest.player_id)
                            )
                            if cheapest
                            else None,
                            "season_gain": round(
                                (ssn or 0.0) - (my_season(cheapest.player_id) if cheapest else 0.0),
                                1,
                            ),
                            "week_gain_vs_worst_starter": None,
                            "outlook": (q.get("seasonOutlook") or "")[:200],
                            "why_flagged": "handcuff",
                        }
                    )
                    raw_players[q.get("fullName")] = q
    # Watchlist: trending adds and news-flagged players, whatever their projection says. These are
    # the candidates a projection scan cannot see: a role change lands here before the numbers move.
    seen = {o["add"] for o in opportunities}
    my_ids = {p.player_id for p in ours}
    my_names = {norm_name(p.name) for p in ours}
    watch: dict[int, str] = {}
    watch_names: dict[str, str] = {}
    for key, why in (extra or {}).items():
        if isinstance(key, int) or str(key).isdigit():
            if int(key) not in my_ids:
                watch[int(key)] = why
        elif norm_name(str(key)) not in my_names:
            watch_names[norm_name(str(key))] = why
    starter_by_pos = {
        pos: max(
            (
                my_season(p.player_id)
                for p in ours
                if p.position == pos and p.slot not in (BENCH, IR)
            ),
            default=0.0,
        )
        for pos in SLOT_FOR
    }
    entries: list[dict[str, Any]] = []
    if watch:
        try:
            entries = reads.player_entries(league_id, period, list(watch)[:20])
        except Exception as e:  # noqa: BLE001
            log.warning("watchlist lookup failed: %r", e)
    if watch_names:
        try:
            for e in reads.free_agents(league_id, period, None, limit=300):
                key = norm_name(e["player"].get("fullName"))
                if key in watch_names and int(e["player"]["id"]) not in watch:
                    watch[int(e["player"]["id"])] = watch_names[key]
                    entries.append(e)
        except Exception as e:  # noqa: BLE001
            log.warning("watchlist name lookup failed: %r", e)
    if entries:
        for e in entries:
            q = e["player"]
            pos = POSITION_LABELS.get(q.get("defaultPositionId"))
            if e.get("status") not in ("FREEAGENT", "WAIVERS") or q.get("fullName") in seen:
                continue
            if pos not in SLOT_FOR or pos in ("K", "D/ST"):
                continue
            wk, ssn = _proj(q, season, period)
            drop_season = my_season(cheapest.player_id) if cheapest else 0.0
            # a backup QB/K/DST has no lineup value: his gain is against our starter
            baseline = starter_by_pos[pos] if pos not in FLEX_POS else drop_season
            opportunities.append(
                {
                    "add": q.get("fullName"),
                    "position": pos,
                    "nfl_team": PRO_TEAMS.get(q.get("proTeamId")),
                    "status": e.get("status"),
                    "injury": q.get("injuryStatus"),
                    "add_week": round(wk, 1) if wk is not None else None,
                    "add_season": round(ssn, 1) if ssn is not None else None,
                    "pct_owned": (q.get("ownership") or {}).get("percentOwned"),
                    "drop": cheapest.name if cheapest else None,
                    "drop_season": round(drop_season, 1) if cheapest else None,
                    "drop_pct_owned": my_owned(cheapest.player_id) if cheapest else None,
                    "drop_recoverable": clears_waivers_likelihood(my_owned(cheapest.player_id))
                    if cheapest
                    else None,
                    "season_gain": round((ssn or 0.0) - baseline, 1),
                    "week_gain_vs_worst_starter": None,
                    "outlook": (q.get("seasonOutlook") or "")[:200],
                    "why_flagged": watch[int(q["id"])],
                }
            )
            raw_players[q.get("fullName")] = q
    if intel is not None:
        for o in opportunities:
            q = raw_players.get(o["add"])
            if q is not None:
                o["intel"] = intel.profile(q)
                depth = o["intel"].get("depth_chart") or ""
                if depth.endswith("1") and o["why_flagged"] == "projection":
                    o["why_flagged"] = "projection, depth-chart starter"

    def rank(o: dict[str, Any]) -> tuple:
        why = o.get("why_flagged") or ""
        bucket = 0 if why == "handcuff" else (1 if why.startswith(("news", "trending")) else 2)
        return (bucket, -o["season_gain"], -(o["week_gain_vs_worst_starter"] or 0))

    opportunities.sort(key=rank)
    return {
        "week": period,
        "thresholds": {"season_gain": MIN_SEASON_GAIN, "week_gain": MIN_WEEK_GAIN},
        "opportunities": opportunities[:14],
        "drop_candidates": drop_candidates,
        "note": (
            "drop_recoverable estimates whether a dropped player clears waivers back to us; "
            "why_flagged says which direction a candidate came from (projection, handcuff, "
            "trending, news); intel carries usage, depth chart, age, schedule, and this week's game"
        ),
    }
