"""Carry concrete discoveries into a fresh draft and verify them after the normal gearing pass."""
from __future__ import annotations

from poe2_mcp import db, gearing, progression_validation
from poe2_mcp.discovery_experiment import _conflicts, _resolve_static, validate_factor


def validate(conn, requested):
    if len(requested) > 2:
        raise ValueError("Use at most two defining changes from one finalist.")
    factors = []
    for raw in requested:
        factor, errors = validate_factor(raw)
        if errors or not factor:
            raise ValueError(" ".join(errors))
        if factor["kind"] not in ("unique", "support", "passives") or "replace" in factor or "choices" in factor:
            raise ValueError("Use discovery_factors for passives, uniques and supports. Use test_interaction for other changes.")
        if errors := _resolve_static(factor, conn):
            raise ValueError(" ".join(errors))
        factors.append(factor)
    if len(factors) == 2 and (errors := _conflicts(*factors)):
        raise ValueError(" ".join(errors))
    return factors


def seed(client, conn, build, factors, level, weapon_type):
    """Allocate required nodes first so the normal optimizer spends only the remaining budget."""
    milestones = []
    for factor in factors:
        if factor["kind"] == "unique":
            item = db.get_unique_by_name(conn, factor["name"])
            result = client.call("equip_item", build_id=build, slot_name=factor["slot"], raw_text=item["raw_text"])["stats"]
            if result.get("equipped_slot") != factor["slot"]:
                raise ValueError(f"Could not equip {factor['name']} in the requested slot.")
            if weapon_type and factor["slot"] == "Weapon 1" and result["equipment"]["Weapon 1"]["type"] != weapon_type:
                raise ValueError(f"{factor['name']} does not match the requested weapon.")
        elif factor["kind"] == "passives":
            char = client.call("get_stats", build_id=build)["stats"]["character"]
            ids = db.resolve_passive_ids(conn, factor["nodes"], class_name=char["class_name"])
            after = client.call("modify_passives", build_id=build, alloc_ids=ids, dealloc_ids=[], attr_switches={},
                                weapon_set=0, passive_choices={})["stats"]["character"]
            if (after["passive_points_used"] > progression_validation.usual_passive_points(level)
                    or after["ascendancy_points_used"] > gearing._ascendancy_points(level)):
                raise ValueError("Required passive path exceeds this stage's point budget.")
            if not set(ids) <= set(map(int, after["allocated_node_ids"])):
                raise ValueError("Could not reach every required passive on this character.")
            factor["nodes"] = ids
            for node in ids:
                if node in char["allocated_node_ids"]:
                    continue
                row = conn.execute("SELECT name, ascendancy FROM passives WHERE id=?", (node,)).fetchone()
                milestones.append({"passive": row["name"], "ascendancy": bool(row["ascendancy"])})
    return milestones


def verify(stats, factors, skill):
    group = next((g for g in stats["skills"] if g.get("is_main")), {})
    gems = group.get("gems") or []
    if not gems or gems[0]["name"] != skill:
        raise ValueError("The setup changed the main skill. Compare it manually on a copy.")
    for factor in factors:
        kind = factor["kind"]
        if kind == "unique":
            worn = stats["equipment"].get(factor["slot"]) or {}
            if worn.get("rarity", "").upper() != "UNIQUE" or factor["name"] not in worn.get("name", ""):
                raise ValueError(f"The draft did not retain {factor['name']}.")
        if kind == "passives" and not set(factor["nodes"]) <= set(map(int, stats["character"]["allocated_node_ids"])):
            raise ValueError("The draft did not retain the required passives.")
        if kind == "support" and not any(g["name"] == factor["name"] and g.get("enabled", True)
                                         and not g.get("not_applied") and not g.get("err") for g in gems[1:]):
            raise ValueError(f"The draft could not apply {factor['name']}.")
