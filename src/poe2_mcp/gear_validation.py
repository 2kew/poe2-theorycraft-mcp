"""Static legality checks for the gear in a PoB2 export.

The checks use only the export text and the affix, base, essence, rune, corruption and
desecration tables vendored with Path of Building 2. Nothing is simulated and no network
request is made.

Findings are plain JSON dictionaries: ``severity``, ``code``, ``path``, ``message`` and
optional ``details``. ``error`` is reserved for modifiers that the tables rule out, both as
ordinary rolls and through every special source they describe. Everything that is merely
unproven (special crafting, corruption, unknown wording, simulation-only lines) is a
``warning``.

Nothing in the item text is taken as proof that the item exists: not a "Unique ID", not the
"Implicits: N" count, and not a state such as "Corrupted" for a value far beyond any source.
"""

from __future__ import annotations

import difflib
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any

from poe2_mcp.config import POB2_SRC_DIR
from poe2_mcp.pob_codec import decode_pob_code

Interval = tuple[float, float]
Values = tuple[Interval, ...]

_EPS = 1e-6
_SEARCH_BUDGET = 40_000
# Corruption, sanctification, catalysts and "effect of prefixes" scale a roll, but never this far.
_SCALING_CEILING = 2.0
_MAX_SOCKETS = 6
# Catalyst names and the modifier tags they scale, from catalystList and catalystTags in PoB's Item.lua.
_CATALYSTS = {
    "Flesh": ("Life", {"life"}),
    "Neural": ("Mana", {"mana"}),
    "Carapace": ("Defence", {"defences", "armour", "evasion", "energyshield"}),
    "Uul-Netol's": ("Physical", {"physical"}),
    "Xoph's": ("Fire", {"fire"}),
    "Tul's": ("Cold", {"cold"}),
    "Esh's": ("Lightning", {"lightning"}),
    "Chayula's": ("Chaos", {"chaos"}),
    "Reaver": ("Attack", {"attack"}),
    "Sibilant": ("Caster", {"caster"}),
    "Skittering": ("Speed", {"speed"}),
    "Adaptive": ("Attribute", {"attribute"}),
    "Necrotic": ("Minion", {"minion"}),
}
_CATALYST_TAGS = {name.lower(): tags for names in _CATALYSTS.items() for name, tags in (
    (names[0], names[1][1]), (names[1][0], names[1][1])
)}
_MAX_CATALYST_QUALITY = 50
_UNLIMITED = 99

# Line flags PoB writes as "{flag}" and the game writes as " (flag)".
_LINE_FLAGS = frozenset(
    "crafted custom disabled enchant fractured implicit desecrated mutated rune "
    "unscalable prefix suffix".split()
)
# Property rows that PoB keeps as modifier lines when an item was pasted in a mixed format.
_PROPERTY_ROWS = {"Item Class", "Item Level", "Quality", "Sockets", "Requires", "LevelReq", "Rune"}
_NON_EXPLICIT_FLAGS = {"enchant", "implicit", "rune"}
_SCALING_STATES = {"corrupted", "twice corrupted", "sanctified"}
_STATE_LINES = _SCALING_STATES | {
    "mirrored",
    "unidentified",
    "split",
    "fractured item",
    "desecrated prefix",
    "desecrated suffix",
}

# Which special sources a declared line flag vouches for.
_FLAG_SOURCES = {
    "desecrated": {"desecrated"},
    "crafted": {"essence", "genesis_tree", "alloy", "converted", "rune_influence", "emotion"},
}
# Sources whose modifiers sit on their own line instead of merging with explicit affixes.
_STANDALONE_SOURCES = {"corruption", "rune"}

# data.runeInfluences from PoB's Modules/Data.lua, keyed by base tag.
_RUNE_INFLUENCES = {
    "boots": ("chronomancy",),
    "gloves": ("marksman", "decay"),
    "helmet": ("berserking",),
    "weapon": ("destruction",),
    "wand": ("destruction",),
    "staff": ("destruction",),
    "sceptre": ("destruction",),
    "body_armour": ("soul",),
}
# The game grants these tags at runtime through the Genesis Tree. PoB's exporter adds them to
# every ring and belt base, so they must not count towards ordinary spawn weights here.
_GENESIS_TAGS = frozenset({"genesis_tree_caster", "genesis_tree_minion"})
# Data/Essence.lua uses the game's own class names.
_ESSENCE_CLASSES = {"Trap": "TrapTool", "Quarterstaff": "Warstaff", "Tower Shield": "TowerShield", "Crest Shield": "CrestShield"}
# Some crafts have no spawn weights, only an id that names the kind of base they go on.
_ID_BASE_HINTS = (
    (r"TwoHand|2H", {"twohand"}),
    (r"OneHand|1H", {"onehand", "focus"}),
    (r"Local(?!Ward|Rune)|Weapon", {"weapon", "wand", "staff", "sceptre"}),
    (r"Ring(?![a-z])", {"ring"}),
    (r"Gloves", {"gloves"}),
    (r"Boots", {"boots"}),
    (r"Soul(?!Core)", {"body_armour"}),
    (r"Jewel", {"jewel"}),
)

_NUMBER = r"\d+(?:\.\d+)?"
_VALUE_RE = re.compile(rf"(?:(?<![\w)])([+-]))?(?:\((-?{_NUMBER})-(-?{_NUMBER})\)|({_NUMBER}))")
_ROLL_HINT_RE = re.compile(rf"({_NUMBER})\(-?{_NUMBER}(?:--?{_NUMBER})?\)")
_TAG_RE = re.compile(r"\{(\w+):?([^}]*)\}")
_FLAG_SUFFIX_RE = re.compile(r" \((\w+)\)$")
_SPEC_RE = re.compile(r"^([A-Za-z ()]+): (.+)$")
_ANOINT_RE = re.compile(r"Allocates ([^\n]+)$", re.I)
_LIMIT_RE = re.compile(r"([+-]\d+) (prefix|suffix) modifiers? allowed", re.I)
_MAGNITUDE_RE = re.compile(r"modifier magnitudes|effect of (?:prefix|suffix)es", re.I)


# --------------------------------------------------------------------------- text parsing


def _parse_stat(text: str, roll: float = 0.5, *, keep_ranges: bool = False) -> tuple[str, Values]:
    """Split a modifier line into a number-free template and its values.

    "reduced" and "less" become negative "increased" and "more", so both spellings compare.
    ``keep_ranges`` keeps "(min-max)" as an interval instead of resolving it with ``roll``.
    """
    values: list[Interval] = []

    def take(match: re.Match[str]) -> str:
        sign, low, high, plain = match.groups()
        if plain is not None:
            lo = hi = float(plain)
        else:
            lo, hi = sorted((float(low), float(high)))
            if not keep_ranges:
                # PoB rounds the resolved roll, so allow one unit of display precision.
                unit = 1.0 if lo.is_integer() and hi.is_integer() else 0.1
                point = lo + (hi - lo) * roll
                lo, hi = max(lo, point - unit), min(hi, point + unit)
        inverted = bool(re.match(r"% (?:reduced|less)\b", text[match.end() :]))
        values.append((-hi, -lo) if (sign == "-") != inverted else (lo, hi))
        return "#"

    template = _VALUE_RE.sub(take, text)
    template = template.replace("#% reduced", "#% increased").replace("#% less", "#% more")
    # The game prints "Charm Slots" for more than one, and the tables print "(1-3) Charm Slot".
    template = " ".join(template.lower().split()).replace("charm slots", "charm slot")
    return template, tuple(values)


@dataclass
class _Line:
    text: str
    index: int
    template: str
    values: Values
    flags: set[str]


