"""Push a build as far as its level and budget allow: the shared core of the power search.

``push_build`` clones a build, runs the steps in ``STEPS`` in order while time is left, and returns the new build with a
receipt for every change that stayed. The core knows how to measure, score and accept; what to try lives in the packages.

How a package plugs in
----------------------
* WP1 fills ``normalise``, ``verify``, ``take_out`` and ``signature`` here, and ``power_tree`` (tree, packages, swaps).
* WP2 fills ``power_gear`` (gear and defence, uniques, anoint) and ``unique_access`` (which uniques a budget may use).
* WP3 fills ``power_skills`` (which hit counts, supports, Spirit and setup skills, earned conditions, the minion army).
* Reachable damage plugs in at two places here and nowhere else: ``estimate`` and ``confirm``.

A step is ``def step(ctx: Ctx) -> None``. Remove ``@stub`` when it does something; until then the driver skips it and says so.

Shortlist, then confirm
-----------------------
1. ``rank`` measures hundreds of changes at once and orders them by a cheap ``estimate``. It only decides what is worth
   trying. A ``Candidate`` whose ``gain`` is None is *unknown*: it stays in the list, and has to be tried to be judged.
2. ``commit`` (or ``try_change``) makes the change for real and ``confirm``s it with a full measurement of reachable damage.
   Only that measurement accepts a step and fills its receipt. Expect it to disagree with the estimate, and try the next one.
   A try costs about a second, up to three on a heavy build: plan the number of tries around that::

    def relink(ctx):
        changes = [{"groups": [{"index": ctx.main_group, "without": ["Heft"], "add": [{"name": "Brutality II", "level": 1}]}]}]
        for found in rank(ctx, changes)[:5]:                   # best first, only changes that pass every gate
            if try_change(ctx, found.change, {"area": "supports", "piece": "Brutality II", "instead_of": "Heft"}):
                break

Rules every step can rely on, and has to keep:

* ``ctx.build_id`` is the accepted build, ``ctx.row`` its measurement and ``ctx.damage`` its confirmed damage. After a commit
  all are new, and the numbers of skill groups may have moved: read them again (``ctx.main_group``), never keep them.
* A change is described once (see ``tc_measure_changes`` in lua_shims.py) and means the same for ``measure`` and ``apply``.
* ``None`` as a hit is immune to that damage; ``None`` as ``total_ehp`` is endless. Neither is zero.
* Check ``ctx.time_left()`` inside every loop. A step may stop at any point, because the accepted build is always whole.
* What the player wants left alone is in ``ctx.keep``; ask ``ctx.may_change(slot)`` before touching an item. ``commit`` refuses a
  build that touches it anyway, and one with another config, level or class: a condition only counts through ``Goal.config``.
* Any other session a step makes goes through ``clone`` and ``discard``, so nothing is left behind when a step fails.
"""

from __future__ import annotations

import importlib
import math
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from poe2_mcp import feel_audit, gearing, player_limits, reachable_damage
from poe2_mcp.pob_client import PoB2Client

Row = dict[str, Any]
Change = dict[str, Any]
Receipt = dict[str, Any]

BATCH = 400  # changes per call: a call holds the simulator, and one that runs into its time limit loses all of them
MIN_GAIN = 1e-4  # less than this is noise of the calculation, not a better build
EHP_KEPT = 0.95  # toughness and the biggest hit may give up this little, counted from the build the player gave
PHYS, ELEMENTS, CHAOS = "Physical", ("Fire", "Cold", "Lightning"), "Chaos"
_IMMUNE = 1e9
# What `keep` and `areas` may name. A slot name ("Ring 1", "Jewel 1234") is allowed in `keep` as well. "skills" and "supports"
# keep which gems are used, not their level or quality.
KEEP = frozenset({"gear", "weapon", "uniques", "tree", "supports", "skills", "jewels"})
AREAS = frozenset({"normalise", "hit", "gear", "tree", "packages", "swaps", "supports", "skills", "uniques", "anoint"})


# ---------------------------------------------------------------- damage


CONFIDENCE = ("measured", "derived", "estimated", "none")  # tightest first, as reachable_damage names them


@dataclass(frozen=True)
class Damage:
    """The confirmed damage of one real build on a lone boss, from ``confirm``.

    ``value`` None means nobody can say (confidence ``none``). It is not zero: zero is an answer, the main skill deals nothing
    until the build gets what ``needs`` names."""

    value: float | None
    sheet: float  # PoB2's own figure for the same build, limited by mana and life
    confidence: str
    low: float | None = None
    high: float | None = None
    assumptions: frozenset[str] = frozenset()  # what was guessed, without its numbers
    needs: Any = None
    limits: Any = None
    row: Row = field(default_factory=dict, repr=False)
    context: Any = field(default=None, repr=False)  # for ``estimate``

    @property
    def shown(self) -> float:
        """The number to score this build by on its own. Compare two builds with ``comparable`` instead."""
        return self.sheet if self.value is None else self.value


def _sheet(row: Row) -> float:
    """PoB2's damage of the counted hits, limited by mana and life. The other ticked skills count only for minions, which fight
    together; for the rest reachable damage decides itself which second skill fills the pauses."""
    total, others = float(row.get("dps") or 0), float(row.get("others_dps") or 0)
    return total if row.get("minion") else max(0.0, total - others)


def confirm(ctx: Ctx, build_id: str, context: Any = None) -> tuple[Row, Damage]:
    """The full measurement of a real build: its row, and what it can keep up on a boss. This decides what is accepted;
    ``estimate`` never does. With the `context` of the build it was changed from, the same number costs about half."""
    row, _ = measure(ctx, [], build_id=build_id)
    return row, _reach(ctx, build_id, row, context)


