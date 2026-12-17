"""Tests for static rare-gear legality checks against the vendored PoB2 affix tables."""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import gear_validation, pob_codec
from poe2_mcp.gear_validation import validate_gear, validate_item

# The wand from the cross-model audit of 15 December 2026, as PoB exported it.
RIME_CALL = """\
Rarity: RARE
Rime Call
Attuned Wand
Quality: 0
LevelReq: 0
Implicits: 0
+5 to Level of all Cold Spell Skills
110% increased Spell Damage
80% increased Critical Hit Chance for Spells
25% increased Cast Speed
+35% to Critical Damage Bonus for Spells
60% increased Mana Regeneration Rate"""

LEGAL_WAND = [
    "+4 to Level of all Cold Spell Skills",
    "55% more Spell Damage",
    "+160 to maximum Mana",
    "73% increased Critical Hit Chance for Spells",
    "30% increased Cast Speed",
    "39% increased Critical Spell Damage Bonus",
]


def rare(
    base: str,
    *mods: str,
    item_level: int | None = 82,
    extra: tuple[str, ...] = (),
    implicits: tuple[str, ...] = (),
) -> str:
    """Build item text in PoB's own layout."""
    level = [f"Item Level: {item_level}"] if item_level is not None else []
    header = ["Rarity: RARE", "Test Subject", base, *level, *extra]
    return "\n".join([*header, f"Implicits: {len(implicits)}", *implicits, *mods])


def build_xml(
    items: dict[int, str], slots: dict[str, int], *, other_set: str = "", tree: str = ""
) -> str:
    item_xml = "".join(f'<Item id="{i}">\n{text}\n</Item>' for i, text in items.items())
    slot_xml = "".join(f'<Slot name="{name}" itemId="{i}"/>' for name, i in slots.items())
    return (
        f'<PathOfBuilding2>{tree}<Items activeItemSet="2">{item_xml}'
        f'<ItemSet id="1">{other_set}</ItemSet><ItemSet id="2">{slot_xml}</ItemSet>'
        "</Items></PathOfBuilding2>"
    )


def codes(findings: list[dict[str, Any]], severity: str | None = None) -> list[str]:
    return [f["code"] for f in findings if severity in (None, f["severity"])]


def only(findings: list[dict[str, Any]]) -> dict[str, Any]:
    assert len(findings) == 1, findings
    return findings[0]


# ---------------------------------------------------------------- audit regression


def test_rime_call_wand_is_rejected_with_precise_reasons() -> None:
    by_path = {f["path"]: f for f in validate_item(RIME_CALL)}

    level = by_path["modifiers[0]"]
    assert (level["severity"], level["code"]) == ("error", "affix_zero_weight")
    assert level["details"]["ordinary_maximum"] == [4]
    assert "GlobalColdSpellGemsLevelWeapon5" in {
        affix["id"] for affix in level["details"]["zero_weight_affixes"]
    }
    crit = by_path["modifiers[2]"]
    assert (crit["severity"], crit["code"]) == ("error", "value_above_maximum")
    assert crit["details"]["ordinary_maximum"] == [73]
    # Unknown wording is not proof of an impossible stat, so it stays a warning.
    bonus = by_path["modifiers[4]"]
    assert (bonus["severity"], bonus["code"]) == ("warning", "unverified_modifier")
    assert "#% increased critical spell damage bonus" in bonus["details"]["similar_ordinary_stats"]
    # 25% cast speed and 60% mana regeneration are ordinary suffix rolls.
    assert not {"modifiers[3]", "modifiers[5]"} & set(by_path)


def test_rime_call_is_found_through_the_export_code() -> None:
    code = pob_codec.encode_pob_code(build_xml({1: RIME_CALL}, {"Weapon 1": 1}))
    findings = validate_gear(code)
    assert findings[0]["path"] == 'equipment["Weapon 1"].modifiers[0]'
    assert findings[0]["details"]["slots"] == ["Weapon 1"]
    assert codes(findings, "error")


def test_findings_are_json_with_the_agreed_keys() -> None:
    findings = validate_item(RIME_CALL)
    assert json.loads(json.dumps(findings)) == findings
    for finding in findings:
        assert set(finding) <= {"severity", "code", "path", "message", "details"}
        assert {"severity", "code", "path", "message"} <= set(finding)
        assert finding["severity"] in {"error", "warning"}