@dataclass
class _Item:
    rarity: str = ""
    name: str = ""
    base_name: str = ""
    base_id: str | None = None
    item_level: int | None = None
    imported: bool = False
    has_sockets: bool = False
    socket_count: int = 0
    rune_names: list[str] = field(default_factory=list)
    declared_runes: list[str] = field(default_factory=list)  # each 'Rune:' value as written, None included
    catalyst_tags: frozenset[str] = frozenset()
    catalyst_quality: int = 0
    uncertain: list[str] = field(default_factory=list)
    limit_delta: dict[str, int] = field(default_factory=lambda: {"prefix": 0, "suffix": 0})
    lines: list[_Line] = field(default_factory=list)
    implicits: list[_Line] = field(default_factory=list)  # implicit, enchant and rune lines


def _strip_line(raw: str) -> tuple[str, set[str], dict[str, str]]:
    """Remove PoB tags and game suffixes, returning (text, flags, other tags)."""
    flags: set[str] = set()
    tags: dict[str, str] = {}

    def take(match: re.Match[str]) -> str:
        key, value = match.groups()
        if key in _LINE_FLAGS:
            flags.add(key)
        else:
            tags[key] = value
        return ""

    text = _TAG_RE.sub(take, raw).strip()
    while (match := _FLAG_SUFFIX_RE.search(text)) and match.group(1).lower() in _LINE_FLAGS:
        flags.add(match.group(1).lower())
        text = text[: match.start()]
    text = re.sub(r" (?:-|—) Unscalable Value$", "", text)
    return _ROLL_HINT_RE.sub(r"\1", text), flags, tags


def _base_key(name: str, bases: dict[str, Any]) -> str | None:
    name = name.removeprefix("Superior ").strip()
    if name in bases:
        return name
    short = re.sub(r" \(.+\)$", "", name)
    return short if short in bases else None


@lru_cache(maxsize=4)
def _base_name_re(names: frozenset[str]) -> re.Pattern[str]:
    ordered = sorted(names, key=len, reverse=True)
    return re.compile(rf"(?<![\w'])(?:{'|'.join(map(re.escape, ordered))})(?![\w'])")


def _parse_item(raw_text: str, bases: dict[str, Any]) -> _Item:
    item = _Item()
    rows = [row.strip() for row in raw_text.splitlines() if row.strip()]
    start = next((i for i, row in enumerate(rows) if row.startswith("Rarity:")), None)
    if start is None:
        return item
    item.rarity = rows[start].partition(":")[2].strip().upper()
    rows = rows[start + 1 :]
    item.name = rows[0] if rows else ""
    # The title comes first and is free text, so a base name on the second line wins.
    for position in (1, 0):
        if position < len(rows) and (key := _base_key(_strip_line(rows[position])[0], bases)):
            item.base_name = key
            rows = rows[position + 1 :]
            break
    else:
        # A magic item has its base inside its name: "Compact Ultimate Life Flask of the Sylvan".
        found = (
            _base_name_re(frozenset(bases)).search(item.name) if item.rarity == "MAGIC" else None
        )
        if not found:
            item.base_name = rows[1] if len(rows) > 1 else ""
            return item
        item.base_name = found.group()
        rows = rows[1:]

    is_pob_text = any(re.fullmatch(r"Implicits: \d+", row) for row in rows)
    implicits_left: int | None = None
    # Which text an item with several patch versions or choices has: "Selected Variant: 2", "Selected Version: 4" (the last
    # one when none is named) and, for each group of choices, "Selected Variant Group: 1=13".
    versions = sum(row.startswith("Version: ") for row in rows)
    selected = {"version": str(versions)} if versions else {}
    groups: dict[str, str] = {}
    header_flags: set[str] = set()
    in_reminder = False
    for row in rows:
        if in_reminder or (row.startswith("(") and not is_pob_text):
            in_reminder = not row.endswith(")")
            continue
        if row == "--------":
            header_flags = set()
            continue
        if row.startswith("{ "):  # Advanced game copy: { Prefix Modifier "Name" - Life }
            words = {word.lower() for word in re.findall(r"[A-Za-z]+", row.split('"')[0])}
            header_flags = words & (_LINE_FLAGS - {"prefix", "suffix"})
            if "enhancement" in words:
                header_flags.add("enchant")
            continue

        text, flags, tags = _strip_line(row)
        flags |= header_flags
        if text.lower() in _STATE_LINES:
            if text.lower() in _SCALING_STATES:
                item.uncertain.append(text.lower())
            continue
        if "disabled" not in flags:
            if limit := _LIMIT_RE.search(text):
                item.limit_delta[limit.group(2).lower()] += int(limit.group(1))
            if _MAGNITUDE_RE.search(text):
                item.uncertain.append("modifier magnitude effect")

        spec = _SPEC_RE.match(text)
        key, value = spec.groups() if spec else ("", "")
        if text == "Rune:":
            key = "Rune"
        if key == "Item Level":
            digits = re.match(r"\d+", value)
            item.item_level = int(digits.group()) if digits else None
        elif key == "Base Type Id":
            item.base_id = value
        elif key == "Unique ID":
            item.imported = True
        elif key in ("Sockets", "Rune"):
            item.has_sockets = True
            count = len(value.split()) if key == "Sockets" else 0
            item.socket_count = max(item.socket_count, min(_MAX_SOCKETS, count))
            if key == "Rune":
                item.declared_runes.append(value.strip())
                if value.lower() != "none":
                    item.rune_names.append(value.lower())
        elif key in ("Selected Variant", "Selected Version"):
            selected[key.split()[1].lower()] = value
        elif key == "Selected Variant Group" and "=" in value:
            group, _, choice = value.partition("=")
            groups[group.strip()] = choice.strip()
        elif key == "CatalystQuality":
            digits = re.search(r"\d+", value)
            item.catalyst_quality = int(digits.group()) if digits else 0
        elif key == "Catalyst" or (key.startswith("Quality (") and key.endswith("Modifiers)")):
            item.uncertain.append("catalyst quality")
            kind = value if key == "Catalyst" else key[len("Quality (") : -len(" Modifiers)")]
            item.catalyst_tags = frozenset(_CATALYST_TAGS.get(kind.lower(), ()))
            if digits := re.search(r"(\d+)%", value):
                item.catalyst_quality = int(digits.group(1))

        is_implicit = bool(flags & _NON_EXPLICIT_FLAGS)
        if is_pob_text:
            # PoB lists properties, then "Implicits: N", N implicit lines, then explicits.
            if implicits_left is None:
                if key == "Implicits":
                    implicits_left = int(value)
                continue
            if implicits_left > 0:
                implicits_left -= 1
                is_implicit = True
            if key in _PROPERTY_ROWS:
                continue
        elif (spec and key != "Grants Skill") or text.startswith("Requires"):
            continue
        if "disabled" in flags:
            continue
        ids = {name: re.findall(r"\d+", tags[name]) for name in ("version", "variant", "group") if name in tags}
        if "version" in selected and "version" in ids and selected["version"] not in ids["version"]:
            continue
        if "group" in ids:
            if groups and not any(groups.get(group) in ids.get("variant", ()) for group in ids["group"]):
                continue
        elif "variant" in selected and "variant" in ids and selected["variant"] not in ids["variant"]:
            continue
        if "corruptedRange" in tags:
            item.uncertain.append("corrupted roll")
        try:
            roll = float(tags.get("range", "0.5"))
        except ValueError:
            roll = 0.5
        template, values = _parse_stat(text, roll)
        target = item.implicits if is_implicit else item.lines
        target.append(_Line(text, len(target), template, values, flags))
    return item


# --------------------------------------------------------------------------- vendored data


@dataclass(frozen=True)
class _Mod:
    id: str
    side: str  # "prefix", "suffix", or something else when the table has no affix side
    group: str
    level: int
    stats: tuple[tuple[str, Values], ...]
    templates: frozenset[str]
    weights: tuple[tuple[str, float], ...]
    text: str
    source: str = "ordinary"
    tags: frozenset[str] = frozenset()

    def values_for(self, template: str) -> Values:
        return next(values for key, values in self.stats if key == template)

    def weight(self, tags: Iterable[str]) -> float:
        """The first matching weight key wins, as in PoB's Item:GetModSpawnWeight."""
        return next((weight for key, weight in self.weights if key in tags), 0)


