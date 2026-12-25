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
            "Report any live refresh `import_warnings` first. A code or link is a snapshot. Confirm toggles, quest rewards, reservations and enemy settings before relying on it. "
            "PoB2 can count quest rewards (Spirit, resistances, passive points) the character has not earned, or leave out ones it has: ask which bosses are done, "
            "and when nobody knows, measure both on clones and say which one the advice assumes.",
            "Keep the imported build_id as the untouched original. Make every change on a clone_build and compare each clone against the original.",
            "Check the loadout before judging it: get_build_stats on the original. Confirm the main skill is what the player actually presses, which weapon set is active and what the swap set does, and read `setup_check`. "
            "The skill PoB2 names in its offence figures must be the selected group and the skill or companion the player named. "
            "A selected attack with zero damage usually means its weapon is on the other weapon set or a required charge or weapon is missing. "
            "On any mismatch or zero, stop: tell the player, ask once or name the assumption, and rank nothing from that number. "
            "Set the target to what the player fights: a boss at the character's level for the campaign, not the endgame default. "
            "Run audit_unparsed_mods for anything PoB2 ignored.",
            "Baseline checks before any spending: resistances, life and energy shield, hit limits, attributes, Spirit not negative, mana per use (estimate_rotation_cost, simulate_combat_loop) and comfort (audit_build_feel). "
            "Name the one current bottleneck that best explains the concern: dying means defences, hit limits and recovery; low damage means setup, supports and `damage_not_counted`; mana means cost against regeneration, leech and flasks.",
            "Practical low-cost fixes first, each measured on a clone: wrong configuration or quest rewards, unspent or wasted passives, empty slots and sockets, gem levels, better supports (optimize_supports), anoints, flasks. "
            "Keep the main skill, class, ascendancy, weapon and player_limits. Never suggest a reroll unless the player asks for one. "
            "Apply each exact change to a clone before you recommend it and check that clone: attribute requirements met, Spirit not negative, gem levels and quality kept, "
            "passive points used no more than available, same character level. If it fails, repair it on the same budget (for example move one attribute travel node) "
            "and measure again, or drop it. Name each change once.",
            "find_upgrades on the original with the goal that matches the concern (survival for dying, damage for low damage, balanced otherwise). "
            "Use the returned upgrade settings unchanged (goal, concern, keeping gear, self-found). Read advice and `fix_first` first. If purchases are held back, verify the setup and remeasure. "
            "Pass budget_exalted only for a per-item limit, never a total. For self-found players and no trading use drops and crafts.",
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
    "damage": ("damage", "dps", "slow boss", "bosses take", "kill", "clear", "clearing", "feels weak", "feel weak", "too weak", "are weak",
               "is weak", "seem weak", "seems weak"),
    "upgrades": ("upgrade", "improve", "better", "buy", "next", "gear"),
}
_GOAL_FOR_CONCERN = {"survival": "survival", "damage": "damage", "mana": "balanced", "upgrades": "balanced"}

# Specific worries passed on to find_upgrades as `concern`, most specific first. Only these words leave the intake, never the player's text.
_TAGS: dict[str, tuple[str, ...]] = {
    "mana": _CONCERNS["mana"] + ("mana cost", "run dry", "runs dry"),
    "long_fight": (),  # _LONG_FIGHT below
    "companion": ("companion", "companions", "minion", "minions", "pet", "pets", "summon", "summons", "spectre", "spectres"),
    "survival": (),  # from the survival concern, which already tells the enemy dying from the player dying
    "boss": ("boss", "bosses", "bossing", "single target", "pinnacle"),
    "campaign": (),  # _CAMPAIGN and _ACT below: "act" alone is also a verb, and "after the campaign" or "leveling gems" is not one
    "damage": (),
}
_CAMPAIGN = re.compile(r"\b(?:campaign|interludes?|story mode)\b"
                       r"|(?<!gem\s)(?<!gems\s)\blevell?ing\b(?!\s+(?:up\s+)?(?:(?:my|the|all|of|these|those|skill|support|spirit|main)\s+)*"
                       r"(?:gems?|skills?|supports?|flasks?|charms?|passives?|points?)\b)", re.I)
# The campaign as something already behind the player: "after the campaign", "I finished the campaign", "done leveling".
_PAST_CAMPAIGN = re.compile(r"\b(?:after|finished|finish|beat|beaten|done(?:\s+with)?|past|post|out of|through|completed?|cleared|not in|no longer in)"
                            r"\s+(?:(?:the|my|all|of)\s+)*(?:campaign|interludes?|levell?ing)\b|\bpost-campaign\b", re.I)
