"""Mechanical interaction extraction, synergy graph, loop discovery, and endgame pivot planner."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import defaultdict
from typing import Any

from poe2_mcp.db import _class_variant, _class_variant_keys, get_class_overview


TRIGGER_PATTERNS: dict[str, re.Pattern[str]] = {
    "on_crit": re.compile(r"\bon critical|\bwhen you deal a critical|\bwhen you critically|\bcritically strike\b|_on_crit\b", re.I),
    "on_hit": re.compile(r"\bon hit\b|\bwhen you hit\b|\bhits with\b|\bper enemy hit\b", re.I),
    "on_kill": re.compile(r"\bon kill\b|\bwhen you kill\b|\bper enemy killed\b|\benemies you kill\b", re.I),
    "on_shock": re.compile(r"\bwhen you shock\b|\bon shock\b|\bshocked enemies\b|\bconsume[s]? shock\b|_on_shock", re.I),
    "on_freeze": re.compile(r"\bwhen you freeze\b|\bon freeze\b|\bfrozen enemies\b|\bshatter\b|_on_freeze", re.I),
    "on_ignite": re.compile(r"\bwhen you ignite\b|\bon ignite\b|\bignited enemies\b|\bconsume[s]? ignite\b|_on_ignite", re.I),
    "on_electrocute": re.compile(r"\belectrocut", re.I),
    "on_ailment": re.compile(r"\bwhen you inflict an? (?:elemental )?ailment\b|\bper ailment\b|\binflict(?:ed|ing) an? ailment\b", re.I),
    "on_bleed": re.compile(r"\bbleeding enemies\b|\bwhen you inflict bleed|\bon bleed\b|\bconsume[s]? bleed", re.I),
    "on_poison": re.compile(r"\bpoisoned enemies\b|\bwhen you inflict poison|\bon poison\b", re.I),
    "on_block": re.compile(r"\bwhen you block\b|\bon block\b|\brecently blocked\b|_on_block", re.I),
    "on_evade": re.compile(r"\bwhen you evade\b|\bon evade\b|\bdeflect", re.I),
    "on_dodge": re.compile(r"\bdodge roll\b|\bwhen you dodge\b", re.I),
    "on_spend_mana": re.compile(r"\bwhen you spend mana\b|\bmana spent\b|\bof mana spent\b|\bspend\b.*\bmana\b", re.I),
    "on_spend_life": re.compile(r"\bwhen you spend life\b|\blife cost\b|\bsacrifice.*life\b|\bpay life\b", re.I),
    "on_weapon_swap": re.compile(r"\bweapon swap\b|\bswap weapon\b|\bweapon set\b", re.I),
    "on_minion_death": re.compile(r"\bwhen a minion dies\b|\bminion death\b|\bminions die\b", re.I),
    "on_charge_consume": re.compile(r"\bconsume[s]? (?:a |an )?(?:frenzy|power|endurance) charge\b|\bexpending.*charge\b|\bper (?:frenzy|power|endurance) charge (?:consumed|expended|spent)", re.I),
    "on_proj_chain_fork_pierce": re.compile(r"\bchain\b|\bfork\b|\bpierce\b|\bprojectile[s]? return\b", re.I),
    "on_stun": re.compile(r"\bheavy stun\b|\bwhen you stun\b|\bstunned enemies\b", re.I),
    "on_armour_break": re.compile(r"\barmour break\b|\bbroken armour\b|\bbreak armour\b", re.I),
    "while_moving": re.compile(r"\bwhile moving\b|\bsprinting\b|\bwhile stationary\b", re.I),
    "on_low_life_es": re.compile(r"\bon low life\b|\bon full life\b|\bon full energy shield\b|\blow energy shield\b", re.I),
}

RESOURCE_PATTERNS: dict[str, re.Pattern[str]] = {
    "frenzy_charge": re.compile(r"\bfrenzy charge", re.I),
    "power_charge": re.compile(r"\bpower charge", re.I),
    "endurance_charge": re.compile(r"\bendurance charge", re.I),
    "meta_energy": re.compile(r"\benergy\b.*\btrigger|\bgenerates? energy\b|\bcentienergy\b|\bmaximum energy\b|\bmeta\b", re.I),
    "spirit": re.compile(r"\bspirit\b", re.I),
    "rage": re.compile(r"\brage\b", re.I),
    "mana": re.compile(r"\bmana\b", re.I),
    "life": re.compile(r"\blife\b", re.I),
    "energy_shield": re.compile(r"\benergy shield\b", re.I),
    "corpse": re.compile(r"\bcorpse", re.I),
    "remnant": re.compile(r"\bremnant", re.I),
    "combo": re.compile(r"\bcombo\b", re.I),
    "tailwind": re.compile(r"\btailwind\b", re.I),
    "shock": re.compile(r"\bshock(?:ed|ing|s)?\b", re.I),
    "freeze": re.compile(r"\bfreez(?:e|ing)\b|\bfrozen\b", re.I),
    "ignite": re.compile(r"\bignit(?:e|ed|ing|es)\b|\bflammability\b", re.I),
    "electrocute": re.compile(r"\belectrocut", re.I),
    "poison": re.compile(r"\bpoison", re.I),
    "bleed": re.compile(r"\bbleed(?:ing)?\b", re.I),
    "armour_break": re.compile(r"\barmour break\b|\bbroken armour\b|\bbreak\b.*\barmour\b", re.I),
    "exposure": re.compile(r"\bexposure\b", re.I),
    "wither": re.compile(r"\bwither", re.I),
    "mark": re.compile(r"\bmark(?:ed|ing|s)?\b", re.I),
    "curse": re.compile(r"\bcurse(?:d|s)?\b", re.I),
    "infused_element": re.compile(r"\binfus(?:e|ed|ion)\b", re.I),
}

GAIN_VERB_RE = re.compile(r"\b(?:gain|grants?|generate|inflict|apply|applies|create|creates|trigger|recover|restore|leech|summon|raise)\b", re.I)
CONSUME_VERB_RE = re.compile(r"\b(?:consume|consumes|spend|spends|expend|expends|remove|removes|sacrifice|sacrifices|require|requires|while you have|per .* charge|detonate)\b", re.I)

SCALING_PATTERNS: dict[str, re.Pattern[str]] = {
    "mana_scaling": re.compile(r"\bper \d+ maximum mana\b|\bof maximum mana\b|\bmana costs?\b.*\bdamage\b|\bequal to .* maximum mana\b|\bmind over matter\b|\barchmage\b", re.I),
    "es_scaling": re.compile(r"\bof maximum energy shield\b|\bper \d+ energy shield\b|\bequal to .* energy shield\b|\benergy shield\b.*\b(?:damage|life|mana)\b", re.I),
    "life_scaling": re.compile(r"\bof maximum life\b|\bper \d+ maximum life\b|\bequal to .* maximum life\b|\blife\b.*\bas extra\b", re.I),
    "int_stacking": re.compile(r"\bper \d+ intelligence\b|\bof intelligence\b|\bintelligence\b.*\bdamage\b", re.I),
    "dex_stacking": re.compile(r"\bper \d+ dexterity\b|\bof dexterity\b|\bdexterity\b.*\b(?:damage|speed|accuracy|crit)\b", re.I),
    "str_stacking": re.compile(r"\bper \d+ strength\b|\bof strength\b|\bstrength\b.*\bdamage\b", re.I),
    "spirit_scaling": re.compile(r"\bper \d+ spirit\b|\bof (?:maximum )?spirit\b|\breserved spirit\b|\bunreserved spirit\b|\bspirit reservation\b", re.I),
    "evasion_scaling": re.compile(r"\bper \d+ evasion\b|\bof evasion rating\b|\bevasion\b.*\b(?:damage|armour|deflect|energy shield)\b", re.I),
    "armour_scaling": re.compile(r"\bper \d+ armour\b|\bof armour\b|\barmour also applies\b", re.I),
    "block_scaling": re.compile(r"\bblock chance\b|\bwhen you block\b", re.I),
    "charge_scaling": re.compile(r"\bper (?:frenzy|power|endurance) charge\b|\bmaximum (?:frenzy|power|endurance) charges?\b", re.I),
    "crit_scaling": re.compile(r"\bcritical (?:hit )?chance\b|\bcritical damage bonus\b", re.I),
    "projectile_scaling": re.compile(r"\badditional (?:arrow|projectile)\b|\bfires? \d+ additional\b|\bsurpassing chance\b|\bprojectile\b", re.I),
    "minion_scaling": re.compile(r"\bminion[s]?\b|\bcompanion\b|\bspectre\b", re.I),
    "ailment_magnitude": re.compile(r"\bmagnitude of\b|\baggravated\b|\bcontributes? to .* magnitude\b|\ball damage.*can (?:ignite|shock|freeze|poison|bleed)", re.I),
    "damage_as_extra": re.compile(r"\bgain \d+% of .* damage as extra\b|\bas extra .* damage\b", re.I),
    "damage_conversion": re.compile(r"\bconverted to\b|\bdamage conversion\b", re.I),
    "damage_taken_as": re.compile(r"\bdamage taken from hits as\b|\btaken as .* damage\b|\bdamage is taken from (?:mana|energy shield) before life\b", re.I),
}

RULE_BENDER_PATTERNS: dict[str, re.Pattern[str]] = {
    "lucky": re.compile(r"\bis lucky\b|\bare lucky\b", re.I),
    "inevitable_crit": re.compile(r"\binevitable\b|\breroll(?:s|ed)? critical\b", re.I),
    "zero_cooldown_or_bypass": re.compile(r"\bno cooldown\b|\bcooldown recovery\b|\bby consuming .* instead of cooldown\b|\bbypass cooldown\b|\badditional use", re.I),
    "always_crit_or_ailment": re.compile(r"\balways (?:crit|ignite|shock|freeze|bleed|poison)\b|\bguaranteed critical\b|\bnever deal critical\b", re.I),
    "inverted_downside": re.compile(r"\binstead of\b|\bapplied to .* instead\b|\bcannot\b.*\binstead\b|\badversely\b|\bchaos damage does not bypass\b|\bimmune to chaos\b", re.I),
    "no_cap_or_max_res_shift": re.compile(r"\bmaximum .* resistance\b|\bunlimited\b|\badditional .* at the same time\b|\bcan apply an additional\b|\bmaximum stacks\b|\bmaximum .* charges\b", re.I),
    "double_count_or_extra_trigger": re.compile(r"\btwice\b|\btriggers? socketed\b|\btriggered\b|\badditional time\b|\bsurpassing chance\b|\becho\b", re.I),
    "free_cast_or_cost_conversion": re.compile(r"\bno mana cost\b|\bcosts? life instead of mana\b|\bblood magic\b|\breservation efficiency\b|\benergy shield instead of mana\b", re.I),
    "ignore_resistance": re.compile(r"\bignore[s]? .* resistance|\bpenetration\b|\btreats? enemy .* resistance as\b", re.I),
    "share_to_allies_minions": re.compile(r"\ballies in your presence\b|\bapplies to your minions\b|\bgranted to allies\b|\bshare\b.*\bcharges\b", re.I),
    "weapon_swap_tech": re.compile(r"\bweapon set\b|\bweapon swap\b", re.I),
}

_CLAUSE_SPLIT_RE = re.compile(
    r"\s*;\s*|\s+(?=(?:when|whenever|if|while|after|before|until|instead of|for each)\b)",
    re.I,
)

# Imperative ailment verb applied to an enemy ("Poison an Enemy when ...", "Shock nearby Enemies"): an effect
# even without gain/inflict wording. Kept narrow (verb + enemy object) so "Enemies you Poison" never matches.
_AILMENT_VERB_EFFECT_RE = re.compile(
    r"\b(?:poison|ignite|shock|freeze|electrocute|chill)s?\s+(?:an?\s+|the\s+|nearby\s+|all\s+)?(?:enem(?:y|ies)|targets?)\b",
    re.I,
)

_CONDITION_CLAUSE_RE = re.compile(r"(?:when|whenever|if|while|after|before|until|for each)\b", re.I)

# Tags so universal they only carry weight if paired with scaling/trigger mechanics
HIGH_FREQ_RESOURCES = {"life", "mana", "energy_shield"}

_AILMENT_TAGS = ("shock", "freeze", "ignite", "electrocute", "bleed", "poison")


def _split_clauses(line: str) -> list[tuple[str, bool]]:
    """Split a modifier line into (clause, is_condition) parts.

    Handles both trailing conditions ("Gain X when you Y") and leading ones ("While you have X, gain Y").
    """
    out: list[tuple[str, bool]] = []
    for clause in [c.strip() for c in _CLAUSE_SPLIT_RE.split(line) if c.strip()] or [line.strip()]:
        if _CONDITION_CLAUSE_RE.match(clause):
            cond, sep, rest = clause.partition(",")
            out.append((cond.strip(), True))
            if sep and rest.strip():
                out.append((rest.strip(), False))
        else:
            out.append((clause, False))
    return out


def _clause_effect_outputs(clause: str) -> set[str]:
    """Resources an effect clause actively produces (gain/inflict/chance to ...)."""
    out: set[str] = set()
    has_gain = (
        bool(GAIN_VERB_RE.search(clause))
        or bool(re.search(r"chance to|causes|inflicts?", clause, re.I))
        or bool(_AILMENT_VERB_EFFECT_RE.search(clause))
    )
    if not has_gain:
        return out
    for res, pat in RESOURCE_PATTERNS.items():
        if res in ("spirit",) or not pat.search(clause):
            continue
        if res == "meta_energy":
            if re.search(r"gain[s]? .*energy|generates? .*energy|centienergy|energy gained|energy generated", clause, re.I):
                out.add(res)
            continue
        out.add(res)
    return out


def _clause_inputs(clause: str, is_condition: bool) -> set[str]:
    """Resources a clause requires/consumes (conditions, consume verbs, per-charge scalers)."""
    inp: set[str] = set()
    if not (is_condition or CONSUME_VERB_RE.search(clause)):
        return inp
    for res, pat in RESOURCE_PATTERNS.items():
        if res in ("spirit",) or not pat.search(clause):
            continue
        if res == "meta_energy":
            if re.search(r"triggers? socketed|at maximum energy|trigger.*energy|consumes? .*energy", clause, re.I):
                inp.add(res)
            continue
        inp.add(res)
    return inp


def extract_causal_pairs(text: str, is_active_skill: bool = False) -> set[tuple[str, str]]:
    """Directional (input -> output) resource pairs stated by the same modifier line.

    "Gain a Frenzy Charge when you Poison an Enemy" yields ("poison", "frenzy_charge") but never
    the reverse. A stat line that merely scales a state ("increased Effect of Mark Skills") or grants
    a flat stat ("+30 to Spirit") produces no pair, so it cannot close a feedback loop. Active skills
    are one player action, so their inputs (consumed charges, required states) may feed any output
    the skill produces anywhere in its text.
    """
    pairs: set[tuple[str, str]] = set()
    all_in: set[str] = set()
    all_out: set[str] = set()
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        line_in: set[str] = set()
        line_out: set[str] = set()
        for clause, is_cond in _split_clauses(ln):
            line_in |= _clause_inputs(clause, is_cond)
            if not is_cond:
                line_out |= _clause_effect_outputs(clause)
        for i in line_in:
            for o in line_out:
                if i != o:
                    pairs.add((i, o))
        all_in |= line_in
        all_out |= line_out
    if is_active_skill:
        for i in all_in:
            for o in all_out:
                if i != o:
                    pairs.add((i, o))
    return pairs


def _entity_full_text(conn: sqlite3.Connection, entity_key: str) -> tuple[str, bool]:
    """Full source text for a mechanic node key (unique:/passive:/gem:) and whether it is an active skill."""
    kind, _, ident = entity_key.partition(":")
    try:
        if kind == "unique":
            r = conn.execute("SELECT mods_text FROM uniques WHERE id = ?", (ident,)).fetchone()
            return ((r[0] or "") if r else "", False)
        if kind == "passive":
            r = conn.execute("SELECT stats_text FROM passives WHERE id = ?", (ident,)).fetchone()
            return ((r[0] or "") if r else "", False)
        if kind == "gem":
            r = conn.execute(
                "SELECT gem_type, description, stats_text FROM gems WHERE id = ?", (ident,)
            ).fetchone()
            if not r:
                return "", False
            return (f"{r[1] or ''}\n{r[2] or ''}", str(r[0] or "").lower() != "support")
    except sqlite3.Error:
        pass
    return "", False


def extract_mechanics(
    text: str,
    tags: list[str] | None = None,
    skill_types: list[str] | None = None,
) -> dict[str, list[str]]:
    """Extract normalized mechanical primitives from PoE2 item/passive/gem text."""
    blob = text or ""
    if tags:
        blob += "\n" + " ".join(tags)
    if skill_types:
        blob += "\n" + " ".join(skill_types)

    triggers: set[str] = set()
    generates: set[str] = set()
    consumes: set[str] = set()
    conversions: set[str] = set()
    scaling_axes: set[str] = set()
    rule_benders: set[str] = set()

    for key, pat in TRIGGER_PATTERNS.items():
        if pat.search(blob):
            triggers.add(key)

    lines = [ln.strip() for ln in blob.splitlines() if ln.strip()]
    for ln in lines:
        for clause, is_cond in _split_clauses(ln):
            if is_cond:
                # "...when you Poison", "while you have a Frenzy Charge": the state is a precondition
                # (input) of this line, never something the line produces.
                for res, pat in RESOURCE_PATTERNS.items():
                    if res not in ("meta_energy", "spirit") and pat.search(clause):
                        consumes.add(res)
                continue
            has_gain = bool(GAIN_VERB_RE.search(clause))
            has_cons = bool(CONSUME_VERB_RE.search(clause))
            for res, pat in RESOURCE_PATTERNS.items():
                if not pat.search(clause):
                    continue
                if res == "meta_energy":
                    if re.search(r"gain[s]? .*energy|generates? .*energy|centienergy|energy gained|energy generated", clause, re.I):
                        generates.add("meta_energy")
                    if re.search(r"triggers? socketed|at maximum energy|trigger.*energy|consumes? .*energy", clause, re.I):
                        consumes.add("meta_energy")
                    continue
                if res == "spirit":
                    if re.search(r"\+\(?\d+.*to spirit|\bgrant[s]? \d+ spirit|\bgain .* spirit|\bmore spirit|\bincreased spirit\b", clause, re.I):
                        generates.add("spirit")
                    if re.search(r"\bper \d+ spirit|\bof (?:maximum )?(?:unreserved )?spirit\b|\bspirit reservation\b", clause, re.I):
                        consumes.add("spirit")
                    continue
                if has_gain and not (res in HIGH_FREQ_RESOURCES and not re.search(r"gain|recover|restore|leech|on kill|on hit|on block", clause, re.I)):
                    generates.add(res)
                if has_cons or re.search(r"\bcost[s]?\b|\breserv", clause, re.I):
                    consumes.add(res)
                # Non-generic combat states mentioned in skill/unique text act as implicit producers or synergies
                if not has_gain and not has_cons and res not in HIGH_FREQ_RESOURCES:
                    if re.search(r"chance to|causes|deals? .* damage|inflicts?", clause, re.I):
                        generates.add(res)
                    elif re.search(r"against|enemies|bonus|more|increased", clause, re.I):
                        consumes.add(res)

    for ax, pat in SCALING_PATTERNS.items():
        if pat.search(blob):
            if ax in ("damage_as_extra", "damage_conversion", "damage_taken_as"):
                conversions.add(ax)
            scaling_axes.add(ax)

    for rb, pat in RULE_BENDER_PATTERNS.items():
        if pat.search(blob):
            rule_benders.add(rb)

    # Trigger gems & meta gems inherently consume meta_energy and act as extra triggers
    st_set = {s.lower() for s in (skill_types or [])}
    tag_set = {t.lower() for t in (tags or [])}
    if "meta" in st_set or "meta" in tag_set:
        rule_benders.add("double_count_or_extra_trigger")
        consumes.add("meta_energy")
    if "generatesenergy" in st_set:
        generates.add("meta_energy")

    return {
        "triggers": sorted(triggers),
        "generates": sorted(generates),
        "consumes": sorted(consumes),
        "conversions": sorted(conversions),
        "scaling_axes": sorted(scaling_axes),
        "rule_benders": sorted(rule_benders),
    }


def _has_interesting_mechanics(mech: dict[str, list[str]]) -> bool:
    non_trivial_gen = [g for g in mech["generates"] if g not in HIGH_FREQ_RESOURCES]
    non_trivial_con = [c for c in mech["consumes"] if c not in HIGH_FREQ_RESOURCES]
    return bool(
        mech["triggers"]
        or non_trivial_gen
        or non_trivial_con
        or mech["conversions"]
        or mech["scaling_axes"]
        or mech["rule_benders"]
    )


def build_interaction_graph(conn: sqlite3.Connection) -> tuple[int, int]:
    """Populate mechanic_nodes and mechanic_edges from all indexed PoE2 entities."""
    cur = conn.cursor()
    cur.execute("DELETE FROM mechanic_nodes")
    cur.execute("DELETE FROM mechanic_edges")

    nodes: list[dict[str, Any]] = []

    # 1. Uniques
    for r in conn.execute("SELECT id, name, base_type, slot, mods_text FROM uniques").fetchall():
        mech = extract_mechanics(r["mods_text"])
        if not _has_interesting_mechanics(mech):
            continue
        nodes.append(
            {
                "entity_key": f"unique:{r['id']}",
                "entity_type": "unique",
                "name": r["name"],
                "slot_or_asc": r["slot"] or r["base_type"],
                "mech": mech,
                "summary": " | ".join(m for m in r["mods_text"].splitlines() if m)[:280],
            }
        )

    # 2. Passives: Keystones, Ascendancies, and mechanically interesting Notables
    for r in conn.execute(
        "SELECT id, name, node_type, ascendancy, is_keystone, is_notable, stats_text FROM passives WHERE stats_text != ''"
    ).fetchall():
        is_asc = bool(r["ascendancy"])
        if not (r["is_keystone"] or is_asc or r["is_notable"]):
            continue
        mech = extract_mechanics(r["stats_text"])
        if not (r["is_keystone"] or is_asc or _notable_matters(mech)):
            continue
        etype = "keystone" if r["is_keystone"] else ("ascendancy" if is_asc else "notable")
        nodes.append(
            {
                "entity_key": f"passive:{r['id']}",
                "entity_type": etype,
                "name": r["name"],
                "slot_or_asc": r["ascendancy"] or r["node_type"],
                "mech": mech,
                "summary": " | ".join(r["stats_text"].splitlines())[:260],
            }
        )

    # 3. Gems (Active, Meta, Buff/Spirit, and mechanically interesting Supports)
    gem_cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    avail_filter = " AND availability != 'retired_or_unavailable'" if "availability" in gem_cols else ""
    for r in conn.execute(
        f"""
        SELECT id, name, gem_type, tag_string, tags_json, skill_types_json, description, stats_text
        FROM gems WHERE unique_triggered = 0{avail_filter}
        """
    ).fetchall():
        tags = json.loads(r["tags_json"])
        stypes = json.loads(r["skill_types_json"])
        blob = f"{r['name']}\n{r['tag_string']}\n{r['description']}\n{r['stats_text']}"
        mech = extract_mechanics(blob, tags=tags, skill_types=stypes)
        is_support = r["gem_type"].lower() == "support"
        if is_support and not (mech["triggers"] or mech["rule_benders"] or mech["scaling_axes"] or any(g not in HIGH_FREQ_RESOURCES for g in mech["generates"] + mech["consumes"])):
            continue
        if not is_support and not _has_interesting_mechanics(mech):
            continue
        nodes.append(
            {
                "entity_key": f"gem:{r['id']}",
                "entity_type": "support" if is_support else "skill",
                "name": r["name"],
                "slot_or_asc": r["gem_type"],
                "mech": mech,
                "summary": (r["description"] or r["tag_string"])[:260],
            }
        )

    # Compute tag frequencies for IDF weighting
    tag_freq: dict[str, int] = defaultdict(int)
    for n in nodes:
        m = n["mech"]
        all_tags = set(m["triggers"] + m["generates"] + m["consumes"] + m["scaling_axes"] + m["rule_benders"])
        for t in all_tags:
            tag_freq[t] += 1

    for n in nodes:
        m = n["mech"]
        cur.execute(
            "INSERT INTO mechanic_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                n["entity_key"],
                n["entity_type"],
                n["name"],
                n["slot_or_asc"],
                json.dumps(m["triggers"]),
                json.dumps(m["generates"]),
                json.dumps(m["consumes"]),
                json.dumps(m["conversions"]),
                json.dumps(m["scaling_axes"]),
                json.dumps(m["rule_benders"]),
                n["summary"],
            ),
        )

    # Build directed producer->consumer and trigger->state edges (skip ultra-high-freq generic nodes)
    producers_by_tag: dict[str, list[dict[str, Any]]] = defaultdict(list)
    consumers_by_tag: dict[str, list[dict[str, Any]]] = defaultdict(list)

    trigger_to_state = {
        "on_shock": "shock",
        "on_freeze": "freeze",
        "on_ignite": "ignite",
        "on_electrocute": "electrocute",
        "on_bleed": "bleed",
        "on_poison": "poison",
        "on_armour_break": "armour_break",
        "on_charge_consume": "frenzy_charge",
    }

    for n in nodes:
        m = n["mech"]
        for g in m["generates"]:
            if g not in HIGH_FREQ_RESOURCES:
                producers_by_tag[g].append(n)
        for c in m["consumes"]:
            if c not in HIGH_FREQ_RESOURCES:
                consumers_by_tag[c].append(n)
        for tr in m["triggers"]:
            mapped = trigger_to_state.get(tr)
            if mapped:
                consumers_by_tag[mapped].append(n)
            if tr == "on_charge_consume":
                consumers_by_tag["power_charge"].append(n)
                consumers_by_tag["endurance_charge"].append(n)
            if tr == "on_ailment":
                for ail in ("shock", "freeze", "ignite", "electrocute", "bleed", "poison"):
                    consumers_by_tag[ail].append(n)

    edges_batch: list[tuple[str, str, str, str, float]] = []
    seen_edges: set[tuple[str, str, str, str]] = set()
    max_bucket = 45  # keep edge table crisp & high-signal

    for tag, prod_list in producers_by_tag.items():
        cons_list = consumers_by_tag.get(tag, [])
        if not prod_list or not cons_list:
            continue
        idf = 1.0 / math.log(2.0 + tag_freq.get(tag, 1))
        # Prioritize rule-benders / uniques / keystones / ascendancies / meta gems in large buckets
        prio = lambda x: (
            len(x["mech"]["rule_benders"]) * 3
            + (2 if x["entity_type"] in ("unique", "keystone", "ascendancy") else 1 if x["entity_type"] == "skill" else 0)
        )
        p_top = sorted(prod_list, key=prio, reverse=True)[:max_bucket]
        c_top = sorted(cons_list, key=prio, reverse=True)[:max_bucket]
        for p in p_top:
            for c in c_top:
                if p["entity_key"] == c["entity_key"]:
                    continue
                rel = "feeds"
                ek = (p["entity_key"], c["entity_key"], rel, tag)
                if ek in seen_edges:
                    continue
                seen_edges.add(ek)
                w = round((2.0 + 0.4 * len(p["mech"]["rule_benders"]) + 0.4 * len(c["mech"]["rule_benders"])) * (1.0 + idf), 3)
                edges_batch.append((p["entity_key"], c["entity_key"], rel, tag, w))

    cur.executemany("INSERT INTO mechanic_edges VALUES (?, ?, ?, ?, ?)", edges_batch)
    conn.commit()
    return len(nodes), len(edges_batch)


def _notable_matters(mech: dict[str, list[str]]) -> bool:
    return bool(mech["rule_benders"] or mech["triggers"] or mech["scaling_axes"] or any(g not in HIGH_FREQ_RESOURCES for g in mech["generates"]))


def _class_passives(conn: sqlite3.Connection, class_name: str | None) -> dict[str, tuple[str, str]]:
    """Entity key -> (name, stats text) of the passives that read differently for this class or ascendancy."""
    keys = _class_variant_keys(conn, class_name)
    out: dict[str, tuple[str, str]] = {}
    query = "SELECT id, name, stats_text, options_json FROM passives WHERE options_json IS NOT NULL AND (is_notable OR ascendancy != '')"
    for r in conn.execute(query) if keys else ():
        own = _class_variant(json.loads(r["options_json"]), keys)
        if own:
            name, text = own[1].get("name") or r["name"], "\n".join(own[1].get("stats") or [])
            if (name, text) != (r["name"], r["stats_text"]):
                out[f"passive:{r['id']}"] = (name, text)
    return out


def _load_all_mechanic_nodes(
    conn: sqlite3.Connection, class_name: str | None = None
) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    """The mechanic graph, with passives as this class sees them."""
    rows = conn.execute("SELECT * FROM mechanic_nodes").fetchall()
    nodes: dict[str, dict[str, Any]] = {}
    tag_freq: dict[str, int] = defaultdict(int)
    for r in rows:
        item = {
            "entity_key": r["entity_key"],
            "entity_type": r["entity_type"],
            "name": r["name"],
            "slot_or_asc": r["slot_or_asc"],
            "triggers": json.loads(r["triggers_json"]),
            "generates": json.loads(r["generates_json"]),
            "consumes": json.loads(r["consumes_json"]),
            "conversions": json.loads(r["conversions_json"]),
            "scaling_axes": json.loads(r["scaling_axes_json"]),
            "rule_benders": json.loads(r["rule_benders_json"]),
            "summary": r["summary"],
        }
        nodes[item["entity_key"]] = item
        for t in set(item["triggers"] + item["generates"] + item["consumes"] + item["scaling_axes"] + item["rule_benders"]):
            tag_freq[t] += 1
    weights = {t: 1.0 / math.log(2.0 + cnt) for t, cnt in tag_freq.items()}
    for key, (name, text) in _class_passives(conn, class_name).items():
        mech = extract_mechanics(text)
        if key in nodes or _notable_matters(mech):
            known = nodes.get(key) or {"entity_key": key, "entity_type": "notable", "slot_or_asc": "Notable"}
            nodes[key] = {**known, "name": name, "summary": " | ".join(text.splitlines())[:260], **mech}
    return nodes, weights


def _class_allowed_ascendancies(conn: sqlite3.Connection, class_name: str | None) -> set[str] | None:
    if not class_name:
        return None
    ov = get_class_overview(conn, class_name)
    if "class" not in ov:
        return None
    if ov.get("selected_ascendancy"):
        return {ov["selected_ascendancy"].lower()}
    return {a["name"].lower() for a in ov["class"]["ascendancies"]}


ENTITY_TYPES = ("unique", "keystone", "ascendancy", "notable", "skill", "support")

# Skill tags that say nothing about what a skill combines with.
_GENERIC_SKILL_TAGS = frozenset(
    "grants_active_skill area attack duration intelligence buff dexterity persistent spell strength trigger repeatable "
    "sustained channelling payoff conditional nova travel stages command merging active_blocking link".split()
)
_BROAD_SKILL_TAGS = frozenset("physical fire cold lightning chaos melee projectile minion strike slam sword wind chaining".split())
# States a skill causes or profits from that are not gem tags. Wet plants are Overgrown; Drenching makes them Wet.
_SKILL_STATES = {
    "wet/overgrown": re.compile(r"(?<![a-z])(?:wet|drench(?:ed|es|ing)?|overgrow(?:n|s|th)?)(?![a-z])", re.I),
    "fissure": re.compile(r"(?<![a-z])fissures?(?![a-z])", re.I),
}


def _like_contains(text: str) -> str:
    """A LIKE pattern for `text` anywhere, with % and _ taken literally. Use with ESCAPE '\\'."""
    return "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"


def _skill_seeds(conn: sqlite3.Connection, query: str) -> list[sqlite3.Row]:
    """Active skills named by the query: exact matches, else names containing it."""
    sql = (
        "SELECT id, name, gem_type, tag_string, tags_json, skill_types_json, description, stats_text FROM gems "
        "WHERE gem_type != 'Support' AND unique_triggered = 0 AND availability != 'retired_or_unavailable' AND LOWER(name) "
    )
    rows = conn.execute(sql + "= ?", (query,)).fetchall()
    return rows or conn.execute(sql + "LIKE ? ESCAPE '\\' ORDER BY name LIMIT 3", (_like_contains(query),)).fetchall()


def _skill_theme_matches(conn: sqlite3.Connection, skills: list[sqlite3.Row], class_name: str | None = None) -> dict[str, tuple[dict[str, Any], float, list[str]]]:
    """Supports, skills, uniques and passives whose text names a tag or state of these skills (e.g. Plant, Overgrown).

    The mechanic graph tracks charges, ailments and scaling only, so it leaves out skills that have none of those.
    """
    themes: dict[str, re.Pattern[str]] = {}
    for s in skills:
        for tag in json.loads(s["tags_json"]):
            if tag not in _GENERIC_SKILL_TAGS:
                themes[tag] = re.compile(rf"(?<![a-z]){re.escape(tag)}s?(?![a-z])", re.I)
        text = f"{s['description']}\n{s['stats_text']}"
        themes.update({state: pat for state, pat in _SKILL_STATES.items() if pat.search(text)})
    if not themes:
        return {}

    entities: list[tuple[dict[str, Any], str]] = []

    def add(key: str, etype: str, name: str, slot: str, text: str, summary: str) -> None:
        blank: dict[str, Any] = {k: [] for k in ("triggers", "generates", "consumes", "conversions", "scaling_axes", "rule_benders")}
        entities.append(({"entity_key": key, "entity_type": etype, "name": name, "slot_or_asc": slot, "summary": summary[:280], **blank}, text))

    for u in conn.execute("SELECT id, name, base_type, slot, mods_text FROM uniques"):
        add(f"unique:{u['id']}", "unique", u["name"], u["slot"] or u["base_type"], u["mods_text"], " | ".join(u["mods_text"].splitlines()))
    own = _class_passives(conn, class_name)
    for n in conn.execute(
        "SELECT id, name, node_type, ascendancy, is_keystone, stats_text FROM passives "
        "WHERE stats_text != '' AND (is_keystone OR is_notable OR ascendancy != '')"
    ):
        etype = "keystone" if n["is_keystone"] else "ascendancy" if n["ascendancy"] else "notable"
        name, text = own.get(f"passive:{n['id']}", (n["name"], n["stats_text"]))
        add(f"passive:{n['id']}", etype, name, n["ascendancy"] or n["node_type"], text, " | ".join(text.splitlines()))
    for g in conn.execute(
        "SELECT id, name, gem_type, description, stats_text FROM gems WHERE unique_triggered = 0 AND availability != 'retired_or_unavailable'"
    ):
        etype = "support" if g["gem_type"].lower() == "support" else "skill"
        add(f"gem:{g['id']}", etype, g["name"], g["gem_type"], f"{g['description']}\n{g['stats_text']}", g["description"])

    matches: dict[str, tuple[dict[str, Any], float, list[str]]] = {}
    for theme, pat in themes.items():
        # Every fire skill mentions fire, so a broad tag only links to things that modify skills.
        hits = [e for e, text in entities if pat.search(text) and not (theme in _BROAD_SKILL_TAGS and e["entity_type"] == "skill")]
        weight = 9.0 / math.log(2.0 + len(hits)) if theme not in _BROAD_SKILL_TAGS else 3.0 / math.log(2.0 + len(hits))
        for e in hits:
            _, score, reasons = matches.get(e["entity_key"], (e, 0.0, []))
            matches[e["entity_key"]] = (e, score + weight, [*reasons, f"Affects or mentions {theme}"])
    return matches


def find_synergies(
    conn: sqlite3.Connection,
    query: str,
    class_name: str | None = None,
    entity_types: list[str] | None = None,
    seed_tags: dict[str, list[str]] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Find uniques, keystones, ascendancies, and gems that synergize with a skill/item/mechanic."""
    if not re.search(r"[a-z0-9]", query or "", re.I) and not seed_tags:
        raise ValueError("query must name a skill, item, passive or mechanic.")
    if limit < 1:
        raise ValueError("limit must be at least 1.")
    # "passive" is what most people call notables and keystones together.
    entity_types = list(dict.fromkeys(x for t in entity_types or [] for x in (("notable", "keystone") if str(t).lower().rstrip("s") == "passive" else (t,)))) or None
    unknown = sorted({str(t) for t in entity_types or []} - {t for t in entity_types or [] if str(t).lower() in ENTITY_TYPES})
    if unknown:
        raise ValueError(f"Unknown entity_types: {', '.join(unknown)}. Use {', '.join(ENTITY_TYPES)}.")
    nodes, tag_weights = _load_all_mechanic_nodes(conn, class_name)
    allowed_asc = _class_allowed_ascendancies(conn, class_name)

    q_lower = (query or "").strip().lower()
    q_words = q_lower.replace("_", " ")
    seed_nodes = [n for n in nodes.values() if q_lower and (q_lower in n["name"].lower() or q_words in n["name"].lower())]
    seed_mech = extract_mechanics(q_words)
    if not seed_nodes and q_lower:
        # Also search full text in gems/uniques/passives for exact name match
        for tbl, prefix in (("uniques", "unique"), ("gems", "gem"), ("passives", "passive")):
            row = conn.execute(f"SELECT id, name FROM {tbl} WHERE LOWER(name) LIKE ? ESCAPE '\\' LIMIT 3", (_like_contains(q_words),)).fetchall()
            for r in row:
                k = f"{prefix}:{r['id']}"
                if k in nodes:
                    seed_nodes.append(nodes[k])

    skills = _skill_seeds(conn, q_words) if q_words else []
    for s in skills:
        if not any(sn["entity_key"] == f"gem:{s['id']}" for sn in seed_nodes):
            blob = f"{s['name']}\n{s['tag_string']}\n{s['description']}\n{s['stats_text']}"
            mech = extract_mechanics(blob, tags=json.loads(s["tags_json"]), skill_types=json.loads(s["skill_types_json"]))
            seed_nodes.append({"entity_key": f"gem:{s['id']}", "entity_type": "skill", "name": s["name"], **mech})
    themed = _skill_theme_matches(conn, skills, class_name)

    target_triggers = set(seed_mech["triggers"])
    target_gen = set(seed_mech["generates"]) - HIGH_FREQ_RESOURCES
    target_con = set(seed_mech["consumes"]) - HIGH_FREQ_RESOURCES
    target_axes = set(seed_mech["scaling_axes"])
    target_rb = set(seed_mech["rule_benders"])

    if seed_tags:
        target_triggers.update(seed_tags.get("triggers", []))
        target_gen.update(g for g in seed_tags.get("generates", []) if g not in HIGH_FREQ_RESOURCES)
        target_con.update(c for c in seed_tags.get("consumes", []) if c not in HIGH_FREQ_RESOURCES)
        target_axes.update(seed_tags.get("scaling_axes", []))
        target_rb.update(seed_tags.get("rule_benders", []))

    # Match raw tag names in query (e.g. "frenzy_charge", "projectile_scaling")
    q_tokens = set(re.findall(r"[a-z0-9_]+", q_lower))
    for tok in q_tokens:
        if tok in TRIGGER_PATTERNS:
            target_triggers.add(tok)
        if tok in RESOURCE_PATTERNS and tok not in HIGH_FREQ_RESOURCES:
            target_gen.add(tok)
            target_con.add(tok)
        if tok in SCALING_PATTERNS:
            target_axes.add(tok)
        if tok in RULE_BENDER_PATTERNS:
            target_rb.add(tok)

    for sn in seed_nodes:
        target_triggers.update(sn["triggers"])
        target_gen.update(g for g in sn["generates"] if g not in HIGH_FREQ_RESOURCES)
        target_con.update(c for c in sn["consumes"] if c not in HIGH_FREQ_RESOURCES)
        target_axes.update(sn["scaling_axes"])
        target_rb.update(sn["rule_benders"])

    seed_keys = {sn["entity_key"] for sn in seed_nodes}
    allowed_types = {t.lower() for t in entity_types} if entity_types else None
    scored: list[dict[str, Any]] = []

    for n in [*nodes.values(), *(e for key, (e, _, _) in themed.items() if key not in nodes)]:
        if n["entity_key"] in seed_keys:
            continue
        if allowed_types and n["entity_type"].lower() not in allowed_types:
            continue
        if allowed_asc is not None and n["entity_type"] == "ascendancy":
            if n["slot_or_asc"].lower() not in allowed_asc:
                continue

        _, score, theme_reasons = themed.get(n["entity_key"], (n, 0.0, []))
        reasons: list[str] = list(theme_reasons)

        # Producer -> Consumer / Consumer -> Producer cross-links
        for g in target_gen:
            if g in n["consumes"] or f"on_{g}" in n["triggers"]:
                w = 3.2 * (1.0 + tag_weights.get(g, 0.3))
                score += w
                reasons.append(f"Consumes/triggers on {g}")
        for c in target_con:
            if c in n["generates"]:
                w = 3.2 * (1.0 + tag_weights.get(c, 0.3))
                score += w
                reasons.append(f"Generates {c}")

        # Shared triggers, scaling axes, rule benders
        for tr in target_triggers.intersection(n["triggers"]):
            w = 2.0 * (1.0 + tag_weights.get(tr, 0.3))
            score += w
            reasons.append(f"Shared trigger: {tr}")
        for ax in target_axes.intersection(n["scaling_axes"]):
            w = 2.2 * (1.0 + tag_weights.get(ax, 0.3))
            score += w
            reasons.append(f"Shared scaling axis: {ax}")
        for rb in target_rb.intersection(n["rule_benders"]):
            score += 1.5
            reasons.append(f"Rule-bender match: {rb}")

        # Direct text mention of query tokens
        if q_lower and (q_lower in n["summary"].lower()):
            score += 2.5
            reasons.append(f"Directly references '{query}'")

        if score <= 0:
            continue

        # Bonus for high-leverage entity types & rule-benders
        if n["entity_type"] in ("unique", "keystone", "ascendancy"):
            score += 0.6
        score += 0.5 * len(n["rule_benders"])

        scored.append(
            {
                "entity_key": n["entity_key"],
                "type": n["entity_type"],
                "name": n["name"],
                "slot_or_asc": n["slot_or_asc"],
                "score": round(score, 2),
                "reasons": list(dict.fromkeys(reasons)),
                "rule_benders": n["rule_benders"],
                "summary": n["summary"],
            }
        )

    scored.sort(key=lambda x: (-x["score"], x["name"]))
    note = {}
    if not scored:
        found = "has no tracked synergies. Read its description with search_gems" if seed_nodes else "is not in the index"
        note = {"note": f"'{query}' {found}, or try a mechanic name such as 'plant' or 'frenzy charge'."}
    return {
        "query": query,
        **note,
        "matched_seeds": [{"name": s["name"], "type": s["entity_type"]} for s in seed_nodes[:5]],
        "inferred_tags": {
            "triggers": sorted(target_triggers),
            "generates": sorted(target_gen),
            "consumes": sorted(target_con),
            "scaling_axes": sorted(target_axes),
            "rule_benders": sorted(target_rb),
        },
        "synergies": scored[:limit],
    }


