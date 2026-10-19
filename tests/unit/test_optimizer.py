from front_office.espn.writes import LineupMove
from front_office.optimizer.lineup import expand_slots, optimize
from front_office.projections.ingest import BENCH, IR, RosterPlayer, mark_byes, roster_players
from tests.unit.fixtures import mambas_week7 as M

SLOTS = {"0": 1, "2": 2, "4": 2, "6": 1, "23": 1, "16": 1, "17": 1, "20": 6, "21": 1}


def rp(pid, name, pos, slot, elig, proj, status="ACTIVE", locked=False):
    return RosterPlayer(pid, name, pos, "XX", slot, elig, proj, status, locked)


def full_roster():
    return [
        rp(1, "QB1", "QB", 0, [0, 20], 20.0),
        rp(2, "RB1", "RB", 2, [2, 23, 20], 15.0),
        rp(3, "RB2", "RB", 2, [2, 23, 20], 12.0),
        rp(4, "WR1", "WR", 4, [4, 23, 20], 14.0),
        rp(5, "WR2", "WR", 4, [4, 23, 20], 11.0),
        rp(6, "TE1", "TE", 6, [6, 23, 20], 9.0),
        rp(7, "FLX", "WR", 23, [4, 23, 20], 8.0),
        rp(8, "DST", "D/ST", 16, [16, 20], 7.0),
        rp(9, "K", "K", 17, [17, 20], 8.0),
        rp(10, "BenchRB", "RB", BENCH, [2, 23, 20], 13.0),
        rp(11, "BenchWR", "WR", BENCH, [4, 23, 20], 6.0),
    ]


def test_expand_slots_skips_bench_and_ir():
    assert expand_slots(SLOTS) == [0, 2, 2, 4, 4, 6, 23, 16, 17]


def test_bench_rb_beats_flex_and_moves_are_exact():
    res = optimize(full_roster(), SLOTS)
    assert res.gain == 5.0  # BenchRB 13 replaces FLX 8
    assert set(res.moves) == {LineupMove(10, BENCH, 23), LineupMove(7, 23, BENCH)}


def test_already_optimal_means_no_moves():
    roster = full_roster()
    roster[9].projection = 5.0  # bench RB now worse than the flex
    res = optimize(roster, SLOTS)
    assert res.moves == [] and res.gain == 0


def test_locked_starter_is_pinned_and_locked_bench_excluded():
    roster = full_roster()
    roster[6].lineup_locked = True  # FLX locked in the flex slot
    roster[9].lineup_locked = True  # BenchRB locked on bench
    res = optimize(roster, SLOTS)
    assert res.moves == []
    assert any("locked on bench" in f for f in res.flags)


def test_missing_projection_is_flagged_not_zeroed_silently():
    roster = full_roster()
    roster[3].projection = None  # WR1 missing
    res = optimize(roster, SLOTS)
    assert "WR1" in res.missing_projection and any("no projection" in f for f in res.flags)


def test_out_player_is_benched_and_ir_never_used():
    roster = full_roster()
    roster[1].injury_status = "OUT"  # RB1 out
    roster.append(rp(12, "IRguy", "RB", IR, [2, 23, 20], 30.0))
    res = optimize(roster, SLOTS)
    assert LineupMove(2, 2, BENCH) in res.moves
    assert all(a.player is None or a.player.player_id != 12 for a in res.assignments)


def test_no_playable_replacement_is_stated():
    """An OUT QB with no backup is a zero the optimizer says out loud (D62); it was a vacuous
    `moves == [] or True` that let the flag go unsaid."""
    roster = [rp(1, "QB1", "QB", 0, [0, 20], 20.0, status="OUT")]
    res = optimize(roster, {"0": 1, "20": 1})
    assert res.moves == []
    assert [(z.slot, z.player.name, z.reason) for z in res.zero_slots] == [(0, "QB1", "OUT")]
    assert "QB: no playable replacement (QB1 OUT)" in res.flags
    roster2 = [rp(1, "K", "K", 17, [17, 20], 8.0)]
    res2 = optimize(roster2, {"0": 1, "17": 1, "20": 1})
    assert 0 in res2.unfilled_slots and any("no playable replacement" in f for f in res2.flags)


