"""Viper's Bite: opt-in conversion of Viper Strike poison into Necrotic Poison in the encounter simulator."""

from __future__ import annotations

import copy

import pytest

from poe2_mcp import encounter
from poe2_mcp.encounter import BITE_ASSUMPTIONS, TIME_FIELDS, simulate

from tests.test_encounter import approx, assert_conserved, profile, scenario
from tests.test_encounter_poison import hand


def bite_hand(**kw):
    base = dict(hit=0.0, hit_chance=1.0, mana_on_hit=0.0, life_on_hit=0.0)
    base.update(kw)
    return base


def bite_profile(hands, *, bite_hands=None, seconds=4.0, limit=1, bite=None, durations=None, **kw):
    kw.setdefault("hit", sum(h["hit"] * h["hit_chance"] for h in hands))
    kw.setdefault("dot_dps", 0.0)
    b = dict(action_seconds=1.0, mana_cost=0.0, life_cost=0.0, mana_leech=0.0, life_leech=0.0,
             hands=bite_hands if bite_hands is not None else [bite_hand()])
    b.update(bite or {})
    po = {"seconds": seconds, "limit": limit, "hands": hands, "bite": b}
    if durations is not None:
        po["durations_by_recent_count"] = durations
    return profile(poison=po, **kw)


def opener():
    return hand(first_dps=30.0, repeat_dps=10.0)


def times_sum(r):
    return sum(r[f] for f in TIME_FIELDS)


def check_books(r, p, s, *, phased=False):
    if phased:  # assert_conserved assumes whole packs; check the pools and clock directly
        assert r["end_mana"] == approx(p["mana"] + r["mana_regen_gained"] + r["mana_leech_gained"] - r["mana_spent"])
        assert r["damage"] == approx(r["hit_damage"] + r["dot_damage"])
        assert r["damage"] == approx(sum(ph["damage"] for ph in r["phases"]))
        assert times_sum(r) == approx(r["elapsed_seconds"])
    else:
        assert_conserved(r, p, s)
    assert r["dot_damage"] == approx(r["poison"]["damage"])
    b = r["poison"]["bite"]
    assert b["necrotic_damage"] + b["regular_poison_damage"] == approx(r["poison"]["damage"])
    assert 0 <= b["hit_damage"] <= r["hit_damage"] + 1e-6
    assert b["necrotic_at_end"] <= encounter.MAX_POISON_ENTRIES
    assert r["builder_action_seconds"] == approx(b["action_seconds"])


# ----- opt-in and refusal ------------------------------------------------------------------------------------


@pytest.mark.parametrize("off", [None, 0])
def test_without_opt_in_results_match_profile_without_bite(off):
    hands = [hand(hit=40.0, hit_chance=0.8, poison_chance=0.7), hand(hit=30.0, hit_chance=0.6)]
    with_bite = bite_profile(hands, limit=3, mana_cost=3.0, mana_regen=5.0, mana_leech=1.0)
    plain = copy.deepcopy(with_bite)
    del plain["poison"]["bite"]
    s = scenario(seconds=30.0, target_life=2000.0)
    if off is not None:
        s["bite_after_stabs"] = off
    r1 = simulate(with_bite, s, seed=3, trace_limit=100)
    r2 = simulate(plain, scenario(seconds=30.0, target_life=2000.0), seed=3, trace_limit=100)
    assert r1 == r2
    assert "bite" not in r1["poison"]
    assert not any("Bite" in a for a in r1["assumptions"])


def test_requested_bite_refuses_missing_profile():
    s = scenario(bite_after_stabs=2)
    with pytest.raises(ValueError, match="poison.bite"):
        simulate(profile(), s)
    p = bite_profile([hand()])
    del p["poison"]["bite"]
    with pytest.raises(ValueError, match="poison.bite"):
        simulate(p, s)


