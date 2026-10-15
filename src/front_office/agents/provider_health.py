"""When a model provider refuses us outright, say so where the owner will see it (D57).

2026-10-12: the Anthropic API key expired. Every briefing, note, card and chat failed for three
days, the jobs retried and gave up without a word, and the owner learned of it from a chat reply
that said only "ModelHTTPError". A rejected or expired key, a missing permission, an empty balance,
a hit spend limit or a missing model fails every call until a person acts, so each is reported in
#ops with the owner tagged, in the provider's own words and with the fix, again after 1, 2, 4 and
8 hours and then twice a day while it lasts; the first call that works again posts a recovery
note. An hourly key check finds a dead key even when nothing else is running.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text

from front_office.db.session import get_setting, session_scope, set_setting
from front_office.settings import get_settings

log = logging.getLogger(__name__)

BLOCKING = frozenset({"auth", "permission", "billing", "limit", "model"})
# Tag the owner again after 1, 2, 4, 8 hours, then every 12: loud at first, not all night.
ALERT_FIRST, ALERT_MAX = timedelta(hours=1), timedelta(hours=12)
NAMES = {"anthropic": "Anthropic", "openai": "OpenAI"}
WHAT = {
    "auth": "rejected our API key (expired, revoked, or wrong)",
    "permission": "says our API key is not allowed to do this",
    "billing": "says the account is out of credit",
    "limit": "says the account hit its spend or usage limit",
    "model": "does not have the model we asked for",
}
FIX = {
    "anthropic": (
        "console.anthropic.com (API Keys, Billing, Limits), then Render: front-office-worker, "
        "Environment, FO_ANTHROPIC_API_KEY"
    ),
    "openai": (
        "platform.openai.com (API keys, Billing, Limits), then Render: front-office-worker, "
        "Environment, FO_OPENAI_API_KEY"
    ),
}
_KEY_LIKE = re.compile(r"((?:sk|key)[-_][A-Za-z0-9]{0,4})[A-Za-z0-9_\-]{8,}")


@dataclass(frozen=True)
class Fault:
    provider: str
    kind: str  # one of BLOCKING, or rate | server | other
    status: int | None
    message: str

    @property
    def blocking(self) -> bool:
        return self.kind in BLOCKING


def provider_of(model_name: str | None) -> str:
    name = (model_name or "").lower()
    if name.startswith("claude"):
        return "anthropic"
    if name.startswith(("gpt", "o1", "o3", "o4")):
        return "openai"
    return "model"


def _scrub(message: str) -> str:
    return _KEY_LIKE.sub(r"\1…", " ".join(message.split()))[:300]


def _body_message(body: Any) -> str:
    """The provider's own words: Anthropic's error.message, OpenAI's error.message (+ code)."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = str(err.get("message") or err.get("type") or "")
            code = err.get("code") or err.get("type")
            return f"{msg} [{code}]" if code and str(code) not in msg else msg
        if isinstance(err, str):
            return err
        return str(body.get("message") or "")
    return str(body or "")


def classify(exc: BaseException, provider: str | None = None) -> Fault | None:
    """A provider fault from a pydantic-ai ModelHTTPError or an SDK APIStatusError; else None."""
    from pydantic_ai.exceptions import ModelHTTPError

    if isinstance(exc, ModelHTTPError):
        # str() of a ModelHTTPError is its own repr of the body; without a body, say nothing.
        status, body, who = exc.status_code, exc.body, provider or provider_of(exc.model_name)
        message = _scrub(_body_message(body))
    elif isinstance(getattr(exc, "status_code", None), int):
        status, body, who = exc.status_code, getattr(exc, "body", None), provider or "model"
        message = _scrub(_body_message(body) or str(exc))
    else:
        return None
    low = message.lower()
    if status == 401:
        kind = "auth"
    elif status == 403:
        kind = "permission"
    elif status == 404:
        kind = "model"
    elif "credit balance" in low or "insufficient_quota" in low or "billing" in low:
        kind = "billing"
    elif "usage limit" in low or "spend limit" in low or "spending limit" in low:
        kind = "limit"
    elif status == 429:
        kind = "rate"
    elif status >= 500:
        kind = "server"
    else:
        kind = "other"
    return Fault(who, kind, status, message)


