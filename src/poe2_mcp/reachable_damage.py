"""Damage a build can really keep up, next to the DPS PoB2 shows.

PoB2's `combined_dps` is a snapshot: the selected part of the skill, used back to back. It is too high when each use
needs something the player must first earn (a charge, a corpse, Glory, Combo, an Infusion, a Freeze), or when only one
bomb, storm or totem fits. It is too low when the build's own second hit, stage, shock or enhanced part is left out.

`reachable_damage(client, build_id, stats)` measures the parts of the main skill and at most two other skills of the
build, then works out one button loop against a lone boss that starts with no charges, corpses or stacks. The arithmetic
(`model`) is plain Python on the measured numbers, so every limit can be tested without PoB2.

What PoB2 0.28.1 already counts and this file must not add again (checked by toggling each on a live build): crossbow
reload, grenade and trap cooldowns, Snipe's draw time, one Twister hit per second, Thunderstorm's two strikes a second,
Bonestorm's release rate, two Volcano sprays a second, Exposure from a skill in the build, curses in the build, damage
per charge once "Do you use ... Charges?" is on, and shock once "Is the enemy Shocked?" is on.

For ranking code: call `reach_context(client, build_id)` once for the build being changed, then multiply every
candidate's `combined_dps` by `effective_factor(candidate_stats, context)`. See `effective_factor`.
"""
from __future__ import annotations

import math
import re
from collections import OrderedDict
from typing import Any, Callable

SCENARIOS = ("low", "value", "high")
MAX_ROWS = 6  # PoB2 calculations per call: the main skill's parts plus at most two other skills

# Guesses, used only where neither the build nor the game data gives a number. low / value / high.
ASSUMED: dict[str, tuple[float, float, float, str]] = {
    "delayed_hits_land": (0.4, 0.7, 1.0, "share of delayed ground hits the boss is still standing in"),
    "perfect_release": (0.6, 0.85, 1.0, "share of releases that hit the Perfect Timing window"),
    "second_part_lands": (0.5, 0.85, 1.0, "share of uses whose second hit also reaches the boss"),
    "extra_projectiles_land": (0.0, 0.3, 0.6, "share of the skill's projectiles that reach a lone boss"),
    "charges_per_s": (0.0, 0.0, 1 / 3, "charges gained per second from sources this check cannot see"),
    "mark_or_parry_per_s": (0.1, 0.25, 0.4, "how often a Mark is activated or a parried hit is available"),
    "corpses_per_s": (0.0, 0.0, 0.5, "corpses per second from monsters the boss summons"),
    "stuns_per_s": (0.0, 0.0, 1 / 15, "Heavy Stuns per second if the boss is much easier to stun than PoB2's Pinnacle boss"),
    "freezes_per_s": (0.0, 0.0, 1 / 12, "Freezes per second if the boss is much easier to freeze than PoB2's Pinnacle boss"),
    "minions_hitting": (0.7, 0.85, 1.0, "share of the time minions are alive and next to the boss"),
    "totem_uptime": (0.7, 0.85, 1.0, "share of the time a totem stands and hits the boss"),
    "fire_casts_per_s": (0.5, 1.0, 1.5, "Fire Spells cast per second to keep Raging Spirits coming"),
    "fight_s": (120.0, 60.0, 30.0, "length of the boss fight, which decides how far a full flask goes"),
    "mana_per_s": (60.0, 120.0, 200.0, "mana spent per second on other skills while refuelling"),
    "overlap": (1.0, 2.0, 3.0, "number of the skill's ground effects lying under the boss at once"),
    "stance_uptime": (0.0, 0.7, 0.85, "share of the time the attack is enhanced by Blood or Sand Stance"),
    "impaled": (0.5, 0.8, 1.0, "share of hits that find an Impale to extract"),
}

SHOCK_SECONDS = 8.0  # PoB2 Data/Misc.lua BaseShockDuration
SHOCK_PERCENT = 20.0  # BaseShockMagnitude
STUN_AFTER = (500.0, 16.5)  # HeavyStunThresholdModifier %, HeavyStunModifierDuration s
FREEZE_AFTER = (500.0, 14.0)  # FreezeThresholdModifier %, FreezeModifierDuration s
FREEZE_USES = 3  # keyword Freeze: consumed "2 additional times from Unique enemies"
UNIQUE_POWER = 20  # keyword Monster Power
PRIMED_UNIQUE = 0.7  # keyword Primed for Stun: "Unique at 70%"
IMPALE_SHARE = 0.3  # keyword Impale
FLASK_CHARGES = 60.0  # a full mana flask

# How each stat set (skill part) of a skill comes about. Only what a label or stat cannot tell.
# kind: with = the same use also deals it; own = damage over time kept up by the base use; clear = needs other enemies;
# spread = that share of the projectiles hits; the rest name the thing that has to be earned first.
PARTS: dict[tuple[str, str], tuple[str, str]] = {
    ("Earthquake", "Aftershock"): ("delayed", "The Jagged Ground erupts in a powerful Aftershock after its Detonation Time"),
    ("Supercharged Slam", "Aftershock"): ("with", "followed by Aftershocks dealing damage in a larger area"),
    ("Boneshatter", "Shockwave"): ("primed", "Heavy Stunning enemies creates a Shockwave"),
    ("Snipe", "Explosion"): ("perfect", "Releasing with Perfect Timing causes the arrow to explode on impact"),
    ("Snipe", "Icy Blast"): ("freeze", "Consuming Freeze enhances the explosion"),
    ("Perfect Strike", "Perfect Strike"): ("perfect", "Releasing with Perfect Timing will create a damaging wave"),
    ("Fragmentation Rounds", "Vs Frozen"): ("freeze", "Bolts that hit a Frozen enemy Consume the Freeze and cause an explosion"),
    ("Plasma Blast", "Explosion"): ("terrain", "explode upon hitting terrain"),
    ("Glacial Lance", "Explosion"): ("frenzy", "Consumes a Frenzy Charge if possible to cause the glacial fragments created by the first Projectile to explode outwards"),
    ("Lightning Spear", "Lightning Bolts"): ("clear", "firing secondary lightning bolt Projectiles at multiple other enemies"),
    ("Falling Thunder", "Projectile"): ("power", "Consumes your Power Charges to fire Lightning Projectiles forwards"),
    ("Lightning Arrow", "Beam"): ("clear", "fire Chaining Lightning beams at nearby enemies"),
    ("Galvanic Rounds", "Beam"): ("clear", "emit Chaining Lightning beams when they Hit enemies"),
    ("Ice Shot", "Shards"): ("clear", "sprays a cone of ice shards when it hits a target"),
    ("Tornado Shot", "Tornado"): ("own", "whips up a Tornado where it lands, dealing Physical damage over time"),
    ("Firestorm", "Ice Bolts"): ("infusion:Cold", "active_skill_consumes_a_cold_infusion"),
    ("Firestorm", "Lightning Bolts"): ("infusion:Lightning", "active_skill_consumes_a_lightning_infusion"),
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
    ("Charged Slash", "Readied Spin"): ("stance", "If used from Ready Stance, instead perform a spinning slash"),
    ("Charged Slash", "Projectiles"): ("stance", "a spinning slash that creates Chaining Projectiles"),
    ("Perforate", "Drill"): ("drill", "The Final Strike in the sequence drills forward, causing rapid additional Hits"),
    ("Perforate", "Blood Waves"): ("stance", "release a Blood Nova if you are in Blood Stance"),
    ("Perforate", "Sand Disks"): ("other_stance", "or Sand Disks if you are in Sand Stance"),
    ("Cyclone", "Blood-Enhanced"): ("stance", "Using this Skill from Blood or Sand Stances causes blood waves or sand disks to fly out"),
    ("Cyclone", "Sand-Enhanced"): ("other_stance", "Using this Skill from Blood or Sand Stances causes blood waves or sand disks to fly out"),
    ("Worldcutter", "Blood-Enhanced"): ("own", "Using this Skill from Blood or Sand Stances creates Blood Ground"),
    ("Worldcutter", "Sand-Enhanced"): ("other_stance", "a damaging wall of wind"),
    ("Blade Vortex", "Blades"): ("impales", "Extract Impales from targets in a large radius around you, creating blades"),
    ("Blade Vortex", "Enhanced Blades"): ("impales", "Extract Impales from targets in a large radius around you, creating blades"),
    ("Ethereal Knives", "Stealth"): ("nothing", "The spectral knives do not Hit targets or deal damage"),
    ("Explosive Concoction", "Mini Flasks"): ("clear", "Additional smaller flasks are thrown at nearby Ignited Enemies"),
    ("Cluster Trap", "Projectiles"): ("with", "fires a mass of small bomb Projectiles when Triggered"),
    ("Tempest Bell", "Impact"): ("with", "The Bell damages enemies on impact"),
    ("Tempest Bell", "Shockwave"): ("bell", "can be Hit by your skills, creating a damaging shockwave"),
}
# What a label says by itself, for every skill not listed above.
_LABELS: tuple[tuple[str, str], ...] = (
    (r"^(Fire|Cold|Lightning)-Infused$", "infusion"), (r"^Frenzy-Charged$", "frenzy"), (r"^(Vs Frozen|Icy Blast)$", "freeze"),
    (r"^Perfect ", "perfect"), (r"^Gas Cloud$", "own"), (r"^(Blood|Sand)-Enhanced$", "stance"),
)
# Several projectiles of one use may hit the same enemy: the game line. Merging fragments add their damage into one hit.
SHOTGUN: dict[str, str] = {
    "Ethereal Knives": "throw a fan of daggers, multiple of which can Hit the same target",
    "Spark": "Launch a spray of sparking Projectiles that travel erratically along the ground until they hit an enemy or expire",
    "Fragmentation Rounds": "These fragments can Merge",
}