# ---------------------------------------------------------------- ordinary affixes


def test_best_ordinary_wand_passes() -> None:
    assert validate_item(rare("Attuned Wand", *LEGAL_WAND)) == []


def test_item_level_gates_tiers() -> None:
    found = only(validate_item(rare("Attuned Wand", LEGAL_WAND[0], item_level=74)))
    assert (found["severity"], found["code"]) == ("error", "item_level_too_low")
    assert found["details"]["required_item_level"] == 75
    assert validate_item(rare("Attuned Wand", LEGAL_WAND[0], item_level=75)) == []
    # Without an item level there is nothing to contradict.
    assert validate_item(rare("Attuned Wand", LEGAL_WAND[0], item_level=None)) == []


def test_base_tags_block_affixes() -> None:
    """Volatile Wand carries no_cold_spell_mods, so the weight list stops at 0."""
    found = only(validate_item(rare("Volatile Wand", "+4 to Level of all Cold Spell Skills")))
    assert (found["severity"], found["code"]) == ("error", "affix_zero_weight")
    assert validate_item(rare("Volatile Wand", "+4 to Level of all Fire Spell Skills")) == []


def test_affix_for_another_item_class_is_an_error() -> None:
    found = only(validate_item(rare("Attuned Wand", "30% increased Movement Speed")))
    assert (found["severity"], found["code"]) == ("error", "affix_zero_weight")


def test_merged_pure_and_hybrid_rolls_are_legal() -> None:
    """Real item: 226 life at item level 72 is a pure life roll plus a hybrid life roll."""
    item = rare(
        "Tideseer Mantle",
        "+22 to Armour",
        "+7 to maximum Energy Shield",
        "60% increased Armour and Energy Shield",
        "+226 to maximum Life",
        "+29% to Lightning Resistance",
        item_level=72,
    )
    assert validate_item(item) == []


def test_hybrid_needs_its_other_half() -> None:
    both = ["10% increased Light Radius", "15% increased Mana Regeneration Rate"]
    assert validate_item(rare("Attuned Wand", *both)) == []
    found = only(validate_item(rare("Attuned Wand", both[0])))
    assert (found["severity"], found["code"]) == ("warning", "hybrid_line_missing")


def test_value_below_every_tier_is_only_a_warning() -> None:
    found = only(validate_item(rare("Attuned Wand", "3% increased Cast Speed")))
    assert (found["severity"], found["code"]) == ("warning", "value_between_tiers")


def test_reduced_wording_is_compared_by_sign() -> None:
    assert validate_item(rare("Attuned Wand", "35% reduced Attribute Requirements")) == []
    assert validate_item(rare("Attuned Wand", "35% increased Attribute Requirements")) != []


def test_damage_ranges_check_both_ends() -> None:
    assert validate_item(rare("Gemini Bow", "Adds 30 to 50 Physical Damage")) == []
    found = only(validate_item(rare("Gemini Bow", "Adds 155 to 310 Physical Damage")))
    assert (found["severity"], found["code"]) == ("error", "value_above_maximum")


def roll_item(rng: random.Random, per_side: int) -> str:
    """Roll real ordinary affixes on a random base and merge equal stats as the game does."""
    bases = gear_validation._load_data().bases
    skipped = {"Flask", "Charm", "Jewel"}
    name = rng.choice([n for n, entries in bases.items() if entries[0]["type"] not in skipped])
    item_level = rng.randint(1, 100)
    pool = [m for m in gear_validation._mods_for_base(name, 0)[0] if m.level <= item_level]
    rng.shuffle(pool)
    groups: set[str] = set()
    used = {"prefix": 0, "suffix": 0}
    totals: dict[str, list[float]] = {}
    for mod in pool:
        if mod.group in groups or used[mod.side] >= per_side:
            continue
        groups.add(mod.group)
        used[mod.side] += 1
        for template, ranges in mod.stats:
            rolls = [
                rng.randint(int(lo), int(hi))
                if lo.is_integer() and hi.is_integer()
                else round(rng.uniform(lo, hi), 2)
                for lo, hi in ranges
            ]
            before = totals.get(template, [0] * len(rolls))
            totals[template] = [a + b for a, b in zip(before, rolls)]
    lines = []
    for template, values in totals.items():
        for value in values:
            template = template.replace("#", f"{round(value, 2)}", 1)
        lines.append(template)
    base_id = bases[name][0]["id"]
    return rare(name, *lines, item_level=item_level, extra=(f"Base Type Id: {base_id}",))