_ACT = re.compile(r"\bacts?\s+(?:\d+|i{1,3}|iv|v|vi|one|two|three|four|five|six)\b|\bthe acts\b", re.I)
_WEAPON_WORDS = ("weapon", "weapons", "bow", "crossbow", "staff", "quarterstaff", "wand", "sceptre", "scepter", "sword", "axe", "mace",
                 "hammer", "spear", "dagger", "daggers", "claw", "claws", "flail", "talisman", "shield", "focus", "quiver")
_GEAR_WORDS = ("gear", "items", "equipment")
_COMPANION_WORDS = ("companion", "companions", "pet", "pets", "minion", "minions", "summon", "summons", "spectre", "spectres")
# One kept thing: "my bow", "the gear", "all of my current items". Its whole text must be the thing, so "the focus on damage" is not a focus.
# "keep using my bow", "keep wearing the same gear", "keep both weapons" and "keep my unique bow" name the bow and the gear too.
_KEPT_THING = re.compile(r"^(?:(?:all|of|my|the|this|these|those|our|current|existing|worn|equipped|same|both|two|unique|main|"
                         r"using|wearing|equipping|holding|with)\s+)*(?P<what>\w+)"
                         r"(?:\s+(?:as (?:it is|they are|is)|for now|on|equipped))?$", re.I)
_KEEP_CLAUSE = re.compile(r"\bkeep(?:ing)?\s+(?!on\b|up\b|going\b|in mind\b)(?P<clause>[^.!?;:\n]+?)"
                          r"(?=[.!?;:(\n]|\s+[-\u2013\u2014]+(?:\s|$)|\s+(?:but|while|because|though|although|since|and i|so|unless|if|when)\b|$)", re.I)
# "don't keep", "I can't keep", "no need to keep", "should I keep ...?": not a request to keep anything.
_NOT_KEEP = re.compile(r"(?:\b(?:don'?t|do not|not|never|no need to|stop|won'?t|shouldn'?t|can'?t|cannot|couldn'?t|without|rather not|"
                       r"unable to|won'?t be able to|whether to|no longer)\s+(?:\w+\s+){0,2}"
                       r"|\b(?:not|never)\s+be\s+able\s+to\s+"
                       r"|\b(?:should|could|can|do|does|would|whether|must|shall)\s+(?:i|we|you)\s+(?:\w+\s+){0,1})$", re.I)
# A request or a condition that still keeps the thing, also in a question: "Can you keep my bow?", "If I keep the bow, what then?",
# "How can I improve my damage while keeping my gear?". "Should I keep my bow?" or "Is it worth keeping my bow?" asks, and keeps nothing.
_ASK_KEEP = re.compile(r"(?:\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:just\s+)?|\bplease\s+(?:just\s+)?"
                       r"|\b(?:if|assuming|provided|given that|as long as)\s+(?:i|we)\s+(?:still\s+)?"
                       r"|\b(?:while|whilst|but|yet)\s+(?:still\s+)?|\b(?:and|but)\s+still\s+)$", re.I)
# "I keep dying", "keep getting one-shot": a lowercase -ing word after keep is a verb unless the clause names a kept thing or the skill.
_ING = re.compile(r"(?-i:[a-z]+ing)\b")
# A skill or item named with capitals, after any "my" or "the": "Detonate Dead", "my Lightning Arrow Deadeye". Its words are no worry.
_DETERMINERS = re.compile(r"^(?:(?:all|of|my|the|this|these|our|current|existing|using|casting|playing)\s+)+", re.I)
_NAME = re.compile(r"(?-i:[A-Z][\w'-]*)(?:\s+(?:of\s+|the\s+|on\s+)?(?-i:[A-Z][\w'-]*)){0,4}")
# Gear or a weapon kept without the word keep: "don't change my gear", "no gear changes", "no new items", "don't replace my bow",
# "Can I improve damage without changing my gear?". A question keeps it only with "without": "Should I not change my bow?" asks.
# A weapon is kept only when changed or replaced: "without swapping weapons" is about weapon swap, not about keeping the weapon.
_WEAPON_ALT = "|".join(_WEAPON_WORDS)
_THE = r"(?:all\s+)?(?:of\s+)?(?:(?:my|the|our|current|this|these|existing|equipped|worn|same|unique)\s+){0,3}"
# "no weapon swap" is about switching weapon sets, so it keeps no weapon; "no gear swaps" still keeps the gear.
_KEEP_UNCHANGED = re.compile(
    r"\b(?P<neg>no|not|don'?t|do not|never|without|avoid(?:ing)?)\s+(?:(?:want|wish|plan|need|intend|like|going)\s+to\s+|\w+\s+)?"
    r"(?:(?:chang|replac|swap)\w*\s+" + _THE + r"(?P<gear>gear|items|equipment)\b"
    r"|(?:chang|replac)\w*\s+" + _THE + r"(?P<weapon>" + _WEAPON_ALT + r")\b)"
    r"|\bno (?:new )?(?:(?P<gear2>gear|item|equipment) (?:changes?|swaps?|replacements?)|(?P<weapon2>weapon) (?:changes?|replacements?))\b"
    r"|\bno new (?:(?P<gear3>gear|items)|(?P<weapon3>weapons?))\b", re.I)