@pytest.mark.parametrize("bad", [True, -1, 2.0, "2", encounter.MAX_BITE_AFTER_STABS + 1])
def test_bad_bite_after_stabs_refused(bad):
    with pytest.raises(ValueError, match="bite_after_stabs"):
        simulate(bite_profile([hand()]), scenario(bite_after_stabs=bad))


def test_bad_conversion_mode_refused():
    with pytest.raises(ValueError, match="bite_conversion"):
        simulate(bite_profile([hand()]), scenario(bite_after_stabs=1, bite_conversion="weakest"))
    with pytest.raises(ValueError, match="bite_after_stabs"):
        simulate(bite_profile([hand()]), scenario(bite_after_stabs=0, bite_conversion="strongest"))


@pytest.mark.parametrize("change", [
    {"hands": []},
    {"hands": [bite_hand()] * 3},
    {"hands": [bite_hand(hit_chance=1.5)]},
    {"hands": [{"hit": 1.0}]},
    {"hands": [bite_hand(hit=float("nan"))]},
    {"mana_cost": -1.0},
    {"life_leech": True},
    {"action_seconds": None},
])
def test_bad_bite_profile_refused(change):
    p = bite_profile([hand()], bite=change)
    with pytest.raises(ValueError, match="poison.bite"):
        simulate(p, scenario(bite_after_stabs=1))


def test_tiny_bite_action_clamped_and_reported():
    p = bite_profile([hand()], bite={"action_seconds": 0.0})
    r = simulate(p, scenario(seconds=3.0, target_life=1e6, bite_after_stabs=1))
    assert "poison.bite.action_seconds" in r["clamped_inputs"]


# ----- conversion timing -------------------------------------------------------------------------------------


def test_all_converts_every_regular_poison_and_refreshes_from_impact():
    # 1 s stabs, poison 4 s, limit 1, opener 30 then 10; Bite (1 s, always lands) after every 2 stabs.
    # t=1 A30 (until 5), t=2 B10 (until 6); Bite [2,3] converts both: necrotic until 7, 40 dps, no regular left.
    # t=4 C is a repeat (necrotic counts as poisoned), t=5 D; Bite [5,6] converts C and D.
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0)
    s = scenario(seconds=6.0, target_life=1e6, bite_after_stabs=2)
    r = simulate(p, s, trace_limit=100)
    b = r["poison"]["bite"]
    assert r["main_uses"] == 4
    assert b["uses"] == 2 and b["converting_uses"] == 2 and b["misses"] == 0
    assert b["conversions"] == 4
    assert b["peak_necrotic"] == 4 and b["necrotic_at_end"] == 4
    assert b["necrotic_dps_at_end"] == approx(60.0)
    assert r["poison"]["first_applications"] == 1
    assert r["poison"]["applications"] == 4
    assert r["dot_applications"] == 4  # conversion is not an application
    # [1,3] 30 + 30, [3,5] 40 + (40 + 10), [5,6] 40 + 10.
    assert r["dot_damage"] == approx(200.0)
    assert b["necrotic_damage"] == approx(120.0)
    assert b["regular_poison_damage"] == approx(80.0)
    assert r["builder_action_seconds"] == approx(2.0)
    assert r["main_action_seconds"] == approx(4.0)
    assert b["mode"] == "all" and b["after_stabs"] == 2
    assert b["serpent_modelled"] is False and "serpent" in b["omitted"]
    events = [e for e in r["trace"] if e["event"] == "bite"]
    assert [e["converted"] for e in events] == [2, 2]
    assert [e["t"] for e in events] == [3.0, 6.0]
    check_books(r, p, s)


