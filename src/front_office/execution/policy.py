"""Standing rules (DESIGN 11.8): shadow simulation, an enablement tally, and the live path."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from front_office.db.models import Execution, PolicyFiring, PolicyVersion, Proposal, Team
from front_office.db.session import get_setting, session_scope
from front_office.jobs.queue import URGENT, enqueue

log = logging.getLogger(__name__)

INACTIVE_SWAP = {
    "kind": "inactive_swap",
    "trigger_statuses": ["OUT", "INJURY_RESERVE", "SUSPENSION"],
    "minutes_before_kickoff": 20,
    "never": ["add", "drop", "ir"],
}
REQUIRED_MATCHES = 3


def ensure_policy(session, team_id: int) -> PolicyVersion:
    row = session.execute(
        select(PolicyVersion)
        .where(
            PolicyVersion.team_id == team_id,
            PolicyVersion.kind == "inactive_swap",
            PolicyVersion.superseded_by.is_(None),
        )
        .order_by(PolicyVersion.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if row:
        return row
    row = PolicyVersion(
        team_id=team_id,
        kind="inactive_swap",
        policy=INACTIVE_SWAP,
        terms_hash=hashlib.sha256(json.dumps(INACTIVE_SWAP, sort_keys=True).encode()).hexdigest(),
        enabled=False,
    )
    session.add(row)
    session.flush()
    return row


def schedule_policy_check(session, proposal: Proposal, kickoff: datetime) -> None:
    """When a fast card is posted for an OUT starter, check it again shortly before kickoff."""
    policy = ensure_policy(session, proposal.team_id)
    when = kickoff - timedelta(minutes=int(policy.policy.get("minutes_before_kickoff", 20)))
    if when <= datetime.now(UTC):
        when = datetime.now(UTC) + timedelta(seconds=5)
    enqueue(
        session,
        "policy_check",
        {"proposal_id": proposal.id, "policy_version_id": policy.id},
        idempotency_key=f"policy_check:{proposal.id}",
        priority=URGENT,
        run_at=when,
        max_attempts=1,
    )


def policy_check(proposal_id: int, policy_version_id: int) -> dict[str, Any]:
    """At T-20 with no owner decision the rule fires: shadow records, live executes."""
    with session_scope() as session:
        proposal = session.get(Proposal, proposal_id)
        policy = session.get(PolicyVersion, policy_version_id)
        if proposal is None or policy is None:
            return {"skipped": "missing"}
        if proposal.status != "open":
            return {"skipped": proposal.status}
        if proposal.expires_at <= datetime.now(UTC):
            return {"skipped": "expired"}
        unsettled = session.execute(
            select(Execution).where(
                Execution.team_id == proposal.team_id,
                Execution.state.in_(("intent_persisted", "sent", "uncertain")),
            )
        ).first()
        if unsettled:
            return {"skipped": "uncertain execution on team"}
        mode = (
            "live"
            if policy.enabled and get_setting(session, "execution_mode:lineup", "shadow") == "live"
            else "shadow"
        )
        firing = PolicyFiring(
            policy_version_id=policy.id, event_ref=f"proposal:{proposal.id}", mode=mode
        )
        session.add(firing)
        session.flush()
        if mode == "live":
            team = session.get(Team, proposal.team_id)
            ex = Execution(
                team_id=team.id,
                account_id=team.account_id,
                authorization_kind="policy",
                authorization_ref=firing.id,
                idempotency_key=f"exec:policy:{firing.id}",
                state="queued",
                mode="live",
            )
            session.add(ex)
            session.flush()
            firing.execution_id = ex.id
            proposal.status = "approved"
            enqueue(
                session,
                "execute",
                {"execution_id": ex.id, "proposal_id": proposal.id},
                idempotency_key=f"execute:{ex.id}",
                priority=URGENT,
                deadline=datetime.now(UTC) + timedelta(minutes=30),
                max_attempts=1,
            )
            return {"fired": "live", "execution_id": ex.id}
        log.info("standing rule would have executed proposal %s (shadow)", proposal.id)
        return {"fired": "shadow", "firing_id": firing.id}


def record_owner_decision(session, proposal_id: int, decision: str) -> None:
    """Called when the owner decides a card: grade any shadow firing on that card."""
    for f in session.execute(
        select(PolicyFiring).where(
            PolicyFiring.event_ref == f"proposal:{proposal_id}", PolicyFiring.mode == "shadow"
        )
    ).scalars():
        f.matched_owner_decision = decision == "approve"


def policy_status(session, team_id: int) -> dict[str, Any]:
    policy = ensure_policy(session, team_id)
    firings = (
        session.execute(select(PolicyFiring).where(PolicyFiring.policy_version_id == policy.id))
        .scalars()
        .all()
    )
    graded = [f for f in firings if f.matched_owner_decision is not None]
    matched = sum(1 for f in graded if f.matched_owner_decision)
    mismatched = len(graded) - matched
    eligible = matched >= REQUIRED_MATCHES and mismatched == 0
    return {
        "policy_version_id": policy.id,
        "enabled": policy.enabled,
        "firings": len(firings),
        "graded": len(graded),
        "matched": matched,
        "mismatched": mismatched,
        "eligible": eligible,
    }
