"""What one player says they can or will do: level, Spirit, buttons, weapon swap, uniques, minions, totems, trading and currency.

Pure checks with no PoB2, files or network. Findings use the guide_preflight shape:
``{"severity": "error"|"warning", "code", "path", "message", "repair"}``.

* ``normalize_limits`` validates the player's limits (strict types) and returns only the keys given.
* ``check_limits`` checks one setup: a draft (``spec=None``) or one guide stage, against fresh PoB2 worker stats.
* ``excluded_skill`` says why one skill or support breaks ``no_minions`` (alias ``no_pets``) or ``no_totems``, for ranking,
  drafting and discovery. ``excluded_supports`` lists every such support for optimizers' exclude lists.
* ``check_guide_limits`` checks the whole guide once: a checkpoint at the requested level, and each stage's
  ``purchases`` against ``self_found``, ``total_exalted`` and ``total_divines``. Prices are the guide's own claims, never a
  market quote. The two totals are separate budgets: no exchange rate is assumed, so a price in one currency is never
  checked against the other's total. A total of 0 means nothing may be bought in that currency, and when ``no_spending``
  holds (an exalted total of 0 with no divine total above 0) nothing with a price above 0 may be bought in either currency.
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

Finding = dict[str, Any]

LIMIT_KEYS = ("level", "spirit", "max_buttons", "no_swap", "no_uniques", "no_minions", "no_totems", "self_found", "total_exalted",
              "total_divines")
# Other words players use for a limit; normalize_limits returns only the canonical key.
LIMIT_ALIASES = {"no_pets": "no_minions"}
# Limits that describe the character at one checkpoint. With a requested level in a guide, they apply only there.
CHARACTER_LIMITS = ("spirit", "max_buttons", "no_swap", "no_uniques")
# Skills the player will not use at any level: every stage and every discovery idea is held to them.
EXCLUSION_LIMITS = ("no_minions", "no_totems")
# Limits about the whole guide; check_guide_limits handles them.
GUIDE_LIMITS = ("self_found", "total_exalted", "total_divines")
# Each total budget and the purchase field that prices an item in that currency.
BUDGETS = (("total_exalted", "cost_exalted", "exalted"), ("total_divines", "cost_divines", "divine"))
MAX_LEVEL = 100
PURCHASE_KEYS = ("item", "cost_exalted", "cost_divines", "quantity")

_BOOL_KEYS = ("no_swap", "no_uniques", "no_minions", "no_totems", "self_found")
_PRICE_NOTE = "Prices are the guide's own estimates, not a market price guarantee."

_OPTIONAL_RE = re.compile(r"^\s*optional(?:ly)?\b", re.I)
_COMMAND_RE = re.compile(r"\bcommand\w*\b|\border (?:your |the )?(?:minions?|skeletons?|them)\b", re.I)
_NOT_A_SKILL_RE = re.compile(r"\b(?:flasks?|charms?|dodge(?: roll)?|potions?)\b", re.I)
_PERSISTENT_ROLE_RE = re.compile(r"\b(?:aura|herald|persist\w*|passive|reserv\w*|spirit|toggle)\b", re.I)
_MINION_ROLE_RE = re.compile(r"^\s*(?:minions?|summons?|summoner|companions?)\s*$", re.I)
_SUMMON_NAME_RE = re.compile(r"^(?:summon|raise)\b", re.I)
_TRIGGER_GEM_RE = re.compile(r"^(?:cast (?:on|when)\b|trigger)|\bon (?:critical|freeze|ignite|shock|dodge|block|melee kill|minion death)\b", re.I)
_SWAP_SET_RE = re.compile(r"(?:\bset\s*(?:2|ii|two|3|iii|three)\b|\bswap\b|^\s*(?:2|ii|3|iii)\s*$)", re.I)
_PAREN_RE = re.compile(r"\s*\([^)]*\)")
_NUMBER_RE = re.compile(r"\d+")


def _finding(severity: str, code: str, path: str, message: str, repair: str) -> Finding:
    return {"severity": severity, "code": code, "path": path, "message": message, "repair": repair}


# ---------------------------------------------------------------- limits


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _whole(key: str, value: Any, low: int, high: int | None = None) -> int:
    if not _is_number(value) or (isinstance(value, float) and not value.is_integer()):
        raise ValueError(f"player limit `{key}` must be a whole number, got {value!r}.")
    number = int(value)
    if number < low or (high is not None and number > high):
        span = f"{low} to {high}" if high is not None else f"at least {low}"
        raise ValueError(f"player limit `{key}` must be {span}, got {number}.")
    return number


def normalize_limits(limits: dict[str, Any] | None) -> dict[str, Any]:
    """The player's limits with checked types; only the keys given (a None value means not given).

    Raises ValueError for unknown keys, wrong types (strings, bools for numbers, numbers for bools) or out-of-range values.
    """
    if limits is None:
        return {}
    if not isinstance(limits, dict):
        raise ValueError(f"player limits must be an object, got {type(limits).__name__}.")
    unknown = sorted(str(k) for k in limits if k not in LIMIT_KEYS and k not in LIMIT_ALIASES)
    if unknown:
        raise ValueError(f"Unknown player limit(s): {', '.join(unknown)}. Use only: {', '.join(LIMIT_KEYS)} "
                         f"({', '.join(f'{a} means {k}' for a, k in LIMIT_ALIASES.items())}).")
    limits = dict(limits)
    for alias, key in LIMIT_ALIASES.items():
        if limits.get(alias) is None:
            limits.pop(alias, None)
            continue
        value = limits.pop(alias)
        if limits.get(key) is not None and limits[key] != value:
            raise ValueError(f"player limits `{alias}` and `{key}` mean the same thing but disagree ({value!r} and {limits[key]!r}).")
        limits[key] = value
    out: dict[str, Any] = {}
    for key in LIMIT_KEYS:
        value = limits.get(key)
        if value is None:
            continue
        if key in _BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError(f"player limit `{key}` must be true or false, got {value!r}.")
            out[key] = value
        elif key == "level":
            out[key] = _whole(key, value, 1, MAX_LEVEL)
        elif key == "max_buttons":
            out[key] = _whole(key, value, 1)
        else:  # spirit, total_exalted, total_divines
            if not _is_number(value):
                raise ValueError(f"player limit `{key}` must be a number, got {value!r}.")
            if value < 0:
                raise ValueError(f"player limit `{key}` cannot be negative, got {value}.")
            out[key] = value
    return out


# ---------------------------------------------------------------- stats helpers


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", _PAREN_RE.sub("", name)).strip().lower()


def stats_level(stats: dict[str, Any]) -> int | None:
    """The character level the stats were made at, or None."""
    for value in (_dict(_dict(stats).get("character")).get("level"), _dict(stats).get("level")):
        if _is_number(value):
            return int(value)
    return None


def stage_level(stage: Any) -> int | None:
    """A guide stage's checkpoint level: its saved PoB2 level, else the top of its level_range."""
    level = stats_level(_dict(_get(stage, "live_stats")))
    if level is not None:
        return level
    label = re.sub(r"\bact\s*\d+", "", str(_get(stage, "level_range") or ""), flags=re.I)
    numbers = [int(n) for n in _NUMBER_RE.findall(label)]
    return max(numbers) if numbers else None