def test_randomly_rolled_ordinary_items_have_no_findings() -> None:
    rng = random.Random(20261215)
    for _ in range(400):
        item = roll_item(rng, 3)
        assert validate_item(item) == [], item


def test_overcrowded_items_are_reported_quickly() -> None:
    rng = random.Random(4)
    started = time.perf_counter()
    found = [codes(validate_item(roll_item(rng, 5))) for _ in range(60)]
    assert sum(bool(entry) for entry in found) > 30
    assert time.perf_counter() - started < 60


# ---------------------------------------------------------------- affix counts and groups


def test_four_suffixes_are_too_many() -> None:
    item = rare("Attuned Wand", *LEGAL_WAND, "+30 to Intelligence")
    found = only(validate_item(item))
    assert (found["severity"], found["code"]) == ("error", "too_many_suffixes")
    assert found["path"] == "modifiers"
    sides = [affix["side"] for affix in found["details"]["example_affixes"]]
    assert sides.count("suffix") == 4


def test_four_prefixes_are_too_many() -> None:
    item = rare("Attuned Wand", *LEGAL_WAND, "Gain 30% of Damage as Extra Fire Damage")
    assert codes(validate_item(item)) == ["too_many_prefixes"]


def test_changed_affix_limit_is_respected() -> None:
    extra_suffix = "+1 Suffix Modifier allowed"
    item = rare(
        "Attuned Wand", *LEGAL_WAND, "+30 to Intelligence", implicits=("{enchant}" + extra_suffix,)
    )
    assert validate_item(item) == []


def test_two_affixes_from_one_group_conflict() -> None:
    """Both tiers of AdditionalAmmo have their own wording, so each line looks fine alone."""
    one, two = "Loads an additional bolt", "Loads 2 additional bolts"
    assert validate_item(rare("Piercing Crossbow", one)) == []
    assert validate_item(rare("Piercing Crossbow", two)) == []
    found = only(validate_item(rare("Piercing Crossbow", one, two)))
    assert (found["severity"], found["code"]) == ("error", "mod_group_conflict")


def test_rare_jewels_allow_two_prefixes_and_two_suffixes() -> None:
    legal = [
        "10% increased Attack Damage",
        "23% increased Shock Duration",
        "8% increased Life Recovery from Flasks",
        "8% increased Impale Magnitude",
    ]
    assert validate_item(rare("Emerald", *legal, item_level=65)) == []
    crowded = validate_item(rare("Emerald", *legal, "8% increased Accuracy Rating"))
    assert any(code.startswith("too_many") for code in codes(crowded, "error")), crowded


def test_affix_without_numbers_uses_a_slot() -> None:
    suffixes = [
        "11% increased Attack Speed",
        "+24% to Critical Damage Bonus",
        "+30 to Strength",
    ]
    assert validate_item(rare("Piercing Crossbow", *suffixes)) == []
    crowded = rare("Piercing Crossbow", *suffixes, "Loads an additional bolt")
    assert codes(validate_item(crowded)) == ["too_many_suffixes"]


# ---------------------------------------------------------------- special sources


def test_desecrated_affix_needs_its_flag() -> None:
    text = "Spell Skills have 12% increased Area of Effect"
    found = only(validate_item(rare("Attuned Wand", text)))
    assert (found["severity"], found["code"]) == ("warning", "needs_provenance")
    assert "desecrated" in {s["source"] for s in found["details"]["possible_sources"]}
    assert validate_item(rare("Attuned Wand", "{desecrated}" + text)) == []


