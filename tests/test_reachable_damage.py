"""Damage a build can keep up on a lone boss: exact arithmetic for each kind of limit, then one live PoB2 check."""
import gzip
import json
import random
from pathlib import Path

import pytest

from poe2_mcp import feel_audit, reachable_damage as rd, web_guide
from poe2_mcp.pob_client import PoB2Client


def fact(name, types=(), stats=None, *, main=False, group=1, skill=1, labels=None, supports=(), **extra):
    """One skill as tc_reach_facts returns it. `labels` are the names of its stat sets."""
    sets = [{"index": i, "label": label, "stats": dict(stats or {})} for i, label in enumerate(labels or [name], 1)]
    return {"group": group, "skill": skill, "name": name, "base_name": name, "id": name, "types": list(types), "sets": sets, "stat_set": 1,
            "supports": [{"name": n, "stats": s} for n, s in supports], "is_main": main, "triggered": False, "duration_mod": 1, "cast_time": 1.0, **extra}


def row(dps, speed, *, group=1, skill=1, stat_set=1, name="", **extra):
    return {"group": group, "skill": skill, "stat_set": stat_set, "name": name, "matches": True, "combined_dps": dps, "average_damage": dps / speed if speed else 0,
            "speed": speed, "hit_speed": speed, "cast_rate": speed, **extra}


def solve(facts, rows, sheet=None, *, enemy=None, charges=None, lines=(), **more):
    data = {"facts": facts, "rows": rows, "lines": list(lines), "enemy": {"boss": "Pinnacle", "ailment_threshold": 10_000, **(enemy or {})},
            "charges": {"power_max": 3, "frenzy_max": 3, "endurance_max": 3, **(charges or {})}, **more}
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


EMBER_STATS = {"blazing_cluster_maximum_number_of_projectiles_allowed": 10, "ember_fusillade_damage_+%_final_per_ember_fired": 5, "base_skill_effect_duration": 1300}


def ember(**kw):
    return fact("Ember Fusillade", ["Spell", "Damage", "Hit", "Projectile"], EMBER_STATS, labels=["Projectile", "Explosion", "Beam"], **kw)


def ember_rows(**kw):
    return [row(40_000, 4, stat_set=i, name="Ember Fusillade", duration=1.3, projectiles=1, **kw) for i in (1, 2)]


def test_an_ember_hits_once_and_waits_for_its_set():
    got = solve([ember(main=True)], ember_rows())
    # 10 Embers cast in 2.5 s, 1.3 s until they launch: 10 / 3.8 = 2.63 hits/s instead of 4. Each deals 5% more than the one before: x 1.225.
    each = 10_000 * (1 + 0.05 * 9 / 2)
    assert got["reachable_boss_dps"] == pytest.approx(each * 10 / 3.8, rel=1e-3) and got["confidence"] == "estimated"
    assert got["range"] == [pytest.approx(each * 10 / (2.5 + 1.7 * 1.3), rel=1e-3), pytest.approx(each * 4, rel=1e-3)]
    assert [part[2] for part in rd._wanted({"facts": [ember(main=True)]})] == [2, 3]  # the projectile is never measured


def test_a_loop_deals_the_same_whichever_of_its_skills_is_selected():
    """The second part of a use was only counted for the main skill: one build read 124,512 with its spell selected and 67,518 with a minion."""
    slow = {"cooldown": 100.0, "cast_time": 0.0}
    for button, rows in ((ember, ember_rows), (
            lambda **kw: fact("Fireball", ["Spell", "Damage", "Hit"], labels=["Projectile", "Explosion", "Firebolts"], **kw),
            lambda **kw: [row(6000, 2, stat_set=i, name="Fireball", **kw) for i in (1, 2)])):
        alone = solve([button(main=True)], rows())["reachable_boss_dps"]
        beside = solve([fact("Pounce", ["Attack", "Damage"], main=True, **slow), button(group=2)], [row(0, 0.01), *rows(group=2)])
        assert beside["split"].get("Fireball", beside["split"].get("Ember Fusillade")) == pytest.approx(alone, rel=0.02)
    assert alone == pytest.approx(6000 * 1.85)  # its explosion finds the boss 85% of the time
    assert rd._wanted({"facts": [fact("Pounce", ["Attack", "Damage"], main=True), button(group=2)]}) == [[1, 1, 1], [2, 1, 1], [2, 1, 2]]


SPELL_TOTEM = fact("Spell Totem", ["SummonsTotem"], {"active_skill_requires_X_power_or_endurance_charges": 3, "base_totem_duration": 8000, "base_number_of_totems_allowed": 2,
                                                       "spell_totem_damage_+%_final_per_power_charge_consumed": 20}, skill=1)
TOTEM_SPELL = fact("Spark", ["Spell", "Damage", "UsedByTotem"], main=True, skill=2)
ON_HIT = ["20% chance to gain a Power Charge on Hit", "Lose all Power Charges on reaching maximum Power Charges"]


def test_power_charges_for_a_totem_come_from_your_own_hits_below_the_maximum():
    facts, rows = [TOTEM_SPELL, SPELL_TOTEM, FILLER], [row(1000, 1, skill=2, totem_limit=2), FILLER_ROW]
    got = solve(facts, rows, lines=ON_HIT, charges={"power_max": 6})
    # 2 hits/s x 20% = 0.4 charges/s / 3 x 8 s = 1.07 totems at best. Placing them takes time from the hits, and luck and whole charges leave gaps.
    standing = limit(got, "charges per totem")["value"]
    assert 0.85 < standing < 1.0 and got["main_skill_dps"] == pytest.approx(1000 * 1.6 * standing * 0.85, rel=2e-3)  # 60% more for its 3 Power Charges, hitting 85% of the time
    lost = solve(facts, rows, lines=ON_HIT, charges={"power_max": 3})
    assert lost["main_skill_dps"] == 0 and lost["needs"] == "Power or Endurance Charges"  # at 3 of 3 all of them are lost


@pytest.mark.parametrize(("free", "standing"), [(5, 1), (75, 2), (400, 4)])
def test_ancestral_bond_totems_cost_spirit_and_no_charges(free, standing):
    data = {"facts": [TOTEM_SPELL, SPELL_TOTEM, FILLER], "rows": [row(1000, 1, skill=2, totem_limit=4), FILLER_ROW], "charges": {}, "enemy": {},
            "lines": ["No Charge requirement for placing Totems"]}
    stats = {"offense": {"combined_dps": 1000}, "defense": {"spirit_unreserved": free}, "skills": [{"index": 1, "spirit_reserved": 75}]}
    got = rd.model(data, stats)
    assert got["main_skill_dps"] == pytest.approx(1000 * standing * 0.85) and "needs" not in got
    stats["skills"][0]["spirit_reserved"], stats["defense"]["spirit_unreserved"] = 75, -10
    assert rd.model(data, stats)["needs"] == "free Spirit"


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
    assert got["reachable_boss_dps"] == 0 and got["needs"] == "20 Glory" and got["better_without"] == {"skill": "Mace Strike", "dps": 1000}
    assert got["range"][1] > 1000  # an easier boss would be stunned


def test_one_bomb_per_enemy():
    stats = {"living_bomb_base_number_of_bombs_allowed": 1, "living_bomb_damage_threshold_%_of_ailment_threshold": 200, "base_skill_effect_duration": 15_000}
    got = solve([fact("Living Bomb", ["Spell", "Damage"], stats, main=True), FILLER], [row(60_000, 2), {**FILLER_ROW, "combined_dps": 4000}])
    # 20,000 damage at 4,000 DPS = 5 s + 0.5 s cast; the hit is 30,000. The filler has the other 5 s.
    assert got["reachable_boss_dps"] == pytest.approx(30_000 / 5.5 + 4000 * 5 / 5.5, abs=0.1)


def test_a_long_cooldown_leaves_the_time_to_another_skill():
    leap = fact("Pounce", ["Attack", "Damage", "Cooldown"], {}, main=True, cooldown=5.0, cast_time=1.0)
    alone = solve([leap], [row(8000, 0.2)])
    assert alone["reachable_boss_dps"] == 8000 and "no other skill" in limit(alone, "waits for its cooldown")["arithmetic"]
    got = solve([leap, FILLER], [row(8000, 0.2), FILLER_ROW])
    assert got["reachable_boss_dps"] == pytest.approx(8000 + 1000 * 0.8)  # 0.2 leaps per second of 1 s each
    assert got["main_skill_dps"] == pytest.approx(8000) and "whenever it is ready" in got["loop"] and "back to back" not in got["loop"]


def test_corpse_skill_needs_a_corpse_source():
    dd = fact("Detonate Dead", ["Spell", "Damage", "Area"], {"corpse_explosion_monster_life_%": 10}, main=True)
    got = solve([dd, FILLER], [row(50_000, 2), FILLER_ROW])
    assert got["reachable_boss_dps"] == 0 and got["confidence"] == "estimated"
    assert got["range"] == [0, pytest.approx(25_000 * 0.5 + 1000 * 0.75)]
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
    line, strike = "75% chance to gain an Endurance Charge on Critical Hit", row(0, 1, group=2, name="Mace Strike", crit_chance=100)
    got = solve([slam, totem, FILLER], [row(9000, 1, skill=2, crit_chance=100, totem_limit=10), strike], lines=[line])
    # 0.75 charges/s / 3 x 8 s = 2 totems less the time it takes to place them, a third of the time idle, hitting 85% of the time
    standing = limit(got, "3 charges per totem")["value"]
    assert 1.5 < standing < 2 and got["reachable_boss_dps"] == pytest.approx(9000 / 1.5 * standing * 0.85, rel=1e-3)
    assert solve([slam, totem], [row(9000, 1, skill=2, totem_limit=10)])["reachable_boss_dps"] == 0
    alone = solve([slam, totem], [row(9000, 1, skill=2, crit_chance=100, totem_limit=10)], lines=[line])
    assert alone["range"] == [0, 0]  # the totem's own hits cannot pay for the first totem, whoever gets their charges
    fed = solve([slam, totem, FILLER], [row(9000, 5, skill=2, crit_chance=100, totem_limit=10), {**strike, "crit_chance": 10}], lines=[line])
    assert fed["range"][1] > 5 * fed["reachable_boss_dps"] > 0  # once one stands, they may help with the next


def play(hits_per_s, chance, together, need, most, lose_all, allowed, life, seconds=200_000):
    """The same fight rolled out hit by hit."""
    roll, now, held, left, stood = random.Random(1), 0.0, 0, [], 0.0
    top = most - 1 if lose_all else most

    def place():
        nonlocal held, stood
        held -= need
        if len(left) == allowed:
            stood -= left.pop(0) - now
        left.append(now + life)
        stood += life

    while now < seconds:
        ahead = now + roll.expovariate(hits_per_s / together)
        while held >= need and len(left) == allowed and left[0] <= ahead:
            now = left.pop(0)
            place()
        now, left = ahead, [t for t in left if t > ahead]
        for _ in range(together):
            if roll.random() < chance:
                held = held + 1 if held < top else 0 if lose_all else top
                if held >= need and (len(left) < allowed or lose_all and held >= top):
                    place()
    return stood / seconds


@pytest.mark.parametrize("fight", [(3.0, 0.2, 10, 3, 6, True, 2, 9.0), (2.0, 0.2, 10, 3, 6, True, 2, 9.0), (3.0, 0.2, 1, 3, 6, True, 2, 9.0), (3.0, 0.2, 10, 3, 6, True, 1, 9.0),
                                   (1.0, 0.75, 1, 3, 3, False, 10, 8.0), (1.0, 0.75, 1, 3, 4, False, 2, 8.0), (0.5, 0.5, 1, 3, 6, True, 4, 9.0)])
def test_standing_totems_match_a_fight_that_is_rolled_out(fight):
    assert rd.totems_standing(*fight) == pytest.approx(play(*fight), rel=0.08)


def test_no_totem_stands_when_the_charges_never_add_up():
    assert rd.totems_standing(3, 0.2, 1, 3, 3, True, 2, 9.0) == 0 == rd.totems_standing(3, 0.2, 1, 3, 2, False, 2, 9.0) == rd.totems_standing(0, 0.2, 1, 3, 6, True, 2, 9.0)
    assert rd.totems_standing(500, 0.2, 1, 3, 6, True, 2, 9.0) == pytest.approx(2, abs=0.05)