def _reach(ctx: Ctx, build_id: str, row: Row, context: Any = None) -> Damage:
    if context is None:
        context = reachable_damage.reach_context(ctx.client, build_id)
        found = reachable_damage.model(context, ctx.client.call("get_stats", build_id=build_id)["stats"])
    else:
        found = reachable_damage.remeasure(ctx.client, build_id, context)
    sheet = _sheet(row)
    # Reachable damage leaves mana and life out, so the share of a fight they last is applied to it.
    raw = float(row.get("combined_dps") if row.get("minion") else row.get("raw_dps") or 0)
    share = min(1.0, sheet / raw) if raw > 0 else 1.0
    value, span = found.get("reachable_boss_dps"), found.get("range") or [None, None]
    low, high = (None if x is None else float(x) * share for x in span)
    guessed = frozenset(re.sub(r"[\d.,]+", "#", str(a)) for a in found.get("assumptions") or [])
    return Damage(
        None if value is None else float(value) * share, sheet, str(found.get("confidence") or "none"), low, high, guessed,
        found.get("needs"), found.get("limits"), row, context,
    )  # fmt: skip


def comparable(before: Damage, after: Damage) -> tuple[float, float]:
    """The damage of both builds for one comparison, so that `after` never wins because less is known about it.

    * Without a number on either side damage cannot be the reason to change: a loss PoB2 shows counts, a gain does not.
    * When `after` is known less well than `before`, or guesses something `before` did not, its low end counts."""
    if before.value is None or after.value is None:
        return before.shown, before.shown * min(1.0, after.sheet / before.sheet if before.sheet > 0 else 1.0)
    looser = CONFIDENCE.index(after.confidence) > CONFIDENCE.index(before.confidence) or after.assumptions - before.assumptions
    return before.value, min(after.value, after.value if after.low is None else after.low) if looser else after.value


def estimate(base: Damage, row: Row) -> float | None:
    """A cheap guess of the damage of a measured change to the build `base` was confirmed on, for ordering a shortlist only.

    None means unknown: keep the candidate and measure it for real, never read it as 0 or as "no change". The guess scales the
    confirmed damage by the change in PoB2's figure and in ``effective_factor``, which is wrong where a second skill or several hits
    of the skill carry the damage. There it is mostly None, and all candidates have to be tried in the order of PoB2's figure."""
    if base.value is None:
        return comparable(base, Damage(None, _sheet(row), "none"))[1]  # already known: damage cannot be the reason
    old, new = (reachable_damage.effective_factor(_candidate(r), base.context) for r in (base.row, row))
    if not old or new is None or base.sheet <= 0:
        return None  # a skill that deals nothing on its own may have just got what it needs
    return base.value * (_sheet(row) / base.sheet) * (new / old)


def _candidate(row: Row) -> dict[str, Any]:
    keys = ("combined_dps", "main_skill_name", "main_skill_stat_set_index", "cast_rate", "hit_speed", "speed", "minion")
    return {"offense": {k: row.get(k) for k in keys}}


# ---------------------------------------------------------------- objective


@dataclass(frozen=True)
class Condition:
    """A condition the build provides itself, from ``power_skills.earned_conditions``."""

    uptime: float  # share of a boss fight, 0 to 1
    source: str  # what grants it, for the receipt
    config: Mapping[str, Any] = field(default_factory=dict)  # PoB2 config inputs that switch it on at its real strength


def utility(x: float | None, floor: float, good: float, great: float) -> float:
    """Concave log scale: 1.6 per e-fold up to the floor, 1 to good, 0.5 to great, 0.15 above. None is immune."""
    x, total = max(_IMMUNE if x is None else float(x), 1.0), 0.0
    for low, high, slope in ((1.0, floor, 1.6), (floor, good, 1.0), (good, great, 0.5), (great, math.inf, 0.15)):
        if x > low:
            total += slope * math.log(min(x, high) / low)
    return total


