"""Opt-in voluntary mana pacing (pace_main_by_mana) of the main skill, filled with basic attacks."""

from __future__ import annotations

import json
import math

import pytest

from poe2_mcp.encounter import (
    BASIC_ATTACK_ASSUMPTIONS, PACE_ASSUMPTIONS, PACE_TIME_FIELD, TIME_FIELDS, simulate,
)


def profile(**kw):
    base = dict(
        skill="Slam", hit=100.0, action_seconds=1.0, mana_cost=50.0, life_cost=0.0, mana=200.0, life=1000.0,
        energy_shield=0.0, mana_regen=10.0, life_regen=0.0, mana_leech=0.0, life_leech=0.0, phys_max_hit=1000.0,
        block_chance=0.0, basic_attack=basic(),
    )
    base.update(kw)
    return base


def basic(**kw):
    base = dict(skill="Mace Strike", hit=20.0, action_seconds=0.5, mana_leech=0.0, life_leech=0.0)
    base.update(kw)
    return base


def scenario(**kw):
    base = dict(
        kind="boss", seconds=30.0, target_life=100_000.0, packs=1, kills_per_pack=1, travel_seconds=0.0,
        active_seconds=0.0, period_seconds=0.0, incoming_hit=0.0, incoming_interval=1.0, dodge_chance=0.0,
        dodge_seconds=0.0, use_flasks=False, use_curse=False, life_threshold=0.5, mana_threshold=0.5,
        use_basic_attack=True, pace_main_by_mana=True,
    )
    base.update(kw)
    return base


def approx(x, tol=1e-6):
    return pytest.approx(x, abs=tol)


def events(r, name):
    return [e for e in r["trace"] if e["event"] == name]


def main_starts(r, p):
    """Start times of completed main uses (trace entries are written on completion)."""
    return [round(e["t"] - p["action_seconds"], 6) for e in events(r, "main")]


def basic_spans(r, p):
    span = p["basic_attack"]["action_seconds"]
    return [(round(e["t"] - span, 6), e["t"]) for e in events(r, "basic_attack")]


def time_total(r):
    return sum(r[f] for f in TIME_FIELDS) + r.get(PACE_TIME_FIELD, 0.0)


def assert_reconciled(r, p, s):
    start_mana = s.get("start_mana", p["mana"])
    assert r["end_mana"] == approx(
        start_mana + r["mana_regen_gained"] + r["mana_leech_gained"] + r["mana_flask_gained"] - r["mana_spent"], 1e-4)
    assert r["end_life"] == approx(
        p["life"] + r["life_regen_gained"] + r["life_leech_gained"] + r["life_flask_gained"] - r["life_spent"]
        - r["life_damage_taken"], 1e-4)
    assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"], 1e-4)
    assert time_total(r) == approx(r["elapsed_seconds"], 1e-4)
    # Real costs are unchanged: every started main paid its full mana and life cost.
    assert r["mana_spent"] == approx(r["main_uses_started"] * p["mana_cost"], 1e-4)
    assert r["life_spent"] == approx(r["main_uses_started"] * p["life_cost"], 1e-4)
    if s.get("pace_main_by_mana"):
        mp = r["mana_pacing"]
        assert mp["spacing_seconds"] == approx(p["mana_cost"] / p["mana_regen"])
        assert mp["pace_wait_seconds"] == r[PACE_TIME_FIELD]
        assert mp["basic_attacks_started_only_for_pacing"] <= mp["basic_attacks_started_while_paced"]
        assert mp["basic_attacks_started_while_paced"] <= r["basic_attack_started"]
        assert mp["main_starts_delayed"] <= r["main_uses_started"]
        assert set(PACE_ASSUMPTIONS) <= set(r["assumptions"])
    json.dumps(r)


def assert_spaced(r, p, spacing):
    starts = main_starts(r, p)
    for a, b in zip(starts, starts[1:]):
        assert b - a >= spacing - 1e-6
    return starts


