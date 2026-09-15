"""GM chat plumbing: history that always replays, recovery instead of stuck channels."""

from __future__ import annotations

import pytest
from pydantic_ai import ImageUrl
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import delete

from front_office.agents import gm_chat
from front_office.agents.gm_chat import (
    MAX_HISTORY,
    Deps,
    _channel_context,
    _run_with_recovery,
    _strip_media,
    _trim_history,
)


def _turn(i: int, tool_rounds: int = 1) -> list:
    """One chat turn: user ask, N tool-call/return rounds, final answer."""
    out: list = [ModelRequest(parts=[UserPromptPart(f"q{i}")])]
    for r in range(tool_rounds):
        cid = f"call-{i}-{r}"
        out.append(ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=cid)]))
        out.append(
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="ok", tool_call_id=cid)])
        )
    out.append(ModelResponse(parts=[TextPart(f"a{i}")]))
    return out


def _is_turn_start(msg) -> bool:
    return isinstance(msg, ModelRequest) and any(isinstance(p, UserPromptPart) for p in msg.parts)


def _tool_pairing_intact(messages) -> bool:
    calls = {
        p.tool_call_id
        for m in messages
        if isinstance(m, ModelResponse)
        for p in m.parts
        if isinstance(p, ToolCallPart)
    }
    returns = {
        p.tool_call_id
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    }
    return returns <= calls


def test_trim_cuts_only_at_turn_boundaries():
    messages = [m for i in range(15) for m in _turn(i)]  # 60 messages
    trimmed = _trim_history(messages)
    assert len(trimmed) <= MAX_HISTORY
    assert _is_turn_start(trimmed[0])
    assert _tool_pairing_intact(trimmed)
    assert trimmed[-1] is messages[-1]


def test_trim_is_a_noop_when_small():
    messages = [m for i in range(3) for m in _turn(i)]
    assert _trim_history(messages) == messages


def test_trim_heals_history_that_starts_mid_turn():
    # A raw slice once left orphaned tool returns first; the API rejects that forever.
    messages = [m for i in range(3) for m in _turn(i)][2:]
    healed = _trim_history(messages)
    assert _is_turn_start(healed[0])
    assert _tool_pairing_intact(healed)


def test_trim_drops_history_with_no_user_turn():
    cid = "call-x"
    messages = [
        ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=cid)]),
        ModelRequest(parts=[ToolReturnPart(tool_name="t", content="ok", tool_call_id=cid)]),
    ]
    assert _trim_history(messages) == []


def test_trim_keeps_one_oversized_turn_whole():
    # A single turn longer than the cap replays valid; splitting it would not.
    messages = _turn(0, tool_rounds=30)  # 62 messages, one user prompt
    assert _trim_history(messages) == messages


def test_strip_media_replaces_urls_and_keeps_text():
    messages = [
        ModelRequest(
            parts=[UserPromptPart(["what is this", ImageUrl(url="https://cdn.discordapp.com/x")])]
        ),
        ModelResponse(parts=[TextPart("a lineup screenshot")]),
        ModelRequest(parts=[UserPromptPart("thanks")]),
    ]
    stripped = _strip_media(messages)
    content = stripped[0].parts[0].content
    assert content[0] == "what is this"
    assert isinstance(content[1], str) and "no longer available" in content[1]
    assert stripped[2].parts[0].content == "thanks"
    # The stored form must survive a save/load round trip.
    loaded = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(stripped))
    assert loaded[0].parts[0].content[1] == content[1]


def _history() -> list:
    return _turn(0)


def test_recovery_drops_history_when_the_model_rejects_the_request():
    seen = []

    def run_once(h):
        seen.append(list(h))
        if h:
            raise ModelHTTPError(400, "claude-opus-5", body=None)
        return "fresh"

    assert _run_with_recovery(run_once, _history()) == "fresh"
    assert seen[0] and seen[1] == []


def test_recovery_does_not_blame_history_it_did_not_send():
    def run_once(h):
        raise ModelHTTPError(400, "claude-opus-5", body=None)

    with pytest.raises(ModelHTTPError):
        _run_with_recovery(run_once, [])


def test_recovery_retries_transient_errors_once(monkeypatch):
    monkeypatch.setattr(gm_chat.time, "sleep", lambda s: None)
    attempts = []

    def run_once(h):
        attempts.append(list(h))
        if len(attempts) == 1:
            raise ModelHTTPError(529, "claude-opus-5", body=None)
        return "answer"

    history = _history()
    assert _run_with_recovery(run_once, history) == "answer"
    assert attempts == [history, history]


def test_recovery_propagates_other_errors():
    def run_once(h):
        raise ValueError("not an http error")

    with pytest.raises(ValueError):
        _run_with_recovery(run_once, _history())


def test_channel_log_feeds_channel_context(engine):
    from front_office.chat.cards import log_channel_post
    from front_office.db.models import Conversation, Proposal, Setting
    from front_office.db.session import session_scope

    with session_scope() as s:
        for model in (Conversation, Proposal, Setting):
            s.execute(delete(model))
    log_channel_post(123, "[card #7] **Decision: Claim Jalen Coker, drop Makai Lemon**")
    log_channel_post(123, "Week 1 review: W 147.06-136.2")
    context = _channel_context(Deps(owner_id=1, team_slug=None, conversation_key="123"))
    assert "Claim Jalen Coker" in context
    assert "Week 1 review" in context
    assert "resolve it" in context
    # Another channel's log stays out of this one's context.
    assert _channel_context(Deps(owner_id=1, team_slug=None, conversation_key="999")) == ""


def test_reset_clears_only_this_channels_conversation(engine):
    from front_office.db.models import Conversation
    from front_office.db.session import session_scope
    from front_office.execution.commands import owner_command

    with session_scope() as s:
        s.execute(delete(Conversation))
        s.add(Conversation(key="555", team_slug="tt", messages=[{"x": 1}]))
        s.add(Conversation(key="556", team_slug="tt", messages=[{"x": 2}]))
    assert "cleared" in owner_command("!reset", channel_id=555)
    with session_scope() as s:
        assert s.get(Conversation, "555") is None
        assert s.get(Conversation, "556") is not None
    assert "no chat memory" in owner_command("!reset", channel_id=555)
    assert "only from a Discord channel" in owner_command("!reset")
