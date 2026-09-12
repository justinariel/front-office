"""Import a browser HAR of ESPN write requests, strip credentials, and save sanitized templates.

The HAR stays in captures/ (gitignored). What gets written under templates/ carries no cookies,
no SWID, and no espn_s2, and is safe to commit.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from front_office.redaction import redact

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
DROP_HEADERS = {"cookie", "set-cookie", "authorization", "content-length", "host", ":authority"}
SWID_RE = re.compile(r"\{[0-9A-Fa-f-]{36}\}")


def _headers(entries: list[dict[str, Any]]) -> dict[str, str]:
    return {
        h["name"].lower(): h["value"]
        for h in entries
        if h.get("name", "").lower() not in DROP_HEADERS and not h.get("name", "").startswith(":")
    }


def _json_or_text(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def sanitize(obj: Any) -> Any:
    """Replace any SWID-shaped value anywhere in a structure with a placeholder."""
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    if isinstance(obj, str):
        return redact(SWID_RE.sub("{SWID}", obj))
    return obj


def extract_writes(har: dict[str, Any], host_filter: str = "espn.com") -> list[dict[str, Any]]:
    out = []
    for entry in har.get("log", {}).get("entries", []):
        req = entry.get("request", {})
        method = req.get("method", "").upper()
        url = req.get("url", "")
        if method not in WRITE_METHODS or host_filter not in url:
            continue
        parts = urlsplit(url)
        resp = entry.get("response", {})
        out.append(
            sanitize(
                {
                    "method": method,
                    "host": parts.netloc,
                    "path": parts.path,
                    "query": parts.query,
                    "request_headers": _headers(req.get("headers", [])),
                    "request_body": _json_or_text((req.get("postData") or {}).get("text")),
                    "response_status": resp.get("status"),
                    "response_headers": _headers(resp.get("headers", [])),
                    "response_body": _json_or_text((resp.get("content") or {}).get("text")),
                    "started": entry.get("startedDateTime"),
                    "time_ms": entry.get("time"),
                }
            )
        )
    return out


def import_har(har_path: Path, out_dir: Path, name: str) -> list[Path]:
    har = json.loads(har_path.read_text())
    writes = extract_writes(har)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for i, w in enumerate(writes, 1):
        p = out_dir / f"{name}-{i:02d}.json"
        p.write_text(json.dumps(w, indent=2, sort_keys=True))
        written.append(p)
    return written


def describe(w: dict[str, Any]) -> str:
    body = w.get("request_body")
    body_desc = ""
    if isinstance(body, dict):
        keys = ", ".join(sorted(body))
        body_desc = f" body keys: {keys}"
        items = body.get("items")
        if isinstance(items, list):
            body_desc += f"; {len(items)} item(s): " + ", ".join(
                (
                    f"{it.get('type')}({it.get('playerId')}: "
                    f"{it.get('fromLineupSlotId')}->{it.get('toLineupSlotId')})"
                )
                if isinstance(it, dict)
                else str(it)
                for it in items
            )
    return f"{w['method']} {w['host']}{w['path']} -> {w.get('response_status')}{body_desc}"
