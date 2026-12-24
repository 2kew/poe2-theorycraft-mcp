"""Evidence-driven build concept discovery: what a locked skill produces, what the game data uses it for.

Works offline on the indexed PoE2 SQLite data. Every concept is built from actual modifier lines (uniques, passives as the
class reads them, support and skill gem text, meta gem text, the game's keyword definitions) that consume, scale, convert
or trigger on something the skill demonstrably produces. Nothing here measures damage: `discovery_score` is a heuristic of
how promising and testable a concept is, never a DPS estimate. PoB2 measurement and the mechanics ledger are the caller's job.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from typing import Any, Iterable

from poe2_mcp import db, draft_preferences, discovery_scope, item_classes
from poe2_mcp import player_limits as _pl
from poe2_mcp.interactions import (
    _AILMENT_VERB_EFFECT_RE,
    RESOURCE_PATTERNS,
    RULE_BENDER_PATTERNS,
    _class_passives,
    _split_clauses,
)

# ---------------------------------------------------------------------------------------------------------------------------
# Vocabulary. States are things a hit, skill or modifier creates on an enemy or the player; events are things that happen.
# ---------------------------------------------------------------------------------------------------------------------------

_SKIP_RESOURCES = {"life", "mana", "energy_shield", "spirit", "meta_energy"}
STATES: dict[str, re.Pattern[str]] = {k: v for k, v in RESOURCE_PATTERNS.items() if k not in _SKIP_RESOURCES}
STATES.update(
    {
        "impale": re.compile(r"\bimpal(?:e|ed|es|ing)\b", re.I),
        "heavy_stun": re.compile(r"\bheavy stun|\bheavily stun", re.I),
        "stun": re.compile(r"(?<!heavy )(?<!heavily )\bstun(?:s|ned|ning)?\b", re.I),
        "daze": re.compile(r"\bdaze[ds]?\b", re.I),
        "maim": re.compile(r"\bmaim(?:s|ed|ing)?\b", re.I),
        "blind": re.compile(r"\bblind(?:s|ed|ing)?\b", re.I),
        "chill": re.compile(r"\bchill(?:s|ed|ing)?\b", re.I),
        "aftershock": re.compile(r"\baftershocks?\b", re.I),
        "fissure": re.compile(r"\bfissures?\b", re.I),
        "jagged_ground": re.compile(r"\bjagged ground\b", re.I),
        "stealth": re.compile(r"\bstealth\b|\bambush(?:ing|es)?\b", re.I),
        "parry": re.compile(r"\bparr(?:y|ied|ies|ying)\b", re.I),
        "glory": re.compile(r"\bglory\b", re.I),
        "culling": re.compile(r"\bcull(?:ing)?\b", re.I),
        "corrupted_blood": re.compile(r"\bcorrupted blood\b", re.I),
        "intimidate": re.compile(r"\bintimidat(?:e|ed|es|ing)\b", re.I),
        "hinder": re.compile(r"\bhinder(?:ed|s)?\b", re.I),
    }
)
AILMENTS = {"poison", "bleed", "ignite", "shock", "freeze", "chill", "electrocute"}
SKILL_RESOURCES = {"combo", "glory", "remnant", "infused_element", "corpse"}  # made only by particular skills
STACKABLE = {"frenzy_charge", "power_charge", "endurance_charge", "rage", "combo", "glory", "remnant", "corpse", "tailwind"}

EVENTS: dict[str, re.Pattern[str]] = {
    "crit": re.compile(r"\bcritical(?:ly)? hit|\bcritically\b|\bcrits?\b", re.I),
    "kill": re.compile(r"\bkill(?:s|ed|ing)?\b|\bslain\b", re.I),
    "hit": re.compile(r"\bhits?\b", re.I),
    "block": re.compile(r"\bblock(?:s|ed|ing)?\b", re.I),
    "dodge": re.compile(r"\bdodge roll", re.I),
    "spend_mana": re.compile(r"\bspend(?:s|ing)? mana\b|\bmana spent\b", re.I),
    "deflect": re.compile(r"\bdeflect(?:s|ed)?\b|\bevade[sd]?\b", re.I),
}
# Inside an effect clause these phrases are a trigger condition ("Gain X on Critical Hit"), not an effect.
_ON_EVENT_RE = re.compile(
    r"\b(?:on|per)\s+(?:enemy\s+)?(critical hit|crit|kill(?:ing)?|hit|block|killed|dodge roll)\b|\bwhen you (critically hit|kill|hit|block)\b",
    re.I,
)
_ON_EVENT_MAP = {"critical hit": "crit", "crit": "crit", "critically hit": "crit", "kill": "kill", "killing": "kill", "killed": "kill",
                 "hit": "hit", "block": "block", "dodge roll": "dodge"}  # fmt: skip

LABELS = {
    "frenzy_charge": "Frenzy Charges", "power_charge": "Power Charges", "endurance_charge": "Endurance Charges", "armour_break": "Armour Break",
    "heavy_stun": "Stun", "infused_element": "Infusion", "jagged_ground": "Jagged Ground", "corrupted_blood": "Corrupted Blood",
    "crit": "Critical Hits", "kill": "kills", "hit": "hits", "spend_mana": "spending Mana", "dodge": "dodge rolls",
}  # fmt: skip

DAMAGE_TYPES = ("physical", "fire", "cold", "lightning", "chaos")
_PAYOFF_RE = re.compile(
    r"damage|speed|critical|penetrat|\bmore\b|increased|\bgain|recover|leech|chance|duration|area|magnitude|effect|additional|cooldown|trigger|cost|"
    r"aftershock|projectile|range|accuracy|culling|cull|explode|repeat",
    re.I,
)
_OFFENSE_RE = re.compile(r"\b(?:increased|more|adds?|gain|deals?|extra|additional|penetrat\w*|lucky)\b[^.]*\b(?:damage|attack speed|cast speed|skill speed|speed|critical|penetrat\w*|accuracy|area of effect|aftershock|projectiles?|repeat)", re.I)
_DEFENSE_RE = re.compile(r"\btaken\b|\bagainst you\b|also applies to|\bon you\b|\bavoid|\bdamage from hits\b.*\byou\b|reservation", re.I)
_DOWNSIDE_RE = re.compile(r"increased (?:mana |life )?costs? of|increased costs?\b|\breduced (?:\w+ )?(?:damage|speed)|\bless (?:\w+ )?(?:damage|speed)|\btake \d", re.I)
GENERIC_EVENTS = {"hit", "kill", "spend_mana"}
_MODIFY_RE = re.compile(r"\b(?:increased|reduced|more|less|magnitude|duration|effect|faster|slower|buildup|chance)\b", re.I)
_IMPERATIVE_RE = re.compile(r"^(?:\d+% chance to\s+)?(?:maim|blind|poison|ignite|shock|freeze|chill|electrocute|impale|daze|intimidate|hinder|break|inflict|wither)\b", re.I)
_CONVERT_RES = (
    re.compile(r"(?:(\w+) damage (?:is )?)?converted to (\w+) damage", re.I),
    re.compile(r"convert \d+% of (\w+) damage(?: with [\w ]+?)? to (\w+) damage", re.I),
    re.compile(r"(?:gain \d+% of )?(\w+)? ?damage as extra (\w+) damage", re.I),
)
_STACK_AXES: dict[str, re.Pattern[str]] = {
    "strength": re.compile(r"\b(?:per|for each|every) (?:\d+ )?strength\b", re.I),
    "dexterity": re.compile(r"\b(?:per|for each|every) (?:\d+ )?dexterity\b", re.I),
    "intelligence": re.compile(r"\b(?:per|for each|every) (?:\d+ )?intelligence\b", re.I),
    "frenzy_charge": re.compile(r"\b(?:per|for each) (?:\w+ )?frenzy charge", re.I),
    "power_charge": re.compile(r"\b(?:per|for each) (?:\w+ )?power charge", re.I),
    "endurance_charge": re.compile(r"\b(?:per|for each) (?:\w+ )?endurance charge", re.I),
    "rage": re.compile(r"\b(?:per|for each) (?:\d+ )?rage\b", re.I),
    "maximum_life": re.compile(r"\bper \d+ (?:maximum )?life\b|\bof (?:your )?maximum life\b", re.I),
    "maximum_mana": re.compile(r"\bper \d+ (?:maximum )?mana\b|\bof (?:your )?maximum mana\b", re.I),
    "armour": re.compile(r"\bper \d+ armour\b|\bof (?:your )?armour\b", re.I),
    "evasion": re.compile(r"\bper \d+ evasion\b|\bof (?:your )?evasion rating\b", re.I),
    "energy_shield": re.compile(r"\bper \d+ (?:maximum )?energy shield\b|\bof (?:your )?maximum energy shield\b", re.I),
    "spirit": re.compile(r"\bper \d+ (?:maximum )?spirit\b", re.I),
    "combo": re.compile(r"\bper (?:\d+ )?combo\b", re.I),
    "glory": re.compile(r"\bper (?:\d+ )?glory\b", re.I),
}
_AXIS_SOURCE: dict[str, re.Pattern[str]] = {
    "strength": re.compile(r"\+\(?[\d-]+\)? to (?:all attributes|strength)|increased strength", re.I),
    "dexterity": re.compile(r"\+\(?[\d-]+\)? to (?:all attributes|dexterity)|increased dexterity", re.I),
    "intelligence": re.compile(r"\+\(?[\d-]+\)? to (?:all attributes|intelligence)|increased intelligence", re.I),
    "maximum_life": re.compile(r"\+\(?[\d-]+\)? to maximum life|increased maximum life", re.I),
    "maximum_mana": re.compile(r"\+\(?[\d-]+\)? to maximum mana|increased maximum mana", re.I),
    "armour": re.compile(r"\+\(?[\d-]+\)? to armour|increased armour\b", re.I),
    "evasion": re.compile(r"\+\(?[\d-]+\)? to evasion|increased evasion rating", re.I),
    "energy_shield": re.compile(r"\+\(?[\d-]+\)? to maximum energy shield|increased maximum energy shield", re.I),
    "spirit": re.compile(r"\+\(?[\d-]+\)? to spirit|increased spirit", re.I),
    "frenzy_charge": re.compile(r"\+\d+ to maximum frenzy charges", re.I),
    "power_charge": re.compile(r"\+\d+ to maximum power charges", re.I),
    "endurance_charge": re.compile(r"\+\d+ to maximum endurance charges", re.I),
}
_SWAP_RE = re.compile(r"\bweapon set\b|\bweapon swap\b|\bswap(?:ping)? weapons?\b", re.I)

# Weapon words in modifier text and the weapon classes they cover. A line naming only other weapons is never offered.
_ONE_HAND = {"Claw", "Dagger", "Flail", "One Hand Axe", "One Hand Mace", "One Hand Sword", "Spear", "Wand", "Sceptre"}
_TWO_HAND = {"Bow", "Crossbow", "Quarterstaff", "Staff", "Talisman", "Two Hand Axe", "Two Hand Mace", "Two Hand Sword"}
_WEAPON_WORDS: list[tuple[re.Pattern[str], set[str]]] = [
    (re.compile(r"\bcrossbows?\b", re.I), {"Crossbow"}),
    (re.compile(r"(?<!cross)\bbows?\b", re.I), {"Bow"}),
    (re.compile(r"\bquivers?\b", re.I), {"Bow"}),
    (re.compile(r"\bspears?\b", re.I), {"Spear"}),
    (re.compile(r"\bquartersta(?:ff|ves)\b", re.I), {"Quarterstaff"}),
    (re.compile(r"\bsta(?:ff|ves)\b", re.I), {"Staff"}),
    (re.compile(r"\bmaces?\b", re.I), {"One Hand Mace", "Two Hand Mace"}),
    (re.compile(r"\bswords?\b", re.I), {"One Hand Sword", "Two Hand Sword"}),
    (re.compile(r"\baxes?\b", re.I), {"One Hand Axe", "Two Hand Axe"}),
    (re.compile(r"\bdaggers?\b", re.I), {"Dagger"}),
    (re.compile(r"\bclaws?\b", re.I), {"Claw"}),
    (re.compile(r"\bflails?\b", re.I), {"Flail"}),
    (re.compile(r"\bwands?\b", re.I), {"Wand"}),
    (re.compile(r"\bsceptres?\b", re.I), {"Sceptre"}),
    (re.compile(r"\btalismans?\b", re.I), {"Talisman"}),
    (re.compile(r"\btwo[- ]hand(?:ed)?\b", re.I), set(_TWO_HAND)),
    (re.compile(r"\bone[- ]hand(?:ed)?\b", re.I), set(_ONE_HAND)),
    (re.compile(r"\bdual wield", re.I), _ONE_HAND - {"Wand", "Sceptre"}),
    (re.compile(r"\bunarmed\b", re.I), {"None"}),
]
_QUALIFIER_RE = re.compile(r"(?<!non-)\b([A-Za-z]+) (?:Skills|Attacks|Spells)\b")
_QUALIFIER_FREE = {"your", "all", "other", "these", "those", "the", "of", "attack", "spell", "such", "any", "which", "that", "enemy", "enemies", "socketed",
                   "supported", "supports", "support", "triggered", "most", "with", "and", "or", "for", "to", "by", "from", "on", "in", "damaging", "skill", "using"}  # fmt: skip


def _qualifiers_fit(text: str, profile: dict[str, Any]) -> bool:
    """'Fragment Skills fire 3 additional Projectiles' is for Fragment skills only: every qualifier must describe this skill."""
    own = " ".join([*profile["tags"], *(t.lower() for t in profile["types"]), *profile["categories"], profile["name"].lower(),
                    *(w.lower() for w in profile.get("weapon_types") or []), str(profile.get("weapon") or "").lower(),
                    *(("stealth ambush ambushing",) if "stealth" in profile["produces"] or "stealth" in profile["consumes"] else ())])  # fmt: skip
    for q in _QUALIFIER_RE.findall(text):
        w = q.lower()
        if w in _QUALIFIER_FREE:
            continue
        stem = re.sub(r"(?:ing|ed|s)$", "", w)
        if w not in own and stem not in own:
            return False
    return True


_OTHERS_RE = re.compile(r"\b(companions?|minions?|allies|ally|totems?)\b", re.I)
_SHIELD_RE = re.compile(r"\bshields?\b|\bwhile holding a shield\b", re.I)
_WEAPON_ITEM_CLASSES = _ONE_HAND | _TWO_HAND

# Skill tags and words that a modifier can name ("Slam Skills", "Strike Skills").
_CATEGORY_WORDS = ("slam", "strike", "melee", "projectile", "aftershock", "warcry", "totem", "trap", "channelling", "ambush", "grenade",
                   "barrage", "mark", "curse", "minion", "nova", "chaining", "shapeshift", "herald", "invocation", "remnant")  # fmt: skip
_CATEGORY_RES = {w: re.compile(rf"(?<!non-)\b{w}(?:s|ing|ed)?\b", re.I) for w in _CATEGORY_WORDS}

FAMILIES = ("baseline", "conventional", "ailment", "conditional", "stacking", "enabler", "trigger", "conversion", "weapon_swap",
            "overlooked_unique", "chain", "combo", "patch_change", "alt_skill")  # fmt: skip
_MODE_WEIGHTS = {
    "creative": {"conventional": 10, "ailment": 22, "conditional": 20, "stacking": 22, "enabler": 22, "trigger": 26, "conversion": 25,
                 "weapon_swap": 20, "overlooked_unique": 27, "chain": 30, "combo": 21, "patch_change": 26, "alt_skill": 12},
    "balanced": {"conventional": 18, "ailment": 22, "conditional": 20, "stacking": 20, "enabler": 22, "trigger": 22, "conversion": 21,
                 "weapon_swap": 16, "overlooked_unique": 22, "chain": 23, "combo": 19, "patch_change": 22, "alt_skill": 16},
    "conventional": {"conventional": 28, "ailment": 24, "conditional": 20, "stacking": 18, "enabler": 22, "trigger": 15, "conversion": 15,
                     "weapon_swap": 10, "overlooked_unique": 14, "chain": 12, "combo": 16, "patch_change": 18, "alt_skill": 22},
}  # fmt: skip
_MODE_ALIASES = {"": "creative", "creative": "creative", "wild": "creative", "discovery": "creative", "balanced": "balanced", "mixed": "balanced",
                 "conventional": "conventional", "safe": "conventional", "meta": "conventional", "standard": "conventional"}  # fmt: skip
_CLEAR_RE = re.compile(r"\barea\b|nearby|chain|fork|pierc|projectile|aftershock|explo|on kill|killed|slain|all enemies|radius|fissure|spread", re.I)
_BOSS_RE = re.compile(r"\brare\b|\bunique\b|boss|single|magnitude|armour break|broken armour|exposure|heavy stun|cull|duration", re.I)

HOW_TO_READ = (
    "Each concept is a hypothesis built from quoted game data, not a measured result. `evidence` holds the exact lines it rests on; "
    "`mechanics` says what the skill produces, what the intervention consumes, modifies or triggers. `discovery_score` (0-100) is a "
    "heuristic for how unusual, specific and testable the idea is, never damage. `test.falsified_if` says what result kills the idea. "
    "Index 0 is the baseline every other concept is compared with. `prototype_ids` are the best few to measure first."
)

# ---------------------------------------------------------------------------------------------------------------------------
# Line analysis
# ---------------------------------------------------------------------------------------------------------------------------


def _states_in(text: str) -> dict[str, re.Match[str]]:
    out = {}
    for s, pat in STATES.items():
        m = pat.search(text)
        if m:
            out[s] = m
    # "Stun" inside "Heavy Stun" and "Shock" inside "Aftershock" are one mention each.
    if "shock" in out and re.search(r"\baftershock", text, re.I) and not re.search(r"(?<!after)\bshock", text, re.I):
        out.pop("shock")
    return out


def _enemy_condition(text: str, m: re.Match[str]) -> bool:
    """'against Poisoned Enemies', 'Shocked Enemies take', 'Enemies you Poison': the state is a condition, not an effect."""
    after = text[m.end() : m.end() + 14].lower()
    before = text[max(0, m.start() - 14) : m.start()].lower()
    return bool(
        re.match(r"\s*(?:enem|target|monster|foe)", after)
        or re.search(r"(?:against|on|with)\s+(?:\w+\s+)?$", before)
        or re.search(r"enemies you\s+$", before)
    )


# States that sit on an enemy: "causes you to accumulate Heavy Stun buildup" is about the player, not an effect on enemies.
ENEMY_STATES = AILMENTS | {"heavy_stun", "stun", "daze", "maim", "blind", "impale", "armour_break", "exposure", "wither", "mark", "curse", "intimidate", "hinder", "culling", "corrupted_blood"}
_EFFECT_VERBS = {"gain", "gains", "grant", "grants", "inflict", "inflicts", "apply", "applies", "create", "creates", "cause", "causes", "trigger", "triggers",
                 "generate", "generates", "build", "builds", "enter", "leave", "leaves", "summon", "raise", "poisons", "ignites", "shocks", "freezes", "chills",
                 "maims", "blinds", "dazes", "impales", "breaks", "break"}  # fmt: skip
_BLOCKING = {"maximum", "magnitude", "duration", "effect", "of"}


def _effect_near(clause: str, m: re.Match[str]) -> bool:
    """An effect verb within four words before the state ('Gain 3 Rage', 'chance to Poison', 'inflict powerful Impales')."""
    before = re.findall(r"[\w']+", clause[: m.start()])[-4:]
    low = [t.lower() for t in before]
    if {"cannot", "not", "never", "no"} & set(low):
        return False
    if not low:
        return bool(_IMPERATIVE_RE.match(clause.strip()))
    if low[-1] in _BLOCKING or (len(low) > 1 and low[-2] in ("maximum", "magnitude", "duration")):
        return False
    return any(t in _EFFECT_VERBS for t in low) or (len(low) >= 2 and low[-2:] == ["chance", "to"]) or bool(_IMPERATIVE_RE.match(clause.strip()) and len(low) <= 2)


def _self_state(clause: str, m: re.Match[str]) -> bool:
    return bool(re.search(r"\byou(?:r)?\s+(?:\w+\s+){0,2}(?:to\s+)?(?:accumulate|are|become|be|take|have been)\s+(?:\w+\s+){0,2}$", clause[: m.start()], re.I))


# "Impales inflicted are Spectral": the state the skill makes becomes another kind of it, with rules of its own.
_VARIANT_RE = re.compile(r"\b([A-Za-z]+?)s?\s+(?:you\s+)?inflict(?:ed)?\s+are\s+([A-Z][a-z]+)\b")


def _variant(text: str) -> tuple[str, str] | None:
    """(state, variant word) when the line turns a state into a variant the game defines, such as Spectral Impale."""
    m = _VARIANT_RE.search(text)
    if not m:
        return None
    state = next((s for s, p in STATES.items() if p.fullmatch(m.group(1)) or p.fullmatch(m.group(1) + "s")), None)
    return (state, m.group(2)) if state else None


def analyze_line(text: str) -> dict[str, Any]:
    """Inputs (conditions and consumed states), outputs (states the line creates), modified states and the rest of one line."""
    inputs: set[str] = set()
    outputs: set[str] = set()
    modifies: set[str] = set()
    mentions: set[str] = set()
    events: set[str] = set()
    for clause, is_cond in _split_clauses(text):
        found = _states_in(clause)
        if is_cond:
            taken = bool(re.search(r"\b(?:hit|damaged|struck)\s+by\b|\byou(?:'re| are)\s+(?:\w+\s+)?hit\b|\byou take\b", clause, re.I))
            for s, m in found.items():
                # "while Ignited", "if you are Chilled": the player has the ailment, which no offensive skill provides.
                own = s in ENEMY_STATES and not re.search(r"enem|target|foe|monster|\byou(?:'ve| have)?\s+(?:\w+\s+)?" + re.escape(m.group(0)), clause, re.I)
                inputs.add(f"self:{s}" if own and re.search(r"(?:ed|en|ing)$", m.group(0), re.I) else s)
            events |= {("taken_" + e if taken and e == "hit" else e) for e, p in EVENTS.items() if p.search(clause)}  # "when Hit by an Enemy" is not your hit
            continue
        for m in _ON_EVENT_RE.finditer(clause):
            word = (m.group(1) or m.group(2) or "").lower()
            if word in _ON_EVENT_MAP:
                events.add(_ON_EVENT_MAP[word])
        for s, m in found.items():
            if s in ENEMY_STATES and _self_state(clause, m):
                continue
            if _enemy_condition(clause, m) or re.search(r"(?:per|for each)\s+(?:\w+\s+){0,2}$", clause[: m.start()], re.I):
                inputs.add(s)
            elif s in ("corpse", "remnant") and re.search(r"explode|detonat|consum|sacrific|\btargets? an?\b", clause, re.I):
                inputs.add(s)  # "Cause a Corpse to violently explode" uses up a corpse
            elif re.search(r"(?:consume|spend|expend|remove|sacrifice|requires?|detonate|extract)\w*\s+(?:\w+\s+){0,3}$", clause[: m.start()], re.I):
                inputs.add(s)
            elif _effect_near(clause, m) or _AILMENT_VERB_EFFECT_RE.match(clause, m.start()):
                outputs.add(s)
            elif _MODIFY_RE.search(clause) or re.search(r"\bmaximum\b", clause, re.I):
                modifies.add(s)
            else:
                mentions.add(s)
    inputs |= events
    convert = None
    for pat in _CONVERT_RES:
        m = pat.search(text)
        if m and (m.group(2) or "").lower() in DAMAGE_TYPES:
            convert = ((m.group(1) or "any").lower(), m.group(2).lower())
            break
    stack = {ax for ax, p in _STACK_AXES.items() if p.search(text)}
    weapons: list[set[str]] = [kinds for pat, kinds in _WEAPON_WORDS if pat.search(text)]
    return {
        "inputs": inputs,
        "outputs": outputs,
        "mentions": mentions,
        "modifies": modifies,
        "convert": convert,
        "stack": stack,
        "weapons": weapons,
        "shield": bool(_SHIELD_RE.search(text)),
        "swap": bool(_SWAP_RE.search(text)),
        "categories": {w for w, p in _CATEGORY_RES.items() if p.search(text)},
        "rule_benders": sorted(rb for rb, p in RULE_BENDER_PATTERNS.items() if p.search(text)),
        "payoff": bool(_PAYOFF_RE.search(text)),
        "offense": bool(_OFFENSE_RE.search(text)) and not _DEFENSE_RE.search(text),
        "downside": bool(_DOWNSIDE_RE.search(text)) and not (_OFFENSE_RE.search(text) and not _DOWNSIDE_RE.search(_OFFENSE_RE.search(text).group(0))),
        "trigger_skill": (m.group(1).strip() if (m := re.search(r"\btrigger(?:s)? (?:level \d+ )?([A-Z][\w' ]+?)(?: Skill)?(?: on| when| every| per|,|\.|$)", text)) else None),
        "variant": _variant(text),
    }


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])", text or "") if len(s.strip()) > 3]


# ---------------------------------------------------------------------------------------------------------------------------
# The evidence pool: every line that can carry a mechanic, with its owner. Built once per database file.
# ---------------------------------------------------------------------------------------------------------------------------

_POOL_CACHE: dict[tuple[str, float], dict[str, Any]] = {}


def _db_identity(conn: sqlite3.Connection) -> tuple[str, float] | None:
    try:
        path = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
        return (path, os.path.getmtime(path)) if path else None
    except (sqlite3.Error, OSError):
        return None


def _base_pool(conn: sqlite3.Connection) -> dict[str, Any]:
    ident = _db_identity(conn)
    if ident and ident in _POOL_CACHE:
        return _POOL_CACHE[ident]
    entities: dict[str, dict[str, Any]] = {}
    lines: list[dict[str, Any]] = []

    def add(key: str, info: dict[str, Any], texts: Iterable[str]) -> None:
        entities[key] = {**info, "key": key, "lines": []}
        for t in texts:
            t = t.strip()
            if len(t) < 4:
                continue
            rec = {"key": key, "text": t, **analyze_line(t)}
            entities[key]["lines"].append(rec)
            lines.append(rec)

    base_level = {r["name"]: int(r["req_level"] or 0) for r in conn.execute("SELECT name, req_level FROM bases")}
    for u in conn.execute("SELECT id, name, base_type, item_class, slot, mods_text FROM uniques"):
        add(f"unique:{u['id']}", {"kind": "unique", "name": u["name"], "slot": u["slot"], "item_class": u["item_class"], "base": u["base_type"],
                                  "req_level": base_level.get(u["base_type"], 0)}, (u["mods_text"] or "").splitlines())  # fmt: skip
    for p in conn.execute(
        "SELECT id, name, node_type, ascendancy, is_keystone, is_notable, stats_text, unlock_requires_json, anoint_recipe_json FROM passives "
        "WHERE stats_text != '' AND (is_keystone OR is_notable OR ascendancy != '')"
    ):
        kind = "keystone" if p["is_keystone"] else "ascendancy" if p["ascendancy"] else "notable"
        add(f"passive:{p['id']}", {"kind": kind, "name": p["name"], "node_id": int(p["id"]), "ascendancy": p["ascendancy"] or "",
                                   "unlock_requires": json.loads(p["unlock_requires_json"] or "[]"), "anoint": json.loads(p["anoint_recipe_json"] or "[]")},
            (p["stats_text"] or "").splitlines())  # fmt: skip
    for g in conn.execute(
        "SELECT id, name, gem_type, tags_json, skill_types_json, require_skill_types_json, exclude_skill_types_json, gem_families_json, "
        "weapon_types, availability, description FROM gems WHERE unique_triggered = 0 AND availability != 'retired_or_unavailable'"
    ):
        tags = json.loads(g["tags_json"] or "[]")
        support = g["gem_type"] == "Support"
        kind = "support" if support else "meta" if "meta" in tags else "skill"
        add(f"gem:{g['id']}", {"kind": kind, "name": g["name"], "gem_type": g["gem_type"], "tags": tags, "skill_types": json.loads(g["skill_types_json"] or "[]"),
                               "require": json.loads(g["require_skill_types_json"] or "[]"), "exclude": json.loads(g["exclude_skill_types_json"] or "[]"),
                               "families": json.loads(g["gem_families_json"] or "[]"), "weapon_types": [w for w in (g["weapon_types"] or "").split(", ") if w],
                               "availability": g["availability"], "description": g["description"] or ""}, _sentences(g["description"]))  # fmt: skip
    # Skills granted by a passive or unique ("Grants Skill: Hollow Form"): who can grant a non-craftable gem.
    granted: dict[str, list[str]] = defaultdict(list)
    for key, e in entities.items():
        if e["kind"] in ("unique", "notable", "keystone", "ascendancy"):
            for ln in e["lines"]:
                m = re.match(r"Grants Skill: (?:Level \d+ )?(.+)$", ln["text"])
                if m:
                    granted[m.group(1).strip().lower()].append(key)
    pool = {"entities": entities, "lines": lines, "granted": dict(granted), "keyword_rules": _keyword_rules(), "crit_rule": _crit_rule()}
    if ident:
        _POOL_CACHE.clear()
        _POOL_CACHE[ident] = pool
    return pool


def _crit_rule() -> str | None:
    """The game's own sentence on where a hit's Critical Hit chance comes from."""
    try:
        from poe2_mcp import keywords

        row = keywords.lookup("Critical Hit") or {}
    except Exception:  # noqa: BLE001
        return None
    return next((s for s in _sentences(row.get("definition") or "") if re.search(r"base Critical Hit Chance", s)), None)


def _keyword_rules() -> dict[str, list[tuple[str, str]]]:
    """Damage type (or 'hit') -> [(state, the definition sentence that says such hits cause it)], from the game's keyword popups."""
    try:
        from poe2_mcp import keywords

        table = keywords.load_keywords()
    except Exception:  # noqa: BLE001 - the definitions are optional evidence
        return {}
    rules: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in table.values():
        for sentence in _sentences(row.get("definition") or ""):
            if re.match(r"only\b", sentence, re.I) or re.search(r"does not contribute|cannot be inflicted", sentence, re.I):
                continue
            m = (re.search(r"^([\w ,]+?) damage from Hits Contributes? to (?:the )?(?:chance to (\w+)|(\w+) Buildup)", sentence)
                 or re.search(r"^([\w ,]+?) damage from Hits can (\w+) by default", sentence)
                 or re.search(r"^([\w ,]+?) damage from Hits Contributes? to the Magnitude of \w+, so Hits that deal more \w+ damage will (\w+) more often", sentence))  # fmt: skip
            hits = re.search(r"^Hits cause (Heavy Stun) buildup", sentence)
            if hits:
                rules["hit"].append(("heavy_stun", sentence))
                continue
            if not m:
                continue
            word = next(g for g in m.groups()[1:] if g)
            state = next((s for s, p in STATES.items() if p.fullmatch(word) or p.search(word)), None)
            if not state:
                continue
            for dtype in re.findall(r"physical|fire|cold|lightning|chaos", m.group(1), re.I):
                if (state, sentence) not in rules[dtype.lower()]:
                    rules[dtype.lower()].append((state, sentence))
    return dict(rules)


