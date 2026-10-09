"""GM chat against a mocked Anthropic API: a blank reply fails loudly, a deadline cancels."""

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
from pydantic_ai.exceptions import RunCancelled, UnexpectedModelBehavior
from sqlalchemy import delete

from front_office.agents import gm_chat
from front_office.db.models import AgentReport, Conversation, ModelCall
from front_office.db.session import session_scope

REAL_PROVIDER = provider_module.AnthropicProvider


@pytest.fixture
def mocked_anthropic(engine, monkeypatch):
    calls: list[dict] = []
    state = {"content": [{"type": "text", "text": "ok"}], "delay": 0.0}

    async def handler(request):
        calls.append(json.loads(request.content))
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        return httpx2.Response(
            200,
            json={
                "id": f"msg_{len(calls)}",
                "type": "message",
                "role": "assistant",
                "model": "claude-opus-5-5",
                "content": state["content"],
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

    def wipe():
        with session_scope() as s:
            s.execute(delete(ModelCall))
            s.execute(delete(AgentReport))
            s.execute(delete(Conversation))

    wipe()
    yield state, calls
    wipe()
    gm_chat._AGENT = None


def test_blank_reply_raises_and_is_not_stored(mocked_anthropic):
    state, calls = mocked_anthropic
    state["content"] = [{"type": "text", "text": "\n\n"}]
    with pytest.raises(UnexpectedModelBehavior, match="blank"):
        gm_chat.chat("chan-1", None, "Why not just drop him?", 1)
    assert len(calls) == 1
    with session_scope() as s:
        assert s.get(Conversation, "chan-1") is None  # no whitespace block to replay next turn


def test_cancel_token_ends_a_slow_turn(mocked_anthropic):
    state, _ = mocked_anthropic
    state["delay"] = 30.0
    token = CancellationToken()
    threading.Timer(0.3, token.cancel).start()
    t0 = time.monotonic()
    with pytest.raises(RunCancelled):
        gm_chat.chat("chan-2", None, "Why not just drop him?", 1, cancel=token)
    assert time.monotonic() - t0 < 3
    with session_scope() as s:
        assert s.get(Conversation, "chan-2") is None


def test_normal_reply_is_stored(mocked_anthropic):
    state, _ = mocked_anthropic
    state["content"] = [{"type": "text", "text": "Hold him."}]
    assert gm_chat.chat("chan-3", None, "Why not just drop him?", 1) == "Hold him."
    with session_scope() as s:
        assert s.get(Conversation, "chan-3") is not None
