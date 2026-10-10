"""Approve and reject from the hub: the same path, guards and card edit as a Discord tap (D56)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from front_office.chat import surface
from front_office.db.models import Approval, Execution, Job, Proposal
from front_office.db.session import get_setting, session_scope
from front_office.execution import decisions
from front_office.execution.decisions import CARD_NOT_UPDATED, handle_decision
from front_office.hub import process, signing
from front_office.hub.inbox import Request
from tests.unit.hub_support import (
    KEY,
    OWNER,
    FakeDiscord,
    add_request,
    count,
    decision_values,
    get_request,
    install_settings,
    make_card,
    make_team,
    minutes_ago,
    ms_ago,
    now_ms,
    settings,
    wipe,
)

CHANNEL, CARD_MESSAGE = 555, 777
HEADLINE = "**Decision: Start Runner Two**"


@pytest.fixture
def world(engine, monkeypatch):
    wipe()
    discord = FakeDiscord().install(monkeypatch)
    install_settings(monkeypatch, settings())
    team_id = make_team("tt", CHANNEL)
    card, version = make_card(team_id, message_id=CARD_MESSAGE)
    yield SimpleNamespace(team_id=team_id, card=card, version=version, discord=discord)
    wipe()


def decide_from_hub(card: int, version: int, decision: str, **values) -> object:
    request_id = add_request(**decision_values(card, version, decision, **values))
    assert process.process_next("decision") is True
    return get_request(request_id)


def proposal(card: int) -> Proposal:
    with session_scope() as s:
        return s.get(Proposal, card)


# ---- the four verdicts ---------------------------------------------------------------------


def test_approve_goes_through_decide_and_queues_the_execution(world):
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("done", "approved")
    assert row.message == "Approved. Executing (shadow)." and row.finished_at is not None

    assert proposal(world.card).status == "approved"
    with session_scope() as s:
        approval = s.execute(select(Approval)).scalar_one()
        execution = s.execute(select(Execution)).scalar_one()
        job = s.execute(select(Job).where(Job.kind == "execute")).scalar_one()
    assert (approval.proposal_id, approval.version, approval.decision) == (
        world.card,
        world.version,
        "approve",
    )
    assert approval.approver_discord_id == OWNER and approval.message_id is None
    assert execution.authorization_kind == "exact_move" and execution.state == "queued"
    assert job.priority == 0 and job.payload["execution_id"] == execution.id, "urgent, atomic"


def test_reject_records_the_refusal_and_sends_nothing(world):
    row = decide_from_hub(world.card, world.version, "reject")
    assert (row.status, row.outcome) == ("done", "rejected")
    assert row.message == "Rejected. Nothing will be sent."
    assert proposal(world.card).status == "rejected"
    assert (count(Approval), count(Execution), count(Job)) == (1, 0, 0)


def test_a_superseded_version_is_refused_and_writes_nothing(world):
    newer, newer_version = make_card(
        world.team_id, message_id=778, items=[{"player_id": 11, "from_slot": 20, "to_slot": 23}]
    )
    assert newer_version == world.version + 1
    row = decide_from_hub(world.card, world.version, "approve")  # the card he was looking at
    assert (row.status, row.outcome) == ("done", "superseded")
    assert "newer card" in row.message
    assert (count(Approval), count(Execution), count(Job)) == (0, 0, 0)
    assert proposal(newer).status == "open"
    assert world.discord.edits == [], "the card is not touched"


def test_a_wrong_version_of_a_live_card_is_refused_too(world):
    row = decide_from_hub(world.card, world.version + 5, "approve")
    assert row.outcome == "superseded" and count(Approval) == 0


def test_an_expired_card_is_refused_and_marked_expired(world):
    stale_card, version = make_card(
        make_team("old", 556), kind="add_drop", expires_in=timedelta(minutes=-1)
    )
    row = decide_from_hub(stale_card, version, "approve")
    assert (row.status, row.outcome) == ("done", "expired")
    assert "Expired" in row.message
    assert proposal(stale_card).status == "expired"
    assert (count(Approval), count(Execution)) == (0, 0)


def test_a_card_whose_terms_changed_is_refused(world):
    with session_scope() as s:
        s.get(Proposal, world.card).terms_hash = "0" * 64
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("done", "mismatch")
    assert count(Approval) == 0


# ---- either surface first --------------------------------------------------------------------


def test_a_card_decided_in_discord_first_comes_back_already_decided(world):
    tap = handle_decision("approve", world.card, world.version, OWNER, CARD_MESSAGE)
    assert tap.status == "approved"
    edits_after_tap = len(world.discord.edits)

    for verdict in ("approve", "reject"):  # neither repeats nor overturns the Discord decision
        row = decide_from_hub(world.card, world.version, verdict)
        assert (row.status, row.outcome) == ("done", "already_decided")
        assert row.message == "Already approved."
    assert (count(Approval), count(Execution)) == (1, 1), "no double execution"
    assert count(Job) == 1
    assert len(world.discord.edits) == edits_after_tap, "the card is not edited again"
    assert proposal(world.card).status == "approved"


def test_a_card_decided_in_the_hub_first_comes_back_already_decided_in_discord(world):
    assert decide_from_hub(world.card, world.version, "reject").outcome == "rejected"
    tap = handle_decision("approve", world.card, world.version, OWNER, CARD_MESSAGE)
    assert tap.status == "already_decided" and tap.message == "Already rejected."
    assert (count(Approval), count(Execution)) == (1, 0)


def test_the_card_edit_is_the_one_a_button_tap_makes(world):
    """Same status line, same buttons cleared, same channel log: compared against a real tap."""
    twin, twin_version = make_card(world.team_id, kind="add_drop", message_id=888)
    assert handle_decision("approve", twin, twin_version, OWNER, 888).status == "approved"
    decide_from_hub(world.card, world.version, "approve")

    tap, hub = world.discord.edits
    assert tap.method == hub.method == "PATCH"
    assert tap.path == f"/channels/{CHANNEL}/messages/888"
    assert hub.path == f"/channels/{CHANNEL}/messages/{CARD_MESSAGE}"
    assert (
        hub.json
        == tap.json
        == {
            "content": f"**General Manager**\n{HEADLINE}\nApproved. Executing now.",
            "components": [],  # the buttons are gone
        }
    )

    # ... and the edit is logged for the GM's channel context, as for a tap
    with session_scope() as s:
        log = get_setting(s, f"channel_log:{CHANNEL}")
    assert [e["role"] for e in log] == ["gm", "gm"]
    for entry in log:
        assert "[card update]" in entry["text"] and "Approved. Executing now." in entry["text"]


def test_a_rejection_edits_the_card_like_a_tap_too(world):
    decide_from_hub(world.card, world.version, "reject")
    (edit,) = world.discord.edits
    assert edit.json == {
        "content": f"**General Manager**\n{HEADLINE}\nRejected. Nothing sent.",
        "components": [],
    }


def test_later_execution_updates_still_land_on_the_same_card(world):
    """The hub decides without a message id of its own: the card is found from the proposal."""
    decide_from_hub(world.card, world.version, "approve")
    with session_scope() as s:
        assert s.get(Proposal, world.card).discord_message_id == CARD_MESSAGE
        assert s.execute(select(Approval)).scalar_one().message_id is None
    assert world.discord.edits[0].path.endswith(f"/messages/{CARD_MESSAGE}")


# ---- once per nonce ---------------------------------------------------------------------------


def test_a_request_is_never_run_twice(world):
    nonce = uuid.uuid4()
    request_id = add_request(**decision_values(world.card, world.version, "approve", nonce=nonce))
    assert process.process_next("decision") is True
    assert process.process_next("decision") is False, "the row left pending when it was taken"
    assert get_request(request_id).status == "done"

    with pytest.raises(IntegrityError):  # the replay guard: a nonce is used once
        add_request(**decision_values(world.card, world.version, "approve", nonce=nonce))

    again = decide_from_hub(world.card, world.version, "approve")  # a fresh nonce, same card
    assert again.outcome == "already_decided"
    assert (count(Approval), count(Execution), count(Job)) == (1, 1, 1)


def test_a_tap_and_a_hub_request_racing_decide_once(world):
    request_id = add_request(**decision_values(world.card, world.version, "approve"))
    start = threading.Barrier(2)
    taps: list[str] = []

    def tap():
        start.wait()
        taps.append(handle_decision("approve", world.card, world.version, OWNER, 1).status)

    def hub():
        start.wait()
        process.process_next("decision")

    threads = [threading.Thread(target=tap), threading.Thread(target=hub)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    outcomes = sorted([taps[0], get_request(request_id).outcome])
    assert outcomes == ["already_decided", "approved"]
    assert (count(Approval), count(Execution), count(Job)) == (1, 1, 1)


# ---- refusals before anything is decided ------------------------------------------------------


@pytest.mark.parametrize(
    "values,outcome",
    [
        ({"signature": "0" * 64}, "bad_signature"),
        ({"key": "someone-elses-key"}, "bad_signature"),
        ({"age_ms": 6 * 60 * 1000}, "stale"),  # signed six minutes before it was filed
        ({"age_ms": -2 * 60 * 1000}, "stale"),  # dated two minutes after the database's clock
    ],
)
def test_a_request_that_does_not_verify_decides_nothing(world, values, outcome):
    values = dict(values)
    if "age_ms" in values:
        values["requested_ms"] = now_ms() - values.pop("age_ms")
    row = decide_from_hub(world.card, world.version, "approve", **values)
    assert (row.status, row.outcome) == ("failed", outcome)
    assert row.finished_at is not None and row.message
    assert proposal(world.card).status == "open"
    assert (count(Approval), count(Execution), count(Job)) == (0, 0, 0)
    assert world.discord.calls == []


def test_a_decision_filed_a_few_minutes_ago_still_runs(world):
    values = decision_values(world.card, world.version, "approve", requested_ms=ms_ago(4))
    request_id = add_request(**values, created_at=minutes_ago(4))
    assert process.process_next("decision") is True
    assert (get_request(request_id).status, get_request(request_id).outcome) == ("done", "approved")


def test_a_decision_that_waited_over_five_minutes_for_the_worker_decides_nothing(world):
    """Signed as it was filed, so only the wait makes it old (the worker was down or stuck)."""
    values = decision_values(world.card, world.version, "approve", requested_ms=ms_ago(6))
    request_id = add_request(**values, created_at=minutes_ago(6))
    assert process.process_next("decision") is True
    row = get_request(request_id)
    assert (row.status, row.outcome) == ("failed", "stale")
    assert "waited more than 5 minutes for the worker" in row.message
    assert proposal(world.card).status == "open"
    assert (count(Approval), count(Execution), count(Job)) == (0, 0, 0)
    assert world.discord.calls == []


@pytest.mark.parametrize("verb", ["REJECT", "Approve", "maybe", ""])
def test_a_signed_verb_that_is_not_exactly_approve_or_reject_decides_nothing(world, verb):
    """Review 2026-10-10: only the table's CHECK kept "REJECT" out of the executor. The worker
    must not lean on it, so a row that got in some other way (and is properly signed) is refused."""
    nonce, ms, now = uuid.uuid4(), now_ms(), datetime.now(UTC)
    message = signing.decision_message(nonce, ms, world.card, world.version, verb)
    request = Request(
        id=1,
        nonce=nonce,
        kind="decision",
        proposal_id=world.card,
        version=world.version,
        decision=verb,
        team_slug=None,
        body=None,
        requested_ms=ms,
        signature=signing.sign(KEY, message),
        created_at=now,
        claimed_at=now,
    )
    result = process.run(request, key=KEY)
    assert (result.status, result.outcome) == ("failed", "error")
    assert "exactly approve or reject" in result.message
    assert proposal(world.card).status == "open"
    assert (count(Approval), count(Execution), count(Job)) == (0, 0, 0)
    assert world.discord.calls == []


def test_without_a_key_every_request_is_refused_as_disabled(world, monkeypatch):
    install_settings(monkeypatch, settings(hub_request_key=None))
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("failed", "disabled")
    assert "HUB_REQUEST_KEY" in row.message
    assert proposal(world.card).status == "open" and count(Approval) == 0


def test_without_an_owner_id_the_decision_is_refused_with_a_clear_message(world, monkeypatch):
    install_settings(monkeypatch, settings(discord_owner_id=None))
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("failed", "error")
    assert "FO_DISCORD_OWNER_ID" in row.message
    assert proposal(world.card).status == "open" and count(Approval) == 0


def _committed(card: int) -> tuple[int, int, int]:
    """(approvals, executions, execute jobs) as another connection sees them."""
    with session_scope() as s:
        return (
            s.query(Approval).filter(Approval.proposal_id == card).count(),
            s.query(Execution).count(),
            s.query(Job).filter(Job.kind == "execute").count(),
        )


def _discord_is_down(monkeypatch) -> None:
    def down(*a, **k):
        raise httpx.ConnectError("no route to discord")

    monkeypatch.setattr(surface, "_request", down)


# ---- the card follows the decision, never the other way round ---------------------


@pytest.mark.parametrize(
    "verdict,outcome,executing",
    [("approve", "approved", 1), ("reject", "rejected", 0)],
)
def test_with_discord_down_the_hub_still_decides_and_says_the_card_was_not_updated(
    world, monkeypatch, verdict, outcome, executing
):
    _discord_is_down(monkeypatch)
    row = decide_from_hub(world.card, world.version, verdict)
    assert (row.status, row.outcome) == ("done", outcome)
    assert row.message.endswith(CARD_NOT_UPDATED) and "Discord" in row.message
    assert proposal(world.card).status == outcome
    assert _committed(world.card) == (1, executing, executing), "the decision stands"


def test_a_card_edit_that_lands_but_times_out_still_leaves_the_approval_committed_and_executing(
    world, monkeypatch
):
    """Discord applied the edit, then the answer never came. The card says "Approved. Executing
    now." with its buttons gone, so the approval it announces had better be there (D56)."""
    applied = []

    def discord(token, method, path, **kw):
        if method == "PATCH":
            applied.append(kw["json"])  # Discord applied it...
            raise httpx.ReadTimeout("no response in 15s")  # ...but we never heard
        return SimpleNamespace(status_code=200, text="", json=lambda: {"id": "1"})

    monkeypatch.setattr(surface, "_request", discord)
    row = decide_from_hub(world.card, world.version, "approve")

    assert applied[0]["components"] == [] and "Approved. Executing now." in applied[0]["content"]
    assert (row.status, row.outcome) == ("done", "approved")
    assert "could not be updated" in row.message, "the hub is told the card is unconfirmed"
    assert proposal(world.card).status == "approved"
    assert _committed(world.card) == (1, 1, 1), "approved and executing, as the card says"
    with session_scope() as s:
        assert s.execute(select(Execution)).scalar_one().state == "queued"


