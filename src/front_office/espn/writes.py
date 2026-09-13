"""ESPN write client, built from the captured web-client request (docs/CAPTURE.md).

Shape confirmed 2026-09-12 on a lineup swap: one POST to the writes host with every slot move as
an item in a single ROSTER transaction; the response echoes the transaction with status EXECUTED.
Only the executor calls this. Agents never do.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

from front_office.redaction import redact

log = logging.getLogger(__name__)

WRITES_BASE = "https://lm-api-writes.fantasy.espn.com/apis/v3/games/ffl"
BENCH_SLOT = 20
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:155.0) Gecko/20100101 Firefox/155.0"
HEADERS = {
    "accept": "application/json",
    "content-type": "application/json",
    "origin": "https://fantasy.espn.com",
    "referer": "https://fantasy.espn.com/",
    "x-fantasy-platform": "espn-fantasy-web",
    "x-fantasy-source": "kona",
    "user-agent": USER_AGENT,
}


class EspnWriteError(RuntimeError):
    pass


@dataclass(frozen=True)
class LineupMove:
    player_id: int
    from_slot: int
    to_slot: int

    def item(self) -> dict[str, Any]:
        return {
            "playerId": self.player_id,
            "type": "LINEUP",
            "fromLineupSlotId": self.from_slot,
            "toLineupSlotId": self.to_slot,
        }


@dataclass
class WriteResult:
    status_code: int
    body: Any
    executed: bool
    transaction_id: str | None
    pending: bool = False


def lineup_request_body(
    team_id: int, scoring_period: int, member_id: str, moves: list[LineupMove]
) -> dict[str, Any]:
    return {
        "isLeagueManager": False,
        "teamId": team_id,
        "type": "ROSTER",
        "memberId": member_id,
        "scoringPeriodId": scoring_period,
        "executionType": "EXECUTE",
        "items": [m.item() for m in moves],
    }


def sanitized(body: dict[str, Any]) -> dict[str, Any]:
    out = dict(body)
    if "memberId" in out:
        out["memberId"] = "{SWID}"
    return out


def add_drop_request_body(
    team_id: int, scoring_period: int, member_id: str, add_id: int | None, drop_id: int | None
) -> dict[str, Any]:
    """FREEAGENT transaction as captured 2026-09-13: ADD and DROP items in one request."""
    items: list[dict[str, Any]] = []
    if add_id is not None:
        items.append({"playerId": add_id, "type": "ADD", "toTeamId": team_id})
    if drop_id is not None:
        items.append({"playerId": drop_id, "type": "DROP", "fromTeamId": team_id})
    return {
        "isLeagueManager": False,
        "teamId": team_id,
        "type": "FREEAGENT",
        "memberId": member_id,
        "scoringPeriodId": scoring_period,
        "executionType": "EXECUTE",
        "items": items,
    }


def waiver_request_body(
    team_id: int,
    scoring_period: int,
    member_id: str,
    add_id: int,
    drop_id: int | None,
    bid: int | None,
) -> dict[str, Any]:
    """WAIVER transaction as captured 2026-09-13 (priority league: bidAmount null)."""
    body = add_drop_request_body(team_id, scoring_period, member_id, add_id, drop_id)
    body["type"] = "WAIVER"
    body["bidAmount"] = bid
    return body


def refusal_messages(body: Any) -> list[str]:
    """ESPN refuses with a details list: [{message, type, resolution}]."""
    if isinstance(body, dict) and isinstance(body.get("details"), list):
        return [str(d.get("message") or d.get("type")) for d in body["details"]]
    if isinstance(body, dict) and body.get("messages"):
        return [str(m) for m in body["messages"]]
    return []


class EspnWriteClient:
    def __init__(
        self,
        season: int,
        cookies: dict[str, str],
        http: httpx.Client | None = None,
        base_url: str = WRITES_BASE,
        timeout: float = 20.0,
    ):
        self.season = season
        self.base_url = base_url.rstrip("/")
        self.http = http or httpx.Client(timeout=timeout)
        self.http.cookies.update(cookies)
        self.member_id = cookies["SWID"]

    def transactions_url(self, league_id: int) -> str:
        return f"{self.base_url}/seasons/{self.season}/segments/0/leagues/{league_id}/transactions/"

    def lineup(
        self, league_id: int, team_id: int, scoring_period: int, moves: list[LineupMove]
    ) -> WriteResult:
        body = lineup_request_body(team_id, scoring_period, self.member_id, moves)
        return self._send(league_id, body)

    def add_drop(
        self,
        league_id: int,
        team_id: int,
        scoring_period: int,
        add_id: int | None,
        drop_id: int | None,
    ) -> WriteResult:
        body = add_drop_request_body(team_id, scoring_period, self.member_id, add_id, drop_id)
        return self._send(league_id, body)

    def waiver_claim(
        self,
        league_id: int,
        team_id: int,
        scoring_period: int,
        add_id: int,
        drop_id: int | None,
        bid: int | None = None,
    ) -> WriteResult:
        body = waiver_request_body(team_id, scoring_period, self.member_id, add_id, drop_id, bid)
        return self._send(league_id, body)

    def _send(self, league_id: int, body: dict[str, Any]) -> WriteResult:
        r = self.http.post(self.transactions_url(league_id), json=body, headers=HEADERS)
        try:
            data = r.json()
        except ValueError:
            data = r.text
        log.info("lineup write -> %s %s", r.status_code, redact(str(data))[:300])
        if r.status_code >= 500:
            raise EspnWriteError(f"ESPN writes host returned {r.status_code}")
        status = data.get("status") if isinstance(data, dict) else None
        return WriteResult(
            status_code=r.status_code,
            body=sanitized(data) if isinstance(data, dict) else data,
            executed=r.status_code == 200 and status == "EXECUTED",
            transaction_id=data.get("id") if isinstance(data, dict) else None,
            pending=r.status_code == 200 and status == "PENDING",
        )
