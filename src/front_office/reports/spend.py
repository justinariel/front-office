"""Monday spend report: what the staff cost last week, by role and model."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from front_office.chat.cards import post_ops
from front_office.db.models import AgentReport, ModelCall
from front_office.db.session import session_scope


def weekly_spend(days: int = 7) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(days=days)
    with session_scope() as session:
        rows = session.execute(
            select(AgentReport.role, ModelCall.model, func.count(), func.sum(ModelCall.cost_usd))
            .join(AgentReport, AgentReport.id == ModelCall.report_id, isouter=True)
            .where(ModelCall.created_at >= since)
            .group_by(AgentReport.role, ModelCall.model)
            .order_by(func.sum(ModelCall.cost_usd).desc())
        ).all()
    lines = [(role or "unknown", model, int(n), float(cost or 0)) for role, model, n, cost in rows]
    total = sum(c for _, _, _, c in lines)
    return {"since": since.isoformat(), "total_usd": round(total, 2), "by_role": lines}


def post_spend_report() -> dict[str, Any]:
    rep = weekly_spend()
    text = [f"**Weekly spend: ${rep['total_usd']:.2f}** (models only; web searches billed within)"]
    for role, model, n, cost in rep["by_role"][:8]:
        text.append(f"• {role} on {model}: {n} calls, ${cost:.2f}")
    post_ops("\n".join(text))
    return rep
