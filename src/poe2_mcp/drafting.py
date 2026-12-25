"""Build one complete guide stage, so that nobody has to put a character together by hand.

A stage needs a weapon the skill can use, supports, a passive tree, an aura, gear and flasks, all for the same level and
budget. Models that assembled this one tool call at a time forgot parts of it. Here the order and the checks are fixed, and
what is left is the part that needs judgement: which skill, why it is fun, and how to play it.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any

from poe2_mcp import charge_sources, damage_coverage, db, draft_preferences, feel_audit, gearing, guide_preflight, headline, legality, optimizer, partners, profiles, progression_validation, safety, skill_sources, upgrades
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.condition_checks import CYCLE_SKILLS, measure_curses, measure_setup, prepare_draft
from poe2_mcp.player_limits import normalize_limits, check_limits, stats_buttons, excluded_skill, excluded_supports

_SUPPORT_SOCKETS = {"campaign_early": 2, "campaign_late": 3, "early_maps": 4, "endgame": 5, "pinnacle": 5}
_LABELS = {"campaign_early": "Early campaign", "campaign_late": "Late campaign", "early_maps": "First maps", "endgame": "Endgame", "pinnacle": "Best gear"}
# These need a setup or cost something PoB2 does not show, so they are a decision and not a default.
_AURAS_TO_CHOOSE_YOURSELF = ("Berserk", "Blink", "Eternal Rage", "Grim Bargain", "Sacrifice", "Archmage", "Time of Need", "Convalescence", "Plague Bearer", "Scrap Collector")
# PoB2 shows no gain for these, but they work on their own for a character that fits. (name, condition, note for the player)
_WORKS_WITHOUT_PROOF = (
    ("Wind Dancer", lambda d, o: d["evasion"] >= 500 and d["evasion"] > d["armour"], "Stays on. More Evasion until something hits you, then it builds up again."),
    ("Ghost Dance", lambda d, o: d["evasion"] > d["armour"] and d["energy_shield"] >= 150, "Stays on. Getting hit gives back some Energy Shield."),
    ("Herald of Thunder", lambda d, o: o["shock_chance_on_hit"] >= 20, "Stays on. Killing Shocked enemies makes your next hits release lightning."),
    ("Herald of Plague", lambda d, o: o["poison_dps"] > 0, "Stays on. Killing a Poisoned enemy spreads its Poison."),
    ("Herald of Blood", lambda d, o: o["bleed_dps"] > 0, "Stays on. Enemies that Bleed to death explode."),
)
# A buff whose text asks for one of these does nothing without it.
_BUFF_NEEDS = (
    (re.compile(r"\bParry|(?<!Energy )\bShield\b|\bBlock\b"), lambda o, off_hand: bool(re.search(r"Shield|Buckler", off_hand))),
    (re.compile(r"Bleeding|Blood Loss"), lambda o, off_hand: o["bleed_dps"] > 0),
    (re.compile(r"Poison"), lambda o, off_hand: o["poison_dps"] > 0),
    (re.compile(r"Shocked"), lambda o, off_hand: o["shock_chance_on_hit"] >= 10),
    (re.compile(r"Shattering"), lambda o, off_hand: o["freeze_chance_on_hit"] > 0),
    (re.compile(r"Minions?\b.*(?:Reviv|death)", re.S), lambda o, off_hand: False),
    (re.compile(r"extracting Impales|Fire Spells you use|Traps and Grenades|Crossbow"), lambda o, off_hand: False),
)
_AURA_GAIN = 0.5  # free Spirit costs nothing, so any gain counts
_ATTRIBUTE_TAGS = {"str": "strength", "dex": "dexterity", "int": "intelligence"}
_ENEMY = {"early_maps": "Boss", "endgame": "Pinnacle", "pinnacle": "Pinnacle"}  # whom the stage's damage is measured against
_ASCENDANCY_FROM_LEVEL = 22
# The weapons whose passives lie near the class start and whose skills use its attributes.
_USUAL_WEAPONS = {
    "Warrior": ("One Hand Mace", "Two Hand Mace"), "Marauder": ("Two Hand Axe", "One Hand Axe", "Two Hand Mace", "One Hand Mace"), "Ranger": ("Bow",),
    "Huntress": ("Spear",), "Witch": ("Wand",), "Sorceress": ("Wand",), "Mercenary": ("Crossbow",), "Druid": ("Talisman", "Wand"),
    "Duelist": ("One Hand Sword", "Two Hand Sword", "One Hand Axe", "Two Hand Axe"), "Monk": ("Quarterstaff",), "Shadow": ("Dagger", "Claw", "Trap"), "Templar": ("Flail", "Wand"),
}  # fmt: skip
# Weapons that only one kind of skill uses, so an attack that names no weapon is never measured with them.
_SPECIAL_WEAPONS = ("Wand", "Sceptre", "Trap")


def _weapons_of(weapon_types: str | None, tags_json: str | None, gem_type: str | None) -> list[str]:
    """The weapons a skill can be used with. PoB2 lists none for traps, but in the game every trap is thrown from a Trap."""
    kinds = [w for w in str(weapon_types or "").split(", ") if w and w != "None"]
    if not kinds and gem_type == "Attack" and '"trap"' in str(tags_json or ""):
        return ["Trap"]
    return kinds
_WEAPON_LABELS = {"Wand": "Wand, or any caster weapon"}
_ASCENDANCY_ORDER: dict[str, list[str]] = {}  # build_id -> ascendancy passives in the order they were taken
_NEEDS_SETUP_RE = re.compile(r"corpse|frozen enem|heavy stunned enem|primed", re.I)
# Skills that can only be used with a resource another skill builds. PoB2 counts them used back to back.
_RESOURCES = {"glory": "Glory", "frenzy_charges": "Frenzy Charges", "power_charges": "Power Charges", "endurance_charges": "Endurance Charges"}


def _needs_resource(stats_text: str) -> str | None:
    found = re.search(r"active_skill_requires_X_(\w+)", stats_text or "")
    return _RESOURCES.get(found.group(1), found.group(1).replace("_", " ")) if found else None
_KINDS = {"trap", "totem", "minion", "spell", "attack", "projectile", "melee", "slam", "strike", "channelling", "warcry", "grenade"}
_STYLE_TAGS = {"area", "chaining", "projectile", "melee", "slam", "strike", "channelling", "payoff", "combo", "totem", "trap", "duration", "fire", "cold", "lightning", "chaos", "physical", "cooldown"}


def _gem(name: str | dict[str, Any], level: int) -> dict[str, Any] | str:
    if isinstance(name, dict):  # a bound monster, or a minion told which of its skills to use
        return name
    best = progression_validation.best_gem_level(name, level)
    return {"name": name, "level": min(best, 20)} if best else name


def _clip(text: str, most: int) -> str:
    """A description cut at a word, never in the middle of one."""
    if len(text) <= most:
        return text
    cut = text[:most].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"


def _set_skill(client: PoB2Client, build_id: str, index: int | None, gems: list[Any], level: int, label: str = "", main: bool = True, active: int = 1) -> dict[str, Any]:
    stats = client.call(
        "set_skill_group", build_id=build_id, group_index=index, gems=[_gem(g, level) for g in gems], label=label, set_as_main=main,
        include_in_full_dps=False, main_active_skill=active,
    )["stats"]  # fmt: skip
    # A totem, trigger or other meta gem deals its damage through the skill socketed in it, so that one is the skill to measure.
    group = _main_group(stats) if main and active == 1 else None
    carried = next((a["index"] for a in (group or {}).get("active_skills") or [] if a.get("carried")), 1)
    if carried > 1 and len(gems) > 1 and any(a.get("carried") and (a.get("gem") or a.get("name")) == gems[1] for a in group["active_skills"]):
        return _set_skill(client, build_id, group["index"], gems, level, label, main, carried)
    return stats


def _main_group(stats: dict[str, Any]) -> dict[str, Any] | None:
    return next((g for g in stats.get("skills") or [] if g.get("is_main") and g.get("gems")), None)


def _index_of(client: PoB2Client, build_id: str, skill: str) -> int:
    groups = client.call("get_stats", build_id=build_id)["stats"]["skills"]
    return next(g["index"] for g in sorted(groups, key=lambda g: not g.get("is_main")) if g.get("gems") and g["gems"][0]["name"] == skill)


_BOUND_MINIONS = skill_sources.BOUND_MINIONS


def _read_skill(
    conn: sqlite3.Connection, name: str, level: int, payload: str | None = None, class_name: str | None = None, ascendancy: str | None = None, no_uniques: bool = False,
) -> dict[str, Any]:
    """The skill as the draft needs it. skill_sources.plan adds its kind, what grants it, and what is socketed in it."""
    asked = name
    name, payload, read_as = skill_sources.resolve_request(conn, name, payload)
    row = conn.execute(
        "SELECT name, weapon_types, gem_type, availability, tags_json, skill_types_json, description, stats_text FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' "
        "ORDER BY unique_triggered, availability != 'craftable', availability = 'retired_or_unavailable' LIMIT 1",
        (name.strip().lower(),),
    ).fetchone()
    try:
        source = skill_sources.plan(conn, row, level, payload, class_name, ascendancy, no_uniques)
    except ValueError as exc:
        raise ValueError(f"{exc} rank_main_skills lists the strongest skill gems of a level.") from None
    need = progression_validation.usable_from_level(row["name"])
    if need and need > level:
        raise ValueError(
            f"{row['name']} can first be used at level {need}, and this stage is level {level}. Use another skill for this stage "
            f"(rank_main_skills lists the strongest at level {level}) and switch to {row['name']} in a later one."
        )
    shield = draft_preferences.needs_shield(row)
    return {"name": row["name"], "weapon_types": _weapons_of(row["weapon_types"], row["tags_json"], row["gem_type"]), "minion": row["gem_type"] == "Minion",
            "attack": row["gem_type"] == "Attack" or shield, "shield": shield, "setup_requirement": draft_preferences.setup_requirement(row["description"]), **source,
            **({"asked_as": asked, "read_as": read_as} if read_as else {})}  # fmt: skip


def _name_resolved(skill: dict[str, Any]) -> str:
    """Every name in the request that was read as another one, for the player to check."""
    return " ".join([*skill["read_as"], "Check that this is what the player meant."])


def _arm(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], weapon_type: str | None, level: int, price: str, stage: str) -> str | None:
    """Give the main skill a weapon it can use. Spells get a wand and a focus, shield skills and shield requests a shield."""
    if skill.get("shield") or draft_preferences.asks_for_shield(weapon_type):
        return _arm_with_shield(client, conn, build_id, skill, weapon_type, level, price, stage)
    if skill.get("unarmed") or skill.get("hollow_palm"):
        return _arm_unarmed(client, conn, build_id, skill)
    kinds = skill["weapon_types"]
    if skill.get("fixed_weapon") and not skill.get("weapon_base"):
        return str(client.call("get_stats", build_id=build_id)["stats"]["equipment"]["Weapon 1"]["base_name"])  # the unique that grants the main skill
    if skill.get("weapon_base"):
        # This base grants the main skill, so it stays in the main hand.
        client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=gearing._plain(conn, "Weapon 1", skill["weapon_base"], level))
        gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 1"], weapon_base=skill["weapon_base"], replace=True, stage=stage)
        return skill["weapon_base"]
    if skill.get("copies_weapon"):
        wanted = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None
        if wanted and wanted not in kinds:
            raise ValueError(f"{skill['name']} copies a melee weapon, not a {wanted}. It works with: {', '.join(kinds)}.")
        return _arm_for_copy(client, conn, build_id, skill, [wanted] if wanted else kinds, level, price, stage)
    if weapon_type:
        wanted = draft_preferences.resolve_weapon(weapon_type, db.weapon_class)
        if kinds and wanted not in kinds:
            raise ValueError(f"{skill['name']} cannot be used with a {wanted}. It works with: {', '.join(kinds)}.")
        if wanted == "Trap" and not kinds:
            raise ValueError(f"A Trap only throws trap skills, and {skill['name']} is not one. Leave weapon_type out, or give a weapon it is used with.")
        kinds = [wanted]
    if not kinds and skill.get("attack"):
        # An attack that names no weapon uses the weapon's damage: the class's usual weapon, else any.
        cls = str((client.call("get_stats", build_id=build_id)["stats"].get("character") or {}).get("class_name") or "")
        anything = [k for k in gearing.WEAPON_KINDS if k not in _SPECIAL_WEAPONS]
        kinds = [k for k in _USUAL_WEAPONS.get(cls.title(), ()) if k not in _SPECIAL_WEAPONS] or anything
    if kinds:
        # A weapon is held for the skill that attacks with it: beside a trigger that is not the main skill, whose spell no bow changes.
        if ranks := skill.get("rank_weapon_by") if set(kinds) - _CASTER_WEAPONS else None:
            _reselect(client, build_id, _index_of(client, build_id, ranks[0]))
        try:
            base = gearing.best_weapon_base(client, conn, build_id, kinds, spare=min(25, level / 3) if ranks else 0)
        finally:
            if ranks:
                _reselect(client, build_id, _index_of(client, build_id, ranks[1]))
        if base is None:
            raise ValueError(
                f"PoB2 finds no damage for {skill['name']} with any {' or '.join(kinds)} at level {level}, so a stage built on it cannot be measured. Choose another main skill."
            )
    else:
        held = {}
        # A summoner holds a sceptre: it adds Spirit, which pays for more minions. Other spells get a wand.
        first = "Sceptre" if skill.get("minion") and conn.execute("SELECT 1 FROM bases WHERE item_class = 'Sceptre' AND req_level <= ?", (max(level, 1),)).fetchone() else "Wand"
        for slot, kind in (("Weapon 1", first), ("Weapon 2", "Focus")):
            row = conn.execute("SELECT name FROM bases WHERE item_class = ? AND req_level <= ? AND name NOT LIKE 'Runeforged %' ORDER BY req_level DESC LIMIT 1", (kind, max(level, 1))).fetchone()
            if row:
                held[slot] = row["name"]
                client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=gearing._plain(conn, slot, row["name"], level))
        base = held.get("Weapon 1")
        if base is None:
            return None
    slots = ["Weapon 1"] if kinds else ["Weapon 1", "Weapon 2"]
    gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=slots, weapon_base=base, replace=True, stage=stage)
    # Measured with the main hand already in place, so the second weapon is judged by what it adds.
    if kinds and _class_of(conn, base) in _DUAL_WIELDED and not _second_weapon(client, conn, build_id, base, level, price, stage):
        _shield_in_empty_hand(client, conn, build_id, level, price, stage)
    if kinds and _class_of(conn, base) in _CASTER_WEAPONS:
        _focus_in_empty_hand(client, conn, build_id, level, price, stage)
    return base


_CASTER_WEAPONS = frozenset({"Wand", "Sceptre"})


def _focus_in_empty_hand(client: PoB2Client, conn: sqlite3.Connection, build_id: str, level: int, price: str, stage: str) -> None:
    """A wand or sceptre leaves a hand free. A focus goes there when the main skill deals more with it, else a shield."""
    def state() -> dict[str, Any]:
        return client.call("get_stats", build_id=build_id)["stats"]

    row = conn.execute("SELECT name FROM bases WHERE item_class = 'Focus' AND req_level <= ? AND name NOT LIKE 'Runeforged %' ORDER BY req_level DESC LIMIT 1", (max(level, 1),)).fetchone()
    if (state().get("equipment") or {}).get("Weapon 2"):
        return
    before = float(state()["offense"].get("combined_dps") or 0)
    if row:
        client.call("equip_item", build_id=build_id, slot_name="Weapon 2", raw_text=gearing._plain(conn, "Weapon 2", row["name"], level))
        gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 2"], weapon_base=None, replace=True, stage=stage)
        if float(state()["offense"].get("combined_dps") or 0) > 1.01 * before:
            return
        client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")
    _shield_in_empty_hand(client, conn, build_id, level, price, stage)


def _arm_for_copy(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], kinds: list[str], level: int, price: str, stage: str) -> str:
    """The minion is a copy of the main hand, so that weapon is chosen by the minion's damage: first the base, then its mods, which
    are picked with the weapon's plain attack selected because only that is an attack of the player's."""
    def damage() -> float:
        return float(client.call("get_stats", build_id=build_id)["stats"]["offense"].get("combined_dps") or 0)

    best: tuple[float, str] | None = None
    for kind in kinds:
        for row in conn.execute("SELECT name FROM bases WHERE item_class = ? AND req_level <= ? AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name LIMIT 2", (kind, max(level, 1))):
            client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=_typical_weapon(conn, row["name"], level))
            if best is None or damage() > best[0]:
                best = (damage(), row["name"])
    if best is None or best[0] <= 0:
        raise ValueError(f"PoB2 finds no damage for {skill['name']} with any {' or '.join(kinds)} at level {level}.")
    client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=_typical_weapon(conn, best[1], level))
    groups = client.call("get_stats", build_id=build_id)["stats"].get("skills") or []
    if plain := next((g for g in groups if g.get("default_attack")), None):
        typical = client.call("get_stats", build_id=build_id)["stats"]["equipment"]["Weapon 1"]
        client.call("set_skill_group", build_id=build_id, group_index=plain["index"], only_main=True, main_active_skill=1)
        chosen = gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 1"], weapon_base=best[1], replace=True, stage=stage)
        _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
        skill["weapon_gear"] = chosen["equipped"]
        if damage() < best[0] and typical:  # an ordinary rare one serves the copy better
            client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=_typical_weapon(conn, best[1], level))
            _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
    return best[1]


def _keep_supports(client: PoB2Client, build_id: str, skill: dict[str, Any], supports: list[str], level: int) -> None:
    """A skill an item grants gets a new group each time that item is changed, and the supports stay behind in the old one."""
    group = _main_group(client.call("get_stats", build_id=build_id)["stats"]) or {}
    index = _index_of(client, build_id, skill["name"])
    linked = {str(g.get("name")) for g in group.get("gems") or [] if g.get("enabled", True)}
    if group.get("index") != index or not set(supports) <= linked:
        _set_skill(client, build_id, index, [*skill["link"], *supports], level)


def _exported_supports(client: PoB2Client, build_id: str) -> set[str]:
    """The gems linked to the main skill in what the player gets, read back from the export."""
    code = client.call("export_build", build_id=build_id)["xml"]
    copy = client.call("import_build", code_or_xml=code, name="Export check", build_id=None)["build_id"]
    try:
        return {str(g.get("name")) for g in (_main_group(client.call("get_stats", build_id=copy)["stats"]) or {}).get("gems") or []}
    finally:
        client.call("delete_session", build_id=copy)


def _shield_in_empty_hand(client: PoB2Client, conn: sqlite3.Connection, build_id: str, level: int, price: str, stage: str) -> None:
    """A second weapon that adds too little leaves the hand free, and a shield there costs nothing and blocks. It goes again only if
    the skill deals less with one."""
    def damage() -> float:
        return float(client.call("get_stats", build_id=build_id)["stats"]["offense"].get("combined_dps") or 0)

    if (client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}).get("Weapon 2"):
        return
    before = damage()
    if not gearing.equip_best_shield(client, conn, build_id):
        return
    gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 2"], replace=True, stage=stage)
    if damage() < 0.97 * before:
        client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")


def _arm_unarmed(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any]) -> None:
    """Bare hands: the skill does not work with a weapon. An off hand is worn where the skill allows one and it helps."""
    worn = client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}
    for slot in ("Weapon 1", "Weapon 2"):
        if worn.get(slot):
            client.call("unequip_slot", build_id=build_id, slot_name=slot)
    if skill.get("hollow_palm"):
        return
    before = float(client.call("get_stats", build_id=build_id)["stats"]["offense"].get("combined_dps") or 0)
    if gearing.equip_best_shield(client, conn, build_id) and float(client.call("get_stats", build_id=build_id)["stats"]["offense"].get("combined_dps") or 0) < 0.99 * before:
        client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")


def _arm_with_shield(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], weapon_type: str | None, level: int, price: str, stage: str) -> str:
    """A one-handed weapon and a rare shield. A shield attack takes its damage from the shield, so the shield is chosen first and
    the main hand is measured with it in place; for any other skill the main hand comes first."""
    allowed = [k for k in (skill["weapon_types"] or draft_preferences.SHIELD_MAIN_HANDS) if k in draft_preferences.SHIELD_MAIN_HANDS]
    if not allowed:
        raise ValueError(f"{skill['name']} is used with {', '.join(skill['weapon_types']) or 'no weapon'}, which leaves no hand free for a shield. Leave the shield out or choose another skill.")
    # 'hammer and shield' means a one-handed hammer; a weapon named on its own is taken as written.
    if draft_preferences.asks_for_shield(weapon_type):
        wanted = draft_preferences.shield_main_hand(weapon_type)
    else:
        wanted = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None
    if wanted and wanted not in allowed:
        raise ValueError(f"{skill['name']} with a shield needs a one-handed weapon: {', '.join(allowed)}. A {wanted} does not fit.")
    cls = str((client.call("get_stats", build_id=build_id)["stats"].get("character") or {}).get("class_name") or "").title()
    kinds = [wanted] if wanted else [k for k in _USUAL_WEAPONS.get(cls, ()) if k in allowed] or allowed
    if skill.get("shield") and not gearing.equip_best_shield(client, conn, build_id):
        raise ValueError(f"No shield base fits a level {level} character, and {skill['name']} hits with the shield. Choose another main skill.")
    base = gearing.best_weapon_base(client, conn, build_id, kinds)
    if base is None:
        raise ValueError(f"PoB2 finds no damage for {skill['name']} with a shield and any {' or '.join(kinds)} at level {level}. Choose another main skill.")
    client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=gearing._plain(conn, "Weapon 1", base, level))
    if not skill.get("shield") and not gearing.equip_best_shield(client, conn, build_id):
        raise ValueError(f"No shield base fits a level {level} character. Leave the shield out of weapon_type.")
    gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 1", "Weapon 2"], weapon_base=base, replace=True, stage=stage)
    return base


def _typical_shield(conn: sqlite3.Connection, level: int) -> str | None:
    """An ordinary rare armour shield, so that shield attacks are compared with the shield they hit with. None below the first shield."""
    row = conn.execute(
        "SELECT name FROM bases WHERE item_class = 'Tower Shield' AND req_level <= ? AND name NOT LIKE 'Runeforged %' "
        "AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name LIMIT 1", (max(level, 1),),
    ).fetchone()
    if row is None:
        return None
    plan = upgrades.realistic_item({"base_name": row["name"], "lines": [], "weights": []}, level, set(), ("# to armour", "#% increased armour"), tiers_below=3)
    return "\n".join([gearing._plain(conn, "Weapon 2", row["name"], level), *[line["text"] for line in (plan or {"lines": []})["lines"]]])


def typical_off_hand(conn: sqlite3.Connection, row: dict[str, Any], level: int) -> str | None:
    """Raw text of the off hand a ranked skill was measured with (`off_hand` in rank_main_skills rows), to wear in Weapon 2 for the
    same reading. None when the skill was measured with an empty off hand."""
    return _typical_shield(conn, level) if row.get("off_hand") == "Shield" else None


# One-handed weapons a melee attack can be used with in both hands.
_DUAL_WIELDED = frozenset({"One Hand Sword", "One Hand Axe", "One Hand Mace", "Claw", "Dagger", "Flail"})


def _second_weapon(client: PoB2Client, conn: sqlite3.Connection, build_id: str, base: str, level: int, price: str, stage: str) -> bool:
    """Hold a second copy of a one-handed weapon in the off hand, if that adds damage. Several attacks hit more often
    while dual wielding, and an empty off hand is the biggest loss a one-handed build can have."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    if held := (stats.get("equipment") or {}).get("Weapon 2"):
        if held.get("type") not in _DUAL_WIELDED:
            return False  # a shield, focus or quiver was chosen on purpose
        # A continuation keeps the last stage's off-hand weapon: it is judged again with this stage's main hand.
        client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")
        stats = client.call("get_stats", build_id=build_id)["stats"]
    # Worn and measured for real, with mods of the same price as the main hand: the hands take turns, so a plain copy
    # would only drag the main hand's damage down. A change to an empty slot cannot be measured without wearing it.
    before = float(stats["offense"].get("combined_dps") or 0)
    client.call("equip_item", build_id=build_id, slot_name="Weapon 2", raw_text=gearing._plain(conn, "Weapon 2", base, level))
    gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=["Weapon 2"], replace=True, stage=stage)
    after = float(client.call("get_stats", build_id=build_id)["stats"]["offense"].get("combined_dps") or 0)
    if before <= 0 or after < 1.05 * before:
        client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")
        return False
    return True


