"""Shared agent plumbing: model construction per role, run recording, cost accounting."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic_ai import Agent

from front_office.db.models import AgentReport, ModelCall
from front_office.db.session import session_scope
from front_office.settings import get_settings

log = logging.getLogger(__name__)
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

REPO_ROOT = Path(__file__).resolve().parents[3]

# USD per million tokens (input, output), published 2026-09-12. Cache rates handled as input.
PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5-1": (10.0, 50.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-haiku-4-5": (1.0, 5.0),
    "gpt-6-astra": (10.0, 50.0),
    "gpt-5.6-sol": (4.0, 20.0),
    "gpt-5.6-terra": (2.0, 12.0),
    "gpt-5.6-luna": (0.20, 1.20),
}

ROLE_MODELS: dict[str, str] = {
    "gm": "anthropic:claude-opus-5",  # chat stays fast
    "gm_notes": "anthropic:claude-sonnet-5",  # news commentary; no decision rides on it
    "game_update": "anthropic:claude-sonnet-5",  # score recaps; no decision rides on it
    "personnel": "anthropic:claude-fable-5-1",  # highest-judgment, not time-critical
    "head_coach": "anthropic:claude-sonnet-5",  # explains the optimizer's deterministic result
    "scout_briefing": "anthropic:claude-sonnet-5",
    "scout_triage": "openai:gpt-5.6-luna",
    "reviewer": "openai:gpt-6-astra",  # second opinion as strong as the first, other family
}

# output_config.effort for Anthropic roles; unset means the model's default. Explanation
# and recap roles do their work at low/medium; judgment roles keep the default depth.
ROLE_EFFORT: dict[str, str] = {
    "head_coach": "medium",
    "scout_briefing": "low",
    "game_update": "low",
}


def role_model(role: str) -> str:
    """The model for a role: FO_ROLE_MODELS env overrides win over the defaults above."""
    return get_settings().role_models.get(role, ROLE_MODELS[role])


def build_model(spec: str, effort: str | None = None, cache_messages: str | None = None):
    """Model + settings for a role.

    cache_messages ("5m" | "1h") additionally caches the growing message prefix — set it
    only for agents that iterate (tool loops, multi-turn chat); on a single-shot agent it
    is a pure write surcharge with no later read.
    """
    provider_name, model_name = spec.split(":", 1)
    settings = get_settings()
    if provider_name == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
        from pydantic_ai.providers.anthropic import AnthropicProvider

        ms = AnthropicModelSettings(
            anthropic_thinking={"type": "adaptive"},
            max_tokens=16000,
            # The static prefix (instructions + doctrine + tool schemas) re-bills on every
            # request without these; a cache read costs a tenth (a fortieth on fable-5-1).
            anthropic_cache_instructions="5m",
            anthropic_cache_tool_definitions="5m",
        )
        if cache_messages:
            ms["anthropic_cache"] = cache_messages
        if effort:
            ms["anthropic_effort"] = effort
        return AnthropicModel(
            model_name, provider=AnthropicProvider(api_key=settings.anthropic_api_key)
        ), ms
    if provider_name == "openai":
        from pydantic_ai.models.openai import OpenAIResponsesModel, OpenAIResponsesModelSettings
        from pydantic_ai.providers.openai import OpenAIProvider

        # max_tokens maps to max_output_tokens and includes reasoning tokens on
        # reasoning models -- keep headroom or structured output can truncate.
        ms = OpenAIResponsesModelSettings(max_tokens=8000, openai_text_verbosity="low")
        return OpenAIResponsesModel(
            model_name, provider=OpenAIProvider(api_key=settings.openai_api_key)
        ), ms
    raise ValueError(f"unknown provider in {spec!r}")


def build_role_model(role: str, cache_messages: str | None = None):
    """build_model resolved through the role table, with the role's effort default."""
    return build_model(
        role_model(role), effort=ROLE_EFFORT.get(role), cache_messages=cache_messages
    )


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


def ctx_json(obj: Any) -> str:
    """Serialize prompt context compactly; whitespace is billed like any other token."""
    return json.dumps(obj, separators=(",", ":"), default=str)


def load_prompt(role: str) -> tuple[str, str]:
    text = (REPO_ROOT / "prompts" / f"{role}.md").read_text()
    return text, hashlib.sha256(text.encode()).hexdigest()


def load_doctrine() -> str:
    """The standing rules every role works under, including how a player is evaluated."""
    return (REPO_ROOT / "playbook" / "DOCTRINE.md").read_text()


