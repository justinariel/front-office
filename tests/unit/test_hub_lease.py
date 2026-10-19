"""A request's lease follows the worker that runs it, not the clock (D56).

The GM's tools are sync functions and pydantic_ai cannot abandon a thread that is running one, so
a chat turn's deadline is soft: the cancellation lands only when the tool in flight returns, and a
consult can take minutes. The sweep used to fail any request that had been `working` for ten
minutes from its claim, whether its worker was alive or not: one hub question, sent twice, was
answered "The worker stopped before the GM answered" by a worker that had not stopped, and the
GM's reply was thrown away when the turn ended. The worker now renews the row of the request it is
running. Here the minute is 50 ms and the sweep's ten-minute lease is 0.8 s.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic_ai.exceptions import RunCancelled
from sqlalchemy import update

from front_office.agents import gm_chat
from front_office.db.models import HubRequest
from front_office.db.session import session_scope
from front_office.hub import inbox, process
from tests.unit.hub_support import (
    FakeDiscord,
    add_request,
    chat_values,
    decision_values,
    get_request,
    install_settings,
    make_card,
    make_team,
    messages,
    settings,
    warm_pool,
    wipe,
)

RENEW = 0.05  # LEASE_RENEW_SECONDS, a minute
LEASE = 0.8  # inbox.LEASE_SECONDS, ten minutes


class SlowGM:
    """Stands in for gm_chat.chat: the turn begins, then `work(cancel)` takes as long as told."""

    def __init__(self):
        self.work = lambda cancel: None
        self.reply = "Start Runner Two at flex."

    def __call__(
        self,
        key,
        team_slug,
        text,
        owner_id,
        images=None,
        *,
        cancel=None,
        on_wait=None,
        on_acquired=None,
        wait_seconds=None,
        sent_at=None,
        hub=False,
    ):
        if on_acquired:  # as chat() does once the conversation is this turn's
            on_acquired()
        self.work(cancel)
        return self.reply


def keepers(request_id: int | None = None) -> list[str]:
    """The names of the renewal threads still alive: every request's, or one request's."""
    alive = [t.name for t in threading.enumerate() if t.is_alive()]
    named = [n for n in alive if n.startswith("hub-lease-")]
    return named if request_id is None else [n for n in named if n == f"hub-lease-{request_id}"]


@pytest.fixture
def world(engine, monkeypatch):
    wipe()
    warm_pool()
    FakeDiscord().install(monkeypatch)
    install_settings(monkeypatch, settings())
    monkeypatch.setattr(process, "post_ops", lambda text, **k: None)
    monkeypatch.setattr(process, "LEASE_RENEW_SECONDS", RENEW)
    gm = SlowGM()
    monkeypatch.setattr(gm_chat, "chat", gm)
    team_id = make_team("tt", 555)
    yield SimpleNamespace(gm=gm, team_id=team_id)
    assert keepers() == [], "a renewal thread outlived its request"
    wipe()


def sweep() -> list[tuple[int, str]]:
    """What the hub loop's sweep does, with the test's lease."""
    with session_scope() as s:
        return inbox.reclaim_stuck(s, lease_seconds=LEASE)


def until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting")


class Background:
    """`fn(*args)` on a thread of its own, so the test can play the sweep while it runs."""

    def __init__(self, fn, *args):
        self.result, self.error = None, None

        def target():
            try:
                self.result = fn(*args)
            except BaseException as e:  # noqa: BLE001
                self.error = e

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()

    @property
    def running(self) -> bool:
        return self.thread.is_alive()

    def finish(self, timeout: float = 10.0):
        self.thread.join(timeout)
        assert not self.running, "still running"
        assert self.error is None, repr(self.error)
        return self.result


def sweep_until_it_ends(turn: Background) -> list[tuple[int, str]]:
    """Everything the sweep failed while the turn ran."""
    swept: list[tuple[int, str]] = []
    while turn.running:
        swept += sweep()
        time.sleep(2 * RENEW)
    return swept


def count_renewals(monkeypatch) -> list:
    """What each of the worker's calls to inbox.renew answered, in order."""
    answers: list = []
    real = process.renew

    def counted(session, request_id):
        answers.append(real(session, request_id))
        return answers[-1]

    monkeypatch.setattr(process, "renew", counted)
    return answers


