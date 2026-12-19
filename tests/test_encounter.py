"""Deterministic edge tests for the abstract encounter simulator."""

from __future__ import annotations

import json

import pytest

from poe2_mcp import encounter
from poe2_mcp.encounter import TIME_FIELDS, simulate


def profile(**kw):
    base = dict(
        skill="Slam",
        hit=100.0,
        action_seconds=1.0,
        mana_cost=0.0,
        life_cost=0.0,
        mana=100.0,
        life=1000.0,
        energy_shield=0.0,
        mana_regen=0.0,
        life_regen=0.0,
        mana_leech=0.0,
        life_leech=0.0,
        phys_max_hit=1000.0,
        block_chance=0.0,
    )
    base.update(kw)
    return base


def scenario(**kw):
    base = dict(
        kind="boss",
        seconds=60.0,
        target_life=1000.0,
        packs=1,
        kills_per_pack=1,
        travel_seconds=0.0,
        active_seconds=0.0,
        period_seconds=0.0,
        incoming_hit=0.0,
        incoming_interval=1.0,
        dodge_chance=0.0,
        dodge_seconds=0.0,
        use_flasks=False,
        use_curse=False,
        life_threshold=0.5,
        mana_threshold=0.5,
    )
    base.update(kw)
    return base


def approx(x, tol=1e-5):
    return pytest.approx(x, abs=tol)


def assert_conserved(r, p, s):
    """Every pool, charge and second is accounted for."""
    assert r["end_mana"] == approx(
        p["mana"] + r["mana_regen_gained"] + r["mana_leech_gained"] + r["mana_flask_gained"] - r["mana_spent"], 1e-4
    )
    assert r["end_life"] == approx(
        p["life"]
        + r["life_regen_gained"]
        + r["life_leech_gained"]
        + r["life_flask_gained"]
        - r["life_spent"]
        - r["life_damage_taken"],
        1e-4,
    )
    assert r["end_energy_shield"] == approx(p["energy_shield"] - r["energy_shield_damage_taken"], 1e-4)
    assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"], 1e-4)
    partial = s["target_life"] - r["target_life_remaining"] if r["target_engaged"] else 0.0
    assert r["damage"] == approx(r["packs_killed"] * s["target_life"] + partial, 1e-3)
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)
    for pool in ("mana", "life"):
        spec = p.get(f"{pool}_flask")
        if spec:
            start = min(spec["charges"], spec["capacity"])
            used = r[f"{pool}_flask_uses"] * spec["cost"]
            assert r[f"{pool}_flask_charges"] == approx(start + r[f"{pool}_flask_charges_gained"] - used, 1e-4)
            assert 0.0 <= r[f"{pool}_flask_charges"] <= spec["capacity"] + 1e-6
    assert 0.0 <= r["end_mana"] <= p["mana"] + 1e-6
    assert r["end_life"] <= p["life"] + 1e-6
    json.dumps(r)  # JSON-ready


# ----- basic timing ------------------------------------------------------


def test_plain_kill_timing_and_overkill():
    r = simulate(profile(), scenario(target_life=950.0))
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["main_uses"] == 10
    assert r["damage"] == approx(950.0)
    assert r["overkill_damage"] == approx(50.0)
    assert r["dps"] == approx(95.0)
    assert r["first_kill_seconds"] == approx(10.0)


def test_timeout_counts_use_finishing_exactly_at_limit():
    p, s = profile(), scenario(seconds=5.0)
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["elapsed_seconds"] == approx(5.0)
    assert r["main_uses"] == 5
    assert r["damage"] == approx(500.0)
    assert r["target_life_remaining"] == approx(500.0)
    assert_conserved(r, p, s)


def test_zero_seconds_is_immediate_timeout():
    r = simulate(profile(), scenario(seconds=0.0))
    assert r["outcome"] == "timeout"
    assert r["elapsed_seconds"] == 0.0
    assert r["main_uses"] == 0


def test_cooldown_waits():
    r = simulate(profile(action_seconds=0.5, cooldown=2.0), scenario(target_life=300.0))
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(4.5)
    assert r["cooldown_wait_seconds"] == approx(3.0)
    assert r["main_action_seconds"] == approx(1.5)


