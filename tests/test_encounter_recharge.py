"""Delayed energy shield recharge (profile key ``es_recharge``) in the abstract encounter simulator.

Most tests set phys_max_hit to life + energy shield, so an incoming hit deals exactly its raw value.
"""

from __future__ import annotations

import json

import pytest

from poe2_mcp.encounter import ASSUMPTIONS, ES_RECHARGE_ASSUMPTIONS, WARD_ASSUMPTIONS, simulate
from tests.test_encounter import approx, assert_conserved, profile, scenario
from tests.test_encounter_phases import phased

NO_RECHARGE = "Energy shield does not recharge."
RECHARGE_KEYS = ("energy_shield_recharged", "es_recharge")


def es_profile(rate=10.0, delay=2.0, cap=None, *, life=1000.0, es=100.0, **kw):
    base = dict(life=life, energy_shield=es, phys_max_hit=life + es + kw.get("ward", 0.0))
    base.update(kw)
    base["es_recharge"] = {"rate": rate, "delay": delay, "cap": es if cap is None else cap}
    return profile(**base)


def assert_es_conserved(r, p, s):
    """Pools, charges and seconds balance, with recharge added to the energy shield budget."""
    assert_conserved(r, {**p, "energy_shield": p["energy_shield"] + r["energy_shield_recharged"]}, s)
    assert r["end_energy_shield"] == approx(
        p["energy_shield"] + r["energy_shield_recharged"] - r["energy_shield_damage_taken"], 1e-4
    )
    assert -1e-9 <= r["end_energy_shield"] <= p["energy_shield"] + 1e-6
    assert r["energy_shield_recharged"] >= 0.0
    assert r["es_recharge"]["recharged"] == r["energy_shield_recharged"]
    assert r["damage_taken"] == approx(
        r["energy_shield_damage_taken"] + r["life_damage_taken"] + r.get("ward_damage_taken", 0.0), 1e-4
    )
    assert set(ES_RECHARGE_ASSUMPTIONS) <= set(r["assumptions"])
    assert not any(NO_RECHARGE in a for a in r["assumptions"])
    json.dumps(r)


def hits_of(r):
    return [e for e in r["trace"] if e["event"] == "hit_taken"]


# ----- legacy profiles are unchanged ------------------------------------------------


@pytest.mark.parametrize(
    "p, s",
    [
        (profile(life=100.0, energy_shield=100.0, phys_max_hit=400.0), scenario(target_life=1e9, incoming_hit=100.0)),
        (profile(life=300.0, energy_shield=50.0, life_regen=7.5, life_cost=20.0, mana_cost=5.0, mana_regen=3.0,
                 phys_max_hit=900.0),
         scenario(kind="mapping", packs=3, target_life=350.0, travel_seconds=2.0, incoming_hit=120.0,
                  incoming_interval=0.7, dodge_chance=0.3, dodge_seconds=0.4, active_seconds=4.0,
                  period_seconds=6.0)),
        (profile(life=400.0, energy_shield=80.0, ward=60.0, ward_regen=5.0, phys_max_hit=800.0),
         phased([400.0, 600.0], [2.5, 0.0], incoming_hit=90.0)),
        (profile(life=400.0, phys_max_hit=800.0), phased([400.0, 600.0], [2.5, 0.0], incoming_hit=90.0)),
    ],
)
def test_without_recharge_block_results_are_identical(p, s):
    base = simulate(p, s, seed=3, trace_limit=60)
    assert simulate({**p, "es_recharge": None}, s, seed=3, trace_limit=60) == base
    assert not set(RECHARGE_KEYS) & set(base)
    assert not set(ES_RECHARGE_ASSUMPTIONS) & set(base["assumptions"])
    assert base["assumptions"][: len(ASSUMPTIONS)] == list(ASSUMPTIONS)
    assert any(NO_RECHARGE in a for a in base["assumptions"])
    assert all("energy_shield" not in e for e in base["trace"])
    assert_conserved(base, p, s)


