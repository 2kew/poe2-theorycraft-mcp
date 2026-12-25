"""Give a build realistic rare gear for its level and budget, and spend its passive points.

Inventing a full set of items by hand is where most guides went wrong: impossible mods, missing resistances, empty flasks.
Here every line comes from the game's own list of what the base can roll at that level.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from typing import Any

from poe2_mcp import damage_coverage, db, feel_audit, gear_validation, guide_preflight, item_classes, progression_validation, skill_sources, upgrades
from poe2_mcp.pob_client import PoB2Client

# price: (tiers below the best one, useful (prefixes, suffixes))
PRICES = {"cheap": (4, (1, 2)), "medium": (2, (2, 2)), "expensive": (1, (3, 3))}
_SLOTS = {
    "Body Armour": "Body Armour", "Helmet": "Helmet", "Gloves": "Gloves", "Boots": "Boots", "Belt": "Belt",
    "Ring 1": "Ring", "Ring 2": "Ring", "Amulet": "Amulet", "Weapon 1": "", "Weapon 2": "",
}  # fmt: skip
_BASE_MAY_BE_ANY = ("Belt", "Ring", "Amulet", "Quiver")
_CHARMS = ("Thawing Charm", "Stone Charm", "Staunching Charm", "Silver Charm", "Antidote Charm")  # freeze, stun, bleeding, slow, poison
# Where a class starts on the tree decides which attributes its armour and skills usually need.
_CLASS_ATTRIBUTES = {
    "Warrior": ("str",), "Marauder": ("str",), "Ranger": ("dex",), "Huntress": ("dex",), "Witch": ("int",), "Sorceress": ("int",),
    "Mercenary": ("str", "dex"), "Duelist": ("str", "dex"), "Druid": ("str", "int"), "Templar": ("str", "int"), "Monk": ("dex", "int"), "Shadow": ("dex", "int"),
}  # fmt: skip
_RUNE_QUALITY = {"cheap": "", "medium": "Greater ", "expensive": "Perfect "}
_RUNE_RE = re.compile(r"(Lesser |Greater |Perfect )?\w+ Rune")
_RUNES_FROM_LEVEL = 30  # sockets have to be added by hand, which is not worth it on gear that lasts an hour
WEAPON_KINDS = ("Bow", "Crossbow", "Claw", "Dagger", "Flail", "One Hand Axe", "One Hand Mace", "One Hand Sword", "Quarterstaff", "Spear", "Talisman", "Two Hand Axe", "Two Hand Mace", "Two Hand Sword", "Trap")
_MANA_REGEN = "#% increased mana regeneration rate"
_CHAOS = "#% to chaos resistance"
_MOVEMENT = "#% increased movement speed"
_SPIRIT = "# to spirit"
_LIFE = "# to maximum life"
_ES = "# to maximum energy shield"
_MINION_LEVELS = "# to level of all minion skills"


def _plain(conn: sqlite3.Connection, slot: str, base: str, item_level: int, rarity: str = "RARE") -> str:
    row = conn.execute("SELECT implicit FROM bases WHERE name = ? LIMIT 1", (base,)).fetchone()
    implicits = [upgrades.middle_roll(line) for line in str(row["implicit"] if row else "").splitlines() if line.strip()]
    name = f"Suggested {slot}\n" if rarity == "RARE" else ""
    return "\n".join([f"Rarity: {rarity}", f"{name}{base}", f"Item Level: {item_level}", f"Implicits: {len(implicits)}", *implicits])


def _base_options(conn: sqlite3.Connection, item_class: str, level: int, attributes: dict[str, float], class_name: str) -> list[str]:
    """The best base of each defence type that suits the class and that the character can wear. Jewellery has no such types."""
    rows = conn.execute(
        "SELECT name, sub_type, req_str, req_dex, req_int FROM bases WHERE item_class = ? AND req_level <= ? "
        "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC",
        (item_class, max(level, 1)),
    ).fetchall()
    if item_class in _BASE_MAY_BE_ANY:
        return [r["name"] for r in rows]
    defences = {{"str": "Armour", "dex": "Evasion", "int": "Energy Shield"}[a] for a in _CLASS_ATTRIBUTES.get(class_name, ())}
    out: dict[str, str] = {}
    for r in rows:
        if defences and not set(str(r["sub_type"]).split("/")) <= defences:
            continue
        fits = all((r[f"req_{a}"] or 0) <= float(attributes.get(a) or 0) for a in ("str", "dex", "int"))
        if fits and r["sub_type"]:
            out.setdefault(r["sub_type"], r["name"])
    return list(out.values())


def _state(client: PoB2Client, build_id: str) -> dict[str, Any]:
    return client.call("measure_changes", build_id=build_id, drafting=True, changes=[])["baseline"]


def stage_for(level: int, price: str = "medium") -> str:
    """The kind of guide stage a character of this level and price belongs to."""
    if level < 65:
        return "campaign_early" if level < 34 else "campaign_late"
    if level < 80 or price == "cheap":
        return "early_maps"
    return "pinnacle" if price == "expensive" and level >= 90 else "endgame"


def _weights(goal: str, now: dict[str, Any], stage: str) -> tuple[tuple[float, float], bool]:
    """((damage, toughness) weights, whether the biggest hit matters more than average toughness).

    `balanced` looks at what the stage needs. Damage that is already plenty does not help a character that dies to one hit.
    """
    if goal != "balanced":
        return upgrades.GOALS[goal], goal == "survival"
    need = feel_audit.STAGE_TARGETS[stage]
    hit, dps = now["phys_max_hit"] / need["max_hit_floor"], now["dps"] / need["dps_floor"]
    if hit < 1 and hit <= dps:
        return upgrades.GOALS["survival"], True
    if dps < 1 and dps < hit:
        return upgrades.GOALS["damage"], False
    return upgrades.GOALS["balanced"], hit < 1.5


def best_weapon_base(client: PoB2Client, conn: sqlite3.Connection, build_id: str, weapon_types: list[str], spare: float = 0) -> str | None:
    """The base of these weapon types that gives the main skill the most damage at the character's level. `spare`: attribute points
    the tree and gear, still to come, can surely add; without it a base above what the skill gem itself needs is passed over."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    level = int(stats["character"].get("level") or 1)
    have = {a: float((stats.get("attributes") or {}).get(a) or 0) for a in ("str", "dex", "int")}
    options: list[str] = []
    for kind in weapon_types:
        rows = conn.execute(
            "SELECT name, req_str, req_dex, req_int FROM bases WHERE item_class = ? AND req_level <= ? "
            "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC",
            (kind, max(level, 1)),
        ).fetchall()
        # The newest bases, and also the best ones the character can already hold: those can be older ones.
        holdable = [r for r in rows if all((r[f"req_{a}"] or 0) <= have[a] for a in have)]
        options += list(dict.fromkeys([r["name"] for r in rows[:8]] + [r["name"] for r in holdable[:3]]))
    if not options:
        return None
    res = client.call("measure_changes", build_id=build_id, drafting=True, changes=[{"slot": "Weapon 1", "raw": _plain(conn, "Weapon 1", b, level)} for b in options])
    # A base the character cannot hold yet is no option; the shortfall the skill gem causes itself is the same for all.
    short = [sum((r.get("unmet") or {}).values()) for r in res["results"]]
    fits = [i for i in range(len(options)) if short[i] <= min(short) + spare]
    best = max(fits, key=lambda i: res["results"][i]["dps"])
    return options[best] if res["results"][best]["dps"] > 0 else None


