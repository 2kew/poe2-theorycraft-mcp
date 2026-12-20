"""Measure a PoB2 build once, then replay bounded, seeded player policies offline."""
from __future__ import annotations

import math
from collections import Counter
from statistics import mean, median
from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

from poe2_mcp.encounter import LIFE_MARGIN, START_RESOURCE_FIELDS


class Inputs(BaseModel, extra="forbid", strict=True, allow_inf_nan=False):
    """Keep unknown fields and accidental strings out of the simulation."""


Amount = Annotated[float, Field(ge=0, le=1e15)]
Positive = Annotated[float, Field(gt=0, le=1e15)]
Interval = Annotated[float, Field(ge=0.01, le=3600)]
Probability = Annotated[float, Field(ge=0, le=1)]


class Flask(Inputs):
    capacity: Positive
    charges: Amount
    cost: Positive
    recovery: Positive
    seconds: Interval
    per_kill: Amount = 0
    per_second: Amount = 0

    @model_validator(mode="after")
    def check_pool(self):
        if max(self.charges, self.cost) > self.capacity:
            raise ValueError("Flask charges and cost cannot exceed capacity.")
        return self


class Combo(Inputs):
    """An explicit hypothesis. No implied projectile overlaps or free charges."""
    shock_chance: Probability
    shock_seconds: Interval
    builder_seconds: Interval
    builder_hit: Amount
    builder_mana_cost: Amount
    builder_life_cost: Amount
    extra_hit: Amount


class Curse(Inputs):
    action_seconds: Interval
    delay: Amount
    seconds: Interval
    mana_cost: Amount
    life_cost: Amount
    hit: Amount
    dot_dps: Amount = 0
    life_leech: Amount | None = None
    mana_leech: Amount | None = None


class RampStep(Inputs):
    """Damage of one pulse after channelling for ``seconds``, each value read from PoB2 at that channel time."""
    seconds: Annotated[float, Field(ge=0, le=60)]
    hit: Amount
    dot_dps: Amount
    curse_hit: Amount | None = None
    curse_dot_dps: Amount | None = None


class CompoundingIgnite(Inputs):
    """Ignites of one uninterrupted channel compound: the n-th application is n times the step's Ignite dps."""
    interval_seconds: Annotated[float, Field(ge=0.01, le=10)]


class Channel(Inputs):
    """A channel limited by a stored resource (Incinerate's fuel), all in seconds of channelling."""
    fuel_seconds: Amount
    max_fuel_seconds: Positive
    min_fuel_seconds: Amount
    min_channel_seconds: Amount = 0
    fuel_per_mana: Amount
    ramp: list[RampStep] = Field(min_length=1, max_length=61)
    compounding_ignite: CompoundingIgnite | None = None

    @model_validator(mode="after")
    def check_fuel(self):
        if self.fuel_seconds > self.max_fuel_seconds or self.min_fuel_seconds > self.max_fuel_seconds:
            raise ValueError("Fuel and the fuel needed to start cannot exceed maximum fuel.")
        seconds = [step.seconds for step in self.ramp]
        if seconds[0] != 0 or seconds != sorted(set(seconds)):
            raise ValueError("Ramp steps must start at 0 seconds and increase.")
        return self


class StageLeech(Inputs):
    life: Amount
    mana: Amount
    curse_life: Amount
    curse_mana: Amount


class Sigil(Inputs):
    action_seconds: Interval
    mana_cost: Amount
    life_cost: Amount
    cooldown: Interval
    seconds: Interval
    mana_per_stage: Positive
    stage_delay: Interval
    multipliers: list[Positive] = Field(min_length=1, max_length=8)
    dot_multipliers: list[Positive] = Field(min_length=1, max_length=8)
    stored_uses: int = Field(ge=1, le=10, default=1)
    leech: list[StageLeech] | None = None

    @model_validator(mode="after")
    def check_stages(self):
        if len(self.multipliers) != len(self.dot_multipliers):
            raise ValueError("Sigil of Power needs a hit and damage-over-time measurement for each stage.")
        if self.leech is not None and len(self.leech) != len(self.multipliers):
            raise ValueError("Sigil of Power needs leech readings for each stage.")
        return self


