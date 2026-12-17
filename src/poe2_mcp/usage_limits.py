"""Supports that PoB2 counts at full value although the skill cannot be used freely.

Hit and Run gives 40% more skill speed but blocks the skill until you have moved 10 metres. PoB2 applies the
speed and ignores the block, so it can report several times the damage a player can deal.
"""

from __future__ import annotations

import re
import sqlite3
from typing import NamedTuple

BASE_MOVE_UNITS_PER_SECOND = 37.0  # Player base speed. 10 units are 1 metre.

_MOVE_RE = re.compile(r"skill_unusable_until_moved_X_distance = (\d+)")
_GLORY_RE = re.compile(r"active_skill_requires_X_glory = (\d+)")
_COMBO_RE = re.compile(r"support_combo_finisher_required_number_of_combo_stacks = (\d+)")


class UsageLimit(NamedTuple):
    support: str
    kind: str  # "move", "combo" or "glory"
    amount: int

    @property
    def condition(self) -> str:
        if self.kind == "move":
            return f"the skill cannot be used again until you move {self.amount / 10:g} metres"
        if self.kind == "glory":
            return f"each use needs {self.amount} Glory, which has to be built up in the fight first"
        return f"each use needs {self.amount} Combo, built with hits from other attacks"

    def max_uses_per_second(self, movement_speed_mod: float = 1.0) -> float | None:
        """Upper limit while running without a pause, or None when it depends on the other attacks."""
        if self.kind != "move" or self.amount <= 0:
            return None
        return BASE_MOVE_UNITS_PER_SECOND * max(0.0, movement_speed_mod) / self.amount


def load_usage_limits(conn: sqlite3.Connection) -> dict[str, UsageLimit]:
    """Lower-case support name -> its limit, read from the indexed gem stats."""
    out: dict[str, UsageLimit] = {}
    for name, stats in conn.execute("SELECT name, stats_text FROM gems WHERE gem_type = 'Support'").fetchall():
        for kind, pattern in (("move", _MOVE_RE), ("combo", _COMBO_RE), ("glory", _GLORY_RE)):
            m = pattern.search(stats or "")
            if m:
                out[str(name).lower()] = UsageLimit(str(name), kind, int(m.group(1)))
    return out
