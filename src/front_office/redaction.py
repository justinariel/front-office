"""Keep cookies and tokens out of logs. Registered values and known shapes are masked."""

from __future__ import annotations

import logging
import re

_SECRETS: set[str] = set()
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\{[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}"
        ),
        "[redacted-swid]",
    ),
    (re.compile(r"(espn_s2=)[^;&\s\"']+"), r"\1[redacted]"),
    (re.compile(r"(SWID=)[^;&\s\"']+"), r"\1[redacted]"),
    (re.compile(r"(Bot )[A-Za-z0-9._-]{20,}"), r"\1[redacted]"),
]

REDACTED = "[redacted]"


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        _SECRETS.add(value)


def clear_registered_secrets() -> None:
    _SECRETS.clear()


def redact(text: str) -> str:
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.msg))
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: (redact(v) if isinstance(v, str) else v) for k, v in record.args.items()
                }
            else:
                record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        return True


def configure_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not any(isinstance(f, RedactingFilter) for f in root.filters):
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        root.addFilter(RedactingFilter())
        for handler in root.handlers:
            handler.addFilter(RedactingFilter())
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("discord").setLevel(logging.ERROR)
    logging.getLogger("discord.client").setLevel(logging.ERROR)
    # Connect, RESUMED, session-invalidated and "heartbeat blocked" lines: the only record
    # of a bot that is up but deaf.
    logging.getLogger("discord.gateway").setLevel(logging.INFO)
