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


# ----- durations set by the player's recent applications ------------------------------------------


def recent_profile(hands, durations, *, limit=8, **kw):
    p = poison_profile(hands, seconds=durations[0], limit=limit, **kw)
    p["poison"]["durations_by_recent_count"] = list(durations)
    return p


def test_fixed_duration_profile_has_no_recent_count_output():
    r = simulate(poison_profile([hand()]), scenario(seconds=3.0))
    assert "duration_mode" not in r["poison"]
    assert "applications_by_recent_count" not in r["poison"]
    recent = set(encounter.POISON_RECENT_ASSUMPTIONS)
    assert recent.isdisjoint(r["assumptions"])
    assert set(encounter.POISON_ASSUMPTIONS) <= set(r["assumptions"])
    assert not any("durations_by_recent_count" in a for a in r["assumptions"])
    # The same profile with a table does report the recent-count assumptions and output.
    t = simulate(recent_profile([hand()], [2.0] * 11, limit=1), scenario(seconds=3.0))
    assert recent <= set(t["assumptions"])
    assert t["poison"]["duration_mode"] == "recent_count"


def test_recent_count_window_excludes_exactly_four_seconds_old():
    # 1 s presses; every poison expires before the next press. t=5 sees 2, 3, 4 (1 is exactly 4 s old).
    durations = [0.1 * (n + 1) for n in range(11)]
    p = recent_profile([hand()], durations)
    r = simulate(p, scenario(seconds=7.0, target_life=1e6))
    po = r["poison"]
    assert po["duration_mode"] == "recent_count"
    assert po["applications"] == 7
    assert po["applications_by_recent_count"] == [1, 1, 1, 4, 0, 0, 0, 0, 0, 0, 0]
    # Only three of the four 0.4 s poisons tick before the fight ends at t=7.
    assert r["dot_damage"] == approx(10 * (0.1 + 0.2 + 0.3 + 3 * 0.4))
    assert po["first_applications"] == 7
    assert any("exactly four seconds old" in a for a in r["assumptions"])


def test_recent_count_just_inside_window_is_counted():
    p = recent_profile([hand()], [0.1] * 11, action_seconds=0.999)
    r = simulate(p, scenario(seconds=5.0, target_life=1e6))
    # Presses at 0.999 .. 4.995: the fifth sees all four earlier ones (oldest 3.996 s).
    assert r["poison"]["applications_by_recent_count"][:5] == [1, 1, 1, 1, 1]


def test_earlier_hand_of_same_stab_counts_and_misses_do_not():
    p = recent_profile([hand(), hand()], [0.1] * 11)
    r = simulate(p, scenario(seconds=1.5, target_life=1e6))
    assert r["poison"]["applications_by_recent_count"][:3] == [1, 1, 0]
    # A missed hand and a landed hand that fails to poison add no history.
    for dud in (hand(hit_chance=0.0), hand(poison_chance=0.0)):
        r = simulate(recent_profile([dud, hand()], [0.1] * 11), scenario(seconds=2.5, target_life=1e6))
        assert r["poison"]["applications"] == 2
        assert r["poison"]["applications_by_recent_count"][:3] == [1, 1, 0]
    r = simulate(recent_profile([hand(hit_chance=0.0)], [0.1] * 11), scenario(seconds=3.0, target_life=1e6))
    assert r["poison"]["applications"] == 0
    assert r["poison"]["applications_by_recent_count"] == [0] * 11
    assert r["poison"]["mean_duration_seconds"] is None


def test_count_capped_at_ten_and_history_bounded():
    durations = [1.0] * 10 + [2.0]
    p = recent_profile([hand(first_dps=1.0, repeat_dps=1.0)], durations, limit=8, action_seconds=0.1)
    enc = encounter._Encounter(p, scenario(seconds=3.0, target_life=1e9), 1, 0)
    enc.run()
    r = enc.result()
    po = r["poison"]
    n = po["applications"]
    assert n >= 29
    assert po["applications_by_recent_count"] == [1] * 10 + [n - 10]
    assert po["recent_count_at_end"] == 10
    assert list(enc.poison_history) == approx([i * 0.1 for i in range(n - 9, n + 1)])
    assert po["mean_duration_seconds"] == approx((10 * 1.0 + (n - 10) * 2.0) / n)


def test_long_gap_resets_count_but_short_travel_carries_it():
    p = recent_profile([hand(first_dps=50.0, repeat_dps=50.0)], [10.0] * 11, limit=1)
    # Each pack: presses at +1 s and +2 s, kill at +2.2 s (the second press lands just before).
    short = simulate(p, scenario(kind="mapping", seconds=60.0, target_life=60.0, packs=2, travel_seconds=1.0))
    assert short["outcome"] == "kill"
    assert short["elapsed_seconds"] == approx(2.2 + 1.0 + 2.2)
    assert short["poison"]["first_applications"] == 2  # target poisons were cleared
    # Pack 2 presses at 4.2 and 5.2 still see pack 1's applications at 1 and 2 (the first only from 4.2).
    assert short["poison"]["applications_by_recent_count"][:3] == [1, 1, 2]
    long = simulate(p, scenario(kind="mapping", seconds=60.0, target_life=60.0, packs=2, travel_seconds=10.0))
    assert long["outcome"] == "kill"
    assert long["poison"]["applications_by_recent_count"][:3] == [2, 2, 0]  # history aged out: starts again


