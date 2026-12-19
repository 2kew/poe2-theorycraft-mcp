"""Runic Ward in the abstract encounter simulator.

PoB2 order (CalcDefence.lua, damage taken): energy shield, then life down to 1,
then ward, then the last life. PoB2's physical maximum hit already includes
ward, so the linear incoming hit scales with life + ES + ward.
"""

from __future__ import annotations

import json

import pytest

from poe2_mcp.encounter import WARD_ASSUMPTIONS, TIME_FIELDS, simulate
from tests.test_encounter import approx, assert_conserved, profile, scenario
from tests.test_encounter_phases import phased

WARD_KEYS = ("ward", "end_ward", "ward_damage_taken", "ward_regen_gained")


def assert_ward_conserved(r, p, s):
    """Every point of incoming damage lands in exactly one pool or overkill, and ward balances."""
    assert_conserved(r, p, s)
    assert r["end_ward"] == approx(p["ward"] + r["ward_regen_gained"] - r["ward_damage_taken"], 1e-4)
    assert 0.0 <= r["end_ward"] <= p["ward"] + 1e-6
    assert r["damage_taken"] == approx(
        r["energy_shield_damage_taken"] + r["life_damage_taken"] + r["ward_damage_taken"], 1e-4
    )
    assert set(WARD_ASSUMPTIONS) <= set(r["assumptions"])
    json.dumps(r)


def one_hit(**kw):
    """Exactly one incoming hit, at t = 1."""
    base = dict(seconds=1.5, target_life=1e9, incoming_interval=1.0)
    base.update(kw)
    return scenario(**base)


# ----- zero-ward builds are unchanged -----------------------------------------


@pytest.mark.parametrize(
    "p, s",
    [
        (profile(life=100.0, energy_shield=100.0, phys_max_hit=400.0), scenario(target_life=1e9, incoming_hit=100.0)),
        (profile(life=100.0, phys_max_hit=500.0), scenario(target_life=1e9, incoming_hit=500.0)),
        (
            profile(life=300.0, life_regen=7.5, life_cost=20.0, mana_cost=5.0, mana_regen=3.0, phys_max_hit=900.0),
            scenario(kind="mapping", packs=3, target_life=350.0, travel_seconds=2.0, incoming_hit=120.0,
                     incoming_interval=0.7, dodge_chance=0.3, dodge_seconds=0.4, active_seconds=4.0, period_seconds=6.0),
        ),
        (profile(life=400.0, phys_max_hit=800.0), phased([400.0, 600.0], [2.5, 0.0], incoming_hit=90.0)),
    ],
)
def test_zero_ward_results_identical(p, s):
    base = simulate(p, s, seed=3, trace_limit=50)
    for extra in ({"ward": 0.0}, {"ward": 0.0, "ward_regen": 25.0}, {"ward": None, "ward_regen": None}):
        assert simulate({**p, **extra}, s, seed=3, trace_limit=50) == base
    assert not set(WARD_KEYS) & set(base)
    assert not set(WARD_ASSUMPTIONS) & set(base["assumptions"])
    assert all("ward" not in e for e in base["trace"])


# ----- boundaries ----------------------------------------------------------------


def test_hit_equal_to_max_hit_is_lethal_with_ward():
    p = profile(life=100.0, ward=50.0, phys_max_hit=150.0)
    s = one_hit(incoming_hit=150.0)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "incoming_hit"
    assert r["elapsed_seconds"] == approx(1.0)
    assert r["life_damage_taken"] == approx(100.0)
    assert r["ward_damage_taken"] == approx(50.0)
    assert r["end_ward"] == approx(0.0) and r["end_life"] == approx(0.0)
    assert r["overkill_damage_taken"] == approx(0.0, 1e-6)
    assert_ward_conserved(r, p, s)


def test_hit_just_below_max_hit_survives_on_one_life():
    p = profile(life=100.0, ward=50.0, phys_max_hit=150.0)
    s = one_hit(incoming_hit=149.0)
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["end_life"] == approx(1.0)
    assert r["end_ward"] == approx(0.0)
    assert r["ward_damage_taken"] == approx(50.0)
    assert r["life_damage_taken"] == approx(99.0)
    assert_ward_conserved(r, p, s)


