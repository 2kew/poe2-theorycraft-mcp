"""Sigil of Power in the event engine: timed cast, costs, cooldown, stages, snapshotting and loss of the zone."""

from __future__ import annotations

import pytest

from poe2_mcp.encounter import SIGIL_ASSUMPTIONS, TIME_FIELDS, simulate

approx = pytest.approx


def sigil(**kw):
    base = dict(action_seconds=0.5, mana_cost=20.0, life_cost=5.0, cooldown=10.0, seconds=6.25, mana_per_stage=10.0,
                stage_delay=0.0, multipliers=[1.1, 1.2, 1.3, 1.4])
    base.update(kw)
    return base


def profile(**kw):
    base = dict(skill="Spark", hit=100.0, action_seconds=1.0, mana_cost=10.0, life_cost=0.0, mana=1000.0,
                life=1000.0, energy_shield=0.0, mana_regen=0.0, life_regen=0.0, mana_leech=0.0, life_leech=0.0,
                phys_max_hit=1000.0, block_chance=0.0, dot_dps=0.0, dot_seconds=0.0, sigil=sigil())
    base.update(kw)
    return base


def scenario(**kw):
    base = dict(kind="boss", seconds=10.0, target_life=1e12, packs=1, kills_per_pack=1, travel_seconds=0.0,
                active_seconds=0.0, period_seconds=0.0, incoming_hit=0.0, incoming_interval=1.0, dodge_chance=0.0,
                dodge_seconds=0.0, use_flasks=False, use_curse=False, life_threshold=0.5, mana_threshold=0.5)
    base.update(kw)
    return base


def events(r, name):
    return [e for e in r["trace"] if e["event"] == name]


def test_leech_uses_rate_for_the_stage_at_impact():
    rates = [dict(life=i, mana=2*i, curse_life=3*i, curse_mana=4*i) for i in range(1, 5)]
    p = profile(sigil=sigil(leech=rates), mana_leech=1, life_leech=1)
    # The first two attacks hit at stages two and three. Five missing life caps life recovery.
    r = simulate(p, scenario(seconds=2.5))
    assert r["life_leech_gained"] == 5 and r["mana_leech_gained"] == 10


def test_extra_uses_recover_in_sequence_even_after_replacing_a_live_circle():
    p = profile(sigil=sigil(stored_uses=2, cooldown=8, seconds=20))
    r = simulate(p, scenario(seconds=18, active_seconds=3, period_seconds=4, sigil_position="leave"),
                 trace_limit=200)
    assert [e["t"] for e in events(r, "sigil_cast")] == [.5, 4.5, 8.5, 16.5]


def test_cursed_leech_is_used_after_sigil_expires():
    rates = [dict(life=0, mana=2, curse_life=0, curse_mana=5)]
    p = profile(sigil=sigil(seconds=2, multipliers=[1.1], leech=rates),
                curse=dict(action_seconds=.5, delay=0, seconds=10, mana_cost=0, hit=110, mana_leech=3),
                mana_leech=1)
    result = simulate(p, scenario(seconds=3, use_curse=True))
    assert result["main_uses"] == 2
    assert result["mana_leech_gained"] == 5 + 3


def test_cast_time_costs_stages_and_expiry_are_exact():
    r = simulate(profile(), scenario(), trace_limit=200)
    assert r["sigil_casts"] == 1 and r["sigil"]["used"] is True and r["sigil"]["position"] == "return"
    assert [e["t"] for e in events(r, "sigil_cast")] == [0.5]  # cast first, stage one when it finishes
    assert r["sigil_cast_seconds"] == approx(0.5) and r["main_action_seconds"] == approx(9.5)
    assert r["life_spent"] == approx(5.0) and r["mana_spent"] == approx(20 + 10 * 10)
    # Each 10 mana main use started inside gains one stage: 2 at 0.5, 3 at 1.5, 4 at 2.5, then capped.
    assert [(e["t"], e["stage"]) for e in events(r, "sigil_stage")] == [(0.5, 2), (1.5, 3), (2.5, 4)]
    hits = [(e["t"], e["damage"]) for e in events(r, "main")]
    assert hits == [(1.5, 120.0), (2.5, 130.0), (3.5, 140.0), (4.5, 140.0), (5.5, 140.0), (6.5, 140.0),
                    (7.5, 100.0), (8.5, 100.0), (9.5, 100.0)]
    assert r["hit_damage"] == approx(1110.0)
    assert [e["t"] for e in events(r, "sigil_expired")] == [6.75]
    assert r["sigil_uptime_seconds"] == approx(6.25) and r["sigil_max_stage"] == 4
    assert r["sigil"]["stage_gains"] == 3
    assert r["sigil"]["mana_counted"] == approx(30.0) and r["sigil"]["mana_discarded"] == approx(40.0)
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"])
    assert set(SIGIL_ASSUMPTIONS) <= set(r["assumptions"])


