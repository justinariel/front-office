import copy
import itertools
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from front_office.db.models import (
    DecisionRecord,
    EspnAccount,
    LeagueSnapshot,
    Outcome,
    Proposal,
    Team,
)
from front_office.projections.ingest import BENCH, roster_players
from front_office.reports.review import (
    actual_points,
    grade_week,
    hindsight_optimal,
    lineup_points,
)

FIXTURE = json.loads(
    (Path(__file__).parent.parent / "recorded_espn" / "league_minimal.json").read_text()
)


def _with_actuals(payload, points):
    p = copy.deepcopy(payload)
    team = next(t for t in p["teams"] if t["id"] == 1)
    for e in team["roster"]["entries"]:
        pid = e["playerId"]
        e["playerPoolEntry"]["player"].setdefault("stats", []).append(
            {
                "statSourceId": 0,
                "statSplitTypeId": 1,
                "scoringPeriodId": 2,
                "seasonId": 2026,
                "appliedTotal": points.get(pid, 0.0),
            }
        )
    return p


def test_actual_started_and_hindsight():
    payload = _with_actuals(FIXTURE, {1001: 20.0, 1002: 5.0, 1003: 15.0})
    actual = actual_points(payload, 1, 2)
    assert actual == {1001: 20.0, 1002: 5.0, 1003: 15.0}
    players = roster_players(payload, 1)
    assert lineup_points(players, actual) == 25.0  # QB1 + RB2 started; Bench Three sat
    best = hindsight_optimal(
        players, actual, FIXTURE["settings"]["rosterSettings"]["lineupSlotCounts"]
    )
    assert best == 40.0, "hindsight puts the 15-point bench player in the flex"


# ---- grading decision records ----------------------------------------------------------------

QB, RB1, RB2, WR1, WR2, SUB = 1, 2, 3, 4, 5, 6
ACTUAL = {QB: 20.0, RB1: 10.0, RB2: 8.0, WR1: 12.0, WR2: 9.0, SUB: 15.0}
# Current lineup: SUB on the bench. slot ids: 0 QB, 2 RB, 4 WR.
UNCHANGED = {QB: 0, RB1: 2, RB2: 2, WR1: 4, WR2: 4, SUB: BENCH}
_KEYS = itertools.count()


@pytest.fixture
def graded_team(db):
    acct = EspnAccount(name="g", secret_ref="espn:g")
    db.add(acct)
    db.flush()
    team = Team(
        slug="g",
        league_id=1,
        espn_team_id=1,
        team_name="G",
        account_id=acct.id,
        validated_at=datetime.now(UTC),
    )
    db.add(team)
    db.flush()
    snap = LeagueSnapshot(
        team_id=team.id,
        season=2026,
        scoring_period=3,
        payload={},
        content_hash="c",
        settings_hash="s",
    )
    db.add(snap)
    db.flush()
    return team, snap


def _record(
    db,
    team,
    snap,
    *,
    status="open",
    items=None,
    staff=None,
    optimizer=None,
    period=3,
    supersedes=None,
    proposal=None,
    **extra,
):
    prop = proposal or Proposal(
        proposal_key=f"k{next(_KEYS)}",
        team_id=team.id,
        kind="lineup",
        scoring_period=period,
        version=1,
        status=status,
        items=items or [],
        reasoning="**Decision: x**",
        expected_gain=1.0,
        sources=[],
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        terms_hash="h",
        supersedes_id=supersedes.proposal_id if supersedes else None,
    )
    db.add(prop)
    db.flush()
    rec = DecisionRecord(
        team_id=team.id,
        proposal_id=prop.id,
        snapshot_id=snap.id,
        staff_choice=staff,
        unchanged_choice={"lineup": {str(k): v for k, v in UNCHANGED.items()}},
        optimizer_choice=optimizer or {},
        expected_points=extra.get("expected", {"staff": 60.0, "unchanged": 58.0}),
    )
    db.add(rec)
    db.flush()
    return rec


def test_grading_counts_both_rbs_and_both_wrs(db, graded_team):
    team, snap = graded_team
    # The card starts SUB over WR2. Keyed by slot label this lineup lost a RB and a WR.
    staff = {str(p): lbl for p, lbl in [(QB, "QB"), (RB1, "RB"), (RB2, "RB"), (WR1, "WR")]}
    staff[str(SUB)] = "WR"
    _record(db, team, snap, staff={"starters": staff, "coach_adjustments": []})
    out = grade_week(db, team.id, 3, ACTUAL)
    # staff 20+10+8+12+15 = 65; unchanged 20+10+8+12+9 = 59
    assert out["records"] == 1 and out["realized_delta"] == pytest.approx(6.0)
    assert out["coach_graded"] == 0


STAFF = {"starters": {str(p): "X" for p in (QB, RB1, RB2, WR1, SUB)}, "coach_adjustments": []}