# What PoB2 leaves out and the game data gives no number for: said out loud, never added.
UNCOUNTED: dict[str, str] = {
    "Whirling Assault": "The game text says 'a series of spinning Strikes'. PoB2 counts one hit per use and the data gives no number of hits, so the real damage may be higher.",
}


def _num(value: Any) -> float:
    try:
        out = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def buildup_period(percent_per_s: float, after: tuple[float, float]) -> float:
    """Seconds between two Heavy Stuns (or Freezes) once the first has raised the enemy's threshold.

    `after` = (percent higher threshold, seconds it lasts). While it lasts the bar fills at 1 / (1 + percent / 100) speed."""
    if percent_per_s <= 0:
        return math.inf
    more, window = after
    slow = percent_per_s / (1 + more / 100)
    if slow * window >= 100:
        return 100 / slow
    return window + (100 - slow * window) / percent_per_s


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
    )


def filler_candidates(data: dict) -> list[dict]:
    """Up to two other skills worth measuring as filler: chosen skills before the weapon's default attack."""
    main = main_fact(data)
    same_group = [f for f in data.get("facts") or [] if main and f["group"] == main["group"] and not f.get("is_main")
                  and "Damage" in (f.get("types") or []) and not f.get("minion")]
    sockets = same_group if main and set(main.get("types") or []) & {"Meta", "SummonsTotem", "UsedByTotem"} else []
    buttons = [f for f in data.get("facts") or [] if _is_button(f)]
    buttons.sort(key=lambda f: (len(f.get("supports") or []) == 0, f["group"]))
    # A default attack has no supports: keep one place for it, it is what every weapon can do.
    if len(buttons) > 2:
        plain = [f for f in buttons if not f.get("supports")]
        buttons = [buttons[0], plain[0] if plain and plain[0] is not buttons[0] else buttons[1]]
    return (sockets[:1] + buttons)[:2]


class _Case:
    """One scenario (low, value or high) of one build. Collects the sum and the sentences that explain it."""

    def __init__(self, data: dict, stats: dict, scenario: str) -> None:
        self.data, self.k, self.main = data, scenario, main_fact(data) or {}
        self.off = stats.get("offense") or {}
        self.sheet = _num(self.off.get("combined_dps"))
        self.name = self.main.get("base_name") or self.main.get("name") or self.off.get("main_skill_name") or "the main skill"
        self.stats = _set_stats(self.main)
        self.sup = _support_stats(self.main)
        self.types = set(self.main.get("types") or [])
        self.enemy = data.get("enemy") or {}
        self.charges = data.get("charges") or {}
        key = (self.main.get("group"), self.main.get("skill"))
        rows = [r for r in data.get("rows") or [] if r.get("matches", True)]
        self.rows = {int(r["stat_set"]): r for r in rows if (r["group"], r["skill"]) == key and not r.get("stages")}
        self.staged = {(int(r["stat_set"]), int(r["stages"])): r for r in rows if (r["group"], r["skill"]) == key and r.get("stages")}
        self.others = [r for r in rows + (data.get("others") or []) if (r["group"], r["skill"]) != key]
        self.limits: list[dict] = []
        self.boosts: list[dict] = []
        self.assumptions: list[str] = []
        self.guessed: set[str] = set()
        self.loop = ""
        self.dps = 0.0
        self.rate = 0.0  # uses of the main skill per second in the loop
        self.busy = 0.0  # share of the time spent on setup buttons
        self.unknown = False
        by_id = {(f["group"], f["skill"]): f for f in data.get("facts") or []}
        plain = [r for r in self.others if (f := by_id.get((r["group"], r["skill"]))) and _is_button(f) and _num(r.get("speed")) > 0]
        self.fill = max(plain, key=lambda r: _num(r.get("combined_dps")), default=None)

    # -- small helpers -------------------------------------------------------------------------------------------
    def guess(self, name: str) -> float:
        low, value, high, why = ASSUMED[name]
        self.guessed.add(name)
        text = f"Assumed {why}: {value:.3g} (range {low:.3g} to {high:.3g})."
        if text not in self.assumptions:
            self.assumptions.append(text)
        return {"low": low, "value": value, "high": high, "clear": high}[self.k]

    def note(self, kind: str, factor: str, value: Any, source: str, math_text: str) -> None:
        entry = {"factor": factor, "value": round(value, 3) if isinstance(value, float) else value, "source": source, "arithmetic": math_text}
        (self.limits if kind == "limit" else self.boosts).append(entry)

    def speed(self, row: dict) -> float:
        return _num(row.get("hit_speed")) or _num(row.get("speed")) or _num(row.get("cast_rate"))

    def per_use(self, row: dict) -> float:
        """Damage of one use with its ailments: what PoB2's DPS divides out to at the rate it used."""
        rate = self.speed(row)
        return _num(row.get("combined_dps")) / rate if rate else _num(row.get("average_damage"))

    @property
    def fill_dps(self) -> float:
        return _num((self.fill or {}).get("combined_dps"))

    @property
    def fill_name(self) -> str:
        return str((self.fill or {}).get("name") or "another skill (this build has none that PoB2 can measure)")

    def fact_with(self, stat: str) -> tuple[dict, float] | None:
        for fact in self.data.get("facts") or []:
            for key, value in _set_stats(fact).items():
                if re.fullmatch(stat, key):
                    return fact, value
            for key, (value, name) in _support_stats(fact).items():
                if re.fullmatch(stat, key):
                    return {**fact, "name": name}, value
        return None

    def skill(self, *names: str) -> dict | None:
        return next((f for f in self.data.get("facts") or [] if f.get("base_name") in names or f.get("name") in names), None)

    def seconds(self, fact: dict, stat: str = "base_skill_effect_duration") -> float:
        return _num(_set_stats(fact).get(stat)) / 1000 * (_num(fact.get("duration_mod")) or 1)

    def button(self, fact: dict, per_s: float) -> None:
        """Pressing another skill `per_s` times a second takes its use time away from the main skill."""
        if not fact.get("is_main") and per_s > 0:
            self.busy = min(0.9, self.busy + per_s * (_num(fact.get("cast_time")) or 0))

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

    def charge_income(self, kind: str, swapped: bool = False) -> tuple[float, str]:
        """Charges of one kind per second on a lone boss that does not die, and where they come from."""
        found: list[tuple[float, str]] = []
        for fact in self.data.get("facts") or []:
            stats, name = {**{k: v[0] for k, v in _support_stats(fact).items()}, **_set_stats(fact)}, fact.get("base_name") or fact.get("name")
            if kind == "frenzy":
                wait = _num(stats.get("skill_combat_frenzy_x_ms_cooldown")) / 1000
                if wait:
                    per_s = min(1 / wait, max(self.freezes(), 0.0))
                    found.append((per_s, f"Combat Frenzy (on Freeze, Electrocute or Pin, at most one per {wait:g} s)"))
                if (n := _num(stats.get("consume_parry_debuff_on_hit_to_gain_X_frenzy_charges"))) and self.skill("Parry"):
                    per_s = self.guess("mark_or_parry_per_s")
                    self.button(fact, per_s)
                    found.append((n * per_s, f"Parry, then {name}"))
                if name == "Sniper's Mark":
                    per_s = self.guess("mark_or_parry_per_s") / 2
                    self.button(fact, per_s)
                    found.append((per_s, "Sniper's Mark activated by a critical hit"))
            if kind == "power":
                if name == "Siphoning Strike" and (row := self.base_row()):
                    up = shock_uptime(_num(row.get("shock_chance")), self.speed(row))
                    per_s = min(1.0, up * 0.5)
                    self.button(fact, per_s)
                    if per_s:
                        found.append((per_s, "Siphoning Strike on a Shocked enemy"))
                if (wait := _num(stats.get("supported_offerings_grant_you_a_powercharge_every_x_ms"))):
                    found.append((1000 / wait, "Guatelitzi's Ablation"))
            if kind == "endurance" and (n := _num(stats.get("skill_grant_X_endurance_charges_against_unique_monsters"))):
                found.append((n * self.stuns(), f"{name} on a Heavy Stun"))
        for line in self.data.get("lines") or []:
            if m := re.search(rf"(?:(\d+)% chance to )?gain an? {kind} Charge (?:on|when you) (.+)", line, re.I):
                chance, event, row = _num(m.group(1) or 100) / 100, m.group(2).lower(), self.base_row() or self.fill
                per_s = None
                if "stun" in event:
                    per_s = self.stuns()
                elif re.match(r"(critical hit|critically hit|hit)", event) and row:
                    per_s = self.speed(row) * (_num(row.get("crit_chance")) / 100 if "crit" in event else 1)
                elif "infusion" in event:
                    per_s = sum(self.infusion_income(e)[0] for e in ("Fire", "Cold", "Lightning"))
                if per_s:
                    found.append((per_s * chance, line))
        for line in self.data.get("lines") or []:
            m = re.fullmatch(r"Gain (Power|Frenzy|Endurance) Charges instead of (Power|Frenzy|Endurance) Charges", line.strip(), re.I)
            if m and m.group(1).lower() == kind and not swapped:
                per_s, source = self.charge_income(m.group(2).lower(), swapped=True)
                found.append((per_s, f"{source} ({line.strip()})"))
            elif m and m.group(2).lower() == kind and not swapped:
                return 0.0, line.strip()
        extra = sum(int(m.group(1)) for line in self.data.get("lines") or []
                    if (m := re.search(rf"(\d+)% chance when you gain an? {kind} Charge to gain an additional", line, re.I))) / 100
        saved = min(0.9, sum(v for k, (v, _) in self.sup.items() if k == "charge_skip_consume_chance_%") / 100)
        if any(rate > 0 for rate, _ in found):
            text = " + ".join(text for rate, text in found if rate > 0)
            if extra:
                text += f"; +{extra:.0%} additional charges"
            if saved:
                text += f"; {saved:.0%} of uses keep their charges"
            return sum(rate for rate, _ in found) * (1 + extra) / (1 - saved), text
        return self.guess("charges_per_s") / (1 - saved), f"no {kind.title()} Charge source found in this build"

    def infusion_income(self, element: str) -> tuple[float, str]:
        makers = {"Lightning": ("Orb of Storms",), "Cold": ("Frost Bomb",), "Fire": ("Living Bomb",)}[element]
        if fact := self.skill(*makers):
            if element == "Fire":
                rate = 1 / self._bomb_period(fact)[0]
            else:
                life = self.seconds(fact) if element == "Lightning" else _num(_set_stats(fact).get("base_skill_detonation_time")) / 1000
                rate = 1 / max(life, _num(fact.get("cooldown")), 0.5)
            self.button(fact, rate)
            return rate, f"{makers[0]} leaves one {element} Infusion each time it ends"
        if snap := self.skill("Snap"):
            rate = min(1 / max(_num(snap.get("cooldown")), 1.0), self.freezes() * FREEZE_USES if element == "Cold" else 0.125)
            if rate:
                self.button(snap, rate)
                return rate, "Snap on an enemy with an elemental ailment"
        if self.k == "clear":
            return 0.0, "none"
        return 0.0, f"no source of {element} Infusions in this build"

    def _bomb_period(self, fact: dict) -> tuple[float, float, float]:
        """Seconds between two explosions of a one-per-enemy bomb, the damage that sets it off and what deals it."""
        stats = _set_stats(fact)
        need = _num(stats.get("living_bomb_damage_threshold_%_of_ailment_threshold")) / 100 * _num(self.enemy.get("ailment_threshold"))
        if self.k == "clear":
            need /= 20
        cast = 1 / (_num((self.rows.get(1) or {}).get("cast_rate")) or 1.5) if fact.get("is_main") else _num(fact.get("cast_time")) or 0.6
        dealing = self.fill_dps if fact.get("is_main") else _num((self.base_row() or {}).get("combined_dps"))
        life = self.seconds(fact) or 15.0
        return cast + (min(life, need / dealing) if dealing > 0 else life), need, dealing

    # -- parts ---------------------------------------------------------------------------------------------------
    def kind(self, index: int) -> tuple[str, str]:
        label = next((str(p.get("label") or "") for p in self.main.get("sets") or [] if p["index"] == index), "")
        if row := PARTS.get((self.name, label)):
            return row
        for pattern, kind in _LABELS:
            if m := re.search(pattern, label):
                return (f"infusion:{m.group(1)}" if kind == "infusion" else kind), f'PoB2 part "{label}"'
        if index > 1 and label == "Explosion" and any(p.get("label") == "Gas Cloud" for p in self.main.get("sets") or []):
            return "detonator", "The cloud will explode if hit by a Detonator Skill"
        return ("base" if index == 1 else "unknown"), f'PoB2 part "{label}"'

    def label(self, index: int) -> str:
        return next((str(p.get("label") or "") for p in self.main.get("sets") or [] if p["index"] == index), "") or self.name

    def _part_stats(self, index: int) -> dict[str, float]:
        return _set_stats(self.main, index)

    def base_index(self) -> int:
        chosen = int(self.main.get("stat_set") or 1)
        if self.name == "Tempest Bell":
            return 1
        return chosen if chosen in self.rows and self.kind(chosen)[0] in ("base", "unknown") else (1 if 1 in self.rows else chosen)

    def base_row(self) -> dict | None:
        return self.rows.get(self.base_index())