# ---------------------------------------------------------------------------------------------------------------------------
# The skill profile: what this skill demonstrably produces and needs
# ---------------------------------------------------------------------------------------------------------------------------


def _skill_profile(conn: sqlite3.Connection, pool: dict[str, Any], gem_name: str, row: dict[str, Any] | None, weapon: str | None) -> dict[str, Any]:
    g = conn.execute(
        "SELECT * FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' AND unique_triggered = 0 AND availability != 'retired_or_unavailable' "
        "ORDER BY availability = 'craftable' DESC LIMIT 1",
        (gem_name.strip().lower(),),
    ).fetchone()
    if g is None:
        raise ValueError(f"'{gem_name}' is not an available active skill gem.")
    key = f"gem:{g['id']}"
    tags = set(json.loads(g["tags_json"] or "[]"))
    types = set(json.loads(g["skill_types_json"] or "[]"))
    produces: dict[str, dict[str, Any]] = {}  # state -> {"explicit": bool, "evidence": {...}}
    consumes: dict[str, dict[str, Any]] = {}

    def ev(text: str, source: str = key, name: str = g["name"], kind: str = "skill") -> dict[str, Any]:
        # skill_type and ranked_row lines are written from the gem's fields (type, mana cost) or the ranking, not quoted.
        return {"source": source, "name": name, "kind": kind, "text": text, **({"derived": True} if kind in ("skill_type", "ranked_row") else {})}

    for sentence in _sentences(g["description"]):
        a = analyze_line(sentence)
        for s in a["outputs"]:
            produces.setdefault(s, {"explicit": True, "evidence": ev(sentence)})
        for s in a["inputs"]:
            if s in STATES:
                consumes.setdefault(s, {"evidence": ev(sentence)})
    for stat in (g["stats_text"] or "").splitlines():
        plain = stat.replace("_", " ")
        if re.search(r"on hit|chance to|inflict|apply|always|base .* chance|\bcauses?\b", plain, re.I):
            for s in _states_in(plain):
                produces.setdefault(s, {"explicit": True, "evidence": ev(stat.strip(), kind="skill_stat")})
        m = re.search(r"active_skill_requires_X_(\w+)", stat)
        if m:
            for s in _states_in(m.group(1).replace("_", " ")):
                consumes.setdefault(s, {"evidence": ev(stat.strip(), kind="skill_stat")})
    is_attack = g["gem_type"] == "Attack" or "attack" in tags
    deals_damage = "Damage" in types or is_attack or "DamageOverTime" in types
    dtypes = {d for d in DAMAGE_TYPES if d in tags}
    if is_attack:
        dtypes.add("physical")  # attacks use the weapon's damage; a plain martial weapon deals Physical damage
    events: dict[str, dict[str, Any]] = {}
    if deals_damage:
        events["hit"] = {"explicit": True, "evidence": ev(f"{g['name']} is {'an' if g['gem_type'][0] in 'AEIOU' else 'a'} {g['gem_type']} skill that deals damage", kind="skill_type")}
        events["kill"] = {"explicit": True, "evidence": ev(f"{g['name']} is {'an' if g['gem_type'][0] in 'AEIOU' else 'a'} {g['gem_type']} skill that deals damage", kind="skill_type")}
        crit = pool.get("crit_rule")
        if crit:
            events["crit"] = {"explicit": False, "evidence": {"source": "keyword:Critical Hit", "name": "Critical Hit", "kind": "keyword", "text": crit}}
        if g["mana_cost"]:
            events["spend_mana"] = {"explicit": True, "evidence": ev(f"Mana cost {g['mana_cost']:g}", kind="skill_type")}
        for dtype in sorted(dtypes) + ["hit"]:
            for state, sentence in pool["keyword_rules"].get(dtype, []):
                if state not in produces:
                    produces[state] = {"explicit": False, "via": dtype, "evidence": {"source": f"keyword:{state}", "name": LABELS.get(state, state.title()), "kind": "keyword", "text": sentence}}
    if "heavy_stun" in produces and "stun" not in produces:
        produces["stun"] = dict(produces["heavy_stun"])
    categories = {c for c in _CATEGORY_WORDS if c in tags or c in {t.lower() for t in types} or re.search(rf"\b{c}", g["name"], re.I)}
    if "Slam" in types:
        categories.add("slam")
    if "Projectile" in types or "projectile" in tags:
        categories.add("projectile")
    if "Melee" in types:
        categories.add("melee")
    if row and row.get("needs_resource"):
        for s in _states_in(str(row["needs_resource"])):
            consumes.setdefault(s, {"evidence": ev(f"Needs {row['needs_resource']} built by another skill", kind="ranked_row")})
    weapon_types = [w for w in (g["weapon_types"] or "").split(", ") if w and w != "None"]
    return {
        "name": g["name"], "key": key, "gem_type": g["gem_type"], "tags": tags, "types": types, "dtypes": dtypes,
        "produces": produces, "consumes": consumes, "events": events, "categories": categories, "is_attack": is_attack,
        "weapon": weapon, "weapon_types": weapon_types, "row": row or {}, "availability": g["availability"],
        "description": g["description"] or "",
    }  # fmt: skip