def test_what_the_player_does_beside_a_totem_is_counted_once():
    """A Firestorm in a totem leaves the caster time for another skill, which was added per totem and then once more."""
    storm = fact("Firestorm", ["Spell", "Damage", "UsedByTotem"], {"firestorm_max_number_of_storms": 1}, main=True, skill=2)
    data = {"facts": [storm, SPELL_TOTEM, FILLER], "rows": [row(1000, 1, skill=2, totem_limit=2, duration=6), FILLER_ROW], "charges": {}, "enemy": {}, "lines": ["No Charge requirement for placing Totems"]}
    got = rd.model(data, {"offense": {"combined_dps": 1000}, "defense": {"spirit_unreserved": 75}, "skills": [{"index": 1, "spirit_reserved": 75}]})
    assert got["split"] == {"Firestorm": 1700, "Mace Strike": pytest.approx(1000 * (1 - 2 / 8 * 1.0))}  # placing two totems of 8 s takes 1 s each
    alone = rd.model({**data, "facts": data["facts"][:2], "rows": data["rows"][:1]}, {"offense": {"combined_dps": 1000}, "defense": {"spirit_unreserved": 75}, "skills": [{"index": 1, "spirit_reserved": 75}]})
    assert alone["reachable_boss_dps"] == 1700 and not any("other buttons" in x["factor"] for x in alone["limits"])


def test_the_strongest_ignite_counts_once_for_all_totems():
    data = {"facts": [TOTEM_SPELL, SPELL_TOTEM, FILLER], "rows": [row(1000, 1, skill=2, totem_limit=2, ignite_dps=400, ignite_duration=4), FILLER_ROW], "charges": {}, "enemy": {},
            "lines": ["No Charge requirement for placing Totems"]}
    got = rd.model(data, {"offense": {"combined_dps": 1000}, "defense": {"spirit_unreserved": 75}, "skills": [{"index": 1, "spirit_reserved": 75}]})
    assert got["main_skill_dps"] == pytest.approx((600 * 2 + 400) * 0.85) and limit(got, "one Ignite")["value"] == 0.8


@pytest.mark.parametrize("bond", [False, True])
def test_the_skill_beside_a_totem_is_used_only_as_often_as_mana_allows(bond):
    lines = ["No Charge requirement for placing Totems"] if bond else ON_HIT
    data = {"facts": [TOTEM_SPELL, SPELL_TOTEM, FILLER], "rows": [row(1000, 1, skill=2, totem_limit=2), {**FILLER_ROW, "mana_cost": 50}], "charges": {"power_max": 6}, "enemy": {}, "lines": lines}

    def at(regen):
        return rd.model(data, {"offense": {"combined_dps": 1000}, "defense": {"spirit_unreserved": 75, "mana_regen": regen}, "skills": [{"index": 1, "spirit_reserved": 75}]})

    rich, poor = at(100), at(50)  # 50 mana x 2 uses a second. Two free totems of 8 s take a quarter of the time to place, and mana comes back meanwhile
    assert not any("mana for" in x["factor"] for x in rich["limits"]) and limit(poor, "mana for Mace Strike")["value"] == pytest.approx(0.5 / 0.75 if bond else 0.5, abs=1e-3)
    assert poor["split"]["Mace Strike"] == pytest.approx(500 if bond else rich["split"]["Mace Strike"] / 2, rel=0.1)
    assert poor["main_skill_dps"] == rich["main_skill_dps"] if bond else poor["main_skill_dps"] < 0.7 * rich["main_skill_dps"]


@pytest.mark.parametrize(("lasts", "whole"), [(3000, 0), (8000, 2), (11_900, 2), (12_000, 3)])
def test_an_offering_gives_whole_charges(lasts, whole):
    offering = fact("Pain Offering", ["Offering"], {"base_skill_effect_duration": lasts}, group=3, cast_time=1.0, supports=[("Guatelitzi's Ablation", {"supported_offerings_grant_you_a_powercharge_every_x_ms": 4000})])
    got = solve([TOTEM_SPELL, SPELL_TOTEM, offering], [row(1000, 1, skill=2, totem_limit=2)], charges={"power_max": 6})
    assert limit(got, "charges per totem")["value"] == pytest.approx(whole / (lasts / 1000 + 1) / 3 * 8, abs=1e-3)


def test_infusion_only_counts_with_a_source():
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Fire-Infused"])
    rows = [row(10_000, 1), row(30_000, 1, stat_set=2)]
    assert solve([comet], rows)["reachable_boss_dps"] == 10_000
    spark = fact("Spark Test", ["Spell", "Damage"], main=True, labels=["Spark Test", "Cold-Infused"])
    bomb = fact("Frost Bomb", ["Spell", "Damage"], {"base_skill_detonation_time": 4000}, group=3, cast_time=0.8, cooldown=2.0)
    got = solve([spark, bomb], rows)
    # Frost Bomb is pressed once per 4 s and takes 0.8 s of them; the infused cast it pays for is not reduced again.
    per_s = min(1 / 4, 1 / (1 + 0.8))
    assert got["reachable_boss_dps"] == pytest.approx(10_000 * (1 - 0.8 * per_s) + 20_000 * per_s)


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
    # Two under the boss: one cast per 4 s; one projectile of each spray hits, as no game line says more can.
    assert got["reachable_boss_dps"] == pytest.approx(8000 / 4 + 2000 * 2)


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
    assert got["reachable_boss_dps"] == pytest.approx(0.5 * 20_000 + 0.5 * 20_000 * 1.8)  # 80% of the stacks are used up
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
    assert rd.model(data, off)["needs"] == "corpses or Power Charges"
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


def test_no_damage_is_reported_as_unknown():
    got = solve([fact("Cast on Critical", ["Triggers"], main=True)], [row(0, 0)])
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and got["factor"] is None


def test_every_guess_has_an_ordered_range_and_every_part_a_game_line():
    fewer_is_better = {"fight_s", "revive_s", "stage_attack_times", "embers_wait"}
    for name, (low, value, high, why) in rd.ASSUMED.items():
        assert (low >= value >= high) if name in fewer_is_better else (low <= value <= high), name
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


# -- found by the independent review ---------------------------------------------------------------------------------
SLASH = fact("Sword Slash", ["Attack", "Damage", "Melee", "ReadiedSkill"], group=2)
SLASH_ROW = row(1000, 2, group=2, name="Sword Slash")
BLADE = fact("Bloodied Blade", ["Attack", "Damage", "Melee", "EntersReadiedStance"], group=3, cast_time=0.5)
BLADE_ROW = row(2000, 2, group=3, name="Bloodied Blade")
PARRY = fact("Parry", ["Attack", "ActiveBlock", "AppliesParried"], group=4, cast_time=0.5)


@pytest.mark.parametrize("name, labels, plain, other", [
    ("Cyclone", ["Cyclone", "Blood-Enhanced", "Sand-Enhanced"], 37_000, 31_000),
    ("Charged Slash", ["Slash", "Readied Spin", "Projectiles"], 40_600, 60_000),
])
def test_a_plain_sword_slash_does_not_enter_a_stance(name, labels, plain, other):
    main = fact(name, ["Attack", "Damage", "Melee"], main=True, labels=labels)
    got = solve([main, SLASH], [row(plain, 2), row(other, 2, stat_set=2), row(other, 2, stat_set=3), SLASH_ROW])
    assert got["reachable_boss_dps"] == plain and got["range"] == [plain, plain]
    assert "Stance" in " ".join(x["arithmetic"] for x in got["limits"])


def test_perforate_waves_need_blood_stance_and_follow_the_stance_rate():
    main = fact("Perforate", ["Attack", "Damage", "Melee"], main=True, labels=["Stab", "Blood Waves"])
    rows = [row(20_000, 2), row(8000, 2, stat_set=2), SLASH_ROW, BLADE_ROW]
    assert solve([main, SLASH], rows[:3])["reachable_boss_dps"] == 20_000
    # Bloodied Blade alone gives Ready Stance only: no Parry and no Frenzy Charge, so no Blood Stance.
    assert solve([main, SLASH, BLADE], rows)["reachable_boss_dps"] == 20_000
    got = solve([main, SLASH, BLADE, PARRY], rows)
    # 0.25 parried hits/s, each followed by one use whose waves (4,000, 85% land) hit, plus Bloodied Blade's own 1,000.
    # Entering takes 0.5 s. The waves come once per stance, not with every stab.
    assert limit(got, "Blood Waves")["value"] == 0.25
    assert "0.250 stances per second x (3,400" in limit(got, "Blood Waves")["arithmetic"]
    assert got["reachable_boss_dps"] == 20_000  # 20,000 x 0.875 + 0.25 x 4,400 = 18,600: not worth it


def test_charged_slash_spin_replaces_the_slash_and_needs_dual_wield_for_three_hits():
    main = fact("Charged Slash", ["Attack", "Damage", "Melee"], {"display_hits_X_additional_times_while_dual_wielding": 2}, main=True, labels=["Slash", "Readied Spin", "Projectiles"])
    rows = [row(20_000, 2), row(30_000, 2, stat_set=2), row(10_000, 2, stat_set=3), SLASH_ROW, BLADE_ROW]
    # One cycle: 0.5 s to enter Ready Stance (1,000 damage) and 0.5 s for the spin. The plain slash is not added.
    one = solve([main, SLASH, BLADE], rows)
    assert boost(one, "spin")["value"] == pytest.approx(1000 + 15_000 + 5000) and one["reachable_boss_dps"] == 21_000
    two = solve([main, SLASH, BLADE], rows, dual_wield=True)
    assert two["reachable_boss_dps"] == pytest.approx(1000 + 3 * 15_000 + 5000)


def test_a_selected_part_that_must_be_earned_is_not_the_base():
    lance = fact("Whirlwind Lance", ["Attack", "Damage", "Projectile"], main=True, labels=["Spear", "Whirlwind"], stat_set=2)
    got = solve([lance], [row(642_000, 2, stat_set=2), row(94_000, 2)], 642_000)
    assert got["reachable_boss_dps"] == 94_000 and got["range"] == [94_000, 736_000] and got["confidence"] == "estimated"
    assert "is selected in PoB2" in got["limits"][0]["factor"]
    blade = fact("Bloodied Blade", ["Attack", "Damage", "EntersReadiedStance"], main=True, labels=["Slash", "Explosion"], stat_set=2)
    got = solve([blade], [row(312_000, 2, stat_set=2), row(19_900, 2)], 312_000)
    assert got["reachable_boss_dps"] == 19_900 and limit(got, "needs a Parried enemy")["value"] == 0
    only = solve([lance], [row(642_000, 2, stat_set=2)], 642_000)  # the plain part could not be measured
    assert only["reachable_boss_dps"] is None and only["confidence"] == "none"


def test_spark_projectiles_hit_one_enemy_once_per_second():
    spark = fact("Spark", ["Spell", "Damage", "Projectile"], {"spark_min_time_between_target_clearing_ms": 1000}, main=True)
    got = solve([spark], [row(25_000, 2, projectiles=9, duration=2.0)])
    assert got["reachable_boss_dps"] == 25_000 and got["range"] == [25_000, 50_000]  # at most 2 hits in 2 s


@pytest.mark.parametrize("name", ["Incendiary Shot", "Permafrost Bolts", "Shockburst Shards", "Ice Fragments", "A Skill Nobody Listed"])
def test_shotgunning_follows_the_game_stat(name):
    r = row(10_000, 2, projectiles=6)
    assert solve([fact(name, ["Attack", "Damage", "Projectile"], main=True)], [r])["reachable_boss_dps"] == 10_000
    got = solve([fact(name, ["Attack", "Damage", "Projectile"], {"projectiles_can_shotgun": 1}, main=True)], [r])
    assert got["reachable_boss_dps"] == pytest.approx(18_000) and got["range"] == pytest.approx([10_000, 36_000])


def test_infusion_maker_is_pressed_only_as_often_as_needed_and_once():
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Cold-Infused"])
    bomb = fact("Frost Bomb", ["Spell", "Damage"], {"base_skill_detonation_time": 1000}, group=3, cast_time=0.8)
    got = solve([comet, bomb], [row(1000, 0.1), row(3000, 0.1, stat_set=2)])
    per_s = 0.1 / (1 + 0.1 * 0.8)  # one bomb per Comet, not one per second
    assert limit(got, "Cold-Infused")["value"] == pytest.approx(per_s, abs=1e-3)
    assert limit(got, "other buttons")["value"] == pytest.approx(0.8 * per_s, abs=1e-3)
    assert got["reachable_boss_dps"] == pytest.approx(1000 * (1 - 0.8 * per_s) + 20_000 * per_s, abs=0.1)


