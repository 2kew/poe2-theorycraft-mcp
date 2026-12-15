"""Discrete-time (33ms server tick) combat, trigger-energy, charge, and resource loop simulator."""

from __future__ import annotations

import math
from typing import Any

# Upper bound on primary casts per second: keeps the per-tick cast loop bounded for absurd inputs.
MAX_CASTS_PER_SEC = 200.0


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


def _typed_ailments(spec: dict[str, Any], generic_chance: float, inherit: dict[str, float] | None = None) -> tuple[dict[str, float], float]:
    """Return ({ailment_type: chance}, untyped_chance) for a skill/trigger spec.

    ``ailment_chances`` ({"poison": 0.6, "shock": 20}) wins; otherwise ``ailment_type`` labels the
    generic ``ailment_chance``; otherwise the chance is untyped (only feeds trigger_on="ailment").
    """
    raw = spec.get("ailment_chances")
    if isinstance(raw, dict) and raw:
        typed = {}
        for k, v in raw.items():
            key = str(k).strip().lower()
            if key not in AILMENT_TYPES:
                raise ValueError(f"Unknown ailment type '{k}'. Use one of {AILMENT_TYPES}.")
            typed[key] = _norm_prob(v)
        return typed, 0.0
    a_type = spec.get("ailment_type")
    if a_type:
        key = str(a_type).strip().lower()
        if key not in AILMENT_TYPES:
            raise ValueError(f"Unknown ailment type '{a_type}'. Use one of {AILMENT_TYPES}.")
        return {key: generic_chance}, 0.0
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
    """Simulate continuous combat over `duration_s` to verify trigger loops, ICDs, charges, and sustain."""
    duration_s = max(1.0, min(120.0, float(duration_s)))
    tick_ms = max(10, min(100, int(tick_ms)))
    dt = tick_ms / 1000.0
    duration_ms = duration_s * 1000.0
    # Cover the whole window: the last (possibly partial) tick still processes events before duration_ms.
    total_ticks = max(1, int(math.ceil(duration_ms / tick_ms - 1e-9)))

    p = primary_skill or {}
    p_name = str(p.get("name", "Primary Skill"))
    input_clamps: list[str] = []
    raw_rate = _num_or(p, "casts_per_sec", 2.0)
    if math.isnan(raw_rate):
        raise ValueError("primary_skill.casts_per_sec must be a number.")
    p_rate = max(0.05, min(MAX_CASTS_PER_SEC, raw_rate))
    if p_rate != raw_rate:
        input_clamps.append(f"primary_skill.casts_per_sec {raw_rate:g} clamped to {p_rate:g}")
    p_hits = max(1.0, _num_or(p, "hits_per_cast", 1.0))
    assumed_defaults: list[str] = []
    if p.get("crit_chance") is None:
        assumed_defaults.append("primary_skill.crit_chance missing -> assumed 25%")
    if p.get("ailment_chance") is None and not p.get("ailment_chances"):
        assumed_defaults.append("primary_skill.ailment_chance missing -> assumed 35% untyped")
    # An explicit 0 (e.g. a non-crit build) is respected: only a missing value uses the default.
    p_crit = _norm_prob(p.get("crit_chance") if p.get("crit_chance") is not None else 0.25)
    p_ailment = _norm_prob(p.get("ailment_chance") if p.get("ailment_chance") is not None else 0.35)
    p_typed_ail, p_untyped_ail = _typed_ailments(p, p_ailment)
    p_mana_cost = max(0.0, _num_or(p, "mana_cost", 25.0))
    p_life_cost = max(0.0, _num_or(p, "life_cost", 0.0))
    p_dmg = max(0.0, _num_or(p, "base_hit_damage", 1000.0))
    p_gen_charges = {str(k).lower(): float(v) for k, v in (p.get("generates_charges") or {}).items()}
    p_cons_charges = {str(k).lower(): float(v) for k, v in (p.get("consumes_charges") or {}).items()}
    p_req_raw = p.get("requires_charges")
    if isinstance(p_req_raw, str) and p_req_raw.strip():
        rk = p_req_raw.strip().lower().replace("_charge", "").replace("charges", "").replace("charge", "")
        if rk and rk not in p_cons_charges:
            p_cons_charges[rk] = 1.0
        p_requires_charges = True
    elif isinstance(p_req_raw, (list, tuple, set)):
        for item in p_req_raw:
            rk = str(item).strip().lower().replace("_charge", "").replace("charges", "").replace("charge", "")
            if rk and rk not in p_cons_charges:
                p_cons_charges[rk] = 1.0
        p_requires_charges = True
    else:
        p_requires_charges = bool(p_req_raw)

    res = resources or {}
    max_mana = max(1.0, _num_or(res, "max_mana", 800.0))
    mana = max(0.0, min(max_mana, _num_or(res, "starting_mana", max_mana)))
    mana_regen = _num_or(res, "mana_regen_per_sec", 40.0)
    mana_leech = _num_or(res, "mana_leech_per_sec", 0.0)
    mana_on_hit = _num_or(res, "mana_on_hit", 0.0)
    mana_on_crit = _num_or(res, "mana_on_crit", 0.0)

    max_life = max(1.0, _num_or(res, "max_life", 2000.0))
    life = max(1.0, min(max_life, _num_or(res, "starting_life", max_life)))
    life_regen = _num_or(res, "life_regen_per_sec", 50.0)
    life_leech = _num_or(res, "life_leech_per_sec", 0.0)
    life_on_hit = _num_or(res, "life_on_hit", 0.0)

    chg = charges or {}
    max_chg = {
        "frenzy": int(chg.get("max_frenzy", 3)),
        "power": int(chg.get("max_power", 3)),
        "endurance": int(chg.get("max_endurance", 3)),
    }
    cur_chg: dict[str, float] = {
        "frenzy": float(min(max_chg["frenzy"], int(chg.get("starting_frenzy", 0)))),
        "power": float(min(max_chg["power"], int(chg.get("starting_power", 0)))),
        "endurance": float(min(max_chg["endurance"], int(chg.get("starting_endurance", 0)))),
    }
    chg_acc = {"frenzy": 0.0, "power": 0.0, "endurance": 0.0}

    trig_states: list[dict[str, Any]] = []
    for idx, t in enumerate(triggers or []):
        t_on = str(t.get("trigger_on", "hit")).lower()
        if t_on not in ("hit", "crit", "ailment", "interval") + AILMENT_TYPES:
            raise ValueError(
                f"Unsupported trigger_on '{t_on}'. Use hit, crit, ailment, interval, or one of {AILMENT_TYPES}."
            )
        t_ail = _norm_prob(t.get("ailment_chance")) if t.get("ailment_chance") is not None else p_ailment
        t_typed, t_untyped = _typed_ailments(t, t_ail, inherit=p_typed_ail if p_typed_ail else None)
        if not t_typed and t.get("ailment_chance") is None and t.get("ailment_type") is None:
            t_untyped = p_untyped_ail
        trig_states.append(
            {
                "name": str(t.get("name", f"Trigger {idx+1}")),
                "trigger_on": t_on,
                "energy_per_event": max(0.0, float(t.get("energy_per_event", 20.0))),
                "energy_threshold": max(1.0, float(t.get("energy_threshold", 100.0))),
                "icd_ms": max(0.0, float(t.get("icd_ms", 150.0))),
                "mana_cost": max(0.0, float(t.get("mana_cost", 0.0))),
                "life_cost": max(0.0, float(t.get("life_cost", 0.0))),
                "base_hit_damage": max(0.0, float(t.get("base_hit_damage", 0.0))),
                "hits_per_proc": max(1.0, float(t.get("hits_per_proc", 1.0))),
                "crit_chance": _norm_prob(t.get("crit_chance")) if t.get("crit_chance") is not None else p_crit,
                "typed_ailments": t_typed,
                "untyped_ailment": t_untyped,
                "generates_charges": {str(k).lower(): float(v) for k, v in (t.get("generates_charges") or {}).items()},
                "consumes_charges": {str(k).lower(): float(v) for k, v in (t.get("consumes_charges") or {}).items()},
                "requires_charges": bool(t.get("requires_charges", False)),
                "can_feed_self": bool(t.get("can_feed_self", False)),
                "interval_ms": max(50.0, float(t.get("interval_ms", 1000.0))),
                # runtime state
                "energy": 0.0,
                "cooldown_rem_ms": 0.0,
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
    # Hard per-tick bound (rate is clamped above, so this never binds except for float noise).
    max_casts_per_tick = int(math.ceil(p_rate * dt)) + 1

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

    def _add_charges(gen_map: dict[str, float], mult: float = 1.0) -> None:
        for ck, amt in gen_map.items():
            ck_norm = ck.replace("_charge", "").replace("charges", "").replace("charge", "")
            if ck_norm.endswith("s") and ck_norm not in cur_chg:
                ck_norm = ck_norm[:-1]
            if ck_norm not in cur_chg:
                continue
            chg_acc[ck_norm] += amt * mult
            whole = int(chg_acc[ck_norm])
            if whole > 0:
                chg_acc[ck_norm] -= whole
                cur_chg[ck_norm] = min(float(max_chg[ck_norm]), cur_chg[ck_norm] + whole)

    def _spend_charges(cons_map: dict[str, float], required: bool) -> bool:
        for ck, amt in cons_map.items():
            ck_norm = ck.replace("_charge", "").replace("charges", "").replace("charge", "")
            if ck_norm.endswith("s") and ck_norm not in cur_chg:
                ck_norm = ck_norm[:-1]
            if ck_norm in cur_chg and required and cur_chg[ck_norm] < amt:
                return False
        for ck, amt in cons_map.items():
            ck_norm = ck.replace("_charge", "").replace("charges", "").replace("charge", "")
            if ck_norm.endswith("s") and ck_norm not in cur_chg:
                ck_norm = ck_norm[:-1]
            if ck_norm in cur_chg:
                cur_chg[ck_norm] = max(0.0, cur_chg[ck_norm] - amt)
        return True

    def _ailment_events(hits: float, typed: dict[str, float], untyped: float) -> dict[str, float]:
        out = {k: hits * v for k, v in typed.items() if v > 0}
        if untyped > 0:
            out["untyped"] = hits * untyped
        return out

    for tick_idx in range(total_ticks):
        now_ms = tick_idx * tick_ms
        window_end_ms = min(now_ms + tick_ms, duration_ms)
        tick_dt = (window_end_ms - now_ms) / 1000.0

        # Passive regen & leech (the final tick may be partial)
        m_gain = (mana_regen + mana_leech) * tick_dt
        mana_before = mana
        mana = min(max_mana, mana + m_gain)
        total_mana_recovered += max(0.0, mana - mana_before)

        life = min(max_life, life + (life_regen + life_leech) * tick_dt)

        for ts in trig_states:
            if ts["cooldown_rem_ms"] > 0:
                ts["cooldown_rem_ms"] = max(0.0, ts["cooldown_rem_ms"] - tick_ms)

        hit_events = 0.0
        crit_events = 0.0
        ail_events: dict[str, float] = {}

        # Primary skill casts: every cast scheduled inside [now, window_end) happens this tick, each paying
        # its own resource cost; their hits/crits/typed ailments are aggregated for the trigger pass.
        casts_this_tick = 0
        while next_cast_ms < window_end_ms - 1e-6 and casts_this_tick < max_casts_per_tick:
            casts_this_tick += 1
            primary_attempted += 1
            cast_at_ms = max(float(now_ms), next_cast_ms)
            next_cast_ms += cast_interval_ms
            if mana < p_mana_cost:
                primary_oom_skips += 1
                if time_to_oom_s is None:
                    time_to_oom_s = round(cast_at_ms / 1000.0, 2)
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
                _add_charges(p_gen_charges, mult=1.0)
                total_damage += p_dmg * p_hits
                hit_events += p_hits
                crit_events += p_hits * p_crit
                for a_key, a_val in _ailment_events(p_hits, p_typed_ail, p_untyped_ail).items():
                    ail_events[a_key] = ail_events.get(a_key, 0.0) + a_val

        # Process hit/crit/ailment/interval triggers with per-source self-feed isolation (up to 3 cascades).
        # Each event type only feeds triggers listening for that type (a Shock trigger ignores Poison).
        pending_events: list[tuple[int | None, float, float, dict[str, float]]] = [
            (None, hit_events, crit_events, ail_events)
        ]
        blocked_this_tick: set[tuple[int, str]] = set()
        for cascade in range(3):
            if cascade == 0 and hit_events > 0:
                onhit_m = hit_events * mana_on_hit + crit_events * mana_on_crit
                if onhit_m > 0:
                    mb = mana
                    mana = min(max_mana, mana + onhit_m)
                    total_mana_recovered += max(0.0, mana - mb)
                life = min(max_life, life + hit_events * life_on_hit)

            next_events: list[tuple[int | None, float, float, dict[str, float]]] = []
            for ti, ts in enumerate(trig_states):
                ton = ts["trigger_on"]
                ev = 0.0
                for src_idx, eh, ec, ea in pending_events:
                    if src_idx is not None and src_idx == ti and not ts["can_feed_self"]:
                        continue
                    if ton == "hit":
                        ev += eh
                    elif ton == "crit":
                        ev += ec
                    elif ton == "ailment":
                        ev += sum(ea.values())
                    elif ton in AILMENT_TYPES:
                        ev += ea.get(ton, 0.0)
                if ton == "interval" and cascade == 0:
                    # interval_ms >= 50 and tick_ms <= 100, so at most a few iterations per tick.
                    while ts["interval_next_ms"] < window_end_ms - 1e-6:
                        ev += 1.0
                        ts["interval_next_ms"] += ts["interval_ms"]

                if ev > 0:
                    gained = ev * ts["energy_per_event"]
                    ts["energy_generated"] += gained
                    ts["events_received"] += ev
                    room = max(0.0, ts["energy_threshold"] - ts["energy"])
                    ts["energy"] += min(gained, room)
                    ts["energy_wasted"] += max(0.0, gained - room)
                elif cascade > 0:
                    continue

                if ts["energy"] >= ts["energy_threshold"] - 1e-9:
                    block_reason = None
                    if ts["cooldown_rem_ms"] > 0:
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
                        # Count each blocked tick once, however many cascades re-check it.
                        if (ti, block_reason) not in blocked_this_tick:
                            blocked_this_tick.add((ti, block_reason))
                            ts[block_reason] += 1
                    else:
                        ts["energy"] = 0.0
                        ts["cooldown_rem_ms"] = ts["icd_ms"]
                        mana -= ts["mana_cost"]
                        life -= ts["life_cost"]
                        total_mana_spent += ts["mana_cost"]
                        ts["procs"] += 1
                        _add_charges(ts["generates_charges"], mult=1.0)
                        total_damage += ts["base_hit_damage"] * ts["hits_per_proc"]
                        nh = ts["hits_per_proc"]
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
        for ck in chg_samples:
            chg_samples[ck] += cur_chg[ck]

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

    notes: list[str] = []
    if primary_oom_skips > 0:
        notes.append(f"Primary skill skipped {primary_oom_skips}/{primary_attempted} casts due to insufficient mana (first OOM at {time_to_oom_s}s).")
    if primary_life_skips > 0:
        notes.append(f"Primary skill skipped {primary_life_skips}/{primary_attempted} casts due to insufficient life for life cost.")
    if primary_charge_skips > 0:
        notes.append(f"Primary skill skipped {primary_charge_skips}/{primary_attempted} casts due to missing required charges.")
    for ts in trigger_out:
        if ts["icd_blocked_ticks"] > ts["procs"]:
            notes.append(f"'{ts['name']}' hit its internal cooldown repeatedly ({ts['icd_blocked_ticks']} blocked ticks) — energy generation outpaces ICD.")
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
            "avg_frenzy": round(chg_samples["frenzy"] / total_ticks, 2),
            "avg_power": round(chg_samples["power"] / total_ticks, 2),
            "avg_endurance": round(chg_samples["endurance"] / total_ticks, 2),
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
        "input_clamps": input_clamps,
    }