def _support_fits(e: dict[str, Any], skill_types: set[str]) -> bool:
    """Whether a support's required skill types (a postfix expression with AND/OR/NOT, else any-of) match the skill."""
    if set(e.get("exclude") or ()) & skill_types:
        return False
    req = list(e.get("require") or ())
    if not req:
        return True
    if not any(t in ("AND", "OR", "NOT") for t in req):
        return bool(set(req) & skill_types)
    stack: list[bool] = []
    try:
        for tok in req:
            if tok == "AND":
                b, a = stack.pop(), stack.pop()
                stack.append(a and b)
            elif tok == "OR":
                b, a = stack.pop(), stack.pop()
                stack.append(a or b)
            elif tok == "NOT":
                stack.append(not stack.pop())
            else:
                stack.append(tok in skill_types)
        return all(stack) if stack else True
    except IndexError:
        return bool(set(t for t in req if t not in ("AND", "OR", "NOT")) & skill_types)


# ---------------------------------------------------------------------------------------------------------------------------
# Restrictions: class, ascendancy, weapon, availability, level
# ---------------------------------------------------------------------------------------------------------------------------


class _Context:
    def __init__(self, conn: sqlite3.Connection, pool: dict[str, Any], class_name: str, ascendancy: str, weapon: str | None, level: int):
        self.conn, self.pool, self.class_name, self.ascendancy, self.weapon, self.level = conn, pool, class_name, ascendancy, weapon, level
        ov = db.get_class_overview(conn, class_name)
        if "error" in ov:
            raise ValueError(ov["error"] + f". Classes: {', '.join(ov.get('available_classes', []))}.")
        self.class_name = ov["class"]["name"]
        names = [a["name"] for a in ov["class"]["ascendancies"]]
        if ascendancy:
            match = next((a for a in names if a.lower() == ascendancy.strip().lower()), None)
            if not match:
                raise ValueError(f"{ascendancy} is not a {self.class_name} ascendancy. Choose from: {', '.join(names)}.")
            names = [match]
            self.ascendancy = match
        self.asc_names = names
        self.tree_asc = {db._base_ascendancy(conn, a).lower(): a for a in names}
        self.start_node = ov["class"]["start_node_id"]
        try:
            self.variants = _class_passives(conn, self.ascendancy or self.class_name)
        except ValueError:
            self.variants = {}
        self._lines_cache: dict[str, list[dict[str, Any]]] = {}

    def lines_of(self, key: str) -> list[dict[str, Any]]:
        """An entity's lines as this class reads them (class-specific passive text replaces the generic one)."""
        if key in self.variants:
            if key not in self._lines_cache:
                self._lines_cache[key] = [{"key": key, "text": t.strip(), **analyze_line(t.strip())} for t in self.variants[key][1].splitlines() if len(t.strip()) > 3]
            return self._lines_cache[key]
        return self.pool["entities"][key]["lines"]

    def name_of(self, key: str) -> str:
        return str(self.variants[key][0] if key in self.variants else self.pool["entities"][key]["name"]).strip()

    def granted_by(self, gem_name: str) -> list[str]:
        return [k for k in self.pool["granted"].get(gem_name.strip().lower(), []) if self.entity_ok(k, granting=True)]

    def _weapons(self, profile):
        if self.weapon:
            return {self.weapon}
        profile = profile or {}
        ranked = (profile.get("row") or {}).get("weapon")
        return {ranked} if ranked in _WEAPON_ITEM_CLASSES else set(profile.get("weapon_types") or [])

    def entity_ok(self, key: str, profile: dict[str, Any] | None = None, granting: bool = False) -> bool:
        e = self.pool["entities"].get(key)
        if not e:
            return False
        kind = e["kind"]
        if kind == "ascendancy" and e["ascendancy"].lower() not in self.tree_asc:
            return False
        if kind == "unique":
            ic = e["item_class"]
            if e.get("req_level", 0) > self.level:
                return False
            allowed = self._weapons(profile)
            if ic in _WEAPON_ITEM_CLASSES or ic in ("Wand", "Sceptre"):
                if ic not in allowed:
                    return False  # another weapon's unique: never offered to this build
            if ic == "Quiver" and "Bow" not in allowed:
                return False
            if (ic == "Focus" or item_classes.is_shield(ic)) and allowed and not allowed & _ONE_HAND:
                return False
        if kind in ("support", "skill", "meta") and not granting:
            if e["availability"] == "non_craftable" and not self.granted_by(e["name"]):
                return False
            if kind != "support" and e["weapon_types"] and self.weapon and self.weapon not in e["weapon_types"] and "None" not in e["weapon_types"]:
                return False
            if kind == "skill" and "trap" in e["tags"] and e["gem_type"] == "Attack" and self.weapon and self.weapon != "Trap":
                return False  # traps are thrown from a Trap, another weapon
        if kind == "support" and profile is not None and not _support_fits(e, profile["types"]):
            return False
        return True

    def line_ok(self, line: dict[str, Any], profile: dict[str, Any] | None = None) -> bool:
        """A line that names only other weapons, needs a shield with a two-handed weapon, or helps someone else is no use to this build."""
        other = _OTHERS_RE.search(line["text"])
        if other and not (profile and other.group(1).lower().rstrip("s").replace("companion", "minion").replace("allie", "minion").replace("ally", "minion") in profile["categories"]):
            return False
        if profile is not None and not _qualifiers_fit(line["text"], profile):
            return False
        if profile is not None:
            text = line["text"]
            spell = bool(re.search(r"(?<!non-)\bspells?\b", text, re.I))
            attack = bool(re.search(r"(?<!non-)\battacks?\b", text, re.I))
            if spell and not attack and profile["gem_type"] != "Spell" and "spell" not in profile["tags"]:
                return False  # Spell damage, Spell Critical Hit Chance: nothing for an attack
            if attack and not spell and not profile["is_attack"]:
                return False
        allowed = self._weapons(profile)
        if line["weapons"] and allowed and not any(allowed.intersection(kinds) for kinds in line["weapons"]):
            return False
        if line["shield"] and allowed and not allowed & _ONE_HAND:
            return False
        return True


