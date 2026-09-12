"""Job handlers. Each runs in a worker thread with its own database session."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select

from front_office.db.models import EspnAccount, Team
from front_office.db.session import session_scope
from front_office.espn.reads import CookieError, EspnReadClient
from front_office.espn.snapshot import summarize
from front_office.espn.store import mark_account, store_snapshot
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings

log = logging.getLogger(__name__)


def _client_for(session, account: EspnAccount) -> EspnReadClient:
    settings = get_settings()
    vault = Vault(settings.secret_key)
    return EspnReadClient(
        settings.espn_reads_base, settings.season, espn_cookies(session, vault, account.name)
    )


def league_sync(payload: dict[str, Any]) -> dict[str, Any]:
    slug = payload["slug"]
    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        client = _client_for(session, account)
        try:
            data = client.league(team.league_id)
        except CookieError as e:
            mark_account(session, account, ok=False, error=str(e))
            raise
        mark_account(session, account, ok=True)
        snap, inserted = store_snapshot(session, team, data)
        summary = summarize(data, team.team_name)
        return {
            "snapshot_id": snap.id,
            "inserted": inserted,
            "scoring_period": snap.scoring_period,
            "settings_hash": snap.settings_hash,
            "my_team": (summary.get("my_team") or {}).get("name"),
        }


def cookie_health(payload: dict[str, Any]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    with session_scope() as session:
        for account in session.execute(select(EspnAccount)).scalars():
            team = session.execute(
                select(Team).where(Team.account_id == account.id).order_by(Team.id).limit(1)
            ).scalar_one_or_none()
            if not team:
                results[account.name] = "no teams configured"
                continue
            try:
                _client_for(session, account).probe(team.league_id)
                mark_account(session, account, ok=True)
                results[account.name] = "ok"
            except Exception as e:  # noqa: BLE001 - recorded, not swallowed
                mark_account(session, account, ok=False, error=str(e))
                results[account.name] = f"error: {type(e).__name__}"
    return results


HANDLERS = {
    "league_sync": league_sync,
    "cookie_health": cookie_health,
}
