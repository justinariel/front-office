"""The single worker process: heartbeat, two job lanes, lease reclaim, scheduler, Discord bot."""

from __future__ import annotations

import asyncio
import logging
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert

from front_office import __version__
from front_office.db.models import Heartbeat
from front_office.db.session import control_scope, get_engine, session_scope
from front_office.hub.loop import hub_loop
from front_office.jobs import queue
from front_office.jobs.handlers import HANDLERS
from front_office.jobs.scheduler import (
    build_scheduler,
    enqueue_league_sync_all,
    enqueue_lineup_proposals,
    enqueue_news_ingest,
    enqueue_research,
    plan_game_day,
)
from front_office.redaction import configure_logging
from front_office.settings import get_settings

log = logging.getLogger(__name__)

# The worker's bookkeeping (claims, lease renewals, completions, reclaims, its heartbeat) runs
# on threads and connections of its own, never on the event loop and never behind the main
# pool: on 2026-10-18 one failed renewal silently ended a kickoff check's keepalive and the
# check was written off two minutes later (D59).
CONTROL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="control")
# Kickoff-lane handlers do not wait for a thread behind scheduler jobs or other to_thread work.
KICKOFF = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kickoff")
RENEW_EVERY_MIN = 5  # renewals every lease/3 seconds, at least this often
RENEW_RETRY_SECONDS = 5  # after a failed lease renewal; the lease itself lasts 120s
COMPLETE_TRIES = 3
VITALS_EVERY = 10  # heartbeats between resource lines in the log


async def control(fn, *args, **kwargs):
    """Run one bookkeeping call in its own short transaction on the control pool."""

    def call():
        with control_scope() as session:
            return fn(session, *args, **kwargs)

    return await asyncio.get_running_loop().run_in_executor(CONTROL, call)


def _beat(session, worker_id: str) -> None:
    stmt = insert(Heartbeat).values(
        worker_id=worker_id, last_beat_at=datetime.now(UTC), version=__version__
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Heartbeat.worker_id],
            set_={"last_beat_at": datetime.now(UTC), "version": __version__},
        )
    )


def vitals() -> str:
    """Resident memory and the main pool's checkouts: what an out-of-memory restart or a
    starved pool looks like from inside, in the log, without Render's metrics (D59)."""
    rss = "?"
    try:
        with open("/proc/self/status") as f:
            rss = next((ln.split()[1] for ln in f if ln.startswith("VmRSS:")), "?")
        rss = f"{int(rss) // 1024} MB"
    except (OSError, ValueError):
        pass
    return f"rss {rss}; main pool: {get_engine().pool.status()}"


async def heartbeat_loop(worker_id: str, every: int) -> None:
    beats = 0
    while True:
        try:
            await control(_beat, worker_id)
        except Exception:  # noqa: BLE001
            log.exception("heartbeat failed")
        if beats % VITALS_EVERY == 0:
            log.info("worker vitals: %s", vitals())
        beats += 1
        await asyncio.sleep(every)


async def reclaim_loop(every: int = 60) -> None:
    while True:
        await asyncio.sleep(every)
        try:
            await control(queue.reclaim_expired)
        except Exception:  # noqa: BLE001
            log.exception("reclaim failed")


