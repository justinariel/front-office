"""Run one hub request (D56): verify it, then do exactly what the owner could do in Discord.

A decision goes through the same `handle_decision` a button tap does, so the owner, version,
expiry and terms-hash guards, the atomic execution and urgent job, and the in-place card edit all
apply. A chat message goes through the same `chat()` as a Discord message, on the same
conversation, and is mirrored to that conversation's Discord channel so Discord stays the full
record. While a request runs, a thread of its own keeps its lease alive (`keep_lease`), so the sweep
fails only a request a dead worker left behind. Nothing here logs a key, a signature or a message
body.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic_ai import CancellationToken
from pydantic_ai.exceptions import ModelHTTPError, RunCancelled, UnexpectedModelBehavior

from front_office.agents import gm_chat
from front_office.chat.cards import post_ops
from front_office.chat.conversation import (
    ChatTarget,
    ChatTargetError,
    ConversationBusy,
    owner_chat_target,
)
from front_office.chat.surface import chunk_text, post_message
from front_office.db.session import session_scope
from front_office.execution.decisions import handle_decision
from front_office.hub import signing
from front_office.hub.inbox import (
    Request,
    Result,
    claim_next,
    finish,
    reclaim_stuck,
    refuse,
    renew,
)
from front_office.proposals.service import DECISIONS
from front_office.redaction import register_secret
from front_office.settings import get_settings

log = logging.getLogger(__name__)

# Freshness is judged on the row's own timestamps, never on when the worker happens to reach it
# (a chat can queue behind a turn that runs for minutes). The hub's `requested_ms` is checked
# against `created_at`, the database's clock when the row was filed: a signature is no standing
# order, so one filed more than MAX_AGE_MS after it was made is refused, and so is one dated more
# than MAX_AHEAD_MS ahead of the database (clock skew). Then the time in the queue, `created_at`
# to the claim, is capped by kind: a decision is an instruction to act now, while a chat is taken
# in turn and may wait behind another hub chat for as long as that one may run (its renewal cap
# below), with minutes to spare.
MAX_AGE_MS = 5 * 60 * 1000
MAX_AHEAD_MS = 60 * 1000
MAX_QUEUE_MS = {"decision": 5 * 60 * 1000, "chat": 40 * 60 * 1000}
MAX_BODY = 2000  # characters in a chat message
# A chat turn gets CHAT_DEADLINE_SECONDS once it holds its conversation, and may wait
# CHAT_WAIT_SECONDS for it behind a turn that began earlier: the bot's QUEUE_WAIT and the
# conversation lock's LOCK_WAIT_SECONDS, the same ten minutes. The hub can wait longer than
# Discord, and a question that needs the staff has to be able to finish. The deadline is soft: the
# token cancels the run only once the GM's tool in flight returns, and one consult can take
# minutes. Neither has to fit inside the lease, which follows the worker (below).
CHAT_DEADLINE_SECONDS = 15 * 60
CHAT_WAIT_SECONDS = 10 * 60
# The lease says the worker is alive, not how long a request takes: while this worker runs one,
# `keep_lease` renews its row every LEASE_RENEW_SECONDS, and the sweep fails only a row that has
# gone inbox.LEASE_SECONDS without a renewal. Renewal stops at a cap per kind, so a turn that
# hangs for good is still swept. A decision is quick. A chat may wait for its conversation, run to
# its deadline and then wait for the tool in flight, for which the cap allows ten minutes more.
LEASE_RENEW_SECONDS = 60
LEASE_JOIN_SECONDS = 5  # how long a finished request waits for its renewal thread to stop
RENEW_CAP_SECONDS = {
    "decision": 10 * 60,
    "chat": CHAT_WAIT_SECONDS + CHAT_DEADLINE_SECONDS + 10 * 60,
}
FINISH_TRIES = 3
OWNER_PREFIX = "\N{MOBILE PHONE} Justin (from the hub): "

NEEDS_OWNER = (
    "FO_DISCORD_OWNER_ID is not set on the worker, so this cannot be done as you. "
    "Set it on the worker and try again."
)


def _where(e: BaseException) -> str:
    """Where an exception came from, without its message: a message can carry request data."""
    frames = traceback.extract_tb(e.__traceback__)
    return f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "?"


# ---- verification --------------------------------------------------------------------------


def canonical_string(request: Request) -> str:
    if request.kind == "decision":
        return signing.decision_message(
            request.nonce,
            request.requested_ms,
            request.proposal_id,
            request.version,
            request.decision,
        )
    return signing.chat_message(
        request.nonce, request.requested_ms, request.team_slug, request.body or ""
    )


def verify(request: Request, key: str | None) -> Result | None:
    """None when the request may run; otherwise how it is refused. Checked in this order: the
    key is configured, the signature is the hub's, the verb is one the worker runs, the
    signature was made close to when the row was filed, and the row did not wait too long."""
    if not key:
        return refuse("disabled", "Hub actions are off until HUB_REQUEST_KEY is set on the worker.")
    if request.kind not in ("decision", "chat"):
        return refuse("error", "The worker does not run this kind of request.")
    if not signing.matches(key, canonical_string(request), request.signature):
        return refuse(
            "bad_signature",
            "The signature did not match, so the request was not run. Check that the hub and "
            "the worker have the same HUB_REQUEST_KEY.",
        )
    if request.kind == "decision" and request.decision not in DECISIONS:
        # The table's check keeps this out today; the worker does not lean on it, because
        # decide() would otherwise approve anything that is not spelled "reject".
        return refuse("error", "The worker runs a decision only as exactly approve or reject.")
    signed_before_filing = request.filed_ms - request.requested_ms
    if signed_before_filing > MAX_AGE_MS:
        return refuse(
            "stale",
            "The request was signed more than 5 minutes before it was filed. Send it again.",
        )
    if -signed_before_filing > MAX_AHEAD_MS:
        return refuse(
            "stale",
            "The request is dated more than a minute ahead of the database's clock. "
            "Check the hub's clock and send it again.",
        )
    limit = MAX_QUEUE_MS[request.kind]
    if request.waited_ms > limit:
        return refuse(
            "stale",
            f"The request waited more than {limit // 60_000} minutes for the worker. "
            "Send it again.",
        )
    return None


# ---- decisions -----------------------------------------------------------------------------


def run_decision(request: Request) -> Result:
    owner = get_settings().discord_owner_id
    if owner is None:
        return refuse("error", NEEDS_OWNER)
    try:
        outcome = handle_decision(
            request.decision, request.proposal_id, request.version, owner, None
        )
    except Exception as e:  # noqa: BLE001
        # Not Discord: the card edit follows the commit and cannot fail the decision. This is the
        # database, and a commit that died on the way back can't be told from one that never ran.
        log.error("hub decision %s failed: %s at %s", request.id, type(e).__name__, _where(e))
        return refuse(
            "error",
            f"The decision could not be completed ({type(e).__name__}) and may not have been "
            "recorded. Check whether the card is still open before deciding again.",
        )
    # outcome.message already says so when the Discord card could not be updated
    return Result("done", outcome.status, outcome.message)


# ---- chat ----------------------------------------------------------------------------------


class _Mirror:
    """The hub exchange posted into the conversation's Discord channel. A failed post is noted,
    never raised: the GM's reply is stored for the hub whether or not Discord took it."""

    def __init__(self, target: ChatTarget, token: str | None):
        self.target, self.token = target, token

    def post(self, text: str, role: str) -> bool:
        if not self.token:
            return False
        try:
            for i, chunk in enumerate(chunk_text(text)):
                post_message(
                    self.token, self.target.channel_id, chunk, role=role if i == 0 else "_"
                )
        except Exception as e:  # noqa: BLE001
            log.warning(
                "hub chat mirror to %s failed: %s", self.target.channel_id, type(e).__name__
            )
            return False
        return True


