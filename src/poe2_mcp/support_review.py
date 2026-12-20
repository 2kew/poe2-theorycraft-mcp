"""Equal-socket support swaps for a main skill that runs out of mana against a boss.

A damage ranking hides the cheap fix for a skill that runs dry: Efficiency I adds no damage per use, so it never ranks,
yet in the socket of Mana Leech it can keep the same damage going for longer. This review measures, on a disposable
clone set to a boss, the current link and every swap of one current support for one support that saves or recovers
mana. The socket count stays the same, so it never assumes a socket the player has not unlocked. It reports time to
empty, damage per second, damage sustained after the pool is gone and over a whole fight, and the exact swap.

Every swap is checked on the copy before it is offered: the character level, passive points, gear, other skill groups
and gem levels stay as they were, and the swap may not leave an attribute, Spirit or mana reservation unmet. A swap
that needs more of an attribute is offered only with a repair that was tested on another copy.
"""

from __future__ import annotations

import re
import sqlite3
from functools import lru_cache
from pathlib import Path
from typing import Any

from poe2_mcp import optimizer, profiles
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.usage_limits import load_conditional_supports

FIGHT_SECONDS = 30.0  # a campaign or map boss under pressure; long enough for the pool to run out
LONG_FIGHT_SECONDS = 90.0  # a long boss fight, for a player who says the mana runs out on long bosses
STARVED_SECONDS = 15.0  # a full pool that lasts less than this against a boss is a resource problem
_BOSSES = ("Boss", "Pinnacle", "Uber")
# Support stats that lower what a use costs, or bring mana back while the skill is used.
_RESOURCE_RE = re.compile(
    r"cost_\+%_final = -|mana_cost_efficiency|mana_leech|mana_regeneration_rate|recover_%_mana_cost|usable_without_mana_cost"
)
_GEM_FIELDS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")
_SHOCK_WEAKENED = 0.75  # a swap that keeps less than this share of the Shock chance breaks a Shock loop
# Effects PoB2 measures at fixed settings: charges are counted at the configured number, triggers and kills not at all.
_CHARGE_RE = re.compile(r"(?:^|_)charges?(?:_|\s|=|$)", re.M)
_UNCERTAIN_RE = re.compile(r"(?:^|_)(?:trigger|triggers|triggered|on_kill|killing_blow|combo|culling)(?:_|\s|=|$)", re.M)
# Effects PoB2's damage number does not value at all: control and ailments that do no damage, and extra projectile paths.
_UTILITY_RE = re.compile(r"(?:^|_)(freeze|chill|stun|blind|maim|knockback|hinder|daze|intimidate)(?:_|\s|=|$)", re.M)
_PROJECTILE_RE = re.compile(r"(?:^|_)(chains?|chain|fork|pierce|ricochet|terrain)(?:_|\s|=|$)", re.M)
_ATTRIBUTES = {"str": "Strength", "dex": "Dexterity", "int": "Intelligence"}
# PoB2 warnings a change may never bring in: a pool it cannot pay, a use limit PoB2 ignores, an impossible tree.
_SEVERE_WARNING_RE = re.compile(r"Negative unreserved|Unreserved Life <= 0|PoB2 ignores this|times too high|cannot be used again|ascendancy points are spent", re.I)
_ATTRIBUTE_LETTER = {"str": "S", "dex": "D", "int": "I"}
_ATTRIBUTE_PASSIVE = 5  # an Attribute passive gives +5 of the chosen attribute
_PREFER_FREE = 0.9  # a swap without a prerequisite or an unmeasured loss wins if it keeps this share of the fight damage
_REPAIRS_TRIED = 3  # different supports whose shortfall a repair is tried for
_SWITCH_TRIALS = 8  # Attribute passives switched on a copy, one at a time, per repair


_SKILL_HEAD = re.compile(r'^skills\["([^"]+)"\] = \{', re.M)
_GEM_HEAD = re.compile(r'^\t\["[^"]+"\] = \{', re.M)
_EFFECT_IDS = re.compile(r'\b(grantedEffectId|additionalGrantedEffectId\d+) = "([^"]+)"')


@lru_cache(maxsize=2)
def _pob_gem_skills(src_dir: str) -> dict[str, dict[str, Any]]:
    """Per gem name (lower case), from PoB2's own gem and skill data: the other names PoB2 shows for the skill the gem
    grants (`shown`), whether it places a totem or ballista (`totem`) and whether it summons minions (`minion`).

    Only two kinds of name count as the same skill: the name of a minion gem's own summon ("Skeletal Sniper Minion"),
    and a hidden skill the gem's totem, ballista or effigy uses for the player ("Shockwave Slam", "Ballista Bolt"). A skill
    of another gem in the same group (a trigger's spell, a Load skill) is never one."""
    src = Path(src_dir)
    try:
        gems = (src / "Data" / "Gems.lua").read_text(encoding="utf-8", errors="replace")
        blocks: dict[str, dict[str, Any]] = {}
        for path in sorted((src / "Data" / "Skills").glob("*.lua")):
            text = path.read_text(encoding="utf-8", errors="replace")
            heads = list(_SKILL_HEAD.finditer(text))
            for head, nxt in zip(heads, [*heads[1:], None]):
                body = text[head.end():nxt.start() if nxt else len(text)]
                name = re.search(r'^\tname = "([^"]*)"', body, re.M)
                types = re.search(r"^\tskillTypes = \{([^\n]*)\}", body, re.M)
                blocks.setdefault(head.group(1), {
                    "name": name.group(1).strip() if name else "", "types": types.group(1) if types else "",
                    "hidden": bool(re.search(r"^\thidden = true", body, re.M)), "minions": bool(re.search(r"^\tminionList = \{", body, re.M)),
                })  # fmt: skip
    except OSError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    heads = list(_GEM_HEAD.finditer(gems))
    for head, nxt in zip(heads, [*heads[1:], None]):
        body = gems[head.end():nxt.start() if nxt else len(gems)]
        gem = re.search(r'^\t\tname = "([^"]*)"', body, re.M)
        if not gem or not gem.group(1).strip():
            continue
        entry = out.setdefault(gem.group(1).strip().lower(), {"shown": set(), "totem": False, "minion": False})
        for field, sid in _EFFECT_IDS.findall(body):
            b = blocks.get(sid)
            if not b:
                continue
            usable = bool(b["name"]) and "{" not in b["name"]
            if field == "grantedEffectId":
                entry["totem"] |= "SkillType.SummonsTotem]" in b["types"]
                minion = b["minions"] or "SkillType.CreatesMinion]" in b["types"]
                entry["minion"] |= minion
                if usable and minion:
                    entry["shown"].add(b["name"].lower())
            elif usable and b["hidden"] and ("SkillType.UsedByTotem]" in b["types"] or "SkillType.UsedByProxy]" in b["types"]):
                entry["shown"].add(b["name"].lower())
    return out


