"""Data model per docs/DESIGN.md section 4. All times UTC."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONB, list[Any]: JSONB}


def _now():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# ---- secrets and accounts -------------------------------------------------


class Secret(Base):
    __tablename__ = "secrets"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    value_enc: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class EspnAccount(Base):
    __tablename__ = "espn_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    secret_ref: Mapped[str] = mapped_column(String(200))
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    cookie_first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Team(Base):
    __tablename__ = "teams"
    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    league_id: Mapped[int] = mapped_column(BigInteger)
    espn_team_id: Mapped[int | None] = mapped_column(Integer)
    team_name: Mapped[str] = mapped_column(String(200))
    account_id: Mapped[int] = mapped_column(ForeignKey("espn_accounts.id"))
    discord_channel_id: Mapped[int | None] = mapped_column(BigInteger)
    playbook_path: Mapped[str | None] = mapped_column(String(300))
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---- league state ----------------------------------------------------------


class LeagueSnapshot(Base):
    __tablename__ = "league_snapshots"
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    season: Mapped[int] = mapped_column(Integer)
    scoring_period: Mapped[int] = mapped_column(Integer)
    taken_at: Mapped[datetime] = _now()
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    content_hash: Mapped[str] = mapped_column(String(64))
    settings_hash: Mapped[str] = mapped_column(String(64))
    roster_hash: Mapped[str | None] = mapped_column(String(64))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_snapshots_team_taken", "team_id", "taken_at"),)


class Player(Base):
    __tablename__ = "players"
    espn_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    sleeper_id: Mapped[str | None] = mapped_column(String(20), index=True)
    name: Mapped[str] = mapped_column(String(200))
    nfl_team: Mapped[str | None] = mapped_column(String(10))
    position: Mapped[str | None] = mapped_column(String(10))
    status: Mapped[str | None] = mapped_column(String(30))
    depth_chart_position: Mapped[str | None] = mapped_column(String(10))
    depth_chart_order: Mapped[int | None] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SleeperPlayer(Base):
    """Every active NFL skill player as Sleeper sees him, ESPN id or not. Sleeper's dump maps
    only a quarter of active players to ESPN ids, so intel matches the rest by name and team."""

    __tablename__ = "sleeper_players"
    sleeper_id: Mapped[str] = mapped_column(String(20), primary_key=True)
    espn_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    name: Mapped[str] = mapped_column(String(200))
    nfl_team: Mapped[str | None] = mapped_column(String(10), index=True)
    position: Mapped[str | None] = mapped_column(String(10))
    status: Mapped[str | None] = mapped_column(String(30))
    depth_chart_position: Mapped[str | None] = mapped_column(String(10))
    depth_chart_order: Mapped[int | None] = mapped_column(Integer)
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # age, years_exp, injury detail
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class NewsItem(Base):
    __tablename__ = "news_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(50))
    source_id: Mapped[str] = mapped_column(String(200))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = _now()
    headline: Mapped[str] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    player_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)
    triage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    __table_args__ = (UniqueConstraint("source", "source_id", name="uq_news_source_id"),)


class Candidate(Base):
    __tablename__ = "candidates"
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(BigInteger, index=True)
    reason: Mapped[str] = mapped_column(String(30))
    cause_news_id: Mapped[int | None] = mapped_column(ForeignKey("news_items.id"))
    created_at: Mapped[datetime] = _now()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Projection(Base):
    __tablename__ = "projections"
    id: Mapped[int] = mapped_column(primary_key=True)
    player_id: Mapped[int] = mapped_column(BigInteger, index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    season: Mapped[int] = mapped_column(Integer)
    scoring_period: Mapped[int] = mapped_column(Integer)
    settings_hash: Mapped[str] = mapped_column(String(64))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("league_snapshots.id"))
    source: Mapped[str] = mapped_column(String(30))
    fetched_at: Mapped[datetime] = _now()
    points_league: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    components: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    horizon: Mapped[str] = mapped_column(String(20))
    is_missing: Mapped[bool] = mapped_column(Boolean, default=False)


# ---- agents and proposals --------------------------------------------------


class AgentReport(Base):
    __tablename__ = "agent_reports"
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"))
    role: Mapped[str] = mapped_column(String(30))
    stage: Mapped[str | None] = mapped_column(String(30))
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(60))
    prompt_hash: Mapped[str] = mapped_column(String(64))
    input_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    sources: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    usage: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 5))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now()


class Proposal(Base):
    __tablename__ = "proposals"
    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_key: Mapped[str] = mapped_column(String(36), index=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    kind: Mapped[str] = mapped_column(String(30))
    scoring_period: Mapped[int] = mapped_column(Integer, default=0)
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(30), default="open")
    items: Mapped[list[Any]] = mapped_column(JSONB)
    reasoning: Mapped[str | None] = mapped_column(Text)
    expected_gain: Mapped[Decimal | None] = mapped_column(Numeric(8, 2))
    risks: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    sources: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    supersedes_id: Mapped[int | None] = mapped_column(ForeignKey("proposals.id"))
    report_id: Mapped[int | None] = mapped_column(ForeignKey("agent_reports.id"))
    terms_hash: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(20), default="agent")
    confidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    discord_message_id: Mapped[int | None] = mapped_column(BigInteger)
    discord_thread_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("proposal_key", "version", name="uq_proposal_version"),)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(primary_key=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    version: Mapped[int] = mapped_column(Integer)
    terms_hash: Mapped[str] = mapped_column(String(64))
    approver_discord_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    decision: Mapped[str] = mapped_column(String(10))  # approve | reject
    created_at: Mapped[datetime] = _now()
    __table_args__ = (UniqueConstraint("proposal_id", "version", name="uq_one_authorization"),)


class Execution(Base):
    __tablename__ = "executions"
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("espn_accounts.id"))
    authorization_kind: Mapped[str] = mapped_column(String(20))  # exact_move | policy
    authorization_ref: Mapped[int] = mapped_column(Integer)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    state: Mapped[str] = mapped_column(String(30), default="queued")
    mode: Mapped[str] = mapped_column(String(10), default="shadow")
    owner: Mapped[str | None] = mapped_column(String(200))
    owner_token: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    intent_persisted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    request: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    readback: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    reconciliation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("authorization_kind", "authorization_ref", name="uq_one_execution"),
    )


class RetryAuthorization(Base):
    __tablename__ = "retry_authorizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    execution_id: Mapped[int] = mapped_column(ForeignKey("executions.id"))
    reconciliation_hash: Mapped[str] = mapped_column(String(64))
    approver_discord_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = _now()


class PolicyVersion(Base):
    __tablename__ = "policy_versions"
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    kind: Mapped[str] = mapped_column(String(30))
    policy: Mapped[dict[str, Any]] = mapped_column(JSONB)
    terms_hash: Mapped[str] = mapped_column(String(64))
    approved_by: Mapped[int | None] = mapped_column(BigInteger)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    superseded_by: Mapped[int | None] = mapped_column(ForeignKey("policy_versions.id"))


class PolicyFiring(Base):
    __tablename__ = "policy_firings"
    id: Mapped[int] = mapped_column(primary_key=True)
    policy_version_id: Mapped[int] = mapped_column(ForeignKey("policy_versions.id"))
    event_ref: Mapped[str] = mapped_column(String(200))
    mode: Mapped[str] = mapped_column(String(10))  # shadow | live
    fired_at: Mapped[datetime] = _now()
    matched_owner_decision: Mapped[bool | None] = mapped_column(Boolean)
    execution_id: Mapped[int | None] = mapped_column(ForeignKey("executions.id"))


class DecisionRecord(Base):
    __tablename__ = "decision_records"
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("league_snapshots.id"))
    projection_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    news_ids: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    feasible_set: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    staff_choice: Mapped[dict[str, Any]] = mapped_column(JSONB)
    unchanged_choice: Mapped[dict[str, Any]] = mapped_column(JSONB)
    optimizer_choice: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expected_points: Mapped[dict[str, Any]] = mapped_column(JSONB)
    # What the judgment saw, frozen: each candidate's intel with the game lines and their age,
    # research overrides, rejected coach adjustments. Lines are refetched hourly and overwritten.
    inputs: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()


class Outcome(Base):
    __tablename__ = "outcomes"
    id: Mapped[int] = mapped_column(primary_key=True)
    decision_record_id: Mapped[int] = mapped_column(ForeignKey("decision_records.id"))
    realized_points: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    waiver_result: Mapped[str | None] = mapped_column(String(20))
    accepted: Mapped[bool | None] = mapped_column(Boolean)
    computed_at: Mapped[datetime] = _now()


# ---- operations ------------------------------------------------------------


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(50))
    priority: Mapped[int] = mapped_column(Integer, default=10)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    idempotency_key: Mapped[str] = mapped_column(String(300), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    owner: Mapped[str | None] = mapped_column(String(200))
    owner_token: Mapped[str | None] = mapped_column(String(36))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    last_error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _now()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_jobs_runnable", "status", "priority", "run_at"),)


class Heartbeat(Base):
    __tablename__ = "heartbeats"
    worker_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    last_beat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    version: Mapped[str | None] = mapped_column(String(40))


class ModelCall(Base):
    __tablename__ = "model_calls"
    id: Mapped[int] = mapped_column(primary_key=True)
    report_id: Mapped[int | None] = mapped_column(ForeignKey("agent_reports.id"))
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(60))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_read_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cache_write_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 5))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _now()


class Setting(Base):
    """Global switches and small key-value state (execution modes, kill switch, channel ids)."""

    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Conversation(Base):
    """GM conversation memory, keyed by Discord channel or thread id."""

    __tablename__ = "conversations"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    team_slug: Mapped[str | None] = mapped_column(String(100))
    messages: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class HandledMessage(Base):
    """Discord message ids claimed by a worker instance, so overlapping deploys answer once."""

    __tablename__ = "handled_messages"
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    claimed_by: Mapped[str] = mapped_column(String(200))
    claimed_at: Mapped[datetime] = _now()


class WatchdogAlert(Base):
    __tablename__ = "watchdog_alerts"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    count: Mapped[int] = mapped_column(Integer, default=0)


# ---- the owner's hub (D56) --------------------------------------------------


class HubRequest(Base):
    """A signed request from the owner's hub: approve or reject a card, or a chat message.

    The hub inserts it (through SQL functions it owns) and never writes decisions or history
    itself; the worker verifies the signature and runs it through the existing code paths.
    """

    __tablename__ = "hub_requests"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    nonce: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)  # the hub's replay guard
    kind: Mapped[str] = mapped_column(String(16))  # decision | chat
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("proposals.id"))
    version: Mapped[int | None] = mapped_column(Integer)
    decision: Mapped[str | None] = mapped_column(String(10))  # approve | reject
    team_slug: Mapped[str | None] = mapped_column(String(64))  # chat; null = the general one
    body: Mapped[str | None] = mapped_column(Text)  # chat: the owner's message, <= 2000 chars
    requested_ms: Mapped[int] = mapped_column(BigInteger)  # epoch ms, part of the signed payload
    signature: Mapped[str] = mapped_column(String(64))  # lowercase hex HMAC-SHA256
    created_at: Mapped[datetime] = _now()
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    outcome: Mapped[str | None] = mapped_column(String(32))
    message: Mapped[str | None] = mapped_column(String(300))  # one plain sentence for the hub
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Not in the hub's contract: when the worker took the row, then when it last renewed it (every
    # minute while it runs the request, and when a chat turn that had to wait for its conversation
    # begins), so a row left in `working` by a worker that died can be told from one that is still
    # being answered.
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("kind in ('decision', 'chat')", name="ck_hub_requests_kind"),
        CheckConstraint(
            "decision is null or decision in ('approve', 'reject')", name="ck_hub_requests_decision"
        ),
        CheckConstraint(
            "status in ('pending', 'working', 'done', 'failed')", name="ck_hub_requests_status"
        ),
        CheckConstraint("char_length(body) <= 2000", name="ck_hub_requests_body_length"),
        CheckConstraint(
            "(kind = 'decision' and proposal_id is not null and version is not null"
            " and decision is not null and body is null)"
            " or (kind = 'chat' and body is not null and proposal_id is null"
            " and version is null and decision is null)",
            name="ck_hub_requests_shape",
        ),
        Index(
            "ix_hub_requests_open",
            "status",
            "created_at",
            postgresql_where=text("status in ('pending', 'working')"),
        ),
    )


class HubMessage(Base):
    """One side of a hub chat exchange: the owner's message (inserted by the hub with its
    request) and the GM's reply (inserted by the worker). Only exchanges that started in the hub."""

    __tablename__ = "hub_messages"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("hub_requests.id"))
    role: Mapped[str] = mapped_column(String(8))  # owner | gm
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _now()
    __table_args__ = (CheckConstraint("role in ('owner', 'gm')", name="ck_hub_messages_role"),)