# A question that asks for it still keeps it: "Can you not change my bow?", "Could you avoid replacing my gear?".
# "Can I not replace my bow?" or "Should I avoid replacing my gear?" asks, and keeps nothing.
_ASK_UNCHANGED = re.compile(r"\b(?:can|could|would|will)\s+you\s+(?:please\s+)?(?:just\s+)?$|\bplease\s+(?:just\s+)?$", re.I)
# Not buying (with _SELF_FOUND in _no_trade): "no trading", "without trading", "I don't (want to) trade". A capped spend ("not spending
# more than 20"), "don't mind buying", "not against trading" or "no spending limit" is not a refusal to buy. Buying, spending or
# purchasing is refused outright only with no object or a general one: "I don't buy", "without buying anything". "I won't buy a new
# bow", "I can't spend 30 exalted on one item", "don't spend my passive points" or "spend divines" refuse one purchase or one
# currency, not trading. "no trade-offs" is not trade.
_TRADE_WORD = r"trad(?:e|es|ing)\b(?![-\s]*offs?\b)(?!\s+(?:limits?|caps?|restrictions?)\b)"
_BUY_WORD = r"(?:buy|buying|spend|spending|purchase|purchases|purchasing|shopping)\b"
_GENERAL = (r"(?=\s*(?:$|[,.!?;:)\n])|\s+(?:and|but|or|so|because|anything|any\s+(?:items?|gear|currency|money)\b|at all|ever|anymore|currency|money|"
            r"stuff|things|items|gear|from|on\s+(?:the\s+)?(?:trade|market|items|gear)|in\s+trade|with|please)\b)")
_NO_TRADE = re.compile(
    r"\b(?:no|zero)\s+(?:" + _TRADE_WORD + r"|" + _BUY_WORD + _GENERAL + r")"
    r"|\bwithout\s+(?:any\s+)?(?:" + _TRADE_WORD + r"|" + _BUY_WORD + _GENERAL + r")"
    r"|\b(?:don'?t|do not|never|can'?t|cannot|won'?t|will not|not|am not|i'?m not)\s+(?:(?:want|like|plan|wish|intend|going|able|allowed)\s+(?:to\s+)?)?"
    r"(?:" + _TRADE_WORD + r"|" + _BUY_WORD + _GENERAL + r")", re.I)
_SELF_FOUND = re.compile(r"\bself[- ]?found\b|\bssf\b", re.I)
# What qualifies the refusal itself and makes it a limit, not a refusal to buy anything: an exception ("unless it's under 5
# exalted", "No trading, except for a bow"), a price cap on what is bought ("items over 5 exalted", "anything over 20"), how often
# ("I don't trade much", "often"), one item ("spend money on a bow") or one currency ("buy with divines"). Each must start the
# words right after the refusal, with only the bought thing between ("anything that costs over 5 exalted"). A later clause is
# about something else: "No trading, my resistances are under 75", "I don't trade and my res is below 50", "No trading, and I
# die to everything except white mobs" and "No trading, I have 50 exalted in my stash" still buy nothing.
_CURRENCY = r"(?:ex|exalts?|exalted(?:\s+orbs?)?|div|divs|divines?(?:\s+orbs?)?|chaos(?:\s+orbs?)?|currency)\b"
_ITEM_WORDS = _WEAPON_WORDS + ("helmet", "helmets", "helm", "helms", "boots", "gloves", "ring", "rings", "amulet", "amulets", "belt", "belts",
                               "chest", "armour", "armor", "jewel", "jewels", "flask", "flasks", "charm", "charms", "unique", "uniques",
                               "item", "upgrade")
