"""The second skill a main skill cannot do without: what makes the charges, corpses or whirlwinds it uses up, what fuels it, or what
deals damage while it waits.

A main skill drafted alone looks complete in PoB2, which assumes all of that is there. The need is read from the main skill's own data, or
from what the reachable damage of the finished build says is missing, and the partner from the text of the other gems, so a new skill with
the same wording is covered too. Which partner is taken is measured on the finished build: the one with which the main skill deals most to
a lone boss. When none does anything there, the draft says so."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from poe2_mcp import charge_sources, headline, skill_sources

_INFUSION = r"(Fire|Cold|Lightning)[ -]Infusion"
# A gain that only comes from a kill gives nothing on a lone boss; one that needs another debuff first takes a third skill.
_ON_KILL_RE = re.compile(r"\bkill|destroyed|Corpse", re.I)
_NEEDS_MORE_RE = re.compile(r"Parried|Shocked|Primed|current Rage|when you", re.I)
_TRIED = 8
_TOO_LITTLE = 0.1  # of the whole build: a source that lets the main skill deal less than this has not made it work
_AS_GOOD = 0.85  # of the best partner's result for the main skill: among those the one that adds most itself is taken
# What the reachable damage reports as missing -> the skill that supplies it and the tags it needs.
# No tags: the skills are found by their own text in `candidates`.
_MISSING: tuple[tuple[str, str, frozenset[str] | None], ...] = (
    (r"damaging Skill you use yourself", "strikes", frozenset()),
    (r"Attack of your own that fires a Projectile", "shots", frozenset({"attack", "projectile"})),
    (r"Fire Spell you cast yourself", "calls", frozenset({"fire", "spell"})),
    (r"from another attack|from strikes with other", "builder", frozenset({"attack", "melee"})),
    (r"^another skill (?:while|between)", "filler", frozenset()),
    (r"^a skill of your own (?:that hits|beside)", "feeds", frozenset()),
    (r"Slam, a Warcry or Shield Charge", "shatter", None),
)
_SHIELDS = {"Shield", "Buckler", "Targe", "Crest Shield", "Tower Shield"}
_FUEL = 10  # Skeletons kept as corpses for a boss


def _rows(conn: sqlite3.Connection, level: int, held: set[str], blocked: Any, stay_on: bool = False) -> list[sqlite3.Row]:
    """Skills this character can cut and use with the weapons it holds: pressed ones, with `stay_on` also those that reserve Spirit."""
    from poe2_mcp import drafting

    out = []
    for r in conn.execute("SELECT * FROM gems WHERE gem_type != 'Support' AND availability = 'craftable' AND unique_triggered = 0 ORDER BY name"):
        kinds = drafting._weapons_of(r["weapon_types"], r["tags_json"], r["gem_type"])
        types = set(json.loads(r["skill_types_json"] or "[]"))
        if not held & _SHIELDS and re.search(r"your (?:Shield|Buckler|Targe)\b", str(r["description"])):
            continue
        if (not kinds or held & set(kinds)) and (stay_on or not {"HasReservation", "Persistent"} & types) and skill_sources.cut_level(r["name"], level) is not None and not blocked(r["name"]):
            out.append(r)
    return out


def _says(row: Any, pattern: str) -> str:
    """The sentences of a gem's text that match."""
    return " ".join(s for s in re.split(r"(?<=[.])\s+", str(row["description"] or "")) if re.search(pattern, s, re.I))


def need_of(row: Any) -> dict[str, Any] | None:
    """What the main skill cannot do without, from its own text and numbers."""
    text, stats = str(row["description"] or ""), str(row["stats_text"] or "")
    if found := re.search(r"active_skill_requires_X_(\w+?)_charges = (\d+)", stats):
        kinds = [k.title() for k in found.group(1).split("_or_")]
        return {"kind": "charges", "what": f"{' or '.join(kinds)} Charges", "charges": kinds}
    if re.search(r"Whirlwind from your other skills", text):
        return {"kind": "whirlwind", "what": "a Whirlwind from another skill"}
    if re.search(r"Gain fuel by spending Mana", text):
        return {"kind": "fuel", "what": "fuel, which only the Mana spent on other skills gives", "infusion": re.findall(rf"Consumes an? {_INFUSION}", text)}
    if re.search(r"^Cause a Corpse to", text):
        return {"kind": "corpse", "what": "a corpse for every use"}
    if re.search(r"Dealing enough damage to the enemy", text) and "_allowed = 1" in stats:
        return {"kind": "detonate", "what": "damage from another skill to set it off, because only one at a time fits on an enemy", "infusion": re.findall(rf"leaving behind an? {_INFUSION}", text)}
    if "plant" in json.loads(row["tags_json"] or "[]") and re.search(r"base_number_of_\w+_allowed", stats):
        return {"kind": "limited", "what": "a second plant skill, because more casts than its limit add nothing to one enemy"}
    return None