def gem_skill(name: str) -> dict[str, Any]:
    """PoB2's data for the skill a gem grants (see `_pob_gem_skills`); empty sets and False when PoB2's data is missing."""
    from poe2_mcp import config

    try:
        found = _pob_gem_skills(str(config.POB2_SRC_DIR)).get(" ".join(str(name or "").split()).lower())
    except Exception:  # noqa: BLE001 - unreadable PoB2 data means no alias is known
        found = None
    return found or {"shown": set(), "totem": False, "minion": False}


def shows_skill(gem: str, shown: str) -> bool:
    """Whether PoB2's damage readout `shown` is the skill of the selected gem `gem`: the same name, or a name PoB2's own
    data gives the gem's summon or totem skill. Membership in the same group never counts."""
    if not gem or not shown:
        return False
    return _key(shown) == _key(gem) or _key(shown) in {_key(n) for n in gem_skill(gem)["shown"]}


def placement_cost_unknown(stats: dict[str, Any], skill: str | None = None) -> str | None:
    """Why PoB2's mana per second is not a measurement for a skill that places a totem or ballista, else None.

    PoB2 reads one placement's cost (or 0, when it shows the totem's own attack) and a placement rate as if the player
    placed it back to back; a totem is placed again only when it expires or dies, so neither is the mana spent."""
    off = stats.get("offense") or {}
    shown = str(off.get("main_skill_name") or "")
    main = next((g for g in stats.get("skills") or [] if g.get("is_main")), None)
    actives = [str(g.get("name")) for g in (main or {}).get("gems") or [] if not g.get("support") and g.get("name")]
    gem = skill or next((a for a in actives if shows_skill(a, shown)), "")
    if not gem or not gem_skill(gem)["totem"]:
        return None
    cost, rate = float(off.get("mana_cost") or 0), float(off.get("speed") or 0)
    if _key(shown) == _key(gem) and cost > 0:
        read = (f"PoB2 reads one placement of {gem} as {cost:g} mana, but its {rate:g} uses per second is a placement rate: "
                "a totem is placed again only when it expires or dies, so the mana spent per second is not measured.")
    elif cost > 0:
        read = (f"PoB2 shows {shown or gem}, the attack the totem makes (at {rate:g} uses per second), with a mana reading of {cost:g}, "
                f"not how often you re-place {gem}: a totem is placed again only when it expires or dies, so the mana spent per second is not measured.")
    else:
        read = (f"PoB2 shows {shown or gem}, the attack the totem makes, which lists 0 mana; the placement cost "
                f"of {gem} and how often you place it are not measured.")
    return read + " No time to empty, mana swap or sustain claim is made from it."


def support_sockets(level: int, have: int) -> int:
    """Support sockets to assume for a skill: what it already uses, or what is easy to have at this level (skills start
    with two, Jeweller's Orbs add more through the campaign and maps). Matches the sockets a draft fills by stage."""
    usual = 2 if level < 34 else 3 if level < 65 else 4 if level < 85 else 5
    return max(int(have), usual)


def _metrics(stats: dict[str, Any], fight: float) -> dict[str, Any]:
    off, de = stats["offense"], stats["defense"]
    cost, rate = float(off.get("mana_cost") or 0), float(off.get("speed") or 0)
    spend = cost * rate + float(off.get("mana_cost_while_channelling") or 0)
    regen, leech = float(de.get("mana_regen") or 0), float(de.get("mana_leech_rate") or 0)  # leech comes only while hitting
    pool = float(de.get("mana_unreserved") or 0)
    dps = float(off.get("combined_dps") or 0)
    net = spend - regen - leech
    empty = pool / net if net > 1e-9 else None
    # Once the pool is gone, regeneration pays for part of the time, and leech comes only while hitting.
    share = 1.0 if spend - leech <= 1e-9 else min(1.0, max(0.0, regen / (spend - leech)))
    fight_dps = dps if empty is None or empty >= fight else dps * (empty + share * (fight - empty)) / fight
    out = {
        "mana_per_use": round(cost, 1),
        "uses_per_s": round(rate, 2),
        "mana_spent_per_s": round(spend, 1),
        "mana_back_per_s": round(regen + leech, 1),
        "mana_leech_per_s": round(leech, 1),
        "mana_pool": round(pool),
        "seconds_to_empty": None if empty is None else round(empty, 1),
        "dps": round(dps, 1),
        "sustained_dps": round(dps * share, 1),
        "fight_dps": round(fight_dps, 1),
        "life_per_use": round(float(off.get("life_cost") or 0), 1),
        "shock_chance_pct": round(float(off.get("shock_chance_on_hit") or 0), 2),
    }
    if off.get("aoe_radius_m"):
        out["radius_m"] = round(float(off["aoe_radius_m"]), 1)
    return out


def _starved(m: dict[str, Any], limit: float = STARVED_SECONDS) -> bool:
    if m["seconds_to_empty"] is None or m["seconds_to_empty"] >= limit:
        return False
    # Over a long fight any pool that empties is the problem the player asked about; over a short one, only a fast drain.
    return limit > STARVED_SECONDS or m["mana_back_per_s"] < 0.6 * m["mana_spent_per_s"]


def _rank(m: dict[str, Any]) -> tuple[float, float, float]:
    return (m["fight_dps"], m["seconds_to_empty"] if m["seconds_to_empty"] is not None else float("inf"), m["dps"])


