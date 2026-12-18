"""Build, verify, and publish the Patch 1.0.0 Shadow Dagger guide (Lv 1 -> 1st Ascendancy).

Run from anywhere with the project venv:

    .venv/Scripts/python.exe scripts/build_dagger_guide.py

The script is the single source of truth for the guide. Before publishing it checks, and refuses to
publish on any failure:

* every prefix of the passive allocation order is a connected, legal tree from the Shadow start
  (and the Assassin start for ascendancy points);
* the passive points used at each leveling step fit the level + quest-point budget;
* every gem and gear base recommended at each step is usable at that character level and with the
  Dexterity / Intelligence the tree has given you by then (PoB2's own gem requirement formula and
  base requirement data), with gear-dependent picks called out separately;
* both PoB2 stage builds and one PoB2 build per leveling checkpoint report no unmet attributes.

The leveling "Passives Next" text and the passive milestones are generated from the same node list,
so the walkthrough, milestones, and the rendered tree order cannot drift apart.
"""

from __future__ import annotations

import functools
import math
import re
import sqlite3
import sys
from collections import deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_mcp.config import DB_PATH, POB2_SRC_DIR  # noqa: E402
from poe2_mcp.feel_audit import audit_build_feel  # noqa: E402
from poe2_mcp.guide_schema import (  # noqa: E402
    BuildGuideSpec,
    ChecklistItem,
    GearSlotPriority,
    LevelingStep,
    ProgressionStageSpec,
    SkillGroupSpec,
    VerificationTest,
    decode_guide_share_code,
)
from poe2_mcp.mechanic_sandbox import audit_unparsed_mods  # noqa: E402
from poe2_mcp.pob_client import PoB2Client  # noqa: E402
from poe2_mcp.profiles import build_progression_config, evaluate_build_scenarios  # noqa: E402
from poe2_mcp.tree_layout import _resolve_node_display, load_tree_layout  # noqa: E402
from poe2_mcp.web_guide import list_guides, publish_guide  # noqa: E402


SLUG = "shadow-dagger-day1-ascendancy1"
SNIPER = "Sniper's Mark"
CLASS_NAME = "Shadow"
ASCENDANCY = "Assassin"
SHADOW_START = 44683
ASSASSIN_START = 5162

# ---------------------------------------------------------------------------
# Passive plan. Point N is MAIN_ORDER[N - 1]; the class start costs nothing.
# Damage first inside Shadow's start wheel; the Dex -> Int pair next to Nimble Hands at Pts 8-9 (Lv 9-10), exactly
# when Wind Dancer (21 Dex) and the 4th Int support (20 Int support total) need it; then the attribute
# "highway" out of the wheel, which doubles as the Dex/Int Act 2 daggers, gems and supports need.
# ---------------------------------------------------------------------------
STAGE1_MAIN = [
    10364,  # Pt 1  Attack Damage
    42857,  # Pt 2  Attack Damage
    7576,   # Pt 3  Attack Damage
    33866,  # Pt 4  Attack Damage
    49220,  # Pt 5  Nimble Hands (+5 Dex / +5 Int)
    4157,   # Pt 6  Critical Damage
    34168,  # Pt 7  Assassinate
    53960,  # Pt 8  Attribute -> Dex (Wind Dancer level 4 needs 21 Dex)
    8975,   # Pt 9  Attribute -> Int (a 4th Int support, Cold Attunement, makes the support total 20 Int)
    14725,  # Pt 10 Skill Speed
    34233,  # Pt 11 Careful Planning
    21336,  # Pt 12 Evasion and Energy Shield
    62984,  # Pt 13 Mindful Awareness
    58182,  # Pt 14 Life on Kill
    7344,   # Pt 15 Reaping
    61196,  # Pt 16 Attribute -> Dex
    56045,  # Pt 17 Attribute -> Dex
]
STAGE2_MAIN = [
    11604,  # Pt 18 Attribute -> Int
    17088,  # Pt 19 Attribute -> Int
    42750,  # Pt 20 Attack Damage
    37691,  # Pt 21 Attack Damage
    56453,  # Pt 22 Killer Instinct
    62841,  # Pt 23 Evasion and Energy Shield
    53941,  # Pt 24 Shimmering
    11871,  # Pt 25 Damage vs Blinded
    53471,  # Pt 26 Damage vs Blinded
    11836,  # Pt 27 Damage vs Blinded
    32721,  # Pt 28 Distracted Target
    16387,  # Pt 29 Attribute -> Dex
    16705,  # Pt 30 Attribute -> Int
    34621,  # Pt 31 Critical Damage (toward Oath of the Brotherhood)
]
ASC_ORDER = [
    ASSASSIN_START,
    49159,  # Asc 1 Critical Hits against Unique Targets
    12799,  # Asc 2 Reaper's Touch
]
MAIN_ORDER = STAGE1_MAIN + STAGE2_MAIN
STAGE1_NODES = [SHADOW_START] + STAGE1_MAIN
STAGE2_NODES = STAGE1_NODES + STAGE2_MAIN + ASC_ORDER

ATTR_SWITCHES: dict[int, str] = {
    53960: "dex",
    8975: "int",
    61196: "dex",
    56045: "dex",
    11604: "int",
    17088: "int",
    16387: "dex",
    16705: "int",
}

# Next Act 3 route continues from the Stage 2 tree (verified by BFS in plan_problems / next_targets).
NEXT_TARGETS = ["Oath of the Brotherhood", "Silent Steps", "Perandus Heirloom", "Blighted Blade"]

# Campaign quest passive points (PoB2 Data/QuestRewards.lua `questPoints`): (area level, points, source).
QUEST_POINTS = [
    (10, 2, "Crowbell (Hunting Grounds)"),
    (12, 2, "Una's Lute (Ogham Farmlands)"),
    (25, 2, "Kabala Clan Relic (Keth)"),
    (28, 2, "The Final Letter (Deshar)"),
]

# Gear attributes used to cover gear-gated picks. Minimum rolls only, never a lucky one:
# Jade Amulet implicit +(10-15) Dex, Lesser Adept Rune +6 Dex, Lesser Robust Rune +6 Str (armour/weapon socket).
JADE_AMULET_MIN_DEX = 10
LESSER_ADEPT_RUNE_DEX = 6
LESSER_ROBUST_RUNE_STR = 6
GEAR_BONUS: dict[str, dict[str, int]] = {
    "jade": {"dex": JADE_AMULET_MIN_DEX},
    "jade+adept": {"dex": JADE_AMULET_MIN_DEX + LESSER_ADEPT_RUNE_DEX},
    "robust": {"str": LESSER_ROBUST_RUNE_STR},
}

STAGE1_LEVEL = 14
STAGE2_LEVEL = 26

# One checkpoint per leveling step. `levels` is the step's (first, last) character level; checks run with
# the passive points you have on reaching the first level (no quest points from that level yet) and at the
# end of the step. `groups` are the socket groups in use at the end of the step: (active gem, gem level,
# supports). PoB2 rules: an active gem's Str/Dex/Int requirement scales with its level; every socketed
# support adds 5 of its colour's attribute to one combined "Support Gems" requirement; items add their base
# requirement; the highest single source per attribute must be met.
# `alt_groups` are documented alternatives (checked together with `groups`, which is stricter).
# `gear_gated` entries need the named minimum-roll gear on top of the tree and are verified to be gated.
# `start_levels` delays upgrades for attributes even if character level already permits them.

CHECKPOINTS: list[dict[str, Any]] = [
    {"step": "lv1-riverbank", "levels": (1, 1), "points": 0,
     "groups": [("Dagger Stab", 1, []), ("Shroud", 1, [])],
     "bases": {}},
    {"step": "lv2-clearfell", "levels": (2, 2), "points": 1,
     "groups": [("Dagger Stab", 1, ["Rapid Attacks I"]), ("Shroud", 1, []), ("Ethereal Knives", 1, [])],
     "bases": {"Gloves": "Gauze Wraps"}},
    {"step": "lv3-4-mudburrow", "levels": (3, 4), "points": 3,
     "groups": [("Dagger Stab", 2, ["Rapid Attacks I"]), ("Shroud", 2, ["Conceal"]),
                ("Ethereal Knives", 2, ["Find Weakness"])],
     "bases": {"Gloves": "Gauze Wraps"}},
    {"step": "lv5-6-redvale", "levels": (5, 6), "points": 5,
     "groups": [("Dagger Stab", 3, ["Rapid Attacks I", "Execute I"]), ("Shroud", 3, ["Conceal", "Volatile Shades"]),
                ("Ethereal Knives", 3, ["Find Weakness"])],
     "bases": {"Weapon 1": "Crone Knife", "Weapon 2": "Crone Knife", "Gloves": "Gauze Wraps", "Boots": "Frayed Shoes"}},
    {"step": "lv7-9-cemetery", "levels": (7, 9), "points": 8,
     "groups": [("Blade of Night", 3, ["Concentrated Area", "Rapid Attacks I"]), ("Dagger Stab", 3, ["Execute I"]),
                ("Shroud", 3, ["Conceal", "Volatile Shades"]), ("Ethereal Knives", 3, ["Find Weakness"])],
     "bases": {"Weapon 1": "Crone Knife", "Weapon 2": "Crone Knife", "Gloves": "Gauze Wraps", "Boots": "Frayed Shoes"},
     "other_bases": ["Jade Amulet"]},
    {"step": "lv10-11-freythorn", "levels": (10, 11), "points": 12,
     "groups": [("Blade of Night", 4, ["Concentrated Area", "Rapid Attacks I", "Cold Attunement"]),
                ("Dagger Stab", 4, ["Execute I"]), ("Shroud", 4, ["Conceal", "Volatile Shades"]),
                ("Ethereal Knives", 4, ["Find Weakness"]), ("Wind Dancer", 4, [])],
     "alt_groups": [("Herald of Ice", 4, []), ("Jagged Edge", 4, [])],
     "bases": {"Weapon 1": "Simple Dagger", "Weapon 2": "Crone Knife", "Body Armour": "Waxed Jacket",
               "Helmet": "Face Mask", "Gloves": "Gauze Wraps", "Boots": "Frayed Shoes"}},
    {"step": "lv12-14-geonor", "levels": (12, STAGE1_LEVEL), "points": len(STAGE1_MAIN),
     "groups": [("Blade of Night", 5, ["Concentrated Area", "Rapid Attacks I", "Cold Attunement"]),
                ("Dagger Stab", 5, ["Execute I"]), ("Shroud", 5, ["Conceal", "Volatile Shades"]),
                ("Ethereal Knives", 5, ["Find Weakness"]), ("Wind Dancer", 4, [])],
     "bases": {"Weapon 1": "Simple Dagger", "Weapon 2": "Crone Knife", "Body Armour": "Waxed Jacket",
               "Helmet": "Face Mask", "Gloves": "Gauze Wraps", "Boots": "Frayed Shoes"},
     "other_bases": ["Sapphire Ring", "Iron Ring", "Jade Amulet", "Antler Focus"]},
    {"step": "lv15-16-vastiri", "levels": (15, 16), "points": 19,
     "groups": [("Blade of Night", 5, ["Concentrated Area", "Rapid Attacks I", "Cold Attunement"]),
                ("Shadow Assault", 5, ["Crescendo I"]), ("Whispers of the Damned", 5, []),
                ("Shroud", 5, ["Conceal", "Volatile Shades"]), ("Ethereal Knives", 5, ["Find Weakness"]),
                ("Wind Dancer", 4, [])],
     "alt_groups": [("Cobra Lash", 5, ["Pierce I"])],
     "bases": {"Weapon 1": "Simple Dagger", "Weapon 2": "Skinning Knife", "Body Armour": "Marabout Garb",
               "Helmet": "Hooded Mask", "Gloves": "Linen Wraps", "Boots": "Threaded Shoes"}},
    {"step": "lv17-19-mawdun", "levels": (17, 19), "points": 22,
     "groups": [("Blade of Night", 6, ["Concentrated Area", "Cold Attunement", "Mana Leech"]),
                ("Shadow Assault", 6, ["Crescendo I", "Rapid Attacks I"]), ("Whispers of the Damned", 6, []),
                ("Shroud", 6, ["Second Wind I", "Conceal", "Explosive Retreat"]), ("Wind Dancer", 5, [])],
     "bases": {"Weapon 1": "Simple Dagger", "Weapon 2": "Skinning Knife", "Body Armour": "Marabout Garb",
               "Helmet": "Hooded Mask", "Gloves": "Linen Wraps", "Boots": "Threaded Shoes"}},
    {"step": "lv20-22-keth", "levels": (20, 22), "points": 25,
     "groups": [("Blade of Night", 7, ["Concentrated Area", "Cold Attunement", "Mana Leech"]),
                ("Shadow Assault", 7, ["Crescendo I", "Rapid Attacks I"]), ("Whispers of the Damned", 7, []),
                ("Shroud", 7, ["Second Wind I", "Conceal", "Explosive Retreat"]), ("Wind Dancer", 5, [])],
     "bases": {"Weapon 1": "Moon Dagger", "Weapon 2": "Skinning Knife", "Body Armour": "Marabout Garb",
               "Helmet": "Hooded Mask", "Gloves": "Linen Wraps", "Boots": "Threaded Shoes"}},
    {"step": "lv22-26-trial1", "levels": (23, STAGE2_LEVEL), "points": len(MAIN_ORDER),
     "groups": [("Blade of Night", 8, ["Concentrated Area", "Cold Attunement", "Mana Leech"]),
                ("Shadow Assault", 8, ["Crescendo I", "Rapid Attacks I"]),
                ("Shadow Extraction", 7, ["Execute I", "Maim"]), ("Whispers of the Damned", 8, []),
                ("Shroud", 8, ["Second Wind I", "Conceal", "Explosive Retreat"]), ("Wind Dancer", 6, [])],
     "alt_groups": [("Cobra Lash", 8, ["Pierce I"])],
     "gear_gated": [(SNIPER, 7, ["Mark of Siphoning I"], "jade"), (None, 0, ["Life Leech I"], "robust")],
     "start_levels": {"Wind Dancer": 5, "Cobra Lash": 7},
     "bases": {"Weapon 1": "Moon Dagger", "Weapon 2": "Skinning Knife", "Body Armour": "Marabout Garb",
               "Helmet": "Hooded Mask", "Gloves": "Linen Wraps", "Boots": "Threaded Shoes"},
     "other_bases": ["Jade Amulet", "Golden Hoop"]},
    {"step": "lv27-28-act3-handoff", "levels": (27, 28), "points": len(MAIN_ORDER),
     "groups": [("Blade of Night", 8, ["Concentrated Area", "Cold Attunement", "Mana Leech"]),
                ("Shadow Assault", 8, ["Crescendo I", "Rapid Attacks I"]),
                ("Shadow Extraction", 7, ["Execute I", "Maim"]), ("Whispers of the Damned", 8, []),
                ("Shroud", 8, ["Second Wind I", "Conceal", "Explosive Retreat"]), ("Wind Dancer", 6, [])],
     "gear_gated": [("Herald of Plague", 8, [], "jade+adept")],
     "bases": {"Weapon 1": "Engraved Knife", "Weapon 2": "Moon Dagger", "Body Armour": "Wayfarer Jacket",
               "Helmet": "Hooded Mask", "Gloves": "Linen Wraps", "Boots": "Threaded Shoes"}},
]

