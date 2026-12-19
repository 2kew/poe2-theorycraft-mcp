"""Export Path of Exile 2 Patch 1.0 native in-game BuildPlanner (`*.build`) files.

Follows GGG's official Experimental Build Planner JSON v1 spec consumed by
`Documents/My Games/Path of Exile 2/BuildPlanner/*.build`.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from poe2_mcp import tree_layout
from poe2_mcp.config import DB_PATH, GUIDES_DIR
from poe2_mcp.guide_schema import BuildGuideSpec, ProgressionStageSpec, format_guide_share_url


def default_poe2_build_planner_dir() -> Path:
    """Return the local Path of Exile 2 BuildPlanner directory monitored by the game client."""
    user_profile = Path(os.environ.get("USERPROFILE") or Path.home())
    docs = user_profile / "Documents" / "My Games" / "Path of Exile 2" / "BuildPlanner"
    return docs


def _parse_level_interval(level_range: str) -> list[int]:
    nums = [int(x) for x in re.findall(r"\d+", str(level_range or ""))]
    if len(nums) >= 2:
        lo, hi = min(nums[0], nums[1]), max(nums[0], nums[1])
        return [max(1, lo), min(100, max(hi, 100))]
    if len(nums) == 1:
        return [max(1, nums[0]), 100]
    return [1, 100]


def _map_slot_to_inventory_id(slot_name: str) -> tuple[str, int, int] | None:
    s = (slot_name or "").strip().lower()
    if not s:
        return None
    if "jewel" in s:
        return None
    if "flask" in s:
        return ("Flask1", 1 if "mana" in s or "2" in s else 0, 0)
    if "charm" in s:
        return ("Charm1", 0, 0)
    if "helmet" in s or "helm" in s:
        return ("Helm1", 0, 0)
    if "body" in s or "chest" in s or "armour" in s:
        return ("BodyArmour1", 0, 0)
    if "glove" in s:
        return ("Gloves1", 0, 0)
    if "boot" in s:
        return ("Boots1", 0, 0)
    if "amulet" in s:
        return ("Amulet1", 0, 0)
    if "belt" in s:
        return ("Belt1", 0, 0)
    if "ring" in s:
        return ("Ring2" if "2" in s else "Ring1", 0, 0)
    if "offhand" in s or "weapon 2" in s or "shield" in s or "quiver" in s or "focus" in s:
        if "set 2" in s or "swap" in s:
            return ("Offhand2", 0, 0)
        return ("Weapon2", 0, 0)
    if "mainhand" in s or "weapon 1" in s or "weapon" in s or "dagger" in s or "bow" in s or "staff" in s:
        return ("Weapon1", 0, 0)
    return None


def _load_db_game_ids(db_path: Path | None = None) -> tuple[dict[int, str], dict[str, str]]:
    """Return `(passive_graph_id -> PassiveSkills.Id, gem_name_lower -> BaseItemTypes.Id)`."""
    target = Path(db_path or DB_PATH)
    passive_ids: dict[int, str] = {}
    gem_ids: dict[str, str] = {}
    if not target.exists():
        return passive_ids, gem_ids
    with sqlite3.connect(str(target)) as conn:
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(passives)").fetchall()}
        if "game_id" in pcols:
            for pid, gid in conn.execute("SELECT id, game_id FROM passives WHERE game_id != ''").fetchall():
                passive_ids[int(pid)] = str(gid)
        gcols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
        if "game_id" in gcols:
            for name, gid in conn.execute(
                "SELECT name, game_id FROM gems WHERE game_id != '' ORDER BY COALESCE(availability, 'craftable')"
            ).fetchall():
                low = str(name or "").strip().lower()
                if low and low not in gem_ids:
                    gem_ids[low] = str(gid)
    return passive_ids, gem_ids


def _resolve_gem_game_id(raw_name: str, gem_ids: dict[str, str]) -> str:
    s = re.sub(r"\s*\([^)]*\)\s*", " ", str(raw_name or "")).strip()
    if not s:
        return ""
    low = s.lower()
    if low in gem_ids:
        return gem_ids[low]
    # Try stripping trailing roman numerals or level markers
    base = re.sub(r"\s+lv\s*\d+$", "", low).strip()
    if base in gem_ids:
        return gem_ids[base]
    return ""


def build_poe2_build_planner_dict(
    spec: BuildGuideSpec,
    stage_index: int = -1,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Convert a BuildGuideSpec stage into GGG's native PoE2 Patch 1.0 `.build` JSON structure."""
    if not spec.stages:
        raise ValueError("BuildGuideSpec has no stages to export.")
    idx = stage_index if stage_index >= 0 else len(spec.stages) + stage_index
    if idx < 0 or idx >= len(spec.stages):
        raise IndexError(f"stage_index {stage_index} out of range for {len(spec.stages)} stages.")

    st: ProgressionStageSpec = spec.stages[idx]
    passive_game_ids, gem_game_ids = _load_db_game_ids(db_path)
    tp = tree_layout.build_guide_tree_payload(spec)
    ts = tp["stages"][idx] if idx < len(tp.get("stages") or []) else {}
    class_start_id = tp.get("classStartId")

    asc_name = str(ts.get("ascName") or spec.ascendancy or "").strip()
    asc_meta = (tp.get("ascendancies") or {}).get(asc_name) or {}
    asc_internal_id = str(asc_meta.get("internalId") or "").strip()
    asc_start_id = asc_meta.get("startId")

    ws1_set = {int(x) for x in (ts.get("ws1") or [])}
    ws2_set = {int(x) for x in (ts.get("ws2") or [])}

    passives_out: list[dict[str, Any]] = []
    seen_out: set[tuple[str, int]] = set()
    for nid in ts.get("order") or ts.get("allocated") or []:
        nid_int = int(nid)
        if nid_int == class_start_id:
            continue
        gid = passive_game_ids.get(nid_int)
        if not gid:
            continue
        ws = 1 if nid_int in ws1_set else (2 if nid_int in ws2_set else 0)
        key = (gid, ws)
        if key in seen_out:
            continue
        seen_out.add(key)
        entry: dict[str, Any] = {"id": gid}
        if ws in (1, 2):
            entry["weapon_set"] = ws
        passives_out.append(entry)

    for nid in ts.get("ascOrder") or ts.get("ascAllocated") or []:
        nid_int = int(nid)
        if nid_int == asc_start_id:
            continue
        gid = passive_game_ids.get(nid_int)
        if not gid:
            continue
        key = (gid, 0)
        if key in seen_out:
            continue
        seen_out.add(key)
        passives_out.append({"id": gid})

    lvl_interval = _parse_level_interval(st.level_range)
    skills_out: list[dict[str, Any]] = []
    for sk in st.skills or []:
        if not sk.gems:
            continue
        active_id = _resolve_gem_game_id(sk.gems[0], gem_game_ids)
        if not active_id:
            continue
        supports: list[dict[str, Any]] = []
        for sup_name in sk.gems[1:]:
            sup_id = _resolve_gem_game_id(sup_name, gem_game_ids)
            if sup_id:
                supports.append({"id": sup_id})
        sk_obj: dict[str, Any] = {"id": active_id, "level_interval": lvl_interval}
        if supports:
            sk_obj["support_skills"] = supports
        skills_out.append(sk_obj)

    inv_slots_out: list[dict[str, Any]] = []
    seen_slots: set[tuple[str, int, int]] = set()
    for gp in st.gear_priorities or []:
        mapped = _map_slot_to_inventory_id(gp.slot)
        if not mapped:
            continue
        inv_id, sx, sy = mapped
        # If Rings (x2) is a single combined card, emit both Ring1 and Ring2
        targets = (
            [("Ring1", 0, 0), ("Ring2", 0, 0)]
            if (inv_id in ("Ring1", "Ring2") and "x2" in gp.slot.lower())
            else [(inv_id, sx, sy)]
        )
        header = gp.unique_option or gp.target_base or gp.slot
        if gp.unique_option and gp.target_base:
            header = f"{gp.unique_option} ({gp.target_base})"
        lines = [header]
        for i, stat_line in enumerate(gp.priority_stats or [], 1):
            lines.append(f"{i}. {stat_line}")
        if gp.rune_or_soul_core:
            lines.append(f"Socket/Anoint: {gp.rune_or_soul_core}")
        add_text = "\n".join(lines)
        for tid, tsx, tsy in targets:
            if (tid, tsx, tsy) in seen_slots:
                continue
            seen_slots.add((tid, tsx, tsy))
            inv_slots_out.append(
                {
                    "inventory_id": tid,
                    "slot_x": tsx,
                    "slot_y": tsy,
                    "level_interval": lvl_interval,
                    "additional_text": add_text,
                }
            )

    stage_title = f"{spec.title} - {st.label}" if len(spec.stages) > 1 else spec.title
    desc_parts = [p for p in [spec.core_mechanic or spec.overview, st.summary] if p]
    if st.easy_upgrades:
        desc_parts.append("Easy Upgrades:\n" + "\n".join(f"- {u}" for u in st.easy_upgrades))

    doc: dict[str, Any] = {
        "name": stage_title,
        "author": spec.author or "poe2-theorycraft",
        "link": format_guide_share_url(spec),
        "description": "\n\n".join(desc_parts),
        "passives": passives_out,
        "skills": skills_out,
        "inventory_slots": inv_slots_out,
    }
    if asc_internal_id:
        doc["ascendancy"] = asc_internal_id
    return doc


