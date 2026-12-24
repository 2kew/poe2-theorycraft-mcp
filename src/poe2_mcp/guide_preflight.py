"""Guide preflight: parse a guide spec, run every validator, and report actionable findings.

A finding is ``{"severity": "error"|"warning", "code", "path", "message"}`` and may also carry ``example``
(a valid value for that field) and ``repair`` (what to do next). Nothing in this module writes files or
touches live PoB2 builds.
"""

from __future__ import annotations

import copy
import difflib
import importlib
import math
import re
import typing
from typing import Any, Callable
from urllib.parse import urlsplit

from pydantic import BaseModel, ValidationError

from poe2_mcp import db, draft_preferences, item_classes, keywords, privacy, profiles
from poe2_mcp.feel_audit import STAGE_TARGETS, STAGE_TYPES, resolve_stage_type
from poe2_mcp.guide_schema import BuildGuideSpec
from poe2_mcp.pob_codec import check_build_xml, decode_pob_code, strip_identifiers

Finding = dict[str, Any]

DAMAGE_PROFILE_KEYS = ("ordinary", "buffed", "rotation")
DAMAGE_PROFILE_FIELDS = ("dps", "skill", "variant", "enemy", "assumptions", "method")
# Damage of one whole combo, a number or [low, high], for a burst that has no honest DPS.
DAMAGE_PROFILE_OPTIONAL = ("total_damage", "recorded_seconds", "starting_impales", "incoming_hits", "measurement_source", "damage_basis")
UPKEEP_FIELDS = ("mechanic", "source", "action", "when")
GAP_FIELDS = ("mechanic", "effect", "handled", "counted_in")
GAP_FIGURES = ("ordinary", "buffed", "rotation", "none")
# Required when counted_in names a figure: how much of it comes from the mechanic, a number or [low, high].
# The low end may be 0 when the mechanic can add nothing (see gap_range).
GAP_AMOUNT = "adds"
PLACEHOLDER = "<replace:"


# ---------------------------------------------------------------------------
# Template & schema
# ---------------------------------------------------------------------------


def _profile(which: str, dps: Any, method: str) -> dict[str, Any]:
    return {
        "dps": dps,
        "skill": f"{PLACEHOLDER} skill this number belongs to>",
        "variant": f"{PLACEHOLDER} e.g. uninfused, stat set, skill part>",
        "enemy": f"{PLACEHOLDER} PoB enemy setting, e.g. Pinnacle boss>",
        "assumptions": [f"{PLACEHOLDER} every condition switched on for the {which} number>"],
        "method": method,
    }


def guide_template(kind: str = "leveling") -> dict[str, Any]:
    """Return a minimal schema-valid guide. `<replace: ...>` markers must be filled in before publishing."""
    if kind not in ("leveling", "endgame"):
        raise ValueError(f"Unknown template kind '{kind}'. Use 'leveling' or 'endgame'.")
    leveling = kind == "leveling"
    stage: dict[str, Any] = {
        "stage_id": "act1" if leveling else "endgame",
        "label": "Act 1" if leveling else "Endgame",
        "level_range": "Lv 1-15" if leveling else "Lv 90-95",
        "stage_type": "campaign_early" if leveling else "endgame",
        "summary": f"{PLACEHOLDER} one sentence on this stage>",
        "build_id": f"{PLACEHOLDER} live build_id from create_build / clone_build>",
        "simulation_only": False,
        "skills": [
            {
                "label": "Main attack",
                "gems": [f"{PLACEHOLDER} active skill>", f"{PLACEHOLDER} first support>"],
                "role": "Main",
                "weapon_set": "Both",
                "spirit_cost": 0,
                "notes": "",
            }
        ],
        "damage_profiles": {
            key: _profile(key, None, f"{PLACEHOLDER} e.g. PoB2 combined_dps, or 'not modeled in PoB2' with dps null>")
            for key in (DAMAGE_PROFILE_KEYS[:1] if leveling else DAMAGE_PROFILE_KEYS)
        },
        "mechanic_upkeep": [
            {
                "mechanic": f"{PLACEHOLDER} condition the damage depends on>",
                "source": f"{PLACEHOLDER} gem, passive or item that provides it>",
                "action": f"{PLACEHOLDER} what the player does to keep it up>",
                "when": f"{PLACEHOLDER} how often, or before what>",
            }
        ],
        "damage_gaps": []
        if leveling
        else [
            {
                "mechanic": f"{PLACEHOLDER} a `mechanic` from get_build_stats damage_not_counted>",
                "effect": f"{PLACEHOLDER} what it does, from explain_keywords, not from memory>",
                "handled": f"{PLACEHOLDER} how you estimated it, or what the player gains or should do>",
                "counted_in": "none",
            }
        ],
        "gear_priorities": [
            {
                "slot": "Weapon 1",
                "target_base": f"{PLACEHOLDER} base from search_bases_and_runes>",
                "priority_stats": [f"{PLACEHOLDER} obtainable stat>"],
            }
        ],
        "easy_upgrades": [],
    }
    if leveling:
        stage["leveling_steps"] = [
            {
                "id": "lv1",
                "level": "Lv 1-5",
                "zone_or_quest": "",
                "headline": f"{PLACEHOLDER} what changes in this step>",
                "uncut_picks": [],
                "socket_changes": [],
                "gem_levels": {f"{PLACEHOLDER} active gem>": 1},
                "gear_bases": [f"{PLACEHOLDER} base equipped at the start of this step>"],
                "passive_tip": "",
                "gear_or_vendor_tip": "",
                "combat_tip": "",
            }
        ]
    return {
        "slug": "my-build-guide",
        "covers_only": "",
        "title": f"{PLACEHOLDER} descriptive guide title>",
        "core_mechanic": f"{PLACEHOLDER} 1-2 sentences on the pack-clear and boss loop>",
        "base_class": f"{PLACEHOLDER} class from get_class_overview>",
        "requested_weapon": "",
        "ascendancy": f"{PLACEHOLDER} ascendancy from get_class_overview>",
        "overview": "",
        "how_to_play": {
            "mapping": [{"skill": f"{PLACEHOLDER} skill>", "weapon_set": "Both", "detail": f"{PLACEHOLDER} action>"}],
            "bossing": [{"skill": f"{PLACEHOLDER} skill>", "weapon_set": "Both", "detail": f"{PLACEHOLDER} action>"}],
            "tips": [],
        },
        "stages": [stage],
    }


# Filled-in values used only as `example` in error messages.
_EXAMPLE_GUIDE: dict[str, Any] = {
    "slug": "frost-comet-sorceress",
    "title": "Frost Comet Sorceress",
    "subtitle": "Freeze packs, Comet bosses",
    "core_mechanic": "Freeze packs with Frostbolt, then drop Comet on anything that survives.",
    "patch": "1.0.0",
    "base_class": "Sorceress",
    "ascendancy": "Stormweaver",
    "endgame_pivot_ascendancy": "Chronomancer",
    "budget": "league_start",
    "playstyle_tags": ["Cold", "Caster"],
    "overview": "Short overview.",
    "how_to_play": {
        "mapping": [{"skill": "Frostbolt", "weapon_set": "Both", "detail": "Cast into the pack."}],
        "bossing": [{"skill": "Comet", "weapon_set": "Both", "detail": "Cast after Frost Bomb lands."}],
        "tips": ["Keep a mana flask ready."],
    },
    "mechanic_proof": ["Comet hits once per cast."],
    "pros": ["Safe range"],
    "cons": ["Mana hungry"],
    "scorecard": {},
    "author": "poe2-theorycraft",
    "schema_version": "1.0",
    "stages": [
        {
            "stage_id": "act1",
            "label": "Act 1",
            "level_range": "Lv 1-15",
            "stage_type": "campaign_early",
            "summary": "Cold caster start.",
            "pob_code": "",
            "build_id": "build_1",
            "simulation_only": False,
            "live_stats": {},
            "scenarios": {},
            "feel_audit": {},
            "skills": [
                {
                    "label": "Main attack",
                    "gems": ["Frostbolt", "Cold Penetration"],
                    "role": "Main",
                    "weapon_set": "Both",
                    "spirit_cost": 0,
                    "notes": "",
                }
            ],
            "damage_profiles": {
                key: {
                    "dps": 1200,
                    "skill": "Comet",
                    "variant": "uninfused",
                    "enemy": "Pinnacle boss",
                    "assumptions": ["no recent kills", "no Shock"],
                    "method": "PoB2 combined_dps",
                }
                for key in DAMAGE_PROFILE_KEYS
            },
            "mechanic_upkeep": [
                {"mechanic": "Exposure", "source": "Frost Bomb", "action": "Cast Frost Bomb", "when": "every 8 s on bosses"}
            ],
            "leveling_steps": [
                {
                    "id": "lv1",
                    "level": "Lv 1-5",
                    "zone_or_quest": "Clearfell",
                    "headline": "Pick Frostbolt",
                    "uncut_picks": ["Uncut Skill Gem (Level 1) -> Frostbolt"],
                    "socket_changes": ["Frostbolt + Cold Penetration"],
                    "gem_levels": {"Frostbolt": 1},
                    "gear_bases": ["Withered Wand"],
                    "passive_tip": "",
                    "gear_or_vendor_tip": "",
                    "combat_tip": "",
                }
            ],
            "passive_milestones": ["Cold damage cluster"],
            "allocation_order": [4739, 8415],
            "attr_overrides": {"4739": "I"},
            "weapon_set_1": [],
            "weapon_set_2": [],
            "ascendancy_order": ["First notable"],
            "gear_priorities": [
                {
                    "slot": "Weapon 1",
                    "target_base": "Withered Wand",
                    "unique_option": "",
                    "priority_stats": ["Spell damage"],
                    "rune_or_soul_core": "",
                    "trade_url": "",
                }
            ],
            "easy_upgrades": ["Buy a spell damage wand"],
            "swap_checklist": [{"id": "c1", "label": "Cap resistances", "required": True, "category": "swap"}],
        }
    ],
    "verification_tests": [
        {"id": "t1", "title": "Freeze test", "steps": "Hit a boss", "expected": "Freeze bar fills", "risk_level": "low"}
    ],
}


