"""Maxroll-style playability & 'Feel Good' scorecard for PoB2 builds."""

from __future__ import annotations

import difflib
import math
import re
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

STAGE_TYPES: tuple[str, ...] = tuple(STAGE_TARGETS)

# Highest character level still scored as Acts 1-2, and as entry mapping, when only "campaign" or "maps" is given.
_CAMPAIGN_EARLY_MAX_LEVEL = 33
_EARLY_MAPS_MAX_LEVEL = 84

_STAGE_ALIASES: dict[str, str] = {
    "early_campaign": "campaign_early",
    "late_campaign": "campaign_late",
    "interlude": "campaign_late",
    "interludes": "campaign_late",
    "early_mapping": "early_maps",
    "early_map": "early_maps",
    "late_maps": "endgame",
    "end_game": "endgame",
    "pinnacle_boss": "pinnacle",
    "pinnacle_bosses": "pinnacle",
    "uber": "pinnacle",
    "ubers": "pinnacle",
}
_LEVEL_DEPENDENT_STAGES: dict[str, tuple[int, str, str]] = {
    **{
        name: (_CAMPAIGN_EARLY_MAX_LEVEL, "campaign_early", "campaign_late")
        for name in ("campaign", "leveling", "levelling", "acts")
    },
    **{name: (_EARLY_MAPS_MAX_LEVEL, "early_maps", "endgame") for name in ("maps", "map", "mapping")},
}
# "act1", "Act 3", "campaign_act_2" and progression profile names such as "act2_trial1".
_ACT_RE = re.compile(r"(?:campaign_)?act_?([1-9])(?:_(?:early|end|trial_?\d))?")


# Below this share of the time a skill can be kept up, a long fight gets too little of its damage for the grade to stand.
_LEAST_MANA_SHARE = 0.35
# Below this level packs die in a few uses and a flask covers the rest (upgrades.runs_dry), so sustained damage is
# reported but the grade keeps the full figure.
_SUSTAIN_GRADED_FROM_LEVEL = 45
# Hit limits this far below a stage's minimum are one-shots from ordinary rares, not only from bosses.
_FRAGILE_PHYS_SHARE = 0.6
_FRAGILE_CHAOS_SHARE = 0.5
_FRAGILE_STAGES = ("endgame", "pinnacle")


def _uptime(spend: float, regen: float, leech: float = 0.0) -> float:
    """Solve uptime * (spend - leech) <= regen. Only passive recovery continues during pauses."""
    if spend <= 0 or spend <= leech:
        return 1.0
    return min(1.0, max(0.0, regen / (spend - leech)))


def unmeasured_mana_skill(offense: dict[str, Any], skill: str | None = None) -> str | None:
    """The main skill's name when PoB2's 0 mana per use for it is not a measurement (a crossbow shot that copies the
    missing cost of its Load skill, see rotation_cost.crossbow_mana_unknown), else None. ``skill`` names the main skill
    when ``offense`` has no ``main_skill_name`` (older saved stats)."""
    from poe2_mcp.rotation_cost import crossbow_mana_unknown

    name = str(offense.get("main_skill_name") or skill or "").strip()
    if not name:
        return None
    spent = float(offense.get("mana_cost") or 0) + float(
        offense.get("mana_cost_while_channelling", offense.get("mana_cost_per_s", 0)) or 0
    )
    return name if crossbow_mana_unknown(name, spent) else None


def _mana_unmeasured_text(skill: str) -> str:
    return (f"PoB2 reads 0 mana per use for {skill} because it copies the cost from the shot's Load skill, which lists none, "
            "while the shot's own data lists a Mana cost. The real cost is not measured")