def _entry(g: dict[str, Any]) -> dict[str, Any]:
    return {k: g[k] for k in _GEM_FIELDS if g.get(k) is not None}


def _set(client: PoB2Client, work: str, group: dict[str, Any], gems: list[dict[str, Any]]) -> dict[str, Any]:
    return client.call(
        "set_skill_group", build_id=work, group_index=group["index"], gems=gems, label=group.get("label") or "",
        set_as_main=True, include_in_full_dps=bool(group.get("include_in_full_dps")), main_active_skill=group.get("main_active_skill") or 1,
        **({"slot": group["slot"]} if group.get("slot") else {}),
    )["stats"]  # fmt: skip


_AREA_STAT_RE = re.compile(r"^(\w*?)area_of_effect_\+%(_final)? = (-?\d+)$", re.M)
_SUBSKILL_AOE_RE = re.compile(r"per_|for_|from_|each|minion|curse|echo|aftershock|fissure|splinter|cascade|next_skill")


def support_area_loss_note(conn: sqlite3.Connection, added: str | None, removed: str | None = None) -> str | None:
    """When PoB2 does not report an area radius for the skill, flag an unconditional Area of Effect loss from the gems."""
    def area(name: str | None, final: bool) -> int:
        if not name:
            return 0
        row = conn.execute("SELECT stats_text FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' LIMIT 1", (str(name).lower(),)).fetchone()
        total = 0
        for prefix, is_final, value in _AREA_STAT_RE.findall(str((row[0] if row else "") or "")):
            if bool(is_final) == final and not _SUBSKILL_AOE_RE.search(prefix):
                total += int(value)
        return total

    less = area(added, True)
    more_removed, more_added = area(removed, False), area(added, False)
    if added and less < 0:
        return f"{added} makes the area {-less}% smaller, so it hits fewer enemies in packs."
    if removed and more_removed > more_added:
        return f"Removing {removed} gives up {more_removed}% increased area, so it hits fewer enemies in packs."
    return None


def support_effect_note(conn: sqlite3.Connection, name: str) -> str | None:
    """Why PoB2's number for a support can be wrong: it counts charges at the configured number and leaves triggers
    and kill effects out. None when the support has no such effect."""
    row = conn.execute("SELECT stats_text FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' LIMIT 1", (str(name).lower(),)).fetchone()
    lines = [line for line in str((row[0] if row else "") or "").splitlines() if "flask" not in line and "charm" not in line]
    text = "\n".join(lines)
    if _CHARGE_RE.search(text):
        return f"{name} changes how charges are gained or spent. PoB2 counts charges at the configured number, so it cannot value this; test the charge cycle in game."
    if _UNCERTAIN_RE.search(text):
        return f"{name} has a trigger, combo or kill effect that PoB2 does not count; judge it by its text."
    if m := _UTILITY_RE.search(text):
        return f"{name} adds {m.group(1).capitalize()} effects that PoB2's damage number does not value: removing it loses them."
    if _PROJECTILE_RE.search(text):
        return (f"{name} adds chains, forks, pierces or bounces. PoB2 counts the hits on one target, so extra hits from it are "
                "not in the number: removing it loses them in packs.")
    return None


def shortfall(stats: dict[str, Any]) -> dict[str, float]:
    """Strength, Dexterity and Intelligence the gems and items need beyond what the character has."""
    attrs = stats.get("attributes") or {}
    return {a: max(0.0, float(attrs.get(f"req_{a}") or 0) - float(attrs.get(a) or 0)) for a in _ATTRIBUTES}


def _gem_view(g: dict[str, Any]) -> tuple[Any, ...]:
    return (str(g.get("name") or ""), g.get("level"), g.get("quality") or 0, g.get("enabled", True))


def _without_one(views: list[tuple[Any, ...]], name: str | None) -> list[tuple[Any, ...]]:
    out = list(views)
    at = next((i for i, v in enumerate(out) if name and v[0].lower() == name.lower()), None)
    if at is not None:
        out.pop(at)
    return out