def test_skills_socketed_in_a_meta_gem_are_not_buttons():
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Cold-Infused"])
    meta, bomb = fact("Cast on Critical", ["Meta", "Triggers"], group=3), fact("Frost Bomb", ["Spell", "Damage"], {"base_skill_detonation_time": 1000}, group=3, skill=2)
    got = solve([comet, meta, bomb], [row(1000, 1), row(3000, 1, stat_set=2)])
    assert got["reachable_boss_dps"] == 1000 and not any("other buttons" in x["factor"] for x in got["limits"])


def test_effective_factor_says_unknown_instead_of_one():
    dd = fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True)
    context = {"facts": [dd], "rows": [row(50_000, 2)], "lines": [], "enemy": {}, "charges": {}}

    def factor(ctx=context, **off):
        return rd.effective_factor({"offense": {"combined_dps": 50_000, "main_skill_name": "Detonate Dead", **off}}, ctx)

    assert factor() == 0.0  # no corpses: a real zero
    assert factor(None) is None and factor(combined_dps=0) is None and factor(main_skill_name="Fireball") is None
    assert factor(main_skill_stat_set_index=2) is None  # measured for another part of the skill
    assert factor({**context, "rows": []}) is None
    assert rd.effective_factor({"offense": {"combined_dps": 1000}, "reachable_damage": {"factor": 0.25}}) == 0.25
    assert rd.effective_factor({"offense": {"combined_dps": 1000}, "reachable_damage": {"factor": 0}}) == 0.0
    assert rd.effective_factor({"offense": {"combined_dps": 1000}, "reachable_damage": {"factor": None}}) is None


def test_effective_factor_keeps_nothing_between_builds():
    """Two builds of one class with the same main skill: the second must not get the first one's answer."""
    dd = fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True)
    poor = {"facts": [dd], "rows": [row(50_000, 2)], "lines": [], "enemy": {}, "charges": {}}
    rich = {**poor, "facts": [dd, fact("Sacrifice", ["Persistent"], group=3), fact("Skeletal Warrior", ["CreatesUndeadMinion"], group=4, minion="Warrior", count=8)]}
    stats = {"character": {"class_name": "Witch", "ascendancy_name": "Lich"}, "offense": {"combined_dps": 50_000, "main_skill_name": "Detonate Dead"}}
    assert [rd.effective_factor(stats, c) for c in (poor, rich, poor)] == [0.0, 0.5, 0.0]
    assert rd.effective_factor(stats) is None


@pytest.mark.parametrize("name, stat", [
    ("Skyfall", "active_skill_generates_mp_%_glory_per_ward_spent"), ("Walking Calamity", "active_skill_generates_mp_%_glory_per_excess_rage"),
    ("Shock and Awe", "active_skill_generates_mp_%_glory_per_shock"), ("Eclipse", "active_skill_generates_mp_%_glory_per_darkness_gained"),
    ("Nightmare", "active_skill_generates_mp_%_glory_per_shade_created"),
])
def test_glory_from_an_unknown_source_gives_no_number(name, stat):
    got = solve([fact(name, ["Attack", "Damage"], {"active_skill_requires_X_glory": 100, stat: 5}, main=True), FILLER], [row(100_000, 1), {**FILLER_ROW, "stun_buildup": 30}])
    assert got["reachable_boss_dps"] is None and got["range"] is None and got["factor"] is None and got["confidence"] == "none"
    assert "not known" in got["loop"] and "never ready" not in got["loop"] and "needs" not in got


def test_charge_skill_with_an_unpriced_source_gives_no_number():
    main = fact("Some Spender", ["Attack", "Damage"], {"active_skill_requires_X_frenzy_charges": 1}, main=True)
    odd = fact("Odd Skill", ["GeneratesCharges"], group=5, charge_text="Gain a Frenzy Charge when something happens.")
    assert solve([main, FILLER, odd], [row(10_000, 2), FILLER_ROW])["confidence"] == "none"
    none = solve([main, FILLER], [row(10_000, 2), FILLER_ROW])
    assert none["needs"] == "Frenzy Charges" and none["reachable_boss_dps"] == 0


def _simulated_period(fill_per_s, burst, use, more=5.0, window=16.5, step=0.001):
    """Seconds between two Heavy Stuns, walked in small steps: the hammer lands first, then only the filler fills the bar."""
    t, bar = use, burst / (1 + more)
    while bar < 100:
        bar += fill_per_s * step / (1 + more if t < window else 1)
        t += step
    return t


@pytest.mark.parametrize("fill, burst", [(0.9, 25.0), (12.0, 40.0), (60.0, 100.0)])
def test_only_the_filler_and_one_hammer_fill_the_stun_bar(fill, burst):
    assert rd.buildup_period(fill, rd.STUN_AFTER, burst, 1.0) == pytest.approx(_simulated_period(fill, burst, 1.0), abs=0.01)
    hammer = fact("Hammer of the Gods", ["Attack", "Damage", "Slam"], {"active_skill_requires_X_glory": 20, "active_skill_generates_mp_%_glory_per_heavy_stun": 100}, main=True)
    got = solve([hammer, FILLER], [row(100_000, 1, stun_buildup=burst), {**FILLER_ROW, "stun_buildup": fill / 2}])
    period = _simulated_period(fill, burst, 1.0)
    assert limit(got, "20 Glory")["value"] == pytest.approx(period, abs=0.01)
    assert got["reachable_boss_dps"] == pytest.approx((100_000 + 1000 * (period - 1)) / period, abs=5)


@pytest.mark.parametrize("extra, charges_per_s, rows", [
    # 20 Power x 10% per Heavy Stun; 60% of the bar per second is one Heavy Stun per 10 s
    (fact("Boneshatter", ["Attack"], group=5, supports=[("Enduring Impact", {"surpassing_chance_x%_to_gain_endurance_charge_per_monster_power_on_heavy_stun": 10})]), 0.2, {"stun_buildup": 60}),
])
def test_enduring_impact_is_a_charge_source(extra, charges_per_s, rows):
    main = fact("Spender", ["Attack", "Damage"], {"active_skill_requires_X_endurance_charges": 1}, main=True)
    got = solve([main, extra], [row(10_000, 1, **rows)])
    assert limit(got, "Endurance")["value"] == pytest.approx(charges_per_s) and "Enduring Impact" in limit(got, "Endurance")["arithmetic"]


def test_perfect_timing_with_its_support_earns_a_charge_per_release():
    totem = fact("Ancestral Warrior Totem", ["SummonsTotem"], {"active_skill_requires_X_endurance_charges": 3, "base_number_of_totems_allowed": 1, "base_totem_duration": 12_000}, main=True)
    slam = fact("Earthquake", ["Attack", "Damage", "Melee"], group=totem["group"], skill=2)
    strike = fact("Perfect Strike", ["Attack", "Damage", "Melee", "PerfectTiming"], group=5, supports=[("Perfected Endurance", {"chance_to_gain_endurance_charge_on_perfect_timing_hit_%": 100})])
    rows = [row(0, 1), row(10_000, 1, group=totem["group"], skill=slam["skill"], name="Earthquake"), row(3000, 0.4, group=5, name="Perfect Strike")]
    got = solve([totem, slam, strike], rows)
    charges = 0.8 * 0.4  # 80% of the releases are perfect, one release every 2.5 s
    assert limit(got, "3 charges per totem")["value"] == pytest.approx(min(1, charges / 3 * 12), abs=0.001) and "Perfect Timing, 2.5 s each" in limit(got, "3 charges per totem")["arithmetic"]
    assert got["split"]["Perfect Strike"] == pytest.approx(3000)  # it is the skill used in between, so it takes no time from itself
    assert solve([totem, slam, {**strike, "supports": []}], rows, 10_000)["main_skill_dps"] == 0


def test_rage_of_a_skill_that_waits_for_charges_only_comes_while_it_strikes():
    """Eviscerate with a Rage support was counted as striking 19 times a second for ever, and so paid for itself."""
    stats = {"active_skill_requires_X_frenzy_charges": 1, "eviscerate_number_of_flickers_per_frenzy_charges_consumed": 3, "eviscerate_attack_speed_+%_final_while_flickering": 480}
    main = fact("Eviscerate", ["Attack", "Damage", "Melee"], stats, main=True, supports=[("Rage III", {"gain_x_rage_on_melee_hit": 4})])
    blood = fact("Blood Rage", ["Spell"], {"blood_rage_surpassing_chance_%_to_gain_frenzy_charge_per_rage_consumed": 5}, group=5, cast_time=0.0)
    rows = [row(10_000, 2), FILLER_ROW]
    assert solve([main, FILLER, blood], rows)["main_skill_dps"] == 0  # nothing starts it
    mark = fact("Sniper's Mark", ["Spell"], {"base_skill_effect_duration": 8000}, group=6, cast_time=0.5)
    crits = [rows[0], {**FILLER_ROW, "crit_chance": 50}]
    alone, both = solve([main, FILLER, mark], crits)["main_skill_dps"], solve([main, FILLER, mark, blood], crits)["main_skill_dps"]
    assert 0 < alone < both < 3 * alone


def test_power_leylines_siphon_elements_and_blood_rage_are_sources():
    power = fact("Spender", ["Attack", "Damage"], {"active_skill_requires_X_power_charges": 1}, main=True)
    lines = fact("Power Leylines", ["Persistent"], {"skill_leylines_lifetime_ms": 800, "skill_leylines_respawn_time_ms": 6000}, group=5)
    assert limit(solve([power, lines], [row(10_000, 1)]), "Power")["value"] == pytest.approx(1 / 6.8, abs=1e-3)
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Lightning-Infused"])
    siphon = fact("Siphon Elements", ["Persistent", "GeneratesInfusion"], {"infusion_remnants_%_chance_to_spawn_lightning_infusion_on_shocking_an_enemy": 5}, group=5)
    got = solve([comet, siphon], [row(10_000, 1, shock_chance=40), row(30_000, 1, stat_set=2)])
    assert limit(got, "Lightning-Infused")["value"] == pytest.approx(1 * 0.4 * 0.05)
    frenzy = fact("Spender", ["Attack", "Damage", "Melee"], {"active_skill_requires_X_frenzy_charges": 1}, main=True)
    angry = fact("Mace Strike", ["Attack", "Damage", "Melee"], group=2, supports=[("Rage", {"gain_x_rage_on_melee_hit": 2})])
    blood = fact("Blood Rage", ["Spell"], {"blood_rage_surpassing_chance_%_to_gain_frenzy_charge_per_rage_consumed": 5}, group=5, cast_time=0.0)
    assert limit(solve([frenzy, angry, blood], [row(10_000, 2), FILLER_ROW]), "Frenzy")["value"] == pytest.approx(2 * 2 * 0.05)


def test_a_missing_source_is_worded_as_not_found_and_widens_the_range():
    flicker = fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True)
    odd = fact("Odd Skill", ["GeneratesCharges"], group=5, charge_text="Gain a Power Charge when something happens.")
    alone, seen = solve([flicker], [row(10_000, 2)]), solve([flicker, odd], [row(10_000, 2)])
    assert "could not find a source of Power Charges" in limit(alone, "Power")["arithmetic"]
    assert "Odd Skill" in limit(seen, "Power")["arithmetic"] and "could not find" not in limit(seen, "Power")["arithmetic"] and seen["range"][1] > alone["range"][1] > 10_000
    comet = fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Fire-Infused"])
    got = solve([comet], [row(10_000, 1), row(30_000, 1, stat_set=2)])
    assert "could not find a source of Fire Infusions" in limit(got, "Fire")["source"] and got["range"][1] > 10_000


def test_flask_charge_lines_pay_for_throws():
    concoction = fact("Acidic Concoction", ["Attack", "Damage"], {"flask_throw_base_charges_used": 5}, main=True)
    got = solve([concoction], [row(20_000, 2)], lines=["Mana Flasks gain 1.5 charges per Second", "Life Flasks gain 1.5 charges per Second", "Gains 0.20 Charges per Second", "20% increased Mana Flask Charges gained"])
    # (60 charges / 60 s + (1.5 + 0.2) x 1.2) / 5; the Life Flask does not count
    assert limit(got, "flask charges")["value"] == pytest.approx((1 + 1.7 * 1.2) / 5, abs=1e-3)
    assert "could not find" in limit(solve([concoction], [row(20_000, 2)]), "flask charges")["source"]


