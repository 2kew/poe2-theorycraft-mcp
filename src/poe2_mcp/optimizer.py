"""Live PoB2-backed optimizers for support gems, passive tree nodes, and slot uniques."""

from __future__ import annotations

import json
import re
import sqlite3
from functools import lru_cache
from typing import Any

from poe2_mcp.config import POB2_SRC_DIR

from poe2_mcp.db import get_reachable_notables_and_keystones, search_uniques
from poe2_mcp.interactions import find_synergies
from poe2_mcp.pob_client import PoB2Client


def _checked_objective(value: str, choices: tuple[str, ...]) -> str:
    name = value.strip().lower()
    if name not in choices:
        raise ValueError(f"Unknown objective {value!r}. Choose from {', '.join(choices)}.")
    return name


@lru_cache(maxsize=1)
def _vendor_gem_tiers() -> dict[str, int]:
    """Gem name -> PoB2 ``Tier`` read (read-only) from vendor Gems.lua; fallback for indexes built before gem_tier existed."""
    path = POB2_SRC_DIR / "Data" / "Gems.lua"
    out: dict[str, int] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for block in re.split(r"\n\t\[\"", text):
        m_name = re.search(r'\bname = "((?:[^"\\]|\\.)*)"', block)
        m_tier = re.search(r"\bTier = (\d+)", block)
        if m_name and m_tier:
            name, tier = m_name.group(1).lower(), int(m_tier.group(1))
            # Some names have several variants (e.g. a hidden Tier 0 one): prefer a known positive tier.
            cur = out.get(name)
            if cur is None or (cur <= 0 < tier):
                out[name] = tier
    return out


def _support_tier_map(conn: sqlite3.Connection) -> dict[str, int]:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    if "crafting_level" in cols and "gem_tier" in cols:
        rows = conn.execute(
            "SELECT name, crafting_level, gem_tier FROM gems WHERE gem_type = 'Support'"
        ).fetchall()
        tiers = {
            str(r[0]).lower(): int(r[1] or 0) if int(r[1] or 0) > 0 else int(r[2] or 0)
            for r in rows
        }
        if any(tiers.values()):
            return tiers
    if "gem_tier" in cols:
        rows = conn.execute("SELECT name, gem_tier FROM gems WHERE gem_type = 'Support'").fetchall()
        tiers = {str(r[0]).lower(): int(r[1] or 0) for r in rows}
        if any(tiers.values()):
            return tiers
    return _vendor_gem_tiers()


def resolve_support_tier_cap(max_support_tier: int | None, progression_profile: str | None) -> int | None:
    """Explicit cap wins; otherwise use the campaign profile's ``max_support_tier`` (None = uncapped)."""
    if max_support_tier is not None:
        return int(max_support_tier)
    if progression_profile:
        from poe2_mcp.profiles import PROGRESSION_PROFILES

        prof = PROGRESSION_PROFILES.get(progression_profile)
        if prof is None:
            raise ValueError(
                f"Unknown progression_profile '{progression_profile}'. Valid: {sorted(PROGRESSION_PROFILES)}"
            )
        cap = prof.get("max_support_tier")
        return int(cap) if cap is not None else None
    return None


