"""Damage a build can really keep up, next to the DPS PoB2 shows.

PoB2's `combined_dps` is a snapshot: the selected part of the skill, used back to back. It is too high when each use
needs something the player must first earn (a charge, a corpse, Glory, Combo, an Infusion, a Freeze), or when only one
bomb, storm or totem fits. It is too low when the build's own second hit, stage, shock or enhanced part is left out.

Whose damage it is stays visible: `reachable_boss_dps` is a loop that uses the main skill, `split` divides it by skill, and a
skill that would do better alone is only named beside it (`better_without`).

`reachable_damage(client, build_id, stats)` measures the parts of the main skill and at most two other skills of the
build, then works out one button loop against a lone boss that starts with no charges, corpses or stacks. The arithmetic
(`model`) is plain Python on the measured numbers, so every limit can be tested without PoB2.

What PoB2 0.28.1 already counts and this file must not add again (checked by toggling each on a live build): crossbow
reload, grenade and trap cooldowns, Snipe's draw time, one Twister hit per second, at most two Thunderstorm strikes a
second, Bonestorm's release rate, two Volcano sprays a second, how often a trigger gem goes off from the Energy the build
makes, Exposure from a skill in the build, curses in the build, damage per charge once "Do you use ... Charges?" is on,
and shock once "Is the enemy Shocked?" is on.

Three rules keep the numbers honest. The part of the skill that is selected in PoB2 is never taken as free: the plain part
is the base and the others are added at the rate the build can pay for. Whatever PoB2 or the game data does not say is in
ASSUMED and makes the result "estimated", with a range. When nothing says how often a skill is ready, there is no number.

For ranking code: call `reach_context(client, build_id)` once for the build being changed. `effective_factor(candidate_stats,
context)` makes a rough shortlist (None = unknown), and `remeasure(client, build_id, context)` gives the number to rank the
finalists by, after the change was made to the live session.
"""
from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any, Callable

SCENARIOS = ("low", "value", "high")
USELESS_RANGE = 10.0  # a high end more than this many times the low end says nothing: name what decides it instead
MAX_ROWS = 6  # PoB2 calculations per call: the main skill's parts plus at most two other skills
MAX_FILLER_PARTS = 2  # and at most this many second parts of those other skills (the explosion of a Fireball)
MAX_CHANGED = 2  # and at most this many of the same skills again in another state (out of a timed form, a monster's basic attack)

# Guesses, used only where neither the build nor the game data gives a number. low / value / high.
# Every number in this file that is not measured by PoB2 or written in the game data belongs here: using one makes the
# result "estimated".
ASSUMED: dict[str, tuple[float, float, float, str]] = {
    "delayed_hits_land": (0.4, 0.7, 1.0, "share of delayed ground hits the boss is still standing in"),
    "perfect_release": (0.6, 0.85, 1.0, "share of releases that hit the Perfect Timing window"),
    "second_part_lands": (0.5, 0.85, 1.0, "share of uses whose second hit also reaches the boss"),
    "extra_projectiles_land": (0.0, 0.3, 0.6, "share of the projectiles of one use that hit a lone boss together"),
    "embers_wait": (1.7, 1.0, 0.0, "hover times that pass between the last cast of a full set of Embers and the first cast of the next set: the game only says that every cast starts the hover time again, and players report that a full set launches at once"),
    "totem_hits_charge": (0.0, 0.0, 1.0, "share of a totem's own hits that give you the charges an 'on Hit' effect of yours promises"),
    "later_hits_land": (0.0, 0.0, 1.0, "share of the later hits of one use that still find the boss"),
    "unpriced_part": (0.0, 0.0, 1.0, "share of uses on which a part of the skill happens that the game data gives no rate for"),
    "charges_per_s": (0.0, 0.0, 1 / 3, "charges gained per second from sources this check cannot see"),
    "seen_charges_per_s": (0.0, 0.0, 1.0, "charges gained per second from sources this build has but the game data gives no rate for"),
    "infusions_per_s": (0.0, 0.0, 1 / 6, "Infusions gained per second from sources this check cannot see"),
    "leylines": (0.5, 1.0, 3.0, "Power Leylines you stand out completely in the time one needs to come back"),
    "marks_per_s": (0.05, 0.125, 0.2, "how often a critical hit activates a Mark that then has to be cast again"),
    "parries_per_s": (0.1, 0.25, 0.4, "how often a parried hit is available"),
    "shocks_to_consume_per_s": (0.25, 0.5, 1.0, "how often a second a Shock is there to be consumed"),
    "snaps_per_s": (0.05, 0.125, 0.5, "how often a second Snap finds a Shock or an Ignite to consume"),
    "ignites_per_s": (0.05, 0.125, 0.25, "new Ignites per second"),
    "corpses_per_s": (0.0, 0.0, 0.5, "corpses per second from monsters the boss summons"),
    "revive_s": (10.0, 8.0, 6.0, "seconds a sacrificed minion takes to come back"),
    "stuns_per_s": (0.0, 0.0, 1 / 15, "Heavy Stuns per second if the boss is much easier to stun than PoB2's Pinnacle boss"),
    "freezes_per_s": (0.0, 0.0, 1 / 12, "Freezes per second if the boss is much easier to freeze than PoB2's Pinnacle boss"),
    "minions_hitting": (0.7, 0.85, 1.0, "share of the time minions are alive and next to the boss"),
    "totem_uptime": (0.7, 0.85, 1.0, "share of its time a standing totem hits the boss"),
    "fire_casts_per_s": (0.5, 1.0, 1.5, "Fire Spells cast per second to keep Raging Spirits coming"),
    "monster_skill": (0.0, 0.0, 1.0, "share of the time the monster uses its special attack instead of its basic attack, which the game data gives no rate for"),
    "dodges_per_s": (0.1, 0.2, 0.4, "dodge rolls per second in a boss fight"),
    "perfect_timing": (0.6, 0.8, 1.0, "share of the releases that are perfectly timed and hit"),
    "fight_s": (120.0, 60.0, 30.0, "length of the boss fight in seconds, which decides how far a full flask goes"),
    "mana_per_s": (60.0, 120.0, 200.0, "mana spent per second on other skills while refuelling"),
    "overlap": (1.0, 2.0, 3.0, "number of the skill's ground effects lying under the boss at once"),
    "fissure_echoes_per_s": (1.0, 2.0, 4.0, "times per second one Molten Fissure can be set off by another Slam"),
    "impaled": (0.5, 0.8, 1.0, "share of the stored Impales that a later Attack really extracts"),
    "blades_up": (0.3, 0.6, 0.9, "share of the time extracted blades are circling next to the boss"),
    "blood_used": (0.5, 0.8, 1.0, "share of the stacked Corrupted Blood that the second skill uses up"),
    "drill_share": (0.33, 0.5, 0.67, "share of the time spent in the drill instead of the three stabs"),
    "stage_attack_times": (1.5, 1.0, 0.75, "attack times one held stage takes"),
    "boss_radius_m": (0.5, 1.2, 2.5, "size of the boss as a radius in metres, which decides how many of the impacts scattered over an area hit it"),
    "invocation_used": (0.7, 0.9, 1.0, "share of the stored Energy you turn into spells in time, because the Invocation is a button you press yourself"),
    "curse_delay_hidden": (0.0, 0.0, 1.0, "share of the Curse's delay that is hidden by casting the next Curse early"),
    "spin_hits": (1.0, 1.0, 3.0, "hits of one use on the same enemy; the game text says 'a series of spinning Strikes', PoB2 counts one and the data gives no number"),
}

SHOCK_SECONDS = 8.0  # PoB2 Data/Misc.lua BaseShockDuration
SHOCK_PERCENT = 20.0  # BaseShockMagnitude
STUN_AFTER = (500.0, 16.5)  # HeavyStunThresholdModifier %, HeavyStunModifierDuration s
FREEZE_AFTER = (500.0, 14.0)  # FreezeThresholdModifier %, FreezeModifierDuration s
FREEZE_USES = 3  # keyword Freeze: consumed "2 additional times from Unique enemies"
LONG_COOLDOWN = 1.5  # seconds from which another skill is used in between
UNIQUE_POWER = 20  # keyword Monster Power
PRIMED_UNIQUE = 0.7  # keyword Primed for Stun: "Unique at 70%"
IMPALE_SHARE = 0.3  # keyword Impale
FLASK_CHARGES = 60.0  # a full mana flask
PACK_CORPSES, PACK_LIFE = 2.0, 0.05  # only for reachable_clear, which is always a rough figure: kills per second, and a monster's life next to the boss's

# How each stat set (skill part) of a skill comes about. Only what a label or stat cannot tell; a part that is in neither
# list is measured, named to the player and counted in the high end of the range only.
# kind: with = the same use also deals it; own = damage over time kept up by the base use; clear = needs other enemies;
# stance:X = needs that stance first; needs = has to be earned and the data gives no rate; the rest name what is spent.
PARTS: dict[tuple[str, str], tuple[str, str]] = {
    ("Earthquake", "Aftershock"): ("delayed", "The Jagged Ground erupts in a powerful Aftershock after its Detonation Time"),
    ("Supercharged Slam", "Aftershock"): ("with", "followed by Aftershocks dealing damage in a larger area"),
    ("Boneshatter", "Shockwave"): ("primed", "Heavy Stunning enemies creates a Shockwave"),
    ("Snipe", "Explosion"): ("perfect_extra", "Releasing with Perfect Timing causes the arrow to explode on impact"),
    ("Snipe", "Icy Blast"): ("freeze", "Consuming Freeze enhances the explosion"),
    ("Perfect Strike", "Perfect Strike"): ("perfect", "Releasing with Perfect Timing will create a damaging wave"),
    ("Fragmentation Rounds", "Vs Frozen"): ("freeze", "Bolts that hit a Frozen enemy Consume the Freeze and cause an explosion"),
    ("Shockburst Shards", "Pulse"): ("needs", "releasing damaging pulses upon Hitting an enemy affected by a Lightning Ailment"),
    ("Plasma Blast", "Explosion"): ("terrain", "explode upon hitting terrain"),
    ("Frostbolt", "Explosion"): ("terrain", "explodes on colliding with terrain"),
    ("Firebolt", "Explosion"): ("with", "The Projectile explodes on impact"),
    ("Explosive Shot", "Explosion"): ("with", "flaming bolts that explode on impact"),
    ("Poisonburst Arrow", "Poison Burst"): ("with", "Fire a virulent arrow that creates a burst of Poison on hit"),
    ("Coiling Bolts", "Chaos"): ("with", "Simultaneously fires a Physical Projectile and a Chaos Projectile at the target"),
    # The game shows one damage line for an Ember, at its explosion, and leaves the projectile's out: it hits once.
    ("Ember Fusillade", "Projectile"): ("nothing", "the Ember launches at an enemy, dealing Fire damage in an area on impact"),
    ("Ember Fusillade", "Explosion"): ("base", "dealing Fire damage in an area on impact"),
    ("Ember Fusillade", "Beam"): ("clear", "create beams that Chain to enemies"),
    ("Oil Grenade", "Oil Ground"): ("needs", "Oil created this way can be Ignited by Detonator Skills or Ignited Ground"),
    ("Explosive Spear", "Explosion"): ("with", "The Spear will explode at the end of its Detonation Time or if Detonated"),
    ("Glacial Lance", "Explosion"): ("frenzy", "Consumes a Frenzy Charge if possible to cause the glacial fragments created by the first Projectile to explode outwards"),
    ("Lightning Spear", "Lightning Bolts"): ("clear", "firing secondary lightning bolt Projectiles at multiple other enemies"),
    ("Whirlwind Lance", "Whirlwind"): ("needs", "Entering the Whirlwind collapses it, dealing damage and causing Knockback"),
    ("Whirling Slash", "Whirlwind"): ("needs", "Leaving the area collapses the storm, dealing damage and causing Knockback"),
    ("Falling Thunder", "Projectile"): ("power", "Consumes your Power Charges to fire Lightning Projectiles forwards"),
    ("Lightning Arrow", "Beam"): ("clear", "fire Chaining Lightning beams at nearby enemies"),
    ("Galvanic Rounds", "Beam"): ("clear", "emit Chaining Lightning beams when they Hit enemies"),
    ("Ice Shot", "Shards"): ("clear", "sprays a cone of ice shards when it hits a target"),
    ("Tornado Shot", "Tornado"): ("own", "whips up a Tornado where it lands, dealing Physical damage over time"),
    ("Firestorm", "Ice Bolts"): ("infusion:Cold", "raining ice bolts when Cold-Infused"),
    ("Firestorm", "Lightning Bolts"): ("infusion:Lightning", "causing lightning bolts when Lightning-Infused"),
    ("Fireball", "Explosion"): ("with", "a large ball of Fire which explodes on impact"),
    ("Fireball", "Firebolts"): ("infusion:Fire", "Consumes a Fire Infusion if possible to launch a ring of smaller firebolts"),
    ("Ball Lightning", "Ignited Ground"): ("infusion:Fire", "Consumes a Fire Infusion if possible to slow down over time, create Ignited Ground as it travels"),
    ("Incinerate", "Ignited Ground"): ("infusion:Fire", "Consumes a Fire Infusion if possible to also create Ignited Ground"),
    ("Bonestorm", "Explosion"): ("with", "fire them at enemies and explode"),
    ("Essence Drain", "Damage over Time"): ("own", "applies a powerful Chaos damage over time debuff"),
    ("Soulrend", "Damage over Time"): ("own", "inflicted with a Debuff that deals Chaos damage over time"),
    ("Entangle", "Vines"): ("vines", "vines lash out from it and attach to nearby enemies"),
    ("Volcano", "Projectiles"): ("spray", "releasing a spray of molten Projectiles"),
    ("Furious Slam", "Enraged"): ("rage", "Can spend Rage to create larger shockwaves"),
    ("Ice Strike", "Third Strike"): ("third", "Using this Attack three times in quick succession causes a final strike"),
    ("Charged Slash", "Readied Spin"): ("spin", "If used from Ready Stance, instead perform a spinning slash"),
    ("Charged Slash", "Projectiles"): ("spin", "a spinning slash that creates Chaining Projectiles"),
    ("Perforate", "Drill"): ("drill", "The Final Strike in the sequence drills forward, causing rapid additional Hits"),
    ("Perforate", "Blood Waves"): ("stance:Blood", "release a Blood Nova if you are in Blood Stance"),
    ("Perforate", "Sand Disks"): ("stance:Sand", "or Sand Disks if you are in Sand Stance"),
    ("Cyclone", "Blood-Enhanced"): ("stance:Blood", "Using this Skill from Blood or Sand Stances causes blood waves or sand disks to fly out"),
    ("Cyclone", "Sand-Enhanced"): ("stance:Sand", "Using this Skill from Blood or Sand Stances causes blood waves or sand disks to fly out"),
    ("Worldcutter", "Blood-Enhanced"): ("stance:Blood", "Using this Skill from Blood or Sand Stances creates Blood Ground"),
    ("Worldcutter", "Sand-Enhanced"): ("stance:Sand", "a damaging wall of wind"),
    ("Bloodied Blade", "Explosion"): ("parried", "Hitting a Parried target Consumes the Debuff to cause an explosion of gore"),
    ("Gladiator's Prowess", "Explosion"): ("parried", "Hitting a Parried target Consumes the Debuff to cause an explosion of gore"),
    ("Gladiator's Prowess", "Sand Disks"): ("frenzy", "Consumes a Frenzy Charge if possible"),
    ("Sand Scour", "Sand Disks"): ("frenzy", "Consumes a Frenzy Charge if possible to additionally fire Sand Disks"),
    ("Fangs of Frost", "Explosion"): ("parried", "Hitting a Parried target Consumes the Debuff to cause an explosion of frost"),
    ("Engage", "Explosion"): ("parried", "Hitting an enemy that has been Parried Consumes the Debuff to cause an explosion"),
    ("Disengage", "Shockwave"): ("parried", "Consumes the Parried Debuff on Hitting enemies to release a shockwave"),
    ("Blade Vortex", "Blades"): ("impales", "Extract Impales from targets in a large radius around you, creating blades"),
    ("Blade Vortex", "Enhanced Blades"): ("impales", "Extract Impales from targets in a large radius around you, creating blades"),
    ("Ethereal Knives", "Stealth"): ("nothing", "The spectral knives do not Hit targets or deal damage"),
    ("Explosive Concoction", "Mini Flasks"): ("clear", "Additional smaller flasks are thrown at nearby Ignited Enemies"),
    ("Acidic Concoction", "Gas Cloud"): ("poisoned", "creating a cloud of flammable Poisonous gas if hitting a target that is Poisoned"),
    ("Cluster Trap", "Projectiles"): ("with", "fires a mass of small bomb Projectiles when Triggered"),
    ("Tempest Bell", "Impact"): ("with", "The Bell damages enemies on impact"),
    ("Tempest Bell", "Shockwave"): ("bell", "can be Hit by your skills, creating a damaging shockwave"),
}
# What a label says by itself, for every skill not listed above.
_LABELS: tuple[tuple[str, str], ...] = (
    (r"^(Fire|Cold|Lightning)-Infused$", "infusion"), (r"^Frenzy-Charged$", "frenzy"), (r"^(Vs Frozen|Icy Blast)$", "freeze"),
    (r"^Perfect ", "perfect"), (r"^Gas Cloud$", "own"), (r"^(Blood|Sand)-Enhanced$", "stance"),
)
# Glory builders this file can put a rate on: the end of the stat's name.
_GLORY_EVENTS = ("heavy_stun", "attack_hit", "elemental_hit", "chaos_hit", "freeze", "ignite")


class _Dealt(float):
    """Damage that knows which skill deals how much of it. Adding, subtracting and scaling keep the books, so the split of a
    loop comes out of the same arithmetic as its total. Dividing damage by damage gives a plain number."""

    __slots__ = ("by",)
    by: dict[str, float]

    def __new__(cls, by: dict[str, float]) -> _Dealt:
        self = super().__new__(cls, sum(by.values()))
        self.by = by
        return self

    def _join(self, other: Any, sign: int) -> _Dealt:
        by = dict(self.by)
        for name, dps in (other.by if isinstance(other, _Dealt) else {"": float(other)} if other else {}).items():
            by[name] = by.get(name, 0.0) + sign * dps
        return _Dealt(by)

    def __add__(self, other: Any) -> _Dealt:
        return self._join(other, 1)

    __radd__ = __add__

    def __sub__(self, other: Any) -> _Dealt:
        return self._join(other, -1)

    def __mul__(self, other: Any) -> Any:
        return float(self) * float(other) if isinstance(other, _Dealt) else _Dealt({name: dps * other for name, dps in self.by.items()})

    __rmul__ = __mul__

    def __truediv__(self, other: Any) -> Any:
        return float(self) / float(other) if isinstance(other, _Dealt) else _Dealt({name: dps / other for name, dps in self.by.items()})


_DAMAGE = ("combined_dps", "average_damage", "ignite_dps", "bleed_dps")  # the fields of a measured row that are damage


def _num(value: Any) -> float:
    if isinstance(value, _Dealt):
        return value if math.isfinite(value) else 0.0
    try:
        out = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def buildup_period(percent_per_s: float, after: tuple[float, float], burst: float = 0.0, pause: float = 0.0) -> float:
    """Seconds between two Heavy Stuns (or Freezes) once the first has raised the enemy's threshold.

    `after` = (percent higher threshold, seconds it lasts). While it lasts the bar fills at 1 / (1 + percent / 100) speed.
    `burst` percent is added once, right after the last one, by a use of `pause` seconds during which nothing else hits."""
    if percent_per_s <= 0:
        return math.inf
    more, window = after
    slow = percent_per_s / (1 + more / 100)
    need = 100 - burst / (1 + more / 100)
    if slow * max(0.0, window - pause) >= need:
        return pause + max(0.0, need) / slow
    return max(window, pause) + (need - slow * max(0.0, window - pause)) / percent_per_s


def _every(times: float) -> str:
    """How often something happens, in words: 'before every cast', 'before about one cast in 4'."""
    return "every cast" if times < 1.5 else f"about one cast in {round(times)}"


def shock_uptime(chance_percent: float, hits_per_s: float, seconds: float = SHOCK_SECONDS) -> float:
    """Share of the time an enemy is Shocked: at least one of the hits of the last `seconds` shocked it."""
    p = min(1.0, max(0.0, chance_percent / 100))
    return 1 - (1 - p) ** (max(0.0, hits_per_s) * seconds) if p < 1 else float(hits_per_s > 0)


def _set_stats(fact: dict, index: int | None = None) -> dict[str, float]:
    """Game stats of one stat set, or of all of them together (the first set wins)."""
    out: dict[str, float] = {}
    for part in fact.get("sets") or []:
        if index is None or part["index"] == index:
            for key, value in (part.get("stats") or {}).items() if isinstance(part.get("stats"), dict) else ():
                out.setdefault(key, value)
    return out


def _support_stats(fact: dict) -> dict[str, tuple[float, str]]:
    out: dict[str, tuple[float, str]] = {}
    for sup in fact.get("supports") or []:
        for key, value in (sup.get("stats") or {}).items() if isinstance(sup.get("stats"), dict) else ():
            out[key] = (value, sup.get("name") or "a support")
    return out


@lru_cache(maxsize=256)
def _next_chance(every: float, spread: float, again: float) -> float:
    """How many impacts fall, on average, until one can hit the enemy again: `every` seconds apart, give or take `spread`, and
    none counts within `again` seconds of the last hit."""
    if not spread:
        return float(max(1, math.ceil(again / every - 1e-9)))
    step = 0.001
    gaps = range(round((every - spread) / step) + 1, round((every + spread) / step), 2)  # the middle of each 2 ms
    need: list[float] = [0.0]  # impacts still to come when `t` steps of the block are left
    for t in range(1, max(1, round(again / step)) + 1):
        need.append(1 + sum(need[t - gap] for gap in gaps if 0 < gap < t) / len(gaps))
    return need[-1]


