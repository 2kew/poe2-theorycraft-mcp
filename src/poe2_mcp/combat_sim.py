"""Event-ordered combat, trigger-energy, charge, and resource loop simulator."""

from __future__ import annotations

import difflib
import math
from typing import Any

# Upper bounds that keep the event loop short for absurd inputs.
MAX_CASTS_PER_SEC = 200.0
MAX_SEPARATE_HITS = 200  # more hits at once than this share their energy evenly


def _norm_prob(val: float | None) -> float:
    """Normalize either 0..1 probabilities or 0..100 percentages into [0.0, 1.0]."""
    v = 0.0 if val is None else float(val)
    if v > 1.0:
        v = v / 100.0
    return max(0.0, min(1.0, v))


def _num_or(d: dict[str, Any], key: str, default: float) -> float:
    v = d.get(key)
    return float(default) if v is None else float(v)


AILMENT_TYPES = ("shock", "freeze", "chill", "ignite", "electrocute", "poison", "bleed")
CHARGE_TYPES = ("frenzy", "power", "endurance")
TRIGGER_EVENTS = ("hit", "crit", "ailment", "interval") + AILMENT_TYPES

# Accepted keys per input section -> value kind. "number" is >= 0, "signed" may be negative (degeneration),
# "percent" is a 0..1 probability or a 0..100 percentage, "count" is a whole number >= 0.
_SKILL_KEYS: dict[str, str] = {
    "name": "text",
    "base_hit_damage": "number",
    "crit_chance": "percent",
    "mana_cost": "number",
    "life_cost": "number",
    "ailment_chance": "percent",
    "ailment_type": "ailment",
    "ailment_chances": "ailment_map",
    "generates_charges": "charge_map",
    "consumes_charges": "charge_map",
    "requires_charges": "charge_requirement",
}
INPUT_KEYS: dict[str, dict[str, str]] = {
    "primary_skill": {**_SKILL_KEYS, "casts_per_sec": "number", "hits_per_cast": "number"},
    "triggers": {
        **_SKILL_KEYS,
        "trigger_on": "trigger_event",
        "energy_per_event": "number",
        "energy_threshold": "number",
        "icd_ms": "number",
        "interval_ms": "number",
        "hits_per_proc": "number",
        "can_feed_self": "flag",
    },
    "resources": {
        "max_mana": "number",
        "starting_mana": "number",
        "mana_regen_per_sec": "signed",
        "mana_leech_per_sec": "number",
        "mana_on_hit": "number",
        "mana_on_crit": "number",
        "max_life": "number",
        "starting_life": "number",
        "life_regen_per_sec": "signed",
        "life_leech_per_sec": "number",
        "life_on_hit": "number",
    },
    "charges": {f"{prefix}_{c}": "count" for prefix in ("max", "starting") for c in CHARGE_TYPES},
}

# Natural spellings that plain string similarity does not resolve to the right key.
_KEY_HINTS: dict[str, str] = {
    "mana": "max_mana",
    "mana_pool": "max_mana",
    "total_mana": "max_mana",
    "mana_regen": "mana_regen_per_sec",
    "mana_regeneration": "mana_regen_per_sec",
    "mana_leech": "mana_leech_per_sec",
    "life": "max_life",
    "life_pool": "max_life",
    "life_regen": "life_regen_per_sec",
    "life_leech": "life_leech_per_sec",
    "cast_speed": "casts_per_sec",
    "cast_rate": "casts_per_sec",
    "attack_speed": "casts_per_sec",
    "attacks_per_sec": "casts_per_sec",
    "attacks_per_second": "casts_per_sec",
    "speed": "casts_per_sec",
    "hits": "hits_per_cast",
    "damage": "base_hit_damage",
    "hit_damage": "base_hit_damage",
    "average_hit": "base_hit_damage",
    "crit": "crit_chance",
    "cost": "mana_cost",
    "cooldown": "icd_ms",
    "cooldown_ms": "icd_ms",
    "icd": "icd_ms",
    "energy": "energy_per_event",
    "energy_gain": "energy_per_event",
    "energy_cost": "energy_threshold",
    "max_energy": "energy_threshold",
    "event": "trigger_on",
    "trigger": "trigger_on",
    "interval": "interval_ms",
}

