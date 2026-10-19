"""Chat from the hub: one conversation with Discord, mirrored there, stored for the hub (D56)."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from pydantic_ai.exceptions import ModelHTTPError, RunCancelled, UnexpectedModelBehavior
from sqlalchemy import update

from front_office.agents import gm_chat
from front_office.chat import surface
from front_office.chat.cards import log_channel_post
from front_office.chat.conversation import LOCK_WAIT_SECONDS, ConversationBusy
from front_office.chat.discord_bot import QUEUE_WAIT, FrontOfficeBot
from front_office.db.models import HubRequest, Setting
from front_office.db.session import get_setting, session_scope
from front_office.hub import inbox, process, signing
from front_office.hub.inbox import Request
from front_office.settings import Settings
from tests.unit.hub_support import (
    KEY,
    OWNER,
    FakeDiscord,
    add_request,
    chat_values,
    get_request,
    install_settings,
    make_team,
    messages,
    minutes_ago,
    ms_ago,
    now_ms,
    set_channel,
    settings,
    wipe,
)

TEAM_CHANNEL, GENERAL_CHANNEL = 555, 444
PREFIX = "\N{MOBILE PHONE} Justin (from the hub): "


class FakeGM:
    """Stands in for gm_chat.chat: records the turn, answers or fails as told."""

    def __init__(self):
        self.calls: list[SimpleNamespace] = []
        self.reply = "Start Runner Two at flex."
        self.error: BaseException | None = None
        self.during = None  # called with the call record while the turn runs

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
        call = SimpleNamespace(
            key=key,
            team_slug=team_slug,
            text=text,
            owner_id=owner_id,
            images=images,
            cancel=cancel,
            wait_seconds=wait_seconds,
        )
        self.calls.append(call)
        if on_acquired:  # as chat() does once the conversation is this turn's
            on_acquired()
        if self.during:
            self.during(call)
        if self.error:
            raise self.error
        return self.reply


@pytest.fixture
def world(engine, monkeypatch):
    wipe()
    discord = FakeDiscord().install(monkeypatch)
    install_settings(monkeypatch, settings())
    gm = FakeGM()
    monkeypatch.setattr(gm_chat, "chat", gm)
    ops: list[str] = []
    monkeypatch.setattr(process, "post_ops", lambda text, **k: ops.append(text))
    make_team("tt", TEAM_CHANNEL)
    set_channel("front-office", GENERAL_CHANNEL)
    yield SimpleNamespace(discord=discord, gm=gm, ops=ops)
    wipe()


def chat_from_hub(body: str, team_slug: str | None = None, **values):
    request_id = add_request(**chat_values(body, team_slug, **values))
    assert process.process_next("chat") is True
    return get_request(request_id)


def channel_log(channel_id: int) -> list[tuple[str, str]]:
    with session_scope() as s:
        return [(e["role"], e["text"]) for e in get_setting(s, f"channel_log:{channel_id}", [])]


def what_the_bot_does(monkeypatch, channel_name: str, channel_id: int) -> tuple[str, str | None]:
    """The (conversation key, team slug) the real bot hands the GM for an owner message."""
    seen: list[tuple[str, str | None]] = []

    class Typing:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    async def send(chunk):
        pass

    bot = FrontOfficeBot(Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x"))
    monkeypatch.setattr(type(bot), "user", property(lambda self: SimpleNamespace(id=42)))
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(lambda key, slug, *a, **k: seen.append((key, slug)) or "x"),
    )
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: True))
    channel = SimpleNamespace(id=channel_id, name=channel_name, typing=lambda: Typing(), send=send)
    message = SimpleNamespace(
        id=1,
        author=SimpleNamespace(id=OWNER, bot=False),
        content="how are we looking?",
        channel=channel,
        mentions=[],
        reference=None,
        attachments=[],
    )
    asyncio.run(bot.on_message(message))
    assert len(seen) == 1
    return seen[0]


# ---- one conversation with Discord --------------------------------------------------------


def test_a_team_chat_uses_the_conversation_of_that_teams_discord_channel(world, monkeypatch):
    row = chat_from_hub("Who should I start at flex?", "tt")
    (call,) = world.gm.calls
    assert (call.key, call.team_slug) == what_the_bot_does(monkeypatch, "team-tt", TEAM_CHANNEL)
    assert (call.key, call.team_slug) == (str(TEAM_CHANNEL), "tt")
    assert call.text == "Who should I start at flex?" and call.owner_id == OWNER
    assert call.images is None
    assert (row.status, row.outcome, row.message) == ("done", "replied", "Replied.")


def test_a_chat_with_no_team_uses_the_general_conversation_in_front_office(world, monkeypatch):
    chat_from_hub("How is the league looking?")
    (call,) = world.gm.calls
    assert (call.key, call.team_slug) == what_the_bot_does(
        monkeypatch, "front-office", GENERAL_CHANNEL
    )
    assert (call.key, call.team_slug) == (str(GENERAL_CHANNEL), None)


def test_the_reply_is_stored_for_the_hub_next_to_his_message(world):
    request_id = add_request(**chat_values("Who should I start at flex?", "tt"))
    process.process_next("chat")
    assert messages(request_id) == [
        ("owner", "Who should I start at flex?"),
        ("gm", "Start Runner Two at flex."),
    ]


# ---- the mirror -----------------------------------------------------------------------------


def test_his_message_then_the_reply_are_posted_in_the_channel_in_that_order(world):
    chat_from_hub("Who should I start at flex?", "tt")
    first, second = world.discord.posts
    assert first.path == second.path == f"/channels/{TEAM_CHANNEL}/messages"
    assert first.json == {"content": PREFIX + "Who should I start at flex?"}
    assert second.json == {"content": "**General Manager**\nStart Runner Two at flex."}


def test_the_general_chat_is_mirrored_in_front_office(world):
    chat_from_hub("How is the league looking?")
    assert {c.path for c in world.discord.posts} == {f"/channels/{GENERAL_CHANNEL}/messages"}


def test_his_message_is_posted_before_the_gm_starts(world):
    def during(call):
        assert [p.json["content"] for p in world.discord.posts] == [PREFIX + call.text]

    world.gm.during = during
    chat_from_hub("Who should I start at flex?", "tt")
    assert len(world.gm.calls) == 1


def test_hub_chats_leave_the_channel_log_for_the_cards_and_notes_it_exists_for(world):
    """Review 2026-10-10: two entries per exchange evicted every card, note and game update from
    the log's eight slots within four chats. The exchange is in the conversation history."""
    log_channel_post(TEAM_CHANNEL, "[card #12] Start Runner Two over Runner One", role="gm")
    log_channel_post(TEAM_CHANNEL, "Achane: torn ACL, out for the season. Move to IR.", role="gm")
    before = channel_log(TEAM_CHANNEL)
    assert len(before) == 2

    for i in range(5):
        assert chat_from_hub(f"question {i}", "tt").outcome == "replied"

    assert channel_log(TEAM_CHANNEL) == before
    header = gm_chat._channel_context(
        gm_chat.Deps(owner_id=OWNER, team_slug="tt", conversation_key=str(TEAM_CHANNEL))
    )
    assert "card #12" in header and "torn ACL" in header
    chat_from_hub("and in general?")  # nor does the general chat write to its channel's log
    assert channel_log(GENERAL_CHANNEL) == []


