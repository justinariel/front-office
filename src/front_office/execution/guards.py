"""Kill switch and write caps, enforced in the executor, never in the agents."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from front_office.db.models import Execution
from front_office.db.session import get_setting

# An execution that may have reached ESPN and is not yet known to have: it blocks later moves
# on its team until it settles.
UNSETTLED = ("intent_persisted", "sent", "uncertain")
# One that has sent nothing yet: its job is still to run, or ended before the send (D64).
NOT_SENT = ("queued", "claimed", "locked")


def guard_reason(session: Session, account_id: int) -> str | None:
    if get_setting(session, "kill_switch", False):
        return "kill_switch"
    now = datetime.now(UTC)
    daily_cap = int(get_setting(session, "daily_write_cap", 20))
    weekly_cap = int(get_setting(session, "weekly_write_cap", 60))
    day = session.execute(
        select(func.count()).where(
            Execution.account_id == account_id, Execution.sent_at >= now - timedelta(days=1)
        )
    ).scalar_one()
    week = session.execute(
        select(func.count()).where(
            Execution.account_id == account_id, Execution.sent_at >= now - timedelta(days=7)
        )
    ).scalar_one()
    if day >= daily_cap:
        return f"daily_cap ({day}/{daily_cap})"
    if week >= weekly_cap:
        return f"weekly_cap ({week}/{weekly_cap})"
    return None


def conflicting_execution(
    session: Session, team_id: int, player_ids: set[int], exclude_id: int
) -> Execution | None:
    """An unsettled execution on this team touching any of these players blocks a new one."""
    rows = session.execute(
        select(Execution).where(
            Execution.team_id == team_id,
            Execution.id != exclude_id,
            Execution.state.in_(UNSETTLED),
        )
    ).scalars()
    for ex in rows:
        touched = {it.get("playerId") for it in (ex.request or {}).get("items", [])}
        if touched & player_ids or not touched:
            return ex
    return None
