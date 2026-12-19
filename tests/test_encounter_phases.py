"""Phased boss and pinnacle fights: life bars that refill between fight segments."""

from __future__ import annotations

import json

import pytest

from poe2_mcp import encounter_runner as run
from poe2_mcp.encounter import PHASE_ASSUMPTIONS, TIME_FIELDS, simulate
from tests.test_encounter import approx, profile, scenario


def phased(lives, pauses=None, **kw):
    pauses = pauses or [0.0] * len(lives)
    phases = [{"life": life, "pause_after": pause} for life, pause in zip(lives, pauses)]
    return scenario(target_life=float(sum(lives)), phases=phases, **kw)


def check(r, s):
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)
    assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"], 1e-4)
    assert r["damage"] == approx(s["target_life"] - r["target_life_remaining"], 1e-4)
    assert sum(p["damage"] for p in r["phases"]) == approx(r["damage"], 1e-4)
    assert sum(p["overkill_damage"] for p in r["phases"]) == approx(r["overkill_damage"], 1e-4)
    assert sum(p["life_remaining"] for p in r["phases"]) == approx(r["target_life_remaining"], 1e-4)
    json.dumps(r)


# ----- damage, pauses and kill credit ---------------------------------------


def test_two_phases_with_pause_match_damage_and_time():
    s = phased([500.0, 500.0], [3.0, 0.0])
    r = simulate(profile(), s)
    check(r, s)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(13.0)
    assert r["phase_wait_seconds"] == approx(3.0)
    assert r["main_action_seconds"] == approx(10.0)
    assert r["packs_killed"] == 1 and r["first_kill_seconds"] == approx(13.0)
    p1, p2 = r["phases"]
    assert (p1["status"], p1["ended_seconds"], p1["pause_waited_seconds"]) == ("broken", approx(5.0), approx(3.0))
    assert (p2["status"], p2["started_seconds"], p2["ended_seconds"]) == ("killed", approx(8.0), approx(13.0))
    assert r["phases_completed"] == 2 and r["current_phase"] is None
    assert set(PHASE_ASSUMPTIONS) <= set(r["assumptions"])


def test_overkill_is_lost_at_a_phase_break():
    # 150 then 150: hits of 100 waste 50 on phase 1, so phase 2 needs two more hits.
    s = phased([150.0, 150.0])
    r = simulate(profile(), s)
    check(r, s)
    assert r["outcome"] == "kill" and r["main_uses"] == 4
    assert r["phases"][0]["overkill_damage"] == approx(50.0)
    assert r["overkill_damage"] == approx(100.0)
    single = simulate(profile(), scenario(target_life=300.0))
    assert single["main_uses"] == 3


def test_breaking_a_phase_gives_no_kill_credit_or_flask_charges():
    flask = dict(capacity=100.0, charges=0.0, cost=10.0, recovery=50.0, seconds=1.0, per_kill=20.0)
    s = phased([500.0, 500.0], [2.0, 0.0], seconds=9.0)
    r = simulate(profile(life_flask=flask), s)
    check(r, s)
    assert r["outcome"] == "timeout"
    assert r["packs_killed"] == 0 and r["kills"] == 0.0 and r["first_kill_seconds"] is None
    assert r["life_flask_charges_gained"] == 0.0
    assert r["phases"][1]["status"] == "in_progress"
    assert r["phases"][1]["life_remaining"] == approx(300.0)
    assert r["target_life_remaining"] == approx(300.0)


def test_timeout_during_pause_reports_future_phase_life():
    s = phased([300.0, 400.0, 300.0], [10.0, 0.0, 0.0], seconds=6.0)
    r = simulate(profile(), s)
    check(r, s)
    assert r["outcome"] == "timeout"
    assert r["phase_wait_seconds"] == approx(3.0)
    assert r["in_phase_pause"] is True and r["current_phase"] == 2
    assert [p["status"] for p in r["phases"]] == ["broken", "not_reached", "not_reached"]
    assert r["phases"][0]["pause_waited_seconds"] == approx(3.0)
    assert r["target_life_remaining"] == approx(700.0)
    assert r["stall_reason"] is None


# ----- exposure: incoming hits and movement windows -------------------------


def test_no_incoming_hits_during_pause_and_clock_restarts():
    s = phased([300.0, 300.0], [5.0, 0.0], incoming_hit=100.0, incoming_interval=2.5)
    r = simulate(profile(), s)
    check(r, s)
    # Phase 1: 0-3 s, a hit at 2.5. Pause 3-8. Phase 2: 8-11, a hit at 10.5 (clock restarted at 8).
    assert r["incoming_hits"] == 2
    assert r["elapsed_seconds"] == approx(11.0)
    no_pause = simulate(profile(), scenario(target_life=600.0, incoming_hit=100.0, incoming_interval=2.5))
    assert no_pause["incoming_hits"] == 2  # 2.5 and 5.0 in a 6 s fight