def test_small_hit_leaves_ward_untouched():
    p = profile(life=100.0, ward=50.0, phys_max_hit=150.0)
    s = one_hit(incoming_hit=60.0)
    r = simulate(p, s)
    assert r["end_life"] == approx(40.0) and r["end_ward"] == approx(50.0)
    assert r["ward_damage_taken"] == 0.0
    assert_ward_conserved(r, p, s)


def test_hit_to_exactly_one_life_does_not_touch_ward():
    p = profile(life=100.0, ward=50.0, phys_max_hit=150.0)
    s = one_hit(incoming_hit=99.0)
    r = simulate(p, s)
    assert r["end_life"] == approx(1.0) and r["end_ward"] == approx(50.0)
    assert r["ward_damage_taken"] == 0.0


def test_pool_scaling_includes_ward_and_energy_shield():
    # pool = 100 + 50 + 50 = 200; hit 100 of max 400 -> 50 damage.
    p = profile(life=100.0, energy_shield=50.0, ward=50.0, phys_max_hit=400.0)
    s = one_hit(incoming_hit=100.0)
    r = simulate(p, s)
    assert r["damage_taken"] == approx(50.0)
    assert r["energy_shield_damage_taken"] == approx(50.0) and r["life_damage_taken"] == 0.0
    assert_ward_conserved(r, p, s)


def test_overkill_past_every_pool():
    p = profile(life=100.0, ward=50.0, phys_max_hit=150.0)
    s = one_hit(incoming_hit=300.0)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "incoming_hit"
    assert r["life_damage_taken"] == approx(100.0) and r["ward_damage_taken"] == approx(50.0)
    assert r["overkill_damage_taken"] == approx(150.0)
    assert_ward_conserved(r, p, s)


def test_no_max_hit_fallback_still_kills_through_ward():
    p = profile(life=100.0, energy_shield=20.0, ward=50.0, phys_max_hit=0.0)
    s = one_hit(incoming_hit=1.0)
    r = simulate(p, s)
    assert r["outcome"] == "death"
    assert r["ward_damage_taken"] == approx(50.0) and r["overkill_damage_taken"] == approx(0.0, 1e-6)
    assert_ward_conserved(r, p, s)


# ----- multiple hits ---------------------------------------------------------------


def test_multiple_hits_drain_es_then_life_to_one_then_ward_then_life():
    # pool 200, max hit 400, raw 100 -> 50 per hit.
    p = profile(life=100.0, energy_shield=50.0, ward=50.0, phys_max_hit=400.0)
    s = scenario(seconds=10.0, target_life=1e9, incoming_hit=100.0)
    r = simulate(p, s, trace_limit=100)
    assert r["outcome"] == "death" and r["elapsed_seconds"] == approx(4.0)
    assert r["hits_taken"] == 4
    hits = [e for e in r["trace"] if e["event"] == "hit_taken"]
    assert [(e["life"], e["ward"]) for e in hits] == [
        (approx(100.0), approx(50.0)),  # ES absorbed
        (approx(50.0), approx(50.0)),
        (approx(1.0), approx(49.0)),  # 49 life down to 1, then 1 ward
        (approx(0.0), approx(0.0)),  # 49 ward, last 1 life
    ]
    assert r["energy_shield_damage_taken"] == approx(50.0)
    assert r["life_damage_taken"] == approx(100.0)
    assert r["ward_damage_taken"] == approx(50.0)
    assert r["damage_taken"] == approx(200.0)
    assert_ward_conserved(r, p, s)


# ----- costs, fractional life and degeneration ---------------------------------------


def test_ward_never_pays_life_costs_and_fractional_life_is_not_healed():
    # The first use leaves 0.5 life. Ward cannot fund the next cost, and a hit at t = 1 is all ward.
    p = profile(life=10.0, life_cost=9.5, ward=100.0, phys_max_hit=110.0)
    s = one_hit(incoming_hit=20.0)
    r = simulate(p, s)
    assert r["life_spent"] == approx(9.5)
    assert r["end_life"] == approx(0.5)  # not raised to 1
    assert r["ward_damage_taken"] == approx(20.0) and r["end_ward"] == approx(80.0)
    assert r["life_damage_taken"] == 0.0
    assert r["main_uses_started"] == 1 and r["life_wait_seconds"] > 0
    assert_ward_conserved(r, p, s)


