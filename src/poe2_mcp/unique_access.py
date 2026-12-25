"""Which uniques a budget may use (WP2), from game data only: required level, base level and where it drops.

No prices are fetched or shipped. A price is known only from the player's own optional JSON file; without it every unique
says "price not checked" and comes with a trade link."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


def allowed(
    conn: sqlite3.Connection, slot: str, level: int, price: str, limits: dict[str, Any], *, named: frozenset[str] = frozenset(), price_file: Path | None = None
) -> list[dict[str, Any]]:
    """The uniques the search may try in this slot, as ``{"name", "raw", "required_level", "source", "price", "wear"}``.

    `cheap`: none but the ones in `named` (the player owns or asks for them). `medium`: ordinary drop sources; the caller wears
    at most two. `expensive`: any. ``no_uniques`` always wins. With a total budget in `limits` and no known price, ``wear`` is
    False: the unique is offered as an option, never worn. Not written yet: it allows none."""
    return []