# ---------------------------------------------------------------------------------------------------------------------------
# Candidate concepts
# ---------------------------------------------------------------------------------------------------------------------------


def _label(s: str) -> str:
    return LABELS.get(s, s.replace("_", " ").title() if s not in AILMENTS else s.title())


def _idf(pool: dict[str, Any]) -> dict[str, float]:
    if "idf" in pool:
        return pool["idf"]
    count: dict[str, int] = defaultdict(int)
    for ln in pool["lines"]:
        for s in ln["inputs"] | ln["outputs"]:
            count[s] += 1
    pool["idf"] = {s: (0.2 if s in GENERIC_EVENTS else 1.0 / (1.0 + (c / 20.0) ** 0.5)) for s, c in count.items()}
    return pool["idf"]


def _evidence(ctx: _Context, line: dict[str, Any]) -> dict[str, Any]:
    e = ctx.pool["entities"][line["key"]]
    return {"source": line["key"], "name": ctx.name_of(line["key"]), "kind": e["kind"], "text": line["text"]}


def _intervention(ctx: _Context, key: str) -> dict[str, Any]:
    e = ctx.pool["entities"][key]
    kind = {"notable": "passive", "keystone": "passive", "ascendancy": "ascendancy_passive"}.get(e["kind"], e["kind"])
    out: dict[str, Any] = {"kind": kind, "name": ctx.name_of(key), "entity_key": key}
    if e["kind"] == "unique":
        out["slot"] = "Charm 1" if e["slot"] == "Charm" else e["slot"]
        out["base"] = e["base"]
    if "node_id" in e:
        out["node_id"] = e["node_id"]
        if e["ascendancy"]:
            out["ascendancy"] = ctx.tree_asc.get(e["ascendancy"].lower(), e["ascendancy"])
    return out


def _requirements_for(ctx: _Context, key: str) -> list[str]:
    e = ctx.pool["entities"][key]
    name = ctx.name_of(key)
    kind = e["kind"]
    if kind == "unique":
        lvl = f", item level requirement {e['req_level']}" if e.get("req_level") else ""
        risks = [line["text"] for line in ctx.lines_of(key) if re.search(
            r"\b(?:lose|cannot|you take|shocks? you|no longer|less|reduced maximum|sacrifice)\b", line["text"], re.I)]
        return [f"Unique {name} ({e['item_class']}, {e['slot']} slot{lvl}), a drop or trade purchase",
                *[f"Check {name} drawback ? {risk}" for risk in risks]]
    if kind == "ascendancy":
        return [f"Ascendancy passive {name} ({ctx.tree_asc.get(e['ascendancy'].lower(), e['ascendancy'])})"]
    if kind in ("notable", "keystone"):
        req = [f"{'Keystone' if kind == 'keystone' else 'Notable passive'} {name}"]
        if e.get("unlock_requires"):
            req.append(f"{name} unlocks only after: {', '.join(_passive_names(ctx, e['unlock_requires']))}")
        return req
    if kind == "support":
        how = "a Lineage support (drops only)" if e["availability"] == "lineage" else "cut from an Uncut Support Gem"
        return [f"Support gem {name}, {how}"]
    granted = ctx.granted_by(e["name"]) if e["availability"] == "non_craftable" else []
    if granted:
        return [f"Skill {name}, granted by {ctx.name_of(granted[0])}", *_requirements_for(ctx, granted[0])]
    return [f"Skill gem {name} ({e['gem_type']})"]


def _passive_names(ctx: _Context, ids: Iterable[Any]) -> list[str]:
    out = []
    for i in ids:
        r = ctx.conn.execute("SELECT name FROM passives WHERE id = ?", (i,)).fetchone() if str(i).isdigit() else None
        out.append(str(r["name"]).strip() if r else str(i))
    return out


def _cost(ctx: _Context, keys: Iterable[str]) -> str:
    cost = "cheap"
    for k in keys:
        e = ctx.pool["entities"].get(k) or {}
        if e.get("kind") == "unique" or e.get("availability") == "lineage":
            cost = "needs_drop"
        if e.get("kind") in ("skill", "meta") and e.get("availability") == "non_craftable" and any(
            ctx.pool["entities"][g]["kind"] == "unique" for g in ctx.granted_by(e["name"])
        ):
            cost = "needs_drop"
    return cost


def _condition(state: str) -> str:
    if state in ENEMY_STATES:
        return f"the enemy is affected by {_label(state)}"
    if state in STACKABLE:
        return f"you sustain {_label(state)} at the tested count"
    return f"you have or recently triggered {_label(state)}"


def _test_for(family: str, skill: str, interventions: list[dict[str, Any]], conditions: list[str], targets: list[str], measurable: bool) -> dict[str, Any]:
    change = "; ".join(_change_text(i, skill) for i in interventions) or f"use {skill}"
    target = ", ".join(targets) or "damage per second"
    if measurable:
        steps = f"Start from the baseline build. {change}." + (f" Set PoB2's configuration so that {', '.join(conditions)}." if conditions else "") + f" Compare {target} with the baseline."
        falsified = f"PoB2 shows no gain in {target} after the change, or the gain only appears with a configuration the build cannot keep up in play"
    else:
        steps = f"{change}. PoB2 does not model this part fully: check it in game or with a mechanic simulation, logging how often it happens over a fixed number of uses."
        falsified = f"In play the effect does not happen at a useful rate ({target} unchanged), or the setup costs more than the baseline gains"
    return {"steps": steps, "falsified_if": falsified, "pob_measurable": measurable, "conditions": conditions}


def _change_text(i: dict[str, Any], skill: str) -> str:
    kind, name = i["kind"], i["name"]
    if kind == "support":
        return f"socket {name} with {skill}"
    if kind == "unique":
        return f"equip {name} in {i.get('slot', 'its slot')}"
    if kind in ("passive", "ascendancy_passive"):
        return f"allocate {name}"
    if kind == "meta":
        return f"set up {name}"
    return f"add {name} to the rotation"


class _Cand(dict):
    pass


def _make(ctx: _Context, prof: dict[str, Any], family: str, keys: list[str], evidence: list[dict[str, Any]], *, title: str, hypothesis: str,
          produces: Iterable[str] = (), consumes: Iterable[str] = (), modifies: Iterable[str] = (), triggers: Iterable[str] = (),
          states: Iterable[str] = (), extra_req: Iterable[str] = (), conditions: Iterable[str] = (), targets: Iterable[str] = (),
          measurable: bool = True, strength: float = 0.0, rule_benders: Iterable[str] = (), text_blob: str = "") -> _Cand:  # fmt: skip
    keys = list(dict.fromkeys(keys))
    reqs: list[str] = []
    for k in keys:
        reqs.extend(_requirements_for(ctx, k))
    reqs.extend(extra_req)
    interventions = [_intervention(ctx, k) for k in keys]
    seen: set[tuple[str, str]] = set()
    ev = []
    for e in evidence:
        sig = (e["source"], e["text"])
        if sig not in seen:
            seen.add(sig)
            ev.append(e)
    return _Cand(
        skill=prof["name"], family=family, title=title, hypothesis=hypothesis, requirements=list(dict.fromkeys(reqs)), evidence=ev,
        mechanics={"produces": sorted(set(produces)), "consumes": sorted(set(consumes)), "modifies": sorted(set(modifies)), "triggers": sorted(set(triggers))},
        intervention=interventions[0] if interventions else None, interventions=interventions, cost=_cost(ctx, keys),
        test=_test_for(family, prof["name"], interventions, list(dict.fromkeys(conditions)), list(dict.fromkeys(targets)), measurable),
        _keys=keys, _states=sorted(set(states)), _strength=strength, _rb=sorted(set(rule_benders)),
        _blob=" ".join([title, hypothesis, text_blob, *(e["text"] for e in ev)]).lower(),
    )  # fmt: skip


def _targets(line: dict[str, Any]) -> list[str]:
    t = line["text"].lower()
    out = [w for w in ("damage", "attack speed", "critical", "area of effect", "magnitude", "duration", "penetration", "cooldown", "projectile") if w in t]
    return out[:3]


def _prod_ev(prof: dict[str, Any], s: str) -> dict[str, Any]:
    src = prof["produces"].get(s) or prof["events"].get(s)
    return src["evidence"] if src else {"source": prof["key"], "name": prof["name"], "kind": "skill", "text": prof["description"][:200]}


def _explicit(prof: dict[str, Any], s: str) -> bool:
    src = prof["produces"].get(s) or prof["events"].get(s)
    return bool(src and src.get("explicit"))


def _unmet(line: dict[str, Any], have: set[str]) -> set[str]:
    """Conditions of a line the build does not meet: every state or event it needs must come from the skill (or `have`)."""
    return {s for s in line["inputs"] if s not in have}