def test_a_long_reply_is_split_like_the_bots_own_and_stored_whole(world):
    long_reply = "Start Runner Two.\n\n" + ("Here is why. " * 400)
    world.gm.reply = long_reply
    request_id = add_request(**chat_values("Why?", "tt"))
    process.process_next("chat")
    posts = [p.json["content"] for p in world.discord.posts]
    assert len(posts) >= 3 and posts[0] == PREFIX + "Why?"
    assert posts[1].startswith("**General Manager**\n") and not posts[2].startswith("**General")
    assert all(0 < len(p) <= 2000 for p in posts)
    reply_posts = [posts[1].removeprefix("**General Manager**\n"), *posts[2:]]
    assert "".join("".join(reply_posts).split()) == "".join(long_reply.split()), "nothing lost"
    assert messages(request_id)[-1] == ("gm", long_reply), "the hub gets it in one piece"


def test_a_2000_character_message_still_fits_discord_with_its_label(world):
    body = ("Alpha beta gamma. " * 120)[:2000]
    chat_from_hub(body, "tt")
    mirrored = [p.json["content"] for p in world.discord.posts[:-1]]  # all but the reply
    assert len(mirrored) == 2 and all(len(m) <= 2000 for m in mirrored)
    assert mirrored[0].startswith(PREFIX)
    assert "".join("".join(mirrored).split()) == "".join((PREFIX + body).split())


def test_a_request_that_does_not_verify_is_not_mirrored_and_never_reaches_the_gm(world):
    for values in ({"signature": "f" * 64}, {"requested_ms": now_ms() - 6 * 60 * 1000}):
        row = chat_from_hub("forged", "tt", **values)
        assert row.status == "failed" and row.outcome in ("bad_signature", "stale")
    assert world.gm.calls == [] and world.discord.calls == []


