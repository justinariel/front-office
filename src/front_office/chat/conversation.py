"""One GM conversation per Discord channel, shared by Discord and the owner's hub (D56).

The GM's memory is a `conversations` row keyed by the id of the Discord channel (or thread) the
owner talks in. A turn reads that row, runs the model for as long as it takes, and rewrites the
row, so two turns on one conversation must not overlap: the later write would drop the earlier
turn. `conversation_turn` is that lock, and `chat()` takes it for every caller.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from pydantic_ai.exceptions import RunCancelled
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from front_office.db.models import Team
from front_office.db.session import get_engine, get_setting

log = logging.getLogger(__name__)

GENERAL_CHANNEL = "front-office"
LOCK_SPACE = "gm_chat"  # first half of the two-key lock; the second is the conversation key
LOCK_POLL_SECONDS = 0.5
# The bot cancels a turn after ten minutes, so no turn holds a conversation longer than that.
LOCK_WAIT_SECONDS = 10 * 60


class ConversationBusy(TimeoutError):
    """Another turn held the conversation for the whole wait."""


class ChatTargetError(Exception):
    """The owner's conversation has no Discord channel to live in; the text is for the owner."""


@dataclass(frozen=True)
class ChatTarget:
    key: str  # conversations.key and the chat history's id: the Discord channel id
    channel_id: int
    team_slug: str | None


def owner_chat_target(session: Session, team_slug: str | None) -> ChatTarget:
    """Where the owner's GM conversation lives on Discord: the team's own channel, or
    #front-office when no team is named. The bot keys memory by `str(channel.id)` and passes
    the slug of a `#team-<slug>` channel (none in #front-office), so using the same pair here
    puts a hub message in the same memory as a message typed in Discord."""
    if team_slug:
        team = session.execute(select(Team).where(Team.slug == team_slug)).scalar_one_or_none()
        if team is None:
            raise ChatTargetError(f"There is no team called {team_slug!r}.")
        if not team.discord_channel_id:
            raise ChatTargetError(
                f"{team.team_name} has no Discord channel yet; run `fo discord setup`."
            )
        return ChatTarget(str(team.discord_channel_id), team.discord_channel_id, team.slug)
    channel_id = get_setting(session, f"discord:channel:{GENERAL_CHANNEL}")
    if not channel_id:
        raise ChatTargetError(f"#{GENERAL_CHANNEL} is not set up yet; run `fo discord setup`.")
    return ChatTarget(str(int(channel_id)), int(channel_id), None)


_TRY_LOCK = text("select pg_try_advisory_lock(hashtext(:space), hashtext(:key))")
_UNLOCK = text("select pg_advisory_unlock(hashtext(:space), hashtext(:key))")


def _tell(callback) -> None:
    """Tell the caller where its turn stands. Its bug must not cost the turn its lock."""
    if callback is None:
        return
    try:
        callback()
    except Exception as e:  # noqa: BLE001
        log.warning("a conversation callback failed: %s", type(e).__name__)


@contextmanager
def conversation_turn(
    key: str,
    *,
    cancel=None,
    wait_seconds: float = LOCK_WAIT_SECONDS,
    on_wait=None,
    on_acquired=None,
) -> Iterator[None]:
    """Hold one conversation for the length of a GM turn; other turns on it wait their turn.

    A session-level advisory lock on a dedicated connection, as the executor does for an ESPN
    account: the server drops it with the connection if this process dies. It is polled with
    pg_try_advisory_lock rather than waited on, because a blocking wait would hit the engine's
    60-second lock_timeout while a turn can run for ten minutes, and so a cancelled turn (a
    pydantic_ai CancellationToken) stops waiting at once. Different conversations never wait on
    each other.

    The caller's clock should start when the turn does, not while it waits for the one before it:
    `on_wait()` is called once if the conversation is busy, and `on_acquired()` as soon as it is
    this turn's, at once when it was free. Both run in this thread.
    """
    conn = get_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
    params = {"space": LOCK_SPACE, "key": key}
    acquired = False
    try:
        t0 = time.monotonic()
        told = False
        while True:
            acquired = conn.execute(_TRY_LOCK, params).scalar()
            if acquired:
                break
            if not told:
                told = True
                _tell(on_wait)
            if cancel is not None and cancel.cancelled:
                raise RunCancelled("cancelled while waiting for an earlier turn on this chat")
            if time.monotonic() - t0 >= wait_seconds:
                raise ConversationBusy("an earlier turn on this chat did not finish in time")
            time.sleep(LOCK_POLL_SECONDS)
        waited = time.monotonic() - t0
        if waited >= 1:
            log.info("conversation %s was busy; waited %.0fs for its turn", key, waited)
        _tell(on_acquired)
        yield
    finally:
        if acquired:
            try:
                conn.execute(_UNLOCK, params)
            except DBAPIError as e:
                # A dead lock connection: the server drops the session, and its lock, itself.
                log.warning("chat lock connection lost before unlock: %s", type(e).__name__)
                conn.invalidate()
        conn.close()