# -- whole-skill loops: each returns True when it applied ------------------------------------------------------------
def _minions(c: _Case) -> bool:
    row = c.rows.get(1) or {}
    if not (c.off.get("minion") or c.main.get("minion") or row.get("minion_dps") is not None and c.types & {"Minion", "CreatesMinion"}):
        return False
    one = _num((c.off.get("minion") or {}).get("dps_each")) or _num(row.get("minion_dps"))
    count = _num((c.off.get("minion") or {}).get("count")) or 1
    rest = max(0.0, c.sheet - one * count)
    if limit := _num(c.stats.get("base_number_of_raging_spirits_allowed")):
        life = _num(row.get("duration")) or c.seconds(c.main)
        each = _num(c.stats.get("skill_raging_spirits_max_per_action")) or 1
        rate = c.guess("fire_casts_per_s")
        alive = min(limit, each * rate * life)
        c.note("boost" if alive > count else "limit", "spirits alive at once", alive, f"{c.name}: {limit:g} allowed, {each:g} per Fire Spell, {life:.1f} s",
               f"min({limit:g}, {each:g} x {rate:g} casts/s x {life:.1f} s) = {alive:.1f} spirits x {one:,.0f} each")
        c.dps = (rest + one * alive) * c.guess("minions_hitting")
        c.loop = "Keep casting a Fire Spell about once a second. The spirits fight for you."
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
            c.note("boost", "Empowered zombies", 1 + more / 100, "Zombies created from Power Charges are Empowered (power_charged_zombie_hit_damage_+%_final)",
                   f"{empowered:.1f} zombies x {1 + more / 100:.2f}, {alive - empowered:.1f} x 1, at {one:,.0f} each")
        c.dps = (rest + one * (alive + empowered * more / 100)) * c.guess("minions_hitting")
        c.loop = "Raise a Zombie with every corpse and Power Charge you get. The rest of the army fights by itself."
        return True
    up = c.guess("minions_hitting")
    c.note("limit", "time minions really hit", up, "minions walk, die and revive", f"{c.sheet:,.0f} x {up:.2f}")
    c.dps = c.sheet * up
    c.loop = "The minions fight by themselves. Keep curses and offerings up."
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
    hit = c.per_use(impact)
    use = 1 / (_num(impact.get("cast_rate")) or 1)
    speed = _num((c.fill or {}).get("speed"))
    if glory:
        halved = c.sup.get("support_glory_required_+%_final")
        glory *= 1 + (halved[0] / 100 if halved else 0)
        less = 1 + _num(c.stats.get("glory_generated_from_unique_monsters_+%_final")) / 100
        per_s, how = 0.0, []
        for event, rate in (("heavy_stun", None), ("attack_hit", speed), ("elemental_hit", speed), ("chaos_hit", speed), ("freeze", -1.0), ("ignite", 0.125)):
            share = _num(c.stats.get(f"active_skill_generates_mp_%_glory_per_{event}"))
            if not share:
                continue
            real = c.stuns() if rate is None else c.freezes() if rate == -1.0 else rate
            real = min(2.0, real)
            per_s += UNIQUE_POWER * share / 100 * less * real
            how.append(f"{UNIQUE_POWER * share / 100 * less:g} per {event.replace('_', ' ')} x {real:.3f}/s")
        ready = glory / per_s if per_s else math.inf
        need, source = f"{glory:g} Glory", f"{c.name}: active_skill_requires_X_glory = {glory:g}; a Unique enemy has {UNIQUE_POWER} Power"
        how_text = f"{glory:g} / ({' + '.join(how) or 'nothing builds it'})"
    else:
        ready = combo / speed if speed else math.inf
        need, source = f"{combo:g} Combo", f"{c.name} needs {combo:g} Combo from strikes with other skills"
        how_text = f"{combo:g} / {speed:.2f} strikes/s"
    period = ready + use
    if math.isinf(period):
        c.note("limit", need, 0.0, source, f"{how_text}: never ready, so only {c.fill_name} counts")
        c.dps = c.fill_dps
        c.loop = f"{c.fill_name}. {c.name} is never ready on this boss."
        return True
    extra = 0.0
    if waves := next((r for i, r in c.rows.items() if c.kind(i)[0] == "bell"), None):
        life, most = _num(row.get("duration")) or 6.0, _num(c.stats.get("bell_hit_limit")) or 10
        gap = (_num(_set_stats(c.main).get("bell_shockwave_cooldown_ms")) or 300) / 1000
        reach = life if c.k != "low" else min(life, period)
        hits = min(most, min(speed, 1 / gap) * reach * ready / period)
        extra = hits * _num(waves.get("average_damage"))
        c.note("boost", "bell shockwaves", hits, "Tempest Bell: at most 10 hits per bell, one shockwave per 0.3 s, lasts 6 s",
               f"min({most:g}, {min(speed, 1 / gap):.2f} hits/s x {reach:.1f} s x {ready / period:.2f}) = {hits:.1f} x {_num(waves.get('average_damage')):,.0f}")
    c.rate = 1 / period
    c.dps = (hit + extra + c.fill_dps * ready) / period
    c.note("limit", need, period, source, f"{how_text} = {ready:.1f} s + {use:.2f} s to use it. ({hit + extra:,.0f} + {c.fill_dps:,.0f} x {ready:.1f}) / {period:.1f} s")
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
    c.dps = hit * c.rate + c.fill_dps * max(0.0, 1 - c.rate * cast)
    c.note("limit", f"{allowed:g} bomb per enemy", period, "living_bomb_base_number_of_bombs_allowed, living_bomb_damage_threshold_%_of_ailment_threshold",
           f"{need:,.0f} damage sets it off: {need:,.0f} / {dealing:,.0f} DPS from {c.fill_name} + {cast:.2f} s cast = {period:.1f} s; {hit:,.0f} / {period:.1f} s"
           if dealing else f"no other damage skill sets it off, so one bomb per {period:.1f} s; {hit:,.0f} / {period:.1f} s")
    c.loop = f"Plant the bomb, attack with {c.fill_name} until it explodes, plant the next one."
    return True


