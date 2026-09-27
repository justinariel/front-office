from types import SimpleNamespace

import pytest

from front_office.optimizer.judgment import (
    apply_adjustments,
    espn_total,
    judge,
    near_tie_options,
    near_tie_pool,
    starters,
)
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
    allowed = near_tie_pool(near_tie_options(pure, players))
    adjusted, applied, rejected = apply_adjustments(players, adj, 3.0, allowed=allowed)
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
    allowed = near_tie_pool(near_tie_options(optimize(players, SLOTS), players))
    adjusted, applied, rejected = apply_adjustments(players, adj, 3.0, allowed=allowed)
    assert applied == [] and len(rejected) == 4
    assert [p.projection for p in adjusted] == [12.0, 10.5, 5.0, 11.9]


def _adj(player, delta, reason="r"):
    return SimpleNamespace(player=player, delta=delta, reason=reason)


def test_stacked_adjustments_cannot_overturn_a_gap_beyond_the_band():
    # A starter at 15 and a bench player at 7: no near tie. Stacking +3, +3 and -3 once flipped
    # this slot, where ESPN's side is about 84% to outscore.
    players = [_p(1, "Starter", 2, 15.0), _p(2, "Far", BENCH, 7.0)]
    pure = optimize(players, SLOTS)
    near = near_tie_options(pure, players)
    assert near == []
    stack = [_adj("Far", 3.0), _adj("Far", 3.0), _adj("Starter", -3.0)]
    _, applied, rejected = apply_adjustments(players, stack, 3.0, allowed=near_tie_pool(near))
    assert applied == [] and all("not in the near-ties" in r for r in rejected)
    # Even with both players allowed, one adjustment per player and the 3-point swing hold.
    adjusted, applied, rejected = apply_adjustments(players, stack, 3.0, allowed={"far", "starter"})
    assert [a["player"] for a in applied] == ["Far"]
    assert "one adjustment per player" in rejected[0] and "6.0 points apart" in rejected[1]
    assert optimize(adjusted, SLOTS).assignments[0].player.name == "Starter"


def test_band_is_a_budget_on_the_relative_swing_of_any_two_players():
    players = _roster()
    allowed = {"starter", "close", "far"}
    _, applied, rejected = apply_adjustments(
        players, [_adj("Close", 1.5), _adj("Far", 1.5)], 3.0, allowed=allowed
    )
    assert len(applied) == 2 and not rejected, "same-direction nudges swing nobody apart"
    _, applied, rejected = apply_adjustments(
        players, [_adj("Close", 2.0), _adj("Starter", -2.0)], 3.0, allowed=allowed
    )
    assert [a["player"] for a in applied] == ["Close"] and "4.0 points apart" in rejected[0]
    _, applied, rejected = apply_adjustments(
        players, [_adj("Close", 1.5), _adj("Starter", -1.5)], 3.0, allowed=allowed
    )
    assert len(applied) == 2 and not rejected, "a 3-point swing is inside the band"


def test_judge_flags_a_veto_when_the_coach_undoes_every_optimizer_move():
    # The optimizer wants Close (13.0) in for Starter (12.0); the coach fades the change.
    players = [_p(1, "Starter", 2, 12.0), _p(2, "Close", BENCH, 13.0)]
    pure = optimize(players, SLOTS)
    assert pure.moves
    near = near_tie_options(pure, players)
    out = judge(pure, players, SLOTS, [_adj("Starter", 2.0, "Close questionable")], near)
    assert out.vetoed and out.card is pure and not out.staff.moves
    assert out.calls == [{"player": "Starter", "delta": 2.0, "reason": "Close questionable"}]


def test_judge_flip_without_optimizer_moves_is_a_normal_coach_call():
    players = _roster()
    pure = optimize(players, SLOTS)
    assert not pure.moves
    out = judge(pure, players, SLOTS, [_adj("Close", 2.0)], near_tie_options(pure, players))
    assert not out.vetoed and out.card is out.staff and out.card.moves
    assert out.card.assignments[0].player.name == "Close"


def test_judge_drops_calls_that_change_nobody_and_keeps_rejections():
    players = _roster()
    pure = optimize(players, SLOTS)
    near = near_tie_options(pure, players)
    out = judge(pure, players, SLOTS, [_adj("Starter", 1.0), _adj("Far", 1.0)], near)
    assert out.calls == [] and out.card is pure and not out.vetoed
    assert out.rejected == ["Far: not in the near-ties"]


def test_starters_are_keyed_by_player_so_repeated_slots_keep_everyone():
    rbs = [_p(1, "A", 2, 10.0), _p(2, "B", 2, 9.0), _p(3, "C", BENCH, 8.0)]
    res = optimize(rbs, {"2": 2, "20": 1})
    assert starters(res) == {"1": "RB", "2": "RB"}


def test_calls_together_may_not_give_up_more_than_the_band():
    # Three starters at 15.0, each with a bench alternative at 12.1: three -3 fades each flip a
    # near-tie inside the pairwise rule, but together they would give up 8.7 projected points.
    def pos(pid, name, slot, proj, s):
        return _p(pid, name, slot, proj, eligible=(s, BENCH))

    players = [
        pos(1, "R1", 2, 15.0, 2),
        pos(2, "W1", 4, 15.0, 4),
        pos(3, "T1", 6, 15.0, 6),
        pos(4, "R2", BENCH, 12.1, 2),
        pos(5, "W2", BENCH, 12.1, 4),
        pos(6, "T2", BENCH, 12.1, 6),
    ]
    slots = {"2": 1, "4": 1, "6": 1, "20": 3}
    pure = optimize(players, slots)
    near = near_tie_options(pure, players)
    fades = [_adj("R1", -3.0), _adj("W1", -3.0), _adj("T1", -3.0)]
    out = judge(pure, players, slots, fades, near)
    original = {p.player_id: p.projection for p in players}
    cost = espn_total(pure, original) - espn_total(out.staff, original)
    assert [c["player"] for c in out.calls] == ["R1"] and cost == pytest.approx(2.9)
    assert sum("together the calls gave up" in r for r in out.rejected) == 2


def test_veto_when_the_coach_keeps_the_optimizers_player_out_and_adds_his_own_swap():
    # The optimizer's only move is Y (13.0) over X (12.0) at RB. The coach fades Y and favors Z,
    # which keeps X and starts Z over W at WR: the optimizer's move did not survive.
    players = [
        _p(1, "X", 2, 12.0, eligible=(2, BENCH)),
        _p(2, "Y", BENCH, 13.0, eligible=(2, BENCH)),
        _p(3, "W", 4, 12.0, eligible=(4, BENCH)),
        _p(4, "Z", BENCH, 11.2, eligible=(4, BENCH)),
    ]
    slots = {"2": 1, "4": 1, "20": 2}
    pure = optimize(players, slots)
    near = near_tie_options(pure, players)
    out = judge(pure, players, slots, [_adj("Y", -2.0), _adj("Z", 1.0)], near)
    assert out.vetoed and out.card is pure
    assert {m.player_id for m in out.staff.moves} == {3, 4}, "the coach's own swap, recorded"


def test_rejections_name_the_rule_that_failed():
    players = _roster()
    allowed = {"hurt", "far", "close"}
    _, applied, rejected = apply_adjustments(
        players, [_adj("Hurt", 1.0), _adj("Far", 0.0), _adj("close", 3.5)], 3.0, allowed=allowed
    )
    assert applied == []
    assert rejected == [
        "Hurt: no projection or not playable",
        "Far: delta +0.0 outside the ±3 band",
        "close: delta +3.5 outside the ±3 band",
    ]
