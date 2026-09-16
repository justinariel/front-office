"""Retryable Discord posts: model spend is never re-run to redo a failed post."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

from front_office.jobs.handlers import post_card_job, post_text_job


def test_post_card_job_reposts_and_stores_message_id(db, monkeypatch):
    import front_office.chat.cards as cards
    import front_office.jobs.handlers as handlers
    from front_office.db.models import EspnAccount, Proposal, Team

    @contextmanager
    def fixture_scope():
        yield db

    monkeypatch.setattr(handlers, "session_scope", fixture_scope)

    acct = EspnAccount(name="a", secret_ref="espn:a")
    db.add(acct)
    db.flush()
    team = Team(
        slug="one",
        league_id=1,
        espn_team_id=1,
        team_name="one",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(team)
    db.flush()
    prop = Proposal(
        proposal_key="k1",
        team_id=team.id,
        kind="lineup",
        status="open",
        version=1,
        items=[],
        terms_hash="t1",
        expires_at=datetime.now(UTC),
    )
    db.add(prop)
    db.flush()

    calls = {}

    def fake_post(channel_id, card, detail, *, proposal_id, version, role, thread_name):
        calls["card"] = (channel_id, card, proposal_id, version, role, thread_name)
        cards.LAST_THREAD["id"] = 777
        return 12345

    monkeypatch.setattr(cards, "post_decision_card", fake_post)
    monkeypatch.setattr(cards, "update_card", lambda *a, **k: calls.setdefault("updated", a))

    out = post_card_job(
        {
            "channel_id": 42,
            "card": "card text",
            "detail": "detail text",
            "proposal_id": prop.id,
            "version": 1,
            "role": "head_coach",
            "thread_name": "Lineup week 2: one",
            "old_msg": 99,
            "set_thread": True,
        }
    )
    assert out == {"posted": True, "message_id": 12345}
    assert calls["card"][0] == 42 and calls["updated"][1] == 99
    db.flush()
    got = db.get(Proposal, prop.id)
    assert got.discord_message_id == 12345
    assert got.discord_thread_id == 777


def _team_and_prop(db, status="open", message_id=None):
    from front_office.db.models import EspnAccount, Proposal, Team

    acct = EspnAccount(name="b", secret_ref="espn:b")
    db.add(acct)
    db.flush()
    team = Team(
        slug="two",
        league_id=1,
        espn_team_id=1,
        team_name="two",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(team)
    db.flush()
    prop = Proposal(
        proposal_key="k2",
        team_id=team.id,
        kind="lineup",
        status=status,
        version=1,
        items=[],
        terms_hash="t2",
        expires_at=datetime.now(UTC),
        discord_message_id=message_id,
    )
    db.add(prop)
    db.flush()
    return prop


def test_post_card_job_skips_a_superseded_card(db, monkeypatch):
    import front_office.chat.cards as cards
    import front_office.jobs.handlers as handlers

    @contextmanager
    def fixture_scope():
        yield db

    monkeypatch.setattr(handlers, "session_scope", fixture_scope)
    prop = _team_and_prop(db, status="superseded")

    def boom(*a, **k):
        raise AssertionError("must not post a stale card")

    monkeypatch.setattr(cards, "post_decision_card", boom)
    out = post_card_job(
        {"channel_id": 42, "card": "c", "detail": "d", "proposal_id": prop.id, "version": 1}
    )
    assert "skipped" in out


def test_post_card_job_enqueues_deferred_explanation(db, monkeypatch):
    import front_office.chat.cards as cards
    import front_office.jobs.handlers as handlers
    from front_office.db.models import Job

    @contextmanager
    def fixture_scope():
        yield db

    monkeypatch.setattr(handlers, "session_scope", fixture_scope)
    prop = _team_and_prop(db)
    monkeypatch.setattr(cards, "post_decision_card", lambda *a, **k: 555)
    out = post_card_job(
        {
            "channel_id": 42,
            "card": "c",
            "detail": "d",
            "proposal_id": prop.id,
            "version": 1,
            "then_explain": {"proposal_id": prop.id, "context": {"x": 1}},
        }
    )
    assert out == {"posted": True, "message_id": 555}
    from sqlalchemy import select

    jobs = db.execute(select(Job).where(Job.kind == "lineup_explain")).scalars().all()
    assert len(jobs) == 1 and jobs[0].payload["proposal_id"] == prop.id


def test_post_text_job_posts_to_channel(monkeypatch):
    import front_office.chat.cards as cards
    import front_office.chat.surface as surface

    sent = {}
    monkeypatch.setattr(
        surface, "post_message", lambda tok, cid, text, **k: sent.setdefault("msg", (cid, text))
    )
    monkeypatch.setattr(
        cards, "log_channel_post", lambda cid, text, **k: sent.setdefault("log", (cid, text))
    )
    out = post_text_job({"channel_id": 7, "text": "hello", "role": "gm"})
    assert out == {"posted": True}
    assert sent["msg"] == (7, "hello") and sent["log"] == (7, "hello")
