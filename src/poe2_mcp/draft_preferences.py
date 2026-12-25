"""What a player asks for, in their own words: weapon names, play style and skill names. Pure helpers, no PoB2."""

from __future__ import annotations

import difflib
import re
from typing import Any, Iterable

# Words players use for a weapon type, longest phrases first when matched. Values are the game data's weapon classes.
_WEAPON_ALIASES: dict[str, str] = {
    "one handed hammer": "One Hand Mace", "one hand hammer": "One Hand Mace", "1h hammer": "One Hand Mace", "1h mace": "One Hand Mace",
    "small hammer": "One Hand Mace", "little hammer": "One Hand Mace",
    "two handed hammer": "Two Hand Mace", "two hand hammer": "Two Hand Mace", "2h hammer": "Two Hand Mace", "2h mace": "Two Hand Mace",
    "big hammer": "Two Hand Mace", "huge hammer": "Two Hand Mace", "giant hammer": "Two Hand Mace", "great hammer": "Two Hand Mace",
    "greathammer": "Two Hand Mace", "warhammer": "Two Hand Mace", "war hammer": "Two Hand Mace", "maul": "Two Hand Mace", "hammer": "Two Hand Mace",
    "big mace": "Two Hand Mace", "great mace": "Two Hand Mace",
    "2h sword": "Two Hand Sword", "greatsword": "Two Hand Sword", "great sword": "Two Hand Sword", "big sword": "Two Hand Sword",
    "1h sword": "One Hand Sword", "2h axe": "Two Hand Axe", "great axe": "Two Hand Axe", "greataxe": "Two Hand Axe", "big axe": "Two Hand Axe",
    "1h axe": "One Hand Axe", "knife": "Dagger", "knives": "Dagger", "dagger": "Dagger", "daggers": "Dagger", "dirk": "Dagger",
    "claw": "Claw", "claws": "Claw", "spear": "Spear", "spears": "Spear", "javelin": "Spear",
    "crossbow": "Crossbow", "crossbows": "Crossbow", "xbow": "Crossbow", "bow": "Bow", "bows": "Bow",
    "quarterstaff": "Quarterstaff", "quarterstaves": "Quarterstaff", "warstaff": "Quarterstaff", "staff": "Quarterstaff", "flail": "Flail", "flails": "Flail",
    "talisman": "Talisman", "wand": "Wand", "wands": "Wand", "sceptre": "Sceptre", "scepter": "Sceptre", "trap tool": "Trap",
}  # fmt: skip

_PLAYSTYLES = {
    "": "", "balanced": "balanced", "both": "balanced", "all": "balanced", "allround": "balanced", "all round": "balanced",
    "clear": "clear", "aoe": "clear", "area": "clear", "mapping": "clear", "maps": "clear", "screen": "clear", "clearing": "clear", "clear speed": "clear",
    "boss": "boss", "bossing": "boss", "bosses": "boss", "single target": "boss", "single": "boss", "pinnacle": "boss",
}  # fmt: skip

# Tags that mean a skill hits more than one enemy. Area hits a whole pack, chaining and projectiles reach several.
CLEAR_TAGS = ("area", "chaining", "projectile")
_FAMILY_ORDER = ("minion", "totem", "trap", "spell", "slam", "strike", "projectile", "melee", "attack")


def weapon_from_words(text: str | None) -> str | None:
    """The weapon class a phrase names ('big hammer', 'Shadow dagger', 'two handed mace'), or None if it names none."""
    if not text:
        return None
    words = re.sub(r"[^a-z0-9 ]+", " ", text.lower().replace("-", " "))
    words = re.sub(r"\b(one|two)[ ]?hand(?:ed)?\b", r"\1 hand", words)
    words = " " + re.sub(r"\s+", " ", words).strip() + " "
    for kind in ("One Hand Mace", "Two Hand Mace", "One Hand Sword", "Two Hand Sword", "One Hand Axe", "Two Hand Axe"):
        if f" {kind.lower()} " in words or f" {kind.lower()}s " in words:
            return kind
    for alias in sorted(_WEAPON_ALIASES, key=len, reverse=True):
        if f" {alias} " in words:
            return _WEAPON_ALIASES[alias]
    return None


