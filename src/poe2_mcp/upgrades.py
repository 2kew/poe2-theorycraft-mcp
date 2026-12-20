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

from poe2_mcp import damage_coverage, feel_audit, gear_validation, impale, optimizer, profiles, progression_validation, support_review, trade_search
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
_SUPPORTS_TESTED = 90  # the most fitting ones first; all of them would take half a minute per skill
_ANOINT_LEVEL = 65  # the oils come from endgame content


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
    main_name = ((main_group or {}).get("gems") or [{}])[0].get("name") or "the main skill"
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
    return cost * rate + float(offence.get("mana_cost_while_channelling") or offence.get("mana_cost_per_s") or 0)


def runs_dry(stats: dict[str, Any]) -> bool:
    _, _, income, pool = mana_use(stats)
    spend = mana_spend(stats)
    # In the campaign packs die in a few uses and a mana flask covers the rest.
    return int(stats["character"].get("level") or 1) >= 45 and spend > 0 and income < 0.6 * spend and pool / (spend - income) < 15


def _seconds(t: float) -> str:
    """A time in whole seconds, never "1 seconds" or "0 seconds"."""
    n = round(t)
    return "under a second" if n < 1 else ("1 second" if n == 1 else f"{n} seconds")


def fix_first(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, stage_type: str | None = None, review: dict[str, Any] | None = None,
    *, equipment_checked: bool = False,
) -> list[dict[str, str]]:
    """Problems and unused things that cost nothing or little to fix. These come before any purchase.

    `review` is a `support_review.review_supports` result for the same build: when it finds the skill runs dry against a
    boss, its measured equal-socket swap replaces the general mana advice."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    char, defence = stats["character"], stats["defense"]
    level = int(char.get("level") or 1)
    out: list[dict[str, str]] = []

    def add(what: str, why: str) -> None:
        out.append({"fix": what, "why": why})

    for w in stats.get("warnings") or []:
        if "Unmet" in w:
            add(w, "What needs it does not work until this is met. Raise the attribute, or use a lower level of the gem named.")
    for line in damage_coverage.for_build(client, build_id).get("counted_but_has_no_effect") or []:
        add(line, "PoB2's damage number counts it anyway, so the real damage is lower until this is fixed.")
    if (spirit := defence.get("spirit_unreserved")) is not None and spirit < 0:
        users = sorted(
            ((g["gems"][0].get("name") or g.get("label") or "?", float(g["spirit_reserved"]))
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
    if review and review.get("starved"):
        cur = review["current"]
        add(
            f"{review['skill']} runs out of mana against a {review['enemy'].lower()}: one use costs {cur['mana_per_use']:g}, "
            f"{cur['mana_back_per_s']:g} mana per second comes back, and a full pool lasts {_seconds(cur['seconds_to_empty'] or 0)}.",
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
    origin = {} if equipment_checked else BUILD_ORIGIN.get(build_id, {})
    for free in stats.get("unused_slots") or []:
        if _EMPTY_ITEM_SLOT.match(free) and (origin.get("missing_items") or (origin.get("check_weapon_sets") and free.startswith("Weapon"))):
            continue
        if "anoint" in free and level < _ANOINT_LEVEL:
            continue
        add(f"Use what is empty: {free}.", "An empty slot is the cheapest upgrade there is.")
    left = optimizer.MAX_ASCENDANCY_POINTS - int(char.get("ascendancy_points_used") or 0)
    if level >= 75 and left > 0 and not BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded"):
        add(f"{left} ascendancy points are not used.", "Ascendancy passives are stronger than normal ones. The Trials give the points.")
    spare = progression_validation.usual_passive_points(level) - int(char.get("passive_points_used") or 0)
    if lost := int(BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") or 0):
        add(
            f"{lost} passive{'' if lost == 1 else 's'} the character has in the game did not load, so this tree is incomplete.",
            "Ask the player to check the tree in game. Passive, attribute and Spirit advice here is not reliable until then.",
        )
    elif level >= 30 and spare >= 5:
        add(f"About {spare} passive points are not used.", "This assumes every campaign quest is done. Some quests give passive points.")
    low_gems: list[str] = []
    for group in _damage_groups(stats):
        gems = group["gems"]
        supports = [g for g in gems if g.get("support") and g.get("name")]
        name = gems[0]["name"]
        # Only as high as the character's Strength, Dexterity and Intelligence allow.
        best = progression_validation.best_gem_level_within(name, level, stats.get("attributes") or {})
        have = int(gems[0].get("level") or 0)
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
        for g in gems:
            row = conn.execute("SELECT availability FROM gems WHERE LOWER(name) = ? ORDER BY availability = 'retired_or_unavailable' LIMIT 1", (str(g.get("name") or "").lower(),)).fetchone()
            if row and row["availability"] == "retired_or_unavailable":
                add(f"Plan to replace {g['name']}.", "It is no longer in the current game: a character from an older league can keep it, but it cannot be found again and may not work as it did. Guides should not use it.")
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
        client, conn, build_id, group_index=group["index"], top_n=8, progression_profile=profile, max_candidates=_SUPPORTS_TESTED,
        max_mana_cost=max_mana_cost, support_sockets=support_review.support_sockets(level, have),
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
        row = {"skill": group["gems"][0]["name"], "support": r["name"], "replaces": r.get("replaces"), "damage_pct": round(100 * gain / dps, 1) if dps else 0.0}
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
            if stats.get("warnings") or stats["offense"].get("main_skill_name") != window["skill"]:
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
) -> dict[str, Any]:
    """At most three next steps for an existing character, from numbers find_upgrades already has. No PoB2 calls.

    Setup problems come first, because measured upgrades assume the build is set up as the game plays it. Only problems the
    numbers show produce a step, so a healthy build gets its best measured change and nothing generic."""
    char, defence = stats["character"], stats["defense"]
    level = int(char.get("level") or 1)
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
        setup.append(step(
            "spirit_overspent", f"Check active buffs and quest rewards against the game. If they match, free at least {math.ceil(-spirit)} Spirit by adjusting reservations.",
            "The selected skills reserve more Spirit than this setup provides." + ("" if defence.get("spirit_from_quests") else " Quest Spirit may be missing from an import."),
            "Unreserved Spirit is 0 or more.", spirit_unreserved=round(float(spirit))))
    if no_effect:
        setup.append(step("counted_but_inactive", "Fix what PoB2 counts but the game does not apply: " + "; ".join(no_effect[:2]),
                          "The damage shown, and every gain measured from it, is too high until this is fixed.", "Re-run find_upgrades after the change."))

    target = RESIST_CAP if level >= 60 else 60 if level >= 45 else 0
    res = {n: float(defence[k]) for n, k in (("Fire", "fire_res"), ("Cold", "cold_res"), ("Lightning", "lightning_res")) if defence.get(k) is not None}
    low = {n: v for n, v in res.items() if v < target}
    stage = feel_audit.resolve_stage_type("campaign_early" if level < 34 else "campaign_late" if level < 65 else "early_maps" if level < 85 else "endgame", level)
    hits = {k: float(v) for k in ("phys", "fire", "cold", "lightning") if (v := defence.get(f"{k}_max_hit"))}
    benchmark = feel_audit.STAGE_TARGETS[stage]["max_hit_floor"]
    if low:
        worst = min(low, key=low.get)
        other["defence"] = step(
            "low_resistance", f"Raise {worst} resistance from {low[worst]:.0f}% to {target}%" + (f" (also low: {', '.join(f'{n} {v:.0f}%' for n, v in low.items() if n != worst)})" if len(low) > 1 else "") + ".",
            f"Measured {worst} resistance is {low[worst]:.0f}%; {target}% is the usual aim at level {level}. Low resistance multiplies every elemental hit taken.",
            "Resistances on gear, runes or passives; the in-game character sheet shows the same numbers.", measured={n: round(v) for n, v in low.items()}, aim=target)
    elif hits and (weakest := min(hits, key=hits.get)) and hits[weakest] < benchmark:
        other["defence"] = step(
            "small_max_hit", f"Raise the biggest {weakest} hit survived with more Life, Energy Shield or mitigation.",
            f"PoB2 says the biggest {weakest} hit survived is {hits[weakest]:,.0f}. A rough benchmark for {stage.replace('_', ' ')} is {benchmark:,.0f}; it is a guide, not a guarantee.",
            "Compare the max hit after each change; best_for_survival lists measured options.", measured_max_hit=round(hits[weakest]), benchmark=benchmark)
    if review and review.get("starved"):
        cur = review["current"]
        fix = review.get("best_swap") if review.get("superior") else None
        other["resource"] = step(
            "mana_shortfall", f"{review['skill']}: swap {fix['remove']} for {fix['add']}." if fix else "Add mana regeneration, mana leech or cost reduction, or carry a mana flask.",
            f"Against a {review['enemy'].lower()} a full pool lasts about {_seconds(cur['seconds_to_empty'] or 0)} of nonstop use.",
            "Use the skill on a boss and watch the mana globe; flasks and pauses are not counted.")
    elif runs_dry(stats):
        _, _, income, pool = mana_use(stats)
        spend = mana_spend(stats)
        other["resource"] = step(
            "mana_shortfall", "Add mana regeneration, mana leech or cost reduction, or lower the skill's gem level.",
            f"Used nonstop, the main skill spends about {spend:.0f} mana per second and {income:.0f} comes back, so a full pool of {pool:.0f} lasts about {_seconds(pool / (spend - income))}. "
            "Real fights have pauses and flasks, so this is the worst case, not your damage.",
            "Hold the skill on a tough enemy and watch the mana globe.")
    if spare >= 5 and not unmet:
        other["cheap"] = step("unspent_passives", f"Spend about {spare} unused passive points.",
                              "Unspent points give nothing. This assumes every quest that gives points is done.",
                              "next_passives lists measured choices near the current tree.", points=spare)
    empty = [s.split(":")[0] for s in stats.get("unused_slots") or [] if _EMPTY_ITEM_SLOT.match(s)]
    if empty and not check_gear and "cheap" not in other:
        slots = ["Weapon 2 (quiver)" if s == "Weapon 2" and "Weapon 2: no quiver" in stats["unused_slots"] else s for s in empty[:3]]
        other["cheap"] = step("empty_slot", f"Try compatible drops in {', '.join(slots)}.", "These slots appear empty in the selected setup.",
                              "Check the active weapon set and compare the result before keeping the change.", slots=empty)

    held = bool(setup)
    if not held:
        pool = (tough or []) if goal == "survival" else []
        pick = next((r for r in [*pool, *(ranked or [])] if _change(r)), None)
        if pick:
            pick = {**pick, "change": _change(pick)}
            gain = {k: pick[k] for k in ("damage_pct", "toughness_pct") if k in pick}
            trade_off = [t for t in (pick.get("warning"), pick.get("needs_respec")) if t]
            for metric, amount in gain.items():
                label = metric.removesuffix("_pct")
                if amount < 0 and f"Lowers {label} by" not in (pick.get("warning") or ""):
                    trade_off.append(f"Lowers {label} by {-amount:.1f}%.")
            other["measured"] = step(
                "measured_change", (f"Test a replacement for {pick['slot']} on a copy." if can_trade and "slot" in pick else pick["change"] + "."),
                "Measured on this build in PoB2: " + ", ".join(f"{k.split('_')[0]} {v:+.1f}%" for k, v in gain.items())
                + (f" ({pick['damage_includes']})" if pick.get("damage_includes") else "") + ". One change on its own; gains do not add up.",
                ("Look for the listed stats in drops and crafts." if not can_trade and "slot" in pick else
                 "Compare a candidate's stats with look_for before paying." if "slot" in pick else "Re-check the numbers after the change."),
                measured=gain, **({"trade_off": " ".join(trade_off)} if trade_off else {}),
                **({"look_for": pick["look_for"]} if pick.get("look_for") else {}))
    order = ("resource", "defence", "cheap", "measured") if goal == "damage" else ("defence", "resource", "cheap", "measured")
    steps = [*setup, *(other[k] for k in order if k in other)][:_ADVICE_STEPS]
    return {
        "next_steps": [{"step": i, **s} for i, s in enumerate(steps, 1)],
        **({"purchases_held_back": "Fix the setup first: measured upgrades assume the build works as shown, so none is suggested yet."} if held else {}),
        **({} if steps else {"note": "No setup problem or clear measured gain was found."}),
    }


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
) -> dict[str, Any]:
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
    stats = client.call("get_stats", build_id=build_id)["stats"]
    level = int(stats["character"].get("level") or 1)
    stage = "endgame" if level >= 85 else "early_maps" if level >= 65 else "campaign_late" if level >= 34 else "campaign_early"
    coverage = damage_coverage.for_build(client, build_id)
    missing = [m["mechanic"] for m in coverage.get("mechanics") or [] if m["needs_answer"] and m["mechanic"] != "Damage"]
    found_combo = find_impale_combo(client, build_id) if "Impale" in missing else None
    # Only a combo of the main skill, as the build uses it, replaces PoB2's damage. Anything else is reported, not used.
    combo = found_combo if found_combo and found_combo.get("available") else None

    def weighed(r: dict[str, Any]) -> float:
        return _weight(r, goal)

    nothing: dict[str, Any] = {"upgrades": [], "already_fine": [], "not_checked": {}, "now": None}
    gear = gear_upgrades(client, build_id, goal, budget, stage, league, can_trade=can_trade) if "gear" in areas else nothing
    anoint = anoint_upgrades(client, conn, build_id, goal, top=8 if combo else 5) if "anoint" in areas and level >= _ANOINT_LEVEL else nothing
    window = {}
    if stats["offense"].get("main_skill_name") == "Essence Drain":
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
        ranked.append({"change": change, "cost": f"oils: {', '.join(r['oils'])}", "now": anoint["now"], **{k: v for k, v in r.items() if k != "oils"}})

    main = next((g for g in _damage_groups(stats) if g.get("is_main")), None)
    supports: list[dict[str, Any]] = []
    # Against a boss, a skill that runs dry gains more from a cheaper link than from more damage per use.
    review = support_review.review_supports(client, conn, build_id, stats) if "supports" in areas and main and not combo and not window else None
    if review and review.get("superior"):
        best, cur = review["best_swap"], review["current"]
        ranked.append({
            "change": f"{review['skill']}: swap {best['remove']} for {best['add']}",
            "cost": "a support gem",
            "damage_pct": round(100 * (best["fight_dps"] / cur["fight_dps"] - 1), 1) if cur["fight_dps"] else 0.0,
            "damage_includes": f"a {review['fight_seconds']:g} s fight against a {review['enemy'].lower()}, with the mana running out",
            "why": review["fix"],
        })  # fmt: skip
    if "supports" in areas:
        indexes = [combo["args"]["extract_group"], combo["args"]["impale_group"]] if combo else [main["index"]] if main else []
        if combo or stats["offense"].get("combined_dps", 0) > 0:
            for group in (g for i in indexes for g in _damage_groups(stats) if g["index"] == i):
                dry = group.get("is_main") and (runs_dry(stats) or bool(review and review.get("starved")))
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
                if dry and review and review.get("superior"):
                    # The measured swap above is the support change for this skill; damage-only picks cost mana it lacks.
                    found = [r for r in found if r["support"] != review["best_swap"]["add"]]
                    supports += found[:3]
                    found = []
                if found:
                    s = found[0]
                    change = f"{s['skill']}: " + (f"swap {s['replaces']} for {s['support']}" if s["replaces"] else f"add {s['support']}")
                    ranked.append({"change": change, "cost": s.get("cost", "a support gem"), **{k: s[k] for k in ("damage_pct", "damage_includes", "warning", "window_dps", "window_mana_per_second") if k in s}})
                    supports += found[1:4]
    passives: list[dict[str, Any]] = []
    passive_note: str | None = None
    points_left = max(0, progression_validation.usual_passive_points(level) - int(stats["character"].get("passive_points_used") or 0))
    if "passives" in areas:
        objective = {"balanced": "balanced", "damage": "dps", "survival": "ehp"}[goal]
        tree = optimizer.optimize_passives(client, conn, build_id, max_distance=5, objective=objective, top_n=5, max_candidates=30)
        passive_note = tree.get("attribute_warning")
        passives = [
            {
                "passive": n["name"], "points": n["points_cost"], "scope": "Whole path including travel nodes", "damage_pct": round(n["pct_dps"], 1), "toughness_pct": n["pct_ehp"], "gives": n["stats"],
                **({"warning": n["warning"]} if n.get("warning") else {}),
                **({"needs_respec": f"Needs {n['points_cost']} points and about {points_left} are free: take them from weaker passives (a respec costs gold)."}
                   if n["points_cost"] > points_left and not BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") else {}),
            }
            for n in tree["top_nodes"]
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
    fixes = fix_first(client, conn, build_id, review=review, equipment_checked=equipment_checked)
    if runs_dry(stats) or (review and review.get("starved")):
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
                         no_effect=coverage.get("counted_but_has_no_effect") or [], can_trade=can_trade, equipment_checked=equipment_checked),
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
        **({"action_window": window, "window_scope": (
            "Shortlisted gear, anoints and links rechecked on the same timed rotation. Passives use the selected view only. "
            "Check mana per second before keeping the change." if window.get("best") else
            "Timed rotation unavailable. All rankings use the selected view only.")} if window else {}),
        **({"support_review": review} if review and review.get("starved") else {}),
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
            "A support with `uses_free_socket` goes into an empty support socket. Items in `look_for` are realistic, "
            "not perfect, rolls. Check `advice` and `fix_first` before acting on a ranking. "
            + ("Trade links are searches. Check price and availability before spending." if can_trade else
               "Use the listed stats to compare drops and crafts.")
            + (" Supports and passives are ranked without the mechanics in damage_not_counted or Impale, so check them before recommending." if missing else "")
        ),
    }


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
