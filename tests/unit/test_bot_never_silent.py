"""Every owner message to the GM ends in an answer or a visible error, within a bounded time.

The fake channel applies Discord's own content rules (blank -> 50006, over 2000 -> 50035), so a
reply Discord would reject fails here too. 2026-10-09: a plain owner message got nothing.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import discord
import pytest
from sqlalchemy.exc import OperationalError

from front_office.agents import gm_chat
from front_office.chat import discord_bot
from front_office.chat.conversation import ConversationBusy
from front_office.chat.discord_bot import ANSWERED, FAILED, SEEN, FrontOfficeBot, _chunks
from front_office.settings import Settings

OWNER = 801687583599230996


def _http_error(status: int, code: int, text: str) -> discord.HTTPException:
    return discord.HTTPException(
        SimpleNamespace(status=status, reason="x"), {"code": code, "message": text}
    )


class Channel:
    def __init__(self, name="team-locker-room-guy", fail_typing=False, fail_sends=0, id=555):
        self.id, self.name = id, name  # one id is one conversation: turns in it run in order
        self.sent: list[str] = []
        self.fail_typing, self.fail_sends = fail_typing, fail_sends

    def typing(self):
        ch = self

        class _T:
            async def __aenter__(self):
                if ch.fail_typing:
                    raise discord.Forbidden(
                        SimpleNamespace(status=403, reason="x"),
                        {"code": 50013, "message": "Missing Permissions"},
                    )

            async def __aexit__(self, *a):
                return False

        return _T()

    async def send(self, content: str):
        if self.fail_sends:
            self.fail_sends -= 1
            raise _http_error(503, 0, "upstream")
        if not content.strip():
            raise _http_error(400, 50006, "Cannot send an empty message")
        if len(content) > 2000:
            raise _http_error(400, 50035, "Must be 2000 or fewer in length.")
        self.sent.append(content)


def _message(channel: Channel, content="Why not just drop him?"):
    reactions: list[str] = []

    async def add_reaction(emoji):
        reactions.append(emoji)

    msg = SimpleNamespace(
        id=9001,
        author=SimpleNamespace(id=OWNER, bot=False),
        content=content,
        channel=channel,
        mentions=[],
        reference=None,
        attachments=[],
        add_reaction=add_reaction,
    )
    return msg, reactions


@pytest.fixture
def bot(monkeypatch):
    settings = Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x")
    b = FrontOfficeBot(settings)
    monkeypatch.setattr(type(b), "user", property(lambda self: SimpleNamespace(id=42)))
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: True))
    b.ops_posts = []
    monkeypatch.setattr(b, "_ops", lambda text: b.ops_posts.append(text))
    return b


def _chat(monkeypatch, fn):
    monkeypatch.setattr(FrontOfficeBot, "chat_fn", staticmethod(fn))


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    "text",
    [
        "",
        " ",
        "\n\n",
        "\n \n\n",
        "x" * 5000,
        "Drop him.\n" + "\n".join(f"- {'detail ' * 20}{i}" for i in range(14)),
        "y" * 2001,
        "lead\n\n" + ("word " * 600) + "\n\nafter",
    ],
)
def test_chunks_are_never_blank_and_never_over_the_limit(text):
    chunks = _chunks(text)
    assert all(c.strip() and len(c) <= 1900 for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())  # nothing lost
    assert (chunks == []) == (not text.strip())


async def test_normal_turn_answers_and_marks_the_message(bot, monkeypatch):
    _chat(monkeypatch, lambda *a, **k: "Hold him: Personnel says the snaps come back.")
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert ch.sent == ["Hold him: Personnel says the snaps come back."]
    assert reactions == [SEEN, ANSWERED]


async def test_blank_reply_gets_a_visible_line_not_silence(bot, monkeypatch):
    _chat(monkeypatch, lambda *a, **k: "\n\n")
    ch = Channel()
    msg, _ = _message(ch)
    await bot.on_message(msg)
    assert len(ch.sent) == 1 and "came up empty" in ch.sent[0]


async def test_long_single_newline_reply_posts_in_full(bot, monkeypatch):
    reply = "Drop him.\n" + "\n".join(f"- {'because ' * 40}{i}" for i in range(14))
    _chat(monkeypatch, lambda *a, **k: reply)
    ch = Channel()
    msg, _ = _message(ch)
    await bot.on_message(msg)
    assert len(ch.sent) >= 2
    assert "".join("".join(ch.sent).split()) == "".join(reply.split())


async def test_failed_send_is_reported_in_the_channel_and_ops(bot, monkeypatch):
    _chat(monkeypatch, lambda *a, **k: "an answer")
    ch = Channel(fail_sends=1)
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert ch.sent == ["My answer failed to post (HTTPException). Ask again."]
    assert reactions[-1] == FAILED and bot.ops_posts


async def test_claim_failure_is_visible(bot, monkeypatch):
    def boom(mid):
        raise OperationalError("insert", {}, Exception("server closed the connection"))

    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(boom))
    _chat(monkeypatch, lambda *a, **k: "never")
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert len(ch.sent) == 1 and "OperationalError" in ch.sent[0]
    assert reactions == [SEEN, FAILED] and bot.ops_posts


async def test_a_hung_claim_is_bounded(bot, monkeypatch):
    monkeypatch.setattr(discord_bot, "CLAIM_TIMEOUT", 0.2)
    release = threading.Event()
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: release.wait(5)))
    ch = Channel()
    msg, _ = _message(ch)
    t0 = time.monotonic()
    await bot.on_message(msg)
    release.set()
    assert time.monotonic() - t0 < 1.5
    assert len(ch.sent) == 1 and "TimeoutError" in ch.sent[0]


async def test_typing_failure_does_not_stop_the_answer(bot, monkeypatch):
    _chat(monkeypatch, lambda *a, **k: "answer anyway")
    ch = Channel(fail_typing=True)
    msg, _ = _message(ch)
    await bot.on_message(msg)
    assert ch.sent == ["answer anyway"]


async def test_chat_error_is_visible(bot, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("model down")

    _chat(monkeypatch, boom)
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert len(ch.sent) == 1 and ch.sent[0].startswith("I couldn't answer that (RuntimeError)")
    assert reactions[-1] == FAILED


async def test_slow_turn_gets_an_interim_note_then_a_visible_deadline(bot, monkeypatch):
    monkeypatch.setattr(discord_bot, "ACK_AFTER", 0.2)
    monkeypatch.setattr(discord_bot, "CHAT_DEADLINE", 0.6)
    tokens = []

    def slow(*a, cancel=None, **k):
        tokens.append(cancel)
        t0 = time.monotonic()
        while not cancel.cancelled and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        return "too late"

    _chat(monkeypatch, slow)
    ch = Channel()
    msg, reactions = _message(ch)
    t0 = time.monotonic()
    await bot.on_message(msg)
    await _settle()
    assert time.monotonic() - t0 < 1.5
    assert [s.split(":")[0].split(" ")[0:2] for s in ch.sent] == [["Still", "on"], ["I", "gave"]]
    assert tokens[0].cancelled and reactions[-1] == FAILED and bot.ops_posts


async def test_chat_does_not_queue_behind_a_busy_default_executor(bot, monkeypatch):
    loop = asyncio.get_running_loop()
    busy = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(busy)
    release = threading.Event()
    blocker = loop.run_in_executor(None, release.wait, 5)  # a job lane holding the only thread
    _chat(monkeypatch, lambda *a, **k: "answered")
    ch = Channel()
    msg, _ = _message(ch)
    try:
        await asyncio.wait_for(bot.on_message(msg), 2)
    finally:
        release.set()
        await blocker
    assert ch.sent == ["answered"]


async def test_cancelled_turn_is_logged_not_swallowed(bot, monkeypatch, caplog):
    _chat(monkeypatch, lambda *a, **k: time.sleep(0.5) or "late")
    ch = Channel()
    msg, _ = _message(ch)
    task = asyncio.create_task(bot.on_message(msg))
    await asyncio.sleep(0.1)
    with caplog.at_level(logging.WARNING, logger="front_office.chat.discord_bot"):
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "handling cancelled" in caplog.text


async def test_on_error_reaches_ops(monkeypatch):
    from front_office.chat import cards

    posted = []
    monkeypatch.setattr(cards, "post_ops", lambda text, **k: posted.append(text))
    b = FrontOfficeBot(Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x"))
    try:
        raise ValueError("bad payload")
    except ValueError:
        await b.on_error("on_message")
    for _ in range(50):
        if posted:
            break
        await asyncio.sleep(0.02)
    assert posted and "ValueError" in posted[0] and "on_message" in posted[0]


async def test_reconnect_that_lost_events_is_announced(bot, monkeypatch):
    recorded = []
    monkeypatch.setattr(discord_bot, "_record_marking", lambda owner, guild: recorded.append(owner))
    await bot.on_ready()
    await bot.on_ready()
    assert "listening" in bot.ops_posts[0] and "re-identified" in bot.ops_posts[1]
    assert recorded == [OWNER], "the marking start is recorded once per process, on first ready"


def test_marking_start_is_kept_across_restarts(engine):
    """The watchdog judges only messages after the first marking start; a restart keeps it."""
    from sqlalchemy import text

    from front_office.db.session import get_setting, session_scope

    try:
        discord_bot._record_marking(OWNER, 1234)
        with session_scope() as s:
            first = get_setting(s, discord_bot.MARKS_SINCE_KEY)
            assert get_setting(s, discord_bot.OWNER_KEY) == OWNER
            assert get_setting(s, discord_bot.GUILD_KEY) == 1234
        time.sleep(0.01)
        discord_bot._record_marking(OWNER)
        with session_scope() as s:
            assert get_setting(s, discord_bot.MARKS_SINCE_KEY) == first
    finally:
        with session_scope() as s:
            s.execute(text("delete from settings where key like 'discord:%'"))


async def test_uncached_channel_is_looked_up_not_ignored(bot, monkeypatch):
    """A PartialMessageable (channel not in the gateway cache) has no name; should_engage then
    said "not a GM channel" and the owner got nothing."""
    _chat(monkeypatch, lambda *a, **k: "answered")
    real = Channel()

    async def fetch_channel(cid):
        return real

    monkeypatch.setattr(bot, "fetch_channel", fetch_channel)
    msg, _ = _message(SimpleNamespace(id=555))
    await bot.on_message(msg)
    assert real.sent == ["answered"]


async def test_image_only_message_reaches_the_gm(bot, monkeypatch):
    calls = []
    _chat(
        monkeypatch, lambda key, slug, text, owner, images=None, **k: calls.append(images) or "ok"
    )
    ch = Channel()
    msg, _ = _message(ch, content="")
    msg.attachments = [SimpleNamespace(url="https://cdn/x.png", content_type="image/png")]
    await bot.on_message(msg)
    assert calls == [["https://cdn/x.png"]] and ch.sent == ["ok"]


async def test_commands_never_wait_behind_busy_gm_turns(bot, monkeypatch):
    """Review 2026-10-09: with every chat thread busy, a claim timed out and !kill never ran."""
    from front_office.execution import commands

    release = threading.Event()
    _chat(monkeypatch, lambda *a, **k: release.wait(5) and "late answer")
    monkeypatch.setattr(commands, "owner_command", lambda content, cid: f"ran {content}")
    turns = []
    for i in range(discord_bot.CHAT_THREADS):
        msg, _ = _message(Channel(name=f"team-t{i}", id=600 + i))
        msg.id = 100 + i
        turns.append(asyncio.create_task(bot.on_message(msg)))
    await asyncio.sleep(0.2)
    ch = Channel(name="front-office")
    replies = []

    async def reply(text, mention_author=False):
        replies.append(text)

    kill, reactions = _message(ch, content="!kill on")
    kill.reply = reply
    try:
        await asyncio.wait_for(bot.on_message(kill), 2)
    finally:
        release.set()
        await asyncio.gather(*turns)
    await _settle()
    assert replies == ["ran !kill on"] and reactions == [SEEN, ANSWERED] and not bot.ops_posts


async def test_a_turn_past_the_thread_limit_queues_visibly_then_answers(bot, monkeypatch):
    release = threading.Event()
    calls = []

    def chat(key, slug, text, owner, images=None, **k):
        calls.append(text)
        if text != "fifth":
            release.wait(5)
        return f"answer to {text}"

    _chat(monkeypatch, chat)
    busy = []
    for i in range(discord_bot.CHAT_THREADS):
        msg, _ = _message(Channel(name=f"team-t{i}", id=600 + i), content=f"q{i}")
        busy.append(asyncio.create_task(bot.on_message(msg)))
    await asyncio.sleep(0.2)
    ch = Channel()
    fifth, reactions = _message(ch, content="fifth")
    task = asyncio.create_task(bot.on_message(fifth))
    await asyncio.sleep(0.3)
    assert ch.sent == ["Queued behind answers already in progress; I'll get to this."]
    assert "fifth" not in calls, "it waits for a thread instead of starting its clock in a queue"
    release.set()
    await asyncio.wait_for(asyncio.gather(task, *busy), 5)
    await _settle()
    assert ch.sent[-1] == "answer to fifth" and reactions[-1] == ANSWERED


async def test_a_file_the_gm_cannot_read_gets_a_visible_answer(bot, monkeypatch):
    called = []
    _chat(monkeypatch, lambda *a, **k: called.append(a) or "never")
    ch = Channel()
    msg, reactions = _message(ch, content="")
    msg.attachments = [SimpleNamespace(filename="offer.pdf", content_type="application/pdf")]
    await bot.on_message(msg)
    await _settle()
    assert not called
    assert len(ch.sent) == 1 and "offer.pdf" in ch.sent[0] and "text and images" in ch.sent[0]
    assert reactions == [SEEN, ANSWERED]


async def test_a_cli_session_neither_answers_nor_announces(monkeypatch):
    settings = Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x")
    b = FrontOfficeBot(settings, listen=False)
    monkeypatch.setattr(type(b), "user", property(lambda self: SimpleNamespace(id=42)))
    claims, posts = [], []
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: claims.append(mid)))
    monkeypatch.setattr(b, "_ops", lambda text: posts.append(text))
    monkeypatch.setattr(
        discord_bot, "_record_marking", lambda *a: (_ for _ in ()).throw(AssertionError)
    )
    await b.on_ready()
    ch = Channel()
    msg, reactions = _message(ch)
    await b.on_message(msg)
    await _settle()
    assert not posts and not claims and not ch.sent and not reactions


# ---- one turn at a time per chat; the clock starts when the turn does ---------------------------


class TimedChannel(Channel):
    """A channel that remembers when each message was posted."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.at: list[tuple[float, str]] = []

    async def send(self, content: str):
        await super().send(content)
        self.at.append((time.monotonic(), content))

    def when(self, prefix: str) -> float:
        return next(t for t, c in self.at if c.startswith(prefix))


