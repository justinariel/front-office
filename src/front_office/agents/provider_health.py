"""When a model provider refuses us outright, say so where the owner will see it (D57).

2026-10-12: the Anthropic API key expired. Every briefing, note, card and chat failed for three
days, the jobs retried and gave up without a word, and the owner learned of it from a chat reply
that said only "ModelHTTPError". A rejected or expired key, a missing permission, an empty balance,
a hit spend limit, a disabled account or a missing model fails every call until a person acts, so
each is reported in #ops with the owner tagged, in the provider's own words and with the fix, again
after 1, 2, 4 and 8 hours and then twice a day while it lasts. Only a call that proves the fault
gone clears it and posts a recovery note: the hourly key check proves a key is accepted, not that
the account has credit or the model exists, so it clears only what it can see.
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

BLOCKING = frozenset({"auth", "permission", "billing", "limit", "model", "account"})
# What a successful key check (a model listing) disproves: the key is accepted, nothing more.
PROBE_PROVES = frozenset({"auth"})
# Faults about one model: a call that worked on another model says nothing about them.
PER_MODEL = frozenset({"model", "permission"})
# Tag the owner again after 1, 2, 4, 8 hours, then every 12: loud at first, not all night.
ALERT_FIRST, ALERT_MAX = timedelta(hours=1), timedelta(hours=12)
NAMES = {"anthropic": "Anthropic", "openai": "OpenAI"}
WHAT = {
    "auth": "rejected our API key (expired, revoked, or wrong)",
    "permission": "says our API key is not allowed to do this",
    "billing": "says the account is out of credit",
    "limit": "says the account hit its spend or usage limit",
    "model": "does not have the model we asked for",
    "account": "says the account or organization is disabled",
}
# What stops when each provider does (ROLE_MODELS in agents/base.py).
IMPACT = {
    "anthropic": (
        "briefings, GM notes, Personnel cards, lineup explanations, game updates, injury "
        "research and GM chat"
    ),
    "openai": "news triage and the Reviewer's second opinions on cards, trades and cross-checks",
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
# The provider's words for each fault; watchdog/check.py keeps the same list so that what it
# leaves to these alerts is exactly what they cover (a test holds the two together).
BILLING_WORDS = ("credit balance", "insufficient_quota", "billing")
LIMIT_WORDS = ("usage limit", "spend limit", "spending limit")
_DISABLED = (
    "account_deactivated",
    "account has been deactivated",
    "account has been disabled",
    "account is disabled",
    "organization has been disabled",
    "organization is disabled",
    "organization has been deactivated",
)


@dataclass(frozen=True)
class Fault:
    provider: str
    kind: str  # one of BLOCKING, or rate | server | other
    status: int | None
    message: str
    model: str | None = None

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
    """The provider's own words, from Anthropic's {"error": {...}} or the bare error object the
    OpenAI SDK hands over ({"message", "type", "code"}), with the code when it adds something."""
    if not isinstance(body, dict):
        return str(body or "")
    err = body.get("error")
    if isinstance(err, str):
        return err
    if not isinstance(err, dict):
        err = body
    msg = str(err.get("message") or err.get("type") or "")
    code = err.get("code") or err.get("type")
    return f"{msg} [{code}]" if code and str(code) not in msg else msg


def classify(exc: BaseException, provider: str | None = None) -> Fault | None:
    """A provider fault from a pydantic-ai ModelHTTPError or an SDK APIStatusError; else None.

    The model named in the error decides whose fault it is, before `provider`: a GM chat (an
    Anthropic call) can fail on an OpenAI error raised by a tool it ran."""
    from pydantic_ai.exceptions import ModelHTTPError

    if isinstance(exc, ModelHTTPError):
        # str() of a ModelHTTPError is its own repr of the body; without a body, say nothing.
        model = exc.model_name or None
        named = provider_of(model)
        status, who = exc.status_code, named if named != "model" else provider or named
        message = _scrub(_body_message(exc.body))
    elif isinstance(getattr(exc, "status_code", None), int):
        model, status, who = None, exc.status_code, provider or "model"
        message = _scrub(_body_message(getattr(exc, "body", None)) or str(exc))
    else:
        return None
    low = message.lower()
    if any(p in low for p in _DISABLED):
        kind = "account"
    elif status == 401:
        kind = "auth"
    elif status == 403:
        kind = "permission"
    elif status == 404:
        kind = "model"
    elif any(w in low for w in BILLING_WORDS):
        kind = "billing"
    elif any(w in low for w in LIMIT_WORDS):
        kind = "limit"
    elif status == 429:
        kind = "rate"
    elif status >= 500:
        kind = "server"
    else:
        kind = "other"
    return Fault(who, kind, status, message, model)


def _impact(provider: str) -> str:
    return IMPACT.get(provider, "the jobs that use it")


def describe(exc: BaseException) -> str | None:
    """One owner-facing line for a model failure, in the provider's words; None if not one.
    Short enough for the hub's 300-character message, the fix included."""
    try:
        f = classify(exc)
        if f is None:
            return None
        name = NAMES.get(f.provider, "The model service")
        if f.blocking:
            if f.kind in PER_MODEL and f.model:
                every = f"Every call to {f.model} fails"
            else:
                every = f"Every {name} job is down" if f.provider in NAMES else "Every job on it"
            return (
                f"{name} {WHAT[f.kind]} ({_said(f, 100)}). {every} until that's fixed; the fix "
                "is in #ops."
            )
        return f"{name} returned an error ({_said(f, 150)}). Ask again in a minute."
    except Exception:  # noqa: BLE001 - a reply that explains nothing beats no reply
        log.exception("could not describe a model failure")
        return None