def _rank_compatible_supports(
    conn: sqlite3.Connection,
    active_gem_names: list[str],
    existing_support_names: set[str],
    all_used_support_names: set[str],
    enforce_unique_supports: bool,
    max_candidates: int | None,
    max_support_tier: int | None = None,
    tier_excluded: list[str] | None = None,
) -> tuple[list[str], int]:
    active_skill_types: set[str] = set()
    active_tags: set[str] = set()
    for gname in active_gem_names:
        row = conn.execute(
            "SELECT skill_types_json, tags_json FROM gems WHERE LOWER(name) = ? AND unique_triggered = 0 LIMIT 1",
            (gname.strip().lower(),),
        ).fetchone()
        if row:
            active_skill_types.update(json.loads(row["skill_types_json"]))
            active_tags.update(json.loads(row["tags_json"]))

    existing_families: set[str] = set()
    for sname in existing_support_names:
        row = conn.execute(
            "SELECT gem_families_json FROM gems WHERE LOWER(name) = ? LIMIT 1",
            (sname.strip().lower(),),
        ).fetchone()
        if row:
            existing_families.update(f.lower() for f in json.loads(row["gem_families_json"]))

    gem_cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    avail_clause = " AND availability != 'retired_or_unavailable'" if "availability" in gem_cols else ""
    rows = conn.execute(
        f"""
        SELECT name, tags_json, require_skill_types_json, exclude_skill_types_json, gem_families_json, stats_text
        FROM gems
        WHERE gem_type = 'Support' AND unique_triggered = 0{avail_clause}
        ORDER BY name
        """
    ).fetchall()

    tiers = _support_tier_map(conn) if max_support_tier is not None else {}
    scored: list[tuple[int, str]] = []
    for r in rows:
        name = r["name"]
        nl = name.lower()
        if nl in existing_support_names:
            continue
        # Tier 0 includes Lineage supports. Only positive tiers establish that
        # a gem can be cut with the campaign's available Uncut Support Gems.
        if max_support_tier is not None and not (1 <= tiers.get(nl, 0) <= max_support_tier):
            if tier_excluded is not None:
                tier_excluded.append(name)
            continue
        if enforce_unique_supports and nl in all_used_support_names:
            continue
        fams = {f.lower() for f in json.loads(r["gem_families_json"])}
        if fams.intersection(existing_families):
            continue

        req = set(json.loads(r["require_skill_types_json"]))
        exc = set(json.loads(r["exclude_skill_types_json"]))
        sup_tags = set(json.loads(r["tags_json"]))

        if active_skill_types:
            if exc and exc.intersection(active_skill_types):
                continue
            if req and not req.intersection(active_skill_types):
                continue

        # Prioritize actual damage/ailment/speed/crit/gem-level supports so max_candidates never drops top links
        st_lower = (r["stats_text"] or "").lower()
        tier_score = 3 if name.endswith(" III") else (2 if name.endswith(" II") else 1)
        overlap = len(sup_tags.intersection(active_tags))
        power_bonus = 0
        for kw, pts in (
            ("+%_final", 12),
            ("damage", 8),
            ("poison", 10),
            ("bleed", 8),
            ("ignite", 8),
            ("ailment", 8),
            ("speed", 6),
            ("crit", 6),
            ("gem_level", 10),
            ("additional", 6),
        ):
            if kw in st_lower:
                power_bonus += pts
        scored.append((power_bonus + overlap * 6 + tier_score, name))

    scored.sort(key=lambda x: (-x[0], x[1]))
    total_eligible = len(scored)
    # max_candidates=None (default) evaluates every compatible support: the keyword prior above is only
    # an ordering hint and previously pushed real links (Cold Attunement, Rapid Attacks I) past the cut.
    limit = None if max_candidates is None or int(max_candidates) <= 0 else int(max_candidates)
    return [name for _, name in scored[:limit]], total_eligible


def _filter_compatible_supports(
    conn: sqlite3.Connection,
    active_gem_names: list[str],
    existing_support_names: set[str],
    all_used_support_names: set[str],
    enforce_unique_supports: bool,
    max_candidates: int | None,
    max_support_tier: int | None = None,
) -> list[str]:
    selected, _ = _rank_compatible_supports(
        conn,
        active_gem_names,
        existing_support_names,
        all_used_support_names,
        enforce_unique_supports=enforce_unique_supports,
        max_candidates=max_candidates,
        max_support_tier=max_support_tier,
    )
    return selected