def test_a_skill_cannot_extract_its_own_impales():
    main = fact("Impaler", ["Attack", "Damage"], {"inflict_impale_X_times_on_hit": 1}, main=True)
    hit = row(10_000, 1, phys_share=1.0)
    assert solve([main], [hit])["reachable_boss_dps"] == 10_000
    spell = fact("Bonestorm", ["Spell", "Damage"], group=2)
    assert solve([main, spell], [hit, row(9000, 1, group=2, name="Bonestorm")])["reachable_boss_dps"] == 10_000
    got = solve([main, FILLER], [hit, row(9000, 1, group=2, name="Mace Strike")])
    # one impaling hit, then one Mace Strike that extracts 30% x 80% of it: (10,000 + 9,000 + 2,400) / 2 s
    assert got["reachable_boss_dps"] == pytest.approx(10_700) and "Mace Strike" in got["loop"]


def _confidence(name, types, labels, rows, stats=None, others=()):
    return solve([fact(name, types, stats, main=True, labels=labels), *others], rows)["confidence"]


def test_every_guess_makes_the_result_estimated():
    a, two = ["Attack", "Damage"], [row(10_000, 2), row(5000, 2, stat_set=2)]
    assert _confidence("Blade Vortex", ["Spell", "Damage"], ["Vortex", "Blades"], two, others=[fact("Ethereal Knives", ["Spell", "Damage"], group=2)]) == "estimated"
    assert _confidence("Perforate", a, ["Stab", "Blood Waves"], two, others=[BLADE, PARRY]) == "estimated"
    assert _confidence("Perforate", a, ["Stab", "Drill"], two) == "estimated"
    assert _confidence("Entangle", ["Spell", "Damage"], ["Entangle", "Vines"], two) == "estimated"
    assert _confidence("Exsanguinate", ["Spell", "Damage"], None, [row(20_000, 2), row(20_000, 1, group=2, name="Bonestorm")], {"inflict_%_of_damage_as_corrupted_blood_on_hit": 100},
                       [fact("Bonestorm", ["Spell", "Damage"], group=2)]) == "estimated"
    assert _confidence("Volcanic Fissure", a, None, [row(10_000, 1), FILLER_ROW], {"volcanic_fissure_base_maximum_number_of_fissures": 8, "active_skill_aftershock_damage_+%_final": -40},
                       [fact("Sunder", ["Attack", "Damage", "Slam"], group=2)]) == "estimated"
    assert _confidence("Twister", a, None, [row(10_000, 1)], {"twister_damage_+%_final_per_whirling_slash_stage": 80}) == "estimated"
    snap = fact("Snap", ["Spell"], group=3, cast_time=0.5)
    assert _confidence("Comet", ["Spell", "Damage"], ["Comet", "Lightning-Infused"], [row(10_000, 1, shock_chance=50), row(30_000, 1, stat_set=2)], others=[snap]) == "estimated"


def test_vines_hit_at_their_own_pace():
    def vines(speed):
        main = fact("Entangle", ["Spell", "Damage"], {"entangle_vines_maximum_number_of_vines_allowed": 3, "entangle_vine_duration_ms": 1000}, main=True, labels=["Entangle", "Vines"])
        return boost(solve([main], [row(5000 * speed, speed), row(2000 * speed, speed, stat_set=2)]), "Vines")["arithmetic"]

    assert vines(1) == vines(3) and "2,000 x 3 vines / 1 s = 6,000" in vines(1)


def test_twister_hits_an_enemy_once_per_second():
    stats = {"twister_damage_+%_final_per_whirling_slash_stage": 80, "twister_hit_interval_ms": 1000}
    got = solve([fact("Twister", ["Attack", "Damage", "Projectile"], stats, main=True)], [row(5000, 1, cast_rate=2.0, average_damage=5000, duration=3.0)])
    assert got["reachable_boss_dps"] == 10_000  # one hit for each of the 2 throws a second, not two
    assert got["range"] == [5000, 30_000]  # at least PoB2's number, at most three hits in 3 s


def test_shield_wall_needs_something_to_shatter_it():
    wall = fact("Shield Wall", ["Attack", "Damage"], {"base_number_of_shield_walls_allowed": 2, "shield_wall_damage_+%_final_when_slammed": 100}, main=True)
    alone = solve([wall, FILLER], [row(30_000, 1), FILLER_ROW])
    assert alone["reachable_boss_dps"] == 0 and "Slam" in alone["needs"] and alone["range"][1] > 1000
    slam = fact("Sunder", ["Attack", "Damage", "Slam"], group=2)
    # two walls (2 s) and one Sunder (0.5 s): 2 x 30,000 x 2 / 2.5 s
    assert solve([wall, slam], [row(30_000, 1), row(1000, 2, group=2, name="Sunder")])["reachable_boss_dps"] == 48_000


def test_eviscerate_strikes_at_the_flicker_speed():
    stats = {"eviscerate_number_of_flickers_per_frenzy_charges_consumed": 2, "eviscerate_attack_speed_+%_final_while_flickering": 400, "skill_kill_zone_damage_+%_final_per_flicker": 5, "slice_delay_ms": 50}
    main = fact("Eviscerate", ["Attack", "Damage", "Melee"], stats, main=True)
    lines = ["Gain 1 Frenzy Charge every second"]
    got = solve([main], [row(20_000, 2)], lines=lines)
    # 6 strikes at 2 x 5 per second + 0.05 s = 0.65 s; 10,000 each, +12.5% on average. One full use per 3 charges = 3 s.
    assert "in 0.65 s per 3.0 s" in limit(got, "Frenzy")["arithmetic"]
    assert got["reachable_boss_dps"] == pytest.approx(60_000 * 1.125 / 3, abs=0.1)
    # With the charges set PoB2's row already is the flicker speed and the ramped hit.
    on = solve([main], [row(112_500, 10)], lines=lines, charges={"frenzy": 3})
    assert on["reachable_boss_dps"] == pytest.approx(60_000 * 1.125 / 3, abs=0.1)


def test_hexblast_cannot_use_a_blasphemy_aura():
    hexblast = fact("Hexblast", ["Spell", "Damage"], {"hexblast_damage_+%_final_while_curse_is_50%_expired": 200, "hexblast_maximum_number_of_explosions": 1}, main=True)
    aura = fact("Despair", ["AppliesCurse", "Spell", "Aura", "Persistent"], {"base_skill_effect_duration": 6000}, group=3)
    got = solve([hexblast, aura, FILLER], [row(20_000, 2), FILLER_ROW])
    assert got["needs"] == "a Curse you cast yourself" and got["reachable_boss_dps"] == 0


def test_gas_without_a_detonator_is_a_range():
    gas = fact("Gas Arrow", ["Attack", "Damage"], main=True, labels=["Arrow", "Gas Cloud", "Explosion"])
    rows = [row(10_000, 2), row(1000, 2, stat_set=2), row(30_000, 2, stat_set=3)]
    got = solve([gas], rows)
    assert got["reachable_boss_dps"] == 11_000 and got["range"] == [11_000, 41_000] and got["confidence"] == "estimated"
    det = fact("Detonator Shot", ["Attack", "Damage", "Detonator"], group=2)
    lit = solve([gas, det], [*rows, row(1000, 2, group=2, name="Detonator Shot")])
    # one arrow and one detonator shot per second: half of 11,000 + 15,000
    assert lit["reachable_boss_dps"] == 20_500


def test_an_ignite_is_kept_up_not_added_per_use():
    strike = fact("Glacial Lance", ["Attack", "Damage"], main=True, labels=["Lance", "Explosion"])
    # The explosion's 8,000 DPS are 6,000 from an Ignite that lasts 4 s and 2,000 from hits at 2 per second.
    rows = [row(10_000, 2), row(8000, 2, stat_set=2, ignite_dps=6000, ignite_duration=4.0)]
    got = solve([strike], rows, lines=["Gain 1 Frenzy Charge every second"])
    assert got["reachable_boss_dps"] == pytest.approx(10_000 + 1000 + 6000)  # once a second: half the hits, the whole Ignite
    both = solve([strike], [{**rows[0], "combined_dps": 16_000, "ignite_dps": 6000, "ignite_duration": 4.0}, rows[1]], lines=["Gain 1 Frenzy Charge every second"])
    assert both["reachable_boss_dps"] == pytest.approx(16_000 + 1000)  # both parts ignite: only one Ignite counts


def test_an_unlisted_skill_gets_its_plain_part_and_a_range():
    odd = fact("Brand New Skill", ["Attack", "Damage"], main=True, labels=["Swing", "Mystery Burst"])
    got = solve([odd], [row(10_000, 2), row(4000, 2, stat_set=2)])
    assert got["reachable_boss_dps"] == 10_000 and got["range"] == [10_000, 14_000] and got["confidence"] == "estimated"
    assert "Mystery Burst" in got["limits"][0]["factor"]
    picked = solve([{**odd, "stat_set": 2}], [row(4000, 2, stat_set=2), row(10_000, 2)], 4000)
    assert picked["reachable_boss_dps"] == 10_000


def test_wording_has_no_internal_names():
    bomb = fact("Frost Bomb", ["Spell", "Damage"], {"base_skill_detonation_time": 1000}, group=3, cast_time=0.1)
    results = [
        solve([fact("Comet", ["Spell", "Damage"], main=True, labels=["Comet", "Cold-Infused"]), bomb], [row(1000, 1), row(3000, 1, stat_set=2)]),
        solve([fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True), FILLER], [row(10_000, 2), FILLER_ROW]),
        solve([fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True), FILLER], [row(50_000, 2), FILLER_ROW]),
        solve([fact("Artillery Ballista", ["Attack", "Damage", "SummonsTotem"], main=True), FILLER], [row(5000, 1, totem_limit=3), FILLER_ROW]),
    ]
    text = json.dumps(results)
    assert "every 1th" not in text and "kept_up" not in text and "_%" not in text and "+%" not in text and "active_skill" not in text
    assert "before every cast" in results[0]["loop"]


DD_STATS = {"character": {"level": 88}, "offense": {"combined_dps": 285_000, "total_dps": 285_000, "main_skill_name": "Detonate Dead"}, "defense": {}, "skills": []}


def test_feel_audit_grades_what_is_left_when_something_is_missing():
    missing = {"reachable_boss_dps": 0.0, "range": [0.0, 62_000.0], "loop": "Detonate Dead needs corpses.", "confidence": "estimated", "needs": "corpses"}
    got = feel_audit.audit_build_feel(DD_STATS, reachable=missing)
    assert got["dps"]["graded_value"] == 0 and got["dps"]["raw_dps"] == 285_000 and got["dps"]["needs"] == "corpses"
    gate = next(g for g in got["gates"] if g["category"] == "DPS")
    assert gate["status"] == "FAIL" and "needs corpses" in gate["message"] and "needs corpses" in got["scores"]["bossing"]["note"]
    assert got["overall_score"] == pytest.approx(sum(web_guide._SCORE_WEIGHTS[k] * v["score"] for k, v in got["scores"].items()), abs=0.051)
    # The other skill of the build is what is left, and it is never a clean pass.
    strong = feel_audit.audit_build_feel(DD_STATS, reachable={**missing, "reachable_boss_dps": 5_000_000.0})
    assert strong["dps"]["graded_value"] == 5_000_000 and next(g for g in strong["gates"] if g["category"] == "DPS")["status"] == "WARN"
    # A rotation the caller brings is graded as before.
    assert feel_audit.audit_build_feel(DD_STATS, reachable=missing, guide_dps=(50_000, "Rotation"))["dps"]["graded_value"] == 50_000


def test_feel_audit_gives_no_total_when_the_rate_is_unknown():
    unknown = {"reachable_boss_dps": None, "confidence": "none", "loop": "How often it is ready is not known."}
    got = feel_audit.audit_build_feel(DD_STATS, reachable=unknown)
    assert got["dps"]["graded_on"] == "ungraded" and got["scores"]["bossing"]["score"] is None and "how often Detonate Dead is ready" in got["dps"]["note"]
    assert got["overall_score"] is None and got["grade"] is None and "not graded" in got["verdict"]
    assert web_guide._grade_words(got) == "not graded" and web_guide._grade_words({"grade": "B", "overall_score": 7.1}) == "B (7.1/10)"
    # The check itself failing says nothing about the build: PoB2's number is graded, and the note says so.
    failed = feel_audit.audit_build_feel(DD_STATS, reachable={**unknown, "error": "x"})["dps"]
    assert failed["graded_value"] == 285_000 and "could not be worked out" in failed["note"]


