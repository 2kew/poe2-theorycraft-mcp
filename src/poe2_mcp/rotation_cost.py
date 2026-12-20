"""Mana, Life and time for one whole round of a rotation.

PoB2 shows the cost of the selected skill only. A guide that budgets mana from that number forgets the curse, the dash or
the setup skill, and promises damage the character runs out of mana for.
"""

from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import Path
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


CROSSBOW_COST_UNVERIFIED = (
    "PoB2 copies a crossbow shot's cost from its Load skill. This shot's own level data in PoB2 lists a Mana cost and its Load "
    "skill lists none, so PoB2's 0 per shot is not a measurement: do not count this skill as free."
)

_SKILL_HEAD = re.compile(r'^skills\["([^"]+)"\] = \{', re.M)
_GEM_HEAD = re.compile(r'^\t\["[^"]+"\] = \{', re.M)
_EFFECT_IDS = re.compile(r'\b(?:grantedEffectId|additionalGrantedEffectId\d+) = "([^"]+)"')
_LEVELS = re.compile(r"^\tlevels = \{\n(.*?)^\t\},", re.M | re.S)
_MANA = re.compile(r"cost = \{[^}]*\bMana = (\d+(?:\.\d+)?)")


def _skill_blocks(src: Path) -> dict[str, str]:
    """PoB2's skill definitions by id, only the crossbow ones (shots and Load skills)."""
    blocks: dict[str, str] = {}
    for path in sorted((src / "Data" / "Skills").glob("*.lua")):
        text = path.read_text(encoding="utf-8", errors="replace")
        heads = list(_SKILL_HEAD.finditer(text))
        for head, nxt in zip(heads, heads[1:] + [None]):
            body = text[head.end():nxt.start() if nxt else len(text)]
            types = re.search(r"^\tskillTypes = \{([^\n]*)\}", body, re.M)
            if types and ("SkillType.CrossbowSkill]" in types.group(1) or "SkillType.CrossbowAmmoSkill]" in types.group(1)):
                blocks.setdefault(head.group(1), body)
    return blocks


def _lists_mana(body: str) -> bool:
    levels = _LEVELS.search(body)
    return any(float(m) > 0 for m in _MANA.findall(levels.group(1) if levels else ""))


@lru_cache(maxsize=4)
def crossbow_shot_data(src_dir: str | None = None) -> dict[str, dict[str, Any]]:
    """Crossbow shots in PoB2's local data (``src_dir``, PoB2's src folder; default the installed one), by lower-case name.

    A shot is a CrossbowSkill that is neither a grenade nor a Load (CrossbowAmmoSkill). CalcOffence adds the reload to its
    speed and copies its cost from the Load skill of the same gem; without one it keeps its own. Each entry says whether
    the shot's own level data lists a Mana cost, whether a Load skill is paired with it and lists one, and whether the shot
    is channelled. Empty when PoB2's data is not installed.
    """
    from poe2_mcp import config

    src = Path(src_dir) if src_dir else config.POB2_SRC_DIR
    try:
        blocks = _skill_blocks(src)
        gems = (src / "Data" / "Gems.lua").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    effects_of: dict[str, list[str]] = {}
    names_of: dict[str, list[str]] = {}
    heads = list(_GEM_HEAD.finditer(gems))
    for head, nxt in zip(heads, heads[1:] + [None]):
        body = gems[head.end():nxt.start() if nxt else len(gems)]
        ids = _EFFECT_IDS.findall(body)
        name = re.search(r'^\t\tname = "([^"]*)"', body, re.M)
        for effect in ids:
            effects_of.setdefault(effect, []).extend(ids)
            if name:
                names_of.setdefault(effect, []).append(name.group(1))
    found: dict[str, dict[str, Any]] = {}
    for sid, body in blocks.items():
        types = re.search(r"^\tskillTypes = \{([^\n]*)\}", body, re.M).group(1)  # type: ignore[union-attr]
        if "SkillType.CrossbowSkill]" not in types or "SkillType.Grenade]" in types or "SkillType.CrossbowAmmoSkill]" in types:
            continue
        loads = [e for e in dict.fromkeys(effects_of.get(sid, [])) if e in blocks and "SkillType.CrossbowAmmoSkill]" in blocks[e]]
        name = re.search(r'^\tname = "([^"]*)"', body, re.M)
        entry = {
            "skill_id": sid,
            "name": name.group(1) if name else sid,
            "own_mana_cost": _lists_mana(body),
            "load_skills": loads,
            "load_lists_cost": any(_lists_mana(blocks[e]) for e in loads),
            "channelled": "SkillType.Channel]" in types,
        }
        entry["missing_load_cost"] = bool(loads and entry["own_mana_cost"] and not entry["load_lists_cost"])
        for label in dict.fromkeys([entry["name"], *names_of.get(sid, [])]):
            key = label.strip().lower()
            if key in found:  # the same name twice: unknown if either reading is
                found[key] = {**found[key], "own_mana_cost": found[key]["own_mana_cost"] or entry["own_mana_cost"],
                              "load_skills": list(dict.fromkeys(found[key]["load_skills"] + loads)),
                              "missing_load_cost": found[key]["missing_load_cost"] or entry["missing_load_cost"],
                              "load_lists_cost": found[key]["load_lists_cost"] and entry["load_lists_cost"],
                              "channelled": found[key]["channelled"] or entry["channelled"]}
            else:
                found[key] = entry
    return found