# ---- the sweep leaves a request alone while its worker runs it ----------------------------------


def test_a_chat_that_outlasts_the_lease_is_not_failed_by_the_sweep_and_keeps_its_reply(world):
    request_id = add_request(**chat_values("Who starts?", "tt"))
    world.gm.work = lambda cancel: time.sleep(1.6 * LEASE)

    turn = Background(process.process_next, "chat")
    swept = sweep_until_it_ends(turn)

    assert turn.finish() is True
    assert swept == [], "a request its worker is running is not stuck"
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert row.claimed_at - row.created_at > timedelta(seconds=LEASE), "renewed past the lease"
    assert messages(request_id)[-1] == ("gm", "Start Runner Two at flex.")


def test_a_turn_still_inside_a_tool_when_its_deadline_fires_ends_with_the_deadline_message(
    world, monkeypatch
):
    """The incident. The token fired at the deadline but cancellation lands only when the tool in
    flight returns; the consult ran on for longer than the lease, the sweep failed the live request
    as "The worker stopped before the GM answered", and the turn's own ending was thrown away."""
    monkeypatch.setattr(process, "CHAT_DEADLINE_SECONDS", 0.2)

    def consult_in_flight(cancel):
        until(lambda: cancel.cancelled)
        time.sleep(1.3 * LEASE)  # the tool returns long after the deadline, and after the lease
        raise RunCancelled("deadline")

    world.gm.work = consult_in_flight
    request_id = add_request(
        **chat_values("anything we could do to improve the locker rooms projections?", "tt")
    )

    turn = Background(process.process_next, "chat")
    swept = sweep_until_it_ends(turn)

    assert turn.finish() is True
    assert swept == []
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("failed", "error")
    assert "the turn was stopped" in row.message and row.message != inbox.STUCK_CHAT


# ---- when the renewing stops ----------------------------------------------------------------


def test_renewal_stops_when_the_request_is_finished(world, monkeypatch):
    renewals = count_renewals(monkeypatch)
    world.gm.work = lambda cancel: time.sleep(8 * RENEW)
    request_id = add_request(**chat_values("Who starts?", "tt"))

    assert process.process_next("chat") is True

    assert get_request(request_id).outcome == "replied"
    assert len(renewals) >= 3, "it renewed while the request ran"
    assert keepers(request_id) == [], "and its thread is gone"
    renewed = len(renewals)
    time.sleep(6 * RENEW)
    assert len(renewals) == renewed, "none came after the request finished"


def test_renewal_stops_when_the_row_is_no_longer_working(world, monkeypatch):
    renewals = count_renewals(monkeypatch)
    request_id = add_request(**chat_values("Who starts?", "tt"))
    with session_scope() as s:
        inbox.claim_next(s, "chat")

    with process.keep_lease(request_id, 30):
        until(lambda: len(renewals) >= 2)
        assert all(renewals), "renewed while the row was working"
        with session_scope() as s:  # failed under it, as the sweep would
            s.execute(
                update(HubRequest)
                .where(HubRequest.id == request_id)
                .values(status="failed", outcome="error", message=inbox.STUCK_CHAT)
            )
        until(lambda: not keepers(request_id))  # the block has not ended: the keeper gave up
        assert renewals[-1] is False
        asked = len(renewals)
        time.sleep(6 * RENEW)
        assert len(renewals) == asked, "it did not go on asking"

    assert get_request(request_id).status == "failed", "renewing does not bring it back"


