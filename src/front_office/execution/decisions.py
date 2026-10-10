"""Button handling: bind the tap to one authorization, then update the card."""

from __future__ import annotations

import logging

from front_office.chat.cards import update_card
from front_office.db.models import Proposal, Team
from front_office.db.session import session_scope
from front_office.proposals.service import DecisionOutcome, decide
from front_office.settings import get_settings

log = logging.getLogger(__name__)

CARD_NOT_UPDATED = " The Discord card could not be updated and may still show its buttons."


def handle_decision(
    action: str, proposal_id: int, version: int, user_id: int, message_id: int | None
) -> DecisionOutcome:
    """Decide, commit, and only then show it on the card (a tap and a hub request both come here).

    The card follows the decision, never the other way round: an edit that fails, or that lands
    and then times out, must not undo a decision or leave a card claiming one that was not
    recorded, and a Discord outage must not stop the owner deciding from his hub (D56).
    """
    settings = get_settings()
    card: tuple[int, int, str] | None = None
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
                card = (
                    team.discord_channel_id,
                    proposal.discord_message_id,
                    f"{first_line}\n{status}",
                )
    # Committed. The edit below holds no transaction and no row lock.
    if card is not None:
        outcome.card_updated = _edit_card(proposal_id, outcome.status, *card)
        if not outcome.card_updated:
            outcome.message += CARD_NOT_UPDATED
    log.info(
        "decision %s on proposal %s v%s by %s -> %s (card updated: %s)",
        action,
        proposal_id,
        version,
        user_id,
        outcome.status,
        outcome.card_updated,
    )
    return outcome


def _edit_card(
    proposal_id: int, decided: str, channel_id: int, message_id: int, content: str
) -> bool:
    """Show the decision on the card. Best effort: False, and a log line, when it did not work."""
    try:
        with session_scope() as session:
            current = session.get(Proposal, proposal_id).status
        if current != decided:
            # The executor got there first (blocked, shadow, executed...) and has already put its
            # newer status on the card; "Approved. Executing now." landing after it would hide it.
            return True
        if update_card(channel_id, message_id, content):
            return True
        log.warning("the card for proposal %s was not edited (refused or not set up)", proposal_id)
    except Exception as e:  # noqa: BLE001
        log.warning("editing the card for proposal %s failed: %s", proposal_id, type(e).__name__)
    return False