_SECTION_EXAMPLES = {
    "primary_skill": '{"name": "Comet", "casts_per_sec": 0.84, "mana_cost": 577}',
    "triggers": '[{"name": "Cast on Crit", "trigger_on": "crit", "energy_per_event": 20, "icd_ms": 150}]',
    "resources": '{"max_mana": 2400, "mana_regen_per_sec": 415}',
    "charges": '{"max_power": 3, "starting_power": 0}',
}


def _charge_name(raw: Any) -> str | None:
    """Canonical charge type for spellings such as 'Power', 'power_charge' or 'power charges'."""
    if not isinstance(raw, str):
        return None
    name = raw.strip().lower().replace("charges", "").replace("charge", "").strip(" _-")
    return name if name in CHARGE_TYPES else None


def _did_you_mean(word: str, choices: tuple[str, ...]) -> str:
    close = difflib.get_close_matches(word.strip().lower(), choices, n=1, cutoff=0.72)
    return f" Did you mean '{close[0]}'?" if close else ""


def _unknown_key_message(path: str, key: Any, section: str) -> str:
    accepted = INPUT_KEYS[section]
    norm = str(key).strip().lower().replace(" ", "_").replace("-", "_")
    candidate = norm if norm in accepted else _KEY_HINTS.get(norm)
    if candidate in accepted:
        return f"{path}.{key} is not a known key. Did you mean '{candidate}'?"
    # A real key placed in the wrong section is more useful to report than a lookalike in this one.
    home = next((s for s, keys in INPUT_KEYS.items() if norm in keys or candidate in keys), None)
    if home:
        return f"{path}.{key} is not a known key. '{norm if norm in INPUT_KEYS[home] else candidate}' belongs in `{home}`."
    return f"{path}.{key} is not a known key.{_did_you_mean(norm, tuple(accepted))}"


def _number_problem(path: str, v: Any, kind: str) -> str | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return f"{path} must be a number, got {type(v).__name__} {v!r}."
    if not math.isfinite(v):
        return f"{path} must be a finite number, got {v!r}."
    if kind != "signed" and v < 0:
        return f"{path} must be 0 or more, got {v:g}."
    if kind == "count" and v != int(v):
        return f"{path} must be a whole number, got {v:g}."
    return None


def _value_problems(path: str, v: Any, kind: str) -> list[str]:
    if kind in ("number", "signed", "percent", "count"):
        problem = _number_problem(path, v, kind)
        return [problem] if problem else []
    if kind == "text":
        return [] if isinstance(v, str) else [f"{path} must be text, got {type(v).__name__} {v!r}."]
    if kind == "flag":
        return [] if isinstance(v, bool) else [f"{path} must be true or false, got {type(v).__name__} {v!r}."]
    if kind in ("ailment", "trigger_event"):
        choices = AILMENT_TYPES if kind == "ailment" else TRIGGER_EVENTS
        if isinstance(v, str) and v.strip().lower() in choices:
            return []
        hint = _did_you_mean(v, choices) if isinstance(v, str) else ""
        return [f"{path} has unsupported value {v!r}.{hint} Use one of: {', '.join(choices)}."]
    if kind in ("ailment_map", "charge_map"):
        choices = AILMENT_TYPES if kind == "ailment_map" else CHARGE_TYPES
        example = '{"shock": 0.2}' if kind == "ailment_map" else '{"power": 1}'
        if not isinstance(v, dict):
            return [f"{path} must be an object such as {example}, got {type(v).__name__} {v!r}."]
        problems: list[str] = []
        seen: set[str] = set()
        for k, amount in v.items():
            name = _charge_name(k) if kind == "charge_map" else str(k).strip().lower()
            if name not in choices:
                problems.append(
                    f"{path}.{k} is not a known type.{_did_you_mean(str(k), choices)} Use one of: {', '.join(choices)}."
                )
            elif name in seen:
                problems.append(f"{path} lists '{name}' more than once.")
            else:
                seen.add(name)
            problem = _number_problem(f"{path}.{k}", amount, "number")
            if problem:
                problems.append(problem)
        return problems
    # charge_requirement: true/false, one charge name, or a list of names
    if isinstance(v, bool):
        return []
    names = [v] if isinstance(v, str) else v
    if not isinstance(names, (list, tuple, set)) or not names:
        return [f'{path} must be true, false, a charge name such as "power", or a list of names, got {v!r}.']
    return [
        f"{path} has unknown charge {n!r}.{_did_you_mean(str(n), CHARGE_TYPES)} Use one of: {', '.join(CHARGE_TYPES)}."
        for n in names
        if _charge_name(n) is None
    ]


