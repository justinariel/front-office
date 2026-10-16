"""League news reaches #front-office; the research sweep stops repeating itself; an "out" verdict
gives way when ESPN activates the player (D58)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from front_office.db.models import (
    Approval,
    Candidate,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    NewsItem,
    Projection,
    Proposal,
    Setting,
    SleeperPlayer,
    Team,
)
from front_office.db.session import session_scope, set_setting
from front_office.news import research, verdicts
from front_office.projections.ingest import RosterPlayer

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)
# Fixture roster for ESPN team 1, scoring period 2, no projections: Quarterback One (KC, ACTIVE,
# starter), Runner Two (CHI, QUESTIONABLE, starter), Bench Three (DEN, OUT, bench).
QB, RB, WR = 1001, 1002, 1003
CLEANUP = (Job, Execution, Approval, Proposal, Projection, Candidate, NewsItem, LeagueSnapshot)


@pytest.fixture
def league(engine):
    def clean():
        with session_scope() as s:
            for model in CLEANUP:
                s.execute(delete(model))
            s.execute(delete(Team))
            s.execute(delete(SleeperPlayer).where(SleeperPlayer.sleeper_id.like("t-%")))
            s.execute(delete(EspnAccount))
            s.execute(
                delete(Setting).where(
                    Setting.key.like("pro_schedule:%")
                    | Setting.key.in_(("discord:channel:front-office",))
                    | Setting.key.like("channel_log:%")
                )
            )

    clean()
    with session_scope() as s:
        acct = EspnAccount(name="n", secret_ref="espn:n")
        s.add(acct)
        s.flush()
        team = Team(
            slug="mambas",  # a team note reads playbook/mambas.md
            league_id=1,
            espn_team_id=1,
            team_name="Good Locker Room Guy",
            account_id=acct.id,
            validated_at=datetime.now(UTC),
            discord_channel_id=777,
        )
        s.add(team)
        s.flush()
        s.add(
            LeagueSnapshot(
                team_id=team.id,
                season=2026,
                scoring_period=2,
                payload=copy.deepcopy(FIXTURE),
                content_hash="nf",
                settings_hash="s",
            )
        )
        team_id = team.id
    yield team_id
    clean()


def _bye(team: str, week: int) -> None:
    with session_scope() as s:
        set_setting(
            s,
            "pro_schedule:v2:2026",
            {"at": datetime.now(UTC).isoformat(), "value": {team: {"bye": week, "opponents": {}}}},
        )


def _verdict(pid: int, availability: str, *, days_ago: float = 0, **meta) -> None:
    with session_scope() as s:
        s.add(
            NewsItem(
                source="web_research",
                source_id=f"{pid}:t{days_ago}",
                fetched_at=datetime.now(UTC) - timedelta(days=days_ago),
                headline=f"Research: {pid} is {availability}",
                player_ids=[pid],
                content_hash=f"h{pid}{availability}{days_ago}",
                triage={"meta": {"availability": availability, **meta}},
            )
        )


def _flagged() -> set[int]:
    with session_scope() as s:
        return {row[0] for row in research.flagged_players(s)}


def test_a_healthy_player_on_bye_is_not_researched_an_injured_one_is(league):
    _bye("KC", 7)
    assert _flagged() == {QB, RB, WR}, "no projection and a game this week: worth a look"
    _bye("KC", 2)
    assert _flagged() == {RB, WR}, "no projection only because KC is on bye"
    _bye("CHI", 2)
    assert RB in _flagged(), "an injury tag is checked in the bye week too"


def test_a_player_still_benched_by_a_verdict_is_checked_again(league):
    _bye("KC", 2)
    _verdict(QB, "out", days_ago=2, espn_status="ACTIVE")
    assert QB in _flagged(), "ESPN says active, the research says out: look again"


def test_an_out_verdict_gives_way_when_espn_activates_the_player(monkeypatch):
    def player(pid, status):
        return RosterPlayer(pid, f"P{pid}", "RB", "GB", 2, [2, 20], 12.0, status, False)

    found = {
        1: {"availability": "out", "espn_status": "OUT"},  # since activated by ESPN
        2: {"availability": "suspended", "espn_status": "ACTIVE"},  # ESPN behind the news
        3: {"availability": "out"},  # stored before the tag was recorded
        4: {"availability": "out", "espn_status": "QUESTIONABLE"},  # no better than then
    }
    monkeypatch.setattr(verdicts, "latest_verdicts", lambda s, ids, days=7: found)
    players = [
        player(1, "ACTIVE"),
        player(2, "ACTIVE"),
        player(3, "DAY_TO_DAY"),
        player(4, "DAY_TO_DAY"),
    ]
    changed = verdicts.apply_to_players(None, players)
    assert [c["player"] for c in changed] == ["P2", "P3", "P4"]
    assert [p.injury_status for p in players] == ["ACTIVE", "OUT", "OUT", "OUT"]


def test_an_unchanged_verdict_is_kept_but_not_triaged_again(league, monkeypatch):
    _bye("KC", 2)
    _verdict(RB, "questionable", days_ago=2, reason="Hamstring.", expected_return="Week 3")
    answers = {
        "Runner Two": research.Availability(
            availability="Questionable",
            reason="hamstring",
            expected_return="week 3",
            summary="Limited Wednesday.",
        ),
        "Bench Three": research.Availability(
            availability="out", reason="ankle", expected_return="unknown", summary="Ruled out."
        ),
    }
    monkeypatch.setattr(research, "_agent", lambda: (None, None, "h"))
    monkeypatch.setattr(
        research,
        "run_recorded",
        lambda role, agent, prompt, **k: (answers[prompt.split(" (")[0][8:]], None),
    )
    assert research.research_flagged() == {"researched": 2, "stored": 1, "unchanged": 1}
    with session_scope() as s:
        rows = {
            r.player_ids[0]: r
            for r in s.execute(
                select(NewsItem).where(NewsItem.source == "web_research", NewsItem.id.isnot(None))
            ).scalars()
            if r.fetched_at > datetime.now(UTC) - timedelta(hours=1)
        }
        assert rows[RB].triage["meta"]["unchanged"] is True
        assert rows[RB].triage["meta"]["espn_status"] == "QUESTIONABLE"
        assert "unchanged" not in rows[WR].triage["meta"]
        (job,) = s.execute(select(Job).where(Job.kind == "scout_triage")).scalars()
        assert job.payload["news_ids"] == [rows[WR].id], "only the new finding is triaged"


def test_a_note_about_league_news_goes_to_front_office(league, monkeypatch):
    from front_office.agents import notes

    with session_scope() as s:
        set_setting(s, "discord:channel:front-office", 555)
        set_setting(s, "channel_log:555", [{"at": "Sun", "role": "gm", "text": "Earlier story"}])
        s.add(SleeperPlayer(sleeper_id="t-1", espn_id=4242, name="Backup Guy", nfl_team="DEN"))
        item = NewsItem(
            source="espn",
            source_id="n1",
            headline="Starter tears ACL; backup takes over",
            player_ids=[999],
            content_hash="n1",
            triage={
                "verdict": {"severity": "high", "opportunity_for": ["Backup Guy", "Hollywood X"]}
            },
        )
        s.add(item)
        s.flush()
        news_id = item.id
    seen, posts = {}, []
    monkeypatch.setattr(notes, "get_settings", lambda: SimpleNamespace(discord_bot_token="t"))
    monkeypatch.setattr(notes, "role_model", lambda role: (None, None))
    monkeypatch.setattr(notes, "Agent", lambda model, **kw: kw)

    def ran(role, agent, prompt, **k):
        seen.update(agent=agent, prompt=prompt, team_id=k["team_id"])
        return (
            notes.Note(
                worth_telling=True,
                headline="Backup Guy starts now",
                bullets=["Starter is done for the year."],
                intent="propose_lineup",
            ),
            None,
        )

    monkeypatch.setattr(notes, "run_recorded", ran)
    monkeypatch.setattr(
        notes, "post_message", lambda token, cid, text, role: posts.append((cid, text))
    )
    monkeypatch.setattr(notes, "log_channel_post", lambda cid, text: posts.append(("log", cid)))

    out = notes.gm_notes(0, [news_id])
    assert out["posted"] is True and [p[0] for p in posts] == [555, "log"]
    assert "lineup card" not in posts[0][1], "no lineup card can follow a league note"
    assert "#front-office" in seen["agent"]["instructions"] and seen["team_id"] is None
    assert '"our_teams"' in seen["prompt"] and "Runner Two (QUESTIONABLE)" in seen["prompt"]
    assert '{"name":"Backup Guy","rostered_by":"free agent"}' in seen["prompt"]
    assert '{"name":"Hollywood X","rostered_by":"not matched' in seen["prompt"], "not 'free agent'"
    assert "Earlier story" in seen["prompt"], "it sees what #front-office already showed"
    with session_scope() as s:
        assert not s.execute(select(Job).where(Job.kind == "lineup_proposal")).first()


def test_news_that_opens_a_job_for_our_own_player_goes_to_that_team(league, monkeypatch):
    """Denver's starter is hurt and our bench player takes over: the team note can start them,
    and #front-office must not pitch adding a player we already have."""
    from front_office.agents.scout import Triage, TriageBatch
    from front_office.news import triage

    with session_scope() as s:
        item = NewsItem(
            source="espn",
            source_id="n2",
            headline="Denver starter tears ACL; Bench Three takes over",
            player_ids=[999],
            content_hash="n2",
            triage={"scope": {"reason": "nfl", "team_ids": [], "player_ids": [999]}},
        )
        s.add(item)
        s.flush()
        news_id = item.id
    verdict = Triage(
        news_id=news_id,
        severity="high",
        status_change=True,
        opportunity_for=["Bench Three"],
        action_needed=True,
        summary="Bench Three starts.",
    )
    monkeypatch.setattr(triage, "triage", lambda batch: (TriageBatch(items=[verdict]), None))
    assert triage.run_triage([news_id])["notify"] == {league: 1}
    with session_scope() as s:
        (job,) = s.execute(select(Job).where(Job.kind == "gm_notes")).scalars()
        assert job.payload["team_id"] == league


