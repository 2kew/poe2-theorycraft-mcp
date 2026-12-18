"""Campaign progression profiles, QuestRewards overrides, and scenario evaluation."""

from __future__ import annotations

import difflib
import math
import re
import uuid
from pathlib import Path
from typing import Any

from poe2_mcp.config import POB2_SRC_DIR
from poe2_mcp.pob_client import PoB2Client

_ENTRY_RE = re.compile(r"\{\s*(?:\[\s*\"Act\"[^\}]*?)\}", re.S)
_STR_FIELD_RE = re.compile(r'\["(?P<k>[A-Za-z0-9_]+)"\]\s*=\s*"(?P<v>(?:[^"\\]|\\.)*)"')
_NUM_FIELD_RE = re.compile(r'\["(?P<k>[A-Za-z0-9_]+)"\]\s*=\s*(?P<v>-?\d+(?:\.\d+)?)')
_BOOL_FIELD_RE = re.compile(r'\["(?P<k>[A-Za-z0-9_]+)"\]\s*=\s*(?P<v>true|false)')

# ``max_support_tier``: highest Uncut Support Gem tier assumed obtainable in that profile. This is the
# campaign convention the guides use (Act 1 -> Tier 1, Act 2 -> Tier 2, ...), not datamined data
# (UncutGemTiers is not extracted yet); None means uncapped.
PROGRESSION_PROFILES: dict[str, dict[str, Any]] = {
    "act1_early": {
        "max_act": 1,
        "max_area_level": 10,
        "resistance_penalty": 0,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_early",
        "expected_quest_spirit": 0,
        "max_support_tier": 1,
    },
    "act1_end": {
        "max_act": 1,
        "max_area_level": 15,
        "resistance_penalty": 0,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_early",
        "expected_quest_spirit": 30,
        "max_support_tier": 1,
    },
    "act2_trial1": {
        "max_act": 2,
        "max_area_level": 26,
        "resistance_penalty": -10,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_early",
        "expected_quest_spirit": 30,
        "max_support_tier": 2,
    },
    "act2_end": {
        "max_act": 2,
        "max_area_level": 30,
        "resistance_penalty": -10,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_early",
        "expected_quest_spirit": 30,
        "max_support_tier": 2,
    },
    "act3_end": {
        "max_act": 3,
        "max_area_level": 45,
        "resistance_penalty": -20,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_late",
        "expected_quest_spirit": 60,
        "max_support_tier": 3,
    },
    "act4_end": {
        "max_act": 4,
        "max_area_level": 55,
        "resistance_penalty": -30,
        "default_boss": "None",
        "boss_eval": "Boss",
        "stage_type": "campaign_late",
        "expected_quest_spirit": 60,
        "max_support_tier": 4,
    },
    "endgame": {
        "max_act": 6,
        "max_area_level": 100,
        "resistance_penalty": -60,
        "default_boss": "Pinnacle",
        "boss_eval": "Pinnacle",
        "stage_type": "endgame",
        "expected_quest_spirit": 100,
        "max_support_tier": None,
    },
    "pinnacle": {
        "max_act": 6,
        "max_area_level": 100,
        "resistance_penalty": -60,
        "default_boss": "Pinnacle",
        "boss_eval": "Pinnacle",
        "stage_type": "pinnacle",
        "expected_quest_spirit": 100,
        "max_support_tier": None,
    },
}


def load_quest_rewards(pob2_src_dir: Path | None = None, include_passive_points: bool = False) -> list[dict[str, Any]]:
    """Parse upstream PoB2 `src/Data/QuestRewards.lua` into config-addressable quest rewards.

    Rewards that give passive points are not config options, so they are left out unless asked for."""
    qr_path = Path(pob2_src_dir or POB2_SRC_DIR) / "Data" / "QuestRewards.lua"
    if not qr_path.exists():
        return []
    text = qr_path.read_text(encoding="utf-8", errors="replace")

    entries: list[dict[str, Any]] = []
    # Enter the outer `return { ... }` table so each iteration reads one quest entry block.
    outer_start = text.find("{")
    if outer_start < 0:
        return []
    idx = outer_start + 1
    while True:
        start = text.find("{", idx)
        if start < 0:
            break
        depth = 0
        end = -1
        in_str = False
        esc = False
        for pos in range(start, len(text)):
            ch = text[pos]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = pos + 1
                    break
        if end < 0:
            break
        block = text[start:end]
        idx = end

        if '["Act"]' not in block or '["Info"]' not in block:
            continue

        # Parse top-level scalar fields in this quest entry
        str_fields = {m.group("k"): m.group("v").replace('\\"', '"') for m in _STR_FIELD_RE.finditer(block)}
        num_fields = {m.group("k"): float(m.group("v")) for m in _NUM_FIELD_RE.finditer(block)}
        bool_fields = {m.group("k"): (m.group("v") == "true") for m in _BOOL_FIELD_RE.finditer(block)}

        if bool_fields.get("useConfig") is False and not include_passive_points:
            continue

        desc = str_fields.get("Description", "")
        area = str_fields.get("Area", "")
        info = str_fields.get("Info", "")
        if not (desc and area and info):
            continue

        listed = re.search(r'\["Options"\]\s*=\s*\{(.*?)\n\s*\}', block, re.S)
        entries.append(
            {
                "options": [
                    ", ".join(part.strip() for part in re.split(r"\\[nt]", o) if part.strip())
                    for o in re.findall(r'"((?:[^"\\]|\\.)*)"', listed.group(1) if listed else "")
                ],
                "act": int(num_fields.get("Act", 0)),
                "area_level": int(num_fields.get("AreaLevel", 0)),
                "description": desc,
                "area": area,
                "info": info,
                "stat": str_fields.get("Stat", ""),
                "has_options": '["Options"]' in block,
                "config_key": f"quest{desc}{area}{info}",
            }
        )
    return entries