@dataclass(frozen=True)
class _Data:
    bases: dict[str, list[dict[str, Any]]]
    tables: dict[str, dict[str, _Mod]]
    by_template: dict[str, dict[str, list[_Mod]]]
    essences: dict[str, set[str]]
    emotions: list[dict[str, Any]]
    runes: dict[str, list[_Mod]]  # keyed by augment slot
    rune_table_names: frozenset[str] = frozenset()  # ModRunes keys: PoB2 matches 'Rune:' names to these exactly


def _id_fits_base(mod_id: str, tags: frozenset[str]) -> bool:
    return all(tags & wanted for hint, wanted in _ID_BASE_HINTS if re.search(hint, mod_id))


def _rune_slots(base: dict[str, Any]) -> set[str]:
    """Socketed-augment slot names for a base, as in PoB's Item:GetSocketedAugmentTypes."""
    kind = str(base.get("type") or "").lower()
    slots = {kind}
    if base.get("weapon"):
        slots.add("weapon")
    elif base.get("armour"):
        slots.add("armour")
    elif kind in ("wand", "staff", "sceptre"):
        slots.add("caster")
    return slots


def _sequence(table: dict[Any, Any] | None) -> list[Any]:
    table = table or {}
    return [table[key] for key in sorted(key for key in table if isinstance(key, int))]


def _make_mod(mod_id: str, raw: dict[Any, Any], prefix: str = "") -> _Mod:
    lines = [line for line in _sequence(raw) if isinstance(line, str)]
    if prefix and lines:
        lines[0] = prefix + lines[0]
    stats = tuple(_parse_stat(line, keep_ranges=True) for line in lines)
    return _Mod(
        id=mod_id,
        side=str(raw.get("type") or "").lower(),
        group=str(raw.get("group") or mod_id),
        level=int(raw.get("level") or 0),
        stats=stats,
        templates=frozenset(template for template, _ in stats),
        weights=tuple(zip(_sequence(raw.get("weightKey")), _sequence(raw.get("weightVal")))),
        text=" / ".join(lines),
        tags=frozenset(map(str, _sequence(raw.get("modTags")))),
    )


@lru_cache(maxsize=1)
def _load_data() -> _Data:
    """Load the vendored Lua tables once. They are plain data files that return tables."""
    import lupa

    lua = lupa.LuaRuntime(unpack_returned_tuples=True)
    folder = POB2_SRC_DIR / "Data"

    def convert(value: Any) -> Any:
        if lupa.lua_type(value) == "table":
            return {key: convert(entry) for key, entry in value.items()}
        return value

    def load(name: str) -> dict[Any, Any]:
        return convert(lua.execute((folder / f"{name}.lua").read_text(encoding="utf-8")))

    bases: dict[str, list[dict[str, Any]]] = {}
    for path in sorted((folder / "Bases").glob("*.lua")):
        target = lua.table()
        lua.execute(path.read_text(encoding="utf-8"))(target)
        for base_id, raw in convert(target).items():
            raw["id"] = base_id
            raw["tags"] = frozenset(key for key, on in (raw.get("tags") or {}).items() if on)
            bases.setdefault(raw["name"], []).append(raw)
    if not bases:
        raise FileNotFoundError(f"No item bases in {folder / 'Bases'}")
    for old, new in load("RenamedBases_1_0").items():
        if new in bases:
            bases[old] = bases[new]

    tables: dict[str, dict[str, _Mod]] = {}
    by_template: dict[str, dict[str, list[_Mod]]] = {}
    for key, name in (
        ("Item", "ModItem"),
        ("Jewel", "ModJewel"),
        ("Desecrated", "ModVeiled"),
        ("Corruption", "ModCorrupted"),
        ("Exclusive", "ModItemExclusive"),
        ("Flask", "ModFlask"),
        ("Charm", "ModCharm"),
    ):
        tables[key] = {}
        by_template[key] = {}
        for mod_id, raw in load(name).items():
            prefix = ""
            if key in ("Jewel", "Desecrated") and re.search(
                r"JewelRadius|AbyssModRadiusJewel", mod_id
            ):
                # PoB applies the same rewrite to Time-Lost jewel affixes in Modules/Data.lua.
                size = {1: "Small", 2: "Notable"}.get(raw.get("nodeType"))
                prefix = f"{size} Passive Skills in Radius also grant " if size else ""
            mod = tables[key][mod_id] = _make_mod(mod_id, raw, prefix)
            for template in mod.templates:
                by_template[key].setdefault(template, []).append(mod)

    essences: dict[str, set[str]] = {}
    for essence in load("Essence").values():
        for item_class, mod_id in (essence.get("mods") or {}).items():
            essences.setdefault(item_class, set()).add(mod_id)

    runes: dict[str, list[_Mod]] = {}
    rune_table = load("ModRunes")
    for rune, slots in rune_table.items():
        for slot, raw in slots.items():
            if isinstance(raw, dict):
                runes.setdefault(slot, []).append(_make_mod(f"{rune} ({slot})", raw))
                if bonded := _sequence(raw.get("bonded")):
                    lines = {i: f"Bonded: {line}" for i, line in enumerate(bonded, 1)}
                    runes[slot].append(_make_mod(f"{rune} ({slot}, Bonded)", lines))

    return _Data(
        bases=bases,
        tables=tables,
        by_template=by_template,
        essences=essences,
        emotions=list(load("LiquidEmotions").values()),
        runes=runes,
        rune_table_names=frozenset(str(name) for name in rune_table),
    )


def _affix_table(kind: str) -> str:
    return kind if kind in ("Jewel", "Flask", "Charm") else "Item"


@lru_cache(maxsize=256)
def _mods_for_base(base_name: str, base_index: int) -> tuple[list[_Mod], list[_Mod]]:
    """Return (ordinary, special-source) modifiers for one base."""
    data = _load_data()
    base = data.bases[base_name][base_index]
    tags: frozenset[str] = base["tags"] - _GENESIS_TAGS
    kind = str(base.get("type") or "")
    sub_type = str(base.get("subType") or "")
    table = data.tables[_affix_table(kind)]

    ordinary = [mod for mod in table.values() if mod.weight(tags) > 0]
    special = [
        replace(mod, source="rune")
        for slot in sorted(_rune_slots(base))
        for mod in data.runes.get(slot, [])
    ]
    for name, source in (("Desecrated", "desecrated"), ("Corruption", "corruption")):
        special += [
            replace(mod, source=source)
            for mod in data.tables[name].values()
            if mod.weight(tags) > 0
        ]
    special += [
        replace(mod, source="corruption")
        for mod in data.tables["Exclusive"].values()
        if mod.id.startswith("CorruptionUpgrade")
        and (mod.weight(tags) > 0 if mod.weights else _id_fits_base(mod.id, tags))
    ]

    if kind == "Jewel":
        for emotion in data.emotions:
            if bool(emotion.get("radiusJewel")) != sub_type.startswith("Radius"):
                continue
            for colour, mods in (emotion.get("mods") or {}).items():
                if colour in base["name"]:
                    special += [
                        replace(table[mod_id], source="emotion")
                        for mod_id in mods.values()
                        if mod_id in table
                    ]
        return ordinary, special

    if kind in ("Flask", "Charm"):
        return ordinary, []

    essence_ids = data.essences.get(_ESSENCE_CLASSES.get(kind, kind), set())
    special += [replace(table[i], source="essence") for i in sorted(essence_ids) if i in table]

    influences = {tag for key, names in _RUNE_INFLUENCES.items() if key in tags for tag in names}
    for mod in table.values():
        if mod.weight(tags) > 0:
            continue
        source = ""
        if any(mod.weight(tags | {tag}) > 0 for tag in influences):
            source = "rune_influence"
        elif mod.weight(base["tags"]) > 0 or (
            kind in ("Ring", "Amulet", "Belt")
            and re.match(rf"GenesisTree(?:{kind}|(?!Ring|Amulet|Belt))", mod.id)
        ):
            source = "genesis_tree"
        # PoB gives these crafts no spawn weight on any base, so the base stays unverified.
        elif mod.id.startswith(("Alloy", "Converted")) and _id_fits_base(mod.id, tags):
            source = "alloy" if mod.id.startswith("Alloy") else "converted"
        elif mod.id.startswith("HandWraps") and base["name"].endswith("Fists of Stone"):
            source = "hand_wraps"
        if source:
            special.append(replace(mod, source=source))
    return ordinary, special


