"""Deterministic, event-driven encounter simulator for PoE2 build profiles.

This is an abstract timing and resource model, not a replay of real gameplay.
It takes a flat build profile (expected damage per use, costs, pools, recovery)
and a scenario (targets, time limit, forced movement, incoming hits) and plays
the fight out on a continuous clock:

* Continuous processes (regeneration, flask recovery, flask charge gain, damage
  over time, life degeneration) are integrated exactly between events.
* Discrete events (use completion, incoming hits, flask, curse, DoT and shock
  expiry, pack deaths) are processed in time order. Events that share an
  instant are processed before a use that completes at that instant.
* Chances (dodge, block, shock) are rolled from seeded streams, one stream per
  mechanism, so the same inputs and seed always give the same result.

Inputs are validated by the caller. This module only clamps values that would
otherwise stall the event loop and reports every clamp in ``clamped_inputs``.
See ``ASSUMPTIONS`` for the modelling choices.
"""

from __future__ import annotations

import heapq
import math
import numbers
import random
from collections import deque
from dataclasses import dataclass
from typing import Any

__all__ = [
    "simulate", "ASSUMPTIONS", "COMPOUND_ASSUMPTIONS", "WARD_ASSUMPTIONS", "ES_RECHARGE_ASSUMPTIONS", "POISON_ASSUMPTIONS", "BITE_ASSUMPTIONS", "PHASE_ASSUMPTIONS", "SIGIL_ASSUMPTIONS", "KINDS", "TIME_FIELDS",
    "BASIC_ATTACK_ASSUMPTIONS", "BASIC_ATTACK_FIELDS", "START_RESOURCE_ASSUMPTIONS", "START_RESOURCE_FIELDS", "MODEL",
    "PACE_ASSUMPTIONS", "PACE_TIME_FIELD",
]

MODEL = "abstract_encounter_v1"

EPS = 1e-9  # time tolerance, seconds
TOL = 1e-7  # resource comparison tolerance
LIFE_MARGIN = 1e-6  # life left after paying a life cost must exceed this
DEATH_LIFE = 1e-9  # life at or below this is death
MIN_ACTION_SECONDS = 1e-3  # shorter actions are clamped so the loop always advances
MIN_INTERVAL_SECONDS = 1e-3  # shorter incoming hit intervals are clamped
MAX_OPERATIONS = 200_000  # hard bound on loop iterations for one encounter
MAX_TRACE = 5_000  # hard bound on trace entries whatever trace_limit asks for
MAX_SPENDER_CHARGES = 1  # charges the combo loop can hold
MAX_POISON_STACKS = 8  # poison limit above this is clamped (bounds the per-application cost)
MAX_POISON_ENTRIES = 512  # hard bound on stored, still-relevant poisons
POISON_RECENT_WINDOW = 4.0  # seconds of the player's poison history that set a new poison's duration
POISON_RECENT_CAP = 10  # recent applications counted at most (durations table has entries 0..10)
POISON_DURATION_MIN, POISON_DURATION_MAX = 0.01, 3600.0  # same bounds as encounter_runner's Interval
MAX_BITE_AFTER_STABS = 10_000  # bite_after_stabs above this is refused
BITE_CONVERSIONS = ("all", "strongest")

KINDS = ("mapping", "rare", "boss", "pinnacle", "emergency")
NO_ADD_KINDS = frozenset({"boss", "pinnacle"})  # single target fights: no kill charges from adds

_TIME_BUCKETS = (
    "main_action",
    "builder_action",
    "curse_cast",
    "sigil_cast",
    "mana_wait",
    "life_wait",
    "cooldown_wait",
    "fuel_wait",
    "window_wait",
    "movement",
    "dodge_wait",
    "dodge_roll",
    "travel",
    "phase_wait",
    "stalled",
    "basic_attack",  # appended last so earlier fields keep their order; zero unless use_basic_attack is on
)
TIME_FIELDS = tuple(f"{b}_seconds" for b in _TIME_BUCKETS)  # sum to elapsed_seconds (plus pace_wait_seconds if paced)
BASIC_ATTACK_FIELDS = frozenset({"skill", "hit", "action_seconds", "mana_leech", "life_leech"})
BASIC_ATTACK_EXCLUDED = ("combo", "poison", "sigil", "curse", "channel")  # profile blocks refused with a basic attack

# "pace" (voluntary mana pacing, opt-in) is last so an equal real mana or cooldown block names the wait instead.
_REASON_ORDER = ("mana", "life", "fuel", "cooldown", "window", "dodge", "no_damage", "pace")
# Pacing idle has its own bucket outside _TIME_BUCKETS: it is reported as PACE_TIME_FIELD only when pacing is on, so
# TIME_FIELDS + pace_wait_seconds sum to elapsed_seconds then, and the disabled output keeps its exact shape.
_PACE_BUCKET = "pace_wait"
PACE_TIME_FIELD = f"{_PACE_BUCKET}_seconds"
_REASON_BUCKET = {
    "pace": _PACE_BUCKET,
    "mana": "mana_wait",
    "life": "life_wait",
    "cooldown": "cooldown_wait",
    "fuel": "fuel_wait",
    "window": "window_wait",
    "dodge": "dodge_wait",
    "no_damage": "stalled",
}
# Viper's Bite presses use builder_action: poison profiles cannot have a combo builder, so the bucket is free and
# TIME_FIELDS stay unchanged.
_ACTION_BUCKET = {"main": "main_action", "builder": "builder_action", "curse": "curse_cast", "sigil": "sigil_cast",
                  "bite": "builder_action"}
SIGIL_POSITIONS = ("return", "leave")

_ES_NO_RECHARGE = "Energy shield does not recharge. "
_ES_POOL_ASSUMPTION = (
    "Incoming physical damage scales linearly with the full usable pool "
    "relative to phys_max_hit. Energy shield absorbs damage first."
)

ASSUMPTIONS = (
    "Expected-value simulation. Direct damage lands when a use completes.",
    "Costs are paid when a use starts; a life cost is never paid if it would leave the character at zero life.",
    "Leech gives rate x use duration on each completed use that deals damage, capped at the pool maximum.",
    _ES_NO_RECHARGE + _ES_POOL_ASSUMPTION,
    "Incoming hits only arrive while a target is engaged, every incoming_interval from engagement, never while travelling.",
    "Each incoming hit is pre-rolled for dodge; a dodge roll occupies [hit, hit + dodge_seconds] and the player does not "
    "start a use that would overlap a planned roll. Hits that are not dodged roll block, then damage.",
    "Each engagement starts a cycle of period_seconds whose first active_seconds allow uses; a use must finish inside the "
    "window. DoT, curses, regeneration and flasks keep running during forced movement.",
    "Flasks are instant to use, are not reused while their recovery is running, and are drunk when the pool is below its "
    "threshold or the next main use is unaffordable. Charges are capped at capacity.",
    "Kill charges (per_kill x kills_per_pack) arrive when a pack dies; boss and pinnacle fights have no adds, so none.",
    "A curse is cast when the target has none, becomes active delay seconds after the cast finishes, lasts seconds, "
    "replaces the main hit and DoT dps while active, and is lost when the target dies.",
    "Combo loop: a slam may shock; a siphon is used only on a target that stays shocked until the siphon finishes, it "
    "consumes the shock and grants one charge (max one); the next slam spends it for extra_hit.",
    "Ordinary debuffs refresh on completed uses and end when the target dies.",
    "The main skill cooldown starts when the use starts. Packs are fought one at a time; a use in progress when its "
    "target dies is cancelled. Overkill damage is not counted.",
    "Use durations and incoming intervals under 1 ms are clamped to 1 ms so the clock always advances.",
)

WARD_ASSUMPTIONS = (
    "Runic Ward: ward is the usable, non-bypassed Ward maximum and starts full. The linear incoming physical hit "
    "scales with the full pool: raw x (life + ES + ward) / phys_max_hit, because PoB2's physical maximum hit already "
    "includes Ward. A hit at exactly phys_max_hit is lethal from full pools.",
    "Taken damage drains energy shield first, then life down to 1, then ward, then the last life (PoB2 CalcDefence "
    "order). Life below 1 is never raised to 1, so ward then absorbs from the first point. Damage past every pool "
    "is overkill.",
    "Ward regenerates at ward_regen per second, capped at the ward maximum, on the same continuous clock as other "
    "regeneration, including during forced movement, travel and pauses between phases.",
    "Ward never pays life costs and never absorbs net life degeneration: life costs and degeneration reduce life "
    "only, and degeneration that reaches zero life is death whatever ward remains. damage_taken includes ward damage.",
)

ES_RECHARGE_ASSUMPTIONS = (
    "Energy shield recharge (es_recharge): energy shield starts full at its maximum. It recharges at a constant rate "
    "(points per second) once delay seconds have passed since the last damaging incoming hit, and only while it is "
    "below cap (at most the maximum); recharge stops at cap and never lowers energy shield that is above it.",
    "Every incoming hit that is neither dodged nor blocked and deals damage restarts the delay, even when energy "
    "shield is already empty. Dodged or blocked hits, costs and net life degeneration (modelled as life loss) do not "
    "restart it. The fight starts with no delay running.",
    "Recharge runs on the same continuous clock as regeneration, including during uses, forced movement, travel and "
    "pauses between phases; within an interval only the part after the delay recharges. A hit is processed after "
    "the recharge up to its instant, so energy shield regained by then absorbs it. The measured delay stays fixed. "
    "Conditional changes to the delay, uninterrupted recharge, shield costs and degeneration are omitted.",
)

CHANNEL_ASSUMPTIONS = (
    "Fuel-limited channel: each pulse spends its own duration of fuel when it starts. A new channel needs "
    "at least min_fuel_seconds and enough fuel and time for its minimum channel duration (whole pulses) before a dodge.",
    "Fuel is gained only from mana spent on other simulated skills at fuel_per_mana seconds per "
    "mana, never while channelling, capped at max_fuel_seconds. Mana spent on skills outside the simulation is not counted.",
    "A channel continues only while pulses follow each other with no gap; any other action, wait, dodge, window end or "
    "kill breaks it and the damage ramp restarts from its first step.",
    "Ramp steps are measured at whole seconds channelled and applied from the second a pulse starts in (a lower step "
    "between measurements). Without compounding each completed pulse refreshes one damage over time at the "
    "step's dps, which then runs to the end of its duration after the channel stops; a weaker refresh replaces a stronger one.",
)

COMPOUND_ASSUMPTIONS = (
    "Compounding Ignite: one uninterrupted channel is one use of the skill. It applies an Ignite every interval_seconds "
    "of channelling (not scaled by cast speed), the first one interval after the channel starts, and every application "
    "is assumed to Ignite. Each application removes the Ignite from earlier in the same use and replaces it with one of "
    "the step's Ignite dps multiplied by the number of applications so far in that use.",
    "Each Ignite starts on its own interval boundary, even between pulses, and expires after dot_seconds. "
    "The current curse changes damage taken while an Ignite is burning, including after the channel stops.",
    "A new channel starts a new use with a count of one. Ignites from an earlier use are not removed; only the strongest "
    "Ignite still running deals damage. All Ignites end when the target dies. Only the Ignite is compounded; the "
    "skill's own burning is not.",
)


PHASE_ASSUMPTIONS = (
    "Phased boss: the target's life is split into the given phases, fought in order. Each phase is a fresh life bar; "
    "damage beyond what a phase has left is lost (overkill), never carried into the next phase.",
    "When a phase breaks, its damage over time, curse (active or pending) and Shock end, a use in progress is "
    "cancelled, a channel breaks and its ramp restarts, and the incoming hit and movement window clocks restart when "
    "the next phase engages. Breaking a phase is not a kill: no kill credit and no flask charges from it.",
    "During a pause between phases there is no target and no incoming hits, and the player takes no actions. Time "
    "still passes: regeneration, degeneration, active flask recovery, flask use, flask charge gain and the skill "
    "cooldown continue, and stored fuel, mana, life, energy shield and spender charges are kept.",
    "Only the death of the final phase counts as the boss kill. Phase lives and pauses are scenario inputs, not "
    "measured boss data.",
)


SIGIL_ASSUMPTIONS = (
    "Sigil of Power: never assumed active before the fight. It is cast on the first opportunity, before the curse, "
    "when it is off cooldown, affordable (mana and life) and its cast (action_seconds, including any weapon swap) fits "
    "the movement window and does not overlap a planned dodge; otherwise the other actions go first. It is not cast "
    "while a Sigil the player is standing in is still running, and only when the main skill can deal damage.",
    "Stored uses start full and recharge one at a time from the start of the cast. The Sigil starts at stage one when the cast "
    "finishes and lasts seconds from then. It needs a target: there is none while travelling or between phases, and a "
    "kill or phase break ends it (the next pack or phase needs a new cast).",
    "Stages: mana actually paid by a simulated action that starts while the player stands in the Sigil (main skill, "
    "builder, curse) accumulates towards the next stage; free actions add nothing. A spending action can gain at most "
    "one stage, and gains are at least stage_delay apart (the cast counts as the first). Accumulated mana carries over "
    "but is capped at one stage's worth (mana_per_stage), so excess spending is discarded rather than banked, and "
    "nothing accumulates at the last stage. A mana_per_stage of 0 gains a stage on every paying action.",
    "Stage multipliers are separate for hits and damage over time when measured separately; "
    "builder hits are not scaled. The multiplier is fixed when damage is applied: a hit when it lands, a damage over "
    "time when it is applied or refreshed, and each compounded Ignite when it is applied. An Ignite applied inside the "
    "Sigil keeps its bonus after the Sigil ends, and a damage over time applied before the Sigil does not gain it until "
    "it is refreshed. The curse is a separate multiplier and is unchanged.",
    "In leave mode the first dodge or forced movement ends the benefit. After cooldown a new cast replaces the "
    "old circle at stage one. In return mode uptime includes movement and dodge time.",
    "Mana paid for the Sigil counts as mana spent on another skill for channel fuel.",
)


