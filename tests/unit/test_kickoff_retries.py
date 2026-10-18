"""A status check that fails is tried again 30 seconds on, and the retry must finish the job: one
card, one alert per change, the T-20 check and the explanation, whatever failed the first time
(D59). These run the real fast path against a Discord that keeps its nonce promise."""

from __future__ import annotations

import copy
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

from front_office.chat import cards, surface
from front_office.db.models import (
    Approval,
    DecisionRecord,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    PolicyFiring,
    PolicyVersion,
    Projection,
    Proposal,
    Setting,
    Team,
)
from front_office.db.session import session_scope, set_setting
from front_office.execution import policy
from front_office.news import kickoff
from front_office.proposals import lineup
from front_office.settings import get_settings

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)
RUNNER = 1002  # Runner Two: a starter; Bench Back (1004) is the swap
ALERTS = 5


def _stat(points: float) -> list[dict]:
    return [
        {
            "statSourceId": 1,
            "statSplitTypeId": 1,
            "seasonId": FIXTURE["seasonId"],
            "scoringPeriodId": FIXTURE["scoringPeriodId"],
            "appliedTotal": points,
        }
    ]


def _payload(status: str = "QUESTIONABLE", points: float = 10.0) -> dict:
    p = copy.deepcopy(FIXTURE)
    entries = p["teams"][0]["roster"]["entries"]
    for e in entries:
        player = e["playerPoolEntry"]["player"]
        player["stats"] = _stat({1001: 15.0, RUNNER: points, 1003: 0.0}[e["playerId"]])
        if e["playerId"] == RUNNER:
            player["injuryStatus"] = status
    entries.append(
        {
            "playerId": 1004,
            "lineupSlotId": 20,
            "playerPoolEntry": {
                "player": {
                    "id": 1004,
                    "fullName": "Bench Back",
                    "defaultPositionId": 2,
                    "proTeamId": 3,
                    "injuryStatus": "ACTIVE",
                    "eligibleSlots": [2, 3, 23, 20],
                    "stats": _stat(8.0),
                }
            },
        }
    )
    return p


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


class FakeDiscord:
    """A repeat nonce returns the first message; a message has one thread, with its id."""

    def __init__(self):
        self.down = False
        self.next_id = 1000
        self.by_nonce: dict[str, int] = {}
        self.cards: list[int] = []
        self.alerts: list[str] = []
        self.threads: set[int] = set()

    def post_message(self, token, channel_id, content, *, role="ops", components=None, nonce=None):
        if self.down:
            raise RuntimeError("discord post failed: 503")
        if nonce in self.by_nonce:
            return self.by_nonce[nonce]
        self.next_id += 1
        if nonce:
            self.by_nonce[nonce] = self.next_id
        (self.alerts if channel_id == ALERTS else self.cards).append(content)
        return self.next_id

    def create_thread(self, token, channel_id, message_id, name):
        if message_id in self.threads:
            raise surface.ThreadExists(f"message {message_id} already has a thread")
        self.threads.add(message_id)
        return message_id

    def post_chunks(self, token, channel_id, text, *, role="ops", limit=1900):
        return 1


@pytest.fixture
def discord(engine, monkeypatch):
    def clean():
        with session_scope() as s:
            for model in (
                Job,
                PolicyFiring,
                Execution,
                Approval,
                DecisionRecord,
                Proposal,
                Projection,
                LeagueSnapshot,
                PolicyVersion,
            ):
                s.execute(delete(model))
            s.execute(delete(Team))
            s.execute(delete(EspnAccount))
            s.execute(delete(Setting))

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
            discord_channel_id=777,
        )
        s.add(t)
        s.flush()
        s.add(
            LeagueSnapshot(
                team_id=t.id,
                season=FIXTURE["seasonId"],
                scoring_period=FIXTURE["scoringPeriodId"],
                payload=_payload(),
                content_hash="k0",
                settings_hash="s",
            )
        )
        kick = (datetime.now(UTC) + timedelta(minutes=70)).isoformat()
        set_setting(
            s,
            f"kickoffs:{FIXTURE['seasonId']}:{FIXTURE['scoringPeriodId']}",
            {"at": datetime.now(UTC).isoformat(), "map": {"CHI": kick, "KC": kick, "DEN": kick}},
        )
    settings = get_settings().model_copy(update={"discord_bot_token": "t"})
    for module in (kickoff, lineup, cards):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(kickoff, "espn_cookies", lambda *a, **k: {})
    monkeypatch.setattr(kickoff, "Vault", lambda key: None)
    monkeypatch.setattr(kickoff, "EspnReadClient", FakeReads)
    d = FakeDiscord()
    monkeypatch.setattr(cards, "post_message", d.post_message)
    monkeypatch.setattr(cards, "create_thread", d.create_thread)
    monkeypatch.setattr(cards, "post_chunks", d.post_chunks)
    monkeypatch.setattr(surface, "post_message", d.post_message)
    monkeypatch.setattr(cards, "channel_id_for", lambda name: ALERTS)
    monkeypatch.setattr(lineup.time, "sleep", lambda s: None)
    yield d
    clean()


def _jobs() -> list[str]:
    with session_scope() as s:
        return sorted(j.kind for j in s.execute(select(Job)).scalars())


def _card() -> tuple[int | None, int | None]:
    with session_scope() as s:
        p = s.execute(select(Proposal)).scalar_one()
        return p.discord_message_id, p.discord_thread_id


def _flaky_policy_check(monkeypatch, failures: int) -> None:
    real, calls = policy.schedule_policy_check, []

    def flaky(session, proposal, kickoff_at):
        calls.append(1)
        if len(calls) <= failures:
            raise OperationalError("insert jobs", {}, Exception("server closed the connection"))
        return real(session, proposal, kickoff_at)

    monkeypatch.setattr(policy, "schedule_policy_check", flaky)


