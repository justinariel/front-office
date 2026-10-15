"""Signatures and verification of hub requests (D56). The vectors are the hub's too."""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from front_office.hub import process, signing
from front_office.hub.inbox import Request
from front_office.settings import Settings

KEY = "k3y-for-tests-only"
MS = 1760054400000


def at(ms: int) -> datetime:
    """The database's clock at this epoch millisecond (exact, which a float timestamp is not)."""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms)


D_NONCE = uuid.UUID("6f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f")
D_CANONICAL = "v1|decision|6f1c2d3e-4b5a-4c6d-8e7f-9a0b1c2d3e4f|1760054400000|42|3|approve"
D_SIGNATURE = "8d36d0ecb95c48d9e75198716494fc6b9c365e7781912c042a1d0d64ad0ce7ce"

C_NONCE = uuid.UUID("0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d")
C_BODY = "Who should I start at flex?"
C_BODY_SHA256 = "a82d770230eed66f31166fc9c57e91a934897f79005a103c21b64e58059f70cb"
C_SIGNATURE = "03a373aeeef02f2a67fb2484f34df8f51a8ca8aa514c0b4927b9712bdf2d2429"

# The hub's "cross-checked against OpenSSL" vectors (signing.test.ts), computed outside both code
# bases: the largest card id, another key, and a multi-byte body for a team.
R_NONCE = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
R_MS = 1760054400001
R_OTHER_KEY = "another-key-of-16+chars"
R_SIGNATURE = "98c5537a983505b7a41961575ad4295322e3e44d460826f99ca0aaac1c000860"
R_OTHER_SIGNATURE = "e82aee0604decf90c781ab999f96c994552763ea2f41dcbaec107a591d9827ab"

M_NONCE = uuid.UUID("11111111-2222-4333-8444-555555555555")
M_MS = 1760054460123
M_TEAM = "harbor-city-hammers"
M_BODY = "Start Montoya \u2014 caf\u00e9 \U0001f3c8?\nSecond line"  # dash, accent, emoji, newline
M_BODY_SHA256 = "6ff6cc1d090b1322dd833c89bbba3b33c032a7cb37ddbc00ea587c69052b0110"
M_SIGNATURE = "e4bf776a44982692cd849301808e9fe7eae6f8cfb5fc39853c80e3c0513eafa1"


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
        "created_at": at(MS),  # filed the moment it was signed...
        "claimed_at": at(MS),  # ...and taken the moment it was filed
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
        "created_at": at(MS),
        "claimed_at": at(MS),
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


def test_reject_at_the_largest_card_id_vector():
    message = signing.decision_message(R_NONCE, R_MS, 2147483647, 1, "reject")
    assert message == f"v1|decision|{R_NONCE}|{R_MS}|2147483647|1|reject"
    assert signing.sign(KEY, message) == R_SIGNATURE
    assert signing.sign(R_OTHER_KEY, message) == R_OTHER_SIGNATURE
    assert signing.matches(R_OTHER_KEY, message, R_OTHER_SIGNATURE)


def test_a_multi_byte_multi_line_chat_for_a_team_vector():
    """The body is hashed as UTF-8, whatever the locale, and the slug sits in the message. The
    hub's own test holds this same signature, so neither side can change its encoding alone."""
    assert hashlib.sha256(M_BODY.encode("utf-8")).hexdigest() == M_BODY_SHA256
    message = signing.chat_message(M_NONCE, M_MS, M_TEAM, M_BODY)
    assert message == f"v1|chat|{M_NONCE}|{M_MS}|{M_TEAM}|{M_BODY_SHA256}"
    assert signing.sign(KEY, message) == M_SIGNATURE
    request = chat_request(
        nonce=M_NONCE,
        requested_ms=M_MS,
        team_slug=M_TEAM,
        body=M_BODY,
        signature=M_SIGNATURE,
        created_at=at(M_MS),
        claimed_at=at(M_MS),
    )
    assert process.verify(request, KEY) is None
    assert process.verify(dataclasses.replace(request, body=M_BODY + " "), KEY) is not None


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
    assert process.verify(decision_request(**{field: value}), KEY) is not None
    assert process.verify(decision_request(), KEY) is None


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
    refusal = process.verify(chat_request(**{field: value}), KEY)
    assert refusal is not None and refusal.outcome == "bad_signature"
    assert process.verify(chat_request(), KEY) is None


# ---- verification: key, then signature, then age ---------------------------------------------


@pytest.mark.parametrize("key", [None, ""])
def test_no_key_refuses_everything_as_disabled(key):
    for request in (decision_request(), chat_request(), decision_request(signature="0" * 64)):
        refusal = process.verify(request, key)
        assert (refusal.status, refusal.outcome) == ("failed", "disabled")
        assert "HUB_REQUEST_KEY" in refusal.message and "off" in refusal.message


