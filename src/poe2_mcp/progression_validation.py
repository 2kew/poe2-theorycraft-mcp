"""Check that a hydrated guide is playable at the levels it claims.

`validate_progression(spec)` returns findings shaped `{severity, code, path, message}`:

* ``error``   - provable from the exported PoB2 XML, structured step fields, or an explicit gem level in
  step text that cannot be reached before the step ends. Safe to block publishing on.
* ``warning`` - likely problem, but the evidence is prose, a convention, or a restriction that PoB2 does
  not encode. Show it; do not reject a guide because of it.

Level data comes from the vendored PoB2 Lua tables (gems, quests) and `data/poe2.db` (bases, passives).
Nothing here starts PoB2 or touches the network.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from poe2_mcp import db, draft_preferences, item_classes, quest_rewards
from poe2_mcp.config import DB_PATH, POB2_SRC_DIR
from poe2_mcp.guide_schema import BuildGuideSpec, LevelingStep, ProgressionStageSpec, SkillGroupSpec
from poe2_mcp.pob_codec import decode_pob_code
from poe2_mcp.profiles import PROGRESSION_PROFILES

Finding = dict[str, str]

# Players are often a few levels below an area, so a quest counts as reachable up to this far ahead.
_QUEST_LEVEL_SLACK = 5
_MAX_ASCENDANCY_POINTS = 8
# Captured monsters come as their own gems; Maul and Rend are the bear and wyvern basic attacks.
_UNCUT_EXCEPTIONS = frozenset({"Summon Spectre", "Tamed Companion", "Maul", "Rend"})
_BOUND_RE = re.compile(r"^(Spectre|Companion)\s*:", re.I)  # PoB2 names these gems after the monster: "Spectre: Vaal Guard"
_MAX_CUT_GEM_LEVEL = 20
_ENGINE_SOURCES = frozenset({"Default Attack", "Explode", "Thorns"})  # groups PoB2 adds by itself
_WEAPON_RULE_RE = re.compile(r"attack as though using|counts as (?:dual|all)|hollow palm")  # lets a skill use other weapons

_DASH = r"[-‐-―−]"
_LV = r"(?:levels?|lvls?\.?|lv\.?)"
_RANGE_RE = re.compile(rf"(\d{{1,3}})\s*(?:{_DASH}|to\b|→)\s*(?:{_LV}\s*)?(\d{{1,3}})", re.I)
_ACT_RE = re.compile(rf"\bacts?\s*\d+(?:\s*(?:{_DASH}|&|to\b)\s*\d+)?", re.I)
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_POINTS_RE = re.compile(rf"\s*(?:passive\s+)?(?:pts?\.?|points?)\s*(\d+)(?:\s*(?:{_DASH}|to\b)\s*(\d+))?", re.I)
_EXTRA_POINTS_RE = re.compile(r"Grants? (\d+) (?:additional )?Passive Skill Points?", re.I)
_LEAD_LEVEL_RE = re.compile(rf"Uncut (?:Skill|Spirit) Gems?\s*\(?\s*{_LV}\s*(\d+)", re.I)
_LEAD_TIER_RE = re.compile(r"Uncut Support Gems?\s*\(?\s*Tier\s*(\d+)", re.I)
_DIRECT_LEVEL_RE = re.compile(rf"\s*\(?\s*(?:gem\s+)?{_LV}\s*(\d+)", re.I)
_TO_LEVEL_RE = re.compile(rf"\bto\s+(?:gem\s+)?{_LV}\s*(\d+)", re.I)
_UPGRADE_RE = re.compile(r"\b(?:upgrad\w*|level(?:ling|ing)?|raise|bring|take|get)\b", re.I)
_CHAR_LEVEL_RE = re.compile(
    r"\b(?:at|by|from|until|once|needs?|requires?|when|reach(?:ing)?|usable)\s+"
    rf"(?:you(?:'re| are| reach| hit)?\s+)?(?:at\s+)?(?:character\s+)?{_LV}\s*(\d+)",
    re.I,
)
_HEDGE_RE = re.compile(
    r"\b(?:later|next|eventually|soon|optional(?:ly)?|if|when|once|until|before|after|aim|goal|plan|save|don't|do not|not yet)\b",
    re.I,
)


# --------------------------------------------------------------------------------------------------
# Game data
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Gem:
    name: str
    effect_id: str
    tier: int  # 0 = granted by items/tree or Lineage: not cut from an uncut gem
    support: bool
    levels: dict[int, int] = field(hash=False)
    basic: bool = False  # a weapon's default attack
    weapons: frozenset[str] = field(default=frozenset(), hash=False)  # empty = any weapon
    attribute_shares: tuple[int, int, int] = (0, 0, 0)  # reqStr, reqDex, reqInt from Gems.lua
    further_types: tuple[frozenset[str], ...] = ()  # skill types of each other skill in the gem, like the bolts a ballista fires

    def attributes_at(self, gem_level: int) -> dict[str, int]:
        """Strength, Dexterity and Intelligence this gem level needs: PoB2's calcLib.getGemStatRequirement."""
        need = self.required_level(gem_level)
        if self.support or not need:
            return {"str": 0, "dex": 0, "int": 0}
        out = {}
        for key, share in zip(("str", "dex", "int"), self.attribute_shares):
            req = math.floor((5 + (need - 3) * 1.7) * (share / 100) ** 0.9 + 0.5) + 4 if share else 0
            out[key] = 0 if req < 8 else req
        return out

    def required_level(self, gem_level: int) -> int | None:
        """Character level for `gem_level`; a gem cannot be cut below its own tier."""
        return self.levels.get(gem_level if self.support else max(gem_level, self.tier))

    def best_level_at(self, char_level: int) -> int | None:
        usable = [g for g, need in self.levels.items() if need <= char_level and g >= self.tier]
        return max(usable, default=None)


def bound_gem(name: str) -> str:
    """The gem a player has behind PoB2's name for one with a monster in it. Any other name stays as it is."""
    found = _BOUND_RE.match(str(name).strip())
    return {"spectre": "Summon Spectre", "companion": "Tamed Companion"}[found.group(1).lower()] if found else str(name)


def usable_from_level(name: str) -> int | None:
    """Character level at which an uncut gem can first become this skill, or None when PoB2 does not say."""
    gem = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR)).gems_by_name.get(str(name).strip().lower())
    if not gem or not (gem.support or gem.tier > 0) or (need := gem.required_level(1)) is None:
        return None
    return max(1, need)  # a requirement of 0 means from the start


def best_gem_level(name: str, char_level: int) -> int | None:
    """Highest gem level this character level can use, or None for supports, granted skills and gems that are still too early."""
    gem = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR)).gems_by_name.get(str(name).strip().lower())
    return gem.best_level_at(char_level) if gem and not gem.support and gem.tier > 0 else None


def best_gem_level_within(name: str, char_level: int, attributes: dict[str, float]) -> int | None:
    """Highest gem level this character can use with the attributes it has (keys str, dex, int), never below the gem's tier."""
    gem = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR)).gems_by_name.get(str(name).strip().lower())
    if not gem or gem.support or gem.tier <= 0:
        return None
    have = {k[:3].lower(): float(v or 0) for k, v in attributes.items()}
    usable = [g for g, need in gem.levels.items() if need <= char_level and gem.tier <= g <= _MAX_CUT_GEM_LEVEL
              and all(v <= have.get(k, 0) for k, v in gem.attributes_at(g).items())]
    return max(usable, default=None)


def further_skill_types(name: str) -> tuple[frozenset[str], ...]:
    """The skill types of each other skill a gem brings: what a ballista fires, not the act of placing it."""
    gem = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR)).gems_by_name.get(str(name).strip().lower())
    return gem.further_types if gem else ()