def check_change(
    before: dict[str, Any], after: dict[str, Any], *, group_index: int | None = None, removed: str | None = None,
    added: str | None = None, passive_points: int = 0,
) -> dict[str, Any]:
    """What a change measured on a copy did besides the change itself, from the stats before and after.

    `problems` are changes nobody asked for (level, passive points, gear, other skills, gem levels, the measured skill),
    reservations the character cannot pay (Spirit, mana, a Life reservation that leaves no Life) and new severe PoB2
    warnings (negative mana or Life, a use limit PoB2 ignores, too many ascendancy points). `needs` are attributes the
    change leaves short, which a repair can fix. `new_warnings` are other PoB2 warnings that appeared, and Life the
    change newly reserves: they do not block the change but must be shown with it."""
    problems: list[str] = []
    cb, ca = before.get("character") or {}, after.get("character") or {}
    if int(ca.get("level") or 0) != int(cb.get("level") or 0):
        problems.append(f"changes the character level from {cb.get('level')} to {ca.get('level')}")
    used = int(ca.get("passive_points_used") or 0) - int(cb.get("passive_points_used") or 0)
    if used != passive_points:
        problems.append(f"changes the passive points used by {used:+d}")
    if int(ca.get("ascendancy_points_used") or 0) != int(cb.get("ascendancy_points_used") or 0):
        problems.append("changes the ascendancy points used")
    eq_b, eq_a = before.get("equipment") or {}, after.get("equipment") or {}
    if moved := sorted(s for s in set(eq_b) | set(eq_a) if eq_b.get(s) != eq_a.get(s)):
        problems.append(f"changes worn gear ({', '.join(moved[:3])})")
    groups_b = {g.get("index"): g for g in before.get("skills") or []}
    groups_a = {g.get("index"): g for g in after.get("skills") or []}
    for index, g in groups_b.items():
        h = groups_a.get(index)
        if h is None:
            problems.append(f"removes skill group {index}")
            continue
        old, new = [_gem_view(x) for x in g.get("gems") or []], [_gem_view(x) for x in h.get("gems") or []]
        if index != group_index:
            if old != new or g.get("enabled", True) != h.get("enabled", True):
                problems.append(f"changes skill group {index}")
            continue
        actives_b = [_gem_view(x) for x in g.get("gems") or [] if not x.get("support")]
        actives_a = [_gem_view(x) for x in h.get("gems") or [] if not x.get("support")]
        if actives_b != actives_a:
            problems.append("changes the skill gem or its level")
        # One instance each: a link with the same support twice keeps the other copy.
        kept_b = _without_one([_gem_view(x) for x in g.get("gems") or [] if x.get("support")], removed)
        kept_a = _without_one([_gem_view(x) for x in h.get("gems") or [] if x.get("support")], added)
        if sorted(kept_b) != sorted(kept_a):
            problems.append("changes the level or quality of another support")
        new_gem = next((x for x in h.get("gems") or [] if added and str(x.get("name") or "").lower() == added.lower()), None)
        if added and (new_gem is None or new_gem.get("not_applied")):
            problems.append(f"{added} does not apply to this skill")
    if (before.get("offense") or {}).get("main_skill_name") != (after.get("offense") or {}).get("main_skill_name"):
        problems.append("changes which skill is measured")
    db, da = before.get("defense") or {}, after.get("defense") or {}
    # A value PoB2 did not report on one side is not compared, so a missing field never reads as a change.
    if db.get("spirit_unreserved") is not None and da.get("spirit_unreserved") is not None:
        spirit_b, spirit_a = float(db["spirit_unreserved"]), float(da["spirit_unreserved"])
        if spirit_a < 0 and spirit_a < spirit_b - 0.5:
            problems.append(f"leaves unreserved Spirit at {spirit_a:.0f}")
    elif db.get("spirit_unreserved") is not None and da.get("spirit_unreserved") is None:
        problems.append("Spirit could not be read after the change")
    if all(d.get(k) is not None for d in (db, da) for k in ("mana", "mana_unreserved")):
        reserved_b = float(db["mana"]) - float(db["mana_unreserved"])
        reserved_a = float(da["mana"]) - float(da["mana_unreserved"])
        if reserved_a > reserved_b + 0.5:
            problems.append(f"reserves {reserved_a - reserved_b:.0f} more mana")
    disclosed: list[str] = []
    if all(d.get(k) is not None for d in (db, da) for k in ("life", "life_unreserved")):
        life_reserved_b = float(db["life"]) - float(db["life_unreserved"])
        life_reserved_a = float(da["life"]) - float(da["life_unreserved"])
        if life_reserved_a > life_reserved_b + 0.5:
            left = float(da["life_unreserved"])
            if left < 1:
                problems.append(f"reserves {life_reserved_a - life_reserved_b:.0f} Life and leaves {left:.0f} unreserved")
            else:
                disclosed.append(f"Reserves {life_reserved_a - life_reserved_b:.0f} more Life: {left:.0f} of {float(da['life']):.0f} stays unreserved.")
    short_b, short_a = shortfall(before), shortfall(after)
    attrs = after.get("attributes") or {}
    needs = {
        _ATTRIBUTES[a]: {"have": round(float(attrs.get(a) or 0)), "need": round(float(attrs.get(f"req_{a}") or 0))}
        for a in _ATTRIBUTES if short_a[a] > short_b[a] + 1e-6
    }
    old_warnings = set(before.get("warnings") or [])
    fresh = [w for w in after.get("warnings") or [] if w not in old_warnings and "Unmet" not in w and "Spirit" not in w]
    for w in [w for w in fresh if _SEVERE_WARNING_RE.search(w)]:
        problems.append(f"adds the warning: {w}")
        fresh.remove(w)
    return {"ok": not problems and not needs, "problems": problems, "needs": needs, "new_warnings": [*fresh, *disclosed]}


_AUTO_LEVEL_RE = re.compile(r'characterLevelAutoMode="true"')
_SAME_CHARACTER = ("level", "passive_points_used", "ascendancy_points_used", "allocated_node_ids")


def locked_copy(client: PoB2Client, build_id: str) -> tuple[str, bool]:
    """A disposable copy whose level PoB2 cannot change, and whether that worked.

    An imported build can set its level from the passives used, so a passive or attribute change on a copy would be
    compared at another level. The copy is loaded from the build's own file with automatic level off; everything else
    is the same. Changing the level through the class instead would reselect the ascendancy and drop its passives.
    When the copy does not match the build, a plain copy is returned with False."""
    exported = client.call("export_build", build_id=build_id)
    xml = str(exported.get("xml") or "")
    if not _AUTO_LEVEL_RE.search(xml):
        return client.call("clone_build", source_build_id=build_id)["build_id"], True
    before = (exported.get("stats") or client.call("get_stats", build_id=build_id)["stats"])["character"]
    try:
        work = client.call("import_build", code_or_xml=_AUTO_LEVEL_RE.sub('characterLevelAutoMode="false"', xml, count=1), keep_unlinked=True)["build_id"]
    except (KeyError, RuntimeError, ValueError):
        return client.call("clone_build", source_build_id=build_id)["build_id"], False
    try:
        after = client.call("get_stats", build_id=work)["stats"]["character"]
        if all(before.get(k) == after.get(k) for k in _SAME_CHARACTER):
            return work, True
    except Exception:
        client.call("delete_session", build_id=work)  # never leave the copy behind
        raise
    client.call("delete_session", build_id=work)
    return client.call("clone_build", source_build_id=build_id)["build_id"], False