def test_a_wrong_key_or_signature_is_bad_signature():
    assert process.verify(decision_request(), "another-key").outcome == "bad_signature"
    assert process.verify(decision_request(signature="0" * 64), KEY).outcome == "bad_signature"
    assert process.verify(decision_request(signature=""), KEY).outcome == "bad_signature"
    # case matters: the contract says lowercase hex
    assert process.verify(decision_request(signature=D_SIGNATURE.upper()), KEY) is not None


@pytest.mark.parametrize("verb", ["REJECT", "Approve", "approved", "maybe", ""])
def test_a_decision_other_than_exactly_approve_or_reject_is_refused_once_it_is_authentic(verb):
    message = signing.decision_message(D_NONCE, MS, 42, 3, verb)
    genuine = decision_request(decision=verb, signature=signing.sign(KEY, message))
    refusal = process.verify(genuine, KEY)
    assert (refusal.status, refusal.outcome) == ("failed", "error")
    assert "exactly approve or reject" in refusal.message
    forged = decision_request(decision=verb, signature="0" * 64)
    assert process.verify(forged, KEY).outcome == "bad_signature", "authenticity comes first"


def test_the_signature_is_checked_before_the_age():
    old_and_forged = decision_request(signature="0" * 64, requested_ms=MS - 3_600_000)
    assert process.verify(old_and_forged, KEY).outcome == "bad_signature"


def _signed_at(requested_ms: int, **override) -> Request:
    message = signing.decision_message(D_NONCE, requested_ms, 42, 3, "approve")
    signature = signing.sign(KEY, message)
    return decision_request(requested_ms=requested_ms, signature=signature, **override)


MINUTE = 60 * 1000


def test_a_signature_may_be_made_five_minutes_before_the_row_was_filed_not_more():
    assert process.verify(_signed_at(MS - 5 * MINUTE), KEY) is None
    old = process.verify(_signed_at(MS - 5 * MINUTE - 1), KEY)
    assert (old.status, old.outcome) == ("failed", "stale")
    assert "signed more than 5 minutes before it was filed" in old.message


def test_a_signature_may_be_dated_a_minute_ahead_of_the_database_not_more():
    assert process.verify(_signed_at(MS + MINUTE), KEY) is None
    ahead = process.verify(_signed_at(MS + MINUTE + 1), KEY)
    assert (ahead.status, ahead.outcome) == ("failed", "stale")
    assert "ahead of the database's clock" in ahead.message


@pytest.mark.parametrize("make,minutes", [(decision_request, 5), (chat_request, 40)])
def test_a_filed_request_may_wait_for_the_worker_up_to_its_kinds_limit(make, minutes):
    """A decision is an instruction to act now; a chat is taken in turn and may queue behind
    another hub chat for as long as that one is allowed to run."""
    limit = minutes * MINUTE
    assert process.verify(make(claimed_at=at(MS + limit)), KEY) is None
    late = process.verify(make(claimed_at=at(MS + limit + 1)), KEY)
    assert (late.status, late.outcome) == ("failed", "stale")
    assert f"waited more than {minutes} minutes for the worker" in late.message


def test_freshness_is_read_from_the_rows_own_timestamps_not_the_workers_clock():
    """Review 2026-10-10: the age was taken when the worker reached the row, so a chat that
    queued behind a turn for six minutes was refused as stale though the hub had done nothing
    wrong. These rows are a year old by the worker's clock and fresh by their own."""
    assert process.verify(decision_request(), KEY) is None
    assert process.verify(chat_request(), KEY) is None
    chat_that_waited = chat_request(claimed_at=at(MS + 7 * MINUTE))
    assert process.verify(chat_that_waited, KEY) is None
    decision_that_waited = decision_request(claimed_at=at(MS + 7 * MINUTE))
    assert process.verify(decision_that_waited, KEY).outcome == "stale", "a decision may not"


def test_the_two_windows_are_independent():
    """Signing to filing is the replay and skew guard; filing to claiming is the queue's."""
    signed_four_minutes_early = _signed_at(MS - 4 * MINUTE, claimed_at=at(MS + 4 * MINUTE))
    assert process.verify(signed_four_minutes_early, KEY) is None
    assert process.verify(_signed_at(MS - 6 * MINUTE), KEY).outcome == "stale"
    assert process.verify(_signed_at(MS, claimed_at=at(MS + 6 * MINUTE)), KEY).outcome == "stale"


def test_refusals_fit_the_column_and_never_carry_the_key_or_a_signature():
    for key, request in [
        (None, decision_request()),
        (KEY, decision_request(signature="0" * 64)),
        (KEY, _signed_at(MS - 10 * MINUTE)),
        (KEY, _signed_at(MS + 10 * MINUTE)),
        (KEY, decision_request(claimed_at=at(MS + 10 * MINUTE))),
        (KEY, chat_request(claimed_at=at(MS + 50 * MINUTE))),
    ]:
        refusal = process.verify(request, key)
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
