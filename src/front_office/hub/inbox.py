"""The hub_requests queue: claim a row, finish it, fail the ones a dead worker left behind.

Same shape as the job queue (queue.py): one SKIP LOCKED claim, a lease, terminal states. A claimed
row is never run twice: it leaves `pending` when taken, and a row left in `working` by a worker
that died is failed, not rerun, because a decision must never be applied on a guess (D56).

The lease says the worker is alive, not how long a request may take: `claimed_at` is when the row
was taken and then when its worker last renewed it, and the worker renews it every minute while it
runs the request (process.keep_lease). A row that has gone `LEASE_SECONDS` without a renewal is
one whose worker died or was restarted.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.orm import Session

from front_office.db.models import HubMessage, HubRequest

log = logging.getLogger(__name__)

# Renewals, not duration: a row in `working` that nobody has renewed for this long belongs to a
# worker that died. The worker renews every process.LEASE_RENEW_SECONDS while it runs the request.
LEASE_SECONDS = 10 * 60
MESSAGE_MAX = 300  # hub_requests.message

STUCK_DECISION = (
    "The worker stopped before it reported back, so this request was failed rather than run "
    "again. Check whether the card is still open before deciding again."
)
STUCK_CHAT = "The worker stopped before the GM answered. Ask again."


@dataclass(frozen=True)
class Request:
    """A claimed row, copied out of the session so processing needs no database handle."""

    id: int
    nonce: uuid.UUID
    kind: str
    proposal_id: int | None
    version: int | None
    decision: str | None
    team_slug: str | None
    body: str | None
    requested_ms: int
    signature: str
    created_at: datetime  # when the hub's function filed it: the database's clock, not the hub's
    claimed_at: datetime  # when the worker took it: the database's clock again

    @property
    def filed_ms(self) -> int:
        return _epoch_ms(self.created_at)

    @property
    def waited_ms(self) -> int:
        """How long it sat in the queue. Both ends are the database's clock, so the answer does
        not depend on the worker's clock or the hub's, nor on how long the worker was busy."""
        return _epoch_ms(self.claimed_at) - _epoch_ms(self.created_at)

    @classmethod
    def from_row(cls, row: HubRequest) -> Request:
        if row.claimed_at is None:
            raise ValueError("a request is copied out only once it has been claimed")
        return cls(
            id=row.id,
            nonce=row.nonce,
            kind=row.kind,
            proposal_id=row.proposal_id,
            version=row.version,
            decision=row.decision,
            team_slug=row.team_slug,
            body=row.body,
            requested_ms=row.requested_ms,
            signature=row.signature,
            created_at=row.created_at,
            claimed_at=row.claimed_at,
        )


def _epoch_ms(moment: datetime) -> int:
    return round(moment.timestamp() * 1000)


@dataclass(frozen=True)
class Result:
    """How a request ended. `reply` is the GM's answer, stored for the hub as a `gm` message."""

    status: str  # done | failed
    outcome: str
    message: str
    reply: str | None = None


def refuse(outcome: str, message: str) -> Result:
    return Result("failed", outcome, message)


def claim_next(session: Session, kind: str) -> Request | None:
    """Take the oldest pending request of this kind, or None. SKIP LOCKED: two workers (a deploy
    overlaps the old and the new one) never take the same row."""
    candidate = (
        select(HubRequest.id)
        .where(HubRequest.status == "pending", HubRequest.kind == kind)
        .order_by(HubRequest.created_at, HubRequest.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    row = session.execute(
        update(HubRequest)
        .where(HubRequest.id == candidate)
        .values(status="working", claimed_at=func.now())
        .returning(HubRequest)
    ).scalar_one_or_none()
    session.flush()
    return Request.from_row(row) if row is not None else None


def finish(session: Session, request_id: int, result: Result) -> bool:
    """Record the outcome (and the GM's reply) if the request is still ours. False when it is
    not `working` any more, e.g. it was failed as stuck: the result is then discarded."""
    res = session.execute(
        update(HubRequest)
        .where(HubRequest.id == request_id, HubRequest.status == "working")
        .values(
            status=result.status,
            outcome=result.outcome,
            message=result.message[:MESSAGE_MAX],
            finished_at=func.now(),
        )
    )
    if res.rowcount != 1:
        return False
    if result.reply:
        session.add(HubMessage(request_id=request_id, role="gm", body=result.reply))
    session.flush()
    return True


def renew(session: Session, request_id: int) -> bool:
    """Restart the lease of a request still being worked on; False when the row is no longer
    `working` (it finished, or the sweep failed it). The worker calls this every minute while it
    runs the request, and again when a chat turn that had to wait for its conversation begins."""
    res = session.execute(
        update(HubRequest)
        .where(HubRequest.id == request_id, HubRequest.status == "working")
        .values(claimed_at=func.now())
    )
    session.flush()
    return res.rowcount == 1


def reclaim_stuck(session: Session, lease_seconds: float = LEASE_SECONDS) -> list[tuple[int, str]]:
    """Fail requests whose lease ran out: `working`, and neither taken nor renewed for
    `lease_seconds`. A worker that is alive keeps renewing the row it runs, so these are the ones
    a dead or restarted worker left (or a turn that hung past process.RENEW_CAP_SECONDS).
    Returns (id, kind) of each."""
    taken = func.coalesce(HubRequest.claimed_at, HubRequest.created_at)
    rows = session.execute(
        update(HubRequest)
        .where(
            HubRequest.status == "working",
            taken < func.now() - timedelta(seconds=lease_seconds),
        )
        .values(
            status="failed",
            outcome="error",
            message=case((HubRequest.kind == "decision", STUCK_DECISION), else_=STUCK_CHAT),
            finished_at=func.now(),
        )
        .returning(HubRequest.id, HubRequest.kind)
    ).all()
    session.flush()
    for request_id, kind in rows:
        log.warning("hub request %s (%s) was stuck in working; failed it", request_id, kind)
    return [(r.id, r.kind) for r in rows]
