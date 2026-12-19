"""Viper Strike direct-stab poison mechanics in the abstract encounter simulator."""

from __future__ import annotations

import pytest

from poe2_mcp import encounter
from poe2_mcp.encounter import TIME_FIELDS, simulate

from tests.test_encounter import approx, profile, scenario


def hand(**kw):
    base = dict(hit_chance=1.0, poison_chance=1.0, hit=0.0, first_dps=10.0, repeat_dps=10.0)
    base.update(kw)
    return base


def poison_profile(hands, *, seconds=2.0, limit=1, **kw):
    kw.setdefault("hit", sum(h["hit"] * h["hit_chance"] for h in hands))
    kw.setdefault("dot_dps", 0.0)
    return profile(poison={"seconds": seconds, "limit": limit, "hands": hands}, **kw)


def times_sum(r):
    return sum(r[f] for f in TIME_FIELDS)


def test_no_poison_key_without_profile():
    r = simulate(profile(), scenario())
    assert "poison" not in r
    assert not any("Viper" in a for a in r["assumptions"])


def test_hit_replaced_by_landed_hands_not_added():
    # Expected hit 999 is only for choosing to attack; damage is the landed hands' sum.
    p = poison_profile([hand(hit=30.0, first_dps=0.0, repeat_dps=0.0), hand(hit=20.0, first_dps=0.0, repeat_dps=0.0)],
                       hit=999.0)
    r = simulate(p, scenario(seconds=3.0, target_life=1e6))
    assert r["main_uses"] == 3
    assert r["hit_damage"] == approx(150.0)
    assert r["dot_damage"] == approx(0.0)
    assert r["poison"]["applications"] == 0
    assert r["poison"]["hand_attempts"] == 6


def test_single_poison_limit_one_timing_and_opening_bonus():
    # 1 s presses, poison 2 s, limit 1, first 30 dps then repeats at 10.
    p = poison_profile([hand(first_dps=30.0, repeat_dps=10.0)], seconds=2.0, limit=1, hit=0.0)
    r = simulate(p, scenario(seconds=4.0, target_life=1e6))
    # t=1 first (30 until 3), t=2 repeat (10, outlasted until 4 by nothing stronger), t=3 repeat, t=4 repeat.
    # Damage: [1,3] 30 dps = 60; [3,4] strongest live is a 10 = 10.
    assert r["poison"]["applications"] == 4
    assert r["poison"]["first_applications"] == 1
    assert r["dot_damage"] == approx(70.0)
    assert r["poison"]["damage"] == approx(70.0)
    assert r["poison"]["peak_stacks"] == 1
    assert r["poison"]["peak_active_poisons"] == 2
    assert times_sum(r) == approx(r["elapsed_seconds"])


def test_opening_bonus_again_after_all_expire():
    # Poison 0.5 s with 1 s presses: every poison starts on an unpoisoned target.
    p = poison_profile([hand(first_dps=30.0, repeat_dps=10.0)], seconds=0.5, limit=4, hit=0.0)
    r = simulate(p, scenario(seconds=3.6, target_life=1e6))
    assert r["poison"]["applications"] == 3
    assert r["poison"]["first_applications"] == 3
    assert r["dot_damage"] == approx(3 * 15.0)


def test_two_hands_first_bonus_only_once_and_limit_stacks():
    p = poison_profile([hand(first_dps=30.0, repeat_dps=10.0), hand(first_dps=30.0, repeat_dps=10.0)],
                       seconds=10.0, limit=8, hit=0.0)
    r = simulate(p, scenario(seconds=2.0, target_life=1e6))
    # t=1: 30 + 10 dps; t=2 two more 10s; damage over [1,2] = 40.
    assert r["poison"]["applications"] == 4
    assert r["poison"]["first_applications"] == 1
    assert r["dot_damage"] == approx(40.0)
    assert r["poison"]["dps_at_end"] == approx(60.0)
    assert r["poison"]["peak_stacks"] == 4


def test_limit_caps_contributing_and_discards_dominated_entries():
    p = poison_profile([hand(first_dps=10.0, repeat_dps=10.0)], seconds=100.0, limit=3, hit=0.0)
    r = simulate(p, scenario(seconds=20.0, target_life=1e6))
    assert r["poison"]["applications"] == 20
    assert r["poison"]["peak_stacks"] == 3
    assert r["poison"]["peak_active_poisons"] == 20
    assert r["poison"]["discarded_weaker"] == 17
    # dps 10, 20, then 30 from t=3: integrate [1,2]=10, [2,3]=20, [3,20]=17*30.
    assert r["dot_damage"] == approx(10 + 20 + 17 * 30)