def _single_step(ctx: _Context, prof: dict[str, Any]) -> list[_Cand]:
    """One intervention whose own lines use, scale, feed, convert or name what the skill does."""
    idf = _idf(ctx.pool)
    produced = set(prof["produces"]) | set(prof["events"])
    out: list[_Cand] = []
    by_entity: dict[str, list[tuple[str, str, dict[str, Any]]]] = defaultdict(list)  # key -> [(relation, state, line)]
    for key, e in ctx.pool["entities"].items():
        if e["kind"] == "meta" or (e["kind"] == "skill"):
            continue  # skills and meta gems are combos and triggers, handled separately
        if not ctx.entity_ok(key, prof):
            continue
        for line in ctx.lines_of(key):
            if not ctx.line_ok(line, prof):
                continue
            variant = line.get("variant")
            if variant and variant[0] in prof["produces"] and _variant_rule(*variant):
                by_entity[key].append(("transforms", variant[0], line))
                continue  # the line changes what the state does: no damage words needed, the game's definition says what it adds
            unmet = _unmet(line, produced)
            if unmet - set(prof["consumes"]):
                continue  # a condition the skill never meets ("when you kill a Bleeding Enemy" for a skill that cannot Bleed)
            if line["downside"] or (not line["offense"] and not line["outputs"] and not line["convert"] and not line["swap"]):
                continue  # a cost or a defence is not what makes a concept
            for s in line["inputs"] & produced - {"hit", "kill"}:
                by_entity[key].append(("uses", s, line))
            for s in line["outputs"] & set(prof["consumes"]):
                by_entity[key].append(("feeds", s, line))
            for s in line["modifies"] & set(prof["produces"]):
                by_entity[key].append(("scales", s, line))
            if line["convert"] and (line["convert"][0] in prof["dtypes"] or line["convert"][0] == "any") and line["convert"][1] not in prof["dtypes"]:
                by_entity[key].append(("converts", line["convert"][1], line))
            cats = line["categories"] & prof["categories"]
            if cats and line["offense"]:
                by_entity[key].append(("names", sorted(cats)[0], line))
            if line["weapons"] and ctx.weapon and line["offense"]:
                by_entity[key].append(("weapon", ctx.weapon, line))
            if line["swap"]:
                by_entity[key].append(("swap", "weapon_set", line))
            if line["trigger_skill"] and line["inputs"] & produced:
                by_entity[key].append(("triggers", sorted(line["inputs"] & produced, key=lambda x: (x in ("hit", "kill"), x))[0], line))
    order = {"triggers": 0, "transforms": 1, "converts": 1, "feeds": 2, "uses": 3, "swap": 4, "scales": 5, "names": 6, "weapon": 7}
    for key, links in by_entity.items():
        e = ctx.pool["entities"][key]
        links.sort(key=lambda x: (order[x[0]], not re.search(r"damage|speed|critical|penetrat", x[2]["text"], re.I), -idf.get(x[1], 0.5)))
        rel, state, line = links[0]
        lines = list(dict.fromkeys(id(l[2]) for l in links))
        line_objs = {id(l[2]): l[2] for l in links}
        ev_lines = [line_objs[i] for i in lines[:3]]
        evidence = [_evidence(ctx, l) for l in ev_lines]
        name = ctx.name_of(key)
        rb = sorted({r for l in ev_lines for r in l["rule_benders"]})
        uses = sorted({s for r, s, _ in links if r == "uses"})
        mods = sorted({s for r, s, _ in links if r == "scales"} | {m for l in ev_lines for m in _targets(l)})
        conditions = [_condition(s) for s in uses if s not in ("hit", "kill")]
        explicit = all(_explicit(prof, s) for s in uses) if uses else True
        if rel == "transforms":
            cand = _transform(ctx, prof, key, name, state, line, evidence, rb)
        elif rel == "uses" or rel == "triggers":
            ev_prod = [_prod_ev(prof, s) for s in uses[:2]]
            family = "trigger" if rel == "triggers" else (
                "ailment" if state in AILMENTS else "stacking" if state in STACKABLE else "conditional")  # fmt: skip
            needs = [] if explicit else [f"{prof['name']} has no explicit source of {_label(s)}: it relies on the rule quoted in the evidence, so the build may need added chance or buildup" for s in uses if not _explicit(prof, s)]
            hyp = (f"{prof['name']} {'produces' if explicit else 'may produce'} {', '.join(_label(s) for s in uses)}; {name} {'triggers' if rel == 'triggers' else 'pays off'} on that, "
                   f"so the skill's own output turns into {', '.join(mods) or 'extra effect'} without another button.")  # fmt: skip
            title = f"{prof['name']} + {name}: {'trigger on' if rel == 'triggers' else 'exploit'} {_label(state)}"
            cand = _make(ctx, prof, family, [key], [*ev_prod, *evidence], title=title, hypothesis=hyp, produces=uses, consumes=uses, modifies=mods,
                         triggers=[line["trigger_skill"]] if rel == "triggers" and line["trigger_skill"] else [], states=uses, extra_req=needs,
                         conditions=conditions, targets=mods, measurable=rel != "triggers", strength=sum(idf.get(s, .5) for s in uses) + (0.6 if explicit else 0),
                         rule_benders=rb)  # fmt: skip
        elif rel == "feeds":
            need = sorted({s for r, s, _ in links if r == "feeds"})
            ev_need = [prof["consumes"][s]["evidence"] for s in need if s in prof["consumes"]]
            hyp = f"{prof['name']} needs {', '.join(_label(s) for s in need)}; {name} produces it, so the skill can be used more often or harder."
            cand = _make(ctx, prof, "enabler", [key], [*ev_need, *evidence], title=f"{name} feeds {prof['name']} {_label(state)}", hypothesis=hyp,
                         produces=need, consumes=need, modifies=mods, states=need, targets=mods or ["uses per minute"], measurable=False,
                         strength=sum(idf.get(s, .5) for s in need) + 0.8, rule_benders=rb)  # fmt: skip
        elif rel == "converts":
            src, dst = line["convert"]
            follow = [st for st, _ in ctx.pool["keyword_rules"].get(dst, [])]
            hyp = (f"{prof['name']} deals {', '.join(sorted(prof['dtypes']))} damage; {name} turns {src if src != 'any' else 'its'} damage into {dst.title()}, "
                   f"which changes what the hit can inflict ({', '.join(_label(s) for s in follow) or 'new damage type'}) and which modifiers scale it.")  # fmt: skip
            extra = "as extra" in line["text"].lower()
            title = f"{prof['name']} converted to {dst.title()} with {name}"
            if extra:
                title = f"{prof['name']} plus extra {dst.title()} from {name}"
                hyp = f"{name} may add {dst.title()} damage to {prof['name']} while keeping its original damage. Check the conditions and compare hit types."
            cand = _make(ctx, prof, "conversion", [key], evidence, title=title, hypothesis=hyp,
                         produces=follow, modifies=[f"{src}+{dst}" if extra else f"{src}->{dst}"], states=[dst, *follow], targets=["damage per second", *(f"{_label(s)} chance" for s in follow[:1])],
                         strength=idf.get(dst, .5) + 0.9, rule_benders=rb)  # fmt: skip
        elif rel == "swap":
            hyp = f"{name} changes what a second weapon set can do: keep {prof['name']} on one set and put a different setup on the other."
            cand = _make(ctx, prof, "weapon_swap", [key], evidence, title=f"Weapon-set play with {name}", hypothesis=hyp, modifies=["weapon set"],
                         states=["weapon_set"], targets=["uptime of the second set's bonus"], measurable=False, strength=0.9, rule_benders=rb)  # fmt: skip
        elif rel == "scales":
            scaled = sorted({s for r, s, _ in links if r == "scales"})
            fam = "ailment" if set(scaled) & AILMENTS else "conventional"
            hyp = f"{prof['name']} already applies {', '.join(_label(s) for s in scaled)}; {name} makes that stronger: a direct, low-risk upgrade."
            cand = _make(ctx, prof, fam, [key], [*(_prod_ev(prof, s) for s in scaled[:1]), *evidence], title=f"Scale {prof['name']}'s {_label(scaled[0])} with {name}",
                         hypothesis=hyp, produces=scaled, modifies=mods or scaled, states=scaled, targets=[f"{_label(s)} damage or magnitude" for s in scaled],
                         strength=0.4 + 0.5 * sum(idf.get(s, .5) for s in scaled) + (0.5 if all(_explicit(prof, s) for s in scaled) else 0), rule_benders=rb)  # fmt: skip
        else:  # names a category of the skill, or its weapon
            what = state if rel == "names" else f"{ctx.weapon} skills"
            fam = "overlooked_unique" if e["kind"] == "unique" and (rb or rel == "names") else "conventional"
            hyp = f"{name} changes {what} directly, and {prof['name']} is one: check whether the change applies to this skill."
            cand = _make(ctx, prof, fam, [key], evidence, title=f"{prof['name']} with {name}", hypothesis=hyp, modifies=mods or [what], states=[what],
                         targets=mods or ["damage per second"], strength=0.35 + (0.4 if rb else 0) + (0.2 if rel == "names" else 0), rule_benders=rb)  # fmt: skip
        if e["kind"] == "unique" and cand["family"] in ("ailment", "conditional", "stacking", "conversion") and rb:
            cand["family"] = "overlooked_unique"
        out.append(cand)
    return out


def _variant_rule(state: str, word: str) -> dict[str, Any] | None:
    """The game's own definition of a state variant ("Spectral Impale"), or None when the game does not define it."""
    try:
        from poe2_mcp import keywords

        row = keywords.lookup(f"{word} {_label(state)}") or keywords.lookup(f"{word}{state}")
    except Exception:  # noqa: BLE001 - the definitions are optional evidence
        return None
    return row if row and str(row.get("term", "")).lower().startswith(word.lower()) else None


def _transform(ctx: _Context, prof: dict[str, Any], key: str, name: str, state: str, line: dict[str, Any],
               evidence: list[dict[str, Any]], rb: list[str]) -> _Cand:
    """A passive or item that turns the skill's own state into a variant: the variant's definition is the evidence, never
    a damage estimate. PoB2 does not model such variants, so the concept is tested in play."""
    word = line["variant"][1]
    rule = _variant_rule(state, word) or {}
    term = str(rule.get("term") or f"{word} {_label(state)}")
    more = [_evidence(ctx, l) for l in ctx.lines_of(key) if l is not line and state in l["inputs"]]
    keyword = {"source": f"keyword:{term.replace(' ', '')}", "name": term, "kind": "keyword", "text": str(rule.get("definition") or "")}
    needs: list[str] = []
    if state == "impale":
        # Always required, whatever the keyword text reads today: a skill that can Impale does not Extract its own Impales,
        # and only Attack Hits Extract. Without this the concept would promise Extraction the build never makes.
        needs.append(f"Impales are Extracted only by Attack Hits that cannot inflict Impale themselves: {prof['name']} needs a second skill, an Attack that does not Impale, to Extract them"
                     if not prof.get("is_attack") else f"Hits that can inflict Impale cannot Extract it: use a second Attack that does not Impale to Extract what {prof['name']} stores")
    hyp = (f"{prof['name']} inflicts {_label(state)}; {name} makes them {term}s, which the game defines as: {keyword['text'] or 'see the quoted line'} "
           f"The value depends on how much each {_label(state)} stores and how often they are Extracted, which PoB2 does not count.")
    return _make(ctx, prof, "conditional", [key], [_prod_ev(prof, state), *evidence, *more, keyword], title=f"{prof['name']} + {name}: {term}s",
                 hypothesis=hyp, produces=[state], consumes=[state], modifies=[term.lower()], states=[state], extra_req=needs,
                 conditions=[_condition(state)], targets=[f"damage from Extracting {term}s"], measurable=False,
                 strength=1.2 + (0.4 if _explicit(prof, state) else 0), rule_benders=[*rb, "state_variant"])  # fmt: skip


def _stacking(ctx: _Context, prof: dict[str, Any]) -> list[_Cand]:
    """Payoffs that grow per point of a stat, paired with the strongest data source of that stat."""
    out: list[_Cand] = []
    produced = set(prof["produces"]) | set(prof["events"])
    payoffs: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sources: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for key, e in ctx.pool["entities"].items():
        if e["kind"] in ("skill", "meta") or not ctx.entity_ok(key, prof):
            continue
        for line in ctx.lines_of(key):
            if not ctx.line_ok(line, prof):
                continue
            for ax in line["stack"]:
                if _unmet(line, produced | {ax}):
                    continue
                if line["offense"] and not line["downside"]:
                    if not line["categories"] or line["categories"] & prof["categories"]:
                        payoffs[ax].append(line)
            for ax, pat in _AXIS_SOURCE.items():
                if pat.search(line["text"]):
                    sources[ax].append(line)
            for s in line["outputs"]:
                if s in _STACK_AXES and not _unmet(line, produced):
                    sources[s].append(line)
    rank = {"unique": 0, "keystone": 1, "ascendancy": 1, "notable": 2, "support": 3}
    for ax, lines in payoffs.items():
        if ax in SKILL_RESOURCES and ax not in prof["produces"] and ax not in prof["consumes"]:
            continue
        if ax not in _AXIS_SOURCE and ax not in prof["produces"] and ax not in prof["consumes"] and not sources.get(ax):
            continue  # a resource (Combo, Glory, Rage) that nothing this build does creates
        lines.sort(key=lambda l: (rank.get(ctx.pool["entities"][l["key"]]["kind"], 4), -len(l["rule_benders"]), l["text"]))
        for pay in lines[:2]:
            src = next((s for s in sorted(sources.get(ax, []), key=lambda l: (rank.get(ctx.pool["entities"][l["key"]]["kind"], 4), l["text"])) if s["key"] != pay["key"]), None)
            keys = [pay["key"]] + ([src["key"]] if src else [])
            ev = [_evidence(ctx, pay)] + ([_evidence(ctx, src)] if src else [])
            name = ctx.name_of(pay["key"])
            label = ax.replace("_", " ")
            hyp = (f"{name} grows {prof['name']}'s {', '.join(_targets(pay)) or 'power'} per point of {label}"
                   + (f"; {ctx.name_of(src['key'])} adds {label}, so test their combined effect against either alone" if src else "; check the next breakpoint before investing") + ".")
            out.append(_make(ctx, prof, "stacking", keys, ev, title=f"Stack {label} for {prof['name']} ({name})", hypothesis=hyp, consumes=[ax], modifies=_targets(pay),
                             states=[f"stack:{ax}"], extra_req=[] if src else [f"Extra {label} from gear or passives"], targets=_targets(pay) or ["damage per second"],
                             strength=0.7 + (0.3 if src else 0) + 0.3 * len(pay["rule_benders"]), rule_benders=pay["rule_benders"]))  # fmt: skip
    return out


