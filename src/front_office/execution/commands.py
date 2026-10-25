"""Owner text commands from Discord. Only the owner's user id reaches this."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from front_office.chat.conversation import ConversationBusy, conversation_turn
from front_office.db.models import (
    AgentReport,
    Conversation,
    Execution,
    Heartbeat,
    HubRequest,
    Job,
    Proposal,
    Team,
)
from front_office.db.session import all_settings, session_scope, set_setting
from front_office.jobs.queue import FAST_KINDS, NORMAL, enqueue
from front_office.settings import get_settings

CATEGORIES = ("lineup", "add_drop", "waiver")
# !reset waits this long for a turn that is finishing, then declines (it never waits out a turn).
RESET_WAIT_SECONDS = 5

HELP = (
    "Commands: !status, !health, !kill on|off, !mode <category> <shadow|live>, !propose, !reset, "
    "!reconcile <execution>, !settle <execution> applied|not_applied"
)


def _reset(channel_id: int | None) -> str:
    """Clear a chat's memory, but never under a running turn: it rewrites the stored history when
    it finishes, which would put back everything cleared. So it takes the chat's lock, as a turn
    does (from Discord or the hub), and says so if a turn still holds it a few seconds later."""
    if channel_id is None:
        return "reset works only from a Discord channel"
    key = str(channel_id)
    try:
        with conversation_turn(key, wait_seconds=RESET_WAIT_SECONDS):
            with session_scope() as session:
                conv = session.get(Conversation, key)
                if conv is None:
                    return "no chat memory stored for this channel"
                session.delete(conv)
                return "chat memory for this channel cleared; the GM starts fresh"
    except ConversationBusy:
        return (
            "The GM is in the middle of an answer in this channel, and it would write its "
            "memory back over a reset. Try !reset again once it has posted."
        )


def owner_command(text: str, channel_id: int | None = None) -> str:
    parts = text.strip().lstrip("!").split()
    if not parts:
        return HELP
    cmd, args = parts[0].lower(), parts[1:]
    if cmd == "reset":
        return _reset(channel_id)
    with session_scope() as session:
        if cmd == "status":
            s = all_settings(session)
            hb = (
                session.execute(select(Heartbeat).order_by(Heartbeat.last_beat_at.desc()))
                .scalars()
                .first()
            )
            modes = ", ".join(f"{c}={s.get(f'execution_mode:{c}', 'shadow')}" for c in CATEGORIES)
            open_props = (
                session.execute(select(Proposal).where(Proposal.status == "open")).scalars().all()
            )
            unsettled = (
                session.execute(
                    select(Execution).where(
                        Execution.state.in_(("intent_persisted", "sent", "uncertain"))
                    )
                )
                .scalars()
                .all()
            )
            age = int((datetime.now(UTC) - hb.last_beat_at).total_seconds()) if hb else None
            named = ", ".join(f"#{e.id} {e.state}" for e in unsettled[:5])
            return (
                f"kill switch {'ON' if s.get('kill_switch') else 'off'} · {modes} · "
                f"heartbeat {age}s ago · open cards {len(open_props)} · "
                f"unsettled executions {len(unsettled)}" + (f" ({named})" if named else "")
            )
        if cmd == "reconcile" and len(args) == 1 and args[0].lstrip("#").isdigit():
            from front_office.execution.executor import queue_reconcile

            execution_id = int(args[0].lstrip("#"))
            if session.get(Execution, execution_id) is None:
                return f"no execution {execution_id}"
            queue_reconcile(session, execution_id, "owner")
            return f"checking execution {execution_id} against ESPN now"
        if (
            cmd == "settle"
            and len(args) == 2
            and args[0].lstrip("#").isdigit()
            and args[1] in ("applied", "not_applied")
        ):
            from front_office.execution.executor import settle_by_hand

            session.commit()  # its own transaction, with the execution's row lock
            return settle_by_hand(int(args[0].lstrip("#")), args[1] == "applied")
        if cmd == "health":
            return health(session)
        if cmd == "kill" and args and args[0] in ("on", "off"):
            set_setting(session, "kill_switch", args[0] == "on")
            return f"kill switch {args[0]}"
        if (
            cmd == "mode"
            and len(args) == 2
            and args[0] in CATEGORIES
            and args[1] in ("shadow", "live")
        ):
            set_setting(session, f"execution_mode:{args[0]}", args[1])
            return f"{args[0]} execution is now {args[1]}"
        if cmd == "propose":
            slugs = [
                t.slug
                for t in session.execute(
                    select(Team).where(Team.validated_at.is_not(None))
                ).scalars()
            ]
            for slug in slugs:
                enqueue(
                    session,
                    "lineup_proposal",
                    {"slug": slug, "scheduled": True},
                    idempotency_key=f"lineup_proposal:{slug}:manual-{int(datetime.now(UTC).timestamp())}",
                    priority=NORMAL,
                )
            return f"lineup check queued for {', '.join(slugs)}"
    return HELP


def _ago(then: datetime | None, now: datetime) -> str:
    if then is None:
        return "never"
    secs = int((now - then).total_seconds())
    if secs < 120:
        return f"{secs}s ago"
    if secs < 7200:
        return f"{secs // 60}m ago"
    if secs < 172800:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


def _short(text: str | None, n: int = 90) -> str:
    line = text.strip().splitlines()[0] if text and text.strip() else "no error recorded"
    return line if len(line) <= n else line[: n - 1] + "…"


def health(session) -> str:
    """What is working, what is failing and why, in one message (D57): the provider's own words
    for a dead key, what each job lane is doing, and what failed for good today."""
    from front_office.agents.provider_health import NAMES, PER_MODEL, WHAT

    now = datetime.now(UTC)
    tz = ZoneInfo(get_settings().timezone)
    s = all_settings(session)
    beat = session.execute(select(func.max(Heartbeat.last_beat_at))).scalar()
    gateway = s.get("discord:gateway_ok_at")
    lines = [
        f"Worker: heartbeat {_ago(beat, now)} · Discord gateway "
        f"{_ago(datetime.fromisoformat(gateway), now) if gateway else 'not recorded'}"
    ]
    for provider in ("anthropic", "openai"):
        last_ok = session.execute(
            select(func.max(AgentReport.created_at)).where(AgentReport.provider == provider)
        ).scalar()
        fault = s.get(f"provider_fault:{provider}")
        if fault:
            since = datetime.fromisoformat(fault["since"]).astimezone(tz)
            model = fault.get("model") if fault.get("kind") in PER_MODEL else None
            down = f"{model} unavailable" if model else "DOWN"
            lines.append(
                f"{NAMES[provider]}: {down} since {since:%b %d %-I:%M %p}. It "
                f"{WHAT.get(fault['kind'], 'refuses us')} ({fault['status']}: "
                f"{_short(fault['message'], 120)}). Last answer {_ago(last_ok, now)}."
            )
        else:
            lines.append(f"{NAMES[provider]}: ok · last answer {_ago(last_ok, now)}")
    running = session.execute(select(Job).where(Job.status == "running")).scalars().all()
    lanes = [
        f"{j.kind} ({'kickoff lane' if j.kind in FAST_KINDS else 'general'}, queued "
        f"{_ago(j.created_at, now)})"
        for j in running
    ]
    lines.append("Running: " + (", ".join(lanes) if lanes else "nothing"))
    queued = session.execute(
        select(Job.kind, func.count()).where(Job.status == "queued").group_by(Job.kind)
    ).all()
    if queued:
        lines.append("Queued: " + ", ".join(f"{k} x{n}" for k, n in queued))
    failed = session.execute(
        select(Job.kind, func.count(), func.max(Job.finished_at))
        .where(Job.status == "failed", Job.finished_at > now - timedelta(hours=24))
        .group_by(Job.kind)
        .order_by(func.count().desc())
    ).all()
    if failed:
        parts = []
        for kind, n, _ in failed[:4]:
            err = session.execute(
                select(Job.last_error)
                .where(Job.kind == kind, Job.status == "failed")
                .order_by(Job.finished_at.desc())
                .limit(1)
            ).scalar()
            parts.append(f"{kind} x{n} ({_short(err)})")
        total = sum(n for _, n, _ in failed)
        lines.append(f"Failed for good, last 24h: {total}. " + "; ".join(parts))
    else:
        lines.append("Failed for good, last 24h: none")
    hub_working = session.execute(
        select(func.count()).select_from(HubRequest).where(HubRequest.status == "working")
    ).scalar()
    hub_failed = session.execute(
        select(func.count())
        .select_from(HubRequest)
        .where(HubRequest.status == "failed", HubRequest.created_at > now - timedelta(hours=24))
    ).scalar()
    lines.append(f"Hub: {hub_working} working · {hub_failed} failed in 24h")
    return "\n".join(f"• {line}" for line in lines)[:1900]