def test_limit_clamped_to_eight():
    p = poison_profile([hand()], seconds=100.0, limit=50, hit=0.0)
    r = simulate(p, scenario(seconds=12.0, target_life=1e6))
    assert r["poison"]["limit"] == 8
    assert "poison.limit" in r["clamped_inputs"]
    assert r["poison"]["dps_at_end"] == approx(80.0)


def test_stronger_old_poison_keeps_dealing_until_own_expiry():
    # Limit 1: the 100 dps opener outranks weaker repeats until it expires, then repeats take over.
    p = poison_profile([hand(first_dps=100.0, repeat_dps=5.0)], seconds=3.0, limit=1, hit=0.0)
    r = simulate(p, scenario(seconds=5.0, target_life=1e6))
    # opener [1,4] = 300; [4,5] best live repeat 5 = 5.
    assert r["dot_damage"] == approx(305.0)


def test_total_miss_no_leech_and_misses_counted():
    p = poison_profile([hand(hit_chance=0.0, hit=50.0)], hit=50.0, mana_leech=10.0, mana_cost=10.0, mana=100.0)
    r = simulate(p, scenario(seconds=3.0, target_life=1e6))
    assert r["mana_leech_gained"] == approx(0.0)
    assert r["poison"]["misses"] == 3
    assert r["poison"]["total_misses"] == 3
    assert r["damage"] == approx(0.0)


def test_on_hit_recovery_tracks_each_hand_without_applying_accuracy_twice():
    p = poison_profile([hand(hit=1, hit_chance=.05, mana_on_hit=10, life_on_hit=5),
                        hand(hit=1, hit_chance=0, mana_on_hit=20, life_on_hit=20)],
                       mana_leech=.1, mana_cost=15, mana=5000, life=5000, life_cost=8)
    r = simulate(p, scenario(seconds=200, target_life=1e9), seed=12)
    landed = r["poison"]["hand_hits"]
    assert landed > 0
    # .1 average per press / .05 landing probability = 2 leeched per successful press.
    assert r["mana_leech_gained"] == approx(landed * 12)
    assert r["life_leech_gained"] == approx(landed * 5)


def test_landed_hand_leeches():
    p = poison_profile([hand(hit=50.0)], hit=50.0, mana_leech=5.0, mana_cost=10.0, mana=100.0)
    r = simulate(p, scenario(seconds=2.0, target_life=1e6))
    assert r["mana_leech_gained"] == approx(10.0)


def test_poison_kills_mid_action_and_during_movement():
    # Slow presses: poison kills during the second press, which is cancelled.
    p = poison_profile([hand(first_dps=100.0, repeat_dps=100.0)], seconds=10.0, limit=1, hit=0.0,
                       action_seconds=2.0)
    r = simulate(p, scenario(seconds=10.0, target_life=150.0))
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(3.5)
    assert r["cancelled_uses"] == 1
    assert r["poison"]["damage"] == approx(150.0)
    # Forced movement: poison keeps ticking while no uses are allowed.
    r = simulate(p, scenario(seconds=10.0, target_life=250.0, active_seconds=2.0, period_seconds=5.0))
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(4.5)
    assert r["movement_seconds"] > 0


def test_poison_cleared_between_packs():
    p = poison_profile([hand(hit=1.0, first_dps=50.0, repeat_dps=50.0)], seconds=100.0, limit=1, hit=1.0)
    r = simulate(p, scenario(kind="mapping", seconds=30.0, target_life=1.0, packs=3, travel_seconds=1.0))
    assert r["outcome"] == "kill"
    assert r["poison"]["applications"] == 0  # the hit kills each pack before poisoning
    assert r["poison"]["damage"] == approx(0.0)
    p = poison_profile([hand(hit=0.0, first_dps=50.0, repeat_dps=50.0)], seconds=100.0, limit=1, hit=0.0)
    r = simulate(p, scenario(kind="mapping", seconds=30.0, target_life=60.0, packs=2, travel_seconds=1.0))
    assert r["outcome"] == "kill"
    # Each pack: poison at +1 s, kill 1.2 s after; the second pack starts unpoisoned (opening bonus again).
    assert r["poison"]["first_applications"] == 2
    assert r["elapsed_seconds"] == approx(2.2 + 1.0 + 2.2)