def _corpse(c: _Case) -> bool:
    share = next((k for k in c.stats if k.startswith("corpse_explosion_monster_life")), None)
    row = c.base_row()
    if not share or not row or c.kind(c.base_index())[0] != "base":
        return False
    if c.skill("Sacrifice"):
        bodies = sum(_num(f.get("count")) or 1 for f in c.data.get("facts") or [] if f.get("minion") and "CreatesUndeadMinion" in (f.get("types") or []))
        per_s, source = bodies / 8.0, f"Sacrifice: {bodies:g} Reviving Minions as corpses, one revive every 8 s each"
    else:
        per_s, source = c.guess("corpses_per_s"), "no corpse source in this build; a lone boss leaves none"
    if c.k == "clear":
        per_s = max(per_s, 2.0)
    speed, hit = c.speed(row), c.per_use(row)
    c.rate = min(speed, per_s)
    c.dps = hit * c.rate + c.fill_dps * (1 - c.rate / speed)
    c.note("limit", "one corpse per use", c.rate, source, f"min({speed:.2f} casts/s, {per_s:.2f} corpses/s) = {c.rate:.2f} x {hit:,.0f}")
    c.loop = f"{c.name} whenever a corpse is there. {c.fill_name} in between."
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
    life = c.seconds(totem, "base_totem_duration") or 8.0
    kinds = ("power", "endurance") if any("power_or_endurance" in k for k in stats) else ("endurance",)
    income, source = max((c.charge_income(kind) for kind in kinds), key=lambda got: got[0])
    up = min(allowed, income / need * life)
    c.note("limit", f"{need:g} charges per totem", up, f"{name}: needs {need:g} charges, {allowed:g} allowed, {life:.0f} s", f"min({allowed:g}, {income:.2f}/s / {need:g} x {life:.0f} s) = {up:.2f} totems standing ({source})")
    if carried:
        _normal(c)
        one, skill = c.dps, c.name
    else:
        socket = next((r for r in c.others if r["group"] == c.main.get("group")), None)
        if not socket:
            c.unknown = True
            c.assumptions.append(f"No attack or spell is socketed in {name}, so there is nothing to measure.")
            c.dps = c.fill_dps
            return True
        one, skill = _num(socket.get("combined_dps")), socket["name"]
    pause = _num(stats.get("ancestral_warrior_totem_total_use_time_%_as_idle_after_animation")) / 100
    c.dps = one / (1 + pause) * up * c.guess("totem_uptime") + c.fill_dps
    if pause:
        c.note("limit", "pause between warriors", 1 / (1 + pause), "ancestral_warrior_totem_total_use_time_%_as_idle_after_animation", f"{one:,.0f} / {1 + pause:g}")
    if per_charge := _num(stats.get("spell_totem_damage_+%_final_per_power_charge_consumed")):
        c.assumptions.append(f"{per_charge:g}% more damage per Power Charge spent on the totem is not added.")
    c.rate = c.speed(c.base_row()) * up if c.base_row() else 0.0
    c.loop = f"Place {name} (with {skill}) whenever you have {need:g} charges. Use {c.fill_name} yourself."
    return True


def _trigger(c: _Case) -> bool:
    gain = _num(c.stats.get("cast_on_crit_gain_X_centienergy_per_monster_power_on_crit"))
    if c.sheet > 0 or "Triggers" not in c.types:
        return False
    socket = next((r for r in c.others if r["group"] == c.main.get("group")), None)
    fact = next((f for f in c.data.get("facts") or [] if socket and (f["group"], f["skill"]) == (socket["group"], socket["skill"])), None)
    if not socket or not gain or not c.fill or not fact:
        c.unknown = True
        c.assumptions.append(f"{c.name} deals no damage itself. " + ("PoB2 has no attack or spell measured that could fill it." if socket else "No spell is socketed in it, so there is nothing to measure."))
        c.dps = c.fill_dps
        return True
    crits = c.speed(c.fill) * _num(c.fill.get("crit_chance")) / 100
    energy = gain / 100 * UNIQUE_POWER * (1 + _num(c.stats.get("energy_generated_+%")) / 100)
    cost = 100 * (_num(fact.get("cast_time")) or 1)
    rate = crits * energy / cost
    hit = _num(socket.get("average_damage"))
    c.dps = hit * rate + c.fill_dps
    c.rate = rate
    c.note("limit", "energy per trigger", rate, f"{c.name}: {gain / 100:g} energy per Power on a critical hit; 100 energy per second of cast time",
           f"{crits:.2f} crits/s x {energy:.0f} energy / {cost:.0f} = {rate:.2f} triggers/s x {hit:,.0f}")
    c.loop = f"{c.fill_name} all the time. Critical hits trigger {socket['name']}."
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
        income, source = c.charge_income("power")
        share = min(1.0, income * (held + cooldown))
        c.dps += _num(row.get("combined_dps")) * up * more / 100 * share
        c.note("boost", "Power Charge per channel", 1 + more / 100 * share, "Consumes a Power Charge if possible to Empower the Skill, Gaining extra Lightning damage", f"+{more:g}% on {share:.0%} of channels ({source})")
    c.loop = f"Channel {c.name} for {held:.0f} s, then {c.fill_name} for {cooldown:.0f} s."
    return True


def _fuel(c: _Case) -> bool:
    row, gain = c.base_row(), _num(c.stats.get("incinerate_fuel_gain_per_mana_spent"))
    if not row or not gain:
        return False
    spend = _num((c.fill or {}).get("mana_cost")) * _num((c.fill or {}).get("speed")) or c.guess("mana_per_s")
    per_s = gain / 1000 * spend  # seconds of flame gained per second of casting something else
    up = per_s / (1 + per_s)
    c.dps = _num(row.get("combined_dps")) * up + c.fill_dps * (1 - up)
    c.note("limit", "fuel", up, f"{c.name}: {gain:g} ms of fuel per mana spent on other skills, none while channelling", f"{spend:.0f} mana/s x {gain:g} ms = {per_s:.2f} s per second, {per_s:.2f} / (1 + {per_s:.2f}) = {up:.0%} of the time")
    c.loop = f"Spend mana on {c.fill_name} to gain fuel, then channel {c.name}."
    return True