def test_enabled_assumptions_replace_the_no_recharge_sentence_only():
    p, s = es_profile(), scenario(seconds=3.0, target_life=1e9)
    r = simulate(p, s)
    pool_sentence = [a for a in r["assumptions"] if "scales linearly with the full usable pool" in a]
    assert len(pool_sentence) == 1 and NO_RECHARGE not in pool_sentence[0]
    assert len(r["assumptions"]) == len(ASSUMPTIONS) + len(ES_RECHARGE_ASSUMPTIONS)
    assert_es_conserved(r, p, s)


# ----- start, timing and the time limit ----------------------------------------------


def test_starts_full_and_never_recharges_without_hits():
    p, s = es_profile(rate=1e6, delay=0.0), scenario(seconds=5.0, target_life=1e9)
    r = simulate(p, s)
    assert r["end_energy_shield"] == approx(100.0)
    assert r["energy_shield_recharged"] == 0.0
    assert r["es_recharge"]["recharging_seconds"] == 0.0 and r["es_recharge"]["delay_resets"] == 0
    assert r["es_recharge"]["recharge_from_seconds"] is None
    assert_es_conserved(r, p, s)


def test_recharge_starts_after_delay_and_stops_at_time_limit():
    # One hit at t = 5: ES 100 -> 40. Delay 2 s, then 10/s from 7 until the 9 s limit: +20.
    p = es_profile(rate=10.0, delay=2.0)
    s = scenario(seconds=9.0, target_life=1e9, incoming_hit=60.0, incoming_interval=5.0)
    r = simulate(p, s)
    assert r["hits_taken"] == 1
    assert r["end_energy_shield"] == approx(60.0)
    assert r["energy_shield_recharged"] == approx(20.0)
    assert r["es_recharge"]["recharging_seconds"] == approx(2.0)
    assert r["es_recharge"]["recharge_from_seconds"] == approx(7.0)
    assert_es_conserved(r, p, s)
    # Still inside the delay at the limit: nothing regained.
    early = simulate(p, dict(s, seconds=6.9))
    assert early["end_energy_shield"] == approx(40.0) and early["energy_shield_recharged"] == 0.0


def test_repeated_hits_with_partial_recharge_between_them():
    # Hits of 60 every 5 s, delay 2, 10/s. t5: 40. +30 -> 70. t10: 10. +30 -> 40. t15: 0 (+20 to life). +20 by 19.
    p = es_profile(rate=10.0, delay=2.0)
    s = scenario(seconds=19.0, target_life=1e9, incoming_hit=60.0, incoming_interval=5.0)
    r = simulate(p, s, trace_limit=200)
    assert [(e["t"], e["energy_shield"], e["life"]) for e in hits_of(r)] == [
        (approx(5.0), approx(40.0), approx(1000.0)),
        (approx(10.0), approx(10.0), approx(1000.0)),
        (approx(15.0), approx(0.0), approx(980.0)),
    ]
    assert r["energy_shield_recharged"] == approx(80.0)
    assert r["end_energy_shield"] == approx(20.0)
    assert r["energy_shield_damage_taken"] == approx(160.0) and r["life_damage_taken"] == approx(20.0)
    assert r["es_recharge"]["delay_resets"] == 3
    assert_es_conserved(r, p, s)


def test_delay_equal_to_hit_interval_never_recharges():
    # The recharge would start exactly when the next hit lands, so no time is ever spent recharging.
    p = es_profile(rate=100.0, delay=2.0)
    s = scenario(seconds=9.0, target_life=1e9, incoming_hit=30.0, incoming_interval=2.0)
    r = simulate(p, s)
    assert r["hits_taken"] == 4
    assert r["energy_shield_recharged"] == approx(0.0, 1e-9)
    assert r["end_energy_shield"] == approx(0.0)
    assert r["life_damage_taken"] == approx(20.0)
    assert_es_conserved(r, p, s)


