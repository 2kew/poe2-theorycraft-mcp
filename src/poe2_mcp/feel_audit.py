"""Maxroll-style playability & 'Feel Good' scorecard for PoB2 builds."""

from __future__ import annotations

import math
import sqlite3
from typing import Any


STAGE_TARGETS: dict[str, dict[str, float]] = {
    "campaign_early": {
        "dps_floor": 120.0,
        "dps_good": 450.0,
        "dps_great": 1400.0,
        "max_hit_floor": 350.0,
        "max_hit_good": 700.0,
        "max_hit_great": 1300.0,
        "ele_res_floor": 25.0,
        "chaos_res_floor": -25.0,
        "ms_good": 1.08,
    },
    "campaign_late": {
        "dps_floor": 1200.0,
        "dps_good": 4500.0,
        "dps_great": 15000.0,
        "max_hit_floor": 1000.0,
        "max_hit_good": 2000.0,
        "max_hit_great": 3800.0,
        "ele_res_floor": 50.0,
        "chaos_res_floor": -10.0,
        "ms_good": 1.15,
    },
    "early_maps": {
        "dps_floor": 8000.0,
        "dps_good": 25000.0,
        "dps_great": 80000.0,
        "max_hit_floor": 2500.0,
        "max_hit_good": 5000.0,
        "max_hit_great": 9000.0,
        "ele_res_floor": 75.0,
        "chaos_res_floor": 0.0,
        "ms_good": 1.20,
    },
    "endgame": {
        "dps_floor": 35000.0,
        "dps_good": 120000.0,
        "dps_great": 350000.0,
        "max_hit_floor": 4500.0,
        "max_hit_good": 8500.0,
        "max_hit_great": 16000.0,
        "ele_res_floor": 75.0,
        "chaos_res_floor": 25.0,
        "ms_good": 1.25,
    },
    "pinnacle": {
        "dps_floor": 80000.0,
        "dps_good": 250000.0,
        "dps_great": 800000.0,
        "max_hit_floor": 7000.0,
        "max_hit_good": 12500.0,
        "max_hit_great": 22000.0,
        "ele_res_floor": 75.0,
        "chaos_res_floor": 40.0,
        "ms_good": 1.25,
    },
}


def _clamp(val: float, lo: float = 0.0, hi: float = 10.0) -> float:
    return round(max(lo, min(hi, float(val))), 1)


def _log_curve(val: float, floor: float, good: float, great: float) -> float:
    if val <= 0:
        return 0.0
    if val >= great:
        return 10.0
    if val >= good:
        frac = (math.log10(val) - math.log10(good)) / max(1e-6, math.log10(great) - math.log10(good))
        return 7.5 + 2.5 * frac
    if val >= floor:
        frac = (math.log10(val) - math.log10(floor)) / max(1e-6, math.log10(good) - math.log10(floor))
        return 4.5 + 3.0 * frac
    ratio = val / max(1.0, floor)
    return 4.5 * max(0.0, ratio)


def _infer_clear_tags(stats: dict[str, Any], conn: sqlite3.Connection | None = None) -> list[str]:
    tags: set[str] = set()
    off = stats.get("offense", {})
    if float(off.get("aoe_radius_m", 0) or 0) >= 1.5:
        tags.add("AoE")
    gem_names: list[str] = []
    for grp in stats.get("skills", []):
        if grp.get("enabled", True):
            for g in grp.get("gems", []):
                if g.get("enabled", True) and g.get("name"):
                    gem_names.append(g["name"])

    joined = " ".join(gem_names).lower()
    for kw, label in (
        ("herald", "Herald"),
        ("plague", "PlagueSpread"),
        ("chain", "Chain"),
        ("fork", "Fork"),
        ("pierce", "Pierce"),
        ("ricochet", "Chain"),
        ("nova", "Nova"),
        ("arrow", "Projectile"),
        ("gas", "Cloud"),
        ("explosion", "Explosion"),
        ("burst", "AoE"),
        ("barrage", "MultiHit"),
    ):
        if kw in joined:
            tags.add(label)

    if conn is not None and gem_names:
        for gn in gem_names[:18]:
            row = conn.execute(
                "SELECT tag_string FROM gems WHERE LOWER(name) = ? LIMIT 1",
                (gn.lower(),),
            ).fetchone()
            if row and row["tag_string"]:
                for t in row["tag_string"].split(","):
                    ts = t.strip()
                    if ts in ("AoE", "Projectile", "Chaining", "Nova", "Herald", "Hazard", "Meta"):
                        tags.add(ts)
    return sorted(tags)


