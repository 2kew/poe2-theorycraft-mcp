"""Estimate the Impale combo that PoB2 does not calculate: stack Impales with one skill, rip them out with another.

Rules are the game's keyword definitions. An Impale stores 30% of the Impaling hit's pre-mitigation Physical damage.
An extracting hit adds that to its own pre-mitigation damage, unscaled, so it also feeds Poison. Each hit extracts one
Impale plus any extra, strongest first. A Spectral Impale adds Chaos damage and explodes for 60% of the stored damage.
"""

from __future__ import annotations

import itertools
import math
import re
from contextlib import closing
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
# An extracting version that works on its own timer, not once per press: "Hits one Impaled target per Attack time".
_PERIODIC_RE = re.compile(r"\bper (?:Attack|Cast) time\b|\bevery [\d.]+ seconds?\b", re.IGNORECASE)
# A version that only works on targets that already have Impales.
NEEDS_IMPALED_RE = re.compile(r"\bImpaled (?:targets?|enem)", re.IGNORECASE)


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
    other = (*_WEAPON_SLOTS[2 if weapon_set == 1 else 1], "Weapon 1 Set 3", "Weapon 2 Set 3")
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


def extraction_per_landed_hit(per_hit: list[float]) -> dict[str, Any]:
    """Impales one extracting hit takes when it lands on the target: its expected count from each hand, and the fewest
    and most any one landed hit takes. A Surpassing chance rounds down or up. This counts hits, not presses: how many
    hits one press of a skill makes, and how many of them land on one target, are not known here."""
    return {
        "expected_by_hand": [round(m, 2) for m in per_hit],
        "fewest": min(math.floor(m + 1e-9) for m in per_hit),
        "most": max(math.ceil(m - 1e-9) for m in per_hit),
    }


def landed_hits_to_extract(count: float, per_hit: dict[str, Any]) -> dict[str, int]:
    """The fewest and most landed extracting hits that take ``count`` Impales, from extraction_per_landed_hit's bounds."""
    if count <= 1e-9:
        return {"fewest": 0, "most": 0}
    return {"fewest": math.ceil(count / per_hit["most"] - 1e-9), "most": math.ceil(count / max(per_hit["fewest"], 1) - 1e-9)}


def _gem_field(name: str, field: str) -> str:
    """One column ("gem_type" or "description") of the skill gem called `name` in the local database, or ""."""
    from poe2_mcp import db

    if field not in ("gem_type", "description"):
        raise ValueError(field)
    try:
        with closing(db.connect_db()) as conn:
            row = conn.execute(f"SELECT {field} FROM gems WHERE name = ? COLLATE NOCASE AND gem_type != 'Support' LIMIT 1", (name,)).fetchone()
    except Exception:  # noqa: BLE001 - the wording only changes
        return ""
    return str(row[0] or "") if row else ""


def _combine_use(stored: list[float], most: int, per_hit: list[float], count: float | None, hits: dict[str, Any], spectral: bool) -> dict[str, float]:
    """One use of the skill. Weapons that take turns give one hit per use, so average the two."""
    if hits["hits_with_both"] or len(per_hit) == 1:
        return combine(stored, most, per_hit, count, hits, spectral)
    turns = [combine(stored, most, [n], count, {**hits, "hands": [h]}, spectral) for h, n in zip(hits["hands"], per_hit)]
    return {key: sum(t[key] for t in turns) / len(turns) for key in turns[0]}


def version_name(skill: str, label: str) -> str:
    """How a version (stat set) of a skill is named in results: "Ethereal Knives (from Stealth)"."""
    if label == "Stealth":
        return f"{skill} (from Stealth)"
    return f"{skill} ({'standard' if label in ('', 'Standard', skill) else label})"


def _stat_set(group: dict[str, Any], asked: int | None, role: str) -> tuple[int, str]:
    """(index, label) of the version to measure: the one the build selects, unless the caller names another."""
    gem = group["gems"][0]
    sets = {int(s["index"]): s.get("label") or "" for s in gem.get("available_stat_sets") or [] if s.get("index") is not None}
    index = asked if asked is not None else int(gem.get("stat_set_index") or 1)
    if asked is not None and sets and asked not in sets:
        listed = ", ".join(f"{i} ({label})" for i, label in sorted(sets.items()))
        raise ValueError(f"{gem['name']} has no stat set {asked} for {role}. Its versions are {listed}.")
    label = sets.get(index) or (gem.get("stat_set_label") or "" if index == gem.get("stat_set_index") else "")
    return index, label