def equip_best_shield(client: PoB2Client, conn: sqlite3.Connection, build_id: str) -> str | None:
    """Wear the plain shield base that gives the main skill the most damage (then toughness) in the off hand, and return its name.

    Shield attacks take their damage from the shield's Armour, so a base is measured, not assumed. None if no shield fits the level."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    level = int(stats["character"].get("level") or 1)
    have = {a: float((stats.get("attributes") or {}).get(a) or 0) for a in ("str", "dex", "int")}
    rows = conn.execute(
        f"SELECT name, sub_type, req_str, req_dex, req_int FROM bases WHERE item_class IN {item_classes.SHIELD_SQL} AND req_level <= ? "
        "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name",
        (max(level, 1),),
    ).fetchall()
    newest: dict[str, str] = {}
    for r in rows:
        newest.setdefault(str(r["sub_type"]), r["name"])
    holdable = [r["name"] for r in rows if all((r[f"req_{a}"] or 0) <= have[a] for a in have)]
    options = list(dict.fromkeys([*newest.values(), *holdable[:3]]))
    if not options:
        return None
    res = client.call("measure_changes", build_id=build_id, drafting=True, changes=[{"slot": "Weapon 2", "raw": _plain(conn, "Weapon 2", b, level)} for b in options])["results"]
    short = [sum((r.get("unmet") or {}).values()) for r in res]
    fits = [i for i in range(len(options)) if short[i] <= min(short)]
    best = max(fits, key=lambda i: (round(float(res[i]["dps"]), 1), float(res[i].get("ehp") or 0)))
    client.call("equip_item", build_id=build_id, slot_name="Weapon 2", raw_text=_plain(conn, "Weapon 2", options[best], level))
    return options[best]


def _sockets(conn: sqlite3.Connection, slot: str, base: str) -> tuple[int, set[str]]:
    """(usual number of rune sockets, names of the rune tables that apply)"""
    row = conn.execute("SELECT item_class, sub_type, raw_json FROM bases WHERE name = ? LIMIT 1", (base,)).fetchone()
    if not row or row["item_class"] in (*_BASE_MAY_BE_ANY, "Flask", "Charm", "Jewel"):
        return 0, set()
    raw = json.loads(row["raw_json"])
    tables = gear_validation._rune_slots({"type": row["item_class"], "subType": row["sub_type"], "weapon": raw.get("weapon"), "armour": raw.get("armour")})
    if not slot.startswith("Weapon"):
        tables.add("armour")
    two = slot == "Body Armour" or bool((raw.get("tags") or {}).get("twohand")) or row["item_class"] in ("Bow", "Crossbow")
    return 2 if two else 1, tables


def _with_runes(client: PoB2Client, conn: sqlite3.Connection, build_id: str, slot: str, base: str, raw: str, level: int, price: str, stage: str, target_resist: int) -> tuple[str, str]:
    """The same item with one kind of ordinary rune in every socket, and that rune's name: first against missing resistances, then what measures best."""
    count, tables = _sockets(conn, slot, base)
    if level < _RUNES_FROM_LEVEL or not count:
        return raw, ""
    wanted = _RUNE_QUALITY[price]
    marks = ",".join("?" * len(tables))
    names = [
        r["name"] for r in conn.execute(f"SELECT DISTINCT name FROM runes WHERE rune_type = 'Rune' AND level_req <= ? AND item_type IN ({marks}) ORDER BY name", (level, *sorted(tables)))
        if (m := _RUNE_RE.fullmatch(r["name"])) and (m[1] or "") == wanted
    ]
    if not names:
        return raw, ""

    def filled(rune: str) -> str:
        sockets = "\n".join([f"Sockets: {' '.join('S' * count)}", *[f"Rune: {rune}"] * count])
        return re.sub(r"(?m)^Implicits: ", f"{sockets}\nImplicits: ", raw, count=1)

    now = _state(client, build_id)
    weights, hit_matters = _weights("balanced", now, stage)
    res = client.call("measure_changes", build_id=build_id, drafting=True, hit_matters=hit_matters, changes=[{"slot": slot, "raw": raw}, *[{"slot": slot, "raw": filled(n)} for n in names]])
    plain, rows = res["results"][0], res["results"][1:]

    def rank(row: dict[str, Any]) -> tuple[float, float]:
        return -sum(max(0, target_resist - row["resists"][k]) for k in upgrades.RESIST_TEMPLATES), upgrades.score(row, plain, weights)

    best = max(range(len(names)), key=lambda i: rank(rows[i]))
    if rank(rows[best]) <= rank(plain) or guide_preflight.validate_raw_item(filled(names[best]))["obtainable"] is False:
        return raw, ""
    return filled(names[best]), names[best]


