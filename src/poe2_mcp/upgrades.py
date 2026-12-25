"""Find what would improve a build most, by measuring it.

An experienced player checks a build in a fixed order: unused slots, broken requirements, weak items, the anoint, supports,
gem levels, passives. This module does the same for any build, so nobody has to know what to ask for. Every gain is one
change measured on its own. Gains of several changes do not simply add up.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
import uuid
from typing import Any

from poe2_mcp import damage_coverage, feel_audit, gear_validation, impale, optimizer, profiles, progression_validation, quest_rewards, skill_sources, support_review, trade_search
from poe2_mcp.pob_client import PoB2Client

GOALS = {"balanced": (1.0, 0.5), "damage": (1.0, 0.15), "survival": (0.3, 1.0)}
RESIST_CAP = 75
# A "realistic" item: the third-best tier at a middle roll, with this many useful (prefixes, suffixes).
_TIERS_BELOW_BEST = 2
_USEFUL_MODS = {"jewel": (2, 1)}
_USEFUL_MODS_DEFAULT = (2, 2)
_MOST_MODS = {"jewel": (2, 2)}
_MIN_GAIN = 3.0  # percent of the ranking score; less is inside the error of the model
# In a guide: an item this much (percent damage plus half the percent toughness) behind a realistic one is a mistake or needs a reason.
_WEAK_ITEM = 15.0
_WEAK_ANOINT = 8.0
_KEEP_RE = re.compile(r"movement speed|to spirit$", re.I)
_GEM_FIELDS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")
AREAS = ("gear", "anoint", "supports", "passives")
# Trade league and gaps in the live import. Keep counts and set numbers only for missing equipment.
BUILD_ORIGIN: dict[str, dict[str, Any]] = {}
_ANOINT_LEVEL = 65  # the oils come from endgame content
_SUPPORTS_CHECKED = 4  # ranked support changes applied to a copy before they are offered
# What a player's own words ask about. Only these steer the advice; anything else is answered by the measurements.
# Mana means the word mana (or oom): "run out of life flasks", "my rage runs out" and "sustained damage" are not mana.
_CONCERNS = {
    "mana": re.compile(r"\bmana\b|\boom\b", re.I),
    "long_fight": re.compile(r"\blong\b[^.]*\b(?:boss|fight)|\bboss fights?\b|\bpinnacle", re.I),
    # A plural "summons" or "my pet" is a companion; "Summon Raging Spirits" is a skill name and "I pet my dog" is not.
    "companion": re.compile(r"\b(?:companions?|minions?|pets|my pet|summons|spectres?|zombies?|skeletons?)\b", re.I),
}
_KEPT_FOCUS = {"gear": "keep_gear", "weapon": "keep_weapon", "companion": "keep_companion"}
_ENEMY_LEVEL_RE = re.compile(r"enemy here is level (\d+)")
# Mana said not to be the problem: "I never run out of mana", "I don't go oom", "mana is fine", "no mana issues".
# "I can't stop running out of mana" and "not sure why I run out of mana" still ask about it.
_NEGATED_MANA = re.compile(
    r"(?:\b(?:never|not|no longer)|n't)\s+(?:(?:really|usually|ever|even|actually|often|seem|seems|tend|tends|to)\s+){0,3}"
    r"(?:run|runs|running|ran|go|goes|going|went)\s+(?:out\s+of\s+mana|oom)\b"
    r"|\b(?:no|zero|not\s+an?|never\s+an?|(?:do|does|did)(?:n't|\s+not)\s+have(?:\s+any)?)\s+(?:mana|oom)\s+(?:problems?|issues?|trouble)\b"
    r"|\b(?:mana|oom)(?:'s|\s+(?:is|are|was|feels?|seems?))\s+(?:fine|ok(?:ay)?|good|great|(?:not|never)\s+(?:a|an|the|my)\s+(?:problem|issue))\b"
    r"|\b(?:mana|oom)\s+(?:isn't|aren't|wasn't)\s+(?:a|an|the|my)\s+(?:problem|issue)\b"
    r"|\bwithout\s+(?:running\s+out\s+of\s+mana|going\s+oom)\b",
    re.I,
)


def concern_focus(concern: str | None, skill: str | None = None) -> set[str]:
    """Topics of the player's question that change what comes first: mana, long fights, companions, and what the player
    keeps (gear, weapon, companion). Keep requests are read the way the intake reads them (`workflows._keeps`, with the
    main skill the player named, `skill`): "I keep dying and need better gear" and "I have no gear, what should I buy?"
    keep nothing, "Keep the bow" keeps the weapon. A companion named only in a keep request is `keep_companion`, not a
    question about companions: "Keep Spear Stab and my companion" keeps it, "Keep Spear Stab, my companions feel weak"
    asks about them. Mana the player says is not the problem ("I never run out of mana") is no mana question."""
    from poe2_mcp.workflows import _keeps

    kept, rest = _keeps(str(concern or ""), " ".join(str(skill or "").split()))
    rest = _NEGATED_MANA.sub(" ", rest.replace("’", "'"))
    return {name for name, rx in _CONCERNS.items() if rx.search(rest)} | {_KEPT_FOCUS[k] for k in kept if k in _KEPT_FOCUS}


def score(row: dict[str, Any], base: dict[str, Any], goal: str | tuple[float, float]) -> float:
    """1000 is the build as it is for `balanced`-like weights; each part is capped so that one number cannot hide the other."""
    dps_weight, ehp_weight = GOALS[goal] if isinstance(goal, str) else goal
    out = 0.0
    if base["dps"] > 0:
        out += dps_weight * min(row["dps"] / base["dps"], 3)
    if base["ehp"] > 0:
        out += ehp_weight * min(row["ehp"] / base["ehp"], 3)
    return out


def _weight(row: dict[str, Any], goal: str) -> float:
    return GOALS[goal][0] * row["damage_pct"] + GOALS[goal][1] * row.get("toughness_pct", 0.0)


def _pct(new: float, old: float) -> float:
    return round(100 * (new / old - 1), 1) if old > 0 else 0.0


def _gain(row: dict[str, Any], base: dict[str, Any], goal: str) -> dict[str, float]:
    return {
        "damage_pct": _pct(row["dps"], base["dps"]),
        "toughness_pct": _pct(row["ehp"], base["ehp"]),
        "score_pct": round(100 * (score(row, base, goal) / score(base, base, goal) - 1), 1) if score(base, base, goal) else 0.0,
    }


# --------------------------------------------------------------------------- gear


def trade_template(text: str) -> str:
    return " ".join(text.lower().replace("(local)", "").split())


def _mod_templates(mod: Any) -> list[tuple[str, float]]:
    """(template, middle roll) per line of a modifier. "Adds 5 to 9" counts as 7, as on the trade site."""
    return [(template, statistics.mean((lo + hi) / 2 for lo, hi in values)) for template, values in mod.stats if values]


def middle_roll(line: str) -> str:
    """"(10-20)% increased" as "15% increased"."""
    def middle(match: re.Match[str]) -> str:
        low, high = float(match.group(1)), float(match.group(2))
        value = (low + high) / 2
        return f"{round(value)}" if low.is_integer() and high.is_integer() else f"{value:.2f}".rstrip("0").rstrip(".")

    return re.sub(r"\((-?\d+(?:\.\d+)?)-(-?\d+(?:\.\d+)?)\)", middle, line)


def _roll_text(mod: Any) -> list[str]:
    return [middle_roll(line) for line in mod.text.split(" / ")]


def _affix_choices(base_name: str, level: int, tiers_below: int = _TIERS_BELOW_BEST) -> list[Any]:
    """One realistic tier of every modifier the base can roll at this character level."""
    data = gear_validation._load_data()
    key = gear_validation._base_key(base_name, data.bases)
    if key is None:
        return []
    ordinary, _ = gear_validation._mods_for_base(key, 0)
    groups: dict[tuple[str, tuple[str, ...]], list[Any]] = {}
    for mod in ordinary:
        if mod.side in ("prefix", "suffix") and mod.level <= max(level, 1):
            groups.setdefault((mod.group, tuple(sorted(mod.templates))), []).append(mod)
    out = []
    for tiers in groups.values():
        tiers.sort(key=lambda m: -m.level)
        # Cheap never means worse than the middle of what drops at this level.
        out.append(tiers[min(tiers_below, len(tiers) - 1) if tiers_below <= _TIERS_BELOW_BEST else min(tiers_below, len(tiers) // 2)])
    return out


def realistic_item(
    item: dict[str, Any], level: int, uncounted: set[str], force: tuple[str, ...] = (), *,
    tiers_below: int = _TIERS_BELOW_BEST, useful: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """The lines a good but purchasable item of the same base would have for this build, or None if it cannot be judged.

    Damage lines PoB2 cannot read (Impale magnitude) stay on the item, so they are never reported as a waste.
    """
    worth = {}
    for w in item.get("weights") or []:
        worth.setdefault(trade_template(w["text"]), (float(w["weight"]), w["id"]))
    if not worth and not force:
        return None
    choices = _affix_choices(item["base_name"], level, tiers_below)
    if not choices:
        return None
    sides = {t: m.side for m in choices for t in m.templates}
    kind = "jewel" if item.get("category") == "jewel" else ""
    useful = dict(zip(("prefix", "suffix"), useful or _USEFUL_MODS.get(kind, _USEFUL_MODS_DEFAULT)))
    room = dict(zip(("prefix", "suffix"), _MOST_MODS.get(kind, (3, 3))))

    keep: list[dict[str, Any]] = []
    taken: set[str] = set()
    for line in item.get("lines") or []:
        if line.get("kind") != "explicit":
            continue
        template, _ = gear_validation._parse_stat(line["text"])
        if _KEEP_RE.search(line["text"]) or line["text"] in uncounted:
            keep.append(line)
            taken.add(template)
            side = sides.get(template, "suffix")
            room[side] -= 1
            useful[side] -= 1
    picks: list[Any] = []
    groups: set[str] = set()

    def value(mod: Any) -> float:
        return sum(worth[t][0] * roll for t, roll in _mod_templates(mod) if t in worth)

    def take(mod: Any) -> None:
        picks.append(mod)
        groups.add(mod.group)
        taken.update(mod.templates)
        room[mod.side] -= 1
        useful[mod.side] -= 1

    for wanted in force:
        fitting = [m for m in choices if wanted in m.templates and m.group not in groups and not (m.templates & taken)]
        if fitting and room[fitting[0].side] > 0:
            take(min(fitting, key=lambda m: len(m.templates)))
    for mod in sorted(choices, key=value, reverse=True):
        if value(mod) > 0 and mod.group not in groups and not (mod.templates & taken) and min(room[mod.side], useful[mod.side]) > 0:
            take(mod)
    if not picks:
        return None
    lines = []
    for mod in picks:
        rolls = dict(_mod_templates(mod))
        for text, (template, _) in zip(_roll_text(mod), mod.stats):
            stat_id, roll = worth.get(template, (0, ""))[1], rolls.get(template)
            lines.append({"text": text, "kind": "explicit", "value": roll, "hashes": [trade_search._hash_of(stat_id)] if stat_id else []})
    return {"keep": keep, "lines": lines}


RESIST_TEMPLATES = {name: f"#% to {name.lower()} resistance" for name in ("Fire", "Cold", "Lightning")}
ATTR_TEMPLATES = {"Str": "# to strength", "Dex": "# to dexterity", "Int": "# to intelligence"}


def _lost(row: dict[str, Any], base: dict[str, Any]) -> tuple[str, ...]:
    """Resistances and attributes that are enough now and would not be with the changed item."""
    out = [t for name, t in RESIST_TEMPLATES.items() if row["resists"][name] < min(RESIST_CAP, base["resists"][name])]
    out += [t for name, t in ATTR_TEMPLATES.items() if (row["unmet"] or {}).get(name, 0) > (base["unmet"] or {}).get(name, 0)]
    return tuple(out)


def gear_upgrades(
    client: PoB2Client, build_id: str, goal: str = "balanced", budget: float | None = None, stage_type: str = "endgame",
    league: str | None = None, *, can_trade: bool = True,
) -> dict[str, Any]:
    """Compare every worn rare with a realistic item for the same slot. The gain shows how weak the worn one is."""
    measured = client.call("trade_weights", build_id=build_id, dps_weight=GOALS[goal][0], ehp_weight=GOALS[goal][1])
    level = int(measured.get("level") or 1)
    uncounted = {i["line"] for i in client.call("audit_unparsed_mods", build_id=build_id)["items"] if damage_coverage.mechanics_of(i["line"])}
    rows: list[dict[str, Any]] = []
    fine: list[str] = []
    skipped: dict[str, str] = {}
    base: dict[str, Any] | None = None
    for item in measured["items"]:
        key = item["key"]
        if key.startswith(("Flask", "Charm")):
            continue
        if item["rarity"] in ("UNIQUE", "RELIC"):
            skipped[key] = f"{item['name']} is a unique. Compare it with rank_uniques_for_slot."
            continue
        force: tuple[str, ...] = ()
        best = None
        for _ in range(3):
            plan = realistic_item(item, level, uncounted, force)
            if plan is None:
                break
            change = {"slot": key, "keep": [line["n"] for line in plan["keep"]], "add": [line["text"] for line in plan["lines"]]}
            res = client.call("measure_changes", build_id=build_id, changes=[change], want_raw=True)
            base, row = res["baseline"], res["results"][0]
            lost = _lost(row, base)
            best = (plan, row, lost)
            if not set(lost) - set(force):
                break
            force = tuple(dict.fromkeys((*force, *lost)))
        if best is None:
            skipped[key] = (
                "Not used by the main skill's weapon set, so it was not measured. Select a skill that uses it and run this again."
                if key.startswith("Weapon") else "PoB2 finds no stat for this slot that helps the build."
            )
            continue
        plan, row, lost = best
        gain = _gain(row, base, goal)
        if gain["score_pct"] < _MIN_GAIN:
            fine.append(key)
            continue
        if lost:
            skipped[key] = "A stronger item would cost resistances or attributes that the build needs. Fix those on another item first."
            continue
        trade = {}
        if can_trade:
            target = {**item, "lines": [x for x in item["lines"] if x["kind"] != "explicit"] + plan["keep"] + plan["lines"]}
            search = trade_search.build_trade_searches({"items": [target], "level": level}, stage_type, level, budget)[key]
            trade["trade_url"] = trade_search.trade_url(search, league)
        rows.append(
            {
                "slot": key,
                "now": f"{item['name']}, {item['base_name']}".strip(", "),
                "look_for": [line["text"] for line in plan["lines"]],
                "keep_if_possible": [line["text"] for line in plan["keep"]],
                **gain,
                **trade,
                "_raw": row.get("raw"),
            }
        )
    rows.sort(key=lambda r: -r["score_pct"])
    return {"baseline": base, "upgrades": rows, "already_fine": fine, "not_checked": skipped}


# --------------------------------------------------------------------------- anoint


_RARE_ONLY_RE = re.compile(r"\b(?:Rare or Unique|Unique or Rare|Rare|Unique) (?:Enemies|Monsters|Enemy)\b", re.I)


def anoint_upgrades(client: PoB2Client, conn: sqlite3.Connection, build_id: str, goal: str = "balanced", top: int = 5) -> dict[str, Any]:
    """Measure every passive an amulet can be anointed with."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    amulet = (stats.get("equipment") or {}).get("Amulet")
    if not amulet:
        return {"upgrades": [], "note": "No amulet is equipped, so there is nothing to anoint."}
    taken = set(stats["character"].get("allocated_node_ids") or [])
    options = [
        r for r in conn.execute("SELECT id, name, stats_json, anoint_recipe_json FROM passives WHERE anoint_recipe_json NOT IN ('', '[]')")
        if r["id"] not in taken
    ]
    res = client.call(
        "measure_changes", build_id=build_id,
        changes=[{"slot": "Amulet", "strip_anoint": True, "nodes": [r["id"]]} for r in options],
    )  # fmt: skip
    base = res["baseline"]
    ranked = sorted(zip(options, res["results"]), key=lambda pair: -score(pair[1], base, goal))
    now = next((m for m in amulet.get("mods") or [] if str(m).startswith("Allocates ")), None)
    now = str(now)[10:] if now else None
    old = now and conn.execute("SELECT stats_json FROM passives WHERE name = ? LIMIT 1", (now,)).fetchone()
    rows = []
    for r, row in ranked[:top]:
        gain = _gain(row, base, goal)
        if gain["score_pct"] >= 1:
            gives = json.loads(r["stats_json"])
            entry = {"anoint": r["name"], "oils": json.loads(r["anoint_recipe_json"]), "gives": gives, **gain, "_node": r["id"]}
            if old:
                entry["now"] = now
                entry["loses"] = json.loads(old["stats_json"])
            if any(_RARE_ONLY_RE.search(str(s)) for s in gives):
                entry["only_against"] = (
                    "Some of this works only against Rare or Unique enemies. The gain is measured against the enemy set "
                    "in the configuration, so it is smaller while clearing packs of normal and magic monsters."
                )
            rows.append(entry)
    return {
        "now": now,
        "tested": len(options),
        "upgrades": rows,
        **({"note": f"Each anoint replaces {now}: `loses` is what it gives now. A gain counts only what PoB2 measures, so check that nothing in `loses` matters more (Herald or minion damage that shows as 0, for example)."} if old else {}),
    }