def schema_help(kind: str = "leveling", include_json_schema: bool = False) -> dict[str, Any]:
    """Template plus the accepted values an author cannot guess."""
    from poe2_mcp.player_limits import LIMIT_KEYS, PURCHASE_KEYS

    out: dict[str, Any] = {
        "kind": kind,
        "template": guide_template(kind),
        "accepted_values": {
            "stage_type": list(STAGE_TYPES),
            "player_limits": list(LIMIT_KEYS),
            "covers_only": "Free text, e.g. Level 76 only or Acts 1-2. Leave empty for a complete guide.",
            "scorecard_enemy": "Stage boss target. Defaults to Boss except Pinnacle for pinnacle stages. Override with Boss, Pinnacle or Uber.",
            "damage_basis": "Set ordinary.damage_basis to raw for combined_dps or sustained for kept_up_dps. Never apply mana uptime twice.",
            "action window": "Optional stage active_seconds and period_seconds for damage while dodging. Defaults to a 1 s opening every 4 s.",
            "purchases fields": list(PURCHASE_KEYS),
            "mapping_uptime": "0 to 1 of main skill uses, with mapping_skills active",
            "weapon_set": ["Set 1", "Set 2", "Both"],
            "damage_profiles keys": list(DAMAGE_PROFILE_KEYS),
            "damage_profiles fields": list(DAMAGE_PROFILE_FIELDS),
            "mechanic_upkeep fields": list(UPKEEP_FIELDS),
            "damage_profiles optional fields": list(DAMAGE_PROFILE_OPTIONAL),
            "damage_gaps fields": list(GAP_FIELDS),
            "damage_gaps counted_in": list(GAP_FIGURES),
            "damage_gaps adds": "number or [low, high] (low may be 0 when the mechanic can add nothing), only when counted_in names a figure",
        },
        "stages_needed": (
            "The template shows one stage. A leveling guide needs several, from level 1 to the first maps: for example Lv 1-15 and 16-32 (campaign_early), 33-64 (campaign_late) and 65-75 (early_maps)."
            if kind == "leveling"
            else "The template shows one stage. An endgame guide needs a ladder: cheap gear (early_maps), an ordinary budget (endgame) and the best items (pinnacle)."
        )
        + " Each stage is its own build with supports, passives and gear for its level. Publishing refuses a stage where they are missing.",
        "notes": [
            "Carry player_limits through unchanged. level is exact, spirit caps reservations, max_buttons counts active skills. Other keys are no_swap, no_uniques, no_minions (no_pets), no_totems and self_found. Use covers_only for one requested checkpoint.",
            "Keep total_exalted and total_divines separate. Never convert between currencies. List each purchase with item, either cost_exalted or cost_divines, and optional quantity.",
            "For mapping, set mapping_skills (e.g. Frost Bomb) and mapping_uptime (0 to 1 share of main-skill uses with the effects active). Describe how you maintain it in mapping steps. Keep ordinary damage free of manual setup.",
            f"Replace every '{PLACEHOLDER} ...>' marker. Publishing with one left in is refused.",
            "Blade Vortex and Duplicity need a measured rotation. Leave ordinary and buffed DPS null. For a recorded rotation include measurement_source=in_game, recorded_seconds, total_damage, dps, method and either starting_impales=0 or incoming_hits for Duplicity.",
            "dps is a positive number, or null with a method such as 'not modeled in PoB2'. Never 0. For a one-use burst, leave dps null and put the damage of the whole combo in `total_damage` (a number or [low, high]).",
            "damage_gaps needs one entry per mechanic in get_build_stats damage_not_counted, using that exact name. counted_in names the damage_profiles figure that contains your estimate, with `adds` = how much of that figure comes from the mechanic, or none. Check setup_check first. PoB2 may already include part of an effect, such as Exposure. The page prints counted_in and adds next to your text, so `handled` does not need to say whether it is counted. Look the rule up with explain_keywords; a keyword's name does not tell you what it does (Neurotoxin is not a Poison: it paralyses and adds Chaos damage taken).",
            "ordinary = no temporary buffs. buffed = listed conditions on. rotation = averaged over the real button sequence, setup time included. Map stages (early_maps, endgame, pinnacle) need all three; campaign stages need only ordinary. Run estimate_rotation_cost with every button of the sequence first: it gives the shortest round the mana and cooldowns allow.",
            "Rotation steps may carry \"stages\": [stage_id] to limit a step to those stages, and \"optional\": true for buttons that are not core.",
            "gem_levels and gear_bases describe what the player uses at the START of a leveling step.",
            "simulation_only=true allows gear that cannot normally be obtained. The guide is then marked as hypothetical.",
        ],
        "workflow": [
            "get_guide_template",
            "validate_build_guide (repeat until ok is true)",
            "publish_build_guide",
        ],
    }
    if kind == "leveling":
        out["campaign_rewards"] = profiles.campaign_rewards()
        out["notes"].append(
            "campaign_rewards lists every permanent quest reward with its area. Tell the player to pick them up at the matching step. Beginners also need to hear what each button "
            "does, when to press it, and what to buy or pick up next. The page already explains how to cut gems, add supports, switch on Spirit skills, use the passive tree and open a map. Write full sentences and explain a game term the first time it appears."
        )
    if include_json_schema:
        out["json_schema"] = BuildGuideSpec.model_json_schema()
    return out


# ---------------------------------------------------------------------------
# Findings
# ---------------------------------------------------------------------------


def finding(severity: str, code: str, path: str, message: str, **extra: Any) -> Finding:
    return {"severity": severity, "code": code, "path": path, "message": message, **extra}


def _format_path(loc: typing.Iterable[Any]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out or "guide_spec"


def _example_for(loc: typing.Sequence[Any]) -> Any:
    """Look the failing field up in the filled-in example guide; every list index maps to its first entry."""
    cur: Any = _EXAMPLE_GUIDE
    for part in loc:
        if isinstance(cur, list) and isinstance(part, int):
            cur = cur[0] if cur else None
        elif isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, dict) and cur and all(not isinstance(v, (dict, list)) for v in cur.values()):
            cur = next(iter(cur.values()))  # free-form map such as gem_levels
        else:
            return None
        if cur is None:
            return None
    return copy.deepcopy(cur)


def _model_in(annotation: Any) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in typing.get_args(annotation):
        found = _model_in(arg)
        if found is not None:
            return found
    return None


def _unknown_fields(raw: Any, model: type[BaseModel], loc: tuple[Any, ...] = ()) -> list[Finding]:
    if not isinstance(raw, dict):
        return []
    out: list[Finding] = []
    for key, val in raw.items():
        field = model.model_fields.get(key)
        if field is None:
            close = difflib.get_close_matches(str(key), list(model.model_fields), n=1)
            hint = f" Did you mean '{close[0]}'?" if close else f" Known fields: {', '.join(model.model_fields)}."
            out.append(
                finding("warning", "unknown_field", _format_path((*loc, key)), f"Unknown field '{key}' is ignored.{hint}")
            )
            continue
        sub = _model_in(field.annotation)
        if sub is None:
            continue
        if isinstance(val, list):
            for i, item in enumerate(val):
                out.extend(_unknown_fields(item, sub, (*loc, key, i)))
        else:
            out.extend(_unknown_fields(val, sub, (*loc, key)))
    return out


def parse_guide_spec(guide_spec: Any) -> tuple[BuildGuideSpec | None, list[Finding]]:
    """Parse a raw dict. Schema failures come back as findings with a field path and a valid example."""
    if isinstance(guide_spec, BuildGuideSpec):
        return guide_spec, []
    found = _unknown_fields(guide_spec, BuildGuideSpec)
    try:
        return BuildGuideSpec.model_validate(guide_spec), found
    except ValidationError as exc:
        errors: list[Finding] = []
        for err in exc.errors(include_url=False, include_context=False):
            loc = tuple(err["loc"])
            extra: dict[str, Any] = {}
            example = _example_for(loc)
            if example is not None:
                extra["example"] = example
            errors.append(
                finding("error", f"schema_{err['type']}", _format_path(loc), str(err["msg"]), **extra)
            )
        return None, errors + found


# ---------------------------------------------------------------------------
# Checks on the authored fields
# ---------------------------------------------------------------------------