def _shown(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "damage": round(row.get("reported_dps", row["dps"]), 1), "life": round(row["life"]), "energy_shield": round(row["energy_shield"]),
        "physical_hit_survived": round(row["phys_max_hit"]), "resistances": {k: round(v) for k, v in row["resists"].items()},
    }  # fmt: skip


def equip_realistic_gear(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    price: str = "medium",
    slots: list[str] | None = None,
    weapon_base: str | None = None,
    replace: bool = False,
    stage: str | None = None,
) -> dict[str, Any]:
    if price not in PRICES:
        raise ValueError(f"price is one of {', '.join(PRICES)}.")
    if unknown := set(slots or ()) - set(_SLOTS):
        raise ValueError(f"Unknown slot {', '.join(sorted(unknown))}. Use {', '.join(_SLOTS)}.")
    tiers_below, useful = PRICES[price]
    stats = client.call("get_stats", build_id=build_id)["stats"]
    level = int(stats["character"].get("level") or 1)
    stage = stage or stage_for(level, price)
    target_resist = 75 if level >= 60 else 60 if level >= 45 else 30
    worn = stats.get("equipment") or {}
    before = _state(client, build_id)
    skipped: dict[str, str] = {}

    named = conn.execute("SELECT req_level FROM bases WHERE name = ?", (weapon_base,)).fetchone() if weapon_base else None
    if named and int(named["req_level"] or 0) > level:
        raise ValueError(f"{weapon_base} needs level {named['req_level']}, and the character is level {level}. Give the weapon type instead (for example 'Bow'), and the best base for this level is chosen.")
    if weapon_base and not named:
        try:
            kind = db.weapon_class(weapon_base)
        except ValueError:
            raise ValueError(f"'{weapon_base}' is not an item base or a weapon type. Find one with search_bases_and_runes.") from None
        weapon_base = best_weapon_base(client, conn, build_id, [kind])
        if not weapon_base:
            raise ValueError(f"The main skill deals no damage with a {kind}. Set the main skill first, and use a weapon type it works with (`weapon_types` in search_gems).")

    main_hand = weapon_base or (worn.get("Weapon 1") or {}).get("base_name")
    bow = bool(conn.execute("SELECT 1 FROM bases WHERE item_class = 'Bow' AND name = ?", (main_hand or "",)).fetchone())

    todo: list[str] = []
    for slot in slots or _SLOTS:
        item = worn.get(slot)
        if item and not replace and not (slot == "Weapon 1" and weapon_base):
            continue
        if item and str(item.get("rarity")).upper() in ("UNIQUE", "RELIC") and not (slots and slot in slots):
            skipped[slot] = "A unique is worn there. Name the slot in `slots` to replace it."
            continue
        if slot == "Weapon 1" and not (weapon_base or item):
            skipped[slot] = "Give `weapon_base`: a base the main skill can use, from search_bases_and_runes with max_level."
            continue
        if slot == "Weapon 2" and not item and not bow:
            if slots and slot in slots:
                skipped[slot] = "Equip a plain off hand (shield, focus, quiver or second weapon) there first, then run this again with replace=true."
            continue
        todo.append(slot)

    # 1. Plain bases everywhere, so that every mod is valued on a dressed character.
    attributes = {k.lower()[:3]: v for k, v in (stats.get("attributes") or {}).items() if isinstance(v, (int, float))}
    bases: dict[str, str] = {}
    for slot in todo:
        if slot == "Weapon 1" and weapon_base:
            base: str | None = weapon_base
        elif slot.startswith("Weapon") and worn.get(slot):
            base = worn[slot]["base_name"]
        else:
            options = _base_options(conn, "Quiver" if slot == "Weapon 2" else _SLOTS[slot], level, attributes, str(stats["character"].get("class_name")))
            changes = [{"slot": slot, "raw": _plain(conn, slot, b, level)} for b in options]
            weights, hit_matters = _weights("balanced", before, stage)
            res = client.call("measure_changes", build_id=build_id, drafting=True, changes=changes, hit_matters=hit_matters) if options else None
            ranked = sorted(zip(options, res["results"]), key=lambda p: -upgrades.score(p[1], res["baseline"], weights)) if res else []
            base = ranked[0][0] if ranked else None
        if not base:
            skipped[slot] = "No base fits the character's level and attributes."
            continue
        bases[slot] = base
        client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=_plain(conn, slot, base, level))

    # 2. Mods, one slot after the other: first what is still missing, then what helps most.
    def worth(now: dict[str, Any]) -> dict[str, Any]:
        (dps_weight, ehp_weight), hit_matters = _weights("balanced", now, stage)
        return {i["key"]: i for i in client.call("trade_weights", build_id=build_id, drafting=True, dps_weight=dps_weight, ehp_weight=ehp_weight, hit_matters=hit_matters)["items"]}

    measured: dict[str, Any] = {}
    valued_for: Any = None
    uncounted = {i["line"] for i in client.call("audit_unparsed_mods", build_id=build_id)["items"] if damage_coverage.mechanics_of(i["line"])}
    equipped: list[dict[str, Any]] = []
    raws: dict[str, str] = {}
    dressed = client.call("get_stats", build_id=build_id)["stats"]
    dry = upgrades.runs_dry(dressed)
    # Minion damage grows fastest with minion gem levels, and Spirit pays for more minions. PoB2's per-line weights miss both.
    summoner = bool((dressed.get("offense") or {}).get("minion"))
    for slot, base in bases.items():
        now = _state(client, build_id)
        # What helps most changes while the character gets dressed: once it hits hard enough, toughness is worth more.
        if (wanted := _weights("balanced", now, stage)) != valued_for:
            measured, valued_for = worth(now), wanted
        missing = sorted((k for k in upgrades.RESIST_TEMPLATES if now["resists"][k] < target_resist), key=lambda k: now["resists"][k])
        force = [upgrades.RESIST_TEMPLATES[k] for k in missing[:2]] if not slot.startswith("Weapon") else []
        if not missing and not slot.startswith("Weapon") and now["resists"]["Chaos"] < feel_audit.STAGE_TARGETS[stage]["chaos_res_floor"] and level >= 65:
            force = [_CHAOS]
        unmet = now["unmet"] or {}
        force = [upgrades.ATTR_TEMPLATES[name] for name in sorted(unmet, key=lambda n: -unmet[n])[:1]] + force
        if level >= 45 and not slot.startswith("Weapon"):
            # From the late campaign on, every armour piece and jewel needs the pool that one-shots are measured against.
            # PoB2's averaged toughness often prefers evasion or armour lines, and the character then dies to the first big hit.
            force.append(_ES if now["energy_shield"] > now["life"] else _LIFE)
        if slot == "Boots":
            force.insert(0, _MOVEMENT)
        if now["spirit"] < 0:
            force.insert(0, _SPIRIT)
        if summoner:
            force[:0] = [_MINION_LEVELS] + ([_SPIRIT] if _SLOTS.get(slot) in ("Amulet", "Body Armour") and _SPIRIT not in force else [])
        if dry and _SLOTS.get(slot) in ("Ring", "Amulet"):
            force.append(_MANA_REGEN)  # the ranking counts mana from level 45 only, and rings and amulets are where it rolls
        item = dict(measured.get(slot) or {"base_name": base, "lines": []})
        capped = {upgrades.RESIST_TEMPLATES[k] for k in upgrades.RESIST_TEMPLATES if k not in missing}
        # More of a resistance that is already at its maximum does nothing.
        item["weights"] = [w for w in item.get("weights") or [] if upgrades.trade_template(w["text"]) not in capped]
        item["lines"] = []
        plan = upgrades.realistic_item(item, level, uncounted, tuple(force), tiers_below=tiers_below, useful=useful)
        raw = "\n".join([_plain(conn, slot, base, level), *[line["text"] for line in (plan or {"lines": []})["lines"]]])
        checked = guide_preflight.validate_raw_item(raw)
        if plan is None or checked["obtainable"] is False:
            skipped[slot] = "Only the plain base is equipped, because no useful mod could be measured for it." if plan is None else checked["findings"][0]["message"]
            continue
        client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=raw)
        raws[slot] = raw
        equipped.append({"slot": slot, "base": base, "mods": [line["text"] for line in plan["lines"]]})
    for row in equipped:  # last, when it is clear what the whole set still lacks
        slot = row["slot"]
        raw, rune = _with_runes(client, conn, build_id, slot, row["base"], raws[slot], level, price, stage, target_resist)
        if rune:
            client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=raw)
            row["rune"] = rune

    # 3. Flasks and charms are cheap and always forgotten.
    if not slots:
        fresh = client.call("get_stats", build_id=build_id)["stats"]
        free = " ".join(fresh.get("unused_slots") or [])
        for slot, kind in (("Flask 1", "Life"), ("Flask 2", "Mana")):
            row = conn.execute("SELECT name FROM bases WHERE item_class = 'Flask' AND sub_type = ? AND req_level <= ? ORDER BY req_level DESC LIMIT 1", (kind, max(level, 1))).fetchone()
            worn = (fresh.get("equipment") or {}).get(slot) or {}
            # An earlier stage's flask is replaced by the newest one of the level; a unique flask stays.
            outgrown = bool(worn) and str(worn.get("rarity")).upper() != "UNIQUE" and row is not None and worn.get("base_name") != row["name"]
            if (f"{slot}: empty" in free or outgrown) and row:
                client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=_plain(conn, slot, row["name"], level, "NORMAL"))
                equipped.append({"slot": slot, "base": row["name"], "mods": []})
        if found := re.search(r"Charms: (\d) of (\d) used", free):
            wearing = {str(i.get("base_name")) for s, i in (fresh.get("equipment") or {}).items() if s.startswith("Charm")}
            empty = [s for s in ("Charm 1", "Charm 2", "Charm 3")[: int(found[2])] if s not in (fresh.get("equipment") or {})]
            usable = [r["name"] for r in conn.execute("SELECT name FROM bases WHERE item_class = 'Charm' AND req_level <= ?", (max(level, 1),))]
            for slot, charm in zip(empty, [c for c in _CHARMS if c in usable and c not in wearing]):
                client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=_plain(conn, slot, charm, level, "NORMAL"))
                equipped.append({"slot": slot, "base": charm, "mods": []})

    after = _state(client, build_id)
    out = {
        "build_id": build_id,
        "price": price,
        "equipped": equipped,
        "before": _shown(before),
        "after": _shown(after),
        "still_to_fix": upgrades.fix_first(client, conn, build_id),
        "what_this_is": (
            "Example items with mods that can roll on these bases at this level, not items seen for sale. They show the player what to look for; "
            "the published guide adds a trade search for each. Improve them with equip_item."
        ),
    }
    if skipped:
        out["skipped"] = skipped
    if lost := int(upgrades.BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") or 0):
        # A live character whose tree did not load in full: its points are spent in the game, not free here.
        out["do_this_first"] = (
            f"{lost} passive{'' if lost == 1 else 's'} the character has in the game did not load, so this tree is incomplete and the points are not free. "
            "Check the tree in the game before trusting attribute-based choices, and do not spend points here."
        )
    elif int(stats["character"].get("passive_points_used") or 0) < 0.5 * (level - 1):
        out["do_this_first"] = (
            "Most passive points are unspent. They give the attributes that armour needs, so weak bases were chosen. "
            "Spend the points (spend_passive_points), then run this again with replace=true."
        )
    if after["unmet"]:
        out["attributes_missing"] = (
            "The character lacks " + ", ".join(f"{v:g} {k}" for k, v in after["unmet"].items()) + " for its gems or items, so the game would not let it use them. "
            "Take attribute passives (spend_passive_points), lower the gem levels, or pick other bases."
        )
    if after["dps"] <= 0:
        out["warning"] = "The main skill deals no damage in PoB2, so only defensive mods could be chosen. Set the main skill and a weapon it can use, then run this again with replace=true."
    return out


_REACH = 8  # steps to a notable; looked for further away only while nothing nearer helps and many points are left
_LEAST_GAIN = 0.05  # percent per point; less is noise


_FOCUS_TAGS = ("minion", "spell", "attack", "projectile", "melee", "fire", "cold", "lightning", "chaos", "physical", "totem", "trap", "bow", "crossbow", "spear", "mace", "staff", "quarterstaff", "slam", "strike", "warcry", "banner")
# A granted skill that only works off another kind of skill ("Your Slams Trigger...", "Your placed Banners...").
# Only where a sentence starts with it: "...Consumed by your Strikes" is a skill the player presses.
_NEEDS_RE = re.compile(r"(?:^|[.!] )Your (?:placed )?(slam|strike|banner|warcry|totem|curse|minion|spell|trap)s?\b", re.I)


def _needs(conn: sqlite3.Connection, skill: str) -> set[str]:
    row = conn.execute("SELECT description FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill,)).fetchone()
    return {m.lower() for m in _NEEDS_RE.findall(str(row["description"] if row else ""))}


def _focus_words(conn: sqlite3.Connection, skill: str | None) -> set[str]:
    """Words a passive that helps this skill tends to use: its kind (minion, spell, attack...) and its damage types."""
    if not skill:
        return set()
    # PoB2 names some minion skills after the minion's base type, e.g. "Skeletal Sniper Minion".
    plain = re.sub(r"\s+Minion$", "", skill_sources.gem_name(skill.strip()))
    row = conn.execute("SELECT tags_json, gem_type FROM gems WHERE name IN (?, ?) AND gem_type != 'Support' LIMIT 1", (skill, plain)).fetchone()
    if not row:
        return set()
    tags = {str(t).lower() for t in json.loads(row["tags_json"] or "[]")} | {str(row["gem_type"] or "").lower()}
    return {t for t in _FOCUS_TAGS if t in tags}


def build_kinds(conn: sqlite3.Connection, stats: dict[str, Any]) -> set[str]:
    """The kinds of every enabled active skill in the build (slam, banner, curse, spell...), the words a granted skill
    such as "Your placed Banners..." needs one of."""
    kinds: set[str] = set()
    offense = stats.get("offense") or {}
    if offense.get("poison_chance") or offense.get("poison_dps"):
        kinds.add("applies_poison")
    for group in stats.get("skills") or []:
        if group.get("enabled") is False:
            continue
        for gem in group.get("gems") or []:
            if gem.get("support") or gem.get("enabled") is False or not gem.get("name"):
                continue
            row = conn.execute("SELECT tags_json, gem_type FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill_sources.gem_name(gem["name"]),)).fetchone()
            if row:
                tags = {str(t).lower() for t in json.loads(row["tags_json"] or "[]")} | {str(row["gem_type"] or "").lower()}
                kinds |= tags & (set(_FOCUS_TAGS) | {"curse"})
    return kinds


def _useless(conn: sqlite3.Connection, option: dict[str, Any], focus: set[str]) -> bool:
    """Prefer passives whose prerequisites the current build can meet."""
    if option.get("name") == "Lethal Venom" and "applies_poison" not in focus:
        return True
    for line in (str(s) for s in option.get("stats") or []):
        granted = re.match(r"Grants Skill: (.+)", line.strip(), re.I)
        if granted and (needs := _needs(conn, granted.group(1).strip())) and not needs & focus:
            return True
    return False


def skill_tags(conn: sqlite3.Connection, stats: dict[str, Any]) -> set[str]:
    """Every tag and gem type of the enabled active skills (granted ones included): 'hazard', 'attack', 'minion'..."""
    tags: set[str] = set()
    for group in stats.get("skills") or []:
        if group.get("enabled") is False:
            continue
        for gem in group.get("gems") or []:
            if gem.get("support") or gem.get("enabled") is False or not gem.get("name"):
                continue
            row = conn.execute("SELECT tags_json, gem_type FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill_sources.gem_name(gem["name"]),)).fetchone()
            if row:
                tags |= {str(t).lower() for t in json.loads(row["tags_json"] or "[]")} | {str(row["gem_type"] or "").lower()}
    return tags


# A line that only works through a kind of skill: (pattern, the tags any one of which the build needs, what to call it).
_NEEDS_KIND = (
    (re.compile(r"\bhazards?\b", re.I), {"hazard"}, "Hazards"),
    # "Skills detonated by Detonators": what gets detonated is a Hazard, a Grenade or what a Detonator sets off. A line that
    # makes skills Detonators ("Area Fire Skills are Detonators") creates one and is judged by the skills it names.
    (re.compile(r"\bdetonat(?:e|es|ed|ing|ion)\b", re.I), {"hazard", "grenade", "detonator"}, "Hazards, Grenades or Detonators"),
    (re.compile(r"\b(?:companions?|minions?)\b", re.I), {"minion", "companion"}, "Companions or Minions"),
    (re.compile(r"\btotems?\b", re.I), {"totem"}, "Totems"),
    (re.compile(r"\btraps?\b", re.I), {"trap"}, "Traps"),
    *((re.compile(rf"(?<!non-)\b{e} skills\b", re.I), {e}, f"{e.title()} skills") for e in ("fire", "cold", "lightning", "chaos", "physical")),
)
# Header lines that carry no effect of their own ("You discovered Maligaro's Workshop...:", "Target: Cadigan's Forge",
# "Maligaro's Perfection"): they neither make a passive useful nor useless.
_HEADER_RE = re.compile(r":\s*$|^Target: |^[A-Z][\w']*(?:\s+[A-Z][\w']*)*$")
# Attack wording that does not need the player's own Attacks: Attack and Cast Speed, another unit's Attacks (minions,
# companions, allies, totems), or defence against the Attacks of enemies.
_ATTACK_NOT_OWN_RE = re.compile(
    r"\battack and cast\b|\bcast speed\b|\b(?:allies|allied|minions?|companions?|totems?)\b"
    r"|\b(?:block|evade|avoid|dodge|deflect)\w*\s+(?:\w+\s+){0,2}attack|\battack\w*\s+(?:\w+\s+){0,3}(?:taken|against you)\b"
    r"|\benem(?:y|ies)\b[^.]*\battacks?\b|\bhit by\b[^.]*\battack|\bfrom (?:enemy )?attacks?\b|\battackers?\b",
    re.I,
)


def _dead_line(raw: str, tags: set[str], judged: str | None = None) -> str | None:
    """Why one passive line does nothing for skills with `tags`, "" for a header line with no effect, None when it can help.
    `judged`: the line as its kind is read, without the names of skills the passive grants."""
    if re.search(r"passive skill points become weapon set skill points", raw, re.I):
        return "its points only count for weapon-set passives, which the automatic spender does not allocate"
    if _HEADER_RE.search(raw) and not re.search(r"\d", raw):
        return ""
    raw = raw if judged is None else judged
    need = next(((what, kinds) for pat, kinds, what in _NEEDS_KIND if pat.search(raw)), None)
    if need and not need[1] & tags:
        return f"it works through {need[0]}, which the build does not use"
    attack = re.search(r"(?<!non-)\battacks?\b", raw, re.I)
    if attack and not re.search(r"\bspells?\b", raw, re.I) and "attack" not in tags and not _ATTACK_NOT_OWN_RE.search(raw):
        return "it only helps Attacks, and the build attacks with nothing"
    return None


def dead_passive(conn: sqlite3.Connection, option: dict[str, Any], tags: set[str]) -> str | None:
    """Why a passive does nothing for a build whose skills have `tags`, or None when any of its lines can help.

    A line is dead when it only works through Hazards, Companions, Totems, Traps, an element the skills lack, Attacks for a
    build without one, or weapon-set passives, which the automatic spending never allocates. A skill the passive grants
    that is of a kind the build does not scale (an attack for a spell build) is neutral: one more button, not a reason.
    So is one the passive only triggers through dead lines (Dart Traps on Hazard detonations, Ancestral Spirits on
    summoning a Totem): the player cannot use it. A granted skill the player can use on its own, or that another line
    triggers in a way the build has, still counts."""
    lines = [str(s).strip() for s in option.get("stats") or []]
    grants = [g.group(1).strip() for raw in lines if (g := re.match(r"Grants Skill: (.+)", raw, re.I))]
    # A line is judged without the granted skills' names: "Trigger Dart Traps when..." is not about the player's Traps.
    named = re.compile("|".join(re.escape(g) for g in sorted(grants, key=len, reverse=True)), re.I) if grants else None
    verdicts: list[tuple[str, str | None]] = []
    for raw in lines:
        if raw and not re.match(r"Grants Skill: ", raw, re.I):
            verdicts.append((raw, _dead_line(raw, tags, named.sub("", raw) if named else None)))
    dead = [why for _, why in verdicts if why]
    useful = any(why is None for _, why in verdicts)
    for skill in grants:
        triggers = [why for raw, why in verdicts if re.search(rf"\btrigger\w*\b.*?{re.escape(skill)}", raw, re.I)]
        if triggers and all(triggers):  # only ever triggered through lines that do nothing here
            continue
        kinds = _focus_words(conn, skill) & {"attack", "minion", "totem", "trap"}
        if not kinds or kinds & tags:
            useful = True
    return None if useful or not dead else dead[0]


def _fit(conn: sqlite3.Connection, option: dict[str, Any], focus: set[str], has: set[str] | None = None) -> int:
    """How much a passive speaks to the main skill: a skill it grants counts by that skill's own kind, defence lines not at all.
    `has`: the kinds of every skill the build uses, for a granted skill that works off one of them (default `focus`)."""
    fit, has = 0, focus | (has or set())
    for line in (str(s) for s in option.get("stats") or []):
        granted = re.match(r"Grants Skill: (.+)", line.strip(), re.I)
        if granted:
            skill = granted.group(1).strip()
            if (needs := _needs(conn, skill)) and not needs & has:
                fit -= 3  # it needs a kind of skill the build does not use, so it never does anything
            else:
                # A granted skill of another kind is one more button that does nothing for this build.
                fit += 2 if _focus_words(conn, skill) & focus & {"minion", "spell", "attack", "totem", "trap"} else -2
        elif "taken" not in line.lower():
            fit += sum(line.lower().count(word) for word in focus)
    return fit


def _ascendancy_points(level: int) -> int:
    """Ascendancy points a player usually has at this level."""
    return 0 if level < 22 else 2 if level < 40 else 4 if level < 60 else 6 if level < 75 else 8


def _switch_attributes(client: PoB2Client, conn: sqlite3.Connection, build_id: str, node_ids: list[int]) -> dict[str, int]:
    """Set free Attribute passives: first what items and gems still need, the rest to what the class uses."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    need = {a: float(stats["attributes"].get(f"req_{a}") or 0) - float(stats["attributes"].get(a) or 0) for a in ("str", "dex", "int")}
    usual = _CLASS_ATTRIBUTES.get(str(stats["character"].get("class_name")), ("str",))
    picked: dict[str, str] = {}
    for n, node in enumerate(node_ids):
        short = max(need, key=lambda a: need[a])
        choice = short if need[short] > 0 else usual[n % len(usual)]
        need[choice] -= 5
        picked[str(node)] = choice
    if picked:
        client.call("modify_passives", build_id=build_id, alloc_ids=[], dealloc_ids=[], attr_switches=picked, weapon_set=0, passive_choices={})
    return {a: list(picked.values()).count(a) for a in ("str", "dex", "int") if a in picked.values()}


def _shortfall(stats: dict[str, Any]) -> dict[str, float]:
    attrs = stats.get("attributes") or {}
    return {a: max(0.0, float(attrs.get(f"req_{a}") or 0) - float(attrs.get(a) or 0)) for a in ("str", "dex", "int")}


def _short(stats: dict[str, Any]) -> float:
    return sum(_shortfall(stats).values())


def settle_attributes(client: PoB2Client, conn: sqlite3.Connection, build_id: str) -> int:
    """Point the free Attribute passives elsewhere while an attribute is still short. Gems and buffs added after the tree
    and gear can need attributes the earlier choice did not plan for. Returns how many passives were changed."""
    stats = client.call("get_stats", build_id=build_id)["stats"]
    if not _short(stats):
        return 0
    allocated = [int(n) for n in stats["character"].get("allocated_node_ids") or []]
    marks = ",".join("?" * len(allocated)) or "NULL"
    nodes = [r["id"] for r in conn.execute(f"SELECT id FROM passives WHERE name = 'Attribute' AND id IN ({marks}) ORDER BY id", allocated)]
    usual = _CLASS_ATTRIBUTES.get(str(stats["character"].get("class_name")), ("str",))
    order = [*usual, *(a for a in ("str", "dex", "int") if a not in usual)]
    changed = 0
    def values(s: dict[str, Any]) -> tuple[float, ...]:
        return tuple(float((s.get("attributes") or {}).get(a) or 0) for a in ("str", "dex", "int"))

    for node in nodes:
        now = _short(stats)
        if not now:
            break
        met = {a for a, v in _shortfall(stats).items() if v <= 0}
        tried: dict[str, tuple[float, dict[str, Any]]] = {}
        for attr in order:
            after = client.call("modify_passives", build_id=build_id, alloc_ids=[], dealloc_ids=[], attr_switches={str(node): attr}, weapon_set=0, passive_choices={})["stats"]
            # A choice that breaks a requirement already met trades one unusable gem or item for another: never taken.
            breaks = any(_shortfall(after)[a] > 0 for a in met)
            tried[attr] = (math.inf if breaks else _short(after), after)
        best = min(order, key=lambda a: tried[a][0])
        if tried[best][0] >= now:
            # No better: put the passive back the way it was, the choice that gives the same attributes as before.
            best = next((a for a in order if values(tried[a][1]) == values(stats)), best)
        else:
            changed += 1
        if best != order[-1]:
            stats = client.call("modify_passives", build_id=build_id, alloc_ids=[], dealloc_ids=[], attr_switches={str(node): best}, weapon_set=0, passive_choices={})["stats"]
        else:
            stats = tried[best][1]
    return changed


def spend_passive_points(client: PoB2Client, conn: sqlite3.Connection, build_id: str, goal: str = "balanced", stage: str | None = None) -> dict[str, Any]:
    """Take the best reachable passive per point again and again until the level's points are used."""
    if goal not in upgrades.GOALS:
        raise ValueError(f"goal is one of {', '.join(upgrades.GOALS)}.")
    if lost := int(upgrades.BUILD_ORIGIN.get(build_id, {}).get("passives_not_loaded") or 0):
        raise ValueError(
            f"{lost} passive{'' if lost == 1 else 's'} this character has in the game did not load, so its points look free here but are spent in the game. "
            "Spending them would plan a tree the character cannot have. Check the tree in the game first."
        )
    first = client.call("get_stats", build_id=build_id)["stats"]
    char = first["character"]
    focus = _focus_words(conn, (first.get("offense") or {}).get("main_skill_name")) | skill_sources.carrier_focus(first)
    # A granted skill can work off any skill the build uses, a banner or curse on the side as much as the main one.
    has = focus | build_kinds(conn, first)
    tags = skill_tags(conn, first) | focus
    skipped: dict[int, dict[str, Any]] = {}  # ascendancy passives left alone because they do nothing for this build
    asc_all_dead = False  # the last look found ascendancy passives in reach, and every one of them did nothing
    level = int(char.get("level") or 1)
    start = {int(n) for n in char.get("allocated_node_ids") or []}
    most, most_asc = progression_validation.usual_passive_points(level), _ascendancy_points(level)
    has_ascendancy = (char.get("ascendancy_name") or "None") != "None"
    stage = stage or stage_for(level)
    before = now_state = _state(client, build_id)
    taken: list[dict[str, Any]] = []
    refused: set[int] = set()
    stopped = ""
    reach = _REACH
    for _ in range(80):
        used, used_asc = int(char.get("passive_points_used") or 0), int(char.get("ascendancy_points_used") or 0)
        left, left_asc = most - used, most_asc - used_asc if has_ascendancy else 0
        if left <= 0 and left_asc <= 0:
            break
        reachable = db.get_reachable_notables_and_keystones(
            conn, char.get("allocated_node_ids") or [], max_distance=reach, class_name=char.get("class_name"), ascendancy_name=char.get("ascendancy_name") if left_asc else None
        )
        # A keystone changes how the build works, and a jewel socket is empty: both are decisions, not points to fill in.
        options = [
            r for r in reachable
            if r["node_type"] == "Notable" and r["id"] not in refused and 0 < r["distance"] <= (left_asc if r["ascendancy"] else left)
        ]
        # An ascendancy passive that does nothing for these skills is not worth its point just because points are separate.
        # It is judged again on every pass: a passive just taken can grant a skill that makes it useful.
        dead_now: set[int] = set()
        for r in options:
            if not r["ascendancy"]:
                continue
            if dead_passive(conn, r, tags):
                skipped[r["id"]] = r
                dead_now.add(r["id"])
            else:
                skipped.pop(r["id"], None)
        asc_in_reach = [r for r in options if r["ascendancy"]]
        asc_all_dead = bool(asc_in_reach) and all(r["id"] in dead_now for r in asc_in_reach)
        options = [r for r in options if r["id"] not in dead_now]
        further = left >= 2 * _REACH and reach < 3 * _REACH  # a minion of a Huntress has nothing near her start, but points to walk
        if not options and further:
            reach += _REACH
            continue
        if not options:
            stopped = "no_notable_within_reach"
            break
        weights, hit_matters = _weights(goal, now_state, stage)
        res = client.call("measure_changes", build_id=build_id, drafting=True, changes=[{"nodes": r["path"]} for r in options], hit_matters=hit_matters)
        now_state = res["baseline"]
        now = upgrades.score(res["baseline"], res["baseline"], weights)
        for r, row in zip(options, res["results"]):
            r["gain"] = 100 * (upgrades.score(row, res["baseline"], weights) / now - 1) / r["distance"] if now else 0.0
        # Ascendancy points are separate. PoB2 measures some of these passives as 0, but any of them beats an unused point.
        # Among equal gains, the passive that speaks about the main skill's kind wins, and one that only adds a button loses.
        # A gain under the cutoff never wins a tie with one above it, or the loop would stop with a good passive left.
        # A passive whose granted skill never fires here loses even when PoB2 counts some gain for it.
        best = max(options, key=lambda r: (bool(r["ascendancy"]), not _useless(conn, r, has), r["gain"] >= _LEAST_GAIN, round(r["gain"], 3), _fit(conn, r, focus, has), r["gain"]))
        if not best["ascendancy"] and best["gain"] < _LEAST_GAIN and further:
            reach += _REACH
            continue
        reach = _REACH
        if not best["ascendancy"] and best["gain"] < _LEAST_GAIN:
            stopped = "no_measured_gain"
            break
        after = client.call(
            "modify_passives", build_id=build_id, alloc_ids=best["path"], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={}
        )["stats"]
        char = after["character"]
        has = focus | build_kinds(conn, after)  # a passive just taken can grant a skill of its own
        tags = skill_tags(conn, after) | focus
        if best["id"] not in (char.get("allocated_node_ids") or []):
            refused.add(best["id"])  # for example a passive that another one has to unlock first
            continue
        taken.append(
            {
                "passive": best["name"], "points": best["distance"], "gives": best["stats"],
                **({"ascendancy": True} if best["ascendancy"] else {}),
                **({"not_measured": True} if best["gain"] <= 0 else {}),
            }  # fmt: skip
        )
    new = [int(n) for n in char.get("allocated_node_ids") or [] if int(n) not in start]
    marks = ",".join("?" * len(new)) or "NULL"
    free = [r["id"] for r in conn.execute(f"SELECT id FROM passives WHERE name = 'Attribute' AND id IN ({marks}) ORDER BY id", new)]
    attributes = _switch_attributes(client, conn, build_id, free)
    out = {
        "build_id": build_id,
        "taken_in_order": taken,
        "attribute_passives": attributes,
        "points_left": max(0, most - int(char.get("passive_points_used") or 0)),
        "ascendancy_points_left": max(0, most_asc - int(char.get("ascendancy_points_used") or 0)),
        "before": _shown(before),
        "after": _shown(_state(client, build_id)),
        "what_this_is": (
            "The best measured passive per point, one after the other, which is also a sensible order to level in. It cannot see mechanics PoB2 leaves out, "
            "and it skips keystones and jewel sockets: look at those yourself with optimize_passives and search_passives."
        ),
    }
    if out["points_left"] and stopped:
        why = (
            f"no notable is {out['points_left']} or fewer points away" if stopped == "no_notable_within_reach"
            else "no reachable notable measured a gain"
        )
        out["points_not_spent"] = (
            f"{out['points_left']} point(s) were left unspent because {why}. Spend them with modify_passives on small passives "
            "or Attribute nodes toward the next notable (find_shortest_passive_path shows the way), or keep them for the next levels."
        )
    # Only what is still unallocated and still does nothing with the final skills: a passive taken on the way to another
    # one, or one a skill taken later made useful, was not skipped.
    final = {int(n) for n in char.get("allocated_node_ids") or []}
    # `tags` was read again after the last passive was taken, so it is the final build's.
    report = [(r["name"], why) for i, r in skipped.items() if i not in final and (why := dead_passive(conn, r, tags))]
    if report:
        out["ascendancy_passives_skipped"] = [{"passive": k, "why": f"Not taken: {v}."} for k, v in report]
        if out["ascendancy_points_left"] and asc_all_dead:
            out["ascendancy_points_not_spent"] = (
                f"{out['ascendancy_points_left']} ascendancy point(s) were left because the passives still in reach do nothing for these skills. "
                "Spend them by hand if the build adds what they need, or pick another ascendancy."
            )
    if not has_ascendancy and most_asc:
        out["ascendancy"] = f"No ascendancy is chosen. Set one with set_class_and_level and run this again: a level {level} player has about {most_asc} of its points."
    if before["dps"] <= 0:
        out["warning"] = "The main skill deals no damage in PoB2, so only defensive passives could be ranked. Set the main skill and a weapon first."
    return out


__all__ = ["PRICES", "WEAPON_KINDS", "best_weapon_base", "equip_best_shield", "equip_realistic_gear", "spend_passive_points", "stage_for"]