def test_movement_window_restarts_at_each_phase():
    # 2 s of every 4 s allow actions. Phase 1 ends at 2.0; phase 2 engages at 3.0 and gets a fresh window.
    s = phased([200.0, 200.0], [1.0, 0.0], active_seconds=2.0, period_seconds=4.0)
    r = simulate(profile(), s)
    check(r, s)
    assert r["elapsed_seconds"] == approx(5.0)
    assert r["movement_seconds"] == 0.0
    assert r["phase_wait_seconds"] == approx(1.0)


# ----- damage over time, curses and cancellation ----------------------------


def test_dot_ends_at_a_phase_break_and_is_not_carried_over():
    p = profile(hit=0.0, dot_dps=100.0, dot_seconds=4.0, action_seconds=1.0)
    s = phased([150.0, 1000.0], [2.0, 0.0], seconds=4.0)
    r = simulate(p, s, trace_limit=100)
    check(r, s)
    # The DoT breaks phase 1 at 2.5 s (1 s cast, then 1.5 s of burning at 100 dps).
    assert r["phases"][0]["ended_seconds"] == approx(2.5)
    assert r["phases"][0]["ended_by"] == "dot"
    # No damage during the 2 s pause; phase 2 starts at 4.5, after the horizon.
    assert r["dot_damage"] == approx(150.0)
    assert r["cancelled_uses"] == 1  # the second cast was in progress when the DoT broke the phase
    assert any(e["event"] == "phase_break" for e in r["trace"])


def test_curse_is_cleared_by_a_phase_break():
    curse = dict(action_seconds=0.5, delay=0.0, seconds=30.0, mana_cost=0.0, life_cost=0.0, hit=200.0)
    s = phased([400.0, 400.0], [1.0, 0.0], use_curse=True)
    r = simulate(profile(curse=curse), s)
    check(r, s)
    assert r["outcome"] == "kill"
    assert r["curse_casts"] == 2  # recast on phase 2
    assert r["elapsed_seconds"] == approx(0.5 + 2 + 1 + 0.5 + 2)


def test_spender_charge_is_kept_through_a_phase_break():
    combo = dict(shock_chance=1.0, shock_seconds=4.0, builder_seconds=0.5, builder_hit=50.0,
                 builder_mana_cost=0.0, builder_life_cost=0.0, extra_hit=50.0)
    s = phased([150.0, 1000.0], [1.0, 0.0], seconds=3.5)
    r = simulate(profile(skill="Falling Thunder", combo=combo), s)
    check(r, s)
    # Slam 0-1 (100, Shock); siphon 1-1.5 (50) breaks phase 1 and banks a charge; pause to 2.5;
    # the phase 2 slam 2.5-3.5 spends the kept charge.
    assert r["phases"][0]["ended_seconds"] == approx(1.5)
    assert r["charged_uses"] == 1
    assert r["phases"][1]["damage"] == approx(150.0)


def test_phase_break_clears_target_state_and_keeps_player_state():
    from poe2_mcp.encounter import _Encounter

    ramp = [dict(seconds=0, hit=100.0, dot_dps=10.0)]
    ch = dict(fuel_seconds=5.0, max_fuel_seconds=10.0, min_fuel_seconds=0.0, fuel_per_mana=0.0, ramp=ramp)
    p = profile(skill="Incinerate", hit=100.0, dot_dps=10.0, dot_seconds=4.0, channel=ch)
    enc = _Encounter(p, phased([500.0, 500.0], [2.0, 0.0]), 0, 0)
    enc._engage()
    enc.t = 3.0
    enc.dot_until = enc.shock_until = enc.curse_until = 9.0
    enc.curse_active, enc.curse_pending_at, enc.channel_end = True, 9.5, 3.0
    enc.ignites = [{"use": 1, "count": 2, "step": ramp[0], "until": 9.0}]
    enc.mana, enc.life, enc.fuel, enc.charges, enc.cooldown_ready = 40.0, 700.0, 3.0, 1, 4.0
    enc._damage_target(1e9, "hit")
    assert not enc.engaged and enc.outcome is None and enc.packs_killed == 0
    assert enc.dot_until == enc.shock_until == enc.curse_until == float("-inf")
    assert not enc.curse_active and enc.curse_pending_at is None and enc.ignites == []
    assert not enc._continuing()
    assert (enc.mana, enc.life, enc.fuel, enc.charges, enc.cooldown_ready) == (40.0, 700.0, 3.0, 1, 4.0)
    assert enc.phase_pause and enc.travel_until == 5.0 and enc.phase_index == 1


def test_channel_breaks_and_fuel_is_kept_through_a_pause():
    ramp = [dict(seconds=0, hit=100.0, dot_dps=0.0), dict(seconds=1, hit=300.0, dot_dps=0.0)]
    ch = dict(fuel_seconds=10.0, max_fuel_seconds=10.0, min_fuel_seconds=0.0, fuel_per_mana=0.0, ramp=ramp)
    p = profile(skill="Incinerate", action_seconds=0.5, channel=ch)
    s = phased([400.0, 1000.0], [5.0, 0.0], seconds=7.0)
    r = simulate(p, s)
    check(r, s)
    # Phase 1: 100, 100, 300 at 1.5 s. Pause to 6.5 s with fuel held. Phase 2 ramps from the first step again.
    assert r["phases"][0]["ended_seconds"] == approx(1.5)
    assert r["channel_starts"] == 2
    assert r["phases"][1]["damage"] == approx(100.0)
    assert r["fuel_spent_seconds"] == approx(2.0)
    assert r["end_fuel_seconds"] == approx(8.0)


