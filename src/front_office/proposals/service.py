"""Proposals and approvals. One authorization per version, written atomically with its execution."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from front_office.db.models import Approval, Execution, Proposal, Team
from front_office.db.session import get_setting
from front_office.jobs.queue import URGENT, enqueue
from front_office.proposals.binding import canonical_items, terms_hash

ZERO_SLOT = "zero_slot"


def open_proposal(
    session: Session, team_id: int, kind: str, *, origin: str | None = None, key: str | None = None
) -> Proposal | None:
    """The team's open card of this kind. A zero-slot card (D62) is its own line: it is found
    only by its hole's key, and every other caller sees past it, so a hole card and the
    Personnel Director's add/drop never supersede each other."""
    query = select(Proposal).where(
        Proposal.team_id == team_id, Proposal.kind == kind, Proposal.status == "open"
    )
    if origin == ZERO_SLOT:
        query = query.where(
            Proposal.origin == ZERO_SLOT,
            Proposal.sources[0]["zero_slot"]["key"].astext == key,
        )
    else:
        query = query.where(Proposal.origin != ZERO_SLOT)
    return session.execute(query.order_by(Proposal.id.desc()).limit(1)).scalar_one_or_none()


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
    force: bool = False,
    read_at: datetime | None = None,
    supersede_key: str | None = None,
    settled: Callable[[Session], bool] | None = None,
) -> tuple[Proposal | None, str]:
    """Return (proposal, outcome) where outcome is 'unchanged', 'created', 'superseded',
    'stale' or 'settled'.

    force supersedes an open card even when the items match: the same moves can come with a
    different recommendation (the Head Coach backing them, or dissenting). `read_at` is when the
    ESPN read behind these items was made: an open card from a newer read stands ('stale'), so a
    general-lane card that spent a minute with the Head Coach cannot replace the kickoff card
    that benched a starter ruled out meanwhile (D59). `supersede_key` names the hole a
    zero-slot card is for; `settled`, run under the lock in this transaction, returns True when
    the card must not be made after all (another worker carded the hole first, or the owner
    decided meanwhile): then (None, 'settled') (D62)."""
    # Serialize creators for one team and kind until this transaction commits: a status check
    # and a note-triggered lineup run can land together, and each must see the other's card.
    # The two-key form keeps clear of the executor's single-key account locks.
    session.execute(
        text("select pg_advisory_xact_lock(:team, hashtext(:kind))"),
        {"team": team_id, "kind": kind},
    )
    if settled is not None and settled(session):
        return None, "settled"
    existing = open_proposal(session, team_id, kind, origin=origin, key=supersede_key)
    # A card past its expiry is never the current one, even with the same moves (next week's,
    # or a later window's): it is superseded and the new version posted (D59).
    current = existing is not None and existing.expires_at > datetime.now(UTC)
    if current and not force and canonical_items(existing.items) == canonical_items(items):
        return existing, "unchanged"
    if current and read_at is not None:
        newer = ((existing.sources or [{}])[0] or {}).get("read_at")
        if newer and datetime.fromisoformat(newer) > read_at:
            return existing, "stale"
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


DECISIONS = ("approve", "reject")


@dataclass
class DecisionOutcome:
    status: (
        str  # approved | rejected | already_decided | superseded | expired | not_owner | mismatch
    )
    proposal_id: int | None = None
    execution_id: int | None = None
    message: str = ""
    # Set by handle_decision once the decision is committed: None when there was no card to edit,
    # False when the edit failed (the decision stands either way).
    card_updated: bool | None = None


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
    """Approve or reject. Approval also creates the execution and the urgent job, atomically.

    The verb must be exactly "approve" or "reject". Anything else is refused before it touches
    the database: the tail of this function treats whatever is not a rejection as an approval,
    so "REJECT" must never get that far (D56).
    """
    if user_id != owner_id:
        return DecisionOutcome("not_owner", proposal_id, message="Only the owner can decide.")
    if decision not in DECISIONS:
        return DecisionOutcome(
            "mismatch",
            proposal_id,
            message="A decision is exactly approve or reject; nothing was recorded.",
        )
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

    proposal.status = "approved"  # decision == "approve": the only other verb that gets here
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


def card_state(session: Session, proposal_id: int) -> dict[str, Any] | None:
    """Everything known about one card: status, the owner's decision, and execution state.

    This is the authoritative answer to "did it go through?". The roster is not: an
    approved waiver claim changes the roster only at the league's waiver run.
    """
    proposal = session.get(Proposal, proposal_id)
    if proposal is None:
        return None
    team = session.get(Team, proposal.team_id)
    approval = session.execute(
        select(Approval)
        .where(Approval.proposal_id == proposal.id)
        .order_by(Approval.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    executions = []
    if approval:
        for ex in session.execute(
            select(Execution).where(
                Execution.authorization_kind == "exact_move",
                Execution.authorization_ref == approval.id,
            )
        ).scalars():
            executions.append(
                {
                    "state": ex.state,
                    "mode": ex.mode,
                    "sent_at": ex.sent_at.isoformat() if ex.sent_at else None,
                    "finished_at": ex.finished_at.isoformat() if ex.finished_at else None,
                }
            )
    superseded_by = None
    if proposal.status == "superseded":
        newer = session.execute(
            select(Proposal)
            .where(Proposal.supersedes_id == proposal.id)
            .order_by(Proposal.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        superseded_by = newer.id if newer else None
    return {
        "proposal_id": proposal.id,
        "version": proposal.version,
        "team": team.slug if team else None,
        "kind": proposal.kind,
        "status": proposal.status,
        "headline": (proposal.reasoning or "").split("\n")[0],
        "expires_at": proposal.expires_at.isoformat(),
        "superseded_by": superseded_by,
        "approval": {
            "decision": approval.decision,
            "at": approval.created_at.isoformat() if approval.created_at else None,
            "approver_discord_id": approval.approver_discord_id,
        }
        if approval
        else None,
        "executions": executions,
    }
