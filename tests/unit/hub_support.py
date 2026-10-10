"""Shared by the hub request tests: signed rows, a fake Discord, a clean database."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import delete, text

from front_office.chat import cards, surface
from front_office.db.models import (
    AgentReport,
    Approval,
    Conversation,
    EspnAccount,
    Execution,
    HubMessage,
    HubRequest,
    Job,
    ModelCall,
    Proposal,
    Setting,
    Team,
)
from front_office.db.session import get_session_factory, session_scope, set_setting
from front_office.execution import decisions
from front_office.hub import process, signing
from front_office.proposals.service import create_or_supersede
from front_office.settings import Settings

KEY = "k3y-for-tests-only"
OWNER = 801687583599230996
TOKEN = "test-bot-token"

# Children before parents: these tests commit through session_scope, so whatever they leave
# behind leaks into later test modules that assume the shared database's state.
WIPE = (
    HubMessage,
    HubRequest,
    ModelCall,
    AgentReport,
    Job,
    Execution,
    Approval,
    Proposal,
    Team,
    EspnAccount,
    Setting,
    Conversation,
)


def wipe() -> None:
    with session_scope() as s:
        for model in WIPE:
            s.execute(delete(model))


def warm_pool(connections: int = 4) -> None:
    """Open the pool's connections before a test that watches a clock. A new connection is a
    backend the server forks, and on a busy machine that can outlast a test's whole lease."""
    sessions = [get_session_factory()() for _ in range(connections)]
    try:
        for s in sessions:
            s.execute(text("select 1"))
    finally:
        for s in sessions:
            s.close()


def now_ms() -> int:
    return int(time.time() * 1000)


def minutes_ago(minutes: float) -> datetime:
    """A moment on the database's clock (the tests and the database share a machine)."""
    return datetime.now(UTC) - timedelta(minutes=minutes)


def ms_ago(minutes: float) -> int:
    """The hub's timestamp for a request it signed this long ago."""
    return now_ms() - round(minutes * 60 * 1000)


def settings(**override) -> Settings:
    base = {"hub_request_key": KEY, "discord_owner_id": OWNER, "discord_bot_token": TOKEN}
    return Settings(_env_file=None, **{**base, **override})


def install_settings(monkeypatch, value: Settings) -> None:
    for module in (process, decisions, cards):
        monkeypatch.setattr(module, "get_settings", lambda: value)


class FakeDiscord:
    """Discord's REST API, one level below the posting helpers (surface._request)."""

    def __init__(self) -> None:
        self.calls: list[SimpleNamespace] = []
        self.fail = lambda call, n: False  # (call, 1-based call number) -> answer with a 500

    def __call__(self, token, method, path, **kwargs):
        call = SimpleNamespace(token=token, method=method, path=path, json=kwargs.get("json"))
        self.calls.append(call)
        n = len(self.calls)
        if self.fail(call, n):
            return SimpleNamespace(status_code=500, text="upstream trouble", json=lambda: {})
        return SimpleNamespace(status_code=200, text="", json=lambda: {"id": str(9000 + n)})

    def install(self, monkeypatch) -> FakeDiscord:
        monkeypatch.setattr(surface, "_request", self)
        return self

    @property
    def posts(self) -> list[SimpleNamespace]:
        return [c for c in self.calls if c.method == "POST"]

    @property
    def edits(self) -> list[SimpleNamespace]:
        return [c for c in self.calls if c.method == "PATCH"]


# ---- rows the hub would have inserted ------------------------------------------------------


def decision_values(
    proposal_id: int,
    version: int,
    decision: str,
    *,
    key: str = KEY,
    nonce: uuid.UUID | None = None,
    requested_ms: int | None = None,
    signature: str | None = None,
) -> dict:
    nonce = nonce or uuid.uuid4()
    ms = now_ms() if requested_ms is None else requested_ms
    message = signing.decision_message(nonce, ms, proposal_id, version, decision)
    return {
        "nonce": nonce,
        "kind": "decision",
        "proposal_id": proposal_id,
        "version": version,
        "decision": decision,
        "requested_ms": ms,
        "signature": signature or signing.sign(key, message),
    }


def chat_values(
    body: str,
    team_slug: str | None = None,
    *,
    key: str = KEY,
    nonce: uuid.UUID | None = None,
    requested_ms: int | None = None,
    signature: str | None = None,
) -> dict:
    nonce = nonce or uuid.uuid4()
    ms = now_ms() if requested_ms is None else requested_ms
    message = signing.chat_message(nonce, ms, team_slug, body)
    return {
        "nonce": nonce,
        "kind": "chat",
        "team_slug": team_slug,
        "body": body,
        "requested_ms": ms,
        "signature": signature or signing.sign(key, message),
    }


def add_request(**values) -> int:
    """Insert a row as the hub's SQL function would (a chat also gets its `owner` message)."""
    with session_scope() as s:
        row = HubRequest(**values)
        s.add(row)
        s.flush()
        if row.kind == "chat":
            s.add(HubMessage(request_id=row.id, role="owner", body=row.body))
        return row.id


def get_request(request_id: int) -> HubRequest:
    with session_scope() as s:
        return s.get(HubRequest, request_id)


def messages(request_id: int) -> list[tuple[str, str]]:
    with session_scope() as s:
        rows = (
            s.query(HubMessage).filter(HubMessage.request_id == request_id).order_by(HubMessage.id)
        )
        return [(m.role, m.body) for m in rows]


def count(model) -> int:
    with session_scope() as s:
        return s.query(model).count()


# ---- teams and cards ------------------------------------------------------------------------


def make_team(slug: str = "tt", channel_id: int | None = 555) -> int:
    with session_scope() as s:
        acct = EspnAccount(name=f"acct-{slug}", secret_ref=f"espn:{slug}")
        s.add(acct)
        s.flush()
        team = Team(
            slug=slug,
            league_id=1,
            espn_team_id=1,
            team_name=f"Team {slug}",
            account_id=acct.id,
            discord_channel_id=channel_id,
            validated_at=datetime.now(UTC),
        )
        s.add(team)
        s.flush()
        return team.id


def set_channel(name: str, channel_id: int) -> None:
    with session_scope() as s:
        set_setting(s, f"discord:channel:{name}", channel_id)


def make_card(
    team_id: int,
    *,
    kind: str = "lineup",
    message_id: int | None = 777,
    reasoning: str = "**Decision: Start Runner Two**\nBecause the numbers say so.",
    expires_in: timedelta = timedelta(hours=1),
    items: list[dict] | None = None,
) -> tuple[int, int]:
    """An open card with a Discord message; returns (proposal_id, version)."""
    with session_scope() as s:
        proposal, _ = create_or_supersede(
            s,
            team_id=team_id,
            kind=kind,
            scoring_period=1,
            items=items or [{"player_id": 10, "from_slot": 20, "to_slot": 23}],
            reasoning=reasoning,
            expected_gain=5.0,
            sources=[],
            expires_at=datetime.now(UTC) + expires_in,
            report_id=None,
        )
        proposal.discord_message_id = message_id
        return proposal.id, proposal.version
