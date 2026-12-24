"""Damage a build can keep up on a lone boss: exact arithmetic for each kind of limit, then one live PoB2 check."""
import json

import pytest

from poe2_mcp import feel_audit, reachable_damage as rd
from poe2_mcp.pob_client import PoB2Client


def fact(name, types=(), stats=None, *, main=False, group=1, skill=1, labels=None, supports=(), **extra):
    """One skill as tc_reach_facts returns it. `labels` are the names of its stat sets."""
    sets = [{"index": i, "label": label, "stats": dict(stats or {})} for i, label in enumerate(labels or [name], 1)]
    return {"group": group, "skill": skill, "name": name, "base_name": name, "id": name, "types": list(types), "sets": sets, "stat_set": 1,
            "supports": [{"name": n, "stats": s} for n, s in supports], "is_main": main, "triggered": False, "duration_mod": 1, "cast_time": 1.0, **extra}


def row(dps, speed, *, group=1, skill=1, stat_set=1, name="", **extra):
    return {"group": group, "skill": skill, "stat_set": stat_set, "name": name, "matches": True, "combined_dps": dps, "average_damage": dps / speed if speed else 0,
            "speed": speed, "hit_speed": speed, "cast_rate": speed, **extra}


def solve(facts, rows, sheet=None, *, enemy=None, charges=None, lines=()):
    data = {"facts": facts, "rows": rows, "lines": list(lines), "enemy": {"boss": "Pinnacle", "ailment_threshold": 10_000, **(enemy or {})},
            "charges": {"power_max": 3, "frenzy_max": 3, "endurance_max": 3, **(charges or {})}}
    return rd.model(data, {"offense": {"combined_dps": rows[0]["combined_dps"] if sheet is None else sheet, "main_skill_name": facts[0]["name"]}})


FILLER = fact("Mace Strike", ["Attack", "Damage", "Melee"], group=2)
FILLER_ROW = row(1000, 2, group=2, name="Mace Strike")


def limit(result, text):
    return next(x for x in result["limits"] if text in x["factor"])


def boost(result, text):
    return next(x for x in result["boosts"] if text in x["factor"])


def test_plain_skill_is_reachable_as_shown():
    got = solve([fact("Lightning Arrow", ["Attack", "Damage", "Projectile"], main=True, labels=["Arrow", "Beam"])], [row(20_000, 2), row(5000, 2, stat_set=2)])
    assert got["reachable_boss_dps"] == got["sheet_dps"] == 20_000
    assert got["range"] == [20_000, 20_000] and got["confidence"] == "measured" and got["factor"] == 1
    assert got["reachable_clear"]["dps_per_enemy"] == 25_000  # beams need a second enemy


def test_heavy_stun_period_counts_the_raised_threshold():
    # 60% per second, 10% while the threshold is six times higher: 100 / 10 = 10 s, inside the 16.5 s window.
    assert rd.buildup_period(60, (500, 16.5)) == pytest.approx(10)
    # 12% per second fills 2 x 16.5 = 33% during the window, then 67 / 12 s.
    assert rd.buildup_period(12, (500, 16.5)) == pytest.approx(16.5 + 67 / 12)
    assert rd.buildup_period(0, (500, 16.5)) == float("inf")


def test_glory_finisher_waits_for_heavy_stuns():
    hammer = fact("Hammer of the Gods", ["Attack", "Damage", "Slam", "HasUsageCondition"], {"active_skill_requires_X_glory": 20, "active_skill_generates_mp_%_glory_per_heavy_stun": 100}, main=True)
    got = solve([hammer, FILLER], [row(100_000, 1), {**FILLER_ROW, "stun_buildup": 30}])
    # 60% build-up per second: a stun every 10 s gives 20 Glory. (100,000 + 1,000 x 10) / 11 s
    assert got["reachable_boss_dps"] == pytest.approx(110_000 / 11, abs=0.1)
    assert limit(got, "20 Glory")["value"] == 11


