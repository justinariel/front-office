"""Work in flight that a worker restarting itself must not cut off (D60, D61).

Kickoff jobs count from their claim until their end is recorded, and GM turns (Discord and the
hub) while they run. Once a restart is decided the worker drains: the kickoff lane, the bot and
the hub take nothing new, and the worker exits only when the counts are back to zero. An owner
message left unanswered is answered by the next worker's catch-up."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

COUNTS = {"kickoff": 0, "turns": 0}
DRAINING = {"on": False}


def begin(kind: str) -> None:
    COUNTS[kind] += 1


def end(kind: str) -> None:
    COUNTS[kind] -= 1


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