def find_mechanic_loops(
    conn: sqlite3.Connection,
    focus: str | None = None,
    class_name: str | None = None,
    max_hops: int = 3,
    limit: int = 15,
    strict_causal: bool = True,
) -> list[dict[str, Any]]:
    """Find closed 2-hop and 3-hop producer->consumer feedback loops.

    With ``strict_causal`` (default) every entity in a loop must turn the tag it receives into the
    tag it passes on within one modifier line (or one active-skill use), per ``extract_causal_pairs``.
    This rejects chains of unrelated stat lines such as Pounce -> Yriel's Fostering (+Spirit, Mark
    effect) -> companion -> Pounce, which share tags but never cause each other.
    """
    nodes, _ = _load_all_mechanic_nodes(conn, class_name)
    own = _class_passives(conn, class_name)
    pair_cache: dict[str, set[tuple[str, str]]] = {}

    def _pairs(key: str) -> set[tuple[str, str]]:
        if key not in pair_cache:
            txt, is_skill = (own[key][1], False) if key in own else _entity_full_text(conn, key)
            pair_cache[key] = extract_causal_pairs(txt, is_active_skill=is_skill)
        return pair_cache[key]

    def _tag_matches(edge_tag: str, pair_tag: str) -> bool:
        return edge_tag == pair_tag

    def _loop_is_causal(keys: list[str], tags: list[str]) -> bool:
        # tags[i] is the edge keys[i] -> keys[i+1]; node i receives tags[i-1] and emits tags[i].
        n = len(keys)
        for i in range(n):
            t_in, t_out = tags[i - 1], tags[i]
            if not any(_tag_matches(t_in, a) and _tag_matches(t_out, b) for a, b in _pairs(keys[i])):
                return False
        return True
    allowed_asc = _class_allowed_ascendancies(conn, class_name)

    adj: dict[str, list[tuple[str, str, float]]] = defaultdict(list)
    for row in conn.execute("SELECT src_key, dst_key, shared_tag, weight FROM mechanic_edges").fetchall():
        src, dst, tag, w = row["src_key"], row["dst_key"], row["shared_tag"], float(row["weight"])
        sn, dn = nodes.get(src), nodes.get(dst)
        if not sn or not dn:
            continue
        if allowed_asc is not None:
            if sn["entity_type"] == "ascendancy" and sn["slot_or_asc"].lower() not in allowed_asc:
                continue
            if dn["entity_type"] == "ascendancy" and dn["slot_or_asc"].lower() not in allowed_asc:
                continue
        if strict_causal and not (
            any(b == tag for _, b in _pairs(src)) and any(a == tag for a, _ in _pairs(dst))
        ):
            continue
        adj[src].append((dst, tag, w))

    focus_l = (focus or "").strip().lower()
    focus_mech = extract_mechanics(focus) if focus else None
    focus_tags = set()
    if focus_mech:
        focus_tags = set(focus_mech["triggers"] + focus_mech["generates"] + focus_mech["consumes"] + focus_mech["scaling_axes"])

    cycles: list[dict[str, Any]] = []

    def _is_causal_edge(src_node: dict[str, Any], dst_node: dict[str, Any], tag: str) -> bool:
        if tag not in src_node.get("generates", []):
            return False
        if tag in dst_node.get("consumes", []):
            return True
        trigs = set(dst_node.get("triggers", []))
        if tag in trigs or f"on_{tag}" in trigs:
            return True
        if tag.endswith("_charge") and "on_charge_consume" in trigs:
            return True
        if tag in ("shock", "freeze", "ignite", "electrocute", "bleed", "poison") and "on_ailment" in trigs:
            return True
        return False

    # Keep every causal edge (no per-source fan-out cap): a low-weight edge can be the only one that closes a
    # valid loop. Duplicate (dst, tag) rows collapse to their best weight.
    for k in list(adj.keys()):
        best: dict[tuple[str, str], float] = {}
        for dst, tag, w in adj[k]:
            if _is_causal_edge(nodes[k], nodes[dst], tag) and w > best.get((dst, tag), float("-inf")):
                best[(dst, tag)] = w
        kept = [(dst, tag, w) for (dst, tag), w in best.items()]
        kept.sort(key=lambda t: (-t[2], t[0], t[1]))
        if kept:
            adj[k] = kept
        else:
            del adj[k]

    # Closing-edge index: (src, dst) -> [(tag, weight)], so the last hop of a cycle is a dict lookup.
    back_index: dict[tuple[str, str], list[tuple[str, float]]] = defaultdict(list)
    for src, edges in adj.items():
        for dst, tag, w in edges:
            back_index[(src, dst)].append((tag, w))

    # Signature = node order (rotated to start at the smallest key, which the a<b, a<c rule guarantees) plus
    # the tag on each directed edge. Distinct tags or the opposite orientation over the same nodes are distinct
    # loops; the same directed tagged cycle is reported once (also when mechanic_edges has duplicate rows).
    seen_sigs: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()

    def _emit(keys: list[str], tags: list[str], weight: float) -> None:
        sig = (tuple(keys), tuple(tags))
        if sig in seen_sigs:
            return
        if strict_causal and not _loop_is_causal(keys, tags):
            return
        seen_sigs.add(sig)
        cycles.append(_format_loop([nodes[k] for k in keys], tags, weight))

    # Search 2-hop and 3-hop closed loops, each directed cycle enumerated once from its smallest node.
    for a in sorted(adj.keys()):
        for b, tag_ab, w_ab in adj[a]:
            if b <= a:
                continue
            # 2-hop loop A -> B -> A
            for tag_ba, w_ba in back_index.get((b, a), ()):
                if tag_ab != tag_ba:
                    _emit([a, b], [tag_ab, tag_ba], w_ab + w_ba)
            # 3-hop loop A -> B -> C -> A
            if max_hops >= 3:
                for c, tag_bc, w_bc in adj.get(b, []):
                    if c <= a or c == b:
                        continue
                    for tag_ca, w_ca in back_index.get((c, a), ()):
                        if len({tag_ab, tag_bc, tag_ca}) >= 2:
                            _emit([a, b, c], [tag_ab, tag_bc, tag_ca], w_ab + w_bc + w_ca)

    if focus_l:
        filtered = []
        for cyc in cycles:
            text_blob = " ".join([e["name"].lower() + " " + e["summary"].lower() for e in cyc["entities"]] + cyc["tags"])
            if focus_l in text_blob or focus_tags.intersection(cyc["tags"]):
                filtered.append(cyc)
        cycles = filtered

    cycles.sort(key=lambda c: -c["score"])
    return cycles[:limit]