def test_delay_just_below_hit_interval_recharges_the_sliver():
    # Delay 1.999 s at 100/s: 0.001 s (0.1 ES) between the hits at t = 2 and t = 4.
    p = es_profile(rate=100.0, delay=1.999)
    s = scenario(seconds=5.0, target_life=1e9, incoming_hit=30.0, incoming_interval=2.0)
    r = simulate(p, s, trace_limit=50)
    assert [e["energy_shield"] for e in hits_of(r)] == [approx(70.0), approx(40.1)]
    assert r["energy_shield_recharged"] == approx(0.1)
    assert r["es_recharge"]["recharging_seconds"] == approx(0.001)
    assert_es_conserved(r, p, s)


def test_shield_regained_by_a_hit_instant_absorbs_that_hit():
    # t2: 100 damage empties ES. Recharge 3 -> 4 at 100/s refills it exactly at t = 4, when the next hit lands.
    p = es_profile(rate=100.0, delay=1.0)
    s = scenario(seconds=4.5, target_life=1e9, incoming_hit=100.0, incoming_interval=2.0)
    r = simulate(p, s, trace_limit=50)
    assert r["hits_taken"] == 2
    assert r["life_damage_taken"] == approx(0.0, 1e-6)
    assert r["energy_shield_damage_taken"] == approx(200.0)
    assert r["energy_shield_recharged"] == approx(100.0)
    assert [e["energy_shield"] for e in hits_of(r)] == [approx(0.0), approx(0.0)]
    assert_es_conserved(r, p, s)
    # Without recharge the second hit goes to life.
    dry = simulate({**p, "es_recharge": None}, s)
    assert dry["life_damage_taken"] == approx(100.0)


# ----- delay resets --------------------------------------------------------------------


def test_consecutive_hits_through_empty_shield_keep_resetting_the_delay():
    # ES 50, hits of 80 every second, delay 1.5 s. Every hit resets the delay, even with ES already empty,
    # so the 1000/s recharge never starts.
    p = es_profile(rate=1000.0, delay=1.5, es=50.0)
    s = scenario(seconds=3.4, target_life=1e9, incoming_hit=80.0, incoming_interval=1.0)
    r = simulate(p, s, trace_limit=50)
    assert r["hits_taken"] == 3 and r["es_recharge"]["delay_resets"] == 3
    assert r["energy_shield_recharged"] == 0.0
    assert r["end_energy_shield"] == approx(0.0)
    assert r["life_damage_taken"] == approx(240.0 - 50.0)
    assert r["es_recharge"]["recharge_from_seconds"] == approx(4.5)
    assert [e["energy_shield"] for e in hits_of(r)] == [approx(0.0)] * 3
    assert_es_conserved(r, p, s)


def test_dodged_and_blocked_hits_do_not_reset_the_delay():
    p = es_profile(rate=5.0, delay=1.2, block_chance=0.4)
    s = scenario(seconds=40.0, target_life=1e9, incoming_hit=30.0, incoming_interval=0.9,
                 dodge_chance=0.3, dodge_seconds=0.2)
    r = simulate(p, s, seed=11, trace_limit=500)
    assert r["hits_dodged"] > 0 and r["hits_blocked"] > 0 and r["hits_taken"] > 0
    assert r["es_recharge"]["delay_resets"] == r["hits_taken"]
    last = hits_of(r)[-1]["t"]
    assert r["es_recharge"]["recharge_from_seconds"] == approx(last + 1.2)
    assert r["energy_shield_recharged"] > 0
    assert_es_conserved(r, p, s)
    all_blocked = simulate({**p, "block_chance": 1.0}, s)
    assert all_blocked["es_recharge"]["delay_resets"] == 0 and all_blocked["energy_shield_recharged"] == 0.0


def test_costs_and_degeneration_never_touch_shield_or_reset_the_delay():
    # Life costs and net degeneration reduce life only. One hit at t = 5 empties ES; recharge 7 -> 9 at 50/s refills it.
    p = es_profile(rate=50.0, delay=2.0, life_cost=5.0, life_regen=-1.0)
    s = scenario(seconds=9.5, target_life=1e9, incoming_hit=100.0, incoming_interval=5.0)
    r = simulate(p, s)
    assert r["hits_taken"] == 1 and r["life_spent"] > 0
    assert r["es_recharge"]["delay_resets"] == 1
    assert r["energy_shield_recharged"] == approx(100.0)
    assert r["es_recharge"]["recharging_seconds"] == approx(2.0)
    assert r["end_energy_shield"] == approx(100.0)
    assert_es_conserved(r, p, s)


