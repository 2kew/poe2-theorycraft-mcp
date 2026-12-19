"""Equal-socket support swaps for a main skill that runs out of mana against a boss.

A damage ranking hides the cheap fix for a skill that runs dry: Efficiency I adds no damage per use, so it never ranks,
yet in the socket of Mana Leech it can keep the same damage going for longer. This review measures, on a disposable
clone set to a boss, the current link and every swap of one current support for one support that saves or recovers
mana. The socket count stays the same, so it never assumes a socket the player has not unlocked. It reports time to
empty, damage per second, damage sustained after the pool is gone and over a whole fight, and the exact swap.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from poe2_mcp import optimizer, profiles
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.usage_limits import load_usage_limits

FIGHT_SECONDS = 30.0  # a campaign or map boss under pressure; long enough for the pool to run out
STARVED_SECONDS = 15.0  # a full pool that lasts less than this against a boss is a resource problem
_BOSSES = ("Boss", "Pinnacle", "Uber")
# Support stats that lower what a use costs, or bring mana back while the skill is used.
_RESOURCE_RE = re.compile(
    r"cost_\+%_final = -|mana_cost_efficiency|mana_leech|mana_regeneration_rate|recover_%_mana_cost|usable_without_mana_cost"
)
_GEM_FIELDS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")
_SHOCK_WEAKENED = 0.75  # a swap that keeps less than this share of the Shock chance breaks a Shock loop


def support_sockets(level: int, have: int) -> int:
    """Support sockets to assume for a skill: what it already uses, or what is easy to have at this level (skills start
    with two, Jeweller's Orbs add more through the campaign and maps). Matches the sockets a draft fills by stage."""
    usual = 2 if level < 34 else 3 if level < 65 else 4 if level < 85 else 5
    return max(int(have), usual)


def _metrics(stats: dict[str, Any], fight: float) -> dict[str, Any]:
    off, de = stats["offense"], stats["defense"]
    cost, rate = float(off.get("mana_cost") or 0), float(off.get("speed") or 0)
    spend = cost * rate + float(off.get("mana_cost_while_channelling") or 0)
    regen, leech = float(de.get("mana_regen") or 0), float(de.get("mana_leech_rate") or 0)
    pool = float(de.get("mana_unreserved") or 0)
    dps = float(off.get("combined_dps") or 0)
    net = spend - regen - leech
    empty = pool / net if net > 1e-9 else None
    # Once the pool is gone, regeneration pays for part of the time, and leech comes only while hitting.
    share = 1.0 if spend - leech <= 1e-9 else min(1.0, max(0.0, regen / (spend - leech)))
    fight_dps = dps if empty is None or empty >= fight else dps * (empty + share * (fight - empty)) / fight
    return {
        "mana_per_use": round(cost, 1),
        "uses_per_s": round(rate, 2),
        "mana_spent_per_s": round(spend, 1),
        "mana_back_per_s": round(regen + leech, 1),
        "mana_pool": round(pool),
        "seconds_to_empty": None if empty is None else round(empty, 1),
        "dps": round(dps, 1),
        "sustained_dps": round(dps * share, 1),
        "fight_dps": round(fight_dps, 1),
        "life_per_use": round(float(off.get("life_cost") or 0), 1),
        "shock_chance_pct": round(float(off.get("shock_chance_on_hit") or 0), 2),
    }


def _starved(m: dict[str, Any]) -> bool:
    return m["seconds_to_empty"] is not None and m["seconds_to_empty"] < STARVED_SECONDS and m["mana_back_per_s"] < 0.6 * m["mana_spent_per_s"]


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


def _shock_protected(client: PoB2Client, conn: sqlite3.Connection, build_id: str, active: list[str], shock_source: bool | None) -> bool:
    """Whether this skill's Shock is something the build needs: the same rule that keeps Elemental Focus out."""
    probe = next((r[0] for r in conn.execute("SELECT name FROM gems WHERE gem_type = 'Support' AND stats_text LIKE '%cannot_inflict_elemental_ailments%' LIMIT 1")), None)
    return bool(probe) and "Shock" in optimizer._support_conflicts(client, conn, build_id, active, [probe], shock_source=shock_source).get(probe, "")


def _candidates(conn: sqlite3.Connection, active: list[str], other_used: set[str], tier: int | None, shock_source: bool | None) -> list[str]:
    names, _ = optimizer._rank_compatible_supports(conn, active, set(), other_used, True, None, tier, shock_source=shock_source)
    lineage, blocked, exact = optimizer._lineage_supports(conn), load_usage_limits(conn), optimizer._exact_link_sizes(conn)
    out = []
    for n in names:
        row = conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type = 'Support' LIMIT 1", (n,)).fetchone()
        text = str(row[0] or "") if row else ""
        if _RESOURCE_RE.search(text) and "flask" not in text and n.lower() not in lineage | set(blocked) | set(exact):
            out.append(n)
    return out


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
) -> dict[str, Any]:
    """Compare the current supports of the main skill with the best equal-count swap, against a boss.

    Works on a clone, so the build is never changed. `enemy` None uses a map or campaign boss below level 65 and the
    build's own boss level above it. Swaps are measured only when the skill runs dry (or with `always`). Returns
    `starved`, `current`, `best_swap` (or None), `superior`, the exact `fix` and the `set_skill_setup` gems for it,
    a few `other_swaps`, and `setup_problems` with supports already in the link that work against the skill.
    `gem_index` and `remove_gem_index` count the group's gems from 1, the active skill included."""
    stats = stats or client.call("get_stats", build_id=build_id)["stats"]
    groups = stats.get("skills") or []
    group = next((g for g in groups if (g.get("index") == group_index if group_index is not None else g.get("is_main")) and g.get("gems")), None)
    if not group:
        return {"starved": False, "reason": "No main skill group to review."}
    gems = group["gems"]
    active = [g["name"] for g in gems if not g.get("support") and g.get("name")]
    supports = [(pos, g) for pos, g in enumerate(gems, 1) if g.get("support") and g.get("name") and g.get("enabled", True)]
    level = int((stats.get("character") or {}).get("level") or 1)
    now = str((stats.get("offense") or {}).get("enemy") or "None")
    target = enemy or (now if now in _BOSSES and level >= 65 else "Boss")
    skill = active[0] if active else "the main skill"

    problems = [
        {"support": g["name"], "gem_index": pos, "why": why}
        for pos, g in supports
        for name, why in optimizer._support_conflicts(client, conn, build_id, active, [g["name"]], shock_source=shock_source).items()
    ]
    for pos, g in supports:
        if g.get("not_applied") and g.get("enabled", True):
            mate = optimizer.family_blocked(conn, g["name"], gems)
            problems.append({"support": g["name"], "gem_index": pos, "why": f"Does nothing on {skill}" + (f": only one of it and {mate} works." if mate else ".")})

    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        base_stats = client.call("set_config", build_id=work, config={"enemyIsBoss": target})["stats"]
        current = _metrics(base_stats, fight_seconds) | {"supports": [g["name"] for _, g in supports]}
        out: dict[str, Any] = {
            "group_index": group["index"],
            "skill": skill,
            "enemy": target,
            "fight_seconds": fight_seconds,
            "support_sockets": {"used": len(supports), "assumed": len(supports), "note": "Swaps only: the same number of supports, so no extra socket is needed."},
            "measured": (
                f"PoB2's {base_stats['offense'].get('main_skill_stat_set_label') or 'main'} damage of {skill} against a {target.lower()} target, "
                "starting with full mana, using the skill without pause, no flask, no kills; leech only while hitting."
            ),
            "starved": _starved(current),
            "current": current,
            "best_swap": None,
            "superior": False,
            "setup_problems": problems,
        }
        if not out["starved"] and not always:
            return out
        if not supports:
            out["fix"] = f"{skill} has no support to swap. A free socket for Efficiency I or a Jeweller's Orb would be the next step."
            return out

        other_used = {str(g.get("name") or "").lower() for grp in groups if grp is not group for g in grp.get("gems") or [] if g.get("support")}
        tier = optimizer.resolve_support_tier_cap(None, profiles.campaign_state(level)[0] if level < 65 else None)
        options = _candidates(conn, active, other_used, tier, shock_source)
        conflicts = optimizer._support_conflicts(client, conn, build_id, active, options, shock_source=shock_source)
        options = [o for o in options if o not in conflicts]
        protect_shock = current["shock_chance_pct"] > 0 and _shock_protected(client, conn, build_id, active, shock_source)
        rows: list[dict[str, Any]] = []
        for pos, g in supports:
            kept = [s for p, s in supports if p != pos]
            kept_names = {s["name"].lower() for s in kept}
            kept_fams = set().union(*(optimizer._families(conn, s["name"]) for s in kept)) if kept else set()
            for name in options:
                if name.lower() in kept_names or name.lower() == g["name"].lower() or optimizer._families(conn, name) & kept_fams:
                    continue
                new = [_entry(x) if x is not g else {"name": name} for x in gems]
                m = _metrics(_set(client, work, group, new), fight_seconds)
                if m["life_per_use"] > current["life_per_use"] + 0.5:
                    continue  # paying with Life instead is not a fix
                row = {"remove": g["name"], "remove_gem_index": pos, "add": name, **m}
                if protect_shock and m["shock_chance_pct"] < _SHOCK_WEAKENED * current["shock_chance_pct"]:
                    row["breaks"] = f"Removing {g['name']} cuts the Shock chance the build relies on."
                rows.append(row)
        usable = sorted((r for r in rows if "breaks" not in r), key=_rank, reverse=True)
        if not usable:
            out["fix"] = f"No measured swap of one support keeps {skill} going longer against a {target.lower()}."
            return out
        # Within 2% over the fight, keep the most damage per use: the player loses less when mana is not the limit.
        best = max((r for r in usable if r["fight_dps"] >= 0.98 * usable[0]["fight_dps"]), key=lambda r: (r["dps"], _rank(r)[1]))
        usable = [best, *(r for r in usable if r is not best)]
        cur_rank = _rank(current)
        superior = best["fight_dps"] > 1.02 * current["fight_dps"] or (
            best["dps"] >= 0.99 * current["dps"] and best["fight_dps"] >= current["fight_dps"] and _rank(best)[1] > 1.1 * cur_rank[1]
        )
        gems_after = [{"name": best["add"]} if i == best["remove_gem_index"] else _entry(g)
                      for i, g in enumerate(gems, 1)]
        out.update(
            best_swap=best,
            superior=superior,
            other_swaps=[
                {k: r[k] for k in ("remove", "remove_gem_index", "add", "seconds_to_empty", "dps", "fight_dps")}
                for r in usable[1:4]
            ],
            **({"left_out": [{"remove": r["remove"], "add": r["add"], "why": r["breaks"]} for r in rows if "breaks" in r][:3]} if any("breaks" in r for r in rows) else {}),
        )
        if superior:
            out["fix"] = (
                f"On {skill} (skill group {group['index']}), replace {best['remove']} (gem {best['remove_gem_index']}) with {best['add']}. "
                f"Against a {target.lower()}: {current['mana_per_use']:g} -> {best['mana_per_use']:g} mana per use, a full pool lasts "
                f"{_fmt_s(current['seconds_to_empty'])} -> {_fmt_s(best['seconds_to_empty'])}, {current['dps']:,.0f} -> {best['dps']:,.0f} DPS, "
                f"{current['fight_dps']:,.0f} -> {best['fight_dps']:,.0f} DPS over a {fight_seconds:g} s fight."
            )
            out["set_skill_setup"] = {"group_index": group["index"], "gems": gems_after}
        else:
            out["fix"] = f"The current supports already do best over a {fight_seconds:g} s fight against a {target.lower()}; no single swap measured clearly better."
        return out
    finally:
        try:
            client.call("delete_session", build_id=work)
        except Exception:
            pass


def _fmt_s(t: float | None) -> str:
    return "for good" if t is None else f"{t:g} s"
