"""Turns on one GM conversation run one at a time, from Discord and from the hub alike (D56).

chat() reads the stored history, runs the model, then rewrites the history; two overlapping
turns on one conversation would each rewrite it from the same starting point and one exchange
would vanish. These tests run real turns against a mocked model API to show neither does.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import anthropic
import httpx2
import pydantic_ai.providers.anthropic as provider_module
import pytest
from pydantic_ai import CancellationToken
from pydantic_ai.exceptions import RunCancelled
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from sqlalchemy import text

from front_office.agents import gm_chat
from front_office.chat.cards import log_channel_post
from front_office.chat.conversation import ConversationBusy, conversation_turn
from front_office.db.models import AgentReport, Conversation, ModelCall
from front_office.db.session import get_engine, get_setting, session_scope
from front_office.execution import commands
from front_office.hub import process
from tests.unit.hub_support import (
    OWNER,
    FakeDiscord,
    add_request,
    chat_values,
    count,
    get_request,
    install_settings,
    make_team,
    messages,
    set_channel,
    settings,
    wipe,
)

REAL_PROVIDER = provider_module.AnthropicProvider
GENERAL, TEAM = 444, 555


@pytest.fixture
def clean(engine):
    wipe()
    yield
    wipe()


def _run(fn, *args, **kwargs) -> threading.Thread:
    def target():
        try:
            fn(*args, **kwargs)
        finally:
            _close_thread_loop()

    t = threading.Thread(target=target, daemon=True)
    t.start()
    return t


def _close_thread_loop() -> None:
    """agent.run_sync makes an event loop for each thread it runs in and leaves it open. The
    worker's chat threads live as long as it does; these short-lived ones should not leak."""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        return
    if not loop.is_closed():
        loop.close()


# ---- the lock ---------------------------------------------------------------------------------


def test_turns_on_one_conversation_run_one_at_a_time(clean):
    events: list[str] = []
    first_in = threading.Event()

    def turn(name: str, hold: float):
        with conversation_turn("c-1"):
            events.append(f"{name} in")
            first_in.set()
            time.sleep(hold)
            events.append(f"{name} out")

    a = _run(turn, "a", 0.5)
    first_in.wait(5)
    b = _run(turn, "b", 0.0)
    a.join(10)
    b.join(10)
    assert events == ["a in", "a out", "b in", "b out"]


