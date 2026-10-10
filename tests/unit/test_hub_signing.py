"""Signatures and verification of hub requests (D56). The vectors are the hub's too."""

from __future__ import annotations

import hashlib
import hmac
import uuid

import pytest

from front_office.hub import process, signing
from front_office.hub.inbox import Request
from front_office.settings import Settings

KEY = "k3y-for-tests-only"
MS = 1760054400000

D_NONCE = uuid.UUID("6f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f")
D_CANONICAL = "v1|decision|6f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f|1760054400000|42|3|approve"
D_SIGNATURE = "8d36d0ecb95c48d9e75198716494fc6b9c365e7781912c042a1d0d64ad0ce7ce"

C_NONCE = uuid.UUID("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d")
C_BODY = "Who should I start at flex?"
C_BODY_SHA256 = "a82d770230eed66f31166fc9c57e91a934897f79005a103c21b64e58059f70cb"
C_SIGNATURE = "03a373aeeef02f2a67fb2484f34df8f51a8ca8aa514c0b4927b9712bdf2d2429"


def decision_request(**override) -> Request:
    base = {
        "id": 1,
        "nonce": D_NONCE,
        "kind": "decision",
        "proposal_id": 42,
        "version": 3,
        "decision": "approve",
        "team_slug": None,
        "body": None,
        "requested_ms": MS,
        "signature": D_SIGNATURE,
    }
    return Request(**{**base, **override})


def chat_request(**override) -> Request:
    base = {
        "id": 2,
        "nonce": C_NONCE,
        "kind": "chat",
        "proposal_id": None,
        "version": None,
        "decision": None,
        "team_slug": None,
        "body": C_BODY,
        "requested_ms": MS,
        "signature": C_SIGNATURE,
    }
    return Request(**{**base, **override})


# ---- the contract's vectors ----------------------------------------------------------------


def test_decision_vector():
    message = signing.decision_message(D_NONCE, MS, 42, 3, "approve")
    assert message == D_CANONICAL
    assert signing.sign(KEY, message) == D_SIGNATURE
    assert signing.matches(KEY, message, D_SIGNATURE)


def test_chat_vector():
    assert hashlib.sha256(C_BODY.encode()).hexdigest() == C_BODY_SHA256
    message = signing.chat_message(C_NONCE, MS, None, C_BODY)
    assert message == f"v1|chat|{C_NONCE}|{MS}||{C_BODY_SHA256}"
    assert signing.sign(KEY, message) == C_SIGNATURE


def test_chat_with_a_team_puts_the_slug_between_the_timestamp_and_the_body_hash():
    message = signing.chat_message(C_NONCE, MS, "locker-room-guy", C_BODY)
    assert message == f"v1|chat|{C_NONCE}|{MS}|locker-room-guy|{C_BODY_SHA256}"
    assert signing.sign(KEY, message) != C_SIGNATURE


def test_the_key_is_the_text_as_written_not_decoded_hex():
    hex_key = "ab" * 32  # what `openssl rand -hex 32` prints
    as_text = signing.sign(hex_key, D_CANONICAL)

    def hmac_with(key: bytes) -> str:
        return hmac.new(key, D_CANONICAL.encode(), hashlib.sha256).hexdigest()

    assert as_text == hmac_with(hex_key.encode())
    assert as_text != hmac_with(bytes.fromhex(hex_key))


def test_the_nonce_is_written_lowercase_with_hyphens():
    assert str(uuid.UUID("6F1C2D3E-4B5A-4C6D-8E7F-9A0B1C2D3E4F")) == str(D_NONCE)
    assert (
        signing.decision_message(
            uuid.UUID("6F1C2D3E-4B5A-4C6D-8E7F-9A0B1C2D3E4F"), MS, 42, 3, "approve"
        )
        == D_CANONICAL
    )


def test_a_non_ascii_signature_is_a_mismatch_not_an_error():
    assert signing.matches(KEY, D_CANONICAL, "é" * 64) is False


@pytest.mark.parametrize(
    "field,value",
    [
        ("nonce", uuid.uuid4()),
        ("requested_ms", MS + 1),
        ("proposal_id", 43),
        ("version", 4),
        ("decision", "reject"),
    ],
)
def test_every_signed_decision_field_is_covered(field, value):
    assert process.verify(decision_request(**{field: value}), KEY, MS) is not None
    assert process.verify(decision_request(), KEY, MS) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("nonce", uuid.uuid4()),
        ("requested_ms", MS + 1),
        ("team_slug", "mambas"),
        ("body", C_BODY + " "),
    ],
)
def test_every_signed_chat_field_is_covered(field, value):
    refusal = process.verify(chat_request(**{field: value}), KEY, MS)
    assert refusal is not None and refusal.outcome == "bad_signature"
    assert process.verify(chat_request(), KEY, MS) is None


# ---- verification: key, then signature, then age ---------------------------------------------


@pytest.mark.parametrize("key", [None, ""])
def test_no_key_refuses_everything_as_disabled(key):
    for request in (decision_request(), chat_request(), decision_request(signature="0" * 64)):
        refusal = process.verify(request, key, MS)
        assert (refusal.status, refusal.outcome) == ("failed", "disabled")
        assert "HUB_REQUEST_KEY" in refusal.message and "off" in refusal.message