def _replied(configured: bool, owner_posted: bool, reply_posted: bool) -> str:
    if not configured:
        return "Replied. Discord is not configured on the worker, so nothing was posted there."
    if owner_posted and reply_posted:
        return "Replied."
    if reply_posted:
        return "Replied, but your message did not post to Discord."
    if owner_posted:
        return "Replied, but the reply did not post to Discord."
    return "Replied, but neither your message nor the reply posted to Discord."


def _chat_failure(e: BaseException, cancelled: bool) -> str:
    """What the hub is told when the GM could not answer; type names and codes only."""
    if cancelled or isinstance(e, RunCancelled):
        return (
            f"The GM had not answered after {int(CHAT_DEADLINE_SECONDS // 60)} minutes, so the "
            "turn was stopped. Ask again."
        )
    if isinstance(e, ConversationBusy):
        # The earlier turn can be a hub chat that still has most of its deadline to run.
        return (
            "The GM was still busy with an earlier message in this chat. "
            "Ask again in a few minutes."
        )
    if isinstance(e, UnexpectedModelBehavior):
        return "The GM could not produce a usable reply. Ask again."
    if isinstance(e, ModelHTTPError):
        from front_office.agents.provider_health import describe

        return describe(e) or f"The model service returned an error ({e.status_code})."
    return f"The GM hit an error ({type(e).__name__}); it is in the worker log. Ask again."