def _chains(ctx: _Context, prof: dict[str, Any]) -> list[_Cand]:
    """Skill makes A; one entity turns A into B in a single line; another uses B. Also damage conversion into an ailment payoff."""
    idf = _idf(ctx.pool)
    produced = set(prof["produces"]) | (set(prof["events"]) - {"spend_mana"})
    by_input: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ok: dict[str, bool] = {}

    def good(key: str) -> bool:
        if key not in ok:
            e = ctx.pool["entities"][key]
            ok[key] = e["kind"] not in ("skill", "meta") and ctx.entity_ok(key, prof)
        return ok[key]

    for ln in ctx.pool["lines"]:
        for s in ln["inputs"]:
            by_input[s].append(ln)
    out: list[_Cand] = []
    seen: set[tuple[str, str]] = set()
    for a in sorted(produced):
        for l1 in by_input.get(a, []):
            if not l1["outputs"] or _unmet(l1, produced) or not good(l1["key"]) or not ctx.line_ok(l1, prof):
                continue
            for b in sorted(l1["outputs"] - produced - {"hit", "kill"}):
                payoffs = [l2 for l2 in by_input.get(b, []) if l2["key"] != l1["key"] and (l2["offense"] or l2["outputs"]) and not l2["downside"] and not _unmet(l2, produced | {b}) and good(l2["key"]) and ctx.line_ok(l2, prof)]
                skill_uses = b in prof["consumes"]
                if not payoffs and not skill_uses:
                    continue
                payoffs.sort(key=lambda l: (-int(l["offense"]), -len(l["rule_benders"]), l["text"]))
                for l2 in payoffs[:2] or [None]:
                    sig = (l1["key"], l2["key"] if l2 else "skill")
                    if sig in seen:
                        continue
                    seen.add(sig)
                    n1 = ctx.name_of(l1["key"])
                    n2 = ctx.name_of(l2["key"]) if l2 else prof["name"]
                    keys = [l1["key"]] + ([l2["key"]] if l2 else [])
                    ev = [_prod_ev(prof, a), _evidence(ctx, l1)] + ([_evidence(ctx, l2)] if l2 else [prof["consumes"][b]["evidence"]])
                    hyp = (f"{prof['name']} {'produces' if _explicit(prof, a) else 'may produce'} {_label(a)}; {n1} turns {_label(a)} into {_label(b)}; "
                           f"{n2} {'uses' if l2 else 'consumes'} {_label(b)}" + (f" for {', '.join(_targets(l2))}" if l2 and _targets(l2) else "") + ".")
                    cond = [_condition(b)] if b in STATES and l2 and b in l2["inputs"] else []
                    spent = bool(l2 and re.search(r"consum|spen[dt]|expend", l2["text"], re.I) and b not in prof["consumes"])
                    out.append(_make(ctx, prof, "chain", keys, ev, title=f"{prof['name']} -> {_label(b)} via {n1} -> {n2}", hypothesis=hyp, produces=[a, b],
                                     consumes=[a, b], modifies=_targets(l2) if l2 else [], triggers=[b], states=[a, b],
                                     extra_req=([] if _explicit(prof, a) else [f"{prof['name']} needs a reliable source of {_label(a)} (only implied by the quoted rule)"])
                                     + ([f"Something in the build that spends {_label(b)}"] if spent else []),
                                     conditions=cond, targets=(_targets(l2) if l2 else []) or ["damage per second"], measurable=bool(l2) and not l1["trigger_skill"],
                                     strength=0.6 + idf.get(b, .5) + idf.get(a, .5) + (0.4 if _explicit(prof, a) else 0),
                                     rule_benders=[*l1["rule_benders"], *(l2["rule_benders"] if l2 else [])]))  # fmt: skip
    # Damage conversion that unlocks an ailment the skill did not have, and a payoff for that ailment.
    for ln in ctx.pool["lines"]:
        conv = ln["convert"]
        if not conv or conv[1] in prof["dtypes"] or not (conv[0] in prof["dtypes"] or conv[0] == "any") or _unmet(ln, produced) or not good(ln["key"]) or not ctx.line_ok(ln, prof):
            continue
        for state, sentence in ctx.pool["keyword_rules"].get(conv[1], []):
            if state in prof["produces"]:
                continue
            payoffs = [l2 for l2 in by_input.get(state, []) if l2["key"] != ln["key"] and (l2["offense"] or l2["outputs"]) and not l2["downside"] and not _unmet(l2, produced | {state}) and good(l2["key"]) and ctx.line_ok(l2, prof)]
            payoffs.sort(key=lambda l: (-len(l["rule_benders"]), l["text"]))
            for l2 in payoffs[:1]:
                sig = (ln["key"], l2["key"])
                if sig in seen:
                    continue
                seen.add(sig)
                n1, n2 = ctx.name_of(ln["key"]), ctx.name_of(l2["key"])
                ev = [_evidence(ctx, ln), {"source": f"keyword:{state}", "name": _label(state), "kind": "keyword", "text": sentence}, _evidence(ctx, l2)]
                hyp = f"{n1} turns {prof['name']}'s {conv[0] if conv[0] != 'any' else ''} damage into {conv[1].title()}; {conv[1].title()} hits cause {_label(state)} (game rule quoted); {n2} pays off on {_label(state)}."
                out.append(_make(ctx, prof, "chain", [ln["key"], l2["key"]], ev, title=f"{prof['name']}: convert to {conv[1].title()} for {_label(state)} ({n1} + {n2})",
                                 hypothesis=re.sub(r"\s+", " ", hyp), produces=[state], consumes=[state], modifies=[f"{conv[0]}->{conv[1]}", *_targets(l2)], states=[conv[1], state],
                                 conditions=[_condition(state)], targets=_targets(l2) or ["damage per second"],
                                 strength=1.0 + idf.get(state, .5), rule_benders=[*ln["rule_benders"], *l2["rule_benders"]]))  # fmt: skip
    return out


_META_EVENT = (
    (re.compile(r"critically hit", re.I), "crit", None),
    (re.compile(r"freeze, shock,? or ignite", re.I), "elemental_ailment", None),
    (re.compile(r"kill\w* (?:an )?enem\w* with melee", re.I), "kill", "melee"),
    (re.compile(r"hit enemies with melee", re.I), "hit", "melee"),
    (re.compile(r"stun enemies with melee", re.I), "heavy_stun", "melee"),
    (re.compile(r"\bspend mana\b", re.I), "spend_mana", None),
    (re.compile(r"\bblock\b", re.I), "block", None),
    (re.compile(r"dodge roll", re.I), "dodge", None),
)


def _triggers(ctx: _Context, prof: dict[str, Any]) -> list[_Cand]:
    """Meta gems: the skill fills one's Energy (socket a spell), or the skill itself is what the meta gem uses."""
    out: list[_Cand] = []
    produced = set(prof["produces"]) | set(prof["events"])
    spells = [
        (k, e) for k, e in ctx.pool["entities"].items()
        if e["kind"] == "skill" and e["gem_type"] == "Spell" and "Triggerable" in e["skill_types"] and "CreatesMinion" not in e["skill_types"] and e["availability"] == "craftable"
        and ctx.entity_ok(k, prof) and e["name"] != prof["name"]
    ]  # fmt: skip
    for key, e in ctx.pool["entities"].items():
        if e["kind"] != "meta" or not ctx.entity_ok(key, prof):
            continue
        desc = e["description"]
        ev = [{"source": key, "name": e["name"], "kind": "meta", "text": s} for s in _sentences(desc)[:2]]
        m = re.search(r"gains? Energy when ([^.]+?)(?:,? and |\.|$)", desc, re.I)
        if m and re.search(r"triggers? socketed (\w+ )?spells?", desc, re.I):
            for pat, event, needs in _META_EVENT:
                if not pat.search(m.group(1)):
                    continue
                fits = (event == "elemental_ailment" and bool({"freeze", "shock", "ignite"} & produced)) or event in produced
                if event in ("block", "dodge") or not fits or (needs and needs not in prof["categories"]):
                    break
                element = re.search(r"triggers? socketed (fire|cold|lightning|chaos) spells", desc, re.I)
                pick = _pick_spell(ctx, prof, spells, element.group(1).lower() if element else None)
                if not pick:
                    break
                skey, sname, why = pick
                src_states = sorted({"freeze", "shock", "ignite"} & produced) if event == "elemental_ailment" else [event]
                hyp = f"{prof['name']} makes {', '.join(_label(s) for s in src_states)} as it is used; {e['name']} turns that into Energy and casts {sname} for free{why}."
                out.append(_make(ctx, prof, "trigger", [key, skey], [*(_prod_ev(prof, s) for s in src_states[:1]), *ev],
                                 title=f"{prof['name']} fuels {e['name']} -> {sname}", hypothesis=hyp, produces=src_states, triggers=[sname], states=["meta:" + event],
                                 extra_req=["Spirit for the meta gem's reservation", f"{sname} socketed in {e['name']}"], targets=["triggers per minute", "added damage from the triggered spell"],
                                 measurable=False, strength=1.1 + (0.4 if all(_explicit(prof, s) for s in src_states) else 0), text_blob=desc))  # fmt: skip
                break
        # The meta gem uses socketed skills of a kind this skill is ("socketed Mace Skill", "Socketed Melee Attack").
        sock = re.search(r"uses? (?:a |copies of )?socketed ([\w ]+?)(?: skills?| attacks?)?(?: once| for|,|\.| then|$)", desc, re.I)
        if sock:
            words = sock.group(1).lower()
            kinds = {w for w in _CATEGORY_WORDS if w in words} | ({"mace"} if "mace" in words else set()) | ({"projectile"} if "projectile" in words else set())
            ok = ("mace" in kinds and ctx.weapon and "Mace" in ctx.weapon) or bool(kinds - {"mace"} and (kinds - {"mace"}) <= prof["categories"])
            if ok and prof["is_attack"]:
                needs = sorted(analyze_line(desc)["inputs"] & set(STATES))
                feeders = _feeders(ctx, prof, needs)
                keys = [key, *(k for k, _ in feeders)]
                fev = [ev_ for _, ev_ in feeders]
                hyp = (f"{e['name']} uses a socketed {sock.group(1)} skill; {prof['name']} qualifies, so it is used a second way without pressing it"
                       + (f". It consumes {', '.join(_label(s) for s in needs)}" + (f", which {', '.join(ctx.name_of(k) for k, _ in feeders)} produces" if feeders else "") if needs else "") + ".")
                out.append(_make(ctx, prof, "trigger", keys, [*ev, *fev], title=f"Socket {prof['name']} into {e['name']}", hypothesis=hyp, consumes=needs, triggers=[prof["name"]],
                                 states=["proxy:" + e["name"]], extra_req=[f"{prof['name']} socketed in {e['name']}"], targets=["damage from the proxy uses", "uses per minute"],
                                 measurable=False, strength=1.2 + 0.2 * len(feeders), text_blob=desc))  # fmt: skip
    return out


def _feeders(ctx: _Context, prof: dict[str, Any], states: list[str]) -> list[tuple[str, dict[str, Any]]]:
    found = []
    for s in states:
        for key, e in ctx.pool["entities"].items():
            if e["kind"] in ("meta",) or not ctx.entity_ok(key, prof):
                continue
            line = next((l for l in ctx.lines_of(key) if s in l["outputs"] and ctx.line_ok(l, prof) and not _unmet(l, set(prof["produces"]) | set(prof["events"])) and (l["inputs"] & (set(prof["produces"]) | set(prof["events"])) or e["kind"] == "skill")), None)
            if line:
                found.append((key, _evidence(ctx, line)))
                break
    return found


