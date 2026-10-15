"""!health: what works, what fails and why, in one message from any channel (D57)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from front_office.db.models import Heartbeat, Job
from front_office.db.session import set_setting
from front_office.execution.commands import health


def test_health_names_a_dead_key_a_stuck_job_and_what_failed(db):
    now = datetime.now(UTC)
    db.add(Heartbeat(worker_id="w", last_beat_at=now - timedelta(seconds=20)))
    set_setting(db, "discord:gateway_ok_at", (now - timedelta(seconds=25)).isoformat())
    set_setting(
        db,
        "provider_fault:anthropic",
        {
            "kind": "auth",
            "status": 401,
            "message": "invalid x-api-key",
            "since": (now - timedelta(days=3)).isoformat(),
            "alerted_at": now.isoformat(),
        },
    )
    db.add(Job(kind="roster_scan", payload={}, idempotency_key="h1", status="running"))
    db.add(Job(kind="briefing", payload={}, idempotency_key="h2", status="queued"))
    for i in range(3):
        db.add(
            Job(
                kind="gm_notes",
                payload={},
                idempotency_key=f"h3-{i}",
                status="failed",
                last_error="ModelHTTPError: status_code: 401\nTraceback ...",
                finished_at=now - timedelta(hours=1),
            )
        )
    db.flush()
    out = health(db)
    assert len(out) <= 1900
    assert "heartbeat 20s ago" in out and "gateway 25s ago" in out
    assert "Anthropic: DOWN since" in out and "rejected our API key" in out
    assert "invalid x-api-key" in out and "OpenAI: ok" in out
    assert "roster_scan (general" in out and "briefing x1" in out
    assert "Failed for good, last 24h: 3. gm_notes x3 (ModelHTTPError: status_code: 401)" in out
    assert "Traceback" not in out


def test_health_shows_one_missing_model_as_that_model_not_the_provider(db):
    set_setting(
        db,
        "provider_fault:openai",
        {
            "kind": "model",
            "status": 404,
            "message": "no such model",
            "model": "gpt-6.2-sol",
            "since": datetime.now(UTC).isoformat(),
        },
    )
    db.flush()
    out = health(db)
    assert "OpenAI: gpt-6.2-sol unavailable since" in out and "OpenAI: DOWN" not in out