def _hex(c: _Case) -> bool:
    more, row = _num(c.stats.get("hexblast_damage_+%_final_while_curse_is_50%_expired")), c.base_row()
    if not more or not row:
        return False
    curse = next((f for f in c.data.get("facts") or [] if "AppliesCurse" in (f.get("types") or []) and "Persistent" not in (f.get("types") or [])), None)
    hit, cast = c.per_use(row), 1 / c.speed(row)
    recast = (_num(curse.get("cast_time")) if curse else 0.7) or 0.7
    life = (c.seconds(curse) if curse else 0) or 6.0
    spam = hit / (cast + recast)
    wait = max(life / 2, recast)
    ripe = (hit * (1 + more / 100) + c.fill_dps * max(0.0, wait - recast)) / (wait + cast)
    c.dps = max(spam, ripe)
    name = curse["name"] if curse else "a curse"
    c.note("limit", "one curse per cast", cast + recast, "Detonate a Curse on every enemy, removing the Curse", f"{hit:,.0f} / ({cast:.2f} s + {recast:.2f} s to curse again) = {spam:,.0f}")
    c.note("boost", "curse at least half expired", 1 + more / 100, "hexblast_damage_+%_final_while_curse_is_50%_expired; PoB2 has no mapping for it",
           f"{hit:,.0f} x {1 + more / 100:g} once per {wait:.1f} s + {cast:.2f} s, with {c.fill_name} while waiting = {ripe:,.0f}")
    c.loop = (f"Cast {name}, then {c.name} at once, and repeat." if spam >= ripe else f"Cast {name}, use {c.fill_name} until it is half over, then {c.name}.")
    if not curse:
        c.assumptions.append("No curse was found in this build. Hexblast needs one on the enemy.")
    return True


def _charge_eater(c: _Case) -> bool:
    """Skills that spend every charge at once for more strikes."""
    row = c.base_row()
    if not row:
        return False
    if per := _num(c.stats.get("flicker_strike_additional_flickers_from_power_charges")):
        kind, most, fast = "power", _num(c.charges.get("power_max")) or 3, 2.85
        speed = c.speed(row)
        have = _num(c.charges.get("power"))
        one = c.per_use(row) / ((1 + per * have) / (1 + per * have / fast) if have else 1)  # PoB2 counts them once the setting is on
        plain, use = one * speed, 1 / speed
        burst, burst_s = one * (1 + per * most), use * (1 + per * most / fast)
        line = f"{per:g} additional flickers per Power Charge at 185% more speed"
    elif per := _num(c.stats.get("eviscerate_number_of_flickers_per_frenzy_charges_consumed")):
        kind, most = "frenzy", _num(c.charges.get("frenzy_max")) or 3
        speed = c.speed(row)
        strikes = per * most
        one = _num(row.get("average_damage"))
        have = _num(c.charges.get("frenzy"))
        ramp = 1 + 0.05 * (strikes - 1) / 2
        plain, use = 0.0, 1 / speed
        burst, burst_s = one * strikes * (1 if have else ramp), strikes / speed + 0.1
        line = f"{per:g} strikes per Frenzy Charge, 5% more damage per strike, at least one charge needed"
    else:
        return False
    rest = max(plain, c.fill_dps)
    income, source = c.charge_income(kind)
    c.busy = min(0.9, c.busy)
    rate = min(1 / burst_s, income / most)
    c.dps = burst * rate + rest * max(0.0, 1 - rate * burst_s)
    c.rate = rate
    c.note("limit", f"{most:g} {kind.title()} Charges per full use", income, f"{c.name}: {line}",
           f"{income:.2f} charges/s / {most:g} = one full use of {burst:,.0f} per {1 / rate:.1f} s" + f" ({source}); {rest:,.0f} DPS in between" if rate else f"{source}; {rest:,.0f} DPS without charges")
    if rate and kind == "power" and _num(c.charges.get("power")) == 0:
        c.note("boost", "extra strikes from charges", burst / one, "PoB2 shows this skill without Power Charges", f"{1 + per * most:g} strikes in {burst_s:.2f} s")
    if not rate:
        c.loop = f"{c.fill_name if rest > plain else c.name} back to back. Nothing in this build gives the {kind.title()} Charges that {c.name} spends."
        return True
    c.loop = f"Build {most:g} {kind.title()} Charges, spend them with {c.name}, " + (f"{c.fill_name} in between." if rest > plain else "and keep using it without charges in between.")
    return True