def test_a_card_discord_refuses_to_edit_does_not_undo_the_decision(world):
    world.discord.fail = lambda call, n: call.method == "PATCH"  # 500: gone, forbidden, anything
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("done", "approved") and row.message.endswith(
        CARD_NOT_UPDATED
    )
    assert _committed(world.card) == (1, 1, 1)


def test_a_tap_keeps_its_decision_when_the_card_edit_fails_too(world, monkeypatch):
    _discord_is_down(monkeypatch)
    tap = handle_decision("approve", world.card, world.version, OWNER, CARD_MESSAGE)
    assert tap.status == "approved" and tap.card_updated is False
    assert tap.message == "Approved. Executing (shadow)." + CARD_NOT_UPDATED
    assert _committed(world.card) == (1, 1, 1)
    # and a second tap on the card that still shows its buttons is told the truth
    again = handle_decision("approve", world.card, world.version, OWNER, CARD_MESSAGE)
    assert again.status == "already_decided" and again.card_updated is None
    assert _committed(world.card) == (1, 1, 1)


def test_a_good_edit_leaves_the_message_alone(world):
    row = decide_from_hub(world.card, world.version, "approve")
    assert row.message == "Approved. Executing (shadow)." and "Discord" not in row.message
    refused = decide_from_hub(world.card, world.version, "approve")  # nothing to edit
    assert refused.message == "Already approved."


