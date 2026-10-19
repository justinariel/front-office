"""GM chat plumbing: history that always replays, recovery instead of stuck channels."""

from __future__ import annotations

import pytest
from pydantic_ai import ImageUrl
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from sqlalchemy import delete

from front_office.agents import gm_chat
from front_office.agents.gm_chat import (
    MAX_HISTORY,
    Deps,
    _channel_context,
    _run_with_recovery,
    _strip_media,
    _trim_history,
)


def _turn(i: int, tool_rounds: int = 1) -> list:
    """One chat turn: user ask, N tool-call/return rounds, final answer."""
    out: list = [ModelRequest(parts=[UserPromptPart(f"q{i}")])]
    for r in range(tool_rounds):
        cid = f"call-{i}-{r}"
        out.append(ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=cid)]))
        out.append(
            ModelRequest(parts=[ToolReturnPart(tool_name="t", content="ok", tool_call_id=cid)])
        )
    out.append(ModelResponse(parts=[TextPart(f"a{i}")]))
    return out


def _is_turn_start(msg) -> bool:
    return isinstance(msg, ModelRequest) and any(isinstance(p, UserPromptPart) for p in msg.parts)


def _tool_pairing_intact(messages) -> bool:
    calls = {
        p.tool_call_id
        for m in messages
        if isinstance(m, ModelResponse)
        for p in m.parts
        if isinstance(p, ToolCallPart)
    }
    returns = {
        p.tool_call_id
        for m in messages
        if isinstance(m, ModelRequest)
        for p in m.parts
        if isinstance(p, ToolReturnPart)
    }
    return returns <= calls


def test_trim_cuts_only_at_turn_boundaries():
    messages = [m for i in range(15) for m in _turn(i)]  # 60 messages
    trimmed = _trim_history(messages)
    assert len(trimmed) <= MAX_HISTORY
    assert _is_turn_start(trimmed[0])
    assert _tool_pairing_intact(trimmed)
    assert trimmed[-1] is messages[-1]


def test_trim_is_a_noop_when_small():
    messages = [m for i in range(3) for m in _turn(i)]
    assert _trim_history(messages) == messages


def test_trim_heals_history_that_starts_mid_turn():
    # A raw slice once left orphaned tool returns first; the API rejects that forever.
    messages = [m for i in range(3) for m in _turn(i)][2:]
    healed = _trim_history(messages)
    assert _is_turn_start(healed[0])
    assert _tool_pairing_intact(healed)


def test_trim_drops_history_with_no_user_turn():
    cid = "call-x"
    messages = [
        ModelResponse(parts=[ToolCallPart(tool_name="t", args={}, tool_call_id=cid)]),
        ModelRequest(parts=[ToolReturnPart(tool_name="t", content="ok", tool_call_id=cid)]),
    ]
    assert _trim_history(messages) == []


def test_trim_keeps_one_oversized_turn_whole():
    # A single turn longer than the cap replays valid; splitting it would not.
    messages = _turn(0, tool_rounds=30)  # 62 messages, one user prompt
    assert _trim_history(messages) == messages


def test_strip_media_replaces_urls_and_keeps_text():
    messages = [
        ModelRequest(
            parts=[UserPromptPart(["what is this", ImageUrl(url="https://cdn.discordapp.com/x")])]
        ),
        ModelResponse(parts=[TextPart("a lineup screenshot")]),
        ModelRequest(parts=[UserPromptPart("thanks")]),
    ]
    stripped = _strip_media(messages)
    content = stripped[0].parts[0].content
    assert content[0] == "what is this"
    assert isinstance(content[1], str) and "no longer available" in content[1]
    assert stripped[2].parts[0].content == "thanks"
    # The stored form must survive a save/load round trip.
    loaded = ModelMessagesTypeAdapter.validate_json(ModelMessagesTypeAdapter.dump_json(stripped))
    assert loaded[0].parts[0].content[1] == content[1]


def _history() -> list:
    return _turn(0)


def test_recovery_drops_history_when_the_model_rejects_the_request():
    seen = []

    def run_once(h):
        seen.append(list(h))
        if h:
            raise ModelHTTPError(400, "claude-opus-5", body=None)
        return "fresh"

    assert _run_with_recovery(run_once, _history()) == "fresh"
    assert seen[0] and seen[1] == []