# ----- off by default ----------------------------------------------------------


@pytest.mark.parametrize("extra", [
    {},
    {"active_seconds": 1.5, "period_seconds": 3.0},
    {"use_flasks": True},
    {"incoming_hit": 5.0, "incoming_interval": 0.7, "dodge_chance": 0.5, "dodge_seconds": 0.2},
    {"kind": "mapping", "target_life": 300.0, "packs": 3, "travel_seconds": 2.0},
    {"target_life": 600.0, "phases": [{"life": 200.0, "pause_after": 2.0}, {"life": 400.0}]},
])
@pytest.mark.parametrize("use_basic", [False, True])
def test_disabled_or_absent_is_exactly_the_prior_output(extra, use_basic):
    flask = dict(charges=60.0, capacity=60.0, cost=20.0, recovery=80.0, seconds=0.0)
    p = profile(cooldown=1.5, mana_flask=flask)
    s = scenario(**extra, use_basic_attack=use_basic)
    del s["pace_main_by_mana"]
    base = simulate(p, s, seed=3, trace_limit=500)
    off = simulate(p, dict(s, pace_main_by_mana=False), seed=3, trace_limit=500)
    # Disabled pacing reads and validates nothing: a profile it would refuse is still accepted.
    unread = simulate(dict(p, mana_regen=0.0), dict(s, pace_main_by_mana=False), seed=3, trace_limit=500)
    assert base == off
    assert unread == simulate(dict(p, mana_regen=0.0), s, seed=3, trace_limit=500)
    for r in (base, off):
        assert PACE_TIME_FIELD not in r and "mana_pacing" not in r
        assert not any(k.startswith("pace") or "pacing" in k for k in r)
        assert not set(PACE_ASSUMPTIONS) & set(r["assumptions"])
        assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)


# ----- validation ---------------------------------------------------------------


@pytest.mark.parametrize("value", [None, 1, 0, "true", "false", 1.0, [], {}])
def test_pace_flag_must_be_boolean(value):
    with pytest.raises(ValueError, match="pace_main_by_mana must be true or false"):
        simulate(profile(), scenario(pace_main_by_mana=value))


@pytest.mark.parametrize("basic_on", [None, False])
def test_pacing_needs_the_basic_attack(basic_on):
    s = scenario()
    if basic_on is None:
        del s["use_basic_attack"]
    else:
        s["use_basic_attack"] = basic_on
    with pytest.raises(ValueError, match="needs use_basic_attack true"):
        simulate(profile(), s)


def test_pacing_needs_a_valid_basic_block():
    with pytest.raises(ValueError, match="basic_attack"):
        simulate(profile(basic_attack=basic(hit=0.0)), scenario())
    p = profile()
    del p["basic_attack"]
    with pytest.raises(ValueError, match="basic_attack"):
        simulate(p, scenario())


@pytest.mark.parametrize("cost", [0.0, -5.0, math.nan, math.inf])
def test_pacing_needs_positive_finite_main_mana_cost(cost):
    with pytest.raises(ValueError, match="mana_cost"):
        simulate(profile(mana_cost=cost), scenario())


@pytest.mark.parametrize("regen", [0.0, -1.0, math.nan, math.inf, -math.inf])
def test_pacing_needs_positive_finite_passive_regen(regen):
    with pytest.raises(ValueError, match="mana_regen"):
        simulate(profile(mana_regen=regen), scenario())


@pytest.mark.parametrize("cost, regen", [(1e308, 1e-10), (1.0, 5e-324)])
def test_unrepresentable_spacing_is_refused(cost, regen):
    with pytest.raises(ValueError, match="spacing"):
        simulate(profile(mana_cost=cost, mana=max(cost, 200.0), mana_regen=regen), scenario())


def test_pacing_keeps_the_basic_attack_refusals():
    with pytest.raises(ValueError, match="standalone"):
        simulate(profile(dot_dps=5.0, dot_seconds=2.0), scenario())