def test_fractional_life_hit_past_ward_is_death_with_overkill():
    p = profile(life=10.0, life_cost=9.5, ward=20.0, phys_max_hit=30.0)
    s = one_hit(incoming_hit=30.0)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "incoming_hit"
    assert r["ward_damage_taken"] == approx(20.0)
    assert r["life_damage_taken"] == approx(0.5)
    assert r["overkill_damage_taken"] == approx(9.5)
    assert_ward_conserved(r, p, s)


def test_life_cost_cannot_be_paid_by_ward():
    p = profile(life=10.0, life_cost=9.5, ward=1000.0, ward_regen=50.0)
    s = scenario(seconds=5.0, target_life=1e9)
    r = simulate(p, s)
    assert r["main_uses_started"] == 1
    assert r["outcome"] == "timeout" and r["stall_reason"] == "life"
    assert r["end_ward"] == approx(1000.0) and r["ward_regen_gained"] == 0.0
    assert_ward_conserved(r, p, s)


def test_degeneration_is_life_loss_ward_does_not_absorb_it():
    p = profile(life=100.0, life_regen=-10.0, ward=1000.0, ward_regen=5.0)
    s = scenario(seconds=60.0, target_life=1e9)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "degeneration"
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["end_ward"] == approx(1000.0) and r["ward_damage_taken"] == 0.0
    assert any("degeneration" in a for a in WARD_ASSUMPTIONS)


# ----- regeneration ---------------------------------------------------------------------


def test_ward_regen_refills_and_caps_continuously():
    # One hit at t = 5: life 100 -> 1, ward 100 -> 49. Then 4.9 s at 20/s caps at 100 after 2.55 s.
    p = profile(life=100.0, ward=100.0, ward_regen=20.0, phys_max_hit=200.0)
    s = scenario(seconds=9.9, target_life=1e9, incoming_hit=150.0, incoming_interval=5.0)
    r = simulate(p, s)
    assert r["outcome"] == "timeout" and r["hits_taken"] == 1
    assert r["ward_damage_taken"] == approx(51.0)
    assert r["ward_regen_gained"] == approx(51.0)
    assert r["end_ward"] == approx(100.0)
    assert r["end_life"] == approx(1.0)
    assert_ward_conserved(r, p, s)
    short = simulate(p, dict(s, seconds=6.0))  # 1 s after the hit: 49 + 20, not yet capped
    assert short["end_ward"] == approx(69.0) and short["ward_regen_gained"] == approx(20.0)


def test_regen_on_full_ward_gains_nothing_before_it_is_hit():
    # 50 damage per hit every 2 s. The first hit stays above 1 life, so ward is still full (no regen counted).
    p = profile(life=60.0, ward=40.0, ward_regen=10.0, phys_max_hit=200.0)
    s = scenario(seconds=7.0, target_life=1e9, incoming_hit=100.0, incoming_interval=2.0)
    r = simulate(p, s, trace_limit=100)
    hits = [e for e in r["trace"] if e["event"] == "hit_taken"]
    # t=2: life 60 -> 10. t=4: 9 life (down to 1), 40 ward, then the last 1 life -> death, no overkill.
    assert [(e["t"], e["life"], e["ward"]) for e in hits][0] == (approx(2.0), approx(10.0), approx(40.0))
    assert r["outcome"] == "death" and r["elapsed_seconds"] == approx(4.0)
    assert r["ward_damage_taken"] == approx(40.0) and r["ward_regen_gained"] == 0.0
    assert r["overkill_damage_taken"] == approx(0.0, 1e-6)
    assert_ward_conserved(r, p, s)