def gem_tier(name: str) -> int:
    """The lowest gem level a gem can be cut at; 0 for supports and granted skills."""
    gem = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR)).gems_by_name.get(str(name).strip().lower())
    return gem.tier if gem and not gem.support else 0


def most_passive_points(level: int) -> int:
    """Passive points at this level with every campaign quest done, before items and passives that add more."""
    data = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR))
    return level - 1 + sum(points for _, points in data.quest_points)


def usual_passive_points(level: int) -> int:
    """Passive points at this level with the campaign quests done that a character of this level can have reached."""
    data = _game_data(Path(DB_PATH), Path(POB2_SRC_DIR))
    return level - 1 + sum(points for area, points in data.quest_points if area <= level + _QUEST_LEVEL_SLACK)


def _gem_need(gem: _Gem, gem_level: int, need: int) -> str:
    """Why this gem needs that character level. A gem asked for below its own tier cannot exist at that level."""
    if not gem.support and gem_level < gem.tier:
        return f"{gem.name} cannot be cut below gem level {gem.tier}, which needs character level {need}"
    return f"{gem.name} level {gem_level} needs character level {need}"


@dataclass(frozen=True)
class _GameData:
    gems_by_effect: dict[str, _Gem]
    gems_by_name: dict[str, _Gem]
    gem_re: re.Pattern[str] | None
    quest_points: tuple[tuple[int, int], ...]  # (area level, passive points)
    bases: dict[str, tuple[str, int, int]]  # lower name -> (name, lowest req, highest req)
    base_re: re.Pattern[str] | None
    node_types: dict[int, tuple[str, str]]  # node id -> (type, ascendancy)
    extra_point_nodes: dict[int, int]
    grant_nodes: dict[int, str] = field(default_factory=dict)  # node id -> text that grants a skill
    node_names: dict[int, str] = field(default_factory=dict)  # node id -> lower name
    weapon_classes: dict[str, str] = field(default_factory=dict)  # lower weapon base name -> class
    retired_gems: dict[str, str] = field(default_factory=dict)  # lower name -> name of a gem the live game no longer drops
    # node id -> (default name, {lower class or ascendancy: (name, stats)}) for passives that change with the class
    class_nodes: dict[int, tuple[str, dict[str, tuple[str, str]]]] = field(default_factory=dict)
    passive_names: dict[int, str] = field(default_factory=dict)  # node id -> name as written

    def base_in(self, text: str) -> tuple[str, int, int] | None:
        """Exact base, else the longest base name contained in a magic/normal item name."""
        low = f" {text.strip().lower()} "
        hits = [b for b in self.bases if f" {b} " in low]
        return self.bases[max(hits, key=len)] if hits else None


def _name_regex(names: Iterable[str]) -> re.Pattern[str] | None:
    ordered = sorted({n for n in names if n}, key=len, reverse=True)
    if not ordered:
        return None
    return re.compile(r"(?<![\w'])(?:" + "|".join(map(re.escape, ordered)) + r")(?![\w'])")


def _load_gems(src: Path) -> tuple[dict[str, _Gem], dict[str, _Gem]]:
    by_effect: dict[str, _Gem] = {}
    by_name: dict[str, _Gem] = {}
    gems_lua = src / "Data" / "Gems.lua"
    if not gems_lua.is_file():
        return by_effect, by_name
    levels: dict[str, dict[int, int]] = {}
    weapons: dict[str, frozenset[str]] = {}
    types: dict[str, frozenset[str]] = {}
    for path in sorted((src / "Data" / "Skills").glob("*.lua")):
        if path.stem in ("minion", "spectre", "SkillAssets"):
            continue
        effect = ""
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r'^skills\["([^"]+)"\](?:(?!^skills\[).)*?^\tweaponTypes = \{(.*?)^\t\}', text, re.M | re.S):
            weapons[m.group(1)] = item_classes.usable_with(re.findall(r'\["([^"]+)"\] = true', m.group(2)))
        for line in text.splitlines():
            if line.startswith('skills["'):
                effect = line.split('"', 2)[1]
            elif effect and line.startswith("\tskillTypes = {"):
                types[effect] = frozenset(re.findall(r"\[SkillType\.(\w+)\] = true", line))
            elif effect and "levelRequirement" in line:
                m = re.match(r"\s*\[(\d+)\] = \{.*?\blevelRequirement = (\d+)", line)
                if m:
                    levels.setdefault(effect, {})[int(m.group(1))] = int(m.group(2))
    for block in re.split(r'\n\t\["', gems_lua.read_text(encoding="utf-8", errors="replace")):
        name = re.search(r'\n\t\tname = "((?:[^"\\]|\\.)*)"', block)
        effect_id = re.search(r'\n\t\tgrantedEffectId = "([^"]+)"', block)
        if not name or not effect_id:
            continue
        tier = re.search(r"\n\t\tTier = (\d+)", block)
        shares = tuple(int(m.group(1)) if (m := re.search(rf"\n\t\treq{a} = (\d+)", block)) else 0 for a in ("Str", "Dex", "Int"))
        gem = _Gem(
            name=name.group(1).replace('\\"', '"'),
            effect_id=effect_id.group(1),
            tier=int(tier.group(1)) if tier else 0,
            support='gemType = "Support"' in block,
            levels=levels.get(effect_id.group(1), {}),
            basic='variantId = "PlayerDefault' in block,
            weapons=weapons.get(effect_id.group(1), frozenset()),
            attribute_shares=shares,  # type: ignore[arg-type]
            further_types=tuple(types[e] for e in re.findall(r'\n\t\tadditionalGrantedEffectId\d+ = "([^"]+)"', block) if e in types),
        )
        # Some skills also have hidden Tier 0 variants, by name or by effect: players mean the one they can cut.
        held = by_effect.get(gem.effect_id)
        if held is None or (held.tier <= 0 < gem.tier):
            by_effect[gem.effect_id] = gem
        current = by_name.get(gem.name.lower())
        if current is None or (current.tier <= 0 < gem.tier):
            by_name[gem.name.lower()] = gem
    return by_effect, by_name


def is_basic_attack(name: str) -> bool:
    """Whether `name` is the attack every weapon of a type comes with, e.g. Bow Shot. Nobody has to list it as a skill."""
    gem = _game_data(DB_PATH, POB2_SRC_DIR).gems_by_name.get(name.strip().lower())
    return bool(gem and gem.basic)


def quest_reward_choices(level: int) -> list[dict[str, Any]]:
    """Every quest reward a character of this level can have: its PoB2 config key and its options.

    Each option maps its lines (text with the number as '#') to their numbers. A quest gives exactly one option."""
    out: list[dict[str, Any]] = []
    for reward in quest_rewards.REWARDS:
        if reward["points"] or reward["area_level"] > level + _QUEST_LEVEL_SLACK:
            continue
        options = []
        for text in reward["options"] or (reward["stat"],):
            option: dict[str, float] = {}
            for line in text.split("\n"):
                if m := re.search(r"\d+(?:\.\d+)?", line):
                    option[quest_line_key(line)] = option.get(quest_line_key(line), 0) + float(m.group())
            options.append(option)
        out.append({"config_key": reward["config_key"], "options": options})
    return out


def quest_line_key(line: str) -> str:
    return re.sub(r"\d+(?:\.\d+)?", "#", line.strip()).lower()


def _game_data(db_path: Path, src: Path) -> _GameData:
    """Cached game data, reloaded when a patch sync rewrites the index or the PoB2 tables."""
    files = (db_path, src / "Data" / "Gems.lua")
    return _load_game_data(db_path, src, tuple(f.stat().st_mtime_ns if f.is_file() else 0 for f in files))