def _format_loop(entities: list[dict[str, Any]], tags: list[str], raw_weight: float) -> dict[str, Any]:
    rule_benders = sorted({rb for e in entities for rb in e["rule_benders"]})
    score = raw_weight + 1.5 * len(rule_benders) + 0.8 * len({e["entity_type"] for e in entities})
    risks = ["Verify any hidden internal cooldown (ICD) or server-tick cap in-game."]
    if "meta_energy" in tags or "double_count_or_extra_trigger" in rule_benders:
        risks.append("Confirm Meta-gem energy gain per hit/ailment vs Boss Monster Power scaling.")
    if any(c in tags for c in ("frenzy_charge", "power_charge", "endurance_charge")):
        risks.append("Check whether charge gain has a cooldown or 'cannot gain during effect' restriction.")

    chain_parts = []
    for idx, e in enumerate(entities):
        nxt = entities[(idx + 1) % len(entities)]
        chain_parts.append(f"{e['name']} ({e['entity_type']}) --[{tags[idx]}]--> {nxt['name']}")

    return {
        "score": round(score, 2),
        "hops": len(entities),
        "tags": tags,
        "rule_benders": rule_benders,
        "chain": chain_parts,
        "entities": [
            {
                "entity_key": e["entity_key"],
                "type": e["entity_type"],
                "name": e["name"],
                "slot_or_asc": e["slot_or_asc"],
                "summary": e["summary"],
            }
            for e in entities
        ],
        "verification_risks": risks,
    }


