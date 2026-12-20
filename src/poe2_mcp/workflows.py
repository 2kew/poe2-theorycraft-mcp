"""What to do for each kind of player request.

Players rarely know which details matter, so the questions, the defaults and the quality bar live here instead of depending on
a player who asks the right follow-up questions.
"""

from __future__ import annotations

import re
from typing import Any

from poe2_mcp import db, draft_preferences

# Asked together, in one message, and only when the player has not said it. Without an answer the default is used and named.
_QUESTIONS: dict[str, dict[str, str]] = {
    "experience": {
        "ask": "Have you played Path of Exile 2 before, and how far did you get?",
        "default": "New player: explain every game term once, few buttons, safe before fast.",
    },
    "style": {
        "ask": "Which class or way of fighting sounds fun (bow, spells, melee, minions), or should I pick?",
        "default": "Pick an easy, safe build that needs no special items, and say in one sentence why.",
    },
    "budget": {
        "ask": "About how much can you spend per item, or are you starting from nothing?",
        "default": "Starting from nothing: only items that drop or cost a few exalted.",
    },
    "character": {
        "ask": "Which character should I look at? Give its name (read through Path of Building on your PC; you may be asked to sign in on the official website once), or paste a Path of Building code or link.",
        "default": "Use the character the player picked. If none is identified, ask for a name or export before accessing an account. Give general checks meanwhile.",
    },
    "problem": {
        "ask": "What bothers you most: dying, low damage or slow bosses, running out of mana, or just what to upgrade next?",
        "default": "Find the weakest part of the character first, then balanced upgrades: more damage and more toughness.",
    },
    "constraints": {
        "ask": "Is there anything I must keep or avoid (your main skill, weapon or uniques, no trading, a spending limit)?",
        "default": "Keep the class, ascendancy, main skill and weapon. Free fixes first. Price anything that costs currency and say whether it can drop or be crafted instead.",
    },
}

_PREFERENCES = (
    "Keep the player's class, weapon and signature skill through ranking, drafting and upgrades. Pass the weapon to both "
    "rank_main_skills and every draft_stage. For a locked skill that unlocks later, give a compatible starter and the switch level. "
    "If a combination cannot work, explain the conflict before suggesting a change. For a vague idea compare at least two "
    "different ways to play it. When the player leaves everything open, compare different classes and weapon families."
)

_GUIDE_FINISH = [
    "Carry the requested weapon into the guide. Compare sustained damage, full-shield hit limits and recovery after a hit. "
    "For clear, explain the first kill and how damage reaches other monsters. Test area and coverage links separately from boss links.",
    "Measure ordinary damage with manual curses off. For a buffed figure give the button and uptime. "
    "Check which skill can trigger each refill and whether Glory enables a button or an automatic effect.",
    "Fill in get_guide_template. `how_to_play` needs what to press while mapping and on bosses, and every short buff that has to be kept up, with the reason. Auras that stay on are not a step.",
    "Say in `weapon_set` which weapon set each skill uses. List what keeps the damage conditions up in `mechanic_upkeep`.",
    "Second pass. Call review_build on the finished build with the player's limits and attack window. "
    "Re-read each request and follow-up. Try the opener on a lone boss with no charges or kills. "
    "Check supports, the number of unlocked sockets, the exact passive budget and resource costs. "
    "Test repairs on copies. Apply the better legal version to the draft and update both the numbers and instructions.",
    "Run validate_build_guide. Read second_pass and improve_before_publishing even if ok. "
    "Fix any remaining errors, explain intentional tradeoffs and rerun after edits until ok and live_checks_run are true.",
    "publish_build_guide locally. For downloadable trees use save_in_game_build_file with its local default. "
    "Only install into the game or write to the mechanics ledger when the player explicitly asks.",
]

_ENCOUNTER_STEP = (
    "Use simulate_encounter to compare flask use with no flasks, movement, and curse timing on supported builds. "
    "State assumed enemy life, attack windows and incoming hits. Use the actual flask and available charges. "
    "Test packs and a lone boss separately. Keep simulated estimates separate from recorded fights."
)

