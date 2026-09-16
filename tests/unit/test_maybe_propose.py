"""Event-driven lineup proposals: throttled per team, with an urgency bypass."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select

from front_office.db.models import EspnAccount, Job, Team
from front_office.db.session import set_setting
from front_office.jobs.handlers import _maybe_propose

PAYLOAD = {"settings": {"rosterSettings": {"lineupSlotCounts": {}}}, "scoringPeriodId": 2}


def _team(db) -> Team:
    acct = EspnAccount(name="a", secret_ref="espn:a")
    db.add(acct)
    db.flush()
    team = Team(
        slug="one",
        league_id=1,
        espn_team_id=1,
        team_name="one",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(team)
    db.flush()
    return team


def _player(slot=20, status="ACTIVE"):
    return SimpleNamespace(slot=slot, injury_status=status)


def _stub(monkeypatch, gain: float, move_id: int, players=None):
    import front_office.optimizer.lineup as lineup
    import front_office.projections.ingest as ingest

    moves = [SimpleNamespace(player_id=move_id, from_slot=20, to_slot=0)]
    monkeypatch.setattr(lineup, "optimize", lambda *a, **k: SimpleNamespace(moves=moves, gain=gain))
    monkeypatch.setattr(ingest, "roster_players", lambda *a, **k: players or [_player()])


def _jobs(db) -> int:
    return len(db.execute(select(Job).where(Job.kind == "lineup_proposal")).scalars().all())


def test_second_proposal_within_gap_is_held(db, monkeypatch):
    team = _team(db)
    _stub(monkeypatch, gain=1.5, move_id=1)
    _maybe_propose(db, team, PAYLOAD)
    assert _jobs(db) == 1
    _stub(monkeypatch, gain=1.5, move_id=2)  # projection jitter: new digest, same day
    _maybe_propose(db, team, PAYLOAD)
    assert _jobs(db) == 1


def test_gap_expiry_allows_the_next_proposal(db, monkeypatch):
    team = _team(db)
    _stub(monkeypatch, gain=1.5, move_id=1)
    _maybe_propose(db, team, PAYLOAD)
    stale = datetime.now(UTC) - timedelta(hours=3, minutes=1)
    set_setting(db, "lineup_propose_at:one", stale.isoformat())
    _stub(monkeypatch, gain=1.5, move_id=2)
    _maybe_propose(db, team, PAYLOAD)
    assert _jobs(db) == 2


def test_large_gain_bypasses_the_gap(db, monkeypatch):
    team = _team(db)
    _stub(monkeypatch, gain=1.5, move_id=1)
    _maybe_propose(db, team, PAYLOAD)
    _stub(monkeypatch, gain=6.0, move_id=2)
    _maybe_propose(db, team, PAYLOAD)
    assert _jobs(db) == 2


def test_sidelined_starter_bypasses_the_gap(db, monkeypatch):
    team = _team(db)
    _stub(monkeypatch, gain=1.5, move_id=1)
    _maybe_propose(db, team, PAYLOAD)
    _stub(monkeypatch, gain=1.5, move_id=2, players=[_player(slot=0, status="OUT")])
    _maybe_propose(db, team, PAYLOAD)
    assert _jobs(db) == 2


def test_open_card_blocks_the_urgent_bypass(db, monkeypatch):
    """While a lineup card is open, urgency never bypasses the gap — otherwise an OUT
    starter plus projection jitter supersedes the card every sync, all day."""
    from front_office.db.models import Proposal

    team = _team(db)
    db.add(
        Proposal(
            proposal_key="k-open",
            team_id=team.id,
            kind="lineup",
            status="open",
            version=1,
            items=[{"player_id": 99, "from_slot": 20, "to_slot": 0}],
            terms_hash="t",
            expires_at=datetime.now(UTC) + timedelta(hours=6),
        )
    )
    db.flush()
    _stub(monkeypatch, gain=1.5, move_id=1)
    _maybe_propose(db, team, PAYLOAD)  # differing items: queues and arms the gap
    assert _jobs(db) == 1
    _stub(monkeypatch, gain=6.0, move_id=2, players=[_player(slot=0, status="OUT")])
    _maybe_propose(db, team, PAYLOAD)  # both urgent conditions true, but a card is open
    assert _jobs(db) == 1
