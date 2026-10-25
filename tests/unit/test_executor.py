"""Executor scenarios against fakes: recheck, uncertain and reconcile, ownership, verified."""

from __future__ import annotations

import copy
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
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
    Secret,
    Setting,
    Team,
)
from front_office.db.session import session_scope, set_setting
from front_office.espn.reads import EspnError
from front_office.espn.writes import WriteResult
from front_office.execution import executor
from front_office.proposals.service import create_or_supersede, decide
from front_office.secrets_store import Vault, set_espn_cookies
from front_office.settings import get_settings

CLEANUP = (
    Job,
    Execution,
    Approval,
    Proposal,
    Projection,
    LeagueSnapshot,
    Team,
    EspnAccount,
    Setting,
    Secret,
)

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)
OWNER = 801687583599230996
A, B = 1002, 1003  # Runner Two (RB slot 2), Bench Three (bench 20) in the fixture


class FakeReads:
    def __init__(self, *a, **k):
        pass

    payload = None
    pool = {}  # player_id -> status for players not on our roster

    def league(self, league_id, **kw):
        return copy.deepcopy(FakeReads.payload)

    def player_entries(self, league_id, period, ids):
        team = next(t for t in FakeReads.payload["teams"] if t["id"] == 1)
        ours = {e["playerId"] for e in team["roster"]["entries"]}
        out = []
        for pid in ids:
            if pid in ours:
                out.append({"player": {"id": pid}, "status": "ONTEAM", "onTeamId": 1})
            else:
                out.append(
                    {
                        "player": {"id": pid},
                        "status": FakeReads.pool.get(pid, "FREEAGENT"),
                        "onTeamId": 0,
                    }
                )
        return out


class FakeWrites:
    behavior = "ok"
    calls = 0

    def __init__(self, *a, **k):
        pass

    def add_drop(self, league_id, team_id, period, add_id, drop_id):
        FakeWrites.calls += 1
        if FakeWrites.behavior == "reject":
            return WriteResult(409, {"details": [{"message": "Too many players"}]}, False, None)
        team = next(t for t in FakeReads.payload["teams"] if t["id"] == 1)
        entries = team["roster"]["entries"]
        entries[:] = [e for e in entries if e["playerId"] != drop_id]
        if add_id is not None:
            entries.append(
                {
                    "playerId": add_id,
                    "lineupSlotId": 20,
                    "playerPoolEntry": {
                        "player": {
                            "id": add_id,
                            "fullName": "New Guy",
                            "defaultPositionId": 3,
                            "proTeamId": 1,
                            "injuryStatus": "ACTIVE",
                            "eligibleSlots": [4, 23, 20],
                        }
                    },
                }
            )
        return WriteResult(200, {"status": "EXECUTED", "id": "tx"}, True, "tx")

    def waiver_claim(self, league_id, team_id, period, add_id, drop_id, bid=None):
        FakeWrites.calls += 1
        FakeReads.payload.setdefault("transactions", []).append(
            {
                "id": "claim-1",
                "type": "WAIVER",
                "status": "PENDING",
                "teamId": 1,
                "items": [
                    {"type": "ADD", "playerId": add_id},
                    {"type": "DROP", "playerId": drop_id},
                ],
            }
        )
        return WriteResult(
            200, {"status": "PENDING", "id": "claim-1"}, False, "claim-1", pending=True
        )

    def lineup(self, league_id, team_id, period, moves):
        FakeWrites.calls += 1
        if FakeWrites.behavior == "timeout":
            _apply(moves)  # ESPN applied it but we never saw the response
            raise httpx.ReadTimeout("timeout")
        if FakeWrites.behavior == "reject":
            return WriteResult(400, {"messages": ["locked"]}, False, None)
        _apply(moves)
        return WriteResult(200, {"status": "EXECUTED", "id": "tx"}, True, "tx")


def _apply(moves):
    team = next(t for t in FakeReads.payload["teams"] if t["id"] == 1)
    for e in team["roster"]["entries"]:
        for m in moves:
            if e["playerId"] == m.player_id:
                e["lineupSlotId"] = m.to_slot


