"""Optional scenario start_life / start_mana: absolute pools at first player control."""

from __future__ import annotations

import json
import math
from contextlib import closing

import pytest

from poe2_mcp.encounter import START_RESOURCE_ASSUMPTIONS, TIME_FIELDS, simulate
from poe2_mcp.encounter_runner import forecast, scenario_inputs
from poe2_mcp.pob_client import PoB2Client


def profile(**kw):
    base = dict(
        skill="Slam", hit=100.0, action_seconds=1.0, mana_cost=0.0, life_cost=0.0, mana=100.0, life=1000.0,
        energy_shield=0.0, mana_regen=0.0, life_regen=0.0, mana_leech=0.0, life_leech=0.0, phys_max_hit=1000.0,
        block_chance=0.0,
    )
    base.update(kw)
    return base


def scenario(**kw):
    base = dict(
        kind="boss", seconds=60.0, target_life=1000.0, packs=1, kills_per_pack=1, travel_seconds=0.0,
        active_seconds=0.0, period_seconds=0.0, incoming_hit=0.0, incoming_interval=1.0, dodge_chance=0.0,
        dodge_seconds=0.0, use_flasks=False, use_curse=False, life_threshold=0.5, mana_threshold=0.5,
    )
    base.update(kw)
    return base


def approx(x, tol=1e-5):
    return pytest.approx(x, abs=tol)


def events(r, name):
    return [e for e in r["trace"] if e["event"] == name]


def assert_conserved(r, p, s):
    """Pools reconcile from the starting values, not the maxima."""
    life0 = p["life"] if s.get("start_life") is None else s["start_life"]
    mana0 = p["mana"] if s.get("start_mana") is None else s["start_mana"]
    assert r["end_mana"] == approx(
        mana0 + r["mana_regen_gained"] + r["mana_leech_gained"] + r["mana_flask_gained"] - r["mana_spent"], 1e-4)
    assert r["end_life"] == approx(
        life0 + r["life_regen_gained"] + r["life_leech_gained"] + r["life_flask_gained"] - r["life_spent"]
        - r["life_damage_taken"], 1e-4)
    assert r["end_energy_shield"] == approx(
        p["energy_shield"] + r.get("energy_shield_recharged", 0.0) - r["energy_shield_damage_taken"], 1e-4)
    if p.get("ward"):
        assert r["end_ward"] == approx(p["ward"] + r["ward_regen_gained"] - r["ward_damage_taken"], 1e-4)
    assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"], 1e-4)
    assert sum(r[f] for f in TIME_FIELDS) == approx(r["elapsed_seconds"], 1e-4)
    for pool in ("mana", "life"):
        spec = p.get(f"{pool}_flask")
        if spec:
            start = min(spec["charges"], spec["capacity"])
            used = r[f"{pool}_flask_uses"] * spec["cost"]
            assert r[f"{pool}_flask_charges"] == approx(start + r[f"{pool}_flask_charges_gained"] - used, 1e-4)
    assert r["min_life"] <= life0 + 1e-9 and r["min_mana"] <= mana0 + 1e-9
    assert 0.0 <= r["end_mana"] <= p["mana"] + 1e-6
    assert r["end_life"] <= p["life"] + 1e-6
    json.dumps(r)


# ----- default shape ------------------------------------------------------------


@pytest.mark.parametrize("extra", [{}, {"start_life": None, "start_mana": None}])
def test_absent_or_none_is_full_and_output_unchanged(extra):
    p, s = profile(mana_cost=10.0, life_regen=-5.0), scenario()
    base = simulate(p, s, trace_limit=50)
    r = simulate(p, scenario(**extra), trace_limit=50)
    assert r == base
    for key in ("start_life", "start_mana", "start_resources"):
        assert key not in r
    assert not events(r, "start")
    assert not set(START_RESOURCE_ASSUMPTIONS) & set(r["assumptions"])


def test_full_values_given_explicitly_match_default_numbers():
    p = profile(mana_cost=10.0, mana_regen=2.0)
    base = simulate(p, scenario())
    r = simulate(p, scenario(start_life=1000.0, start_mana=100))
    for k, v in base.items():
        if k not in ("assumptions", "trace"):
            assert r[k] == v, k
    assert r["start_resources"]["overridden"] == ["start_life", "start_mana"]


# ----- validation ------------------------------------------------------------------