def test_the_staff_is_told_when_espn_has_activated_a_player_research_ruled_out(league):
    from front_office.agents.context import roster_context

    _verdict(QB, "out", days_ago=1, espn_status="OUT", reason="knee")
    _verdict(WR, "out", days_ago=1, espn_status="OUT", reason="ankle")
    stub = SimpleNamespace(profile=lambda player: {})
    with session_scope() as s:
        ctx = roster_context(copy.deepcopy(FIXTURE), 1, session=s, intel=stub)
    rows = {r["name"]: r for r in ctx["roster"]}
    qb, wr = rows["Quarterback One"], rows["Bench Three"]
    assert qb["research"]["superseded_by_espn"] is True
    assert "per research" not in str(qb.get("injury_label")), "ESPN's tag stands"
    assert wr["injury_label"] == "OUT per research: ankle", "still OUT on ESPN: the verdict holds"


def test_the_schedule_is_keyed_by_our_team_abbreviations():
    from front_office.analysis.intel import fetch_pro_schedule

    games = {"7": [{"homeProTeamId": 3, "awayProTeamId": 28}]}
    data = {
        "settings": {
            "proTeams": [
                {"id": 3, "abbrev": "Chi", "byeWeek": 5, "proGamesByScoringPeriod": games},
                {"id": 28, "abbrev": "Wsh", "byeWeek": 12, "proGamesByScoringPeriod": games},
            ]
        }
    }
    http = SimpleNamespace(
        get=lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)
    )
    schedule = fetch_pro_schedule(2026, http)
    assert set(schedule) == {"CHI", "WSH"} and schedule["CHI"]["bye"] == 5
    assert schedule["CHI"]["opponents"] == {7: "vs WSH"}


