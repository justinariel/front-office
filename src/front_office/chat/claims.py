"""Claim a Discord message id before answering it. Two overlapping workers answer once."""

from __future__ import annotations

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
