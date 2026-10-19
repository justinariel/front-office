"""Work in flight that a worker restarting itself must not cut off (D60, D61).

Kickoff jobs count from their claim until their end is recorded, and GM turns (Discord and the
hub) while they run. Once a restart is decided the worker drains: the kickoff lane, the bot and
the hub take nothing new, and the worker exits only when the counts are back to zero. An owner
message left unanswered is answered by the next worker's catch-up."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

COUNTS = {"kickoff": 0, "turns": 0}
DRAINING = {"on": False}
_lock = threading.Lock()  # a turn's count ends in its own thread


def begin(kind: str) -> None:
    with _lock:
        COUNTS[kind] += 1


def end(kind: str) -> None:
    with _lock:
        COUNTS[kind] -= 1


def ending(kind: str, fn: Callable[[], Any]) -> Callable[[], Any]:
    """`fn`, ending `kind`'s count when it returns, in the thread that runs it: the count must
    not depend on an event loop still being there to run a callback."""

    def run() -> Any:
        try:
            return fn()
        finally:
            end(kind)

    return run


@contextmanager
def tracking(kind: str) -> Iterator[None]:
    begin(kind)
    try:
        yield
    finally:
        end(kind)


def busy() -> bool:
    return any(COUNTS.values())


def draining() -> bool:
    return DRAINING["on"]
