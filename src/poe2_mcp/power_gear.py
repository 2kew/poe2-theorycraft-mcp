"""Gear steps of the power search (WP2). How a step works: see the docstring of ``power``.

Ask ``ctx.may_change(slot)`` before touching an item. ``gearing.PRICES[ctx.price]`` gives the affix tier and the number of mods.
An item that is rebuilt keeps its enchant, anoint, runes and quality."""

from __future__ import annotations

from poe2_mcp.power import Ctx, stub


@stub
def gear_and_layers(ctx: Ctx) -> None:
    """Step 2: measure every affix of every slot, choose the mods of all slots together for the resistances of the stage and the
    most U, and polish with exact swaps. Compare the defence layers the attributes allow. Commit the whole set once, as one
    change with ``items``. Also add slots whose item has lines the search does not know to ``ctx.fixed``."""


@stub
def uniques(ctx: Ctx) -> None:
    """Step 7: measure the uniques ``unique_access.allowed`` gives for this price and level, refit the rest of the gear around the
    best ones, and keep one only if it beats the best rare in that slot by 0.02 U after both were refitted
    (``commit(..., min_gain=0.02)``). The receipt has ``price`` "not checked", and quotes that comparison."""


@stub
def anoint(ctx: Ctx) -> None:
    """Step 8b: choose the anoint of the amulet again on the finished build (``{"slot": "Amulet", "anoint": "<notable>"}``)."""