SACRIFICE = [fact("Sacrifice", ["Persistent"], group=3), fact("Skeletal Warrior", ["CreatesUndeadMinion"], group=4, minion="Warrior", count=8)]
WALL = fact("Shield Wall", ["Attack", "Damage"], {"base_number_of_shield_walls_allowed": 2, "shield_wall_damage_+%_final_when_slammed": 100}, main=True)


@pytest.mark.parametrize("fill_dps", [0, 1000, 30_000, 400_000])
@pytest.mark.parametrize("name, main, helpers", [
    ("corpses", fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True), SACRIFICE),
    ("walls", WALL, [fact("Seismic Cry", ["Warcry"], group=5, cast_time=0.5)]),
    ("curse", fact("Hexblast", ["Spell", "Damage"], {"hexblast_damage_+%_final_while_curse_is_50%_expired": 200, "hexblast_maximum_number_of_explosions": 1}, main=True),
     [fact("Despair", ["AppliesCurse", "Spell"], {"base_skill_effect_duration": 6000, "curse_delay_duration_ms": 1500}, group=5, cast_time=0.7)]),
    ("impales", fact("Blade Vortex", ["Spell", "Damage"], main=True, labels=["Blade Vortex", "Blades"]), [fact("Ethereal Knives", ["Spell", "Damage"], group=5)]),
])
def test_taking_away_what_a_build_needs_never_raises_its_score(name, main, helpers, fill_dps):
    rows = [row(50_000, 2), *([{**FILLER_ROW, "combined_dps": fill_dps, "average_damage": fill_dps / 2}] if fill_dps else [])]
    facts = [main, FILLER] if fill_dps else [main]

    def total(some):
        reach = solve(some, rows)
        return reach, feel_audit.audit_build_feel({**DD_STATS, "offense": {**DD_STATS["offense"], "combined_dps": 50_000, "total_dps": 50_000}}, reachable=reach)

    (whole, good), (broken, bad) = total([*facts, *helpers]), total(facts)
    assert broken["needs"] and "needs" not in whole
    assert broken["reachable_boss_dps"] <= whole["reachable_boss_dps"]
    assert bad["overall_score"] <= good["overall_score"] and "DEFCBAS".index(bad["grade"]) <= "DEFCBAS".index(good["grade"])


# -- found by the second independent review --------------------------------------------------------------------------
@pytest.mark.parametrize("main, others, lines, why", [
    (fact("Blazing Glare", ["Spell", "Damage", "InbuiltTrigger", "Triggered"], {"cast_when_hit_%": 100}, main=True), [], (), "when an enemy Hits you"),
    (fact("Thunderous Impact", ["Attack", "Damage", "InbuiltTrigger", "Triggered"], {"skill_has_trigger_from_unique_item": 1}, main=True), [],
     ("Skills which leap into the air Trigger Thunderous Impact when you land",), "when you land"),
    (fact("Profane Ritual", ["Spell", "Damage", "Triggered"], main=True, skill=2), [fact("Cast on Charm Use", ["Meta", "Triggers", "GeneratesEnergy"])], (), "Cast on Charm Use sets it off"),
])
def test_a_triggered_skill_is_not_scored_as_pressed_back_to_back(main, others, lines, why):
    got = solve([main, FILLER, *others], [row(170_000, 2, skill=main["skill"]), FILLER_ROW], lines=lines)
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and got["sheet_dps"] == 170_000
    assert "is not a button" in got["loop"] and why in got["loop"]


def test_a_trap_is_still_thrown():
    trap = fact("Fire Trap", ["Spell", "Damage", "Trapped", "InbuiltTrigger", "Triggered"], main=True)
    assert solve([trap], [row(49_000, 2)])["reachable_boss_dps"] == 49_000


def test_a_trigger_gem_uses_the_energy_rate_and_adds_the_skill_that_fills_it():
    comet = fact("Comet", ["Spell", "Damage", "Triggered"], main=True, skill=2)
    ball = fact("Ball Lightning", ["Spell", "Damage"], group=6)
    rows = [row(40_000, 2, skill=2, trigger_rate=2.0, trigger_source="Ball Lightning"), row(10_000, 5, group=6, name="Ball Lightning"), FILLER_ROW]
    got = solve([comet, fact("Elemental Invocation", ["Meta", "Triggers", "Invocation", "GeneratesEnergy"]), ball, FILLER], rows)
    # You press an Invocation yourself: 90% of its Energy is used in time. 20,000 x 2 x 0.9 + 10,000
    assert got["reachable_boss_dps"] == pytest.approx(46_000) and got["range"] == [38_000, 50_000] and got["confidence"] == "estimated"
    assert got["loop"].startswith("Ball Lightning all the time") and limit(got, "triggers per second")["value"] == pytest.approx(1.8)
    got = solve([comet, fact("Cast on Shock", ["Meta", "Triggers", "GeneratesEnergy"]), ball, FILLER], rows)
    assert got["reachable_boss_dps"] == 50_000 and got["confidence"] == "derived"  # goes off by itself
    # Without a rate PoB2 falls back to casting Comet by hand.
    assert solve([comet, fact("Cast on Shock", ["Meta", "Triggers", "GeneratesEnergy"]), ball], [row(40_000, 2, skill=2), rows[1]])["confidence"] == "none"
    # The gem itself selected in PoB2 shows no damage and gives the same answer.
    gem = fact("Cast on Shock", ["Meta", "Triggers", "GeneratesEnergy"], main=True)
    got = solve([gem, {**comet, "is_main": False}, ball], [row(0, 0), {**rows[0], "name": "Comet"}, rows[1]], 0)
    assert got["reachable_boss_dps"] == 50_000


def _context(facts, rows):
    return {"facts": facts, "rows": rows, "lines": [], "enemy": {}, "charges": {}}


def _factor(facts, rows, dps=None):
    return rd.effective_factor({"offense": {"combined_dps": dps or rows[0]["combined_dps"], "main_skill_name": facts[0]["name"]}}, _context(facts, rows))


def test_effective_factor_is_unknown_when_another_part_or_skill_carries_the_number():
    hammer = fact("Hammer of the Gods", ["Attack", "Damage", "Slam", "HasUsageCondition"], {"active_skill_requires_X_glory": 20, "active_skill_generates_mp_%_glory_per_heavy_stun": 100}, main=True)
    assert _factor([hammer, FILLER], [row(100_000, 1), {**FILLER_ROW, "stun_buildup": 30}]) == pytest.approx(0.1)  # the hammer deals 10,000 of 11,000 x 10 s
    assert _factor([hammer, FILLER], [row(100_000, 1), {**FILLER_ROW, "combined_dps": 20_000, "stun_buildup": 3}]) is None  # Mace Strike does the work
    strike = fact("Ice Strike", ["Attack", "Damage"], main=True, labels=["Ice Strike", "Third Strike"])
    assert _factor([strike], [row(10_000, 2), row(40_000, 1, stat_set=2)]) is None
    assert _factor([strike], [row(10_000, 2), row(500, 2, stat_set=2)]) is not None
    assert _factor([fact("Arc", ["Spell", "Damage"], main=True), FILLER], [row(100_000, 2), {**FILLER_ROW, "combined_dps": 90_000}]) == 1


class _Pob:
    """A PoB2 that answers reach_facts from saved rows and counts the calculations."""

    def __init__(self, facts, rows):
        self.facts, self.rows, self.asked = facts, rows, []

    def call(self, action, build_id=None, measure=()):
        assert action in ("reach_facts", "get_stats")
        if action == "get_stats":
            return {"stats": {"offense": {"combined_dps": self.rows[0]["combined_dps"], "main_skill_name": self.facts[0]["name"]}}}
        self.asked.append([list(m) for m in measure])
        return {**_context(self.facts, []), "rows": [r for r in self.rows if [r["group"], r["skill"], r["stat_set"]] in [list(m)[:3] for m in measure]]}


def test_remeasure_calculates_only_what_the_number_rests_on():
    bolt = fact("Charged Slash", ["Attack", "Damage"], main=True, labels=["Slash", "Readied Spin"])
    rows = [row(10_000, 2), row(90_000, 2, stat_set=2), FILLER_ROW]
    context = rd.reach_context(_Pob([bolt, FILLER], rows), "b")
    # Only the slash counts (nothing enters Ready Stance): one calculation instead of three.
    pob = _Pob([bolt, FILLER], [row(12_000, 2), *rows[1:]])
    got = rd.remeasure(pob, "b", context)
    assert pob.asked == [[[1, 1, 1]]] and got["reachable_boss_dps"] == 12_000 and got["sheet_dps"] == 12_000
    # A new skill makes the spin count: everything is measured, as in reachable_damage.
    pob = _Pob([bolt, FILLER, BLADE], [*rows, BLADE_ROW])
    got = rd.remeasure(pob, "b", context)
    assert len(pob.asked) == 3 and got["reachable_boss_dps"] == rd.reachable_damage(pob, "b")["reachable_boss_dps"] > 40_000


RAIN = {"active_skill_base_area_of_effect_radius": 36, "active_skill_base_secondary_area_of_effect_radius": 7, "rain_of_arrows_delay_per_arrow": 80, "rain_hit_delay_ms": 120}


def test_only_some_arrows_of_a_rain_hit_the_boss():
    rain = fact("Rain of Arrows", ["Attack", "Damage", "Area"], RAIN, main=True)
    hits = 1000 / 120
    measured = row(25_000, 1, projectiles=40, radius_m=3.6, average_damage=3000)
    measured["hit_speed"] = hits
    got = solve([rain], [measured])
    # One arrow per 0.08 s over 3.6 m, each 0.7 m wide, on a boss of 0.5 / 1.2 / 2.5 m. The boss can be hit once per 0.12 s, so the
    # arrow after a hit is lost, and after that it takes 1 / share arrows until the next hit.
    want = [1 / (0.08 * (1 + 1 / min(1, ((0.7 + boss) / 3.6) ** 2))) / hits * 25_000 for boss in (0.5, 1.2, 2.5)]
    assert got["range"] == [pytest.approx(want[0], abs=0.1), pytest.approx(want[2], abs=0.1)] and got["reachable_boss_dps"] == pytest.approx(want[1], abs=0.1)
    assert got["confidence"] == "estimated" and "impacts" in got["limits"][0]["factor"]
    # Twice the area needs twice the arrows, and a storm used as the second skill is treated the same.
    assert solve([rain], [{**measured, "radius_m": 7.2}])["reachable_boss_dps"] < want[1]
    storm = fact("Firestorm", ["Spell", "Damage", "Area"], {"active_skill_base_area_of_effect_radius": 12, "active_skill_base_secondary_area_of_effect_radius": 30,
                                                          "fire_storm_fireball_delay_ms": 200, "rain_hit_delay_ms": 150}, group=2)
    corpse = fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True)
    got = solve([corpse, storm, *SACRIFICE], [row(50_000, 2), {**row(10_000, 1, group=2, name="Firestorm", radius_m=1.2), "hit_speed": 5}])
    assert got["split"]["Firestorm"] == pytest.approx(5000 * ((1.2 + 1.2) / 3) ** 2)  # half of the time: one corpse per second


def test_hexblast_waits_for_the_curse_to_land():
    hexblast = fact("Hexblast", ["Spell", "Damage"], {"hexblast_damage_+%_final_while_curse_is_50%_expired": 200, "hexblast_maximum_number_of_explosions": 1}, main=True)
    curse = fact("Despair", ["AppliesCurse", "Spell"], {"base_skill_effect_duration": 6000, "curse_delay_duration_ms": 1500}, group=3, cast_time=0.7)
    got = solve([hexblast, curse], [row(20_000, 2)])
    # 0.7 s to curse, 1.5 s until it lands, 3 s until half of it is over: 30,000 / 5.2 s beats 10,000 / 2.2 s
    assert got["reachable_boss_dps"] == pytest.approx(30_000 / 5.2, abs=0.1) and got["confidence"] == "estimated"
    # low: Hexblast is only started when the moment has come; high: the delay is hidden by cursing again early
    assert got["range"] == [pytest.approx(30_000 / 5.7, abs=0.1), pytest.approx(10_000 / 1.2, abs=0.1)]
    assert "4.5 s after the Despair cast" in got["loop"] and "lands after 1.5 s" in got["loop"]
    # A Curse of a third of a second: the bonus is a guess, and the low end has none.
    got = solve([hexblast, {**curse, "duration_mod": 0.05}], [row(20_000, 2)])
    assert got["reachable_boss_dps"] == pytest.approx(30_000 / 2.35, abs=0.1) and got["range"][0] == pytest.approx(10_000 / 2.7, abs=0.1)


