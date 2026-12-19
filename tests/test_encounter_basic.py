"""Opt-in cost-free basic attack in the abstract encounter simulator."""

from __future__ import annotations

import json
import math

import pytest

from poe2_mcp.encounter import BASIC_ATTACK_ASSUMPTIONS, TIME_FIELDS, simulate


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


def basic(**kw):
    base = dict(skill="Mace Strike", hit=20.0, action_seconds=0.5, mana_leech=0.0, life_leech=0.0)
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


def approx(x, tol=1e-6):
    return pytest.approx(x, abs=tol)


def events(r, name):
    return [e for e in r["trace"] if e["event"] == name]


def assert_reconciled(r, p, s):
    """Pools, damage and seconds all add up, with the basic attack counted once."""
    assert r["end_mana"] == approx(
        p["mana"] + r["mana_regen_gained"] + r["mana_leech_gained"] + r["mana_flask_gained"] - r["mana_spent"], 1e-4)
    assert r["end_life"] == approx(
        p["life"] + r["life_regen_gained"] + r["life_leech_gained"] + r["life_flask_gained"] - r["life_spent"]
        - r["life_damage_taken"], 1e-4)
    assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"], 1e-4)
    assert r["dot_damage"] == 0.0
    if r.get("phases"):
        assert r["damage"] == approx(sum(ph["damage"] for ph in r["phases"]), 1e-4)
    else:
        partial = s["target_life"] - r["target_life_remaining"] if r["target_engaged"] else 0.0
        assert r["damage"] == approx(r["packs_killed"] * s["target_life"] + partial, 1e-3)
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)
    if "basic_attack_uses" in r:
        assert r["basic_attack_damage"] <= r["hit_damage"] + 1e-6
        assert r["basic_attack_damage"] <= r["basic_attack_uses"] * p["basic_attack"]["hit"] + 1e-6
        assert r["basic_attack_mana_leech_gained"] <= r["mana_leech_gained"] + 1e-6
        assert r["basic_attack_life_leech_gained"] <= r["life_leech_gained"] + 1e-6
        assert r["basic_attack_started"] - r["basic_attack_uses"] - r["basic_attack_cancelled"] in (0, 1)
        if r["trace"] and not r["trace_dropped"]:
            assert len(events(r, "basic_attack")) == r["basic_attack_uses"]
    json.dumps(r)


# ----- off by default ----------------------------------------------------------


def test_time_fields_gain_basic_attack_seconds_last():
    assert TIME_FIELDS[-1] == "basic_attack_seconds"
    assert TIME_FIELDS[:-1][-1] == "stalled_seconds"


@pytest.mark.parametrize("use", [None, False])
def test_disabled_or_absent_keeps_prior_behaviour(use):
    p = profile(mana_cost=50.0, mana_regen=10.0, cooldown=2.0)
    s = scenario(seconds=20.0)
    base = simulate(p, s, trace_limit=100)
    extra = {} if use is None else {"use_basic_attack": use}
    with_block = simulate(dict(p, basic_attack=basic()), dict(s, **extra), trace_limit=100)
    # A present block is ignored (not even validated) while the scenario leaves the basic attack off.
    ignored = simulate(dict(p, basic_attack={"skill": ""}), dict(s, **extra), trace_limit=100)
    assert base == with_block == ignored
    assert base["basic_attack_seconds"] == 0.0
    assert not any(k.startswith("basic_attack_") and k != "basic_attack_seconds" for k in base)
    assert not events(base, "basic_attack")
    assert not set(BASIC_ATTACK_ASSUMPTIONS) & set(base["assumptions"])
    assert base["mana_wait_seconds"] > 0 and base["cooldown_wait_seconds"] > 0


# ----- resources -----------------------------------------------------------------


