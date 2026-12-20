"""What one main skill and the character bring to a timed fight, measured in PoB2 for one kind of enemy.

``measure_profile`` reads a disposable copy of a build and returns flat numbers a fight simulation can step through:
damage per completed use, action time, costs, pools, regeneration, leech, the Life and Mana flasks and at most one
curse cast by hand. Everything that PoB2 would otherwise keep switched on for the whole fight is either taken out of
the copy (flasks and charms, the manual curse), reported as an assumption (persistent buffs, charges, config inputs),
or refused with a ValueError when the profile cannot describe it. The build it is given is never changed.
"""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

# The PoB2 "Is the enemy a Boss?" setting for each enemy kind. A normal monster is PoB2's "No".
ENEMY_SETTINGS = {"Normal": "None", "Boss": "Boss", "Pinnacle": "Pinnacle", "Uber": "Uber"}
# The base enemy defences a scenario may set for an actual campaign target, with their PoB2 Configuration inputs.
ENEMY_DEFENCE_INPUTS = {"armour": "enemyArmour", "evasion": "enemyEvasion", "fire_resist": "enemyFireResist",
                        "cold_resist": "enemyColdResist", "lightning_resist": "enemyLightningResist",
                        "chaos_resist": "enemyChaosResist"}

_REL = 1e-3  # a relative change smaller than this is measurement noise
_SMALL_PART = 0.01  # an unmodelled damage part below this share of the hit is left out with a warning
# Charges whose count PoB2 sets from a "Do you use ... Charges?" input or a minimum, so they act as a kept-up buff.
_KEPT_CHARGES = ("Power", "Frenzy", "Endurance", "Siphoning", "Challenger", "Blitz", "Absorption", "Affliction",
                 "Brutal", "Spirit")
# Config inputs that describe the campaign or the enemy rather than a buff the character has to keep up.
_SETTING_PREFIXES = ("quest", "enemy", "bandit", "pantheon")
_SETTING_NAMES = {"resistancePenalty", "monsterPower"}
_RAMP_LIMIT = 60  # matches the maximum channel length supported by the scenario
_DEFENCE_KEYS = ("life_unreserved", "mana_unreserved", "energy_shield", "ward", "ward_regen", "ward_bypass",
                 "es_recovery_cap", "es_recharge_rate", "es_recharge_delay",
                 "net_mana_regen", "net_life_regen",
                 "mana_leech_rate", "life_leech_rate", "phys_max_hit", "block_chance")


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _changed(a: Any, b: Any) -> bool:
    x, y = _num(a) or 0.0, _num(b) or 0.0
    return abs(x - y) > _REL * max(abs(x), abs(y), 1.0)


def _pct(a: float, b: float) -> str:
    return f"{(b / a - 1) * 100:+.1f}%" if a else f"{a:g} -> {b:g}"


def _group_name(group: dict[str, Any]) -> str:
    gems = group.get("gems") or []
    return (gems[0].get("name") if gems else None) or group.get("label") or f"group {group.get('index')}"


def _config_inputs(xml_text: str) -> tuple[dict[str, str], list[str]]:
    """Non-empty Config inputs of the active config set and enabled custom modifier lines, from the exported XML."""
    root = ET.fromstring(xml_text)
    config = root.find("Config")
    if config is None:
        return {}, []
    active = config.get("activeConfigSet")
    sets = config.findall("ConfigSet") or [config]
    cfg_set = next((s for s in sets if s.get("id") == active), sets[0])
    inputs: dict[str, str] = {}
    for el in cfg_set.findall("Input"):
        name = el.get("name")
        value = el.get("boolean") or el.get("number") or el.get("string")
        if name and value is not None:
            inputs[name] = value
    custom: list[str] = []
    for block in cfg_set.iter("CustomModifierBlock"):
        if block.get("enabled", "true") != "false":
            text = "\n".join(t for t in block.itertext())
            custom.extend(line.strip() for line in text.splitlines() if line.strip())
    return inputs, custom


def _active_input(value: str) -> bool:
    if value in ("false", "0", ""):
        return False
    n = _num(value)
    return n is None or n != 0


def _check_rows(rows: list[dict[str, Any]], what: str) -> None:
    bad = [r for r in rows if not r.get("matches", True)]
    if bad:
        names = ", ".join(f"{r.get('skill')} set {r.get('stat_set_index')}" for r in bad)
        raise ValueError(f"PoB2 did not switch to {names} while reading {what}, so those numbers are not measurements of that skill.")


CROSSBOW_COST_REASON = ("PoB2 reads 0 mana per shot because it copies the cost from the shot's Load skill, which lists none, "
                        "while the shot's own level data lists a Mana cost, so the cost per use is not measured")


def crossbow_cost_unmeasured(row: dict[str, Any]) -> bool:
    """PoB2's 0 mana for this skill row is the Load skill's missing cost, not a measurement (see crossbow_mana_unknown)."""
    from poe2_mcp.rotation_cost import crossbow_mana_unknown

    name = str(row.get("measured_skill") or row.get("skill") or "")
    return crossbow_mana_unknown(name, _num(row.get("mana_cost")) or 0.0)


def _refuse_main(row: dict[str, Any], stats: dict[str, Any]) -> None:
    """ValueError for main skills one timed use per press cannot describe."""
    off = stats.get("offense") or {}
    skill = row.get("skill") or off.get("main_skill_name") or "The main skill"
    pulse = skill == "Resonating Shield" and row.get("channelled")
    fuel = skill == "Incinerate" and row.get("channelled") and bool(row.get("channel_fuel"))
    per_second = any((_num(off.get(f"{pool}_cost_while_channelling")) or 0) > 0 for pool in ("mana", "life"))
    crossbow = (_num(row.get("reload_time")) or 0) > 0
    reasons = []
    if crossbow and not row.get("mana_cost"):
        from poe2_mcp.rotation_cost import crossbow_skills

        if not crossbow_skills([row.get("measured_skill") or skill]):
            reasons.append("it reloads and its zero mana cost could not be verified against the local shot data")
    if off.get("minion") or row.get("minion"):
        reasons.append("its damage is dealt by minions")
    channel_text = ("it is channelled, paying per second instead of per use" if per_second or not crossbow else
                    "it is channelled to charge each shot before it fires, and a charged release is not verified as one timed use")
    for flag, text in (("totem", "it is used by totems"), ("trap", "it is thrown as traps"), ("mine", "it is placed as mines"),
                       ("triggered", "it is triggered by something else, not used by pressing it"),
                       ("channelled", channel_text),
                       ("shows_average", "PoB2 shows average damage per use and the repeated damage pattern is unverified")):
        if flag == "shows_average" and skill == "Viper Strike":
            continue  # The separate hand readings and action clock are checked in _stab_parts.
        if row.get(flag) and not (pulse and flag == "channelled") and not (fuel and flag in ("channelled", "shows_average")):
            reasons.append(text)
    if off.get("totems_allowed") and "it is used by totems" not in reasons:
        reasons.append("it is used by totems")
    if off.get("trap_cooldown") and "it is thrown as traps" not in reasons:
        reasons.append("it is thrown as traps")
    for limit in off.get("usage_limits") or []:
        reasons.append(f"{limit.get('support')} limits when it can be used ({limit.get('kind')}), which PoB2 ignores")
    if (off.get("charged_in_stages") or {}).get("modelled") is not None:
        reasons.append("it is held to build stages before it hits")
    if pulse:
        if row.get("mana_cost") or row.get("life_cost") or _changed(row.get("action_time"), 1 / (_num(row.get("uses_per_second")) or 1)):
            reasons.append("the cost or timing of shield pulses is ambiguous")
    elif fuel:
        if (_num(row.get("mana_cost")) or 0) > 0 and not (_num(off.get("mana_cost_while_channelling")) or 0) > 0:
            reasons.append("PoB2 gives Incinerate a cost per use but none per second, so its channel cost is ambiguous")
        if (_num(off.get("life_cost_while_channelling")) or 0) > 0 or (_num(row.get("life_cost")) or 0) > 0:
            reasons.append("it costs life while channelling")
    elif (_num(off.get("mana_cost_while_channelling")) or 0) > 0 or (_num(off.get("life_cost_while_channelling")) or 0) > 0:
        reasons.append("it costs mana or life per second")
    if row.get("channelled") and crossbow_cost_unmeasured(row) and not per_second:
        reasons.append(CROSSBOW_COST_REASON)
    if (_num(row.get("es_cost")) or _num(off.get("es_cost")) or 0) > 0:
        reasons.append("it costs energy shield, which the profile has no field for")
    if off.get("first_hit_only") and skill != "Viper Strike":
        reasons.append("the build has conditional first-hit passives whose effect must be separated from repeated hits")
    uptime = _num(row.get("time_hitting", off.get("time_hitting", 1)))
    if uptime is None or uptime < 1 - 1e-9:
        reasons.append("its hits are spread over a duration limited by a cooldown")
    if reasons:
        raise ValueError(f"{skill} cannot be profiled as one timed use per press: " + "; ".join(dict.fromkeys(reasons)) + ".")


_SWORD_SLASH_IDS = ("Melee1HSwordPlayer", "Melee2HSwordPlayer", "MeleeSwordShieldPlayer", "MeleeSwordSwordPlayer")
_SWORD_SLASH_SETS = ["Strike", "Shockwave", "Blood Wave", "Sand Disk"]
_PARRY_IDS = frozenset({"ParryPlayer", "ParryDaggerPlayer", "ParrySwordPlayer", "ParrySwordTwoHandPlayer"})
_BLOODIED_BLADE_ID = "ChannelledBloodiedBladePlayer"
_BLOODIED_BLADE_SETS = {"Strikes", "Explosion"}
BLOODIED_BLADE_OMITTED = ("Bloodied Blade's gem describes two slashing Strikes per use, and an extra main hand Hit when "
                          "dual wielding, but the profile counts PoB2's one averaged hit per use, which likely "
                          "undercounts. Set bloodied_blade_contacts to test how many Strikes connect per tap.")


def _close(a: Any, b: Any, rel: float = 1e-6) -> bool:
    x, y = _num(a), _num(b)
    return x is not None and y is not None and abs(x - y) <= rel * max(abs(x), abs(y)) + 1e-12


def _hand_mean(row: dict[str, Any], what: str) -> float:
    """PoB2's damage per use as the mean of its hands' AverageDamage (accuracy included), refusing anything else."""
    hands = row.get("hands")
    if not isinstance(hands, list) or not 1 <= len(hands) <= 2 or [h.get("hand") for h in hands] not in (
            ["MainHand"], ["MainHand", "OffHand"]):
        raise ValueError(f"PoB2 gives {what} no clear main hand and off hand readings.")
    if row.get("double_hits"):
        raise ValueError(f"PoB2 combines or doubles {what}'s hits when dual wielding, so one hit per use is not its reading.")
    damage = [_num(h.get("average_damage")) for h in hands]
    if any(d is None or d <= 0 for d in damage):
        raise ValueError(f"PoB2 gives {what} no positive damage for each hand.")
    mean = sum(damage) / len(damage)
    if not _close(_per_use(row), mean):
        raise ValueError(f"PoB2's damage per use of {what} ({_per_use(row):.6g}) is not the mean of its hands "
                         f"({mean:.6g}), so how its hits combine is unverified.")
    return mean


def _sword_slash_strike(main_rows: list[dict[str, Any]], group: dict[str, Any]) -> dict[str, Any]:
    """The selected plain Strike of PoB2's weapon-granted Sword Slash, after checking every identity it can.

    Sword Slash's other stat sets are stance variants (Ready, Blood, Sand) that the selected Strike does not use, so
    only the selected row is held to the main-skill guards. Anything that is not a plain, unsupported Strike is refused.
    """
    labels = [r.get("stat_set_label") for r in main_rows]
    ids = {r.get("skill_id") for r in main_rows}
    current = [r for r in main_rows if r.get("current")]
    gems = [g for g in group.get("gems") or [] if g.get("enabled", True)]
    if (labels != _SWORD_SLASH_SETS or len(ids) != 1 or not ids <= set(_SWORD_SLASH_IDS)
            or [r.get("stat_set_index") for r in main_rows] != [1, 2, 3, 4]
            or any(r.get("group_source") != "Default Attack" or r.get("measured_skill") != "Sword Slash"
                   for r in main_rows)
            or not group.get("granted") or len(gems) != 1 or gems[0].get("name") != "Sword Slash"
            or gems[0].get("support") or len(current) != 1):
        raise ValueError("Sword Slash is profiled only as PoB2's own weapon-granted default attack with its four known "
                         "stat sets (Strike, Shockwave, Blood Wave, Sand Disk); this one does not match ("
                         + ", ".join(map(str, labels)) + ").")
    row = current[0]
    if row.get("stat_set_label") != "Strike":
        raise ValueError(f"Sword Slash is selected as {row.get('stat_set_label')}, a stance variant whose pattern is "
                         "unverified. Select its plain Strike on a copy to profile it.")
    if row.get("support_count") != 0:
        raise ValueError("Sword Slash has supports applied to it, whose conditions are not tracked.")
    if row.get("repeats") != 1:
        raise ValueError("Sword Slash repeats, which one hit per use cannot describe.")
    _hand_mean(row, "Sword Slash")
    return row


