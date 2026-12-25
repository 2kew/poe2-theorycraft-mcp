"""Skill steps of the power search (WP3). How a step works: see the docstring of ``power``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from poe2_mcp.power import Condition, Ctx, stub


@stub
def choose_hits(ctx: Ctx) -> None:
    """Step 1: which hits of the main skill count for the shortlist, at most two, weighted by the share of its damage each
    really delivers. Set them with ``power.retarget(ctx, parts=[(stat_set, weight), ...])``, with the earned conditions in the
    same call. Only the shortlist uses them; reachable damage decides by itself what a fight allows."""


@stub
def relink(ctx: Ctx) -> None:
    """Step 5: fill the main link again. ``optimizer.optimize_supports(..., fill_slots=n, full_dps=False)`` measures every support
    once and fills from the best 35. A draft was linked before it had a tree and gear, from a list cut by keyword, so a fresh
    fill on the finished build can find much more. Lineage supports only at `expensive`, named as rare drops."""


@stub
def spirit_and_setup(ctx: Ctx) -> None:
    """Step 6: spend the free Spirit as a whole (a knapsack over measured options), then curses, marks and other setup skills. A
    button has to add at least 8% and fit ``max_buttons``. After each commit read ``earned_conditions`` again and ``retarget``."""


def earned_conditions(stats: Mapping[str, Any], groups: list[dict[str, Any]]) -> dict[str, Condition]:
    """The enemy and player conditions this build provides itself, from measured facts, with uptime, source and the PoB2 config
    that switches each on at its real strength. Never one the build cannot cause, never Frozen, Heavy Stunned or Pinned
    on a boss. `groups` is ``stats["skills"]`` of the skills to count. Not written yet: it claims nothing."""
    return {}


def choose_army(ctx: Ctx, spirit_limit: float | None = None, max_buttons: int | None = None) -> list[dict[str, Any]]:
    """Which minions to summon next to the main one, replacing ``drafting._add_minions``, with the same rows. Link each kind
    alone, share one shortlist of minion supports, choose the kinds together for the free Spirit, and measure the best two
    armies once each. Search with ``measure(..., full=False)``. Not written yet."""
    raise NotImplementedError("choose_army is part of WP3")
