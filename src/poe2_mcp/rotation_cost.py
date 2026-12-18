"""Mana, Life and time for one whole round of a rotation.

PoB2 shows the cost of the selected skill only. A guide that budgets mana from that number forgets the curse, the dash or
the setup skill, and promises damage the character runs out of mana for.
"""

from __future__ import annotations

import math
from typing import Any

_GEM_KEYS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")


def _select(client: Any, build_id: str, group: dict[str, Any], active: int) -> dict[str, Any]:
    gems = [{k: g[k] for k in _GEM_KEYS if g.get(k) is not None} for g in group["gems"]]
    return client.call(
        "set_skill_group", build_id=build_id, group_index=group["index"], gems=gems, label=group.get("label") or "",
        set_as_main=True, include_in_full_dps=bool(group.get("include_in_full_dps")), main_active_skill=active,
    )["stats"]  # fmt: skip


def _select_named(client: Any, build_id: str, group: dict[str, Any], active: int, name: str) -> tuple[dict[str, Any], int]:
    """Select the skill called `name` in its group. A gem can grant several skills (a trap's explosion and throw, Null Trap's Grasp of Darkness),
    so the gem's place in the group is only where the search starts."""
    stats = _select(client, build_id, group, active)
    if str(stats["offense"].get("main_skill_name") or "").lower() == name.lower():
        return stats, active
    for index in range(1, 13):
        if index == active:
            continue
        found = _select(client, build_id, group, index)
        if str(found["offense"].get("main_skill_name") or "").lower() == name.lower():
            return found, index
    return _select(client, build_id, group, active), active


def other_set_warnings(client: Any, build_id: str, stats: dict[str, Any]) -> list[str]:
    """PoB2 checks attributes for the selected skill's weapon set only, but gear and passives can differ on the other one."""
    groups = [g for g in stats.get("skills") or [] if g.get("enabled", True) and any(x.get("gem_id") for x in g.get("gems") or [])]
    selected = next((g for g in groups if g.get("is_main")), None)
    current = (selected or {}).get("weapon_set") or 1
    other = next((g for g in groups if (g.get("weapon_set") or current) != current), None)
    if other is None:
        return []
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        seen = _select(client, work, other, 1).get("warnings") or []
    finally:
        client.call("delete_session", build_id=work)
    shown = {w.split(" (needed by")[0] for w in stats.get("warnings") or []}
    return [f"With weapon set {other['weapon_set']} out: {w}" for w in seen if "Unmet " in w and w.split(" (needed by")[0] not in shown]


def _pay_for_rounds(rows: list[dict[str, Any]], pool: float, regen: float, round_s: float, most: int) -> tuple[int, str, float]:
    """Play the rotation from a full pool: mana is paid when a use starts and comes back over time.

    Returns how many rounds could be paid for, the skill that could not be, and the lowest mana seen.
    """
    mana = lowest = pool
    started = [0.0] * len(rows)  # uses so far: 0.5 a round is one full use, at full cost, every second round
    used = 0.0  # seconds of skill use and waiting so far; a long use can run into the next round
    for done in range(most):
        for n, row in enumerate(rows):
            if "mana_per_s" in row:
                mana += (regen - row["mana_per_s"]) * row["seconds"]
                used += row["seconds"]
                if mana < -1e-6:
                    return done, row["skill"], lowest
                lowest, mana = min(lowest, mana), min(pool, mana)
                continue
            each = row["seconds"] / row["uses"]
            due = math.ceil((done + 1) * row["uses"] - 1e-9)
            while started[n] < due:
                if mana + 1e-6 < row["mana_per_use"]:
                    return done, row["skill"], lowest
                mana -= row["mana_per_use"]
                lowest = min(lowest, mana)
                mana = min(pool, mana + regen * each)
                used += each
                started[n] += 1
        idle = max(0.0, (done + 1) * round_s - used)
        mana = min(pool, mana + regen * idle)
        used += idle
    return most, "", lowest


def _finishers(skills: list[str]) -> dict[str, str]:
    """Skills of the round that need Glory or charges before they can be used: PoB2 counts them used back to back."""
    from poe2_mcp import db, drafting

    found: dict[str, str] = {}
    try:
        conn = db.connect_db()
    except Exception:  # noqa: BLE001 - without the database the round is still measured
        return found
    with conn:
        for name in dict.fromkeys(skills):
            row = conn.execute("SELECT stats_text FROM gems WHERE name = ? COLLATE NOCASE AND gem_type != 'Support' LIMIT 1", (name,)).fetchone()
            if row and (what := drafting._needs_resource(str(row[0] or ""))):
                found[name] = what
    conn.close()
    return found


