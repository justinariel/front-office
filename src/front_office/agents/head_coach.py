"""The Head Coach explains the optimizer's decision in one line and up to four bullets."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from front_office.agents.base import (
    ROLE_MODELS,
    build_model,
    compact_json,
    load_doctrine,
    load_prompt,
    run_recorded,
)
from front_office.optimizer.judgment import NEAR_TIE


class Adjustment(BaseModel):
    player: str = Field(description="exact player name from the data")
    delta: float = Field(
        ge=-NEAR_TIE,
        le=NEAR_TIE,
        description=(
            "points added to (or taken from) his projection; one per player, and no two "
            "players moved more than the band apart"
        ),
    )
    reason: str = Field(
        description=(
            "under 20 words, from the data given: status, usage, matchup; game environment "
            "only for what the projection missed, at most 1 point"
        )
    )


class LineupExplanation(BaseModel):
    headline: str = Field(description="one line, under 18 words: the change and the projected gain")
    bullets: list[str] = Field(max_length=4, description="each under 16 words")
    flags: list[str] = Field(default_factory=list, description="risks the numbers cannot see")
    adjustments: list[Adjustment] = Field(
        default_factory=list,
        max_length=3,
        description="judgment calls inside the near-tie band; empty most weeks",
    )
    confidence: int = Field(
        default=60,
        ge=0,
        le=100,
        description="that the lineup after your adjustments is right",
    )


def explain(
    team_id: int, context: dict[str, Any], prompt_hash_extra: str = ""
) -> tuple[LineupExplanation, int]:
    instructions, prompt_hash = load_prompt("head_coach")
    model, settings = build_model(ROLE_MODELS["head_coach"])
    agent = Agent(
        model,
        output_type=LineupExplanation,
        instructions=instructions + "\n\nDOCTRINE:\n" + load_doctrine(),
    )
    prompt = "Explain this lineup change to the owner.\n\nDATA:\n" + compact_json(context)
    return run_recorded(
        "head_coach",
        agent,
        prompt,
        team_id=team_id,
        stage="lineup_explanation",
        prompt_hash=prompt_hash,
        input_ref={
            "snapshot_id": context.get("snapshot_id"),
            "sources": context.get("sources", []),
        },
        model_settings=settings,
    )
