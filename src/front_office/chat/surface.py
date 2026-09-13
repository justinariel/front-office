"""ChatSurface: the small interface the rest of the system talks to. Discord implements it."""

from __future__ import annotations

import logging
import time

import httpx

from front_office.chat.personas import PERSONAS

log = logging.getLogger(__name__)


def post_webhook(
    url: str,
    content: str,
    *,
    role: str = "ops",
    embeds: list[dict] | None = None,
    thread_id: int | None = None,
) -> int:
    """Post through a channel webhook and return the message id.

    Works without the gateway, which is why the watchdog uses it too.
    """
    body: dict = {"content": content[:1900], "username": PERSONAS.get(role, role)}
    if embeds:
        body["embeds"] = embeds
    params: dict = {"wait": "true"}
    if thread_id:
        params["thread_id"] = str(thread_id)
    for attempt in range(4):
        r = httpx.post(url, json=body, params=params, timeout=15)
        if r.status_code == 429 and attempt < 3:
            try:
                wait = float(r.json().get("retry_after", 2))
            except ValueError:
                wait = 2.0 * (attempt + 1)
            time.sleep(min(wait, 10))
            continue
        break
    if r.status_code >= 300:
        raise RuntimeError(f"webhook post failed: {r.status_code} {r.text[:120]}")
    return int(r.json()["id"])


def delete_webhook_message(url: str, message_id: int) -> bool:
    r = httpx.delete(f"{url}/messages/{message_id}", timeout=15)
    return r.status_code in (204, 404)


def webhook_id(url: str) -> int:
    return int(url.rstrip("/").split("/webhooks/")[1].split("/")[0])


def post_chunks(
    url: str, text: str, *, role: str = "ops", limit: int = 1900, thread_id: int | None = None
) -> int:
    """Post long Markdown as several messages, splitting on blank lines."""
    chunks: list[str] = []
    current = ""
    for para in text.split("\n\n"):
        candidate = (current + "\n\n" + para) if current else para
        if len(candidate) > limit and current:
            chunks.append(current)
            current = para
        else:
            current = candidate
    if current:
        chunks.append(current)
    for chunk in chunks:
        post_webhook(url, chunk, role=role, thread_id=thread_id)
    return len(chunks)