def candidates(conn: sqlite3.Connection, row: Any, need: dict[str, Any], level: int, held: set[str], blocked: Any) -> list[dict[str, Any]]:
    """Skills that supply it, the ones that also work on a lone boss first. `damage` marks a partner chosen by what it deals."""
    from poe2_mcp import drafting

    rows = [r for r in _rows(conn, level, held, blocked, need["kind"] == "charges") if r["name"] != row["name"]]
    found: list[dict[str, Any]] = []
    if need["kind"] == "charges":
        for r in rows:
            for charge in need["charges"]:
                said = _says(r, rf"(?:grant\w*|gain)\b[^.]*\b{charge} Charge")
                if said and not re.search(r"active_skill_requires_X_", str(r["stats_text"] or "")):
                    grade = 2 if _ON_KILL_RE.search(said) else 1 if _NEEDS_MORE_RE.search(said) else 0
                    found.append({"name": r["name"], "grade": grade, "text": said, "charge": charge, "row": r})
        # A support can turn a skill into a source: every Perfectly Timed release, of a skill that has such a thing.
        for s in conn.execute("SELECT * FROM gems WHERE gem_type = 'Support' AND availability = 'craftable' AND stats_text LIKE 'chance_to_gain_%_charge_on_perfect_timing_hit%' ORDER BY name"):
            charge = str(s["stats_text"]).split("chance_to_gain_")[1].split("_")[0].title()
            if charge in need["charges"] and drafting._support_usable(s["name"], level):
                found += [{"name": r["name"], "with": s["name"], "grade": 0, "text": f"{r['name']} with {s['name']}: {_says(s, f'{charge} Charge')}", "charge": charge, "row": r}
                          for r in rows if "PerfectTiming" in json.loads(r["skill_types_json"] or "[]")]
        return sorted(found, key=lambda f: (f["grade"], not f["row"]["weapon_types"], f["name"]))
    if need["kind"] == "shatter":
        return [{"name": r["name"], "grade": 0, "text": "", "row": r, "damage": True} for r in rows
                if r["name"] == "Shield Charge" or {"Slam", "Warcry"} & set(json.loads(r["skill_types_json"] or "[]")) or {"slam", "warcry"} & set(json.loads(r["tags_json"] or "[]"))]
    if need["kind"] == "whirlwind":
        found = [{"name": r["name"], "grade": int("Charge" in str(r["description"])), "text": said, "row": r} for r in rows if (said := _says(r, r"kicks? up a Whirlwind"))]
        return sorted(found, key=lambda f: (f["grade"], f["name"]))
    if need["kind"] in ("fuel", "detonate"):
        made = need["kind"] == "fuel"
        # The bomb goes off after enough damage of any kind, so the strongest ordinary spells are tried too: `add` puts them beside these.
        for r in rows:
            verb = r"leav\w+ behind|Creates" if made else r"Consumes?"
            if r["gem_type"] == "Spell" and any(_says(r, rf"(?:{verb})[^.]*\b{kind}[ -]Infus") for kind in need["infusion"]) and not re.search(r"Gain fuel by", str(r["description"])):
                found.append({"name": r["name"], "grade": 0, "text": "", "row": r, "damage": True})
        return found
    if need["kind"] == "limited":
        return [{"name": r["name"], "grade": 0, "text": "", "row": r, "damage": True} for r in rows if "plant" in json.loads(r["tags_json"] or "[]") and r["gem_type"] == "Spell"]
    return []


def _how(main: str, need: dict[str, Any], partner: str, best: dict[str, Any]) -> tuple[str, str, str]:
    """(why, what to do against packs, what to do against a boss)"""
    kind = need["kind"]
    if kind == "charges":
        charge = f"{best['charge']} Charges"
        boss = f"Use it whenever you are out of {charge}, then {main}." if best.get("works") else f"It gives none that can be counted on against a lone boss, so save your {charge} for the boss or find another source."
        if best["spirit"]:
            return f"{main} cannot be used without {need['what']}. {best['text']}", f"Switch it on once. {best['text']}", "Stays on." if best.get("works") else boss
        return f"{main} cannot be used without {need['what']}. {best['text']}", f"Use it to get {charge}, then {main}.", boss
    if kind == "strikes":
        return f"{main} only strikes when you use a damaging Skill yourself.", f"This is the button you press on every pack: {main} strikes each time.", f"Keep using it on the boss: {main} strikes each time."
    if kind == "shots":
        return f"The totems of this build only use {main} when you fire an Attack Projectile yourself.", f"Keep firing it at the pack: each shot makes the totems use {main}.", f"Keep firing it at the boss: the totems only use {main} while you do."
    if kind == "calls":
        return f"{main} only come when you cast a Fire Spell.", f"Cast it on every pack; each cast calls {main}.", f"Keep casting it: {main} vanish after a few seconds."
    if kind == "shatter":
        return (f"{main} deals its damage when the wall is shattered, and only a Slam, a Warcry or Shield Charge does that at once.",
                f"Raise {main} in front of the pack, then use {partner} to shatter it.", f"Raise {main} next to the boss, then use {partner} to shatter it, and repeat.")
    if kind == "filler" and "between" in need["what"]:
        return f"{main} only goes off when you dodge roll, so another skill has to deal damage in between.", f"Use it between two dodge rolls: {main} goes off by itself.", "Use it all the time between two dodge rolls."
    if kind == "filler":
        return f"{main} has a cooldown, so another skill has to deal damage while it comes back.", f"Use it between two uses of {main}.", f"Use it all the time, and {main} whenever it is ready."
    if kind == "feeds":
        source = need["source"]
        if source["kind"] == "unique":
            return (f"{source['gives']} ({source['source']}): your own hits pay for {main}.", f"Hit the pack with it. As soon as you have {source['many']}, use {main}.",
                    f"Hit the boss with it all the time, and use {main} each time you have {source['many']}. {source['careful']}".strip())
        return f"{main} fights by itself, so you have time for a skill of your own.", f"Use it on every pack beside {main}.", f"Use it all the time while {main} stands."
    if kind == "builder":
        return f"{main} needs {need['what']}.", f"Use it until {main} is ready.", f"Use it until {main} is ready, then {main}, then start again."
    if kind == "whirlwind":
        return (f"{main} is weak alone. {best['text']}", f"Use it until its Whirlwind is at full size, step out, then send {main} through it.",
                f"Use it next to the boss until its Whirlwind is at full size, then send {main} through it.")
    if kind == "fuel":
        return (f"{main} burns fuel, and only Mana spent on other skills gives fuel.", f"Cast it to fill the fuel, then hold {main}.", f"Cast it between bursts of {main} to refill the fuel.")
    if kind == "detonate":
        return (f"Only one {main} fits on an enemy and it goes off once that enemy has taken enough damage, so another skill has to deal it. PoB2 counts one explosion per cast.",
                f"Put {main} on the biggest enemy, then use {partner} on it.", f"Put {main} on the boss, use {partner} until it goes off, then repeat.")
    return (f"{main} reaches its limit after a few casts, and more of them add nothing to one enemy.", f"Optional on packs: {main} alone clears them.",
            f"Keep {main} up, and use {partner} in the time left.")