@lru_cache(maxsize=512)
def totems_standing(hits_per_s: float, chance: float, together: int, need: int, most: int, lose_all: bool, allowed: int, life: float) -> float:
    """Totems that stand on average when `need` whole charges buy one and each hit gives a charge by luck. `together` hits land at once
    (a set of Embers). The next totem is placed as soon as there are charges and room; where the maximum takes all charges away, the
    oldest one is replaced just before that. The odds of every state are worked out, so nothing is rolled."""
    top = int(most) - 1 if lose_all else int(most)
    if hits_per_s <= 0 or chance <= 0 or top < need or allowed < 1:
        return 0.0
    parts = 5 if allowed <= 2 else 3 if allowed <= 4 else 1  # a totem's time runs out in this many steps

    def gain(c: int, left: tuple[int, ...]) -> tuple[int, tuple[int, ...]]:
        c = c + 1 if c < top else 0 if lose_all else top
        if c >= need and (len(left) < allowed or lose_all and c >= top):
            return c - need, tuple(sorted((*(left if len(left) < allowed else left[1:]), parts)))
        return c, left

    luck = [math.comb(together, n) * chance**n * (1 - chance) ** (together - n) for n in range(together + 1)]
    arrive, step = hits_per_s / together, parts / life
    pace = arrive + allowed * step
    states: list[tuple[int, tuple[int, ...]]] = [(0, ())]
    index, moves = {states[0]: 0}, []
    for c, left in states:  # grows while it is walked
        to: dict[int, float] = {}

        def add(state: tuple[int, tuple[int, ...]], share: float, to: dict[int, float] = to) -> None:
            if state not in index:
                index[state] = len(states)
                states.append(state)
            to[index[state]] = to.get(index[state], 0.0) + share

        state = (c, left)
        for n, share in enumerate(luck):
            state = gain(*state) if n else state
            add(state, share * arrive / pace)
        for i in range(len(left)):
            after, held = tuple(sorted(x for x in (*left[:i], left[i] - 1, *left[i + 1:]) if x)), c
            if held >= need and len(after) < allowed:
                after, held = tuple(sorted((*after, parts))), held - need
            add((held, after), step / pace)
        add((c, left), 1 - (arrive + len(left) * step) / pace)
        moves.append(list(to.items()))
    odds = [1 / len(states)] * len(states)
    for _ in range(3000):
        now = [0.0] * len(states)
        for share, out in zip(odds, moves):
            for j, w in out:
                now[j] += share * w
        moved, odds = sum(abs(a - b) for a, b in zip(odds, now)), now
        if moved < 1e-7:
            break
    return sum(share * len(left) for share, (_, left) in zip(odds, states))


def _landing(row: dict, stats: dict[str, float], boss: float) -> tuple[float, str] | None:
    """Share of PoB2's hits per second that find a boss of `boss` metres radius, for skills whose impacts are scattered
    over an area. The game data names both radii, the time between two impacts and how soon one enemy can be hit again."""
    first, second = _num(stats.get("active_skill_base_area_of_effect_radius")), _num(stats.get("active_skill_base_secondary_area_of_effect_radius"))
    again = _num(stats.get("rain_hit_delay_ms")) or _num(stats.get("lightning_storm_hit_prevention_duration_ms"))
    shown = _num(row.get("hit_speed"))
    if not (first and second and again and shown):
        return None
    every = next((_num(stats[k]) for k in ("rain_of_arrows_delay_per_arrow", "fire_storm_fireball_delay_ms", "lightning_storm_hit_frequency_ms") if _num(stats.get(k))), 0.0)
    pace = falling = 1000 / every if every else shown
    if stats.get("rain_of_arrows_delay_per_arrow") and _num(row.get("projectiles")) and _num(row.get("cast_rate")):
        falling = min(falling, _num(row["projectiles"]) * _num(row["cast_rate"]))
    metres = (_num(row.get("radius_m")) or first / 10) / first  # PoB2 gives the first radius with this build's area of effect
    impact, area = min(first, second) * metres, max(first, second) * metres
    share = min(1.0, ((impact + boss) / area) ** 2)
    # "can hit each enemy only once every x seconds": the impacts right after a hit are lost, then each has its share again.
    waits = _next_chance(1 / pace, _num(stats.get("lightning_storm_hit_frequency_variance_ms")) / 1000, again / 1000)
    landed = min(shown, falling / (waits + 1 / share - 1))
    return landed / shown, (f"{falling:.1f} impacts/s over {area:.1f} m, each {impact:.1f} m wide, on a boss of {boss:.1f} m: (({impact:.1f} + {boss:.1f}) / {area:.1f})^2 = {share:.0%} find it, "
                            f"and one enemy is hit at most once every {again / 1000:g} s: {landed:.2f} of the {shown:.2f} hits/s PoB2 counts")


def rate_known(skill: dict, every: list[dict]) -> bool:
    """Whether the game data says how often a monster uses one of its skills. `skill` and `every` are entries with id, name,
    cooldown and cast_time.

    The basic attack follows the monster's attack time. A skill with a cooldown or a cast time of its own is limited by that. What
    is left (a cast time of exactly 1 s is the data's default) is known only for a monster that has no basic attack. Ids that start
    with GA, GS or GP are second halves: another action of the monster launches them, and the data does not say how often."""
    ident = str(skill.get("id") or "")

    def basic(one: dict) -> bool:
        return str(one.get("id") or "").startswith("MeleeAtAnimationSpeed") or "basic attack" in str(one.get("name") or "").lower()

    if basic(skill) or _num(skill.get("cooldown")):
        return True
    if re.match(r"G[AS][A-Z]|GP[AS][A-Z]", ident) or skill.get("triggered"):
        return False
    return _num(skill.get("cast_time")) not in (0.0, 1.0) or not any(basic(one) for one in every)


def _bound_monster(fact: dict) -> bool:
    return bool(re.match(r"(Spectre|Companion)\s*:", str(fact.get("name") or "")) and fact.get("minion_skills"))


def _unknown_monster_skill(fact: dict) -> bool:
    every = fact.get("minion_skills") or []
    used = next((m for m in every if m["index"] == int(_num(fact.get("minion_skill")) or 1)), None)
    return _bound_monster(fact) and used is not None and not rate_known(used, every)


def _timed_form(data: dict) -> dict | None:
    """A form that costs more Life every second until it ends by itself."""
    return next((f for f in data.get("facts") or [] if "demon_form_life_loss_per_minute_per_stack" in _set_stats(f)), None)


def main_fact(data: dict) -> dict | None:
    return next((f for f in data.get("facts") or [] if f.get("is_main")), None)


def _is_button(fact: dict) -> bool:
    """A damaging skill the player presses with nothing to earn first, so it can fill the time between other uses."""
    types = set(fact.get("types") or [])
    stats = _set_stats(fact)
    return bool(
        fact.get("name") and not fact.get("is_main") and not fact.get("triggered") and not fact.get("minion")
        and types & {"Attack", "Spell"} and "Damage" in types
        and not types & {"Persistent", "Triggered", "InbuiltTrigger", "Meta", "HasUsageCondition", "RequiresCharges", "Buff", "Minion", "Aura",
                         "Trapped", "ActiveBlock", "CrossbowAmmoSkill", "AppliesParried", "CreatesMinion", "SummonsTotem", "Offering", "UsedByClone"}
        and not fact.get("cooldown") and not str(fact["name"]).startswith("Load ")
        and not any(k.startswith("corpse_explosion_monster_life") for k in stats)
        and not str(fact.get("source") or "").startswith("Tree")
        and fact.get("base_name") != "Snap"  # "Consume the elemental energy from a Frozen, Shocked or Ignited enemy"
    )


def _own_button(fact: dict, data: dict) -> bool:
    """A skill the player presses: not triggered, not a minion's, not socketed in a Meta gem, totem or minion."""
    types = set(fact.get("types") or [])
    if fact.get("triggered") or fact.get("minion") or types & {"Triggered", "InbuiltTrigger"}:
        return False
    # A Mirage is granted by a support: the player still uses the supported skill.
    return not any(f["group"] == fact["group"] and f is not fact and set(f.get("types") or []) & {"Meta", "SummonsTotem"}
                   and "Mirage" not in str(f.get("base_name")) for f in data.get("facts") or [])


def filler_candidates(data: dict) -> list[dict]:
    """Up to two other skills worth measuring as filler: chosen skills before the weapon's default attack."""
    main = main_fact(data)
    same_group = [f for f in data.get("facts") or [] if main and f["group"] == main["group"] and not f.get("is_main")
                  and "Damage" in (f.get("types") or []) and not f.get("minion")]
    sockets = same_group if main and set(main.get("types") or []) & {"Meta", "SummonsTotem", "UsedByTotem"} else []
    # A second skill of the main skill's own gem (the dash of Shadow Assault's Shades) is not another button.
    buttons = [f for f in data.get("facts") or [] if _is_button(f) and _own_button(f, data) and f["group"] != (main or {}).get("group")]
    buttons.sort(key=lambda f: (len(f.get("supports") or []) == 0, f["group"]))
    # A default attack has no supports: keep one place for it, it is what every weapon can do.
    if len(buttons) > 2:
        plain = [f for f in buttons if not f.get("supports")]
        buttons = [buttons[0], plain[0] if plain and plain[0] is not buttons[0] else buttons[1]]
    return (sockets[:1] + buttons)[:2]


def _kind(label: str, fact: dict) -> str:
    return PARTS.get((str(fact.get("base_name") or fact.get("name")), label), ("base", ""))[0]


def _filler_set(fact: dict) -> int:
    """The part every use of another skill deals, whichever is selected in PoB2."""
    kinds = {p["index"]: _kind(str(p.get("label") or ""), fact) for p in fact.get("sets") or []}
    chosen = int(fact.get("stat_set") or 1)
    if kinds.get(chosen, "base") not in ("nothing", "with", "own"):
        return chosen
    return next((i for i, kind in sorted(kinds.items()) if kind != "nothing"), chosen)


def _filler_parts(fact: dict) -> list[int]:
    """What comes with every use on top of that: a skill deals the same damage whether it is the main one or not."""
    base = _filler_set(fact)
    return [p["index"] for p in fact.get("sets") or [] if p["index"] != base and _kind(str(p.get("label") or ""), fact) in ("with", "own")]


