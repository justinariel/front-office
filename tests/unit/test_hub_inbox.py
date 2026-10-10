"""The hub_requests queue: claim, finish, stuck rows, and the table's own checks (D56)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from front_office.db.models import Approval, Execution, HubMessage, HubRequest, Job
from front_office.db.session import get_session_factory, session_scope
from front_office.hub import inbox
from front_office.hub.inbox import Result, claim_next, finish, reclaim_stuck
from tests.unit.hub_support import (
    add_request,
    chat_values,
    count,
    decision_values,
    get_request,
    make_card,
    make_team,
    messages,
    wipe,
)


@pytest.fixture
def clean(engine):
    wipe()
    yield
    wipe()


def _chat(body="hello", slug=None) -> int:
    return add_request(**chat_values(body, slug))


# ---- claiming ------------------------------------------------------------------------------


def test_claim_takes_the_oldest_pending_request_of_the_kind_and_marks_it_working(clean):
    team_id = make_team()
    card, version = make_card(team_id)
    first, second = _chat("first"), _chat("second")
    decision = add_request(**decision_values(card, version, "approve"))

    with session_scope() as s:
        a = claim_next(s, "chat")
    assert a.id == first and a.kind == "chat" and a.body == "first"
    row = get_request(first)
    assert row.status == "working" and row.claimed_at is not None and row.finished_at is None

    with session_scope() as s:
        assert claim_next(s, "chat").id == second
        assert claim_next(s, "chat") is None, "nothing left of that kind"
        d = claim_next(s, "decision")
    assert d.id == decision and (d.proposal_id, d.version, d.decision) == (card, version, "approve")
    with session_scope() as s:
        assert claim_next(s, "decision") is None


def test_claim_skips_requests_that_are_not_pending(clean):
    request_id = _chat()
    for status in ("working", "done", "failed"):
        with session_scope() as s:
            s.execute(update(HubRequest).where(HubRequest.id == request_id).values(status=status))
        with session_scope() as s:
            assert claim_next(s, "chat") is None


def test_two_claimers_never_take_the_same_row(clean):
    """B claims while A's claim is still uncommitted: SKIP LOCKED hands B the other row."""
    first, second = _chat("one"), _chat("two")
    a, b = get_session_factory()(), get_session_factory()()
    try:
        mine = claim_next(a, "chat")  # not committed: the row stays locked
        theirs = claim_next(b, "chat")
        assert (mine.id, theirs.id) == (first, second)
        assert claim_next(b, "chat") is None, "A's row is locked, B's is already B's"
        b.commit()
        a.commit()
    finally:
        a.close()
        b.close()
    assert {get_request(first).status, get_request(second).status} == {"working"}


