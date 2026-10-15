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
from front_office.db.session import get_setting as get_setting_
from front_office.db.session import session_scope as session_scope_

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
    # The OpenAI SDK hands pydantic-ai the bare error object, not {"error": {...}}.
    bare = {"message": "You exceeded your current quota", "type": "x", "code": "insufficient_quota"}
    f = ph.classify(_err(429, bare, model="gpt-6-luna"))
    assert f.kind == "billing" and f.message.startswith("You exceeded your current quota")


def test_a_disabled_account_blocks_everything():
    body = {
        "error": {
            "type": "invalid_request_error",
            "message": "This organization has been disabled.",
        }
    }
    f = ph.classify(_err(400, body))
    assert (f.kind, f.blocking) == ("account", True)
    f = ph.classify(
        _err(401, {"error": {"message": "x", "code": "account_deactivated"}}, "gpt-6-luna")
    )
    assert (f.provider, f.kind) == ("openai", "account")


def test_the_model_in_the_error_says_whose_fault_it_is():
    # A GM chat runs on Anthropic; a tool it calls can fail on OpenAI (the Reviewer).
    f = ph.classify(
        _err(401, {"error": {"message": "Incorrect API key"}}, "gpt-6.1-sol"), "anthropic"
    )
    assert (f.provider, f.model) == ("openai", "gpt-6.1-sol")


def test_messages_never_carry_a_key():
    body = {"error": {"message": "invalid x-api-key sk-ant-api03-AbCdEfGhIjKlMnOpQrStUv"}}
    f = ph.classify(_err(401, body))
    assert "AbCdEfGh" not in f.message and "sk-ant" in f.message


def test_the_owner_reads_the_reason_and_the_fix():
    line = ph.describe(_err(401, EXPIRED))
    assert "Anthropic rejected our API key" in line and "invalid x-api-key" in line
    assert "Every Anthropic job is down" in line and line.endswith("the fix is in #ops.")
    line = ph.describe(_err(401, {"error": {"message": "Incorrect API key"}}, "gpt-6.1-sol"))
    assert line.startswith("OpenAI rejected our API key") and "Every OpenAI job" in line
    long = {"error": {"message": "invalid x-api-key " + "and more words " * 40}}
    assert len(ph.describe(_err(401, long))) <= 300, "the hub keeps 300 characters"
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
    monkeypatch.setattr(ph, "_post", lambda t: posts.append(t) or True)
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


class Refused(Exception):
    """What an SDK raises: a status and a body, no model name."""

    def __init__(self, status, body):
        super().__init__(str(body))
        self.status_code, self.body = status, body


def test_the_hourly_check_flags_a_dead_or_missing_key(alerts, monkeypatch):
    calls = []

    def dead(key):
        calls.append(key)
        raise Refused(401, EXPIRED)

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


def _fault():
    from front_office.db.session import get_setting, session_scope

    with session_scope() as s:
        return get_setting(s, "provider_fault:anthropic")


def _probe_ok(monkeypatch):
    monkeypatch.setattr(ph, "PROBES", {"anthropic": ("anthropic_api_key", lambda key: None)})
    monkeypatch.setattr(ph, "get_settings", lambda: SimpleNamespace(anthropic_api_key="new"))
    return ph.check_providers()


def test_a_key_that_is_accepted_clears_only_a_rejected_key(alerts, monkeypatch):
    """Listing models proves the key works, not that the account has credit."""
    broke = {"error": {"message": "Your credit balance is too low to access the Anthropic API."}}
    ph.note_failure(_err(400, broke))
    assert _probe_ok(monkeypatch) == {"anthropic": "key ok"}
    assert _fault()["kind"] == "billing" and len(alerts) == 1
    ph.note_ok("anthropic")  # a real call that worked
    assert _fault() is None and alerts[-1].startswith("Anthropic is answering again")

    ph.note_failure(_err(401, EXPIRED))
    _probe_ok(monkeypatch)
    assert _fault() is None


def test_a_fault_the_key_check_found_is_cleared_by_it(alerts, monkeypatch):
    ph.note_failure(Refused(403, {"error": {"message": "nope"}}), "anthropic", via_probe=True)
    assert _fault()["via_probe"] is True
    _probe_ok(monkeypatch)
    assert _fault() is None


def test_a_missing_model_clears_only_when_that_model_answers(alerts):
    """claude-sonnet-5 (a fallback) is a prefix of claude-sonnet-5-5 and is not the same model."""
    gone = {"error": {"type": "not_found_error", "message": "model: claude-sonnet-5"}}
    ph.note_failure(_err(404, gone, "claude-sonnet-5"))
    assert "Every call to claude-sonnet-5 fails" in alerts[0]
    assert "the fallback for personnel" in alerts[0] and "ROLE_FALLBACKS" in alerts[0]
    assert "GM chat are down" not in alerts[0], "one model, not the whole provider"
    line = ph.describe(_err(404, gone, "claude-sonnet-5"))
    assert "Every call to claude-sonnet-5 fails" in line and "Every Anthropic job" not in line
    for served in ("claude-opus-5-5", "claude-sonnet-5-5", "claude-sonnet-5-5-20260801"):
        ph.note_ok("anthropic", model=served)
        assert _fault()["kind"] == "model", served
    ph.note_ok("anthropic", model="claude-sonnet-5-20250929")
    assert _fault() is None and alerts[-1].startswith("Anthropic is answering again")


def test_a_missing_model_no_role_uses_any_more_clears_on_the_next_answer(alerts, monkeypatch):
    """The alert's fix is to point ROLE_MODELS at another model; the old one is never called
    again, so the fault cannot wait for it to answer."""
    from front_office.agents import base

    monkeypatch.setitem(base.ROLE_MODELS, "reviewer", "openai:gpt-6.2-sol")
    ph.note_failure(_err(404, {"error": {"message": "no such model"}}, "gpt-6.2-sol"))
    with session_scope_() as s:
        assert get_setting_(s, "provider_fault:openai")["model"] == "gpt-6.2-sol"
    ph.note_ok("openai", model="gpt-6-luna")
    with session_scope_() as s:
        assert get_setting_(s, "provider_fault:openai")["kind"] == "model", "still configured"
    monkeypatch.setitem(base.ROLE_MODELS, "reviewer", "openai:gpt-6.1-sol")  # the fix, deployed
    ph.note_ok("openai", model="gpt-6.1-sol")
    with session_scope_() as s:
        assert get_setting_(s, "provider_fault:openai") is None


def test_a_call_that_began_before_the_last_failure_proves_nothing(alerts):
    began = datetime.now(UTC)
    ph.note_failure(_err(401, EXPIRED))
    ph.note_ok("anthropic", started=began)
    assert _fault()["kind"] == "auth"
    ph.note_ok("anthropic", started=datetime.now(UTC))
    assert _fault() is None


def test_an_alert_that_did_not_reach_ops_is_sent_again(alerts, monkeypatch):
    monkeypatch.setattr(ph, "_post", lambda t: False)
    ph.note_failure(_err(401, EXPIRED))
    assert _fault()["alerts"] == 0 and _fault()["alerted_at"] is None
    monkeypatch.setattr(ph, "_post", lambda t: alerts.append(t) or True)
    ph.note_failure(_err(401, EXPIRED))
    assert len(alerts) == 1 and _fault()["alerts"] == 1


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
