"""Zero-slot cards against the database (D62). On 2026-10-18 the Mambas started Sam LaPorta on
his bye: the Sunday 8:45 run said "No action needed", the league-sync path queued nothing, and no
free-agent card came. These run the real paths with ESPN and Discord faked."""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import delete, select

from front_office.agents.head_coach import LineupExplanation
from front_office.analysis.intel import Intel
from front_office.chat import cards, surface
from front_office.db.models import (
    Approval,
    DecisionRecord,
    EspnAccount,
    Execution,
    Job,
    LeagueSnapshot,
    NewsItem,
    Projection,
    Proposal,
    Setting,
    Team,
)
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.writes import WriteResult
from front_office.execution import executor
from front_office.jobs import handlers
from front_office.jobs.queue import FAST_KINDS
from front_office.news import kickoff
from front_office.proposals import lineup, roster, slot_fill
from front_office.proposals.service import create_or_supersede, decide, open_proposal
from front_office.settings import get_settings
from tests.unit.fixtures import mambas_week7 as M

OWNER = 801687583599230996
ALERTS = 5
REAL_WAITS = slot_fill.waits


class FakeDiscord:
    """A repeat nonce returns the first message; posts are kept by channel."""

    def __init__(self):
        self.next_id = 1000
        self.by_nonce: dict[str, int] = {}
        self.posts: list[tuple[int, str]] = []
        self.edits: list[tuple[int, str]] = []
        self.events: list[str] = []

    def post_message(self, token, channel_id, content, *, role="ops", components=None, nonce=None):
        if nonce in self.by_nonce:
            return self.by_nonce[nonce]
        self.next_id += 1
        if nonce:
            self.by_nonce[nonce] = self.next_id
        self.posts.append((channel_id, content))
        self.events.append("card" if components else "post")
        return self.next_id

    def create_thread(self, token, channel_id, message_id, name):
        return message_id

    def post_chunks(self, token, channel_id, text, *, role="ops", limit=1900):
        return 1

    def edit_message(self, token, channel_id, message_id, content, *, role="gm"):
        self.edits.append((message_id, content))
        return True

    def cards(self, channel=777) -> list[str]:
        return [c for ch, c in self.posts if ch == channel and c.startswith("**Decision")]

    def lines(self, channel=777) -> list[str]:
        return [c for ch, c in self.posts if ch == channel and not c.startswith("**Decision")]


class _Intel:
    def profile(self, player):
        return {}


def two_teams() -> dict:
    """Our second team in the league, Good Locker Room Guy, with the same week: its own TE on
    bye and no one behind him (ids offset by 1000)."""
    p = M.payload()
    entries = copy.deepcopy(p["teams"][0]["roster"]["entries"])
    for e in entries:
        e["playerId"] += 1000
        e["playerPoolEntry"]["player"]["id"] += 1000
    p["teams"][1]["roster"]["entries"] = entries
    return p


@pytest.fixture
def world(engine, monkeypatch):
    def clean():
        with session_scope() as s:
            for model in (
                Job,
                Execution,
                Approval,
                DecisionRecord,
                Proposal,
                Projection,
                LeagueSnapshot,
                NewsItem,
            ):
                s.execute(delete(model))
            s.execute(delete(Team))
            s.execute(delete(EspnAccount))
            s.execute(delete(Setting))

    clean()
    now = datetime.now(UTC)
    kick = (now + timedelta(hours=5)).replace(microsecond=0)
    with session_scope() as s:
        acct = EspnAccount(name="z", secret_ref="espn:z")
        s.add(acct)
        s.flush()
        for slug, espn_id, name, channel in (
            ("mambas", 1, "The Mambas", 777),
            ("locker-room-guy", 2, "Good Locker Room Guy", 778),
        ):
            s.add(
                Team(
                    slug=slug,
                    league_id=1,
                    espn_team_id=espn_id,
                    team_name=name,
                    account_id=acct.id,
                    validated_at=now,
                    discord_channel_id=channel,
                )
            )
        s.flush()
        set_setting(
            s,
            f"kickoffs:{M.SEASON}:{M.WEEK}",
            {"at": now.isoformat(), "map": {k: v.isoformat() for k, v in M.kickoffs(kick).items()}},
        )
        set_setting(
            s,
            f"pro_schedule:v2:{M.SEASON}",
            {"at": now.isoformat(), "value": {"DET": {"bye": M.WEEK, "opponents": {}}}},
        )
    M.Reads.reset()
    settings = get_settings().model_copy(update={"discord_bot_token": "t"})
    for module in (slot_fill, roster, lineup, cards, kickoff, executor):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    for module in (slot_fill, roster, lineup, kickoff, executor):
        monkeypatch.setattr(module, "EspnReadClient", M.Reads)
        monkeypatch.setattr(module, "espn_cookies", lambda *a, **k: {"SWID": "{x}"})
    monkeypatch.setattr(handlers, "_client_for", lambda session, account, **k: M.Reads())
    monkeypatch.setattr(roster.Intel, "load", classmethod(lambda cls, *a, **k: _Intel()))
    monkeypatch.setattr(
        lineup.Intel, "load", classmethod(lambda cls, s, season, period, **k: Intel(season, period))
    )
    monkeypatch.setattr(lineup, "kickoffs", lambda season, week: M.kickoffs(kick))
    monkeypatch.setattr(slot_fill, "waits", lambda hole, now, tz: None)
    from front_office.agents import reviewer

    def review(**kw):
        return {
            "model": "sol",
            "verdict": "concur",
            "confidence": 70,
            "one_line": "fine",
            "concerns": [],
            "better_option": None,
        }

    monkeypatch.setattr(reviewer, "review", review)
    d = FakeDiscord()
    for module in (cards, surface):
        monkeypatch.setattr(module, "post_message", d.post_message)
    monkeypatch.setattr(lineup, "post_message", d.post_message)
    monkeypatch.setattr(lineup, "log_channel_post", lambda *a, **k: None)
    monkeypatch.setattr(cards, "create_thread", d.create_thread)
    monkeypatch.setattr(cards, "post_chunks", d.post_chunks)
    monkeypatch.setattr(cards, "edit_message", d.edit_message)
    monkeypatch.setattr(cards, "channel_id_for", lambda name: ALERTS)
    monkeypatch.setattr(lineup.time, "sleep", lambda s: None)
    yield {"discord": d, "kick": kick, "now": now}
    clean()


def _team(slug="mambas") -> Team:
    with session_scope() as s:
        return s.execute(select(Team).where(Team.slug == slug)).scalar_one()


def _cards(slug="mambas") -> list[Proposal]:
    with session_scope() as s:
        t = s.execute(select(Team).where(Team.slug == slug)).scalar_one()
        return list(
            s.execute(select(Proposal).where(Proposal.team_id == t.id).order_by(Proposal.id))
            .scalars()
            .all()
        )


def _jobs(kind=None) -> list[Job]:
    with session_scope() as s:
        q = select(Job).order_by(Job.id)
        if kind:
            q = q.where(Job.kind == kind)
        return list(s.execute(q).scalars().all())


def _fill(slug="mambas", payload=None, **kw):
    return slot_fill.fill_zero_slots(slug, payload or M.payload(), datetime.now(UTC), **kw)


def _set(proposal_id: int, **fields) -> None:
    with session_scope() as s:
        p = s.get(Proposal, proposal_id)
        for k, v in fields.items():
            setattr(p, k, v)


def _approve(proposal_id: int) -> int:
    with session_scope() as s:
        out = decide(
            s,
            proposal_id=proposal_id,
            version=s.get(Proposal, proposal_id).version,
            decision="approve",
            user_id=OWNER,
            owner_id=OWNER,
            message_id=1,
        )
        assert out.status == "approved", out
        return out.execution_id


def test_the_scheduled_run_names_the_zero_slot_and_posts_the_card(world, monkeypatch):
    d = world["discord"]
    seen = []

    def explain(team_id, context):
        d.events.append("explain")
        seen.append(context)
        return LineupExplanation(headline="Hold", bullets=["Adams over Dowdle."]), None

    monkeypatch.setattr(lineup, "explain", explain)
    out = lineup.propose_lineup("mambas", scheduled=True, post=True, payload=M.payload())
    [card] = d.cards()
    assert card.startswith("**Decision: Add Hunter Henry, drop Tyjae Spears for this week's TE?**")
    [post] = [c for c in d.lines() if "scores 0" in c]
    assert post.startswith(
        "**TE scores 0: Sam LaPorta is on bye; no one on the bench can play TE.** "
        f"Free-agent card #{_cards()[0].id} (Hunter Henry) is up."
    )
    assert "No action needed" not in post and "no projection" not in post
    assert d.events.index("card") < d.events.index("explain"), "the fill runs before the Coach"
    assert seen[0]["zero_slots"][0]["zero"].startswith("TE scores 0: Sam LaPorta is on bye")
    assert out["zero_slots"][0]["kind"] == "card"