# ----- spacing ------------------------------------------------------------------


def test_main_starts_are_spaced_by_cost_over_regen_and_gaps_are_basic_attacks():
    p, s = profile(), scenario(seconds=30.0)
    r = simulate(p, s, trace_limit=500)
    free = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=500)
    # 50 mana / 10 per second = 5 s; main 0-1, ten 0.5 s basics 1-5 fill the floor exactly; repeat.
    assert r["mana_pacing"]["spacing_seconds"] == approx(5.0)
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0, 15.0, 20.0, 25.0])
    assert main_starts(free, p)[:4] == approx([0.0, 1.0, 2.0, 3.0])  # unpaced, the pool is spent first
    assert r["main_uses"] == 6 and r["basic_attack_uses"] == 48
    assert r["main_action_seconds"] == approx(6.0) and r["basic_attack_seconds"] == approx(24.0)
    # No voluntary idle while a swing fits, and the floor is never reported as a real shortage.
    assert r[PACE_TIME_FIELD] == 0.0
    assert r["mana_wait_seconds"] == r["cooldown_wait_seconds"] == r["stalled_seconds"] == 0.0
    mp = r["mana_pacing"]
    assert mp["main_starts_delayed"] == 5
    assert mp["basic_attacks_started_while_paced"] == mp["basic_attacks_started_only_for_pacing"] == 48
    assert mp["initial_delay_seconds"] == 0.0 and mp["next_main_allowed_seconds"] == approx(30.0)
    # Mana never runs low: one cost per spacing is exactly what regeneration returns.
    assert r["min_mana"] == approx(150.0)
    assert r["outcome"] == "timeout" and r["stall_reason"] is None
    assert_reconciled(r, p, s)
    assert_reconciled(free, p, dict(s, pace_main_by_mana=False))


def test_first_main_is_not_delayed():
    p, s = profile(), scenario(seconds=0.5)
    r = simulate(p, s, trace_limit=50)
    assert r["main_uses_started"] == 1 and r["basic_attack_started"] == 0
    assert r["main_action_seconds"] == approx(0.5)
    assert r["mana_pacing"]["next_main_allowed_seconds"] == approx(5.0)
    assert_reconciled(r, p, s)


def test_committed_swing_may_push_main_past_the_floor_never_before_it():
    p = profile(basic_attack=basic(action_seconds=1.5))
    s = scenario(seconds=12.0)
    r = simulate(p, s, trace_limit=200)
    # main 0-1; basics 1-2.5, 2.5-4, 4-5.5 (the floor clears at 5 mid-swing); main 5.5-6.5 (floor now 10.5);
    # basics 6.5-8, 8-9.5, 9.5-11 (clears mid-swing again); main 11-12.
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.5, 11.0])
    assert [a for a, _ in basic_spans(r, p)] == approx([1.0, 2.5, 4.0, 6.5, 8.0, 9.5])
    assert r[PACE_TIME_FIELD] == 0.0 and r["stalled_seconds"] == 0.0
    assert r["main_action_seconds"] + r["basic_attack_seconds"] == approx(r["elapsed_seconds"])
    assert r["mana_pacing"]["next_main_allowed_seconds"] == approx(16.0)
    assert_reconciled(r, p, s)


def test_tiny_spacing_changes_nothing_for_an_affordable_spam():
    # Spacing 0.1 s is below the 1 s main use, so the floor never binds and nothing differs but the report.
    p = profile(mana_cost=1.0, mana_regen=10.0)
    s = scenario(seconds=10.0)
    r = simulate(p, s, trace_limit=200)
    free = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=200)
    assert r["mana_pacing"]["spacing_seconds"] == approx(0.1)
    shared = {k: v for k, v in r.items() if k not in (PACE_TIME_FIELD, "mana_pacing", "assumptions")}
    assert shared == {k: v for k, v in free.items() if k != "assumptions"}
    assert r["mana_pacing"]["main_starts_delayed"] == 0
    assert r["mana_pacing"]["basic_attacks_started_while_paced"] == 0
    assert_reconciled(r, p, s)


