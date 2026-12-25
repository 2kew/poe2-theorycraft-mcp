"""Discovery starts with a player's constraints and ends with falsifiable PoB2 comparisons."""
from __future__ import annotations

import inspect
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import Any

from poe2_mcp import db, discovery_setup, drafting, feel_audit, interactions, optimizer, profiles
from poe2_mcp import player_limits as _pl
from poe2_mcp.discovery_experiment import run_experiment
from poe2_mcp.discovery_records import search_discoveries
from poe2_mcp.pob_client import PoB2Client

MODES = {"standard": (1, 0, 0), "creative": (14, 5, 2), "discovery": (20, 5, 3)}
RESEARCH = {
    "mechanics": "Trace a producer to a consumer. Cite the exact condition and distinguish on-hit from on-kill.",
    "uniques": "Find a rule-changing item. Check slot, level, class, affordability and what the player gives up.",
    "scaling": "Find independent scaling axes. Separate additive gains, multipliers, conversions and double counting.",
    "triggers": "Trace a reaction back to its source. Check trigger eligibility, cooldown, resource and first activation.",
}
REVIEW = {
    "optimizer": "Optimize the control and the best distinct mechanisms with the same level and budget. Test real factors on copies.",
    "skeptic": "Try to disprove the winner. Remove each enabler. Check single targets, no kills, defenses, sustain and missing PoB effects.",
}


def _research(conn, role, focus, char, axis):
    if role == "triggers":
        return [{"chain": r["chain"], "tags": r["tags"]} for r in
                interactions.find_mechanic_loops(conn, focus=focus, class_name=char, limit=3)]
    if role == "scaling":
        rows = interactions.find_scaling_stacks(conn, axis or focus, class_name=char, limit=4)["top_stack_pieces"]
    else:
        rows = interactions.find_synergies(conn, focus, class_name=char,
                                           entity_types=["unique"] if role == "uniques" else None, limit=4)["synergies"]
    return [{k: r[k] for k in ("name", "type", "slot_or_asc", "reasons", "scaling_axes", "summary") if r.get(k)} for r in rows]


def investigate(conn: sqlite3.Connection, focus: str, class_name: str = "", role: str = "all", axis: str = "") -> dict[str, Any]:
    """Separate SQLite readers only. Never share a connection or PoB session between threads."""
    focus = focus.strip()
    if not focus or role not in (*RESEARCH, "all"):
        raise ValueError("Give a focus and choose all, mechanics, uniques, scaling or triggers.")
    roles = list(RESEARCH) if role == "all" else [role]
    path = conn.execute("PRAGMA database_list").fetchone()[2]

    def work(key):
        with closing(db.connect_db(path)) as reader:
            return _research(reader, key, focus, class_name or None, axis)

    if path and len(roles) > 1 and not conn.in_transaction:
        with ThreadPoolExecutor(max_workers=len(roles)) as pool:
            leads = dict(zip(roles, pool.map(work, roles)))
    else:
        leads = {key: _research(conn, key, focus, class_name or None, axis) for key in roles}
    return {
        "focus": focus, "axis": axis or focus,
        "independent_briefs": [{"role": key, "task": RESEARCH[key], "leads": leads[key],
                                "tool_args": dict(focus=focus, class_name=class_name, role=key, axis=axis)}
                               for key in roles],
        "after_research": REVIEW,
        "method": "These are independent index searches. Treat each match as a lead. If authorized, assign the briefs separately, then optimize and challenge the results.",
    }


def _readings(stats: dict, level: int) -> dict:
    offense = stats["offense"]
    metric, dps = feel_audit.select_dps_metric(offense)
    sustain = feel_audit.sustained_dps_estimate(offense, stats["defense"], dps, metric, level)
    return {"metric": metric, "dps": round(dps, 3), "sustained_dps": sustain["sustained_dps"],
            "mana_cost": offense.get("mana_cost"), "life_cost": offense.get("life_cost")}


def _support_candidates(conn, skill, level, blocked=frozenset()):
    profile = profiles.campaign_state(level)[0] if level < 65 else None
    cap = optimizer.resolve_support_tier_cap(None, profile)
    pool = optimizer._filter_compatible_supports(conn, [skill], set(), set(), True, None, cap)
    return [s for s in pool if s not in drafting._FLASK_SUPPORTS and s not in blocked and drafting._support_usable(s, level)]