def test_a_lineup_card_with_other_moves_carries_the_zero_slot_line(world, monkeypatch):
    p = M.payload()
    adams = M.entry(p, 7)["playerPoolEntry"]["player"]
    adams["stats"] = M.stats(5.0, 210.0)  # Dowdle (12.5) now takes the FLEX
    monkeypatch.setattr(
        lineup,
        "explain",
        lambda team_id, context: (
            LineupExplanation(
                headline="Start Dowdle over Adams (+7.5)",
                bullets=["Adams has a thin role.", "Dowdle's carries are up.", "Third bullet."],
            ),
            None,
        ),
    )
    lineup.propose_lineup("mambas", scheduled=True, post=True, payload=p, review_it=False)
    lineup_card = next(c for c in world["discord"].cards() if "Dowdle" in c)
    bullets = [x for x in lineup_card.split("\n") if x.startswith("• ")]
    hole = next(p for p in _cards() if p.origin == "zero_slot")
    assert (
        "• TE scores 0: Sam LaPorta is on bye; no one on the bench can play TE. "
        f"Free-agent card #{hole.id} (Hunter Henry) is up."
    ) in bullets
    assert len(bullets) <= 5 and "Third bullet." not in lineup_card


def test_the_fill_posts_one_exact_card_and_reads_the_league_once(world):
    out = _fill()
    [p] = _cards()
    assert out["holes"][0]["kind"] == "card"
    assert (p.kind, p.origin, p.status) == ("add_drop", "zero_slot", "open")
    assert p.sources[0]["zero_slot"]["key"] == "p6"
    assert p.expires_at == world["kick"] - timedelta(minutes=15)
    assert p.reasoning.startswith(
        "**Decision: Add Hunter Henry, drop Tyjae Spears for this week's TE?**"
    )
    assert [(i["type"], i["player_id"]) for i in p.items] == [("ADD", 602), ("DROP", 12)]
    lines = p.reasoning.split("\n")
    assert (
        lines[1] == "• TE scores 0 as set: Sam LaPorta is on bye; no one on the bench can play TE."
    )
    assert lines[2].startswith("• Hunter Henry: 8.4 this week (SEA, ")
    assert lines[2].endswith("126 season, 41% owned.")
    assert lines[3] == (
        "• Drop cost: Tyjae Spears projects 150, 41% owned, coin flip; free-agent RBs project "
        "up to 175."
    )
    assert lines[5].startswith("• Confidence: projection odds ") and "sol: concur" in lines[5]
    assert sum(1 for x in lines if x.startswith("• ")) == 5
    assert M.Reads.league_reads == 0, "the caller's read, not a second one"


def test_shadow_mode_says_approving_sends_nothing(world):
    _fill()
    shadow = _cards()[0].reasoning.split("\n")[4]
    by = (world["kick"] - timedelta(minutes=15)).astimezone(ZoneInfo(get_settings().timezone))
    when = by.strftime("%-I:%M%p").replace("AM", "am").replace("PM", "pm")
    assert shadow == (
        "• Shadow mode: approving sends nothing; add and start Hunter Henry at TE in the "
        f"ESPN app by {when}."
    )
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
    _set(_cards()[0].id, status="withdrawn")
    _fill()
    assert _cards()[-1].reasoning.split("\n")[4] == (
        "• Approve and the start card follows within a minute."
    )


def test_a_second_run_posts_nothing_a_rejection_is_final_and_silence_is_not_reposted(world):
    d = world["discord"]
    _fill()
    _fill()
    assert len(_cards()) == 1 and len(d.cards()) == 1
    first = _cards()[0]
    _set(first.id, status="rejected")
    out = _fill()
    assert len(_cards()) == 1 and out["holes"][0]["kind"] == "passed"
    _set(first.id, status="open", expires_at=datetime.now(UTC) - timedelta(minutes=1))
    assert _fill()["holes"][0]["kind"] == "expired" and len(_cards()) == 1


def test_a_voided_card_gets_one_more_and_never_a_third(world):
    _fill()
    _set(_cards()[0].id, status="stale")  # the add was taken before the owner tapped
    _fill()
    first, second = _cards()
    assert first.proposal_key != second.proposal_key, "a new chain, not a new version"
    assert [i["name"] for i in second.items if i["type"] == "ADD"] == ["Cole Kmet"]
    _set(second.id, status="not_applied")
    assert _fill()["holes"][0]["kind"] == "failed" and len(_cards()) == 2


def test_an_open_card_whose_add_left_the_pool_is_superseded_once(world):
    d = world["discord"]
    _fill()
    gone = copy.deepcopy(M.POOL)
    gone[6][1]["status"] = "ONTEAM"  # a rival took Hunter Henry
    M.Reads.source = gone
    _fill()
    first, second = _cards()
    assert (first.status, second.status, second.version) == ("superseded", "open", 2)
    assert first.proposal_key == second.proposal_key
    assert [(i["type"], i["name"]) for i in second.items] == [
        ("ADD", "Cole Kmet"),
        ("DROP", "Tyjae Spears"),
    ]
    assert d.edits[-1][1] == "Superseded by a newer card below."
    gone[6][0]["status"] = "ONTEAM"  # and then Kmet
    _fill()
    assert len(_cards()) == 2, "superseded once; the executor's recheck has the rest"


def test_a_rejected_hole_card_refuses_its_drop_for_the_next_hole(world):
    """D52: the owner said no to dropping Spears; the K hole that opens later drops another."""
    _fill()
    p = _cards()[0]
    with session_scope() as s:
        decide(
            s,
            proposal_id=p.id,
            version=1,
            decision="reject",
            user_id=OWNER,
            owner_id=OWNER,
            message_id=1,
        )
        now = datetime.now(UTC).isoformat()
        schedule = {
            "DET": {"bye": M.WEEK, "opponents": {}},
            "JAX": {"bye": M.WEEK, "opponents": {}},
        }
        set_setting(s, f"pro_schedule:v2:{M.SEASON}", {"at": now, "value": schedule})
    payload = M.payload()
    M.on_bye(payload, M.LITTLE)
    out = {o["label"]: o for o in _fill(payload=payload)["holes"]}
    assert out["TE"]["kind"] == "passed" and out["K"]["kind"] == "card"
    k = _cards()[-1]
    assert [(i["type"], i["name"]) for i in k.items] == [
        ("ADD", "Spare K"),
        ("DROP", "Makai Lemon"),
    ]


def test_a_structural_refusal_gets_the_line_not_another_card(world):
    d = world["discord"]
    _fill()
    p = _cards()[0]
    ex_id = _approve(p.id)
    with session_scope() as s:
        s.get(Execution, ex_id).reconciliation = {"messages": ["Roster limit reached"]}
    _set(p.id, status="rejected_by_espn")
    out = _fill()
    assert len(_cards()) == 1 and out["holes"][0]["kind"] == "note"
    [line] = [x for x in d.lines() if "ESPN refused" in x]
    assert line.startswith("TE scores 0: Sam LaPorta is on bye. ESPN refused card #")
    _fill()
    assert len([x for x in d.lines() if "ESPN refused" in x]) == 1, "once per hole per week"


def test_a_waivers_only_pool_posts_and_records_nothing_until_a_free_agent_appears(world):
    d = world["discord"]
    waivers = copy.deepcopy(M.POOL)
    for rows in waivers.values():
        for e in rows:
            e["status"] = "WAIVERS"
    M.Reads.source = waivers
    out = _fill()
    assert out["holes"][0]["kind"] == "pool_waivers"
    assert _cards() == [] and d.posts == []
    with session_scope() as s:
        team_id = s.execute(select(Team.id).where(Team.slug == "mambas")).scalar_one()
        assert not get_setting(s, f"zero_slot_note:{team_id}:{M.SEASON}:{M.WEEK}")
    M.Reads.source = copy.deepcopy(M.POOL)
    _fill()
    assert len(_cards()) == 1


def test_maybe_propose_queues_one_fill_and_none_for_a_settled_hole(world):
    team = _team()
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(team), M.payload())
        handlers._maybe_propose(s, s.merge(team), M.payload())
    assert [j.kind for j in _jobs()] == ["slot_fill"]
    assert M.Reads.league_reads == M.Reads.pool_reads == M.Reads.entry_reads == 0
    _fill()
    with session_scope() as s:
        s.execute(delete(Job))
    M.Reads.reset()
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(team), M.payload())
    assert _jobs() == [] and M.Reads.pool_reads == 0


def test_maybe_propose_queues_the_lineup_card_when_a_zero_leaves_at_no_gain(world):
    p = M.payload()
    bench_te = copy.deepcopy(M.entry(p, 16))
    bench_te["playerId"] = 99
    bench_te["playerPoolEntry"]["player"].update(
        {"id": 99, "fullName": "Bench TE", "eligibleSlots": M.ELIG["TE"], "stats": []}
    )
    p["teams"][0]["roster"]["entries"].append(bench_te)
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), p)
    assert [j.kind for j in _jobs()] == ["lineup_proposal"], "no projection beats a sure zero"