def test_genesis_tree_ring_affix_needs_provenance() -> None:
    """PoB adds the runtime Genesis Tree tags to every ring, so its weights look ordinary."""
    found = only(validate_item(rare("Iron Ring", "30% increased Spell Damage")))
    assert (found["severity"], found["code"]) == ("warning", "needs_provenance")
    assert {s["source"] for s in found["details"]["possible_sources"]} == {"genesis_tree"}
    assert validate_item(rare("Iron Ring", "{crafted}30% increased Spell Damage")) == []


def test_flag_does_not_excuse_an_impossible_value() -> None:
    for flag in ("{desecrated}", "{crafted}", "{fractured}"):
        found = validate_item(rare("Attuned Wand", flag + "+5 to Level of all Cold Spell Skills"))
        assert codes(found, "error") == ["affix_zero_weight"], flag


def test_essence_tier_below_its_level_needs_provenance() -> None:
    found = only(validate_item(rare("Horned Crown", "+30 to maximum Life", item_level=14)))
    assert (found["severity"], found["code"]) == ("warning", "needs_provenance")
    assert found["details"]["possible_sources"][0]["source"] == "essence"


def test_custom_modifier_is_simulation_only() -> None:
    item = rare("Attuned Wand", *LEGAL_WAND, "{custom}+9 to Level of all Cold Spell Skills")
    found = only(validate_item(item))
    assert (found["severity"], found["code"]) == ("warning", "simulation_only_modifier")


def test_corrupted_item_values_are_not_certain() -> None:
    line = "80% increased Critical Hit Chance for Spells"
    assert codes(validate_item(rare("Attuned Wand", line)), "error") == ["value_above_maximum"]
    found = only(validate_item(rare("Attuned Wand", line, "Corrupted")))
    assert found["severity"] == "warning"


def test_a_unique_id_is_not_evidence_that_the_roll_exists() -> None:
    item = rare("Attuned Wand", "+5 to Level of all Cold Spell Skills", extra=("Unique ID: ab12",))
    found = only(validate_item(item))
    assert (found["severity"], found["code"]) == ("error", "affix_zero_weight")
    assert found["details"]["has_unique_id"] is True


ABSURD = "24000% increased Physical Damage"


@pytest.mark.parametrize(
    "text",
    [
        rare("Crone Knife", implicits=(ABSURD,)),
        rare("Crone Knife", implicits=(f"{{enchant}}{{rune}}{ABSURD}",), extra=("Sockets: S S",)),
        rare("Crone Knife", ABSURD, extra=("Corrupted",)),
        rare("Crone Knife", f"{{custom}}{ABSURD}"),
        f"Rarity: MAGIC\nHeavy Crone Knife\nImplicits: 0\n{ABSURD}",
        f"Rarity: NORMAL\nCrone Knife\nImplicits: 0\n{ABSURD}",
        f"Rarity: UNIQUE\nChoir of the Storm\nJade Amulet\nImplicits: 0\n{ABSURD}",
        f"Rarity: UNIQUE\nMade Up\nCrone Knife\nImplicits: 0\n{ABSURD}",
        f"Rarity: CUSTOM\nMade Up\nCrone Knife\nImplicits: 0\n{ABSURD}",
    ],
)
def test_an_impossible_roll_is_found_wherever_it_is_written(text: str) -> None:
    assert codes(validate_item(text), "error")


def test_implicits_must_come_from_the_base_a_rune_or_corruption() -> None:
    ring = "Amethyst Ring"
    assert validate_item(rare(ring, implicits=("+10% to Chaos Resistance",))) == []
    high = only(validate_item(rare(ring, implicits=("+90% to Chaos Resistance",))))
    assert (high["severity"], high["code"]) == ("error", "implicit_out_of_range")
    affix = "73% increased Critical Hit Chance for Spells"
    other = only(validate_item(rare(ring, implicits=(affix,))))
    assert (other["severity"], other["code"]) == ("error", "implicit_not_possible")


def test_a_rune_and_the_base_can_give_the_same_stat() -> None:
    lines = ("{enchant}{rune}+180 to maximum Mana", "+150 to maximum Mana")
    item = rare("Primordial Wand", implicits=lines, extra=("Sockets: S S",))
    assert validate_item(item) == []


