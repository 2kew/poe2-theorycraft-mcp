"""Measure the selected skill with and without manually maintained effects."""

from __future__ import annotations

import math
import re
import sqlite3
from contextlib import closing
from typing import Any

from poe2_mcp import db


CYCLE_SKILLS = {"Blade Vortex", "Duplicity"}


def recorded_cycle_rate(skill: str, profile: dict) -> float | None:
    """Check an authored observation, never infer cycle damage from a PoB snapshot."""
    if profile.get("measurement_source") != "in_game":
        return None
    duration = profile.get("recorded_seconds")
    total = profile.get("total_damage")
    rate = profile.get("dps")
    if not all(type(v) in (int, float) and 0 < v < math.inf for v in (duration, total, rate)):
        return None
    if skill == "Blade Vortex":
        if type(profile.get("starting_impales")) is not int or profile["starting_impales"] != 0:
            return None
    elif skill == "Duplicity":
        hits = profile.get("incoming_hits")
        if type(hits) is not int or hits <= 0:
            return None
    else:
        return None
    method = profile.get("method")
    if not isinstance(method, str) or not method.strip():
        return None
    evidence = method + " " + str(profile.get("assumptions", ""))
    # The source is a structured author declaration. Catch explicit contradictions,
    # while allowing explanations such as "did not use PoB2" or "no flasks".
    # Check the source independently of any arithmetic, even across sentences.
    source = r"\b(?:pob(?:\s*2)?|path of building(?:\s*2)?|tooltip|snapshot|displayed dps)\b"
    item = r"(?:the )?(?:displayed )?" + source + r"(?: (?:dps|numbers?|values?|snapshot|estimates?))?"
    sources = item + r"(?:(?:,\s*(?:(?:or|and|nor) )?|\s+(?:or|and|nor) )" + item + r")*"
    excluded = (
        r"\b(?:not|without|excluding|excluded|no|neither|instead of|rather than|did not|didn't)\s+"
        r"(?:(?:use|using|rely on|relying on|based on|derived from|from)\s+)?" + sources
        + "|" + sources + r"\s+(?:(?:was|were|is|are) (?:not|never)|wasn't|weren't|isn't|aren't|never) "
        r"(?:used|included|involved|consulted|relied on)\b"
    )
    evidence = re.sub(excluded, "", " ".join(evidence.replace("\u2019", "'").split()), flags=re.I)
    if re.search(source, evidence, re.I):
        return None
    if re.search(r"\b(?:unmeasured|unverified|hypothetical|estimated|extrapolat\w*|"
                 r"simulated|theoretical|assume[ds]?\s+(?:\d+|damage|dps|duration|rate)|"
                 r"(?:never|not) (?:actually |directly )?(?:measure\w*|record\w*|time\w*|observ\w*))\b",
                 evidence, re.I):
        return None
    observed = total / duration
    return observed if math.isclose(rate, observed, rel_tol=0.01, abs_tol=0.05) else None


def _manual_groups(stats: dict[str, Any], names: set[str]) -> dict[int, str]:
    groups = {}
    for group in stats.get("skills") or []:
        gems = group.get("gems") or []
        if (not gems or group.get("is_main") or not group.get("enabled", True)
                or group.get("spirit_reserved") or not group.get("index")):
            continue
        name = gems[0].get("name")
        if name in names and gems[0].get("enabled", True) and all(g.get("support") for g in gems[1:]):
            groups[group["index"]] = name
    return groups


def _read_dps(stats: dict, original: dict, *, mapping: bool) -> float:
    off = stats["offense"]
    def signature(s):
        o = s["offense"]
        main = next((g for g in s.get("skills", []) if g.get("is_main")), {})
        gem = next((g for g in main.get("gems", []) if not g.get("support")), {})
        return (s["character"]["level"], o["main_skill_name"], o.get("main_skill_stat_set_index"),
                o.get("main_skill_stat_set_label"), gem.get("skill_part"), gem.get("stage_count"),
                main.get("effective_weapon_set"))
    if signature(stats) != signature(original):
        raise ValueError("The selected skill or variant changed")
    enemy = off.get("enemy") or "None"
    if enemy != ("None" if mapping else original["offense"].get("enemy") or "None"):
        raise ValueError("Enemy changed")
    return float(off["combined_dps"])


