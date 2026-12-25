"""The second skill a main skill cannot do without: what makes the charges, corpses or whirlwinds it uses up, what fuels it, or what
deals damage while it waits.

A main skill drafted alone looks complete in PoB2, which assumes all of that is there. The need is read from the main skill's own data and
the partner from the text of the other gems, so a new skill with the same wording is covered too. Only real needs count: an effect a skill
uses 'if possible' is a bonus, not a need."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from poe2_mcp import skill_sources

_INFUSION = r"(Fire|Cold|Lightning)[ -]Infusion"
# A gain that only comes from a kill gives nothing on a lone boss; one that needs another debuff first takes a third skill.
_ON_KILL_RE = re.compile(r"\bkill|destroyed", re.I)
_NEEDS_MORE_RE = re.compile(r"Parried|Shocked|Corpse|Primed|current Rage|when you", re.I)
_TRIED = 8
_FUEL = 10  # Skeletons kept as corpses for a boss


def _rows(conn: sqlite3.Connection, level: int, held: set[str], blocked: Any) -> list[sqlite3.Row]:
    """Pressed skills this character can cut and use with the weapons it holds."""
    from poe2_mcp import drafting

    out = []
    for r in conn.execute("SELECT * FROM gems WHERE gem_type != 'Support' AND availability = 'craftable' AND unique_triggered = 0 ORDER BY name"):
        kinds = drafting._weapons_of(r["weapon_types"], r["tags_json"], r["gem_type"])
        types = set(json.loads(r["skill_types_json"] or "[]"))
        if (not kinds or held & set(kinds)) and not {"HasReservation", "Persistent"} & types and skill_sources.cut_level(r["name"], level) is not None and not blocked(r["name"]):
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
    rows = [r for r in _rows(conn, level, held, blocked) if r["name"] != row["name"]]
    found: list[dict[str, Any]] = []
    if need["kind"] == "charges":
        for r in rows:
            for charge in need["charges"]:
                said = _says(r, rf"(?:grant\w*|gain)\b[^.]*\b{charge} Charge")
                if said and not re.search(r"active_skill_requires_X_", str(r["stats_text"] or "")):
                    grade = 2 if _ON_KILL_RE.search(said) else 1 if _NEEDS_MORE_RE.search(said) else 0
                    found.append({"name": r["name"], "grade": grade, "text": said, "charge": charge, "row": r})
        return sorted(found, key=lambda f: (f["grade"], not f["row"]["weapon_types"], f["name"]))
    if need["kind"] == "whirlwind":
        found = [{"name": r["name"], "grade": int("Charge" in str(r["description"])), "text": said, "row": r} for r in rows if (said := _says(r, r"kicks? up a Whirlwind"))]
        return sorted(found, key=lambda f: (f["grade"], f["name"]))
    if need["kind"] in ("fuel", "detonate"):
        made = need["kind"] == "fuel"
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
        boss = (f"It gives none against a lone boss, so save your {charge} for the boss or find another source." if best["grade"] == 2 or re.search("corpse", best["text"], re.I) else
                f"Use it whenever you are out of {charge}, then {main}.")
        return f"{main} cannot be used without {need['what']}. {best['text']}", f"Use it to get {charge}, then {main}.", boss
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


def add(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, stage: str, blocked: Any, room: bool,
        excluded: frozenset[str], spirit_limit: float | None = None) -> list[dict[str, Any]]:
    """Put the partner in the build, as entries like the ones for buffs. A need nothing can meet is said in the skill's notes."""
    from poe2_mcp import drafting

    if skill.get("partner_added"):
        return skill["partner_added"]
    if skill.get("source") or skill.get("state") or skill["kind"] == "monster":
        return []  # those come with the skill they need
    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    need = need_of(row) if row else None
    if not need:
        return []
    notes = skill.setdefault("notes", [])
    main = skill["gem"]
    if need["kind"] == "corpse":
        return _corpses(client, conn, build_id, skill, level, blocked, spirit_limit)  # reserves Spirit, takes no button
    if not room:
        notes.append(f"{main} needs {need['what']}, and the limit of buttons leaves no room for a skill that supplies it.")
        return []
    worn = client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}
    held = {drafting._class_of(conn, str(worn[s].get("base_name"))) for s in ("Weapon 1", "Weapon 2") if worn.get(s)}
    options = [c for c in candidates(conn, row, need, level, held, blocked) if c["name"] != skill.get("payload")]
    if options and options[0].get("damage"):
        options = _strongest(client, build_id, options[:_TRIED], level)
    for best in options:
        gem_level = drafting._level_within_attributes(client, build_id, best["name"], level)
        if gem_level is None:
            continue
        stats = client.call("set_skill_group", build_id=build_id, group_index=None, gems=[{"name": best["name"], "level": gem_level}], label="Partner",
                            set_as_main=False, include_in_full_dps=False, main_active_skill=1)["stats"]
        supports: list[str] = []
        if best.get("damage"):
            index = int(stats.get("group_index") or drafting._index_of(client, build_id, best["name"]))
            supports = drafting._link(client, conn, build_id, [{"name": best["name"], "level": gem_level}], index, level, stage, extra=True, excluded=excluded)
        drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
        why, packs, boss = _how(main, need, best["name"], best)
        skill["partner"] = {"skill": best["name"], "why": why, "packs": packs, "boss": boss, "first": need["kind"] not in ("limited", "detonate"),
                            # PoB2 sets every Living Bomb off, so what one deals by itself is not a number to quote.
                            "damage": bool(best.get("damage")) and (need_of(best["row"]) or {}).get("kind") != "detonate"}
        if need["kind"] == "detonate":
            skill.setdefault("assumptions", []).append(f"Every {main} goes off as fast as it is cast. In a fight only one at a time does, after {best['name']} has dealt enough damage: see partner.on_one_boss")
        if need["kind"] == "whirlwind" and (most := re.search(r"_max_stages = (\d+)", str(best["row"]["stats_text"] or ""))):
            skill["partner"]["stages"] = int(most.group(1))
        others = [o["name"] for o in options if o["name"] != best["name"]][:3]
        if others:
            skill["partner"]["alternatives"] = others
        return [{"supports": supports, "role": "Partner", "skill": best["name"], "gem_level": gem_level, "spirit": 0, "damage_pct": 0.0, "toughness_pct": 0.0, "note": why}]
    notes.append(f"{main} needs {need['what']}, and no skill gem for this weapon and level supplies it. Get it from a passive, an item or another weapon, or choose another main skill.")
    return []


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
        "boss": f"Your Skeletons are the corpses here: {main} works as often as they revive, far less often than PoB2 counts.", "damage": False, "first": True, "corpses": True,
    }
    skill.setdefault("assumptions", []).append(f"A fresh corpse for every use of {main}. On a lone boss only your Reviving Skeletons supply them: see partner.on_one_boss")
    return [{"supports": [], "role": "Partner" if name == stand_in["name"] else "Minion", "skill": name, "gem_level": gem_level, "spirit": round(spirit), "damage_pct": 0.0,
             "toughness_pct": 0.0, "note": why} for name, gem_level, spirit in added]