@dataclass(frozen=True)
class Goal:
    """What "better" means for a stage: ``score`` ranks builds, ``gates`` says what a change may never cost.

    U = D + 0.65 f(physical hit) + 0.25 f(smallest elemental hit / 1.6) + 0.08 f(chaos hit) + 0.10 ln(EHP) - missing resistance,
    with D = half f(ordinary damage) + half f(damage with the conditions the build provides itself) and f = ``utility`` on
    the stage's own targets. One point of U is about a 2.7-fold gain between floor and good, so 0.01 is about 1% damage."""

    stage: str
    conditions: Mapping[str, Condition] = field(default_factory=dict)

    @property
    def targets(self) -> dict[str, float]:
        return feel_audit.STAGE_TARGETS[self.stage]

    @property
    def config(self) -> dict[str, Any]:
        """The config inputs of every earned condition together."""
        return {k: v for c in self.conditions.values() for k, v in c.config.items()}

    @property
    def uptime(self) -> float:
        """The share of a fight in which all of them hold at once, never more than the rarest one. Leave a condition with a low
        share out of `conditions` rather than let it drag the others down."""
        return min((min(max(c.uptime, 0.0), 1.0) for c in self.conditions.values()), default=0.0)

    def setup_damage(self, row: Row, ordinary: float) -> float:
        """`ordinary` with the conditions the build provides itself, for their share of the fight."""
        plain = float(row.get("dps") or 0)
        if not row.get("setup") or plain <= 0:
            return ordinary
        return ordinary * (1 + self.uptime * (float(row["setup"]["dps"]) / plain - 1))

    def score(self, row: Row, ordinary: float) -> float:
        """U of a measured row with this much ordinary damage: from ``comparable`` to judge a build, from ``estimate`` to order a
        shortlist. The row itself does not say how much of PoB2's damage is reachable."""
        need = self.targets
        dps = need["dps_floor"], need["dps_good"], need["dps_great"]
        hit = need["max_hit_floor"], need["max_hit_good"], need["max_hit_great"]
        elemental = _smallest(row, ELEMENTS)
        return (
            0.5 * utility(ordinary, *dps) + 0.5 * utility(self.setup_damage(row, ordinary), *dps)
            + 0.65 * utility(_hit(row, PHYS), *hit)
            + 0.25 * utility(None if elemental is None else elemental / 1.6, *hit)
            + 0.08 * utility(_hit(row, CHAOS), *hit)
            + 0.10 * math.log(max(_ehp(row), 1.0))
            - 0.012 * sum(self._missing(row, kind) for kind in ELEMENTS)
            - 0.004 * self._missing(row, CHAOS)
        )  # fmt: skip

    def _resistance_goal(self, kind: str) -> float:
        return self.targets["chaos_res_floor" if kind == CHAOS else "ele_res_floor"]

    def _missing(self, row: Row, kind: str) -> float:
        if _hit(row, kind) is None:
            return 0.0  # immune
        return max(0.0, self._resistance_goal(kind) - float(row["resists"][kind]))

    def gates(self, before: Row, after: Row) -> list[str]:
        """Why `after` may not replace `before`, in words; empty when it may. A build that already breaks a gate may not get
        worse there. ``commit`` asks twice, against the accepted build and against the one the player gave, so small losses
        do not add up."""
        if after.get("error"):
            return [str(after["error"])]
        out = []
        if after.get("orphans"):
            out.append(f"{len(after['orphans'])} passives would no longer be connected")
        if float(after["spirit"]) < min(0.0, float(before["spirit"])) - 1e-6:
            out.append(f"Spirit would be overspent by {-float(after['spirit']):.0f}")
        had = before.get("unmet") or {}
        for attribute, short in (after.get("unmet") or {}).items():
            if float(short) > float(had.get(attribute, 0)) + 1e-6:
                out.append(f"{float(short):.0f} {attribute} short of a requirement")
        extra = before.get("too_many") or {}
        for name, over in (after.get("too_many") or {}).items():
            if float(over) > float(extra.get(name, 0)):
                out.append(f"{name} is counted {float(over):.0f} more times than the character can have it")
        for kind in (*ELEMENTS, CHAOS):
            if _hit(after, kind) is None:
                continue
            old = _IMMUNE if _hit(before, kind) is None else float(before["resists"][kind])
            if float(after["resists"][kind]) < min(self._resistance_goal(kind), old) - 1e-6:
                out.append(f"{kind} resistance would fall to {float(after['resists'][kind]):.0f}%")
        hit_before, hit_after = (_IMMUNE if h is None else h for h in (_hit(before, PHYS), _hit(after, PHYS)))
        if hit_after < min(self.targets["max_hit_floor"], EHP_KEPT * hit_before) - 1e-6:
            out.append(f"the biggest physical hit it survives would fall to {hit_after:,.0f}")
        if _ehp(after) < EHP_KEPT * _ehp(before) - 1e-6:
            out.append(f"toughness would fall by {100 * (1 - _ehp(after) / _ehp(before)):.0f}%")
        return out


def _hit(row: Row, kind: str) -> float | None:
    """The biggest hit of this type the character survives. None is immune."""
    value = row["hits"].get(kind) if "hits" in row else row.get("phys_max_hit") if kind == PHYS else 0.0
    return None if value is None else float(value)


def _smallest(row: Row, kinds: Iterable[str]) -> float | None:
    return min((h for k in kinds if (h := _hit(row, k)) is not None), default=None)


def _ehp(row: Row) -> float:
    value = row["total_ehp"] if "total_ehp" in row else row.get("ehp", 0.0)
    return _IMMUNE if value is None else float(value)


# ---------------------------------------------------------------- state


@dataclass
class Ctx:
    """The state of one push. Only ``commit``, ``retarget`` and ``adopt`` may change `build_id`, `row`, `damage`, `goal` and `parts`."""

    client: PoB2Client
    conn: sqlite3.Connection
    build_id: str  # the accepted build
    skill: str  # the main skill
    level: int
    price: str  # a key of gearing.PRICES
    stage: str  # a key of feel_audit.STAGE_TARGETS
    limits: dict[str, Any]  # player_limits.normalize_limits
    keep: frozenset[str]  # KEEP words and slot names the player wants left alone
    goal: Goal
    deadline: float  # time.monotonic()
    notes: list[str] = field(default_factory=list)  # for the player: what was skipped or is not certain
    refused: list[str] = field(default_factory=list)  # what was tried for real and not accepted, with the reason
    receipts: list[Receipt] = field(default_factory=list)  # one per accepted change, in order
    row: Row = field(default_factory=dict)  # the accepted build, measured
    damage: Damage = Damage(None, 0.0, "none")  # the accepted build, confirmed
    start: Row = field(default_factory=dict)  # the build the player gave, measured
    # (stat set, weight) of the hits that count, at most two, the one selected in the build first
    parts: list[tuple[int, float]] = field(default_factory=list)
    fixed: dict[str, str] = field(default_factory=dict)  # slot -> why its item stays (a worn unique, a corrupted item)
    allowed: frozenset[str] = frozenset()  # areas the caller named; "uniques" here lets worn uniques be replaced
    shared: dict[str, Any] = field(default_factory=dict)  # measurements one step leaves for another, by step name
    sessions: set[str] = field(default_factory=set)  # sessions made on the way, deleted at the end

    def time_left(self) -> float:
        return self.deadline - time.monotonic()

    def stats(self) -> dict[str, Any]:
        """get_stats of the accepted build."""
        return self.client.call("get_stats", build_id=self.build_id)["stats"]

    @property
    def main_group(self) -> int:
        """The skill group of the main skill, read from the build because ids move."""
        return next(int(g["index"]) for g in self.stats().get("skills") or [] if g.get("is_main"))

    def may_change(self, slot: str) -> bool:
        """Whether the item in this slot may be changed at all."""
        kinds = {slot, slot.split(" Jewel Socket")[0], "jewels" if slot.startswith("Jewel ") else "gear"}
        if slot.startswith("Weapon"):
            kinds.add("weapon")
        return not kinds & self.keep and slot not in self.fixed

    def score(self) -> float:
        return self.goal.score(self.row, self.damage.shown)


Step = Callable[[Ctx], None]


def stub(step: Any) -> Any:
    """Marks a step that is not written yet. The driver skips it and names it in the notes."""
    step.stub = True
    return step


