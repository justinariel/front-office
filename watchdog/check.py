"""Independent watchdog: a Render cron every two minutes with no dependency on the worker.

Checks: stale heartbeat, unreachable Postgres, urgent jobs past deadline, executions stuck
in `sent`.
Alerts repeat on a backoff until the condition clears, then post a single recovery note.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta

import httpx
import psycopg

HEARTBEAT_MAX_AGE = timedelta(minutes=2)
SENT_MAX_AGE = timedelta(minutes=5)
BACKOFF_BASE = timedelta(minutes=2)
BACKOFF_MAX = timedelta(minutes=60)


def db_url() -> str:
    url = os.environ.get("FO_DATABASE_URL") or os.environ.get("DATABASE_URL") or ""
    return url.replace("postgresql+psycopg://", "postgresql://")


_HOOK: str | None = None
_BOT: tuple[str, int] | None = None


def _vault_value(name: str) -> str | None:
    key = os.environ.get("FO_SECRET_KEY")
    if not key:
        return None
    from cryptography.fernet import Fernet

    with psycopg.connect(db_url(), connect_timeout=10) as conn, conn.cursor() as cur:
        cur.execute("select value_enc from secrets where name = %s", (name,))
        row = cur.fetchone()
    return Fernet(key.encode()).decrypt(row[0].encode()).decode() if row else None


def bot_route() -> tuple[str, int] | None:
    """Bot token (env or vault) and the #ops channel id (settings table)."""
    global _BOT
    if _BOT:
        return _BOT
    try:
        token = os.environ.get("FO_DISCORD_BOT_TOKEN") or _vault_value("discord:bot_token")
        with psycopg.connect(db_url(), connect_timeout=10) as conn, conn.cursor() as cur:
            cur.execute("select value from settings where key = %s", ("discord:channel:ops",))
            row = cur.fetchone()
        cid = int(row[0]["v"]) if row else None
        if token and cid:
            _BOT = (token, cid)
    except Exception as e:  # noqa: BLE001
        print(f"[bot route unavailable] {type(e).__name__}: {e}")
    return _BOT


def webhook_url() -> str | None:
    """Env var if set; otherwise decrypt discord:webhook:ops from the vault with FO_SECRET_KEY."""
    global _HOOK
    if _HOOK:
        return _HOOK
    _HOOK = os.environ.get("FO_DISCORD_WEBHOOK_OPS") or None
    key = os.environ.get("FO_SECRET_KEY")
    if not _HOOK and key:
        try:
            from cryptography.fernet import Fernet

            with psycopg.connect(db_url(), connect_timeout=10) as conn, conn.cursor() as cur:
                cur.execute(
                    "select value_enc from secrets where name = %s", ("discord:webhook:ops",)
                )
                row = cur.fetchone()
            if row:
                _HOOK = Fernet(key.encode()).decrypt(row[0].encode()).decode()
        except Exception as e:  # noqa: BLE001
            print(f"[vault webhook unavailable] {type(e).__name__}: {e}")
    return _HOOK


def post(content: str) -> None:
    route = bot_route()
    if route:
        token, cid = route
        r = httpx.post(
            f"https://discord.com/api/v10/channels/{cid}/messages",
            headers={"Authorization": f"Bot {token}"},
            json={"content": f"**Watchdog**\n{content}"[:2000]},
            timeout=15,
        )
        if r.status_code < 300:
            return
        print(f"[bot post failed {r.status_code}] falling back to webhook")
    hook = webhook_url()
    if not hook:
        print(f"[no route] {content}")
        return
    httpx.post(hook, json={"content": content[:1900], "username": "Watchdog"}, timeout=15)


def find_conditions(conn) -> dict[str, str]:
    now = datetime.now(UTC)
    found: dict[str, str] = {}
    with conn.cursor() as cur:
        cur.execute("select max(last_beat_at) from heartbeats")
        (beat,) = cur.fetchone()
        if beat is None:
            found["heartbeat"] = "no worker heartbeat has ever been recorded"
        elif now - beat > HEARTBEAT_MAX_AGE:
            found["heartbeat"] = f"worker heartbeat is stale: last beat {beat.isoformat()}"

        cur.execute(
            "select id, kind, status, deadline from jobs "
            "where priority = 0 and status in ('queued','running','stalled') "
            "and deadline is not null and deadline < %s order by deadline limit 5",
            (now,),
        )
        rows = cur.fetchall()
        if rows:
            desc = ", ".join(f"#{r[0]} {r[1]} ({r[2]})" for r in rows)
            found["urgent_jobs"] = f"urgent jobs past deadline: {desc}"

        cur.execute("select count(*) from jobs where status = 'stalled'")
        (stalled,) = cur.fetchone()
        if stalled:
            found["stalled"] = (
                f"{stalled} execution job(s) stalled after a lease expired; reconciliation needed"
            )

        cur.execute(
            "select id, sent_at from executions where state = 'sent' and sent_at < %s",
            (now - SENT_MAX_AGE,),
        )
        rows = cur.fetchall()
        if rows:
            found["stuck_sent"] = "executions sent but unverified: " + ", ".join(
                f"#{r[0]}" for r in rows
            )
    return found


def should_post(conn, key: str) -> bool:
    now = datetime.now(UTC)
    with conn.cursor() as cur:
        cur.execute("select last_posted_at, count from watchdog_alerts where key = %s", (key,))
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "insert into watchdog_alerts (key, first_seen_at, last_posted_at, count) "
                "values (%s, %s, %s, 1)",
                (key, now, now),
            )
            return True
        last_posted, count = row
        wait = min(BACKOFF_BASE * (2 ** max(0, count - 1)), BACKOFF_MAX)
        if last_posted is None or now - last_posted >= wait:
            cur.execute(
                "update watchdog_alerts set last_posted_at = %s, count = count + 1 where key = %s",
                (now, key),
            )
            return True
    return False


def clear_resolved(conn, active: set[str]) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("select key from watchdog_alerts")
        known = {r[0] for r in cur.fetchall()}
        resolved = sorted(known - active)
        for key in resolved:
            cur.execute("delete from watchdog_alerts where key = %s", (key,))
    return resolved


def main() -> int:
    url = db_url()
    if not url:
        post("watchdog misconfigured: no database url")
        return 2
    try:
        conn = psycopg.connect(url, connect_timeout=10, autocommit=True)
    except Exception as e:  # noqa: BLE001
        post(f"Postgres unreachable from watchdog: {type(e).__name__}: {e}")
        return 1
    with conn:
        conditions = find_conditions(conn)
        for key, text in conditions.items():
            if should_post(conn, key):
                post(f"watchdog: {text}")
        for key in clear_resolved(conn, set(conditions)):
            post(f"watchdog: {key} recovered")
    print(f"watchdog ok; conditions: {list(conditions) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