# ----- mana, life, leech -------------------------------------------------


def test_mana_wait_with_regen_and_conservation():
    p = profile(mana=10.0, mana_cost=10.0, mana_regen=5.0)
    s = scenario(target_life=300.0)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(5.0)
    assert r["main_uses"] == 3
    assert r["mana_wait_seconds"] == approx(2.0)
    assert r["end_mana"] == approx(5.0)
    assert r["mana_regen_gained"] == approx(25.0)
    assert r["mana_spent"] == approx(30.0)
    assert_conserved(r, p, s)


def test_cost_above_pool_stalls_without_looping():
    r = simulate(profile(mana=10.0, mana_cost=20.0, mana_regen=5.0), scenario(seconds=30.0))
    assert r["outcome"] == "timeout"
    assert r["main_uses"] == 0
    assert r["stall_reason"] == "mana"
    assert r["mana_wait_seconds"] == approx(30.0)
    assert r["operations"] < 50


def test_life_cost_never_kills_and_stalls():
    p, s = profile(life=100.0, life_cost=40.0), scenario(seconds=10.0)
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["main_uses"] == 2
    assert r["end_life"] == approx(20.0)
    assert r["life_wait_seconds"] == approx(8.0)
    assert r["stall_reason"] == "life"
    assert_conserved(r, p, s)


def test_leech_per_use_and_cap():
    p, s = profile(mana_cost=10.0, mana_leech=5.0), scenario()
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["mana_leech_gained"] == approx(50.0)
    assert r["end_mana"] == approx(50.0)
    assert_conserved(r, p, s)
    full = simulate(profile(mana_leech=5.0, life_leech=5.0), scenario())
    assert full["mana_leech_gained"] == 0.0 and full["life_leech_gained"] == 0.0


def test_degeneration_kills_and_threshold_flask_delays_it():
    p = profile(life=100.0, life_regen=-10.0)
    s = scenario(target_life=1e9)
    r = simulate(p, s)
    assert r["outcome"] == "death"
    assert r["death_cause"] == "degeneration"
    assert r["elapsed_seconds"] == approx(10.0)
    flask = dict(charges=10, capacity=10, cost=10, recovery=50, seconds=0, per_kill=0, per_second=0)
    p2 = profile(life=100.0, life_regen=-10.0, life_flask=flask)
    s2 = scenario(target_life=1e9, use_flasks=True, life_threshold=0.5)
    r2 = simulate(p2, s2)
    assert r2["outcome"] == "death"
    assert r2["life_flask_uses"] == 1
    assert r2["elapsed_seconds"] == approx(15.0)
    assert_conserved(r2, p2, s2)


# ----- flasks ------------------------------------------------------------


def test_instant_mana_flask_runs_out_of_charges():
    flask = dict(charges=20, capacity=20, cost=10, recovery=10, seconds=0, per_kill=0, per_second=0)
    p = profile(mana=10.0, mana_cost=10.0, mana_flask=flask)
    s = scenario(seconds=10.0, target_life=1e9, use_flasks=True)
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["main_uses"] == 3
    assert r["mana_flask_uses"] == 2
    assert r["mana_wait_seconds"] == approx(7.0)
    assert r["stall_reason"] == "mana"
    assert r["mana_flask_charges"] == 0.0
    assert_conserved(r, p, s)


def test_flasks_off_are_never_used():
    flask = dict(charges=20, capacity=20, cost=10, recovery=10, seconds=0, per_kill=0, per_second=0)
    r = simulate(profile(mana=10.0, mana_cost=10.0, mana_flask=flask), scenario(seconds=10.0, target_life=1e9))
    assert r["mana_flask_uses"] == 0
    assert r["main_uses"] == 1