# --------------------------------------------------------------------------- affix search


class _SearchBudgetExceeded(Exception):
    pass


def _add(left: Values, right: Values) -> Values:
    if not left:
        return right
    return tuple((a + c, b + d) for (a, b), (c, d) in zip(left, right))


def _covers(total: Values, wanted: Values) -> bool:
    return len(total) == len(wanted) and all(
        lo <= want_hi + _EPS and want_lo <= hi + _EPS
        for (lo, hi), (want_lo, want_hi) in zip(total, wanted)
    )


def _explain(
    wanted: dict[str, Values],
    free: set[str],
    mods: Iterable[_Mod],
    limits: tuple[int, int],
) -> tuple[_Mod, ...] | None:
    """Find affixes whose summed ranges reproduce ``wanted``, or None.

    The game merges equal stats from several affixes (a pure and a hybrid life prefix, for
    example), so a line is explained by a set of affixes rather than by a single tier.
    ``free`` holds templates that are on the item but not being checked.
    """
    allowed = set(wanted) | free
    pool = [mod for mod in mods if mod.templates <= allowed]
    options = {t: [mod for mod in pool if t in mod.templates] for t in wanted}
    if not all(options.values()):
        return None
    order = sorted(wanted, key=lambda t: len(options[t]))
    # Sums only grow when every contribution is positive, which allows early pruning.
    growing = {t for t in wanted if all(v[0] >= 0 for m in options[t] for v in m.values_for(t))}
    failed: set[Any] = set()

    def overshoots(sums: dict[str, Values]) -> bool:
        return any(
            total[0] > want[1] + _EPS
            for t, totals in sums.items()
            if t in growing
            for total, want in zip(totals, wanted[t])
        )

    def search(
        position: int, first: int, sums: dict[str, Values], chosen: tuple[_Mod, ...]
    ) -> tuple[_Mod, ...] | None:
        if position == len(order):
            return chosen
        groups = frozenset(mod.group for mod in chosen)
        prefixes = sum(mod.side == "prefix" for mod in chosen)
        suffixes = sum(mod.side == "suffix" for mod in chosen)
        key = (position, first, tuple(sorted(sums.items())), groups, prefixes, suffixes)
        if key in failed:
            return None
        if len(failed) > _SEARCH_BUDGET:
            raise _SearchBudgetExceeded
        template = order[position]
        # Membership matters: a line without numbers still needs an affix behind it.
        if template in sums and _covers(sums[template], wanted[template]):
            if (result := search(position + 1, 0, sums, chosen)) is not None:
                return result
        closed = frozenset(order[:position])
        for index in range(first, len(options[template])):
            mod = options[template][index]
            if (
                mod.group in groups
                or mod.templates & closed
                or (mod.side == "prefix" and prefixes >= limits[0])
                or (mod.side == "suffix" and suffixes >= limits[1])
            ):
                continue
            merged = dict(sums)
            for stat, values in mod.stats:
                if stat in wanted:
                    merged[stat] = _add(merged.get(stat, ()), values)
            if overshoots(merged):
                continue
            if (result := search(position, index + 1, merged, (*chosen, mod))) is not None:
                return result
        failed.add(key)
        return None

    return search(0, 0, {}, ())


def _maximum(template: str, mods: Iterable[_Mod], limits: tuple[int, int]) -> list[float]:
    """Upper bound per value for one stat: the best affix from each group, within limits."""
    best: list[dict[tuple[str, str], float]] = []
    for mod in mods:
        if template not in mod.templates:
            continue
        for slot, (_, high) in enumerate(mod.values_for(template)):
            if slot == len(best):
                best.append({})
            key = (mod.side, mod.group)
            best[slot][key] = max(high, best[slot].get(key, high))
    result = []
    for tops in best:
        total = 0.0
        for side, limit in zip(("prefix", "suffix"), limits):
            ranked = sorted((top for key, top in tops.items() if key[0] == side), reverse=True)
            total += sum(top for top in ranked[:limit] if top > 0)
        result.append(total or max(tops.values()))
    return result


# --------------------------------------------------------------------------- findings


def _finding(
    severity: str, code: str, path: str, message: str, details: dict[str, Any] | None = None
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "severity": severity,
        "code": code,
        "path": path,
        "message": message,
    }
    if details:
        result["details"] = details
    return result


def _describe(mods: Iterable[_Mod]) -> list[dict[str, Any]]:
    unique = {(mod.source, mod.id): mod for mod in mods}
    return [
        {"source": mod.source, "id": mod.id, "text": mod.text, "level": mod.level}
        for mod in list(unique.values())[:8]
    ]


def _numbers(values: Iterable[float]) -> list[float | int]:
    return [int(value) if float(value).is_integer() else round(value, 3) for value in values]


@lru_cache(maxsize=1)
def _load_anointable() -> frozenset[str]:
    from . import db

    with closing(db.connect_db()) as conn:
        rows = conn.execute("SELECT name FROM passives WHERE anoint_recipe_json != '[]'").fetchall()
    return frozenset(str(row[0]).lower() for row in rows)


def _anointable() -> frozenset[str]:
    """Names of the passives that an amulet can be anointed with (empty when the database is unavailable)."""
    try:
        return _load_anointable()
    except Exception:
        return frozenset()


@dataclass(frozen=True)
class _Unique:
    name: str
    bases: frozenset[str]
    stats: tuple[tuple[str, Values], ...]

    def values_for(self, template: str) -> list[Values]:
        return [values for key, values in self.stats if key == template]


@lru_cache(maxsize=1)
def _load_uniques() -> dict[str, _Unique]:
    from . import db

    with closing(db.connect_db()) as conn:
        rows = conn.execute("SELECT name, base_type, raw_text FROM uniques").fetchall()
    found: dict[str, _Unique] = {}
    for name, base, raw in rows:
        # Every variant counts, because older drops keep their old rolls.
        head, _, body = re.sub(r"^Implicits: \d+$", "\0", str(raw), count=1, flags=re.M).partition("\0")
        body = body or head
        stats = [
            _parse_stat(_strip_line(line.strip())[0], keep_ranges=True)
            for line in body.splitlines()
            if line.strip()
        ]
        key = str(name).lower()
        earlier = found[key].stats if key in found else ()
        # Some uniques moved to another base, and older drops keep theirs.
        own = {str(base), *re.findall(r"^(?:\{(?:variant|version):[\d,]+\})+([^{\d\n]+)$", head, flags=re.M)}
        own |= found[key].bases if key in found else set()
        found[key] = _Unique(str(name), frozenset(own), (*earlier, *stats))
    return found


def _uniques() -> dict[str, _Unique]:
    """Known uniques by lower-case name (empty when the database is unavailable)."""
    try:
        return _load_uniques()
    except Exception:
        return {}


