"""Measured fallback for attack drafts where avoidance hides a lethal landed hit."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from poe2_mcp import feel_audit, gearing, guide_preflight, optimizer, quest_rewards, upgrades
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.tree_layout import extract_pob_attr_overrides

# Pool, resistances and requirements compete for the same few affixes. A single ES
# base on its own fails the Intelligence check, so try the package on a clone.
_ARMOUR = ("Body Armour", "Helmet", "Gloves", "Boots")
_SLOTS = (*_ARMOUR, "Belt", "Ring 1", "Ring 2", "Amulet")


def hit_limit(stats: dict[str, Any]) -> float:
    defense = stats["defense"]
    return min(float(defense.get(k + "_max_hit") or 0) for k in ("phys", "fire", "cold", "lightning"))


def _comparison_stats(stats: dict[str, Any]) -> dict[str, Any]:
    defense = stats["defense"]
    return {
        "combined_dps": round(stats["offense"]["combined_dps"], 1),
        "mana_spent_per_second": round(upgrades.mana_spend(stats), 2),
        "mana_recovered_per_second": round(upgrades.mana_use(stats)[2], 2),
        **{key: defense.get(key) for key in (
            "life", "energy_shield", "evasion", "phys_max_hit", "fire_max_hit", "cold_max_hit",
            "lightning_max_hit", "chaos_max_hit", "spirit_unreserved",
        )},
    }


def _explain_swap(before: dict[str, Any], after: dict[str, Any]) -> str:
    old, new = before["defense"], after["defense"]
    return (
        f"With full Energy Shield and mana, the physical hit limit changes from {old['phys_max_hit']:,.0f} "
        f"to {new['phys_max_hit']:,.0f}. Evasion changes from {old['evasion']:,.0f} to {new['evasion']:,.0f} "
        f"and PoB2 Combined DPS from {before['offense']['combined_dps']:,.0f} to {after['offense']['combined_dps']:,.0f}. "
        f"The main attack spends {upgrades.mana_spend(after):.1f} mana per second and you recover "
        f"{upgrades.mana_use(after)[2]:.1f}. Equip the jewellery and set your attributes first. "
        "Use 20% quality on all four armour pieces. Patient Barrier slows the start of recharge by 20%. "
        "Back away after a heavy hit and let the shield refill."
    )


def _plan(conn: sqlite3.Connection, stats: dict[str, Any], price: str) -> list[dict[str, Any]]:
    """Build a legal life/ES set from available bases. Keep the original weapons and jewellery bases."""
    level = int(stats["character"]["level"])
    tiers, (prefixes, _) = gearing.PRICES[price]
    equipment = stats["equipment"]
    if any(equipment.get(s, {}).get("rarity") != "RARE" for s in _SLOTS):
        return []
    fire, cold, lightning = (upgrades.RESIST_TEMPLATES[k] for k in ("Fire", "Cold", "Lightning"))
    dex, intelligence = "# to dexterity", "# to intelligence"
    # Four rolls per element plus chaos on both rings. As in equip_realistic_gear,
    # requirements and resistance caps can take a third suffix on medium items.
    suffixes = {
        "Body Armour": [fire, cold], "Helmet": [fire, cold, lightning],
        "Gloves": [cold, lightning, dex], "Boots": [lightning, fire],
        "Belt": [fire, cold, lightning],
        "Amulet": ["# to all attributes", intelligence, gearing._MANA_REGEN],
        "Ring 1": [gearing._CHAOS, intelligence, gearing._MANA_REGEN],
        "Ring 2": [gearing._CHAOS, intelligence, gearing._MANA_REGEN],
    }
    plan = []
    for slot in _SLOTS:
        base = equipment[slot]["base_name"]
        rune = ""
        wanted = [gearing._LIFE]
        if slot in _ARMOUR:
            row = conn.execute(
                "SELECT name FROM bases WHERE item_class=? AND sub_type='Energy Shield' AND req_level<=? "
                "AND name NOT LIKE 'Runeforged %' ORDER BY req_level DESC, name DESC LIMIT 1",
                (slot, level),
            ).fetchone()
            if not row:
                return []
            base = row["name"]
            if slot == "Boots":
                wanted.append(gearing._MOVEMENT)
            wanted.extend(["#% increased energy shield", gearing._ES])
            rune = gearing._RUNE_QUALITY[price] + "Body Rune"
        elif slot == "Belt":
            wanted.extend(["# to maximum mana", "# to armour"])
        elif slot == "Amulet":
            wanted.extend(["#% increased maximum energy shield", gearing._ES])
        elif slot == "Ring 1" and price == "medium":
            wanted.append("# to maximum mana")
        else:
            wanted.extend(["adds # to # fire damage to attacks", "adds # to # lightning damage to attacks"])
        mods = upgrades.realistic_item({"base_name": base}, level, set(), tuple(wanted[:prefixes] + suffixes[slot]),
                                       tiers_below=tiers, useful=gearing.PRICES[price][1])
        if not mods:
            return []
        lines = [line["text"] for line in mods["lines"]]
        raw = gearing._plain(conn, slot, base, level)
        if rune:
            count = gearing._sockets(conn, slot, base)[0]
            sockets = "Sockets: " + " ".join(["S"] * count)
            extras = "\n".join(["Quality: 20", sockets, *[f"Rune: {rune}"] * count])
            raw = raw.replace("Implicits:", extras + "\nImplicits:", 1)
        raw += "\n" + "\n".join(lines)
        if guide_preflight.validate_raw_item(raw)["obtainable"] is not True:
            return []
        plan.append({"slot": slot, "base": base, "mods": lines, "rune": rune, "raw": raw})
    return plan


def _viable(stats: dict[str, Any], stage: str) -> bool:
    """Require a full main-skill mana budget, even without the optimizer's flask allowance."""
    defense = stats["defense"]
    target = feel_audit.STAGE_TARGETS[stage]
    cost, _, recovery, pool = upgrades.mana_use(stats)
    return (
        not quest_rewards.build_warnings(stats) and not gearing._short(stats)
        and not any(g.get("not_applied") or g.get("err") or not g.get("enabled", True)
                    for group in stats.get("skills", []) if group.get("is_main")
                    for g in group.get("gems", []))
        and defense["spirit_unreserved"] >= 0
        and hit_limit(stats) >= target["max_hit_floor"]
        and (defense.get("chaos_max_hit") or 0) >= target["max_hit_floor"]
        and min(defense[k + "_res"] for k in ("fire", "cold", "lightning")) >= target["ele_res_floor"]
        and defense["chaos_res"] >= target["chaos_res_floor"]
        and stats["offense"]["combined_dps"] >= target["dps_floor"]
        and pool >= cost and recovery >= upgrades.mana_spend(stats)
    )