# The thing bought, between the refusal and its cap: "anything", "gear", "items that cost", "a bow for".
_BOUGHT = (r"(?:\s+(?:anything|any|everything|items?|gear|stuff|things?|currency|money|upgrades?|pieces?|single|one|new|a|an|the|"
           r"that|which|costs?|costing|priced|worth|for|of|each|per|it|it'?s|its|is|are|" + "|".join(_ITEM_WORDS) + r")\b){0,4}")
_PARTIAL = re.compile(
    r"^" + _BOUGHT + r"\s*[,–—-]?\s*\b(?:unless|except|other than|apart from|only (?:if|when|for|cheap)|cheap stuff)\b"
    r"|^" + _BOUGHT + r"\s+(?:over|above|more than|beyond|past|under|below|less than|cheaper than|up to|at most|max(?:imum)?|exceeding)\s+"
    r"(?:(?:about|around|roughly|like|a|an)\s+)?(?:\d|one|two|three|four|five|ten|twenty|fifty|a hundred|" + _CURRENCY + r")"
    r"|^\s*(?:(?:very|that|so|too|all that)\s+)?(?:much|often|a lot|lots|frequently|regularly|heavily|many)\b", re.I)
# Only after buying or spending: one item ("spend currency on a new weapon", "spend money on a bow") or one currency ("buy with
# divines"). A place or the whole character is no item: "I don't buy anything on the market", "on the trade site", "spend currency
# on my gear" or "on my character" still buy nothing, and so does "I don't trade on the market".
_SPENT = r"(?:\s+(?:anything|any|items?|gear|stuff|things|currency|money|my|real)\b){0,2}"
# Allow short descriptions such as "a good bow" and "a new pair of boots". Stop at a
# general object or clause boundary so "on my gear or gems" remains a blanket refusal.
_ITEM_MODIFIER = (r"(?!(?:gear|items|equipment|upgrades|character|build|market|marketplace|trade|site|"
                  r"and|or|but|with|for|on|because|while|then)\b)[\w-]+\s+")
_SPEND_TARGET = (r"(?:" + "|".join(_ITEM_WORDS) + r"|(?:" + _WEAPON_ALT + r")s|(?:quarter)?staves|foci|focuses|"
                 r"off[- ]?hands?|gems?|runes?|jewel(?:le)?ry|waystones?|crafting)\b")
_PARTIAL_BUY = re.compile(
    r"^" + _SPENT + r"\s+on\s+(?:" + _ITEM_MODIFIER + r"){0,4}" + _SPEND_TARGET
    + r"(?![-\s]+(?:site|market)\b)"
    r"|^" + _SPENT + r"\s+(?:with|using|in)\s+(?:(?:my|any|real)\s+)?(?!currency\b)" + _CURRENCY, re.I)
# "I am not self-found", "not an SSF character", "non-SSF", "I don't play SSF", "I never play SSF", "I left SSF last week": the
# negation sits just before, in the same clause. "I don't trade, I play SSF" is self-found: the clause ends at the comma.
_NOT_SELF_FOUND = re.compile(r"(?:\b(?:not|non|isn'?t|aren'?t|never|no longer|nor|don'?t|do not|doesn'?t|didn'?t|won'?t|left|quit|"
                             r"stopped|leaving|quitting|gave up|done with|moved (?:on )?(?:from|off)|out of)"
                             r"(?:[\s-]+(?:a|an|the|in|on|into|playing|play|plays|do|doing|really|like|want to|enjoy|anymore|care|about|for|"
                             r"mode|league))*[\s-]*$)", re.I)
