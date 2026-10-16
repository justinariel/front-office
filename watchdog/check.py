"""Independent watchdog: a Render cron every two minutes with no dependency on the worker.

Checks: stale heartbeat, Discord gateway gone deaf, GM channel history unreadable, unreachable
Postgres, urgent jobs past deadline, executions stuck in `sent`, background jobs that keep
failing. Owner messages the GM never answered are reported once each, in place and in #ops, as
events rather than conditions. Alerts repeat on a backoff until the condition clears, then post a
single recovery note.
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
# nobody was told. Three final failures in six hours is a pattern, not a blip. A new alert needs
# one within the hour, so a burst that already stopped is not news; an open one stays while the
# latest is under three hours old, since jobs that run hourly fail about an hour apart and would
# otherwise post "recovered" and tag the owner afresh every hour.
FAILED_WINDOW = timedelta(hours=6)
FAILED_OPEN = timedelta(hours=1)
FAILED_KEEP = timedelta(hours=3)
FAILED_THRESHOLD = 3
# The kickoff lane's jobs have rules of their own (D53): status checks run every 30 seconds per
# team, so a few misses mean nothing but a run of them means inactive starters go unseen; the
# T-20 policy check runs once per card, so a single failure matters.
STATUS_CHECK_WINDOW = timedelta(minutes=15)
STATUS_CHECK_THRESHOLD = 5
POLICY_CHECK_WINDOW = timedelta(hours=1)
KICKOFF_KINDS = ("status_check", "policy_check")
# A model provider refusing us: the worker tags the owner for it, with the provider's words and
# the fix (agents/provider_health.py), and says when it is back; counting the jobs it fails would
# say the same thing again and keep saying it for hours after the fix. These are the worker's own
# words for a blocking fault (provider_health.classify; a test holds the two lists together), so
# what is left out here is exactly what the worker alerts on.
REFUSAL_WORDS = (
    "credit balance",
    "insufficient_quota",
    "billing",
    "usage limit",
    "spend limit",
    "spending limit",
    "account_deactivated",
    "account has been deactivated",
    "account has been disabled",
    "account is disabled",
    "organization has been disabled",
    "organization is disabled",
    "organization has been deactivated",
)
PROVIDER_REFUSAL = re.compile(
    r"^ModelHTTPError: status_code: (401|403|404),"
    r"|^ModelHTTPError: .*(" + "|".join(re.escape(w) for w in REFUSAL_WORDS) + ")",
    re.IGNORECASE,
)
# Conditions the owner must hear about on the phone: tag the owner. The rest stay in #ops.
TAG_OWNER = frozenset(
    {
        "heartbeat",
        "gateway",
        "failing_jobs",
        "status_checks",
        "policy_check",
        "gm_history",
        "stuck_sent",
    }
)
# Within one episode the alert repeats up to hourly; the tag (the phone buzz) comes when it starts,
# then 1, 2, 4 and 8 hours in, then every 12 hours.
TAG_AT = (timedelta(hours=1), timedelta(hours=2), timedelta(hours=4), timedelta(hours=8))
TAG_EVERY = timedelta(hours=12)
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


def post(content: str) -> bool:
    """Post to #ops through the bot, else the webhook. Whether it got there; never raises."""
    route = bot_route()
    if route:
        token, cid = route
        try:
            r = httpx.post(
                f"https://discord.com/api/v10/channels/{cid}/messages",
                headers={"Authorization": f"Bot {token}"},
                json={"content": f"**Watchdog**\n{content}"[:2000]},
                timeout=15,
            )
            if r.status_code < 300:
                return True
            print(f"[bot post failed {r.status_code}] falling back to webhook")
        except httpx.HTTPError as e:
            print(f"[bot post failed] {type(e).__name__}: {e}; falling back to webhook")
    hook = webhook_url()
    if not hook:
        print(f"[no route] {content}")
        return False
    try:
        r = httpx.post(hook, json={"content": content[:1900], "username": "Watchdog"}, timeout=15)
    except httpx.HTTPError as e:
        print(f"[webhook post failed] {type(e).__name__}: {e}")
        return False
    if r.status_code >= 300:
        print(f"[webhook post failed {r.status_code}]")
    return r.status_code < 300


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