def test_the_period_flip_hole_waits_for_wednesday_and_quiet_hours_hold_a_late_card():
    tz = ZoneInfo("America/Los_Angeles")
    bye = slot_fill.H.Hole("p6", 6, 0, "TE", 6, "Sam LaPorta", "on bye", None, True)
    tue = datetime(2026, 10, 20, 9, 0, tzinfo=tz).astimezone(UTC)
    wed = datetime(2026, 10, 21, 10, 0, tzinfo=tz).astimezone(UTC)
    assert REAL_WAITS(bye, tue, tz) == "wednesday"
    assert REAL_WAITS(bye, wed, tz) is None
    thursday_game = slot_fill.H.Hole(
        "p2", 2, 0, "RB", 2, "Derrick Henry", "OUT", datetime(2026, 10, 22, 17, 15, tzinfo=tz), True
    )
    assert REAL_WAITS(thursday_game, tue, tz) == "wednesday"
    wednesday_night = datetime(2026, 10, 21, 20, 0, tzinfo=tz)
    early = slot_fill.H.Hole("p2", 2, 0, "RB", 2, "X", "OUT", wednesday_night, True)
    assert REAL_WAITS(early, tue, tz) is None, "its deadline comes before Wednesday 22:00"
    night = datetime(2026, 10, 23, 23, 30, tzinfo=tz).astimezone(UTC)  # Friday 11:30pm
    assert REAL_WAITS(bye, night, tz) == "quiet"
    sunday = slot_fill.H.Hole(
        "p1", 0, 0, "QB", 1, "Y", "OUT", datetime(2026, 10, 25, 10, 0, tzinfo=tz), True
    )
    saturday_night = datetime(2026, 10, 24, 23, 0, tzinfo=tz).astimezone(UTC)
    assert REAL_WAITS(sunday, saturday_night, tz) is None, "the deadline is within 12 hours"


def test_the_flip_hole_queues_nothing_before_wednesday(world, monkeypatch):
    monkeypatch.setattr(slot_fill, "waits", REAL_WAITS)
    tuesday = datetime(2026, 10, 20, 16, 0, tzinfo=UTC)  # 9:00am PT
    with session_scope() as s:
        slot_fill.enqueue_slot_fill(s, s.merge(_team()), M.payload(), tuesday)
    assert _jobs() == [], "the Wednesday 10:00 pass takes it"
    friday_night = datetime(2026, 10, 24, 6, 30, tzinfo=UTC)  # Friday 11:30pm PT
    with session_scope() as s:
        slot_fill.enqueue_slot_fill(s, s.merge(_team()), M.payload(), friday_night)
    [job] = _jobs("slot_fill")
    assert job.run_at == datetime(2026, 10, 24, 14, 0, tzinfo=UTC), "Saturday 7:00am PT"


def test_hole_cards_and_personnel_cards_never_supersede_each_other(world):
    _fill()
    hole = _cards()[0]
    with session_scope() as s:
        agent, outcome = create_or_supersede(
            s,
            team_id=hole.team_id,
            kind="add_drop",
            scoring_period=M.WEEK,
            items=[{"type": "ADD", "player_id": 404, "name": "Josh Downs"}],
            reasoning="**Decision: Add Josh Downs**",
            expected_gain=10,
            sources=[{"source": "espn_snapshot"}],
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            report_id=None,
        )
        assert outcome == "created"
        assert open_proposal(s, hole.team_id, "add_drop").id == agent.id
        found = open_proposal(s, hole.team_id, "add_drop", origin="zero_slot", key="p6")
        assert found.id == hole.id
    assert {p.status for p in _cards()} == {"open"}


def test_the_personnel_scan_leaves_alone_what_a_hole_card_holds(world, monkeypatch):
    from front_office.agents import opportunity
    from front_office.agents.personnel import RosterDecision

    _fill()
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == "mambas")).scalar_one()
        s.add(
            LeagueSnapshot(
                team_id=team.id,
                season=M.SEASON,
                scoring_period=M.WEEK,
                payload=M.payload(),
                content_hash="z",
                settings_hash="s",
            )
        )
    opportunities = [
        {"add": "Hunter Henry", "season_gain": 1, "drop": "Tyjae Spears"},
        {"add": "Josh Downs", "season_gain": 9, "drop": "Tyjae Spears"},
    ]
    monkeypatch.setattr(
        opportunity, "scan", lambda *a, **k: {"week": 7, "opportunities": opportunities}
    )
    monkeypatch.setattr(opportunity.Intel, "load", classmethod(lambda cls, *a, **k: Intel(2026, 7)))
    monkeypatch.setattr(opportunity, "espn_cookies", lambda *a, **k: {})
    monkeypatch.setattr(opportunity, "watchlist", lambda s: {})
    ctx = opportunity.personnel_context("mambas")
    assert [o["add"] for o in ctx["opportunities"]] == ["Josh Downs"]
    assert ctx["zero_slots"][0]["why"] == "Sam LaPorta is on bye"
    assert ctx["open_hole_cards"][0]["drop"] == "Tyjae Spears"
    decision = RosterDecision(
        decision="propose",
        add="Josh Downs",
        drop="Tyjae Spears",
        horizon="season",
        reasons=["target share"],
        confidence=60,
    )
    monkeypatch.setattr(opportunity, "decide_roster_move", lambda team_id, ctx: (decision, None))
    posted = []
    monkeypatch.setattr(roster, "propose_add_drop", lambda *a, **k: posted.append(a))
    out = opportunity.roster_scan("mambas")
    assert not out["posted"] and posted == []
    assert out["reason"].startswith("Tyjae Spears is the drop on open card #")


def test_two_of_our_teams_never_card_the_same_free_agent(world):
    M.Reads.reset(two_teams())
    _fill(payload=two_teams())
    _fill("locker-room-guy", payload=two_teams())
    [mine] = _cards()
    [theirs] = _cards("locker-room-guy")
    assert [i["name"] for i in mine.items if i["type"] == "ADD"] == ["Hunter Henry"]
    assert [i["name"] for i in theirs.items if i["type"] == "ADD"] == ["Cole Kmet"]
    assert "Hunter Henry is on The Mambas' card; this is the next best." in theirs.reasoning


def _with_a_te_added(payload: dict, add=(602, "Hunter Henry"), drop=M.SPEARS) -> dict:
    p = copy.deepcopy(payload)
    te = M.fa(add[0], add[1], "TE", "SEA", 8.4, 126.0, 41.0)["player"]
    p["teams"][0]["roster"]["entries"] = [
        e for e in p["teams"][0]["roster"]["entries"] if e["playerId"] != drop
    ] + [{"playerId": add[0], "lineupSlotId": 20, "playerPoolEntry": {"player": te}}]
    return p


def test_the_owner_filling_the_slot_withdraws_the_card(world):
    d = world["discord"]
    _fill()
    card = _cards()[0]
    filled = _with_a_te_added(M.payload())
    with session_scope() as s:
        edits = handlers._maybe_propose(s, s.merge(_team()), filled)
    slot_fill.apply_edits(edits)
    assert _cards()[0].status == "withdrawn"
    assert d.edits[-1][1].endswith("No longer needed: TE is filled.")
    with session_scope() as s:
        out = decide(
            s,
            proposal_id=card.id,
            version=1,
            decision="approve",
            user_id=OWNER,
            owner_id=OWNER,
            message_id=1,
        )
    assert out.status == "already_decided" and out.message == "Already withdrawn."


class FakeWrites:
    calls = 0

    def __init__(self, *a, **k):
        pass

    def add_drop(self, league_id, team_id, period, add_id, drop_id):
        FakeWrites.calls += 1
        M.Reads.league_payload = _with_a_te_added(M.Reads.league_payload or M.payload())
        return WriteResult(200, {"status": "EXECUTED", "id": "tx"}, True, "tx")


def _live(monkeypatch):
    FakeWrites.calls = 0
    monkeypatch.setattr(executor, "EspnWriteClient", FakeWrites)
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")


def test_an_approval_after_the_owner_filled_the_slot_is_not_sent(world, monkeypatch):
    _live(monkeypatch)
    _fill()
    ex_id = _approve(_cards()[0].id)
    # He added another TE in the app, dropping someone else.
    M.Reads.league_payload = _with_a_te_added(M.payload(), add=(601, "Cole Kmet"), drop=16)
    assert executor.run_execution(ex_id, "tok") == {"failed": "no_longer_needed"}
    assert FakeWrites.calls == 0 and _cards()[0].status == "stale"
    assert _jobs("slot_fill") == [], "no retry for a hole that is gone"


def test_a_taken_add_is_stale_and_queues_the_next_card(world, monkeypatch):
    _live(monkeypatch)
    _fill()
    ex_id = _approve(_cards()[0].id)
    taken = copy.deepcopy(M.POOL)
    taken[6][1]["status"] = "ONTEAM"
    M.Reads.source = taken
    assert executor.run_execution(ex_id, "tok")["failed"] == "state_changed"
    assert _cards()[0].status == "stale"
    assert [j.idempotency_key for j in _jobs("slot_fill")] == [f"slot_fill:mambas:retry-{ex_id}"]