def _active_gems(group: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in group.get("gems") or [] if isinstance(g, dict) and not g.get("support") and _text(g.get("name"))]


def _enabled_groups(stats: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in _dict(stats).get("skills") or [] if isinstance(g, dict) and g.get("enabled", True) is not False]


def _is_minion_gem(gem: dict[str, Any]) -> bool:
    return (
        _text(gem.get("stat_set_label")).lower() == "minion info"
        or _text(gem.get("granted_effect_id")).startswith("Summon")
        or bool(_SUMMON_NAME_RE.search(_text(gem.get("name"))))
    )


def _is_triggered(group: dict[str, Any]) -> bool:
    return any(
        _TRIGGER_GEM_RE.search(_text(g.get("name"))) or "Meta" in _text(g.get("granted_effect_id"))
        for g in group.get("gems") or []
        if isinstance(g, dict)
    )


def _is_default_item_skill(group: dict[str, Any]) -> bool:
    """A skill an item or passive grants without supports, such as a dagger's own stab or Temporal Rift: shown always, not a chosen button."""
    has_support = any(isinstance(g, dict) and g.get("support") for g in group.get("gems") or [])
    return bool(_text(group.get("slot")) or group.get("granted")) and not has_support and not group.get("is_main")


def _is_placed_totem(group: dict[str, Any]) -> bool:
    """Spell Totem and the like: the player places them, although their gem works like a trigger and can reserve Spirit."""
    first = next(iter(_active_gems(group)), {})
    return bool(re.search(r"Totem", _text(first.get("name")) + _text(first.get("granted_effect_id"))))


def _spirit_reserved(stats: dict[str, Any]) -> float | None:
    for value in (_dict(_dict(stats).get("defense")).get("spirit_reserved"), _dict(stats).get("spirit_reserved")):
        if _is_number(value):
            return float(value)
    groups = [g.get("spirit_reserved") for g in _enabled_groups(stats)]
    numbers = [float(v) for v in groups if _is_number(v)]
    return sum(numbers) if numbers else None