def _normal(c: _Case) -> bool:
    """A skill used back to back: the ungated part, plus every other part at the rate the build can pay for."""
    index, row = c.base_index(), c.base_row()
    if not row:
        c.dps = c.sheet
        return True
    base, uses = _num(row.get("combined_dps")), c.speed(row)
    if index != int(c.main.get("stat_set") or 1):
        chosen = c.kind(int(c.main["stat_set"]))
        c.note("limit", f'"{c.label(int(c.main["stat_set"]))}" is not available on every use', base, chosen[1], f"counted at {base:,.0f} DPS between those uses")
    cast = _num(row.get("cast_rate")) or uses
    stats, total = c.stats, base
    c.rate = uses
    others: list[str] = []
    life = _num(row.get("duration"))
    single = any(k in stats for k in ("lightning_storm_max_number_of_storms", "firestorm_max_number_of_storms"))

    # Held skills: PoB2 shows one stage at the full swing rate.
    if (most := int(_num(stats.get("worldcutter_max_stages")) or (3 if c.name == "Worldcutter" else 0))) > 1:
        top = c.staged.get((index, most))
        hit = c.per_use(top) if top else c.per_use(row) * (1 + 1.5 * (most - 1))
        swing = 1 / uses
        period = swing * (1 + most)  # one attack time per stage, then the strike
        total = hit / period
        others.append(f"hold it for {most} stages")
        c.note("limit" if total < base else "boost", f"{most} stages per swing", most, "Channel to encase your sword with power; 150% more damage per additional stage",
               f"{hit:,.0f} / ({most} x {swing:.2f} s channel + {swing:.2f} s swing) = {total:,.0f}, against {base:,.0f} at one stage without the channel")
        c.assumptions.append("One stage is assumed to take one attack time; the game data here does not give the stage time.")
    per_stage = _num(next((v for k, v in stats.items() if re.search(r"volcano.*(damage|hit).*final_per_(additional_)?stage", k)), 0))
    if c.name == "Volcano":
        lasts = _num(row.get("duration")) or 8.0
        allowed = _num(next((v for k, v in stats.items() if re.search(r"number_of_volcano|volcano.*allowed", k)), 0)) or 3
        spray = next((r for i, r in c.rows.items() if c.kind(i)[0] == "spray"), None)
        n = min(allowed, c.guess("overlap"))
        shots = _num((spray or {}).get("projectiles")) or 5
        land = max(1.0, shots * c.guess("extra_projectiles_land"))
        recast = n / lasts
        total = c.per_use(row) * recast + _num((spray or {}).get("combined_dps")) * n * land + c.fill_dps * max(0.0, 1 - recast / cast)
        c.note("limit", f"{allowed:g} volcanoes for {lasts:.0f} s", recast, "Volcano limit and duration", f"{n:g} under the boss: one cast per {1 / recast:.1f} s x {c.per_use(row):,.0f}")
        c.note("boost", "volcanoes keep spraying", n * land, "volcano_fires_projectiles_every_x_ms = 500; PoB2 shows one projectile of one volcano",
               f"{_num((spray or {}).get('combined_dps')):,.0f} x {n:g} volcanoes x {land:.2f} of {shots:g} projectiles")
        if per_stage:
            c.assumptions.append(f"Each extra stage would add {per_stage:g}% more to the first eruption only; quick casts are assumed.")
        c.rate = recast
        others.append(f"keep {n:g} volcanoes under the boss")

    if why := SHOTGUN.get(c.name):
        count = _num(row.get("projectiles")) or _num(stats.get("base_number_of_projectiles"))
        land = max(1.0, count * c.guess("extra_projectiles_land"))
        if land > 1:
            c.note("boost", "projectiles on one enemy", land, why, f"max(1, {count:g} projectiles x share) = {land:.2f} hits per use; PoB2 counts one")
            total *= land

    stage = _num(stats.get("twister_damage_+%_final_per_whirling_slash_stage"))
    whirl = c.skill("Whirling Slash", "Whirlwind Lance")
    if stage and (whirl or c.k == "high"):
        maker = whirl or {"cast_time": 1.0, "name": "Whirling Slash"}
        swings, step = 3, (_num(maker.get("cast_time")) or 1) / max(1.0, uses if uses > 1 else cast)
        period = swings * step + 1 / cast
        lasts = _num(row.get("duration")) or 3.0
        total = _num(row.get("average_damage")) * (1 + stage / 100 * swings) * min(lasts, period) / period * c.guess("overlap")
        c.note("boost", "whirlwind stages", 1 + stage / 100 * swings, "twister_damage_+%_final_per_whirling_slash_stage, 3 stages at most",
               f"{_num(row.get('average_damage')):,.0f} per second x {1 + stage / 100 * swings:.1f} for {min(lasts, period):.1f} of every {period:.1f} s")
        others.append(f"three {maker['name']} first")
    elif stage:
        c.note("limit", "no whirlwind to consume", 0.0, "If a twister touches a Whirlwind from your other skills, it Consumes the Whirlwind", "add Whirling Slash or Whirlwind Lance for up to x3.4")

    # Fissures that other slams set off again.
    after = c.stats.get("active_skill_aftershock_damage_+%_final") if "volcanic_fissure_base_maximum_number_of_fissures" in stats else None
    if after is not None:
        slam = next((f for f in c.data.get("facts") or [] if not f.get("is_main") and "Slam" in (f.get("types") or [])), None)
        slam_row = next((r for r in c.others if slam and (r["group"], r["skill"]) == (slam["group"], slam["skill"])), None)
        if slam_row:
            n = min(c.guess("overlap"), _num(stats["volcanic_fissure_base_maximum_number_of_fissures"]))
            pace = min(2.0, c.speed(slam_row))
            echo = c.per_use(row) * (1 + after / 100) * n * pace
            total = 0.25 * base + 0.75 * (echo + _num(slam_row.get("combined_dps")))
            c.note("boost", "other slams set the fissures off", echo, "Using a different Slam on a Molten Fissure creates an Aftershock, each fissure at most once per 0.5 s",
                   f"{c.per_use(row):,.0f} x {1 + after / 100:.2f} x {n:g} fissures x {pace:.2f} slams/s = {echo:,.0f}, three quarters of the time")
            others.append(f"then slam them with {slam['name']}")
        else:
            c.note("limit", "no second slam", 0.0, "Using a different Slam on a Molten Fissure creates a spreading Aftershock", "no other Slam in this build, so no Aftershocks are counted")

    # The other parts of the skill.
    third = None
    for i, part in sorted(c.rows.items()):
        if i == index:
            continue
        kind, line = c.kind(i)
        hit, label = c.per_use(part), c.label(i)
        if kind == "with":
            if c.name == "Bonestorm" or part.get("combined_dps"):
                land = c.guess("second_part_lands")
                add = _num(part.get("combined_dps")) * land
                total += add
                c.note("boost", label, add, line, f"{_num(part.get('combined_dps')):,.0f} DPS x {land:.2f}, on the same use")
        elif kind == "own" and _num(part.get("combined_dps")):
            add = _num(part.get("combined_dps"))
            total += add
            c.note("boost", label, add, line, f"{add:,.0f} DPS kept up by using {c.name}")
        elif kind == "delayed":
            most, delay = _num(stats.get("base_number_of_earthquakes_allowed")) or 1, _num(stats.get("base_skill_detonation_time")) / 1000 or 4.0
            rate, land = min(uses, most / delay), c.guess("delayed_hits_land")
            total += hit * rate * land
            c.note("boost", label, hit * rate * land, line, f"{hit:,.0f} x min({uses:.2f} uses/s, {most:g} patches / {delay:g} s) = {rate:.2f}/s x {land:.2f} that land")
        elif kind == "primed":
            rate = min(uses, c.stuns() / PRIMED_UNIQUE)
            total += hit * rate
            c.note("limit", label, rate, f"{line}; a Unique enemy is Primed at 70%", f"{hit:,.0f} x {rate:.3f} Heavy Stuns/s = {hit * rate:,.0f}")
        elif kind == "perfect":
            land = c.guess("perfect_release")
            total = total * (1 - land) + _num(part.get("combined_dps")) * land
            c.note("boost", label, land, line, f"{_num(part.get('combined_dps')):,.0f} DPS on {land:.0%} of releases, {base:,.0f} on the rest; PoB2 counts the draw time")
            others.append("release with Perfect Timing")
        elif kind == "freeze":
            rate = min(uses, c.freezes() * FREEZE_USES)
            add = rate * max(0.0, hit - total / uses)
            total += add
            c.note("limit", label, rate, f"{line}; a Unique enemy's Freeze can be consumed {FREEZE_USES} times", f"{hit:,.0f} on {rate:.3f} uses per second")
        elif kind.startswith("infusion:"):
            rate, source = c.infusion_income(kind.split(":")[1])
            rate = min(rate, uses)
            if single and life:  # an infused storm replaces the only storm for as long as it lasts
                hit, plain = _num(part.get("combined_dps")) * life, base * life
                rate = min(rate, 1 / life)
            else:
                plain = 0 if label in ("Firebolts", "Ignited Ground") else c.per_use(row)
            add = rate * max(0.0, hit - plain)
            total += add
            c.note("limit", f"{label} casts", rate, f"{line} ({source})", f"{rate:.2f} of {uses:.2f} casts per second are infused: +{add:,.0f} DPS")
            if rate:
                others.append(f"pick up the infusion before every {max(1, round(uses / rate))}th cast")
        elif kind in ("frenzy", "power"):
            most = _num(c.charges.get(f"{kind}_max")) or 3
            income, source = c.charge_income(kind)
            if c.name == "Falling Thunder":
                per, base_more = _num(c._part_stats(i).get("lightning_strike_damage_+%_final_per_power_charge")), _num(c._part_stats(i).get("lightning_strike_damage_+%_final_when_charged"))
                have = _num(c.charges.get("power"))
                shots = _num(c._part_stats(i).get("lightning_strike_base_number_of_projectiles_per_power_charge")) or 3
                bare = hit / ((1 + per / 100 * have) * (1 + base_more / 100) if have else 1)
                land = max(1.0, shots * most * c.guess("extra_projectiles_land"))
                rate = min(uses, income / most)
                add = bare * (1 + per / 100 * most) * (1 + base_more / 100) * land * rate
                text = f"{bare:,.0f} x {(1 + per / 100 * most) * (1 + base_more / 100):.1f} at {most:g} charges x {land:.1f} projectiles x {rate:.3f} uses/s"
            else:
                rate = min(uses, income)
                add = hit * rate
                text = f"{hit:,.0f} x {rate:.2f} charged uses/s"
            total += add
            if rate:
                others.append(f"use it as soon as you have {'a' if c.name != 'Falling Thunder' else f'{most:g}'} {kind.title()} Charge{'s' if c.name == 'Falling Thunder' else ''}")
            c.note("limit", f"{label}: {kind.title()} Charges", rate, f"{line} ({source})", f"{text} = {add:,.0f}")
        elif kind == "rage":
            gain = max((v for k, (v, _) in c.sup.items() if k == "gain_x_rage_on_melee_hit"), default=0) * uses
            rate = min(uses, gain / 10)
            total += rate * (hit - c.per_use(row))
            c.note("limit" if rate < uses else "boost", label, rate, f"{line}: 10 Rage each", f"{gain:.1f} Rage/s / 10 = {rate:.2f} of {uses:.2f} slams per second")
        elif kind == "third":
            third = part
        elif kind == "vines":
            n = _num(stats.get("entangle_vines_maximum_number_of_vines_allowed")) or 1
            add = _num(part.get("combined_dps")) * (n if c.k != "low" else 1)
            total += add
            c.note("boost", label, n, f"{line}; {n:g} allowed", f"{_num(part.get('combined_dps')):,.0f} DPS x {n:g} vines")
        elif kind == "drill":
            # Three stabs, then the drill; both keep hitting the boss for the length of their own use.
            total = 0.5 * base + 0.5 * _num(part.get("combined_dps")) if c.k == "low" else max(base, 0.5 * (base + _num(part.get("combined_dps"))))
            c.note("limit", label, total, line, f"half of the time each: ({base:,.0f} + {_num(part.get('combined_dps')):,.0f}) / 2")
        elif kind == "stance":
            ready = any("ReadiedSkill" in (f.get("types") or []) for f in c.data.get("facts") or [] if not f.get("is_main"))
            up = c.guess("stance_uptime") if ready else 0.0
            if c.name == "Charged Slash":
                n = 3 if label == "Readied Spin" else max(1.0, _num(part.get("projectiles")) * c.guess("extra_projectiles_land"))
                add = hit * n * 0.5 * uses * up
                text = f"{hit:,.0f} x {n:g} hits on every other use, {up:.0%} of the time"
            elif c.name == "Perforate":
                rate = min(c.speed(part), 0.5 * uses)
                add, text = hit * rate * up, f"{hit:,.0f} once per loop ({rate:.2f}/s), {up:.0%} of the time"
            else:
                add, text = _num(part.get("combined_dps")) * up, f"{_num(part.get('combined_dps')):,.0f} DPS, {up:.0%} of the time"
            total += add
            c.note("boost" if ready else "limit", label, up, line if ready else f"{line}; no skill in this build enters that stance", text)
            if ready:
                others.append("enter Blood or Sand Stance before each window")
        elif kind == "detonator":
            det = next((f for f in c.data.get("facts") or [] if "Detonator" in (f.get("types") or [])), None)
            if det:
                step = _num(det.get("cast_time")) or 1
                rate = uses / (1 + uses * step) if not _num(row.get("cooldown")) else min(uses, 1 / (step + 1 / cast))
                total = total * (rate / uses) + hit * rate
                c.note("boost", label, rate, f"{line}: {det['name']}", f"{hit:,.0f} x {rate:.2f} clouds set off per second")
                others.append(f"then {det['name']} to set the cloud off")
            else:
                c.note("limit", label, 0.0, line, "no Detonator skill in this build, so clouds are never set off")
        elif kind == "terrain":
            c.note("limit", label, 0.0, line, "not counted on a boss standing in the open")
        elif kind == "impales":
            pass
        elif kind == "clear":
            if c.k == "clear":
                total += _num(part.get("combined_dps"))
        elif kind == "unknown":
            c.assumptions.append(f'The part "{label}" ({_num(part.get("combined_dps")):,.0f} DPS in PoB2) is not added: the game data does not say when it happens.')
    if third:
        a, b = c.per_use(row), c.per_use(third)
        ta, tb = 1 / uses, 1 / c.speed(third)
        repeat = 2 if any("repeat_last_step_of_combo_attack" in k for k in c.sup) else 1
        total = (2 * a + repeat * b) / (2 * ta + repeat * tb)
        c.note("boost" if total > base else "limit", "three-hit combo", repeat, "Using this Attack three times in quick succession causes a final strike that is slower and more powerful",
               f"(2 x {a:,.0f} + {repeat} x {b:,.0f}) / (2 x {ta:.2f} + {repeat} x {tb:.2f} s) = {total:,.0f}")

    if c.name == "Blade Vortex":
        source = c.skill("Ethereal Knives", "Bonestorm", "Cluster Trap")
        up = 0.6 if source else 0.0
        blades = max((_num(r.get("combined_dps")) for i, r in c.rows.items() if i > 1), default=0)
        total = (base + blades) * up if c.k != "low" else base * up
        c.note("limit", "Impales to extract", up, "Channel to periodically Extract Impales from targets", f"{source['name']} first, then ({base:,.0f} + {blades:,.0f}) for {up:.0%} of the time" if source else "nothing in this build Impales, so there are no blades")
        if source:
            total += c.fill_dps * (1 - up)
            others.append(f"start each round with {source['name']} to Impale")
    if c.name == "Shield Wall":
        walls = _num(stats.get("base_number_of_shield_walls_allowed")) or 2
        helper = next((f for f in c.data.get("facts") or [] if not f.get("is_main") and (set(f.get("types") or []) & {"Slam", "Warcry"} or f.get("base_name") == "Shield Charge")), None)
        step = (_num(helper.get("cast_time")) if helper else 1.0) or 0.8
        hit, more = c.per_use(row), _num(stats.get("shield_wall_damage_+%_final_when_slammed"))
        slam = 1 + more / 100 if helper and "Slam" in (helper.get("types") or []) else 1.0
        period = walls / uses + step
        total = hit * walls * slam / period
        c.note("limit", "walls need a second button", period, "Slams, Warcries and Shield Charge shatter them; 2 walls allowed", f"{walls:g} walls x {hit:,.0f} x {slam:g} / ({walls:g} x {1 / uses:.2f} s + {step:.2f} s) = {total:,.0f}")
        if slam > 1:
            c.note("boost", "slammed walls", slam, "shield_wall_damage_+%_final_when_slammed; not in PoB2's number", f"x{slam:g}")
        others.append(f"two walls, then {helper['name'] if helper else 'a Slam or Warcry (none found in this build)'}")

    used = _num(stats.get("flask_throw_base_charges_used"))
    if used:
        boon = c.fact_with(r"skill_alchemists_boon_generate_x_charges_for_any_flask_per_minute")
        gained = _num(boon[1]) / 60 if boon else 0.0
        fight = c.guess("fight_s")
        rate = min(uses, (FLASK_CHARGES / fight + gained) / used)
        total = total * rate / uses + c.fill_dps * (1 - rate / uses)
        c.rate = rate
        c.note("limit", f"{used:g} flask charges per throw", rate, "Consume charges from your Mana Flask to throw a flask", f"({FLASK_CHARGES:g} charges / {fight:g} s + {gained:.2f}/s) / {used:g} = {rate:.2f} throws/s of {uses:.2f}")

    # One storm or one damage over time does not need the whole time: the rest goes to another skill.
    if single and life and c.fill_dps:
        spare = max(0.0, 1 - 1 / cast / life)
        total += c.fill_dps * spare
        c.note("boost", "time left for another skill", spare, f"only one storm at a time, it lasts {life:.0f} s", f"{c.fill_name}: {c.fill_dps:,.0f} x {spare:.2f}")
        others.append(f"{c.fill_name} while the storm lasts")
    limit = _num(row.get("totem_limit"))
    paid = any("requires_X" in k for f in c.data.get("facts") or [] if f["group"] == c.main.get("group") for k in _set_stats(f))
    if limit and not paid and c.types & {"SummonsTotem", "UsedByTotem"}:
        up = c.guess("totem_uptime")
        shown, total = total, total * limit * up + c.fill_dps
        c.note("boost", "totems and your own attack", limit * up, f"{limit:g} totems allowed; you keep attacking with {c.fill_name}", f"{shown:,.0f} x {limit:g} x {up:.2f} + {c.fill_dps:,.0f}")
    c.dps = total
    c.loop = f"{c.name} back to back" + (": " + ", ".join(dict.fromkeys(others)) if others else "") + "."
    return True


