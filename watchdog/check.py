"""Independent watchdog: a Render cron every two minutes with no dependency on the worker.

Checks: stale heartbeat, Discord gateway gone deaf, GM channel history unreadable, unreachable
Postgres, urgent jobs past deadline, executions stuck in `sent`. Owner messages the GM never
answered are reported once each, in place and in #ops, as events rather than conditions.
Alerts repeat on a backoff until the condition clears, then post a single recovery note.
"""

from __future__ import annotations

import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta

import httpx
import psycopg
from psycopg.types.json import Jsonb

HEARTBEAT_MAX_AGE = timedelta(minutes=2)
SENT_MAX_AGE = timedelta(minutes=5)
BACKOFF_BASE = timedelta(minutes=2)
BACKOFF_MAX = timedelta(minutes=60)
GATEWAY_MAX_AGE = timedelta(minutes=5)
# Background jobs that keep failing (D57): a dead model key failed every job for three days and
# nobody was told. Three final failures in six hours is a pattern, not a blip.
FAILED_WINDOW = timedelta(hours=6)
FAILED_THRESHOLD = 3
# Conditions the owner must hear about on the phone: tag the owner. The rest stay in #ops.
TAG_OWNER = frozenset({"heartbeat", "gateway", "failing_jobs", "gm_history", "stuck_sent"})
# The worker marks each owner message: SEEN on receipt, then ANSWERED or FAILED once something
# visible was posted (chat/discord_bot.py). FLAG is ours: the owner was already told.
SEEN, ANSWERED, FAILED, FLAG = (
    "\N{EYES}",
    "\N{WHITE HEAVY CHECK MARK}",
    "\N{CROSS MARK}",
    "\N{HEAVY EXCLAMATION MARK SYMBOL}",
)
NOT_SEEN_AFTER = timedelta(minutes=3)  # never received: gateway, event loop, or process
NOT_DONE_AFTER = timedelta(minutes=12)  # received, but no answer or error by the bot deadline
UNANSWERED_WINDOW = timedelta(hours=1)  # older drops age out of the #ops alert
FLAGGED_KEY = "watchdog:flagged_messages"  # owner already told; kept in Postgres, not a reaction
DISCORD_EPOCH_MS = 1420070400000
API = "https://discord.com/api/v10"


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


def snowflake_time(snowflake: int | str) -> datetime:
    return datetime.fromtimestamp(((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000, UTC)


def unanswered(
    messages: list[dict],
    owner_id: int,
    now: datetime,
    since: datetime,
    flagged: frozenset[str] = frozenset(),
) -> list[dict]:
    """Owner messages with no answer or visible error from the GM, past the point it should exist.

    `messages` is Discord's channel history JSON as the bot sees it (`reactions[].me` is the bot).
    Only messages after `since`, when the worker began marking them, are judged; one with no
    text and no attachment never reaches the GM, so it is not owed an answer.
    """
    out = []
    for m in messages:
        if int(m["author"]["id"]) != owner_id:
            continue
        if not (m.get("content") or "").strip() and not m.get("attachments"):
            continue
        sent = snowflake_time(m["id"])
        if sent < since:
            continue
        mine = {r["emoji"]["name"] for r in m.get("reactions") or [] if r.get("me")}
        if mine & {ANSWERED, FAILED}:
            continue
        age = now - sent
        due = NOT_DONE_AFTER if SEEN in mine else NOT_SEEN_AFTER
        if due <= age <= UNANSWERED_WINDOW:
            done = FLAG in mine or str(m["id"]) in flagged
            out.append({**m, "_seen": SEEN in mine, "_flagged": done})
    return out


def _setting(cur, key: str):
    cur.execute("select value from settings where key = %s", (key,))
    row = cur.fetchone()
    return row[0].get("v") if row else None


def _remember_flagged(cur, ids: list[str]) -> None:
    kept = (list(_setting(cur, FLAGGED_KEY) or []) + ids)[-200:]
    cur.execute(
        "insert into settings (key, value) values (%s, %s) "
        "on conflict (key) do update set value = excluded.value, updated_at = now()",
        (FLAGGED_KEY, Jsonb({"v": kept})),
    )


def owner_chat_channels(cur) -> dict[str, int]:
    cur.execute(
        "select key, value from settings "
        "where key = 'discord:channel:front-office' or key like 'discord:channel:team-%%'"
    )
    return {k.split(":", 2)[2]: int(v["v"]) for k, v in cur.fetchall()}


def _discord_get(url: str, headers: dict) -> httpx.Response | None:
    """GET with a short retry for 429, 5xx and transport errors. None means unknown this run;
    a 401/403/404 comes back as is, since retrying cannot fix it."""
    for _ in range(3):
        try:
            r = httpx.get(url, headers=headers, timeout=15)
        except httpx.HTTPError as e:
            print(f"[discord read failed] {type(e).__name__}: {e}")
            time.sleep(1)
            continue
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1))
            except Exception:  # noqa: BLE001
                wait = 1.0
            time.sleep(min(wait, 5))
            continue
        if r.status_code >= 500:
            time.sleep(1)
            continue
        return r
    return None


def _chat_places(cur, headers: dict, now: datetime) -> list[tuple[str, int]]:
    """GM channels plus their active threads with recent posts (cards' threads, chat threads)."""
    channels = owner_chat_channels(cur)
    places = [(f"#{name}", cid) for name, cid in channels.items()]
    guild = _setting(cur, "discord:guild_id")
    if not guild:
        return places
    r = _discord_get(f"{API}/guilds/{guild}/threads/active", headers)
    if r is None or r.status_code >= 300:
        return places
    by_id = {cid: name for name, cid in channels.items()}
    for t in r.json().get("threads", []):
        parent = int(t.get("parent_id") or 0)
        last = t.get("last_message_id")
        if parent in by_id and last and now - snowflake_time(last) <= UNANSWERED_WINDOW:
            places.append((f"#{by_id[parent]} thread {t.get('name', '')}"[:80], int(t["id"])))
    return places