async def keepalive(job_id: int, kind: str, token: str, lease: int) -> None:
    """Renew the lease while the handler runs. A failed renewal is logged and tried again soon;
    only a lost lease (another owner, or reclaimed) ends it."""
    wait = max(RENEW_EVERY_MIN, lease // 3)
    while True:
        await asyncio.sleep(wait)
        try:
            owned = await control(queue.heartbeat, job_id, token, lease)
        except Exception as e:  # noqa: BLE001
            log.warning("job %s %s: lease renewal failed (%s); retrying", job_id, kind, e)
            wait = RENEW_RETRY_SECONDS
            continue
        if not owned:
            log.warning("lost ownership of job %s %s; its result will be discarded", job_id, kind)
            return
        wait = max(RENEW_EVERY_MIN, lease // 3)


async def _finish(fn, job_id: int, kind: str, *args) -> bool:
    """complete() or fail(), tried a few times: a handler's result is not lost to one blip."""
    for attempt in range(COMPLETE_TRIES):
        try:
            return await control(fn, job_id, *args)
        except Exception as e:  # noqa: BLE001
            log.warning("job %s %s: could not record its end (%s)", job_id, kind, e)
            await asyncio.sleep(1 + attempt)
    return False


async def _run_job(job_id: int, kind: str, payload: dict, token: str, lease: int) -> None:
    handler = HANDLERS.get(kind)
    if handler is None:
        await _finish(queue.fail, job_id, kind, token, f"no handler for kind {kind!r}", None)
        return
    ka = asyncio.create_task(keepalive(job_id, kind, token, lease))
    pool = KICKOFF if kind in queue.FAST_KINDS else None
    try:
        result = await asyncio.get_running_loop().run_in_executor(
            pool, handler, {**payload, "_job_token": token}
        )
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}"
        log.error("job %s %s failed: %s", job_id, kind, e)
        if not await _finish(queue.fail, job_id, kind, token, err, 60):
            log.warning("job %s %s: failure not recorded (lease lost)", job_id, kind)
        return
    finally:
        ka.cancel()
    ok = await _finish(
        queue.complete, job_id, kind, token, result if isinstance(result, dict) else None
    )
    if ok:
        log.info("job %s %s done: %s", job_id, kind, result)
    else:
        log.warning("job %s %s finished but its lease was lost; result discarded", job_id, kind)


def _claim(session, worker_id, lease, kinds, exclude):
    job = queue.claim(session, worker_id, lease, kinds=kinds, exclude=exclude)
    return None if job is None else (job.id, job.kind, dict(job.payload), job.owner_token)


async def job_loop(
    worker_id: str,
    lease: int,
    *,
    kinds: frozenset[str] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> None:
    while True:
        try:
            job = await control(_claim, worker_id, lease, kinds, exclude)
            if job is None:
                await asyncio.sleep(1)
                continue
            await _run_job(*job, lease)
        except Exception:  # noqa: BLE001
            log.exception("job loop error")
            await asyncio.sleep(5)


async def run_worker() -> None:
    settings = get_settings()
    configure_logging()
    log.info("front office worker %s starting as %s", __version__, settings.worker_id)
    tasks = [
        asyncio.create_task(heartbeat_loop(settings.worker_id, settings.heartbeat_seconds)),
        # Two lanes: kickoff-critical jobs never wait behind a model call (D53).
        asyncio.create_task(
            job_loop(settings.worker_id, settings.job_lease_seconds, kinds=queue.FAST_KINDS)
        ),
        asyncio.create_task(
            job_loop(settings.worker_id, settings.job_lease_seconds, exclude=queue.FAST_KINDS)
        ),
        asyncio.create_task(reclaim_loop()),
        # The owner's hub (D56): its own loop and threads, so neither lane carries its latency.
        asyncio.create_task(hub_loop()),
    ]
    sched = build_scheduler()
    sched.start()
    enqueue_league_sync_all()
    enqueue_lineup_proposals(scheduled=False)
    enqueue_news_ingest()
    enqueue_research()
    try:
        plan_game_day()
    except Exception:  # noqa: BLE001
        log.exception("game-day planning failed at startup")

    if settings.discord_bot_token and settings.secret_key:
        from front_office.secrets_store import Vault, get_secret, put_secret

        with session_scope() as session:
            vault = Vault(settings.secret_key)
            if get_secret(session, vault, "discord:bot_token") != settings.discord_bot_token:
                put_secret(session, vault, "discord:bot_token", settings.discord_bot_token)

    if settings.discord_bot_token and settings.discord_guild_id:
        from front_office.chat.cards import post_ops
        from front_office.chat.discord_bot import run_bot

        tasks.append(asyncio.create_task(run_bot(settings)))
        try:
            post_ops(f"Worker online: {settings.worker_id} ({__version__}).")
        except Exception as e:  # noqa: BLE001
            log.warning("could not announce startup in #ops: %s", e)
    else:
        log.warning("Discord not configured; running without the bot")

    await asyncio.gather(*tasks)


def main() -> None:
    asyncio.run(run_worker())
