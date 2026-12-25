"""What pays for a skill that costs Power, Frenzy or Endurance Charges when no other skill gem makes them on a lone boss.

partners.py looks for a second skill first. Here are the sources that are not skills: a unique that gives a charge on Hit, the keystone that
lets totems stand without charges, and a lineage support on an Offering. Each is found by its own text and measured in the finished build.
The first two decide the gear or the tree, so `prepare` takes them before those are chosen."""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from poe2_mcp import db, headline, skill_sources
from poe2_mcp.player_limits import no_spending

_BOND_POINTS = 24  # passive points the way to the keystone may cost: 17 from the caster starts, much of it damage on the way
_PRICE = "Its price was not checked: look it up before you plan the build around it."


def wearable(conn: sqlite3.Connection, charges: list[str], level: int) -> list[dict[str, Any]]:
    """Uniques that give one of these charges on every kind of Hit, the surest first: any Hit before a Critical Hit."""
    found = []
    for r in conn.execute("SELECT name, item_class, slot, mods_text, raw_text FROM uniques WHERE mods_text LIKE '% Charge on %Hit%' ORDER BY name"):
        for line in str(r["mods_text"]).splitlines():
            m = re.search(rf"(\d+)% chance to gain an? ({'|'.join(charges)}) Charge on (Critical )?Hit$", line.strip(), re.I)
            need = re.search(r"LevelReq: (\d+)", r["raw_text"] or "")
            if m and (least := int(need.group(1)) if need else 0) <= level:
                found.append({"kind": "unique", "name": r["name"], "item_class": r["item_class"], "slot": r["slot"], "level": least, "charge": m.group(2).title(),
                              "chance": int(m.group(1)), "crit": bool(m.group(3)), "line": re.sub(r"^(?:\{[^}]*\})+", "", line.strip()),
                              "loses": "Lose all" in str(r["mods_text"])})
                break
    return sorted(found, key=lambda f: (f["crit"], -f["chance"], f["name"]))