def test_mana_gap_is_filled_with_basic_attacks_not_mana_wait():
    p = profile(mana_cost=50.0, mana_regen=10.0, basic_attack=basic())
    s = scenario(seconds=6.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # 0-1 main, 1-2 main (mana 10 left, +10 regen = 20), 2-5 six basics while mana climbs to 50, 5-6 main.
    assert r["outcome"] == "timeout"
    assert r["main_uses"] == 3 and r["main_uses_started"] == 3
    assert r["basic_attack_uses"] == 6 and r["basic_attack_started"] == 6 and r["basic_attack_cancelled"] == 0
    assert r["basic_attack_damage"] == approx(120.0)
    assert r["hit_damage"] == approx(300.0 + 120.0) and r["damage"] == approx(420.0)
    assert r["basic_attack_seconds"] == approx(3.0)
    assert r["main_action_seconds"] == approx(3.0)
    assert r["mana_wait_seconds"] == 0.0 and r["cooldown_wait_seconds"] == 0.0
    assert r["mana_spent"] == approx(150.0)
    assert [e["t"] for e in events(r, "main")] == approx([1.0, 2.0, 6.0])
    assert [e["t"] for e in events(r, "basic_attack")] == approx([2.5, 3.0, 3.5, 4.0, 4.5, 5.0])
    assert r["basic_attack_skill"] == "Mace Strike"
    assert list(BASIC_ATTACK_ASSUMPTIONS) == r["assumptions"][-len(BASIC_ATTACK_ASSUMPTIONS):]
    assert_reconciled(r, p, s)


def test_basic_attack_leech_is_its_own_and_counted_once():
    p = profile(mana_cost=50.0, mana_leech=4.0, life=500.0, basic_attack=basic(mana_leech=20.0, life_leech=6.0))
    s = scenario(seconds=4.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # Main leech 4/s x 1 s per main; basic leech 20/s x 0.5 s = 10 mana per basic, life already full.
    # 0-1 main (100-50+4=54), 1-2 main (54-50+4=8), then basics: 18, 28, 38, 48, 58 -> main at 4.5 (past 4 s).
    assert r["main_uses"] == 2
    assert r["basic_attack_uses"] == 4
    assert r["basic_attack_mana_leech_gained"] == approx(40.0)
    assert r["mana_leech_gained"] == approx(8.0 + 40.0)
    assert r["basic_attack_life_leech_gained"] == 0.0  # capped: life is full
    assert r["end_mana"] == approx(48.0)
    assert_reconciled(r, p, s)


def test_basic_life_leech_heals_up_to_the_maximum():
    p = profile(mana_cost=100.0, life=1000.0, basic_attack=basic(life_leech=100.0))
    s = scenario(seconds=3.0, target_life=10_000.0, incoming_hit=300.0, incoming_interval=1.0,
                 use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # Hits of 300 at 1, 2 and 3; basics heal 50 each (two per second) until life is back at 1000.
    assert r["basic_attack_life_leech_gained"] == approx(r["life_leech_gained"])
    assert r["basic_attack_life_leech_gained"] == approx(200.0)
    assert r["end_life"] == approx(1000.0 - 900.0 + 200.0)
    assert_reconciled(r, p, s)


def test_unaffordable_main_basic_attacks_to_the_kill_without_stall():
    p = profile(mana_cost=500.0, basic_attack=basic(hit=50.0))
    s = scenario(seconds=60.0, target_life=1000.0, use_basic_attack=True)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["main_uses"] == 0 and r["basic_attack_uses"] == 20
    assert r["elapsed_seconds"] == approx(10.0)
    assert r["stall_reason"] is None and r["mana_wait_seconds"] == 0.0
    off = simulate(p, dict(s, use_basic_attack=False))
    assert off["outcome"] == "timeout" and off["stall_reason"] == "mana"
    assert_reconciled(r, p, s)


def test_flask_is_drunk_before_a_basic_attack_is_considered():
    flask = dict(charges=100.0, capacity=100.0, cost=10.0, recovery=100.0, seconds=0.0)
    p = profile(mana_cost=60.0, mana_flask=flask, basic_attack=basic())
    s = scenario(seconds=5.0, target_life=10_000.0, use_flasks=True, use_basic_attack=True)
    r = simulate(p, s)
    assert r["basic_attack_uses"] == 0 and r["basic_attack_started"] == 0
    assert r["main_uses"] == 5 and r["mana_flask_uses"] >= 1
    assert r["basic_attack_seconds"] == 0.0
    dry = simulate(p, dict(s, use_flasks=False))
    assert dry["main_uses"] == 1 and dry["basic_attack_uses"] == 8
    assert_reconciled(r, p, s)
    assert_reconciled(dry, p, s)


def test_life_cost_block_does_not_trigger_a_basic_attack():
    p = profile(life=100.0, life_cost=60.0, life_regen=10.0, basic_attack=basic())
    s = scenario(seconds=10.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s)
    assert r["basic_attack_uses"] == 0
    assert r["life_wait_seconds"] > 0
    assert r == simulate(p, dict(s, use_basic_attack=False)) | {
        k: r[k] for k in r if k.startswith("basic_attack_") or k == "assumptions"}


# ----- cooldown gaps ------------------------------------------------------------


def test_cooldown_gap_basic_attacks_and_mid_swing_delay():
    p = profile(cooldown=2.5, basic_attack=basic(hit=10.0, action_seconds=0.6))
    s = scenario(seconds=6.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # Main at 0; basics 1-1.6-2.2-2.8 (the third runs past the 2.5 s cooldown); main at 2.8; basics 3.8-5.6;
    # main at 5.6 is still in progress at the time limit.
    starts = [round(e["t"] - 0.6, 6) for e in events(r, "basic_attack")]
    assert starts == approx([1.0, 1.6, 2.2, 3.8, 4.4, 5.0])
    assert [e["t"] for e in events(r, "main")] == approx([1.0, 3.8])
    assert r["main_uses"] == 2 and r["main_uses_started"] == 3
    assert r["basic_attack_uses"] == 6
    assert r["main_action_seconds"] == approx(2.4)
    assert r["basic_attack_seconds"] == approx(3.6)
    assert r["cooldown_wait_seconds"] == 0.0
    assert r["outcome"] == "timeout" and r["stall_reason"] is None
    assert_reconciled(r, p, s)


def test_basic_attack_never_resets_or_starts_the_main_cooldown():
    p = profile(cooldown=3.0, basic_attack=basic(action_seconds=1.0))
    s = scenario(seconds=9.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # main 0-1, basics 1-2, 2-3, main 3-4, basics 4-5, 5-6, main 6-7, basics 7-8, 8-9.
    assert [e["t"] for e in events(r, "main")] == approx([1.0, 4.0, 7.0])
    assert r["basic_attack_uses"] == 6
    assert_reconciled(r, p, s)


# ----- windows and dodges -------------------------------------------------------


def test_main_that_only_misses_the_window_does_not_trigger_basic():
    p = profile(basic_attack=basic())
    s = scenario(seconds=6.0, target_life=10_000.0, active_seconds=1.5, period_seconds=3.0, use_basic_attack=True)
    r = simulate(p, s)
    on = simulate(p, dict(s, use_basic_attack=False))
    assert r["basic_attack_uses"] == 0 and r["basic_attack_started"] == 0
    assert r["window_wait_seconds"] == approx(on["window_wait_seconds"]) and r["window_wait_seconds"] > 0
    assert r["main_uses"] == on["main_uses"] == 2


def test_basic_attack_must_fit_its_own_window():
    p = profile(mana_cost=100.0, mana_regen=25.0, basic_attack=basic())
    s = scenario(seconds=6.0, target_life=10_000.0, active_seconds=1.5, period_seconds=3.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # main 0-1 (mana 0); basic 1-1.5; movement 1.5-3; basics 3-3.5, 3.5-4 (mana 100); main cannot fit
    # 4-4.5 (window only, no basic); movement 4.5-6.
    assert [round(e["t"] - 0.5, 6) for e in events(r, "basic_attack")] == approx([1.0, 3.0, 3.5])
    assert r["main_uses"] == 1
    assert r["basic_attack_seconds"] == approx(1.5)
    assert r["window_wait_seconds"] == approx(0.5)
    assert r["movement_seconds"] == approx(3.0)
    assert r["mana_wait_seconds"] == 0.0
    assert_reconciled(r, p, s)


def test_basic_attack_longer_than_the_window_is_never_used():
    p = profile(mana_cost=100.0, mana_regen=25.0, basic_attack=basic(action_seconds=2.0))
    s = scenario(seconds=6.0, target_life=10_000.0, active_seconds=1.5, period_seconds=3.0, use_basic_attack=True)
    r = simulate(p, s)
    assert r["basic_attack_uses"] == 0
    assert r["mana_wait_seconds"] > 0
    assert_reconciled(r, p, s)


def test_basic_attack_never_overlaps_a_planned_dodge():
    p = profile(action_seconds=0.5, cooldown=100.0, phys_max_hit=1e9, basic_attack=basic(action_seconds=0.7))
    s = scenario(seconds=5.0, target_life=10_000.0, incoming_hit=1.0, incoming_interval=1.0, dodge_chance=1.0,
                 dodge_seconds=0.2, use_basic_attack=True)
    r = simulate(p, s, trace_limit=500)
    dodges = [e["t"] for e in events(r, "dodge")]
    assert dodges == approx([1.0, 2.0, 3.0, 4.0, 5.0])
    ends = [e["t"] for e in events(r, "basic_attack")]
    # 0.5: a basic would run into the 1.0 dodge, so wait; after each roll (x.2) one basic fits (to x.9).
    assert ends == approx([1.9, 2.9, 3.9, 4.9])
    for end in ends:
        assert not any(end - 0.7 + 1e-9 < d < end - 1e-9 for d in dodges)
    assert r["basic_attack_uses"] == 4
    assert r["dodge_roll_seconds"] == approx(0.8)
    assert r["cooldown_wait_seconds"] == approx(0.5 + 4 * 0.1)
    assert_reconciled(r, p, s)


# ----- death, timeout, kills and phases -----------------------------------------


def test_death_during_a_basic_attack_leaves_it_started_not_completed():
    p = profile(mana_cost=200.0, life=1000.0, basic_attack=basic(action_seconds=0.75))
    s = scenario(seconds=60.0, target_life=10_000.0, incoming_hit=500.0, incoming_interval=1.0,
                 use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # Basics 0-0.75, 0.75-1.5, the hit at 1.0 halves life, the hit at 2.0 kills during the 1.5-2.25 basic.
    assert r["outcome"] == "death" and r["death_cause"] == "incoming_hit"
    assert r["elapsed_seconds"] == approx(2.0)
    assert r["basic_attack_started"] == 3 and r["basic_attack_uses"] == 2 and r["basic_attack_cancelled"] == 0
    assert r["basic_attack_seconds"] == approx(2.0)
    assert r["basic_attack_damage"] == approx(40.0)
    assert_reconciled(r, p, s)


def test_timeout_during_a_basic_attack():
    p = profile(mana_cost=200.0, basic_attack=basic(action_seconds=0.75))
    s = scenario(seconds=2.0, target_life=10_000.0, use_basic_attack=True)
    r = simulate(p, s, trace_limit=50)
    assert r["outcome"] == "timeout" and r["stall_reason"] is None
    assert r["basic_attack_started"] == 3 and r["basic_attack_uses"] == 2
    assert r["basic_attack_seconds"] == approx(2.0)
    assert r["damage"] == approx(40.0)
    assert r["trace"][-1]["event"] == "timeout"
    assert_reconciled(r, p, s)


def test_basic_attack_kills_packs_without_overkill_and_travel_resets():
    p = profile(mana_cost=500.0, basic_attack=basic(hit=30.0, action_seconds=0.5))
    s = scenario(kind="mapping", seconds=60.0, target_life=100.0, packs=2, travel_seconds=1.0,
                 use_basic_attack=True)
    r = simulate(p, s, trace_limit=200)
    # Four basics per pack (30, 60, 90, 100 with 20 overkill), travel 1 s between packs.
    assert r["outcome"] == "kill" and r["packs_killed"] == 2
    assert r["basic_attack_uses"] == 8
    assert r["basic_attack_damage"] == approx(200.0) and r["overkill_damage"] == approx(40.0)
    assert r["elapsed_seconds"] == approx(5.0) and r["travel_seconds"] == approx(1.0)
    kills = events(r, "kill")
    assert [k["source"] for k in kills] == ["hit", "hit"] and [k["t"] for k in kills] == approx([2.0, 5.0])
    assert_reconciled(r, p, s)


def test_basic_attack_breaks_a_phase_and_the_next_phase_starts_fresh():
    p = profile(mana_cost=500.0, basic_attack=basic(hit=50.0, action_seconds=0.5))
    s = scenario(seconds=60.0, target_life=300.0, use_basic_attack=True,
                 phases=[{"life": 100.0, "pause_after": 2.0}, {"life": 200.0}])
    r = simulate(p, s, trace_limit=200)
    assert r["outcome"] == "kill"
    assert [ph["status"] for ph in r["phases"]] == ["broken", "killed"]
    assert [ph["ended_by"] for ph in r["phases"]] == ["hit", "hit"]
    assert r["phase_wait_seconds"] == approx(2.0)
    assert r["basic_attack_uses"] == 6 and r["basic_attack_damage"] == approx(300.0)
    assert r["elapsed_seconds"] == approx(1.0 + 2.0 + 2.0)
    assert_reconciled(r, p, s)


def test_retrying_a_blocked_swing_does_not_hide_an_unaffordable_main():
    p = profile(mana_cost=500, basic_attack=basic(action_seconds=0.9))
    s = scenario(seconds=5, use_basic_attack=True, incoming_hit=10, incoming_interval=0.45,
                 dodge_chance=1, dodge_seconds=0.2)
    result = simulate(p, s)
    assert result["stall_reason"] == "mana"
    assert result["basic_attack_started"] == result["main_uses"] == 0
    assert_reconciled(result, p, s)


@pytest.mark.parametrize("swing_hit", [25.0, 73.0])
def test_mixed_main_and_basic_kill_reconciles_and_is_deterministic(swing_hit):
    p = profile(mana_cost=40.0, mana_regen=5.0, cooldown=1.5, mana_leech=2.0,
                basic_attack=basic(hit=swing_hit, action_seconds=0.4, mana_leech=10.0, life_leech=1.0))
    s = scenario(kind="mapping", seconds=120.0, target_life=700.0, packs=3, travel_seconds=0.5,
                 incoming_hit=50.0, incoming_interval=1.3, dodge_chance=0.4, dodge_seconds=0.3,
                 use_basic_attack=True)
    a = simulate(p, s, seed=7, trace_limit=1000)
    b = simulate(p, s, seed=7, trace_limit=1000)
    assert a == b
    assert a["outcome"] == "kill" and a["basic_attack_uses"] > 0 and a["main_uses"] > 0
    assert a["damage"] == approx(2100.0, 1e-4)
    assert not a["trace_dropped"]
    assert a["basic_attack_damage"] == approx(sum(e["dealt"] for e in events(a, "basic_attack")))
    raw_damage = a["basic_attack_uses"] * swing_hit + a["main_uses"] * p["hit"]
    assert raw_damage == approx(a["hit_damage"] + a["overkill_damage"], 1e-4)
    assert_reconciled(a, p, s)


# ----- validation ---------------------------------------------------------------


def run(p=None, s=None):
    return simulate(p or profile(basic_attack=basic()), dict(scenario(use_basic_attack=True), **(s or {})))


def test_missing_block_is_refused():
    with pytest.raises(ValueError, match="basic_attack object"):
        simulate(profile(), scenario(use_basic_attack=True))
    with pytest.raises(ValueError, match="basic_attack object"):
        simulate(profile(basic_attack=[1]), scenario(use_basic_attack=True))


@pytest.mark.parametrize("value", [1, 0, "true", "false", 1.0])
def test_use_basic_attack_must_be_boolean(value):
    with pytest.raises(ValueError, match="use_basic_attack must be true or false"):
        simulate(profile(basic_attack=basic()), scenario(use_basic_attack=value))


@pytest.mark.parametrize("block", [
    {k: v for k, v in basic().items() if k != "life_leech"},
    dict(basic(), extra=1),
    {},
])
def test_exact_field_set_is_required(block):
    with pytest.raises(ValueError, match="exactly the fields"):
        run(profile(basic_attack=block))


@pytest.mark.parametrize("field,value,match", [
    ("skill", "", "skill must be a non-empty string"),
    ("skill", "   ", "skill must be a non-empty string"),
    ("skill", 5, "skill must be a non-empty string"),
    ("hit", 0.0, "hit must be a finite positive"),
    ("hit", -1.0, "hit must be a finite positive"),
    ("hit", math.inf, "hit must be a finite positive"),
    ("hit", math.nan, "hit must be a finite positive"),
    ("hit", True, "hit must be a finite positive"),
    ("hit", "20", "hit must be a finite positive"),
    ("action_seconds", 0.0, "action_seconds must be a finite positive"),
    ("action_seconds", math.inf, "action_seconds must be a finite positive"),
    ("action_seconds", None, "action_seconds must be a finite positive"),
    ("mana_leech", -0.1, "mana_leech must be a finite non-negative"),
    ("life_leech", math.nan, "life_leech must be a finite non-negative"),
    ("hit", 10**400, "hit must be a finite positive"),
    ("life_leech", False, "life_leech must be a finite non-negative"),
])
def test_invalid_field_values_are_refused(field, value, match):
    with pytest.raises(ValueError, match=match):
        run(profile(basic_attack=basic(**{field: value})))


def test_tiny_action_seconds_is_clamped_and_reported():
    r = run(profile(mana_cost=500.0, basic_attack=basic(action_seconds=1e-6, hit=1.0)), {"seconds": 0.01})
    assert "basic_attack.action_seconds" in r["clamped_inputs"]
    assert r["basic_attack_uses"] == 10


@pytest.mark.parametrize("extra,name", [
    ({"combo": {"shock_chance": 0.5, "builder_seconds": 0.5, "extra_hit": 10.0, "shock_seconds": 2.0}}, "combo"),
    ({"curse": {"action_seconds": 0.5, "seconds": 5.0}}, "curse"),
    ({"sigil": {"action_seconds": 0.5, "seconds": 5.0, "multipliers": [1.1]}}, "sigil"),
    ({"channel": {"ramp": [{"seconds": 0, "hit": 10.0, "dot_dps": 0.0}], "max_fuel_seconds": 5.0}}, "channel"),
    ({"poison": {"seconds": 2.0, "hands": [{"hit_chance": 1.0, "hit": 10.0}]}}, "poison"),
    ({"dot_dps": 50.0, "dot_seconds": 4.0}, "damage over time"),
])
def test_non_standalone_profiles_are_refused(extra, name):
    with pytest.raises(ValueError, match=f"standalone direct-damage main skills only, not {name}"):
        run(profile(basic_attack=basic(), **extra))
    # The same profiles still run when the basic attack is off.
    simulate(profile(basic_attack=basic(), **extra), scenario(seconds=2.0))


def test_main_without_direct_damage_is_refused():
    with pytest.raises(ValueError, match="hit > 0"):
        run(profile(hit=0.0, basic_attack=basic()))
