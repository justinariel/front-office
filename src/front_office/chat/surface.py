"""ChatSurface: post, thread, delete through Discord's bot API. Webhooks are only a fallback.

Discord's edge rate-limits webhook posts from shared cloud IP ranges (Cloudflare 429 HTML pages),
which we hit from Render on day one. Bot-authenticated routes are not affected.
"""

from __future__ import annotations

import logging
import time

import httpx

from front_office.chat.personas import PERSONAS

log = logging.getLogger(__name__)

API = "https://discord.com/api/v10"


def _request(token: str, method: str, path: str, **kwargs) -> httpx.Response:
    headers = {"Authorization": f"Bot {token}", "User-Agent": "FrontOffice (front-office, 0.1)"}
    for attempt in range(5):
        r = httpx.request(method, f"{API}{path}", headers=headers, timeout=15, **kwargs)
        if r.status_code == 429 and attempt < 4:
            try:
                wait = float(r.json().get("retry_after", 1.5))
            except ValueError:
                wait = 2.0 * (attempt + 1)
            time.sleep(min(wait, 15))
            continue
        return r
    return r


def _persona(role: str, content: str) -> str:
    name = PERSONAS.get(role, role)
    return (f"**{name}**\n{content}" if name else content)[:2000]


def post_message(
    token: str,
    channel_id: int,
    content: str,
    *,
    role: str = "ops",
    components: list[dict] | None = None,
    nonce: str | None = None,
) -> int:
    """`nonce` (25 characters at most) makes a repeat of the same post within a few minutes
    return the first message instead of creating a second, so a retried card is not doubled."""
    body: dict = {"content": _persona(role, content)}
    if components:
        body["components"] = components
    if nonce:
        body["nonce"] = nonce[:25]
        body["enforce_nonce"] = True
    r = _request(token, "POST", f"/channels/{channel_id}/messages", json=body)
    if r.status_code >= 300:
        raise RuntimeError(f"discord post failed: {r.status_code} {r.text[:120]}")
    return int(r.json()["id"])


def edit_message(
    token: str,
    channel_id: int,
    message_id: int,
    content: str,
    *,
    role: str = "gm",
    clear_buttons: bool = True,
) -> bool:
    body: dict = {"content": _persona(role, content)}
    if clear_buttons:
        body["components"] = []
    r = _request(token, "PATCH", f"/channels/{channel_id}/messages/{message_id}", json=body)
    return r.status_code < 300


def decision_buttons(proposal_id: int, version: int) -> list[dict]:
    approve = {
        "type": 2,
        "style": 3,
        "label": "Approve & Execute",
        "custom_id": f"approve:{proposal_id}:{version}",
    }
    reject = {
        "type": 2,
        "style": 4,
        "label": "Reject",
        "custom_id": f"reject:{proposal_id}:{version}",
    }
    return [{"type": 1, "components": [approve, reject]}]


class ThreadExists(RuntimeError):
    """The message already has its thread: an earlier post of the same card (a nonce repeat)
    made it. A thread started from a message has the message's id."""


def create_thread(token: str, channel_id: int, message_id: int, name: str) -> int:
    r = _request(
        token,
        "POST",
        f"/channels/{channel_id}/messages/{message_id}/threads",
        json={"name": name[:100], "auto_archive_duration": 1440},
    )
    if r.status_code == 400 and "160004" in r.text:
        raise ThreadExists(f"message {message_id} already has a thread")
    if r.status_code >= 300:
        raise RuntimeError(f"discord thread failed: {r.status_code} {r.text[:120]}")
    return int(r.json()["id"])


def post_chunks(
    token: str, channel_id: int, text: str, *, role: str = "ops", limit: int = 1900
) -> int:
    """Post long Markdown as several messages, splitting on blank lines. Works for threads too."""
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
    for i, chunk in enumerate(chunks):
        post_message(token, channel_id, chunk, role=role) if i == 0 else post_message(
            token, channel_id, chunk, role="_"
        )
    return len(chunks)


def chunk_text(text: str, limit: int = 1900) -> list[str]:
    """Split a reply into Discord messages: none blank, none over `limit` (Discord: 2000).

    Paragraphs pack together; a paragraph over the limit splits at its last line break, then
    its last space, then hard at the limit. Blank input gives [] so the caller can say so.
    """
    out: list[str] = []
    cur = ""
    for para in (text or "").split("\n\n"):
        for piece in _split_long(para, limit):
            cand = f"{cur}\n\n{piece}" if cur else piece
            if len(cand) > limit:
                out.append(cur)
                cur = piece
            else:
                cur = cand
    out.append(cur)
    return [c for c in out if c.strip()]


def _split_long(para: str, limit: int) -> list[str]:
    pieces: list[str] = []
    while len(para) > limit:
        cut = para.rfind("\n", 0, limit + 1)
        if cut <= 0:
            cut = para.rfind(" ", 0, limit + 1)
        if cut <= 0:
            pieces.append(para[:limit])
            para = para[limit:]
        else:
            pieces.append(para[:cut])
            para = para[cut + 1 :]
    pieces.append(para)
    return pieces


def own_message_ids(token: str, channel_id: int, bot_user_id: int, limit: int = 50) -> list[int]:
    r = _request(token, "GET", f"/channels/{channel_id}/messages", params={"limit": limit})
    if r.status_code >= 300:
        raise RuntimeError(f"discord history failed: {r.status_code}")
    return [
        int(m["id"])
        for m in r.json()
        if int(m["author"]["id"]) == bot_user_id or m.get("webhook_id")
    ]


def delete_message(token: str, channel_id: int, message_id: int) -> bool:
    r = _request(token, "DELETE", f"/channels/{channel_id}/messages/{message_id}")
    return r.status_code in (204, 404)


def bot_user_id(token: str) -> int:
    r = _request(token, "GET", "/users/@me")
    r.raise_for_status()
    return int(r.json()["id"])


# --- webhook fallback (local only; unreliable from cloud IP ranges) ---------


def post_webhook(url: str, content: str, *, role: str = "ops", thread_id: int | None = None) -> int:
    body = {"content": content[:1900], "username": PERSONAS.get(role, role)}
    params: dict = {"wait": "true"}
    if thread_id:
        params["thread_id"] = str(thread_id)
    r = httpx.post(url, json=body, params=params, timeout=15)
    if r.status_code >= 300:
        raise RuntimeError(f"webhook post failed: {r.status_code} {r.text[:120]}")
    return int(r.json()["id"])


def webhook_id(url: str) -> int:
    return int(url.rstrip("/").split("/webhooks/")[1].split("/")[0])