def _ranked(client, conn, class_name, level, limits, **kwargs):
    """rank_main_skills rows the player's no_minions / no_totems allow, and the excluded names with reasons."""
    params = inspect.signature(drafting.rank_main_skills).parameters
    if limits and "player_limits" in params:
        kwargs["player_limits"] = limits
    rank = drafting.rank_main_skills(client, conn, class_name, level, **kwargs)
    excluded = {}
    if any(limits.get(k) for k in _pl.EXCLUSION_LIMITS):
        for key in ("skills", "with_weapons_unusual_for_the_class", "shortlist"):
            kept = []
            for r in rank.get(key) or []:
                name = r.get("skill") if isinstance(r, dict) else r
                if reason := _pl.excluded_skill(str(name or ""), limits, conn):
                    excluded[str(name)] = reason
                else:
                    kept.append(r)
            if key in rank:
                rank[key] = kept
    return rank, excluded


def _shortlist(concepts: list[dict], ids: list[str], count: int) -> list[dict]:
    """Always retain the control, then favor diverse eligible anchors over repeated variants."""
    if not count or not concepts:
        return []
    by_id = {c["id"]: c for c in concepts}
    pool = [by_id[key] for key in ids if key in by_id] + concepts
    pool.sort(key=lambda c: not c.get("test", {}).get("pob_measurable", True))
    chosen = [concepts[0]]
    for key in ("skill", "family", "id"):
        for c in pool:
            if len(chosen) >= count:
                return chosen
            if c[key] not in {r[key] for r in chosen}:
                chosen.append(c)
    return chosen


def _hit_losses(base, changed):
    """Compare actual hit limits, retaining missing data as unknown."""
    limits = changed.get("hit_limits", {})
    return {kind: {"from": before, "to": after, "loss_pct": round(100 * (before - after) / before, 1)}
            for kind, before in base.get("hit_limits", {}).items()
            if before and before > 0 and (after := limits.get(kind)) is not None and 0 <= after < before}


def comparison(found):
    """Show what equipping both changes buys over the best simpler alternative."""
    variants = found.get("variants", {})
    issues = {key: notes for key, v in variants.items()
              if (notes := v.get("blocking") or v.get("feasibility", {}).get("issues"))}
    out = {"issues": issues} if issues else {}
    if (found.get("status") != "measured" or not found.get("interaction")
            or not {"baseline", "a", "b", "both"} <= variants.keys()):
        return {**out, "outcome": "inconclusive"}

    base, pair = variants["baseline"], variants["both"]
    if issues:
        out["measurement"] = "bare_prototype"
    out["hit_losses_vs_baseline"] = _hit_losses(base, pair)
    for metric in ("raw", "sustained"):
        field = metric + "_dps"
        simpler = ("baseline", "a", "b")
        if any(variants[k].get(field) is None for k in (*simpler, "both")):
            continue
        best = max(simpler, key=lambda k: variants[k][field])
        before = variants[best][field]
        delta = round(pair[field] - before, 1)  # The worker exposes tenths of a DPS point.
        reading = found["interaction"].get(metric)
        if not reading or reading.get("withheld"):
            continue
        tolerance = max(0.1, reading.get("tolerance", 0))
        out[metric] = {
            "best_simpler_arm": best, "simpler_dps": before, "both_dps": pair[field],
            "hit_losses_vs_simpler": _hit_losses(variants[best], pair),
            "extra_dps": delta,
            "extra_pct": round(delta / before * 100, 2) if before > 0 else None,
            "beats_simpler": delta > tolerance,
        }
    if "sustained" not in out:
        out["outcome"] = "sustain_unknown"
    elif not out["sustained"]["beats_simpler"]:
        out["outcome"] = "no_sustained_advantage"
    elif found["interaction"]["sustained"].get("label") == "more_than_independent":
        out["outcome"] = "above_independent_expectation"
    else:
        out["outcome"] = "sustained_gain"
    return out


