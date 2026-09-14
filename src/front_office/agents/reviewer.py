"""The Reviewer: another model family ranks options from raw evidence, then critiques the staff."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from front_office.agents.base import (
    ROLE_MODELS,
    build_model,
    load_doctrine,
    load_prompt,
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


def review(
    *,
    team_id: int | None,
    kind: str,
    evidence: dict[str, Any],
    options: list[dict[str, Any]],
    proposal: dict[str, Any],
) -> dict[str, Any]:
    """Two stages, two records. Returns a compact verdict for the card plus report ids."""
    rank_agent, settings, prompt_hash = _agent(Ranking, "This is stage 1: rank the options.")
    ranking, rank_id = run_recorded(
        "reviewer",
        rank_agent,
        f"KIND: {kind}\n\nEVIDENCE:\n{json.dumps(evidence, indent=1, default=str)}\n\n"
        f"OPTIONS:\n{json.dumps(options, indent=1, default=str)}",
        team_id=team_id,
        stage="review_rank",
        prompt_hash=prompt_hash,
        input_ref={"kind": kind, "options": [o.get("label") for o in options]},
        model_settings=settings,
    )
    crit_agent, settings, prompt_hash = _agent(
        Critique, "This is stage 2: critique the staff's proposal."
    )
    critique, crit_id = run_recorded(
        "reviewer",
        crit_agent,
        f"KIND: {kind}\n\nYOUR OWN RANKING (stage 1): {ranking.model_dump()}\n\n"
        f"STAFF PROPOSAL:\n{json.dumps(proposal, indent=1, default=str)}\n\n"
        f"EVIDENCE:\n{json.dumps(evidence, indent=1, default=str)}",
        team_id=team_id,
        stage="review_critique",
        prompt_hash=prompt_hash,
        input_ref={"kind": kind, "rank_report": rank_id},
        model_settings=settings,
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
        f"CONTEXT:\n{json.dumps(context or {}, default=str)[:6000]}",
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
