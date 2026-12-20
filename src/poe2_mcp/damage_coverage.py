"""Which parts of a build's damage PoB2 leaves out, short enough that a model reads it next to the DPS number.

`audit_unparsed_mods` lists every ignored line (often over 100, charms included). This keeps the lines that change
outgoing damage, merges repeats and groups them by mechanic.
"""

from __future__ import annotations

import re
from typing import Any

from poe2_mcp import keywords

# A line belongs to every named mechanic it mentions, and to a general one only when it names none.
_NAMED: tuple[tuple[str, str], ...] = (
    ("Impale", r"impale"),
    ("Neurotoxin", r"neurotoxin"),
    ("Poison", r"poison|festering"),
    ("Bleeding", r"bleed|blood loss|corrupted blood|haemorr"),
    ("Ignite", r"ignite|burning"),
    ("Shock", r"\bshock(?!wave)"),
    ("Elemental build-up", r"freeze|frozen|chill|electrocut"),
    ("Exposure and Penetration", r"exposure|penetrat"),
    ("Armour Break", r"armour break|breaks? (?:up to )?(?:[\d.]+%? (?:more )?)?armour|break .*armour|broken armour"),
    ("Curses and Marks", r"curse|hex\b|\bmark"),
    ("Ambush", r"ambush|from stealth"),
    ("Darkness", r"darkness"),
    ("Stolen Sight", r"stolen sight"),
    ("Triggered damage", r"trigger|shockwave|wind blade|wildshard|fissure|flame pillar"),
    ("Empowering buffs", r"boosted|empower|unholy might|archon|honed edge|intimidat|soul eater|(?<!maligaro.s )perfection\b|overchannel|arcane surge|frenzy charge|power charge|\brage\b"),
)  # fmt: skip
_GENERAL: tuple[tuple[str, str], ...] = (
    ("Critical Hits", r"critical"),
    ("Extra hits", r"projectile|chain|fork|split|aftershock|repeat|twice|hits? again\b|additional (?:time|hit|trap|bolt)|echo|cascade|explo|melee splash|rearm|splinter"),
    ("Speed", r"(?:attack|cast|skill) speed|cooldown"),
    ("Damage", r"damage|culling|magnitude"),
)  # fmt: skip
# "16% increased Damage if your Hits have Extracted Impale": a bonus with a condition, not the Impale mechanic.
_CONDITIONAL_DAMAGE_RE = re.compile(r"^\d+% (?:increased|more) damage (?:if|when|while|against)", re.IGNORECASE)
_NAMED_RES = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _NAMED)
_GENERAL_RES = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in _GENERAL)
MECHANIC_NAMES = tuple(name for name, _ in _NAMED + _GENERAL)