def test_a_verified_hole_add_is_started_by_a_deterministic_card(world, monkeypatch):
    _live(monkeypatch)
    _fill()
    ex_id = _approve(_cards()[0].id)
    assert executor.run_execution(ex_id, "tok") == {"verified": True}
    [job] = _jobs("lineup_start")
    assert job.kind in FAST_KINDS and job.payload == {"slug": "mambas", "added": "Hunter Henry"}

    def no_model(*a, **k):
        raise AssertionError("the start card calls no model")

    monkeypatch.setattr(lineup, "explain", no_model)
    out = handlers.lineup_start_job(job.payload)
    start = [p for p in _cards() if p.kind == "lineup"]
    assert out["outcome"] == "created" and len(start) == 1
    assert {(i["name"], i["to_slot"]) for i in start[0].items} == {
        ("Hunter Henry", 6),
        ("Sam LaPorta", 20),
    }
    assert "Trigger: Hunter Henry now ADDED." in start[0].reasoning
    assert [j.kind for j in _jobs("lineup_explain")] == ["lineup_explain"]


def test_a_starter_ruled_out_with_no_one_behind_him_queues_the_fast_fill(world):
    d = world["discord"]
    team = _team()
    with session_scope() as s:
        s.add(
            LeagueSnapshot(
                team_id=team.id,
                season=M.SEASON,
                scoring_period=M.WEEK,
                payload=M.payload(),
                content_hash="k0",
                settings_hash="s",
            )
        )
    kickoff.status_check("mambas")  # the record: everyone as he is
    out_qb = M.payload()
    M.entry(out_qb, 1)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    M.Reads.reset(out_qb)
    out = kickoff.status_check("mambas")
    assert [c["name"] for c in out["changes"]] == ["Lamar Jackson"]
    [job] = _jobs("slot_fill_fast")
    assert job.kind in FAST_KINDS and job.priority == 0
    assert (
        ALERTS,
        (
            "⚠️ The Mambas: Lamar Jackson OUT; no one on the bench can play QB. "
            "Free-agent check running."
        ),
    ) in d.posts
    handlers.slot_fill_fast_job(job.payload)
    qb = [p for p in _cards() if p.origin == "zero_slot"]
    assert [i["name"] for i in qb[0].items if i["type"] == "ADD"] == ["Backup QB"]


def test_an_ir_player_who_lost_his_tag_blocks_the_card_with_a_line(world):
    d = world["discord"]
    p = M.payload()
    p["teams"][0]["roster"]["entries"].append(
        {
            "playerId": 17,
            "lineupSlotId": 21,
            "playerPoolEntry": {
                "player": M.player(17, "Healed Back", "RB", "KC", 9.0, 120.0, 60.0, "ACTIVE")
            },
        }
    )
    out = _fill(payload=p)
    assert _cards() == [] and out["holes"][0]["kind"] == "note"
    [line] = d.lines()
    assert line.startswith("TE scores 0: Sam LaPorta is on bye. ESPN refuses every add while")
    assert "Healed Back" in line


def test_a_bench_with_no_replaceable_player_gets_one_line_and_the_gm_path(world):
    d = world["discord"]
    thin = {k: v for k, v in copy.deepcopy(M.POOL).items() if k in (6,)}
    M.Reads.source = thin
    _fill()
    _fill()
    assert _cards() == []
    [line] = d.lines()
    assert line == (
        "TE scores 0: Sam LaPorta is on bye. Best free agent Hunter Henry (8.4). Every bench "
        "player has a rest-of-season role (cheapest: Tyjae Spears, 150, coin flip). Say 'add "
        "Hunter Henry, drop Tyjae Spears' and the GM posts it."
    )


def test_the_briefing_lists_the_zero_slots_and_their_cards(world):
    from front_office.agents import briefing

    _fill()
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == "mambas")).scalar_one()
        s.add(
            LeagueSnapshot(
                team_id=team.id,
                season=M.SEASON,
                scoring_period=M.WEEK,
                payload=M.payload(),
                content_hash="b",
                settings_hash="s",
            )
        )
        s.flush()
        ctx = briefing._team_context(s, team, datetime.now(UTC) - timedelta(days=1), "UTC")
    assert ctx["zero_slots"][0]["slot"] == "TE"
    assert ctx["zero_slots"][0]["why"] == "Sam LaPorta is on bye"
    assert ctx["hole_card_ids"] == [_cards()[0].id]


# ---- review fixes ----------------------------------------------------------------------


def _hole_card(key: str, slot: int, add: int, status: str = "open"):
    from types import SimpleNamespace

    return SimpleNamespace(
        sources=[{"zero_slot": {"key": key, "slot": slot}}],
        items=[{"type": "ADD", "player_id": add}],
        status=status,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def test_a_hole_whose_card_went_through_takes_the_key_of_the_card_still_pending():
    from front_office.analysis import holes as H

    def hole(key, starter_id):
        return H.Hole(key, 2, 0, "RB", starter_id, "x", "on bye", None, True)

    done, pending = _hole_card("p2", 2, 205, "executed"), _hole_card("p3", 2, 206)
    # 205 is on the roster, but the optimizer kept Henry (p2) and benched Hall (p3).
    found = [hole("p2", 2)]
    slot_fill.resolve_keys(found, [done, pending], {2, 3, 205})
    assert found[0].key == "p3", "the pending card keeps its hole"
    found = [hole("p2", 2)]
    slot_fill.resolve_keys(found, [done, pending], {2, 3})  # 205 not added yet
    assert found[0].key == "p2"
    flex = [H.Hole("empty:23#0", 23, 0, "FLEX", None, None, "empty", None, True)]
    slot_fill.resolve_keys(flex, [_hole_card("p2", 2, 205, "executed")], {205})
    assert flex[0].key == "empty:23#0", "a done card's key is never taken"


def test_an_older_read_cannot_withdraw_a_card_from_a_newer_one(world):
    before = datetime.now(UTC) - timedelta(minutes=1)
    _fill()
    filled = _with_a_te_added(M.payload())
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), filled, before)
    assert _cards()[0].status == "open", "a read from before the card says nothing of it"
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), filled, datetime.now(UTC))
    assert _cards()[0].status == "withdrawn"


def test_a_kind_of_line_is_said_once_a_week_whatever_came_between(world, monkeypatch):
    from front_office.analysis import holes as H

    said = []
    monkeypatch.setattr(cards, "log_channel_post", lambda channel, line, role: said.append(line))
    team = {"id": _team().id, "channel_id": 777}
    hole = H.Hole("p6", 6, 0, "TE", 6, "Sam LaPorta", "on bye", None, True)
    for kind in ("no_drop", "covered", "no_drop", "covered", "small_gain"):
        slot_fill._note(team, M.SEASON, M.WEEK, hole, kind, kind)
    assert [line.rsplit(". ", 1)[1] for line in said] == ["no_drop", "covered", "small_gain"]


def test_a_card_another_lane_made_meanwhile_is_reported_as_up(world, monkeypatch):
    from front_office.analysis import holes as H

    real, raced = H.pick_fill, []

    def racing(*a, **k):
        if not raced:
            raced.append(1)
            _fill()  # the other lane cards the hole while this run plans
        return real(*a, **k)

    monkeypatch.setattr(H, "pick_fill", racing)
    out = _fill()
    [card] = _cards()
    assert out["holes"][0]["kind"] == "open"
    assert slot_fill.outcome_line(out["holes"][0]) == (
        f"Free-agent card #{card.id} (Hunter Henry) is up."
    )


def test_a_card_whose_post_failed_is_posted_by_the_next_run(world, monkeypatch):
    d = world["discord"]
    real, failed = d.post_message, []

    def flaky(token, channel_id, content, *, role="ops", components=None, nonce=None):
        if components and not failed:
            failed.append(nonce)
            raise RuntimeError("Discord 503")
        return real(token, channel_id, content, role=role, components=components, nonce=nonce)

    monkeypatch.setattr(cards, "post_message", flaky)
    with pytest.raises(RuntimeError):
        _fill()
    [card] = _cards()
    assert card.discord_message_id is None and d.cards() == []
    out = _fill()
    [card] = _cards()
    assert out["holes"][0]["kind"] == "card" and card.discord_message_id is not None
    assert len(d.cards()) == 1 and d.cards()[0].startswith("**Decision: Add Hunter Henry")


def test_the_kickoff_lane_reads_on_the_status_checks_budget(world, monkeypatch):
    seen = []

    class Budgeted(M.Reads):
        def __init__(self, *a, **k):
            seen.append(k)

    monkeypatch.setattr(slot_fill, "EspnReadClient", Budgeted)
    slot_fill.fill_zero_slots("mambas", fast=True)
    slot_fill.fill_zero_slots("mambas")
    assert seen[0]["total_seconds"] == kickoff.READ_BUDGET_SECONDS
    assert "total_seconds" not in seen[1]
    got = []
    monkeypatch.setattr(
        handlers, "_client_for", lambda session, account, **k: got.append(k) or M.Reads()
    )
    handlers.lineup_start_job({"slug": "mambas", "added": "Hunter Henry"})
    assert got == [{"fast": True}]