def test_a_crowd_of_claimers_takes_every_row_exactly_once(clean):
    ids = [_chat(f"m{i}") for i in range(24)]
    taken: list[int] = []
    guard = threading.Lock()

    def claimer():
        while True:
            with session_scope() as s:
                request = claim_next(s, "chat")
            if request is None:
                return
            with guard:
                taken.append(request.id)

    threads = [threading.Thread(target=claimer) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert sorted(taken) == sorted(ids), "every row once, none twice"


# ---- finishing -----------------------------------------------------------------------------


def test_finish_records_the_outcome_and_stores_the_reply_once(clean):
    request_id = _chat("Who starts?")
    with session_scope() as s:
        claim_next(s, "chat")
    with session_scope() as s:
        assert finish(s, request_id, Result("done", "replied", "Replied.", "Start Runner Two."))
    row = get_request(request_id)
    assert (row.status, row.outcome, row.message) == ("done", "replied", "Replied.")
    assert row.finished_at is not None
    assert messages(request_id) == [("owner", "Who starts?"), ("gm", "Start Runner Two.")]

    with session_scope() as s:  # a second finish (a slow duplicate) changes nothing
        assert not finish(s, request_id, Result("failed", "error", "late", "another reply"))
    assert get_request(request_id).outcome == "replied"
    assert len(messages(request_id)) == 2


def test_finish_only_touches_a_request_that_is_still_working(clean):
    request_id = _chat()  # still pending: nobody claimed it
    with session_scope() as s:
        assert not finish(s, request_id, Result("done", "replied", "Replied.", "a reply"))
    assert get_request(request_id).status == "pending"
    assert messages(request_id) == [("owner", "hello")]


def test_a_failure_stores_no_reply(clean):
    request_id = _chat()
    with session_scope() as s:
        claim_next(s, "chat")
        finish(s, request_id, inbox.refuse("error", "The GM hit an error."))
    assert get_request(request_id).status == "failed"
    assert messages(request_id) == [("owner", "hello")]


def test_the_message_is_cut_to_its_column(clean):
    request_id = _chat()
    with session_scope() as s:
        claim_next(s, "chat")
        finish(s, request_id, Result("done", "replied", "x" * 500))
    assert len(get_request(request_id).message) == 300


# ---- stuck requests ------------------------------------------------------------------------


def _age(request_id: int, minutes: int, *, status="working", claimed=True) -> None:
    then = datetime.now(UTC) - timedelta(minutes=minutes)
    with session_scope() as s:
        s.execute(
            update(HubRequest)
            .where(HubRequest.id == request_id)
            .values(status=status, claimed_at=then if claimed else None, created_at=then)
        )


def test_a_request_left_working_by_a_dead_worker_is_failed_not_rerun(clean):
    team_id = make_team()
    card, version = make_card(team_id)
    stuck_decision = add_request(**decision_values(card, version, "approve"))
    stuck_chat, live, unclaimed, waiting = _chat("a"), _chat("b"), _chat("c"), _chat("d")
    _age(stuck_decision, 11)
    _age(stuck_chat, 11)
    _age(live, 2)
    _age(unclaimed, 30, claimed=False)  # working, but never stamped: judged by its age
    _age(waiting, 30, status="pending", claimed=False)  # an old pending request is not stuck

    with session_scope() as s:
        reclaimed = sorted(reclaim_stuck(s))
    assert reclaimed == sorted(
        [(stuck_decision, "decision"), (stuck_chat, "chat"), (unclaimed, "chat")]
    )

    decision_row = get_request(stuck_decision)
    assert (decision_row.status, decision_row.outcome) == ("failed", "error")
    assert "still open" in decision_row.message and "again" in decision_row.message
    assert "Discord" not in decision_row.message
    assert decision_row.finished_at is not None
    assert get_request(stuck_chat).message == inbox.STUCK_CHAT
    assert get_request(live).status == "working" and get_request(waiting).status == "pending"

    # never rerun: nothing claims it, and nothing was decided on its behalf
    with session_scope() as s:
        assert claim_next(s, "decision") is None
    assert (count(Approval), count(Execution), count(Job)) == (0, 0, 0)
    with session_scope() as s:
        assert reclaim_stuck(s) == [], "a failed request is not reclaimed twice"


def test_the_lease_is_ten_minutes():
    assert inbox.LEASE_SECONDS == 600


def test_renewing_restarts_the_lease_of_a_working_request(clean):
    request_id = _chat()
    with session_scope() as s:
        claim_next(s, "chat")
    _age(request_id, 11)  # no renewal for longer than the lease: the sweep would take it
    with session_scope() as s:
        assert inbox.renew(s, request_id)
    assert (datetime.now(UTC) - get_request(request_id).claimed_at).total_seconds() < 30
    with session_scope() as s:
        assert reclaim_stuck(s) == []
    assert get_request(request_id).status == "working"


@pytest.mark.parametrize("status", ["pending", "done", "failed"])
def test_renewing_says_so_when_the_request_is_no_longer_working_and_changes_nothing(clean, status):
    """The worker stops renewing on this answer. A request the sweep failed stays failed."""
    request_id = _chat()
    _age(request_id, 11, status=status)
    with session_scope() as s:
        assert not inbox.renew(s, request_id)
    row = get_request(request_id)
    assert row.status == status
    assert datetime.now(UTC) - row.claimed_at > timedelta(minutes=10), "its stamp is left alone"


def test_a_request_is_judged_by_its_last_renewal_not_by_when_it_was_claimed(clean):
    renewed, abandoned = _chat("a"), _chat("b")
    for _ in range(2):
        with session_scope() as s:
            claim_next(s, "chat")
    _age(renewed, 30)  # taken half an hour ago...
    _age(abandoned, 30)
    with session_scope() as s:
        assert inbox.renew(s, renewed)  # ...but its worker was still there a moment ago
        assert reclaim_stuck(s) == [(abandoned, "chat")]
    assert get_request(renewed).status == "working"
    assert get_request(abandoned).message == inbox.STUCK_CHAT


def test_a_late_result_for_a_reclaimed_request_is_discarded(clean):
    request_id = _chat()
    with session_scope() as s:
        claim_next(s, "chat")
    _age(request_id, 11)
    with session_scope() as s:
        reclaim_stuck(s)
    with session_scope() as s:
        assert not finish(s, request_id, Result("done", "replied", "Replied.", "too late"))
    assert get_request(request_id).status == "failed"
    assert messages(request_id) == [("owner", "hello")]


# ---- the table keeps the contract ------------------------------------------------------------


def _insert_fails(db: Session, row) -> None:
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(row)
            db.flush()


def test_the_nonce_is_unique(clean):
    nonce = uuid.uuid4()
    add_request(**chat_values("one", nonce=nonce))
    with pytest.raises(IntegrityError):
        add_request(**chat_values("two", nonce=nonce))


def test_the_shape_of_each_kind_is_enforced(db):
    db.add(HubRequest(**chat_values("hello")))
    db.flush()  # a valid chat inserts

    base = chat_values("hello")
    bad_rows = [
        {**base, "kind": "ping"},
        {**base, "status": "paused"},
        {**base, "body": None},  # a chat needs its body
        {**base, "body": "x" * 2001},
        {**base, "proposal_id": 1},  # a chat carries no card
        {**base, "decision": "approve"},
        {
            "nonce": uuid.uuid4(),
            "kind": "decision",
            "proposal_id": None,  # a decision needs its card, version and verdict
            "version": 1,
            "decision": "approve",
            "requested_ms": 1,
            "signature": "s",
        },
        {
            "nonce": uuid.uuid4(),
            "kind": "decision",
            "proposal_id": None,
            "version": None,
            "decision": "approve",
            "body": "a decision has no body",
            "requested_ms": 1,
            "signature": "s",
        },
    ]
    for values in bad_rows:
        values = {**values, "nonce": uuid.uuid4()}
        _insert_fails(db, HubRequest(**values))
    assert db.query(HubRequest).count() == 1
    assert db.query(HubRequest).one().status == "pending", "pending is the default"
    _insert_fails(db, HubMessage(request_id=None, role="stranger", body="x"))
    db.add(HubMessage(request_id=None, role="gm", body="ok"))
    db.flush()


def test_a_decision_must_name_a_real_card(clean):
    with pytest.raises(IntegrityError):
        add_request(**decision_values(987654, 1, "approve"))


@pytest.mark.parametrize("verb", ["maybe", "REJECT", "Approve", ""])
def test_a_decision_value_is_approve_or_reject(clean, verb):
    team_id = make_team()
    card, version = make_card(team_id)
    with pytest.raises(IntegrityError):
        add_request(**decision_values(card, version, verb))