STAGE_END_STEPS = {"lv12-14-geonor": STAGE1_NODES, "lv22-26-trial1": STAGE2_NODES}


# ---------------------------------------------------------------------------
# Data helpers (PoB2 game data + project DB). Pure Python, no PoB2 process needed.
# ---------------------------------------------------------------------------
def pob_round(x: float) -> int:
    """PoB's round(): floor(x + 0.5)."""
    return int(math.floor(x + 0.5))


def gem_stat_requirement(req_level: int, weight: int, is_support: bool) -> int:
    """Port of PoB2 calcLib.getGemStatRequirement (Modules/CalcTools.lua)."""
    if weight == 0 or is_support:
        return 0
    req = pob_round((5 + (req_level - 3) * 1.7) * (weight / 100) ** 0.9) + 4
    return 0 if req < 8 else req


@functools.lru_cache(maxsize=1)
def gem_data() -> dict[str, dict[str, Any]]:
    """Parse PoB2 Data/Gems.lua + Data/Skills/*.lua into {gem name: tier, weights, support, level reqs}."""
    gems_src = (POB2_SRC_DIR / "Data" / "Gems.lua").read_text(encoding="utf-8")
    level_reqs: dict[str, dict[int, int]] = {}
    for f in sorted((POB2_SRC_DIR / "Data" / "Skills").glob("*.lua")):
        text = f.read_text(encoding="utf-8")
        for m in re.finditer(r'\nskills\["([^"]+)"\] = \{(.*?)\n\}', text, re.S):
            lv = re.findall(r"\[(\d+)\] = \{[^\n]*?levelRequirement = (\d+)", m.group(2))
            if lv:
                level_reqs[m.group(1)] = {int(a): int(b) for a, b in lv}
    out: dict[str, dict[str, Any]] = {}
    for block in re.split(r'\n\t\["Metadata/', gems_src):
        name = re.search(r'\n\t\tname = "([^"]+)"', block)
        if not name or name.group(1) in out:
            continue

        def _num(key: str) -> int:
            m = re.search(rf"\b{key} = (\d+)", block)
            return int(m.group(1)) if m else 0

        gem_type = re.search(r'gemType = "([^"]+)"', block)
        ge = re.search(r'grantedEffectId = "([^"]+)"', block)
        out[name.group(1)] = {
            "tier": _num("Tier"),
            "str": _num("reqStr"),
            "dex": _num("reqDex"),
            "int": _num("reqInt"),
            "support": bool(gem_type and gem_type.group(1) == "Support"),
            "level_reqs": level_reqs.get(ge.group(1), {}) if ge else {},
        }
    return out


def gem_requirements(name: str, level: int) -> dict[str, int]:
    g = gem_data()[name]
    req_level = g["level_reqs"].get(level, 0)
    return {
        "level": req_level,
        "str": gem_stat_requirement(req_level, g["str"], g["support"]),
        "dex": gem_stat_requirement(req_level, g["dex"], g["support"]),
        "int": gem_stat_requirement(req_level, g["int"], g["support"]),
    }


@functools.lru_cache(maxsize=1)
def base_data() -> dict[str, dict[str, int]]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT name, req_level, req_str, req_dex, req_int FROM bases").fetchall()
    out: dict[str, dict[str, int]] = {}
    for name, lvl, s, d, i in rows:
        out.setdefault(name, {"level": lvl, "str": s, "dex": d, "int": i})
    return out


@functools.lru_cache(maxsize=1)
def class_base_attributes() -> dict[str, int]:
    with sqlite3.connect(DB_PATH) as conn:
        s, d, i = conn.execute(
            "SELECT base_str, base_dex, base_int FROM classes WHERE name = ?", (CLASS_NAME,)
        ).fetchone()
    return {"str": s, "dex": d, "int": i}


@functools.lru_cache(maxsize=1)
def tree() -> tuple[dict[int, dict[str, Any]], dict[int, set[int]]]:
    nodes = load_tree_layout()["nodes"]
    adj: dict[int, set[int]] = {}
    for nid, n in nodes.items():
        for tid, _orb in n["conns"]:
            tn = nodes.get(tid)
            if tn is None or (tn["asc"] or "") != (n["asc"] or ""):
                continue
            adj.setdefault(nid, set()).add(tid)
            adj.setdefault(tid, set()).add(nid)
    return nodes, adj


def node_name(nid: int) -> str:
    nodes, _ = tree()
    return _resolve_node_display(nodes[nid], CLASS_NAME)[0]


def node_stats(nid: int) -> list[str]:
    nodes, _ = tree()
    return _resolve_node_display(nodes[nid], CLASS_NAME)[1]


_ATTR_RE = re.compile(r"^\+(\d+) to (Strength|Dexterity|Intelligence)(?: and (Strength|Dexterity|Intelligence))?$")
_ATTR_KEY = {"Strength": "str", "Dexterity": "dex", "Intelligence": "int"}


def tree_attributes(points: int) -> dict[str, int]:
    """Class base attributes + attributes granted by the first `points` nodes of MAIN_ORDER."""
    nodes, _ = tree()
    attrs = dict(class_base_attributes())
    for nid in MAIN_ORDER[:points]:
        if nodes[nid]["kind"] == "attr":
            attrs[ATTR_SWITCHES[nid]] += 5
            continue
        for line in node_stats(nid):
            m = _ATTR_RE.match(line.strip())
            if m:
                for key in (m.group(2), m.group(3)):
                    if key:
                        attrs[_ATTR_KEY[key]] += int(m.group(1))
    return attrs


def support_colour(name: str) -> str:
    g = gem_data()[name]
    weights = {k: g[k] for k in ("str", "dex", "int") if g[k]}
    if not g["support"] or len(weights) != 1:
        raise ValueError(f"{name} is not a single-attribute support gem")
    return next(iter(weights))


Group = tuple[str | None, int, list[str]]


def setup_requirements(groups: list[Group], bases: list[str]) -> dict[str, int]:
    """PoB2 attribute requirement of a whole setup: highest single source per attribute.

    Sources: each active gem (level-scaled), the combined support total (5 per socketed support of that
    colour), and each equipped base.
    """
    req = {"str": 0, "dex": 0, "int": 0}
    support_total = {"str": 0, "dex": 0, "int": 0}
    for active, level, supports in groups:
        if active:
            for k, v in gem_requirements(active, level).items():
                if k in req:
                    req[k] = max(req[k], v)
        for sup in supports:
            support_total[support_colour(sup)] += 5
    for k in req:
        req[k] = max(req[k], support_total[k])
    for base in bases:
        b = base_data()[base]
        for k in req:
            req[k] = max(req[k], b[k])
    return req


def start_points(cp: dict[str, Any]) -> int:
    """Points on reaching the step's first level, before that level's quest points."""
    lo = cp["levels"][0]
    return min(cp["points"], points_available(lo - 1) + (1 if lo > 1 else 0))


def starting_loadout(cp: dict[str, Any], previous: dict[str, Any]) -> tuple[list[Group], list[str]]:
    """Keep the preceding rank or equipped base until its replacement unlocks."""
    lo = cp["levels"][0]
    prior = {a: lv for a, lv, _ in previous.get("groups", []) + previous.get("alt_groups", [])}
    groups = []
    for active, rank, supports in cp["groups"] + cp.get("alt_groups", []):
        if gem_requirements(active, rank)["level"] > lo:
            rank = prior.get(active, rank)
        groups.append((active, cp.get("start_levels", {}).get(active, rank), supports))
    equipped = dict(previous.get("bases", {}))
    for slot, name in cp["bases"].items():
        if base_data()[name]["level"] <= lo:
            equipped[slot] = name
    return groups, list(equipped.values())


def points_available(level: int) -> int:
    return max(0, level - 1) + sum(p for lvl, p, _src in QUEST_POINTS if level >= lvl)


def first_level_for_point(point: int) -> int:
    for lvl in range(1, 101):
        if points_available(lvl) >= point:
            return lvl
    raise ValueError(point)


def _path_lengths_to_targets(allocated: set[int]) -> dict[str, int]:
    nodes, adj = tree()
    targets = {node_name(n): n for n in nodes if not nodes[n]["asc"] and node_name(n) in NEXT_TARGETS}
    dist = {n: 0 for n in allocated}
    q = deque(allocated)
    while q:
        u = q.popleft()
        for v in adj.get(u, ()):
            if v not in dist and not nodes[v]["asc"] and nodes[v]["kind"] != "start":
                dist[v] = dist[u] + 1
                q.append(v)
    return {name: dist[nid] for name, nid in targets.items() if nid in dist}


def next_targets() -> dict[str, int]:
    """Points still needed after Stage 2 to reach each Act 3 target notable."""
    return _path_lengths_to_targets({n for n in STAGE2_NODES if n not in ASC_ORDER})


