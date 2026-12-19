"""Conservative exclusions applied before scoring hypotheses, never to a player's existing build."""
import re


def plausible(profile: dict, idea: dict) -> bool:
    """Require evidence about the right actor, direction and skill. Remaining matches still need testing."""
    family = idea["family"]
    if family in {"alt_skill", "baseline"}:
        return True
    body = " ".join(e["text"] for e in idea["evidence"] if e["kind"] not in
                    {"skill", "keyword", "skill_stat", "skill_type", "ranked_row"}).lower()
    tags = set(profile["tags"]) | {t.lower() for t in profile["types"]}
    skill = profile["description"].lower()
    if family in {"trigger", "combo"}:
        # A secondary skill can have different damage tags. Still check who supplies the state.
        evidence = " ".join(e["text"] for e in idea["evidence"]).lower()
        if "glory" in evidence and "glory" not in skill:
            return False
        if re.search(r"\b(?:companions?|allies in your presence)\b", evidence) and not tags & {"companion", "minion"}:
            return False
        return not re.search(r"\bon you\b|\bwhile (?:you are )?(?:ignited|shocked|chilled|poisoned|bleeding|blinded)\b", evidence)
    if not body:
        return False
    if re.search(r"\b(?:companions?|minions?|allies in your presence)\b", body) and not tags & {"companion", "minion"}:
        return False
    for tag, pattern in (
        ("trap", r"\btraps?\b"), ("totem", r"\btotems?\b"), ("spell", r"\bspell(?:s| damage)?\b"),
        ("attack", r"\battacks?\b"), ("slam", r"\bslams?\b"), ("projectile", r"\bprojectiles?\b"),
        ("melee", r"\bmelee\b"), ("strike", r"\bstrike skills\b"),
    ):
        if tag not in tags and re.search(pattern, body):
            return False
    if "totem" in tags and "use yourself" in body:
        return False
    if re.search(r"\b(?:glory|boosted skills|rage consumed)\b", body) and "glory" not in skill:
        return False
    if re.search(r"stun threshold|damage taken from|chance to avoid|while ignited|while shocked", body):
        return False
    if "always_light_stun" in idea.get("_blob", "") and "heavy stun" in body:
        return False
    if "mana flask" in body or "cost of skills for each" in body:
        return False
    if "combo" in body and "combo" not in skill and "combo" not in tags:
        return False
    if re.search(r"\bwhile (?:you are )?(?:ignited|shocked|chilled|poisoned|bleeding|blinded)\b|\bon you\b", body):
        return False  # applying an ailment to an enemy does not put it on the player
    if re.search(r"\b(?:parried|parry|riposte|on block)\b", body) and "parr" not in skill:
        return False
    if family == "conversion" and not re.search(r"\bconvert\w*|\bas extra\b", body):
        return False
    if family == "stacking" and not re.search(r"\b(?:per|for (?:each|every)|equal to)\b", body):
        return False
    if family == "enabler" and re.search(r"\b(?:maximum impales|extract an additional impale|breaking stealth)\b", body):
        return False
    if family == "enabler" and "poison" in idea["mechanics"]["produces"] and not re.search(r"(?:chance to poison|poison (?:an enemy|on hit)|inflict (?:a )?poison)", body):
        return False
    if family == "chain":
        if "gain endurance charges" in body or "per necrotic poison" in body:
            return False
        if re.search(r"\b(?:affected by|against|on kill against|when you kill a|from spells)\b", body):
            return False
        if "instead of" in body and not any(s.replace("_", " ") in skill for s in idea["mechanics"]["triggers"]):
            return False  # a resource conversion is not a payoff on its own
    if family == "ailment":
        for state in idea["mechanics"]["produces"]:
            if state in {"ignite", "poison", "bleed", "shock", "freeze", "chill"}:
                source = profile["produces"].get(state, {})
                if "poisons_you_inflict_can_stack" in idea.get("_blob", "") or not source.get("explicit") or re.search(rf"(?:already |affected by |on )\w*\s*{state}", skill):
                    return False
    return True
