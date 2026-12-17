"""The game's own definitions of its keywords (Impale, Neurotoxin, Pre-mitigation...), so nobody has to guess a rule.

The packaged copy comes from the client's keyword popups. A newer local datamine replaces it.
"""

from __future__ import annotations

import difflib
import functools
import json
import re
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
        if row:
            found[row["term"]] = {"definition": row["definition"], "related": row["related"]}
        else:
            low = term.strip().lower()
            near = [name for text, name in all_terms.items() if low and low in text]
            near += [all_terms[t] for t in difflib.get_close_matches(low, list(all_terms), n=5)]
            near += [row["term"] for word in low.split() if (row := lookup(word))]
            unknown[term] = list(dict.fromkeys(near))[:6]
    return {"definitions": found, "not_defined_by_the_game": unknown}


def mentioned(text: str, among: tuple[str, ...]) -> list[str]:
    """Which of these keywords a text names, in the given order."""
    # Items say "Wither" and "Empowers", the keywords are Withered and Empowered.
    return [term for term in among if re.search(rf"\b{re.escape(term.removesuffix('ed'))}(?:s|ed)?\b", text, re.IGNORECASE)]