def measure(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], stats: dict[str, Any]) -> None:
    """What the partner deals by itself in the finished build. It takes turns with the main skill, so the two are not added up.
    PoB2 repeats a bomb or a corpse explosion without a pause; what one enemy really takes is estimated from the same numbers."""
    from poe2_mcp import drafting

    partner = skill.get("partner")
    if not partner:
        return
    if partner.get("corpses"):
        _corpse_estimate(client, build_id, skill, stats)
    if partner.get("stages"):
        _whirlwind_estimate(client, conn, build_id, skill, stats)
    if not partner["damage"]:
        return
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        drafting._reselect(client, work, drafting._index_of(client, work, partner["skill"]))
        partner["damage_alone"] = round(float(client.call("get_stats", build_id=work)["stats"]["offense"].get("combined_dps") or 0))
    finally:
        client.call("delete_session", build_id=work)
    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    offence = stats["offense"]
    share = re.search(r"damage_threshold_%_of_ailment_threshold = (\d+)", str(row["stats_text"] or ""))
    needed = float(share.group(1)) / 100 * float(offence.get("ailment_threshold") or 0) if share else 0.0
    speed, full = float(offence.get("speed") or 0), float(offence.get("combined_dps") or 0)
    if need_of(row)["kind"] == "detonate" and needed and speed and partner["damage_alone"]:
        cycle = 1 / speed + needed / partner["damage_alone"]
        _estimate(partner, min(full, (full / speed + needed) / cycle),
                  f"One cycle: cast {skill['gem']}, then {partner['skill']} deals the {needed:,.0f} damage that sets it off (from the ailment threshold of the enemy), about {cycle:.1f} s in all with cast time included")


