"""Reviewer stages share one conversation: evidence is sent once, stage 2 continues it."""

from __future__ import annotations

from pydantic_ai import Agent
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import front_office.agents.reviewer as reviewer
from front_office.agents.reviewer import Critique, Ranking, review

RANK_ARGS = {"ranked": ["add Puka", "hold"], "confidence": 72, "reasons": ["usage up"]}
CRIT_ARGS = {
    "verdict": "concur",
    "confidence": 64,
    "one_line": "Add is right; usage supports it.",
    "concerns": [],
    "better_option": None,
}


def _make_agent(seen_prompts: list[str]):
    def respond(messages, info):
        request = messages[-1]
        text = " ".join(str(getattr(p, "content", "")) for p in request.parts)
        seen_prompts.append(text)
        if "Stage 1" in text:
            tool = next(t for t in info.output_tools if "ranking" in t.name.lower())
            return ModelResponse(parts=[ToolCallPart(tool.name, RANK_ARGS)])
        tool = next(t for t in info.output_tools if "critique" in t.name.lower())
        return ModelResponse(parts=[TextPart(""), ToolCallPart(tool.name, CRIT_ARGS)])

    return Agent(FunctionModel(respond), output_type=[Ranking, Critique])


def test_stage2_continues_history_without_resending_evidence(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(reviewer, "_review_agent", lambda: (_make_agent(seen), None, "prompt-hash"))
    recorded = []

    def fake_record(role, result, **kw):
        recorded.append((role, kw["stage"]))
        return len(recorded)

    monkeypatch.setattr(reviewer, "record_run", fake_record)

    out = review(
        team_id=1,
        kind="roster",
        evidence={"players": ["Puka"]},
        options=[{"label": "add Puka"}, {"label": "hold"}],
        proposal={"verdict": "add Puka"},
    )

    assert [s for _, s in recorded] == ["review_rank", "review_critique"]
    stage1, stage2 = seen
    assert "EVIDENCE" in stage1 and "Puka" in stage1
    # Stage 2's new prompt carries only the proposal; evidence and ranking ride in history.
    assert "EVIDENCE" not in stage2 and "YOUR OWN RANKING" not in stage2
    assert "STAFF PROPOSAL" in stage2
    assert out["verdict"] == "concur" and out["independent_top"] == "add Puka"
    assert out["reports"] == [1, 2]