def _missing(reach: dict[str, Any]) -> dict[str, Any] | None:
    """The need the reachable damage found on the finished build."""
    needs = str(reach.get("needs") or "")
    if charges := re.search(r"((?:Power|Frenzy|Endurance)(?: or (?:Power|Frenzy|Endurance))*) Charges", needs):
        return {"kind": "charges", "what": needs, "charges": charges.group(1).split(" or ")}
    return next(({"kind": kind, "what": needs, **({} if tags is None else {"tags": tags})} for pattern, kind, tags in _MISSING if re.search(pattern, needs)), None)


def default_attacks(stats: dict[str, Any]) -> set[str]:
    """The plain attacks the weapon in hand brings along."""
    return {str(g["gems"][0].get("name")) for g in stats.get("skills") or [] if g.get("gems") and g.get("default_attack")}


def _damaging(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, tags: frozenset[str], held: set[str], limits: dict[str, Any]) -> list[dict[str, Any]]:
    """Skills with these tags that deal damage by themselves with the weapon in hand, strongest first. Next to a spell that is another
    spell: the tree and gear of a caster do nothing for an attack, and a spell needs no weapon."""
    main_hand = next(iter(sorted(held - _SHIELDS - {"Focus", "Quiver"})), None)
    if not tags and {"spell"} == {"spell", "attack"} & skill_sources._all_tags(conn, str(skill.get("payload") or skill["gem"])):
        tags, main_hand = frozenset({"spell"}), "Wand"
    rows = skill_sources._source_rows(client, conn, build_id, {"gem": skill["gem"], "payload": skill.get("payload"), "fed_by": tags, "fixed_weapon": main_hand, "notes": []}, level, None, limits, later=True)
    return [{"name": r["skill"], "grade": 0, "text": "", "damage": True} for r in rows]


def brings_parry(conn: sqlite3.Connection, stats: dict[str, Any], held: set[str], level: int) -> tuple[str, str] | None:
    """(slot, base) of the weapon or buckler that gives this character Parry without changing its kind of weapon. None when it has
    Parry already, wears a unique there, or nothing fits its attributes."""
    from poe2_mcp import discovery_concepts

    if any(g.get("name") == "Parry" for group in stats.get("skills") or [] for g in group.get("gems") or []):
        return None
    two = held & discovery_concepts._TWO_HAND
    slot, kinds = ("Weapon 1", sorted(two)) if two else ("Weapon 2", ["Buckler"])
    if not held or str(((stats.get("equipment") or {}).get(slot) or {}).get("rarity")).upper() == "UNIQUE":
        return None
    have = {a: float((stats.get("attributes") or {}).get(a) or 0) for a in ("str", "dex", "int")}
    rows = conn.execute(
        f"SELECT name, req_str, req_dex, req_int FROM bases WHERE item_class IN ({','.join('?' * len(kinds))}) AND req_level <= ? AND implicit LIKE '%Grants Skill: Parry%' "
        "AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name", (*kinds, max(level, 1))).fetchall()
    return next(((slot, r["name"]) for r in rows if all((r[f"req_{a}"] or 0) <= have[a] for a in have)), None)


def _wear(client: Any, conn: sqlite3.Connection, build_id: str, brings: tuple[str, str], price: str, stage: str, level: int) -> list[dict[str, Any]]:
    from poe2_mcp import gearing

    slot, base = brings
    if slot == "Weapon 1":
        return gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=[slot], weapon_base=base, replace=True, stage=stage)["equipped"]
    client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=gearing._plain(conn, slot, base, level))
    return gearing.equip_realistic_gear(client, conn, build_id, price=price, slots=[slot], replace=True, stage=stage)["equipped"]


