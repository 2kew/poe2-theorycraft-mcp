"""Estimate the Impale combo that PoB2 does not calculate: stack Impales with one skill, rip them out with another.

Rules are the game's keyword definitions. An Impale stores 30% of the Impaling hit's pre-mitigation Physical damage.
An extracting hit adds that to its own pre-mitigation damage, unscaled, so it also feeds Poison. Each hit extracts one
Impale plus any extra, strongest first. A Spectral Impale adds Chaos damage and explodes for 60% of the stored damage.
"""

from __future__ import annotations

import itertools
import math
import re
from typing import Any

from poe2_mcp import damage_coverage
from poe2_mcp.pob_client import PoB2Client

STORED_SHARE = 0.3
SPECTRAL_EXPLOSION = 0.6
BASE_MAX_IMPALES = 20
POISON_SHARE = 0.2
_GEM_FIELDS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")
_WEAPON_SLOTS = {1: ("Weapon 1", "Weapon 2"), 2: ("Weapon 1 Swap", "Weapon 2 Swap")}

_INC_RE = re.compile(r"(\d+(?:\.\d+)?)% increased Impale Magnitude")
_MORE_RE = re.compile(r"(\d+(?:\.\d+)?)% (more|less) Impale Magnitude")
_MAX_RE = re.compile(r"You can apply \+(\d+) Maximum Impales? on targets")
_SURPASSING_RE = re.compile(r"(\d+(?:\.\d+)?)% Surpassing chance to extract an additional Impale")
_CANNOT_EXTRACT_RE = re.compile(r"\b(?:cannot|can't|unable to)\b.*\bextract\b.*\bimpale", re.IGNORECASE)
_INFLICTS_RE = re.compile(r"(?<!cannot )(?<!extract )(?<!additional )\bImpales? (?:targets|enemies|on Hit)\b|(?<!cannot )\binflicts? (?:an )?Impale", re.IGNORECASE)
_EXTRA_RE = re.compile(r"(?:Extracts?|extract) (?:up to )?(an|\d+) additional Impales? on Hit")


def _group(stats: dict[str, Any], index: int) -> dict[str, Any]:
    for group in stats.get("skills") or []:
        if group.get("index") == index:
            return group
    raise ValueError(f"There is no skill group {index}. Use a group `index` from get_build_stats.")


def _measure(client: PoB2Client, build_id: str, group: dict[str, Any], weapon_set: int, stat_set: int | None) -> dict[str, Any]:
    gems = [{k: gem[k] for k in _GEM_FIELDS if gem.get(k) is not None} for gem in group["gems"]]
    if stat_set is not None:
        gems[0]["stat_set_index"] = stat_set
    changed = client.call(
        "set_skill_group", build_id=build_id, group_index=group["index"], gems=gems, label=group.get("label") or "",
        set_as_main=True, include_in_full_dps=False, main_active_skill=group.get("main_active_skill") or 1, weapon_set=weapon_set,
    )  # fmt: skip
    warnings = (changed.get("stats") or {}).get("warnings") or []
    return {**client.call("skill_hits", build_id=build_id), "unmet": [f"{group['gems'][0]['name']}: {w}" for w in warnings if "Unmet " in w]}


def _switch_off(client: PoB2Client, build_id: str, group: dict[str, Any]) -> None:
    gems = [{k: gem[k] for k in _GEM_FIELDS if gem.get(k) is not None} for gem in group["gems"]]
    gems[0]["enabled"] = False
    client.call(
        "set_skill_group", build_id=build_id, group_index=group["index"], gems=gems, label=group.get("label") or "",
        set_as_main=False, include_in_full_dps=False, main_active_skill=group.get("main_active_skill") or 1,
    )  # fmt: skip


_UNCOUNTED_SKILLS = {
    "Eclipse": "while it lasts every Attack counts as used from Stealth, so the extracting skill can Ambush each time. That is extra damage.",
}

# Items a passive grants that PoB2 has no item for, with the lines the game shows on them.
GRANTED_ITEM_LINES: dict[str, tuple[str, ...]] = {
    "Grants Item: Maligaro's Perfection": ("Extract an additional Impale on Hit",),
}