@pytest.fixture
def world(engine, monkeypatch):
    FakeReads.payload = copy.deepcopy(FIXTURE)
    FakeWrites.behavior, FakeWrites.calls = "ok", 0
    monkeypatch.setattr(executor, "EspnReadClient", FakeReads)
    monkeypatch.setattr(executor, "EspnWriteClient", FakeWrites)
    monkeypatch.setattr(executor, "post_ops", lambda *a, **k: None)
    monkeypatch.setattr(executor, "update_card", lambda *a, **k: True)
    with session_scope() as s:
        for model in CLEANUP:
            s.execute(delete(model))
        vault = Vault(get_settings().secret_key)
        set_espn_cookies(s, vault, "acct", "AEB" + "x" * 60, "{abc}")
        acct = s.query(EspnAccount).one()
        team = Team(
            slug="tt",
            league_id=111111,
            espn_team_id=1,
            team_name="Justin's Juggernauts",
            account_id=acct.id,
            validated_at=datetime.now(UTC),
        )
        s.add(team)
        s.flush()
        snap = LeagueSnapshot(
            team_id=team.id,
            season=2026,
            scoring_period=1,
            payload=FIXTURE,
            content_hash="c",
            settings_hash=executor_settings_hash(),
        )
        s.add(snap)
        s.flush()
        set_setting(s, "execution_mode:lineup", "live")
        ids = {"team": team.id, "snap": snap.id}
    yield ids
    with session_scope() as s:
        for model in CLEANUP:
            s.execute(delete(model))


def executor_settings_hash():
    from front_office.espn.snapshot import settings_hash

    return settings_hash(FIXTURE)


def _approved_execution(ids, items=None, kind="lineup"):
    with session_scope() as s:
        p, _ = create_or_supersede(
            s,
            team_id=ids["team"],
            kind=kind,
            scoring_period=2,
            items=items
            or [
                {"player_id": A, "from_slot": 2, "to_slot": 20},
                {"player_id": B, "from_slot": 20, "to_slot": 2},
            ],
            reasoning="**Decision: swap**",
            expected_gain=1.0,
            sources=[{"source": "espn_snapshot", "snapshot_id": ids["snap"], "scoring_period": 2}],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            report_id=None,
        )
        out = decide(
            s,
            proposal_id=p.id,
            version=1,
            decision="approve",
            user_id=OWNER,
            owner_id=OWNER,
            message_id=1,
        )
        assert out.status == "approved", out
        return out.execution_id


def _state(execution_id):
    with session_scope() as s:
        ex = s.get(Execution, execution_id)
        return ex.state, ex.reconciliation


def test_happy_path_verified(world):
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"verified": True} and FakeWrites.calls == 1
    assert _state(ex_id)[0] == "verified"


def test_executor_snapshots_take_the_time_their_read_began(world, monkeypatch):
    """A slow read stored late must not pass for newer than a status check's read that began
    after it, or the check's record takes the older statuses (D59)."""
    began = []
    real = FakeReads.league

    def slow(self, league_id, **kw):
        began.append(datetime.now(UTC))
        time.sleep(0.2)
        return real(self, league_id, **kw)

    monkeypatch.setattr(FakeReads, "league", slow)
    ex_id = _approved_execution(world)
    assert executor.run_execution(ex_id, "tok-1") == {"verified": True}
    with session_scope() as s:
        latest = s.execute(
            select(LeagueSnapshot).order_by(LeagueSnapshot.taken_at.desc()).limit(1)
        ).scalar_one()
        assert latest.taken_at <= began[-1]


def test_shadow_mode_sends_nothing(world):
    with session_scope() as s:
        set_setting(s, "execution_mode:lineup", "shadow")
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"shadow": True} and FakeWrites.calls == 0 and _state(ex_id)[0] == "shadow"


def test_recheck_stops_when_roster_changed(world):
    ex_id = _approved_execution(world)
    _apply(
        [executor.LineupMove(A, 2, 20), executor.LineupMove(B, 20, 2)]
    )  # someone already made the move
    out = executor.run_execution(ex_id, "tok-1")
    assert out["failed"] == "state_changed" and FakeWrites.calls == 0
    with session_scope() as s:
        assert s.query(Job).filter(Job.kind == "lineup_proposal").count() == 1, (
            "a fresh proposal is queued"
        )


def test_espn_rejection_is_failed_not_uncertain(world):
    FakeWrites.behavior = "reject"
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out["failed"] == "espn_rejected" and _state(ex_id)[0] == "failed"


def test_timeout_after_apply_becomes_uncertain_then_reconciles_applied(world, monkeypatch):
    FakeWrites.behavior = "timeout"
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"uncertain": True} and _state(ex_id)[0] == "uncertain"
    # a second approval for the same players is refused while uncertain (AT-6)
    from front_office.execution.guards import conflicting_execution

    with session_scope() as s:
        assert conflicting_execution(s, world["team"], {A}, exclude_id=-1) is not None
    assert executor.reconcile(ex_id) == {"verdict": "applied"}
    assert _state(ex_id)[0] == "verified" and FakeWrites.calls == 1, "never resent"