def sustained_dps_estimate(
    offense: dict[str, Any], defense: dict[str, Any], dps: float, metric: str, level: float, skill: str | None = None
) -> dict[str, Any]:
    """Estimate the main skill's damage over a long fight from the mana and life it spends and gets back.

    ``sustained_dps`` is None when the resources do not decide the damage (minions), when the cost per use does not
    say how often the skill must be used (damage over time on its own) or when PoB2's mana cost is not a measurement
    (``unmeasured_mana_skill``; ``skill`` names the main skill for stats without ``main_skill_name``). Never higher than ``dps``.
    """
    out: dict[str, Any] = {"sustained_dps": None, "uptime": None, "mana_uptime": None, "life_uptime": None, "assumptions": []}
    notes: list[str] = out["assumptions"]
    if dps <= 0:
        out["summary"] = "No sustained figure: PoB2 reports no damage for the main skill."
        return out
    if (unpaid := unmeasured_mana_skill(offense, skill)) and not offense.get("minion") and metric != "total_dot_dps":
        out["mana_cost_measured"] = False
        out["summary"] = (f"No sustained figure: {_mana_unmeasured_text(unpaid)}, so how long mana keeps the skill up "
                          "is unknown. Do not call it free or sustained; measure the cost in game or with the rotation.")
        return out
    if offense.get("minion"):
        out["summary"] = ("No sustained figure: the damage is the minions'. They do not pay mana per hit, so what the "
                          "character spends does not limit it.")
        return out
    if metric == "total_dot_dps":
        out["summary"] = ("No sustained figure: this is damage over time. It keeps ticking between uses, so the cost per "
                          "use does not show how often it has to be reapplied.")
        return out
    speed = float(offense.get("speed", 0) or 0)
    uses = max(0.0, speed)
    totem = float(offense.get("totems_allowed", 0) or 0) > 0
    mana_spend = float(offense.get("mana_cost", 0) or 0) * uses + float(offense.get("mana_cost_while_channelling", offense.get("mana_cost_per_s", 0)) or 0)
    life_spend = float(offense.get("life_cost", 0) or 0) * uses + float(offense.get("life_cost_while_channelling", offense.get("life_cost_per_s", 0)) or 0)
    if totem:
        mana_spend = life_spend = 0.0
        notes.append("A totem pays when it is placed, not for each of its hits, so mana and life do not limit its damage.")
    elif (offense.get("trigger") or {}).get("estimated"):
        mana_spend = life_spend = 0.0  # PoB2 has no rate here and charges for casting it back to back, which nobody does
        notes.append("Triggered, not cast: PoB2's cost for casting it back to back is left out.")
    if defense.get("in_timed_form") and life_spend > 0:
        life_spend = 0.0
        notes.append("The Life this skill costs shortens the form, which ends at 1 Life and comes back with full Life. That is counted there and not here.")
    mana_leech = float(defense.get("mana_leech_rate", 0) or 0)
    mana_in = float(defense.get("mana_regen", 0) or 0) + mana_leech
    life_leech = float(defense.get("life_leech_rate", 0) or 0)
    life_in = float(defense.get("net_life_regen", defense.get("life_regen")) or 0) + life_leech
    mana_up = _uptime(mana_spend, mana_in - mana_leech, mana_leech)
    # Many characters get no Life back at all: then the pool and the Life flask pay, half of them over a minute.
    life_held = float(defense.get("life_to_spend_per_s", 0) or 0)
    life_up = _uptime(life_spend, life_in - life_leech + life_held, life_leech)
    trigger = offense.get("trigger") or {}
    if (paid := trigger.get("kept_up_share")) is not None and float(paid) < min(mana_up, life_up):
        mana_up = float(paid)
        notes.append(f"The player pays for {trigger.get('source_skill') or 'the skill that sets the trigger off'}, so both stop when that runs out of mana.")
    uptime = min(mana_up, life_up)
    out.update(
        sustained_dps=round(dps * uptime, 1), uptime=round(uptime, 3), mana_uptime=round(mana_up, 3), life_uptime=round(life_up, 3),
        mana_spent_per_s=round(mana_spend, 1), mana_back_per_s=round(mana_in, 1),
        life_spent_per_s=round(life_spend, 1), life_back_per_s=round(life_in, 1),
    )
    notes.append("Uses the skill back to back at PoB2's speed while resources last. Excludes flasks, on-kill recovery, "
                 "starting pools and time spent dodging or casting other skills.")
    if mana_spend > 0 and mana_leech > 0:
        dry = _uptime(mana_spend, mana_in - mana_leech)
        notes.append(f"Counts {mana_leech:,.0f} mana/s of leech, which only comes back while hits land"
                     + (f"; without it the skill is up {dry:.0%} of the time." if dry < mana_up - 0.05 else "."))
    if life_spend > 0 and life_held > 0:
        notes.append(f"Life is the exception: half of the pool and of a full Life flask pays too, {life_held:,.0f} a second over a 60 second fight.")
    if life_spend > 0 and life_leech > 0:
        notes.append(f"Counts {life_leech:,.0f} life/s of leech, which stops when nothing is hit.")
    if metric in ("combined_dps", "hit_plus_dot_dps") and float(offense.get("total_dot_dps", 0) or 0) > 0:
        notes.append("Damage over time is scaled with the hits that apply it; ailments that outlast a pause make this a floor.")
    if offense.get("cooldown") or offense.get("trap_cooldown") or offense.get("usage_limits"):
        notes.append("Cooldowns and stored uses are only as modeled in PoB2's speed.")
    if level < _SUSTAIN_GRADED_FROM_LEVEL:
        notes.append(f"Below level {_SUSTAIN_GRADED_FROM_LEVEL} packs die in a few uses, so the grade uses the full figure.")
    limit = "mana" if mana_up <= life_up else "life"
    if uptime <= 0:
        out["summary"] = (f"Once the starting pool runs out, {limit} cannot sustain repeated uses without an extra refill. "
                          "The opening burst still deals damage.")
    elif uptime >= 1:
        out["summary"] = f"Mana and life keep the skill up the whole fight, so sustained damage equals the {dps:,.0f} shown."
    else:
        out["summary"] = (f"Over a long fight the skill is up about {uptime:.0%} of the time, limited by {limit}, so it "
                          f"deals about {dps * uptime:,.0f} of the {dps:,.0f} shown.")
    return out


def resolve_stage_type(stage_type: str, character_level: float | None = None) -> str:
    """Return the canonical scoring stage for a stage name or common alias; raise ValueError for anything else."""
    norm = re.sub(r"[\s\-]+", "_", stage_type.strip().lower()) if isinstance(stage_type, str) else ""
    if norm in STAGE_TARGETS:
        return norm
    if norm in _STAGE_ALIASES:
        return _STAGE_ALIASES[norm]
    act = _ACT_RE.fullmatch(norm)
    if act:
        return "campaign_early" if int(act.group(1)) <= 2 else "campaign_late"
    accepted = f"Accepted stages: {', '.join(STAGE_TYPES)}."
    if norm in _LEVEL_DEPENDENT_STAGES:
        max_level, lower, upper = _LEVEL_DEPENDENT_STAGES[norm]
        if not character_level:
            raise ValueError(
                f"stage_type '{stage_type}' needs a character level to choose between '{lower}' and '{upper}'. {accepted}"
            )
        return lower if float(character_level) <= max_level else upper
    close = difflib.get_close_matches(norm, [*STAGE_TYPES, *_STAGE_ALIASES], n=1, cutoff=0.6)
    hint = f" Did you mean '{_STAGE_ALIASES.get(close[0], close[0])}'?" if close else ""
    raise ValueError(f"Unknown stage_type {stage_type!r}.{hint} {accepted}")


def select_dps_metric(offense: dict[str, Any]) -> tuple[str, float]:
    """Pick the main skill's own DPS: Combined DPS, else hit DPS, else DoT DPS.

    Full DPS is never graded: it adds up every enabled skill, as if all of them were used at once.
    Guides saved before the worker corrected "average damage" skills hold one hit as Combined DPS. Their hit and
    DoT DPS add up to more than that, so the sum is graded.
    """
    rated = float(offense.get("total_dps", 0) or 0) + float(offense.get("total_dot_dps", 0) or 0)
    combined = float(offense.get("combined_dps", 0) or 0)
    if "shows_average_damage" not in offense and combined > 0 and rated > combined * 1.001:
        return "hit_plus_dot_dps", rated
    for metric in ("combined_dps", "total_dps", "total_dot_dps"):
        value = float(offense.get(metric, 0) or 0)
        if value > 0:
            return metric, value
    return "combined_dps", 0.0