def test_mana_flask_recovery_over_time():
    flask = dict(charges=10, capacity=10, cost=10, recovery=50, seconds=2, per_kill=0, per_second=0)
    p = profile(mana=100.0, mana_cost=50.0, mana_flask=flask)
    s = scenario(seconds=10.0, target_life=1e9, use_flasks=True)
    r = simulate(p, s)
    assert r["main_uses"] == 3
    assert r["mana_flask_uses"] == 1
    assert r["mana_flask_gained"] == approx(50.0)
    assert r["mana_wait_seconds"] == approx(7.0)
    assert_conserved(r, p, s)


def test_flask_recovery_overflow_is_wasted():
    flask = dict(charges=10, capacity=10, cost=10, recovery=80, seconds=0, per_kill=0, per_second=0)
    p = profile(mana=100.0, mana_cost=60.0, mana_flask=flask)
    s = scenario(seconds=1.0, target_life=1e9, use_flasks=True)
    r = simulate(p, s)
    assert r["mana_flask_uses"] == 1
    assert r["mana_flask_gained"] == approx(60.0)
    assert r["mana_flask_wasted"] == approx(20.0)
    assert_conserved(r, p, s)


def test_flask_charges_per_second_refill_a_waiting_player():
    flask = dict(charges=0, capacity=10, cost=10, recovery=100, seconds=0, per_kill=0, per_second=1)
    p = profile(mana=100.0, mana_cost=50.0, mana_flask=flask)
    s = scenario(seconds=12.0, target_life=1e9, use_flasks=True)
    r = simulate(p, s)
    assert r["main_uses"] == 4
    assert r["mana_flask_uses"] == 1
    assert r["mana_wait_seconds"] == approx(8.0)
    assert r["mana_flask_charges"] == approx(2.0)
    assert r["mana_flask_charges_gained"] == approx(12.0)
    assert_conserved(r, p, s)


def test_life_flask_drunk_after_hits_until_empty():
    flask = dict(charges=30, capacity=30, cost=10, recovery=30, seconds=0, per_kill=0, per_second=0)
    p = profile(life=100.0, phys_max_hit=200.0, life_flask=flask)
    s = scenario(target_life=1e9, incoming_hit=60.0, incoming_interval=1.0, use_flasks=True, life_threshold=0.5)
    r = simulate(p, s)
    assert r["outcome"] == "death"
    assert r["life_flask_uses"] == 3
    assert r["elapsed_seconds"] == approx(7.0)
    assert r["hits_taken"] == 7
    assert_conserved(r, p, s)


# ----- incoming hits, ES, block, dodge -----------------------------------


def test_incoming_hits_kill_with_pool_scaling():
    r = simulate(profile(life=100.0, phys_max_hit=200.0), scenario(target_life=1e9, incoming_hit=100.0))
    assert r["outcome"] == "death"
    assert r["death_cause"] == "incoming_hit"
    assert r["elapsed_seconds"] == approx(2.0)
    assert r["hits_taken"] == 2


def test_energy_shield_absorbs_first():
    p = profile(life=100.0, energy_shield=100.0, phys_max_hit=400.0)
    s = scenario(target_life=1e9, incoming_hit=100.0)
    r = simulate(p, s)
    assert r["outcome"] == "death"
    assert r["elapsed_seconds"] == approx(4.0)
    assert r["energy_shield_damage_taken"] == approx(100.0)
    assert r["life_damage_taken"] == approx(100.0)
    assert_conserved(r, p, s)


def test_hit_at_max_hit_is_lethal_from_full():
    r = simulate(profile(life=100.0, phys_max_hit=500.0), scenario(target_life=1e9, incoming_hit=500.0))
    assert r["outcome"] == "death"
    assert r["elapsed_seconds"] == approx(1.0)


def test_full_block_takes_nothing():
    p = profile(life=100.0, phys_max_hit=100.0, block_chance=1.0)
    s = scenario(seconds=5.0, target_life=1e9, incoming_hit=1000.0)
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["incoming_hits"] == 5
    assert r["hits_blocked"] == 5
    assert r["damage_taken"] == 0.0
    assert r["main_uses"] == 5


