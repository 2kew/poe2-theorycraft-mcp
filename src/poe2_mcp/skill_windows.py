"""Damage a skill deals when the player can only act for part of each fight cycle.

PoB2's main output shows one stat set of a skill back to back. A skill such as Essence Drain keeps its debuff in a
second stat set, so its headline (combined_dps) misses most of the damage. ``measure_window`` reads every stat set of
the main skill and each curse the build casts on a disposable copy, then ranks rotations that fit the time the player
gets to act. It never changes the build it was given or the meaning of combined_dps.
"""

from __future__ import annotations

import math
from typing import Any

_EPS = 1e-9


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _r(v: float | None, nd: int = 3) -> float | None:
    return None if v is None else round(v, nd)


def needs_window_check(stats: dict[str, Any] | None) -> bool:
    """True when the main skill has another stat set, the only case where its headline can miss a damage part."""
    offense = (stats or {}).get("offense") or {}
    return len(offense.get("available_stat_sets") or []) > 1


def _main_parts(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Hit and debuff parts of the main skill, each taken from one stat set so no damage is counted twice."""
    main = [r for r in rows if r.get("role") == "main" and r.get("matches", True)]
    current = next((r for r in main if r.get("current")), main[0] if main else None)
    hit_row = max((r for r in main if (_num(r.get("hit_dps")) or 0) > 0), key=lambda r: _num(r["hit_dps"]) or 0, default=None)
    dot_row = max((r for r in main if (_num(r.get("dot_dps")) or 0) > 0), key=lambda r: _num(r["dot_dps"]) or 0, default=None)
    time = _num((hit_row or dot_row or current or {}).get("action_time"))
    per_use = None
    if hit_row:
        speed = _num(hit_row.get("uses_per_second"))
        per_use = (_num(hit_row["hit_dps"]) or 0) / speed if speed and speed > 0 else None
    return {
        "current": current,
        "hit_row": hit_row,
        "dot_row": dot_row,
        "action_time": time,
        "per_use_hit": per_use,
        "dot_dps": _num(dot_row.get("dot_dps")) if dot_row else 0.0,
        "dot_duration": _num(dot_row.get("duration")) if dot_row else None,
        "mana_per_use": _num((hit_row or dot_row or current or {}).get("mana_cost")) or 0.0,
    }


def has_missed_part(rows: list[dict[str, Any]]) -> bool:
    """True when a stat set other than the shown one deals a damage part (hit or debuff) the shown set lacks."""
    parts = _main_parts(rows)
    cur = parts["current"]
    if not cur:
        return False
    cur_hit = (_num(cur.get("hit_dps")) or 0) > 0
    cur_dot = (_num(cur.get("dot_dps")) or 0) > 0
    return bool((parts["hit_row"] and not cur_hit) or (parts["dot_row"] and not cur_dot))


def _dot_uptime(app_times: list[list[float]], duration: float, period: float) -> float:
    """Share of a steady cycle the debuff is up, refreshed at each use (one instance, no extra stacks)."""
    cycle = len(app_times) * period
    times = [i * period + t for i, group in enumerate(app_times) for t in group]
    if not times or duration <= 0:
        return 0.0
    intervals = zip(times, times[1:] + [times[0] + cycle])
    return min(1.0, sum(min(duration, b - a) for a, b in intervals) / cycle)


def _rotation(
    name: str,
    parts: dict[str, Any],
    active: float,
    period: float,
    curse: dict[str, Any] | None = None,
    blend: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One rotation: uses per window, damage split, time and mana. ``blend`` are the parts without the curse."""
    t_m = parts["action_time"]
    out: dict[str, Any] = {"rotation": name, "feasible": False, "dps": None}
    # Only combine views known to describe the same cast, never alternate attack modes.
    if parts["skill"] != "Essence Drain":
        out["unknown"] = "These stat sets may be alternative modes. Verify which effects occur on one use."
        return out
    if any((_num((row or {}).get("cooldown")) or 0) > 0 for row in (parts["hit_row"], parts["dot_row"], curse)):
        out["unknown"] = "A cooldown restricts these casts. A cooldown-aware rotation is required."
        return out
    if parts["hit_row"] and parts["per_use_hit"] is None:
        out["unknown"] = "Hit rate is unknown, so damage per cast cannot be calculated."
        return out
    if not t_m or t_m <= 0:
        out["unknown"] = "PoB2 gives no action time for the main skill, so uses per window are unknown."
        return out
    if parts["per_use_hit"] is None and not parts["dot_dps"]:
        out["unknown"] = "No stat set of the main skill shows damage."
        return out
    if parts["dot_dps"] and parts["dot_duration"] is None:
        out["unknown"] = "PoB2 gives the debuff no duration, so how long it lasts between windows is unknown."
        return out

    k, t_c, cursed_share, curse_note = 1, 0.0, 1.0, None
    if curse:
        t_c = _num(curse.get("action_time")) or 0.0
        delay = _num(curse.get("curse_delay")) or 0.0
        dur = _num(curse.get("duration"))
        if t_c <= 0 or not dur or dur <= 0:
            out["unknown"] = f"PoB2 gives {curse.get('skill')} no cast time or duration."
            return out
        if t_c + t_m > active + _EPS:
            out["reason"] = f"{curse.get('skill')} ({t_c:.3f} s) and one {parts['skill']} ({t_m:.3f} s) do not fit in {active:g} s."
            return out
        if dur / period > 10000:
            out["unknown"] = "Too many windows per curse refresh to simulate."
            return out
        if dur >= period:
            k = int(dur // period)  # recast every k windows keeps it up: dur >= k * period
        else:
            if not blend or (blend["hit_row"] and blend["per_use_hit"] is None) or (blend["dot_dps"] and not blend["dot_duration"]):
                out["unknown"] = "Short curse requires a complete uncursed measurement."
                return out
            cursed_share = dur / period
        lands = t_c + delay
        curse_note = (
            f"{curse.get('skill')} takes effect {lands:.3f} s after the window starts"
            + (", after the window ends," if lands > active else "")
            + f" and lasts {dur:.3f} s; recast every {k} window(s)."
            + ("" if cursed_share >= 1 else f" It covers only {cursed_share:.0%} of each cycle, so damage is blended with uncursed values.")
        )

    if active / t_m * k > 50000 or not math.isfinite(k * period):
        out["unknown"] = "Too many actions in the requested interval to simulate."
        return out
    windows: list[list[float]] = []
    for j in range(k):
        start = t_c if (curse and j == 0) else 0.0  # the curse goes first in the window that recasts it
        n = int((active - start) / t_m + _EPS)
        windows.append([start + (i + 1) * t_m for i in range(n)])
    uses = sum(len(w) for w in windows) / k
    if uses <= 0:
        out["reason"] = f"One {parts['skill']} ({t_m:.3f} s) does not fit in {active:g} s."
        return out

    def part_values(p: dict[str, Any]) -> tuple[float, float]:
        hit = uses * (p["per_use_hit"] or 0.0) / period
        dot = (p["dot_dps"] or 0.0) * (_dot_uptime(windows, p["dot_duration"], period) if p["dot_dps"] else 0.0)
        return hit, dot

    hit, dot = part_values(parts)
    if cursed_share < 1 and blend:
        hit0, dot0 = part_values(blend)
        hit = hit * cursed_share + hit0 * (1 - cursed_share)
        dot = dot * cursed_share + dot0 * (1 - cursed_share)
    mana = uses * parts["mana_per_use"] + ((_num(curse.get("mana_cost")) or 0.0) / k if curse else 0.0)
    busy = [len(w) * t_m + (t_c if (curse and j == 0) else 0.0) for j, w in enumerate(windows)]
    out.update(
        feasible=True,
        dps=_r(hit + dot, 1),
        hit_dps=_r(hit, 1),
        dot_dps=_r(dot, 1),
        main_uses_per_window=_r(uses, 3),
        curse_every_windows=k if curse else None,
        busiest_window_seconds=_r(max(busy), 3),
        mana_per_window=_r(mana, 1),
        mana_per_second=_r(mana / period, 2),
        dot_uptime=_r(_dot_uptime(windows, parts["dot_duration"], period), 3) if parts["dot_dps"] else None,
    )
    if curse_note:
        out["curse"] = curse_note
    return out


def rank_rotations(
    rows: list[dict[str, Any]],
    uncursed_rows: list[dict[str, Any]] | None = None,
    *,
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
) -> dict[str, Any]:
    """Rank feasible rotations from measured rows (see ``tc_skill_windows``); pure, so it is testable offline."""
    active, period = float(active_seconds), float(period_seconds)
    if not (0 < active <= period < math.inf):
        raise ValueError("active_seconds must be above 0 and at most period_seconds.")
    parts = _main_parts(rows)
    skill = (parts["current"] or {}).get("skill") or "main skill"
    parts["skill"] = skill
    curses = [r for r in rows if r.get("role") == "curse" and r.get("matches", True)]
    bare = None
    if uncursed_rows:
        candidate = _main_parts(uncursed_rows)
        if (candidate["hit_row"] and candidate["dot_row"] and candidate["per_use_hit"] is not None
                and candidate["dot_duration"] and all(r.get("matches", True) and r.get("skill") == skill
                                                      for r in uncursed_rows)):
            bare = {**candidate, "skill": skill}
    rotations = []
    if (skill == "Essence Drain" and not (parts["hit_row"] and parts["dot_row"])) or any(
        not r.get("matches", True) for r in rows
    ) or any(
        c.get("group") == (parts["current"] or {}).get("group") for c in curses
    ):
        rotations.append({"rotation": skill, "feasible": False, "dps": None,
                          "unknown": "Cannot isolate the main hit, debuff and curses. Check stat sets and separate their groups."})
        curses = []
        bare = None
    elif len(curses) > 1:
        rotations.append({"rotation": "Multiple curses", "feasible": False, "dps": None,
                          "unknown": "Cannot attribute all enabled curses to one cast. Test each curse separately."})
    elif curses:
        c = curses[0]
        rotations.append(_rotation(f"{c['skill']} kept up + {skill}", parts, active, period, curse=c, blend=bare))
    if curses:
        if bare:
            rotations.append(_rotation(f"{skill} only, no curse", bare, active, period))
        else:
            rotations.append({
                "rotation": f"{skill} only, no curse", "feasible": False, "dps": None,
                "unknown": "The curse-free hit and debuff were not both measured. No curse-free rate can be quoted.",
            })
    elif not rotations:
        rotations.append(_rotation(f"{skill} only", parts, active, period))
    rotations.sort(key=lambda r: (not r["feasible"], -(r["dps"] or 0)))
    for i, r in enumerate(rotations, 1):
        r["rank"] = i if r["feasible"] else None

    timings = [
        {
            "skill": r.get("skill"),
            "stat_set": r.get("stat_set_label") or r.get("stat_set_index"),
            "action_time": _r(_num(r.get("action_time"))),
            "duration": _r(_num(r.get("duration"))),
            "curse_delay": _r(_num(r.get("curse_delay"))) if r.get("role") == "curse" else None,
            "cooldown": _r(_num(r.get("cooldown"))),
            "mana_cost": _r(_num(r.get("mana_cost")), 1),
        }
        for r in rows
        if r.get("matches", True)
    ]
    sets = [
        {
            "stat_set_index": r.get("stat_set_index"),
            "label": r.get("stat_set_label"),
            "shown": bool(r.get("current")),
            "hit_dps_back_to_back": _r(_num(r.get("hit_dps")), 1),
            "hit_per_use": _r((_num(r.get("hit_dps")) or 0) / _num(r.get("uses_per_second")), 1)
            if (_num(r.get("uses_per_second")) or 0) > 0 else None,
            "dot_dps": _r(_num(r.get("dot_dps")), 1),
        }
        for r in rows
        if r.get("role") == "main"
    ]
    cur = parts["current"] or {}
    assumptions = [
        f"You act for {active:g} s out of every {period:g} s; damage over time keeps running between windows.",
        "Steady state after the opening: every use lands, and the curse is already on the target.",
        "Each use applies or refreshes one debuff; extra debuff stacks are not counted.",
        "The hit comes from one stat set and the debuff from one stat set, so nothing is counted twice.",
        "Mana is spent only in the windows; regeneration and leech are not counted.",
    ]
    if curses:
        lands = min((_num(c.get("action_time")) or 0) + (_num(c.get("curse_delay")) or 0) for c in curses)
        if lands > active:
            assumptions.append(
                f"Opening: the curse takes effect {lands:.3f} s after it is cast, after the first window, so that window's hits are uncursed."
            )
    suggestions = []
    if has_missed_part(rows) and skill == "Essence Drain":
        missing = "debuff" if parts["dot_row"] and not (_num(cur.get("dot_dps")) or 0) > 0 else "hit"
        alt = parts["dot_row"] if missing == "debuff" else parts["hit_row"]
        suggestions.append(
            f"combined_dps counts only the shown {cur.get('stat_set_label') or 'stat'} set of {skill}, not its {missing}. "
            f"Re-measure upgrades with stat_set_index {alt.get('stat_set_index')} ({alt.get('stat_set_label')}) on a copy as well "
            "before trusting a ranking made on the shown set alone."
        )
    if parts["dot_duration"] and parts["dot_duration"] < 2 * period:
        suggestions.append(f"The debuff lasts {parts['dot_duration']:.2f} s. Missing one {period:g} s window can leave a gap.")
    unknown = [r["unknown"] for r in rotations if r.get("unknown")]
    return {
        "skill": skill,
        "window": {"active_seconds": active, "period_seconds": period},
        "timings": timings,
        "stat_sets": sets,
        "rotations": rotations,
        "best": next((r["rotation"] for r in rotations if r["feasible"]), None),
        "assumptions": assumptions,
        "suggestions": suggestions,
        "unknown": unknown,
        "method": "PoB2 main output read per stat set and per curse on a disposable copy; the curse-free figures "
        "come from a second read with the curse's group disabled. combined_dps keeps its meaning.",
    }


def measure_window(
    client: Any,
    build_id: str,
    stats: dict[str, Any] | None,
    *,
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
) -> dict[str, Any]:
    """Rank burst rotations for a build whose main skill splits its damage across stat sets.

    Returns {} with no PoB2 work when the main skill has a single stat set, and {} after one read when no other stat
    set adds a hit or debuff the shown set lacks. The given build is never changed: reads happen on a clone that is
    deleted afterwards.
    """
    if not needs_window_check(stats):
        return {}
    clone = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        first = client.call("skill_windows", build_id=clone)
        rows = first.get("rows") or []
        name = (stats.get("offense") or {}).get("main_skill_name")
        if name != "Essence Drain" and not any(r.get("skill") == "Essence Drain" for r in rows if r.get("role") == "main"):
            return {}
        if not has_missed_part(rows) and not any(not r.get("matches", True) for r in rows):
            if name != "Essence Drain" or all((_main_parts(rows)[k] for k in ("hit_row", "dot_row"))):
                return {}
            return {"skill": name, "best": None, "rotations": [], "unknown": ["Missing Essence Drain hit or debuff measurement."]}
        curse_groups = sorted({r["group"] for r in rows if r.get("role") == "curse"} - {first.get("main_group")})
        uncursed = None
        if curse_groups and not any(r.get("role") == "curse" and r["group"] == first.get("main_group") for r in rows):
            second = client.call("skill_windows", build_id=clone, disable_groups=curse_groups, main_only=True)
            uncursed = second.get("rows") or None
        result = rank_rotations(rows, uncursed, active_seconds=active_seconds, period_seconds=period_seconds)
        result["enemy"] = first.get("enemy")
        mismatched = [r for r in rows if not r.get("matches", True)]
        if mismatched:
            result["unknown"].append(
                "PoB2 did not switch to "
                + ", ".join(f"{r.get('skill')} set {r.get('stat_set_index')}" for r in mismatched)
                + "; those reads were left out."
            )
        return result
    finally:
        client.call("delete_session", build_id=clone)