# ---------------------------------------------------------------- measuring and accepting


def measure(ctx: Ctx, changes: Sequence[Change], *, build_id: str | None = None, full: bool = True, want_raw: bool = False) -> tuple[Row, list[Row]]:
    """(the build as it is, one row per change), exactly as PoB2 would calculate them; the build is not touched.

    A change that cannot be made has a row ``{"error": why}``; ``Goal.gates`` turns that into a refusal. ``full`` False leaves
    out the other skills ticked for Full DPS: many times faster on a minion army, but only for comparing rows of the
    same call. With earned conditions in the goal each row also gets ``setup``, the damage with those conditions on."""
    args: dict[str, Any] = {"build_id": build_id or ctx.build_id, "drafting": True, "row_errors": True, "full": full}
    if ctx.parts:
        args["parts"] = [list(p) for p in ctx.parts]
    base, rows = _batches(ctx, list(changes), {**args, "want_raw": want_raw})
    if config := ctx.goal.config:
        # The condition is added to each change, and the build itself is the first of these rows.
        buffed = [{**c, "config": {**(c.get("config") or {}), **config}} for c in ({}, *changes)]
        _, setups = _batches(ctx, buffed, {**args, "damage_only": True})
        for row, setup in zip([base, *rows], setups, strict=True):
            if setup.get("error"):
                row.setdefault("error", setup["error"])
            else:
                row["setup"] = setup
    return base, rows


def _batches(ctx: Ctx, changes: list[Change], args: dict[str, Any]) -> tuple[Row, list[Row]]:
    base: Row | None = None
    rows: list[Row] = []
    for i in range(0, max(len(changes), 1), BATCH):
        got = ctx.client.call("measure_changes", changes=changes[i : i + BATCH], request_timeout=600, **args)
        base = base or got["baseline"]
        rows += got["results"]
    return base or {}, rows


@dataclass(frozen=True)
class Candidate:
    """One change of a shortlist. ``gain`` is an estimate of U, or None when it is unknown and has to be tried."""

    change: Change
    row: Row
    gain: float | None
    order: float  # where it stands in the list; for an unknown one the gain PoB2's own figure would give


def rank(ctx: Ctx, changes: Sequence[Change], *, full: bool = True, min_gain: float = MIN_GAIN) -> list[Candidate]:
    """The shortlist: changes that pass every gate and look at least `min_gain` better, best first, and every unknown one.
    Nothing is decided here. Try the best few with ``try_change``, which measures them properly."""
    base, rows = measure(ctx, changes, full=full)
    anchor = ctx.damage
    if not full:  # the same confirmed build, seen without the other ticked skills
        anchor = replace(anchor, sheet=_sheet(base), row=base)
    now = ctx.goal.score(base, anchor.shown)
    found = []
    for change, row in zip(changes, rows, strict=True):
        if ctx.goal.gates(base, row):
            continue
        guess = estimate(anchor, row)
        if guess is None:
            sheet = anchor.shown * (_sheet(row) / anchor.sheet if anchor.sheet > 0 else 1.0)
            found.append(Candidate(change, row, None, ctx.goal.score(row, sheet) - now))
        elif (gain := ctx.goal.score(row, guess) - now) >= min_gain:
            found.append(Candidate(change, row, gain, gain))
    return sorted(found, key=lambda c: -c.order)


def clone(ctx: Ctx, build_id: str | None = None) -> str:
    """A copy to work on. It is deleted at the end unless it became the accepted build."""
    new = str(ctx.client.call("clone_build", source_build_id=build_id or ctx.build_id)["build_id"])
    ctx.sessions.add(new)
    return new


def discard(ctx: Ctx, build_id: str) -> None:
    ctx.sessions.discard(build_id)
    ctx.shared.get("shapes", {}).pop(build_id, None)
    ctx.client.call("delete_session", build_id=build_id)


def apply(ctx: Ctx, change: Change) -> str:
    """A copy of the accepted build with this change made for real, for ``commit``. Raises when the change cannot be made."""
    new = clone(ctx)
    try:
        ctx.client.call("apply_change", build_id=new, change=change)
    except Exception:
        discard(ctx, new)
        raise
    return new


def commit(ctx: Ctx, new_build_id: str, receipt: Receipt, *, min_gain: float = MIN_GAIN) -> bool:
    """Accept `new_build_id` if it passes the gates and the player's limits and raises U by `min_gain`; delete the loser.

    The build is measured as it really is, with ``confirm``; what a shortlist thought of it does not matter. On success the
    receipt is completed with ``damage_pct``, ``hit_pct``, ``confidence`` and ``damage_range``, and kept. `receipt` needs ``area``
    and ``piece``; see ``RECEIPT_FIELDS``. On refusal ``ctx.refused`` says why."""
    if missing := {"area", "piece"} - receipt.keys():
        raise ValueError(f"A receipt needs {', '.join(sorted(missing))}.")
    if unknown := receipt.keys() - set(RECEIPT_FIELDS):
        raise ValueError(f"Unknown receipt field(s): {', '.join(sorted(unknown))}.")
    ctx.sessions.add(new_build_id)
    if reasons := _touched(ctx, new_build_id):  # cheap, so before anything is calculated
        ctx.refused.append(f"{receipt['piece']}: {'; '.join(reasons)}")
        discard(ctx, new_build_id)
        return False
    row, found = confirm(ctx, new_build_id, ctx.damage.context)
    reasons = list(dict.fromkeys([*ctx.goal.gates(ctx.row, row), *ctx.goal.gates(ctx.start, row)]))
    if not reasons:
        reasons = _limit_breaks(ctx, new_build_id)
    before = ctx.row
    old, new = comparable(ctx.damage, found)
    gain = ctx.goal.score(row, new) - ctx.goal.score(before, old)
    if not reasons and gain < min_gain:
        reasons = ["it measured no better on the finished build" + ("" if found.value is not None else ", and how much of its damage is reachable is not known")]
    if reasons:
        ctx.refused.append(f"{receipt['piece']}: {'; '.join(reasons)}")
        discard(ctx, new_build_id)
        return False
    _accept(ctx, new_build_id, row)
    ctx.receipts.append({
        **dict.fromkeys(RECEIPT_FIELDS), "needs": [], **receipt,
        "damage_pct": _pct(ctx.goal.setup_damage(row, new), ctx.goal.setup_damage(before, old)), "hit_pct": _pct(_hit(row, PHYS), _hit(before, PHYS)),
        "confidence": found.confidence, "damage_range": None if found.low is None else [found.low, found.high],
    })  # fmt: skip
    return True