def test_recovery_does_not_blame_history_it_did_not_send():
    def run_once(h):
        raise ModelHTTPError(400, "claude-opus-5", body=None)

    with pytest.raises(ModelHTTPError):
        _run_with_recovery(run_once, [])


def test_recovery_retries_transient_errors_once(monkeypatch):
    monkeypatch.setattr(gm_chat.time, "sleep", lambda s: None)
    attempts = []

    def run_once(h):
        attempts.append(list(h))
        if len(attempts) == 1:
            raise ModelHTTPError(529, "claude-opus-5", body=None)
        return "answer"

    history = _history()
    assert _run_with_recovery(run_once, history) == "answer"
    assert attempts == [history, history]


def test_recovery_propagates_other_errors():
    def run_once(h):
        raise ValueError("not an http error")

    with pytest.raises(ValueError):
        _run_with_recovery(run_once, _history())


@pytest.fixture
def clean_db(engine):
    """Wipe before and after: these tests commit through session_scope, so anything they
    leave behind leaks into later test modules that assume the shared database's state."""
    from front_office.db.models import (
        Approval,
        Conversation,
        EspnAccount,
        Execution,
        Job,
        Proposal,
        Setting,
        Team,
    )
    from front_office.db.session import session_scope

    def wipe():
        with session_scope() as s:
            for model in (
                Job,
                Execution,
                Approval,
                Proposal,
                Team,
                EspnAccount,
                Setting,
                Conversation,
            ):
                s.execute(delete(model))

    wipe()
    yield
    wipe()


def test_channel_log_feeds_channel_context(clean_db):
    from front_office.chat.cards import log_channel_post

    log_channel_post(123, "[card #7] **Decision: Claim Jalen Coker, drop Makai Lemon**")
    log_channel_post(123, "Week 1 review: W 147.06-136.2")
    context = _channel_context(Deps(owner_id=1, team_slug=None, conversation_key="123"))
    assert "Claim Jalen Coker" in context
    assert "Week 1 review" in context
    assert "resolve it" in context
    # Another channel's log stays out of this one's context.
    assert _channel_context(Deps(owner_id=1, team_slug=None, conversation_key="999")) == ""


def test_reset_clears_only_this_channels_conversation(clean_db):
    from front_office.db.models import Conversation
    from front_office.db.session import session_scope
    from front_office.execution.commands import owner_command

    with session_scope() as s:
        s.add(Conversation(key="555", team_slug="tt", messages=[{"x": 1}]))
        s.add(Conversation(key="556", team_slug="tt", messages=[{"x": 2}]))
    assert "cleared" in owner_command("!reset", channel_id=555)
    with session_scope() as s:
        assert s.get(Conversation, "555") is None
        assert s.get(Conversation, "556") is not None
    assert "no chat memory" in owner_command("!reset", channel_id=555)
    assert "only from a Discord channel" in owner_command("!reset")


def test_card_state_answers_did_it_go_through(clean_db):
    from datetime import UTC, datetime, timedelta

    from front_office.db.models import EspnAccount, Team
    from front_office.db.session import session_scope
    from front_office.proposals.service import card_state, create_or_supersede, decide

    owner = 801687583599230996
    with session_scope() as s:
        acct = EspnAccount(name="acct", secret_ref="espn:acct")
        s.add(acct)
        s.flush()
        team = Team(
            slug="tt",
            league_id=1,
            espn_team_id=1,
            team_name="T",
            account_id=acct.id,
            validated_at=datetime.now(UTC),
        )
        s.add(team)
        s.flush()
        proposal, outcome = create_or_supersede(
            s,
            team_id=team.id,
            kind="waiver",
            scoring_period=2,
            items=[
                {"type": "ADD", "player_id": 1, "name": "A"},
                {"type": "DROP", "player_id": 2, "name": "B"},
            ],
            reasoning="**Decision: Claim A, drop B**\ndetail",
            expected_gain=1.0,
            sources=[],
            expires_at=datetime.now(UTC) + timedelta(hours=24),
            report_id=None,
        )
        pid = proposal.id

    with session_scope() as s:
        before = card_state(s, pid)
    assert before["status"] == "open" and before["team"] == "tt"
    assert before["approval"] is None and before["executions"] == []
    assert "Claim A" in before["headline"]

    with session_scope() as s:
        out = decide(
            s,
            proposal_id=pid,
            version=1,
            decision="approve",
            user_id=owner,
            owner_id=owner,
            message_id=None,
        )
        assert out.status == "approved"

    with session_scope() as s:
        after = card_state(s, pid)
    assert after["status"] == "approved"
    assert after["approval"]["decision"] == "approve"
    assert after["approval"]["approver_discord_id"] == owner
    assert after["approval"]["at"] is not None
    assert after["executions"] and after["executions"][0]["state"] == "queued"

    with session_scope() as s:
        assert card_state(s, 999999) is None