def failing_jobs(rows: list[tuple], now: datetime, ongoing: bool = False) -> str | None:
    """rows: (kind, finished_at, last_error) of jobs other than the kickoff lane's that failed for
    good in the window, newest first. A pattern of failures the owner has not already been told
    about, or None. `ongoing`: the alert is already open."""
    kept = [
        (kind, at, err)
        for kind, at, err in rows
        if not PROVIDER_REFUSAL.search((err or "").strip().split("\n", 1)[0])
    ]
    recent = FAILED_KEEP if ongoing else FAILED_OPEN
    if len(kept) < FAILED_THRESHOLD or now - kept[0][1] > recent:
        return None
    by_kind: dict[str, list] = {}
    for kind, _, err in kept:
        by_kind.setdefault(kind, []).append(err)
    worst = sorted(by_kind.items(), key=lambda kv: -len(kv[1]))[:5]
    return f"{len(kept)} background jobs failed for good in the last 6 hours: " + "; ".join(
        f"{kind} x{len(errs)} ({first_line(errs[0])})" for kind, errs in worst
    )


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

        cur.execute("select 1 from watchdog_alerts where key = 'failing_jobs'")
        ongoing = cur.fetchone() is not None
        cur.execute(
            "select kind, finished_at, last_error from jobs where status = 'failed' "
            "and finished_at > %s and kind <> all(%s) order by finished_at desc limit 2000",
            (now - FAILED_WINDOW, list(KICKOFF_KINDS)),
        )
        failing = failing_jobs(cur.fetchall(), now, ongoing)
        if failing:
            found["failing_jobs"] = failing

        cur.execute(
            "select count(*), (array_agg(last_error order by finished_at desc))[1] from jobs "
            "where kind = 'status_check' and status = 'failed' and finished_at > %s",
            (now - STATUS_CHECK_WINDOW,),
        )
        n, err = cur.fetchone()
        if n >= STATUS_CHECK_THRESHOLD:
            found["status_checks"] = (
                f"{n} kickoff status checks failed in the last 15 minutes ({first_line(err)}): "
                "a starter ruled out near kickoff may not be caught"
            )
        cur.execute(
            "select count(*), (array_agg(last_error order by finished_at desc))[1] from jobs "
            "where kind = 'policy_check' and status = 'failed' and finished_at > %s",
            (now - POLICY_CHECK_WINDOW,),
        )
        n, err = cur.fetchone()
        if n:
            found["policy_check"] = (
                f"{n} T-20 policy check(s) failed in the last hour ({first_line(err)}): an OUT "
                "starter may still be in the lineup; check the card in Discord"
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


def tags_passed(age: timedelta) -> int:
    """How many owner tags are due by this far into an episode (the first is at its start)."""
    later = sum(1 for at in TAG_AT if age >= at)
    if age >= TAG_AT[-1]:
        later += (age - TAG_AT[-1]) // TAG_EVERY
    return 1 + later


def post_due(conn, key: str) -> tuple[bool, bool, tuple | None]:
    """(post now, tag the owner in it, what to put back if the post fails): posts back off to
    hourly, tags to twice a day."""
    now = datetime.now(UTC)
    with conn.cursor() as cur:
        cur.execute(
            "select first_seen_at, last_posted_at, count from watchdog_alerts where key = %s",
            (key,),
        )
        row = cur.fetchone()
        if row is None:
            cur.execute(
                "insert into watchdog_alerts (key, first_seen_at, last_posted_at, count) "
                "values (%s, %s, %s, 1)",
                (key, now, now),
            )
            return True, True, None
        first_seen, last_posted, count = row
        wait = min(BACKOFF_BASE * (2 ** max(0, count - 1)), BACKOFF_MAX)
        if last_posted is None or now - last_posted >= wait:
            cur.execute(
                "update watchdog_alerts set last_posted_at = %s, count = count + 1 where key = %s",
                (now, key),
            )
            before = tags_passed(last_posted - first_seen) if last_posted else 0
            return True, tags_passed(now - first_seen) > before, (last_posted, count)
    return False, False, None


def unpost(conn, key: str, before: tuple | None) -> None:
    """The post did not get through: put the alert back as it was, so the next run (two minutes
    on) sends it again, with the owner's tag if this one carried it."""
    with conn.cursor() as cur:
        if before is None:
            cur.execute("delete from watchdog_alerts where key = %s", (key,))
        else:
            cur.execute(
                "update watchdog_alerts set last_posted_at = %s, count = %s where key = %s",
                (*before, key),
            )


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
        for key, text in conditions.items():
            due, tag_due, before = post_due(conn, key)
            if due and not post(f"{tag if key in TAG_OWNER and tag_due else ''}watchdog: {text}"):
                unpost(conn, key, before)
        for key in clear_resolved(conn, set(conditions)):
            post(f"watchdog: {key} recovered")
    print(f"watchdog ok; conditions: {list(conditions) or 'none'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
