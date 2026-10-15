"""The hub loop picks requests up within seconds, in order, and keeps going when things break."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy import update

from front_office.agents import gm_chat
from front_office.db.models import HubRequest
from front_office.db.session import session_scope
from front_office.hub import inbox, loop, process
from tests.unit.hub_support import (
    FakeDiscord,
    add_request,
    chat_values,
    decision_values,
    get_request,
    install_settings,
    make_card,
    make_team,
    set_channel,
    settings,
    warm_pool,
    wipe,
)


@pytest.fixture
def world(engine, monkeypatch):
    wipe()
    FakeDiscord().install(monkeypatch)
    install_settings(monkeypatch, settings())
    monkeypatch.setattr(process, "post_ops", lambda *a, **k: None)
    monkeypatch.setattr(loop, "POLL_SECONDS", 0.1)
    team_id = make_team("tt", 555)
    set_channel("front-office", 444)
    chats = SimpleNamespace(calls=[], gate=None)

    def fake_chat(key, team_slug, text, owner_id, images=None, *, on_acquired=None, **kw):
        if on_acquired:  # as chat() does once the conversation is this turn's
            on_acquired()
        chats.calls.append({"text": text, "start": time.monotonic()})
        if chats.gate:
            chats.gate.wait(10)
        time.sleep(0.05)
        chats.calls[-1]["end"] = time.monotonic()
        return f"re: {text}"

    monkeypatch.setattr(gm_chat, "chat", fake_chat)
    yield SimpleNamespace(team_id=team_id, chats=chats, url=_conninfo(engine))
    wipe()


def _conninfo(engine) -> str:
    return engine.url.render_as_string(hide_password=False).replace("+psycopg", "")


async def until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting")


def status(request_id: int) -> str:
    return get_request(request_id).status


async def stop(*tasks: asyncio.Task) -> None:
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# ---- LISTEN ------------------------------------------------------------------------------------


async def test_a_notification_wakes_the_consumers(world):
    woken = [asyncio.Event(), asyncio.Event()]
    task = asyncio.create_task(loop.listen(woken, world.url))
    try:
        await asyncio.wait_for(woken[0].wait(), 5)  # set on connect: nothing is missed
        for e in woken:
            e.clear()
        with psycopg.connect(world.url, autocommit=True) as other:
            other.execute("select pg_notify('hub_requests', '7')")
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in woken)), 2)
    finally:
        await stop(task)


async def test_a_notification_on_another_channel_wakes_nothing(world):
    woken = asyncio.Event()
    task = asyncio.create_task(loop.listen([woken], world.url))
    try:
        await asyncio.wait_for(woken.wait(), 5)
        woken.clear()
        with psycopg.connect(world.url, autocommit=True) as other:
            other.execute("select pg_notify('something_else', '7')")
        await asyncio.sleep(0.3)
        assert not woken.is_set()
    finally:
        await stop(task)


async def test_the_listener_keeps_retrying_when_the_database_is_unreachable(world, monkeypatch):
    attempts = []
    real = psycopg.AsyncConnection.connect

    async def refuse(*a, **k):
        attempts.append(1)
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", refuse)
    woken = asyncio.Event()
    task = asyncio.create_task(loop.listen([woken], world.url, backoff=0.02))
    await until(lambda: len(attempts) >= 3, 3)
    assert not task.done(), "a failed connection is not the end of the listener"

    monkeypatch.setattr(psycopg.AsyncConnection, "connect", real)  # the database is back
    await asyncio.wait_for(woken.wait(), 5)  # and it wakes the consumers on reconnecting
    await stop(task)


async def test_a_dropped_listener_connection_is_replaced(world):
    woken = asyncio.Event()
    task = asyncio.create_task(loop.listen([woken], world.url, backoff=0.05))
    try:
        await asyncio.wait_for(woken.wait(), 5)
        woken.clear()
        with psycopg.connect(world.url, autocommit=True) as other:
            other.execute(
                "select pg_terminate_backend(pid) from pg_stat_activity"
                " where query like 'LISTEN hub_requests%' and pid <> pg_backend_pid()"
            )
        await asyncio.wait_for(woken.wait(), 5)  # reconnected: woken again
        woken.clear()
        with psycopg.connect(world.url, autocommit=True) as other:
            other.execute("select pg_notify('hub_requests', '8')")
        await asyncio.wait_for(woken.wait(), 3)
    finally:
        await stop(task)


# ---- the consumers -----------------------------------------------------------------------------


async def test_a_notified_request_is_picked_up_at_once(world, monkeypatch):
    # the poll is slow here, so only the notification can explain a fast pickup
    monkeypatch.setattr(loop, "POLL_SECONDS", 30)
    request_id = add_request(**chat_values("hello", "tt"))
    wake = asyncio.Event()
    task = asyncio.create_task(loop.consume("chat", wake))
    try:
        await until(lambda: status(request_id) == "done")  # the first pass finds it
        second = add_request(**chat_values("again", "tt"))
        t0 = time.monotonic()
        wake.set()  # what the listener does on a notification
        await until(lambda: status(second) == "done", 2)
        assert time.monotonic() - t0 < 1.5
    finally:
        await stop(task)


async def test_without_any_notification_the_poll_still_finds_it(world):
    wake = asyncio.Event()  # nothing ever sets it: LISTEN is down
    task = asyncio.create_task(loop.consume("chat", wake))
    try:
        await asyncio.sleep(0.3)
        request_id = add_request(**chat_values("hello", "tt"))
        await until(lambda: status(request_id) == "done", 3)
        assert get_request(request_id).outcome == "replied"
    finally:
        await stop(task)


async def test_chats_are_answered_one_at_a_time_in_order(world):
    ids = [add_request(**chat_values(f"q{i}", "tt")) for i in range(4)]
    task = asyncio.create_task(loop.consume("chat", asyncio.Event()))
    try:
        await until(lambda: all(status(i) == "done" for i in ids), 10)
    finally:
        await stop(task)
    calls = world.chats.calls
    assert [c["text"] for c in calls] == ["q0", "q1", "q2", "q3"]
    assert all(calls[i + 1]["start"] >= calls[i]["end"] for i in range(3)), "never two at once"


async def test_an_approval_does_not_wait_behind_a_chat(world):
    card, version = make_card(world.team_id)
    world.chats.gate = threading.Event()
    chat_id = add_request(**chat_values("a long one", "tt"))
    decision_id = add_request(**decision_values(card, version, "approve"))
    chat_task = asyncio.create_task(loop.consume("chat", asyncio.Event()))
    decision_task = asyncio.create_task(loop.consume("decision", asyncio.Event()))
    try:
        await until(lambda: status(chat_id) == "working")
        await until(lambda: status(decision_id) == "done", 3)
        assert get_request(decision_id).outcome == "approved"
        assert status(chat_id) == "working", "the chat is still in the middle of its turn"
    finally:
        world.chats.gate.set()
        await until(lambda: status(chat_id) == "done", 5)
        await stop(chat_task, decision_task)


async def test_each_consumer_takes_only_its_own_kind(world):
    card, version = make_card(world.team_id)
    decision_id = add_request(**decision_values(card, version, "reject"))
    chat_id = add_request(**chat_values("hello", "tt"))
    task = asyncio.create_task(loop.consume("decision", asyncio.Event()))
    try:
        await until(lambda: status(decision_id) == "done")
        await asyncio.sleep(0.3)
        assert status(chat_id) == "pending"
    finally:
        await stop(task)


async def test_a_failure_in_one_pass_does_not_stop_the_consumer(world, monkeypatch):
    monkeypatch.setattr(loop, "ERROR_BACKOFF", 0.05)
    real = process.process_next
    boom = {"left": 2}

    def flaky(kind):
        if boom["left"]:
            boom["left"] -= 1
            raise RuntimeError("database went away")
        return real(kind)

    monkeypatch.setattr(loop, "process_next", flaky)
    request_id = add_request(**chat_values("hello", "tt"))
    task = asyncio.create_task(loop.consume("chat", asyncio.Event()))
    try:
        await until(lambda: status(request_id) == "done", 5)
        assert boom["left"] == 0
    finally:
        await stop(task)


async def test_a_request_that_blows_up_ends_as_an_error_and_the_next_one_runs(world, monkeypatch):
    def broken(key, team_slug, text, owner_id, images=None, **kw):
        if text == "boom":
            raise RuntimeError("model down")
        return "fine"

    monkeypatch.setattr(gm_chat, "chat", broken)
    first = add_request(**chat_values("boom", "tt"))
    second = add_request(**chat_values("calm", "tt"))
    task = asyncio.create_task(loop.consume("chat", asyncio.Event()))
    try:
        await until(lambda: status(second) == "done")
    finally:
        await stop(task)
    assert (get_request(first).status, get_request(first).outcome) == ("failed", "error")


# ---- the sweep and the whole loop ----------------------------------------------------------------


async def test_the_sweep_fails_a_stuck_request_and_tells_ops(world, monkeypatch):
    told: list[str] = []
    monkeypatch.setattr(process, "post_ops", lambda text, **k: told.append(text))
    monkeypatch.setattr(loop, "RECLAIM_SECONDS", 0.05)
    card, version = make_card(world.team_id)
    chat_id = add_request(**chat_values("hello", "tt"))
    decision_id = add_request(**decision_values(card, version, "approve"))
    with session_scope() as s:
        s.execute(
            update(HubRequest)
            .where(HubRequest.id.in_([chat_id, decision_id]))
            .values(status="working", claimed_at=datetime.now(UTC) - timedelta(minutes=11))
        )
    task = asyncio.create_task(loop.sweep())
    try:
        await until(lambda: status(chat_id) == "failed" and status(decision_id) == "failed")
    finally:
        await stop(task)
    assert get_request(chat_id).outcome == get_request(decision_id).outcome == "error"
    by_request = {t.split()[2]: t for t in told}
    assert "ask again" in by_request[str(chat_id)]
    assert (
        "check whether the card is still open before deciding again" in by_request[str(decision_id)]
    )


async def test_the_sweep_leaves_a_request_alone_while_the_worker_is_running_it(world, monkeypatch):
    """The lease is renewed while a turn runs, so one that outlasts it is not failed as stuck. The
    sweep here runs every 50 ms against a lease of 0.8 s, and the turn lasts well over that."""
    told: list[str] = []
    monkeypatch.setattr(process, "post_ops", lambda text, **k: told.append(text))
    monkeypatch.setattr(loop, "RECLAIM_SECONDS", 0.05)
    monkeypatch.setattr(process, "LEASE_RENEW_SECONDS", 0.05)
    monkeypatch.setattr(
        process, "reclaim_stuck", lambda s: inbox.reclaim_stuck(s, lease_seconds=0.8)
    )
    world.chats.gate = threading.Event()
    warm_pool()
    request_id = add_request(**chat_values("hello", "tt"))
    consumer = asyncio.create_task(loop.consume("chat", asyncio.Event()))
    sweeper = asyncio.create_task(loop.sweep())
    try:
        await until(lambda: status(request_id) == "working")
        await asyncio.sleep(1.4)
        assert status(request_id) == "working" and told == []
        world.chats.gate.set()
        await until(lambda: status(request_id) == "done")
    finally:
        world.chats.gate.set()
        await stop(consumer, sweeper)
    assert get_request(request_id).outcome == "replied" and told == []


async def test_the_whole_loop_handles_a_decision_and_a_chat(world):
    card, version = make_card(world.team_id)
    decision_id = add_request(**decision_values(card, version, "approve"))
    chat_id = add_request(**chat_values("How are we looking?", "tt"))
    task = asyncio.create_task(loop.hub_loop())
    try:
        await until(lambda: status(decision_id) == "done" and status(chat_id) == "done", 8)
    finally:
        await stop(task)
    assert get_request(decision_id).outcome == "approved"
    assert get_request(chat_id).outcome == "replied"


async def test_without_a_key_the_loop_still_answers_every_request_as_disabled(world, monkeypatch):
    install_settings(monkeypatch, settings(hub_request_key=None))
    monkeypatch.setattr(loop, "get_settings", lambda: settings(hub_request_key=None))
    chat_id = add_request(**chat_values("anyone there?", "tt"))
    task = asyncio.create_task(loop.hub_loop())
    try:
        await until(lambda: status(chat_id) == "failed", 8)
    finally:
        await stop(task)
    row = get_request(chat_id)
    assert row.outcome == "disabled" and "HUB_REQUEST_KEY" in row.message
    assert world.chats.calls == []