def keystone(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The keystone with which totems cost no charges, and the Spirit each one reserves instead."""
    r = conn.execute("SELECT id, name, stats_text FROM passives WHERE is_keystone = 1 AND stats_text LIKE '%No Charge requirement for placing Totems%' LIMIT 1").fetchone()
    each = re.search(r"Totems reserve (\d+) Spirit each", r["stats_text"]) if r else None
    return {"kind": "passive", "name": r["name"], "id": int(r["id"]), "ascendancy": "", "spirit": float(each.group(1)) if each else 0.0} if r else None


def offering(conn: sqlite3.Connection, charges: list[str], level: int, blocked: Any) -> dict[str, Any] | None:
    """The support that makes an Offering give charges, with the Offering and the cheapest skeleton it can be used on."""
    from poe2_mcp import partners

    s = conn.execute("SELECT * FROM gems WHERE gem_type = 'Support' AND stats_text LIKE '%offerings_grant_you_a_%charge_every_x_ms%' LIMIT 1").fetchone()
    m = re.search(r"offerings_grant_you_a_(\w+?)_?charge_every_x_ms = (\d+)", s["stats_text"]) if s else None
    if not m or m.group(1).title() not in charges or blocked(s["name"]):
        return None
    host = next((r["name"] for r in conn.execute("SELECT name, description FROM gems WHERE gem_type = 'Minion' AND availability = 'craftable' AND name LIKE '% Offering' ORDER BY name = 'Pain Offering' DESC, name")
                 if skill_sources.cut_level(r["name"], level) is not None and not blocked(r["name"])), None)
    bones = partners._skeletons(conn, level, blocked)
    if not host or not bones:
        return None
    life = re.search(r"sacrifice_%_life_on_skill_use = (\d+)", s["stats_text"])
    back = re.search(r"recover_%_life_and_mana_per_minute_for_supported_offering_lifetime = (\d+)", s["stats_text"])
    return {"support": s["name"], "host": host, "skeletons": bones, "charge": m.group(1).title(), "seconds": int(m.group(2)) / 1000, "life": int(life.group(1)) if life else 0, "back": int(back.group(1)) / 60 if back else 0.0}


def _places_totems(skill: dict[str, Any]) -> bool:
    return bool(skill.get("charges"))


def prepare(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], need: dict[str, Any] | None, level: int, limits: dict[str, Any],
            by_skill: bool, spirit_limit: float | None) -> list[dict[str, Any]]:
    """Wear the unique, or take the keystone, that pays for this skill. `by_skill`: another skill gem can do it, so nothing is needed.
    Returns the passives taken. Sets skill['charge_source'] when there is one."""
    if not need or need["kind"] != "charges" or by_skill:
        return []
    out = "uniques are left out" if limits.get("no_uniques") else "the player buys nothing" if no_spending(limits) else ""
    # An item that pays on Hit needs a second button for a skill that hits: the totem cannot place itself.
    alone = _places_totems(skill) and limits.get("max_buttons") is not None and int(limits["max_buttons"]) < 2
    if not out and not alone and (found := wearable(conn, need["charges"], level)):
        item = found[0]
        client.call("equip_item", build_id=build_id, slot_name=item["slot"], raw_text=db.get_unique_by_name(conn, item["name"])["raw_text"])
        skill["charge_source"] = _worn(skill, item)
        return []
    if not _places_totems(skill) or not (bond := keystone(conn)):
        return []
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:  # only on a copy: a way that is too long must leave no trace
        before = client.call("get_stats", build_id=work)["stats"]
        skill_sources.apply_grant(client, conn, work, bond, level)
        after = client.call("get_stats", build_id=work)["stats"]
    except ValueError:
        return []
    finally:
        client.call("delete_session", build_id=work)
    points = int(after["character"]["passive_points_used"]) - int(before["character"]["passive_points_used"])
    spirit = float(before["defense"].get("spirit") or 0)
    if points > _BOND_POINTS or min(spirit, spirit_limit if spirit_limit is not None else spirit) < bond["spirit"]:
        return []
    taken = skill_sources.apply_grant(client, conn, build_id, bond, level)
    skill["charge_source"] = {
        "kind": "keystone", "source": bond["name"], "grant": bond, "gives": f"{skill['gem']} needs no Charges",
        "how_to_use": _placed(skill["gem"], skill["charges"][2], alone),
        "costs": f"{points} passive point{'s' if points != 1 else ''} for the way there, and each totem reserves {bond['spirit']:.0f} Spirit while it stands.",
        "why": f"{bond['name']} was taken because {out or ('one button leaves no room for a skill of your own that hits and builds them' if alone else 'no item gives the charges')}: with it totems cost no Charges.",
    }
    return taken


def _placed(gem: str, lasts: float, alone: bool) -> str:
    return f"Place {gem} when the fight starts and again every {lasts:g} s, as soon as it runs out." + ("" if alone else " Use your other skill all the time.")


def settle(skill: dict[str, Any], reach: dict[str, Any] | None) -> None:
    """Passives and supports change how long a totem lasts, so what the player is told takes the time of the finished build."""
    told = " ".join([str((reach or {}).get("loop")), *(str(x.get("source")) for x in (reach or {}).get("limits") or [])])
    if not skill.get("charges") or not (found := re.search(r"each lasts (\d+(?:\.\d+)?) s", told)):
        return
    skill["charges"] = (*skill["charges"][:2], float(found.group(1)))
    if (pays := skill.get("charge_source") or {}).get("kind") == "keystone":
        partner, before = skill.get("partner") or {}, pays["how_to_use"]
        pays["how_to_use"] = _placed(skill["gem"], skill["charges"][2], not partner)
        if partner.get("main_step") == before:
            partner["main_step"] = pays["how_to_use"]


def _worn(skill: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    price = skill.get("charges")
    many = f"{price[0]} {item['charge']} Charges" if price else f"{item['charge']} Charges"
    careful = f" Never let them reach your maximum: {item['name']} then takes them all away and Shocks you." if item["loses"] else ""
    return {
        "kind": "unique", "source": item["name"], "grant": {k: item[k] for k in ("kind", "name", "item_class", "slot", "level")} | {"gives": item["line"]}, "charge": item["charge"],
        "gives": item["line"], "how_to_use": f"Hit with your own skill to build {many}, then use {skill['gem']} at once.{careful}",
        "careful": careful.strip(), "many": many,
        "costs": f"The {item['slot'].lower()} slot. {item['name']} is a unique item. {_PRICE}", "why": f"{item['name']} was chosen because no skill gem gives these charges on a lone boss: {item['line']}.",
    }


def stand_all(client: Any, build_id: str, skill: dict[str, Any], supports: list[str], level: int, spirit_limit: float | None) -> int:
    """With the keystone as many totems as its Spirit and the totem limit allow, before buffs take the rest."""
    from poe2_mcp import drafting

    each = skill["charge_source"]["grant"]["spirit"]
    stats = client.call("get_stats", build_id=build_id)["stats"]
    most = int(float(stats["offense"].get("totems_allowed") or 1))
    count = max(1, min(most, 1 + int(max(0.0, drafting._spirit_left(stats, spirit_limit)) // each)))
    if count > 1:
        first = skill["link"][0] if isinstance(skill["link"][0], dict) else {"name": skill["link"][0]}
        skill["link"] = [{**first, "count": count}, *skill["link"][1:]]
        after = drafting._set_skill(client, build_id, drafting._index_of(client, build_id, skill["name"]), [*skill["link"], *supports], level)
        if drafting._spirit_left(after, spirit_limit) < 0:
            count = 1
            skill["link"] = [{**first, "count": 1}, *skill["link"][1:]]
            drafting._set_skill(client, build_id, drafting._index_of(client, build_id, skill["name"]), [*skill["link"], *supports], level)
    skill["charge_source"]["totems"] = count
    return count


def add_offering(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], need: dict[str, Any], level: int, blocked: Any,
                 limits: dict[str, Any], spirit_limit: float | None) -> list[dict[str, Any]]:
    """Offering, support and skeleton, when the main skill then works on a lone boss. Nothing stays behind when it does not."""
    from poe2_mcp import drafting, partners

    found = None if no_spending(limits) else offering(conn, need["charges"], level, blocked)
    if not found:
        return []
    gem_level = drafting._level_within_attributes(client, build_id, found["host"], level)
    bones = next((p for name in found["skeletons"][:3] if (p := partners._put(client, build_id, name, level, spirit_limit, 1))), None) if gem_level else None
    if not bones:
        return []
    client.call("set_skill_group", build_id=build_id, group_index=None, gems=[{"name": found["host"], "level": gem_level}, {"name": found["support"], "level": 1}], label="Partner",
                set_as_main=False, include_in_full_dps=False, main_active_skill=1)
    drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
    reach = headline.measure(client, build_id, client.call("get_stats", build_id=build_id)["stats"])
    if not float(reach.get("main_skill_dps") or 0) or not (reach.get("main_skill_range") or [0])[0]:
        for name in (found["host"], bones[0]):
            client.call("remove_skill_group", build_id=build_id, group_index=drafting._index_of(client, build_id, name))
        drafting._reselect(client, build_id, drafting._index_of(client, build_id, skill["name"]))
        return []
    use = f"Use {found['host']} on your {bones[0]} whenever the last one has ended. While the spike stands you get a {found['charge']} Charge every {found['seconds']:g} seconds."
    skill["charge_source"] = {
        "kind": "support", "source": found["support"], "gives": f"One {found['charge']} Charge every {found['seconds']:g} seconds while the Offering stands",
        "how_to_use": use, "host": found["host"], "charge": found["charge"],
        "costs": f"{found['life']}% of your Life each time you use the Offering{_returned(found)}, and one skeleton for the spike. {found['support']} is a lineage support, a rare drop. {_PRICE}",
        "why": f"{found['support']} on {found['host']} was chosen because no other skill gem gives these charges on a lone boss.",
    }
    return [
        {"supports": [found["support"]], "role": "Partner", "skill": found["host"], "gem_level": gem_level, "spirit": 0, "damage_pct": 0.0, "toughness_pct": 0.0, "note": use},
        {"supports": [], "role": "Minion", "skill": bones[0], "gem_level": bones[1], "spirit": round(bones[2]), "damage_pct": 0.0, "toughness_pct": 0.0,
         "note": f"One is enough: {found['host']} needs a skeleton to stand on."},
    ]


def _returned(found: dict[str, Any]) -> str:
    return f" (while it stands you get {found['back']:g}% of your Life and Mana back per second)" if found["back"] else ""


def others(conn: sqlite3.Connection, need: dict[str, Any], skill: dict[str, Any], level: int, limits: dict[str, Any], blocked: Any) -> list[str]:
    """The sources that exist beside the one in the build, for a player who wants another or whose limits rule them out."""
    used = (skill.get("charge_source") or {}).get("source")
    spent = "the player buys nothing" if no_spending(limits) else ""
    out = [f"{u['name']} (unique {u['item_class'].lower()}, level {u['level']}: {u['line']}{'; ruled out: ' + (spent or 'no uniques') if spent or limits.get('no_uniques') else ''})"
           for u in wearable(conn, need["charges"], level) if u["name"] != used]
    if _places_totems(skill) and (bond := keystone(conn)) and bond["name"] != used:
        out.append(f"{bond['name']} (keystone: totems cost no Charges and reserve {bond['spirit']:.0f} Spirit each)")
    if (found := offering(conn, need["charges"], level, blocked)) and found["support"] != used:
        out.append(f"{found['support']} on {found['host']} (lineage support, a {found['charge']} Charge every {found['seconds']:g} seconds, {found['life']}% of Life per use{_returned(found)}{'; ruled out: ' + spent if spent else ''})")
    for r in conn.execute("SELECT name, stats_text, anoint_recipe_json FROM passives WHERE is_notable = 1 AND ascendancy = '' ORDER BY name"):
        line = next((ln.strip() for ln in str(r["stats_text"]).splitlines() if re.match(rf"Gain an? ({'|'.join(need['charges'])}) Charge when you (?:consume|Heavy Stun)", ln.strip(), re.I)), None)
        if line:
            out.append(f"{r['name']} (notable{', can be anointed' if str(r['anoint_recipe_json'] or '[]') != '[]' else ''}: {line})")
    return out