class _SkillKinds:
    """Which skill names are persistent (Spirit, auras) or minions, from the stats and the stage's skill list."""

    def __init__(self, stage: Any, stats: dict[str, Any]) -> None:
        self.persistent: set[str] = set()
        self.minion: set[str] = set()
        self.known: dict[str, str] = {}
        for group in _enabled_groups(stats):
            reserves = _is_number(group.get("spirit_reserved")) and float(group["spirit_reserved"]) > 0
            for gem in _active_gems(group):
                name = _norm(gem["name"])
                self.known.setdefault(name, gem["name"].strip())
                if reserves:
                    self.persistent.add(name)
                if _is_minion_gem(gem):
                    self.minion.add(name)
        for group in _get(stage, "skills", None) or []:
            gems = [str(g) for g in (_get(group, "gems") or []) if str(g).strip()]
            if not gems:
                continue
            name = _norm(gems[0])
            self.known.setdefault(name, gems[0].strip())
            label = _norm(str(_get(group, "label") or ""))
            role = str(_get(group, "role") or "")
            spirit = _get(group, "spirit_cost")
            if (_is_number(spirit) and spirit > 0) or _PERSISTENT_ROLE_RE.search(role):
                self.persistent.add(name)
            if _MINION_ROLE_RE.match(role) or _SUMMON_NAME_RE.search(gems[0]):
                self.minion.add(name)
            if label and label != name:
                self.known.setdefault(label, gems[0].strip())

    def passive(self, name: str) -> bool:
        # Temporary summons and offerings are manually cast even when tagged as minions.
        if name in {"raise zombie", "unearth", "pain offering", "bone offering", "soul offering"}:
            return False
        return name in self.persistent or name in self.minion


# ---------------------------------------------------------------- rotation


def _scoped(item: dict[str, Any], stage: Any) -> bool:
    scope = item.get("stages") or item.get("stage")
    if not scope or stage is None:
        return True
    wanted = {_text(s).lower() for s in (scope if isinstance(scope, (list, tuple)) else [scope])}
    return bool(wanted & {_text(_get(stage, "stage_id")).lower(), _text(_get(stage, "label")).lower()})


def _rotation(spec: Any, stage: Any) -> list[tuple[str, str, str, bool, str]]:
    """(path, skill, text, optional, weapon_set) for each mapping and bossing step that applies to `stage`."""
    how = _dict(_get(spec, "how_to_play"))
    steps = []
    for phase in ("mapping", "bossing"):
        raw = how.get(phase)
        items = raw if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
        for i, item in enumerate(items):
            path = f"how_to_play.{phase}[{i}]" if isinstance(raw, (list, tuple)) else f"how_to_play.{phase}"
            if isinstance(item, dict):
                if not _scoped(item, stage):
                    continue
                skill, detail = _text(item.get("skill")), _text(item.get("detail"))
                optional = item.get("optional") is True or bool(_OPTIONAL_RE.search(detail))
                steps.append((path, skill, f"{skill}. {detail}" if skill else detail, optional, str(item.get("weapon_set") or "").strip()))
            elif _text(item):
                steps.append((path, "", _text(item), bool(_OPTIONAL_RE.search(_text(item))), ""))
    return steps


def _names_in(text: str, names: Iterable[str]) -> list[str]:
    found = []
    for name in sorted(set(names), key=len, reverse=True):
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", text, re.I):
            found.append(name)
            text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", " ", text, flags=re.I)
    return found


def rotation_buttons(spec: Any, stage: Any, stats: dict[str, Any]) -> tuple[list[str], bool]:
    """Distinct skills the player must press in this stage's mapping and bossing, and whether a rotation was written.

    Optional steps, flasks, charms and dodge rolls do not count. Persistent skills and minions count only when a
    required step tells the player to command them.
    """
    kinds = _SkillKinds(stage, stats)
    steps = _rotation(spec, stage) if spec is not None else []
    if not steps:
        return [], False
    pressed: dict[str, str] = {}
    for _, skill, text, optional, _ in steps:
        if optional:
            continue
        commanded = bool(_COMMAND_RE.search(text))
        names = [_norm(skill)] if skill else _names_in(text, kinds.known)
        if skill:
            names.extend(n for n in _names_in(text, kinds.known) if n != names[0]
                         and re.search(r"\b(?:cast|press|use|then|follow with)\s+" + re.escape(n) + r"\b", text, re.I))
        for name in names:
            if not name or _NOT_A_SKILL_RE.search(name):
                continue
            if kinds.passive(name) and not commanded:
                continue
            pressed.setdefault(name, kinds.known.get(name, skill or name))
    return list(pressed.values()), True


