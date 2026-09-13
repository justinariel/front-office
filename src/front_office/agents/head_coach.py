"""The Head Coach explains the optimizer's decision in one line and up to four bullets."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from front_office.agents.base import ROLE_MODELS, build_model, load_prompt, run_recorded


class LineupExplanation(BaseModel):
    headline: str = Field(description="one line, under 18 words: the change and the projected gain")
    bullets: list[str] = Field(max_length=4, description="each under 16 words")
    flags: list[str] = Field(default_factory=list, description="risks the numbers cannot see")
    confidence: int = Field(default=60, ge=0, le=100, description="that this change is right")


def explain(
    team_id: int, context: dict[str, Any], prompt_hash_extra: str = ""
) -> tuple[LineupExplanation, int]:
    instructions, prompt_hash = load_prompt("head_coach")
    model, settings = build_model(ROLE_MODELS["head_coach"])
    agent = Agent(model, output_type=LineupExplanation, instructions=instructions)
    prompt = "Explain this lineup change to the owner.\n\nDATA:\n" + json.dumps(
        context, indent=1, default=str
    )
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