# One-handed weapons a melee character holds with a shield in the other hand. Wands and sceptres cast, so they are left out.
SHIELD_MAIN_HANDS = ("One Hand Mace", "One Hand Sword", "One Hand Axe", "Flail", "Spear", "Dagger", "Claw")
_SHIELD_RE = re.compile(r"(?<!energy )\bshields?\b|\bbucklers?\b|\btarges?\b|\bsword (?:and|&|n) board\b", re.I)
_SHIELD_WEAPON_WORDS = (("mace", "One Hand Mace"), ("hammer", "One Hand Mace"), ("sword", "One Hand Sword"), ("axe", "One Hand Axe"))


def asks_for_shield(text: str | None) -> bool:
    """Whether the player's words ask for a shield ('shield', 'mace and shield', 'sword and board'). Energy Shield does not count."""
    return bool(_SHIELD_RE.search(str(text or "")))


def asks_unarmed(text: str | None) -> bool:
    """Whether the player's words ask for bare hands ('unarmed', 'hollow palm', 'no weapon'). 'No weapon preference' does not, and
    neither does a choice such as 'quarterstaff or fists', which names a weapon too."""
    words = str(text or "")
    if re.search(r"\b(?:not|never|don'?t) (?:\w+ ){0,2}(?:unarmed|hollow palm|bare|fists?)", words, re.I):
        return False
    weapon = weapon_from_words(re.sub(r"\bno weapons?\b", "", words, flags=re.I))
    if re.search(r"\bunarmed\b|\bhollow palm\b", words, re.I):
        return not (weapon and re.search(r"\bor\b|/", words, re.I))
    return not weapon and bool(re.search(r"\bbare[- ]?(?:hands?|fists?|handed)\b|\bfists?\b|\bno weapons?\b(?=\s*(?:$|[,.;!)]|at all\b|builds?\b))|\bwithout (?:a |any )?weapons?\b(?=\s*(?:$|[,.;!)]))", words, re.I))


def shield_main_hand(text: str | None) -> str | None:
    """The one-handed weapon held next to a shield in 'mace and shield' or 'hammer and board', or None when only the shield is named."""
    found = weapon_from_words(text)
    if found and found.startswith("Two Hand "):
        return found.replace("Two Hand ", "One Hand ")  # a shield leaves one hand free, so 'hammer' here is a one-handed one
    if found:
        return found
    words = str(text or "").lower()
    return next((kind for word, kind in _SHIELD_WEAPON_WORDS if re.search(rf"\b{word}s?\b", words)), None)


def needs_shield(gem: Any) -> bool:
    """Whether a skill hits with the shield and deals no damage without one: blocking skills (Resonating Shield, Shield Charge)
    and shield attacks (Shield Wall). `gem` is a gems row or dict with gem_type, tags_json or tags, stats_text and description."""
    gem = dict(gem)
    tags = gem.get("tags") if gem.get("tags") is not None else gem.get("tags_json") or ""
    stats = str(gem.get("stats_text") or "")
    if gem.get("gem_type") == "Blocking" or "active_blocking" in tags or "per_15_shield_armour" in stats:
        return True
    return "off_hand_weapon_minimum_physical_damage" in stats and bool(re.search(r"\byour shield\b", str(gem.get("description") or ""), re.I))


def resolve_weapon(text: str, strict: Any) -> str:
    """The game data's weapon class for what the player wrote, "None" for bare hands. `strict` is db.weapon_class, tried first so its own names and errors stay."""
    if asks_unarmed(text):
        return "None"
    try:
        return strict(text)
    except ValueError:
        found = weapon_from_words(text)
        if found:
            return found
        raise


def resolve_playstyle(playstyle: str | None) -> str:
    """'clear', 'boss', 'balanced' or '' from what the player wrote."""
    words = re.sub(r"[^a-z ]+", " ", str(playstyle or "").lower()).strip()
    words = re.sub(r"\s+", " ", words)
    if words in _PLAYSTYLES:
        return _PLAYSTYLES[words]
    for word, style in sorted(_PLAYSTYLES.items(), key=lambda kv: kv[1] == "balanced"):  # "clear them all" is about clearing
        if word and re.search(rf"\b{re.escape(word)}\b", words):
            return style
    raise ValueError("playstyle is one of: clear (packs, area damage), boss (single target), balanced, or empty.")