def add(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, stage: str, blocked: Any, room: bool,
        excluded: frozenset[str], spirit_limit: float | None = None, limits: dict[str, Any] | None = None, price: str = "medium") -> list[dict[str, Any]]:
    """Put the partner in the finished build, as entries like the ones for buffs. A need nothing can meet is said in the skill's notes."""
    from poe2_mcp import drafting

    if skill.get("partner_added"):
        return skill["partner_added"]
    main = skill["gem"]
    stats = client.call("get_stats", build_id=build_id)["stats"]
    pays = skill.get("charge_source")
    comes_along = skill.get("source") or skill.get("state") or skill["kind"] == "monster"  # those have the skill they need already
    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (main,)).fetchone()
    reach = headline.measure(client, build_id, stats)
    need = (need_of(row) if row and not comes_along else None) or _missing(reach)
    if pays:  # an item gives the charges when you hit, or a keystone asks for none
        need = {**_missing({"needs": "a skill of your own that hits" if pays["kind"] == "unique" else "a skill of your own beside the totem"}), "source": pays}
    if not need and any(x["factor"] == "totems wait for your shots" for x in reach.get("limits") or []) and set(reach.get("split") or {}) & default_attacks(stats):
        need = _missing({"needs": "an Attack of your own that fires a Projectile"})  # so far only the weapon's plain shot does it
    if not need and any(x["factor"] == "waits for its cooldown" for x in reach.get("limits") or []):
        need = _missing({"needs": f"another skill while {main} is on cooldown"})
    if not need and any(x["factor"] == "dodge rolls" for x in reach.get("limits") or []) and not set(reach.get("split") or {}) - default_attacks(stats) - {reach.get("main_skill")}:
        need = {**_missing({"needs": "another skill between two dodge rolls"}), "rolls": True}
    if not need:
        return []
    notes = skill.setdefault("notes", [])
    if need["kind"] == "corpse":
        return _corpses(client, conn, build_id, skill, level, blocked, spirit_limit)  # reserves Spirit, takes no button
    if not room and pays and pays["kind"] == "keystone":
        notes.append(f"{pays['why']} It costs: {pays['costs']}")
        return []
    if not room:
        notes.append(f"{main} needs {need['what']}, and the limit of buttons leaves no room for a skill that supplies it.")
        return []
    worn = stats.get("equipment") or {}
    held = {drafting._class_of(conn, str(worn[s].get("base_name"))) for s in ("Weapon 1", "Weapon 2") if worn.get(s)}
    options = (_damaging(client, conn, build_id, skill, level, need["tags"], held, limits or {}) if "tags" in need else
               [c for c in candidates(conn, row, need, level, held, blocked) if c["name"] != skill.get("payload")])
    if options and options[0].get("damage") and "tags" not in need:
        options = _strongest(client, build_id, options, level) or options
        if need["kind"] == "detonate":
            options = _with_the_strongest(options, _damaging(client, conn, build_id, skill, level, frozenset({"spell"}), held, limits or {}), main)
    most = (limits or {}).get("max_buttons")

    def presses() -> int:
        return len(drafting.stats_buttons(client.call("get_stats", build_id=build_id)["stats"]))

    if not (skill.get("weapon_base") or skill.get("fixed_weapon") or skill.get("copies_weapon")) and (most is None or len(drafting.stats_buttons(stats)) + 2 <= most):
        for o in options:
            if "Parried" in o["text"] and (brings := brings_parry(conn, stats, held, level)):
                o["brings"] = brings
    options = _on_a_boss(client, build_id, skill, options[:_TRIED], level, spirit_limit, lambda work, brings: _wear(client, conn, work, brings, price, stage, level))
    if need["kind"] == "charges" and not (options and options[0]["named"] > 0 and options[0]["named"] >= _TOO_LITTLE * options[0]["whole"]):
        # No skill gem does it on a lone boss: a lineage support can, on an Offering.
        if (most is None or presses() + 1 <= most) and (sides := charge_sources.add_offering(client, conn, build_id, skill, need, level, blocked, limits or {}, spirit_limit)):
            pays = skill["charge_source"]
            notes.append(f"{pays['why']} {pays['how_to_use']} It costs {pays['costs'][0].lower()}{pays['costs'][1:]}")
            skill["partner"] = {"skill": pays["host"], "why": f"{main} cannot be used without {need['what']}. {pays['gives']}.", "packs": pays["how_to_use"], "boss": pays["how_to_use"],
                                "first": True, "damage": False, "kind": "charges", "main_step": f"Use it each time you have the {pays['charge']} Charges for it."}
            if most is None or presses() + 1 <= most:
                own = _own_skill(client, conn, build_id, skill, level, stage, held, limits or {}, spirit_limit, excluded, f"{main} stands by itself between two placements, so this is what you use in that time.")
                if own:
                    sides += own
                    skill["partner"] |= {"on_a_boss": own[0]["skill"], "own_text": ("Use it on what is left of the pack.", f"Use it all the time between {pays['host']} and {main}.")}
            return sides
        if other := charge_sources.others(conn, need, skill, level, limits or {}, blocked):
            notes.append(f"Other sources of {need['what']}, not in this build: {'; '.join(other)}.")
    if not options:
        notes.append(f"{main} needs {need['what']}, and no skill gem for this weapon and level supplies it. Get it from a passive, an item or another weapon, or choose another main skill.")
        return []
    best = options[0]
    works = best["works"] = best["named"] >= _TOO_LITTLE * best["whole"] and best["named"] > 0

    def put(one: dict[str, Any], why: str) -> dict[str, Any]:
        return _place(client, conn, build_id, skill, one, why, level, stage, excluded)

    why, packs, boss = _how(main, need, best["name"], best)
    if brings := best.get("brings"):
        skill["new_weapon"] = {"slot": brings[0], "base": brings[1], "equipped": _wear(client, conn, build_id, brings, price, stage, level)}
        why += f" {brings[1]} was chosen because it brings Parry."
    if "Parried" in best["text"] and (brings or any(g.get("name") == "Parry" for group in stats["skills"] for g in group.get("gems") or [])):
        boss = f"Hold Parry as the boss strikes. The moment you have parried a hit, use {best['name']} for {best['charge']} Charges, then {main}."
    skill["partner"] = {"skill": best["name"], "why": why, "packs": packs, "boss": boss, "first": need["kind"] not in ("limited", "detonate", "filler") and (pays or {}).get("kind") != "keystone",
                        "damage": bool(best.get("damage")), "kind": need["kind"]}
    if need["kind"] == "charges" and works:
        skill["partner"]["main_step"] = f"Use it as soon as {best['name']} has given you {best['charge']} Charges, and again each time you have built them up."
    elif need.get("rolls"):
        skill["partner"]["main_step"] = f"Dodge roll often: {main} then triggers {skill.get('payload') or 'its skill'} by itself. Use {best['name']} between the rolls."
    elif need["kind"] == "feeds":
        skill["partner"]["main_step"] = pays["how_to_use"]
        notes.append(f"{pays['why']} It costs: {pays['costs']}")
    elif need["kind"] == "filler":
        skill["partner"]["main_step"] = f"Use it every time its cooldown is over, with {best['name']} in between."
    if need["kind"] == "detonate":
        skill.setdefault("assumptions", []).append(f"Every {main} goes off as fast as it is cast. In a fight only one at a time does, after {best['name']} has dealt enough damage: see boss_damage")
    if others := [o["name"] for o in options[1:4]]:
        skill["partner"]["alternatives"] = others
    lonely = need["kind"] == "charges" and not works
    if lonely and most is not None and presses() + 2 > most:
        # Room for one button only, and this source gives nothing on a boss: the skill that kills the boss gets it.
        got = _own_skill(client, conn, build_id, skill, level, stage, held, limits or {}, spirit_limit, excluded, f"{main} has no charges on a lone boss, so this is what you use there.")
        if got:
            notes.append(f"With {most} buttons there is no room for {best['name']}, which gives {need['what']} from kills. Without it {main} cannot be used: allow one more button, or choose another source.")
            skill["partner"] = {"skill": got[0]["skill"], "why": got[0]["note"], "packs": "Use it on every pack.", "boss": "Use it all the time.", "first": True, "damage": True, "kind": "filler"}
            return got
    out = [put(best, why)]
    if lonely:
        weapons = {w for (types,) in conn.execute("SELECT DISTINCT weapon_types FROM gems WHERE weapon_types != ''") for w in str(types).split(", ")}
        elsewhere = [f"{o['name']}{' with ' + o['with'] if o.get('with') else ''} ({o['row']['weapon_types'].replace(', ', ' or ')})" for o in candidates(conn, row, need, level, weapons, blocked)
                     if o["grade"] < 2 and o["row"]["weapon_types"] and not held & set(str(o["row"]["weapon_types"]).split(", "))] if row else []
        notes.append(f"With this weapon nothing gives {need['what']} on a lone boss at a rate that can be counted on, so {main} is for packs here."
                     + (f" These do not need a kill, with another weapon: {', '.join(elsewhere)}." if elsewhere else ""))
        # The build still needs something to press on the boss.
        text = f"{main} has {'too few' if best['named'] else 'no'} charges on a lone boss, so this is what you use there."
        if own := _own_skill(client, conn, build_id, skill, level, stage, held, limits or {}, spirit_limit, excluded, text, best["name"]):
            out += own
            skill["partner"]["on_a_boss"] = own[0]["skill"]
    return out