def test_uniques_are_checked_against_their_own_text() -> None:
    def choir(*mods: str, extra: str = "") -> list[dict[str, Any]]:
        head = f"Rarity: UNIQUE\nChoir of the Storm\nJade Amulet\n{extra}Implicits: 1\n+12 to Dexterity"
        return validate_item("\n".join([head, *mods]))

    assert choir("+75% to Lightning Resistance", "Trigger Lightning Bolt Skill on Critical Hit") == []
    # A drop from before the item changed keeps its old roll.
    assert choir("+25% to Lightning Resistance") == []
    high = only(choir("+140% to Lightning Resistance"))
    assert (high["severity"], high["code"]) == ("error", "unique_value_out_of_range")
    corrupted = only(choir("+110% to Lightning Resistance", extra="Corrupted\n"))
    assert corrupted["severity"] == "warning"
    added = only(choir("+4 to Level of all Cold Spell Skills"))
    assert (added["severity"], added["code"]) == ("error", "unique_modifier_not_possible")


def test_plural_charm_slots_match_the_base() -> None:
    assert validate_item(rare("Fine Belt", implicits=("Has 3 Charm Slots",))) == []


# ---------------------------------------------------------------- lines that are not affixes


def test_implicits_runes_and_enchants_are_not_affixes() -> None:
    item = rare(
        "Attuned Wand",
        *LEGAL_WAND,
        "{disabled}+99 to Intelligence",
        extra=("Sockets: S", "Rune: Iron Rune"),
        implicits=(
            "{enchant}{rune}25% increased Spell Damage",
            "{enchant}{rune}Bonded: 15% increased Immobilisation Buildup",
            "Grants Skill: Level 19 Mana Drain",
        ),
    )
    assert validate_item(item) == []


def test_base_implicit_listed_as_explicit_is_ignored() -> None:
    assert validate_item(rare("Attuned Wand", "Grants Skill: Level 19 Mana Drain")) == []


def test_pob_range_syntax() -> None:
    line = "{range:1}(60-73)% increased Critical Hit Chance for Spells"
    assert validate_item(rare("Attuned Wand", line)) == []
    assert validate_item(rare("Attuned Wand", line, item_level=60)) != []


def test_game_clipboard_text() -> None:
    item = """\
Item Class: Wands
Rarity: Rare
Rime Call
Attuned Wand
--------
Requires: Level 75
--------
Item Level: 82
--------
20% increased Spell Damage (rune)
--------
Grants Skill: Level 19 Mana Drain
--------
{ Prefix Modifier "Glacial" (Tier: 1) — Caster, Gem }
+4 to Level of all Cold Spell Skills
{ Suffix Modifier "of Finesse" (Tier: 1) — Caster, Speed }
29(28-30)% increased Cast Speed
(Reminder text 500% increased
across lines)
--------
Note: ~price 1 divine
"""
    assert validate_item(item) == []
    broken = item.replace("29(28-30)%", "45(28-30)%")
    assert codes(validate_item(broken), "error") == ["value_above_maximum"]


@pytest.mark.parametrize("rarity", ["UNIQUE", "RELIC"])
def test_an_unknown_unique_is_reported(rarity: str) -> None:
    found = only(validate_item(RIME_CALL.replace("RARE", rarity)))
    assert (found["severity"], found["code"]) == ("warning", "unknown_unique")


def test_normal_items_have_no_modifiers() -> None:
    assert validate_item("Rarity: NORMAL\nAttuned Wand\nImplicits: 0") == []
    found = only(validate_item(RIME_CALL.replace("RARE", "NORMAL")))
    assert (found["severity"], found["code"]) == ("error", "normal_item_has_modifiers")


@pytest.mark.parametrize(
    ("base", "line", "legal"),
    [
        ("Vicious Talisman", "Adds 5 to 9 Physical Damage to Attacks", "Physical Damage'"),
        ("Rawhide Boots", "20% Movement Speed", "increased Movement Speed'"),
    ],
)
def test_near_miss_wording_names_the_legal_stat(base: str, line: str, legal: str) -> None:
    message = only(validate_item(rare(base, line)))["message"]
    assert "This base can roll '" in message and message.rstrip(".").endswith(legal)