def _pair_test(client, conn, build, factors):
    """Keep the complete experiment available via test_interaction, but return a compact search result."""
    found = run_experiment(client, build, *factors, conn=conn)
    interaction = found.get("interaction") or {}
    summary = comparison(found)
    measured = {"status": found.get("status", "invalid"), "factors": factors, "comparison": summary}
    if interaction:
        measured["arms"] = {key: {k: v[k] for k in ("raw_dps", "sustained_dps")} for key, v in
                            found["variants"].items() if key in ("baseline", "a", "b", "both")}
        measured["gain"] = found["uplift_over_baseline"]["both"]
        if all(v["sustained_dps"] is not None for v in measured["arms"].values()):
            best = max(measured["arms"], key=lambda key: measured["arms"][key]["sustained_dps"])
            measured["best_sustained_arm"] = best
            measured["best_sustained_factors"] = [f for i, f in zip(("a", "b"), factors) if best in (i, "both")]
        for metric in ("raw", "sustained"):
            reading = interaction.get(metric) or {}
            measured[metric] = {k: reading[k] for k in ("label", "excess_vs_multiplicative_pct_of_baseline",
                                                        "withheld") if k in reading}
    else:
        blockers = [note for v in found.get("variants", {}).values() for note in v.get("blocking", [])]
        measured["reason"] = (blockers or found.get("caveats") or [found.get("message") or found.get("error")])[0]
    if found.get("cleanup", {}).get("not_deleted"):
        measured["cleanup_warning"] = True
    risks = [note for note in found.get("caveats", []) if "more than" in note or "warnings" in note or "ignores" in note]
    if summary.get("issues"):
        risks.insert(0, "Resolve setup requirements before relying on the comparison.")
    if risks:
        measured["cautions"] = risks[:2]
    return measured


def _factors(concept, eligible, ascendancy):
    factors = []
    for change in concept.get("interventions", []):
        kind, name = change["kind"], change["name"]
        if kind == "support" and name in eligible:
            factors.append({"kind": kind, "name": name})
        elif kind == "unique":
            factors.append({"kind": kind, "name": name, "slot": change["slot"]})
        elif kind == "passive" or (kind == "ascendancy_passive" and ascendancy and change.get("ascendancy") == ascendancy):
            factors.append({"kind": "passives", "nodes": [change["node_id"]]})
    return factors[:2]


def _snapshot(client, conn, row, class_name, ascendancy, level, concept, optimize, blocked=frozenset()):
    """Measure on a disposable bare character, with the same weapon class as the initial ranking.

    `blocked` supports (the player's no_minions / no_totems) are never linked, fitted or used as a comparison."""
    avoid = drafting._FLASK_SUPPORTS | frozenset(blocked)
    skill = row["skill"]
    bases = drafting._weapon_for(conn, row["weapon"], level)
    build = client.call("create_build", class_name=class_name, ascendancy=ascendancy or None, level=level,
                        config=profiles.campaign_state(level)[1], name="Discovery control", build_id=None)["build_id"]
    try:
        if bases:
            client.call("equip_item", build_id=build, slot_name="Weapon 1", raw_text=drafting._typical_weapon(conn, bases[0], level))
        if shield := drafting.typical_off_hand(conn, row, level):
            client.call("equip_item", build_id=build, slot_name="Weapon 2", raw_text=shield)
        stats = drafting._set_skill(client, build, None, [skill], level)
        index = drafting._index_of(client, build, skill)
        result = {"id": concept["id"], "skill": skill, "base": next(iter(bases), None),
                  "baseline": _readings(stats, level), "interaction": "untested"}
        if row.get("setup_requirement"):
            result["setup_requirement"] = row["setup_requirement"]
        eligible = _support_candidates(conn, skill, level, blocked)
        factors = _factors(concept, eligible, ascendancy)
        result["setup_factors"] = list(factors)
        if conditions := concept.get("test", {}).get("conditions"):
            result["conditions_to_verify"] = conditions
            result["scope"] = "Setup measured without forcing these conditions. Confirm actual uptime separately."
        if (len(factors) != len(concept.get("interventions", []))
                or not concept.get("test", {}).get("pob_measurable", True)):
            result.update(hypothesis_only=True, interaction="hypothesis only, setup requires a manual comparison")
            return result
        if not optimize and factors:
            # A lone intervention is A. A matched support supplies an independent B to test it against.
            if len(factors) < 2:
                benchmark = optimizer.optimize_supports(client, conn, build, group_index=index, top_n=5,
                    max_candidates=30, progression_profile=profiles.campaign_state(level)[0] if level < 65 else None,
                    exclude_supports=avoid)
                match = next((s["name"] for s in benchmark["top_supports"] if s["name"] in eligible
                              and s["name"] != factors[0].get("name") and s.get("works_with_skill")), None)
                if match:
                    factors.append({"kind": "support", "name": match})
                    result["comparison_support"] = match
            if len(factors) == 2:
                comparison = _pair_test(client, conn, build, factors)
                result["factor_test"] = comparison
                if not comparison.get("arms"):
                    result["hypothesis_only"] = True
                result["interaction"] = "PoB factors only" if comparison.get("arms") else "inconclusive"
                if any(f["kind"] == "passives" for f in factors):
                    result["travel_warning"] = "Includes connecting passives. Shared travel can change both gains. Verify on a cost-matched tree."
        pinned = [f["name"] for f in result["setup_factors"] if f["kind"] == "support"]
        if not optimize:
            if factors and not result.get("factor_test", {}).get("arms"):
                result["hypothesis_only"] = True
            if pinned:
                linked = drafting._set_skill(client, build, index, [skill, *pinned], level)
                discovery_setup.verify(linked, [f for f in factors if f.get("name") in pinned], skill)
                result["with_support"] = _readings(linked, level)
        else:
            setup = discovery_setup.validate(conn, factors)
            if setup:
                discovery_setup.seed(client, conn, build, setup, level, drafting.ranked_weapon_class(row["weapon"]))
                index = drafting._index_of(client, build, skill)
                applied = drafting._set_skill(client, build, index, [skill, *pinned], level)
                discovery_setup.verify(applied, setup, skill)
                result["setup_reading"] = _readings(applied, level)
            profile = profiles.campaign_state(level)[0] if level < 65 else None
            fitted = optimizer.optimize_supports(client, conn, build, group_index=index, top_n=3, max_candidates=40,
                                                 fill_slots=2 - len(pinned), progression_profile=profile,
                                                 exclude_supports=avoid) if len(pinned) < 2 else {}
            picks = [r["name"] for r in fitted.get("recommended_added_links") or []]
            links = pinned + picks
            result["links"] = links
            result["candidates_tested"] = fitted.get("candidates_tested", 0)
            if len(links) == 2:
                if pinned:
                    drafting._set_skill(client, build, index, [skill], level)
                result["link_test"] = _pair_test(client, conn, build, [{"kind": "support", "name": s} for s in links])
            final = drafting._set_skill(client, build, index, [skill, *links], level)
            discovery_setup.verify(final, setup + [{"kind": "support", "name": s} for s in picks], skill)
            result["linked"] = _readings(final, level)
            result["interaction"] = "setup retained, verify conditions and repeat on full gear"
        return result
    finally:
        client.call("delete_session", build_id=build)