@lru_cache(maxsize=2)
def _load_game_data(db_path: Path, src: Path, _mtimes: tuple[int, ...]) -> _GameData:
    by_effect, by_name = _load_gems(src)
    bases: dict[str, tuple[str, int, int]] = {}
    nodes: dict[int, tuple[str, str]] = {}
    extra: dict[int, int] = {}
    grants: dict[int, str] = {}
    names: dict[int, str] = {}
    classes: dict[str, str] = {}
    retired: dict[str, str] = {}
    class_nodes: dict[int, tuple[str, dict[str, tuple[str, str]]]] = {}
    written: dict[int, str] = {}
    if db_path.is_file():
        conn = sqlite3.connect(db_path)
        try:
            for name, req in conn.execute("SELECT name, req_level FROM bases"):
                _, lo, hi = bases.get(name.lower(), (name, req, req))
                bases[name.lower()] = (name, min(lo, req), max(hi, req))
            for name, item_class in conn.execute("SELECT name, item_class FROM bases WHERE slot LIKE 'Weapon%'"):
                classes[name.lower()] = item_class
            for name, gone in conn.execute(
                "SELECT name, MIN(availability = 'retired_or_unavailable') FROM gems GROUP BY LOWER(name)"
            ):
                if gone:
                    retired[name.lower()] = name
            for nid, name, ntype, asc, stats in conn.execute("SELECT id, name, node_type, ascendancy, stats_text FROM passives"):
                nodes[int(nid)] = (ntype, asc or "")
                names[int(nid)] = (name or "").lower()
                written[int(nid)] = name or ""
                granted = [int(n) for n in _EXTRA_POINTS_RE.findall(stats or "")]
                if granted:
                    extra[int(nid)] = max(granted)
                if re.search(r"\b(?:grants?|triggers?|casts?)\b", stats or "", re.I):
                    grants[int(nid)] = stats.lower()
            for nid, name, options, stats in conn.execute(
                "SELECT id, name, options_json, stats_text FROM passives WHERE is_notable = 1 AND options_json IS NOT NULL"
            ):
                versions = {k.lower(): (v.get("name") or name, "; ".join(v.get("stats") or [])) for k, v in (json.loads(options) or {}).items() if isinstance(v, dict)}
                # Classes without their own version see the node's own name and stats. Newer trees leave that default out of the options.
                versions[""] = (name, "; ".join(line.strip() for line in (stats or "").splitlines() if line.strip()))
                class_nodes[int(nid)] = (name, versions)
        except sqlite3.Error:
            pass  # An index from an older schema: the affected checks report missing data instead.
        finally:
            conn.close()
    return _GameData(
        gems_by_effect=by_effect,
        gems_by_name=by_name,
        gem_re=_name_regex(g.name for g in by_name.values() if g.tier > 0),
        quest_points=quest_rewards.passive_points(),
        bases=bases,
        # One-word bases ("Ring", "Ruby", "Garment") are ordinary words in prose.
        base_re=_name_regex(name for name, _, _ in bases.values() if " " in name),
        node_types=nodes,
        extra_point_nodes=extra,
        grant_nodes=grants,
        node_names=names,
        weapon_classes=classes,
        retired_gems=retired,
        class_nodes=class_nodes,
        passive_names=written,
    )


# --------------------------------------------------------------------------------------------------
# Level ranges
# --------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class _Levels:
    start: int
    end: int | None  # None = open ended ("64+") or a single level that runs until the next step
    is_range: bool


def _parse_levels(text: Any) -> _Levels | None:
    """Read "Lv 1-15 (18 Passives)", "Act 1 (Lv 1-14)", "6" or "72+"; None when no level is stated."""
    full = _ACT_RE.sub(" ", str(text or ""))
    bare = _PAREN_RE.sub(" ", full)
    # Prefer a number marked as a level, then any number outside parentheses.
    marked = next((m for part in (bare, full) if (m := re.search(rf"{_LV}\s*(?=\d)", part, re.I))), None)
    source = marked.string[marked.end() :] if marked else bare
    number = re.search(r"\d{1,3}", source)
    if not number:
        return None
    span = _RANGE_RE.match(source, number.start())
    if span:
        return _Levels(int(span.group(1)), int(span.group(2)), True)
    return _Levels(int(number.group()), None, False)


def _is_leveling(stage: ProgressionStageSpec) -> bool:
    return bool(re.search(r"campaign|level|\bact", stage.stage_type or "", re.I))


# --------------------------------------------------------------------------------------------------
# Checkpoint snapshot (XML, or live_stats when there is no usable XML)
# --------------------------------------------------------------------------------------------------
@dataclass
class _GemUse:
    name: str
    effect_id: str
    level: int
    enabled: bool


@dataclass
class _Group:
    gems: list[_GemUse]
    enabled: bool = True
    source: str = ""
    sets: frozenset[int] | None = None  # None = unknown (no XML)


@dataclass
class _Item:
    slot: str
    name: str
    base_text: str
    rarity: str
    level_req: int | None
    text: str = ""
    item_id: str = ""


@dataclass
class _Snapshot:
    origin: str
    level: int | None = None
    groups: list[_Group] = field(default_factory=list)
    items: list[_Item] = field(default_factory=list)
    attributes: dict[str, float] = field(default_factory=dict)
    nodes: list[int] | None = None
    weapon_nodes: list[set[int]] = field(default_factory=list)
    uses_second_set: bool = False


def _int(value: Any) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _gem_level(value: Any) -> int:
    level = _int(value)
    return 1 if level is None else level


def _active_child(parent: ET.Element | None, tag: str, attr: str, by_index: bool = False) -> ET.Element | None:
    if parent is None:
        return None
    children = parent.findall(tag)
    wanted = parent.get(attr)
    if by_index:
        index = _int(wanted) or 1
        return children[index - 1] if 0 < index <= len(children) else (children[0] if children else None)
    return next((c for c in children if c.get("id") == wanted), children[0] if children else None)


def _parse_item(text: str, slot: str) -> _Item | None:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    rarity = ""
    if lines and lines[0].startswith("Rarity:"):
        rarity = lines.pop(0).split(":", 1)[1].strip().upper()
    if not lines:
        return None
    has_base_line = rarity in ("RARE", "UNIQUE") and len(lines) > 1 and ":" not in lines[1]
    level_req = next((_int(ln.split(":", 1)[1].strip()) for ln in lines if ln.startswith("LevelReq:")), None)
    return _Item(slot, lines[0], lines[1] if has_base_line else lines[0], rarity, level_req, "\n".join(lines))