def attribute_repair(client: PoB2Client, conn: sqlite3.Connection, build_id: str, before: dict[str, Any]) -> dict[str, Any] | None:
    """Point allocated Attribute passives with spare points at the attribute a change left short, on this copy.

    Returns the switches and the stats after them when every requirement met in `before` is met again with the same
    level and passive points, otherwise None. The copy keeps the switches."""
    from poe2_mcp.tree_layout import extract_pob_attr_overrides

    stats = client.call("get_stats", build_id=build_id)["stats"]
    short = shortfall(stats)
    if not any(short.values()) or not stats.get("attributes"):
        return None
    try:
        choices = extract_pob_attr_overrides(client.call("export_build", build_id=build_id)["pob_code"]) or {}
    except (KeyError, RuntimeError, ValueError):
        return None
    allocated = {int(n) for n in (stats.get("character") or {}).get("allocated_node_ids") or []}
    if not allocated:
        return None
    marks = ",".join("?" * len(allocated)) or "NULL"
    attribute_nodes = {int(r[0]) for r in conn.execute(f"SELECT id FROM passives WHERE name = 'Attribute' AND id IN ({marks})", sorted(allocated))}
    letter_of = {v: k for k, v in _ATTRIBUTE_LETTER.items()}
    current = {int(n): letter_of[c] for n, c in choices.items() if int(n) in attribute_nodes and c in letter_of}
    switches: dict[str, str] = {}
    sources: dict[str, int] = {}
    tried = 0

    def switch(node: int, attr: str) -> dict[str, Any]:
        return client.call("modify_passives", build_id=build_id, alloc_ids=[], dealloc_ids=[], attr_switches={str(node): attr}, weapon_set=0, passive_choices={})["stats"]

    # Each switch is measured: a passive on another weapon set or one PoB2 does not count gives nothing, and is put back.
    for node, has in sorted(current.items()):
        short = shortfall(stats)
        want = max(short, key=lambda a: short[a])
        if short[want] <= 0 or tried >= _SWITCH_TRIALS:
            break
        attrs = stats.get("attributes") or {}
        if has == want or float(attrs.get(has) or 0) - float(attrs.get(f"req_{has}") or 0) < _ATTRIBUTE_PASSIVE:
            continue
        tried += 1
        after = switch(node, want)
        if shortfall(after)[want] < short[want] and not any(shortfall(after)[a] > short[a] for a in _ATTRIBUTES if a != want):
            stats = after
            switches[str(node)] = want
            sources[has] = sources.get(has, 0) + 1
        else:
            stats = switch(node, has)
    after = stats
    ca, cb = after.get("character") or {}, before.get("character") or {}
    if not switches or any(shortfall(after).values()) or ca.get("passive_points_used") != cb.get("passive_points_used"):
        return None
    if ca.get("level") != cb.get("level"):
        return None
    moved = ", ".join(f"{n} from {_ATTRIBUTES[a]}" for a, n in sources.items())
    to = ", ".join(sorted({_ATTRIBUTES[a] for a in switches.values()}))
    return {
        "attr_switches": switches,
        "stats": after,
        "do": f"Switch {len(switches)} Attribute passive{'' if len(switches) == 1 else 's'} ({moved}) to {to}",
        "note": "Tested on a copy at the same level and passive points: every requirement is met. A respec costs gold.",
    }


def _shock_protected(client: PoB2Client, conn: sqlite3.Connection, build_id: str, active: list[str], shock_source: bool | None) -> bool:
    """Whether this skill's Shock is something the build needs: the same rule that keeps Elemental Focus out."""
    probe = next((r[0] for r in conn.execute("SELECT name FROM gems WHERE gem_type = 'Support' AND stats_text LIKE '%cannot_inflict_elemental_ailments%' LIMIT 1")), None)
    return bool(probe) and "Shock" in optimizer._support_conflicts(client, conn, build_id, active, [probe], shock_source=shock_source).get(probe, "")


def _candidates(conn: sqlite3.Connection, active: list[str], other_used: set[str], tier: int | None, shock_source: bool | None) -> list[str]:
    names, _ = optimizer._rank_compatible_supports(conn, active, set(), other_used, True, None, tier, shock_source=shock_source)
    # Supports PoB2 counts at an unlimited best case (usage limits, flask charges, spent charges, one use in N) are left out:
    # their mana saving would be counted on every use.
    lineage, blocked, exact = optimizer._lineage_supports(conn), load_conditional_supports(conn), optimizer._exact_link_sizes(conn)
    out = []
    for n in names:
        row = conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type = 'Support' LIMIT 1", (n,)).fetchone()
        text = str(row[0] or "") if row else ""
        if _RESOURCE_RE.search(text) and "flask" not in text and n.lower() not in lineage | set(blocked) | set(exact):
            out.append(n)
    return out


def _keeps_charges(conn: sqlite3.Connection, skill: str, support: str) -> bool:
    """A fixed charge count cannot price losing a chance to keep charges the skill spends."""
    row = conn.execute("SELECT stats_text FROM gems WHERE name = ? COLLATE NOCASE AND gem_type = 'Support' LIMIT 1",
                       (support,)).fetchone()
    return bool(row and "charge_skip_consume_chance" in (row[0] or "")
                and optimizer._CHARGE_SPENDERS & optimizer._skill_traits(conn, [skill])["types"])


def _choose(usable: list[dict[str, Any]]) -> dict[str, Any]:
    """The swap to offer from rows sorted best first: within 2% over the fight, the most damage per use; then a swap with
    no prerequisite and no unmeasured loss when it keeps most of that fight damage."""
    band = [r for r in usable if r["fight_dps"] >= 0.98 * usable[0]["fight_dps"]]
    best = max(band, key=lambda r: (r["dps"], _rank(r)[1]))
    if "prerequisite" in best or "uncertain" in best:
        free = next((r for r in usable if "prerequisite" not in r and "uncertain" not in r and r["fight_dps"] >= _PREFER_FREE * best["fight_dps"]), None)
        if free:
            best = free
    return best