def test_planned_dodges_cost_time_and_shape_actions():
    p = profile()
    s = scenario(
        seconds=10.0,
        target_life=1e9,
        incoming_hit=1e6,
        incoming_interval=2.0,
        dodge_chance=1.0,
        dodge_seconds=0.5,
    )
    r = simulate(p, s)
    assert r["outcome"] == "timeout"
    assert r["hits_dodged"] == 5
    assert r["hits_taken"] == 0
    assert r["main_uses"] == 6
    assert r["dodge_roll_seconds"] == approx(2.0)
    assert r["dodge_wait_seconds"] == approx(2.0)
    assert r["main_action_seconds"] == approx(6.0)
    assert_conserved(r, p, s)


def test_zero_second_dodges_do_not_block():
    s = scenario(seconds=10.0, target_life=1e9, incoming_hit=1e6, incoming_interval=0.7, dodge_chance=1.0)
    r = simulate(profile(), s)
    assert r["main_uses"] == 10
    assert r["hits_dodged"] == 14
    assert r["dodge_roll_seconds"] == 0.0


# ----- windows, DoT, curse -----------------------------------------------


def test_dot_ticks_through_forced_movement_and_cancels_last_use():
    p = profile(hit=10.0, dot_dps=100.0, dot_seconds=100.0)
    s = scenario(active_seconds=1.0, period_seconds=5.0)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(10.8)
    assert r["dot_damage"] == approx(980.0)
    assert r["hit_damage"] == approx(20.0)
    assert r["main_uses"] == 2
    assert r["cancelled_uses"] == 1
    assert r["movement_seconds"] == approx(8.0)
    assert_conserved(r, p, s)


def test_dot_expires_without_refresh():
    p = profile(hit=0.0, dot_dps=50.0, dot_seconds=2.0, cooldown=100.0)
    s = scenario(seconds=10.0, target_life=1e9)
    r = simulate(p, s)
    assert r["main_uses"] == 1
    assert r["dot_damage"] == approx(100.0)
    assert r["cooldown_wait_seconds"] == approx(9.0)


def test_action_longer_than_window_stalls():
    r = simulate(profile(action_seconds=2.0), scenario(seconds=30.0, active_seconds=1.0, period_seconds=3.0))
    assert r["outcome"] == "timeout"
    assert r["main_uses"] == 0
    assert r["stall_reason"] == "window"
    assert r["window_wait_seconds"] == 10
    assert r["movement_seconds"] == 20
    assert r["operations"] < 100


def test_attack_can_wind_up_during_curse_delay():
    curse = dict(action_seconds=0.5, delay=1, seconds=0.25, mana_cost=0, life_cost=0, hit=100)
    p = profile(hit=0, action_seconds=0.75, curse=curse)
    s = scenario(seconds=3, target_life=100, use_curse=True)
    r = simulate(p, s)
    assert r["outcome"] == "kill" and r["elapsed_seconds"] == approx(1.5)
    assert r["main_uses"] == 1
    assert_conserved(r, p, s)


def test_curse_timing_replaces_hit_while_active():
    curse = dict(action_seconds=1.0, delay=1.0, seconds=4.0, mana_cost=0.0, life_cost=0.0, hit=200.0)
    p = profile(curse=curse)
    s = scenario(seconds=10.0, target_life=1e9, use_curse=True)
    r = simulate(p, s, trace_limit=100)
    assert r["outcome"] == "timeout"
    assert r["curse_casts"] == 2
    assert r["main_uses"] == 8
    assert r["damage"] == approx(1500.0)
    assert r["curse_uptime_seconds"] == approx(6.0)
    assert r["curse_cast_seconds"] == approx(2.0)
    events = [e["event"] for e in r["trace"]]
    assert events.count("curse_active") == 2 and events.count("curse_expired") == 1
    assert_conserved(r, p, s)
    off = simulate(p, scenario(seconds=10.0, target_life=1e9, use_curse=False))
    assert off["curse_casts"] == 0 and off["damage"] == approx(1000.0)