def _flex_back(payload: dict, dowdle_locked: bool = False) -> dict:
    """Henry (BAL) on bye at RB, Dowdle at FLEX, no one on the bench who can play."""
    M.on_bye(payload, 2)
    M.entry(payload, 7)["lineupSlotId"] = 20
    M.entry(payload, 10)["lineupSlotId"] = 23
    M.entry(payload, 10)["playerPoolEntry"]["lineupLocked"] = dowdle_locked
    for pid in (7, 11, 12, 13, 14, 15, 16):
        M.entry(payload, pid)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    return payload


def test_a_fill_whose_moved_starter_locked_since_approval_is_not_sent(world, monkeypatch):
    _live(monkeypatch)
    with session_scope() as s:
        set_setting(
            s,
            f"pro_schedule:v2:{M.SEASON}",
            {"at": world["now"].isoformat(), "value": {"BAL": {"bye": M.WEEK, "opponents": {}}}},
        )
    M.Reads.reset(
        source={
            2: [M.fa(901, "Pool RB", "RB", "KC", 8.0, 160.0, 30.0)],
            4: [M.fa(902, "Pool WR", "WR", "KC", 10.0, 160.0, 30.0)],
        }
    )
    _fill(payload=_flex_back(M.payload()))
    [card] = _cards()
    assert card.reasoning.startswith("**Decision: Add Pool WR")
    ex_id = _approve(card.id)
    M.Reads.league_payload = _flex_back(M.payload(), dowdle_locked=True)
    assert executor.run_execution(ex_id, "tok") == {"failed": "no_longer_needed"}
    assert FakeWrites.calls == 0 and _cards()[0].status == "stale"
    assert (
        world["discord"].edits[-1][1].endswith("Not sent: Pool WR can no longer fill RB in time.")
    )
    assert [j.idempotency_key for j in _jobs("slot_fill")] == [f"slot_fill:mambas:retry-{ex_id}"]


def test_a_later_hole_that_needs_a_drop_reads_the_bench_positions(world):
    with session_scope() as s:
        byes = {t: {"bye": M.WEEK, "opponents": {}} for t in ("JAX", "HOU")}
        set_setting(
            s, f"pro_schedule:v2:{M.SEASON}", {"at": world["now"].isoformat(), "value": byes}
        )
    p = M.payload()
    entries = p["teams"][0]["roster"]["entries"]
    p["teams"][0]["roster"]["entries"] = [e for e in entries if e["playerId"] != 16]  # a spot
    M.on_bye(p, M.LITTLE)
    M.on_bye(p, M.TEXANS)
    M.Reads.league_payload = p
    out = _fill(payload=p)
    assert [o["kind"] for o in out["holes"]] == ["card", "card"]
    dst, k = _cards()
    assert [i["type"] for i in dst.items] == ["ADD"], "the open spot takes the first add"
    assert {i["type"]: i["name"] for i in k.items} == {"ADD": "Spare K", "DROP": "Tyjae Spears"}


def test_a_starter_out_too_close_to_kickoff_is_said_so(world):
    p = M.payload()
    M.entry(p, 2)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    for pid in (10, 11, 12, 13, 14):
        M.entry(p, pid)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    with session_scope() as s:
        key = f"kickoffs:{M.SEASON}:{M.WEEK}"
        row = get_setting(s, key)
        row["map"]["BAL"] = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
        set_setting(s, key, row)
    out = _fill(payload=p)
    rb = next(o for o in out["holes"] if o["key"] == "p2")
    assert slot_fill.outcome_line(rb) == (
        "That game kicks off too soon for a free-agent add; the slot stays at 0."
    )


# ---- review fixes, round 2 -------------------------------------------------------------


def test_an_unkeyed_hole_never_takes_the_key_of_a_card_that_went_through():
    from front_office.analysis import holes as H

    empty = [H.Hole("empty:2#1", 2, 1, "RB", None, None, "empty", None, True)]
    older, newer = _hole_card("p2", 2, 205), _hole_card("p3", 2, 206, "executed")
    slot_fill.resolve_keys(empty, [older, newer], {206})
    assert empty[0].key == "p2", "the pending card's hole, not the one the add filled"
    # A starter ruled out in an empty slot whose card is settled is a new event (D52).
    for status, rostered in (("executed", {602}), ("rejected", set())):
        out = [H.Hole("p602", 6, 0, "TE", 602, "Hunter Henry", "OUT", None, True)]
        slot_fill.resolve_keys(out, [_hole_card("empty:6#0", 6, 602, status)], rostered)
        assert out[0].key == "p602", status
    put_in = [H.Hole("p601", 6, 0, "TE", 601, "Cole Kmet", "OUT", None, True)]
    slot_fill.resolve_keys(put_in, [_hole_card("empty:6#0", 6, 602)], set())
    assert put_in[0].key == "empty:6#0", "a dead starter put into a slot with a pending card"


def _two_backs_on_bye(world) -> dict:
    with session_scope() as s:
        byes = {t: {"bye": M.WEEK, "opponents": {}} for t in ("BAL", "NYJ")}
        set_setting(
            s, f"pro_schedule:v2:{M.SEASON}", {"at": world["now"].isoformat(), "value": byes}
        )
    p = M.payload()
    M.on_bye(p, 2)
    M.on_bye(p, 3)
    for pid in (10, 11, 12, 13, 14):  # no bench back can play
        M.entry(p, pid)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    return p


def _rostered(pool_entry: dict, slot: int, status: str = "ACTIVE") -> dict:
    q = copy.deepcopy(pool_entry["player"])
    q["injuryStatus"] = status
    return {
        "playerId": q["id"],
        "lineupSlotId": slot,
        "playerPoolEntry": {"player": q, "lineupLocked": False, "rosterLocked": False},
    }


def _pool_entry(pid: int) -> dict:
    return next(e for rows in M.POOL.values() for e in rows if e["player"]["id"] == pid)


def test_the_older_card_stands_when_the_newer_went_through_and_the_slot_was_emptied(world):
    p = _two_backs_on_bye(world)
    M.Reads.league_payload = p
    _fill(payload=p)
    a, b = _cards()
    need = b.sources[0]["zero_slot"]
    _set(b.id, status="executed")
    q = copy.deepcopy(p)
    team = q["teams"][0]
    team["roster"]["entries"] = [
        e for e in team["roster"]["entries"] if e["playerId"] != slot_fill.card_drop(b)
    ] + [_rostered(_pool_entry(slot_fill.card_add(b)), 2)]
    M.entry(q, need["starter_id"])["lineupSlotId"] = 20  # the start card benched b's starter
    M.entry(q, a.sources[0]["zero_slot"]["starter_id"])["lineupSlotId"] = 20  # the owner did
    M.Reads.league_payload = q
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), q, datetime.now(UTC))
    assert _cards()[0].status == "open", "the RB slot is still empty; a's add fills it"


def test_an_added_starter_ruled_out_later_gets_a_card_of_its_own(world):
    p = M.payload()
    team = p["teams"][0]
    team["roster"]["entries"] = [e for e in team["roster"]["entries"] if e["playerId"] != 6]
    M.Reads.league_payload = p
    _fill(payload=p)
    [a] = _cards()
    assert a.sources[0]["zero_slot"]["key"] == "empty:6#0"
    _set(a.id, status="executed")
    q = copy.deepcopy(p)
    q["teams"][0]["roster"]["entries"].append(_rostered(_pool_entry(602), 6, status="OUT"))
    M.Reads.league_payload = q
    out = _fill(payload=q)
    assert out["holes"][0]["kind"] == "card" and len(_cards()) == 2


def _personnel_card(add: int, add_name: str, drop: int, drop_name: str) -> int:
    with session_scope() as s:
        card, _ = create_or_supersede(
            s,
            team_id=_team().id,
            kind="add_drop",
            scoring_period=M.WEEK,
            items=[
                {"type": "ADD", "player_id": add, "name": add_name},
                {"type": "DROP", "player_id": drop, "name": drop_name},
            ],
            reasoning=f"**Decision: Add {add_name}, drop {drop_name}**",
            expected_gain=10,
            sources=[{"source": "espn_snapshot"}],
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            report_id=None,
        )
        return card.id


def test_one_pending_add_covers_one_zero_and_the_other_gets_its_card(world):
    p = _two_backs_on_bye(world)
    M.Reads.league_payload = p
    pd = _personnel_card(205, "Jaylen Wright", 12, "Tyjae Spears")
    _set(pd, discord_message_id=4242)  # in the channel: the owner can take it
    out = _fill(payload=p)
    assert sorted(o["kind"] for o in out["holes"]) == ["card", "note"]
    [hole_card] = [c for c in _cards() if c.origin == "zero_slot"]
    assert slot_fill.card_add(hole_card) != 205 and slot_fill.card_drop(hole_card) != 12