# Lines that are about the player's defence, recovery or upkeep rather than the damage they deal.
_NOT_DAMAGE_RE = re.compile(
    r"damage taken (?:from|recouped|is|gained)|(?:less|reduced) damage taken|\byou take\b|\btaken as\b|damage from (?:hits|enemies)"
    r"|\bapplied to you\b|\bblind\b|\bused when\b|\bwhen used|\brecover|\brecoup|\bleech|regenerat|\bblock|\bdeflect|\bavoid|\bimmun|\b(?:ailment|stun) threshold|\bon you\b|\byour .*resistance"
    r"|\bguard\b|charges? (?:gained|used)|\breservation|\bcosts?\b|\brequires?\b|movement speed|\bendurance charge|flask"
    r"|slow magnitude|\bhinder|\bmaim|immobilisation|limit \d+ marked|corresponding debuff|resets this skill's cooldown"
    r"|^socketed curse skills apply in an aura|^grants item|^supported skills cannot|\bunusable\b|^conditional requirements"
    r"|\b(?:reduced|less) (?:armour break|\w+ build-?up|\w+ magnitude) taken\b",
    re.IGNORECASE,
)
_DUAL_WIELD_RE = re.compile(r"\bwhile dual wielding\b", re.IGNORECASE)
# Plain damage wins over the exclusions above, so "deals 30% more Damage and costs more Mana" stays in.
_DEALS_RE = re.compile(
    r"\bdeals?\b|(?:more|increased) (?:\w+ )?damage\b(?! taken)|increases? (?:\w+ )?damage taken"
    r"|\bboosted\b|\bto trigger\b|^triggers\b|\bto break .*armour",
    re.IGNORECASE,
)
# Skill variants that use something up, e.g. "Fire-Infused" or "Frenzy-Charged". PoB2 never checks the supply.
_QUEST_REWARD_RE = re.compile(r"\+\d+ to Spirit|\+\d+% to (?:Fire|Cold|Lightning|Chaos) Resistance|\+\d+ to maximum (?:Life|Mana)|\d+% increased maximum (?:Life|Mana)", re.I)
_FUELLED_RE = re.compile(r"infused|charged\b|empowered|perfect|vs frozen|combo", re.IGNORECASE)
MAX_ENEMY_LEVEL = 85
_LEVEL_CAP_RE = re.compile(r"(?:does not apply to enemies above level|(?:cannot|can't) apply (?:elemental )?exposure to enemies of level higher than) (\d+)", re.IGNORECASE)
_RULE_TERMS = (
    "Impale", "Spectral Impale", "Electrified Impale", "Neurotoxin", "Necrotic Poison", "Festering Wounds", "Surpassing Chance",
    "Ambushing", "Corrupted Blood", "Empowered", "Aftershocks", "Critical Weakness", "Withered", "Darkness", "Stolen Sight", "Blood Loss",
)  # fmt: skip


def mechanics_of(line: str) -> tuple[str, ...]:
    """The damage mechanics a line belongs to. Empty when it does not change outgoing damage.

    "Recover Life when you Extract an Impale" names a damage mechanic but is not damage."""
    if _NOT_DAMAGE_RE.search(line) and not _DEALS_RE.search(line):
        return ()
    if _CONDITIONAL_DAMAGE_RE.search(line):
        return ("Damage",)
    # "Impale Magnitude per Necrotic Poison" is about Impales; the Poison only sets how much.
    subject = re.sub(r"\bper\b.*", "", line, flags=re.IGNORECASE)
    named = tuple(name for name, pattern in _NAMED_RES if pattern.search(subject)) or tuple(name for name, pattern in _NAMED_RES if pattern.search(line))
    return named or next(((name,) for name, pattern in _GENERAL_RES if pattern.search(line)), ())


# Lines that decide how often the damage happens rather than how big it is: charges, ammunition, Glory and Combo,
# flask charges and "one in every N". They are not damage lines, so mechanics_of leaves them out.
_DEPENDENCY: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("Charges", r"\b(?:power|frenzy|endurance) charges?\b|\bnot (?:remove|consume|lose) (?:\w+ )?charges?\b|\bcharges? (?:when consum|but still count)"),
        ("Ammunition", r"\bload (?:a|an|\d+) (?:bolt|arrow)|\bammunition\b|\bnot consume (?:a |an )?(?:bolt|ammo)"),
        ("Glory and Combo", r"\b(?:requires?|needs?) \d+ (?:glory|combo)\b|\bgenerates? \d+ glory\b"),
        ("Flask charges", r"\bflask charges?\b|\bflask(?:, \w+ flask)*,? and (?:\w+ )?charges\b"),
        ("One use in N", r"\bone in every \d+\b|\bevery \d+(?:st|nd|rd|th)? (?:shots?|uses?|attacks?|casts?)\b"),
        ("Cooldown uses", r"\bcooldown uses?\b"),
    )
)
# Defence and recovery PoB2 leaves out of its hit limits: another body taking part of the hit, Runic Ward.
_DEFENCE: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.IGNORECASE))
    for name, pattern in (
        ("Hits taken by another", r"damage from hits is taken from|taken from your (?:nearest )?\w+'s life|\bscapegoat\b"),
        ("Runic Ward", r"\brunic ward\b"),
        ("Shades", r"\bshades?\b"),
    )
)


