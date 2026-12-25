"""The one number for what a skill does to a boss.

`reachable_damage` measures it, `feel_audit` grades it (with the Mana or Life it costs counted), and every place that shows, quotes or
grades damage takes it from here. PoB2's own figure stays next to it under its own name, because it counts a skill as always ready."""

from __future__ import annotations

from typing import Any

from poe2_mcp import feel_audit

SMALL_SHARE = 0.5  # of the whole build. Below it something else is what the build really lives on


def measure(client: Any, build_id: str, stats: dict[str, Any]) -> dict[str, Any]:
    """The reachable damage, or why it could not be worked out: PoB2 failing on one odd skill must not hide the stats."""
    from poe2_mcp.reachable_damage import reachable_damage

    try:
        return reachable_damage(client, build_id, stats)
    except Exception as exc:  # reported to the caller, not swallowed
        return {"sheet_dps": (stats.get("offense") or {}).get("combined_dps"), "reachable_boss_dps": None, "confidence": "none", "error": f"{type(exc).__name__}: {exc}"}


def carried_by_others(name: str, reachable: dict[str, Any] | None) -> str:
    """One plain sentence when the skill the build is named after is not what deals its damage. Empty when it is."""
    named, whole = (reachable or {}).get("main_skill_dps"), (reachable or {}).get("reachable_boss_dps") or 0
    others = {k: v for k, v in ((reachable or {}).get("split") or {}).items() if k != name}
    if named is None or not whole or named >= SMALL_SHARE * whole or not others:
        return ""
    first, most = max(others.items(), key=lambda kv: kv[1])
    return (f"{name} deals only {named:,.0f} of the {whole:,.0f} DPS this build has on a lone boss. {first} deals {most:,.0f}" + (", the most of all. " if most > named else ". ")
            + f"Say so to the player: this is {'a build around ' + first if most > SMALL_SHARE * whole else 'a build around several skills'}, and {name} is one part of it.")


def boss_damage(stats: dict[str, Any], reachable: dict[str, Any], graded: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """What to show for one boss: the named skill alone, how sure that is, what limits it, and the whole build split by skill.
    `graded` is the `dps` part of a feel check of the same stats. None when nothing was worked out."""
    if "main_skill_dps" not in reachable:
        return None
    name = str((stats.get("offense") or {}).get("main_skill_name"))
    graded = graded or feel_audit.audit_build_feel(stats, reachable=reachable)["dps"]
    out: dict[str, Any] = {"skill": name, "dps": graded.get("graded_value"), "how_sure": reachable.get("confidence"), "what_you_do": reachable.get("loop")}
    low, high = reachable.get("main_skill_range") or (0, 0)
    paid = (out["dps"] or 0) / reachable["main_skill_dps"] if reachable["main_skill_dps"] else 1.0  # below 1 when Mana or Life runs out
    if high > 1.01 * low:
        out["range"] = [round(low * paid, 1), round(high * paid, 1)]
    if graded.get("graded_on") == "sustained":
        out["before_mana_and_life_run_out"] = reachable["main_skill_dps"]
    if reachable.get("needs"):
        out["missing"] = reachable["needs"]
    if len(reachable.get("split") or {}) > 1:
        out["whole_build"] = {"dps": reachable["reachable_boss_dps"], "split": reachable["split"]}
    if better := reachable.get("better_without"):
        out["better_without"] = better
    if told := carried_by_others(name, reachable):
        out["who_deals_the_damage"] = told
    out["what_limits_it"] = [f"{x['factor']}: {x['arithmetic']}" for x in [*reachable.get("limits", []), *reachable.get("boosts", [])]]
    out["assumed"] = reachable.get("assumptions") or []
    out["pob2_shows"] = round(float((stats.get("offense") or {}).get("combined_dps") or 0), 1)
    return {k: v for k, v in out.items() if v not in ([], None) or k == "dps"}


def quote(sheet: dict[str, Any], stats: dict[str, Any], reachable: dict[str, Any]) -> dict[str, Any]:
    """`dps_to_quote`: the number of `boss_damage`, with PoB2's own figures (`sheet`) kept apart under `pob2`."""
    graded = feel_audit.audit_build_feel(stats, reachable=reachable)["dps"]
    found = boss_damage(stats, reachable, graded)
    own = {k: v for k, v in sheet.items() if k not in ("note", "totems_allowed", "mapping_estimate")}
    kept = {k: sheet[k] for k in ("totems_allowed", "mapping_estimate", "damage_per_use") if k in sheet}
    if found is None:
        if graded.get("graded_on") != "ungraded":
            return sheet  # the damage could not be worked out, so PoB2's figure is the only one
        return {"main_skill": None, "all_skills_together": None, **kept, "note": f"{graded['note']} {sheet['note']}", "pob2": own}
    value = found["dps"]
    first = (f"Quote {value:,.0f} for {found['skill']}: what it deals to a lone boss over a whole fight. {found['what_you_do']}" if value else
             f"Do not quote damage for {found['skill']} on a lone boss: it needs {reachable.get('needs') or 'something this build does not have'}. {found['what_you_do']}")
    if "before_mana_and_life_run_out" in found:
        first += f" It is {found['before_mana_and_life_run_out']:,.0f} until the Mana or Life runs out."
    if "range" in found:
        first += f" Give it as an estimate from {found['range'][0]:,.0f} to {found['range'][1]:,.0f}." if found["how_sure"] == "estimated" else ""
    if "who_deals_the_damage" in found:
        first += f" {found['who_deals_the_damage']}"
    return {"main_skill": value, **{k: found[k] for k in ("range", "whole_build") if k in found},
            "all_skills_together": reachable["reachable_boss_dps"], **kept, "note": f"{first} PoB2's own figures: {sheet['note']}", "pob2": own}


def rotation_profile(stage: dict[str, Any], found: dict[str, Any] | None) -> None:
    """Put the number for one boss next to PoB2's own in a guide stage, where the scorecard reads it."""
    profiles = stage["damage_profiles"]
    ordinary = profiles["ordinary"]
    if not found or found["dps"] is None or not ordinary.get("dps") or abs(found["dps"] / ordinary["dps"] - 1) < 0.01:
        return
    profiles["rotation"] = {**ordinary, "dps": round(found["dps"]), "skill": found["skill"],
                            "method": f"Estimate, not a PoB2 number. {found['what_you_do']} {'; '.join(found.get('what_limits_it', [])[:3])}".strip(),
                            "assumptions": ["A lone boss, with nothing else to kill", *[a.rstrip(".") for a in found.get("assumed", [])[:3]]]}