_LONG_FIGHT = re.compile(r"\blong(?:er)?\s+(?!story\b)(?:\w+\s+){0,2}?(?:boss|bosses|bossing|fights?|encounters?)\b|\bboss fights?\b|\bpinnacle", re.I)
# How a tag is written in find_upgrades' `concern`, when not as its own name.
_TAG_TEXT = {"long_fight": "long boss fights"}
# A share code or link pasted into the concern: route it to import_build, never repeat it.
_PASTED_SOURCE = re.compile(r"https?://\S+|\b[\w-]+\.(?:in|codes|ninja|com|net|org)/\S+|[A-Za-z0-9_\-+/=]{40,}")
# A safe casting window: "I can stop for one second in four", "2 seconds out of 5".
_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a": 1, "half a": 0.5}
_NUM = r"(\d+(?:\.\d+)?|half a|one|two|three|four|five|six|seven|eight|nine|ten|a)"
# The period is in seconds: "one second in four", "1 second of every 4 seconds", never "a second in five minutes" or "of 3 tries".
_WINDOW = re.compile(_NUM + r"\s+seconds?\s+(?:in|out of|of|every)\s+(?:every\s+)?" + _NUM
                     + r"(?:\s+seconds?\b|\b(?!\s*[-.]?\d)(?!\s+(?:minutes?|mins?|hours?|hits?|attacks?|casts?|tries|attempts?|fights?|bosses|maps?|"
                       r"packs?|runs?|times?|deaths?|levels?|phases?|waves?|skills?|buttons?|enemies|monsters?|seconds? later)\b))", re.I)

CHOOSE_TASK = (
    "If the player already has a character, or mentions a problem with one (dying, low damage, mana, what to upgrade), use improve_character. "
    "Use leveling_guide or endgame_guide only for a new build or guide, and change_build only when they want to play something else. Call start_here again with one of these."
)


def _has(words: str, needles: tuple[str, ...]) -> bool:
    return any(re.search(r"\b" + re.escape(n) + r"\b", words) for n in needles)


def _plain(text: str) -> str:
    """The player's words with curly apostrophes made plain and pasted codes or links taken out."""
    return _PASTED_SOURCE.sub(" ", (text or "").replace("’", "'").replace("‘", "'"))


def _sentences(text: str) -> list[tuple[str, bool]]:
    """Each sentence or line with whether it is a question."""
    return [(m.group(1), m.group(2) == "?") for m in re.finditer(r"([^.!?\n]+)([.!?\n]|$)", text or "") if m.group(1).strip()]


def _no_trade(text: str) -> bool:
    """Whether the player refuses to buy anything: self-found (not "not self-found"), "no trading", "I don't buy"."""
    said = _plain(text)
    if any(not _NOT_SELF_FOUND.search(re.split(r"[,;:.!?\n]|\bbut\b", said[:m.start()], flags=re.I)[-1])
           for m in _SELF_FOUND.finditer(said)):
        return True
    for m in _NO_TRADE.finditer(said):
        rest = re.split(r"[.!?;\n]", said[m.end():], maxsplit=1)[0]
        buying = not re.search(_TRADE_WORD, m.group(), re.I)
        if not _PARTIAL.search(rest) and not (buying and _PARTIAL_BUY.search(rest)):
            return True  # one blanket refusal is enough, even with currency in the stash: "No trading, I have 50 exalted"
    return False


def _keeps(text: str, skill: str = "") -> tuple[set[str], str]:
    """What the player asked to keep (gear, weapon, companion) and their words without those requests.

    Only a request counts: "Keep Ice Shot and the bow", "keep my gear" and "Can you keep my bow?" keep something; "should I keep
    my bow?", "I can't keep the bow", "don't keep the gear", "I keep dying" and "keep the focus on damage" keep nothing. Kept
    things are taken out of the words, so "keep my companion" is no companion concern, and so are kept skill names
    ("Keep Detonate Dead" is no worry about dying; `skill` is the main skill the app named, matched without capitals)."""
    kept: set[str] = set()
    rest = []
    skill = skill.strip().casefold()
    for sentence, question in _sentences(_plain(text)):
        out = sentence
        for m in list(_KEEP_CLAUSE.finditer(sentence))[::-1]:
            before = sentence[:m.start()]
            if not _ASK_KEEP.search(before) and (question or _NOT_KEEP.search(before)):
                continue
            left, found = [], set()
            names = 0
            for thing in (t.strip() for t in re.split(r",|\band\b|&", m.group("clause"), flags=re.I)):
                head = _KEPT_THING.match(thing)
                word = head.group("what").lower() if head else ""
                what = "gear" if word in _GEAR_WORDS else "weapon" if word in _WEAPON_WORDS else "companion" if word in _COMPANION_WORDS else ""
                name = _DETERMINERS.sub("", thing)
                if what:
                    found.add(what)
                elif name and (name.casefold() == skill or (_NAME.fullmatch(name) and not name.isupper())):
                    names += 1  # a kept skill or item name: its words are not a worry
                else:
                    left.append(thing)
            if _ING.match(m.group("clause")) and not found and not names:
                continue  # "I keep dying", "keep running out of mana": a verb, not a request
            kept |= found
            # A kept item, companion or skill is not a worry: "keep my companion" is no companion concern. Other words stay.
            out = out[:m.start("clause")] + " and ".join(t for t in left if t) + out[m.end("clause"):]
        for m in list(_KEEP_UNCHANGED.finditer(out))[::-1]:
            if question and (m.group("neg") or "").lower() != "without" and not _ASK_UNCHANGED.search(out[:m.start()]):
                continue
            kept.add("gear" if m.group("gear") or m.group("gear2") or m.group("gear3") else "weapon")
            out = out[:m.start()] + " " + out[m.end():]
        rest.append(out)
    return kept, ". ".join(rest)