# One receipt per accepted change. `because` comes from the take-out test on the finished build, not from the search.
RECEIPT_FIELDS = ("area", "slot", "piece", "price", "instead_of", "damage_pct", "hit_pct", "confidence", "damage_range", "because", "needs")


def try_change(ctx: Ctx, change: Change, receipt: Receipt, *, min_gain: float = MIN_GAIN) -> bool:
    """``apply`` and ``commit`` in one. A change PoB2 refuses is noted, not raised."""
    try:
        new = apply(ctx, change)
    except RuntimeError as exc:
        ctx.refused.append(f"{receipt.get('piece')}: {exc}")
        return False
    return commit(ctx, new, receipt, min_gain=min_gain)


def retarget(ctx: Ctx, *, conditions: Mapping[str, Condition] | None = None, parts: Sequence[tuple[int, float]] | None = None) -> None:
    """Change what is counted (the earned conditions, the hits of the main skill) and measure the build and its start again,
    so that scores stay comparable. Never call it because a condition would look better: only what the build earns counts, and
    not on a ``branch``: its scores would no longer compare with the build it left."""
    if parts is not None:
        if len(parts) > 2:
            raise ValueError("At most two hits of the main skill can be counted.")
        ctx.parts = [(int(s), float(w)) for s, w in parts]
    if conditions is not None:
        ctx.goal = replace(ctx.goal, conditions=dict(conditions))
    ctx.row, ctx.damage = confirm(ctx, ctx.build_id)
    ctx.start, _ = measure(ctx, [], build_id=ctx.shared["start_build"])


def branch(ctx: Ctx, new_build_id: str) -> Ctx:
    """A second search that starts from `new_build_id`, a build that may still be worse (a keystone whose gear is not there
    yet). Run steps on it, then ``adopt`` or ``discard`` its build. It shares the time limit and the player's own start."""
    ctx.sessions.add(new_build_id)
    row, found = confirm(ctx, new_build_id)
    shared = {k: v for k, v in ctx.shared.items() if k != "shapes"}
    return replace(ctx, build_id=new_build_id, row=row, damage=found, receipts=[], notes=[], refused=[], fixed=dict(ctx.fixed), shared=shared)


def adopt(ctx: Ctx, other: Ctx, receipt: Receipt, *, min_gain: float = MIN_GAIN) -> bool:
    """Accept a branch if its build beats the accepted one. Its own receipts follow the one given."""
    if not commit(ctx, other.build_id, receipt, min_gain=min_gain):
        return False
    ctx.receipts += other.receipts
    ctx.notes += other.notes
    ctx.refused += other.refused
    return True


def _accept(ctx: Ctx, build_id: str, row: Row) -> None:
    # The next comparison needs this build's own context and everything it assumes; ``remeasure`` leaves parts of both out.
    damage = _reach(ctx, build_id, row)
    old, ctx.build_id, ctx.row, ctx.damage = ctx.build_id, build_id, row, damage
    if old != ctx.shared.get("start_build"):  # the start is measured again when the goal changes
        discard(ctx, old)


@dataclass(frozen=True)
class _Shape:
    """What a build is made of, read from its file, so that it does not matter how a candidate was made."""

    character: tuple[str | None, ...]  # level, class, ascendancies
    config: dict[str, str]
    worn: dict[str, str]  # slot (or "Jewel <passive>") -> item text
    passives: dict[str, str]  # passive -> weapon set and chosen attribute or option
    links: dict[str, list[tuple[str, ...]]]  # active gem -> the supports of each link it is in
    skills: tuple[str, ...]  # the active gems the player socketed, not what items and passives grant
    settings: dict[str, float]  # "gem, stages" and "gem, mines" -> how the player says it is used


def _shape(client: PoB2Client, build_id: str, support_gems: frozenset[str]) -> _Shape:
    from xml.etree import ElementTree

    root = ElementTree.fromstring(client.call("export_build", build_id=build_id)["xml"])
    find = lambda tag: x if (x := root.find(tag)) is not None else ElementTree.Element(tag)  # noqa: E731

    def active(parent: Any, tag: str, attribute: str) -> Any:
        sets = parent.findall(tag)
        return next((x for x in sets if x.get("id") == parent.get(attribute)), sets[0] if sets else parent)

    build, tree, items = find("Build"), find("Tree"), find("Items")
    specs = tree.findall("Spec")
    spec = specs[min(int(tree.get("activeSpec") or 1), len(specs)) - 1] if specs else tree
    text = {i.get("id"): "\n".join(line.strip() for line in (i.text or "").strip().splitlines()) for i in items.iter("Item")}
    worn = {str(x.get("name")): x.get("itemId") for x in active(items, "ItemSet", "activeItemSet").findall("Slot")}
    worn |= {f"Jewel {x.get('nodeId')}": x.get("itemId") for x in spec.iter("Socket")}

    passives = dict.fromkeys(filter(None, (spec.get("nodes") or "").split(",")), "")
    marks = [(tag, x.get("nodes")) for tag in ("WeaponSet1", "WeaponSet2", "WeaponSet3") for x in spec.findall(tag)]
    marks += [(key, x.get(key)) for x in spec.iter("AttributeOverride") for key in ("strNodes", "dexNodes", "intNodes")]
    marks += [(f"option {x.get('effectId')}", x.get("nodeId")) for x in spec.iter("VariantOverride")]
    for mark, ids in marks:
        for passive in (ids or "").split(","):
            if passive in passives:
                passives[passive] += f" {mark}"

    links: dict[str, list[tuple[str, ...]]] = {}
    skills: list[str] = []
    settings: dict[str, float] = {}
    for group in active(find("Skills"), "SkillSet", "activeSkillSet").findall("Skill"):
        gems = [g for g in group.findall("Gem") if group.get("enabled") != "false" and g.get("enabled") != "false"]
        supports = tuple(sorted(str(g.get("nameSpec")) for g in gems if (g.get("variantId") or g.get("nameSpec")) in support_gems))
        for gem in gems:
            name = str(gem.get("nameSpec"))
            if (gem.get("variantId") or gem.get("nameSpec")) in support_gems:
                continue
            links.setdefault(name, []).append(supports)
            if group.get("source") in (None, "nil"):
                skills.append(name)
            for word, key in (("stages", "skillStageCount"), ("mines", "skillMineCount")):
                if (value := gem.get(key) or "nil") != "nil":
                    settings[f"{name}, {word}"] = max(float(value), settings.get(f"{name}, {word}", 0.0))
    return _Shape(
        (build.get("level"), build.get("className"), build.get("ascendClassName"), spec.get("secondaryAscendClassId")),
        {str(x.get("name")): str(x.get("number") or x.get("string") or x.get("boolean")) for x in active(find("Config"), "ConfigSet", "activeConfigSet").findall("Input")},
        {slot: text[item] for slot, item in worn.items() if item in text}, passives,
        {name: sorted(found) for name, found in links.items()}, tuple(sorted(skills)), settings,
    )  # fmt: skip