def test_a_multi_byte_message_survives_the_table_and_still_verifies(world):
    """Signed over its UTF-8 bytes by the hub, stored, read back, and mirrored intact."""
    body = "Start Montoya \u2014 caf\u00e9 \U0001f3c8?\nSecond line"
    row = chat_from_hub(body, "tt")
    assert (row.status, row.outcome) == ("done", "replied")
    assert [c.text for c in world.gm.calls] == [body]
    assert messages(row.id)[0] == ("owner", body)
    assert world.discord.posts[0].json["content"] == PREFIX + body


def test_a_chat_that_queued_behind_a_long_turn_is_not_stale_for_having_waited(world):
    """Review 2026-10-10: the worker judged the age when it reached the row, so a message filed
    behind a turn that ran for six minutes was refused as stale though the hub did nothing wrong."""
    values = chat_values("Is he fine?", "tt", requested_ms=ms_ago(7))
    request_id = add_request(**values, created_at=minutes_ago(7))
    assert process.process_next("chat") is True
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert [c.text for c in world.gm.calls] == ["Is he fine?"]


@pytest.mark.parametrize("minutes", [20, 36, 39])
def test_a_chat_may_queue_behind_another_hub_chat_for_as_long_as_that_one_may_run(world, minutes):
    """The chat ahead of it can run for its wait, its deadline and the tool in flight when the
    deadline fires (35 minutes), and the one behind it must not go stale meanwhile."""
    values = chat_values("Is he fine?", "tt", requested_ms=ms_ago(minutes))
    request_id = add_request(**values, created_at=minutes_ago(minutes))
    assert process.process_next("chat") is True
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert [c.text for c in world.gm.calls] == ["Is he fine?"]


def test_a_chat_that_waited_longer_than_a_chat_can_run_is_refused_as_stale(world):
    assert process.MAX_QUEUE_MS == {"decision": 5 * 60 * 1000, "chat": 40 * 60 * 1000}
    values = chat_values("Is he fine?", "tt", requested_ms=ms_ago(41))
    request_id = add_request(**values, created_at=minutes_ago(41))
    assert process.process_next("chat") is True
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("failed", "stale")
    assert "waited more than 40 minutes for the worker" in row.message
    assert world.gm.calls == [] and world.discord.calls == []


def test_without_a_key_chat_is_refused_as_disabled_and_nothing_is_posted(world, monkeypatch):
    install_settings(monkeypatch, settings(hub_request_key=None))
    row = chat_from_hub("hello", "tt")
    assert (row.status, row.outcome) == ("failed", "disabled")
    assert world.gm.calls == [] and world.discord.calls == []


# ---- Discord trouble still leaves the reply for the hub --------------------------------------


def test_if_discord_refuses_every_post_the_reply_is_still_stored(world):
    world.discord.fail = lambda call, n: True
    request_id = add_request(**chat_values("Who starts?", "tt"))
    process.process_next("chat")
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert row.message == "Replied, but neither your message nor the reply posted to Discord."
    assert messages(request_id)[-1] == ("gm", "Start Runner Two at flex.")


def test_if_only_the_reply_fails_to_post_that_is_said_and_only_his_message_is_logged(world):
    world.discord.fail = lambda call, n: n == 2
    row = chat_from_hub("Who starts?", "tt")
    assert (row.status, row.outcome) == ("done", "replied")
    assert row.message == "Replied, but the reply did not post to Discord."


def test_if_only_his_message_fails_to_post_that_is_said_too(world):
    world.discord.fail = lambda call, n: n == 1
    row = chat_from_hub("Who starts?", "tt")
    assert row.outcome == "replied"
    assert row.message == "Replied, but your message did not post to Discord."


def test_a_discord_network_error_is_a_note_not_a_failure(world, monkeypatch):
    def down(*a, **k):
        raise httpx.ConnectError("unreachable")

    monkeypatch.setattr(surface, "_request", down)
    row = chat_from_hub("Who starts?", "tt")
    assert (row.status, row.outcome) == ("done", "replied") and "Discord" in row.message


def test_with_no_bot_token_the_chat_runs_and_says_nothing_was_posted(world, monkeypatch):
    install_settings(monkeypatch, settings(discord_bot_token=None))
    request_id = add_request(**chat_values("Who starts?", "tt"))
    process.process_next("chat")
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("done", "replied")
    assert "not configured" in row.message and world.discord.calls == []
    assert messages(request_id)[-1][0] == "gm"