def _active_lines(audit: dict[str, Any], weapon_set: int) -> list[tuple[str, str]]:
    """(slot or '', line) for the passives and items that work while this weapon set is out."""
    other = _WEAPON_SLOTS[2 if weapon_set == 1 else 1]
    lines = [("", p["line"]) for p in audit["passives"] if int(p.get("weapon_set") or 0) in (0, weapon_set)]
    lines += [("", given) for _, line in lines for given in GRANTED_ITEM_LINES.get(line, ())]
    # The same dagger can sit in both weapon sets. It counts once per slot that is in use.
    return lines + [(slot, it["line"]) for it in audit["items"] for slot in it.get("slots") or [it["slot"]] if slot not in other]


def _physical_taken(hits: dict[str, Any], hand: dict[str, float], raw: float) -> float:
    """Damage a Physical hit of this size deals. Enemy Armour stops less of a bigger hit."""
    armour, ratio, cap = hits.get("enemy_armour") or 0.0, hits.get("armour_ratio") or 10.0, (hits.get("armour_cap") or 75.0) / 100

    def let_through(size: float) -> float:
        return 1 - min(cap, armour / (armour + size * ratio)) if armour > 0 else 1.0

    base = hand["physical"]
    other = hand["physical_taken"] / (let_through(base) if base > 0 else 1.0)
    return raw * let_through(raw) * other


def _count_outcomes(mean: float) -> list[tuple[int, float]]:
    """Surpassing chance: 2.4 Impales per hit is 2, or 3 with a 40% chance."""
    low = int(mean)
    return [(n, p) for n, p in ((low, 1 - (mean - low)), (low + 1, mean - low)) if p > 1e-9]


def combine(
    stored: list[float],
    max_impales: int,
    per_hit: list[float],
    extracted: float | None,
    hits: dict[str, Any],
    spectral: bool,
) -> dict[str, float]:
    """Average damage of one combo. `stored` is the damage of one Impale per throwing hand.

    The skill's own hits land in order. Each takes its Impales, strongest first, and leaves a Poison from its own damage
    plus what it took. `extracted` caps the total, or adds Impales taken by later hits (Virulent Burst, a second swing),
    which add damage only. None means just the skill's own hits.
    """
    hands = hits["hands"]
    chance = min(max(hits["poison_chance"] / 100, 0.0), 1.0)
    slots = max(1, int(hits["poisons_at_once"]))
    share = max_impales / len(stored)
    out = {"impales_extracted": 0.0, "weapon_hits": sum(h["mitigated_hit"] for h in hands), "extracted_impales": 0.0}
    out |= {"explosions": 0.0, "poison": 0.0}

    def poison(sources: list[float]) -> float:
        total = 0.0
        for landed in itertools.product((True, False), repeat=len(sources) if chance < 1 else 0):
            total += _poison_of([s for s, ok in zip(sources, landed) if ok]) * math.prod(chance if ok else 1 - chance for ok in landed)
        return total if chance < 1 else _poison_of(sources)

    def _poison_of(sources: list[float]) -> float:
        # Low Tolerance and the like only help the first Poison on the target. A hit with nothing to poison leaves none.
        sources = [s for s in sources if s > 0]
        strength = [s * (hits["poison_magnitude_first"] if n == 0 else hits["poison_magnitude_later"]) for n, s in enumerate(sources)]
        return sum(sorted(strength, reverse=True)[:slots]) * POISON_SHARE * hits["poison_taken"] * hits["poison_duration"]

    for outcome in itertools.product(*(_count_outcomes(mean) for mean in per_hit)):
        weight = math.prod(p for _, p in outcome)
        pool = [[value, share] for value in sorted(stored, reverse=True)]
        left = float(max_impales) if extracted is None else min(float(extracted), float(max_impales))

        def take(count: float) -> tuple[float, float]:
            """(how many, their stored damage)"""
            nonlocal left
            want, got, damage = min(count, left), 0.0, 0.0
            for row in pool:
                n = min(row[1], want - got)
                row[1] -= n
                got += n
                damage += n * row[0]
            left -= got
            return got, damage

        def landed(hand: dict[str, float], damage: float) -> float:
            if spectral:
                return 0.0 if lost else damage * hand["chaos_taken"]
            return _physical_taken(hits, hand, hand["physical"] + damage) - _physical_taken(hits, hand, hand["physical"])

        # A hit that deals no Chaos Damage adds nothing from Spectral Impales, and they do not feed its Poison either.
        lost = spectral and bool(hits.get("deals_no_chaos"))
        sources = []
        for hand, (count, _) in zip(hands, outcome):
            got, damage = take(count)
            sources.append(hand["poison_source"] + (0.0 if lost else damage))
            out["impales_extracted"] += weight * got
            out["extracted_impales"] += weight * landed(hand, damage)
            out["explosions"] += weight * (damage * SPECTRAL_EXPLOSION * hand["chaos_taken"] if spectral and not lost else 0.0)
        out["poison"] += weight * poison(sources)
        if extracted is not None and left > 1e-9:
            got, damage = take(left)
            each = damage / got if got else 0.0
            out["impales_extracted"] += weight * got
            out["extracted_impales"] += weight * got * landed(hands[0], each)
            out["explosions"] += weight * (damage * SPECTRAL_EXPLOSION * hands[0]["chaos_taken"] if spectral and not lost else 0.0)
    return out


