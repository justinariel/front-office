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


def _payload(
    status: str = "QUESTIONABLE",
    points: float = 10.0,
    qb: str = "ACTIVE",
    qb_points: float = 15.0,
    fifth: float | None = None,
) -> dict:
    """One QB slot and one RB slot: Bench Back (8 points) replaces Runner Two below 8; no one
    can replace Quarterback One. `fifth` adds a second bench back, Bench Five, at that many."""
    p = copy.deepcopy(FIXTURE)
    p["settings"]["rosterSettings"]["lineupSlotCounts"] = {"0": 1, "2": 1, "20": 6, "21": 1}
    entries = p["teams"][0]["roster"]["entries"]
    for e in entries:
        player = e["playerPoolEntry"]["player"]
        player["stats"] = _stat({1001: qb_points, RUNNER: points, 1003: 0.0}[e["playerId"]])
        if e["playerId"] == RUNNER:
            player["injuryStatus"] = status
        if e["playerId"] == 1001:
            player["injuryStatus"] = qb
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
    if fifth is not None:
        five = copy.deepcopy(entries[-1])
        five["playerId"] = 1005
        five["playerPoolEntry"]["player"].update(
            {"id": 1005, "fullName": "Bench Five", "stats": _stat(fifth)}
        )
        entries.append(five)
    return p


