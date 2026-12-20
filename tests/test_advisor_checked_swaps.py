"""Advice for an existing character is checked on a copy before it is offered (pressure test of 1d34046).

A support swap that needs more Strength than the character has, a swap that changes gear or the level, a ranking measured
on the wrong skill, a campaign enemy set far above the character, unknown quest Spirit, a mana question and a player who
keeps their gear: each gets advice that the player can act on, or is held with the reason."""

from __future__ import annotations

import copy
import itertools
import json
import re
import sqlite3
from typing import Any, Iterator

import pytest

from poe2_mcp import optimizer, support_review, tree_layout, upgrades
from poe2_mcp.config import DB_PATH
from poe2_mcp.pob_client import PoB2Client

ATTRIBUTE_NODE = 722  # an Attribute passive of the tree, allocated on the fake character


@pytest.fixture(scope="module")
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


# --- A fake PoB2 that answers like the real one for one bow character ---------------------------------------------


class FakePoB:
    """Ice Shot at level 100 that runs dry against a pinnacle boss. Efficiency I halves the cost but needs 55 Strength
    (the character has 53), Mana Leech is free to use but weaker, and Efficiency II comes with a changed boot (a hidden
    gear change that must never be offered)."""

    def __init__(self, supports: tuple[str, ...] = ("Freeze", "Fork")) -> None:
        self.ids = itertools.count(1)
        self.builds: dict[str, dict[str, Any]] = {
            "orig": {"supports": list(supports), "level": 100, "attr": {"str": 53, "dex": 185, "int": 87}, "auto": True, "spirit_quests": False, "choice": {ATTRIBUTE_NODE: "dex"},
                     "disabled": set(), "config": {}}
        }  # fmt: skip
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.moves_groups = False

    def stats(self, bid: str) -> dict[str, Any]:
        s = self.builds[bid]
        sup = s["supports"]
        cost = 56 if "Efficiency I" in sup else 60 if "Efficiency II" in sup else 95
        dps = 100000.0 if "Mana Leech" in sup else 120000.0
        req_str = 55 if "Efficiency I" in sup else 50
        attrs = {**s["attr"], "req_str": req_str, "req_dex": 157, "req_int": 86}
        warnings = [f"Unmet Strength: {attrs['str']} / {req_str}"] if attrs["str"] < req_str else []
        boots = {"name": "Old Boots", "base_name": "Leather Boots", "mods": ["+20 to maximum Life"], "rarity": "RARE"}
        if "Efficiency II" in sup:
            boots = {**boots, "name": "Swapped Boots"}
        spirit = 4 if s["spirit_quests"] or 3 in s["disabled"] else -26
        groups = [
            {"index": 3, "is_main": False, "enabled": 3 not in s["disabled"], "spirit_reserved": 30, "label": "", "main_active_skill": 1,
             "gems": [{"name": "Herald of Ice", "level": 18, "quality": 0, "support": False, "enabled": True, "gem_id": "Metadata/Items/Gems/SkillGemHeraldOfIce"}]},
            {"index": 7, "is_main": True, "enabled": True, "label": "", "main_active_skill": 1, "include_in_full_dps": True,
             "gems": [{"name": "Ice Shot", "level": 20, "quality": 20, "support": False, "enabled": True, "gem_id": "Metadata/Items/Gems/SkillGemIceShot"},
                      *({"name": n, "level": 1, "quality": 0, "support": True, "enabled": True} for n in sup)]},
        ]  # fmt: skip
        return {
            "character": {"level": s["level"], "passive_points_used": 147, "ascendancy_points_used": 8, "allocated_node_ids": [ATTRIBUTE_NODE, 9999]},
            "attributes": attrs,
            "offense": {"mana_cost": cost, "speed": 2.857, "combined_dps": dps, "main_skill_name": "Ice Shot", "enemy": "Pinnacle",
                        "main_skill_stat_set_label": "Arrow", "life_cost": 0, "shock_chance_on_hit": 0, "aoe_radius_m": 0},
            "defense": {"mana_regen": 33, "mana_leech_rate": 100 if "Mana Leech" in sup else 0, "mana_unreserved": 718, "mana": 718,
                        "spirit_unreserved": spirit, "spirit_from_quests": 60 if s["spirit_quests"] else 0},
            "equipment": {"Boots": boots},
            "skills": groups,
            "warnings": warnings,
            "unused_slots": [],
        }  # fmt: skip

    def call(self, action: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((action, kw))
        bid = kw.get("build_id")
        if action == "clone_build":
            new = f"copy{next(self.ids)}"
            self.builds[new] = copy.deepcopy(self.builds[kw["source_build_id"]])
            return {"build_id": new}
        if action == "delete_session":
            self.builds.pop(bid, None)
            return {}
        if action == "import_build":
            # Only a file exported with automatic level turned off is loaded here.
            assert 'characterLevelAutoMode="false"' in kw["code_or_xml"] and kw["keep_unlinked"]
            new = f"copy{next(self.ids)}"
            self.builds[new] = copy.deepcopy(self.builds[self.exported]) | {"auto": False}
            return {"build_id": new}
        s = self.builds[bid]
        if action == "set_class":
            raise AssertionError("set_class reselects the ascendancy and drops its passives")
        if action == "set_config":
            s["config"].update(kw["config"])
            if any(k.startswith("quest") for k in kw["config"]):
                s["spirit_quests"] = True
        elif action == "set_skill_group":
            if kw["group_index"] == 7:
                s["supports"] = [g["name"] for g in kw["gems"][1:]]
                if self.moves_groups:
                    s["disabled"].add(3)  # like a skill granted by an item: re-setting its group moves another one
            elif kw.get("enabled") is False:
                s["disabled"].add(kw["group_index"])
        elif action == "modify_passives":
            for node, attr in kw["attr_switches"].items():
                old, s["choice"][int(node)] = s["choice"][int(node)], attr
                s["attr"][old] -= 5
                s["attr"][attr] += 5
        elif action == "export_build":
            self.exported = bid
            auto = "true" if s["auto"] else "false"
            return {"pob_code": "fake", "xml": f'<PathOfBuilding2><Build level="{s["level"]}" characterLevelAutoMode="{auto}"/></PathOfBuilding2>', "stats": self.stats(bid)}
        elif action != "get_stats":
            raise AssertionError(f"unexpected call {action}")
        return {"build_id": bid, "stats": self.stats(bid)}


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> FakePoB:
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    monkeypatch.setattr(support_review, "_candidates", lambda *a, **kw: ["Efficiency I", "Mana Leech", "Efficiency II"])
    monkeypatch.setattr(tree_layout, "extract_pob_attr_overrides", lambda code: {str(ATTRIBUTE_NODE): "D"})
    return FakePoB()


def test_unpayable_and_hidden_swaps_are_never_the_fix(fake: FakePoB, conn: sqlite3.Connection) -> None:
    found = support_review.review_supports(fake, conn, "orig", repair=False)
    assert found["starved"] and found["superior"]
    best = found["best_swap"]
    assert best["add"] == "Mana Leech" and "needs" not in best and "prerequisite" not in best
    # Efficiency I needs 55 Strength with 53: named with the measured shortfall, not offered.
    waiting = {r["add"]: r for r in found["needs_prerequisite"]}
    assert waiting["Efficiency I"]["needs"] == {"Strength": {"have": 53, "need": 55}}
    # Efficiency II came with a different boot on the copy: rejected with the reason.
    assert any(r["add"] == "Efficiency II" and "changes worn gear" in r["why"] for r in found["rejected"])
    assert all("Efficiency II" != r["add"] for r in found["other_swaps"])
    # The exact gems keep the skill's level and quality; only the removed support changes.
    # Mana Leech only delays the empty globe: the fix says so.
    assert best["seconds_to_empty"] < found["fight_seconds"] and "still runs out of mana" in found["fix"]
    gems = found["set_skill_setup"]["gems"]
    assert gems[0] == {"name": "Ice Shot", "level": 20, "quality": 20, "enabled": True, "gem_id": "Metadata/Items/Gems/SkillGemIceShot"}
    assert sorted(g["name"] for g in gems[1:]) == sorted(["Mana Leech", "Fork" if best["remove"] == "Freeze" else "Freeze"])
    # Measured on copies at level 100, which were all deleted; the character is untouched.
    assert set(fake.builds) == {"orig"} and fake.builds["orig"]["supports"] == ["Freeze", "Fork"] and fake.builds["orig"]["auto"]
    assert "level_note" not in found and [a for a, _ in fake.calls].count("import_build") == 1


def test_a_short_attribute_is_offered_only_with_a_tested_repair(fake: FakePoB, conn: sqlite3.Connection) -> None:
    found = support_review.review_supports(fake, conn, "orig")
    best = found["best_swap"]
    assert best["add"] == "Efficiency I" and best["mana_per_use"] == 56
    assert found["prerequisite"]["modify_passives"] == {"attr_switches": {str(ATTRIBUTE_NODE): "str"}}
    assert "same level and passive points" in found["prerequisite"]["note"]
    assert found["fix"].startswith("First switch 1 Attribute passive (1 from Dexterity) to Strength") and "Then on Ice Shot" in found["fix"]
    assert "needs_prerequisite" not in found and set(fake.builds) == {"orig"}
    assert fake.builds["orig"]["attr"]["str"] == 53


def test_charge_supports_are_kept_when_a_close_swap_exists(conn: sqlite3.Connection) -> None:
    assert support_review._keeps_charges(conn, "Falling Thunder", "Perpetual Charge")
    assert not support_review._keeps_charges(conn, "Ice Shot", "Perpetual Charge")
    assert not support_review._keeps_charges(conn, "Falling Thunder", "Ricochet II")
    assert "charges" in (support_review.support_effect_note(conn, "Perpetual Charge") or "")
    assert support_review.support_effect_note(conn, "Efficiency I") is None
    # Ricochet's terrain bounces and Freeze are effects PoB2's damage number leaves out: removing them is never free.
    assert "bounces" in (support_review.support_effect_note(conn, "Ricochet II") or "")
    assert "Freeze" in (support_review.support_effect_note(conn, "Freeze") or "")
    rows = [
        {"remove": "Perpetual Charge", "add": "Efficiency II", "fight_dps": 100.0, "dps": 50.0, "seconds_to_empty": 20.0, "uncertain": "charges"},
        {"remove": "Ricochet II", "add": "Efficiency II", "fight_dps": 95.0, "dps": 50.0, "seconds_to_empty": 18.0},
    ]
    assert support_review._choose(rows)["remove"] == "Ricochet II"
    rows[1]["fight_dps"] = 60.0
    assert support_review._choose(rows)["remove"] == "Perpetual Charge"


def test_check_change_names_every_side_effect(fake: FakePoB) -> None:
    before = fake.stats("orig")
    assert support_review.check_change(before, copy.deepcopy(before), group_index=7)["ok"]
    after = copy.deepcopy(before)
    after["character"]["level"] = 101
    after["character"]["passive_points_used"] = 150
    after["skills"][0]["gems"][0]["level"] = 19
    after["skills"][1]["gems"][0]["level"] = 18
    after["defense"]["spirit_unreserved"] = -40
    after["defense"]["mana_unreserved"] = 600
    after["offense"]["main_skill_name"] = "Herald of Ice"
    found = support_review.check_change(before, after, group_index=7)
    text = " ".join(found["problems"])
    for part in ("level from 100 to 101", "passive points used by +3", "skill group 3", "skill gem or its level", "Spirit at -40",
                 "reserves 118 more mana", "which skill is measured"):  # fmt: skip
        assert part in text, part
    after = copy.deepcopy(before)
    after["skills"][1]["gems"][1] |= {"name": "Mana Leech", "not_applied": True}
    assert "Mana Leech does not apply" in " ".join(support_review.check_change(before, after, group_index=7, removed="Freeze", added="Mana Leech")["problems"])


def test_ranked_support_rows_are_applied_to_a_copy(fake: FakePoB, conn: sqlite3.Connection) -> None:
    fake.builds["orig"]["supports"] = ["Freeze", "Perpetual Charge"]
    group = next(g for g in fake.stats("orig")["skills"] if g["index"] == 7)
    rows = [{"skill": "Ice Shot", "support": s, "replaces": r, "damage_pct": p}
            for s, r, p in (("Efficiency II", "Freeze", 30.0), ("Efficiency I", "Freeze", 20.0), ("Mana Leech", "Perpetual Charge", 10.0))]  # fmt: skip
    kept, dropped = upgrades.verify_support_rows(fake, conn, "orig", group, rows)
    assert [d["support"] for d in dropped] == ["Efficiency II"] and "changes worn gear" in dropped[0]["why"]
    by = {r["support"]: r for r in kept}
    assert by["Efficiency I"]["needs"] == {"Strength": {"have": 53, "need": 55}} and "2 more Strength" in by["Efficiency I"]["warning"]
    assert by["Mana Leech"]["removes_uncertain"] and "Removes Perpetual Charge" in by["Mana Leech"]["warning"]
    assert all(r["checked_on_copy"] for r in kept) and set(fake.builds) == {"orig"}


def test_a_minion_life_cost_cannot_be_verified_by_a_damage_delta(fake: FakePoB, conn: sqlite3.Connection) -> None:
    group = next(g for g in fake.stats("orig")["skills"] if g["index"] == 7)
    kept, dropped = upgrades.verify_support_rows(fake, conn, "orig", group, [{"support": "Minion Pact II", "damage_pct": 62}])
    assert not kept and "nearby minion" in dropped[0]["why"]


def test_a_link_that_cannot_be_reset_on_a_copy_is_never_offered(fake: FakePoB, conn: sqlite3.Connection) -> None:
    fake.moves_groups = True
    found = support_review.review_supports(fake, conn, "orig")
    assert found["starved"] and found["best_swap"] is None and not found["superior"] and "set_skill_setup" not in found
    assert "changes skill group 3" in found["unchecked"][0] and "could be checked" in found["fix"]
    group = next(g for g in fake.stats("orig")["skills"] if g["index"] == 7)
    kept, dropped = upgrades.verify_support_rows(fake, conn, "orig", group, [{"skill": "Ice Shot", "support": "Mana Leech", "replaces": "Freeze", "damage_pct": 9.0}])
    assert not dropped and kept[0]["unchecked"] and "Could not be checked on a copy" in kept[0]["warning"]
    assert set(fake.builds) == {"orig"}


def test_spirit_deficit_is_tested_with_quests_and_a_reservation_off(fake: FakePoB, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrades.profiles, "load_quest_rewards", lambda: [
        {"stat": "+30 to Spirit", "area_level": 11, "config_key": "questA", "info": "King", "description": "Act 1"},
        {"stat": "+40 to Spirit", "area_level": 101, "config_key": "questLate", "info": "Late", "description": "Act 9"},
    ])  # fmt: skip
    stats = fake.stats("orig")
    found = upgrades.spirit_check(fake, "orig", stats)
    assert found["with_quests"] == 4 and found["quests"] == ["King (Act 1, +30 to Spirit)"]
    assert found["turn_off"] == {"skill": "Herald of Ice", "group_index": 3, "spirit_after": 4}
    step = upgrades.advice(stats, "balanced", checks={"spirit": found})["next_steps"][0]
    assert step["kind"] == "spirit_overspent" and step["do"].startswith("Verify the quest rewards first")
    assert "+4" in step["why"] and "turning off Herald of Ice" in step["why"] and set(fake.builds) == {"orig"}


# --- Advice from numbers alone ----------------------------------------------------------------------------------


def _stats(level: int = 70, **offense: Any) -> dict[str, Any]:
    return {
        "character": {"level": level, "passive_points_used": 999},
        "defense": {"fire_res": 75, "cold_res": 75, "lightning_res": 75, "spirit_unreserved": 0, "phys_max_hit": 9000, "fire_max_hit": 9000,
                    "cold_max_hit": 9000, "lightning_max_hit": 9000, "mana_regen": 50, "mana_unreserved": 500},
        "offense": {"mana_cost": 10, "speed": 2, "combined_dps": 1000, "main_skill_name": "Spear Stab"} | offense,
        "skills": [
            {"index": 1, "is_main": True, "enabled": True, "gems": [{"name": "Spear Stab", "support": False}, {"name": "Maim", "support": True}]},
            {"index": 7, "is_main": False, "enabled": True, "gems": [{"name": "Companion: Gargantuan Wasp", "support": False}]},
            {"index": 11, "is_main": False, "enabled": True, "gems": [{"name": "Companion: Mighty Silverfist", "support": False}]},
        ],
        "warnings": [],
        "unused_slots": [],
    }  # fmt: skip


ITEM = {"change": "Find or craft a better item for Weapon 1", "slot": "Weapon 1", "damage_pct": 101.9, "toughness_pct": 0.0}


def test_concern_words_steer_the_advice() -> None:
    assert upgrades.concern_focus("I run out of mana on long bosses. Keep Cyclone.") == {"mana", "long_fight"}
    assert upgrades.concern_focus("My companions feel weak.") == {"companion"}
    assert upgrades.concern_focus("Why does boss damage fall short? Keep the gear.") == {"keep_gear"}
    assert upgrades.concern_focus("Keep the bow.") == {"keep_weapon"} and upgrades.concern_focus(None) == set()


def test_a_companion_question_holds_spear_rankings(conn: sqlite3.Connection) -> None:
    stats = _stats()
    issues = upgrades.target_issues(conn, stats, {"companion"})
    assert [i["kind"] for i in issues] == ["concern_mismatch"]
    assert "Spear Stab" in issues[0]["do"] and "group 7 (Companion: Gargantuan Wasp)" in issues[0]["do"]
    out = upgrades.advice(stats, "damage", ranked=[ITEM], checks={"target": issues})
    assert out["next_steps"][0]["kind"] == "concern_mismatch" and "purchases_held_back" in out and "rankings_held" in out
    assert "measured_change" not in [s["kind"] for s in out["next_steps"]]
    # Without the question the same build is fine to rank.
    assert upgrades.target_issues(conn, stats) == []


def test_a_selected_companion_measured_as_another_holds_rankings(conn: sqlite3.Connection) -> None:
    stats = _stats(main_skill_name="Mighty Silverfist")
    for g in stats["skills"]:
        g["is_main"] = g["index"] == 7
    issues = upgrades.target_issues(conn, stats, {"companion"})
    assert [i["kind"] for i in issues] == ["skill_mismatch"]
    assert "group 11" in issues[0]["do"] and issues[0]["selected"] == "Companion: Gargantuan Wasp"


def test_an_attack_with_no_damage_holds_rankings(conn: sqlite3.Connection) -> None:
    stats = _stats(combined_dps=0, speed=0, main_skill_name="Spear Stab")
    stats["unused_slots"] = ["Weapon 1: empty", "Amulet: no anoint"]
    issues = upgrades.target_issues(conn, stats)
    assert [i["kind"] for i in issues] == ["no_damage"] and "Weapon 1 looks empty" in issues[0]["do"]
    assert "invented weapon" in issues[0]["check"]


def test_a_campaign_enemy_far_above_the_character_is_named_as_the_suspect() -> None:
    line = ("Frost Bomb does nothing to enemies above level 47, but PoB2 counts it. The enemy here is level 82, "
            "so raise the gem level to cover this target or turn it off.")  # fmt: skip
    suspect = {"enemy_level": 82, "tested_level": 40, "cleared": [line]}
    out = upgrades.advice(_stats(level=40), "survival", no_effect=[line], checks={"suspect_target": suspect})
    kinds = [s["kind"] for s in out["next_steps"]]
    assert kinds[0] == "suspect_target" and "counted_but_inactive" not in kinds
    assert "level 82" in out["next_steps"][0]["do"] and "Frost Bomb" in out["next_steps"][0]["why"] and "rankings_held" in out


def _starved_review(**best: Any) -> dict[str, Any]:
    swap = {"remove": "Magnified Area II", "remove_gem_index": 5, "add": "Efficiency I", "seconds_to_empty": None, "dps": 45378.0,
            "fight_dps": 45378.0, "mana_spent_per_s": 28.0, "mana_back_per_s": 30.5, "radius_m": 3.2} | best
    return {
        "skill": "Cyclone", "enemy": "Boss", "fight_seconds": 90.0, "starved": True, "superior": True, "best_swap": swap,
        "current": {"seconds_to_empty": 37.2, "mana_spent_per_s": 51.0, "mana_back_per_s": 30.5, "dps": 45378.0, "mana_pool": 763, "radius_m": 3.6},
    }  # fmt: skip


def test_a_mana_question_is_answered_first_and_once() -> None:
    stats = _stats(main_skill_name="Cyclone")
    stats["defense"] |= {"spirit_unreserved": -100, "fire_res": 40}
    stats["warnings"] = ["PoB2: Unmet Strength: 10 / 50"]
    swap = {"change": "Cyclone: swap Magnified Area II for Efficiency I", "damage_pct": 20.0}
    out = upgrades.advice(stats, "balanced", review=_starved_review(), ranked=[swap, ITEM], focus={"mana", "long_fight"},
                          no_effect=["Something counted that does nothing"])
    kinds = [s["kind"] for s in out["next_steps"]]
    # The mana question is answered first; the setup steps follow it.
    assert kinds == ["mana_shortfall", "unmet_requirement", "spirit_overspent"]
    mana = out["next_steps"][0]
    assert mana["do"] == "Cyclone: swap Magnified Area II for Efficiency I." and "about 37 seconds" in mana["why"]
    assert "the mana does not run out" in mana["why"] and "3.6 to 3.2 m" in mana["why"]
    # A healthy build: the same swap is not repeated as the measured change.
    out = upgrades.advice(_stats(main_skill_name="Cyclone"), "balanced", review=_starved_review(), ranked=[swap, ITEM], focus={"mana"})
    assert [s["kind"] for s in out["next_steps"]] == ["mana_shortfall", "measured_change"]
    assert "Weapon 1" in out["next_steps"][1]["do"]


def test_a_repaired_swap_says_what_to_do_first_and_lists_a_lasting_alternative() -> None:
    review = _starved_review(seconds_to_empty=12.0, prerequisite={"do": "Switch 1 Attribute passive (1 from Dexterity) to Strength",
                                                                   "attr_switches": {"8616": "str"}, "note": "Tested."})
    review["sustainable_swap"] = {"remove": "Magnified Area II", "add": "Mana Leech", "mana_spent_per_s": 51.0, "mana_back_per_s": 60.0,
                                  "dps_change_pct": -4.0}  # fmt: skip
    step = upgrades.advice(_stats(), "balanced", review=review, focus={"mana"})["next_steps"][0]
    assert step["do"].startswith("First switch 1 Attribute passive") and step["prerequisite"]["attr_switches"] == {"8616": "str"}
    assert "keeps going over 90 s: Magnified Area II for Mana Leech" in step["why"] and step["sustainable_alternative"]["add"] == "Mana Leech"


def test_keeping_the_gear_leaves_out_slots_and_items() -> None:
    stats = _stats()
    stats["unused_slots"] = ["Boots: empty"]
    anoint = {"anoint": "Price of Freedom", "damage_pct": 41.7, "toughness_pct": 0.0}
    support = {"change": "Spear Stab: swap Maim for Concentrated Area", "damage_pct": 10.0}
    out = upgrades.advice(stats, "balanced", ranked=[ITEM, anoint, support], keep_gear=True)
    assert [s["do"] for s in out["next_steps"]] == ["Spear Stab: swap Maim for Concentrated Area."]
    assert "empty_slot" not in json.dumps(out)


@pytest.mark.parametrize("text, focus", [
    ("I run out of life flask charges on bosses", set()),
    ("my rage runs out", set()),
    ("sustained damage feels low", set()),
    ("I have no gear yet, what do I buy", set()),
    ("Summon Raging Spirits is my main skill", set()),
    ("I pet my dog", set()),
    ("Keep Falling Thunder and my gear", {"keep_gear"}),
    ("no gear changes please", {"keep_gear"}),
    ("don't change my gear", {"keep_gear"}),
    ("Keep Spear Stab and my companion", {"keep_companion"}),
    ("Keep my companion. My companions feel weak.", {"keep_companion", "companion"}),
    ("I go oom on bosses", {"mana"}),
    # Read as the intake reads keep requests: dying is not keeping, and a player without gear keeps none.
    ("I keep dying and need better gear", set()),
    ("I have no gear, what should I buy?", set()),
    ("Keep Spear Stab, my companions feel weak", {"companion"}),
    ("Keep the bow", {"keep_weapon"}),
])
def test_concern_words_are_narrow(text: str, focus: set[str]) -> None:
    assert upgrades.concern_focus(text) == focus


def test_a_kept_companion_does_not_replace_the_kept_main_skill(conn: sqlite3.Connection) -> None:
    stats = _stats()
    # The intake's tag text cannot tell "keep my companion" from a companion question; keep_companion and the named skill can.
    assert upgrades.target_issues(conn, stats, {"companion"}, keep_companion=True) == []
    assert upgrades.target_issues(conn, stats, {"companion"}, expected_skill="Spear Stab") == []
    note = upgrades.companions_unmeasured(conn, stats, set(), True)
    assert "Spear Stab's alone" in note and "group 7 (Companion: Gargantuan Wasp)" in note
    out = upgrades.advice(stats, "damage", ranked=[ITEM], checks={"target": [], "companions_unmeasured": note})
    assert [s["kind"] for s in out["next_steps"]] == ["measured_change"] and out["companion_note"] == note and "rankings_held" not in out


def test_an_anoint_that_gives_up_allied_damage_is_never_free() -> None:
    def anoints() -> dict[str, Any]:
        return {"now": "Warlord Leader", "upgrades": [
            {"anoint": "Inspiring Ally", "loses": ["Allies in your Presence deal 40% increased Damage"], "damage_pct": 112.0},
            {"anoint": "Bloodletting", "damage_pct": 20.0},
        ]}  # fmt: skip
    kept = anoints()
    left = upgrades._mark_ally_losses(kept, keep_companion=True)
    assert [r["anoint"] for r in kept["upgrades"]] == ["Bloodletting"] and left[0]["anoint"] == "Inspiring Ally" and "40%" in left[0]["why"]
    marked = anoints()
    assert upgrades._mark_ally_losses(marked, keep_companion=False) == []
    row = marked["upgrades"][0]
    assert row["loses_unmeasured"] and "Allies in your Presence" in row["warning"]
    out = upgrades.advice(_stats(), "damage", ranked=[row, {"change": "Spear Stab: add Brutality II", "damage_pct": 30.0}])
    assert out["next_steps"][0]["do"] == "Spear Stab: add Brutality II."


def _triggered_stats() -> dict[str, Any]:
    """Thunderstorm cast by Cast on Charm Use on the belt; the selected group is one PoB2 added without a name, showing Thorns."""
    stats = _stats(main_skill_name="Thorns", combined_dps=90.0, speed=1.0)
    stats["skills"] = [
        {"index": 1, "is_main": False, "enabled": True, "slot": "Belt", "gems": [{"name": "Cast on Charm Use", "support": False}, {"name": "Thunderstorm", "support": False}]},
        {"index": 8, "is_main": True, "enabled": True, "added_by_pob2": True, "gems": [{"name": "", "support": False}]},
    ]  # fmt: skip
    return stats


def test_a_named_skill_cast_by_a_trigger_is_pointed_to_not_the_measured_one(conn: sqlite3.Connection) -> None:
    stats = _triggered_stats()
    nameless = upgrades.target_issues(conn, stats)
    assert [i["kind"] for i in nameless] == ["skill_mismatch"] and "no named skill" in nameless[0]["do"] and "Thorns" in nameless[0]["do"]
    issue, = upgrades.target_issues(conn, stats, expected_skill="Thunderstorm")
    assert issue["kind"] == "skill_mismatch" and issue["group_index"] == 1 and issue["main_active_skill"] == 2
    assert "Belt slot" in issue["do"] and "PoB2 now shows the damage of Thorns" in issue["do"]
    assert issue["triggered_by"] == "Cast on Charm Use" and "how often that trigger fires" in issue["why"]
    out = upgrades.advice(stats, "damage", ranked=[ITEM], checks={"target": [issue]})
    assert out["next_steps"][0]["kind"] == "skill_mismatch" and "rankings_held" in out
    gone = upgrades.target_issues(conn, _stats(), expected_skill="Ice Shot")
    assert gone[0]["kind"] == "skill_mismatch" and "no skill group in this build has it" in gone[0]["do"]


def test_no_damage_reports_the_measured_use_rate_and_a_damaging_skill_to_select(conn: sqlite3.Connection) -> None:
    stats = _stats(combined_dps=0, speed=1.8, main_skill_name="Spear Stab")
    stats["skills"].append({"index": 12, "is_main": False, "enabled": True, "gems": [{"name": "Volcanic Fissure", "support": False}, {"name": "Magnified Area II", "support": True}]})
    stats["skills"].append({"index": 13, "is_main": False, "enabled": True, "gems": [{"name": "Herald of Ash", "support": False}]})
    issue, = upgrades.target_issues(conn, stats)
    assert issue["kind"] == "no_damage" and "1.8 uses per second" in issue["why"] and "0 uses per second" not in issue["why"]
    assert "group 12 (Volcanic Fissure)" in issue["do"] and "Herald of Ash" not in issue["do"] and "Gargantuan Wasp" not in issue["do"]


def test_a_wrong_stage_or_an_export_without_gear_holds_everything(conn: sqlite3.Connection) -> None:
    stats = _stats(level=92)
    stats["character"]["level_auto"] = True
    stats["unused_slots"] = ["Boots: empty"]
    issue, = upgrades.target_issues(conn, stats, expected_level=80)
    assert issue["kind"] == "level_mismatch" and "level 80" in issue["do"] and "level 92" in issue["do"] and "passive points spent" in issue["do"]
    review = _starved_review()
    out = upgrades.advice(stats, "balanced", review=review, ranked=[ITEM], checks={"target": [issue]}, focus={"mana"})
    kinds = [s["kind"] for s in out["next_steps"]]
    # Held: the hold comes first, and nothing names a swap, an empty slot or a measured change.
    assert kinds[0] == "level_mismatch" and "empty_slot" not in kinds and "measured_change" not in kinds and "rankings_held" in out
    assert "Efficiency I" not in json.dumps(out) and "sustainable_alternative" not in json.dumps(out)
    assert "automatic level" in out["level_note"]
    empty = ["Weapon 1: empty", "Helmet: empty", "Body Armour: empty", "Gloves: empty", "Boots: empty", "Ring 1: empty", "Belt: empty"]
    incomplete = _stats(level=90)
    incomplete["character"]["passive_points_used"] = 130
    incomplete["unused_slots"] = empty
    issue, = upgrades.target_issues(conn, incomplete)
    assert issue["kind"] == "export_incomplete" and issue["empty_slots"][:2] == ["Weapon 1", "Helmet"]
    incomplete["defense"]["fire_res"] = -60
    out = upgrades.advice(incomplete, "survival", checks={"target": [issue]})
    assert [s["kind"] for s in out["next_steps"]] == ["export_incomplete"]
    # A fresh, synthetic build with a bare tree is a test setup, not an incomplete export.
    fresh = _stats(level=70)
    fresh["character"]["passive_points_used"] = 0
    fresh["unused_slots"] = empty
    assert upgrades.target_issues(conn, fresh) == []


def test_mana_first_with_leech_channel_and_alternative_trade_offs(conn: sqlite3.Connection) -> None:
    review = _starved_review(seconds_to_empty=None, mana_leech_per_s=26.0, mana_back_per_s=56.5, uncertain="Freeze adds Freeze effects.")
    review["sustainable_swap"] = {"remove": "Freeze", "add": "Efficiency II", "mana_spent_per_s": 20.0, "mana_back_per_s": 30.0, "dps_change_pct": -1.0,
                                  "radius_m": 2.0, "uncertain": "Freeze adds Freeze effects.", "prerequisite": {"do": "Switch 2 Attribute passives to Strength"}}  # fmt: skip
    stats = _stats(main_skill_name="Cyclone")
    stats["defense"]["spirit_unreserved"] = -10
    step = upgrades.advice(stats, "balanced", review=review, focus={"mana"})["next_steps"][0]
    assert step["kind"] == "mana_shortfall"
    assert "only while hits keep landing: 26 of 56.5" in step["why"] and "does not run out" not in step["why"].split("A swap")[0]
    assert "Freeze adds Freeze effects." in step["why"] and "radius falls from 3.6 to 2 m" in step["why"] and "Switch 2 Attribute passives" in step["why"]
    channel = {"mana_per_use": 0, "mana_spent_per_s": 51.0}
    assert upgrades._cost_words(channel) == "holding it costs 51 mana per second" and upgrades._cost_words({"mana_per_use": 12}) == "one use costs 12"
    assert support_review._spend_change(channel | {"mana_per_use": 0.0}, {"mana_per_use": 0.0, "mana_spent_per_s": 39.0}) == "51 -> 39 mana spent per second"


def test_an_unreadable_crossbow_cost_gets_no_mana_claim() -> None:
    out = upgrades.advice(_stats(main_skill_name="Plasma Blast", mana_cost=0), "balanced", review=_starved_review() | {"cost_unknown": True},
                          checks={"mana_unknown": "Plasma Blast"}, focus={"mana"})
    step, = out["next_steps"]
    assert step["kind"] == "mana_unknown" and step["mana_cost_unverified"] and "Load skill" in step["why"]
    assert "swap" not in step["do"] and "seconds" not in step["why"]


@pytest.mark.parametrize("review", [{"starved": True}, {"starved": False, "current": {}}, {"starved": True, "current": {"seconds_to_empty": 3}}, {"reason": "none"}])
def test_a_review_without_numbers_gives_no_mana_step(review: dict[str, Any]) -> None:
    out = upgrades.advice(_stats(), "balanced", review=review, focus={"mana"})
    assert not any(s["kind"].startswith("mana") for s in out["next_steps"])


class _StatsOnly:
    """A PoB2 that only answers get_stats and a read-only export: any measurement on a held build fails the test."""

    def __init__(self, stats: dict[str, Any], xml: str = "") -> None:
        self.s, self.calls, self.xml = stats, [], xml

    def call(self, action: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(action)
        if action == "export_build":
            return {"xml": self.xml}
        if action != "get_stats":
            raise AssertionError(f"{action} on a build whose rankings are held")
        return {"stats": copy.deepcopy(self.s)}


def test_find_upgrades_exits_early_and_offers_nothing_when_held(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    stats = _triggered_stats()
    stats["unused_slots"] = ["Weapon 1: empty", "Amulet: no anoint"]
    client = _StatsOnly(stats)
    found = upgrades.find_upgrades(client, conn, "b", goal="damage", can_trade=False, expected_skill="Thunderstorm", concern="mana")
    for key in ("upgrades", "best_for_survival", "other_supports", "other_anoints", "next_passives"):
        assert found[key] == [], key
    assert "support_review" not in found and "rankings_held" in found["advice"] and set(client.calls) == {"get_stats"}
    assert found["advice"]["next_steps"][0]["kind"] == "skill_mismatch"
    assert not any(f["fix"].startswith("Use what is empty") for f in found["fix_first"]) and "http" not in json.dumps(found)
    stats["warnings"] = ["Unmet Intelligence: 74 / 157"]
    found = upgrades.find_upgrades(_StatsOnly(stats), conn, "b", can_trade=False, expected_level=18)
    # Every reason to hold is shown, first: the nameless group and the level.
    assert [s["kind"] for s in found["advice"]["next_steps"]] == ["skill_mismatch", "level_mismatch"]
    assert not found["fix_first"]


def test_find_upgrades_never_offers_supports_that_need_or_were_not_checked(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = _stats()
    stats["skills"][0]["gems"] = [{"name": "Spear Stab", "support": False, "gem_id": "x"}, {"name": "Maim", "support": True, "gem_id": "y"}]
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    monkeypatch.setattr(upgrades, "fix_first", lambda *a, **kw: [])
    monkeypatch.setattr(upgrades.support_review, "review_supports", lambda *a, **kw: {"starved": False})
    rows = [{"skill": "Spear Stab", "support": n, "replaces": None, "damage_pct": p} for n, p in (("Brutality II", 30.0), ("Heavy Swing", 20.0), ("Close Combat II", 10.0), ("Fork", 5.0))]
    monkeypatch.setattr(upgrades, "support_upgrades", lambda *a, **kw: rows)
    rows[0] |= {"needs": {"Strength": {"have": 1, "need": 2}}, "warning": "Needs 1 more Strength"}
    rows[1] |= {"unchecked": True, "warning": "Could not be checked on a copy"}
    monkeypatch.setattr(upgrades, "verify_support_rows", lambda client, conn, bid, group, found: (found, []))
    found = upgrades.find_upgrades(_StatsOnly(stats), conn, "b", areas=("supports",), can_trade=False)
    offered = [r["support"] for r in found["other_supports"]] + [u["change"] for u in found["upgrades"]]
    assert offered == ["Fork", "Spear Stab: add Close Combat II"]
    assert {r["support"] for r in found["supports_not_offered"]} == {"Brutality II", "Heavy Swing"}


def test_duplicate_supports_and_repairs_keep_their_payloads(fake: FakePoB, conn: sqlite3.Connection) -> None:
    twin = FakePoB(supports=("Freeze", "Freeze"))
    found = support_review.review_supports(twin, conn, "orig", repair=False)
    best = found["best_swap"]
    assert best["remove"] == "Freeze" and best["add"] == "Mana Leech"
    # The other Freeze stays: a link with the same support twice is not a changed support.
    assert [g["name"] for g in found["set_skill_setup"]["gems"]].count("Freeze") == 1
    assert all("changes worn gear" in r["why"] for r in found.get("rejected") or [])  # only the boot swap, never "another support"
    repaired = support_review.review_supports(fake, conn, "orig")
    assert "prerequisite" in repaired["best_swap"] and "needs" not in repaired["best_swap"]


def test_the_reviewed_group_must_be_the_measured_skill(fake: FakePoB, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = fake.stats("orig")
    stats["offense"]["main_skill_name"] = "Herald of Ice"
    out = support_review.review_supports(fake, conn, "orig", stats)
    assert not out["starved"] and "is not the skill PoB2 measures (Herald of Ice)" in out["reason"] and set(fake.builds) == {"orig"}
    from poe2_mcp import rotation_cost

    monkeypatch.setattr(rotation_cost, "crossbow_mana_unknown", lambda skill, cost: True)
    out = support_review.review_supports(fake, conn, "orig")
    assert out["cost_unknown"] and "best_swap" not in out and "sustainable_swap" not in out and set(fake.builds) == {"orig"}


def test_a_locked_copy_is_never_left_behind(fake: FakePoB) -> None:
    class Breaks(FakePoB):
        armed = False

        def call(self, action: str, **kw: Any) -> dict[str, Any]:
            if action == "get_stats" and self.armed and str(kw.get("build_id")).startswith("copy"):
                raise RuntimeError("PoB2 error after import")
            out = super().call(action, **kw)
            self.armed = self.armed or action == "import_build"
            return out

    broken = Breaks()
    with pytest.raises(RuntimeError):
        support_review.locked_copy(broken, "orig")
    assert set(broken.builds) == {"orig"}

    class NoImport(FakePoB):
        def call(self, action: str, **kw: Any) -> dict[str, Any]:
            if action == "import_build":
                raise RuntimeError("PoB2 could not load the file")
            return super().call(action, **kw)

    plain = NoImport()
    work, locked = support_review.locked_copy(plain, "orig")
    assert not locked and work in plain.builds


def test_check_change_guards_missing_values(fake: FakePoB) -> None:
    before = fake.stats("orig")
    after = copy.deepcopy(before)
    for side in (before, after):
        side["defense"].pop("mana")
    assert support_review.check_change(before, after, group_index=7)["ok"]
    after["defense"].pop("spirit_unreserved")
    assert "Spirit could not be read" in " ".join(support_review.check_change(before, after, group_index=7)["problems"])


# --- R3: holds first, incomplete imports, Essence Drain on a hold, explicit groups, side effects -----------------

LIMIT_LINE = ("Temporal Chains does nothing to enemies above level 72, but PoB2 counts it. The enemy here is level 82, "
              "so raise the gem level to cover this target or turn it off.")  # fmt: skip


def test_every_hold_reason_comes_first_even_for_a_mana_question(conn: sqlite3.Connection) -> None:
    stats = _stats(level=40, mana_cost=200, speed=3)  # runs dry
    stats["warnings"] = ["Unmet Strength: 10 / 50", "Unmet Dexterity: 10 / 60"]
    stats["defense"] |= {"spirit_unreserved": -30, "fire_res": 10}
    suspect = {"enemy_level": 82, "tested_level": 40, "cleared": [LIMIT_LINE]}
    named = upgrades.target_issues(conn, stats, expected_skill="Ice Shot")
    out = upgrades.advice(stats, "balanced", review=_starved_review(), ranked=[ITEM], no_effect=[LIMIT_LINE, "Other thing does nothing here"],
                          checks={"target": named, "suspect_target": suspect}, focus={"mana"})
    kinds = [s["kind"] for s in out["next_steps"]]
    # Both reasons to hold come first; the mana question does not push them back, and no mana step is about the wrong skill.
    assert kinds[:2] == ["skill_mismatch", "suspect_target"] and "rankings_held" in out
    assert not any(k.startswith("mana") for k in kinds) and "Efficiency I" not in json.dumps(out)
    # Without a wrong skill, the suspect target still comes before setup steps that would otherwise fill all three.
    out = upgrades.advice(stats, "balanced", no_effect=[LIMIT_LINE], checks={"suspect_target": suspect}, focus={"mana"})
    assert [s["kind"] for s in out["next_steps"]][0] == "suspect_target"
    # A level mismatch keeps the other reasons too, and more than three holds are never cut.
    level = upgrades.target_issues(conn, stats, expected_level=60, expected_skill="Ice Shot")
    out = upgrades.advice(stats, "balanced", checks={"target": level, "suspect_target": suspect})
    assert [s["kind"] for s in out["next_steps"]] == ["skill_mismatch", "level_mismatch", "suspect_target"]


@pytest.mark.parametrize("origin, checked, kept", [
    ({"missing_items": 2}, False, ["import_incomplete"]),
    ({"check_weapon_sets": (1,)}, False, ["import_incomplete"]),
    ({"passives_not_loaded": 4}, False, ["import_incomplete"]),
    ({"passives_not_loaded": 4}, True, ["import_incomplete"]),  # checking the gear does not bring the passives back
    ({"missing_items": 2}, True, None),
])
def test_an_incomplete_import_gives_no_actionable_fix(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, origin: dict[str, Any],
                                                      checked: bool, kept: list[str] | None) -> None:
    stats = _stats(level=60, mana_cost=200, speed=3)
    stats["warnings"] = ["Unmet Strength: 10 / 50"]
    stats["defense"] |= {"spirit_unreserved": -30, "fire_res": 10}
    stats["character"]["passive_points_used"] = 20
    stats["unused_slots"] = ["Boots: empty"]
    monkeypatch.setitem(upgrades.BUILD_ORIGIN, "imp", origin)
    out = upgrades.advice(stats, "balanced", build_id="imp", ranked=[ITEM], equipment_checked=checked, focus={"mana"}, review=_starved_review())
    kinds = [s["kind"] for s in out["next_steps"]]
    if kept is None:
        # Checked gear: the mana question comes first again, with the setup steps after it.
        assert kinds[:2] == ["mana_shortfall", "unmet_requirement"] and "rankings_held" not in out
        return
    assert kinds == kept and "rankings_held" in out and "purchases_held_back" in out
    text = json.dumps(out)
    for word in ("Strength", "resistance", "Spirit\":", "Efficiency", "Boots", "Weapon 1"):
        assert word not in text, word
    # find_upgrades measures nothing on it (only get_stats is answered) and fix_first names only what to check.
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    monkeypatch.setattr(upgrades, "spirit_check", lambda *a, **kw: None)
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    found = upgrades.find_upgrades(_StatsOnly(stats), conn, "imp", concern="I run out of mana", equipment_checked=checked)
    for key in ("upgrades", "best_for_survival", "other_supports", "other_anoints", "next_passives"):
        assert found[key] == [], key
    assert "support_review" not in found and "http" not in json.dumps(found)
    fixes = " ".join(f["fix"] for f in found["fix_first"])
    assert ("did not load" in fixes or "Compare the equipped items" in fixes) and "Unmet" not in fixes and "resistances" not in fixes
    assert "Use what is empty" not in fixes and "runs out of mana" not in fixes


def test_essence_drain_on_a_hold_ranks_no_rotation_and_keeps_the_window(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = _stats(level=62, main_skill_name="Essence Drain")
    stats["skills"][0]["gems"] = [{"name": "Essence Drain", "support": False}, {"name": "Temporal Chains", "support": False}]
    stats["character"]["level_auto"] = True
    suspect = {"enemy_level": 82, "tested_level": 62, "cleared": [LIMIT_LINE]}
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {"counted_but_has_no_effect": [LIMIT_LINE]})
    monkeypatch.setattr(upgrades, "suspect_target", lambda *a, **kw: suspect)
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    import poe2_mcp.skill_windows as skill_windows

    monkeypatch.setattr(skill_windows, "measure_window", lambda *a, **kw: pytest.fail("a held rotation was measured"))
    found = upgrades.find_upgrades(_StatsOnly(stats), conn, "ed", goal="damage", concern="boss, damage", active_seconds=1, period_seconds=4)
    window = found["action_window"]
    assert window["measured"] is False and window["window"] == {"active_seconds": 1, "period_seconds": 4} and "rerun" in window["note"]
    assert "rotations" not in window and "best" not in window and "rechecked on the same" not in found["window_scope"]
    assert "timed rotation" not in found["damage_is"] and found["advice"]["next_steps"][0]["kind"] == "suspect_target"
    # fix_first starts with the enemy and never says to raise a curse that only fails against the wrong target.
    first, *rest = found["fix_first"]
    assert first["fix"].startswith("Check the enemy in the configuration first") and "Temporal Chains" in first["why"]
    assert not any("raise the gem level" in f["fix"] for f in rest)


def test_expected_skill_names_ignore_repeated_spaces(conn: sqlite3.Connection) -> None:
    assert upgrades.target_issues(conn, _stats(), expected_skill="  Spear   Stab ") == []
    assert support_review._key("Companion:  Gargantuan   Wasp") == "gargantuan wasp"
    issue, = upgrades.target_issues(conn, _stats(), expected_skill="Ice   Shot")
    assert issue["expected"] == "Ice Shot"


def test_an_explicit_group_keeps_the_crossbow_mana_guard(fake: FakePoB, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2_mcp import rotation_cost

    seen: list[tuple[str, float]] = []
    monkeypatch.setattr(rotation_cost, "crossbow_mana_unknown", lambda skill, cost: seen.append((skill, cost)) or skill == "Ice Shot")
    out = support_review.review_supports(fake, conn, "orig", group_index=7)
    # Read from the copy that measures group 7, and the copy is gone.
    assert out["cost_unknown"] and out["skill"] == "Ice Shot" and "best_swap" not in out and set(fake.builds) == {"orig"}
    assert ("Ice Shot", 95.0) in seen


def test_check_change_rejects_exhausted_life_and_severe_warnings(fake: FakePoB) -> None:
    before = fake.stats("orig")
    before["defense"] |= {"life": 1000, "life_unreserved": 1000}
    after = copy.deepcopy(before)
    after["defense"]["life_unreserved"] = 0
    found = support_review.check_change(before, after, group_index=7)
    assert not found["ok"] and "reserves 1000 Life and leaves 0 unreserved" in " ".join(found["problems"])
    after["defense"]["life_unreserved"] = 600
    found = support_review.check_change(before, after, group_index=7)
    assert found["ok"] and found["new_warnings"] == ["Reserves 400 more Life: 600 of 1000 stays unreserved."]
    after = copy.deepcopy(before)
    after["warnings"] = ["Negative unreserved Mana: -12", "Some support: each use needs 3 Combo. PoB2 ignores this, so ...", "A harmless note"]
    found = support_review.check_change(before, after, group_index=7)
    assert not found["ok"] and sum("adds the warning" in p for p in found["problems"]) == 2 and found["new_warnings"] == ["A harmless note"]


def test_new_warnings_are_shown_with_the_swap(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    monkeypatch.setattr(support_review, "_candidates", lambda *a, **kw: ["Mana Leech"])

    class Warns(FakePoB):
        def stats(self, bid: str) -> dict[str, Any]:
            out = super().stats(bid)
            if "Mana Leech" in self.builds[bid]["supports"]:
                out["warnings"] = [*out["warnings"], "Mana Leech: leech is capped here"]
            return out

    fake = Warns()
    found = support_review.review_supports(fake, conn, "orig", repair=False)
    assert found["best_swap"]["new_warnings"] == ["Mana Leech: leech is capped here"] and "Also new on the copy" in found["fix"]
    group = next(g for g in fake.stats("orig")["skills"] if g["index"] == 7)
    kept, _ = upgrades.verify_support_rows(fake, conn, "orig", group, [{"skill": "Ice Shot", "support": "Mana Leech", "replaces": "Freeze", "damage_pct": 9.0}])
    assert kept[0]["new_warnings"] and "Also new on the copy: Mana Leech" in kept[0]["warning"]
    step = upgrades.advice(_stats(main_skill_name="Ice Shot"), "balanced", review=found, focus={"mana"})["next_steps"][0]
    assert step["kind"] == "mana_shortfall" and step["still_runs_out"] and "still runs out of mana within a 30 s fight" in step["why"]
    assert "leech is capped" in step["why"] and set(fake.builds) == {"orig"}


# --- Round 4: totems, minions, copies that fail, stages and wording ---------------------------------------------


def _totem_stats(shown: str = "Shockwave Slam", dps: float = 1744.0, speed: float = 0.968, cost: float = 28, level: int = 80) -> dict[str, Any]:
    stats = _stats(level=level, main_skill_name=shown, combined_dps=dps, speed=speed, mana_cost=cost)
    stats["skills"][0]["gems"] = [{"name": "Shockwave Totem", "support": False}, {"name": "Maim", "support": True}]
    return stats


def _minion_stats(dps: float) -> dict[str, Any]:
    stats = _stats(main_skill_name="Skeletal Sniper Minion", combined_dps=dps, speed=0, mana_cost=0)
    stats["skills"][0]["gems"] = [{"name": "Skeletal Sniper", "support": False}]
    return stats


def test_pob2_names_for_a_gems_own_totem_or_summon_are_the_same_skill() -> None:
    assert support_review.shows_skill("Shockwave Totem", "Shockwave Slam") and support_review.shows_skill("Artillery Ballista", "Ballista Bolt")
    assert support_review.shows_skill("Skeletal Sniper", "Skeletal Sniper Minion") and support_review.shows_skill("Spear Stab", "spear  stab")
    # Another gem of the same group, a trigger's spell or an unrelated skill is never the gem's own.
    assert not support_review.shows_skill("Cast on Charm Use", "Thunderstorm") and not support_review.shows_skill("Shockwave Totem", "Thorns")
    assert not support_review.shows_skill("Skeletal Sniper", "Skeletal Brute Minion")
    assert support_review.gem_skill("Shockwave Totem")["totem"] and support_review.gem_skill("Skeletal Sniper")["minion"]
    assert support_review.gem_skill("Spear Stab") == {"shown": set(), "totem": False, "minion": False}


def test_a_totem_or_minion_shown_by_its_own_skill_name_is_the_named_skill(conn: sqlite3.Connection) -> None:
    assert upgrades.target_issues(conn, _totem_stats(), expected_skill="Shockwave Totem") == []
    # A persistent minion deals damage with no use rate of its own: that is not "no damage".
    assert upgrades.target_issues(conn, _minion_stats(9.97), expected_skill="Skeletal Sniper") == []
    assert upgrades.target_issues(conn, _minion_stats(9.97)) == []
    assert [i["kind"] for i in upgrades.target_issues(conn, _minion_stats(0), expected_skill="Skeletal Sniper")] == ["no_damage"]
    # The totem's placement (its own name, no damage) still holds the rankings.
    issue, = upgrades.target_issues(conn, _totem_stats("Shockwave Totem", 0, 1.8, 33), expected_skill="Shockwave Totem")
    assert issue["kind"] == "no_damage"
    # A spell cast by a trigger in the selected group is not the trigger's skill, even with no readout name.
    trig = _stats(main_skill_name="Cast on Charm Use", combined_dps=50.0, speed=1.0)
    trig["skills"][0]["gems"] = [{"name": "Cast on Charm Use", "support": False}, {"name": "Thunderstorm", "support": False}]
    trig["skills"][0]["main_active_skill"] = 1
    issue, = upgrades.target_issues(conn, trig, expected_skill="Thunderstorm")
    assert issue["kind"] == "skill_mismatch" and issue["main_active_skill"] == 2
    trig_empty = copy.deepcopy(trig)
    trig_empty["offense"]["main_skill_name"] = ""
    assert [i["kind"] for i in upgrades.target_issues(conn, trig_empty, expected_skill="Thunderstorm")] == ["skill_mismatch"]
    # A non-minion skill measured in a group whose first active is a minion is not treated as a minion.
    mixed = _stats(main_skill_name="Fireball", combined_dps=100.0, speed=0)
    mixed["skills"][0]["gems"] = [{"name": "Skeletal Sniper", "support": False}, {"name": "Fireball", "support": False}]
    assert {i["kind"] for i in upgrades.target_issues(conn, mixed, {"companion"})} == {"no_damage", "concern_mismatch"}
    # A totem named while PoB2 shows a skill that is not the totem's own stays a mismatch.
    assert [i["kind"] for i in upgrades.target_issues(conn, _totem_stats("Thorns"), expected_skill="Shockwave Totem")] == ["skill_mismatch"]


def test_a_totems_mana_is_never_read_as_a_use_rate(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    attack = support_review.placement_cost_unknown(_totem_stats())
    assert attack and "the attack the totem makes" in attack and "No time to empty" in attack
    placed = support_review.placement_cost_unknown(_totem_stats("Shockwave Totem", 0, 1.8, 33))
    assert placed and "one placement of Shockwave Totem as 33 mana" in placed and "placement rate" in placed
    assert support_review.placement_cost_unknown(_stats()) is None
    client = _StatsOnly(_totem_stats(cost=28, speed=5.0))
    review = support_review.review_supports(client, conn, "b", copy.deepcopy(client.s))
    assert review["cost_unknown"] and review["skill"] == "Shockwave Totem" and client.calls == []
    # PoB2's numbers alone would say it runs dry: no such claim is made for a totem.
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    dry = _totem_stats(cost=28, speed=5.0)
    dry["defense"]["mana_regen"] = 1
    assert upgrades.runs_dry(dry)
    fixes = upgrades.fix_first(_StatsOnly(dry), conn, "b", review=review, mana_first=True)
    assert not any("mana" in f["fix"] for f in fixes)
    spear = _stats(mana_cost=28, speed=5.0)
    spear["defense"]["mana_regen"] = 1
    assert any("runs out of mana" in f["fix"] for f in upgrades.fix_first(_StatsOnly(spear), conn, "b"))
    out = upgrades.advice(dry, "balanced", review=review, checks={"mana_unknown": "Shockwave Totem", "mana_unknown_why": placed}, focus={"mana"})
    step = out["next_steps"][0]
    assert step["kind"] == "mana_unknown" and "placement rate" in step["why"] and "Load skill" not in step["why"]


def test_the_mana_fix_comes_first_in_both_lists_when_asked(fake: FakePoB, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    review = _starved_review()
    plain = upgrades.fix_first(fake, conn, "orig", review=review)
    first = upgrades.fix_first(fake, conn, "orig", review=review, mana_first=True)
    assert "Spirit" in plain[0]["fix"] and "runs out of mana" in first[0]["fix"] and "Spirit" in first[1]["fix"]
    assert sorted(f["fix"] for f in plain) == sorted(f["fix"] for f in first)
    assert "37 seconds" in first[0]["fix"] and set(fake.builds) == {"orig"}


class _Refuses(FakePoB):
    """PoB2 refuses some links on a copy, as it does for a gem it does not recognise."""

    def __init__(self, refuse: Any) -> None:
        super().__init__()
        self.refuse = refuse

    def call(self, action: str, **kw: Any) -> dict[str, Any]:
        if action == "set_skill_group" and self.refuse(kw):
            self.calls.append((action, kw))
            raise RuntimeError("C:/Users/someone/pob/Modules/CalcSetup.lua:812: unrecognized gem")
        return super().call(action, **kw)


def test_a_copy_pob2_refuses_offers_nothing_and_leaves_no_copy(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    monkeypatch.setattr(support_review, "_candidates", lambda *a, **kw: ["Efficiency I", "Mana Leech", "Efficiency II"])
    monkeypatch.setattr(tree_layout, "extract_pob_attr_overrides", lambda code: {str(ATTRIBUTE_NODE): "D"})
    nothing = _Refuses(lambda kw: True)
    group = next(g for g in nothing.stats("orig")["skills"] if g["index"] == 7)
    assert upgrades.verify_support_rows(nothing, conn, "orig", group, []) == ([], []) and nothing.calls == []
    rows = [{"skill": "Ice Shot", "support": "Mana Leech", "replaces": "Freeze", "damage_pct": 9.0}]
    kept, dropped = upgrades.verify_support_rows(nothing, conn, "orig", group, rows)
    assert kept == [] and "Could not be checked on a copy" in dropped[0]["why"] and "unrecognized gem" in dropped[0]["why"]
    assert "someone" not in dropped[0]["why"] and set(nothing.builds) == {"orig"}
    found = support_review.review_supports(nothing, conn, "orig", repair=False)
    assert found["starved"] and found.get("unavailable") and found["best_swap"] is None and "set_skill_setup" not in found and "unrecognized gem" in found["unchecked"][0]
    assert "No swap for Ice Shot could be checked" in found["fix"] and "someone" not in json.dumps(found) and set(nothing.builds) == {"orig"}
    other = support_review.review_supports(nothing, conn, "orig", group_index=3, repair=False)
    assert not other["starved"] and other.get("unavailable") and "best_swap" not in other and "unrecognized gem" in other["reason"]
    assert "someone" not in other["reason"] and set(nothing.builds) == {"orig"}
    # One support PoB2 refuses is a rejected swap; the others are still measured.
    one = _Refuses(lambda kw: any(g.get("name") == "Mana Leech" for g in kw["gems"]))
    found = support_review.review_supports(one, conn, "orig", repair=False)
    refused = [r for r in found["rejected"] if r.get("add") == "Mana Leech"]
    assert refused and all("PoB2 could not apply it on a copy" in r["why"] for r in refused)
    assert found["best_swap"] is None or found["best_swap"]["add"] != "Mana Leech"
    assert set(one.builds) == {"orig"}


class _AreaPoB(FakePoB):
    """Ice Shot with an area radius that Mana Leech shrinks on the copy."""

    def stats(self, bid: str) -> dict[str, Any]:
        s = super().stats(bid)
        s["offense"]["aoe_radius_m"] = 2.0 if "Mana Leech" in self.builds[bid]["supports"] else 3.6
        return s


def test_a_smaller_area_is_named_with_the_support_change(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    area = _AreaPoB()
    group = next(g for g in area.stats("orig")["skills"] if g["index"] == 7)
    kept, _ = upgrades.verify_support_rows(area, conn, "orig", group, [{"skill": "Ice Shot", "support": "Mana Leech", "replaces": "Freeze", "damage_pct": 9.0}])
    assert kept[0]["area_radius_m"] == {"before": 3.6, "after": 2.0} and "Area radius falls from 3.6 to 2.0 m" in kept[0]["warning"]
    # PoB2 shows no radius for the skill: the support's own stats say the area shrinks.
    plain = FakePoB()
    kept, _ = upgrades.verify_support_rows(plain, conn, "orig", group, [{"skill": "Ice Shot", "support": "Concentrated Area", "replaces": "Fork", "damage_pct": 30.0}])
    assert kept[0]["area_change"]["less_area_pct"] == 50 and "50% smaller" in kept[0]["warning"] and "fewer enemies" in kept[0]["warning"]
    assert upgrades._area_cut(conn, "Efficiency I", "Freeze") is None
    assert upgrades._area_cut(conn, "Mana Leech", "Magnified Area II")["lost_increased_area_pct"] == 45
    step = upgrades.advice(_stats(), "damage", ranked=[{"change": "Spear Stab: add Concentrated Area", "cost": "a support gem", "damage_pct": 36.6,
                                                        "warning": kept[0]["warning"], "area_change": kept[0]["area_change"]}])["next_steps"][0]  # fmt: skip
    assert step["kind"] == "measured_change" and "own the support gem" in step["check"] and "50% smaller" in step["trade_off"]
    assert step["area_change"]["less_area_pct"] == 50


@pytest.mark.parametrize("text, skill, focus", [
    ("keep raise zombie", "Raise Zombie", set()),
    ("keep raise zombie", None, {"companion"}),
    ("I never run out of mana, but bosses take forever", None, set()),
    ("I don\u2019t go oom", None, set()),
    ("mana is fine", None, set()),
    ("No mana issues. Long boss fights are slow.", None, {"long_fight"}),
    ("I don't have mana issues", None, set()),
    ("mana isn't a problem", None, set()),
    ("mana's fine", None, set()),
    ("I can't stop running out of mana", None, {"mana"}),
    ("not sure why I run out of mana", None, {"mana"}),
])  # fmt: skip
def test_a_named_skill_and_a_denied_mana_problem_are_not_concerns(text: str, skill: str | None, focus: set[str]) -> None:
    assert upgrades.concern_focus(text, skill) == focus


@pytest.mark.parametrize("t, words", [(3.7, "3.7 seconds"), (37.2, "37 seconds"), (1.0, "1 second"), (0.3, "under a second"), (0.5, "under a second"), (0.6, "under a second"), (9.96, "10 seconds")])
def test_times_are_said_with_the_precision_they_have(t: float, words: str) -> None:
    assert upgrades._seconds(t) == words


STAGED = """<PathOfBuilding2><Build level="92" className="Warrior"/>
<Tree activeSpec="3"><Spec title="{1} 1. L20 - Act 1" nodes="1,2"/><Spec title="{2} 2. L80 - Early   mapping" nodes="1,2"/>
<Spec title="{3} 3. L92 - T15 mapping" nodes="1,2,3"/><Spec title="someone@example.com L70" nodes="1"/></Tree>
<Skills activeSkillSet="3"><SkillSet id="1" title="{1} Act 1"/><SkillSet id="2" title="{2} Early mapping"/><SkillSet id="3" title="{3} T15"/></Skills>
<Items activeItemSet="3"><ItemSet id="1" title="{1} a"/><ItemSet id="2" title="{2} b"/><ItemSet id="3" title="{3} c"/></Items>
</PathOfBuilding2>"""


def _staged(spec: int, skill: int, item: int) -> str:
    """STAGED with another tree, skill set and item set selected, each on its own."""
    return STAGED.replace('activeSpec="3"', f'activeSpec="{spec}"').replace('activeSkillSet="3"', f'activeSkillSet="{skill}"').replace(
        'activeItemSet="3"', f'activeItemSet="{item}"')


def _staged_totem(level: int, auto: bool | None) -> dict[str, Any]:
    """The Shockwave Totem build loaded at `level`, with a damaging skill of another group a 0 could tempt advice towards."""
    stats = _totem_stats("Shockwave Totem", 0, 1.8, 33, level=level)
    if auto is not None:
        stats["character"]["level_auto"] = auto
    stats["skills"].append({"index": 12, "is_main": False, "enabled": True, "gems": [{"name": "Volcanic Fissure", "support": False}, {"name": "Magnified Area II", "support": True}]})
    return stats


def test_the_files_own_stage_for_the_players_level_is_named(conn: sqlite3.Connection) -> None:
    stage = upgrades.stage_for_level(STAGED, 80)
    assert stage == {"title": "2. L80 - Early mapping", "level": 80, "tree_spec": 2, "skill_set": 2, "item_set": 2, "exact": True,
                     "loaded": "3. L92 - T15 mapping", "to_switch": ["tree_spec", "skill_set", "item_set"]}  # fmt: skip
    below = upgrades.stage_for_level(STAGED, 75)
    # The title with personal data is never a stage, nor named.
    assert below and below["title"] == "1. L20 - Act 1" and not below["exact"] and "someone" not in json.dumps(below)
    assert upgrades.stage_for_level("<!DOCTYPE x [<!ENTITY a 'b'>]>" + STAGED, 80) is None and upgrades.stage_for_level("<oops", 80) is None
    assert upgrades.stage_for_level(STAGED.replace("L80", "Mid").replace("L20", "Start"), 80) is None
    assert upgrades.guide_stage(_StatsOnly({}, xml=STAGED), "b", 80) == stage
    stats = _staged_totem(92, True)
    level, damage = upgrades.target_issues(conn, stats, expected_skill="Shockwave Totem", expected_level=80, stage=stage)
    assert level["kind"] == "level_mismatch" and damage["kind"] == "no_damage" and level["action"] == "load_stage" and level["level_mode"] == "automatic"
    # The exact stage leads, by its set numbers, and the level must then match exactly.
    assert level["do"].startswith('Load the file\'s stage for level 80, "2. L80 - Early mapping"')
    assert "switch to passive tree 2, skill set 2 and item set 2" in level["do"] and "leaving the original file as it is" in level["do"]
    assert "level then follows the new tree's passive points. Check that PoB2 shows level 80" in level["do"]
    assert "or close to it" not in level["check"] and "level 80 exactly" in level["check"]
    assert level["stage_to_load"] == stage and '"2. L80 - Early mapping"' in damage["why"] and damage["measured_at_level"] == 92
    # The 0 was measured on the wrong stage: the named skill is kept and checked there, and no other skill is offered.
    assert damage["do"].startswith("Keep Shockwave Totem for now") and '"2. L80 - Early mapping"' in damage["do"]
    assert "group 12" not in json.dumps(damage) and "Volcanic Fissure" not in json.dumps(damage) and "instead" not in damage["do"]
    plain, _ = upgrades.target_issues(conn, stats, expected_skill="Shockwave Totem", expected_level=80)
    assert plain["action"] == "import_or_set_level" and "could not identify a stage for level 80" in plain["do"] and "stage_to_load" not in plain


def test_a_fixed_level_is_said_to_stay_when_the_tree_is_switched(conn: sqlite3.Connection) -> None:
    stage = upgrades.stage_for_level(STAGED, 80)
    level, _ = upgrades.target_issues(conn, _staged_totem(92, False), expected_skill="Shockwave Totem", expected_level=80, stage=stage)
    assert level["action"] == "load_stage" and level["level_mode"] == "fixed" and "set in the file" in level["do"]
    assert "switching the passive tree does not change it" in level["do"] and "Also set the character level to 80 on the copy." in level["do"]
    assert "automatic" not in level["do"] and "passive points spent" not in level["do"]
    # Unknown mode: no claim about how the level is set, but still the exact level.
    unknown, _ = upgrades.target_issues(conn, _staged_totem(92, None), expected_skill="Shockwave Totem", expected_level=80, stage=stage)
    assert "level_mode" not in unknown and "If PoB2 then shows another level, set the character level to 80" in unknown["do"]


def test_only_the_stage_sets_not_selected_are_switched() -> None:
    # The L80 tree is selected, but the skills and items are still the L92 ones: switch only those.
    stage = upgrades.stage_for_level(_staged(2, 3, 3), 80)
    assert stage and stage["exact"] and stage["to_switch"] == ["skill_set", "item_set"] and "loaded" not in stage
    issue = upgrades._level_issue({"level": 92, "level_auto": True}, 80, 92, stage)
    assert "switch to skill set 2 and item set 2 (passive tree 2 is already selected)" in issue["do"] and issue["action"] == "load_stage"
    # The same tree stays selected, so an automatic level does not move with the switch: the level is set too.
    assert "the automatic level stays at 92. Also set the character level to 80 (turn the automatic level off)" in issue["do"]
    # Sets matched by the same title, not by a loadout marker, with set ids that are not their positions.
    plain = """<PathOfBuilding2><Build level="92"/><Tree activeSpec="2"><Spec title="L80 Mapping" nodes="1"/><Spec title="L92 T15" nodes="1,2"/></Tree>
<Skills activeSkillSet="4"><SkillSet id="7" title="L80  mapping"/><SkillSet id="4" title="L92 T15"/></Skills>
<Items activeItemSet="9"><ItemSet id="9" title="L80 Mapping"/><ItemSet id="3" title="L92 T15"/></Items></PathOfBuilding2>"""
    same = upgrades.stage_for_level(plain, 80)
    assert same == {"title": "L80 Mapping", "level": 80, "tree_spec": 1, "skill_set": 7, "item_set": 9, "exact": True, "loaded": "L92 T15",
                    "to_switch": ["tree_spec", "skill_set"]}  # fmt: skip
    issue = upgrades._level_issue({"level": 92, "level_auto": True}, 80, 92, same)
    assert "switch to passive tree 1 and skill set 7 (item set 9 is already selected)" in issue["do"]


def test_an_exact_stage_already_selected_is_never_named_to_reload() -> None:
    stage = upgrades.stage_for_level(_staged(2, 2, 2), 80)
    assert stage and stage["exact"] and stage["to_switch"] == [] and "loaded" not in stage
    # PoB2 shows level 92 on the L80 stage: the level, not the stage, is what to change.
    auto = upgrades._level_issue({"level": 92, "level_auto": True}, 80, 92, stage)
    assert auto["action"] == "set_level" and "stage_to_load" not in auto and auto["stage_loaded"] == stage
    assert auto["do"].startswith('Do not reload "2. L80 - Early mapping"') and "already selected" in auto["do"] and "switch to" not in auto["do"]
    assert "set the character level to 80 (turn the automatic level off)" in auto["do"] and "import your current character at level 80" in auto["do"]
    assert "level 80 exactly" in auto["check"]
    fixed = upgrades._level_issue({"level": 92, "level_auto": False}, 80, 92, stage)
    assert fixed["action"] == "set_level" and "set the character level to 80 and keep" in fixed["do"] and "passive points" not in fixed["do"]


def test_duplicate_level_and_shared_tree_keep_the_active_loadout() -> None:
    rich = _staged(2, 2, 2).replace("L20 - Act 1", "L80 - Budget")
    for level in (80, 85):
        picked = upgrades.stage_for_level(rich, level)
        assert picked and picked["tree_spec"] == 2 and picked["to_switch"] == []
        assert "stage_to_load" not in upgrades._level_issue({"level_auto": False}, level, 92, picked)

    shared = _staged(2, 2, 2).replace("{2} 2. L80", "{1,2} 2. L80")
    picked = upgrades.stage_for_level(shared, 80)
    assert picked and picked["skill_set"] == picked["item_set"] == 2
    assert picked["to_switch"] == [] and "loaded" not in picked


def test_unlinked_sets_need_confirmation_even_if_the_tree_is_selected() -> None:
    for tree in (2, 3):
        xml = _staged(tree, 3, 3).replace("{2} 2. L80", "2. L80")
        stage = upgrades.stage_for_level(xml, 80)
        assert stage and stage["skill_set"] is None and stage["item_set"] is None
        issue = upgrades._level_issue({"level_auto": False}, 80, 92, stage)
        assert issue["action"] == ("set_level" if tree == 2 else "load_stage")
        assert "does not identify the skill set and item set" in issue["do"]
        assert "confirm" in issue["do"].lower() and "skills and items" not in issue["check"]
        assert "skill set 3" not in issue["do"] and "item set 3" not in issue["do"]


def test_wrong_level_with_damage_but_no_use_rate_keeps_the_reading(conn: sqlite3.Connection) -> None:
    stats = _stats(level=92, main_skill_name="Spear Stab", combined_dps=500, speed=0)
    _, damage = upgrades.target_issues(conn, stats, expected_level=80, expected_skill="Spear Stab")
    assert damage["measured"] == {"combined_dps": 500, "uses_per_s": 0}
    assert "0 damage" not in damage["do"] and "Keep Spear Stab" in damage["do"]


def test_a_lower_stage_is_a_fallback_never_the_players_stage(conn: sqlite3.Connection) -> None:
    # Level 85 player, "L80" already loaded: no exact stage, and loading L80 again would change nothing.
    loaded = upgrades.stage_for_level(_staged(2, 2, 2), 85)
    assert loaded and not loaded["exact"] and loaded["level"] == 80 and loaded["to_switch"] == []
    stats = _totem_stats(level=80)
    stats["character"]["level_auto"] = True
    issue, = upgrades.target_issues(conn, stats, expected_skill="Shockwave Totem", expected_level=85, stage=loaded)
    assert issue["action"] == "import_or_set_level" and issue["closest_stage_below"] == loaded and "stage_to_load" not in issue
    assert issue["do"].startswith("I could not identify a stage for level 85.") and "already selected, so loading it again changes nothing" in issue["do"]
    assert "Load the" not in issue["do"] and "switch to" not in issue["do"] and "close to it" not in json.dumps(issue)
    assert "import your current character at level 85, or on a copy set the character level to 85 (turn the automatic level off) with your current gear, skills and passive allocation" in issue["do"]
    assert "level-80 stage cannot verify your level-85 setup" in issue["why"] and "level 85 exactly" in issue["check"]
    # Level 85 player, "L92" active: the L80 stage is named by its sets, but only as the closest lower stage, not as a fix.
    above = upgrades.stage_for_level(STAGED, 85)
    assert above and not above["exact"] and above["to_switch"] == ["tree_spec", "skill_set", "item_set"]
    issue = upgrades._level_issue({"level": 92, "level_auto": True}, 85, 92, above)
    assert issue["action"] == "import_or_set_level" and "(passive tree 2, skill set 2 and item set 2)" in issue["do"]
    assert "import your current character at level 85" in issue["do"] and "Load the" not in issue["do"] and "stage_to_load" not in issue
    # No stage at or below the level: said plainly, with the same way forward.
    none = upgrades._level_issue({"level": 92}, 15, 92, upgrades.stage_for_level(STAGED, 15))
    assert none["do"].startswith("I could not identify a stage for level 15") and "import your current character at level 15" in none["do"]
    assert "level_mode" not in none and "(turn the automatic level off)" not in none["do"]


def test_find_upgrades_holds_on_the_wrong_stage_and_reads_only_the_file(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrades.damage_coverage, "for_build", lambda *a, **kw: {})
    monkeypatch.setattr(optimizer, "_support_conflicts", lambda *a, **kw: {})
    # Shockwave Totem loaded on the L92 stage for a level-80 player: the exact L80 sets lead, the 0 waits for that stage.
    client = _StatsOnly(_staged_totem(92, True), xml=STAGED)
    found = upgrades.find_upgrades(client, conn, "b", goal="balanced", can_trade=False, expected_skill="Shockwave Totem", expected_level=80,
                                   concern="I'm level 80. Keep Shockwave Totem.")  # fmt: skip
    steps = found["advice"]["next_steps"]
    assert [s["kind"] for s in steps][:2] == ["level_mismatch", "no_damage"] and "rankings_held" in found["advice"]
    assert steps[0]["stage_to_load"]["tree_spec"] == 2 and "passive tree 2, skill set 2 and item set 2" in steps[0]["do"]
    assert "proxy_view" not in steps[1] and "Volcanic Fissure" not in json.dumps(found["advice"]) and found["upgrades"] == []
    assert set(client.calls) == {"get_stats", "export_build"} and "someone" not in json.dumps(found)
    # Level 85 on the L80 stage already loaded: no reload is suggested, the way forward is the character at level 85.
    stats = _totem_stats(level=80)
    stats["character"]["level_auto"] = True
    client = _StatsOnly(stats, xml=_staged(2, 2, 2))
    found = upgrades.find_upgrades(client, conn, "b", goal="balanced", can_trade=False, expected_skill="Shockwave Totem", expected_level=85)
    step = found["advice"]["next_steps"][0]
    assert step["kind"] == "level_mismatch" and step["action"] == "import_or_set_level" and "changes nothing" in step["do"]
    assert "stage_to_load" not in step and found["upgrades"] == [] and set(client.calls) == {"get_stats", "export_build"}
    # Rerun on the stage for the player's level: nothing about the level or the stage holds.
    assert upgrades.target_issues(conn, _totem_stats(level=80), expected_skill="Shockwave Totem", expected_level=80) == []


def test_anoint_and_window_advice_name_what_the_number_leaves_out() -> None:
    pick = {"change": "Anoint the amulet with Efficient Casting instead of Stormbreaker", "anoint": "Efficient Casting", "now": "Stormbreaker",
            "loses": ["20% increased Damage for each type of Elemental Ailment on Enemy"], "cost": "oils: Greed, Paranoia, Envy",
            "damage_pct": 35.9, "raw_damage_pct": 0.0}  # fmt: skip
    step = upgrades.advice(_stats(), "damage", ranked=[pick], can_trade=False)["next_steps"][0]
    assert step["kind"] == "measured_change" and "damage per use changes +0.0%" in step["why"] and step["raw_damage_pct"] == 0.0
    assert "Replaces Stormbreaker" in step["trade_off"] and "Elemental Ailment" in step["trade_off"]
    assert step["oils"] == ["Greed", "Paranoia", "Envy"] and "self-found" in step["check"]
    traded = upgrades.advice(_stats(), "damage", ranked=[pick | {"raw_damage_pct": 35.5}])["next_steps"][0]
    assert "self-found" not in traded["check"] and "damage per use" not in traded["why"]
    window = {"skill": "Essence Drain", "window": {"active_seconds": 4, "period_seconds": 12}}
    note = upgrades.advice(_stats(), "damage", checks={"held_window": window, "curses": ["Temporal Chains", "Despair"]})["window_note"]
    assert "4 s of Essence Drain in every 12 s" in note and "Temporal Chains and Despair" in note and "them on a boss" in note


class _Copies:
    """A held build whose groups, made the main skill on a copy, show `shows[index]` (a name and damage, or None for a
    group PoB2 refuses)."""

    def __init__(self, stats: dict[str, Any], shows: dict[int, tuple[str | None, float]]) -> None:
        self.stats, self.shows, self.ids, self.live = stats, shows, itertools.count(1), set()

    def call(self, action: str, **kw: Any) -> dict[str, Any]:
        if action == "clone_build":
            self.live.add(b := f"c{next(self.ids)}")
            return {"build_id": b}
        if action == "delete_session":
            self.live.discard(kw["build_id"])
            return {}
        if action == "set_skill_group":
            assert kw["build_id"] in self.live, "only a copy is changed"
            shown, dps = self.shows[kw["group_index"]]
            if shown is None:
                raise RuntimeError("unrecognized gem")
            after = copy.deepcopy(self.stats)
            for g in after["skills"]:
                g["is_main"] = g["index"] == kw["group_index"]
            after["offense"] |= {"main_skill_name": shown, "combined_dps": dps}
            return {"stats": after}
        raise AssertionError(action)


def test_each_companion_is_measured_on_its_own_copy(conn: sqlite3.Connection) -> None:
    client = _Copies(_stats(), {7: ("Gargantuan Wasp", 2340.0), 11: ("Spear Stab", 1000.0)})
    wasp, fist = upgrades.companion_options(client, conn, "b", _stats())
    assert wasp == {"group_index": 7, "skill": "Companion: Gargantuan Wasp", "measured": True, "combined_dps": 2340.0}
    assert not fist["measured"] and "PoB2 shows Spear Stab" in fist["why"] and client.live == set()
    refused = _Copies(_stats(), {7: (None, 0), 11: ("Mighty Silverfist", 5756.0)})
    wasp, fist = upgrades.companion_options(refused, conn, "b", _stats())
    assert not wasp["measured"] and "could not select it" in wasp["why"] and fist["measured"] and refused.live == set()


def test_a_totem_placement_points_to_the_totems_attack_measured_on_a_copy() -> None:
    placed = _totem_stats("Shockwave Totem", 0, 1.8, 28)
    client = _Copies(placed, {1: ("Shockwave Slam", 1744.0)})
    view = upgrades.proxy_view(client, "b", placed)
    assert view == {"group_index": 1, "gem": "Shockwave Totem", "shows": "Shockwave Slam", "combined_dps": 1744.0, "uses_per_s": 1.8}
    assert client.live == set()
    assert upgrades.proxy_view(_Copies(placed, {1: ("Shockwave Totem", 0)}), "b", placed) is None
    assert upgrades.proxy_view(_Copies(placed, {1: ("Thorns", 90.0)}), "b", placed) is None
    assert upgrades.proxy_view(_Copies(placed, {1: (None, 0)}), "b", placed) is None
    assert upgrades.proxy_view(_Copies(_stats(), {1: ("Spear Stab", 1.0)}), "b", _stats()) is None


# --- Live PoB2 ---------------------------------------------------------------------------------------------------

BOW = """Rarity: Rare
Test Bow
Recurve Bow
Adds 10 to 20 Physical Damage"""


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    c = PoB2Client()
    yield c
    c.close()


def test_live_mana_question_keeps_gear_and_checks_every_offer(pob: PoB2Client, conn: sqlite3.Connection) -> None:
    bid = pob.call("create_build", class_name="Ranger", level=16)["build_id"]
    try:
        pob.call("equip_item", build_id=bid, raw_text=BOW, slot_name="Weapon 1")
        gems = [{"name": "Lightning Arrow", "level": 7}, {"name": "Lightning Attunement"}, {"name": "Elemental Armament I"}, {"name": "Mana Leech"}]
        before = pob.call("set_skill_group", build_id=bid, group_index=1, gems=gems, set_as_main=True)["stats"]
        found = upgrades.find_upgrades(pob, conn, bid, areas=("supports", "passives", "gear"), concern="I run out of mana on long bosses", keep_gear=True)
        assert found["kept_gear"] and found["concern"]["focus"] == ["long_fight", "mana"]
        assert not any("slot" in u or "anoint" in u for u in found["upgrades"]) and not found["gear_not_checked"]
        review = found["support_review"]
        assert review["fight_seconds"] == support_review.LONG_FIGHT_SECONDS and "same passive points, gear and gem levels" in review["measured"]
        kinds = [s["kind"] for s in found["advice"]["next_steps"]]
        assert {"mana_shortfall", "mana_check"} & set(kinds), kinds
        if review.get("superior"):
            assert review["set_skill_setup"]["gems"][0]["level"] == 7
        changes = [u["change"] for u in found["upgrades"]]
        assert len(changes) == len(set(changes))
        assert all(r.get("checked_on_copy") for r in found["other_supports"])
        for p in found["next_passives"]:
            assert p["measured_at_level"] == 16 and p["points_free"] == found["passive_points_left"]
        after = pob.call("get_stats", build_id=bid)["stats"]
        same = ("level", "passive_points_used", "ascendancy_points_used", "allocated_node_ids")
        assert all(after["character"][k] == before["character"][k] for k in same)
        assert after["skills"] == before["skills"] and after["equipment"] == before["equipment"]
    finally:
        pob.call("delete_session", build_id=bid)


def test_live_locked_copy_of_an_auto_level_build_keeps_its_ascendancy(pob: PoB2Client, conn: sqlite3.Connection) -> None:
    made = pob.call("create_build", class_name="Ranger", ascendancy="Deadeye", level=40)["build_id"]
    ids = [made]
    try:
        asc = [r[0] for r in conn.execute("SELECT id FROM passives WHERE ascendancy = 'Deadeye' AND is_notable = 1 ORDER BY id LIMIT 6")]
        for node in asc:
            try:
                pob.call("modify_passives", build_id=made, alloc_ids=[node], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={})
                break
            except RuntimeError:
                continue  # too far from the ascendancy start for the points a level-40 character has
        xml = pob.call("export_build", build_id=made)["xml"]
        auto = re.sub(r'characterLevelAutoMode="\w+"', 'characterLevelAutoMode="true"', xml, count=1)
        bid = pob.call("import_build", code_or_xml=auto)["build_id"]
        ids.append(bid)
        before = pob.call("get_stats", build_id=bid)["stats"]
        assert before["character"].get("level_auto", True) and before["character"]["ascendancy_points_used"] > 0
        work, locked = support_review.locked_copy(pob, bid)
        ids.append(work)
        after = pob.call("get_stats", build_id=work)["stats"]
        assert locked and after["character"].get("level_auto") is False
        for key in ("level", "passive_points_used", "ascendancy_points_used", "allocated_node_ids"):
            assert after["character"][key] == before["character"][key], key
        assert after["offense"]["combined_dps"] == before["offense"]["combined_dps"]
        assert pob.call("get_stats", build_id=bid)["stats"]["character"].get("level_auto", True)
    finally:
        for b in ids:
            pob.call("delete_session", build_id=b)


TOTEM_MACE = """Rarity: Normal
Felled Greatclub"""
CROSSBOW = """Rarity: Normal
Makeshift Crossbow"""


@pytest.mark.parametrize("cls, item, gem", [("Witch", None, "Skeletal Sniper"), ("Warrior", TOTEM_MACE, "Shockwave Totem"),
                                            ("Mercenary", CROSSBOW, "Artillery Ballista")])  # fmt: skip
def test_live_a_minion_totem_or_ballista_is_reviewed_as_the_selected_gem(pob: PoB2Client, conn: sqlite3.Connection, cls: str, item: str | None, gem: str) -> None:
    bid = pob.call("create_build", class_name=cls, level=40)["build_id"]
    try:
        if item:
            pob.call("equip_item", build_id=bid, raw_text=item, slot_name="Weapon 1")
        before = pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": gem, "level": 10}], set_as_main=True)["stats"]
        shown = before["offense"]["main_skill_name"]
        assert support_review.shows_skill(gem, shown), shown
        kinds = [i["kind"] for i in upgrades.target_issues(conn, before, expected_skill=gem)]
        assert "skill_mismatch" not in kinds
        if before["offense"].get("combined_dps"):
            assert kinds == [], kinds
        review = support_review.review_supports(pob, conn, bid, before)
        assert "not the skill PoB2 measures" not in str(review.get("reason")), review
        if support_review.gem_skill(gem)["totem"]:
            assert review.get("cost_unknown") and support_review.placement_cost_unknown(before)
            found = upgrades.find_upgrades(pob, conn, bid, areas=("supports",), concern="I run out of mana", expected_skill=gem)
            steps = found["advice"]["next_steps"]
            assert not any("runs out of mana" in f["fix"] for f in found.get("fix_first") or [])
            assert not any(s["kind"] in ("mana_shortfall", "skill_mismatch") for s in steps), steps
            if "rankings_held" not in found["advice"]:
                assert any(s["kind"] == "mana_unknown" for s in steps), steps
        after = pob.call("get_stats", build_id=bid)["stats"]
        assert after["skills"] == before["skills"] and after["equipment"] == before["equipment"]
        assert after["character"]["level"] == before["character"]["level"]
    finally:
        pob.call("delete_session", build_id=bid)
