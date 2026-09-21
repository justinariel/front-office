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
    "personnel": "anthropic:claude-sonnet-5",  # D49: cost over "smartest possible"
    "head_coach": "anthropic:claude-sonnet-5",  # explains a lineup the optimizer computed
    "gm_notes": "anthropic:claude-sonnet-5",  # short news notes in the GM's voice
    "game_update": "anthropic:claude-sonnet-5",  # game-day score blurbs
    "scout_briefing": "anthropic:claude-sonnet-5",
    "scout_triage": "openai:gpt-5.6-luna",
    "reviewer": "openai:gpt-5.6-sol",  # second opinion stays another family (D49)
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


def cost_usd(
    model_name: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> Decimal:
    """Cache reads bill at 0.1x the input rate and writes at 1.25x (5m) or 2x (1h); usage does
    not split writes by TTL, so writes are priced at 1.25x — the 1h instruction prefix writes
    are small next to message-cache writes."""
    pin, pout = PRICES.get(model_name, (0.0, 0.0))
    usd = (
        input_tokens * pin
        + output_tokens * pout
        + cache_read_tokens * pin * 0.1
        + cache_write_tokens * pin * 1.25
    ) / 1_000_000
    return Decimal(str(round(usd, 5)))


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
    t0 = time.monotonic()
    result = agent.run_sync(prompt, model_settings=model_settings)
    latency_ms = int((time.monotonic() - t0) * 1000)
    usage = result.usage() if callable(result.usage) else result.usage
    itok = int(getattr(usage, "input_tokens", 0) or 0)
    otok = int(getattr(usage, "output_tokens", 0) or 0)
    cread = int(getattr(usage, "cache_read_tokens", 0) or 0)
    cwrite = int(getattr(usage, "cache_write_tokens", 0) or 0)
    cost = cost_usd(model_name, itok, otok, cread, cwrite)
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
            usage={
                "input_tokens": itok,
                "output_tokens": otok,
                "cache_read": cread,
                "cache_write": cwrite,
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
    log.info("%s run: %s in / %s out, $%s, %sms", role, itok, otok, cost, latency_ms)
    return output, report_id