# ----- the floor never accelerates or replaces real blocks --------------------


def test_longer_real_cooldown_binds_and_pacing_changes_nothing():
    p = profile(cooldown=8.0)
    s = scenario(seconds=30.0)
    r = simulate(p, s, trace_limit=500)
    free = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=500)
    assert main_starts(r, p) == main_starts(free, p) == approx([0.0, 8.0, 16.0, 24.0])
    for f in TIME_FIELDS + ("damage", "main_uses", "basic_attack_uses", "mana_spent", "end_mana"):
        assert r[f] == free[f]
    mp = r["mana_pacing"]
    assert mp["main_starts_delayed"] == 0  # the cooldown, not the floor, held every start
    assert mp["basic_attacks_started_only_for_pacing"] == 0
    assert mp["basic_attacks_started_while_paced"] > 0
    assert r[PACE_TIME_FIELD] == 0.0
    assert_reconciled(r, p, s)


def test_cooldown_swing_that_outlasts_pacing_does_not_count_as_a_delayed_start():
    p = profile(mana_cost=12, mana_regen=10, cooldown=1.1)
    s = scenario(seconds=12)
    paced = simulate(p, s, trace_limit=100)
    ordinary = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=100)
    assert main_starts(paced, p) == main_starts(ordinary, p) == [i * 1.5 for i in range(8)]
    assert paced["mana_pacing"]["main_starts_delayed"] == 0
    assert paced["mana_pacing"]["basic_attacks_started_only_for_pacing"] == 0


def test_shorter_real_cooldown_is_extended_by_the_floor_only():
    p = profile(cooldown=3.0)
    s = scenario(seconds=20.0)
    r = simulate(p, s, trace_limit=500)
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0, 15.0])
    mp = r["mana_pacing"]
    assert mp["main_starts_delayed"] == 3
    # Every gap swing (1-5, 6-10, 11-15, 16-20) is while paced; only those after the cooldown (3-5 etc.) exist
    # because of pacing alone.
    assert mp["basic_attacks_started_while_paced"] == 32
    assert mp["basic_attacks_started_only_for_pacing"] == 16
    assert r["cooldown_wait_seconds"] == 0.0 and r[PACE_TIME_FIELD] == 0.0
    assert_reconciled(r, p, s)


def test_starting_mana_shortage_stays_a_real_mana_block():
    p, s = profile(), scenario(seconds=12.0, start_mana=0.0)
    r = simulate(p, s, trace_limit=200)
    # No main until 50 mana at 5 s (filled with basics, no pacing yet: the first main is never paced). That main
    # empties the pool, which refills exactly when the floor clears at 10 s, so the real mana block holds it.
    assert assert_spaced(r, p, 5.0) == approx([5.0, 10.0])
    mp = r["mana_pacing"]
    assert mp["main_starts_delayed"] == 0
    # 6-10 and 11-12 swings are paced too, but each is also a real mana block.
    assert mp["basic_attacks_started_while_paced"] == 10 and mp["basic_attacks_started_only_for_pacing"] == 0
    assert r["basic_attack_started"] == 20
    assert_reconciled(r, p, s)


# ----- when the basic attack cannot fit ----------------------------------------


def window_case(**kw):
    # Windows of 4.9 s every 5 s; a 6 s basic never fits one, so a held main idles.
    p = profile(basic_attack=basic(action_seconds=6.0))
    s = scenario(seconds=20.0, active_seconds=4.9, period_seconds=5.0, **kw)
    return p, s


