"""Measure what the selected skill loses before a manually cast curse lands."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from poe2_mcp import db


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


def prepare_draft(result: dict[str, Any], curses: dict[str, Any]) -> dict[str, Any]:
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
    for skill in stage["skills"]:
        if skill.get("gems", [])[:1] == ["Apocalypse"]:
            action = "Build 100 Glory with elemental hits, then activate Apocalypse. Its disasters trigger automatically during the buff."
            skill["notes"] = action
            for phase in ("mapping", "bossing"):
                steps = result["how_to_play"][phase]
                steps[:] = [s for s in steps if s.get("skill") != "Apocalypse"]
                steps.append({"skill": "Apocalypse", "detail": action, "stages": [stage["stage_id"]], "optional": True})
    return result
