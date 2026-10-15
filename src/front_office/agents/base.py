"""Shared agent plumbing: model construction per role, run recording, cost accounting."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.exceptions import ModelHTTPError

from front_office.agents.provider_health import note_failure, note_ok, provider_of
from front_office.db.models import AgentReport, ModelCall
from front_office.db.session import session_scope
from front_office.settings import get_settings

log = logging.getLogger(__name__)
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

REPO_ROOT = Path(__file__).resolve().parents[3]

# USD per million tokens (input, output, cached input), checked 2026-10-04 (D51). Cache writes bill
# at 1.25x input for the 5-minute TTL and 2x for the 1-hour one. Looked up by longest prefix, so a
# dated snapshot id prices like its alias.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0, 0.20),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
    "gpt-6-astra": (10.0, 50.0, 1.00),
    "gpt-6.1-sol": (2.0, 10.0, 0.10),
    "gpt-6-sol": (2.0, 10.0, 0.20),
    "gpt-6-luna": (0.10, 0.50, 0.01),
    "gpt-5.6-sol": (4.0, 20.0, 0.40),
    "gpt-5.6-terra": (2.0, 12.0, 0.20),
    "gpt-5.6-luna": (0.20, 1.20, 0.02),
}
WEB_SEARCH_USD = 0.01  # $10 per thousand searches, both providers

ROLE_MODELS: dict[str, str] = {
    "gm": "anthropic:claude-opus-5-5",  # chat and playbook drafts (D51)
    "personnel": "anthropic:claude-sonnet-5-5",  # D49: cost over "smartest possible"
    "head_coach": "anthropic:claude-sonnet-5-5",  # explains a lineup the optimizer computed
    "gm_notes": "anthropic:claude-sonnet-5-5",  # short news notes in the GM's voice
    "game_update": "anthropic:claude-sonnet-5-5",  # game-day score blurbs
    "scout_briefing": "anthropic:claude-sonnet-5-5",
    "research": "anthropic:claude-sonnet-5-5",  # injury web research for flagged players
    "scout_triage": "openai:gpt-6-luna",
    "reviewer": "openai:gpt-6.1-sol",  # second opinion stays another family (D49)
}

# Thinking effort per Anthropic role (D51). Thinking bills as output, so this is the main lever
# on what a call costs; the 5.5 models default to medium (Opus) and high (Sonnet).
ROLE_EFFORT: dict[str, str] = {
    "gm": "medium",
    "personnel": "high",
    "head_coach": "medium",
    "gm_notes": "low",
    "game_update": "low",
    "scout_briefing": "low",
    "research": "low",
}

# The model each migrated role ran on before D51, retried once with the old request shape when
# the new one is rejected (HTTP 400). pydantic-ai 2.54 asks every adaptive-thinking Claude model
# for structured answers as native JSON rather than through an output tool, and Anthropic documents
# native JSON as incompatible with citations, which web search always produces. The spend report
# shows a fallback as its own row.
ROLE_FALLBACKS: dict[str, str] = {
    "gm": "anthropic:claude-opus-5",
    "personnel": "anthropic:claude-sonnet-5",
    "head_coach": "anthropic:claude-sonnet-5",
    "gm_notes": "anthropic:claude-sonnet-5",
    "game_update": "anthropic:claude-sonnet-5",
    "scout_briefing": "anthropic:claude-sonnet-5",
    "research": "anthropic:claude-sonnet-5",
}


def build_model(spec: str, effort: str | None = None):
    provider_name, model_name = spec.split(":", 1)
    settings = get_settings()
    if provider_name == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
        from pydantic_ai.providers.anthropic import AnthropicProvider

        # Cache the static prefix (role prompt + doctrine, tool schemas) for an hour: every
        # role reuses it across calls, and a chat turn reuses it across tool rounds.
        ms = AnthropicModelSettings(
            anthropic_thinking={"type": "adaptive"},
            max_tokens=16000,
            anthropic_cache_instructions="1h",
            anthropic_cache_tool_definitions="1h",
        )
        if effort:
            ms["anthropic_effort"] = effort
        return AnthropicModel(
            model_name, provider=AnthropicProvider(api_key=settings.anthropic_api_key)
        ), ms
    if provider_name == "openai":
        from pydantic_ai.models.openai import OpenAIResponsesModel
        from pydantic_ai.providers.openai import OpenAIProvider

        return OpenAIResponsesModel(
            model_name, provider=OpenAIProvider(api_key=settings.openai_api_key)
        ), None
    raise ValueError(f"unknown provider in {spec!r}")


def role_model(role: str, effort: str | None = None):
    """The role's model and settings, at the role's effort unless one is passed."""
    return build_model(ROLE_MODELS[role], effort or ROLE_EFFORT.get(role))


def web_search(max_uses: int = 4):
    """Live web research as a native tool. Anthropic-operated; bills per search."""
    from pydantic_ai import WebSearchTool
    from pydantic_ai.capabilities import NativeTool

    return NativeTool(WebSearchTool(max_uses=max_uses))


def in_fresh_thread(fn, *args, **kwargs):
    """Run a nested agent call outside the current agent run's thread and event loop."""
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(fn, *args, **kwargs).result()


def compact_json(value: Any) -> str:
    """Model-facing JSON: compact separators cut the payload roughly a quarter versus indented."""
    return json.dumps(value, separators=(",", ":"), default=str)