def _pick_spell(ctx: _Context, prof: dict[str, Any], spells: list[tuple[str, dict[str, Any]]], element: str | None) -> tuple[str, str, str] | None:
    """The triggered spell with the most data links to the main skill: it uses what the skill applies, or feeds what it needs."""
    produced = set(prof["produces"])
    best: tuple[float, str, str, str] | None = None
    for key, e in spells:
        if element and element not in e["tags"]:
            continue
        first = ctx.lines_of(key)[:1]
        if any(_unmet(l, produced | set(prof["events"])) & set(STATES) for l in first):
            continue  # its main action needs a corpse, a Frozen enemy or something else the build does not make
        score, why = 0.0, ""
        for line in ctx.lines_of(key):
            use = line["inputs"] & produced
            feed = line["outputs"] & set(prof["consumes"])
            use = use or (line["mentions"] & produced & ENEMY_STATES)
            if use:
                score += 2.0
                why = why or f", and {e['name']} uses the {_label(sorted(use)[0])} the main skill applies"
            if feed:
                score += 2.0
                why = why or f", and {e['name']} supplies {_label(sorted(feed)[0])} the main skill needs"
            if line["outputs"] - produced:
                score += 0.3
        score += 0.5 * len(prof["dtypes"] & set(e["tags"]))
        cand = (score, key, e["name"], why)
        if best is None or (cand[0], cand[2]) > (best[0], best[2]) and cand[0] > best[0]:
            best = cand
    if not best or best[0] < 2.0:
        return None  # no spell has a data link to the main skill; a damage-type match alone is not a concept
    return best[1], best[2], best[3]


def _combos(ctx: _Context, prof: dict[str, Any], ranked_names: set[str]) -> list[_Cand]:
    """A second active skill that makes what the main skill needs, or uses what it leaves behind."""
    idf = _idf(ctx.pool)
    produced = set(prof["produces"])
    out: list[_Cand] = []
    for key, e in ctx.pool["entities"].items():
        if e["kind"] != "skill" or e["name"] == prof["name"] or not ctx.entity_ok(key, prof):
            continue
        if e["gem_type"] not in ("Attack", "Spell", "Buff", "Warcry", "Mark", "Totem", "Banner", "Minion", "Trap"):
            continue
        for line in ctx.lines_of(key):
            if not ctx.line_ok(line, prof):
                continue
            feed = (line["outputs"] & set(prof["consumes"])) - {"hit", "kill"}
            use = (line["inputs"] & produced) - {"hit", "kill", "heavy_stun"} if prof["produces"] else set()
            use = {s for s in use if _explicit(prof, s) or s in AILMENTS}
            if not (feed or use):
                continue
            states = sorted(feed or use)
            if feed:
                hyp = f"{e['name']} produces {', '.join(_label(s) for s in states)}, which {prof['name']} needs: press it first, then {prof['name']}."
                ev = [_evidence(ctx, line), *(prof["consumes"][s]["evidence"] for s in states if s in prof["consumes"])]
            else:
                hyp = f"{prof['name']} applies {', '.join(_label(s) for s in states)}; {e['name']} cashes it in: {prof['name']} sets up, {e['name']} finishes."
                ev = [*(_prod_ev(prof, s) for s in states[:1]), _evidence(ctx, line)]
            out.append(_make(ctx, prof, "combo", [key], ev, title=f"{prof['name']} + {e['name']} ({_label(states[0])})", hypothesis=hyp, produces=states, consumes=states,
                             states=["combo:" + states[0]], targets=["damage over a full rotation"], measurable=False,
                             strength=0.6 + sum(idf.get(s, .5) for s in states) + (0.3 if e["name"] in ranked_names else 0), rule_benders=line["rule_benders"]))  # fmt: skip
            break
    return out


def _mined(ctx: _Context, prof: dict[str, Any], focus: str) -> tuple[list[_Cand], str]:
    """Modifier hits from the mining scan (patch changes first), checked against the same restrictions as everything else."""
    try:
        discovery_mining = importlib.import_module("poe2_mcp.discovery_mining")
    except Exception:  # noqa: BLE001 - optional module
        return [], "unavailable"
    explicit = [s for s, v in prof["produces"].items() if v.get("explicit")]
    queries = [focus] if focus else [_label(s).lower().split()[0] for s in sorted(explicit)[:2]] or [""]
    hits: list[dict[str, Any]] = []
    try:
        res = discovery_mining.scan_modifiers(ctx.conn, focus or "", changed_only=True, limit=40)
        hits += list((res or {}).get("hits") or [])
        for q in queries:
            res = discovery_mining.scan_modifiers(ctx.conn, q, changed_only=False, limit=25)
            hits += list((res or {}).get("hits") or [])
    except Exception as exc:  # noqa: BLE001 - a broken optional scan must not break concept generation
        return [], f"error: {type(exc).__name__}: {exc}"[:160]
    produced = set(prof["produces"]) | set(prof["events"])
    out: list[_Cand] = []
    seen: set[str] = set()
    for hit in hits:
        key = _resolve_hit(ctx, hit)
        if not key or key in seen or not ctx.entity_ok(key, prof) or ctx.pool["entities"][key]["kind"] in ("skill", "meta"):
            continue
        texts = [str(e.get("text") or "") for e in hit.get("evidence") or [] if not str(e.get("text") or "").startswith("[")]
        texts = list(dict.fromkeys(t for t in texts if t)) or [l["text"] for l in ctx.lines_of(key)]
        change = hit.get("change") if str(hit.get("change") or "").lower() not in ("", "unknown", "unchanged", "same", "none") else None
        for t in texts:
            line = {"key": key, "text": t.strip(), **analyze_line(t.strip())}
            if not ctx.line_ok(line, prof) or _unmet(line, produced) or line["downside"] or not (line["offense"] or line["outputs"]):
                continue
            links = ((line["inputs"] & produced) - {"hit", "kill"}) | (line["modifies"] & set(prof["produces"])) | (line["categories"] & prof["categories"])
            if not links:
                continue
            seen.add(key)
            ev = {**_evidence(ctx, line), "mined_patterns": list(hit.get("patterns") or [])[:4], **({"change": change} if change else {})}
            name = ctx.name_of(key)
            fam = "patch_change" if change else ("ailment" if links & AILMENTS else "conditional")
            pats = ", ".join(hit.get("pattern_labels") or hit.get("patterns") or [])
            hyp = (f"{name} {'differs from the previous index' if change else 'has unusual wording (' + pats + ')' if pats else 'was flagged by the modifier scan'} "
                   f"and reads on {', '.join(_label(s) for s in sorted(links))}, which {prof['name']} has: an under-tested interaction worth measuring.")  # fmt: skip
            out.append(_make(ctx, prof, fam, [key], [*(_prod_ev(prof, s) for s in sorted(links & produced)[:1]), ev], title=f"{'Index change' if change else 'Unusual modifier'}: {name} with {prof['name']}",
                             hypothesis=hyp, produces=sorted(links & produced), modifies=_targets(line), states=sorted(links), targets=_targets(line) or ["damage per second"],
                             conditions=[_condition(s) for s in sorted(links & line["inputs"]) if s in STATES],
                             strength=0.7 + (0.6 if change else 0) + 0.1 * len(hit.get("patterns") or []), rule_benders=line["rule_benders"] or list(hit.get("patterns") or [])[:2]))  # fmt: skip
            break
    return out, "used"


def _resolve_hit(ctx: _Context, hit: dict[str, Any]) -> str | None:
    """The pool entity of a mining hit: passives by node id, gems by metadata id, uniques by name and base."""
    ents = ctx.pool["entities"]
    hid = str(hit.get("id") or "")
    if hid in ents:
        return hid
    prov = hit.get("provenance") or {}
    kind = str(hit.get("kind") or hid.partition(":")[0]).lower()
    if kind in ("passive", "notable", "keystone", "ascendancy") and str(prov.get("key", "")).isdigit():
        k = f"passive:{prov['key']}"
        return k if k in ents else None
    if kind in ("gem", "support", "skill"):
        k = f"gem:{prov.get('key') or hid.partition(':')[2]}"
        return k if k in ents else None
    if kind == "unique":
        name, _, base = hid.partition(":")[2].partition("|")
        name = name or str(hit.get("name") or "")
        base = base or str(prov.get("base_type") or "")
        for k, e in ents.items():
            if e["kind"] == "unique" and e["name"] == name and (not base or e["base"] == base):
                return k
    return None


# ---------------------------------------------------------------------------------------------------------------------------
# Scoring and selection
# ---------------------------------------------------------------------------------------------------------------------------


def _score(c: _Cand, mode: str, focus_words: list[str], style: str) -> int:
    base = _MODE_WEIGHTS[mode].get(c["family"], 15)
    s = base + 22.0 * min(c["_strength"], 2.0)
    s += 4 * min(len(c["_rb"]), 2) * (1.5 if mode == "creative" else 1.0)
    s += 3 * min(len(c["evidence"]), 4)
    if focus_words and any(w in c["_blob"] for w in focus_words):
        s += 15
    if style == "clear" and _CLEAR_RE.search(c["_blob"]):
        s += 7
    if style == "boss" and _BOSS_RE.search(c["_blob"]):
        s += 7
    if c["cost"] == "needs_drop":
        s -= 4 if mode == "creative" else 7
    s -= 3 * max(0, len(c["requirements"]) - 3)
    if not c["test"]["pob_measurable"]:
        s -= 2
    return int(max(1, min(99, round(s))))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:28]


def _select(cands: list[_Cand], limit: int, locked_skill: bool) -> list[_Cand]:
    cands = sorted(cands, key=lambda c: (-c["discovery_score"], c["title"]))
    picked: list[_Cand] = []
    fam_n: dict[str, int] = defaultdict(int)
    state_n: dict[str, int] = defaultdict(int)
    skill_n: dict[str, int] = defaultdict(int)
    used_keys: set[str] = set()
    used_titles: set[str] = set()
    pool = list(cands)
    while pool and len(picked) < limit:
        best, best_v = None, None
        for c in pool:
            primary = c["_keys"][0] if c["_keys"] else c["title"]
            if primary in used_keys or c["title"] in used_titles or fam_n[c["family"]] >= 3:
                continue
            v = c["discovery_score"] - 13 * fam_n[c["family"]] - 6 * sum(state_n[s] for s in c["_states"][:2]) - (0 if locked_skill else 4 * skill_n[c["skill"]])
            if best_v is None or v > best_v:
                best, best_v = c, v
        if best is None:
            # Every family is at its cap: relax the cap rather than stop with room left.
            rest = [c for c in pool if (c["_keys"][0] if c["_keys"] else c["title"]) not in used_keys and c["title"] not in used_titles]
            if not rest:
                break
            best = rest[0]
        pool.remove(best)
        picked.append(best)
        fam_n[best["family"]] += 1
        skill_n[best["skill"]] += 1
        for s in best["_states"][:2]:
            state_n[s] += 1
        if best["_keys"]:
            used_keys.add(best["_keys"][0])
        used_titles.add(best["title"])
    return picked


def _baseline(ctx: _Context, prof: dict[str, Any]) -> _Cand:
    row = prof["row"]
    granted = ctx.granted_by(prof["name"]) if prof["availability"] == "non_craftable" else []
    ev = [{"source": prof["key"], "name": prof["name"], "kind": "skill", "text": s} for s in _sentences(prof["description"])[:2]]
    if row.get("damage") is not None:
        ev.append({"source": "rank_main_skills", "name": prof["name"], "kind": "measured",
                   "text": f"Measured alone by PoB2 with a plain {row.get('weapon') or 'weapon'} and no supports: {row['damage']} (order only, not a build's damage)"})  # fmt: skip
    reqs = [f"{prof['name']} as the main skill" + (f" with a {ctx.weapon}" if ctx.weapon else "")]
    for flag, text in (("attributes_missing", "Attributes or Spirit short at this level: {v}"), ("needs_resource", "Needs {v} built by another skill"),
                       ("needs_setup", "Needs setup (a corpse, frozen enemy or built-up Combo) before it is at full power"), ("held_down", "Held down: PoB2's number is too high")):  # fmt: skip
        if row.get(flag):
            reqs.append(row["setup_requirement"] if flag == "needs_setup" and row.get("setup_requirement")
                        else text.format(v=row[flag]))
    for k in granted[:1]:
        reqs.extend(_requirements_for(ctx, k))
    c = _make(ctx, prof, "baseline", list(granted[:1]), ev, title=f"Baseline: {prof['name']}" + (f" ({ctx.weapon})" if ctx.weapon else ""),
              hypothesis=f"{prof['name']} with the supports and passives a measured draft picks is the control: every other concept must beat it to count.",
              produces=sorted(prof["produces"]), consumes=sorted(prof["consumes"]), extra_req=reqs[:1] + reqs[1:], targets=["damage per second", "clear and boss damage"])  # fmt: skip
    c["requirements"] = list(dict.fromkeys(reqs + c["requirements"]))
    c["test"] = {"steps": f"Draft a stage with {prof['name']} as the main skill at this level and record its damage, mana sustain and defences.",
                 "falsified_if": "Not falsifiable: this is the reference the other concepts are measured against", "pob_measurable": True, "conditions": []}
    c["discovery_score"] = 0
    return c


_GRANTS_RE = re.compile(r"Grants Skill: (?:Level \d+ )?(.+)$")


