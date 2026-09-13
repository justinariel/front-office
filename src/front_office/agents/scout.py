"""The Scout triages in-scope news in batches. Cheap model, strict schema."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from front_office.agents.base import ROLE_MODELS, build_model, load_prompt, run_recorded


class Triage(BaseModel):
    news_id: int
    severity: str = Field(description="none | low | medium | high")
    status_change: bool
    opportunity_for: list[str] = Field(default_factory=list)
    action_needed: bool
    summary: str


class TriageBatch(BaseModel):
    items: list[Triage]


def triage(items: list[dict[str, Any]]) -> tuple[TriageBatch, int]:
    instructions, prompt_hash = load_prompt("scout")
    model, settings = build_model(ROLE_MODELS["scout_triage"])
    agent = Agent(model, output_type=TriageBatch, instructions=instructions)
    prompt = "Triage every item. Return one entry per news_id.\n\nITEMS:\n" + json.dumps(
        items, indent=1, default=str
    )
    return run_recorded(
        "scout_triage",
        agent,
        prompt,
        team_id=None,
        stage="triage",
        prompt_hash=prompt_hash,
        input_ref={"news_ids": [i["news_id"] for i in items]},
        model_settings=settings,
    )