class PoisonRoll(Inputs):
    low: Amount
    high: Positive
    crit_low: Amount
    crit_high: Amount
    crit_chance: Probability

    @model_validator(mode="after")
    def check_roll(self):
        if self.low > self.high or self.crit_low > self.crit_high or (self.crit_chance and not self.crit_high):
            raise ValueError("Invalid poison roll range.")
        return self


class StrikeHand(Inputs):
    hit_chance: Probability
    hit: Amount
    mana_on_hit: Amount = 0
    life_on_hit: Amount = 0


class PoisonHand(StrikeHand):
    poison_chance: Probability
    first_dps: Positive
    repeat_dps: Positive
    roll: PoisonRoll | None = None


class Bite(Inputs):
    action_seconds: Interval
    mana_cost: Amount
    life_cost: Amount
    mana_leech: Amount
    life_leech: Amount
    hands: list[StrikeHand] = Field(min_length=1, max_length=2)


class Poison(Inputs):
    seconds: Interval
    limit: int = Field(ge=1, le=8)
    hands: list[PoisonHand] = Field(min_length=1, max_length=2)
    bite: Bite | None = None
    durations_by_recent_count: list[Interval] | None = Field(default=None, min_length=11, max_length=11)

    @model_validator(mode="after")
    def check_initial_duration(self):
        if self.bite and len(self.bite.hands) != len(self.hands):
            raise ValueError("Viper's Bite and Viper Strike must use the same number of hands.")
        if self.durations_by_recent_count and self.seconds != self.durations_by_recent_count[0]:
            raise ValueError("Poison duration at zero recent applications must match seconds.")
        return self


class ShieldRecharge(Inputs):
    rate: Positive
    delay: Amount
    cap: Positive


class BasicAttack(Inputs):
    """The weapon's cost-free default attack, measured on the same copy: exactly the engine's basic_attack fields."""
    skill: str = Field(min_length=1)
    hit: Positive
    action_seconds: Interval
    mana_leech: Amount
    life_leech: Amount


class Profile(Inputs):
    skill: str = Field(min_length=1)
    hit: Amount
    action_seconds: Interval
    mana_cost: Amount
    life_cost: Amount
    mana: Amount
    life: Positive
    energy_shield: Amount
    es_recharge: ShieldRecharge | None = None
    ward: Amount = 0
    ward_regen: Amount = 0
    mana_regen: Amount
    life_regen: float = Field(ge=-1e15, le=1e15)
    mana_leech: Amount
    life_leech: Amount
    phys_max_hit: Amount
    block_chance: Probability
    cooldown: Amount = 0
    dot_dps: Amount = 0
    dot_seconds: Amount = 0
    curse: Curse | None = None
    combo: Combo | None = None
    mana_flask: Flask | None = None
    life_flask: Flask | None = None
    channel: Channel | None = None
    sigil: Sigil | None = None
    poison: Poison | None = None
    basic_attack: BasicAttack | None = None

    @model_validator(mode="after")
    def check_parts(self):
        if self.basic_attack and (any((self.combo, self.channel, self.sigil, self.curse, self.poison, self.dot_dps))
                                  or not self.hit):
            raise ValueError("A basic attack works only beside a standalone direct-hit main skill, without a combo, "
                             "channel, Sigil of Power, curse, poison or damage over time.")
        if self.es_recharge and self.es_recharge.cap > self.energy_shield:
            raise ValueError("Energy Shield recharge cap cannot exceed the shield pool.")
        if self.ward_regen and not self.ward:
            raise ValueError("Ward regeneration requires a usable Runic Ward pool.")
        if self.poison:
            if self.skill != "Viper Strike" or any((self.combo, self.channel, self.sigil, self.curse,
                                                    self.dot_dps, self.dot_seconds)):
                raise ValueError("Only direct Viper Strike stabs support timed poison here.")
            expected = sum(h.hit * h.hit_chance for h in self.poison.hands)
            if not math.isclose(expected, self.hit, rel_tol=1e-6):
                raise ValueError("The expected Viper Strike hit must match the weapon readings.")
        if (self.dot_dps or (self.curse and self.curse.dot_dps)) and not self.dot_seconds:
            raise ValueError("Missing debuff duration.")
        if self.combo and self.skill != "Falling Thunder":
            raise ValueError("The optional Shock and charge loop requires Falling Thunder.")
        if self.channel:
            first = self.channel.ramp[0]
            if self.skill != "Incinerate":
                raise ValueError("The fuel-limited channel describes Incinerate only.")
            if (first.hit, first.dot_dps) != (self.hit, self.dot_dps):
                raise ValueError("The first ramp step must equal the profile's hit and dot_dps.")
            if self.combo or self.cooldown:
                raise ValueError("A fuel-limited channel cannot be combined with a combo loop or cooldown.")
            if self.curse and any(s.curse_hit is None or s.curse_dot_dps is None for s in self.channel.ramp):
                raise ValueError("With a curse, every ramp step needs its cursed hit and dot_dps.")
        return self