def _said(f: Fault, limit: int | None = None) -> str:
    msg = f.message
    if limit and len(msg) > limit:
        msg = msg[: limit - 1] + "…"
    return f"{f.status}: {msg}" if msg else str(f.status)


def _owner_tag() -> str:
    owner = get_settings().discord_owner_id
    return f"<@{owner}> " if owner else ""


def _post(text_: str) -> bool:
    from front_office.chat.cards import post_ops

    try:
        return post_ops(text_) is not None
    except Exception as e:  # noqa: BLE001
        log.warning("could not post a provider alert to #ops: %s", e)
        return False


def _locked(session, key: str) -> None:
    # Serializes alerting across threads and processes: many jobs fail at once on a dead key.
    session.execute(text("select pg_advisory_xact_lock(hashtext(:k))"), {"k": key})


def _unsend(key: str, alerted_at: str, prev: dict) -> None:
    """The alert was recorded as sent but never reached #ops: mark it unsent, so the next failure
    tries again instead of waiting out the backoff (or a backoff left from another kind)."""
    try:
        with session_scope() as session:
            _locked(session, key)
            state = get_setting(session, key)
            if not state or state.get("alerted_at") != alerted_at:
                return  # cleared, or another alert went out since
            state["alerted_at"] = None
            state["alerts"] = int(prev.get("alerts") or 0)
            set_setting(session, key, state)
    except Exception as e:  # noqa: BLE001
        log.warning("could not roll back an unsent provider alert: %s", e)


def _fix(f: Fault) -> str:
    if f.kind == "model":
        return (
            "set a model the account has in ROLE_MODELS or ROLE_FALLBACKS "
            f"(src/front_office/agents/base.py; {FIX.get(f.provider, 'the provider console')})"
        )
    return FIX.get(f.provider, "the provider console")


def _roles_on(model: str) -> tuple[list[str], list[str]]:
    """The roles that run on `model`, as their model and as their fallback."""
    from front_office.agents.base import ROLE_FALLBACKS, ROLE_MODELS

    def on(table: dict[str, str]) -> list[str]:
        return [role for role, spec in table.items() if _same_model(spec.split(":", 1)[1], model)]

    return on(ROLE_MODELS), on(ROLE_FALLBACKS)


def _what_stops(f: Fault, name: str) -> str:
    if f.kind in PER_MODEL and f.model:
        primary, fallback = _roles_on(f.model)
        uses = [f"the model for {', '.join(primary)}"] if primary else []
        uses += [f"the fallback for {', '.join(fallback)}"] if fallback else []
        return (
            f"Every call to {f.model} fails until this is fixed; it is "
            f"{' and '.join(uses) or 'not set for any role now'}"
        )
    return f"Every {name} call fails until this is fixed, so {_impact(f.provider)} are down"