def find_scaling_stacks(
    conn: sqlite3.Connection,
    axis: str,
    class_name: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Find independent multiplicative scalers & conversions anchored on a single stat axis."""
    nodes, _ = _load_all_mechanic_nodes(conn, class_name)
    allowed_asc = _class_allowed_ascendancies(conn, class_name)

    ax_q = axis.strip().lower().replace(" ", "_")
    alias_map = {
        "mana": "mana_scaling",
        "es": "es_scaling",
        "energy_shield": "es_scaling",
        "life": "life_scaling",
        "int": "int_stacking",
        "intelligence": "int_stacking",
        "dex": "dex_stacking",
        "dexterity": "dex_stacking",
        "str": "str_stacking",
        "strength": "str_stacking",
        "spirit": "spirit_scaling",
        "evasion": "evasion_scaling",
        "armour": "armour_scaling",
        "block": "block_scaling",
        "charge": "charge_scaling",
        "charges": "charge_scaling",
        "crit": "crit_scaling",
        "projectile": "projectile_scaling",
        "projectiles": "projectile_scaling",
        "minion": "minion_scaling",
        "minions": "minion_scaling",
        "ailment": "ailment_magnitude",
    }
    target_axis = alias_map.get(ax_q, ax_q)

    matches: list[dict[str, Any]] = []
    for n in nodes.values():
        if allowed_asc is not None and n["entity_type"] == "ascendancy":
            if n["slot_or_asc"].lower() not in allowed_asc:
                continue
        if target_axis in n["scaling_axes"] or any(ax_q in s for s in n["scaling_axes"]) or ax_q in n["summary"].lower():
            leverage = (
                2.5 * len(n["conversions"])
                + 2.0 * len(n["rule_benders"])
                + 1.5 * len(n["scaling_axes"])
                + (1.5 if n["entity_type"] in ("unique", "keystone", "ascendancy") else 0.5)
            )
            matches.append(
                {
                    "type": n["entity_type"],
                    "name": n["name"],
                    "slot_or_asc": n["slot_or_asc"],
                    "leverage_score": round(leverage, 2),
                    "scaling_axes": n["scaling_axes"],
                    "conversions": n["conversions"],
                    "rule_benders": n["rule_benders"],
                    "summary": n["summary"],
                }
            )

    matches.sort(key=lambda x: (-x["leverage_score"], x["name"]))
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for m in matches[:limit * 2]:
        grouped[m["type"]].append(m)

    return {
        "axis": target_axis,
        "total_matches": len(matches),
        "by_type": {k: v[:limit] for k, v in grouped.items()},
        "top_stack_pieces": matches[:limit],
    }


def suggest_pivots(
    conn: sqlite3.Connection,
    class_name: str,
    level: int = 90,
    budget: str = "mid",
    playstyles: list[str] | None = None,
) -> dict[str, Any]:
    """Propose OP endgame build concepts & pivots for a class/level/budget grounded in 1.0 data."""
    ov = get_class_overview(conn, class_name)
    if "error" in ov:
        return ov

    cls_info = ov["class"]
    selected_asc = ov.get("selected_ascendancy")
    asc_nodes = ov["ascendancy_nodes"]
    nearby_ks = ov["nearby_keystones"]

    nodes, _ = _load_all_mechanic_nodes(conn)
    playstyle_tokens = {p.strip().lower() for p in (playstyles or []) if p.strip()}

    pivots: list[dict[str, Any]] = []
    for asc_name, anlist in asc_nodes.items():
        # Gather mechanics across this ascendancy's nodes
        asc_axes: dict[str, int] = defaultdict(int)
        asc_triggers: dict[str, int] = defaultdict(int)
        asc_resources: dict[str, int] = defaultdict(int)
        notable_summaries: list[str] = []

        for an in anlist:
            k = f"passive:{an['id']}"
            mn = nodes.get(k)
            if not mn:
                continue
            notable_summaries.append(f"{an['name']}: {mn['summary']}")
            for ax in mn["scaling_axes"]:
                asc_axes[ax] += 1
            for tr in mn["triggers"]:
                asc_triggers[tr] += 1
            for r in mn["generates"] + mn["consumes"]:
                if r not in HIGH_FREQ_RESOURCES:
                    asc_resources[r] += 1

        # Top mechanic focuses for this ascendancy
        top_tr = [t for t, _ in sorted(asc_triggers.items(), key=lambda x: -x[1])[:4]]
        top_res = [t for t, _ in sorted(asc_resources.items(), key=lambda x: -x[1])[:4]]
        top_ax = [t for t, _ in sorted(asc_axes.items(), key=lambda x: -x[1])[:4]]
        top_tags = list(dict.fromkeys(top_tr + top_res + top_ax))
        focus_query = " ".join(top_tags[:5]) or asc_name
        seed_tags = {
            "triggers": top_tr,
            "generates": top_res,
            "consumes": top_res,
            "scaling_axes": top_ax,
        }
        top_uniques = find_synergies(
            conn, focus_query, class_name=asc_name, entity_types=["unique"], seed_tags=seed_tags, limit=6
        )["synergies"]
        top_skills = find_synergies(
            conn, focus_query, class_name=asc_name, entity_types=["skill", "support"], seed_tags=seed_tags, limit=8
        )["synergies"]
        top_ks = find_synergies(
            conn, focus_query, class_name=asc_name, entity_types=["keystone"], seed_tags=seed_tags, limit=4
        )["synergies"]
        loops = find_mechanic_loops(conn, class_name=asc_name, max_hops=3, limit=5)

        if not loops and top_tags:
            loops = find_mechanic_loops(conn, focus=top_tags[0].replace("_", " "), max_hops=3, limit=4)

        pivot_note = (
            f"Character is level {level} ({budget} budget): ready for immediate endgame transition/respec."
            if level >= 70
            else f"Character is level {level} ({budget} budget): follow campaign progression and swap at Act 6 / Maps (lvl 65-75)."
        )
        if playstyle_tokens:
            blob = (focus_query + " " + " ".join(notable_summaries)).lower()
            style_score = sum(1 for pt in playstyle_tokens if pt in blob)
        else:
            style_score = 0

        pivots.append(
            {
                "base_class": cls_info["name"],
                "ascendancy": asc_name,
                "style_match_score": style_score,
                "core_mechanics": sorted(set(top_tags)),
                "ascendancy_highlights": notable_summaries[:6],
                "synergy_skills_and_supports": top_skills,
                "synergy_uniques": top_uniques,
                "synergy_keystones": top_ks if top_ks else nearby_ks[:4],
                "candidate_loops": loops[:3],
                "swap_timing_note": pivot_note,
            }
        )

    pivots.sort(key=lambda p: (-p["style_match_score"], p["ascendancy"]))
    return {
        "class": cls_info["name"],
        "selected_ascendancy": selected_asc,
        "level": level,
        "budget": budget,
        "nearby_tree_keystones": nearby_ks[:10],
        "pivots": pivots,
    }
