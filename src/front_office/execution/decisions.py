"""Button handling: bind the tap to one authorization, then update the card."""

from __future__ import annotations

import logging

from front_office.chat.cards import update_card
from front_office.db.models import Proposal, Team
from front_office.db.session import session_scope
from front_office.proposals.service import DecisionOutcome, decide
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def handle_decision(
    action: str, proposal_id: int, version: int, user_id: int, message_id: int | None
) -> DecisionOutcome:
    settings = get_settings()
    with session_scope() as session:
        outcome = decide(
            session,
            proposal_id=proposal_id,
            version=version,
            decision=action,
            user_id=user_id,
            owner_id=settings.discord_owner_id or -1,
            message_id=message_id,
        )
        if outcome.status in ("approved", "rejected"):
            proposal = session.get(Proposal, proposal_id)
            team = session.get(Team, proposal.team_id)
            first_line = (proposal.reasoning or "").split("\n")[0]
            status = (
                "Approved. Executing now."
                if outcome.status == "approved"
                else "Rejected. Nothing sent."
            )
            if team.discord_channel_id and proposal.discord_message_id:
                update_card(
                    team.discord_channel_id, proposal.discord_message_id, f"{first_line}\n{status}"
                )
    log.info(
        "decision %s on proposal %s v%s by %s -> %s",
        action,
        proposal_id,
        version,
        user_id,
        outcome.status,
    )
    return outcome