def _place(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], one: dict[str, Any], why: str, level: int, stage: str, excluded: frozenset[str]) -> dict[str, Any]:
    """Put a second skill in the build, with supports when it deals damage."""
    from poe2_mcp import drafting

    link = _gems(one)
    made = client.call("set_skill_group", build_id=build_id, group_index=None, gems=link, label="Partner",
                       set_as_main=False, include_in_full_dps=False, main_active_skill=1)["stats"]
    supports: list[str] = []
    if one.get("damage") or one.get("with"):
        index = int(made.get("group_index") or drafting._index_of(client, build_id, one["name"]))
        supports = drafting._link(client, conn, build_id, link, index, level, stage, extra=True, excluded=excluded)
    drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
    if supports:
        supports = drop_harmful(client, build_id, skill["name"], link, supports, level)
    return {"supports": [*([one["with"]] if one.get("with") else []), *supports], "role": "Partner", "skill": one["name"], "gem_level": one["level"], "spirit": round(one["spirit"]), "damage_pct": 0.0, "toughness_pct": 0.0, "note": why}


def _own_skill(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, stage: str, held: set[str], limits: dict[str, Any],
               spirit_limit: float | None, excluded: frozenset[str], why: str, beside: str = "") -> list[dict[str, Any]]:
    """The skill to press while the main one cannot be used: the one with which the whole build deals most to a lone boss."""
    options = [o for o in _damaging(client, conn, build_id, skill, level, frozenset(), held, limits) if o["name"] != beside][:_TRIED]
    own = sorted(_on_a_boss(client, build_id, skill, options, level, spirit_limit), key=lambda o: -o["whole"])
    return [_place(client, conn, build_id, skill, own[0], why, level, stage, excluded)] if own else []


_LEAD_SHARE = 0.25  # a lone minion below this share of what the player's own best skill deals is not what a build can rest on


def lead_for(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, limits: dict[str, Any]) -> str | None:
    """The skill of the player's own to build around when a granted minion, of which there is only one, deals little beside it. Measured
    before there is a tree or gear, with about the power those add. None when the minion can carry a build."""
    from poe2_mcp import drafting

    if not (skill.get("grant") and skill.get("minion") and skill["kind"] == "direct") or any(skill.get(k) for k in ("several", "source", "fed_by", "copies_weapon", "fixed_weapon", "hollow_palm")):
        return None
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        drafting._set_skill(client, work, None, skill["link"], level)
        found = skill_sources._source_rows(client, conn, work, {"gem": skill["gem"], "fed_by": frozenset({"spell"}), "fixed_weapon": "Wand", "notes": []}, level, None, limits, later=True)
        skill_sources._hold(client, conn, work, ["Wand"], level)
        skill_sources._finished_power(client, work, level, attributes=True)
        ranked = _on_a_boss(client, work, skill, [{"name": r["skill"], "grade": 0, "text": "", "damage": True} for r in found][:_TRIED], level, None)
    finally:
        client.call("delete_session", build_id=work)
    ranked.sort(key=lambda o: -o["whole"])
    return ranked[0]["name"] if ranked and ranked[0]["named"] < _LEAD_SHARE * ranked[0]["whole"] else None


