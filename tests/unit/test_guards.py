from datetime import UTC, datetime

from front_office.db.models import EspnAccount, Execution, Team
from front_office.db.session import set_setting
from front_office.execution.guards import conflicting_execution, guard_reason


def _team(db):
    a = EspnAccount(name="g", secret_ref="espn:g")
    db.add(a)
    db.flush()
    t = Team(slug="g", league_id=1, espn_team_id=1, team_name="G", account_id=a.id)
    db.add(t)
    db.flush()
    return t, a


def test_kill_switch_and_caps(db):
    t, a = _team(db)
    assert guard_reason(db, a.id) is None
    set_setting(db, "kill_switch", True)
    assert guard_reason(db, a.id) == "kill_switch"
    set_setting(db, "kill_switch", False)
    set_setting(db, "daily_write_cap", 1)
    db.add(
        Execution(
            team_id=t.id,
            account_id=a.id,
            authorization_kind="exact_move",
            authorization_ref=1,
            idempotency_key="x",
            state="verified",
            sent_at=datetime.now(UTC),
        )
    )
    db.flush()
    assert guard_reason(db, a.id).startswith("daily_cap")


def test_unsettled_execution_blocks_conflicting_players(db):
    t, a = _team(db)
    db.add(
        Execution(
            team_id=t.id,
            account_id=a.id,
            authorization_kind="exact_move",
            authorization_ref=2,
            idempotency_key="y",
            state="uncertain",
            request={"items": [{"playerId": 10}]},
        )
    )
    db.flush()
    assert conflicting_execution(db, t.id, {10, 11}, exclude_id=-1) is not None
    assert conflicting_execution(db, t.id, {99}, exclude_id=-1) is None