# ---------------------------------------------------------------------------
# Plan verification (pure Python).
# ---------------------------------------------------------------------------
def plan_problems() -> list[str]:
    problems: list[str] = []
    nodes, adj = tree()

    # 1) Every prefix of the allocation order is a connected tree from the class / ascendancy start.
    for label, order, start in (("main", [SHADOW_START] + MAIN_ORDER, SHADOW_START), ("ascendancy", ASC_ORDER, ASSASSIN_START)):
        if order[0] != start:
            problems.append(f"{label} order must begin at start node {start}")
        have: set[int] = set()
        for i, nid in enumerate(order):
            if nid not in nodes:
                problems.append(f"{label} node {nid} not in tree")
                continue
            if nid in have:
                problems.append(f"{label} node {nid} allocated twice")
            if have and not (adj.get(nid, set()) & have):
                problems.append(f"{label} prefix {i}: node {nid} ({node_name(nid)}) not adjacent to an earlier node")
            have.add(nid)
    for nid in MAIN_ORDER:
        if nid not in nodes:
            continue
        if nodes[nid]["asc"] or nodes[nid]["kind"] == "start":
            problems.append(f"main node {nid} is not a paid main-tree node")
        if (nodes[nid]["kind"] == "attr") != (nid in ATTR_SWITCHES):
            problems.append(f"attribute switch mismatch for node {nid}")
    if STAGE2_NODES[: len(STAGE1_NODES)] != STAGE1_NODES:
        problems.append("Stage 1 order is not a prefix of Stage 2 order")
    if any(nodes[n]["asc"] != ASCENDANCY for n in ASC_ORDER):
        problems.append("ascendancy nodes must belong to Assassin")

    # 2) Points fit the level + quest budget, and checkpoints advance monotonically.
    prev_points = -1
    for cp in CHECKPOINTS:
        lo, hi = cp["levels"]
        if not 1 <= lo <= hi:
            problems.append(f"{cp['step']}: bad level range {cp['levels']}")
        if cp["points"] > points_available(hi):
            problems.append(f"{cp['step']}: {cp['points']} points > {points_available(hi)} available at Lv {hi}")
        if cp["points"] < prev_points:
            problems.append(f"{cp['step']}: points decrease")
        prev_points = cp["points"]
    for step, stage_nodes in STAGE_END_STEPS.items():
        cp = next(c for c in CHECKPOINTS if c["step"] == step)
        paid = len([n for n in stage_nodes if n != SHADOW_START and n not in ASC_ORDER])
        if cp["points"] != paid:
            problems.append(f"{step}: checkpoint points {cp['points']} != stage paid nodes {paid}")
    if points_available(STAGE1_LEVEL) < len(STAGE1_MAIN) or points_available(STAGE2_LEVEL) < len(MAIN_ORDER):
        problems.append("stage passive count exceeds level budget")

    # 3) Gems, supports and bases are usable at the start and end of every step with tree-only attributes;
    #    gear-gated picks need their named minimum-roll gear and are NOT covered by the tree alone.
    gems = gem_data()
    bases = base_data()
    for idx, cp in enumerate(CHECKPOINTS):
        lo, hi = cp["levels"]
        prior_errors = len(problems)
        groups: list[Group] = list(cp["groups"]) + list(cp.get("alt_groups", []))
        gated: list[tuple[str | None, int, list[str], str]] = list(cp.get("gear_gated", []))
        base_names = list(cp.get("bases", {}).values()) + list(cp.get("other_bases", []))
        seen_supports: list[str] = []
        for active, glv, supports in groups + [(a, lv, sups) for a, lv, sups, _k in gated]:
            seen_supports += supports
            for g in ([active] if active else []) + supports:
                if g not in gems:
                    problems.append(f"{cp['step']}: unknown gem {g}")
            if active and active in gems:
                if glv < max(1, gems[active]["tier"]):
                    problems.append(f"{cp['step']}: {active} level {glv} is below its tier {gems[active]['tier']}")
                need_lvl = gem_requirements(active, glv)["level"]
                if need_lvl > hi:
                    problems.append(f"{cp['step']}: {active} level {glv} needs character Lv {need_lvl} > {hi}")
            for sup in supports:
                if sup in gems and not gems[sup]["support"]:
                    problems.append(f"{cp['step']}: {sup} is not a support gem")
        dupes = sorted({x for x in seen_supports if seen_supports.count(x) > 1})
        if dupes:
            problems.append(f"{cp['step']}: support gems used twice: {dupes}")
        for base in base_names:
            b = bases.get(base)
            if b is None:
                problems.append(f"{cp['step']}: unknown base {base}")
            elif b["level"] > hi:
                problems.append(f"{cp['step']}: {base} needs Lv {b['level']} > {hi}")
        if len(problems) > prior_errors:
            continue
        previous = CHECKPOINTS[idx - 1] if idx else {}
        start_groups, start_bases = starting_loadout(cp, previous)
        for active, rank, _ in start_groups:
            if rank < max(1, gems[active]["tier"]) or gem_requirements(active, rank)["level"] > lo:
                problems.append(f"{cp['step']}: {active} level {rank} unavailable at start Lv {lo}")
        for name in start_bases:
            if name not in bases or bases[name]["level"] > lo:
                problems.append(f"{cp['step']}: {name} unavailable at start Lv {lo}")
        if len(problems) > prior_errors:
            continue
        for label, pts, grp, gear in (("start", start_points(cp), start_groups, start_bases),
                                      ("end", cp["points"], groups, base_names)):
            need = setup_requirements(grp, gear)
            have = tree_attributes(pts)
            for k in ("str", "dex", "int"):
                if need[k] > have[k]:
                    problems.append(f"{cp['step']} ({label}, {pts} pts): setup needs {need[k]} {k} > tree {have[k]}")
        have_end = tree_attributes(cp["points"])
        for active, glv, supports, key in gated:
            need_g = setup_requirements(groups + [(active, glv, supports)], base_names)
            geared = {k: have_end[k] + GEAR_BONUS[key].get(k, 0) for k in have_end}
            label = active or "+".join(supports)
            if all(need_g[k] <= have_end[k] for k in need_g):
                problems.append(f"{cp['step']}: {label} is listed as gear-gated but the tree already covers it")
            for k in ("str", "dex", "int"):
                if need_g[k] > geared[k]:
                    problems.append(f"{cp['step']}: {label} needs {need_g[k]} {k} > {geared[k]} (tree + {key} minimum roll)")

    # 4) Labels used in text match the tree.
    for nid in MAIN_ORDER + ASC_ORDER[1:]:
        if not node_name(nid):
            problems.append(f"node {nid} has no display name")
    reach = next_targets()
    if (node_name(535) != "Ambush Damage" or node_name(20677) != "Oath of the Brotherhood"
            or not adj[535].intersection(MAIN_ORDER) or 20677 not in adj[535]):
        problems.append("Act 3 handoff must connect through Ambush Damage to Oath of the Brotherhood")
    for t in NEXT_TARGETS:
        if t not in reach:
            problems.append(f"next target {t} unreachable")
    return problems


# ---------------------------------------------------------------------------
# PoB2 checkpoint verification: one throwaway build per leveling step.
# ---------------------------------------------------------------------------
def verify_checkpoints_in_pob(client: PoB2Client) -> tuple[list[dict[str, Any]], list[str]]:
    """Build every checkpoint's exact tree + links + bases in PoB2 and compare with the Python plan."""
    results: list[dict[str, Any]] = []
    problems: list[str] = []
    for cp in CHECKPOINTS:
        lo, hi = cp["levels"]
        bid = client.call(
            "create_build", class_name=CLASS_NAME, ascendancy="None", level=hi, build_id=f"dagger_cp_{cp['step']}"
        )["build_id"]
        try:
            prefix = MAIN_ORDER[: cp["points"]]
            if prefix:
                client.call(
                    "modify_passives",
                    build_id=bid,
                    alloc_ids=[SHADOW_START] + prefix,
                    attr_switches={str(n): ATTR_SWITCHES[n] for n in prefix if n in ATTR_SWITCHES},
                )
            for slot, base in cp["bases"].items():
                client.call("equip_item", build_id=bid, slot_name=slot, raw_text=f"Rarity: Normal\n{base}")
            groups: list[Group] = list(cp["groups"]) + list(cp.get("alt_groups", []))
            for idx, (active, glv, supports) in enumerate(groups, start=1):
                client.call(
                    "set_skill_group", build_id=bid, group_index=idx, label=active,
                    gems=[{"name": active, "level": glv}] + [{"name": s_, "level": 1} for s_ in supports],
                    set_as_main=(idx == 1), include_in_full_dps=False,
                )
            stats = client.call("get_stats", build_id=bid)["stats"]
            attrs = stats["attributes"]
            char = stats["character"]
            have = tree_attributes(cp["points"])
            need = setup_requirements(groups, list(cp["bases"].values()))
            row = {
                "step": cp["step"], "level": hi, "points": cp["points"],
                "str": attrs["str"], "dex": attrs["dex"], "int": attrs["int"],
                "req_str": attrs["req_str"], "req_dex": attrs["req_dex"], "req_int": attrs["req_int"],
                "warnings": stats.get("warnings", []),
            }
            results.append(row)
            if char.get("passive_points_used") != cp["points"]:
                problems.append(f"{cp['step']}: PoB allocated {char.get('passive_points_used')} points, expected {cp['points']}")
            if (attrs["str"], attrs["dex"], attrs["int"]) != (have["str"], have["dex"], have["int"]):
                problems.append(f"{cp['step']}: PoB attributes {attrs['str']}/{attrs['dex']}/{attrs['int']} != plan {have}")
            if (attrs["req_str"], attrs["req_dex"], attrs["req_int"]) != (need["str"], need["dex"], need["int"]):
                problems.append(
                    f"{cp['step']}: PoB requirements {attrs['req_str']}/{attrs['req_dex']}/{attrs['req_int']} != plan {need}"
                )
            if row["warnings"]:
                problems.append(f"{cp['step']}: PoB warnings {row['warnings']}")
        finally:
            client.call("delete_session", build_id=bid)
    return results, problems


# ---------------------------------------------------------------------------
# Text helpers generated from the plan so walkthrough, milestones, and tree stay consistent.
# ---------------------------------------------------------------------------
def _attr_text(points: int) -> str:
    a = tree_attributes(points)
    return f"{a['dex']} Dex / {a['int']} Int"


def _node_label(nid: int) -> str:
    nodes, _ = tree()
    if nodes[nid]["kind"] == "attr":
        return f"an Attribute node, set to {'Dexterity' if ATTR_SWITCHES[nid] == 'dex' else 'Intelligence'}"
    stats = node_stats(nid)
    if nodes[nid]["kind"] == "notable":
        return f"{node_name(nid)} ({'; '.join(stats)})"
    return f"{node_name(nid)} ({stats[0] if stats else ''})"


def _pts(first: int, last: int, note: str = "") -> str:
    """'Passive points a–b (Lv x–y): node, then node ...' for MAIN_ORDER[first-1:last]."""
    nodes = MAIN_ORDER[first - 1: last]
    lv_a, lv_b = first_level_for_point(first), first_level_for_point(last)
    lv = f"Lv {lv_a}" if lv_a == lv_b else f"Lv {lv_a}–{lv_b}"
    rng = f"Passive point {first}" if first == last else f"Passive points {first}–{last}"
    text = f"{rng} ({lv}): " + ", then ".join(_node_label(n) for n in nodes) + f". You now have {_attr_text(last)} before gear."
    return text + (f" {note}" if note else "")


def _milestone(first: int, last: int, note: str) -> str:
    names = " → ".join(
        (f"{ATTR_SWITCHES[n].capitalize()} attribute" if tree()[0][n]["kind"] == "attr" else node_name(n))
        for n in MAIN_ORDER[first - 1: last]
    )
    return f"{first}-{last} (by Lv {first_level_for_point(last)}): {names} = {_attr_text(last)}. {note}"


def _gem(name: str) -> str:
    return f"{name} (Tier {gem_data()[name]['tier']})"


def _req(name: str, level: int) -> str:
    r = gem_requirements(name, level)
    parts = [f"Lv {r['level']}"] if r["level"] else []
    parts += [f"{r[k]} {lbl}" for k, lbl in (("str", "Str"), ("dex", "Dex"), ("int", "Int")) if r[k]]
    if not parts:
        return f"{name} level {level} has no level or attribute requirement"
    return f"{name} level {level} needs " + ", ".join(parts)