def _weapon_sets(thrower: dict[str, Any], ripper: dict[str, Any], asked: tuple[int | None, int | None]) -> list[dict[str, Any]]:
    """The weapon set each skill is used from. A skill socketed for one set only stays there. A skill in both sets uses its
    partner's set, so no swap is needed, or else the set the build has out."""
    if any(g.get("weapon_set") == 3 or (not g.get("weapon_set") and g.get("effective_weapon_set") == 3)
           for g in (thrower, ripper)):
        raise ValueError("Weapon set 3 is not supported by the Impale estimator. No comparison made.")
    pinned = [int(g["weapon_set"]) if g.get("weapon_set") in (1, 2) else None for g in (thrower, ripper)]
    chosen: list[tuple[int, str] | None] = [None, None]
    for n, (group, want, pin) in enumerate(zip((thrower, ripper), asked, pinned)):
        if want is not None:
            if pin is not None and pin != want:
                name = group["gems"][0]["name"]
                raise ValueError(
                    f"{name} is socketed for weapon set {pin} only, so it cannot be used from set {want}. "
                    f"Leave the weapon set out to use set {pin}, or move the skill to set {want} first."
                )
            chosen[n] = (want, "as asked")
        elif pin is not None:
            chosen[n] = (pin, f"socketed for weapon set {pin} only")
    for n, group in enumerate((thrower, ripper)):
        if chosen[n] is None:
            partner = chosen[1 - n]
            if partner is not None:
                chosen[n] = (partner[0], f"in both weapon sets, so it is used from set {partner[0]} like the other skill")
            else:
                active = int(group.get("effective_weapon_set") or 1)
                active = active if active in (1, 2) else 1
                chosen[n] = (active, f"in both weapon sets, so it is used from the set the build has out ({active})")
    return [{"skill": g["gems"][0]["name"], "weapon_set": c[0], "why": c[1]} for g, c in zip((thrower, ripper), chosen) if c]


def estimate_impale_combo(
    client: PoB2Client,
    build_id: str,
    impale_group: int,
    extract_group: int,
    impale_weapon_set: int | None = None,
    extract_weapon_set: int | None = None,
    impales_extracted: float | None = None,
    impale_stat_set: int | None = None,
    extract_stat_set: int | None = None,
    compare_versions: bool = True,
) -> dict[str, Any]:
    """Estimate one combo with the versions (stat sets) and weapon sets the build uses. `impale_stat_set` and
    `extract_stat_set` measure another version instead. With `compare_versions`, the thrower's other versions that also
    Impale are measured separately in `other_versions`; they never replace the selected one."""
    for value in (impale_weapon_set, extract_weapon_set):
        if value is not None and value not in (1, 2):
            raise ValueError("A weapon set is 1 or 2.")
    if impales_extracted is not None and not (math.isfinite(impales_extracted) and impales_extracted >= 0):
        raise ValueError("impales_extracted is a number of Impales, 0 or more.")
    if impale_group == extract_group:
        raise ValueError("A hit that can Impale cannot extract Impales, so use two different skill groups.")
    out = _estimate(client, build_id, impale_group, extract_group, (impale_weapon_set, extract_weapon_set), impales_extracted, impale_stat_set, extract_stat_set)
    others = out.pop("_other_versions")
    if compare_versions:
        sets = (out["weapon_sets"][0]["weapon_set"], out["weapon_sets"][1]["weapon_set"])
        rows = []
        for index, label in others:
            row: dict[str, Any] = {"impale_skill": version_name(out["_thrower"], label), "impale_stat_set": index}
            try:
                alt = _estimate(client, build_id, impale_group, extract_group, sets, None, index, out["extract_stat_set"]["index"])
            except (ValueError, RuntimeError) as exc:
                rows.append({**row, "unavailable": str(exc)})
                continue
            rows.append({
                **row,
                "status": alt["status"],
                "requirements": alt["requirements"],
                "one_use_total": (alt["cases"] or {}).get("one_use", {}).get("total"),
                "whole_stack_total": (alt["cases"] or {}).get("whole_stack", {}).get("total"),
                "guide_numbers": alt["guide_numbers"],
                "note": "Not the version the build selects. Show it only as a named alternative, with its requirements.",
            })  # fmt: skip
        out["other_versions"] = rows
    out.pop("_thrower")
    return out