Resist = Annotated[int, Field(ge=-100, le=75)]  # above 75 PoB2 would also raise the enemy's maximum resistance
Rating = Annotated[int, Field(ge=0, le=10_000_000)]


class EnemyDefences(Inputs):
    """One actual campaign target: its level and any base defences known for it. Omitted or null fields are
    unknown and keep the PoB2 value for that level and category (reported as an assumption)."""
    level: int = Field(ge=1, le=85)
    armour: Rating | None = None
    evasion: Rating | None = None
    fire_resist: Resist | None = None
    cold_resist: Resist | None = None
    lightning_resist: Resist | None = None
    chaos_resist: Resist | None = None


class Phase(Inputs):
    """One life bar of a phased boss, with the pause (no target, no actions) before the next phase."""
    life: Positive
    pause_after: Annotated[float, Field(ge=0, le=300)] = 0


class Scenario(Inputs):
    kind: Literal["mapping", "rare", "boss", "pinnacle", "emergency"]
    target_life: Positive
    uber: bool = False
    seconds: float = Field(ge=0.1, le=300)
    packs: int = Field(ge=1, le=100)
    kills_per_pack: int = Field(ge=1, le=100)
    travel_seconds: float = Field(ge=0, le=60)
    active_seconds: Interval
    period_seconds: Interval
    incoming_hit: Amount = 0
    incoming_interval: float = Field(ge=0.1, le=300, default=2)
    dodge_chance: Probability = 0
    dodge_seconds: Interval = 0.6
    use_flasks: bool = True
    use_curse: bool = True
    bite_after_stabs: int = Field(default=0, ge=0, le=10_000)
    bite_conversion: Literal["all", "strongest"] = "all"
    use_sigil: bool = True
    sigil_position: Literal["return", "leave"] = "return"
    sigil_swap_seconds: Annotated[float, Field(gt=0, le=10)] | None = None
    life_threshold: Probability = 0.55
    mana_threshold: Probability = 0.35
    start_life: Annotated[float, Field(ge=LIFE_MARGIN, le=1e15)] | None = None
    start_mana: Amount | None = None
    start_fuel_seconds: Annotated[float, Field(ge=0, le=60)] | None = None
    phases: list[Phase] | None = Field(default=None, min_length=2, max_length=8)
    enemy_defences: EnemyDefences | None = None
    use_basic_attack: bool = False
    pace_main_by_mana: bool = False
    # Hypothesis: connected Strikes per tap of uncharged Bloodied Blade (2 Strikes, plus a main hand Hit if dual wielding).
    bloodied_blade_contacts: Annotated[int, Field(ge=1, le=3)] | None = None

    @model_validator(mode="after")
    def check_timing(self):
        if self.use_basic_attack and self.bite_after_stabs:
            raise ValueError("use_basic_attack cannot be combined with bite_after_stabs.")
        if self.bloodied_blade_contacts is not None and self.bite_after_stabs:
            raise ValueError("bloodied_blade_contacts cannot be combined with bite_after_stabs.")
        if self.pace_main_by_mana and not self.use_basic_attack:
            raise ValueError("pace_main_by_mana requires use_basic_attack.")
        if self.enemy_defences is not None and self.kind == "pinnacle":
            raise ValueError("enemy_defences describes campaign bosses, rares, mapping packs and emergencies. "
                             "Pinnacle and uber fights use PoB2's own presets.")
        if self.bite_conversion != "all" and not self.bite_after_stabs:
            raise ValueError("Set bite_after_stabs to a positive count to compare conversion rules.")
        if self.uber and self.kind != "pinnacle":
            raise ValueError("Use uber only with kind=pinnacle.")
        if self.active_seconds > self.period_seconds:
            raise ValueError("active_seconds cannot exceed period_seconds.")
        if self.kind != "mapping" and (self.packs != 1 or self.kills_per_pack != 1 or self.travel_seconds):
            raise ValueError("Pack kills and travel are for mapping only.")
        if self.phases is not None:
            if self.kind not in ("boss", "pinnacle"):
                raise ValueError("Phases are for boss and pinnacle fights only.")
            if self.phases[-1].pause_after:
                raise ValueError("The final phase cannot have a pause after it.")
            total = math.fsum(phase.life for phase in self.phases)
            if not math.isclose(total, self.target_life, rel_tol=1e-9, abs_tol=1e-9):
                raise ValueError("Phase lives must add up to target_life.")
        return self