def campaign_rewards() -> list[str]:
    """Permanent campaign rewards in the order the areas unlock, one line each, for authors of leveling guides."""
    return [
        f"{r['description']}, {r['area']} (area level {r['area_level']}): {r['info']} gives {r['stat'] or 'a choice of ' + ' OR '.join(r['options'])}"
        for r in sorted(load_quest_rewards(include_passive_points=True), key=lambda r: (r["area_level"], r["act"]))
    ]


def build_progression_config(
    profile_name: str,
    *,
    enemy_is_boss: str | None = None,
    extra_config: dict[str, Any] | None = None,
    pob2_src_dir: Path | None = None,
) -> dict[str, Any]:
    """Build PoB2 Config inputs enforcing exact campaign QuestRewards and resistance penalty."""
    key = (profile_name or "endgame").strip().lower()
    if key not in PROGRESSION_PROFILES:
        valid = ", ".join(sorted(PROGRESSION_PROFILES))
        raise ValueError(f"Unknown progression_profile '{profile_name}'. Valid profiles: {valid}")
    prof = PROGRESSION_PROFILES[key]
    max_act = int(prof["max_act"])
    max_area_lv = int(prof["max_area_level"])

    cfg: dict[str, Any] = {
        "resistancePenalty": int(prof["resistance_penalty"]),
        "enemyIsBoss": enemy_is_boss if enemy_is_boss is not None else prof["default_boss"],
    }

    for q in load_quest_rewards(pob2_src_dir):
        if q.get("stat"):
            unlocked = (q["act"] < max_act) or (q["act"] == max_act and q["area_level"] <= max_area_lv)
            cfg[q["config_key"]] = bool(unlocked)

    if extra_config:
        cfg.update(extra_config)
    return cfg


def campaign_state(level: int) -> tuple[str, dict[str, Any]]:
    """(profile name, resistance penalty and quest rewards) a character of this level normally has."""
    steps = ((10, "act1_early"), (16, "act1_end"), (26, "act2_trial1"), (32, "act2_end"), (45, "act3_end"), (64, "act4_end"))
    name = next((profile for top, profile in steps if level <= top), "endgame")
    cfg = build_progression_config(name)
    cfg.pop("enemyIsBoss")
    return name, cfg


_CONFIG_WORD_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_CONFIG_FILLER = frozenset({"condition", "multiplier", "use", "is", "active", "have", "has", "the", "in", "on", "recently", "enemy", "count", "stacks"})


def _config_type_problem(kind: str | None, value: Any) -> str | None:
    """What a PoB2 config input of this type needs instead of `value`, or None when it fits."""
    if kind == "check":
        return None if isinstance(value, bool) else "true or false"
    if kind in ("count", "countAllowZero", "integer", "float"):
        number = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if not number:
            return "a number"
        if kind != "float" and value != int(value):
            return "a whole number"
        if kind == "count" and value < 0:
            return "0 or more"
    return None