def test_magic_gear_has_one_prefix_and_one_suffix() -> None:
    def wand(*mods: str) -> list[dict[str, Any]]:
        return validate_item("\n".join(["Rarity: MAGIC", "Glacial Attuned Wand of Finesse", "Implicits: 0", *mods]))

    level, speed = LEGAL_WAND[0], LEGAL_WAND[4]
    assert wand(level, speed) == []
    assert codes(wand(speed, LEGAL_WAND[3]), "error") == ["too_many_suffixes"]
    assert codes(wand("+9 to Level of all Cold Spell Skills"), "error") == ["value_above_maximum"]


def test_flask_affixes_use_their_own_table() -> None:
    def flask(line: str) -> list[dict[str, Any]]:
        return validate_item(f"Rarity: MAGIC\nUltimate Life Flask of the Constant\nImplicits: 0\n{line}")

    assert flask("25% increased Charges gained") == []
    assert codes(flask("900% increased Charges gained"), "error") == ["value_above_maximum"]


def test_unreadable_items_are_warnings() -> None:
    assert codes(validate_item("")) == ["unreadable_item"]
    assert codes(validate_item("Rarity: RARE")) == ["unknown_base"]
    assert codes(validate_item(rare("Imaginary Wand", "+5 to Strength"))) == ["unknown_base"]


def test_renamed_base_resolves() -> None:
    assert validate_item(rare("Armoured Vest", "+100 to maximum Life")) == []


def test_missing_tables_are_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    gear_validation._load_data.cache_clear()
    monkeypatch.setattr(gear_validation, "POB2_SRC_DIR", Path("no-such-checkout"))
    try:
        found = only(validate_item(RIME_CALL))
    finally:
        gear_validation._load_data.cache_clear()
    assert (found["severity"], found["code"]) == ("warning", "affix_data_unavailable")


# ---------------------------------------------------------------- whole exports


def test_only_active_set_and_active_tree_are_checked() -> None:
    jewel = rare("Emerald", "90% increased Attack Damage")
    items = {1: RIME_CALL, 2: rare("Attuned Wand", *LEGAL_WAND), 3: jewel}
    unused = '<Slot name="Weapon 1" itemId="1"/>'
    sockets = '<Sockets><Socket nodeId="77" itemId="{}"/></Sockets>'
    tree = (
        f'<Tree activeSpec="2"><Spec>{sockets.format(1)}</Spec>'
        f"<Spec>{sockets.format(3)}</Spec></Tree>"
    )
    slots = {"Weapon 1": 2, "Weapon 2": 0}
    findings = validate_gear(build_xml(items, slots, other_set=unused, tree=tree))
    assert {f["path"].split(".")[0] for f in findings} == {'equipment["Jewel 77"]'}
    assert codes(findings, "error") == ["value_above_maximum"]


def test_item_in_two_slots_is_reported_once() -> None:
    once = validate_gear(build_xml({1: RIME_CALL}, {"Weapon 1": 1}))
    twice = validate_gear(build_xml({1: RIME_CALL}, {"Weapon 1": 1, "Weapon 1 Swap": 1}))
    assert len(twice) == len(once)
    assert twice[0]["details"]["slots"] == ["Weapon 1", "Weapon 1 Swap"]


def test_slots_without_an_item_set() -> None:
    xml = (
        f'<PathOfBuilding><Items><Item id="1">{RIME_CALL}</Item>'
        '<Slot name="Weapon 1" itemId="1"/><Slot name="Ring 1" itemId="9"/>'
        "</Items></PathOfBuilding>"
    )
    findings = validate_gear(xml)
    assert "missing_item" in codes(findings, "warning")
    assert "affix_zero_weight" in codes(findings, "error")


def test_invalid_exports_never_raise_or_use_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_: Any, **__: Any) -> None:
        raise AssertionError("network access")

    monkeypatch.setattr(pob_codec.urllib.request, "urlopen", no_network)
    for bad in ("", "not a code", "https://pobb.in/abc123", "see https://pobb.in/abc", "<broken"):
        found = only(validate_gear(bad))
        assert (found["severity"], found["code"]) == ("error", "invalid_pob_code"), bad
    dtd = '<!DOCTYPE x [<!ENTITY a "b">]><PathOfBuilding2/>'
    assert codes(validate_gear(dtd)) == ["invalid_pob_code"]
    assert validate_gear("<PathOfBuilding2/>") == []