def test_combo_finisher_waits_for_strikes():
    bell = fact("Tempest Bell", ["Attack", "Damage", "ComboStacking"], {"active_skill_required_number_of_combo_stacks": 4, "bell_hit_limit": 10}, main=True, labels=["Impact"])
    got = solve([bell, FILLER], [row(6000, 1), FILLER_ROW])
    assert got["reachable_boss_dps"] == pytest.approx((6000 + 1000 * 2) / 3, abs=0.1)  # 4 Combo / 2 strikes per second


def test_finisher_without_a_builder_never_fires():
    hammer = fact("Hammer of the Gods", ["Attack", "Damage", "HasUsageCondition"], {"active_skill_requires_X_glory": 20, "active_skill_generates_mp_%_glory_per_heavy_stun": 100}, main=True)
    got = solve([hammer, FILLER], [row(100_000, 1), FILLER_ROW])
    assert got["reachable_boss_dps"] == 1000 and "never ready" in got["loop"]
    assert got["range"][1] > 1000  # an easier boss would be stunned


def test_one_bomb_per_enemy():
    stats = {"living_bomb_base_number_of_bombs_allowed": 1, "living_bomb_damage_threshold_%_of_ailment_threshold": 200, "base_skill_effect_duration": 15_000}
    got = solve([fact("Living Bomb", ["Spell", "Damage"], stats, main=True), FILLER], [row(60_000, 2), {**FILLER_ROW, "combined_dps": 4000}])
    # 20,000 damage at 4,000 DPS = 5 s + 0.5 s cast; the hit is 30,000. The filler has the other 5 s.
    assert got["reachable_boss_dps"] == pytest.approx(30_000 / 5.5 + 4000 * 5 / 5.5, abs=0.1)


def test_corpse_skill_needs_a_corpse_source():
    dd = fact("Detonate Dead", ["Spell", "Damage", "Area"], {"corpse_explosion_monster_life_%": 10}, main=True)
    got = solve([dd, FILLER], [row(50_000, 2), FILLER_ROW])
    assert got["reachable_boss_dps"] == 1000 and got["confidence"] == "estimated"
    assert got["range"] == [1000, pytest.approx(25_000 * 0.5 + 1000 * 0.75)]
    fed = solve([dd, FILLER, fact("Sacrifice", ["Persistent"], group=3), fact("Skeletal Warrior", ["CreatesUndeadMinion"], group=4, minion="Warrior", count=8)], [row(50_000, 2), FILLER_ROW])
    assert fed["reachable_boss_dps"] == pytest.approx(25_000 * 1 + 1000 * 0.5)  # 8 minions / 8 s revive = one corpse per second


def test_power_charge_spender_with_and_without_a_source():
    flicker = fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True)
    alone = solve([flicker], [row(10_000, 2, crit_chance=50)])
    assert alone["reachable_boss_dps"] == 10_000 and alone["range"][1] > 10_000
    fed = solve([flicker], [row(10_000, 2, crit_chance=50)], lines=["30% chance to gain a Power Charge on Critical Hit"])
    burst, seconds, per_s = 5000 * 7, 0.5 * (1 + 6 / 2.85), 0.3
    assert fed["reachable_boss_dps"] == pytest.approx(burst * per_s / 3 + 10_000 * (1 - per_s / 3 * seconds), abs=0.1)
    # PoB2 already shows three charges: the plain strike is worked back out, so nothing is counted twice.
    shown = 10_000 * 7 / (1 + 6 / 2.85)
    assert solve([flicker], [row(shown, 2, crit_chance=50)], charges={"power": 3})["reachable_boss_dps"] == pytest.approx(10_000, abs=0.1)


def test_charge_lines_and_saved_charges():
    lance = fact("Glacial Lance", ["Attack", "Damage"], main=True, labels=["Lance", "Explosion"], supports=[("Perpetual Charge", {"charge_skip_consume_chance_%": 25})])
    rows = [row(10_000, 2, crit_chance=50), row(8000, 2, stat_set=2)]
    got = solve([lance], rows, lines=["20% chance to gain a Frenzy Charge on Critical Hit", "50% chance when you gain a Frenzy Charge to gain an additional Frenzy Charge"])
    per_s = 2 * 0.5 * 0.2 * 1.5 / 0.75
    assert limit(got, "Frenzy Charges")["value"] == pytest.approx(per_s)
    assert got["reachable_boss_dps"] == pytest.approx(10_000 + 4000 * per_s)