def stats_buttons(stats: dict[str, Any], stage: Any = None) -> list[str]:
    """Distinct active skills the stats would have the player press: no Spirit, minion, triggered or default item attacks."""
    kinds = _SkillKinds(stage, stats)
    pressed: dict[str, str] = {}
    for group in _enabled_groups(stats):
        if _is_placed_totem(group) and not _is_default_item_skill(group):
            name = _active_gems(group)[0]["name"].strip()
            pressed.setdefault(_norm(name), name)
            continue
        if _is_triggered(group) or _is_default_item_skill(group):
            continue
        if _is_number(group.get("spirit_reserved")) and float(group["spirit_reserved"]) > 0:
            continue
        for gem in _active_gems(group)[:1]:
            name = _norm(gem["name"])
            if not kinds.passive(name):
                pressed.setdefault(name, gem["name"].strip())
    return list(pressed.values())


# ---------------------------------------------------------------- minions, pets and totems

_MINION_TYPES = frozenset({"CreatesMinion", "CreatesCompanion", "CreatesPackCompanion", "Companion", "CommandableMinion",
                           "CommandsMinions", "Minion"})
_TOTEM_TYPES = frozenset({"SummonsTotem", "TotemsAreBallistae"})
_MINION_SUPPORT_RE = re.compile(
    r"^Supports (?:Minion Skills|Companion Skills|Commandable Minions|Offering Skills|Skills (?:which|that) "
    r"(?:create|summon)\w* (?:damageable )?(?:Minions|Companions|Earthen Formations))", re.I)
_TOTEM_SUPPORT_RE = re.compile(r"^Supports Skills (?:which|that) (?:create|summon)\w* Totems", re.I)
_TOTEM_TRIGGER_RE = re.compile(r"\b(?:summon|raise|place)\w* an? totem\b", re.I)
# Without the gem database, names are all there is: summons, companions and totems are spelled out in them.
_MINION_NAME_RE = re.compile(r"^(?:summon|raise|tame)\b|\b(?:companions?|minions?|pets?|skeletal|spectres?|zombies?|"
                             r"offering|wolf pack|werewolf pack)\b", re.I)
_TOTEM_NAME_RE = re.compile(r"\b(?:totems?|ballista|effigy)\b", re.I)


def _gem_row(conn: Any, name: str) -> Any:
    if conn is None or not name:
        return None
    try:
        return conn.execute(
            "SELECT name, gem_type, tags_json, skill_types_json, description FROM gems WHERE LOWER(name) = ? "
            "ORDER BY availability = 'retired_or_unavailable' LIMIT 1", (name.lower(),)).fetchone()
    except Exception:  # noqa: BLE001 - a missing table or column falls back to the name
        return None


def _json_list(raw: Any) -> list[str]:
    import json

    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(v) for v in value] if isinstance(value, list) else []


def _gem_kinds(name: str, conn: Any) -> tuple[str, set[str]]:
    """(display name, {"minion", "totem"} the gem creates or exists to support)."""
    clean = _PAREN_RE.sub("", name).strip()
    row = _gem_row(conn, clean)
    kinds: set[str] = set()
    if row is None:
        if _MINION_NAME_RE.search(clean):
            kinds.add("minion")
        if _TOTEM_NAME_RE.search(clean):
            kinds.add("totem")
        return clean, kinds
    tags = {t.lower() for t in _json_list(row["tags_json"])}
    types = set(_json_list(row["skill_types_json"]))
    desc = str(row["description"] or "")
    if row["gem_type"] == "Support":
        if tags & {"minion", "companion"} or _MINION_SUPPORT_RE.search(desc):
            kinds.add("minion")
        if "totem" in tags or _TOTEM_SUPPORT_RE.search(desc):
            kinds.add("totem")
    else:
        # A minion tag alone (Pounce lets wolves leap) does not make a skill a summon.
        if row["gem_type"] in ("Minion", "Command") or types & _MINION_TYPES or "companion" in tags:
            kinds.add("minion")
        if row["gem_type"] == "Totem" or "totem" in tags or types & _TOTEM_TYPES or _TOTEM_TRIGGER_RE.search(desc):
            kinds.add("totem")
    return str(row["name"]), kinds


def excluded_skill(name: str, limits: dict[str, Any] | None, conn: Any = None) -> str | None:
    """Why the player's limits rule out this skill or support gem, or None when it is allowed.

    `limits` are normalized player limits (raw ones are normalized here; invalid ones raise ValueError) and `conn` the gem
    database, used for tags and skill types; without it only names are checked. ``no_minions`` (``no_pets``) rules out
    summons, companions, commands and supports for them; ``no_totems`` rules out totems, ballistae and totem supports.
    """
    wanted = normalize_limits(limits) if limits else {}
    if not (wanted.get("no_minions") or wanted.get("no_totems")) or not _text(name):
        return None
    shown, kinds = _gem_kinds(_text(name), conn)
    if wanted.get("no_minions") and "minion" in kinds:
        return f"{shown} creates or needs minions or companions; the player wants no minions or pets."
    if wanted.get("no_totems") and "totem" in kinds:
        return f"{shown} creates or needs totems; the player wants no totems."
    return None


