"""Terms hash: what an approval is bound to (DESIGN 11.1)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any


def canonical_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = ("type", "player_id", "from_slot", "to_slot", "bid")
    return sorted(
        ({k: it.get(k) for k in keys if it.get(k) is not None} for it in items),
        key=lambda d: (d.get("player_id", 0), d.get("from_slot", 0), d.get("to_slot", 0)),
    )


def terms_hash(
    team_id: int,
    scoring_period: int,
    items: list[dict[str, Any]],
    version: int,
    expires_at: datetime,
) -> str:
    payload = {
        "team_id": team_id,
        "scoring_period": scoring_period,
        "items": canonical_items(items),
        "version": version,
        "expires_at": expires_at.isoformat(),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