def test_charge_totems_are_limited_by_charges():
    totem = fact("Ancestral Warrior Totem", ["SummonsTotem", "RequiresCharges"], {"active_skill_requires_X_endurance_charges": 3, "base_totem_duration": 8000, "non_modifiable_totem_limit": 10,
                                                                               "ancestral_warrior_totem_total_use_time_%_as_idle_after_animation": 50}, skill=1)
    slam = fact("Sunder", ["Attack", "Damage", "Slam", "UsedByTotem", "Totemable"], main=True, skill=2)
    got = solve([slam, totem], [row(9000, 1, skill=2, crit_chance=100, totem_limit=10)], lines=["75% chance to gain an Endurance Charge on Critical Hit"])
    # 0.75 charges/s / 3 x 8 s = 2 totems, a third of the time idle, up 85% of the time
    assert got["reachable_boss_dps"] == pytest.approx(9000 / 1.5 * 2 * 0.85)
    assert solve([slam, totem], [row(9000, 1, skill=2, totem_limit=10)])["reachable_boss_dps"] == 0


def test_infusion_only_counts_with_a_source():
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Fire-Infused"])
    rows = [row(10_000, 1), row(30_000, 1, stat_set=2)]
    assert solve([comet], rows)["reachable_boss_dps"] == 10_000
    spark = fact("Spark Test", ["Spell", "Damage"], main=True, labels=["Spark Test", "Cold-Infused"])
    bomb = fact("Frost Bomb", ["Spell", "Damage"], {"base_skill_detonation_time": 4000}, group=3, cast_time=0.8, cooldown=2.0)
    got = solve([spark, bomb], rows)
    # One infusion per 4 s, and Frost Bomb takes 0.8 s of every 4 s.
    assert got["reachable_boss_dps"] == pytest.approx((10_000 + 20_000 / 4) * 0.8)


def test_hexblast_takes_the_better_of_spamming_and_waiting():
    hexblast = fact("Hexblast", ["Spell", "Damage"], {"hexblast_damage_+%_final_while_curse_is_50%_expired": 200, "hexblast_maximum_number_of_explosions": 1}, main=True)
    curse = fact("Despair", ["AppliesCurse", "Spell"], {"base_skill_effect_duration": 6000}, group=3, cast_time=0.5)
    got = solve([hexblast, curse], [row(20_000, 2)])
    assert got["reachable_boss_dps"] == pytest.approx(10_000)  # 10,000 / (0.5 + 0.5 s) beats 30,000 / (3 + 0.5 s)
    assert limit(got, "one curse")["value"] == 1 and boost(got, "half expired")["value"] == 3


def test_volcano_counts_every_volcano_once():
    stats = {"base_number_of_volcanoes_allowed": 3}
    got = solve([fact("Volcano", ["Attack", "Damage", "Slam"], stats, main=True, labels=["Eruption", "Projectiles"])],
                [row(8000, 1, duration=8.0), row(2000, 2, stat_set=2, projectiles=5)])
    # Two under the boss: one cast per 4 s, and 2 x 1.5 projectiles of each spray
    assert got["reachable_boss_dps"] == pytest.approx(8000 / 4 + 2000 * 2 * 1.5)


def test_flask_charges_run_out():
    concoction = fact("Explosive Concoction", ["Attack", "Damage"], {"flask_throw_base_charges_used": 5}, main=True)
    boon = fact("Alchemist's Boon", ["Persistent"], {"skill_alchemists_boon_generate_x_charges_for_any_flask_per_minute": 60}, group=3)
    got = solve([concoction, boon], [row(20_000, 2)])
    assert limit(got, "flask charges")["value"] == pytest.approx(0.4)  # (60 / 60 s + 1) / 5
    assert got["reachable_boss_dps"] == pytest.approx(10_000 * 0.4)