def test_curse_replaces_dot_dps_with_zero_delay():
    curse = dict(action_seconds=1.0, delay=0.0, seconds=100.0, mana_cost=0.0, life_cost=0.0, hit=0.0, dot_dps=50.0)
    p = profile(hit=0.0, dot_dps=10.0, dot_seconds=100.0, curse=curse)
    r = simulate(p, scenario(seconds=10.0, target_life=1e9, use_curse=True))
    assert r["dot_damage"] == approx(400.0)
    plain = simulate(p, scenario(seconds=10.0, target_life=1e9))
    assert plain["dot_damage"] == approx(90.0)


def test_curse_cost_paid_and_lost_on_pack_death():
    curse = dict(action_seconds=0.5, delay=0.0, seconds=30.0, mana_cost=20.0, life_cost=0.0, hit=200.0)
    p = profile(curse=curse)
    s = scenario(kind="mapping", packs=2, target_life=200.0, use_curse=True)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["curse_casts"] == 2
    assert r["mana_spent"] == approx(40.0)
    assert r["elapsed_seconds"] == approx(3.0)
    assert_conserved(r, p, s)


# ----- combo loop --------------------------------------------------------


def combo(**kw):
    base = dict(
        shock_chance=1.0,
        builder_seconds=0.5,
        builder_hit=10.0,
        builder_mana_cost=0.0,
        builder_life_cost=0.0,
        extra_hit=500.0,
        shock_seconds=4.0,
    )
    base.update(kw)
    return base


def test_shock_siphon_spender_loop():
    p = profile(combo=combo())
    s = scenario(target_life=1330.0)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(4.5)
    assert r["main_uses"] == 3
    assert r["builder_uses"] == 3
    assert r["charged_uses"] == 2
    assert r["shocks_applied"] == 3
    assert r["builder_whiffs"] == 0
    assert r["builder_action_seconds"] == approx(1.5)
    assert_conserved(r, p, s)


def test_combo_needs_shock_lasting_through_siphon():
    r = simulate(profile(combo=combo(shock_seconds=0.4)), scenario(seconds=10.0, target_life=1e9))
    assert r["builder_uses"] == 0 and r["charged_uses"] == 0
    assert r["main_uses"] == 10
    never = simulate(profile(combo=combo(shock_chance=0.0)), scenario(seconds=10.0, target_life=1e9))
    assert never["builder_uses"] == 0 and never["shocks_applied"] == 0


def test_combo_builder_costs_are_paid():
    p = profile(mana=100.0, combo=combo(builder_mana_cost=30.0))
    s = scenario(seconds=10.0, target_life=1e9)
    r = simulate(p, s)
    assert r["builder_uses"] == 3
    assert r["mana_spent"] == approx(90.0)
    assert_conserved(r, p, s)


# ----- packs, travel, kill charges ---------------------------------------


def test_mapping_packs_travel_and_kill_charges():
    flask = dict(charges=0, capacity=100, cost=10, recovery=10, seconds=0, per_kill=1, per_second=0)
    p = profile(mana_flask=flask, phys_max_hit=1e9)
    s = scenario(
        kind="mapping",
        packs=3,
        target_life=100.0,
        kills_per_pack=5,
        travel_seconds=2.0,
        incoming_hit=1.0,
        incoming_interval=0.5,
        use_flasks=True,
    )
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(7.0)
    assert r["packs_killed"] == 3
    assert r["kills"] == approx(15.0)
    assert r["travel_seconds"] == approx(4.0)
    assert r["incoming_hits"] == 6  # none while travelling
    assert r["mana_flask_charges"] == approx(15.0)
    assert r["kill_charges_enabled"] is True
    assert_conserved(r, p, s)
    boss = simulate(p, dict(s, kind="boss"))
    assert boss["kill_charges_enabled"] is False
    assert boss["mana_flask_charges"] == 0.0