def test_idle_held_by_the_floor_is_pace_wait_and_reconciles():
    p, s = window_case()
    r = simulate(p, s, trace_limit=200)
    free = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=200)
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0, 15.0])
    assert r["basic_attack_started"] == 0
    assert r[PACE_TIME_FIELD] == approx(4 * 3.9)
    assert r["mana_pacing"]["pace_wait_seconds"] == r[PACE_TIME_FIELD]
    assert r["movement_seconds"] == approx(4 * 0.1)
    assert r["mana_wait_seconds"] == r["cooldown_wait_seconds"] == r["window_wait_seconds"] == 0.0
    assert sum(r[f] for f in TIME_FIELDS) + r[PACE_TIME_FIELD] == approx(r["elapsed_seconds"])
    assert r["mana_pacing"]["main_starts_delayed"] == 3
    # Unpaced, the same windows spend the pool four mains at a time.
    assert len(main_starts(free, p)) > len(main_starts(r, p))
    assert_reconciled(r, p, s)


def test_equal_real_mana_block_is_named_mana_wait_not_pace_wait():
    p, s = window_case(start_mana=50.0)
    r = simulate(p, s, trace_limit=200)
    # Each main empties the pool, which refills exactly when the floor clears: the real block names the wait.
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0, 15.0])
    assert r[PACE_TIME_FIELD] == 0.0
    assert r["mana_wait_seconds"] == approx(4 * 3.9)
    assert r["mana_pacing"]["main_starts_delayed"] == 0
    assert_reconciled(r, p, s)


def test_basic_never_crosses_a_window_or_a_dodge_while_paced():
    p = profile(basic_attack=basic(action_seconds=0.7), phys_max_hit=1e9)
    s = scenario(seconds=30.0, active_seconds=3.0, period_seconds=4.0, incoming_hit=1.0, incoming_interval=1.3,
                 dodge_chance=1.0, dodge_seconds=0.25)
    r = simulate(p, s, trace_limit=2000)
    assert not r["trace_dropped"]
    dodges = [(e["t"], e["t"] + 0.25) for e in events(r, "dodge")]
    assert dodges
    spans = basic_spans(r, p) + [(a, a + p["action_seconds"]) for a in main_starts(r, p)]
    for a, b in spans:
        k = math.floor((a + 1e-9) / 4.0)
        assert b <= k * 4.0 + 3.0 + 1e-6  # inside the window it started in
        assert not any(d0 < b - 1e-9 and a + 1e-9 < d1 for d0, d1 in dodges)
    assert_spaced(r, p, 5.0)
    assert r[PACE_TIME_FIELD] > 0  # gaps before a dodge that a 0.7 s swing cannot fill
    assert r["mana_wait_seconds"] == 0.0 and r["cooldown_wait_seconds"] == 0.0
    assert_reconciled(r, p, s)


# ----- transitions --------------------------------------------------------------


def test_timer_runs_through_kills_and_travel():
    p = profile(hit=300.0)
    s = scenario(kind="mapping", seconds=60.0, target_life=300.0, packs=3, travel_seconds=2.0)
    r = simulate(p, s, trace_limit=200)
    # Each main kills a pack at its end; travel 2 s; the floor (not reset by the kill) holds the next main to 5 s,
    # and the 3-5 gap after engaging is filled with basics.
    assert r["outcome"] == "kill" and r["packs_killed"] == 3
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0])
    assert r["travel_seconds"] == approx(4.0)
    assert r["basic_attack_uses"] == 8 and r["basic_attack_seconds"] == approx(4.0)
    assert r[PACE_TIME_FIELD] == 0.0
    assert_reconciled(r, p, s)


def test_travel_longer_than_the_floor_adds_no_delay():
    p = profile(hit=300.0)
    s = scenario(kind="mapping", seconds=60.0, target_life=300.0, packs=3, travel_seconds=6.0)
    r = simulate(p, s, trace_limit=200)
    free = simulate(p, dict(s, pace_main_by_mana=False), trace_limit=200)
    assert main_starts(r, p) == main_starts(free, p) == approx([0.0, 7.0, 14.0])
    assert r["basic_attack_started"] == 0 and r["mana_pacing"]["main_starts_delayed"] == 0
    assert_reconciled(r, p, s)