def test_the_loop_names_every_button_the_number_pays_for():
    blade = {**BLADE, "group": 1, "is_main": True, "sets": [{"index": 1, "label": "Strikes", "stats": {}}, {"index": 2, "label": "Explosion", "stats": {}}]}
    got = solve([blade, PARRY], [row(10_000, 1), row(30_000, 1, stat_set=2)])
    # 0.25 Parries a second at 0.5 s each
    assert got["reachable_boss_dps"] == pytest.approx(10_000 * 0.875 + 30_000 * 0.25) and "Parry about every 4 s" in got["loop"]


def test_charms_do_not_fill_the_mana_flask():
    concoction = fact("Acidic Concoction", ["Attack", "Damage"], {"flask_throw_base_charges_used": 5}, main=True)
    got = solve([concoction], [row(20_000, 2)], lines=["Charms gain 0.5 charges per Second", "Bonded: Charms gain 1 charge per Second"])
    assert limit(got, "flask charges")["value"] == pytest.approx(1 / 5) and "Charm" not in limit(got, "flask charges")["source"]


def test_snipes_explosion_comes_on_top_of_the_arrow():
    snipe = fact("Snipe", ["Attack", "Damage"], main=True, labels=["Arrow", "Explosion", "Icy Blast"])
    got = solve([snipe], [row(10_000, 1), row(40_000, 1, stat_set=2)])
    assert got["reachable_boss_dps"] == pytest.approx(10_000 + 40_000 * 0.85) and got["range"] == [pytest.approx(34_000), pytest.approx(50_000)]


def test_stored_damage_gives_no_number():
    ward = [fact("Iron Ward", ["Attack", "Damage"], main=True, skill=2), fact("Iron Ward", ["Buff", "Persistent"], {"warding_steel_gains_%_of_damage_from_mitigated_physical_damage": 60})]
    got = solve(ward, [row(1_900_000, 1.3, skill=2)])
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and "stored" in got["loop"]


def test_whirling_assault_says_how_wide_the_guess_is():
    got = solve([fact("Whirling Assault", ["Attack", "Damage"], main=True)], [row(8000, 2)])
    assert got["reachable_boss_dps"] == 8000 and got["range"] == [8000, 24_000] and any("spinning Strikes" in a for a in got["assumptions"])


def test_a_useless_range_names_what_decides_it():
    zombies = fact("Raise Zombie", ["Minion", "CreatesMinion"], {"base_number_of_zombies_allowed": 60, "base_skill_effect_duration": 25_000}, main=True, minion="Zombie", count=1)
    got = solve([zombies], [row(10_000, 1, minion_dps=10_000)])
    assert got["range"][1] > 10 * got["range"][0]
    assert got["range_decided_by"] == rd.ASSUMED["charges_per_s"][3] and got["range_decided_by"] in got["assumptions"][0]
    note = feel_audit.audit_build_feel(DD_STATS, reachable={**got, "needs": None})["dps"]["note"]
    assert got["range_decided_by"] in note and "Likely range" not in note
    assert "range_decided_by" not in solve([fact("Arc", ["Spell", "Damage"], main=True)], [row(8000, 2)])


@pytest.mark.parametrize("line, counted", [
    ("Gain a Power Charge on Critical Hit", True), ("30% chance to gain a Power Charge on Hit", True), ("Gain a Power Charge when you Hit a Unique Enemy", True),
    ("Gain a Power Charge when you Hit a Frozen enemy", False), ("Gain a Power Charge on Critical Hit against Shocked Enemies", False), ("Gain a Power Charge when you are Stunned", False),
])
def test_a_conditional_charge_line_is_not_counted_at_full_rate(line, counted):
    flicker = fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True)
    got = solve([flicker], [row(10_000, 2, crit_chance=50)], lines=[line])
    source = limit(got, "Power Charges")["arithmetic"]
    assert (got["reachable_boss_dps"] > 10_000) is counted and ("seen but not counted" in source) is not counted


def test_a_skill_that_hardly_shocks_is_treated_like_one_that_never_does():
    arc = fact("Arc", ["Spell", "Damage"], main=True)
    shocked = {"conditions": ["Shocked"], "shock": 50, "taken_inc": 50}
    never, hardly = (solve([arc], [row(9000, 2, shock_chance=c)], enemy=shocked) for c in (0, 0.2))
    assert never["reachable_boss_dps"] == hardly["reachable_boss_dps"] == 9000 and never["range"][0] == 6000


# -- found by the third independent review ---------------------------------------------------------------------------
SAVED = json.loads(gzip.decompress((Path(__file__).parent / "data" / "reachable_builds.json.gz").read_bytes()))
DAMAGE = ("combined_dps", "average_damage", "ignite_dps", "bleed_dps")
QUARTER = fact("Quarterstaff Strike", ["Attack", "Damage", "Melee"], group=2)


@pytest.mark.parametrize("name", sorted(SAVED))
def test_every_saved_build_says_whose_damage_it_is(name):
    """150 real builds and what PoB2 measured on them. The split adds up, and nothing of another skill is the main skill's."""
    context, stats = SAVED[name]["context"], SAVED[name]["stats"]
    got = rd.model(context, stats)
    if got["reachable_boss_dps"] is None:
        assert got["confidence"] == "none" and got["loop"] and "split" not in got
        return
    split, main = got["split"], got["main_skill"]
    assert sum(split.values()) == pytest.approx(got["reachable_boss_dps"], abs=0.06 * (len(split) + 1))
    assert next(iter(split)) == main and split[main] == got["main_skill_dps"] and min(split.values()) >= 0 and all(split)
    low, high = got["main_skill_range"]
    assert low - 0.1 <= got["main_skill_dps"] <= high + 0.1
    assert all(skill in got["loop"] for skill in split if skill != main)
    if better := got.get("better_without"):
        assert better["skill"] != main and better["dps"] > got["reachable_boss_dps"]
    if stats["offense"].get("minion"):
        return
    # Take all damage away from the main skill, and leave the others theirs: nothing may be left under its name.
    own = next((f for f in context["facts"] if f["is_main"] and f["name"] == main), None) or next(f for f in context["facts"] if f["name"] == main)
    rows = [{**r, **dict.fromkeys(DAMAGE, 0)} if (r["group"], r["skill"]) == (own["group"], own["skill"]) else r for r in context["rows"]]
    assert not rd.model({**context, "rows": rows}, {"offense": {**stats["offense"], "combined_dps": 0}}).get("main_skill_dps")


def test_a_filler_never_stands_in_for_the_main_skill():
    vortex = fact("Blade Vortex", ["Spell", "Damage"], main=True, labels=["Blade Vortex", "Blades"])
    knives, stab = fact("Ethereal Knives", ["Spell", "Damage"], group=5, supports=[("Brutality", {})]), fact("Dagger Stab", ["Attack", "Damage"], group=2)
    got = solve([vortex, knives, stab], [row(9000, 2), row(16_000, 2, stat_set=2), row(9000, 1, group=5, name="Ethereal Knives"), row(60_000, 2, group=2, name="Dagger Stab")])
    # Blades up 60% of the time: 25,000 x 0.6, and Dagger Stab in the other 40%.
    assert got["split"] == {"Blade Vortex": 15_000, "Dagger Stab": 24_000} and got["reachable_boss_dps"] == 39_000 and got["main_skill_dps"] == 15_000
    assert got["better_without"] == {"skill": "Dagger Stab", "dps": 60_000}
    assert "Ethereal Knives" in got["loop"] and "Dagger Stab" in got["loop"]


def test_flicker_strike_without_charges_is_its_own_plain_number():
    flicker = fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True)
    got = solve([flicker, QUARTER], [row(24_000, 2), row(27_000, 2, group=2, name="Quarterstaff Strike")])
    assert got["reachable_boss_dps"] == got["main_skill_dps"] == 24_000 and got["split"] == {"Flicker Strike": 24_000}
    assert got["needs"] == "Power Charges" and got["better_without"] == {"skill": "Quarterstaff Strike", "dps": 27_000}
    feel = feel_audit.audit_build_feel({**DD_STATS, "offense": {**DD_STATS["offense"], "combined_dps": 24_000}}, reachable=got)["dps"]
    assert feel["value"] == 24_000 and "What it deals without that is graded: 24,000" in feel["note"] and "Quarterstaff Strike alone deals more: 27,000" in feel["note"]


def test_the_attack_beside_a_ballista_is_named():
    ballista, shot = fact("Artillery Ballista", ["Attack", "Damage", "SummonsTotem"], main=True), fact("Crossbow Shot", ["Attack", "Damage"], group=2)
    got = solve([ballista, shot], [row(1000, 1, totem_limit=1), row(20_000, 2, group=2, name="Crossbow Shot")])
    assert got["split"] == {"Artillery Ballista": 850, "Crossbow Shot": 20_000} and got["reachable_boss_dps"] == 20_850
    assert "Crossbow Shot" in got["loop"] and "better_without" not in got
    feel = feel_audit.audit_build_feel({**DD_STATS, "offense": {**DD_STATS["offense"], "combined_dps": 1000}}, reachable=got)
    assert feel["dps"]["split"] == got["split"] and "Artillery Ballista 850 and Crossbow Shot 20,000" in feel["dps"]["note"]
    assert "Crossbow Shot 20,000" in next(g["message"] for g in feel["gates"] if g["category"] == "DPS")


def test_stored_damage_belongs_to_the_skill_that_stored_it():
    stab = fact("Impaler", ["Attack", "Damage"], {"inflict_impale_X_times_on_hit": 1}, main=True)
    got = solve([stab, FILLER], [row(10_000, 1, phys_share=1), {**FILLER_ROW, "combined_dps": 20_000, "average_damage": 10_000}])
    # One Impaler (1 s, 10,000) and one Mace Strike (0.5 s, 10,000) that releases 30% x 0.8 of the 10,000.
    assert got["split"] == {"Impaler": pytest.approx(12_400 / 1.5, abs=0.1), "Mace Strike": pytest.approx(10_000 / 1.5, abs=0.1)}
    blood = fact("Exsanguinate", ["Spell", "Damage"], {"inflict_%_of_damage_as_corrupted_blood_on_hit": 100}, main=True)
    got = solve([blood, FILLER], [row(10_000, 1), {**FILLER_ROW, "combined_dps": 10_000}])
    # Half of the time each; the 5,000 Mace Strike deals are doubled at 80% by what Exsanguinate stacked.
    assert got["split"] == {"Exsanguinate": pytest.approx(9000), "Mace Strike": pytest.approx(5000)}


def test_only_real_buttons_are_offered_instead():
    """Snap needs a Freeze, Shock or Ignite to consume, a Shade's dash is part of Shadow Assault, and a corpse skill needs corpses."""
    main = fact("Shadow Assault", ["Attack", "Damage"], main=True)
    others = [fact("Snap", ["Spell", "Damage"], group=2), fact("Shade Dash", ["Attack", "Damage"], group=1, skill=2), fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, group=3)]
    got = solve([main, *others], [row(10_000, 2), *(row(90_000, 2, group=f["group"], skill=f["skill"], name=f["name"]) for f in others)])
    assert got["reachable_boss_dps"] == 10_000 and "better_without" not in got


@pytest.mark.parametrize("was, now", [(50, 40_000), (0, 40_000)])
def test_remeasure_sees_a_weak_filler_that_a_change_makes_the_best(was, now):
    dead = fact("Detonate Dead", ["Spell", "Damage"], {"corpse_explosion_monster_life_%": 10}, main=True)
    cage, arc = fact("Bone Cage", ["Spell", "Damage"], group=5, supports=[("Brutality", {})]), fact("Arc", ["Spell", "Damage"], group=6, supports=[("Control", {})])
    facts, rows = [dead, cage, arc, *SACRIFICE], [row(50_000, 2), row(1200, 2, group=5, name="Bone Cage"), row(was, 2, group=6, name="Arc")]
    if not was:
        rows[2].update(speed=0, hit_speed=0, cast_rate=0)
    context = rd.reach_context(_Pob(facts, rows), "b")
    pob = _Pob(facts, [*rows[:2], row(now, 2, group=6, name="Arc")])
    got = rd.remeasure(pob, "b", context)
    assert got["split"] == rd.reachable_damage(pob, "b")["split"] == {"Detonate Dead": 25_000, "Arc": 20_000}