def save_poe2_build_file(
    spec: BuildGuideSpec,
    stage_index: int = -1,
    install_to_game: bool = False,
    out_dir: Path | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Write a native PoE2 `.build` file into `guides/` and optionally into PoE2's `BuildPlanner/` folder."""
    idx = stage_index if stage_index >= 0 else len(spec.stages) + stage_index
    st = spec.stages[idx]
    doc = build_poe2_build_planner_dict(spec, stage_index=idx, db_path=db_path)

    safe_slug = re.sub(r"[^a-z0-9_-]+", "-", spec.slug.strip().lower()).strip("-") or "poe2-build"
    safe_stage = re.sub(r"[^a-z0-9_-]+", "-", st.stage_id.strip().lower()).strip("-") or f"stage{idx}"
    filename = f"{safe_slug}-{safe_stage}.build"

    local_dir = Path(out_dir or GUIDES_DIR)
    local_dir.mkdir(parents=True, exist_ok=True)
    local_path = (local_dir / filename).resolve()
    serialized = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    local_path.write_text(serialized, encoding="utf-8")

    installed_path: str | None = None
    if install_to_game:
        game_dir = default_poe2_build_planner_dir()
        game_dir.mkdir(parents=True, exist_ok=True)
        gp = (game_dir / filename).resolve()
        gp.write_text(serialized, encoding="utf-8")
        installed_path = str(gp)

    return {
        "ok": True,
        "name": doc["name"],
        "ascendancy": doc.get("ascendancy", ""),
        "passives_count": len(doc["passives"]),
        "skills_count": len(doc["skills"]),
        "inventory_slots_count": len(doc["inventory_slots"]),
        "local_build_path": str(local_path),
        "game_build_planner_path": installed_path,
    }