def estimate_rotation_cost(client: Any, build_id: str, steps: list[dict[str, Any]], cycle_seconds: float | None = None) -> dict[str, Any]:
    """Cost and time of `steps` ([{"skill": name, "uses": n}], or "seconds" for a channelled skill), each skill measured as the selected skill of a copy of the build."""
    if not steps:
        raise ValueError("Pass the rotation as steps, e.g. [{'skill': 'Frost Bomb', 'uses': 3}, {'skill': 'Comet'}].")
    for step in steps:
        if not isinstance(step, dict) or not str(step.get("skill") or "").strip() or set(step) - {"skill", "uses", "seconds"} or {"uses", "seconds"} <= set(step):
            raise ValueError(f"Each step needs 'skill' and either 'uses' or, for a channelled skill, 'seconds'. Got {step!r}.")
        amount = step.get("uses", step.get("seconds", 1))
        if isinstance(amount, bool) or not isinstance(amount, (int, float)) or not 0 < amount < 1000:
            raise ValueError(f"uses and seconds must be a number above 0, got {amount!r}.")
    if cycle_seconds is not None and not 0 < cycle_seconds < 3600:
        raise ValueError("cycle_seconds must be above 0.")

    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        stats = client.call("get_stats", build_id=work)["stats"]
        where: dict[str, tuple[dict[str, Any], int]] = {}
        proper: dict[str, str] = {}  # how the build spells each skill
        for group in stats["skills"]:
            if not group.get("enabled", True):
                continue
            actives = [g for g in group["gems"] if not g.get("support") and g.get("enabled", True)]
            for n, gem in enumerate(actives, 1):
                where.setdefault(str(gem["name"]).lower(), (group, n))
                proper.setdefault(str(gem["name"]).lower(), str(gem["name"]))
        missing = [s["skill"] for s in steps if str(s["skill"]).strip().lower() not in where]
        if missing:
            names = ", ".join(sorted({g["name"] for group, _ in where.values() for g in group["gems"] if not g.get("support") and g["name"]}))
            raise ValueError(f"Not a skill of this build: {', '.join(missing)}. It has: {names}.")

        rows: list[dict[str, Any]] = []
        leech_by_skill: dict[str, float] = {}
        for step in steps:
            key = str(step["skill"]).strip().lower()
            step = {**step, "skill": proper.get(key, str(step["skill"]).strip())}
            group, active = where[key]
            measured, active = _select_named(client, work, group, active, step["skill"])
            off = measured["offense"]
            leech_by_skill[step["skill"]] = float((measured.get("defense") or {}).get("mana_leech_rate") or 0)
            per_s = {k: float(off.get(f"{k}_cost_while_channelling", off.get(f"{k}_cost_per_s")) or 0) for k in ("mana", "life")}
            if any(per_s.values()):
                if "seconds" not in step:
                    raise ValueError(f"{step['skill']} is channelled and pays per second. Pass 'seconds' (how long it is held each round) instead of 'uses'.")
                rows.append({
                    "skill": step["skill"], "seconds": step["seconds"],
                    "mana": round(step["seconds"] * per_s["mana"], 1), "life": round(step["seconds"] * per_s["life"], 1),
                    "mana_per_s": round(per_s["mana"], 1), "life_per_s": round(per_s["life"], 1),
                })  # fmt: skip
                continue
            if "seconds" in step:
                raise ValueError(f"{step['skill']} pays per use. Pass 'uses' instead of 'seconds'.")
            # `speed` is capped by the cooldown, which is counted separately below.
            uses, speed = step.get("uses", 1), float(off.get("cast_rate") or off.get("speed") or 0)
            row = {
                "skill": step["skill"],
                "uses": uses,
                "mana_per_use": round(float(off.get("mana_cost") or 0), 1),
                "life_per_use": round(float(off.get("life_cost") or 0), 1),
                "seconds": round(uses / speed, 2) if speed > 0 else 0.0,
            }
            if float(off.get("trap_cooldown") or 0) and off.get("trap_throw_skill"):
                # The selected skill of a trap is its explosion, which costs nothing: its throw pays, and the trap's cooldown limits the round.
                throw = _select(client, work, group, int(off["trap_throw_skill"]))["offense"]
                row["mana_per_use"], row["life_per_use"] = round(float(throw.get("mana_cost") or 0), 1), round(float(throw.get("life_cost") or 0), 1)
                row["stored_uses"] = int(off.get("stored_uses") or 1)
                _select(client, work, group, active)
            row["mana"], row["life"] = round(uses * row["mana_per_use"], 1), round(uses * row["life_per_use"], 1)
            if cooldown := float(off.get("trap_cooldown") or off.get("cooldown") or 0):
                row["cooldown_s"] = round(cooldown, 2)
            if off.get("charged_in_stages"):
                row["note"] = "Charged in stages: the time here is one quick use, so add the charge time yourself."
            rows.append(row)
    finally:
        client.call("delete_session", build_id=work)

    defense = stats["defense"]
    mana, life = sum(r["mana"] for r in rows), sum(r["life"] for r in rows)
    regen = float(defense.get("mana_regen") or 0)
    # The same skill can be in several steps, and its cooldown counts for all of them.
    per_skill: dict[str, float] = {}
    for r in rows:
        per_skill[r["skill"].lower()] = per_skill.get(r["skill"].lower(), 0.0) + r.get("uses", 0) * r.get("cooldown_s", 0.0)
    limits = {
        "using the skills": sum(r["seconds"] for r in rows),
        "cooldowns": max(per_skill.values()),
        "mana regeneration": mana / regen if regen > 0 else 0.0,
    }
    limit = max(limits, key=lambda k: limits[k])
    out: dict[str, Any] = {
        "steps": rows,
        "mana_per_round": round(mana, 1),
        "life_per_round": round(life, 1),
        "mana_regen_per_s": round(regen, 1),
        "life_regen_per_s": round(float(defense.get("net_life_regen") or 0), 1),
        "mana_pool": round(float(defense.get("mana_unreserved") or 0)),
        "shortest_round_s": round(limits[limit], 2),
        "limited_by": limit,
        "note": "Regeneration only: leech, flasks, mana on hit or kill and effects PoB2 does not count can shorten the round. Each use waits for its cooldown, "
        "so a round repeats only as fast as the cooldowns give uses back; stored_uses can be spent at once again only after all of them have recharged. "
        "Walking and dodging make it longer. Average the damage of a round over this time.",
    }
    if leechers := {k: round(v, 1) for k, v in leech_by_skill.items() if v > 0}:
        out["mana_leech_per_s_while_using"] = leechers
        out["note"] = out["note"].replace("Regeneration only: leech,", "Regeneration only. Leech (mana_leech_per_s_while_using, while that skill hits) can make the round shorter, and so can")
    finishers = _finishers([r["skill"] for r in rows])
    if finishers:
        builders = [r["skill"] for r in rows if r["skill"] not in finishers]
        out["needs_a_resource"] = [
            f"{name} can only be used after you build up {what}. "
            + (f"Check that {', '.join(dict.fromkeys(builders))} builds it, and give it enough uses in this round to fill it."
               if builders else "No step here builds it, so the player cannot repeat this round. Add the skill that builds it, with enough uses to fill it.")
            for name, what in finishers.items()
        ]
        out["note"] = out["note"].replace(" Average the damage of a round over this time.", " Do not average damage over this round until needs_a_resource is answered.")
    fastest = max(limits["using the skills"], limits["cooldowns"])
    paid, stopped_by, lowest = _pay_for_rounds(rows, out["mana_pool"], regen, fastest, 1)
    out["burst_from_full_mana"] = {"one_round_paid": bool(paid), **({"lowest_mana": round(lowest)} if paid else {"runs_out_at": stopped_by})}
    if not paid:
        out["warning"] = f"Pressed without a pause, one round costs {mana:,.0f} mana. The {out['mana_pool']:,} available plus regeneration runs out at {stopped_by}."
    if cycle_seconds is not None:
        gap = mana - regen * cycle_seconds
        out["at_your_pace"] = {
            "cycle_seconds": cycle_seconds,
            "mana_left_over" if gap <= 0 else "mana_short_per_round": round(abs(gap), 1),
            "life_spent_per_s": round(life / cycle_seconds, 1),
        }
        rounds, stopped_by, _ = _pay_for_rounds(rows, out["mana_pool"], regen, cycle_seconds, 500)
        if stopped_by:
            out["at_your_pace"]["full_rounds_before_empty"] = rounds
            out["at_your_pace"]["runs_out_at"] = stopped_by
        if cycle_seconds < max(limits["using the skills"], limits["cooldowns"]):
            out["at_your_pace"]["too_fast"] = "The skills cannot be used that quickly. See seconds and cooldown_s."
    return out
