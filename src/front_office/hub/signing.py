"""Signatures on hub requests (D56): HMAC-SHA256 over a canonical string, lowercase hex.

The key is the UTF-8 bytes of HUB_REQUEST_KEY as written (not decoded from hex). The strings are
the contract with the hub; its tests use the same vectors as ours, so change neither alone:

    decision  v1|decision|{nonce}|{requested_ms}|{proposal_id}|{version}|{decision}
    chat      v1|chat|{nonce}|{requested_ms}|{team_slug or empty}|{sha256 hex of the body}
"""

from __future__ import annotations

import hashlib
import hmac
import uuid


def decision_message(
    nonce: uuid.UUID | str, requested_ms: int, proposal_id: int, version: int, decision: str
) -> str:
    return f"v1|decision|{nonce}|{requested_ms}|{proposal_id}|{version}|{decision}"


def chat_message(
    nonce: uuid.UUID | str, requested_ms: int, team_slug: str | None, body: str
) -> str:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return f"v1|chat|{nonce}|{requested_ms}|{team_slug or ''}|{digest}"


def sign(key: str, message: str) -> str:
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def matches(key: str, message: str, signature: str) -> bool:
    """Constant-time comparison. Bytes, so a non-ASCII signature is a mismatch, not an error."""
    return hmac.compare_digest(sign(key, message).encode("utf-8"), signature.encode("utf-8"))
