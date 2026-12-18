"""PoB2 blind-spot auditing, hypothesis simulation sandbox, and executable ledger overrides."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from poe2_mcp import combat_sim, ledger
from poe2_mcp.pob_client import PoB2Client

VALID_PROVENANCE = {
    "pob2_verified",
    "hypothesis_unverified",
    "in_game_confirmed",
    "in_game_busted",
}
CONFIRMED_STATUSES = {"confirmed", "verified_baseline"}
BUSTED_STATUSES = {"busted", "disproven"}


# Lines that change loot, experience or the map, not a fight: they never need testing for damage or defence.
_NO_COMBAT_RE = re.compile(
    r"\b(?:Gold|Rarity of Items|Item Rarity|Quantity of Items|Item Quantity|Experience gain|Light Radius|Waystones?|"
    r"Tablets?|Stack Size|Currency|Merchants?|Vendor)\b",
    re.I,
)


def _detect_archetype(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("re-inflict", "after expiring", "necrotic", "linger", "unscalable duration")):
        return "delayed_reinflict_dot"
    if any(k in low for k in ("overlap", "shotgun", "additional projectile", "fissure", "aftershock", "pulse", "nova", "explode")):
        return "multi_hit_overlap"
    if any(k in low for k in ("trigger", "meta", "energy", "cast on", "cooldown", "invoke", "when you")):
        return "trigger_chain_loop"
    if any(k in low for k in ("ward", "recoup", "deflect", "mitigat", "taken as", "bypass", "block", "guard")):
        return "defense_ward_or_mitigation"
    if any(k in low for k in ("convert", "as extra", "gained as")):
        return "conversion_or_extra"
    return "general_unmodeled"


def _passive_impact(issue: dict[str, Any]) -> str:
    if issue.get("ascendancy") or issue.get("node_type") == "Keystone":
        return "high"
    if issue.get("node_type") == "Notable":
        return "medium"
    return "low"


def _item_impact(issue: dict[str, Any]) -> str:
    rarity = str(issue.get("rarity") or "").upper()
    slot = str(issue.get("slot") or "")
    if rarity == "UNIQUE" or slot in {"Weapon 1", "Weapon 2", "Body Armour", "Amulet"}:
        return "high"
    if rarity == "RARE" or "Jewel" in slot:
        return "medium"
    return "low"


def _gem_impact(issue: dict[str, Any], main_group: int) -> str:
    if issue.get("status") == "unsupported_gem" or int(issue.get("group_index") or 0) == main_group:
        return "high"
    if issue.get("stat_id"):
        return "medium"
    return "low"


def _entry_covers_text_or_entity(
    entry: dict[str, Any],
    entity_names: list[str],
    text: str,
) -> bool:
    mc = entry.get("match_conditions") or {}
    ent_lowers = {n.strip().lower() for n in entity_names if n and n.strip()}
    for key in ("passives", "uniques", "skills"):
        for cand in mc.get(key) or []:
            c_low = str(cand).strip().lower()
            if c_low and (c_low in ent_lowers or any(c_low in e for e in ent_lowers)):
                return True
    line_low = (text or "").lower()
    for sub in mc.get("unparsed_substrings") or []:
        if str(sub).strip().lower() in line_low:
            return True
    return False


def _experiment_template(archetype: str, source_name: str, line: str) -> dict[str, Any]:
    templates = {
        "delayed_reinflict_dot": {
            "setup": f"Isolate '{source_name}' with no extra DoT procs against an Act 4+/Map boss.",
            "steps": "Inflict one base ailment, wait past its normal duration, count re-inflicted debuff icons and compare 10s boss HP loss with/without single-target snapshot mods.",
            "confirm_if": "Expired DoT re-inflicts at full duration and scales independent of normal stack cap.",
        },
        "multi_hit_overlap": {
            "setup": f"Test '{source_name}' against a stationary large boss vs single small target.",
            "steps": "Cast once per second and count distinct hit numbers / life-on-hit procs per cast (use low-damage link + flat gain on hit for exact hit count).",
            "confirm_if": "Measured hits-per-cast / procs-per-cast match expected overlap count.",
        },
        "trigger_chain_loop": {
            "setup": f"Equip '{source_name}' loop in a single-target arena and watch Spirit/Mana bar + trigger casts over 15s.",
            "steps": "Hold main cast for 15s and count triggered casts per 5s plus minimum unreserved Mana.",
            "confirm_if": "Observed trigger cadence and mana equilibrium stay within simulated bounds.",
        },
        "defense_ward_or_mitigation": {
            "setup": f"Take controlled physical/elemental hits from a predictable white/rare mob with '{source_name}' active vs removed.",
            "steps": "Record post-hit Life/ES/Ward delta over 5 clean hits of the same attack.",
            "confirm_if": "Observed damage taken matches modeled Ward/mitigation reduction.",
        },
        "conversion_or_extra": {
            "setup": f"Tooltip / freeze-shock-poison threshold A/B check with '{source_name}'.",
            "steps": "Compare resulting elemental ailment magnitude or tooltip DPS delta when adding pre- vs post-conversion scaling.",
            "confirm_if": "Scaling follows single-step PoE2 conversion rules with modeled multiplier.",
        },
    }
    tpl = templates.get(
        archetype,
        {
            "setup": f"Compare single-variable A/B behavior in hideout/boss arena with and without '{source_name}'.",
            "steps": f"Measure real hit/DoT/mitigation impact of: {line}",
            "confirm_if": "Observed delta matches your hypothesis and can be recorded via `record_mechanic_finding`.",
        },
    )
    return {
        "title": f"2-Minute A/B Test: {source_name}",
        "duration_min": 2,
        "target_line": line,
        "archetype": archetype,
        **tpl,
        "persist_via": (
            f"record_mechanic_finding(title=..., category=..., status='confirmed', details=..., "
            f"match_conditions={{...}}, pob_custom_mods=[...])"
        ),
    }


def audit_unparsed_mods(
    client: PoB2Client,
    build_id: str,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Scan a live PoB2 build for every passive, item, gem, or custom line ignored by PoB2."""
    raw = client.call("audit_unparsed_mods", build_id=build_id)
    stats = raw.get("stats") or {}
    main_group = int((stats.get("offense") or {}).get("main_socket_group") or 1)
    build_context = raw.get("build_context") or {}

    raw_passives = raw.get("passives") or []
    raw_items = raw.get("items") or []
    raw_gems = raw.get("gems") or []
    all_lines = (
        [p.get("line", "") for p in raw_passives]
        + [it.get("line", "") for it in raw_items]
        + [g.get("line", "") for g in raw_gems]
    )

    matched_entries = ledger.match_ledger_entries(
        build_context=build_context,
        unparsed_lines=all_lines,
        ledger_path=ledger_path,
    )

    def _enrich_issue(item: dict[str, Any], kind: str) -> dict[str, Any]:
        out = dict(item)
        line = str(out.get("line") or "")
        out["archetype"] = _detect_archetype(f"{line} {out.get('stat_id', '')}")
        if kind == "passive":
            out["impact"] = _passive_impact(out)
            entities = [str(out.get("node_name") or ""), str(out.get("ascendancy") or "")]
        elif kind == "item":
            out["impact"] = _item_impact(out)
            entities = [str(out.get("item_name") or ""), str(out.get("base_name") or "")]
        else:
            out["impact"] = _gem_impact(out, main_group)
            entities = [str(out.get("gem_name") or ""), str(out.get("group_label") or "")]

        if _NO_COMBAT_RE.search(line):
            out["impact"], out["archetype"] = "none", "no_combat_effect"
        cover = next((e for e in matched_entries if _entry_covers_text_or_entity(e, entities, line)), None)
        out["covered_by_ledger_id"] = cover["id"] if cover else None
        out["covered_by_status"] = cover["status"] if cover else None
        out["is_covered"] = cover is not None
        return out

    passives = [_enrich_issue(p, "passive") for p in raw_passives]
    items = [_enrich_issue(it, "item") for it in raw_items]
    gems = [_enrich_issue(g, "gem") for g in raw_gems]
    all_issues = passives + items + gems

    impact_counts = {"high": 0, "medium": 0, "low": 0, "none": 0}
    for iss in all_issues:
        impact_counts[iss["impact"]] = impact_counts.get(iss["impact"], 0) + 1

    has_critical_source = any(
        iss["impact"] == "high"
        and (
            iss.get("ascendancy")
            or iss.get("node_type") == "Keystone"
            or str(iss.get("rarity") or "").upper() == "UNIQUE"
            or iss.get("status") == "unsupported_gem"
        )
        for iss in all_issues
    )
    if impact_counts["high"] >= 3 or has_critical_source:
        reliability = "major_blind_spots"
    elif impact_counts["high"] > 0 or impact_counts["medium"] > 0:
        reliability = "partial_blind_spots"
    else:
        reliability = "high"

    suggested_experiments: list[dict[str, Any]] = []
    seen_exp_keys: set[tuple[str, str]] = set()
    for iss in all_issues:
        if iss["is_covered"] or iss["impact"] not in {"high", "medium"}:
            continue
        src = str(
            iss.get("node_name")
            or iss.get("item_name")
            or iss.get("base_name")
            or iss.get("gem_name")
            or "Unknown"
        )
        line = str(iss.get("line") or "")
        # One test per source and kind of mechanic: the same check covers its other lines.
        if (src, iss["archetype"]) in seen_exp_keys:
            continue
        seen_exp_keys.add((src, iss["archetype"]))
        suggested_experiments.append(_experiment_template(iss["archetype"], src, line))

    return {
        "build_id": build_id,
        "pob2_reliability": reliability,
        "summary": {
            "total_blind_spots": len(all_issues),
            "passive_blind_spots": len(passives),
            "item_blind_spots": len(items),
            "gem_blind_spots": len(gems),
            "impact_counts": impact_counts,
            "covered_by_ledger": sum(1 for iss in all_issues if iss["is_covered"]),
            "uncovered_count": sum(1 for iss in all_issues if not iss["is_covered"]),
        },
        "passives": passives,
        "items": items,
        "gems": gems,
        "custom_mod_blocks": raw.get("custom_mod_blocks") or [],
        "matched_ledger_entries": matched_entries,
        "suggested_experiments": suggested_experiments,
        "build_context": build_context,
    }