class _Case:
    """One scenario (low, value or high) of one build. Collects the sum and the sentences that explain it."""

    def __init__(self, data: dict, stats: dict, scenario: str, moved: dict[str, str] | None = None) -> None:
        self.data, self.k, self.main = data, scenario, main_fact(data) or {}
        self.moved = moved or {}  # single guesses taken from another scenario, to see which one decides the range
        self.off = stats.get("offense") or {}
        self.held = stats  # the build's own stats: Spirit and what each skill reserves
        self.sheet = _num(self.off.get("combined_dps"))
        self.name = self.main.get("base_name") or self.main.get("name") or self.off.get("main_skill_name") or "the main skill"
        self.stats = _set_stats(self.main)
        self.sup = _support_stats(self.main)
        self.types = set(self.main.get("types") or [])
        self.enemy = data.get("enemy") or {}
        self.charges = data.get("charges") or {}
        self.owner = str(self.main.get("name") or self.name)  # whose damage is "the main skill's" in the split
        self.sheet = _Dealt({self.owner: self.sheet})
        key = (self.main.get("group"), self.main.get("skill"))

        def signed(row: dict) -> dict:
            name = str(row.get("name") or "another skill")
            name = self.owner if (row["group"], row["skill"]) == key else f"{name} (other)" if name == self.owner else name
            return {**row, "name": name, **{k: _Dealt({name: _num(row[k])}) for k in _DAMAGE if row.get(k)}}

        rows = [signed(r) for r in data.get("rows") or [] if r.get("matches", True)]
        self.changed = [r for r in rows if r.get("changed")]  # the same skills measured in another state
        rows = [r for r in rows if not r.get("changed")]
        self.rows = {int(r["stat_set"]): r for r in rows if (r["group"], r["skill"]) == key and not r.get("stages")}
        self.staged = {(int(r["stat_set"]), int(r["stages"])): r for r in rows if (r["group"], r["skill"]) == key and r.get("stages")}
        self.others = [r for r in rows + [signed(r) for r in data.get("others") or []] if (r["group"], r["skill"]) != key]
        self.buttons = [f for f in data.get("facts") or [] if _own_button(f, data)]
        self.limits: list[dict] = []
        self.boosts: list[dict] = []
        self.assumptions: list[str] = []
        self.guessed: set[str] = set()
        self.loop = ""
        self.dps = 0.0
        self.fixed = 0.0  # damage paid for with charges or Infusions: the time spent earning them does not lower it again
        self.rate = 0.0  # uses of the main skill per second in the loop
        self.parried = False  # the parried hits are already spent on charges
        self.pressed: dict[tuple, tuple[float, str, float]] = {}  # setup button -> (share of the time it takes, name, presses per second), each button once
        self.by_hits: dict[str, tuple[float, float]] = {}  # charge -> (charges per second from the player's hits, chance of one per hit)
        self.totem_feeds = True  # the totem's own hits may count as a source, which they cannot before the first one stands
        self.feeder: dict | None = None  # the skill used all the time to feed a trigger gem
        self.no_answer = ""  # the game data cannot settle how often the main skill is ready
        self.needs = ""  # what a lone boss does not give and without which the main skill deals nothing
        by_id = {(f["group"], f["skill"]): f for f in data.get("facts") or []}
        self.form = 1.0  # what is left of the damage of Spells once a timed form is not always on
        self._out_of_form(by_id)
        self._salvo(by_id)
        self._scatter(by_id)
        self._bomb_as_filler(by_id)
        self._second_parts(by_id)
        plain = [r for r in self.others if (f := by_id.get((r["group"], r["skill"]))) and _is_button(f) and _own_button(f, data) and r["group"] != self.main.get("group") and _num(r.get("speed")) > 0]
        self.rivals = plain
        self.fill = max(plain, key=lambda r: _num(r.get("combined_dps")), default=None)
        if self.fill and "scatter" in self.fill:
            self.guess("boss_radius_m")
        if self.fill and "lands" in self.fill:
            self.guess("second_part_lands")
        if self.fill and "salvo" in self.fill:
            self.guess("embers_wait")
            self.note("limit", f"{self.fill['name']} waits for its Embers", *self.fill["salvo"])
        self.fill_types = set((by_id.get((self.fill["group"], self.fill["skill"])) or {}).get("types") or []) if self.fill else set()

    def _out_of_form(self, by_id: dict[tuple, dict]) -> None:
        """PoB2 keeps Demon Form on for ever at 10 Demonflame. It burns more Life every second, ends at 1 Life, and its cooldown
        only starts then."""
        fact, human = _timed_form(self.data), [r for r in self.changed if "inDemonForm" in (r.get("changed") or {})]
        if not fact or not human:
            return
        stats, first = _set_stats(fact), human[0]
        loss, more = _num(stats.get("demon_form_life_loss_per_minute_per_stack")) / 60, _num(stats.get("demon_form_spell_damage_+%_final_per_stack")) / 100
        life, regen = _num(first.get("life")), max(0.0, _num(first.get("life_regen")))
        spent = _num(first.get("life_spent"))  # by casting: it comes out of the same Life
        left, held, stacks = life - 1, 0.0, []
        while left > 0 and held < 120:
            stack = min(10.0, held + 1)
            drain = max(0.0, loss * stack - regen + spent)
            step = min(1.0, left / drain) if drain else 1.0
            left, held = left - drain * step, held + step
            stacks.append((stack, step))
        if held >= 120 or not held:
            return
        ramp = sum((1 + more * n) * t for n, t in stacks) / held / (1 + 10 * more)
        wait = _num(fact.get("cooldown")) or 15.0
        up = held / (held + wait + _num(fact.get("cast_time")))
        full = {(r["group"], r["skill"], int(r["stat_set"])): _num(r.get("combined_dps")) for r in [*self.rows.values(), *self.others] if not r.get("stages")}
        kept = {(r["group"], r["skill"]): _num(r.get("combined_dps")) / full[k] for r in human if full.get(k := (r["group"], r["skill"], int(r["stat_set"])))}
        if not kept or min(kept.values()) > 0.999:
            return  # the build is not set to be in the form
        usual = next(iter(kept.values()))

        def share(row: dict) -> float:
            if "Spell" not in ((by_id.get((row["group"], row["skill"])) or {}).get("types") or []):
                return 1.0
            return up * ramp + (1 - up) * kept.get((row["group"], row["skill"]), usual)

        def scaled(row: dict) -> dict:
            return {**row, **{k: _num(row.get(k)) * share(row) for k in ("combined_dps", "average_damage", "ignite_dps", "bleed_dps")}}

        self.form = up * ramp + (1 - up) * usual
        self.note("limit", f"{fact['name']} runs out", self.form, f"{fact['name']}: {loss:.1f} Life lost per second for each Demonflame, one more every second up to 10" + (f", and {spent:.0f} for casting" if spent else "") + f"; the {wait:.0f} s cooldown starts when it ends",
                  f"{life:,.0f} Life last {held:.1f} s, so it is up {up:.0%} of the time at {ramp:.0%} of the damage PoB2 shows, and the rest is human form at {usual:.0%}: x {self.form:.2f}")
        self.assumptions.append(f"Your Life is full again each time {fact['name']} is ready.")
        self.rows, self.others = {i: scaled(r) for i, r in self.rows.items()}, [scaled(r) for r in self.others]
        self.staged = {k: scaled(r) for k, r in self.staged.items()}

    def _salvo(self, by_id: dict[tuple, dict]) -> None:
        """Embers hover until no new one has been cast for a while, then fly one after another. PoB2 lets each hit as fast as they
        are cast, and leaves out that every Ember of a set deals more than the one before."""
        def scaled(row: dict, main: bool) -> dict:
            fact = by_id.get((row["group"], row["skill"])) or {}
            stats, pace = _set_stats(fact), self.speed(row)
            most = _num(stats.get("blazing_cluster_maximum_number_of_projectiles_allowed"))
            if not most or not pace or fact.get("triggered") or row.get("trigger_rate"):
                return row
            most += max(0.0, _num(row.get("projectiles")) - 1)  # "Modifiers to number of Projectiles instead apply to number of Embers"
            hover = _num(row.get("duration")) or self.seconds(fact)
            wait = ASSUMED["embers_wait"][self._place("embers_wait")] * hover
            rate = most / (most / pace + wait)
            more = 1 + _num(stats.get("ember_fusillade_damage_+%_final_per_ember_fired")) / 100 * (most - 1) / 2
            told = (rate / pace * more, f"{row['name']}: the Embers launch {hover:.2f} s after the last cast, and each deals more than the one fired before it",
                    f"{most:g} Embers cast in {most / pace:.1f} s + {wait:.1f} s of waiting = {rate:.2f} hits/s of the {pace:.2f} PoB2 counts, x {more:.2f} for the sequence")
            if main and int(row["stat_set"]) == self.base_index():
                self.guess("embers_wait")
                self.note("limit", "Embers launch together", *told)
            burning = sum(dps for dps, _ in self._burns(row))
            burning = burning if burning <= _num(row.get("combined_dps")) else 0.0
            return {**row, "salvo": told, "combined_dps": (_num(row.get("combined_dps")) - burning) * told[0] + burning, "average_damage": _num(row.get("average_damage")) * more, "hit_speed": rate,
                    "together": int(most) if wait else 1}

        self.rows = {i: scaled(r, True) for i, r in self.rows.items()}
        self.others = [scaled(r, False) for r in self.others]

    def _second_parts(self, by_id: dict[tuple, dict]) -> None:
        """Another skill brings the second part of its use along, as the main skill does."""
        out: list[dict] = []
        for row in self.others:
            fact = by_id.get((row["group"], row["skill"])) or {}
            parts = _filler_parts(fact) if row["group"] != self.main.get("group") else []
            if row.get("stat_set") in parts:
                continue  # added to the first part below
            for part in (r for r in self.others if (r["group"], r["skill"]) == (row["group"], row["skill"]) and r.get("stat_set") in parts):
                own = _kind(next(str(p.get("label") or "") for p in fact["sets"] if p["index"] == part["stat_set"]), fact) == "own"
                land = 1.0 if own else ASSUMED["second_part_lands"][self._place("second_part_lands")]
                add = _num(part.get("combined_dps")) if own else self.extra(part, self.speed(part), row) * land
                row = {**row, "combined_dps": _num(row.get("combined_dps")) + add, **({} if own else {"lands": land, "average_damage": _num(row.get("average_damage")) + _num(part.get("average_damage")) * land})}
            out.append(row)
        self.others = out

    def _bomb_as_filler(self, by_id: dict[tuple, dict]) -> None:
        """A bomb that goes off once per enemy after enough damage is no back-to-back filler."""
        def limited(row: dict) -> dict:
            fact = by_id.get((row["group"], row["skill"])) or {}
            allowed = _num(_set_stats(fact).get("living_bomb_base_number_of_bombs_allowed"))
            if not allowed or not self.speed(row):
                return row
            share = min(1.0, allowed / self._bomb_period(fact)[0] / self.speed(row))
            return {**row, **{k: _num(row.get(k)) * share for k in ("combined_dps", "speed", "hit_speed")}}

        self.others = [limited(r) for r in self.others]

    def _scatter(self, by_id: dict[tuple, dict]) -> None:
        """Storms and rains drop their impacts at random over an area. PoB2 lets every one of them hit the boss."""
        def scaled(row: dict, stats: dict[str, float], main: bool) -> dict:
            got = _landing(row, stats, ASSUMED["boss_radius_m"][self._place("boss_radius_m")])
            if not got:
                return row
            share, text = got
            if main:
                self.guess("boss_radius_m")
                if int(row["stat_set"]) == self.base_index():
                    self.note("limit", "impacts that hit the boss", share, f"{self.name}: the impacts fall scattered over an area; PoB2 lets all of them hit", text)
            burning = sum(dps for dps, _ in self._burns(row))
            hits = max(0.0, _num(row.get("combined_dps")) - burning)
            return {**row, "scatter": share, "combined_dps": hits * share + burning, "hit_speed": _num(row.get("hit_speed")) * share}

        self.rows = {i: scaled(r, {**self.stats, **self._part_stats(i)}, True) for i, r in self.rows.items()}
        self.others = [scaled(r, _set_stats(by_id.get((r["group"], r["skill"])) or {}), False) for r in self.others]

    # -- small helpers -------------------------------------------------------------------------------------------
    def _place(self, name: str) -> int:
        return {"low": 0, "value": 1, "high": 2, "clear": 2}[self.moved.get(name, self.k)]

    def guess(self, name: str) -> float:
        low, value, high, why = ASSUMED[name]
        self.guessed.add(name)
        text = f"Assumed {why}: {value:.3g} (range {min(low, high):.3g} to {max(low, high):.3g})."
        if text not in self.assumptions:
            self.assumptions.append(text)
        return (low, value, high)[self._place(name)]

    def note(self, kind: str, factor: str, value: Any, source: str, math_text: str) -> None:
        entry = {"factor": factor, "value": round(value, 3) if isinstance(value, float) else value, "source": source, "arithmetic": math_text}
        (self.limits if kind == "limit" else self.boosts).append(entry)

    def speed(self, row: dict) -> float:
        return _num(row.get("hit_speed")) or _num(row.get("speed")) or _num(row.get("cast_rate"))

    @staticmethod
    def _burns(row: dict) -> list[tuple[float, float]]:
        """(DPS, seconds) of the Ignite and the Bleeding of a row. Only the strongest of each counts, so they do not add up per use."""
        return [(_num(row.get(f"{kind}_dps")), _num(row.get(f"{kind}_duration")) or 5.0) for kind in ("ignite", "bleed")]

    def at(self, row: dict | None, rate: float) -> float:
        """DPS of a part used `rate` times a second instead of at the rate PoB2 used."""
        if not row or rate <= 0:
            return 0.0
        full, speed, burns = _num(row.get("combined_dps")), self.speed(row), self._burns(row)
        if not speed:
            return _num(row.get("average_damage")) * rate
        burning = sum(dps for dps, _ in burns)
        burning = burning if burning <= full else 0.0
        share = rate / speed
        return (full - burning) * share + (sum(dps * min(1.0, rate * life) if share < 1 else dps for dps, life in burns) if burning else 0.0)

    def extra(self, row: dict, rate: float, base: dict | None = None) -> float:
        """Like `at`, for a part that lands on top of the base part: an Ignite or Bleeding both cause counts once."""
        base = base or self.base_row()
        shared = sum(min(new * min(1.0, rate * life), old) for (new, life), (old, _) in zip(self._burns(row), self._burns(base))) if base and base is not row else 0.0
        return max(0.0, self.at(row, rate) - shared)

    def per_use(self, row: dict) -> float:
        """Damage of the hits of one use. Ignite and Bleeding are left out: they are kept up, not dealt once per use (see `at`)."""
        full, speed, burning = _num(row.get("combined_dps")), self.speed(row), sum(dps for dps, _ in self._burns(row))
        return (full - burning if burning <= full else full) / speed if speed else _num(row.get("average_damage"))

    def times(self, row: dict, rate: float, unit: str) -> str:
        """'8,157 x 0.25 uses/s', and a word on the ailments that `at` adds to it."""
        burning = [word for word, (dps, _) in zip(("Ignite", "Bleeding"), self._burns(row)) if dps > 0.01 * _num(row.get("combined_dps"))]
        return f"{self.per_use(row):,.0f} x {rate:.3g} {unit}" + (f", plus the {' and '.join(burning)} it keeps up" if burning else "")

    def meanwhile(self) -> str:
        """What to do while the main skill is not ready."""
        return f"use {self.fill['name']}" if self.fill else "wait (no other skill of this build fits here)"

    @property
    def fill_dps(self) -> float:
        return _num((self.fill or {}).get("combined_dps"))

    @property
    def fill_name(self) -> str:
        return str((self.fill or {}).get("name") or "another skill (this build has none that PoB2 can measure)")

    @property
    def own(self) -> float:
        """The main skill's part of the damage worked out so far."""
        return self.split.get(self.owner, 0.0)

    @property
    def split(self) -> dict[str, float]:
        return self.dps.by if isinstance(self.dps, _Dealt) else {self.owner: float(self.dps)}

    def fact_with(self, stat: str) -> tuple[dict, float] | None:
        for fact in self.buttons:
            for key, value in _set_stats(fact).items():
                if re.fullmatch(stat, key):
                    return fact, value
            for key, (value, name) in _support_stats(fact).items():
                if re.fullmatch(stat, key):
                    return {**fact, "name": name}, value
        return None

    def skill(self, *names: str) -> dict | None:
        return next((f for f in self.buttons if f.get("base_name") in names or f.get("name") in names), None)

    def seconds(self, fact: dict, stat: str = "base_skill_effect_duration") -> float:
        return _num(_set_stats(fact).get(stat)) / 1000 * (_num(fact.get("duration_mod")) or 1)

    def row_of(self, fact: dict) -> dict | None:
        return next((r for r in self.others if (r["group"], r["skill"]) == (fact["group"], fact["skill"])), None)

    def use_time(self, fact: dict) -> float:
        """Seconds one press takes: PoB2's rate where it was measured, else an Attack at the pace of the build's other Attack."""
        row = self.row_of(fact)
        if row and _num(row.get("cast_rate")):
            return 1 / _num(row["cast_rate"])
        if "Attack" in (fact.get("types") or []) and self.fill and "Attack" in self.fill_types:
            return 1 / self.speed(self.fill)
        return _num(fact.get("cast_time"))

    def press(self, fact: dict, per_s: float) -> None:
        """Pressing another skill `per_s` times a second takes its use time away from the main skill. Each button counts once."""
        if not fact.get("is_main") and per_s > 0:
            key = (fact["group"], fact["skill"])
            self.pressed[key] = max(self.pressed.get(key, (0.0, "", 0.0)), (per_s * self.use_time(fact), str(fact.get("name")), per_s))

    @property
    def busy(self) -> float:
        return min(0.9, sum(share for share, _, _ in self.pressed.values()))

    def press_setup(self) -> None:
        """Curses, marks and offerings, each as often as it runs out."""
        for fact in self.buttons:
            types = set(fact.get("types") or [])
            if fact.get("is_main") or types & {"Persistent", "Aura"} or self.stats.get("hexblast_maximum_number_of_explosions") and "AppliesCurse" in types:
                continue
            if types & {"AppliesCurse", "Offering", "Mark"} and (life := self.seconds(fact)):
                self.press(fact, 1 / life)

    def note_busy(self) -> None:
        self.note("limit", "time spent on other buttons", self.busy, "curses, marks, offerings and charge or infusion skills of this build",
                  " + ".join(f"{name} {share:.0%}" for share, name, _ in self.pressed.values()) + f": x {1 - self.busy:.2f}")

    def none(self, why: str) -> bool:
        """The build may well work, but nothing in the game data says how often: give no number rather than a wrong one."""
        self.no_answer, self.dps = why, 0.0
        self.assumptions.append(why)
        return True

    def fired(self, row: dict, used: float) -> float:
        """DPS of a triggered skill. PoB2's figure is already at the trigger rate; `used` is the share of the triggers that happen.
        An Ignite or Bleeding is only there for its time after each trigger, which PoB2 leaves out."""
        full = _num(row.get("combined_dps"))
        if row.get("trigger_estimated"):
            return full * used
        burns = self._burns(row)
        burning = sum(dps for dps, _ in burns)
        burning, rate = burning if burning <= full else 0.0, _num(row.get("trigger_rate")) * used
        lasts = _num(row.get("duration")) if _num(row.get("hit_speed")) > 1.5 * _num(row.get("trigger_rate")) else 0.0  # a storm keeps hitting
        return (full - burning) * used + (sum(dps * min(1.0, rate * (life + lasts)) for dps, life in burns) if burning else 0.0)

    def hits_together(self, index: int, count: float) -> float:
        """Projectiles of one use that hit one enemy. More than one only when the game data says they can."""
        if not _num(self._part_stats(index).get("projectiles_can_shotgun")):
            return 1.0
        return max(1.0, count * self.guess("extra_projectiles_land"))

    # -- what the build earns ------------------------------------------------------------------------------------
    def _hitting(self, stat: str) -> float:
        """Build-up per second from the main skill's base part, or the filler where the main skill waits for it."""
        rows = [r for r in [self.base_row(), self.fill] if r]
        return max((_num(r.get(stat)) * self.speed(r) for r in rows), default=0.0)

    def stuns(self) -> float:
        pace = self._hitting("stun_buildup")
        per_s = 1 / buildup_period(pace, STUN_AFTER) if pace > 0 else 0.0
        self.assumptions.append(f"Heavy Stun build-up from PoB2 for this enemy: {pace:.2f}% per second, so one every {1 / per_s:,.0f} s."
                                if per_s else "PoB2 finds no Heavy Stun build-up on this enemy.")
        return max(per_s, self.guess("stuns_per_s"))

    def freezes(self) -> float:
        pace = self._hitting("freeze_buildup")
        per_s = 1 / buildup_period(pace, FREEZE_AFTER) if pace > 0 else 0.0
        self.assumptions.append(f"Freeze build-up from PoB2 for this enemy: {pace:.2f}% per second, so one every {1 / per_s:,.0f} s."
                                if per_s else "This build adds no Freeze build-up of its own.")
        return max(per_s, self.guess("freezes_per_s"))

    def rage_income(self) -> float:
        """Rage per second from supports of the skill that is used most, on Melee Hits. A main skill that waits for charges is not
        used most: PoB2 shows its speed while it strikes, and in between only the other skill hits."""
        waits = any(k.startswith("active_skill_requires_X_") for k in self.stats)
        row, sup = (self.fill, _support_stats(_fact_of(self, self.fill)) if self.fill else {}) if waits else (self.base_row(), self.sup)
        gain = max((v for k, (v, _) in sup.items() if k == "gain_x_rage_on_melee_hit"), default=0.0)
        return gain * self.speed(row) if row else 0.0

    def fed_back(self, share: float) -> float:
        """The part of its price that one full use of a charge eater earns again: its strikes gain Rage, and `share`% of that a charge."""
        per = _num(self.stats.get("eviscerate_number_of_flickers_per_frenzy_charges_consumed"))
        return min(0.9, per * max((v for k, (v, _) in self.sup.items() if k == "gain_x_rage_on_melee_hit"), default=0.0) * share / 100)

    def charge_income(self, kind: str, need: float = math.inf, swapped: bool = False) -> tuple[float, str]:
        """Charges of one kind per second on a lone boss that does not die, and where they come from. Never more than `need`."""
        found: list[tuple[float, str, dict | None, float]] = []  # charges/s, words, button, presses/s
        self.by_hits.pop(kind, None)
        again = 0.0  # share of the charges that the use they pay for earns back
        seen: list[str] = []
        lines = [str(line).strip() for line in self.data.get("lines") or []]
        for fact in self.buttons:
            stats, name = {**{k: v[0] for k, v in _support_stats(fact).items()}, **_set_stats(fact)}, fact.get("base_name") or fact.get("name")
            before = len(found)
            if kind == "frenzy":
                if wait := _num(stats.get("skill_combat_frenzy_x_ms_cooldown")) / 1000:
                    found.append((min(1 / wait, self.freezes()), f"Combat Frenzy (on Freeze, Electrocute or Pin, at most one per {wait:g} s)", None, 0))
                if (n := _num(stats.get("consume_parry_debuff_on_hit_to_gain_X_frenzy_charges"))) and self.skill("Parry"):
                    per_s = self.guess("parries_per_s")
                    found.append((n * per_s, f"Parry, then {name}", fact, per_s))
                    self.parried = True
                if name == "Sniper's Mark":
                    crits = max((self.speed(r) * _num(r.get("crit_chance")) / 100 for r in (self.base_row(), self.fill) if r), default=0.0)
                    if crits:  # the Mark waits for a critical hit, runs out without one, and has a cooldown
                        lasts, cast = self.seconds(fact) or 8.0, _num(fact.get("cast_time")) or 0.5
                        lands = 1 - math.exp(-crits * lasts)
                        used = 1 / max(_num(fact.get("cooldown")), cast + lands / crits)
                        found.append((lands * used, f"Sniper's Mark: {lands:.0%} of the Marks meet a critical hit in {lasts:.0f} s at {crits:.2f} critical hits per second", fact, used))
                    else:
                        per_s = self.guess("marks_per_s")
                        found.append((per_s, "Sniper's Mark activated by a critical hit", fact, per_s))
                if share := _num(stats.get("blood_rage_surpassing_chance_%_to_gain_frenzy_charge_per_rage_consumed")):
                    again, before = self.fed_back(share), -1  # its rate is known, also when it is 0 for want of Rage
                    if rage := self.rage_income():
                        full = _num(self.charges.get("rage_max")) or 30
                        found.append((rage * share / 100, f"{name}: {share:g}% per Rage, {rage:.1f} Rage per second", fact, rage / full))
            if kind == "power":
                if name == "Siphoning Strike" and (row := self.base_row()) and _num(row.get("shock_chance")):
                    up = shock_uptime(_num(row.get("shock_chance")), self.speed(row))
                    per_s = up * self.guess("shocks_to_consume_per_s")
                    found.append((per_s, "Siphoning Strike on a Shocked enemy", fact, per_s))
                if wait := _num(stats.get("supported_offerings_grant_you_a_powercharge_every_x_ms")):
                    lasts = self.seconds(fact)  # an Offering that ends takes the charge it was working on along
                    whole = math.floor(lasts * 1000 / wait + 1e-6)
                    per_s = whole / (lasts + self.use_time(fact)) if lasts else 1000 / wait
                    found.append((per_s, f"Guatelitzi's Ablation: {whole} whole charge{'s' if whole != 1 else ''} from each {lasts:.3g} s Offering" if lasts else "Guatelitzi's Ablation", None, 0))
                if life := _num(stats.get("skill_leylines_lifetime_ms")):
                    cycle = (life + _num(stats.get("skill_leylines_respawn_time_ms"))) / 1000
                    found.append((self.guess("leylines") / cycle, f"{name} (stand on one for {life / 1000:g} s, it is back after {cycle - life / 1000:g} s)", None, 0))
            if (share := _num(stats.get(f"chance_to_gain_{kind}_charge_on_perfect_timing_hit_%"))) and (takes := self.use_time(fact) if not fact.get("is_main") else 1 / (self.speed(self.base_row() or {}) or 1)):
                per_s, filling = self.guess("perfect_timing") / takes, bool(self.fill) and (self.fill["group"], self.fill["skill"]) == (fact["group"], fact["skill"])
                # Used all the time between two casts anyway, it costs no time of its own.
                found.append((share / 100 * per_s, f"{name} released with Perfect Timing, {takes:.1f} s each", None if filling else fact, 0 if filling else per_s))
            if kind == "endurance":
                if n := _num(stats.get("skill_grant_X_endurance_charges_against_unique_monsters")):
                    found.append((n * self.stuns(), f"{name} on a Heavy Stun", None, 0))
                if share := _num(stats.get("surpassing_chance_x%_to_gain_endurance_charge_per_monster_power_on_heavy_stun")):
                    found.append((UNIQUE_POWER * share / 100 * self.stuns(), f"Enduring Impact on {name} ({share:g}% per Power on a Heavy Stun, a Unique enemy has {UNIQUE_POWER})", None, 0))
            if len(found) == before and not fact.get("is_main") and (
                    re.search(rf"\b{kind} Charge", str(fact.get("charge_text") or ""), re.I) or any(
                        f"{kind}_charge" in k and "gain" in k and "chance_to_gain_1_more" not in k and not k.startswith("cannot") for k in stats)):
                seen.append(str(name))
        for line in lines:
            if m := re.search(rf"(?:(\d+)% chance to )?gain an? {kind} Charge (?:on|when you) (.+)", line, re.I):
                chance, event, row = _num(m.group(1) or 100) / 100, m.group(2).lower(), self.base_row() or self.fill
                if self.types & {"UsedByTotem", "SummonsTotem"}:  # the totem hits there, not the player
                    feeds = self.guess("totem_hits_charge") and self.totem_feeds
                    row = max((r for r in (self.base_row(), self.fill) if r), key=self.speed, default=None) if feeds else self.fill
                per_s = 0.0
                # Only events without a condition count: "when you Hit a Frozen enemy" is not every hit.
                if re.fullmatch(r"heavy stun(?:ning)?(?: (?:an enemy|enemies|(?:a |an )?(?:rare or )?unique enem(?:y|ies)))?", event):
                    per_s = self.stuns()
                elif re.fullmatch(r"(?:a )?(?:critical hit|critically hit|hit)(?: (?:an enemy|enemies|(?:against )?(?:a |an )?(?:rare or )?unique enem(?:y|ies)))?", event) and row:
                    per_s = self.speed(row) * (_num(row.get("crit_chance")) / 100 if "crit" in event else 1)
                elif "infusion" in event:
                    per_s = sum(self.infusion_income(e, self.speed(row) if row else 1.0)[0] for e in self.eats_infusions())
                if per_s:
                    found.append((per_s * chance, line, None, 0))
                    if "hit" in event and row:
                        had = self.by_hits.get(kind, (0.0, 0.0))
                        self.by_hits[kind] = had[0] + per_s * chance, max(had[1], per_s * chance / self.speed(row))
                elif "hit" not in event or row:  # with no hits of the player it is known to give nothing
                    seen.append(line)
            elif m := re.search(rf"gain (\d+) {kind} Charges? every (?:(\d+(?:\.\d+)?) )?seconds?(.*)", line, re.I):
                if m.group(3).strip():
                    seen.append(line)
                else:
                    found.append((_num(m.group(1)) / (_num(m.group(2)) or 1), line, None, 0))
        for line in lines:
            m = re.fullmatch(r"Gain (Power|Frenzy|Endurance) Charges instead of (Power|Frenzy|Endurance) Charges", line, re.I)
            if m and m.group(1).lower() == kind and not swapped:
                per_s, source = self.charge_income(m.group(2).lower(), need, swapped=True)
                found.append((per_s, f"{source} ({line})", None, 0))
            elif m and m.group(2).lower() == kind and not swapped:
                return 0.0, line
        extra = sum(int(m.group(1)) for line in lines
                    if (m := re.search(rf"(\d+)% chance when you gain an? {kind} Charge to gain an additional", line, re.I))) / 100
        saved = min(0.9, sum(v for k, (v, _) in self.sup.items() if k == "charge_skip_consume_chance_%") / 100)
        seen = list(dict.fromkeys(seen))
        unsure = f"seen but not counted, the game data gives no rate on a lone boss: {', '.join(seen)}" if seen else ""
        found = [f for f in found if f[0] > 0]
        total = sum(f[0] for f in found)
        if seen:
            total += self.guess("seen_charges_per_s")
        elif not found:
            total += self.guess("charges_per_s")
        total *= (1 + extra) / (1 - saved) / (1 - again)
        if kind in self.by_hits:
            self.by_hits[kind] = self.by_hits[kind][0] * (1 + extra) / (1 - saved) / (1 - again), self.by_hits[kind][1]
        text = " + ".join(f[1] for f in found) or ("" if seen else f"could not find a source of {kind.title()} Charges in this build that works on a lone boss")
        text += f"; +{extra:.0%} additional charges" if extra and found else ""
        text += f"; Blood Rage turns the Rage of the strikes back into {again:.0%} of the charges" if again and found else ""
        text += f"; {saved:.0%} of uses keep their charges" if saved and found else ""
        text = "; ".join(x for x in (text, unsure) if x)
        used = min(1.0, need / total) if total else 0.0
        for _, words, fact, presses in found:
            if fact:
                self.press(fact, presses * used)
            if fact and words.startswith("Parry") and (parry := self.skill("Parry")):
                self.press(parry, presses * used)
        return total * used, text

    def eats_infusions(self) -> list[str]:
        return [k.split(":")[1] for p in self.main.get("sets") or [] if (k := self.kind(p["index"])[0]).startswith("infusion:")]

    def infusion_income(self, element: str, need: float) -> tuple[float, str]:
        """Infusions of one element per second, at most what `need` uses a second can spend once making them takes its time."""
        lines = [str(line) for line in self.data.get("lines") or []]
        turned = {m.group(2): m.group(1) for line in lines if (m := re.search(r"Create (\w+) Infusion Remnants instead of (\w+)", line))}
        found: list[tuple[float, dict | None, str]] = []
        used: set[str] = set()
        for made, maker in (("Lightning", "Orb of Storms"), ("Cold", "Frost Bomb"), ("Fire", "Living Bomb")):
            fact = self.skill(maker)
            if not fact:
                continue
            used.add(maker)
            if turned.get(made, made) != element or fact.get("is_main"):
                continue
            if maker == "Living Bomb":
                rate = 1 / self._bomb_period(fact)[0]
            else:
                life = self.seconds(fact) if maker == "Orb of Storms" else _num(_set_stats(fact).get("base_skill_detonation_time")) / 1000
                rate = 1 / max(life, _num(fact.get("cooldown")), 0.5)
            found.append((rate, fact, f"{maker} leaves one {element} Infusion each time it ends"))
        row = self.base_row() or self.fill or {}
        born = next((made for made, other in turned.items() if other == element), element if element not in turned else "")
        if (siphon := self.skill("Siphon Elements")) and born:
            used.add("Siphon Elements")
            word = {"Lightning": "shocking", "Cold": "freezing", "Fire": "igniting"}[born]
            chance = _num(_set_stats(siphon).get(f"infusion_remnants_%_chance_to_spawn_{born.lower()}_infusion_on_{word}_an_enemy")) / 100
            events = (self.speed(row) * _num(row.get("shock_chance")) / 100 if born == "Lightning" else self.freezes() if born == "Cold"
                      else self.guess("ignites_per_s") if _num(row.get("ignite_dps")) else 0.0) if row else 0.0
            if events * chance:
                found.append((events * chance, None, f"Siphon Elements ({chance:.0%} when {word} an enemy, {events:.2f} times per second)"))
        if (snap := self.skill("Snap")) and born and not found:
            used.add("Snap")
            able = self.freezes() * FREEZE_USES if born == "Cold" else self.guess("snaps_per_s") if _num(row.get("shock_chance" if born == "Lightning" else "ignite_dps")) else 0.0
            if rate := min(1 / max(_num(snap.get("cooldown")), 1.0), able):
                found.append((rate, snap, "Snap on an enemy with an elemental ailment"))
        # Triggered makers and ones without a rate can add more: said, and counted in the high end.
        seen = sorted({str(f.get("base_name")) for f in self.data.get("facts") or [] if "GeneratesInfusion" in (f.get("types") or [])
                       and (f.get("base_name") not in used or not _own_button(f, self.data)) and f.get("base_name") != "Snap"})
        text = " + ".join(f[2] for f in found) or ("" if seen else f"could not find a source of {element} Infusions in this build")
        text = "; ".join(x for x in (text, f"seen but not counted, the game data gives no rate: {', '.join(seen)}" if seen else "") if x)
        found.sort(key=lambda f: f[1] is not None)  # free ones first, buttons for the rest
        total = 0.0
        for rate, fact, _ in found:
            time = self.use_time(fact) if fact else 0.0
            rate = min(rate, max(0.0, need - total) / (1 + need * time))
            if fact:
                self.press(fact, rate)
            total += rate
        if total < need and (seen or not found):
            total = max(total, min(need, self.guess("infusions_per_s") if not seen else need if self.k in ("high", "clear") else 0.0))
            if seen:
                self.guessed.add("infusions_per_s")
        return total, text

    def _bomb_period(self, fact: dict) -> tuple[float, float, float]:
        """Seconds between two explosions of a one-per-enemy bomb, the damage that sets it off and what deals it."""
        stats = _set_stats(fact)
        need = _num(stats.get("living_bomb_damage_threshold_%_of_ailment_threshold")) / 100 * _num(self.enemy.get("ailment_threshold"))
        if self.k == "clear":
            need *= PACK_LIFE
        cast = 1 / (_num((self.rows.get(1) or {}).get("cast_rate")) or 1.5) if fact.get("is_main") else _num(fact.get("cast_time")) or 0.6
        dealing = float(self.fill_dps if fact.get("is_main") else _num((self.base_row() or {}).get("combined_dps")))
        life = self.seconds(fact) or 15.0
        return cast + (min(life, need / dealing) if dealing > 0 else life), need, dealing

    def stance(self, which: str) -> tuple[dict, float, str] | None:
        """The skill of this build that enters a stance, how often it can, and why. Ready Stance only needs the button held;
        Blood Stance needs a Parried enemy or a Frenzy Charge, Sand Stance a Heavy Stun or a Frenzy Charge."""
        makers = {"Ready": ("Bloodied Blade", "Sand Scour", "Gladiator's Prowess"), "Blood": ("Bloodied Blade", "Gladiator's Prowess"),
                  "Sand": ("Sand Scour", "Gladiator's Prowess")}[which]
        entering = [f for f in self.buttons if "EntersReadiedStance" in (f.get("types") or []) and not f.get("is_main")]
        fact = next((f for f in entering if which == "Ready" or f.get("base_name") in makers), None)
        if not fact:
            return None
        if which == "Ready":
            return fact, math.inf, f"hold {fact['name']}"
        per_s, source = self.charge_income("frenzy", 1.0)
        if which == "Blood" and self.skill("Parry") and not self.parried:
            per_s, source = per_s + self.guess("parries_per_s"), f"{source}; a Parried enemy"
        if which == "Sand":
            per_s, source = per_s + self.stuns(), f"{source}; Heavy Stuns"
        return fact, per_s, f"{fact['name']} enters {which} Stance when it spends a Frenzy Charge or " + ("hits a Parried enemy" if which == "Blood" else "Heavy Stuns") + f" ({source})"

    # -- parts ---------------------------------------------------------------------------------------------------
    def kind(self, index: int, fact: dict | None = None) -> tuple[str, str]:
        fact = fact or self.main
        label = next((str(p.get("label") or "") for p in fact.get("sets") or [] if p["index"] == index), "")
        if row := PARTS.get((str(fact.get("base_name") or fact.get("name")), label)):
            return row
        for pattern, kind in _LABELS:
            if m := re.search(pattern, label):
                line = f"Consumes a {m.group(1)} Infusion if possible" if kind == "infusion" else "Consumes a Frenzy Charge if possible" if kind == "frenzy" else f'the skill part "{label}"'
                return (f"{kind}:{m.group(1)}" if kind in ("infusion", "stance") else kind), line
        if index > 1 and label == "Explosion" and any(p.get("label") == "Gas Cloud" for p in fact.get("sets") or []):
            return "detonator", "The cloud will explode if hit by a Detonator Skill"
        return ("base" if index == 1 else "unknown"), f'the skill part "{label}"'

    def label(self, index: int, fact: dict | None = None) -> str:
        return next((str(p.get("label") or "") for p in (fact or self.main).get("sets") or [] if p["index"] == index), "") or self.name

    def _part_stats(self, index: int) -> dict[str, float]:
        return _set_stats(self.main, index)

    def base_index(self) -> int:
        """The part every use deals. The part selected in PoB2 does not matter: it may be one that has to be earned."""
        if 1 in self.rows and self.kind(1)[0] != "nothing":
            return 1
        shown = [i for i in sorted(self.rows) if self.kind(i)[0] == "base"]
        return shown[0] if shown else 1 if 1 in self.rows else int(self.main.get("stat_set") or 1)

    def base_row(self) -> dict | None:
        return self.rows.get(self.base_index())


