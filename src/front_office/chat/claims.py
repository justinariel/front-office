"""Claim a Discord message id before answering it. Two overlapping workers answer once."""

from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from front_office.db.models import HandledMessage
from front_office.db.session import session_scope
from front_office.settings import get_settings


def claim_message(message_id: int) -> bool:
    try:
        with session_scope() as session:
            session.add(HandledMessage(message_id=message_id, claimed_by=get_settings().worker_id))
            session.flush()
        return True
    except IntegrityError:
        return False


# A worker that has not beaten its heartbeat for this long is gone (it beats every 30 seconds).
DEAD_AFTER_SECONDS = 90


def take_over_message(message_id: int) -> bool:
    """Claim a message a dead worker claimed and never answered (D61). The claim moves to this
    worker only if the one holding it is gone: an earlier process in this same container (one
    worker per container, so another process there is a dead one), or a worker whose heartbeat
    stopped. A live worker still answering it, as in a deploy's overlap, keeps it."""
    me = get_settings().worker_id
    host = me.rsplit("-", 1)[0]
    with session_scope() as session:
        row = session.execute(
            text(
                "insert into handled_messages (message_id, claimed_by) values (:id, :me) "
                "on conflict (message_id) do update set claimed_by = :me, claimed_at = now() "
                "where handled_messages.claimed_by <> :me and ("
                "  handled_messages.claimed_by ~ :same_host "
                "  or not exists (select 1 from heartbeats h "
                "    where h.worker_id = handled_messages.claimed_by "
                "    and h.last_beat_at > now() - make_interval(secs => :dead))) "
                "returning message_id"
            ),
            {
                "id": message_id,
                "me": me,
                "same_host": f"^{re.escape(host)}-[0-9]+(\\.[0-9a-f]+)?$",
                "dead": DEAD_AFTER_SECONDS,
            },
        ).first()
    return row is not None