# Kind, target and timing are scenario inputs, never inferred from measured kill times.
# Each preset defines the enemy setting, horizon, seconds available to act, and period.
PRESETS = {
    "mapping": ("Normal", 60, 4, 4),
    "rare": ("Normal", 15, 3, 4),
    "boss": ("Boss", 45, 3, 4),
    "pinnacle": ("Pinnacle", 120, 2, 4),
    "emergency": ("Boss", 10, 1, 4),
}


def scenario_inputs(scenario: dict) -> dict:
    if not isinstance(scenario, dict):
        raise ValueError("Provide an encounter object with kind and target_life.")
    kind = scenario.get("kind", "boss")
    if not isinstance(kind, str) or kind not in PRESETS:
        raise ValueError("Choose mapping, rare, boss, pinnacle or emergency.")
    _, horizon, active, period = PRESETS[kind]
    mapping = kind == "mapping"
    defaults = dict(kind=kind, seconds=horizon, active_seconds=active, period_seconds=period,
                    packs=5 if mapping else 1, kills_per_pack=6 if mapping else 1,
                    travel_seconds=1.5 if mapping else 0)
    inputs = Scenario.model_validate({**defaults, **scenario}).model_dump()
    for key in START_RESOURCE_FIELDS:
        if inputs[key] is None:
            del inputs[key]
    if inputs["enemy_defences"] is None:
        del inputs["enemy_defences"]  # absent: the scenario echo keeps its earlier shape
    if not inputs["use_basic_attack"]:
        del inputs["use_basic_attack"]  # off: the echo and the engine call keep their earlier shape
    if not inputs["pace_main_by_mana"]:
        del inputs["pace_main_by_mana"]
    if inputs["bloodied_blade_contacts"] is None:
        del inputs["bloodied_blade_contacts"]  # absent: Bloodied Blade keeps its one averaged hit per use
    return inputs


def _summary(rows):
    counts = Counter(row["outcome"] for row in rows)
    # Ties go to the conservative outcome. Never report the fastest kill as typical.
    outcome = max(("death", "timeout", "kill"), key=lambda key: counts[key])
    matches = [row for row in rows if row["outcome"] == outcome]
    return {
        "outcome": outcome,
        "elapsed_seconds": median(row["elapsed_seconds"] for row in matches),
        "outcome_counts": dict(counts),
        "death_probability": counts["death"] / len(rows),
        "mana_wait_probability": mean(row["mana_wait_seconds"] > 0 for row in rows),
        **({key: round(mean(row[key] for row in rows), 4)
            for key in ("end_energy_shield", "energy_shield_recharged")}
           if "energy_shield_recharged" in rows[0] else {}),
        **({key: round(mean(row[key] for row in rows), 4)
            for key in ("end_ward", "ward_damage_taken", "ward_regen_gained")}
           if "end_ward" in rows[0] else {}),
        **({"poison": {key: round(mean(row["poison"][key] for row in rows), 4)
                       for key in ("applications", "first_applications", "peak_stacks", "damage")}}
           if "poison" in rows[0] else {}),
        **({"bite": {key: round(mean(row["poison"]["bite"][key] for row in rows), 4)
                     for key in ("uses", "conversions", "misses", "peak_necrotic", "necrotic_damage")}}
           if "bite" in rows[0].get("poison", {}) else {}),
        **({key: round(mean(row[key] for row in rows), 4)
            for key in ("sigil_casts", "sigil_uptime_seconds", "sigil_max_stage")}
           if "sigil_casts" in rows[0] else {}),
        **({"fuel_wait_seconds": round(mean(row["fuel_wait_seconds"] for row in rows), 4)}
           if "fuel_wait_seconds" in rows[0] else {}),
        **({"pace_wait_seconds": round(mean(row["pace_wait_seconds"] for row in rows), 4),
            "main_spacing_seconds": rows[0]["mana_pacing"]["spacing_seconds"]}
           if "pace_wait_seconds" in rows[0] else {}),
        **({"basic_attack": {
            "skill": rows[0]["basic_attack_skill"],
            **{key: round(mean(row["basic_attack_" + key] for row in rows), 4)
               for key in ("uses", "started", "cancelled", "damage", "seconds", "mana_leech_gained", "life_leech_gained")},
        }} if "basic_attack_uses" in rows[0] else {}),
        **({"phases_completed": round(mean(row["phases_completed"] for row in rows), 4),
            "phase_wait_seconds": round(mean(row["phase_wait_seconds"] for row in rows), 4),
            "target_life_remaining": round(mean(row["target_life_remaining"] for row in rows), 4)}
           if "phases" in rows[0] else {}),
        **{key: round(mean(row[key] for row in rows), 4) for key in (
            "damage", "dps", "main_uses", "mana_flask_uses", "life_flask_uses",
            "end_life", "end_mana", "mana_wait_seconds",
        )},
    }


