"""M0 gate spike: replay one captured lineup change and its reversal with readback after each."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from front_office.db.models import EspnAccount, Team
from front_office.db.session import session_scope
from front_office.espn.reads import EspnReadClient
from front_office.espn.store import store_snapshot
from front_office.espn.writes import (
    BENCH_SLOT,
    EspnWriteClient,
    LineupMove,
    lineup_request_body,
    sanitized,
)
from front_office.secrets_store import Vault, espn_cookies
from front_office.settings import get_settings


def roster_slots(payload: dict[str, Any], espn_team_id: int) -> dict[int, int]:
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    return {e["playerId"]: e["lineupSlotId"] for e in team["roster"]["entries"]}


def player_names(payload: dict[str, Any], espn_team_id: int) -> dict[int, str]:
    team = next(t for t in payload["teams"] if t["id"] == espn_team_id)
    return {
        e["playerId"]: e["playerPoolEntry"]["player"]["fullName"] for e in team["roster"]["entries"]
    }


def lineup_roundtrip(
    slug: str, player_a: int, player_b: int, slot: int, live: bool, spacing_seconds: int = 10
) -> dict[str, Any]:
    """Move A (starter at `slot`) to bench and B (bench) into `slot`, read back, then reverse."""
    settings = get_settings()
    vault = Vault(settings.secret_key)
    report: dict[str, Any] = {
        "slug": slug,
        "live": live,
        "steps": [],
        "started": datetime.now(UTC).isoformat(),
    }

    with session_scope() as session:
        team = session.execute(select(Team).where(Team.slug == slug)).scalar_one()
        account = session.get(EspnAccount, team.account_id)
        cookies = espn_cookies(session, vault, account.name)
        league_id, espn_team_id, team_db_id = team.league_id, team.espn_team_id, team.id

    reads = EspnReadClient(settings.espn_reads_base, settings.season, cookies)
    writes = EspnWriteClient(settings.season, cookies)

    def snapshot(label: str) -> dict[int, int]:
        payload = reads.league(league_id)
        with session_scope() as session:
            t = session.get(Team, team_db_id)
            snap, _ = store_snapshot(session, t, payload)
            snap_id = snap.id
        slots = roster_slots(payload, espn_team_id)
        names = player_names(payload, espn_team_id)
        report["steps"].append(
            {
                "step": label,
                "snapshot_id": snap_id,
                "a": {"id": player_a, "name": names.get(player_a), "slot": slots.get(player_a)},
                "b": {"id": player_b, "name": names.get(player_b), "slot": slots.get(player_b)},
                "scoring_period": payload.get("scoringPeriodId"),
            }
        )
        report["scoring_period"] = payload.get("scoringPeriodId")
        return slots

    before = snapshot("before")
    if before.get(player_a) != slot or before.get(player_b) != BENCH_SLOT:
        report["outcome"] = "precondition_failed"
        report["detail"] = (
            f"expected A at slot {slot} and B on bench; got {before.get(player_a)} / {before.get(player_b)}"
        )
        return report

    forward = [LineupMove(player_a, slot, BENCH_SLOT), LineupMove(player_b, BENCH_SLOT, slot)]
    reverse = [LineupMove(player_a, BENCH_SLOT, slot), LineupMove(player_b, slot, BENCH_SLOT)]
    report["request_forward"] = sanitized(
        lineup_request_body(espn_team_id, report["scoring_period"], "{SWID}", forward)
    )
    report["request_reverse"] = sanitized(
        lineup_request_body(espn_team_id, report["scoring_period"], "{SWID}", reverse)
    )
    if not live:
        report["outcome"] = "dry_run"
        return report

    r1 = writes.lineup(league_id, espn_team_id, report["scoring_period"], forward)
    report["steps"].append(
        {
            "step": "write_forward",
            "status": r1.status_code,
            "executed": r1.executed,
            "transaction_id": r1.transaction_id,
            "body": r1.body,
        }
    )
    after1 = snapshot("readback_forward")
    ok1 = after1.get(player_a) == BENCH_SLOT and after1.get(player_b) == slot
    report["steps"][-1]["verified"] = ok1
    if not (r1.executed and ok1):
        report["outcome"] = "forward_failed"
        return report

    time.sleep(spacing_seconds)
    r2 = writes.lineup(league_id, espn_team_id, report["scoring_period"], reverse)
    report["steps"].append(
        {
            "step": "write_reverse",
            "status": r2.status_code,
            "executed": r2.executed,
            "transaction_id": r2.transaction_id,
            "body": r2.body,
        }
    )
    after2 = snapshot("readback_reverse")
    ok2 = after2.get(player_a) == slot and after2.get(player_b) == BENCH_SLOT
    report["steps"][-1]["verified"] = ok2
    report["outcome"] = "roundtrip_verified" if (r2.executed and ok2) else "reverse_failed"
    return report


def save_report(report: dict[str, Any]) -> Path:
    out = Path("captures") / f"spike-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str))
    return out