def _add_recovery(client: PoB2Client, work: str, stats: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Use spare Spirit for recovery without assuming flask charges or kills."""
    free = stats["defense"]["spirit_unreserved"]
    used = {g["name"] for group in stats["skills"] for g in group.get("gems", [])}
    if free < 40 or used.intersection({"Time of Need", "Clarity I", "Clarity II"}):
        return stats, []
    clarity = "Clarity II" if free >= 50 else "Clarity I"
    trial = client.call("set_skill_group", build_id=work, group_index=None,
                        gems=[{"name": "Time of Need", "level": 16}, clarity],
                        set_as_main=False, include_in_full_dps=False, main_active_skill=1)["stats"]
    group = next(g for g in trial["skills"] if g["index"] == trial["group_index"])
    remaining = trial["defense"]["spirit_unreserved"]
    if (quest_rewards.build_warnings(trial) or gearing._short(trial) or remaining < 0
            or any(g.get("not_applied") or g.get("err") for g in group["gems"])
            or upgrades.mana_use(trial)[2] <= upgrades.mana_use(stats)[2]):
        client.call("remove_skill_group", build_id=work, group_index=group["index"])
        return stats, []
    return trial, [{
        "skill": "Time of Need", "gem_level": 16, "supports": [clarity], "spirit": free - remaining,
        "note": f"Keep level 16 Time of Need active for periodic healing and cleansing. {clarity} supplies mana regeneration.",
    }]


def _fit_links(client: PoB2Client, conn: sqlite3.Connection, work: str, stats: dict[str, Any],
               stage: str, skill: str, supports: list[str]) -> tuple[list[str], dict[str, Any]] | None:
    if _viable(stats, stage):
        return supports, stats
    main = next((g for g in stats["skills"] if g.get("is_main")), None)
    if not main or not supports or not main.get("gems") or main["gems"][0]["name"] != skill:
        return None
    used = {g["name"].lower() for group in stats["skills"] for g in group.get("gems", [])}
    saver = "Efficiency II"
    if saver not in optimizer._filter_compatible_supports(conn, [skill], {s.lower() for s in supports}, used, True, None):
        return None
    # Removing a high-cost support can beat replacing the one with the smallest DPS gain.
    def apply(links: list[str]) -> dict[str, Any]:
        return client.call("set_skill_group", build_id=work, group_index=main["index"],
                           gems=[{"name": skill, "level": main["gems"][0]["level"]}, *links],
                           set_as_main=True, include_in_full_dps=False, main_active_skill=1)["stats"]

    best, best_dps = None, 0.0
    for i in range(len(supports)):
        links = [*supports[:i], saver, *supports[i + 1:]]
        trial = apply(links)
        if _viable(trial, stage) and trial["offense"]["combined_dps"] > best_dps:
            best, best_dps = links, trial["offense"]["combined_dps"]
    return (best, apply(best)) if best else None


def defensive_draft(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, stage: str, price: str,
    skill: str, supports: list[str], gear: dict[str, Any], auras: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Try a coordinated alternative on a disposable build, never on the player's original."""
    if stage not in ("endgame", "pinnacle") or price not in ("medium", "expensive"):
        return None
    before = client.call("get_stats", build_id=build_id)["stats"]
    target = feel_audit.STAGE_TARGETS[stage]
    if (before["character"]["level"] < 80 or hit_limit(before) >= target["max_hit_floor"]
            or before["offense"]["combined_dps"] < target["dps_floor"]
            or before["defense"]["chaos_inoculation"]):
        return None
    anoint = conn.execute("SELECT id, name, anoint_recipe_json FROM passives WHERE name='Patient Barrier'").fetchone()
    if not anoint or anoint["id"] in before["character"]["allocated_node_ids"] or not anoint["anoint_recipe_json"]:
        return None
    plan = _plan(conn, before, price)
    if not plan:
        return None
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    keep = False
    try:
        lost = {a["skill"] for a in auras if a["skill"] in ("Wind Dancer", "Ghost Dance")}
        for group in sorted(before["skills"], key=lambda g: -g["index"]):
            if not group.get("granted") and group.get("gems") and group["gems"][0]["name"] in lost:
                client.call("remove_skill_group", build_id=work, group_index=group["index"])
        for item in plan:
            client.call("equip_item", build_id=work, slot_name=item["slot"], raw_text=item["raw"])
        # The armour must fit before adding any bonus Intelligence on that armour.
        gearing.settle_attributes(client, conn, work)
        stats = client.call("get_stats", build_id=work)["stats"]
        if gearing._short(stats):
            return None
        if price == "expensive":
            boots = next(item for item in plan if item["slot"] == "Boots")
            roll = next((upgrades._roll_text(m)[0] for m in upgrades._affix_choices(boots["base"], before["character"]["level"], gearing.PRICES[price][0])
                         if m.templates == {"# to intelligence"}), None)
            if roll and guide_preflight.validate_raw_item(boots["raw"] + "\n" + roll)["obtainable"] is True:
                boots["mods"].append(roll)
                client.call("equip_item", build_id=work, slot_name="Boots", raw_text=boots["raw"] + "\n" + roll)
        upgrades._apply_anoint(client, work, anoint["name"])
        stats = client.call("get_stats", build_id=work)["stats"]
        # A previous stage can leave surplus Dexterity choices for a discarded aura.
        # Switch only travel nodes and let PoB recheck every requirement and the DPS.
        if hit_limit(stats) < target["max_hit_floor"]:
            attrs = stats["attributes"]
            spare = max(0, int((attrs["dex"] - attrs["req_dex"]) // 5))
            choices = extract_pob_attr_overrides(client.call("export_build", build_id=work)["pob_code"])
            nodes = [n for n, attr in choices.items() if attr == "D"][:spare]
            if nodes:
                stats = client.call("modify_passives", build_id=work, alloc_ids=[], dealloc_ids=[],
                                    attr_switches={n: "str" for n in nodes}, weapon_set=0, passive_choices={})["stats"]
        stats, recovery = _add_recovery(client, work, stats)
        # A small mana shortfall can rule out an otherwise safe setup even with Efficiency.
        # Spend spare travel attributes on Intelligence, then remeasure all hit and DPS floors.
        if upgrades.mana_use(stats)[2] < upgrades.mana_spend(stats):
            attrs = stats["attributes"]
            spare = max(0, int((attrs["dex"] - attrs["req_dex"]) // 5))
            switches = extract_pob_attr_overrides(client.call("export_build", build_id=work)["pob_code"])
            nodes = [n for n, attr in switches.items() if attr == "D"][:spare]
            for node in nodes:
                stats = client.call("modify_passives", build_id=work, alloc_ids=[], dealloc_ids=[],
                                    attr_switches={node: "int"}, weapon_set=0, passive_choices={})["stats"]
                if upgrades.mana_use(stats)[2] >= upgrades.mana_spend(stats):
                    break
        fit = _fit_links(client, conn, work, stats, stage, skill, supports)
        if not fit:
            return None
        links, after = fit
        if not _viable(after, stage) or after["offense"]["main_skill_name"] != before["offense"]["main_skill_name"]:
            return None
        equipment = [{k: v for k, v in item.items() if k != "raw"} for item in plan]
        equipment.extend(item for item in gear["equipped"] if item["slot"] not in _SLOTS)
        result = {
            "build_id": work, "gear": {"equipped": equipment}, "supports": links,
            "auras": [a for a in auras if a["skill"] not in lost] + recovery,
            "anoint": {"anoint": anoint["name"], "oils": json.loads(anoint["anoint_recipe_json"])},
            "comparison": {
                "before": _comparison_stats(before), "after": _comparison_stats(after),
                "removed_auras": sorted(lost),
                "replaced_supports": [s for s in supports if s not in links],
                "note": _explain_swap(before, after),
            },
        }
        keep = True
        return result
    finally:
        if not keep:
            client.call("delete_session", build_id=work)