def _quality(probe):
    # A missing sustainable metric is normal for minions and damage over time.
    trial = probe.get("factor_test", {})
    if trial.get("arms") and not probe.get("travel_warning") and not trial.get("cautions"):
        arm = "a" if probe.get("comparison_support") else "both"
        if (value := trial["arms"][arm]["sustained_dps"]) is not None:
            return value
    reading = probe.get("with_support", probe.get("baseline", {}))
    v = reading.get("sustained_dps")
    return reading.get("dps", 0) if v is None else v


def _same_draft(a, b):
    if a["skill"] != b["skill"]:
        return False
    left, right = a["setup_factors"], b["setup_factors"]
    if left == right:
        return True
    # Two supports reach this point only after the experiment verified both orders.
    # Preserve ordering for gear and passive paths, which can alter the retained setup.
    return (len(left) == 2 and all(f["kind"] == "support" for f in left)
            and left == right[::-1])


def _finalists(concepts, probes, limit):
    """Retain a benchmark and spend the other slots on different lines of play."""
    viable = {p["id"]: p for p in probes if "baseline" in p and not p.get("hypothesis_only") and not p.get("blocked_support")}
    options = [c for c in concepts if c["id"] in viable]
    if not options or not limit:
        return []
    best = max((_quality(p) for p in viable.values()), default=0) or 1
    # Only the original control has a reserved slot. Rank substitutes normally if it failed.
    selected = [options.pop(0)] if options[0]["id"] == concepts[0]["id"] else []
    while options and len(selected) < limit:
        def score(c):
            probe = viable[c["id"]]
            comparison = probe.get("factor_test", {}).get("comparison", {})
            # A test support added as a benchmark is not part of the proposed build.
            redundant = not probe.get("comparison_support") and comparison.get("outcome") == "no_sustained_advantage"
            return (not probe.get("setup_requirement"),
                    not redundant,
                    c["family"] not in {s["family"] for s in selected},
                    c["skill"] not in {s["skill"] for s in selected},
                    _quality(viable[c["id"]]) / best +
                    viable[c["id"]].get("research_priority", {}).get("score", c["discovery_score"]) / 100)
        pick = max(options, key=score)
        selected.append(pick)
        options.remove(pick)
    return selected