def test_degeneration_death_ignores_full_shield():
    p = es_profile(rate=50.0, delay=0.0, life=100.0, life_regen=-10.0)
    s = scenario(seconds=60.0, target_life=1e9)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "degeneration"
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["end_energy_shield"] == approx(100.0) and r["energy_shield_recharged"] == 0.0


# ----- cap ----------------------------------------------------------------------------------


def test_cap_limits_recharge_and_never_lowers_excess():
    # ES 100, cap 60, 30 damage per second, delay 0.1 s at 1000/s.
    # t1: 70 (above cap: held, not lowered). t2: 40 -> 60. t3: 30 -> 60.
    p = es_profile(rate=1000.0, delay=0.1, cap=60.0)
    s = scenario(seconds=3.5, target_life=1e9, incoming_hit=30.0, incoming_interval=1.0)
    r = simulate(p, s, trace_limit=50)
    assert [e["energy_shield"] for e in hits_of(r)] == [approx(70.0), approx(40.0), approx(30.0)]
    assert r["energy_shield_recharged"] == approx(50.0)
    assert r["end_energy_shield"] == approx(60.0)
    assert r["es_recharge"]["cap"] == approx(60.0)
    assert r["es_recharge"]["recharging_seconds"] == approx(0.05)
    assert_es_conserved(r, p, s)
    held = simulate(p, dict(s, seconds=1.9))  # after the first hit only: 70 stays 70
    assert held["end_energy_shield"] == approx(70.0) and held["energy_shield_recharged"] == 0.0


# ----- forced movement, travel and phase pauses -----------------------------------------------


def test_recharges_across_a_long_travel_gap():
    # The hit at t = 1 (150 damage: 100 ES, 50 life) lands before the killing use completes.
    # Travel 1 -> 11 has no hits; recharge 3 -> 7 at 25/s refills the shield.
    p = es_profile(rate=25.0, delay=2.0)
    s = scenario(kind="mapping", packs=2, target_life=100.0, travel_seconds=10.0,
                 incoming_hit=150.0, incoming_interval=1.0, seconds=11.5)
    r = simulate(p, s)
    assert r["packs_killed"] == 1 and r["hits_taken"] == 1
    assert r["travel_seconds"] == approx(10.0)
    assert r["energy_shield_recharged"] == approx(100.0)
    assert r["es_recharge"]["recharging_seconds"] == approx(4.0)
    assert r["end_energy_shield"] == approx(100.0)
    assert_es_conserved(r, p, s)
    mid = simulate(p, dict(s, seconds=5.0))
    assert mid["end_energy_shield"] == approx(50.0)


def test_recharges_during_forced_movement():
    # Uses only in [0, 1] of each 10 s cycle. The hit at t = 3 lands while moving: ES 100 -> 40,
    # then 3.5 -> 5.5 at 10/s while still moving.
    p = es_profile(rate=10.0, delay=0.5)
    s = scenario(seconds=5.5, target_life=1e9, incoming_hit=60.0, incoming_interval=3.0,
                 active_seconds=1.0, period_seconds=10.0)
    r = simulate(p, s)
    assert r["hits_taken"] == 1 and r["movement_seconds"] == approx(4.5)
    assert r["energy_shield_recharged"] == approx(20.0)
    assert r["end_energy_shield"] == approx(60.0)
    assert_es_conserved(r, p, s)


def test_recharges_during_phase_pause():
    # Phase 1 (200 life) breaks at t = 2 after the hit at 1.5 empties ES (150: 100 ES, 50 life).
    # Recharge 2.5 -> 6 at 10/s spans the 2 -> 5 pause and the start of phase 2 (next hit at 6.5).
    p = es_profile(rate=10.0, delay=1.0)
    s = phased([200.0, 200.0], [3.0, 0.0], seconds=6.0, incoming_hit=150.0, incoming_interval=1.5)
    r = simulate(p, s)
    assert r["hits_taken"] == 1 and r["phase_wait_seconds"] == approx(3.0)
    assert r["energy_shield_recharged"] == approx(35.0)
    assert r["end_energy_shield"] == approx(35.0)
    assert_es_conserved(r, p, s)


