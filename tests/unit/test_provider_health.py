"""A dead model key is loud (D57). 2026-10-12: the Anthropic key expired and every AI job failed
for three days without a word; the owner saw only "ModelHTTPError" in a chat reply."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx2
import pytest
from pydantic_ai.exceptions import ModelHTTPError
from sqlalchemy import text

from front_office.agents import provider_health as ph

EXPIRED = {
    "type": "error",
    "error": {"type": "authentication_error", "message": "invalid x-api-key"},
}


def _err(status, body, model="claude-sonnet-5-5"):
    return ModelHTTPError(status, model, body=body)


@pytest.mark.parametrize(
    ("status", "body", "kind", "blocking"),
    [
        (401, EXPIRED, "auth", True),
        (
            403,
            {"error": {"type": "permission_error", "message": "not allowed"}},
            "permission",
            True,
        ),
        (404, {"error": {"type": "not_found_error", "message": "model: x"}}, "model", True),
        (
            400,
            {"error": {"message": "Your credit balance is too low to access the Anthropic API."}},
            "billing",
            True,
        ),
        (
            400,
            {"error": {"message": "You have reached your specified API usage limits."}},
            "limit",
            True,
        ),
        (429, {"error": {"type": "rate_limit_error", "message": "slow down"}}, "rate", False),
        (529, {"error": {"type": "overloaded_error", "message": "Overloaded"}}, "server", False),
        (400, {"error": {"type": "invalid_request_error", "message": "bad"}}, "other", False),
    ],
)
def test_classify_reads_the_status_and_the_providers_words(status, body, kind, blocking):
    f = ph.classify(_err(status, body))
    assert (f.provider, f.kind, f.blocking) == ("anthropic", kind, blocking)
    assert f.message


def test_openai_out_of_quota_is_billing_not_a_rate_limit():
    body = {"error": {"message": "You exceeded your current quota", "code": "insufficient_quota"}}
    f = ph.classify(_err(429, body, model="gpt-6-luna"))
    assert (f.provider, f.kind) == ("openai", "billing")


def test_messages_never_carry_a_key():
    body = {"error": {"message": "invalid x-api-key sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv"}}
    f = ph.classify(_err(401, body))
    assert "AbCdEfGh" not in f.message and "sk-ant" in f.message


def test_the_owner_reads_the_reason_and_the_fix():
    line = ph.describe(_err(401, EXPIRED))
    assert "Anthropic rejected our API key" in line and "invalid x-api-key" in line
    assert ph.describe(RuntimeError("x")) is None


def test_a_real_sdk_auth_error_is_classified():
    import anthropic

    def handler(request):
        return httpx2.Response(401, json=EXPIRED)

    client = anthropic.Anthropic(
        api_key="k",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    with pytest.raises(anthropic.APIStatusError) as caught:
        client.models.list(limit=1)
    f = ph.classify(caught.value, "anthropic")
    assert (f.kind, f.status) == ("auth", 401) and "invalid x-api-key" in f.message


def _clear_faults():
    from front_office.db.session import session_scope

    with session_scope() as s:
        s.execute(text("delete from settings where key like 'provider_fault:%'"))


@pytest.fixture
def alerts(engine, monkeypatch):
    posts: list[str] = []
    monkeypatch.setattr(ph, "_post", posts.append)
    monkeypatch.setattr(ph, "_owner_tag", lambda: "<@7> ")
    _clear_faults()  # other tests drive real model errors through run_recorded and chat
    yield posts
    _clear_faults()


def test_a_dead_key_tags_the_owner_once_an_hour_then_says_when_it_is_back(alerts):
    from front_office.db.session import get_setting, session_scope

    for _ in range(5):  # every job fails on the same dead key
        ph.note_failure(_err(401, EXPIRED))
    assert len(alerts) == 1
    assert alerts[0].startswith("<@7> Anthropic rejected our API key")
    assert "FO_ANTHROPIC_API_KEY" in alerts[0] and "invalid x-api-key" in alerts[0]

    from front_office.db.session import set_setting

    def age_last_alert(by):
        with session_scope() as s:
            state = get_setting(s, "provider_fault:anthropic")
            state["alerted_at"] = (datetime.now(UTC) - by).isoformat()
            set_setting(s, "provider_fault:anthropic", state)

    age_last_alert(timedelta(hours=1, minutes=1))  # an hour on: remind the owner
    ph.note_failure(_err(401, EXPIRED))
    assert len(alerts) == 2
    age_last_alert(timedelta(hours=1, minutes=1))  # the next reminder waits two hours
    ph.note_failure(_err(401, EXPIRED))
    assert len(alerts) == 2
    age_last_alert(timedelta(hours=2, minutes=1))
    ph.note_failure(_err(401, EXPIRED))
    assert len(alerts) == 3

    ph.note_ok("anthropic")
    ph.note_ok("anthropic")
    assert len(alerts) == 4 and alerts[3].startswith("Anthropic is answering again")


def test_transient_errors_alert_nobody(alerts):
    ph.note_failure(_err(529, {"error": {"type": "overloaded_error", "message": "Overloaded"}}))
    ph.note_failure(_err(429, {"error": {"type": "rate_limit_error", "message": "slow"}}))
    ph.note_ok("anthropic")
    assert alerts == []


def test_the_hourly_check_flags_a_dead_or_missing_key(alerts, monkeypatch):
    calls = []

    def dead(key):
        calls.append(key)
        raise ModelHTTPError(401, "claude", body=EXPIRED)

    monkeypatch.setattr(
        ph, "PROBES", {"anthropic": ("anthropic_api_key", dead), "openai": ("openai_api_key", dead)}
    )
    monkeypatch.setattr(
        ph, "get_settings", lambda: SimpleNamespace(anthropic_api_key="old", openai_api_key=None)
    )
    out = ph.check_providers()
    assert out == {"anthropic": "auth (401)", "openai": "auth (401)"}
    assert calls == ["old"], "a missing key is reported without calling anyone"
    assert any("FO_OPENAI_API_KEY is not set" in a for a in alerts)


def test_run_recorded_reports_a_dead_key_and_still_raises(monkeypatch):
    from front_office.agents import base

    seen = []
    monkeypatch.setattr(base, "note_failure", lambda e, p: seen.append((e.status_code, p)))

    class Dead:
        output_type = str

        def run_sync(self, *a, **k):
            raise _err(401, EXPIRED)

    with pytest.raises(ModelHTTPError):
        base.run_recorded(
            "personnel",
            Dead(),
            "x",
            team_id=None,
            stage=None,
            prompt_hash="h",
            input_ref=None,
        )
    assert seen == [(401, "anthropic")]


def test_hub_chat_failure_names_the_reason():
    from front_office.hub.process import _chat_failure

    assert "rejected our API key" in _chat_failure(_err(401, EXPIRED), cancelled=False)
