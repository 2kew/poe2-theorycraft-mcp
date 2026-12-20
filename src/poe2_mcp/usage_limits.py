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


# Supports whose bonus PoB2 counts on every use although each use spends something finite, or only some uses get it.
# Ambrosia: PoB2 sets ManaFlaskChargeConsumed from the flask's maximum charges on every use (sup_int.lua), so it
# counts a full flask each time. Charged Shots: PoB2 maps the damage stat and ignores "applies every 3 shots".
_FLASK_RE = re.compile(r"consume_%_of_maximum_(mana|life)_flask_charges_on_skill_use = (\d+)")
_EVERY_RE = re.compile(r"applies_every_X_(?:shots|uses|attacks) = (\d+)")
_MINION_DRAIN_RE = re.compile(r"support_minion_pact_user_life_%_removed_from_nearby_minion = (\d+)")
_SPENDS = {
    "SkillConsumesPowerChargesOnUse": "a Power Charge", "SkillConsumesFrenzyChargesOnUse": "a Frenzy Charge",
    "SkillConsumesEnduranceChargesOnUse": "an Endurance Charge", "ConsumesRage": "Rage",
}  # fmt: skip


class ConditionalSupport(NamedTuple):
    support: str
    kind: str  # "move", "combo", "glory" (see UsageLimit), "flask", "spends" or "every"
    amount: float
    resource: str = ""

    @property
    def condition(self) -> str:
        if self.kind in ("move", "combo", "glory"):
            return UsageLimit(self.support, self.kind, int(self.amount)).condition
        if self.kind == "flask":
            uses = 100.0 / self.amount if self.amount > 0 else 0.0
            return (
                f"each use spends {self.amount:g}% of your maximum {self.resource.title()} Flask charges, so a full flask "
                f"pays for about {uses:.1f} uses until it is refilled. PoB2 counts a full flask on every use"
            )
        if self.kind == "every":
            return f"only one use in every {self.amount:g} gets the bonus, but PoB2 counts it on every use"
        if self.resource == "minion life":
            return "each use needs a nearby minion with enough Life to pay the full drain. PoB2 cannot verify that supply"
        return f"each use spends {self.resource}, so the bonus needs a source that keeps generating it"

    def share_of_uses(self) -> float | None:
        """Upper bound on the share of uses that get the bonus, when the data says so."""
        if self.kind == "every" and self.amount > 0:
            return 1.0 / self.amount
        if self.kind == "flask" and self.amount > 0:
            return None  # depends on flask size and refills
        return None


def load_conditional_supports(conn: sqlite3.Connection) -> dict[str, ConditionalSupport]:
    """Lower-case support name -> why PoB2's figure for it is an unlimited best case, read from the indexed gem data.

    Covers the usage limits of `load_usage_limits`, flask-charge costs, skills spending charges, minion Life or
    Rage, and bonuses that apply only to one use in N."""
    out = {k: ConditionalSupport(v.support, v.kind, v.amount) for k, v in load_usage_limits(conn).items()}
    for name, stats, added in conn.execute(
        "SELECT name, stats_text, add_skill_types_json FROM gems WHERE gem_type = 'Support'"
    ).fetchall():
        key, text = str(name).lower(), stats or ""
        if key in out:
            continue
        if m := _FLASK_RE.search(text):
            out[key] = ConditionalSupport(str(name), "flask", float(m.group(2)), m.group(1))
        elif m := _EVERY_RE.search(text):
            out[key] = ConditionalSupport(str(name), "every", float(m.group(1)))
        elif m := _MINION_DRAIN_RE.search(text):
            out[key] = ConditionalSupport(str(name), "spends", float(m.group(1)), "minion life")
        else:
            spent = [what for t, what in _SPENDS.items() if f'"{t}"' in (added or "")]
            if spent:
                out[key] = ConditionalSupport(str(name), "spends", 1.0, " or ".join(spent))
    return out