def _baseline_snapshot(stats: dict[str, Any]) -> dict[str, Any]:
    off = stats.get("offense") or {}
    dfn = stats.get("defense") or {}
    return {
        "main_skill": off.get("main_skill_name", ""),
        "combined_dps": round(float(off.get("combined_dps") or 0.0), 2),
        "total_dps": round(float(off.get("total_dps") or 0.0), 2),
        "poison_dps": round(float(off.get("poison_dps") or 0.0), 2),
        "bleed_dps": round(float(off.get("bleed_dps") or 0.0), 2),
        "ignite_dps": round(float(off.get("ignite_dps") or 0.0), 2),
        "average_hit": round(float(off.get("average_hit") or 0.0), 2),
        "speed": round(float(off.get("speed") or 0.0), 3),
        "crit_chance": round(float(off.get("crit_chance") or 0.0), 2),
        "mana_cost": round(float(off.get("mana_cost") or 0.0), 2),
        "life": round(float(dfn.get("life") or 0.0), 1),
        "energy_shield": round(float(dfn.get("energy_shield") or 0.0), 1),
        "mana": round(float(dfn.get("mana") or 0.0), 1),
        "mana_regen": round(float(dfn.get("mana_regen") or 0.0), 2),
        "mana_leech_rate": round(float(dfn.get("mana_leech_rate") or 0.0), 2),
        "total_ehp": round(float(dfn.get("total_ehp") or 0.0), 1),
        "phys_max_hit": round(float(dfn.get("phys_max_hit") or 0.0), 1),
    }