def _shared(c: _Case) -> None:
    """Effects that sit on top of any loop: setup buttons, shock, Corrupted Blood and Impale."""
    row = c.base_row()
    for fact in c.data.get("facts") or []:
        types = set(fact.get("types") or [])
        if fact.get("is_main") or types & {"Persistent", "Triggered"} or c.stats.get("hexblast_maximum_number_of_explosions") and "AppliesCurse" in types:
            continue
        if types & {"AppliesCurse", "Offering", "Mark"} and (life := c.seconds(fact)):
            c.busy = min(0.9, c.busy + _num(fact.get("cast_time")) / life)
    if c.busy > 0.005 and not c.off.get("minion"):
        c.note("limit", "time spent on other buttons", c.busy, "curses, marks, offerings and charge or infusion skills of this build", f"x {1 - c.busy:.2f}")
        c.dps *= 1 - c.busy
    if not row:
        return
    blood = _num(c.stats.get("inflict_%_of_damage_as_corrupted_blood_on_hit"))
    if blood:
        other = max((r for r in c.others if _num(r.get("combined_dps"))), key=lambda r: _num(r.get("combined_dps")), default=None)
        if other:
            o, m = _num(other["combined_dps"]), c.dps
            share = o / (o + blood / 100 * m)  # just enough time on the main skill that every other hit is doubled
            mixed = share * m + 2 * (1 - share) * o
            if mixed > m and c.k != "low":
                c.note("boost", "Corrupted Blood", mixed / m, "Corrupted Blood doubles later Life Loss until used up; hits that inflict it cannot use it", f"{share:.0%} of the time {c.name}, then {other['name']} at 2 x {o:,.0f}: {mixed:,.0f}")
                c.dps = mixed
                c.loop = f"{c.name} to stack Corrupted Blood, then {other['name']} to use it up."
        else:
            c.note("limit", "Corrupted Blood has no use", 0.0, "Hits that inflict Corrupted Blood cannot use it", "no other damage skill was measured in this build")
    if _num(c.stats.get("inflict_impale_X_times_on_hit")) or "impale" in c.main.get("name", "").lower() or c.name == "Ethereal Knives":
        if "Attack" in c.types:
            size = IMPALE_SHARE * (1 + _num(c.stats.get("active_skill_impale_magnitude_+%_final")) / 100)
            add = size * _num(row.get("phys_share")) * c.guess("impaled")
            if add > 0.001:
                c.note("boost", "Impale", 1 + add, "Impale stores 30% of the Physical hit and the next Attack hit extracts it; PoB2 leaves it out", f"1 + {size:.2f} x {_num(row.get('phys_share')):.0%} physical x share = {1 + add:.2f}")
                c.dps *= 1 + add
        elif not any("Attack" in (f.get("types") or []) and _is_button(f) for f in c.data.get("facts") or []):
            c.note("limit", "Impales are never extracted", 0.0, "Only Attack hits extract Impales", "this build has no attack to extract them, so they add nothing")
    taken = _num(c.enemy.get("taken_inc"))
    if "Shocked" not in (c.enemy.get("conditions") or []):
        chance, hits = _num(row.get("shock_chance")), (c.rate or c.speed(row)) if c.rate and c.rate < c.speed(row) else c.speed(row)
        effect = SHOCK_PERCENT * (_num(row.get("shock_mod")) or 1)
        up = shock_uptime(chance, hits)
        if up > 0.01:
            factor = (1 + (taken + effect * up) / 100) / (1 + taken / 100)
            c.note("boost", "the build's own Shock", factor, "PoB2 counts Shock only when 'Is the enemy Shocked?' is on", f"{chance:.1f}% per hit x {hits:.2f} hits/s over {SHOCK_SECONDS:g} s = {up:.0%} uptime x {effect:.0f}% more damage taken")
            c.dps *= factor
    elif _num(c.enemy.get("shock")):
        chance = _num(row.get("shock_chance"))
        up = shock_uptime(chance, c.rate or c.speed(row))
        if up < 0.99:
            on = _num(c.enemy.get("shock"))
            if c.k == "low" or chance > 0:
                factor = (1 + (taken - on * (1 - up)) / 100) / (1 + taken / 100)
                c.note("limit", "Shock is not up all the time", up, "The configuration says the enemy is always Shocked", f"{chance:.1f}% per hit gives {up:.0%} uptime: x {factor:.2f}")
                c.dps *= factor
            else:
                c.assumptions.append("The enemy is set as Shocked but the main skill cannot Shock it. Something else in the build must.")