def _concern_matches(text: str, skill: str = "") -> set[str] | None:
    if not _PASTED_SOURCE.sub(" ", (text or "")).strip():
        return None
    words = _keeps(text, skill)[1].lower()
    # Distinguish the enemy surviving from the player dying before matching isolated words.
    words = re.sub(r"\b(?:kill(?:s|ing)?|one[- ]?shot(?:s|ting)?) me\b", "dying", words)
    words = re.sub(r"\bone[- ]?shot (?:boss(?:es)?|enem(?:y|ies)|mobs?|monsters?)\b", "damage", words)
    words = re.sub(r"\b(?:boss(?:es)?|enem(?:y|ies)|mobs?|monsters?|nothing|things|everything)\b[ '\w-]{0,64}?\b(?:die|dies|tanky)\b",
                   lambda m: m.group() if re.search(r"\b(?:i|me|my)\b", m.group()) else "damage", words)
    return {name for name, needles in _CONCERNS.items() if _has(words, needles)}


def _concern_tags(text: str, skill: str = "") -> list[str]:
    """The specific worries in the player's words, from _TAGS, most specific first."""
    matches = _concern_matches(text, skill)
    if matches is None:
        return []
    words = _keeps(text, skill)[1].lower()
    found = {name for name, needles in _TAGS.items() if needles and _has(words, needles)}
    found |= matches & {"survival", "damage", "mana"}
    played = _PAST_CAMPAIGN.sub(" ", words)
    if _ACT.search(played) or _CAMPAIGN.search(played):
        found.add("campaign")
    if _LONG_FIGHT.search(words):
        found.add("long_fight")
    if "companion" in found and re.search(r"\b(?:help|helps|stronger|damage|dps|weak)\b", words):
        found.discard("damage")  # the companions' damage is the companion concern
    return [name for name in _TAGS if name in found]


def _window(text: str) -> tuple[float, float] | None:
    """The safe casting window the player described, as (active seconds, period seconds), or None."""
    m = _WINDOW.search(text or "")
    if not m:
        return None
    active, period = (_NUMBERS.get(g.lower(), None) if not g[0].isdigit() else float(g) for g in m.groups())
    if not active or not period or active > period:
        return None
    return float(active), float(period)


def _concern(text: str, skill: str = "") -> str:
    matches = _concern_matches(text, skill)
    if matches is None:
        return ""
    if {"survival", "damage"} <= matches:
        return "mixed"
    for name in _CONCERNS:
        if name in matches:
            return name
    return "other"


_FOCUS = {
    "mana": "Mana: measure the whole rotation (estimate_rotation_cost with the buttons the player presses) against regeneration and leech. "
            "Give the time until the pool is empty at that pace and one sustainable alternative with what it costs (damage, area, a lost effect). "
            "Say what the numbers cannot value, such as charges kept, triggers or Freeze from a support that would be removed.",
    "companion": "Companions: the measured skill must be the companion the player asked about. Select that companion's group on a clone and check that "
                 "offense.main_skill_name names it and its damage is above zero. If another skill or companion is measured, stop and tell the player; "
                 "do not rank weapons or damage upgrades for the companion from that number.",
    "survival": "Dying: compare hit limits by damage type, resistances, life and energy shield, and recovery against where the player dies. "
                "Name the biggest gap before any damage change.",
    "long_fight": "Long fights: compare what the character can keep casting for the whole fight, not the first seconds from a full mana pool.",
    "boss": "Bosses: measure one boss at the level the player fights, starting with no charges or stacks, and keep the same target for before and after.",
    "campaign": "Campaign: set the enemy to a boss at the character's level before judging skills, curses or level-limited effects; "
                "the endgame default makes warnings that do not apply. Check which quest rewards the character has really earned.",
    "keep_gear": "Keep the worn items: suggest no gear replacements and no new anoint, because an anoint changes the worn amulet. "
                 "Look for gem, support, passive, configuration and flask-use fixes.",
    "keep_weapon": "Keep the current weapon: no weapon replacement. Other slots may change.",
    "keep_companion": "Keep the current companion: do not replace or remove it. Its damage is not the concern unless the player says so.",
    "no_trade": "No trading: only free changes, drops and crafts. Give no trade links.",
}