def test_checks_that_keep_failing_keep_the_change(discord):
    """Discord down past the 10 minutes: the record must outlive the last good check while
    checks keep running, or the OUT the failed check saved becomes the new normal."""
    FakeReads.payloads = [_payload("OUT", 0.0), _payload("OUT", 0.0)]
    discord.down = True
    with pytest.raises(RuntimeError):
        kickoff.status_check("mambas")
    with session_scope() as s:  # the last good check was 11 minutes ago
        row = s.get(Setting, f"status_baseline:{_team_id()}")
        row.value = {"v": {**row.value["v"], "at": _ago(minutes=11)}}
    discord.down = False
    out = kickoff.status_check("mambas")
    assert [c["name"] for c in out["changes"]] == ["Runner Two"]
    assert len(discord.cards) == 1 and len(discord.alerts) == 1
    assert "policy_check" in _jobs()


def test_a_new_window_starts_again_from_the_latest_snapshot(discord):
    """No check for over 10 minutes: the change league sync saved in the gap was carded then."""
    with session_scope() as s:
        team_id = _team_id()
        set_setting(
            s,
            f"status_baseline:{team_id}",
            {"at": _ago(hours=2), "players": {str(RUNNER): ["ACTIVE", 10.0]}},
        )
        set_setting(s, f"status_check_started:{team_id}", _ago(minutes=65))
        snap = s.execute(select(LeagueSnapshot)).scalar_one()
        snap.payload = _payload("OUT", 0.0)
    FakeReads.payloads = [_payload("OUT", 0.0)]
    assert kickoff.status_check("mambas") == {"changes": 0}
    assert discord.cards == []


def test_a_blip_after_the_card_is_retried_with_its_follow_ups(discord, monkeypatch):
    _flaky_policy_check(monkeypatch, failures=1)
    FakeReads.payloads = [_payload("OUT", 0.0)]
    kickoff.status_check("mambas")
    message_id, thread_id = _card()
    assert message_id and thread_id == message_id
    assert _jobs() == ["lineup_explain", "policy_check"]
    assert len(discord.cards) == 1 and len(discord.alerts) == 1


def test_a_card_whose_record_is_lost_is_posted_again_as_the_same_message(discord, monkeypatch):
    """The card went out but its record could not be saved: the next check posts it again,
    Discord hands back the first message, its thread is found, and the follow-ups happen."""
    _flaky_policy_check(monkeypatch, failures=3)
    FakeReads.payloads = [_payload("OUT", 0.0), _payload("OUT", 0.0)]
    with pytest.raises(OperationalError):
        kickoff.status_check("mambas")
    assert _card() == (None, None) and _jobs() == []
    kickoff.status_check("mambas")
    message_id, thread_id = _card()
    assert len(discord.cards) == 1, "one card in the channel"
    assert thread_id == message_id, "the thread the first post made"
    assert _jobs() == ["lineup_explain", "policy_check"]
    assert len(discord.alerts) == 1


def test_a_starter_doubtful_then_out_gets_both_alerts_and_the_t20_check(discord):
    """The card is the same (bench them), but OUT is news: its own alert, and now the T-20
    standing rule, which a doubtful starter does not get."""
    FakeReads.payloads = [_payload("DOUBTFUL", 4.0)]
    kickoff.status_check("mambas")
    assert len(discord.cards) == 1 and "policy_check" not in _jobs()
    FakeReads.payloads = [_payload("OUT", 0.0)]
    out = kickoff.status_check("mambas")
    assert out["outcome"] == "unchanged"
    assert len(discord.cards) == 1
    assert [a.split(": ")[-1] for a in discord.alerts] == [
        "Runner Two DOUBTFUL. Swap card posted in the team channel.",
        "Runner Two OUT. Swap card posted in the team channel.",
    ]
    assert "policy_check" in _jobs()


def test_discord_saying_the_thread_exists_is_recognized(monkeypatch):
    body = {"message": "A thread has already been created for this message", "code": 160004}
    monkeypatch.setattr(surface, "_request", lambda *a, **k: httpx.Response(400, json=body))
    with pytest.raises(surface.ThreadExists):
        surface.create_thread("t", 1, 2, "name")
    monkeypatch.setattr(surface, "_request", lambda *a, **k: httpx.Response(403, json={}))
    with pytest.raises(RuntimeError, match="thread failed: 403"):
        surface.create_thread("t", 1, 2, "name")


def test_each_thread_reads_the_thread_of_its_own_card(monkeypatch):
    monkeypatch.setattr(cards, "get_settings", lambda: type("S", (), {"discord_bot_token": "t"}))
    monkeypatch.setattr(cards, "post_message", lambda *a, **k: 50)
    monkeypatch.setattr(cards, "create_thread", lambda *a, **k: 60)
    monkeypatch.setattr(cards, "post_chunks", lambda *a, **k: 1)
    monkeypatch.setattr(cards, "log_channel_post", lambda *a, **k: None)
    cards.LAST_THREAD.id = 1
    other = threading.Thread(
        target=cards.post_decision_card,
        args=(1, "card", "detail"),
        kwargs={"proposal_id": 7, "version": 1, "role": "head_coach", "thread_name": "t"},
    )
    other.start()
    other.join()
    assert cards.LAST_THREAD.id == 1


def _team_id() -> int:
    with session_scope() as s:
        return s.execute(select(Team.id)).scalar_one()


def _ago(**delta) -> str:
    return (datetime.now(UTC) - timedelta(**delta)).isoformat()
