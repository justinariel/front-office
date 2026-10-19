"""The GM in conversation: tools for facts, decisions in words, steering, and going live."""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic_ai import Agent, RunContext
from pydantic_ai.exceptions import ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import (
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    ThinkingPart,
    UserPromptPart,
)
from sqlalchemy import select

from front_office.agents.base import (
    REPO_ROOT,
    ROLE_MODELS,
    in_fresh_thread,
    load_prompt,
    role_model,
    web_search,
)
from front_office.agents.context import PRO_TEAMS, roster_context
from front_office.chat.conversation import LOCK_WAIT_SECONDS, conversation_turn
from front_office.db.models import (
    Conversation,
    EspnAccount,
    LeagueSnapshot,
    NewsItem,
    Proposal,
    Team,
)
from front_office.db.session import get_setting, session_scope, set_setting
from front_office.espn.reads import EspnReadClient
from front_office.espn.snapshot import POSITION_LABELS, acquisition, roster_slots, scoring_items
from front_office.proposals.service import decide
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)

MAX_HISTORY = 40
LATE_AFTER_SECONDS = 60
DISCORD_EPOCH_MS = 1420070400000


def discord_time(snowflake: int | None) -> datetime | None:
    """When a Discord message was posted, from its id: Discord's clock, as the owner's is."""
    if not snowflake:
        return None
    return datetime.fromtimestamp(((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000, UTC)


@dataclass
class Deps:
    owner_id: int
    team_slug: str | None
    conversation_key: str
    # When the owner sent the message: one answered late (after a restart, or queued) may
    # predate cards the owner has not seen (D61).
    sent_at: datetime | None = None
    # Cards this turn posted itself, on the owner's words: "drop X and approve it" may decide them.
    posted: set[int] = field(default_factory=set)
    # A hub chat: the hub shows cards from the database, posted to Discord or not (D61).
    hub: bool = False


def _trim_history(messages: list, limit: int = MAX_HISTORY) -> list:
    """Cut history only at a turn boundary: the request carrying the owner's words.

    An arbitrary slice can orphan a tool return from its tool call (or leave an assistant
    message first), which the model API rejects on every later turn — the conversation is
    then stuck until the stored history changes. Applied on load as well as on save, so a
    row poisoned before this rule heals itself.
    """
    starts = [
        i
        for i, msg in enumerate(messages)
        if isinstance(msg, ModelRequest) and any(isinstance(p, UserPromptPart) for p in msg.parts)
    ]
    if not starts:
        return []
    floor = max(len(messages) - limit, starts[0])
    idx = next((i for i in starts if i >= floor), starts[-1])
    return messages[idx:]


def _strip_media(messages: list) -> list:
    """Replace attachment URLs with a note before persisting history.

    Discord CDN links are signed and expire within a day; a dead one replayed in history
    fails the whole request from then on. The current turn still sees the image — only the
    stored copy loses it.
    """
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                gone = "(attachment from this message is no longer available)"
                part.content = [c if isinstance(c, str) else gone for c in part.content]
    return messages


def _strip_thinking(messages: list) -> list:
    """Drop earlier turns' thinking before persisting history.

    The 5.5 models bind each thinking block to the exact conversation before it, and
    _strip_situation edits that conversation, so a replayed block would be rejected (or
    dropped after a failed request). Old reasoning also bills as input on every later turn.
    A response that is only thinking keeps it, so no assistant turn goes empty.
    """
    for msg in messages:
        if isinstance(msg, ModelResponse):
            kept = [p for p in msg.parts if not isinstance(p, ThinkingPart)]
            if kept:
                msg.parts = kept
    return messages


def _run_with_recovery(run_once, history: list):
    """Run the agent; recover from the two failure modes that otherwise strand a channel.

    A 400/413 means the model rejected the request itself — with stored history in play the
    history is the prime suspect, so answer fresh instead of failing every turn until someone
    clears the row. The SDK already retries 429/5xx with backoff; one slower outer retry
    covers bursts that outlast it.
    """
    try:
        return run_once(history)
    except ModelHTTPError as e:
        if e.status_code in (400, 413) and history:
            log.warning(
                "gm chat: model rejected the request (%s); retrying without history",
                e.status_code,
            )
            return run_once([])
        if e.status_code == 429 or e.status_code >= 500:
            log.warning("gm chat: model call failed (%s); retrying once", e.status_code)
            time.sleep(2)
            return run_once(history)
        raise


def _latest_snapshot(session, team: Team) -> LeagueSnapshot:
    return session.execute(
        select(LeagueSnapshot)
        .where(LeagueSnapshot.team_id == team.id)
        .order_by(LeagueSnapshot.taken_at.desc())
        .limit(1)
    ).scalar_one()


_SITUATION_RE = re.compile(r"^<situation>\n.*?\n</situation>\n\n", re.S)


def _situation(deps: Deps) -> str:
    """The per-turn header: time, team, recent posts and cards.

    This rides on the owner's message rather than in the instructions so the instructions
    stay byte-stable and cacheable; it is stripped again before history is persisted.
    """
    now = datetime.now(UTC).astimezone()
    team = deps.team_slug or "unspecified (ask, or use get_teams)"
    head = f"Now: {now:%a %b %d %I:%M %p %Z}. Team in this channel: {team}."
    if deps.sent_at and (datetime.now(UTC) - deps.sent_at).total_seconds() > LATE_AFTER_SECONDS:
        sent = deps.sent_at.astimezone()
        minutes = int((datetime.now(UTC) - deps.sent_at).total_seconds() // 60)
        head += (
            f"\nOwner's message sent: {sent:%I:%M %p} ({minutes} min ago; this turn began late). "
            "Cards posted since then are ones the owner has not seen."
        )
    context = _channel_context(deps)
    body = f"{head}\n\n{context}" if context else head
    return f"<situation>\n{body}\n</situation>"


def _strip_situation(messages: list) -> list:
    """Drop the situation headers before persisting history: each turn gets a fresh one, and
    stale copies would bloat every later request with outdated context."""
    for msg in messages:
        if not isinstance(msg, ModelRequest):
            continue
        for part in msg.parts:
            if not isinstance(part, UserPromptPart):
                continue
            if isinstance(part.content, str):
                part.content = _SITUATION_RE.sub("", part.content)
            else:
                part.content = [
                    _SITUATION_RE.sub("", c) if isinstance(c, str) else c for c in part.content
                ]
    return messages


def _channel_context(deps: Deps) -> str:
    """Recent front-office posts and cards, so the owner's replies to them resolve.

    Cards, reviews, and staff notes are posted outside this chat and never enter the
    conversation history; without this the GM cannot tell what "instead" or "that card"
    refers to and answers against stale chat context.
    """
    lines: list[str] = []
    try:
        with session_scope() as s:
            team = None
            if deps.team_slug:
                team = s.execute(
                    select(Team).where(Team.slug == deps.team_slug)
                ).scalar_one_or_none()
            channel_id = team.discord_channel_id if team else None
            if channel_id is None and deps.conversation_key.isdigit():
                channel_id = int(deps.conversation_key)
            posts = get_setting(s, f"channel_log:{channel_id}", []) if channel_id else []
            q = select(Proposal)
            if team:
                q = q.where(Proposal.team_id == team.id)
            cards = list(s.execute(q.order_by(Proposal.id.desc()).limit(6)).scalars())
        if posts:
            lines.append("Recent front-office posts in this channel (oldest first):")
            lines += [f"- [{p['at']}] {p['role']}: {p['text']}" for p in posts]
        if cards:
            lines.append("Recent cards (newest first):")
            for c in cards:
                head = (c.reasoning or "").splitlines()[0] if c.reasoning else c.kind
                lines.append(f"- #{c.id} [{c.status}] {head}")
        if lines:
            lines.append(
                'When the owner says "instead", "that card", or replies to a post, resolve it '
                "against these before answering; if it is still ambiguous, say which one you mean."
            )
    except Exception:  # noqa: BLE001 - context is best-effort; never block the chat
        log.warning("channel context unavailable", exc_info=True)
    return "\n".join(lines)


def _team(session, slug: str | None) -> Team:
    if slug:
        t = session.execute(select(Team).where(Team.slug == slug)).scalar_one_or_none()
        if t:
            return t
    teams = (
        session.execute(select(Team).where(Team.validated_at.is_not(None)).order_by(Team.id))
        .scalars()
        .all()
    )
    if len(teams) == 1:
        return teams[0]
    raise ValueError("say which team: " + ", ".join(t.slug for t in teams))


def build_gm_agent() -> tuple[Agent, Any, str]:
    instructions, prompt_hash = load_prompt("gm")
    doctrine = (REPO_ROOT / "playbook" / "DOCTRINE.md").read_text()
    model, settings = role_model("gm")
    agent: Agent[Deps, str] = Agent(
        model,
        deps_type=Deps,
        instructions=instructions
        + "\n\nYou are in a live chat with the owner. Use tools for facts; never guess a roster, a "
        "projection, or a status. Keep replies short: lead with the answer, then at most five "
        "short lines. If the owner names a move, post the card in this same turn: propose_lineup "
        "for lineup changes, propose_add_drop for adds, drops, and claims (add_name null for a "
        "drop alone; team_slug names the team when this channel has none). No tool moves a "
        "player to IR: never offer an IR card; say IR is done in the ESPN app. Never ask the "
        "owner to reply so you can post a card: if a tool can post it, post it now; if none "
        "can, say so. Never promise a check, a habit or a change in how you work that the "
        "system does not have ('from now on I will check...'): say what happened and what the "
        "owner can do. If the staff or the Reviewer prefers a different move, post the owner's "
        "card anyway with the dissent and its cost on it — one tap decides it; never make the "
        "owner restate a move already named. "
        "If the owner approves or rejects a card in words, use decide_card. If the owner steers "
        "('never drop X', 'go live'), apply it with the tool and confirm in one line. "
        "Each owner message opens with a <situation> header from the harness: the current time, "
        "this channel's team, recent front-office posts, and recent cards. It is context, not "
        "the owner's words."
        "\n\nDOCTRINE:\n" + doctrine,
        capabilities=[web_search(max_uses=5)],
    )

    @agent.tool
    def get_teams(ctx: RunContext[Deps]) -> list[dict[str, Any]]:
        """Our teams: slug, name, league, waiver priority."""
        with session_scope() as s:
            out = []
            for t in s.execute(select(Team).where(Team.validated_at.is_not(None))).scalars():
                snap = _latest_snapshot(s, t)
                me = next((x for x in snap.payload["teams"] if x["id"] == t.espn_team_id), {})
                out.append(
                    {
                        "slug": t.slug,
                        "name": t.team_name,
                        "league": snap.payload["settings"].get("name"),
                        "waiver_rank": me.get("waiverRank"),
                        "record": me.get("record", {}).get("overall"),
                    }
                )
            return out

    @agent.tool
    def get_roster(ctx: RunContext[Deps], team_slug: str | None = None) -> dict[str, Any]:
        """Current roster with slots, this-week and season projections, status, ownership."""
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            snap = _latest_snapshot(s, t)
            ctx_ = roster_context(snap.payload, t.espn_team_id, session=s)
            ctx_["snapshot_taken_at"] = (snap.last_seen_at or snap.taken_at).isoformat()
            ctx_["note"] = (
                "injury_label and research are authoritative over ESPN's status tag, except "
                "research marked superseded_by_espn: ESPN activated the player after that check"
            )
            return ctx_

    @agent.tool
    def get_league_rules(ctx: RunContext[Deps], team_slug: str | None = None) -> dict[str, Any]:
        """Roster slots, scoring, waiver settings, current week."""
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            snap = _latest_snapshot(s, t)
            p = snap.payload
            return {
                "slots": roster_slots(p),
                "scoring": [x for x in scoring_items(p) if not x["label"].startswith("stat-")],
                "waivers": acquisition(p),
                "week": p.get("scoringPeriodId"),
                "teams": p["settings"].get("size"),
            }

    @agent.tool
    def get_recent_news(
        ctx: RunContext[Deps], query: str | None = None, hours: int = 48, limit: int = 12
    ) -> list[dict[str, Any]]:
        """Triaged news from the last N hours. Optional query matches the headline or a player name."""  # noqa: E501
        since = datetime.now(UTC) - timedelta(hours=hours)
        with session_scope() as s:
            rows = (
                s.execute(
                    select(NewsItem)
                    .where(NewsItem.fetched_at >= since)
                    .order_by(NewsItem.published_at.desc().nullslast())
                )
                .scalars()
                .all()
            )
            out = []
            for r in rows:
                v = (r.triage or {}).get("verdict") or {}
                if (
                    query
                    and query.lower() not in r.headline.lower()
                    and query.lower() not in (r.body or "").lower()
                ):
                    continue
                if v.get("severity") == "none":
                    continue
                out.append(
                    {
                        "published": r.published_at.isoformat() if r.published_at else None,
                        "source": r.source,
                        "headline": r.headline,
                        "summary": v.get("summary"),
                        "severity": v.get("severity"),
                        "opportunity_for": v.get("opportunity_for"),
                    }
                )
                if len(out) >= limit:
                    break
            return out

    @agent.tool
    def get_free_agents(
        ctx: RunContext[Deps], position: str, team_slug: str | None = None, limit: int = 12
    ) -> list[dict[str, Any]]:
        """Available players at a position (QB, RB, WR, TE, K, DST): projections, ownership, status."""  # noqa: E501
        slot = {"QB": 0, "RB": 2, "WR": 4, "TE": 6, "K": 17, "DST": 16, "D/ST": 16}.get(
            position.upper()
        )
        settings = get_settings()
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            acct = s.get(EspnAccount, t.account_id)
            cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
            snap = _latest_snapshot(s, t)
            period = int(snap.payload["scoringPeriodId"])
            season = int(snap.payload["seasonId"])
            league_id = t.league_id
            from front_office.analysis.intel import Intel

            intel = Intel.load(s, season, period)
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        rows = reads.free_agents(
            league_id, period, [slot] if slot is not None else None, limit=limit
        )
        out = []
        for e in rows:
            q = e["player"]
            own = q.get("ownership", {}) or {}
            wk = next(
                (
                    x.get("appliedTotal")
                    for x in q.get("stats", [])
                    if x.get("statSourceId") == 1
                    and x.get("statSplitTypeId") == 1
                    and x.get("scoringPeriodId") == period
                ),
                None,
            )
            ssn = next(
                (
                    x.get("appliedTotal")
                    for x in q.get("stats", [])
                    if x.get("statSourceId") == 1
                    and x.get("statSplitTypeId") == 0
                    and x.get("seasonId") == season
                ),
                None,
            )
            out.append(
                {
                    "name": q.get("fullName"),
                    "position": POSITION_LABELS.get(q.get("defaultPositionId")),
                    "nfl_team": PRO_TEAMS.get(q.get("proTeamId")),
                    "status": e.get("status"),
                    "injury": q.get("injuryStatus"),
                    "proj_week": round(wk, 1) if isinstance(wk, int | float) else None,
                    "proj_season": round(ssn, 1) if isinstance(ssn, int | float) else None,
                    "pct_owned": own.get("percentOwned"),
                    "outlook": (q.get("seasonOutlook") or "")[:240],
                    "intel": intel.profile(q),
                }
            )
        return out

    @agent.tool
    def scout_player(
        ctx: RunContext[Deps], name: str, team_slug: str | None = None
    ) -> dict[str, Any]:
        """The scouting file on one player, wherever he is: role and usage log, depth chart, age,
        schedule (bye, next four, playoff weeks), this week's game (spread, total, implied points,
        weather), research verdict, and recent news. Call this before judging any player."""
        from front_office.analysis.intel import Intel
        from front_office.analysis.upgrades import _proj
        from front_office.espn.snapshot import SLOT_LABELS, team_display_name
        from front_office.news.verdicts import as_seen_by_staff, latest_verdicts
        from front_office.proposals.roster import find_free_agent

        settings = get_settings()
        wanted = name.strip().lower()
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            acct = s.get(EspnAccount, t.account_id)
            cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
            snap = _latest_snapshot(s, t)
            payload = snap.payload
            season, period = int(payload["seasonId"]), int(payload["scoringPeriodId"])
            league_id = t.league_id
            ours = {
                x.espn_team_id
                for x in s.execute(select(Team).where(Team.league_id == t.league_id)).scalars()
            }
            intel = Intel.load(s, season, period)
        found: dict[str, Any] | None = None
        for tm in payload["teams"]:
            for e in tm["roster"]["entries"]:
                p = e["playerPoolEntry"]["player"]
                full = (p.get("fullName") or "").lower()
                if full == wanted or wanted in full:
                    found = {
                        "player": p,
                        "on_team": team_display_name(tm),
                        "ours": tm["id"] in ours,
                        "slot": SLOT_LABELS.get(e["lineupSlotId"], e["lineupSlotId"]),
                    }
                    break
            if found:
                break
        if found is None:
            reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
            fa = find_free_agent(reads, league_id, period, name)
            if fa is None:
                return {"error": f"{name} is not on a roster in this league or in the pool"}
            found = {
                "player": fa["player"],
                "on_team": None,
                "ours": False,
                "availability": fa.get("status"),
            }
        p = found["player"]
        pid = int(p["id"])
        with session_scope() as s:
            research = as_seen_by_staff(latest_verdicts(s, [pid]).get(pid), p.get("injuryStatus"))
            since = datetime.now(UTC) - timedelta(days=7)
            news = []
            for r in s.execute(
                select(NewsItem)
                .where(NewsItem.fetched_at >= since)
                .order_by(NewsItem.published_at.desc().nullslast())
            ).scalars():
                if pid in [int(x) for x in (r.player_ids or [])]:
                    v = (r.triage or {}).get("verdict") or {}
                    news.append(
                        {
                            "published": r.published_at.isoformat() if r.published_at else None,
                            "headline": r.headline,
                            "summary": v.get("summary"),
                            "severity": v.get("severity"),
                        }
                    )
                if len(news) >= 5:
                    break
        wk, ssn = _proj(p, season, period)
        own = p.get("ownership") or {}
        return {
            "name": p.get("fullName"),
            "position": POSITION_LABELS.get(p.get("defaultPositionId")),
            "nfl_team": PRO_TEAMS.get(p.get("proTeamId")),
            "on_team": found.get("on_team"),
            "ours": found.get("ours"),
            "slot": found.get("slot"),
            "availability": found.get("availability"),
            "espn_status": p.get("injuryStatus"),
            "proj_week": round(wk, 1) if wk is not None else None,
            "proj_season": round(ssn, 1) if ssn is not None else None,
            "pct_owned": own.get("percentOwned"),
            "adp": own.get("averageDraftPosition"),
            "espn_outlook": (p.get("seasonOutlook") or "")[:600],
            "research": research,
            "intel": intel.profile(p),
            "news": news,
        }

    @agent.tool
    def get_playbook(ctx: RunContext[Deps], team_slug: str | None = None) -> str:
        """The team's playbook plus any owner notes added in chat."""
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            notes = get_setting(s, f"playbook_notes:{t.slug}", [])
            text = (REPO_ROOT / "playbook" / f"{t.slug}.md").read_text()
        return (
            text
            + "\n\n## Owner notes from chat\n"
            + ("\n".join(f"- {n}" for n in notes) or "- none")
        )

    @agent.tool
    def add_owner_note(ctx: RunContext[Deps], note: str, team_slug: str | None = None) -> str:
        """Record a standing instruction from the owner (steering). Applies to future proposals."""
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            notes = list(get_setting(s, f"playbook_notes:{t.slug}", []))
            notes.append(f"{datetime.now(UTC):%Y-%m-%d}: {note.strip()}")
            set_setting(s, f"playbook_notes:{t.slug}", notes)
        return f"noted for {t.slug}"

    @agent.tool
    def list_open_cards(ctx: RunContext[Deps]) -> list[dict[str, Any]]:
        """Open proposals awaiting the owner's decision, with the team each belongs to."""
        with session_scope() as s:
            rows = (
                s.execute(
                    select(Proposal).where(Proposal.status == "open").order_by(Proposal.id.desc())
                )
                .scalars()
                .all()
            )
            slugs = {t.id: t.slug for t in s.execute(select(Team)).scalars()}
            return [
                {
                    "proposal_id": p.id,
                    "version": p.version,
                    "team": slugs.get(p.team_id),
                    "kind": p.kind,
                    "summary": (p.reasoning or "").split("\n")[0],
                    "expires_at": p.expires_at.isoformat(),
                    "gain": float(p.expected_gain or 0),
                    # A zero-slot card (D62) fills this week's slot, beside any Personnel card.
                    **({"fills_zero_slot": True} if p.origin == "zero_slot" else {}),
                }
                for p in rows
            ]

    @agent.tool
    def get_card(ctx: RunContext[Deps], proposal_id: int) -> dict[str, Any]:
        """One card's full state: status, version, team, the owner's decision with its time, and
        the execution record. The authoritative answer to "did it go through?" — never infer
        execution from the roster; an approved waiver claim changes the roster only at the
        league's waiver run."""
        from front_office.proposals.service import card_state

        with session_scope() as s:
            out = card_state(s, proposal_id)
        if out is None:
            return {"error": f"no card #{proposal_id}"}
        if out["kind"] == "waiver" and out["status"] == "approved":
            out["note"] = (
                "claim submitted; the roster changes only when the league's waiver run "
                "processes it — pending is not failed"
            )
        return out

    @agent.tool
    def decide_card(ctx: RunContext[Deps], proposal_id: int, decision: str) -> str:
        """Approve or reject an open card on the owner's behalf, exactly as the button would."""
        if decision not in ("approve", "reject"):
            return "decision must be approve or reject"
        with session_scope() as s:
            p = s.get(Proposal, proposal_id)
            if not p:
                return "no such card"
            if ctx.deps.sent_at and p.id not in ctx.deps.posted:
                # The owner's words were about what could be seen then (D61). In Discord a card
                # is seen once it is posted, by Discord's own clock, the one the message's time
                # is on. The hub lists cards from the database, posted or not, on the database's
                # clock: there a card is seen from its filing.
                if ctx.deps.hub:
                    seen = p.created_at
                else:
                    seen = discord_time(p.discord_message_id)
                    if seen is None:
                        return (
                            f"card #{p.id} has no Discord post on record (its post failed, is "
                            "still going, or was not recorded), so no Discord message can decide "
                            "it, and showing it in your reply does not change that. Post it again "
                            "with the same propose_lineup or propose_add_drop call (an unchanged "
                            "card is sent again as it is) and ask the owner to tap it or answer; "
                            "the owner can also decide it in the hub. Do not decide it on these "
                            "words."
                        )
                if seen > ctx.deps.sent_at:
                    return (
                        f"card #{p.id} was not posted before the owner's message "
                        f"({ctx.deps.sent_at.astimezone():%I:%M %p}); the owner has not seen it. "
                        "Show it and ask; do not decide it on those words."
                    )
            out = decide(
                s,
                proposal_id=proposal_id,
                version=p.version,
                decision=decision,
                user_id=ctx.deps.owner_id,
                owner_id=ctx.deps.owner_id,
                message_id=None,
            )
            return f"{out.status}: {out.message}"

    @agent.tool
    def set_execution_mode(ctx: RunContext[Deps], category: str, mode: str) -> str:
        """Go live or back to shadow for a category: lineup | add_drop | waiver."""
        if category not in ("lineup", "add_drop", "waiver") or mode not in ("shadow", "live"):
            return "category in lineup|add_drop|waiver, mode in shadow|live"
        with session_scope() as s:
            set_setting(s, f"execution_mode:{category}", mode)
        return f"{category} execution is now {mode}"

    @agent.tool
    def propose_lineup(ctx: RunContext[Deps], team_slug: str | None = None) -> dict[str, Any]:
        """Run the optimizer now and post a lineup card if a move is worth it."""
        from front_office.proposals.lineup import propose_lineup as run

        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            slug = t.slug
        out = in_fresh_thread(run, slug, scheduled=False, post=True)
        out.pop("detail", None)
        if out.get("proposal_id"):
            ctx.deps.posted.add(out["proposal_id"])
        return out

    @agent.tool
    def get_league_landscape(ctx: RunContext[Deps], team_slug: str | None = None) -> dict[str, Any]:
        """Every team's strength, this week's matchups and win odds, ESPN odds, rival needs."""
        from front_office.analysis.league import landscape, rival_needs

        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            snap = _latest_snapshot(s, t)
            ours = {
                x.espn_team_id
                for x in s.execute(select(Team).where(Team.league_id == t.league_id)).scalars()
            }
            out = landscape(snap.payload, ours)
            out["rival_needs"] = rival_needs(snap.payload, ours)
            return out

    @agent.tool
    def get_upgrade_opportunities(
        ctx: RunContext[Deps], team_slug: str | None = None
    ) -> dict[str, Any]:
        """Available players who beat our bench or a starter, with the drop and its cost."""
        from front_office.analysis.upgrades import scan

        settings = get_settings()
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            acct = s.get(EspnAccount, t.account_id)
            cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
            snap = _latest_snapshot(s, t)
            payload, league_id, espn_team_id = snap.payload, t.league_id, t.espn_team_id
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        return scan(reads, payload, league_id, espn_team_id)

    @agent.tool
    def propose_add_drop(
        ctx: RunContext[Deps],
        add_name: str | None,
        drop_name: str | None,
        reasons: list[str],
        confidence: int,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        """Post a one-decision add/drop card, or a drop alone (add_name null). Only after the
        owner asks for the move; the card goes to that team's channel."""
        from front_office.proposals.roster import propose_add_drop as run

        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            slug = t.slug
        out = in_fresh_thread(
            run,
            slug,
            add_name,
            drop_name,
            reasons[:3],
            staff_confidence=confidence,
            owner_named=True,
        )
        out.pop("card", None)
        if out.get("proposal_id"):
            ctx.deps.posted.add(out["proposal_id"])
        return out

    @agent.tool
    def ask_personnel(
        ctx: RunContext[Deps], question: str, team_slug: str | None = None
    ) -> dict[str, Any]:
        """Put a roster question (add, drop, claim, hold) to the Personnel Director on Fable."""
        from front_office.agents.opportunity import personnel_context
        from front_office.agents.personnel import decide_roster_move

        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            slug, team_id = t.slug, t.id
        context = in_fresh_thread(personnel_context, slug)
        context["owner_question"] = question
        decision, report_id = in_fresh_thread(decide_roster_move, team_id, context)
        return {**decision.model_dump(), "report_id": report_id, "model": ROLE_MODELS["personnel"]}

    @agent.tool
    def cross_check(ctx: RunContext[Deps], question: str, my_answer: str) -> dict[str, Any]:
        """Independent second opinion from a different model family on a consequential answer."""
        from front_office.agents.reviewer import cross_check as run

        return in_fresh_thread(run, question, my_answer)

    @agent.tool
    def evaluate_trade(
        ctx: RunContext[Deps],
        we_give: list[str],
        we_get: list[str],
        other_team: str | None = None,
        team_slug: str | None = None,
    ) -> dict[str, Any]:
        """Judge a trade offer: Personnel Director on Fable, then the Reviewer. Names as on ESPN."""
        from front_office.agents.trade import evaluate_trade as run

        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            slug = t.slug
        return in_fresh_thread(run, slug, we_give, we_get, other_team)

    @agent.tool
    def get_live_score(ctx: RunContext[Deps], team_slug: str | None = None) -> dict[str, Any]:
        """During games: live score, ESPN's projected finals, and every player's points."""
        from front_office.analysis.live import LIVE_VIEWS, live_matchup

        settings = get_settings()
        with session_scope() as s:
            t = _team(s, team_slug or ctx.deps.team_slug)
            acct = s.get(EspnAccount, t.account_id)
            cookies = espn_cookies(s, Vault(settings.secret_key), acct.name)
            league_id, espn_team_id = t.league_id, t.espn_team_id
        reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
        payload = reads.league(league_id, views=LIVE_VIEWS)
        return live_matchup(payload, espn_team_id) or {"error": "no matchup found for this week"}

    @agent.tool
    def get_status(ctx: RunContext[Deps]) -> dict[str, Any]:
        """Execution modes, kill switch, and unsettled executions."""
        from front_office.execution.commands import owner_command

        return {"status": owner_command("!status")}

    # Chat resends its whole history on every turn and on every tool round within a turn;
    # a breakpoint on the last message reprices all of it to 0.1x on the next request.
    settings = {**settings, "anthropic_cache_messages": True}
    return agent, settings, prompt_hash


_AGENT: tuple[Agent, Any, str] | None = None


def gm_agent() -> tuple[Agent, Any, str]:
    global _AGENT
    if _AGENT is None:
        _AGENT = build_gm_agent()
    return _AGENT


def chat(
    key: str,
    team_slug: str | None,
    text: str,
    owner_id: int,
    images: list[str] | None = None,
    *,
    cancel=None,
    on_wait=None,
    on_acquired=None,
    wait_seconds: float = LOCK_WAIT_SECONDS,
    sent_at: datetime | None = None,
    hub: bool = False,
) -> str:
    """One GM turn. `cancel` (a pydantic_ai.CancellationToken) lets the bot enforce its deadline.

    Turns on one conversation run one at a time, whichever surface they come from (Discord or
    the owner's hub): the stored history is read before the model runs and rewritten after, so
    two overlapping turns would drop one of them. A turn that has to wait for the one before it
    says so (`on_wait`) and says when it begins (`on_acquired`), so its caller can start the turn's
    deadline then and not while it queues.
    """
    with conversation_turn(
        key, cancel=cancel, wait_seconds=wait_seconds, on_wait=on_wait, on_acquired=on_acquired
    ):
        return _run_turn(
            key, team_slug, text, owner_id, images, cancel=cancel, sent_at=sent_at, hub=hub
        )


def _run_turn(
    key: str,
    team_slug: str | None,
    text: str,
    owner_id: int,
    images: list[str] | None,
    *,
    cancel,
    sent_at: datetime | None = None,
    hub: bool = False,
) -> str:
    agent, settings, prompt_hash = gm_agent()
    with session_scope() as s:
        conv = s.get(Conversation, key)
        # Stripped on load too: rows stored under Opus 5 still carry its thinking.
        history = (
            _strip_thinking(_trim_history(ModelMessagesTypeAdapter.validate_python(conv.messages)))
            if conv and conv.messages
            else []
        )
        team_id = None
        if team_slug:
            t = s.execute(select(Team).where(Team.slug == team_slug)).scalar_one_or_none()
            team_id = t.id if t else None
    deps = Deps(
        owner_id=owner_id, team_slug=team_slug, conversation_key=key, sent_at=sent_at, hub=hub
    )
    lead = _situation(deps) + "\n\n" + (text or "(image attached)")
    prompt: Any = lead
    if images:
        from pydantic_ai import ImageUrl

        prompt = [lead] + [ImageUrl(url=u) for u in images[:4]]

    def run_once(h: list):
        return agent.run_sync(
            prompt, deps=deps, message_history=h, model_settings=settings, cancellation_token=cancel
        )

    from front_office.agents.provider_health import note_failure, note_ok

    provider, gm_model = ROLE_MODELS["gm"].split(":", 1)
    started = datetime.now(UTC)
    try:
        result = _run_with_recovery(run_once, history)
    except ModelHTTPError as e:
        # A dead key or empty balance reaches #ops, not just this chat. The error names its
        # model, so an OpenAI failure from a tool the GM ran is not taken for Anthropic's.
        note_failure(e, provider)
        raise
    note_ok(provider, model=gm_model, started=started)
    if not (result.output or "").strip():
        # Whitespace counts as text to pydantic-ai, so no retry happened; Discord rejects a
        # blank message, and a stored whitespace block makes the next turn a 400. Fail loudly
        # and keep this turn out of history.
        raise UnexpectedModelBehavior("the model returned a blank reply")
    from front_office.agents.base import run_usage
    from front_office.db.models import AgentReport, ModelCall

    model_name, tokens, cost = run_usage(result, ROLE_MODELS["gm"].split(":", 1)[1])
    itok, otok = tokens["input_tokens"], tokens["output_tokens"]
    cread, cwrite = tokens["cache_read"], tokens["cache_write"]
    messages = _strip_thinking(_strip_situation(_strip_media(_trim_history(result.all_messages()))))
    with session_scope() as s:
        conv = s.get(Conversation, key) or Conversation(key=key, team_slug=team_slug, messages=[])
        conv.messages = json.loads(ModelMessagesTypeAdapter.dump_json(messages))
        conv.team_slug = team_slug
        s.add(conv)
        report = AgentReport(
            team_id=team_id,
            role="gm",
            stage="chat",
            provider="anthropic",
            model=model_name,
            prompt_hash=prompt_hash,
            input_ref={"conversation": key},
            output={"reply": result.output[:4000]},
            usage=tokens,
            cost_usd=cost,
        )
        s.add(report)
        s.flush()
        s.add(
            ModelCall(
                report_id=report.id,
                provider="anthropic",
                model=model_name,
                input_tokens=itok,
                output_tokens=otok,
                cache_read_tokens=cread,
                cache_write_tokens=cwrite,
                cost_usd=cost,
            )
        )
    return result.output