def _with_the_strongest(own_kind: list[dict[str, Any]], ranked: list[dict[str, Any]], main: str) -> list[dict[str, Any]]:
    """Half of the places for the skills whose text fits the main one, half for the strongest ordinary ones."""
    first = own_kind[: _TRIED // 2]
    names = {o["name"] for o in first} | {main}
    return first + [o for o in ranked if o["name"] not in names][: _TRIED - len(first)]


def _gems(option: dict[str, Any]) -> list[dict[str, Any]]:
    """The skill, and the support without which it supplies nothing."""
    return [{"name": option["name"], "level": option["level"]}, *([{"name": option["with"], "level": 1}] if option.get("with") else [])]


def _whole(reach: dict[str, Any]) -> float:
    """What the build deals to a lone boss at best: its loop, or another of its skills used alone."""
    return max(float(reach.get("reachable_boss_dps") or 0), float((reach.get("better_without") or {}).get("dps") or 0))


def _on_a_boss(client: Any, build_id: str, skill: dict[str, Any], options: list[dict[str, Any]], level: int, spirit_limit: float | None, wear: Any = None) -> list[dict[str, Any]]:
    """The options with what the main skill (`named`) and the whole build deal to a lone boss next to each, the one to take first.
    A source the game data gives no rate for counts as nothing: its low end is 0. One that works in packs comes next."""
    from poe2_mcp import drafting

    work, out = client.call("clone_build", source_build_id=build_id)["build_id"], []
    try:
        index = None
        for o in sorted(options, key=lambda o: bool(o.get("brings"))):  # those that change the weapon last: the copy keeps it
            if o.get("brings"):
                if index:
                    client.call("remove_skill_group", build_id=work, group_index=index)
                index = None
                wear(work, o["brings"])
            gem_level = drafting._level_within_attributes(client, build_id, o["name"], level)
            if gem_level is None:
                continue
            made = client.call("set_skill_group", build_id=work, group_index=index, gems=_gems({**o, "level": gem_level}), label="Partner",
                               set_as_main=False, include_in_full_dps=False, main_active_skill=1)["stats"]
            index = int(made.get("group_index") or index or drafting._index_of(client, work, o["name"]))
            stats = client.call("get_stats", build_id=work)["stats"]
            spirit = next((float(g.get("spirit_reserved") or 0) for g in stats["skills"] if g["index"] == index), 0.0)
            if spirit and drafting._spirit_left(stats, spirit_limit) < 0:
                continue
            reach = headline.measure(client, work, stats)
            low = (reach.get("main_skill_range") or [0])[0]
            out.append({**o, "level": gem_level, "spirit": spirit, "named": float(reach.get("main_skill_dps") or 0) if low else 0.0, "whole": _whole(reach)})
    finally:
        client.call("delete_session", build_id=work)
    peak = max((o["named"] for o in out), default=0)
    good = [o for o in out if o["named"] >= _AS_GOOD * peak]
    good.sort(key=(lambda o: -o["whole"]) if peak else (lambda o: (o["grade"], o["spirit"] > 0, -o["whole"])))
    return good + sorted((o for o in out if o not in good), key=lambda o: -o["named"])


def drop_harmful(client: Any, build_id: str, main: str, link: list[Any], supports: list[str], level: int) -> list[str]:
    """The supports of a second skill are chosen by its own damage in PoB2. Take out those with which the main skill and the whole
    build reach less on a boss: slower casts set a trigger off less often, and a support that forbids Ignite costs a burn."""
    from poe2_mcp import drafting

    name = link[0]["name"] if isinstance(link[0], dict) else link[0]

    def reached(kept: list[str]) -> float:
        drafting._set_skill(client, build_id, drafting._index_of(client, build_id, name), [*link, *kept], level, main=False)
        got = headline.measure(client, build_id, client.call("get_stats", build_id=build_id)["stats"])
        return float(got.get("main_skill_dps") or 0) + _whole(got)  # the main skill counts twice

    kept, best = list(supports), reached(supports)
    while kept:
        tried = max(((reached([k for k in kept if k != s]), s) for s in kept), key=lambda got: got[0])
        if tried[0] <= 1.02 * best:
            break
        best = tried[0]
        kept.remove(tried[1])
    drafting._set_skill(client, build_id, drafting._index_of(client, build_id, name), [*link, *kept], level, main=False)
    return kept


def _strongest(client: Any, build_id: str, options: list[dict[str, Any]], level: int) -> list[dict[str, Any]]:
    from poe2_mcp import drafting

    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        index = None
        for o in options:
            stats = drafting._set_skill(client, work, index, [o["name"]], level)
            index = int(stats.get("group_index") or drafting._main_group(stats)["index"])
            o["dps"] = float(stats["offense"].get("combined_dps") or 0)
    finally:
        client.call("delete_session", build_id=work)
    return sorted((o for o in options if o["dps"] > 0), key=lambda o: -o["dps"])


# ---------------------------------------------------------------- skills that throw a flask

_REFILLS_RE = re.compile(r"^Mana Flasks gain [\d.]+ charges per Second$", re.M)
_POISONS_RE = re.compile(r"^\d+% chance to Poison on Hit", re.M)
_REFILL_POINTS = 6  # a passive that refills the flask is worth this many points, because the flask sets how often such a skill can be used
_REFILLS = 3


def throws_flask(conn: sqlite3.Connection, gem: str) -> bool:
    return conn.execute("SELECT 1 FROM gems WHERE name = ? AND stats_text LIKE '%flask_throw_base_charges_used%' LIMIT 1", (gem,)).fetchone() is not None


def _notables(conn: sqlite3.Connection, *patterns: re.Pattern[str]) -> list[sqlite3.Row]:
    return [r for r in conn.execute("SELECT * FROM passives WHERE is_notable = 1 AND ascendancy = '' ORDER BY name") if any(p.search(str(r["stats_text"])) for p in patterns)]


def take_refills(client: Any, conn: sqlite3.Connection, build_id: str) -> list[dict[str, Any]]:
    """Passives that refill the Mana Flask, where the way there is short. Taken before the rest of the points are spent, because PoB2
    shows a thrown flask as endless and no gain from them."""
    taken: list[dict[str, Any]] = []
    while len(taken) < _REFILLS:
        before = client.call("get_stats", build_id=build_id)["stats"]["character"]
        have, best = set(map(int, before["allocated_node_ids"])), None
        for row in _notables(conn, _REFILLS_RE):
            if row["id"] in have:
                continue
            work = client.call("clone_build", source_build_id=build_id)["build_id"]
            try:
                after = client.call("modify_passives", build_id=work, alloc_ids=[row["id"]], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={})["stats"]["character"]
            finally:
                client.call("delete_session", build_id=work)
            cost = after["passive_points_used"] - before["passive_points_used"]
            if row["id"] in set(map(int, after["allocated_node_ids"])) and cost <= _REFILL_POINTS and (best is None or cost < best[0]):
                best = (cost, row)
        if best is None:
            break
        client.call("modify_passives", build_id=build_id, alloc_ids=[best[1]["id"]], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={})
        taken.append({"passive": best[1]["name"], "ascendancy": False})
    return taken


def refill_buff(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, blocked: Any, spirit_limit: float | None) -> list[dict[str, Any]]:
    """A persistent buff that gives flask charges, when the Spirit allows it. PoB2 shows no gain from it."""
    from poe2_mcp import drafting

    for row in conn.execute("SELECT * FROM gems WHERE gem_type = 'Buff' AND availability = 'craftable' AND stats_text LIKE '%charges_for_any_flask%' ORDER BY name"):
        if skill_sources.cut_level(row["name"], level) is None or blocked(row["name"]):
            continue
        if found := _put(client, build_id, row["name"], level, spirit_limit, 1):
            drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
            return [{"supports": [], "role": "Buff", "skill": found[0], "gem_level": found[1], "spirit": round(found[2]), "damage_pct": 0.0, "toughness_pct": 0.0,
                     "note": f"Switch it on once. It refills the Mana Flask, and that decides how often you can throw {skill['name']}."}]
    return []


def anoint_for_flask(client: Any, conn: sqlite3.Connection, build_id: str, usual: str | None) -> dict[str, Any] | None:
    """The anoint with which a thrown flask deals most over a whole boss fight: more charges, or Poison for its cloud. None when
    `usual`, the one that measures best in PoB2, is better."""
    from poe2_mcp import upgrades

    have = set(map(int, client.call("get_stats", build_id=build_id)["stats"]["character"].get("allocated_node_ids") or []))
    rows = [r for r in _notables(conn, _REFILLS_RE, _POISONS_RE) if r["id"] not in have and json.loads(r["anoint_recipe_json"] or "[]")]

    def deals(name: str | None) -> float:
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            if name:
                upgrades._apply_anoint(client, work, name)
            return float(headline.measure(client, work, client.call("get_stats", build_id=work)["stats"]).get("main_skill_dps") or 0)
        finally:
            client.call("delete_session", build_id=work)

    usually = deals(usual)
    best = max(((deals(r["name"]), r) for r in rows), key=lambda got: got[0], default=(0.0, None))
    if best[1] is None or best[0] <= 1.02 * usually:
        return None
    return {"anoint": best[1]["name"], "oils": json.loads(best[1]["anoint_recipe_json"]), "gives": json.loads(best[1]["stats_json"]),
            "why": f"The main skill deals {100 * (best[0] / usually - 1):.0f}% more over a boss fight than with {usual or 'no anoint'}." if usually else ""}


def _skeletons(conn: sqlite3.Connection, level: int, blocked: Any) -> list[str]:
    """Reviving Skeletons this character can cut, the cheapest first."""
    return [r["name"] for r in conn.execute("SELECT * FROM gems WHERE gem_type = 'Minion' AND availability = 'craftable' ORDER BY spirit_cost, name")
            if re.search(r"Reviving Skelet", str(r["description"])) and skill_sources.cut_level(r["name"], level) is not None and not blocked(r["name"])]


def _put(client: Any, build_id: str, name: str, level: int, spirit_limit: float | None, most: int, keep: float = 0) -> tuple[str, int, float] | None:
    """The gem, up to `most` times while the Spirit allows and `keep` of it stays free. Returns name, level and Spirit, or None."""
    from poe2_mcp import drafting

    gem_level = drafting._level_within_attributes(client, build_id, name, level)
    if gem_level is None:
        return None
    index, paid = None, 0.0
    for count in range(1, 1 + most):
        stats = client.call("set_skill_group", build_id=build_id, group_index=index, gems=[{"name": name, "level": gem_level, "count": count}], label="Partner",
                            set_as_main=False, include_in_full_dps=False, main_active_skill=1)["stats"]
        group = next(g for g in reversed(stats["skills"]) if g.get("gems") and g["gems"][0]["name"] == name)
        if drafting._spirit_left(stats, spirit_limit) < keep:
            if index is None:
                client.call("remove_skill_group", build_id=build_id, group_index=group["index"])
                return None
            client.call("set_skill_group", build_id=build_id, group_index=index, gems=[{"name": name, "level": gem_level, "count": count - 1}], label="Partner",
                        set_as_main=False, include_in_full_dps=False, main_active_skill=1)
            break
        index, paid = group["index"], float(group.get("spirit_reserved") or 0)
    return name, gem_level, paid


def add_minions_that_die(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], row: Any, level: int, blocked: Any, spirit_limit: float | None) -> None:
    """A trigger that goes off when your minions die needs minions, before anything can be compared with it."""
    if skill.get("partner_added") or not re.search(r"your (?:Persistent )?Minions is Killed", str(row["description"])):
        return
    keep = float(row["spirit_cost"] or 0)
    found = next((p for name in _skeletons(conn, level, blocked)[:3] if (p := _put(client, build_id, name, level, spirit_limit, _FUEL, keep))), None)
    if not found:
        skill.setdefault("notes", []).append(f"{skill['gem']} goes off when your minions die, and this character has no Spirit or gem for any, so it does nothing yet.")
        return
    name, gem_level, spirit = found
    why = f"{skill['gem']} goes off when your reviving minions die, so it needs some that are easy to kill and come back."
    skill["partner"] = {"skill": name, "why": why, "packs": f"Summon them once. Lead them into the pack: each one that dies charges {skill['gem']}, and it revives by itself.",
                        "boss": "Let them stand next to the boss and die. Never protect or heal them.", "first": True, "damage": False}
    skill["partner_added"] = [{"supports": [], "role": "Minion", "skill": name, "gem_level": gem_level, "spirit": round(spirit), "damage_pct": 0.0, "toughness_pct": 0.0, "note": why}]