def _invoked(parts, labels, spell="Fireball", gem_types=("Meta", "Triggers", "Invocation", "GeneratesEnergy"), feeder=None, **more):
    main = fact(spell, ["Spell", "Damage", "Triggered"], main=True, skill=2, labels=labels)
    rows = [row(dps, 2, skill=2, stat_set=i, name=spell, trigger_rate=2.0, trigger_source="Ball Lightning", **extra) for i, (dps, extra) in enumerate(parts, 1)]
    gem = fact("Elemental Invocation", gem_types, {"elemental_invocation_gain_X_centienergy_per_monster_power_on_shock": 100})
    ball = fact("Ball Lightning", ["Spell", "Damage"], group=6)
    fed = row(10_000, 5, group=6, name="Ball Lightning", **(feeder or {}))
    selected = solve([main, gem, ball], [*rows, fed], **more)
    # The gem itself selected in PoB2 has to give the same answer.
    carried = solve([{**gem, "is_main": True}, {**main, "is_main": False}, ball], [row(0, 0), *rows, fed], 0, **more)
    assert {k: selected[k] for k in ("reachable_boss_dps", "range", "split", "main_skill")} == {k: carried[k] for k in ("reachable_boss_dps", "range", "split", "main_skill")}
    return selected


def test_a_triggered_spell_brings_all_its_parts():
    got = _invoked([(20_000, {}), (20_000, {}), (30_000, {})], ["Projectile", "Explosion", "Firebolts"])
    # 90% of the Energy used: 18,000, and the explosion reaches the boss 85% of the time.
    assert got["split"] == {"Fireball": 18_000 + 18_000 * 0.85, "Ball Lightning": 10_000}
    assert any('"Firebolts" (needs a Fire Infusion)' in a and "Not counted" in a for a in got["assumptions"])
    got = _invoked([(20_000, {}), (8000, {"average_damage": 0, "duration": 0.25})], ["Projectile", "Damage over Time"], "Essence Drain")
    assert got["split"]["Essence Drain"] == pytest.approx(18_000 + 8000 * 1.8 * 0.25)  # 1.8 casts a second of a 0.25 s effect


def test_the_skill_that_feeds_a_trigger_gem_is_measured_whichever_it_is():
    gem = fact("Cast on Critical", ["Meta", "Triggers", "GeneratesEnergy"], main=True)
    ball = fact("Fireball", ["Spell", "Damage", "Triggered"], skill=2)
    bolt, spark = fact("Lightning Bolt", ["Spell", "Damage"], group=2), fact("Spark", ["Spell", "Damage"], group=3)
    rows = [row(0, 0), row(4000, 2, skill=2, name="Fireball", trigger_rate=2.0, trigger_source="Spark"), row(100, 1, group=2, name="Lightning Bolt"), row(9000, 2, group=3, name="Spark")]
    pob = _Pob([gem, ball, bolt, spark], rows)
    got = rd.model(rd.reach_context(pob, "b"), {"offense": {"combined_dps": 0}})
    assert pob.asked == [[], [[1, 1, 1], [1, 2, 1], [2, 1, 1]], [[3, 1, 1]]]  # Lightning Bolt was measured as the filler, Spark is what feeds it
    assert got["split"] == {"Fireball": 4000, "Spark": 9000} and got["reachable_boss_dps"] == 13_000


def test_the_energy_from_shocks_is_a_stated_assumption():
    calm, shocking = (_invoked([(20_000, {})], ["Projectile"], feeder={"shock_chance": chance}) for chance in (0, 100))
    text = "every Shock from Ball Lightning gives Elemental Invocation Energy, also on a boss that is already Shocked"
    assert any(text in a for a in shocking["assumptions"]) and not any(text in a for a in calm["assumptions"])


def test_a_triggered_spell_profits_from_the_shock_of_the_skill_that_feeds_it():
    always = {"conditions": ["Shocked"], "shock": 50, "taken_inc": 50}
    got = _invoked([(20_000, {"shock_chance": 1})], ["Projectile"], feeder={"shock_chance": 100}, enemy=always)
    assert got["reachable_boss_dps"] == 28_000 and not any("Shock is not up" in x["factor"] for x in got["limits"])
    got = _invoked([(20_000, {})], ["Projectile"], feeder={"shock_chance": 100})
    assert got["reachable_boss_dps"] == pytest.approx(28_000 * 1.2) and "Ball Lightning" in boost(got, "own Shock")["arithmetic"]


@pytest.mark.parametrize("main", [
    fact("Ice Strike", ["Attack", "Damage"], main=True, labels=["Ice Strike", "Third Strike"]),
    fact("Flicker Strike", ["Attack", "Damage"], {"flicker_strike_additional_flickers_from_power_charges": 2}, main=True),
    fact("Shield Wall", ["Attack", "Damage"], {"base_number_of_shield_walls_allowed": 2}, main=True),
])
def test_a_weapon_that_cannot_use_the_skill_gives_no_number(main):
    rows = [row(0, 0, stat_set=part["index"]) for part in main["sets"]]
    got = solve([main, FILLER], [*rows, FILLER_ROW], 0)
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and "this weapon cannot use the skill" in got["loop"]
    assert rd.effective_factor({"offense": {"combined_dps": 0, "main_skill_name": main["name"]}}, _context([main, FILLER], [*rows, FILLER_ROW])) is None
    feel = feel_audit.audit_build_feel({**DD_STATS, "offense": {**DD_STATS["offense"], "combined_dps": 0, "total_dps": 0}}, reachable=got)
    assert feel["grade"] is feel["overall_score"] is feel["scores"]["bossing"]["score"] is None and "this weapon cannot use the skill" in feel["dps"]["note"]


@pytest.mark.parametrize("every, spread, again, share, hits", [(0.08, 0, 0.12, (1.65 / 2.51) ** 2, 3.76), (0.35, 0.15, 0.5, 1.0, 1.39), (0.2, 0, 0.15, 0.64, 3.2), (0.15, 0, 0.15, 0.5, 1 / 0.3)])
def test_impacts_right_after_a_hit_are_lost(every, spread, again, share, hits):
    """Against a simulation of 60,000 impacts, and the numbers of the reviewer's own."""
    dice, now, last, landed = random.Random(1), 0.0, -9.0, 0
    for _ in range(60_000):
        now += dice.uniform(every - spread, every + spread)
        if now - last >= again - 1e-9 and dice.random() < share:
            last, landed = now, landed + 1
    want = 1 / (every * (rd._next_chance(every, spread, again) + 1 / share - 1))
    assert want == pytest.approx(landed / now, rel=0.015) and want == pytest.approx(hits, abs=0.015)


@pytest.mark.parametrize("main, others", [
    (fact("Cast on Critical", ["Meta", "Triggers", "GeneratesEnergy"], main=True), []),
    (fact("Demon Form", ["Buff", "Persistent"], main=True), []),
    (fact("Spell Totem", ["SummonsTotem"], {"active_skill_requires_X_power_or_endurance_charges": 3}, main=True), []),
])
def test_a_skill_without_damage_in_pob2_is_not_graded(main, others):
    got = solve([main, FILLER, *others], [row(0, 0), FILLER_ROW], 0)
    assert got["reachable_boss_dps"] is None and got["confidence"] == "none"  # and not the 1,000 of Mace Strike
    feel = feel_audit.audit_build_feel({**DD_STATS, "offense": {**DD_STATS["offense"], "combined_dps": 0, "total_dps": 0, "main_skill_name": main["name"]}}, reachable=got)
    assert feel["grade"] is feel["overall_score"] is feel["dps"]["graded_value"] is None and feel["dps"]["graded_on"] == "ungraded"
    assert f"PoB2 shows no damage for {main['name']}" in feel["dps"]["note"] and "nothing says how often" not in feel["verdict"]


def test_no_damage_on_a_boss_is_never_a_good_grade():
    context, stats = SAVED["Detonate Dead (abyssal-dd)"]["context"], SAVED["Detonate Dead (abyssal-dd)"]["stats"]
    got = rd.model(context, stats)
    assert got["reachable_boss_dps"] == 0 and got["needs"] == "corpses"
    tough = {"character": {"level": 90}, "offense": {"combined_dps": 285_055, "main_skill_name": "Detonate Dead", "speed": 3, "aoe_radius_m": 3},
             "defense": {"life": 5000, "energy_shield": 5000, "movement_speed_mod": 1.3, "fire_resist": 75, "cold_resist": 75, "lightning_resist": 75, "chaos_resist": 60}}
    good = feel_audit.audit_build_feel(tough, reachable={**got, "needs": None, "reachable_boss_dps": 285_055.0, "main_skill_dps": 285_055.0, "split": {"Detonate Dead": 285_055.0}})
    bad = feel_audit.audit_build_feel(tough, reachable=got)
    assert good["grade"] in "SAB" and bad["grade"] not in "SAB" and bad["dps"]["graded_value"] == 0


# -- live PoB2 -------------------------------------------------------------------------------------------------------
def split(result):
    return result["split"]


def test_the_main_skill_stands_apart_from_what_the_rest_of_the_build_deals():
    stats = {"living_bomb_base_number_of_bombs_allowed": 1, "living_bomb_damage_threshold_%_of_ailment_threshold": 200, "base_skill_effect_duration": 15_000}
    got = solve([fact("Living Bomb", ["Spell", "Damage"], stats, main=True), FILLER], [row(60_000, 2, name="Living Bomb"), {**FILLER_ROW, "combined_dps": 4000}])
    # What sets the bomb off sets its pace; it does not get credit for the bomb's damage, nor the bomb for the filler's.
    assert split(got) == {"Living Bomb": pytest.approx(30_000 / 5.5, abs=0.1), "Mace Strike": pytest.approx(4000 * 5 / 5.5, abs=0.1)}
    assert next(iter(split(got))) == "Living Bomb" and got["main_skill_dps"] == split(got)["Living Bomb"]
    assert sum(split(got).values()) == pytest.approx(got["reachable_boss_dps"], abs=0.2)
    low, high = got["main_skill_range"]
    assert low <= got["main_skill_dps"] <= high


def test_a_bomb_is_not_a_filler_to_cast_without_a_pause():
    bomb = fact("Living Bomb", ["Spell", "Damage"], {"living_bomb_base_number_of_bombs_allowed": 1, "living_bomb_damage_threshold_%_of_ailment_threshold": 200}, group=2, cast_time=0.5)
    flame = fact("Incinerate", ["Spell", "Damage"], {"flame_blast_fuel_gained_ms_per_mana_spent": 1}, main=True)
    got = solve([flame, bomb], [row(10_000, 2, name="Incinerate"), row(100_000, 2, group=2, name="Living Bomb")])
    assert split(got).get("Living Bomb", 0) < 50_000 / 2  # 20,000 damage at 10,000 DPS + 0.5 s: one bomb of 50,000 per 2.5 s at most


def _demon(life, regen=0, spent=0):
    form = fact("Demon Form", ["Buff"], {"demon_form_life_loss_per_minute_per_stack": 600, "demon_form_spell_damage_+%_final_per_stack": 10}, group=3, cooldown=15, cast_time=0)
    fire = fact("Fireball", ["Spell", "Damage"], main=True)
    human = row(10_000, 2, name="Fireball", changed={"inDemonForm": False}, life=life, life_regen=regen, life_spent=spent)
    return solve([fire, form], [row(20_000, 2, name="Fireball"), human])


def test_a_form_that_burns_life_is_not_always_on():
    got = _demon(551)
    # 10 Life a second for each Demonflame: 10 + 20 + ... + 100 = 550 Life last 10 s. Damage ramps from 110% to 200%, so 155 / 200 of what PoB2 shows.
    up = 10 / 25
    assert got["main_skill_dps"] == pytest.approx(20_000 * (up * 1.55 / 2 + (1 - up) * 0.5), abs=0.1)
    assert "runs out" in limit(got, "Demon Form")["factor"]
    assert _demon(551, regen=1000)["main_skill_dps"] == 20_000  # regeneration that outpaces the loss keeps it on
    assert _demon(551, spent=40)["main_skill_dps"] < got["main_skill_dps"]  # Life spent on casting comes out of the same pool