def test_stale_owner_cannot_send(world):
    ex_id = _approved_execution(world)
    with session_scope() as s:
        ex = s.get(Execution, ex_id)
        ex.state, ex.owner_token = "intent_persisted", "someone-else"
        ex.request = {"items": []}
    out = executor.run_execution(ex_id, "tok-2")
    # state is past queued: a reclaiming worker reconciles instead of sending
    assert FakeWrites.calls == 0 and out.get("verdict") == "not_applied"


def test_kill_switch_blocks(world):
    with session_scope() as s:
        set_setting(s, "kill_switch", True)
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"failed": "kill_switch"} and FakeWrites.calls == 0


def test_add_drop_happy_path(world):
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
    ex_id = _approved_execution(
        world,
        items=[{"type": "ADD", "player_id": 5555}, {"type": "DROP", "player_id": B}],
        kind="add_drop",
    )
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"verified": True} and FakeWrites.calls == 1
    assert _state(ex_id)[0] == "verified"


def test_add_drop_refused_when_target_is_on_waivers(world):
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
    FakeReads.pool[5556] = "WAIVERS"
    ex_id = _approved_execution(
        world,
        items=[{"type": "ADD", "player_id": 5556}, {"type": "DROP", "player_id": B}],
        kind="add_drop",
    )
    out = executor.run_execution(ex_id, "tok-1")
    assert out["failed"] == "state_changed" and FakeWrites.calls == 0
    FakeReads.pool.clear()


def test_waiver_claim_goes_pending_then_wins(world):
    with session_scope() as s:
        set_setting(s, "execution_mode:waiver", "live")
    FakeReads.pool[7777] = "WAIVERS"
    ex_id = _approved_execution(
        world,
        items=[{"type": "ADD", "player_id": 7777}, {"type": "DROP", "player_id": B}],
        kind="waiver",
    )
    out = executor.run_execution(ex_id, "tok-1")
    assert out == {"pending": True, "claim_id": "claim-1"} and _state(ex_id)[0] == "pending_waiver"
    with session_scope() as s:
        assert s.query(Job).filter(Job.kind == "waiver_result").count() == 1
    # the league processes the claim: transaction executed and the player lands on our roster
    tx = FakeReads.payload["transactions"][0]
    tx["status"] = "EXECUTED"
    _apply([executor.LineupMove(B, 20, 20)])
    team = next(t for t in FakeReads.payload["teams"] if t["id"] == 1)
    team["roster"]["entries"] = [e for e in team["roster"]["entries"] if e["playerId"] != B]
    team["roster"]["entries"].append(
        {
            "playerId": 7777,
            "lineupSlotId": 20,
            "playerPoolEntry": {
                "player": {
                    "id": 7777,
                    "fullName": "Claimed Guy",
                    "defaultPositionId": 2,
                    "proTeamId": 1,
                    "injuryStatus": "ACTIVE",
                    "eligibleSlots": [2, 23, 20],
                }
            },
        }
    )
    assert executor.waiver_result(ex_id) == {"won": True}
    assert _state(ex_id)[0] == "verified"
    FakeReads.pool.clear()


# ---- D63: an execution is never left unsettled for good ----------------------------------


def _stuck(ex_id, state="sent", ago=timedelta(minutes=10)):
    """As a worker that died mid-send leaves it: its one-try job failed, the execution 'sent'."""
    with session_scope() as s:
        ex = s.get(Execution, ex_id)
        ex.state, ex.sent_at = state, datetime.now(UTC) - ago
        ex.request = {"items": [{"playerId": A}, {"playerId": B}]}
        s.query(Job).filter(Job.kind == "execute").update({"status": "failed"})


def _jobs(kind):
    with session_scope() as s:
        return [j.idempotency_key for j in s.query(Job).filter(Job.kind == kind).order_by(Job.id)]