def _combine_use(stored: list[float], most: int, per_hit: list[float], count: float | None, hits: dict[str, Any], spectral: bool) -> dict[str, float]:
    """One use of the skill. Weapons that take turns give one hit per use, so average the two."""
    if hits["hits_with_both"] or len(per_hit) == 1:
        return combine(stored, most, per_hit, count, hits, spectral)
    turns = [combine(stored, most, [n], count, {**hits, "hands": [h]}, spectral) for h, n in zip(hits["hands"], per_hit)]
    return {key: sum(t[key] for t in turns) / len(turns) for key in turns[0]}


def estimate_impale_combo(
    client: PoB2Client,
    build_id: str,
    impale_group: int,
    extract_group: int,
    impale_weapon_set: int = 1,
    extract_weapon_set: int = 2,
    impales_extracted: float | None = None,
) -> dict[str, Any]:
    for value in (impale_weapon_set, extract_weapon_set):
        if value not in (1, 2):
            raise ValueError("A weapon set is 1 or 2.")
    if impales_extracted is not None and not (math.isfinite(impales_extracted) and impales_extracted >= 0):
        raise ValueError("impales_extracted is a number of Impales, 0 or more.")
    if impale_group == extract_group:
        raise ValueError("A hit that can Impale cannot extract Impales, so use two different skill groups.")
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        stats = client.call("get_stats", build_id=work)["stats"]
        thrower, ripper = _group(stats, impale_group), _group(stats, extract_group)
        audit = client.call("audit_unparsed_mods", build_id=work)
        # PoB2 counts a curse on enemies above its level limit, where it does nothing.
        useless = damage_coverage.summarize(audit).get("counted_but_has_no_effect") or []
        for group in stats["skills"]:
            name = (group.get("gems") or [{}])[0].get("name")
            if group.get("enabled", True) and name and any(line.startswith(f"{name} does nothing") for line in useless):
                _switch_off(client, work, group)
        # One row per version (stat set) of the skill that has the line; the last field marks the first of them.
        gem_lines = [
            (g["group_index"], s["label"] or "", g["line"], g["gem_name"], s["index"], n == 0)
            for g in audit["gems"]
            for n, s in enumerate({s["index"]: s for s in g.get("stat_sets") or [{"index": None, "label": ""}]}.values())
        ]
        impaling = [row for row in gem_lines if row[0] == impale_group and _INFLICTS_RE.search(row[2])]
        if not impaling:
            raise ValueError(f"Nothing in skill group {impale_group} inflicts Impale.")
        thrower_name = thrower["gems"][0]["name"]
        # A version used from Stealth (Ethereal Knives) stores far more, and the combo is built around it.
        stealth = next((row[4] for row in impaling if row[1] == "Stealth"), None)
        throw = _measure(client, work, thrower, impale_weapon_set, stealth)
        hits = _measure(client, work, ripper, extract_weapon_set, None)
    finally:
        client.call("delete_session", build_id=work)
    ripper_name = ripper["gems"][0]["name"]
    owned = {gem.get("name") for group in stats["skills"] if group.get("enabled", True) for gem in group["gems"] if gem.get("enabled", True)}

    def used(group: int, skill: str, stat_set: int) -> list[str]:
        """Lines of the version that was measured, plus its supports."""
        return [r[2] for r in gem_lines if r[0] == group and (r[4] == stat_set if r[3] == skill else r[5])]

    rip_gem_lines = used(extract_group, ripper_name, hits["stat_set_index"])
    throw_gem_lines = used(impale_group, thrower_name, throw["stat_set_index"])
    banned = hits.get("extract_ban") or next((line for line in rip_gem_lines if _CANNOT_EXTRACT_RE.search(line)), None)
    if banned:
        raise ValueError(f"This version of {ripper_name} cannot extract Impales ({banned}). Choose another stat set or skill.")
    blocked = [r for r in gem_lines if r[0] == extract_group and _INFLICTS_RE.search(r[2]) and (r[5] if r[3] != ripper_name else r[4] == hits["stat_set_index"])]
    if blocked or any(hand["impale_chance"] > 0 for hand in hits["hands"]):
        why = f" ({blocked[0][3]}: {blocked[0][2]})" if blocked else ""
        raise ValueError(f"{ripper_name} can inflict Impale itself{why}, and a hit that can Impale cannot extract Impales.")
    if not any(_INFLICTS_RE.search(line) for line in throw_gem_lines):
        raise ValueError(f"The selected version of {thrower_name} does not inflict Impale. Choose another stat set.")
    throw["hands"] = [hand for hand in throw["hands"] if hand["physical"] > 0]
    if not throw["hands"] or not hits["hands"]:
        raise ValueError("PoB2 finds no Physical damage to store, or no weapon hit to extract with, so there is nothing to estimate.")

    throw_lines, rip_lines = _active_lines(audit, impale_weapon_set), _active_lines(audit, extract_weapon_set)
    increased, max_impales, conditional = 0.0, BASE_MAX_IMPALES, []
    for _, line in throw_lines:
        if m := _INC_RE.fullmatch(line):
            increased += float(m.group(1))
        elif m := _MAX_RE.fullmatch(line):
            max_impales += int(m.group(1))
        elif "Impale Magnitude" in line or "Magnitude of Impales" in line:
            conditional.append(line)
    more = 1.0
    for line in throw_gem_lines:
        if m := _MORE_RE.search(line):
            more *= 1 + (1 if m.group(2) == "more" else -1) * float(m.group(1)) / 100
    stored = [STORED_SHARE * hand["physical"] * (1 + increased / 100) * more for hand in throw["hands"]]
    with_crits = [STORED_SHARE * hand["physical_with_crits"] * (1 + increased / 100) * more for hand in throw["hands"]]

    surpassing, flat = 0.0, 0.0
    main_slot, off_slot = _WEAPON_SLOTS[extract_weapon_set]
    weapon_extra = {main_slot: 0.0, off_slot: 0.0}
    for slot, line in rip_lines + [("", line) for line in rip_gem_lines]:
        if m := _SURPASSING_RE.fullmatch(line):
            amount = float(m.group(1)) / 100
        elif m := _EXTRA_RE.search(line):
            amount = 1.0 if m.group(1) == "an" else float(m.group(1))
        else:
            continue
        if slot in weapon_extra:
            weapon_extra[slot] += amount
        elif "Surpassing" in line:
            surpassing += amount
        else:
            flat += amount
    per_hit = [1 + surpassing + flat + weapon_extra[main_slot if h["hand"] == "MainHand" else off_slot] for h in hits["hands"]]
    spectral = any(re.search(r"impales inflicted are spectral", line, re.I) for _, line in throw_lines) or any(
        "Spectral" in line for line in throw_gem_lines
    )

    def result(count: float | None) -> dict[str, Any]:
        parts = _combine_use(stored, max_impales, per_hit, count, hits, spectral)
        crit = _combine_use(with_crits, max_impales, per_hit, count, hits, spectral)
        total, total_crit = (sum(p.values()) - p["impales_extracted"] for p in (parts, crit))
        shown = {key: round(value, 1 if key == "impales_extracted" else None) for key, value in parts.items()}
        return {**shown, "total": round(total), "total_if_impaling_hits_can_crit": round(total_crit)}

    cases = {"one_use": result(None), "half_the_stack": result(max_impales / 2), "whole_stack": result(max_impales)}
    # From one use alone up to the whole stack taken by follow-up hits. `adds` is what the Impales are worth.
    without = result(0)["total"]
    in_guide = {
        "total_damage": [cases["one_use"]["total"], cases["whole_stack"]["total_if_impaling_hits_can_crit"]],
        "adds": [cases["one_use"]["total"] - without, cases["whole_stack"]["total_if_impaling_hits_can_crit"] - without],
    }
    if impales_extracted is not None:
        cases = {"as_asked": result(impales_extracted), **cases}
    return {
        "build_id": build_id,
        "status": "estimate_not_confirmed_in_game",
        "impale_skill": f"{thrower_name} ({'from Stealth' if stealth else 'standard'})",
        "extract_skill": ripper_name,
        "max_impales": max_impales,
        "increased_impale_magnitude": increased,
        "stored_per_impale": [round(v) for v in stored],
        "extracted_per_hit": [round(v, 2) for v in per_hit],
        "poison_seconds": round(hits["poison_duration"], 1),
        "poisons_at_once": hits["poisons_at_once"],
        "extra_extraction": list(dict.fromkeys(line for _, line in rip_lines + [("", x) for x in rip_gem_lines] if _SURPASSING_RE.fullmatch(line) or _EXTRA_RE.search(line))),
        "requirements_not_met": throw["unmet"] + hits["unmet"],
        "left_out": useless + [
            f"A support or passive stops {ripper_name} from dealing Chaos Damage, which is what Spectral Impales add, so they count as 0 here. Remove it and measure again."
        ] * bool(spectral and hits.get("deals_no_chaos")),
        "cases": cases,
        "total_without_impales": without,
        "guide_numbers": in_guide,
        "not_counted": [
            *dict.fromkeys(conditional),
            *dict.fromkeys(line for _, line in rip_lines if re.search(r"Poison .*per Impale", line)),
            *dict.fromkeys(line for _, line in rip_lines if re.search(r"ambush|darkness", line, re.I)),
            "If the extracting skill Ambushes: 2% more damage per Darkness expended, up to 30 by default",
            *dict.fromkeys(line for line in rip_gem_lines if re.search("trigger", line, re.I)),
            *dict.fromkeys(line for _, line in throw_lines + rip_lines if re.search(r"\bShades? (?:also |will )?(?:use|copy|mimic|repeat|attack)", line, re.I)),
            *[f"{name}: {why}" for name, why in _UNCOUNTED_SKILLS.items() if name in owned],
        ],
        "assumptions": [
            "The target has maximum Impales, with an equal share from each hand, and is not Poisoned yet. Spectral Impales explode for 60% of the damage extracted, which is `explosions`. Any Impale ripped out of a target that is already Poisoned also erupts for 20% of its stored damage, which is not counted.",
            "Totals are damage for one combo, not DPS. Poison is the damage over its full duration.",
            "Only the extracting skill's own hits feed the Poison. Impales beyond `one_use` need extra hits and add their own damage only.",
            "The build's current Config applies (boss type, curses).",
            "Increased Impale Magnitude on an item in the other weapon set is left out.",
        ],
        "use_in_guide": "guide_numbers run from one use alone to the whole stack taken by follow-up hits. In the rotation profile set dps null and total_damage from guide_numbers (rounded), and say in method that it is an estimate from the game's rules. In the Impale entry of damage_gaps set counted_in rotation and adds from guide_numbers.",
    }  # fmt: skip