def excluded_supports(limits: dict[str, Any] | None, conn: Any) -> frozenset[str]:
    """Every support gem `excluded_skill` rules out, for an optimizer's exclude_supports."""
    wanted = normalize_limits(limits) if limits else {}
    if conn is None or not (wanted.get("no_minions") or wanted.get("no_totems")):
        return frozenset()
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM gems WHERE gem_type = 'Support'")]
    except Exception:  # noqa: BLE001
        return frozenset()
    return frozenset(n for n in names if excluded_skill(n, wanted, conn))


def _check_exclusions(wanted: dict[str, Any], stage: Any, stats: dict[str, Any], path: str, conn: Any) -> list[Finding]:
    """Every enabled skill and support in the stats, and every gem a stage lists, against no_minions and no_totems."""
    out: list[Finding] = []
    seen: set[str] = set()

    def check(name: str, where: str, from_stats: dict[str, Any] | None = None) -> None:
        key = _norm(name)
        if not key or key in seen:
            return
        reason = excluded_skill(name, wanted, conn)
        if reason is None and from_stats is not None and wanted.get("no_minions") and _is_minion_gem(from_stats):
            reason = f"{name.strip()} creates minions; the player wants no minions or pets."
        if reason:
            seen.add(key)
            code = "limit_totem_used" if reason.endswith("the player wants no totems.") else "limit_minion_used"
            out.append(_finding("error", code, where, reason, "Replace it with a skill or support the player uses themselves."))

    for group in _enabled_groups(stats):
        for gem in group.get("gems") or []:
            if isinstance(gem, dict) and _text(gem.get("name")):
                check(gem["name"], f"{path}.skills", gem)
    for i, group in enumerate(_get(stage, "skills", None) or []):
        for gem in _get(group, "gems") or []:
            if str(gem).strip():
                check(str(gem), f"{path}.skills[{i}].gems")
    return out


# ---------------------------------------------------------------- per-setup checks


def _check_spirit(limit: float, stats: dict[str, Any], path: str) -> list[Finding]:
    reserved = _spirit_reserved(stats)
    if reserved is None:
        return [_finding("warning", "limit_spirit_unverified", f"{path}.live_stats.defense.spirit_reserved",
                         f"The stats do not say how much Spirit is reserved, so the {limit:g} Spirit limit is not checked.",
                         "Recalculate the build in PoB2 and check again.")]
    if reserved > limit + 1e-9:
        return [_finding("error", "limit_spirit_exceeded", f"{path}.live_stats.defense.spirit_reserved",
                         f"This setup reserves {reserved:g} Spirit; the player will reserve at most {limit:g}, whatever the gear gives.",
                         "Drop or swap a Spirit skill, or lower its supports, until reservation is at or under the limit.")]
    return []


def _check_buttons(limit: int, spec: Any, stage: Any, stats: dict[str, Any], path: str) -> list[Finding]:
    buttons, written = rotation_buttons(spec, stage, stats)
    if written:
        if len(buttons) > limit:
            return [_finding("error", "limit_buttons_exceeded", "how_to_play",
                             f"The rotation for this stage needs {len(buttons)} skill buttons ({', '.join(buttons)}); the player wants at most {limit}.",
                             "Cut skills, let one skill do two jobs, or mark steps the player can skip as optional.")]
        return []
    buttons = stats_buttons(stats, stage)
    if len(buttons) > limit:
        return [_finding("error", "limit_buttons_exceeded", f"{path}.skills",
                         f"This setup has {len(buttons)} skills to press ({', '.join(buttons)}); the player wants at most {limit}. "
                         "Spirit skills, minions, triggered and item default attacks are not counted.",
                         "Remove skills, or write the rotation and mark the ones the player can skip as optional.")]
    return []


def _swap_set(value: Any) -> bool:
    if _is_number(value):
        return int(value) in (2, 3)
    return bool(_SWAP_SET_RE.search(str(value or "")))


