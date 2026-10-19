"""Postgres-backed job queue with leases. See DESIGN.md sections 9 and 11.3."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from front_office.db.models import Job

log = logging.getLogger(__name__)

URGENT = 0
NORMAL = 10
BACKGROUND = 20

# Execution-class jobs are never rerun blindly after a lease expires (DESIGN 11.3).
EXECUTION_KINDS = frozenset({"execute", "reconcile"})

# Kickoff-critical jobs run in their own lane so a long model call never holds them up (D53):
# a status check has 90 seconds, a policy check fires at once for a late scratch, and an
# approved swap has the kickoff lock. The free-agent check for a starter ruled out with no one
# behind him, and the start card after a hole's add, race the same lock (D62). None of them
# calls a model.
FAST_KINDS = (
    frozenset({"status_check", "policy_check", "slot_fill_fast", "lineup_start"}) | EXECUTION_KINDS
)

# A job whose lease ran out mostly means its worker died running it, perhaps of it: the retry
# waits for the new worker to settle, and a job that outlives two workers is not tried a third
# time (D60: one job killing each fresh worker for memory kept it in a restart loop).
RECLAIM_BACKOFF = timedelta(minutes=5)
LEASE_EXPIRED = "lease expired"
# News reactions nothing queues again (stored news is deduped): a death they did not cause, such
# as a deploy, must not drop them, so they keep max_attempts tries, with the backoff.
DEATH_TOLERANT_KINDS = frozenset({"scout_triage", "gm_notes"})


def enqueue(
    session: Session,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    idempotency_key: str,
    priority: int = NORMAL,
    run_at: datetime | None = None,
    deadline: datetime | None = None,
    max_attempts: int = 3,
) -> Job | None:
    """Insert a job; return None if the idempotency key already exists."""
    existing = session.execute(select(Job.id).where(Job.idempotency_key == idempotency_key)).first()
    if existing:
        return None
    job = Job(
        kind=kind,
        payload=payload or {},
        idempotency_key=idempotency_key,
        priority=priority,
        run_at=run_at or datetime.now(UTC),
        deadline=deadline,
        max_attempts=max_attempts,
    )
    session.add(job)
    session.flush()
    return job


def claim(
    session: Session,
    worker_id: str,
    lease_seconds: int,
    *,
    kinds: frozenset[str] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> Job | None:
    """Claim the highest-priority runnable job with SKIP LOCKED and a fresh owner token,
    optionally only of `kinds` or not of `exclude` (the worker's two lanes)."""
    token = str(uuid.uuid4())
    now = datetime.now(UTC)
    runnable = select(Job.id).where(Job.status == "queued", Job.run_at <= now)
    if kinds is not None:
        runnable = runnable.where(Job.kind.in_(kinds))
    if exclude:
        runnable = runnable.where(Job.kind.not_in(exclude))
    candidate = (
        runnable.order_by(Job.priority, Job.run_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    stmt = (
        update(Job)
        .where(Job.id == candidate)
        .values(
            status="running",
            owner=worker_id,
            owner_token=token,
            lease_expires_at=now + timedelta(seconds=lease_seconds),
            heartbeat_at=now,
            attempts=Job.attempts + 1,
        )
        .returning(Job)
    )
    row = session.execute(stmt).scalar_one_or_none()
    session.flush()
    return row


def heartbeat(session: Session, job_id: int, owner_token: str, lease_seconds: int) -> bool:
    """Extend the lease only if this worker still owns the job."""
    now = datetime.now(UTC)
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.owner_token == owner_token, Job.status == "running")
        .values(heartbeat_at=now, lease_expires_at=now + timedelta(seconds=lease_seconds))
    )
    session.flush()
    return res.rowcount == 1


def complete(
    session: Session, job_id: int, owner_token: str, result: dict[str, Any] | None = None
) -> bool:
    res = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.owner_token == owner_token, Job.status == "running")
        .values(status="done", finished_at=func.now(), result=result)
    )
    session.flush()
    return res.rowcount == 1


def fail(session: Session, job_id: int, owner_token: str, error: str, retry_in: int | None) -> bool:
    """Mark failed, or requeue after `retry_in` seconds when attempts remain."""
    job = session.get(Job, job_id)
    if not job or job.owner_token != owner_token or job.status != "running":
        return False
    job.last_error = error[:4000]
    if retry_in is not None and job.attempts < job.max_attempts:
        job.status = "queued"
        job.owner = None
        job.owner_token = None
        job.lease_expires_at = None
        job.run_at = datetime.now(UTC) + timedelta(seconds=retry_in)
    else:
        job.status = "failed"
        job.finished_at = datetime.now(UTC)
    session.flush()
    return True


def reclaim_expired(session: Session) -> list[Job]:
    """Reclaim running jobs whose lease expired. Research jobs requeue; execution jobs stall."""
    now = datetime.now(UTC)
    expired = list(
        session.execute(
            select(Job)
            .where(Job.status == "running", Job.lease_expires_at < now)
            .with_for_update(skip_locked=True)
        ).scalars()
    )
    for job in expired:
        note = f"{LEASE_EXPIRED} at {job.lease_expires_at.isoformat()} (owner {job.owner})"
        died_before = job.kind not in DEATH_TOLERANT_KINDS and (job.last_error or "").startswith(
            LEASE_EXPIRED
        )
        if job.kind in EXECUTION_KINDS:
            job.status = "stalled"
            job.last_error = note
        elif job.attempts < job.max_attempts and not died_before:
            job.status = "queued"
            job.owner = None
            job.owner_token = None
            job.lease_expires_at = None
            job.run_at = now + RECLAIM_BACKOFF
            job.last_error = note
        else:
            job.status = "failed"
            job.finished_at = now
            job.last_error = note + (
                "; its worker died twice running it" if died_before else "; attempts exhausted"
            )
        log.warning("reclaimed job %s kind=%s -> %s", job.id, job.kind, job.status)
    session.flush()
    return expired


def occurrence_key(kind: str, scope: str, when: datetime) -> str:
    """Durable scheduler occurrence id so a restarted scheduler never enqueues twice."""
    return f"{kind}:{scope}:{when.astimezone(UTC).strftime('%Y%m%dT%H%M')}"