def _shape_of(ctx: Ctx, build_id: str) -> _Shape:
    """The shape of a build, remembered: the accepted build and the start are compared with every candidate."""
    if "support_gems" not in ctx.shared:
        ctx.shared["support_gems"] = frozenset(r[0] for r in ctx.conn.execute("SELECT variant_id FROM gems WHERE gem_type = 'Support' UNION SELECT name FROM gems WHERE gem_type = 'Support'"))
    known = ctx.shared.setdefault("shapes", {})
    if build_id not in known:
        known[build_id] = _shape(ctx.client, build_id, ctx.shared["support_gems"])
    return known[build_id]


def _touched(ctx: Ctx, build_id: str) -> list[str]:
    """What this build changes that a search may never change, or that the player wants left alone."""
    ctx.shared.get("shapes", {}).pop(build_id, None)  # a branch was read when it began
    new, old, start = (_shape_of(ctx, b) for b in (build_id, ctx.build_id, ctx.shared["start_build"]))
    out = []
    if new.character != start.character:
        out.append("the level, class or ascendancy is another one")
    if changed := sorted(k for k in {*new.config, *start.config} if new.config.get(k) != start.config.get(k)):
        out.append(f"it changes the config ({', '.join(changed)}), which is an assumption and not a better build")
    if changed := sorted(k for k, value in new.settings.items() if k.split(", ")[0] in old.links and value > old.settings.get(k, 0)):
        out.append(f"it only counts more of a skill that is already there ({'; '.join(changed)})")
    if changed := sorted(s for s in {*new.worn, *old.worn} if new.worn.get(s) != old.worn.get(s) and not ctx.may_change(s)):
        out.append(f"it changes what has to stay: {', '.join(f'{s} ({ctx.fixed[s]})' if s in ctx.fixed else s for s in changed)}")
    if "tree" in ctx.keep and new.passives != old.passives:
        out.append("the passive tree has to stay")
    if "skills" in ctx.keep and new.skills != old.skills:
        out.append("the skills have to stay")
    if "supports" in ctx.keep and any(new.links[name] != links for name, links in old.links.items() if name in new.links):
        out.append("the supports have to stay")
    return out


def _limit_breaks(ctx: Ctx, build_id: str) -> list[str]:
    """What the player ruled out. A limit the given build already broke in the same words is no reason to refuse."""
    if not ctx.limits:
        return []

    def errors(build: str) -> list[str]:
        stats = ctx.client.call("get_stats", build_id=build)["stats"]
        return [f["message"] for f in player_limits.check_limits(ctx.limits, None, stats, conn=ctx.conn) if f["severity"] == "error"]

    found = errors(build_id)
    already = errors(ctx.build_id) if found else []
    return [m for m in found if m not in already]


def _pct(after: float | None, before: float | None) -> float:
    if after is None or before is None or before <= 0:
        return 0.0
    return round(100 * (after / before - 1), 1)


# ---------------------------------------------------------------- the steps


@dataclass(frozen=True)
class StepSpec:
    number: str
    area: str  # what `areas` names
    where: str  # "module:function"
    seconds: float  # not started with less time left than this
    kept_by: tuple[str, ...] = ()  # words in `keep` that switch it off
    campaign: bool = True  # runs below level 65
    repeats: bool = True  # runs again in a second round


STEPS: tuple[StepSpec, ...] = (
    StepSpec("0", "normalise", "power:normalise", 2, repeats=False),
    StepSpec("1", "hit", "power_skills:choose_hits", 3, repeats=False),
    StepSpec("2", "gear", "power_gear:gear_and_layers", 8, ("gear",)),
    StepSpec("3", "tree", "power_tree:replan", 5, ("tree",)),
    StepSpec("3b", "packages", "power_tree:structural_packages", 10, ("tree",), campaign=False, repeats=False),
    StepSpec("4", "swaps", "power_tree:exact_swaps", 4, ("tree",)),
    StepSpec("5", "supports", "power_skills:relink", 8, ("supports",)),
    StepSpec("6", "skills", "power_skills:spirit_and_setup", 10, ("skills",), campaign=False),
    StepSpec("7", "uniques", "power_gear:uniques", 15, ("gear",)),
    StepSpec("8", "swaps", "power_tree:swaps_after_uniques", 5, ("tree",)),
    StepSpec("8b", "anoint", "power_gear:anoint", 3, ("gear", "Amulet"), campaign=False),
)
_SECOND_ROUND_SECONDS, _SECOND_ROUND_GAIN = 60.0, 0.03
_VERIFY_SECONDS = 5.0  # kept back for the last step