def test_regenerated_ward_saves_a_hit_it_would_not_otherwise_survive():
    # pool 110 = phys_max_hit, so raw 60 deals 60, every 2 s.
    # Dry: t=2 49 life + 11 ward (ward 49, life 1); t=4 49 ward then 11 life -> death.
    # Wet (10/s): ward is back to 60 by t=4 and takes the whole hit; life stays at 1.
    p = profile(life=50.0, ward=60.0, phys_max_hit=110.0)
    s = scenario(seconds=5.0, target_life=1e9, incoming_hit=60.0, incoming_interval=2.0)
    dry = simulate(p, s)
    wet_p = {**p, "ward_regen": 10.0}
    wet = simulate(wet_p, s)
    assert dry["outcome"] == "death" and dry["elapsed_seconds"] == approx(4.0)
    assert dry["overkill_damage_taken"] == approx(10.0)
    assert wet["outcome"] == "timeout" and wet["hits_taken"] == 2
    assert wet["end_life"] == approx(1.0)
    assert wet["ward_regen_gained"] == approx(11.0 + 10.0)  # refill to cap, then 1 s after the second hit
    assert wet["end_ward"] == approx(10.0)
    assert_ward_conserved(wet, wet_p, s)
    assert_ward_conserved(dry, p, s)


# ----- movement, travel and phase pauses ------------------------------------------------


def test_ward_regenerates_while_travelling_between_packs():
    # The hit at t = 1 is processed before the killing use completes: life 1, ward 49.
    # Travel 1 -> 5 (no hits), the next pack's hit clock starts at 5, so nothing lands before 5.5.
    p = profile(life=100.0, ward=100.0, ward_regen=10.0, phys_max_hit=200.0)
    s = scenario(kind="mapping", packs=2, target_life=100.0, travel_seconds=4.0,
                 incoming_hit=150.0, incoming_interval=1.0, seconds=5.5)
    r = simulate(p, s)
    assert r["packs_killed"] == 1 and r["hits_taken"] == 1
    assert r["travel_seconds"] == approx(4.0)
    assert r["ward_regen_gained"] == approx(45.0)
    assert r["end_ward"] == approx(94.0)
    assert_ward_conserved(r, p, s)


def test_ward_regenerates_during_forced_movement():
    # Uses are allowed only in [0, 1] of each 10 s cycle. The hit at t = 3 lands during movement
    # (150 damage: 99 life, 51 ward); ward then regenerates 2.5 s x 10 while still moving.
    p = profile(life=100.0, ward=100.0, ward_regen=10.0, phys_max_hit=200.0)
    s = scenario(seconds=5.5, target_life=1e9, incoming_hit=150.0, incoming_interval=3.0,
                 active_seconds=1.0, period_seconds=10.0)
    r = simulate(p, s)
    assert r["hits_taken"] == 1 and r["movement_seconds"] == approx(4.5)
    assert r["ward_damage_taken"] == approx(51.0)
    assert r["ward_regen_gained"] == approx(25.0)
    assert r["end_ward"] == approx(74.0) and r["end_life"] == approx(1.0)
    assert_ward_conserved(r, p, s)


def test_ward_regenerates_during_phase_pause():
    # Phase 1 (200 life) dies at t = 2 after a hit at t = 1.5 leaves ward at 49.
    # Pause 2 -> 5, phase 2 restarts the hit clock (next hit at 6.5, after the 6 s limit).
    p = profile(life=100.0, ward=100.0, ward_regen=10.0, phys_max_hit=200.0)
    s = phased([200.0, 200.0], [3.0, 0.0], seconds=6.0, incoming_hit=150.0, incoming_interval=1.5)
    r = simulate(p, s)
    assert r["hits_taken"] == 1 and r["phase_wait_seconds"] == approx(3.0)
    assert r["ward_regen_gained"] == approx(45.0)
    assert r["end_ward"] == approx(94.0)
    assert_ward_conserved(r, p, s)


def test_full_ward_does_not_overfill():
    p = profile(life=100.0, ward=100.0, ward_regen=1e6)
    s = scenario(seconds=3.0, target_life=1e9)
    r = simulate(p, s)
    assert r["ward_regen_gained"] == 0.0 and r["end_ward"] == approx(100.0)
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)