def _best_case_mana(summary: dict, skills: list[str]) -> dict:
    """A summary whose main skill PoB2 reads as free when its cost is not measured (crossbow shots, see
    rotation_cost.crossbow_mana_unknown). The simulation spent no mana on it, so its mana results only bound the truth."""
    out = dict(summary)
    out["end_mana"] = None  # mana left at the end is not known: the shots' cost was never spent
    out["mana_basis"] = {
        "status": "best_case_mana",
        "costs_unverified": list(skills),
        "lower_bounds": [k for k in ("mana_wait_seconds", "mana_wait_probability", "mana_flask_uses") if k in out]
        + (["elapsed_seconds"] if out.get("outcome") == "kill" else []),
        "upper_bounds": [k for k in ("damage", "dps", "main_uses") if k in out],
        "assumes_free_shots": [k for k in ("outcome", "outcome_counts", "death_probability", "end_life",
                                           "life_flask_uses", "target_life_remaining", "basic_attack",
                                           "pace_wait_seconds") if k in out],
        "withheld": ["end_mana"],
        "note": f"PoB2 reads {', '.join(skills)} as free, which is not a measurement, so this simulation spent no mana on it. "
        "Real mana waits can only be longer, damage lower and a kill slower; the outcome may differ. Do not quote these "
        "numbers as the build's mana sustain.",
    }
    return out