@lru_cache(maxsize=1)
def _known_values() -> dict[str, list[Values]]:
    """Every value range any item in the tables can have, by template."""
    data = _load_data()
    known: dict[str, list[Values]] = {}
    mods = [mod for table in data.tables.values() for mod in table.values()]
    mods += [mod for slot in data.runes.values() for mod in slot]
    stats = [stat for mod in mods for stat in mod.stats]
    stats += [stat for unique in _uniques().values() for stat in unique.stats]
    for group in data.bases.values():
        for base in group:
            stats += _base_implicits(base)
    for template, values in stats:
        known.setdefault(template, []).append(values)
    return known


def _base_implicits(base: dict[str, Any]) -> list[tuple[str, Values]]:
    rows = str(base.get("implicit") or "").splitlines()
    return [_parse_stat(row, keep_ranges=True) for row in rows]


def _highest(options: Iterable[Values]) -> list[float]:
    """The largest size of each value, ignoring its sign."""
    top: list[float] = []
    for values in options:
        for slot, (low, high) in enumerate(values):
            if slot == len(top):
                top.append(0.0)
            top[slot] = max(top[slot], abs(low), abs(high))
    return top


def _exceeds(value: Values, limits: list[float], factor: float = 1.0) -> bool:
    return any(
        min(abs(low), abs(high)) > limit * factor + _EPS
        for (low, high), limit in zip(value, limits)
    )


def _is_absurd(template: str, value: Values, copies: int = 1) -> bool:
    """True when a value is far beyond what any item in the game tables has."""
    limits = _highest(_known_values().get(template, []))
    return bool(limits) and _exceeds(value, limits, _SCALING_CEILING * copies)