# ---- the GM cannot answer ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "error,words",
    [
        (UnexpectedModelBehavior("the model returned a blank reply"), "usable reply"),
        (ModelHTTPError(529, "claude-opus-5-5", body=None), "(529)"),
        (RunCancelled("cancelled"), "stopped"),
        (ConversationBusy("an earlier turn did not finish"), "busy"),
        (TimeoutError("some other timeout, say a socket"), "TimeoutError"),
        (RuntimeError("password=hunter2 in the traceback"), "RuntimeError"),
    ],
)
def test_a_gm_failure_is_an_error_with_a_short_safe_message(world, error, words):
    world.gm.error = error
    request_id = add_request(**chat_values("Who starts?", "tt"))
    process.process_next("chat")
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("failed", "error")
    assert words in row.message and len(row.message) <= 300
    assert "hunter2" not in row.message and "password" not in row.message
    assert messages(request_id) == [("owner", "Who starts?")], "no reply is stored"


def test_a_failed_turn_is_never_silent_in_discord_or_ops(world):
    world.gm.error = RuntimeError("model down")
    chat_from_hub("Who starts?", "tt")
    mirrored, notice = [p.json["content"] for p in world.discord.posts]
    assert mirrored == PREFIX + "Who starts?"
    assert "couldn't answer the hub message above (RuntimeError)" in notice
    assert world.ops == ["GM chat from the hub in #team-tt: RuntimeError."]


def test_a_turn_that_runs_past_the_deadline_is_cancelled_and_failed(world, monkeypatch):
    monkeypatch.setattr(process, "CHAT_DEADLINE_SECONDS", 0.2)

    def slow(call):
        # what chat() does: stop when the token fires
        while not call.cancel.cancelled:
            time.sleep(0.01)
        raise RunCancelled("deadline")

    world.gm.during = slow
    row = chat_from_hub("Who starts?", "tt")
    assert (row.status, row.outcome) == ("failed", "error") and "stopped" in row.message
    assert world.gm.calls[0].cancel.cancelled


def test_the_deadline_clock_starts_when_the_turn_holds_its_conversation(world, monkeypatch):
    """Review 2026-10-10: the deadline was counted from the claim, so time spent waiting behind
    a Discord turn was time the GM never got."""
    monkeypatch.setattr(process, "CHAT_DEADLINE_SECONDS", 0.4)
    seen: dict = {}

    def waits_then_runs(
        key, team_slug, text, owner_id, images=None, *, cancel=None, on_acquired=None, **kw
    ):
        time.sleep(0.8)  # queued behind an earlier turn, twice as long as the whole deadline
        on_acquired()
        seen["cancelled after the wait"] = cancel.cancelled
        time.sleep(0.05)
        return "Start Runner Two."

    monkeypatch.setattr(gm_chat, "chat", waits_then_runs)
    row = chat_from_hub("Who starts?", "tt")
    assert seen == {"cancelled after the wait": False}
    assert (row.status, row.outcome) == ("done", "replied")


def test_the_lease_starts_over_when_the_turn_begins(world, monkeypatch):
    """The turn's start renews the lease too (the keeper does it every minute): a request whose row
    had aged nine of its ten minutes must not be swept as dead as its turn begins."""
    seen: dict = {}

    def waits_then_runs(key, team_slug, text, owner_id, images=None, *, on_acquired=None, **kw):
        nine_minutes_ago = datetime.now(UTC) - timedelta(minutes=9)
        with session_scope() as s:
            s.execute(
                update(HubRequest)
                .where(HubRequest.status == "working")
                .values(claimed_at=nine_minutes_ago)
            )
        on_acquired()
        with session_scope() as s:
            row = s.query(HubRequest).filter(HubRequest.status == "working").one()
            seen["lease age"] = (datetime.now(UTC) - row.claimed_at).total_seconds()
            assert not inbox.reclaim_stuck(s)
        return "reply"

    monkeypatch.setattr(gm_chat, "chat", waits_then_runs)
    assert chat_from_hub("Who starts?", "tt").outcome == "replied"
    assert seen["lease age"] < 30


def test_a_chat_waits_for_its_conversation_as_long_as_the_bots_queue_and_the_lock_do(world):
    chat_from_hub("Who starts?", "tt")
    (call,) = world.gm.calls
    assert call.wait_seconds == process.CHAT_WAIT_SECONDS == 10 * 60
    assert process.CHAT_WAIT_SECONDS == QUEUE_WAIT == LOCK_WAIT_SECONDS


