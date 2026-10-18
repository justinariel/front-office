"""Kickoff checks survive a database blip, a slow ESPN and a busy snapshot row, and never lose a
status change (D59). 2026-10-18: one failed lease renewal silently ended a check's keepalive and
the check was written off two minutes later, minutes before kickoff."""

from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import OperationalError

from front_office import worker
from front_office.db.models import (
    Approval,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    Projection,
    Proposal,
    Setting,
    Team,
)
from front_office.db.session import get_engine, session_scope, set_setting
from front_office.espn.reads import EspnError, EspnReadClient
from front_office.jobs import queue
from front_office.news import kickoff

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)
RUNNER = 1002  # Runner Two: a starter, QUESTIONABLE in the fixture


def _with_status(pid: int, status: str) -> dict:
    payload = copy.deepcopy(FIXTURE)
    for e in payload["teams"][0]["roster"]["entries"]:
        if e["playerId"] == pid:
            e["playerPoolEntry"]["player"]["injuryStatus"] = status
    return payload


@pytest.fixture
def team(engine, monkeypatch):
    def clean():
        with session_scope() as s:
            for model in (Job, Execution, Approval, Proposal, Projection, LeagueSnapshot):
                s.execute(delete(model))
            s.execute(delete(Team))
            s.execute(delete(EspnAccount))
            s.execute(delete(Setting).where(Setting.key.like("status_baseline:%")))

    clean()
    with session_scope() as s:
        acct = EspnAccount(name="k", secret_ref="espn:k")
        s.add(acct)
        s.flush()
        t = Team(
            slug="mambas",
            league_id=1,
            espn_team_id=1,
            team_name="The Mambas",
            account_id=acct.id,
            validated_at=datetime.now(UTC),
        )
        s.add(t)
        s.flush()
        s.add(
            LeagueSnapshot(
                team_id=t.id,
                season=2026,
                scoring_period=2,
                payload=copy.deepcopy(FIXTURE),
                content_hash="k0",
                settings_hash="s",
            )
        )
        team_id = t.id
    monkeypatch.setattr(kickoff, "espn_cookies", lambda *a, **k: {})
    yield team_id
    clean()


class FakeReads:
    payloads: list[dict] = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def league(self, league_id):
        return FakeReads.payloads.pop(0)


def test_a_change_is_not_lost_when_the_card_fails(team, monkeypatch):
    """The first check saves the new snapshot, then the card fails: the next check must still
    see the change, because it compares with what was acted on, not with the latest snapshot."""
    from front_office.proposals import lineup

    calls = []

    def propose(slug, **kw):
        calls.append([c["name"] for c in kw["trigger"]])
        if len(calls) == 1:
            raise RuntimeError("Discord was down")
        return {"proposal_id": None}

    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    monkeypatch.setattr(lineup, "propose_lineup", propose)
    out = _with_status(RUNNER, "OUT")
    FakeReads.payloads = [copy.deepcopy(out), copy.deepcopy(out), copy.deepcopy(out)]
    with pytest.raises(RuntimeError):
        kickoff.status_check("mambas")
    assert kickoff.status_check("mambas")["changes"][0]["name"] == "Runner Two"
    assert kickoff.status_check("mambas") == {"changes": 0}, "acted on: no third card"
    assert calls == [["Runner Two"], ["Runner Two"]]


def test_a_change_the_league_sync_saved_first_still_gets_its_card(team, monkeypatch):
    from front_office.proposals import lineup

    calls = []
    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    monkeypatch.setattr(
        lineup, "propose_lineup", lambda slug, **kw: calls.append(kw["trigger"]) or {}
    )
    FakeReads.payloads = [copy.deepcopy(FIXTURE)]
    assert kickoff.status_check("mambas") == {"changes": 0}  # records the baseline
    out = _with_status(RUNNER, "OUT")
    with session_scope() as s:  # league sync stores the OUT tag before the next check
        for snap in s.execute(
            select(LeagueSnapshot).where(LeagueSnapshot.team_id == team)
        ).scalars():
            snap.payload = copy.deepcopy(out)
    FakeReads.payloads = [copy.deepcopy(out)]
    kickoff.status_check("mambas")
    assert [c["name"] for c in calls[0]] == ["Runner Two"]


def test_a_new_window_starts_from_the_latest_snapshot(team, monkeypatch):
    """Sunday windows are an hour or two apart: a change league sync carded in the gap (and the
    owner already handled) must not come back as a fast card when the next window opens."""
    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    with session_scope() as s:
        set_setting(
            s,
            f"status_baseline:{team}",
            {
                "at": (datetime.now(UTC) - timedelta(minutes=15)).isoformat(),
                "players": {str(RUNNER): ["ACTIVE", 10.0]},
            },
        )
    FakeReads.payloads = [copy.deepcopy(FIXTURE)]
    assert kickoff.status_check("mambas") == {"changes": 0}