def test_renewal_stops_at_its_cap_and_the_sweep_then_fails_a_turn_that_hangs(world, monkeypatch):
    monkeypatch.setitem(process.RENEW_CAP_SECONDS, "chat", 0.3)
    hang = threading.Event()
    world.gm.work = lambda cancel: hang.wait(10)  # a tool that never returns
    request_id = add_request(**chat_values("Who starts?", "tt"))

    turn = Background(process.process_next, "chat")
    try:
        # Only a lease nobody renews runs out while the turn is still going.
        until(lambda: sweep() == [(request_id, "chat")])
        assert keepers(request_id) == [], "the keeper had given up at its cap"
        assert turn.running, "the turn itself never ended"
    finally:
        hang.set()

    assert turn.finish() is True
    row = get_request(request_id)
    assert (row.status, row.outcome, row.message) == ("failed", "error", inbox.STUCK_CHAT)
    assert messages(request_id) == [("owner", "Who starts?")], "the late reply is discarded"


def test_a_renewal_that_raises_neither_stops_the_keeper_nor_fails_the_request(
    world, monkeypatch, caplog
):
    secret = "password=hunter2"
    real = process.renew
    answers: list = []

    def flaky(session, request_id):
        if len(answers) < 3:  # the first three renewals, whoever makes them
            answers.append("raised")
            raise RuntimeError(secret)
        answers.append(real(session, request_id))
        return answers[-1]

    monkeypatch.setattr(process, "renew", flaky)
    world.gm.work = lambda cancel: time.sleep(12 * RENEW)
    request_id = add_request(**chat_values("Who starts?", "tt"))

    with caplog.at_level(logging.DEBUG):
        assert process.process_next("chat") is True

    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert answers[:3] == ["raised"] * 3
    assert True in answers[3:], "the next ticks tried again and got through"
    # A tick can land just after the outcome is recorded and find the row finished: only the last.
    assert False not in answers[:-1], "no tick found the row gone while the request ran"
    assert "could not renew its lease: RuntimeError" in caplog.text
    assert "hunter2" not in caplog.text and secret not in caplog.text, "the type name only"


# ---- what it covers -------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["decision", "chat"])
def test_a_request_is_kept_alive_up_to_the_cap_of_its_kind(world, monkeypatch, kind):
    seen: list[tuple[int, float]] = []
    real = process.keep_lease

    def spy(request_id, cap_seconds):
        seen.append((request_id, cap_seconds))
        return real(request_id, cap_seconds)

    monkeypatch.setattr(process, "keep_lease", spy)
    if kind == "chat":
        request_id = add_request(**chat_values("Who starts?", "tt"))
    else:
        card, version = make_card(world.team_id)
        request_id = add_request(**decision_values(card, version, "approve"))

    assert process.process_next(kind) is True

    assert seen == [(request_id, process.RENEW_CAP_SECONDS[kind])]
    assert get_request(request_id).status == "done"


def test_the_lease_is_still_kept_while_the_outcome_is_recorded(world, monkeypatch):
    kept: list[bool] = []
    real = process.finish

    def finish(session, request_id, result):
        kept.append(bool(keepers(request_id)))
        return real(session, request_id, result)

    monkeypatch.setattr(process, "finish", finish)
    request_id = add_request(**chat_values("Who starts?", "tt"))

    assert process.process_next("chat") is True

    assert kept == [True], "recording is inside the keeper's block"
    assert get_request(request_id).status == "done"


def test_the_caps_budgets_and_queue_limits_fit_together():
    chat_cap = process.RENEW_CAP_SECONDS["chat"]
    assert process.RENEW_CAP_SECONDS["decision"] == 10 * 60
    # its wait for the conversation, its deadline, and ten minutes for the tool still in flight
    assert chat_cap == process.CHAT_WAIT_SECONDS + process.CHAT_DEADLINE_SECONDS + 10 * 60
    # a chat queued behind another that ran to its cap is not stale when its turn comes
    assert process.MAX_QUEUE_MS["chat"] >= chat_cap * 1000
    # several renewals in a row can be missed and the lease still stands
    assert process.LEASE_RENEW_SECONDS * 5 <= inbox.LEASE_SECONDS