# Ordinary guide damage assumes no flask use. A charge-consuming support can
# inflate it for the first few attacks and leave an empty link on a long boss.
_FLASK_SUPPORTS = frozenset({"Ambrosia I", "Ambrosia II", "Concoct I", "Concoct II"})
# Extraction takes 10% of the Life at every use, which PoB2 does not count: three casts a second would cost 30% each second.
_HIDDEN_COST = _FLASK_SUPPORTS | {"Extraction"}


def _link(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: str | list[Any], index: int, level: int, stage: str, *, extra: bool = False, excluded: frozenset[str] = frozenset(), finished: bool = False
) -> list[str]:
    """The supports that measure best, with a mana saver in the weakest place when the skill runs dry. `skill` is the gem, or the
    totem or trigger gem and the skill socketed in it, which takes the place of one support."""
    link = [skill] if isinstance(skill, str) else list(skill)
    sockets = max(1, _SUPPORT_SOCKETS[stage] - (len(link) - 1))
    _set_skill(client, build_id, index, link, level)
    profile = profiles.campaign_state(level)[0] if level < 65 else None
    # A draft is linked before it has a tree and gear, where a support's own gain says little about the finished build. The cut
    # by keyword keeps the ones that fit the skill; `finished` measures them all, for a build that has both.
    found = optimizer.optimize_supports(
        client, conn, build_id, group_index=index, top_n=30, max_candidates=None if finished else 40 if extra else 90, full_dps=False, fill_slots=sockets, progression_profile=profile,
        exclude_supports=_HIDDEN_COST | excluded,
    )
    supports = [r["name"] for r in found.get("recommended_added_links") or []]
    # Where PoB2 measures no gain, a support whose damage it does not count is still better than an empty socket.
    # Lineage supports are rare drops, so a draft never relies on them.
    lineage = optimizer._lineage_supports(conn)
    # One that PoB2 measures as a loss stays out, even if part of it is not counted.
    loses = {r["name"] for r in found.get("top_supports") or [] if float(r.get("delta_combined_dps") or 0.0) < 0}
    for row in found.get("unmeasured_supports") or []:
        if len(supports) >= sockets:
            break
        # Only one grade of a support works on a skill, and the better one comes first.
        family = optimizer._families(conn, row["name"])
        if any(family & optimizer._families(conn, s) for s in supports):
            continue
        if row["name"] not in supports and row["name"] not in loses and row["name"].lower() not in lineage and _support_usable(row["name"], level):
            supports.append(row["name"])
    # A finished stage needs a few supports even when none of them shows a gain in PoB2 (some minions at a low tier cap).
    # Supports that apply to the skill and cost no damage fill the sockets up to that minimum.
    # The check looks at the main skill only. From level 40 the sockets upgrades.still_to_fix asks for are filled too, so the draft does not flag itself.
    need = 0 if extra else min(sockets, max(guide_preflight._FINISHED.get(stage, (0,))[0], upgrades.supports_expected(level)))
    pool = [
        r["name"] for r in found.get("top_supports") or []
        if r.get("works_with_skill") and float(r.get("delta_combined_dps") or 0.0) >= 0 and r["name"].lower() not in lineage and _support_usable(r["name"], level)
    ]  # fmt: skip

    def dead_in(stats: dict[str, Any], names: list[str]) -> set[str]:
        # A support PoB2 cannot apply to this skill (a minion support on the wrong minion type, for example) does not count,
        # the same as in the guide check.
        group = next((g for g in stats.get("skills") or [] if g.get("index") == index), None) or {}
        return {
            g.get("name") for g in group.get("gems") or []
            if g.get("support") and (g.get("not_applied") or g.get("err") or not g.get("enabled", True))
        } & set(names)  # fmt: skip

    stats = _set_skill(client, build_id, index, [*link, *supports], level)
    dead = dead_in(stats, supports)
    if dead:
        supports = [s for s in supports if s not in dead]
        stats = _set_skill(client, build_id, index, [*link, *supports], level)
    # Each filler is tried on the link as it stands: it stays only if it applies and the link loses no damage with it,
    # because a support measured alone can still cost damage next to the others.
    best = float(stats["offense"].get("combined_dps") or 0)
    for name in pool:
        if len(supports) >= need:
            break
        if name in supports or name in dead or any(optimizer._families(conn, name) & optimizer._families(conn, s) for s in supports):
            continue  # of two supports of one family, such as two Masteries, only one works
        trial = _set_skill(client, build_id, index, [*link, *supports, name], level)
        dps = float(trial["offense"].get("combined_dps") or 0)
        if dead_in(trial, [name]) or dps < best * 0.999:
            dead.add(name)
            continue
        supports.append(name)
        best = dps
    _set_skill(client, build_id, index, [*link, *supports], level)
    return supports


def _better_link(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], supports: list[str], level: int, stage: str,
                 excluded: frozenset[str], spirit_limit: float | None) -> list[str]:
    """The first link was chosen before there was a tree and gear, among the supports that looked best by their keywords. Now every
    one that fits is measured, and the new link stays only if the build deals more to a lone boss with it over a whole fight."""
    def worth(bid: str) -> tuple[float, float]:
        stats = client.call("get_stats", build_id=bid)["stats"]
        sheet = float(stats["offense"].get("combined_dps") or 0)
        lasts = float(stats["offense"].get("kept_up_dps", sheet) or 0) / sheet if sheet > 0 else 0.0
        reach = headline.measure(client, bid, stats)
        whole = float(reach.get("reachable_boss_dps") or 0)
        return (float(reach.get("main_skill_dps") or 0) * lasts, whole * lasts) if whole else (sheet * lasts, sheet * lasts)

    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        found = _link(client, conn, work, skill["link"], _index_of(client, work, skill["name"]), level, stage, excluded=excluded, finished=True)
        _reselect(client, work, _index_of(client, work, skill["name"]))
        if set(found) == set(supports) or len(found) < len(supports) or _spirit_left(client.call("get_stats", build_id=work)["stats"], spirit_limit) < 0:
            return supports
        named, whole = worth(work)
    finally:
        client.call("delete_session", build_id=work)
    named_now, whole_now = worth(build_id)
    if named < named_now or whole < 1.02 * whole_now:
        return supports
    index = _index_of(client, build_id, skill["name"])
    _set_skill(client, build_id, index, [*skill["link"], *found], level)
    _reselect(client, build_id, index)
    return found