def _grade_from_score(score: float, fail_count: int) -> str:
    if fail_count >= 2 and score > 6.4:
        score = 6.4
    elif fail_count == 1 and score > 7.8:
        score = 7.8
    if score >= 9.2:
        return "S+"
    if score >= 8.4:
        return "S"
    if score >= 7.4:
        return "A"
    if score >= 6.2:
        return "B"
    if score >= 4.8:
        return "C"
    return "D"


def audit_build_feel(
    stats: dict[str, Any],
    stage_type: str = "endgame",
    active_buttons: int = 2,
    clear_tags: list[str] | None = None,
    ramp_time_s: float = 1.0,
    combat_sim_result: dict[str, Any] | None = None,
    mandatory_uniques: int = 0,
    conn: sqlite3.Connection | None = None,
    boss_stats: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a 6-axis Maxroll-style Feel Good scorecard + playability PASS/WARN/FAIL gates."""
    st_key = stage_type if stage_type in STAGE_TARGETS else "endgame"
    tgt = STAGE_TARGETS[st_key]

    char = stats.get("character", {})
    off = stats.get("offense", {})
    dfn = stats.get("defense", {})
    warnings = list(stats.get("warnings", []))

    inferred_tags = clear_tags if clear_tags is not None else _infer_clear_tags(stats, conn=conn)
    gates: list[dict[str, str]] = []

    # 1. Effective DPS & Bossing (prefer sustained boss stats over conditional full_dps)
    if boss_stats is not None:
        boff = boss_stats.get("offense", {})
        eff_dps = float(boff.get("combined_dps", 0) or 0)
        if eff_dps <= 0:
            eff_dps = float(boff.get("total_dps", 0) or 0) + float(boff.get("total_dot_dps", 0) or 0)
    else:
        breakdown = list(off.get("full_dps_breakdown") or [])
        has_triggered = any(item.get("trigger") for item in breakdown)
        comb = float(off.get("combined_dps", 0) or 0)
        if has_triggered and comb > 0:
            eff_dps = comb
        else:
            eff_dps = max(
                comb,
                float(off.get("full_dps", 0) or 0),
                float(off.get("total_dps", 0) or 0) + float(off.get("total_dot_dps", 0) or 0),
            )
    boss_raw = _log_curve(eff_dps, tgt["dps_floor"], tgt["dps_good"], tgt["dps_great"])
    ramp_penalty = max(0.0, (float(ramp_time_s) - 1.5) * 0.8)
    boss_score = _clamp(boss_raw - ramp_penalty)

    dps_label = "Sustained Boss DPS" if boss_stats is not None else "Effective DPS"
    if eff_dps < tgt["dps_floor"]:
        gates.append({"status": "FAIL", "category": "DPS", "message": f"{dps_label} ({eff_dps:,.0f}) is below {st_key} floor ({tgt['dps_floor']:,.0f})."})
    elif eff_dps < tgt["dps_good"]:
        gates.append({"status": "WARN", "category": "DPS", "message": f"{dps_label} ({eff_dps:,.0f}) clears {st_key} floor, below smooth target ({tgt['dps_good']:,.0f})."})
    else:
        gates.append({"status": "PASS", "category": "DPS", "message": f"{dps_label} ({eff_dps:,.0f}) meets/exceeds {st_key} benchmark ({tgt['dps_good']:,.0f})."})

    # 2. Clear Speed
    ms = float(dfn.get("movement_speed_mod", 1.0) or 1.0)
    spd = float(off.get("speed", 0.0) or 0.0)
    aoe_r = float(off.get("aoe_radius_m", 0.0) or 0.0)
    ms_pts = 4.0 * max(0.0, min(1.2, (ms - 0.85) / max(0.1, tgt["ms_good"] - 0.85)))
    spd_pts = 2.6 * max(0.0, min(1.15, spd / 2.2))
    cov_pts = min(3.2, len(inferred_tags) * 0.85 + (0.6 if aoe_r >= 2.0 else 0.0))
    clear_score = _clamp(ms_pts + spd_pts + cov_pts)

    # 3. Survivability
    phys_mh = float(dfn.get("phys_max_hit", 0) or 0)
    ele_mh = min(
        float(dfn.get("fire_max_hit", 0) or 0),
        float(dfn.get("cold_max_hit", 0) or 0),
        float(dfn.get("lightning_max_hit", 0) or 0),
    )
    chaos_mh = float(dfn.get("chaos_max_hit", 0) or 0)
    worst_mh = min(phys_mh, ele_mh) if (phys_mh > 0 and ele_mh > 0) else max(phys_mh, ele_mh)
    mh_score = _log_curve(worst_mh, tgt["max_hit_floor"], tgt["max_hit_good"], tgt["max_hit_great"])

    min_ele_res = min(
        float(dfn.get("fire_res", -50) or 0),
        float(dfn.get("cold_res", -50) or 0),
        float(dfn.get("lightning_res", -50) or 0),
    )
    chaos_res = 100.0 if dfn.get("chaos_inoculation") else float(dfn.get("chaos_res", 0) or 0)
    res_pen = 0.0
    if min_ele_res < tgt["ele_res_floor"]:
        deficit = tgt["ele_res_floor"] - min_ele_res
        res_pen += min(3.5, deficit / 15.0)
        gates.append({"status": "FAIL" if deficit >= 20 else "WARN", "category": "Resists", "message": f"Min elemental resist is {min_ele_res:.0f}% (target {tgt['ele_res_floor']:.0f}%)."})
    else:
        gates.append({"status": "PASS", "category": "Resists", "message": f"Elemental resistances meet {st_key} cap ({min_ele_res:.0f}%)."})

    if chaos_res < tgt["chaos_res_floor"]:
        res_pen += min(1.5, (tgt["chaos_res_floor"] - chaos_res) / 25.0)
        gates.append({"status": "WARN", "category": "Chaos Res", "message": f"Chaos resist is {chaos_res:.0f}% (target {tgt['chaos_res_floor']:.0f}%+)."})

    rec_total = (
        float(dfn.get("net_life_regen", 0) or 0)
        + float(dfn.get("net_es_regen", 0) or 0)
        + float(dfn.get("life_leech_rate", 0) or 0)
    )
    rec_bonus = 0.7 if rec_total >= 100 else (0.3 if rec_total > 0 else -0.5)
    surv_score = _clamp(mh_score - res_pen + rec_bonus)

    if worst_mh < tgt["max_hit_floor"]:
        gates.append({"status": "FAIL", "category": "1-Shot Safety", "message": f"Phys/Ele Max Hit ({worst_mh:,.0f}, Chaos {chaos_mh:,.0f}) is below {st_key} safety floor ({tgt['max_hit_floor']:,.0f})."})
    elif worst_mh < tgt["max_hit_good"]:
        gates.append({"status": "WARN", "category": "1-Shot Safety", "message": f"Phys/Ele Max Hit ({worst_mh:,.0f}, Chaos {chaos_mh:,.0f}) is playable but below comfortable ({tgt['max_hit_good']:,.0f})."})
    else:
        gates.append({"status": "PASS", "category": "1-Shot Safety", "message": f"Phys/Ele Max Hit ({worst_mh:,.0f}, Chaos {chaos_mh:,.0f}) clears {st_key} comfort floor."})

    # 4. Button Comfort
    btns = max(1, int(active_buttons))
    if btns <= 2:
        btn_base = 9.4
    elif btns == 3:
        btn_base = 8.0
    elif btns == 4:
        btn_base = 6.2
    else:
        btn_base = 4.2
    if spd < 1.0 and spd > 0:
        btn_base -= 1.5
    elif spd >= 1.8:
        btn_base += 0.5
    comfort_score = _clamp(btn_base)
    if btns >= 4:
        gates.append({"status": "WARN", "category": "Comfort", "message": f"{btns} active combat buttons risks piano-rotation fatigue."})

    # 5. Resource & Spirit Sustain
    spirit_unres = float(dfn.get("spirit_unreserved", 0) or 0)
    mana_unres = float(dfn.get("mana_unreserved", 0) or 0)
    life_unres = float(dfn.get("life_unreserved", 0) or 0)
    mana_cost = float(off.get("mana_cost", 0) or 0)
    mana_rec = float(dfn.get("mana_regen", 0) or 0) + float(dfn.get("mana_leech_rate", 0) or 0)
    mana_spend_ps = mana_cost * max(0.5, spd)

    sustain_score = 8.8
    spirit_tot = float(dfn.get("spirit", 0) or 0)
    char_level = float(char.get("level", 90) or 90)
    if spirit_unres < 0:
        sustain_score -= 4.5
        gates.append({"status": "FAIL", "category": "Spirit", "message": f"Unreserved Spirit is negative ({spirit_unres:.0f}). Persistent buffs won't stay active."})
    elif st_key in ("campaign_early", "campaign_late") and char_level < 60 and spirit_tot >= 100:
        sustain_score -= 1.2
        gates.append({"status": "WARN", "category": "Campaign Spirit", "message": f"Character Lv {char_level:.0f} has {spirit_tot:.0f} Spirit (future quest Spirit defaults likely enabled; Acts 1-2 have 30 Spirit, Acts 3-4 have 60)."})
    else:
        gates.append({"status": "PASS", "category": "Spirit", "message": f"Spirit budget valid ({spirit_unres:.0f} unreserved / {spirit_tot:.0f} total)."})

    if mana_unres < 0 or life_unres <= 0:
        sustain_score -= 4.0
        gates.append({"status": "FAIL", "category": "Pool", "message": "Unreserved Mana or Life is invalid."})
    elif mana_spend_ps > 0 and mana_rec < mana_spend_ps * 0.75:
        sustain_score -= 2.0
        gates.append({"status": "WARN", "category": "Mana Sustain", "message": f"Mana spend ({mana_spend_ps:.1f}/s) exceeds regen/leech ({mana_rec:.1f}/s); requires flask or on-hit/kill mana."})

    if combat_sim_result:
        diag = str(combat_sim_result.get("bottleneck_diagnosis", ""))
        if diag == "Sustainable loop":
            sustain_score = max(sustain_score, 9.2)
            gates.append({"status": "PASS", "category": "Combat Loop", "message": "33ms tick simulation confirmed sustainable trigger & resource loop."})
        elif diag in ("Mana starved", "Charge limited"):
            sustain_score = min(sustain_score, 4.5)
            gates.append({"status": "FAIL", "category": "Combat Loop", "message": f"33ms tick simulation flagged '{diag}'."})
        elif diag:
            sustain_score = min(sustain_score, 6.8)
            gates.append({"status": "WARN", "category": "Combat Loop", "message": f"33ms tick simulation flagged '{diag}'."})
    sustain_score = _clamp(sustain_score)

    # 6. Swap & Gear Smoothness
    swap_score = 9.4
    attr_warns = [w for w in warnings if "Unmet " in w]
    if attr_warns:
        swap_score -= min(4.5, 2.0 * len(attr_warns))
        for aw in attr_warns:
            gates.append({"status": "FAIL", "category": "Attributes", "message": aw})
    else:
        gates.append({"status": "PASS", "category": "Attributes", "message": "All attribute requirements met."})

    if st_key in ("campaign_early", "campaign_late") and mandatory_uniques > 0:
        swap_score -= min(3.5, mandatory_uniques * 1.8)
        gates.append({"status": "WARN", "category": "SSF/Campaign", "message": f"Relies on {mandatory_uniques} mandatory unique(s) during campaign."})
    elif mandatory_uniques >= 4:
        swap_score -= 1.2
    swap_score = _clamp(swap_score)

    overall = round(
        0.22 * clear_score
        + 0.20 * boss_score
        + 0.24 * surv_score
        + 0.12 * comfort_score
        + 0.12 * sustain_score
        + 0.10 * swap_score,
        1,
    )
    fail_cnt = sum(1 for g in gates if g["status"] == "FAIL")
    grade = _grade_from_score(overall, fail_cnt)

    if fail_cnt == 0 and overall >= 8.2:
        verdict = f"Feels great for {st_key}: snappy clear, smooth {btns}-button loop, and solid {st_key} defenses."
    elif fail_cnt == 0:
        verdict = f"Playable and balanced for {st_key}; check WARN tags to push into S-tier comfort."
    else:
        verdict = f"Do NOT ship/swap yet: {fail_cnt} critical gate(s) failed for {st_key}."

    return {
        "stage_type": st_key,
        "overall_score": overall,
        "grade": grade,
        "verdict": verdict,
        "clear_tags": inferred_tags,
        "scores": {
            "clear_speed": {"score": clear_score, "note": f"MS {(ms*100):.0f}%, Speed {spd:.2f}/s, tags: {', '.join(inferred_tags) or 'Single-target'}"},
            "bossing": {"score": boss_score, "note": f"{eff_dps:,.0f} {'sustained boss' if boss_stats is not None else 'effective'} DPS (ramp {ramp_time_s:.1f}s)"},
            "survivability": {"score": surv_score, "note": f"Phys/Ele Max Hit {worst_mh:,.0f}, Chaos {chaos_mh:,.0f}, Min Ele Res {min_ele_res:.0f}%, Chaos {chaos_res:.0f}%"},
            "button_comfort": {"score": comfort_score, "note": f"{btns} active button(s), Speed {spd:.2f}/s"},
            "sustain": {"score": sustain_score, "note": f"Spirit unreserved {spirit_unres:.0f}, Mana regen+leech {mana_rec:.1f}/s vs ~{mana_spend_ps:.1f}/s"},
            "swap_smoothness": {"score": swap_score, "note": f"{len(attr_warns)} attr warning(s), {mandatory_uniques} mandatory unique(s)"},
        },
        "gates": gates,
    }