@pytest.mark.parametrize("key,value", [
    ("start_life", 0), ("start_life", 0.0), ("start_life", -1.0), ("start_life", 1000.0001), ("start_life", True),
    ("start_life", "500"), ("start_life", math.nan), ("start_life", math.inf), ("start_life", [500]),
    ("start_mana", -0.1), ("start_mana", 100.5), ("start_mana", False), ("start_mana", math.inf),
    ("start_mana", math.nan), ("start_mana", "10"), ("start_life", 10**400), ("start_life", 1e-9),
])
def test_invalid_values_are_refused_not_clamped(key, value):
    with pytest.raises(ValueError, match=key):
        simulate(profile(), scenario(**{key: value}))


def test_zero_max_life_refuses_any_start_life():
    with pytest.raises(ValueError, match="start_life"):
        simulate(profile(life=0.0), scenario(start_life=1.0))


def test_bounds_accepted_exactly():
    tiny = simulate(profile(), scenario(start_life=1e-6, target_life=100))
    assert tiny["start_life"] == 1e-6 and tiny["outcome"] == "kill"
    with pytest.raises(ValueError, match=r"got 1000\.0001"):
        simulate(profile(), scenario(start_life=1000.0001))
    r = simulate(profile(), scenario(start_life=1000, start_mana=0))
    assert r["start_life"] == 1000.0 and r["start_mana"] == 0.0
    r = simulate(profile(mana=0.0), scenario(start_mana=0.0))
    assert r["start_resources"]["mana_fraction"] is None


# ----- visibility --------------------------------------------------------------------


def test_start_visible_in_trace_output_and_assumptions():
    p, s = profile(mana_cost=10.0), scenario(start_life=400.0, start_mana=35.0, seconds=10.0)
    r = simulate(p, s, trace_limit=20)
    first = r["trace"][0]
    assert first["event"] == "start" and first["t"] == 0.0
    assert first["life"] == 400.0 and first["mana"] == 35.0
    assert first["start_life"] == 400.0 and first["start_mana"] == 35.0
    sr = r["start_resources"]
    assert sr == {
        "life": 400.0, "mana": 35.0, "max_life": 1000.0, "max_mana": 100.0, "life_fraction": 0.4,
        "mana_fraction": 0.35, "overridden": ["start_life", "start_mana"], "applied_at_seconds": 0.0,
        "applied": "once_before_first_engagement",
    }
    assert r["start_life"] == 400.0 and r["start_mana"] == 35.0
    assert set(START_RESOURCE_ASSUMPTIONS) <= set(r["assumptions"])
    assert r["min_life"] == 400.0
    # 35 mana pays three 10-mana uses, then nothing regenerates.
    assert r["main_uses"] == 3 and r["outcome"] == "timeout"
    assert r["end_mana"] == approx(5.0)
    assert_conserved(r, p, s)


def test_only_one_override_reports_only_that_key_and_other_pool_full():
    r = simulate(profile(), scenario(start_life=250.0), trace_limit=5)
    assert r["start_resources"]["overridden"] == ["start_life"]
    assert r["start_mana"] == 100.0 and r["start_life"] == 250.0
    assert r["trace"][0]["mana"] == 100.0


# ----- flasks, costs, degeneration, regeneration ------------------------------------


def test_life_flask_has_priority_at_time_zero():
    flask = dict(charges=60, capacity=60, cost=10, recovery=300, seconds=0.0)
    mflask = dict(charges=60, capacity=60, cost=10, recovery=50, seconds=0.0)
    p = profile(life_flask=flask, mana_flask=mflask, mana_cost=10.0)
    s = scenario(use_flasks=True, start_life=300.0, start_mana=5.0, target_life=100.0)
    r = simulate(p, s, trace_limit=10)
    head = [e for e in r["trace"] if e["event"] != "engage"][:3]
    assert [e["event"] for e in head] == ["start", "life_flask", "mana_flask"]
    assert all(e["t"] == 0.0 for e in head)
    assert head[1]["life"] == 600.0 and head[1]["mana"] == 5.0
    assert head[2]["mana"] == 55.0
    assert events(r, "main")[0]["t"] == approx(1.0)  # the first use starts after both drinks
    assert r["life_flask_uses"] == 1 and r["life_flask_gained"] == approx(300.0)
    assert r["mana_flask_gained"] == approx(50.0 * r["mana_flask_uses"])
    assert_conserved(r, p, s)


