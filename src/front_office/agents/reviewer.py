"""The Reviewer: another model family ranks options from raw evidence, then critiques the staff."""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from front_office.agents.base import (
    ROLE_MODELS,
    build_model,
    ctx_json,
    load_doctrine,
    load_prompt,
    record_run,
    run_recorded,
    web_search,
)


class Ranking(BaseModel):
    ranked: list[str] = Field(description="option labels, best first")
    confidence: int = Field(ge=0, le=100, description="that the top option is the best available")
    reasons: list[str] = Field(max_length=3)


class Critique(BaseModel):
    verdict: str = Field(description="concur | dissent")
    confidence: int = Field(ge=0, le=100)
    one_line: str = Field(description="under 18 words: the verdict and the main reason")
    concerns: list[str] = Field(default_factory=list, max_length=3)
    better_option: str | None = None


def _agent(output_type, stage_note: str) -> tuple[Agent, Any, str]:
    instructions, prompt_hash = load_prompt("reviewer")
    model, settings = build_model(ROLE_MODELS["reviewer"])
    agent = Agent(
        model,
        output_type=output_type,
        instructions=instructions + "\n\n" + stage_note + "\n\nDOCTRINE:\n" + load_doctrine(),
        capabilities=[web_search(max_uses=2)],
    )
    return agent, settings, prompt_hash


def _review_agent() -> tuple[Agent, Any, str]:
    """One agent for both stages: the union output type keeps the tool set byte-identical
    across the two requests, so the provider's prefix cache covers stage 1 in stage 2."""
    instructions, prompt_hash = load_prompt("reviewer")
    model, settings = build_model(ROLE_MODELS["reviewer"])
    agent = Agent(
        model,
        output_type=[Ranking, Critique],
        instructions=instructions + "\n\nDOCTRINE:\n" + load_doctrine(),
        capabilities=[web_search(max_uses=2)],
    )
    return agent, settings, prompt_hash


def review(
    *,
    team_id: int | None,
    kind: str,
    evidence: dict[str, Any],
    options: list[dict[str, Any]],
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Two stages, two records, one conversation. Stage 2 continues stage 1's message
    history, so the evidence is sent (and billed fresh) once; the ranking the critique
    reacts to is the model's own prior turn rather than a re-pasted copy."""
    agent, settings, prompt_hash = _review_agent()
    if settings is not None:
        settings = {**settings, "openai_prompt_cache_key": f"review:{kind}:{team_id}"}
    t0 = time.monotonic()
    first = agent.run_sync(
        f"Stage 1 — rank the options; return a Ranking.\n\nKIND: {kind}\n\n"
        f"EVIDENCE:\n{ctx_json(evidence)}\n\nOPTIONS:\n{ctx_json(options)}",
        model_settings=settings,
    )
    ranking = first.output
    if not isinstance(ranking, Ranking):
        raise TypeError(f"reviewer stage 1 returned {type(ranking).__name__}, expected Ranking")
    rank_id = record_run(
        "reviewer",
        first,
        team_id=team_id,
        stage="review_rank",
        prompt_hash=prompt_hash,
        input_ref={"kind": kind, "options": [o.get("label") for o in options]},
        latency_ms=int((time.monotonic() - t0) * 1000),
    )
    t0 = time.monotonic()
    second = agent.run_sync(
        "Stage 2 — you now see the staff's proposal; critique it and return a Critique. "
        "The evidence and your own stage-1 ranking are above; do not restate them.\n\n"
        f"STAFF PROPOSAL:\n{ctx_json(proposal)}",
        message_history=first.all_messages(),
        model_settings=settings,
    )
    critique = second.output
    if not isinstance(critique, Critique):
        raise TypeError(f"reviewer stage 2 returned {type(critique).__name__}, expected Critique")
    crit_id = record_run(
        "reviewer",
        second,
        team_id=team_id,
        stage="review_critique",
        prompt_hash=prompt_hash,
        input_ref={"kind": kind, "rank_report": rank_id},
        latency_ms=int((time.monotonic() - t0) * 1000),
    )
    model_name = ROLE_MODELS["reviewer"].split(":", 1)[1]
    return {
        "model": model_name,
        "verdict": critique.verdict,
        "confidence": critique.confidence,
        "one_line": critique.one_line,
        "concerns": critique.concerns,
        "better_option": critique.better_option,
        "independent_top": ranking.ranked[0] if ranking.ranked else None,
        "independent_confidence": ranking.confidence,
        "reports": [rank_id, crit_id],
    }


def cross_check(
    question: str, answer: str, context: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Free-form second opinion for the GM in chat: is this answer right?"""
    agent, settings, prompt_hash = _agent(
        Critique, "This is a chat cross-check: the staff answered the owner; is the answer right?"
    )
    critique, rid = run_recorded(
        "reviewer",
        agent,
        f"QUESTION:\n{question}\n\nSTAFF ANSWER:\n{answer}\n\n"
        f"CONTEXT:\n{ctx_json(context or {})[:6000]}",
        team_id=None,
        stage="cross_check",
        prompt_hash=prompt_hash,
        input_ref={"question": question[:200]},
        model_settings=settings,
    )
    return {
        "model": ROLE_MODELS["reviewer"].split(":", 1)[1],
        **critique.model_dump(),
        "report_id": rid,
    }