def test_a_version_replaced_the_same_week_is_not_graded_twice(db, graded_team):
    team, snap = graded_team
    old = _record(db, team, snap, status="superseded", staff=STAFF)
    _record(db, team, snap, status="approved", staff=STAFF, supersedes=old)
    out = grade_week(db, team.id, 3, ACTUAL)
    assert out["records"] == 1 and out["expected_delta"] == pytest.approx(2.0)


def test_a_card_replaced_by_next_weeks_card_is_still_this_weeks_decision(db, graded_team):
    # open_proposal is not scoped by week, so week 4's first card marks a week-3 card that
    # was left alone (a veto card, say) 'superseded'. It was still week 3's decision.
    team, snap = graded_team
    week3 = _record(db, team, snap, status="superseded", staff=STAFF)
    _record(db, team, snap, staff=STAFF, period=4, supersedes=week3)
    out = grade_week(db, team.id, 3, ACTUAL)
    assert out["records"] == 1 and out["realized_delta"] == pytest.approx(6.0)


def test_one_card_with_several_records_is_graded_once_from_the_newest(db, graded_team):
    team, snap = graded_team
    first = _record(db, team, snap, staff=STAFF, expected={"staff": 70.0, "unchanged": 58.0})
    prop = db.get(Proposal, first.proposal_id)
    _record(db, team, snap, staff=STAFF, proposal=prop)
    out = grade_week(db, team.id, 3, ACTUAL)
    assert out["records"] == 1 and out["expected_delta"] == pytest.approx(2.0), "the newest"


def test_accepted_is_the_owners_decision_not_the_cards_status(db, graded_team):
    from front_office.db.models import Approval

    team, snap = graded_team
    executed = _record(db, team, snap, status="executed", staff=STAFF)
    rejected = _record(db, team, snap, status="rejected", staff=STAFF)
    ignored = _record(db, team, snap, status="open", staff=STAFF)
    for rec, decision in ((executed, "approve"), (rejected, "reject")):
        db.add(
            Approval(
                proposal_id=rec.proposal_id,
                version=1,
                terms_hash="h",
                approver_discord_id=1,
                decision=decision,
            )
        )
    db.flush()
    grade_week(db, team.id, 3, ACTUAL)
    accepted = {o.decision_record_id: o.accepted for o in db.query(Outcome).all()}
    assert accepted == {executed.id: True, rejected.id: False, ignored.id: None}


def test_legacy_slot_keyed_records_are_rebuilt_from_the_card_moves(db, graded_team):
    team, snap = graded_team
    legacy = {"lineup": {"QB": QB, "RB": RB2, "WR": SUB}, "coach_adjustments": []}
    items = [
        {"player_id": SUB, "from_slot": BENCH, "to_slot": 4},
        {"player_id": WR2, "from_slot": 4, "to_slot": BENCH},
    ]
    _record(db, team, snap, staff=legacy, items=items)
    out = grade_week(db, team.id, 3, ACTUAL)
    assert out["realized_delta"] == pytest.approx(6.0), "all five starters, not three"


def test_coach_calls_are_graded_against_the_optimizer_and_reruns_do_not_duplicate(db, graded_team):
    team, snap = graded_team
    coach = {str(p): "X" for p in (QB, RB1, RB2, WR1, WR2)}  # coach kept WR2 (9) ...
    optimizer = {str(p): "X" for p in (QB, RB1, RB2, WR1, SUB)}  # ... over SUB (15)
    rec = _record(
        db,
        team,
        snap,
        staff={
            "starters": coach,
            "coach_adjustments": [{"player": "WR2", "delta": 1.0, "reason": "r"}],
            "coach_veto": True,
        },
        optimizer={"starters": optimizer},
        expected={"staff": 58.0, "unchanged": 58.0, "optimizer": 60.0},
    )
    db.add(Outcome(decision_record_id=rec.id, realized_points={"staff": 1, "unchanged": 1}))
    db.add(Outcome(decision_record_id=rec.id, realized_points={"staff": 1, "unchanged": 1}))
    db.flush()
    first = grade_week(db, team.id, 3, ACTUAL)
    again = grade_week(db, team.id, 3, ACTUAL)
    for out in (first, again):
        assert out["coach_graded"] == 1
        assert out["coach_expected"] == pytest.approx(-2.0)
        assert out["coach_realized"] == pytest.approx(-6.0), "59 for the coach vs 65"
        assert out["season_calls"] == 1 and out["season_coach"] == pytest.approx(-6.0)
    outcomes = db.query(Outcome).filter(Outcome.decision_record_id == rec.id).all()
    assert len(outcomes) == 2, "legacy duplicates updated in place, none added"
    assert all(o.realized_points["optimizer"] == 65.0 for o in outcomes)