def _snapshot_from_xml(xml: str) -> _Snapshot:
    if re.search(r"<!(?:DOCTYPE|ENTITY)", xml, re.I):
        raise ValueError("DOCTYPE/ENTITY declarations are not allowed")
    root = ET.fromstring(xml)
    build = root.find("Build")
    if build is None:
        raise ValueError("no <Build> section")
    snap = _Snapshot(origin="pob_code", level=_int(build.get("level")))
    stats = {s.get("stat"): _int(s.get("value")) for s in build.findall("PlayerStat")}
    for attr in ("Str", "Dex", "Int"):
        if stats.get(attr) is not None and stats.get(f"Req{attr}") is not None:
            snap.attributes[attr.lower()] = stats[attr]
            snap.attributes[f"req_{attr.lower()}"] = stats[f"Req{attr}"]

    skills = root.find("Skills")
    skill_set = _active_child(skills, "SkillSet", "activeSkillSet")
    container = skill_set if skill_set is not None else skills
    for el in container.findall("Skill") if container is not None else []:
        if el.get("removed") == "true":
            continue
        gems = [
            _GemUse(g.get("nameSpec") or "", g.get("skillId") or "", _gem_level(g.get("level")), g.get("enabled") != "false")
            for g in el.findall("Gem")
        ]
        # PoB2 treats a missing flag as enabled and any value other than "true" as disabled.
        sets = frozenset(n for n in (1, 2, 3) if el.get(f"set{n}") in (None, "true"))
        enabled = "true" in (el.get("enabled"), el.get("active"))
        snap.groups.append(_Group(gems, enabled, el.get("source") or "", sets))

    items_el = root.find("Items")
    texts = {i.get("id"): i.text or "" for i in (items_el.findall("Item") if items_el is not None else [])}
    item_set = _active_child(items_el, "ItemSet", "activeItemSet")
    slot_parent = item_set if item_set is not None else items_el
    equipped = [(s.get("name") or "", s.get("itemId")) for s in (slot_parent.findall("Slot") if slot_parent is not None else [])]
    snap.uses_second_set = any("swap" in name.lower() and iid in texts for name, iid in equipped)

    spec = _active_child(root.find("Tree"), "Spec", "activeSpec", by_index=True)
    if spec is not None:
        snap.nodes = quest_rewards.without_rewards(int(n) for n in re.findall(r"\d+", spec.get("nodes") or ""))
        for n in (1, 2, 3):
            ws = spec.find(f"WeaponSet{n}")
            snap.weapon_nodes.append({int(x) for x in re.findall(r"\d+", ws.get("nodes") or "")} if ws is not None else set())
        snap.uses_second_set = snap.uses_second_set or bool(snap.weapon_nodes[1])
        equipped += [(f"Jewel {s.get('nodeId')}", s.get("itemId")) for s in spec.findall("Sockets/Socket")]
    for slot, iid in equipped:
        item = _parse_item(texts[iid], slot) if iid in texts else None
        if item:
            item.item_id = iid or ""
            snap.items.append(item)
    return snap


def _snapshot_from_live(live: dict[str, Any]) -> _Snapshot | None:
    def _dict(value: Any) -> dict[str, Any]:
        return value if isinstance(value, dict) else {}

    snap = _Snapshot(origin="live_stats", level=_int(_dict(live.get("character")).get("level")))
    if snap.level is None:
        return None
    for grp in live.get("skills") or []:
        if not isinstance(grp, dict):
            continue
        gems = [
            _GemUse(str(g.get("name") or ""), str(g.get("granted_effect_id") or ""), _gem_level(g.get("level")), g.get("enabled") is not False)
            for g in grp.get("gems") or []
            if isinstance(g, dict)
        ]
        snap.groups.append(_Group(gems, grp.get("enabled") is not False, str(grp.get("source") or "")))
    for slot, item in _dict(live.get("equipment")).items():
        if isinstance(item, dict):
            base = str(item.get("base_name") or "")
            snap.items.append(_Item(str(slot), str(item.get("name") or base), base, str(item.get("rarity") or ""), None))
    snap.attributes = {k: v for k, v in _dict(live.get("attributes")).items() if isinstance(v, (int, float))}
    return snap