def test_phase_break_carries_history_and_clears_poisons():
    p = recent_profile([hand(first_dps=50.0, repeat_dps=50.0)], [10.0] * 11, limit=1)
    # Phase 1 presses at 1 and 2, dies at 3; pause 0.5; phase 2 presses at 4.5 and 5.5 each see two.
    r = simulate(p, scenario(seconds=30.0, phases=[{"life": 100.0, "pause_after": 0.5}, {"life": 100.0}]))
    assert r["outcome"] == "kill"
    assert r["elapsed_seconds"] == approx(6.5)
    assert r["poison"]["first_applications"] == 2
    assert r["poison"]["applications_by_recent_count"][:3] == [1, 1, 2]
    # A one-second pause puts phase 2 presses at 5 and 6, exactly four seconds after 1 and 2: those drop out.
    r = simulate(p, scenario(seconds=30.0, phases=[{"life": 100.0, "pause_after": 1.0}, {"life": 100.0}]))
    assert r["poison"]["applications_by_recent_count"][:3] == [1, 3, 0]


def test_short_strong_poison_expires_before_weaker_older_one():
    # One stab: hand 1 opens a weak 10 s poison (count 0); hand 2 adds a strong 0.5 s poison (count 1).
    durations = [10.0, 0.5] + [10.0] * 9
    p = recent_profile([hand(first_dps=5.0, repeat_dps=5.0), hand(first_dps=100.0, repeat_dps=100.0)],
                       durations, limit=1)
    enc = encounter._Encounter(p, scenario(seconds=1.9, target_life=1e9), 1, 0)
    enc.run()
    r = enc.result()
    assert r["poison"]["applications"] == 2
    assert r["poison"]["discarded_weaker"] == 0
    # [1, 1.5] strong 100 dps; [1.5, 1.9] the weak poison resumes.
    assert r["poison"]["damage"] == approx(100 * 0.5 + 5 * 0.4)
    assert [e[1] for e in enc.poisons] == sorted(e[1] for e in enc.poisons)
    # The same strong poison lasting at least as long does discard the weaker one.
    p = recent_profile([hand(first_dps=5.0, repeat_dps=5.0), hand(first_dps=100.0, repeat_dps=100.0)],
                       [10.0] * 11, limit=1)
    r = simulate(p, scenario(seconds=1.9, target_life=1e9))
    assert r["poison"]["discarded_weaker"] == 1
    assert r["poison"]["damage"] == approx(100 * 0.9)


def test_variable_durations_match_brute_force_integration():
    roll = {"low": 1.0, "high": 100.0, "crit_low": 50.0, "crit_high": 300.0, "crit_chance": 0.2}
    durations = [3.0, 0.5, 4.0, 1.0, 2.5, 0.7, 5.0, 1.5, 2.0, 0.3, 6.0]
    p = recent_profile([hand(roll=roll, hit_chance=0.8, poison_chance=0.7), hand(roll=roll, poison_chance=0.6)],
                       durations, limit=3, action_seconds=0.3)
    enc = encounter._Encounter(p, scenario(seconds=30.0, target_life=1e12), 9, 0)
    applied = []
    original = enc._poison_apply

    def spy(h):
        before = enc.poison_applications
        counts = list(enc.poison_by_recent)
        original(h)
        if enc.poison_applications > before:
            n = next(i for i, (a, b) in enumerate(zip(counts, enc.poison_by_recent)) if a != b)
            until = enc.t + durations[n]
            e = [e for e in enc.poisons if e[1] == until][-1]
            applied.append((enc.t, e[0], until))

    enc._poison_apply = spy
    enc.run()
    r = enc.result()
    assert r["poison"]["capped_entries"] == 0
    assert r["poison"]["discarded_weaker"] > 0
    end = r["elapsed_seconds"]
    cuts = sorted({0.0, end, *(a for a, _, _ in applied), *(u for _, _, u in applied if u < end)})
    total = 0.0
    for a, b in zip(cuts, cuts[1:]):
        mid = (a + b) / 2
        live = sorted((d for s, d, u in applied if s <= mid < u), reverse=True)
        total += sum(live[:3]) * (b - a)
    assert r["poison"]["damage"] == pytest.approx(total, rel=1e-9)
    assert sum(r["poison"]["applications_by_recent_count"]) == r["poison"]["applications"] == len(applied)


def _table(last):
    return [2.0] * 10 + [last]  # entry 0 matches poison_profile's 2.0 seconds, so only the tail is at fault


@pytest.mark.parametrize("bad, message", [
    ([2.0] * 10, "list 11"), ([2.0] * 12, "list 11"), ("x" * 11, "list 11"), (5.0, "list 11"),
    (tuple([2.0] * 11), "list 11"),
    (_table(0.0), "0.01 to 3600"), (_table(-2.0), "0.01 to 3600"), (_table(float("inf")), "0.01 to 3600"),
    (_table(float("nan")), "0.01 to 3600"), (_table(0.0099), "0.01 to 3600"), (_table(3600.001), "0.01 to 3600"),
    (_table("a"), "not strings"), (_table("1.5"), "not strings"), (_table(True), "not strings"),
    ([True] + [2.0] * 10, "not strings"),
    ([1.0] * 11, "must equal poison.seconds"), ([2.5] + [2.0] * 10, "must equal poison.seconds"),
])
def test_rejects_bad_duration_tables(bad, message):
    p = poison_profile([hand()])
    p["poison"]["durations_by_recent_count"] = bad
    with pytest.raises(ValueError, match=message):
        simulate(p, scenario())


def test_accepts_duration_table_bounds_and_integers():
    for table in ([0.01] + [3600.0] * 10, [3600] * 11, [2] + [0.01] * 10):
        p = recent_profile([hand()], table, limit=1)
        r = simulate(p, scenario(seconds=3.0, target_life=1e6))
        assert r["poison"]["durations_by_recent_count"] == pytest.approx([float(x) for x in table])
        assert r["poison"]["seconds"] == pytest.approx(float(table[0]))