def test_necrotic_expires_at_refreshed_duration():
    # Same timeline as above: A and B are necrotic until 7 (refreshed from the t=3 impact, not their own 5 and 6),
    # C and D until 10 (refreshed at t=6); E and F (t=7, t=8) are converted at t=9, until 13.
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0)
    for end, alive, dps in ((6.5, 4, 60.0), (6.999, 4, 60.0), (7.001, 2, 20.0), (8.999, 2, 20.0),
                            (9.999, 4, 40.0), (10.001, 2, 20.0)):
        r = simulate(p, scenario(seconds=end, target_life=1e6, bite_after_stabs=2))
        b = r["poison"]["bite"]
        assert (b["necrotic_at_end"], b["necrotic_dps_at_end"]) == (alive, approx(dps)), end
    s = scenario(seconds=10.5, target_life=1e6, bite_after_stabs=2)
    r = simulate(p, s)
    check_books(r, p, s)


def test_strongest_converts_only_limit_and_leaves_weaker_regular():
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0)
    s = scenario(seconds=4.0, target_life=1e6, bite_after_stabs=2, bite_conversion="strongest")
    r = simulate(p, s)
    b = r["poison"]["bite"]
    # t=3: only A (30) converts, until 7; B (10, until 6) stays regular and now deals damage beside it.
    assert b["conversions"] == 1 and b["mode"] == "strongest"
    # [1,2] 30, [2,3] 30, [3,4] 30 necrotic + 10 regular.
    assert r["dot_damage"] == approx(100.0)
    assert b["necrotic_damage"] == approx(30.0)
    assert r["poison"]["first_applications"] == 1
    check_books(r, p, s)


def test_all_mode_converts_weaker_poisons_outside_the_limit():
    # limit 1 with long poisons: weaker repeats are kept so a Bite converts all of them.
    p = bite_profile([hand(first_dps=10.0, repeat_dps=10.0)], seconds=100.0, limit=1, hit=0.0)
    s = scenario(seconds=5.0, target_life=1e6, bite_after_stabs=4)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    # t=1..4 four 10 dps poisons, only one deals damage; Bite [4,5] converts all four -> 40 dps necrotic.
    assert b["conversions"] == 4
    assert b["necrotic_dps_at_end"] == approx(40.0)
    assert r["poison"]["discarded_weaker"] == 0
    assert r["dot_damage"] == approx(40.0)  # [1,5] one 10 dps poison at a time
    check_books(r, p, s)


def test_existing_necrotic_is_not_reconverted_or_refreshed():
    # Bite after every stab. t=1 A (until 5); Bite [1,2] -> necrotic A until 6. t=3 B (until 7);
    # Bite [3,4] converts only B (until 8); A keeps its expiry at 6.
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0)
    s = scenario(seconds=7.0, target_life=1e6, bite_after_stabs=1)
    r = simulate(p, s, trace_limit=100)
    b = r["poison"]["bite"]
    assert [e["converted"] for e in r["trace"] if e["event"] == "bite"] == [1, 1, 1]
    assert b["conversions"] == 3
    # Necrotic: A 30 [2,6]; B 10 [4,8]; C (t=5, until 9) 10 from 6. Regular: A [1,2], B [3,4], C [5,6].
    assert r["dot_damage"] == approx(30 + 30 * 4 + 10 + 10 * 3 + 10 + 10 * 1)
    assert b["necrotic_at_end"] == 2  # A expired at 6
    check_books(r, p, s)


def test_whiffed_bite_converts_nothing_but_resets_count_and_costs():
    p = bite_profile([opener()], bite_hands=[bite_hand(hit_chance=0.0, hit=50.0)], seconds=4.0, limit=1, hit=0.0,
                     bite={"mana_cost": 5.0, "mana_leech": 3.0}, mana=100.0)
    s = scenario(seconds=6.0, target_life=1e6, bite_after_stabs=2)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    assert b["uses"] == 2 and b["misses"] == 2 and b["conversions"] == 0
    assert b["necrotic_damage"] == approx(0.0) and b["hit_damage"] == approx(0.0)
    assert b["mana_leech_gained"] == approx(0.0)
    assert r["mana_spent"] == approx(10.0)
    assert r["main_uses"] == 4
    # Regular only: A 30 over [1,5], then the best live repeat 10 over [5,6].
    assert r["dot_damage"] == approx(130.0)
    check_books(r, p, s)