def test_each_team_gets_its_note_on_a_story_that_helps_both(league, monkeypatch):
    from front_office.agents import notes

    with session_scope() as s:
        legacy = NewsItem(
            source="espn",
            source_id="n4",
            headline="Old story",
            player_ids=[999],
            content_hash="n4",
            triage={"notified_at": "2026-10-01T00:00:00+00:00"},
        )
        s.add_all([legacy])
        s.flush()
        legacy_id = legacy.id
    with session_scope() as s:
        item = NewsItem(
            source="espn",
            source_id="n3",
            headline="Split backfield",
            player_ids=[999],
            content_hash="n3",
            triage={"verdict": {"severity": "high"}},
        )
        s.add(item)
        s.flush()
        news_id = item.id
    ran = []
    monkeypatch.setattr(notes, "get_settings", lambda: SimpleNamespace(discord_bot_token=None))
    monkeypatch.setattr(notes, "role_model", lambda role: (None, None))
    monkeypatch.setattr(notes, "Agent", lambda model, **kw: kw)
    monkeypatch.setattr(
        notes,
        "run_recorded",
        lambda role, agent, prompt, **k: (
            ran.append(k["team_id"])
            or notes.Note(worth_telling=False, headline="h", bullets=[], intent="none"),
            None,
        ),
    )
    notes.gm_notes(league, [news_id])
    notes.gm_notes(0, [news_id])
    assert notes.gm_notes(league, [news_id])["reason"] == "already notified"
    assert ran == [league, None], "the second team is not shut out by the first team's note"
    assert notes.gm_notes(0, [legacy_id])["reason"] == "already notified", "rows from before"


def test_the_gm_lookup_marks_a_verdict_espn_has_overtaken():
    v = {"availability": "out", "espn_status": "OUT", "reason": "knee"}
    assert verdicts.as_seen_by_staff(v, "ACTIVE")["superseded_by_espn"] is True
    assert "superseded_by_espn" not in verdicts.as_seen_by_staff(v, "OUT")
    assert verdicts.as_seen_by_staff(None, "ACTIVE") is None


def test_an_unmapped_backup_is_a_free_agent_unless_a_roster_may_hold_them(league):
    """Sleeper maps few players to ESPN ids; the usual beneficiary is an unmapped backup."""
    from front_office.agents.notes import beneficiaries

    with session_scope() as s:
        s.add_all(
            [
                SleeperPlayer(
                    sleeper_id="t-2", espn_id=None, name="Practice Squad Back", nfl_team="DEN"
                ),
                # ESPN's roster has "Bench Three" at DEN; Sleeper spells the first name differently.
                SleeperPlayer(sleeper_id="t-3", espn_id=None, name="Benchy Three", nfl_team="DEN"),
            ]
        )
    with session_scope() as s:
        got = {
            b["name"]: b["rostered_by"]
            for b in beneficiaries(s, ["Practice Squad Back", "Benchy Three", "Bench Three"])
        }
    assert got["Practice Squad Back"] == "free agent"
    assert got["Benchy Three"].startswith("not matched"), (
        "same last name and team as a rostered player"
    )
    assert got["Bench Three"] == "Good Locker Room Guy (ours)"