async def test_a_message_queued_behind_a_hub_turn_waits_without_spending_its_deadline(
    engine, bot, monkeypatch
):
    """Review 2026-10-10: a Discord turn behind a hub turn spent its own ten minutes waiting on
    the lock, posted a false "Still on it", and was cancelled without ever running the model.
    Scaled 1:300: ACK_AFTER 120 s, CHAT_DEADLINE 600 s, a hub turn longer than all of it."""
    monkeypatch.setattr(discord_bot, "ACK_AFTER", 0.4)
    monkeypatch.setattr(discord_bot, "CHAT_DEADLINE", 2)
    ran: list[str] = []

    def fake_turn(key, team_slug, text, owner_id, images, *, cancel, sent_at=None, hub=False):
        ran.append(text)
        if text.startswith("hub:"):
            time.sleep(3.0)  # longer than the Discord turn's whole 2 s budget
        return f"answer to {text}"

    monkeypatch.setattr(gm_chat, "_run_turn", fake_turn)
    hub = threading.Thread(
        target=gm_chat.chat, args=("555", "locker-room-guy", "hub: should I drop him?", OWNER)
    )
    hub.start()
    time.sleep(0.3)  # the hub turn holds conversation 555, the team channel's

    channel = Channel()
    msg, reactions = _message(channel, "and who replaces him?")
    await bot.on_message(msg)
    hub.join(10)
    await _settle()

    assert channel.sent == [discord_bot.WAITING_NOTE, "answer to and who replaces him?"]
    assert reactions == [SEEN, ANSWERED] and not bot.ops_posts
    assert ran == ["hub: should I drop him?", "and who replaces him?"]