def _spending_known(limits: dict[str, Any] | None) -> bool:
    """Whether the limits already answer what the player may spend: self-found, an exalted total, or a divine total above 0.

    A divine total of 0 on its own says nothing about exalted purchases, so the spending question is still asked. The improve
    and guide intakes use this one rule."""
    limits = limits or {}
    return bool(limits.get("self_found")) or limits.get("total_exalted") is not None or bool(limits.get("total_divines"))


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
    from poe2_mcp.player_limits import budget_text, no_spending

    source = (character or "").strip()
    said = concern or ""
    pasted = bool(_PASTED_SOURCE.search(said))
    kind = _concern(said, main_skill)
    tags = _concern_tags(said, main_skill)
    kept = _keeps(said, main_skill)[0]
    keep_gear = "gear" in kept
    if "weapon" in kept and not keep_gear:
        keep["weapon"] = "the one worn now"
    if "companion" in kept:
        keep["companion"] = "the one used now"
    no_trade = _no_trade(said)
    spending = _spending_known(limits) or no_trade
    upgrades_hint: dict[str, Any] = {"goal": _GOAL_FOR_CONCERN.get(kind, "balanced")}
    if no_spending(limits) or no_trade:
        upgrades_hint["self_found"] = True
    if tags:
        upgrades_hint["concern"] = ", ".join(_TAG_TEXT.get(t, t) for t in tags)
    if keep_gear:
        upgrades_hint["keep_gear"] = True
    if "weapon" in keep:
        upgrades_hint["keep_weapon"] = True
    if "companion" in kept:
        upgrades_hint["keep_companion"] = True
    if window := _window(said):
        upgrades_hint["active_seconds"], upgrades_hint["period_seconds"] = window
    # What the measured skill and level must be. Only the fields the player or app set go out; never the concern's words.
    if main_skill.strip():
        upgrades_hint["expected_skill"] = _request(main_skill)[0]
    if limits.get("level") is not None:
        upgrades_hint["expected_level"] = limits["level"]
    questions = []
    if not source and not pasted:
        questions.append(_QUESTIONS["character"])
    if not kind:
        questions.append(_QUESTIONS["problem"])
    if not spending and not keep_gear:
        questions.append(_QUESTIONS["constraints"])
    preferences: dict[str, Any] = {"keep": keep, "find_upgrades": upgrades_hint}
    if source:
        # Route using a source hint. Keep names, long share codes and XML out of the response.
        export = source.lower() in {"export", "code", "link"} or "/" in source or source.startswith("<") or len(source) > 23
        preferences["character"] = {"tool": "import_build" if export else "refresh_pob_character"}
    elif pasted:
        preferences["character"] = {"tool": "import_build", "note": "The concern holds a code or link. Pass it to import_build; it is not repeated here."}
    if kind:
        preferences["concern"] = {"means": kind, **({"specific": tags} if tags else {})}
        if "mana" in tags and upgrades_hint["goal"] == "balanced":
            # find_upgrades has no mana goal: say why balanced is used instead of passing an argument it does not take.
            preferences["concern"]["goal_note"] = ("Upgrades have no mana goal, so balanced is used and mana goes in concern. "
                                                   "Measure mana per use against regeneration first and rank mana fixes before other upgrades.")
    if keep_gear:
        keep["gear"] = "the worn items"
    if no_trade:
        preferences["no_trading"] = True
    if limits:
        preferences["player_limits"] = limits
    steps = list(flow["steps"])
    focus = [_FOCUS[t] for t in tags if t in _FOCUS]
    if keep_gear:
        focus.append(_FOCUS["keep_gear"])
    elif "weapon" in keep:
        focus.append(_FOCUS["keep_weapon"])
    if "companion" in kept:
        focus.append(_FOCUS["keep_companion"])
    if no_trade:
        focus.append(_FOCUS["no_trade"])
    if focus:
        # Right after the baseline, which names the bottleneck: these say what to measure for this concern.
        at = next(i for i, step in enumerate(steps) if step.startswith("Baseline checks")) + 1
        steps[at:at] = focus
    if limits:
        money = budget_text(limits)
        steps.insert(0, ("Keep player_limits on every suggestion. Drop any upgrade that breaks one. "
                     + (f"The player has {money}: add up every purchase in each currency against its own total, never only the price per item, "
                        "and never assume an exchange rate between exalted and divine orbs. budget_exalted in find_upgrades is a per-item cap, not this total. "
                        if money else "")
                     + ("A total of 0 means buying nothing in that currency." if any(limits.get(k) == 0 for k in ("total_exalted", "total_divines")) else "")).strip())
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


