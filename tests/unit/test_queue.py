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


def test_a_job_whose_worker_died_waits_and_is_not_tried_a_third_time(db):
    """D60: one job killing each fresh worker for memory kept it in a restart loop."""
    queue.enqueue(db, "lineup_proposal", {}, idempotency_key="oom")
    job = queue.claim(db, "w1", 60)
    job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    queue.reclaim_expired(db)
    job = db.get(Job, job.id)
    assert job.status == "queued" and job.run_at > datetime.now(UTC) + timedelta(minutes=4)
    assert queue.claim(db, "w2", 60) is None, "not straight back into the new worker"
    job.run_at = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    job = queue.claim(db, "w2", 60)
    job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    queue.reclaim_expired(db)
    job = db.get(Job, job.id)
    assert job.status == "failed" and "died twice" in job.last_error


def test_news_reactions_keep_their_tries_through_worker_deaths(db):
    """Stored news is not queued again: a deploy and an unrelated death must not drop it."""
    queue.enqueue(db, "scout_triage", {}, idempotency_key="triage")
    for owner in ("w1", "w2"):
        job = queue.claim(db, owner, 60)
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.flush()
        queue.reclaim_expired(db)
        job = db.get(Job, job.id)
        job.run_at = datetime.now(UTC) - timedelta(seconds=1)
        db.flush()
    assert job.status == "queued", "a third try"


def test_occurrence_key_is_minute_granular():
    t = datetime(2026, 9, 13, 14, 30, 45, tzinfo=UTC)
    assert queue.occurrence_key("league_sync", "x", t) == "league_sync:x:20260913T1430"


def test_lanes_split_kickoff_critical_jobs_from_the_rest(db):
    queue.enqueue(db, "gm_notes", {}, idempotency_key="slow", priority=queue.URGENT)
    queue.enqueue(db, "status_check", {"slug": "a"}, idempotency_key="fast", priority=queue.URGENT)
    queue.enqueue(db, "execute", {}, idempotency_key="exec", priority=queue.URGENT)
    queue.enqueue(db, "policy_check", {}, idempotency_key="policy", priority=queue.URGENT)
    fast = [queue.claim(db, "w", 60, kinds=queue.FAST_KINDS) for _ in range(4)]
    assert [j.kind if j else None for j in fast] == [
        "status_check",
        "execute",
        "policy_check",
        None,
    ]
    slow = queue.claim(db, "w", 60, exclude=queue.FAST_KINDS)
    assert slow.kind == "gm_notes"
    assert queue.claim(db, "w", 60, exclude=queue.FAST_KINDS) is None


def test_one_status_check_waits_per_team(db):
    from front_office.jobs.scheduler import enqueue_status_check

    t0 = datetime(2026, 10, 4, 20, 0, 5, tzinfo=UTC)
    first = enqueue_status_check(db, "a", t0)
    assert first is not None and first.deadline == t0 + timedelta(seconds=90)
    assert enqueue_status_check(db, "a", t0 + timedelta(seconds=30)) is None, "one is waiting"
    assert enqueue_status_check(db, "b", t0 + timedelta(seconds=30)) is not None
    queue.claim(db, "w", 60, kinds=frozenset({"status_check"}))  # a's check starts running
    assert enqueue_status_check(db, "a", t0 + timedelta(seconds=60)) is not None