async def test_after_the_wait_the_turn_gets_the_full_clock_for_its_own_work(
    engine, bot, monkeypatch
):
    monkeypatch.setattr(discord_bot, "ACK_AFTER", 0.4)
    monkeypatch.setattr(discord_bot, "CHAT_DEADLINE", 2)
    began: list[float] = []

    def fake_turn(key, team_slug, text, owner_id, images, *, cancel, sent_at=None, hub=False):
        if text.startswith("hub:"):
            time.sleep(1.2)
            return "hub done"
        began.append(time.monotonic())
        time.sleep(0.9)  # over ACK_AFTER, well under the deadline
        return "discord done"

    monkeypatch.setattr(gm_chat, "_run_turn", fake_turn)
    hub = threading.Thread(target=gm_chat.chat, args=("555", "locker-room-guy", "hub: q", OWNER))
    hub.start()
    time.sleep(0.3)
    channel = TimedChannel()
    msg, reactions = _message(channel, "and then?")
    await bot.on_message(msg)
    hub.join(10)
    await _settle()

    assert [c.split(":")[0] for _, c in channel.at] == [
        discord_bot.WAITING_NOTE.split(":")[0],
        "Still on it",
        "discord done",
    ]
    # the interim note came ACK_AFTER after the turn began, not ACK_AFTER after the message
    assert channel.when("Still on it") >= began[0] + 0.3
    assert reactions == [SEEN, ANSWERED] and not bot.ops_posts