@stub
def normalise(ctx: Ctx) -> None:
    """Step 0 (WP1): 20% quality on weapon and armour, 20 gem quality on the main skill, attributes settled. Gems keep their
    level; corrupted 21/23 gems only at `expensive`, and named as such."""


@stub
def verify(ctx: Ctx) -> None:
    """Step 9 (WP1), always run: export, import into a clean session, compare every number with ``ctx.row`` (0.5%), check
    every item with ``gear_validation.validate_raw_item``, ``audit_unparsed_mods`` and ``upgrades.spirit_check``. A failed check
    goes back to the build before the last receipt and says so."""


@stub
def take_out(ctx: Ctx) -> None:
    """Receipts (WP1): fills ``because`` of every receipt from the finished build measured without that piece (each unique,
    keystone, notable cluster, support, setup skill), so the reason does not depend on the order things were found in."""


def signature(ctx: Ctx) -> dict[str, Any] | None:
    """The two pieces worth most together (WP1), or None when no pair reaches 5%:
    ``{"pieces": [a, b], "together_pct": x, "text": "..."}``. ln D + ln D(without both) - ln D(without a) - ln D(without b), on
    the finished build, over the 16 pieces that matter most. Two ordinary multipliers score 0. Not written yet."""
    return None


def _resolve(where: str) -> Any:
    module, name = where.split(":")
    if module == "power":
        return globals()[name]
    return getattr(importlib.import_module(f"poe2_mcp.{module}"), name)


def _run(ctx: Ctx, name: str, step: Any, log: list[dict[str, Any]]) -> None:
    if getattr(step, "stub", False):
        log.append({"step": name, "result": "not built yet"})
        return
    started, before, taken = time.monotonic(), ctx.score(), len(ctx.receipts)
    entry: dict[str, Any] = {"step": name, "result": "done"}
    try:
        step(ctx)
    except Exception as exc:  # The accepted build is whole at any point, so a failed step costs only itself.
        entry["result"] = "failed"
        ctx.notes.append(f"Step {name} stopped early: {exc}")
    entry |= {"seconds": round(time.monotonic() - started, 1), "changes": len(ctx.receipts) - taken, "gain": round(ctx.score() - before, 4)}
    log.append(entry)


def _wanted(ctx: Ctx, spec: StepSpec, areas: frozenset[str] | None) -> str | None:
    """Why a step does not run, or None when it does."""
    if areas is not None and spec.area not in areas:
        return "not asked for"
    if kept := ctx.keep & set(spec.kept_by):
        return f"left alone: {', '.join(sorted(kept))}"
    if ctx.level < 65 and not spec.campaign:
        return "not in the campaign"
    if spec.area == "uniques" and ctx.limits.get("no_uniques"):
        return "the player wants no uniques"
    if ctx.time_left() < spec.seconds + _VERIFY_SECONDS:
        return "no time left"
    return None


def _fixed_items(client: PoB2Client, build_id: str, allow_uniques: bool) -> dict[str, str]:
    """Slots whose item stays: a worn unique, a corrupted item, a jewel with a radius. The player chose them, a corrupted item
    cannot be changed, and what a radius does depends on the passives around it. WP2 adds items with unfamiliar lines."""
    from xml.etree import ElementTree

    root = ElementTree.fromstring(client.call("export_build", build_id=build_id)["xml"])
    items = root.find("Items")
    if items is None:
        return {}
    text = {i.get("id"): (i.text or "") for i in items.iter("Item")}
    current = next((s for s in items.findall("ItemSet") if s.get("id") == items.get("activeItemSet")), items)
    worn = {str(s.get("name")): str(s.get("itemId")) for s in current.findall("Slot")}
    tree = root.find("Tree")
    specs = tree.findall("Spec") if tree is not None else []
    active = int((tree.get("activeSpec") if tree is not None else None) or 1)
    if len(specs) >= active:
        worn |= {f"Jewel {s.get('nodeId')}": str(s.get("itemId")) for s in specs[active - 1].iter("Socket")}
    out = {}
    for slot, item in worn.items():
        lines = [line.strip() for line in text.get(item, "").splitlines()]
        if "Corrupted" in lines:
            out[slot] = "corrupted"
        elif any(line.startswith("Radius:") for line in lines):
            out[slot] = "a jewel with a radius"
        elif "Rarity: UNIQUE" in lines and not allow_uniques:
            out[slot] = "a worn unique"
    return out