def check_config_inputs(config: dict[str, Any], options: list[dict[str, Any]]) -> list[str]:
    """Explain each config input PoB2 would silently ignore: unknown names, and values its lists do not offer."""
    known = {o["var"]: o for o in options}
    problems: list[str] = []
    for key, value in config.items():
        opt = known.get(key)
        if opt is None and key == "customMods":
            problems.append("'customMods' is not a config input here. Use set_custom_mods to add modifier text.")
        elif opt is None:
            words = {w.lower() for w in _CONFIG_WORD_RE.findall(key)}
            words = (words - _CONFIG_FILLER) or words
            scored = []
            for var, o in known.items():
                text = f"{' '.join(_CONFIG_WORD_RE.findall(var))} {o.get('label') or ''}".lower()
                shared = sum(1 for w in words if re.search(rf"\b{re.escape(w)}", text))
                close = difflib.SequenceMatcher(None, key.lower(), var.lower()).ratio()
                if shared or close >= 0.7:
                    scored.append((shared + close, var, (o.get("label") or "").rstrip(":")))
            best = [f"{var} ({label})" if label else var for _, var, label in sorted(scored, reverse=True)[:4]]
            problems.append(f"Unknown config input '{key}'." + (f" Did you mean: {', '.join(best)}?" if best else ""))
        # Python counts True as 1, but PoB2 would store it as a different kind of value.
        elif value is not None and opt.get("values") and not any(
            value == offered and isinstance(value, bool) == isinstance(offered, bool) for offered in opt["values"]
        ):
            problems.append(f"'{key}' does not accept {value!r}. Use one of: {', '.join(repr(v) for v in opt['values'])}.")
        elif value is not None and (wanted := _config_type_problem(opt.get("type"), value)):
            # Lua would take the text "false" as true, and drop text given for a number.
            problems.append(f"'{key}' does not accept {value!r}. Use {wanted}, or null to reset it.")
    return problems


def _summarize_scenario(stats: dict[str, Any], cfg_used: dict[str, Any]) -> dict[str, Any]:
    off = stats.get("offense", {})
    dfn = stats.get("defense", {})
    return {
        "main_skill_name": off.get("main_skill_name", ""),
        "stat_set_index": off.get("main_skill_stat_set_index", 1),
        "stat_set_label": off.get("main_skill_stat_set_label", ""),
        "available_stat_sets": off.get("available_stat_sets", []),
        "combined_dps": float(off.get("combined_dps", 0) or 0),
        "sustained_dps": float(off.get("combined_dps", 0) or 0),
        "total_dps": float(off.get("total_dps", 0) or 0),
        "total_dot_dps": float(off.get("total_dot_dps", 0) or 0),
        "full_dps": float(off.get("full_dps", 0) or 0),
        "full_dps_breakdown": off.get("full_dps_breakdown", []),
        "average_damage": float(off.get("average_damage", 0) or 0),
        **({"shows_average_damage": off["shows_average_damage"]} if "shows_average_damage" in off else {}),
        "speed": float(off.get("speed", 0) or 0),
        "crit_chance": float(off.get("crit_chance", 0) or 0),
        "crit_multiplier": float(off.get("crit_multiplier", 0) or 0),
        "hit_chance": float(off.get("hit_chance", 0) or 0),
        "mana_cost": float(off.get("mana_cost", 0) or 0),
        "enemy_is_boss": cfg_used.get("enemyIsBoss", "None"),
        "defense": {
            "life": float(dfn.get("life", 0) or 0),
            "energy_shield": float(dfn.get("energy_shield", 0) or 0),
            "evasion": float(dfn.get("evasion", 0) or 0),
            "spirit": float(dfn.get("spirit", 0) or 0),
            "spirit_unreserved": float(dfn.get("spirit_unreserved", 0) or 0),
            "phys_max_hit": float(dfn.get("phys_max_hit", 0) or 0),
            "fire_max_hit": float(dfn.get("fire_max_hit", 0) or 0),
            "cold_max_hit": float(dfn.get("cold_max_hit", 0) or 0),
            "lightning_max_hit": float(dfn.get("lightning_max_hit", 0) or 0),
            "chaos_max_hit": float(dfn.get("chaos_max_hit", 0) or 0),
            "fire_res": float(dfn.get("fire_res", 0) or 0),
            "cold_res": float(dfn.get("cold_res", 0) or 0),
            "lightning_res": float(dfn.get("lightning_res", 0) or 0),
            "chaos_res": float(dfn.get("chaos_res", 0) or 0),
        },
        "config_used": {
            "enemyIsBoss": cfg_used.get("enemyIsBoss"),
            "resistancePenalty": cfg_used.get("resistancePenalty"),
            "conditionFullLife": cfg_used.get("conditionFullLife"),
            "conditionCritRecently": cfg_used.get("conditionCritRecently"),
            "conditionEnemyBlinded": cfg_used.get("conditionEnemyBlinded"),
        },
    }


def _find_matching_stat_set(avail: list[dict[str, Any]], selector: int | str) -> int | None:
    if isinstance(selector, int) and not isinstance(selector, bool):
        for entry in avail:
            if int(entry.get("index", 0)) == selector:
                return selector
        return None
    q = str(selector).strip().lower()
    if q.isdigit():
        idx = int(q)
        for entry in avail:
            if int(entry.get("index", 0)) == idx:
                return idx
    for entry in avail:
        if str(entry.get("label", "")).strip().lower() == q:
            return int(entry["index"])
    return None