def review_supports(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    stats: dict[str, Any] | None = None,
    *,
    group_index: int | None = None,
    enemy: str | None = None,
    fight_seconds: float = FIGHT_SECONDS,
    shock_source: bool | None = None,
    always: bool = False,
    starved_seconds: float | None = None,
    repair: bool = True,
) -> dict[str, Any]:
    """Compare the current supports of the main skill with the best equal-count swap, against a boss.

    Works on a clone, so the build is never changed. `enemy` None uses a map or campaign boss below level 65 and the
    build's own boss level above it. Swaps are measured only when the skill runs dry (or with `always`): a full pool that
    lasts less than `starved_seconds` (15 s by default). Returns `starved`, `current`, `best_swap` (or None), `superior`,
    the exact `fix` and the `set_skill_setup` gems for it, a few `other_swaps`, `sustainable_swap` (the most damage among
    swaps whose mana never runs out over the fight), `needs_prerequisite` and `rejected` swaps, and `setup_problems` with
    supports already in the link that work against the skill. Each swap is checked on the copy (`check_change`); a swap
    that leaves an attribute short is offered only with a tested `prerequisite`. `gem_index` and `remove_gem_index`
    count the group's gems from 1, the active skill included."""
    stats = stats or client.call("get_stats", build_id=build_id)["stats"]
    limit = STARVED_SECONDS if starved_seconds is None else float(starved_seconds)
    groups = stats.get("skills") or []
    group = next((g for g in groups if (g.get("index") == group_index if group_index is not None else g.get("is_main")) and g.get("gems")), None)
    if not group:
        return {"starved": False, "reason": "No main skill group to review."}
    gems = group["gems"]
    active = [g["name"] for g in gems if not g.get("support") and g.get("name")]
    supports = [(pos, g) for pos, g in enumerate(gems, 1) if g.get("support") and g.get("name") and g.get("enabled", True)]
    level = int((stats.get("character") or {}).get("level") or 1)
    offense = stats.get("offense") or {}
    now = str(offense.get("enemy") or "None")
    target = enemy or (now if now in _BOSSES and level >= 65 else "Boss")
    shown = str(offense.get("main_skill_name") or "")
    # The label is the active skill PoB2 measures, never a support that happens to come first in the group. PoB2 can
    # show a gem's summon or totem skill under its own name ("Shockwave Slam" for Shockwave Totem): that is the same skill.
    skill = next((a for a in active if _key(a) == _key(shown)), None) or next((a for a in active if shows_skill(a, shown)), active[0] if active else "")
    if group_index is None:
        # The main group must be the skill PoB2 measures, or every swap would be judged on another skill's numbers.
        if not active:
            return {"starved": False, "group_index": group["index"], "reason": f"The selected group {group['index']} has no named skill, so no swap is reviewed."}
        if shown and not any(shows_skill(a, shown) for a in active):
            return {"starved": False, "group_index": group["index"], "skill": skill,
                    "reason": f"The selected group {group['index']} ({', '.join(active)}) is not the skill PoB2 measures ({shown}), so no swap is reviewed."}
    skill = skill or "the main skill"
    from poe2_mcp import rotation_cost

    try:
        unknown = rotation_cost.crossbow_mana_unknown(skill, float(offense.get("mana_cost") or 0)) if group_index is None else False
    except Exception:  # noqa: BLE001 - without PoB2 data the reading stands
        unknown = False
    if unknown:
        return {"starved": False, "cost_unknown": True, "group_index": group["index"], "skill": skill,
                "reason": f"PoB2 reads {skill}'s mana cost as 0, copied from its Load skill, so mana use and swaps for it cannot be measured."}
    if group_index is None and (placed := placement_cost_unknown(stats, skill if skill in active else None)):
        return {"starved": False, "cost_unknown": True, "group_index": group["index"], "skill": skill, "reason": placed}

    problems = [
        {"support": g["name"], "gem_index": pos, "why": why}
        for pos, g in supports
        for name, why in optimizer._support_conflicts(client, conn, build_id, active, [g["name"]], shock_source=shock_source).items()
    ]
    for pos, g in supports:
        if g.get("not_applied") and g.get("enabled", True):
            mate = optimizer.family_blocked(conn, g["name"], gems)
            problems.append({"support": g["name"], "gem_index": pos, "why": f"Does nothing on {skill}" + (f": only one of it and {mate} works." if mate else ".")})
    uncertain = {g["name"]: note for _, g in supports if (note := support_effect_note(conn, g["name"]))}

    work, locked = locked_copy(client, build_id)
    try:
        base_stats = config_stats = client.call("set_config", build_id=work, config={"enemyIsBoss": target})["stats"]
        if not group.get("is_main"):
            # The reviewed group becomes the measured skill on the copy, the same way every swap below is measured.
            try:
                base_stats = _set(client, work, group, [_entry(g) for g in gems])
            except (KeyError, RuntimeError, ValueError) as exc:
                return {"starved": False, "group_index": group["index"], "skill": skill, "unavailable": True,
                        "reason": f"PoB2 could not set group {group['index']} on a copy ({_short(exc)}), so no swap is reviewed."}
        if group_index is not None:
            # A group asked for by number: its cost is read from the copy that measures it, never from another skill.
            measured_off = base_stats.get("offense") or {}
            measured = str(measured_off.get("main_skill_name") or skill)
            skill = next((a for a in active if _key(a) == _key(measured)), None) or next((a for a in active if shows_skill(a, measured)), skill)
            try:
                unknown = rotation_cost.crossbow_mana_unknown(measured, float(measured_off.get("mana_cost") or 0))
            except Exception:  # noqa: BLE001 - without PoB2 data the reading stands
                unknown = False
            if unknown:
                return {"starved": False, "cost_unknown": True, "group_index": group["index"], "skill": measured,
                        "reason": f"PoB2 reads {measured}'s mana cost as 0, copied from its Load skill, so mana use and swaps for it cannot be measured."}
            measured_group = next((g for g in base_stats.get("skills") or [] if g.get("index") == group["index"]), group)
            if placed := placement_cost_unknown({**base_stats, "skills": [{**measured_group, "is_main": True}]}, skill if skill in active else None):
                return {"starved": False, "cost_unknown": True, "group_index": group["index"], "skill": skill, "reason": placed}
        current = _metrics(base_stats, fight_seconds) | {"supports": [g["name"] for _, g in supports]}
        out: dict[str, Any] = {
            "group_index": group["index"],
            "skill": skill,
            "enemy": target,
            "fight_seconds": fight_seconds,
            "support_sockets": {"used": len(supports), "assumed": len(supports), "note": "Swaps only: the same number of supports, so no extra socket is needed."},
            "measured": (
                f"PoB2's {base_stats['offense'].get('main_skill_stat_set_label') or 'main'} damage of {skill} against a {target.lower()} target, "
                "starting with full mana, using the skill without pause, no flask, no kills; leech only while hitting. "
                f"Each swap was checked on a copy at level {level} with the same passive points, gear and gem levels."
            ),
            "starved": _starved(current, limit),
            "current": current,
            "best_swap": None,
            "superior": False,
            "setup_problems": problems,
            **({"uncertain_supports": uncertain} if uncertain else {}),
            **({} if locked else {"level_note": "PoB2 could not lock the level on the copy; compare the level before acting."}),
        }
        if not out["starved"] and not always:
            return out
        if not supports:
            out["fix"] = f"{skill} has no support to swap. A free socket for Efficiency I or a Jeweller's Orb would be the next step."
            return out
        # Re-set the link unchanged first: when that alone moves groups (a skill granted by an item), no swap can be checked.
        try:
            control = check_change(config_stats, _set(client, work, group, [_entry(g) for g in gems]), group_index=group["index"])
        except (KeyError, RuntimeError, ValueError) as exc:
            # PoB2 refuses the link as it is (a gem it does not recognise): nothing can be checked, so nothing is offered.
            out["unavailable"] = True
            out["unchecked"] = [f"PoB2 could not re-set the link unchanged on a copy: {_short(exc)}"]
            out["fix"] = (f"No swap for {skill} could be checked on a copy: PoB2 could not re-set its link unchanged ({_short(exc)}). "
                          "Test a cheaper support (Efficiency I or II) in game, or add mana regeneration or leech.")
            return out
        moved = [p for p in control["problems"] if group.get("is_main") or p != "changes which skill is measured"]
        if moved:
            out["unchecked"] = moved
            out["fix"] = (f"No swap for {skill} could be checked on a copy: re-setting its link unchanged already {'; '.join(moved[:2])}. "
                          "Test a cheaper support (Efficiency I or II) in game, or add mana regeneration or leech.")
            return out

        other_used = {str(g.get("name") or "").lower() for grp in groups if grp is not group for g in grp.get("gems") or [] if g.get("support")}
        tier = optimizer.resolve_support_tier_cap(None, profiles.campaign_state(level)[0] if level < 65 else None)
        options = _candidates(conn, active, other_used, tier, shock_source)
        conflicts = optimizer._support_conflicts(client, conn, build_id, active, options, shock_source=shock_source)
        options = [o for o in options if o not in conflicts]
        protect_shock = current["shock_chance_pct"] > 0 and _shock_protected(client, conn, build_id, active, shock_source)
        rows: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        payloads: dict[tuple[int, str], list[dict[str, Any]]] = {}  # (removed gem position, added support)
        for pos, g in supports:
            if g.get("enabled", True) and not g.get("not_applied") and _keeps_charges(conn, skill, g["name"]):
                rejected.append({"remove": g["name"], "why": f"Keep it. {skill} spends charges and this support can preserve them."})
                continue
            kept = [s for p, s in supports if p != pos]
            kept_names = {s["name"].lower() for s in kept}
            kept_fams = set().union(*(optimizer._families(conn, s["name"]) for s in kept)) if kept else set()
            for name in options:
                if name.lower() in kept_names or name.lower() == g["name"].lower() or optimizer._families(conn, name) & kept_fams:
                    continue
                new = [_entry(x) if x is not g else {"name": name} for x in gems]
                try:
                    after = _set(client, work, group, new)
                except (KeyError, RuntimeError, ValueError) as exc:
                    rejected.append({"remove": g["name"], "add": name, "why": f"PoB2 could not apply it on a copy: {_short(exc)}"})
                    continue
                m = _metrics(after, fight_seconds)
                if m["life_per_use"] > current["life_per_use"] + 0.5:
                    continue  # paying with Life instead is not a fix
                check = check_change(base_stats, after, group_index=group["index"], removed=g["name"], added=name)
                if check["problems"]:
                    rejected.append({"remove": g["name"], "add": name, "why": "; ".join(check["problems"])})
                    continue
                row = {"remove": g["name"], "remove_gem_index": pos, "add": name, **m}
                if check["needs"]:
                    row["needs"] = check["needs"]
                if check["new_warnings"]:
                    row["new_warnings"] = check["new_warnings"]
                notes = [n for n in (uncertain.get(g["name"]), support_effect_note(conn, name)) if n]
                if notes:
                    row["uncertain"] = " ".join(notes)
                if not (current.get("radius_m") and m.get("radius_m")):
                    if area_note := support_area_loss_note(conn, name, g["name"]):
                        row["area_loss"] = area_note
                if protect_shock and m["shock_chance_pct"] < _SHOCK_WEAKENED * current["shock_chance_pct"]:
                    row["breaks"] = f"Removing {g['name']} cuts the Shock chance the build relies on."
                payloads[(pos, name)] = new
                rows.append(row)
        clean = sorted((r for r in rows if "breaks" not in r and "needs" not in r), key=_rank, reverse=True)
        short = sorted((r for r in rows if "breaks" not in r and "needs" in r), key=_rank, reverse=True)
        repaired: list[dict[str, Any]] = []
        tried: dict[str, bool] = {}  # support added -> whether a repair worked; one try per support
        for r in short if repair else []:
            if len(tried) >= _REPAIRS_TRIED or (clean and _rank(r) <= _rank(clean[0])):
                break
            if r["add"] in tried:
                continue
            tried[r["add"]] = False
            trial = client.call("clone_build", source_build_id=work)["build_id"]
            try:
                _set(client, trial, group, payloads[(r["remove_gem_index"], r["add"])])
                fix = attribute_repair(client, conn, trial, base_stats)
                if fix:
                    check = check_change(base_stats, fix["stats"], group_index=group["index"], removed=r["remove"], added=r["add"])
                    if check["ok"]:
                        m = _metrics(fix["stats"], fight_seconds)
                        # The repair met the requirement, so the measured shortfall is not carried along.
                        row = {k: v for k, v in r.items() if k not in ("needs", "new_warnings")}
                        repaired.append({**row, **m, "prerequisite": {k: fix[k] for k in ("do", "attr_switches", "note")},
                                         **({"new_warnings": check["new_warnings"]} if check["new_warnings"] else {})})
                        tried[r["add"]] = True
            except (KeyError, RuntimeError, ValueError):
                pass
            finally:
                client.call("delete_session", build_id=trial)
        usable = sorted([*clean, *repaired], key=_rank, reverse=True)
        waiting: dict[str, dict[str, Any]] = {}
        for r in short:
            if not tried.get(r["add"]) and r["add"] not in waiting:
                waiting[r["add"]] = r  # the best row of each support that stays short
        if waiting:
            out["needs_prerequisite"] = [
                {"remove": r["remove"], "add": r["add"], "needs": r["needs"],
                 "why": "Not offered: it leaves " + ", ".join(f"{a} at {v['have']} of {v['need']}" for a, v in r["needs"].items())
                 + (". Switching Attribute passives on a copy did not fix it." if r["add"] in tried else ". No repair was tested.")}
                for r in list(waiting.values())[:3]
            ]  # fmt: skip
        if rejected:
            out["rejected"] = rejected[:3]
        if not usable:
            out["fix"] = f"No checked swap of one support keeps {skill} going longer against a {target.lower()}."
            return out
        best = _choose(usable)
        usable = [best, *(r for r in usable if r is not best)]
        cur_rank = _rank(current)
        superior = best["fight_dps"] > 1.02 * current["fight_dps"] or (
            best["dps"] >= 0.99 * current["dps"] and best["fight_dps"] >= current["fight_dps"] and _rank(best)[1] > 1.1 * cur_rank[1]
        )
        if current["seconds_to_empty"] is not None:
            lasting = [r for r in usable if r["seconds_to_empty"] is None or r["seconds_to_empty"] >= fight_seconds]
            if lasting:
                keep = max(lasting, key=lambda r: (r["dps"], "prerequisite" not in r))
                out["sustainable_swap"] = {
                    k: keep[k] for k in ("remove", "remove_gem_index", "add", "mana_spent_per_s", "mana_back_per_s", "mana_leech_per_s", "seconds_to_empty",
                                         "dps", "fight_dps", "radius_m", "area_loss", "uncertain", "prerequisite", "new_warnings") if k in keep
                } | {"dps_change_pct": round(100 * (keep["dps"] / current["dps"] - 1), 1) if current["dps"] else 0.0}
        gems_after = [{"name": best["add"]} if i == best["remove_gem_index"] else _entry(g) for i, g in enumerate(gems, 1)]
        out.update(
            best_swap=best,
            superior=superior,
            other_swaps=[
                {k: r[k] for k in ("remove", "remove_gem_index", "add", "seconds_to_empty", "dps", "fight_dps", "uncertain", "prerequisite", "new_warnings") if k in r}
                for r in usable[1:4]
            ],
            **({"left_out": [{"remove": r["remove"], "add": r["add"], "why": r["breaks"]} for r in rows if "breaks" in r][:3]} if any("breaks" in r for r in rows) else {}),
        )
        if superior:
            trade = []
            if current.get("radius_m") and best.get("radius_m") and best["radius_m"] < 0.95 * current["radius_m"]:
                trade.append(f"area radius {current['radius_m']:g} -> {best['radius_m']:g} m")
            elif best.get("area_loss"):
                trade.append(best["area_loss"][0].lower() + best["area_loss"][1:].rstrip("."))
            first = f"First {best['prerequisite']['do'][0].lower()}{best['prerequisite']['do'][1:]} (tested on a copy; a respec costs gold). Then o" if "prerequisite" in best else "O"
            out["fix"] = (
                f"{first}n {skill} (skill group {group['index']}), replace {best['remove']} (gem {best['remove_gem_index']}) with {best['add']}. "
                f"Against a {target.lower()}: {_spend_change(current, best)}, a full pool lasts "
                f"{_fmt_s(current['seconds_to_empty'], current)} -> {_fmt_s(best['seconds_to_empty'], best)}, {current['dps']:,.0f} -> {best['dps']:,.0f} DPS, "
                f"{current['fight_dps']:,.0f} -> {best['fight_dps']:,.0f} DPS over a {fight_seconds:g} s fight."
                + (f" Trade-off: {', '.join(trade)}." if trade else "")
                + (f" {best['uncertain']}" if best.get("uncertain") else "")
                + (f" After the swap it still runs out of mana about {best['seconds_to_empty']:g} s into the fight; flasks or pauses must cover the rest."
                   if best.get("seconds_to_empty") is not None and best["seconds_to_empty"] < fight_seconds else "")
                + (f" Also new on the copy: {' '.join(best['new_warnings'])}" if best.get("new_warnings") else "")
            )
            out["set_skill_setup"] = {"group_index": group["index"], "gems": gems_after}
            if "prerequisite" in best:
                out["prerequisite"] = {"modify_passives": {"attr_switches": best["prerequisite"]["attr_switches"]}, "do": best["prerequisite"]["do"], "note": best["prerequisite"]["note"]}
        else:
            out["fix"] = f"The current supports already do best over a {fight_seconds:g} s fight against a {target.lower()}; no single checked swap measured clearly better."
        return out
    finally:
        try:
            client.call("delete_session", build_id=work)
        except Exception:
            pass