def _is_blank(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    if isinstance(val, (list, tuple, dict)):
        return not val or (not isinstance(val, dict) and all(_is_blank(v) for v in val))
    return False


def is_valid_dps(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0


def damage_range(val: Any) -> tuple[float, float] | None:
    """A positive number or [low, high] as (low, high); None when it is neither."""
    pair = val if isinstance(val, (list, tuple)) else [val, val]
    return (pair[0], pair[1]) if len(pair) == 2 and all(map(is_valid_dps, pair)) and pair[0] <= pair[1] else None


def gap_range(val: Any) -> tuple[float, float] | None:
    """What a mechanic adds to a figure: like damage_range, but [0, high] is allowed.

    "Nothing if the explosion misses, up to 387k if it lands" is an honest estimate, not a malformed one.
    """
    pair = val if isinstance(val, (list, tuple)) else [val, val]
    if len(pair) != 2 or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in pair):
        return None
    low, high = float(pair[0]), float(pair[1])
    return (low, high) if 0 <= low <= high and high > 0 else None


# A figure is only measured when a tool or a recorded test produced it. An estimate word anywhere in the
# method wins, because "not modeled by PoB2" names PoB2 without being a PoB2 measurement.
_ESTIMATE_METHOD_RE = re.compile(
    r"\b(?:estimat\w*|approx\w*|rough\w*|theor\w*|hypothe\w*|arithmetic|game[- ]rules?|hand[- ]calc\w*|by hand|"
    r"guess\w*|projected|extrapolat\w*|upper bound|unverified|untested|unmeasured|unmodell?ed|unconfirmed|unsimulated|"
    r"not (?:verified|tested|measured|modell?ed|confirmed|simulated|recorded)|(?:does not|doesn't|cannot|can't) model)",
    re.I,
)
# Words that say the number itself was worked out, not read off a tool. Qualifiers such as "Impale is not modeled"
# only say what the measured number leaves out. "Simulated in my head" and "PoB2 has no number" deny the tool.
_COMPUTED_METHOD_RE = re.compile(
    r"\b(?:estimat\w*|approx\w*|rough\w*|theor\w*|hypothe\w*|arithmetic|game[- ]rules?|hand[- ]calc\w*|by hand|"
    r"guess\w*|projected|extrapolat\w*|upper bound|in (?:my|your|one's|our) head|mental(?:ly)?|eyeball\w*|"
    r"no (?:pob2? |tool |measured )?(?:number|figure|measurement)|(?:has|gives|shows|reports) no)",
    re.I,
)
# Tool names are not hedges: estimate_rotation_cost measures mana, it does not estimate the damage.
_TOOL_NAME_RE = re.compile(r"\bestimate_rotation_cost\b", re.I)
# Arithmetic written out: "56,453.9 x 5 / 12s", "multiplied by", "pro-rated". The result is worked out from a
# measurement, so it is an estimate even when it lands below what PoB2 measured.
_OPERATOR_METHOD_RE = re.compile(
    r"(?<![a-z])[x\u00d7*]\s*\d|\d\s*[x\u00d7*](?![a-z])|/\s*\d+(?:\.\d+)?\s*s\b|\b(?:multipl\w+|divid\w+|pro[- ]?rat\w+|averaged|weighted|"
    r"summed|sum of|times|scaled|scaling)\b|\b\d+(?:\.\d+)?\s*%\s+of\b",
    re.I,
)
# PoB2's damage of one hit multiplied by stacks, uses or a cast rate: arithmetic on a measurement, not one.
_ARITHMETIC_METHOD_RE = re.compile(
    r"\b(?:per[- _]hit|average[ _]hit|avg[ _]hit|hit damage|average damage|per (?:cast|use|stack|impale|charge|cycle)|"
    r"cast rate|(?:casts?|uses?|hits?) per|stacks?|times)\b|(?<![a-z])[x\u00d7*]\s*\d|\d\s*[x\u00d7*]\s*\d|/\s*\d+(?:\.\d+)?\s*s\b",
    re.I,
)
_MEASURED_METHOD_RE = re.compile(r"\b(?:pob2?|path of building(?: 2)?|simulat\w+|combat[ _]loop|measured|recorded)\b", re.I)
_FULL_DPS_RE = re.compile(r"\bfull[ _]dps\b", re.I)
CONFIDENCE_LABELS = {
    "recorded": "recorded in game",
    "measured": "measured",
    "estimate": "estimate, not measured",
    "unverified": "not verified: PoB2's saved numbers for this stage do not include it",
    "unknown": "basis not stated",
}


def main_dps(live_stats: Any) -> float | None:
    """The main skill's own damage rate as PoB2 measured it (feel_audit.select_dps_metric: Combined, else hit,
    else damage over time). Full DPS adds up other skills, so it never counts."""
    from poe2_mcp.feel_audit import select_dps_metric

    offense = live_stats.get("offense") if isinstance(live_stats, dict) else None
    if not isinstance(offense, dict):
        return None
    value = select_dps_metric(offense)[1]
    return float(value) if is_valid_dps(value) else None


def live_values(live_stats: Any, full: bool = False) -> list[float]:
    """Every damage rate PoB2 reported for the main skill of a stage: its own metrics and the same skill without the
    stage's curses or setup. Full DPS adds other skills, so it is only included when `full` (a figure that says it
    is Full DPS)."""
    live = live_stats if isinstance(live_stats, dict) else {}
    offense = live.get("offense") if isinstance(live.get("offense"), dict) else {}
    values: list[Any] = [main_dps(live)] + [offense.get(k) for k in ("combined_dps", "total_dps", "total_dot_dps")]
    values += [(live.get("setup_check") or {}).get("without_setup") if isinstance(live.get("setup_check"), dict) else None,
               (live.get("curse_check") or {}).get("without_curses") if isinstance(live.get("curse_check"), dict) else None]
    if full:
        values.append(offense.get("full_dps"))
    return [float(v) for v in values if is_valid_dps(v)]


def _matches_live(dps: float, live_stats: Any, full: bool = False) -> bool:
    return any(abs(dps - v) <= v * 0.01 for v in live_values(live_stats, full))


def is_recorded(profile: Any) -> bool:
    """A recording: in-game source, the seconds recorded and the total damage dealt."""
    return (isinstance(profile, dict) and str(profile.get("measurement_source") or "").strip().lower() == "in_game"
            and is_valid_dps(profile.get("recorded_seconds")) and damage_range(profile.get("total_damage")) is not None)


def profile_confidence(profile: Any, live_stats: Any = None) -> str:
    """How far a damage profile's number can be trusted: recorded, measured, estimate or unknown.

    A method word alone ("PoB2", "measured", "recorded", "simulated") proves nothing. A number is measured only when
    it is one PoB2 reported for the stage (``live_values``; Full DPS only when the method says Full DPS), and
    recorded only with a structured in-game recording (``is_recorded``). Arithmetic on PoB2's numbers ("average hit
    x 5 / 12s", "x 0.82") is an estimate even below the measurement. A number credited to a tool that the stage's
    stats do not hold (a copy with another config, or a claim) is unverified. A method that names no tool and no
    reasoning is unknown. Only measured and recorded figures may be graded or raise a ceiling."""
    if not isinstance(profile, dict) or not (is_valid_dps(profile.get("dps")) or damage_range(profile.get("total_damage"))):
        return "unknown"
    method = _TOOL_NAME_RE.sub("rotation cost check", str(profile.get("method") or ""))
    dps = float(profile["dps"]) if is_valid_dps(profile.get("dps")) else None
    attributed = bool(_MEASURED_METHOD_RE.search(method))
    if _COMPUTED_METHOD_RE.search(method):
        return "estimate"
    if is_recorded(profile):
        return "recorded"
    if dps is not None and attributed and _matches_live(dps, live_stats, full=bool(_FULL_DPS_RE.search(method))):
        return "measured"  # PoB2's own number, whatever the method adds about how it relates to others
    if (_OPERATOR_METHOD_RE.search(method) or _ESTIMATE_METHOD_RE.search(method)
            or (dps is not None and _ARITHMETIC_METHOD_RE.search(method))):
        return "estimate"
    # "PoB2 with Despair enabled on a copy" may be true, but nothing saved with the stage shows it.
    return "unverified" if attributed else "unknown"


# A mana cost, surplus or sustain stated in a damage profile: "5x Plasma Blast shots (7.66s, 0 Mana)", "+28.8 Mana
# net surplus per cycle", "validated by estimate_rotation_cost", "100% mana sustain".
_PROFILE_MANA_RE = re.compile(
    r"(?<![\d.,])0(?:\.0+)?\s*mana\b|\bcosts?\s+(?:no|0)\s+mana\b|\bfree to (?:cast|use)\b|\bmana[- ](?:positive|neutral)\b|"
    r"\bpositive mana\b|\bsurplus\b|\+\s*[\d,]+(?:\.\d+)?\s*mana\b|\b100\s*%\s*(?:mana\s+)?(?:sustain\w*|uptime)\b|"
    r"\bmana\b[^.;]{0,40}\b(?:sustain\w*|keeps? up|never runs? (?:out|dry))\b|\bestimate_rotation_cost\b|\brotation cost (?:check|tool)\b",
    re.I,
)


def unmeasured_mana_claims(profile: Any, live_stats: Any) -> tuple[str | None, list[str]]:
    """(main skill, the profile's assumption and method texts that state its mana) when PoB2's 0 mana per use for
    the main skill is not a measurement (feel_audit.unmeasured_mana_skill). Such a text was written from PoB2's 0,
    so its mana figures, and the timing worked out with them, are unverified; else (None, [])."""
    from poe2_mcp.feel_audit import unmeasured_mana_skill

    offense = live_stats.get("offense") if isinstance(live_stats, dict) else None
    if not isinstance(profile, dict) or not isinstance(offense, dict) or offense.get("minion"):
        return None, []
    skill = unmeasured_mana_skill(offense)
    if not skill:
        return None, []
    assumptions = profile.get("assumptions")
    texts = [str(a) for a in (assumptions if isinstance(assumptions, list) else [assumptions]) if a]
    texts += [str(profile["method"])] if profile.get("method") else []
    return skill, [t for t in texts if _PROFILE_MANA_RE.search(t)]


def unverified_mana_mark(skill: str) -> str:
    return f"unverified: PoB2 reads 0 mana per use for {skill}, so these mana figures and the timing worked out with them are not measured"


def measured_dps(st: Any) -> float | None:
    """The highest damage rate a tool measured for a stage: PoB2's main-skill number, and recorded profiles.

    A measured profile is one of PoB2's own numbers already (profile_confidence), so it adds nothing beyond them;
    one that is PoB2's Full DPS is other skills added up and never raises the main skill's figure."""
    live = getattr(st, "live_stats", None)
    values = [v for v in (main_dps(live),) if v]
    profiles = getattr(st, "damage_profiles", None)
    for p in (profiles if isinstance(profiles, dict) else {}).values():
        if not isinstance(p, dict) or not is_valid_dps(p.get("dps")):
            continue
        confidence = profile_confidence(p, live)
        if confidence == "recorded" or (confidence == "measured" and _matches_live(float(p["dps"]), live)):
            values.append(float(p["dps"]))
    return max(values) if values else None


def figure_range(profile: Any) -> tuple[float, float] | None:
    """The number a damage profile shows: its dps, or else the damage of one whole burst."""
    profile = profile if isinstance(profile, dict) else {}
    return (damage_range(profile["dps"]) if is_valid_dps(profile.get("dps")) else None) or damage_range(profile.get("total_damage"))


def _placeholders(val: Any, loc: tuple[Any, ...] = ()) -> list[Finding]:
    if isinstance(val, str):
        if PLACEHOLDER in val:
            return [
                finding(
                    "error",
                    "template_placeholder",
                    _format_path(loc),
                    f"Template marker was not filled in: {val}",
                    **({"example": ex} if (ex := _example_for(loc)) is not None else {}),
                )
            ]
        return []
    out: list[Finding] = []
    if isinstance(val, dict):
        for k, v in val.items():
            if isinstance(k, str) and PLACEHOLDER in k:
                out.append(finding("error", "template_placeholder", _format_path(loc), f"Template marker was not filled in: {k}"))
            out.extend(_placeholders(v, (*loc, k)))
    elif isinstance(val, list):
        for i, v in enumerate(val):
            out.extend(_placeholders(v, (*loc, i)))
    return out


_JARGON_RE = re.compile(
    r"\b(unparsed|stat[ _]set(?:_index)?s?|\w+_(?:id|ids|index|dps|stats|profiles?|setup)|hydrat\w+|preflight|node ids?|PoB2 floor|mechanics ledger)\b", re.I
)
# Filled in by tools or read by tools, not by players.
_NOT_PLAYER_TEXT = {
    "pob_code", "live_stats", "feel_audit", "scenarios", "scorecard", "trade_searches", "validation_findings", "build_id", "stage_id", "stage_type",
    "trade_url", "unique_trade_url", "stages", "method",
}  # fmt: skip


def _jargon(val: Any, loc: tuple[Any, ...]) -> list[Finding]:
    """Words of this toolset that mean nothing to a player."""
    if isinstance(val, str):
        if "://" in val or not (m := _JARGON_RE.search(val)):
            return []
        return [finding("warning", "tool_word_in_player_text", _format_path(loc), f"'{m.group(0)}' is a word from these tools. Say it the way a player would.")]
    if isinstance(val, dict):
        return [f for k, v in val.items() if k not in _NOT_PLAYER_TEXT for f in _jargon(v, (*loc, k))]
    if isinstance(val, list):
        return [f for i, v in enumerate(val) for f in _jargon(v, (*loc, i))]
    return []


def _reads_as_pinnacle(st: Any) -> bool:
    return bool(re.search(r"\b(pinnacle|uber)", f"{st.label} {st.stage_id}", re.I))


def is_trade_search_url(url: str) -> bool:
    """True for a search on the official trade site. The page applies the same rule before it opens a link."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in ("www.pathofexile.com", "pathofexile.com")
        and port in (None, 443)
        and not parts.username
        and not parts.password
        and "\\" not in url
        and _resolve_path(parts.path).startswith("/trade2/search/")
    )


def _resolve_path(path: str) -> str:
    """Resolve "." and ".." the way a browser does, which also counts their percent-encoded forms."""
    out: list[str] = []
    for segment in path.split("/")[1:]:
        plain = re.sub("%2e", ".", segment, flags=re.I)
        if plain == "..":
            out = out[:-1]
        elif plain != ".":
            out.append(segment)
    return "/" + "/".join(out)


def _check_damage_profiles(profiles: dict[str, Any], base: str) -> list[Finding]:
    out: list[Finding] = []
    for key, prof in profiles.items():
        path = f"{base}.damage_profiles.{key}"
        if key not in DAMAGE_PROFILE_KEYS:
            out.append(
                finding("error", "damage_profile_unknown", path, f"Unknown damage profile '{key}'. Use {', '.join(DAMAGE_PROFILE_KEYS)}.")
            )
            continue
        dps = prof.get("dps")
        if "dps" not in prof or (dps is not None and not is_valid_dps(dps)):
            out.append(
                finding(
                    "error",
                    "damage_profile_dps_invalid",
                    f"{path}.dps",
                    f"dps must be a positive number, or null when PoB2 does not model this damage (got {prof.get('dps', 'nothing')!r}).",
                    example=1200,
                )
            )
        if prof.get("total_damage") is not None and damage_range(prof["total_damage"]) is None:
            message = f"total_damage must be a positive number or [low, high] (got {prof['total_damage']!r})."
            out.append(finding("error", "damage_profile_total_invalid", f"{path}.total_damage", message, example=[410000, 560000]))
        for fld in DAMAGE_PROFILE_FIELDS[1:]:
            # A figure that is left open has nothing to assume; its method says why.
            no_figure = fld == "assumptions" and prof.get("dps") is None and prof.get("total_damage") is None
            if _is_blank(prof.get(fld)) and not no_figure:
                out.append(
                    finding(
                        "error",
                        "damage_profile_label_missing",
                        f"{path}.{fld}",
                        f"'{fld}' is required so the reader knows what the number means."
                        + (" Write 'none' if there are no assumptions." if fld == "assumptions" else ""),
                        example=_example_for(("stages", 0, "damage_profiles", key, fld)),
                    )
                )
        if "damage_basis" in prof and (key != "ordinary" or prof["damage_basis"] not in ("raw", "sustained")):
            out.append(finding("error", "invalid_damage_basis", path + ".damage_basis",
                               "Use damage_basis only on ordinary, with raw or sustained."))
        for extra in sorted(set(prof) - set(DAMAGE_PROFILE_FIELDS) - set(DAMAGE_PROFILE_OPTIONAL)):
            out.append(
                finding("warning", "damage_profile_field_ignored", f"{path}.{extra}", f"'{extra}' is not displayed. Use {', '.join(DAMAGE_PROFILE_FIELDS)}.")
            )
    return out


def has_modeled_dps(offense: dict[str, Any] | None) -> bool:
    off = offense or {}
    return any(is_valid_dps(off.get(k)) for k in ("combined_dps", "full_dps", "total_dps", "total_dot_dps", "poison_dps"))


STAGE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# Later checks cannot read a guide with one of these, so they are reported on their own first.
BLOCKING_CODES = frozenset({"template_placeholder", "how_to_play_not_a_list", "stage_id_invalid", "private_data"})


def check_private_data(spec: BuildGuideSpec) -> list[Finding]:
    """A published guide is public for good, so personal data stops it. The message never repeats the value."""
    out: list[Finding] = []

    def report(path: str, kind: str) -> None:
        out.append(finding("error", "private_data", path, f"This contains {kind}. Guides are public.", repair="Remove it. Use a made-up name if one is needed."))

    for loc, kind in privacy.scan(spec.model_dump(exclude={"validation_findings": True, "stages": {"__all__": {"pob_code", "build_id"}}})):
        report(_format_path(loc) or "guide", kind)
    for i, st in enumerate(spec.stages):
        if not st.pob_code:
            continue
        for kind in privacy.kinds_in(st.pob_code):  # a link, or XML pasted as it is
            report(f"stages[{i}].pob_code", kind)
        if _POBBIN_RE.match(st.pob_code):
            continue
        try:
            xml = strip_identifiers(decode_pob_code(st.pob_code, allow_remote=False))
        except ValueError:
            continue  # reported as an unreadable code
        for kind in privacy.kinds_in(xml):
            report(f"stages[{i}].pob_code", kind)
    return out


def check_authored_fields(spec: BuildGuideSpec) -> list[Finding]:
    """Checks that need no live build. Run before hydration so a template marker never reaches PoB2."""
    out = _placeholders(spec.model_dump(exclude={"validation_findings"})) + check_private_data(spec)
    if not spec.stages:
        out.append(finding("error", "no_stages", "stages", "A guide needs at least one stage. Copy one from get_guide_template."))
    if not spec.core_mechanic.strip():
        out.append(
            finding("warning", "core_mechanic_missing", "core_mechanic", "Add 1-2 sentences on the clear and boss loop.", example=_EXAMPLE_GUIDE["core_mechanic"])
        )
    for key in ("mapping", "bossing", "tips"):
        val = spec.how_to_play.get(key)
        if val is not None and not isinstance(val, list):
            out.append(
                finding("error", "how_to_play_not_a_list", f"how_to_play.{key}", f"'{key}' must be a list.", example=_EXAMPLE_GUIDE["how_to_play"][key])
            )
    out.extend(_jargon(spec.model_dump(exclude=_NOT_PLAYER_TEXT), ()))
    seen: dict[str, int] = {}
    for i, st in enumerate(spec.stages):
        base = f"stages[{i}]"
        out.extend(_jargon(st.model_dump(exclude=_NOT_PLAYER_TEXT), ("stages", i)))
        if st.stage_id in seen:
            out.append(finding("error", "duplicate_stage_id", f"{base}.stage_id", f"stage_id '{st.stage_id}' is already used by stages[{seen[st.stage_id]}]."))
        seen.setdefault(st.stage_id, i)
        if not STAGE_ID_RE.fullmatch(st.stage_id):
            out.append(
                finding("error", "stage_id_invalid", f"{base}.stage_id", "stage_id names files: use 1-64 letters, digits, '-' or '_'.", example="act1")
            )
        try:
            # "maps" and "campaign" also need a level; any level will do to check the name itself.
            resolve_stage_type(st.stage_type, 1)
        except ValueError as exc:
            out.append(finding("error", "stage_type_unknown", f"{base}.stage_type", str(exc), example="endgame"))
        else:
            if _reads_as_pinnacle(st) and resolve_stage_type(st.stage_type, 95) != "pinnacle":
                out.append(
                    finding(
                        "warning",
                        "stage_label_promises_pinnacle",
                        f"{base}.stage_type",
                        f"'{st.label}' tells players it is ready for pinnacle bosses, but it is scored as '{st.stage_type}'. Use stage_type 'pinnacle', or a label that does not promise it.",
                        example="pinnacle",
                    )
                )
        if not st.build_id and not st.pob_code:
            out.append(
                finding(
                    "error", "stage_without_build", base,
                    f"{st.label}: this stage has no build, so players get no skills, gear or numbers to follow.",
                    repair="Make the stage with draft_stage (or import_build for a code), then put its build_id on the stage.",
                )
            )
        out.extend(_check_damage_profiles(st.damage_profiles, base))
        for j, gear in enumerate(st.gear_priorities):
            if gear.trade_url.strip() and not is_trade_search_url(gear.trade_url):
                out.append(
                    finding(
                        "error",
                        "trade_url_not_allowed",
                        f"{base}.gear_priorities[{j}].trade_url",
                        "Trade links may only open https://www.pathofexile.com/trade2/search/... Leave trade_url empty to get a search built from this item.",
                        repair="Leave trade_url empty.",
                    )
                )
        for j, entry in enumerate(st.mechanic_upkeep):
            for fld in UPKEEP_FIELDS:
                if _is_blank(entry.get(fld)):
                    out.append(
                        finding(
                            "error",
                            "upkeep_field_missing",
                            f"{base}.mechanic_upkeep[{j}].{fld}",
                            f"'{fld}' is required. Say what provides the mechanic and what the player does to keep it up.",
                            example=_example_for(("stages", 0, "mechanic_upkeep", 0, fld)),
                        )
                    )
    return out


# ---------------------------------------------------------------------------
# Validators supplied by the sibling modules
# ---------------------------------------------------------------------------

_VALIDATORS = {
    "gear": ("poe2_mcp.gear_validation", "validate_gear"),
    "item": ("poe2_mcp.gear_validation", "validate_item"),
    "progression": ("poe2_mcp.progression_validation", "validate_progression"),
    "rotation": ("poe2_mcp.rotation_validation", "validate_rotations"),
}


def _load_validator(name: str) -> Callable[[Any], list[Finding]]:
    module, func = _VALIDATORS[name]
    return getattr(importlib.import_module(module), func)


def run_validator(name: str, arg: Any, prefix: str = "") -> tuple[list[Finding], bool]:
    """Run one validator. Returns (findings, completed). A check that could not run is reported, never hidden."""
    try:
        raw = _load_validator(name)(arg) or []
    except Exception as exc:  # a broken check must not be mistaken for a pass
        return [
            finding("warning", "check_not_run", prefix or name, f"The {name} check did not run ({type(exc).__name__}: {exc}). Treat {name} as unverified.")
        ], False
    out: list[Finding] = []
    for f in raw:
        sub = str(f.get("path") or "")
        if prefix and not sub.startswith(prefix):
            sub = prefix + (sub if sub.startswith("[") or not sub else f".{sub}")
        out.append(
            {
                **f,
                "severity": "error" if f.get("severity") == "error" else "warning",
                "code": str(f.get("code") or f"{name}_issue"),
                "path": sub or name,
                "message": str(f.get("message") or ""),
            }
        )
    return out, True


def validate_raw_item(raw_text: str) -> dict[str, Any]:
    """Findings for one item. The caller decides whether impossible gear may be equipped."""
    findings, completed = run_validator("item", raw_text)
    errors = sum(1 for f in findings if f["severity"] == "error")
    return {
        "checked": completed,
        "obtainable": (errors == 0) if completed else None,
        "findings": findings,
        "note": (
            "Equipped for simulation. Do not present it as a shopping target: publishing is refused unless the stage sets simulation_only=true."
            if errors
            else ""
        ),
    }


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


_PATH_PART_RE = re.compile(r"[^.\[\]]+")
_POBBIN_RE = re.compile(r"\s*(?:https?://|pobb\.in)", re.I)


def _example_for_path(path: str) -> Any:
    return _example_for([int(p) if p.isdigit() else p for p in _PATH_PART_RE.findall(path)])


def _merge(authored: list[Finding], sibling: list[Finding]) -> list[Finding]:
    """Combine findings. When both sources flag the same field, keep the more severe one; on a tie keep `authored`."""
    ours = {f["path"]: f["severity"] for f in authored}
    theirs = {f["path"] for f in sibling if f["severity"] == "error"}
    kept = [f for f in authored if f["severity"] == "error" or f["path"] not in theirs]
    kept += [f for f in sibling if f["path"] not in ours or (f["severity"] == "error" and ours[f["path"]] != "error")]
    unique: dict[tuple[str, str, str], Finding] = {}
    for f in kept:
        unique.setdefault((f["code"], f["path"], f["message"]), f)
    return sorted(unique.values(), key=lambda f: f["severity"] != "error")


def _gap_name(text: Any) -> str:
    """`Poison (Necrotic)` answers `Poison`; `No Impale` does not answer `Impale`."""
    return str(text).split("(")[0].strip().lower()


def _stems(text: str) -> set[str]:
    return {w[:5] for w in re.findall(r"[a-z]{4,}", text.lower())}


_LEFT_OUT = r"left out|excluded|ignored|omitted|skipped|missing|(?:not|n't|never) (?:be(?:en)? )?(?:counted|included|added|modell?ed|used)"
_CLAIMS_NOTHING_RE = re.compile(r"\bnot (?:in|counted in|included in) any\b|\bleft out of (?:every|all|each)\b", re.I)
_FIGURE = r"(?:(?:ordinary|buffed|rotation) (?:figures?|numbers?|dps|damage)|dps(?: figures?| numbers?)?|figures? above|numbers? above)"
_IN_FIGURE_RE = re.compile(rf"\b(?:counted|included|contained|part of|already) (?:in |of )?(?:the |your )?{_FIGURE}", re.I)
_FIGURE_HOLDS_RE = re.compile(rf"\b{_FIGURE} (?:already |also |now )?(?:includes?|contains?|covers?)\b", re.I)
_MECHANIC = "@mechanic"


def _clauses(name: str, text: str) -> list[str]:
    """Split a note so that a word is only held against the mechanic when both stand in the same clause."""
    marked = re.sub(rf"\b{re.escape(name)}s?\b", _MECHANIC, text, flags=re.I)
    return re.split(r"[.;:,]|\b(?:and|but|while|though|although|whereas|because)\b", marked, flags=re.I)


def _claims_a_figure(name: str, text: str) -> bool:
    """True for "The ordinary figure includes Impale" and "Already included in the ordinary figure"."""
    for clause in _clauses(name, text):
        if re.search(r"\b(?:no|not|never|only|without|rather than|excluded)\b|n't\b", clause, re.I):
            continue
        if (m := _FIGURE_HOLDS_RE.search(clause)) and _MECHANIC in clause[m.end() :]:
            return True
        if (m := _IN_FIGURE_RE.search(clause)) and (_MECHANIC in clause or not _stems(clause[: m.start()]) - _EMPTY_WORDS):
            return True
    return False


# Words that say something is worth knowing without saying what it does.
_EMPTY_WORDS = _stems(
    "this that with your from when have should could would might must taken take into account important mechanic mechanics consider considered"
    " note noted notes keep kept mind remember aware other here there also very some thing things worth matters relevant depends general affects"
    " effect damage build skill guide please read above below various situational useful good great nice strong really overall"
    " model modeled modelled currently skipped skip ignored counted calculated supported included present moment already"
)


def _says_left_out(name: str, text: str) -> bool:
    # "No additional Impales" and "not all Impales" limit the mechanic; they do not leave it out.
    none = r"\b(?:no|without|excluding|excludes?|ignor\w+|omit\w*|zero|0)\b(?: (?:any|the|all|every|stacked|stored|extracted|extracting))?"
    uncounted = r"(?:\bnot|n't) (?:be(?:ing|en)? )?(?:count|includ|extract|use|add|model|assum)\w*(?! (?:additional|extra|more|further|other|all|every)\b)(?: [\w']+){0,2}"
    part = r"(?! (?:magnitude|bonus|modifier|chance))"  # leaving out one bonus is not leaving out the mechanic
    pattern = re.compile(rf"(?:{none}|{uncounted}) {_MECHANIC}{part}|{_MECHANIC}.*(?:{_LEFT_OUT})", re.I)
    return any(pattern.search(clause) for clause in _clauses(name, text))


def _damage_numbers(stats: Any, path: str = "") -> dict[str, float]:
    """Every damage number PoB2 measured, nested ones included."""
    if isinstance(stats, list):
        return {k: v for n, row in enumerate(stats) for k, v in _damage_numbers(row, f"{path}{(row or {}).get('name', n) if isinstance(row, dict) else n}.").items()}
    out: dict[str, float] = {}
    for key, value in stats.items() if isinstance(stats, dict) else ():
        if isinstance(value, (dict, list)):
            out |= _damage_numbers(value, f"{path}{key}.")
        elif is_valid_dps(value) and (key.endswith("dps") or key.startswith("average_")):
            out[path + key] = value
    return out


def _adds_nothing(figure: tuple[float, float], baseline: tuple[float, float], adds: tuple[float, float]) -> bool:
    """True when a figure is the baseline again (also after rounding) instead of the baseline plus what was added."""

    def rounded_alike(value: float, shown: float) -> bool:
        digits = max(3, len(f"{shown:.15g}".replace(".", "").lstrip("0").split("e")[0].rstrip("0")))
        return math.isclose(float(f"{value:.{digits}g}"), shown, rel_tol=1e-9)

    return all(rounded_alike(base, shown) and shown - base < extra / 2 for shown, base, extra in zip(figure, baseline, adds))


def _figure_problem(gap: dict[str, Any], st: Any, offense: dict[str, Any]) -> str | None:
    """A figure only contains a mechanic when it holds a number that is bigger because of it."""
    name, figure, profiles = str(gap["mechanic"]), str(gap["counted_in"]), st.damage_profiles or {}
    profile = profiles.get(figure) or {}
    amount = gap_range(gap.get(GAP_AMOUNT))
    if amount is None:
        return f"counted_in says the {figure} figure contains {name}, so `adds` must say how much of it that is (a number or [low, high]). Use none if you have no estimate."
    shown = figure_range(profile)
    if shown is None:
        return f"counted_in says the {figure} figure contains {name}, but that figure has no number. Set its dps or total_damage, or use none."
    # With custom modifiers switched on, PoB2's number can hold the mechanic. The author has to say that this is how it got there.
    coverage = (st.live_stats or {}).get("damage_not_counted") or {}
    in_pob = coverage.get("custom_modifiers_active") and re.search(r"custom mod", gap["handled"], re.I)
    for metric, value in {} if in_pob else _damage_numbers(offense).items():
        if _adds_nothing(shown, (value, value), amount):
            return f"The {figure} figure is PoB2's own {metric} ({value:,.0f}), which leaves {name} out. Add your estimate to the figure, or use none."
    for other, row in profiles.items():
        same_unit = is_valid_dps(profile.get("dps")) == is_valid_dps((row or {}).get("dps"))
        counts_it = any(g and g.get("counted_in") == other and _gap_name(g.get("mechanic")) == _gap_name(name) for g in st.damage_gaps)
        if other != figure and same_unit and not counts_it and (theirs := figure_range(row)) and _adds_nothing(shown, theirs, amount):
            return f"The {figure} figure is the same as the {other} figure, so {name} adds nothing to it. Add your estimate to the figure, or use none."
    conditions = profile.get("assumptions") or []
    for line in [profile.get("variant"), *(conditions if isinstance(conditions, list) else [conditions])]:
        if _says_left_out(_gap_name(name), str(line)):
            return f"counted_in says the {figure} figure contains {name}, but its assumptions say '{line}'."
    if _CLAIMS_NOTHING_RE.search(gap["handled"]):
        return f"counted_in says the {figure} figure contains {name}, but handled says '{gap['handled']}'."
    return None


def _gap_problem(gap: dict[str, Any], st: Any, group: dict[str, Any] | None, offense: dict[str, Any]) -> str | None:
    if not isinstance(gap.get("mechanic"), str) or not gap["mechanic"].strip():
        return "mechanic is missing."
    for field in ("effect", "handled"):
        value = gap.get(field)
        said = _stems(value) - _stems(gap["mechanic"]) - _EMPTY_WORDS if isinstance(value, str) else set()
        if len(said) < 2:
            want = "what it does here" if field == "effect" else "how you estimated it, or what the player should do about it"
            return f"{field} must say {want}, not only that it matters."
    if gap.get("counted_in") not in GAP_FIGURES:
        return f"counted_in must be one of {', '.join(GAP_FIGURES)}."
    if gap["counted_in"] != "none":
        if problem := _figure_problem(gap, st, offense):
            return problem
    elif gap.get(GAP_AMOUNT) is not None:
        return "`adds` is only for a mechanic that a figure contains. Name the figure in counted_in, or remove it."
    elif _claims_a_figure(_gap_name(gap["mechanic"]), gap["handled"]):
        return f"counted_in is none, but handled says '{gap['handled']}'."
    gems = [str(gem) for skill in getattr(st, "skills", None) or [] for gem in skill.gems]
    # Four letters, so that "crit" answers "Critical Hits".
    known = {w[:4] for w in _stems(" ".join([group["mechanic"], *group["lines"], *(group.get("look_up") or []), *gems])) - _EMPTY_WORDS} if group else set()
    if group and not {w[:4] for w in _stems(gap["effect"])} & known:
        return f"effect does not describe this build's {group['mechanic']} lines: {'; '.join(group['lines'][:2])}."
    return None


def _overfull_figures(st: Any, base: str) -> list[Finding]:
    """What the mechanics add to a figure cannot be more than the figure."""
    out: list[Finding] = []
    for figure, profile in (st.damage_profiles or {}).items():
        whole = figure_range(profile)
        parts = [gap_range(g.get(GAP_AMOUNT)) for g in st.damage_gaps if g and g.get("counted_in") == figure]
        if whole and any(sum(p[end] for p in parts if p) > whole[end] for end in (0, 1)):
            message = f"damage_gaps say more damage was added to the {figure} figure than the whole figure holds."
            out.append(finding("error", "damage_gap_too_big", f"{base}.damage_profiles.{figure}", message, repair="Set `adds` to the figure minus what it would be without the mechanic."))
    return out


def check_damage_gaps(st: Any, base: str) -> list[Finding]:
    """Every damage mechanic PoB2 leaves out must be answered, so a guide cannot pass its DPS off as the whole story."""
    coverage = (st.live_stats or {}).get("damage_not_counted") or {}
    out: list[Finding] = []
    for line in coverage.get("counted_but_has_no_effect") or []:
        out.append(
            finding("error", "effect_does_not_apply", f"{base}.damage_profiles", str(line), repair="Raise the gem's level in the build, or disable it and measure the damage again.")
        )
    if coverage.get("custom_modifiers_active"):
        typed = coverage["custom_modifiers_active"] if isinstance(coverage["custom_modifiers_active"], list) else []
        lines = f" Typed in: {'; '.join(typed[:6])}." if typed else ""
        out.append(finding("warning", "custom_modifiers_active", f"{base}.live_stats", f"Custom modifiers are switched on, so PoB2's figures include adjustments you typed in. Say which in the profile's method.{lines}"))
    for note in coverage.get("counted_on_every_use") or []:
        if "best case" in str(note):
            out.append(finding("warning", "damage_best_case", f"{base}.damage_profiles", str(note)))
    out.extend(_overfull_figures(st, base))
    offense = (st.live_stats or {}).get("offense") or {}
    answered: set[str] = set()
    groups = {str(g["mechanic"]).lower(): g for g in coverage.get("mechanics") or []}
    # A levelling player needs to know what to press, not which damage a calculator leaves out.
    severity = "warning" if str(st.stage_type or "").startswith("campaign") else "error"
    for n, gap in enumerate(st.damage_gaps):
        group = groups.get(_gap_name((gap or {}).get("mechanic") or ""))
        problem = _gap_problem(gap or {}, st, group, offense)
        if problem:
            out.append(finding(severity, "damage_gap_incomplete", f"{base}.damage_gaps[{n}]", problem, example=_example_gap((gap or {}).get("mechanic"), group)))
        else:
            answered.add(_gap_name(gap["mechanic"]))
    for group in coverage.get("mechanics") or []:
        name = str(group["mechanic"])
        if name.lower() in answered:
            continue
        rules = keywords.explain(list(group.get("look_up") or [])[:4])["definitions"]
        item = finding(
            severity if group.get("needs_answer") else "warning",
            "damage_gap_unanswered",
            f"{base}.damage_gaps",
            f"PoB2 leaves out part of this build's damage ({name}): {'; '.join(group['lines'][:3])}. The guide does not say so.",
            repair="Add one damage_gaps entry per mechanic named in these errors, with effect and handled filled in from `rules`.",
            example=_example_gap(name, group),
        )
        if rules:
            item["rules"] = {term: row["definition"] for term, row in rules.items()}
        out.append(item)
    return out


def compare_with_rules(st: Any) -> list[dict[str, Any]]:
    """What the author wrote next to the game's own rule. No check can tell whether free text is right, so the author has to look."""
    groups = {str(g["mechanic"]).lower(): g for g in ((st.live_stats or {}).get("damage_not_counted") or {}).get("mechanics") or []}
    out = []
    for gap in st.damage_gaps:
        group = groups.get(_gap_name((gap or {}).get("mechanic") or ""))
        rules = keywords.explain(list((group or {}).get("look_up") or [])[:4])["definitions"]
        if rules:
            out.append({"mechanic": group["mechanic"], "you_wrote": gap.get("effect"), "game_rules": {term: row["definition"] for term, row in rules.items()}})
    return out


_EXAMPLE_GAP = {
    "mechanic": "Impale",
    "effect": "Viper Strike rips out Impales and adds their stored damage to its hit and Poison.",
    "handled": "Estimated from the game's rules with estimate_impale_combo. Not tested in game.",
    "counted_in": "rotation",
    "adds": [310000, 450000],
}


def _example_gap(mechanic: Any, group: dict[str, Any] | None) -> dict[str, Any]:
    """A filled-in entry for this mechanic. Only Impale has an estimator, so the rest show how to say it is left out."""
    if not group or _gap_name(str(mechanic or "")) == "impale":
        return _EXAMPLE_GAP
    line = re.sub(r" \([^()]*\)$", "", str(group["lines"][0]))
    return {
        "mechanic": group["mechanic"],
        "effect": f"{line}.",
        "handled": "Not in any number here, so the real damage is higher.",
        "counted_in": "none",
    }


def resolve_kind(st: Any) -> str:
    try:
        return resolve_stage_type(st.stage_type, ((st.live_stats or {}).get("character") or {}).get("level") or 1)
    except ValueError:
        return ""


# What a stage needs before a stranger can play it: (supports on one skill, share of level-up passives spent, ascendancy points).
_FINISHED = {
    "campaign_early": (1, 0.75, 0),
    "campaign_late": (2, 0.75, 2),
    "early_maps": (3, 0.85, 4),
    "endgame": (4, 0.9, 6),
    "pinnacle": (4, 0.9, 8),
}
_LEVELING_ENDS = 60


def kept_on_purpose(st: Any, key: str) -> bool:
    """The guide says why this stays as it is (the stage's kept_on_purpose), with a real reason."""
    reason = next((v for k, v in (getattr(st, "kept_on_purpose", None) or {}).items() if str(k).strip().lower() == key.strip().lower()), "")
    return len(str(reason).strip()) >= 12


# Warnings of the feel audit that a player would still want fixed before following the guide.
WORTH_FIXING = frozenset({"Mana Sustain", "Life Sustain", "Chaos Res"})


def check_finished(spec: BuildGuideSpec) -> list[Finding]:
    """Refuse a guide that is only a sketch. Readers follow it as written and cannot tell that the hard part is missing."""
    out: list[Finding] = []
    for i, st in enumerate(spec.stages):
        char, kind = (st.live_stats or {}).get("character") or {}, resolve_kind(st)
        if st.simulation_only or kind not in _FINISHED or not char.get("level"):
            continue
        build, level = st.build_id or "the build", int(char["level"])
        supports, share, ascendancy = _FINISHED[kind]

        def add(code: str, field: str, message: str, repair: str) -> None:
            out.append(finding("error", code, f"stages[{i}].{field}", f"{st.label}: {message}", repair=repair))

        skills = (st.live_stats or {}).get("skills")  # left out of a saved guide
        main = next((s for s in skills or [] if s.get("is_main")), None)
        # Only supports that are switched on and work with the skill count, and only on the skill the stage is about.
        linked = sum(
            1 for g in (main or {}).get("gems") or []
            if g.get("support") and g.get("enabled", True) and not g.get("err") and not g.get("not_applied")
        ) if main and main.get("enabled", True) else 0
        if skills is not None and level >= 8 and linked < supports:
            add("unfinished_supports", "skills", f"the main skill has {linked} working support gem(s). This stage needs at least {supports}.",
                f"Run optimize_supports on {build} with fill_slots, then set_skill_setup with the recommended link. If it finds no gain, take from its "
                "`unmeasured_supports` (damage PoB2 does not count) or a support that helps the skill another way (cost, area, minion life), and say why in the skill's notes.")
        dps = float(((st.live_stats or {}).get("offense") or {}).get("combined_dps") or 0)
        floor = STAGE_TARGETS[kind]["dps_floor"]
        claimed = max((float(p.get("dps") or 0) for p in (st.damage_profiles or {}).values() if isinstance(p, dict)), default=0)
        from poe2_mcp.condition_checks import CYCLE_SKILLS, recorded_cycle_rate
        name = ((st.live_stats or {}).get("offense") or {}).get("main_skill_name")
        if name in CYCLE_SKILLS:
            cycle = recorded_cycle_rate(name, (st.damage_profiles or {}).get("rotation") or {})
            if cycle is None:
                add("cycle_required", "damage_profiles", f"{name} damage is unverified.",
                    "Record a timed rotation with the starting conditions and total damage before recommending this stage.")
            elif cycle < 0.1 * floor:
                add("no_damage", "damage_profiles", f"The recorded cycle deals {cycle:,.0f} DPS.",
                    "Improve the setup or choose another skill.")
        elif skills is not None and dps < 0.1 * floor and claimed < floor:
            add("no_damage", "damage_profiles", f"the main skill deals {dps:,.0f} damage per second, and {floor:,.0f} is the least that works here.",
                f"Check the main skill and its weapon on {build} (get_build_stats). If PoB2 cannot count this build's damage, give your estimate in damage_profiles with its method. Otherwise choose another skill (rank_main_skills, then draft_stage).")
        spirit = ((st.live_stats or {}).get("defense") or {}).get("spirit_unreserved")
        if spirit is not None and float(spirit) < 0:
            add("spirit_negative", "skills", f"the skills need {-float(spirit):.0f} more Spirit than the character has, so the game switches one of them off.",
                f"Remove a buff or lower its gem level on {build}, or add Spirit (a sceptre, a body armour with Spirit). draft_stage at a later level also works.")
        used = char.get("passive_points_used")
        if used is not None and used < int(share * (level - 1)):
            add("unfinished_passives", "passives", f"only {used} passive points are spent, but a level {level} character has at least {level - 1}.",
                f"Run spend_passive_points on {build}, then adjust with modify_passives.")
        if (char.get("ascendancy_points_used") or 0) < ascendancy:
            add("unfinished_ascendancy", "passives", f"{char.get('ascendancy_points_used') or 0} ascendancy points are spent. Players have about {ascendancy} by then.",
                f"Choose the ascendancy with set_class_and_level, then run spend_passive_points on {build}.")
        if (st.feel_audit or {}).get("grade") == "D":
            # Each failed check is reported once, with the other improvements (feel_audit_failed).
            add("not_playable", "feel_audit", "this stage is graded D, so a player would struggle with it. The checks it fails are listed with the improvements.",
                f"Fix these on {build}: equip_realistic_gear fills empty slots and resistances, and find_upgrades shows what helps most. If the idea cannot reach it, choose another main skill (rank_main_skills, then draft_stage).")
    real = [st for st in spec.stages if not st.simulation_only]
    # Copies of the same stage are still one version of the build.
    versions = {(resolve_kind(st), ((st.live_stats or {}).get("character") or {}).get("level"), round(float(((st.live_stats or {}).get("offense") or {}).get("combined_dps") or 0))) for st in real}
    if real and len(versions) == 1 and resolve_kind(real[0]) in ("endgame", "pinnacle") and (real[0].live_stats or {}).get("character"):
        if spec.covers_only.strip():
            out.append(finding("warning", "partial_guide", "covers_only", f"This guide only covers: {spec.covers_only.strip()}"))
        else:
            out.append(finding("error", "one_price_only", "stages",
                "The guide shows one version of the build. Players with less or more to spend have nothing to follow, and nobody sees how to get there.",
                repair="Add a cheaper step (early_maps) and a better one with draft_stage: the same skill with another level and `price`. "
                "Only if the player asked for exactly one version, say so in `covers_only`."))
    levels = [int(n) for st in spec.stages for n in re.findall(r"\d+", st.level_range or "")]
    kinds = {resolve_kind(st) for st in spec.stages}
    if "campaign_early" in kinds and levels and max(levels) < _LEVELING_ENDS:
        if spec.covers_only.strip():
            out.append(finding("warning", "partial_guide", "covers_only", f"This guide only covers: {spec.covers_only.strip()}"))
        else:
            out.append(finding("error", "leveling_guide_stops_early", "stages",
                f"The guide ends at level {max(levels)}, in the middle of the campaign. The player would have nothing to follow after that.",
                repair="Add a stage for every act or two up to the first maps (campaign_late, early_maps): draft_stage with from_build_id of the last stage and a higher level. "
                "Only if the player asked for a part of the campaign, say which part in `covers_only`."))
    return out


def run_preflight(spec: BuildGuideSpec) -> list[Finding]:
    """Run every check against a hydrated spec. Reads only; a pobb.in link in pob_code is not fetched."""
    from poe2_mcp.player_limits import check_guide_limits, check_limits, stats_level
    out = [*check_authored_fields(spec), *check_finished(spec), *check_guide_limits(spec)]
    weapon = ""
    shield = draft_preferences.asks_for_shield(spec.requested_weapon)
    if shield:
        weapon = draft_preferences.shield_main_hand(spec.requested_weapon)
    elif spec.requested_weapon.strip():
        try:
            weapon = draft_preferences.resolve_weapon(spec.requested_weapon, db.weapon_class)
        except ValueError as exc:
            out.append(finding("error", "unknown_requested_weapon", "requested_weapon", str(exc)))
    sibling: list[Finding] = []
    for i, st in enumerate(spec.stages):
        base = f"stages[{i}]"
        stats = st.live_stats or {}
        if stats and spec.player_limits:
            from contextlib import closing
            with closing(db.connect_db()) as conn:
                out.extend(check_limits(spec.player_limits, st, stats, spec=spec, path=base, conn=conn))
        actual = (stats.get("character") or {}).get("class_name")
        if actual and str(actual).casefold() != spec.base_class.strip().casefold():
            out.append(finding("error", "wrong_player_class", base + ".build_id",
                               f"The build is a {actual}. This guide asks for {spec.base_class}. Redraft with that class."))
        if (weapon or shield) and "equipment" in stats:
            main = next((g for g in stats.get("skills") or [] if g.get("is_main")), {})
            active_set = str(main.get("effective_weapon_set") or main.get("weapon_set") or 1)
            slot = {"1": "Weapon 1", "2": "Weapon 1 Swap", "3": "Weapon 1 Set 3"}.get(active_set)
            if not slot:
                out.append(finding("error", "unknown_weapon_set", base + ".build_id", "Check the active weapon set in PoB2."))
                slot = "Unknown weapon set"
            equipped = ((stats.get("equipment") or {}).get(slot) or {}).get("type")
            if shield and slot:
                off_hand = slot.replace("Weapon 1", "Weapon 2")
                item = (stats.get("equipment") or {}).get(off_hand) or {}
                if not item_classes.is_shield(item.get("type")):
                    out.append(finding("error", "wrong_player_shield", base + ".build_id",
                                       f"The player asked for a shield. Equip a shield in {off_hand} on the measured weapon set."))
            if weapon and not item_classes.fits_request(weapon, equipped or "None", spec.requested_weapon):
                out.append(finding("error", "wrong_player_weapon", base + ".build_id",
                                   f"The player asked for {weapon}, but {slot} has {equipped or 'no weapon'}. "
                                   "Use the requested weapon when ranking skills and drafting every stage."))
        if not st.damage_profiles:
            modeled = has_modeled_dps((st.live_stats or {}).get("offense"))
            out.append(
                finding(
                    "warning",
                    "damage_profiles_missing",
                    f"{base}.damage_profiles",
                    "Damage is shown as raw PoB2 metrics without enemy, variant or conditions."
                    if modeled
                    else "PoB2 models no damage for this stage and no damage_profiles were given. Damage is shown as not modeled.",
                    example=_example_for(("stages", 0, "damage_profiles")),
                )
            )
        for w in (st.live_stats or {}).get("warnings") or []:
            out.append(finding("warning", "pob2_warning", f"{base}.live_stats.warnings", str(w)))
        if resolve_kind(st) in ("endgame", "pinnacle"):
            for free in [f for f in (st.live_stats or {}).get("unused_slots") or [] if not kept_on_purpose(st, f.split(":")[0])]:
                out.append(finding("warning", "unused_slot", f"{base}.live_stats.unused_slots", f"{free}. Fill it, or tell players what goes there."))
        spare = (((st.live_stats or {}).get("defense") or {}).get("spirit_unreserved")) or 0
        if "spirit" in spec.player_limits and spec.player_limits.get("level", stats_level(stats)) == stats_level(stats):
            spare = min(spare, spec.player_limits["spirit"] - ((stats.get("defense") or {}).get("spirit_reserved") or 0))
        if spare >= 30 and not st.simulation_only and not kept_on_purpose(st, "spirit"):
            out.append(finding("warning", "unused_spirit", f"{base}.skills", f"{st.label}: {spare:.0f} Spirit is not used. A persistent buff costs nothing else, so add one, or say what it is kept for in kept_on_purpose: {{\"spirit\": \"...\"}}."))
        out.extend(check_damage_gaps(st, base))
        if not st.pob_code:
            continue
        if _POBBIN_RE.match(st.pob_code):
            out.append(finding("warning", "pob_code_is_a_link", f"{base}.pob_code", "Links are not fetched, so gear was not checked. Use a live build_id or the exported PoB2 code."))
            continue
        try:
            check_build_xml(decode_pob_code(st.pob_code, allow_remote=False))
        except Exception as exc:
            out.append(
                finding(
                    "error",
                    "pob_code_invalid",
                    f"{base}.pob_code",
                    f"This PoB2 code cannot be read ({type(exc).__name__}: {exc}), so players cannot import it and gear was not checked.",
                    repair="Pass the live build_id and leave pob_code empty. Publishing exports a fresh code.",
                )
            )
            continue
        gear, _ = run_validator("gear", st.pob_code, prefix=f"{base}.gear")
        for f in gear:
            if f["severity"] == "error":
                if st.simulation_only:
                    f["severity"] = "warning"
                    f["message"] = f"Simulation only: {f['message']}"
                else:
                    f["repair"] = (
                        f"Replace the item with equip_item on build '{st.build_id or st.stage_id}', "
                        f"or set {base}.simulation_only=true to publish it as hypothetical gear."
                    )
        sibling.extend(gear)
    kinds = {resolve_kind(st) for st in spec.stages}
    if "pinnacle" in kinds and not kinds & {"early_maps", "endgame"}:
        out.append(finding("warning", "no_budget_stage", "stages", "The guide only shows the most expensive version. Add an early_maps or endgame stage with gear that most players can buy."))
    sibling.extend(run_validator("progression", spec)[0])
    sibling.extend(run_validator("rotation", spec)[0])
    for f in sibling:
        # The template's own item and gem names (a wand, Comet) would only mislead: those messages name the fix themselves.
        if f["severity"] == "error" and "example" not in f and "repair" not in f and not re.search(r"gear_bases|target_base|gem_levels", f["path"]):
            example = _example_for_path(f["path"])
            if example not in (None, "", [], {}):
                f["example"] = example
    return _merge(out, sibling)


# Not mistakes, but what an experienced player would change first.
IMPROVEMENT_CODES = frozenset({"weak_item", "weak_anoint", "unused_slot", "unused_spirit", "no_budget_stage", "damage_profiles_missing", "feel_audit_failed", "support_tradeoff", "boss_remeasured", "extra_socket_assumed", "damage_components"})


def build_report(findings: list[Finding]) -> dict[str, Any]:
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] != "error"]
    by_repair: dict[str, list[str]] = {}
    for f in errors:
        hint = f.get("repair") or (
            "Use the value in this error's `example` as a model." if f.get("example") is not None else "Correct it as its `message` says."
        )
        by_repair.setdefault(hint, []).append(f["path"])
    steps = [f"{', '.join(dict.fromkeys(paths))}: {hint}" for hint, paths in by_repair.items()]
    if errors:
        steps.append("Run validate_build_guide again. Call publish_build_guide once ok is true.")
    not_run = list(dict.fromkeys(f["path"] for f in findings if f["code"] == "check_not_run"))
    if not_run:
        steps.append(f"These checks crashed or are missing: {', '.join(not_run)}. Tell the player they are unverified.")
    better = list(dict.fromkeys(f["message"] for f in warnings if f["code"] in IMPROVEMENT_CODES))
    report = {"ok": not errors, "errors": errors, "warnings": warnings, "repair_steps": steps, "checks_not_run": not_run}
    return {**report, "improve_before_publishing": better}


class GuidePreflightError(ValueError):
    """Publication was refused. `report` holds the structured findings; no file was written."""

    def __init__(self, findings: list[Finding]):
        self.findings = findings
        self.report = build_report(findings)
        super().__init__(
            "Guide not published. " + " | ".join(f"{f['path']}: {f['message']}" for f in self.report["errors"])
        )