def _base(name: str) -> str:
    b = base_data()[name]
    reqs = [f"{b[k]} {lbl}" for k, lbl in (("str", "Str"), ("dex", "Dex"), ("int", "Int")) if b[k]]
    return f"{name} (Lv {b['level']}" + (", " + "/".join(reqs) if reqs else "") + ")"


# ---------------------------------------------------------------------------
# Stage builds.
# ---------------------------------------------------------------------------
def _equip(client: PoB2Client, bid: str, items: dict[str, str]) -> None:
    for slot, raw in items.items():
        client.call("equip_item", build_id=bid, slot_name=slot, raw_text=raw)


STAGE1_ITEMS = {
    "Weapon 1": """Rarity: Rare
Nightfang Carver
Crone Knife
Adds 7 to 13 Physical Damage
55% increased Physical Damage
10% increased Attack Speed
+35 to Accuracy Rating
""",
    "Weapon 2": """Rarity: Rare
Raven Fang
Crone Knife
Adds 4 to 8 Physical Damage
45% increased Physical Damage
8% increased Attack Speed
+25 to Accuracy Rating
""",
    "Body Armour": """Rarity: Rare
Scout Coat
Waxed Jacket
+40 to maximum Life
+22% to Fire Resistance
+22% to Cold Resistance
""",
    "Helmet": """Rarity: Rare
Dusk Mask
Face Mask
+30 to maximum Life
+22% to Lightning Resistance
+18% to Cold Resistance
""",
    "Gloves": """Rarity: Rare
Fang Wraps
Gauze Wraps
Adds 2 to 5 Physical Damage to Attacks
+25 to maximum Life
+18% to Fire Resistance
""",
    "Boots": """Rarity: Rare
Sprinter's Shoes
Frayed Shoes
10% increased Movement Speed
+25 to maximum Life
+18% to Lightning Resistance
""",
    "Amulet": f"""Rarity: Rare
Clearfell Charm
Jade Amulet
Implicits: 1
+{JADE_AMULET_MIN_DEX} to Dexterity
+28 to maximum Life
+16% to Fire Resistance
""",
    "Ring 1": """Rarity: Rare
Wick Band
Sapphire Ring
Implicits: 1
+20% to Cold Resistance
Adds 2 to 4 Physical Damage to Attacks
+25 to maximum Life
+16% to Lightning Resistance
""",
    "Ring 2": """Rarity: Rare
Ember Band
Iron Ring
Implicits: 1
Adds 1 to 4 Physical Damage to Attacks
Adds 3 to 5 Cold Damage to Attacks
+25 to maximum Life
""",
    "Belt": """Rarity: Rare
Hunter Sash
Rawhide Belt
+30 to maximum Life
+16% to Lightning Resistance
""",
}

STAGE2_ITEMS = {
    "Weapon 1": """Rarity: Rare
Lunaris Crescent
Moon Dagger
Quality: 10
Implicits: 1
Ambushing Strikes are Lunaris Boosted
Adds 9 to 18 Physical Damage
60% increased Physical Damage
12% increased Attack Speed
13% increased Critical Hit Chance
""",
    "Weapon 2": """Rarity: Rare
Skinsplitter
Skinning Knife
Quality: 10
Implicits: 1
Gain 10 Life per enemy killed
Adds 8 to 15 Physical Damage
55% increased Physical Damage
10% increased Attack Speed
11% increased Critical Hit Chance
""",
    "Body Armour": """Rarity: Rare
Nightveil Coat
Marabout Garb
+55 to maximum Life
40% increased Evasion and Energy Shield
+22% to Fire Resistance
+22% to Cold Resistance
+20% to Lightning Resistance
""",
    "Helmet": """Rarity: Rare
Dusk Mask
Hooded Mask
+40 to maximum Life
+18% to Cold Resistance
+18% to Lightning Resistance
""",
    "Gloves": """Rarity: Rare
Shadow Wraps
Linen Wraps
Adds 4 to 8 Physical Damage to Attacks
8% increased Attack Speed
+35 to maximum Life
+18% to Fire Resistance
""",
    "Boots": """Rarity: Rare
Fleet Shoes
Threaded Shoes
15% increased Movement Speed
+40 to maximum Life
+20% to Lightning Resistance
""",
    "Amulet": f"""Rarity: Rare
Trial Charm
Jade Amulet
Implicits: 1
+{JADE_AMULET_MIN_DEX} to Dexterity
+35 to maximum Life
+16% to Fire Resistance
+16% to Cold Resistance
""",
    "Ring 1": """Rarity: Rare
Viper Band
Iron Ring
Implicits: 1
Adds 1 to 4 Physical Damage to Attacks
Adds 4 to 8 Physical Damage to Attacks
+35 to maximum Life
+16% to Cold Resistance
""",
    "Ring 2": """Rarity: Rare
Mist Loop
Sapphire Ring
Implicits: 1
+20% to Cold Resistance
+35 to maximum Life
+16% to Lightning Resistance
20% increased Mana Regeneration Rate
""",
    "Belt": """Rarity: Rare
Scout Sash
Rawhide Belt
+45 to maximum Life
+18% to Fire Resistance
""",
}

STAGE1_GROUPS = [
    ("Blade of Night (Main Ambush Cleave)", [("Blade of Night", 5), ("Concentrated Area", 1), ("Cold Attunement", 1), ("Rapid Attacks I", 1)], True),
    ("Dagger Stab (0-Mana Filler)", [("Dagger Stab", 5), ("Execute I", 1)], False),
    ("Shroud (Stealth / Blind / Darkness)", [("Shroud", 5), ("Conceal", 1), ("Volatile Shades", 1)], False),
    ("Ethereal Knives (Stealth Opener)", [("Ethereal Knives", 5), ("Find Weakness", 1)], False),
    ("Wind Dancer (Freythorn 30 Spirit)", [("Wind Dancer", 4)], False),
]

STAGE2_GROUPS = [
    ("Blade of Night (Main Ambush / Mana Leech)", [("Blade of Night", 8), ("Concentrated Area", 1), ("Cold Attunement", 1), ("Mana Leech", 1)], True),
    ("Shadow Assault (Crescendo Shade Dash)", [("Shadow Assault", 8), ("Crescendo I", 1), ("Rapid Attacks I", 1)], False),
    ("Shadow Extraction (Darkness Finisher)", [("Shadow Extraction", 7), ("Execute I", 1), ("Maim", 1)], False),
    ("Cobra Lash (Ranged Option)", [("Cobra Lash", 8), ("Pierce I", 1)], False),
    ("Shroud (2-Use Stealth / Blind / Bomb)", [("Shroud", 8), ("Second Wind I", 1), ("Conceal", 1), ("Explosive Retreat", 1)], False),
    ("Wind Dancer (Trial Honour Buff)", [("Wind Dancer", 6)], False),
    ("Sniper's Mark (Boss Mark + Mana Leech, needs 41 Dex)", [("Sniper's Mark", 7), ("Mark of Siphoning I", 1)], False),
    ("Whispers of the Damned (Stealth Warcry)", [("Whispers of the Damned", 8)], False),
]


def _set_groups(client: PoB2Client, bid: str, groups: list[tuple[str, list[tuple[str, int]], bool]]) -> None:
    for idx, (label, gems, main) in enumerate(groups, start=1):
        client.call(
            "set_skill_group", build_id=bid, group_index=idx, label=label,
            gems=[{"name": g, "level": lv} for g, lv in gems], set_as_main=main, include_in_full_dps=main,
        )


def damage_profiles(client: PoB2Client, bid: str, config: dict[str, Any], buffed: dict[str, Any] | None, assumption: str) -> dict[str, Any]:
    """Measure Blade of Night against an act boss without and with its conditional bonuses, then restore the config."""
    off = {key: False for key in ("conditionFullLife", "conditionEnemyBlinded")}

    def dps(extra: dict[str, Any]) -> float:
        res = client.call("set_config", build_id=bid, config={**config, **off, "enemyIsBoss": "Boss", **extra})
        return round(float(res["stats"]["offense"]["combined_dps"]), 1)

    common = {"skill": "Blade of Night", "variant": "Repeated hits, no Ambush", "enemy": "Act boss", "method": "PoB2 Combined DPS"}
    out = {
        "ordinary": {**common, "dps": dps({}), "assumptions": ["No Blind", "You are not on full life"]},
        "rotation": {
            **common, "dps": None, "variant": "Whole boss rotation", "assumptions": ["Not modelled"],
            "method": "PoB2 does not model the Ambush opener, Shades or cooldowns, so no rotation number is given.",
        },
    }
    if buffed:
        out["buffed"] = {**common, "dps": dps(buffed), "assumptions": [assumption]}
    client.call("set_config", build_id=bid, config=config)
    return out


def build_stage1(client: PoB2Client) -> dict[str, Any]:
    bid = client.call("create_build", class_name=CLASS_NAME, ascendancy="None", level=STAGE1_LEVEL,
                      build_id="shadow_dagger_day1_act1")["build_id"]
    r = client.call("modify_passives", build_id=bid, alloc_ids=STAGE1_NODES,
                    attr_switches={str(n): ATTR_SWITCHES[n] for n in STAGE1_MAIN if n in ATTR_SWITCHES})
    assert r["stats"]["character"]["passive_points_used"] == len(STAGE1_MAIN), r["stats"]["character"]
    _equip(client, bid, STAGE1_ITEMS)
    _set_groups(client, bid, STAGE1_GROUPS)
    config = build_progression_config("act1_end")
    client.call("set_config", build_id=bid, config=config)
    damage = damage_profiles(client, bid, config, None, "")  # nothing in the Act 1 tree depends on a condition yet
    stats = client.call("get_stats", build_id=bid)["stats"]
    scen = evaluate_build_scenarios(
        client, bid, progression_profile="act1_end",
        mapping_config={},
        boss_config={},
    )
    return {"build_id": bid, "stats": stats, "scenarios": scen, "damage": damage}


def build_stage2(client: PoB2Client) -> dict[str, Any]:
    bid = client.call("create_build", class_name=CLASS_NAME, ascendancy=ASCENDANCY, level=STAGE2_LEVEL,
                      build_id="shadow_dagger_day1_asc1")["build_id"]
    r = client.call("modify_passives", build_id=bid, alloc_ids=STAGE2_NODES,
                    attr_switches={str(n): ATTR_SWITCHES[n] for n in MAIN_ORDER if n in ATTR_SWITCHES})
    assert r["stats"]["character"]["passive_points_used"] == len(MAIN_ORDER), r["stats"]["character"]
    assert r["stats"]["character"]["ascendancy_points_used"] == len(ASC_ORDER) - 1, r["stats"]["character"]
    _equip(client, bid, STAGE2_ITEMS)
    _set_groups(client, bid, STAGE2_GROUPS)
    buffs = {"conditionEnemyBlinded": True, "conditionFullLife": True}
    config = build_progression_config("act2_trial1", extra_config=buffs)
    client.call("set_config", build_id=bid, config=config)
    damage = damage_profiles(client, bid, config, buffs, "The boss is Blinded by Shroud and you are on full life")
    stats = client.call("get_stats", build_id=bid)["stats"]
    blind = audit_unparsed_mods(client, build_id=bid)
    scen = evaluate_build_scenarios(
        client, bid, progression_profile="act2_trial1",
        mapping_config={"conditionEnemyBlinded": True, "conditionFullLife": True},
        boss_config={"conditionEnemyBlinded": True},
    )
    return {"build_id": bid, "stats": stats, "scenarios": scen, "blind_spots": blind, "damage": damage}