def _short(exc: BaseException) -> str:
    """A PoB2 error in one line, without a stack trace or a local path."""
    text = " ".join(str(exc).split())
    text = re.sub(r"(?:[A-Za-z]:)?[\\/][^\s:]*[\\/]", "", text)
    return (text[:160] + "...") if len(text) > 160 else (text or type(exc).__name__)


def _key(name: str) -> str:
    return re.sub(r"^(?:companion|minion|summon|spectre)\s*:\s*", "", " ".join(str(name).split()), flags=re.I).lower()


def _spend_change(a: dict[str, Any], b: dict[str, Any]) -> str:
    """The cost per use, or for a channelled skill whose cost per use reads 0, the mana spent per second."""
    if a["mana_per_use"] > 0 or b["mana_per_use"] > 0 or not (a["mana_spent_per_s"] or b["mana_spent_per_s"]):
        return f"{a['mana_per_use']:g} -> {b['mana_per_use']:g} mana per use"
    return f"{a['mana_spent_per_s']:g} -> {b['mana_spent_per_s']:g} mana spent per second"


def _fmt_s(t: float | None, m: dict[str, Any] | None = None) -> str:
    if t is not None:
        return f"{t:g} s"
    # Leech comes only while hitting, so a pool that holds with leech is not unlimited mana.
    return "the whole fight while hits land (leech)" if m and m.get("mana_leech_per_s") else "the whole fight"