_DAMAGE_STEP = (
    "Read `damage_not_counted` in get_build_stats. Look each mechanic up with explain_keywords and estimate it "
    "(estimate_impale_combo for Impale, simulate_mechanic_hypothesis otherwise). Quote a damage number only together with what it leaves out."
)

WORKFLOWS: dict[str, dict[str, Any]] = {
    # First on purpose: a player who already has a character, or a problem with one, wants it fixed, not a new build.
    "improve_character": {
        "for": "the player has a character or a concern about one: \"why do I die\", \"my damage is low\", \"I run out of mana\", \"what should I upgrade\"",
        "questions": ["character", "problem", "constraints"],
        "steps": [
            "Read the character: refresh_pob_character with the name (list_pob_characters if unsure, pob_login only when sign_in_required), or import_build for a code or link. "
            "Report any live refresh `import_warnings` first. A code or link is a snapshot. Confirm toggles, quest rewards, reservations and enemy settings before relying on it.",
            "Keep the imported build_id as the untouched original. Make every change on a clone_build and compare each clone against the original.",
            "Check the loadout before judging it: get_build_stats on the original. Confirm the main skill is what the player actually presses, which weapon set is active and what the swap set does, and read `setup_check`. "
            "If the skill or weapon set looks wrong, ask once or say what you assumed. Run audit_unparsed_mods for anything PoB2 ignored.",
            "Baseline checks before any spending: resistances, life and energy shield, hit limits, attributes, Spirit not negative, mana per use (estimate_rotation_cost, simulate_combat_loop) and comfort (audit_build_feel). "
            "Name the one current bottleneck that best explains the concern: dying means defences, hit limits and recovery; low damage means setup, supports and `damage_not_counted`; mana means cost against regeneration, leech and flasks.",
            "Practical low-cost fixes first, each measured on a clone: wrong configuration or quest rewards, unspent or wasted passives, empty slots and sockets, gem levels, better supports (optimize_supports), anoints, flasks. "
            "Keep the main skill, class, ascendancy, weapon and player_limits. Never suggest a reroll unless the player asks for one.",
            "find_upgrades on the original with the goal that matches the concern (survival for dying, damage for low damage, balanced otherwise). "
            "Use the returned upgrade settings. Read advice and `fix_first` first. If purchases are held back, verify the setup and remeasure. Pass budget_exalted only for a per-item limit. For self-found players use drops and crafts.",
            "Measure the best three or four upgrades on one clone each, then together, because gains do not add up exactly. Compare before and after at the same level, target and configuration. "
            "For each one note the cost (free, drops, or price), the risk (what gets worse: resistances, attributes, hit limits, mana) and what the numbers do not show.",
            _ENCOUNTER_STEP,
            "Run review_build on the upgraded clone with baseline_build_id set to the original. Drop anything that breaks a player limit or the budget and recheck.",
            "Answer the player in this order: the bottleneck in one sentence; what to fix now for free; then the upgrades from cheapest to most expensive with the measured before and after, cost and risk; "
            "what is already fine; what is unknown or only estimated, and what to try in the game to confirm it. No guide, no new build, unless they ask.",
        ],
    },
    "leveling_guide": {
        "for": "\"I'm new\", \"how do I level\", \"a build for the campaign\"",
        "questions": ["experience", "style"],
        "steps": [
            _PREFERENCES,
            "get_patch_info, then get_class_overview for the class and its ascendancies. Run rank_main_skills at level 14 and again at about level 55, and compare feasible openers and later setups. One skill may carry the early levels and another the rest.",
            "draft_stage with price=\"cheap\" for each part of the way, from low to high: level 15 (class_name), then 32, 60 and 72, each with from_build_id of the one before and the ascendancy. Each call returns a finished build and a filled-in `guide_stage`.",
            "A stage graded D cannot be published. Fix gear, supports and defenses first. Keep the requested skill, class and weapon. Only change a skill the player left open. Read `still_to_fix` and `not_good_yet` on the others and fix what is cheap.",
            _DAMAGE_STEP,
            _ENCOUNTER_STEP,
            "Split the drafted `leveling_steps` into two to four per campaign stage: at which level to pick which gem, what to socket, which passives next, what to buy from vendors. Set gem_levels and gear_bases to what the player has at the START of the step, so level requirements are checked.",
            *_GUIDE_FINISH,
        ],
    },
    "endgame_guide": {
        "for": "\"make me an OP / endgame / boss build\"",
        "questions": ["style", "budget"],
        "steps": [
            _PREFERENCES,
            "get_patch_info, then rank_main_skills at level 85, and suggest_pivots, find_synergies and find_scaling_stacks for the class. draft_stage two or three ideas at level 85 and compare their grade, damage and toughness before choosing one.",
            "Make a ladder, not one perfect build, with draft_stage: level 75 price cheap (early_maps), level 88 price medium (endgame), level 95 price expensive (pinnacle). For a player with little currency use price cheap at 75 and 88 and medium at 95. Give the ascendancy from the first stage on. Use from_build_id for the second and third. Each returns a finished build and a filled-in `guide_stage`.",
            "Then improve each stage beyond the draft: keystones and jewel sockets (optimize_passives), jewels, uniques that fit (rank_uniques_for_slot), and a second skill if the build needs one for bosses.",
            "If `still_to_fix` flags mana, test whether ordinary pauses and limited flask charges cover it before swapping supports.",
            _DAMAGE_STEP,
            _ENCOUNTER_STEP,
            "find_upgrades on each stage, and apply what it finds until the remaining gains are small or too expensive for that stage.",
            "audit_build_feel and estimate_rotation_cost: enough mana, resistances at 75%, Spirit not negative, few buttons.",
            *_GUIDE_FINISH,
        ],
    },
    "change_build": {
        "for": "\"I have a level 90 Monk, what else can I play\"",
        "questions": ["style", "budget"],
        "steps": [
            "get_class_overview and suggest_pivots for the class and level. A character keeps its class; the ascendancy can be changed too.",
            "Offer two or three clearly different options with what each is good and bad at and roughly what it costs. Let the player choose.",
            "Then follow endgame_guide for the chosen one, and add the order of the swap: what to buy before respeccing, and what can wait.",
        ],
    },
}