# ---- D62: a starting slot that will score 0 is stated, and a dead player never takes a slot.


def week7(bench_te: float | None | str = "none") -> list[RosterPlayer]:
    players = roster_players(M.payload(), 1)
    if bench_te != "none":
        players.append(
            RosterPlayer(
                99, "Bench TE", "TE", "KC", BENCH, [5, 6, 23, 20], bench_te, "ACTIVE", False
            )
        )
    mark_byes(players, {"DET"})
    return players


def test_a_bye_starter_with_no_bench_replacement_is_a_zero_slot_not_a_missing_number():
    players = week7()
    res = optimize(players, M.SLOTS)
    assert [(z.slot, z.player.name, z.reason) for z in res.zero_slots] == [
        (6, "Sam LaPorta", "on bye")
    ]
    assert "TE: no playable replacement (Sam LaPorta on bye)" in res.flags
    assert not any("no projection" in f for f in res.flags)
    laporta = next(p for p in players if p.player_id == M.LAPORTA)
    assert laporta.projection is None, "the projection stays missing, never zero (DESIGN 7)"


def test_a_schedule_bye_never_benches_a_player_espn_projects():
    players = roster_players(M.payload(), 1)
    marked = mark_byes(players, {"DET", "BAL"})  # BAL is wrong: Jackson and Henry project
    assert [p.name for p in marked] == ["Sam LaPorta"]
    assert all(p.playable for p in players if p.nfl_team == "BAL")


def test_a_sure_zero_loses_a_tie_to_a_bench_player_with_no_projection():
    res = optimize(week7(bench_te=None), M.SLOTS)
    assert next(a for a in res.assignments if a.slot == 6).player.name == "Bench TE"
    assert LineupMove(99, BENCH, 6) in res.moves and res.gain == 0
    assert res.zero_slots == [] and res.current_zero == 1


def test_an_out_bench_player_never_enters_an_empty_slot():
    players = [p for p in roster_players(M.payload(), 1) if p.player_id != M.LAPORTA]
    players.append(
        RosterPlayer(98, "Hurt TE", "TE", "KC", BENCH, [5, 6, 23, 20], 0.0, "OUT", False)
    )
    res = optimize(players, M.SLOTS)
    assert next(a for a in res.assignments if a.slot == 6).player is None
    assert all(m.player_id != 98 for m in res.moves)
    assert [(z.slot, z.player, z.reason) for z in res.zero_slots] == [(6, None, "empty")]
    assert "TE: no playable replacement" in res.flags


def test_a_locked_zero_starter_is_reported_as_locked():
    players = roster_players(M.payload(), 1)
    henry = next(p for p in players if p.name == "Derrick Henry")
    henry.injury_status, henry.lineup_locked = "OUT", True
    res = optimize(players, M.SLOTS)
    zero = next(z for z in res.zero_slots if z.player is henry)
    assert zero.locked and zero.slot == 2


def test_a_starter_with_no_nfl_team_is_a_zero():
    players = roster_players(M.payload(), 1)
    adams = next(p for p in players if p.name == "Davante Adams")
    adams.nfl_team = "FA"
    for p in players:  # nobody on the bench can take the FLEX
        if p.slot == BENCH:
            p.injury_status = "OUT"
    res = optimize(players, M.SLOTS)
    assert [(z.slot, z.reason) for z in res.zero_slots] == [(23, "has no NFL team")]


def test_a_doubtful_starter_with_no_bench_replacement_is_flagged_not_a_zero():
    players = roster_players(M.payload(), 1)
    little = next(p for p in players if p.name == "Cam Little")
    little.injury_status = "DOUBTFUL"
    res = optimize(players, M.SLOTS)
    assert "K: Cam Little projects 8.3 (DOUBTFUL); no bench replacement" in res.flags
    assert res.zero_slots == []