# ---------------------------------------------------------------------------
# Guide content.
# ---------------------------------------------------------------------------
STEALTH_UPKEEP = {
    "mechanic": "Stealth and Ambush", "source": "Shroud",
    "action": "Use Shroud, then Blade of Night. The first hit from Stealth is an Ambush: it dashes to the target and hits in a wide arc.",
    "when": "At the start of each pack or boss fight, and again when Shroud is off cooldown",
}
BLIND_UPKEEP = {
    "mechanic": "Enemy Blinded", "source": "The Shade that Shroud leaves behind",
    "action": "Cast Shroud close to the enemy. It Blinds targets near the Shade, and bosses from further away.",
    "when": "Every time Shroud is ready. Expect gaps between casts; your damage drops to the ordinary number in them.",
}
DARKNESS_UPKEEP = {
    "mechanic": "Engulfed in Darkness", "source": "Blade of Night",
    "action": "Hit with Blade of Night first, then use Shadow Extraction to consume the debuff for a backstabbing Shade.",
    "when": "On Rares and bosses from Lv 22, once the target has the debuff",
}
FULL_LIFE_UPKEEP = {
    "mechanic": "Full Life", "source": "Your own life bar",
    "action": "Open the fight at full life and refill with a Life Flask.",
    "when": "Mostly the opener. Do not count on it in long boss fights.",
}
CRIT_GAP = {
    "mechanic": "Critical Hits", "effect": "Assassinate gives 10% increased Critical Hit Chance against enemies on Low Life.",
    "handled": "It only helps finish a target.", "counted_in": "none",
}
ACT1_GAPS = [CRIT_GAP]
ACT2_GAPS = [
    {
        "mechanic": "Darkness",
        "effect": "Breaking Stealth with an attack spends all your Darkness for 2% more damage each. Conceal gives you 10 when you enter Stealth.",
        "handled": "Your opening hit is about 20% stronger than shown. More Darkness makes it stronger still.", "counted_in": "none",
    },
    {
        "mechanic": "Ambush", "effect": "Distracted Target gives 20% increased Damage to hits from Stealth, and the Moon Dagger boosts those hits.",
        "handled": "Your opening hit from Shroud is stronger than shown.", "counted_in": "none",
    },
    {
        "mechanic": "Empowering buffs", "effect": "The Moon Dagger gives hits from Stealth a Lunaris Boost.",
        "handled": "It only affects the opening hit.", "counted_in": "none",
    },
    CRIT_GAP,
]
ACT1 = "act1-clearfell-geonor"
ACT2 = "act2-first-ascendancy"
HOW_TO_PLAY = {
    "mapping": [
        {"skill": "Shroud", "detail": "Dash in next to the pack. You enter Stealth, and the Shade left behind Blinds enemies near it."},
        {"skill": "Blade of Night", "detail": "Hit from Stealth to Ambush: you dash to the target and cleave the whole pack. Keep swinging until it is dead."},
        {"skill": "Dagger Stab", "detail": "Optional: finish stragglers for 0 mana and let your mana refill.", "optional": True, "stages": [ACT1]},
        {"skill": "Cobra Lash", "detail": "Optional from Act 2: attack from range when a pack is too dangerous to dash into.", "optional": True, "stages": [ACT2]},
    ],
    "bossing": [
        {"skill": "Whispers of the Damned", "detail": "Optional: cast it before you go in. It does not break Stealth and adds Chaos damage to your next attacks.", "optional": True, "stages": [ACT2]},
        {"skill": "Sniper's Mark", "detail": "Optional, from Lv 22 with 41 Dex: mark the boss. Your next critical hit uses the Mark up.", "optional": True, "stages": [ACT2]},
        {"skill": "Shroud", "detail": "Dash close to the boss to enter Stealth and Blind it. Start at full life for extra damage from Act 2 on. Repeat Shroud whenever it is ready."},
        {"skill": "Ethereal Knives", "detail": "Optional in Act 1: throw it from Stealth before the Ambush. It does not break Stealth.", "optional": True, "stages": [ACT1]},
        {"skill": "Blade of Night", "detail": "Open with the Ambush, then keep attacking. This is your main damage."},
        {"skill": "Shadow Extraction", "detail": "From Lv 22: use it once the boss is Engulfed in Darkness.", "stages": [ACT2]},
        {"skill": "Shadow Assault", "detail": "Use the full three-strike combo in safe openings. Your Shades repeat the Final Strike's dash.", "stages": [ACT2]},
    ],
}