def test_the_card_is_edited_after_the_commit_and_holds_no_transaction_or_lock(world, monkeypatch):
    seen: dict = {}

    def edit(channel_id, message_id, content, **k):
        with session_scope() as s:  # another connection: it sees only what is committed
            seen["approvals"] = s.query(Approval).count()
            # NOWAIT raises if the decision's transaction still holds the proposal row
            s.execute(
                text("select id from proposals where id = :id for update nowait"),
                {"id": world.card},
            )
            seen["row free"] = True
        return True

    monkeypatch.setattr(decisions, "update_card", edit)
    decide_from_hub(world.card, world.version, "approve")
    assert seen == {"approvals": 1, "row free": True}


def test_a_late_approval_edit_does_not_hide_what_the_executor_already_showed(world):
    """The execute job can run the moment the decision commits. If it has finished and edited
    the card, "Approved. Executing now." must not land on top of its status."""
    with session_scope() as s:
        s.get(Proposal, world.card).status = "executed"
    edited = decisions._edit_card(world.card, "approved", CHANNEL, CARD_MESSAGE, "Approved.")
    assert edited is True and world.discord.edits == []
    with session_scope() as s:
        s.get(Proposal, world.card).status = "approved"
    assert decisions._edit_card(world.card, "approved", CHANNEL, CARD_MESSAGE, "Approved.")
    assert len(world.discord.edits) == 1


def test_a_database_failure_is_reported_without_sending_him_to_discord(world, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("the database went away")

    monkeypatch.setattr(decisions, "decide", broken)
    row = decide_from_hub(world.card, world.version, "approve")
    assert (row.status, row.outcome) == ("failed", "error")
    assert "RuntimeError" in row.message and "may not have been recorded" in row.message
    assert "still open" in row.message and "Discord" not in row.message
    assert "database went away" not in row.message


def test_the_key_is_registered_with_the_log_redactor(world):
    from front_office import redaction

    before = set(redaction._SECRETS)
    try:
        process.process_next("decision")  # nothing pending: it still registers the key
        assert "k3y-for-tests-only" not in redaction.redact("oops: k3y-for-tests-only leaked")
    finally:
        redaction._SECRETS.clear()
        redaction._SECRETS.update(before)