def dependency_of(line: str) -> tuple[str, ...]:
    """What a line makes the damage depend on (Charges, Ammunition, ...), or empty. Independent of mechanics_of."""
    return tuple(name for name, pattern in _DEPENDENCY if pattern.search(line))


def defence_of(line: str) -> tuple[str, ...]:
    """The defensive mechanic a line belongs to when PoB2 leaves it out of the hit limits, or empty."""
    return tuple(name for name, pattern in _DEFENCE if pattern.search(line))


def _join_wrapped(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Some unique item lines wrap: "... inflict Corrupted Blood on" / "Hit equal to 25% of Damage dealt"."""
    out: list[dict[str, Any]] = []
    for issue in items:
        before = out[-1] if out else {}
        if before.get("slot") == issue.get("slot") and str(before.get("line") or "").endswith((" on", " to", " of")):
            before["line"] = f"{before['line']} {issue.get('line')}"
        else:
            out.append(dict(issue))
    return out


def summarize(audit: dict[str, Any], lines_per_mechanic: int = 6) -> dict[str, Any]:
    """Group an `audit_unparsed_mods` result. `needs_answer` marks mechanics a guide must account for."""
    stats = audit.get("stats") or {}
    counted = {int((stats.get("offense") or {}).get("main_socket_group") or 1)}
    counted |= {int(g["index"]) for g in stats.get("skills") or [] if g.get("include_in_full_dps") and g.get("enabled", True)}
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    level = int(((audit.get("stats") or {}).get("character") or {}).get("level") or 0)
    enemy_level = int((audit.get("build_context") or {}).get("enemy_level") or min(level, MAX_ENEMY_LEVEL))
    no_effect: list[str] = []

    single_weapon = (audit.get("build_context") or {}).get("dual_wielding") is False
    # Lines that are not damage but decide how often it happens or how much of a hit reaches the character.
    side: dict[str, dict[str, list[str]]] = {"depends": {}, "defence": {}}

    def add(line: Any, source: str, core: bool, key: bool = False) -> None:
        text = " ".join(str(line or "").split())
        if single_weapon and _DUAL_WIELD_RE.search(text):
            return  # a two-handed or one-weapon build never meets this condition
        if core:
            for bucket, found in (("depends", dependency_of(text)), ("defence", defence_of(text))):
                for name in found:
                    shown = side[bucket].setdefault(name, [])
                    if (entry := f"{text} ({source})") not in shown:
                        shown.append(entry)
        for mechanic in mechanics_of(text):
            row = merged.setdefault((mechanic, text, source), {"line": text, "source": source, "times": 0, "core": False, "key": False})
            row["times"] += 1
            row["key"] = row["key"] or key
            row["core"] = row["core"] or core

    for issue in audit.get("gems") or []:
        cap = _LEVEL_CAP_RE.search(str(issue.get("line") or ""))
        if cap:
            # PoB2 counts the curse on every enemy, whatever its level.
            if int(cap.group(1)) < enemy_level:
                no_effect.append(
                    f"{issue.get('gem_name')} does nothing to enemies above level {cap.group(1)}, but PoB2 counts it. "
                    f"The enemy here is level {enemy_level}, so raise the gem level to cover this target or turn it off."
                )
            continue
        main = int(issue.get("group_index") or 0) in counted
        add(issue.get("line"), str(issue.get("gem_name") or "gem"), main, main)
    for issue in audit.get("passives") or []:
        add(issue.get("line"), str(issue.get("node_name") or "passive").strip(), True, bool(issue.get("ascendancy")) or issue.get("node_type") in ("Notable", "Keystone"))
    for issue in _join_wrapped(audit.get("items") or []):
        if not re.match(r"(?:Flask|Charm)", str(issue.get("slot") or "")):
            add(issue.get("line"), str(issue.get("item_name") or issue.get("base_name") or "item"), True, str(issue.get("rarity")).upper() == "UNIQUE")

    for block in audit.get("custom_mod_blocks") or []:
        if block.get("enabled"):
            for issue in block.get("unparsed_lines") or []:
                add(issue.get("line"), f"custom modifiers: {block.get('title') or 'Default'}", True, True)

    # Every Ambush spends Darkness, whether or not a skill mentions it.
    if any(mechanic == "Ambush" and row["core"] for (mechanic, _, _), row in merged.items()):
        rule = "Ambushing Attacks spend all your Darkness for 2% more damage each, with up to 30 by default"
        merged["Darkness", rule, ""] = {"line": rule, "source": "game rule", "times": 1, "core": True, "key": True}
    # A line such as "Empowers your next 4 Attacks to Trigger Virulent Burst" needs one answer, not two.
    lines_of = {name: {text for mechanic, text, _ in merged if mechanic == name} for name in ("Triggered damage", "Empowering buffs")}
    if lines_of["Empowering buffs"] <= lines_of["Triggered damage"]:
        merged = {k: row for k, row in merged.items() if k[0] != "Empowering buffs"}

    groups: list[dict[str, Any]] = []
    for name in MECHANIC_NAMES:
        rows = [row for (mechanic, _, _), row in merged.items() if mechanic == name]
        if not rows:
            continue
        # What defines the build (main skill, notables, uniques) comes before small passives that repeat.
        rows.sort(key=lambda r: (not r["core"], not r["key"], -r["times"], r["line"]))
        shown = []
        for r in rows[:lines_per_mechanic]:
            repeat = f", x{r['times']}" if r["times"] > 1 else ""
            shown.append(f"{r['line']} ({r['source']}{repeat})")
        group: dict[str, Any] = {"mechanic": name, "needs_answer": any(r["core"] for r in rows), "lines": shown}
        if len(rows) > lines_per_mechanic:
            group["more_lines"] = len(rows) - lines_per_mechanic
        terms = keywords.mentioned(" ".join(f"{r['line']} {r['source']}" for r in rows), _RULE_TERMS)
        if terms:
            group["look_up"] = terms
        groups.append(group)
    groups.sort(key=lambda g: not g["needs_answer"])
    out: dict[str, Any] = {}
    offense = stats.get("offense") or {}
    variant = str(offense.get("main_skill_stat_set_label") or "")
    if _FUELLED_RE.search(variant):
        out["counted_on_every_use"] = [
            f"PoB2 treats every {offense.get('main_skill_name')} as '{variant}'. Work out how often the build can really pay for that "
            "(infusions, charges, cooldown, mana) and give the damage of the whole cycle, not this DPS."
        ]
    uses, hits = float(offense.get("speed") or 0), float(offense.get("hit_speed") or 0)
    if uses > 0 and hits > 1.5 * uses:
        share = float(offense.get("time_hitting") or 1)
        guess = " That time is a guess from the skill's use time, because PoB2 does not say how long one use keeps hitting." if offense.get("time_hitting_estimated") else ""
        stops = f" Its cooldown stops it in between, so its hits are already reduced to the {share:.0%} of the time in which it hits (Path of Building itself shows more).{guess}" if share < 1 else ""
        out.setdefault("counted_on_every_use", []).append(
            f"PoB2 lets one enemy be hit {hits:.1f} times per second by {offense.get('main_skill_name')}, as if everything it throws or drops hit that enemy. "
            f"Unless the skill's text says every one of them hits the same enemy, part of it misses a single target, so call this number a best case.{stops}"
        )
    if charge := offense.get("charged_in_stages"):
        most = charge.get("max_stages") if isinstance(charge, dict) else None
        held = f" This build is measured at {charge.get('stages') or 1:g} of {most:g} stages; set `stage_count` on the gem to change that." if most else (
            " PoB2 does not model the stages of this skill at all, so its hit is the one without extra stages."
        )
        out.setdefault("counted_on_every_use", []).append(
            f"{offense.get('main_skill_name')} is held down to build up stages. PoB2 counts quick uses at {offense.get('speed') or 0:.2f} per second, which "
            f"makes its DPS and any Bleed or Poison from repeated hits wrong for a charged hit. Work out one full charge: damage at full stages, seconds to charge, then the wait until the next one.{held}"
        )
    # PoB2 gives every build an empty "Default" block, and quest rewards typed in by hand are something every player has,
    # but only as much as the quests of this level give, and not on top of the quest rewards PoB2 already counts.
    if typed := _beyond_quest_rewards(audit, level):
        out["custom_modifiers_active"] = typed
    if no_effect:
        out["counted_but_has_no_effect"] = list(dict.fromkeys(no_effect))
    if side["depends"]:
        # PoB2 assumes the supply is always there, so its DPS is the case where none of these ever runs out.
        out["use_depends_on"] = [
            {"what": name, "lines": lines[:lines_per_mechanic]} for name, lines in side["depends"].items()
        ]
    if side["defence"]:
        out["defence_not_counted"] = [
            {"what": name, "lines": lines[:lines_per_mechanic]} for name, lines in side["defence"].items()
        ]
    if groups:
        out["mechanics"] = groups
    return out


def _beyond_quest_rewards(audit: dict[str, Any], level: int) -> list[str]:
    from poe2_mcp import progression_validation

    # Each quest gives one of its options. A quest already switched on in PoB2's own settings is used up.
    on = audit.get("quest_rewards_on") or {}
    # A quest with options reads 'None' in PoB2 until one is picked.
    taken = {k for k, v in on.items() if v and str(v).strip().lower() not in ("none", "false", "0")}
    quests = [{**q, "chosen": None} for q in progression_validation.quest_reward_choices(level or 100) if q["config_key"] not in taken]

    def covered(key: str, value: float) -> bool:
        for q in quests:  # first an option already chosen for another line of the same reward
            if q["chosen"] is not None and q["chosen"].get(key, 0) >= value - 1e-6:
                q["chosen"][key] -= value
                return True
        for q in quests:
            if q["chosen"] is None and (option := next((o for o in q["options"] if o.get(key, 0) >= value - 1e-6), None)):
                q["chosen"] = dict(option)
                q["chosen"][key] -= value
                return True
        return False

    typed: list[str] = []
    for block in audit.get("custom_mod_blocks") or []:
        if not block.get("enabled"):
            continue
        reward = "quest" in str(block.get("title")).lower()
        for entry in [*(block.get("parsed_lines") or []), *(block.get("unparsed_lines") or [])]:
            line = str(entry.get("line") or "") if isinstance(entry, dict) else str(entry)
            number = re.search(r"\d+(?:\.\d+)?", line)
            if reward and number and covered(progression_validation.quest_line_key(line), float(number.group())):
                continue
            typed.append(line)
    return typed


def for_build(client: Any, build_id: str) -> dict[str, Any]:
    """The damage PoB2 leaves out of this build, or {} when it counts everything."""
    return summarize(client.call("audit_unparsed_mods", build_id=build_id))


NOTE = (
    "These lines are not fully parsed. PoB may already include part of the effect. Check setup_check and explain_keywords, "
    "estimate it (estimate_impale_combo for Impale from an Attack; when it answers no_supported_estimate, as it does "
    "for a Spell's Impales, quote no number for it), and record each in the stage's damage_gaps. "
    "audit_unparsed_mods has the full list, including lines this summary leaves out because they do not look like damage. "
    "`use_depends_on` lists charges, ammunition, Glory, flask charges and similar supplies PoB2 assumes never run out; "
    "`defence_not_counted` lists defences missing from its hit limits, such as hits taken by a Shade or Runic Ward."
)
