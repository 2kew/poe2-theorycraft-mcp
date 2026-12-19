"""What to do for each kind of player request.

Players rarely know which details matter, so the questions, the defaults and the quality bar live here instead of depending on
a player who asks the right follow-up questions.
"""

from __future__ import annotations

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
        "ask": "What is your character's name? (It is read through Path of Building on your PC; you may be asked to sign in on the official website once.) A Path of Building code or link also works.",
        "default": "Skip this if they already gave a code or link. Otherwise take the highest-level character in the newest league from list_pob_characters, name it in the answer, and offer to redo it for another one.",
    },
    "problem": {
        "ask": "What bothers you most: dying, bosses taking too long, or slow clearing?",
        "default": "Balanced: more damage and more toughness.",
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
    "improve_character": {
        "for": "\"what should I upgrade\", \"why do I die\", \"why is my damage low\"",
        "questions": ["character", "problem", "budget"],
        "steps": [
            "refresh_pob_character with the name (list_pob_characters if unsure, pob_login only when sign_in_required), or import_build for a code or link. Tell the player about `import_warnings` first.",
            "find_upgrades on the returned build_id with the matching goal (damage, survival or balanced) and their budget (10 exalted per item if they start from nothing). It checks unused slots, every worn rare, every anoint, supports and passives by measuring them.",
            "If one gain looks too good, try it on a clone_build and measure again. Combine the top three on the clone, because gains do not add up exactly.",
            _ENCOUNTER_STEP,
            "Run review_build on the upgraded copy with baseline_build_id set to the original. Discard any over-budget tree and repeat the comparison at the same level and target.",
            "Answer in this order: what is free to fix now; then three to five upgrades with the gain in percent and the trade link; then what is already good. Say what the numbers leave out.",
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


def start_here(task: str, class_name: str = "", weapon_type: str = "", playstyle: str = "", main_skill: str = "", mode: str = "creative",
               player_limits: dict[str, Any] | None = None, ascendancy: str = "") -> dict[str, Any]:
    key = (task or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key not in WORKFLOWS:
        return {"choose_task": {name: w["for"] for name, w in WORKFLOWS.items()}, "then": "Call start_here again with one of these."}
    flow = WORKFLOWS[key]
    mode = mode.strip().lower()
    if mode not in ("standard", "creative", "discovery"):
        raise ValueError("mode must be standard, creative or discovery.")
    playstyle = draft_preferences.resolve_playstyle(playstyle)
    if draft_preferences.asks_for_shield(weapon_type):
        weapon = weapon_type.strip()
    else:
        weapon = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type.strip() else ""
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
        from poe2_mcp.player_limits import normalize_limits
        limits = normalize_limits(player_limits)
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