def _corpses(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, blocked: Any, spirit_limit: float | None) -> list[dict[str, Any]]:
    """Kills leave corpses, a lone boss does not. There Reviving Minions can stand in for them, where a gem allows that and the Spirit is there."""
    from poe2_mcp import drafting

    main = skill["gem"]
    without = f"{main} needs a corpse for every use: in packs the kills supply them, but a lone boss leaves none, so the damage PoB2 shows does not hold there."
    stand_in = next((r for r in conn.execute("SELECT * FROM gems WHERE gem_type = 'Buff' AND availability = 'craftable' ORDER BY name")
                     if re.search(r"Minions can be used in place of Corpses", str(r["description"])) and skill_sources.cut_level(r["name"], level) is not None and not blocked(r["name"])), None)
    skeletons = _skeletons(conn, level, blocked)
    if stand_in is None or not skeletons:
        skill.setdefault("notes", []).append(without)
        return []
    added: list[tuple[str, int, float]] = []

    def put(name: str) -> bool:
        if found := _put(client, build_id, name, level, spirit_limit, _FUEL if name in skeletons else 1):
            added.append(found)
        return found is not None

    granted = any(str((g.get("gems") or [{}])[0].get("name") or "").startswith("Skeletal") for g in client.call("get_stats", build_id=build_id)["stats"]["skills"])
    fits = put(stand_in["name"]) and (any([put(name) for name in skeletons[:1]]) or granted)
    if not fits:
        for name, _, _ in added:
            client.call("remove_skill_group", build_id=build_id, group_index=drafting._index_of(client, build_id, name))
        added.clear()
    drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
    if not fits:
        skill.setdefault("notes", []).append(f"{without} {stand_in['name']} with Reviving Skeletons would supply them, but the Spirit does not cover both.")
        return []
    why = f"{main} uses up a corpse each time. {_says(stand_in, 'place of Corpses')}"
    skill["partner"] = {
        "skill": stand_in["name"], "why": why, "packs": f"Stays on. In packs the kills leave corpses, so {main} needs nothing else.",
        "boss": f"Your Skeletons are the corpses here: {main} works as often as they revive, far less often than PoB2 counts.", "damage": False, "first": True,
    }
    skill.setdefault("assumptions", []).append(f"A fresh corpse for every use of {main}. On a lone boss only your Reviving Skeletons supply them: see boss_damage")
    return [{"supports": [], "role": "Partner" if name == stand_in["name"] else "Minion", "skill": name, "gem_level": gem_level, "spirit": round(spirit), "damage_pct": 0.0,
             "toughness_pct": 0.0, "note": why} for name, gem_level, spirit in added]