# ----- ward, trace, determinism ---------------------------------------------------------------


def test_recharge_with_ward_keeps_both_pools_balanced():
    # Pool 1000 + 100 + 100 = phys_max_hit, so a raw 150 hit deals 150: ES first, then life (ward untouched above 1 life).
    p = es_profile(rate=20.0, delay=1.0, ward=100.0, ward_regen=5.0)
    s = scenario(seconds=12.0, target_life=1e9, incoming_hit=150.0, incoming_interval=4.0)
    r = simulate(p, s, trace_limit=100)
    assert r["hits_taken"] == 3
    # t4: ES 0, life 950. +60 by 8. t8: ES 0, life 860. +60 by 12; t12 hit lands at the limit.
    assert [(e["energy_shield"], e["life"]) for e in hits_of(r)][:2] == [
        (approx(0.0), approx(950.0)),
        (approx(0.0), approx(860.0)),
    ]
    assert r["ward_damage_taken"] == 0.0
    assert set(WARD_ASSUMPTIONS) <= set(r["assumptions"])
    assert all("energy_shield" in e and "ward" in e for e in r["trace"])
    assert_es_conserved(r, p, s)


def test_trace_reports_actual_shield_through_recharge():
    p = es_profile(rate=10.0, delay=2.0)
    s = scenario(seconds=12.0, target_life=1e9, incoming_hit=60.0, incoming_interval=5.0)
    r = simulate(p, s, trace_limit=200)
    mains = {e["t"]: e["energy_shield"] for e in r["trace"] if e["event"] == "main"}
    assert mains[5.0] == approx(40.0)  # the hit at 5 is processed before the use finishing at 5
    assert mains[7.0] == approx(40.0)
    assert mains[8.0] == approx(50.0)
    assert mains[9.0] == approx(60.0)
    assert_es_conserved(r, p, s)


def test_recharge_is_deterministic():
    p = es_profile(rate=7.0, delay=0.8, block_chance=0.2)
    s = scenario(kind="mapping", packs=4, target_life=600.0, travel_seconds=1.5, incoming_hit=40.0,
                 incoming_interval=0.6, dodge_chance=0.25, dodge_seconds=0.3, seconds=40.0)
    a = simulate(p, s, seed=5, trace_limit=300)
    assert a == simulate(p, s, seed=5, trace_limit=300)
    assert_es_conserved(a, p, s)


# ----- validation ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        {},
        {"rate": 1, "delay": 0, "cap": 50, "extra": True},
        {"rate": 1, "delay": 0, "cap": 100.00000001},
        {"rate": 1e16, "delay": 0, "cap": 50},
        {"rate": 0.0, "delay": 1.0, "cap": 50.0},
        {"rate": -5.0, "delay": 1.0, "cap": 50.0},
        {"rate": 5.0, "delay": -0.1, "cap": 50.0},
        {"rate": 5.0, "delay": 1.0, "cap": 0.0},
        {"rate": 5.0, "delay": 1.0, "cap": 100.5},
        {"rate": 5.0, "delay": 1.0},
        {"rate": True, "delay": 1.0, "cap": 50.0},
        {"rate": "5", "delay": 1.0, "cap": 50.0},
        {"rate": float("inf"), "delay": 1.0, "cap": 50.0},
        {"rate": 5.0, "delay": float("nan"), "cap": 50.0},
        [5.0, 1.0, 50.0],
    ],
)
def test_invalid_recharge_specs_are_rejected(spec):
    p = profile(energy_shield=100.0, es_recharge=spec)
    with pytest.raises(ValueError):
        simulate(p, scenario(seconds=1.0))


def test_recharge_block_needs_energy_shield():
    p = profile(energy_shield=0.0, es_recharge={"rate": 5.0, "delay": 1.0, "cap": 10.0})
    with pytest.raises(ValueError):
        simulate(p, scenario(seconds=1.0))