# --------------------------------------------------------------------------------------------------
# Validator
# --------------------------------------------------------------------------------------------------
class _Validator:
    def __init__(self, data: _GameData) -> None:
        self.data = data
        self.requested_weapon = ""
        self.requested_words = ""
        self.findings: list[Finding] = []

    def add(self, severity: str, code: str, path: str, message: str) -> None:
        finding = {"severity": severity, "code": code, "path": path, "message": message}
        if finding not in self.findings:
            self.findings.append(finding)

    # -- shared rules ------------------------------------------------------------------------------
    def quest_points(self, level: int | None = None) -> int:
        return sum(p for area, p in self.data.quest_points if level is None or area <= level + _QUEST_LEVEL_SLACK)

    def check_support_tier(self, gem: _Gem, level: int, path: str, when: str) -> None:
        """Uncut Support tiers have no level requirement in game data: use the campaign convention."""
        profile = min(
            (p for p in PROGRESSION_PROFILES.values() if p["max_area_level"] >= level),
            key=lambda p: p["max_area_level"],
            default=None,
        )
        cap = profile["max_support_tier"] if profile else None
        if cap is not None and gem.tier > cap:
            self.add(
                "warning",
                "support_tier_early",
                path,
                f"{gem.name} is a Tier {gem.tier} support, but campaign guides assume Tier {cap} at most {when}. "
                f"Link a lower tier first or say where the Tier {gem.tier} Uncut Support Gem comes from.",
            )

    # -- checkpoints -------------------------------------------------------------------------------
    def snapshot(self, stage: ProgressionStageSpec, path: str) -> _Snapshot | None:
        code = (stage.pob_code or "").strip()
        if "pobb.in/" in code:
            self.add("warning", "pob_code_unresolved", f"{path}.pob_code", "Links are not fetched here. Store the exported PoB2 code so the checkpoint can be checked.")
        elif code:
            try:
                return _snapshot_from_xml(decode_pob_code(code))
            except (ValueError, ET.ParseError) as exc:
                self.add("warning", "pob_code_unreadable", f"{path}.pob_code", f"The PoB2 code could not be read, so gems, gear and weapon sets were not checked from it: {exc}")
        return _snapshot_from_live(stage.live_stats or {})

    def check_checkpoint(self, stage: ProgressionStageSpec, snap: _Snapshot, path: str) -> None:
        at = f"{path}.{snap.origin}"
        level = snap.level
        if not level or level < 1:
            self.add("warning", "checkpoint_level_unknown", at, "The checkpoint has no character level, so level requirements were not checked.")
            return
        live_char = (stage.live_stats or {}).get("character")
        live_char = live_char if isinstance(live_char, dict) else {}
        live_level = _int(live_char.get("level"))
        if live_level is not None and live_level != level:
            self.add("warning", "checkpoint_level_mismatch", f"{path}.live_stats.character.level", f"live_stats is for level {live_level} but the PoB2 code is level {level}. Refresh the stage.")
        levels = _parse_levels(stage.level_range)
        if levels and (level < levels.start or (levels.is_range and levels.end is not None and level > levels.end)):
            self.add("warning", "checkpoint_outside_range", f"{path}.level_range", f"The checkpoint is level {level}, outside the stage range '{stage.level_range}'.")

        if snap.origin == "pob_code":
            self.check_grant_markers(snap, at)
        for group in snap.groups:
            # Item, tree and default-attack skills take their level from the character automatically.
            if not group.source:
                for gem in group.gems:
                    self.check_checkpoint_gem(gem, group.enabled, level, at)
        if snap.origin == "pob_code":  # live_stats do not say what grants a skill
            self.check_skill_sources(snap, at)
            self.check_weapon_types(snap, at)
        for item in snap.items:
            self.check_item(item, level, at)
        for attr, label in (("str", "Strength"), ("dex", "Dexterity"), ("int", "Intelligence")):
            have, need = snap.attributes.get(attr), snap.attributes.get(f"req_{attr}")
            if have is not None and need is not None and need > have:
                self.add("error", "attribute_requirement", f"{at}.attributes.{attr}", f"The level {level} checkpoint needs {need:g} {label} but has {have:g}.")
        self.check_points(snap, live_char if live_level == level else {}, level, at)

    def check_grant_markers(self, snap: _Snapshot, at: str) -> None:
        """PoB2 writes where a granted skill comes from. Anyone can write that text, so look the source up."""
        if not self.data.node_names:
            return
        allocated = set(snap.nodes or []).union(*snap.weapon_nodes)
        for group in snap.groups:
            source = group.source
            if not source or source in _ENGINE_SOURCES:
                continue
            kind, _, rest = source.partition(":")
            number = rest.partition(":")[0]
            found = False
            if kind == "Item":
                found = any(item.item_id == number for item in snap.items)
            elif kind == "Tree" and number.isdigit():
                # An item can allocate the passive too: an anointed amulet, for example.
                name = self.data.node_names.get(int(number))
                found = int(number) in allocated or bool(name) and any(
                    f"allocates {name}" in item.text.lower() for item in snap.items
                )
            if found:
                continue
            group.source = ""  # so that its gems are checked like any other
            if group.enabled:
                name = group.gems[0].name if group.gems else "A skill"
                self.add("error", "grant_source_missing", f"{at}.skills[{name}]", f"The export says that {source} grants {name}, but this build does not have that source equipped or allocated.")

    def check_weapon_types(self, snap: _Snapshot, at: str) -> None:
        """Each skill needs a weapon it can be used with in at least one weapon set it is assigned to."""
        if not self.data.weapon_classes:
            return
        held: dict[int, set[str]] = {1: set(), 2: set()}
        for item in snap.items:
            if item.slot.startswith("Weapon"):
                base = self.data.base_in(item.base_text)
                if base is None:
                    return  # an unknown base can be any weapon
                if item_class := self.data.weapon_classes.get(base[0].lower()):
                    held[2 if "Swap" in item.slot else 1].add(item_class)
        texts = [item.text.lower() for item in snap.items]
        texts += [self.data.node_names.get(n, "") for n in snap.nodes or []]
        flexible = any(_WEAPON_RULE_RE.search(text) for text in texts)
        for group in snap.groups:
            if group.source or not group.enabled or group.sets is None:
                continue
            sets = [n for n in (1, 2) if n in group.sets and (n == 1 or snap.uses_second_set)]
            if not sets:
                continue
            for use in group.gems:
                gem = self.data.gems_by_effect.get(use.effect_id) or self.data.gems_by_name.get(use.name.lower())
                if not gem or gem.support or not use.enabled or not gem.weapons:
                    continue
                if any(held[n] & gem.weapons or (not held[n] and "None" in gem.weapons) for n in sets):
                    continue
                where = " or ".join(f"Set {n} ({', '.join(sorted(held[n])) or 'no weapon'})" for n in sets)
                self.add(
                    "warning" if flexible else "error",
                    "weapon_type_mismatch",
                    f"{at}.skills[{gem.name}]",
                    f"{gem.name} needs {', '.join(sorted(gem.weapons - {'None'}))}, but it is assigned to {where}. Equip a fitting weapon or assign the skill to the set that has one.",
                )

    def check_retired_gems(self, stage: ProgressionStageSpec, snap: _Snapshot | None, path: str) -> None:
        """PoB2 still offers gems that the live game has removed."""
        places: list[tuple[str, str]] = []
        for group in snap.groups if snap else []:
            if group.enabled and not group.source:
                places += [(f"{path}.{snap.origin}.skills[{g.name}]", g.name) for g in group.gems if g.enabled]
        for i, skill in enumerate(stage.skills):
            places += [(f"{path}.skills[{i}].gems", g) for g in skill.gems]
        for i, step in enumerate(stage.leveling_steps):
            at = f"{path}.leveling_steps[{i}]"
            places += [(f"{at}.gem_levels[{name}]", str(name)) for name in getattr(step, "gem_levels", None) or {}]
            # One-word names ("Daze", "Malady") are ordinary words in prose.
            text = " ".join([*step.uncut_picks, *step.socket_changes]).lower()
            places += [(f"{at}.uncut_picks", n) for n in self.data.retired_gems if " " in n and re.search(rf"(?<!\w){re.escape(n)}(?!\w)", text)]
        seen: set[str] = set()
        for where, raw in places:
            key = _PAREN_RE.sub("", raw).strip().lower()
            if key in self.data.retired_gems and key not in seen:
                seen.add(key)
                self.add("error", "gem_retired", where, f"{self.data.retired_gems[key]} cannot be obtained in the current patch. PoB2 still lists it. Use a gem that search_gems or optimize_supports returns.")

    def check_passive_names(self, spec: BuildGuideSpec, allocated: set[int]) -> None:
        """Some passives have another name and other stats for each class, so the default name cannot be found in game."""
        keys = [k.strip().lower() for k in (spec.ascendancy, spec.base_class) if k]
        if not keys:
            return
        own: dict[int, tuple[str, str]] = {}
        for nid, (_, versions) in self.data.class_nodes.items():
            key = next((k for k in keys if k in versions), "")
            own[nid] = versions[key]
        available = {name for nid, name in self.data.passive_names.items() if nid not in own} | {name for name, _ in own.values()}
        available |= {g.name for g in self.data.gems_by_name.values()}
        wrong: dict[str, int] = {}
        for nid in own:
            for name in {self.data.class_nodes[nid][0], *(n for n, _ in self.data.class_nodes[nid][1].values())} - available:
                if name and (name not in wrong or nid in allocated):
                    wrong[name] = nid
        pattern = re.compile(r"(?<!\w)(?:" + "|".join(re.escape(n) for n in sorted(wrong, key=len, reverse=True)) + r")(?!\w)") if wrong else None
        if pattern is None:
            return
        dump = spec.model_dump(exclude={"stages": {"__all__": {"pob_code", "live_stats", "gear_priorities", "trade_searches"}}}, exclude_none=True)

        def walk(value: Any, at: str) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    walk(item, f"{at}.{key}" if at else str(key))
            elif isinstance(value, (list, tuple)):
                for i, item in enumerate(value):
                    walk(item, f"{at}[{i}]")
            elif isinstance(value, str):
                for name in dict.fromkeys(pattern.findall(value)):
                    # One-word names are ordinary words outside the passive lists.
                    if " " not in name and "passive" not in at:
                        continue
                    nid = wrong[name]
                    mine, stats = own[nid]
                    self.add(
                        "error" if nid in allocated else "warning", "passive_wrong_class_name", at,
                        f"'{name}' is another class's version of this passive. For {spec.ascendancy or spec.base_class} it is called '{mine}' and gives: {stats}. "
                        "Use that name, and check that the advice still holds.",
                    )

        walk(dump, "")

    def check_skill_sources(self, snap: _Snapshot, at: str) -> None:
        """A skill that cannot be cut from a gem needs an item or passive that grants it."""
        granted = {g.gems[0].name.lower(): g.source for g in snap.groups if g.source and g.gems}
        for group in snap.groups:
            if group.source or not group.enabled:
                continue
            for use in group.gems:
                gem = self.data.gems_by_effect.get(use.effect_id) or self.data.gems_by_name.get(use.name.lower())
                if not gem or not use.enabled or gem.support or gem.tier > 0 or gem.basic or bound_gem(gem.name) in _UNCUT_EXCEPTIONS:
                    continue
                path = f"{at}.skills[{gem.name}]"
                if source := granted.get(gem.name.lower()):
                    self.add(
                        "error", "duplicate_granted_skill", path,
                        f"'{gem.name}' is granted by {source}, but the build also has a second copy as an ordinary gem, which "
                        "cannot exist in game. Remove the extra group and put its supports on the granted skill's group.",
                    )
                else:
                    # An equipped item or allocated passive can name a skill that PoB2 does not turn into a group.
                    texts = [item.text.lower() for item in snap.items]
                    texts += [self.data.grant_nodes.get(n, "") for n in snap.nodes or []]
                    named = any(gem.name.lower() in text for text in texts)
                    self.add(
                        "warning" if named else "error", "skill_without_source", path,
                        f"'{gem.name}' cannot be cut from an uncut gem, and "
                        + ("PoB2 does not show what grants it. Say where it comes from." if named else "nothing in this build grants it. Equip its source or remove the skill."),
                    )

    def check_checkpoint_gem(self, use: _GemUse, group_enabled: bool, level: int, at: str) -> None:
        gem = self.data.gems_by_effect.get(use.effect_id) or self.data.gems_by_name.get(use.name.lower())
        label = use.name or use.effect_id
        if not label:
            return
        path = f"{at}.skills[{label}]"
        need = gem.required_level(use.level) if gem else None
        if gem and gem.levels and not gem.support and not min(gem.levels) <= use.level <= max(gem.levels):
            self.add("error", "gem_level_invalid", path, f"{gem.name} has levels {min(gem.levels)} to {max(gem.levels)}, not {use.level}.")
            return
        if gem is None or need is None:
            if self.data.gems_by_name:
                self.add("warning", "gem_data_missing", path, f"No PoB2 level requirement was found for {label} level {use.level}.")
            return
        if need > level:
            certain = use.enabled and group_enabled and (gem.support or gem.tier > 0)
            best = gem.best_level_at(level)
            self.add(
                "error" if certain else "warning",
                "gem_level_requirement",
                path,
                f"{_gem_need(gem, use.level, need)}; the checkpoint is level {level}. "
                + (f"Use gem level {best} here." if best else "Use another skill until then."),
            )
        elif gem.support:
            self.check_support_tier(gem, level, path, f"at level {level}")
        elif use.level < gem.tier:
            self.add("warning", "gem_below_tier", path, f"{gem.name} is Tier {gem.tier}, so it cannot be cut at gem level {use.level}.")

    def check_item(self, item: _Item, level: int, at: str) -> None:
        path = f"{at}.items[{item.slot}]"
        base = self.data.base_in(item.base_text)
        unique = item.rarity.upper() in ("UNIQUE", "RELIC")
        if base is None and item.level_req is None:
            if self.data.bases:
                self.add("warning", "base_unknown", path, f"No base type was recognised for '{item.name}', so its level requirement was not checked.")
            return
        base_need = base[1] if base else 0
        # A unique's own LevelReq replaces the base's; without one the base is only a guess.
        need = item.level_req if unique and item.level_req is not None else max(base_need, item.level_req or 0)
        what = f"'{item.name}'" + (f" ({base[0]})" if base and base[0].lower() not in item.name.lower() else "")
        if need > level:
            severity = "warning" if unique and item.level_req is None else "error"
            self.add(severity, "item_level_requirement", path, f"{what} needs character level {need}; the checkpoint is level {level}.")
        elif base and not unique and item.level_req is None and base[2] > level:
            self.add("warning", "item_level_ambiguous", path, f"{base[0]} exists with level requirements from {base[1]} to {base[2]}; the checkpoint is level {level}.")

    def check_points(self, snap: _Snapshot, live_char: dict[str, Any], level: int, at: str) -> None:
        # The exported tree is what the player imports, so it decides. Authored stats only fill in when it has no tree.
        live_used, live_asc = _int(live_char.get("passive_points_used")), _int(live_char.get("ascendancy_points_used"))
        used, asc = live_used, live_asc
        if snap.nodes is not None and self.data.node_types:
            kinds = [self.data.node_types.get(n, ("Normal", "")) for n in set(snap.nodes)]
            used = sum(1 for ntype, ascendancy in kinds if ntype != "ClassStart" and not ascendancy)
            if live_used is not None and live_used != used:
                self.add("warning", "passive_points_mismatch", f"{at}.passives", f"live_stats says {live_used} passive points are spent, but the PoB2 code has {used}. Refresh the stage.")
        if asc is not None and asc > _MAX_ASCENDANCY_POINTS:
            self.add("warning", "ascendancy_point_budget", f"{at}.passives", f"{asc} ascendancy points are used; characters normally have {_MAX_ASCENDANCY_POINTS}.")
        if used is None or not self.data.quest_points:
            return
        # A weapon-set point is spent in every set at once, so only the fullest set costs points.
        sizes = [len(s) for s in snap.weapon_nodes] or [0]
        used -= sum(sizes) - max(sizes)
        extra = sum(self.data.extra_point_nodes.get(n, 0) for n in snap.nodes or [])
        extra += sum(int(n) for item in snap.items for n in _EXTRA_POINTS_RE.findall(item.text))
        most = level - 1 + self.quest_points() + extra
        likely = level - 1 + self.quest_points(level) + extra
        if used > most:
            self.add("error", "passive_point_budget", f"{at}.passives", f"{used} passive points are spent, but a level {level} character can have at most {most} even with every campaign quest done.")
        elif used > likely:
            self.add("warning", "passive_point_budget", f"{at}.passives", f"{used} passive points are spent; a level {level} character normally has about {likely} from levels and the quests reachable by then.")
        elif used < level - 1:
            self.add("warning", "passive_points_unspent", f"{at}.passives", f"Only {used} passive points are spent, but level {level} gives {level - 1} before quest rewards. Give a default order for the other {level - 1 - used}.")

    # -- weapon sets -------------------------------------------------------------------------------
    def check_weapon_sets(self, stage: ProgressionStageSpec, snap: _Snapshot, path: str) -> None:
        if not snap.groups and not stage.pob_code:
            return  # a compact POE2VIEW1 link carries no skills to compare with
        for i, skill in enumerate(stage.skills):
            if skill.gems:
                self.check_weapon_set(skill, snap, f"{path}.skills[{i}]")

    def check_weapon_set(self, skill: SkillGroupSpec, snap: _Snapshot, path: str) -> None:
        active, *supports = (bound_gem(_PAREN_RE.sub("", g).strip()).lower() for g in skill.gems)
        matches: list[tuple[int, _Group]] = []
        for group in snap.groups:
            names = [bound_gem(g.name.strip()).lower() for g in group.gems]
            if active in names:
                matches.append((len(set(supports) & set(names)), group))
        if not matches:
            self.add("warning", "skill_not_exported", f"{path}.gems", f"{skill.gems[0]} is listed here but is not in the PoB2 export. Check the name or add the skill.")
            return
        # With duplicate groups, compare the enabled one(s) that share the most supports.
        live = [m for m in matches if m[1].enabled]
        if not live:
            self.add("warning", "skill_disabled", f"{path}.gems", f"{skill.gems[0]} is disabled in the PoB2 export.")
        pool = live or matches
        best = max(score for score, _ in pool)
        groups = [g for score, g in pool if score == best]

        text = (skill.weapon_set or "").strip()
        if not text:
            return
        # "Set 1 (Lv 2)" names one set, so read asides only when nothing else names a set.
        digits = re.findall(r"(?<!\d)[123](?!\d)", _PAREN_RE.sub(" ", text)) or re.findall(r"(?<!\d)[123](?!\d)", text)
        declared = frozenset(int(n) for n in digits)
        if not declared and re.search(r"\b(?:both|all|any|either)\b", text, re.I):
            declared = frozenset({1, 2})
        if not declared:
            self.add("warning", "weapon_set_unparsed", f"{path}.weapon_set", f"'{text}' is not a weapon set. Use 'Set 1', 'Set 2' or 'Both'.")
            return
        # PoB2 can carry a third set; it matters only to a guide that mentions it.
        relevant = frozenset({1, 2}) | declared
        options = [(g.sets & relevant, g) for g in groups if g.sets is not None]
        if not options or any(sets == declared for sets, _ in options):
            return

        def show(sets: frozenset[int]) -> str:
            return " and ".join(f"Set {n}" for n in sorted(sets)) or "no set"

        covering = [(s, g) for s, g in options if declared <= s]
        if not covering:
            sets, group = max(options, key=lambda o: len(o[0] & declared))
            # PoB2 may not save the player's choice of set for a granted skill, so only those stay uncertain.
            granted = group.source.startswith(("Tree:", "Item:"))
            severity = "warning" if granted else "error"
            self.add(severity, "weapon_set_mismatch", f"{path}.weapon_set", f"The guide assigns {skill.gems[0]} to {show(declared)}, but the PoB2 export enables it in {show(sets)}{_source_note(group)}.")
            return
        if declared == {1} and not snap.uses_second_set:
            return  # Nothing is set up in Set 2, so the missing restriction changes nothing.
        sets, group = covering[0]
        granted = group.source.startswith(("Tree:", "Item:"))
        self.add(
            "warning" if granted else "error",
            "weapon_set_not_enforced",
            f"{path}.weapon_set",
            f"The guide restricts {skill.gems[0]} to {show(declared)}, but the PoB2 export enables it in {show(sets)}{_source_note(group)}. "
            + (
                f"PoB2 may not save a restriction on a granted skill: tell the player to assign it to {show(declared)} in game before using it."
                if granted
                else f"Its damage and buffs were measured with the wrong weapons. Set it with set_skill_setup(weapon_set={min(declared)})."
            ),
        )

    # -- leveling steps ----------------------------------------------------------------------------
    def check_steps(self, stage: ProgressionStageSpec, path: str) -> None:
        stage_levels = _parse_levels(stage.level_range)
        parsed = [_parse_levels(s.level) for s in stage.leveling_steps]
        previous: _Levels | None = None
        last_point: int | None = None
        for i, (step, levels) in enumerate(zip(stage.leveling_steps, parsed)):
            at = f"{path}.leveling_steps[{i}]"
            if levels is None:
                self.add("warning", "step_level_unparsed", f"{at}.level", f"'{step.level}' has no character level, so this step was not checked. Use a form like 'Lv 10-12'.")
                continue
            if levels.is_range and levels.end is not None and levels.end < levels.start:
                self.add("warning", "step_level_order", f"{at}.level", f"'{step.level}' ends before it starts.")
                levels = _Levels(levels.start, levels.start, True)
            end = levels.end
            if end is None:
                following = next((p.start for p in parsed[i + 1 :] if p and p.start > levels.start), None)
                end = following - 1 if following else (stage_levels.end if stage_levels else None)
                if end is not None and end < levels.start:
                    end = None
            self.check_step_position(stage, stage_levels, previous, levels, i, at)
            last_point = self.check_step_points(step, levels, end, last_point, at)
            self.check_structured(step, levels.start, at)
            self.check_gem_text(step, levels.start, end, at)
            self.check_gear_text(step, levels.start, at)
            previous = levels
        if _is_leveling(stage) and previous and previous.is_range and stage_levels and stage_levels.is_range:
            if previous.end is not None and stage_levels.end is not None and previous.end < stage_levels.end:
                self.add("warning", "level_gap", f"{path}.leveling_steps", f"The steps stop at level {previous.end}, but the stage runs to level {stage_levels.end}.")

    def check_step_position(self, stage: ProgressionStageSpec, stage_levels: _Levels | None, previous: _Levels | None, levels: _Levels, index: int, at: str) -> None:
        if not _is_leveling(stage):
            return
        if previous and levels.start < previous.start:
            self.add("warning", "step_level_order", f"{at}.level", f"This step starts at level {levels.start}, before the previous step (level {previous.start}).")
        # A single-level step ("6") runs until the next one, so only explicit ranges can leave a hole.
        elif previous and previous.is_range and previous.end is not None and levels.start > previous.end + 1:
            self.add("warning", "level_gap", f"{at}.level", f"No step covers levels {_span(previous.end + 1, levels.start - 1)}. Add a route for them.")
        if stage_levels:
            if levels.start < stage_levels.start or (stage_levels.end is not None and levels.start > stage_levels.end):
                self.add("warning", "step_outside_stage", f"{at}.level", f"This step starts at level {levels.start}, outside the stage range '{stage.level_range}'.")
            elif index == 0 and levels.is_range and levels.start > stage_levels.start:
                self.add("warning", "level_gap", f"{at}.level", f"The stage starts at level {stage_levels.start}, but the first step starts at {levels.start}.")

    def check_step_points(self, step: LevelingStep, levels: _Levels, end: int | None, last: int | None, at: str) -> int | None:
        m = _POINTS_RE.match(step.passive_tip or "")
        if not m:
            return last
        first, final = int(m.group(1)), int(m.group(2) or m.group(1))
        path = f"{at}.passive_tip"
        if last is not None and first > last + 1:
            self.add("warning", "passive_order_gap", path, f"Passive points {_span(last + 1, first - 1)} are not assigned to any step.")
        by = end if end is not None else levels.start
        if self.data.quest_points and final > by - 1 + self.quest_points(by):
            self.add(
                "warning",
                "passive_point_budget",
                path,
                f"This step spends {final} passive points by level {by}, but levels give {by - 1}"
                + (f" and reachable quests about {self.quest_points(by)}" if self.quest_points(by) else " and no passive quest is reachable yet")
                + ". Move the extra points later or name the quest that grants them.",
            )
        return max(final, last or 0)

    def check_structured(self, step: LevelingStep, start: int, at: str) -> None:
        """`gem_levels` and `gear_bases` state what is usable when the step starts."""
        for name, gem_level in (getattr(step, "gem_levels", None) or {}).items():
            path = f"{at}.gem_levels[{name}]"
            gem = self.data.gems_by_name.get(_PAREN_RE.sub("", str(name)).strip().lower())
            if gem is None:
                if self.data.gems_by_name:
                    self.add("warning", "gem_unknown", path, f"'{name}' is not a known gem name, so it was not checked.")
                continue
            if gem.support:
                self.check_support_tier(gem, start, path, f"at level {start}")
            need = gem.required_level(1 if gem.support else gem_level)
            if gem_level < 1 or need is None:
                self.add("error", "gem_level_invalid", path, f"{gem_level} is not a valid level for {gem.name}.")
            elif need > start:
                best = gem.best_level_at(start)
                self.add(
                    "error" if gem.support or gem.tier > 0 else "warning",
                    "gem_level_requirement",
                    path,
                    f"{_gem_need(gem, gem_level, need)}, but this step starts at {start}. "
                    + (f"Start with gem level {best} and upgrade at {need}." if best else f"It first becomes usable at {gem.required_level(1)}."),
                )
            elif not gem.support and gem_level < gem.tier:
                self.add("warning", "gem_below_tier", path, f"{gem.name} is Tier {gem.tier}, so it cannot be cut at gem level {gem_level}.")
        for i, name in enumerate(getattr(step, "gear_bases", None) or []):
            path = f"{at}.gear_bases[{i}]"
            base = self.data.base_in(str(name))
            held = self.data.weapon_classes.get(base[0].lower()) if base else None
            if self.requested_weapon and held and not item_classes.fits_request(self.requested_weapon, held, self.requested_words):
                self.add("error", "wrong_player_weapon", path,
                         f"{base[0]} is a {held}. " + ("The player asked for bare hands." if self.requested_weapon == "None" else f"Use a {self.requested_weapon} from the start of this step."))
            if base is None:
                if self.data.bases:
                    self.add("warning", "base_unknown", path, f"'{name}' is not a known base type, so it was not checked.")
            elif base[1] > start:
                self.add("error", "base_level_requirement", path, f"{base[0]} needs character level {base[1]}, but this step starts at {start}.")
            elif base[2] > start:
                self.add("warning", "item_level_ambiguous", path, f"{base[0]} exists with level requirements from {base[1]} to {base[2]}; this step starts at {start}.")

    def check_gem_text(self, step: LevelingStep, start: int, end: int | None, at: str) -> None:
        if self.data.gem_re is None:
            return
        seen: set[tuple[str, int]] = set()
        for field_name in ("uncut_picks", "socket_changes"):
            for i, raw in enumerate(getattr(step, field_name)):
                for clause in re.split(r";|\n|(?<=[a-z\d)])\.\s+(?=[A-Z])", raw):
                    self.check_gem_clause(clause, start, end, f"{at}.{field_name}[{i}]", seen)

    def is_gem_list(self, between: str) -> bool:
        """True unless another gem in `between` starts a new instruction instead of continuing a list."""
        others = list(self.data.gem_re.finditer(between))
        if not others:
            return True
        return not re.search(r"[A-Za-z]", re.sub(r"\b(?:and|both|then)\b", " ", self.data.gem_re.sub(" ", between), flags=re.I))

    def check_gem_clause(self, clause: str, start: int, end: int | None, path: str, seen: set[tuple[str, int]]) -> None:
        # Asides may name gems for other reasons ("save for Thunderstorm"); keep only "(Lv 12)" notes.
        text = _PAREN_RE.sub(lambda m: m.group() if re.match(rf"\s*(?:gem\s+)?{_LV}\s*\d", m.group(1), re.I) else " ", clause)
        lead, tier_lead = _LEAD_LEVEL_RE.search(text), _LEAD_TIER_RE.search(text)
        stated = [int(n) for n in _CHAR_LEVEL_RE.findall(clause)]
        for m in self.data.gem_re.finditer(text):
            gem = self.data.gems_by_name[m.group().lower()]
            if gem.support:
                self.check_support_tier(gem, end if end is not None else start, path, f"by level {end if end is not None else start}")
                if tier_lead and tier_lead.end() <= m.start() and gem.tier > int(tier_lead.group(1)):
                    self.add("warning", "support_tier_mismatch", path, f"{gem.name} is Tier {gem.tier}, but the text cuts it from a Tier {tier_lead.group(1)} Uncut Support Gem.")
                continue
            direct = _DIRECT_LEVEL_RE.match(text, m.end())
            upgrade = _TO_LEVEL_RE.search(text, m.end()) if _UPGRADE_RE.search(text) else None
            if upgrade and not self.is_gem_list(text[m.end() : upgrade.start()]):
                upgrade = None  # "Thunderstorm, upgrade Entangle to Lv 12" levels Entangle only.
            source = direct or upgrade or (lead if lead and lead.end() <= m.start() else None)
            if source is None and _HEDGE_RE.search(clause):
                continue  # "Save Execute I for Shadow Extraction" is advice about later, not a pick.
            gem_level = int(source.group(1)) if source else gem.tier
            need = gem.required_level(gem_level)
            if gem_level > _MAX_CUT_GEM_LEVEL or need is None or need <= start:
                continue
            if any(n >= need for n in stated) or (gem.name, need) in seen:
                continue  # The text already tells the player to wait, or this was reported.
            seen.add((gem.name, need))
            shown = max(gem_level, gem.tier)
            best = gem.best_level_at(start)
            fix = f"Use gem level {best} at {start} and upgrade at {need}." if best else f"Say that it starts at level {need}."
            if end is not None and need > end:
                certain = source is not None and not _HEDGE_RE.search(clause)
                self.add("error" if certain else "warning", "gem_level_requirement", path, f"{gem.name} level {shown} needs character level {need}, after this step ends at {end}. {fix}")
            else:
                self.add("warning", "gem_level_requirement", path, f"{gem.name} level {shown} needs character level {need}, but this step starts at {start}. {fix}")

    def check_gear_text(self, step: LevelingStep, start: int, at: str) -> None:
        tip = step.gear_or_vendor_tip or ""
        if self.data.base_re is None:
            return
        for m in self.data.base_re.finditer(tip):
            name, need, _ = self.data.bases[m.group().lower()]
            if need <= start:
                continue
            # "Druidic Staff (Lv 11)" or "from level 9" already tells the player when to equip it.
            nearby = re.split(r"[.;](?:\s|$)", tip[m.end() :], maxsplit=1)[0]
            if any(int(n) >= need for n in re.findall(rf"{_LV}\s*(\d+)", nearby, re.I)):
                continue
            self.add("warning", "base_level_requirement", f"{at}.gear_or_vendor_tip", f"{name} needs character level {need}, but this step starts at {start}. State the level next to it.")