# --------------------------------------------------------------------------- everything together


def _damage_groups(stats: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in stats["skills"] if g.get("enabled", True) and (g.get("gems") or [{}])[0].get("gem_id")]


def find_impale_combo(client: PoB2Client, build_id: str) -> dict[str, Any] | None:
    """The Impale combo of the build's main skill, measured with the versions and weapon sets the build uses.

    With the main skill as the extractor, the best thrower is paired with it; with the main skill as the thrower, the best
    extractor. Other pairs come back only in `alternatives`. `available` is False, with a `reason`, when the main skill's
    pair cannot be estimated; the main skill is never swapped for another one. None when nothing in the build is part of
    an Impale combo."""
    audit = client.call("audit_unparsed_mods", build_id=build_id)
    impaling = list(dict.fromkeys(g["group_index"] for g in audit["gems"] if impale._INFLICTS_RE.search(g["line"])))
    stats = client.call("get_stats", build_id=build_id)["stats"]
    groups = {g["index"]: g for g in _damage_groups(stats)}
    main_group = next((g for g in stats["skills"] if g.get("is_main")), None)
    main = main_group["index"] if main_group else None
    main_name = _first_active(main_group) or "the main skill"
    others = sorted((i for i in groups if i not in impaling), key=lambda i: i != main)[:4]
    throwers = sorted((i for i in impaling if i in groups), key=lambda i: i != main)[:3]
    if not throwers:
        if main in groups:
            selected = groups[main]["gems"][0].get("stat_set_index")
            needs = [
                g["line"] for g in audit["gems"]
                if g["group_index"] == main and g["gem_name"] == main_name and impale.NEEDS_IMPALED_RE.search(g["line"])
                and (not g.get("stat_sets") or any(st.get("index") == selected for st in g["stat_sets"]))
            ]  # fmt: skip
            if needs:
                return {
                    "available": False, "main_skill": main_name, "alternatives": [],
                    "reason": f"Nothing in the build inflicts Impale, but {main_name} needs Impaled targets ({needs[0].splitlines()[0]}). "
                    "PoB2 measures it as if they were always there.",
                }  # fmt: skip
        return None

    def run(a: int, b: int) -> dict[str, Any]:
        try:
            res = impale.estimate_impale_combo(client, build_id, a, b, compare_versions=False)
        except (ValueError, RuntimeError) as exc:
            return {"impale_group": a, "extract_group": b, "unavailable": str(exc)}
        row = {"impale_skill": res["impale_skill"], "extract_skill": res["extract_skill"], "extract_version": res["extract_version"]}
        if not res["cases"]:
            return {"impale_group": a, "extract_group": b, **row, "unavailable": res["numbers_withheld"]}
        args = {
            "impale_group": a, "extract_group": b,
            "impale_weapon_set": res["weapon_sets"][0]["weapon_set"], "extract_weapon_set": res["weapon_sets"][1]["weapon_set"],
            "impale_stat_set": res["impale_stat_set"]["index"], "extract_stat_set": res["extract_stat_set"]["index"],
        }  # fmt: skip
        return {
            "args": args, "total": res["cases"]["one_use"]["total"], **row,
            "whole_stack_total": res["cases"]["whole_stack"]["total"], "requirements": res["requirements"], "unknowns": res["unknowns"],
        }  # fmt: skip

    if main in throwers:
        primary = [(main, b) for b in others]
    elif main in groups:
        primary = [(a, main) for a in throwers]
    else:
        primary = []
    tried = [run(a, b) for a, b in primary]
    rest = [run(a, b) for a in throwers for b in others if (a, b) not in primary]
    # Two copies of the same skill give the same pair twice: list it once.
    seen: set[tuple[Any, ...]] = set()
    alternatives = [
        r for r in sorted((r for r in rest if "args" in r), key=lambda r: -r["total"])
        if not ((key := (r["impale_skill"], r["extract_version"], r["total"], r["whole_stack_total"])) in seen or seen.add(key))
    ][:3]
    for r in alternatives:
        r["note"] = f"Does not use {main_name} the way the build does. Show it only as a named alternative."
    working = [r for r in tried if "args" in r]
    if not working:
        reasons = list(dict.fromkeys(r["unavailable"] for r in tried))
        return {
            "available": False, "main_skill": main_name, "alternatives": alternatives,
            "reason": " ".join(reasons) if reasons else f"{main_name} is not part of an Impale combo in this build.",
        }  # fmt: skip
    best = max(working, key=lambda r: r["total"])
    if len(working) > 1:
        best["chosen_by"] = f"the most damage per combo among the {len(working)} pairs that use {main_name}"
    return {"available": True, "main_skill": main_name, **best, "alternatives": alternatives}


def _remeasure_impale(client: PoB2Client, build_id: str, combo: dict[str, Any], rows: list[dict[str, Any]], apply: Any) -> None:
    """Replace PoB2's damage gain, which leaves Impale out, with the gain of the whole combo."""
    for row in rows:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            apply(work, row)
            cases = impale.estimate_impale_combo(client, work, **combo["args"], compare_versions=False)["cases"]
            if not cases:
                raise ValueError("no supported estimate")
            row["damage_pct"] = _pct(cases["one_use"]["total"], combo["total"])
            row["damage_includes"] = "Impale"
        except (ValueError, RuntimeError):
            row["damage_includes"] = "not Impale"
        finally:
            client.call("delete_session", build_id=work)


def _impale_report(combo: dict[str, Any]) -> dict[str, Any]:
    """What find_upgrades says about the combo it used, or why it used none."""
    keep = ("available", "main_skill", "reason", "impale_skill", "extract_skill", "extract_version", "args", "total", "whole_stack_total", "requirements", "unknowns", "chosen_by")
    return {k: combo[k] for k in keep if k in combo} | {"alternatives": combo.get("alternatives") or []}


def mana_use(stats: dict[str, Any]) -> tuple[float, float, float, float]:
    """(mana per use, uses per second, mana coming back per second, mana pool) of the main skill."""
    offence, defence = stats["offense"], stats["defense"]
    income = sum(float(defence.get(k) or 0) for k in ("mana_regen", "mana_leech_rate"))
    return float(offence.get("mana_cost") or 0), float(offence.get("speed") or 0), income, float(defence.get("mana_unreserved") or 0)


def supports_expected(level: int) -> int:
    """Supports the main skill should have by this level: sockets are easy to add from about level 40."""
    return 4 if level >= 65 else 3 if level >= 40 else 0


def mana_spend(stats: dict[str, Any]) -> float:
    """Mana per second the main skill spends used back to back. A channelled skill pays as it is held, on top of (or
    instead of) a cost per use."""
    cost, rate, _, _ = mana_use(stats)
    offence = stats["offense"]
    source = float((offence.get("trigger") or {}).get("source_mana_per_s") or 0)  # the player pays for the skill that sets a trigger off
    return cost * rate + float(offence.get("mana_cost_while_channelling") or offence.get("mana_cost_per_s") or 0) + source


def runs_dry(stats: dict[str, Any]) -> bool:
    _, _, income, pool = mana_use(stats)
    spend = mana_spend(stats)
    # In the campaign packs die in a few uses and a mana flask covers the rest.
    return int(stats["character"].get("level") or 1) >= 45 and spend > 0 and income < 0.6 * spend and pool / (spend - income) < 15


def _seconds(t: float) -> str:
    """A time as precise as the measurement that gives it: tenths below 10 s ("3.7 seconds"), whole seconds above, never
    "1 seconds" or "0 seconds"."""
    if t < 1:
        return "under a second"
    shown = f"{t:.1f}".rstrip("0").rstrip(".") if t < 10 else str(round(t))
    return "1 second" if shown == "1" else f"{shown} seconds"


def _cost_words(m: dict[str, Any]) -> str:
    """What the skill spends, from `support_review._metrics`: a cost per use, or per second for a channelled skill whose
    cost per use reads 0."""
    per_use, spent = float(m.get("mana_per_use") or 0), float(m.get("mana_spent_per_s") or 0)
    return f"one use costs {per_use:g}" if per_use > 0 or spent <= 0 else f"holding it costs {spent:g} mana per second"


def _lasts(m: dict[str, Any], fight: float | None = None) -> str:
    """How long a full pool lasts, without claiming unlimited mana when the income is leech, which stops between hits."""
    if m.get("seconds_to_empty") is not None:
        return f"a full pool lasts about {_seconds(m['seconds_to_empty'])}"
    span = f" over {fight:g} s" if fight else ""
    leech = float(m.get("mana_leech_per_s") or 0)
    if leech > 0:
        return (f"the pool holds{span} only while hits keep landing: {leech:g} of {float(m.get('mana_back_per_s') or 0):g} mana "
                "per second back is leech, which stops when you stop hitting")
    return f"the mana does not run out{span}"