QUALITY_BAR = [
    "Write for the person playing: names, levels, numbers and buttons. No tool names, no codes, no advice that fits every build.",
    "Every gem, item and passive comes from a tool result, never from memory. The game changes often.",
    "Say what you assumed and what is an estimate.",
    "Do not ask the player about things a tool can tell you, and do not wait for them to notice what is missing.",
]


# The player's words for what is wrong, and the find_upgrades goal each one needs.
_CONCERNS: dict[str, tuple[str, ...]] = {
    "survival": ("die", "dies", "dying", "dead", "death", "deaths", "killed", "getting hit", "tank", "tanky", "defence", "defense",
                 "one shot", "one-shot", "oneshot", "one-shotted", "survival", "survive", "squishy", "defences", "defenses", "tankier"),
    "mana": ("mana", "resource", "out of mana", "sustain"),
    "damage": ("damage", "dps", "slow boss", "bosses take", "kill", "clear", "clearing", "feels weak"),
    "upgrades": ("upgrade", "improve", "better", "buy", "next", "gear"),
}
_GOAL_FOR_CONCERN = {"survival": "survival", "damage": "damage", "mana": "balanced", "upgrades": "balanced"}

CHOOSE_TASK = (
    "If the player already has a character, or mentions a problem with one (dying, low damage, mana, what to upgrade), use improve_character. "
    "Use leveling_guide or endgame_guide only for a new build or guide, and change_build only when they want to play something else. Call start_here again with one of these."
)