def optimize_supports(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    group_index: int = 1,
    objective: str = "combined_dps",
    top_n: int = 10,
    enforce_unique_supports: bool = True,
    max_candidates: int | None = None,
    fill_slots: int = 0,
    max_support_tier: int | None = None,
    progression_profile: str | None = None,
    max_mana_cost: float | None = None,
) -> dict[str, Any]:
    """Evaluate compatible support gems in live PoB2 and optionally build a multi-support link.

    ``max_candidates`` None (default) evaluates every compatible support. ``max_support_tier`` or a
    campaign ``progression_profile`` excludes supports above the obtainable Uncut Support tier.
    ``max_mana_cost`` drops supports whose resulting per-use mana cost exceeds the budget from the
    ranking and from ``fill_slots`` picks (they are still reported in ``mana_rejected``).
    """
    objective = _checked_objective(
        objective, ("combined_dps", "dps", "total_dps", "full_dps", "bleed_dps", "ignite_dps", "poison_dps", "efficiency")
    )
    tier_cap = resolve_support_tier_cap(max_support_tier, progression_profile)
    st_resp = client.call("get_stats", build_id=build_id)
    stats = st_resp["stats"]
    skills = stats.get("skills", [])
    target_grp = next((g for g in skills if g["index"] == group_index), None)
    if not target_grp:
        raise ValueError(f"Skill group {group_index} not found in build '{build_id}'.")

    active_names = [g["name"] for g in target_grp.get("gems", []) if not g.get("support") and g.get("name")]
    existing_supports = {g["name"].lower() for g in target_grp.get("gems", []) if g.get("support") and g.get("name")}
    all_used = {
        g["name"].lower()
        for grp in skills
        for g in grp.get("gems", [])
        if g.get("support") and g.get("name")
    }

    tier_excluded: list[str] = []
    candidates, total_eligible = _rank_compatible_supports(
        conn,
        active_names,
        existing_supports,
        all_used,
        enforce_unique_supports=enforce_unique_supports,
        max_candidates=max_candidates,
        max_support_tier=tier_cap,
        tier_excluded=tier_excluded,
    )

    eval_res = client.call(
        "eval_supports",
        build_id=build_id,
        group_index=group_index,
        candidates=candidates,
    )
    rows = eval_res.get("results", [])

    def _objective_delta(r: dict[str, Any]) -> float:
        obj = objective.lower()
        if obj == "total_dps":
            val = float(r.get("delta_total_dps", 0.0))
        elif obj == "full_dps":
            val = float(r.get("delta_full_dps", 0.0))
        elif obj == "bleed_dps":
            val = float(r.get("delta_bleed_dps", 0.0))
        elif obj == "ignite_dps":
            val = float(r.get("delta_ignite_dps", 0.0))
        elif obj == "poison_dps":
            val = float(r.get("delta_poison_dps", 0.0))
        elif obj == "efficiency":
            d_dps = float(r.get("delta_combined_dps", 0.0))
            d_mana = max(1.0, float(r.get("delta_mana_cost", 0.0)) + 1.0)
            val = d_dps / d_mana
        else:
            val = float(r.get("delta_combined_dps", 0.0))
        return val

    def _is_useful(r: dict[str, Any]) -> bool:
        # "Useful" follows the chosen objective (a poison-DPS support with no hit-DPS change still counts).
        return bool(r.get("applied")) or abs(_objective_delta(r)) > 1e-6

    def _score_row(r: dict[str, Any]) -> tuple[int, float]:
        return (1 if _is_useful(r) else 0, _objective_delta(r))

    def _mana_ok(r: dict[str, Any]) -> bool:
        if max_mana_cost is None:
            return True
        return float(r.get("mana_cost", 0.0) or 0.0) <= float(max_mana_cost) + 1e-9

    for r in rows:
        r["within_mana_budget"] = _mana_ok(r)
    mana_rejected = [r["name"] for r in rows if not r["within_mana_budget"]]

    ranked = sorted((r for r in rows if r["within_mana_budget"]), key=_score_row, reverse=True)
    useful = [r for r in ranked if _is_useful(r)]
    top_results = (useful if useful else ranked)[:top_n]

    recommended_link: list[dict[str, Any]] | None = None
    if fill_slots > 0 and active_names:
        # Iteratively pick non-overlapping best supports on a cloned temp build
        clone = client.call("clone_build", source_build_id=build_id)
        tmp_id = clone["build_id"]
        try:
            chosen_gems: list[dict[str, Any]] = []
            for g in target_grp.get("gems", []):
                if g.get("name"):
                    entry: dict[str, Any] = {
                        "name": g["name"],
                        "level": g.get("level", 20),
                        "quality": g.get("quality", 0),
                    }
                    if g.get("stat_set_index") is not None:
                        entry["stat_set_index"] = g["stat_set_index"]
                    if g.get("skill_part") is not None:
                        entry["skill_part"] = g["skill_part"]
                    chosen_gems.append(entry)
            chosen_names = {g["name"].lower() for g in chosen_gems}
            chosen_families: set[str] = set()
            for nm in chosen_names:
                row = conn.execute("SELECT gem_families_json FROM gems WHERE LOWER(name) = ? LIMIT 1", (nm,)).fetchone()
                if row:
                    chosen_families.update(f.lower() for f in json.loads(row["gem_families_json"]))

            picked_steps: list[dict[str, Any]] = []
            for _ in range(fill_slots):
                step_cands = _filter_compatible_supports(
                    conn,
                    active_names,
                    chosen_names,
                    (all_used | chosen_names) if enforce_unique_supports else chosen_names,
                    enforce_unique_supports=enforce_unique_supports,
                    max_candidates=max_candidates,
                    max_support_tier=tier_cap,
                )
                if not step_cands:
                    break
                step_eval = client.call(
                    "eval_supports",
                    build_id=tmp_id,
                    group_index=group_index,
                    candidates=step_cands,
                )
                step_ranked = sorted(step_eval.get("results", []), key=_score_row, reverse=True)
                best = next(
                    (
                        r
                        for r in step_ranked
                        if (r.get("applied") or _objective_delta(r) > 0)
                        and r["name"].lower() not in chosen_names
                        and _mana_ok(r)
                    ),
                    None,
                )
                if not best or _score_row(best)[1] <= 0:
                    break
                fam_row = conn.execute(
                    "SELECT gem_families_json, natural_max_level FROM gems WHERE LOWER(name) = ? LIMIT 1",
                    (best["name"].lower(),),
                ).fetchone()
                lvl = int(fam_row["natural_max_level"]) if fam_row else 1
                if fam_row:
                    chosen_families.update(f.lower() for f in json.loads(fam_row["gem_families_json"]))
                chosen_names.add(best["name"].lower())
                chosen_gems.append({"name": best["name"], "level": lvl})
                picked_steps.append(best)
                client.call(
                    "set_skill_group",
                    build_id=tmp_id,
                    group_index=group_index,
                    label=target_grp.get("label", ""),
                    slot=target_grp.get("slot"),
                    gems=chosen_gems,
                    set_as_main=True,
                    include_in_full_dps=target_grp.get("include_in_full_dps", False),
                    main_active_skill=target_grp.get("main_active_skill", 1),
                )
            recommended_link = picked_steps
        finally:
            try:
                client.call("delete_session", build_id=tmp_id)
            except Exception:
                pass

    return {
        "build_id": build_id,
        "group_index": group_index,
        "active_skills": active_names,
        "objective": objective,
        "total_eligible_candidates": total_eligible,
        "evaluated_candidates": len(rows),
        "truncated_count": max(0, total_eligible - len(rows)),
        "candidates_tested": len(rows),
        "support_tier_cap": tier_cap,
        "tier_excluded": sorted(tier_excluded),
        "max_mana_cost": max_mana_cost,
        "mana_rejected": sorted(mana_rejected),
        "baseline": eval_res.get("baseline", {}),
        "top_supports": top_results,
        "recommended_added_links": recommended_link,
    }


