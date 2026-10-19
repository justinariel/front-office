"""Owner messages a dead worker took, or sent while none was connected, are answered (D61).
2026-10-18: "yeah, you should drop" died with its worker mid-turn, and "drop Achane" and "drop"
arrived while no worker was connected; Discord replays neither."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from front_office import inflight
from front_office.chat import claims, discord_bot
from front_office.chat.discord_bot import ANSWERED, RESTARTED_NOTE, SEEN, FrontOfficeBot
from front_office.db.models import HandledMessage, Heartbeat
from front_office.db.session import session_scope
from front_office.settings import Settings

OWNER = 801687583599230996


@pytest.fixture
def me(engine, monkeypatch):
    def clean():
        with session_scope() as s:
            s.execute(delete(HandledMessage))
            s.execute(delete(Heartbeat).where(Heartbeat.worker_id.like("host-%")))

    clean()
    monkeypatch.setattr(claims, "get_settings", lambda: SimpleNamespace(worker_id="host-a-200"))
    yield
    clean()


def _claimed_by(owner: str, message_id: int, beat_ago: timedelta | None = None) -> None:
    with session_scope() as s:
        s.add(HandledMessage(message_id=message_id, claimed_by=owner))
        if beat_ago is not None:
            s.add(Heartbeat(worker_id=owner, last_beat_at=datetime.now(UTC) - beat_ago))


def test_a_message_held_by_an_earlier_process_in_this_container_is_taken_over(me):
    _claimed_by("host-a-74", 1, beat_ago=timedelta(seconds=5))  # still looks alive: it is not
    assert claims.take_over_message(1)


def test_a_message_held_by_a_live_worker_elsewhere_is_left_to_it(me):
    _claimed_by("host-b-80", 2, beat_ago=timedelta(seconds=5))  # a deploy's overlap
    assert not claims.take_over_message(2)


def test_a_message_held_by_a_worker_that_stopped_beating_is_taken_over(me):
    _claimed_by("host-b-80", 3, beat_ago=timedelta(minutes=5))
    assert claims.take_over_message(3)
    _claimed_by("host-c-81", 4)  # never beat at all
    assert claims.take_over_message(4)


def test_a_message_held_by_an_earlier_boot_with_the_same_pid_is_taken_over(me, monkeypatch):
    """A container restarted in place can reuse the pid; the boot suffix tells them apart."""
    monkeypatch.setattr(
        claims, "get_settings", lambda: SimpleNamespace(worker_id="host-a-7.a1b2c3")
    )
    _claimed_by("host-a-7.ffee00", 7, beat_ago=timedelta(seconds=5))
    assert claims.take_over_message(7)
    _claimed_by("host-a-7", 8, beat_ago=timedelta(seconds=5))  # written before the suffix
    assert claims.take_over_message(8)


def test_a_message_this_worker_holds_is_not_taken_again(me):
    _claimed_by("host-a-200", 5)
    assert not claims.take_over_message(5)
    assert claims.take_over_message(6), "never claimed: simply claimed"
    assert not claims.claim_message(6)


class History:
    def __init__(self, messages):
        self.id, self.name = 555, "front-office"
        self.messages, self.sent = messages, []

    def history(self, *, after, oldest_first, limit):
        assert oldest_first and limit <= 50
        msgs = [m for m in self.messages if m.created_at > after]

        async def gen():
            for m in msgs:
                yield m

        return gen()

    def typing(self):
        class _T:
            async def __aenter__(self):
                return None

            async def __aexit__(self, *a):
                return False

        return _T()

    async def send(self, content):
        self.sent.append(content)


def _message(channel, mid, content, ago, reactions=()):
    marks: list[str] = []
    reactions = [SimpleNamespace(emoji=e, me=True) for e in reactions]

    async def add_reaction(emoji):  # as on Discord, the bot's own mark shows on the message
        marks.append(emoji)
        reactions.append(SimpleNamespace(emoji=emoji, me=True))

    async def reply(content, mention_author=False):
        channel.sent.append(content)

    return SimpleNamespace(
        id=mid,
        author=SimpleNamespace(id=OWNER, bot=False),
        content=content,
        channel=channel,
        created_at=datetime.now(UTC) - ago,
        mentions=[],
        reference=None,
        attachments=[],
        reactions=reactions,
        add_reaction=add_reaction,
        reply=reply,
        marks=marks,
    )


@pytest.fixture
def bot(monkeypatch):
    settings = Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x")
    b = FrontOfficeBot(settings)
    monkeypatch.setattr(type(b), "user", property(lambda self: SimpleNamespace(id=42)))
    monkeypatch.setattr(discord_bot, "CATCH_UP_RETRY", 0)
    b.ops_posts = []
    monkeypatch.setattr(b, "_ops", lambda text: b.ops_posts.append(text))
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555])
    b.took, b.chats = [], []
    # As the claims table does: a message this worker took already is not taken again.
    monkeypatch.setattr(
        FrontOfficeBot,
        "take_over_fn",
        staticmethod(lambda mid: mid not in b.took and (b.took.append(mid) or True)),
    )
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: True))
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(lambda key, slug, text, *a, **k: b.chats.append(text) or f"On it: {text}"),
    )
    return b


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0.01)


async def test_unanswered_messages_are_answered_oldest_first_with_a_note(bot, monkeypatch):
    ch = History([])
    ch.messages = [
        _message(ch, 1, "yeah, you should drop", timedelta(minutes=6), reactions=[SEEN]),
        _message(ch, 2, "?", timedelta(minutes=5), reactions=[SEEN, ANSWERED]),
        _message(ch, 3, "drop Achane", timedelta(minutes=4)),
        _message(ch, 4, "drop", timedelta(minutes=4)),
        _message(ch, 5, "an hour ago", timedelta(minutes=60)),
        _message(ch, 6, "!reset", timedelta(minutes=3)),
    ]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    await bot._catch_up()
    await _settle()
    assert bot.took == [1, 3, 4], "the answered one, the old one and the command are left"
    assert bot.chats == ["yeah, you should drop", "drop Achane", "drop"]
    assert ch.sent == [
        RESTARTED_NOTE,
        "On it: yeah, you should drop",
        RESTARTED_NOTE,
        "On it: drop Achane",
        RESTARTED_NOTE,
        "On it: drop",
    ]
    assert ch.messages[2].marks == [SEEN, ANSWERED]


async def test_a_message_a_live_worker_holds_is_not_answered_twice(bot, monkeypatch):
    ch = History([])
    msg = _message(ch, 7, "drop", timedelta(minutes=2))
    ch.messages = [msg]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)

    def live_worker_answers(mid):  # it holds the message, then answers it before the next look
        msg.reactions.append(SimpleNamespace(emoji=ANSWERED, me=True))
        return False

    monkeypatch.setattr(FrontOfficeBot, "take_over_fn", staticmethod(live_worker_answers))
    await bot._catch_up()
    await _settle()
    assert bot.chats == [] and ch.sent == []


async def test_a_message_whose_holder_dies_after_the_connect_is_answered(bot, monkeypatch):
    """A deploy: the old worker still beats when the new one connects, then dies mid-turn."""
    ch = History([])
    ch.messages = [_message(ch, 9, "drop Achane", timedelta(minutes=1))]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    looks = []
    monkeypatch.setattr(
        FrontOfficeBot,
        "take_over_fn",
        staticmethod(lambda mid: looks.append(mid) or len(looks) > 1),
    )
    await bot._catch_up()
    await _settle()
    assert looks == [9, 9] and bot.chats == ["drop Achane"]


async def test_missed_messages_in_card_threads_are_answered_too(bot, monkeypatch):
    import discord

    ch = History([])
    thread = History([])
    thread.id = 777
    thread.messages = [_message(thread, 11, "drop him instead", timedelta(minutes=2))]
    thread.last_message_id = discord.utils.time_snowflake(datetime.now(UTC))
    ch.threads = [thread]
    monkeypatch.setattr(bot, "get_channel", lambda cid: {555: ch, 777: thread}[cid])
    await bot._catch_up()
    await _settle()
    assert bot.took == [11] and bot.chats == ["drop him instead"]


async def test_a_live_message_waits_behind_the_missed_ones(bot, monkeypatch):
    """Missed 'drop X' and 'add Y', then a live 'never mind': answered in that order."""
    ch = History([])
    ch.messages = [
        _message(ch, 21, "drop X", timedelta(minutes=3)),
        _message(ch, 22, "add Y", timedelta(minutes=2)),
    ]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    live = _message(ch, 23, "never mind", timedelta(seconds=0))
    catching = asyncio.create_task(bot._catch_up())
    await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    await bot.on_message(live)
    await catching
    await _settle()
    assert bot.chats == ["drop X", "add Y", "never mind"]


async def test_a_draining_worker_does_not_take_over_missed_messages(bot, monkeypatch):
    ch = History([])
    ch.messages = [_message(ch, 31, "drop", timedelta(minutes=2))]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    inflight.DRAINING["on"] = True
    try:
        await bot._catch_up()
        await _settle()
    finally:
        inflight.DRAINING["on"] = False
    assert bot.took == [] and ch.sent == []


async def test_a_claimed_message_waiting_for_the_chat_counts_as_in_flight(bot, monkeypatch):
    """A restart must not cut off a message queued behind an earlier one in the same chat."""
    import threading

    release = threading.Event()
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(lambda key, slug, text, *a, **k: release.wait(5) and f"On it: {text}"),
    )
    ch = History([])
    first = asyncio.create_task(bot.on_message(_message(ch, 41, "one", timedelta(0))))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(bot.on_message(_message(ch, 42, "two", timedelta(0))))
    await asyncio.sleep(0.05)
    assert inflight.COUNTS["turns"] >= 2, "the queued one is counted, not only the running one"
    release.set()
    await asyncio.gather(first, second)
    await _settle()
    assert inflight.COUNTS["turns"] == 0, "and the count ends once both are marked"


async def test_a_worker_restarting_itself_leaves_new_messages_to_the_next(bot, monkeypatch):
    claimed = []
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: claimed.append(mid)))
    ch = History([])
    msg = _message(ch, 8, "drop", timedelta(seconds=1))
    inflight.DRAINING["on"] = True
    try:
        await bot.on_message(msg)
        await _settle()
    finally:
        inflight.DRAINING["on"] = False
    assert claimed == [] and bot.chats == [] and msg.marks == [SEEN]


def test_a_turn_ends_its_count_in_its_own_thread_even_with_no_loop_left():
    """The drain waits for turns; a count left behind by a closed loop would wait forever."""
    import threading

    before = inflight.COUNTS["turns"]
    inflight.begin("turns")
    gate = threading.Event()
    thread = threading.Thread(target=inflight.ending("turns", lambda: gate.wait(1)))
    thread.start()
    gate.set()
    thread.join()
    assert inflight.COUNTS["turns"] == before


async def test_a_reconnect_during_a_catch_up_reads_its_own_gap(bot, monkeypatch):
    """The first catch-up is busy in one chat; the gateway re-identifies and the owner writes in
    another chat in the gap. That message must still be answered."""
    import threading

    release = threading.Event()
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(
            lambda key, slug, text, *a, **k: (
                (text != "drop X" or release.wait(5)) and bot.chats.append(text) or f"On it: {text}"
            )
        ),
    )
    a, b = History([]), History([])
    b.id = 556
    a.messages = [_message(a, 51, "drop X", timedelta(minutes=3))]
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555, 556])
    monkeypatch.setattr(bot, "get_channel", lambda cid: {555: a, 556: b}[cid])
    first = asyncio.create_task(bot._catch_up())
    await asyncio.sleep(0.1)  # busy answering "drop X"
    b.messages = [_message(b, 52, "start Bijan", timedelta(seconds=1))]  # sent in the gap
    second = asyncio.create_task(bot._catch_up())  # the re-identify's own catch-up
    await asyncio.sleep(0.1)
    release.set()
    await asyncio.gather(first, second)
    await _settle()
    assert sorted(bot.chats) == ["drop X", "start Bijan"]


async def test_a_live_message_behind_two_missed_ones_does_not_give_up(bot, monkeypatch):
    """Its wait is for the turn ahead, not for the whole catch-up."""
    monkeypatch.setattr(discord_bot, "QUEUE_WAIT", 0.3)

    def slow_chat(key, slug, text, *a, **k):
        import time

        time.sleep(0.2)
        bot.chats.append(text)
        return f"On it: {text}"

    monkeypatch.setattr(FrontOfficeBot, "chat_fn", staticmethod(slow_chat))
    ch = History([])
    ch.messages = [
        _message(ch, 61, "drop X", timedelta(minutes=3)),
        _message(ch, 62, "add Y", timedelta(minutes=2)),
    ]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    catching = asyncio.create_task(bot._catch_up())
    await asyncio.sleep(0.05)
    live = _message(ch, 63, "never mind", timedelta(seconds=0))
    await bot.on_message(live)
    await catching
    await _settle()
    assert bot.chats == ["drop X", "add Y", "never mind"]
    assert discord_bot.GAVE_UP_WAITING not in ch.sent


async def test_a_held_message_is_looked_at_again_while_another_chat_is_slow(bot, monkeypatch):
    import threading

    release = threading.Event()
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(
            lambda key, slug, text, *a, **k: (
                (text != "slow" or release.wait(5)) and bot.chats.append(text) or "ok"
            )
        ),
    )
    slow, held = History([]), History([])
    held.id = 556
    slow.messages = [_message(slow, 71, "slow", timedelta(minutes=2))]
    held.messages = [_message(held, 72, "drop", timedelta(minutes=2))]
    looks = []

    def take_over(mid):
        if mid == 72:
            looks.append(mid)
            return len(looks) > 1  # its holder is gone by the second look
        return True

    monkeypatch.setattr(FrontOfficeBot, "take_over_fn", staticmethod(take_over))
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555, 556])
    monkeypatch.setattr(bot, "get_channel", lambda cid: {555: slow, 556: held}[cid])
    catching = asyncio.create_task(bot._catch_up())
    for _ in range(50):
        await asyncio.sleep(0.01)
        if "drop" in bot.chats:
            break
    assert "drop" in bot.chats, "answered while the other chat is still busy"
    release.set()
    await catching


async def test_a_failed_read_is_looked_at_again(bot, monkeypatch):
    ch = History([])
    ch.messages = [_message(ch, 81, "drop", timedelta(minutes=2))]
    reads = []
    real_history = ch.history

    def flaky_history(**kw):
        reads.append(1)
        if len(reads) == 1:
            raise RuntimeError("discord 503")
        return real_history(**kw)

    ch.history = flaky_history
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    await bot._catch_up()
    await _settle()
    assert len(reads) >= 2 and bot.chats == ["drop"]


def _x_holds(bot, monkeypatch, alive):
    """Deploy overlap: the old worker X won every live claim, and this worker may take one over
    only once X is gone."""
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: False))
    monkeypatch.setattr(FrontOfficeBot, "take_over_fn", staticmethod(lambda mid: not alive["v"]))
    monkeypatch.setattr(discord_bot, "CATCH_UP_RETRY", 0.05)
    monkeypatch.setattr(discord_bot, "CATCH_UP_WINDOW", timedelta(seconds=3))


@pytest.mark.parametrize("held_elsewhere", [False, True])
async def test_a_message_the_old_worker_took_and_died_on_is_answered(
    bot, monkeypatch, held_elsewhere
):
    """D61: X claims a live message during the overlap and the deploy kills X mid-turn. The
    chat is looked at again until the message is answered, whether or not another chat had a
    held message at connect."""
    a, b = History([]), History([])
    b.id = 556
    if held_elsewhere:
        a.messages = [_message(a, 91, "how is the waiver run?", timedelta(seconds=1))]
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555, 556])
    monkeypatch.setattr(bot, "get_channel", lambda cid: {555: a, 556: b}[cid])
    alive = {"v": True}
    _x_holds(bot, monkeypatch, alive)
    catching = asyncio.create_task(bot._catch_up())
    await asyncio.sleep(0.1)  # B had nothing: its first look ended
    live = _message(b, 92, "drop Achane", timedelta(seconds=0))
    b.messages.append(live)
    await bot.on_message(live)  # X claimed it
    alive["v"] = False  # killed by the deploy; its heartbeat goes stale
    await asyncio.sleep(0.5)
    catching.cancel()
    await _settle()
    assert "drop Achane" in bot.chats


def _one_claims_table(bot, monkeypatch):
    def claim(mid):
        if mid in bot.took:
            return False
        bot.took.append(mid)
        return True

    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(claim))
    monkeypatch.setattr(FrontOfficeBot, "take_over_fn", staticmethod(claim))


async def test_a_live_message_at_connect_waits_behind_the_missed_ones(bot, monkeypatch):
    """D61: READY (on_connect), a live message during discord.py's guild wait, then on_ready,
    whose catch-up waits behind the #ops post. The missed message is still answered first."""
    import time

    _one_claims_table(bot, monkeypatch)
    bot._ready_count = 1  # a re-identify

    def slow_ids():
        time.sleep(0.2)
        return [555]

    monkeypatch.setattr(discord_bot, "_gm_channel_ids", slow_ids)
    ch = History([])
    ch.messages = [_message(ch, 21, "drop Achane", timedelta(seconds=40))]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    monkeypatch.setattr(bot, "_spawn", lambda aw: bot._background.add(asyncio.ensure_future(aw)))
    await bot.on_connect()
    live = _message(ch, 23, "never mind, keep Achane", timedelta(seconds=0))
    ch.messages.append(live)
    live_task = asyncio.create_task(bot.on_message(live))
    await asyncio.sleep(0.05)
    await bot.on_ready()
    await asyncio.sleep(0.5)
    await asyncio.gather(live_task, *bot._background)
    await _settle()
    assert bot.chats == ["drop Achane", "never mind, keep Achane"]