def _concern(text: str) -> str:
    words = (text or "").strip().lower()
    if not words:
        return ""
    # Distinguish the enemy surviving from the player dying before matching isolated words.
    words = re.sub(r"\b(?:kill(?:s|ing)?|one[- ]?shot(?:s|ting)?) me\b", "dying", words)
    words = re.sub(r"\bone[- ]?shot (?:boss(?:es)?|enem(?:y|ies)|mobs?|monsters?)\b", "damage", words)
    words = re.sub(r"\b(?:boss(?:es)?|enem(?:y|ies)|mobs?|monsters?|nothing|things|everything)\b[ '\w-]{0,64}?\b(?:die|dies|tanky)\b",
                   lambda m: m.group() if re.search(r"\b(?:i|me|my)\b", m.group()) else "damage", words)
    matches = {name for name, needles in _CONCERNS.items()
               if any(re.search(r"\b" + re.escape(n) + r"\b", words) for n in needles)}
    if {"survival", "damage"} <= matches:
        return "mixed"
    for name in _CONCERNS:
        if name in matches:
            return name
    return "other"


def _limits(player_limits: dict[str, Any] | None) -> dict[str, Any]:
    if not player_limits:
        return {}
    from poe2_mcp.player_limits import normalize_limits
    return normalize_limits(player_limits)


def _improve_character(class_name: str, weapon: str, playstyle: str, main_skill: str, ascendancy: str,
                       player_limits: dict[str, Any] | None, character: str, concern: str) -> dict[str, Any]:
    """The intake for a player's existing character: read it, keep it, find what holds it back, fix the cheapest things first."""
    flow = WORKFLOWS["improve_character"]
    limits = _limits(player_limits)
    keep = {k: v for k, v in (("class_name", class_name.strip()), ("ascendancy", ascendancy.strip()), ("main_skill", main_skill.strip()),
                              ("weapon_type", weapon), ("playstyle", playstyle)) if v}
    source = (character or "").strip()
    kind = _concern(concern)
    spending = limits.get("self_found") or "total_exalted" in limits
    upgrades_hint: dict[str, Any] = {"goal": _GOAL_FOR_CONCERN.get(kind, "balanced")}
    if limits.get("self_found") or limits.get("total_exalted") == 0:
        upgrades_hint["self_found"] = True
    questions = []
    if not source:
        questions.append(_QUESTIONS["character"])
    if not kind:
        questions.append(_QUESTIONS["problem"])
    if not spending:
        questions.append(_QUESTIONS["constraints"])
    preferences: dict[str, Any] = {"keep": keep, "find_upgrades": upgrades_hint}
    if source:
        # Route using a source hint. Keep names, long share codes and XML out of the response.
        export = source.lower() in {"export", "code", "link"} or "/" in source or source.startswith("<") or len(source) > 23
        preferences["character"] = {"tool": "import_build" if export else "refresh_pob_character"}
    if kind:
        preferences["concern"] = {"means": kind}
    if limits:
        preferences["player_limits"] = limits
    steps = list(flow["steps"])
    if limits:
        steps.insert(0, "Keep player_limits on every suggestion. Drop any upgrade that breaks one, and compare total prices against total_exalted, not only the price per item.")
    return {
        "task": "improve_character",
        "ask_once": {
            "how": "Ask only what the player has not said yet, all in one message. If they do not answer or do not know, use the default, say so, and go on. "
                   "Do not ask about anything the character import can tell you.",
            "questions": questions,
        },
        "preferences": preferences,
        "steps": [f"{n}. {step}" for n, step in enumerate(steps, 1)],
        "quality_bar": QUALITY_BAR,
        "more": "The resource poe2://playbook has the details and the pitfalls (section: Improving a character).",
    }


