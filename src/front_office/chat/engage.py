"""When does an owner message go to the GM? Pure logic so it can be tested without Discord."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Incoming:
    author_id: int
    content: str
    channel_name: str | None
    is_thread: bool
    thread_owner_is_bot: bool
    mentions_bot: bool
    replies_to_bot: bool


def should_engage(msg: Incoming, owner_id: int) -> bool:
    if msg.author_id != owner_id or not msg.content.strip():
        return False
    if msg.content.startswith("!"):
        return False
    if msg.mentions_bot or msg.replies_to_bot:
        return True
    if msg.is_thread and msg.thread_owner_is_bot:
        return True
    return msg.channel_name in ("front-office",) or (msg.channel_name or "").startswith("team-")