def _check_swap(spec: Any, stage: Any, stats: dict[str, Any], path: str) -> list[Finding]:
    out: list[Finding] = []
    flagged: set[str] = set()
    for group in _enabled_groups(stats):
        gems = _active_gems(group)
        on_two = _swap_set(group.get("weapon_set")) or _text(group.get("slot")).endswith((" Swap", " Set 3"))
        if not gems or not on_two or _is_default_item_skill(group):
            continue
        flagged.add(_norm(gems[0]["name"]))
        out.append(_finding("error", "limit_swap_used", f"{path}.skills",
                            f"{gems[0]['name'].strip()} is bound to a secondary weapon set; the player does not swap weapons.",
                            "Move the skill to weapon set 1 (or both sets), or replace it."))
    for i, group in enumerate(_get(stage, "skills", None) or []):
        first = _norm(str((_get(group, "gems") or [""])[0]))
        if _swap_set(_get(group, "weapon_set")) and first not in flagged:
            out.append(_finding("error", "limit_swap_used", f"{path}.skills[{i}].weapon_set",
                                f"'{_get(group, 'label')}' is on a secondary weapon set; the player does not swap weapons.",
                                "Use weapon set 1 or Both, or replace the skill."))
    if stage is not None and _get(stage, "weapon_set_2"):
        out.append(_finding("warning", "limit_swap_passives", f"{path}.weapon_set_2",
                            "Passive points are allocated to weapon set 2; they only work while set 2 is out and the player does not swap.",
                            "Move those points to weapon set 1."))
    for p, skill, _, optional, weapon_set in _rotation(spec, stage) if spec is not None else []:
        if _swap_set(weapon_set):
            out.append(_finding("warning" if optional else "error", "limit_swap_used", p,
                                f"This step uses {skill or 'a skill'} on a secondary weapon set; the player does not swap weapons.",
                                "Rewrite the step for weapon set 1, or drop it."))
    return out


def _check_uniques(stage: Any, stats: dict[str, Any], path: str) -> list[Finding]:
    out: list[Finding] = []
    for slot, item in _dict(_dict(stats).get("equipment")).items():
        if isinstance(item, dict) and _text(item.get("rarity")).upper() == "UNIQUE":
            out.append(_finding("error", "limit_unique_used", f"{path}.live_stats.equipment.{slot}",
                                f"{_text(item.get('name')) or slot} in {slot} is a unique item; the player uses no uniques.",
                                "Replace it with a rare or magic item that covers the same stats."))
    for i, prio in enumerate(_get(stage, "gear_priorities", None) or []):
        if _text(_get(prio, "unique_option")):
            out.append(_finding("error", "limit_unique_suggested", f"{path}.gear_priorities[{i}].unique_option",
                                f"The guide suggests the unique {_get(prio, 'unique_option')}; the player uses no uniques.",
                                "Leave unique_option empty and name the stats to look for on a rare."))
    return out


def check_limits(limits: dict[str, Any], stage: Any, stats: dict[str, Any], *, spec: Any = None, path: str = "stage",
                 conn: Any = None) -> list[Finding]:
    """Check one setup against the player's character limits.

    `stage` is a ProgressionStageSpec or None, `stats` fresh PoB2 worker stats with equipment and skills, and
    `spec` the BuildGuideSpec for rotation and stage-scoped steps (None for a draft). With a requested `level`,
    a draft at another level is an error; a guide stage at another level is an earlier or later target and is
    not held to the character limits. `self_found` and `total_exalted` are checked by check_guide_limits.
    ``no_minions`` and ``no_totems`` hold at every level; pass the gem database as `conn` to check tags, not just names.
    """
    try:
        wanted = normalize_limits(limits)
    except ValueError as exc:
        return [_finding("error", "player_limits_invalid", "player_limits", str(exc), "Fix the player limits and check again.")]
    if not wanted:
        return []
    stats = _dict(stats)
    out: list[Finding] = _check_exclusions(wanted, stage, stats, path, conn) if any(wanted.get(k) for k in EXCLUSION_LIMITS) else []
    level = wanted.get("level")
    if level is not None:
        have = stats_level(stats)
        if have is None:
            out.append(_finding("warning", "limit_level_unverified", f"{path}.live_stats.character.level",
                                f"The stats do not give a character level, so the requested level {level} is not checked.",
                                "Recalculate the build in PoB2 and check again."))
        elif have != level:
            if spec is not None:
                return out  # an earlier or later target; check_guide_limits requires one checkpoint at the level
            out.append(_finding("error", "limit_level_mismatch", f"{path}.live_stats.character.level",
                                f"This draft is level {have}; the player asked for level {level}.",
                                f"Draft the setup again at level {level}."))
    if "spirit" in wanted:
        out += _check_spirit(wanted["spirit"], stats, path)
    if "max_buttons" in wanted:
        out += _check_buttons(wanted["max_buttons"], spec, stage, stats, path)
    if wanted.get("no_swap"):
        out += _check_swap(spec, stage, stats, path)
    if wanted.get("no_uniques"):
        out += _check_uniques(stage, stats, path)
    return out