def fix_first(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, stage_type: str | None = None, review: dict[str, Any] | None = None,
    *, equipment_checked: bool = False, keep_gear: bool = False, skill_held: bool = False, mana_first: bool = False,
) -> list[dict[str, str]]:
    """Problems and unused things that cost nothing or little to fix. These come before any purchase.

    `review` is a `support_review.review_supports` result for the same build: when it finds the skill runs dry against a
    boss, its measured equal-socket swap replaces the general mana advice. `keep_gear` leaves out empty gear slots and
    the anoint. `skill_held`: the measured skill is not the one to improve, so nothing about its mana or supports is said.
    `mana_first`: the player asked about mana, so the mana fix comes first, in the same order as the advice. A skill whose
    mana PoB2 cannot read (a crossbow shot that copies its Load skill's cost, a totem or ballista) gets no mana claim.

    An import whose items did not load or whose main hand was inferred (unless `equipment_checked`), or whose passives
    did not load, gets only what to check and gems that left the game: its attributes, resistances, Spirit and gem
    levels are not the character's, so no fix is read from them."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    char, defence = stats["character"], stats["defense"]
    level = int(char.get("level") or 1)
    out: list[dict[str, str]] = []

    def add(what: str, why: str) -> None:
        out.append({"fix": what, "why": why})

    def retired(gems: list[dict[str, Any]]) -> None:
        for g in gems:
            row = conn.execute("SELECT availability FROM gems WHERE LOWER(name) = ? ORDER BY availability = 'retired_or_unavailable' LIMIT 1", (str(g.get("name") or "").lower(),)).fetchone()
            if row and row["availability"] == "retired_or_unavailable":
                add(f"Plan to replace {g['name']}.", "It is no longer in the current game: a character from an older league can keep it, but it cannot be found again and may not work as it did. Guides should not use it.")

    origin_all = BUILD_ORIGIN.get(build_id, {})
    lost = int(origin_all.get("passives_not_loaded") or 0)
    gear_gap = not equipment_checked and bool(origin_all.get("missing_items") or origin_all.get("check_weapon_sets"))
    if gear_gap or lost:
        if gear_gap:
            add("Compare the equipped items and weapon sets with the game before changing anything.",
                "Items did not load or a main hand was inferred, so attributes, resistances, Spirit, gem levels and damage here are not the character's.")
        if lost:
            add(f"{lost} passive{'' if lost == 1 else 's'} the character has in the game did not load, so this tree is incomplete.",
                "Ask the player to check the tree in game and refresh the character. No passive, attribute, Spirit or gear advice is given until then.")
        for group in _damage_groups(stats):
            retired(group["gems"])
        return out

    for w in stats.get("warnings") or []:
        if "Unmet" in w:
            add(w, "What needs it does not work until this is met. Raise the attribute, or use a lower level of the gem named.")
    for line in damage_coverage.for_build(client, build_id).get("counted_but_has_no_effect") or []:
        add(line, "PoB2's damage number counts it anyway, so the real damage is lower until this is fixed.")
    if (spirit := defence.get("spirit_unreserved")) is not None and spirit < 0:
        users = sorted(
            ((_first_active(g) or g.get("label") or "?", float(g["spirit_reserved"]))
             for g in stats.get("skills") or [] if g.get("enabled", True) and g.get("spirit_reserved") and g.get("gems")),
            key=lambda u: -u[1],
        )  # fmt: skip
        listed = ", ".join(f"{n} {v:.0f}" for n, v in users)
        quests = defence.get("spirit_from_quests")
        add(
            f"The skills that use Spirit need {-spirit:.0f} more than the character has" + (f" ({listed})." if listed else "."),
            "Verify the active buffs and quest rewards. If the deficit remains, reduce reservations or check how much Spirit the gear needs to supply."
            + (" The quest Spirit rewards are already counted here." if quests else
               " On an imported character, first check that the quest Spirit rewards are counted."),
        )
    offence = stats["offense"]
    cost, rate, income, pool = mana_use(stats)
    spend = mana_spend(stats)
    mana_at = len(out)
    if skill_held:
        pass  # the mana of a skill the player does not use is not their problem
    elif mana_cost_unknown(stats) or support_review.placement_cost_unknown(stats) or (review or {}).get("cost_unknown"):
        pass  # a cost PoB2 cannot read is no measurement: no "runs out of mana" claim from it
    elif review and review.get("starved") and (cur := review.get("current") or {}).get("mana_spent_per_s") is not None:
        add(
            f"{review.get('skill') or 'The main skill'} runs out of mana against a {str(review.get('enemy') or 'boss').lower()}: {_cost_words(cur)}, "
            f"{cur.get('mana_back_per_s') or 0:g} mana per second comes back, and a full pool lasts {_seconds(cur.get('seconds_to_empty') or 0)}.",
            (review.get("fix") or "") + (
                "" if review.get("superior") else
                " Look for mana regeneration or mana cost reduction on gear and passives, or a mana flask."
            ),
        )
    elif runs_dry(stats):
        add(
            f"{offence.get('main_skill_name') or 'The main skill'} runs out of mana when used back to back: "
            + (f"holding it costs {spend:.0f} per second" if not cost
               else f"one use costs {cost:.0f} and holding it drains more, {spend:.0f} per second in all" if spend > cost * rate + 1e-6
               else f"one use costs {cost:.0f}")
            + f", and {income:.0f} mana per second comes back.",
            f"A full pool of {pool:.0f} lasts {_seconds(pool / (spend - income))}. "
            + (f"After that it can be used {income / cost:.1f} times per second instead of {rate:.1f}, " if cost and spend <= cost * rate + 1e-6 else "After that it can only be kept up part of the time, ")
            + f"since recovery covers about {100 * income / spend:.0f}% of nonstop spending before flasks. Test a lower gem level, a cheaper support, mana leech or mana regeneration.",
        )
    if mana_first and len(out) > mana_at:
        out.insert(0, out.pop(mana_at))  # the answer to the player's mana question comes first, as in the advice
    target = RESIST_CAP if level >= 60 else 60 if level >= 45 else 0
    low = [f"{n} {defence[k]:.0f}%" for n, k in (("Fire", "fire_res"), ("Cold", "cold_res"), ("Lightning", "lightning_res")) if defence.get(k) is not None and defence[k] < target]
    if low:
        add(f"Raise resistances to {target}%: {', '.join(low)}.", "Low resistances are the most common cause of sudden deaths.")
    # A guide stage has its own targets (a pinnacle stage needs more than its level alone says), so the two messages agree.
    stage = feel_audit.resolve_stage_type(stage_type or ("campaign_early" if level < 34 else "campaign_late" if level < 65 else "early_maps" if level < 85 else "endgame"), level)
    hits = {kind: defence.get(f"{kind}_max_hit") for kind in ("phys", "fire", "cold", "lightning")}
    weakest = min((float(v) for v in hits.values() if v), default=0.0)  # None is immune
    least = feel_audit.STAGE_TARGETS[stage]["max_hit_floor"]
    if 0 < weakest < least:
        add(
            f"Check one-hit survival. The lowest measured hit limit is {weakest:,.0f}. The {stage.replace('_', ' ')} benchmark is {least:,.0f}.",
            "Check the weakest hit type after each change. Average toughness can improve while one hit limit falls.",
        )
    for free in [] if keep_gear else stats.get("unused_slots") or []:
        if "anoint" in free and level < _ANOINT_LEVEL:
            continue
        add(f"Use what is empty: {free}.", "An empty slot is the cheapest upgrade there is.")
    left = optimizer.MAX_ASCENDANCY_POINTS - int(char.get("ascendancy_points_used") or 0)
    if level >= 75 and left > 0:
        add(f"{left} ascendancy points are not used.", "Ascendancy passives are stronger than normal ones. The Trials give the points.")
    spare = progression_validation.usual_passive_points(level) - int(char.get("passive_points_used") or 0)
    if level >= 30 and spare >= 5:
        add(f"About {spare} passive points are not used.", "This assumes every campaign quest is done. Some quests give passive points.")
    low_gems: list[str] = []
    for group in _damage_groups(stats):
        gems = group["gems"]
        if skill_held and group.get("is_main"):
            retired(gems)  # the measured skill is not the one to improve: no support or gem-level fix for it
            continue
        supports = [g for g in gems if g.get("support") and g.get("name")]
        skill_gem = next((g for g in gems if not g.get("support") and g.get("name")), None)
        if skill_gem is None:
            continue
        name = skill_gem["name"]
        # Only as high as the character's Strength, Dexterity and Intelligence allow.
        best = progression_validation.best_gem_level_within(name, level, stats.get("attributes") or {})
        have = int(skill_gem.get("level") or 0)
        if best and have and min(best, 20) - have >= (1 if group.get("is_main") else 3):
            low_gems.append(f"{name} {have} to {min(best, 20)}")
        for g in supports:
            if g.get("not_applied") and g.get("enabled", True):
                if mate := optimizer.family_blocked(conn, g["name"], gems):
                    add(
                        f"{g['name']} does nothing on {name}: it is the same kind of support as {mate}, and only one of a kind works on a skill.",
                        "Keep whichever of the two measures higher and put another support in the other socket. See `supports`.",
                    )
                else:
                    add(f"{g['name']} does nothing on {name}.", "The support does not fit this skill, so it takes a socket for nothing. See `supports` for one that fits.")
        supports = [g for g in supports if not g.get("not_applied")]
        if group.get("is_main"):
            for why in optimizer._support_conflicts(client, conn, build_id, [name], [g["name"] for g in supports]).values():
                add(why, "Replace it with another support (optimize_supports leaves it out).")
        if group.get("is_main") and len(supports) < supports_expected(level):
            add(f"{name} has only {len(supports)} supports; by this level it can take {supports_expected(level)}.", "Every free support socket of the main skill is lost damage. See `supports`.")
        retired(gems)
    if low_gems:
        add(f"Raise gem levels: {', '.join(low_gems)}.", "The character's level and attributes already allow it, and uncut gems are cheap.")
    return out


def support_upgrades(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, group: dict[str, Any], level: int, combo: dict[str, Any] | None,
    max_mana_cost: float | None = None,
) -> list[dict[str, Any]]:
    """The best supports to add to, or swap into, one skill. With an Impale combo the whole combo is measured.
    `max_mana_cost`: leave out supports that make a use cost more, for a skill that already runs out of mana.
    A support is only added to a free socket the skill can have at this level; otherwise it is measured as a swap."""
    profile = None if level >= 65 else _campaign_profile(level)
    have = sum(1 for g in group.get("gems") or [] if g.get("support") and g.get("name"))
    found = optimizer.optimize_supports(
        client, conn, build_id, group_index=group["index"], top_n=8, progression_profile=profile, full_dps=False,
        max_mana_cost=max_mana_cost, support_sockets=skill_sources.support_room(group, support_review.support_sockets(level, 0), have),
    )
    # The same damage baseline as gear and passives (every skill ticked for Full DPS together, the main one scaled by the
    # share of a fight its mana lasts), so their percentages compare. Each support's gain is scaled the same way.
    dps = float(client.call("measure_changes", build_id=build_id, changes=[])["baseline"]["dps"] or 0) or float(found.get("baseline", {}).get("combined_dps") or 0)
    base = found.get("baseline", {})

    def kept_up(row: dict[str, Any]) -> float:
        # Measured by PoB2 for each candidate with its own use rate, cost and mana income (`_tc_mana_share`).
        return float(row["kept_up_dps"]) if row.get("kept_up_dps") is not None else float(row.get("combined_dps") or 0)

    lineage = {r[0].lower() for r in conn.execute("SELECT name FROM gems WHERE is_lineage = 1")}
    rows = []
    for r in found.get("top_supports") or []:
        gain = kept_up(r) - kept_up(base) if base.get("combined_dps") is not None and r.get("combined_dps") is not None else float(r.get("delta_combined_dps") or 0)
        row = {"skill": _first_active(group), "support": r["name"], "replaces": r.get("replaces"), "damage_pct": round(100 * gain / dps, 1) if dps else 0.0}
        if r["name"].lower() in lineage:
            row["cost"] = "a lineage support: a rare drop, often expensive"
        if r.get("warning"):
            row["warning"] = r["warning"]
        rows.append(row)
    if combo:
        _remeasure_impale(client, build_id, combo, rows[:5], lambda work, row: _apply_support(client, work, group["index"], row))
        rows = rows[:5]
    rows = sorted((r for r in rows if r["damage_pct"] >= 1), key=lambda r: -r["damage_pct"])
    # Longshot I next to Longshot II only confuses: the weaker grade of the same support is left out.
    families: set[str] = set()
    rows = [r for r in rows if not ((family := re.sub(r" [IVX]+$", "", r["support"])) in families or families.add(family))]
    # A player can act on a normal support today, so those come before the rare ones.
    return sorted(rows, key=lambda r: ("cost" in r, -r["damage_pct"]))


def _apply_support(client: PoB2Client, build_id: str, index: int, row: dict[str, Any]) -> None:
    group = next(g for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g["index"] == index)
    gems = [{k: v for k, v in g.items() if k in _GEM_FIELDS and v is not None} for g in group["gems"] if not (g.get("support") and g.get("name") == row["replaces"])]
    client.call(
        "set_skill_group", build_id=build_id, group_index=index, gems=[*gems, {"name": row["support"]}], label=group.get("label") or "",
        set_as_main=bool(group.get("is_main")), include_in_full_dps=bool(group.get("include_in_full_dps")), main_active_skill=group.get("main_active_skill") or 1,
    )  # fmt: skip


def verify_support_rows(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, group: dict[str, Any], rows: list[dict[str, Any]], limit: int = _SUPPORTS_CHECKED,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Apply each of the first ranked support changes to a copy and keep only what changes nothing else.

    A change that moves the level, passive points, gear, another skill or a gem level, or leaves Spirit or mana
    reservations unpaid, is dropped (returned second, with why). One that leaves an attribute short keeps a `needs`
    entry and a warning, and is never the headline. A support whose effect PoB2 measures at fixed charges or leaves
    out (Perpetual Charge, triggers) gets `uncertain`; one that shrinks the skill's area says so (`area_radius_m`). Rows
    past `limit` are not offered. With no rows nothing is copied; when PoB2 cannot re-set the group unchanged on a copy,
    every row is returned as not offered, with the reason."""
    if not rows:
        return [], []
    base = client.call("get_stats", build_id=build_id)["stats"]
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    now = next((g for g in base["skills"] if g["index"] == group["index"]), None)

    def apply(row: dict[str, Any] | None) -> dict[str, Any]:
        # In place, so the other supports keep their sockets, levels and order. None re-sets the group unchanged.
        gems = [support_review._entry(g) for g in now["gems"]]
        if row:
            at = next((i for i, g in enumerate(now["gems"]) if g.get("support") and g.get("name") == row.get("replaces")), None) if row.get("replaces") else None
            if row.get("replaces") and at is None:
                raise ValueError(f"{row['replaces']} is not in the group")
            if at is None:
                gems.append({"name": row["support"]})
            else:
                gems[at] = {"name": row["support"]}
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            return client.call(
                "set_skill_group", build_id=work, group_index=group["index"], gems=gems, label=now.get("label") or "",
                set_as_main=bool(now.get("is_main")), include_in_full_dps=bool(now.get("include_in_full_dps")),
                main_active_skill=now.get("main_active_skill") or 1, **({"slot": now["slot"]} if now.get("slot") else {}),
            )["stats"]  # fmt: skip
        finally:
            client.call("delete_session", build_id=work)

    try:
        control = support_review.check_change(base, apply(None), group_index=group["index"]) if now else {"problems": ["the group is gone"]}
    except (KeyError, RuntimeError, ValueError, StopIteration) as exc:
        # PoB2 refuses the link as it is (a gem it does not recognise): no change to it can be checked, so none is offered.
        why = (f"Could not be checked on a copy: PoB2 could not re-set this skill's group unchanged ({support_review._short(exc)}). "
               "Test it in game.")
        return [], [{"support": r["support"], "replaces": r.get("replaces"), "why": why} for r in rows[:limit]]
    if control["problems"]:
        # Re-setting the group as it is already changes the build (a skill granted by an item can move groups), so a
        # copy cannot show what a support change does. The rows stay, marked, and are never the headline.
        why = "Could not be checked on a copy: re-setting this skill's group unchanged already " + "; ".join(control["problems"][:2]) + ". Test it in game."
        for row in rows[:limit]:
            row["unchecked"] = True
            row["warning"] = " ".join([*([row["warning"]] if row.get("warning") else []), why])
        return rows[:limit], []
    for row in rows[:limit]:
        if row["support"].casefold().startswith("minion pact "):
            dropped.append({"support": row["support"], "replaces": row.get("replaces"),
                            "why": "The bonus requires a nearby minion with enough Life to drain on every use. PoB2 cannot verify that supply."})
            continue
        try:
            after = apply(row)
        except (KeyError, RuntimeError, ValueError, StopIteration) as exc:
            dropped.append({"support": row["support"], "replaces": row.get("replaces"), "why": f"could not be applied on a copy: {support_review._short(exc)}"})
            continue
        check = support_review.check_change(base, after, group_index=group["index"], removed=row.get("replaces"), added=row["support"])
        if check["problems"]:
            dropped.append({"support": row["support"], "replaces": row.get("replaces"), "why": "; ".join(check["problems"])})
            continue
        notes = []
        if check["new_warnings"]:
            row["new_warnings"] = check["new_warnings"]
            notes.append("Also new on the copy: " + " ".join(check["new_warnings"]))
        r_before, r_after = (float((s.get("offense") or {}).get("aoe_radius_m") or 0) for s in (base, after))
        if r_before > 0 and 0 < r_after < 0.95 * r_before:
            # A smaller area is a cost PoB2's single-target number does not show: it hits fewer enemies in packs.
            row["area_radius_m"] = {"before": round(r_before, 1), "after": round(r_after, 1)}
            notes.append(f"Area radius falls from {r_before:.1f} to {r_after:.1f} m on the copy, so it hits fewer enemies in packs.")
        elif r_before <= 0 and (cut := _area_cut(conn, row["support"], row.get("replaces"))):
            # PoB2 gives this skill no radius, so the copy cannot show the smaller area: the gems' own stats can.
            row["area_change"] = cut
            notes.append(cut["note"])
        if check["needs"]:
            row["needs"] = check["needs"]
            notes.append("Needs " + ", ".join(f"{v['need'] - v['have']} more {a} ({v['have']} of {v['need']})" for a, v in check["needs"].items())
                         + " after the change, so it does not work as measured until that is fixed.")
        for name, verb in ((row.get("replaces"), "Removes"), (row["support"], "Adds")):
            if name and (note := support_review.support_effect_note(conn, name)):
                row["uncertain"] = True
                if verb == "Removes":
                    row["removes_uncertain"] = True
                notes.append(f"{verb} {name}: {note}")
        if notes:
            row["warning"] = " ".join([*([row["warning"]] if row.get("warning") else []), *notes])
        row["checked_on_copy"] = True
        kept.append(row)
    return kept, dropped


_AREA_STAT = re.compile(r"^(\w*?)area_of_effect_\+%(_final)? = (-?\d+)$", re.M)


def _area_cut(conn: sqlite3.Connection, added: str, removed: str | None = None) -> dict[str, Any] | None:
    """The area a support change gives up, from the gems' own stats: the added support's unconditional "less area"
    (a final negative area stat, such as 50% less for a concentrated area), or the removed support's increased area.
    A stat that only applies per something, for one part of a skill or to minions or curses is not counted. None when
    neither changes the area."""

    def area(name: str | None, final: bool) -> int:
        if not name:
            return 0
        row = conn.execute("SELECT stats_text FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' LIMIT 1", (name.lower(),)).fetchone()
        total = 0
        for prefix, is_final, value in _AREA_STAT.findall(str(row[0] if row else "") or ""):
            if bool(is_final) == final and not re.search(r"per_|for_|from_|each|minion|curse|echo|aftershock|fissure|splinter|cascade|next_skill", prefix):
                total += int(value)
        return total

    less, more = area(added, True), area(removed, False)
    parts = ([f"{added} makes the area {-less}% smaller"] if less < 0 else []) + ([f"removing {removed} gives up {more}% increased area"] if more > 0 else [])
    if not parts:
        return None
    note = (" and ".join(parts) + " (from the gems' own stats). PoB2 shows no area radius for this skill, so the damage gain does not count it: "
            "it hits fewer enemies in packs.")
    return {"less_area_pct": -less if less < 0 else 0, "lost_increased_area_pct": max(more, 0), "note": note[0].upper() + note[1:]}


def _first_active(group: dict[str, Any] | None) -> str:
    return next((str(g.get("name")) for g in (group or {}).get("gems") or [] if not g.get("support") and g.get("name")), "")


def _skill_key(name: str) -> str:
    return re.sub(r"^(?:companion|minion|summon|spectre)\s*:\s*", "", " ".join(str(name).split()), flags=re.I).lower()


def is_minion_skill(conn: sqlite3.Connection, name: str) -> bool:
    if re.match(r"^(?:companion|spectre)\s*:", str(name), re.I):
        return True
    row = conn.execute("SELECT tags_json, skill_types_json FROM gems WHERE LOWER(name) = ? LIMIT 1", (str(name).lower(),)).fetchone()
    return bool(row) and bool(re.search(r"minion|companion", f"{row[0]} {row[1]}", re.I))


def _actives(group: dict[str, Any] | None) -> list[str]:
    return [str(g.get("name")) for g in (group or {}).get("gems") or [] if not g.get("support") and g.get("name")]


def _matched_active(group: dict[str, Any] | None, shown: str) -> str:
    """The active gem in `group` that PoB2 is measuring: exact or verified proxy match for `shown`, or `main_active_skill`
    when PoB2 reports no skill name. Mere membership in a multi-skill group never matches."""
    actives = _actives(group)
    if not actives:
        return ""
    if shown:
        return (next((a for a in actives if _skill_key(a) == _skill_key(shown)), None)
                or next((a for a in actives if support_review.shows_skill(a, shown)), ""))
    chosen = int((group or {}).get("main_active_skill") or 1)
    return actives[chosen - 1] if 1 <= chosen <= len(actives) else actives[0]


def _gem_types(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT tags_json, skill_types_json FROM gems WHERE LOWER(name) = ? LIMIT 1", (str(name).lower(),)).fetchone()
    return f"{row[0]} {row[1]}" if row else ""


def _is_trigger(conn: sqlite3.Connection, name: str) -> bool:
    """A meta skill that casts another one for the player (Cast on Charm Use, Cast on Freeze)."""
    return bool(re.match(r"^(?:cast|trigger)\b", str(name), re.I)) or bool(re.search(r'"(?:Triggers|trigger)"', _gem_types(conn, name)))


_NOT_A_MAIN_SKILL = re.compile(r'"(?:Buff|Persistent|Travel|Herald|Meta|Banner|Warcry|ActiveBlock|Mark|AppliesCurse)"')


def _deals_damage(conn: sqlite3.Connection, name: str) -> bool:
    """A skill that can be the main damage skill: it deals damage and is not a buff, movement, banner, block or minion."""
    types = _gem_types(conn, name)
    return '"Damage"' in types and not _NOT_A_MAIN_SKILL.search(types) and not is_minion_skill(conn, name)


def _is_minion_shown(conn: sqlite3.Connection, groups: list[dict[str, Any]], shown: str, active: str = "") -> bool:
    """Whether the measured skill is a companion or minion. PoB2 names a companion without its "Companion:" prefix, so
    the gem of the same name in the build counts too."""
    names = {n for n in (shown, active) if n} | {n for g in groups for n in _actives(g) if _skill_key(n) == _skill_key(shown)}
    return any(is_minion_skill(conn, n) for n in names)


def _empty_gear(stats: dict[str, Any]) -> list[str]:
    return [s.split(":")[0] for s in stats.get("unused_slots") or [] if (m := _EMPTY_ITEM_SLOT.match(s)) and m.group(2) == "empty"]


_STAGE_LEVEL_RE = re.compile(r"\b(?:L|Lv|Lvl|Level)\.?\s?(\d{1,3})\b", re.I)
_STAGE_SETS = (("tree_spec", "passive tree"), ("skill_set", "skill set"), ("item_set", "item set"))
_MAX_STAGE_XML = 10 * 1024 * 1024


def _and(names: list[str]) -> str:
    """"A", "A and B", "A, B and C"."""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1] if names else ""


