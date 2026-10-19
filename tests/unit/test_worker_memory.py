"""The worker keeps under Render's 512 MB and does not restart in a loop (D60)."""

from __future__ import annotations

import asyncio
import itertools
import json

import pytest
from sqlalchemy import delete

from front_office import worker
from front_office.db.models import Setting
from front_office.db.session import session_scope


def test_the_allocator_helpers_never_raise(monkeypatch):
    worker.cap_malloc_arenas()
    worker.release_memory()
    assert worker.rss_mb() is None or worker.rss_mb() > 0
    monkeypatch.setattr(worker, "_libc", lambda: None)  # not glibc: nothing to tune
    worker.cap_malloc_arenas()
    worker.release_memory()


def _rss_sequence(monkeypatch, values):
    seen = iter(values)
    last = {"v": values[-1]}

    def rss():
        last["v"] = next(seen, last["v"])
        return last["v"]

    monkeypatch.setattr(worker, "rss_mb", rss)
    monkeypatch.setattr(worker, "release_memory", lambda: None)
    monkeypatch.setattr(worker, "MEMORY_POLL_SECONDS", 0)


def test_low_memory_does_not_hold_the_general_lane(monkeypatch):
    _rss_sequence(monkeypatch, [200])
    asyncio.run(worker.memory_hold())


def test_high_memory_holds_until_a_trim_brings_it_down(monkeypatch):
    _rss_sequence(monkeypatch, [400, 430, 430, 300])
    asyncio.run(worker.memory_hold())


class Restarted(Exception):
    pass


def test_memory_stuck_high_restarts_the_worker_between_kickoff_jobs(monkeypatch):
    _rss_sequence(monkeypatch, [450])
    clock = itertools.count(0, 60)
    monkeypatch.setattr(worker.time, "monotonic", lambda: next(clock))
    announced, exits = [], []
    monkeypatch.setattr(worker, "_announce_restart", announced.append)
    monkeypatch.setattr(worker.logging, "shutdown", lambda: None)

    def fake_exit(code):
        exits.append(code)
        raise Restarted(code)

    monkeypatch.setattr(worker.os, "_exit", fake_exit)
    worker.KICKOFF_RUNNING["n"] = 1  # a kickoff job is running: keep waiting

    async def run():
        task = asyncio.create_task(worker.memory_hold())
        for _ in range(200):
            await asyncio.sleep(0)
        assert not exits, "never in the middle of a kickoff job"
        worker.KICKOFF_RUNNING["n"] = 0
        with pytest.raises(Restarted):
            await task

    try:
        asyncio.run(run())
    finally:
        worker.KICKOFF_RUNNING["n"] = 0
    assert exits == [70] and announced == [450]


def test_a_restart_loop_does_not_repeat_the_startup_burst(engine):
    with session_scope() as s:
        s.execute(delete(Setting).where(Setting.key == "worker_startup_burst_at"))
    assert worker._startup_burst_due() is True
    assert worker._startup_burst_due() is False, "a second start within half an hour"
    with session_scope() as s:
        s.execute(delete(Setting).where(Setting.key == "worker_startup_burst_at"))


def test_a_sleeper_dump_that_dies_midway_is_not_retried_on_every_start(engine, monkeypatch):
    from front_office.news import ingest

    with session_scope() as s:
        s.execute(delete(Setting).where(Setting.key.like("sleeper_dump%")))
    calls = []

    def download(http):
        calls.append(1)
        raise MemoryError("killed here in production")

    monkeypatch.setattr(ingest, "sleeper_players", download)
    with pytest.raises(MemoryError), session_scope() as s:
        ingest.refresh_sleeper_dump(s, None)
    with session_scope() as s:  # the next worker's news pass
        assert ingest.refresh_sleeper_dump(s, None) == 0
    assert calls == [1]
    with session_scope() as s:
        s.execute(delete(Setting).where(Setting.key.like("sleeper_dump%")))


def test_a_burst_across_threads_keeps_little_once_arenas_are_capped():
    """The measurement behind D60, in a subprocess so the cap applies from its start."""
    import subprocess
    import sys

    code = (
        "import json, ctypes, sys\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "from front_office import worker\n"
        "worker.cap_malloc_arenas()\n"
        "rows = {str(i): {'name': 'x' * 40, 'n': list(range(20))} for i in range(20000)}\n"
        "raw = json.dumps(rows)\n"
        "base = worker.rss_mb()\n"
        "with ThreadPoolExecutor(12) as ex:\n"
        "    list(ex.map(lambda _: len(json.loads(raw)), range(36)))\n"
        "worker.release_memory()\n"
        "print(json.dumps({'kept': worker.rss_mb() - base}))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    kept = json.loads(out.stdout.strip().splitlines()[-1])["kept"]
    assert kept < 60, f"kept {kept} MB after the burst"