def test_a_busy_snapshot_row_does_not_hold_up_the_check(team, monkeypatch):
    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    FakeReads.payloads = [_with_status(1001, "ACTIVE")]
    with get_engine().connect() as holder:
        tx = holder.begin()
        holder.execute(
            text("select id from league_snapshots where team_id = :t for update"), {"t": team}
        )
        started = time.monotonic()
        assert kickoff.status_check("mambas") == {"changes": 0}
        assert time.monotonic() - started < 10, "waited 3s for the row, not 60"
        tx.rollback()


def test_a_trickling_espn_read_is_cut_off():
    def slow_body():
        for _ in range(20):
            time.sleep(0.05)
            yield b" "
        yield json.dumps({"settings": {}}).encode()

    http = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=slow_body()))
    )
    reads = EspnReadClient("https://example.test/ffl", 2026, http=http, total_seconds=0.2)
    with pytest.raises(EspnError, match="took over"):
        reads.league(1)
    reads = EspnReadClient("https://example.test/ffl", 2026, http=http)
    assert reads.league(1) == {"settings": {}}, "no budget, no cut-off"


def test_a_failed_lease_renewal_is_retried_not_fatal(engine, monkeypatch):
    """One database error during a renewal used to end the keepalive for good."""
    with session_scope() as s:
        s.execute(delete(Job))
        queue.enqueue(s, "status_check", {"slug": "x"}, idempotency_key="ka-1", max_attempts=1)
    monkeypatch.setattr(worker, "RENEW_EVERY_MIN", 0.3)
    monkeypatch.setattr(worker, "RENEW_RETRY_SECONDS", 0.1)
    real = queue.heartbeat
    seen = []

    def flaky(session, *a):
        seen.append(1)
        if len(seen) == 1:
            raise OperationalError("update jobs", {}, Exception("server closed the connection"))
        return real(session, *a)

    monkeypatch.setattr(queue, "heartbeat", flaky)
    monkeypatch.setitem(worker.HANDLERS, "status_check", lambda payload: time.sleep(3) or {})

    async def run():
        job = await worker.control(worker._claim, "w", 2, queue.FAST_KINDS, frozenset())
        reclaim = asyncio.create_task(worker.reclaim_loop(every=0.5))
        try:
            await worker._run_job(*job, 2)
        finally:
            reclaim.cancel()

    asyncio.run(run())
    with session_scope() as s:
        job = s.execute(select(Job).where(Job.idempotency_key == "ka-1")).scalar_one()
        assert job.status == "done", job.last_error
    assert len(seen) >= 3, "renewed again after the failure"
    with session_scope() as s:
        s.execute(delete(Job))


def test_a_card_posted_twice_is_one_message_and_its_thread_is_optional(monkeypatch):
    from front_office.chat import cards

    sent = []
    monkeypatch.setattr(cards, "get_settings", lambda: type("S", (), {"discord_bot_token": "t"}))
    monkeypatch.setattr(cards, "post_message", lambda *a, **k: sent.append(k["nonce"]) or 99)
    monkeypatch.setattr(cards, "log_channel_post", lambda *a, **k: None)

    def thread_down(*a, **k):
        raise httpx.ReadTimeout("discord slow")

    monkeypatch.setattr(cards, "create_thread", thread_down)
    for _ in range(2):  # a failed run retries the same card
        assert (
            cards.post_decision_card(
                1, "card", "detail", proposal_id=7, version=2, role="head_coach", thread_name="t"
            )
            == 99
        )
    assert sent == ["card-7-2", "card-7-2"], "Discord returns the first message for a repeat"


def test_the_alert_goes_out_only_for_a_card_that_was_posted(team, monkeypatch):
    from front_office.chat import cards, surface
    from front_office.proposals import lineup

    alerts = []
    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    monkeypatch.setattr(
        kickoff,
        "get_settings",
        lambda: type(
            "S",
            (),
            {"discord_bot_token": "t", "secret_key": "k", "espn_reads_base": "x", "season": 2026},
        ),
    )
    monkeypatch.setattr(kickoff, "Vault", lambda key: None)
    monkeypatch.setattr(cards, "channel_id_for", lambda name: 5)
    monkeypatch.setattr(surface, "post_message", lambda *a, **k: alerts.append(k.get("nonce")))
    with session_scope() as s:
        s.get(Team, team).discord_channel_id = 777
    out = _with_status(RUNNER, "OUT")
    results = iter(
        [
            {"proposal_id": 3, "version": 1, "posted": False},
            {"proposal_id": 3, "version": 1, "posted": True},
        ]
    )
    monkeypatch.setattr(lineup, "propose_lineup", lambda slug, **kw: next(results))
    FakeReads.payloads = [copy.deepcopy(out)]
    kickoff.status_check("mambas")
    assert alerts == [], "an unchanged card that was already out: no second alert"
    with session_scope() as s:  # a fresh window: the same change, and this time the card posts
        s.execute(delete(Setting).where(Setting.key.like("status_baseline:%")))
        for snap in s.execute(
            select(LeagueSnapshot).where(LeagueSnapshot.team_id == team)
        ).scalars():
            snap.payload = copy.deepcopy(FIXTURE)
    FakeReads.payloads = [copy.deepcopy(out)]
    kickoff.status_check("mambas")
    assert alerts == ["alert-3-1"]