def load_prompt(role: str) -> tuple[str, str]:
    text = (REPO_ROOT / "prompts" / f"{role}.md").read_text()
    return text, hashlib.sha256(text.encode()).hexdigest()


def load_doctrine() -> str:
    """The standing rules every role works under, including how a player is evaluated."""
    return (REPO_ROOT / "playbook" / "DOCTRINE.md").read_text()


def price(model_name: str) -> tuple[float, float, float]:
    """Rates for a model id, matched on the longest known prefix; unknown ids price at zero."""
    key = max((k for k in PRICES if model_name.startswith(k)), key=len, default=None)
    if key is None:
        log.warning("no price for model %r; its calls are recorded at $0", model_name)
        return (0.0, 0.0, 0.0)
    return PRICES[key]


def cost_usd(
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    *,
    cache_write_1h_tokens: int = 0,
    web_searches: int = 0,
) -> Decimal:
    """`input_tokens` is pydantic-ai's total, which already counts cache reads and writes, so
    only the remainder bills at the full input rate."""
    pin, pout, pread = price(model_name)
    fresh = max(input_tokens - cache_read_tokens - cache_write_tokens, 0)
    write_5m = max(cache_write_tokens - cache_write_1h_tokens, 0)
    usd = (
        fresh * pin
        + output_tokens * pout
        + cache_read_tokens * pread
        + write_5m * pin * 1.25
        + cache_write_1h_tokens * pin * 2
    ) / 1_000_000 + web_searches * WEB_SEARCH_USD
    return Decimal(str(round(usd, 5)))


def run_usage(result, default_model: str) -> tuple[str, dict[str, int], Decimal]:
    """Tokens and cost of one agent run, priced per response at the model that served it, so a
    fallback bills at its own rate. Returns the model that served the final response."""
    from pydantic_ai.messages import ModelResponse

    tokens = {"input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0}
    searches = 0
    cost = Decimal(0)
    served = default_model
    for msg in result.new_messages():
        if not isinstance(msg, ModelResponse):
            continue
        u = msg.usage
        served = msg.model_name or default_model
        n_search = int(getattr(u, "web_searches", 0) or 0)
        tokens["input_tokens"] += u.input_tokens
        tokens["output_tokens"] += u.output_tokens
        tokens["cache_read"] += u.cache_read_tokens
        tokens["cache_write"] += u.cache_write_tokens
        searches += n_search
        cost += cost_usd(
            served,
            u.input_tokens,
            u.output_tokens,
            u.cache_read_tokens,
            u.cache_write_tokens,
            cache_write_1h_tokens=int(getattr(u, "cache_write_1h_tokens", 0) or 0),
            web_searches=n_search,
        )
    if searches:
        tokens["web_searches"] = searches
    return served, tokens, cost


def run_recorded(
    role: str,
    agent: Agent,
    prompt: str,
    *,
    team_id: int | None,
    stage: str | None,
    prompt_hash: str,
    input_ref: dict[str, Any] | None,
    model_settings=None,
) -> tuple[Any, int]:
    """Run an agent once and persist the report and the model call with cost."""
    spec = ROLE_MODELS[role]
    provider_name, model_name = spec.split(":", 1)
    t0, started = time.monotonic(), datetime.now(UTC)
    try:
        try:
            result = agent.run_sync(prompt, model_settings=model_settings)
        except ModelHTTPError as e:
            fallback = ROLE_FALLBACKS.get(role)
            if fallback is None or e.status_code != 400:
                raise
            log.warning(
                "%s: %s rejected the request (%s); retrying on %s", role, model_name, e, fallback
            )
            # The pre-D51 request shape: the answer through an output tool, not native JSON.
            with agent.override(model=build_model(fallback)[0]):
                result = agent.run_sync(
                    prompt,
                    model_settings=model_settings,
                    output_type=ToolOutput(agent.output_type),
                )
    except ModelHTTPError as e:
        # A dead key or an empty balance fails every job alike; say so once, loudly (D57).
        note_failure(e, provider_name)
        raise
    latency_ms = int((time.monotonic() - t0) * 1000)
    model_name, tokens, cost = run_usage(result, model_name)
    served_by = provider_of(model_name)
    note_ok(served_by if served_by != "model" else provider_name, model=model_name, started=started)
    itok, otok = tokens["input_tokens"], tokens["output_tokens"]
    cread, cwrite = tokens["cache_read"], tokens["cache_write"]
    output = result.output
    with session_scope() as session:
        report = AgentReport(
            team_id=team_id,
            role=role,
            stage=stage,
            provider=provider_name,
            model=model_name,
            prompt_hash=prompt_hash,
            input_ref=input_ref,
            output=output.model_dump(mode="json")
            if hasattr(output, "model_dump")
            else {"text": str(output)},
            sources=(input_ref or {}).get("sources", []),
            usage=tokens,
            cost_usd=cost,
            latency_ms=latency_ms,
        )
        session.add(report)
        session.flush()
        session.add(
            ModelCall(
                report_id=report.id,
                provider=provider_name,
                model=model_name,
                input_tokens=itok,
                output_tokens=otok,
                cache_read_tokens=cread,
                cache_write_tokens=cwrite,
                cost_usd=cost,
                latency_ms=latency_ms,
            )
        )
        report_id = report.id
    log.info("%s run: %s in / %s out, $%s, %sms", role, itok, otok, cost, latency_ms)
    return output, report_id