def test_the_failure_for_a_turn_stopped_at_its_deadline_names_the_minutes_it_was_given(
    world, monkeypatch
):
    sentence = "The GM had not answered after {} minutes, so the turn was stopped. Ask again."
    world.gm.error = RunCancelled("deadline")
    row = chat_from_hub("Who starts?", "tt")
    assert (row.status, row.outcome) == ("failed", "error")
    assert row.message == sentence.format(15)

    monkeypatch.setattr(process, "CHAT_DEADLINE_SECONDS", 7 * 60)  # it follows the constant
    assert chat_from_hub("Who starts?", "tt").message == sentence.format(7)


def test_the_busy_failure_does_not_promise_a_minute(world):
    """The turn ahead can be a hub chat with most of a fifteen-minute deadline still to run."""
    world.gm.error = ConversationBusy("an earlier turn did not finish")
    row = chat_from_hub("Who starts?", "tt")
    assert row.message == (
        "The GM was still busy with an earlier message in this chat. Ask again in a few minutes."
    )


def test_a_turn_that_finishes_in_time_leaves_its_deadline_timer_behind_harmless(world):
    chat_from_hub("Who starts?", "tt")
    assert world.gm.calls[0].cancel.cancelled is False


# ---- requests that cannot run -----------------------------------------------------------------


def test_an_unknown_team_is_an_error_and_nothing_is_posted(world):
    row = chat_from_hub("hello", "nobody")
    assert (row.status, row.outcome) == ("failed", "error")
    assert "nobody" in row.message
    assert world.gm.calls == [] and world.discord.calls == []


def test_a_team_without_a_discord_channel_is_an_error(world):
    make_team("fresh", None)
    row = chat_from_hub("hello", "fresh")
    assert (row.status, row.outcome) == ("failed", "error")
    assert "no Discord channel" in row.message and world.gm.calls == []


def test_a_missing_front_office_channel_is_an_error(world):
    with session_scope() as s:
        s.query(Setting).filter(Setting.key == "discord:channel:front-office").delete()
    row = chat_from_hub("hello")
    assert (row.status, row.outcome) == ("failed", "error")
    assert "#front-office" in row.message and world.gm.calls == []


def test_without_an_owner_id_chat_is_refused_with_a_clear_message(world, monkeypatch):
    install_settings(monkeypatch, settings(discord_owner_id=None))
    row = chat_from_hub("hello", "tt")
    assert row.outcome == "error" and "FO_DISCORD_OWNER_ID" in row.message
    assert world.gm.calls == [] and world.discord.calls == []


def _signed(body: str) -> Request:
    """A chat request as the hub would sign it, built in memory (the table refuses some bodies)."""
    values = chat_values("placeholder")
    message = signing.chat_message(values["nonce"], values["requested_ms"], None, body)
    now = datetime.now(UTC)
    return Request(
        id=99,
        nonce=values["nonce"],
        kind="chat",
        proposal_id=None,
        version=None,
        decision=None,
        team_slug=None,
        body=body,
        requested_ms=values["requested_ms"],
        signature=signing.sign(KEY, message),
        created_at=now,
        claimed_at=now,
    )


@pytest.mark.parametrize("body", ["", "   \n\t"])
def test_a_blank_message_is_not_run(world, body):
    result = process.run(_signed(body), key=KEY)
    assert (result.status, result.outcome) == ("failed", "error") and "empty" in result.message
    assert world.gm.calls == []


def test_a_message_over_2000_characters_is_not_run_even_if_it_got_in(world):
    """The table refuses it; this is the second line, for a row that got in some other way."""
    result = process.run(_signed("x" * 2001), key=KEY)
    assert (result.status, result.outcome) == ("failed", "error") and "2000" in result.message
    assert world.gm.calls == [] and world.discord.calls == []
    assert process.run(_signed("x" * 2000), key=KEY).outcome == "replied"


# ---- what is not logged -----------------------------------------------------------------------


def test_logs_never_carry_the_key_a_signature_or_a_body(world, caplog):
    secret_body = "my private question about trading away Runner Two"
    world.gm.error = RuntimeError(secret_body)  # even a message that leaks into the exception
    with caplog.at_level(logging.DEBUG):
        failed = chat_from_hub(secret_body, "tt")
        world.gm.error = None
        answered = chat_from_hub(secret_body + " again", "tt")
    assert (failed.outcome, answered.outcome) == ("error", "replied")
    logged = caplog.text
    assert "hub chat" in logged, "it does log that it happened"
    assert secret_body not in logged and KEY not in logged
    assert failed.signature not in logged and answered.signature not in logged
    assert "Start Runner Two at flex." not in logged, "nor the GM's reply"