def _whirlwind_estimate(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], stats: dict[str, Any]) -> None:
    """PoB2 shows the skill without a Whirlwind, repeated without a pause. The real loop builds one first and then uses it up."""
    from poe2_mcp import drafting

    partner, stages = skill["partner"], skill["partner"]["stages"]
    row = conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    lasts = re.search(r"base_skill_effect_duration = (\d+)", str(row["stats_text"] or ""))
    speed = float(stats["offense"].get("speed") or 0)
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        fed = float(client.call("set_config", build_id=work, config={"whirlwindStages": stages})["stats"]["offense"].get("combined_dps") or 0)
        drafting._reselect(client, work, drafting._index_of(client, work, partner["skill"]))
        offence = client.call("get_stats", build_id=work)["stats"]["offense"]
    finally:
        client.call("delete_session", build_id=work)
    builds, own = float(offence.get("speed") or 0), float(offence.get("combined_dps") or 0)
    if speed and builds and lasts and fed > float(stats["offense"].get("combined_dps") or 0):
        setup, cast = stages / builds, 1 / speed
        share = min(1.0, float(lasts.group(1)) / 1000 / (setup + cast))
        _estimate(partner, fed * share + own * setup / (setup + cast),
                  f"One loop with cast time included: {stages} uses of {partner['skill']} ({setup:.1f} s), then {skill['gem']} through the full Whirlwind, which PoB2 puts at {fed:,.0f} while it lasts ({share:.0%} of the loop). The extra ones it splits into are not counted")


def _corpse_estimate(client: Any, build_id: str, skill: dict[str, Any], stats: dict[str, Any]) -> None:
    from poe2_mcp import drafting

    offence = stats["offense"]
    speed, full = float(offence.get("speed") or 0), float(offence.get("combined_dps") or 0)
    bodies, rate = 0, 0.0
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        for group in stats["skills"]:
            name = str((group.get("gems") or [{}])[0].get("name") or "")
            if not name.startswith("Skeletal") or not group.get("enabled", True):
                continue
            drafting._reselect(client, work, group["index"])
            now = client.call("get_stats", build_id=work)["stats"]["offense"]
            if seconds := float(now.get("revive_seconds") or 0):
                count = int(float((now.get("minion") or {}).get("count") or 1))
                bodies, rate = bodies + count, rate + count / seconds
    finally:
        client.call("delete_session", build_id=work)
    if speed and rate:
        _estimate(skill["partner"], min(full, full / speed * rate), f"Uptime of the corpses: {bodies} Skeletons used as corpses, each back after about {bodies / rate:.1f} s, so {rate:.2f} explosions a second")


def _estimate(partner: dict[str, Any], dps: float, how: str) -> None:
    partner["on_one_boss"] = {"dps": round(dps), "how": f"Estimate, not a PoB2 number. {how}."}


def rotation_profile(stage: dict[str, Any], skill: dict[str, Any]) -> None:
    """Put the estimate for one boss next to PoB2's own number, where the scorecard reads it."""
    if found := (skill.get("partner") or {}).get("on_one_boss"):
        ordinary = stage["damage_profiles"]["ordinary"]
        # A curse or setup check has rewritten the list, and what the skill assumes stays true.
        ordinary["assumptions"] = list(dict.fromkeys([*ordinary["assumptions"], *(x.rstrip(".") for x in skill.get("assumptions") or [])]))
        stage["damage_profiles"]["rotation"] = {**ordinary, "dps": found["dps"], "method": found["how"], "assumptions": ["A lone boss, with nothing else to kill", *ordinary["assumptions"][:1]]}


def graded(skill: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    """An estimate may lower the grade PoB2's number gives, never raise it."""
    found = (skill.get("partner") or {}).get("on_one_boss")
    if found and found["dps"] >= float(stats["offense"].get("combined_dps") or 0):
        return {}
    return {"guide_dps": (float(found["dps"]), "Estimated DPS on a lone boss")} if found else {}


def fix_rotation(steps: dict[str, list[dict[str, Any]]], skill: dict[str, Any], where: list[str]) -> None:
    """The partner is a step of its own: before the skill that needs it, or after one that waits for it or has reached its limit."""
    if not (partner := skill.get("partner")):
        return
    for phase, text in (("mapping", partner["packs"]), ("bossing", partner["boss"])):
        rest = [s for s in steps[phase] if s.get("skill") != partner["skill"]]
        at = 0 if partner["first"] else 1 + next((i for i, s in enumerate(rest) if s.get("skill") in (skill["gem"], skill["name"])), -1)
        steps[phase][:] = [*rest[:at], {"skill": partner["skill"], "detail": text, "stages": where, **({"optional": True} if text.startswith("Optional") else {})}, *rest[at:]]


def report(skill: dict[str, Any]) -> dict[str, Any]:
    partner = skill.get("partner")
    if not partner:
        return {}
    out = {k: partner[k] for k in ("skill", "why", "alternatives", "damage_alone", "on_one_boss") if partner.get(k)}
    if "damage_alone" in out:
        out["note"] = f"damage_alone is {partner['skill']} used without a pause. The two take turns, so do not add it to the damage of {skill['gem']}."
    return {"partner": out}