def measure_setup(client: Any, build_id: str, stats: dict, curses: dict, mapping_uptime: float | None = None,
                  mapping_skills: list[str] | None = None, *, coverage: dict | None = None) -> dict:
    """One-at-a-time checks isolate each effect. The baseline removes all groups together.

    Mapping coverage is the player's estimate of the share of main-skill uses under the
    complete named setup. It does not represent the fraction of packs visited or wall time.
    """
    if (stats.get("offense") or {}).get("main_skill_name") in CYCLE_SKILLS:
        return {"skills": [], "unverified": "This skill needs a timed cycle. A coverage-weighted snapshot cannot establish its damage."}
    groups = _manual_groups(stats, {"Frost Bomb", "Pain Offering", *curses.get("curses", [])})
    if not groups:
        return {"unverified": "No supported manual setup found."} if mapping_uptime is not None else {}
    names = list(dict.fromkeys(groups.values()))
    selected = list(dict.fromkeys(mapping_skills or names))

    def snapshot(remove, *, mapping=False):
        work = client.call("clone_build", source_build_id=build_id)["build_id"]
        try:
            if mapping:
                measured = client.call("set_config", build_id=work, config={"enemyIsBoss": "None"})["stats"]
            for index, name in sorted(groups.items(), reverse=True):
                if name in remove:
                    measured = client.call("remove_skill_group", build_id=work, group_index=index)["stats"]
            if mapping and set(names) - set(remove):
                from poe2_mcp.damage_coverage import summarize
                audit = client.call("audit_unparsed_mods", build_id=work)
                invalid = summarize(audit).get("counted_but_has_no_effect", [])
                if invalid:
                    raise ValueError("Level cap")
            return _read_dps(measured, stats, mapping=mapping)
        finally:
            client.call("delete_session", build_id=work)

    result = {"skills": names}
    try:
        if curses.get("unverified"):
            raise ValueError("Incomplete baseline")
        active = _read_dps(stats, stats, mapping=False)
        only_curses = set(names) == set(curses.get("curses", []))
        before = float(curses["without_curses"]) if only_curses else snapshot(names)
        if coverage is None:
            from poe2_mcp.damage_coverage import for_build
            coverage = for_build(client, build_id)
        invalid = coverage.get("counted_but_has_no_effect") or []
        if invalid:
            return {**result, "without_setup": before, "unverified": " ".join(invalid)}
        off = {name: before if len(names) == 1 else snapshot([name]) for name in names}
        result.update(without_setup=before, with_setup=active, without_each=off,
                      note="PoB already includes the measured change. Do not add it again. Test button costs and uptime separately.")
        if mapping_uptime is not None:
            if (type(mapping_uptime) not in (float, int) or not 0 <= mapping_uptime <= 1
                    or not set(selected) <= set(names)):
                return {**result, "unverified": "Choose enabled setup skills and a mapping_uptime from 0 to 1."}
            pack_off = snapshot(names, mapping=True)
            pack_on = snapshot(set(names) - set(selected), mapping=True)
            weighted = pack_off + mapping_uptime * (pack_on - pack_off)
            result["mapping"] = {
                "skills": selected, "uptime": mapping_uptime, "without": pack_off, "with": pack_on,
                "dps": round(weighted, 1),
                "summary": (f"Mapping estimate with {', '.join(selected)} on {mapping_uptime:.1%} of main skill uses "
                            f"against normal enemies. {weighted:,.1f} DPS ({pack_off:,.1f} without setup, "
                            f"{pack_on:,.1f} with setup). Assumed coverage. Excludes time spent setting up and dodging."),
            }
    except (KeyError, TypeError, ValueError, RuntimeError, TimeoutError, OSError):
        result.pop("with_setup", None)
        result.pop("without_each", None)
        result["unverified"] = "Setup comparison unavailable. Verify the selected skill, gem level and target before quoting DPS."
    return result