def optimize_passives(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    max_distance: int = 7,
    objective: str = "balanced",
    top_n: int = 15,
    max_candidates: int = 45,
) -> dict[str, Any]:
    """Find reachable Notables/Keystones/Ascendancy nodes and rank them by live PoB2 deltas per point."""
    objective = _checked_objective(objective, ("balanced", "dps", "combined_dps", "full_dps", "ehp", "max_hit"))
    st_resp = client.call("get_stats", build_id=build_id)
    stats = st_resp["stats"]
    char = stats["character"]
    alloc_ids = char.get("allocated_node_ids", [])
    asc_name = char.get("ascendancy_name") or ""
    if asc_name == "None":
        asc_name = ""

    reachable = get_reachable_notables_and_keystones(
        conn,
        alloc_ids,
        max_distance=max_distance,
        ascendancy_name=asc_name or None,
    )
    # Filter to Notables/Keystones/Sockets (skip small Ascendancy travel nodes)
    reachable = [
        r for r in reachable
        if r["node_type"] in ("Notable", "Keystone", "Socket")
    ]
    # Prioritize Keystones, Ascendancy Notables, and close Tree Notables over Sockets
    reachable.sort(
        key=lambda r: (
            0 if r["ascendancy"] else (1 if r["node_type"] == "Keystone" else (2 if r["node_type"] == "Notable" else 3)),
            r["distance"],
            r["name"],
        )
    )
    candidates = reachable[:max_candidates]
    cand_ids = [c["id"] for c in candidates]
    stats_by_id = {c["id"]: c["stats"] for c in candidates}

    if not cand_ids:
        return {
            "build_id": build_id,
            "objective": objective,
            "candidates_tested": 0,
            "top_nodes": [],
        }

    eval_res = client.call("eval_passives", build_id=build_id, candidate_ids=cand_ids)
    base = eval_res.get("baseline", {})
    base_dps = max(1.0, float(base.get("combined_dps") or 1.0))
    base_ehp = max(1.0, float(base.get("total_ehp") or 1.0))
    base_mhit = max(1.0, float(base.get("phys_max_hit") or 1.0))

    obj = objective.lower()
    enriched: list[dict[str, Any]] = []
    for r in eval_res.get("results", []):
        pts = max(1, int(r.get("points_cost") or 1))
        pct_dps = (float(r.get("delta_combined_dps", 0.0)) / base_dps) * 100.0
        pct_ehp = (float(r.get("delta_ehp", 0.0)) / base_ehp) * 100.0
        pct_mhit = (float(r.get("delta_phys_max_hit", 0.0)) / base_mhit) * 100.0

        if obj in ("dps", "combined_dps"):
            score = float(r.get("dps_per_point", 0.0))
        elif obj == "full_dps":
            score = float(r.get("delta_full_dps", 0.0)) / pts
        elif obj == "ehp":
            score = float(r.get("ehp_per_point", 0.0))
        elif obj == "max_hit":
            score = float(r.get("delta_phys_max_hit", 0.0)) / pts
        else:
            score = (pct_dps + 0.8 * pct_ehp + 0.5 * pct_mhit) / pts

        enriched.append(
            {
                **r,
                "pct_ehp": round(pct_ehp, 2),
                "pct_max_hit": round(pct_mhit, 2),
                "score": round(score, 3),
                "stats": stats_by_id.get(r["node_id"], []),
            }
        )

    enriched.sort(key=lambda x: -x["score"])
    return {
        "build_id": build_id,
        "objective": objective,
        "baseline": base,
        "candidates_tested": len(enriched),
        "top_nodes": enriched[:top_n],
    }