class _Checker:
    """Checks one parsed rare or magic item against one base."""

    def __init__(self, item: _Item, base_index: int) -> None:
        data = _load_data()
        base = data.bases[item.base_name][base_index]
        self.data = data
        self.item = item
        self.base_tags: frozenset[str] = base["tags"] - _GENESIS_TAGS
        self.is_amulet = base.get("type") == "Amulet"
        self.base = base
        self.table = data.by_template[_affix_table(str(base.get("type") or ""))]
        self.ordinary, self.special = _mods_for_base(item.base_name, base_index)
        self.uncertain = sorted(set(item.uncertain))
        self.findings: list[dict[str, Any]] = []
        half = {"MAGIC": 1, "RARE": 2 if base.get("type") == "Jewel" else 3}.get(item.rarity, 0)
        self.limits = (
            max(0, min(half * 2, half + item.limit_delta["prefix"])),
            max(0, min(half * 2, half + item.limit_delta["suffix"])),
        )
        self.stats: dict[str, list[_Line]] = {}
        self._collect_stats(str(base.get("implicit") or ""))
        self.wanted: dict[str, Values] = {}
        for template, lines in self.stats.items():
            total: Values = ()
            for line in lines:
                total = _add(total, line.values)
            self.wanted[template] = total
        present = set(self.wanted)
        level = item.item_level
        self.legal = [mod for mod in self.ordinary if mod.templates <= present]
        self.in_level = [mod for mod in self.legal if level is None or mod.level <= level]
        self.merging = [
            mod
            for mod in self.special
            if mod.source not in _STANDALONE_SOURCES and mod.templates <= present
        ]
        # Special modifiers whose source the item text already declares with a line flag.
        self.vouched = [
            mod
            for mod in self.merging
            if any(
                mod.source in _FLAG_SOURCES.get(flag, ())
                for template in mod.templates
                for line in self.stats[template]
                for flag in line.flags
            )
        ]

    def _collect_stats(self, implicit_text: str) -> None:
        implicits = [_parse_stat(row, keep_ranges=True) for row in implicit_text.splitlines()]
        rollable = {template for mod in self.ordinary for template in mod.templates}
        for line in self.item.lines:
            anoint = _ANOINT_RE.match(line.text) if self.is_amulet else None
            if anoint and anoint.group(1).strip().lower() in _anointable():
                continue
            if "custom" in line.flags:
                self.report(
                    "error" if _is_absurd(line.template, line.values) else "warning",
                    "simulation_only_modifier",
                    f"modifiers[{line.index}]",
                    f"'{line.text}' is marked as a custom modifier. Treat it as simulation-only.",
                    modifier=line.text,
                )
                continue
            is_implicit = line.template not in rollable and any(
                template == line.template and _covers(values, line.values)
                for template, values in implicits
            )
            if not is_implicit:
                self.stats.setdefault(line.template, []).append(line)

    def report(
        self, severity: str, code: str, path: str, message: str, **details: Any
    ) -> None:
        if severity == "error" and self.item.imported:
            details["has_unique_id"] = True
            message += " The Unique ID in the text does not prove that the item exists."
        context = {
            "item": self.item.name,
            "base": self.item.base_name,
            "item_level": self.item.item_level,
        }
        self.findings.append(_finding(severity, code, path, message, {**context, **details}))

    def explain(self, template: str, mods: Iterable[_Mod]) -> tuple[_Mod, ...] | None:
        """Explain one line while leaving the item's other lines unchecked."""
        wanted = {template: self.wanted[template]}
        return _explain(wanted, set(self.wanted) - {template}, mods, self.limits)

    def check_implicits(self, unique: _Unique | None = None, *, known_unique: bool = True) -> None:
        """Check implicit, enchant and rune lines against the sources that can add them."""
        implicits = _base_implicits(self.base)
        if unique:
            implicits += unique.stats
        # A rune and the base can both give one stat, and then each keeps its own line.
        totals: dict[tuple[str, bool], list[_Line]] = {}
        for line in self.item.implicits:
            totals.setdefault((line.template, "rune" in line.flags), []).append(line)
        for (template, from_rune), lines in totals.items():
            value: Values = ()
            for line in lines:
                value = _add(value, line.values)
            shown = " + ".join(line.text for line in lines)
            path = f"implicits[{lines[0].index}]"
            own = [values for key, values in implicits if key == template and not from_rune]
            if any(_covers(values, value) for values in own):
                continue
            anoint = _ANOINT_RE.match(lines[0].text)
            if anoint and self.is_amulet and anoint.group(1).strip().lower() in _anointable():
                continue
            corruptions = [
                mod
                for mod in self.special
                if mod.source == "corruption" and template in mod.templates and not from_rune
            ]
            corrupted = [mod for mod in corruptions if _covers(mod.values_for(template), value)]
            runes = [m for m in self.special if m.source == "rune" and template in m.templates]
            rune_top = _highest(mod.values_for(template) for mod in runes)
            sockets = max(1, self.item.socket_count)
            # The same runes add up on one line, and some effects raise what they give.
            boosted = any("socketed" in key for key in self.wanted)
            if runes and not _exceeds(value, rune_top, sockets * (_SCALING_CEILING if boosted else 1)):
                continue
            if corrupted:
                if "corrupted" not in " ".join(self.uncertain):
                    self.report(
                        "warning",
                        "needs_provenance",
                        path,
                        f"'{shown}' only appears on {self.item.base_name} through corruption. "
                        "Say that the item is corrupted.",
                        modifier=shown,
                        possible_sources=_describe(corrupted),
                    )
                continue
            options = [*own, *(mod.values_for(template) for mod in corruptions)]
            limits = _highest([*options, *([tuple((0.0, top * sockets) for top in rune_top)] if runes else [])])
            details: dict[str, Any] = {"modifier": shown}
            if self.uncertain:
                details["unverified_because"] = self.uncertain
            # An unknown unique can replace its base's implicit, and a patch can add new wording.
            doubtful = bool(self.uncertain) or not known_unique or any("mutated" in l.flags for l in lines)
            if limits:
                details["possible_ranges"] = [[_numbers(pair) for pair in values] for values in options]
                if runes:
                    details["rune_maximum"] = _numbers(top * sockets for top in rune_top)
                    details["sockets"] = sockets
                certain = not doubtful or _exceeds(value, limits, _SCALING_CEILING)
                self.report(
                    "error" if certain else "warning",
                    "implicit_out_of_range",
                    path,
                    f"'{shown}' is outside what an implicit, rune or corruption can give "
                    f"{self.item.base_name}. See possible_ranges and rune_maximum.",
                    **details,
                )
            elif template in _known_values():
                certain = not doubtful or _is_absurd(template, value)
                self.report(
                    "error" if certain else "warning",
                    "implicit_not_possible",
                    path,
                    f"'{shown}' is listed as an implicit, but no implicit, rune, anoint or "
                    f"corruption adds it to {self.item.base_name}.",
                    **details,
                )
            elif known_unique:
                self.report(
                    "warning",
                    "unverified_modifier",
                    path,
                    f"'{shown}' has no matching implicit, rune or corruption for "
                    f"{self.item.base_name} in the PoB2 tables. Check the wording.",
                    **details,
                )

    def check_rune_names(self) -> None:
        """Flag 'Rune:' values PoB2 does not know. PoB2 looks the exact name up and skips an unknown one, so that socket gives nothing."""
        known = self.data.rune_table_names
        if not self.item.declared_runes:
            return
        by_lower = {name.lower(): name for name in known}
        for socket, value in enumerate(self.item.declared_runes, 1):
            if value == "None" or value in known:
                continue
            exact = by_lower.get(value.lower())
            looks_like_modifier = bool(re.search(r"\d|%", value))
            details: dict[str, Any] = {"rune": value, "socket": socket, "looks_like_modifier": looks_like_modifier}
            if not value or value.lower() == "none":
                fix = "Write 'Rune: None' for an empty socket or supply the exact rune name."
            elif exact:
                details["exact_name"] = exact
                fix = f"Write it exactly as 'Rune: {exact}'."
            else:
                words = " ".join(re.sub(r"[^A-Za-z' ]+", " ", value).split())
                details["lookup"] = {"tool": "search_bases_and_runes", "kind": "runes", "query": words}
                what = "the rune's modifier, not its name" if looks_like_modifier else "not a rune or soul core name in the PoB2 tables"
                fix = (
                    f"This is {what}. Find the exact name for each socket with search_bases_and_runes "
                    f"(kind 'runes', query '{words}') and write 'Rune: <name>', or 'Rune: None' for an empty socket."
                )
            self.report(
                "error",
                "unknown_rune_name",
                f"runes[{socket - 1}]",
                f"'Rune: {value}' does not name a rune PoB2 knows, so PoB2 ignores it and that socket gives nothing. {fix}",
                **details,
            )

    def check_runes(self, unique: _Unique | None = None) -> None:
        """Check that the item's sockets can hold runes that give all of its rune lines together."""
        effects: dict[str, dict[str, float]] = {}
        for mod in self.special:
            if mod.source != "rune":
                continue
            gives = effects.setdefault(mod.id.rpartition(" (")[0].lower(), {})
            for template, values in mod.stats:
                # A line without numbers still takes a socket, so it counts as one.
                gives[template] = max([gives.get(template, 0.0), *(max(abs(a), abs(b)) for a, b in values)] or [1.0]) or 1.0
        known = {template for gives in effects.values() for template in gives}
        fixed = {template for template, _ in _base_implicits(self.base)}
        fixed |= {template for template, _ in unique.stats} if unique else set()
        fixed |= {t for mod in self.special if mod.source == "corruption" for t in mod.templates}
        needs: dict[str, float] = {}
        # PoB and the game mark every rune line, so an unmarked line only counts when nothing is marked.
        marked = any("rune" in line.flags for line in self.item.implicits)
        for line in self.item.implicits:
            if line.template in known and ("rune" in line.flags or (not marked and line.template not in fixed)):
                size = max([min(abs(a), abs(b)) for a, b in line.values] or [1.0]) or 1.0
                needs[line.template] = needs.get(line.template, 0.0) + size
        if not needs:
            return
        boost = _SCALING_CEILING if any("socketed" in key for key in self.wanted) else 1.0
        needs = {template: size / boost for template, size in needs.items()}
        sockets = self.item.socket_count or _MAX_SOCKETS
        free = sockets
        for name in self.item.rune_names:
            if name in effects:
                free -= 1
                for template, size in effects[name].items():
                    if template in needs:
                        needs[template] -= size
            else:
                return  # A rune the tables do not know can give anything.

        def fits(left: dict[str, float], count: int) -> bool:
            left = {template: size for template, size in left.items() if size > _EPS}
            if not left:
                return True
            if count <= 0:
                return False
            first = next(iter(left))
            choices = {
                tuple(sorted((t, size) for t, size in gives.items() if t in left))
                for gives in effects.values()
                if first in gives
            }
            return any(fits({t: s - dict(choice).get(t, 0.0) for t, s in left.items()}, count - 1) for choice in choices)

        if fits(needs, free):
            return
        shown = [line.text for line in self.item.implicits if line.template in needs]
        declared = f" with {', '.join(self.item.rune_names)} socketed" if self.item.rune_names else ""
        self.report(
            "error",
            "runes_do_not_fit",
            "implicits",
            f"{self.item.name} has {sockets} socket{'s' if sockets != 1 else ''}{declared}, which cannot give all of its "
            f"rune lines: {'; '.join(shown)}.",
            modifiers=shown,
            sockets=sockets,
            runes=self.item.rune_names,
        )

    def uncatalysed(self, template: str) -> Values | None:
        """The roll under a catalyst's quality, when an ordinary affix explains it at this item level."""
        quality = min(self.item.catalyst_quality or 20, _MAX_CATALYST_QUALITY)
        if not self.item.catalyst_tags:
            return None
        scale = 1 + quality / 100
        # The game rounds the scaled value, so one step of the display covers the roll.
        value = tuple(
            tuple(sorted(((low - step) / scale, (high + step) / scale)))
            for low, high in self.wanted[template]
            for step in ((1.0 if low.is_integer() and high.is_integer() else 0.1),)
        )
        mods = [mod for mod in self.in_level if mod.tags & self.item.catalyst_tags]
        found = _explain({template: value}, set(self.wanted) - {template}, mods, self.limits)
        return value if found is not None else None

    def added_by(self, template: str, value: Values) -> list[_Mod]:
        """Runes and corruptions that can add this line to any item of the base."""
        found = []
        for mod in self.special:
            if mod.source not in _STANDALONE_SOURCES or template not in mod.templates:
                continue
            values = mod.values_for(template)
            copies = max(1, self.item.socket_count) if mod.source == "rune" else 1
            if any(_covers(tuple((lo * n, hi * n) for lo, hi in values), value) for n in range(1, copies + 1)):
                found.append(mod)
        return found

    def unique_bases(self, unique: _Unique) -> set[str]:
        names = {_base_key(name, self.data.bases) or name for name in unique.bases}
        # Renamed bases share their data, and a runeforged base is an upgrade of the same base.
        names |= {key for key, group in self.data.bases.items() if any(group is self.data.bases.get(n) for n in names)}
        return names | {f"Runeforged {name}" for name in names}

    def run_unique(self, unique: _Unique | None) -> list[dict[str, Any]]:
        """Check a unique against its own text: it has fixed modifiers, not affixes."""
        name = self.item.name
        if unique is None:
            self.report(
                "warning",
                "unknown_unique",
                "item",
                f"'{name}' is not in the unique item database, so only impossible values were checked.",
            )
        elif self.item.base_name not in self.unique_bases(unique):
            self.report(
                "error",
                "unique_wrong_base",
                "base",
                f"{name} is a {' or '.join(sorted(unique.bases))}, not a {self.item.base_name}.",
                unique_bases=sorted(unique.bases),
            )
        self.check_implicits(unique, known_unique=unique is not None)
        self.check_rune_names()
        self.check_runes(unique)
        for template, value in self.wanted.items():
            lines = self.stats[template]
            shown = " + ".join(line.text for line in lines)
            path = f"modifiers[{lines[0].index}]"
            details: dict[str, Any] = {"modifier": shown}
            if self.uncertain:
                details["unverified_because"] = self.uncertain
            own = unique.values_for(template) if unique else []
            # A unique can list one stat twice, so compare the lines one by one as well.
            if own and all(
                any(_covers(values, candidate) for values in own)
                for candidate in (line.values for line in lines)
            ):
                continue
            absurd = _is_absurd(template, value)
            doubtful = bool(self.uncertain) or any("mutated" in line.flags for line in lines)
            if own:
                details["unique_ranges"] = [[_numbers(pair) for pair in values] for values in own]
                certain = not doubtful or _exceeds(value, _highest(own), _SCALING_CEILING)
                self.report(
                    "error" if certain else "warning",
                    "unique_value_out_of_range",
                    path,
                    f"'{shown}' is outside the range {name} can roll.",
                    **details,
                )
            elif unique and (added := self.added_by(template, value)):
                self.report(
                    "warning",
                    "needs_provenance",
                    path,
                    f"'{shown}' is not part of {name}. Mark it as {{rune}} or corrupted if that is its source.",
                    **details,
                    possible_sources=_describe(added),
                )
            elif absurd:
                self.report(
                    "error",
                    "value_above_maximum",
                    path,
                    f"'{shown}' is far above what any item can have.",
                    **details,
                )
            elif unique and template in _known_values() and not doubtful:
                self.report(
                    "error",
                    "unique_modifier_not_possible",
                    path,
                    f"{name} does not have '{shown}'. Use the unique's own modifiers.",
                    **details,
                )
            elif unique:
                self.report(
                    "warning",
                    "unverified_modifier",
                    path,
                    f"'{shown}' is not in the known text of {name}. Check the wording.",
                    **details,
                )
        return self.findings

    def run(self) -> list[dict[str, Any]]:
        self.check_implicits()
        self.check_rune_names()
        self.check_runes()
        if self.item.rarity == "RARE" and self.base.get("type") in ("Flask", "Charm"):
            self.report(
                "error",
                "rarity_not_possible",
                "item",
                f"{self.item.base_name} can be Normal, Magic or Unique, but not Rare.",
            )
            return self.findings
        if self.item.rarity == "NORMAL":
            if self.stats:
                self.report(
                    "error",
                    "normal_item_has_modifiers",
                    "modifiers",
                    f"{self.item.name} is a Normal item, so it cannot have modifiers. "
                    "Give it the rarity that its modifiers need.",
                )
            return self.findings
        accepted = {}
        for template, value in self.wanted.items():
            try:
                if self.explain(template, [*self.in_level, *self.vouched]) is not None:
                    accepted[template] = value
                elif (rolled := self.uncatalysed(template)) is not None:
                    accepted[template] = rolled
                else:
                    self.diagnose_line(template)
            except _SearchBudgetExceeded:
                line = self.stats[template][0]
                self.report(
                    "warning",
                    "combination_unverified",
                    f"modifiers[{line.index}]",
                    f"'{line.text}' has too many possible affix combinations to check.",
                    modifier=line.text,
                )
        if accepted:
            self.check_combination(accepted)
        return self.findings

    @staticmethod
    def _within(value: Values, limits: list[float]) -> bool:
        return all(low <= limit + _EPS for (low, _), limit in zip(value, limits))

    def diagnose_line(self, template: str) -> None:
        item = self.item
        value = self.wanted[template]
        lines = self.stats[template]
        shown = " + ".join(line.text for line in lines)
        path = f"modifiers[{lines[0].index}]"

        standalone = [
            mod
            for mod in self.special
            if mod.source in _STANDALONE_SOURCES
            and any(key == template and _covers(values, value) for key, values in mod.stats)
        ]
        merged = self.explain(template, [*self.in_level, *self.merging]) or ()
        sources = [mod for mod in merged if mod.source != "ordinary"]
        ignoring_level = self.explain(template, self.legal)
        # An ordinary roll that is only short on item level is not excused by a corruption
        # or rune unless the item says it is corrupted or socketed.
        declared = {
            "corruption": bool(_SCALING_STATES & set(self.uncertain)),
            "rune": item.has_sockets,
        }
        sources += [m for m in standalone if ignoring_level is None or declared[m.source]]
        if sources:
            names = ", ".join(sorted({mod.source for mod in sources}))
            self.report(
                "warning",
                "needs_provenance",
                path,
                f"'{shown}' is not an ordinary roll on this {item.base_name}. "
                f"State how it is obtained (possible source: {names}).",
                modifier=shown,
                possible_sources=_describe(sources),
            )
            return

        if ignoring_level is not None:
            needed = next(
                level
                for level in sorted({mod.level for mod in self.legal})
                if self.explain(template, [m for m in self.legal if m.level <= level])
            )
            # A catalyst or a magnitude effect of unknown size can lift a lower tier to this value.
            scaled = self.item.catalyst_tags and not self.item.catalyst_quality
            scaled = scaled or "modifier magnitude effect" in self.uncertain
            self.report(
                "warning" if scaled else "error",
                "item_level_too_low",
                path,
                f"'{shown}' needs item level {needed}, but the item is level {item.item_level}.",
                modifier=shown,
                required_item_level=needed,
            )
            return

        spawnable = [mod for mod in self.ordinary if template in mod.templates]
        complete = [mod for mod in spawnable if mod.templates <= set(self.wanted)]
        zero_weight = [
            mod
            for mod in self.table.get(template, [])
            if mod.weight(self.base_tags) <= 0 and not mod.id.startswith("HandWraps")
        ]
        # A retired affix still names this kind of base, with weight 0. Entries for other
        # bases say nothing about this one, so they only serve as a fallback illustration.
        own_tags = self.base_tags - {"default"}
        retired = [mod for mod in zero_weight if any(key in own_tags for key, _ in mod.weights)]
        zero_match = [mod for mod in retired if _covers(mod.values_for(template), value)]
        rollable = sorted({key for mod in self.ordinary for key in mod.templates})
        similar = difflib.get_close_matches(template, rollable, n=3, cutoff=0.6)
        hint = next((f" This base can roll '{mod.text}'." for key in similar[:1] for mod in self.ordinary if key in mod.templates), "")
        doubtful = list(self.uncertain)
        if any("mutated" in line.flags for line in lines):
            doubtful.append("mutated modifier")
        details: dict[str, Any] = {"modifier": shown}
        if doubtful:
            details["unverified_because"] = doubtful

        top = _maximum(template, complete, self.limits)
        overall = _maximum(template, spawnable, self.limits)
        if spawnable and not complete and self._within(value, overall):
            self.report(
                "warning",
                "hybrid_line_missing",
                path,
                f"'{shown}' only rolls on {item.base_name} together with another stat that "
                "this item does not list.",
                **details,
                ordinary_affixes=_describe(spawnable),
            )
        elif spawnable:
            top = top or overall
            details["ordinary_maximum"] = _numbers(top)
            if self._within(value, top):
                self.report(
                    "warning",
                    "value_between_tiers",
                    path,
                    f"'{shown}' does not match an ordinary tier on {item.base_name}. "
                    "Use a value inside a tier's range.",
                    **details,
                    ordinary_affixes=_describe(complete),
                )
                return
            limit_text = " to ".join(str(number) for number in _numbers(top))
            code = "value_above_maximum"
            reason = f"exceeds the ordinary maximum of {limit_text} on {item.base_name}."
            if zero_match:
                code = "affix_zero_weight"
                reason = (
                    f"only matches affixes with zero spawn weight on {item.base_name}, such as "
                    f"{zero_match[0].id}. The ordinary maximum is {limit_text}."
                )
                details["zero_weight_affixes"] = _describe(zero_match)
            certain = not doubtful or _exceeds(value, top, _SCALING_CEILING)
            self.report(
                "error" if certain else "warning", code, path, f"'{shown}' {reason}", **details
            )
        elif zero_weight:
            self.report(
                # Scaling cannot add a stat, so only a mutated line leaves room for doubt.
                "warning" if "mutated modifier" in doubtful else "error",
                "affix_zero_weight",
                path,
                f"'{shown}' has zero spawn weight on {item.base_name}, and no special source "
                f"in the PoB2 tables gives this value.{hint}",
                **details,
                zero_weight_affixes=_describe(zero_match or retired or zero_weight),
                similar_ordinary_stats=similar,
            )
        else:
            details["similar_ordinary_stats"] = similar
            elsewhere = {m.id for t in self.data.by_template.values() for m in t.get(template, [])}
            if elsewhere:
                details["found_only_as"] = sorted(elsewhere)[:8]
            self.report(
                "warning",
                "unverified_modifier",
                path,
                f"'{shown}' has no matching affix for {item.base_name} in the PoB2 tables. "
                f"Check the wording, or state its source or that it is simulation-only.{hint}",
                **details,
            )

    def check_combination(self, accepted: dict[str, Values]) -> None:
        """Check that individually valid lines fit on one item together."""
        name = self.item.name
        prefixes, suffixes = self.limits
        rest = set(self.wanted) - set(accepted)
        pool = [*self.in_level, *self.vouched]
        details: dict[str, Any] = {"prefix_limit": prefixes, "suffix_limit": suffixes}
        try:
            if _explain(accepted, rest, pool, self.limits) is not None:
                return
            special = _explain(accepted, rest, [*self.in_level, *self.merging], self.limits)
            if special is not None:
                self.report(
                    "warning",
                    "needs_provenance",
                    "modifiers",
                    f"The modifiers on {name} only fit together with a special source.",
                    **details,
                    possible_sources=_describe(m for m in special if m.source != "ordinary"),
                )
                return
            code = "mod_group_conflict"
            message = (
                f"The modifiers on {name} cannot roll together: at least two of them need "
                "affixes from the same modifier group."
            )
            for over_code, relaxed, label in (
                ("too_many_prefixes", (_UNLIMITED, suffixes), f"{prefixes} prefixes"),
                ("too_many_suffixes", (prefixes, _UNLIMITED), f"{suffixes} suffixes"),
                (
                    "too_many_affixes",
                    (_UNLIMITED, _UNLIMITED),
                    f"{prefixes} prefixes and {suffixes} suffixes",
                ),
            ):
                solution = _explain(accepted, rest, pool, relaxed)
                if solution is not None:
                    code = over_code
                    message = f"The modifiers on {name} need more than {label}."
                    details["example_affixes"] = [
                        {"side": mod.side, "id": mod.id, "text": mod.text} for mod in solution
                    ]
                    break
        except _SearchBudgetExceeded:
            self.report(
                "warning",
                "combination_unverified",
                "modifiers",
                f"The modifiers on {name} allow too many affix combinations to check.",
                **details,
            )
            return
        if self.uncertain:
            details["unverified_because"] = self.uncertain
        severity = "warning" if self.uncertain else "error"
        self.report(severity, code, "modifiers", message, **details)