def _support_usable(name: str, level: int) -> bool:
    need = progression_validation.usable_from_level(name)
    return need is None or need <= level


def _save_mana(client: PoB2Client, conn: sqlite3.Connection, build_id: str, index: int, skill: str | list[Any], supports: list[str], level: int) -> str | None:
    """Swap one support if that gives more damage over a whole fight."""
    from poe2_mcp.support_review import support_effect_note

    link = [skill] if isinstance(skill, str) else list(skill)
    stats = client.call("get_stats", build_id=build_id)["stats"]
    if not supports or not upgrades.runs_dry(stats):
        return None
    now = float(stats["offense"].get("kept_up_dps", stats["offense"].get("combined_dps")) or 0)
    tier = optimizer.resolve_support_tier_cap(None, profiles.campaign_state(level)[0] if level < 65 else None)
    removals = client.call("eval_supports", build_id=build_id, group_index=index, candidates=[], measure_removals=True)["removals"]
    # Automatic changes cannot weigh losing charge generation, extra hits or crowd control.
    removals = [r for r in removals if not support_effect_note(conn, r["name"])]
    if not removals:
        return None
    weakest = max(removals, key=lambda r: float(r.get("delta_combined_dps") or 0))
    kept = [s for s in supports if s.lower() != weakest["name"].lower()]
    options = optimizer._filter_compatible_supports(conn, [g if isinstance(g, str) else str(g["name"]) for g in link], {s.lower() for s in supports}, {s.lower() for s in kept}, True, None, tier)
    lineage, blocked = optimizer._lineage_supports(conn), optimizer.load_conditional_supports(conn)
    exact = optimizer._exact_link_sizes(conn)
    options = [o for o in options if o not in _HIDDEN_COST and not o.startswith("Lifetap") and o.lower() not in lineage and o.lower() not in blocked and o.lower() not in exact]
    rows = client.call("eval_supports", build_id=build_id, group_index=index, candidates=options, replace_index=weakest["gem_index"])["results"]
    rows = [r for r in rows if r.get("applied", True) and float(r.get("delta_life_cost") or 0) < 1]
    if not rows:
        return None
    # The worker measures each candidate at its own speed, costs and leech rate.
    best = max(rows, key=lambda r: float(r.get("kept_up_dps") or 0))
    if float(best.get("kept_up_dps") or 0) <= 1.1 * now:
        return None
    supports[supports.index(next(s for s in supports if s.lower() == weakest["name"].lower()))] = best["name"]
    _set_skill(client, build_id, index, [*link, *supports], level)
    return f"{best['name']} instead of {weakest['name']}: less damage per use, more over a whole fight because the mana lasts longer."


def _spirit_left(stats: dict, limit: float | None) -> float:
    defense = stats["defense"]
    free = float(defense.get("spirit_unreserved") or 0)
    if limit is None:
        return free
    reserved = defense.get("spirit_reserved")
    if reserved is None:
        reserved = sum(g.get("spirit_reserved") or 0 for g in stats.get("skills", []))
    return min(free, limit - float(reserved))