def _shot(skill: str) -> dict[str, Any] | None:
    return crossbow_shot_data().get(str(skill or "").strip().lower())


def crossbow_mana_unknown(skill: str, mana_cost: float) -> bool:
    """True when PoB2's mana cost for ``skill`` is the 0 it copies from a Load skill that lists no cost.

    That is a crossbow shot whose own level data in PoB2 lists a Mana cost, paired with a Load skill that lists none, read at
    0 mana. A shot whose own data lists no cost (the weapon's Crossbow Shot, Requiem, Graven Stakes) is genuinely free, and a
    positive reading is PoB2's measurement. Skills that are not crossbow shots, or no installed PoB2 data, give False.
    """
    if mana_cost is not None and mana_cost > 0:
        return False
    shot = _shot(skill)
    return bool(shot and shot["missing_load_cost"])


def crossbow_skills(skills: list[str]) -> set[str]:
    """Names among `skills` that are crossbow shots in PoB2's local data. PoB2 adds their reload to the time of a use."""
    return {name for name in dict.fromkeys(skills) if _shot(name)}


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
        crossbow = {s.lower() for s in crossbow_skills(list(proper.values()))}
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
            reload_s: float | None = None
            cooled = float(off.get("cooldown") or 0) > 0
            shot = _shot(step["skill"]) if key in crossbow else None
            notes: list[str] = []
            if shot and not cooled and float(off.get("speed") or 0) > 0:
                # PoB2's cast rate of a crossbow shot leaves out the reload; its speed adds each shot's share of it.
                with_reload = float(off["speed"])
                reload_s = max(0.0, 1 / with_reload - (1 / speed if speed > 0 else 0.0))
                speed = with_reload
            row = {
                "skill": step["skill"],
                "uses": uses,
                "mana_per_use": round(float(off.get("mana_cost") or 0), 1),
                "life_per_use": round(float(off.get("life_cost") or 0), 1),
                "seconds": round(uses / speed, 2) if speed > 0 else 0.0,
            }
            if reload_s is not None:
                row["reload_s_per_use"] = round(reload_s, 2)
            elif shot and cooled:
                row["seconds_basis"] = "lower_bound"
                notes.append("A crossbow shot with a cooldown: PoB2 does not separate its reload from the cooldown, so the reload is "
                             "not counted and seconds is a lower bound.")
            if shot and shot["channelled"]:
                # Plasma Blast: held to charge, then released. PoB2's time per shot is not verified as one charge and release.
                row["seconds_basis"] = "unverified"
                row["release_time"] = "unknown"
                notes.append(f"{step['skill']} is channelled to charge each shot before it is released. How long a charge and "
                             "release take is not verified, so seconds is PoB2's figure, not a measured time per shot.")
            if crossbow_mana_unknown(step["skill"], float(off.get("mana_cost") or 0)):
                row["cost_unverified"] = CROSSBOW_COST_UNVERIFIED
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
                row.setdefault("seconds_basis", "lower_bound")
                notes.append("Charged in stages: the time here is one quick use, so add the charge time yourself.")
            if notes:
                row["note"] = " ".join(notes)
            rows.append(row)
    finally:
        client.call("delete_session", build_id=work)

    defense = stats["defense"]
    mana, life = sum(r["mana"] for r in rows), sum(r["life"] for r in rows)
    regen = float(defense.get("mana_regen") or 0)
    unverified = list(dict.fromkeys(r["skill"] for r in rows if r.get("cost_unverified")))
    # The same skill can be in several steps, and its cooldown counts for all of them.
    per_skill: dict[str, float] = {}
    for r in rows:
        per_skill[r["skill"].lower()] = per_skill.get(r["skill"].lower(), 0.0) + r.get("uses", 0) * r.get("cooldown_s", 0.0)
    limits = {
        "using the skills": sum(r["seconds"] for r in rows),
        "cooldowns": max(per_skill.values()),
        "mana regeneration": mana / regen if regen > 0 else 0.0,
    }
    # How far each limit can be trusted: PoB2's figure, a lower bound (the real time is at least this), or not verified at all.
    bases = [r.get("seconds_basis", "measured") for r in rows]
    basis = {
        "using the skills": "unverified" if "unverified" in bases else "lower_bound" if "lower_bound" in bases else "measured",
        "cooldowns": "measured",
        "mana regeneration": "lower_bound" if unverified else "measured",
    }
    limit = max(limits, key=lambda k: limits[k])
    round_basis = "unverified" if "unverified" in basis.values() else "lower_bound" if "lower_bound" in basis.values() else "measured"
    out: dict[str, Any] = {
        "steps": rows,
        "mana_per_round": round(mana, 1),
        "life_per_round": round(life, 1),
        "mana_regen_per_s": round(regen, 1),
        "life_regen_per_s": round(float(defense.get("net_life_regen") or 0), 1),
        "mana_pool": round(float(defense.get("mana_unreserved") or 0)),
        "shortest_round_s": round(limits[limit], 2),
        "limited_by": limit if round_basis == "measured" else None,
    }
    if round_basis != "measured":
        out["lower_bounds"] = [*(["mana_per_round"] if unverified else []),
                               *(["shortest_round_s"] if round_basis == "lower_bound" else []),
                               *[f"limit: {k}" for k in limits if basis[k] == "lower_bound"]]
        out["unverified"] = [*(["shortest_round_s"] if round_basis == "unverified" else []),
                             *[f"limit: {k}" for k in limits if basis[k] == "unverified"]]
        out["limits_s"] = {k: {"seconds": round(v, 2), "basis": basis[k]} for k, v in limits.items()}
        out["limited_by_unknown_because"] = (
            "At least one limit is a lower bound or unverified. See limits_s for the basis of each limit.")
    leechers = {k: round(v, 1) for k, v in leech_by_skill.items() if v > 0}
    notes = [
        "Regeneration only. Leech (mana_leech_per_s_while_using, while that skill hits) can make the round shorter, and so can flasks, "
        "mana on hit or kill and effects PoB2 does not count." if leechers else
        "Regeneration only: leech, flasks, mana on hit or kill and effects PoB2 does not count can shorten the round.",
        "Each use waits for its cooldown, so a round repeats only as fast as the cooldowns give uses back; stored_uses can be spent at once "
        "again only after all of them have recharged. Walking and dodging make it longer.",
    ]
    if leechers:
        out["mana_leech_per_s_while_using"] = leechers
    finishers = _finishers([r["skill"] for r in rows])
    if finishers:
        builders = [r["skill"] for r in rows if r["skill"] not in finishers]
        out["needs_a_resource"] = [
            f"{name} can only be used after you build up {what}. "
            + (f"Check that {', '.join(dict.fromkeys(builders))} builds it, and give it enough uses in this round to fill it."
               if builders else "No step here builds it, so the player cannot repeat this round. Add the skill that builds it, with enough uses to fill it.")
            for name, what in finishers.items()
        ]
        notes.append("Do not average damage over this round until needs_a_resource is answered.")
    if unverified:
        notes.append("The mana is not measured: see costs_unverified.")
    if round_basis == "lower_bound":
        notes.append("The round takes at least shortest_round_s: see lower_bounds.")
    elif round_basis == "unverified":
        notes.append("The time of a step is not verified, so shortest_round_s is not a measured round time: see unverified.")
    if not finishers and round_basis == "measured":
        notes.append("Average the damage of a round over this time.")
    out["note"] = " ".join(notes)

    warnings: list[str] = []
    fastest = max(limits["using the skills"], limits["cooldowns"])
    paid, stopped_by, lowest = _pay_for_rounds(rows, out["mana_pool"], regen, fastest, 1)
    if unverified:
        # Mana totals stay PoB2's numbers, but nothing may be claimed paid for while a step's cost is not measured.
        out["costs_unverified"] = unverified
        out["burst_from_full_mana"] = {"one_round_paid": None, "unknown_because": f"The cost of {', '.join(unverified)} is not measured: {CROSSBOW_COST_UNVERIFIED}"}
        warnings.append(f"mana_per_round counts {', '.join(unverified)} at PoB2's 0 per use, which is not a measurement, so it is a lower bound. "
                        "Do not write that the round is paid for, sustainable or mana positive, or which limit it hits, until the cost per shot is known.")
    elif basis["using the skills"] == "unverified" or (not paid and basis["using the skills"] == "lower_bound"):
        # Regeneration during the uses depends on how long they take, which is not measured here.
        out["burst_from_full_mana"] = {"one_round_paid": None, "unknown_because": "How long a step takes is not verified, and "
                                       "the mana regenerated during the round depends on it."}
    else:
        out["burst_from_full_mana"] = {"one_round_paid": bool(paid), **({"lowest_mana": round(lowest)} if paid else {"runs_out_at": stopped_by})}
        if not paid:
            warnings.append(f"Pressed without a pause, one round costs {mana:,.0f} mana. The {out['mana_pool']:,} available plus regeneration runs out at {stopped_by}.")
    if cycle_seconds is not None:
        gap = mana - regen * cycle_seconds
        pace: dict[str, Any] = {"cycle_seconds": cycle_seconds}
        if not unverified:
            pace["mana_left_over" if gap <= 0 else "mana_short_per_round"] = round(abs(gap), 1)
        elif gap > 0:
            pace["mana_short_per_round_at_least"] = round(gap, 1)
        else:
            pace["mana_left_over"] = None
        pace["life_spent_per_s"] = round(life / cycle_seconds, 1)
        rounds, stopped_by, _ = _pay_for_rounds(rows, out["mana_pool"], regen, cycle_seconds, 500)
        if stopped_by:
            pace["full_rounds_before_empty_at_most" if unverified else "full_rounds_before_empty"] = rounds
            if not unverified:
                pace["runs_out_at"] = stopped_by
        if cycle_seconds < limits["cooldowns"] or (cycle_seconds < fastest and basis["using the skills"] != "unverified"):
            pace["too_fast"] = "The skills cannot be used that quickly. See seconds and cooldown_s."
        elif basis["using the skills"] != "measured":
            pace["pace_unverified"] = ("How long the steps take is a lower bound or not verified, so this pace is not confirmed "
                                       "possible. See seconds_basis on the steps.")
        if unverified:
            pace["mana_unverified"] = (f"Leaves out the unmeasured cost of {', '.join(unverified)}: spending is a lower bound, so "
                                       "mana left over and whether the pace is sustainable are not known.")
        out["at_your_pace"] = pace
    if warnings:
        out["warning"] = " ".join(warnings)
    return out