# -- whole-skill loops: each returns True when it applied ------------------------------------------------------------
def _fact_of(c: _Case, row: dict) -> dict:
    return next((f for f in c.data.get("facts") or [] if (f["group"], f["skill"]) == (row["group"], row["skill"])), {})


def _army(c: _Case, dps: float) -> _Dealt:
    """The rest of a summoner's build, by the names in PoB2's Full DPS list: other minions for as long as they stand next to the
    boss, the player's own skills in full."""
    if dps < 0.5:
        return _Dealt({})
    up, sizes = c.guess("minions_hitting"), {}
    mine = {str(f.get("name")): f for f in c.data.get("facts") or [] if not f.get("minion")}
    shares: dict[str, float] = {}
    for entry in c.off.get("full_dps_breakdown") or []:
        name = re.sub(r"^Best (.+) DPS$", r"\1", re.sub(r" Minion$", "", str(entry.get("name"))))
        if name in (c.owner, c.name):
            continue
        sizes[name] = sizes.get(name, 0.0) + _num(entry.get("dps")) * (_num(entry.get("count")) or 1)
        fact = mine.get(name)
        shares[name] = (c.form if "Spell" in (fact.get("types") or []) else 1.0) if fact else up
    total = sum(sizes.values())
    return _Dealt({name: dps * size / total * shares[name] for name, size in sizes.items()} if total else {"the other minions": dps * up})


def _beside(c: _Case) -> _Dealt:
    """The skill the player uses all the time next to a minion that fights alone, less the time for curses and other buttons. Nothing
    when the Full DPS list, and with it the rest of the army, has it already."""
    if not c.fill or _fact_of(c, c.fill).get("in_full_dps"):
        return _Dealt({})
    c.press_setup()
    if c.busy > 0.005:
        c.note_busy()
    return _Dealt({}) + c.fill_dps * (1 - c.busy)


def _raging_or_djinn(c: _Case, own: float, rest: _Dealt) -> bool | None:
    """Minions that only appear or strike when the player uses a skill of their own."""
    row = c.rows.get(1) or {}
    if c.stats.get("active_skill_tracks_number_of_damaging_skills_recently_for_minions") is not None:
        if not c.fill:
            c.needs, c.dps = "a damaging Skill you use yourself", rest
            c.loop = f"{c.name} only strikes when you use a damaging Skill, and this build has none."
            return True
        pace, presses = _num(row.get("minion_speed")), _num(c.fill.get("cast_rate")) or c.speed(c.fill)
        share = min(1.0, presses / pace) if pace else 1.0
        up = c.guess("minions_hitting")
        c.note("limit", "strikes only when you use a damaging Skill", share, f"{c.name} emerges to strike whenever you use a damaging Skill",
               f"min(1, {presses:.2f} uses of {c.fill['name']} per second / {pace:.2f} strikes per second) = {share:.2f}; {own:,.0f} x {share:.2f} x {up:.2f}")
        c.dps = own * share * up + rest + _beside(c)
        c.loop = f"Keep using {c.fill_name}: {c.name} strikes each time you do."
        return True
    if c.stats.get("base_number_of_raging_spirits_allowed") and not any({"Fire", "Spell"} <= set(f.get("types") or []) and not f.get("is_main") and "Damage" in (f.get("types") or []) for f in c.buttons):
        c.needs, c.dps = "a Fire Spell you cast yourself", rest
        c.loop = f"{c.name} are only summoned by Fire Spells you cast, and this build has none."
        return True
    return None


def _minions(c: _Case) -> bool:
    row = c.rows.get(1) or {}
    if not (c.off.get("minion") or c.main.get("minion") or row.get("minion_dps") is not None and c.types & {"Minion", "CreatesMinion"}):
        return False
    one = _num((c.off.get("minion") or {}).get("dps_each")) or _num(row.get("minion_dps"))
    count = _num((c.off.get("minion") or {}).get("count")) or 1
    mine = min(one * count, float(c.sheet)) if one else float(c.sheet)
    rest = _army(c, float(c.sheet) - mine)
    one = one or mine / count
    if _unknown_monster_skill(c.main):
        basic = next((_num(r.get("minion_dps")) for r in c.changed if "minion_skill" in (r.get("changed") or {})), None)
        used = next((m for m in c.main.get("minion_skills") or [] if m["index"] == int(_num(c.main.get("minion_skill")) or 1)), {})
        if basic is None:
            return c.none(f"PoB2 lets {c.main.get('minion')} use {used.get('name')} without a pause. The game data gives no rate for it, and no other attack of this monster can be measured, so no number is given.")
        real = min(one, basic) + max(0.0, one - basic) * c.guess("monster_skill")
        c.note("limit", f"{used.get('name')} has no known rate", real / one if one else 0.0, "the game data gives this monster skill neither a cooldown nor a cast time of its own",
               f"{one:,.0f} each if it is used every time, {basic:,.0f} each with the basic attack, which has a known rate")
        one = real
    one = _Dealt({c.owner: one})
    fed = _raging_or_djinn(c, one * count, rest)
    if fed is not None:
        return fed
    if limit := _num(c.stats.get("base_number_of_raging_spirits_allowed")):
        life = _num(row.get("duration")) or c.seconds(c.main)
        each = _num(c.stats.get("skill_raging_spirits_max_per_action")) or 1
        spell = next((r for r in c.others if (f := _fact_of(c, r)) and {"Fire", "Spell"} <= set(f.get("types") or []) and _own_button(f, c.data) and _num(r.get("cast_rate"))), None)
        rate = _num(spell["cast_rate"]) if spell else c.guess("fire_casts_per_s")
        alive = min(limit, each * rate * life)
        c.note("boost" if alive > count else "limit", "spirits alive at once", alive, f"{c.name}: {limit:g} allowed, {each:g} per Fire Spell, {life:.1f} s",
               f"min({limit:g}, {each:g} x {rate:g} casts/s x {life:.1f} s) = {alive:.1f} spirits x {one:,.0f} each")
        c.dps = one * alive * c.guess("minions_hitting") + rest + (spell["combined_dps"] if spell and spell.get("combined_dps") and not _fact_of(c, spell).get("in_full_dps") else 0.0)
        c.loop = f"Keep casting {spell['name'] if spell else 'a Fire Spell about once a second'}. The spirits fight for you."
        return True
    if limit := _num(c.stats.get("base_number_of_zombies_allowed")):
        life = c.seconds(c.main) or 25.0
        rate, source = c.charge_income("power")
        more = _num(c.stats.get("power_charged_zombie_hit_damage_+%_final"))
        corpses = c.guess("corpses_per_s")
        empowered = min(limit, rate * life)
        alive = min(limit, (3 * rate + corpses) * life)
        c.note("limit" if alive < count else "boost", "zombies alive at once", alive, f"Raise Zombie: a corpse makes 1 zombie, a Power Charge 1 Empowered and 2 normal; {life:.0f} s, {limit:g} allowed",
               f"min({limit:g}, (3 x {rate:.2f} charges/s + {corpses:.2f} corpses/s) x {life:.0f} s) = {alive:.1f} ({source})")
        if empowered:
            c.note("boost", "Empowered zombies", 1 + more / 100, f"Zombies created from Power Charges are Empowered: {more:g}% more Hit damage",
                   f"{empowered:.1f} zombies x {1 + more / 100:.2f}, {alive - empowered:.1f} x 1, at {one:,.0f} each")
        c.dps = one * (alive + empowered * more / 100) * c.guess("minions_hitting") + rest
        c.loop = "Raise a Zombie with every corpse and Power Charge you get. The rest of the army fights by itself."
        if not alive:
            c.needs = "corpses or Power Charges"
            c.loop = f"{c.name} needs corpses or Power Charges, and this build has no way to get them on a lone boss." + (" Only the rest of the army fights." if rest else "")
        return True
    up = c.guess("minions_hitting")
    c.note("limit", "time minions really hit", up, "minions walk, die and revive", f"{one * count:,.0f} x {up:.2f}")
    c.dps = one * count * up + rest
    c.loop = "The minions fight by themselves. Keep curses and offerings up."
    # A passive grants a single minion, never an army: the player's hands are free for a skill of their own all the time.
    if str(c.main.get("source") or "").startswith("Tree") and c.fill and not _fact_of(c, c.fill).get("source") and (own := _beside(c)):
        c.dps += own
        c.loop = f"{c.name} fights by itself. Use {c.fill_name} all the time."
    return True


def _finisher(c: _Case) -> bool:
    """Glory and Combo skills: a builder is used until the finisher is ready."""
    glory, combo = _num(c.stats.get("active_skill_requires_X_glory")), _num(c.stats.get("active_skill_required_number_of_combo_stacks"))
    support = c.sup.get("support_combo_finisher_required_number_of_combo_stacks")
    if not glory and not combo and not support:
        return False
    combo = combo or (_num(support[0]) if support else 0)
    row = c.rows.get(1) or {}
    impact = next((r for i, r in c.rows.items() if c.kind(i)[0] == "with"), row)
    use = 1 / (_num(impact.get("cast_rate")) or 1)
    speed = _num((c.fill or {}).get("speed"))
    if glory:
        builders = {k: _num(v) for k, v in c.stats.items() if "glory" in k and "generat" in k and "final" not in k and "can_generate" not in k and _num(v)}
        known = {event: share for event in _GLORY_EVENTS if (share := builders.pop(f"active_skill_generates_mp_%_glory_per_{event}", 0.0))}
        if builders or not known:
            return c.none(f"{c.name} spends {glory:g} Glory, and it builds Glory in a way the game data gives no rate for on a lone boss. "
                          "How often it is ready is not known, so no number is given.")
        halved = c.sup.get("support_glory_required_+%_final")
        glory *= 1 + (halved[0] / 100 if halved else 0)
        less = 1 + _num(c.stats.get("glory_generated_from_unique_monsters_+%_final")) / 100
        per_s, how = 0.0, []
        for event, share in known.items():
            gain = UNIQUE_POWER * share / 100 * less
            if event == "heavy_stun":  # the attack in between fills the bar; the finisher itself adds its own hit once
                pace, burst = _num((c.fill or {}).get("stun_buildup")) * speed, _num(impact.get("stun_buildup"))
                wait = buildup_period(pace, STUN_AFTER, burst, use)
                real = max(1 / wait if math.isfinite(wait) else 0.0, c.guess("stuns_per_s"))
                c.assumptions.append(f"{c.fill_name} fills {pace:.2f}% of this enemy's Heavy Stun bar per second and each {c.name} adds {burst:.2f}% once: one Heavy Stun every {wait:,.0f} s."
                                     if math.isfinite(wait) else f"{c.fill_name} adds nothing to this enemy's Heavy Stun bar.")
            elif event == "freeze":
                pace = _num((c.fill or {}).get("freeze_buildup")) * speed
                wait = buildup_period(pace, FREEZE_AFTER, _num(impact.get("freeze_buildup")), use)
                real = max(1 / wait if math.isfinite(wait) else 0.0, c.guess("freezes_per_s"))
            elif event == "ignite":
                real = c.guess("ignites_per_s") if _num((c.fill or {}).get("ignite_dps")) else 0.0
            else:
                real = speed
            per_s += gain * real
            how.append(f"{gain:g} per {event.replace('_', ' ')} x {real:.4f}/s")
        period = glory / per_s if per_s else math.inf
        ready = max(0.0, period - use) if "heavy_stun" in known else period
        need, source = f"{glory:g} Glory", f"{c.name} needs {glory:g} Glory; a Unique enemy has {UNIQUE_POWER} Power"
        how_text = f"{glory:g} / ({' + '.join(how)})"
    else:
        ready = combo / speed if speed else math.inf
        need, source = f"{combo:g} Combo", f"{c.name} needs {combo:g} Combo from strikes with other skills"
        how_text = f"{combo:g} / {speed:.2f} strikes/s"
    period = ready + use
    if math.isinf(period):
        c.needs = need if c.fill else f"{need} from another attack"
        c.note("limit", need, 0.0, source, f"{how_text}: never ready")
        c.loop = f"{c.name} is never ready on this boss." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    hit, shockwaves = c.at(impact, 1 / period), 0.0
    if waves := next((r for i, r in c.rows.items() if c.kind(i)[0] == "bell"), None):
        life, most = _num(row.get("duration")) or 6.0, _num(c.stats.get("bell_hit_limit")) or 10
        gap = (_num(_set_stats(c.main).get("bell_shockwave_cooldown_ms")) or 300) / 1000
        reach = life if c.k != "low" else min(life, period)
        hits = min(most, min(speed, 1 / gap) * reach * ready / period)
        shockwaves = hits * _num(waves.get("average_damage")) / period
        c.note("boost", "bell shockwaves", hits, "Tempest Bell: at most 10 hits per bell, one shockwave per 0.3 s, lasts 6 s",
               f"min({most:g}, {min(speed, 1 / gap):.2f} hits/s x {reach:.1f} s x {ready / period:.2f}) = {hits:.1f} x {_num(waves.get('average_damage')):,.0f}")
    c.rate = 1 / period
    c.dps = hit + shockwaves + c.fill_dps * ready / period
    c.note("limit", need, period, source, f"{how_text}: one use every {period:.1f} s. {(hit + shockwaves) * period:,.0f} / {period:.1f} s + {c.fill_dps:,.0f} x {ready / period:.3f} = {c.dps:,.0f}")
    c.loop = f"{c.fill_name} until {c.name} is ready (about every {period:.0f} s), then use it."
    return True


def _bomb(c: _Case) -> bool:
    allowed = _num(c.stats.get("living_bomb_base_number_of_bombs_allowed"))
    row = c.rows.get(1)
    if not allowed or not row:
        return False
    period, need, dealing = c._bomb_period(c.main)
    c.rate = min(_num(row.get("cast_rate")) or 1, allowed / period)
    hit = c.per_use(row)
    cast = 1 / (_num(row.get("cast_rate")) or 1)
    c.dps = c.at(row, c.rate) + c.fill_dps * max(0.0, 1 - c.rate * cast)
    c.note("limit", f"{allowed:g} bomb per enemy", period, f"{c.name}: one bomb per enemy, and it explodes only after enough damage from other hits",
           f"{need:,.0f} damage sets it off: {need:,.0f} / {dealing:,.0f} DPS from {c.fill_name} + {cast:.2f} s cast = {period:.1f} s; {hit:,.0f} / {period:.1f} s"
           if dealing else f"no other damage skill sets it off, so one bomb per {period:.1f} s; {hit:,.0f} / {period:.1f} s")
    c.loop = f"Plant {c.name}, {c.meanwhile()} until it explodes, then plant the next one."
    return True


def _corpse(c: _Case) -> bool:
    share = next((k for k in c.stats if k.startswith("corpse_explosion_monster_life")), None)
    row = c.base_row()
    if not share or not row or not c.speed(row) or c.kind(c.base_index())[0] != "base":
        return False
    if c.skill("Sacrifice"):
        dead = [f for f in c.data.get("facts") or [] if f.get("minion") and "CreatesUndeadMinion" in (f.get("types") or [])]
        bodies = sum(_num(f.get("count")) or 1 for f in dead)
        # PoB2's own revive time where it gives one
        per_s = sum((_num(f.get("count")) or 1) / (_num(f.get("revive_s")) or c.guess("revive_s")) for f in dead)
        source = f"Sacrifice: {bodies:g} Reviving Minions as corpses, one revive every {bodies / per_s if per_s else 0:.1f} s each"
    else:
        per_s, source = c.guess("corpses_per_s"), "could not find a corpse source in this build that works on a lone boss, and the boss leaves none"
    if c.k == "clear":
        per_s = max(per_s, PACK_CORPSES)
    speed = c.speed(row)
    c.rate = min(speed, per_s)
    c.dps = c.at(row, c.rate) + c.fill_dps * (1 - c.rate / speed) if c.rate else 0.0
    c.note("limit", "one corpse per use", c.rate, source, f"min({speed:.2f} casts/s, {per_s:.2f} corpses/s) = {c.rate:.2f} x {c.per_use(row):,.0f}")
    if c.rate:
        c.loop = f"{c.name} whenever a corpse is there, {c.meanwhile()} in between."
    else:
        c.needs = "corpses"
        c.loop = f"{c.name} needs corpses, and this build has no way to make them on a lone boss." + (f" Use {c.fill_name}." if c.fill else "")
    return True