def test_update_card_logs_the_edit_for_gm_context(clean_db, monkeypatch):
    from types import SimpleNamespace

    from front_office.chat import cards
    from front_office.db.session import get_setting, session_scope

    monkeypatch.setattr(cards, "get_settings", lambda: SimpleNamespace(discord_bot_token="x"))
    monkeypatch.setattr(cards, "edit_message", lambda *a, **k: True)
    assert cards.update_card(777, 1, "**Decision: Claim A, drop B**\nApproved. Executing now.")
    with session_scope() as s:
        entries = get_setting(s, "channel_log:777", [])
    assert len(entries) == 1
    assert "[card update]" in entries[0]["text"]
    assert "Approved. Executing now." in entries[0]["text"]

    # A failed edit records nothing.
    monkeypatch.setattr(cards, "edit_message", lambda *a, **k: False)
    cards.update_card(777, 1, "gone")
    with session_scope() as s:
        assert len(get_setting(s, "channel_log:777", [])) == 1


def test_situation_header_is_stripped_before_history_is_stored():
    from front_office.agents.gm_chat import _strip_situation

    lead = "<situation>\nNow: Sun Sep 21.\n\nRecent posts here.\n</situation>\n\nAdd Coker"
    messages = [
        ModelRequest(parts=[UserPromptPart(lead)]),
        ModelResponse(parts=[TextPart("done")]),
        ModelRequest(parts=[UserPromptPart([lead, ImageUrl(url="https://cdn.discordapp.com/x")])]),
    ]
    out = _strip_situation(messages)
    assert out[0].parts[0].content == "Add Coker"
    assert out[2].parts[0].content[0] == "Add Coker"
    assert not isinstance(out[2].parts[0].content[1], str)


def test_situation_carries_channel_context_and_round_trips(clean_db):
    from front_office.agents.gm_chat import _situation, _strip_situation
    from front_office.chat.cards import log_channel_post

    log_channel_post(123, "[card #9] **Decision: Claim X, drop Y**")
    s = _situation(Deps(owner_id=1, team_slug=None, conversation_key="123"))
    assert s.startswith("<situation>\n") and s.endswith("\n</situation>")
    assert "Now:" in s and "Claim X" in s
    stored = _strip_situation([ModelRequest(parts=[UserPromptPart(s + "\n\nyo")])])
    assert stored[0].parts[0].content == "yo"


def test_a_late_answer_says_how_late_it_is():
    """D61: a message answered after a restart is marked as such for the GM."""
    from datetime import UTC, datetime, timedelta

    from front_office.agents import gm_chat

    sent = datetime.now(UTC) - timedelta(minutes=10)
    deps = gm_chat.Deps(owner_id=1, team_slug=None, conversation_key="1", sent_at=sent)
    header = gm_chat._situation(deps)
    assert "10 min ago; this turn began late" in header
    fresh = gm_chat.Deps(owner_id=1, team_slug=None, conversation_key="1", sent_at=None)
    assert "began late" not in gm_chat._situation(fresh)