def _prior(terms):
    prior = {}
    for term in dict.fromkeys(t for t in terms if t):
        found = search_discoveries(term, limit=3)
        if not found.get("ok"):
            return {"error": found.get("error"), "results": list(prior.values())}
        for row in found["results"]:
            prior[row["id"]] = {k: row[k] for k in ("id", "title", "patch", "status")}
    return {"results": list(prior.values())[:8], "use": "Check the patch and setup before relying on a match. Retest past failures only if assumptions changed."}


def _special(rank: dict, mode: str, constraints: dict, limits: dict, exclusion: dict) -> dict:
    """The answer for a named skill that is granted, socketed, triggered or bound from a monster. The variations a player can choose
    between are its payloads or monsters, so those are the candidates instead of support experiments on a bare gem."""
    level = constraints["level"]
    row = next(iter(rank["skills"]), None)
    base = {k: v for k, v in dict(class_name=constraints["class_name"], level=level, main_skill=constraints["main_skill"], weapon_type=constraints["weapon_type"],
                                  ascendancy=constraints["ascendancy"], price="cheap" if level < 85 else "medium", player_limits=dict(limits) if limits else None).items() if v}
    if row:
        base.update(row["draft_with"])
        constraints = {**constraints, "main_skill": base["main_skill"]}
    options = [{"payload": o["skill"], "compared_with_the_best": o["compared_with_the_best"]} for o in ((row or {}).get("socketed_skill") or {}).get("compared") or []]
    options += [{"payload": m["name"], "damage_each": m["damage_each"], "found_in": m["found_in"]} for m in ((row or {}).get("monster") or {}).get("alternatives") or []]
    others = [{**o, "draft_args": {**base, "payload": o["payload"]}} for o in options if o["payload"] != base.get("payload")]
    return {
        "ok": True, "mode": mode, "constraints": constraints, "shortlist": rank["shortlist"], **exclusion, **({"benchmark": row} if row else {}),
        "finalists": [{"skill": row["skill"] if row else constraints["main_skill"], "draft_args": base}, *[{"skill": f"{base['main_skill']} + {o['payload']}", **o} for o in others[:3]]],
        **({"not_measurable": rank["not_measurable"]} if rank.get("not_measurable") else {}),
        "scope": "A bare character with a plain weapon. The tree, supports and gear change the numbers, so draft before choosing.",
        "next": "Pass draft_args to draft_stage. Draft one alternative too and compare them at the same level and price. Then look for interactions with find_synergies "
                "and check each one with test_interaction on the drafted build.",
    }


def _unarmed(rank: dict, mode: str, constraints: dict, limits: dict, exclusion: dict) -> dict:
    """The answer for a player who holds no weapon and named no skill: the strongest skills that work that way. Factor tests compare
    weapons and links, so the choice here is between the skills."""
    level = constraints["level"]
    base = {k: v for k, v in dict(class_name=constraints["class_name"], level=level, weapon_type="Unarmed", ascendancy=constraints["ascendancy"],
                                  price="cheap" if level < 85 else "medium", player_limits=dict(limits) if limits else None).items() if v}
    rows = [r for r in rank["skills"] if not any(r.get(k) for k in ("attributes_missing", "needs_resource", "needs_setup"))] or rank["skills"]
    if not rows:
        return {"ok": False, "mode": mode, "constraints": constraints, "not_measurable": rank.get("not_measurable", []), **exclusion,
                "message": "No skill this character can use at this level works with bare hands."}
    return {
        "ok": True, "mode": mode, "constraints": {**constraints, "weapon_type": "Unarmed"}, "shortlist": rank["shortlist"], **exclusion, "benchmark": rows[0],
        "finalists": [{"skill": r["skill"], "draft_args": {**base, **(r.get("draft_with") or {"main_skill": r["skill"]})}} for r in rows[:4]],
        "scope": "Bare hands with Hollow Palm Technique, or a skill that needs no weapon. No supports, tree or gear yet, so draft before choosing.",
        "next": "Pass draft_args to draft_stage. Draft two of them and compare at the same level and price.",
    }


