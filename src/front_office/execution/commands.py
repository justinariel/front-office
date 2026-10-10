"""Owner text commands from Discord. Only the owner's user id reaches this."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from front_office.chat.conversation import ConversationBusy, conversation_turn
from front_office.db.models import Conversation, Execution, Heartbeat, Proposal, Team
from front_office.db.session import all_settings, session_scope, set_setting
from front_office.jobs.queue import NORMAL, enqueue

CATEGORIES = ("lineup", "add_drop", "waiver")
# !reset waits this long for a turn that is finishing, then declines (it never waits out a turn).
RESET_WAIT_SECONDS = 5

HELP = "Commands: !status, !kill on|off, !mode <category> <shadow|live>, !propose, !reset"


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
            return (
                f"kill switch {'ON' if s.get('kill_switch') else 'off'} · {modes} · "
                f"heartbeat {age}s ago · open cards {len(open_props)} · "
                f"unsettled executions {len(unsettled)}"
            )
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
