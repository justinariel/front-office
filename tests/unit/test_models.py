"""Model lineup (D51): request shapes on the 5.5 models, the fallback, and cost accounting."""

import json
from contextlib import contextmanager
from decimal import Decimal

import httpx2
import pytest
from anthropic import AsyncAnthropic
from pydantic import BaseModel
from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart

from front_office.agents import base


class Call(BaseModel):
    call: str
    why: str


def _ok(model: str, content: list, usage: dict | None = None) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": content,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": usage or {"input_tokens": 1000, "output_tokens": 200},
        },
    )


@pytest.fixture
def anthropic_api(monkeypatch):
    """Route every Anthropic request to `api.reply(body)` and keep the bodies in `api.sent`."""
    import pydantic_ai.providers.anthropic as provider_module

    real = provider_module.AnthropicProvider

    class Api:
        sent: list[dict] = []
        reply = None

    api = Api()
    api.sent = []

    def handler(request):
        body = json.loads(request.content)
        api.sent.append(body)
        return api.reply(body)

    def fake_provider(api_key=None):
        client = AsyncAnthropic(
            api_key="test",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        return real(anthropic_client=client)

    monkeypatch.setattr(provider_module, "AnthropicProvider", fake_provider)
    return api


@pytest.fixture
def recorded(monkeypatch):
    """Capture what run_recorded persists instead of writing to the database."""
    rows: list = []

    class Session:
        def add(self, row):
            rows.append(row)

        def flush(self):
            for i, row in enumerate(rows, 1):
                row.id = row.id or i

    @contextmanager
    def scope():
        yield Session()

    monkeypatch.setattr(base, "session_scope", scope)
    return rows


def test_every_role_model_has_a_price():
    specs = [*base.ROLE_MODELS.values(), *base.ROLE_FALLBACKS.values()]
    for spec in specs:
        assert base.price(spec.split(":", 1)[1]) != (0.0, 0.0, 0.0), spec
    assert set(base.ROLE_EFFORT) <= set(base.ROLE_MODELS)
    assert set(base.ROLE_FALLBACKS) <= set(base.ROLE_MODELS)


def test_price_matches_the_longest_prefix():
    assert base.price("claude-opus-5-5") == (4.0, 20.0, 0.20)
    assert base.price("claude-opus-5-5-20260922") == (4.0, 20.0, 0.20)
    assert base.price("claude-opus-5") == (5.0, 25.0, 0.50)
    assert base.price("gpt-6.1-sol-2026-09-29") == (2.0, 10.0, 0.10)
    assert base.price("no-such-model") == (0.0, 0.0, 0.0)


def test_cached_input_bills_once_at_its_own_rate():
    # pydantic-ai's input_tokens already includes the 4000 read and 500 written.
    cost = base.cost_usd(
        "claude-sonnet-5-5",
        5500,
        200,
        cache_read_tokens=4000,
        cache_write_tokens=500,
        cache_write_1h_tokens=300,
        web_searches=2,
    )
    fresh = 1000 * 2.0
    reads = 4000 * 0.20
    writes = 200 * 2.0 * 1.25 + 300 * 2.0 * 2
    out = 200 * 10.0
    assert cost == Decimal(str(round((fresh + reads + writes + out) / 1e6 + 0.02, 5)))


def test_new_models_get_native_json_effort_and_no_forced_tool(anthropic_api):
    anthropic_api.reply = lambda body: _ok(
        body["model"], [{"type": "text", "text": '{"call": "hold", "why": "x"}'}]
    )
    model, settings = base.role_model("personnel")
    agent = Agent(model, output_type=Call, capabilities=[base.web_search(3)])
    assert agent.run_sync("today", model_settings=settings).output.call == "hold"
    body = anthropic_api.sent[0]
    assert body["model"] == "claude-sonnet-5-5"
    assert body.get("tool_choice", {}).get("type") in (None, "auto")
    assert body["output_config"]["effort"] == "high"
    assert "format" in body["output_config"]
    assert body["thinking"]["type"] == "adaptive"


def test_rejected_request_falls_back_to_the_old_model_and_shape(anthropic_api, recorded):
    def reply(body):
        if body["model"] == "claude-sonnet-5-5":
            return httpx2.Response(
                400,
                json={
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "citations"},
                },
            )
        tool = {"type": "tool_use", "id": "toolu_1", "name": "final_result"}
        return _ok(
            body["model"],
            [{**tool, "input": {"call": "drop", "why": "y"}}],
            {
                "input_tokens": 1000,
                "output_tokens": 100,
                "server_tool_use": {"web_search_requests": 1},
            },
        )

    anthropic_api.reply = reply
    model, settings = base.role_model("personnel")
    agent = Agent(model, output_type=Call, capabilities=[base.web_search(3)])
    out, _ = base.run_recorded(
        "personnel",
        agent,
        "today",
        team_id=None,
        stage=None,
        prompt_hash="h",
        input_ref=None,
        model_settings=settings,
    )
    assert out.call == "drop"
    retry = anthropic_api.sent[-1]
    assert retry["model"] == "claude-sonnet-5"
    assert "final_result" in [t["name"] for t in retry["tools"]]
    assert "format" not in (retry.get("output_config") or {})
    call = recorded[-1]
    assert call.model == "claude-sonnet-5"
    assert call.cost_usd == base.cost_usd("claude-sonnet-5", 1000, 100, web_searches=1)


def test_other_errors_do_not_fall_back(anthropic_api, recorded):
    from pydantic_ai.exceptions import ModelHTTPError

    anthropic_api.reply = lambda body: httpx2.Response(
        401, json={"type": "error", "error": {"type": "authentication_error", "message": "no"}}
    )
    model, settings = base.role_model("personnel")
    agent = Agent(model, output_type=Call)
    with pytest.raises(ModelHTTPError):
        base.run_recorded(
            "personnel",
            agent,
            "today",
            team_id=None,
            stage=None,
            prompt_hash="h",
            input_ref=None,
            model_settings=settings,
        )
    assert [b["model"] for b in anthropic_api.sent] == ["claude-sonnet-5-5"]


def test_chat_history_drops_earlier_thinking():
    from front_office.agents.gm_chat import _strip_thinking

    both = ModelResponse(parts=[ThinkingPart(content="hmm"), TextPart(content="Hold him.")])
    only = ModelResponse(parts=[ThinkingPart(content="hmm")])
    _strip_thinking([both, only])
    assert [type(p) for p in both.parts] == [TextPart]
    assert [type(p) for p in only.parts] == [ThinkingPart]