def test_full_start_drinks_nothing_at_time_zero():
    flask = dict(charges=60, capacity=60, cost=10, recovery=300, seconds=0.0)
    r = simulate(profile(life_flask=flask), scenario(use_flasks=True, target_life=100.0))
    assert r["life_flask_uses"] == 0


def test_life_cost_and_degeneration_kill_earlier_from_low_start():
    p = profile(life_cost=50.0, life_regen=-10.0)
    s = scenario(start_life=200.0, target_life=10_000.0)
    r = simulate(p, s, trace_limit=100)
    # Each 1 s use costs 50 + 10 degen: after 3 uses life is 20, a 4th 50 cost is refused, degen kills at t=5.
    assert r["main_uses"] == 3
    assert r["outcome"] == "death" and r["death_cause"] == "degeneration"
    assert r["elapsed_seconds"] == approx(5.0)
    assert r["life_spent"] == approx(150.0)
    assert_conserved(r, p, s)


def test_regen_refills_to_max_not_past_it():
    p = profile(life_regen=100.0, mana_regen=10.0)
    s = scenario(start_life=500.0, start_mana=20.0, target_life=1000.0)
    r = simulate(p, s)
    assert r["end_life"] == approx(1000.0) and r["end_mana"] == approx(100.0)
    assert r["life_regen_gained"] == approx(500.0) and r["mana_regen_gained"] == approx(80.0)
    assert_conserved(r, p, s)


def test_mana_wait_from_low_start_with_regen():
    p = profile(mana_cost=20.0, mana_regen=10.0)
    s = scenario(start_mana=0.0, target_life=100.0)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["mana_wait_seconds"] == approx(2.0)
    assert r["elapsed_seconds"] == approx(3.0)
    assert_conserved(r, p, s)


# ----- incoming damage ---------------------------------------------------------------------


def test_hit_scales_with_full_cap_and_kills_reduced_start():
    # phys_max_hit 1000 on a 1000 pool: a 600 hit deals 600. Full life survives it, 500 start life does not.
    p = profile(hit=0.0, phys_max_hit=1000.0)
    full = simulate(p, scenario(incoming_hit=600.0, incoming_interval=1.0, seconds=1.5))
    assert full["outcome"] == "timeout" and full["end_life"] == approx(400.0)
    s = scenario(incoming_hit=600.0, incoming_interval=1.0, seconds=5.0, start_life=500.0)
    r = simulate(p, s)
    assert r["outcome"] == "death" and r["death_cause"] == "incoming_hit"
    assert r["elapsed_seconds"] == approx(1.0)
    assert r["life_damage_taken"] == approx(500.0) and r["overkill_damage_taken"] == approx(100.0)
    assert_conserved(r, p, s)


def test_hit_amount_uses_full_es_and_ward_cap_not_current_life():
    # Pool = 600 life + 200 ES + 200 Ward = 1000 against phys_max_hit 2000: a 1000 hit deals 500.
    p = profile(hit=0.0, life=600.0, energy_shield=200.0, ward=200.0, phys_max_hit=2000.0)
    s = scenario(incoming_hit=1000.0, incoming_interval=1.0, seconds=1.5, start_life=300.0)
    r = simulate(p, s, trace_limit=10)
    hit = events(r, "hit_taken")[0]
    assert hit["damage"] == approx(500.0)
    # ES takes 200, life falls to 1 (299), Ward takes the last 1.
    assert r["energy_shield_damage_taken"] == approx(200.0)
    assert r["life_damage_taken"] == approx(299.0) and r["ward_damage_taken"] == approx(1.0)
    assert r["end_life"] == approx(1.0) and r["outcome"] == "timeout"
    assert r["end_energy_shield"] == approx(0.0)  # ES starts full, unchanged by start_life
    assert_conserved(r, p, s)


# ----- once only ---------------------------------------------------------------------------


def test_start_applied_once_not_on_phase_change():
    p = profile(life_regen=-1.0)
    phases = [{"life": 300.0, "pause_after": 2.0}, {"life": 300.0}]
    s = scenario(start_life=500.0, start_mana=40.0, phases=phases, target_life=600.0)
    r = simulate(p, s, trace_limit=100)
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(8.0)
    assert r["end_life"] == approx(492.0)  # 500 - 8 s of 1/s degeneration, no reset at the phase change
    assert r["end_mana"] == approx(40.0)
    assert len(events(r, "start")) == 1
    assert_conserved(r, p, s)


