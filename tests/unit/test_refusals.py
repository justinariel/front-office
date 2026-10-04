"""Owner refusals reach the next Personnel decision; bench notes that say nothing stay quiet."""

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from front_office.agents import opportunity
from front_office.agents.notes import bench_only_no_action
from front_office.db.models import Approval, EspnAccount, Proposal, Team
from front_office.proposals.roster import refused_drop, refused_moves


def _team(db):
    acct = EspnAccount(name="r", secret_ref="espn:r")
    db.add(acct)
    db.flush()
    team = Team(
        slug="r",
        league_id=1,
        espn_team_id=1,
        team_name="R",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(team)
    db.flush()
    return team


def _card(db, team, add, drop, decision, *, kind="add_drop", status=None, days_ago=1):
    items = [{"type": "ADD", "player_id": 1, "name": add}]
    if drop:
        items.append({"type": "DROP", "player_id": 2, "name": drop, "status": status})
    prop = Proposal(
        proposal_key=str(uuid.uuid4()),
        team_id=team.id,
        kind=kind,
        items=items,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
        terms_hash="h",
        status="rejected" if decision == "reject" else "approved",
    )
    db.add(prop)
    db.flush()
    db.add(
        Approval(
            proposal_id=prop.id,
            version=1,
            terms_hash="h",
            approver_discord_id=1,
            decision=decision,
            created_at=datetime.now(UTC) - timedelta(days=days_ago),
        )
    )
    db.flush()


def test_refused_moves_lists_recent_rejections_newest_first(db):
    team = _team(db)
    _card(db, team, "Emmett Johnson", "J.K. Dobbins", "reject", days_ago=3)
    _card(db, team, "Malik Washington", "Michael Pittman", "reject", status="ACTIVE", days_ago=1)
    _card(db, team, "Approved Guy", "Someone", "approve")
    _card(db, team, "Old Ask", "Old Drop", "reject", days_ago=20)
    _card(db, team, "Lineup", None, "reject", kind="lineup")
    assert refused_moves(db, team.id) == [
        {
            "add": "Malik Washington",
            "drop": "Michael Pittman",
            "drop_status": "ACTIVE",
            "refused": (datetime.now(UTC) - timedelta(days=1)).date().isoformat(),
        },
        {
            "add": "Emmett Johnson",
            "drop": "J.K. Dobbins",
            "drop_status": None,
            "refused": (datetime.now(UTC) - timedelta(days=3)).date().isoformat(),
        },
    ]


REFUSED = [
    {"add": "A", "drop": "J.K. Dobbins", "drop_status": None, "refused": "2026-09-24"},
    {"add": "B", "drop": "Michael Pittman", "drop_status": "ACTIVE", "refused": "2026-09-30"},
]


def test_a_refused_drop_holds_until_his_status_changes():
    roster = [
        {"name": "J.K. Dobbins", "injury_status": "ACTIVE"},
        {"name": "Michael Pittman", "injury_status": "ACTIVE"},
    ]
    # No status on file (cards before the status was stored): holds for the whole window.
    assert refused_drop("j.k. dobbins", REFUSED, roster)["refused"] == "2026-09-24"
    assert refused_drop("Michael Pittman", REFUSED, roster)["add"] == "B"
    assert refused_drop("Someone Else", REFUSED, roster) is None
    assert refused_drop(None, REFUSED, roster) is None
    hurt = [{"name": "Michael Pittman", "injury_status": "OUT"}]
    assert refused_drop("Michael Pittman", REFUSED, hurt) is None


def test_roster_scan_does_not_post_a_refused_drop(monkeypatch):
    held: list[dict] = []
    posted: list[tuple] = []

    @contextmanager
    def scope():
        result = SimpleNamespace(scalar_one=lambda: SimpleNamespace(id=7))
        yield SimpleNamespace(execute=lambda *_: result)

    decision = SimpleNamespace(
        decision="propose",
        add="Malik Washington",
        drop="J.K. Dobbins",
        reasons=["+12 season"],
        lenses=[],
        horizon="season",
        confidence=60,
    )
    ctx = {
        "opportunities": [{"add": "Malik Washington"}],
        "owner_refused": REFUSED,
        "roster": [{"name": "J.K. Dobbins", "injury_status": "ACTIVE"}],
    }
    monkeypatch.setattr(opportunity, "session_scope", scope)
    monkeypatch.setattr(opportunity, "get_setting", lambda s, k, d=None: d)
    marked: list[tuple] = []
    monkeypatch.setattr(opportunity, "set_setting", lambda *a: marked.append(a))
    monkeypatch.setattr(opportunity, "personnel_context", lambda slug: ctx)
    monkeypatch.setattr(opportunity, "decide_roster_move", lambda team_id, c: (decision, 5))
    monkeypatch.setattr(opportunity, "record_personnel", lambda slug, e: held.append(e))
    monkeypatch.setattr(
        "front_office.proposals.roster.propose_add_drop", lambda *a, **k: posted.append(a)
    )
    out = opportunity.roster_scan("r")
    assert out["posted"] is False
    assert out["reason"] == "the owner refused dropping J.K. Dobbins on 2026-09-24"
    assert posted == []
    assert marked == [], "the add stays eligible to come back with another drop"
    assert held[-1]["decision"] == "hold" and "refused" in held[-1]["not_posted"]


def test_quiet_notes_about_the_bench_are_suppressed():
    bench = {10, 11}
    assert bench_only_no_action("watch", {10}, bench)
    assert bench_only_no_action("none", {10, 11}, bench)
    assert not bench_only_no_action("consider_drop", {10}, bench), "an intent still posts"
    assert not bench_only_no_action("propose_lineup", {10}, bench)
    assert not bench_only_no_action("watch", {10, 99}, bench), "names a starter or a rival"
    assert not bench_only_no_action("watch", set(), bench), "names no player we can place"