def test_crowded_items_stay_fast() -> None:
    """Every ordinary stat on one item is absurd input, and must still finish quickly."""
    ordinary, _ = gear_validation._mods_for_base("Tideseer Mantle", 0)
    lines = {}
    for mod in ordinary:
        for template, text in zip((t for t, _ in mod.stats), mod.text.split(" / ")):
            lines.setdefault(template, text)
    started = time.perf_counter()
    findings = validate_item(rare("Tideseer Mantle", *lines.values()))
    assert findings
    assert time.perf_counter() - started < 20


def test_anoint_is_accepted_on_amulets_only() -> None:
    def codes(base: str, line: str) -> list[str]:
        return [f["code"] for f in validate_item(rare(base, line))]

    assert codes("Bloodstone Amulet", "Allocates Chakra of Impact") == []
    assert codes("Bloodstone Amulet", "Allocates Not A Passive") == ["unverified_modifier"]
    assert "unverified_modifier" in codes("Heavy Belt", "Allocates Chakra of Impact")


def error_codes(text: str, severity: str = "error") -> set[str]:
    return {found["code"] for found in validate_item(text) if found["severity"] == severity}


def test_a_known_unique_only_exists_on_its_own_base() -> None:
    wrong = "Rarity: UNIQUE\nAstramentis\nCrone Knife\nImplicits: 0\n+90 to all Attributes"
    right = wrong.replace("Crone Knife", "Stellar Amulet")
    assert "unique_wrong_base" in error_codes(wrong)
    assert "unique_wrong_base" not in error_codes(right)
    # It moved to another base in a patch, and both versions exist.
    for base in ("Marching Mace", "Plated Mace"):
        assert "unique_wrong_base" not in error_codes(f"Rarity: UNIQUE\nSeeing Stars\n{base}\nImplicits: 0")


@pytest.mark.parametrize("base", ["Ultimate Life Flask", "Ruby Charm"])
def test_flasks_and_charms_cannot_be_rare(base: str) -> None:
    assert "rarity_not_possible" in error_codes(rare(base))


def test_rune_lines_must_fit_the_sockets_and_the_named_runes() -> None:
    data = gear_validation._load_data()
    base = data.bases["Crone Knife"][0]
    texts = {
        mod.id.rpartition(" (")[0]: mod.text
        for slot in gear_validation._rune_slots(base)
        for mod in data.runes[slot]
        if "Bonded" not in mod.id
    }
    fire, cold = texts["Greater Desert Rune"], texts["Greater Glacial Rune"]

    def knife(*extra: str) -> str:
        return rare("Crone Knife", extra=extra, implicits=(f"{{rune}}{fire}", f"{{rune}}{cold}"))

    assert "runes_do_not_fit" in error_codes(knife("Sockets: S", "Rune: Greater Desert Rune"))
    assert "runes_do_not_fit" in error_codes(knife("Sockets: S"))
    assert "runes_do_not_fit" in error_codes(knife("Sockets: S S", "Rune: Greater Desert Rune", "Rune: Greater Desert Rune"))
    assert "runes_do_not_fit" not in error_codes(knife("Sockets: S S"))
    assert "runes_do_not_fit" not in error_codes(
        knife("Sockets: S S", "Rune: Greater Desert Rune", "Rune: Greater Glacial Rune")
    )


def test_catalyst_quality_is_removed_before_the_tier_is_checked() -> None:
    def ring(value: int, *extra: str) -> str:
        return rare("Iron Ring", f"+{value} to maximum Life", item_level=24, extra=extra)

    assert validate_item(ring(70, "Quality (Life Modifiers): +20%")) == []
    assert validate_item(ring(70, "Catalyst: Flesh", "CatalystQuality: 20")) == []
    assert "item_level_too_low" in error_codes(ring(70))
    assert "item_level_too_low" in error_codes(ring(75, "Quality (Life Modifiers): +20%"))
    assert "item_level_too_low" in error_codes(ring(70, "Quality (Mana Modifiers): +20%"))
