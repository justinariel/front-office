"""No lock wait is unbounded, and the watchdog sees a deaf bot and a dropped owner message."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta

import psycopg
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from front_office.db.session import get_engine
from watchdog import check

OWNER = 801687583599230996


def test_engine_bounds_lock_waits_and_dead_sockets(engine):
    with get_engine().connect() as c:
        assert c.execute(text("show lock_timeout")).scalar() == "1min"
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
    monkeypatch.setattr(check, "check_unanswered", lambda cur, now: None)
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
    monkeypatch.setattr(check, "check_unanswered", lambda cur, now: None)
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            found = check.find_conditions(conn)
    finally:
        with session_scope() as s:
            s.execute(text("delete from settings where key = 'discord:gateway_ok_at'"))
    assert "gateway" not in found


def test_watchdog_tells_the_owner_in_place_once(engine, monkeypatch):
    from types import SimpleNamespace

    from front_office.db.session import session_scope, set_setting

    now = datetime.now(UTC)
    dropped = _msg(now - timedelta(minutes=5))  # never received (no SEEN) at 06:52
    history = {"555": [dropped]}
    calls = []

    def get(url, **kw):
        cid = url.split("/channels/")[1].split("/")[0]
        return SimpleNamespace(status_code=200, json=lambda: history[cid])

    def post(url, **kw):
        calls.append(("post", url, kw["json"]))
        return SimpleNamespace(status_code=200)

    def put(url, **kw):
        calls.append(("put", url))  # the reaction fails (missing permission): no FLAG mark
        return SimpleNamespace(status_code=403)

    monkeypatch.setattr(check, "httpx", SimpleNamespace(get=get, post=post, put=put))
    monkeypatch.setattr(check, "bot_route", lambda: ("tok", 1))
    monkeypatch.delenv("FO_DISCORD_OWNER_ID", raising=False)
    with session_scope() as s:
        set_setting(s, "discord:channel:team-locker-room-guy", 555)
        set_setting(s, "discord:owner_id", OWNER)  # written by the worker, no env var needed
        set_setting(s, "discord:marks_since", (now - timedelta(hours=1)).isoformat())
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")
    try:
        with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
            first = check.check_unanswered(cur, now)
            second = check.check_unanswered(cur, now)
    finally:
        with session_scope() as s:
            s.execute(
                text(
                    "delete from settings where key like 'discord:%' "
                    "or key = 'watchdog:flagged_messages'"
                )
            )
    posts = [c for c in calls if c[0] == "post"]
    assert len(posts) == 1 and posts[0][2]["message_reference"]["message_id"] == dropped["id"]
    assert "team-locker-room-guy" in first and "never received" in first
    assert second == first  # still reported to #ops until answered; owner told only once


def test_unanswered_check_waits_for_the_worker_to_start_marking(engine, monkeypatch):
    """Before this deploy no message carries marks; none may read as unanswered."""
    from types import SimpleNamespace

    monkeypatch.setattr(check, "bot_route", lambda: ("tok", 1))
    monkeypatch.setattr(
        check, "httpx", SimpleNamespace(get=lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    )
    url = str(engine.url.render_as_string(hide_password=False)).replace("+psycopg", "")
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        assert check.check_unanswered(cur, datetime.now(UTC)) is None


def test_gateway_lifecycle_lines_reach_the_logs():
    import logging

    from front_office.redaction import configure_logging

    configure_logging()
    assert logging.getLogger("discord.gateway").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("discord.http").getEffectiveLevel() == logging.ERROR