POISON_ASSUMPTIONS = (
    "Viper Strike direct stabs: each completed press attempts every hand in list order. A hand lands with hit_chance "
    "for its average mitigated hit, then poisons with poison_chance. hit is the expected total used only to decide to "
    "attack. Each landed hand grants its flat on-hit recovery. Leech is PoB2's average per press, adjusted for "
    "the chance of at least one damaging hit and paid only on such presses.",
    "Every poison lasts its duration from its application and keeps dealing damage until its own expiry; only the "
    "limit strongest unexpired poisons deal damage (limit clamped to 8). Weaker poisons are discarded only once enough "
    "later, at least as strong poisons outlast them, so the damage dealt is unchanged.",
    "A poison applied while the target has no unexpired poison uses first_dps (the opening bonus), any other uses "
    "repeat_dps. With a roll, each poison's dps is scaled by a linear sample of the hit's pre-mitigation range "
    "(crit range with crit_chance) divided by the range's probability-weighted mean; the direct hit is not scaled.",
    "Poison damage keeps running during forced movement, dodge rolls and resource waits and can kill a target while a "
    "use is in progress. Poisons end when a phase breaks or the target dies.",
    "Not modelled: distance-based damage changes, stealth or ambush burst, and other skills' poisons.",
)

POISON_RECENT_ASSUMPTIONS = (
    "Poison durations come from durations_by_recent_count, a table of 11 durations measured outside this simulator "
    "(the simulator does not derive it; it checks only that entry 0 equals poison seconds and every entry lies "
    "between 0.01 and 3600 seconds). A poison's duration is fixed when it is applied: entry n, where n is "
    "the number of successful poison applications by the player in the previous four seconds, capped at 10. An "
    "application exactly four seconds old is not counted; the earlier hand of the same stab is. The encounter "
    "starts with no history.",
    "Every successful application counts toward later durations, whether or not it deals damage (outranked by the "
    "limit, discarded, or on an earlier target). The history belongs to the player: it carries across kills, travel "
    "and phase breaks and ages in real time, while the poisons themselves end with their target.",
    "Poisons expire independently, so a later poison can expire before an earlier one. A weaker poison is discarded "
    "only once limit poisons at least as strong will also last at least as long; a short strong poison never "
    "discards a weaker one that outlasts it.",
)

BITE_ASSUMPTIONS = (
    "Viper's Bite (opt-in with bite_after_stabs): after that many completed Viper Strike presses on the current "
    "target, one Bite is used when at least one regular poison will still be unexpired when the Bite lands; "
    "otherwise, or while the Bite cannot start (resources, window, planned dodge), presses continue and the Bite is "
    "offered again. Each Bite is its own action with its own duration, costs, leech and on-hit recovery, and resets "
    "the press count whether or not it lands. Its time is reported in builder_action_seconds (poison profiles have no "
    "builder) and in poison.bite.action_seconds; it is not a main use.",
    "Bite hands roll to land like Viper Strike hands, from their own seeded stream; the Bite strike itself inflicts no "
    "poison. Leech is the average per press divided by the chance of at least one damaging hand and paid only on such "
    "presses. If no hand lands nothing is converted. If any hand lands, conversion happens once at impact: 'all' "
    "converts every unexpired regular poison, including weaker ones outside the limit; 'strongest' converts only "
    "the limit strongest (ties to the later expiry) and the rest stay regular.",
    "Each converted poison becomes a Necrotic Poison with its rolled dps, refreshed to its own original full duration "
    "from the Bite's impact. Necrotic Poisons all deal damage, without limit, and do not count toward or occupy the "
    "regular limit; existing Necrotic Poisons are never converted or refreshed again. Conversion is not a new "
    "application: it adds nothing to the recent-application history, applications or dot_applications. A target "
    "with only Necrotic Poison counts as poisoned, so the next Viper Strike poison uses repeat_dps.",
    "While Bite is enabled weaker regular poisons are kept (not discarded) so a later Bite can convert them; at most "
    "512 regular and 512 Necrotic entries are stored, dropping the weakest past that (capped counters). Kills and "
    "phase breaks end both kinds of poison and reset the press count.",
    "Not modelled: the Serpent (heavily poisoned threshold, its two hits and extra Necrotic Poison), stealth, ambush "
    "or other burst, and Bite's lunge distance.",
)

BASIC_ATTACK_ASSUMPTIONS = (
    "Basic attack (opt-in with use_basic_attack): the explicitly measured, cost-free basic attack of the same weapon, "
    "with no cooldown. Its hit is the flat expected damage per use with accuracy already included and lands when the "
    "attack completes; its own leech gives rate x its own duration on each completed attack, capped at the pool "
    "maximum. Overkill is not counted.",
    "The main skill always goes first, after flasks are checked. A basic attack is used only while the main skill is "
    "blocked by mana or by its cooldown, and only if the basic attack itself fits the movement window and does not "
    "overlap a planned dodge. It is never used just because the main skill does not fit the window or would cost "
    "too much life.",
    "A basic attack is committed once started: a main skill that becomes affordable or comes off cooldown mid-swing "
    "waits for it to finish. It pays no cost, starts no cooldown, is not a main use and gets no main leech. Its time "
    "is basic_attack_seconds, not a mana or cooldown wait. Kills and phase breaks treat it like any other action.",
    "Only standalone direct-damage main skills: combo, poison, Sigil, curse, channel and damage over time profiles "
    "are refused with a basic attack.",
)

_PACED_BASIC_ASSUMPTIONS = (
    BASIC_ATTACK_ASSUMPTIONS[0],
    "After checking flasks, the player prioritizes the main skill. Mana, cooldown and voluntary pacing waits "
    "can trigger a basic attack. A life cost or movement window alone cannot.",
    *BASIC_ATTACK_ASSUMPTIONS[2:],
)
PACE_ASSUMPTIONS = (
    "Mana pacing (opt-in with pace_main_by_mana, needs use_basic_attack): the player deliberately starts the main "
    "skill at most once every spacing seconds, where spacing = main mana_cost / passive mana_regen. It is a "
    "voluntary floor on the gap between main starts, not a cooldown: the real cooldown, mana and life costs are "
    "unchanged and still apply, and the floor can only delay a main start, never make one earlier.",
    "The first main use is not delayed. The spacing is measured from the start of each main use (a use cancelled by "
    "a kill still counts) and the timer keeps running through kills, travel, phase breaks and pauses; nothing "
    "resets it.",
    "While pacing holds the main skill the basic attack is used whenever it fits the movement window and does not "
    "overlap a planned dodge, exactly as for a mana or cooldown block; a committed swing can push the main start "
    "past the floor. Only when the basic attack cannot fit does the player idle: that time is pace_wait_seconds "
    "(outside TIME_FIELDS, which plus pace_wait_seconds sum to elapsed_seconds), never mana or cooldown wait. "
    "When a real mana, cooldown or other block clears no earlier than the floor, the wait is named after that "
    "block instead.",
    "The spacing uses only the profile's passive mana_regen: flask recovery, main or basic attack leech, kill "
    "rewards and any regeneration change during the fight are ignored, and it is not an optimised rotation. The "
    "player is assumed to follow it exactly; human timing error and reaction delay are not modelled.",
)

START_RESOURCE_FIELDS = ("start_life", "start_mana")  # optional scenario keys, absolute points at first control
START_RESOURCE_ASSUMPTIONS = (
    "start_life and start_mana are absolute life and mana when the player first has control (for example when the "
    "boss bar appears). They are set once before the first engagement and never restored on kills or phase changes; "
    "a pool without one starts full. Maximum life and mana are unchanged.",
    "Only current life and mana move: energy shield, Ward, flask charges and channel fuel keep their usual starts. "
    "Flasks may be drunk at time 0 if a starting pool is below its threshold or cannot pay the next main use.",
    "Incoming physical damage still scales with the full maximum pool (life + energy shield + Ward) relative to "
    "phys_max_hit, not with the reduced starting life, so a lower start_life only means less to lose.",
)


def _num(d: dict[str, Any], key: str, default: float = 0.0) -> float:
    v = d.get(key)
    return float(default) if v is None else float(v)


def _prob(v: Any) -> float:
    return max(0.0, min(1.0, float(v or 0.0)))


def _start_resource(s: dict[str, Any], key: str, maximum: float, *, zero_ok: bool) -> float | None:
    """Validate an optional absolute start_life/start_mana; None (absent) means start full. Never clamped."""
    v = s.get(key)
    if v is None:
        return None
    if not isinstance(v, numbers.Real) or isinstance(v, bool):
        raise ValueError(f"{key} must be a number of {key.split('_')[1]} points, not {type(v).__name__}")
    try:
        v = float(v)
    except OverflowError:
        raise ValueError(f"{key} exceeds the supported range") from None
    if not math.isfinite(v):
        raise ValueError(f"{key} must be finite")
    # Six-decimal reporting must never turn a valid living start into zero.
    minimum = 0.0 if zero_ok else LIFE_MARGIN
    if v < minimum or v > maximum:
        raise ValueError(f"{key} must satisfy {minimum:g} <= {key} <= maximum {key.split('_')[1]} "
                         f"({maximum!r}), got {v!r}")
    return v or 0.0