def _simulate_delayed_reinflict_dot(
    floor: dict[str, Any],
    p: dict[str, Any],
    duration_s: float,
    label: str,
) -> dict[str, Any]:
    reinflict_chance = max(0.0, min(1.0, float(p.get("reinflict_chance", 0.5))))
    reinflict_dur = max(0.5, float(p.get("reinflict_duration_s", 16.0)))
    non_necrotic_dur = max(0.2, float(p.get("non_necrotic_duration_s", 1.4)))
    pob_stacks = max(1.0, float(p.get("pob_assumed_stacks", 1.0)))
    snap_mult = max(1.0, float(p.get("optimistic_snapshot_mult", 1.8)))

    base_comb = float(floor["combined_dps"])
    base_poison = float(floor["poison_dps"])
    hit_dps = max(0.0, base_comb - base_poison)

    explicit_single = p.get("single_stack_dot_dps")
    single_stack_dot = float(explicit_single) if explicit_single is not None else (base_poison / pob_stacks)
    single_stack_dot = max(0.0, single_stack_dot)

    speed = max(0.25, float(floor["speed"]) or 1.0)
    if p.get("apply_cadence_s") is not None:
        cadence_s = max(0.1, float(p["apply_cadence_s"]))
    else:
        cadence_s = max(non_necrotic_dur, 1.0 / speed)

    dt = 0.05
    total_steps = max(1, int(round(duration_s / dt)))
    next_expiry_s = non_necrotic_dur
    active_stacks: list[list[float]] = []  # [remaining_s, expected_weight]

    target_times = sorted({t for t in (2.0, 5.0, 10.0, 16.0, float(duration_s)) if t <= duration_s + 1e-6})
    cp_idx = 0
    checkpoints: list[dict[str, Any]] = []
    sum_stacks = 0.0
    peak_stacks = 0.0

    for step in range(1, total_steps + 1):
        t = round(step * dt, 4)
        remaining: list[list[float]] = []
        for rem, w in active_stacks:
            nr = rem - dt
            if nr > 1e-6:
                remaining.append([nr, w])
        active_stacks = remaining

        if t + 1e-6 >= next_expiry_s:
            active_stacks.append([reinflict_dur, reinflict_chance])
            next_expiry_s += cadence_s

        cur_stacks = sum(w for _, w in active_stacks)
        sum_stacks += cur_stacks
        if cur_stacks > peak_stacks:
            peak_stacks = cur_stacks

        cons_dot = max(base_poison, single_stack_dot * (1.0 + min(0.5, cur_stacks * 0.25)))
        exp_dot = max(cons_dot, single_stack_dot * (1.0 + cur_stacks))
        opt_dot = max(exp_dot, single_stack_dot * (1.0 + cur_stacks * snap_mult))

        if cp_idx < len(target_times) and t + 1e-6 >= target_times[cp_idx]:
            checkpoints.append(
                {
                    "time_s": round(target_times[cp_idx], 2),
                    "expected_reinflicted_stacks": round(cur_stacks, 2),
                    "conservative_total_dps": round(hit_dps + cons_dot, 2),
                    "expected_total_dps": round(hit_dps + exp_dot, 2),
                    "optimistic_total_dps": round(hit_dps + opt_dot, 2),
                }
            )
            cp_idx += 1

    avg_stacks = sum_stacks / total_steps
    cons_dot_avg = max(base_poison, single_stack_dot * (1.0 + min(0.5, avg_stacks * 0.25)))
    exp_dot_avg = max(cons_dot_avg, single_stack_dot * (1.0 + avg_stacks))
    opt_dot_peak = max(exp_dot_avg, single_stack_dot * (1.0 + peak_stacks * snap_mult))

    cons_total = round(hit_dps + cons_dot_avg, 2)
    exp_total = round(max(cons_total, hit_dps + exp_dot_avg), 2)
    opt_total = round(max(exp_total, hit_dps + opt_dot_peak), 2)
    steady_exp = round(max(exp_total, hit_dps + single_stack_dot * (1.0 + peak_stacks)), 2)

    return {
        "assumptions": {
            "model": "delayed_reinflict_dot",
            "reinflict_chance": reinflict_chance,
            "reinflict_duration_s": reinflict_dur,
            "non_necrotic_duration_s": non_necrotic_dur,
            "apply_cadence_s": round(cadence_s, 3),
            "single_stack_dot_dps": round(single_stack_dot, 2),
            "optimistic_snapshot_mult": snap_mult,
            "duration_s": duration_s,
        },
        "projections": {
            "pob2_floor_dps": floor["combined_dps"],
            "conservative_dps": cons_total,
            "expected_dps": exp_total,
            "optimistic_dps": opt_total,
            "steady_state_expected_dps": steady_exp,
            "avg_reinflicted_stacks": round(avg_stacks, 2),
            "peak_reinflicted_stacks": round(peak_stacks, 2),
            "expected_multiplier_vs_pob2": round(exp_total / base_comb, 2) if base_comb > 0 else 1.0,
        },
        "ramp_checkpoints": checkpoints,
        "verification_experiment": _experiment_template("delayed_reinflict_dot", label, f"Duration {reinflict_dur}s @ {reinflict_chance*100:.0f}% re-inflict"),
    }