def test_bite_needs_a_regular_poison_alive_at_impact():
    # Poisons last 0.9 s; a Bite started at a stab would land after they expire, so it is never used.
    p = bite_profile([opener()], seconds=0.9, limit=1, hit=0.0)
    s = scenario(seconds=10.0, target_life=1e6, bite_after_stabs=1)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    assert b["uses"] == 0 and b["uses_started"] == 0
    assert r["main_uses"] == 10
    assert b["stabs_since_bite"] == 10
    assert r["builder_action_seconds"] == approx(0.0)
    # No poison at all: never a Bite either.
    p = bite_profile([hand(poison_chance=0.0, hit=10.0)], hit=10.0)
    r = simulate(p, s)
    assert r["poison"]["bite"]["uses"] == 0


def test_unaffordable_bite_falls_back_to_stabs():
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0, bite={"mana_cost": 500.0}, mana=100.0)
    s = scenario(seconds=6.0, target_life=1e6, bite_after_stabs=1)
    r = simulate(p, s)
    assert r["poison"]["bite"]["uses_started"] == 0
    assert r["main_uses"] == 6
    p = bite_profile([opener()], seconds=4.0, limit=1, hit=0.0, bite={"life_cost": 2000.0}, life=1000.0)
    assert simulate(p, s)["poison"]["bite"]["uses_started"] == 0


def test_bite_resources_hit_leech_and_on_hit():
    bh = [bite_hand(hit=20.0, hit_chance=1.0, mana_on_hit=2.0, life_on_hit=4.0),
          bite_hand(hit=10.0, hit_chance=1.0, mana_on_hit=1.0)]
    p = bite_profile([hand(first_dps=5.0, repeat_dps=5.0)], bite_hands=bh, seconds=4.0, limit=2, hit=0.0,
                     bite={"mana_cost": 7.0, "life_cost": 3.0, "mana_leech": 2.0, "life_leech": 1.0, "action_seconds": 1.5},
                     mana=50.0, life=500.0, mana_regen=0.0)
    s = scenario(seconds=10.0, target_life=1e6, bite_after_stabs=2)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    assert b["uses"] >= 2 and b["misses"] == 0
    assert b["hit_damage"] == approx(30.0 * b["uses"])
    assert r["hit_damage"] == approx(30.0 * b["uses"])  # stabs have no direct hit here
    assert r["mana_spent"] == approx(7.0 * b["uses_started"])
    assert r["life_spent"] == approx(3.0 * b["uses_started"])
    # Leech rate x 1.5 s per landed damaging Bite (damage chance 1), capped at the pool maximum.
    assert b["mana_leech_gained"] <= 2.0 * 1.5 * b["uses"] + 1e-9
    assert b["life_leech_gained"] == approx(0.0)  # life is full: leech and on-hit life are capped
    assert r["mana_leech_gained"] >= b["mana_leech_gained"]
    check_books(r, p, s)


def test_bite_leech_adjusted_for_damage_chance():
    bh = [bite_hand(hit=20.0, hit_chance=0.5)]
    p = bite_profile([hand(first_dps=5.0, repeat_dps=5.0)], bite_hands=bh, seconds=4.0, limit=2, hit=0.0,
                     bite={"mana_leech": 0.5, "mana_cost": 10.0}, mana=10_000.0)
    s = scenario(seconds=400.0, target_life=1e9, bite_after_stabs=1)
    r = simulate(p, s, seed=5)
    b = r["poison"]["bite"]
    landed = b["uses"] - b["misses"]
    assert 0 < landed < b["uses"]
    # 0.5 per second x 1 s / 0.5 chance = 1 mana per landed Bite.
    assert b["mana_leech_gained"] == approx(landed * 1.0)
    assert b["converting_uses"] == landed
    check_books(r, p, s)


# ----- target boundaries -------------------------------------------------------------------------------------