def _source_note(group: _Group) -> str:
    return f" (granted by {group.source})" if group.source else ""


def _span(first: int, last: int) -> str:
    return str(first) if first == last else f"{first}-{last}"


def validate_progression(
    spec: BuildGuideSpec,
    *,
    db_path: Path | None = None,
    pob_src_dir: Path | None = None,
) -> list[Finding]:
    """Return progression findings for `spec` (read-only); an empty list means nothing was found.

    Each finding has `severity` ("error" or "warning"), `code`, `path` (e.g. `stages[1].pob_code.skills[Entangle]`)
    and a player-facing `message`. Call it after stages have been hydrated with `pob_code`/`live_stats`.
    """
    data = _game_data(Path(db_path or DB_PATH), Path(pob_src_dir or POB2_SRC_DIR))
    check = _Validator(data)
    if getattr(spec, "requested_weapon", ""):
        check.requested_words = spec.requested_weapon
        try:
            if draft_preferences.asks_for_shield(spec.requested_weapon):
                check.requested_weapon = draft_preferences.shield_main_hand(spec.requested_weapon) or ""
            else:
                check.requested_weapon = draft_preferences.resolve_weapon(spec.requested_weapon, db.weapon_class)
        except ValueError as exc:
            check.add("error", "unknown_requested_weapon", "requested_weapon", str(exc))
    missing = [
        label
        for label, present in (
            ("gem levels (PoB2 Data/Gems.lua and Data/Skills)", any(g.levels for g in data.gems_by_name.values())),
            ("item bases (data/poe2.db)", data.bases),
            ("passive nodes (data/poe2.db)", data.node_types),
        )
        if not present
    ]
    if missing and spec.stages:
        check.add("warning", "validation_data_missing", "stages", f"These checks were skipped because their data is missing: {', '.join(missing)}.")

    allocated: set[int] = set()
    previous: _Levels | None = None
    for i, stage in enumerate(spec.stages):
        path = f"stages[{i}]"
        levels = _parse_levels(stage.level_range)
        if levels and _is_leveling(stage) and previous and previous.is_range and previous.end is not None and levels.start > previous.end + 1:
            check.add("warning", "level_gap", f"{path}.level_range", f"No stage covers levels {_span(previous.end + 1, levels.start - 1)}.")
        previous = levels or previous
        snap = check.snapshot(stage, path)
        if snap is not None:
            allocated |= set(snap.nodes or [])
            check.check_checkpoint(stage, snap, path)
            check.check_weapon_sets(stage, snap, path)
        elif not stage.pob_code.strip():
            check.add("warning", "checkpoint_missing", path, "This stage has no PoB2 code or live stats, so its gems, gear, points and weapon sets were not checked.")
        check.check_retired_gems(stage, snap, path)
        check.check_steps(stage, path)
    check.check_passive_names(spec, allocated)
    return check.findings