def setup_requirement(description: str) -> str:
    """Identify gates on the modeled damage component, not optional on-hit bonuses."""
    text = (description or "").casefold()
    if "would hit you" in text and "retaliate" in text:
        return ("Requires an incoming hit. Compare damage per retaliation and count actual triggers "
                "before estimating boss DPS. Bring an attack you can initiate.")
    if "extract impales" in text:
        return ("Extraction needs Impales already on the target. Identify a source, include its setup time "
                "and measure orbiting blades separately.")
    return ""


def clears_packs(row: dict[str, Any]) -> bool:
    if row.get("skill") == "Cobra Lash":
        return bool(row.get("stealth_source"))
    return bool(set(row.get("tags") or []) & set(CLEAR_TAGS)) or bool(row.get("minions"))


def order_for_playstyle(rows: list[dict[str, Any]], playstyle: str) -> list[dict[str, Any]]:
    """For 'clear', skills that hit packs come first, each group still in measured order. Other styles keep the measured order."""
    if playstyle != "clear":
        return rows
    return sorted(rows, key=lambda r: (bool(r.get("attributes_missing")), bool(r.get("needs_resource")),
                                      bool(r.get("setup_requirement")), not clears_packs(r),
                                      "area" not in (r.get("tags") or []) and not r.get("minions")))


def family(row: dict[str, Any]) -> str:
    """The mechanical family of a ranked skill: minions, totems, traps, spells, or the weapon an attack uses with its kind of hit."""
    tags = set(row.get("tags") or [])
    if row.get("minions"):
        return "minion"
    for kind in ("totem", "trap"):
        if kind in tags:
            return kind
    weapon = str(row.get("weapon") or "any")
    if weapon.startswith("Wand") or weapon == "any":
        return "spell"
    kind = next((k for k in ("slam", "strike", "projectile", "melee") if k in tags), "attack")
    return f"{weapon} {kind}"


def diverse_shortlist(rows: Iterable[dict[str, Any]], size: int = 6, playstyle: str = "", *, single_weapon: bool = False) -> list[dict[str, Any]]:
    """The strongest usable skill of each family, so a player who named no weapon sees different kinds of build, not six of one."""
    usable = [r for r in rows if not r.get("attributes_missing") and not r.get("needs_resource") and not r.get("needs_setup")]
    if playstyle == "clear":
        usable = [r for r in usable if clears_packs(r)] or usable
    picked: list[dict[str, Any]] = []
    seen_family: set[str] = set()
    seen_weapon: dict[str, int] = {}
    for r in usable:
        fam = family(r)
        weapon = str(r.get("weapon") or "any")
        if fam in seen_family or (not single_weapon and seen_weapon.get(weapon, 0) >= 2):
            continue
        seen_family.add(fam)
        seen_weapon[weapon] = seen_weapon.get(weapon, 0) + 1
        picked.append({"skill": r["skill"], "family": fam, "weapon": r.get("weapon"), "damage": r["damage"], "clears_packs": clears_packs(r)})
        if len(picked) >= size:
            break
    return picked


def closest_skill_names(name: str, choices: Iterable[str], most: int = 5) -> list[str]:
    """Skill names the player probably meant, for 'hammer of god', 'oil barage' or 'lightning arrows'."""
    names = list(dict.fromkeys(choices))
    want = _norm(name)
    by_norm = {_norm(n): n for n in names}
    if want in by_norm:
        return [by_norm[want]]
    plural = by_norm.get(want.rstrip("s")) or next((by_norm[k] for k in by_norm if k.rstrip("s") == want), None)
    if plural:
        return [plural]
    contains = [n for k, n in by_norm.items() if want and len(want) >= 4 and (want in k)]
    close = difflib.get_close_matches(want, list(by_norm), n=most, cutoff=0.75)
    return list(dict.fromkeys([*contains, *[by_norm[c] for c in close]]))[:most]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text).lower())


__all__ = [
    "CLEAR_TAGS", "SHIELD_MAIN_HANDS", "asks_for_shield", "asks_unarmed", "clears_packs", "closest_skill_names", "diverse_shortlist", "family", "needs_shield",
    "order_for_playstyle", "resolve_playstyle", "resolve_weapon", "shield_main_hand", "weapon_from_words",
]  # fmt: skip
