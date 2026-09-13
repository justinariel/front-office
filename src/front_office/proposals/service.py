"""Proposals and approvals. One authorization per version, written atomically with its execution."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from front_office.db.models import Approval, Execution, Proposal, Team
from front_office.db.session import get_setting
from front_office.jobs.queue import URGENT, enqueue
from front_office.proposals.binding import canonical_items, terms_hash


def open_proposal(session: Session, team_id: int, kind: str) -> Proposal | None:
    return session.execute(
        select(Proposal)
        .where(Proposal.team_id == team_id, Proposal.kind == kind, Proposal.status == "open")
        .order_by(Proposal.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def create_or_supersede(
    session: Session,
    *,
    team_id: int,
    kind: str,
    scoring_period: int,
    items: list[dict[str, Any]],
    reasoning: str,
    expected_gain: float,
    sources: list[dict[str, Any]],
    expires_at: datetime,
    report_id: int | None,
    origin: str = "agent",
    confidence: dict[str, Any] | None = None,
) -> tuple[Proposal, str]:
    """Return (proposal, outcome) where outcome is 'unchanged', 'created', or 'superseded'."""
    existing = open_proposal(session, team_id, kind)
    if existing and canonical_items(existing.items) == canonical_items(items):
        return existing, "unchanged"
    version = 1
    key = str(uuid.uuid4())
    supersedes = None
    if existing:
        existing.status = "superseded"
        version = existing.version + 1
        key = existing.proposal_key
        supersedes = existing.id
    proposal = Proposal(
        proposal_key=key,
        team_id=team_id,
        kind=kind,
        scoring_period=scoring_period,
        version=version,
        status="open",
        items=items,
        reasoning=reasoning,
        expected_gain=expected_gain,
        sources=sources,
        expires_at=expires_at,
        supersedes_id=supersedes,
        report_id=report_id,
        terms_hash=terms_hash(team_id, scoring_period, items, version, expires_at),
        origin=origin,
        confidence=confidence,
    )
    session.add(proposal)
    session.flush()
    return proposal, ("superseded" if existing else "created")


@dataclass
class DecisionOutcome:
    status: (
        str  # approved | rejected | already_decided | superseded | expired | not_owner | mismatch
    )
    proposal_id: int | None = None
    execution_id: int | None = None
    message: str = ""


def decide(
    session: Session,
    *,
    proposal_id: int,
    version: int,
    decision: str,
    user_id: int,
    owner_id: int,
    message_id: int | None,
) -> DecisionOutcome:
    """Approve or reject. Approval also creates the execution and the urgent job, atomically."""
    if user_id != owner_id:
        return DecisionOutcome("not_owner", proposal_id, message="Only the owner can decide.")
    proposal = session.execute(
        select(Proposal).where(Proposal.id == proposal_id).with_for_update()
    ).scalar_one_or_none()
    if proposal is None:
        return DecisionOutcome("mismatch", proposal_id, message="Unknown proposal.")
    if proposal.version != version or proposal.status == "superseded":
        return DecisionOutcome(
            "superseded", proposal_id, message="This version was superseded; see the newer card."
        )
    if proposal.status != "open":
        return DecisionOutcome(
            "already_decided", proposal_id, message=f"Already {proposal.status}."
        )
    if proposal.expires_at <= datetime.now(UTC):
        proposal.status = "expired"
        session.flush()
        return DecisionOutcome(
            "expired", proposal_id, message="Expired; a fresh card will follow if still useful."
        )
    expected = terms_hash(
        proposal.team_id,
        proposal.scoring_period,
        proposal.items,
        proposal.version,
        proposal.expires_at,
    )
    if expected != proposal.terms_hash:
        return DecisionOutcome("mismatch", proposal_id, message="Terms hash mismatch; refusing.")

    approval = Approval(
        proposal_id=proposal.id,
        version=proposal.version,
        terms_hash=proposal.terms_hash,
        approver_discord_id=user_id,
        message_id=message_id,
        decision=decision,
    )
    session.add(approval)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        return DecisionOutcome("already_decided", proposal_id, message="Already decided.")

    from front_office.execution.policy import record_owner_decision

    record_owner_decision(session, proposal.id, decision)
    if decision == "reject":
        proposal.status = "rejected"
        session.flush()
        return DecisionOutcome("rejected", proposal_id, message="Rejected. Nothing will be sent.")

    proposal.status = "approved"
    team = session.get(Team, proposal.team_id)
    mode = get_setting(session, f"execution_mode:{proposal.kind}", "shadow")
    execution = Execution(
        team_id=proposal.team_id,
        account_id=team.account_id,
        authorization_kind="exact_move",
        authorization_ref=approval.id,
        idempotency_key=f"exec:approval:{approval.id}",
        state="queued",
        mode=mode,
    )
    session.add(execution)
    session.flush()
    enqueue(
        session,
        "execute",
        {"execution_id": execution.id, "proposal_id": proposal.id},
        idempotency_key=f"execute:{execution.id}",
        priority=URGENT,
        deadline=datetime.now(UTC) + timedelta(minutes=30),
        max_attempts=1,
    )
    return DecisionOutcome(
        "approved", proposal.id, execution.id, message=f"Approved. Executing ({mode})."
    )