def test_kill_clears_necrotic_and_resets_count():
    # Pack 1: A 30 at t=1, Bite [1,2] makes it necrotic; B at t=3 (10). Damage 30+30+40x0.75 kills at 3.75
    # during a press. Pack 2 starts with nothing on it: its first poison is an opener again.
    p = bite_profile([opener()], seconds=10.0, limit=1, hit=0.0)
    s = scenario(kind="mapping", packs=2, target_life=90.0, seconds=6.0, travel_seconds=0.0, bite_after_stabs=1)
    r = simulate(p, s, trace_limit=100)
    assert r["packs_killed"] == 1
    assert r["poison"]["first_applications"] == 2
    assert r["cancelled_uses"] >= 1
    check_books(r, p, s)


def test_press_count_is_per_target():
    # Each pack dies to the second stab, so with bite_after_stabs 2 a Bite is never due on a living target.
    p = bite_profile([hand(hit=50.0, first_dps=1.0, repeat_dps=1.0)], seconds=10.0, limit=1, hit=50.0)
    s = scenario(kind="mapping", packs=3, target_life=100.0, seconds=20.0, travel_seconds=0.5, bite_after_stabs=2)
    r = simulate(p, s)
    assert r["outcome"] == "kill"
    assert r["poison"]["bite"]["uses_started"] == 0
    assert r["poison"]["bite"]["stabs_since_bite"] == 0


def test_phase_break_clears_necrotic_and_resets_count():
    p = bite_profile([opener()], seconds=10.0, limit=1, hit=0.0)
    s = scenario(kind="boss", seconds=20.0, target_life=1e6, bite_after_stabs=1,
                 phases=[{"life": 90.0, "pause_after": 1.0}, {"life": 1e6}])
    r = simulate(p, s, trace_limit=200)
    assert r["phases"][0]["status"] == "broken"
    # After the break the next poison is an opener again (necrotic cleared).
    assert r["poison"]["first_applications"] == 2
    breaks = [e["t"] for e in r["trace"] if e["event"] == "phase_break"]
    bites = [e for e in r["trace"] if e["event"] == "bite"]
    assert any(e["t"] > breaks[0] for e in bites)
    check_books(r, p, s, phased=True)


def test_bite_cancelled_when_poison_kills_mid_bite():
    p = bite_profile([hand(first_dps=100.0, repeat_dps=100.0)], seconds=10.0, limit=1, hit=0.0,
                     bite={"action_seconds": 3.0})
    s = scenario(seconds=10.0, target_life=150.0, bite_after_stabs=1)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    assert r["outcome"] == "kill"
    assert b["uses_started"] == 1 and b["uses"] == 0 and b["cancelled"] == 1
    assert r["builder_action_seconds"] == approx(1.5)
    check_books(r, p, s)


# ----- histories, rng and bounds -----------------------------------------------------------------------------


def test_conversion_is_not_a_recent_application():
    durations = [2.0 + 0.5 * i for i in range(11)]
    p = bite_profile([opener()], seconds=2.0, limit=2, hit=0.0, durations=durations)
    s = scenario(seconds=12.0, target_life=1e6, bite_after_stabs=1)
    r = simulate(p, s)
    po = r["poison"]
    assert po["bite"]["conversions"] > 0
    assert sum(po["applications_by_recent_count"]) == po["applications"] == r["dot_applications"]
    # Bites take turns with stabs: one application per 2 s, so the recent count stays at 0 or 1.
    assert all(n == 0 for n in po["applications_by_recent_count"][3:])
    check_books(r, p, s)


def test_bite_rng_is_independent_of_stab_streams():
    hands = [hand(hit=10.0, hit_chance=0.6, poison_chance=0.5), hand(hit=7.0, hit_chance=0.7, poison_chance=0.5)]

    def stab_outcomes(bite_chance):
        p = bite_profile(hands, bite_hands=[bite_hand(hit=5.0, hit_chance=bite_chance)], seconds=3.0, limit=2)
        r = simulate(p, scenario(seconds=60.0, target_life=1e9, bite_after_stabs=3), seed=11, trace_limit=500)
        return [e["damage"] for e in r["trace"] if e["event"] == "main"], r

    a, ra = stab_outcomes(0.3)
    b, rb = stab_outcomes(0.9)
    n = min(len(a), len(b))
    assert n > 20 and a[:n] == b[:n]
    assert ra["poison"]["bite"]["misses"] != rb["poison"]["bite"]["misses"]
    assert stab_outcomes(0.3)[1] == ra  # deterministic