@pytest.mark.parametrize("ids_fail", [False, True])
async def test_a_live_message_at_connect_is_not_held_with_nothing_missed(
    bot, monkeypatch, ids_fail
):
    _one_claims_table(bot, monkeypatch)
    if ids_fail:

        def boom():
            raise RuntimeError("db down")

        monkeypatch.setattr(discord_bot, "_gm_channel_ids", boom)
    ch = History([])
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    await bot.on_connect()
    live = _message(ch, 30, "hi", timedelta(seconds=0))
    ch.messages.append(live)
    t = asyncio.create_task(bot.on_message(live))
    await bot._catch_up()
    await asyncio.wait_for(t, 2)
    assert bot.chats == ["hi"]


async def test_a_turn_running_at_reconnect_does_not_hold_other_chats_or_break_order(
    bot, monkeypatch
):
    """D61: a re-identify while a turn runs in chat A. The catch-up queues for A's lock behind
    the turn, which is enough: a live message in B is not held, and A keeps its order."""
    import threading
    import time

    monkeypatch.setattr(discord_bot, "CLAIM_TIMEOUT", 1.0)
    _one_claims_table(bot, monkeypatch)
    release = threading.Event()

    def chat(key, slug, text, *a, **k):
        if text == "long one":
            release.wait(10)
        bot.chats.append(text)
        return f"On it: {text}"

    monkeypatch.setattr(FrontOfficeBot, "chat_fn", staticmethod(chat))
    a, b = History([]), History([])
    b.id, b.name = 556, "team-x"
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555, 556])
    monkeypatch.setattr(bot, "get_channel", lambda cid: {555: a, 556: b}[cid])
    monkeypatch.setattr(bot, "_spawn", lambda aw: bot._background.add(asyncio.ensure_future(aw)))
    long_msg = _message(a, 1, "long one", timedelta(seconds=30))
    a.messages = [long_msg]
    running = asyncio.create_task(bot.on_message(long_msg))
    await asyncio.sleep(0.1)
    a.messages.append(_message(a, 2, "gap in A", timedelta(seconds=10)))  # while disconnected
    bot._ready_count = 1
    await bot.on_connect()
    await bot.on_ready()
    await asyncio.sleep(0.1)
    live_a = _message(a, 3, "live in A", timedelta(seconds=0))
    a.messages.append(live_a)
    in_a = asyncio.create_task(bot.on_message(live_a))
    await asyncio.sleep(0.05)
    live_b = _message(b, 4, "quick one in B", timedelta(seconds=0))
    b.messages = [live_b]
    started = time.monotonic()
    await bot.on_message(live_b)
    waited = time.monotonic() - started
    release.set()
    await running
    await in_a
    await asyncio.sleep(0.3)
    for t in list(bot._background):
        t.cancel()
    assert bot.chats == ["quick one in B", "long one", "gap in A", "live in A"]
    assert waited < 0.5
