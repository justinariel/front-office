"""The single worker process: heartbeat, two job lanes, lease reclaim, scheduler, Discord bot."""

from __future__ import annotations

import asyncio
import logging
import traceback
from datetime import UTC, datetime

from sqlalchemy.dialects.postgresql import insert

from front_office import __version__
from front_office.db.models import Heartbeat
from front_office.db.session import session_scope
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


async def heartbeat_loop(worker_id: str, every: int) -> None:
    while True:
        try:
            with session_scope() as session:
                stmt = insert(Heartbeat).values(
                    worker_id=worker_id, last_beat_at=datetime.now(UTC), version=__version__
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=[Heartbeat.worker_id],
                    set_={"last_beat_at": datetime.now(UTC), "version": __version__},
                )
                session.execute(stmt)
        except Exception:  # noqa: BLE001
            log.exception("heartbeat failed")
        await asyncio.sleep(every)


async def reclaim_loop(every: int = 60) -> None:
    while True:
        await asyncio.sleep(every)
        try:
            with session_scope() as session:
                queue.reclaim_expired(session)
        except Exception:  # noqa: BLE001
            log.exception("reclaim failed")


async def _run_job(job_id: int, kind: str, payload: dict, token: str, lease: int) -> None:
    handler = HANDLERS.get(kind)
    if handler is None:
        with session_scope() as session:
            queue.fail(session, job_id, token, f"no handler for kind {kind!r}", retry_in=None)
        return

    async def keepalive() -> None:
        while True:
            await asyncio.sleep(max(5, lease // 3))
            with session_scope() as session:
                if not queue.heartbeat(session, job_id, token, lease):
                    log.warning(
                        "lost ownership of job %s; handler result will be discarded", job_id
                    )
                    return

    ka = asyncio.create_task(keepalive())
    try:
        result = await asyncio.to_thread(handler, {**payload, "_job_token": token})
        with session_scope() as session:
            if queue.complete(session, job_id, token, result if isinstance(result, dict) else None):
                log.info("job %s %s done: %s", job_id, kind, result)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}\n{traceback.format_exc()[-2000:]}"
        with session_scope() as session:
            queue.fail(session, job_id, token, err, retry_in=60)
        log.error("job %s %s failed: %s", job_id, kind, e)
    finally:
        ka.cancel()


async def job_loop(
    worker_id: str,
    lease: int,
    *,
    kinds: frozenset[str] | None = None,
    exclude: frozenset[str] = frozenset(),
) -> None:
    while True:
        try:
            with session_scope() as session:
                job = queue.claim(session, worker_id, lease, kinds=kinds, exclude=exclude)
                if job is None:
                    await asyncio.sleep(1)
                    continue
                job_id, kind, payload, token = job.id, job.kind, dict(job.payload), job.owner_token
            await _run_job(job_id, kind, payload, token, lease)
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
