"""Projection contract (DESIGN 7): ESPN league-scoped points bound to settings and snapshot."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from front_office.agents.context import PRO_TEAMS
from front_office.db.models import LeagueSnapshot, Projection
from front_office.espn.snapshot import POSITION_LABELS

BENCH, IR = 20, 21
UNPLAYABLE_TAGS = ("OUT", "INJURY_RESERVE", "SUSPENSION")


@dataclass
class RosterPlayer:
    player_id: int
    name: str
    position: str
    nfl_team: str
    slot: int
    eligible_slots: list[int]
    projection: float | None  # None means missing, never zero
    injury_status: str
    lineup_locked: bool
    kickoff: datetime | None = None
    roster_locked: bool = False
    # (D62) His NFL team has no game this period (mark_byes). A bye is a sure zero, not a
    # missing number: the projection stays as ESPN sent it, and he is not playable.
    on_bye: bool = False
    # (D62) Set by news.verdicts.apply_to_players when the research, not ESPN, has him OUT:
    # {"reason", "as_of"}, so a card can say where the OUT came from.
    research_out: dict[str, Any] | None = None

    @property
    def playable(self) -> bool:
        return (
            self.injury_status not in UNPLAYABLE_TAGS
            and self.slot != IR
            and not self.on_bye
            and self.nfl_team != "FA"
        )


def mark_byes(players: list[RosterPlayer], bye_teams: set[str]) -> list[RosterPlayer]:
    """Mark the players whose NFL team is on bye (D62) and return them. Only a player ESPN gives
    no positive projection this week: a wrong schedule or a scoreboard abbreviation that does
    not match can then never bench a player ESPN projects. The projection is left alone, so a
    missing one is still stored as missing (DESIGN 7)."""
    marked = []
    for p in players:
        if p.nfl_team in bye_teams and not (p.projection or 0) > 0:
            p.on_bye = True
            marked.append(p)
    return marked


def _weekly_projection(player: dict[str, Any], season: int, period: int) -> float | None:
    for r in player.get("stats", []):
        if (
            r.get("statSourceId") == 1
            and r.get("statSplitTypeId") == 1
            and r.get("seasonId") == season
            and r.get("scoringPeriodId") == period
        ):
            v = r.get("appliedTotal")
            return float(v) if isinstance(v, int | float) else None
    return None


def roster_players(payload: dict[str, Any], espn_team_id: int) -> list[RosterPlayer]:
    season = int(payload["seasonId"])
    period = int(payload["scoringPeriodId"])
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    out = []
    for e in team["roster"]["entries"]:
        pe = e["playerPoolEntry"]
        p = pe["player"]
        out.append(
            RosterPlayer(
                player_id=int(p["id"]),
                name=p.get("fullName", str(p["id"])),
                position=POSITION_LABELS.get(p.get("defaultPositionId"), "?"),
                nfl_team=PRO_TEAMS.get(p.get("proTeamId"), "?"),
                slot=int(e["lineupSlotId"]),
                eligible_slots=[int(s) for s in p.get("eligibleSlots", [])],
                projection=_weekly_projection(p, season, period),
                injury_status=p.get("injuryStatus", "ACTIVE") or "ACTIVE",
                lineup_locked=bool(pe.get("lineupLocked")),
                roster_locked=bool(pe.get("rosterLocked")),
            )
        )
    return out


def store_projections(
    session: Session, snap: LeagueSnapshot, players: list[RosterPlayer]
) -> list[int]:
    """One row per rostered player for this snapshot. Never overwrites earlier rows."""
    ids = []
    for rp in players:
        row = Projection(
            player_id=rp.player_id,
            team_id=snap.team_id,
            season=snap.season,
            scoring_period=snap.scoring_period,
            settings_hash=snap.settings_hash,
            snapshot_id=snap.id,
            source="espn",
            points_league=rp.projection,
            horizon="week",
            is_missing=rp.projection is None,
        )
        session.add(row)
        session.flush()
        ids.append(row.id)
    return ids