def test_poison_cleared_on_phase_break():
    p = poison_profile([hand(first_dps=50.0, repeat_dps=50.0)], seconds=100.0, limit=1, hit=0.0)
    sc = scenario(seconds=30.0, phases=[{"life": 100.0, "pause_after": 5.0}, {"life": 100.0}])
    r = simulate(p, sc)
    assert r["outcome"] == "kill"
    assert r["poison"]["first_applications"] == 2
    # phase 1: poison at 1, dies at 3; pause to 8; phase 2: poison at 9, dies at 11.
    assert r["elapsed_seconds"] == approx(11.0)
    assert r["phases"][1]["damage"] == approx(100.0)


def test_simultaneous_stab_accounts_for_both_hits_on_lethal_press():
    p = poison_profile([hand(hit=7), hand(hit=5)], hit=12, limit=2, seconds=1)
    r = simulate(p, scenario(seconds=2, target_life=4))
    assert r["hit_damage"] == 4
    assert r["overkill_damage"] == 8
    assert r["poison"]["applications"] == 0


def test_roll_scales_poison_not_hit_and_is_deterministic():
    roll = {"low": 50.0, "high": 150.0, "crit_low": 100.0, "crit_high": 300.0, "crit_chance": 0.25}
    p = poison_profile([hand(hit=7.0, first_dps=10.0, repeat_dps=10.0, roll=roll)], seconds=0.5, limit=1, hit=7.0)
    a = simulate(p, scenario(seconds=4000.0, target_life=1e9), seed=3)
    b = simulate(p, scenario(seconds=4000.0, target_life=1e9), seed=3)
    assert a == b
    assert a["hit_damage"] == approx(7.0 * a["main_uses"])
    # Mean-normalised: average poison damage per application is close to 10 dps x 0.5 s.
    per = a["poison"]["damage"] / a["poison"]["applications"]
    assert per == pytest.approx(5.0, rel=0.05)
    c = simulate(p, scenario(seconds=4000.0, target_life=1e9), seed=4)
    assert c["poison"]["damage"] != a["poison"]["damage"]


def test_seeded_streams_leave_other_mechanics_alone():
    base = dict(incoming_hit=10.0, incoming_interval=0.7, dodge_chance=0.5, dodge_seconds=0.3)
    plain = simulate(profile(hit=0.0, dot_dps=0.0, life=1e6, phys_max_hit=1e6), scenario(seconds=20.0, **base), seed=5)
    pois = simulate(poison_profile([hand(hit_chance=0.6, poison_chance=0.5)], hit=0.0, life=1e6, phys_max_hit=1e6),
                    scenario(seconds=20.0, target_life=1e9, **base), seed=5)
    assert plain["hits_dodged"] == pois["hits_dodged"]
    assert pois["poison"]["hand_hits"] + pois["poison"]["misses"] == pois["poison"]["hand_attempts"]
    assert pois["poison"]["applications"] <= pois["poison"]["hand_hits"]


def test_bounded_storage_under_random_rolls():
    roll = {"low": 1.0, "high": 100.0, "crit_low": 1.0, "crit_high": 100.0, "crit_chance": 0.0}
    p = poison_profile([hand(roll=roll), hand(roll=roll)], seconds=30.0, limit=8, hit=0.0, action_seconds=0.01)
    enc = encounter._Encounter(p, scenario(seconds=60.0, target_life=1e12), 1, 0)
    enc.run()
    r = enc.result()
    assert r["poison"]["applications"] > 10_000
    assert len(enc.poisons) <= encounter.MAX_POISON_ENTRIES
    assert r["operation_limit_reached"] is False


def test_rejects_coexisting_mechanics_and_dot():
    with pytest.raises(ValueError):
        simulate(poison_profile([hand()], curse={"action_seconds": 1.0, "seconds": 5.0}), scenario())
    with pytest.raises(ValueError):
        simulate(poison_profile([hand()], dot_dps=5.0, dot_seconds=2.0), scenario())


def test_assumptions_and_diagnostics_present():
    r = simulate(poison_profile([hand()]), scenario(seconds=3.0))
    assert set(r["poison"]) >= {"applications", "first_applications", "peak_stacks", "damage", "misses"}
    assert any("stealth" in a for a in r["assumptions"])