def test_zero_travel_and_zero_delays_do_not_hang():
    flask = dict(charges=50, capacity=50, cost=10, recovery=30, seconds=0, per_kill=1, per_second=0)
    curse = dict(action_seconds=0.0, delay=0.0, seconds=5.0, mana_cost=5.0, life_cost=0.0, hit=150.0)
    p = profile(mana=40.0, mana_cost=10.0, mana_flask=flask, curse=curse, combo=combo(builder_seconds=0.0))
    s = scenario(
        kind="mapping",
        packs=20,
        target_life=500.0,
        kills_per_pack=3,
        travel_seconds=0.0,
        incoming_hit=1.0,
        incoming_interval=0.3,
        dodge_chance=1.0,
        dodge_seconds=0.0,
        use_flasks=True,
        use_curse=True,
    )
    r = simulate(p, s)
    assert r["outcome"] in ("kill", "timeout")
    assert not r["operation_limit_reached"]
    assert set(r["clamped_inputs"]) == {"curse.action_seconds", "combo.builder_seconds"}
    assert_conserved(r, p, s)


# ----- bounds and determinism --------------------------------------------


def test_zero_action_seconds_is_clamped():
    r = simulate(profile(action_seconds=0.0, hit=1000.0), scenario(target_life=10000.0))
    assert r["outcome"] == "kill"
    assert r["clamped_inputs"] == ["action_seconds"]
    assert r["main_uses"] == 10
    assert r["elapsed_seconds"] == approx(0.01)


def test_operation_limit_bounds_work(monkeypatch):
    monkeypatch.setattr(encounter, "MAX_OPERATIONS", 500)
    r = simulate(profile(action_seconds=0.0, hit=1.0), scenario(target_life=1e9))
    assert r["outcome"] == "timeout"
    assert r["operation_limit_reached"] is True
    assert r["operations"] <= 502
    assert r["elapsed_seconds"] < 60.0


def test_no_damage_skill_stalls_cheaply():
    r = simulate(profile(hit=0.0), scenario(seconds=100.0))
    assert r["outcome"] == "timeout"
    assert r["stall_reason"] == "no_damage"
    assert r["stalled_seconds"] == approx(100.0)
    assert r["main_uses"] == 0
    assert r["operations"] < 10


def test_incoming_interval_clamped():
    r = simulate(profile(phys_max_hit=1e12), scenario(seconds=0.05, target_life=1e9, incoming_hit=1.0, incoming_interval=0.0))
    assert "incoming_interval" in r["clamped_inputs"]
    assert r["incoming_hits"] == 50


def rich_inputs():
    flask_m = dict(charges=30, capacity=60, cost=20, recovery=60, seconds=1.5, per_kill=2, per_second=0.5)
    flask_l = dict(charges=40, capacity=60, cost=20, recovery=400, seconds=2.0, per_kill=1, per_second=0.2)
    curse = dict(action_seconds=0.6, delay=0.4, seconds=6.0, mana_cost=15.0, life_cost=0.0, hit=320.0, dot_dps=110.0)
    p = profile(
        hit=250.0,
        action_seconds=0.8,
        mana_cost=12.0,
        life_cost=3.0,
        mana=120.0,
        life=900.0,
        energy_shield=300.0,
        mana_regen=6.0,
        life_regen=4.0,
        mana_leech=3.0,
        life_leech=10.0,
        phys_max_hit=3000.0,
        block_chance=0.25,
        dot_dps=80.0,
        dot_seconds=3.0,
        mana_flask=flask_m,
        life_flask=flask_l,
        curse=curse,
        combo=combo(shock_chance=0.4, builder_mana_cost=8.0, builder_life_cost=2.0, extra_hit=300.0),
    )
    s = scenario(
        kind="mapping",
        seconds=90.0,
        target_life=3000.0,
        packs=6,
        kills_per_pack=4,
        travel_seconds=1.5,
        active_seconds=4.0,
        period_seconds=5.0,
        incoming_hit=900.0,
        incoming_interval=1.3,
        dodge_chance=0.3,
        dodge_seconds=0.4,
        use_flasks=True,
        use_curse=True,
        life_threshold=0.6,
        mana_threshold=0.4,
    )
    return p, s


@pytest.mark.parametrize("seed", [0, 1, 2, 7, 42])
def test_rich_encounter_conserves_everything(seed):
    p, s = rich_inputs()
    r = simulate(p, s, seed=seed)
    assert r["outcome"] in ("kill", "death", "timeout")
    assert not r["operation_limit_reached"]
    assert r["main_uses"] > 0 and r["curse_casts"] > 0
    assert r["incoming_hits"] == r["hits_dodged"] + r["hits_blocked"] + r["hits_taken"]
    assert r["builder_uses"] <= r["shocks_applied"]
    assert r["charged_uses"] <= r["builder_uses"]
    assert_conserved(r, p, s)


