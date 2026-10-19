"""Zero slots and their free-agent fills, no model and no database (D62). On 2026-10-18 the
Mambas started Sam LaPorta on his bye with no TE on the bench, and no code asked whether a free
agent could fill the slot."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from front_office.analysis import holes as H
from front_office.optimizer.lineup import optimize
from front_office.projections.ingest import BENCH, mark_byes, roster_players
from tests.unit.fixtures import mambas_week7 as M

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)  # a Sunday, 5:00am PT
KICK = NOW + timedelta(hours=5)  # 10:00am PT
PROTECTED = {
    "puka nacua",
    "justin jefferson",
    "lamar jackson",
    "derrick henry",
    "breece hall",
    "jonathon brooks",
    "rico dowdle",
}


def week7(payload=None, kick=KICK, byes=("DET",)):
    players = roster_players(payload or M.payload(), 1)
    ko = M.kickoffs(kick, skip=byes)
    for p in players:
        p.kickoff = ko.get(p.nfl_team)
    mark_byes(players, set(byes))
    return players, ko


def the_holes(players):
    return H.holes(optimize(players, M.SLOTS), NOW)


def fill_for(hole, players, ko, pool=None, *, excluded=(), others=None, byes=("DET",)):
    return H.pick_fill(
        hole,
        players,
        M.SLOTS,
        pool if pool is not None else M.pool([hole.slot, 23]),
        season=M.SEASON,
        period=M.WEEK,
        kickoffs=ko,
        byes=set(byes),
        now=NOW,
        excluded=set(excluded),
        others=others or {},
    )


def drop_for(hole, fill, players, payload=None, **kw):
    pool = kw.pop("pool", M.pool([2, 4, 6, 16, 17]))
    args = dict(
        spots=0,
        values=H.roster_values(payload or M.payload(), 1),
        levels=H.replacement_levels(pool, M.SEASON, M.WEEK),
        protected=PROTECTED,
        refused=set(),
        busy=set(),
        out_for_season=set(),
        now=NOW,
    )
    args.update(kw)
    return H.pick_drop(hole, fill, players, M.SLOTS, **args)


def test_the_laporta_bye_is_a_te_hole_with_no_deadline():
    players, _ = week7()
    [hole] = the_holes(players)
    assert (hole.key, hole.label, hole.reason, hole.deadline) == ("p6", "TE", "on bye", None)
    assert hole.fixable and hole.why() == "Sam LaPorta is on bye"


def test_a_zero_a_bench_player_can_fill_is_not_a_hole():
    p = M.payload()
    e = M.entry(p, 16)  # Makai Lemon, WR on the bench
    e["playerPoolEntry"]["player"]["eligibleSlots"] = M.ELIG["TE"]
    players, _ = week7(p)
    assert the_holes(players) == []


def _rb_bye(payload, henry_slot: int):
    """Derrick Henry on bye; no one on the bench can play."""
    for pid, *_ in M.ROSTER:
        e = M.entry(payload, pid)
        if e["lineupSlotId"] == BENCH:
            e["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    if henry_slot == 23:
        M.entry(payload, 2)["lineupSlotId"] = 23
        M.entry(payload, 7)["lineupSlotId"] = BENCH  # Adams to the bench (and out)
        M.entry(payload, 7)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
        M.entry(payload, 10)["lineupSlotId"] = 2  # Dowdle into the RB slot
        M.entry(payload, 10)["playerPoolEntry"]["player"]["injuryStatus"] = "ACTIVE"
    return week7(payload, byes=())


def _henry_on_bye(players):
    henry = next(p for p in players if p.name == "Derrick Henry")
    henry.projection, henry.on_bye = None, True
    return henry


def test_the_key_follows_the_starter_from_rb_to_flex_and_empty_slots_differ():
    players, _ = _rb_bye(M.payload(), henry_slot=2)
    _henry_on_bye(players)
    at_rb = [h for h in the_holes(players) if h.starter == "Derrick Henry"]
    players, _ = _rb_bye(M.payload(), henry_slot=23)
    _henry_on_bye(players)
    at_flex = [h for h in the_holes(players) if h.starter == "Derrick Henry"]
    assert [h.key for h in at_rb] == [h.key for h in at_flex] == ["p2"]
    assert (at_rb[0].label, at_flex[0].label) == ("RB", "FLEX")
    no_backs = [p for p in roster_players(M.payload(), 1) if p.position != "RB"]
    keys = [h.key for h in the_holes(no_backs) if h.slot == 2]
    assert keys == ["empty:2#0", "empty:2#1"]


def test_an_rb_hole_with_an_rb_at_flex_is_filled_by_the_better_wr():
    p = M.payload()
    M.entry(p, 7)["lineupSlotId"] = BENCH
    M.entry(p, 10)["lineupSlotId"] = 23  # Dowdle at FLEX
    for pid in (7, 11, 12, 13, 14, 15, 16):
        M.entry(p, pid)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    players, ko = week7(p)
    henry = _henry_on_bye(players)
    hole = next(h for h in the_holes(players) if h.starter_id == henry.player_id)
    pool = [
        M.fa(901, "Pool RB", "RB", "KC", 8.0, 120.0, 30.0),
        M.fa(902, "Pool WR", "WR", "KC", 10.0, 120.0, 30.0),
    ]
    fill = fill_for(hole, players, ko, pool)
    assert fill.player.name == "Pool WR" and fill.gain == 10.0


def test_pick_fill_takes_only_a_free_agent_who_can_play_in_time():
    players, ko = week7()
    [hole] = the_holes(players)
    best = [
        M.fa(701, "On Waivers", "TE", "KC", 12.0, 200.0, 50.0, status="WAIVERS"),
        M.fa(702, "Already Kicked", "TE", "LV", 12.0, 200.0, 50.0),
        M.fa(703, "Bye Team", "TE", "DET", 0.0, 200.0, 50.0),
        M.fa(704, "Ruled Out", "TE", "KC", 12.0, 200.0, 50.0, tag="OUT"),
        M.fa(705, "Doubtful", "TE", "KC", 12.0, 200.0, 50.0, tag="DOUBTFUL"),
        M.fa(706, "Other Team's", "TE", "KC", 11.0, 190.0, 50.0),
        M.fa(707, "Earlier Add", "TE", "KC", 11.0, 190.0, 50.0),
    ]
    ko = {**ko, "LV": NOW + timedelta(minutes=10)}
    pool = best + M.pool([6, 23])
    fill = fill_for(hole, players, ko, pool, excluded={707}, others={706: "Good Locker Room Guy"})
    assert fill.player.name == "Hunter Henry", "8.4 and 126 season over Kmet's 7.9 and 118"
    assert fill.passed_over == "Other Team's is on Good Locker Room Guy's card"
    assert fill.deadline == KICK


def test_ties_break_on_the_season_then_the_later_kickoff():
    players, ko = week7()
    [hole] = the_holes(players)
    pool = [
        M.fa(801, "Early", "TE", "KC", 8.0, 150.0, 50.0),
        M.fa(802, "Late", "TE", "LV", 8.5, 150.0, 50.0),
        M.fa(803, "Better Week", "TE", "GB", 8.9, 100.0, 50.0),
    ]
    ko = {**ko, "LV": KICK + timedelta(hours=3)}
    assert fill_for(hole, players, ko, pool).player.name == "Late"
    pool.append(M.fa(804, "Far Better Week", "TE", "GB", 10.0, 100.0, 50.0))
    assert fill_for(hole, players, ko, pool).player.name == "Far Better Week"


def test_an_out_starters_deadline_is_his_kickoff():
    p = M.payload()
    M.entry(p, 9)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"  # Cam Little
    players, _ = week7(p)
    k = next(h for h in the_holes(players) if h.label == "K")
    assert k.deadline == KICK and k.reason == "OUT"
    late = H.holes(optimize(players, M.SLOTS), KICK - timedelta(minutes=20))
    assert not next(h for h in late if h.label == "K").fixable


def test_the_week7_drop_is_spears_and_an_open_spot_needs_none():
    players, ko = week7()
    [hole] = the_holes(players)
    fill = fill_for(hole, players, ko)
    drop = drop_for(hole, fill, players)
    assert drop.player.name == "Tyjae Spears" and drop.needed and drop.blocked is None
    assert (drop.season, drop.band, drop.level) == (150.0, "coin flip", 175.0)
    assert drop.gain == 8.4
    spots = H.open_spots(players[:-1], M.SLOTS, add_only_in_flight=0)
    assert spots == 1 and not drop_for(hole, fill, players, spots=spots).needed
    assert H.open_spots(players[:-1], M.SLOTS, add_only_in_flight=1) == 0


def test_the_drop_is_never_protected_refused_locked_starting_or_on_a_card():
    players, ko = week7()
    [hole] = the_holes(players)
    fill = fill_for(hole, players, ko)
    for p in players:
        if p.name == "Rachaad White":
            p.lineup_locked = True
    drop = drop_for(hole, fill, players, refused={"tyjae spears"}, busy={16})
    assert drop.player.name == "Tony Pollard", "Spears refused, Lemon on a card, White locked"
    assert drop.band == "will be claimed", "176 plus the claim premium"
    nobody = drop_for(
        hole,
        fill,
        players,
        protected=PROTECTED | {"tony pollard", "jaylen waddle"},
        refused={"tyjae spears", "makai lemon", "rachaad white", "sam laporta"},
    )
    assert nobody.player is None and nobody.blocked == "no_drop" and nobody.cheapest is None


def test_a_bench_player_with_a_rest_of_season_role_is_not_dropped_for_a_streamer():
    players, ko = week7()
    [hole] = the_holes(players)
    fill = fill_for(hole, players, ko)
    thin = [e for e in M.pool([2, 6]) if e["player"]["id"] in (204, 601)]
    thin.append(M.fa(906, "Thin WR", "WR", "KC", 4.0, 100.0, 10.0))
    drop = drop_for(hole, fill, players, pool=thin)
    assert drop.blocked == "no_drop", "free agents at 40 (RB) and 100 (WR) replace no one"
    assert drop.cheapest["name"] == "Tyjae Spears" and drop.cheapest["band"] == "coin flip"
    gone = drop_for(hole, fill, players, pool=thin, out_for_season={13})
    assert gone.player.name == "Rachaad White", "out for the season: no role to protect (D55)"


def test_a_dst_on_bye_is_swapped_and_cam_little_is_never_the_drop():
    p = M.payload()
    M.on_bye(p, M.TEXANS)
    M.on_bye(p, M.LITTLE)
    players, ko = week7(p, byes=("DET", "HOU"))
    dst = next(h for h in the_holes(players) if h.label == "D/ST")
    fill = fill_for(dst, players, ko, M.pool([16]), byes=("DET", "HOU"))
    assert fill.player.name == "Steelers D/ST"
    assert drop_for(dst, fill, players, payload=p).player.name == "Texans D/ST"
    players, ko = week7(p, byes=("DET", "JAX"))
    k = next(h for h in the_holes(players) if h.label == "K")
    fill = fill_for(k, players, ko, M.pool([17]), byes=("DET", "JAX"))
    drop = drop_for(k, fill, players, payload=p)
    assert fill.player.name == "Spare K" and drop.player.name == "Tyjae Spears"


def test_no_drop_for_a_gain_below_three_points():
    players, ko = week7()
    [hole] = the_holes(players)
    pool = [M.fa(905, "Thin TE", "TE", "KC", 2.5, 60.0, 5.0)]
    fill = fill_for(hole, players, ko, pool)
    assert fill.gain == 2.5
    assert drop_for(hole, fill, players).blocked == "small_gain"
    assert drop_for(hole, fill, players, spots=1).blocked is None, "no drop, no threshold"


def test_an_ir_player_who_is_no_longer_ir_eligible_blocks_every_add():
    p = M.payload()
    team = p["teams"][0]
    team["roster"]["entries"].append(
        {
            "playerId": 17,
            "lineupSlotId": 21,
            "playerPoolEntry": {
                "player": M.player(17, "Healed Back", "RB", "KC", 9.0, 120.0, 60.0, "ACTIVE")
            },
        }
    )
    players, _ = week7(p)
    assert H.add_blocked(p, 1, players) == {
        "kind": "ir_blocked",
        "player": "Healed Back",
        "status": "ACTIVE",
    }
    assert H.add_blocked(M.payload(), 1, week7()[0]) is None


def _both_backs_on_bye(order=1):
    """Henry and Hall on bye, no one on the bench who can play: two zeros in one slot."""
    players, ko = _rb_bye(M.payload(), henry_slot=2)
    _henry_on_bye(players)
    hall = next(p for p in players if p.name == "Breece Hall")
    hall.projection, hall.on_bye = None, True
    return players[::order], ko


def test_two_zeros_in_one_slot_are_each_filled_whichever_the_optimizer_keeps():
    for order in (1, -1):
        players, ko = _both_backs_on_bye(order)
        found = [h for h in the_holes(players) if h.slot == 2]
        assert sorted(h.key for h in found) == ["p2", "p3"]
        for h in found:
            fill = fill_for(h, players, ko, byes=())
            assert fill is not None and fill.player.position == "RB", (order, h.key)
        # Planned one after the other, the second hole gets its own add.
        first = fill_for(found[0], players, ko, byes=())
        after = H.placed(players, first.player, found[0])
        [left] = [h for h in the_holes(after) if h.slot == 2]
        second = fill_for(left, after, ko, excluded={first.player.player_id}, byes=())
        assert second is not None and second.player.player_id != first.player.player_id


def test_a_ruled_out_back_beside_an_empty_rb_slot_is_filled_before_his_kickoff():
    players, ko = _rb_bye(M.payload(), henry_slot=2)
    players = [x for x in players if x.name != "Breece Hall"]  # his RB slot is empty
    henry = next(x for x in players if x.name == "Derrick Henry")
    henry.injury_status = "OUT"
    found = [h for h in the_holes(players) if h.slot == 2]
    assert {h.key for h in found} == {"p2", "empty:2#1"}
    out = next(h for h in found if h.key == "p2")
    fill = fill_for(out, players, ko, byes=())
    assert fill is not None and fill.deadline == KICK


def test_a_fill_that_moves_a_starter_ends_at_that_starters_kickoff():
    p = M.payload()
    M.entry(p, 7)["lineupSlotId"] = BENCH
    M.entry(p, 10)["lineupSlotId"] = 23  # Dowdle at FLEX
    for pid in (7, 11, 12, 13, 14, 15, 16):
        M.entry(p, pid)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"
    pool = [
        M.fa(901, "Pool RB", "RB", "KC", 8.0, 120.0, 30.0),
        M.fa(902, "Pool WR", "WR", "KC", 10.0, 120.0, 30.0),
    ]
    for dowdle_at, want in (
        (NOW + timedelta(hours=2), "Pool WR"),
        (NOW + timedelta(minutes=20), "Pool RB"),
    ):
        players, ko = week7(p)
        henry = _henry_on_bye(players)
        next(x for x in players if x.name == "Rico Dowdle").kickoff = dowdle_at
        hole = next(h for h in the_holes(players) if h.starter_id == henry.player_id)
        fill = fill_for(hole, players, ko, pool)
        assert fill.player.name == want
        # The WR fills RB only by moving Dowdle over, so the card ends when Dowdle locks.
        assert fill.deadline == (dowdle_at if want == "Pool WR" else KICK)


def test_a_drop_whose_game_starts_too_soon_is_not_picked():
    players, ko = week7()
    [hole] = the_holes(players)
    fill = fill_for(hole, players, ko)
    assert drop_for(hole, fill, players).player.name == "Tyjae Spears"
    for p in players:
        if p.nfl_team == "TEN":  # Spears and Pollard play in ten minutes
            p.kickoff = NOW + timedelta(minutes=10)
    drop = drop_for(hole, fill, players)
    assert drop.player is None or drop.player.nfl_team != "TEN"


def test_an_unfixable_hole_says_whether_the_game_started():
    players, _ = week7(byes=())
    henry = next(p for p in players if p.name == "Derrick Henry")
    for p in players:
        if p.slot == BENCH and p.position == "RB":
            p.injury_status = "OUT"
    henry.injury_status, henry.kickoff = "OUT", NOW + timedelta(minutes=20)
    [soon] = [h for h in the_holes(players) if h.starter_id == henry.player_id]
    assert (soon.fixable, soon.locked) == (False, False)
    henry.lineup_locked = True
    [started] = [h for h in the_holes(players) if h.starter_id == henry.player_id]
    assert (started.fixable, started.locked) == (False, True)


def test_a_tie_elsewhere_in_the_lineup_never_shortens_a_fills_deadline():
    """D62: two bench receivers project the same for an open WR slot. Whichever the best
    lineup starts, the TE fill moves neither, so its deadline is the add's kickoff."""
    for order in (1, -1):
        p = M.payload()
        M.entry(p, 5)["playerPoolEntry"]["player"]["injuryStatus"] = "OUT"  # Jefferson
        M.entry(p, 16)["playerPoolEntry"]["player"]["stats"] = M.stats(11.9, 155.2)  # = Waddle
        players, ko = week7(p)
        next(x for x in players if x.name == "Makai Lemon").kickoff = NOW + timedelta(minutes=40)
        players = players[::order]
        [hole] = the_holes(players)
        fill = fill_for(hole, players, ko)
        assert fill.deadline == KICK, order