def rank_uniques_for_slot(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    slot_name: str,
    synergy_query: str | None = None,
    objective: str = "balanced",
    top_n: int = 10,
    max_candidates: int = 35,
) -> dict[str, Any]:
    """Rank unique items valid for an equipment slot using live PoB2 calculations."""
    objective = _checked_objective(objective, ("balanced", "dps", "combined_dps", "ehp"))
    slot_norm = slot_name.strip()
    db_slot_filter = slot_norm.replace(" 2", " 1") if slot_norm in ("Ring 2", "Flask 2", "Charm 2", "Charm 3") else slot_norm
    if slot_norm == "Weapon 1 Swap":
        db_slot_filter = "Weapon 1"
    elif slot_norm == "Weapon 2 Swap":
        db_slot_filter = "Weapon 2"

    # For weapon slots, infer equipped weapon type or main skill's weapon_types
    weapon_class_filter: set[str] = set()
    if db_slot_filter in ("Weapon 1", "Weapon 2"):
        st_resp = client.call("get_stats", build_id=build_id)
        eq = st_resp["stats"].get("equipment", {})
        cur_item = eq.get(slot_norm) or eq.get(db_slot_filter)
        if cur_item and cur_item.get("type"):
            weapon_class_filter.add(cur_item["type"].lower())
        main_sk = st_resp["stats"].get("offense", {}).get("main_skill_name")
        if main_sk and db_slot_filter == "Weapon 1":
            grow = conn.execute(
                "SELECT weapon_types FROM gems WHERE LOWER(name) = ? LIMIT 1",
                (main_sk.lower(),),
            ).fetchone()
            if grow and grow["weapon_types"]:
                for wt in grow["weapon_types"].split(", "):
                    if wt.strip():
                        weapon_class_filter.add(wt.strip().lower())

    chosen: dict[str, dict[str, Any]] = {}
    if synergy_query:
        syn = find_synergies(conn, synergy_query, entity_types=["unique"], limit=40)
        for s in syn.get("synergies", []):
            row = conn.execute("SELECT name, base_type, item_class, slot, mods_text, raw_text FROM uniques WHERE LOWER(name) = ? LIMIT 1", (s["name"].lower(),)).fetchone()
            if not row:
                continue
            if weapon_class_filter and row["item_class"].lower() not in weapon_class_filter:
                continue
            if db_slot_filter.lower() in row["slot"].lower() or db_slot_filter.lower() in row["raw_text"][:200].lower():
                chosen[row["name"]] = dict(row)

    # Fill remaining candidates from DB uniques matching slot (and weapon class if known)
    slot_rows = conn.execute(
        "SELECT name, base_type, item_class, slot, mods_text, raw_text FROM uniques WHERE LOWER(slot) LIKE ? ORDER BY name",
        (f"%{db_slot_filter.lower()}%",),
    ).fetchall()
    if weapon_class_filter:
        matching_w = [r for r in slot_rows if r["item_class"].lower() in weapon_class_filter]
        if matching_w:
            slot_rows = matching_w + [r for r in slot_rows if r["item_class"].lower() not in weapon_class_filter]
    for r in slot_rows:
        if len(chosen) >= max_candidates:
            break
        if r["name"] not in chosen:
            chosen[r["name"]] = dict(r)

    cands = [{"name": u["name"], "raw_text": u["raw_text"]} for u in list(chosen.values())[:max_candidates]]
    if not cands:
        return {"build_id": build_id, "slot_name": slot_name, "candidates_tested": 0, "top_uniques": []}

    eval_res = client.call(
        "eval_uniques",
        build_id=build_id,
        slot_name=slot_name,
        candidates=cands,
    )
    base = eval_res.get("baseline", {})
    base_dps = max(1.0, float(base.get("combined_dps") or 1.0))
    base_ehp = max(1.0, float(base.get("total_ehp") or 1.0))

    obj = objective.lower()
    ranked: list[dict[str, Any]] = []
    for r in eval_res.get("results", []):
        pct_dps = float(r.get("pct_combined_dps", 0.0))
        pct_ehp = (float(r.get("delta_ehp", 0.0)) / base_ehp) * 100.0
        if obj in ("dps", "combined_dps"):
            score = float(r.get("delta_combined_dps", 0.0))
        elif obj == "ehp":
            score = float(r.get("delta_ehp", 0.0))
        else:
            score = pct_dps + 0.6 * pct_ehp + (15.0 if r.get("delta_spirit", 0) > 0 else 0.0)
        short_name = r["name"].split(",")[0].strip()
        u_info = chosen.get(r["name"]) or chosen.get(short_name) or {}
        mods_preview = [m for m in str(u_info.get("mods_text", "")).splitlines() if m][:6]
        ranked.append(
            {
                **r,
                "pct_ehp": round(pct_ehp, 2),
                "score": round(score, 2),
                "mods_preview": mods_preview,
            }
        )

    ranked.sort(key=lambda x: -x["score"])
    return {
        "build_id": build_id,
        "slot_name": slot_name,
        "objective": objective,
        "baseline": base,
        "candidates_tested": len(ranked),
        "top_uniques": ranked[:top_n],
    }