def validate_item(raw_text: str) -> list[dict[str, Any]]:
    """Check one item's text: rolls, affix limits, implicits and, for uniques, their own text."""
    try:
        data = _load_data()
    except Exception as exc:  # lupa missing, or an absent or unreadable vendor checkout
        return [
            _finding(
                "error",
                "affix_data_unavailable",
                "item",
                "Item data could not be loaded, so this item was not checked. The installation is incomplete: run `python scripts/setup.py`.",
                {"reason": type(exc).__name__},
            )
        ]
    item = _parse_item(raw_text or "", data.bases)
    if not item.rarity:
        message = "The item text has no 'Rarity:' line, so it was not checked."
        return [_finding("warning", "unreadable_item", "item", message)]
    if item.rarity not in ("NORMAL", "MAGIC", "RARE", "UNIQUE", "RELIC"):
        message = f"'{item.rarity}' is not an item rarity, so the item was not checked."
        return [_finding("error", "unknown_rarity", "item", message, {"item": item.name})]
    candidates = data.bases.get(item.base_name)
    if not candidates:
        return [
            _finding(
                "warning",
                "unknown_base",
                "base",
                f"'{item.base_name or item.name}' is not a base type in the PoB2 tables, "
                "so its modifiers were not checked.",
                {"item": item.name},
            )
        ]
    indexes = [i for i, base in enumerate(candidates) if base["id"] == item.base_id]
    if not indexes:
        # Same-named bases can differ in tags or implicits (a Two-Stone Ring is three bases). Try each and accept the best fit,
        # so an item has to match one of them as a whole.
        indexes = list({(base["tags"], str(base.get("implicit") or "")): i for i, base in enumerate(candidates)}.values())
    if item.rarity in ("UNIQUE", "RELIC"):
        unique = _uniques().get(item.name.lower())
        results = [_Checker(item, index).run_unique(unique) for index in indexes]
    else:
        results = [_Checker(item, index).run() for index in indexes]
    return min(results, key=lambda r: (sum(f["severity"] == "error" for f in r), len(r)))