def push_build(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    *,
    main_skill: str | None = None,
    price: str = "medium",
    stage: str | None = None,
    player_limits: dict[str, Any] | None = None,
    keep: set[str] | None = None,
    areas: set[str] | None = None,
    seconds: float = 170.0,
) -> dict[str, Any]:
    """Raise a build as far as its level and price allow, and return a new build. The given one is never changed.

    ``main_skill``: the skill to push, by default the build's own. ``price``: cheap, medium or expensive. ``stage``: a
    ``feel_audit`` stage, by default the one of this level and price. ``keep``: what to leave alone, any of ``KEEP`` or
    slot names. ``areas``: run only these of ``AREAS``; naming "uniques" also allows worn uniques to be replaced. Level, class
    and ascendancy never change. When `seconds` run out the build found so far is returned; it is always complete.

    Result: ``build_id`` (new), ``given_build_id``, ``skill``, ``level``, ``price``, ``stage``, ``before`` and ``after`` (rows of
    ``measure`` with ``score``, ``damage``, ``damage_range``, ``confidence`` and ``damage_with_setup``), ``conditions``, ``receipts``,
    ``signature``, ``steps`` (what ran, how long, what it gained), ``notes``, ``not_used`` (what was tried and refused, with the reason) and ``seconds``."""
    started = time.monotonic()
    ctx, named = _open(client, conn, build_id, main_skill, price, stage, player_limits, keep, areas, seconds)
    log: list[dict[str, Any]] = []
    finished = False
    first = ctx.damage
    try:
        for round_number in (1, 2):
            before = ctx.score()
            for spec in STEPS:
                if round_number == 2 and not spec.repeats:
                    continue
                name = f"{spec.number} {spec.area}"
                if why := _wanted(ctx, spec, named):
                    log.append({"step": name, "result": f"skipped: {why}"})
                    continue
                _run(ctx, name, _resolve(spec.where), log)
            if ctx.level < 65 or ctx.time_left() < _SECOND_ROUND_SECONDS or ctx.score() - before < _SECOND_ROUND_GAIN:
                break
        for name, step in (("receipts", take_out), ("9 verify", verify)):
            _run(ctx, name, step, log)
        if any(entry["result"] == "not built yet" for entry in log):
            ctx.notes.append("Not every step of the search is built yet: " + ", ".join(e["step"] for e in log if e["result"] == "not built yet") + ".")
        if ctx.damage.confidence == "none":
            ctx.notes.append(f"How often {ctx.skill} can really be used is not known, so no change was made for its damage.")
        elif ctx.damage.needs:
            ctx.notes.append(f"Alone on a boss {ctx.skill} needs something this build does not supply: {ctx.damage.needs}.")
        result = {
            "build_id": ctx.build_id, "given_build_id": build_id, "skill": ctx.skill, "level": ctx.level, "price": price, "stage": ctx.stage,
            "before": None, "after": _shown(ctx, ctx.row, ctx.damage),
            "conditions": {k: {"uptime": c.uptime, "source": c.source} for k, c in ctx.goal.conditions.items()},
            "receipts": ctx.receipts, "signature": signature(ctx), "steps": log, "notes": ctx.notes, "not_used": ctx.refused,
            "seconds": round(time.monotonic() - started, 1),
        }  # fmt: skip
        result["before"] = _shown(ctx, ctx.start, first)
        finished = True
        return result
    finally:
        for session in ctx.sessions - ({ctx.build_id} if finished else set()):
            try:
                client.call("delete_session", build_id=session)
            except Exception:  # the simulator is gone, and the session with it
                pass


def _open(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, main_skill: str | None, price: str, stage: str | None,
    limits: dict[str, Any] | None, keep: set[str] | None, areas: set[str] | None, seconds: float,
) -> tuple[Ctx, frozenset[str] | None]:  # fmt: skip
    """Check the request and open the search on a copy of the build."""
    if price not in gearing.PRICES:
        raise ValueError(f"Unknown price {price!r}. Choose from {', '.join(gearing.PRICES)}.")
    if stage is not None and stage not in feel_audit.STAGE_TARGETS:
        raise ValueError(f"Unknown stage {stage!r}. Choose from {', '.join(feel_audit.STAGE_TARGETS)}.")
    if areas is not None and (unknown := set(areas) - AREAS):
        raise ValueError(f"Unknown area(s): {', '.join(sorted(unknown))}. Choose from {', '.join(sorted(AREAS))}.")
    limits = player_limits.normalize_limits(limits)
    given = client.call("get_stats", build_id=build_id)["stats"]
    slots = set(gearing._SLOTS) | set(given.get("equipment") or {})
    if unknown := {k for k in keep or () if k not in KEEP | slots and not k.startswith("Jewel ")}:
        raise ValueError(f"Unknown thing(s) to keep: {', '.join(sorted(unknown))}. Choose from {', '.join(sorted(KEEP))}, or a slot name.")
    groups = given.get("skills") or []
    index, name = _find_skill(groups, main_skill)
    level = int(given["character"]["level"])
    named = None if areas is None else frozenset(areas)
    work = str(client.call("clone_build", source_build_id=build_id)["build_id"])
    try:
        if not next(g for g in groups if g["index"] == index).get("is_main"):
            client.call("apply_change", build_id=work, change={"groups": [{"index": index, "main": True}]})
        stage = stage or gearing.stage_for(level, price)
        ctx = Ctx(client, conn, work, name, level, price, stage, limits, frozenset(keep or ()), Goal(stage), time.monotonic() + seconds)
        ctx.shared["start_build"] = work
        ctx.sessions.add(work)
        ctx.allowed = named or frozenset()
        ctx.fixed = _fixed_items(client, work, "uniques" in ctx.allowed and "uniques" not in ctx.keep)
        ctx.row, ctx.damage = confirm(ctx, work)
        ctx.start = ctx.row
    except BaseException:
        client.call("delete_session", build_id=work)
        raise
    return ctx, named


def _find_skill(groups: list[dict[str, Any]], wanted: str | None) -> tuple[int, str]:
    """(group index, name) of the main skill, or of the one the caller names."""

    def active(group: dict[str, Any]) -> list[str]:
        return [str(g["name"]) for g in group.get("gems") or [] if g.get("name") and not g.get("support")]

    main = next((g for g in groups if g.get("is_main") and active(g)), None)
    if wanted is None:
        if main is None:
            raise ValueError("The build has no main skill. Give it one, or name it with main_skill.")
        return int(main["index"]), active(main)[0]
    for group in ([main] if main else []) + groups:
        for name in active(group):
            if name.lower() == wanted.strip().lower():
                return int(group["index"]), name
    raise ValueError(f"The build has no skill called {wanted!r}. It has: {', '.join(n for g in groups for n in active(g)) or 'none'}.")


def _shown(ctx: Ctx, row: Row, found: Damage) -> dict[str, Any]:
    """A row for the result. ``damage`` None is unknown; ``dps`` is PoB2's own figure."""
    setup = None if found.value is None else ctx.goal.setup_damage(row, found.value)
    return {
        **{k: v for k, v in row.items() if k not in ("setup", "raw")}, "score": round(ctx.goal.score(row, found.shown), 4), "damage": found.value,
        "damage_range": None if found.low is None else [found.low, found.high], "confidence": found.confidence, "damage_with_setup": setup,
    }  # fmt: skip