def _stage_title(title: str | None) -> str:
    """A stage title as the player sees it: loadout markers such as "{5}" taken out, spaces collapsed, at most 80 characters."""
    text = " ".join(re.sub(r"\{[A-Za-z0-9,]*\}", " ", str(title or "")).split())
    return text if len(text) <= 80 else text[:77] + "..."


def stage_for_level(xml: str, level: int) -> dict[str, Any] | None:
    """The stage of a PoB2 file for a character level: the passive tree whose title names that level ("5. L80 - Early
    mapping"), with the skill and item sets linked to it, or the closest stage below it (`exact` False). The file's
    loaded stage comes as `loaded`; `to_switch` names the stage's sets ("tree_spec", "skill_set", "item_set") the file
    does not have selected, each checked on its own, so an empty list means the stage is already loaded. None for a file
    without levelled stages, or one that cannot be read safely.

    Only stage titles and set numbers are read, through the same reader that strips personal data from build files; a
    title that looks like personal data is never named. A DTD or entity declaration is refused."""
    from xml.etree import ElementTree as ET

    from poe2_mcp import gameplay_sources

    if not xml or len(xml) > _MAX_STAGE_XML or re.search(r"<!(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST)", xml, re.I):
        return None
    try:
        meta = gameplay_sources.describe_build(ET.fromstring(xml))
    except Exception:  # noqa: BLE001 - an unreadable file names no stage
        return None
    hidden = getattr(gameplay_sources, "_HIDDEN", None)
    links = meta["loadouts"]["linked"]
    active = {"tree_spec": meta["tree"]["active_spec"], "skill_set": meta["skills"]["active_skill_set"], "item_set": meta["gear"]["active_item_set"]}
    stages = []
    for spec in meta["tree"]["specs"]:
        title = spec.get("title")
        if not title or title == hidden or not (m := _STAGE_LEVEL_RE.search(_stage_title(title))):
            continue
        linked = [lo for lo in links if lo["link_id"] in spec["link_ids"]]
        same = _stage_title(title).casefold()
        # Keep the skills and gear of each linked loadout together when a tree has several variants.
        for loadout in linked or [{}]:
            stage = {"title": _stage_title(title), "level": int(m.group(1)), "tree_spec": spec["index"]}
            for key, group in (("skill_set", "skills"), ("item_set", "gear")):
                choices = loadout.get(key) or [s["id"] for s in meta[group]["sets"] if _stage_title(s["title"]).casefold() == same]
                stage[key] = active[key] if active[key] in choices else next(iter(choices), None)
            stage["to_switch"] = [key for key in active if stage[key] is not None and active[key] != stage[key]]
            stages.append(stage)
    pick = min((s for s in stages if s["level"] <= level), default=None,
               key=lambda s: (-s["level"], s["tree_spec"] != active["tree_spec"], len(s["to_switch"])))
    if not pick:
        return None
    loaded = next((s for s in stages if s["tree_spec"] == active["tree_spec"]), None)
    if loaded and loaded["tree_spec"] != pick["tree_spec"]:
        pick["loaded"] = loaded["title"]
    return {**pick, "exact": pick["level"] == level}


def guide_stage(client: PoB2Client, build_id: str, level: int) -> dict[str, Any] | None:
    """`stage_for_level` for the build's own file, read from an export (nothing is changed)."""
    try:
        xml = str((client.call("export_build", build_id=build_id) or {}).get("xml") or "")
    except (KeyError, RuntimeError, ValueError, TypeError, AttributeError):
        return None
    return stage_for_level(xml, level)


def _stage_sets(stage: dict[str, Any], keys: list[str] | tuple[str, ...] | None = None) -> str:
    """List the selected types of sets by name and number, defaulting to all known sets."""
    return _and([f"{what} {stage[key]}" for key, what in _STAGE_SETS if (keys is None or key in keys) and stage.get(key) is not None])


def _level_issue(char: dict[str, Any], expected: int, level: int, stage: dict[str, Any] | None) -> dict[str, Any]:
    """The level the build is loaded at is not the player's: what to do about it, for the file's stage for that level
    (`stage` from `stage_for_level`), loaded or not, a stage made for a lower level, or none.

    The level must then match exactly. A stage is never named to load when it is already loaded, a stage for a lower
    level is never offered as the player's, and a level set in the file (not automatic) is said to stay when the tree
    is switched."""
    auto = char.get("level_auto")
    mode = "automatic" if auto else "fixed" if auto is not None else None
    how = (" (PoB2 set it from the passive points spent)" if mode == "automatic"
           else " (the level is set in the file and switching the passive tree does not change it)" if mode == "fixed" else "")
    set_level = f"set the character level to {expected}" + (" (turn the automatic level off)" if mode == "automatic" else "")
    yours = (f"import your current character at level {expected}, or on a copy {set_level} with your current gear, skills and "
             "passive allocation, then rerun")
    extra: dict[str, Any] = {}
    if stage and stage["exact"]:
        name, switch = f'"{stage["title"]}"', list(stage.get("to_switch") or [])
        if switch:
            kept = [key for key, _what in _STAGE_SETS if key not in switch and stage.get(key) is not None]
            if mode == "automatic" and "tree_spec" in switch:
                follow = f"The level then follows the new tree's passive points. Check that PoB2 shows level {expected}. If it does not, {set_level} on the copy."
            elif mode == "automatic":
                follow = f"The passive tree stays, so the automatic level stays at {level}. Also {set_level} on the copy."
            else:
                follow = f"Also {set_level} on the copy." if mode == "fixed" else f"If PoB2 then shows another level, {set_level} on the copy."
            do = (f"Load the file's stage for level {expected}, {name}. On a copy, leaving the original file as it is, switch to {_stage_sets(stage, switch)}"
                  + (f" ({_stage_sets(stage, kept)} {'is' if len(kept) == 1 else 'are'} already selected)" if kept else "")
                  + f". The build is loaded at level {level}{how}" + (f' with "{stage["loaded"]}"' if stage.get("loaded") else "") + f". {follow}")
            check = f"The build stats show level {expected} exactly, with {_stage_sets(stage)} selected."
            action, extra = "load_stage", {"stage_to_load": stage}
        else:
            do = (f"Do not reload {name} ({_stage_sets(stage)}). It is already selected, yet PoB2 shows "
                  f"level {level}{how}. On a copy {set_level} and keep the selected tree."
                  + (f" If PoB2 then counts more passive points than a level-{expected} character has, "
                     f"import your current character at level {expected} instead." if mode != "fixed" else ""))
            check = f"The build stats show level {expected} exactly, with {name} still selected."
            action, extra = "set_level", {"stage_loaded": stage}
        unknown = _and([what for key, what in _STAGE_SETS if stage.get(key) is None])
        if unknown:
            do += f" The file does not identify the {unknown} for this tree. Confirm the level-{expected} selection manually."
        do += " Then rerun."
    elif stage:
        name, loaded = f'"{stage["title"]}"', not stage.get("to_switch")
        do = (f"I could not identify a stage for level {expected}. The nearest lower stage I found is {name}"
              + (". Its tree is already selected, so loading it again changes nothing" if loaded else f" ({_stage_sets(stage)})")
              + f". PoB2 shows level {level}{how}. To check your build, {yours}.")
        check = f"The build stats show level {expected} exactly, with your character's gear, skills and passives."
        action, extra = "import_or_set_level", {"closest_stage_below": stage}
    else:
        do = f"I could not identify a stage for level {expected}. PoB2 shows level {level}{how}. To check your build, {yours}."
        check = f"The build stats show level {expected} exactly, with your character's gear, skills and passives."
        action = "import_or_set_level"
    why = f"You are level {expected}. Gem levels, attributes, passive points and every measured gain here are for level {level}."
    if stage and not stage["exact"]:
        why += f" The level-{stage['level']} stage cannot verify your level-{expected} setup."
    return {
        "kind": "level_mismatch", "do": do, "why": why, "check": check, "expected_level": expected, "loaded_level": level,
        "action": action, **({"level_mode": mode} if mode else {}), **extra,
    }  # fmt: skip


def proxy_view(client: PoB2Client, build_id: str, stats: dict[str, Any]) -> dict[str, Any] | None:
    """For a totem or summon gem whose own placement PoB2 shows with no damage ("Shockwave Totem", stat set "Totem"): the
    main group re-set unchanged on a disposable copy, when PoB2 then shows the gem's own totem or minion skill (by PoB2's
    data) with damage and nothing else changed. None otherwise. The build is never changed."""
    main = next((g for g in stats.get("skills") or [] if g.get("is_main") and g.get("gems")), None)
    shown = str((stats.get("offense") or {}).get("main_skill_name") or "")
    gem = next((a for a in _actives(main) if _skill_key(a) == _skill_key(shown)), None)
    if not main or not gem or not support_review.gem_skill(gem)["shown"]:
        return None
    work = None
    try:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        after = client.call(
            "set_skill_group", build_id=work, group_index=main["index"], gems=[support_review._entry(x) for x in main["gems"]], label=main.get("label") or "",
            set_as_main=True, include_in_full_dps=bool(main.get("include_in_full_dps")), main_active_skill=main.get("main_active_skill") or 1,
            **({"slot": main["slot"]} if main.get("slot") else {}),
        )["stats"]  # fmt: skip
        problems = [p for p in support_review.check_change(stats, after, group_index=main["index"])["problems"] if p != "changes which skill is measured"]
        off = after.get("offense") or {}
        name, dps = str(off.get("main_skill_name") or ""), float(off.get("combined_dps") or 0)
        if problems or dps <= 0 or _skill_key(name) == _skill_key(gem) or not support_review.shows_skill(gem, name):
            return None
        return {"group_index": main["index"], "gem": gem, "shows": name, "combined_dps": round(dps, 1), "uses_per_s": round(float(off.get("speed") or 0), 2)}
    except (KeyError, RuntimeError, ValueError, TypeError):
        return None
    finally:
        if work:
            client.call("delete_session", build_id=work)


def companion_options(client: PoB2Client, conn: sqlite3.Connection, build_id: str, stats: dict[str, Any], limit: int = 4) -> list[dict[str, Any]]:
    """For a companion question measured on another skill: each companion group made the main skill on its own disposable
    copy, with what PoB2 then measures. Only a copy where nothing else changed and the readout names the companion counts
    as `measured`; these are PoB2's numbers for each companion, not upgrades."""
    out: list[dict[str, Any]] = []
    for g in [g for g in stats.get("skills") or [] if g.get("gems") and g.get("enabled", True) and not g.get("is_main")
              and (n := _first_active(g)) and is_minion_skill(conn, n)][:limit]:
        name = _first_active(g)
        row: dict[str, Any] = {"group_index": g["index"], "skill": name, "measured": False}
        work = None
        try:
            work = client.call("clone_build", source_build_id=build_id)["build_id"]
            after = client.call(
                "set_skill_group", build_id=work, group_index=g["index"], gems=[support_review._entry(x) for x in g["gems"]], label=g.get("label") or "",
                set_as_main=True, include_in_full_dps=bool(g.get("include_in_full_dps")), main_active_skill=g.get("main_active_skill") or 1,
                **({"slot": g["slot"]} if g.get("slot") else {}),
            )["stats"]  # fmt: skip
            problems = [p for p in support_review.check_change(stats, after, group_index=g["index"])["problems"] if p != "changes which skill is measured"]
            shown = str((after.get("offense") or {}).get("main_skill_name") or "")
            if problems:
                row["why"] = "Not measured: making it the main skill on a copy also " + "; ".join(problems[:2]) + "."
            elif not (_skill_key(shown) == _skill_key(name) or support_review.shows_skill(name, shown)):
                row["why"] = f"Not measured: with it selected PoB2 shows {shown or 'no skill'}."
            else:
                row |= {"measured": True, "combined_dps": round(float(after["offense"].get("combined_dps") or 0), 1)}
        except (KeyError, RuntimeError, ValueError, TypeError) as exc:
            row["why"] = f"Not measured: PoB2 could not select it on a copy ({support_review._short(exc)})."
        finally:
            if work:
                client.call("delete_session", build_id=work)
        out.append(row)
    return out


_EXPORT_EMPTY_SLOTS = 5  # of the ten item slots: a developed tree with this many empty looks like an export without its gear
HOLDING_KINDS = ("skill_mismatch", "no_damage", "concern_mismatch", "suspect_target", "level_mismatch", "export_incomplete")