# ----- resources during the pause -------------------------------------------


def test_recovery_degeneration_and_cooldown_continue_during_the_pause():
    p = profile(mana_cost=50.0, mana_regen=10.0, life_regen=-20.0, cooldown=4.0)
    s = phased([100.0, 100.0], [3.0, 0.0])
    r = simulate(p, s)
    check(r, s)
    # Use at 0 (cooldown to 4), break at 1, pause to 4, phase 2 use at 4, kill at 5.
    assert r["elapsed_seconds"] == approx(5.0)
    assert r["cooldown_wait_seconds"] == 0.0
    assert r["mana_regen_gained"] == approx(50.0)
    assert r["end_life"] == approx(1000.0 - 20.0 * 5.0)


def test_degeneration_can_kill_during_the_pause():
    s = phased([100.0, 100.0], [60.0, 0.0], seconds=60.0)
    r = simulate(profile(life=100.0, life_regen=-10.0), s)
    assert r["outcome"] == "death" and r["death_cause"] == "degeneration"
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["packs_killed"] == 0


def test_flask_is_drunk_during_the_pause():
    flask = dict(capacity=100.0, charges=100.0, cost=10.0, recovery=100.0, seconds=1.0)
    p = profile(life=1000.0, life_regen=-200.0, life_flask=flask)
    s = phased([100.0, 100.0], [4.0, 0.0], use_flasks=True, life_threshold=0.5)
    r = simulate(p, s)
    check(r, s)
    assert r["life_flask_uses"] >= 1
    assert r["life_flask_gained"] > 0


# ----- defaults and validation ----------------------------------------------


def test_without_phases_results_are_unchanged():
    base = simulate(profile(), scenario(target_life=1000.0, incoming_hit=50.0), seed=3)
    assert "phases" not in base and base["phase_wait_seconds"] == 0.0
    assert base["outcome"] == "kill" and base["elapsed_seconds"] == approx(10.0)


def test_single_phase_list_matches_plain_fight_except_phase_fields():
    plain = simulate(profile(), scenario(target_life=500.0))
    s = scenario(target_life=500.0, phases=[{"life": 300.0, "pause_after": 0.0}, {"life": 200.0}])
    split = simulate(profile(), s)
    assert split["elapsed_seconds"] == plain["elapsed_seconds"] and split["damage"] == plain["damage"]


def test_validation():
    good = {"kind": "boss", "target_life": 1000.0,
            "phases": [{"life": 600.0, "pause_after": 2.0}, {"life": 400.0}]}
    out = run.scenario_inputs(good)
    assert out["phases"] == [{"life": 600.0, "pause_after": 2.0}, {"life": 400.0, "pause_after": 0}]
    assert run.scenario_inputs({"kind": "boss", "target_life": 10.0})["phases"] is None
    assert run.scenario_inputs({**good, "kind": "pinnacle"})["kind"] == "pinnacle"
    tenths = {"kind": "boss", "target_life": 0.3, "phases": [{"life": 0.1}, {"life": 0.2}]}
    assert run.scenario_inputs(tenths)["phases"][1]["life"] == 0.2
    bad = [
        {**good, "kind": "rare"},
        {**good, "kind": "mapping"},
        {**good, "target_life": 999.0},
        {**good, "phases": [{"life": 1000.0}]},
        {**good, "phases": [{"life": 100.0}] * 9 + [{"life": 100.0}]},
        {**good, "phases": [{"life": 600.0}, {"life": 400.0, "pause_after": 1.0}]},
        {**good, "phases": [{"life": 1000.0}, {"life": 0.0}]},
        {**good, "phases": [{"life": 1200.0}, {"life": -200.0}]},
        {**good, "phases": [{"life": 600.0, "pause_after": -1.0}, {"life": 400.0}]},
        {**good, "phases": [{"life": 600.0, "extra": 1}, {"life": 400.0}]},
        {**good, "phases": [{"life": "600"}, {"life": 400.0}]},
    ]
    for case in bad:
        with pytest.raises(ValueError):
            run.scenario_inputs(case)


def test_validated_scenario_runs():
    inputs = run.scenario_inputs({"kind": "boss", "target_life": 1000.0, "seconds": 30.0,
                                  "phases": [{"life": 600.0, "pause_after": 2.0}, {"life": 400.0}]})
    r = simulate(profile(), inputs)
    assert r["outcome"] == "kill" and r["phase_wait_seconds"] == approx(2.0)
    summary = run._summary([r])
    assert summary["phases_completed"] == 2 and summary["phase_wait_seconds"] == approx(2.0)


def test_small_first_phase_still_needs_damage():
    r = simulate(profile(hit=1), phased([1, 1_000_000_009], seconds=1))
    assert r["phases"][0]["damage"] == 1
    assert r["phases_completed"] == 1 and r["target_life_remaining"] == 1_000_000_009
