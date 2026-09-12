from datetime import UTC, datetime, timedelta

from front_office.db.models import Job
from front_office.jobs import queue


def test_enqueue_is_idempotent(db):
    a = queue.enqueue(db, "league_sync", {"slug": "x"}, idempotency_key="k1")
    b = queue.enqueue(db, "league_sync", {"slug": "x"}, idempotency_key="k1")
    assert a is not None and b is None


def test_claim_prefers_urgent_then_oldest(db):
    queue.enqueue(db, "league_sync", {}, idempotency_key="n1", priority=queue.NORMAL)
    queue.enqueue(db, "execute", {}, idempotency_key="u1", priority=queue.URGENT)
    queue.enqueue(db, "league_sync", {}, idempotency_key="n2", priority=queue.NORMAL)
    first = queue.claim(db, "w1", 60)
    assert first.kind == "execute" and first.status == "running" and first.owner_token
    second = queue.claim(db, "w1", 60)
    assert second.idempotency_key == "n1"


def test_heartbeat_and_complete_require_owner_token(db):
    queue.enqueue(db, "league_sync", {}, idempotency_key="h1")
    job = queue.claim(db, "w1", 60)
    assert queue.heartbeat(db, job.id, "not-the-token", 60) is False
    assert queue.heartbeat(db, job.id, job.owner_token, 60) is True
    assert queue.complete(db, job.id, "not-the-token") is False
    assert queue.complete(db, job.id, job.owner_token, {"ok": True}) is True
    assert db.get(Job, job.id).status == "done"


def test_fail_requeues_until_attempts_exhausted(db):
    queue.enqueue(db, "league_sync", {}, idempotency_key="f1", max_attempts=2)
    job = queue.claim(db, "w1", 60)
    assert queue.fail(db, job.id, job.owner_token, "boom", retry_in=0)
    assert db.get(Job, job.id).status == "queued"
    job = queue.claim(db, "w1", 60)
    assert queue.fail(db, job.id, job.owner_token, "boom again", retry_in=0)
    assert db.get(Job, job.id).status == "failed"


def test_reclaim_expired_requeues_research_and_stalls_execution(db):
    queue.enqueue(db, "league_sync", {}, idempotency_key="r1")
    queue.enqueue(db, "execute", {}, idempotency_key="e1", priority=queue.URGENT)
    for _ in range(2):
        job = queue.claim(db, "w1", 60)
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    reclaimed = queue.reclaim_expired(db)
    by_kind = {j.kind: j.status for j in reclaimed}
    assert by_kind == {"league_sync": "queued", "execute": "stalled"}
    assert db.get(Job, [j for j in reclaimed if j.kind == "league_sync"][0].id).owner_token is None


def test_occurrence_key_is_minute_granular():
    t = datetime(2026, 9, 13, 14, 30, 45, tzinfo=UTC)
    assert queue.occurrence_key("league_sync", "x", t) == "league_sync:x:20260913T1430"