def test_a_late_answer_cannot_decide_a_card_posted_after_the_owners_message(engine, monkeypatch):
    """D61: 'yes do it', answered after a restart, must not approve a card he never saw."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy import delete

    from front_office.agents import gm_chat
    from front_office.db.models import EspnAccount, Proposal, Team
    from front_office.db.session import session_scope

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    agent, _, _ = gm_chat.build_gm_agent()
    decide_card = agent._function_toolset.tools["decide_card"].function
    with session_scope() as s:
        s.execute(delete(Proposal))
        s.execute(delete(Team).where(Team.slug == "late"))
        s.execute(delete(EspnAccount).where(EspnAccount.name == "late"))
        acct = EspnAccount(name="late", secret_ref="espn:late")
        s.add(acct)
        s.flush()
        team = Team(slug="late", league_id=1, espn_team_id=1, team_name="L", account_id=acct.id)
        s.add(team)
        s.flush()
        card = Proposal(
            proposal_key="late-1",
            team_id=team.id,
            kind="lineup",
            scoring_period=7,
            version=1,
            status="open",
            items=[],
            reasoning="r",
            expected_gain=1.0,
            sources=[],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            terms_hash="h",
            discord_message_id=_snowflake(datetime.now(UTC) - timedelta(minutes=2)),
        )
        s.add(card)
        s.flush()
        card_id = card.id

    def ctx(sent_ago: timedelta, posted=()):
        deps = gm_chat.Deps(
            owner_id=1,
            team_slug="late",
            conversation_key="1",
            sent_at=datetime.now(UTC) - sent_ago,
        )
        deps.posted.update(posted)
        return SimpleNamespace(deps=deps)

    out = decide_card(ctx(timedelta(minutes=10)), card_id, "approve")
    assert "not posted before the owner's message" in out
    with session_scope() as s:
        p = s.get(Proposal, card_id)
        assert p.status == "open"
        p.discord_message_id = None  # its post failed: in the database (and the hub) only
        filed = p.created_at
    before = datetime.now(UTC) - filed + timedelta(minutes=1)
    out = decide_card(ctx(before), card_id, "approve")
    assert "no Discord post on record" in out, "a Discord message about an unposted card"
    out = decide_card(ctx(timedelta(minutes=10), posted={card_id}), card_id, "reject")
    assert "not posted before" not in out, "'drop X and reject it': a card this turn posted"
    with session_scope() as s:
        s.execute(delete(Proposal))
        s.execute(delete(Team).where(Team.slug == "late"))
        s.execute(delete(EspnAccount).where(EspnAccount.name == "late"))


def test_a_card_whose_post_failed_can_be_decided_in_the_hub_after_it_was_filed(engine, monkeypatch):
    """D61: an open card whose Discord post failed is seen in the hub from its filing, so a hub
    message after that may decide it; a Discord message may not."""
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sqlalchemy import delete

    from front_office.agents import gm_chat
    from front_office.db.models import Approval, EspnAccount, Proposal, Team
    from front_office.db.session import session_scope
    from front_office.proposals.binding import terms_hash

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    agent, _, _ = gm_chat.build_gm_agent()
    decide_card = agent._function_toolset.tools["decide_card"].function
    with session_scope() as s:
        s.execute(delete(Proposal))
        s.execute(delete(Team).where(Team.slug == "unposted"))
        s.execute(delete(EspnAccount).where(EspnAccount.name == "unposted"))
        acct = EspnAccount(name="unposted", secret_ref="espn:unposted")
        s.add(acct)
        s.flush()
        team = Team(slug="unposted", league_id=1, espn_team_id=1, team_name="U", account_id=acct.id)
        s.add(team)
        s.flush()
        expires = datetime.now(UTC) + timedelta(hours=1)
        card = Proposal(
            proposal_key="unposted-1",
            team_id=team.id,
            kind="lineup",
            scoring_period=7,
            version=1,
            status="open",
            items=[],
            reasoning="r",
            expected_gain=1.0,
            sources=[],
            expires_at=expires,
            terms_hash=terms_hash(team.id, 7, [], 1, expires),
            discord_message_id=None,
        )
        s.add(card)
        s.flush()
        card_id, filed = card.id, card.created_at
    deps = gm_chat.Deps(
        owner_id=1,
        team_slug="unposted",
        conversation_key="1",
        sent_at=filed + timedelta(seconds=5),
    )
    # In Discord a card no message shows is not seen: words there may be about an older version.
    out = decide_card(SimpleNamespace(deps=deps), card_id, "reject")
    assert "no Discord post on record" in out and "Post it again" in out and "hub" in out
    with session_scope() as s:  # posted after the hub message: the hub listed it from filing
        s.get(Proposal, card_id).discord_message_id = _snowflake(filed + timedelta(minutes=5))
    deps.hub = True
    out = decide_card(SimpleNamespace(deps=deps), card_id, "reject")
    assert "not posted before" not in out and "no Discord post" not in out, out
    with session_scope() as s:
        assert s.get(Proposal, card_id).status == "rejected"
        s.execute(delete(Approval))
        s.execute(delete(Proposal))
        s.execute(delete(Team).where(Team.slug == "unposted"))
        s.execute(delete(EspnAccount).where(EspnAccount.name == "unposted"))


def _snowflake(when):
    from front_office.agents.gm_chat import DISCORD_EPOCH_MS

    return (int(when.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22