def _estimate(
    client: PoB2Client,
    build_id: str,
    impale_group: int,
    extract_group: int,
    weapon_sets: tuple[int | None, int | None],
    impales_extracted: float | None,
    impale_stat_set: int | None,
    extract_stat_set: int | None,
) -> dict[str, Any]:
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        stats = client.call("get_stats", build_id=work)["stats"]
        thrower, ripper = _group(stats, impale_group), _group(stats, extract_group)
        sets = _weapon_sets(thrower, ripper, weapon_sets)
        impale_weapon_set, extract_weapon_set = sets[0]["weapon_set"], sets[1]["weapon_set"]
        throw_set, throw_label = _stat_set(thrower, impale_stat_set, "Impaling")
        rip_set, rip_label = _stat_set(ripper, extract_stat_set, "extracting")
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
        if not [row for row in gem_lines if row[0] == impale_group and _INFLICTS_RE.search(row[2])]:
            raise ValueError(f"Nothing in skill group {impale_group} inflicts Impale.")
        thrower_name = thrower["gems"][0]["name"]

        def used(group: int, skill: str, stat_set: int) -> list[str]:
            """Lines of the version that was measured, plus its supports."""
            return [r[2] for r in gem_lines if r[0] == group and (r[4] == stat_set if r[3] == skill else r[5])]

        # Versions of the thrower that Impale. The selected one is measured; another is only ever an alternative.
        versions = {int(s["index"]): s.get("label") or "" for s in thrower["gems"][0].get("available_stat_sets") or [] if s.get("index") is not None}
        impaling_versions = {i: label for i, label in versions.items() if any(_INFLICTS_RE.search(line) for line in used(impale_group, thrower_name, i))}
        if versions and throw_set not in impaling_versions:
            others = ", ".join(f"{version_name(thrower_name, label)} is stat set {i}" for i, label in impaling_versions.items())
            hint = f" {others}: pass impale_stat_set to estimate it, or select it in the build." if others else " Choose another stat set."
            raise ValueError(f"The selected version, {version_name(thrower_name, throw_label)}, does not inflict Impale.{hint}")
        throw = _measure(client, work, thrower, impale_weapon_set, throw_set)
        hits = _measure(client, work, ripper, extract_weapon_set, rip_set)
    finally:
        client.call("delete_session", build_id=work)
    ripper_name = ripper["gems"][0]["name"]
    owned = {gem.get("name") for group in stats["skills"] if group.get("enabled", True) for gem in group["gems"] if gem.get("enabled", True)}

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
    # PoB2 reads the stored hit per weapon hand. A Spell has no hand, so its stored value is not measured (not zero).
    handless = not throw["hands"]
    throw["hands"] = [hand for hand in throw["hands"] if hand["physical"] > 0]
    if not hits["hands"] or (not throw["hands"] and not handless):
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
    per_landed = extraction_per_landed_hit(per_hit)
    spectral = any(re.search(r"impales inflicted are spectral", line, re.I) for _, line in throw_lines) or any(
        "Spectral" in line for line in throw_gem_lines
    )

    def result(count: float | None) -> dict[str, Any]:
        parts = _combine_use(stored, max_impales, per_hit, count, hits, spectral)
        crit = _combine_use(with_crits, max_impales, per_hit, count, hits, spectral)
        total, total_crit = (sum(p.values()) - p["impales_extracted"] for p in (parts, crit))
        shown = {key: round(value, 1 if key == "impales_extracted" else None) for key, value in parts.items()}
        return {
            **shown, "total": round(total), "total_if_impaling_hits_can_crit": round(total_crit),
            "needs_impales_on_target": math.ceil(parts["impales_extracted"] - 1e-9),
        }  # fmt: skip

    # A skill that extracts on its own timer (Blade Vortex's Extraction) takes Impales between presses and its payoff is
    # what it creates from them, so a per-use combo number would be made up.
    periodic = next((line for group, _, line, skill, version, _ in gem_lines
                     if group == extract_group and skill == ripper_name and version == hits["stat_set_index"]
                     and re.search(r"\b(?:impal\w*|extract\w*)\b", line, re.I) and _PERIODIC_RE.search(line)), None)
    rip_version = version_name(ripper_name, rip_label)
    throw_version = version_name(thrower_name, throw_label)
    requirements = [
        f"{throw_version} applies only while you are in Stealth: the build needs a way to enter Stealth before each throw."
        if throw_label == "Stealth" else "",
        f"{throw_version} does not Hit: it deals no hit damage of its own, it only applies Impales."
        if any(re.search(r"\bDoes not Hit\b", line) for line in throw_gem_lines) else "",
        f"Swap from weapon set {impale_weapon_set} to {extract_weapon_set} between the two skills. The swap time is not counted."
        if impale_weapon_set != extract_weapon_set else "",
        f"{rip_version} extracts on its own timer ({periodic.splitlines()[0]}), not once per press." if periodic else "",
    ]
    # PoB2 counts a "use" as one averaged hit per hand, not one press: a multi-strike press can hold several extracting hits.
    both = bool(hits["hits_with_both"]) or len(per_hit) == 1
    press_lines = list(dict.fromkeys(" ".join(line.split()) for line in rip_gem_lines if re.search(r"\bHits? separately with\s+both weapons", line)))
    pob2_use = {
        "is": f"One PoB2 use of {rip_version} is " + ("one hit" if len(per_hit) == 1 else "one hit from each hand" if both
                                                    else "one hit from one hand, the two hands taking turns and averaged")
        + ", as PoB2 averages it. It is not one press of the skill.",
        "press_not_modelled": f"How many extracting hits one press of {ripper_name} makes, how many of them land on one target, "
        "and when, is not modelled." + (f" Its gem says: {'; '.join(press_lines)}." if press_lines else ""),
        **({"gem_description": described} if (described := _gem_field(ripper_name, "description")) else {}),
    }
    unknowns = [
        f"How many hits of {throw_version} land on one target per use (projectile overlap), so how many uses build the stack.",
        f"How many extracting hits of one press of {ripper_name} land on one target, and when.",
        f"How long building the stack takes in a fight, and how long Impales stay on the target before {ripper_name} takes them.",
        f"How often {rip_version} extracts and how much damage what it creates deals." if periodic else "",
    ]
    stack_setup = {
        "starts_with": "Each case assumes its `needs_impales_on_target` are already on the target. From zero Impales the "
        f"first use of {ripper_name} extracts nothing: {throw_version} has to land first, and nothing here times that.",
        "uses_to_fill_stack": None,
        "why_unknown": "PoB2 reports no Impale chance for these skills and does not say how many of a skill's hits land on one target.",
    }
    base = {
        "build_id": build_id,
        "impale_skill": throw_version,
        "extract_skill": ripper_name,
        "extract_version": rip_version,
        "impale_stat_set": {"index": throw["stat_set_index"], "label": throw_label},
        "extract_stat_set": {"index": hits["stat_set_index"], "label": rip_label},
        "weapon_sets": sets,
        "requirements": [r for r in requirements if r],
        "unknowns": [u for u in unknowns if u],
        "stack_setup": stack_setup,
        "max_impales": max_impales,
        "increased_impale_magnitude": increased,
        "stored_per_impale": [round(v) for v in stored],
        "extracted_per_hit": [round(v, 2) for v in per_hit],
        "pob2_use": pob2_use,
        "extraction_per_landed_hit": {
            **per_landed,
            "basis": f"Impales one {rip_version} hit takes when it lands: 1 plus extra extraction from the lines active in weapon "
            f"set {extract_weapon_set}. Counted per landed hit, never per press.",
        },
        "landed_hits_to_empty_stack": {
            **landed_hits_to_extract(max_impales, per_landed),
            "note": f"Landed extracting hits that take all {max_impales} Impales. Not presses, not a time, and it does not assume every hit lands.",
        },
        "poison_seconds": round(hits["poison_duration"], 1),
        "poisons_at_once": hits["poisons_at_once"],
        "extra_extraction": list(dict.fromkeys(line for _, line in rip_lines + [("", x) for x in rip_gem_lines] if _SURPASSING_RE.fullmatch(line) or _EXTRA_RE.search(line))),
        "requirements_not_met": throw["unmet"] + hits["unmet"],
        "left_out": useless + [
            f"A support or passive stops {ripper_name} from dealing Chaos Damage, which is what Spectral Impales add, so they count as 0 here. Remove it and measure again."
        ] * bool(spectral and hits.get("deals_no_chaos")),
        "_thrower": thrower_name,
        "_other_versions": [(i, label) for i, label in impaling_versions.items() if i != throw["stat_set_index"]],
    }  # fmt: skip
    if handless:
        kind = _gem_field(thrower_name, "gem_type")
        what = "a Spell" if kind == "Spell" else "a skill PoB2 reads without weapon hands"
        factor = STORED_SHARE * (1 + increased / 100) * more
        return {
            **base,
            "status": "no_supported_estimate",
            "numbers_withheld": f"{throw_version} is {what}. Its Hits can Impale, but PoB2 reads the pre-mitigation Physical hit an "
            "Impale stores per weapon hand, and it has none, so the stored value of one Impale is not measured. There is no "
            "supported damage number for this combo, so quote none.",
            "cases": None,
            "guide_numbers": None,
            "total_without_impales": None,
            "stored_per_impale": None,
            "storage_rule": {
                "share_of_impaling_hit": round(factor, 4),
                "from": f"{STORED_SHARE:.0%} stored x (1 + {increased:g}% increased Impale Magnitude from the lines active in weapon set "
                f"{impale_weapon_set}) x {more:g} from more and less Impale Magnitude on {thrower_name} and its supports",
                "conditional_not_counted": list(dict.fromkeys(conditional)),
                "note": "Only the rule. This tool cannot read the pre-mitigation Physical hit it multiplies for this skill.",
            },
            "interface_needed": "skill_hits must report the pre-mitigation Physical hit of a skill without weapon hands (PoB2's main "
            "output PhysicalStoredHitAvg and PhysicalStoredCombinedAvg) before Impales from it can be valued.",
            "use_in_guide": "Do not quote a damage number for this combo. Set the rotation profile's dps and total_damage to null and "
            "list the Impale entry in damage_gaps as not counted. extraction_per_landed_hit and landed_hits_to_empty_stack count "
            "Impales and landed hits, not damage, presses or time.",
        }  # fmt: skip
    if periodic:
        return {
            **base,
            "status": "no_supported_estimate",
            "numbers_withheld": f"{rip_version} extracts on its own timer and its damage comes from what it creates, which this "
            "estimate does not model. There is no supported per-combo number, so quote none and compare against a plain attack instead.",
            "cases": None,
            "guide_numbers": None,
            "total_without_impales": None,
            "per_extracting_hit": {
                **result(None),
                "note": f"One {rip_version} hit taking Impales from a full stack. Not a combo, not DPS, and it leaves out what the hit creates.",
            },
            "use_in_guide": "Do not quote a damage number for this combo. Set the rotation profile's dps and total_damage to null "
            "and list the Impale entry in damage_gaps as not counted.",
        }  # fmt: skip

    cases = {"one_use": result(None), "half_the_stack": result(max_impales / 2), "whole_stack": result(max_impales)}
    # From one use alone up to the whole stack taken by follow-up hits. `adds` is what the Impales are worth.
    without = result(0)["total"]
    top_hits = landed_hits_to_extract(max_impales, per_landed)
    in_guide = {
        "total_damage": [cases["one_use"]["total"], cases["whole_stack"]["total_if_impaling_hits_can_crit"]],
        "adds": [cases["one_use"]["total"] - without, cases["whole_stack"]["total_if_impaling_hits_can_crit"] - without],
        "top_end_needs": f"{max_impales} Impales already on the target",
        "units": f"The low end is one PoB2 use of {rip_version} ({pob2_use['is']}), not one press. The top end is the whole stack.",
        "top_end_landed_hits": top_hits,
        "top_end_note": f"Taking all {max_impales} Impales needs {top_hits['fewest']} to {top_hits['most']} landed extracting hits on "
        "the target. How many presses that is, how long it takes and whether they all land is not modelled, and the hits' own "
        "damage after the first PoB2 use is left out.",
    }
    if impales_extracted is not None:
        asked = result(impales_extracted)
        asked["asked"] = impales_extracted
        if impales_extracted > max_impales:
            asked["capped_to"] = max_impales
        if asked["impales_extracted"] > cases["one_use"]["impales_extracted"] + 1e-9:
            asked["needs_follow_up_hits"] = True
        cases = {"as_asked": asked, **cases}
    return {
        **base,
        "status": "estimate_not_confirmed_in_game",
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
            "Each case starts with its `needs_impales_on_target` already on the target (whole_stack: the maximum), with an equal share from each hand, and the target is not Poisoned yet. None of them is a cold start: see stack_setup. Spectral Impales explode for 60% of the damage extracted, which is `explosions`. Any Impale ripped out of a target that is already Poisoned also erupts for 20% of its stored damage, which is not counted.",
            "Totals are damage for one combo, not DPS. Poison is the damage over its full duration.",
            "Only the extracting skill's own hits feed the Poison. Impales beyond `one_use` need extra hits and add their own damage only.",
            "`one_use` is one PoB2 use (see pob2_use), not one press. Impales beyond it need more extracting hits to land on the "
            "target; landed_hits_to_empty_stack bounds how many. Nothing here says how many presses or how long that takes, or that every hit lands.",
            "The build's current Config applies (boss type, curses).",
            "Increased Impale Magnitude on an item in the other weapon set is left out.",
        ],
        "use_in_guide": "guide_numbers run from one PoB2 use alone (not one press) to the whole stack taken by follow-up hits, and the top end needs a full stack already applied. Do not state how many presses or seconds the top end takes. In the rotation profile set dps null and total_damage from guide_numbers (rounded), and say in method that it is an estimate from the game's rules that starts with Impales on the target. In the Impale entry of damage_gaps set counted_in rotation and adds from guide_numbers. List `requirements` in mechanic_upkeep.",
    }  # fmt: skip