def test_channel_then_cooldown():
    breath = fact("Flame Breath", ["Attack", "Damage", "Channel"], {"channelled_skill_suppress_ongoing_rage_cost_for_first_X_ms": 4000}, main=True, cooldown=6.0)
    assert solve([breath, FILLER], [row(10_000, 5), FILLER_ROW])["reachable_boss_dps"] == pytest.approx(10_000 * 0.4 + 1000 * 0.6)
    fed = solve([breath, FILLER], [row(10_000, 5), FILLER_ROW], charges={"rage": 30, "rage_max": 30})
    assert fed["reachable_boss_dps"] == pytest.approx(10_000 * 0.6 + 1000 * 0.4)  # 4 s + 30 Rage / 6


def test_corrupted_blood_is_used_by_the_other_skill():
    blood = fact("Exsanguinate", ["Spell", "Damage"], {"inflict_%_of_damage_as_corrupted_blood_on_hit": 100}, main=True)
    other = fact("Bonestorm", ["Spell", "Damage", "Channel"], group=2)
    got = solve([blood, other], [row(20_000, 2), row(20_000, 1, group=2, name="Bonestorm")])
    assert got["reachable_boss_dps"] == pytest.approx(0.5 * 20_000 + 0.5 * 40_000)
    assert solve([blood], [row(20_000, 2)])["reachable_boss_dps"] == 20_000


def test_shock_is_added_only_when_pob_does_not_count_it():
    arc = fact("Arc", ["Spell", "Damage"], main=True)
    r = row(10_000, 1, shock_chance=100, shock_mod=1.5)
    assert rd.shock_uptime(100, 1) == 1 and rd.shock_uptime(10, 0.125) == pytest.approx(0.1) and rd.shock_uptime(0, 9) == 0
    assert solve([arc], [r], enemy={"taken_inc": 30})["reachable_boss_dps"] == pytest.approx(10_000 * 1.6 / 1.3)
    assert solve([arc], [r], enemy={"taken_inc": 30, "shock": 30, "conditions": ["Shocked"]})["reachable_boss_dps"] == 10_000


def test_zombies_need_charges_or_corpses():
    stats = {"base_number_of_zombies_allowed": 10, "power_charged_zombie_hit_damage_+%_final": 300, "base_skill_effect_duration": 20_000}
    zombie = fact("Raise Zombie", ["Minion", "CreatesMinion"], stats, main=True, minion="Zombie")
    data = {"facts": [zombie], "rows": [row(1000, 1, minion_dps=1000)], "lines": [], "enemy": {}, "charges": {}}
    off = {"offense": {"combined_dps": 5000, "minion": {"count": 1, "dps_each": 1000}}}
    assert rd.model(data, off)["reachable_boss_dps"] == pytest.approx(4000 * 0.85)  # the rest of the army
    data["facts"].append(fact("Offering", ["Persistent"], {"supported_offerings_grant_you_a_powercharge_every_x_ms": 10_000}, group=3))
    # 0.1 charges/s x 20 s: 6 zombies, 2 of them Empowered (x4)
    assert rd.model(data, off)["reachable_boss_dps"] == pytest.approx((4000 + 1000 * (4 + 2 * 4)) * 0.85)


def test_effective_factor_ignores_speed_a_corpse_skill_cannot_use():
    dd = fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True)
    minions = [fact("Sacrifice", ["Persistent"], group=3), fact("Skeletal Warrior", ["CreatesUndeadMinion"], group=4, minion="Warrior", count=8)]
    context = {"facts": [dd, *minions], "rows": [row(50_000, 2)], "lines": [], "enemy": {}, "charges": {}}

    def score(dps, speed):
        stats = {"offense": {"combined_dps": dps, "speed": speed, "hit_speed": speed, "cast_rate": speed, "main_skill_name": "Detonate Dead"}}
        return dps * rd.effective_factor(stats, context)

    assert score(50_000, 2) == pytest.approx(25_000, rel=1e-3)
    assert score(75_000, 3) == pytest.approx(25_000, rel=1e-3)  # 50% faster, still one corpse per second
    assert score(75_000, 2) == pytest.approx(37_500, rel=1e-3)  # 50% more damage per use counts in full


def test_effective_factor_is_one_when_nothing_is_known():
    assert rd.effective_factor({"offense": {"combined_dps": 1000, "main_skill_name": "Nobody Measured This"}}) == 1
    assert rd.effective_factor({"offense": {"combined_dps": 1000}, "reachable_damage": {"factor": 0.25}}) == 0.25