def test_a_read_back_that_fails_after_the_send_leaves_it_uncertain_and_checked(world, monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    reads = []
    real = FakeReads.league

    def second_read_fails(self, league_id, **kw):
        reads.append(1)
        if len(reads) == 2:  # the read-back after the send
            raise EspnError("ESPN returned 503 for league 111111")
        return real(self, league_id, **kw)

    monkeypatch.setattr(FakeReads, "league", second_read_fails)
    ex_id = _approved_execution(world)
    out = executor.run_execution(ex_id, "tok-1")
    assert out["uncertain"] is True and FakeWrites.calls == 1
    assert _state(ex_id)[0] == "uncertain", "never left 'sent'"
    assert len(_jobs("reconcile")) == 1
    assert executor.reconcile(ex_id) == {"verdict": "applied"}


def test_a_move_blocked_by_an_unsettled_one_checks_it_and_is_not_reposted(world, monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    edits = []
    monkeypatch.setattr(executor, "update_card", lambda ch, msg, text_: edits.append(text_))
    first = _approved_execution(world)
    _stuck(first)
    second = _approved_execution(world)
    out = executor.run_execution(second, "tok-2")
    assert out == {"failed": "blocked", "blocker": first} and FakeWrites.calls == 0
    assert _jobs("lineup_proposal") == [], "the same card is not posted again to be blocked again"
    assert len(_jobs("reconcile")) == 1
    _apply([executor.LineupMove(A, 2, 20), executor.LineupMove(B, 20, 2)])  # it went through
    assert executor.reconcile(first) == {"verdict": "applied"}
    assert _jobs("lineup_proposal") == ["lineup_proposal:tt:after-blocker-" + str(first)]


def test_the_sweep_checks_an_execution_left_mid_send(world):
    from front_office.jobs.scheduler import enqueue_stuck_reconciles

    old = _approved_execution(world)
    _stuck(old)
    assert enqueue_stuck_reconciles() == 1
    assert enqueue_stuck_reconciles() == 0, "one check at a time"
    with session_scope() as s:
        s.execute(delete(Job))
    _stuck(old, ago=timedelta(minutes=1))
    assert enqueue_stuck_reconciles() == 0, "its own job may still be reading back"
    _stuck(old, state="uncertain")
    now = datetime.now(UTC)
    assert enqueue_stuck_reconciles(now) == 1
    with session_scope() as s:
        s.query(Job).update({"status": "done"})
    assert enqueue_stuck_reconciles(now) == 0, "an uncertain one is read again each hour"


def test_the_owner_can_check_or_settle_an_execution_from_discord(world, monkeypatch):
    from front_office.execution.commands import owner_command

    stuck = _approved_execution(world)
    _stuck(stuck, state="uncertain")
    assert owner_command(f"!reconcile {stuck}") == f"checking execution {stuck} against ESPN now"
    assert len(_jobs("reconcile")) == 1
    assert f"#{stuck} uncertain" in owner_command("!status")
    out = owner_command(f"!settle {stuck} not_applied")
    assert out.startswith(f"execution {stuck} settled as not_applied")
    assert _state(stuck)[0] == "not_applied"
    with session_scope() as s:
        assert s.get(Proposal, _proposal_of(s, stuck)).status == "not_applied"
    assert owner_command(f"!settle {stuck} applied").endswith("already settled (not_applied)")


def _proposal_of(s, execution_id):
    ex = s.get(Execution, execution_id)
    return s.get(Approval, ex.authorization_ref).proposal_id


def test_an_ambiguous_execution_is_reported_once(world, monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    said = []
    monkeypatch.setattr(executor, "post_ops", lambda line: said.append(line))
    stuck = _approved_execution(world)
    _stuck(stuck)
    _apply([executor.LineupMove(A, 2, 20)])  # half of it: neither applied nor not
    assert executor.reconcile(stuck) == {"verdict": "ambiguous"}
    assert executor.reconcile(stuck) == {"verdict": "ambiguous"}
    assert len(said) == 1 and f"!settle {stuck} applied" in said[0]


# ---- D64: settled for good, by whoever settles it first --------------------------------------


def _stalled(ex_id, ago=timedelta(minutes=10)):
    """Its worker died running the execute job: the lease ran out and reclaim stalled it."""
    with session_scope() as s:
        for job in s.query(Job).filter(Job.kind == "execute"):
            if job.payload["execution_id"] == ex_id:
                job.status, job.lease_expires_at = "stalled", datetime.now(UTC) - ago
                job.last_error = "lease expired"


def _job(ex_id, kind="execute"):
    with session_scope() as s:
        return next(
            (j.status, j.finished_at, j.last_error)
            for j in s.query(Job).filter(Job.kind == kind)
            if j.payload["execution_id"] == ex_id
        )


def test_a_stalled_job_is_closed_once_its_execution_is_settled(world, monkeypatch):
    from front_office.jobs.scheduler import enqueue_stuck_reconciles

    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    stuck = _approved_execution(world)
    _stuck(stuck)
    _stalled(stuck)
    assert enqueue_stuck_reconciles() == 1
    assert _job(stuck)[0] == "stalled", "still unsettled: the alert stands"
    _apply([executor.LineupMove(A, 2, 20), executor.LineupMove(B, 20, 2)])
    assert executor.reconcile(stuck) == {"verdict": "applied"}
    status, finished, error = _job(stuck)
    assert status == "failed" and finished < datetime.now(UTC) - timedelta(minutes=9)
    assert error.endswith(f"execution {stuck} is verified now")
    # One settled before this change (as #171 was) is closed by the sweep.
    other = _approved_execution(world)
    _stalled(other)
    with session_scope() as s:
        s.get(Execution, other).state = "verified"
    enqueue_stuck_reconciles()
    assert _job(other)[0] == "failed"


def test_an_owner_settling_during_a_reconcile_is_not_overwritten(world, monkeypatch):
    said = []
    monkeypatch.setattr(executor, "post_ops", lambda line: said.append(line))
    stuck = _approved_execution(world)
    _stuck(stuck)
    _apply([executor.LineupMove(A, 2, 20)])  # half of it: ambiguous
    replies = []

    def owner_settles_meanwhile(_):
        if not replies:
            replies.append(executor.settle_by_hand(stuck, True))

    monkeypatch.setattr(executor.time, "sleep", owner_settles_meanwhile)
    assert executor.reconcile(stuck) == {"verdict": "ambiguous", "skipped": "verified"}
    assert replies[0].startswith(f"execution {stuck} settled as applied")
    assert _state(stuck)[0] == "verified" and said == [], "the owner's word stands"


def test_a_move_that_never_applied_is_not_applied_after_its_player_locks(world, monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    stuck = _approved_execution(world)
    _stuck(stuck)
    team = next(t for t in FakeReads.payload["teams"] if t["id"] == 1)
    for e in team["roster"]["entries"]:
        if e["playerId"] == A:
            e["playerPoolEntry"]["lineupLocked"] = True  # the game kicked off
    assert executor.reconcile(stuck) == {"verdict": "not_applied"}
    assert _jobs("lineup_proposal") == [f"lineup_proposal:tt:after-exec-{stuck}"]


def _card_for(world, kind, items, origin="agent"):
    with session_scope() as s:
        p, _ = create_or_supersede(
            s,
            team_id=world["team"],
            kind=kind,
            scoring_period=2,
            items=items,
            reasoning="**Decision: add**",
            expected_gain=1.0,
            sources=[{"source": "espn_snapshot", "snapshot_id": world["snap"]}],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            report_id=None,
            origin=origin,
        )
        p.discord_message_id = 5
        out = decide(
            s,
            proposal_id=p.id,
            version=1,
            decision="approve",
            user_id=OWNER,
            owner_id=OWNER,
            message_id=1,
        )
        return out.execution_id


ADD_DROP = [
    {"type": "ADD", "player_id": 9999, "name": "New Guy"},
    {"type": "DROP", "player_id": A, "name": "Runner Two"},
]


def test_the_owners_word_gets_the_follow_ups_a_reconciliation_would(world):
    from front_office.proposals.service import ZERO_SLOT

    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
        set_setting(s, "execution_mode:waiver", "live")
    hole = _card_for(world, "add_drop", ADD_DROP, origin=ZERO_SLOT)
    _stuck(hole, state="uncertain")
    executor.settle_by_hand(hole, True)
    assert _jobs("lineup_start") == [f"lineup_start:tt:after-add-{hole}"], "the add is started"
    claim = _card_for(world, "waiver", ADD_DROP)
    _stuck(claim, state="uncertain")
    out = executor.settle_by_hand(claim, True)
    assert "followed until the league's waiver run" in out
    assert _state(claim)[0] == "pending_waiver" and _jobs("waiver_result")


def test_a_blocked_add_drop_names_the_settle_and_is_told_when_it_is_free(world, monkeypatch):
    monkeypatch.setattr(executor.time, "sleep", lambda *_: None)
    edits = []
    monkeypatch.setattr(executor, "update_card", lambda ch, msg, text_: edits.append(text_))
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
        s.get(Team, world["team"]).discord_channel_id = 7
    first = _approved_execution(world)
    _stuck(first)
    _apply([executor.LineupMove(A, 2, 20)])  # half of it: ambiguous
    assert executor.reconcile(first) == {"verdict": "ambiguous"}
    second = _card_for(world, "add_drop", ADD_DROP)
    assert executor.run_execution(second, "tok-2") == {"failed": "blocked", "blocker": first}
    assert f"`!settle {first} applied`" in edits[-1]
    assert "ask the GM to card this move again" in edits[-1]
    executor.settle_by_hand(first, False)
    assert "settled now" in edits[-1] and "ask the GM to card it again" in edits[-1]
    assert f"lineup_proposal:tt:after-blocker-{first}" not in _jobs("lineup_proposal")


def test_an_execution_its_job_left_before_the_send_is_failed_and_recarded(world):
    from front_office.jobs.scheduler import enqueue_stuck_reconciles

    ex_id = _approved_execution(world)
    with session_scope() as s:
        ex = s.get(Execution, ex_id)
        ex.state, ex.owner_token = "locked", "tok-dead"
        ex.started_at = datetime.now(UTC) - timedelta(minutes=10)
        s.query(Job).filter(Job.kind == "execute").update(
            {"status": "running", "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1)}
        )
    assert enqueue_stuck_reconciles() == 0, "its job is still working on it"
    _stalled(ex_id)
    assert enqueue_stuck_reconciles() == 1
    state, record = _state(ex_id)
    assert state == "failed" and record == {"reason": "abandoned", "was": "locked"}
    assert not executor._set_state(ex_id, "tok-dead", state="locked"), "a zombie cannot go on"
    assert _jobs("lineup_proposal") == [f"lineup_proposal:tt:after-exec-{ex_id}"]
    assert _job(ex_id)[0] == "failed"
    with session_scope() as s:
        assert s.get(Proposal, _proposal_of(s, ex_id)).status == "stale"


def test_a_lock_timeout_says_so_on_the_card_and_recards(world, monkeypatch):
    from sqlalchemy import text

    from front_office.db.session import get_engine

    edits = []
    monkeypatch.setattr(executor, "update_card", lambda ch, msg, text_: edits.append(text_))
    monkeypatch.setattr(executor, "LOCK_WAIT_SECONDS", 0)
    with session_scope() as s:
        s.get(Team, world["team"]).discord_channel_id = 7
        account_id = s.query(EspnAccount).one().id
    ex_id = _approved_execution(world)
    with session_scope() as s:
        s.get(Proposal, _proposal_of(s, ex_id)).discord_message_id = 5
    with get_engine().connect() as other:
        other.execute(text("select pg_advisory_lock(:k)"), {"k": account_id})
        assert executor.run_execution(ex_id, "tok") == {"failed": "lock_timeout"}
        other.execute(text("select pg_advisory_unlock(:k)"), {"k": account_id})
    assert "Nothing was sent; a fresh card follows if still useful." in edits[-1]
    assert _jobs("lineup_proposal") == [f"lineup_proposal:tt:after-exec-{ex_id}"]


def test_settle_waits_for_an_execution_still_being_sent(world):
    sending = _approved_execution(world)
    with session_scope() as s:
        s.get(Execution, sending).state = "sent"
        s.query(Job).filter(Job.kind == "execute").update(
            {"status": "running", "lease_expires_at": datetime.now(UTC) + timedelta(minutes=1)}
        )
    assert executor.settle_by_hand(sending, True).endswith(
        "is still being sent; its result comes in a minute"
    )
    assert _state(sending)[0] == "sent"


def test_a_claim_settled_by_the_owner_is_followed_to_its_loss(world):
    with session_scope() as s:
        set_setting(s, "execution_mode:waiver", "live")
    claim = _card_for(world, "waiver", ADD_DROP)
    _stuck(claim, state="uncertain")
    FakeReads.payload.setdefault("transactions", []).append(
        {
            "id": "claim-9",
            "type": "WAIVER",
            "status": "PENDING",
            "teamId": 1,
            "items": [{"type": "ADD", "playerId": 9999}, {"type": "DROP", "playerId": A}],
        }
    )
    executor.settle_by_hand(claim, True)
    assert executor.waiver_result(claim) == {"pending": True, "checks": 1}
    FakeReads.payload["transactions"][-1]["status"] = "FAILED"  # the waiver run went against us
    assert executor.waiver_result(claim) == {"won": False, "status": "FAILED"}
    assert _state(claim)[0] == "waiver_lost"