_MINION_WORDS = {"minions", "minion", "summoner", "minion army"}


def _request(main_skill: str) -> tuple[str, str]:
    """The named skill as draft_stage, rank_main_skills and find_upgrades read it, and what to check with the player."""
    from poe2_mcp import skill_sources

    if not main_skill.strip() or main_skill.strip().casefold() in _MINION_WORDS:
        return main_skill.strip(), ""
    with db.connect_db() as conn:
        return skill_sources.request_text(conn, main_skill)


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
    if draft_preferences.asks_for_shield(weapon_type) or draft_preferences.asks_unarmed(weapon_type):
        weapon = weapon_type.strip()
    else:
        weapon = draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type.strip() else ""
    if key == "improve_character":
        return _improve_character(class_name, weapon, playstyle, main_skill, ascendancy, player_limits, character, concern)
    constraints = {k: v for k, v in (("class_name", class_name.strip()), ("weapon_type", weapon)) if v}
    if ascendancy.strip():
        constraints["ascendancy"] = ascendancy.strip()
    asked, check_name = _request(main_skill)
    draft = {**constraints, **({"main_skill": asked} if asked else {})}
    rank = {**constraints, **({"playstyle": playstyle} if playstyle else {})}
    hints = {
        "rank_main_skills": rank, "draft_stage": draft,
        "guide": {"requested_weapon": weapon} if weapon else {},
        "compare": {
            "clear": "Compare coverage, time to first kill, movement and a chain or explosion source. Single-target DPS cannot establish screen coverage.",
            "boss": "Compare sustainable damage against the same boss, setup time, missed hits and recovery while dodging.",
        }.get(playstyle, "Compare damage the character can keep up, survival and coverage at the same cost."),
    }
    if check_name:
        hints["check_skill_name"] = check_name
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
    if main_skill.strip().casefold() in _MINION_WORDS:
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
        from poe2_mcp.player_limits import budget_text
        level = limits.get("level")
        money = budget_text(limits)
        steps.insert(0, " ".join(part for part in (
            "Keep player_limits in every draft and the guide.",
            f"The player asked for level {level}, so one stage must be at exactly level {level}. The level in these preferences is for that stage. "
            f"In a guide with several stages, replace the suggested checkpoint nearest to {level} with {level} (or add a stage) and give every other "
            f"stage its own level, with from_build_id as usual. Spirit, buttons, weapon swap and uniques are checked at the level {level} stage. "
            f"Only when the player wants that one version, draft just level {level} and set covers_only as plain text such as Level {level} only."
            if level is not None else "",
            "Recheck the saved export against the request, including follow-ups.",
            f"The player has {money}: list every purchase with its price and add them up per stage in each currency, separately; no exchange rate is assumed. "
            "A price per item is not that total." if money else "Compare total prices, not just per-slot caps.",
        ) if part))
    return {
        "mode": mode,
        "task": key,
        "ask_once": {
            "how": "Ask only what the player has not said yet, all in one message. If they do not answer or do not know, use the default, say so, and go on.",
            "questions": [_QUESTIONS[q] for q in flow["questions"] if (q != "style" or not (rank or draft))
                          and not (q == "budget" and _spending_known(player_limits))],
        },
        "preferences": hints,
        "steps": [f"{n}. {step}" for n, step in enumerate(steps, 1)],
        "quality_bar": QUALITY_BAR,
        "more": "The resource poe2://playbook has the details and the pitfalls.",
    }