def limit_reason(conn: sqlite3.Connection, concept: dict[str, Any], limits: dict[str, Any] | None) -> str | None:
    """Why a concept breaks the player's no_minions or no_totems limit: its skill, a support, secondary or meta skill it adds,
    or a skill granted by its unique or passive. None when the concept is allowed (or no such limit is set)."""
    wanted = _pl.normalize_limits(limits) if limits else {}
    if wanted.get("no_swap") and concept.get("family") == "weapon_swap":
        return "Requires swapping weapons."
    if not any(wanted.get(k) for k in _pl.EXCLUSION_LIMITS):
        return None
    if reason := _pl.excluded_skill(str(concept.get("skill") or ""), wanted, conn):
        return reason
    entities = _base_pool(conn)["entities"]
    for change in concept.get("interventions") or [concept.get("intervention") or {}]:
        kind, name = change.get("kind"), str(change.get("name") or "")
        if kind in ("support", "skill", "meta"):
            if reason := _pl.excluded_skill(name, wanted, conn):
                return reason
            continue
        entity = entities.get(str(change.get("entity_key") or ""))
        for line in (entity or {}).get("lines") or []:
            m = _GRANTS_RE.match(line["text"])
            if m and (reason := _pl.excluded_skill(m.group(1).strip(), wanted, conn)):
                return f"{name} grants {m.group(1).strip()}: {reason}"
    return None


def _row_weapon(row: dict[str, Any]) -> str:
    label = str(row.get("weapon") or "")
    return {"Wand, or any caster weapon": "Wand"}.get(label, label)


def generate_concepts(
    conn: sqlite3.Connection,
    *,
    ranked_rows: list[dict[str, Any]],
    class_name: str,
    weapon_type: str = "",
    main_skill: str = "",
    playstyle: str = "",
    level: int = 85,
    mode: str = "creative",
    limit: int = 14,
    focus: str = "",
    ascendancy: str = "",
    player_limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Distinct, evidence-backed build concepts for a class (and weapon, main skill) with a baseline at index 0.

    `ranked_rows` are rank_main_skills rows (its skills plus with_weapons_unusual_for_the_class). A locked `main_skill` is used by
    every concept; a locked `weapon_type` excludes other weapons' skills, uniques and modifier lines. Concepts carry only data
    evidence and a falsification test, never a damage estimate. `player_limits` no_minions (no_pets) and no_totems remove ranked
    skills, interventions and secondary skills the player will not use before concepts are chosen; a locked main skill they rule
    out is an error."""
    if not class_name or not str(class_name).strip():
        raise ValueError("class_name is required.")
    mode_key = _MODE_ALIASES.get(str(mode or "").strip().lower())
    if mode_key is None:
        raise ValueError("mode is one of: creative, balanced, conventional.")
    style = draft_preferences.resolve_playstyle(playstyle)
    limit = max(1, min(int(limit or 14), 30))
    level = max(1, min(int(level or 85), 100))
    weapon = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if str(weapon_type or "").strip() else None
    pool = _base_pool(conn)
    ctx = _Context(conn, pool, class_name, ascendancy, weapon, level)
    rows = [r for r in (ranked_rows or []) if isinstance(r, dict) and r.get("skill")]
    limits = _pl.normalize_limits(player_limits) if player_limits else {}
    excluding = limits.get("no_swap") or any(limits.get(k) for k in _pl.EXCLUSION_LIMITS)
    excluded: dict[str, str] = {}
    if excluding:
        for r in rows:
            if reason := _pl.excluded_skill(str(r["skill"]), limits, conn):
                excluded[str(r["skill"])] = reason
        rows = [r for r in rows if str(r["skill"]) not in excluded]

    def gem_weapons(name: str) -> list[str]:
        r = conn.execute("SELECT weapon_types FROM gems WHERE LOWER(name) = ? LIMIT 1", (name.lower(),)).fetchone()
        return [w for w in (r["weapon_types"] if r else "").split(", ") if w and w != "None"]

    def matches_weapon(r: dict[str, Any]) -> bool:
        return not weapon or _row_weapon(r) == weapon or weapon in gem_weapons(str(r["skill"]))

    notes: list[str] = []
    if main_skill and main_skill.strip():
        exact = conn.execute(
            "SELECT name, availability FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' AND unique_triggered = 0 AND availability != 'retired_or_unavailable' LIMIT 1",
            (main_skill.strip().lower(),),
        ).fetchone()
        if not exact:
            names = [r[0] for r in conn.execute("SELECT name FROM gems WHERE gem_type != 'Support' AND availability != 'retired_or_unavailable'")]
            close = draft_preferences.closest_skill_names(main_skill, names)
            raise ValueError(f"'{main_skill}' is not an available active skill." + (f" Did you mean: {', '.join(close)}?" if close else ""))
        skill_name = exact["name"]
        if excluding and (reason := _pl.excluded_skill(skill_name, limits, conn)):
            raise ValueError(f"{reason} Pick another main skill or change the limit.")
        if exact["availability"] == "non_craftable" and not ctx.granted_by(skill_name):
            raise ValueError(f"{skill_name} cannot be cut from a gem and nothing a {ctx.class_name}{' ' + ctx.ascendancy if ctx.ascendancy else ''} can use grants it.")
        wts = gem_weapons(skill_name)
        if weapon and wts and weapon not in wts:
            raise ValueError(f"{skill_name} cannot be used with a {weapon} (it needs {', '.join(wts)}). Keep the weapon and pick another skill, or drop the weapon.")
        row = next((r for r in rows if str(r["skill"]).lower() == skill_name.lower()), None)
        if row is None:
            notes.append(f"{skill_name} was not in the ranked rows, so the baseline has no measured number.")
        if not weapon:
            weapon = (_row_weapon(row) if row and _row_weapon(row) in _WEAPON_ITEM_CLASSES else None) or (wts[0] if len(wts) == 1 else None)
            ctx.weapon = weapon
        skills = [(skill_name, row)]
        locked = True
    else:
        usable = [r for r in rows if matches_weapon(r)]
        if not usable:
            raise ValueError("No ranked skill matches the request" + (f" with a {weapon}" if weapon else "")
                             + (" and the player's limits (no minions or totems)" if excluded else "") + ": run rank_main_skills for it first.")
        first = next((r for r in usable if not (r.get("attributes_missing") or r.get("needs_resource")
                                                or r.get("setup_requirement"))), usable[0])
        skills = [(str(first["skill"]), first)]
        seen_fam = {draft_preferences.family(first)}
        for r in usable:
            if len(skills) >= 4:
                break
            fam = draft_preferences.family(r)
            if str(r["skill"]) != skills[0][0] and fam not in seen_fam and not r.get("attributes_missing"):
                seen_fam.add(fam)
                skills.append((str(r["skill"]), r))
        for r in usable:  # at least two skills to vary when the weapon has only one family
            if len(skills) >= 3:
                break
            if all(str(r["skill"]) != s for s, _ in skills) and not r.get("attributes_missing"):
                skills.append((str(r["skill"]), r))
        locked = False

    focus_words = [w for w in re.findall(r"[a-z]{3,}", (focus or "").lower())]
    ranked_names = {str(r["skill"]) for r in rows}
    profiles = []
    for name, row in skills:
        try:
            profiles.append(_skill_profile(conn, pool, name, row, ctx.weapon))
        except ValueError as exc:
            notes.append(str(exc))
    if not profiles:
        raise ValueError("None of the ranked skills is an available gem.")
    baseline = _baseline(ctx, profiles[0])

    cands: list[_Cand] = []
    mining = "skipped"
    for i, prof in enumerate(profiles):
        found = [*_single_step(ctx, prof), *_stacking(ctx, prof), *_chains(ctx, prof), *_triggers(ctx, prof), *_combos(ctx, prof, ranked_names)]
        if i == 0:
            mined, mining = _mined(ctx, prof, focus)
            found += mined
        elif not locked:
            ev = [{"source": prof["key"], "name": prof["name"], "kind": "skill", "text": s} for s in _sentences(prof["description"])[:2]]
            row = prof["row"]
            if row.get("damage") is not None:
                ev.append({"source": "rank_main_skills", "name": prof["name"], "kind": "measured", "text": f"Measured alone by PoB2: {row['damage']} (order only)"})
            found.append(_make(ctx, prof, "alt_skill", [], ev, title=f"Conventional alternative: {prof['name']} ({draft_preferences.family(row)})",
                               hypothesis=f"{prof['name']} is a different kind of {ctx.weapon or ''} skill high in the measured order: the safe second option to compare.",
                               produces=sorted(prof["produces"]), targets=["damage per second"], strength=0.3))  # fmt: skip
        if i > 0:
            for c in found:
                c["_strength"] *= 0.85  # the main skill comes first; the others add variety
        cands.extend(c for c in found if discovery_scope.plausible(prof, c))
    if excluding:
        kept = []
        for c in cands:
            if reason := limit_reason(conn, c, limits):
                excluded.setdefault(c["title"], reason)
            else:
                kept.append(c)
        cands = kept
    for c in cands:
        c["discovery_score"] = _score(c, mode_key, focus_words, style)
    families_found: dict[str, int] = defaultdict(int)
    for c in cands:
        families_found[c["family"]] += 1
    picked = _select(cands, limit - 1, locked)
    _add_paths(ctx, picked)
    picked = [c for c in picked if not c.get("_unreachable")]
    concepts = [baseline, *picked]
    ids: set[str] = set()
    for i, c in enumerate(concepts):
        base = f"c{i:02d}-{c['family']}-{_slug(c['intervention']['name'] if c.get('intervention') else c['skill'])}"
        cid = base
        n = 2
        while cid in ids:
            cid, n = f"{base}-{n}", n + 1
        ids.add(cid)
        c["id"] = cid
        c["test"]["compare_to"] = None if i == 0 else concepts[0].get("id")
    for c in concepts:
        c["test"]["compare_to"] = None if c is baseline else baseline["id"]
    prototypes = _prototypes(picked)
    out_concepts = [{k: v for k, v in c.items() if not k.startswith("_")} for c in concepts]
    for c in out_concepts:
        if not c.get("intervention"):
            c.pop("intervention", None)
    result: dict[str, Any] = {
        "class_name": ctx.class_name,
        **({"ascendancy": ctx.ascendancy} if ctx.ascendancy else {}),
        **({"weapon_type": ctx.weapon} if ctx.weapon else {}),
        **({"main_skill": profiles[0]["name"]} if locked else {}),
        "locked": {"class": True, "weapon": bool(weapon_type and str(weapon_type).strip()), "main_skill": locked},
        "mode": mode_key,
        **({"playstyle": style} if style else {}),
        **({"focus": focus} if focus else {}),
        "level": level,
        "skills_considered": [p["name"] for p in profiles],
        "concepts": out_concepts,
        "baseline_id": baseline["id"],
        "prototype_ids": [c["id"] for c in prototypes],
        "pool": {"lines_indexed": len(pool["lines"]), "candidates": len(cands), "families_found": dict(sorted(families_found.items()))},
        "sources": {"mining": mining, "keyword_rules": bool(pool["keyword_rules"])},
        "how_to_read": HOW_TO_READ,
    }
    if len(concepts) < min(limit, 10):
        result["shortfall"] = (
            f"Only {len(concepts) - 1} distinct evidence-backed concepts survived the restrictions"
            + (f" (main skill {profiles[0]['name']}" + (f", {ctx.weapon}" if ctx.weapon else "") + ")" if locked else "")
            + ". No templates were added to pad the list."
        )
    if excluding:
        result["player_limits"] = {k: limits[k] for k in _pl.EXCLUSION_LIMITS if limits.get(k)}
        result["excluded_by_player_limits"] = [{"name": k, "reason": v} for k, v in list(excluded.items())[:20]]
        result["excluded_count"] = len(excluded)
    if notes:
        result["notes"] = notes
    return result


def _add_paths(ctx: _Context, picked: list[_Cand]) -> None:
    """Passive point cost from the class start for tree passives, so 'cheap' means reachable."""
    for c in picked:
        for i in c.get("interventions") or []:
            if i["kind"] != "passive" or "node_id" not in i:
                continue
            try:
                path = db.find_shortest_passive_path(ctx.conn, [ctx.start_node], i["node_id"], class_name=ctx.class_name)
            except Exception:  # noqa: BLE001 - path cost is a hint
                continue
            if not path.get("found"):
                c["_unreachable"] = True
                continue
            i["path_points"] = int(path.get("extra_points") or 0)
            c["requirements"] = [r + f" (about {i['path_points']} points from the {ctx.class_name} start)" if r.endswith(i["name"]) and "points from" not in r else r for r in c["requirements"]]
            if i["path_points"] > 25 and c["cost"] == "cheap":
                c["cost"] = "far_on_tree"


def _prototypes(picked: list[_Cand]) -> list[_Cand]:
    order = sorted(picked, key=lambda c: (not c["test"]["pob_measurable"], -c["discovery_score"], c["title"]))
    out: list[_Cand] = []
    fams: set[str] = set()
    for c in order:
        if c["family"] not in fams and c["family"] != "alt_skill":
            out.append(c)
            fams.add(c["family"])
        if len(out) >= 5:
            return out
    for c in order:
        if c not in out:
            out.append(c)
        if len(out) >= 5:
            break
    return out