def test_other_conversations_do_not_wait_for_it(clean):
    holding, release = threading.Event(), threading.Event()

    def hold():
        with conversation_turn("c-busy"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    try:
        # held by someone else it would raise ConversationBusy after the second
        with conversation_turn("c-other", wait_seconds=1):
            pass
    finally:
        release.set()
        t.join(10)


def test_a_cancelled_waiter_stops_waiting_at_once(clean):
    holding, release = threading.Event(), threading.Event()

    def hold():
        with conversation_turn("c-2"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    token = CancellationToken()
    threading.Timer(0.3, token.cancel).start()
    t0 = time.monotonic()
    try:
        with pytest.raises(RunCancelled):
            with conversation_turn("c-2", cancel=token, wait_seconds=30):
                pytest.fail("the lock was held by another turn")
        assert time.monotonic() - t0 < 2
    finally:
        release.set()
        t.join(10)


def test_a_waiter_gives_up_after_its_wait(clean):
    holding, release = threading.Event(), threading.Event()

    def hold():
        with conversation_turn("c-3"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    try:
        with pytest.raises(ConversationBusy):
            with conversation_turn("c-3", wait_seconds=0.6):
                pytest.fail("the lock was held by another turn")
    finally:
        release.set()
        t.join(10)


def test_the_lock_is_released_when_the_turn_fails(clean):
    with pytest.raises(RuntimeError):
        with conversation_turn("c-4"):
            raise RuntimeError("the model fell over")
    with conversation_turn("c-4", wait_seconds=0.3):  # still held, this would raise
        pass


def test_the_lock_does_not_pile_up_connections(clean):
    pool = get_engine().pool
    before = pool.checkedout()
    for _ in range(5):
        with conversation_turn("c-5"):
            assert pool.checkedout() == before + 1
    assert pool.checkedout() == before


def test_a_free_conversation_is_this_turns_at_once_and_nobody_waited(clean):
    told: list[str] = []
    with conversation_turn(
        "c-free", on_wait=lambda: told.append("wait"), on_acquired=lambda: told.append("mine")
    ):
        told.append("body")
    assert told == ["mine", "body"]


def test_a_busy_conversation_says_so_once_then_says_when_it_is_this_turns(clean):
    holding, release = threading.Event(), threading.Event()
    told: list[str] = []

    def hold():
        with conversation_turn("c-busy-1"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    threading.Timer(1.2, release.set).start()  # several polls go by before it frees up
    with conversation_turn(
        "c-busy-1", on_wait=lambda: told.append("wait"), on_acquired=lambda: told.append("mine")
    ):
        told.append("body")
    t.join(10)
    assert told == ["wait", "mine", "body"]


def test_a_turn_that_gives_up_waiting_never_says_it_began(clean):
    holding, release = threading.Event(), threading.Event()
    told: list[str] = []

    def hold():
        with conversation_turn("c-busy-2"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    try:
        with pytest.raises(ConversationBusy):
            with conversation_turn(
                "c-busy-2",
                wait_seconds=0.6,
                on_wait=lambda: told.append("wait"),
                on_acquired=lambda: told.append("mine"),
            ):
                pytest.fail("the lock was held by another turn")
    finally:
        release.set()
        t.join(10)
    assert told == ["wait"]


def test_a_callback_that_fails_does_not_cost_the_turn_or_its_lock(clean):
    def broken():
        raise RuntimeError("the caller has a bug")

    ran = []
    with conversation_turn("c-cb", on_acquired=broken):
        ran.append(True)
    assert ran == [True]
    with conversation_turn("c-cb", wait_seconds=0.3):  # released: this would raise otherwise
        pass


def test_the_lock_connection_goes_back_to_the_pool_in_its_normal_mode(clean):
    """The lock polls in autocommit mode; whoever gets that connection next must not."""
    for i in range(3):
        with conversation_turn(f"c-mode-{i}"):
            pass
    conns = [get_engine().connect() for _ in range(5)]  # every idle pooled connection
    try:
        modes = {(c.get_isolation_level(), c.connection.dbapi_connection.autocommit) for c in conns}
    finally:
        for c in conns:
            c.close()
    assert modes == {("READ COMMITTED", False)}


def test_a_dead_holders_lock_goes_with_its_connection(clean):
    """If the worker dies mid-turn the server drops the lock; the next turn is not stuck."""
    holding, release = threading.Event(), threading.Event()

    def hold():
        with conversation_turn("c-6"):
            holding.set()
            release.wait(10)

    t = _run(hold)
    holding.wait(5)
    with get_engine().connect() as c:
        pid = c.execute(
            text(
                "select pid from pg_locks where locktype = 'advisory' and granted"
                " and objsubid = 2 and classid = hashtext('gm_chat')::oid"
                " and objid = hashtext('c-6')::oid"
            )
        ).scalar_one()
        c.execute(text("select pg_terminate_backend(:pid)"), {"pid": pid})
    try:
        with conversation_turn("c-6", wait_seconds=5):
            pass
    finally:
        release.set()
        t.join(10)  # the holder's own release fails quietly on its dead connection
    assert not t.is_alive()


# ---- real turns against a mocked model ---------------------------------------------------


class ModelCalls:
    """What the mocked model API was asked, and its pacing."""

    def __init__(self, calls: list[dict], state: dict):
        self.calls, self.state = calls, state

    def by_start(self) -> list[dict]:
        return sorted(self.calls, key=lambda c: c["start"])


@pytest.fixture
def model(engine, monkeypatch):
    """The Anthropic API answering "answer N" to the Nth request, slowly, keeping what it saw."""
    calls: list[dict] = []
    state = {"delay": 0.4}

    async def handler(request):
        call = {"start": time.monotonic(), "body": json.loads(request.content), "n": len(calls) + 1}
        calls.append(call)
        await asyncio.sleep(state["delay"])
        call["end"] = time.monotonic()
        return httpx2.Response(
            200,
            json={
                "id": f"msg_{call['n']}",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": [{"type": "text", "text": f"answer {call['n']}"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    def provider(api_key=None, **kw):
        client = anthropic.AsyncAnthropic(
            api_key="k",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        return REAL_PROVIDER(anthropic_client=client)

    monkeypatch.setattr(provider_module, "AnthropicProvider", provider)
    monkeypatch.setattr(gm_chat, "_AGENT", None)
    wipe()
    make_team("tt", TEAM)
    set_channel("front-office", GENERAL)
    install_settings(monkeypatch, settings())
    FakeDiscord().install(monkeypatch)
    monkeypatch.setattr(process, "post_ops", lambda *a, **k: None)
    yield ModelCalls(calls, state)
    wipe()
    gm_chat._AGENT = None


def _history(key: str) -> tuple[list[str], list[str]]:
    """(owner messages, GM answers) in the stored conversation, in order."""
    with session_scope() as s:
        stored = ModelMessagesTypeAdapter.validate_python(s.get(Conversation, key).messages)
    asked, answered = [], []
    for m in stored:
        for part in m.parts:
            if isinstance(m, ModelRequest) and isinstance(part, UserPromptPart):
                asked.append(part.content)
            if isinstance(m, ModelResponse) and isinstance(part, TextPart):
                answered.append(part.content)
    return asked, answered


def test_a_hub_turn_and_a_discord_turn_on_one_conversation_run_one_after_the_other(model):
    request_id = add_request(**chat_values("a question from the hub"))  # the general chat
    discord_turn = _run(gm_chat.chat, str(GENERAL), None, "a question from discord", OWNER)
    hub_turn = _run(process.process_next, "chat")
    discord_turn.join(30)
    hub_turn.join(30)

    first, second = model.by_start()
    assert len(model.calls) == 2
    assert second["start"] >= first["end"], "the second turn waited for the first to finish"

    # the second turn's model call saw the first exchange: they share one memory
    seen = json.dumps(second["body"]["messages"])
    assert "answer 1" in seen
    assert "a question from discord" in seen and "a question from the hub" in seen

    # and nothing was lost: both exchanges are in the stored conversation
    asked, answered = _history(str(GENERAL))
    assert len(asked) == len(answered) == 2
    assert sorted(a.split("\n\n")[-1] for a in asked) == [
        "a question from discord",
        "a question from the hub",
    ]
    assert answered == ["answer 1", "answer 2"]

    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert messages(request_id)[-1][0] == "gm"
    # the GM's usual accounting happened for both turns, the hub's included
    assert (count(AgentReport), count(ModelCall)) == (2, 2)


def test_two_messages_typed_in_discord_at_once_are_both_remembered(model):
    """The race that predates the hub: two overlapping turns each rewrote the history."""
    a = _run(gm_chat.chat, str(TEAM), "tt", "first thing", OWNER)
    b = _run(gm_chat.chat, str(TEAM), "tt", "second thing", OWNER)
    a.join(30)
    b.join(30)
    first, second = model.by_start()
    assert second["start"] >= first["end"]
    asked, answered = _history(str(TEAM))
    assert len(asked) == len(answered) == 2
    assert {q.split("\n\n")[-1] for q in asked} == {"first thing", "second thing"}


def test_a_hub_turn_behind_a_discord_turn_is_not_timed_out_for_waiting(model, monkeypatch):
    """Review 2026-10-10: the hub's eight-minute timer ran while its turn queued for the lock."""
    monkeypatch.setattr(process, "CHAT_DEADLINE_SECONDS", 0.5)
    model.state["delay"] = 0.1
    holding, release = threading.Event(), threading.Event()

    def discord_turn():
        with conversation_turn(str(GENERAL)):  # a Discord message being answered
            holding.set()
            release.wait(10)

    held = _run(discord_turn)
    holding.wait(5)
    request_id = add_request(**chat_values("Is he fine?"))  # the general conversation
    hub = _run(process.process_next, "chat")
    try:
        time.sleep(1.0)  # twice the hub's whole deadline, spent waiting
        assert get_request(request_id).status == "working"
    finally:
        release.set()  # a failure here must not leave the conversation held for the next test
        hub.join(30)
        held.join(10)

    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert messages(request_id)[-1] == ("gm", "answer 1")


def test_hub_chats_through_the_real_chat_leave_the_channel_log_alone(model):
    """The log has eight slots for cards, notes and game updates; chat belongs in the history."""
    seeded = [
        "[card #12] Start Runner Two over Runner One",
        "Achane: torn ACL, out for the season. Move to IR.",
    ]
    for entry in seeded:
        log_channel_post(TEAM, entry, role="gm")
    model.state["delay"] = 0.05
    for i in range(5):
        request_id = add_request(**chat_values(f"question {i}", "tt"))
        _run(process.process_next, "chat").join(30)
        assert get_request(request_id).outcome == "replied"
    with session_scope() as s:
        assert [e["text"] for e in get_setting(s, f"channel_log:{TEAM}")] == seeded
    asked, answered = _history(str(TEAM))
    assert len(asked) == len(answered) == 5, "the exchange lives in the shared history"


def test_different_conversations_still_run_side_by_side(model):
    """The harness can overlap turns, so the serial result above is the lock's doing."""
    model.state["delay"] = 1.5  # a wide window: both requests are in flight together
    team_turn = _run(gm_chat.chat, str(TEAM), "tt", "about the team", OWNER)
    general_turn = _run(gm_chat.chat, str(GENERAL), None, "about the league", OWNER)
    team_turn.join(30)
    general_turn.join(30)
    first, second = model.by_start()
    assert second["start"] < first["end"], "different channels do not wait on each other"


def test_a_turn_that_fails_does_not_block_the_next_one(model):
    token = CancellationToken()
    token.cancel()
    failures, answers = [], []

    def cancelled_turn():
        try:
            gm_chat.chat(str(GENERAL), None, "never answered", OWNER, cancel=token)
        except RunCancelled as e:
            failures.append(e)

    _run(cancelled_turn).join(30)
    _run(lambda: answers.append(gm_chat.chat(str(GENERAL), None, "answered", OWNER))).join(30)
    assert len(failures) == 1 and len(answers) == 1 and answers[0].startswith("answer")
    asked, _ = _history(str(GENERAL))
    assert len(asked) == 1, "the cancelled turn left no trace in the memory"


# ---- !reset ---------------------------------------------------------------------------------


def _wait_for_model_call(model: ModelCalls, n: int) -> None:
    """Wait until the n-th request is at the mocked model: that turn holds its conversation."""
    deadline = time.monotonic() + 10
    while len(model.calls) < n and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(model.calls) >= n, "the turn never reached the model"


def test_reset_will_not_clear_a_chat_under_a_running_turn(model, monkeypatch):
    """Review 2026-10-10: a turn rewrites the stored history when it ends, so a !reset typed
    during one cleared the memory and the turn put it all back. It is refused instead."""
    monkeypatch.setattr(commands, "RESET_WAIT_SECONDS", 0.5)
    model.state["delay"] = 0.05
    _run(gm_chat.chat, str(TEAM), "tt", "old topic", OWNER).join(30)  # memory: one exchange
    model.state["delay"] = 1.5
    request_id = add_request(**chat_values("new question", "tt"))
    hub = _run(process.process_next, "chat")  # the hub's turn: holds the chat, waits on the model
    _wait_for_model_call(model, 2)

    reply = commands.owner_command("!reset", TEAM)
    hub.join(30)

    assert "middle of an answer" in reply and "cleared" not in reply
    assert get_request(request_id).outcome == "replied"
    asked, _ = _history(str(TEAM))
    assert [a.split("\n\n")[-1] for a in asked] == ["old topic", "new question"]


def test_reset_waits_out_a_turn_that_is_nearly_done_then_clears_everything(model, monkeypatch):
    monkeypatch.setattr(commands, "RESET_WAIT_SECONDS", 20)
    model.state["delay"] = 0.8
    request_id = add_request(**chat_values("a question", "tt"))
    hub = _run(process.process_next, "chat")
    _wait_for_model_call(model, 1)

    reply = commands.owner_command("!reset", TEAM)
    hub.join(30)

    assert "cleared" in reply
    assert get_request(request_id).outcome == "replied"
    with session_scope() as s:
        assert s.get(Conversation, str(TEAM)) is None, "the finished turn's exchange went too"


def test_reset_is_not_held_up_by_a_turn_in_another_chat(model, monkeypatch):
    monkeypatch.setattr(commands, "RESET_WAIT_SECONDS", 0.3)
    model.state["delay"] = 0.05
    _run(gm_chat.chat, str(TEAM), "tt", "something to forget", OWNER).join(30)
    holding, release = threading.Event(), threading.Event()

    def other_chats_turn():
        with conversation_turn(str(GENERAL)):
            holding.set()
            release.wait(10)

    t = _run(other_chats_turn)
    holding.wait(5)
    try:
        assert "cleared" in commands.owner_command("!reset", TEAM)
    finally:
        release.set()
        t.join(10)