def test_start_applied_once_not_on_pack_kills():
    p = profile(life_regen=-2.0)
    s = scenario(kind="mapping", packs=3, target_life=200.0, travel_seconds=1.0, start_life=500.0, start_mana=10.0)
    r = simulate(p, s, trace_limit=200)
    assert r["outcome"] == "kill" and r["packs_killed"] == 3
    assert r["end_life"] == approx(500.0 - 2.0 * r["elapsed_seconds"])
    assert r["end_mana"] == approx(10.0)
    assert len(events(r, "start")) == 1
    assert_conserved(r, p, s)


def test_start_above_threshold_but_unable_to_pay_drinks_before_first_attack():
    flask = dict(charges=10, capacity=60, cost=10, recovery=50, seconds=0.0)
    p = profile(mana_flask=flask, mana_cost=75)
    s = scenario(target_life=100, use_flasks=True, mana_threshold=0.35, start_mana=50)
    r = simulate(p, s, trace_limit=10)
    assert events(r, "mana_flask")[0]["t"] == 0
    assert r["mana_flask_charges"] == 0 and r["mana_flask_uses"] == 1
    assert r["outcome"] == "kill" and r["end_mana"] == 25
    disabled = simulate(p, dict(s, use_flasks=False))
    assert disabled["mana_flask_uses"] == 0 and disabled["stall_reason"] == "mana"


def test_flask_charges_and_maxima_untouched():
    flask = dict(charges=30, capacity=60, cost=10, recovery=100, seconds=0.0)
    p = profile(life_flask=flask)
    base = simulate(p, scenario(target_life=100.0, use_flasks=True))
    r = simulate(p, scenario(target_life=100.0, start_life=900.0, use_flasks=True))
    assert r["life_flask_charges"] == base["life_flask_charges"] == 30.0
    assert r["start_resources"]["max_life"] == 1000.0
    assert r["end_life"] == approx(900.0)


def test_deterministic():
    p = profile(hit=0.0, life_regen=5.0)
    s = scenario(incoming_hit=300.0, dodge_chance=0.5, dodge_seconds=0.2, start_life=700.0, start_mana=50.0)
    assert simulate(p, s, seed=3, trace_limit=50) == simulate(p, s, seed=3, trace_limit=50)


@pytest.mark.parametrize("key,bad", [
    ("start_life", 0), ("start_life", False), ("start_life", "5"), ("start_life", 1e-9), ("start_life", 10**400),
    ("start_mana", -1), ("start_mana", True), ("start_mana", math.inf),
])
def test_bad_start_is_refused_before_measurement(key, bad):
    with pytest.raises(ValueError, match=key):
        forecast(None, "unused", {"target_life": 100, key: bad})


def test_unspecified_start_keeps_the_scenario_shape():
    default = scenario_inputs({"target_life": 100})
    assert "start_life" not in default and "start_mana" not in default
    assert default == scenario_inputs(dict(target_life=100, start_life=None, start_mana=None))


def test_live_start_uses_measured_pools_and_leaves_the_source_unchanged():
    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Witch", level=70)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Spark"}], set_as_main=True)
        base = dict(target_life=10000, seconds=5)
        full = forecast(client, bid, base, trials=1)
        low = forecast(client, bid, dict(base, start_life=40, start_mana=0), trials=1, trace_limit=10)
        assert low["profile"] == full["profile"]
        assert low["scenario"]["start_life"] == low["example"]["start_life"] == 40
        assert low["scenario"]["start_mana"] == low["example"]["trace"][0]["mana"] == 0
        assert low["example"]["start_resources"]["max_life"] == full["profile"]["life"]
        assert low["start_resources"] == low["example"]["start_resources"]
        assert "start_resources" not in full
        assert low["prediction"]["mana_wait_seconds"] > 0
        for pool in ("life", "mana"):
            key = "start_" + pool
            with pytest.raises(ValueError, match=key):
                forecast(client, bid, {**base, key: full["profile"][pool] + 1}, trials=1)
        assert client.call("list_sessions")["build_ids"] == [bid]
        assert full == forecast(client, bid, base, trials=1)