def test_cooldown_from_cast_start_gates_the_recast():
    r = simulate(profile(sigil=sigil(seconds=3.25)), scenario(seconds=20.0), trace_limit=200)
    # Ready again at 10.0, but the main use started at 9.5 runs to 10.5 first.
    assert [e["t"] for e in events(r, "sigil_cast")] == [0.5, 11.0]
    assert r["sigil_casts"] == 2 and r["sigil_cast_seconds"] == approx(1.0)
    assert r["life_spent"] == approx(10.0)
    assert r["sigil_uptime_seconds"] == approx(2 * 3.25)


def test_stage_delay_and_excess_mana_cap():
    r = simulate(profile(sigil=sigil(stage_delay=1.5, seconds=10.0)), scenario(seconds=8.0), trace_limit=200)
    # The cast at 0.5 is the first gain; later gains need 1.5 s between them and a full stage of mana.
    assert [(e["t"], e["stage"]) for e in events(r, "sigil_stage")] == [(2.5, 2), (4.5, 3), (6.5, 4)]


def test_free_actions_never_escalate():
    r = simulate(profile(mana_cost=0.0, sigil=sigil(seconds=100.0)), scenario(), trace_limit=200)
    assert r["sigil_max_stage"] == 1 and not events(r, "sigil_stage")
    assert {e["damage"] for e in events(r, "main")} == {110.0}


def test_absent_or_disabled_sigil_gives_no_action_or_bonus():
    plain = simulate(profile(sigil=None), scenario())
    off = simulate(profile(), scenario(use_sigil=False))
    assert "sigil" not in plain and "sigil_casts" not in plain
    assert off["sigil_casts"] == 0 and off["sigil"]["used"] is False and off["sigil_uptime_seconds"] == 0
    assert off["damage"] == approx(plain["damage"]) == approx(100.0 * 10)
    assert off["sigil_cast_seconds"] == 0 and plain["sigil_cast_seconds"] == 0
    # Unaffordable: no cast, the main skill still acts.
    broke = simulate(profile(sigil=sigil(mana_cost=5000.0)), scenario())
    assert broke["sigil_casts"] == 0 and broke["main_uses"] == 10


def test_curse_is_cast_after_the_sigil_and_stays_a_separate_multiplier():
    curse = dict(action_seconds=0.5, delay=0.0, seconds=100.0, mana_cost=10.0, life_cost=0.0, hit=200.0)
    r = simulate(profile(curse=curse), scenario(use_curse=True, seconds=5.0), trace_limit=200)
    order = [e["event"] for e in r["trace"] if e["event"] in ("sigil_cast", "curse_cast", "main")]
    assert order[:3] == ["sigil_cast", "curse_cast", "main"]
    assert r["curse_casts"] == 1
    # The curse's mana (spent inside) gives stage 2, the first main use's mana stage 3: 200 cursed x 1.3.
    assert events(r, "main")[0]["damage"] == approx(260.0)


def test_sigil_mana_refuels_incinerate_and_snapshotted_ignite_outlives_the_sigil():
    ch = dict(fuel_seconds=0.0, max_fuel_seconds=5.0, min_fuel_seconds=1.0, min_channel_seconds=0.6, fuel_per_mana=0.05,
              ramp=[{"seconds": 0.0, "hit": 10.0, "dot_dps": 100.0}])
    p = profile(skill="Incinerate", hit=10.0, action_seconds=0.25, mana_cost=0.0, dot_dps=100.0, dot_seconds=4.0,
                channel=ch, sigil=sigil(seconds=1.2, cooldown=100.0))
    r = simulate(p, scenario(), trace_limit=200)
    assert r["fuel_gained_seconds"] == approx(1.0) and r["channel_starts"] == 1 and r["main_uses"] == 4
    assert r["hit_damage"] == approx(4 * 11.0)
    # Ignite from 0.75 to 4 s after the last pulse (1.5): its 1.1 was fixed inside the Sigil, which ended at 1.7.
    assert [e["t"] for e in events(r, "sigil_expired")] == [1.7]
    assert r["dot_damage"] == approx(110.0 * (5.5 - 0.75))