# ---------------------------------------------------------------- whole guide


def no_spending(limits: dict[str, Any]) -> bool:
    """True when the player buys nothing: self-found, or an exalted total of 0 with no divine total above 0.

    A divine total of 0 on its own only rules out divine purchases: the player may still spend exalted orbs.
    """
    if limits.get("self_found") is True:
        return True
    return limits.get("total_exalted") == 0 and not limits.get("total_divines")


def budget_text(limits: dict[str, Any]) -> str:
    """The player's total budgets in words, e.g. '40 exalted and 2 divine in total', or '' without one."""
    parts = [f"{limits[key]:g} {name}" for key, _, name in BUDGETS if limits.get(key) is not None]
    return f"{' and '.join(parts)} in total" if parts else ""


def _purchase_rows(raw: Any, path: str) -> tuple[list[tuple[str, str, float | None, int, str]], list[Finding]]:
    """Parsed (path, item, cost, quantity, currency) rows and findings for malformed entries. Cost None means unpriced.

    The currency is the purchase field that holds the price: cost_exalted or cost_divines. One purchase has one price."""
    if raw is None:
        return [], []
    if not isinstance(raw, (list, tuple)):
        return [], [_finding("error", "purchase_invalid", path, "purchases must be a list of items to buy.",
                             'Write it as [{"item": "...", "cost_exalted": 5}].')]
    rows: list[tuple[str, str, float | None, int, str]] = []
    out: list[Finding] = []
    for i, entry in enumerate(raw):
        p = f"{path}[{i}]"
        if not isinstance(entry, dict):
            out.append(_finding("error", "purchase_invalid", p, "Each purchase is an object with item and cost_exalted.",
                                'Write it as {"item": "...", "cost_exalted": 5}.'))
            continue
        extra = sorted(str(k) for k in entry if k not in PURCHASE_KEYS)
        if extra:
            out.append(_finding("warning", "purchase_unknown_field", p, f"Unknown purchase field(s): {', '.join(extra)}.",
                                f"Use only {', '.join(PURCHASE_KEYS)}."))
        item = entry.get("item")
        if not isinstance(item, str) or not item.strip():
            out.append(_finding("error", "purchase_invalid", f"{p}.item", "A purchase needs the name of the item to buy.",
                                "Name the item, for example a base type with its key stats."))
            continue
        priced = [field for _, field, _ in BUDGETS if entry.get(field) is not None]
        if len(priced) > 1 and all(_is_number(entry[f]) and entry[f] == 0 for f in priced):
            priced = priced[:1]  # free in both currencies is one price: free
        if len(priced) > 1:
            out.append(_finding("error", "purchase_price_invalid", p,
                                f"'{item.strip()}' has a price in both exalted and divine orbs; give one price.",
                                "Keep the currency it is actually listed for. Do not convert between them."))
            continue
        field = priced[0] if priced else "cost_exalted"
        cost = entry.get(field)
        orbs = "divine orbs" if field == "cost_divines" else "exalted orbs"
        if cost is not None and (not _is_number(cost) or cost < 0):
            out.append(_finding("error", "purchase_price_invalid", f"{p}.{field}",
                                f"'{item.strip()}' has the price {cost!r}; a price is a number of {orbs}, 0 or more.",
                                "Give the price as a plain number, for example 5 or 0.5."))
            continue
        quantity = entry.get("quantity", 1)
        if quantity is None:
            quantity = 1
        if not _is_number(quantity) or (isinstance(quantity, float) and not quantity.is_integer()) or quantity < 1:
            out.append(_finding("error", "purchase_price_invalid", f"{p}.quantity",
                                f"'{item.strip()}' has the quantity {quantity!r}; it must be a whole number, 1 or more.",
                                "Give the quantity as a whole number, or leave it out for 1."))
            continue
        rows.append((p, item.strip(), None if cost is None else float(cost), int(quantity), field))
    return rows, out


