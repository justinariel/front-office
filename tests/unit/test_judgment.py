from types import SimpleNamespace

from front_office.optimizer.judgment import apply_adjustments, espn_total, near_tie_options
from front_office.optimizer.lineup import optimize
from front_office.projections.ingest import BENCH, RosterPlayer

SLOTS = {"2": 1, "20": 3}  # one RB starter, three bench


def _p(pid, name, slot, proj, eligible=(2, 20, 23), status="ACTIVE", locked=False):
    return RosterPlayer(
        player_id=pid,
        name=name,
        position="RB",
        nfl_team="SF",
        slot=slot,
        eligible_slots=list(eligible),
        projection=proj,
        injury_status=status,
        lineup_locked=locked,
    )


def _roster():
    return [
        _p(1, "Starter", 2, 12.0),
        _p(2, "Close", BENCH, 10.5),
        _p(3, "Far", BENCH, 5.0),
        _p(4, "Hurt", BENCH, 11.9, status="OUT"),
    ]


def test_near_ties_lists_only_playable_eligible_players_inside_the_band():
    players = _roster()
    res = optimize(players, SLOTS)
    near = near_tie_options(res, players, margin=3.0)
    assert len(near) == 1 and near[0]["starter"] == "Starter"
    assert [a["name"] for a in near[0]["alternatives"]] == ["Close"]
    assert near[0]["alternatives"][0]["gap"] == -1.5


def test_adjustment_inside_band_flips_the_starter_and_espn_total_is_honest():
    players = _roster()
    pure = optimize(players, SLOTS)
    adj = [
        SimpleNamespace(player="close", delta=2.0, reason="implied 27 points, starter in the rain")
    ]
    adjusted, applied, rejected = apply_adjustments(players, adj, 3.0)
    assert applied == [{"player": "Close", "delta": 2.0, "reason": adj[0].reason}] and not rejected
    assert [p.projection for p in players] == [12.0, 10.5, 5.0, 11.9], "originals untouched"
    final = optimize(adjusted, SLOTS)
    assert final.assignments[0].player.name == "Close" and len(final.moves) == 2
    original = {p.player_id: p.projection for p in players}
    assert espn_total(final, original) == 10.5 and espn_total(pure, original) == 12.0


def test_adjustments_outside_band_or_unknown_are_rejected_not_clamped():
    players = _roster()
    adj = [
        SimpleNamespace(player="Close", delta=3.5, reason="too much"),
        SimpleNamespace(player="Nobody", delta=1.0, reason="who"),
        SimpleNamespace(player="Hurt", delta=1.0, reason="out"),
        SimpleNamespace(player="Far", delta=0.0, reason="nothing"),
    ]
    adjusted, applied, rejected = apply_adjustments(players, adj, 3.0)
    assert applied == [] and len(rejected) == 4
    assert [p.projection for p in adjusted] == [12.0, 10.5, 5.0, 11.9]