def _section_problems(path: str, spec: Any, section: str) -> list[str]:
    if not isinstance(spec, dict):
        example = _SECTION_EXAMPLES[section].strip("[]") if section == "triggers" else _SECTION_EXAMPLES[section]
        return [f"{path} must be an object such as {example}, got {type(spec).__name__}."]
    accepted = INPUT_KEYS[section]
    problems: list[str] = []
    for key, v in spec.items():
        if key not in accepted:
            problems.append(_unknown_key_message(path, key, section))
        elif v is not None:  # null means "not supplied"
            problems.extend(_value_problems(f"{path}.{key}", v, accepted[key]))
    if spec.get("requires_charges") is True and not spec.get("consumes_charges"):
        problems.append(
            f'{path}.requires_charges is true but no charge is named. Use requires_charges="power" or set consumes_charges.'
        )
    return problems


def validate_combat_inputs(
    primary_skill: Any = None,
    triggers: Any = None,
    resources: Any = None,
    charges: Any = None,
) -> None:
    """Raise one ValueError listing every unknown key and invalid value, so a typo never falls back to a default."""
    problems: list[str] = []
    bad_sections: set[str] = set()

    def _check(path: str, spec: Any, section: str) -> None:
        found = _section_problems(path, spec, section)
        if found:
            bad_sections.add(section)
            problems.extend(found)

    if primary_skill is not None:
        _check("primary_skill", primary_skill, "primary_skill")
    if triggers is not None:
        if isinstance(triggers, (list, tuple)):
            for i, t in enumerate(triggers):
                _check(f"triggers[{i}]", t, "triggers")
        else:
            bad_sections.add("triggers")
            problems.append(
                f"triggers must be a list such as {_SECTION_EXAMPLES['triggers']}, got {type(triggers).__name__}."
            )
    if resources is not None:
        _check("resources", resources, "resources")
    if charges is not None:
        _check("charges", charges, "charges")

    if problems:
        accepted = [f"  {s}: {', '.join(keys)}" for s, keys in INPUT_KEYS.items() if s in bad_sections]
        raise ValueError(
            "Invalid combat simulation input:\n"
            + "\n".join(f"- {p}" for p in problems)
            + "\nAccepted keys:\n"
            + "\n".join(accepted)
        )


def _charge_inputs(spec: dict[str, Any]) -> tuple[dict[str, float], dict[str, float], bool]:
    """Return (generated, consumed, required) with canonical charge names from a validated skill/trigger spec."""
    generated = {str(_charge_name(k)): float(v) for k, v in (spec.get("generates_charges") or {}).items()}
    consumed = {str(_charge_name(k)): float(v) for k, v in (spec.get("consumes_charges") or {}).items()}
    req = spec.get("requires_charges")
    if req is None or isinstance(req, bool):
        return generated, consumed, bool(req)
    for name in [req] if isinstance(req, str) else req:
        consumed.setdefault(str(_charge_name(name)), 1.0)
    return generated, consumed, True


def _typed_ailments(spec: dict[str, Any], generic_chance: float, inherit: dict[str, float] | None = None) -> tuple[dict[str, float], float]:
    """Return ({ailment_type: chance}, untyped_chance) for a skill/trigger spec.

    ``ailment_chances`` ({"poison": 0.6, "shock": 20}) wins; otherwise ``ailment_type`` labels the
    generic ``ailment_chance``; otherwise the chance is untyped (only feeds trigger_on="ailment").
    """
    raw = spec.get("ailment_chances")
    if raw:
        return {str(k).strip().lower(): _norm_prob(v) for k, v in raw.items()}, 0.0
    if spec.get("ailment_type"):
        return {str(spec["ailment_type"]).strip().lower(): generic_chance}, 0.0
    if inherit is not None and spec.get("ailment_chance") is None:
        return dict(inherit), 0.0
    return {}, generic_chance