def test_an_inline_card_whose_post_failed_is_posted_by_a_queued_fill(world, monkeypatch):
    d = world["discord"]
    real, failed = d.post_message, []

    def flaky(token, channel_id, content, *, role="ops", components=None, nonce=None):
        if components and not failed:
            failed.append(nonce)
            raise RuntimeError("Discord 503")
        return real(token, channel_id, content, role=role, components=components, nonce=nonce)

    monkeypatch.setattr(cards, "post_message", flaky)
    monkeypatch.setattr(
        lineup,
        "explain",
        lambda team_id, context: (LineupExplanation(headline="Hold", bullets=["x"]), None),
    )
    lineup.propose_lineup("mambas", scheduled=True, post=True, payload=M.payload())
    [card] = _cards()
    assert card.discord_message_id is None
    assert [j.kind for j in _jobs("slot_fill")] == ["slot_fill"], "the failed check runs again"
    with session_scope() as s:
        s.execute(delete(Job))
        handlers._maybe_propose(s, s.merge(_team()), M.payload(), datetime.now(UTC))
    assert [j.kind for j in _jobs("slot_fill")] == ["slot_fill"], "a snapshot queues it too"
    handlers.slot_fill_job({"slug": "mambas"})
    [card] = _cards()
    assert card.discord_message_id is not None and len(d.cards()) == 1


def test_the_shadow_bullet_names_the_starts_a_fill_needs(world):
    with session_scope() as s:
        set_setting(
            s,
            f"pro_schedule:v2:{M.SEASON}",
            {"at": world["now"].isoformat(), "value": {"BAL": {"bye": M.WEEK, "opponents": {}}}},
        )
    M.Reads.reset(
        source={
            2: [M.fa(901, "Pool RB", "RB", "KC", 8.0, 160.0, 30.0)],
            4: [M.fa(902, "Pool WR", "WR", "KC", 10.0, 160.0, 30.0)],
        }
    )
    _fill(payload=_flex_back(M.payload()))
    [card] = _cards()
    shadow = next(x for x in card.reasoning.split("\n") if x.startswith("• Shadow mode"))
    assert "add Pool WR and set Pool WR at FLEX, Rico Dowdle at RB" in shadow


def _post_fails_once(world, monkeypatch):
    d = world["discord"]
    real, failed = d.post_message, []

    def flaky(token, channel_id, content, *, role="ops", components=None, nonce=None):
        if components and not failed:
            failed.append(nonce)
            raise RuntimeError("Discord 503")
        return real(token, channel_id, content, role=role, components=components, nonce=nonce)

    monkeypatch.setattr(cards, "post_message", flaky)
    with pytest.raises(RuntimeError):
        _fill()
    [card] = _cards()
    assert card.discord_message_id is None
    return card


def test_a_refused_repost_is_replaced_by_a_card_planned_on_the_new_read(world, monkeypatch):
    d = world["discord"]
    first = _post_fails_once(world, monkeypatch)
    after = copy.deepcopy(M.payload())
    team = after["teams"][0]
    team["roster"]["entries"] = [e for e in team["roster"]["entries"] if e["playerId"] != M.SPEARS]
    M.Reads.league_payload = after
    out = _fill(payload=after)
    assert out["holes"][0]["kind"] == "card"
    old, new = _cards()
    assert (old.id, old.status) == (first.id, "superseded") and new.status == "open"
    assert [i["type"] for i in new.items] == ["ADD"], "Spears left: a spot is open, no drop"
    assert len(d.cards()) == 1 and new.discord_message_id is not None


def test_an_unseen_card_with_no_time_left_is_replaced_not_reposted(world, monkeypatch):
    d = world["discord"]
    first = _post_fails_once(world, monkeypatch)
    _set(first.id, expires_at=datetime.now(UTC) + timedelta(minutes=5))
    out = _fill()
    assert out["holes"][0]["kind"] == "card"
    old, new = _cards()
    assert old.status == "superseded" and slot_fill.card_add(new) != slot_fill.card_add(old)
    assert len(d.cards()) == 1 and "Hunter Henry" not in d.cards()[0]


def test_an_unseen_card_that_expired_does_not_settle_its_hole(world, monkeypatch):
    first = _post_fails_once(world, monkeypatch)
    _set(first.id, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), M.payload(), datetime.now(UTC))
    assert [j.kind for j in _jobs("slot_fill")] == ["slot_fill"]
    out = _fill()
    assert out["holes"][0]["kind"] == "card" and len(_cards()) == 2


def test_a_repost_goes_out_as_it_was_filed(world, monkeypatch):
    d = world["discord"]
    first = _post_fails_once(world, monkeypatch)
    _set(first.id, reasoning=first.reasoning + "\n• Reviewer dissents: kept on the repost.")
    _fill()
    assert d.cards()[0].endswith("• Reviewer dissents: kept on the repost.")


def test_a_card_the_other_lane_withdrew_is_reported_as_withdrawn(world):
    _fill()
    [card] = _cards()
    _set(card.id, status="withdrawn")
    from front_office.analysis import holes as H

    hole = H.Hole("p6", 6, 0, "TE", 6, "Sam LaPorta", "on bye", None, True)
    out = slot_fill._after_race(_team().id, M.WEEK, hole, None)
    assert slot_fill.outcome_line(out) == (
        f"Card #{card.id} (Hunter Henry) was withdrawn: the slot was filled."
    )


# ---- review fixes, round 3 -------------------------------------------------------------


def test_an_expired_empty_slot_card_never_takes_a_new_starters_zero():
    from front_office.analysis import holes as H

    card = _hole_card("empty:6#0", 6, 602)
    card.expires_at = datetime.now(UTC) - timedelta(minutes=1)  # open, never answered
    kmet = [H.Hole("p601", 6, 0, "TE", 601, "Cole Kmet", "OUT", None, True)]
    slot_fill.resolve_keys(kmet, [card], set())
    assert kmet[0].key == "p601", "a new event, with a card of its own"


def test_a_zero_that_moved_to_flex_keeps_its_card():
    from front_office.analysis import holes as H

    flex = [H.Hole("empty:23#0", 23, 0, "FLEX", None, None, "empty", None, True)]
    slot_fill.resolve_keys(flex, [_hole_card("p2", 2, 902)], set())
    assert flex[0].key == "p2"


def test_an_unposted_card_waits_for_morning_in_quiet_hours(world, monkeypatch):
    d = world["discord"]
    _post_fails_once(world, monkeypatch)
    monkeypatch.setattr(slot_fill, "waits", lambda hole, now, tz: "quiet")
    with session_scope() as s:
        s.execute(delete(Job))
        handlers._maybe_propose(s, s.merge(_team()), M.payload(), datetime.now(UTC))
    [job] = _jobs("slot_fill")
    assert job.run_at > datetime.now(UTC) + timedelta(minutes=1), "deferred to 7:00"
    out = _fill()
    assert out["holes"][0]["kind"] == "quiet" and d.cards() == []


def test_an_unseen_replacement_leaves_the_one_supersede_for_a_card_the_owner_saw(
    world, monkeypatch
):
    first = _post_fails_once(world, monkeypatch)
    team = copy.deepcopy(M.payload())
    entries = team["teams"][0]["roster"]["entries"]
    team["teams"][0]["roster"]["entries"] = [e for e in entries if e["playerId"] != M.SPEARS]
    M.Reads.league_payload = team
    _fill(payload=team)  # refused as it stands: replaced, and this one is posted
    taken = copy.deepcopy(M.POOL)
    taken[6][1]["status"] = "ONTEAM"  # then Hunter Henry is rostered elsewhere
    M.Reads.source = taken
    out = _fill(payload=team)
    assert out["holes"][0]["kind"] == "card"
    cards_now = _cards()
    assert [c.status for c in cards_now] == ["superseded", "superseded", "open"]
    assert cards_now[0].id == first.id and slot_fill.card_add(cards_now[-1]) != M.HENRY_TE


def test_an_unposted_card_whose_add_left_is_replaced(world, monkeypatch):
    _post_fails_once(world, monkeypatch)
    [first] = _cards()
    _set(first.id, version=2)  # as if it replaced an earlier card the owner saw
    taken = copy.deepcopy(M.POOL)
    taken[6][1]["status"] = "ONTEAM"
    M.Reads.source = taken
    out = _fill()
    assert out["holes"][0]["kind"] == "card"
    assert slot_fill.card_add(_cards()[-1]) != M.HENRY_TE


def test_the_briefing_is_told_only_of_hole_cards_that_were_posted(world, monkeypatch):
    first = _post_fails_once(world, monkeypatch)
    with session_scope() as s:
        assert slot_fill.open_hole_cards(s, _team().id) == []
    _set(first.id, discord_message_id=1234)
    with session_scope() as s:
        assert [c["proposal_id"] for c in slot_fill.open_hole_cards(s, _team().id)] == [first.id]