def test_a_mark_that_needs_critical_hits_gives_charges_only_as_often_as_they_come():
    mark = fact("Sniper's Mark", ["Mark"], {"base_skill_effect_duration": 8000}, group=3, cooldown=6, cast_time=0.5)
    strike = fact("Eviscerate", ["Attack", "Damage"], {"active_skill_requires_X_frenzy_charges": 3}, main=True)
    def rate(crit):
        got = solve([strike, FILLER, mark], [row(50_000, 1, name="Eviscerate", crit_chance=crit), {**FILLER_ROW, "crit_chance": crit}])
        return got["main_skill_dps"]
    assert 0 < rate(5) < rate(50)
    assert rate(100) <= 50_000 / (3 * 6) * 1.01  # never faster than one Mark per cooldown


def test_a_recast_grows_one_shard_that_lands_once():
    shard = fact("Shard of Winter", ["Spell", "Damage"], {"winter_fusillade_maximum_number_of_stages": 10, "base_skill_effect_duration": 1500}, main=True)
    got = solve([shard], [row(12_000, 5, name="Shard of Winter", duration=1.5)])
    assert got["main_skill_dps"] == pytest.approx(2400 / 1.7, abs=0.1)  # 0.2 s cast + 1.5 s until it launches


@pytest.mark.parametrize("skill, known", [
    ({"id": "MeleeAtAnimationSpeed", "name": "Basic Attack", "cast_time": 1}, True),
    ({"id": "SlamOnCooldown", "name": "Slam", "cast_time": 1, "cooldown": 8}, True),
    ({"id": "GSSonicImpact", "name": "Sonic Projectile", "cast_time": 2}, False),
    ({"id": "BeastSlam", "name": "Pillar Slam", "cast_time": 1}, False),
    ({"id": "FireBolt", "name": "Fire Bolt", "cast_time": 1.4}, True),
])
def test_how_often_a_monster_uses_a_skill_is_known_only_from_the_data(skill, known):
    assert rd.rate_known(skill, [{"id": "MeleeAtAnimationSpeed", "name": "Basic Attack", "cast_time": 1}, skill]) is known


def _minion_build(name, main_stats, minion_dps, rest, *others, rows=(), **extra):
    facts = [fact(name, ["Minion"], main_stats, main=True, minion=name, count=1, **extra), *others]
    data = {"facts": facts, "rows": [row(minion_dps, 1, name=name, minion_dps=minion_dps, **({"minion_speed": 2.0})), *rows], "lines": [], "enemy": {"boss": "Pinnacle"}, "charges": {}}
    breakdown = [{"name": "Skeletal Sniper", "dps": rest, "count": 1}] if rest else []
    return rd.model(data, {"offense": {"combined_dps": minion_dps + rest, "main_skill_name": name, "full_dps": rest, "full_dps_breakdown": breakdown, "minion": {"dps_each": minion_dps, "count": 1}}})


def test_a_monster_skill_without_a_known_rate_is_a_range_from_its_basic_attack():
    every = [{"index": 1, "id": "MeleeAtAnimationSpeed", "name": "Basic Attack", "cast_time": 1}, {"index": 2, "id": "GSBoom", "name": "Boom", "cast_time": 1}]
    basic = row(4000, 1, name="Spectre: Owl", minion_dps=4000, changed={"minion_skill": 1})
    got = _minion_build("Spectre: Owl", {}, 10_000, 0, rows=[basic], minion_skills=every, minion_skill=2)
    assert got["main_skill_dps"] == pytest.approx(4000 * 0.85) and got["main_skill_range"][1] == pytest.approx(10_000, rel=0.2)
    assert "no known rate" in limit(got, "Boom")["factor"]


def test_a_djinn_strikes_only_when_the_player_uses_a_damaging_skill():
    stats = {"active_skill_tracks_number_of_damaging_skills_recently_for_minions": 1}
    idle = _minion_build("Ruzhan", stats, 8000, 5000)
    assert idle["main_skill_dps"] == 0 and "damaging Skill" in idle["needs"] and idle["reachable_boss_dps"] > 0
    fed = _minion_build("Ruzhan", stats, 8000, 0, FILLER, rows=[FILLER_ROW])
    assert fed["main_skill_dps"] == pytest.approx(8000 * 0.85) and split(fed)["Mace Strike"] == 1000


def test_beside_a_lone_granted_minion_your_own_skill_counts_less_the_time_for_curses():
    curse = fact("Despair", ["Spell", "AppliesCurse"], {"base_skill_effect_duration": 6000}, group=4, cast_time=0.7)
    alone = _minion_build("Kelari", {}, 8000, 0, FILLER, rows=[FILLER_ROW], source="Tree:1")
    assert split(alone) == {"Kelari": pytest.approx(8000 * 0.85), "Mace Strike": 1000}
    cursed = _minion_build("Kelari", {}, 8000, 0, FILLER, curse, rows=[FILLER_ROW], source="Tree:1")
    assert split(cursed)["Kelari"] == split(alone)["Kelari"] and 800 < split(cursed)["Mace Strike"] < 990
    djinn = _minion_build("Ruzhan", {"active_skill_tracks_number_of_damaging_skills_recently_for_minions": 1}, 8000, 0, FILLER, curse, rows=[FILLER_ROW])
    assert split(djinn)["Mace Strike"] == split(cursed)["Mace Strike"]
    army = _minion_build("Skeletal Brute", {}, 8000, 0, FILLER, rows=[FILLER_ROW])
    assert "Mace Strike" not in split(army)


def test_totems_that_wait_for_your_shots_need_a_projectile_attack():
    line = "Totems only use Skills when you fire an Attack Projectile"
    totem = fact("Ballista Bolt", ["Attack", "Damage", "Projectile", "SummonsTotem"], main=True)
    alone = solve([totem, FILLER], [row(3000, 2, name="Ballista Bolt", totem_limit=1), FILLER_ROW], lines=[line])
    assert alone["main_skill_dps"] == 0 and "Projectile" in alone["needs"]
    shot = fact("Crossbow Shot", ["Attack", "Damage", "Projectile"], group=2)
    fed = solve([totem, shot], [row(3000, 2, name="Ballista Bolt", totem_limit=1), row(5000, 1, group=2, name="Crossbow Shot")], lines=[line])
    assert 0 < fed["main_skill_dps"] <= 1500  # one shot a second lets half of the totem's two attacks a second happen


def test_dodging_fills_a_trigger_only_while_rolling():
    storm = fact("Comet", ["Spell", "Damage"], main=True, triggered=True)
    gem = fact("Cast on Dodge", ["Meta", "Triggers", "GeneratesEnergy"], skill=2)
    got = solve([storm, gem], [row(10_000, 0.2, name="Comet", trigger_rate=0.2, roll_time=0.5)])
    assert got["main_skill_dps"] == pytest.approx(10_000 * 0.2 * 0.5) and got["confidence"] == "estimated"


def test_a_trigger_pob2_does_not_rate_is_an_estimate_and_never_the_unlimited_number():
    slam = fact("Furious Slam", ["Attack", "Damage"], main=True, triggered=True)
    base = dict(name="Furious Slam", trigger_estimated=True, trigger_by="Feral Invocation", trigger_assumes="every hit gives Energy")
    got = solve([slam, FILLER], [row(500, 0.05, trigger_rate=0.05, **base), FILLER_ROW])
    assert got["main_skill_dps"] == pytest.approx(500 * 0.9) and got["confidence"] == "estimated" and "press it" in got["loop"]
    dead = solve([slam, FILLER], [row(500, 0.05, trigger_rate=0.05, trigger_needs_kills=True, **base), FILLER_ROW])
    assert dead["main_skill_dps"] == 0 and dead["needs"] == "kills"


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


def test_measuring_leaves_the_export_unchanged(pob):
    """A gem without a chosen part got an empty table back, and the build was then saved with statSetIndex="nil"."""
    _sorceress(pob, "xml", "Comet")
    before = json.dumps(pob.call("export_build", build_id="xml"), sort_keys=True)
    got = rd.reachable_damage(pob, "xml")
    assert got["reachable_boss_dps"] > 0
    after = json.dumps(pob.call("export_build", build_id="xml"), sort_keys=True)
    assert after == before


def test_item_lines_are_the_chosen_variant_with_its_roll(pob):
    _sorceress(pob, "lines", "Comet")
    pob.call("equip_item", build_id="lines", slot_name="Amulet", raw_text="Rarity: Unique\nTest Charm\nSolar Amulet\nVariant: Old\nVariant: Current\nSelected Variant: 2\nImplicits: 0\n"
             "{variant:1}{range:0.5}Mana Flasks gain (3-4) charges per Second\n{variant:2}{range:0.5}Mana Flasks gain (1-2) charges per Second")
    assert pob.call("reach_facts", build_id="lines")["lines"] == ["Mana Flasks gain 1.5 charges per Second"]


def test_pob2_names_the_skill_that_fills_a_trigger_gem(pob):
    _sorceress(pob, "trigger", "Spark")
    pob.call("set_skill_group", build_id="trigger", gems=[{"name": "Cast on Critical", "level": 18}, {"name": "Comet", "level": 18}], set_as_main=True)
    facts = pob.call("reach_facts", build_id="trigger")["facts"]
    comet = next(f for f in facts if f["name"] == "Comet")
    got = pob.call("reach_facts", build_id="trigger", measure=[[comet["group"], comet["skill"], 1]])["rows"][0]
    assert got["trigger_rate"] > 0 and got["trigger_source"] in {f["name"] for f in facts} - {"Comet"}


@pytest.mark.parametrize("change", ["80% increased Spell Damage", "Frost Bomb"])
def test_remeasure_equals_a_full_measurement(pob, change):
    _sorceress(pob, "again")
    pob.call("set_skill_group", build_id="again", gems=[{"name": "Spark", "level": 18}], set_as_main=False)
    context = rd.reach_context(pob, "again")
    if "%" in change:
        pob.call("set_custom_mods", build_id="again", mods=change)
    else:
        pob.call("set_skill_group", build_id="again", gems=[{"name": "Orb of Storms", "level": 18}], set_as_main=False)
    cheap, full = rd.remeasure(pob, "again", context), rd.reachable_damage(pob, "again")
    assert full["reachable_boss_dps"] > 0
    assert (cheap["reachable_boss_dps"], cheap["range"], cheap["confidence"], cheap["loop"]) == (full["reachable_boss_dps"], full["range"], full["confidence"], full["loop"])


def test_the_live_split_adds_up_with_and_without_the_trigger_gem_selected(pob):
    _sorceress(pob, "books", "Spark")
    gems = [{"name": "Cast on Critical", "level": 18}, {"name": "Fireball", "level": 18}]
    found = []
    for index in (2, 1):
        group = pob.call("set_skill_group", build_id="books", gems=gems, main_active_skill=index, set_as_main=True, **({"group_index": found[0]} if found else {}))
        found[:1] = [next(f["group"] for f in pob.call("reach_facts", build_id="books")["facts"] if f["name"] == "Fireball")]
        got = rd.reachable_damage(pob, "books")
        assert group and got["main_skill"] == "Fireball" and got["main_skill_dps"] > 0
        assert sum(got["split"].values()) == pytest.approx(got["reachable_boss_dps"], abs=0.3)
        assert any(x["factor"] == "Explosion" for x in got["boosts"])
        found.append(got["split"])
    assert found[1] == found[2]


def test_a_weapon_that_cannot_use_the_skill_does_not_break_the_stats(pob):
    pob.call("create_build", class_name="Monk", level=80, build_id="spear")
    pob.call("equip_item", build_id="spear", slot_name="Weapon 1", raw_text="Rarity: Rare\nWrong Weapon\nHardwood Spear\nImplicits: 0")
    for skill in ("Ice Strike", "Flicker Strike"):
        pob.call("set_skill_group", build_id="spear", gems=[{"name": skill, "level": 18}], set_as_main=True)
        got = rd.reachable_damage(pob, "spear")
        assert got["reachable_boss_dps"] is None and got["confidence"] == "none" and "this weapon cannot use the skill" in got["loop"]
