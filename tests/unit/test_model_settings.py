"""build_model settings: caching flags and output caps, per provider."""

from __future__ import annotations

import pytest

from front_office.agents.base import build_model
from front_office.settings import get_settings


@pytest.fixture(autouse=True)
def _dummy_keys(monkeypatch):
    monkeypatch.setenv("FO_ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("FO_OPENAI_API_KEY", "test-key")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_anthropic_prefix_caching_always_on():
    _, ms = build_model("anthropic:claude-opus-5")
    assert ms["anthropic_cache_instructions"] == "5m"
    assert ms["anthropic_cache_tool_definitions"] == "5m"
    assert "anthropic_cache" not in ms  # single-shot agents pay no message-cache writes


def test_anthropic_message_caching_opt_in():
    _, ms = build_model("anthropic:claude-fable-5-1", cache_messages="5m")
    assert ms["anthropic_cache"] == "5m"
    _, ms = build_model("anthropic:claude-opus-5", cache_messages="1h")
    assert ms["anthropic_cache"] == "1h"


def test_openai_output_capped():
    _, ms = build_model("openai:gpt-6-astra")
    assert ms["max_tokens"] == 8000
    assert ms["openai_text_verbosity"] == "low"


def test_role_effort_reaches_output_config():
    from front_office.agents.base import build_role_model

    _, ms = build_role_model("head_coach")
    assert ms["anthropic_effort"] == "medium"
    _, ms = build_role_model("personnel")  # judgment roles keep the model default
    assert "anthropic_effort" not in ms


def test_env_override_wins_over_role_table(monkeypatch):
    from front_office.agents.base import role_model

    assert role_model("head_coach") == "anthropic:claude-sonnet-5"
    monkeypatch.setenv("FO_ROLE_MODELS", '{"head_coach": "anthropic:claude-fable-5-1"}')
    get_settings.cache_clear()
    assert role_model("head_coach") == "anthropic:claude-fable-5-1"
    assert role_model("personnel") == "anthropic:claude-fable-5-1"  # untouched roles keep defaults