def _totem(c: _Case) -> bool:
    """Totems paid for with charges. PoB2 shows the socketed skill as the main one, or the empty totem gem itself."""
    def price(fact: dict) -> float:
        return max((_num(v) for k, v in _set_stats(fact).items() if re.fullmatch(r"active_skill_requires_X_(power_or_)?endurance_charges", k)), default=0.0)

    carried = "UsedByTotem" in c.types
    mates = [c.main] if not carried else [f for f in c.data.get("facts") or [] if f["group"] == c.main.get("group") and not f.get("is_main")]
    totem = next((f for f in mates if "SummonsTotem" in (f.get("types") or []) and price(f)), None)
    if not totem:
        return False
    need, stats, name = price(totem), _set_stats(totem), totem.get("base_name") or totem.get("name")
    allowed = _num(stats.get("base_number_of_totems_allowed")) or _num(stats.get("non_modifiable_totem_limit")) or 1
    lines = [str(line) for line in c.data.get("lines") or []]
    free = any("No Charge requirement for placing Totems" in line for line in lines)  # Ancestral Bond
    life = c.seconds(totem, "base_totem_duration") or 8.0
    if carried:
        beside, c.fill = c.fill, None  # what the player does meanwhile is counted once, below
        _normal(c)
        one, skill, c.fill = c.dps, c.name, beside
    else:
        socket = next((r for r in c.others if r["group"] == c.main.get("group")), None)
        if not socket:
            return c.none(f"No attack or spell is socketed in {name}, so there is nothing to measure.")
        one, skill = _num(socket.get("combined_dps")), socket["name"]
        c.owner = skill
    c.loop = ""
    kinds = ("power", "endurance") if any("power_or_endurance" in k for k in stats) else ("endurance",)
    if free:
        return _bonded(c, totem, one, skill, _num((c.base_row() or {}).get("totem_limit")) or _num(c.off.get("totems_allowed")) or 2 * allowed, life)
    c.press_setup()
    _own_mana(c)

    def earned() -> dict[str, tuple[float, str]]:
        found = {kind: c.charge_income(kind, need * allowed / life) for kind in kinds}  # with no source in the build the first totem is never placed
        return {kind: (0.0 if text.startswith("could not find") else rate, text) for kind, (rate, text) in found.items()}

    c.totem_feeds = False
    got = earned()
    if c.guess("totem_hits_charge") and any(rate for rate, _ in got.values()):  # its own hits only help once something else has paid for the first one
        c.totem_feeds = True
        got = earned()
    full: dict[str, tuple[float, bool]] = {}
    for kind in kinds:
        most = _num(c.charges.get(f"{kind}_max")) or 3
        full[kind] = most, any(re.search(rf"Lose all {kind} Charges on reaching maximum", line, re.I) for line in lines)
        if full[kind][1] and most <= need:
            got[kind] = 0.0, f"all {kind.title()} Charges are lost at the maximum of {most:g}, so {need:g} are never there to spend"
    paid = max(kinds, key=lambda kind: got[kind][0])
    income, source = got[paid]
    by_hits, chance = c.by_hits.get(paid, (0.0, 0.0)) if income else (0.0, 0.0)
    steady, others = max(0.0, income - by_hits), c.busy
    place = c.use_time(totem) or 0.5
    together = int(_num((c.fill or {}).get("together")) or 1)
    up = 0.0
    for _ in range(4):  # placing takes time from the hits that pay for the next one
        busy = min(0.9, others + up / life * place)
        income = steady + by_hits * (1 - busy)
        up = min(allowed, income / need * life)
        if by_hits and 0 < chance < 1:
            up = min(up, totems_standing(float(f"{income / chance:.4g}"), round(chance, 4), together, int(need), int(full[paid][0]), full[paid][1], int(allowed), round(life, 2)))
    uneven = bool(by_hits and 0 < chance < 1)
    if up and place and not totem.get("is_main"):
        c.pressed[(totem["group"], totem["skill"])] = up / life * place, str(name), up / life
    c.note("limit", f"{need:g} charges per totem", up, f"{name}: {need:g} charges each, {allowed:g} at once, each lasts {life:.0f} s",
           (f"{income:.2f} charges/s / {need:g} x {life:.0f} s would keep {income / need * life:.2f} up; with whole charges and uneven luck {up:.2f} stand on average ({source})" if uneven else
            f"min({allowed:g}, {income:.2f} charges/s / {need:g} x {life:.0f} s) = {up:.2f} totems on average ({source})"))
    if not up:
        c.needs = " or ".join(kind.title() for kind in kinds) + " Charges"
        c.dps = 0.0
        c.loop = f"{name} cannot be placed: it needs {need:g} {c.needs}." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    pause = _num(stats.get("ancestral_warrior_totem_total_use_time_%_as_idle_after_animation")) / 100
    per_charge = _num(stats.get("spell_totem_damage_+%_final_per_power_charge_consumed")) if paid == "power" else 0.0
    one *= 1 + per_charge / 100 * need
    _standing(c, one, up, pause)
    if pause:
        c.note("limit", "pause between warriors", 1 / (1 + pause), f"{name}: the warriors stand still for {pause:.0%} of their attack time after each attack", f"{one:,.0f} / {1 + pause:g}")
    if per_charge:
        c.note("boost", "Power Charges spent on the totem", 1 + per_charge / 100 * need, f"{name} deals {per_charge:g}% more damage per Power Charge it consumed; not in PoB2's number", f"1 + {need:g} x {per_charge:g}% = x{1 + per_charge / 100 * need:.2f}")
    c.rate = c.speed(c.base_row()) * up if c.base_row() else 0.0
    c.loop = f"Place {name} (with {skill}) whenever you have {need:g} charges." + (f" Use {c.fill_name} yourself." if c.fill else "")
    return True


def _own_mana(c: _Case) -> None:
    """The totem pays once when it is placed, but the player's own skill beside it pays for every use, for as long as the fight lasts."""
    back = (c.held.get("defense") or {}).get("mana_regen")
    cost = _num((c.fill or {}).get("mana_cost"))
    if not c.fill or back is None or not cost or _num((c.held.get("character") or {}).get("level") or 90) < 45:
        return
    uses = (c.speed(c.fill) if "together" in c.fill else _num(c.fill.get("cast_rate")) or c.speed(c.fill)) * (1 - c.busy)  # mana also comes back while other buttons are pressed
    spend = cost * uses
    share = min(1.0, _num(back) / spend) if spend else 1.0
    if share > 0.995:
        return
    c.note("limit", f"mana for {c.fill['name']}", share, "your own skill costs mana at every use, and a long fight empties the pool",
           f"{_num(back):.0f} mana per second regenerated / ({cost:.0f} x {uses:.2f} uses/s) = {share:.0%} of the uses")
    c.fill = {**c.fill, "combined_dps": c.at(c.fill, c.speed(c.fill) * share), "speed": _num(c.fill.get("speed")) * share, "hit_speed": c.speed(c.fill) * share}


def _standing(c: _Case, one: float, up: float, pause: float) -> None:
    """Damage of `up` equal totems, and of the player beside them. Totems hit on while the player places, curses or builds charges. Only the
    strongest Ignite and Bleeding on an enemy deal damage, so those of a second totem add nothing."""
    main = "UsedByTotem" in c.types
    rows = [r for i, r in c.rows.items() if i == c.base_index() or c.kind(i)[0] == "with"] if main else [next(r for r in c.others if r["group"] == c.main.get("group"))]
    bare = _num(rows[0].get("combined_dps")) if rows else 0.0
    burning = sum(max((c._burns(r)[n][0] for r in rows), default=0.0) for n in (0, 1))
    share = burning / max(bare, burning) if not main else burning / max(_num(c.dps), burning, 1e-9)  # `one` is this damage, raised by the charges spent
    hits, uptime = one * (1 - share), c.guess("totem_uptime")
    if burning and up > 1:
        c.note("limit", "one Ignite or Bleeding for all totems", (up * (1 - share) + share) / up, "only the strongest Ignite and the strongest Bleeding on an enemy deal damage",
               f"hits {_num(hits):,.0f} x {up:.2f} totems + {_num(one * share):,.0f} once")
    c.fixed = c.fixed + (hits * up + one * share * min(1.0, up)) / (1 + pause) * uptime
    c.dps = _Dealt({}) + c.fill_dps


def _bonded(c: _Case, totem: dict, one: float, skill: str, allowed: float, life: float) -> bool:
    """Ancestral Bond: totems cost no charges and each reserves Spirit, so the free Spirit says how many can stand."""
    name = totem.get("base_name") or totem.get("name")
    count = _num(totem.get("count")) or 1
    group = next((g for g in c.held.get("skills") or [] if g.get("index") == totem["group"]), {})
    each = _num(group.get("spirit_reserved")) / count or 75.0
    spirit = _num(group.get("spirit_reserved")) + _num((c.held.get("defense") or {}).get("spirit_unreserved"))
    up = float(min(allowed, max(0, math.floor(spirit / each + 1e-6))))
    c.note("limit", "Spirit for the totems", up, f"Ancestral Bond: no Charges needed, and each {name} reserves Spirit while it stands", f"min({allowed:g} allowed, {spirit:.0f} Spirit / {each:.0f} each) = {up:g} totems")
    if not up:
        c.needs, c.dps = "free Spirit", 0.0
        c.loop = f"{name} cannot be placed: with Ancestral Bond it needs {each:.0f} free Spirit." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    pause = _num(_set_stats(totem).get("ancestral_warrior_totem_total_use_time_%_as_idle_after_animation")) / 100
    c.press_setup()
    if (place := c.use_time(totem) or 0.5) and not totem.get("is_main"):
        c.pressed[(totem["group"], totem["skill"])] = up / life * place, str(name), up / life
    _own_mana(c)
    _standing(c, one, up, pause)
    c.rate = c.speed(c.base_row()) * up if c.base_row() else 0.0
    c.loop = f"Keep {up:g} {name}{'s' if up > 1 else ''} (with {skill}) standing: each lasts {life:.0f} s and costs no charges." + (f" Use {c.fill_name} yourself." if c.fill else "")
    return True


def _source_row(c: _Case, row: dict) -> dict | None:
    """The measured skill whose hits give a trigger gem its Energy, by the name PoB2 gives."""
    return next((r for r in c.others if row.get("trigger_source") and r.get("name") == row["trigger_source"]), None)


def _fired(c: _Case, fact: dict, row: dict, parts: list[dict], rate: float) -> float:
    """Damage of a spell a trigger gem casts `rate` times a second: the plain part and what comes with every cast."""
    total, left = c.fired(row, rate / _num(row.get("trigger_rate")) if _num(row.get("trigger_rate")) else 1.0), []
    for part in parts:
        kind, line = c.kind(part["stat_set"], fact)
        label, full = c.label(part["stat_set"], fact), _num(part.get("combined_dps"))
        if not full or kind in ("nothing", "terrain"):
            continue
        if kind == "with":
            land = c.guess("second_part_lands")
            add = c.extra(part, rate, row) * land
            c.note("boost", label, add, line, f"{c.times(part, rate, 'triggers/s')}, x {land:.2f} that reach the boss = {add:,.0f}, on the same cast")
            total += add
        elif kind == "own":
            life = _num(part.get("duration"))
            up = min(1.0, rate * (life or 1 / (c.speed(part) or 1)))
            c.note("boost", label, full * up, line, f"{full:,.0f} DPS, kept up {up:.0%} of the time by {rate:.2f} triggers/s")
            total += full * up
        elif kind == "clear":
            total += c.at(part, rate) if c.k == "clear" else 0.0
        else:
            left.append(f'"{label}"' + (f" (needs a {kind.split(':')[1]} Infusion)" if kind.startswith("infusion:") else ""))
    if left:
        c.assumptions.append(f"Not counted for {fact.get('name')}: {', '.join(left)}. Nothing says whether a triggered cast gets it.")
    return total


def _feed(c: _Case, gem: dict, spell: str, source: dict | None, by: str) -> None:
    """What the numbers of a trigger gem rest on: the skill that feeds it, and PoB2's way of counting Energy."""
    c.fill, c.feeder = source or c.fill, source
    if source and _num(source.get("shock_chance")) and any(re.search(r"centienergy_per_monster_power_on_shock", k) for k in _set_stats(gem)):
        c.guessed.add("shock_energy")
        c.assumptions.append(f"Assumed, as PoB2 does: every Shock from {by} gives {gem['name']} Energy, also on a boss that is already Shocked. "
                             f"If only the first Shock counted, {spell} would go off far less often. Check it in game.")


def _triggered(c: _Case) -> bool:
    """The main skill is not a button. PoB2 works out how often a trigger gem sets it off; for every other trigger its
    figure is the skill's own cast or attack speed, back to back, which means nothing."""
    if (c.base_row() or {}).get("trigger_estimated"):
        return _estimated_trigger(c)
    if c.types & {"Trapped", "UsedByTotem", "SummonsTotem", "Triggers"} or not (c.types & {"Triggered", "InbuiltTrigger"} or c.main.get("triggered")):
        return False
    row, line = c.base_row() or {}, next((str(x) for x in c.data.get("lines") or [] if "rigger" in str(x) and c.name in str(x)), "")
    gem = next((f for f in c.data.get("facts") or [] if f["group"] == c.main.get("group") and not f.get("is_main") and "Triggers" in (f.get("types") or [])), None)
    rate = _num(row.get("trigger_rate"))
    if rate and gem:
        source, by = _source_row(c, row), row.get("trigger_source") or "another skill"
        invocation = "Invocation" in (gem.get("types") or [])
        used = c.guess("invocation_used") if invocation else 1.0
        if roll := _num(row.get("roll_time")):
            return _dodged(c, row, gem, rate, roll)
        _feed(c, gem, c.name, source, by)
        own = _num((source or {}).get("combined_dps"))
        c.rate = rate * used
        c.dps = _fired(c, c.main, row, [r for i, r in sorted(c.rows.items()) if i != c.base_index()], c.rate) + own
        c.note("limit", "triggers per second", c.rate, f"{gem['name']}: PoB2 works out the Energy {by} brings in and what one {c.name} costs",
               f"{c.name} goes off {c.rate:.3g} times per second (once every {1 / c.rate if c.rate else 0:.1f} s) = {c.fired(row, used):,.0f} DPS" + (f" ({rate:.2f} x {used:.2f} used in time)" if used < 1 else ""))
        if source:
            c.note("boost", f"{by} itself", own, f"{by} has to hit all the time to bring in the Energy, and deals its own damage", f"+ {own:,.0f} DPS")
        else:
            c.assumptions.append(f"{by} brings in the Energy. Its own damage was not measured and is not added.")
            c.guessed.add("source")
        c.loop = f"{by} all the time" + (f", and {gem['name']} as soon as it has the Energy for {c.name}." if invocation else f". {gem['name']} triggers {c.name} by itself.")
        return True
    if line:
        what = f'"{line}"'
    elif _num(c.stats.get("cast_when_hit_%")):
        what = "it goes off when an enemy Hits you"
    elif gem:
        what = f"{gem['name']} sets it off" + ("" if _num(gem.get("cooldown")) else ", and PoB2 finds nothing in this build that gives it Energy" if "GeneratesEnergy" in (gem.get("types") or []) else "")
    elif any("unique_item" in k for k in c.stats):
        what = "a unique item of this build sets it off"
    else:
        what = "another effect of this build sets it off"
    return c.none(f"{c.name} is not a button: {what}. PoB2's figure is as if it went off back to back, and nothing says how often it really does on a lone boss, so no number is given.")


def _dodged(c: _Case, row: dict, gem: dict, rate: float, roll: float) -> bool:
    """PoB2 fills Cast on Dodge by rolling without a pause, which nobody does."""
    dodges = c.guess("dodges_per_s")
    share = min(1.0, dodges * roll)
    c.rate = rate * share
    c.dps = c.fired(row, share) + c.fill_dps * (1 - share)
    c.note("limit", "dodge rolls", c.rate, f"{gem['name']}: only dodge rolls bring in Energy, and PoB2 counts one roll after another",
           f"{dodges:g} rolls/s x {roll:.2f} s = {share:.0%} of the time rolling: one {c.name} every {1 / c.rate:.0f} s = {c.fired(row, share):,.0f} DPS, against {_num(row.get('combined_dps')):,.0f} for rolling all the time")
    c.loop = f"Dodge roll often: {gem['name']} triggers {c.name} by itself once the rolls have filled it." + (f" Use {c.fill_name} in between." if c.fill else "")
    return True


def _estimated_trigger(c: _Case) -> bool:
    """PoB2 has no rate for this trigger; the rate is worked out from its Energy and one stated assumption (lua_shims, TC_ENERGY)."""
    row = c.base_row() or {}
    by, rate, why = str(row.get("trigger_by")), _num(row.get("trigger_rate")), str(row.get("trigger_assumes") or "")
    if row.get("trigger_needs_kills") and c.k != "clear":
        rate = 0.0
    if not rate:
        c.needs = "kills" if row.get("trigger_needs_kills") else f"something that sets {by} off"
        c.dps = 0.0
        c.loop = f"{by} never triggers {c.name} on a lone boss: {why}." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    used = c.guess("invocation_used") if "Invocation" in by or by == "Spellslinger" else 1.0
    c.guessed.add("trigger")
    c.assumptions.append(f"PoB2 has no rate for {by}. Worked out from its Energy, assuming that {why}.")
    c.rate, own = rate * used, c.fired(row, used)
    c.dps = own + c.fill_dps
    c.note("limit", "triggers per second", c.rate, f"{by}: the Energy one {c.name} costs against what comes in", f"{rate:.3g} x {used:.2f} = one {c.name} every {1 / c.rate:.1f} s = {own:,.0f} DPS")
    c.loop = (f"Use {c.fill_name}, and " if c.fill else "") + (f"use {by} as soon as it has the Energy: it does nothing until you press it." if used < 1 else f"{by} triggers {c.name} by itself.")
    c.loop = c.loop[0].upper() + c.loop[1:]
    return True


def _trigger(c: _Case) -> bool:
    """The trigger gem itself is selected in PoB2, which shows no damage for it."""
    if c.sheet > 0 or "Triggers" not in c.types:
        return False
    socket = next((r for r in c.others if r["group"] == c.main.get("group")), None)
    rate = _num((socket or {}).get("trigger_rate"))
    if not socket or not rate:
        return c.none(f"{c.name} deals no damage itself. " + (f"PoB2 finds nothing in this build that gives it Energy for {socket['name']}." if socket else "No spell is socketed in it, so there is nothing to measure."))
    source, by = _source_row(c, socket), socket.get("trigger_source") or c.fill_name
    c.owner = socket["name"]
    _feed(c, c.main, c.owner, source, by)
    used = c.guess("invocation_used") if "Invocation" in c.types else 1.0
    c.rate = rate * used
    spell = next(f for f in c.data["facts"] if (f["group"], f["skill"]) == (socket["group"], socket["skill"]))
    parts = [r for r in c.others if (r["group"], r["skill"]) == (socket["group"], socket["skill"]) and r["stat_set"] != socket["stat_set"]]
    c.dps = _fired(c, spell, socket, parts, c.rate) + _num((source or {}).get("combined_dps"))
    c.note("limit", "triggers per second", c.rate, f"{c.name}: PoB2 works out the Energy {by} brings in and what one {socket['name']} costs",
           f"{c.rate:.3g} triggers/s = {c.fired(socket, used):,.0f} + {_num((source or {}).get('combined_dps')):,.0f} DPS from {by} = {c.dps:,.0f}")
    if not source:
        c.assumptions.append(f"{by} brings in the Energy. Its own damage was not measured and is not added.")
        c.guessed.add("source")
    c.loop = f"{by} all the time. {c.name} triggers {socket['name']}."
    return True


def _channel_window(c: _Case) -> bool:
    row = c.base_row()
    cooldown = _num(c.main.get("cooldown"))
    free = _num(c.stats.get("channelled_skill_suppress_ongoing_rage_cost_for_first_X_ms")) / 1000
    if not row or "Channel" not in c.types or not cooldown or not free:
        return False
    rage = _num(c.charges.get("rage_max")) if _num(c.charges.get("rage_max")) and _num(c.charges.get("rage")) or c.k == "high" else 0.0
    held = free + rage / 6
    up = held / (held + cooldown)
    c.dps = _num(row.get("combined_dps")) * up + c.fill_dps * (1 - up)
    c.note("limit", "channel, then cooldown", up, f"{c.name}: {free:g} s free, then 6 Rage per second, {cooldown:.1f} s cooldown", f"({free:g} + {rage:g} / 6) / (that + {cooldown:.1f}) = {up:.0%} of the time")
    more = _num(c.stats.get("wyvern_devour_empowered_flame_breath_base_all_damage_%_to_gain_as_lightning"))
    if more:
        income, source = c.charge_income("power", 1 / (held + cooldown))
        share = min(1.0, income * (held + cooldown))
        c.dps += _num(row.get("combined_dps")) * up * more / 100 * share
        c.note("boost", "Power Charge per channel", 1 + more / 100 * share, "Consumes a Power Charge if possible to Empower the Skill, Gaining extra Lightning damage", f"+{more:g}% on {share:.0%} of channels ({source})")
    c.loop = f"Channel {c.name} for {held:.0f} s, then {c.meanwhile()} for {cooldown:.0f} s."
    return True