def test_entries_and_operations_stay_bounded():
    p = bite_profile([hand(), hand()], seconds=100.0, limit=8, hit=0.0, action_seconds=0.01,
                     bite={"action_seconds": 0.01})
    s = scenario(seconds=12.0, target_life=1e7, bite_after_stabs=300)
    r = simulate(p, s)
    b = r["poison"]["bite"]
    assert not r["operation_limit_reached"]
    assert r["poison"]["capped_entries"] > 0
    assert b["capped_necrotic"] > 0
    assert b["necrotic_at_end"] == encounter.MAX_POISON_ENTRIES
    assert b["peak_necrotic"] == encounter.MAX_POISON_ENTRIES
    assert times_sum(r) == approx(r["elapsed_seconds"])
    check_books(r, p, s)


@pytest.mark.parametrize("mode", ["all", "strongest"])
@pytest.mark.parametrize("seed", [0, 1, 2])
def test_conservation_with_everything_on(mode, seed):
    hands = [hand(hit=40.0, hit_chance=0.8, poison_chance=0.7, mana_on_hit=1.0, life_on_hit=2.0,
                  roll={"low": 5, "high": 15, "crit_low": 20, "crit_high": 30, "crit_chance": 0.2}),
             hand(hit=30.0, hit_chance=0.6, poison_chance=0.6)]
    p = bite_profile(hands, bite_hands=[bite_hand(hit=25.0, hit_chance=0.85, mana_on_hit=2.0),
                                        bite_hand(hit=15.0, hit_chance=0.7, life_on_hit=3.0)],
                     seconds=3.0, limit=3, durations=[3.0 + 0.2 * i for i in range(11)],
                     bite={"mana_cost": 8.0, "mana_leech": 2.0, "life_leech": 1.0, "action_seconds": 1.2},
                     mana_cost=4.0, mana=80.0, mana_regen=6.0, mana_leech=1.5, life=800.0, life_leech=1.0,
                     action_seconds=0.7)
    s = scenario(kind="mapping", packs=4, target_life=1500.0, seconds=90.0, travel_seconds=1.0,
                 incoming_hit=40.0, incoming_interval=1.3, dodge_chance=0.3, dodge_seconds=0.4,
                 active_seconds=2.5, period_seconds=3.0, bite_after_stabs=3, bite_conversion=mode)
    r = simulate(p, s, seed=seed, trace_limit=50)
    b = r["poison"]["bite"]
    assert b["uses"] > 0 and b["conversions"] > 0
    assert b["necrotic_damage"] > 0
    assert any("Serpent" in a for a in r["assumptions"])
    assert all(a in r["assumptions"] for a in BITE_ASSUMPTIONS)
    check_books(r, p, s)


def test_storage_limit_keeps_stronger_stack_when_new_poison_is_weaker(monkeypatch):
    monkeypatch.setattr(encounter, "MAX_POISON_ENTRIES", 1)
    p = bite_profile([opener()], seconds=10)
    for presses in (1, 2):
        r = simulate(p, scenario(seconds=4.5, target_life=1e6, bite_after_stabs=presses))
        b = r["poison"]["bite"]
        assert b["necrotic_dps_at_end"] == approx(30)
        assert (b["capped_necrotic"] if presses == 1 else r["poison"]["capped_entries"]) == 1

    regular = simulate(p, scenario(seconds=2.5, target_life=1e6))["poison"]
    assert regular["capped_entries"] == 1
    assert regular["dps_at_end"] == approx(30)