def simulate_combat_loop(
    duration_s: float = 15.0,
    tick_ms: int = 33,
    primary_skill: dict[str, Any] | None = None,
    triggers: list[dict[str, Any]] | None = None,
    resources: dict[str, Any] | None = None,
    charges: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Simulate continuous combat over `duration_s` to verify trigger loops, ICDs, charges, and sustain.

    Unknown keys and invalid values raise ValueError (see ``INPUT_KEYS``). Omitted keys use defaults, which are
    listed in ``defaulted_inputs``; values moved into the simulated range are listed in ``input_clamps``.
    """
    validate_combat_inputs(primary_skill, triggers, resources, charges)
    input_clamps: list[str] = []
    defaulted_inputs: dict[str, Any] = {}

    def _limit(path: str, value: float, lo: float, hi: float = math.inf) -> float:
        out = max(lo, min(hi, value))
        if out != value:
            input_clamps.append(f"{path} {value:g} clamped to {out:g}")
        return out

    def _take(path: str, spec: dict[str, Any], key: str, default: float) -> float:
        if spec.get(key) is None:
            defaulted_inputs[f"{path}.{key}"] = default
        return _num_or(spec, key, default)

    def _chance(path: str, spec: dict[str, Any], key: str) -> float:
        _limit(f"{path}.{key}", float(spec[key]), 0.0, 100.0)
        return _norm_prob(spec[key])

    def _report_chance_map(path: str, spec: dict[str, Any]) -> None:
        for k, v in (spec.get("ailment_chances") or {}).items():
            _limit(f"{path}.ailment_chances.{k}", float(v), 0.0, 100.0)

    for arg, val in (("duration_s", duration_s), ("tick_ms", tick_ms)):
        problem = _number_problem(arg, val, "number")
        if problem:
            raise ValueError(problem)
    duration_s = _limit("duration_s", float(duration_s), 1.0, 120.0)
    tick_ms = int(_limit("tick_ms", int(tick_ms), 10, 100))
    duration_ms = duration_s * 1000.0

    p = primary_skill or {}
    p_name = str(p.get("name") or "Primary Skill")
    p_rate = _limit("primary_skill.casts_per_sec", _take("primary_skill", p, "casts_per_sec", 2.0), 0.05, MAX_CASTS_PER_SEC)
    p_hits = _limit("primary_skill.hits_per_cast", _take("primary_skill", p, "hits_per_cast", 1.0), 1.0)
    assumed_defaults: list[str] = []
    if p.get("crit_chance") is None:
        assumed_defaults.append("primary_skill.crit_chance missing -> assumed 25%")
    if p.get("ailment_chance") is None and not p.get("ailment_chances"):
        assumed_defaults.append("primary_skill.ailment_chance missing -> assumed 35% untyped")
    # An explicit 0 (e.g. a non-crit build) is respected: only a missing value uses the default.
    p_crit = _chance("primary_skill", p, "crit_chance") if p.get("crit_chance") is not None else 0.25
    p_ailment = _chance("primary_skill", p, "ailment_chance") if p.get("ailment_chance") is not None else 0.35
    _report_chance_map("primary_skill", p)
    p_typed_ail, p_untyped_ail = _typed_ailments(p, p_ailment)
    p_mana_cost = _take("primary_skill", p, "mana_cost", 25.0)
    p_life_cost = _take("primary_skill", p, "life_cost", 0.0)
    p_dmg = _take("primary_skill", p, "base_hit_damage", 1000.0)
    p_gen_charges, p_cons_charges, p_requires_charges = _charge_inputs(p)

    res = resources or {}
    max_mana = _take("resources", res, "max_mana", 800.0)
    mana = _limit("resources.starting_mana", _num_or(res, "starting_mana", max_mana), 0.0, max_mana)
    mana_regen = _take("resources", res, "mana_regen_per_sec", 40.0)
    mana_leech = _take("resources", res, "mana_leech_per_sec", 0.0)
    mana_on_hit = _take("resources", res, "mana_on_hit", 0.0)
    mana_on_crit = _take("resources", res, "mana_on_crit", 0.0)

    max_life = _limit("resources.max_life", _take("resources", res, "max_life", 2000.0), 1.0)
    life = _limit("resources.starting_life", _num_or(res, "starting_life", max_life), 1.0, max_life)
    life_regen = _take("resources", res, "life_regen_per_sec", 50.0)
    life_leech = _take("resources", res, "life_leech_per_sec", 0.0)
    life_on_hit = _take("resources", res, "life_on_hit", 0.0)

    chg = charges or {}
    max_chg = {c: int(_take("charges", chg, f"max_{c}", 3)) for c in CHARGE_TYPES}
    cur_chg: dict[str, float] = {
        c: float(_limit(f"charges.starting_{c}", _take("charges", chg, f"starting_{c}", 0), 0, max_chg[c]))
        for c in CHARGE_TYPES
    }
    chg_acc = {"frenzy": 0.0, "power": 0.0, "endurance": 0.0}

    trig_states: list[dict[str, Any]] = []
    for idx, t in enumerate(triggers or []):
        path = f"triggers[{idx}]"
        if t.get("trigger_on") is None:
            defaulted_inputs[f"{path}.trigger_on"] = "hit"
        t_on = str(t.get("trigger_on") or "hit").strip().lower()
        t_ail = _chance(path, t, "ailment_chance") if t.get("ailment_chance") is not None else p_ailment
        _report_chance_map(path, t)
        t_typed, t_untyped = _typed_ailments(t, t_ail, inherit=p_typed_ail if p_typed_ail else None)
        if not t_typed and t.get("ailment_chance") is None and t.get("ailment_type") is None:
            t_untyped = p_untyped_ail
        t_gen, t_cons, t_req = _charge_inputs(t)
        # Interval triggers only use interval_ms when they listen for intervals; do not report it otherwise.
        interval_ms = _take(path, t, "interval_ms", 1000.0) if t_on == "interval" else _num_or(t, "interval_ms", 1000.0)
        trig_states.append(
            {
                "name": str(t.get("name") or f"Trigger {idx+1}"),
                "trigger_on": t_on,
                "energy_per_event": _take(path, t, "energy_per_event", 20.0),
                "energy_threshold": _limit(f"{path}.energy_threshold", _take(path, t, "energy_threshold", 100.0), 1.0),
                "icd_ms": _take(path, t, "icd_ms", 150.0),
                "mana_cost": _take(path, t, "mana_cost", 0.0),
                "life_cost": _take(path, t, "life_cost", 0.0),
                "base_hit_damage": _take(path, t, "base_hit_damage", 0.0),
                "hits_per_proc": _limit(f"{path}.hits_per_proc", _take(path, t, "hits_per_proc", 1.0), 1.0),
                "crit_chance": _chance(path, t, "crit_chance") if t.get("crit_chance") is not None else p_crit,
                "typed_ailments": t_typed,
                "untyped_ailment": t_untyped,
                "generates_charges": t_gen,
                "consumes_charges": t_cons,
                "requires_charges": t_req,
                "can_feed_self": bool(t.get("can_feed_self", False)),
                "interval_ms": _limit(f"{path}.interval_ms", interval_ms, 50.0),
                # runtime state
                "energy": 0.0,
                "ready_at_ms": 0.0,
                "interval_next_ms": 0.0,
                "procs": 0,
                "icd_blocked": 0,
                "oom_blocked": 0,
                "life_blocked": 0,
                "charge_blocked": 0,
                "energy_generated": 0.0,
                "energy_wasted": 0.0,
                "events_received": 0.0,
            }
        )

    cast_interval_ms = 1000.0 / p_rate
    next_cast_ms = 0.0
    casts_started = 0

    primary_attempted = 0
    primary_executed = 0
    primary_oom_skips = 0
    primary_life_skips = 0
    primary_charge_skips = 0
    total_damage = 0.0
    total_mana_spent = 0.0
    total_mana_recovered = 0.0
    min_mana = mana
    min_life = life
    time_to_oom_s: float | None = None
    chg_samples = {"frenzy": 0.0, "power": 0.0, "endurance": 0.0}

    def _add_charges(gen_map: dict[str, float]) -> None:
        for ck, amt in gen_map.items():
            chg_acc[ck] += amt
            whole = int(chg_acc[ck])
            if whole > 0:
                chg_acc[ck] -= whole
                cur_chg[ck] = min(float(max_chg[ck]), cur_chg[ck] + whole)

    def _spend_charges(cons_map: dict[str, float], required: bool) -> bool:
        if required and any(cur_chg[ck] < amt for ck, amt in cons_map.items()):
            return False
        for ck, amt in cons_map.items():
            cur_chg[ck] = max(0.0, cur_chg[ck] - amt)
        return True

    def _ailment_events(hits: float, typed: dict[str, float], untyped: float) -> dict[str, float]:
        out = {k: hits * v for k, v in typed.items() if v > 0}
        if untyped > 0:
            out["untyped"] = hits * untyped
        return out

    def _hit_shares(hits: float) -> list[float]:
        """Split hits into single hits. 1.5 hits are one full hit and one that carries half of everything."""
        whole = int(hits + 1e-9)
        if whole > MAX_SEPARATE_HITS:
            return [hits / MAX_SEPARATE_HITS] * MAX_SEPARATE_HITS
        part = hits - whole
        return [1.0] * whole + ([part] if part > 1e-9 else [])

    # Everything happens at its own time, in order: regeneration up to that moment, the cast and its on-hit recovery,
    # then the triggers. tick_ms therefore does not change the result.
    mana_rate = (mana_regen + mana_leech) / 1000.0
    life_rate = (life_regen + life_leech) / 1000.0
    half_ms = duration_ms / 2.0
    mid_mana, mid_life = mana, life
    now_ms = 0.0
    same_time = 1e-6

    def _advance(to_ms: float) -> None:
        nonlocal now_ms, mana, life, total_mana_recovered
        span = max(0.0, to_ms - now_ms)
        mana_before = mana
        mana = min(max_mana, mana + mana_rate * span)
        total_mana_recovered += max(0.0, mana - mana_before)
        life = min(max_life, life + life_rate * span)
        for ck in chg_samples:
            chg_samples[ck] += cur_chg[ck] * span
        now_ms = max(now_ms, to_ms)

    def _next_attempt(ts: dict[str, Any]) -> float:
        """When a full trigger can fire without any new event: its cooldown ends, or the resource it lacked is back."""
        if ts["energy"] < ts["energy_threshold"] - 1e-9:
            return math.inf
        at = max(now_ms, ts["ready_at_ms"])
        if ts["requires_charges"] and any(cur_chg[ck] < amt for ck, amt in ts["consumes_charges"].items()):
            return math.inf  # Only another event can bring charges.
        for have, cost, rate, cap in (
            (mana, ts["mana_cost"], mana_rate, max_mana),
            (life, ts["life_cost"] + 1e-6 if ts["life_cost"] > 0 else 0.0, life_rate, max_life),
        ):
            if have < cost:
                if rate <= 0 or cost > cap:
                    return math.inf
                at = max(at, now_ms + max(1.0, (cost - have) / rate))
        return at

    while True:
        at_ms = min(
            [next_cast_ms]
            + [ts["interval_next_ms"] for ts in trig_states if ts["trigger_on"] == "interval"]
            + [_next_attempt(ts) for ts in trig_states]
        )
        if at_ms >= duration_ms - same_time:
            break
        if now_ms < half_ms <= at_ms:
            _advance(half_ms)
            mid_mana, mid_life = mana, life
        _advance(at_ms)

        # (source trigger, hits, crits, ailments by type); the primary skill has no source index.
        pending_events: list[tuple[int | None, float, float, dict[str, float]]] = []
        if next_cast_ms <= now_ms + same_time:
            casts_started += 1
            next_cast_ms = casts_started * cast_interval_ms
            primary_attempted += 1
            if mana < p_mana_cost:
                primary_oom_skips += 1
                if time_to_oom_s is None:
                    time_to_oom_s = round(now_ms / 1000.0, 2)
            elif p_life_cost > 0 and life <= p_life_cost:
                primary_life_skips += 1
            elif p_requires_charges and not _spend_charges(p_cons_charges, required=True):
                primary_charge_skips += 1
            else:
                mana -= p_mana_cost
                life -= p_life_cost
                total_mana_spent += p_mana_cost
                primary_executed += 1
                if not p_requires_charges:
                    _spend_charges(p_cons_charges, required=False)
                _add_charges(p_gen_charges)
                total_damage += p_dmg * p_hits
                min_mana = min(min_mana, mana)
                min_life = min(min_life, life)
                mana_before = mana
                mana = min(max_mana, mana + p_hits * mana_on_hit + p_hits * p_crit * mana_on_crit)
                total_mana_recovered += mana - mana_before
                life = min(max_life, life + p_hits * life_on_hit)
                pending_events.append(
                    (None, p_hits, p_hits * p_crit, _ailment_events(p_hits, p_typed_ail, p_untyped_ail))
                )

        # Process hit/crit/ailment/interval triggers with per-source self-feed isolation (up to 3 cascades).
        # Each event type only feeds triggers listening for that type (a Shock trigger ignores Poison).
        blocked_now: set[tuple[int, str]] = set()
        for cascade in range(3):
            next_events: list[tuple[int | None, float, float, dict[str, float]]] = []
            for ti, ts in enumerate(trig_states):
                ton = ts["trigger_on"]
                # Each hit feeds energy on its own, so several hits at once can each fill the trigger.
                amounts: list[float] = []
                for src_idx, eh, ec, ea in pending_events:
                    if src_idx is not None and src_idx == ti and not ts["can_feed_self"]:
                        continue
                    amount = 0.0
                    if ton == "hit":
                        amount = eh
                    elif ton == "crit":
                        amount = ec
                    elif ton == "ailment":
                        amount = sum(ea.values())
                    elif ton in AILMENT_TYPES:
                        amount = ea.get(ton, 0.0)
                    if amount > 0:
                        amounts += [share * amount / eh for share in _hit_shares(eh)]
                if ton == "interval" and cascade == 0 and ts["interval_next_ms"] <= now_ms + same_time:
                    amounts.append(1.0)
                    ts["interval_next_ms"] += ts["interval_ms"]
                if not amounts:
                    if cascade > 0 or now_ms + same_time < _next_attempt(ts):
                        continue
                    amounts = [0.0]  # A full trigger fires once its cooldown has ended or its mana is back.

                for per_event in amounts:
                    gained = per_event * ts["energy_per_event"]
                    ts["energy_generated"] += gained
                    ts["events_received"] += per_event
                    room = max(0.0, ts["energy_threshold"] - ts["energy"])
                    ts["energy"] += min(gained, room)
                    ts["energy_wasted"] += max(0.0, gained - room)
                    if ts["energy"] < ts["energy_threshold"] - 1e-9:
                        continue
                    block_reason = None
                    if ts["ready_at_ms"] > now_ms + same_time:
                        block_reason = "icd_blocked"
                    elif mana < ts["mana_cost"]:
                        block_reason = "oom_blocked"
                        if time_to_oom_s is None:
                            time_to_oom_s = round(now_ms / 1000.0, 2)
                    elif ts["life_cost"] > 0 and life <= ts["life_cost"]:
                        block_reason = "life_blocked"
                    elif not _spend_charges(ts["consumes_charges"], ts["requires_charges"]):
                        block_reason = "charge_blocked"
                    if block_reason is not None:
                        # Count each moment once, however many hits or cascades re-check it.
                        if (ti, block_reason) not in blocked_now:
                            blocked_now.add((ti, block_reason))
                            ts[block_reason] += 1
                    else:
                        ts["energy"] = 0.0
                        ts["ready_at_ms"] = now_ms + ts["icd_ms"]
                        mana -= ts["mana_cost"]
                        life -= ts["life_cost"]
                        total_mana_spent += ts["mana_cost"]
                        ts["procs"] += 1
                        _add_charges(ts["generates_charges"])
                        nh = ts["hits_per_proc"]
                        total_damage += ts["base_hit_damage"] * nh
                        next_events.append(
                            (
                                ti,
                                nh,
                                nh * ts["crit_chance"],
                                _ailment_events(nh, ts["typed_ailments"], ts["untyped_ailment"]),
                            )
                        )
            if not next_events:
                break
            pending_events = next_events

        min_mana = min(min_mana, mana)
        min_life = min(min_life, life)
    if now_ms < half_ms:
        _advance(half_ms)
        mid_mana, mid_life = mana, life
    _advance(duration_ms)

    baseline_dps = p_rate * p_hits * p_dmg
    eff_dps = total_damage / duration_s
    mult = (eff_dps / baseline_dps) if baseline_dps > 0 else 1.0

    # Bottleneck diagnosis
    total_oom = primary_oom_skips + sum(t["oom_blocked"] for t in trig_states)
    total_life_oom = primary_life_skips + sum(t["life_blocked"] for t in trig_states)
    total_icd = sum(t["icd_blocked"] for t in trig_states)
    total_chg_block = primary_charge_skips + sum(t["charge_blocked"] for t in trig_states)
    inactive_triggers = [t["name"] for t in trig_states if t["procs"] == 0]
    if total_oom > 0 and total_oom >= total_life_oom:
        diagnosis = "Mana starved"
    elif total_life_oom > 0:
        diagnosis = "Life starved"
    elif total_chg_block > 0:
        diagnosis = "Charge limited"
    elif total_icd > 0 and all(t["icd_blocked"] >= max(1, t["procs"]) for t in trig_states):
        diagnosis = "ICD capped"
    elif trig_states and len(inactive_triggers) == len(trig_states):
        diagnosis = "Energy gain limited"
    elif trig_states and inactive_triggers:
        diagnosis = f"Partial loop — inactive trigger(s): {', '.join(inactive_triggers)}"
    else:
        diagnosis = "Sustainable loop"
    # Nothing ran out yet, but a pool that keeps falling through the second half will.
    drain_notes: list[str] = []
    if diagnosis == "Sustainable loop":
        for pool, mid, end, full in (("mana", mid_mana, mana, max_mana), ("life", mid_life, life, max_life)):
            lost = mid - end
            if lost > 0.05 * full:
                empty_s = duration_s + end / (lost / (duration_s / 2.0))
                diagnosis = f"Draining {pool}"
                drain_notes.append(f"{pool.capitalize()} keeps falling ({end:.0f} of {full:.0f} left after {duration_s:g}s) and runs out after about {empty_s:.0f}s of nonstop use.")
                break

    trigger_out = [
        {
            "name": ts["name"],
            "procs": ts["procs"],
            "sustained_procs_per_sec": round(ts["procs"] / duration_s, 3),
            "icd_blocked_ticks": ts["icd_blocked"],
            "oom_blocked_ticks": ts["oom_blocked"],
            "life_blocked_ticks": ts["life_blocked"],
            "charge_blocked_ticks": ts["charge_blocked"],
            "energy_generated": round(ts["energy_generated"], 1),
            "energy_wasted_at_cap": round(ts["energy_wasted"], 1),
            "trigger_on": ts["trigger_on"],
            "events_received": round(ts["events_received"], 2),
        }
        for ts in trig_states
    ]

    notes: list[str] = drain_notes
    if primary_oom_skips > 0:
        notes.append(f"Primary skill skipped {primary_oom_skips}/{primary_attempted} casts due to insufficient mana (first OOM at {time_to_oom_s}s).")
    if primary_life_skips > 0:
        notes.append(f"Primary skill skipped {primary_life_skips}/{primary_attempted} casts due to insufficient life for life cost.")
    if primary_charge_skips > 0:
        notes.append(f"Primary skill skipped {primary_charge_skips}/{primary_attempted} casts due to missing required charges.")
    for ts in trigger_out:
        if ts["icd_blocked_ticks"] > ts["procs"]:
            notes.append(f"'{ts['name']}' hit its internal cooldown repeatedly ({ts['icd_blocked_ticks']} blocked attempts) — energy generation outpaces ICD.")
        if ts["procs"] == 0:
            notes.append(f"'{ts['name']}' never reached energy threshold ({ts['energy_generated']} energy generated).")
        if ts["trigger_on"] in AILMENT_TYPES and ts["events_received"] == 0 and (p_untyped_ail > 0 or p_typed_ail):
            notes.append(
                f"'{ts['name']}' listens for {ts['trigger_on']} but no {ts['trigger_on']} events were produced; "
                "set primary_skill.ailment_type or ailment_chances (untyped ailments only feed trigger_on='ailment')."
            )
    if not notes:
        notes.append("Loop sustained for the full simulation window without mana starvation or charge dry spells.")

    return {
        "duration_s": duration_s,
        "tick_ms": tick_ms,
        "primary_skill": {
            "name": p_name,
            "casts_attempted": primary_attempted,
            "casts_executed": primary_executed,
            "oom_skips": primary_oom_skips,
            "life_skips": primary_life_skips,
            "charge_skips": primary_charge_skips,
            "uptime_pct": round((primary_executed / max(1, primary_attempted)) * 100.0, 1),
        },
        "triggers": trigger_out,
        "resources": {
            "min_mana": round(min_mana, 1),
            "end_mana": round(mana, 1),
            "mana_spent_per_sec": round(total_mana_spent / duration_s, 1),
            "mana_recovered_per_sec": round(total_mana_recovered / duration_s, 1),
            "time_to_oom_s": time_to_oom_s,
            "min_life": round(min_life, 1),
            "end_life": round(life, 1),
        },
        "charges": {
            "avg_frenzy": round(chg_samples["frenzy"] / duration_ms, 2),
            "avg_power": round(chg_samples["power"] / duration_ms, 2),
            "avg_endurance": round(chg_samples["endurance"] / duration_ms, 2),
        },
        "damage": {
            "total_damage": round(total_damage, 1),
            "baseline_primary_dps": round(baseline_dps, 1),
            "effective_dps": round(eff_dps, 1),
            "effective_dps_multiplier": round(mult, 2),
        },
        "bottleneck_diagnosis": diagnosis,
        "notes": notes,
        "assumed_defaults": assumed_defaults,
        "defaulted_inputs": defaulted_inputs,
        "input_clamps": input_clamps,
    }