def _equipped(root: ET.Element) -> Iterator[tuple[str, str]]:
    """Yield (slot name, item id) for the active item set and the active tree's jewels."""
    items = root.find("Items")
    if items is not None:
        sets = items.findall("ItemSet")
        wanted = items.get("activeItemSet", "1")
        active = next((entry for entry in sets if entry.get("id") == wanted), None)
        if active is None:
            active = sets[0] if sets else items  # Old exports keep slots on <Items> itself.
        for slot in active.findall("Slot"):
            yield slot.get("name", "Unknown slot"), slot.get("itemId", "0")
    tree = root.find("Tree")
    if tree is not None:
        specs = tree.findall("Spec")
        number = tree.get("activeSpec", "1")
        position = int(number) - 1 if number.isdigit() else 0
        if 0 <= position < len(specs):
            for socket in specs[position].iterfind("Sockets/Socket"):
                yield f"Jewel {socket.get('nodeId', '?')}", socket.get("itemId", "0")


def validate_gear(pob_code: str) -> list[dict[str, Any]]:
    """Check every equipped item in a PoB2 export code or build XML.

    An unreadable export becomes an ``invalid_pob_code`` error instead of an exception.
    Links are rejected because this check never uses the network.
    """
    text = (pob_code or "").strip()
    try:
        # decode_pob_code fetches any text containing a pobb.in URL, so stop links here.
        if not text.startswith("<") and "://" in text:
            raise ValueError("pass the export code itself, not a link")
        xml = decode_pob_code(text, allow_remote=False)
        if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
            raise ValueError("build XML must not contain a DTD")
        root = ET.fromstring(xml)
    except (ValueError, ET.ParseError) as exc:
        message = f"Cannot read the PoB2 export: {exc}"
        return [_finding("error", "invalid_pob_code", "pob_code", message)]

    texts = {
        entry.get("id", ""): "".join(entry.itertext()) for entry in root.iterfind("Items/Item")
    }
    slots: dict[str, list[str]] = {}
    for slot, item_id in _equipped(root):
        if item_id not in ("", "0"):
            slots.setdefault(item_id, []).append(slot)

    findings: list[dict[str, Any]] = []
    for item_id, names in slots.items():
        prefix = f'equipment["{names[0]}"]'
        if item_id not in texts:
            message = f"{names[0]} refers to item {item_id}, which the export does not contain."
            findings.append(_finding("warning", "missing_item", prefix, message))
            continue
        for found in validate_item(texts[item_id]):
            path = prefix if found["path"] == "item" else f"{prefix}.{found['path']}"
            details = {**found.get("details", {}), "slots": names}
            findings.append({**found, "path": path, "details": details})
    return findings