def evaluate_build_scenarios(
    client: PoB2Client,
    build_id: str,
    *,
    progression_profile: str = "endgame",
    mapping_config: dict[str, Any] | None = None,
    boss_config: dict[str, Any] | None = None,
    ambush_stat_set: int | str | None = "Ambushing",
) -> dict[str, Any]:
    """Evaluate a live PoB2 build across Mapping, Boss Sustained, and Ambush/secondary stat sets on an isolated clone."""
    key = (progression_profile or "endgame").strip().lower()
    if key not in PROGRESSION_PROFILES:
        valid = ", ".join(sorted(PROGRESSION_PROFILES))
        raise ValueError(f"Unknown progression_profile '{progression_profile}'. Valid profiles: {valid}")
    prof = PROGRESSION_PROFILES[key]

    tmp_id = f"{build_id}_scen_{uuid.uuid4().hex[:8]}"
    client.call("clone_build", source_build_id=build_id, new_build_id=tmp_id)
    try:
        # 1. Mapping scenario
        map_cfg = build_progression_config(key, enemy_is_boss="None", extra_config=mapping_config)
        map_stats = client.call("set_config", build_id=tmp_id, config=map_cfg)["stats"]
        scenarios: dict[str, Any] = {
            "mapping": _summarize_scenario(map_stats, map_cfg),
        }

        # 2. Boss Sustained scenario (strips full-life conditional assumptions unless caller overrides)
        boss_extra: dict[str, Any] = {"conditionFullLife": False}
        if boss_config:
            boss_extra.update(boss_config)
        boss_cfg = build_progression_config(key, enemy_is_boss=prof["boss_eval"], extra_config=boss_extra)
        boss_stats = client.call("set_config", build_id=tmp_id, config=boss_cfg)["stats"]
        scenarios["boss_sustained"] = _summarize_scenario(boss_stats, boss_cfg)

        # 3. Optional secondary/Ambush stat-set evaluation on main socket group under Boss config
        off = boss_stats.get("offense", {})
        avail = list(off.get("available_stat_sets") or [])
        cur_ss = int(off.get("main_skill_stat_set_index", 1) or 1)
        if ambush_stat_set is not None and avail:
            target_ss = _find_matching_stat_set(avail, ambush_stat_set)
            if target_ss is not None and target_ss != cur_ss:
                skills = boss_stats.get("skills") or []
                main_grp = next((g for g in skills if g.get("is_main")), skills[0] if skills else None)
                if main_grp and main_grp.get("gems"):
                    gems_payload = []
                    active_assigned = False
                    for g in main_grp["gems"]:
                        gd: dict[str, Any] = {
                            "name": g.get("name"),
                            "gem_id": g.get("gem_id"),
                            "level": g.get("level", 1),
                            "quality": g.get("quality", 0),
                            "count": g.get("count", 1),
                            "enabled": g.get("enabled", True),
                        }
                        if not g.get("support") and not active_assigned:
                            gd["stat_set_index"] = target_ss
                            active_assigned = True
                        gems_payload.append(gd)
                    amb_res = client.call(
                        "set_skill_group",
                        build_id=tmp_id,
                        group_index=int(main_grp["index"]),
                        label=main_grp.get("label", ""),
                        slot=main_grp.get("slot"),
                        include_in_full_dps=bool(main_grp.get("include_in_full_dps", False)),
                        set_as_main=True,
                        main_active_skill=int(main_grp.get("main_active_skill", 1) or 1),
                        gems=gems_payload,
                    )
                    amb_sum = _summarize_scenario(amb_res["stats"], boss_cfg)
                    scenarios["ambush_burst"] = {
                        "main_skill_name": amb_sum["main_skill_name"],
                        "stat_set_index": amb_sum["stat_set_index"],
                        "stat_set_label": amb_sum["stat_set_label"],
                        "combined_dps": amb_sum["combined_dps"],
                        "average_damage": amb_sum["average_damage"],
                        "speed": amb_sum["speed"],
                        "crit_chance": amb_sum["crit_chance"],
                        "hit_chance": amb_sum["hit_chance"],
                        "enemy_is_boss": amb_sum["enemy_is_boss"],
                    }

        return {
            "build_id": build_id,
            "progression_profile": key,
            "expected_quest_spirit": prof["expected_quest_spirit"],
            "scenarios": scenarios,
            "inferred_base_flags": boss_stats.get("inferred_base_flags", []),
            "boss_stats": boss_stats,
        }
    finally:
        try:
            client.call("delete_session", build_id=tmp_id)
        except Exception:
            pass