def _fuel(c: _Case) -> bool:
    row, gain = c.base_row(), _num(c.stats.get("incinerate_fuel_gain_per_mana_spent"))
    if not row or not gain:
        return False
    spend = _num((c.fill or {}).get("mana_cost")) * (_num((c.fill or {}).get("cast_rate")) or _num((c.fill or {}).get("speed"))) or c.guess("mana_per_s")
    per_s = gain / 1000 * spend  # seconds of flame gained per second of casting something else
    up = per_s / (1 + per_s)
    c.dps = _num(row.get("combined_dps")) * up + c.fill_dps * (1 - up)
    c.note("limit", "fuel", up, f"{c.name}: {gain:g} ms of fuel per mana spent on other skills, none while channelling", f"{spend:.0f} mana/s x {gain:g} ms = {per_s:.2f} s per second, {per_s:.2f} / (1 + {per_s:.2f}) = {up:.0%} of the time")
    c.loop = f"Spend mana on {c.fill['name'] if c.fill else 'other skills'} to gain fuel, then channel {c.name}."
    return True


def _hex(c: _Case) -> bool:
    more, row = _num(c.stats.get("hexblast_damage_+%_final_while_curse_is_50%_expired")), c.base_row()
    if not more or not row or not c.speed(row):
        return False
    # A curse from Blasphemy is an aura around the player: Hexblast needs one that was cast on the enemy.
    curse = next((f for f in c.buttons if "AppliesCurse" in (f.get("types") or []) and not set(f.get("types") or []) & {"Persistent", "Aura", "Meta"}), None)
    cast = 1 / c.speed(row)
    if not curse:
        c.needs = "a Curse you cast yourself"
        c.note("limit", "no Curse to detonate", 0.0, "Detonate a Curse on every enemy, removing the Curse", "could not find a Curse that is cast on the enemy in this build")
        if c.k == "high":
            c.dps = c.at(row, 1 / (cast + 0.7))
        c.guessed.add("curse")
        c.loop = f"{c.name} needs a Curse on the enemy, and this build has none it can cast." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    # A Curse lands `delay` seconds after its cast. One Hexblast can be cast meanwhile, so that it goes off as the Curse lands.
    name, recast, life = curse["name"], _num(curse.get("cast_time")) or 0.7, c.seconds(curse) or 6.0
    delay = _num(_set_stats(curse).get("curse_delay_duration_ms")) / 1000 * (1 - c.guess("curse_delay_hidden"))
    react = cast if c.k == "low" else 0.0  # the low end waits until the Curse is seen before casting
    short = life / 2 < 0.5
    spam_s = recast + max(cast, delay + react)
    ripe_s = recast + max(cast, delay + life / 2 + react)
    spam = c.at(row, 1 / spam_s)
    ripe = 0.0 if short and c.k == "low" else c.at(row, 1 / ripe_s) * (1 + more / 100)
    start = max(0.0, ripe_s - recast - cast)
    start = start if start > 0.05 else 0.0
    ripe += c.fill_dps * start / ripe_s if ripe else 0.0
    c.dps = max(spam, ripe)
    c.rate = 1 / (spam_s if spam >= ripe else ripe_s)
    c.guessed.add("timing")
    c.note("limit", "one curse per cast", spam_s, "Detonate a Curse on every enemy, removing the Curse",
           f"{c.per_use(row):,.0f} per ({recast:.2f} s to curse + the longer of {delay:.2f} s until it lands and {cast:.2f} s to cast) = {spam:,.0f}")
    c.note("boost", "curse at least half expired", 1 + more / 100, f"{c.name} deals {more:g}% more damage when the Curse is at least half expired; PoB2 leaves it out",
           f"{c.per_use(row):,.0f} x {1 + more / 100:g} once per {ripe_s:.2f} s ({recast:.2f} s + {delay:.2f} s + half of the {life:.2f} s it lasts), {f'with {c.fill_name} while waiting ' if c.fill and start else ''}= {ripe:,.0f}")
    if spam >= ripe:
        c.loop = f"Cast {name}, then {c.name} so that it goes off as the Curse lands {delay:.1f} s later, and repeat."
    else:
        c.loop = (f"Cast {name}, " + (f"{c.meanwhile()} for {start:.1f} s, " if start else "") + f"then start {c.name} so that it goes off {delay + life / 2:.1f} s after the {name} cast: "
                  f"the Curse lands after {delay:.1f} s and lasts {life:.1f} s, and the bonus needs its second half.")
    if short:
        c.assumptions.append(f"The bonus only counts in the last {life / 2:.2f} s of each Curse. That is a very short moment to hit every time; the low end counts no bonus.")
    return True


def _charge_eater(c: _Case) -> bool:
    """Skills that spend every charge at once for more strikes."""
    row = c.base_row()
    if not row or not c.speed(row):
        return False
    if per := _num(c.stats.get("flicker_strike_additional_flickers_from_power_charges")):
        kind, most, fast = "power", _num(c.charges.get("power_max")) or 3, 2.85
        speed = c.speed(row)
        have = _num(c.charges.get("power"))
        one = _num(row.get("combined_dps")) / speed / ((1 + per * have) / (1 + per * have / fast) if have else 1)  # PoB2 counts them once the setting is on
        plain, use = one * speed, 1 / speed
        burst, burst_s = one * (1 + per * most), use * (1 + per * most / fast)
        line = f"{per:g} additional flickers per Power Charge at 185% more speed"
    elif per := _num(c.stats.get("eviscerate_number_of_flickers_per_frenzy_charges_consumed")):
        kind, most = "frenzy", _num(c.charges.get("frenzy_max")) or 3
        have, fast = _num(c.charges.get("frenzy")), 1 + _num(c.stats.get("eviscerate_attack_speed_+%_final_while_flickering")) / 100
        flicker = c.speed(row) * (1 if have else fast)  # with charges set PoB2 already shows the speed of the strikes
        strikes = per * most
        one = _num(row.get("average_damage"))
        ramp = 1 + _num(c.stats.get("skill_kill_zone_damage_+%_final_per_flicker")) / 100 * (strikes - 1) / 2
        plain = 0.0
        burst, burst_s = one * strikes * (1 if have else ramp), strikes / flicker + _num(c.stats.get("slice_delay_ms")) / 1000
        line = f"{per:g} strikes per Frenzy Charge with {fast - 1:.0%} more Attack Speed, 5% more damage per strike, at least one charge needed"
    else:
        return False
    income, source = c.charge_income(kind, most / burst_s)
    rate = min(1 / burst_s, income / most)
    rest = max(plain, c.fill_dps) if rate else plain
    c.fixed = burst * rate
    c.dps = rest * max(0.0, 1 - rate * burst_s)
    c.rate = rate
    c.note("limit", f"{most:g} {kind.title()} Charges per full use", income, f"{c.name}: {line}",
           f"{income:.2f} charges/s / {most:g} = one full use of {burst:,.0f} in {burst_s:.2f} s per {1 / rate:.1f} s ({source}); {rest:,.0f} DPS in between" if rate else f"{source}; {rest:,.0f} DPS without charges")
    if rate and one and kind == "power" and _num(c.charges.get("power")) == 0:
        c.note("boost", "extra strikes from charges", burst / one, "PoB2 shows this skill without Power Charges", f"{1 + per * most:g} strikes in {burst_s:.2f} s")
    if not rate:
        if not plain:
            if "seen but not counted" in source:
                return c.none(f"{c.name} needs a {kind.title()} Charge for every use. This build has sources, but the game data gives no rate for them on a lone boss, so no number is given ({source}).")
        c.needs = f"{kind.title()} Charges"
        c.loop = (f"{c.name} back to back, without the extra strikes." if plain else f"{c.name} cannot be used." + (f" Use {c.fill_name}." if c.fill else "")) + (
            f" Could not find anything in this build that gives the {kind.title()} Charges {c.name} spends.")
        return True
    c.loop = f"Build {most:g} {kind.title()} Charges, spend them with {c.name}, " + (f"{c.meanwhile()} in between." if rest > plain else "and keep using it without charges in between.")
    return True


def _paid(c: _Case) -> bool:
    """Any other skill that cannot be used at all without charges."""
    row = c.base_row()
    need = next(((k, m.group(1), _num(v)) for k, v in c.stats.items() if (m := re.fullmatch(r"active_skill_requires_X_(power|frenzy|endurance)_charges", k)) and _num(v)), None)
    if not need or not row or not c.speed(row):
        return False
    _, kind, cost = need
    income, source = c.charge_income(kind, cost * c.speed(row))
    c.rate = min(c.speed(row), income / cost)
    if not c.rate and "seen but not counted" in source:
        return c.none(f"{c.name} needs {cost:g} {kind.title()} Charges for every use, and the game data gives no rate for this build's sources on a lone boss ({source}).")
    c.fixed = c.at(row, c.rate)
    c.dps = c.fill_dps * (1 - c.rate / c.speed(row)) if c.rate else 0.0
    c.note("limit", f"{cost:g} {kind.title()} Charges per use", c.rate, f"{c.name} cannot be used without them", f"{income:.2f} charges/s / {cost:g} = {c.rate:.2f} uses/s ({source})")
    if not c.rate:
        c.needs = f"{kind.title()} Charges"
        c.loop = f"{c.name} needs {cost:g} {c.needs} for every use, and this build has no way to get them on a lone boss." + (f" Use {c.fill_name}." if c.fill else "")
        return True
    c.loop = f"{c.name} whenever you have {cost:g} {kind.title()} Charges, {c.meanwhile()} in between."
    return True