def _add_auras(client: PoB2Client, conn: sqlite3.Connection, build_id: str, level: int, stage: str, weapon_kinds: list[str], spirit_limit: float | None = None, limits: dict | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Spend free Spirit on the persistent buffs that measure best, and name the ones that would fit but that PoB2 cannot measure."""
    added: list[dict[str, Any]] = []
    fitting: list[str] = []
    rows = conn.execute(
        "SELECT name, spirit_cost, weapon_types FROM gems WHERE spirit_cost > 0 AND gem_type IN ('Buff', 'Banner') AND availability != 'retired_or_unavailable' AND unique_triggered = 0 ORDER BY name"
    ).fetchall()
    for _ in range(3):
        stats = client.call("get_stats", build_id=build_id)["stats"]
        main = _main_group(stats)
        free = _spirit_left(stats, spirit_limit)
        unavailable = _spirit_left(stats, None) - free
        have = {str(g.get("name")).lower() for grp in stats.get("skills") or [] for g in grp.get("gems") or []}
        options = [
            r["name"] for r in rows
            if r["spirit_cost"] <= free and r["name"].lower() not in have and r["name"] not in _AURAS_TO_CHOOSE_YOURSELF
            and not excluded_skill(r["name"], limits or {}, conn)
            and "Invocation" not in r["name"] and not r["name"].startswith("Cast on") and legality.allows(conn, stats, r["name"])
            and (not r["weapon_types"] or not weapon_kinds or set(weapon_kinds) & set(r["weapon_types"].split(", ")))
            and progression_validation.best_gem_level(r["name"], level) is not None
        ]
        if not options or main is None:
            break
        base = gearing._state(client, build_id)
        weights, hit_matters = gearing._weights("balanced", base, stage)
        base, fits = _fit_gems(client, build_id, options, level, hit_matters=hit_matters)
        best: tuple[float, dict[str, Any], dict[str, Any]] | None = None
        fitting = []
        for name, (gem_level, row) in fits.items():
            if gem_level is None or row["spirit"] < unavailable:
                continue
            gain = 100 * (upgrades.score(row, base, weights) / upgrades.score(base, base, weights) - 1)
            fitting.append(name)
            if gain >= _AURA_GAIN and (best is None or gain > best[0]):
                best = (gain, {"name": name, "level": gem_level}, row)
        if best is None:
            break
        client.call("set_skill_group", build_id=build_id, group_index=None, gems=[best[1]], label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
        fitting.remove(best[1]["name"])
        _reselect(client, build_id, main["index"])
        added.append({"note": "Stays on. Switch it on once.", "skill": best[1]["name"], "gem_level": best[1]["level"], "spirit": next(float(r["spirit_cost"]) for r in rows if r["name"] == best[1]["name"]), "damage_pct": upgrades._pct(best[2]["dps"], base["dps"]), "toughness_pct": upgrades._pct(best[2]["ehp"], base["ehp"])})
    for name, suits, note in _WORKS_WITHOUT_PROOF:
        stats = client.call("get_stats", build_id=build_id)["stats"]
        cost = next((float(r["spirit_cost"]) for r in rows if r["name"] == name), 0)
        if name == "Herald of Thunder" and not weapon_kinds:
            continue  # it needs kills with attacks
        if name not in fitting or not suits(stats["defense"], stats["offense"]) or cost > _spirit_left(stats, spirit_limit):
            continue
        level_that_fits = _level_within_attributes(client, build_id, name, level)
        if not level_that_fits:
            continue
        index = _main_group(stats)["index"]
        client.call("set_skill_group", build_id=build_id, group_index=None, gems=[{"name": name, "level": level_that_fits}], label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
        _reselect(client, build_id, index)
        fitting.remove(name)
        added.append({"note": note, "skill": name, "gem_level": level_that_fits, "spirit": cost,
                      "why": "The damage numbers leave out what it adds (PoB2 does not count it), but this character can use it and the Spirit was free."})
    return added, fitting


def _add_minions(client: PoB2Client, conn: sqlite3.Connection, build_id: str, level: int, main_index: int, stage: str, spirit_limit: float | None = None, max_buttons: int | None = None) -> list[dict[str, Any]]:
    """A summoner runs several kinds of minion at once. Spend free Spirit on the ones that add the most damage, all counted together."""
    rows = conn.execute(
        # Offerings and Raise Zombie cost no Spirit and still add a lot, so every minion gem is measured.
        "SELECT name, MIN(spirit_cost) AS spirit_cost, description FROM gems WHERE gem_type = 'Minion' AND availability = 'craftable' GROUP BY name ORDER BY name"
    ).fetchall()
    rows = [r for r in rows if r["name"] not in _BOUND_MINIONS]
    added: list[dict[str, Any]] = []
    kinds = {r["name"].lower() for r in conn.execute("SELECT name FROM gems WHERE gem_type = 'Minion'")}
    main_name = next((str(g["gems"][0]["name"]) for g in client.call("get_stats", build_id=build_id)["stats"].get("skills") or []
                      if g.get("index") == main_index and g.get("gems")), "")  # fmt: skip
    for group in client.call("get_stats", build_id=build_id)["stats"].get("skills") or []:
        name = str((group.get("gems") or [{}])[0].get("name") or "").lower()
        if name in kinds and group.get("enabled", True) and not group.get("is_main") and not group.get("include_in_full_dps"):
            # A minion an item grants, such as a sceptre's Skeletal Warrior, fights too.
            client.call("set_skill_group", build_id=build_id, group_index=group["index"], only_full_dps=True)
    for _ in range(6):  # stops early once nothing left adds 5%
        stats = client.call("get_stats", build_id=build_id)["stats"]
        free = _spirit_left(stats, spirit_limit)
        unavailable = _spirit_left(stats, None) - free
        have = {str(g.get("name")).lower() for grp in stats.get("skills") or [] for g in grp.get("gems") or []}
        # The stored Spirit cost is not what a gem of this level reserves, so every option is measured.
        allow_active = max_buttons is None or len(stats_buttons(stats)) < max_buttons
        bones = any(name.startswith("skeletal") for name in have)  # an Offering is made from one of your Skeletons
        options = [r for r in rows if (allow_active or r["spirit_cost"]) and (bones or not re.search(r"\b(?:Skewer|Impale) a Skeleton", str(r["description"]))) and r["name"].lower() not in have and progression_validation.best_gem_level(r["name"], level) is not None
                   and legality.allows(conn, stats, r["name"])]
        if not options:
            break
        base, fits = _fit_gems(client, build_id, [r["name"] for r in options], level, full_dps=True)
        best: tuple[float, dict[str, Any], dict[str, Any], float] | None = None
        useless = set()
        for name, (gem_level, row) in fits.items():
            if gem_level is None or row["spirit"] < unavailable:
                useless.add(name)  # neither attributes nor Spirit come back while this adds more
                continue
            gain = upgrades._pct(row["dps"], base["dps"])
            if gain < 1:
                useless.add(name)
            if gain >= 5 and (best is None or gain > best[0]):
                best = (gain, {"name": name, "level": gem_level}, row, round(free + unavailable - float(row["spirit"])))
        if best is None:
            break
        rows = [r for r in rows if r["name"] not in useless]
        client.call("set_skill_group", build_id=build_id, group_index=None, gems=[best[1]], label="", set_as_main=False, include_in_full_dps=True, main_active_skill=1)
        index = _index_of(client, build_id, best[1]["name"])
        supports = _link(client, conn, build_id, best[1]["name"], index, level, stage, extra=True)  # selects it for a moment
        # Some supports raise the Spirit a minion reserves. Drop them from the end until it fits, or drop the minion.
        while _spirit_left(client.call("get_stats", build_id=build_id)["stats"], spirit_limit) < 0 and supports:
            supports = supports[:-1]
            client.call("set_skill_group", build_id=build_id, group_index=index, gems=[best[1], *[_gem(s, level) for s in supports]], label="",
                        set_as_main=False, include_in_full_dps=True, main_active_skill=1)
        if _spirit_left(client.call("get_stats", build_id=build_id)["stats"], spirit_limit) < 0:
            client.call("remove_skill_group", build_id=build_id, group_index=index)
            _reselect(client, build_id, _index_of(client, build_id, main_name) if main_name else main_index)
            break
        client.call("set_skill_group", build_id=build_id, group_index=index, only_full_dps=True)
        _reselect(client, build_id, main_index)
        current = client.call("get_stats", build_id=build_id)["stats"]
        paid = round(_spirit_left(stats, None) - _spirit_left(current, None))
        reserves = paid > 0
        added.append({"supports": supports,
            "role": "Minion" if reserves else "Minion buff",
            "note": "Another kind of minion. Summon it once; it stays while its Spirit is reserved." if reserves
            else "Costs no Spirit, so it is cast during the fight, as its text says (on a corpse or one of your minions). Put it in the rotation.",
            "skill": best[1]["name"], "gem_level": best[1]["level"],
            "spirit": paid, "damage_pct": round(best[0], 1), "toughness_pct": 0.0,
        })  # fmt: skip
    return added


def _drop_unpaid_buffs(client: PoB2Client, build_id: str, main: str, auras: list[dict[str, Any]], spirit_limit: float | None) -> list[str]:
    """Supports and gem levels chosen after the buffs can raise what a companion reserves. The buff worth least then goes, or the game
    would switch something off."""
    dropped = []

    def remove(entry: dict[str, Any]) -> None:
        client.call("remove_skill_group", build_id=build_id, group_index=_index_of(client, build_id, entry["skill"]))
        _reselect(client, build_id, _index_of(client, build_id, main))
        auras.remove(entry)

    while _spirit_left(client.call("get_stats", build_id=build_id)["stats"], spirit_limit) < 0:
        # Added best first, buffs after further minions. What the main skill needs has a role and no damage of its own: it stays.
        optional = [a for a in reversed(auras) if float(a.get("spirit") or 0) > 0 and (not a.get("role") or (a["role"] == "Minion" and a["damage_pct"] > 0))]
        if not optional:
            break
        last = next((a for a in optional if not a["skill"].startswith("Skeletal")), optional[0])
        remove(last)
        if last["skill"].startswith("Skeletal") and not main.startswith("Skeletal") and not any(a["skill"].startswith("Skeletal") for a in auras):
            for offering in [a for a in auras if a.get("role") == "Minion buff" and a["skill"].endswith("Offering")]:
                remove(offering)  # it is made from one of the Skeletons
                dropped.append(f"{offering['skill']} was left out again: it needs a Skeleton, and {last['skill']} had to go.")
        dropped.append(f"{last['skill']} was left out again: with the finished gems and gear the Spirit does not cover it.")
    return dropped


_CURSE_GAIN = 8.0  # a curse is one more button, so it has to be worth it


def _add_curse(client: PoB2Client, conn: sqlite3.Connection, build_id: str, level: int, main_index: int) -> dict[str, Any] | None:
    """The curse that adds the most damage, if it adds enough to be worth a button."""
    names = [r["name"] for r in conn.execute(
        "SELECT DISTINCT name FROM gems WHERE gem_type = 'Spell' AND availability = 'craftable' AND tags_json LIKE '%\"curse\"%' ORDER BY name"
    ) if progression_validation.best_gem_level(r["name"], level) is not None]  # fmt: skip
    if not names:
        return None
    base, fits = _fit_gems(client, build_id, names, level)
    found: list[tuple[float, dict[str, Any], dict[str, Any]]] = []
    for name, (gem_level, row) in fits.items():
        if gem_level is not None and (gain := upgrades._pct(row["dps"], base["dps"])) >= _CURSE_GAIN:
            found.append((gain, {"name": name, "level": gem_level}, row))
    best = None
    # A low gem level of some curses cannot affect enemies above a level, and PoB2 counts it anyway, so check before keeping one.
    for candidate in sorted(found, key=lambda f: -f[0]):
        client.call("set_skill_group", build_id=build_id, group_index=None, gems=[candidate[1]], label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
        _reselect(client, build_id, main_index)
        useless = damage_coverage.for_build(client, build_id).get("counted_but_has_no_effect") or []
        if not any(str(line).startswith(candidate[1]["name"] + " ") for line in useless):
            best = candidate
            break
        client.call("remove_skill_group", build_id=build_id, group_index=_index_of(client, build_id, candidate[1]["name"]))
        _reselect(client, build_id, main_index)
    if best is None:
        return None
    return {"supports": [], "role": "Curse", "skill": best[1]["name"], "gem_level": best[1]["level"], "spirit": 0, "damage_pct": round(best[0], 1), "toughness_pct": 0.0,
            "note": "Cast it on rare monsters and bosses before attacking; packs die without it. Put it in the bossing rotation."}


def _fit_gems(
    client: PoB2Client, build_id: str, names: list[str], level: int, full_dps: bool = False, hit_matters: bool = False
) -> tuple[dict[str, Any], dict[str, tuple[int | None, dict[str, Any]]]]:
    """(the build as it is, {gem: (level, the build with it)}) with each gem on its own as one more skill, at the highest level the
    character has the attributes for. The level is None when there is none. The build is not touched.

    The requirement rises with the gem level, and a few levels lower often need nothing at all, so a big shortfall at the
    top level is no reason to give up on the gem. All gems are searched together, one call per step."""

    def measure(levels: dict[str, int]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        res = client.call("measure_changes", build_id=build_id, hit_matters=hit_matters, changes=[
            {"groups": [{"gems": [{"name": name, "level": gem_level}], "include_in_full_dps": full_dps}]} for name, gem_level in levels.items()
        ])  # fmt: skip
        return res["baseline"], dict(zip(levels, res["results"], strict=True))

    tops = {name: min(progression_validation.best_gem_level(name, level) or 1, 20) for name in names}
    base, rows = measure(tops)
    out = {name: (None if row["unmet"] else tops[name], row) for name, row in rows.items()}
    span = {name: (max(progression_validation.gem_tier(name) or 1, 1), tops[name] - 1) for name, (found, _) in out.items() if found is None}
    while middle := {name: (low + high) // 2 for name, (low, high) in span.items() if low <= high}:
        for name, row in measure(middle)[1].items():
            low, high = span[name]
            if row["unmet"]:
                span[name] = (low, middle[name] - 1)
            else:
                out[name], span[name] = (middle[name], row), (middle[name] + 1, high)
    return base, out


def _level_within_attributes(client: PoB2Client, build_id: str, name: str, level: int) -> int | None:
    """The highest gem level for which the character has the attributes."""
    return _fit_gems(client, build_id, [name], level)[1][name][0]


def _lower_unusable_gems(client: PoB2Client, conn: sqlite3.Connection, build_id: str, main: str, links: list[dict[str, Any]]) -> list[str]:
    """A gem whose attributes the finished character lacks does nothing in the game. A few levels lower it needs less: lower it until
    it works, and say so. Free Attribute passives are moved first. A gem that would lose more than five levels is left as it is."""
    gearing.settle_attributes(client, conn, build_id)
    first: dict[int, int] = {}
    names: dict[int, str] = {}
    while True:
        stats = client.call("get_stats", build_id=build_id)["stats"]
        if not gearing._short(stats):
            break
        have = stats["attributes"]
        found = next(((g, gem) for g in stats["skills"] if not g.get("granted") for gem in (g.get("gems") or [])[:1]
                      if any(float(v or 0) > float(have.get(a) or 0) for a, v in (gem.get("needs") or {}).items())
                      and gem["level"] > 1 and first.get(g["index"], gem["level"]) - gem["level"] < 5), None)
        if not found:
            break
        group, gem = found
        first.setdefault(group["index"], gem["level"])
        names[group["index"]] = str(gem["name"])
        gems = [{k: g[k] for k in upgrades._GEM_FIELDS if g.get(k) is not None} for g in group["gems"]]
        gems[0]["level"] -= 1
        client.call("set_skill_group", build_id=build_id, group_index=group["index"], gems=gems, label=group.get("label") or "", set_as_main=False,
                    include_in_full_dps=bool(group.get("include_in_full_dps")), main_active_skill=group.get("main_active_skill") or 1)
    if not first:
        return []
    _reselect(client, build_id, _index_of(client, build_id, main))
    now = {g["index"]: g["gems"][0]["level"] for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g.get("gems")}
    for link in links:
        for index, name in names.items():
            if link.get("skill") == name:
                link["gem_level"] = now[index]
    return [f"{names[i]} is set to gem level {now[i]} instead of {was}: at the higher level this character lacks the attributes for it." for i, was in first.items() if now[i] < was]


def _granted_skills(conn: sqlite3.Connection, stats: dict[str, Any], known: list[str]) -> list[dict[str, str]]:
    """Skills that passives or items bring along, without the plain attack of the weapon. Players overlook these."""
    out = []
    for group in stats.get("skills") or []:
        name = str((group.get("gems") or [{}])[0].get("name") or "")
        if not name or name in known or group.get("is_main") or str(group.get("slot") or "").startswith("Weapon"):
            continue
        row = conn.execute("SELECT description FROM gems WHERE name = ? LIMIT 1", (name,)).fetchone()
        # Gems socketed into it go along: Ezomyte Standard works only with a curse socketed in it.
        linked = [str(g.get("name")) for g in (group.get("gems") or [])[1:] if g.get("name") and g.get("enabled") is not False]
        out.append({"skill": name, "what_it_does": _clip(str(row["description"]), 240) if row else "See the passive or item that grants it.", "linked": linked})
    return out


def _buffs_to_consider(conn: sqlite3.Connection, spirit: float, fitting: list[str], main_skill: str, offense: dict[str, Any], off_hand: str) -> list[dict[str, str]]:
    def tags(name: str) -> set[str]:
        row = conn.execute("SELECT tags_json FROM gems WHERE name = ? ORDER BY gem_tier DESC LIMIT 1", (name,)).fetchone()
        return set(json.loads(row["tags_json"])) & _STYLE_TAGS if row else set()

    main = tags(main_skill)
    out = []
    for name in sorted(fitting, key=lambda n: (-len(tags(n) & main), n)):
        row = conn.execute("SELECT spirit_cost, description FROM gems WHERE name = ? AND spirit_cost BETWEEN 1 AND ? LIMIT 1", (name, spirit)).fetchone()
        if row and all(has(offense, off_hand) for text, has in _BUFF_NEEDS if text.search(row["description"])):
            out.append({"skill": name, "what_it_does": _clip(str(row["description"]), 240)})
    return out[:8]


def _reselect(client: PoB2Client, build_id: str, index: int) -> None:
    group = next(g for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g["index"] == index)
    gems = [{k: g[k] for k in upgrades._GEM_FIELDS if g.get(k) is not None} for g in group["gems"]]
    client.call(
        "set_skill_group", build_id=build_id, group_index=index, gems=gems, label=group.get("label") or "", set_as_main=True,
        include_in_full_dps=False, main_active_skill=group.get("main_active_skill") or 1,
    )  # fmt: skip


def _level_range(previous: int, level: int, stage: str) -> str:
    if previous == level:
        return f"Lv {level}"
    if stage in ("endgame", "pinnacle"):
        return f"Lv {level}+"
    if stage == "early_maps" and not previous:
        return f"Lv {min(65, level)}-{level}"
    return f"Lv {previous + 1 if previous else 1}-{level}"


def _count_notes(offence: dict[str, Any], charges: tuple[int, str, float] | None = None, free: bool = False) -> list[str]:
    """What one number stands for when a skill works through totems or traps. `free`: a keystone lets the totems stand without charges."""
    notes = []
    if charges and free:
        notes.append(f"One totem's damage. Each reserves Spirit while it stands and lasts {charges[2]:g} s")
    elif charges:
        # The limit of totems says little when every one of them costs charges: how many stand depends on the charges.
        notes.append(f"One totem's damage. Each costs {charges[0]} {charges[1]} and lasts {charges[2]:g} s, so keeping N of them up takes {charges[0] / charges[2]:.2g} x N charges a second")
    elif (totems := int(float(offence.get("totems_allowed") or 0))) >= 1:
        notes.append(f"One totem's damage; up to {totems} can stand at once" if totems > 1 else "One totem's damage")
    if rain := int(float(offence.get("rain_projectiles") or 0)):
        notes.append(f"Each use drops {rain} projectiles on the area and PoB2 counts one: a target that several of them hit takes up to {rain} times the hit damage shown")
    if (cooldown := float(offence.get("trap_cooldown") or 0)) > 0:
        notes.append(f"One throw every {cooldown:.1f} s, the trap's cooldown")
    return notes


def _guide_stage(
    stats: dict[str, Any], build_id: str, stage: str, level_range: str, gear: dict[str, Any], taken: list[dict[str, Any]], missing: list[dict[str, Any]],
    granted: list[dict[str, str]], supports: list[str], auras: list[dict[str, Any]], ascendancy_order: list[str],
    skill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The stage as the guide needs it. Only `<replace: ...>` texts are left to write."""
    offence = stats["offense"]
    name = (_main_group(stats) or {})["gems"][0]["name"]
    label, gems, extra = skill_sources.shown(skill, offence) if skill else (name, [name], [])
    skills = [{"label": label, "gems": [*gems, *supports], "role": "Main", "weapon_set": "Both"}]
    if any(s.startswith("Concentrated Area") for s in supports):
        skills[0]["notes"] = "Concentrated Area is for bosses: it makes the area smaller. If packs survive at the edges while mapping, take it out."
    skills += [{"label": a["skill"], "gems": [a["skill"], *a.get("supports", [])], "role": a.get("role", "Buff"), "weapon_set": "Both", "spirit_cost": a["spirit"], "notes": a["note"]} for a in auras]
    skills += [{"label": g["skill"], "gems": [g["skill"], *g.get("linked", [])], "role": "Buff", "weapon_set": "Both", "notes": f"<replace: when to press it, or that it works on its own. {g['what_it_does']}>"} for g in granted]
    charges = (skill or {}).get("charges")
    boss = str(offence.get("enemy") or "None")
    enemy = {"None": "an ordinary monster of this level", "Boss": "a map boss", "Pinnacle": "a pinnacle boss", "Uber": "an uber pinnacle boss"}.get(boss, boss)
    profile = {
        "dps": round(float(offence.get("combined_dps") or 0)) or None, "skill": gems[-1], "variant": str(offence.get("main_skill_stat_set_label") or "normal use"),
        "enemy": enemy, "assumptions": ["No flasks and no temporary buffs", "The skill is used without a pause", *(_count_notes(offence, charges, ((skill or {}).get("charge_source") or {}).get("kind") == "keystone")), *extra], "method": "PoB2 combined_dps",
    }  # fmt: skip
    if name in CYCLE_SKILLS:
        profile.update(dps=None, method="Unverified. Measure a complete cycle.",
                       assumptions=["Extraction timing or incoming-hit frequency unknown."])
    unknown = {**profile, "dps": None, "method": "not modeled in PoB2"}
    needed = (skill or {}).get("grants") or ([skill["grant"]] if (skill or {}).get("grant") else [])
    pays = [skill["charge_source"]["grant"]] if (skill or {}).get("charge_source", {}).get("kind") == "unique" else []
    if needed:
        skills[0]["notes"] = f"Granted by {' and '.join(skill_sources.describe_grant(g) for g in needed)}. {skills[0].get('notes') or ''}".strip()
    out: dict[str, Any] = {
        "stage_id": f"{stage}-{stats['character'].get('level')}".replace("_", "-"),
        "label": _LABELS[stage],
        "level_range": level_range,
        "stage_type": stage,
        "summary": "<replace: one sentence on what the player can do at this point and what to look forward to>",
        "build_id": build_id,
        "skills": skills,
        "damage_profiles": {"ordinary": profile},
        "gear_priorities": skill_sources.with_granting_items([
            {"slot": e["slot"], "target_base": e["base"], "priority_stats": e["mods"], **({"rune_or_soul_core": e["rune"]} if e.get("rune") else {})}
            for e in gear["equipped"] if e["mods"]
        ], [*needed, *pays]),
        "passive_milestones": [t["passive"] for t in taken if not t.get("ascendancy")],
        "ascendancy_order": ascendancy_order,
        "damage_gaps": [
            {"mechanic": m["mechanic"], "effect": f"<replace: say simply what this does: {'; '.join(m['lines'][:4])}>", "handled": "<replace: your estimate, or what the player should know>", "counted_in": "none"} for m in missing
        ],
        "easy_upgrades": [],
    }
    if not stage.startswith("campaign"):
        out["damage_profiles"] |= {"buffed": unknown, "rotation": dict(unknown)}
    return out


def _tags(conn: sqlite3.Connection, skill: str) -> set[str]:
    """The gem's tags, lower case ("curse", "banner", "spell"...)."""
    row = conn.execute("SELECT tags_json FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill,)).fetchone()
    return {str(t).lower() for t in json.loads(row["tags_json"] or "[]")} if row else set()


_TIMED_RE = re.compile(r"\b(?:bone|pain|soul) offering\b|\bblood sacr(?:ifice|ament)\b|\bsigil of power\b|\bwarcry\b|\b\w+ cry\b", re.I)
_CORPSE_RE = re.compile(r"corpse", re.I)


def _rotation(conn: sqlite3.Connection, guide_stage: dict[str, Any], minion_main: bool) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, str]]]:
    """A starting rotation and the upkeep of timed buffs, from the stage's own skills. Each step names its stage."""
    where = [guide_stage["stage_id"]]
    mapping: list[dict[str, Any]] = []
    bossing: list[dict[str, Any]] = []
    upkeep: list[dict[str, str]] = []
    for s in guide_stage["skills"]:
        name, role = s["gems"][0], str(s.get("role") or "")
        if "banner" in _tags(conn, name):
            # It reserves Spirit and builds Glory by itself, but placing the banner is a button press.
            mapping.append({"skill": name, "detail": "Attack to fill Glory, then place the banner where the big fight is.", "stages": where, "optional": True})
            bossing.append({"skill": name, "detail": "Place it at the boss as soon as Glory is full.", "stages": where, "optional": True})
            continue
        if float(s.get("spirit_cost") or 0) > 0:
            continue  # stays on by itself: the rotation must not spend a step on it
        row = conn.execute("SELECT description, tags_json FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (name,)).fetchone()
        text = str(row["description"]) if row else ""
        tags = json.loads(row["tags_json"] or "[]") if row else []
        persistent = "persistent" in tags
        if role != "Main" and "minion" not in tags and gearing._needs(conn, name):
            # A skill a passive or item grants that fires by itself ("Your Strikes...", "Your placed Banners..."): no button.
            needs = sorted(gearing._needs(conn, name))
            kinds = " and ".join(n + "s" for n in needs)
            main = guide_stage["skills"][0]["gems"][0] if guide_stage["skills"] else ""
            has = set().union(*(_tags(conn, g) for x in guide_stage["skills"] for g in x.get("gems") or [])) | gearing._focus_words(conn, main)
            socketed = re.search(r"\bsocketed (curse|spell|mace|fire|cold|lightning) skills?\b", text, re.I)
            carried = [g for g in s["gems"][1:] if socketed and socketed.group(1).lower() in _tags(conn, g)]
            banners = [x["gems"][0] for x in guide_stage["skills"] if x.get("gems") and _tags(conn, x["gems"][0]) & {"banner"}]
            if needs and not set(needs) & has:
                detail = f"Does nothing in this build: it only works off {kinds}, and the build uses none."
            elif socketed and not carried:
                # Ezomyte Standard: the banner carries a curse that has to be socketed into this skill.
                curses = [x["gems"][0] for x in guide_stage["skills"] if x.get("gems") and "curse" in _tags(conn, x["gems"][0])]
                detail = (f"Does nothing yet: socket a {socketed.group(1).lower()} gem into it"
                          + (f" (for example {curses[0]})" if curses else "") + f", and it works off your {kinds}.")
            elif "banner" in needs and banners:
                detail = f"Nothing to press: it works off your placed banners. Attack to fill Glory, then place {' or '.join(banners)}."
            else:
                detail = f"Nothing to press: it works by itself off your {kinds}." if needs else "Nothing to press: it works by itself."
            mapping.append({"skill": name, "stages": where, "optional": True, "detail": detail})
            continue
        if name == "Pain Offering":
            detail = ("Skewer a spare Skeleton near the army before a hard fight. Keep your main attacker alive. "
                      "Refresh when the spike dies or expires. Without a spare, skip the buff and use ordinary damage.")
            for steps in (mapping, bossing):
                steps.append({"skill": name, "detail": detail, "stages": where})
            upkeep.append({"mechanic": name, "source": "A spare Skeleton", "action": detail, "when": "Before a hard fight"})
            continue
        if persistent and role != "Main" and "minion" not in tags:
            used = next((x for x in re.split(r"(?<=[.])\s+", text) if x.startswith("Using this Skill")), "")
            mapping.append({"skill": name, "detail": f"Switch it on once; it stays on. {used}".strip(), "stages": where, "optional": True})
            continue
        if persistent and role != "Main":
            # A minion that stays, such as one a passive grants for no Spirit: nothing to press in a fight.
            mapping.append({"skill": name, "detail": "Summon it once; it stays up on its own.", "stages": where, "optional": True})
            continue
        if role == "Main" and minion_main and persistent:
            mapping.append({"skill": name, "detail": "Summon them once; they fight on their own and come back when they die.", "stages": where})
        elif role == "Main" and not _TIMED_RE.search(name) and not _CORPSE_RE.search(text):
            mapping.append({"skill": name, "detail": "Use it on every pack.", "stages": where})
            bossing.append({"skill": name, "detail": "Use it on the boss between dodges.", "stages": where})
        elif role == "Curse":
            bossing.insert(0, {"skill": name, "detail": "Cast it on the boss first, and again when it runs out.", "stages": where})
            mapping.append({"skill": name, "detail": "Only on rare monsters that take long to kill.", "stages": where, "optional": True})
        elif _TIMED_RE.search(name):
            mapping.append({"skill": name, "detail": "Use it as a big pack fight starts; it lasts a few seconds.", "stages": where})
            bossing.insert(0, {"skill": name, "detail": "Use it before you start on the boss, and again whenever it runs out.", "stages": where})
            upkeep.append({"mechanic": name, "source": f"The {name} skill", "action": f"Press {name}", "when": "At the start of every big fight, and again when it runs out"})
        elif _CORPSE_RE.search(text) and role == "Main":
            mapping.append({"skill": name, "detail": "Use it on corpses as each pack dies, and keep it going.", "stages": where})
            bossing.append({"skill": name, "detail": "Use it before the boss and again whenever it can be used.", "stages": where})
        elif _CORPSE_RE.search(text):
            mapping.append({"skill": name, "detail": "Use it on corpses after a pack dies, for extra help.", "stages": where, "optional": True})
        elif role == "Leveling":
            mapping.append({"skill": name, "detail": f"Use it until {guide_stage['skills'][0]['gems'][0]} is available.", "stages": where})
        else:
            mapping.append({"skill": name, "detail": "Optional: use it when it helps.", "stages": where, "optional": True})
    if guide_stage["skills"] and guide_stage["skills"][0]["gems"][0] == "Cobra Lash":
        if any(s["gems"][0] == "Bloodstalker" for s in guide_stage["skills"]):
            mapping = [step for step in mapping if step["skill"] != "Bloodstalker"]
            mapping.insert(0, {"skill": "Bloodstalker", "detail": "Enter Stealth before throwing Cobra Lash so the projectile chains.", "stages": where})
        else:
            mapping.append({"skill": "Cobra Lash", "detail": "Aim for individual enemies. Chaining requires Stealth.", "stages": where, "optional": True})
    return {"mapping": mapping, "bossing": bossing}, upkeep


def _typical_weapon(conn: sqlite3.Connection, base: str, level: int) -> str:
    """An ordinary rare weapon, so that attacks are not compared bare-handed with spells, whose damage comes with the gem."""
    if _class_of(conn, base) == "Sceptre":
        return gearing._plain(conn, "Weapon 1", base, level)  # its Spirit is what counts; every minion is compared with the same one
    wanted = ("#% increased spell damage", "#% increased cast speed") if "Wand" in _class_of(conn, base) else (
        "#% increased physical damage", "adds # to # physical damage", "adds # to # fire damage", "#% increased attack speed")  # fmt: skip
    plan = upgrades.realistic_item({"base_name": base, "lines": [], "weights": []}, level, set(), wanted, tiers_below=3)
    return "\n".join([gearing._plain(conn, "Weapon 1", base, level), *[line["text"] for line in (plan or {"lines": []})["lines"]]])


def _class_of(conn: sqlite3.Connection, base: str) -> str:
    row = conn.execute("SELECT item_class FROM bases WHERE name = ? LIMIT 1", (base,)).fetchone()
    return str(row["item_class"]) if row else ""


def rank_main_skills(
    client: PoB2Client, conn: sqlite3.Connection, class_name: str, level: int, ascendancy: str | None = None, weapon_type: str | None = None, top: int = 12,
    kind: str | None = None, playstyle: str = "", *, main_skill: str = "", player_limits: dict[str, Any] | None = None, payload: str | None = None,
) -> dict[str, Any]:
    """Every skill a character of this level can use, measured alone with a plain weapon of its level.

    `weapon_type` takes the player's words too ('big hammer', 'daggers', 'two handed mace'). `playstyle` is 'clear', 'boss',
    'balanced' or '': 'clear' puts skills that hit packs first, each group still in measured order; the others keep the measured order.
    Each request also gets `shortlist`, the strongest usable skill of each weapon or mechanical family.
    A shield in `weapon_type` ('shield', 'mace and shield') measures shield skills with a rare shield in the off hand; a shield alone
    ranks only skills that hit with the shield.
    `main_skill` measures that one skill. It can be granted, a totem or trigger (`payload` is the skill socketed in it) or a spectre or
    companion (`payload` is the monster); what is left out is chosen by measurement."""
    limits = normalize_limits(player_limits)
    asked = _read_skill(conn, main_skill, level, payload, class_name, ascendancy, bool(limits.get("no_uniques"))) if main_skill.strip() else None
    locked = asked["name"] if asked else ""
    for named in filter(None, (locked, asked and asked["kind"] in ("carrier", "state") and asked.get("payload"))):
        if reason := excluded_skill(named, limits, conn):
            raise ValueError(reason)
    unarmed = draft_preferences.asks_unarmed(weapon_type)
    if unarmed:
        weapon_type = None
        if asked:
            skill_sources.bare_hands(asked)
    if asked and (not skill_sources.is_plain(asked) or asked.get("fed_by") or asked["kind"] != "direct"):
        style = draft_preferences.resolve_playstyle(playstyle)
        row = skill_sources.rank_alone(client, conn, class_name, level, asked, ascendancy, weapon_type, limits)
        weapon = row["weapon"]
        row["weapon"] = _WEAPON_LABELS.get(weapon, weapon)
        if draft_preferences.clears_packs(row):
            row["clears_packs"] = True
        found = row["damage"] > 0
        return {
            "level": level, **({"skill_name_resolved": _name_resolved(asked)} if asked.get("read_as") else {}), **({"weapon_type": weapon} if weapon_type or unarmed else {}), **({"playstyle": style} if style else {}),
            "skills": [row] if found else [], "shortlist": [row["skill"]] if found else [], "special": True,
            "not_measurable": [] if found else [f"{row['skill']}: PoB2 measures no damage for it. draft_stage still builds it and says what is missing."],
            "how_to_read": "Damage of this skill alone against one target, with what it needs in place, an ordinary rare weapon of this level and no supports or passives. "
                           "Compare it with other rows of the same level, and draft it with draft_with.",
        }
    shield_asked = draft_preferences.asks_for_shield(weapon_type)
    shield_only = shield_asked and not draft_preferences.shield_main_hand(weapon_type)
    if shield_asked:
        weapon_type = draft_preferences.shield_main_hand(weapon_type)
    style = draft_preferences.resolve_playstyle(playstyle)
    if weapon_type and weapon_type.strip().lower().rstrip("s") in _KINDS and not kind:
        kind, weapon_type = weapon_type, None  # traps and totems are a kind of skill, not a weapon
    only = kind.strip().lower().rstrip("s") if kind else None
    if only and only not in _KINDS:
        raise ValueError(f"kind is one of: {', '.join(sorted(_KINDS))}.")
    wanted = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None
    build_id = client.call("create_build", class_name=class_name, ascendancy=ascendancy, level=level, name="Skill comparison", build_id=None, config=profiles.campaign_state(level)[1])["build_id"]
    rows: list[dict[str, Any]] = []
    unmeasured: list[str] = []
    try:
        bases: dict[str, str] = {}
        usual_weapons = [db.weapon_class(w) for w in _USUAL_WEAPONS.get(class_name.strip().title(), ())]
        for kind in gearing.WEAPON_KINDS:
            row = conn.execute(
                "SELECT name FROM bases WHERE item_class = ? AND req_level <= ? "
                "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC LIMIT 1", (kind, max(level, 1)),
            ).fetchone()
            if row:
                bases[kind] = _typical_weapon(conn, row["name"], level)
        wand = conn.execute("SELECT name FROM bases WHERE item_class = 'Wand' AND req_level <= ? AND name NOT LIKE 'Runeforged %' ORDER BY req_level DESC LIMIT 1", (max(level, 1),)).fetchone()
        if wand:
            bases["Wand"] = _typical_weapon(conn, wand["name"], level)
        # Summoners hold a sceptre: its Spirit decides how many minions stay up.
        sceptre = conn.execute("SELECT name FROM bases WHERE item_class = 'Sceptre' AND req_level <= ? AND req_str = 0 ORDER BY req_level DESC LIMIT 1", (max(level, 1),)).fetchone()
        if sceptre:
            bases["Sceptre"] = _typical_weapon(conn, sceptre["name"], level)
        if unarmed:
            bases = {}  # Hollow Palm Technique lets bare hands use Quarterstaff skills
            skill_sources.take_hollow_palm(client, conn, build_id, level)
        usual = set(gearing._CLASS_ATTRIBUTES.get(class_name.strip().title(), ("str", "dex", "int")))
        shield_raw = _typical_shield(conn, level)
        wearing_shield = False
        gems = conn.execute(
            "SELECT name, weapon_types, gem_type, tags_json, description, stats_text FROM gems WHERE (gem_type IN ('Attack', 'Spell', 'Blocking') AND spirit_cost = 0 OR gem_type IN ('Minion', 'Warcry') "
            "OR gem_type = 'Totem' AND tags_json NOT LIKE '%\"meta\"%') AND availability = 'craftable' AND unique_triggered = 0 ORDER BY name"  # draft_stage takes only gems a player can cut
        ).fetchall()
        index: int | None = None
        for gem in gems:
            if (locked and gem["name"] != locked) or excluded_skill(gem["name"], limits, conn):
                continue
            shield = draft_preferences.needs_shield(gem)
            if (shield_only and not shield) or (shield and not shield_raw):
                continue
            named = _weapons_of(gem["weapon_types"], gem["tags_json"], gem["gem_type"])
            if unarmed and not {"Staff", "Quarterstaff"} & set(named):
                continue
            kinds = [w for w in named if w in bases]
            if gem["gem_type"] == "Minion" and not kinds and "Sceptre" in bases:
                kinds = ["Sceptre"]  # minions are measured with a sceptre, so a Sceptre filter keeps them
            if (gem["gem_type"] == "Attack" or shield) and not named:
                # An attack that names no weapon still uses the weapon's damage, so every weapon kind is tried.
                # A shield skill leaves one hand for the weapon.
                usable = [k for k in bases if k not in _SPECIAL_WEAPONS and (not shield or k in draft_preferences.SHIELD_MAIN_HANDS)]
                kinds = [k for k in usual_weapons if k in usable] or usable
                if wanted in usable and wanted not in kinds:
                    kinds.append(wanted)
            if (locked or wanted in ("Wand", "Sceptre")) and wanted in bases and gem["gem_type"] == "Spell" and not named:
                kinds = [wanted]
            if progression_validation.best_gem_level(gem["name"], level) is None or (named and not kinds and not unarmed) or (wanted and wanted not in kinds):
                continue
            tags = json.loads(gem["tags_json"])
            if only and only not in tags and only != str(gem["gem_type"]).lower():
                continue
            # A warcry is pressed now and then to empower the main skill; it is not one itself. A minion with a warcry command is still a minion.
            if (gem["gem_type"] == "Warcry" or "warcry" in tags and gem["gem_type"] != "Minion") and only != "warcry":
                continue
            if not locked and not wanted and not unarmed and not only and not {a for a, word in _ATTRIBUTE_TAGS.items() if word in tags} <= usual:
                continue  # its attribute requirement would cost this class far too much
            shield = shield or shield_asked
            if shield != wearing_shield:
                # Shield skills hit with the shield; every other skill is measured with the off hand empty, as before.
                if shield:
                    client.call("equip_item", build_id=build_id, slot_name="Weapon 2", raw_text=shield_raw)
                else:
                    client.call("unequip_slot", build_id=build_id, slot_name="Weapon 2")
                wearing_shield = shield
            stats = _set_skill(client, build_id, index, [gem["name"]], level)
            index = index or stats.get("group_index") or 1
            minion = gem["gem_type"] == "Minion"
            options = ([k for k in ("Sceptre",) if k in bases] if minion else [wanted] if wanted else kinds or [k for k in ("Wand",) if k in bases])
            if options:
                res = client.call(
                    "measure_changes", build_id=build_id,
                    changes=[{"slot": "Weapon 1", "raw": bases[k]} for k in options],
                )["results"]
                # Within a tenth of the best, a weapon the class usually holds wins: a crossbow barely ahead should not move a Warrior's slam to another weapon.
                peak = max(r["dps"] for r in res)
                best = max(range(len(options)), key=lambda i: (res[i]["dps"] >= 0.9 * peak and options[i] in usual_weapons, res[i]["dps"]))
                dps, weapon, hits = res[best]["dps"], options[best], res[best]["hits_per_use"]
                # The comparison build has no passives yet. The class's own attributes come from its tree, so only the others count.
                # A few dozen points of another attribute come from tree travel and gear by mid levels (a Huntress's spear needs Strength).
                allow = max(0, level - 20)
                short = {k: v for k, v in (res[best].get("unmet") or {}).items() if k.lower() not in usual and v > allow}
            else:
                dps, weapon = float(stats["offense"].get("combined_dps") or 0), "Unarmed" if unarmed else "any"
                short = {}
                hits = float(stats["offense"].get("hit_speed") or 0) / (float(stats["offense"].get("speed") or 0) or 1)
            if dps <= 0:
                unmeasured.append(gem["name"])
                continue
            held = stats["offense"].get("charged_in_stages") or "channelling" in tags
            if minion:
                hits = 0.0
                spirit = float(res[best]["spirit"]) if options else float(stats["defense"].get("spirit_unreserved") or 0)
                if spirit < 0:
                    short = {**short, "spirit": round(-spirit)}
            rows.append({"skill": gem["name"], "usable_from_level": progression_validation.usable_from_level(gem["name"]) or 1, "damage": round(dps, 1), "weapon": weapon, "tags": [t for t in tags if t in _STYLE_TAGS], "what_it_does": _clip(str(gem["description"]), 240),
                         **({"needs_setup": True} if _NEEDS_SETUP_RE.search(str(gem["description"])) or {"payoff", "combo"} & set(tags) else {}),
                         **({"held_down": True} if held else {}), **({"every_hit_counted": True} if hits > 1.5 else {}), **({"attributes_missing": short} if short else {}),
                         **({"minions": True} if minion else {}), **({"needs_resource": need} if (need := _needs_resource(str(gem["stats_text"] or ""))) else {}),
                         **({"off_hand": "Shield"} if shield else {})})
            if gate := draft_preferences.setup_requirement(gem["description"]):
                rows[-1].update(needs_setup=True, setup_requirement=gate)
    finally:
        client.call("delete_session", build_id=build_id)
    rows.sort(key=lambda r: (bool(r.get("attributes_missing")), bool(r.get("needs_resource")), -r["damage"]))  # what the character cannot use yet comes last
    special: list[dict[str, Any]] = []
    if not locked and not wanted and not shield_asked:
        # Skills the ascendancy grants, and for a totem or minion request the ones that need a socketed skill or a monster.
        names = skill_sources.weaponless(conn) if unarmed else skill_sources.granted_by(conn, ascendancy) if ascendancy and level >= _ASCENDANCY_FROM_LEVEL else []
        if only == "minion":
            names += list(_BOUND_MINIONS)
        elif only == "totem":
            names += [r["name"] for r in conn.execute("SELECT DISTINCT name FROM gems WHERE gem_type = 'Totem' AND availability = 'craftable' AND tags_json LIKE '%\"meta\"%' ORDER BY name")]
        for name in dict.fromkeys(names):
            if excluded_skill(name, limits, conn):
                continue
            try:
                row = skill_sources.rank_alone(client, conn, class_name, level, _read_skill(conn, name, level, None, class_name, ascendancy, bool(limits.get("no_uniques"))), ascendancy, None, limits)
            except (RuntimeError, ValueError, KeyError, StopIteration, TimeoutError):
                if not unarmed:  # most characters cannot have a concoction, so that is no news
                    unmeasured.append(name)
                continue
            if row["damage"] > 0:
                special.append({**row, "weapon": _WEAPON_LABELS.get(row["weapon"], row["weapon"])})
            else:
                unmeasured.append(name)
        special.sort(key=lambda r: -r["damage"])
        if unarmed:
            rows, special = sorted([*rows, *special], key=lambda r: (bool(r.get("attributes_missing")), bool(r.get("needs_resource")), -r["damage"])), []
    others: list[dict[str, Any]] = []
    if not locked and not wanted and not unarmed and not only and usual_weapons:
        # Minions and skills that need no weapon suit every class.
        others = [r for r in rows if r["weapon"] not in usual_weapons and r["weapon"] != "any" and not r.get("minions")]
        rows = [r for r in rows if r["weapon"] in usual_weapons or r["weapon"] == "any" or r.get("minions")]
    for r in (*rows, *others):
        r["weapon"] = _WEAPON_LABELS.get(r["weapon"], r["weapon"])
    for r in (*rows, *others):
        if r.get("skill") == "Cobra Lash":
            r["clear_requirement"] = "Throw from Stealth to chain. Necrotic Poison separately needs a Poison already on the target."
        if draft_preferences.clears_packs(r):
            r["clears_packs"] = True
    rows = draft_preferences.order_for_playstyle(rows, style)
    unusual = wanted and usual_weapons and wanted not in usual_weapons and wanted not in ("Wand", "Sceptre")
    return {
        "level": level,
        **({"skill_name_resolved": _name_resolved(asked)} if asked and asked.get("read_as") else {}),
        **({"weapon_type": "Unarmed"} if unarmed else {"weapon_type": wanted} if wanted else {}),
        **({"off_hand": "Shield"} if shield_asked else {}),
        **({"playstyle": style} if style else {}),
        "skills": rows[: max(1, min(int(top), 40))],
        "shortlist": draft_preferences.diverse_shortlist(rows, playstyle=style, single_weapon=bool(wanted)),
        **({"weapon_note": (
            f"A {class_name.strip().title()} usually holds {' or '.join(_USUAL_WEAPONS.get(class_name.strip().title(), ()))}: a {wanted} works, but its passives lie "
            "farther from the class start, so the real build is weaker than this list suggests.")} if unusual else {}),
        **({"with_weapons_unusual_for_the_class": others[:6]} if others else {}),
        **({"ascendancies_to_choose_from": _ascendancies(conn, class_name)} if level >= _ASCENDANCY_FROM_LEVEL and not ascendancy else {}),
        "not_measurable": unmeasured,
        **({"other_main_skills": special} if special else {}),
        "not_ranked": skill_sources.also_possible(conn, level),
        "how_to_read": (
            "Damage of the skill alone against one target, with an ordinary rare weapon of this level and no supports, so only the order means something. Skills that hit an area "
            "(`area`, `chaining`, `projectile`) clear packs better than the number says. `needs_setup`: a corpse, a frozen enemy or a built-up Combo has to be there first, so it is weaker in practice and not a first choice for a new player. "
            "`attributes_missing`: the character lacks these attributes (or `spirit`) for the gem and weapon at this level, so it comes after the others: "
            "a minion that needs more Spirit than the character has switches off. `minions`: the number is the minions' damage before any minion passive or support, "
            "and minions grow much more from those than skills do, so a summoner is a fine choice when the player wants one. `held_down`: PoB2 counts quick presses, so its number is too high. `needs_resource`: the skill can only be used once another skill has built this up (Glory, Frenzy Charges), but PoB2 counts it used back to back, so it is a finisher for another main skill, never the main skill itself: these come after the others. `totem` in tags: a totem or ballista does the attacking once placed, and the number is what the totems deal. `every_hit_counted`: PoB2 assumes that everything it drops or throws hits the same enemy, so its number is a best case. `usable_from_level` is when the player can get it: before that another skill has to do the work. "
            "No passives are taken, so every class that can use the weapon gets nearly the same list: run draft_stage once per class or ascendancy to compare those. "
            "`clears_packs`: the skill hits an area, chains or fires projectiles (or is minions), so it reaches more than one enemy; `playstyle='clear'` puts these first, "
            "but the damage number is still against one target, so the order inside each group stays measured. `shortlist`: one strong usable skill per weapon or "
            "mechanical family within your preferences. "
            "`off_hand: Shield`: the skill hits with the shield, so it was measured with a rare armour shield in the off hand and `weapon` is the main hand "
            "next to it; draft_stage gives it a shield too. "
            "Use discover_builds to compare setups before draft_stage. A lower bare hit can still enable a better interaction."
        ),
        **({"ascendancy_note": (
            f"{ascendancy} is set, but none of its passives are taken here, so this list is the same for every ascendancy of the "
            "class. To choose between ascendancies for a skill, run draft_stage once with each and compare the grades and damage."
        )} if ascendancy else {}),
    }


def tree_notes(tree: dict[str, Any]) -> dict[str, Any]:
    """What the automatic passive spending left alone and why, so a guide never claims a full tree it does not have.
    `tree` is what gearing.spend_passive_points returned."""
    out = {key: tree[key] for key in ("points_not_spent", "ascendancy_passives_skipped", "ascendancy_points_not_spent") if tree.get(key)}
    # Some ascendancy points spent, some not, for another reason than dead passives (nothing in reach, no gain measured).
    if tree.get("ascendancy_points_left") and "ascendancy_points_not_spent" not in out and not tree.get("ascendancy"):
        out["ascendancy_points_not_spent"] = (
            f"{tree['ascendancy_points_left']} ascendancy point(s) are still free: the automatic spending found no ascendancy "
            "passive worth them in reach. Pick them by hand (search_passives, modify_passives) before publishing this stage."
        )
    return out


def price_check(limits: dict[str, Any]) -> str | None:
    """The reminder a stage with a total budget gets: its gear targets carry no prices. Exalted and divine totals are
    separate budgets, so either one asks for it."""
    if any(limits.get(key) is not None for key in ("total_exalted", "total_divines")):
        return "Unpriced gear targets. List all purchases and quantities before claiming this fits the total budget."
    return None


def ascendancy_order(conn: sqlite3.Connection, stats: dict[str, Any], known: list[str]) -> list[str]:
    """Every ascendancy notable the build has allocated, in the order they were taken where that is known.

    The remembered order only covers stages drafted in this session from the same build id. A stage continued from a copy,
    an import or a repaired build has notables nobody remembered, and one swapped out on the way is no longer allocated:
    the build itself is the record of what is taken. Unremembered ones were taken before this stage, so they come first.

    The order always follows the tree: a notable reached through another one (Perfect Crime behind Stolen Sight) comes after
    it, and one that another notable has to unlock (Sacred Unity behind Vivid Stampede, Wild Protector and Primal Bounty)
    comes after those, whatever the node ids or the memory say. The remembered order is kept wherever the tree allows it.

    Names are the ones this character sees: an alternate ascendancy (Abyssal Lich) shares its base's nodes under other names."""
    char = stats.get("character") or {}
    ids = [int(n) for n in char.get("allocated_node_ids") or []]
    if not ids:
        return list(dict.fromkeys(known))
    graph = db._load_passive_graph(conn)
    asc = str(char.get("ascendancy_name") or "")
    try:
        keys = db._class_variant_keys(conn, str(char.get("class_name") or "") or None, asc if asc and asc != "None" else None)
    except ValueError:
        keys = ()

    def shown(n: int) -> str:
        own = db._class_variant(graph[n].get("variants"), keys)
        return str((own[1].get("name") if own else None) or graph[n]["name"])

    notables = [n for n in dict.fromkeys(ids) if (g := graph.get(n)) and g["ascendancy"] and g["node_type"] == "Notable"]
    names = {n: shown(n) for n in notables}
    rank = {name: i for i, name in enumerate(n for n in dict.fromkeys(known) if n in names.values())}

    def key(n: int, steps: int = 0) -> tuple[bool, int, int, int]:
        # Unremembered first (taken before this stage), then the remembered order, then the nearest.
        return (names[n] in rank, rank.get(names[n], 0), steps, n)

    order = _tree_order(graph, notables, set(ids), key, strict=True)
    if len(order) < len(notables):  # the build lists no path nodes for some notable: walk the tree's own small passives
        order = _tree_order(graph, notables, set(ids), key, strict=False)
    for n in sorted((n for n in notables if n not in order), key=key):
        # A notable the tree gives no way to: still after whatever has to unlock it.
        needs = [order.index(r) for r in _unlocks(graph, n) if r in order]
        order.insert(max(needs) + 1 if needs else len(order), n)
    return list(dict.fromkeys(names[n] for n in order))


def _unlocks(graph: dict[int, dict[str, Any]], node: int) -> list[int]:
    return [int(r) for r in graph[node].get("unlock_requires") or [] if isinstance(r, (int, float))]


def _tree_order(graph: dict[int, dict[str, Any]], notables: list[int], allocated: set[int], key: Any, strict: bool) -> list[int]:
    """Ascendancy notables in an order they can be taken: grow from the ascendancy's start, each time taking the notable
    `key` prefers among those reachable through allocated small passives (any small passive when not `strict`). A path
    never runs through a notable that is not taken yet: that one has to be taken first. A notable another one has to unlock
    first waits until that one is taken, when the build has it; one the build lacks cannot be ordered and is not waited for."""
    ascs = {graph[n]["ascendancy"] for n in notables}
    region = {i for i, g in graph.items() if g["node_type"] == "AscendClassStart" and g["ascendancy"] in ascs}
    left, out = set(notables), []
    wanted = set(notables)
    while left:
        parent: dict[int, int | None] = {r: None for r in region}
        queue, found = list(region), {}
        while queue:
            nxt = []
            for cur in queue:
                for nb in graph[cur]["neighbors"]:
                    nb = int(nb)
                    g = graph.get(nb)
                    if nb in parent or not g or g["ascendancy"] != graph[cur]["ascendancy"]:
                        continue
                    if nb in left:
                        parent[nb] = cur
                        found[nb] = None
                    elif g["node_type"] == "Normal" and (nb in allocated or not strict):
                        parent[nb] = cur
                        nxt.append(nb)
            queue = nxt
        found = {n: None for n in found if not any(r in wanted and r not in out for r in _unlocks(graph, n))}
        if not found:
            break
        paths = {}
        for n in found:
            path, cur = [], n
            while cur is not None and cur not in region:
                path.append(cur)
                cur = parent[cur]
            paths[n] = path
        pick = min(paths, key=lambda n: key(n, len(paths[n])))
        out.append(pick)
        region |= set(paths[pick])
        left.discard(pick)
    return out


def _ascendancies(conn: sqlite3.Connection, class_name: str) -> list[str]:
    row = conn.execute("SELECT ascendancies_json FROM classes WHERE LOWER(name) = ?", (class_name.strip().lower(),)).fetchone()
    return [a["name"] for a in json.loads(row["ascendancies_json"])] if row else []


def _starter(
    client: PoB2Client, conn: sqlite3.Connection, class_name: str, weapon_kinds: list[str], before: int, held: str | None = None,
) -> tuple[str, str] | None:
    """The skill (and its weapon type) to use from level 1 until the main skill can be had, with the same weapon if possible.

    `held` is the weapon class the main skill was given: a dagger build starts with a dagger skill, not with the class's best bow skill."""
    def starters(weapon_type: str | None) -> list[dict[str, Any]]:
        ranked = rank_main_skills(client, conn, class_name, max(before - 1, 2), weapon_type=weapon_type, top=40)
        rows = [*ranked["skills"], *ranked.get("with_weapons_unusual_for_the_class", [])]
        return [r for r in rows if r["usable_from_level"] <= 1 and not r.get("needs_setup") and not r.get("held_down") and not r.get("needs_resource") and not r.get("off_hand")]

    prefer = [held] if held and held in weapon_kinds else weapon_kinds
    labels = {_WEAPON_LABELS.get(k, k) for k in prefer or ["Wand"]}
    rows = starters(None)
    found = next((r for r in rows if r["weapon"] in labels), None)
    if found is None and prefer and prefer[0] in gearing.WEAPON_KINDS:
        # The class's own list may not reach the weapon: ask for it by name before giving the player another weapon to start with.
        found = next((r for r in starters(prefer[0]) if r["weapon"] in labels), None)
    if not held:
        found = found or next(iter(rows), None)
    return (found["skill"], found["weapon"]) if found else None


def ranked_weapon_class(label: str) -> str:
    """Convert display labels on measured results back to the corresponding draft input."""
    return {v: k for k, v in _WEAPON_LABELS.items()}.get(label, label)


def _weapon_for(conn: sqlite3.Connection, label: str, level: int) -> list[str]:
    """A plain base of the weapon type a leveling skill needs, from rank_main_skills' label."""
    kind = ranked_weapon_class(label)
    if kind == "any":
        return []
    row = conn.execute(
        "SELECT name FROM bases WHERE item_class = ? AND req_level <= ? "
        "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name LIMIT 1", (kind, max(level, 1)),
    ).fetchone()
    return [row["name"]] if row else []


def _base_at(conn: sqlite3.Connection, weapon: str, level: int) -> list[str]:
    """The best base of the same kind as this weapon that a character of this level can hold."""
    row = conn.execute(
        "SELECT name FROM bases WHERE (item_class, sub_type) = (SELECT item_class, sub_type FROM bases WHERE name = ? LIMIT 1) AND req_level <= ? "
        "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name LIMIT 1", (weapon, max(level, 1)),
    ).fetchone()
    return [row["name"]] if row else []


def _same_weapons(conn: sqlite3.Connection, before: str, skill: dict[str, Any], level: int) -> bool:
    """Whether the earlier skill also works with the new skill's weapon, so both can be in one exported build."""
    try:
        old = set(_read_skill(conn, before, level)["weapon_types"])
    except ValueError:
        return False
    new = set(skill["weapon_types"])
    return not old or not new or bool(old & new)


def _leveling_steps(
    conn: sqlite3.Connection, skill: str, before: str | None, first: int, last: int, weapon: str | None, taken: list[dict[str, Any]], before_weapon: str | None = None,
    before_base: str | None = None,
) -> list[dict[str, Any]]:
    """One step, or two when the main skill of the stage can only be had halfway through it."""
    need = progression_validation.usable_from_level(skill) or 1
    parts = [(before, first, need - 1), (skill, need, last)] if need > first and before and before != skill else [(skill, max(first, need), last)]
    passives = [t["passive"] for t in taken if not t.get("ascendancy")]
    share = -(-len(passives) // len(parts))
    steps = []
    for i, (name, start, end) in enumerate(parts):
        mine = passives[i * share : (i + 1) * share]
        steps.append(
            {
                "id": f"lv{start}", "level": f"Lv {start}-{end}",
                "headline": f"Use {name} until {skill} is available at level {need}" if name != skill else f"Use {skill}" + (f" instead of {before}" if len(parts) > 1 else ""),
                "uncut_picks": [name] if name != before or first == 1 else [],
                "gem_levels": {name: progression_validation.best_gem_level(name, start) or 1},
                # Until the new skill is usable, the old one keeps the weapon it was used with.
                "gear_bases": (
                    [before_base] if name != skill and before_base else _weapon_for(conn, before_weapon, start) if name != skill and before_weapon
                    else _base_at(conn, weapon, start) if weapon else []
                ),
                "passive_tip": f"Take in this order: {', '.join(mine)}." if mine else "",
                "combat_tip": "<replace: which button, when>",
            }
        )  # fmt: skip
    return steps


def _side_groups(client: PoB2Client, build_id: str, skill: dict[str, Any], level: int) -> list[dict[str, Any]]:
    """The groups a main skill needs next to its own: the form or buff it is used in, or the skill that sets it off."""
    out = []
    if state := skill.get("state"):
        stats = _set_skill(client, build_id, None, [state["skill"]], level, main=False)
        spirit = next((float(g.get("spirit_reserved") or 0) for g in stats["skills"] if g["index"] == stats.get("group_index")), 0.0)
        out.append({"supports": [], "role": "Buff", "skill": state["skill"], "gem_level": None, "spirit": spirit, "damage_pct": state["gain_pct"], "toughness_pct": 0.0,
                    "note": state["why"]})
    if source := skill.get("source"):
        stats = _set_skill(client, build_id, None, source["link"], level, main=False)
        # Not ticked for Full DPS: supports, passives and gear are chosen for the skill the player asked for.
        out.append({"supports": [], "role": "Trigger source", "skill": source["name"], "gem_level": progression_validation.best_gem_level(source["name"], level), "spirit": 0,
                    "note": f"This is the button you press. It sets off {skill['gem']}, and its own damage counts too."})
    return out


def _link_source(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], sides: list[dict[str, Any]], level: int, stage: str, excluded: frozenset[str]) -> None:
    """Supports for the skill that sets the main one off, chosen by its own damage."""
    if not skill.get("source"):
        return
    name = skill["source"]["name"]
    index = _index_of(client, build_id, name)
    side = next(s for s in sides if s["skill"] == name)
    before = _trigger_rate(client, build_id)
    for _ in range(4):
        side["supports"] = _link(client, conn, build_id, skill["source"]["link"], index, level, stage, excluded=excluded)
        _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
        if not before or _trigger_rate(client, build_id):
            side["supports"] = partners.drop_harmful(client, build_id, skill["name"], skill["source"]["link"], side["supports"], level)
            return
        # A support stopped the trigger altogether, such as one that forbids critical hits for Cast on Critical.
        stops = set()
        for name in side["supports"]:
            _set_skill(client, build_id, index, [*skill["source"]["link"], *(s for s in side["supports"] if s != name)], level, main=False)
            if _trigger_rate(client, build_id):
                stops.add(name)
        excluded = frozenset(excluded | (stops or set(side["supports"])))


def _pay_for(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, limits: dict[str, Any], blocked: Any, spirit_limit: float | None) -> list[dict[str, Any]]:
    """An item or keystone that pays for the charges of the main skill, before the tree and gear are chosen around it."""
    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    need = partners.need_of(row) if row and not (skill.get("source") or skill.get("state") or skill["kind"] == "monster") else None
    if not need or need["kind"] != "charges":
        return []
    worn = client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}
    held = {_class_of(conn, str(worn[s].get("base_name"))) for s in ("Weapon 1", "Weapon 2") if worn.get(s)}
    by_skill = any(c["grade"] == 0 for c in partners.candidates(conn, row, need, level, held, blocked))
    return charge_sources.prepare(client, conn, build_id, skill, need, level, limits, by_skill, spirit_limit)