def measure_curses(client: Any, build_id: str, stats: dict[str, Any]) -> dict[str, Any]:
    """Remove standalone curse groups on a clone, holding the enemy, variant and other buffs fixed."""
    groups = {}
    for group in stats.get("skills") or []:
        gems = group.get("gems") or []
        if not gems or group.get("is_main") or not group.get("enabled", True) or group.get("spirit_reserved"):
            continue
        if not gems[0].get("enabled", True) or any(not g.get("support") for g in gems[1:]):
            continue
        if group.get("index") and gems[0].get("name"):
            groups[group["index"]] = gems[0]["name"]
    if not groups:
        return {}
    try:
        with closing(db.connect_db()) as conn:
            names = {r[0] for r in conn.execute(
                """SELECT DISTINCT name FROM gems WHERE gem_type = 'Spell' AND tags_json LIKE '%"curse"%'"""
            )}
    except (sqlite3.Error, OSError, RuntimeError):
        return {"curses": [], "unverified": "Curse data unavailable. Verify the ordinary damage before quoting it."}
    indices = sorted((i for i, name in groups.items() if name in names), reverse=True)
    if not indices:
        return {}
    result = {"curses": [groups[i] for i in indices]}
    before = stats["offense"]
    try:
        return _remove_on_copy(client, build_id, before, result, indices)
    except (KeyError, ValueError, RuntimeError, TimeoutError, OSError):
        return {**result, "unverified": "Unverified. PoB2 could not measure the skill without the curse. Retry before quoting ordinary DPS."}


def _remove_on_copy(client: Any, build_id: str, before: dict, result: dict, indices: list[int]) -> dict[str, Any]:
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        for i in indices:
            after = client.call("remove_skill_group", build_id=work, group_index=i)["stats"]["offense"]
        if any(before.get(k) != after.get(k) for k in ("main_skill_name", "main_skill_stat_set_label", "enemy")):
            return {**result, "unverified": "Removing curses changed the selected skill, variant or enemy."}
        if before.get("combined_dps") is None or after.get("combined_dps") is None:
            return {**result, "unverified": "PoB2 returned no comparable DPS."}
        return {**result, "with_curses": before["combined_dps"], "without_curses": after["combined_dps"]}
    finally:
        client.call("delete_session", build_id=work)


def prepare_draft(result: dict[str, Any], curses: dict[str, Any], setup: dict | None = None) -> dict[str, Any]:
    """Give the player the default attack, the setup window and the resource budget separately."""
    stage = result.get("guide_stage")
    if not stage:
        return result
    if curses:
        result["curse_check"] = curses
        profiles = stage["damage_profiles"]
        ordinary = profiles["ordinary"]
        names = ", ".join(curses["curses"]) or "manual curses"
        profiles["buffed"] = {**ordinary, "assumptions": [f"{names} active on the target", "Uninterrupted main skill use"]}
        ordinary["assumptions"] = [f"Before casting {names}", "Uninterrupted main skill use"]
        ordinary["dps"] = round(curses["without_curses"], 1) if "without_curses" in curses else None
        ordinary["method"] = curses.get("unverified", "PoB2 combined DPS on a copy with manual curses removed")
        for name in curses["curses"]:
            upkeep = stage.setdefault("mechanic_upkeep", [])
            if not any(entry.get("mechanic") == name for entry in upkeep):
                upkeep.append({"mechanic": name, "source": name, "action": f"Cast {name} on the boss",
                               "when": "Before the damage window and again when the curse expires"})
    if setup:
        result["setup_check"] = setup
        if setup.get("unverified") or set(setup.get("skills", [])) - set(curses.get("curses", [])):
            profiles = stage["damage_profiles"]
            names = ", ".join(setup["skills"])
            profiles["buffed"] = {**profiles["ordinary"], "dps": setup.get("with_setup"),
                                  "method": setup.get("unverified", "PoB2 with manual setup enabled"),
                                  "assumptions": [f"{names} active", "Uninterrupted main skill use"]}
            profiles["ordinary"].update(dps=setup.get("without_setup"),
                                        assumptions=[f"Before using {names}"],
                                        method=setup.get("unverified", "PoB2 with manual setup removed"))
    for skill in stage["skills"]:
        if skill.get("gems", [])[:1] == ["Apocalypse"]:
            action = "Build 100 Glory with elemental hits, then activate Apocalypse. Its disasters trigger automatically during the buff."
            skill["notes"] = action
            for phase in ("mapping", "bossing"):
                steps = result["how_to_play"][phase]
                steps[:] = [s for s in steps if s.get("skill") != "Apocalypse"]
                steps.append({"skill": "Apocalypse", "detail": action, "stages": [stage["stage_id"]], "optional": True})
    return result
