from datetime import UTC, datetime, timedelta

import pytest

from front_office.db.models import Approval, EspnAccount, Execution, Job, Proposal, Team
from front_office.db.session import set_setting
from front_office.proposals.binding import terms_hash
from front_office.proposals.service import create_or_supersede, decide

OWNER = 801687583599230996


@pytest.fixture
def team(db):
    acct = EspnAccount(name="t", secret_ref="espn:t")
    db.add(acct)
    db.flush()
    t = Team(
        slug="t",
        league_id=1,
        espn_team_id=7,
        team_name="T",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(t)
    db.flush()
    return t


def _items():
    return [
        {"player_id": 10, "from_slot": 20, "to_slot": 23},
        {"player_id": 7, "from_slot": 23, "to_slot": 20},
    ]


def _create(db, team, items=None, expires=None):
    p, outcome = create_or_supersede(
        db,
        team_id=team.id,
        kind="lineup",
        scoring_period=1,
        items=items or _items(),
        reasoning="**Decision: x**",
        expected_gain=5.0,
        sources=[{"source": "espn_snapshot", "snapshot_id": 1, "scoring_period": 1}],
        expires_at=expires or datetime.now(UTC) + timedelta(hours=1),
        report_id=None,
    )
    return p, outcome


def test_terms_hash_changes_with_items_or_version_or_expiry():
    exp = datetime(2026, 9, 13, 17, 0, tzinfo=UTC)
    base = terms_hash(1, 1, _items(), 1, exp)
    assert terms_hash(1, 1, list(reversed(_items())), 1, exp) == base, "order-insensitive"
    assert terms_hash(1, 1, _items()[:1], 1, exp) != base
    assert terms_hash(1, 1, _items(), 2, exp) != base
    assert terms_hash(1, 1, _items(), 1, exp + timedelta(minutes=1)) != base


def test_create_unchanged_and_supersede(db, team):
    p1, o1 = _create(db, team)
    p1b, o1b = _create(db, team)
    assert o1 == "created" and o1b == "unchanged" and p1b.id == p1.id
    p2, o2 = _create(db, team, items=_items()[:1])
    assert o2 == "superseded" and p2.version == 2 and p2.supersedes_id == p1.id
    assert db.get(Proposal, p1.id).status == "superseded"


def test_approve_once_creates_execution_and_urgent_job(db, team):
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=5,
    )
    assert out.status == "approved" and out.execution_id
    ex = db.get(Execution, out.execution_id)
    assert ex.state == "queued" and ex.authorization_kind == "exact_move" and ex.mode == "shadow"
    job = db.query(Job).filter(Job.kind == "execute").one()
    assert job.priority == 0 and job.payload["execution_id"] == ex.id
    # AT-1: a second tap on the same version is refused, no second execution
    again = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=5,
    )
    assert again.status == "already_decided"
    assert db.query(Execution).count() == 1


def test_live_mode_is_read_at_approval(db, team):
    set_setting(db, "execution_mode:lineup", "live")
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert db.get(Execution, out.execution_id).mode == "live"


def test_reject_records_and_blocks_later_approve(db, team):
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="reject",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "rejected" and db.get(Proposal, p.id).status == "rejected"
    again = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert again.status == "already_decided" and db.query(Execution).count() == 0


def test_superseded_version_refused(db, team):
    p1, _ = _create(db, team)
    _create(db, team, items=_items()[:1])
    out = decide(
        db,
        proposal_id=p1.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "superseded" and db.query(Execution).count() == 0


def test_expired_refused(db, team):
    p, _ = _create(db, team, expires=datetime.now(UTC) - timedelta(minutes=1))
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "expired" and db.get(Proposal, p.id).status == "expired"


def test_non_owner_refused(db, team):
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=42,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "not_owner" and db.query(Execution).count() == 0


@pytest.mark.parametrize(
    "verb", ["REJECT", "Reject", "APPROVE", "Approve", " approve", "reject ", "approved", "yes", ""]
)
def test_any_verb_but_exactly_approve_or_reject_is_refused_and_writes_nothing(db, team, verb):
    """Review 2026-10-10: everything that was not spelled "reject" used to be an approval, so
    "REJECT" created an execution. decide() is the last line, whoever calls it."""
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision=verb,
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "mismatch" and "approve or reject" in out.message
    assert db.get(Proposal, p.id).status == "open", "the card is still there to decide"
    assert (db.query(Execution).count(), db.query(Job).count()) == (0, 0)
    assert db.query(Approval).count() == 0


def test_a_non_owner_is_still_told_so_before_the_verb_is_judged(db, team):
    p, _ = _create(db, team)
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="REJECT",
        user_id=42,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "not_owner"


def test_terms_hash_mismatch_refused(db, team):
    p, _ = _create(db, team)
    p.terms_hash = "0" * 64
    db.flush()
    out = decide(
        db,
        proposal_id=p.id,
        version=1,
        decision="approve",
        user_id=OWNER,
        owner_id=OWNER,
        message_id=1,
    )
    assert out.status == "mismatch" and db.query(Execution).count() == 0


def test_force_supersedes_a_card_with_the_same_moves(db, team):
    # The same moves can come back with a different recommendation (the coach backing them
    # after dissenting); the owner must see the new card, not the stale one.
    first, _ = _create(db, team)
    same, outcome = _create(db, team)
    assert outcome == "unchanged" and same.id == first.id
    p, outcome = create_or_supersede(
        db,
        team_id=team.id,
        kind="lineup",
        scoring_period=1,
        items=_items(),
        reasoning="**Decision: x, now with the coach**",
        expected_gain=5.0,
        sources=[{"source": "espn_snapshot", "snapshot_id": 1, "scoring_period": 1}],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        report_id=None,
        force=True,
    )
    assert outcome == "superseded" and p.id != first.id and p.version == first.version + 1
    assert p.supersedes_id == first.id and db.get(Proposal, first.id).status == "superseded"


def test_proposal_creation_is_serialized_per_team_and_kind(db, engine):
    """A second creator for the same team and kind waits until the first commits."""
    from sqlalchemy import text

    acct = EspnAccount(name="lock", secret_ref="espn:lock")
    db.add(acct)
    db.flush()
    team = Team(slug="lock", league_id=1, espn_team_id=1, team_name="L", account_id=acct.id)
    db.add(team)
    db.flush()
    create_or_supersede(
        db,
        team_id=team.id,
        kind="lineup",
        scoring_period=1,
        items=[{"type": "MOVE", "player_id": 1, "from_slot": 20, "to_slot": 2}],
        reasoning="r",
        expected_gain=1.0,
        sources=[],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        report_id=None,
    )
    probe = "select pg_try_advisory_xact_lock(:t, hashtext(:k))"
    with engine.connect() as other:
        held = other.execute(text(probe), {"t": team.id, "k": "lineup"}).scalar()
        free = other.execute(text(probe), {"t": team.id, "k": "add_drop"}).scalar()
        other.rollback()
    assert held is False and free is True