class FakeReads:
    payloads: list[dict] = []
    opened: list[dict] = []
    during = None  # runs once inside the next read, as if ESPN were slow

    def __init__(self, *a, **k):
        FakeReads.opened.append(k)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def league(self, league_id):
        during, FakeReads.during = FakeReads.during, None
        if during:
            during()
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
        self.edits: list[tuple[int, str]] = []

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

    def edit_message(self, token, channel_id, message_id, content, *, role="gm"):
        self.edits.append((message_id, content))
        return True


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
        set_setting(
            s,
            f"kickoffs:{FIXTURE['seasonId']}:{FIXTURE['scoringPeriodId']}",
            {
                "at": datetime.now(UTC).isoformat(),
                "map": {k: v.isoformat() for k, v in _kickoffs().items()},
            },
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
    monkeypatch.setattr(cards, "edit_message", d.edit_message)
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


def test_a_change_a_failed_check_could_not_card_is_found_again(discord):
    """Discord down to the end of the window: the record stays where it was however long the
    gap, so the next check, in this window or the next, still sees the OUT the failed check
    saved to the snapshot."""
    FakeReads.payloads = [_payload("OUT", 0.0), _payload("OUT", 0.0)]
    discord.down = True
    with pytest.raises(RuntimeError):
        kickoff.status_check("mambas")
    with session_scope() as s:  # the next window opens an hour later
        row = s.get(Setting, f"status_baseline:{_team_id()}")
        row.value = {"v": {**row.value["v"], "at": _ago(hours=1)}}
    discord.down = False
    out = kickoff.status_check("mambas")
    assert [c["name"] for c in out["changes"]] == ["Runner Two"]
    assert len(discord.cards) == 1 and len(discord.alerts) == 1
    assert "policy_check" in _jobs()
    assert FakeReads.opened[-1]["timeout"] == kickoff.READ_TIMEOUT


@pytest.fixture
def general_lane(discord, monkeypatch):
    """The general lane's own lineup run, its Head Coach answering at once."""
    from front_office.agents.head_coach import LineupExplanation

    monkeypatch.setattr(lineup, "EspnReadClient", FakeReads)
    monkeypatch.setattr(lineup, "espn_cookies", lambda *a, **k: {})
    monkeypatch.setattr(lineup, "kickoffs", lambda season, week: _kickoffs())
    monkeypatch.setattr(lineup.Intel, "load", classmethod(lambda cls, *a, **k: None))
    monkeypatch.setattr(
        lineup,
        "explain",
        lambda team_id, context: (LineupExplanation(headline="Bench Runner", bullets=[]), None),
    )
    return discord


def test_a_change_a_general_lane_card_put_to_the_owner_is_not_asked_again(general_lane):
    """League sync cards the OUT while the checks lag (ESPN slow for them) and the owner turns
    the card down: a check that then reads the OUT must not ask again."""
    discord = general_lane
    FakeReads.payloads = [_payload()]
    assert kickoff.status_check("mambas") == {"changes": 0}  # the record: Runner QUESTIONABLE
    FakeReads.payloads = [_payload("OUT", 0.0)]
    lineup.propose_lineup("mambas", review_it=False)  # the general lane's card
    with session_scope() as s:
        s.execute(select(Proposal)).scalar_one().status = "rejected"
    FakeReads.payloads = [_payload("OUT", 0.0)]
    assert kickoff.status_check("mambas") == {"changes": 0}
    assert len(discord.cards) == 1 and discord.alerts == []
    assert "policy_check" not in _jobs()


def test_a_ruling_lifted_since_the_record_does_not_hide_the_next_one(discord):
    """The record still has Runner Two OUT from last week; league sync has seen them healthy
    since. Ruled out again before the window's first check: that is a change."""
    with session_scope() as s:
        set_setting(
            s,
            f"status_baseline:{_team_id()}",
            {"at": _ago(days=3), "players": {str(RUNNER): ["OUT", 0.0]}},
        )
    FakeReads.payloads = [_payload("OUT", 0.0)]
    out = kickoff.status_check("mambas")
    assert [c["name"] for c in out["changes"]] == ["Runner Two"]
    assert len(discord.cards) == 1


def test_a_card_from_an_older_read_does_not_replace_one_from_a_newer_read(general_lane):
    """The 8:45 run reads with Runner Two questionable and spends a minute with the Head Coach;
    meanwhile they are ruled out and the kickoff card benches them. The 8:45 card, with other
    moves from its older read, must not replace it."""
    discord = general_lane
    FakeReads.payloads = [_payload("OUT", 0.0, fifth=5.0)]
    kickoff.status_check("mambas")
    out = lineup.propose_lineup(
        "mambas",
        review_it=False,
        payload=_payload("QUESTIONABLE", 7.0, fifth=9.0),
        read_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    assert out["outcome"] == "stale" and len(discord.cards) == 1
    with session_scope() as s:
        card = s.execute(select(Proposal)).scalar_one()
        assert card.status == "open" and {i["player_id"] for i in card.items} == {RUNNER, 1004}
    assert "policy_check" in _jobs()


def test_a_check_that_defers_to_a_newer_card_leaves_the_change_if_that_card_never_went_out(
    general_lane,
):
    """A general-lane card read after this check started, and its post failed. The check
    defers to it ('stale') but must not mark the change acted on: the next check posts it."""
    discord = general_lane
    FakeReads.payloads = [_payload()]
    kickoff.status_check("mambas")
    discord.down = True
    with pytest.raises(RuntimeError):
        lineup.propose_lineup(
            "mambas",
            review_it=False,
            payload=_payload("OUT", 0.0, fifth=9.0),
            read_at=datetime.now(UTC) + timedelta(minutes=1),
        )
    discord.down = False
    FakeReads.payloads = [_payload("OUT", 0.0, fifth=5.0)]
    assert kickoff.status_check("mambas")["outcome"] == "stale"
    with session_scope() as s:  # time passes: the next check reads after that card
        card = s.execute(select(Proposal)).scalar_one()
        card.sources = [{**card.sources[0], "read_at": _ago(minutes=1)}]
    FakeReads.payloads = [_payload("OUT", 0.0, fifth=5.0)]
    out = kickoff.status_check("mambas")
    assert [c["name"] for c in out["changes"]] == ["Runner Two"]
    assert len(discord.cards) == 1 and len(discord.alerts) == 1
    assert "policy_check" in _jobs()


def test_a_slow_read_stored_after_a_card_does_not_undo_what_the_card_asked(general_lane):
    """A check's read hangs; meanwhile the general lane reads Runner Two OUT, posts its card and
    the owner turns it down. The check's older read (Runner questionable) is stored after that
    card: it must not count as newer than the card's read, or the next check asks again."""
    discord = general_lane

    def general_card_meanwhile():
        lineup.propose_lineup("mambas", review_it=False, payload=_payload("OUT", 0.0, fifth=9.0))
        with session_scope() as s:
            s.execute(select(Proposal)).scalar_one().status = "rejected"

    FakeReads.payloads = [_payload()]
    kickoff.status_check("mambas")
    FakeReads.during = general_card_meanwhile
    FakeReads.payloads = [_payload()]
    assert kickoff.status_check("mambas") == {"changes": 0}
    FakeReads.payloads = [_payload("OUT", 0.0, fifth=9.0)]
    assert kickoff.status_check("mambas") == {"changes": 0}
    assert len(discord.cards) == 1 and discord.alerts == []


def test_an_older_read_never_moves_the_record_back(discord):
    """A general-lane card can go out minutes after its read (the Head Coach), past a check
    that read later."""
    team_id = _team_id()
    with session_scope() as s:
        kickoff.record_acted_on(s, team_id, _payload("OUT", 0.0), 1, datetime.now(UTC))
        kickoff.record_acted_on(s, team_id, _payload(), 1, datetime.now(UTC) - timedelta(minutes=2))
        players = s.get(Setting, f"status_baseline:{team_id}").value["v"]["players"]
    assert players[str(RUNNER)] == ["OUT", 0.0]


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


def test_an_out_starter_the_card_cannot_move_gets_no_standing_rule(discord):
    """The card benches a doubtful Runner Two; then Quarterback One, whom no one can replace, is
    ruled out. The card stays the same, and the T-20 rule (which acts for the owner) must not
    take it up: the rule is for swapping out the player ruled out, and the card does not."""
    FakeReads.payloads = [_payload("DOUBTFUL", 4.0)]
    kickoff.status_check("mambas")
    FakeReads.payloads = [_payload("DOUBTFUL", 4.0, qb="OUT", qb_points=0.0)]
    out = kickoff.status_check("mambas")
    assert out["outcome"] == "unchanged" and len(discord.cards) == 1
    assert "policy_check" not in _jobs()


def test_an_expired_card_with_the_same_moves_is_posted_again(discord):
    """Last week's card, never decided, is still 'open'. This week the same swap is needed: it
    must be posted, not taken for the old card while #alerts says a card went out."""
    FakeReads.payloads = [_payload("DOUBTFUL", 4.0)]
    kickoff.status_check("mambas")
    with session_scope() as s:
        old = s.execute(select(Proposal)).scalar_one()
        old.expires_at = datetime.now(UTC) - timedelta(days=5)
        old_message = old.discord_message_id
    FakeReads.payloads = [_payload("OUT", 0.0)]
    out = kickoff.status_check("mambas")
    assert out["outcome"] == "superseded" and len(discord.cards) == 2
    assert discord.edits == [(old_message, "Superseded by a newer card below.")]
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


def _kickoffs() -> dict[str, datetime]:
    kick = datetime.now(UTC) + timedelta(minutes=70)
    return {"CHI": kick, "KC": kick, "DEN": kick}


def test_an_older_read_never_overwrites_a_row_refreshed_by_a_newer_one(discord):
    """Same tags, so the newer read refreshes the row in place: it must carry the row's time
    forward, or an older read stored after it puts the older projection back."""
    from front_office.espn.store import latest_snapshot, store_snapshot

    t0 = datetime.now(UTC)
    with session_scope() as s:
        team = s.get(Team, _team_id())
        store_snapshot(s, team, _payload("DOUBTFUL", 8.0), t0)
        store_snapshot(s, team, _payload("DOUBTFUL", 0.0), t0 + timedelta(seconds=60))
        store_snapshot(s, team, _payload("DOUBTFUL", 8.0), t0 + timedelta(seconds=30))
        latest = latest_snapshot(s, team.id)
        statuses = kickoff.roster_statuses(latest.payload, 1)
    assert statuses[str(RUNNER)] == ["DOUBTFUL", 0.0]
