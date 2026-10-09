"""The bot must hand owner messages to the GM. A silent edit once left this unwired."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from front_office.chat.discord_bot import FrontOfficeBot
from front_office.settings import Settings

OWNER = 801687583599230996


class _Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _bot(monkeypatch, calls):
    settings = Settings(_env_file=None, discord_owner_id=OWNER, discord_bot_token="x")
    bot = FrontOfficeBot(settings)
    monkeypatch.setattr(type(bot), "user", property(lambda self: SimpleNamespace(id=42)))
    monkeypatch.setattr(
        FrontOfficeBot,
        "chat_fn",
        staticmethod(
            lambda key, slug, text, owner, images=None, **kw: (
                calls.append((key, slug, text)) or "reply"
            )
        ),
    )
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: True))
    return bot


def _message(author_id, content, channel_name="team-mambas", sent=None):
    sent = sent if sent is not None else []

    async def send(chunk):
        sent.append(chunk)

    channel = SimpleNamespace(id=555, name=channel_name, typing=lambda: _Typing(), send=send)
    author = SimpleNamespace(id=author_id, bot=False)
    return SimpleNamespace(
        id=9001,
        author=author,
        content=content,
        channel=channel,
        mentions=[],
        reference=None,
        attachments=[],
    ), sent


def test_owner_message_in_team_channel_reaches_gm(monkeypatch):
    calls = []
    bot = _bot(monkeypatch, calls)
    msg, sent = _message(OWNER, "how are we looking today?")
    asyncio.run(bot.on_message(msg))
    assert calls == [("555", "mambas", "how are we looking today?")]
    assert sent == ["reply"]


def test_stranger_and_ops_channel_are_ignored(monkeypatch):
    calls = []
    bot = _bot(monkeypatch, calls)
    msg, _ = _message(1, "hi")
    asyncio.run(bot.on_message(msg))
    msg, _ = _message(OWNER, "hi", channel_name="ops")
    asyncio.run(bot.on_message(msg))
    assert calls == []


def test_unclaimed_message_is_skipped(monkeypatch):
    calls = []
    bot = _bot(monkeypatch, calls)
    monkeypatch.setattr(FrontOfficeBot, "claim_fn", staticmethod(lambda mid: False))
    msg, sent = _message(OWNER, "hello?")
    asyncio.run(bot.on_message(msg))
    assert calls == [] and sent == []
