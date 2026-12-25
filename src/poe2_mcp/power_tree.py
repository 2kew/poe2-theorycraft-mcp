"""Passive tree steps of the power search (WP1). How a step works: see the docstring of ``power``."""

from __future__ import annotations

from poe2_mcp.power import Ctx, stub


@stub
def replan(ctx: Ctx) -> None:
    """Step 3: measure every reachable passive once per distinct text, plan the tree again within the same points, and commit
    plans that move at most a few passives at a time. Settle the attributes of travel passives before a plan is scored.

    Jewel sockets, rare jewels and keystones whose downside PoB2 measures are part of it. In the campaign at most 8 passives of
    the given tree may be refunded (20 at the step into maps), listed in the receipt in the order to refund them. Trees are
    changed with ``{"nodes": [...], "drop": [...], "attributes": {id: "str"}}``; a row with ``orphans`` is refused by the gates."""


@stub
def structural_packages(ctx: Ctx) -> None:
    """Step 3b: keystones that need a second change to be worth anything (Giant's Blood and a second two-hander, Hollow Palm
    and no weapon). Measure path, keystone and change in one call, open the best with ``power.branch``, run steps 2 to 4 on it
    and ``power.adopt`` it if it ends higher. Only from 40 passive points."""


@stub
def exact_swaps(ctx: Ctx) -> None:
    """Step 4: drop one branch and take another, measured in one call, until no pair gains."""


@stub
def swaps_after_uniques(ctx: Ctx) -> None:
    """Step 8: ``exact_swaps`` and ``power_skills.relink`` again, only if a receipt since step 7 has the area ``uniques``."""