async def test_a_turn_that_hangs_after_waiting_is_still_cancelled_at_its_own_deadline(
    engine, bot, monkeypatch
):
    monkeypatch.setattr(discord_bot, "ACK_AFTER", 0.3)
    monkeypatch.setattr(discord_bot, "CHAT_DEADLINE", 1.0)
    began: list[float] = []

    def fake_turn(key, team_slug, text, owner_id, images, *, cancel, sent_at=None, hub=False):
        if text.startswith("hub:"):
            time.sleep(0.8)
            return "hub done"
        began.append(time.monotonic())
        while not cancel.cancelled:
            time.sleep(0.01)
        return "too late"

    monkeypatch.setattr(gm_chat, "_run_turn", fake_turn)
    hub = threading.Thread(target=gm_chat.chat, args=("555", "locker-room-guy", "hub: q", OWNER))
    hub.start()
    time.sleep(0.2)
    channel = TimedChannel()
    msg, reactions = _message(channel, "and then?")
    await bot.on_message(msg)
    hub.join(10)
    await _settle()

    assert channel.when("I gave up after") >= began[0] + 0.9, "a full deadline, from its own start"
    assert reactions[-1] == FAILED and bot.ops_posts and "deadline" in bot.ops_posts[0]


async def test_a_turn_that_reports_waiting_has_no_clock_until_it_begins(bot, monkeypatch):
    monkeypatch.setattr(discord_bot, "ACK_AFTER", 0.3)
    monkeypatch.setattr(discord_bot, "CHAT_DEADLINE", 0.8)

    def chat(key, slug, text, owner, images=None, *, on_wait=None, on_acquired=None, **k):
        on_wait()
        time.sleep(1.2)  # longer than the whole deadline
        on_acquired()
        time.sleep(0.1)
        return "ok"

    _chat(monkeypatch, chat)
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert ch.sent == [discord_bot.WAITING_NOTE, "ok"] and reactions == [SEEN, ANSWERED]