def test_later_holes_are_planned_from_the_best_lineup_as_set(world):
    """Three zeros sharing the FLEX family, one healthy bench WR who could take two of them: the
    plan keeps the tie the holes were found with, so every hole gets its card."""
    with session_scope() as s:
        set_setting(
            s,
            f"pro_schedule:v2:{M.SEASON}",
            {"at": world["now"].isoformat(), "value": {"MIN": {"bye": M.WEEK, "opponents": {}}}},
        )
    M.Reads.reset(
        source={
            2: [M.fa(901, "Pool RB", "RB", "SEA", 8.0, 160.0, 30.0)],
            4: [
                M.fa(902, "Pool WR", "WR", "SEA", 9.0, 160.0, 30.0),
                M.fa(903, "Pool WR2", "WR", "SEA", 7.0, 150.0, 30.0),
            ],
        }
    )
    rows = [
        (9, "K Nine", "K", "KC", 17, 13.2, 100.0, "ACTIVE"),
        (3, "Rb Three", "RB", "KC", 2, 12.2, 200.0, "OUT"),
        (12, "Dst Twelve", "D/ST", "KC", 20, 7.4, 100.0, "ACTIVE"),
        (1, "Qb One", "QB", "KC", 0, 19.9, 200.0, "ACTIVE"),
        (7, "Wr Seven", "WR", "MIN", 23, None, 120.0, "ACTIVE"),  # on bye
        (2, "Rb Two", "RB", "KC", 2, 6.3, 200.0, "ACTIVE"),
        (4, "Wr Four", "WR", "KC", 4, 4.3, 200.0, "INJURY_RESERVE"),
        (5, "Wr Five", "WR", "KC", 4, 14.6, 200.0, "OUT"),
        (11, "Wr Eleven", "WR", "KC", 20, 3.9, 50.0, "ACTIVE"),
        (8, "Dst Eight", "D/ST", "KC", 16, 4.2, 100.0, "ACTIVE"),
        (6, "Te Six", "TE", "KC", 6, 10.5, 200.0, "ACTIVE"),
    ]
    p = M.payload()
    p["teams"][0]["roster"]["entries"] = [
        {
            "playerId": pid,
            "lineupSlotId": slot,
            "playerPoolEntry": {
                "player": M.player(pid, name, pos, nfl, wk, ssn, 50.0, status),
                "lineupLocked": False,
                "rosterLocked": False,
            },
        }
        for pid, name, pos, nfl, slot, wk, ssn, status in rows
    ]
    M.Reads.league_payload = p
    out = _fill(payload=p)
    assert [o["kind"] for o in out["holes"]] == ["card", "card", "card"], out


# ---- review fixes, round 4 -------------------------------------------------------------


def test_an_empty_slot_takes_its_own_slots_card_before_a_shared_one():
    from front_office.analysis import holes as H

    def empty(slot):
        return [H.Hole(f"empty:{slot}#0", slot, 0, "x", None, None, "empty", None, True)]

    rb = _hole_card("p3", 2, 205)
    flex = _hole_card("p7", 23, 404)
    flex.sources[0]["zero_slot"]["add_player"] = {"eligible_slots": [3, 4, 5, 23, 20]}  # a WR
    for status in ("withdrawn", "rejected", "open"):
        flex.status = status
        hole = empty(2)
        slot_fill.resolve_keys(hole, [rb, flex], set())
        assert hole[0].key == "p3", status
    hole = empty(2)
    slot_fill.resolve_keys(hole, [flex], set())
    assert hole[0].key == "empty:2#0", "a WR's card cannot fill an empty RB slot"


def test_a_starter_ruled_out_never_takes_a_flex_cards_key():
    from front_office.analysis import holes as H

    henry = [H.Hole("p2", 2, 0, "RB", 2, "Derrick Henry", "OUT", None, True)]
    slot_fill.resolve_keys(henry, [_hole_card("empty:23#0", 23, 404)], set())
    assert henry[0].key == "p2", "a new event (D52)"


def test_personnel_never_takes_the_drop_of_an_unposted_hole_card(world, monkeypatch):
    from front_office.agents import opportunity
    from front_office.agents.personnel import RosterDecision

    _post_fails_once(world, monkeypatch)
    with session_scope() as s:
        team = s.execute(select(Team).where(Team.slug == "mambas")).scalar_one()
        s.add(
            LeagueSnapshot(
                team_id=team.id,
                season=M.SEASON,
                scoring_period=M.WEEK,
                payload=M.payload(),
                content_hash="z",
                settings_hash="s",
            )
        )
    opportunities = [{"add": "Josh Downs", "season_gain": 9, "drop": "Tyjae Spears"}]
    monkeypatch.setattr(
        opportunity, "scan", lambda *a, **k: {"week": 7, "opportunities": opportunities}
    )
    monkeypatch.setattr(opportunity.Intel, "load", classmethod(lambda cls, *a, **k: Intel(2026, 7)))
    monkeypatch.setattr(opportunity, "espn_cookies", lambda *a, **k: {})
    monkeypatch.setattr(opportunity, "watchlist", lambda s: {})
    decision = RosterDecision(
        decision="propose",
        add="Josh Downs",
        drop="Tyjae Spears",
        horizon="season",
        reasons=["target share"],
        confidence=60,
    )
    monkeypatch.setattr(opportunity, "decide_roster_move", lambda team_id, ctx: (decision, None))
    posted = []
    monkeypatch.setattr(roster, "propose_add_drop", lambda *a, **k: posted.append(a))
    out = opportunity.roster_scan("mambas")
    assert not out["posted"] and posted == []
    assert out["reason"].startswith("Tyjae Spears is the drop on open card #")
    with session_scope() as s:  # the owner and the Personnel Director are not told of it
        assert slot_fill.open_hole_cards(s, _team().id) == []


def test_a_late_unseen_card_keeps_its_add_when_its_drop_was_what_played_soon(world, monkeypatch):
    first = _post_fails_once(world, monkeypatch)
    soon = datetime.now(UTC) + timedelta(minutes=25)  # Spears (TEN) now kicks off soon
    with session_scope() as s:
        key = f"kickoffs:{M.SEASON}:{M.WEEK}"
        row = get_setting(s, key)
        row["map"]["TEN"] = soon.isoformat()
        set_setting(s, key, row)
    _set(first.id, expires_at=soon - timedelta(minutes=15))
    out = _fill()
    assert out["holes"][0]["kind"] == "card"
    new = _cards()[-1]
    assert slot_fill.card_add(new) == M.HENRY_TE and slot_fill.card_drop(new) != M.SPEARS