def _simulate_multi_hit_overlap(
    floor: dict[str, Any],
    p: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    # No made-up overlap: without expected_overlaps the expected figure equals PoB2's own number.
    low = max(0.1, float(p.get("min_overlaps", 1.0)))
    expected = max(0.1, float(p.get("expected_overlaps", low)))
    mults = sorted([low, expected, max(0.1, float(p.get("max_overlaps", max(expected, 4.0))))])
    applies_to = str(p.get("applies_to", "hits")).lower()
    if applies_to not in {"hits", "all", "ailments"}:
        raise ValueError(f"Unsupported applies_to '{applies_to}' for multi_hit_overlap; use hits, all, or ailments.")

    base_comb = float(floor["combined_dps"])
    dot_dps = float(floor["poison_dps"]) + float(floor["bleed_dps"]) + float(floor["ignite_dps"])
    hit_dps = max(0.0, base_comb - dot_dps)

    def _calc(m: float) -> float:
        if applies_to == "all":
            return base_comb * m
        if applies_to == "ailments":
            return hit_dps + dot_dps * m
        return hit_dps * m + dot_dps

    vals = [round(_calc(m), 2) for m in mults]
    return {
        "assumptions": {
            "model": "multi_hit_overlap",
            "applies_to": applies_to,
            "overlaps": {"conservative": mults[0], "expected": mults[1], "optimistic": mults[2]},
        },
        "projections": {
            "pob2_floor_dps": floor["combined_dps"],
            "conservative_dps": vals[0],
            "expected_dps": vals[1],
            "optimistic_dps": vals[2],
            "expected_multiplier_vs_pob2": round(vals[1] / base_comb, 2) if base_comb > 0 else 1.0,
        },
        "verification_experiment": _experiment_template("multi_hit_overlap", label, f"{mults[1]}x expected overlap ({applies_to})"),
        **({} if "expected_overlaps" in p else {
            "note": "expected_overlaps was not given, so the expected figure is PoB2's own. Count how many hits or projectiles of one use "
                    "land on a single enemy from the skill's text (explain_keywords, search_gems) and pass that number.",
        }),
    }


def _simulate_trigger_chain_loop(
    floor: dict[str, Any],
    p: dict[str, Any],
    duration_s: float,
    label: str,
) -> dict[str, Any]:
    trig_name = str(p.get("trigger_name", "Meta Trigger Spell"))
    trig_on = str(p.get("trigger_on", "crit")).lower()
    base_energy = max(1.0, float(p.get("energy_per_event", 25.0)))
    threshold = max(1.0, float(p.get("energy_threshold", 100.0)))
    base_icd = max(33.0, float(p.get("icd_ms", 150.0)))
    trig_mana = max(0.0, float(p.get("trigger_mana_cost", 35.0)))
    trig_dmg = max(50.0, float(p.get("trigger_hit_damage", max(500.0, floor["average_hit"] * 1.2))))
    hits_per_cast = max(1.0, float(p.get("hits_per_cast", 1.0)))
    mana_on_hit = max(0.0, float(p.get("mana_on_hit", 0.0)))

    crit_override = p.get("crit_chance")
    eff_crit = (
        float(crit_override)
        if crit_override is not None
        else (float(floor["crit_chance"]) if floor.get("crit_chance") is not None else 25.0)
    )
    primary_skill = {
        "name": floor["main_skill"] or "Primary Skill",
        "casts_per_sec": max(0.25, float(floor["speed"]) if floor.get("speed") else 2.0),
        "hits_per_cast": hits_per_cast,
        "crit_chance": eff_crit,
        "mana_cost": float(floor["mana_cost"]),
        "base_hit_damage": max(1.0, float(floor["average_hit"])),
    }
    if p.get("ailment_chance") is not None:
        primary_skill["ailment_chance"] = float(p["ailment_chance"])
    if trig_on in combat_sim.AILMENT_TYPES:
        # Typed ailment trigger: the primary's ailments are of that type (combat_sim keeps types separate).
        primary_skill["ailment_type"] = trig_on
    resources = {
        "max_mana": max(100.0, float(floor["mana"])),
        "mana_regen_per_sec": float(floor["mana_regen"]),
        "mana_leech_per_sec": float(floor["mana_leech_rate"]),
        "mana_on_hit": mana_on_hit,
    }

    regimes = [
        ("conservative", max(base_icd * 1.5, base_icd + 100.0), base_energy * 0.65),
        ("expected", base_icd, base_energy),
        ("optimistic", max(33.0, base_icd * 0.65), base_energy * 1.4),
    ]
    sim_runs: dict[str, Any] = {}
    dps_vals: list[float] = []
    base_comb = float(floor["combined_dps"])

    for rname, icd_val, e_val in regimes:
        sim = combat_sim.simulate_combat_loop(
            duration_s=duration_s,
            primary_skill=primary_skill,
            triggers=[
                {
                    "name": trig_name,
                    "trigger_on": trig_on,
                    "energy_per_event": e_val,
                    "energy_threshold": threshold,
                    "icd_ms": icd_val,
                    "mana_cost": trig_mana,
                    "base_hit_damage": trig_dmg,
                }
            ],
            resources=resources,
        )
        t_stat = (sim.get("triggers") or [{}])[0]
        proc_dps = (float(t_stat.get("procs") or 0) * trig_dmg) / duration_s
        total_dps = base_comb * (float(sim["primary_skill"]["uptime_pct"]) / 100.0) + proc_dps
        dps_vals.append(total_dps)
        sim_runs[rname] = {
            "icd_ms": round(icd_val, 1),
            "energy_per_event": round(e_val, 2),
            "procs": t_stat.get("procs", 0),
            "icd_blocked": t_stat.get("icd_blocked_ticks", t_stat.get("icd_blocked", 0)),
            "oom_blocked": t_stat.get("oom_blocked_ticks", t_stat.get("oom_blocked", 0)),
            "primary_uptime_pct": sim["primary_skill"]["uptime_pct"],
            "bottleneck": sim["bottleneck_diagnosis"],
            "modeled_total_dps": round(total_dps, 2),
        }

    cons_d = sim_runs["conservative"]["modeled_total_dps"]
    exp_d = sim_runs["expected"]["modeled_total_dps"]
    opt_d = sim_runs["optimistic"]["modeled_total_dps"]
    return {
        "assumptions": {
            "model": "trigger_chain_loop",
            "trigger_name": trig_name,
            "trigger_on": trig_on,
            "energy_threshold": threshold,
            "trigger_mana_cost": trig_mana,
            "trigger_hit_damage": round(trig_dmg, 2),
            "duration_s": duration_s,
        },
        "projections": {
            "pob2_floor_dps": floor["combined_dps"],
            "conservative_dps": round(min(cons_d, exp_d, opt_d), 2),
            "expected_dps": round(exp_d, 2),
            "optimistic_dps": round(max(cons_d, exp_d, opt_d), 2),
            "regime_conservative_dps": round(cons_d, 2),
            "regime_optimistic_dps": round(opt_d, 2),
            "expected_multiplier_vs_pob2": round(exp_d / base_comb, 2) if base_comb > 0 else 1.0,
        },
        "loop_regimes": sim_runs,
        "verification_experiment": _experiment_template("trigger_chain_loop", label, f"{trig_name} on {trig_on} @ {base_icd}ms ICD"),
    }


def _simulate_custom_override(
    floor: dict[str, Any],
    p: dict[str, Any],
    label: str,
) -> dict[str, Any]:
    def _triple(key: str, default: float = 1.0) -> list[float]:
        raw = p.get(key, [default, default, default])
        if isinstance(raw, (int, float)):
            v = float(raw)
            return [v, v, v]
        vals = sorted(float(x) for x in raw[:3])
        while len(vals) < 3:
            vals.append(vals[-1] if vals else default)
        return vals

    dps_m = _triple("dps_mult", 1.0)
    pois_m = _triple("poison_dps_mult", 1.0)
    ehp_m = _triple("ehp_mult", 1.0)
    mhit_m = _triple("max_hit_mult", 1.0)
    add_dps = float(p.get("added_dps", 0.0))
    add_ehp = float(p.get("added_ehp", 0.0))

    base_comb = float(floor["combined_dps"])
    base_pois = float(floor["poison_dps"])
    non_pois = max(0.0, base_comb - base_pois)

    dps_out = sorted(
        round(non_pois * dm + base_pois * dm * pm + add_dps, 2)
        for dm, pm in zip(dps_m, pois_m)
    )
    ehp_out = sorted(round(float(floor["total_ehp"]) * em + add_ehp, 1) for em in ehp_m)
    mhit_out = sorted(round(float(floor["phys_max_hit"]) * mm, 1) for mm in mhit_m)

    return {
        "assumptions": {
            "model": "custom_override",
            "dps_mult": dps_m,
            "poison_dps_mult": pois_m,
            "ehp_mult": ehp_m,
            "max_hit_mult": mhit_m,
            "added_dps": add_dps,
            "added_ehp": add_ehp,
            "notes": p.get("notes", ""),
        },
        "projections": {
            "pob2_floor_dps": floor["combined_dps"],
            "conservative_dps": dps_out[0],
            "expected_dps": dps_out[1],
            "optimistic_dps": dps_out[2],
            "conservative_ehp": ehp_out[0],
            "expected_ehp": ehp_out[1],
            "optimistic_ehp": ehp_out[2],
            "expected_phys_max_hit": mhit_out[1],
            "expected_multiplier_vs_pob2": round(dps_out[1] / base_comb, 2) if base_comb > 0 else 1.0,
        },
        "verification_experiment": _experiment_template("general_unmodeled", label, str(p.get("notes") or label)),
    }


# What each model reads. Any other name would be ignored without a word, so it is refused.
HYPOTHESIS_PARAMS: dict[str, frozenset[str]] = {
    "delayed_reinflict_dot": frozenset({
        "reinflict_chance", "reinflict_duration_s", "non_necrotic_duration_s", "pob_assumed_stacks", "optimistic_snapshot_mult",
        "single_stack_dot_dps", "apply_cadence_s",
    }),
    "multi_hit_overlap": frozenset({"min_overlaps", "expected_overlaps", "max_overlaps", "applies_to"}),
    "trigger_chain_loop": frozenset({
        "trigger_name", "trigger_on", "energy_per_event", "energy_threshold", "icd_ms", "trigger_mana_cost", "trigger_hit_damage",
        "hits_per_cast", "mana_on_hit", "crit_chance", "ailment_chance",
    }),
    "custom_override": frozenset({
        "dps_mult", "poison_dps_mult", "ehp_mult", "max_hit_mult", "added_dps", "added_ehp", "notes",
    }),
}  # fmt: skip


def simulate_mechanic_hypothesis(
    client: PoB2Client,
    build_id: str,
    model: str,
    params: dict[str, Any] | None = None,
    label: str | None = None,
    provenance: str = "hypothesis_unverified",
    duration_s: float = 20.0,
) -> dict[str, Any]:
    """Run an explicit, provenance-tagged hypothesis model on top of live PoB2 baseline stats."""
    if provenance not in VALID_PROVENANCE:
        raise ValueError(f"Invalid provenance '{provenance}'. Must be one of {sorted(VALID_PROVENANCE)}.")

    duration_s = max(2.0, min(120.0, float(duration_s)))
    p = dict(params or {})
    m = (model or "").strip().lower()
    if m in HYPOTHESIS_PARAMS and (unknown := sorted(set(p) - HYPOTHESIS_PARAMS[m])):
        raise ValueError(f"Unknown params for {m}: {', '.join(unknown)}. Use: {', '.join(sorted(HYPOTHESIS_PARAMS[m]))}.")
    stats = client.call("get_stats", build_id=build_id)["stats"]
    floor = _baseline_snapshot(stats)
    lbl = label or f"{m} hypothesis"

    if m == "delayed_reinflict_dot":
        body = _simulate_delayed_reinflict_dot(floor, p, duration_s, lbl)
    elif m == "multi_hit_overlap":
        body = _simulate_multi_hit_overlap(floor, p, lbl)
    elif m == "trigger_chain_loop":
        body = _simulate_trigger_chain_loop(floor, p, duration_s, lbl)
    elif m == "custom_override":
        body = _simulate_custom_override(floor, p, lbl)
    else:
        raise ValueError(
            f"Unknown hypothesis model '{model}'. Supported: delayed_reinflict_dot, multi_hit_overlap, trigger_chain_loop, custom_override."
        )

    return {
        "build_id": build_id,
        "label": lbl,
        "model": m,
        "provenance": provenance,
        "pob2_verified_floor": floor,
        **body,
    }


def apply_ledger_overrides(
    client: PoB2Client,
    build_id: str,
    include_hypotheses: bool = False,
    group_title: str = "poe2-tc: Ledger Overrides",
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Apply matching executable ledger overrides cleanly to a PoB2 build without mutating baseline provenance."""
    # Ensure idempotency: clear any prior run of this override group before capturing baseline.
    client.call("set_custom_mods", build_id=build_id, mods=[], group_title=group_title, mode="clear")

    audit = audit_unparsed_mods(client, build_id=build_id, ledger_path=ledger_path)
    base_stats = client.call("get_stats", build_id=build_id)["stats"]
    baseline_snap = _baseline_snapshot(base_stats)

    confirmed_entries: list[dict[str, Any]] = []
    hypothesis_entries: list[dict[str, Any]] = []
    busted_entries: list[dict[str, Any]] = []

    for entry in audit["matched_ledger_entries"]:
        st = str(entry.get("status") or "").lower()
        if st in CONFIRMED_STATUSES:
            confirmed_entries.append(entry)
        elif st in BUSTED_STATUSES:
            busted_entries.append(entry)
        else:
            hypothesis_entries.append(entry)

    active_entries = list(confirmed_entries)
    if include_hypotheses:
        active_entries.extend(hypothesis_entries)

    mods_to_apply: list[str] = []
    seen_mods: set[str] = set()
    for entry in active_entries:
        for mod_line in entry.get("pob_custom_mods") or []:
            mline = str(mod_line).strip()
            if mline and mline not in seen_mods:
                seen_mods.add(mline)
                mods_to_apply.append(mline)

    if mods_to_apply:
        mod_res = client.call(
            "set_custom_mods",
            build_id=build_id,
            mods=mods_to_apply,
            group_title=group_title,
            mode="replace",
            enabled=True,
        )
        after_snap = _baseline_snapshot(mod_res["stats"])
        parse_report = {
            "group_title": group_title,
            "parsed_lines": mod_res.get("parsed_lines") or [],
            "unparsed_lines": mod_res.get("unparsed_lines") or [],
        }
    else:
        after_snap = dict(baseline_snap)
        parse_report = {
            "group_title": group_title,
            "parsed_lines": [],
            "unparsed_lines": [],
        }

    sandbox_projections: list[dict[str, Any]] = []
    for entry in active_entries:
        sb = entry.get("sandbox_override")
        if not isinstance(sb, dict) or not sb.get("model"):
            continue
        is_conf = str(entry.get("status") or "").lower() in CONFIRMED_STATUSES
        prov = "in_game_confirmed" if is_conf else "hypothesis_unverified"
        proj = simulate_mechanic_hypothesis(
            client,
            build_id=build_id,
            model=str(sb["model"]),
            params=sb.get("params") or {},
            label=str(sb.get("label") or entry.get("title") or entry["id"]),
            provenance=prov,
            duration_s=float(sb.get("duration_s", 20.0)),
        )
        proj["ledger_entry_id"] = entry["id"]
        proj["ledger_status"] = entry.get("status")
        sandbox_projections.append(proj)

    busted_warnings = [
        {
            "id": e["id"],
            "title": e["title"],
            "status": e["status"],
            "matched_by": e.get("matched_by") or [],
            "details": e.get("details", ""),
        }
        for e in busted_entries
    ]

    remaining_uncovered = [
        iss
        for iss in (audit["passives"] + audit["items"] + audit["gems"])
        if not iss.get("is_covered")
    ]

    return {
        "build_id": build_id,
        "include_hypotheses": include_hypotheses,
        "pob2_reliability": audit["pob2_reliability"],
        "pob2_verified_baseline": baseline_snap,
        "after_pob_custom_overrides": after_snap,
        "applied_pob_custom_mods": mods_to_apply,
        "custom_mod_parse_report": parse_report,
        "applied_entries": [
            {
                "id": e["id"],
                "title": e["title"],
                "status": e["status"],
                "provenance": "in_game_confirmed" if str(e.get("status") or "").lower() in CONFIRMED_STATUSES else "hypothesis_unverified",
                "matched_by": e.get("matched_by") or [],
            }
            for e in active_entries
        ],
        "sandbox_projections": sandbox_projections,
        "busted_warnings": busted_warnings,
        "remaining_uncovered_blind_spots": remaining_uncovered,
        "suggested_experiments": audit["suggested_experiments"],
    }