# Cache token pricing, as multiples of the base input rate.
CACHE_READ_MULT: dict[str, float] = {"claude-fable-5-1": 0.025}  # every other model: 0.10
CACHE_READ_DEFAULT = 0.10
# 5-minute-TTL writes. 1-hour writes (GM chat) bill 2.0x, but the usage object carries no
# per-TTL split, so those small per-turn deltas are under-priced here by 0.75x-of-input.
CACHE_WRITE_MULT = 1.25


def _price_for(model_name: str) -> tuple[float, float] | None:
    """Exact match first, then prefix match so date-suffixed API model ids still price."""
    if model_name in PRICES:
        return PRICES[model_name]
    return next((v for k, v in PRICES.items() if model_name.startswith(k)), None)


def cost_usd(
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_write: int = 0,
) -> Decimal:
    """Bill from usage counts. pydantic-ai's input_tokens INCLUDES cache read/write tokens."""
    prices = _price_for(model_name)
    if prices is None:
        log.warning("no price for model %r; recording $0", model_name)
        return Decimal("0")
    pin, pout = prices
    read_mult = next(
        (v for k, v in CACHE_READ_MULT.items() if model_name.startswith(k)), CACHE_READ_DEFAULT
    )
    fresh = max(input_tokens - cache_read - cache_write, 0)
    usd = (
        fresh * pin
        + cache_read * pin * read_mult
        + cache_write * pin * CACHE_WRITE_MULT
        + output_tokens * pout
    ) / 1_000_000
    return Decimal(str(round(usd, 5)))


def actual_model(result: Any, fallback: str) -> str:
    """The model that served the run, from the response itself — not the role's config."""
    for message in reversed(result.all_messages()):
        name = getattr(message, "model_name", None)
        if name:
            return str(name)
    return fallback


def web_search_count(result: Any) -> int:
    """Provider-billed searches this run made; they never appear in token usage.

    new_messages() scopes the count to this run — a run continuing an earlier
    conversation must not re-count the history's searches. The part carries the tool
    identity in tool_name (tool_kind stays None for web search in pydantic-ai 2.43);
    Anthropic runs also report the billed count in usage details — trust the larger.
    """
    messages = result.new_messages() if hasattr(result, "new_messages") else result.all_messages()
    scanned = sum(
        1
        for message in messages
        for part in getattr(message, "parts", ())
        if getattr(part, "part_kind", "") == "builtin-tool-call"
        and "web_search" in (getattr(part, "tool_name", "") or "")
    )
    usage = result.usage() if callable(result.usage) else result.usage
    details = getattr(usage, "details", None) or {}
    return max(scanned, int(details.get("web_search_requests", 0) or 0))


def record_run(
    role: str,
    result: Any,
    *,
    team_id: int | None,
    stage: str | None,
    prompt_hash: str,
    input_ref: dict[str, Any] | None,
    latency_ms: int,
    output_json: dict[str, Any] | None = None,
) -> int:
    """Persist the report and the model call, with cost, for a completed run."""
    spec = role_model(role)
    provider_name = spec.split(":", 1)[0]
    model_name = actual_model(result, spec.split(":", 1)[1])
    usage = result.usage() if callable(result.usage) else result.usage
    itok = int(getattr(usage, "input_tokens", 0) or 0)
    otok = int(getattr(usage, "output_tokens", 0) or 0)
    cread = int(getattr(usage, "cache_read_tokens", 0) or 0)
    cwrite = int(getattr(usage, "cache_write_tokens", 0) or 0)
    searches = web_search_count(result)
    cost = cost_usd(model_name, itok, otok, cache_read=cread, cache_write=cwrite)
    output = result.output
    if output_json is None:
        output_json = (
            output.model_dump(mode="json")
            if hasattr(output, "model_dump")
            else {"text": str(output)}
        )
    with session_scope() as session:
        report = AgentReport(
            team_id=team_id,
            role=role,
            stage=stage,
            provider=provider_name,
            model=model_name,
            prompt_hash=prompt_hash,
            input_ref=input_ref,
            output=output_json,
            sources=(input_ref or {}).get("sources", []),
            usage={
                "input_tokens": itok,
                "output_tokens": otok,
                "cache_read": cread,
                "cache_write": cwrite,
                "web_searches": searches,
            },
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
    log.info(
        "%s run: %s in (%s cached) / %s out, %s searches, $%s, %sms",
        role,
        itok,
        cread,
        otok,
        searches,
        cost,
        latency_ms,
    )
    return report_id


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
    t0 = time.monotonic()
    result = agent.run_sync(prompt, model_settings=model_settings)
    latency_ms = int((time.monotonic() - t0) * 1000)
    report_id = record_run(
        role,
        result,
        team_id=team_id,
        stage=stage,
        prompt_hash=prompt_hash,
        input_ref=input_ref,
        latency_ms=latency_ms,
    )
    return result.output, report_id