def run_chat(request: Request) -> Result:
    settings = get_settings()
    body = request.body or ""
    if not body.strip():
        return refuse("error", "The message was empty.")
    if len(body) > MAX_BODY:
        return refuse("error", f"The message is over {MAX_BODY} characters, so it was not run.")
    if settings.discord_owner_id is None:
        return refuse("error", NEEDS_OWNER)
    with session_scope() as session:
        try:
            target = owner_chat_target(session, request.team_slug)
        except ChatTargetError as e:
            return refuse("error", str(e))
    mirror = _Mirror(target, settings.discord_bot_token)
    owner_text = OWNER_PREFIX + body
    owner_posted = mirror.post(owner_text, "_")

    cancel = CancellationToken()
    timers: list[threading.Timer] = []

    def turn_began() -> None:
        """The conversation is this turn's: its deadline starts now. (Waiting behind a Discord
        turn is not time the GM spent on him.) The lease is renewed here too, as `keep_lease`
        renews it every minute while the request runs."""
        timer = threading.Timer(CHAT_DEADLINE_SECONDS, cancel.cancel)
        timer.daemon = True
        timer.start()
        timers.append(timer)
        _renew_lease(request.id)

    try:
        reply = gm_chat.chat(
            target.key,
            target.team_slug,
            body,
            settings.discord_owner_id,
            None,
            cancel=cancel,
            on_acquired=turn_began,
            wait_seconds=CHAT_WAIT_SECONDS,
            sent_at=request.created_at,  # a late answer cannot decide a newer card (D61)
            hub=True,
        )
    except Exception as e:  # noqa: BLE001
        log.error("hub chat %s failed: %s at %s", request.id, type(e).__name__, _where(e))
        _report_chat_failure(mirror, target, type(e).__name__)
        return refuse("error", _chat_failure(e, cancel.cancelled))
    finally:
        for timer in timers:
            timer.cancel()

    reply_posted = mirror.post(reply, "gm")
    # Not written to the channel log. It keeps eight posts for what the GM cannot otherwise see
    # (cards, notes, game updates); the exchange is already in the shared conversation history,
    # a Discord turn logs no chat there, and four hub chats would push every card out of it.
    log.info(
        "hub chat %s: %d chars in, %d out; posted to Discord: message %s, reply %s",
        request.id,
        len(body),
        len(reply),
        owner_posted,
        reply_posted,
    )
    return Result(
        "done", "replied", _replied(bool(mirror.token), owner_posted, reply_posted), reply
    )


def _renew_lease(request_id: int) -> bool:
    """Restart the request's lease in a session of its own. False only when the row is no longer
    `working`, so renewing it again would change nothing. A renewal that fails is logged by type
    and counts as True: the turn goes on, the next renewal tries again, and at worst the sweep is
    early."""
    try:
        with session_scope() as session:
            return renew(session, request_id)
    except Exception as e:  # noqa: BLE001
        log.warning("hub request %s: could not renew its lease: %s", request_id, type(e).__name__)
        return True


def _report_chat_failure(mirror: _Mirror, target: ChatTarget, reason: str) -> None:
    """Never silent (D54): the owner's mirrored message gets a line saying what became of it,
    and #ops hears of it. Both best effort."""
    mirror.post(
        f"I couldn't answer the hub message above ({reason}). It's flagged in #ops; ask again.",
        "_",
    )
    where = f"team-{target.team_slug}" if target.team_slug else "front-office"
    try:
        post_ops(f"GM chat from the hub in #{where}: {reason}.")
    except Exception as e:  # noqa: BLE001
        log.warning("could not post to #ops: %s", type(e).__name__)


