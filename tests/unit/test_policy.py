import uuid
from datetime import UTC, datetime, timedelta

from front_office.db.models import EspnAccount, PolicyFiring, Proposal, Team
from front_office.execution.policy import (
    REQUIRED_MATCHES,
    ensure_policy,
    policy_status,
    record_owner_decision,
)


def _team(db):
    a = EspnAccount(name="p", secret_ref="espn:p")
    db.add(a)
    db.flush()
    t = Team(
        slug="p",
        league_id=1,
        espn_team_id=1,
        team_name="P",
        account_id=a.id,
        validated_at=datetime.now(UTC),
    )
    db.add(t)
    db.flush()
    return t


def _proposal(db, team):
    p = Proposal(
        proposal_key=str(uuid.uuid4()),
        team_id=team.id,
        kind="lineup",
        scoring_period=1,
        items=[],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        terms_hash="x",
        origin="fast_path",
    )
    db.add(p)
    db.flush()
    return p


def test_enablement_needs_three_matches_and_no_mismatch(db):
    team = _team(db)
    policy = ensure_policy(db, team.id)
    assert ensure_policy(db, team.id).id == policy.id, "one policy per team"
    for _i in range(REQUIRED_MATCHES):
        p = _proposal(db, team)
        db.add(
            PolicyFiring(policy_version_id=policy.id, event_ref=f"proposal:{p.id}", mode="shadow")
        )
        db.flush()
        record_owner_decision(db, p.id, "approve")
    st = policy_status(db, team.id)
    assert st["matched"] == REQUIRED_MATCHES and st["eligible"] and not st["enabled"]
    p = _proposal(db, team)
    db.add(PolicyFiring(policy_version_id=policy.id, event_ref=f"proposal:{p.id}", mode="shadow"))
    db.flush()
    record_owner_decision(db, p.id, "reject")
    assert not policy_status(db, team.id)["eligible"], "a rejection overrides"