_DPS_METRIC_LABELS = {"combined_dps": "Combined DPS", "total_dps": "Hit DPS", "total_dot_dps": "DoT DPS", "hit_plus_dot_dps": "Hit + DoT DPS"}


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


# How the stage is named in text that players read.
STAGE_NAMES = {
    "campaign_early": "the early campaign",
    "campaign_late": "the late campaign",
    "early_maps": "early maps",
    "endgame": "endgame maps",
    "pinnacle": "pinnacle bosses",
}
_SCORE_NAMES = {
    "clear_speed": "clearing packs", "bossing": "boss damage", "survivability": "surviving hits",
    "button_comfort": "number of buttons", "sustain": "mana and Spirit", "swap_smoothness": "requirements and gear",
}  # fmt: skip
_GATE_NAMES = {
    "DPS": "damage", "1-Shot Safety": "surviving big hits", "Resists": "elemental resistances", "Spirit": "Spirit",
    "Pool": "life or mana left after reservations", "Combat Loop": "mana for the rotation", "Attributes": "attribute requirements", "Mana Sustain": "mana to keep using the main skill",
    "Fragile": "surviving ordinary hits", "Life Sustain": "life to keep using the main skill",
}  # fmt: skip


def _join(parts: list[str]) -> str:
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


def _hit(value: Any) -> str:
    """PoB2 gives no number for damage the character is immune to."""
    return "immune" if value == math.inf else f"{value:,.0f}"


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


def _whose(split: dict[str, float]) -> str:
    """'Blade Vortex 17,603 and Dagger Stab 27,028': whose damage a number is, the main skill first, at most four names."""
    named = [(name, dps) for name, dps in split.items() if dps or len(split) == 1]
    if len(named) > 4:
        named = [*named[:3], (f"{len(named) - 3} others", sum(dps for _, dps in named[3:]))]
    return _join([f"{name} {dps:,.0f}" for name, dps in named])


