"""GM notes: what the staff noticed and intends to do. One team, a few lines, no decision asked.

News that names no player on our rosters (a role opening elsewhere, a rival's move, a player we
watch) has no team channel; its note goes to #front-office, where cross-team things go (D47, D58).
It sees each team's starters, who rosters each player the news says benefits (only a free agent
can be added), and what #front-office already showed, so the same story is not posted twice.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from sqlalchemy import select

from front_office.agents.base import (
    REPO_ROOT,
    compact_json,
    load_prompt,
    role_model,
    run_recorded,
    web_search,
)
from front_office.agents.context import roster_context
from front_office.analysis.intel import norm_name
from front_office.chat.cards import log_channel_post
from front_office.chat.surface import post_message
from front_office.db.models import LeagueSnapshot, NewsItem, Team
from front_office.db.session import get_setting, session_scope
from front_office.projections.ingest import BENCH, IR, roster_players
from front_office.settings import get_settings

NOTE_INSTRUCTIONS = (
    "\n\nYou are writing a short note to the owner about news the Scout flagged. Say what it "
    "means for this team and what you intend to do. Only claim an action you can take now, which "
    "is a lineup change. Roster adds and drops are proposals for later: say 'I want to', not "
    "'I am'. If nothing changes what we should do, set worth_telling false. A confirmation that "
    "nothing changed (active as expected, role unchanged) is not worth telling."
)

LEAGUE_NOTE_INSTRUCTIONS = (
    "\n\nThis news is not about a player on our rosters, so the note goes to #front-office, not "
    "a team channel. our_teams lists each team's starters (with ESPN's tag when not active). "
    "beneficiaries says who rosters each player the news says benefits: only a free agent can be "
    "added. Say who benefits and whether a free agent among them would start for one of our teams. "
    "recent_posts is what #front-office already showed: if it covers this story, set "
    "worth_telling false. You cannot change a lineup from here: intent is consider_add (a free "
    "agent only), watch or none."
)
RECENT_POSTS = 8

QUIET_INTENTS = ("watch", "none")


def bench_only_no_action(intent: str, named: set[int], benched: set[int]) -> bool:
    """A note that intends nothing about players who are all on our bench or IR says nothing the
    owner can use; the prompt asks the model to stay quiet, and this holds when it does not."""
    return intent in QUIET_INTENTS and bool(named) and named <= benched


class Note(BaseModel):
    worth_telling: bool = Field(description="false if nothing here changes what we should do")
    headline: str = Field(description="one line under 16 words")
    bullets: list[str] = Field(
        max_length=3, description="each under 16 words: fact, so-what, intent"
    )
    intent: str = Field(
        description="one of: watch | propose_lineup | consider_add | consider_drop | none"
    )


def _noted_for(row: NewsItem, team_id: int) -> bool:
    """One story can matter to both teams (each rosters a player it helps): each gets its note.
    Rows noted before notes were tracked per team count as noted for everyone."""
    triage = row.triage or {}
    teams = triage.get("notified_teams")
    return team_id in teams if teams is not None else bool(triage.get("notified_at"))


def _latest_snapshots(session) -> list[tuple[Team, LeagueSnapshot]]:
    out = []
    for team in session.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
        snap = session.execute(
            select(LeagueSnapshot)
            .where(LeagueSnapshot.team_id == team.id)
            .order_by(LeagueSnapshot.taken_at.desc())
            .limit(1)
        ).scalar_one_or_none()
        if snap:
            out.append((team, snap))
    return out


def our_starters(session) -> list[dict[str, Any]]:
    """Each team's starters by position, names only, with ESPN's tag when not active: enough to
    say whether a player would start."""
    out = []
    for team, snap in _latest_snapshots(session):
        starters: dict[str, list[str]] = {}
        for p in roster_players(snap.payload, team.espn_team_id):
            if p.slot not in (BENCH, IR):
                tag = "" if p.injury_status == "ACTIVE" else f" ({p.injury_status})"
                starters.setdefault(p.position, []).append(p.name + tag)
        out.append({"team": team.team_name, "starters": starters})
    return out


def beneficiaries(session, names: list[str]) -> list[dict[str, str]]:
    """Who rosters each named player in our leagues: one of our teams, a rival, or nobody.

    A name is resolved to one player first: by league rosters and Sleeper's ESPN-mapped players,
    then by Sleeper's active players whatever their mapping (Sleeper maps only a quarter of them
    to ESPN ids, and an unmapped backup is the usual beneficiary). It is a free agent only when no
    league roster has a player with the same last name on the same NFL team; anything else is
    'not matched', never 'free agent', so no note pitches adding a player someone already has
    under another spelling."""
    from front_office.agents.context import PRO_TEAMS
    from front_office.analysis.intel import SLEEPER_TEAM
    from front_office.db.models import SleeperPlayer
    from front_office.news.ingest import name_index

    owners: dict[int, list[str]] = {}
    roster_names: dict[int, str] = {}
    rostered_at: set[tuple[str, str]] = set()  # (last name, NFL team) on any league roster
    leagues = set()
    for team, snap in _latest_snapshots(session):
        if team.league_id in leagues:
            continue
        leagues.add(team.league_id)
        ours = {
            t.espn_team_id: t.team_name
            for t in session.execute(select(Team).where(Team.league_id == team.league_id)).scalars()
        }
        for t in snap.payload.get("teams", []):
            label = f"{ours[t['id']]} (ours)" if t["id"] in ours else (t.get("name") or "a rival")
            for e in t.get("roster", {}).get("entries", []):
                pid, player = int(e["playerId"]), e["playerPoolEntry"]["player"]
                owners.setdefault(pid, []).append(label)
                roster_names[pid] = player.get("fullName") or ""
                last = (norm_name(roster_names[pid]).split() or [""])[-1]
                rostered_at.add((last, PRO_TEAMS.get(player.get("proTeamId"), "")))
    index = name_index(session, roster_names)
    sleeper: dict[str, list[str]] = {}
    for sp in session.execute(
        select(SleeperPlayer).where(SleeperPlayer.nfl_team.is_not(None))
    ).scalars():
        sleeper.setdefault(norm_name(sp.name), []).append(
            SLEEPER_TEAM.get(sp.nfl_team, sp.nfl_team)
        )
    out = []
    for n in dict.fromkeys(names):
        key = norm_name(n)
        pid = index.get(key)
        teams = sleeper.get(key, [])
        if pid is not None:
            who = ", ".join(owners.get(pid, [])) or "free agent"
        elif len(teams) == 1 and ((key.split() or [""])[-1], teams[0]) not in rostered_at:
            who = "free agent"
        else:
            who = "not matched to one player: check before adding"
        out.append({"name": n, "rostered_by": who})
    return out


def gm_notes(team_id: int, news_ids: list[int]) -> dict[str, Any]:
    settings = get_settings()
    with session_scope() as session:
        team = session.get(Team, team_id) if team_id else None
        rows = session.execute(select(NewsItem).where(NewsItem.id.in_(news_ids))).scalars().all()
        already = [r for r in rows if _noted_for(r, team_id)]
        rows = [r for r in rows if r not in already]
        if not rows:
            return {"posted": False, "reason": "already notified"}
        items = [
            {
                "headline": r.headline,
                "summary": (r.triage or {}).get("verdict", {}).get("summary"),
                "severity": (r.triage or {}).get("verdict", {}).get("severity"),
                "opportunity_for": (r.triage or {}).get("verdict", {}).get("opportunity_for"),
                "published": r.published_at.isoformat() if r.published_at else None,
                "source": r.source,
            }
            for r in rows
        ]
        ctx: dict[str, Any] = {"news": items}
        named = {int(pid) for r in rows for pid in (r.player_ids or [])}
        benched: set[int] = set()
        channel_id = None
        if team:
            snap = session.execute(
                select(LeagueSnapshot)
                .where(LeagueSnapshot.team_id == team.id)
                .order_by(LeagueSnapshot.taken_at.desc())
                .limit(1)
            ).scalar_one()
            ctx["team"] = roster_context(snap.payload, team.espn_team_id)
            benched = {
                p.player_id
                for p in roster_players(snap.payload, team.espn_team_id)
                if p.slot in (BENCH, IR)
            }
            ctx["playbook"] = (REPO_ROOT / "playbook" / f"{team.slug}.md").read_text()[:6000]
            channel_id = team.discord_channel_id
        else:
            front_office = get_setting(session, "discord:channel:front-office")
            channel_id = int(front_office) if front_office else None
            ctx["our_teams"] = our_starters(session)
            ctx["beneficiaries"] = beneficiaries(
                session, [n for item in items for n in (item["opportunity_for"] or [])]
            )
            ctx["recent_posts"] = [
                {"at": e.get("at"), "text": e.get("text")}
                for e in get_setting(session, f"channel_log:{channel_id}", [])[-RECENT_POSTS:]
            ]
        row_ids = [r.id for r in rows]

    instructions, prompt_hash = load_prompt("gm")
    model, ms = role_model("gm_notes")
    agent = Agent(
        model,
        output_type=Note,
        instructions=instructions + NOTE_INSTRUCTIONS + ("" if team else LEAGUE_NOTE_INSTRUCTIONS),
        capabilities=[web_search(max_uses=3)],
    )
    prompt = "NEWS AND CONTEXT:\n" + compact_json(ctx)
    note, report_id = run_recorded(
        "gm_notes",
        agent,
        prompt,
        team_id=team_id or None,
        stage="note",
        prompt_hash=prompt_hash,
        input_ref={"news_ids": row_ids},
        model_settings=ms,
    )

    quiet = note.worth_telling and bench_only_no_action(note.intent, named, benched)
    with session_scope() as session:
        for rid in row_ids:
            r = session.get(NewsItem, rid)
            r.triage = {
                **(r.triage or {}),
                "notified_teams": sorted(
                    set((r.triage or {}).get("notified_teams") or []) | {team_id}
                ),
                "notified_at": datetime.now(UTC).isoformat(),
                "note_report_id": report_id,
                "worth_telling": note.worth_telling and not quiet,
                **({"suppressed": "bench, no action"} if quiet else {}),
            }
        if note.worth_telling and note.intent == "propose_lineup" and team:
            from front_office.jobs.queue import URGENT, enqueue

            enqueue(
                session,
                "lineup_proposal",
                {"slug": team.slug, "scheduled": False},
                idempotency_key=f"lineup_proposal:{team.slug}:note-{report_id}",
                priority=URGENT,
            )
    if note.worth_telling and not quiet and channel_id and settings.discord_bot_token:
        text = f"**{note.headline}**\n" + "\n".join(f"• {b}" for b in note.bullets[:3])
        if note.intent == "propose_lineup" and team:
            text += "\nA lineup card follows if the numbers agree."
        elif note.intent in ("consider_add", "consider_drop"):
            text += (
                "\nRoster moves go through the Personnel Director; a card follows if it's worth it."
            )
        post_message(settings.discord_bot_token, channel_id, text, role="gm")
        log_channel_post(channel_id, text)
        return {"posted": True, "intent": note.intent, "report_id": report_id}
    if quiet:
        return {"posted": False, "intent": note.intent, "reason": "bench, no action"}
    return {"posted": False, "intent": note.intent, "worth_telling": note.worth_telling}
