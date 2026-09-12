"""ChatSurface: the small interface the rest of the system talks to. Discord implements it."""

from __future__ import annotations

import logging

import httpx

from front_office.chat.personas import PERSONAS

log = logging.getLogger(__name__)


def post_webhook(
    url: str, content: str, *, role: str = "ops", embeds: list[dict] | None = None
) -> None:
    """Post through a channel webhook.

    Works without the gateway, which is why the watchdog uses it too.
    """
    body: dict = {"content": content[:1900], "username": PERSONAS.get(role, role)}
    if embeds:
        body["embeds"] = embeds
    r = httpx.post(url, json=body, timeout=15)
    if r.status_code >= 300:
        raise RuntimeError(f"webhook post failed: {r.status_code} {r.text[:200]}")