async def test_the_waiting_note_is_said_once_even_if_the_turn_waits_twice(bot, monkeypatch):
    """Behind an earlier message in this process, then behind a hub turn: one note."""
    release = threading.Event()

    def chat(key, slug, text, owner, images=None, *, on_wait=None, on_acquired=None, **k):
        if text == "first":
            release.wait(5)
        else:
            on_wait()
            on_acquired()
        return f"answer to {text}"

    _chat(monkeypatch, chat)
    ch = Channel(id=720)
    first, _ = _message(ch, content="first")
    second, _ = _message(ch, content="second")
    held = asyncio.create_task(bot.on_message(first))
    await asyncio.sleep(0.1)
    queued = asyncio.create_task(bot.on_message(second))
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(held, queued)
    assert ch.sent == [discord_bot.WAITING_NOTE, "answer to first", "answer to second"]


async def test_messages_queued_in_one_chat_hold_no_slot_so_other_chats_are_not_starved(
    bot, monkeypatch
):
    release = threading.Event()
    started: list[str] = []

    def chat(key, slug, text, owner, images=None, **k):
        started.append(text)
        if text.startswith("a"):
            release.wait(5)
        return f"answer to {text}"

    _chat(monkeypatch, chat)
    chat_a, chat_b = Channel(id=701), Channel(name="team-b", id=702)
    queued = []
    for i in range(discord_bot.CHAT_THREADS + 1):  # more messages than slots, all in one chat
        msg, _ = _message(chat_a, content=f"a{i}")
        queued.append(asyncio.create_task(bot.on_message(msg)))
        await asyncio.sleep(0.05)  # they arrive one after another, as an owner's do
    await asyncio.sleep(0.15)

    msg_b, reactions_b = _message(chat_b, content="b")
    await asyncio.wait_for(bot.on_message(msg_b), 2)  # not stuck behind chat A's queue
    await _settle()
    assert chat_b.sent == ["answer to b"] and reactions_b == [SEEN, ANSWERED]
    assert started == ["a0", "b"], "one turn at a time in chat A"
    assert chat_a.sent.count(discord_bot.WAITING_NOTE) == discord_bot.CHAT_THREADS
    assert not any("Queued behind" in c for c in chat_a.sent), "no message was short of a slot"

    release.set()
    await asyncio.wait_for(asyncio.gather(*queued), 5)
    assert started[2:] == ["a1", "a2", "a3", "a4"], "first come, first served"
    assert [c for c in chat_a.sent if c.startswith("answer")] == [
        f"answer to a{i}" for i in range(discord_bot.CHAT_THREADS + 1)
    ]