def forecast(client, build_id: str, scenario: dict, *, flask_overrides: dict | None = None,
             combo: dict | None = None, trials: int = 20, seed: int = 0,
             trace_limit: int = 0, compare: bool = True) -> dict:
    from poe2_mcp.encounter import simulate
    from poe2_mcp.encounter_profile import measure_profile

    inputs = scenario_inputs(scenario)
    for name, value, low, high in (("trials", trials, 1, 100), ("seed", seed, 0, 2**31 - 1),
                                   ("trace_limit", trace_limit, 0, 200)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer between {low} and {high}.")
    overrides = {} if flask_overrides is None else flask_overrides
    if not isinstance(overrides, dict) or set(overrides) - {"life_flask", "mana_flask"}:
        raise ValueError("Only mana_flask and life_flask can be overridden.")
    if combo is not None:
        Combo.model_validate(combo)
    for flask in overrides.values():
        if flask is not None:
            Flask.model_validate(flask)
    kind = inputs["kind"]
    enemy = "Uber" if inputs["uber"] else PRESETS[kind][0]
    target = inputs.get("enemy_defences")
    basic = inputs.get("use_basic_attack", False)
    if basic and combo is not None:
        raise ValueError("use_basic_attack cannot be combined with a combo hypothesis.")
    contacts = inputs.get("bloodied_blade_contacts")
    if contacts is not None and combo is not None:
        raise ValueError("bloodied_blade_contacts cannot be combined with a combo hypothesis.")
    measurement = measure_profile(client, build_id, enemy=enemy,
                                  **({"with_bite": True} if inputs["bite_after_stabs"] else {}),
                                  **({"enemy_defences": target} if target else {}),
                                  **({"with_basic_attack": True} if basic else {}),
                                  **({"bloodied_blade_contacts": contacts} if contacts is not None else {}))
    if target and not measurement.get("enemy_target"):
        raise ValueError("The measurement did not confirm the supplied enemy level and defences.")
    if contacts is not None and (measurement.get("measured", {}).get("bloodied_blade") or {}).get("contacts") != contacts:
        raise ValueError("The measurement did not confirm the requested Bloodied Blade contacts.")
    profile = Profile.model_validate({**measurement["profile"], **overrides, "combo": combo}).model_dump(exclude_none=True)
    if basic and not profile.get("basic_attack"):
        raise ValueError("The measurement did not supply the requested basic attack.")
    paced = inputs.get("pace_main_by_mana", False)
    if paced and (profile["mana_cost"] <= 0 or profile["mana_regen"] <= 0):
        raise ValueError("pace_main_by_mana requires a positive main mana cost and passive mana regeneration.")
    if not basic:
        profile.pop("basic_attack", None)  # never read unless the scenario opts in
    if inputs["incoming_hit"] and not profile["phys_max_hit"]:
        raise ValueError("Incoming hits require a measured physical hit limit.")

    warnings = list(measurement.get("warnings", []))
    swap = inputs["sigil_swap_seconds"]
    needs_swap = measurement.get("measured", {}).get("sigil", {}).get("requires_swap")
    if profile.get("sigil") and inputs["use_sigil"] and needs_swap:
        if swap is None:
            raise ValueError("Sigil of Power uses the other weapon set. Supply sigil_swap_seconds for the "
                             "round trip or set use_sigil=false.")
        profile["sigil"]["action_seconds"] += swap
        warnings.append(f"Sigil of Power includes {swap:g} s for both weapon swaps. Its duration starts after "
                        "returning. Resources and defences during the swaps use the main set.")
    elif swap is not None:
        raise ValueError("sigil_swap_seconds only applies when casting Sigil of Power from another weapon set.")
    if not inputs["incoming_hit"]:
        warnings.append("No incoming hits specified. Survival under pressure is untested.")
    if kind in ("rare", "mapping"):
        defences = ("Uses PoB2's Normal (non-boss) category with the supplied enemy level and defences."
                    if target else "Uses PoB2 Normal defenses.")
        warnings.append(f"{defences} Pack life represents a single shared damage budget. "
                        "Rare modifiers, target spread and overlaps are not inferred.")
    if overrides:
        warnings.append("Effective profile values supersede the original equipped flask readings below.")
        warnings.append("Flask overrides are player assumptions. Confirm the labels and starting charges.")
    if profile.get("channel"):
        if inputs["start_fuel_seconds"] is None:
            warnings.append("Incinerate starts the fight with the profile's fuel (full by default): an assumption that you "
                            "arrive fuelled. Set start_fuel_seconds to test an empty or partial start.")
        if not any(inputs["use_" + key] and profile.get(key, {}).get("mana_cost") for key in ("curse", "sigil")):
            warnings.append("No simulated skill spends mana, so Incinerate gains no fuel after its starting fuel.")
    if inputs["uber"]:
        warnings.append("PoB2's Uber preset already reduces damage taken. Supply raw boss life, since effective "
                        "life that includes this reduction would count it twice.")
    if inputs["phases"]:
        warnings.append("DPS and the time limit include phase pauses. Check phases_completed for a timeout.")
        if sum(ph["pause_after"] for ph in inputs["phases"]) >= inputs["seconds"]:
            warnings.append("Planned pauses alone reach the time limit. The final phase cannot be completed.")
        warnings.append("Phase lives and pauses are your inputs, not measured boss data. Damage over time, curses, "
                        "Shock, channels and the incoming hit clock reset at every phase break; overkill is lost.")
    if combo:
        warnings.append("The Shock loop is a supplied hypothesis. Check its source, chance, costs and overlaps in game.")
    if inputs["use_flasks"] and not profile.get("mana_flask"):
        warnings.append("No measured mana flask. Supply its stats to test refills.")
    if profile["action_seconds"] > inputs["active_seconds"] and inputs["active_seconds"] < inputs["period_seconds"]:
        warnings.append("The action is longer than the available attack window.")

    def runs(settings, trace=0):
        simulations = []
        for i in range(trials):
            row = simulate(profile, settings, seed=seed+i, trace_limit=trace if i == 0 else 0)
            if (row["operation_limit_reached"] or row["clamped_inputs"]
                    or row.get("poison", {}).get("capped_entries")
                    or row.get("poison", {}).get("bite", {}).get("capped_necrotic")):
                raise ValueError("Encounter exceeded the model limits. Check costs, action times and encounter length.")
            simulations.append(row)
        return simulations

    rows = runs(inputs, trace_limit)
    if profile.get("sigil") and inputs["use_sigil"] and not any(row["sigil_casts"] for row in rows):
        warnings.append("No Sigil of Power cast finished. Check resources, weapon swaps and available action time.")
    if profile.get("channel") and any(r["fuel_wait_seconds"] > 0 for r in rows):
        warnings.append("Incinerate lost attack time while waiting for fuel. Only mana spent by the simulated "
                        "curse or Sigil of Power refuels it. Check the player's other mana spenders before comparing kill times.")
    alternatives = {}
    if basic:
        finished = any(r["basic_attack_uses"] for r in rows)
        if paced:
            warnings.append("The player deliberately spaces main uses by at least "
                            f"{profile['mana_cost'] / profile['mana_regen']:.4g} seconds based on passive mana "
                            "recovery. This is a player choice, independent of the skill cooldown.")
            if not finished:
                warnings.append("No basic attack finished under this pacing policy.")
        elif not finished:
            warnings.append("No basic attack finished. It is used only while the main skill waits for mana or its "
                            "cooldown, and only when it fits the attack window.")
        if not paced:
            warnings.append("The basic attack fills mana and cooldown waits only. It is not used for movement, "
                            "positioning or weapon swaps, and nothing checks that the player would press it.")
    if inputs["bite_after_stabs"] and not any(r["poison"]["bite"]["uses"] for r in rows):
        warnings.append("No Viper's Bite finished. Check attack windows, resource costs and poison expiry.")
    if compare:
        if basic:
            unpaced = dict(inputs)
            unpaced.pop("pace_main_by_mana", None)
            if paced:
                alternatives["without_pacing"] = _summary(runs(unpaced))
            alternatives["without_basic_attack"] = _summary(runs({**unpaced, "use_basic_attack": False}))
        if inputs["bite_after_stabs"]:
            alternatives["without_bite"] = _summary(runs({**inputs, "bite_after_stabs": 0, "bite_conversion": "all"}))
        for name, key, present in (
            ("without_flasks", "use_flasks", profile.get("mana_flask") or profile.get("life_flask")),
            ("without_curse", "use_curse", profile.get("curse")),
            ("without_sigil", "use_sigil", profile.get("sigil")),
        ):
            if inputs[key] and present:
                alternatives[name] = _summary(runs({**inputs, key: False}))
    prediction = _summary(rows)
    unmeasured = list(measurement.get("measured", {}).get("costs_unverified") or [])
    if unmeasured:
        # Prominent: the forecast and every alternative assume free shots whose real cost PoB2 does not give.
        prediction = _best_case_mana(prediction, unmeasured)
        alternatives = {name: _best_case_mana(alt, unmeasured) for name, alt in alternatives.items()}
        warnings.insert(0, f"Best case for mana only: PoB2 does not measure the cost of {', '.join(unmeasured)}, so the "
                        "prediction and every alternative spend no mana on it. See prediction.mana_basis.")
    return {
        "ok": True, "source": "pob2_simulation", "gameplay_accuracy": None,
        "enemy": enemy, **({"enemy_target": measurement["enemy_target"]} if target else {}),
        "scenario": inputs, "profile": profile, "overrides": sorted(overrides),
        **({"start_resources": rows[0]["start_resources"]} if "start_resources" in rows[0] else {}),
        "seed": seed, "trials": trials, "prediction": prediction, "alternatives": alternatives,
        "measured": measurement.get("measured", {}),
        # PoB2 reads the shot as free; the forecast's mana results are then best cases, not measurements.
        **({"costs_unverified": unmeasured} if unmeasured else {}),
        "assumptions": [*measurement.get("assumptions", []), *rows[0]["assumptions"],
                        "Outcome is the most frequent result. Time is its median. Other quantities are trial means.",
                        "Repeated windows model repositioning. Incoming damage is periodic physical hits only.",
                        "Timing, target life and hit patterns are scenario inputs. Trial spread is not gameplay accuracy."],
        "warnings": warnings, **({"example": rows[0]} if trace_limit else {}),
    }
