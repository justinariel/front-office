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

    async def add_reaction(emoji):
        marks.append(emoji)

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
        reactions=[SimpleNamespace(emoji=e, me=True) for e in reactions],
        add_reaction=add_reaction,
        reply=reply,
        marks=marks,
    )


@pytest.fixture
def bot(monkeypatch):
    settings = Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x")
    b = FrontOfficeBot(settings)
    monkeypatch.setattr(type(b), "user", property(lambda self: SimpleNamespace(id=42)))
    b.ops_posts = []
    monkeypatch.setattr(b, "_ops", lambda text: b.ops_posts.append(text))
    monkeypatch.setattr(discord_bot, "_gm_channel_ids", lambda: [555])
    b.took, b.chats = [], []
    monkeypatch.setattr(
        FrontOfficeBot, "take_over_fn", staticmethod(lambda mid: b.took.append(mid) or True)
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
    ch.messages = [_message(ch, 7, "drop", timedelta(minutes=2))]
    monkeypatch.setattr(bot, "get_channel", lambda cid: ch)
    monkeypatch.setattr(FrontOfficeBot, "take_over_fn", staticmethod(lambda mid: False))
    await bot._catch_up()
    await _settle()
    assert bot.chats == [] and ch.sent == []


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