def build_spec(s1: dict[str, Any], s2: dict[str, Any], fa1: dict[str, Any], fa2: dict[str, Any]) -> BuildGuideSpec:
    t1 = tree_attributes(len(STAGE1_MAIN))
    t2 = tree_attributes(len(MAIN_ORDER))
    reach = next_targets()
    sm7 = gem_requirements(SNIPER, 7)
    hop8 = gem_requirements("Herald of Plague", 8)
    wd = {lv: gem_requirements("Wind Dancer", lv)["dex"] for lv in (4, 5, 6, 7, 8)}
    g9 = gem_requirements("Blade of Night", 9)
    g10 = gem_requirements("Blade of Night", 10)
    mail = base_data()["Mail Breaker"]
    base_attr = class_base_attributes()

    attribute_answer = (
        f"Take four Attack Damage nodes, then Nimble Hands. Both routes reach it in five points. "
        f"The damage path gives 36% increased Attack Damage and you already have the {base_attr['dex']} Dex and "
        f"{base_attr['int']} Int you need to start. Nimble Hands brings both to 16. After Critical Damage and Assassinate, "
        f"take Dex at point 8 for Wind Dancer ({wd[4]} Dex) and Int at point 9 for Cold Attunement (four Int supports need 20 Int). "
        f"Follow the point numbers if drops or quest rewards come later. Keep your current gear and gem ranks until each listed upgrade unlocks. "
        f"The examples use one weapon set and count quest points toward that set."
    )

    stage1_steps = [
        LevelingStep(
            id="lv1-riverbank",
            level="Lv 1",
            zone_or_quest="The Riverbank → Clearfell Encampment",
            headline="Start with Dagger Stab; engrave Shroud as your first skill gem",
            uncut_picks=[
                "Starting skill → Dagger Stab (0 Mana, no attribute requirement)",
                f"1st Uncut Skill Gem (Level 1) → {_gem('Shroud')}: {_req('Shroud', 1)}",
            ],
            socket_changes=[
                "Equip your starting dagger",
                "Put Shroud on your bar (9 s cooldown: dash into Stealth and leave a Shade that Blinds nearby enemies)",
            ],
            passive_tip="No passive point yet — the first one arrives at Lv 2.",
            gear_or_vendor_tip="Pick up every Wisdom Scroll and all gold; you will buy a second dagger in Clearfell Encampment.",
            combat_tip="Shroud into Stealth, then Dagger Stab: Strikes used from Stealth Ambush (dash to the target).",
        ),
        LevelingStep(
            id="lv2-clearfell",
            level="Lv 2",
            zone_or_quest="Clearfell Encampment → Clearfell (Beira)",
            headline="Take Ethereal Knives, link Rapid Attacks I to Dagger Stab, buy a second dagger",
            uncut_picks=[
                f"2nd Uncut Skill Gem (Level 1) → {_gem('Ethereal Knives')} (or Viper Strike if you are testing Poison)",
                f"1st Uncut Support Gem → {_gem('Rapid Attacks I')} (+15% Attack Speed)",
            ],
            socket_changes=[
                "Link: Dagger Stab + Rapid Attacks I",
                "Ethereal Knives unlinked for now: used from Stealth it does not break Stealth and throws tighter spectral knives",
            ],
            passive_tip=_pts(1, 1, "Your starting 11 Dex / 11 Int covers both Crone Knives. Nimble Hands at passive point 5 gets you to 16/16 before your third Int support."),
            gear_or_vendor_tip="Check Renly for a second dagger. Dual wielding raises Dagger Stab to 130% of base attack speed.",
            combat_tip="Pack opener: Shroud (Stealth) → Ethereal Knives (stays in Stealth) → Ambush with Dagger Stab.",
        ),
        LevelingStep(
            id="lv3-4-mudburrow",
            level="Lv 3–4",
            zone_or_quest="Mud Burrow → The Grelwood",
            headline="Find Weakness on Ethereal Knives, Conceal on Shroud",
            uncut_picks=[
                f"Uncut Support Gem → {_gem('Find Weakness')} (5 Critical Weakness on targets at full life)",
                f"Uncut Support Gem → {_gem('Conceal')} (+10 Darkness when you enter Stealth)",
            ],
            socket_changes=["Link: Ethereal Knives + Find Weakness", "Link: Shroud + Conceal"],
            passive_tip=_pts(2, 3),
            gear_or_vendor_tip="Check Renly for Frayed Shoes (Lv 5) with Movement Speed and for flat Physical/Cold damage on Gloves or an Iron Ring.",
            combat_tip="Open Rares with Ethereal Knives while they are at full life, then Shroud → Ambush.",
        ),
        LevelingStep(
            id="lv5-6-redvale",
            level="Lv 5–6",
            zone_or_quest="The Red Vale → The Grim Tangle",
            headline="Dual Crone Knives (17% base crit) + Nimble Hands",
            uncut_picks=[
                f"Uncut Support Gem → {_gem('Volatile Shades')} (your Shade explodes when it dies)",
                f"Uncut Support Gem → {_gem('Execute I')} (40% more damage vs Low Life targets)",
            ],
            socket_changes=[
                "Link: Shroud + Conceal + Volatile Shades",
                "Link: Dagger Stab + Rapid Attacks I + Execute I",
            ],
            passive_tip=_pts(4, 5, "Nimble Hands' +5/+5 is the attribute buffer for Simple Dagger and Waxed Jacket later in Act 1."),
            gear_or_vendor_tip=f"MAJOR UPGRADE: two {_base('Crone Knife')} — 1.8 attacks/s and 17% base crit; Shadow's 11/11 already covers them. Transmute/Augment for flat Physical damage.",
            combat_tip="Keep level 2 gems until character level 6. Use Dagger Stab while your mana recovers.",
        ),
        LevelingStep(
            id="lv7-9-cemetery",
            level="Lv 7–9",
            zone_or_quest="Cemetery of the Eternals → Tomb of the Consort",
            headline="Main skill swap: Blade of Night",
            uncut_picks=[
                f"Uncut Skill Gem (Level 3+) → {_gem('Blade of Night')}: {_req('Blade of Night', 3)}",
                f"Uncut Support Gem → {_gem('Concentrated Area')}",
                f"Uncut Support Gem → {_gem('Cold Attunement')} (gain 25% of damage as Cold) — keep it in your bag until passive point 9",
            ],
            socket_changes=[
                "MAIN: Blade of Night + Concentrated Area + Rapid Attacks I (moved off Dagger Stab)",
                "Keep Dagger Stab + Execute I as the 0-mana filler (Execute I is your only Str support: 5 of Shadow's 7 Str)",
                "Int supports now: Find Weakness, Volatile Shades, Concentrated Area = 15 of your 16 Int — a 4th (Cold Attunement) would need 20",
            ],
            passive_tip=_pts(6, 8, "Passive point 8 is the first attribute: it is the step to the Int node and gives the 21 Dex Wind Dancer needs at Lv 10."),
            gear_or_vendor_tip=(
                "Mana fixes that need no attributes: a Lesser Inspiration Rune in a dagger (Gain 10 Mana per enemy killed) or a "
                "Lesser Mind Rune (Leeches 5% of Physical Damage as Mana). Amulet: pick a Jade Amulet (Lv 8, implicit +10–15 Dex) "
                "when you see one — it is the cheapest Dex insurance for the whole guide."
            ),
            combat_tip="Shroud → Blade of Night cleaves and triggers Grasp of Darkness; tap Dagger Stab when mana runs low on bosses.",
        ),
        LevelingStep(
            id="lv10-11-freythorn",
            level="Lv 10–11",
            zone_or_quest="Hunting Grounds (Crowbell +2 weapon-set points) → Freythorn (King in the Mists, +30 Spirit)",
            headline="Int node unlocks Cold Attunement; claim 30 Spirit for Wind Dancer",
            uncut_picks=[
                f"Uncut Spirit Gem (Level 4) → {_gem('Wind Dancer')}: {_req('Wind Dancer', 4)}",
                f"No Dex to spare? {_gem('Herald of Ice')} or {_gem('Jagged Edge')} instead: {_req('Herald of Ice', 4)}",
            ],
            socket_changes=[
                "Use your first Lesser Jeweller's Orb on Blade of Night if it needs a third support socket. After passive point 9 add Cold Attunement. With two sockets keep Concentrated Area and Rapid Attacks I.",
                "Toggle Wind Dancer on (30/30 Spirit); leave it unsupported in Act 1",
            ],
            passive_tip=_pts(9, 12, "Passive point 9 (Int) lifts you to 21 Int for the fourth Int support; after that it is damage and defence again. Crowbell's +2 points arrive here."),
            gear_or_vendor_tip=(
                f"Upgrades: {_base('Simple Dagger')} (1.9 attacks/s) if it beats a Crone Knife, {_base('Face Mask')}, "
                f"{_base('Waxed Jacket')}. {_base('Antler Focus')} becomes usable after passive point 9, but only take it if you give up dual wielding."
            ),
            combat_tip="Careful Planning's cooldown recovery keeps Shroud up for most packs.",
        ),
        LevelingStep(
            id="lv12-14-geonor",
            level="Lv 12–14",
            zone_or_quest="Ogham Farmlands (Una's Lute +2 weapon-set points) → Ogham Manor → Count Geonor",
            headline="Blade of Night level 5, leave the wheel, prepare Cold Resistance",
            uncut_picks=[
                f"Uncut Skill Gem (Level 5) → level Blade of Night: {_req('Blade of Night', 5)}",
                "Keep level 4 skills until character level 14. Upgrade Blade of Night and Shroud first. Keep Wind Dancer at level 4.",
            ],
            socket_changes=[
                "Blade of Night + Concentrated Area + Rapid Attacks I. Add Cold Attunement only if the third socket is open.",
                "Swap a Sapphire Ring (Lv 12, implicit +20–30% Cold Resistance) or Lesser Glacial Runes in before Ogham Manor",
            ],
            passive_tip=_pts(13, len(STAGE1_MAIN), "Passive points 16–17 are the Dex highway out of the wheel: travel you must walk anyway, and they cover Skinning Knife (21 Dex/16 Int) at Lv 16 and Moon Dagger (25 Dex) at Lv 20."),
            gear_or_vendor_tip="Aim for 40%+ Cold Resistance and roughly 400+ Life before Count Geonor; keep a Mana Flask and Dagger Stab on the bar.",
            combat_tip="Dodge with Shroud, Ambush with Blade of Night, finish Low Life targets with Dagger Stab (Execute I).",
        ),
    ]

    stage2_steps = [
        LevelingStep(
            id="lv15-16-vastiri",
            level="Lv 15–16",
            zone_or_quest="Vastiri Outskirts → Ardura Caravan",
            headline="Shadow Assault + Whispers of the Damned; Skinning Knife off-hand",
            uncut_picks=[
                f"Uncut Skill Gem (Level 5) → {_gem('Shadow Assault')}: {_req('Shadow Assault', 5)}",
                f"Uncut Skill Gem (Level 5) → {_gem('Whispers of the Damned')} (or {_gem('Cobra Lash')} for the ranged option)",
                f"Uncut Support Gem → {_gem('Crescendo I')} (use Shadow Assault's Final Strike twice in succession)",
            ],
            socket_changes=[
                "Link: Shadow Assault + Crescendo I (Rapid Attacks I stays on Blade of Night until Mana Leech replaces it)",
                "Remove Execute I from Dagger Stab and save it for Shadow Extraction. Keep the free, unlinked Dagger Stab on your bar.",
                "Whispers of the Damned on the bar: links enemies so Chaos damage to one makes the others lose life",
            ],
            passive_tip=_pts(18, 19, "Take passive point 18 before socketing Crescendo I: it is your 5th Int support (25 Int). Both Int nodes are travel toward Killer Instinct and the Blind cluster."),
            gear_or_vendor_tip=(
                f"Keep your Act 1 gear at Lv 15. At Lv 16 equip an off-hand {_base('Skinning Knife')} (Gain 8–12 Life per enemy killed). Lv 16 armour: {_base('Marabout Garb')}, "
                f"{_base('Hooded Mask')}, {_base('Linen Wraps')}, {_base('Threaded Shoes')} (look for 15% Movement Speed)."
            ),
            combat_tip="Whispers → Shroud → Blade of Night → Shadow Assault: Crescendo repeats the Final Strike and its Shade dash.",
        ),
        LevelingStep(
            id="lv17-19-mawdun",
            level="Lv 17–19",
            zone_or_quest="Mawdun Quarry → Traitor's Passage",
            headline="Take Mana Leech and Second Wind I. Keep level 5 attacks until Lv 18.",
            uncut_picks=[
                f"Uncut Support Gem (Level 2+) → {_gem('Mana Leech')} (8% of Physical Attack damage leeched as Mana)",
                f"Uncut Support Gem (Level 2+) → {_gem('Second Wind I')} (Shroud gets 2 uses, but its cooldown recovers 50% slower)",
                f"Uncut Support Gem (Level 2+) → {_gem('Explosive Retreat')} (Shroud drops a bomb when you enter Stealth)",
            ],
            socket_changes=[
                "Replace Rapid Attacks I with Mana Leech on Blade of Night. Keep Concentrated Area. Add Cold Attunement in the third socket if available.",
                "Rapid Attacks I moves to Shadow Assault (Shadow Assault + Crescendo I + Rapid Attacks I)",
                "Replace Volatile Shades with Second Wind I. With two sockets keep Second Wind I and Conceal on Shroud. After Blade of Night has three sockets, use the next Lesser Jeweller's Orb on Shroud and then add Explosive Retreat.",
                "Retire Ethereal Knives and Find Weakness. Open with Whispers. The full setup needs 20 Int and 20 Dex.",
            ],
            passive_tip=_pts(20, 22),
            gear_or_vendor_tip=f"Gem level 6 (Lv 18) needs 20 Dex/20 Int — already covered. {_req('Wind Dancer', 5)}; keep it at 5 until passive point 29 (36 Dex) — {_req('Wind Dancer', 6)}.",
            combat_tip="Mana Leech helps on sustained hits. Keep a Mana Flask and use Dagger Stab if your mana drops during a long boss fight.",
        ),
        LevelingStep(
            id="lv20-22-keth",
            level="Lv 20–22",
            zone_or_quest="Halani Gates → approach Keth",
            headline="Equip Moon Dagger at Lv 20. Keep level 6 attacks until Lv 22.",
            uncut_picks=[
                f"Uncut Skill Gem (Level 7) → level Blade of Night: {_req('Blade of Night', 7)}",
                f"At Lv 22: Uncut Skill Gem (Level 7) → level Shadow Assault: {_req('Shadow Assault', 7)}",
            ],
            socket_changes=["Keep Crescendo I and Rapid Attacks I on Shadow Assault. It only needs two support sockets."],
            passive_tip=_pts(23, 25, "Shimmering lands before the Trial of the Sekhemas."),
            gear_or_vendor_tip=(
                f"BIG SPIKE: {_base('Moon Dagger')} main hand ('Ambushing Strikes are Lunaris Boosted') + Skinning Knife off-hand; "
                "Lesser Iron Runes (+14% Physical Damage) in both."
            ),
            combat_tip="Shroud Blinds the pack, the Blind cluster adds damage vs Blinded, and Moon Dagger boosts the Ambush.",
        ),
        LevelingStep(
            id="lv22-26-trial1",
            level="Lv 23–26",
            zone_or_quest="Keth (Kabala +2 weapon-set points) → Trial of the Sekhemas (First Ascendancy)",
            headline="Shadow Extraction, gem level 8, ascend Assassin — Sniper's Mark only with enough Dex",
            uncut_picks=[
                f"Uncut Skill Gem (Level 7) → {_gem('Shadow Extraction')}: {_req('Shadow Extraction', 7)}",
                f"Keep level 7 attacks until Lv 26. Then upgrade Blade of Night and Shadow Assault with level 8 Uncut Skill Gems. {_req('Blade of Night', 8)}",
                (
                    f"Optional: {_gem(SNIPER)} + {_gem('Mark of Siphoning I')}. "
                    f"{_req(SNIPER, 7)}. Before passive point 29 you have 31 Dex and need +10 from gear, such as a Jade Amulet. "
                    f"From passive point 29 you have {t2['dex']} Dex and need +{sm7['dex'] - t2['dex']} from gear (a Lesser Adept Rune gives +6). "
                    "Short on Dex? Skip it — it is boss utility only."
                ),
            ],
            socket_changes=[
                "Link: Shadow Extraction + Execute I + Maim",
                (
                    f"Life Leech I would be a second Str support: Execute I + Life Leech I = 10 Str vs Shadow's {base_attr['str']} — "
                    f"add a Lesser Robust Rune (+{LESSER_ROBUST_RUNE_STR} Str) first, or keep Maim"
                ),
                "Link: Sniper's Mark + Mark of Siphoning I (only when you have the Dex)",
            ],
            passive_tip=_pts(26, len(MAIN_ORDER), "Passive points 29–30 are the next attribute travel nodes toward Oath of the Brotherhood; Kabala's +2 points pay for them."),
            gear_or_vendor_tip=(
                f"Trial check: 50%+ elemental resistances, Wind Dancer on, 15% Movement Speed boots, Shimmering allocated. "
                f"Wind Dancer: level 6 needs {wd[6]} Dex, level 7 {wd[7]}, level 8 {wd[8]} — keep it at 6 on a tree-only {t2['dex']} Dex."
            ),
            combat_tip="Boss combo: Whispers → (Sniper's Mark) → Shroud → Blade of Night (Engulfed in Darkness) → Shadow Extraction (Shade) → Shadow Assault.",
        ),
        LevelingStep(
            id="lv27-28-act3-handoff",
            level="Lv 27–28",
            zone_or_quest="Deshar (The Final Letter +2 weapon-set points) → The Dreadnought → Jamanra",
            headline="Engraved Knife, later attribute walls, and where the next points go",
            uncut_picks=[
                (
                    f"Optional Uncut Spirit Gem (Level 8) → {_gem('Herald of Plague')} for the Cobra Lash Poison variant: "
                    f"{_req('Herald of Plague', 8)}; tree {t2['dex']} Dex needs +{hop8['dex'] - t2['dex']} from gear "
                    f"(a Jade Amulet rolled 12+, or a minimum Jade Amulet +{JADE_AMULET_MIN_DEX} plus a Lesser Adept Rune +{LESSER_ADEPT_RUNE_DEX})."
                ),
            ],
            socket_changes=["Act 3 onward: look for Tier 3 supports (Close Combat I, Supercritical)"],
            passive_tip=(
                f"Next (passive point 32+, Deshar's +2 points): Ambush Damage → Oath of the Brotherhood is "
                f"{reach['Oath of the Brotherhood']} points away; Silent Steps {reach['Silent Steps']}, "
                f"Perandus Heirloom {reach['Perandus Heirloom']}, Blighted Blade {reach['Blighted Blade']}."
            ),
            gear_or_vendor_tip=(
                f"{_base('Engraved Knife')} ('Damage of Ambushing Hits with this weapon is Lucky') and {_base('Wayfarer Jacket')} "
                f"both fit the tree's {t2['dex']}/{t2['int']}. Later walls: gem level 9 (Lv {g9['level']}) needs {g9['dex']}/{g9['int']}; "
                f"gem level 10 (Lv {g10['level']}) needs {g10['dex']}/{g10['int']} — one more Dex and one more Int attribute, or a Golden Hoop. "
                f"Mail Breaker (Lv {mail['level']}) needs {mail['dex']} Dex/{mail['int']} Int."
            ),
            combat_tip="Decide around Lv 45 whether to stay Assassin or pivot to Infiltrator.",
        ),
    ]

    return BuildGuideSpec(
        slug=SLUG,
        title="Nightfang Shadow — Patch 1.0 Dagger Assassin (Lv 1 → 1st Ascendancy)",
        covers_only="levels 1 to 28, which is Act 1, Act 2 and the first Ascendancy.",
        subtitle=(
            "Play a two-dagger Assassin from level 1 to your first Ascendancy, with every gem, weapon and passive point in order."
        ),
        core_mechanic=(
            "Shroud puts you in Stealth, and Blade of Night then Ambushes: you dash in and cleave the whole pack. "
            "On bosses, keep Shroud's Blind up, attack with Blade of Night, and add Shadow Extraction and Shadow Assault in Act 2."
        ),
        how_to_play=HOW_TO_PLAY,
        patch="1.0.0",
        base_class=CLASS_NAME,
        ascendancy=ASCENDANCY,
        budget="league_start",
        playstyle_tags=["Patch 1.0", "Dual-Wield Dagger", "17% Base Crit", "Shade / Stealth", "First Ascendancy"],
        overview=(
            "Lv 1-28 route built and checked in Path of Building 2: Shroud at Lv 1 → Ethereal Knives, and Rapid Attacks I on Dagger Stab, at Lv 2 → "
            "dual Crone Knives at Lv 5 → Blade of Night at Lv 7 → Wind Dancer at Lv 10-11 → Act 2 Shadow Assault, Skinning Knife, "
            "Mana Leech, Moon Dagger and Shadow Extraction into Assassin. " + attribute_answer
        ),
        mechanic_proof=[
            "Dagger bases (PoB2 data): Crone Knife Lv 5, 1.8 attacks/s, 17% base crit, 9 Dex/8 Int; Moon Dagger Lv 20, 15% crit, 25 Dex/19 Int, 'Ambushing Strikes are Lunaris Boosted'.",
            "Dual-wield Dagger Stab alternates hands at 130% of base attack speed and deals 30% less damage when Ambushing. Blade of Night gets 30% more Attack Speed on Normal Strikes. Its Ambush hits with both weapons at 35% less damage per weapon.",
            f"Attribute plan: a skill gem's requirement scales with its level — 50/50 Dex/Int gems need 17/17 at level 5, 24/24 at level 7, 28/28 at level 8; 100% Dex gems need far more (Wind Dancer level 4: {wd[4]} Dex, Sniper's Mark level 7: {sm7['dex']}). Every socketed support adds 5 of its colour to one combined total (5 Int supports = 25 Int). The tree gives {t1['dex']} Dex/{t1['int']} Int at Lv {STAGE1_LEVEL} and {t2['dex']}/{t2['int']} at Lv {STAGE2_LEVEL}; every step was checked in PoB2 with no unmet requirement.",
            "Sustain: Act 1 uses Assassinate (Recover 10 Mana on Critical kill) and 0-mana Dagger Stab; Act 2 adds Mana Leech (8% of Physical Attack damage) on Blade of Night and the Skinning Knife life-on-kill implicit.",
            "Shroud → Distracted Target: Shroud Blinds enemies near its Shade and Conceal grants 10 Darkness; the Blind cluster gives 3×15% + 20% increased damage with Hits vs Blinded and +20% Ambushing damage.",
            "Path of Building does not count Reaper's Touch stacks, exploding Shades, Engulfed in Darkness or Crescendo's repeat, so your real damage is higher.",
        ],
        pros=[
            "You can always equip the next gem and dagger at the level shown. Every step was checked for level, Dexterity and Intelligence.",
            "No mandatory uniques: Crone Knife (Lv 5) → Skinning Knife (Lv 16) → Moon Dagger (Lv 20) → Engraved Knife (Lv 27).",
            "Same tree supports melee Blade of Night/Shadow Assault or the ranged Cobra Lash option.",
            "Assassin's Reaper's Touch grants 15% more damage against Rare and Unique enemies. Reassess this bonus before changing ascendancy.",
        ],
        cons=[
            "In PoB2, every socketed support adds 5 of its colour to the total requirement. You can use three Int supports after passive point 5, four after passive point 9, and seven with the final 36 Int. With 7 Str, use just one Str support (Execute I).",
            f"100% Dex gems are the attribute trap: Wind Dancer needs {wd[4]} Dex at level 4 and {wd[8]} at level 8; Sniper's Mark needs {sm7['dex']} at its minimum level 7; Herald of Plague {hop8['dex']} at level 8. Keep them low-level or add gear Dex.",
            "Herald of Plague is Tier 8 (level 8, Lv 26) — use Wind Dancer, Herald of Ice or Jagged Edge for the first 30 Spirit.",
            "Act 1 mana relies on Assassinate, Dagger Stab and a Mana Flask (or a Lesser Inspiration/Mind Rune) until Mana Leech.",
        ],
        verification_tests=[
            VerificationTest(
                id="verify-spirit-act1",
                title="Verify Wind Dancer at Lv 10-11",
                steps=f"Before Freythorn, check the character sheet: Dex must be at least {wd[4]} (passive point 8 Dex node). Defeat King in the Mists for 30 Spirit and socket Wind Dancer level 4.",
                expected="Wind Dancer is usable and reserves 30/30 Spirit. If Dex is short, use Herald of Ice or Jagged Edge (13 Dex/13 Int).",
                risk_level="low",
            ),
            VerificationTest(
                id="verify-mana-leech-act2",
                title="Verify Assassinate + Mana Leech sustain",
                steps="Act 1: kill packs with crits and watch mana refill (Assassinate). Act 2: put Mana Leech on Blade of Night and fight a boss without a Mana Flask.",
                expected="Critical kills restore 10 Mana. Watch whether continuous attacks drain mana faster than leech and regeneration can replace it.",
                risk_level="low",
            ),
            VerificationTest(
                id="verify-shade-combo",
                title="Test Shroud + Blade of Night + Crescendo Shadow Assault",
                steps="On an Act 2 Rare: Whispers of the Damned → Shroud → Blade of Night → Shadow Extraction (Lv 22+) → Shadow Assault (Crescendo I).",
                expected="Moon Dagger boosts the Ambush and Crescendo I repeats Shadow Assault's Final Strike.",
                risk_level="medium",
            ),
        ],
        stages=[
            ProgressionStageSpec(
                stage_id="act1-clearfell-geonor",
                label="Act 1",
                level_range=f"Lv 1–{STAGE1_LEVEL}",
                stage_type="campaign_early",
                summary=(
                    "Dagger Stab → Shroud & Ethereal Knives → dual Crone Knives (Lv 5) → Blade of Night (Lv 7) → the Dex → Int pair at "
                    "Passive points 8-9 for Wind Dancer and a fourth Int support (Lv 9-10) → leave the wheel on the attribute highway. "
                    f"Ends at {t1['dex']} Dex / {t1['int']} Int from the tree."
                ),
                build_id=s1["build_id"],
                scenarios=s1["scenarios"]["scenarios"],
                feel_audit=fa1,
                damage_profiles=s1["damage"],
                mechanic_upkeep=[STEALTH_UPKEEP],
                damage_gaps=ACT1_GAPS,
                allocation_order=STAGE1_NODES,
                leveling_steps=stage1_steps,
                skills=[
                    SkillGroupSpec(
                        label="Blade of Night (Main Ambush Cleave — Lv 7)",
                        gems=["Blade of Night", "Concentrated Area", "Cold Attunement", "Rapid Attacks I"],
                        role="Main",
                        notes=f"Tier 3: engrave at Lv 7 from an Uncut Skill Gem of level 3+. {_req('Blade of Night', 5)}. Normal Strikes get 30% more Attack Speed while dual wielding. Cold Attunement joins after passive point 9 (20 Int support total).",
                    ),
                    SkillGroupSpec(
                        label="Dagger Stab (Lv 1 Starter & 0-Mana Filler)",
                        gems=["Dagger Stab", "Execute I"],
                        role="Main",
                        notes="Free starting skill, 0 Mana, no attribute requirement. Rapid Attacks I lives here until Blade of Night.",
                    ),
                    SkillGroupSpec(
                        label="Shroud (Lv 1 Stealth / Blind / Darkness Opener)",
                        gems=["Shroud", "Conceal", "Volatile Shades"],
                        role="Utility",
                        notes="9 s cooldown. Conceal grants 10 Darkness on Stealth; Volatile Shades makes your Shade explode when it dies.",
                    ),
                    SkillGroupSpec(
                        label="Ethereal Knives (Lv 2 Stealth Ranged / Crit Weakness)",
                        gems=["Ethereal Knives", "Find Weakness"],
                        role="Boss",
                        notes="Used from Stealth it does not break Stealth; Find Weakness applies 5 Critical Weakness to targets at full life.",
                    ),
                    SkillGroupSpec(
                        label="Wind Dancer (Freythorn / 30 Spirit)",
                        gems=["Wind Dancer"],
                        spirit_cost=30,
                        role="Clear",
                        notes=f"Up to 3 stages of 10% more Evasion; being Hit consumes them for a knockback. {_req('Wind Dancer', 4)} — take the passive point 8 Dex node first, or run Herald of Ice / Jagged Edge.",
                    ),
                ],
                passive_milestones=[
                    _milestone(1, 5, "Straight damage + Nimble Hands; no attribute nodes needed yet."),
                    _milestone(6, 7, "Crit and Assassinate's mana on crit kill."),
                    _milestone(8, 9, "The early attribute pair: Wind Dancer level 4 needs 21 Dex, a 4th Int support needs 20 Int."),
                    _milestone(10, 15, "Skill speed, cooldown recovery, defence and life on kill (Crowbell and Una's Lute points)."),
                    _milestone(16, len(STAGE1_MAIN), "Dex highway out of the wheel; pre-pays Skinning Knife and Moon Dagger."),
                ],
                ascendancy_order=["No Ascendancy in Act 1 — get Cold Resistance to 40%+ for Count Geonor."],
                gear_priorities=[
                    GearSlotPriority(
                        slot="Weapon 1 & 2 (Dual-Wield)",
                        target_base=f"Starting dagger → {_base('Crone Knife')} ×2 → {_base('Simple Dagger')} [rare with flat Physical + Attack Speed; magic flat Physical or Cold is fine]",
                        priority_stats=["Adds Physical or Cold Damage", "% increased Physical Damage", "Attack Speed", "Accuracy"],
                        rune_or_soul_core="Lesser Tempered Rune (Adds 3 to 4 Physical) or Lesser Glacial Rune (Adds 3 to 5 Cold); Lesser Inspiration Rune (10 Mana per kill) if mana is tight",
                    ),
                    GearSlotPriority(
                        slot="Body Armour",
                        target_base=f"Hermit Garb (Lv 0) → {_base('Waxed Jacket')}",
                        priority_stats=["maximum Life", "Fire Resistance", "Cold Resistance"],
                        rune_or_soul_core="Lesser Glacial Rune (+10% Cold Resistance for Geonor)",
                    ),
                    GearSlotPriority(
                        slot="Helmet / Gloves / Boots",
                        target_base=f"{_base('Face Mask')} / {_base('Gauze Wraps')} / {_base('Frayed Shoes')}",
                        priority_stats=["Movement Speed on Boots", "flat Physical/Cold damage to Attacks on Gloves", "maximum Life", "Elemental Resistances"],
                        rune_or_soul_core="Lesser Storm / Desert / Glacial Rune (+10% Resistance)",
                    ),
                    GearSlotPriority(
                        slot="Rings / Amulet / Belt",
                        target_base="Jade Amulet (Lv 8, +10–15 Dex) + Sapphire Ring (Lv 12) + Iron Ring + Rawhide Belt",
                        priority_stats=["Dexterity (Jade implicit)", "flat Physical or Cold damage to Attacks", "maximum Life", "Elemental Resistances"],
                        rune_or_soul_core="N/A",
                    ),
                ],
                swap_checklist=[
                    ChecklistItem(id="dw-crone", label="Dual-wield Crone Knives at Lv 5 (1.8 attacks/s, 17% base crit)", required=True, category="gear"),
                    ChecklistItem(id="blade-night-lv7", label="Swap main skill Dagger Stab → Blade of Night (Lv 7) and move Rapid Attacks I over", required=True, category="skills"),
                    ChecklistItem(id="dex-before-wind", label="Reach 21 Dexterity before Wind Dancer (passive point 8) and 21 Intelligence before Cold Attunement (passive point 9)", required=True, category="swap"),
                    ChecklistItem(id="freythorn-wind", label="Clear Freythorn for 30 Spirit → Wind Dancer (or Herald of Ice / Jagged Edge)", required=True, category="quest"),
                    ChecklistItem(id="geonor-cold", label="Cold Resistance 40%+ before Count Geonor", required=True, category="defense"),
                ],
            ),
            ProgressionStageSpec(
                stage_id="act2-first-ascendancy",
                label="Act 2 and First Ascendancy",
                level_range="Lv 15–28",
                stage_type="campaign_early",
                summary=(
                    "Shadow Assault & Whispers (Lv 15) → Skinning Knife (Lv 16) → Mana Leech & Second Wind I → Moon Dagger (Lv 20) → "
                    f"Shadow Extraction (Lv 22) → gem level 8 and Assassin (Reaper's Touch). Tree ends at {t2['dex']} Dex / {t2['int']} Int; "
                    f"the Jade Amulet's minimum +{JADE_AMULET_MIN_DEX} Dex unlocks Sniper's Mark."
                ),
                build_id=s2["build_id"],
                scenarios=s2["scenarios"]["scenarios"],
                feel_audit=fa2,
                damage_profiles=s2["damage"],
                mechanic_upkeep=[STEALTH_UPKEEP, BLIND_UPKEEP, DARKNESS_UPKEEP, FULL_LIFE_UPKEEP],
                damage_gaps=ACT2_GAPS,
                allocation_order=STAGE2_NODES,
                leveling_steps=stage2_steps,
                skills=[
                    SkillGroupSpec(
                        label="Blade of Night (Main Ambush / Mana Leech)",
                        gems=["Blade of Night", "Concentrated Area", "Cold Attunement", "Mana Leech"],
                        role="Main",
                        notes=f"{_req('Blade of Night', 8)}. Mana Leech (Tier 2) leeches 8% of Physical Attack damage as Mana; Close Combat I (Tier 3) is the Act 3 upgrade.",
                    ),
                    SkillGroupSpec(
                        label="Shadow Assault (Lv 15 Shade Burst)",
                        gems=["Shadow Assault", "Crescendo I", "Rapid Attacks I"],
                        role="Boss",
                        notes="Tier 5 (Lv 14+). Crescendo I lets you use the Final Strike twice in succession, so its Shade dash repeats.",
                    ),
                    SkillGroupSpec(
                        label="Shadow Extraction (Lv 22 Darkness Finisher)",
                        gems=["Shadow Extraction", "Execute I", "Maim"],
                        role="Boss",
                        notes=f"Tier 7: {_req('Shadow Extraction', 7)}. Consumes Engulfed in Darkness from Blade of Night to make a backstabbing Shade. Execute I uses 5 of your {base_attr['str']} Str; Life Leech I as well needs a Lesser Robust Rune.",
                    ),
                    SkillGroupSpec(
                        label="Cobra Lash (Lv 15 Ranged Option)",
                        gems=["Cobra Lash", "Pierce I"],
                        role="Clear",
                        notes="30% more Attack Speed while dual wielding; chains from Stealth and turns an existing Poison into Necrotic Poison, so pair it with a Poison source. If it becomes your main skill, move Cold Attunement over rather than using a second copy.",
                    ),
                    SkillGroupSpec(
                        label="Shroud (2-Use Stealth / Blind / Bomb)",
                        gems=["Shroud", "Second Wind I", "Conceal", "Explosive Retreat"],
                        role="Utility",
                        notes="Second Wind I: two uses, cooldown recovers 50% slower. Explosive Retreat drops a bomb on entering Stealth.",
                    ),
                    SkillGroupSpec(
                        label="Sniper's Mark (Boss Mark + Mana Leech — needs 41 Dex)",
                        gems=["Sniper's Mark", "Mark of Siphoning I"],
                        role="Boss",
                        notes=f"{_req(SNIPER, 7)} (minimum level for a Tier 7 gem). Tree gives {t2['dex']}; add a Jade Amulet or skip. The next Critical Hit consumes the Mark for extra damage and a Frenzy Charge.",
                    ),
                    SkillGroupSpec(
                        label="Whispers of the Damned (Lv 15 Warcry)",
                        gems=["Whispers of the Damned"],
                        role="Boss",
                        notes="Tier 5. Links enemies so Chaos damage to one makes the others lose life, and Empowers your next Attacks with extra Chaos damage.",
                    ),
                    SkillGroupSpec(
                        label="Wind Dancer (Trial Honour Buff)",
                        gems=["Wind Dancer"],
                        spirit_cost=30,
                        role="Clear",
                        notes=f"Keep at level 6 ({wd[6]} Dex). Level 7 needs {wd[7]} Dex and level 8 needs {wd[8]}.",
                    ),
                ],
                passive_milestones=[
                    _milestone(18, 19, "Last Int travel before the damage clusters; covers gem level 7 (24 Int)."),
                    _milestone(20, 22, "Killer Instinct: +40% Attack damage on Full Life."),
                    _milestone(23, 25, "Shimmering before the Trial, then the first Blind node."),
                    _milestone(26, 28, "Distracted Target completes +65% damage vs Blinded and +20% Ambush damage."),
                    _milestone(29, len(MAIN_ORDER), "Kabala points: attribute travel toward Oath of the Brotherhood."),
                ],
                ascendancy_order=[
                    "1st Ascendancy (2 pts): Assassin → Critical Hits against Unique Targets (20% increased Critical Damage Bonus vs Unique enemies) → Reaper's Touch (15% more damage vs Rare and Unique + Reaper's Touch stacks).",
                    "Alternative for clear speed: First Blood (grants Bloodstalker: enter Stealth with a Shade, killing your Prey heals you and triggers a chaining blood dagger).",
                    f"Later pivot (Lv 45+): Infiltrator with Mail Breaker (Lv {mail['level']}, {mail['dex']} Dex/{mail['int']} Int, Ambushing Hits Break 400–500 Armour) + Target: Cadigan's Forge or Target: Maligaro's Workshop.",
                ],
                gear_priorities=[
                    GearSlotPriority(
                        slot="Weapon 1 (Main Hand)",
                        target_base=f"{_base('Moon Dagger')} → {_base('Engraved Knife')} [rare; magic +% Physical / flat Physical minimum]",
                        priority_stats=["Adds Physical Damage", "% increased Physical Damage", "Attack Speed", "Critical Hit Chance"],
                        rune_or_soul_core="Lesser Iron Rune (+14% Physical Damage) or Lesser Tempered Rune",
                    ),
                    GearSlotPriority(
                        slot="Weapon 2 (Off-Hand)",
                        target_base=f"{_base('Skinning Knife')} → second Moon Dagger / Engraved Knife",
                        priority_stats=["Adds Physical Damage", "% increased Physical Damage", "Attack Speed", "Critical Hit Chance"],
                        rune_or_soul_core="Lesser Iron Rune; Lesser Adept Rune (+6 Dex) if you are short on Dex",
                    ),
                    GearSlotPriority(
                        slot="Body Armour",
                        target_base=f"{_base('Marabout Garb')} → {_base('Wayfarer Jacket')}",
                        priority_stats=["maximum Life", "% Evasion & Energy Shield", "Elemental Resistances"],
                        rune_or_soul_core="Lesser Iron Rune (+14% Armour, Evasion and ES) or a Resistance Rune",
                    ),
                    GearSlotPriority(
                        slot="Helmet / Gloves / Boots",
                        target_base=f"{_base('Hooded Mask')} / {_base('Linen Wraps')} / {_base('Threaded Shoes')}",
                        priority_stats=["15%+ Movement Speed on Boots", "flat Physical + Attack Speed on Gloves", "maximum Life", "Elemental Resistances"],
                        rune_or_soul_core="Lesser Desert / Storm / Glacial Rune",
                    ),
                    GearSlotPriority(
                        slot="Jewelry & Belt",
                        target_base="Jade Amulet (+10–15 Dex) + Iron Ring + Sapphire Ring + Rawhide Belt; Golden Hoop (Lv 12, +8–12 all Attributes) fixes Dex and Int shortfalls",
                        priority_stats=["Dexterity", "maximum Life", "flat Physical Damage to Attacks", "Elemental Resistances"],
                        rune_or_soul_core="N/A",
                    ),
                ],
                swap_checklist=[
                    ChecklistItem(
                        id="attr-int-node",
                        label="Four Attribute nodes set to Dexterity and four to Intelligence (36 of each before gear). The tree marks them D and I.",
                        required=True,
                        category="swap",
                    ),
                    ChecklistItem(id="dw-moon-skinning", label="Skinning Knife at Lv 16, Moon Dagger at Lv 20, Engraved Knife at Lv 27", required=True, category="gear"),
                    ChecklistItem(id="shadow-assault-lv15", label="Shadow Assault + Whispers (Lv 15), Shadow Extraction (Lv 22)", required=True, category="skills"),
                    ChecklistItem(id="sekhema-prep", label="50%+ elemental resistances, 15% Movement Speed boots, Wind Dancer and Shimmering before the Trial", required=True, category="defense"),
                    ChecklistItem(id="sniper-dex", label="Sniper's Mark only with 41+ Dex (tree 36 + Jade Amulet)", required=False, category="gear"),
                    ChecklistItem(id="ascend-reaper", label="Assassin → Reaper's Touch (2 pts) after Trial 1 (or First Blood)", required=True, category="ascendancy"),
                ],
            ),
        ],
    )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    problems = plan_problems()
    if problems:
        raise SystemExit("Plan verification failed:\n- " + "\n- ".join(problems))
    print("PLAN: all allocation prefixes legal; level/point/gem/gear requirements verified")

    client = PoB2Client()
    try:
        cp_rows, cp_problems = verify_checkpoints_in_pob(client)
        for row in cp_rows:
            print(f"CHECKPOINT {row['step']:<22} Lv {row['level']:>2} pts {row['points']:>2} "
                  f"Str {row['str']}/{row['req_str']} Dex {row['dex']}/{row['req_dex']} Int {row['int']}/{row['req_int']} "
                  f"warnings {row['warnings']}")
        if cp_problems:
            raise SystemExit("PoB2 checkpoint verification failed:\n- " + "\n- ".join(cp_problems))

        s1 = build_stage1(client)
        s2 = build_stage2(client)
        for label, s in (("STAGE 1", s1), ("STAGE 2", s2)):
            st = s["stats"]
            print(label, st["offense"]["main_skill_name"],
                  {k: st["offense"][k] for k in ("combined_dps", "full_dps", "crit_chance", "crit_multiplier", "speed", "mana_cost")},
                  {k: st["defense"][k] for k in ("life", "energy_shield", "evasion", "spirit", "spirit_unreserved",
                                                 "fire_res", "cold_res", "lightning_res", "phys_max_hit", "total_ehp")},
                  "ATTR:", st["attributes"], "WARNS:", st.get("warnings"))
            if st.get("warnings"):
                raise SystemExit(f"{label} has PoB2 warnings: {st['warnings']}")

        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            fa1 = audit_build_feel(s1["stats"], stage_type="campaign_early", active_buttons=2,
                                   clear_tags=["Melee", "AoE", "Strike"], ramp_time_s=0.25, mandatory_uniques=0,
                                   conn=conn, boss_stats=s1["scenarios"]["boss_stats"])
            fa2 = audit_build_feel(s2["stats"], stage_type="campaign_early", active_buttons=2,
                                   clear_tags=["Melee", "AoE", "Shade"], ramp_time_s=0.25, mandatory_uniques=0,
                                   conn=conn, boss_stats=s2["scenarios"]["boss_stats"])
        print("STAGE 1 FEEL:", fa1["overall_score"], fa1["grade"], [(g["status"], g["category"]) for g in fa1["gates"]])
        print("STAGE 2 FEEL:", fa2["overall_score"], fa2["grade"], [(g["status"], g["category"]) for g in fa2["gates"]])
        print("STAGE 2 BLIND SPOTS:", s2["blind_spots"]["summary"])

        spec = build_spec(s1, s2, fa1, fa2)
        pub = publish_guide(spec, client=client, save_xml_to_pob2=False)
        for st in spec.stages:
            if st.live_stats.get("warnings"):
                raise SystemExit(f"{st.stage_id} published with warnings: {st.live_stats['warnings']}")
        print("\n=== PUBLISH RESULT ===")
        for k in ("slug", "title", "overall_grade", "overall_score", "html_path", "embed_html_path", "json_path", "md_path"):
            print(f"{k}: {pub[k]}")
        print("share_code len:", len(pub["share_code"]))

        decoded = decode_guide_share_code(pub["share_code"])
        assert decoded.slug == SLUG
        assert len(decoded.stages) == 2
        assert SLUG in [g["slug"] for g in list_guides()]
    finally:
        client.close()


if __name__ == "__main__":
    main()
