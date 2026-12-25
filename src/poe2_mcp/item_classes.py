"""PoB2's item classes and the words players use for them, in one place.

PoB2 0.28 split two classes. A shield is a Buckler (Evasion), Targe (Armour and Evasion), Crest Shield (Armour and Energy
Shield) or Tower Shield (Armour) instead of a "Shield". A quarterstaff is a "Quarterstaff" instead of a "Staff" whose sub
type was "Warstaff", so "Staff" is now the caster staff only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

SHIELDS = ("Buckler", "Crest Shield", "Targe", "Tower Shield")
# For SQL: `item_class IN {SHIELD_SQL}`. Fixed text, so it is safe to put into a query.
SHIELD_SQL = "(" + ", ".join(f"'{name}'" for name in SHIELDS) + ")"
QUARTERSTAFF = "Quarterstaff"
STAFF = "Staff"

LUA = "TC_SHIELD_CLASSES = { " + ", ".join(f'["{name}"] = true' for name in SHIELDS) + " }\n"

_SHIELD_WORDS = frozenset({"shield", *(name.lower() for name in SHIELDS)})


_NOT_PLURAL = ("boots", "gloves", "focus")


def singular(word: str | None) -> str:
    """An item class word in lower case and in the singular: "Tower Shields" -> "tower shield", "quarterstaves" -> "quarterstaff"."""
    low = " ".join(str(word or "").split()).lower()
    if low in ("foci", "focuses"):
        return "focus"
    if low.endswith("staves"):
        return low.removesuffix("staves") + "staff"
    return low if low.endswith(_NOT_PLURAL) else low.removesuffix("s")


def is_shield(item_class: str | None) -> bool:
    """Whether this is a shield, by any of its class names or the plain word (which builds saved earlier hold)."""
    return str(item_class or "").strip().lower() in _SHIELD_WORDS


def usable_with(classes: Iterable[str]) -> frozenset[str]:
    """The item classes a skill works with, from PoB2's list for it. PoB2 0.28 writes only "Targe" for a skill that needs a
    Shield (Shield Charge, Resonating Shield), which a Crest Shield or Tower Shield is too. A Buckler is listed by name."""
    found = frozenset(classes)
    return found | {"Crest Shield", "Tower Shield"} if "Targe" in found else found


def is_quarterstaff(item_class: str | None) -> bool:
    return str(item_class or "").strip().lower() in ("quarterstaff", "warstaff")


def fits_request(weapon: str, worn: str | None, words: str = "") -> bool:
    """Whether a worn weapon class is the requested one. `words` is what the player wrote: a plain "staff" can be either staff."""
    if worn == weapon:
        return True
    return weapon == QUARTERSTAFF and worn == STAFF and not re.search(r"quarter|war", words, re.I)


def classes_for(word: str) -> tuple[str, ...]:
    """The item classes a player or an older guide means by one class word: "shield" is any of the four shields."""
    low = singular(word)
    if low == "shield":
        return SHIELDS
    if low in _SHIELD_WORDS:
        return (low.title(),)
    if is_quarterstaff(low):
        return (QUARTERSTAFF,)
    return (str(word).strip(),) if low else ()