def discover(client: PoB2Client, conn: sqlite3.Connection, class_name: str, level: int, *, weapon_type: str = "",
             main_skill: str = "", playstyle: str = "", ascendancy: str = "", mode: str = "creative", focus: str = "", no_uniques: bool = False,
             player_limits: dict[str, Any] | None = None) -> dict:
    """`player_limits` (normalized or raw) keep no_uniques, no_minions (no_pets) and no_totems through ranking, concepts,
    their interventions, the supports prototypes test against and the finalists' fitted links."""
    mode = mode.strip().lower()
    if mode not in MODES or not class_name.strip() or not 1 <= level <= 100:
        raise ValueError("Choose standard, creative or discovery, a class, and a level from 1 to 100.")
    limits = _pl.normalize_limits(player_limits)
    no_uniques = no_uniques or bool(limits.get("no_uniques"))
    excluding = limits.get("no_swap") or any(limits.get(k) for k in _pl.EXCLUSION_LIMITS)
    count, budget, winners = MODES[mode]
    kind = "minion" if main_skill.strip().casefold() in {"minions", "minion", "summoner", "minion army"} else None
    if kind and limits.get("no_minions"):
        raise ValueError("The player wants no minions or pets, so a minion build is ruled out. Change the limit or the request.")
    if kind:
        main_skill = ""
    if main_skill.strip() and (reason := _pl.excluded_skill(main_skill.strip(), limits, conn)):
        raise ValueError(f"{reason} Pick another main skill or change the limit.")
    blocked = _pl.excluded_supports(limits, conn)
    rank, excluded = _ranked(client, conn, class_name, level, limits, ascendancy=ascendancy or None,
                             weapon_type=weapon_type, playstyle=playstyle, main_skill=main_skill, top=40, **({"kind": kind} if kind else {}))
    rows = rank["skills"] + rank.get("with_weapons_unusual_for_the_class", [])
    constraints = dict(class_name=class_name, ascendancy=ascendancy, level=level, main_skill=main_skill,
                       weapon_type=rank.get("weapon_type", "" if rank.get("off_hand") == "Shield" else weapon_type), playstyle=rank.get("playstyle", ""))
    exclusion = ({"excluded_by_player_limits": [{"name": k, "reason": v} for k, v in excluded.items()][:20],
                  "excluded_count": len(excluded)} if excluding else {})
    if resolved := rank.get("skill_name_resolved"):
        exclusion["skill_name_resolved"] = resolved
    if rank.get("weapon_type") == "Unarmed" and not rank.get("special"):
        return _unarmed(rank, mode, constraints, limits, exclusion)
    if rank.get("special"):
        return _special(rank, mode, {**constraints, "weapon_type": weapon_type}, limits, exclusion)
    if not rows:
        return {"ok": False, "mode": mode, "constraints": constraints, "not_measurable": rank.get("not_measurable", []), **exclusion,
                "message": "No measured match. Check the weapon, gem unlock and damage PoB2 omits. Preserve the player's choice."}
    if main_skill:
        constraints["main_skill"] = rows[0]["skill"]
    common = {"ok": True, "mode": mode, "constraints": constraints, "shortlist": rank.get("shortlist", []), **exclusion}
    if mode == "standard":
        return {**common, "benchmark": next((r for r in rows if not any(r.get(k) for k in
                    ("attributes_missing", "needs_resource", "needs_setup"))), rows[0]), "next": "Use draft_stage to check the benchmark."}

    from poe2_mcp.discovery_concepts import generate_concepts

    plan = generate_concepts(conn, ranked_rows=rows, **constraints, mode=mode, limit=count, focus=focus,
                             **({"player_limits": limits} if excluding else {}))
    pool = plan["concepts"]
    if excluding:
        from poe2_mcp.discovery_concepts import limit_reason

        # The control (index 0) passed the ranking filter; recheck the rest in case concepts bypassed it.
        pool = pool[:1] + [c for c in pool[1:] if not limit_reason(conn, c, limits)]
    if no_uniques:
        pool = [c for c in pool if not any(f.get("kind") == "unique" for f in
                (c.get("interventions") or [c.get("intervention") or {}]))]
    candidates = _shortlist(pool, plan.get("prototype_ids", []), budget)
    indexed = {r["skill"]: r for r in rows}
    prior = _prior([focus, *[c["skill"] for c in candidates]])

    def measure(c, optimize=False):
        try:
            measured = _snapshot(client, conn, indexed[c["skill"]], class_name, ascendancy, level, c, optimize, blocked)
            if not optimize:
                trial = measured.get("factor_test", {})
                extra = (trial.get("sustained") or {}).get("excess_vs_multiplicative_pct_of_baseline")
                if (measured.get("travel_warning") or trial.get("cautions") or measured.get("comparison_support")
                        or measured.get("setup_requirement") or measured.get("conditions_to_verify")
                        or trial.get("comparison", {}).get("outcome") == "no_sustained_advantage"):
                    extra = None
                measured["research_priority"] = {
                    "potential": c["discovery_score"], "measured_excess_pct": extra,
                    "score": round(min(100, max(0, c["discovery_score"] + max(-15, min(15, extra or 0))))),
                }
            return measured
        except (RuntimeError, ValueError, StopIteration) as exc:
            # Preserve independently tested results, never turn a failed probe into a zero.
            return {"id": c["id"], "skill": c["skill"], "error": type(exc).__name__,
                    "next": "Could not measure this setup. Check the skill, weapon and supports in draft_stage."}

    probes = [measure(c) for c in candidates]
    # Rank the reserves too, but run the expensive pass only until we fill the requested slots.
    finalists = _finalists(candidates, probes, len(candidates))
    optimized = []
    for c in finalists:
        if len(optimized) >= winners:
            break
        probe = next(p for p in probes if p["id"] == c["id"])
        # Other draft inputs are fixed by this request and its single ranked weapon per skill.
        if any(_same_draft(r, probe) for r in optimized):
            probe["next"] = "A finalist already uses this draft. See its measurements."
            continue
        result = measure(c, True)
        if result.get("error") or result.get("hypothesis_only"):
            probe["hypothesis_only"] = True
            probe["next"] = "Setup could not be retained. Check the point budget, gear and support eligibility."
            continue
        for key in ("factor_test", "travel_warning", "comparison_support"):
            if key in probe:
                result[key] = probe[key]
        if excluding and (bad := [s for s in [*result.get("links", []), *(f.get("name", "") for f in result.get("setup_factors", []))]
                                      if _pl.excluded_skill(s, limits, conn)]):
            probe["hypothesis_only"] = True
            probe["next"] = f"Dropped: {', '.join(bad)} breaks the player's limits."
            continue
        result["requirements"] = c.get("requirements", [])
        measured_weapon = drafting.ranked_weapon_class(indexed[result["skill"]]["weapon"])
        if measured_weapon == "any":
            measured_weapon = constraints["weapon_type"]
        if indexed[result["skill"]].get("off_hand") == "Shield":
            measured_weapon += " and shield"
        result["draft_args"] = {k: v for k, v in dict(class_name=class_name, level=level, main_skill=result["skill"],
                                                       weapon_type=measured_weapon, ascendancy=ascendancy,
                                                       price="cheap", discovery_factors=result["setup_factors"],
                                                       stage_type="campaign_early" if level <= 33 else
                                                       "campaign_late" if level < 65 else "early_maps" if level < 85 else "endgame").items() if v}
        if limits:
            result["draft_args"]["player_limits"] = dict(limits)
        optimized.append(result)
    # Put actionable results first even when a client truncates a long discovery response.
    plan.pop("concepts")
    response = {**common, "finalists": optimized, "prototypes": probes, **plan, "mode": mode, "prior_research": prior,
                "prototype_ids": [c["id"] for c in candidates],
                "scope": "Bare characters with a typical weapon. Costs and stats will change with a full tree and gear. Linked DPS tests only those links. Treat all other interactions and pack coverage as hypotheses.",
                "next": "Use draft_args to compare finalists, adding the chosen ascendancy. Keep discovery_factors, check the actual links, then run test_interaction. "
                        "The drafted build already has its discovery_factors, so test those on a draft made without them, and test only new changes on the drafted build. "
                        "Grade survival and sustain separately from discovery potential."}
    if len(optimized) < winners:
        response["finalist_shortfall"] = winners - len(optimized)
        response["next"] = ("Inspect prototype blockers. Test missing setups manually before recommending them. "
                            + (response["next"] if optimized else "No full draft was selected."))
    if mode == "discovery" and candidates:
        row = indexed[candidates[0]["skill"]]
        axis = next((tag for tag in ("minion", "projectile", "ailment") if tag in row["tags"]), "crit")
        response["research"] = investigate(conn, focus or row["skill"], class_name, axis=axis)
    response["concepts"] = pool
    return response