def target_issues(
    conn: sqlite3.Connection, stats: dict[str, Any], focus: set[str] | frozenset[str] = frozenset(), *,
    expected_skill: str | None = None, expected_level: int | None = None, keep_companion: bool = False,
    stage: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Reasons the measured build is not the one to rank upgrades for. Each holds the rankings.

    PoB2 shows another group's skill, the selected group has no named skill, the skill the player named (`expected_skill`)
    is not the one measured, the skill deals no damage, the player asked about companions and the measured skill is not
    one (unless the companion is only kept, `keep_companion`), the build is loaded at another level than the player's
    (`expected_level`), or a developed tree has most item slots empty (an export without its gear).

    The named skill matches when PoB2 shows it by a name its own data gives the selected gem's summon or totem skill
    ("Shockwave Slam" for Shockwave Totem, "Skeletal Sniper Minion"); being in the selected group is not enough. A
    persistent minion or totem that deals damage is not "no damage" because PoB2 gives it no use rate. A level mismatch
    comes before "no damage", which was measured on the wrong stage; `stage` (from `guide_stage`) is the stage of the
    file for the player's level, named so the player can load it."""
    off = stats.get("offense") or {}
    char = stats.get("character") or {}
    groups = [g for g in stats.get("skills") or [] if g.get("gems")]
    main = next((g for g in groups if g.get("is_main")), None)
    active = _first_active(main)
    shown = str(off.get("main_skill_name") or "")
    selected = _matched_active(main, shown)
    measured = shown or selected or active
    out: list[dict[str, Any]] = []
    expected = " ".join(str(expected_skill or "").split())
    wanted = _skill_key(expected) if expected else ""
    # PoB2 can name the selected gem's summon or totem skill instead of the gem; group membership alone is never a match.
    proxied = bool(shown) and bool(selected) and _skill_key(selected) == wanted and support_review.shows_skill(selected, shown)
    matches_expected = bool(wanted) and (proxied or wanted == _skill_key(measured) or skill_sources.names_the_measured_skill(conn, stats, expected))

    if expected and not matches_expected:
        # What to look for: the skill that deals the damage in "Spell Totem (Comet)", by the name its gem has.
        expected = next((n for n in reversed(skill_sources.request_names(conn, expected)) if any(_skill_key(n) == _skill_key(a) for g in groups for a in _actives(g))), expected)
        wanted = _skill_key(expected)
        owners = [g for g in groups if wanted in {_skill_key(n) for n in _actives(g)}]
        if owners:
            g = owners[0]
            names = _actives(g)
            position = next(i for i, n in enumerate(names, 1) if _skill_key(n) == wanted)
            triggers = [n for n in names if _skill_key(n) != wanted and _is_trigger(conn, n)]
            where = f"group {g['index']} (" + (f"{g['slot']} slot: " if g.get("slot") else "") + f"{', '.join(names)})"
            do = (f"Select {where} as the main skill and pick {expected} as its active skill (skill {position} of that group), then check "
                  f"that PoB2's damage names {expected}. PoB2 now shows the damage of {measured or 'no skill'}, not {expected}.")
            why = f"You named {expected}, but every ranked change was measured on {measured or 'no skill'}."
            extra: dict[str, Any] = {"group_index": g["index"], "main_active_skill": position}
            if triggers:
                why += (f" {expected} is cast by {triggers[0]}, so its damage per second depends on how often that trigger fires, which PoB2 "
                        "does not know: count how often it triggers in game (for a charm, how often you use charms) before judging the number.")
                extra["triggered_by"] = triggers[0]
        else:
            do = f"Load the skills of the character that uses {expected}: no skill group in this build has it, and PoB2 shows the damage of {measured or 'no skill'}."
            why = f"You named {expected}, but it is not in the loaded build, so nothing here was measured on it."
            extra = {}
        out.append({"kind": "skill_mismatch", "do": do, "why": why,
                    "check": f"The damage readout names {expected} with damage above 0. Rerun after that; until then the rankings are not advice.",
                    "selected": active or None, "measured": measured or None, "expected": expected, **extra})
    elif main and not active:
        out.append({
            "kind": "skill_mismatch",
            "do": f"Select the group of the skill to improve as the main skill: the selected group {main['index']} has no named skill"
                  + (" (PoB2 added it)" if main.get("added_by_pob2") else "") + (f", and PoB2 shows the damage of {shown}." if shown else "."),
            "why": "Every ranked change was measured on whatever PoB2 shows for that group, which is not a skill the player chose.",
            "check": "The damage readout names the skill the player uses. Rerun after that; until then the rankings are not advice.",
            "selected": None, "measured": shown or None,
        })  # fmt: skip
    elif main and active and shown and not matches_expected:
        if not selected:
            owner = next((g for g in groups if g is not main and _skill_key(_first_active(g)) == _skill_key(shown)), None)
            if owner:
                out.append({
                    "kind": "skill_mismatch",
                    "do": f"Select the skill to improve as the main skill and check that PoB2's damage names it. Group {main['index']} ({active}) is selected, but the damage shown is {shown}'s (group {owner['index']}).",
                    "why": "Every ranked change was measured on the skill PoB2 shows, which is not the selected one.",
                    "check": "The damage readout names the selected skill. Rerun after that; until then the rankings are not advice.",
                    "selected": active, "measured": shown,
                })  # fmt: skip
    level = int(char.get("level") or 1)
    if expected_level is not None and int(expected_level) != level:
        out.append(_level_issue(char, int(expected_level), level, stage))
    wrong_stage = next((i for i in out if i["kind"] == "level_mismatch"), None)
    dps, speed = float(off.get("combined_dps") or 0), float(off.get("speed") or 0)
    # A persistent minion or a totem deals damage without a use rate of its own: PoB2 gives it 0 uses per second.
    no_rate_needed = _is_minion_shown(conn, groups, measured, selected) or (
        bool(selected) and ((info := support_review.gem_skill(selected))["minion"] or info["totem"]))
    # A skill used by a totem or trigger has the rate of what uses it, and damage over time needs none.
    no_rate_needed = no_rate_needed or bool(off.get("trigger")) or any(a.get("carried") for a in (main or {}).get("active_skills") or [])
    if main and measured and (not expected or matches_expected) and (dps <= 0 or (speed <= 0 and not no_rate_needed)):
        weapons = [s.split(":")[0] for s in stats.get("unused_slots") or [] if s.startswith("Weapon")]
        # Damaging skills of the build with the most supports first: those are the links a player actually uses.
        others = [f"group {g['index']} ({n})" for g in sorted(groups, key=lambda g: -sum(1 for x in g["gems"] if x.get("support")))
                  if g is not main and g.get("enabled", True) and (n := _first_active(g)) and not g.get("added_by_pob2") and _deals_damage(conn, n)]
        # The level-{expected} setup the finding waits for: the stage to load, or the player's own character at that level.
        redo = ((f'"{wrong_stage["stage_to_load"]["title"]}"' if wrong_stage.get("stage_to_load") else f"the level-{wrong_stage['expected_level']} setup")
                if wrong_stage else "")
        if wrong_stage:
            # Measured on the wrong stage: the 0 is not a finding about the player's build yet, and no other skill is offered for it.
            do = (f"Keep {measured} for now. Fix the level mismatch first, then "
                  f"check its damage, weapons and charges again on {redo}.")
        else:
            do = (f"Confirm the weapon set and charges {measured} uses in game before ranking anything"
                  + (f" ({', '.join(weapons)} {'looks' if len(weapons) == 1 else 'look'} empty)" if weapons else "") + ".")
            # A skill the player named is the one to fix, not to replace.
            if others and not expected:
                do += f" If {measured} cannot be used with the weapons you have, select a damaging skill the build uses instead, such as {', '.join(others[:3])}, and rerun."
        out.append({
            "kind": "no_damage",
            "do": do,
            "why": f"PoB2 measures {measured} at {dps:,.0f} damage per second and {speed:g} uses per second, so no damage upgrade can be judged from it."
                   + (f" PoB2 measured this on the level-{level} setup. Recheck it on {redo} before acting on it." if wrong_stage else ""),
            "check": "The selected skill shows damage" + ("" if no_rate_needed else " and a use rate") + " above 0. Do not fill a slot with an invented weapon.",
            "measured": {"combined_dps": dps, "uses_per_s": speed}, **({"measured_at_level": level} if wrong_stage else {}),
        })  # fmt: skip
    if "companion" in focus and not keep_companion and not matches_expected and measured and not _is_minion_shown(conn, groups, measured, selected):
        companions = [f"group {g['index']} ({_first_active(g)})" for g in groups if g.get("enabled", True) and _first_active(g) and is_minion_skill(conn, _first_active(g))]
        out.append({
            "kind": "concern_mismatch",
            "do": f"Make the companion the main skill before choosing an upgrade: the measured skill is {measured}." + (f" Companion groups: {', '.join(companions[:4])}." if companions else ""),
            "why": "The question is about companions or minions, and every ranked change here was measured on a skill that is not one.",
            "check": "Select the companion's group, confirm the damage readout names that companion, then rerun.",
            "measured": measured,
        })  # fmt: skip
    empty = _empty_gear(stats)
    if len(empty) >= _EXPORT_EMPTY_SLOTS and level >= 30 and int(char.get("passive_points_used") or 0) >= 0.5 * progression_validation.usual_passive_points(level):
        out.append({
            "kind": "export_incomplete",
            "do": f"Load the character's gear: {len(empty)} item slots are empty ({', '.join(empty)}) on a level-{level} tree with "
                  f"{int(char.get('passive_points_used') or 0)} passives. Export the character again with its items, or equip them on a copy, then rerun.",
            "why": "Resistances, life, attributes and damage here are those of a character without most of its items, so no fix measured on them is real.",
            "check": "Every slot the character fills in game is filled in the build.", "empty_slots": empty,
        })  # fmt: skip
    return out


def suspect_target(client: PoB2Client, build_id: str, stats: dict[str, Any], no_effect: list[str]) -> dict[str, Any] | None:
    """A campaign character whose configured enemy is far above its level: test the same lines against a boss of the
    character's level on a copy. Returns the enemy level, the level tested and the lines that stop applying."""
    level = int(stats["character"].get("level") or 1)
    levels = [int(m.group(1)) for line in no_effect if (m := _ENEMY_LEVEL_RE.search(line))]
    if level >= _ANOINT_LEVEL or not levels or max(levels) <= level + 10:
        return None
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        client.call("set_config", build_id=work, config={"enemyIsBoss": "Boss", "enemyLevel": level})
        left = damage_coverage.for_build(client, work).get("counted_but_has_no_effect") or []
    except (KeyError, RuntimeError, ValueError):
        return None
    finally:
        client.call("delete_session", build_id=work)
    heads = {line.split(" does nothing")[0] for line in left}
    cleared = [line for line in no_effect if _ENEMY_LEVEL_RE.search(line) and line.split(" does nothing")[0] not in heads]
    return {"enemy_level": max(levels), "tested_level": level, "cleared": cleared} if cleared else None


def spirit_check(client: PoB2Client, build_id: str, stats: dict[str, Any]) -> dict[str, Any] | None:
    """For a Spirit deficit, two checks on copies: the quest Spirit rewards a character of this level can have (when none
    are counted), and turning off the smallest Spirit user that covers what is left."""
    defence = stats["defense"]
    spirit = defence.get("spirit_unreserved")
    if spirit is None or spirit >= 0:
        return None
    level = int(stats["character"].get("level") or 1)
    out: dict[str, Any] = {"spirit_unreserved": round(float(spirit))}
    deficit = -float(spirit)
    if not defence.get("spirit_from_quests"):
        rewards = [q for q in profiles.load_quest_rewards() if "Spirit" in str(q.get("stat")) and int(q.get("area_level") or 0) <= level]
        if rewards:
            work = client.call("clone_build", source_build_id=build_id)["build_id"]
            try:
                after = client.call("set_config", build_id=work, config={q["config_key"]: True for q in rewards})["stats"]
                out["quests"] = [f"{q['info']} ({q['description']}, {q['stat']})" for q in rewards]
                out["with_quests"] = round(float(after["defense"].get("spirit_unreserved") or 0))
            except (KeyError, RuntimeError, ValueError):
                pass
            finally:
                client.call("delete_session", build_id=work)
    users = sorted(
        (g for g in stats.get("skills") or [] if g.get("enabled", True) and float(g.get("spirit_reserved") or 0) > 0 and g.get("gems") and not g.get("is_main")),
        key=lambda g: float(g["spirit_reserved"]),
    )
    pick = next((g for g in users if float(g["spirit_reserved"]) >= deficit), users[-1] if users else None)
    if pick:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            after = client.call(
                "set_skill_group", build_id=work, group_index=pick["index"], gems=[support_review._entry(g) for g in pick["gems"]],
                label=pick.get("label") or "", enabled=False, set_as_main=False, include_in_full_dps=bool(pick.get("include_in_full_dps")),
                main_active_skill=pick.get("main_active_skill") or 1, **({"slot": pick["slot"]} if pick.get("slot") else {}),
            )["stats"]  # fmt: skip
            if after["offense"].get("main_skill_name") == stats["offense"].get("main_skill_name"):
                out["turn_off"] = {"skill": _first_active(pick), "group_index": pick["index"], "spirit_after": round(float(after["defense"].get("spirit_unreserved") or 0))}
        except (KeyError, RuntimeError, ValueError):
            pass
        finally:
            client.call("delete_session", build_id=work)
    return out if len(out) > 1 else None


def _window_gains(client, build_id, rows, apply, window):
    """Reprice shortlisted changes against the same timed rotation, withholding unmeasurable gains."""
    from poe2_mcp.skill_windows import measure_window

    base = window["rotations"][0]
    measured = []
    for row in rows:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            apply(work, row)
            stats = client.call("get_stats", build_id=work)["stats"]
            if quest_rewards.build_warnings(stats) or stats["offense"].get("main_skill_name") != window["skill"]:
                continue
            after = measure_window(client, work, stats, **window["window"])
            option = next((r for r in after.get("rotations", []) if r["rotation"] == base["rotation"] and r["feasible"]), None)
            if not option:
                continue
            row.update(damage_pct=_pct(option["dps"], base["dps"]), damage_includes="hit and debuff",
                       window_dps=option["dps"], window_mana_per_second=option["mana_per_second"])
            measured.append(row)
        except (RuntimeError, ValueError):
            continue
        finally:
            client.call("delete_session", build_id=work)
    rows[:] = measured


_UNMET_RE = re.compile(r"Unmet (Strength|Dexterity|Intelligence): (\d+) / (\d+)")
_ADVICE_STEPS = 3
_EMPTY_ITEM_SLOT = re.compile(r"^(Weapon 1|Weapon 2|Helmet|Body Armour|Gloves|Boots|Amulet|Ring 1|Ring 2|Belt): (empty|no quiver)")


def _change(r: dict[str, Any]) -> str | None:
    return r.get("change") or (f"Anoint the amulet with {r['anoint']}" if "anoint" in r else f"Take the passive {r['passive']}" if "passive" in r else None)


def advice(
    stats: dict[str, Any],
    goal: str,
    build_id: str = "",
    review: dict[str, Any] | None = None,
    ranked: list[dict[str, Any]] | None = None,
    tough: list[dict[str, Any]] | None = None,
    no_effect: list[str] | None = None,
    can_trade: bool = True,
    equipment_checked: bool = False,
    focus: set[str] | frozenset[str] = frozenset(),
    checks: dict[str, Any] | None = None,
    keep_gear: bool = False,
    keep_weapon: bool = False,
) -> dict[str, Any]:
    """At most three next steps for an existing character, from numbers find_upgrades already has. No PoB2 calls.

    Setup problems come first, because measured upgrades assume the build is set up as the game plays it. Only problems the
    numbers show produce a step, so a healthy build gets its best measured change and nothing generic. `focus` is what the
    player asked about (`concern_focus`): a mana question puts the mana step first unless the measured skill or target is
    wrong. `checks` holds what find_upgrades tested on copies: `target` (the measured build is not the one to rank, see
    `target_issues`), `suspect_target` (a campaign enemy set far above the character's level), `spirit` (quest rewards and
    a reservation turned off) and `mana_unknown` (the skill whose mana cost PoB2 cannot read). When the rankings are held,
    no step names a change to make: no swap, empty slot, purchase or measured change."""
    char, defence = stats["character"], stats["defense"]
    level = int(char.get("level") or 1)
    checks = checks or {}
    setup: list[dict[str, Any]] = []
    other: dict[str, dict[str, Any]] = {}

    def step(kind: str, do: str, why: str, check: str, **extra: Any) -> dict[str, Any]:
        return {"kind": kind, "do": do, "why": why, "check": check, **extra}

    origin = BUILD_ORIGIN.get(build_id, {})
    missing_items = origin.get("missing_items", 0)
    sets = origin.get("check_weapon_sets", ())
    check_gear = bool(missing_items or sets) and not equipment_checked
    if check_gear:
        why = []
        if missing_items:
            why.append(f"{missing_items} equipped item{'s' if missing_items != 1 else ''} did not load.")
        if sets:
            why.append(f"The main hand is missing or inferred for weapon set {', '.join(map(str, sets))}.")
        setup.append(step("import_incomplete", "Compare the equipped items and weapon sets with the game.",
                          " ".join(why), "Correct a copy and verify it against the game. Only then rerun with equipment_checked=True."))
    if lost := int(origin.get("passives_not_loaded") or 0):
        setup.append(step(
            "import_incomplete", "Check the passive tree in game against this one, then refresh the character.",
            f"{lost} allocated passive{'' if lost == 1 else 's'} did not load, so damage, attributes and Spirit here can be wrong.",
            "Re-run after the refresh: the passive count should match the game.", passives_not_loaded=lost))
    setup.extend(dict(issue) for issue in checks.get("target") or [])
    spare = 0 if lost or level < 30 else progression_validation.usual_passive_points(level) - int(char.get("passive_points_used") or 0)
    unmet = [m for w in stats.get("warnings") or [] if (m := _UNMET_RE.search(w))]
    if unmet:
        need = {a: (int(have), int(want)) for a, have, want in (m.groups() for m in unmet)}
        setup.append(step(
            "unmet_requirement", "Get " + ", ".join(f"{w - h} more {a}" for a, (h, w) in need.items())
            + (f" (about {spare} passive points are unspent)" if spare >= 5 else "") + ", or use a gem level or item with a lower requirement.",
            "Gems and items whose requirement is not met do not work.",
            "The requirement warning is gone from the build stats.", attributes={a: {"have": h, "need": w} for a, (h, w) in need.items()}))
    if (spirit := defence.get("spirit_unreserved")) is not None and spirit < 0:
        tested = checks.get("spirit") or {}
        do = f"Check active buffs and quest rewards against the game. If they match, free at least {math.ceil(-spirit)} Spirit by adjusting reservations."
        notes = []
        if tested.get("with_quests") is not None:
            notes.append(f"On a copy with the Spirit quest rewards a level-{level} character can have ({'; '.join(tested['quests'])}), unreserved Spirit is {tested['with_quests']:+d}"
                         + (": check those quests first, the deficit may only be missing from the import." if tested["with_quests"] >= 0 else "."))
        if (off := tested.get("turn_off")) and off["spirit_after"] >= 0:
            notes.append(f"Without them, turning off {off['skill']} (group {off['group_index']}) leaves {off['spirit_after']:+d} Spirit on a copy and gives up its effect.")
        if notes:
            do = ("Verify the quest rewards first. " if tested.get("with_quests") is not None and tested["with_quests"] >= 0 else "") + do
        setup.append(step(
            "spirit_overspent", do,
            "The selected skills reserve more Spirit than this setup provides." + ("" if defence.get("spirit_from_quests") else " Quest Spirit may be missing from an import.")
            + (" " + " ".join(notes) if notes else ""),
            "Unreserved Spirit is 0 or more.", spirit_unreserved=round(float(spirit)), **({"tested": tested} if tested else {})))
    suspect = checks.get("suspect_target") or {}
    cleared = set(suspect.get("cleared") or [])
    if suspect:
        names = [line.split(" does nothing")[0] for line in suspect["cleared"]]
        auto = " (a level PoB2 set from the passive points; confirm it in game)" if char.get("level_auto") else ""
        setup.append(step(
            "suspect_target", f"Check the enemy in the configuration first: it is level {suspect['enemy_level']}, far above a level-{level} campaign character{auto}.",
            f"On a copy set to a level-{suspect['tested_level']} boss, {', '.join(names)} no longer {'hits its level limit' if len(names) == 1 else 'hit their level limits'}, "
            "so the warning comes from the target setting, not from the gems. Every number here was measured against that target.",
            "Set the enemy to a boss of the level you fight, then rerun.", enemy_level=suspect["enemy_level"], tested_level=suspect["tested_level"]))
    if remaining := [line for line in no_effect or [] if line not in cleared]:
        setup.append(step("counted_but_inactive", "Fix what PoB2 counts but the game does not apply: " + "; ".join(remaining[:2]),
                          "The damage shown, and every gain measured from it, is too high until this is fixed.", "Re-run find_upgrades after the change."))

    target_held = [s["kind"] for s in setup if s["kind"] in HOLDING_KINDS]
    # The measured skill is not the one to improve: nothing about its mana, supports or swaps is advice.
    skill_held = bool({"skill_mismatch", "no_damage", "concern_mismatch"} & set(target_held))
    incomplete = any(s["kind"] == "import_incomplete" for s in setup)
    # A build loaded without its gear or at another level, or an import missing items or passives: its attributes,
    # resistances, Spirit and passive points are not the character's, so only the reasons to hold remain.
    state_wrong = bool({"export_incomplete", "level_mismatch"} & set(target_held)) or incomplete
    if state_wrong:
        setup = [s for s in setup if s["kind"] in HOLDING_KINDS or s["kind"] == "import_incomplete"]
    target = RESIST_CAP if level >= 60 else 60 if level >= 45 else 0
    res = {n: float(defence[k]) for n, k in (("Fire", "fire_res"), ("Cold", "cold_res"), ("Lightning", "lightning_res")) if defence.get(k) is not None}
    low = {n: v for n, v in res.items() if v < target}
    stage = feel_audit.resolve_stage_type("campaign_early" if level < 34 else "campaign_late" if level < 65 else "early_maps" if level < 85 else "endgame", level)
    hits = {k: float(v) for k in ("phys", "fire", "cold", "lightning") if (v := defence.get(f"{k}_max_hit"))}
    benchmark = feel_audit.STAGE_TARGETS[stage]["max_hit_floor"]
    if state_wrong:
        pass
    elif low:
        worst = min(low, key=low.get)
        other["defence"] = step(
            "low_resistance", f"Raise {worst} resistance from {low[worst]:.0f}% to {target}%" + (f" (also low: {', '.join(f'{n} {v:.0f}%' for n, v in low.items() if n != worst)})" if len(low) > 1 else "") + ".",
            f"Measured {worst} resistance is {low[worst]:.0f}%; this check aims for {target}% at level {level}. Low resistance multiplies every elemental hit taken.",
            "Resistances on gear, runes or passives; the in-game character sheet shows the same numbers.", measured={n: round(v) for n, v in low.items()}, aim=target)
    elif hits and (weakest := min(hits, key=hits.get)) and hits[weakest] < benchmark:
        other["defence"] = step(
            "small_max_hit", f"Raise the biggest {weakest} hit survived with more Life, Energy Shield or mitigation.",
            f"PoB2 says the biggest {weakest} hit survived is {hits[weakest]:,.0f}. A rough benchmark for {stage.replace('_', ' ')} is {benchmark:,.0f}; it is a guide, not a guarantee.",
            "Compare the max hit after each change; best_for_survival lists measured options.", measured_max_hit=round(hits[weakest]), benchmark=benchmark)
    swap_change = None
    cur = (review or {}).get("current") or {}
    review_ok = bool(review) and cur.get("mana_spent_per_s") is not None and not review.get("cost_unknown")
    skill_name = (review or {}).get("skill") or (stats.get("offense") or {}).get("main_skill_name") or "The main skill"
    enemy = str((review or {}).get("enemy") or "boss").lower()
    if state_wrong or skill_held:
        pass  # no mana claim for a skill, level or gear that is not the character's
    elif checks.get("mana_unknown") or (review and review.get("cost_unknown")):
        name = checks.get("mana_unknown") or skill_name
        if "mana" in focus:
            other["resource"] = step(
                "mana_unknown", f"Watch the mana globe in game while using {name} on a boss: its mana use cannot be measured here.",
                checks.get("mana_unknown_why") or (None if checks.get("mana_unknown") else (review or {}).get("reason"))
                or f"PoB2 reads {name}'s cost as 0, copied from its Load skill, which lists none. No time to empty, mana swap or sustain claim can be made from that.",
                "Count how many uses (or placements) a full pool gives in game; then compare a cheaper support there.", mana_cost_unverified=True)
    elif review_ok and review.get("starved"):
        fix = review.get("best_swap") if review.get("superior") and not target_held else None
        lasting = review.get("sustainable_swap") if not target_held else None
        fight = review.get("fight_seconds")
        why = (f"Against a {enemy} a full pool lasts about {_seconds(cur.get('seconds_to_empty') or 0)} of nonstop use: "
               f"{cur['mana_spent_per_s']:g} mana per second spent, {cur.get('mana_back_per_s') or 0:g} back.")
        extra: dict[str, Any] = {"measured": {k: cur.get(k) for k in ("seconds_to_empty", "mana_spent_per_s", "mana_back_per_s")}}
        do = "Add mana regeneration, mana leech or cost reduction, or carry a mana flask."
        if fix:
            swap_change = f"{skill_name}: swap {fix['remove']} for {fix['add']}"
            do = (f"First {fix['prerequisite']['do'][0].lower()}{fix['prerequisite']['do'][1:]}. Then on {skill_name}, swap {fix['remove']} for {fix['add']}."
                  if fix.get("prerequisite") else f"{swap_change}.")
            why += f" After the swap, checked on a copy: {_lasts(fix)}; DPS {cur.get('dps') or 0:,.0f} -> {fix.get('dps') or 0:,.0f}."
            if fix.get("seconds_to_empty") is not None and (not fight or fix["seconds_to_empty"] < fight):
                # A swap that only delays the empty globe is not a cure.
                why += " It still runs out of mana" + (f" within a {fight:g} s fight" if fight else "") + ", so flasks or pauses must cover the rest."
                extra["still_runs_out"] = True
            if fix.get("new_warnings"):
                why += " Also new on the copy: " + " ".join(fix["new_warnings"])
                extra["new_warnings"] = fix["new_warnings"]
            if fix.get("radius_m") and cur.get("radius_m") and fix["radius_m"] < 0.95 * cur["radius_m"]:
                why += f" Area radius falls from {cur['radius_m']:g} to {fix['radius_m']:g} m."
            elif fix.get("area_loss"):
                why += f" {fix['area_loss']}"
            if fix.get("uncertain"):
                # A lost Freeze, chain, charge or trigger is part of the answer, not a footnote.
                why += f" {fix['uncertain']}"
                extra["uncertain"] = fix["uncertain"]
            if fix.get("prerequisite"):
                extra["prerequisite"] = fix["prerequisite"]
        if lasting and (not fix or (lasting["remove"], lasting["add"]) != (fix["remove"], fix["add"])):
            alt = f" A swap that keeps going over {fight:g} s" if fight else " A swap that keeps going"
            why += (f"{alt}: {lasting['remove']} for {lasting['add']}, {lasting.get('mana_spent_per_s') or 0:g} spent and "
                    f"{lasting.get('mana_back_per_s') or 0:g} back per second ({_lasts(lasting, fight)}), DPS {lasting.get('dps_change_pct') or 0:+.1f}%.")
            if lasting.get("radius_m") and cur.get("radius_m") and lasting["radius_m"] < 0.95 * cur["radius_m"]:
                why += f" Its area radius falls from {cur['radius_m']:g} to {lasting['radius_m']:g} m."
            elif lasting.get("area_loss"):
                why += f" {lasting['area_loss']}"
            if lasting.get("prerequisite"):
                why += f" It needs this first: {lasting['prerequisite']['do']}."
            if lasting.get("uncertain"):
                why += f" {lasting['uncertain']}"
            extra["sustainable_alternative"] = lasting
        other["resource"] = step(
            "mana_shortfall", do, why,
            "Use the skill on a boss and watch the mana globe; flasks and pauses are not counted. Check that you own the support gem first.", **extra)
    elif review_ok and "mana" in focus:
        other["resource"] = step(
            "mana_check", f"No support swap is needed for mana: {skill_name} keeps going " + (
                "for the whole fight" if cur.get("seconds_to_empty") is None else f"about {_seconds(cur['seconds_to_empty'])}") + f" against a {enemy}.",
            f"Measured with nonstop use: {cur['mana_spent_per_s']:g} mana per second spent, {cur.get('mana_back_per_s') or 0:g} back, a pool of {cur.get('mana_pool') or 0:g}."
            + (f" {cur['mana_leech_per_s']:g} of that is leech, which comes only while hits land." if cur.get("mana_leech_per_s") else ""),
            "If the globe still empties in game, check flasks, pauses and other skills that spend mana.",
            measured={k: cur.get(k) for k in ("seconds_to_empty", "mana_spent_per_s", "mana_back_per_s")})
    elif runs_dry(stats):
        _, _, income, pool = mana_use(stats)
        spend = mana_spend(stats)
        other["resource"] = step(
            "mana_shortfall", "Add mana regeneration, mana leech or cost reduction, or lower the skill's gem level.",
            f"Used nonstop, the main skill spends about {spend:.0f} mana per second and {income:.0f} comes back, so a full pool of {pool:.0f} lasts about {_seconds(pool / (spend - income))}. "
            "Real fights have pauses and flasks, so this is the worst case, not your damage.",
            "Hold the skill on a tough enemy and watch the mana globe.")
    if spare >= 5 and not unmet and not target_held and not state_wrong:
        other["cheap"] = step("unspent_passives", f"Spend about {spare} unused passive points.",
                              "Unspent points give nothing. This assumes every quest that gives points is done.",
                              "next_passives lists measured choices near the current tree.", points=spare)
    empty = [] if keep_gear or target_held or state_wrong else [
        s.split(":")[0] for s in stats.get("unused_slots") or [] if _EMPTY_ITEM_SLOT.match(s) and not (keep_weapon and s.startswith("Weapon"))]
    if empty and not check_gear and "cheap" not in other:
        slots = ["Weapon 2 (quiver)" if s == "Weapon 2" and "Weapon 2: no quiver" in stats["unused_slots"] else s for s in empty[:3]]
        other["cheap"] = step("empty_slot", f"Try compatible drops in {', '.join(slots)}.", "These slots appear empty in the selected setup.",
                              "Check the active weapon set and compare the result before keeping the change.", slots=empty)

    held = bool(setup)
    if not held:
        pool = (tough or []) if goal == "survival" else []
        # The mana step already gives the measured swap: the same change is not a second step.
        pick = next((r for r in [*pool, *(ranked or [])] if _change(r) and _change(r) != swap_change
                     and not (keep_gear and ("slot" in r or "anoint" in r)) and not (keep_weapon and str(r.get("slot") or "").startswith("Weapon"))
                     and not r.get("needs") and not r.get("unchecked") and not r.get("loses_unmeasured")), None)
        if pick:
            pick = {**pick, "change": _change(pick)}
            gain = {k: pick[k] for k in ("damage_pct", "toughness_pct") if k in pick}
            trade_off = [t for t in (pick.get("warning"), pick.get("needs_respec")) if t]
            for metric, amount in gain.items():
                label = metric.removesuffix("_pct")
                if amount < 0 and f"Lowers {label} by" not in (pick.get("warning") or ""):
                    trade_off.append(f"Lowers {label} by {-amount:.1f}%.")
            extra_pick: dict[str, Any] = {}
            sustained = ""
            check = ("Look for the listed stats in drops and crafts." if not can_trade and "slot" in pick else
                     "Compare a candidate's stats with look_for before paying." if "slot" in pick else "Re-check the numbers after the change.")
            if "anoint" in pick:
                if pick.get("raw_damage_pct") is not None and abs(float(pick.get("damage_pct") or 0) - float(pick["raw_damage_pct"])) >= 1:
                    # PoB2's ranking scales the skill by how long its mana lasts: say how much is damage per use.
                    sustained = (f" That is damage kept up over a fight, which counts how long the mana lasts; damage per use changes "
                                 f"{float(pick['raw_damage_pct']):+.1f}%, so the rest comes from the mana lasting longer.")
                    extra_pick["raw_damage_pct"] = pick["raw_damage_pct"]
                if pick.get("loses"):
                    was = pick.get("now") or "the current anoint"
                    trade_off.append(f"Replaces {was}, which gives: {'; '.join(str(x) for x in pick['loses'])}. PoB2 counts that only as far "
                                     "as this setup and target use it, so losing it can look free: check that the build does not rely on it.")
                    extra_pick["loses"] = pick["loses"]
                oils = (list(pick["oils"]) if isinstance(pick.get("oils"), list) else
                        [o.strip() for o in str(pick.get("cost") or "").removeprefix("oils:").split(",") if o.strip()]
                        if str(pick.get("cost") or "").startswith("oils:") else [])
                if oils:
                    extra_pick["oils"] = oils
                    check = (f"It needs the oils {', '.join(oils)}"
                             + (": find them first, since a self-found character cannot buy them, " if not can_trade else ", ")
                             + "then re-check the numbers after the change.")
            elif str(pick.get("cost") or "").startswith(("a support gem", "a lineage support")):
                check = "Check that you own the support gem first, then re-check the numbers after the change."
                for key in ("area_radius_m", "area_change"):
                    if pick.get(key):
                        extra_pick[key] = pick[key]
            other["measured"] = step(
                "measured_change", (f"Test a replacement for {pick['slot']} on a copy." if can_trade and "slot" in pick else pick["change"] + "."),
                "Measured on this build in PoB2: " + ", ".join(f"{k.split('_')[0]} {v:+.1f}%" for k, v in gain.items())
                + (f" ({pick['damage_includes']})" if pick.get("damage_includes") else "") + "." + sustained + " One change on its own; gains do not add up.",
                check, measured=gain, **({"trade_off": " ".join(trade_off)} if trade_off else {}),
                **({"look_for": pick["look_for"]} if pick.get("look_for") else {}), **extra_pick)
    order = ("resource", "defence", "cheap", "measured") if goal == "damage" or "mana" in focus else ("defence", "resource", "cheap", "measured")
    # Every reason to hold comes first and is never cut: a wrong target, skill, level or import must be seen before
    # anything else, even when the player asked about mana.
    holds = [s for s in setup if s["kind"] in HOLDING_KINDS or s["kind"] == "import_incomplete"]
    rest = [s for s in setup if s not in holds]
    if state_wrong:
        rest = []
    elif "mana" in focus and "resource" in other and not target_held:
        # The player asked about mana: that answer comes first. A prerequisite of the swap is inside the step, and the
        # setup steps follow it.
        rest = [other["resource"], *rest, *(other[k] for k in order if k in other and k != "resource")]
    else:
        rest = [*rest, *(other[k] for k in order if k in other)]
    steps = [*holds, *rest][:max(_ADVICE_STEPS, len(holds))]
    notes = {}
    if char.get("level_auto"):
        notes["level_note"] = (f"PoB2 set the level to {level} from the passive points spent (automatic level), so it may not be the "
                               "character's level in game. Confirm the level; gem, attribute and passive advice assume this one.")
    if checks.get("companions_unmeasured"):
        notes["companion_note"] = checks["companions_unmeasured"]
    if held_window := checks.get("held_window"):
        w, curses = held_window["window"], checks.get("curses") or []
        notes["window_note"] = (
            f"Your window ({w['active_seconds']:g} s of {held_window['skill']} in every {w['period_seconds']:g} s) was not measured, because the "
            f"rankings are held. After the first step, rerun with active_seconds={w['active_seconds']:g} and period_seconds={w['period_seconds']:g}."
            + (f" PoB2 counts {_and(curses)} as always on the target; whether you keep {'it' if len(curses) == 1 else 'them'} on a boss "
               "while you use the skill only part of the time is not verified, so check it in game." if curses else ""))
    return {
        "next_steps": [{"step": i, **s} for i, s in enumerate(steps, 1)],
        **({"purchases_held_back": "Fix the setup first: measured upgrades assume the build works as shown, so none is suggested yet."} if held else {}),
        **({"rankings_held": "The measured skill, level, gear or target does not match the question or the game, so no change is ranked "
                             "or suggested. Fix the first step and rerun."} if target_held else
           {"rankings_held": "The import is incomplete (items, weapon set or passives), so no gear, support, mana, passive or attribute change "
                             "is ranked or suggested. Check it against the game and rerun."} if incomplete else {}),
        **notes,
        **({} if steps else {"note": "No setup problem or clear measured gain was found."}),
    }


def _paid_by_the_player(client: PoB2Client, work: str, stats: dict[str, Any], nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PoB2 shows a totem's damage, and a totem pays no mana for its hits. The skill the player uses beside it does, and often feeds it, so
    a passive that touches mana is measured again on the whole loop. `work` is a copy that is thrown away."""
    from poe2_mcp import headline

    if not float((stats.get("offense") or {}).get("totems_allowed") or 0):
        return nodes
    before, out = None, []
    for n in nodes:
        if not re.search(r"\bmana\b", " ".join(map(str, n["stats"])), re.I):
            out.append(n)
            continue
        if before is None:
            before = float(headline.measure(client, work, client.call("get_stats", build_id=work)["stats"]).get("reachable_boss_dps") or 0)
        if not before:
            return nodes
        copy = client.call("clone_build", source_build_id=work)["build_id"]
        try:
            after = client.call("modify_passives", build_id=copy, alloc_ids=[n["node_id"]], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={})["stats"]
            reach = headline.measure(client, copy, after)
        except (RuntimeError, ValueError):
            out.append(n)
            continue
        finally:
            client.call("delete_session", build_id=copy)
        change = (float(reach.get("reachable_boss_dps") or 0) / before - 1) * 100
        dry = next((x["factor"] for x in reach.get("limits") or [] if x["factor"].startswith("mana for ")), "")
        out.append({**n, "pct_dps": round(change, 2)} | ({"warning": " ".join(filter(None, [
            n.get("warning"), f"There is then too little {dry}, the skill you use beside the totems: {after['defense'].get('mana_regen') or 0:,.0f} mana comes back per second."]))} if dry and change < -1 else {}))
    return out


def mana_cost_unknown(stats: dict[str, Any]) -> str | None:
    """The main skill's name when PoB2 reads its mana cost as the 0 it copies from a crossbow Load skill, else None."""
    from poe2_mcp import rotation_cost

    off = stats.get("offense") or {}
    skill = str(off.get("main_skill_name") or "")
    try:
        return skill if skill and rotation_cost.crossbow_mana_unknown(skill, float(off.get("mana_cost") or 0)) else None
    except Exception:  # noqa: BLE001 - missing PoB2 data means the cost is what PoB2 reads
        return None


def companions_unmeasured(conn: sqlite3.Connection, stats: dict[str, Any], focus: set[str] | frozenset[str], keep_companion: bool) -> str | None:
    """For a player who keeps or asks about companions while another skill is measured: what PoB2's number leaves out."""
    if not (keep_companion or "companion" in focus):
        return None
    groups = [g for g in stats.get("skills") or [] if g.get("gems") and g.get("enabled", True)]
    main = next((g for g in groups if g.get("is_main")), None)
    shown = str((stats.get("offense") or {}).get("main_skill_name") or _first_active(main))
    selected = _matched_active(main, str((stats.get("offense") or {}).get("main_skill_name") or ""))
    if not shown or _is_minion_shown(conn, groups, shown, selected):
        return None
    pets = [f"group {g['index']} ({n})" for g in groups if g is not main and (n := _first_active(g)) and is_minion_skill(conn, n)]
    if not pets:
        return None
    return (f"PoB2's damage here is {shown}'s alone. The companions ({', '.join(pets[:4])}) are not in it, so a change that lowers "
            "allied or companion damage can look free. Check them in game before taking such a change.")


_ALLY_RE = re.compile(r"\b(?:all(?:y|ies)|minions?|companions?)\b", re.I)


def _mark_ally_losses(anoint: dict[str, Any], keep_companion: bool) -> list[dict[str, Any]]:
    """An anoint that replaces one giving allied or companion damage: PoB2's gain leaves that loss out. With the
    companion kept it is not offered (returned with why); otherwise it is marked and never the headline."""
    left_out: list[dict[str, Any]] = []
    for r in list(anoint.get("upgrades") or []):
        lost = [str(x) for x in r.get("loses") or [] if _ALLY_RE.search(str(x))]
        if not lost:
            continue
        why = f"Gives up {'; '.join(lost)} from {anoint.get('now')}, which PoB2's damage for the measured skill does not count."
        if keep_companion:
            anoint["upgrades"].remove(r)
            left_out.append({"anoint": r["anoint"], "why": why + " The companion is kept, so this is not offered."})
        else:
            r["loses_unmeasured"] = True
            r["warning"] = " ".join(filter(None, [r.get("warning"), why]))
    return left_out


def find_upgrades(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    goal: str = "balanced",
    budget: float | None = None,
    top: int = 8,
    league: str | None = None,
    areas: tuple[str, ...] | list[str] = AREAS,
    can_trade: bool = True,
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
    equipment_checked: bool = False,
    concern: str | None = None,
    keep_gear: bool = False,
    expected_skill: str | None = None,
    expected_level: int | None = None,
    keep_weapon: bool = False,
    keep_companion: bool = False,
) -> dict[str, Any]:
    """Measure what would improve an existing character, one change at a time, and say what to do first.

    `concern` is the player's question in their words: a mana question (or a long-boss one) measures support swaps over a
    long fight and answers it first, a companion question holds rankings measured on another skill. `keep_gear` (also
    read from the concern) leaves gear and anoints out; `keep_weapon` leaves weapon replacements out; `keep_companion`
    (also read from a keep phrase) keeps the companion without making it the measured skill, and leaves out anoints that
    give up allied or companion damage. `expected_skill` and `expected_level` are the skill and level the player named:
    a build measured on another skill or loaded at another level is not ranked.

    Before anything is measured the build itself is checked (`target_issues`, a campaign enemy far above the character,
    an import whose items or passives did not load or whose main hand was inferred, until `equipment_checked`; passives
    that did not load hold until the character is refreshed). When that holds the rankings, nothing is measured or
    offered: `upgrades`, `best_for_survival`, `other_supports`, `other_anoints` and `next_passives` are empty lists, every
    reason to hold comes first in `advice`, and an Essence Drain window is kept as the input to rerun with. Every support
    change offered was checked on a copy at the same level and passive points, with the same gear and gem levels; a change
    that needs an attribute first or could not be checked is listed in `supports_not_offered`, never offered. Passives are
    measured with the level locked. A skill whose mana cost PoB2 cannot read (a crossbow shot, a totem or ballista) gets
    no mana claim or mana swap. A level mismatch names the file's stage for the player's level when it has one; a
    companion question measured on another skill measures each companion on its own copy and still ranks nothing."""
    focus = concern_focus(concern, expected_skill)
    keep_gear = bool(keep_gear) or "keep_gear" in focus
    keep_companion = bool(keep_companion) or "keep_companion" in focus
    keep_weapon = bool(keep_weapon) or "keep_weapon" in focus
    if unknown := set(areas) - set(AREAS):
        raise ValueError(f"Unknown area {', '.join(sorted(unknown))}. Use {', '.join(AREAS)}.")
    if goal not in GOALS:
        hint = (
            " Mana is not ranked here: audit_build_feel and estimate_rotation_cost show whether the build runs dry, "
            "and optimize_supports lists supports it cannot pay for in left_out_for_mana. Fix it with mana regeneration, "
            "mana leech or mana cost reduction on gear and passives (search_passives query='mana')."
            if "mana" in str(goal).lower() else ""
        )
        raise ValueError(f"goal is one of {', '.join(GOALS)}.{hint}")
    if budget is not None and not (math.isfinite(budget) and budget > 0):
        raise ValueError("budget_exalted is a price per item in exalted orbs, above 0.")
    if keep_gear:
        areas = tuple(a for a in areas if a not in ("gear", "anoint"))
    stats = client.call("get_stats", build_id=build_id)["stats"]
    level = int(stats["character"].get("level") or 1)
    stage = "endgame" if level >= 85 else "early_maps" if level >= 65 else "campaign_late" if level >= 34 else "campaign_early"
    coverage = damage_coverage.for_build(client, build_id)
    missing = [m["mechanic"] for m in coverage.get("mechanics") or [] if m["needs_answer"] and m["mechanic"] != "Damage"]
    no_effect = coverage.get("counted_but_has_no_effect") or []
    # The build itself first: a wrong skill, level, gear or target makes every measured gain meaningless.
    level_stage = guide_stage(client, build_id, int(expected_level)) if expected_level is not None and int(expected_level) != level else None
    checks: dict[str, Any] = {"target": target_issues(conn, stats, focus, expected_skill=expected_skill, expected_level=expected_level,
                                                      keep_companion=keep_companion, stage=level_stage)}
    if suspect := suspect_target(client, build_id, stats, no_effect):
        checks["suspect_target"] = suspect
    if spirit := spirit_check(client, build_id, stats):
        checks["spirit"] = spirit
    origin = BUILD_ORIGIN.get(build_id, {})
    # Items that did not load or an inferred main hand (until checked), or passives that did not load: nothing measured on
    # this import is the character's, so no gear, trade link, support, mana or passive change is measured or offered.
    incomplete = bool(origin.get("passives_not_loaded")) or (not equipment_checked and bool(origin.get("missing_items") or origin.get("check_weapon_sets")))
    skill_held = any(i["kind"] in ("skill_mismatch", "no_damage", "concern_mismatch") for i in checks["target"])
    held = incomplete or "suspect_target" in checks or any(i["kind"] in HOLDING_KINDS for i in checks["target"])
    if unknown_cost := mana_cost_unknown(stats):
        checks["mana_unknown"] = unknown_cost
    elif placed := support_review.placement_cost_unknown(stats):
        # A totem or ballista: PoB2's cost and rate are one placement placed back to back, not the mana spent.
        unknown_cost = next((a for a in _actives(next((g for g in stats.get("skills") or [] if g.get("is_main")), None))
                             if support_review.shows_skill(a, str(stats["offense"].get("main_skill_name") or ""))), None) or str(stats["offense"].get("main_skill_name") or "the main skill")
        checks["mana_unknown"], checks["mana_unknown_why"] = unknown_cost, placed
    if note := companions_unmeasured(conn, stats, focus, keep_companion):
        checks["companions_unmeasured"] = note
    measurable_hold = not incomplete and "suspect_target" not in checks and not any(i["kind"] in ("level_mismatch", "export_incomplete") for i in checks["target"])
    for issue in checks["target"]:
        if issue["kind"] == "no_damage" and measurable_hold and (view := proxy_view(client, build_id, stats)):
            # The stop stays: the file's selected view is the placement. Say which view PoB2 measures, as checked on a copy.
            issue["proxy_view"] = view
            issue["do"] = (f"Select {view['shows']}, the skill {view['gem']} uses, as the active skill of group {view['group_index']} in PoB2 (re-select "
                           f"the group's active skill on a copy of the file), then rerun: PoB2 now shows {view['gem']}'s placement, which deals no damage.")
            issue["why"] += (f" On a copy with group {view['group_index']} re-set unchanged, PoB2 shows {view['shows']} at {view['combined_dps']:,.0f} "
                             f"damage per second and {view['uses_per_s']:g} uses per second, so the 0 comes from the view selected in the file.")
        if issue["kind"] == "concern_mismatch" and measurable_hold:
            # The stop stays: each companion is measured on its own copy so the player can choose which to make the main skill.
            options = companion_options(client, conn, build_id, stats)
            if options:
                issue["companion_options"] = options
                done = sorted((o for o in options if o["measured"] and o["combined_dps"] > 0), key=lambda o: -o["combined_dps"])
                silent = [o for o in options if o["measured"] and o["combined_dps"] <= 0]
                if done:
                    issue["do"] += (" Measured on copies with each one as the main skill: "
                                    + _and([f"group {o['group_index']} ({o['skill']}) {o['combined_dps']:,.0f} damage per second" for o in done])
                                    + (f"; {_and([f'group {o['group_index']} ({o['skill']})' for o in silent])} {'shows' if len(silent) == 1 else 'show'} no damage there" if silent else "")
                                    + ". Those are PoB2's numbers for each companion, not upgrades: select the one you play as the main skill, then rerun to rank upgrades for it.")
    if held:
        areas = ()
    found_combo = find_impale_combo(client, build_id) if "Impale" in missing and not held else None
    # Only a combo of the main skill, as the build uses it, replaces PoB2's damage. Anything else is reported, not used.
    combo = found_combo if found_combo and found_combo.get("available") else None

    def weighed(r: dict[str, Any]) -> float:
        return _weight(r, goal)

    nothing: dict[str, Any] = {"upgrades": [], "already_fine": [], "not_checked": {}, "now": None}
    gear = gear_upgrades(client, build_id, goal, budget, stage, league, can_trade=can_trade) if "gear" in areas else nothing
    if keep_weapon:
        for r in [r for r in gear["upgrades"] if str(r["slot"]).startswith("Weapon")]:
            gear["upgrades"].remove(r)
            gear["not_checked"][r["slot"]] = "Kept: the player keeps the current weapon."
    anoint = anoint_upgrades(client, conn, build_id, goal, top=8 if combo else 5) if "anoint" in areas and level >= _ANOINT_LEVEL else nothing
    anoints_left_out = _mark_ally_losses(anoint, keep_companion)
    window = {}
    held_window = None
    if held and stats["offense"].get("main_skill_name") == "Essence Drain":
        # A rotation ranked against the wrong target, skill, level or import is not advice: keep the requested window for the rerun.
        held_window = {
            "skill": "Essence Drain", "window": {"active_seconds": active_seconds, "period_seconds": period_seconds}, "measured": False,
            "note": f"Not measured: the rankings are held (see advice). Fix the first step, then rerun with active_seconds={active_seconds:g} "
                    f"and period_seconds={period_seconds:g} for the same {active_seconds:g} s in {period_seconds:g} s window.",
        }  # fmt: skip
        checks["held_window"] = held_window
        checks["curses"] = list(dict.fromkeys(n for g in stats.get("skills") or [] if g.get("enabled", True) for n in _actives(g)
                                              if '"AppliesCurse"' in _gem_types(conn, n)))
    elif stats["offense"].get("main_skill_name") == "Essence Drain":
        from poe2_mcp.skill_windows import measure_window
        window = measure_window(client, build_id, stats, active_seconds=active_seconds, period_seconds=period_seconds)
        if window.get("best"):
            _window_gains(client, build_id, gear["upgrades"], lambda work, r: client.call(
                "equip_item", build_id=work, slot_name=r["slot"], raw_text=r["_raw"]), window)
            _window_gains(client, build_id, anoint["upgrades"], lambda work, r: _apply_anoint(client, work, r["anoint"]), window)
            anoint["upgrades"].sort(key=weighed, reverse=True)
    if combo:
        _remeasure_impale(client, build_id, combo, gear["upgrades"], lambda work, r: client.call("equip_item", build_id=work, slot_name=r["slot"], raw_text=r["_raw"]))
        _remeasure_impale(client, build_id, combo, anoint["upgrades"], lambda work, r: _apply_anoint(client, work, r["anoint"]))
        anoint["upgrades"].sort(key=weighed, reverse=True)

    dry_known = not unknown_cost and runs_dry(stats)  # an unreadable cost is never read as running dry
    ranked: list[dict[str, Any]] = []
    for r in gear["upgrades"]:
        if can_trade:
            ranked.append({"change": f"Compare a replacement for {r['slot']}", "cost": "trade", **r})
        else:
            # A solo self-found character cannot buy: the stats are what to look for in drops and crafts.
            r.pop("trade_url", None)
            ranked.append({"change": f"Find or craft a better item for {r['slot']}", "cost": "drops and crafting", **r})
    if anoint["upgrades"]:
        r = anoint["upgrades"][0]
        change = f"Anoint the amulet with {r['anoint']}" + (f" instead of {anoint['now']}" if anoint["now"] else "")
        if not combo and not window.get("best"):
            r["raw_damage_pct"] = _raw_anoint_gain(client, build_id, stats, r["anoint"])
            if r["raw_damage_pct"] is None:
                r.pop("raw_damage_pct")
        ranked.append({"change": change, "cost": f"oils: {', '.join(r['oils'])}", "now": anoint["now"], **{k: v for k, v in r.items() if k != "oils"}})

    main = next((g for g in _damage_groups(stats) if g.get("is_main")), None)
    supports: list[dict[str, Any]] = []
    rejected_supports: list[dict[str, Any]] = []
    # Against a boss, a skill that runs dry gains more from a cheaper link than from more damage per use.
    mana_question = "mana" in focus
    fight = support_review.LONG_FIGHT_SECONDS if mana_question and "long_fight" in focus else 2 * support_review.FIGHT_SECONDS if mana_question else support_review.FIGHT_SECONDS
    review = support_review.review_supports(
        client, conn, build_id, stats, fight_seconds=fight, always=mana_question, starved_seconds=fight if mana_question else None,
    ) if "supports" in areas and main and not combo and not window and not unknown_cost else None  # fmt: skip
    if review and review.get("superior"):
        best, cur = review["best_swap"], review["current"]
        ranked.append({
            "change": f"{review['skill']}: swap {best['remove']} for {best['add']}",
            "cost": "a support gem",
            "damage_pct": round(100 * (best["fight_dps"] / cur["fight_dps"] - 1), 1) if cur["fight_dps"] else 0.0,
            "damage_includes": f"a {review['fight_seconds']:g} s fight against a {review['enemy'].lower()}, with the mana running out",
            "why": review["fix"],
            **({"prerequisite": best["prerequisite"]["do"] + ". " + best["prerequisite"]["note"]} if best.get("prerequisite") else {}),
            **({"warning": best["uncertain"]} if best.get("uncertain") else {}),
        })  # fmt: skip
    if "supports" in areas:
        indexes = [combo["args"]["extract_group"], combo["args"]["impale_group"]] if combo else [main["index"]] if main else []
        if combo or stats["offense"].get("combined_dps", 0) > 0:
            for group in (g for i in indexes for g in _damage_groups(stats) if g["index"] == i):
                dry = group.get("is_main") and (dry_known or bool(review and review.get("starved")))
                found = support_upgrades(client, conn, build_id, group, level, combo, max_mana_cost=mana_use(stats)[0] if dry else None)
                if window.get("best"):
                    # A hit-only shortlist misses supports that exclusively scale the lingering debuff.
                    work = client.call("clone_build", source_build_id=build_id)["build_id"]
                    try:
                        for part in window["stat_sets"]:
                            if part["shown"] or not (part["dot_dps"] or part["hit_per_use"]):
                                continue
                            gems = [support_review._entry(g) for g in group["gems"]]
                            active = next(i for i, g in enumerate(group["gems"]) if g.get("name") == window["skill"])
                            gems[active]["stat_set_index"] = part["stat_set_index"]
                            changed = support_review._set(client, work, group, gems)
                            alt = next(g for g in changed["skills"] if g.get("is_main"))
                            found.extend(support_upgrades(client, conn, work, alt, level, None))
                    finally:
                        client.call("delete_session", build_id=work)
                    found = list({(r["support"], r["replaces"]): r for r in found}.values())
                    _window_gains(client, build_id, found, lambda work, r: _apply_support(client, work, group["index"], r), window)
                    found = sorted((r for r in found if r["damage_pct"] >= 1), key=lambda r: -r["damage_pct"])
                if found_combo and not combo:
                    for r in found:
                        r["warning"] = r.get("warning", "") + (" " if r.get("warning") else "") + (
                            "Measured by PoB2 without the Impale setup, which is not modeled for this build (see impale_combo), so the gain may not hold."
                        )
                # Only what was applied to a copy without side effects is offered. A row that needs an attribute first or
                # could not be checked is named with the reason, never offered.
                found, dropped = verify_support_rows(client, conn, build_id, group, found)
                rejected_supports += dropped
                rejected_supports += [{"support": r["support"], "replaces": r.get("replaces"), "why": r.get("warning") or "needs a prerequisite first"}
                                      for r in found if r.get("needs") or r.get("unchecked")]
                found = [r for r in found if not r.get("needs") and not r.get("unchecked")]
                if review and review.get("best_swap"):
                    swap = (review["best_swap"]["add"], review["best_swap"]["remove"])
                    found = [r for r in found if (r["support"], r.get("replaces")) != swap]
                if dry and review and review.get("superior"):
                    # The measured swap above is the support change for this skill; damage-only picks cost mana it lacks.
                    found = [r for r in found if r["support"] != review["best_swap"]["add"]]
                    supports += found[:3]
                    found = []
                # A change that removes a support PoB2 cannot value is never the headline.
                s = next((r for r in found if not r.get("removes_uncertain")), None)
                if s:
                    change = f"{s['skill']}: " + (f"swap {s['replaces']} for {s['support']}" if s["replaces"] else f"add {s['support']}")
                    ranked.append({"change": change, "cost": s.get("cost", "a support gem"), **{k: s[k] for k in ("damage_pct", "damage_includes", "warning", "window_dps", "window_mana_per_second", "area_radius_m", "area_change") if k in s}})
                supports += [r for r in found if r is not s][:3]
    passives: list[dict[str, Any]] = []
    passive_note: str | None = None
    points_left = max(0, progression_validation.usual_passive_points(level) - int(stats["character"].get("passive_points_used") or 0))
    if "passives" in areas:
        objective = {"balanced": "balanced", "damage": "dps", "survival": "ehp"}[goal]
        # On a copy with the level held, so a path cannot look better by raising the level (and the Life that comes with it).
        work, locked = support_review.locked_copy(client, build_id)
        try:
            tree = optimizer.optimize_passives(client, conn, work, max_distance=5, objective=objective, top_n=5, max_candidates=30)
            passed = _paid_by_the_player(client, work, stats, tree["top_nodes"])
        finally:
            client.call("delete_session", build_id=work)
        passive_note = tree.get("attribute_warning")
        if not locked:
            passive_note = " ".join(filter(None, [passive_note, f"PoB2 could not hold the level at {level} on the copy, so a gain can include a higher level."]))
        passives = [
            {
                "passive": n["name"], "points": n["points_cost"], "scope": "Whole path including travel nodes", "damage_pct": round(n["pct_dps"], 1), "toughness_pct": n["pct_ehp"], "gives": n["stats"],
                "measured_at_level": level, "points_free": points_left,
                **({"warning": n["warning"]} if n.get("warning") else {}),
                **({"needs_respec": f"Needs {n['points_cost']} points and about {points_left} are free: take {n['points_cost'] - points_left} from weaker passives (a respec costs gold). Measured at level {level}."}
                   if n["points_cost"] > points_left and not BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") else {}),
            }
            for n in passed
            if n["score"] > 0
            # A keystone changes how the build plays: a small measured gain is no reason to take one.
            and _weight({"damage_pct": n["pct_dps"], "toughness_pct": n["pct_ehp"]}, goal) >= (_MIN_GAIN if n.get("node_type") == "Keystone" else 1)
        ]  # fmt: skip

    # The same measurements ranked by toughness alone, so a build that dies is not shown only damage.
    tough = sorted(
        (r for r in [*ranked, *anoint["upgrades"][1:], *passives] if r.get("toughness_pct", 0) >= 2),
        key=lambda r: -r["toughness_pct"],
    )[:3]
    ranked = sorted((r for r in ranked if weighed(r) >= 1), key=weighed, reverse=True)
    # The same change can come from the mana review and the support ranking: list it once.
    seen_changes: set[str] = set()
    ranked = [r for r in ranked if not ((c := _change(r)) and (c in seen_changes or seen_changes.add(c)))]
    invalid_snapshot = any(issue["kind"] in ("level_mismatch", "export_incomplete") for issue in checks["target"])
    fixes = [] if invalid_snapshot else fix_first(client, conn, build_id, review=review, equipment_checked=equipment_checked, keep_gear=keep_gear,
                                                  skill_held=skill_held, mana_first=mana_question and not held)
    if held or keep_weapon:
        # Held rankings: no slot to fill. A kept weapon: no weapon slot to fill.
        fixes = [f for f in fixes if not (f["fix"].startswith("Use what is empty: ") and (held or f["fix"].startswith("Use what is empty: Weapon")))]
    if suspect and not invalid_snapshot:
        # A gem that only hits its level limit against the misconfigured enemy is not a gem to raise: the target comes first.
        names = [line.split(" does nothing")[0] for line in suspect["cleared"]]
        fixes = [f for f in fixes if f["fix"] not in suspect["cleared"]]
        fixes.insert(0, {
            "fix": f"Check the enemy in the configuration first: it is level {suspect['enemy_level']}, far above a level-{level} campaign character.",
            "why": f"On a copy set to a level-{suspect['tested_level']} boss, {', '.join(names)} no longer {'hits its level limit' if len(names) == 1 else 'hit their level limits'}, "
                   "so do not raise or remove those gems for this target. Set the enemy to a boss of the level you fight, then rerun.",
        })  # fmt: skip
    if spirit:
        for f in fixes:
            if f["fix"].startswith("The skills that use Spirit need"):
                if spirit.get("with_quests") is not None:
                    f["why"] += f" Tested on a copy with the Spirit quest rewards of this level: unreserved Spirit {spirit['with_quests']:+d}."
                if (off := spirit.get("turn_off")) and off["spirit_after"] >= 0:
                    f["why"] += f" Turning off {off['skill']} instead leaves {off['spirit_after']:+d}."
    if dry_known or (review and review.get("starved")):
        for r in ranked:
            # Anoints list what they give in `gives`, gear what to look for in `look_for`.
            if re.search(r"(?:Attack|Cast|Skill) Speed", json.dumps([r.get("gives"), r.get("look_for")], default=str), re.I):
                r["warning"] = r.get("warning", "") + (" " if r.get("warning") else "") + (
                    "Faster use also spends mana faster, and the main skill already runs out of mana."
                )
    if any(f["fix"].startswith("Check one-hit survival") for f in fixes):
        for r in ranked:
            if r.get("toughness_pct", 0) < 0:
                r["warning"] = r.get("warning", "") + (" " if r.get("warning") else "") + (
                    f"Lowers toughness by {-r['toughness_pct']:.1f}%, and a hit limit is already below the stage benchmark. "
                    "Look for a replacement that also keeps the current Life or Energy Shield bonus."
                )
    for r in supports:
        if not r.get("replaces"):
            r["uses_free_socket"] = True
    for rows in (ranked, anoint["upgrades"]):
        for r in rows:
            for key in ("_raw", "_node", "score_pct"):
                r.pop(key, None)
    return {
        "build_id": build_id,
        "goal": goal,
        "advice": advice(stats, goal, build_id=build_id, review=review, ranked=ranked, tough=tough,
                         no_effect=no_effect, can_trade=can_trade, equipment_checked=equipment_checked,
                         focus=focus, checks=checks, keep_gear=keep_gear, keep_weapon=keep_weapon),
        "fix_first": fixes,
        "upgrades": ranked[:top],
        "best_for_survival": [
            {k: v for k, v in r.items() if not k.startswith("_") and k != "score_pct"}
            | ({"change": f"Anoint the amulet with {r['anoint']}"} if "anoint" in r and "change" not in r else {})
            | ({"change": f"Take the passive {r['passive']}"} if "passive" in r else {})
            for r in tough
        ],
        "next_passives": passives,
        **({"next_passives_note": passive_note} if passive_note and passives else {}),
        "passive_points_left": None if BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") else points_left,
        "other_supports": supports,
        **({"supports_not_offered": rejected_supports[:5]} if rejected_supports else {}),
        **({"anoints_not_offered": anoints_left_out} if anoints_left_out else {}),
        **({"kept": {k: True for k, v in (("weapon", keep_weapon), ("companion", keep_companion)) if v}} if keep_weapon or keep_companion else {}),
        **({"concern": {"asked": concern, "focus": sorted(focus)}} if concern else {}),
        **({"kept_gear": "Gear and anoints were left out, as asked."} if keep_gear else {}),
        **({"action_window": window, "window_scope": (
            "Shortlisted gear, anoints and links rechecked on the same timed rotation. Passives use the selected view only. "
            "Check mana per second before keeping the change." if window.get("best") else
            "Timed rotation unavailable. All rankings use the selected view only.")} if window else {}),
        **({"action_window": held_window, "window_scope": "Held: no rotation was measured or ranked, and nothing was rechecked on it."} if held_window else {}),
        **({"support_review": review} if review and (review.get("starved") or mana_question) else {}),
        "other_anoints": anoint["upgrades"][1:4],
        "gear_already_fine": gear["already_fine"],
        "gear_not_checked": gear["not_checked"],
        "damage_is": (
            f"{window['best']} (steady hit and debuff, timed rotation)" if window.get("best") else
            f"one full combo: {combo['impale_skill']} then {combo['extract_skill']}, Impale included, starting with Impales on the target" if combo
            else f"PoB2 damage of {stats['offense'].get('main_skill_name') or 'the main skill'}"
            + (f". Impale is not included: {found_combo['reason']}" if found_combo else "")
        ),
        **({"impale_combo": _impale_report(found_combo)} if found_combo else {}),
        "damage_not_counted": missing if not combo else [m for m in missing if m != "Impale"],
        "how_to_use": (
            "Each gain is one change on its own, measured on this build; they do not add up exactly. `toughness_pct` is the change in "
            "PoB2's effective life against an average mix of hits, not in the biggest hit survived, so a conditional or evasion bonus can look "
            "better there than against one big hit. `passive_points_left` assumes every campaign quest that gives points is done. "
            "A support with `uses_free_socket` goes into an empty support socket; support changes were applied to a copy first, and one with "
            "`needs` or `uncertain` is not a recommendation until that is checked. Items in `look_for` are realistic, "
            "not perfect, rolls. Check `advice` and `fix_first` before acting on a ranking. "
            + ("Trade links are searches. Check price and availability before spending." if can_trade else
               "Use the listed stats to compare drops and crafts.")
            + (" Supports and passives are ranked without the mechanics in damage_not_counted or Impale, so check them before recommending." if missing else "")
        ),
    }


def _raw_anoint_gain(client: PoB2Client, build_id: str, stats: dict[str, Any], name: str) -> float | None:
    """Percent change in PoB2's damage per use (no mana scaling) with this anoint, on a disposable copy; None if unknown."""
    before = float((stats.get("offense") or {}).get("combined_dps") or 0)
    if before <= 0:
        return None
    work = None
    try:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        _apply_anoint(client, work, name)
        after = client.call("get_stats", build_id=work)["stats"]
        if (after.get("offense") or {}).get("main_skill_name") != (stats.get("offense") or {}).get("main_skill_name"):
            return None
        return _pct(float(after["offense"].get("combined_dps") or 0), before)
    except (KeyError, RuntimeError, ValueError, TypeError, IndexError):
        return None
    finally:
        if work:
            client.call("delete_session", build_id=work)


def _apply_anoint(client: PoB2Client, build_id: str, name: str) -> None:
    raw = client.call("measure_changes", build_id=build_id, changes=[{"slot": "Amulet", "anoint": name}], want_raw=True)["results"][0]["raw"]
    client.call("equip_item", build_id=build_id, slot_name="Amulet", raw_text=raw)


def weak_points(client: PoB2Client, conn: sqlite3.Connection, code_or_xml: str) -> list[dict[str, Any]]:
    """Worn rares and the anoint of a finished build that an ordinary replacement would clearly beat. For guide checks."""
    work = client.call("import_build", code_or_xml=code_or_xml, build_id=f"weak-{uuid.uuid4().hex[:8]}")["build_id"]
    try:
        found = find_upgrades(client, conn, work, top=99, league=trade_search.TRADE_LEAGUE, areas=("gear", "anoint"))
        return [
            r for r in found["upgrades"]
            # An amulet without any anoint is reported as an unused slot.
            if _weight(r, "balanced") >= (_WEAK_ITEM if "slot" in r else _WEAK_ANOINT if r["now"] else math.inf)
        ]
    finally:
        client.call("delete_session", build_id=work)


def _campaign_profile(level: int) -> str:
    """The same campaign progress that create_build and draft_stage assume at this level, so all three agree on gem tiers."""
    return profiles.campaign_state(level)[0]