def test_timer_runs_through_a_phase_break():
    p = profile(hit=300.0)
    s = scenario(target_life=600.0, phases=[{"life": 300.0, "pause_after": 1.5}, {"life": 300.0}])
    r = simulate(p, s, trace_limit=200)
    # Phase 1 breaks at 1; pause 1-2.5; phase 2 engages at 2.5; basics 2.5-5; main 5-6 kills.
    assert r["outcome"] == "kill"
    assert [ph["status"] for ph in r["phases"]] == ["broken", "killed"]
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0])
    assert r["phase_wait_seconds"] == approx(1.5)
    assert r["basic_attack_uses"] == 5
    assert r["elapsed_seconds"] == approx(6.0)
    assert r[PACE_TIME_FIELD] == 0.0
    assert_reconciled(r, p, s)


# ----- flasks -------------------------------------------------------------------


def test_flasks_still_drink_and_do_not_change_the_spacing():
    flask = dict(charges=60.0, capacity=60.0, cost=20.0, recovery=100.0, seconds=2.0)
    p = profile(mana_flask=flask)
    s = scenario(seconds=20.0, use_flasks=True, start_mana=0.0)
    r = simulate(p, s, trace_limit=500)
    # The empty start drinks at 0; with the flask running the first main is affordable early, then the floor
    # (still 50 / 10 = 5 s, flask recovery ignored) spaces every later start.
    assert r["mana_flask_uses"] >= 1
    assert r["mana_pacing"]["spacing_seconds"] == approx(5.0)
    starts = assert_spaced(r, p, 5.0)
    assert starts[0] < 5.0
    assert r[PACE_TIME_FIELD] == 0.0
    assert_reconciled(r, p, s)


def test_pacing_spares_flask_drinks_that_spam_needs():
    flask = dict(charges=60.0, capacity=60.0, cost=20.0, recovery=100.0, seconds=0.0)
    p = profile(mana_flask=flask)
    s = scenario(seconds=20.0, use_flasks=True)
    r = simulate(p, s)
    free = simulate(p, dict(s, pace_main_by_mana=False))
    assert r["mana_flask_uses"] == 0 < free["mana_flask_uses"]
    assert_reconciled(r, p, s)


# ----- life cost, determinism ---------------------------------------------------


def test_life_and_mana_costs_are_paid_in_full():
    p = profile(life_cost=30.0, life_regen=2.0)
    s = scenario(seconds=20.0)
    r = simulate(p, s, trace_limit=200)
    assert assert_spaced(r, p, 5.0) == approx([0.0, 5.0, 10.0, 15.0])
    assert r["life_spent"] == approx(4 * 30.0) and r["mana_spent"] == approx(4 * 50.0)
    assert_reconciled(r, p, s)


def test_deterministic_and_reports_its_assumptions():
    p = profile()
    s = scenario(incoming_hit=5.0, incoming_interval=0.9, dodge_chance=0.4, dodge_seconds=0.3)
    a, b = simulate(p, s, seed=7, trace_limit=300), simulate(p, s, seed=7, trace_limit=300)
    assert a == b
    assert set(PACE_ASSUMPTIONS) <= set(a["assumptions"])
    assert BASIC_ATTACK_ASSUMPTIONS[1] not in a["assumptions"]
    assert any("voluntary pacing waits" in line for line in a["assumptions"])
    mp = a["mana_pacing"]
    assert mp["enabled"] is True and mp["spacing_basis"] == "main mana_cost / passive mana_regen"
    assert "flask_recovery" in mp["omitted"] and "main_and_basic_leech" in mp["omitted"]
    assert "movement window" in mp["basic_attack_swings_when"] and "dodge" in mp["basic_attack_swings_when"]
    assert_reconciled(a, p, s)