def test_no_damage_is_reported_as_unknown():
    got = solve([fact("Cast on Critical", ["Triggers"], main=True)], [row(0, 0)])
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and got["factor"] is None


def test_every_guess_has_an_ordered_range_and_every_part_a_game_line():
    for name, (low, value, high, why) in rd.ASSUMED.items():
        assert low <= value <= high or name == "fight_s", name
        assert why
    assert all(kind and line for kind, line in rd.PARTS.values())


def test_feel_audit_grades_the_reachable_number():
    stats = {"character": {"level": 88}, "offense": {"combined_dps": 200_000, "total_dps": 200_000, "main_skill_name": "Hammer of the Gods"}, "defense": {}, "skills": []}
    reachable = {"reachable_boss_dps": 18_000.0, "range": [18_000.0, 27_000.0], "loop": "Mace Strike, then the hammer.", "confidence": "estimated"}
    report = feel_audit.audit_build_feel(stats, reachable=reachable)["dps"]
    assert report["graded_value"] == 18_000 and report["graded_on"] == "reachable" and report["raw_dps"] == 200_000
    assert feel_audit.audit_build_feel(stats, reachable=reachable, guide_dps=(50_000, "Rotation"))["dps"]["graded_value"] == 50_000
    assert feel_audit.audit_build_feel({**stats, "reachable_damage": reachable})["dps"]["graded_on"] == "reachable"
    assert feel_audit.audit_build_feel(stats)["dps"]["graded_on"] == "raw"


# -- live PoB2 -------------------------------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def pob():
    client = PoB2Client()
    yield client
    client.close()


def _sorceress(pob, bid, main="Firestorm"):
    pob.call("create_build", class_name="Sorceress", level=80, build_id=bid)
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: Rare\nMain Staff\nAshen Staff\nImplicits: 0\n100% increased Spell Damage")
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1 Swap", raw_text="Rarity: Rare\nSwap Staff\nVoltaic Staff\nImplicits: 1\nGrants Skill: Level 18 Lightning Bolt")
    pob.call("set_skill_group", build_id=bid, gems=[{"name": main, "level": 18}], set_as_main=True)
    pob.call("set_skill_group", build_id=bid, gems=[{"name": "Frost Bomb", "level": 18}], set_as_main=False)


def _state(pob, bid):
    return json.dumps(pob.call("get_stats", build_id=bid)["stats"], sort_keys=True)


def test_measuring_any_skill_leaves_the_build_unchanged(pob):
    """A skill of the other weapon set made PoB2 keep showing that set, so the main skill lost its weapon."""
    _sorceress(pob, "swap")
    before, facts = _state(pob, "swap"), pob.call("reach_facts", build_id="swap")["facts"]
    assert {f.get("weapon_set") for f in facts} >= {2}, "the test needs a skill that only the second weapon set grants"
    for skill in facts:
        for part in skill["sets"]:
            pob.call("reach_facts", build_id="swap", measure=[[skill["group"], skill["skill"], part["index"]]])
            assert _state(pob, "swap") == before, skill["name"]


def test_skill_types_have_one_name(pob):
    _sorceress(pob, "types")
    types = {t for f in pob.call("reach_facts", build_id="types")["facts"] for t in f["types"]}
    assert "Damage" in types and not types & {"Hit", "Strike", "ShieldSkill", "TriggersOtherSkill", "TriggeredByTrap"}


@pytest.mark.parametrize("line", ["50% increased Cast Speed", "80% increased Spell Damage"])
def test_effective_factor_matches_a_full_measurement(pob, line):
    """The shortcut for ranking gives the same answer as measuring the changed build again."""
    _sorceress(pob, "swapped", "Comet")
    context = rd.reach_context(pob, "swapped", pob.call("get_stats", build_id="swapped")["stats"])
    pob.call("set_custom_mods", build_id="swapped", mods=line)
    stats = pob.call("get_stats", build_id="swapped")["stats"]
    full = rd.reachable_damage(pob, "swapped", stats)
    assert full["reachable_boss_dps"] > 0
    assert stats["offense"]["combined_dps"] * rd.effective_factor(stats, context) == pytest.approx(full["reachable_boss_dps"], rel=0.02)