def _normal(c: _Case) -> bool:
    """A skill used back to back: the ungated part, plus every other part at the rate the build can pay for."""
    index, row = c.base_index(), c.base_row()
    if not row:
        c.dps = c.sheet
        return True
    if c.kind(index)[0] not in ("base", "unknown"):  # only a part that has to be earned was measured
        return c.none(f'Only the part "{c.label(index)}" of {c.name} was measured, and it does not happen on every use.')
    group = [f for f in c.data.get("facts") or [] if f["group"] == c.main.get("group")]
    if any(re.search(r"stored_mitigated|damage_from_mitigated", k) for f in group for k in _set_stats(f)):
        return c.none(f"{c.name} releases damage that your defences stored beforehand. PoB2 shows a full release on every use, and nothing says how fast the store fills, so no number is given.")
    base, uses = _num(row.get("combined_dps")), c.speed(row)
    chosen = int(c.main.get("stat_set") or 1)
    if index != chosen and c.kind(chosen)[0] not in ("with", "own"):
        c.note("limit", f'"{c.label(chosen)}" is selected in PoB2 but is not dealt by every use', base, c.kind(chosen)[1], f'every use deals "{c.label(index)}": {base:,.0f} DPS')
    cast = _num(row.get("cast_rate")) or uses
    stats, total = c.stats, base
    c.rate = uses
    if not uses:  # damage that is simply there, such as an aura that burns
        c.dps, c.loop = total, f"{c.name} works by itself."
        return True
    others: list[str] = []
    life = _num(row.get("duration"))
    single = any(k in stats for k in ("lightning_storm_max_number_of_storms", "firestorm_max_number_of_storms"))

    # Held skills: PoB2 shows one stage at the full swing rate.
    if (most := int(_num(stats.get("worldcutter_max_stages")) or (3 if c.name == "Worldcutter" else 0))) > 1:
        top = c.staged.get((index, most))
        hit = c.per_use(top) if top else c.per_use(row) * (1 + 1.5 * (most - 1))
        swing, held = 1 / uses, c.guess("stage_attack_times")
        period = swing * (1 + most * held)
        total = c.at(top, 1 / period) if top else c.at(row, 1 / period) * (1 + 1.5 * (most - 1))
        others.append(f"hold it for {most} stages")
        c.note("limit" if total < base else "boost", f"{most} stages per swing", most, "Channel to encase your sword with power; 150% more damage per additional stage",
               f"{hit:,.0f} / ({most} x {held:g} x {swing:.2f} s channel + {swing:.2f} s swing) = {total:,.0f}, against {base:,.0f} at one stage without the channel")
    if c.name == "Volcano":
        lasts = life or 8.0
        allowed = _num(next((v for k, v in stats.items() if re.search(r"number_of_volcano|volcano.*allowed", k)), 0)) or 3
        spray = next(((i, r) for i, r in c.rows.items() if c.kind(i)[0] == "spray"), None)
        n = min(allowed, c.guess("overlap"))
        shots = _num(spray[1].get("projectiles")) or 5 if spray else 0
        land = c.hits_together(spray[0], shots) if spray else 0
        recast, sprays = n / lasts, _num(spray[1].get("combined_dps")) if spray else 0.0
        total = c.at(row, recast) + sprays * n * land + c.fill_dps * max(0.0, 1 - recast / cast)
        c.note("limit", f"{allowed:g} volcanoes for {lasts:.0f} s", recast, "Volcano limit and duration", f"{n:g} under the boss: one cast per {1 / recast:.1f} s x {c.per_use(row):,.0f}")
        c.note("boost", "volcanoes keep spraying", n * land, "each volcano sprays molten projectiles twice a second; PoB2 shows one volcano",
               f"{sprays:,.0f} x {n:g} volcanoes" + (f" x {land:.2f} of {shots:g} projectiles" if land > 1 else ", one projectile of each spray hits a lone boss"))
        if any(re.search(r"volcano.*(damage|hit).*final_per_(additional_)?stage", k) for k in stats):
            c.assumptions.append("Holding the cast longer makes only the first eruption stronger; quick casts are assumed.")
        c.rate = recast
        others.append(f"keep {n:g} volcanoes under the boss" + (f" and {c.meanwhile()} in between" if c.fill_dps else ""))

    if "winter_fusillade_maximum_number_of_stages" in stats:
        cast_s, lasts = 1 / cast, life or 1.3
        c.rate = 1 / (cast_s + lasts)
        total = c.at(row, c.rate) + c.fill_dps * lasts / (cast_s + lasts)
        c.note("limit", "one shard at a time", c.rate, "grows each time you recast this spell. After a short duration, the Shard launches",
               f"casting again only widens the same shard, which lands once: {c.per_use(row):,.0f} per ({cast_s:.2f} s cast + {lasts:.2f} s until it launches) = {c.at(row, c.rate):,.0f}; PoB2 counts a full hit per cast")
        others.append(f"one cast, then {c.meanwhile()} until the shard has landed")

    count = _num(row.get("projectiles")) or _num(stats.get("base_number_of_projectiles"))
    if (land := c.hits_together(index, count)) > 1:
        c.note("boost", "projectiles on one enemy", land, "The projectiles of one use can hit the same enemy", f"max(1, {count:g} projectiles x share) = {land:.2f} hits per use; PoB2 counts one")
        total *= land
    # "Projectiles fired at the same time can Hit the same target no more than once per second": later hits need the boss to be found again.
    gap = _num(stats.get("spark_min_time_between_target_clearing_ms")) / 1000
    if gap and life and count > 1:
        later = min(count, math.ceil(life / gap)) - 1
        hits = 1 + later * c.guess("later_hits_land") if later > 0 else 1
        if hits > 1:
            c.note("boost", "later projectiles of the same cast", hits, "Projectiles fired at the same time can Hit the same target no more than once per second", f"1 + {later:g} x share = {hits:.2f} hits per cast; PoB2 counts one")
        total *= hits

    if c.name == "Whirling Assault" and (spins := c.guess("spin_hits")) > 1:
        total = c.at(row, uses) + (spins - 1) * c.per_use(row) * uses

    if stage := _num(stats.get("twister_damage_+%_final_per_whirling_slash_stage")):
        gap = _num(stats.get("twister_hit_interval_ms")) / 1000 or 1.0
        hits = 1 + max(0, math.ceil((life or 3.0) / gap) - 1) * c.guess("later_hits_land")
        hit, line = _num(row.get("average_damage")), "Twisters fired at the same time can Hit the same target no more than once per second"
        if c.k != "low":
            total = hit * cast * hits
            c.note("boost", "hits per throw", hits, line, f"{hit:,.0f} x {cast:.2f} throws/s x {hits:g} = {total:,.0f}; PoB2 counts one hit per second however often you throw")
        whirl = c.skill("Whirling Slash", "Whirlwind Lance")
        if whirl:
            swings = 3
            period = swings * c.use_time(whirl) + 1 / cast
            staged = hit * (1 + stage / 100 * swings) * hits / period
            c.note("boost" if staged > total else "limit", "whirlwind stages", 1 + stage / 100 * swings, "Consumes Whirlwinds to deal 80% more damage per Whirlwind stage, 3 stages at most",
                   f"{hit:,.0f} x {1 + stage / 100 * swings:.1f} x {hits:g} once per {period:.1f} s ({swings} {whirl['name']} and one throw) = {staged:,.0f}, against {total:,.0f} without them")
            if staged > total:
                total = staged
                others.append(f"three {whirl['name']} first")
        else:
            c.note("limit", "no whirlwind to consume", 0.0, "If a twister touches a Whirlwind from your other skills, it Consumes the Whirlwind", "add Whirling Slash or Whirlwind Lance for up to x3.4 per throw")

    # Fissures that other slams set off again.
    after = c.stats.get("active_skill_aftershock_damage_+%_final") if "volcanic_fissure_base_maximum_number_of_fissures" in stats else None
    if after is not None:
        slam = next((f for f in c.buttons if not f.get("is_main") and "Slam" in (f.get("types") or [])), None)
        slam_row = c.row_of(slam) if slam else None
        if slam and slam_row:
            n = min(c.guess("overlap"), _num(stats["volcanic_fissure_base_maximum_number_of_fissures"]))
            lasts, pace = life or 10.0, min(c.guess("fissure_echoes_per_s"), c.speed(slam_row))
            place = n / lasts
            time = min(1.0, place / uses)
            echo = c.per_use(row) * (1 + after / 100) * n * pace
            mixed = c.at(row, place) + (1 - time) * (echo + _num(slam_row.get("combined_dps")))
            c.note("boost", "other slams set the fissures off", echo, "Using a different Slam on a Molten Fissure creates a spreading Aftershock",
                   f"{n:g} fissures replaced every {lasts:.0f} s take {time:.0%} of the time; the rest: {c.per_use(row):,.0f} x {1 + after / 100:.2f} x {n:g} x {pace:.2f} slams/s = {echo:,.0f} + {_num(slam_row.get('combined_dps')):,.0f}")
            if mixed > total:
                total = mixed
                others.append(f"then slam them with {slam['name']}")
        elif slam:
            c.assumptions.append(f"{slam['name']} can set the fissures off again, but it was not measured, so its Aftershocks are not counted.")
        else:
            c.note("limit", "no second slam", 0.0, "Using a different Slam on a Molten Fissure creates a spreading Aftershock", "no other Slam in this build, so no Aftershocks are counted")

    # The other parts of the skill.
    third = None
    exploding: float | None = None
    spin: dict[str, dict] = {}
    waves: list[tuple[str, dict, str, str]] = []
    for i, part in sorted(c.rows.items()):
        if i == index:
            continue
        kind, line = c.kind(i)
        full, label = _num(part.get("combined_dps")), c.label(i)
        if kind == "with":
            if full:
                land = c.guess("second_part_lands")
                add = c.extra(part, c.speed(part)) * land
                total += add
                c.note("boost", label, add, line, f"{full:,.0f} DPS x {land:.2f}, on the same use")
        elif kind == "own" and full:
            total += full
            c.note("boost", label, full, line, f"{full:,.0f} DPS kept up by using {c.name}")
        elif kind == "poisoned" and full:
            hits = [r for r in (row, c.fill) if r]
            up = max((shock_uptime(_num(r.get("poison_chance")), c.speed(r), _num(r.get("poison_duration")) or 2.0) for r in hits), default=0.0)
            total += full * up
            c.note("boost" if up else "limit", label, up, line, f"{full:,.0f} DPS x {up:.0%} of the time Poisoned" if up else "nothing in this build Poisons the target, so there is no cloud")
        elif kind == "delayed":
            most, delay = _num(stats.get("base_number_of_earthquakes_allowed")) or 1, _num(stats.get("base_skill_detonation_time")) / 1000 or 4.0
            rate, land = min(uses, most / delay), c.guess("delayed_hits_land")
            add = c.extra(part, rate) * land
            total += add
            c.note("boost", label, add, line, f"min({uses:.2f} uses/s, {most:g} patches / {delay:g} s) = {rate:.2f}/s; {c.times(part, rate, 'per second')}, x {land:.2f} that land = {add:,.0f}")
        elif kind == "primed":
            rate = min(uses, c.stuns() / PRIMED_UNIQUE)
            add = c.extra(part, rate)
            total += add
            c.note("limit", label, rate, f"{line}; a Unique enemy is Primed at 70%", f"{c.times(part, rate, 'Heavy Stuns/s')} = {add:,.0f}")
        elif kind == "perfect":
            land = c.guess("perfect_release")
            total = total * (1 - land) + full * land
            c.note("boost", label, land, line, f"{full:,.0f} DPS on {land:.0%} of releases, {base:,.0f} on the rest; PoB2 counts the draw time")
            others.append("release with Perfect Timing")
        elif kind == "perfect_extra":
            land = c.guess("perfect_release")
            exploding = c.extra(part, uses * land)
            total += exploding
            c.note("boost", label, exploding, line, f"{c.times(part, uses * land, 'releases/s with Perfect Timing')} = {exploding:,.0f}, on top of the plain hit")
            others.append("release with Perfect Timing")
        elif kind == "freeze":
            rate = min(uses, c.freezes() * FREEZE_USES)
            # "Consuming Freeze enhances the explosion": it takes the place of the explosion, and the plain hit stays.
            add = max(0.0, c.extra(part, rate) - (exploding if exploding is not None else total) * rate / uses)
            total += add
            c.note("limit", label, rate, f"{line}; a Unique enemy's Freeze can be consumed {FREEZE_USES} times", f"{c.times(part, rate, 'uses/s')}, instead of the plain {'explosion' if exploding is not None else 'part'} = +{add:,.0f}")
        elif kind == "parried":
            blade = c.name in ("Bloodied Blade", "Gladiator's Prowess")
            # "expending a Frenzy Charge to use this Skill causes the explosion from every target Hit"
            rate, source = c.charge_income("frenzy", uses) if blade else (0.0, "")
            parry = c.skill("Parry")
            if parry and not c.parried:
                hits = c.guess("parries_per_s")
                c.press(parry, hits)
                rate, source = rate + hits, "Parry" + (f"; {source}" if source else "")
            elif not parry:
                source = "could not find a way to Parry in this build" + (f"; {source}" if source else "")
            rate = min(rate, uses)
            add = c.extra(part, rate)
            c.fixed += add
            c.note("limit", f"{label}: needs a Parried enemy" + (" or a Frenzy Charge" if blade else ""), rate, f"{line} ({source})", f"{c.times(part, rate, f'of {uses:.2f} uses/s')} = {add:,.0f}")
        elif kind.startswith("infusion:"):
            element = kind.split(":")[1]
            if single and life:  # an infused storm replaces the only storm for as long as it lasts
                rate, source = c.infusion_income(element, 1 / life)
                add = max(0.0, full - base) * rate * life
            else:
                rate, source = c.infusion_income(element, uses)
                plain = 0 if label in ("Firebolts", "Ignited Ground") else c.at(row, rate)
                add = max(0.0, c.at(part, rate) - plain)
            c.fixed += add
            c.note("limit", f"{label} casts", rate, f"{line} ({source})", f"{rate:.2f} infused casts per second add {add:,.0f} DPS")
            if rate:
                others.append(f"pick up the {element} Infusion before {_every(uses / rate)}")
        elif kind in ("frenzy", "power"):
            most = _num(c.charges.get(f"{kind}_max")) or 3
            if c.name == "Falling Thunder":
                per, base_more = _num(c._part_stats(i).get("lightning_strike_damage_+%_final_per_power_charge")), _num(c._part_stats(i).get("lightning_strike_damage_+%_final_when_charged"))
                have = _num(c.charges.get("power"))
                income, source = c.charge_income(kind, uses * most)
                rate, scale = min(uses, income / most), (1 + per / 100 * most) / (1 + per / 100 * have) * (1 if have else 1 + base_more / 100)
                add = c.extra(part, rate) * scale
                text = f"{c.per_use(part):,.0f} x {scale:.2f} at {most:g} charges x {rate:.3f} uses/s, one projectile of the fan hits a lone boss"
            else:
                income, source = c.charge_income(kind, uses)
                rate = min(uses, income)
                replaced = next((r for j, r in c.rows.items() if c.kind(j)[0] == "with"), None) if label == "Frenzy-Charged" else None
                add = max(0.0, c.extra(part, rate) - c.at(replaced, rate))
                text = c.times(part, rate, "charged uses/s")
            c.fixed += add
            if rate:
                full_set = c.name == "Falling Thunder"
                others.append(f"use it as soon as you have {f'{most:g}' if full_set else 'a'} {kind.title()} Charge{'s' if full_set else ''}")
            c.note("limit", f"{label}: {kind.title()} Charges", rate, f"{line} ({source})", f"{text} = {add:,.0f}")
        elif kind == "rage":
            gain = c.rage_income()
            rate = min(uses, gain / 10)
            if not gain and c.k == "high":
                rate = uses * c.guess("unpriced_part")
            elif not gain:
                c.guess("unpriced_part")
            total += max(0.0, c.at(part, rate) - c.at(row, rate))
            c.note("limit" if rate < uses else "boost", label, rate, f"{line}: 10 Rage each", f"{gain:.1f} Rage/s / 10 = {rate:.2f} of {uses:.2f} slams per second" if gain else "could not find a source of Rage on Hit on this skill")
        elif kind == "third":
            third = part if c.speed(part) else None
        elif kind == "vines":
            # A vine stays for its duration and at most `n` are attached: the pace is theirs, not the cast speed's.
            n = _num(c._part_stats(i).get("entangle_vines_maximum_number_of_vines_allowed")) or 1
            each = _num(c._part_stats(i).get("entangle_vine_duration_ms")) / 1000 or 1.0
            held = n if c.k != "low" else 1
            add = _num(part.get("average_damage")) * held / each
            total += add
            c.guessed.add("vines")
            c.assumptions.append(f"Each vine is assumed to deal its damage once per attachment, and to be replaced as soon as it ends ({each:g} s).")
            c.note("boost", label, held, f"{line}; can attach up to {n:g} Vines to each enemy", f"{_num(part.get('average_damage')):,.0f} x {held:g} vines / {each:g} s = {add:,.0f}, whatever the cast speed")
        elif kind == "drill":
            share = c.guess("drill_share")
            mixed = (1 - share) * base + share * full
            total = mixed if c.k == "low" else max(base, mixed)
            c.note("limit", label, share, line, f"{1 - share:.0%} of the time {base:,.0f}, {share:.0%} of it {full:,.0f}" + ("" if total != base else f": less than {base:,.0f}, so only the stabs are counted"))
        elif kind == "spin":
            spin[label] = part
        elif kind.startswith("stance:"):
            waves.append((kind.split(":")[1], part, label, line))
        elif kind == "detonator":
            det = next((f for f in c.buttons if "Detonator" in (f.get("types") or []) and not f.get("is_main")), None)
            if det:
                step = c.use_time(det) or 1
                rate = uses / (1 + uses * step) if not _num(row.get("cooldown")) else min(uses, 1 / (step + 1 / cast))
                if wait := _num(det.get("cooldown")):
                    rate = min(rate, 1 / wait)
                mixed = total * (rate / uses) + c.extra(part, rate)
                c.note("boost" if mixed > total else "limit", label, rate, f"{line}: {det['name']}", f"{c.times(part, rate, 'clouds set off per second')}, the arrow or grenade then lands {rate:.2f} instead of {uses:.2f} times per second = {mixed:,.0f}")
                if mixed > total:
                    total = mixed
                    others.append(f"then {det['name']} to set the cloud off")
            else:
                share = c.guess("unpriced_part")
                add = c.extra(part, uses * share) if share else 0.0
                total += add
                c.note("limit", label, add, line, f"could not find a Detonator skill in this build. If something else sets off every cloud: +{c.extra(part, uses):,.0f} DPS, counted only in the high end")
        elif kind == "terrain":
            c.note("limit", label, 0.0, line, "not counted on a boss standing in the open")
        elif kind == "clear":
            if c.k == "clear":
                total += full
        elif kind in ("needs", "unknown") and full:
            share = c.guess("unpriced_part")
            add = c.extra(part, c.speed(part)) * share
            total += add
            c.note("limit", f"{label}: not part of every use", add, line, f"the game data does not say how often it happens. On every use it would add {c.extra(part, c.speed(part)):,.0f} DPS, counted only in the high end")
    if third:
        a, b = c.per_use(row), c.per_use(third)
        ta, tb = 1 / uses, 1 / c.speed(third)
        repeat = 2 if any("repeat_last_step_of_combo_attack" in k for k in c.sup) else 1
        period = 2 * ta + repeat * tb
        total = c.at(row, 2 / period) + c.extra(third, repeat / period)
        c.note("boost" if total > base else "limit", "three-hit combo", repeat, "Using this Attack three times in quick succession causes a final strike that is slower and more powerful",
               f"(2 x {a:,.0f} + {repeat} x {b:,.0f}) / (2 x {ta:.2f} + {repeat} x {tb:.2f} s) = {total:,.0f}")
    if spin or waves:
        total = _stances(c, row, total, spin, waves, others)

    if c.name == "Blade Vortex":
        source = c.skill("Ethereal Knives", "Bonestorm", "Cluster Trap")
        up = c.guess("blades_up") if source else 0.0
        blades = max((_num(r.get("combined_dps")) for i, r in c.rows.items() if i > 1), default=0)
        total = (base + blades) * up
        c.note("limit", "Impales to extract", up, "Channel to periodically Extract Impales from targets", f"{source['name']} first, then ({base:,.0f} + {blades:,.0f}) for {up:.0%} of the time" if source else "could not find a skill in this build that Impales, so there are no blades")
        if source:
            total += c.fill_dps * (1 - up)
            others.append(f"start each round with {source['name']} to Impale" + (f", and {c.meanwhile()} while no blades are up" if c.fill_dps else ""))
        else:
            c.needs, total = "Impales on the enemy", 0.0
    if c.name == "Shield Wall":
        walls = _num(stats.get("base_number_of_shield_walls_allowed")) or 2
        helper = next((f for f in c.buttons if not f.get("is_main") and (set(f.get("types") or []) & {"Slam", "Warcry"} or f.get("base_name") == "Shield Charge")), None)
        more = _num(stats.get("shield_wall_damage_+%_final_when_slammed"))
        step = (c.use_time(helper) if helper else 1.0) or 0.8
        slam = 1 + more / 100 if helper and "Slam" in (helper.get("types") or []) else 1.0
        period = walls / uses + step
        shattered = c.at(row, walls / period) * slam
        if helper:
            total = shattered
            c.note("limit", "walls need a second button", period, "Slams, Warcries, and Shield Charge will instantly shatter them all; 2 walls allowed", f"{walls:g} walls x {c.per_use(row):,.0f} x {slam:g} / ({walls:g} x {1 / uses:.2f} s + {step:.2f} s) = {total:,.0f}")
            if slam > 1:
                c.note("boost", "slammed walls", slam, "A wall that a Slam shatters explodes for 100% more damage; not in PoB2's number", f"x{slam:g}")
            others.append(f"two walls, then {helper['name']}")
        else:
            total = shattered if c.k == "high" else 0.0
            c.needs = "a Slam, a Warcry or Shield Charge"
            c.guessed.add("walls")
            c.note("limit", "nothing shatters the walls", 0.0, "Slams, Warcries, and Shield Charge will instantly shatter them all. The segments explode when shattered", f"could not find any of them in this build. With one: about {shattered:,.0f} DPS")

    if used := _num(stats.get("flask_throw_base_charges_used")):
        boon = c.fact_with(r"skill_alchemists_boon_generate_x_charges_for_any_flask_per_minute")
        gained, sources = _num(boon[1]) / 60 if boon else 0.0, ["Alchemist's Boon"] if boon else []
        more_gained = 0.0
        for line in (str(x) for x in c.data.get("lines") or []):
            if (m := re.search(r"([\d.]+) charges per second", line, re.I)) and not re.search(r"life flask|charm|less than|while", line, re.I):
                gained += float(m.group(1))
                sources.append(line)
            elif m := re.fullmatch(r"(\d+)% increased (?:Mana )?Flask Charges gained", line.strip(), re.I):
                more_gained += int(m.group(1)) / 100
        gained *= 1 + more_gained
        fight = c.guess("fight_s")
        rate = min(uses, (FLASK_CHARGES / fight + gained) / used)
        total = total * rate / uses + c.fill_dps * (1 - rate / uses)
        c.rate = rate
        if rate < uses and c.fill_dps:
            others.append(f"as long as the flask has charges, and {c.meanwhile()} the rest of the time")
        c.note("limit", f"{used:g} flask charges per throw", rate, "Consume charges from your Mana Flask to throw a flask" + (f" ({', '.join(dict.fromkeys(sources))})" if sources else " (could not find anything in this build that gives Flask Charges on a lone boss)"),
               f"({FLASK_CHARGES:g} charges / {fight:g} s + {gained:.2f}/s) / {used:g} = {rate:.2f} throws/s of {uses:.2f}")

    # One storm or one damage over time does not need the whole time: the rest goes to another skill.
    if single and life and c.fill_dps:
        spare = max(0.0, 1 - 1 / cast / life)
        total += c.fill_dps * spare
        c.note("boost", "time left for another skill", spare, f"only one storm at a time, it lasts {life:.0f} s", f"{c.fill_name}: {c.fill_dps:,.0f} x {spare:.2f}")
        others.append(f"{c.fill_name} while the storm lasts")
    limit = _num(row.get("totem_limit"))
    # A skill with a long cooldown leaves most of the time to another one.
    wait, use = _num(c.main.get("cooldown")), min(_num(c.main.get("cast_time")) or 0.5, 1.0)
    if wait >= LONG_COOLDOWN and not limit and not c.needs and not single and (spare := 1 - (c.rate or uses) * use) > 0.5:
        total += c.fill_dps * spare
        c.note("boost" if c.fill else "limit", "waits for its cooldown", spare, f"{c.name} has a cooldown of {wait:.1f} s",
               f"{c.fill_name}: {c.fill_dps:,.0f} x {spare:.2f} of the time" if c.fill else "no other skill of this build deals damage in the meantime")
        others.append(f"use it whenever it is ready and {c.meanwhile()} in between")
    paid = any("requires_X" in k for f in c.data.get("facts") or [] if f["group"] == c.main.get("group") for k in _set_stats(f))
    if limit and not paid and c.types & {"SummonsTotem", "UsedByTotem"}:
        up = c.guess("totem_uptime")
        if waits := next((str(x) for x in c.data.get("lines") or [] if "Totems only use Skills when" in str(x)), ""):
            shots = [r for r in c.others if (f := _fact_of(c, r)) and {"Attack", "Projectile"} <= set(f.get("types") or []) and _own_button(f, c.data) and c.speed(r)]
            if not shots:
                c.needs, c.dps = "an Attack of your own that fires a Projectile", 0.0
                c.note("limit", "totems wait for your shots", 0.0, waits, "no Projectile Attack of the player was found in this build")
                c.loop = f"{c.name} only fires when you fire an Attack Projectile, and this build has no such Attack."
                return True
            c.fill = max(shots, key=lambda r: _num(r.get("combined_dps")))
            pace = min(1.0, c.speed(c.fill) / uses)
            total *= pace
            c.note("limit", "totems wait for your shots", pace, waits, f"min(1, {c.speed(c.fill):.2f} {c.fill_name} per second / {uses:.2f} totem attacks per second)")
            others.append(f"keep firing {c.fill_name}, because the totems only fire when you do")
        shown, total = total, total * limit * up + c.fill_dps
        if c.fill_dps:
            others.append(f"keep attacking with {c.fill_name} yourself")
        c.note("boost", "totems and your own attack", limit * up, f"PoB2 shows one totem; {limit:g} can stand at once" + (f" while you keep attacking with {c.fill_name}" if c.fill else ""), f"{shown:,.0f} x {limit:g} x {up:.2f} + {c.fill_dps:,.0f}")
    c.dps = total
    ready = [o for o in others if o.startswith("use it whenever")]
    c.loop = f"{c.name}: {', '.join(dict.fromkeys(others))}." if ready else f"{c.name} back to back" + (": " + ", ".join(dict.fromkeys(others)) if others else "") + "."
    if c.needs and not c.loop.startswith(c.needs):
        c.loop = f"{c.name} needs {c.needs}, and this build has none." + (f" Use {c.fill_name}." if c.fill else "")
    return True


def _stances(c: _Case, row: dict, total: float, spin: dict[str, dict], waves: list[tuple[str, dict, str, str]], others: list[str]) -> float:
    """Parts that need Ready, Blood or Sand Stance: one use of the skill that enters it, then the enhanced window.

    Only a skill that enters a stance counts (Bloodied Blade, Sand Scour, Gladiator's Prowess). Sword skills that merely
    change when used from a stance do not."""
    best = total
    if spin:
        got = c.stance("Ready")
        line = "If used from Ready Stance, instead perform a spinning slash that creates Chaining Projectiles"
        if got:
            maker, _, how = got
            body, shots = spin.get("Readied Spin"), spin.get("Projectiles")
            hits = 1 + (_num(c._part_stats(2).get("display_hits_X_additional_times_while_dual_wielding")) if c.data.get("dual_wield") else 0)
            enter, turn = c.use_time(maker), 1 / c.speed(body) if body else 1 / c.speed(row)
            first, period = _num((c.row_of(maker) or {}).get("average_damage")), enter + turn
            one = (c.at(body, 1 / period) * hits + c.at(shots, 1 / period)) * period
            cycle = (one + first) / period
            c.note("boost" if cycle > best else "limit", "spin from Ready Stance", cycle, f"{line} ({how})",
                   f"({first:,.0f} + {one:,.0f} with {hits:g} spin hits) / ({enter:.2f} s + {turn:.2f} s) = {cycle:,.0f}, against {total:,.0f} for the plain slash")
            if cycle > best:
                best = cycle
                others.append(f"{how} before every use")
        else:
            c.note("limit", "no spinning slash", 0.0, line, "no skill in this build enters Ready Stance, so every use is the plain slash")
    for which, part, label, line in waves:
        got = c.stance(which)
        if not got:
            c.note("limit", label, 0.0, line, f"no skill in this build enters {which} Stance")
            continue
        maker, per_s, how = got
        window = _num(c.stats.get("cyclone_empower_duration_ms")) / 1000 or 1 / c.speed(row)
        enter = c.use_time(maker)
        rate = min(per_s, 1 / (enter + window))
        land = c.guess("second_part_lands")
        bonus = c.at(part, rate) / rate * land if c.name == "Perforate" and rate else _num(part.get("combined_dps")) * land * window
        first = _num((c.row_of(maker) or {}).get("average_damage"))
        mixed = total * (1 - rate * enter) + rate * (bonus + first)
        c.note("boost" if mixed > total and rate else "limit", label, rate, f"{line} ({how})",
               f"{rate:.3f} stances per second x ({bonus:,.0f} in the {window:.1f} s after it + {first:,.0f}), {rate * enter:.0%} of the time spent entering = {mixed:,.0f}, against {total:,.0f}")
        if rate and mixed > best:
            best = mixed
            others.append(f"enter {which} Stance with {maker['name']} as often as you can")
    return best


def _shared(c: _Case) -> None:
    """Effects that sit on top of any loop: setup buttons, shock, Corrupted Blood and Impale."""
    row = c.base_row()
    c.press_setup()
    if c.busy > 0.005 and not c.off.get("minion") and (_num(c.dps) or not c.fixed):  # nothing else to do: no time is lost
        also = [f"{name} about every {1 / per_s:.0f} s" if per_s < 0.7 else f"{name} about {per_s:.1f} times per second" for _, name, per_s in c.pressed.values() if name not in c.loop]
        if also:
            c.loop += f" Fit in {', '.join(also[:-1]) + ' and ' + also[-1] if len(also) > 1 else also[0]}."
        c.note_busy()
        c.dps *= 1 - c.busy
    c.dps += c.fixed
    if not row or not c.own:
        return
    blood = _num(c.stats.get("inflict_%_of_damage_as_corrupted_blood_on_hit"))
    if blood:
        other = max((r for r in c.others if _num(r.get("combined_dps"))), key=lambda r: _num(r.get("combined_dps")), default=None)
        if other:
            o, m, used = _num(other["combined_dps"]), c.dps, c.guess("blood_used")
            share = o / (o + blood / 100 * m)  # just enough time on the main skill that every other hit can be doubled
            # The doubled Life Loss is the Corrupted Blood the main skill stacked, so it is the main skill's damage.
            mixed = share * m + (1 - share) * o + used * blood / 100 * share * m
            if mixed > m:
                c.note("boost", "Corrupted Blood", mixed / m, "Corrupted Blood doubles later Life Loss until used up; hits that inflict it cannot use it", f"{share:.0%} of the time {c.name}, then {other['name']} at {1 + used:.2f} x {o:,.0f}: {mixed:,.0f}")
                c.dps = mixed
                c.loop += f" Best: {c.name} to stack Corrupted Blood, then {other['name']} to use it up."
        else:
            c.note("limit", "Corrupted Blood has no use", 0.0, "Hits that inflict Corrupted Blood cannot use it", "no other damage skill was measured in this build")
    if times := _num(c.stats.get("inflict_impale_X_times_on_hit")):
        # "Hits that can inflict Impale cannot extract it": only another Attack gets the stored damage.
        size = IMPALE_SHARE * (1 + _num(c.stats.get("active_skill_impale_magnitude_+%_final")) / 100)
        stored = size * _num(row.get("average_damage")) * _num(row.get("phys_share")) * c.guess("impaled")
        if c.fill and "Attack" in c.fill_types and c.dps > 0:
            extract, pace = _num(c.fill.get("average_damage")), c.speed(c.fill)
            use = 1 / c.speed(row)
            mixed, n = max(((c.dps * use + k * (extract + stored)) / (use + k / pace), k) for k in range(1, int(times) + 1))
            c.note("boost" if mixed > c.dps else "limit", "Impale", mixed / c.dps, "Impale stores 30% of the Physical hit and the next hit of a different Attack extracts it; PoB2 leaves it out",
                   f"one {c.name}, then {n} x {c.fill_name} at {extract:,.0f} + {stored:,.0f} extracted = {mixed:,.0f}, against {c.dps:,.0f} without")
            if mixed > c.dps:
                c.dps = mixed
                c.loop += f" Best: {c.name} to Impale, then {c.fill_name} {n if n > 1 else 'once'}{' times' if n > 1 else ''} to extract the Impales, and repeat."
        else:
            c.note("limit", "Impales are never extracted", 0.0, "A hit that can inflict Impale cannot extract it", "this build has no other Attack to extract them, so they add nothing")
    taken = _num(c.enemy.get("taken_inc"))
    # A trigger gem is fed by a skill that is used all the time: its Shocks are there for the triggered spell too.
    fed = shock_uptime(_num(c.feeder.get("shock_chance")), c.speed(c.feeder)) if c.feeder else 0.0
    helped = f", with {c.feeder['name']} at {_num(c.feeder.get('shock_chance')):.1f}% x {c.speed(c.feeder):.2f} hits/s" if c.feeder and fed > 0.01 else ""
    if "Shocked" not in (c.enemy.get("conditions") or []):
        chance, hits = _num(row.get("shock_chance")), min(c.rate, c.speed(row)) or c.speed(row)
        effect = SHOCK_PERCENT * max(_num(row.get("shock_mod")) or 1, _num(c.feeder.get("shock_mod")) if c.feeder and helped else 0.0)
        up = 1 - (1 - shock_uptime(chance, hits)) * (1 - fed)
        if up > 0.01:
            factor = (1 + (taken + effect * up) / 100) / (1 + taken / 100)
            c.note("boost", "the build's own Shock", factor, "PoB2 counts Shock only when 'Is the enemy Shocked?' is on", f"{chance:.1f}% per hit x {hits:.2f} hits/s{helped} over {SHOCK_SECONDS:g} s = {up:.0%} uptime x {effect:.0f}% more damage taken")
            c.dps *= factor
    elif _num(c.enemy.get("shock")):
        chance = _num(row.get("shock_chance"))
        up = 1 - (1 - shock_uptime(chance, c.rate or c.speed(row))) * (1 - fed)
        if up < 0.99:
            on = _num(c.enemy.get("shock"))
            # Below that the main skill is not what the setting means: some other skill has to keep the Shock up.
            if c.k == "low" or up > 0.05:
                factor = (1 + (taken - on * (1 - up)) / 100) / (1 + taken / 100)
                c.note("limit", "Shock is not up all the time", up, "The configuration says the enemy is always Shocked", f"{chance:.1f}% per hit{helped} gives {up:.0%} uptime: x {factor:.2f}")
                c.dps *= factor
            else:
                c.assumptions.append("The enemy is set as Shocked but the main skill (almost) never Shocks it. Something else in the build must.")


