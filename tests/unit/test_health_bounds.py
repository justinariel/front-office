"""No lock wait is unbounded, and the watchdog sees a deaf bot and a dropped owner message."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from front_office.db.session import get_engine
from watchdog import check

OWNER = 801687583599230996


def test_engine_bounds_lock_waits_and_dead_sockets(engine):
    with get_engine().connect() as c:
        assert c.execute(text("show lock_timeout")).scalar() == "1min"
        assert c.execute(text("show tcp_keepalives_idle")).scalar() == "30"  # server side too
        params = c.connection.dbapi_connection.info.get_parameters()
    assert params["connect_timeout"] == "10" and params["keepalives_idle"] == "30"
    assert params["tcp_user_timeout"] == "60000"


def test_advisory_lock_wait_errors_instead_of_hanging(engine):
    """The D53 create_or_supersede lock: a waiter gets LockNotAvailable, not a hung thread."""
    holder = get_engine().connect()
    holder.execute(text("select pg_advisory_xact_lock(4242, hashtext('add_drop'))"))
    result: dict = {}

    def waiter():
        with get_engine().connect() as c:
            c.execute(text("set lock_timeout = '300ms'"))  # the 60s default, shortened for CI
            t0 = time.monotonic()
            try:
                c.execute(text("select pg_advisory_xact_lock(4242, hashtext('add_drop'))"))
            except OperationalError as e:
                result["error"], result["after"] = type(e.orig).__name__, time.monotonic() - t0

    t = threading.Thread(target=waiter)
    t.start()
    t.join(5)
    holder.rollback()
    holder.close()
    assert not t.is_alive() and result["error"] == "LockNotAvailable"


def _snowflake(at: datetime) -> str:
    return str((int(at.timestamp() * 1000) - check.DISCORD_EPOCH_MS) << 22)


def _msg(at, author=OWNER, mine=(), content="Why not just drop him?"):
    return {
        "id": _snowflake(at),
        "author": {"id": str(author)},
        "content": content,
        "reactions": [{"emoji": {"name": e}, "me": True, "count": 1} for e in mine],
    }


def test_unanswered_owner_messages():
    now = datetime.now(UTC)
    m = timedelta(minutes=1)
    since = now - 30 * m
    history = [
        _msg(now - 1 * m),  # too new to judge
        _msg(now - 4 * m),  # never received: no SEEN mark after 3 minutes
        _msg(now - 5 * m, mine=[check.SEEN]),  # received, still inside the bot's deadline
        _msg(now - 13 * m, mine=[check.SEEN]),  # received, never finished
        _msg(now - 20 * m, mine=[check.SEEN, check.ANSWERED]),
        _msg(now - 20 * m, mine=[check.SEEN, check.FAILED]),
        _msg(now - 20 * m, author=42),  # the bot's own post
        _msg(now - 6 * m, content=""),  # a sticker: never reaches the GM, owed nothing
        _msg(now - 40 * m),  # before marking began: answered or not, it carries no marks
    ]
    out = check.unanswered(history, OWNER, now, since)
    assert [o["_seen"] for o in out] == [False, True]
    flagged = frozenset({history[1]["id"]})
    assert [o["_flagged"] for o in check.unanswered(history, OWNER, now, since, flagged)] == [
        True,
        False,
    ]


def test_watchdog_reports_a_deaf_gateway(engine, monkeypatch):
    from front_office.db.session import session_scope, set_setting

    old = (datetime.now(UTC) - timedelta(minutes=9)).isoformat()
    with session_scope() as s:
        set_setting(s, "discord:gateway_ok_at", old)
    monkeypatch.setattr(check, "check_unanswered", lambda cur, now: [])
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            found = check.find_conditions(conn)
    finally:
        with session_scope() as s:
            s.execute(text("delete from settings where key = 'discord:gateway_ok_at'"))
    assert "gateway" in found and old in found["gateway"]


def test_fresh_gateway_is_quiet(engine, monkeypatch):
    from front_office.db.session import session_scope, set_setting

    with session_scope() as s:
        set_setting(s, "discord:gateway_ok_at", datetime.now(UTC).isoformat())
    monkeypatch.setattr(check, "check_unanswered", lambda cur, now: [])
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            found = check.find_conditions(conn)
    finally:
        with session_scope() as s:
            s.execute(text("delete from settings where key = 'discord:gateway_ok_at'"))
    assert "gateway" not in found


class FakeDiscord:
    """Channel histories, active threads, and what the watchdog posted."""

    def __init__(self, histories, threads=(), post_status=(200,), history_status=200):
        from types import SimpleNamespace

        self.ns = SimpleNamespace
        self.histories, self.threads = histories, list(threads)
        self.post_status, self.history_status = list(post_status), history_status
        self.posts, self.puts = [], []

    def get(self, url, **kw):
        if "/threads/active" in url:
            return self.ns(status_code=200, json=lambda: {"threads": self.threads})
        cid = url.split("/channels/")[1].split("/")[0]
        status = self.history_status
        return self.ns(status_code=status, json=lambda: self.histories.get(cid, []))

    def post(self, url, **kw):
        status = self.post_status.pop(0) if len(self.post_status) > 1 else self.post_status[0]
        self.posts.append((url, kw["json"], status))
        return self.ns(status_code=status)

    def put(self, url, **kw):
        self.puts.append(url)
        return self.ns(status_code=403)  # reactions refused: dedupe must not depend on them


def _watch(engine, monkeypatch, fake, *, marks_since, guild=None):
    from front_office.db.session import session_scope, set_setting

    ops = []
    monkeypatch.setattr(
        check, "httpx", fake.ns(get=fake.get, post=fake.post, put=fake.put, HTTPError=Exception)
    )
    monkeypatch.setattr(check, "bot_route", lambda: ("tok", 1))
    monkeypatch.setattr(check, "post", lambda text: ops.append(text))
    monkeypatch.setattr(check.time, "sleep", lambda s: None)
    monkeypatch.delenv("FO_DISCORD_OWNER_ID", raising=False)
    with session_scope() as s:
        set_setting(s, "discord:channel:team-locker-room-guy", 555)
        set_setting(s, "discord:owner_id", OWNER)  # written by the worker, no env var needed
        if marks_since:
            set_setting(s, "discord:marks_since", marks_since.isoformat())
        if guild:
            set_setting(s, "discord:guild_id", guild)
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")

    def run(now):
        with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
            return check.check_unanswered(cur, now)

    return run, ops


def _cleanup():
    from front_office.db.session import session_scope

    with session_scope() as s:
        s.execute(
            text(
                "delete from settings where key like 'discord:%' "
                "or key = 'watchdog:flagged_messages'"
            )
        )


def test_watchdog_tells_the_owner_in_place_once(engine, monkeypatch):
    now = datetime.now(UTC)
    dropped = _msg(now - timedelta(minutes=5))  # never received (no SEEN) at 06:52
    fake = FakeDiscord({"555": [dropped]})
    run, ops = _watch(engine, monkeypatch, fake, marks_since=now - timedelta(hours=1))
    try:
        assert run(now) == [] and run(now) == []
    finally:
        _cleanup()
    assert len(fake.posts) == 1, "told once, though the flag reaction was refused"
    body = fake.posts[0][1]
    assert body["message_reference"]["message_id"] == dropped["id"]
    assert body["enforce_nonce"] and body["nonce"]
    assert len(ops) == 1 and "#team-locker-room-guy" in ops[0] and "never received" in ops[0]


def test_a_failed_in_place_reply_is_retried_not_marked_told(engine, monkeypatch):
    now = datetime.now(UTC)
    fake = FakeDiscord({"555": [_msg(now - timedelta(minutes=5))]}, post_status=(503, 200))
    run, ops = _watch(engine, monkeypatch, fake, marks_since=now - timedelta(hours=1))
    try:
        run(now)
        assert ops == [], "nothing recorded as told while the reply failed"
        run(now)
    finally:
        _cleanup()
    assert [p[2] for p in fake.posts] == [503, 200] and len(ops) == 1


def test_history_errors_are_unknown_or_a_condition_never_a_drop(engine, monkeypatch):
    now = datetime.now(UTC)
    since = now - timedelta(hours=1)
    try:
        flaky = FakeDiscord({"555": [_msg(now - timedelta(minutes=5))]}, history_status=503)
        run, ops = _watch(engine, monkeypatch, flaky, marks_since=since)
        assert run(now) == [] and not ops and not flaky.posts  # unknown this run: no change
        denied = FakeDiscord({}, history_status=403)
        run, ops = _watch(engine, monkeypatch, denied, marks_since=since)
        assert run(now) == ["#team-locker-room-guy (403)"]
    finally:
        _cleanup()


def test_owner_messages_in_threads_under_gm_channels_are_checked(engine, monkeypatch):
    now = datetime.now(UTC)
    asked = _msg(now - timedelta(minutes=5))
    thread = {
        "id": "777",
        "parent_id": "555",
        "name": "Roster move",
        "last_message_id": asked["id"],
    }
    stale = {
        "id": "778",
        "parent_id": "555",
        "name": "old",
        "last_message_id": _snowflake(now - timedelta(hours=3)),
    }
    other = {"id": "779", "parent_id": "999", "name": "elsewhere", "last_message_id": asked["id"]}
    fake = FakeDiscord({"777": [asked], "779": [asked]}, threads=[thread, stale, other])
    run, ops = _watch(engine, monkeypatch, fake, marks_since=now - timedelta(hours=1), guild=1)
    try:
        run(now)
    finally:
        _cleanup()
    assert [p[0].split("/channels/")[1].split("/")[0] for p in fake.posts] == ["777"]
    assert len(ops) == 1 and "thread Roster move" in ops[0]


def test_unanswered_check_waits_for_the_worker_to_start_marking(engine, monkeypatch):
    """Before this deploy no message carries marks; none may read as unanswered."""
    now = datetime.now(UTC)
    fake = FakeDiscord({"555": [_msg(now - timedelta(minutes=10))]})
    reads = []
    original = fake.get
    fake.get = lambda url, **kw: reads.append(url) or original(url, **kw)
    run, ops = _watch(engine, monkeypatch, fake, marks_since=None)
    try:
        assert run(now) == []
    finally:
        _cleanup()
    assert reads == [] and fake.posts == [] and ops == []


def test_gateway_lifecycle_lines_reach_the_logs():
    import logging

    from front_office.redaction import configure_logging

    configure_logging()
    assert logging.getLogger("discord.gateway").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("discord.http").getEffectiveLevel() == logging.ERROR


def _failed_jobs(rows, start=0):
    from front_office.db.models import Job
    from front_office.db.session import session_scope

    now = datetime.now(UTC)
    with session_scope() as s:
        for i, (kind, err, minutes_ago) in enumerate(rows, start):
            s.add(
                Job(
                    kind=kind,
                    payload={},
                    idempotency_key=f"failing-{i}",
                    status="failed",
                    last_error=err + "\nTraceback (most recent call last): ...",
                    finished_at=now - timedelta(minutes=minutes_ago),
                )
            )


def _run_watchdog(monkeypatch, delivered=True) -> list[str]:
    posts: list[str] = []
    monkeypatch.setattr(check, "post", lambda p: posts.append(p) or delivered)
    monkeypatch.setattr(check, "check_unanswered", lambda cur, now: [])
    monkeypatch.setenv("FO_DISCORD_OWNER_ID", "7")
    assert check.main() == 0
    return posts


@pytest.fixture
def watch(engine):
    from front_office.db.session import session_scope

    def clean():
        with session_scope() as s:
            s.execute(text("delete from jobs where idempotency_key like 'failing-%'"))
            s.execute(text("delete from watchdog_alerts"))

    clean()
    yield
    clean()


def _failing(posts):
    return [p for p in posts if "background jobs failed" in p]


def test_jobs_that_keep_failing_tag_the_owner(watch, monkeypatch):
    """2026-10-12: every job failed for three days and the watchdog was quiet."""
    err = "ConnectTimeout: timed out reaching fantasy.espn.com key_AbCdEfGhIjKlMnOp"
    _failed_jobs([(k, err, 10 * i) for i, k in enumerate(["briefing", "gm_notes", "gm_notes"])])
    failing = _failing(_run_watchdog(monkeypatch))
    assert len(failing) == 1 and failing[0].startswith("<@7> watchdog: 3 background jobs")
    assert "gm_notes x2" in failing[0] and "ConnectTimeout" in failing[0]
    assert "Traceback" not in failing[0] and "AbCdEfGh" not in failing[0]


def test_failing_jobs_leave_out_provider_refusals_and_kickoff_jobs(watch, monkeypatch):
    """A refusing provider is the worker's alert, with the fix (D57): counting the jobs it fails
    would say it twice and keep saying it for hours after the fix. The kickoff lane's jobs have
    rules of their own."""
    dead = "ModelHTTPError: status_code: 401, model_name: claude-sonnet-5-5, body: {}"
    broke = (
        "ModelHTTPError: status_code: 400, model_name: claude-sonnet-5-5, body: {'type': "
        "'error', 'error': {'type': 'invalid_request_error', 'message': 'Your credit balance "
        "is too low to access the Anthropic API.'}}"
    )
    _failed_jobs(
        [("briefing", dead, 1), ("gm_notes", broke, 2)]
        + [("status_check", "x", 3), ("status_check", "x", 4), ("roster_scan", "boom", 5)]
    )
    posts = _run_watchdog(monkeypatch)
    assert not [p for p in posts if "jobs failed" in p or "checks failed" in p]


def test_a_failing_job_that_runs_hourly_does_not_flap(watch):
    now = datetime.now(UTC)
    old = [("news_ingest", now - timedelta(minutes=m), "boom") for m in (70, 130, 190)]
    assert check.failing_jobs(old, now) is None, "a burst that stopped is not a new alert"
    assert check.failing_jobs(old, now, ongoing=True), "an open one stays across an hour's gap"
    stale = [("news_ingest", now - timedelta(minutes=m), "boom") for m in (190, 250, 310)]
    assert check.failing_jobs(stale, now, ongoing=True) is None, "three hours quiet: recovered"
    fresh = [("roster_scan", now - timedelta(minutes=m), "boom") for m in (5, 80, 90)]
    assert check.failing_jobs(fresh, now).startswith("3 background jobs")
    overloaded = "ModelHTTPError: status_code: 529, model_name: claude-sonnet-5-5, body: {}"
    assert check.failing_jobs([("gm_notes", now, overloaded)] * 3, now), "transient errors count"


def test_kickoff_checks_that_fail_tag_the_owner(watch, monkeypatch):
    _failed_jobs([("status_check", "ReadTimeout: espn", m) for m in range(5)])
    with_policy = [("policy_check", "KeyError: 'lineupSlotId'", 30)]
    _failed_jobs(with_policy, start=5)
    posts = _run_watchdog(monkeypatch)
    status = [p for p in posts if "kickoff status checks failed" in p]
    policy = [p for p in posts if "T-20 policy check" in p]
    assert status and status[0].startswith("<@7> watchdog: 5 kickoff status checks")
    assert policy and "lineupSlotId" in policy[0] and policy[0].startswith("<@7> ")


def test_refusals_the_watchdog_leaves_out_are_the_ones_the_worker_alerts_on():
    from pydantic_ai.exceptions import ModelHTTPError

    from front_office.agents import provider_health as ph

    assert set(check.REFUSAL_WORDS) == set(ph.BILLING_WORDS + ph.LIMIT_WORDS + ph._DISABLED)
    for status, message in [
        (401, "invalid x-api-key"),
        (403, "not allowed"),
        (404, "model: x"),
        (400, "Your credit balance is too low"),
        (400, "You have reached your specified API usage limits."),
        (400, "This organization has been disabled."),
        (400, "Web search is disabled for this organization"),
        (400, "thinking.type: must be one of enabled, disabled, adaptive"),
        (429, "slow down"),
        (529, "Overloaded"),
    ]:
        e = ModelHTTPError(status, "claude-sonnet-5-5", body={"error": {"message": message}})
        line = f"{type(e).__name__}: {e}"
        assert bool(check.PROVIDER_REFUSAL.search(line)) == ph.classify(e).blocking, message


def test_an_alert_that_did_not_get_through_is_sent_again_with_its_tag(watch, monkeypatch):
    _failed_jobs([("briefing", "boom", m) for m in range(3)])
    assert _failing(_run_watchdog(monkeypatch, delivered=False))
    again = _failing(_run_watchdog(monkeypatch))
    assert again and again[0].startswith("<@7> watchdog: 3 background jobs")


def test_the_owner_is_tagged_when_an_alert_starts_then_less_and_less():
    hours = [h / 60 for h in range(0, 60 * 50, 2)]
    tags = [
        h
        for prev, h in pairwise(hours)
        if check.tags_passed(timedelta(hours=h)) > check.tags_passed(timedelta(hours=prev))
    ]
    assert [round(h) for h in tags] == [1, 2, 4, 8, 20, 32, 44]
    assert check.tags_passed(timedelta(0)) == 1