def _es_recharge_spec(raw: Any, max_es: float) -> dict[str, float] | None:
    """Validate the optional es_recharge block: {rate > 0, delay >= 0, 0 < cap <= energy_shield}."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {"rate", "delay", "cap"}:
        raise ValueError("es_recharge must be an object with rate, delay and cap")
    vals: dict[str, float] = {}
    for key in ("rate", "delay", "cap"):
        v = raw.get(key)
        if not isinstance(v, numbers.Real) or isinstance(v, bool) or not 0 <= v <= 1e15:
            raise ValueError(f"es_recharge.{key} must be a finite number from 0 to 1e15")
        vals[key] = float(v)
    if vals["rate"] <= 0:
        raise ValueError("es_recharge.rate must be positive (energy shield per second)")
    if not 0 < vals["cap"] <= max_es:
        raise ValueError("es_recharge.cap must be positive and at most energy_shield")
    return vals


def _roll(rng: random.Random, p: float) -> bool:
    if p <= 0.0:
        return False
    if p >= 1.0:
        return True
    return rng.random() < p


def _flow(
    value: float, maximum: float, base_rate: float, flask_rate: float, dt: float, floor: float | None
) -> tuple[float, float, float, float]:
    """Integrate a pool for dt at constant rates. Returns (new, base_part, flask_part, flask_wasted)."""
    gross_base = base_rate * dt
    gross_flask = flask_rate * dt
    total = gross_base + gross_flask
    new = value + total
    if total > 0 and new > maximum:
        new = max(value, maximum)
    if floor is not None and new < floor:
        new = floor
    effective = new - value
    if effective < total:  # capped at the maximum
        if base_rate < 0:
            base_part = gross_base
        else:
            base_part = gross_base * (effective / total) if total > 0 else 0.0
        flask_part = effective - base_part
    elif effective > total:  # held at the floor
        flask_part = gross_flask
        base_part = effective - flask_part
    else:
        base_part, flask_part = gross_base, gross_flask
    return new, base_part, flask_part, max(0.0, gross_flask - flask_part)


@dataclass
class _Action:
    kind: str  # "main", "builder", "curse", "sigil" or "bite"
    seconds: float
    mana_cost: float
    life_cost: float


@dataclass
class _Flask:
    pool: str
    charges: float
    capacity: float
    cost: float
    recovery: float
    seconds: float
    per_kill: float
    per_second: float
    start_charges: float = 0.0
    active: bool = False
    active_until: float = -math.inf
    rate: float = 0.0
    last_use: float = -math.inf
    uses: int = 0
    gained: float = 0.0
    wasted: float = 0.0
    charges_gained: float = 0.0
    charges_spent: float = 0.0

    @classmethod
    def from_spec(cls, pool: str, spec: dict[str, Any] | None) -> _Flask | None:
        if not spec:
            return None
        capacity = max(0.0, _num(spec, "capacity"))
        charges = min(max(0.0, _num(spec, "charges")), capacity)
        return cls(
            pool=pool,
            charges=charges,
            capacity=capacity,
            cost=max(0.0, _num(spec, "cost")),
            recovery=max(0.0, _num(spec, "recovery")),
            seconds=max(0.0, _num(spec, "seconds")),
            per_kill=max(0.0, _num(spec, "per_kill")),
            per_second=max(0.0, _num(spec, "per_second")),
            start_charges=charges,
        )

    def ready(self, t: float) -> bool:
        if self.recovery <= 0 or self.charges + TOL < self.cost:
            return False
        if self.seconds > 0:
            return not self.active
        return self.last_use < t - EPS  # an instant flask is drunk at most once per instant

    def add_charges(self, amount: float) -> None:
        if amount <= 0:
            return
        new = min(self.capacity, self.charges + amount)
        if new > self.charges:
            self.charges_gained += new - self.charges
            self.charges = new


class _Encounter:
    def __init__(self, profile: dict[str, Any], scenario: dict[str, Any], seed: int, trace_limit: int):
        self.seed = int(seed)
        self.clamped: list[str] = []
        self.trace_limit = max(0, min(int(trace_limit or 0), MAX_TRACE))
        self.trace: list[dict[str, Any]] = []
        self.trace_dropped = 0

        p, s = profile, scenario
        self.skill = str(p["skill"])
        self.hit = max(0.0, float(p["hit"]))
        self.main_action = _Action(
            "main",
            self._duration(float(p["action_seconds"]), "action_seconds"),
            max(0.0, float(p["mana_cost"])),
            max(0.0, float(p["life_cost"])),
        )
        self.max_mana = max(0.0, float(p["mana"]))
        self.max_life = max(0.0, float(p["life"]))
        self.start_life_set = _start_resource(scenario, "start_life", self.max_life, zero_ok=False)
        self.start_mana_set = _start_resource(scenario, "start_mana", self.max_mana, zero_ok=True)
        self.start_overridden = self.start_life_set is not None or self.start_mana_set is not None
        self.max_es = max(0.0, float(p["energy_shield"]))
        self.es_recharge = _es_recharge_spec(p.get("es_recharge"), self.max_es)
        self.mana_regen = float(p["mana_regen"])
        self.life_regen = float(p["life_regen"])
        self.mana_leech = max(0.0, float(p["mana_leech"]))
        self.life_leech = max(0.0, float(p["life_leech"]))
        self.phys_max_hit = _num(p, "phys_max_hit")  # only read when incoming hits are enabled
        self.max_ward = max(0.0, _num(p, "ward"))  # usable, non-bypassed Runic Ward maximum
        self.ward_regen = max(0.0, _num(p, "ward_regen")) if self.max_ward > 0 else 0.0
        self.block_chance = _prob(p.get("block_chance"))
        self.dot_dps = max(0.0, _num(p, "dot_dps"))
        self.dot_seconds = max(0.0, _num(p, "dot_seconds"))
        self.cooldown = max(0.0, _num(p, "cooldown"))
        self.flasks: dict[str, _Flask | None] = {
            "life": _Flask.from_spec("life", p.get("life_flask")),
            "mana": _Flask.from_spec("mana", p.get("mana_flask")),
        }

        self.channel: dict[str, Any] | None = None
        ch = p.get("channel")
        if ch:
            ramp = sorted((dict(step) for step in ch["ramp"]), key=lambda step: float(step["seconds"]))
            pulse = self.main_action.seconds
            commit = max(pulse, math.ceil(max(0.0, _num(ch, "min_channel_seconds")) / pulse - 1e-9) * pulse)
            self.channel = {
                "max_fuel": max(0.0, _num(ch, "max_fuel_seconds")),
                "min_fuel": max(0.0, _num(ch, "min_fuel_seconds")),
                "fuel_per_mana": max(0.0, _num(ch, "fuel_per_mana")),
                "commit": commit,
                "ramp": ramp,
            }
            start = s.get("start_fuel_seconds")
            start = _num(ch, "fuel_seconds") if start is None else float(start)
            self.fuel = min(self.channel["max_fuel"], max(0.0, start))
            self.start_fuel = self.fuel
            self.hit = max(0.0, float(ramp[0]["hit"]))
            self.dot_dps = max(0.0, float(ramp[0]["dot_dps"]))
            compound = ch.get("compounding_ignite")
            if compound:
                self.channel["compound_interval"] = max(MIN_ACTION_SECONDS, float(compound["interval_seconds"]))
        self.channel_start = -math.inf
        self.channel_end = -math.inf
        self.pulse_step: dict[str, Any] | None = None
        self.applied_step: dict[str, Any] | None = None
        self.fuel_spent = self.fuel_gained = self.fuel_wasted = 0.0
        self.channels = 0
        # Compounding Ignite: one Ignite per use (channel number), each {"use", "count", "step", "until"}.
        self.ignites: list[dict[str, Any]] = []
        self.compound_applications = 0
        self.compound_max_count = 0

        self.curse: dict[str, float] | None = None
        c = p.get("curse")
        if c:
            self.curse = {
                "action_seconds": self._duration(_num(c, "action_seconds"), "curse.action_seconds"),
                "delay": max(0.0, _num(c, "delay")),
                "seconds": max(0.0, _num(c, "seconds")),
                "mana_cost": max(0.0, _num(c, "mana_cost")),
                "life_cost": max(0.0, _num(c, "life_cost")),
                "hit": self.hit if c.get("hit") is None else max(0.0, float(c["hit"])),
                "dot_dps": self.dot_dps if c.get("dot_dps") is None else max(0.0, float(c["dot_dps"])),
                "mana_leech": _num(c, "mana_leech", self.mana_leech),
                "life_leech": _num(c, "life_leech", self.life_leech),
            }

        self.sigil: dict[str, Any] | None = None
        g = p.get("sigil")
        if g:
            self.sigil = {
                "action_seconds": self._duration(_num(g, "action_seconds"), "sigil.action_seconds"),
                "mana_cost": max(0.0, _num(g, "mana_cost")),
                "life_cost": max(0.0, _num(g, "life_cost")),
                "cooldown": max(0.0, _num(g, "cooldown")),
                "seconds": max(0.0, _num(g, "seconds")),
                "mana_per_stage": max(0.0, _num(g, "mana_per_stage")),
                "stage_delay": max(0.0, _num(g, "stage_delay")),
                "multipliers": [max(0.0, float(m)) for m in (g.get("multipliers") or [])],
                "dot_multipliers": g.get("dot_multipliers") or g.get("multipliers") or [],
                "stored_uses": g.get("stored_uses", 1),
                "leech": g.get("leech"),
            }
            self.sigil_action = _Action("sigil", self.sigil["action_seconds"], self.sigil["mana_cost"],
                                        self.sigil["life_cost"])

        self.poison: dict[str, Any] | None = None
        po = p.get("poison")
        if po:
            if p.get("combo") or p.get("channel") or p.get("curse") or p.get("sigil"):
                raise ValueError("poison profiles cannot combine with combo, channel, curse or sigil")
            if self.dot_dps > 0:
                raise ValueError("poison profiles must set dot_dps to 0")
            limit = max(1, int(po.get("limit") or 1))
            if limit > MAX_POISON_STACKS:
                self.clamped.append("poison.limit")
                limit = MAX_POISON_STACKS
            durations = po.get("durations_by_recent_count")
            if durations is not None:
                if not isinstance(durations, list) or len(durations) != POISON_RECENT_CAP + 1:
                    raise ValueError("poison.durations_by_recent_count must list 11 durations, for 0..10 recent "
                                     "applications")
                if not all(isinstance(x, numbers.Real) and not isinstance(x, bool) for x in durations):
                    raise ValueError("poison.durations_by_recent_count must hold numbers, not strings or booleans")
                durations = tuple(float(x) for x in durations)
                if not all(math.isfinite(x) and POISON_DURATION_MIN <= x <= POISON_DURATION_MAX for x in durations):
                    raise ValueError("poison.durations_by_recent_count must hold finite seconds from 0.01 to 3600")
                if _num(po, "seconds") != durations[0]:
                    raise ValueError("poison.durations_by_recent_count entry 0 (no recent applications) must equal "
                                     "poison.seconds")
            hands = []
            for h in list(po.get("hands") or [])[:2]:
                hand = {
                    "hit_chance": _prob(h.get("hit_chance")),
                    "poison_chance": _prob(h.get("poison_chance")),
                    "hit": max(0.0, _num(h, "hit")),
                    "life_on_hit": max(0.0, _num(h, "life_on_hit")),
                    "mana_on_hit": max(0.0, _num(h, "mana_on_hit")),
                    "first_dps": max(0.0, _num(h, "first_dps")),
                    "repeat_dps": max(0.0, _num(h, "repeat_dps")),
                    "roll": None,
                }
                r = h.get("roll")
                if r:
                    lo, hi = sorted((max(0.0, _num(r, "low")), max(0.0, _num(r, "high"))))
                    clo, chi = sorted((max(0.0, _num(r, "crit_low")), max(0.0, _num(r, "crit_high"))))
                    cc = _prob(r.get("crit_chance"))
                    mean = (1 - cc) * (lo + hi) / 2 + cc * (clo + chi) / 2
                    if mean > 0:
                        hand["roll"] = {"low": lo, "high": hi, "crit_low": clo, "crit_high": chi,
                                        "crit_chance": cc, "mean": mean}
                hands.append(hand)
            self.poison = {"seconds": max(0.0, _num(po, "seconds")), "limit": limit, "hands": hands,
                           "durations": durations}
            self.poison_damage_chance = 1 - math.prod(1 - h["hit_chance"] for h in hands if h["hit"] > 0)
        self.bite: dict[str, Any] | None = None
        self.bite_after, self.bite_mode = self._bite_scenario(scenario)
        if self.bite_after:
            if not self.poison or not isinstance(p["poison"].get("bite"), dict):
                raise ValueError("bite_after_stabs needs a Viper Strike poison profile with a poison.bite object")
            self.bite = self._bite_spec(p["poison"]["bite"])
            self.bite_action = _Action("bite", self.bite["action_seconds"], self.bite["mana_cost"],
                                       self.bite["life_cost"])
        # Necrotic Poison: min-heap of (expiry, sequence, dps); all of them deal damage.
        self.necrotic: list[tuple[float, int, float]] = []
        self.necrotic_rate = 0.0
        self.necrotic_seq = 0
        self.bite_stabs = 0  # completed presses on the current target since its last Bite
        self.bite_uses = self.bite_started = self.bite_cancelled = self.bite_misses = 0
        self.bite_converting = self.bite_conversions = self.bite_hand_attempts = self.bite_hand_hits = 0
        self.bite_peak_necrotic = self.bite_capped = 0
        self.bite_hit_damage = self.bite_seconds = self.necrotic_damage = 0.0
        self.bite_mana_leech = self.bite_life_leech = 0.0
        # Poison state: entries in expiry order (ties in application order), each [dps, until, beaten].
        self.poisons: list[list[float]] = []
        self.poison_live: list[float] = []  # min-heap: expiry of every unexpired poison, discarded ones included
        # The player's most recent successful applications (times), kept across targets; only the newest
        # POISON_RECENT_CAP matter because the count is capped there.
        self.poison_history: deque[float] = deque(maxlen=POISON_RECENT_CAP)
        self.poison_by_recent = [0] * (POISON_RECENT_CAP + 1)
        self.poison_duration_total = 0.0
        self.poison_rate = 0.0
        self.poison_applications = self.poison_first = self.poison_peak = self.poison_peak_live = 0
        self.poison_hand_attempts = self.poison_hand_hits = self.poison_misses = self.poison_total_misses = 0
        self.poison_discarded = self.poison_capped = 0
        self.poison_damage = 0.0
        self.poison_reachable = bool(
            self.poison and any(
                h["hit_chance"] > 0 and (h["hit"] > 0 or (
                    h["poison_chance"] > 0 and self._poison_max_seconds() > 0
                    and max(h["first_dps"], h["repeat_dps"]) > 0))
                for h in self.poison["hands"])
        )

        self.combo: dict[str, float] | None = None
        k = p.get("combo")
        if k:
            self.combo = {
                "shock_chance": _prob(k.get("shock_chance")),
                "builder_seconds": self._duration(_num(k, "builder_seconds"), "combo.builder_seconds"),
                "builder_hit": max(0.0, _num(k, "builder_hit")),
                "builder_mana_cost": max(0.0, _num(k, "builder_mana_cost")),
                "builder_life_cost": max(0.0, _num(k, "builder_life_cost")),
                "extra_hit": max(0.0, _num(k, "extra_hit")),
                "shock_seconds": max(0.0, _num(k, "shock_seconds")),
            }
            self.builder_action = _Action(
                "builder",
                self.combo["builder_seconds"],
                self.combo["builder_mana_cost"],
                self.combo["builder_life_cost"],
            )

        self.kind = str(s["kind"])
        self.end = max(0.0, float(s["seconds"]))
        self.target_life = max(0.0, float(s["target_life"]))
        self.packs = max(1, int(s["packs"]))
        self.kills_per_pack = max(0.0, float(s["kills_per_pack"]))
        self.travel = max(0.0, float(s["travel_seconds"]))
        self.active = max(0.0, float(s["active_seconds"]))
        self.period = max(0.0, float(s["period_seconds"]))
        self.windows = self.period > 0 and self.active < self.period
        self.incoming_hit = max(0.0, float(s["incoming_hit"]))
        self.interval = float(s["incoming_interval"])
        if self.incoming_hit > 0 and self.interval < MIN_INTERVAL_SECONDS:
            self.clamped.append("incoming_interval")
            self.interval = MIN_INTERVAL_SECONDS
        self.dodge_chance = _prob(s["dodge_chance"])
        self.dodge_seconds = max(0.0, float(s["dodge_seconds"]))
        self.use_flasks = bool(s["use_flasks"])
        self.use_curse = bool(s["use_curse"])
        use_sigil = s.get("use_sigil")
        self.use_sigil = True if use_sigil is None else bool(use_sigil)
        position = s.get("sigil_position") or "return"
        self.sigil_position = position if position in SIGIL_POSITIONS else "return"
        self.life_threshold = _prob(s["life_threshold"])
        self.mana_threshold = _prob(s["mana_threshold"])
        self.basic = self._basic_attack_spec(p, s)  # None unless use_basic_attack is on
        self.basic_uses = self.basic_started = self.basic_cancelled = 0
        self.basic_damage = self.basic_mana_leech = self.basic_life_leech = 0.0
        self.pace = self._pace_spec(p, s)  # None unless pace_main_by_mana is on
        self.pace_ready = -math.inf  # earliest next main start allowed by voluntary pacing; never reset
        self.pace_held = False  # pacing has held the main skill since its last start
        self.pace_delayed_starts = self.pace_basic_started = self.pace_basic_only = 0
        self.kill_charges = self.kind not in NO_ADD_KINDS
        self.kill_tol = 1e-9 * max(1.0, self.target_life)
        raw_phases = s.get("phases") if self.kind in NO_ADD_KINDS else None
        self.phases: list[dict[str, Any]] | None = None
        if raw_phases:
            self.phases = [
                {
                    "life": max(0.0, float(ph["life"])),
                    "pause": max(0.0, _num(ph, "pause_after")) if i < len(raw_phases) - 1 else 0.0,
                    "started": None,
                    "ended": None,
                    "damage_start": 0.0,
                    "overkill_start": 0.0,
                    "damage": 0.0,
                    "overkill": 0.0,
                    "source": None,
                }
                for i, ph in enumerate(raw_phases)
            ]
        self.phase_index = 0
        self.phase_pause = False  # waiting between phases (no target)

        self.rng_dodge = random.Random(f"poe2-encounter:{self.seed}:dodge")
        self.rng_block = random.Random(f"poe2-encounter:{self.seed}:block")
        self.rng_shock = random.Random(f"poe2-encounter:{self.seed}:shock")
        self.rng_poison_hit = random.Random(f"poe2-encounter:{self.seed}:poison_hit")
        self.rng_poison_chance = random.Random(f"poe2-encounter:{self.seed}:poison_chance")
        self.rng_poison_roll = random.Random(f"poe2-encounter:{self.seed}:poison_roll")
        self.rng_bite_hit = random.Random(f"poe2-encounter:{self.seed}:bite_hit")

        self.curse_usable = bool(self.curse and self.use_curse and self.curse["seconds"] > 0)
        self.sigil_usable = bool(
            self.sigil and self.use_sigil and self.sigil["seconds"] > 0 and self.sigil["multipliers"]
            and self.sigil["life_cost"] < self.max_life and self.sigil["mana_cost"] <= self.max_mana + TOL
            and (not self.windows or self.sigil["action_seconds"] <= self.active)
        )
        self.combo_reachable = bool(
            self.combo and self.combo["shock_chance"] > 0
            and self.combo["shock_seconds"] > self.builder_action.seconds + EPS
            and (self.combo["extra_hit"] > 0 or self.combo["builder_hit"] > 0)
            and self.builder_action.life_cost < self.max_life
            and self.builder_action.mana_cost <= self.max_mana
            and (not self.windows or self.builder_action.seconds <= self.active)
        )

        # State.
        self.t = 0.0
        # Set once, before the first engagement; nothing later restores them (kills and phases keep current pools).
        self.mana = self.max_mana if self.start_mana_set is None else self.start_mana_set
        self.life = self.max_life if self.start_life_set is None else self.start_life_set
        self.start_mana, self.start_life = self.mana, self.life
        self.es = self.max_es
        self.ward = self.max_ward
        self.min_mana, self.min_life = self.mana, self.life
        self.outcome: str | None = None
        self.death_cause: str | None = None
        self.ops = 0
        self.limit_reached = False
        self.engaged = False
        self.engage_time = 0.0
        self.remaining = 0.0
        self.travel_until = 0.0
        self.hits: deque[tuple[float, bool]] = deque()
        self.hit_index = 0
        self.dodge_until = -math.inf
        self.cooldown_ready = -math.inf
        self.dot_until = -math.inf
        self.curse_active = False
        self.curse_until = -math.inf
        self.curse_pending_at: float | None = None
        self.shock_until = -math.inf
        self.charges = 0
        self.unbounded_wait: str | None = None
        self.dot_mult = 1.0  # Sigil multiplier fixed when the current (non-compounded) damage over time was applied
        self.sigil_active = False  # a Sigil exists for the current target
        self.sigil_in = False  # the player is (assumed) standing in it
        self.sigil_until = -math.inf
        self.sigil_stage = 0
        self.sigil_mana = 0.0  # mana accumulated towards the next stage
        self.sigil_last_gain = -math.inf
        self.sigil_recharges: list[float] = []

        # Counters.
        self.time = {b: 0.0 for b in _TIME_BUCKETS}
        self.time[_PACE_BUCKET] = 0.0  # stays 0 and is never reported unless pacing is on
        self.damage = self.hit_damage = self.dot_damage = self.overkill = 0.0
        self.main_uses = self.main_started = self.builder_uses = self.builder_whiffs = 0
        self.charged_uses = self.shocks_applied = self.curse_casts = self.cancelled = 0
        self.dot_applications = 0
        self.curse_uptime = 0.0
        self.sigil_casts = self.sigil_stage_gains = self.sigil_max_stage = self.sigil_left = 0
        self.sigil_uptime = self.sigil_mana_counted = self.sigil_mana_discarded = 0.0
        self.packs_killed = 0
        self.kills = 0.0
        self.first_kill: float | None = None
        self.incoming_hits = self.hits_dodged = self.hits_blocked = self.hits_taken = 0
        self.es_taken = self.life_taken = self.overkill_taken = 0.0
        self.ward_taken = self.ward_regen_gained = 0.0
        self.es_recharge_from = -math.inf  # recharge may run from this time (delay after the last damaging hit)
        self.es_recharged = self.es_recharging_seconds = 0.0
        self.es_delay_resets = 0
        self.mana_spent = self.mana_regen_gained = self.mana_leech_gained = 0.0
        self.life_spent = self.life_regen_gained = self.life_leech_gained = 0.0

    # ----- setup helpers -------------------------------------------------

    def _duration(self, value: float, name: str) -> float:
        if value < MIN_ACTION_SECONDS:
            self.clamped.append(name)
            return MIN_ACTION_SECONDS
        return value

    @staticmethod
    def _bite_scenario(s: dict[str, Any]) -> tuple[int, str]:
        """(bite_after_stabs, conversion mode); 0 means Viper's Bite is off."""
        n = s.get("bite_after_stabs")
        if n is None:
            n = 0
        if isinstance(n, bool) or not isinstance(n, numbers.Integral) or not 0 <= n <= MAX_BITE_AFTER_STABS:
            raise ValueError(f"bite_after_stabs must be a whole number from 0 (off) to {MAX_BITE_AFTER_STABS}")
        mode = s.get("bite_conversion")
        mode = "all" if mode is None else mode
        if mode not in BITE_CONVERSIONS:
            raise ValueError("bite_conversion must be 'all' or 'strongest'")
        if not n and mode != "all":
            raise ValueError("Set bite_after_stabs to a positive count to compare conversion rules.")
        return int(n), mode

    def _basic_attack_spec(self, p: dict[str, Any], s: dict[str, Any]) -> dict[str, Any] | None:
        """Validate the opt-in basic attack. The profile block is read only when scenario use_basic_attack is true."""
        use = s.get("use_basic_attack")
        if use is None:
            use = False
        if not isinstance(use, bool):
            raise ValueError("use_basic_attack must be true or false")
        if not use:
            return None
        raw = p.get("basic_attack")
        if not isinstance(raw, dict):
            raise ValueError("use_basic_attack needs a profile basic_attack object with the measured basic attack")
        if set(raw) != BASIC_ATTACK_FIELDS:
            raise ValueError("basic_attack must have exactly the fields " + ", ".join(sorted(BASIC_ATTACK_FIELDS)))
        skill = raw["skill"]
        if not isinstance(skill, str) or not skill.strip():
            raise ValueError("basic_attack.skill must be a non-empty string")

        def real(key: str, positive: bool) -> float:
            v = raw[key]
            try:
                bad = isinstance(v, bool) or not isinstance(v, numbers.Real) or not math.isfinite(v)
            except OverflowError:
                bad = True
            if bad or (v <= 0 if positive else v < 0):
                kind = "positive" if positive else "non-negative"
                raise ValueError(f"basic_attack.{key} must be a finite {kind} number")
            return float(v)

        hit = real("hit", True)
        seconds = real("action_seconds", True)
        mana_leech = real("mana_leech", False)
        life_leech = real("life_leech", False)
        refused = [name for name in BASIC_ATTACK_EXCLUDED if p.get(name)]
        if _num(p, "dot_dps") > 0:
            refused.append("damage over time (dot_dps)")
        if refused:
            raise ValueError("use_basic_attack supports standalone direct-damage main skills only, not "
                             + ", ".join(refused))
        if not float(p["hit"]) > 0:
            raise ValueError("use_basic_attack needs a main skill with direct damage (hit > 0)")
        return {
            "skill": skill,
            "hit": hit,
            "action_seconds": self._duration(seconds, "basic_attack.action_seconds"),
            "mana_leech": mana_leech,
            "life_leech": life_leech,
        }

    def _pace_spec(self, p: dict[str, Any], s: dict[str, Any]) -> dict[str, float] | None:
        """Validate opt-in voluntary mana pacing; read nothing else unless scenario pace_main_by_mana is true."""
        use = s.get("pace_main_by_mana", False)
        if not isinstance(use, bool):
            raise ValueError("pace_main_by_mana must be true or false")
        if not use:
            return None
        if self.basic is None:
            raise ValueError("pace_main_by_mana needs use_basic_attack true with a valid profile basic_attack")
        cost, regen = p["mana_cost"], p["mana_regen"]
        try:
            cost, regen = float(cost), float(regen)
        except (OverflowError, TypeError, ValueError):
            raise ValueError("pace_main_by_mana needs finite main mana_cost and mana_regen") from None
        if not (math.isfinite(cost) and cost > 0):
            raise ValueError("pace_main_by_mana needs a main skill with a positive finite mana_cost")
        if not (math.isfinite(regen) and regen > 0):
            raise ValueError("pace_main_by_mana needs positive finite passive mana_regen")
        spacing = cost / regen
        if not (math.isfinite(spacing) and spacing > 0):
            raise ValueError(f"pace_main_by_mana spacing (mana_cost / mana_regen = {cost:g} / {regen:g}) "
                             "is not a finite positive number of seconds")
        return {"spacing": spacing, "mana_cost": cost, "mana_regen": regen}

    def _bite_spec(self, b: dict[str, Any]) -> dict[str, Any]:
        def real(d: dict[str, Any], key: str, lo: float, hi: float, required: bool = False) -> float:
            v = d.get(key)
            if v is None and not required:
                return 0.0
            if isinstance(v, bool) or not isinstance(v, numbers.Real) or not (lo <= v <= hi):
                raise ValueError(f"poison.bite.{key} must be a finite number from {lo:g} to {hi:g}")
            return float(v)

        hands_in = b.get("hands")
        if not isinstance(hands_in, list) or not 1 <= len(hands_in) <= 2 or not all(isinstance(h, dict) for h in hands_in):
            raise ValueError("poison.bite.hands must list one or two hands")
        hands = [{
            "hit": real(h, "hit", 0, 1e15),
            "hit_chance": real(h, "hit_chance", 0, 1, required=True),
            "mana_on_hit": real(h, "mana_on_hit", 0, 1e15),
            "life_on_hit": real(h, "life_on_hit", 0, 1e15),
        } for h in hands_in]
        spec = {
            "action_seconds": self._duration(real(b, "action_seconds", 0, 3600, required=True),
                                             "poison.bite.action_seconds"),
            "mana_cost": real(b, "mana_cost", 0, 1e15),
            "life_cost": real(b, "life_cost", 0, 1e15),
            "mana_leech": real(b, "mana_leech", 0, 1e15),
            "life_leech": real(b, "life_leech", 0, 1e15),
            "hands": hands,
        }
        spec["damage_chance"] = 1 - math.prod(1 - h["hit_chance"] for h in hands if h["hit"] > 0)
        return spec

    def _trace(self, event: str, **data: Any) -> None:
        if len(self.trace) >= self.trace_limit:
            if self.trace_limit:
                self.trace_dropped += 1
            return
        entry: dict[str, Any] = {"t": round(self.t, 6), "event": event}
        for key, val in data.items():
            entry[key] = round(val, 6) if isinstance(val, float) else val
        entry["mana"] = round(self.mana, 6)
        entry["life"] = round(self.life, 6)
        if self.max_ward > 0:
            entry["ward"] = round(self.ward, 6)
        if self.es_recharge is not None:
            entry["energy_shield"] = round(self.es, 6)
        self.trace.append(entry)

    # ----- state queries -------------------------------------------------

    def _curse_hit(self) -> float:
        if self.channel and self.pulse_step is not None:
            return self._step_value(self.pulse_step, "hit")
        return self.curse["hit"] if self.curse_active and self.curse else self.hit

    def _sigil_mult(self, *, dot=False) -> float:
        if not (self.sigil_active and self.sigil_in and self.sigil_stage >= 1):
            return 1.0
        mults = self.sigil["dot_multipliers" if dot else "multipliers"]
        return mults[min(self.sigil_stage, len(mults)) - 1]

    def _sigil_end(self, event: str) -> None:
        if self.sigil_active:
            self._trace(event, stage=self.sigil_stage)
        self.sigil_active = self.sigil_in = False
        self.sigil_until = -math.inf
        self.sigil_stage = 0
        self.sigil_mana = 0.0
        self.sigil_last_gain = -math.inf

    def _sigil_leave(self, cause: str) -> None:
        """Forced movement or a dodge roll: with sigil_position 'leave' the bonus is lost for the rest of the Sigil."""
        if self.sigil_position == "leave" and self.sigil_active and self.sigil_in:
            self.sigil_in = False
            self.sigil_left += 1
            self._trace("sigil_left", cause=cause, stage=self.sigil_stage)

    def _sigil_spend(self, paid: float) -> None:
        if not (self.sigil_active and self.sigil_in) or paid <= 0:
            return
        need = self.sigil["mana_per_stage"]
        top = len(self.sigil["multipliers"])
        if self.sigil_stage >= top:
            self.sigil_mana_discarded += paid
            return
        kept = min(paid, max(0.0, need - self.sigil_mana)) if need > 0 else paid
        self.sigil_mana += kept
        self.sigil_mana_counted += kept
        self.sigil_mana_discarded += paid - kept
        if self.sigil_mana + TOL >= need and self.t >= self.sigil_last_gain + self.sigil["stage_delay"] - EPS:
            self.sigil_stage += 1
            self.sigil_mana = 0.0 if need <= 0 else max(0.0, self.sigil_mana - need)
            self.sigil_last_gain = self.t
            self.sigil_stage_gains += 1
            self.sigil_max_stage = max(self.sigil_max_stage, self.sigil_stage)
            self._trace("sigil_stage", stage=self.sigil_stage)

    def _compounding(self) -> bool:
        return bool(self.channel and "compound_interval" in self.channel)

    def _curse_dot(self) -> float:
        if self.poison:
            return self.poison_rate + self.necrotic_rate
        if self._compounding():
            live = [ig["count"] * self._step_value(ig["step"], "dot_dps") * ig.get("mult", 1.0)
                    for ig in self.ignites if ig["until"] > self.t + EPS]
            return max(live, default=0.0)
        if self.channel and self.applied_step is not None:
            return self._step_value(self.applied_step, "dot_dps") * self.dot_mult
        return (self.curse["dot_dps"] if self.curse_active and self.curse else self.dot_dps) * self.dot_mult

    def _step_value(self, step: dict[str, Any], key: str) -> float:
        cursed = step.get(f"curse_{key}")
        if self.curse_active and self.curse and cursed is not None:
            return max(0.0, float(cursed))
        return max(0.0, float(step[key]))

    def _continuing(self) -> bool:
        return self.channel is not None and abs(self.t - self.channel_end) <= EPS

    def _ramp_step(self, channelled: float) -> dict[str, Any]:
        ramp = self.channel["ramp"]
        step = ramp[0]
        for candidate in ramp:
            if float(candidate["seconds"]) <= channelled + EPS:
                step = candidate
        return step

    def _gain_fuel(self, mana: float) -> None:
        if not self.channel or mana <= 0:
            return
        gain = mana * self.channel["fuel_per_mana"]
        kept = min(gain, max(0.0, self.channel["max_fuel"] - self.fuel))
        self.fuel += kept
        self.fuel_gained += kept
        self.fuel_wasted += gain - kept

    def _mana_rate(self) -> float:
        f = self.flasks["mana"]
        return self.mana_regen + (f.rate if f and f.active else 0.0)

    def _life_rate(self) -> float:
        f = self.flasks["life"]
        return self.life_regen + (f.rate if f and f.active else 0.0)

    def _dot_running(self) -> bool:
        return self.engaged and self.dot_until > self.t + EPS

    def _incoming_on(self) -> bool:
        return self.engaged and self.incoming_hit > 0

    def _window(self, t: float) -> tuple[bool, float, float]:
        """(actions allowed now, end of the current window, start of the next window)."""
        if not self.windows:
            return True, math.inf, math.inf
        k = math.floor((max(0.0, t - self.engage_time) + EPS) / self.period)
        start = self.engage_time + k * self.period
        win_end = start + self.active
        return t < win_end - EPS, win_end, start + self.period

    def _schedule_hits(self, horizon: float) -> None:
        horizon = min(horizon, self.end)
        while not self.hits or self.hits[-1][0] <= horizon:
            self.hit_index += 1
            when = self.engage_time + self.hit_index * self.interval
            self.hits.append((when, _roll(self.rng_dodge, self.dodge_chance)))
            if when > self.end:
                break

    def _next_dodge_before(self, horizon: float) -> float | None:
        if not self._incoming_on() or self.dodge_chance <= 0 or self.dodge_seconds <= 0:
            return None
        self._schedule_hits(horizon)
        for when, dodge in self.hits:
            if when > horizon + EPS:
                break
            if dodge:
                return when
        return None

    def _time_to(self, pool: str, need: float) -> float:
        value, maximum, rate = (
            (self.mana, self.max_mana, self._mana_rate())
            if pool == "mana"
            else (self.life, self.max_life, self._life_rate())
        )
        if need > maximum + TOL or rate <= 0:
            return math.inf
        return self.t + max(0.0, need - value) / rate

    def _wants(self, pool: str) -> bool:
        main = self.main_action
        if pool == "mana":
            if self.max_mana <= 0:
                return False
            low = self.mana < self.mana_threshold * self.max_mana - TOL
            return low or (main.mana_cost > 0 and self.mana + TOL < main.mana_cost)
        if self.max_life <= 0:
            return False
        low = self.life < self.life_threshold * self.max_life - TOL
        return low or (main.life_cost > 0 and self.life - main.life_cost < LIFE_MARGIN)

    # ----- resources -----------------------------------------------------

    def _gain(self, pool: str, amount: float) -> float:
        if amount <= 0:
            return 0.0
        if pool == "mana":
            eff = max(0.0, min(amount, self.max_mana - self.mana))
            self.mana += eff
        else:
            eff = max(0.0, min(amount, self.max_life - self.life))
            self.life += eff
        return eff

    def _leech(self, seconds: float, *, main=False) -> None:
        mana, life = self.mana_leech, self.life_leech
        if main and self.sigil_active and self.sigil_in and self.sigil.get("leech"):
            rates = self.sigil["leech"][self.sigil_stage - 1]
            prefix = "curse_" if self.curse_active else ""
            mana, life = rates[prefix + "mana"], rates[prefix + "life"]
        elif main and self.curse_active and self.curse:
            mana, life = self.curse["mana_leech"], self.curse["life_leech"]
        if mana > 0:
            self.mana_leech_gained += self._gain("mana", mana * seconds)
        if life > 0:
            self.life_leech_gained += self._gain("life", life * seconds)

    def _drink_check(self) -> bool:
        if not self.use_flasks or self.outcome is not None:
            return False
        drank = False
        for pool in ("life", "mana"):
            f = self.flasks[pool]
            if f is not None and f.ready(self.t) and self._wants(pool):
                self._drink(f)
                drank = True
        return drank

    def _drink(self, f: _Flask) -> None:
        f.charges = max(0.0, f.charges - f.cost)
        f.charges_spent += f.cost
        f.uses += 1
        f.last_use = self.t
        if f.seconds <= 0:
            eff = self._gain(f.pool, f.recovery)
            f.gained += eff
            f.wasted += f.recovery - eff
        else:
            f.active = True
            f.active_until = self.t + f.seconds
            f.rate = f.recovery / f.seconds
        self._trace(f"{f.pool}_flask", charges=f.charges)

    # ----- time advance --------------------------------------------------

    def _integrate(self, dt: float) -> None:
        if dt <= 0:
            return
        mf, lf = self.flasks["mana"], self.flasks["life"]
        m_rate = mf.rate if mf and mf.active else 0.0
        self.mana, base, part, waste = _flow(self.mana, self.max_mana, self.mana_regen, m_rate, dt, 0.0)
        self.mana_regen_gained += base
        if mf and m_rate:
            mf.gained += part
            mf.wasted += waste
        l_rate = lf.rate if lf and lf.active else 0.0
        self.life, base, part, waste = _flow(self.life, self.max_life, self.life_regen, l_rate, dt, None)
        self.life_regen_gained += base
        if lf and l_rate:
            lf.gained += part
            lf.wasted += waste
        if self.ward_regen > 0 and self.ward < self.max_ward:
            new = min(self.max_ward, self.ward + self.ward_regen * dt)
            self.ward_regen_gained += new - self.ward
            self.ward = new
        if self.es_recharge is not None:
            self._recharge_es(self.t, self.t + dt)
        self.min_mana = min(self.min_mana, self.mana)
        self.min_life = min(self.min_life, self.life)
        for f in (mf, lf):
            if f is not None and f.per_second > 0:
                f.add_charges(f.per_second * dt)
        if self._dot_running():
            dps = self._curse_dot()
            if dps > 0:
                eff = min(self.remaining, dps * dt)
                self.remaining -= eff
                self.damage += eff
                self.dot_damage += eff
                if self.poison:
                    self.poison_damage += eff
                    if self.necrotic_rate > 0:
                        self.necrotic_damage += eff * self.necrotic_rate / dps
        if self.curse_active:
            self.curse_uptime += dt
        if self.sigil_active and self.sigil_in:
            self.sigil_uptime += dt

    def _recharge_es(self, start: float, end: float) -> None:
        """Recharge energy shield over [start, end] at a constant rate, only after the delay and only below cap."""
        cap, rate = self.es_recharge["cap"], self.es_recharge["rate"]
        if self.es >= cap:
            return  # at or above cap: never raised further, never lowered
        overlap = end - max(start, self.es_recharge_from)
        if overlap <= 0:
            return
        need = cap - self.es
        seconds = min(overlap, need / rate)
        gain = need if seconds < overlap else min(need, rate * overlap)
        self.es += gain
        self.es_recharged += gain
        self.es_recharging_seconds += seconds

    def _next_event_time(self) -> float:
        t = self.t
        cands: list[float] = []
        if self._incoming_on():
            self._schedule_hits(t)
            cands.append(self.hits[0][0])
        for f in self.flasks.values():
            if f is not None and f.active:
                cands.append(f.active_until)
        if self.curse_pending_at is not None:
            cands.append(self.curse_pending_at)
        if self.curse_active:
            cands.append(self.curse_until)
        if self.sigil_active:
            cands.append(self.sigil_until)
        cands.extend(x for x in (self.dot_until, self.shock_until) if x > t)
        cands.extend(ig["until"] for ig in self.ignites if ig["until"] > t)
        if self.poisons:
            cands.append(self.poisons[0][1])
        if self.poison_live:
            cands.append(self.poison_live[0])
        if self.necrotic:
            cands.append(self.necrotic[0][0])
        return min((c for c in cands if c > t + EPS), default=math.inf)

    def _next_crossing(self) -> float:
        """Earliest time a continuous process crosses something that matters."""
        t = self.t
        best = math.inf
        if self._dot_running():
            dps = self._curse_dot()
            if dps > 0 and self.remaining > 0:
                best = min(best, t + self.remaining / dps)
        l_rate = self._life_rate()
        if l_rate < 0 and self.life > DEATH_LIFE:
            best = min(best, t + self.life / -l_rate)
        if not self.use_flasks:
            return best
        for pool, f in self.flasks.items():
            if f is None or f.recovery <= 0 or (f.seconds > 0 and f.active):
                continue
            if self._wants(pool):
                if f.charges + TOL < f.cost and f.per_second > 0 and f.capacity + TOL >= f.cost:
                    best = min(best, t + (f.cost - f.charges) / f.per_second)
                continue
            rate, value, maximum, thr = (
                (self._mana_rate(), self.mana, self.max_mana, self.mana_threshold)
                if pool == "mana"
                else (l_rate, self.life, self.max_life, self.life_threshold)
            )
            if rate >= 0 or f.capacity + TOL < f.cost:
                continue
            # Both the need and charge supply can cross their thresholds during one long use.
            cost = self.main_action.mana_cost if pool == "mana" else self.main_action.life_cost
            trigger = thr * maximum - 2 * TOL
            if cost > 0:
                trigger = max(trigger, cost + (LIFE_MARGIN - TOL if pool == "life" else -2 * TOL))
            if trigger > 0:
                need_at = t + (value - trigger) / -rate
                ready_at = t
                if f.charges + TOL < f.cost:
                    if f.per_second <= 0:
                        continue
                    ready_at += (f.cost - f.charges) / f.per_second
                best = min(best, max(need_at, ready_at, t + EPS))
        return best

    def _process_due(self) -> int:
        t = self.t
        n = 0
        changed = True
        while changed and self.outcome is None:
            changed = False
            for f in self.flasks.values():
                if f is not None and f.active and f.active_until <= t + EPS:
                    f.active, f.rate, f.active_until = False, 0.0, -math.inf
                    n += 1
                    changed = True
            if self.curse_pending_at is not None and self.curse_pending_at <= t + EPS:
                self.curse_active = True
                self.curse_until = self.curse_pending_at + self.curse["seconds"]
                self.curse_pending_at = None
                self._trace("curse_active", until=self.curse_until)
                n += 1
                changed = True
            if self.curse_active and self.curse_until <= t + EPS:
                self.curse_active, self.curse_until = False, -math.inf
                self._trace("curse_expired")
                n += 1
                changed = True
            if self.sigil_active and self.sigil_until <= t + EPS:
                self._sigil_end("sigil_expired")
                n += 1
                changed = True
            if self.ignites and any(ig["until"] <= t + EPS for ig in self.ignites):
                self.ignites = [ig for ig in self.ignites if ig["until"] > t + EPS]
                n += 1
            if self.poison_live and self.poison_live[0] <= t + EPS:
                while self.poison_live and self.poison_live[0] <= t + EPS:
                    heapq.heappop(self.poison_live)
                n += 1
            if self.poisons and self.poisons[0][1] <= t + EPS:
                while self.poisons and self.poisons[0][1] <= t + EPS:
                    self.poisons.pop(0)
                self._poison_rate()
                n += 1
            if self.necrotic and self.necrotic[0][0] <= t + EPS:
                while self.necrotic and self.necrotic[0][0] <= t + EPS:
                    heapq.heappop(self.necrotic)
                self._poison_rate()
                n += 1
            if -math.inf < self.dot_until <= t + EPS:
                self.dot_until = -math.inf
                n += 1
            if -math.inf < self.shock_until <= t + EPS:
                self.shock_until = -math.inf
                n += 1
            while self._incoming_on() and self.hits and self.hits[0][0] <= t + EPS:
                _, dodge = self.hits.popleft()
                self._incoming(dodge)
                n += 1
                if self.outcome is not None:
                    return n
        return n

    def _incoming(self, dodge: bool) -> None:
        self.incoming_hits += 1
        if dodge:
            self.hits_dodged += 1
            self.dodge_until = max(self.dodge_until, self.t + self.dodge_seconds)
            self._trace("dodge")
            self._sigil_leave("dodge")
            return
        if _roll(self.rng_block, self.block_chance):
            self.hits_blocked += 1
            self._trace("block")
            return
        pool = self.max_life + self.max_es + self.max_ward
        if self.phys_max_hit > 0:
            amount = self.incoming_hit * pool / self.phys_max_hit
        else:
            amount = self.life + self.es + self.ward
        self.hits_taken += 1
        if self.es_recharge is not None and amount > 0:
            self.es_recharge_from = self.t + self.es_recharge["delay"]
            self.es_delay_resets += 1
        es_part = min(self.es, amount)
        self.es -= es_part
        self.es_taken += es_part
        life_part = amount - es_part
        if self.ward > 0:
            # Life first falls to 1 (never raised when already below 1), then ward takes what is left.
            to_one = max(0.0, self.life - 1.0)
            ward_part = min(self.ward, max(0.0, life_part - to_one))
            if ward_part > 0:
                self.ward -= ward_part
                self.ward_taken += ward_part
                life_part -= ward_part
        eff = min(life_part, max(0.0, self.life))
        self.life -= eff
        self.life_taken += eff
        self.overkill_taken += life_part - eff
        self.min_life = min(self.min_life, self.life)
        self._trace("hit_taken", damage=amount)
        if self.life <= DEATH_LIFE:
            self._die("incoming_hit")

    def _die(self, cause: str) -> None:
        self.outcome = "death"
        self.death_cause = cause
        self._trace("death", cause=cause)

    def _limit(self) -> None:
        self.limit_reached = True
        self.outcome = "timeout"

    def _advance(self, target: float, stop_on_event: bool) -> str:
        """Run the clock towards target. Returns reached, event, kill, death, timeout or limit."""
        requested = target
        target = min(target, self.end)
        while True:
            self.ops += 1
            if self.ops > MAX_OPERATIONS:
                self._limit()
                return "limit"
            events = self._process_due()
            if self.outcome is not None:
                return self.outcome
            if self._drink_check():
                events += 1
            if self.t >= target - EPS:
                if requested > self.end + EPS:
                    self.outcome = "timeout"
                    return "timeout"
                return "reached"
            if stop_on_event and events:
                return "event"
            seg_end = min(target, self._next_event_time(), self._next_crossing())
            self._integrate(seg_end - self.t)
            self.t = seg_end
            if self.life <= DEATH_LIFE:
                self._die("degeneration")
                return "death"
            if self.engaged and self.remaining <= self.kill_tol:
                self._handle_kill("dot")
                return "kill"

    def _timed(self, target: float, bucket: str, stop_on_event: bool) -> str:
        start = self.t
        status = self._advance(target, stop_on_event)
        self.time[bucket] += self.t - start
        return status

    # ----- targets -------------------------------------------------------

    def _engage(self) -> None:
        self.engaged = True
        self.engage_time = self.t
        self.remaining = self.target_life
        self.hits.clear()
        self.hit_index = 0
        if self.phases:
            self.phase_pause = False
            ph = self.phases[self.phase_index]
            self.remaining = ph["life"]
            ph["started"] = self.t
            ph["damage_start"], ph["overkill_start"] = self.damage, self.overkill
            self._trace("engage", pack=self.packs_killed + 1, phase=self.phase_index + 1)
        else:
            self._trace("engage", pack=self.packs_killed + 1)
        self.kill_tol = self.remaining * 1e-9
        if self.remaining <= self.kill_tol:
            self._handle_kill("empty")

    def _damage_target(self, amount: float, kind: str) -> float:
        if not self.engaged or amount <= 0:
            return 0.0
        eff = min(amount, self.remaining)
        self.remaining -= eff
        self.damage += eff
        self.overkill += amount - eff
        if kind == "dot":
            self.dot_damage += eff
        else:
            self.hit_damage += eff
        if self.remaining <= self.kill_tol:
            self._handle_kill(kind)
        return eff

    def _close_phase(self, source: str) -> None:
        ph = self.phases[self.phase_index]
        ph["ended"] = self.t
        ph["damage"] = self.damage - ph["damage_start"]
        ph["overkill"] = self.overkill - ph["overkill_start"]
        ph["source"] = source

    def _break_phase(self, source: str) -> None:
        """End a non-final phase: clear everything bound to the target, keep the player's state, start the pause."""
        self._close_phase(source)
        pause = self.phases[self.phase_index]["pause"]
        self.remaining = 0.0
        self.engaged = False
        self.hits.clear()
        self.dot_until = self.shock_until = -math.inf
        self.ignites = []
        self._poison_clear()
        self.applied_step = None
        self.curse_active, self.curse_until, self.curse_pending_at = False, -math.inf, None
        self._sigil_end("sigil_lost")
        self.channel_end = -math.inf  # the channel breaks; the ramp restarts in the next phase
        self.unbounded_wait = None
        self._trace("phase_break", phase=self.phase_index + 1, source=source, pause=pause)
        self.phase_index += 1
        self.phase_pause = True
        self.travel_until = self.t + pause

    def _handle_kill(self, source: str) -> None:
        if self.phases:
            if self.phase_index < len(self.phases) - 1:
                self._break_phase(source)
                return
            self._close_phase(source)
        self.channel_end = -math.inf
        self.packs_killed += 1
        self.kills += self.kills_per_pack
        if self.first_kill is None:
            self.first_kill = self.t
        self.remaining = 0.0
        self.engaged = False
        self.hits.clear()
        self.dot_until = self.shock_until = -math.inf
        self.ignites = []
        self._poison_clear()
        self.curse_active, self.curse_until, self.curse_pending_at = False, -math.inf, None
        self._sigil_end("sigil_lost")
        if self.kill_charges:
            for f in self.flasks.values():
                if f is not None:
                    f.add_charges(f.per_kill * self.kills_per_pack)
        self._trace("kill", pack=self.packs_killed, source=source)
        if self.packs_killed >= self.packs:
            self.outcome = "kill"
        else:
            self.travel_until = self.t + self.travel

    # ----- decisions -----------------------------------------------------

    def _candidates(self) -> list[_Action]:
        out: list[_Action] = []
        t = self.t
        if self.curse_usable and not self.curse_active and self.curse_pending_at is None:
            c = self.curse
            out.append(_Action("curse", c["action_seconds"], c["mana_cost"], c["life_cost"]))
        if (
            self.combo
            and self.charges < MAX_SPENDER_CHARGES
            and self.shock_until > t + self.builder_action.seconds + EPS
        ):
            out.append(self.builder_action)
        # Save resources for a damage-enabling curse instead of repeatedly paying for empty hits.
        lands = t + self.main_action.seconds
        cursed = self.curse_active and self.curse_until > lands + EPS
        if self.curse_pending_at is not None:
            cursed = self.curse_pending_at <= lands + EPS < self.curse_pending_at + self.curse["seconds"]
        hit = self.curse["hit"] if cursed else self.hit
        dot = self.curse["dot_dps"] if cursed else self.dot_dps
        if hit > 0 or (dot > 0 and self.dot_seconds > 0) or self.combo_reachable or self.poison_reachable:
            if self.bite and self.bite_stabs >= self.bite_after and self._bite_worth(t + self.bite_action.seconds):
                out.append(self.bite_action)
            out.append(self.main_action)
            if self.sigil_usable and not (self.sigil_active and self.sigil_in):
                out.insert(0, self.sigil_action)  # before the curse
        return out

    def _blockers(self, act: _Action) -> dict[str, float]:
        """Reasons the action cannot start now, each with the earliest time it could clear."""
        t = self.t
        out: dict[str, float] = {}
        if act.kind == "main" and self.cooldown_ready > t + EPS:
            out["cooldown"] = self.cooldown_ready
        if act.kind == "main" and self.pace and self.pace_ready > t + EPS:
            out["pace"] = self.pace_ready
        if act.kind == "sigil":
            while self.sigil_recharges and self.sigil_recharges[0] <= t + EPS:
                self.sigil_recharges.pop(0)
            if len(self.sigil_recharges) >= self.sigil["stored_uses"]:
                out["cooldown"] = self.sigil_recharges[0]
        span = act.seconds
        if act.kind == "main" and self.channel:
            need = act.seconds
            if not self._continuing():
                span = self.channel["commit"]
                need = max(self.channel["min_fuel"], span)
            if self.fuel + TOL < need:
                out["fuel"] = math.inf  # fuel only comes from mana spent on another action
        if act.life_cost > 0 and self.life - act.life_cost < LIFE_MARGIN:
            out["life"] = self._time_to("life", act.life_cost + 2 * LIFE_MARGIN)
        mana_needed = act.mana_cost
        if act.kind == "curse" and not (self.hit or self.dot_dps or self.combo_reachable):
            # Leave enough for the first damaging action when possible.
            reserve = max(0.0, self.main_action.mana_cost - self.mana_regen * act.seconds)
            mana_needed = max(mana_needed, min(self.max_mana, mana_needed + reserve))
        if mana_needed > self.mana + TOL:
            out["mana"] = self._time_to("mana", mana_needed)
        if self.windows:
            active, win_end, next_start = self._window(t)
            if span > self.active + EPS:
                out["window"] = math.inf
            elif not active or t + span > win_end + EPS:
                out["window"] = next_start
        dodge_at = self._next_dodge_before(t + span)
        if dodge_at is not None and dodge_at < t + span - EPS:
            out["dodge"] = dodge_at
        return out

    def _choose(self) -> tuple[_Action | None, dict[str, float], float]:
        main_blockers: dict[str, float] = {"no_damage": math.inf}
        wake = math.inf
        # A hit can land at activation even if it starts before the curse takes effect.
        if self.curse_pending_at is not None:
            start = self.curse_pending_at - self.main_action.seconds
            if start > self.t + EPS:
                wake = start
        for act in self._candidates():
            blockers = self._blockers(act)
            if not blockers:
                return act, {}, self.t
            if act.kind == "main" or "no_damage" in main_blockers:
                main_blockers = blockers
            wake = min(wake, max(blockers.values()))
        return None, main_blockers, wake

    def _perform(self, act: _Action) -> None:
        self.unbounded_wait = None
        paid = min(act.mana_cost, self.mana)
        self.mana -= paid
        self.mana_spent += paid
        self.life -= act.life_cost
        self.life_spent += act.life_cost
        self.min_mana = min(self.min_mana, self.mana)
        self.min_life = min(self.min_life, self.life)
        self._sigil_spend(paid)
        if act.kind == "bite":
            self.bite_started += 1
        if act.kind == "sigil" and self.sigil["cooldown"] > 0:
            start = self.sigil_recharges[-1] if self.sigil_recharges else self.t
            self.sigil_recharges.append(start + self.sigil["cooldown"])
        if act.kind == "main":
            self.main_started += 1
            if self.cooldown > 0:
                self.cooldown_ready = self.t + self.cooldown
            if self.pace:
                if self.pace_held:
                    self.pace_delayed_starts += 1
                self.pace_held = False
                self.pace_ready = self.t + self.pace["spacing"]
            if self.channel:
                if not self._continuing():
                    self.channel_start = self.t
                    self.channels += 1
                    self._trace("channel_start", fuel=round(self.fuel, 6))
                self.pulse_step = self._ramp_step(self.t - self.channel_start)
                spend = min(self.fuel, act.seconds)
                self.fuel -= spend
                self.fuel_spent += spend
        else:
            self._gain_fuel(paid)
        finish = self.t + act.seconds
        # Ignite has its own clock. A target can die or change phase before even the first pulse lands.
        if act.kind == "main" and self._compounding():
            interval = self.channel["compound_interval"]
            count = math.floor((self.t - self.channel_start + EPS) / interval) + 1
            while (tick := self.channel_start + count * interval) <= finish + EPS:
                status = self._timed(min(tick, finish), _ACTION_BUCKET[act.kind], stop_on_event=False)
                if status != "reached":
                    if status == "kill":
                        self.cancelled += 1
                        self._trace("cancelled", action=act.kind)
                    return
                self._compound(count)
                count += 1
        start = self.t
        status = self._timed(finish, _ACTION_BUCKET[act.kind], stop_on_event=False)
        if act.kind == "bite":
            self.bite_seconds += self.t - start
        if status == "reached":
            self._complete(act)
        elif status == "kill":
            self.cancelled += 1
            if act.kind == "bite":
                self.bite_cancelled += 1
            self._trace("cancelled", action=act.kind)

    def _complete(self, act: _Action) -> None:
        t = self.t
        if act.kind == "curse":
            self.curse_casts += 1
            delay = self.curse["delay"]
            if delay <= 0:
                self.curse_active = True
                self.curse_until = t + self.curse["seconds"]
            else:
                self.curse_pending_at = t + delay
            self._trace("curse_cast")
            return
        if act.kind == "sigil":
            self.sigil_casts += 1
            self.sigil_active = self.sigil_in = True
            self.sigil_until = t + self.sigil["seconds"]
            self.sigil_stage, self.sigil_mana, self.sigil_last_gain = 1, 0.0, t
            self.sigil_max_stage = max(self.sigil_max_stage, 1)
            self._trace("sigil_cast", until=self.sigil_until)
            return
        if act.kind == "builder":
            self.builder_uses += 1
            shocked = self.shock_until > t - EPS
            if self.combo["builder_hit"] > 0:
                self._leech(act.seconds)
            self._damage_target(self.combo["builder_hit"], "hit")
            if shocked:
                self.shock_until = -math.inf
                self.charges = min(MAX_SPENDER_CHARGES, self.charges + 1)
            else:
                self.builder_whiffs += 1
            self._trace("builder", charges=self.charges)
            return
        if act.kind == "bite":
            self._bite_press(act)
            return
        self.main_uses += 1
        if self.poison:
            self._poison_press(act)
            return
        if self.channel:
            self.channel_end = t
        amount = self._curse_hit()
        if self.combo and self.charges >= 1:
            amount += self.combo["extra_hit"]
            self.charges -= 1
            self.charged_uses += 1
        mult = self._sigil_mult()
        amount *= mult
        if amount > 0:
            self._leech(act.seconds, main=True)
        self._damage_target(amount, "hit")
        if self.engaged:
            step = self.pulse_step if self.channel else {}
            possible_dot = max(step.get("dot_dps", self.dot_dps), step.get("curse_dot_dps") or
                               (self.curse["dot_dps"] if self.curse else 0.0))
            if not self._compounding() and self.dot_seconds > 0 and possible_dot > 0:
                self.dot_until = t + self.dot_seconds
                self.dot_applications += 1
                self.dot_mult = self._sigil_mult(dot=True)
                if self.channel:
                    self.applied_step = self.pulse_step
            if self.combo and self.combo["shock_seconds"] > 0 and _roll(self.rng_shock, self.combo["shock_chance"]):
                self.shock_until = t + self.combo["shock_seconds"]
                self.shocks_applied += 1
        self._trace("main", damage=amount)

    # ----- poison --------------------------------------------------------

    def _poison_clear(self) -> None:
        """Clear the target's poisons, Necrotic ones included; the player's application history is kept."""
        self.poisons = []
        self.poison_live.clear()
        self.poison_rate = 0.0
        self.necrotic = []
        self.necrotic_rate = 0.0
        self.bite_stabs = 0

    def _poison_max_seconds(self) -> float:
        d = self.poison["durations"]
        return max(d) if d is not None else self.poison["seconds"]

    def _poison_recent_count(self) -> int:
        """Successful applications by the player in the last four seconds, one exactly four seconds old excluded."""
        t = self.t
        return sum(1 for h in self.poison_history if t - h < POISON_RECENT_WINDOW - EPS)

    def _poison_rate(self) -> None:
        limit = self.poison["limit"]
        dps = [e[0] for e in self.poisons]
        self.poison_rate = sum(dps) if len(dps) <= limit else sum(heapq.nlargest(limit, dps))
        self.dot_until = self.poisons[-1][1] if self.poisons else -math.inf
        if self.necrotic:
            self.necrotic_rate = sum(e[2] for e in self.necrotic)
            self.dot_until = max(self.dot_until, max(e[0] for e in self.necrotic))
        else:
            self.necrotic_rate = 0.0

    def _poison_press(self, act: _Action) -> None:
        """One completed press: every hand rolls to land, then to poison, each roll drawn once."""
        if self.bite:
            self.bite_stabs += 1  # a kill or phase break from this press resets it
        rolls = []
        for hand in self.poison["hands"]:
            landed = _roll(self.rng_poison_hit, hand["hit_chance"])
            poisons = landed and _roll(self.rng_poison_chance, hand["poison_chance"])
            rolls.append((hand, landed, poisons))
        self.poison_hand_attempts += len(rolls)
        landed_hit = sum(hand["hit"] for hand, landed, _ in rolls if landed)
        landed_any = any(landed for _, landed, _ in rolls)
        self.poison_hand_hits += sum(1 for _, landed, _ in rolls if landed)
        self.poison_misses += sum(1 for _, landed, _ in rolls if not landed)
        if not landed_any:
            self.poison_total_misses += 1
        else:
            # Keep the existing recovery totals inclusive of flat on-hit gains.
            mana = sum(h["mana_on_hit"] for h, hit, _ in rolls if hit)
            life = sum(h["life_on_hit"] for h, hit, _ in rolls if hit)
            self.mana_leech_gained += self._gain("mana", mana)
            self.life_leech_gained += self._gain("life", life)
            if landed_hit > 0 and self.poison_damage_chance > 0:
                self._leech(act.seconds / self.poison_damage_chance, main=True)
        # Both hits belong to one stab. Count overkill on this target only.
        if landed_hit > 0:
            self._damage_target(landed_hit, "hit")
        for hand, _, poisons in rolls:
            if not self.engaged:
                break
            if poisons:
                self._poison_apply(hand)
        self._trace("main", damage=landed_hit, poisons=len(self.poisons))

    def _poison_apply(self, hand: dict[str, Any]) -> None:
        durations = self.poison["durations"]
        recent = self._poison_recent_count()
        seconds = durations[recent] if durations is not None else self.poison["seconds"]
        first = not self.poison_live and not self.necrotic
        dps = hand["first_dps"] if first else hand["repeat_dps"]
        r = hand["roll"]
        if r is not None:
            if _roll(self.rng_poison_roll, r["crit_chance"]):
                value = self.rng_poison_roll.uniform(r["crit_low"], r["crit_high"])
            else:
                value = self.rng_poison_roll.uniform(r["low"], r["high"])
            dps *= value / r["mean"]
        if seconds <= 0 or dps <= 0:
            return
        until = self.t + seconds
        self.poison_applications += 1
        self.poison_first += first
        self.dot_applications += 1
        self.poison_history.append(self.t)
        self.poison_by_recent[recent] += 1
        self.poison_duration_total += seconds
        heapq.heappush(self.poison_live, until)
        limit = self.poison["limit"]
        kept = []
        pos = 0  # insertion index keeping expiry order, after entries that expire no later
        for e in self.poisons:
            # Beaten only by a poison at least as strong that also lasts at least as long: then it is
            # outranked for the whole of its remaining life.
            if dps >= e[0] and until >= e[1]:
                e[2] += 1
                # Outlasted by limit stronger poisons: it can never deal damage again (unless a Bite converts
                # its betters, so with Bite enabled it is kept for conversion).
                if e[2] >= limit and not self.bite:
                    self.poison_discarded += 1
                    continue
            kept.append(e)
            if e[1] <= until:
                pos = len(kept)
        kept.insert(pos, [dps, until, 0, seconds])  # [dps, expiry, times beaten, full duration]
        if len(kept) > MAX_POISON_ENTRIES:
            weakest = min(range(len(kept)), key=lambda i: kept[i][0])
            kept.pop(weakest)
            self.poison_capped += 1
        self.poisons = kept
        self._poison_rate()
        self.poison_peak = max(self.poison_peak, min(len(self.poisons), limit))
        self.poison_peak_live = max(self.poison_peak_live, len(self.poison_live))

    # ----- Viper's Bite ---------------------------------------------------

    def _bite_worth(self, lands: float) -> bool:
        """A Bite is worth starting only if some regular poison is still unexpired when it lands."""
        return bool(self.poisons) and self.poisons[-1][1] > lands + EPS

    def _bite_press(self, act: _Action) -> None:
        """One completed Bite: hands roll to land; any landed hand converts regular poison to Necrotic Poison."""
        b = self.bite
        self.bite_uses += 1
        self.bite_stabs = 0
        landed = [h for h in b["hands"] if _roll(self.rng_bite_hit, h["hit_chance"])]
        self.bite_hand_attempts += len(b["hands"])
        self.bite_hand_hits += len(landed)
        hit = sum(h["hit"] for h in landed)
        converted = 0
        if not landed:
            self.bite_misses += 1
        else:
            mana = sum(h["mana_on_hit"] for h in landed)
            life = sum(h["life_on_hit"] for h in landed)
            self.mana_leech_gained += self._gain("mana", mana)
            self.life_leech_gained += self._gain("life", life)
            if hit > 0 and b["damage_chance"] > 0:
                seconds = act.seconds / b["damage_chance"]
                if b["mana_leech"] > 0:
                    g = self._gain("mana", b["mana_leech"] * seconds)
                    self.mana_leech_gained += g
                    self.bite_mana_leech += g
                if b["life_leech"] > 0:
                    g = self._gain("life", b["life_leech"] * seconds)
                    self.life_leech_gained += g
                    self.bite_life_leech += g
        if hit > 0:
            self.bite_hit_damage += self._damage_target(hit, "hit")
        if landed and self.engaged:
            converted = self._bite_convert()
        self._trace("bite", damage=hit, landed=len(landed), converted=converted, necrotic=len(self.necrotic),
                    poisons=len(self.poisons))

    def _bite_convert(self) -> int:
        t = self.t
        live = [e for e in self.poisons if e[1] > t + EPS]
        if not live:
            return 0
        if self.bite_mode == "all":
            chosen, rest = live, []
            self.poison_live.clear()  # every unexpired regular poison is converted
        else:
            limit = self.poison["limit"]
            order = sorted(range(len(live)), key=lambda i: (live[i][0], live[i][1]), reverse=True)
            pick = set(order[:limit])
            chosen = [live[i] for i in sorted(pick)]
            rest = [live[i] for i in range(len(live)) if i not in pick]
            for e in chosen:
                try:
                    self.poison_live.remove(e[1])
                except ValueError:
                    pass
            heapq.heapify(self.poison_live)
        self.poisons = rest
        for e in chosen:
            self.necrotic_seq += 1
            heapq.heappush(self.necrotic, (t + e[3], self.necrotic_seq, e[0]))
            if len(self.necrotic) > MAX_POISON_ENTRIES:
                weakest = min(range(len(self.necrotic)), key=lambda i: (self.necrotic[i][2], self.necrotic[i][0]))
                self.necrotic.pop(weakest)
                heapq.heapify(self.necrotic)
                self.bite_capped += 1
        self.bite_converting += 1
        self.bite_conversions += len(chosen)
        self.bite_peak_necrotic = max(self.bite_peak_necrotic, len(self.necrotic))
        self._poison_rate()
        return len(chosen)

    def _compound(self, count: int) -> None:
        """Replace this use's Ignite with one compounded from every application so far in the channel."""
        if self.dot_seconds <= 0:
            return
        interval = self.channel["compound_interval"]
        step = self._ramp_step(count * interval)
        if max(float(step["dot_dps"]), float(step.get("curse_dot_dps") or 0.0)) <= 0:
            return
        applied_at = self.channel_start + count * interval
        self.ignites = [ig for ig in self.ignites if ig["use"] != self.channels]
        self.ignites.append({"use": self.channels, "count": count, "step": step, "until": applied_at + self.dot_seconds,
                             "mult": self._sigil_mult(dot=True)})
        self.dot_until = max(ig["until"] for ig in self.ignites)
        self.dot_applications += 1
        self.compound_applications += 1
        self.compound_max_count = max(self.compound_max_count, count)
        self._trace("compound_ignite", count=count, until=applied_at + self.dot_seconds)

    # ----- basic attack ---------------------------------------------------

    def _basic_blockers(self) -> dict[str, float]:
        """Why the cost-free basic attack cannot start now: only its own window and a planned dodge matter."""
        t = self.t
        span = self.basic["action_seconds"]
        out: dict[str, float] = {}
        if self.windows:
            active, win_end, next_start = self._window(t)
            if span > self.active + EPS:
                out["window"] = math.inf
            elif not active or t + span > win_end + EPS:
                out["window"] = next_start
        dodge_at = self._next_dodge_before(t + span)
        if dodge_at is not None and dodge_at < t + span - EPS:
            out["dodge"] = dodge_at
        return out

    def _perform_basic(self) -> None:
        """One committed basic attack: no cost and no cooldown; damage and its own leech land on completion."""
        self.unbounded_wait = None
        self.basic_started += 1
        status = self._timed(self.t + self.basic["action_seconds"], "basic_attack", stop_on_event=False)
        if status == "reached":
            self.basic_uses += 1
            amount = self.basic["hit"]
            seconds = self.basic["action_seconds"]
            if self.basic["mana_leech"] > 0:
                g = self._gain("mana", self.basic["mana_leech"] * seconds)
                self.mana_leech_gained += g
                self.basic_mana_leech += g
            if self.basic["life_leech"] > 0:
                g = self._gain("life", self.basic["life_leech"] * seconds)
                self.life_leech_gained += g
                self.basic_life_leech += g
            eff = self._damage_target(amount, "hit")
            self.basic_damage += eff
            self._trace("basic_attack", damage=amount, dealt=eff)
        elif status == "kill":
            self.basic_cancelled += 1
            self._trace("cancelled", action="basic_attack")

    def _wait(self, blockers: dict[str, float], wake: float, *, retry_basic: float = math.inf) -> None:
        active, window_end, next_start = self._window(self.t)
        reason = max(blockers, key=lambda r: (blockers[r], -_REASON_ORDER.index(r)))
        bucket = "movement" if self.windows and not active else _REASON_BUCKET[reason]
        if bucket == "movement":
            self._sigil_leave("movement")
        if math.isfinite(wake):
            self.unbounded_wait = None
            target = max(wake, self.t + EPS)
        else:
            self.unbounded_wait = reason
            target = self.end
        # A chance to retry the basic swing does not make the main skill affordable.
        if retry_basic < target:
            target = max(retry_basic, self.t + EPS)
        if self.windows:
            target = min(target, window_end if active else next_start)
        self._timed(target, bucket, stop_on_event=True)

    # ----- run -----------------------------------------------------------

    def run(self) -> None:
        if self.end <= EPS:
            self.outcome = "timeout"
            return
        if self.start_overridden:
            self._trace("start", start_life=self.start_life, start_mana=self.start_mana)
        self._engage()
        while self.outcome is None:
            if self.t >= self.end - EPS:
                self.outcome = "timeout"
                break
            self.ops += 1
            if self.ops > MAX_OPERATIONS:
                self._limit()
                break
            if not self.engaged:
                if self.t >= self.travel_until - EPS:
                    self._engage()
                else:
                    bucket = "phase_wait" if self.phase_pause else "travel"
                    self._timed(self.travel_until, bucket, stop_on_event=True)
                continue
            if self.dodge_until > self.t + EPS:
                self._timed(self.dodge_until, "dodge_roll", stop_on_event=True)
                continue
            self._drink_check()
            act, blockers, wake = self._choose()
            if act is not None:
                self._perform(act)
            elif self.basic and ("mana" in blockers or "cooldown" in blockers or "pace" in blockers):
                real_block = "mana" in blockers or "cooldown" in blockers
                # A swing started during a real cooldown can finish after the pacing timer.
                # Count a delay only if we actually passed up an otherwise ready main.
                if "pace" in blockers and len(blockers) == 1:
                    self.pace_held = True
                basic_blockers = self._basic_blockers()
                if not basic_blockers:
                    if "pace" in blockers:
                        self.pace_basic_started += 1
                        self.pace_basic_only += not real_block  # would not swing without the voluntary floor
                    self._perform_basic()
                else:
                    # Wake for whichever comes first: the main skill or room for a basic attack.
                    self._wait(blockers, wake, retry_basic=max(basic_blockers.values()))
            else:
                self._wait(blockers, wake)
        if self.outcome == "timeout":
            self._trace("timeout")

    def _life_left(self) -> float:
        """Target life still to deal: the current phase's remainder plus every phase not yet started."""
        if not self.phases:
            return self.remaining if self.engaged else 0.0
        if self.outcome == "kill":
            return 0.0
        left = self.remaining if self.engaged else 0.0
        for ph in self.phases:
            if ph["started"] is None:
                left += ph["life"]
        return left

    def _phase_result(self, r6: Any) -> dict[str, Any]:
        rows = []
        for i, ph in enumerate(self.phases):
            started, ended = ph["started"], ph["ended"]
            if started is None:
                status, damage, overkill, left = "not_reached", 0.0, 0.0, ph["life"]
            elif ended is None:
                status, left = "in_progress", (self.remaining if self.engaged else ph["life"])
                damage, overkill = self.damage - ph["damage_start"], self.overkill - ph["overkill_start"]
            else:
                status = "killed" if i == len(self.phases) - 1 else "broken"
                damage, overkill, left = ph["damage"], ph["overkill"], 0.0
            pause_end = None
            if status == "broken":
                nxt = self.phases[i + 1]["started"]
                pause_end = nxt if nxt is not None else min(self.t, ended + ph["pause"])
            rows.append({
                "phase": i + 1,
                "life": r6(ph["life"]),
                "pause_after_seconds": r6(ph["pause"]),
                "status": status,
                "started_seconds": r6(started) if started is not None else None,
                "ended_seconds": r6(ended) if ended is not None else None,
                "fight_seconds": r6((ended if ended is not None else self.t) - started) if started is not None else 0.0,
                "pause_waited_seconds": r6(pause_end - ended) if pause_end is not None else 0.0,
                "damage": r6(damage),
                "overkill_damage": r6(overkill),
                "life_remaining": r6(left),
                "ended_by": ph["source"],
            })
        done = sum(1 for row in rows if row["status"] in ("broken", "killed"))
        current = None if self.outcome == "kill" else min(self.phase_index + 1, len(self.phases))
        return {
            "phases": rows,
            "phases_total": len(self.phases),
            "phases_completed": done,
            "current_phase": current,
            "in_phase_pause": self.phase_pause and self.outcome != "kill",
        }

    def _base_assumptions(self) -> list[str]:
        if self.es_recharge is None:
            return list(ASSUMPTIONS)
        base = [_ES_POOL_ASSUMPTION if a == _ES_NO_RECHARGE + _ES_POOL_ASSUMPTION else a for a in ASSUMPTIONS]
        return base + list(ES_RECHARGE_ASSUMPTIONS)

    def result(self) -> dict[str, Any]:
        r6 = lambda x: round(float(x), 6) + 0.0  # noqa: E731  (+0.0 normalises -0.0)
        elapsed = self.t
        mf, lf = self.flasks["mana"], self.flasks["life"]
        out: dict[str, Any] = {
            "model": MODEL,
            "outcome": self.outcome,
            "elapsed_seconds": r6(elapsed),
            "damage": r6(self.damage),
            "dps": r6(self.damage / elapsed) if elapsed > 0 else 0.0,
            "main_uses": self.main_uses,
            "mana_flask_uses": mf.uses if mf else 0,
            "life_flask_uses": lf.uses if lf else 0,
            "end_mana": r6(self.mana),
            "end_life": r6(self.life),
            "mana_wait_seconds": r6(self.time["mana_wait"]),
            "skill": self.skill,
            "kind": self.kind,
            "seed": self.seed,
            "death_cause": self.death_cause,
            "end_energy_shield": r6(self.es),
            "min_mana": r6(self.min_mana),
            "min_life": r6(self.min_life),
            "hit_damage": r6(self.hit_damage),
            "dot_damage": r6(self.dot_damage),
            "overkill_damage": r6(self.overkill),
            "main_uses_started": self.main_started,
            "cancelled_uses": self.cancelled,
            "dot_applications": self.dot_applications,
            "builder_uses": self.builder_uses,
            "builder_whiffs": self.builder_whiffs,
            "charged_uses": self.charged_uses,
            "shocks_applied": self.shocks_applied,
            "spender_charges": self.charges,
            "curse_casts": self.curse_casts,
            "curse_uptime_seconds": r6(self.curse_uptime),
            "packs": self.packs,
            "packs_killed": self.packs_killed,
            "kills": r6(self.kills),
            "first_kill_seconds": r6(self.first_kill) if self.first_kill is not None else None,
            "target_life_remaining": r6(self._life_left()),
            "target_engaged": self.engaged,
            "kill_charges_enabled": self.kill_charges,
            "incoming_hits": self.incoming_hits,
            "hits_dodged": self.hits_dodged,
            "hits_blocked": self.hits_blocked,
            "hits_taken": self.hits_taken,
            "damage_taken": r6(self.es_taken + self.life_taken + self.ward_taken),
            "energy_shield_damage_taken": r6(self.es_taken),
            "life_damage_taken": r6(self.life_taken),
            "overkill_damage_taken": r6(self.overkill_taken),
            "mana_spent": r6(self.mana_spent),
            "mana_regen_gained": r6(self.mana_regen_gained),
            "mana_leech_gained": r6(self.mana_leech_gained),
            "mana_flask_gained": r6(mf.gained if mf else 0.0),
            "mana_flask_wasted": r6(mf.wasted if mf else 0.0),
            "mana_flask_charges": r6(mf.charges) if mf else None,
            "mana_flask_charges_gained": r6(mf.charges_gained) if mf else 0.0,
            "life_spent": r6(self.life_spent),
            "life_regen_gained": r6(self.life_regen_gained),
            "life_leech_gained": r6(self.life_leech_gained),
            "life_flask_gained": r6(lf.gained if lf else 0.0),
            "life_flask_wasted": r6(lf.wasted if lf else 0.0),
            "life_flask_charges": r6(lf.charges) if lf else None,
            "life_flask_charges_gained": r6(lf.charges_gained) if lf else 0.0,
            "stall_reason": self.unbounded_wait if self.outcome == "timeout" else None,
            "operations": self.ops,
            "operation_limit_reached": self.limit_reached,
            "clamped_inputs": list(self.clamped),
            "trace": self.trace,
            "trace_dropped": self.trace_dropped,
            "assumptions": self._base_assumptions() + (list(CHANNEL_ASSUMPTIONS) if self.channel else [])
            + (list(COMPOUND_ASSUMPTIONS) if self._compounding() else [])
            + (list(WARD_ASSUMPTIONS) if self.max_ward > 0 else [])
            + (list(PHASE_ASSUMPTIONS) if self.phases else [])
            + (list(SIGIL_ASSUMPTIONS) if self.sigil else [])
            + (list(POISON_ASSUMPTIONS) if self.poison else [])
            + (list(POISON_RECENT_ASSUMPTIONS) if self.poison and self.poison["durations"] is not None else [])
            + (list(BITE_ASSUMPTIONS) if self.bite else [])
            + (list(_PACED_BASIC_ASSUMPTIONS if self.pace else BASIC_ATTACK_ASSUMPTIONS) if self.basic else [])
            + (list(START_RESOURCE_ASSUMPTIONS) if self.start_overridden else [])
            + (list(PACE_ASSUMPTIONS) if self.pace else []),
        }
        if self.start_overridden:
            out.update({
                "start_life": r6(self.start_life),
                "start_mana": r6(self.start_mana),
                "start_resources": {
                    "life": r6(self.start_life),
                    "mana": r6(self.start_mana),
                    "max_life": r6(self.max_life),
                    "max_mana": r6(self.max_mana),
                    "life_fraction": r6(self.start_life / self.max_life) if self.max_life > 0 else None,
                    "mana_fraction": r6(self.start_mana / self.max_mana) if self.max_mana > 0 else None,
                    "overridden": [k for k, v in (("start_life", self.start_life_set),
                                                  ("start_mana", self.start_mana_set)) if v is not None],
                    "applied_at_seconds": 0.0,
                    "applied": "once_before_first_engagement",
                },
            })
        if self.basic:
            out.update({
                "basic_attack_skill": self.basic["skill"],
                "basic_attack_uses": self.basic_uses,
                "basic_attack_started": self.basic_started,
                "basic_attack_cancelled": self.basic_cancelled,
                "basic_attack_damage": r6(self.basic_damage),
                "basic_attack_mana_leech_gained": r6(self.basic_mana_leech),
                "basic_attack_life_leech_gained": r6(self.basic_life_leech),
            })
        if self.pace:
            waited = r6(self.time[_PACE_BUCKET])
            out[PACE_TIME_FIELD] = waited
            out["mana_pacing"] = {
                "enabled": True,
                "spacing_seconds": r6(self.pace["spacing"]),
                "spacing_basis": "main mana_cost / passive mana_regen",
                "mana_cost": r6(self.pace["mana_cost"]),
                "mana_regen": r6(self.pace["mana_regen"]),
                "initial_delay_seconds": 0.0,
                "timer": "from each main start; never reset by kills, travel or phase breaks",
                "pace_wait_seconds": waited,
                "main_starts_delayed": self.pace_delayed_starts,
                "delay_basis": "Main starts after a decision where pacing alone prevented the main skill.",
                "basic_attacks_started_while_paced": self.pace_basic_started,
                "basic_attacks_started_only_for_pacing": self.pace_basic_only,
                "next_main_allowed_seconds": r6(self.pace_ready) if math.isfinite(self.pace_ready) else None,
                "basic_attack_swings_when": "the main skill is held by pacing, mana or cooldown and the swing "
                                            "fits the movement window without overlapping a planned dodge",
                "time_reconciliation": "TIME_FIELDS plus pace_wait_seconds sum to elapsed_seconds",
                "omitted": ["flask_recovery", "main_and_basic_leech", "kill_rewards", "regeneration_changes",
                            "rotation_optimisation", "human_timing_error"],
            }
        if self.es_recharge is not None:
            out["energy_shield_recharged"] = r6(self.es_recharged)
            out["es_recharge"] = {
                "rate": r6(self.es_recharge["rate"]),
                "delay_seconds": r6(self.es_recharge["delay"]),
                "cap": r6(self.es_recharge["cap"]),
                "recharged": r6(self.es_recharged),
                "recharging_seconds": r6(self.es_recharging_seconds),
                "delay_resets": self.es_delay_resets,
                "recharge_from_seconds": r6(self.es_recharge_from) if math.isfinite(self.es_recharge_from) else None,
            }
        if self.max_ward > 0:
            out.update({
                "ward": r6(self.max_ward),
                "end_ward": r6(self.ward),
                "ward_damage_taken": r6(self.ward_taken),
                "ward_regen_gained": r6(self.ward_regen_gained),
            })
        if self.poison:
            out["poison"] = {
                "seconds": r6(self.poison["seconds"]),
                "limit": self.poison["limit"],
                "hands": len(self.poison["hands"]),
                "applications": self.poison_applications,
                "first_applications": self.poison_first,
                "peak_stacks": self.poison_peak,
                "peak_active_poisons": self.poison_peak_live,
                "damage": r6(self.poison_damage),
                "hand_attempts": self.poison_hand_attempts,
                "hand_hits": self.poison_hand_hits,
                "misses": self.poison_misses,
                "total_misses": self.poison_total_misses,
                "discarded_weaker": self.poison_discarded,
                "capped_entries": self.poison_capped,
                "active_at_end": len(self.poison_live),
                "dps_at_end": r6(self.poison_rate),
            }
            if self.poison["durations"] is not None:
                out["poison"].update({
                    "duration_mode": "recent_count",
                    "durations_by_recent_count": [r6(x) for x in self.poison["durations"]],
                    "recent_window_seconds": POISON_RECENT_WINDOW,
                    "recent_cap": POISON_RECENT_CAP,
                    "applications_by_recent_count": list(self.poison_by_recent),
                    "mean_duration_seconds": r6(self.poison_duration_total / self.poison_applications)
                    if self.poison_applications else None,
                    "recent_count_at_end": self._poison_recent_count(),
                })
            if self.bite:
                b = self.bite
                out["poison"]["bite"] = {
                    "enabled": True,
                    "after_stabs": self.bite_after,
                    "mode": self.bite_mode,
                    "action_seconds_each": r6(b["action_seconds"]),
                    "mana_cost": r6(b["mana_cost"]),
                    "life_cost": r6(b["life_cost"]),
                    "hands": len(b["hands"]),
                    "uses": self.bite_uses,
                    "uses_started": self.bite_started,
                    "cancelled": self.bite_cancelled,
                    "misses": self.bite_misses,
                    "hand_attempts": self.bite_hand_attempts,
                    "hand_hits": self.bite_hand_hits,
                    "converting_uses": self.bite_converting,
                    "conversions": self.bite_conversions,
                    "hit_damage": r6(self.bite_hit_damage),
                    "necrotic_damage": r6(self.necrotic_damage),
                    "regular_poison_damage": r6(self.poison_damage - self.necrotic_damage),
                    "peak_necrotic": self.bite_peak_necrotic,
                    "necrotic_at_end": len(self.necrotic),
                    "necrotic_dps_at_end": r6(self.necrotic_rate),
                    "capped_necrotic": self.bite_capped,
                    "mana_leech_gained": r6(self.bite_mana_leech),
                    "life_leech_gained": r6(self.bite_life_leech),
                    "action_seconds": r6(self.bite_seconds),
                    "time_bucket": "builder_action_seconds",
                    "stabs_since_bite": self.bite_stabs,
                    "serpent_modelled": False,
                    "omitted": ["serpent", "stealth_or_ambush_burst", "lunge_distance"],
                }
        if self.sigil:
            out["sigil"] = {
                "used": self.sigil_usable,
                "position": self.sigil_position,
                "casts": self.sigil_casts,
                "uptime_seconds": r6(min(self.sigil_uptime, elapsed)),
                "max_stage": self.sigil_max_stage,
                "stage_gains": self.sigil_stage_gains,
                "times_left": self.sigil_left,
                "mana_counted": r6(self.sigil_mana_counted),
                "mana_discarded": r6(self.sigil_mana_discarded),
                "active_at_end": self.sigil_active and self.sigil_in,
                "stage_at_end": self.sigil_stage if self.sigil_active else 0,
            }
            out["sigil_casts"] = self.sigil_casts
            out["sigil_uptime_seconds"] = out["sigil"]["uptime_seconds"]
            out["sigil_max_stage"] = self.sigil_max_stage
        if self.phases:
            out.update(self._phase_result(r6))
        if self.channel:
            out.update({
                "channel_starts": self.channels,
                "start_fuel_seconds": r6(self.start_fuel),
                "end_fuel_seconds": r6(self.fuel),
                "fuel_spent_seconds": r6(self.fuel_spent),
                "fuel_gained_seconds": r6(self.fuel_gained),
                "fuel_wasted_seconds": r6(self.fuel_wasted),
            })
            if self._compounding():
                out["compounding_ignite"] = {
                    "interval_seconds": r6(self.channel["compound_interval"]),
                    "applications": self.compound_applications,
                    "max_count": self.compound_max_count,
                }
        for bucket in _TIME_BUCKETS:
            out[f"{bucket}_seconds"] = r6(self.time[bucket])
        return out


def simulate(profile: dict, scenario: dict, *, seed: int = 0, trace_limit: int = 0) -> dict:
    """Play one encounter and return flat JSON-ready results.

    ``profile`` and ``scenario`` use the flat fields described in the module
    docstring and are assumed to be validated by the caller. The same inputs and
    seed always produce the same output. ``trace_limit`` caps the event trace
    (at most ``MAX_TRACE`` entries; 0 disables it).
    """
    enc = _Encounter(profile, scenario, seed, trace_limit)
    enc.run()
    return enc.result()