@pytest.mark.parametrize("kind", ["boss", "pinnacle", "emergency", "rare"])
def test_rich_encounter_other_kinds_conserve(kind):
    p, s = rich_inputs()
    s = dict(s, kind=kind, packs=1, target_life=20000.0, incoming_hit=1500.0)
    r = simulate(p, s, seed=3)
    assert_conserved(r, p, s)


def test_same_seed_same_result_and_seeds_matter():
    p, s = rich_inputs()
    a = simulate(p, s, seed=5, trace_limit=50)
    b = simulate(p, s, seed=5, trace_limit=50)
    assert a == b
    results = {json.dumps(simulate(p, s, seed=k), sort_keys=True) for k in range(6)}
    assert len(results) > 1


def test_inputs_are_not_mutated():
    p, s = rich_inputs()
    before = json.dumps([p, s], sort_keys=True)
    simulate(p, s, seed=1)
    assert json.dumps([p, s], sort_keys=True) == before


def test_trace_is_bounded():
    p, s = rich_inputs()
    assert simulate(p, s)["trace"] == []
    r = simulate(p, s, trace_limit=5)
    assert len(r["trace"]) == 5 and r["trace_dropped"] > 0
    big = simulate(p, s, trace_limit=10**9)
    assert len(big["trace"]) <= encounter.MAX_TRACE
    assert all({"t", "event", "mana", "life"} <= set(e) for e in big["trace"])
    times = [e["t"] for e in big["trace"]]
    assert times == sorted(times)


def test_missing_hit_limit_is_fine_without_incoming_hits():
    p = profile()
    del p["phys_max_hit"]
    r = simulate(p, scenario(target_life=300.0))
    assert r["outcome"] == "kill" and r["elapsed_seconds"] == approx(3.0)
    lethal = simulate(dict(p, phys_max_hit=0.0), scenario(target_life=1e9, incoming_hit=1.0))
    assert lethal["outcome"] == "death" and lethal["elapsed_seconds"] == approx(1.0)


@pytest.mark.parametrize("active, movement, wait", [(1, 7, 2), (2, 4, 5)])
def test_mana_starvation_during_windows_only(active, movement, wait):
    p = profile(mana=10, mana_cost=10)
    s = scenario(active_seconds=active, period_seconds=4, seconds=10)
    result = simulate(p, s)
    assert result["main_uses"] == 1
    assert result["movement_seconds"] == movement
    assert result["mana_wait_seconds"] == wait
    assert_conserved(result, p, s)


@pytest.mark.parametrize("threshold,charges,rate,life_cost", [(0.6, 0, 4, 0), (0, 10, 0, 200)])
def test_degen_drinks_mid_action_when_both_needed_and_charged(threshold, charges, rate, life_cost):
    flask = dict(capacity=10, cost=10, charges=charges, recovery=1000, seconds=2, per_second=rate)
    p = profile(life_regen=-200, life_cost=life_cost, action_seconds=6, life_flask=flask)
    s = scenario(use_flasks=True, life_threshold=threshold, seconds=6)
    r = simulate(p, s)
    assert r["outcome"] != "death" and r["life_flask_uses"] >= 1
    assert_conserved(r, p, s)


def test_no_wasted_main_uses_while_saving_for_damage_source():
    curse = dict(action_seconds=0.5, delay=0, seconds=2, mana_cost=15, life_cost=0, hit=100)
    p = profile(hit=0, mana=25, mana_regen=5, mana_cost=10, curse=curse, combo=combo(shock_chance=0))
    assert simulate(p, scenario(seconds=10, use_curse=False))["main_uses"] == 0
    r = simulate(p, scenario(seconds=10, use_curse=True))
    assert r["curse_casts"] >= 2 and r["damage"] > 100
    assert r["damage"] == 100 * r["main_uses"]
