"""Owner-facing cards. The ask first, five lines at most, detail in the thread (DOCTRINE)."""

from __future__ import annotations

import asyncio

from front_office.chat.discord_bot import create_thread_on, one_shot
from front_office.chat.surface import post_chunks, post_webhook
from front_office.db.session import get_setting, session_scope
from front_office.secrets_store import Vault, get_secret
from front_office.settings import get_settings


def post_card_with_thread(
    channel: str, card: str, detail: str, *, role: str, thread_name: str
) -> int:
    """Post a short card to a channel, open a thread on it, put the full detail in the thread."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    with session_scope() as session:
        url = get_secret(session, vault, f"discord:webhook:{channel}")
        channel_id = get_setting(session, f"discord:channel:{channel}")
    if not url or not channel_id:
        raise RuntimeError(f"channel {channel!r} is not set up; run `fo discord setup`")
    message_id = post_webhook(url, card, role=role)
    thread_holder: dict[str, int] = {}

    async def action(bot) -> None:
        thread_holder["id"] = await create_thread_on(bot, int(channel_id), message_id, thread_name)

    asyncio.run(one_shot(settings, action))
    post_chunks(url, detail, role=role, thread_id=thread_holder["id"])
    return message_id