def test_a_wrong_key_or_signature_is_bad_signature():
    assert process.verify(decision_request(), "another-key", MS).outcome == "bad_signature"
    assert process.verify(decision_request(signature="0" * 64), KEY, MS).outcome == "bad_signature"
    assert process.verify(decision_request(signature=""), KEY, MS).outcome == "bad_signature"
    # case matters: the contract says lowercase hex
    assert process.verify(decision_request(signature=D_SIGNATURE.upper()), KEY, MS) is not None


@pytest.mark.parametrize("verb", ["REJECT", "Approve", "approved", "maybe", ""])
def test_a_decision_other_than_exactly_approve_or_reject_is_refused_once_it_is_authentic(verb):
    message = signing.decision_message(D_NONCE, MS, 42, 3, verb)
    genuine = decision_request(decision=verb, signature=signing.sign(KEY, message))
    refusal = process.verify(genuine, KEY, MS)
    assert (refusal.status, refusal.outcome) == ("failed", "error")
    assert "exactly approve or reject" in refusal.message
    forged = decision_request(decision=verb, signature="0" * 64)
    assert process.verify(forged, KEY, MS).outcome == "bad_signature", "authenticity comes first"


def test_the_signature_is_checked_before_the_age():
    old_and_forged = decision_request(signature="0" * 64, requested_ms=MS - 3_600_000)
    assert process.verify(old_and_forged, KEY, MS).outcome == "bad_signature"


def _signed_at(requested_ms: int) -> Request:
    message = signing.decision_message(D_NONCE, requested_ms, 42, 3, "approve")
    return decision_request(requested_ms=requested_ms, signature=signing.sign(KEY, message))


def test_age_window_is_five_minutes_back_and_one_minute_ahead():
    five_minutes, minute = 5 * 60 * 1000, 60 * 1000
    assert process.verify(_signed_at(MS - five_minutes), KEY, MS) is None
    old = process.verify(_signed_at(MS - five_minutes - 1), KEY, MS)
    assert (old.status, old.outcome) == ("failed", "stale") and "5 minutes" in old.message
    assert process.verify(_signed_at(MS + minute), KEY, MS) is None
    ahead = process.verify(_signed_at(MS + minute + 1), KEY, MS)
    assert (ahead.status, ahead.outcome) == ("failed", "stale") and "ahead" in ahead.message


def test_refusals_fit_the_column_and_never_carry_the_key_or_a_signature():
    for key, request in [
        (None, decision_request()),
        (KEY, decision_request(signature="0" * 64)),
        (KEY, _signed_at(MS - 10 * 60 * 1000)),
        (KEY, _signed_at(MS + 10 * 60 * 1000)),
    ]:
        refusal = process.verify(request, key, MS)
        assert len(refusal.message) <= 300
        assert KEY not in refusal.message and request.signature not in refusal.message


# ---- the setting -----------------------------------------------------------------------------


def test_the_key_is_read_from_the_unprefixed_name_and_the_prefixed_one(monkeypatch):
    for name in ("HUB_REQUEST_KEY", "FO_HUB_REQUEST_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert Settings(_env_file=None).hub_request_key is None
    monkeypatch.setenv("FO_HUB_REQUEST_KEY", "prefixed")
    assert Settings(_env_file=None).hub_request_key == "prefixed"
    monkeypatch.setenv("HUB_REQUEST_KEY", "unprefixed")
    assert Settings(_env_file=None).hub_request_key == "unprefixed"
    monkeypatch.setenv("HUB_REQUEST_KEY", "   ")  # an empty dashboard field means unset
    monkeypatch.delenv("FO_HUB_REQUEST_KEY")
    assert Settings(_env_file=None).hub_request_key is None


def test_render_declares_the_key_for_the_worker_without_a_value():
    from pathlib import Path

    import yaml

    blueprint = yaml.safe_load((Path(__file__).parents[2] / "render.yaml").read_text())
    worker = next(svc for svc in blueprint["services"] if svc["type"] == "worker")
    declared = {v["key"]: v for v in worker["envVars"]}
    assert declared["HUB_REQUEST_KEY"] == {"key": "HUB_REQUEST_KEY", "sync": False}
    cron = next(svc for svc in blueprint["services"] if svc["type"] == "cron")
    assert "HUB_REQUEST_KEY" not in {v["key"] for v in cron["envVars"]}, "only the worker needs it"


def test_naming_fields_in_code_does_not_start_reading_unprefixed_variables(monkeypatch):
    """Settings accepts field names as keywords (so the aliased key can be set in tests); that
    must not make the other fields read a bare TIMEZONE or SECRET_KEY from the host."""
    for name in ("FO_TIMEZONE", "FO_SECRET_KEY", "FO_DISCORD_OWNER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TIMEZONE", "Mars/Olympus")
    monkeypatch.setenv("SECRET_KEY", "leaked")
    monkeypatch.setenv("DISCORD_OWNER_ID", "5")
    s = Settings(_env_file=None)
    assert (s.timezone, s.secret_key, s.discord_owner_id) == ("America/Los_Angeles", None, None)