# ---- the cycle -----------------------------------------------------------------------------


def run(request: Request, *, key: str | None) -> Result:
    """Verify, then run. A request always ends in a Result, never in an exception."""
    refusal = verify(request, key)
    if refusal is not None:
        return refusal
    try:
        if request.kind == "decision":
            return run_decision(request)
        return run_chat(request)
    except Exception as e:  # noqa: BLE001
        log.error(
            "hub request %s (%s) failed: %s at %s",
            request.id,
            request.kind,
            type(e).__name__,
            _where(e),
        )
        return refuse(
            "error", f"The worker hit an error ({type(e).__name__}) on this request; see its log."
        )


def _record(request_id: int, result: Result) -> bool:
    for attempt in range(1, FINISH_TRIES + 1):
        try:
            with session_scope() as session:
                return finish(session, request_id, result)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "hub request %s: could not record its outcome (%s), try %d of %d",
                request_id,
                type(e).__name__,
                attempt,
                FINISH_TRIES,
            )
            if attempt == FINISH_TRIES:
                raise
            time.sleep(1)
    return False


@contextmanager
def keep_lease(request_id: int, cap_seconds: float) -> Iterator[None]:
    """Keep this request's lease alive for as long as this worker is running it.

    The lease says the worker is alive, not how long a request may take. A chat turn's deadline
    is soft: pydantic_ai runs the GM's sync tools in threads it cannot abandon, so the
    cancellation lands only when the tool in flight returns, and a consult can take minutes. No
    fixed lease fits that. A thread renews the row every LEASE_RENEW_SECONDS until the block ends,
    until the row is no longer `working` (the sweep failed it; a renewal would not bring it back),
    or until `cap_seconds` have passed: a turn that hangs for good must still be swept, and a
    lease renewed forever never runs out. Leaving the block stops the thread and waits briefly
    for it, so a finished request is renewed no further.
    """
    stop = threading.Event()

    def renew_until_stopped() -> None:
        began = time.monotonic()
        while not stop.wait(LEASE_RENEW_SECONDS):
            if time.monotonic() - began >= cap_seconds:
                log.warning(
                    "hub request %s is still running after %d minutes; its lease is no longer "
                    "renewed, so the sweep will fail it",
                    request_id,
                    cap_seconds // 60,
                )
                return
            if not _renew_lease(request_id):
                log.info(
                    "hub request %s is no longer working; its lease is not renewed", request_id
                )
                return

    keeper = threading.Thread(
        target=renew_until_stopped, name=f"hub-lease-{request_id}", daemon=True
    )
    keeper.start()
    try:
        yield
    finally:
        stop.set()
        keeper.join(LEASE_JOIN_SECONDS)


def process_next(kind: str) -> bool:
    """Claim, run and finish the oldest pending request of this kind; False when none waits."""
    key = get_settings().hub_request_key
    register_secret(key)  # a key that reaches a log line is masked
    with session_scope() as session:
        request = claim_next(session, kind)
    if request is None:
        return False
    # The row is ours to keep alive until its outcome is recorded, however long the turn takes.
    cap = RENEW_CAP_SECONDS.get(request.kind, RENEW_CAP_SECONDS["decision"])
    with keep_lease(request.id, cap):
        result = run(request, key=key)
        recorded = _record(request.id, result)
    if recorded:
        log.info("hub request %s (%s): %s, %s", request.id, kind, result.status, result.outcome)
    else:
        log.warning(
            "hub request %s (%s) is no longer working; its result (%s) was discarded",
            request.id,
            kind,
            result.outcome,
        )
    return True


def reclaim_and_report() -> int:
    """Fail requests a dead worker left in `working` and tell #ops; returns how many."""
    with session_scope() as session:
        stuck = reclaim_stuck(session)
    for request_id, kind in stuck:
        advice = (
            "check whether the card is still open before deciding again"
            if kind == "decision"
            else "ask again"
        )
        try:
            post_ops(
                f"Hub request {request_id} ({kind}) was stuck in working and has been failed; "
                f"{advice}."
            )
        except Exception as e:  # noqa: BLE001
            log.warning("could not post to #ops: %s", type(e).__name__)
    return len(stuck)