def _trigger_rate(client: PoB2Client, build_id: str) -> float:
    return float(((client.call("get_stats", build_id=build_id)["stats"]["offense"]).get("trigger") or {}).get("triggers_per_s") or 0)


def _save_source_mana(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], sides: list[dict[str, Any]], level: int) -> list[str]:
    """The player pays for the skill that sets the main one off, so its Mana decides how long the rotation lasts."""
    name = skill["source"]["name"]
    index = _index_of(client, build_id, name)
    side = next(s for s in sides if s["skill"] == name)
    _reselect(client, build_id, index)
    notes: list[str] = []
    while len(notes) < 3 and (swapped := _save_mana(client, conn, build_id, index, skill["source"]["link"], side["supports"], level)):
        notes.append(swapped)
    _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
    return notes


def draft_stage(
    client: PoB2Client,
    conn: sqlite3.Connection,
    main_skill: str,
    level: int,
    class_name: str | None = None,
    ascendancy: str | None = None,
    from_build_id: str | None = None,
    price: str = "medium",
    weapon_type: str | None = None,
    stage_type: str | None = None,
    discovery_factors: list[dict[str, Any]] | None = None,
    player_limits: dict[str, Any] | None = None,
    payload: str | None = None,
) -> dict[str, Any]:
    """`payload` is the skill socketed in a totem or trigger, the monster of a spectre or companion, or the skill used with a form."""
    if price not in gearing.PRICES:
        raise ValueError(f"price is one of {', '.join(gearing.PRICES)}.")
    if not 2 <= int(level) <= 100:
        raise ValueError("level is the character level this stage ends at, from 2 to 100.")
    if not (class_name or from_build_id):
        raise ValueError("Give class_name for the first stage, or from_build_id to continue from an earlier one.")
    stage = feel_audit.resolve_stage_type(stage_type, level) if stage_type else gearing.stage_for(level, price)
    from poe2_mcp import discovery_setup

    factors = discovery_setup.validate(conn, discovery_factors or [])
    limits = normalize_limits(player_limits)
    if stage_type is None and "level" in limits and level >= 85 and stage == "early_maps":
        stage = "endgame"
    if limits.get("level", level) != level:
        raise ValueError("Draft the exact level requested in player_limits.level.")
    if limits.get("no_uniques") and any(f["kind"] == "unique" for f in factors):
        raise ValueError("Pinned unique items conflict with player_limits.no_uniques.")
    spirit_limit, buttons = limits.get("spirit"), limits.get("max_buttons")
    was = client.call("get_stats", build_id=from_build_id)["stats"] if from_build_id else {}
    earlier = was.get("character") or {}
    known_ascendancy = ascendancy or (str(earlier.get("ascendancy_name") or "") if earlier.get("ascendancy_name") not in (None, "", "None") else None)
    skill = _read_skill(conn, main_skill, level, payload, class_name or earlier.get("class_name"), known_ascendancy, bool(limits.get("no_uniques")))
    if draft_preferences.asks_unarmed(weapon_type):
        skill_sources.bare_hands(skill)
        weapon_type = None
    resolved = _name_resolved(skill) if skill.get("read_as") else ""
    if not known_ascendancy and (giver := next((s for s in (skill, skill.get("used_with") or {}) if (s.get("grant") or {}).get("ascendancy")), None)):
        ascendancy = giver["grant"]["ascendancy"]
        skill["notes"] = [f"No ascendancy was given: {ascendancy} was chosen, because it grants {giver['name']}."]
    for name in [skill["name"], *([skill["payload"]] if skill.get("payload") else []), *(f["name"] for f in factors if f["kind"] == "support")]:
        if reason := excluded_skill(name, limits, conn):
            raise ValueError(reason)
    excluded = excluded_supports(limits, conn)
    config = {**profiles.campaign_state(level)[1], "enemyIsBoss": _ENEMY.get(stage, "None")}
    new_id = f"{re.sub('[^a-z0-9]+', '-', skill['name'].lower()).strip('-')}-{level}-{uuid.uuid4().hex[:4]}"
    previous = 0
    previous_skill: str | None = None
    previous_base: str | None = None
    kept_gear: list[str] = []
    if from_build_id:
        original = (was.get("character") or {}).get("class_name")
        if class_name and original and class_name.strip().casefold() != original.casefold():
            raise ValueError(f"The earlier stage is a {original}. Start a fresh {class_name} draft or keep the earlier class.")
        previous = int(was["character"].get("level") or 0)
        previous_skill = str(((_main_group(was) or {}).get("gems") or [{}])[0].get("name") or "") or None
        previous_base = str(((was.get("equipment") or {}).get("Weapon 1") or {}).get("base_name") or "") or None
        if previous > level:
            raise ValueError(f"{from_build_id} is level {previous}. Draft the stages from the lowest level to the highest.")
        build_id = client.call("clone_build", source_build_id=from_build_id, new_build_id=new_id)["build_id"]
        kept_gear = [s for s, i in (was.get("equipment") or {}).items() if str(i.get("rarity")).upper() == "UNIQUE"]
        # Every group a player socketed goes, whatever gem comes first in it. What items and passives grant stays as it is.
        for group in sorted(was.get("skills") or [], key=lambda g: -g["index"]):
            if not group.get("granted") and any(g.get("gem_id") for g in group.get("gems") or []):
                client.call("remove_skill_group", build_id=build_id, group_index=group["index"])
        client.call("set_class", build_id=build_id, class_name=None, ascendancy=ascendancy, level=level)
        client.call("set_config", build_id=build_id, config=config)
    else:
        made = client.call("create_build", class_name=class_name, ascendancy=ascendancy, level=level, name=f"{skill['name']} {level}", build_id=new_id, config=config)
        build_id = made["build_id"]
    try:
        skill, granting = skill_sources.prepare(client, conn, build_id, skill, level, weapon_type, limits)
        if (skill.get("state") or {}).get("skill") != "Demon Form":
            # PoB2 keeps the form on for ever, and passives would be chosen for damage nobody asked for and nobody can keep up.
            client.call("set_config", build_id=build_id, config={"inDemonForm": False})
        # A lone granted minion that deals little gets a real build around a skill of the player's own; `asked` is that minion.
        asked = skill
        if lead := partners.lead_for(client, conn, build_id, skill, level, limits):
            skill = _read_skill(conn, lead, level, None, class_name or earlier.get("class_name"), known_ascendancy, bool(limits.get("no_uniques")))
        sides = _side_groups(client, build_id, skill, level)
        if asked is not skill:
            _set_skill(client, build_id, None, asked["link"], level, main=False)
        stats = _set_skill(client, build_id, None, skill["link"], level)
        index = int(stats.get("group_index") or (_main_group(stats) or {}).get("index") or 1)
        _reselect(client, build_id, index)
        # A trigger is only as good as the skill that sets it off, so the weapon has to suit that one.
        wielder = skill if skill.get("copies_weapon") else {**(skill.get("source") if skill.get("source") and not skill.get("minion") else skill), **{k: skill[k] for k in ("weapon_base", "fixed_weapon") if skill.get(k)}}
        if skill.get("source"):
            skill_sources.hold_for_source(client, conn, build_id, skill, weapon_type, level)
            if wielder.get("attack"):
                wielder["rank_weapon_by"] = (wielder["name"], skill["name"])
        weapon = _arm(client, conn, build_id, wielder, weapon_type or skill.get("source_weapon"), level, price, stage)
        if skill.get("source"):
            skill_sources.quiet_plain_attack(client, build_id)
    except Exception:  # whatever went wrong, no half-made build stays behind
        client.call("delete_session", build_id=build_id)
        raise
    milestones = []
    if factors:
        try:
            held = _class_of(conn, weapon) if weapon else ""
            milestones = discovery_setup.seed(client, conn, build_id, factors, level, held)
            if any(f.get("slot") == "Weapon 1" for f in factors):
                weapon = client.call("get_stats", build_id=build_id)["stats"]["equipment"]["Weapon 1"]["base_name"]
        except Exception:
            client.call("delete_session", build_id=build_id)
            raise
    paid = _pay_for(client, conn, build_id, skill, level, limits, lambda name: excluded_skill(name, limits, conn), spirit_limit)
    # Weapons and passives can grant skills of their own, which moves the others to another index.
    supports = _link(client, conn, build_id, skill["link"], _index_of(client, build_id, skill["name"]), level, stage, excluded=excluded)
    _link_source(client, conn, build_id, skill, sides, level, stage, excluded)
    if thrown := partners.throws_flask(conn, skill["gem"]):
        milestones += partners.take_refills(client, conn, build_id)
    tree = gearing.spend_passive_points(client, conn, build_id, stage=stage)
    tree["taken_in_order"][:0] = [*granting, *paid, *milestones]
    worn = [s for s in gearing._SLOTS if s != "Weapon 1"] if skill.get("copies_weapon") else None  # that weapon was chosen for the copy
    gear = gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=worn, replace=True, stage=stage)
    gear["equipped"][:0] = skill.get("weapon_gear") or []
    _keep_supports(client, build_id, skill, supports, level)
    if skill.get("source") and skill_sources.better_source(client, conn, build_id, skill, sides, level, limits):
        _link_source(client, conn, build_id, skill, sides, level, stage, excluded)
    if not skill_sources.is_plain(skill) or skill.get("several"):
        skill_sources.fit_spirit(client, build_id, _index_of(client, build_id, skill["name"]), skill, supports, level, spirit_limit)
    if skill.get("several"):
        skill_sources.more_copies(client, build_id, _index_of(client, build_id, skill["name"]), skill, supports, level, spirit_limit)
    if (skill.get("charge_source") or {}).get("kind") == "keystone":
        charge_sources.stand_all(client, build_id, skill, supports, level, spirit_limit)
    minions = _add_minions(client, conn, build_id, level, _index_of(client, build_id, skill["name"]), stage, spirit_limit, buttons) if skill.get("minion") else []
    pressed = len(stats_buttons(client.call("get_stats", build_id=build_id)["stats"]))
    sides += partners.add(client, conn, build_id, skill, level, stage, lambda name: excluded_skill(name, limits, conn), buttons is None or pressed < buttons, excluded, spirit_limit, limits, price)
    if new := skill.pop("new_weapon", None):  # the partner only works with this one
        weapon = new["base"] if new["slot"] == "Weapon 1" else weapon
        gear["equipped"][:] = [*new["equipped"], *(e for e in gear["equipped"] if e["slot"] != new["slot"])]
        _keep_supports(client, build_id, skill, supports, level)
    if thrown:
        sides += partners.refill_buff(client, conn, build_id, skill, level, lambda name: excluded_skill(name, limits, conn), spirit_limit)
    auras, fitting = _add_auras(client, conn, build_id, level, stage, wielder["weapon_types"], spirit_limit, limits)
    need_button = skill["name"] == "Blade Vortex"
    full = buttons is not None and len(stats_buttons(client.call("get_stats", build_id=build_id)["stats"])) + need_button >= buttons
    curse = None if stage == "campaign_early" or full else _add_curse(client, conn, build_id, level, _index_of(client, build_id, skill["name"]))
    auras = [*sides, *minions, *auras, *([curse] if curse else [])]
    notes: list[str] = []
    index = _index_of(client, build_id, skill["name"])
    # The supports were chosen before the tree and gear. A passive can make the build rely on an ailment a support stops.
    if optimizer._support_conflicts(client, conn, build_id, [skill["name"]], supports):
        supports = _link(client, conn, build_id, skill["link"], index, level, stage, excluded=excluded)
        _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
        index = _index_of(client, build_id, skill["name"])
    if stage in ("early_maps", "endgame", "pinnacle") and not any(f["kind"] == "support" for f in factors):
        supports = _better_link(client, conn, build_id, skill, supports, level, stage, excluded, spirit_limit)
    if swapped := _save_mana(client, conn, build_id, index, skill["link"], supports, level):
        notes.append(swapped)
    if skill.get("source"):
        notes += _save_source_mana(client, conn, build_id, skill, sides, level)
    pinned = [f["name"] for f in factors if f["kind"] == "support"]
    if pinned:
        supports = list(dict.fromkeys([*pinned, *supports]))[:_SUPPORT_SOCKETS[stage]]
        _set_skill(client, build_id, index, [*skill["link"], *supports], level)
    gearing.settle_attributes(client, conn, build_id)
    anoint: dict[str, Any] | None = None
    if level >= 65 and price != "cheap":
        options = upgrades.anoint_upgrades(client, conn, build_id, "balanced", top=1)["upgrades"]
        if options:
            anoint = {k: v for k, v in options[0].items() if not k.startswith("_")}
        if thrown and (client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}).get("Amulet"):
            anoint = partners.anoint_for_flask(client, conn, build_id, (anoint or {}).get("anoint")) or anoint
        if anoint:
            upgrades._apply_anoint(client, build_id, anoint["anoint"])

    safer = None
    if asked is skill and skill.get("attack") and skill_sources.is_plain(skill) and not skill.get("minion") and not kept_gear and not factors and spirit_limit is None and buttons is None:
        safer = safety.defensive_draft(client, conn, build_id, stage, price, skill["name"], supports, gear, auras)
    if safer:
        client.call("delete_session", build_id=build_id)
        build_id, gear, anoint = safer["build_id"], safer["gear"], safer["anoint"]
        supports, auras = safer["supports"], safer["auras"]
        notes = []
        fitting = []  # the original options were checked on different gear

    source = None
    if need_button and (buttons is None or buttons >= 2):
        source = _level_within_attributes(client, build_id, "Ethereal Knives", level)
        if source:
            client.call("set_skill_group", build_id=build_id, group_index=None,
                        gems=[{"name": "Ethereal Knives", "level": source, "stat_set_index": 1}],
                        label="Impale source", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
            _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
            auras.append({"skill": "Ethereal Knives", "role": "Setup", "spirit": 0, "gem_level": source,
                          "note": "Apply Impales before channelling. No Stealth or full stacks assumed."})
    unpaid = _drop_unpaid_buffs(client, build_id, skill["name"], auras, spirit_limit)
    _keep_supports(client, build_id, skill, supports, level)
    if lost := set(supports) - _exported_supports(client, build_id):
        client.call("delete_session", build_id=build_id)
        raise RuntimeError(f"The export lost {', '.join(sorted(lost))} from {skill['name']}, so this draft would not be the build that was measured. Nothing was kept. Report this.")
    lowered = _lower_unusable_gems(client, conn, build_id, skill["name"], auras)
    if skill.get("monster"):
        skill_sources.remeasure_monster(client, build_id, skill)
    if asked is not skill:  # from here on the build is shown as the player asked for it, with the minion as the named skill
        own = next(g["gems"][0]["level"] for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g.get("is_main"))
        lead_link = {"supports": supports, "role": "Partner", "skill": skill["name"], "gem_level": own, "spirit": 0,
                     "damage_pct": 0.0, "toughness_pct": 0.0, "note": f"The skill you use all the time. The passives, gear and buffs were chosen for it, and {asked['name']} fights beside you."}
        asked["partner"] = {"skill": skill["name"], "why": lead_link["note"], "packs": "Use it on every pack.", "boss": "Use it on the boss all the time.", "first": True, "damage": True, "kind": "lead"}
        link = _link(client, conn, build_id, asked["link"], _index_of(client, build_id, asked["name"]), level, stage, extra=True, excluded=excluded)
        skill, supports, auras = asked, link, [lead_link, *auras]
        _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
    audit = client.call("audit_unparsed_mods", build_id=build_id)
    coverage = damage_coverage.summarize(audit)
    stats = client.call("get_stats", build_id=build_id)["stats"]
    if factors:
        try:
            discovery_setup.verify(stats, factors, skill["name"])
        except ValueError:
            client.call("delete_session", build_id=build_id)
            raise
    curses = measure_curses(client, build_id, stats)
    setup = measure_setup(client, build_id, stats, curses, coverage=coverage)
    # The one number: graded, shown, and what get_build_stats tells the player to quote.
    reach = headline.measure(client, build_id, stats)
    charge_sources.settle(skill, reach)
    feel = feel_audit.audit_build_feel(stats, stage_type=stage, conn=conn, reachable=reach)
    boss = headline.boss_damage(stats, reach, feel["dps"])
    unanswered = [m for m in coverage.get("mechanics") or [] if m["needs_answer"]]
    granted = _granted_skills(conn, stats, [skill["name"], skill["gem"], *[a["skill"] for a in auras]])
    first_level = min(level, previous + 1) if previous else 1
    order = ascendancy_order(conn, stats, [*_ASCENDANCY_ORDER.get(from_build_id or "", []), *[t["passive"] for t in tree["taken_in_order"] if t.get("ascendancy")]])
    _ASCENDANCY_ORDER[build_id] = order
    guide_stage = _guide_stage(stats, build_id, stage, _level_range(previous, level, stage), gear, tree["taken_in_order"], unanswered, granted, supports, auras, order, skill)
    if anoint:
        guide_stage["easy_upgrades"].append(f"Anoint the amulet with {anoint['anoint']} ({', '.join(anoint['oils'])}).")
    if safer:
        guide_stage["easy_upgrades"].append(safer["comparison"]["note"])
    if stage.startswith("campaign"):
        need = skill_sources.usable_from(skill["gem"]) or 1
        before = previous_skill if previous else None
        before_weapon: str | None = None
        held = _class_of(conn, weapon) if weapon else None
        kinds = skill["weapon_types"] or ([held] if held and held in gearing.WEAPON_KINDS else [])
        if need > first_level and not previous and (start := _starter(client, conn, str(stats["character"].get("class_name")), kinds, need, held)):
            before, before_weapon = start
        guide_stage["leveling_steps"] = _leveling_steps(
            conn, skill["name"], before, first_level, level, weapon, tree["taken_in_order"], before_weapon, previous_base if previous else None
        )
        if before and before != skill["name"] and need > first_level and _same_weapons(conn, before, skill, level):
            _set_skill(client, build_id, None, [before], level, main=False)  # so that the exported build has it too
            _reselect(client, build_id, _index_of(client, build_id, skill["name"]))
            guide_stage["skills"].append({"label": f"{before} (until level {need - 1})", "gems": [before], "role": "Leveling", "weapon_set": "Both"})
    how_to_play, upkeep = _rotation(conn, guide_stage, bool(skill.get("minion")))
    skill_sources.fix_rotation(conn, how_to_play, skill, stats, [guide_stage["stage_id"]], reach)
    partners.fix_rotation(how_to_play, skill, [guide_stage["stage_id"]], boss)
    partners.fill_the_time(how_to_play, stats, boss, [guide_stage["stage_id"]])
    if source:
        for phase in ("mapping", "bossing"):
            steps = how_to_play[phase]
            steps[:] = [s for s in steps if s.get("skill") != "Ethereal Knives"]
            steps.insert(0, {"skill": "Ethereal Knives", "detail": auras[-1]["note"], "stages": [guide_stage["stage_id"]]})
    if upkeep:
        guide_stage["mechanic_upkeep"] = upkeep
    fixes = upgrades.fix_first(client, conn, build_id, stage_type=stage)
    measured = gearing._shown(gearing._state(client, build_id))
    if boss:
        measured = {**measured, "damage": boss["dps"], "whole_build_damage": boss.get("whole_build", boss)["dps"], "pob2_damage": measured["damage"]}
    out: dict[str, Any] = {
        "build_id": build_id,
        "grade": feel["grade"],
        "damage_budget": feel["dps"],
        "remediation": feel["remediation"],
        "measured": {**measured, "spirit_free": _spirit_left(stats, spirit_limit),
                     "spirit_reserved": stats["defense"].get("spirit_reserved")},
        **({"boss_damage": boss} if boss else {}),
        "not_good_yet": [
            *([f"{boss['skill']} needs {boss['missing']}, and nothing in this draft gives that on a lone boss, so it deals no damage there."] if boss and boss.get("missing") else []),
            *([boss["who_deals_the_damage"]] if boss and boss.get("who_deals_the_damage") else []),
            *([f"{skill['name']} and the buffs need {-spirit:.0f} more Spirit than the character has at level {level}, so the game switches something off. "
               "Spirit comes from quest rewards, a sceptre and some body armours: draft this skill at a later level, or choose another one."]
              if (spirit := float(stats["defense"].get("spirit_unreserved") or 0)) < 0 else []),
            *[g["message"] for g in feel.get("gates") or [] if g.get("status") == "FAIL"],
            *([f"{skill['name']} can only be used once you have built up {resource}, but PoB2 counts it used back to back, so the damage shown is far too high. "
               "Make another skill the main one, one that builds the resource, and use this one as its finisher (record its damage per use as total_damage)."]
              if boss is None and skill["kind"] != "carrier" and (resource := _needs_resource(str((conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill["name"],)).fetchone() or [""])[0] or ""))) else []),
        ],
        "still_to_fix": fixes,
        **skill_sources.report(conn, skill, stats, reach),
        **partners.report(skill),
        "supports": supports,
        "auras": auras,
        "guide_stage": guide_stage,
        "how_to_play": how_to_play,
        "next": (
            "Call review_build with the same limits. Test repairs, check changed links and rerun before drafting the next stage with from_build_id, "
            "and put every `guide_stage` into the `stages` of get_guide_template. Add this stage's `how_to_play` steps to the guide's how_to_play mapping and "
            "bossing lists (each step already names its stage) and make their wording fit the build. Fill in what is marked `<replace:`."
        ),
    }
    if skill.get("setup_requirement"):
        out["setup_requirement"] = skill["setup_requirement"]
    out.update(tree_notes(tree))
    if safer:
        out["defensive_swap"] = safer["comparison"]
    if notes:
        out["changed_for_mana"] = notes
    if lowered:
        out["lowered_for_attributes"] = lowered
    if unpaid:
        out["changed_for_spirit"] = unpaid
    if resolved:
        out["skill_name_resolved"] = resolved
    if limits:
        guide_stage["player_limits"] = out["player_limits"] = limits
        if spirit_limit is not None:
            out["measured"]["spirit_available_on_gear_and_tree"] = stats["defense"].get("spirit")
            out["measured"]["spirit_limit"] = spirit_limit
        if check := price_check(limits):
            out["price_check"] = check
        findings = out["limit_findings"] = check_limits(limits, None, stats, conn=conn)
        out["not_good_yet"].extend(f["message"] for f in findings if f["severity"] == "error")
    if need_button:
        out["not_good_yet"].append("Extraction needs Impales. " + (
            "Measure the full cycle including time to apply them before comparing DPS." if source else
            "Missing an Impale source. Choose another skill or allow a setup button."))
    free = _spirit_left(stats, spirit_limit)
    if free >= 30:
        buffs = _buffs_to_consider(conn, free, fitting, skill["name"], stats["offense"], str(((stats.get("equipment") or {}).get("Weapon 2") or {}).get("base_name") or ""))
        out["spirit_unused"] = {
            "what": f"{free:.0f} Spirit is free. PoB2 measured no gain from a persistent buff the character can use" + (
                ", but it leaves many effects out. Pick one by its text, add it with set_skill_setup and to the stage's `skills`, or tell the player which one."
                if buffs else ", and none that fits says it helps this skill. Tell the player it is free: a defensive buff, a minion or a companion of their choice can use it."),
            "options": buffs,
        }
        guide_stage["easy_upgrades"].append(f"{free:.0f} Spirit is unused" + (f": switch on {buffs[0]['skill']} or another persistent buff." if buffs else ": a persistent buff, minion or companion can use it."))
    if factors:
        out["discovery_factors"] = factors
        out["discovery_factors_note"] = (
            "This build already has these factors. Testing them again on it measures nothing: draft the same stage without "
            "discovery_factors as the baseline and compare, or test only other changes on this build."
        )
    if previous:
        def loadout(snapshot):
            return {g["name"] for group in snapshot.get("skills", []) if not group.get("granted")
                    for g in group.get("gems", []) if g.get("enabled", True)}
        old, new = loadout(was), loadout(stats)
        if old != new:
            out["link_changes"] = {"removed": sorted(old - new), "added": sorted(new - old),
                                   "reason": "Links and Spirit skills were reselected for this level. Recheck earlier mana fixes and explain changes before recommending."}
    if kept_gear:
        out["uniques_kept"] = kept_gear
    if granted:
        out["skills_you_get_for_free"] = granted
    if coverage:
        out["damage_not_counted"] = {"note": damage_coverage.NOTE, **coverage}
    if level >= _ASCENDANCY_FROM_LEVEL and (stats["character"].get("ascendancy_name") or "None") == "None":
        out["ascendancy_missing"] = f"Players choose an ascendancy around level 22. Draft this stage again with `ascendancy`: {' or '.join(_ascendancies(conn, str(stats['character'].get('class_name'))))}."
    if feel["grade"] == "D" and skill["name"] not in CYCLE_SKILLS:
        out["too_weak"] = (
            f"{skill['name']} is too weak for this stage even with supports, passives and gear, and a guide with it will be refused. "
            "Draft the stage again with another main skill (rank_main_skills) and compare. A leveling guide may use one skill early and another later."
        )
    prepare_draft(out, curses, setup)
    skill_sources.add_assumptions(guide_stage, skill, stats)
    headline.rotation_profile(guide_stage, boss)
    if skill["name"] in CYCLE_SKILLS:
        requirement = ("Measure knife hits, extraction timing and blade uptime from zero Impales." if need_button
                       else "Record the incoming hits that enable Duplicity during the measurement.")
        for profile in guide_stage["damage_profiles"].values():
            profile.update(dps=None, method="Unverified. PoB2 does not model the complete cycle.", assumptions=[requirement])
        out["measured"]["snapshot_damage"] = out["measured"].pop("damage", None)
        out["measured"]["damage"] = None
    return out


__all__ = ["draft_stage", "rank_main_skills"]