def check_guide_limits(spec: Any) -> list[Finding]:
    """Check the whole guide once against spec.player_limits: a checkpoint at the requested level, and each
    stage's purchases against self_found and the whole total_exalted and total_divines budgets.

    Each stage is one complete setup, so its purchases are summed on their own, not added to other stages. Each currency
    is summed against its own total; a price in the other currency is reported as unchecked, never converted.
    """
    stages = list(_get(spec, "stages", None) or [])
    out: list[Finding] = []
    parsed = []
    for i, stage in enumerate(stages):
        rows, problems = _purchase_rows(_get(stage, "purchases"), f"stages[{i}].purchases")
        parsed.append(rows)
        out += problems
    try:
        wanted = normalize_limits(_get(spec, "player_limits"))
    except ValueError as exc:
        return [_finding("error", "player_limits_invalid", "player_limits", str(exc), "Fix the player limits and check again."), *out]
    if not wanted:
        return out

    level = wanted.get("level")
    if level is not None:
        levels = [stage_level(s) for s in stages]
        if level not in levels:
            seen = ", ".join(str(lv) for lv in levels if lv is not None) or "none"
            out.append(_finding("error", "limit_level_missing", "stages",
                                f"The player asked for level {level}, but no stage is at that level (stage levels: {seen}).",
                                f"Add or redraft one stage at exactly level {level}. Earlier and later stages can stay."))

    budgets = {key: wanted[key] for key, _, _ in BUDGETS if wanted.get(key) is not None}
    self_found = wanted.get("self_found") is True
    for i, (stage, rows) in enumerate(zip(stages, parsed)):
        label = _text(_get(stage, "label")) or _text(_get(stage, "stage_id")) or f"stage {i + 1}"
        if self_found:
            for p, item, _, _, _ in rows:
                out.append(_finding("error", "limit_self_found_purchase", p,
                                    f"{label} needs '{item}' bought; the player is self-found and does not trade.",
                                    "Replace it with something the player can find or craft, and remove the purchase."))
            continue
        if not budgets:
            continue
        given = budget_text(budgets)
        unpriced = [item for _, item, cost, _, _ in rows if cost is None]
        if no_spending(budgets):
            # Nothing may be bought at all, in either currency: an exalted total of 0 is not passed by pricing an item in divine
            # orbs, and a purchase with no price breaks it too. A free purchase (price 0, in any currency) needs no check, and as
            # for self-found an empty list needs no warning.
            if unpriced:
                out.append(_finding("error", "limit_budget_exceeded", f"stages[{i}].purchases",
                                    f"{label} needs {', '.join(unpriced)} bought; the player has {given} to spend, so nothing can be bought.",
                                    "Replace it with something the player can find or craft, or give it the price 0 if it is free."))
            names = {field: name for _, field, name in BUDGETS}
            paid = [f"{item} ({cost * qty:g} {names[currency]})" for _, item, cost, qty, currency in rows if cost]
            if paid:
                out.append(_finding("error", "limit_budget_exceeded", f"stages[{i}].purchases",
                                    f"{label} needs {', '.join(paid)} bought; the player has {given} to spend and buys nothing in any currency. "
                                    f"{_PRICE_NOTE}",
                                    "Replace it with something the player can find or craft, and remove the purchase."))
            continue
        if not rows:
            out.append(_finding("warning", "limit_budget_unverified", f"stages[{i}].purchases",
                                f"{label} lists no purchases, so its cost against the budget of {given} is not verified.",
                                "List every item the player must buy with its price, or confirm the setup needs nothing bought."))
            continue
        if unpriced:
            out.append(_finding("warning", "limit_budget_unverified", f"stages[{i}].purchases",
                                f"{label}: no price for {', '.join(unpriced)}, so the budget of {given} is only checked for the priced items.",
                                "Give each purchase a cost_exalted or cost_divines."))
        for key, field, name in BUDGETS:
            priced = [(item, cost * qty) for _, item, cost, qty, currency in rows if cost is not None and currency == field]
            if not priced:
                continue
            if key not in budgets:
                priced = [(item, cost) for item, cost in priced if cost > 0]  # a free item needs no exchange rate
                if not priced:
                    continue
                out.append(_finding("warning", "limit_budget_unverified", f"stages[{i}].purchases",
                                    f"{label}: {', '.join(item for item, _ in priced)} {'is' if len(priced) == 1 else 'are'} priced in {name} orbs, "
                                    f"but the player gave only {given}. No exchange rate is assumed, so these prices are not checked.",
                                    f"Price them in the player's currency, or ask the player for a total in {name} orbs."))
                continue
            total = sum(cost for _, cost in priced)
            if total > budgets[key] + 1e-9:
                out.append(_finding("error", "limit_budget_exceeded", f"stages[{i}].purchases",
                                    f"{label} costs {total:g} {name} to buy; the player has {budgets[key]:g} {name} in total. {_PRICE_NOTE}",
                                    "Swap the dearest purchases for cheaper ones, or move them to a later stage."))
    return out


__all__ = [
    "BUDGETS", "CHARACTER_LIMITS", "GUIDE_LIMITS", "LIMIT_KEYS", "PURCHASE_KEYS", "budget_text", "check_guide_limits", "check_limits",
    "no_spending", "normalize_limits", "rotation_buttons", "stage_level", "stats_buttons", "stats_level",
]  # fmt: skip