def test_preexisting_dot_is_not_buffed_until_refreshed():
    p = profile(hit=0.0, mana_cost=0.0, dot_dps=100.0, dot_seconds=10.0, sigil=sigil(seconds=1.5, cooldown=0.0))
    r = simulate(p, scenario(seconds=4.25), trace_limit=200)
    assert [e["t"] for e in events(r, "sigil_cast")] == [0.5, 3.0]
    # 1.5-2.5 applied inside (x1.1); 2.5-4.0 refreshed after the Sigil ended (x1), the recast does not lift it;
    # 4.0-4.25 refreshed inside the new Sigil (x1.1).
    assert r["dot_damage"] == approx(110.0 * 1.0 + 100.0 * 1.5 + 110.0 * 0.25)


def test_compounded_ignites_keep_their_own_multiplier():
    ch = dict(fuel_seconds=5.0, max_fuel_seconds=5.0, min_fuel_seconds=0.0, min_channel_seconds=0.0,
              fuel_per_mana=0.0, ramp=[{"seconds": 0.0, "hit": 0.0, "dot_dps": 100.0}],
              compounding_ignite={"interval_seconds": 0.5})
    p = profile(skill="Incinerate", hit=0.0, action_seconds=0.25, mana_cost=0.0, dot_dps=100.0, dot_seconds=4.0,
                channel=ch, sigil=sigil(seconds=1.0, cooldown=100.0, mana_cost=0.0))
    r = simulate(p, scenario(seconds=1.75), trace_limit=200)
    # Channel starts at 0.5: Ignites at 1.0 (x1, 1.1) and 1.5 (x2, applied after the Sigil ended at 1.5 -> 1.0).
    apps = [(e["t"], e["count"]) for e in events(r, "compound_ignite")]
    assert apps == [(1.0, 1), (1.5, 2)]
    assert r["dot_damage"] == approx(110.0 * 0.5 + 200.0 * 0.25)


def test_leave_position_loses_the_bonus_on_forced_movement():
    sc = scenario(seconds=5.5, active_seconds=3.0, period_seconds=4.0)
    p = profile(sigil=sigil(seconds=10.0))
    left = simulate(p, dict(sc, sigil_position="leave"), trace_limit=200)
    back = simulate(p, sc, trace_limit=200)
    assert [(e["t"], e["cause"]) for e in events(left, "sigil_left")] == [(3.0, "movement")]
    assert [(e["t"], e["damage"]) for e in events(left, "main")][-1] == (5.0, 100.0)
    assert [(e["t"], e["damage"]) for e in events(back, "main")][-1] == (5.0, 140.0)
    assert left["sigil_uptime_seconds"] == approx(2.5) and left["sigil"]["times_left"] == 1
    assert back["sigil_uptime_seconds"] == approx(5.0) and not events(back, "sigil_left")
    assert left["sigil_casts"] == back["sigil_casts"] == 1  # still on cooldown, no free recast


def test_leave_position_loses_the_bonus_on_a_dodge():
    sc = scenario(seconds=5.0, incoming_hit=1.0, incoming_interval=2.0, dodge_chance=1.0, dodge_seconds=0.25,
                  sigil_position="leave")
    r = simulate(profile(sigil=sigil(seconds=10.0)), sc, trace_limit=200)
    assert [(e["t"], e["cause"]) for e in events(r, "sigil_left")] == [(2.0, "dodge")]
    assert all(e["damage"] == 100.0 for e in events(r, "main") if e["t"] > 2.0)


def test_phase_break_and_new_pack_clear_the_zone():
    sc = scenario(seconds=8.0, phases=[{"life": 300.0, "pause_after": 1.0}, {"life": 1e12}])
    r = simulate(profile(mana_cost=0.0, sigil=sigil(cooldown=0.0, seconds=100.0)), sc, trace_limit=200)
    assert [e["t"] for e in events(r, "sigil_lost")] == [3.5]
    assert [e["t"] for e in events(r, "sigil_cast")] == [0.5, 5.0]  # recast only after the next phase engages
    assert r["sigil_uptime_seconds"] == approx(3.0 + 3.0)
    packs = scenario(kind="mapping", seconds=20.0, target_life=300.0, packs=2, travel_seconds=2.0)
    m = simulate(profile(mana_cost=0.0, sigil=sigil(cooldown=0.0, seconds=100.0)), packs, trace_limit=200)
    assert m["outcome"] == "kill" and m["sigil_casts"] == 2
    assert [e["t"] for e in events(m, "sigil_cast")] == [0.5, 6.0]
    assert sum(m[f] for f in TIME_FIELDS) == approx(m["elapsed_seconds"])