def test_an_unseen_card_that_expired_keeps_its_add_a_candidate(world, monkeypatch):
    first = _post_fails_once(world, monkeypatch)
    _set(first.id, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    _fill()
    assert slot_fill.card_add(_cards()[-1]) == M.HENRY_TE


def test_a_drop_is_never_a_player_espn_has_starting(world):
    p = M.payload()
    M.entry(p, M.SPEARS)["lineupSlotId"] = 23  # the owner starts Spears at FLEX
    M.entry(p, 7)["lineupSlotId"] = 20  # and benches Adams
    M.Reads.league_payload = p
    _fill(payload=p)
    [card] = _cards()
    assert slot_fill.card_drop(card) != M.SPEARS


def test_a_failed_post_is_queued_again_within_the_hour(world, monkeypatch):
    _post_fails_once(world, monkeypatch)
    with session_scope() as s:
        handlers._maybe_propose(s, s.merge(_team()), M.payload(), datetime.now(UTC))
    keys = [j.idempotency_key for j in _jobs("slot_fill")]
    assert any(":post-" in k for k in keys), keys


def test_an_unposted_personnel_card_does_not_cover_a_hole(world):
    _personnel_card(M.HENRY_TE, "Hunter Henry", M.SPEARS, "Tyjae Spears")
    out = _fill()
    assert out["holes"][0]["kind"] == "card"
    hole = next(c for c in _cards() if c.origin == "zero_slot")
    assert slot_fill.card_add(hole) != M.HENRY_TE and slot_fill.card_drop(hole) != M.SPEARS


def test_an_unposted_card_does_not_hide_the_ir_line(world, monkeypatch):
    d = world["discord"]
    _post_fails_once(world, monkeypatch)
    p = M.payload()
    p["teams"][0]["roster"]["entries"].append(
        {
            "playerId": 99,
            "lineupSlotId": 21,
            "playerPoolEntry": {
                "player": M.player(99, "Healed Back", "RB", "KC", 5.0, 80.0, 30.0, "ACTIVE"),
                "lineupLocked": False,
                "rosterLocked": False,
            },
        }
    )
    out = _fill(payload=p)
    assert out["holes"][0]["kind"] == "note"
    assert any("Healed Back" in line for line in d.lines()) and d.cards() == []


# ---- review fixes, round 5 -------------------------------------------------------------


def _with_ir_back(payload: dict) -> dict:
    """An IR-slot player whose tag no longer allows IR: ESPN refuses every add."""
    p = copy.deepcopy(payload)
    p["teams"][0]["roster"]["entries"].append(
        {
            "playerId": 17,
            "lineupSlotId": 21,
            "playerPoolEntry": {
                "player": M.player(17, "Healed Back", "RB", "KC", 9.0, 120.0, 60.0, "ACTIVE"),
                "lineupLocked": False,
                "rosterLocked": False,
            },
        }
    )
    return p


def test_a_starter_who_cannot_play_may_be_the_drop(world):
    p = M.payload()
    M.entry(p, M.SPEARS)["lineupSlotId"] = 2  # last week's lineup: Spears at RB, now OUT
    M.entry(p, M.SPEARS)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    M.entry(p, 3)["lineupSlotId"] = 20
    source = copy.deepcopy(M.POOL)
    source[2] = [M.fa(299, "Pool RB", "RB", "KC", 4.0, 145.0, 10.0)]
    source[4] = [M.fa(499, "Pool WR", "WR", "KC", 4.0, 140.0, 10.0)]
    M.Reads.reset(league_payload=p, source=source)
    out = _fill(payload=p)
    assert out["holes"][0]["kind"] == "card"
    assert slot_fill.card_drop(_cards()[0]) == M.SPEARS, "his slot scores 0 anyway"


def test_an_add_espn_would_refuse_is_not_sent_and_the_line_is_said(world, monkeypatch):
    d = world["discord"]
    _live(monkeypatch)
    _fill()
    [card] = _cards()
    blocked = _with_ir_back(M.payload())
    M.Reads.league_payload = blocked
    out = _fill(payload=blocked)
    assert out["holes"][0]["kind"] == "open"
    assert any("Healed Back" in line for line in d.lines()), "said beside the posted card"
    ex_id = _approve(card.id)
    assert executor.run_execution(ex_id, "tok") == {"failed": "no_longer_needed"}
    assert FakeWrites.calls == 0 and _cards()[0].status == "stale"
    assert d.edits[-1][1].endswith(
        "move Healed Back off IR in the ESPN app and the free-agent card can follow."
    )
    assert [j.idempotency_key for j in _jobs("slot_fill")] == [f"slot_fill:mambas:retry-{ex_id}"]
    M.Reads.league_payload = M.payload()  # moved off IR
    out = _fill()
    assert out["holes"][0]["kind"] == "card" and len(_cards()) == 2
    assert slot_fill.card_add(_cards()[-1]) == slot_fill.card_add(card), "the add he approved"


def test_a_full_roster_refusal_is_answered_by_a_card_with_a_drop(world, monkeypatch):
    class Refuse:
        def __init__(self, *a, **k):
            pass

        def add_drop(self, league_id, team_id, period, add_id, drop_id):
            body = {"details": [{"message": "Too many players on roster (maximum 16)."}]}
            return WriteResult(409, body, False, None)

    monkeypatch.setattr(executor, "EspnWriteClient", Refuse)
    monkeypatch.setattr(executor.time, "sleep", lambda s: None)
    with session_scope() as s:
        set_setting(s, "execution_mode:add_drop", "live")
    p = copy.deepcopy(M.payload())
    team = p["teams"][0]
    team["roster"]["entries"] = [e for e in team["roster"]["entries"] if e["playerId"] != M.SPEARS]
    M.Reads.league_payload = p
    _fill(payload=p)
    [card] = _cards()
    assert [i["type"] for i in card.items] == ["ADD"]
    full = copy.deepcopy(p)  # the owner adds a WR in the app: the roster is full again
    full["teams"][0]["roster"]["entries"].append(_rostered(_pool_entry(404), 20))
    M.Reads.league_payload = full
    source = copy.deepcopy(M.POOL)
    source[4] = [e for e in source[4] if e["player"]["id"] != 404]
    M.Reads.source = source
    executor.run_execution(_approve(card.id), "tok")
    assert _cards()[0].status == "rejected_by_espn"
    out = _fill(payload=full)
    assert out["holes"][0]["kind"] == "card"
    new = _cards()[-1]
    assert slot_fill.card_add(new) == M.HENRY_TE and slot_fill.card_drop(new) is not None


def test_an_unposted_personnel_card_holds_no_roster_spot(world):
    p = copy.deepcopy(M.payload())
    team = p["teams"][0]
    team["roster"]["entries"] = [e for e in team["roster"]["entries"] if e["playerId"] != M.SPEARS]
    M.Reads.league_payload = p
    with session_scope() as s:
        create_or_supersede(
            s,
            team_id=_team().id,
            kind="add_drop",
            scoring_period=M.WEEK,
            items=[{"type": "ADD", "player_id": M.KMET, "name": "Cole Kmet"}],
            reasoning="**Decision: Add Cole Kmet**",
            expected_gain=10,
            sources=[{"source": "espn_snapshot"}],
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            report_id=None,
        )
    _fill(payload=p)
    hole = next(c for c in _cards() if c.origin == "zero_slot")
    assert [i["type"] for i in hole.items] == ["ADD"], "the spot is open: no drop"


def test_a_personnel_card_never_takes_a_hole_cards_drop_under_the_lock(world):
    _fill()
    out = roster.propose_add_drop(
        "mambas", "Josh Downs", "Tyjae Spears", ["target share"], review_it=False
    )
    assert out["ok"] is False and out["reason"].startswith("Tyjae Spears is the drop on open card")
    assert [c.origin for c in _cards()] == ["zero_slot"]


def test_a_card_post_that_landed_but_timed_out_is_recorded(world, monkeypatch):
    import httpx

    d = world["discord"]
    real, timed_out = d.post_message, []

    def lands_then_times_out(
        token, channel_id, content, *, role="ops", components=None, nonce=None
    ):
        message_id = real(token, channel_id, content, role=role, components=components, nonce=nonce)
        if components and not timed_out:
            timed_out.append(nonce)
            raise httpx.ReadTimeout("no answer")
        return message_id

    monkeypatch.setattr(cards, "post_message", lands_then_times_out)
    _fill()
    [card] = _cards()
    assert card.discord_message_id is not None and len(d.cards()) == 1


# ---- review fixes, round 6 -------------------------------------------------------------


def test_an_unposted_hole_card_still_holds_its_roster_spot(world, monkeypatch):
    d = world["discord"]
    with session_scope() as s:
        byes = {t: {"bye": M.WEEK, "opponents": {}} for t in ("JAX", "HOU")}
        set_setting(
            s, f"pro_schedule:v2:{M.SEASON}", {"at": world["now"].isoformat(), "value": byes}
        )
    p = M.payload()
    entries = p["teams"][0]["roster"]["entries"]
    p["teams"][0]["roster"]["entries"] = [e for e in entries if e["playerId"] != 16]  # a spot
    M.on_bye(p, M.LITTLE)
    M.on_bye(p, M.TEXANS)
    M.Reads.league_payload = p
    real, failed = d.post_message, []

    def flaky(token, channel_id, content, *, role="ops", components=None, nonce=None):
        if components and not failed:
            failed.append(nonce)
            raise RuntimeError("Discord 503")
        return real(token, channel_id, content, role=role, components=components, nonce=nonce)

    monkeypatch.setattr(cards, "post_message", flaky)
    with pytest.raises(RuntimeError):
        _fill(payload=p)
    out = _fill(payload=p)
    assert [o["kind"] for o in out["holes"]] == ["card", "card"]
    dst, k = _cards()
    assert [i["type"] for i in dst.items] == ["ADD"] and "DROP" in [i["type"] for i in k.items]


def test_the_owners_own_drop_is_posted_over_an_unseen_hole_card(world, monkeypatch):
    _post_fails_once(world, monkeypatch)
    out = roster.propose_add_drop(
        "mambas",
        "Josh Downs",
        "Tyjae Spears",
        ["the owner asked"],
        review_it=False,
        owner_named=True,
    )
    assert out["ok"] is True, out


def _blocker(state: str = "uncertain") -> int:
    """An earlier execution on the team that never settled; with no request on record it is in
    the way of every move."""
    with session_scope() as s:
        t = s.execute(select(Team).where(Team.slug == "mambas")).scalar_one()
        ex = Execution(
            team_id=t.id,
            account_id=t.account_id,
            authorization_kind="exact_move",
            authorization_ref=999999,
            idempotency_key="exec:blocker",
            state=state,
            mode="live",
        )
        s.add(ex)
        s.flush()
        return ex.id


def test_a_blocked_hole_card_waits_then_comes_back_with_the_add_approved(world, monkeypatch):
    _live(monkeypatch)
    _fill()
    [card] = _cards()
    blocker = _blocker()
    ex_id = _approve(card.id)
    assert executor.run_execution(ex_id, "tok") == {"failed": "blocked", "blocker": blocker}
    assert FakeWrites.calls == 0 and _cards()[0].status == "stale"
    out = _fill()
    assert out["holes"][0]["kind"] == "waiting" and len(_cards()) == 1, "held, not re-carded"
    assert "waits on an earlier move" in slot_fill.outcome_line(out["holes"][0])
    with session_scope() as s:
        s.get(Execution, blocker).state = "verified"
    assert _fill()["holes"][0]["kind"] == "card"
    first, second = _cards()
    assert slot_fill.card_add(second) == slot_fill.card_add(first), "the add the owner approved"
    _set(second.id, status="stale")  # the add was taken this time
    _fill()
    assert len(_cards()) == 3, "the blocked card did not use up a chain"
