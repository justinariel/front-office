"""A drop the owner names is a card, even alone and even of an untouchable (D61). 2026-10-18: the
owner said "drop Achane" (out for the season) and no tool could post it."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, select

from front_office.db.models import (
    Approval,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    Projection,
    Proposal,
    Team,
)
from front_office.db.session import session_scope
from front_office.proposals import roster

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


class FakeReads:
    def __init__(self, *a, **k):
        pass

    def league(self, league_id, **kw):
        return copy.deepcopy(FIXTURE)

    def free_agents(self, league_id, period, slot_ids=None, limit=40):
        return [
            {"status": "FREEAGENT", "player": {"id": 9001, "fullName": "Popular Free Agent"}},
            {"status": "FREEAGENT", "player": {"id": 9002, "fullName": "Second Free Agent"}},
        ]


@pytest.fixture
def team(engine, monkeypatch):
    def clean():
        with session_scope() as s:
            for model in (Job, Execution, Approval, Proposal, Projection, LeagueSnapshot):
                s.execute(delete(model))
            s.execute(delete(Team).where(Team.slug == "dropper"))
            s.execute(delete(EspnAccount).where(EspnAccount.name == "dropper"))

    clean()
    with session_scope() as s:
        acct = EspnAccount(name="dropper", secret_ref="espn:dropper")
        s.add(acct)
        s.flush()
        s.add(
            Team(
                slug="dropper",
                league_id=1,
                espn_team_id=1,
                team_name="Droppers",
                account_id=acct.id,
                validated_at=datetime.now(UTC),
            )
        )
    monkeypatch.setattr(roster, "EspnReadClient", FakeReads)
    monkeypatch.setattr(roster, "espn_cookies", lambda *a, **k: {})
    monkeypatch.setattr(roster.Intel, "load", classmethod(lambda cls, *a, **k: _NoIntel()))
    monkeypatch.setattr(roster, "untouchables", lambda slug: {"runner two"})
    yield
    clean()


class _NoIntel:
    def profile(self, player):
        return None


def _items() -> list[dict]:
    with session_scope() as s:
        return s.execute(select(Proposal)).scalar_one().items


def test_the_owner_can_drop_a_player_alone(team):
    out = roster.propose_add_drop(
        "dropper", None, "Bench Three", ["Out for the season."], review_it=False
    )
    assert out["ok"], out
    assert out["card"].startswith("**Decision: Drop Bench Three")
    assert [(i["type"], i["name"]) for i in _items()] == [("DROP", "Bench Three")]


def test_an_untouchable_the_owner_names_is_carded_with_a_note(team):
    out = roster.propose_add_drop(
        "dropper", None, "Runner Two", ["Torn ACL."], review_it=False, owner_named=True
    )
    assert out["ok"], out
    assert "untouchable in the playbook; you named this drop" in out["card"]


def test_the_staff_still_cannot_drop_an_untouchable(team):
    out = roster.propose_add_drop("dropper", "Second Free Agent", "Runner Two", [], review_it=False)
    assert not out["ok"] and "untouchable" in out["reason"]


def test_a_blank_add_is_refused_not_matched_to_the_most_owned_player(team):
    out = roster.propose_add_drop("dropper", "  ", "Bench Three", [], review_it=False)
    assert not out["ok"] and "blank" in out["reason"]
    assert roster.find_free_agent(FakeReads(), 1, 1, "") is None
    assert not roster.propose_add_drop("dropper", None, None, [], review_it=False)["ok"]