def audit_build_feel(
    stats: dict[str, Any],
    stage_type: str = "endgame",
    active_buttons: int = 2,
    clear_tags: list[str] | None = None,
    ramp_time_s: float = 1.0,
    guide_dps: tuple[float, str] | None = None,
    combat_sim_result: dict[str, Any] | None = None,
    mandatory_uniques: int | None = None,
    conn: sqlite3.Connection | None = None,
    boss_stats: dict[str, Any] | None = None,
    ordinary_dps: float | None = None,
    cycle_profile: dict[str, Any] | None = None,
    ordinary_is_sustained: bool = False,
    resource_base_dps: float | None = None,
    reachable: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a 6-axis Maxroll-style Feel Good scorecard + playability PASS/WARN/FAIL gates.

    ``reachable`` is the result of ``reachable_damage.reachable_damage`` (or ``stats["reachable_damage"]``). It is graded
    instead of PoB2's number unless the caller brings a rotation or ordinary DPS of its own. What is graded is the whole
    loop (`reachable_boss_dps`), and ``dps["split"]`` and the note name every skill in it with its share. With confidence
    "none" the damage is unknown, also when PoB2 shows 0: ``overall_score`` and ``grade`` are then None.

    ``stage_type`` accepts ``STAGE_TYPES`` and the aliases in ``resolve_stage_type``; other names raise ValueError.
    ``dps`` in the result names the graded metric, so a guide can print the same number.
    """
    if combat_sim_result and not combat_sim_result.get("bottleneck_diagnosis"):
        raise ValueError(
            "combat_sim_result has no 'bottleneck_diagnosis'. Pass the whole simulate_combat_loop result."
        )
    st_key = resolve_stage_type(stage_type, (stats.get("character") or {}).get("level"))
    tgt = STAGE_TARGETS[st_key]

    char = stats.get("character", {})
    off = stats.get("offense", {})
    dfn = stats.get("defense", {})
    warnings = list(stats.get("warnings", []))

    inferred_tags = clear_tags if clear_tags is not None else _infer_clear_tags(stats, conn=conn)
    # Older saved stats name the main skill only in its skill group: the group's chosen active skill
    # (main_active_skill, counted among its active gems), else its first active gem.
    main_group = next((g for g in stats.get("skills") or [] if g.get("is_main")), None) or next(
        (g for g in stats.get("skills") or [] if int(g.get("index") or 0) == int(off.get("main_socket_group") or 0)), {}
    )
    group_actives = [str(g.get("name")) for g in main_group.get("gems") or [] if not g.get("support") and g.get("name")]
    chosen = int(main_group.get("main_active_skill") or 1)
    main_name = off.get("main_skill_name") or (
        group_actives[chosen - 1] if 1 <= chosen <= len(group_actives) else next(iter(group_actives), None)
    )
    gates: list[dict[str, str]] = []
    place = STAGE_NAMES.get(st_key, st_key)

    # 1. Main-skill DPS & Bossing (sustained boss stats when supplied)
    graded_off = boss_stats.get("offense", {}) if boss_stats is not None else off
    dps_metric, eff_dps = select_dps_metric(graded_off)
    pob_dps = eff_dps
    from poe2_mcp.condition_checks import CYCLE_SKILLS, recorded_cycle_rate
    cycle_skill = off.get("main_skill_name")
    conditional = cycle_skill in CYCLE_SKILLS
    observed = recorded_cycle_rate(cycle_skill, cycle_profile or {}) if conditional else None
    if conditional:
        # Do not use a back-to-back PoB snapshot as a fallback or as a resource ceiling.
        guide_dps, ordinary_dps = None, None
        eff_dps = observed or 0.0
    # The guide's own figure adds what PoB2 keeps apart (poison) and leaves out what the rotation cannot keep up.
    # Grade that one: two different numbers for one build only confuse the reader.
    if guide_dps:
        eff_dps = float(guide_dps[0])
    elif ordinary_dps is not None:
        eff_dps = ordinary_dps
    reachable = reachable or stats.get("reachable_damage")
    reach = (reachable or {}).get("reachable_boss_dps")
    if conditional or guide_dps or ordinary_dps is not None or boss_stats is not None:
        reach, reachable = None, None
    # A main skill that needs something this build does not bring (corpses, charges) deals nothing on a lone boss, or only its
    # plain part. That is graded, never what another skill deals without it.
    # When nothing says how often the skill is ready there is no damage grade, and without it no total either.
    needs = (reachable or {}).get("needs")
    unknown = not needs and (reachable or {}).get("confidence") == "none" and not (reachable or {}).get("error")
    why_unknown = f"nothing says how often {main_name or 'the main skill'} is ready" if pob_dps > 0 else f"PoB2 shows no damage for {main_name or 'the main skill'}"
    if unknown:
        reach = None
    if needs:
        reach = reach or 0.0
    if reach is not None:
        eff_dps = float(reach)
    full_dps = float(graded_off.get("full_dps", 0) or 0)
    boss_raw = _log_curve(eff_dps, tgt["dps_floor"], tgt["dps_good"], tgt["dps_great"])
    ramp_penalty = max(0.0, (float(ramp_time_s) - 1.5) * 0.8)
    boss_score = _clamp(boss_raw - ramp_penalty)

    metric_label = _DPS_METRIC_LABELS[dps_metric]
    dps_label = f"Sustained Boss {metric_label}" if boss_stats is not None else metric_label
    if guide_dps:
        dps_label = guide_dps[1]
    elif ordinary_dps is not None:
        dps_label = "Ordinary DPS"
    elif reach is not None:
        dps_label = "Reachable DPS"
    enemy = graded_off.get("enemy")
    against = {"None": " against normal monsters", "Boss": " against a map boss", "Pinnacle": " against a pinnacle boss", "Uber": " against an uber boss"}.get(str(enemy), "")
    dps_report: dict[str, Any] = {
        "metric": dps_metric,
        "label": dps_label,
        "value": round(eff_dps, 1),
        "skill": off.get("main_skill_name") or None,
        "scope": "boss_sustained" if boss_stats is not None else "current_config",
        "enemy": enemy,
        "input_basis": "sustained" if ordinary_is_sustained and ordinary_dps is not None else "rotation" if guide_dps else "reachable" if reach is not None else "raw",
        "full_dps": round(full_dps, 1),
    }
    whose = beside = ""
    if guide_dps:
        dps_report["note"] = f"The guide reports a rotation estimate. PoB2's {metric_label} is {pob_dps:,.0f}."
    elif reach is not None:
        low, high = reachable.get("range") or (reach, reach)
        if split := reachable.get("split"):
            dps_report["split"] = split
            whose = _whose(split)
        better = reachable.get("better_without")
        beside = f" {better['skill']} alone deals more: {better['dps']:,.0f}. That is not graded." if better else ""
        if better:
            dps_report["better_without"] = better
        dps_report["note"] = (
            f"What this build can keep up on a lone boss: {reachable.get('loop')} PoB2's {metric_label} is {pob_dps:,.0f}. "
            + (f"It could be far more or far less. One thing decides it: {reachable['range_decided_by']}." if reachable.get("range_decided_by")
               else f"Likely range {low:,.0f} to {high:,.0f} ({reachable.get('confidence')}).")
            + (f" Whose damage this is: {whose}." if whose else "") + beside
        )
    elif (reachable or {}).get("confidence") == "none":
        dps_report["note"] = f"Graded on PoB2's {metric_label}. The damage this build can keep up could not be worked out."
    elif graded_off.get("shows_average_damage") or dps_metric == "hit_plus_dot_dps":
        dps_report["note"] = (
            "PoB2 shows this skill as average damage per use. This per-second figure assumes back-to-back uses at its "
            "attack or cast speed, so charge-up, cooldown or setup time lowers it."
        )
    elif eff_dps <= 0:
        dps_report["note"] = "PoB2 reports no DPS for the main skill. Check the main skill and weapon, or treat it as not modeled."
    elif full_dps > eff_dps * 1.05:
        dps_report["note"] = "Full DPS adds up several skills, so it is shown for reference and not graded."
    char_level_now = float(char.get("level", 90) or 90)
    # An already limited rate is an absolute claim. Check it against the measured
    # ceiling instead of multiplying the claimed rate by uptime a second time.
    limited = ordinary_is_sustained and ordinary_dps is not None
    # A loop that waits for something also spends less mana, so its limit is the full-rate one unless extra parts raise it.
    resource_dps = pob_dps if guide_dps else max(pob_dps, eff_dps) if reach is not None else eff_dps
    if limited:
        resource_dps = pob_dps if resource_base_dps is None else resource_base_dps
        dps_label = dps_report["label"] = "Sustained ordinary DPS"
    sustained = sustained_dps_estimate({**off, **graded_off}, dfn, resource_dps, dps_metric, char_level_now, skill=main_name)
    unpaid = unmeasured_mana_skill({**off, **graded_off}, main_name)
    if guide_dps:
        # Compare absolute rates instead of applying an uptime penalty to the author's figure twice.
        sustained["assumptions"].insert(0, "The grade uses the lower of the rotation estimate and the resource limit from PoB2.")
    if conditional:
        sustained = {"sustained_dps": None, "summary": "", "assumptions": []}
    sustained_value = sustained["sustained_dps"]
    dps_report["raw_dps"] = round(pob_dps, 1)
    dps_report["sustained_dps"] = sustained_value
    dps_report["sustained_summary"] = sustained["summary"]
    dps_report["sustained_assumptions"] = sustained["assumptions"]
    dps_report["sustained"] = {k: v for k, v in sustained.items() if k not in ("sustained_dps", "summary", "assumptions")}
    graded_dps = eff_dps
    if (
        sustained_value is not None and char_level_now >= _SUSTAIN_GRADED_FROM_LEVEL
        and sustained_value < eff_dps * (1.0 if guide_dps or limited or reach is not None else 0.95)
    ):
        graded_dps = sustained_value
        boss_score = _clamp(_log_curve(graded_dps, tgt["dps_floor"], tgt["dps_good"], tgt["dps_great"]) - ramp_penalty)
    dps_report["graded_value"] = round(graded_dps, 1)
    dps_report["graded_on"] = "sustained" if graded_dps != eff_dps else ("guide" if guide_dps else "ordinary" if ordinary_dps is not None else "reachable" if reach is not None else "raw")
    shown = f"{dps_label} ({eff_dps:,.0f}" + (f" from {whose}" if whose else "") + (f", about {graded_dps:,.0f} sustained over a long fight)" if graded_dps != eff_dps else ")")
    if conditional:
        note = ("Recorded damage divided by the observed time window. Repeatability is unverified." if observed else
                f"{cycle_skill} needs a timed rotation. The PoB snapshot cannot establish sustained damage.")
        dps_report.update(value=observed, label="Recorded cycle DPS" if observed else "Unverified cycle DPS", graded_value=observed,
                          graded_on="recorded_cycle" if observed else "unverified", full_dps=None, note=note)
        shown = f"Recorded cycle DPS ({observed:,.0f})" if observed else note
    if needs:
        missing = f"{main_name or 'The main skill'} needs {needs}, and this build shows no way to get that on a lone boss."
        plain = bool(reachable.get("main_skill_dps"))
        left = "What it deals without that" if plain else "What the other minions deal" if eff_dps > 0 else "Its damage there"
        dps_report.update(needs=needs, note=f"{missing} {left} is graded: {eff_dps:,.0f}{f' ({whose})' if eff_dps > 0 else ''}.{beside} PoB2's {metric_label} is {pob_dps:,.0f}" + ("." if plain else ", as if it were always ready."))
        shown = f"{missing} {left} ({eff_dps:,.0f})"
    if unknown:
        why = str(reachable.get("loop") or "")
        note = f"Damage is not graded: {why_unknown}" + (" on a lone boss." if pob_dps > 0 else ".")
        dps_report.update(value=None, graded_value=None, graded_on="ungraded", sustained_dps=None,
                          note=note + (f" PoB2's {metric_label} is {pob_dps:,.0f}, as if it were always ready." if pob_dps > 0 else "" if why.startswith("PoB2 shows no") else f" {why}"))
        boss_score = None
    if conditional and observed is None:
        gates.append({"status": "FAIL", "category": "DPS", "message": note})
    elif unknown:
        gates.append({"status": "WARN", "category": "DPS", "message": note})
    elif graded_dps < tgt["dps_floor"]:
        gates.append({"status": "FAIL", "category": "DPS", "message": f"{shown} is low for {place}, where {tgt['dps_floor']:,.0f} is a safe minimum."})
    elif needs and graded_dps >= tgt["dps_good"]:
        gates.append({"status": "WARN", "category": "DPS", "message": f"{shown} is comfortable for {place}, but the main skill " + ("only deals its plain part." if plain else "adds nothing to it.")})
    elif graded_dps < tgt["dps_good"]:
        gates.append({"status": "WARN", "category": "DPS", "message": f"{shown} is enough for {place}, but fights are slow below {tgt['dps_good']:,.0f}."})
    else:
        gates.append({"status": "PASS", "category": "DPS", "message": f"{shown} is comfortable for {place} ({tgt['dps_good']:,.0f} or more)."})

    # 2. Clear Speed
    ms = float(dfn.get("movement_speed_mod", 1.0) or 1.0)
    spd = float(off.get("speed", 0.0) or 0.0)
    aoe_r = float(off.get("aoe_radius_m", 0.0) or 0.0)
    ms_pts = 4.0 * max(0.0, min(1.2, (ms - 0.85) / max(0.1, tgt["ms_good"] - 0.85)))
    spd_pts = 2.6 * max(0.0, min(1.15, spd / 2.2))
    cov_pts = min(3.2, len(inferred_tags) * 0.85 + (0.6 if aoe_r >= 2.0 else 0.0))
    clear_score = _clamp(ms_pts + spd_pts + cov_pts)

    # 3. Survivability
    def max_hit(kind: str) -> float:
        # PoB2 has an infinite maximum hit for damage the character is immune to, which arrives as None.
        value = dfn.get(f"{kind}_max_hit", 0)
        return math.inf if value is None else float(value)

    phys_mh = max_hit("phys")
    ele_mh = min(max_hit("fire"), max_hit("cold"), max_hit("lightning"))
    chaos_mh = math.inf if dfn.get("chaos_inoculation") else max_hit("chaos")
    worst_mh = min(phys_mh, ele_mh) if (phys_mh > 0 and ele_mh > 0) else max(phys_mh, ele_mh)
    mh_score = _log_curve(worst_mh, tgt["max_hit_floor"], tgt["max_hit_good"], tgt["max_hit_great"])

    ignored_res = {str(r).lower() for r in dfn.get("resists_ignored") or []}
    min_ele_res = min(
        (float(dfn.get(f"{e}_res", -50) or 0) for e in ("fire", "cold", "lightning") if e not in ignored_res),
        default=tgt["ele_res_floor"],
    )
    chaos_res = 100.0 if dfn.get("chaos_inoculation") else float(dfn.get("chaos_res", 0) or 0)
    res_pen = 0.0
    if min_ele_res < tgt["ele_res_floor"]:
        deficit = tgt["ele_res_floor"] - min_ele_res
        res_pen += min(3.5, deficit / 15.0)
        gates.append({"status": "FAIL" if deficit >= 20 else "WARN", "category": "Resists", "message": f"Lowest elemental resistance is {min_ele_res:.0f}%. Aim for {tgt['ele_res_floor']:.0f}%."})
    else:
        gates.append({"status": "PASS", "category": "Resists", "message": f"Elemental resistances are high enough for {place} ({min_ele_res:.0f}%)."})

    if chaos_res < tgt["chaos_res_floor"]:
        res_pen += min(1.5, (tgt["chaos_res_floor"] - chaos_res) / 25.0)
        gates.append({"status": "WARN", "category": "Chaos Res", "message": f"Chaos resistance is {chaos_res:.0f}%. Aim for {tgt['chaos_res_floor']:.0f}% or more."})

    rec_total = (
        float(dfn.get("net_life_regen", 0) or 0)
        + float(dfn.get("net_es_regen", 0) or 0)
        + float(dfn.get("life_leech_rate", 0) or 0)
    )
    # Life spent on skills is recovery that does not heal the character.
    life_spend_ps = float(off.get("life_cost", 0) or 0) * max(0, spd) + float(off.get("life_cost_while_channelling", off.get("life_cost_per_s", 0)) or 0)
    life_rec = float(dfn.get("life_regen" if dfn.get("in_timed_form") else "net_life_regen", dfn.get("life_regen")) or 0) + float(dfn.get("life_leech_rate", 0) or 0)
    if not conditional:
        rec_total -= life_spend_ps
    rec_bonus = 0.7 if rec_total >= 100 else (0.3 if rec_total > 0 else -0.5)
    surv_score = _clamp(mh_score - res_pen + rec_bonus)

    if chaos_mh == math.inf:
        hits = f"Survives a hit of {_hit(phys_mh)} physical or {_hit(ele_mh)} elemental damage, and is immune to chaos damage"
    else:
        hits = f"Survives a hit of {_hit(phys_mh)} physical, {_hit(ele_mh)} elemental or {_hit(chaos_mh)} chaos damage"
    def below(line: float) -> str:
        # Name only the kinds of hit that fall short, so a player does not chase the ones that are fine.
        kinds = [k for k, v in (("physical", phys_mh), ("elemental", ele_mh), ("chaos", chaos_mh)) if v < line]
        return " and ".join(kinds) if len(kinds) < 3 else "all three"

    if worst_mh < tgt["max_hit_floor"]:
        one_shot = {"status": "FAIL", "category": "1-Shot Safety", "message": f"{hits}. The {below(tgt['max_hit_floor'])} hit is too low for {place}, where {tgt['max_hit_floor']:,.0f} is the minimum.",
                    "fix": f"Raise the {below(tgt['max_hit_floor'])} hit limit to {tgt['max_hit_floor']:,.0f} with life, Energy Shield, armour or resistances."}
    elif worst_mh < tgt["max_hit_good"]:
        one_shot = {"status": "WARN", "category": "1-Shot Safety", "message": f"{hits}. Playable, but {tgt['max_hit_good']:,.0f} against {below(tgt['max_hit_good'])} would be comfortable."}
    else:
        one_shot = {"status": "PASS", "category": "1-Shot Safety", "message": f"{hits}. Comfortable for {place}."}
    gates.append(one_shot)

    # PoB2's hit limits assume full life, Energy Shield and mana (the "full shield"). After a hit breaks the Energy
    # Shield the next limit is lower, so a fragile number is worse than it reads.
    es = float(dfn.get("energy_shield", 0) or 0)
    full_shield = (" PoB2's limits assume full Energy Shield. A follow-up hit can land before it recovers."
                   if es >= 0.2 * max(1.0, float(dfn.get("life", 0) or 0)) else "")
    if full_shield:
        one_shot["message"] += full_shield
        life_left = float(dfn.get("life_unreserved", dfn.get("life")) or 0)
        if 0 < life_left < es * 0.25:
            gates.append({"status": "WARN", "category": "Shield Recovery",
                          "message": f"Only {life_left:,.0f} unreserved life remains under {es:,.0f} Energy Shield. A second hit before recovery can be lethal.",
                          "fix": "Check shield recovery between hits and disengage when the shield breaks."})
    fragile: list[str] = []
    if st_key in _FRAGILE_STAGES:
        phys_line, chaos_line = tgt["max_hit_floor"] * _FRAGILE_PHYS_SHARE, tgt["max_hit_floor"] * _FRAGILE_CHAOS_SHARE
        if 0 < phys_mh < phys_line:
            fragile.append(f"a {_hit(phys_mh)} physical hit (under {phys_line:,.0f})")
        if 0 < chaos_mh < chaos_line:
            fragile.append(f"a {_hit(chaos_mh)} chaos hit (under {chaos_line:,.0f})")
        elif 0 < chaos_mh < tgt["max_hit_floor"]:
            surv_score = _clamp(surv_score - 0.8)
            gates.append({"status": "WARN", "category": "Chaos Hits", "message": f"Survives a chaos hit of {_hit(chaos_mh)}, below the {tgt['max_hit_floor']:,.0f} minimum for {place}.{full_shield}",
                          "fix": "Raise chaos resistance, life or Energy Shield."})
    if fragile:
        surv_score = _clamp(min(surv_score, 3.5))
        fixes = []
        if any("physical" in f for f in fragile):
            fixes.append("armour, life or Energy Shield for physical hits")
        if any("chaos" in f for f in fragile):
            fixes.append("chaos resistance, life or Energy Shield for chaos hits")
        gates.append({"status": "FAIL", "category": "Fragile", "message": f"Dies to {_join(fragile)} in {place}, where ordinary rares hit that hard.{full_shield}",
                      "fix": f"Before more damage, raise {_join(fixes)}."})
    # The 1-Shot Safety message already carries the full-shield caveat (added once above), so it is not repeated there.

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
        gates.append({"status": "WARN", "category": "Comfort", "message": f"{btns} buttons to press in a fight, which is a lot to keep track of."})

    # 5. Resource & Spirit Sustain
    spirit_unres = float(dfn.get("spirit_unreserved", 0) or 0)
    mana_unres = float(dfn.get("mana_unreserved", 0) or 0)
    life_unres = float(dfn.get("life_unreserved", 0) or 0)
    mana_cost = float(off.get("mana_cost", 0) or 0)
    mana_rec = float(dfn.get("mana_regen", 0) or 0) + float(dfn.get("mana_leech_rate", 0) or 0)
    mana_spend_ps = mana_cost * max(0, spd) + float(off.get("mana_cost_while_channelling", off.get("mana_cost_per_s", 0)) or 0)

    sustain_score = 8.8
    spirit_tot = float(dfn.get("spirit", 0) or 0)
    char_level = float(char.get("level", 90) or 90)
    # Gear and ascendancies can add Spirit early; only quest rewards can come from a later act.
    quest_raw = dfn.get("spirit_from_quests")
    quest_spirit = spirit_tot if quest_raw is None else float(quest_raw)
    if spirit_unres < 0:
        sustain_score -= 4.5
        gates.append({"status": "FAIL", "category": "Spirit", "message": f"Short of {-spirit_unres:.0f} Spirit, so not all of the always-on skills can be active together."})
    elif st_key in ("campaign_early", "campaign_late") and char_level < 60 and quest_spirit >= 100:
        sustain_score -= 1.2
        gates.append({"status": "WARN", "category": "Campaign Spirit", "message": f"Character Lv {char_level:.0f} has {quest_spirit:.0f} Spirit from quests (future quest Spirit defaults likely enabled; Acts 1-2 have 30 Spirit, Acts 3-4 have 60)."})
    else:
        gates.append({"status": "PASS", "category": "Spirit", "message": f"Enough Spirit for every always-on skill ({spirit_unres:.0f} of {spirit_tot:.0f} left)."})

    if mana_unres < 0 or life_unres <= 0:
        sustain_score -= 4.0
        gates.append({"status": "FAIL", "category": "Pool", "message": "Unreserved Mana or Life is invalid."})
    elif conditional:
        gates.append({"status": "WARN", "category": "Cycle Sustain",
                      "message": "Check mana and life costs over the actual rotation. Repeating one skill cannot establish uptime."})
    elif mana_spend_ps > 0 and mana_rec < mana_spend_ps:
        # How long the main skill can be held down from a full pool. Under ~8 s the build stops mid-pack.
        empty_s = mana_unres / max(1e-6, mana_spend_ps - mana_rec)
        # In the early campaign packs die in a few uses and a mana flask covers the rest, as in upgrades.runs_dry.
        starved = mana_rec < mana_spend_ps * 0.4 and empty_s < (8 if char_level >= 45 else 4)
        # A weak sustain score keeps the grade at B or below; it is not a FAIL, which would cap the grade again.
        # Unless a long fight leaves well under half the damage: then the damage number itself is not what the player gets.
        share = _uptime(mana_spend_ps, float(dfn.get("mana_regen") or 0), float(dfn.get("mana_leech_rate") or 0))
        crippled = (starved and share < _LEAST_MANA_SHARE) or (char_level >= 45 and share == 0 and sustained_value == 0 and eff_dps > 0)
        sustain_score -= 4.5 if starved else 2.0 if share < 0.75 else 0.5
        near_balance = empty_s >= 60 and share >= 0.95
        gates.append({
            "status": "FAIL" if crippled else "WARN", "category": "Mana Sustain",
            "message": (f"Nearly balanced. Continuous use drains {mana_spend_ps - mana_rec:.2g} mana per second "
                        f"after recovery. A full pool lasts about {empty_s:.0f} seconds. " if near_balance else
                        f"Holding the main skill down spends {mana_spend_ps:.2f} mana per second and {mana_rec:.2f} comes back, "
                        f"so the mana runs out after about {empty_s:.0f} seconds. ")
            + (f"In a long fight it can only be used {share:.0%} of the time, so the damage is about {share:.0%} of the number shown. " if crippled else "")
            + ("Add mana regeneration or leech, a mana flask or a cheaper skill." if starved else "Pause, or use a mana flask."),
        })

    if not conditional and life_spend_ps > life_rec:
        # A slow drain that would take a minute of non-stop use to empty the pool is topped up by a life flask between packs.
        life_empty_s = life_unres / max(1e-6, life_spend_ps - life_rec)
        slow_drain = life_empty_s >= 60
        sustain_score -= 0.5 if slow_drain else 2.0
        no_refill = char_level >= 45 and sustained["life_uptime"] == 0 and sustained_value == 0 and eff_dps > 0
        gates.append({"status": "FAIL" if no_refill else "WARN", "category": "Life Sustain", "message": f"Skills cost {life_spend_ps:,.0f} Life/s, but regen and leech return {life_rec:,.0f}/s"
                      + (f", so non-stop use would empty the pool in about {life_empty_s:.0f} seconds. Plan pauses or flask charges." if slow_drain else ". Say what refills the rest.")})
    elif not conditional and life_spend_ps > 0:
        gates.append({"status": "PASS", "category": "Life Sustain", "message": f"Regen and leech ({life_rec:,.0f}/s) cover the {life_spend_ps:,.0f} Life/s that skills cost, leaving {life_rec - life_spend_ps:,.0f}/s to heal. Leech stops when nothing is hit."})

    if combat_sim_result:
        diag = str(combat_sim_result.get("bottleneck_diagnosis", ""))
        if diag == "Sustainable loop" and unpaid and not conditional:
            # The simulation spends whatever cost it was given; PoB2 has no measured cost for this skill to give it.
            spent = float((combat_sim_result.get("resources") or {}).get("mana_spent_per_sec") or 0)
            gates.append({"status": "WARN", "category": "Combat Loop", "message": (
                "Combat simulation found the loop sustainable, but it spent "
                + (f"{spent:,.0f} mana per second, a cost PoB2 did not measure for {unpaid}" if spent > 0 else
                   f"no mana on {unpaid}, whose cost PoB2 does not measure")
                + ". It confirms the mana only if that cost is the real one."),
                "fix": f"Run the simulation again with the mana cost of {unpaid} measured in game."})
        elif diag == "Sustainable loop":
            sustain_score = max(sustain_score, 9.2)
            gates.append({"status": "PASS", "category": "Combat Loop", "message": "Combat simulation confirmed sustainable trigger & resource loop."})
        elif diag in ("Mana starved", "Charge limited"):
            sustain_score = min(sustain_score, 4.5)
            gates.append({"status": "FAIL", "category": "Combat Loop", "message": f"Combat simulation flagged '{diag}'."})
        elif diag:
            sustain_score = min(sustain_score, 6.8)
            gates.append({"status": "WARN", "category": "Combat Loop", "message": f"Combat simulation flagged '{diag}'."})
    if unpaid and not conditional:
        # The 0 mana is not a measurement, so neither "free" nor a mana verdict can stand, and the score gets no credit for it.
        sustain_score = min(sustain_score, 6.8)
        gates.append({"status": "WARN", "category": "Mana Sustain",
                      "message": f"{_mana_unmeasured_text(unpaid)}, so whether mana keeps up is unknown.",
                      "fix": f"Measure what one {unpaid} costs in game or over the rotation before calling its mana sustainable."})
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

    uniques = mandatory_uniques or 0
    if st_key in ("campaign_early", "campaign_late") and uniques > 0:
        swap_score -= min(3.5, uniques * 1.8)
        gates.append({"status": "WARN", "category": "SSF/Campaign", "message": f"Relies on {uniques} mandatory unique(s) during campaign."})
    elif uniques >= 4:
        swap_score -= 1.2
    swap_score = _clamp(swap_score)

    overall = (
        0.22 * clear_score
        + 0.20 * (boss_score or 0.0)
        + 0.24 * surv_score
        + 0.12 * comfort_score
        + 0.12 * sustain_score
        + 0.10 * swap_score
    )
    overall = round(overall, 1)
    fail_cnt = sum(1 for g in gates if g["status"] == "FAIL")
    by_name = {
        "clear_speed": clear_score, "bossing": boss_score, "survivability": surv_score,
        "button_comfort": comfort_score, "sustain": sustain_score, "swap_smoothness": swap_score,
    }  # fmt: skip
    weak = [_SCORE_NAMES[k] for k, v in sorted(((k, v) for k, v in by_name.items() if v is not None), key=lambda kv: kv[1]) if v < 5.0]
    # One good average must not hide a weak spot, so a build with one is not graded above B. Nor may a main skill that is never ready.
    graded = min(overall, 7.3) if weak or needs else overall
    if any(g["status"] == "FAIL" and g["category"] in ("Mana Sustain", "Life Sustain", "Fragile") for g in gates):
        # Mana: the damage it is graded on is not what a long fight gets. Fragile: ordinary hits kill it. C at best.
        graded = min(graded, 6.1)
    if reach is not None and graded_dps <= 0:
        graded = min(graded, 6.1)  # a main skill that deals nothing to a boss: C at best, however good the rest is
    # Unknown damage: the other five axes say nothing about the whole, so there is no total and no letter.
    total, grade = (None, None) if unknown else (overall, _grade_from_score(graded, fail_cnt))

    if fail_cnt:
        broken = list(dict.fromkeys(_GATE_NAMES.get(g["category"], g["category"]) for g in gates if g["status"] == "FAIL"))
        if "surviving ordinary hits" in broken and "surviving big hits" in broken:
            broken.remove("surviving big hits")
        if conditional and observed is None:
            broken = [label for label in broken if label != _GATE_NAMES.get("DPS", "DPS")]
            verdict = f"Provisional for {place}. Cycle damage is unverified."
            if broken:
                verdict += f" Other concerns include {_join(broken)}."
        else:
            verdict = f"Risky for {place}. Below the safe minimum: {_join(broken)}." + (" Its damage is not graded." if unknown else "")
    elif unknown:
        verdict = f"No total for {place}: {why_unknown}, so its damage is not graded."
        if weak:
            verdict += f" It also has a weak spot: {_join(weak)}."
    elif needs:
        verdict = f"Not finished for {place}: {main_name or 'the main skill'} needs {needs}."
        if weak:
            verdict += f" Weak spot: {_join(weak)}."
    elif weak:
        verdict = f"Works for {place}, but has a weak spot: {_join(weak)}."
    elif overall >= 8.2:
        verdict = f"Strong in {place}, with no weak spot in these checks."
    else:
        verdict = f"Works for {place}. The checks below show what to improve."

    # What to fix, worst first: failed checks before warnings, survival before damage.
    _order = {"Fragile": 0, "1-Shot Safety": 1, "Chaos Hits": 2, "Resists": 3, "Mana Sustain": 4, "Life Sustain": 5}
    remediation = [
        g.get("fix") or g["message"]
        for g in sorted((g for g in gates if g["status"] in ("FAIL", "WARN")), key=lambda g: (g["status"] != "FAIL", _order.get(g["category"], 9)))
    ]

    return {
        "stage_type": st_key,
        "stage_type_input": stage_type,
        "overall_score": total,
        "grade": grade,
        "verdict": verdict,
        "dps": dps_report,
        "clear_tags": inferred_tags,
        "scores": {
            "clear_speed": {"score": clear_score, "note": f"Movement speed {(ms*100):.0f}%, {spd:.2f} uses per second, {', '.join(inferred_tags) or 'single target'}"},
            "bossing": {"score": boss_score, "note": (note if unknown else dps_report["note"] if needs else shown if conditional else f"{eff_dps:,.0f} {dps_label}{against}" + (f", reached after {ramp_time_s:.1f}s" if ramp_time_s > 1.5 else "") + (f"; graded on about {graded_dps:,.0f} sustained over a long fight" if graded_dps != eff_dps else ""))},
            "survivability": {"score": surv_score, "note": f"{hits}. Lowest elemental resistance {min_ele_res:.0f}%, chaos {_hit(math.inf) if dfn.get('chaos_inoculation') else f'{chaos_res:.0f}%'}"},
            "button_comfort": {"score": comfort_score, "note": f"{btns} button{'s' * (btns != 1)} to press, {spd:.2f} uses per second"},
            "sustain": {"score": sustain_score, "note": f"{spirit_unres:.0f} Spirit left. Cycle sustain unverified." if conditional else
                        f"{spirit_unres:.0f} Spirit left. Mana: {mana_rec:.0f} back per second; the cost of {unpaid} is not measured by PoB2, so its mana use is unknown" if unpaid else
                        f"{spirit_unres:.0f} Spirit left. Mana: {mana_rec:.0f} back per second, {mana_spend_ps:.0f} spent while holding the skill down",
                        **({"mana_cost_measured": False} if unpaid and not conditional else {})},
            "swap_smoothness": {"score": swap_score, "note": ("Attribute requirements met" if not attr_warns else f"{len(attr_warns)} attribute requirement{'s' * (len(attr_warns) != 1)} not met") + ("" if mandatory_uniques is None else f", {uniques} required unique{'s' * (uniques != 1)}")},
        },
        "gates": gates,
        "remediation": remediation,
    }
