"""The Personnel Director decides whether today's scan is worth one roster move."""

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


class RosterDecision(BaseModel):
    decision: str = Field(description="propose | hold")
    add: str | None = Field(default=None, description="exact player name from the scan")
    drop: str | None = Field(default=None, description="exact player name from our roster")
    horizon: str = Field(default="none", description="week | month | season | none")
    confidence: int = Field(
        ge=0, le=100, description="that this improves our chance to win the league"
    )
    reasons: list[str] = Field(max_length=3, description="one line each, with numbers")
    lenses: list[str] = Field(
        default_factory=list,
        max_length=7,
        description=(
            "one line per evaluation lens for the add and the drop: 'Role: ...', 'Situation: ...', "
            "'Health: ...', 'Schedule: ...', 'Market: ...', 'Fit: ...'"
        ),
    )
    what_would_change_my_mind: str | None = None
    closest_call: str | None = Field(
        default=None,
        description="if hold: the move you came closest to proposing and why not, one line",
    )


def decide_roster_move(team_id: int, context: dict[str, Any]) -> tuple[RosterDecision, int]:
    instructions, prompt_hash = load_prompt("personnel")
    model, settings = build_model(ROLE_MODELS["personnel"])
    agent = Agent(
        model,
        output_type=RosterDecision,
        instructions=instructions + "\n\nDOCTRINE:\n" + load_doctrine(),
        capabilities=[web_search(max_uses=5)],
    )
    return run_recorded(
        "personnel",
        agent,
        "TODAY:\n" + json.dumps(context, indent=1, default=str),
        team_id=team_id,
        stage="roster_decision",
        prompt_hash=prompt_hash,
        input_ref={"adds": [o.get("add") for o in context.get("opportunities", [])][:8]},
        model_settings=settings,
    )
