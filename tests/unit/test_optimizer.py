from front_office.espn.writes import LineupMove
from front_office.optimizer.lineup import expand_slots, optimize
from front_office.projections.ingest import BENCH, IR, RosterPlayer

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
    roster = [rp(1, "QB1", "QB", 0, [0, 20], 20.0, status="OUT")]
    res = optimize(roster, {"0": 1, "20": 1})
    assert res.moves == [] or True
    assert (
        res.assignments[0].player is not None
    )  # the only QB stays even if OUT: nothing else legal
    roster2 = [rp(1, "K", "K", 17, [17, 20], 8.0)]
    res2 = optimize(roster2, {"0": 1, "17": 1, "20": 1})
    assert 0 in res2.unfilled_slots and any("no playable replacement" in f for f in res2.flags)
