"""Owner-facing cards. The ask first, five lines at most, detail in the thread (DOCTRINE)."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime

import httpx

from front_office.chat.surface import (
    ThreadExists,
    create_thread,
    decision_buttons,
    edit_message,
    post_chunks,
    post_message,
)
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.settings import get_settings

log = logging.getLogger(__name__)

CHANNEL_LOG_KEEP = 8


def log_channel_post(channel_id: int | None, text: str, *, role: str = "gm") -> None:
    """Record an owner-facing post so GM chat can see what the owner is replying to.

    Cards and reports are posted outside the chat conversation; without this record the GM
    cannot resolve "that card" or "instead" in the owner's replies.
    """
    if not channel_id:
        return
    try:
        with session_scope() as session:
            key = f"channel_log:{channel_id}"
            entries = list(get_setting(session, key, []))
            entries.append(
                {
                    "at": datetime.now(UTC).astimezone().strftime("%a %b %d %I:%M %p"),
                    "role": role,
                    "text": text[:600],
                }
            )
            set_setting(session, key, entries[-CHANNEL_LOG_KEEP:])
    except Exception:  # noqa: BLE001 - context logging must never break a post
        log.warning("channel log failed for %s", channel_id, exc_info=True)


def channel_id_for(name: str) -> int:
    with session_scope() as session:
        cid = get_setting(session, f"discord:channel:{name}")
    if not cid:
        raise RuntimeError(f"channel {name!r} is not set up; run `fo discord setup`")
    return int(cid)


def post_card_with_thread(
    channel: str, card: str, detail: str, *, role: str, thread_name: str
) -> int:
    """Post a short card to a channel, open a thread on it, put the full detail in the thread."""
    token = get_settings().discord_bot_token
    if not token:
        raise RuntimeError("FO_DISCORD_BOT_TOKEN is not set")
    cid = channel_id_for(channel)
    message_id = post_message(token, cid, card, role=role)
    thread_id = create_thread(token, cid, message_id, thread_name)
    post_chunks(token, thread_id, detail, role=role)
    return message_id


def post_ops(text: str, *, role: str = "ops") -> int | None:
    token = get_settings().discord_bot_token
    if not token:
        return None
    return post_message(token, channel_id_for("ops"), text, role=role)


# The detail thread of the card this thread last posted (`.id`). Per thread: a kickoff card, a
# general-lane card and GM chat can post at the same time.
LAST_THREAD = threading.local()


def post_decision_card(
    channel_id: int,
    card: str,
    detail: str,
    *,
    proposal_id: int,
    version: int,
    role: str,
    thread_name: str,
) -> int:
    """One decision, two buttons, detail in a thread."""
    token = get_settings().discord_bot_token
    if not token:
        raise RuntimeError("FO_DISCORD_BOT_TOKEN is not set")
    # One card per proposal version, even when a failed run posts it again (D59).
    post = {
        "role": role,
        "components": decision_buttons(proposal_id, version),
        "nonce": f"card-{proposal_id}-{version}",
    }
    try:
        message_id = post_message(token, channel_id, card, **post)
    except httpx.TransportError:  # it may have landed: its nonce returns that message (D62)
        message_id = post_message(token, channel_id, card, **post)
    log_channel_post(channel_id, f"[card #{proposal_id}] {card}", role=role)
    thread_id = None
    try:  # the card is out; its detail thread is a bonus, and failing it must not repost it
        thread_id = create_thread(token, channel_id, message_id, thread_name)
        post_chunks(token, thread_id, detail, role=role)
    except ThreadExists:  # a retried card: the first post made the thread and its detail
        thread_id = message_id
    except Exception as e:  # noqa: BLE001
        log.warning("card %s posted, but its detail thread failed: %s", proposal_id, e)
    LAST_THREAD.id = thread_id
    return message_id


def update_card(channel_id: int, message_id: int, content: str, *, role: str = "gm") -> bool:
    token = get_settings().discord_bot_token
    if not token:
        return False
    ok = edit_message(token, channel_id, message_id, content, role=role)
    if ok:
        # Decision and execution outcomes arrive as in-place card edits; log them so GM
        # chat stops telling the owner to tap a card he has already decided.
        log_channel_post(channel_id, f"[card update] {content}", role=role)
    return ok