def start_here(task: str, class_name: str = "", weapon_type: str = "", playstyle: str = "", main_skill: str = "", mode: str = "creative",
               player_limits: dict[str, Any] | None = None, ascendancy: str = "", character: str = "", concern: str = "") -> dict[str, Any]:
    key = (task or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in ("", "fix_my_character") and (character.strip() or concern.strip()):
        key = "improve_character"
    if key not in WORKFLOWS:
        return {"choose_task": {name: w["for"] for name, w in WORKFLOWS.items()}, "then": CHOOSE_TASK}
    flow = WORKFLOWS[key]
    mode = mode.strip().lower()
    if mode not in ("standard", "creative", "discovery"):
        raise ValueError("mode must be standard, creative or discovery.")
    playstyle = draft_preferences.resolve_playstyle(playstyle)
    if draft_preferences.asks_for_shield(weapon_type):
        weapon = weapon_type.strip()
    else:
        weapon = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type.strip() else ""
    if key == "improve_character":
        return _improve_character(class_name, weapon, playstyle, main_skill, ascendancy, player_limits, character, concern)
    constraints = {k: v for k, v in (("class_name", class_name.strip()), ("weapon_type", weapon)) if v}
    if ascendancy.strip():
        constraints["ascendancy"] = ascendancy.strip()
    draft = {**constraints, **({"main_skill": main_skill.strip()} if main_skill.strip() else {})}
    rank = {**constraints, **({"playstyle": playstyle} if playstyle else {})}
    hints = {
        "rank_main_skills": rank, "draft_stage": draft,
        "guide": {"requested_weapon": weapon} if weapon else {},
        "compare": {
            "clear": "Compare coverage, time to first kill, movement and a chain or explosion source. Single-target DPS cannot establish screen coverage.",
            "boss": "Compare sustainable damage against the same boss, setup time, missed hits and recovery while dodging.",
        }.get(playstyle, "Compare damage the character can keep up, survival and coverage at the same cost."),
    }
    steps = list(flow["steps"])
    if key in ("leveling_guide", "endgame_guide") and mode != "standard":
        leveling = key == "leveling_guide"
        hints["discover_builds"] = {**rank, **draft, "level": 55 if leveling else 85, "mode": mode}
        steps[1] = (
            "Check get_patch_info and get_class_overview. "
            + ("Check rank_main_skills at level 14 for a starter. " if leveling else "")
            + "Before picking a build call discover_builds with the matching preferences. Choose a fitting class if open. "
            "Compare the benchmark with a genuinely different mechanism. Follow the evidence and the player's priorities. "
            "A simulated link alone cannot prove a chain, coverage or uptime."
        )
        steps.insert(2, (
            "Pass each finalist's draft_args to draft_stage, keeping discovery_factors intact. Compare the best two at equal levels and prices. "
            "Keep the player's constraints. Check pivotal effects with test_interaction or a controlled swap. "
            "Check setup_requirement and comparison. Report the gain over the best simpler option and lost hit limits. "
            "Check survival and cost. Count incoming hits or supplied resources before quoting conditional DPS. "
            "Give the player one alternative and why it lost. "
            + ("Start a fresh progression for the winner." if leveling else "Build the winner from first maps.")
        ))
    if main_skill.strip().casefold() in {"minions", "minion", "summoner", "minion army"}:
        rank["kind"] = "minion"
        draft.pop("main_skill", None)
        steps.insert(0, "Choose a ranked minion gem as the main skill for draft_stage. Minions is a family of skills.")
    if player_limits:
        limits = _limits(player_limits)
        for action in ("rank_main_skills", "discover_builds", "draft_stage", "guide"):
            if action in hints:
                hints[action]["player_limits"] = limits
                if action != "guide" and "level" in limits:
                    hints[action]["level"] = limits["level"]
        steps.insert(0, "Keep player_limits in every draft and the guide. The player's exact level takes priority "
                     "over all suggested checkpoints. For one stage use covers_only as plain text such as Level 76 only. Recheck the "
                     "saved export against the request, including follow-ups. Compare total prices, not just per-slot caps.")
    return {
        "mode": mode,
        "task": key,
        "ask_once": {
            "how": "Ask only what the player has not said yet, all in one message. If they do not answer or do not know, use the default, say so, and go on.",
            "questions": [_QUESTIONS[q] for q in flow["questions"] if (q != "style" or not (rank or draft))
                          and not (q == "budget" and player_limits and ("total_exalted" in player_limits or player_limits.get("self_found")))],
        },
        "preferences": hints,
        "steps": [f"{n}. {step}" for n, step in enumerate(steps, 1)],
        "quality_bar": QUALITY_BAR,
        "more": "The resource poe2://playbook has the details and the pitfalls.",
    }