async def test_a_message_gives_up_waiting_for_the_one_before_it_in_its_chat(bot, monkeypatch):
    monkeypatch.setattr(discord_bot, "QUEUE_WAIT", 0.3)
    release = threading.Event()
    _chat(monkeypatch, lambda *a, **k: release.wait(5) and "late answer")
    ch = Channel(id=703)
    first, _ = _message(ch, content="first")
    second, reactions = _message(ch, content="second")
    held = asyncio.create_task(bot.on_message(first))
    await asyncio.sleep(0.1)
    await asyncio.wait_for(bot.on_message(second), 2)
    await _settle()
    assert ch.sent == [discord_bot.WAITING_NOTE, discord_bot.GAVE_UP_WAITING]
    assert reactions == [SEEN, FAILED] and bot.ops_posts and "gave up waiting" in bot.ops_posts[0]
    release.set()
    await held
    assert ch.sent[-1] == "late answer", "the earlier message is unaffected"


async def test_a_turn_the_lock_gave_up_on_says_so_instead_of_blaming_the_model(bot, monkeypatch):
    def busy(*a, **k):
        raise ConversationBusy("an earlier turn on this chat did not finish in time")

    _chat(monkeypatch, busy)
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert ch.sent == [discord_bot.GAVE_UP_WAITING] and reactions == [SEEN, FAILED]
    assert bot.ops_posts and "gave up waiting" in bot.ops_posts[0]


async def test_a_dead_model_key_is_named_in_the_reply(bot, monkeypatch):
    """2026-10-15: the owner got "I couldn't answer that (ModelHTTPError)" for an expired key."""
    from pydantic_ai.exceptions import ModelHTTPError

    def expired(*a, **k):
        raise ModelHTTPError(
            401,
            "claude-opus-5-5",
            body={"error": {"type": "authentication_error", "message": "invalid x-api-key"}},
        )

    _chat(monkeypatch, expired)
    ch = Channel()
    msg, reactions = _message(ch)
    await bot.on_message(msg)
    await _settle()
    assert len(ch.sent) == 1 and "Anthropic rejected our API key" in ch.sent[0]
    assert "invalid x-api-key" in ch.sent[0] and reactions[-1] == FAILED