def note_failure(
    exc: BaseException, provider: str | None = None, *, via_probe: bool = False
) -> Fault | None:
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
            changed = prev.get("kind") != f.kind
            due = not last or changed or now - datetime.fromisoformat(last) >= wait
            set_setting(
                session,
                key,
                {
                    "kind": f.kind,
                    "status": f.status,
                    "message": f.message,
                    "model": f.model,
                    # Once a real call has hit it, a key check that passes cannot clear it.
                    "via_probe": via_probe and (changed or bool(prev.get("via_probe", True))),
                    "since": prev.get("since") or now.isoformat(),
                    "last_failed_at": now.isoformat(),
                    "alerted_at": now.isoformat() if due else last,
                    "alerts": count + 1 if due else count,
                },
            )
    except Exception as e:  # noqa: BLE001
        log.warning("could not record a provider fault: %s", e)
        return f
    if due:
        name = NAMES.get(f.provider, f.provider)
        sent = _post(
            f"{_owner_tag()}{name} {WHAT[f.kind]} ({_said(f)}). {_what_stops(f, name)}. Fix: "
            f"{_fix(f)}. Render restarts the worker when a variable is saved."
        )
        if not sent:
            _unsend(key, now.isoformat(), prev)
    return f


_SNAPSHOT = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")


def _same_model(a: str | None, b: str | None) -> bool:
    """The same model, allowing only the dated snapshot suffix a served name can carry: a fallback
    (claude-sonnet-5) is a prefix of its primary (claude-sonnet-5-5) and is not the same model."""
    return bool(a and b) and _SNAPSHOT.sub("", a) == _SNAPSHOT.sub("", b)


def _configured(model: str) -> bool:
    return any(_roles_on(model))


def _disproves(prev: dict, *, model: str | None, started: datetime | None, probe: bool) -> bool:
    """Whether a call that worked shows the recorded fault is gone."""
    last = prev.get("last_failed_at")
    if started is not None and last and started <= datetime.fromisoformat(last):
        return False  # it began before the latest failure, so it may have beaten the fault
    per_model = prev.get("kind") in PER_MODEL and prev.get("model")
    if per_model and not _configured(prev["model"]):
        return True  # the fix the alert gives: no role is set to that model any more
    if probe:
        return prev.get("kind") in PROBE_PROVES or bool(prev.get("via_probe"))
    if per_model:
        return _same_model(model, prev["model"])
    return True


def note_ok(
    provider: str,
    *,
    model: str | None = None,
    started: datetime | None = None,
    probe: bool = False,
) -> None:
    """A call to `provider` worked: clear a recorded fault it disproves and say so once. Never
    raises. `started` is when the call began; `probe` marks the key check."""
    key = f"provider_fault:{provider}"
    try:
        with session_scope() as session:
            if not get_setting(session, key):
                return
            _locked(session, key)
            prev = get_setting(session, key)
            if not prev or not _disproves(prev, model=model, started=started, probe=probe):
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

    with anthropic.Anthropic(api_key=key, max_retries=0, timeout=15) as client:
        client.models.list(limit=1)


def _probe_openai(key: str) -> None:
    import openai

    with openai.OpenAI(api_key=key, max_retries=0, timeout=15) as client:
        client.models.list()


class MissingKey(Exception):
    status_code = 401
    body = None


PROBES = {
    "anthropic": ("anthropic_api_key", _probe_anthropic),
    "openai": ("openai_api_key", _probe_openai),
}


def check_providers() -> dict[str, str]:
    """Free key checks (model listing), hourly and a minute after start: a dead key is found
    within the hour even when no job happens to call the model. A key that is accepted proves
    nothing about credit, limits or models, so "key ok" clears only a rejected key."""
    settings = get_settings()
    out: dict[str, str] = {}
    for provider, (field, probe) in PROBES.items():
        key = getattr(settings, field)
        started = datetime.now(UTC)
        try:
            if not key:
                raise MissingKey(f"FO_{field.upper()} is not set")
            probe(key)
        except Exception as e:  # noqa: BLE001
            f = note_failure(e, provider, via_probe=True)
            out[provider] = f"{f.kind} ({f.status})" if f else f"unreachable ({type(e).__name__})"
            continue
        note_ok(provider, started=started, probe=True)
        out[provider] = "key ok"
    log.info("provider check: %s", out)
    return out