def fix_rotation(steps: dict[str, list[dict[str, Any]]], skill: dict[str, Any], where: list[str], boss: dict[str, Any] | None = None) -> None:
    """The partner is a step of its own: before the skill that needs it, or after one that waits for it or has reached its limit."""
    if not (partner := skill.get("partner")):
        return
    if partner.get("kind") == "whirlwind" and boss and partner["skill"] not in str(boss.get("what_you_do")):
        partner["boss"] = f"Optional on a boss: {skill['gem']} alone deals more to one enemy at this point, so keep {partner['skill']} for packs."
    for phase, text in (("mapping", partner["packs"]), ("bossing", partner["boss"])):
        rest = [s for s in steps[phase] if s.get("skill") != partner["skill"]]
        at = 0 if partner["first"] else 1 + next((i for i, s in enumerate(rest) if s.get("skill") in (skill["gem"], skill["name"])), -1)
        steps[phase][:] = [*rest[:at], {"skill": partner["skill"], "detail": text, "stages": where, **({"optional": True} if text.startswith("Optional") else {})}, *rest[at:]]
    for step in steps["bossing"]:
        if step.get("skill") in (skill["gem"], skill["name"]) and partner.get("main_step"):
            step["detail"] = partner["main_step"]
    if own := partner.get("on_a_boss"):
        packs, boss = partner.get("own_text") or (f"Use it on what {skill['gem']} leaves alive.", f"Keep using it on the boss: {skill['gem']} only helps while you still have charges.")
        for phase, text in (("mapping", packs), ("bossing", boss)):
            rest = [s for s in steps[phase] if s.get("skill") != own]
            steps[phase][:] = [{"skill": own, "detail": text, "stages": where}, *rest] if phase == "bossing" and not partner.get("own_text") else [*rest, {"skill": own, "detail": text, "stages": where}]


def fill_the_time(steps: dict[str, list[dict[str, Any]]], stats: dict[str, Any], boss: dict[str, Any] | None, where: list[str]) -> None:
    """The damage on a boss may count the weapon's own plain attack in between, and a player has to be told to use it."""
    for name in (boss or {}).get("whole_build", {}).get("split", {}):
        if name in default_attacks(stats) and not any(s.get("skill") == name for s in steps["bossing"]):
            steps["bossing"].append({"skill": name, "detail": f"Your weapon's own attack. {boss['what_you_do']}", "stages": where})


def report(skill: dict[str, Any]) -> dict[str, Any]:
    partner = skill.get("partner")
    pays = {"charge_source": {k: v for k, v in skill["charge_source"].items() if k in ("source", "kind", "gives", "how_to_use", "costs", "why", "totems")}} if skill.get("charge_source") else {}
    if not partner:
        return pays
    return {**pays, "partner": {k: partner[k] for k in ("skill", "why", "alternatives") if partner.get(k)}}