_LOOPS: tuple[Callable[[_Case], bool], ...] = (_minions, _finisher, _bomb, _totem, _trigger, _corpse, _channel_window, _fuel, _hex, _charge_eater, _normal)


def _solve(data: dict, stats: dict, scenario: str) -> _Case:
    case = _Case(data, stats, scenario)
    for loop in _LOOPS:
        if loop(case):
            break
    _shared(case)
    if case.name in UNCOUNTED:
        case.assumptions.append(UNCOUNTED[case.name])
        case.guessed.add("uncounted")
    return case


def model(data: dict, stats: dict) -> dict[str, Any]:
    """The reachable damage from measured rows (`reach_facts`) and build stats. No PoB2 needed."""
    sheet = _num((stats.get("offense") or {}).get("combined_dps"))
    if not main_fact(data):
        return {"sheet_dps": round(sheet, 1), "reachable_boss_dps": None, "confidence": "none", "assumptions": ["This build has no main skill."]}
    cases = {k: _solve(data, stats, k) for k in SCENARIOS}
    mid = cases["value"]
    values = [cases[k].dps for k in SCENARIOS]
    if mid.dps <= 0 and (mid.unknown or sheet <= 0):
        return {"sheet_dps": round(sheet, 1), "reachable_boss_dps": None, "range": None, "factor": None, "limits": mid.limits, "boosts": [],
                "assumptions": list(dict.fromkeys(mid.assumptions)), "confidence": "none", "loop": mid.loop}
    out: dict[str, Any] = {
        "sheet_dps": round(sheet, 1),
        "reachable_boss_dps": round(mid.dps, 1),
        "range": [round(min(values), 1), round(max(values), 1)],
        "factor": round(mid.dps / sheet, 4) if sheet > 0 else None,
        "limits": mid.limits,
        "boosts": mid.boosts,
        "assumptions": list(dict.fromkeys(mid.assumptions)) + [
            f"One boss ({(data.get('enemy') or {}).get('boss') or 'PoB2 default'}), starting with no charges, corpses or stacks.",
            "Mana, dodging and walking are not included. kept_up_dps shows the mana limit.",
        ],
        "confidence": "estimated" if mid.guessed or mid.unknown else "derived" if mid.limits or mid.boosts else "measured",
        "loop": mid.loop,
    }
    if mid.types & {"Area", "Chains", "Projectile"} and not mid.unknown:
        clear = _solve(data, stats, "clear").dps
        if clear > 0:
            out["reachable_clear"] = {"dps_per_enemy": round(clear, 1), "note": "On packs: parts that need other enemies are counted, and kills supply corpses and charges."}
    return out


def _wanted(data: dict) -> list[list[int]]:
    """The calculations to ask PoB2 for: every part of the main skill that can count, then the filler."""
    main = main_fact(data)
    if not main:
        return []
    case = _Case(data, {}, "value")
    rows = [[main["group"], main["skill"], p["index"]] for p in main.get("sets") or []
            if case.kind(p["index"])[0] not in ("terrain", "nothing", "unknown") or p["index"] == main.get("stat_set")]
    if case.name == "Worldcutter":
        rows.append([main["group"], main["skill"], 1, 3])
    rows = rows[:MAX_ROWS - 2]
    return rows + [[f["group"], f["skill"], f["stat_set"]] for f in filler_candidates(data)]


def _signature(stats: dict) -> tuple:
    off, who = stats.get("offense") or {}, stats.get("character") or {}
    gems = sorted(str(g.get("name")) for grp in stats.get("skills") or [] if grp.get("enabled", True)
                  for g in grp.get("gems") or [] if not g.get("support") and g.get("enabled", True))
    return who.get("class"), who.get("ascendancy"), who.get("level"), off.get("main_skill_name"), off.get("main_skill_stat_set_index"), tuple(gems)


_CONTEXTS: OrderedDict[tuple, dict] = OrderedDict()


def reach_context(client: Any, build_id: str, stats: dict | None = None) -> dict:
    """Measure what `model` needs: one free look at the skills, then at most MAX_ROWS PoB2 calculations. The build is not changed."""
    facts = client.call("reach_facts", build_id=build_id)
    wanted = _wanted(facts)
    data = client.call("reach_facts", build_id=build_id, measure=wanted) if wanted else facts
    data = {k: data.get(k) for k in ("facts", "rows", "lines", "enemy", "charges", "level", "main_group")}
    if stats:
        _CONTEXTS[_signature(stats)] = data
        while len(_CONTEXTS) > 16:
            _CONTEXTS.popitem(last=False)
    return data


def reachable_damage(client: Any, build_id: str, stats: dict | None = None) -> dict[str, Any]:
    """The entry point: what the main skill of a live build session can keep up on a lone boss.

    `stats` are the build's own stats when the caller already has them. Returns sheet_dps, reachable_boss_dps, range,
    factor (reachable / sheet), limits, boosts, assumptions, confidence (measured, derived, estimated or none), loop and,
    where it says something, reachable_clear."""
    stats = stats or client.call("get_stats", build_id=build_id)["stats"]
    return model(reach_context(client, build_id, stats), stats)


def effective_factor(stats: dict[str, Any], context: dict | None = None) -> float:
    """Reachable damage divided by PoB2's combined_dps, for ranking code. Pure Python, well under a millisecond per call.

    How to use it when comparing swaps of one build:

        context = reachable_damage.reach_context(client, build_id, base_stats)   # once, at most MAX_ROWS calculations
        for candidate in candidates:                                             # stats PoB2 returned for each swap
            score = candidate["offense"]["combined_dps"] * effective_factor(candidate, context)

    The context holds the skill parts, charge sources and filler of the build. The candidate's own attack rate, damage per
    use and combined_dps replace the measured ones, so a swap that only makes a cooldown, corpse or charge limited skill
    faster gains nothing, while more damage per use counts in full. Other parts of the skill and the filler skill are scaled
    in step with the damage per use of the headline, so every swap that hits harder still ranks higher; a support gem on the
    main skill is therefore flattered a little when the filler does most of the work. A build that cannot use its main skill
    on a lone boss at all is ranked by the high end of its range, because every swap would otherwise score zero. Take a new context after a swap that changes which skills the build has: adding a charge source or a
    Detonator changes the loop itself. Do NOT use it for a candidate with another main skill or part: it returns 1.0.

    Without `context` the last one measured for the same class, level, main skill and active gems is used
    (`get_build_stats` measures one). When there is none the result is 1.0, which means "unknown", not "fully reachable":
    pass a context when candidates must be compared fairly. Never multiply `reachable_boss_dps` by it."""
    off = stats.get("offense") or {}
    done = stats.get("reachable_damage")
    if isinstance(done, dict) and context is None:
        return _num(done.get("factor")) or 1.0
    context = context or _CONTEXTS.get(_signature(stats))
    sheet, main = _num(off.get("combined_dps")), main_fact(context or {})
    if not context or not main or sheet <= 0:
        return 1.0
    if off.get("main_skill_name") not in (None, main.get("name"), main.get("base_name")):
        return 1.0
    chosen = int(_num(off.get("main_skill_stat_set_index")) or main.get("stat_set") or 1)
    if chosen != int(main.get("stat_set") or 1):
        return 1.0
    head = next((r for r in context.get("rows") or [] if (r["group"], r["skill"], r["stat_set"]) == (main["group"], main["skill"], chosen) and not r.get("stages")), None)
    if head is None:
        return 1.0

    def ratio(new: Any, old: Any) -> float:
        return _num(new) / _num(old) if _num(new) > 0 and _num(old) > 0 else 1.0

    dps, cast, hits = ratio(sheet, head.get("combined_dps")), ratio(off.get("cast_rate"), head.get("cast_rate")), ratio(off.get("hit_speed"), head.get("hit_speed"))
    minion = bool(off.get("minion"))
    rows = []
    for r in context["rows"]:
        if (r["group"], r["skill"]) == (main["group"], main["skill"]) and not minion:
            r = {**r, "combined_dps": _num(r.get("combined_dps")) * dps, "average_damage": _num(r.get("average_damage")) * dps / hits,
                 "speed": _num(r.get("speed")) * ratio(off.get("speed"), head.get("speed")), "hit_speed": _num(r.get("hit_speed")) * hits, "cast_rate": _num(r.get("cast_rate")) * cast}
        elif not minion:
            r = {**r, "combined_dps": _num(r.get("combined_dps")) * dps / hits, "average_damage": _num(r.get("average_damage")) * dps / hits}
        rows.append(r)
    data = {**context, "rows": rows}
    best = _solve(data, stats, "value").dps or _solve(data, stats, "high").dps
    return round(best / sheet, 4) if best > 0 else 1.0
