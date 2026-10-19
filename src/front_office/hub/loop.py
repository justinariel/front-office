"""The worker's hub loop: pick up signed requests from the owner's hub within seconds (D56).

The hub's SQL function inserts the row and runs `pg_notify('hub_requests', id)`. A dedicated
connection LISTENs, and a poll every few seconds covers a notification that never arrives (a
dropped connection, a worker that was restarting). Decisions and chat each get a serial
consumer on a pool of their own, like owner chat in Discord (D54), so an approval never waits
behind a model call and the kickoff lane never carries Discord or model latency.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

import psycopg

from front_office import inflight
from front_office.db.session import CONNECT_ARGS
from front_office.hub.process import process_next, reclaim_and_report
from front_office.settings import get_settings

log = logging.getLogger(__name__)

CHANNEL = "hub_requests"
POLL_SECONDS = 3  # the fallback when no notification arrives
RECLAIM_SECONDS = 60
ERROR_BACKOFF = 5
LISTEN_BACKOFF_MAX = 60
# Two serial consumers and the sweep. Not the default executor: the job lanes hold two of its
# threads for as long as they run a job.
HUB_POOL = ThreadPoolExecutor(max_workers=3, thread_name_prefix="hub")


def _conninfo() -> str:
    return get_settings().database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def _wake(events: Iterable[asyncio.Event]) -> None:
    for event in events:
        event.set()


async def listen(
    wakes: Iterable[asyncio.Event], conninfo: str | None = None, *, backoff: float = 1.0
) -> None:
    """LISTEN on the hub channel and wake the consumers on each notification. Reconnects with a
    growing delay when the connection drops, and wakes them once on every (re)connect, since
    anything sent while we were not listening produced no notification for us."""
    wakes = list(wakes)
    conninfo = conninfo or _conninfo()
    delay = backoff
    while True:
        try:
            async with await psycopg.AsyncConnection.connect(
                conninfo, autocommit=True, **CONNECT_ARGS
            ) as conn:
                await conn.execute(f"LISTEN {CHANNEL}")
                log.info("listening for hub requests on %s", CHANNEL)
                delay = backoff
                _wake(wakes)
                async for _ in conn.notifies():
                    _wake(wakes)
            log.warning("hub listener connection closed; reconnecting")
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the poll keeps the hub working meanwhile
            log.warning(
                "hub listener unavailable (%s); polling every %ss", type(e).__name__, POLL_SECONDS
            )
        await asyncio.sleep(delay)
        delay = min(delay * 2, LISTEN_BACKOFF_MAX)


async def consume(kind: str, wake: asyncio.Event) -> None:
    """Run pending requests of one kind, one at a time, oldest first."""
    loop = asyncio.get_running_loop()
    while True:
        wake.clear()  # before draining, so a notification during the drain is not lost
        try:
            while not inflight.draining():  # a worker restarting itself leaves the rest
                with inflight.tracking("turns"):
                    if not await loop.run_in_executor(HUB_POOL, process_next, kind):
                        break
        except Exception as e:  # noqa: BLE001
            # The type only: a database error can carry the statement's parameters.
            log.error("hub %s consumer failed: %s", kind, type(e).__name__)
            await asyncio.sleep(ERROR_BACKOFF)
            continue
        try:
            await asyncio.wait_for(wake.wait(), POLL_SECONDS)
        except TimeoutError:
            pass


async def sweep() -> None:
    """Fail requests left in `working` by a worker that died; decisions are never rerun."""
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(RECLAIM_SECONDS)
        try:
            await loop.run_in_executor(HUB_POOL, reclaim_and_report)
        except Exception as e:  # noqa: BLE001
            log.error("hub sweep failed: %s", type(e).__name__)


async def hub_loop() -> None:
    if get_settings().hub_request_key:
        log.info("hub requests are on")
    else:
        log.warning("HUB_REQUEST_KEY is not set: every hub request will be refused as disabled")
    wakes = {"decision": asyncio.Event(), "chat": asyncio.Event()}
    await asyncio.gather(
        listen(wakes.values()),
        consume("decision", wakes["decision"]),
        consume("chat", wakes["chat"]),
        sweep(),
    )