def describe(exc: BaseException) -> str | None:
    """One owner-facing line for a model failure, in the provider's words; None if not one."""
    f = classify(exc)
    if f is None:
        return None
    name = NAMES.get(f.provider, "The model service")
    if f.blocking:
        return (
            f"{name} {WHAT[f.kind]} ({_said(f)}). Every AI job is down until "
            "that's fixed; the fix is in #ops."
        )
    return f"{name} returned an error ({_said(f)}). Ask again in a minute."


def _said(f: Fault) -> str:
    return f"{f.status}: {f.message}" if f.message else str(f.status)


def _owner_tag() -> str:
    owner = get_settings().discord_owner_id
    return f"<@{owner}> " if owner else ""


def _post(text_: str) -> None:
    from front_office.chat.cards import post_ops

    try:
        post_ops(text_)
    except Exception as e:  # noqa: BLE001
        log.warning("could not post a provider alert to #ops: %s", e)


def _locked(session, key: str) -> None:
    # Serializes alerting across threads and processes: many jobs fail at once on a dead key.
    session.execute(text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


def note_failure(exc: BaseException, provider: str | None = None) -> Fault | None:
    """Record a provider fault; tag the owner in #ops if it blocks everything. Never raises."""
    f = classify(exc, provider)
    if f is None or not f.blocking:
        return f
    key, now = f"provider_fault:{f.provider}", datetime.now(UTC)
    try:
        with session_scope() as session:
            _locked(session, key)
            prev = get_setting(session, key) or {}
            last, count = prev.get("alerted_at"), int(prev.get("alerts") or 0)
            wait = min(ALERT_FIRST * 2 ** max(0, count - 1), ALERT_MAX)
            due = (
                not last or prev.get("kind") != f.kind or now - datetime.fromisoformat(last) >= wait
            )
            set_setting(
                session,
                key,
                {
                    "kind": f.kind,
                    "status": f.status,
                    "message": f.message,
                    "since": prev.get("since") or now.isoformat(),
                    "alerted_at": now.isoformat() if due else last,
                    "alerts": count + 1 if due else count,
                },
            )
    except Exception as e:  # noqa: BLE001
        log.warning("could not record a provider fault: %s", e)
        return f
    if due:
        name = NAMES.get(f.provider, f.provider)
        _post(
            f"{_owner_tag()}{name} {WHAT[f.kind]} ({_said(f)}). Every "
            f"{name} call fails until this is fixed, so briefings, notes, cards and GM chat "
            f"are down. Fix: {FIX.get(f.provider, 'the provider console')}. Render restarts "
            "the worker when the variable is saved."
        )
    return f


def note_ok(provider: str) -> None:
    """A call to `provider` worked: clear a recorded fault and say so once. Never raises."""
    key = f"provider_fault:{provider}"
    try:
        with session_scope() as session:
            if not get_setting(session, key):
                return
            _locked(session, key)
            prev = get_setting(session, key)
            if not prev:
                return
            set_setting(session, key, None)
    except Exception as e:  # noqa: BLE001
        log.warning("could not clear a provider fault: %s", e)
        return
    since = prev.get("since")
    _post(
        f"{NAMES.get(provider, provider)} is answering again"
        + (f" (down since {since[:16].replace('T', ' ')} UTC)." if since else ".")
    )


def _probe_anthropic(key: str) -> None:
    import anthropic

    anthropic.Anthropic(api_key=key, max_retries=0, timeout=15).models.list(limit=1)


def _probe_openai(key: str) -> None:
    import openai

    openai.OpenAI(api_key=key, max_retries=0, timeout=15).models.list()


class MissingKey(Exception):
    status_code = 401
    body = None


PROBES = {
    "anthropic": ("anthropic_api_key", _probe_anthropic),
    "openai": ("openai_api_key", _probe_openai),
}


def check_providers() -> dict[str, str]:
    """Free key checks (model listing), hourly and at startup: a dead key is found within the
    hour even when no job happens to call the model."""
    settings = get_settings()
    out: dict[str, str] = {}
    for provider, (field, probe) in PROBES.items():
        key = getattr(settings, field)
        try:
            if not key:
                raise MissingKey(f"FO_{field.upper()} is not set")
            probe(key)
        except Exception as e:  # noqa: BLE001
            f = note_failure(e, provider)
            out[provider] = f"{f.kind} ({f.status})" if f else f"unreachable ({type(e).__name__})"
            continue
        note_ok(provider)
        out[provider] = "ok"
    log.info("provider check: %s", out)
    return out