_LOOPS: tuple[Callable[[_Case], bool], ...] = (_minions, _triggered, _finisher, _bomb, _totem, _trigger, _corpse, _channel_window, _fuel, _hex, _charge_eater, _paid, _normal)


def _solve(data: dict, stats: dict, scenario: str, moved: dict[str, str] | None = None) -> _Case:
    case = _Case(data, stats, scenario, moved)
    row = case.base_row()
    if row and "Attack" in case.types and not case.off.get("minion") and not any(_num(row.get(k)) for k in ("speed", "hit_speed", "cast_rate", *_DAMAGE)):
        case.none(f"{case.name} deals nothing here: this weapon cannot use the skill. Equip a weapon it works with.")
        return case
    for loop in _LOOPS:
        if loop(case):
            break
    if not case.no_answer:
        _shared(case)
    return case


def _better(case: _Case) -> dict[str, Any] | None:
    """The best other skill used all the time, when that deals more than the best loop with the main skill in it. It has to
    pass the same limits as a main skill. The minions of an army fight on their own whatever the player does, so they have no
    such rival."""
    if case.no_answer or case.off.get("minion"):
        return None
    best: dict[str, Any] | None = None
    for row in case.rivals:
        key = (row["group"], row["skill"])
        facts = [{**f, "is_main": (f["group"], f["skill"]) == key} for f in case.data.get("facts") or []]
        rows = [r for r in [*(case.data.get("rows") or []), *(case.data.get("others") or [])] if (r["group"], r["skill"]) == key]
        alone = _solve({**case.data, "facts": facts, "rows": rows, "others": []}, {"offense": {"combined_dps": float(rows[0].get("combined_dps") or 0)}}, case.k)
        if alone.dps > max(case.dps, best["dps"] if best else 0.0):
            best = {"skill": row["name"], "dps": round(float(alone.dps), 1)}
    return best


def _decided_by(data: dict, stats: dict, names: set[str]) -> str:
    """The one guess that opens a useless range the most, in words."""
    spread = {}
    for name in sorted(names & set(ASSUMED)):
        ends = [_solve(data, stats, "value", {name: end}).dps for end in ("low", "high")]
        spread[name] = abs(ends[1] - ends[0])
    best = max(spread, key=lambda n: spread[n], default="")
    return ASSUMED[best][3] if best and spread[best] > 0 else ""


def model(data: dict, stats: dict) -> dict[str, Any]:
    """The reachable damage from measured rows (`reach_facts`) and build stats. No PoB2 needed."""
    sheet = _num((stats.get("offense") or {}).get("combined_dps"))
    if not main_fact(data):
        return {"sheet_dps": round(sheet, 1), "reachable_boss_dps": None, "confidence": "none", "assumptions": ["This build has no main skill."]}
    cases = {k: _solve(data, stats, k) for k in SCENARIOS}
    mid = cases["value"]
    values = [cases[k].dps for k in SCENARIOS]
    if mid.no_answer or mid.dps <= 0 and sheet <= 0:
        why = mid.no_answer or f"PoB2 shows no damage for {mid.name}, so there is nothing to work out. If it carries another skill, make that one the main skill."
        return {"sheet_dps": round(sheet, 1), "reachable_boss_dps": None, "range": None, "factor": None, "limits": mid.limits, "boosts": [],
                "assumptions": list(dict.fromkeys([why, *mid.assumptions])), "confidence": "none", "loop": why}
    low, high = min(values), max(values)
    decided = _decided_by(data, stats, set().union(*(cases[k].guessed for k in SCENARIOS))) if high > USELESS_RANGE * max(low, 1.0) else ""
    others = {name: round(dps, 1) for name, dps in sorted(mid.split.items(), key=lambda e: -e[1]) if name != mid.owner and dps >= 0.05}
    own = [cases[k].split.get(mid.owner, 0.0) for k in SCENARIOS]
    if silent := [name for name in others if name not in mid.loop]:
        mid.loop += f" {', '.join(silent)} {'deals' if len(silent) == 1 else 'deal'} the rest by {'itself' if len(silent) == 1 else 'themselves'}."
    out: dict[str, Any] = {
        "sheet_dps": round(sheet, 1),
        "reachable_boss_dps": round(mid.dps, 1),
        "range": [round(low, 1), round(high, 1)],
        "main_skill": mid.owner,
        "main_skill_dps": round(mid.own, 1),
        "main_skill_range": [round(min(own), 1), round(max(own), 1)],
        "split": {mid.owner: round(mid.own, 1), **others},
        "factor": round(mid.dps / sheet, 4) if sheet > 0 else None,
        "limits": mid.limits,
        "boosts": mid.boosts,
        "assumptions": ([f"The range is too wide to be a forecast. One thing decides it: {decided}. Find that out for this build first."] if decided else [])
        + list(dict.fromkeys(mid.assumptions)) + [
            f"One boss ({(data.get('enemy') or {}).get('boss') or 'PoB2 default'}), starting with no charges, corpses or stacks.",
            ("Dodging and walking are not included, and mana only for the skill beside the totems." if any(x["factor"].startswith("mana for ") for x in mid.limits)
             else "Running out of mana, dodging and walking are not included."),
        ],
        "confidence": "estimated" if mid.guessed else "derived" if mid.limits or mid.boosts else "measured",
        "loop": mid.loop,
    }
    if decided:
        out["range_decided_by"] = decided
    if mid.needs:
        out["needs"] = mid.needs
    if better := _better(mid):
        out["better_without"] = better
    if mid.types & {"Area", "Chains", "Projectile"}:
        clear = _solve(data, stats, "clear").dps
        if clear > 0:
            out["reachable_clear"] = {"dps_per_enemy": round(clear, 1), "note": "On packs: parts that need other enemies are counted, and kills supply corpses and charges."}
    return out


def _wanted(data: dict) -> list[list[int]]:
    """The calculations to ask PoB2 for: the parts of the main skill (the plain one and the selected one first), then the filler."""
    main = main_fact(data)
    if not main:
        return []
    case = _Case(data, {}, "value")

    def order(part: dict) -> tuple[bool, bool, int]:
        return part["index"] != 1, part["index"] != main.get("stat_set") and case.kind(part["index"])[0] == "unknown", part["index"]

    again: list[list[Any]] = []
    if _unknown_monster_skill(main):
        every = main.get("minion_skills") or []
        known = [m["index"] for m in every if rate_known(m, every) and not _num(m.get("cooldown"))]
        again += [[main["group"], main["skill"], 1, False, {"minion_skill": known[0]}]] if known else []
    if _timed_form(data):
        spells = [f for f in [main, *filler_candidates(data)] if "Spell" in (f.get("types") or [])]
        again += [[f["group"], f["skill"], 1 if f is main else f["stat_set"], False, {"inDemonForm": False}] for f in spells]
    parts = [p["index"] for p in sorted(main.get("sets") or [], key=order) if case.kind(p["index"])[0] not in ("terrain", "nothing") or p["index"] == main.get("stat_set") != 1]
    room = MAX_ROWS - 2 - (case.name == "Worldcutter")
    kept = parts[:room]
    if main.get("stat_set") in parts and main["stat_set"] not in kept:
        kept[-1] = main["stat_set"]
    rows: list[list[int]] = [[main["group"], main["skill"], index] for index in kept]
    if case.name == "Worldcutter":
        rows.append([main["group"], main["skill"], 1, 3])
    others = filler_candidates(data)
    if "Triggers" in case.types and others and others[0]["group"] == main["group"] and int(others[0].get("stat_set") or 1) == 1:
        spell = others[0]  # what a trigger gem casts comes with every part of the cast
        rows += [[spell["group"], spell["skill"], p["index"]] for p in spell.get("sets") or [] if case.kind(p["index"], spell)[0] in ("with", "own")][:MAX_ROWS - len(rows) - len(others)]
        rows.insert(1, [spell["group"], spell["skill"], 1])
        others = others[1:]
    along = [[f["group"], f["skill"], part] for f in others for part in _filler_parts(f) if f["group"] != main["group"]]
    return rows + [[f["group"], f["skill"], _filler_set(f)] for f in others] + along[:MAX_FILLER_PARTS] + again[:MAX_CHANGED]


def _feeder(data: dict) -> list[list[int]]:
    """The skill whose hits give a trigger gem its Energy, when it was not measured: PoB2 names it only with the numbers."""
    rows = data.get("rows") or []
    names = {r.get("trigger_source") for r in rows} - {r["name"] for r in rows}
    found = next((f for f in data.get("facts") or [] if f.get("name") in names and not f.get("triggered")), None)
    return [[found["group"], found["skill"], int(found.get("stat_set") or 1)]] if found else []


def reach_context(client: Any, build_id: str, stats: dict | None = None) -> dict:
    """Measure what `model` needs: one free look at the skills, then at most MAX_ROWS PoB2 calculations, and one more when
    another skill than those feeds a trigger gem. The build is not changed. `stats` is accepted for callers that have them at
    hand and is not needed."""
    facts = client.call("reach_facts", build_id=build_id)
    wanted = _wanted(facts)
    data = client.call("reach_facts", build_id=build_id, measure=wanted) if wanted else facts
    if feeder := _feeder(data):
        data = {**data, "rows": [*data["rows"], *(client.call("reach_facts", build_id=build_id, measure=feeder).get("rows") or [])]}
    return {k: data.get(k) for k in ("facts", "rows", "lines", "enemy", "charges", "level", "main_group", "dual_wield")}


def reachable_damage(client: Any, build_id: str, stats: dict | None = None) -> dict[str, Any]:
    """The entry point: what the main skill of a live build session can keep up on a lone boss.

    `stats` are the build's own stats when the caller already has them. The keys:

    - sheet_dps: PoB2's combined_dps.
    - reachable_boss_dps: the best loop that uses the main skill, everything in it together, with its range. Never the
      number of another skill used alone.
    - split: {skill: dps} of that loop, the main skill first. It adds up to reachable_boss_dps. Damage a skill stores for
      another to release (Impale, Corrupted Blood) belongs to the skill that stored it.
    - main_skill_dps, main_skill_range: the main skill's own share. main_skill says whose that is: the socketed skill when a
      trigger or totem gem is selected, because the gem deals nothing itself.
    - better_without: {skill, dps} when another skill of the build used alone deals more than the whole loop.
    - needs: what the main skill lacks on a lone boss. Without it the skill deals nothing there (then the numbers are 0, or
      what an army of other minions deals), or only its plain part (Flicker Strike without Power Charges).
    - factor (reachable / sheet), limits, boosts, assumptions, loop, confidence (measured, derived, estimated or none).
    - reachable_clear, and range_decided_by when the high end of the range is more than USELESS_RANGE times the low end: show
      those words instead of the two numbers.

    With confidence "none" the numbers are None, and main_skill_dps, split and better_without are left out: neither PoB2 nor
    the game data settles the question, and `loop` says why."""
    stats = stats or client.call("get_stats", build_id=build_id)["stats"]
    return model(reach_context(client, build_id), stats)


def _needed(context: dict, stats: dict) -> list[list[int]]:
    """The calculations of a context that its result really rests on. A part or a second filler that changes nothing in any
    scenario, not even with a hundred times the damage, does not have to be measured again. A row at 0 DPS is tried as if it
    dealt what the strongest row deals, because a gem level or a weapon can bring it to life."""
    main, rows = main_fact(context) or {}, list(context.get("rows") or [])
    plain = {1, main.get("stat_set") or 1}
    top = {k: max([1.0, *(_num(r.get(k)) for r in rows)]) for k in _DAMAGE[:2]}

    def answer(some: list[dict]) -> list[Any]:
        cases = [_solve({**context, "rows": some}, stats, k) for k in SCENARIOS]
        return [({name: round(dps, 3) for name, dps in c.split.items() if dps}, c.needs, bool(c.no_answer)) for c in cases]

    kept = []
    for row in rows:
        own = (row["group"], row["skill"]) == (main.get("group"), main.get("skill"))
        rest = [r for r in rows if r is not row]
        more = [{**r, **{k: (_num(r.get(k)) or top[k]) * 100 for k in top}, **{k: _num(r.get(k)) or 1.0 for k in ("speed", "hit_speed", "cast_rate")}} if r is row else r for r in rows]
        if own and row["stat_set"] in plain and not row.get("changed") or answer(rest) != answer(more):
            kept.append([row["group"], row["skill"], row["stat_set"], *([row["stages"]] if row.get("stages") else [False] if row.get("changed") else []), *([row["changed"]] if row.get("changed") else [])])
    return kept


def remeasure(client: Any, build_id: str, context: dict, stats: dict | None = None) -> dict[str, Any]:
    """`reachable_damage` again for a build session that was changed a little (an item, a support, a passive), at a lower
    price: one call that recalculates only the skill parts and the filler the number rests on. Use it for every finalist of
    a search; `effective_factor` only makes the shortlist.

        context = reach_context(client, build_id)            # once, before the changes
        ...apply one change to the live session...
        result = remeasure(client, build_id, context)        # same keys as reachable_damage

    `context` is the one of the build before the change; it is not altered and serves any number of calls. `stats` are only
    looked at for minion and totem builds and are fetched when they are missing. When the change adds or removes a skill, everything is
    measured as in `reachable_damage`. A part or a second filler is left out only when it would change nothing even with a
    hundred times its damage (a row at 0 DPS: with a hundred times that of the strongest row), so only a change that makes
    a left-out row stronger than that could give an old number. Parts that were left out are not listed in `limits`.
    `reachable_clear` and `better_without` are only there when everything had to be measured: do not rely on them here."""
    main = main_fact(context)
    row = next((r for r in context.get("rows") or [] if main and (r["group"], r["skill"], r["stat_set"]) == (main["group"], main["skill"], main.get("stat_set") or 1) and not r.get("stages")), None)
    if not main or not row or main.get("minion") or set(main.get("types") or []) & {"Minion", "CreatesMinion", "Triggers"}:
        return reachable_damage(client, build_id, stats)

    if stats is None and set(main.get("types") or []) & {"UsedByTotem", "SummonsTotem"}:
        stats = client.call("get_stats", build_id=build_id)["stats"]  # Spirit and mana decide how many stand and what feeds them

    def as_stats(rows: list[dict]) -> dict:
        own = next((r for r in rows if (r["group"], r["skill"], r["stat_set"]) == (main["group"], main["skill"], main.get("stat_set") or 1) and not r.get("stages")), row)
        return {"offense": {"combined_dps": own.get("combined_dps"), "main_skill_name": main.get("name")}}

    def skills(data: dict) -> list[tuple]:
        return sorted((f["group"], f["skill"], str(f.get("name")), int(f.get("stat_set") or 1), bool(f.get("is_main"))) for f in data.get("facts") or [])

    wanted = _needed(context, stats or as_stats(context["rows"]))
    data = client.call("reach_facts", build_id=build_id, measure=wanted)
    def which(r: dict) -> tuple:
        return r["group"], r["skill"], r["stat_set"], r.get("stages") or None, str(sorted((r.get("changed") or {}).items()))

    fresh = {which(r): r for r in data.get("rows") or []}
    if skills(data) == skills(context) and not _feeder(data) and all(r.get("matches", True) for r in fresh.values()):
        # The rows that were left out stand in with their old values: when they matter now, measure everything.
        merged = {**data, "rows": [fresh.get(which(r), r) for r in context["rows"]]}
        now = stats or as_stats(merged["rows"])
        if all(w in wanted for w in _needed(merged, now)):
            out = model(data, now)
            for beside in ("reachable_clear", "better_without"):
                out.pop(beside, None)
            return out
    return model(reach_context(client, build_id), stats or client.call("get_stats", build_id=build_id)["stats"])


def effective_factor(stats: dict[str, Any], context: dict | None = None) -> float | None:
    """Reachable damage divided by PoB2's combined_dps. Pure Python, about a millisecond per call, and rough: use it ONLY to
    make a shortlist out of many candidates. It never sees which support or item changed, so it can put two candidates in
    the wrong order. Always measure the finalists with `remeasure` (or `reachable_damage`) and rank them by that.

    How to use it when comparing swaps of one build:

        context = reachable_damage.reach_context(client, build_id)      # once, at most MAX_ROWS calculations
        for candidate in candidates:                                    # stats PoB2 returned for each swap
            factor = effective_factor(candidate, context)
            if factor is None: ...                                      # unknown: rank this one by hand or by the sheet, and say so
            else: score = candidate["offense"]["combined_dps"] * factor
        for finalist in shortlist:                                      # apply the swap to the live session, then
            result = remeasure(client, build_id, context)               # the number to rank by

    None means "not known" and the caller must handle it; never replace it by 1.0 without saying so. It is returned without
    a context (or a `reachable_damage` result inside `stats`), for another main skill or skill part than the context was
    measured for, when the sheet shows no DPS, when the game data cannot settle how often the skill is ready, and when the
    filler skill or another part of the skill carries more than about 15% of the number: how those react to the swap cannot
    be read off the headline. Measure every candidate of such a build with `remeasure`.
    It is the factor of reachable_boss_dps, the whole loop. 0.0 is an answer: the main skill deals nothing on a lone boss
    because something is missing (a corpse, charges). All swaps then score 0; rank them by what they add for `needs`, not by
    damage.

    The context holds the skill parts, charge sources and filler of ONE build: its gear, supports and gems. The candidate's
    own attack rate, damage per use and combined_dps replace the measured ones, so a swap that only makes a cooldown,
    corpse or charge limited skill faster gains nothing, while more damage per use counts in full. Other parts of the skill
    are scaled in step with the damage per use of the headline. Take a new context after a swap that changes which
    skills the build has: adding a charge source or a Detonator changes the loop itself. Nothing is remembered between
    calls. Never multiply `reachable_boss_dps` by it."""
    off = stats.get("offense") or {}
    if context is None:
        done = stats.get("reachable_damage")
        factor = done.get("factor") if isinstance(done, dict) else None
        return None if factor is None else _num(factor)
    sheet, main = _num(off.get("combined_dps")), main_fact(context)
    if not main or sheet <= 0:
        return None
    if off.get("main_skill_name") not in (None, main.get("name"), main.get("base_name")):
        return None
    chosen = int(_num(off.get("main_skill_stat_set_index")) or main.get("stat_set") or 1)
    if chosen != int(main.get("stat_set") or 1):
        return None
    head = next((r for r in context.get("rows") or [] if (r["group"], r["skill"], r["stat_set"]) == (main["group"], main["skill"], chosen) and not r.get("stages")), None)
    if head is None:
        return None

    def ratio(new: Any, old: Any) -> float:
        return _num(new) / _num(old) if _num(new) > 0 and _num(old) > 0 else 1.0

    dps, cast, hits = ratio(sheet, head.get("combined_dps")), ratio(off.get("cast_rate"), head.get("cast_rate")), ratio(off.get("hit_speed"), head.get("hit_speed"))
    burns = ("ignite_dps", "bleed_dps")
    rows: list[dict] = []
    for r in context["rows"]:
        if off.get("minion"):
            pass
        elif (r["group"], r["skill"]) == (main["group"], main["skill"]):
            r = {**r, **{k: _num(r.get(k)) * dps for k in ("combined_dps", *burns)}, "average_damage": _num(r.get("average_damage")) * dps / hits,
                 "speed": _num(r.get("speed")) * ratio(off.get("speed"), head.get("speed")), "hit_speed": _num(r.get("hit_speed")) * hits, "cast_rate": _num(r.get("cast_rate")) * cast}
        else:
            r = {**r, **{k: _num(r.get(k)) * dps / hits for k in ("combined_dps", "average_damage", *burns)}}
        rows.append(r)
    case = _solve({**context, "rows": rows}, stats, "value")
    if case.no_answer:
        return None
    if case.dps > 0 and not off.get("minion"):
        # How much of the number moves with the headline: 1 = all of it.
        own = (main["group"], main["skill"], chosen)
        louder = [{**r, **{k: _num(r.get(k)) * 1.1 for k in ("combined_dps", "average_damage", *burns)}} if (r["group"], r["skill"], r["stat_set"]) == own else r for r in rows]
        if (_solve({**context, "rows": louder}, stats, "value").dps / case.dps - 1) / 0.1 < 0.85:
            return None
    return round(case.dps / sheet, 4)