def check_unanswered(cur, now: datetime) -> list[str]:
    """Tell the owner, in place and once, about any message the GM dropped, and note each in
    #ops once. A drop is an event, not a standing condition. Returns the GM channels the bot
    cannot read (401/403/404), which is.
    """
    owner = os.environ.get("FO_DISCORD_OWNER_ID") or _setting(cur, "discord:owner_id")
    since = _setting(cur, "discord:marks_since")
    route = bot_route()
    if not owner or not since or not route:
        print("[unanswered check skipped: no owner id, marking start, or bot route yet]")
        return []
    token, _ = route
    headers = {"Authorization": f"Bot {token}"}
    flagged = frozenset(str(i) for i in _setting(cur, FLAGGED_KEY) or [])
    unreadable = []
    for where, cid in _chat_places(cur, headers, now):
        r = _discord_get(f"{API}/channels/{cid}/messages?limit=25", headers)
        if r is None:
            continue  # unknown this run; the next run looks again
        if r.status_code >= 300:
            unreadable.append(f"{where} ({r.status_code})")
            continue
        found = unanswered(r.json(), int(owner), now, datetime.fromisoformat(since), flagged)
        for m in found:
            if m["_flagged"]:
                continue
            when = snowflake_time(m["id"]).strftime("%H:%M UTC")
            why = "received, never finished" if m["_seen"] else "never received"
            try:
                reply = httpx.post(
                    f"{API}/channels/{cid}/messages",
                    headers=headers,
                    json={
                        "content": "**Watchdog**\nThe GM did not answer this (worker or Discord "
                        "connection problem; details in #ops). Ask again once it recovers.",
                        "message_reference": {"message_id": m["id"], "fail_if_not_exists": False},
                        "allowed_mentions": {"parse": []},
                        # Discord returns the first message instead of a second one when a
                        # retry follows a timeout that did land.
                        "nonce": str(m["id"])[-25:],
                        "enforce_nonce": True,
                    },
                    timeout=15,
                )
                status = reply.status_code
            except httpx.HTTPError as e:
                print(f"[in-place reply failed] {type(e).__name__}: {e}")
                continue  # not told yet; retried next run
            if status >= 300 and status not in (403, 404):
                print(f"[in-place reply failed {status}]")
                continue  # 429/5xx: retried next run
            _remember_flagged(cur, [str(m["id"])])
            told = "owner told in place" if status < 300 else f"could not reply in place ({status})"
            post(f"watchdog: the GM did not answer the owner in {where} at {when} ({why}); {told}")
            try:
                httpx.put(
                    f"{API}/channels/{cid}/messages/{m['id']}/reactions/{FLAG}/@me",
                    headers=headers,
                    timeout=15,
                )
            except httpx.HTTPError:
                pass
    return unreadable


def first_line(error: str | None) -> str:
    line = error.strip().splitlines()[0] if error and error.strip() else "no error recorded"
    return re.sub(r"((?:sk|key)[-_][A-Za-z0-9]{0,4})[A-Za-z0-9_\-]{8,}", r"\1…", line)[:160]


def provider_fault_announced(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "select count(*) from settings where key like 'provider_fault:%%' "
            "and value->>'v' is not null and value->'v' <> 'null'::jsonb"
        )
        return bool(cur.fetchone()[0])


def owner_tag(conn) -> str:
    owner = os.environ.get("FO_DISCORD_OWNER_ID")
    if not owner:
        with conn.cursor() as cur:
            owner = _setting(cur, "discord:owner_id")
    return f"<@{owner}> " if owner else ""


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

        cur.execute("select value from settings where key = 'discord:gateway_ok_at'")
        row = cur.fetchone()
        if row and now - datetime.fromisoformat(row[0]["v"]) > GATEWAY_MAX_AGE:
            found["gateway"] = (
                f"Discord gateway silent since {row[0]['v']}: the bot cannot hear the owner"
            )

        try:
            unreadable = check_unanswered(cur, now)
        except Exception as e:  # noqa: BLE001
            unreadable = []
            print(f"[unanswered check failed] {type(e).__name__}: {e}")
        if unreadable:
            found["gm_history"] = (
                "the bot cannot read GM channel history, so dropped owner messages go unseen: "
                + ", ".join(unreadable)
            )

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
            "select kind, count(*), (array_agg(last_error order by finished_at desc))[1] "
            "from jobs where status = 'failed' and finished_at > %s "
            "group by kind order by count(*) desc",
            (now - FAILED_WINDOW,),
        )
        failed = cur.fetchall()
        total = sum(n for _, n, _ in failed)
        if total >= FAILED_THRESHOLD:
            found["failing_jobs"] = (
                f"{total} background jobs failed for good in the last 6 hours: "
                + "; ".join(f"{kind} x{n} ({first_line(err)})" for kind, n, err in failed[:5])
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
        tag = owner_tag(conn) if TAG_OWNER & set(conditions) else ""
        announced = provider_fault_announced(conn)
        for key, text in conditions.items():
            if should_post(conn, key):
                # A dead model key fails every job; the worker already tagged the owner for it.
                tagged = key in TAG_OWNER and not (key == "failing_jobs" and announced)
                post(f"{tag if tagged else ''}watchdog: {text}")
        for key in clear_resolved(conn, set(conditions)):
            post(f"watchdog: {key} recovered")
    print(f"watchdog ok; conditions: {list(conditions) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