def _is_parry(group: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    """Whether PoB2 identifies this weapon-granted group as its own Parry and nothing else."""
    gems = [g for g in group.get("gems") or [] if g.get("enabled", True)]
    if len(gems) != 1 or gems[0].get("support") or gems[0].get("name") != "Parry":
        return False
    ident = gems[0].get("granted_effect_id")
    return (ident in _PARRY_IDS and bool(group.get("granted")) and len(rows) == 1
            and all(r.get("skill") == "Parry" and r.get("measured_skill") == "Parry" and r.get("skill_id") == ident
                    and r.get("group_source") == "Default Attack" and r.get("stat_set_label") == "Parry"
                    for r in rows))


def _bloodied_blade(parts: dict[str, Any], main_rows: list[dict[str, Any]], contacts: int, *,
                    simple: bool) -> dict[str, Any]:
    """Expected connected Strikes per tap of uncharged Bloodied Blade, each worth PoB2's averaged hit per use.

    This is a scenario hypothesis: PoB2 reads one hit per use. Only a clean direct hit is accepted, with no leech, gain
    on hit, supports, repeats, damage over time or charges, and with equal hands when dual wielding.
    """
    row = parts["hit_row"]
    labels = {r.get("stat_set_label") for r in main_rows}
    if (row.get("skill") != "Bloodied Blade" or row.get("measured_skill") != "Bloodied Blade"
            or row.get("skill_id") != _BLOODIED_BLADE_ID or row.get("stat_set_label") != "Strikes"
            or not row.get("current") or not labels <= _BLOODIED_BLADE_SETS
            or any(r.get("skill_id") != _BLOODIED_BLADE_ID for r in main_rows)):
        raise ValueError("bloodied_blade_contacts needs PoB2's Bloodied Blade (ChannelledBloodiedBladePlayer) with its "
                         "Strikes stat set selected; got " + ", ".join(sorted(map(str, labels))) + ".")
    reasons = []
    if not simple or parts.get("dot_row"):
        reasons.append("it is profiled with a curse, Sigil of Power, channel, poison or debuff")
    for flag, text in (("channelled", "it is channelled"), ("triggered", "it is triggered"),
                       ("shows_average", "PoB2 shows average damage over a pattern")):
        if row.get(flag):
            reasons.append(text)
    if row.get("support_count") != 0:
        reasons.append("supports are applied to it")
    if row.get("repeats") != 1:
        reasons.append("it repeats")
    if (_num(row.get("cooldown")) or 0) > 0 or (_num(row.get("stored_uses")) or 0) > 1:
        reasons.append("it has a cooldown or stored uses")
    for key, text in (("dot_dps", "it deals damage over time"), ("impale_dps", "it Impales"),
                      ("es_cost", "it costs energy shield")):
        if (_num(row.get(key)) or 0) != 0:
            reasons.append(text)
    for pool in ("mana", "life"):
        if _num(row.get(f"{pool}_leech_rate")) != 0:
            reasons.append(f"it leeches {pool}, which would be counted per contact")
    if row.get("time_hitting") != 1:
        reasons.append("its hits are limited over time")
    if any((_num((row.get("charges") or {}).get(k)) or 0) > 0 for k in _KEPT_CHARGES):
        reasons.append("PoB2 counts charges for it, so it is not the uncharged use")
    hands = row.get("hands") or []
    for h in hands:
        for key in ("mana_on_hit", "life_on_hit", "es_on_hit"):
            if _num(h.get(key)) != 0:
                reasons.append(f"it gains {key.replace('_on_hit', '').replace('es', 'energy shield')} on hit")
    if reasons:
        raise ValueError("bloodied_blade_contacts needs a clean direct hit: " + "; ".join(dict.fromkeys(reasons)) + ".")
    per_contact = _hand_mean(row, "Bloodied Blade")
    dual = len(hands) == 2
    if dual and not (_close(hands[0].get("average_damage"), hands[1].get("average_damage"))
                     and _close(hands[0].get("speed"), hands[1].get("speed"))):
        raise ValueError("bloodied_blade_contacts needs equal main hand and off hand damage and speed when dual "
                         "wielding, so no hand order has to be assumed.")
    if not _close(per_contact, parts["hit"]):
        raise ValueError("Bloodied Blade's profiled hit is not PoB2's averaged hit per use.")
    limit = 3 if dual else 2
    if contacts > limit:
        raise ValueError(f"bloodied_blade_contacts is at most {limit} {'when dual wielding' if dual else 'with one sword'}"
                         f"; got {contacts}.")
    return {"contacts": contacts, "dual_wielding": dual, "hit_per_contact": per_contact,
            "hit_per_press": per_contact * contacts, "pob2_hit_per_use": _per_use(row),
            "hands": [{k: h.get(k) for k in ("hand", "average_damage", "hit_chance", "speed")} for h in hands],
            "action_seconds": parts["action_seconds"], "mana_cost": parts["mana_cost"],
            "life_cost": parts["life_cost"], "stat_set_label": "Strikes", "skill_id": _BLOODIED_BLADE_ID}


def _per_use(row: dict[str, Any]) -> float:
    speed = _num(row.get("uses_per_second"))
    hit_dps = _num(row.get("hit_dps"))
    if not speed or speed <= 0 or hit_dps is None:
        raise ValueError(f"PoB2 gives {row.get('skill')} ({row.get('stat_set_label')}) no use rate, so damage per use is unknown.")
    return hit_dps / speed


def _stab_readings(client: Any, work: str) -> dict:
    hits = client.call("skill_hits", build_id=work)
    # ModParser uses an inclusive upper threshold of 1 for "not Poisoned".
    # Probe above it to disable first-only modifiers from all sources, including
    # items. Ignore PoB's aggregate stack DPS in both passes.
    client.call("set_config", build_id=work,
                config={"conditionEnemyPoisoned": True, "multiplierPoisonOnEnemy": 2})
    repeated = client.call("skill_hits", build_id=work)
    if (repeated.get("skill"), repeated.get("stat_set_index")) != ("Viper Strike", hits.get("stat_set_index")):
        raise ValueError("The poisoned target changed Viper Strike's active skill or stat set.")
    if not hits.get("stab") or not repeated.get("stab"):
        raise ValueError("Missing Viper Strike measurements for the clean or poisoned target.")
    return {**hits, "stab": {"first": hits["stab"], "subsequent": repeated["stab"]}}


def _stab_parts(row: dict, hits: dict, warnings: list[str]) -> dict:
    """One direct stab. PoB2's sustained poison DPS already includes multiple rolls and stacks."""
    data = hits.get("stab") or {}
    first, later = data.get("first") or {}, data.get("subsequent") or {}
    hands = first.get("hands") or []
    if (hits.get("skill") != "Viper Strike" or hits.get("stat_set_index") != row.get("stat_set_index")
            or not row.get("current") or [h.get("name") for h in hands] not in
            (["MainHand"], ["MainHand", "OffHand"]) or (len(hands) == 2 and not hits.get("hits_with_both"))):
        raise ValueError("Viper Strike needs a measured direct stab with one or two simultaneous hand hits.")

    def read(item, key, *, minimum=0.0, maximum=math.inf):
        value = _num(item.get(key))
        if value is None or not minimum <= value <= maximum:
            raise ValueError(f"Missing or invalid Viper Strike measurement for {key}.")
        return value

    if any((_num((row.get("charges") or {}).get(name)) or 0) > 0 for name in _KEPT_CHARGES):
        raise ValueError("Charged Viper Strike attacks cannot be maintained by the stab model.")
    if row.get("impale_dps") or hits.get("deals_no_chaos"):
        raise ValueError("Viper Strike needs a poison source without a separate Impale contribution.")
    seconds = read(first, "duration", minimum=.01)
    limit = read(first, "limit", minimum=1, maximum=8)
    action = read(row, "action_time", minimum=.01)
    if not limit.is_integer() or _changed(action * read(row, "uses_per_second"), 1):
        raise ValueError("Viper Strike needs an integer stack limit and a consistent attack time.")
    later_hands = later.get("hands") or []

    def same_hand(a, b):
        if a.keys() != b.keys():
            return False
        for key, value in a.items():
            if key == "hand_magnitude":
                continue  # Verified against each pass separately.
            if isinstance(value, float):
                other = _num(b[key])
                if other is None or not math.isclose(value, other, rel_tol=1e-8, abs_tol=1e-10):
                    return False
            elif value != b[key]:
                return False
        return True

    if len(later_hands) != len(hands) or not all(map(same_hand, hands, later_hands)):
        raise ValueError("First-hit passives also change Viper Strike's weapon damage or chances.")
    scales = []
    for state in (first, later):
        if any(_changed(read(h, "hand_magnitude"), read(state, "magnitude")) for h in state["hands"]):
            raise ValueError("Viper Strike poison magnitude differs between the hands.")
        if (state.get("ground") or _changed(read(state, "duration"), seconds)
                or read(state, "limit") != limit or _changed(read(state, "rate") * action, 1)):
            raise ValueError("Viper Strike has variable timing, stack limits or additional ground damage.")
        poison = read(state, "poison", minimum=1e-9)
        residual = abs(read(state, "total") - poison)
        if residual > _SMALL_PART * poison:
            raise ValueError("Other damage over time contributes to Viper Strike and cannot be treated as poison.")
        if residual:
            warnings.append("Non-poison damage over time below 1% of poison DPS is omitted.")
        # The final hand's native single application includes faster damage, duration,
        # magnitude and ailment effect. Use its pre-mitigation source to remove the roll.
        scale = read(state, "application", minimum=1e-9) / seconds / read(hands[-1], "source", minimum=1e-9)
        reference = read(state, "base") * read(state, "magnitude") * read(hands[-1], "rate_mod") * read(hands[-1], "effect_mod")
        if not math.isclose(scale, reference, rel_tol=1e-5):
            raise ValueError("Viper Strike's native poison application has an unexplained damage modifier.")
        scales.append(scale * read(state, "taken", minimum=1e-9))

    attacks = []
    for hand in hands:
        crit = read(hand, "crit_chance", maximum=100) / 100
        chance = read(hand, "poison_hit", maximum=100)
        if chance != read(hand, "poison_crit", maximum=100) or not hand.get("can_crit"):
            raise ValueError("Viper Strike requires the same poison chance on normal and critical hits.")
        roll = {k: read(hand, k) for k in ("low", "high", "crit_low", "crit_high")}
        source = read(hand, "source", minimum=1e-9)
        expected = ((roll["low"] + roll["high"]) * (1 - crit) + (roll["crit_low"] + roll["crit_high"]) * crit) / 2
        if (not math.isclose(expected, source, rel_tol=1e-5)
                or any(_changed(roll[k], read(hand, "poison_" + k)) for k in ("low", "high"))
                or any(_changed(read(hand, k), hands[-1][k]) for k in ("rate_mod", "effect_mod"))):
            raise ValueError("The hand-specific poison sources or modifiers cannot be reconciled with PoB2.")
        attacks.append(dict(hit=read(hand, "hit"), hit_chance=read(hand, "hit_chance", maximum=100) / 100,
                            mana_on_hit=read(hand, "mana_on_hit"), life_on_hit=read(hand, "life_on_hit"),
                            poison_chance=chance / 100, first_dps=source * scales[0], repeat_dps=source * scales[1],
                            roll={**roll, "crit_chance": crit}))
    hit = sum(h["hit"] * h["hit_chance"] for h in attacks)
    if not hit or _changed(hit, _per_use(row)) or _changed(read(first, "total"), read(row, "dot_dps")):
        raise ValueError("The Viper Strike hand readings disagree with the main skill's hit or damage over time.")
    leech = {key: read(first, key) for key in ("mana_leech", "life_leech")}
    if any(_changed(value, read(later, key)) for key, value in leech.items()):
        raise ValueError("Poisoning the target changes Viper Strike's leech.")
    return dict(hit=hit, hit_row=row, dot_row=None, dot_dps=None, dot_seconds=None, action_seconds=action,
                leech=leech,
                cooldown=row.get("cooldown"), mana_cost=read(row, "mana_cost"), life_cost=read(row, "life_cost"),
                poison=dict(seconds=seconds, limit=int(limit), hands=attacks))


def _recent_poison_durations(client: Any, work: str, baseline: dict, stats: dict) -> list[float] | None:
    """Measure Escalating Toxins without importing sustained stack DPS into one poison."""
    # Both the first poison on a new enemy and later poisons can have player history.
    # The "Recently" counter belongs to the attacker, not the target.
    def sample(count):
        state = client.call("set_config", build_id=work, config={
            "multiplierPoisonAppliedRecently": count,
            "conditionEnemyPoisoned": False, "multiplierPoisonOnEnemy": 0,
        })["stats"]
        for group, keys in (("defense", _DEFENCE_KEYS), ("offense", ("mana_cost", "life_cost", "cooldown"))):
            if any(_changed(state[group].get(k), stats[group].get(k)) for k in keys):
                raise ValueError("Recent poisons change resources, defences or cooldowns outside the duration model.")
        hits = _stab_readings(client, work)
        if hits.get("stat_set_index") != baseline.get("stat_set_index"):
            raise ValueError("Recent poisons changed the Viper Strike stat set.")
        durations = []
        for name in ("first", "subsequent"):
            original = baseline["stab"][name]
            current = hits["stab"][name]
            duration = _num(current.get("duration"))
            if duration is None or duration < .01:
                raise ValueError("PoB2 returned no valid recent poison duration.")
            durations.append(duration)
            # The application total scales with duration. Its rate per second must
            # stay constant, as must the weapons, hit chances, attack speed and leech.
            variable = {"application", "duration", "total", "poison"}
            if (any(current.get(k) != v for k, v in original.items() if k not in variable)
                    or not math.isclose((_num(current.get("application")) or 0) / duration,
                                        original["application"] / original["duration"], rel_tol=1e-6)):
                raise ValueError("Recent poisons change more than Viper Strike's poison duration.")
            poison = _num(current.get("poison"))
            total = _num(current.get("total"))
            if not poison or poison < 0 or total is None or abs(total - poison) > _SMALL_PART * poison:
                raise ValueError("Cannot isolate poison from other damage at this recent poison count.")
        if not math.isclose(*durations, rel_tol=1e-6):
            raise ValueError("Recent poison duration differs between clean and poisoned targets.")
        return durations[0]

    start = baseline["stab"]["first"]["duration"]
    # The vendored per-poison duration multiplier is linear with a cap at 10.
    # Probe past the cap too, so an uncapped modifier cannot silently use this table.
    table = [start, *(sample(n) for n in range(1, 11))]
    if not math.isclose(table[-1], sample(11), rel_tol=1e-6):
        raise ValueError("Poison duration keeps changing above ten recent applications.")
    if all(math.isclose(start, seconds, rel_tol=1e-6) for seconds in table):
        return None
    return table


def _main_parts(rows: list[dict[str, Any]], skill: str, warnings: list[str]) -> dict[str, Any]:
    """Hit and debuff of one use of the main skill, each from one stat set so nothing is counted twice."""
    main = [r for r in rows if r.get("role") == "main"]
    if not main:
        raise ValueError(f"PoB2 returned no measurement for {skill}.")
    current = next((r for r in main if r.get("current")), main[0])
    hit_row = dot_row = None
    if skill == "Essence Drain":
        hit_row = next((r for r in main if (_num(r.get("hit_dps")) or 0) > 0), None)
        dot_row = next((r for r in main if (_num(r.get("dot_dps")) or 0) > 0 and (_num(r.get("duration")) or 0) > 0), None)
        if not hit_row or not dot_row or hit_row is dot_row:
            raise ValueError("Essence Drain needs both its hit and its debuff measured in separate stat sets; PoB2 gave "
                             + ", ".join(f"{r.get('stat_set_label')}: hit {r.get('hit_dps')}, debuff {r.get('dot_dps')}" for r in main) + ".")
        if (_num(hit_row.get("dot_dps")) or 0) > _SMALL_PART * (_num(dot_row.get("dot_dps")) or 0) or (_num(dot_row.get("hit_dps")) or 0) > 0:
            raise ValueError("Essence Drain's hit and debuff stat sets overlap, so taking one part from each could count damage twice.")
        if _changed(hit_row.get("action_time"), dot_row.get("action_time")):
            raise ValueError("Essence Drain's stat sets disagree on its cast time.")
    elif skill == "Falling Thunder":
        hit_row = next((r for r in main if str(r.get("stat_set_label") or "").lower() == "melee"), None)
        if not hit_row:
            raise ValueError("Falling Thunder has no Melee stat set in PoB2, so the uncharged melee hit cannot be read.")
        charges = hit_row.get("charges") or {}
        used = {k: charges.get(k) for k in ("Power", "Absorption") if (_num(charges.get(k)) or 0) > 0}
        if used:
            raise ValueError(f"Falling Thunder's melee hit was measured with {used} charges, so it is not the uncharged hit.")
        others = [r.get("stat_set_label") for r in main if r is not hit_row]
        if others:
            warnings.append(f"Falling Thunder: only the uncharged Melee hit is profiled; {', '.join(map(str, others))} "
                            "(released by spending Power Charges) is left out.")
    else:
        hit_row = current
        others = [r.get("stat_set_label") for r in main if r is not current]
        if others:
            warnings.append(f"{skill}: only the shown stat set ({current.get('stat_set_label')}) is profiled; "
                            f"{', '.join(map(str, others))} may be an alternative mode or hit other targets, so it is left out.")
    for component in (hit_row, dot_row):
        if component is None:
            continue
        if (_num(component.get("time_hitting", 1)) or 0) < 1 - 1e-9:
            raise ValueError("The measured stat set has limited hit uptime.")
        charges = component.get("charges") or {}
        if any((_num(charges.get(name)) or 0) > 0 for name in _KEPT_CHARGES):
            raise ValueError("PoB2 still counts charges after disabling configured charges. "
                             "Cannot verify a repeatable uncharged action.")
    hit = _per_use(hit_row)
    if hit_row is not dot_row:
        stray = _num(hit_row.get("dot_dps")) or 0
        hit_dps = _num(hit_row.get("hit_dps")) or 0
        if stray > _SMALL_PART * hit_dps:
            raise ValueError(f"{skill} also deals {stray:.1f} damage over time per second (ailments or a debuff) that the profile "
                             "cannot place on a timeline; its duration is not measured.")
        if stray > 0:
            warnings.append(f"{skill}: {stray:.2f} damage over time per second (under 1% of the hit) is left out.")
    impale = _num(hit_row.get("impale_dps")) or 0
    if impale > _SMALL_PART * max(_num(hit_row.get("hit_dps")) or 0, 1e-9):
        raise ValueError(f"{skill} deals {impale:.1f} Impale damage per second, which depends on stacked hits the profile does not track.")
    if hit <= 0 and not dot_row:
        raise ValueError(f"PoB2 shows no hit damage for {skill} ({hit_row.get('stat_set_label')}).")
    action = _num(hit_row.get("action_time"))
    if not action or action <= 0:
        raise ValueError(f"PoB2 gives {skill} no action time.")
    return {
        "hit_row": hit_row,
        "dot_row": dot_row,
        "hit": hit,
        "dot_dps": _num(dot_row.get("dot_dps")) if dot_row else None,
        "dot_seconds": _num(dot_row.get("duration")) if dot_row else None,
        "action_seconds": action,
        "mana_cost": _num(hit_row.get("mana_cost")) or 0.0,
        "life_cost": _num(hit_row.get("life_cost")) or 0.0,
        "cooldown": _num(hit_row.get("cooldown")),
    }


def _cooldown_clock(parts: dict[str, Any], skill: str, *, simple: bool) -> dict[str, float] | None:
    """The action of a main skill whose use rate PoB2 caps at its cooldown, or None when nothing is capped.

    CalcOffence sets CastRate, then caps Speed at Repeats / Cooldown, and reports Time = 1 / Speed. For a capped skill
    that Time is the wait between uses, not how long one use takes, so the action is 1 / CastRate and the cooldown
    stays separate. Anything else that shapes Speed (repeats, reloads, stored uses, a chance not to use the cooldown)
    or a profile part tied to the use rate is refused rather than guessed.
    """
    row = parts["hit_row"]
    cooldown = _num(row.get("cooldown")) or 0.0
    if cooldown <= 0:
        return None
    use_seconds = parts["action_seconds"]
    speed = _num(row.get("uses_per_second")) or 0.0
    rate = _num(row.get("cast_rate"))
    if rate is None:
        if _changed(use_seconds, cooldown):
            return None  # PoB2 did not set this use time to one cooldown.
        raise ValueError(f"PoB2 limits {skill} to one use per {cooldown:g} s cooldown but gives no cast rate before "
                         "that limit, so the time one use takes is unknown.")
    if not _changed(rate, speed):
        return None  # the cooldown is shorter than the action: PoB2's Time is the action
    if rate < speed:
        raise ValueError(f"PoB2 gives {skill} a use rate above its cast rate, so its clock is inconsistent.")
    reasons = []
    if not simple:
        reasons.append("it is profiled with a debuff, curse, Sigil of Power, channel or poison tied to its use rate")
    if row.get("repeats") != 1:
        reasons.append("it repeats")
    if row.get("reload_time") or row.get("firing_rate"):
        reasons.append("it reloads")
    if (_num(row.get("stored_uses")) or 1) != 1:
        reasons.append("it stores more than one use")
    if (_num(row.get("cooldown_not_consumed")) or 0) != 0:
        reasons.append("it has a chance not to use its cooldown")
    if row.get("cooldown_does_not_limit"):
        reasons.append("PoB2 says its cooldown does not limit it")
    if _changed(speed * cooldown, 1) or _changed(use_seconds, cooldown):
        reasons.append("PoB2's limited use rate is not one use per cooldown")
    if reasons:
        raise ValueError(f"{skill} is limited by its cooldown, but the time one use takes cannot be separated from it: "
                         + "; ".join(reasons) + ".")
    return {"action_seconds": 1 / rate, "use_seconds": use_seconds, "cooldown": cooldown, "cast_rate": rate}


def _basic_attack(client: Any, work: str, groups: dict, main_group: int, *,
                  sword_slash: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
    """The enabled default attack PoB2 grants for the main skill's weapons, measured on the same copy and enemy.

    Returns the engine's basic_attack block and what was read. Refuses anything one cost-free direct hit per attack
    cannot describe, and any doubt about which attack it is. ``sword_slash`` (Bloodied Blade contacts only) requires
    PoB2's weapon-granted Sword Slash with its plain Strike selected, reads only that Strike, and sets aside a group
    on the same weapon set only when PoB2 identifies it as Parry.
    """
    def weapon_for(group):
        return group.get("weapon_set") or group.get("effective_weapon_set")

    weapon = weapon_for(groups.get(main_group) or {})
    if weapon not in (1, 2):
        raise ValueError("PoB2 does not say which weapon set the main skill uses, so its basic attack cannot be matched.")
    found = []
    for index, group in sorted(groups.items()):
        # PoB2 owns the default attack group (granted by the weapon), so only granted, enabled groups are read.
        if index == main_group or not group.get("enabled", True) or not group.get("granted") or group.get("added_by_pob2"):
            continue
        rows = client.call("skill_windows", build_id=work, group=index, main_only=True).get("rows") or []
        _check_rows(rows, f"the default attack in {_group_name(group)}")
        if any(r.get("group_source") == "Default Attack" for r in rows):
            found.append((index, group, rows))
    on_set = [f for f in found if weapon_for(f[1]) == weapon]
    parry = []
    if sword_slash:
        parry = [f for f in on_set if _is_parry(f[1], f[2])]
        on_set = [f for f in on_set if f not in parry]
    if not on_set:
        where = " only on another weapon set; weapon swaps are not simulated" if found else ""
        raise ValueError(f"use_basic_attack needs PoB2's enabled default attack for weapon set {weapon}, found none{where}.")
    if len(on_set) > 1:
        raise ValueError("More than one enabled default attack uses the main skill's weapon set ("
                         + ", ".join(_group_name(g) for _, g, _ in on_set) + "), so the basic attack is ambiguous.")
    index, group, rows = on_set[0]
    gems = [g for g in group.get("gems") or [] if g.get("enabled", True)]
    if len(gems) != 1 or gems[0].get("support"):
        raise ValueError(f"The default attack group {_group_name(group)} must hold only its own attack.")
    if sword_slash:
        try:
            row = _sword_slash_strike(rows, group)
        except ValueError as exc:
            raise ValueError("Bloodied Blade contacts with a basic attack need PoB2's plain weapon-granted Sword Slash "
                             f"Strike on weapon set {weapon}: {exc}") from None
        if (gems[0].get("granted_effect_id") != row.get("skill_id") or gems[0].get("stat_set_index") != 1
                or gems[0].get("stat_set_label") != "Strike" or row.get("stat_set_index") != 1):
            raise ValueError("PoB2 does not confirm that Sword Slash's selected stat set is its plain Strike.")
    elif len(rows) != 1:
        raise ValueError(f"{_group_name(group)} has {len(rows)} stat sets ("
                         + ", ".join(str(r.get("stat_set_label")) for r in rows)
                         + "), so which attack is used between casts is ambiguous.")
    else:
        row = rows[0]
    name = row.get("skill")
    if (row.get("role") != "main" or row.get("group") != index or row.get("group_source") != "Default Attack"
            or name != gems[0].get("name") or row.get("measured_skill") != name):
        raise ValueError("PoB2 did not verify the default attack it measured.")
    reasons = []
    for flag, text in (("triggered", "it is triggered"), ("minion", "minions deal its damage"), ("totem", "totems use it"),
                       ("trap", "it is thrown as traps"), ("mine", "it is placed as mines"),
                       ("channelled", "it is channelled"),
                       ("shows_average", "PoB2 shows average damage over a repeated pattern")):
        if row.get(flag):
            reasons.append(text)
    if (_num(row.get("cooldown")) or 0) > 0 or (_num(row.get("stored_uses")) or 0) > 0:
        reasons.append("it has a cooldown or limited uses")
    if row.get("support_count") != 0:
        reasons.append("supports are applied to it, whose conditions are not tracked")
    for key, pool in (("mana_cost", "mana"), ("life_cost", "life"), ("es_cost", "energy shield")):
        if (_num(row.get(key)) or 0) != 0:
            reasons.append(f"it costs {pool}")
    if (_num(row.get("dot_dps")) or 0) != 0:
        reasons.append("it deals damage over time")
    if (_num(row.get("impale_dps")) or 0) != 0:
        reasons.append("it Impales")
    if row.get("time_hitting") != 1:
        reasons.append("its hits are limited over time")
    if row.get("repeats") != 1:
        reasons.append("it repeats")
    if row.get("reload_time") or row.get("firing_rate"):
        reasons.append("it reloads")
    if any((_num((row.get("charges") or {}).get(k)) or 0) > 0 for k in _KEPT_CHARGES):
        reasons.append("PoB2 counts charges for it")
    action = _num(row.get("action_time")) or 0.0
    speed = _num(row.get("uses_per_second")) or 0.0
    rate = _num(row.get("cast_rate"))
    if action <= 0 or speed <= 0 or rate is None or _changed(action * speed, 1) or _changed(rate, speed):
        reasons.append("its attack time is not one attack per use")
    leech = {pool: _num(row.get(f"{pool}_leech_rate")) for pool in ("mana", "life")}
    if any(v is None or v < 0 for v in leech.values()):
        reasons.append("PoB2 gives no leech reading for it")
    if reasons:
        raise ValueError(f"{name} cannot be the basic attack: " + "; ".join(dict.fromkeys(reasons)) + ".")
    hit = _per_use(row)
    if not hit > 0:
        raise ValueError(f"PoB2 shows no hit damage for {name}.")
    basic = {"skill": name, "hit": hit, "action_seconds": action,
             "mana_leech": leech["mana"], "life_leech": leech["life"]}
    read = {"group": index, "skill": name, "skill_id": row.get("skill_id"), "source": "Default Attack",
            "weapon_set": weapon, "stat_set_label": row.get("stat_set_label"), "hit_dps": row.get("hit_dps"),
            "uses_per_second": speed, "action_time": action}
    if sword_slash:
        read["hands"] = [{k: h.get(k) for k in ("hand", "average_damage", "hit_chance", "speed")}
                         for h in row.get("hands") or []]
        read["parry_groups_ignored"] = [{"group": i, "skill_id": rs[0].get("skill_id")} for i, _, rs in parry]
    return basic, read


def _incinerate_parts(rows: list[dict[str, Any]], warnings: list[str], *, compound: bool = False) -> dict[str, Any]:
    """One Incinerate pulse: its own burning while it is channelled and the Ignite it refreshes, which lingers.

    PoB2's Incinerate stat set gives total damage over time as Ignite plus the skill's burning, so the two are separated
    and nothing is counted twice. Ignited Ground needs a Fire Infusion the profile cannot track and is left out.
    """
    main = [r for r in rows if r.get("role") == "main"]
    row = next((r for r in main if str(r.get("stat_set_label") or "") == "Incinerate"), None)
    if not row:
        raise ValueError("PoB2 has no Incinerate stat set for the channelled flames.")
    fuel = row.get("channel_fuel") or {}
    for key in ("gain_ms_per_mana", "max_ms", "min_ms", "stage_ms"):
        if not (_num(fuel.get(key)) or 0) > 0:
            raise ValueError(f"PoB2 gives Incinerate no {key} fuel stat, so its channel limit is unknown.")
    action = _num(row.get("action_time"))
    if not action or action <= 0:
        raise ValueError("PoB2 gives Incinerate no pulse time.")
    ignite, burning, total = (_num(row.get(k)) or 0.0 for k in ("ignite_dps", "burning_dps", "dot_dps"))
    if row.get("ignite_can_stack") or (_num(row.get("ignite_stacks_max")) or 0) > 1:
        raise ValueError("Incinerate can stack multiple Ignites. This model supports only one damaging Ignite.")
    if abs(ignite + burning - total) > _REL * max(total, 1.0):
        raise ValueError(f"Incinerate's damage over time ({total:.1f}) is not its Ignite ({ignite:.1f}) plus burning "
                         f"({burning:.1f}); another damage over time would be counted without a duration.")
    if compound:
        application = _num(row.get("ignite_application_dps"))
        if application is None or application < 0 or (ignite > 0 and not application):
            raise ValueError("Incinerate needs measured damage per Ignite application to compound.")
        if (_num(row.get("ignite_chance_on_hit")) or 0) < 100 - 1e-9:
            raise ValueError("Compounding requires 100% measured Ignite chance at every channel step.")
        ignite = application
    if ignite > 0 and not (_num(row.get("ignite_duration")) or 0) > 0:
        raise ValueError("PoB2 gives Incinerate's Ignite no duration.")
    if (_num(row.get("hit_dps")) or 0) > _SMALL_PART * max(total, 1e-9) or (_num(row.get("impale_dps")) or 0) > 0:
        raise ValueError("Incinerate shows hit or Impale damage per second besides its burning, which the pulse model does not separate.")
    if (_num(row.get("time_hitting", 1)) or 0) < 1 - 1e-9:
        raise ValueError("The measured stat set has limited hit uptime.")
    charges = row.get("charges") or {}
    if any((_num(charges.get(name)) or 0) > 0 for name in _KEPT_CHARGES):
        raise ValueError("PoB2 still counts charges after disabling configured charges. Cannot verify a repeatable uncharged action.")
    for other in main:
        if other is not row:
            warnings.append(f"Incinerate: {other.get('stat_set_label')} ({_num(other.get('dot_dps')) or 0:.1f} damage per "
                            "second in PoB2) is left out. It needs a Fire Infusion consumed by the channel, which the "
                            "profile does not track; PoB2 shows it as if one were always available.")
    if fuel.get("consumes_infusion") and len(main) == 1:
        warnings.append("Incinerate consumes Fire Infusions, which the profile does not track.")
    return {
        "hit_row": row, "dot_row": None, "fuel": fuel,
        "hit": burning * action, "dot_dps": ignite, "dot_seconds": _num(row.get("ignite_duration")),
        "action_seconds": action, "mana_cost": _num(row.get("mana_cost")) or 0.0, "life_cost": 0.0, "cooldown": _num(row.get("cooldown")),
    }


_INCINERATE_CSD = ("extracted", "data", "statdescriptions", "specific_skill_stat_descriptions", "incinerate_player",
                   "statset_0.csd")
_COMPOUND_STAT = "active_skill_compounding_ignites"


def _compounding_evidence(row: dict[str, Any], offense: dict[str, Any], warnings: list[str], *,
                          pob_src: Path | None = None, datamine_dir: Path | None = None,
                          keywords: Path | None = None) -> dict[str, Any] | None:
    """Compounding Ignite for Incinerate, only when the game data, PoB2 and the build all support it.

    Returns {"interval_seconds", "sources"} or None with a warning that says what is missing. Needs: the game's
    Compounding Ignite definition, Incinerate's stat descriptions giving the stat and the Ignite interval, PoB2's
    Incinerate stat set carrying the stat while no PoB2 module or stat map reads it (so PoB2's Ignite is one
    uncompounded Ignite), and PoB2's Ignite chance of 100% for the measured stat set.
    """
    from poe2_mcp import config
    from poe2_mcp.datamine import _read_text_auto

    pob_src = Path(pob_src or config.POB2_SRC_DIR)
    datamine_dir = Path(datamine_dir or config.DATAMINE_DIR)
    keywords = Path(keywords or Path(__file__).with_name("keyword_definitions.json"))
    missing: list[str] = []
    sources: list[str] = []
    try:
        data = json.loads(keywords.read_text(encoding="utf-8"))
        definition = str(((data.get("keywords") or {}).get("CompoundIgnite") or {}).get("definition") or "")
    except (OSError, ValueError, AttributeError):
        definition = ""
    if "multiplying its" in definition and "total number of" in definition and "same use of this Skill" in definition:
        sources.append(f"{keywords.name} CompoundIgnite: the new Ignite's magnitude is multiplied by the number of "
                       "Ignites compounded from the same use.")
    else:
        missing.append("the game's Compounding Ignite definition")
    interval = None
    csd = datamine_dir.joinpath(*_INCINERATE_CSD)
    try:
        text = _read_text_auto(csd)
    except OSError:
        text = ""
    found = re.search(r'Ignites\] as though dealing \{0\} to \{1\} \[Fire\] damage, every ([0-9]*\.?[0-9]+) seconds', text)
    if _COMPOUND_STAT in text and found:
        interval = float(found.group(1))
        sources.append(f"{'/'.join(_INCINERATE_CSD[1:])}: {_COMPOUND_STAT}, and Ignites every {interval:g} s, a fixed "
                       "interval in the text rather than a stat, so it is not scaled by cast speed; Ignites from Ignited "
                       "Ground do not compound.")
    else:
        missing.append("Incinerate's stat descriptions with the compounding stat and Ignite interval")
    try:
        skills = (pob_src / "Data" / "Skills" / "act_int.lua").read_text(encoding="utf-8")
        start = skills.index('skills["IncineratePlayer"]')
        end = skills.find("\nskills[", start + 1)
        block = skills[start:end if end > 0 else len(skills)]
        flames = block[:block.find('label = "Ignited Ground"')] if 'label = "Ignited Ground"' in block else ""
        read = [f.name for f in [*(pob_src / "Modules").rglob("*.lua"), pob_src / "Data" / "SkillStatMap.lua"]
                if f.is_file() and _COMPOUND_STAT in f.read_text(encoding="utf-8", errors="replace")]
    except (OSError, ValueError):
        flames, read, block = "", ["(unreadable)"], ""
    if f'"{_COMPOUND_STAT}"' in flames and f'["{_COMPOUND_STAT}"]' not in block and not read:
        sources.append(f"PoB2 Data/Skills/act_int.lua: the Incinerate stat set has {_COMPOUND_STAT}, but no stat map or "
                       "calculation module reads it, so the application count is handled here.")
    elif read:
        missing.append(f"proof PoB2 does not already count it (read in {', '.join(read)})")
    else:
        missing.append("PoB2's Incinerate stat set with the compounding stat")
    chance = _num(offense.get("ignite_chance_on_hit"))
    if offense.get("main_skill_stat_set_index") != row.get("stat_set_index") or chance is None or chance < 100 - 1e-9:
        missing.append(f"a 100% Ignite chance for the measured stat set (PoB2 shows {chance!r})")
    else:
        sources.append("PoB2's Ignite chance is 100%, so every application is counted as an Ignite.")
    if missing:
        warnings.append("Incinerate: Compounding Ignite is not modelled (missing " + "; ".join(missing)
                        + "); its Ignite is one refreshed Ignite at PoB2's value, which undercounts a long channel.")
        return None
    return {"interval_seconds": interval, "sources": sources}


def _ramp(client: Any, work: str, max_fuel: float, curse_group: int | None, *, compound: bool) -> list[dict[str, Any]]:
    """Sample the full usable channel. Two equal early samples do not rule out a later breakpoint."""
    if not 0 < max_fuel <= _RAMP_LIMIT:
        raise ValueError("The measured fuel capacity is outside the supported 60-second channel range.")
    steps: list[dict[str, Any]] = []
    try:
        # The final Ignite may land at the exact instant the last pulse spends the fuel.
        for seconds in range(math.floor(max_fuel) + 1):
            client.call("set_config", build_id=work, config={"multiplierChannelling": seconds})
            step: dict[str, Any] = {"seconds": float(seconds)}
            for prefix, disable in (("", [curse_group] if curse_group is not None else []), ("curse_", [])):
                if prefix and curse_group is None:
                    continue
                rows = client.call("skill_windows", build_id=work, main_only=True, disable_groups=disable).get("rows") or []
                _check_rows(rows, f"Incinerate after {seconds} s channelled")
                part = _incinerate_parts(rows, [], compound=compound)
                step[f"{prefix}hit"], step[f"{prefix}dot_dps"] = part["hit"], part["dot_dps"]
            if steps and not any(_changed(step[k], steps[-1][k]) for k in step if k != "seconds"):
                continue
            steps.append(step)
        return steps
    finally:
        client.call("set_config", build_id=work, config={"multiplierChannelling": 0})


def _flask(reading: dict[str, Any], assumptions: list[str], warnings: list[str]) -> dict[str, Any] | None:
    label = f"{reading.get('name') or reading.get('base_name')} ({reading.get('slot')})"
    if reading.get("cannot_recover"):
        warnings.append(f"{label}: this character cannot recover from it, so no {reading.get('kind')} flask is profiled.")
        return None
    capacity, cost = _num(reading.get("capacity")), _num(reading.get("cost"))
    recovery, seconds = _num(reading.get("recovery")), _num(reading.get("seconds"))
    if not (capacity and cost and recovery and seconds) or min(capacity, cost, recovery, seconds) <= 0 or cost > capacity:
        warnings.append(f"{label}: PoB2 gives incomplete flask data (capacity {capacity}, cost {cost}, recovery {recovery}, "
                        f"seconds {seconds}), so it is not profiled.")
        return None
    per_second = max(0.0, _num(reading.get("per_second")) or 0.0)
    assumptions.append(
        f"{label}: {recovery:.0f} {reading.get('kind')} over {seconds:.2f} s for {cost:g} of {capacity:g} charges "
        f"(item base {reading.get('base_recovery'):g} over {reading.get('base_seconds'):g} s; scaled by the item and the "
        "character's flask modifiers the way PoB2 scales flask recovery). Approximation: it starts full, gains no charges "
        "from kills (PoB2 has no kill-charge data)"
        + (f", and gains {per_second:.2f} charges per second from modifiers" if per_second else ", and gains no charges over time")
        + "."
    )
    if (_num(reading.get("instant_percent")) or 0) > 0:
        assumptions.append(f"{label}: its {reading.get('instant_percent'):g}% instant recovery is treated as part of the gradual recovery.")
    if (_num(reading.get("chance_not_consumed")) or 0) > 0:
        assumptions.append(f"{label}: the {reading.get('chance_not_consumed'):g}% chance not to use charges is ignored; every use costs full charges.")
    if (_num(reading.get("gained_inc")) or 0) and per_second:
        assumptions.append(f"{label}: increased charges gained ({reading.get('gained_inc'):g}%) is applied to the per-second gain; this is an approximation.")
    if (_num(reading.get("low_life_more")) or 1) > 1:
        warnings.append(f"{label}: more recovery while on Low Life is left out.")
    if reading.get("also_energy_shield") or reading.get("also_life"):
        warnings.append(f"{label}: its recovery also applies to {'energy shield' if reading.get('also_energy_shield') else 'life'}, which the profile does not add.")
    if reading.get("effect_not_removed"):
        warnings.append(f"{label}: its effect is not removed at full {reading.get('kind')}, which the profile does not model.")
    if str(reading.get("rarity") or "").upper() not in ("NORMAL", "MAGIC", "RARE", ""):
        warnings.append(f"{label}: unique flask effects other than recovery are left out.")
    return {"charges": capacity, "capacity": capacity, "cost": cost, "recovery": recovery, "seconds": seconds,
            "per_kill": 0.0, "per_second": per_second}


def measure_profile(client: Any, build_id: str, *, enemy: str, with_bite: bool = False,
                    enemy_defences: dict[str, Any] | None = None, with_basic_attack: bool = False,
                    bloodied_blade_contacts: int | None = None) -> dict[str, Any]:
    """Measure a realistic-fight profile of ``build_id``'s main skill against ``enemy`` (Normal, Boss, Pinnacle or Uber).

    Returns {"profile", "assumptions", "warnings", "enemy", "enemy_setting", "flasks", "measured", "method"}. Raises
    ValueError when the main skill or a measurement cannot be represented. All work happens on a copy that is deleted.
    ``enemy_defences`` (Normal or Boss only) sets the enemy level and any given base armour, evasion and resistances
    on that copy, checks PoB2's calculated enemy, and adds the readback as "enemy_target". ``with_basic_attack`` also
    reads the weapon's enabled default attack on the same copy, enemy and weapon set as profile "basic_attack".
    ``bloodied_blade_contacts`` (1 to 3) counts that many connected Strikes per press of uncharged Bloodied Blade.
    Both together need PoB2's plain weapon-granted Sword Slash Strike as the basic attack on the same weapon set.
    """
    if enemy not in ENEMY_SETTINGS:
        raise ValueError(f"enemy must be one of {', '.join(ENEMY_SETTINGS)}, not {enemy!r}.")
    if not isinstance(build_id, str) or not build_id:
        raise ValueError("build_id must be a non-empty string.")
    if not isinstance(with_basic_attack, bool):
        raise ValueError("with_basic_attack must be true or false.")
    if with_basic_attack and with_bite:
        raise ValueError("A basic attack cannot be combined with the Viper's Bite rotation.")
    if bloodied_blade_contacts is not None:
        if type(bloodied_blade_contacts) is not int or not 1 <= bloodied_blade_contacts <= 3:
            raise ValueError("bloodied_blade_contacts must be an integer from 1 to 3.")
        if with_bite:
            raise ValueError("bloodied_blade_contacts cannot be combined with the Viper's Bite rotation.")
    if enemy_defences is not None:
        from poe2_mcp.encounter_runner import EnemyDefences

        if enemy not in ("Normal", "Boss"):
            raise ValueError("enemy_defences applies to campaign Normal and Boss targets, not pinnacle or uber presets.")
        enemy_defences = EnemyDefences.model_validate(enemy_defences).model_dump()
    clone = client.call("clone_build", source_build_id=build_id)["build_id"]
    failed = True
    try:
        result = _measure(client, clone, enemy, with_bite=with_bite,
                          **({"enemy_defences": enemy_defences} if enemy_defences is not None else {}),
                          **({"with_basic_attack": True} if with_basic_attack else {}),
                          **({"contacts": bloodied_blade_contacts} if bloodied_blade_contacts is not None else {}))
        failed = False
        return result
    finally:
        try:
            client.call("delete_session", build_id=clone)
        except Exception:
            if not failed:
                raise


def _sigil_group(stats: dict) -> dict | None:
    matches = []
    for group in stats.get("skills") or []:
        if not group.get("enabled", True):
            continue
        active = [g for g in group.get("gems", []) if g.get("enabled", True) and not g.get("support")]
        if any(g.get("name") == "Sigil of Power" for g in active):
            if len(active) != 1 or group.get("is_main") or matches:
                raise ValueError("Sigil of Power must be a single separate group with one active skill.")
            matches.append(group)
    return matches[0] if matches else None


def _sigil_ratios(base: dict, boosted: dict) -> tuple[float, float]:
    for key in ("action_seconds", "mana_cost", "life_cost", "cooldown", "dot_seconds"):
        if _changed(base.get(key), boosted.get(key)):
            raise ValueError(f"Sigil of Power also changes {key}, which is not modelled.")
    ratios = []
    for key in ("hit", "dot_dps"):
        a, b = base.get(key) or 0, boosted.get(key) or 0
        if bool(a) != bool(b):
            raise ValueError(f"Sigil of Power changes the damage components ({key}).")
        ratios.append(b / a if a else 1.0)
    return tuple(ratios)


def _measure_sigil(client, work, group, stats, split, base, cursed, curse_row):
    """Read the cast on its own set, then the main skill on its set at every stage."""
    rows = client.call("skill_windows", build_id=work, group=group["index"], main_only=True)["rows"]
    _check_rows(rows, "Sigil of Power")
    if len(rows) != 1 or rows[0].get("skill") != "Sigil of Power":
        raise ValueError("Could not isolate the Sigil of Power cast.")
    row = rows[0]
    data = row.get("sigil_data") or {}
    if row.get("triggered") or row.get("es_cost") or group.get("spirit_reserved"):
        raise ValueError("Only hand-cast Sigil of Power paid for with mana or life is supported.")
    count = data.get("max_stages")
    mana = _num(stats["defense"].get("mana"))
    main = next(g for g in stats["skills"] if g.get("is_main"))
    weapon = main.get("weapon_set") or main.get("effective_weapon_set")
    if (type(count) is not int or not 1 <= count <= 8 or data.get("delay_flag") != 1
            or type(data.get("stored_uses")) is not int or not 1 <= data["stored_uses"] <= 10
            or not weapon or not data.get("weapon_set")
            or group.get("weapon_set") not in (None, data["weapon_set"])
            or not mana or mana <= 0
            or any((_num(v) or 0) <= 0 for v in (data.get("mana_pct"), data.get("cast_seconds"),
                                                  row.get("duration"), row.get("cooldown")))
            or any(_num(row.get(k)) is None or row[k] < 0 for k in ("mana_cost", "life_cost"))):
        raise ValueError("Incomplete Sigil of Power timing, weapon set, cost or stage data.")
    hits, dots, leech = [], [], []
    try:
        for stage in range(1, count + 1):
            client.call("set_config", build_id=work, config={"sigilOfPowerStages": stage})

            def at_stage(disabled):
                probe = client.call("skill_windows", build_id=work, main_only=True, disable_groups=disabled)["rows"]
                _check_rows(probe, f"Sigil of Power stage {stage}")
                return split(probe, [])

            with_sigil = at_stage([])
            plain = with_sigil
            ratios = _sigil_ratios(cursed or base, with_sigil)
            if curse_row:
                plain = at_stage([curse_row["group"]])
                bare = _sigil_ratios(base, plain)
                if any(not math.isclose(x, y, rel_tol=.005) for x, y in zip(bare, ratios)):
                    raise ValueError("Sigil of Power has different scaling with and without the curse.")
                ratios = bare
            hits.append(ratios[0])
            dots.append(ratios[1])
            rates = {prefix + pool: _num(parts["hit_row"].get(pool + "_leech_rate"))
                     for prefix, parts in (("", plain), ("curse_", with_sigil)) for pool in ("life", "mana")}
            if any(rate is None or rate < 0 for rate in rates.values()):
                raise ValueError("Incomplete PoB2 leech readings for Sigil of Power.")
            leech.append(rates)
    finally:
        client.call("set_config", build_id=work, config={"sigilOfPowerStages": 0})
    if all(not _changed(v, 1) for v in hits + dots):
        return None, None
    if data.get("doubled_uses") and data["stored_uses"] != 1:
        raise ValueError("Cannot separate Second Wind from additional stored uses for Sigil of Power.")
    sigil = dict(action_seconds=data["cast_seconds"], cooldown=row["cooldown"], seconds=row["duration"],
                 stored_uses=2 if data.get("doubled_uses") else data["stored_uses"], leech=leech,
                 mana_cost=row["mana_cost"], life_cost=row["life_cost"], stage_delay=1.0,
                 mana_per_stage=mana * data["mana_pct"] / 100, multipliers=hits, dot_multipliers=dots)
    return sigil, {**data, "main_weapon_set": weapon, "requires_swap": weapon != data["weapon_set"],
                   "maximum_mana": mana, "group": group["index"]}


def _bite_group(groups: dict, main_group: int) -> int:
    """Require one enabled Bite skill on the same active weapons as Viper Strike."""
    matches = []
    for index, group in groups.items():
        if not group.get("enabled", True):
            continue
        active = [g for g in group["gems"] if g.get("enabled", True) and not g.get("support")]
        if any(g.get("name") == "Viper's Bite" for g in active):
            if len(active) != 1 or group.get("added_by_pob2") or index == main_group:
                raise ValueError("Viper's Bite must be in a separate group as its only active gem.")
            matches.append(index)
    if len(matches) != 1:
        raise ValueError("The requested rotation needs exactly one enabled Viper's Bite group.")
    index = matches[0]
    # effective_weapon_set describes the active character set, even on groups restricted to the other set.
    def weapon_for(group):
        return group.get("weapon_set") or group.get("effective_weapon_set")

    weapon = weapon_for(groups[main_group])
    if weapon not in (1, 2) or weapon_for(groups[index]) != weapon:
        raise ValueError("Viper's Bite and Viper Strike must use the same measured weapon set.")
    return index


def _bite_parts(rows: list[dict], group: int, hand_count: int, warnings: list[str]) -> dict:
    """Use only the initial Strike. PoB2 also shows Serpent damage even without a threshold check."""
    strikes = [row for row in rows if row.get("stat_set_label") == "Strike"]
    if len(strikes) != 1:
        raise ValueError("Missing or ambiguous Viper's Bite Strike stat set.")
    row = strikes[0]
    data = row.get("bite") or {}
    hands = data.get("hands") or []
    if (not row.get("matches") or row.get("group") != group or row.get("measured_skill") != "Viper's Bite"
            or len(hands) != hand_count or hand_count not in (1, 2)):
        raise ValueError("PoB2 did not verify Viper's Bite and its striking hands.")
    if data.get("impales"):
        raise ValueError("Viper's Bite has an applied Impale support. The conversion rotation cannot track Impale.")
    if (data.get("usage_limits") or any(row.get(k) for k in (
            "triggered", "minion", "mine", "trap", "totem", "channelled", "cooldown", "es_cost", "impale_dps"))
            or row.get("time_hitting") != 1 or any((row.get("charges") or {}).get(k) != 0 for k in _KEPT_CHARGES)):
        raise ValueError("Viper's Bite requires an unrestricted, uncharged melee attack.")

    def read(source, key):
        value = _num(source.get(key))
        if value is None or value < 0:
            raise ValueError(f"Missing or invalid Viper's Bite measurement for {key}.")
        return value

    action = read(row, "action_time")
    if _changed(action * read(data, "rate"), 1) or _changed(action * read(row, "uses_per_second"), 1):
        raise ValueError("Viper's Bite attack time disagrees with its use rate.")
    attacks = []
    for hand in hands:
        if read(hand, "poison_hit") or read(hand, "poison_crit"):
            raise ValueError("The Viper's Bite strike itself can inflict poison. Only conversion is modelled.")
        attacks.append(dict(hit=read(hand, "hit"), hit_chance=read(hand, "hit_chance") / 100,
                            mana_on_hit=read(hand, "mana_on_hit"), life_on_hit=read(hand, "life_on_hit")))
    hit = sum(h["hit"] * h["hit_chance"] for h in attacks)
    if not hit or _changed(hit, _per_use(row)):
        raise ValueError("Viper's Bite hand damage disagrees with PoB2's Strike damage per use.")
    if read(row, "dot_dps") > _SMALL_PART * read(row, "hit_dps"):
        raise ValueError("Viper's Bite Strike has additional damage over time outside the conversion model.")
    if row["dot_dps"]:
        warnings.append("Viper's Bite omits secondary damage over time below 1% of Strike hit DPS.")
    return dict(action_seconds=action, mana_cost=read(row, "mana_cost"), life_cost=read(row, "life_cost"),
                mana_leech=read(data, "mana_leech"), life_leech=read(data, "life_leech"), hands=attacks)


def _enemy_target(read: Any, wanted: dict[str, Any], setting: str, saved: dict[str, str]) -> dict[str, Any]:
    """Check PoB2's calculated enemy against the supplied level and defences and say where every value came from.

    Only the config-sourced BASE mods on the calculated enemy count as confirmation. An echoed input alone does not.
    """
    if not isinstance(read, dict) or not isinstance(read.get("fields"), dict):
        raise ValueError("PoB2 returned no enemy readback, so the supplied enemy level and defences are unconfirmed.")
    level = wanted["level"]
    if (type(read.get("level")) not in (int, float) or read["level"] != level or read.get("level_input") != level
            or not isinstance(read.get("max_level"), (int, float)) or level > read["max_level"]):
        raise ValueError(f"PoB2 calculated enemy level {read.get('level')!r}, not the supplied level {level}.")
    if read.get("boss") != setting:
        raise ValueError(f"PoB2's enemy category changed to {read.get('boss')!r} instead of {setting!r}.")
    target: dict[str, Any] = {"category": setting, "level": {"value": level, "source": "scenario"}}
    for key, var in ENEMY_DEFENCE_INPUTS.items():
        field = read["fields"].get(key)
        if isinstance(field, dict) and field.get("equal_to"):
            raise ValueError(f"PoB2 replaces enemy {key.replace('_', ' ')} with the {field['equal_to']}'s "
                             "resistance. The supplied target cannot be verified.")
        config = field.get("config") if isinstance(field, dict) else None
        if isinstance(config, dict) and not config:
            config = []  # an empty Lua table
        if not isinstance(config, list) or any(type(v) not in (int, float) or not math.isfinite(v) for v in config):
            raise ValueError(f"PoB2 gave no readable enemy {key.replace('_', ' ')}.")
        value = wanted.get(key)
        if value is not None:
            # Exactly one Configuration mod with the requested value, zero included.
            if field.get("input") != value or config != [value]:
                raise ValueError(f"PoB2 did not apply enemy {key.replace('_', ' ')} {value}: its Configuration "
                                 f"mods are {config} for input {field.get('input')!r}.")
            source = "scenario"
        else:
            if len(config) > 1:
                raise ValueError(f"PoB2 applies more than one Configuration value for enemy {key.replace('_', ' ')}.")
            source = "saved" if field.get("input") is not None or var in saved else "pob2_default"
        entry = {"base": config[0] if config else None, "source": source}
        override, after = field.get("override"), _num(field.get("value"))
        if override is not None:
            entry["override"] = override
        if after is not None:
            entry["after_enemy_modifiers"] = after
        if "max" in field:
            entry["maximum"] = field["max"]
        target[key] = entry
    return target


def _target_notes(target: dict[str, Any], enemy: str, kept: list[str]) -> tuple[list[str], list[str]]:
    """Assumptions and warnings that say which enemy values were supplied, kept from the build or left at PoB2's."""
    label = {"armour": "armour", "evasion": "evasion", "fire_resist": "Fire resistance",
             "cold_resist": "Cold resistance", "lightning_resist": "Lightning resistance",
             "chaos_resist": "Chaos resistance"}
    level = target["level"]["value"]
    given = [f"{label[k]} {target[k]['base']:g}" for k in ENEMY_DEFENCE_INPUTS if target[k]["source"] == "scenario"]
    assumptions = [f"Enemy target: level {level} in PoB2's {target['category']!r} category ({enemy})"
                   + (f" with base {', '.join(given)}" if given else "")
                   + ". These are scenario inputs, confirmed on PoB2's calculated enemy, not datamined monster stats. "
                   "PoB2 applies penetration, exposure and curses. The after_enemy_modifiers snapshot includes "
                   "enabled hand-cast curses even if use_curse is false. It excludes penetration."]
    warnings = []
    for key in ENEMY_DEFENCE_INPUTS:
        entry = target[key]
        base = "none" if entry["base"] is None else f"{entry['base']:g}"
        if entry["source"] == "pob2_default":
            warnings.append(f"Enemy {label[key]} is unknown, so PoB2's default for a level {level} "
                            f"{target['category']!r} enemy is assumed ({base}).")
        elif entry["source"] == "saved":
            warnings.append(f"Enemy {label[key]} keeps the build's saved PoB2 setting ({base}), not a scenario value.")
        if "override" in entry:
            warnings.append(f"PoB2 overrides enemy {label[key]} to {entry['override']} from the build, so the base "
                            f"value {base} does not decide it.")
    if kept:
        warnings.append("Other saved enemy settings still apply to this target: " + ", ".join(kept) + ".")
    return assumptions, warnings


def _measure(client: Any, work: str, enemy: str, *, with_bite: bool = False,
             enemy_defences: dict[str, Any] | None = None, with_basic_attack: bool = False,
             contacts: int | None = None) -> dict[str, Any]:
    setting = ENEMY_SETTINGS[enemy]
    assumptions: list[str] = []
    warnings: list[str] = []
    config: dict[str, Any] = {"enemyIsBoss": setting}
    if enemy_defences is not None:
        config["enemyLevel"] = enemy_defences["level"]
        config.update({var: enemy_defences[key] for key, var in ENEMY_DEFENCE_INPUTS.items()
                       if enemy_defences.get(key) is not None})
    before = client.call("get_stats", build_id=work)["stats"]
    skill = (before.get("offense") or {}).get("main_skill_name") or ""
    if with_bite and skill != "Viper Strike":
        raise ValueError("bite_after_stabs requires Viper Strike as the main skill.")
    if contacts is not None and skill != "Bloodied Blade":
        raise ValueError(f"bloodied_blade_contacts requires Bloodied Blade as the main skill, not {skill or 'none'}.")
    if _sigil_group(before):
        config["sigilOfPowerStages"] = 0
    inputs, custom = _config_inputs(client.call("export_build", build_id=work)["xml"])
    if skill == "Viper Strike":
        config.update(conditionEnemyPoisoned=False, multiplierPoisonOnEnemy=0, multiplierPoisonAppliedRecently=0)
    if skill == "Incinerate":
        config["multiplierChannelling"] = 0
        assumptions.append("Incinerate starts at zero seconds channelled, regardless of the saved PoB2 ramp setting.")
    for kind in ("Power", "Frenzy", "Endurance", "Siphoning", "Challenger", "Blitz"):
        key = f"use{kind}Charges"
        if _active_input(inputs.get(key, "false")):
            config[key] = False
            assumptions.append(f"{skill}: {kind} Charges are switched off to measure uncharged actions.")
    stats = client.call("set_config", build_id=work, config=config)["stats"]
    if ((stats.get("offense") or {}).get("enemy") or "None") != setting:
        raise ValueError(f"PoB2 did not accept the enemy setting {setting!r}.")
    if enemy_defences is not None:
        kept = sorted(f"{name} = {value}" for name, value in inputs.items()
                      if (name.startswith("enemy") or name == "deliriousPercentage") and _active_input(value)
                      and name not in config and name not in ENEMY_DEFENCE_INPUTS.values())

    # Flasks and charms come out of the copy: their effects become flask resources or are reported, never kept on.
    flasks_read = client.call("skill_windows", build_id=work, main_only=True, flasks=True).get("flasks") or []
    equipped = sorted(k for k in (stats.get("equipment") or {}) if k.split(" ")[0] in ("Flask", "Charm"))
    with_flasks = stats
    for slot in equipped:
        stats = client.call("unequip_slot", build_id=work, slot_name=slot)["stats"]
    if equipped:
        moved = [f"{k} {_pct(_num(with_flasks['defense'].get(k)) or 0, _num(stats['defense'].get(k)) or 0)}"
                 for k in _DEFENCE_KEYS if _changed(with_flasks["defense"].get(k), stats["defense"].get(k))]
        if _changed(with_flasks["offense"].get("combined_dps"), stats["offense"].get("combined_dps")):
            moved.insert(0, f"main skill damage {_pct(with_flasks['offense']['combined_dps'], stats['offense']['combined_dps'])}")
        names = ", ".join(f"{k}: {with_flasks['equipment'][k].get('base_name') or with_flasks['equipment'][k].get('name')}" for k in equipped)
        assumptions.append(f"Measured without flasks or charms ({names}); flasks are given as separate resources.")
        if moved:
            warnings.append("Equipped flasks or charms change " + ", ".join(moved) + " in PoB2; those effects are left out of the profile.")
    if stats["offense"].get("main_skill_name") != skill:
        raise ValueError("The main skill changed while flasks were removed from the copy.")

    # Config inputs PoB2 keeps on for the whole fight.
    for name, value in sorted(inputs.items()):
        if name in config or not _active_input(value):
            continue
        if enemy_defences is not None and (name.startswith("enemy") or name == "deliriousPercentage"):
            continue  # The target readback reports these settings separately.
        if name in _SETTING_NAMES or name.startswith(_SETTING_PREFIXES):
            assumptions.append(f"PoB2 setting kept: {name} = {value}.")
        else:
            warnings.append(f"PoB2 input {name} = {value} is kept on for the whole fight; nothing here checks that it can be kept up.")
    if custom:
        warnings.append("Custom modifiers are counted as always on: " + "; ".join(custom) + ".")
    for w in stats.get("warnings") or []:
        warnings.append(f"PoB2: {w}")

    first = client.call("skill_windows", build_id=work, **({"enemy_defences": True} if enemy_defences is not None else {}))
    target = None
    if enemy_defences is not None:
        target = _enemy_target(first.get("enemy_defences"), enemy_defences, setting, inputs)
        notes, cautions = _target_notes(target, enemy, kept)
        assumptions.extend(notes)
        warnings.extend(cautions)
    rows = first.get("rows") or []
    _check_rows(rows, "the main skill and curses")
    main_rows = [r for r in rows if r.get("role") == "main"]
    if not main_rows or any(r.get("skill") != skill for r in main_rows):
        raise ValueError(f"PoB2's skill timings are not for the main skill {skill!r}.")
    main_group = first.get("main_group")
    groups = {g.get("index"): g for g in stats.get("skills") or []}
    if skill == "Sword Slash":
        # Only the selected plain Strike is used; the stance variants are checked as identities, not as hits.
        _refuse_main(_sword_slash_strike(main_rows, groups.get(main_group) or {}), stats)
        assumptions.append("Sword Slash: PoB2's weapon-granted default attack is profiled as its selected plain Strike. "
                           "Shockwave, Blood Wave and Sand Disk need a stance and are left out.")
    else:
        for r in main_rows:
            _refuse_main(r, stats)
    unmeasured_cost = [r for r in main_rows if r.get("current", True) and crossbow_cost_unmeasured(r)]
    if unmeasured_cost:
        warnings.append(f"{skill}: {CROSSBOW_COST_REASON}. The forecast spends no mana on it, so every result is a best case "
                        "for mana: mana waits and mana flask uses are lower bounds, end mana is withheld, and the kill time, "
                        "damage and outcome assume free shots. Do not write that the build is mana positive or sustains "
                        "from this forecast.")
    bite_group = _bite_group(groups, main_group) if with_bite else None
    curse_rows = [r for r in rows if r.get("role") == "curse"]
    manual = [r for r in curse_rows if not (groups.get(r.get("group")) or {}).get("spirit_reserved")]
    for r in curse_rows:
        if r not in manual:
            assumptions.append(f"{r.get('skill')} reserves Spirit, so its curse is counted as always on.")
    if any(r.get("group") == main_group for r in curse_rows):
        raise ValueError("A curse is applied from the main skill's own group, so the main hit and the curse cannot be separated.")
    if len(manual) > 1:
        raise ValueError("More than one curse is cast by hand (" + ", ".join(str(r.get("skill")) for r in manual)
                         + "); the profile describes one. Disable the others on a copy and measure again.")
    curse_row = manual[0] if manual else None
    if curse_row:
        if curse_row.get("triggered"):
            raise ValueError(f"{curse_row.get('skill')} is triggered, not cast by hand, so its timing cannot be represented.")
        if not ((_num(curse_row.get("duration")) or 0) > 0 and (_num(curse_row.get("action_time")) or 0) > 0
                and curse_row.get("curse_delay_known")):
            raise ValueError(f"PoB2 gives {curse_row.get('skill')} no measured cast time, duration or curse delay.")

    # Every other enabled skill must leave the main skill's numbers alone, unless it is a persistent (Spirit) buff.
    sigil_group = _sigil_group(stats)
    left_out = []
    for index, group in sorted(groups.items()):
        if (index == main_group or not group.get("enabled", True) or group.get("added_by_pob2")
                or (curse_row and index == curse_row.get("group"))):
            continue
        probe = client.call("skill_windows", build_id=work, main_only=True, disable_groups=[index]).get("rows") or []
        _check_rows(probe, f"the main skill without {_group_name(group)}")
        by_set = {r.get("stat_set_index"): r for r in probe}
        deltas = []
        for r in main_rows:
            p = by_set.get(r.get("stat_set_index"))
            if p is None:
                raise ValueError(f"PoB2 lost a stat set of {skill} when {_group_name(group)} was switched off.")
            for part in ("hit_dps", "dot_dps", "action_time", "mana_cost"):
                if _changed(p.get(part), r.get(part)):
                    deltas.append(f"{r.get('stat_set_label')} {part} {_pct(_num(p.get(part)) or 0, _num(r.get(part)) or 0)}")
        name = _group_name(group)
        if deltas and group.get("spirit_reserved"):
            assumptions.append(f"{name} reserves Spirit and is counted as always on ({'; '.join(deltas)}).")
        elif deltas:
            raise ValueError(f"{name} changes {skill} ({'; '.join(deltas)}) but is used by hand or by a condition the profile "
                             "cannot keep track of. Disable it on a copy if it is not kept up, or measure it as its own scenario.")
        elif index != bite_group and group != sigil_group and not any(g.get("support") for g in (group.get("gems") or [])[:1]):
            left_out.append(name)
    if left_out and with_bite:
        assumptions.append("No direct damage is included from " + ", ".join(left_out) + ".")
    elif left_out and not with_basic_attack:
        assumptions.append("Only the main skill deals damage in the profile; " + ", ".join(left_out)
                           + (" adds" if len(left_out) == 1 else " add") + " no damage to it.")

    fuelled = skill == "Incinerate" and any(r.get("channel_fuel") for r in main_rows)
    compound = None
    if fuelled:
        flames = next((r for r in main_rows if r.get("stat_set_label") == "Incinerate"), None)
        if flames:
            compound = _compounding_evidence(flames, stats["offense"], warnings)

    def split(rs, notes):
        if fuelled:
            return _incinerate_parts(rs, notes, compound=bool(compound))
        return _main_parts(rs, skill, notes)

    if skill == "Viper Strike":
        if curse_row or sigil_group or len(main_rows) != 1:
            raise ValueError("Timed Viper Strike currently needs a direct stab without a hand-cast curse or Sigil.")
        hits = _stab_readings(client, work)
        parts = _stab_parts(main_rows[0], hits, warnings)
        if with_bite:
            # _stab_readings leaves the disposable copy on a poisoned enemy at zero recent applications.
            probe = client.call("skill_windows", build_id=work, group=bite_group, main_only=True, bite=True)
            parts["poison"]["bite"] = _bite_parts(probe.get("rows") or [], bite_group, len(parts["poison"]["hands"]), warnings)
            assumptions.append("Viper's Bite hit and leech use PoB2's poisoned target with two stacks and "
                               "zero recent applications throughout the rotation.")
            warnings.append("Viper's Bite includes the Strike and poison conversion. Serpent hits and their "
                            "poisons are omitted because the enemy's ailment threshold and contact are unknown.")
        durations = _recent_poison_durations(client, work, hits, stats)
        if durations:
            parts["poison"]["durations_by_recent_count"] = durations
            assumptions.append(f"Viper Strike starts with zero recent poisons. PoB2 duration ranges from "
                               f"{durations[0]:.3f} s at zero to {durations[-1]:.3f} s at ten applications "
                               "in the previous four seconds. This replaces any saved recent count.")
        assumptions.append("Viper Strike starts against a clean target. The poisoned-target pass uses PoB2's "
                           "two-stack setting to turn off opening bonuses. Further stack-dependent modifiers are unmodelled.")
        omitted = "Plague Bearer releases" if with_bite else "other attacks"
        warnings.append("Viper Strike covers close-range stabs only. Virulent Burst, stealth, ambush and "
                        f"{omitted} are omitted. Check the actual rotation before using this forecast.")
    else:
        parts = split(rows, warnings)
    cursed = None
    ramp = None
    if fuelled:
        ramp = _ramp(client, work, parts["fuel"]["max_ms"] / 1000,
                     curse_row["group"] if curse_row else None, compound=bool(compound))
    if curse_row:
        bare = client.call("skill_windows", build_id=work, main_only=True, disable_groups=[curse_row["group"]]).get("rows") or []
        _check_rows(bare, f"{skill} without {curse_row.get('skill')}")
        cursed, parts = parts, split(bare, [])
        if _changed(cursed["action_seconds"], parts["action_seconds"]) or _changed(cursed["mana_cost"], parts["mana_cost"]):
            raise ValueError(f"{curse_row.get('skill')} changes {skill}'s cast time or cost, which the profile cannot switch with the curse.")

    sigil = sigil_data = None
    if sigil_group:
        sigil, sigil_data = _measure_sigil(client, work, sigil_group, stats, split, parts, cursed, curse_row)
        if sigil:
            if sigil_data.get("doubled_uses"):
                assumptions.append("Second Wind doubles Sigil of Power's one PoB2 use to two stored uses.")
            if sigil_data.get("life_on_use"):
                warnings.append("Second Wind life recovery when casting Sigil of Power is omitted.")
            assumptions.append("Sigil of Power starts off. Each stage uses separate PoB2 hit and lingering damage "
                               "ratios at the start of the channel ramp. The main weapon set supplies maximum mana. "
                               "At least one second must pass between stage gains.")
        else:
            warnings.append("Sigil of Power has no measured damage benefit here and is skipped.")

    # Only a standalone direct hit has a per-use clock that can be separated from PoB2's use rate.
    simple = not (fuelled or curse_row or sigil_group or parts.get("dot_row") or parts.get("poison")
                  or parts["hit_row"].get("channelled"))
    clock = _cooldown_clock(parts, skill, simple=simple)
    blade = None
    if contacts is not None:
        blade = _bloodied_blade(parts, main_rows, contacts, simple=simple and not clock)
        parts = {**parts, "hit": blade["hit_per_press"]}
        assumptions.append(
            f"Bloodied Blade (hypothesis): {contacts} connected Strike{'s' if contacts != 1 else ''} per press, each worth "
            f"PoB2's averaged hit per use of {blade['hit_per_contact']:.6g} (the mean of "
            f"{'both hands' if blade['dual_wielding'] else 'the main hand'}, accuracy included), counted together when "
            f"the {parts['action_seconds']:.4f} s press completes. Cost and time per press are PoB2's. Exact contact "
            "counts and timings in game, Parry, explosions, stances and Bleeding are not modelled.")
        warnings.append("bloodied_blade_contacts is a scenario hypothesis, not a PoB2 measurement. PoB2 reads one "
                        f"averaged hit per use; {contacts} is the expected number of connected Strikes per tap.")
    elif skill == "Bloodied Blade":
        warnings.append(BLOODIED_BLADE_OMITTED)
    basic = basic_read = None
    if with_basic_attack:
        if not simple or not parts["hit"] > 0:
            raise ValueError(f"use_basic_attack supports a standalone direct-hit main skill only; {skill} is profiled "
                             "with a debuff, curse, Sigil of Power, channel or poison, or without a hit.")
        basic, basic_read = _basic_attack(client, work, groups, main_group, sword_slash=blade is not None)
        left_out = [name for name in left_out if name != _group_name(groups[basic_read["group"]])]
        if blade:
            parried = basic_read["parry_groups_ignored"]
            warnings.append(
                "Bloodied Blade with a basic attack: the basic attack is only Sword Slash's plain Strike. Its stances "
                "(Shockwave, Blood Wave, Sand Disk)" + (" and Parry are" if parried else " are") + " omitted, and "
                "nothing switches to them on its own. Bloodied Blade presses and Sword Slash attacks each keep their "
                "own PoB2 time and cost; the contacts count applies to Bloodied Blade presses only.")
            for p in parried:
                assumptions.append(f"Group {p['group']} is PoB2's Parry ({p['skill_id']}); it is never used here.")
    if left_out and basic:
        assumptions.append("No direct damage is included from " + ", ".join(left_out) + ".")

    # Pools and recovery without the hand-cast curse, so a curse bonus is not counted while the curse is down.
    defence_stats = stats
    if curse_row:
        defence_stats = client.call("remove_skill_group", build_id=work, group_index=curse_row["group"])["stats"]
        moved = [k for k in _DEFENCE_KEYS if _changed(stats["defense"].get(k), defence_stats["defense"].get(k))]
        if moved:
            warnings.append(f"{curse_row.get('skill')} also changes {', '.join(moved)}; the profile uses the values without it.")
    d = defence_stats.get("defense") or {}
    if d.get("chaos_inoculation"):
        assumptions.append("Chaos Inoculation: life is fixed at 1.")
    if (defence_stats.get("offense") or {}).get("main_skill_stat_set_index") != parts["hit_row"].get("stat_set_index"):
        warnings.append(f"Leech is PoB2's reading for the shown stat set of {skill}, not the profiled hit.")

    def need(key: str, *, low: float = 0.0) -> float:
        v = _num(d.get(key))
        if v is None or v < low:
            raise ValueError(f"PoB2 gives no valid {key} ({d.get(key)!r}).")
        return v

    block = need("block_chance") / 100
    if block > 1:
        raise ValueError(f"PoB2 gives a block chance above 100% ({d.get('block_chance')}).")
    life_regen = _num(d.get("net_life_regen"))
    mana_regen = _num(d.get("net_mana_regen"))
    if life_regen is None or mana_regen is None:
        raise ValueError("PoB2 gives no life or mana regeneration.")
    profile: dict[str, Any] = {
        "skill": skill,
        "hit": parts["hit"],
        "action_seconds": parts["action_seconds"],
        "mana_cost": parts["mana_cost"],
        "life_cost": parts["life_cost"],
        "mana": need("mana_unreserved"),
        "life": need("life_unreserved", low=1e-9),
        "energy_shield": need("energy_shield"),
        "mana_regen": mana_regen,
        "life_regen": life_regen,
        "mana_leech": need("mana_leech_rate"),
        "life_leech": need("life_leech_rate"),
        "phys_max_hit": need("phys_max_hit"),
        "block_chance": block,
    }
    if blade and (profile["mana_leech"] or profile["life_leech"]):
        raise ValueError("bloodied_blade_contacts needs a clean direct hit: PoB2 shows leech for the main skill, "
                         "which would be counted per contact.")
    if d.get("es_recharge_to_life"):
        warnings.append("Energy Shield recharge applied to life is omitted from the simulation.")
    if profile["energy_shield"] and "es_recharge_rate" in d:
        # PoB2 starts the physical hit calculation at the recovery cap.
        cap = min(profile["energy_shield"], need("es_recovery_cap"))
        if cap < profile["energy_shield"]:
            warnings.append(f"Energy Shield starts at its recoverable limit of {cap:g}.")
            profile["energy_shield"] = cap
        rate = need("es_recharge_rate")
        if cap and rate:
            profile["es_recharge"] = dict(rate=rate, delay=need("es_recharge_delay"), cap=cap)
        if d.get("net_es_regen"):
            warnings.append("Separate Energy Shield regeneration or degeneration is omitted.")
    # PoB2 includes usable Ward in PhysicalMaximumHitTaken. Mirror its bypass
    # check before the timeline converts raw hits into damage against the pools.
    if "ward" in d and (ward := need("ward")):
        if need("ward_bypass"):
            warnings.append(f"Damage bypasses all {ward:g} Runic Ward. It cannot protect this character.")
        else:
            profile.update(ward=ward, ward_regen=need("ward_regen"))
            if life_regen < 0:
                warnings.append("Negative net life regeneration is treated as life loss. Runic Ward only "
                                "absorbs incoming hits in this model.")
    if skill == "Resonating Shield" and parts["hit_row"].get("channelled"):
        for pool in ("mana", "life"):
            rate = _num(stats["offense"].get(f"{pool}_cost_while_channelling"))
            if rate is None or rate < 0:
                raise ValueError(f"Missing channelled {pool} cost for Resonating Shield.")
            profile[f"{pool}_cost"] = rate * profile["action_seconds"]
        warnings.append("Resonating Shield pays one pulse of channel cost in advance. Only complete pulses hit. "
                        "Armour loss and extra block from raising the shield are not simulated dynamically.")
    if parts.get("poison"):
        profile["poison"] = parts["poison"]
        profile.update(parts["leech"])
    if sigil:
        profile["sigil"] = sigil
    if fuelled:
        fuel = parts["fuel"]
        warnings.append("Incinerate fuel capacity uses the gem level and effective quality. Extra fuel modifiers "
                        "on equipment or passives outside gem quality are unverified.")
        rate = _num(stats["offense"].get("mana_cost_while_channelling")) or 0.0
        profile["mana_cost"] = rate * profile["action_seconds"] if rate > 0 else profile["mana_cost"]
        if _changed(ramp[0]["hit"], parts["hit"]) or _changed(ramp[0]["dot_dps"], parts["dot_dps"]):
            raise ValueError("Incinerate's pulse at 0 s channelled differs from the plain reading, so the ramp is not consistent.")
        ramp[0]["hit"], ramp[0]["dot_dps"] = parts["hit"], parts["dot_dps"]
        profile["dot_dps"] = parts["dot_dps"]
        profile["dot_seconds"] = parts["dot_seconds"]
        max_fuel = fuel["max_ms"] / 1000
        profile["channel"] = {
            "fuel_seconds": max_fuel,
            "max_fuel_seconds": max_fuel,
            "min_fuel_seconds": fuel["min_ms"] / 1000,
            "min_channel_seconds": (_num(fuel.get("min_channel_ms")) or 0) / 1000,
            "fuel_per_mana": fuel["gain_ms_per_mana"] / 1000,
            "ramp": ramp,
        }
        if compound:
            warnings.append("Compounding Ignite assumes every application ignites from the start. PoB2 may include "
                            "Flammability from earlier hits, so this can overestimate opening damage.")
            profile["channel"]["compounding_ignite"] = {"interval_seconds": compound["interval_seconds"]}
        assumptions.append(
            f"Incinerate (gem level {fuel.get('level')}): fuel from the gem's stats: {fuel['gain_ms_per_mana']:g} ms per mana "
            f"spent on other skills, {max_fuel:g} s stored at most, {fuel['min_ms'] / 1000:g} s needed to start, "
            f"{(_num(fuel.get('min_channel_ms')) or 0) / 1000:g} s minimum channel. PoB2 does not limit channelling by fuel.")
        assumptions.append(
            f"Incinerate: each {profile['action_seconds']:.4f} s pulse deals its own burning while channelled "
            f"({parts['hit']:.1f}). The starting Ignite rate is {parts['dot_dps']:.1f} per second lasting "
            f"{parts['dot_seconds']:.3f} s (PoB2's Ignite duration), which keeps burning after the channel stops. "
            + ("Compounding Ignites are approximated as one refreshed Ignite at PoB2's value." if not compound else
               f"Compounding Ignite: within one uninterrupted channel the Ignite applied every "
               f"{compound['interval_seconds']:g} s replaces the earlier one at its count times PoB2's single Ignite "
               "(average damage per application times enemy effect divided by duration). A new channel starts again from one. An earlier, "
               "stronger Ignite keeps burning until it expires. Ignited Ground is left out and never compounds. "
               "Every application is assumed to Ignite: PoB2's 100% chance includes Flammability built up from "
               "earlier hits, so the first applications of a fight may Ignite less often. Evidence: "
               + " ".join(compound["sources"])))
        assumptions.append(
            "Incinerate: damage ramp read from PoB2 at "
            + ", ".join(f"{st['seconds']:g} s ({st['hit']:.1f} + {st['dot_dps']:.1f}/s)" for st in ramp)
            + " channelled. All whole-second steps within the fuel capacity were sampled.")
        if fuel.get("max_stages") is not None:
            assumptions.append(f"Incinerate: PoB2 reads {fuel['max_stages']:g} maximum stage(s) every {fuel['stage_ms']:g} ms; "
                               "stage effects are included only as far as PoB2's channel time setting applies them.")
    elif parts["dot_row"]:
        profile["dot_dps"] = parts["dot_dps"]
        profile["dot_seconds"] = parts["dot_seconds"]
        assumptions.append(f"{skill}: each use applies or refreshes one debuff lasting {parts['dot_seconds']:.3f} s; extra stacks are not counted.")
    if parts["cooldown"] and parts["cooldown"] > 0:
        profile["cooldown"] = parts["cooldown"]
    if clock:
        # Hit and leech stay per use: PoB2's leech rate is per second of its limited use rate.
        scale = clock["use_seconds"] / clock["action_seconds"]
        profile["action_seconds"] = clock["action_seconds"]
        profile["mana_leech"] *= scale
        profile["life_leech"] *= scale
        assumptions.append(
            f"{skill}: PoB2 limits it to one use per {clock['cooldown']:g} s cooldown and reports that as its time per use. "
            f"One use takes {clock['action_seconds']:.4f} s (1 / its {clock['cast_rate']:g} per second cast rate before the "
            "limit); the cooldown starts with the use and is waited out separately. Damage, cost and leech per use are "
            "PoB2's.")
    if basic:
        profile["basic_attack"] = basic
        assumptions.append(
            f"Basic attack {basic['skill']}: PoB2's enabled default attack for weapon set {basic_read['weapon_set']}, read on "
            f"the same copy, enemy and weapons as {skill}: {basic['hit']:.4g} damage per completed attack with accuracy "
            f"every {basic['action_seconds']:.4f} s, no cost, no cooldown, no supports. Used only with use_basic_attack.")
    if curse_row:
        curse = {
            "action_seconds": _num(curse_row.get("action_time")),
            "delay": _num(curse_row.get("curse_delay")) or 0.0,
            "seconds": _num(curse_row.get("duration")),
            "mana_cost": _num(curse_row.get("mana_cost")) or 0.0,
            "life_cost": _num(curse_row.get("life_cost")) or 0.0,
            "hit": cursed["hit"],
        }
        if parts["dot_row"] or fuelled:
            curse["dot_dps"] = cursed["dot_dps"]
        for pool in ("life", "mana"):
            rate = _num(cursed["hit_row"].get(f"{pool}_leech_rate"))
            if rate is not None and rate >= 0:
                curse[f"{pool}_leech"] = rate
        profile["curse"] = curse
        if not (_changed(cursed["hit"], parts["hit"]) or _changed(cursed["dot_dps"], parts["dot_dps"])):
            warnings.append(f"{curse_row.get('skill')} does not change {skill}'s damage in PoB2.")
        assumptions.append(f"{curse_row.get('skill')}: hit and debuff while cursed replace the uncursed values from when the curse "
                           f"takes effect ({curse['delay']:.3f} s after its {curse['action_seconds']:.3f} s cast) for {curse['seconds']:.3f} s.")
        if _num(curse_row.get("cooldown")):
            raise ValueError(f"{curse_row.get('skill')} has a cooldown, which the curse fields cannot describe.")
    assumptions.append(f"{skill}: hit is PoB2's damage per completed use with accuracy and the enemy's defences for {enemy} "
                       f"(PoB2 enemy setting {setting!r}"
                       + (f", level {target['level']['value']} target" if target else "") + ").")

    by_kind: dict[str, dict[str, Any]] = {}
    for reading in flasks_read:
        kind = reading.get("kind")
        if kind in by_kind:
            warnings.append(f"{reading.get('slot')}: a second {kind} flask is not profiled.")
            continue
        flask = _flask(reading, assumptions, warnings)
        if flask:
            by_kind[kind] = flask
            profile[f"{kind}_flask"] = flask
    if not by_kind:
        assumptions.append("No Life or Mana flask is profiled.")
    if target is not None:
        # Every reading above came from this copy. Confirm it still describes the same enemy afterwards.
        last = client.call("skill_windows", build_id=work, main_only=True, enemy_only=True).get("enemy_defences")
        def bases(t):  # Only compare the configured bases across temporary curse toggles.
            return {k: (v["base"], v["source"]) if k in ENEMY_DEFENCE_INPUTS else v for k, v in t.items()}

        if bases(_enemy_target(last, enemy_defences, setting, inputs)) != bases(target):
            raise ValueError("The enemy level or defences changed during measurement, so the readings disagree.")
    return {
        **({"enemy_target": target} if target is not None else {}),
        "profile": profile,
        "assumptions": list(dict.fromkeys(assumptions)),
        "warnings": list(dict.fromkeys(warnings)),
        "enemy": enemy,
        "enemy_setting": setting,
        "flasks": flasks_read,
        "measured": {
            **({"bite": {"skill": "Viper's Bite", "group": bite_group, "stat_set_label": "Strike"}}
               if with_bite else {}),
            **({"sigil": sigil_data} if sigil_data else {}),
            **({"clock": clock} if clock else {}),
            **({"basic_attack": basic_read} if basic_read else {}),
            **({"bloodied_blade": blade} if blade else {}),
            **({"costs_unverified": [skill]} if unmeasured_cost else {}),
            "hit": {k: parts["hit_row"].get(k) for k in ("skill", "stat_set_index", "stat_set_label", "hit_dps", "uses_per_second")},
            "debuff": {k: parts["dot_row"].get(k) for k in ("stat_set_index", "stat_set_label", "dot_dps", "duration")} if parts["dot_row"] else None,
            "curse": {k: curse_row.get(k) for k in ("skill", "group", "action_time", "curse_delay", "duration", "mana_cost")} if curse_row else None,
            **({"channel": {k: parts["hit_row"].get(k) for k in ("ignite_dps", "burning_dps", "ignite_duration", "action_time",
                                                                  "channel_fuel")}} if fuelled else {}),
        },
        "method": "Read on a disposable PoB2 copy with the enemy set, flasks and charms removed, each other skill group switched "
                  "off once to check it does not feed the main skill, and the hand-cast curse switched off for the uncursed values.",
    }
