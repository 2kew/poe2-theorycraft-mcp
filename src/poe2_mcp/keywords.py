"""The game's own definitions of its keywords (Impale, Neurotoxin, Pre-mitigation...), so nobody has to guess a rule.

The packaged copy comes from the client's keyword popups. A newer local datamine replaces it.
"""

from __future__ import annotations

import difflib
import functools
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

PACKAGED = Path(__file__).with_name("keyword_definitions.json")
_LINK_RE = re.compile(r"\[([^\]|]+)(?:\|([^\]]+))?\]")


def _local_copy() -> Path:
    from poe2_mcp.config import DATA_DIR

    return DATA_DIR / "datamine" / "keyword_definitions.json"


def _plain(text: str) -> str:
    """`[Hit|Hits]` -> `Hits`, `[Chaos]` -> `Chaos`."""
    return _LINK_RE.sub(lambda m: m.group(2) or re.sub(r"(?<=[a-z])(?=[A-Z])", " ", m.group(1)), text).strip()


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


@functools.lru_cache(maxsize=1)
def load_keywords() -> dict[str, dict[str, Any]]:
    """{keyword id: {term, definition, related}} with links turned into plain text."""
    raw: dict[str, Any] = {}
    for path in (PACKAGED, _local_copy()):
        try:
            raw.update(json.loads(path.read_text(encoding="utf-8"))["keywords"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return {
        key: {
            "term": row["term"],
            "definition": _plain(row["definition"]),
            "related": list(dict.fromkeys(m.group(1) for m in _LINK_RE.finditer(row["definition"]) if m.group(1) != key)),
        }
        for key, row in raw.items()
    }


@functools.lru_cache(maxsize=1)
def _by_name() -> dict[str, str]:
    names: dict[str, str] = {}
    for key, row in load_keywords().items():
        names.setdefault(_key(row["term"]), key)
    for key in load_keywords():
        names[_key(key)] = key
    return names


def lookup(term: str) -> dict[str, Any] | None:
    """One definition by name or id. Plurals work."""
    names = _by_name()
    wanted = _key(term)
    for candidate in (wanted, wanted.removesuffix("s"), wanted + "s", wanted.removesuffix("es")):
        if candidate and candidate in names:
            return load_keywords()[names[candidate]]
    return None


def explain(terms: list[str]) -> dict[str, Any]:
    """Definitions for each term, plus close matches for the ones the game does not define."""
    found: dict[str, Any] = {}
    unknown: dict[str, list[str]] = {}
    all_terms = {row["term"].lower(): row["term"] for row in load_keywords().values()}
    for term in terms:
        row = lookup(term)
        if not row and re.fullmatch(r"(?:endurance|frenzy|power) charges?", term.strip(), re.I):
            row = lookup("Charges")
        if row:
            found[row["term"]] = {"definition": row["definition"], "related": row["related"]}
        else:
            low = term.strip().lower()
            near = [name for text, name in all_terms.items() if low and low in text]
            near += [all_terms[t] for t in difflib.get_close_matches(low, list(all_terms), n=5)]
            near += [row["term"] for word in low.split() if (row := lookup(word))]
            unknown[term] = list(dict.fromkeys(near))[:6]
    # damage_not_counted sorts lines into groups such as "Extra hits". Those names are this tool's, not the game's.
    from poe2_mcp.damage_coverage import MECHANIC_NAMES

    groups = {name.lower(): name for name in MECHANIC_NAMES}
    ours = {term: groups[term.strip().lower()] for term in list(unknown) if term.strip().lower() in groups}
    for term in ours:
        del unknown[term]
    out: dict[str, Any] = {"definitions": found, "not_defined_by_the_game": unknown}
    if ours:
        out["group_names_of_damage_not_counted"] = {
            term: f"'{name}' is a group in damage_not_counted, not a game keyword. Read the lines listed under it and look up the game words in them "
            "(for example Projectile, Chain, Shock, Curse); each line names the item, passive or gem it comes from."
            for term, name in ours.items()
        }
    # "Unbound" is only explained by the skill Unbound Avatar, and "Avidity" is the name of a passive.
    if unknown and (skills := _skills_named(list(unknown))):
        out["explained_by_these_skills"] = skills
    if unknown and (passives := _passives_named(list(unknown))):
        out["names_of_passives"] = passives
    return out


def _skills_named(terms: list[str]) -> dict[str, str]:
    from poe2_mcp.config import DB_PATH

    out: dict[str, str] = {}
    try:
        with sqlite3.connect(DB_PATH) as conn:
            for term in terms:
                if len(term.strip()) >= 4:
                    out |= dict(conn.execute(
                        "SELECT name, description || ' ' || replace(stats_text, char(10), '; ') FROM gems WHERE INSTR(' ' || LOWER(name) || ' ', ' ' || ? || ' ') > 0 AND description != '' LIMIT 3",
                        (term.strip().lower(),),
                    ).fetchall())
    except sqlite3.Error:
        pass
    return {name: text[:500] for name, text in out.items()}


def _passives_named(terms: list[str]) -> dict[str, str]:
    from poe2_mcp.config import DB_PATH

    out: dict[str, str] = {}
    try:
        with sqlite3.connect(DB_PATH) as conn:
            for term in terms:
                out |= dict(conn.execute("SELECT name, replace(stats_text, char(10), '; ') FROM passives WHERE LOWER(name) = ? AND stats_text != '' LIMIT 1", (term.strip().lower(),)).fetchall())
    except sqlite3.Error:
        pass
    return out


def mentioned(text: str, among: tuple[str, ...]) -> list[str]:
    """Which of these keywords a text names, in the given order."""
    # Items say "Wither" and "Empowers", the keywords are Withered and Empowered.
    return [term for term in among if re.search(rf"\b{re.escape(term.removesuffix('ed'))}(?:s|ed)?\b", text, re.IGNORECASE)]
