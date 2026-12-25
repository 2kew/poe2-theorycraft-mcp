"""Build the zero-backend static GitHub Pages viewer in `docs/`.

Generates:
  - docs/.nojekyll
  - docs/assets/tree/*.webp        (real PoE2 1.0 tree frames, passive icons, class backgrounds)
  - docs/data/tree_1_0.json        (full Patch 1.0 tree geometry, edges, ascendancies, live anoints)
  - docs/data/gem_meta.json        (live Patch 1.0 gem metadata + PoE2DB WebP icon URLs)
  - docs/guides/index.json         (featured public example guides)
  - docs/guides/<slug>.guide.json  (copied from public showcase guides)
  - docs/index.html                (client-side #POE2VIEW1: / #POE2GUIDE1: / ?g=<slug> interactive viewer)
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from poe2_mcp import privacy, tree_layout, web_guide
from poe2_mcp.config import DB_PATH, GUIDES_DIR
from poe2_mcp.guide_schema import BuildGuideSpec, PUBLIC_VIEWER_BASE_URL, decode_guide_share_code, encode_guide_share_code, format_guide_share_url
from poe2_mcp.guide_preflight import build_report, check_private_data, run_preflight
from poe2_mcp.pob_codec import strip_code_identifiers
from poe2_mcp.trade_search import current_league

DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"
SHOWCASE_SLUGS = (
    "shadow-dagger-day1-ascendancy1",
    "shadow-assassin-poison-leveling",
    "mercenary-gemling-rapid-shot",
)
# Opened through their own ?g=<slug> link, not listed on the front page.
UNLISTED_SLUGS = ("shadow-infiltrator-spectral-impale-dagger",)


def _copy_tree_assets(docs_dir: Path) -> list[str]:
    src_dir = tree_layout.web_tree_assets()
    dst_dir = docs_dir / "assets" / "tree"
    dst_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for name in ("frame.webp", "skills.webp", "group-background.webp"):
        src = src_dir / name
        if src.exists():
            if src.resolve() != (dst_dir / name).resolve():
                shutil.copy2(src, dst_dir / name)
            copied.append(name)
    for src in sorted(src_dir.glob("background-*.webp")):
        if src.resolve() != (dst_dir / src.name).resolve():
            shutil.copy2(src, dst_dir / src.name)
        copied.append(src.name)
    return copied


def _export_full_tree_json(docs_dir: Path) -> dict[str, Any]:
    """Export the full Patch 1.0 passive tree (main + all ascendancies + live anoints)."""
    layout = tree_layout.load_tree_layout()
    nodes: dict[int, dict[str, Any]] = layout.get("nodes") or {}
    orbit_radii: list[float] = layout.get("orbit_radii") or []
    class_starts: dict[str, int] = layout.get("class_starts") or {}
    asc_starts: dict[str, int] = layout.get("asc_starts") or {}
    frame_sprites: dict[str, list[int]] = layout.get("frame_sprites") or {}

    anoint_by_id: dict[int, list[str]] = {}
    game_id_by_nid: dict[int, str] = {}
    if DB_PATH.exists():
        with sqlite3.connect(str(DB_PATH)) as conn:
            pcols = {r[1] for r in conn.execute("PRAGMA table_info(passives)").fetchall()}
            if "anoint_recipe_json" in pcols:
                for pid, aj in conn.execute(
                    "SELECT id, anoint_recipe_json FROM passives WHERE anoint_recipe_json != '[]'"
                ).fetchall():
                    oils = json.loads(aj or "[]")
                    if oils:
                        anoint_by_id[int(pid)] = oils
            if "game_id" in pcols:
                for pid, gid in conn.execute(
                    "SELECT id, game_id FROM passives WHERE game_id != ''"
                ).fetchall():
                    game_id_by_nid[int(pid)] = str(gid)

    sprite_icons: list[list[int]] = []
    icon_idx_map: dict[tuple[int, int, int, int], int] = {}

    def _icon_idx(n_obj: dict[str, Any]) -> int:
        rect = n_obj.get("icon_rect")
        if not rect or len(rect) != 4:
            return -1
        key = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        idx = icon_idx_map.get(key)
        if idx is None:
            idx = len(sprite_icons)
            icon_idx_map[key] = idx
            sprite_icons.append(list(key))
        return idx

    def _extra_meta(nid_val: int, n_obj: dict[str, Any]) -> dict[str, Any] | None:
        meta_obj: dict[str, Any] = {}
        oils = anoint_by_id.get(nid_val)
        if oils:
            meta_obj["anoint"] = oils
        reqs = n_obj.get("unlock_reqs") or []
        if reqs:
            meta_obj["req"] = [
                {"id": int(u), "name": nodes[int(u)]["name"] if int(u) in nodes else str(u)}
                for u in reqs
            ]
        return meta_obj or None

    main_nodes: list[list[Any]] = []
    main_ids: set[int] = set()
    asc_buckets: dict[str, list[int]] = {}

    for nid in sorted(nodes.keys()):
        n = nodes[nid]
        asc = n.get("asc") or ""
        ic_idx = _icon_idx(n)
        extra = _extra_meta(nid, n)
        dname = str(n.get("name") or "")
        dstats = list(n.get("stats") or [])
        # Some passives are different for each class: {class: [name, stats, icon]}
        by_class = {
            cls: [opt["name"], opt["stats"], _icon_idx(opt) if opt.get("icon_rect") else ic_idx]
            for cls, opt in (n.get("options") or {}).items()
            if cls in class_starts and (opt["name"], opt["stats"]) != (dname, dstats)
        }
        if by_class:
            extra = {**(extra or {}), "cls": by_class}
        row: list[Any] = [nid, n["x"], n["y"], n["kind_code"], dname, dstats, ic_idx]
        if extra:
            row.append(extra)
        if asc:
            asc_buckets.setdefault(asc, []).append(nid)
        else:
            main_ids.add(nid)
            main_nodes.append(row)

    seen_main: set[tuple[int, int]] = set()
    main_edges: list[list[int]] = []
    for nid in sorted(main_ids):
        for tid, orb in nodes[nid]["conns"]:
            if tid not in main_ids:
                continue
            pair = (nid, tid) if nid < tid else (tid, nid)
            if pair in seen_main:
                continue
            seen_main.add(pair)
            main_edges.append([nid, tid, orb])

    asc_bgs = layout.get("asc_backgrounds") or {}
    cls_bgs = layout.get("class_backgrounds") or {}
    bg_sprites = layout.get("bg_sprites") or {}
    ascendancies: dict[str, dict[str, Any]] = {}
    for asc_name, asc_ids in sorted(asc_buckets.items()):
        abg = asc_bgs.get(asc_name) or {}
        ox = float(abg.get("x") or 0.0)
        oy = float(abg.get("y") or 0.0)
        asc_id_set = set(asc_ids)
        asc_nodes_out: list[list[Any]] = []
        for nid in sorted(asc_ids):
            n = nodes[nid]
            ic_idx = _icon_idx(n)
            extra = _extra_meta(nid, n)
            cx = int(round(n["x"] - ox))
            cy = int(round(n["y"] - oy))
            row = [nid, cx, cy, n["kind_code"], str(n.get("name") or ""), list(n.get("stats") or []), ic_idx]
            if extra:
                row.append(extra)
            asc_nodes_out.append(row)
        seen_a: set[tuple[int, int]] = set()
        asc_edges_out: list[list[int]] = []
        for nid in sorted(asc_ids):
            for tid, orb in nodes[nid]["conns"]:
                if tid not in asc_id_set:
                    continue
                pair = (nid, tid) if nid < tid else (tid, nid)
                if pair in seen_a:
                    continue
                seen_a.add(pair)
                asc_edges_out.append([nid, tid, orb])
        ascendancies[asc_name] = {
            "startId": asc_starts.get(asc_name),
            "internalId": abg.get("internal_id") or "",
            "bgRect": abg.get("rect"),
            "nodes": asc_nodes_out,
            "edges": asc_edges_out,
        }

    out = {
        "treeVersion": "1_0",
        "orbitRadii": orbit_radii,
        "classStarts": class_starts,
        "ascStarts": asc_starts,
        "classBgRects": {k: (v.get("rect") or [0, 0, 1500, 1500]) for k, v in cls_bgs.items()},
        "groupBgSprites": {k: bg_sprites[k] for k in ("BGTree", "BGTreeActive") if k in bg_sprites},
        "spriteFrames": frame_sprites,
        "spriteIcons": sprite_icons,
        "nodeGameIds": {str(k): v for k, v in sorted(game_id_by_nid.items())},
        "main": {"nodes": main_nodes, "edges": main_edges},
        "ascendancies": ascendancies,
    }
    data_dir = docs_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    out_path = data_dir / "tree_1_0.json"
    out_path.write_text(json.dumps(out, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return {"path": str(out_path), "kb": round(out_path.stat().st_size / 1024, 1), "nodes": len(main_nodes), "ascendancies": len(ascendancies)}


def _export_gem_meta_json(docs_dir: Path) -> dict[str, Any]:
    """Export all live Patch 1.0 gem metadata + CDN icon URLs."""
    meta: dict[str, dict[str, Any]] = {}
    if DB_PATH.exists():
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT name, game_id, gem_type, spirit_cost, mana_cost, base_crit, damage_eff,
                       attack_speed_mult_pct, weapon_types, tag_string, description,
                       icon_path, crafting_level, is_lineage, req_str, req_dex, req_int
                FROM gems
                WHERE COALESCE(availability, 'craftable') != 'retired_or_unavailable'
                ORDER BY name
                """
            ).fetchall()
            for r in rows:
                name = str(r["name"] or "").strip()
                if not name:
                    continue
                raw_icon = str(r["icon_path"] or "")
                icon_url = web_guide._icon_path_to_cdn_url(raw_icon) if raw_icon else ""
                c_lvl = int(r["crafting_level"] or 0) if str(r["crafting_level"] or "").isdigit() else 0
                is_lin = bool(int(r["is_lineage"] or 0)) if str(r["is_lineage"] or "").isdigit() else False
                meta[name] = {
                    "color": web_guide._classify_gem_color(name, r),
                    "type": str(r["gem_type"] or ""),
                    "spirit": float(r["spirit_cost"] or 0.0),
                    "mana": float(r["mana_cost"] or 0.0) if r["mana_cost"] not in (None, "") else 0.0,
                    "crit": round(float(r["base_crit"] or 0.0), 2) if r["base_crit"] not in (None, "") else 0.0,
                    "dmgEff": round(float(r["damage_eff"] or 0.0), 1) if r["damage_eff"] not in (None, "") else 0.0,
                    "atkSpd": round(float(r["attack_speed_mult_pct"] or 0.0), 1) if r["attack_speed_mult_pct"] not in (None, "") else 0.0,
                    "weapons": str(r["weapon_types"] or "").strip(),
                    "tags": str(r["tag_string"] or ""),
                    "desc": str(r["description"] or ""),
                    "matched": name,
                    "gameId": str(r["game_id"] or ""),
                    "iconUrl": icon_url,
                    "tier": c_lvl,
                    "lineage": is_lin,
                }
    out_path = docs_dir / "data" / "gem_meta.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(meta, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return {"path": str(out_path), "kb": round(out_path.stat().st_size / 1024, 1), "count": len(meta)}


def _export_item_meta_json(docs_dir: Path) -> dict[str, Any]:
    """Export all live Patch 1.0 base items & uniques with CDN art, base stats, and unique mods."""
    meta: dict[str, dict[str, Any]] = {}
    dm_unique_icons = web_guide._load_datamine_unique_icons()
    if DB_PATH.exists():
        with sqlite3.connect(str(DB_PATH)) as conn:
            conn.row_factory = sqlite3.Row
            b_cols = {r[1] for r in conn.execute("PRAGMA table_info(bases)").fetchall()}
            u_cols = {r[1] for r in conn.execute("PRAGMA table_info(uniques)").fetchall()}
            b_ic = "icon_path" if "icon_path" in b_cols else "'' AS icon_path"
            u_ic = "icon_path" if "icon_path" in u_cols else "'' AS icon_path"

            base_lookup: dict[str, dict[str, Any]] = {}
            for b in conn.execute(
                f"SELECT name, item_class, slot, req_level, req_str, req_dex, req_int, implicit, raw_json, {b_ic} FROM bases WHERE name != ''"
            ).fetchall():
                nm = str(b["name"] or "").strip()
                if not nm:
                    continue
                nlow = nm.lower()
                if nlow in base_lookup:
                    continue
                rec = {
                    "name": nm,
                    "rarity": "rare",
                    "baseType": nm,
                    "itemClass": str(b["item_class"] or ""),
                    "slot": str(b["slot"] or ""),
                    "iconUrl": web_guide._icon_path_to_cdn_url(str(b["icon_path"] or "")),
                    "reqLevel": int(b["req_level"] or 0),
                    "reqStr": int(b["req_str"] or 0),
                    "reqDex": int(b["req_dex"] or 0),
                    "reqInt": int(b["req_int"] or 0),
                    "baseStats": web_guide._format_base_stats_lines(str(b["raw_json"] or "")),
                    "implicit": str(b["implicit"] or ""),
                    "mods": [],
                }
                base_lookup[nlow] = rec
                meta[nlow] = rec

            for u in conn.execute(
                f"SELECT name, base_type, item_class, slot, mods_text, {u_ic} FROM uniques WHERE name != ''"
            ).fetchall():
                nm = str(u["name"] or "").strip()
                if not nm:
                    continue
                nlow = nm.lower()
                btype = str(u["base_type"] or "").strip()
                bm = base_lookup.get(btype.lower())
                raw_ic = str(u["icon_path"] or "") or dm_unique_icons.get(nlow, "")
                icon_url = web_guide._icon_path_to_cdn_url(raw_ic) if raw_ic else ((bm and bm["iconUrl"]) or "")
                mods = [ln.strip() for ln in str(u["mods_text"] or "").splitlines() if ln.strip()][:12]
                meta[nlow] = {
                    "name": nm,
                    "rarity": "unique",
                    "baseType": btype,
                    "itemClass": str(u["item_class"] or (bm["itemClass"] if bm else "")),
                    "slot": str(u["slot"] or (bm["slot"] if bm else "")),
                    "iconUrl": icon_url,
                    "reqLevel": bm["reqLevel"] if bm else 0,
                    "reqStr": bm["reqStr"] if bm else 0,
                    "reqDex": bm["reqDex"] if bm else 0,
                    "reqInt": bm["reqInt"] if bm else 0,
                    "baseStats": bm["baseStats"] if bm else [],
                    "implicit": bm["implicit"] if bm else "",
                    "mods": mods,
                }

    for nlow, raw_ic in dm_unique_icons.items():
        if nlow not in meta:
            meta[nlow] = {
                "name": nlow.title(),
                "rarity": "unique",
                "baseType": "",
                "itemClass": "",
                "slot": "",
                "iconUrl": web_guide._icon_path_to_cdn_url(raw_ic),
                "reqLevel": 0,
                "reqStr": 0,
                "reqDex": 0,
                "reqInt": 0,
                "baseStats": [],
                "implicit": "",
                "mods": [],
            }

    out_path = docs_dir / "data" / "item_meta.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(meta, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    return {"path": str(out_path), "kb": round(out_path.stat().st_size / 1024, 1), "count": len(meta)}


def _export_showcase_guides(docs_dir: Path) -> list[dict[str, Any]]:
    """Copy public guides into docs/guides/. A guide with definite errors stops the build, so it cannot go online."""
    g_dir = docs_dir / "guides"
    g_dir.mkdir(parents=True, exist_ok=True)
    featured: list[dict[str, Any]] = []
    for slug in (*SHOWCASE_SLUGS, *UNLISTED_SLUGS):
        src = GUIDES_DIR / f"{slug}.guide.json"
        if not src.exists():
            continue
        raw = json.loads(src.read_text(encoding="utf-8"))
        spec_dict = raw.get("spec") or raw
        spec = BuildGuideSpec.model_validate(spec_dict)
        errors = build_report(run_preflight(spec))["errors"]
        if errors:
            listed = "\n".join(f"  {e['path']}: {e['message']}" for e in errors)
            raise SystemExit(f"{slug} has {len(errors)} errors and was not exported. Republish it first.\n{listed}")
        for st in spec.stages:
            if strip_code_identifiers(st.pob_code) != st.pob_code:
                raise SystemExit(f"{slug} still names the owner of a build or carries items it does not use. Republish it with publish_build_guide first.")
        spec = web_guide.public_copy(spec)
        share_url = format_guide_share_url(spec)
        # Everything published comes from the spec that was just checked. The file's own share code was not.
        share_code = encode_guide_share_code(spec)
        spec_dict = spec.model_dump()
        # Keep showcase JSON lean (strip bloated live_stats.skills/equipment)
        for st in spec_dict.get("stages", []):
            ls = st.get("live_stats") or {}
            if isinstance(ls, dict):
                for drop_k in ("skills", "equipment", "inferred_base_flags"):
                    ls.pop(drop_k, None)
        # Last look at exactly what goes online, codes included.
        if hits := privacy.scan(spec_dict) + [(f["path"], f["message"]) for f in check_private_data(decode_guide_share_code(share_code))]:
            raise SystemExit(f"{slug} holds personal data and was not exported: {hits}")
        (g_dir / f"{slug}.guide.json").write_text(
            json.dumps({"share_code": share_code, "share_url": share_url, "spec": spec_dict}, separators=(",", ":"), ensure_ascii=False),
            encoding="utf-8",
        )
        if slug in UNLISTED_SLUGS:
            continue
        sc = spec.scorecard or (spec.stages[-1].feel_audit if spec.stages else {})
        featured.append(
            {
                "slug": spec.slug,
                "title": spec.title,
                "subtitle": spec.subtitle or spec.overview[:140],
                "base_class": spec.base_class,
                "ascendancy": spec.ascendancy,
                "patch": spec.patch,
                "budget": spec.budget,
                "grade": sc.get("grade", "A"),
                "score": None if sc.get("overall_score", 0.0) is None else round(float(sc.get("overall_score", 0.0)), 1),
                "stages": len(spec.stages),
            }
        )
    (g_dir / "index.json").write_text(json.dumps(featured, indent=2), encoding="utf-8")
    return featured


def _extract_guide_engine_js() -> str:
    """Extract the live guide script body from web_guide._HTML_TEMPLATE so docs/index.html shares 100% of the renderer."""
    tpl = web_guide._HTML_TEMPLATE
    m = re.search(r"<script>\s*\(function\(\)\s*\{\s*const DATA = __DATA_JSON__;\s*(.*)\}\)\(\);\s*</script>", tpl, re.S)
    if not m:
        raise RuntimeError("Could not extract guide script engine from web_guide._HTML_TEMPLATE")
    return m.group(1)


def _extract_guide_markup_html() -> str:
    """Extract the inner `<div class='outer'>...</div>` template from web_guide._HTML_TEMPLATE."""
    tpl = web_guide._HTML_TEMPLATE
    m = re.search(r"<body>\s*(<div class=\"outer\">.*?)\s*<script>", tpl, re.S)
    if not m:
        raise RuntimeError("Could not extract guide markup from web_guide._HTML_TEMPLATE")
    return m.group(1)


# Viewer-only input cleanup. The shared engine in web_guide renders damage profiles, upkeep and check results;
# the viewer also opens pasted codes that never passed publishing, so it normalizes those fields first.
_VIEWER_HELPERS_JS = r"""
  function plainText(v) {
    if (v === null || v === undefined || typeof v === "boolean") return "";
    if (Array.isArray(v)) return v.map(plainText).filter(Boolean).join("; ");
    if (typeof v === "object") return Object.entries(v).map(([k, x]) => k + ": " + plainText(x)).join("; ");
    return String(v).trim();
  }

  // Rotations may be one string, a list of strings, or a list of objects limited to certain stages.
  function normalizeHowToPlay(raw, stages) {
    const htp = (raw && typeof raw === "object" && !Array.isArray(raw)) ? raw : {};
    const toSteps = (v) => (Array.isArray(v) ? v : [v]).map(step => {
      if (!step || typeof step !== "object" || Array.isArray(step)) return plainText(step);
      const scope = [].concat(step.stages || step.stage || []).map(plainText).filter(Boolean); // an unknown stage hides the step instead of showing it everywhere
      return { skill: plainText(step.skill), weapon_set: plainText(step.weapon_set), detail: plainText(step.detail), stages: scope, optional: step.optional === true };
    }).filter(step => typeof step === "string" ? step : (step.skill || step.detail));
    return {
      mapping: toSteps(htp.mapping),
      bossing: toSteps(htp.bossing),
      tips: (Array.isArray(htp.tips) ? htp.tips : [htp.tips]).map(plainText).filter(Boolean)
    };
  }

  // Shared codes can hold any JSON. Coerce the damage, upkeep and check fields to the shapes the guide engine prints,
  // so an unknown figure stays unknown and a malformed entry cannot break the page.
  function normalizeStage(raw) {
    const st = (raw && typeof raw === "object" && !Array.isArray(raw)) ? raw : {};
    const isObj = (v) => !!v && typeof v === "object" && !Array.isArray(v);
    const profiles = {};
    ["ordinary", "buffed", "rotation"].forEach(key => {
      const p = isObj(st.damage_profiles) ? st.damage_profiles[key] : null;
      if (!isObj(p)) return;
      profiles[key] = {
        dps: (typeof p.dps === "number" && isFinite(p.dps) && p.dps > 0) ? p.dps : null,
        skill: plainText(p.skill),
        variant: plainText(p.variant),
        enemy: plainText(p.enemy),
        assumptions: (Array.isArray(p.assumptions) ? p.assumptions : [p.assumptions]).map(plainText).filter(Boolean),
        method: plainText(p.method),
        total_damage: p.total_damage
      };
    });
    const gaps = (Array.isArray(st.damage_gaps) ? st.damage_gaps : []).filter(isObj).map(g => ({
      mechanic: plainText(g.mechanic) || "Unnamed mechanic",
      effect: plainText(g.effect),
      handled: plainText(g.handled),
      counted_in: plainText(g.counted_in),
      adds: g.adds
    }));
    const upkeep = (Array.isArray(st.mechanic_upkeep) ? st.mechanic_upkeep : []).filter(isObj).map(u => ({
      mechanic: plainText(u.mechanic) || "Unnamed mechanic",
      source: plainText(u.source),
      action: plainText(u.action) || "action not stated",
      when: plainText(u.when)
    }));
    return Object.assign({}, st, { damage_profiles: profiles, mechanic_upkeep: upkeep, damage_gaps: gaps, simulation_only: st.simulation_only === true });
  }

  function normalizeFindings(raw) {
    if (raw == null) return [{
      severity: "warning", path: "guide", message: "This older guide has no validation report. Check gem levels, gear rolls and passive point budgets before following it."
    }];
    return (Array.isArray(raw) ? raw : []).filter(f => f && typeof f === "object" && plainText(f.message)).map(f => ({
      severity: f.severity === "error" ? "error" : "warning",
      code: plainText(f.code),
      path: plainText(f.path),
      message: plainText(f.message),
      ...(f.player === undefined ? {} : { player: plainText(f.player) })
    }));
  }
"""


def _build_index_html(docs_dir: Path) -> Path:
    theme_css = web_guide._THEME_CSS
    shell_css = web_guide._SHELL_FULL_CSS
    extra_css = web_guide._EXTRA_CSS
    guide_markup = _extract_guide_markup_html()
    engine_js = _extract_guide_engine_js()
    viewer_helpers_js = _VIEWER_HELPERS_JS

    viewer_css = """
.viewer-bar {
  max-width: 1140px;
  margin: 0 auto 12px auto;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 9px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-gold);
  background: linear-gradient(180deg, rgba(23,26,38,0.96), rgba(12,14,22,0.96));
}
.viewer-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-family: var(--font-display);
  font-weight: 700;
  font-size: 13.5px;
  color: var(--primary-bright, #f2cf7e);
  letter-spacing: 0.04em;
  text-decoration: none;
}
.viewer-actions { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.landing-wrap {
  max-width: 880px;
  margin: 24px auto;
}
.paste-box {
  box-sizing: border-box;
  width: 100%;
  min-height: 112px;
  background: #090b12;
  color: var(--foreground);
  border: 1px solid #353129;
  border-radius: 8px;
  padding: 10px 12px;
  font-family: var(--font-mono);
  font-size: 11.5px;
  resize: vertical;
  margin-bottom: 10px;
}
.paste-box:focus { outline: none; border-color: var(--primary); }
.featured-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 10px;
  margin-top: 12px;
}
.feat-card {
  display: block;
  text-align: left;
  width: 100%;
  cursor: pointer;
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 12px 14px;
  background: linear-gradient(180deg, #151824, #0d0f18);
  color: var(--foreground);
  transition: border-color 0.14s ease, transform 0.14s ease;
}
.feat-card:hover { border-color: var(--primary); transform: translateY(-1px); }
.feat-title { font-family: var(--font-display); font-size: 15px; font-weight: 700; color: var(--primary-bright, #f2cf7e); margin-bottom: 4px; }
.feat-sub { font-size: 12px; color: var(--muted-foreground); margin-bottom: 8px; line-height: 1.4; }
.err-banner {
  margin: 10px 0;
  padding: 9px 12px;
  border-radius: 8px;
  border: 1px solid rgba(239,68,68,0.55);
  background: rgba(239,68,68,0.12);
  color: #fecaca;
  font-size: 12.5px;
  display: none;
}
.loading-banner {
  max-width: 720px;
  margin: 40px auto;
  text-align: center;
  padding: 24px;
  border: 1px solid var(--border-gold);
  border-radius: 10px;
  background: var(--card);
  color: var(--primary-bright, #f2cf7e);
  font-size: 14px;
}
"""

    guide_markup_json = json.dumps(guide_markup)
    base_url_json = json.dumps(PUBLIC_VIEWER_BASE_URL)
    budget_labels_json = json.dumps(web_guide.BUDGET_LABELS)

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="__CSP__">
<title>PoE2 Patch 1.0 Build Guide Viewer</title>
<style>
{theme_css}
{shell_css}
{extra_css}
{viewer_css}
</style>
</head>
<body>
<div class="viewer-bar" id="viewerBar">
  <a class="viewer-brand" href="./" id="viewerHomeLink">POE2 PATCH 1.0 BUILD VIEWER</a>
  <div class="viewer-actions">
    <button type="button" class="btn sm" id="btnTogglePaste" style="display:none;">Load Another Guide</button>
    <a class="btn sm" href="https://github.com/2kew/poe2-theorycraft-mcp" target="_blank" rel="noopener">GitHub / MCP</a>
  </div>
</div>

<div id="loadingBox" class="loading-banner" style="display:none;">Loading Patch 1.0 passive tree &amp; build guide...</div>

<div id="landingRoot" class="landing-wrap">
  <div class="card hero-card">
    <h1 class="title" style="margin-bottom:6px;">Path of Exile 2 Build Guides</h1>
    <p class="subtitle" style="margin-bottom:10px;max-width:100%;">
      What to take, what to wear and which buttons to press, for Patch 1.0. Pick a guide below.
    </p>
  </div>
  <div class="card">
    <div class="section-title">Guides</div>
    <div id="featuredGrid" class="featured-grid"></div>
  </div>
  <div class="card">
    <div class="section-title">Open a Guide Someone Sent You</div>
    <textarea id="pasteInput" class="paste-box" placeholder="Paste the code or the whole message. Codes start with POE2GUIDE1: or POE2VIEW1:"></textarea>
    <div id="errBanner" class="err-banner"></div>
    <div class="toolbar">
      <button type="button" class="btn primary" id="btnOpenPaste">Open Guide</button>
      <button type="button" class="btn" id="btnMakeLink">Copy Link to This Guide</button>
      <span class="toast" id="landingToast"></span>
    </div>
  </div>
</div>

<div id="guideMount" style="display:none;"></div>

<script>
(function() {{
  const GUIDE_MARKUP_TEMPLATE = {guide_markup_json};
  const PUBLIC_BASE_URL = {base_url_json};
  const BUDGET_LABELS = {budget_labels_json};
  const CODE_RE = /POE2(GUIDE|VIEW)1:([A-Za-z0-9_-]+=*)/;
  let cachedTree = null;
  let cachedGems = null;
  let cachedItems = null;

  function escHtml(s) {{
    return String(s || "").replace(/[&<>"]/g, c => ({{ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }}[c]));
  }}

  function showErr(msg) {{
    const el = document.getElementById("errBanner");
    if (!el) return;
    if (!msg) {{ el.style.display = "none"; el.textContent = ""; return; }}
    el.textContent = msg;
    el.style.display = "block";
  }}

  function base64UrlToBytes(b64u) {{
    let b64 = b64u.replace(/-/g, "+").replace(/_/g, "/");
    while (b64.length % 4) b64 += "=";
    const bin = atob(b64);
    const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return arr;
  }}

  function bytesToBase64Url(bytes) {{
    let bin = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {{
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }}
    return btoa(bin).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
  }}

  async function zlibInflate(bytes) {{
    const tryFmt = async (fmt) => {{
      const ds = new DecompressionStream(fmt);
      const writer = ds.writable.getWriter();
      writer.write(bytes);
      writer.close();
      const buf = await new Response(ds.readable).arrayBuffer();
      return new TextDecoder("utf-8").decode(buf);
    }};
    try {{ return await tryFmt("deflate"); }}
    catch (e) {{ return await tryFmt("deflate-raw"); }}
  }}

  async function zlibDeflate(str) {{
    const bytes = new TextEncoder().encode(str);
    const cs = new CompressionStream("deflate");
    const writer = cs.writable.getWriter();
    writer.write(bytes);
    writer.close();
    const buf = await new Response(cs.readable).arrayBuffer();
    return new Uint8Array(buf);
  }}

  async function decodeGuideToken(text) {{
    const m = CODE_RE.exec(String(text || "").trim());
    if (!m) throw new Error("No valid POE2GUIDE1: or POE2VIEW1: code found.");
    const rawBytes = base64UrlToBytes(m[2]);
    const jsonStr = await zlibInflate(rawBytes);
    const spec = JSON.parse(jsonStr);
    return {{ kind: m[1], token: "POE2" + m[1] + "1:" + m[2], spec }};
  }}

  async function encodeCompactViewToken(spec) {{
    const clone = JSON.parse(JSON.stringify(spec));
    for (const st of (clone.stages || [])) {{
      if (st.pob_code) {{
        const {{ itemDb }} = await ensureStaticData();
        const bases = Object.keys(itemDb || {{}}).filter(k => itemDb[k]?.rarity !== "unique").sort((a,b) => b.length-a.length);
        st.live_stats = st.live_stats || {{}};
        st.live_stats.view_gear = await decodePobEquippedJs(st.pob_code, bases);
      }}
      if (st.live_stats && typeof st.live_stats === "object") {{
        delete st.live_stats.skills;
        delete st.live_stats.equipment;
        delete st.live_stats.inferred_base_flags;
      }}
      st.pob_code = "";
    }}
    const deflated = await zlibDeflate(JSON.stringify(clone));
    return "POE2VIEW1:" + bytesToBase64Url(deflated);
  }}

  async function decodePobNodeAndAttr(pobCode) {{
    if (!pobCode || !String(pobCode).trim()) return {{ nodes: [], attrs: {{}} }};
    try {{
      const xml = await zlibInflate(base64UrlToBytes(String(pobCode).trim()));
      const nodes = [];
      const nm = /<Spec\\b[^>]*\\bnodes="([^"]*)"/i.exec(xml);
      if (nm) {{
        nm[1].split(",").forEach(t => {{
          const s = t.trim();
          if (/^\\d+$/.test(s)) nodes.push(Number(s));
        }});
      }}
      const attrs = {{}};
      const am = /<AttributeOverride\\b([^>]*)\\/?>/i.exec(xml);
      if (am) {{
        const cmap = {{ dexNodes: "D", intNodes: "I", strNodes: "S" }};
        const re = /(dexNodes|intNodes|strNodes)="([^"]*)"/g;
        let pm;
        while ((pm = re.exec(am[1])) !== null) {{
          const code = cmap[pm[1]];
          pm[2].split(",").forEach(t => {{
            const s = t.trim();
            if (/^\\d+$/.test(s)) attrs[s] = code;
          }});
        }}
      }}
      const ws1 = [], ws2 = [];
      const m1 = /<WeaponSet1\\b[^>]*\\bnodes="([^"]*)"/i.exec(xml);
      if (m1) m1[1].split(",").forEach(t => {{ const s = t.trim(); if (/^\\d+$/.test(s)) ws1.push(Number(s)); }});
      const m2 = /<WeaponSet2\\b[^>]*\\bnodes="([^"]*)"/i.exec(xml);
      if (m2) m2[1].split(",").forEach(t => {{ const s = t.trim(); if (/^\\d+$/.test(s)) ws2.push(Number(s)); }});
      return {{ nodes, attrs, ws1, ws2 }};
    }} catch (e) {{
      return {{ nodes: [], attrs: {{}}, ws1: [], ws2: [] }};
    }}
  }}

  function parsePobItemBlockJs(rawText, sortedBases) {{
    const lines = String(rawText || "").split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
    if (!lines.length) return null;
    const META_PRE = ["Unique ID:","Item Level:","Quality:","Sockets:","Rune:","LevelReq:","Implicits:","Armour:","Evasion:","Energy Shield:","Ward:","Charm Slots:","ArmourBasePercentile:","EvasionBasePercentile:","EnergyShieldBasePercentile:","Variant:","Selected Variant:","Selected Variant Group:","Version:","Selected Version:","Has Alt Variant:","Selected Alt Variant:","Radius:","Crafted:","Prefix:","Suffix:","Catalyst:","Corrupted","Mirrored","Split","Sanctified","Unidentified","Limited to:"];
    const isMeta = (s) => META_PRE.some(p => s.startsWith(p));
    let idx = 0;
    let rarity = "rare";
    if (lines[0].startsWith("Rarity:")) {{ rarity = lines[0].slice(7).trim().toLowerCase(); idx = 1; }}
    if (idx >= lines.length) return null;
    const name = lines[idx++];
    let base = name;
    if ((rarity === "rare" || rarity === "unique") && idx < lines.length && !isMeta(lines[idx])) {{
      base = lines[idx++];
    }} else if (sortedBases && sortedBases.length) {{
      const nlow = name.toLowerCase();
      for (let i = 0; i < sortedBases.length; i++) {{
        if (nlow.includes(sortedBases[i])) {{ base = sortedBases[i]; break; }}
      }}
    }}
    let ilvl = 0, q = 0, req = 0, impCount = 0, cor = false;
    const defs = [], runes = [], rmods = [], imp = [], mods = [];
    while (idx < lines.length) {{
      const ln = lines[idx];
      if (ln.startsWith("Implicits:")) {{ impCount = parseInt(ln.slice(10).trim(), 10) || 0; idx++; break; }}
      if (ln.startsWith("Item Level:")) ilvl = parseInt(ln.slice(11).trim(), 10) || 0;
      else if (ln.startsWith("Quality:")) q = parseInt(ln.slice(8).trim(), 10) || 0;
      else if (ln.startsWith("LevelReq:")) req = parseInt(ln.slice(9).trim(), 10) || 0;
      else if (ln.startsWith("Rune:")) {{ const r = ln.slice(5).trim(); if (r) runes.push(r); }}
      else if (/^(Armour|Evasion|Energy Shield|Ward|Charm Slots):/.test(ln)) defs.push(ln);
      else if (ln === "Corrupted") cor = true;
      else if (!isMeta(ln)) break;
      idx++;
    }}
    const cleanLine = (s) => {{
      const isR = /\\{{(rune|enchant)\\}}/i.test(s);
      return {{ txt: s.replace(/\\{{[^}}]+\\}}/g, "").trim(), isR }};
    }};
    for (let k = 0; k < impCount && idx < lines.length; k++) {{
      const c = cleanLine(lines[idx++]);
      if (!c.txt) continue;
      if (c.isR) rmods.push(c.txt); else imp.push(c.txt);
    }}
    while (idx < lines.length) {{
      const ln = lines[idx++];
      if (ln === "Corrupted") {{ cor = true; continue; }}
      if (/^(Unique ID|Variant|Selected Variant|Selected Variant Group|Version|Selected Version|Radius|Prefix|Suffix):/.test(ln)) continue;
      const c = cleanLine(ln);
      if (c.txt) mods.push(c.txt);
    }}
    const out = {{ n: name, b: base, r: rarity }};
    if (ilvl) out.ilvl = ilvl;
    if (q) out.q = q;
    if (req) out.req = req;
    if (defs.length) out.defs = defs;
    if (runes.length) out.runes = runes;
    if (rmods.length) out.rmods = rmods;
    if (imp.length) out.imp = imp;
    if (mods.length) out.mods = mods.slice(0, 14);
    if (cor) out.cor = true;
    return out;
  }}

  async function decodePobEquippedJs(pobCode, sortedBases) {{
    if (!pobCode || !String(pobCode).trim()) return {{ slots: {{}}, jewels: [] }};
    try {{
      const xml = await zlibInflate(base64UrlToBytes(String(pobCode).trim()));
      const doc = new DOMParser().parseFromString(xml, "application/xml");
      const itemsEl = doc.querySelector("Items");
      if (!itemsEl) return {{ slots: {{}}, jewels: [] }};
      const byId = {{}};
      itemsEl.querySelectorAll(":scope > Item").forEach(el => {{
        const id = el.getAttribute("id");
        if (!id) return;
        const parsed = parsePobItemBlockJs(el.textContent || "", sortedBases);
        if (parsed) byId[id] = parsed;
      }});
      const activeId = itemsEl.getAttribute("activeItemSet");
      const sets = Array.from(itemsEl.querySelectorAll(":scope > ItemSet"));
      const chosen = sets.find(s => s.getAttribute("id") === activeId) || sets[0] || itemsEl;
      const slots = {{}};
      chosen.querySelectorAll(":scope > Slot").forEach(sl => {{
        const sn = sl.getAttribute("name");
        const iid = sl.getAttribute("itemId");
        if (sn && iid && iid !== "0" && byId[iid]) slots[sn] = byId[iid];
      }});
      const jewels = [];
      const seenJ = new Set();
      doc.querySelectorAll("Tree Socket").forEach(sk => {{
        const iid = sk.getAttribute("itemId");
        if (iid && iid !== "0" && byId[iid] && !seenJ.has(iid)) {{
          seenJ.add(iid);
          jewels.push(Object.assign({{}}, byId[iid], {{ nodeId: sk.getAttribute("nodeId") || "" }}));
        }}
      }});
      return {{ slots, jewels }};
    }} catch (e) {{
      return {{ slots: {{}}, jewels: [] }};
    }}
  }}

  async function ensureStaticData() {{
    const [t, g, it] = await Promise.all([
      cachedTree ? Promise.resolve(cachedTree) : fetch("./data/tree_1_0.json").then(r => r.json()),
      cachedGems ? Promise.resolve(cachedGems) : fetch("./data/gem_meta.json").then(r => r.json()),
      cachedItems ? Promise.resolve(cachedItems) : fetch("./data/item_meta.json").then(r => r.json()).catch(() => ({{}}))
    ]);
    cachedTree = t;
    cachedGems = g;
    cachedItems = it;
    return {{ treeDb: t, gemDb: g, itemDb: it }};
  }}

  function computeConnectedOrder(allocIds, adjMap, startId, prevOrder, authoredOrder, nodeMapById, deferredIds) {{
    const allocSet = new Set(allocIds.map(Number));
    if (!allocSet.size) return [];
    const deferred = new Set((deferredIds || []).map(Number).filter(id => allocSet.has(id)));
    const order = [];
    const seen = new Set();
    const roots = new Set();
    if (startId != null) {{
      roots.add(Number(startId));
      if (allocSet.has(Number(startId))) {{
        order.push(Number(startId));
        seen.add(Number(startId));
      }}
    }}
    const place = (nid) => {{
      if (allocSet.has(nid) && !seen.has(nid)) {{
        order.push(nid);
        seen.add(nid);
        roots.add(nid);
      }}
    }};
    const shortestPath = (target) => {{
      if (seen.has(target) || !allocSet.has(target)) return [];
      const seeds = order.slice().reverse();
      if (startId != null && !seen.has(Number(startId))) seeds.push(Number(startId));
      if (!seeds.length) return [target];
      const visited = new Set(roots);
      const parent = new Map();
      const q = seeds.slice();
      let qi = 0;
      while (qi < q.length) {{
        const u = q[qi++];
        const nbs = adjMap.get(u) || [];
        for (let i = 0; i < nbs.length; i++) {{
          const v = nbs[i];
          if (!allocSet.has(v) || visited.has(v)) continue;
          visited.add(v);
          parent.set(v, u);
          if (v === target) {{
            const p = [];
            let cur = target;
            while (!roots.has(cur)) {{ p.push(cur); cur = parent.get(cur); }}
            p.reverse();
            return p;
          }}
          q.push(v);
        }}
      }}
      return [];
    }};

    const authored = (authoredOrder || []).map(Number).filter(id => allocSet.has(id));
    const authoredSet = new Set(authored);
    (prevOrder || []).map(Number).forEach(nid => {{
      if (!allocSet.has(nid) || seen.has(nid) || (authored.length && authoredSet.has(nid))) return;
      const nbs = adjMap.get(nid) || [];
      if (nbs.some(v => roots.has(v))) place(nid);
      else shortestPath(nid).forEach(place);
    }});
    authored.forEach(t => {{
      if (!seen.has(t)) shortestPath(t).forEach(place);
    }});

    const fillPool = (poolSet) => {{
      while (true) {{
        const rem = [];
        poolSet.forEach(id => {{ if (!seen.has(id)) rem.push(id); }});
        if (!rem.length) break;
        const seeds = order.slice().reverse();
        if (startId != null && !seen.has(Number(startId))) seeds.push(Number(startId));
        if (!seeds.length) {{ place(Math.min.apply(null, rem)); continue; }}
        const dist = new Map();
        const parent = new Map();
        const recency = new Map();
        roots.forEach(r => dist.set(r, 0));
        seeds.forEach((r, idx) => recency.set(r, idx));
        const q = seeds.slice();
        let qi = 0;
        while (qi < q.length) {{
          const u = q[qi++];
          const du = dist.get(u);
          const ru = recency.has(u) ? recency.get(u) : 9999;
          const nbs = adjMap.get(u) || [];
          for (let i = 0; i < nbs.length; i++) {{
            const v = nbs[i];
            if (!allocSet.has(v) || dist.has(v)) continue;
            dist.set(v, du + 1);
            parent.set(v, u);
            recency.set(v, ru);
            q.push(v);
          }}
        }}
        const reachable = rem.filter(id => dist.has(id));
        if (!reachable.length) {{ place(Math.min.apply(null, rem)); continue; }}
        const landmarks = reachable.filter(id => {{
          const row = nodeMapById.get(id);
          return row && (row[3] === 2 || row[3] === 3 || row[3] === 4);
        }});
        const targets = landmarks.length ? landmarks : reachable;
        targets.sort((a, b) => (dist.get(a) - dist.get(b)) || ((recency.get(a) ?? 9999) - (recency.get(b) ?? 9999)) || (a - b));
        const best = targets[0];
        const p = [];
        let cur = best;
        while (!roots.has(cur)) {{ p.push(cur); cur = parent.get(cur); }}
        p.reverse();
        p.forEach(place);
      }}
    }};

    const corePool = new Set();
    allocSet.forEach(id => {{ if (!deferred.has(id)) corePool.add(id); }});
    fillPool(corePool);
    fillPool(allocSet);
    return order;
  }}

  async function buildTreePayloadForSpec(spec, fullTree) {{
    const forClass = part => Object.assign({{}}, part, {{ nodes: (part.nodes || []).map(r => {{
      const own = r[7] && r[7].cls && r[7].cls[spec.base_class];
      return own ? [r[0], r[1], r[2], r[3], own[0], own[1], own[2] >= 0 ? own[2] : r[6], r[7]] : r;
    }}) }});
    const treeDb = Object.assign({{}}, fullTree, {{
      main: forClass(fullTree.main),
      ascendancies: Object.fromEntries(Object.entries(fullTree.ascendancies || {{}}).map(([name, part]) => [name, forClass(part)]))
    }});
    const mainNodesById = new Map();
    const mainAdjMap = new Map();
    (treeDb.main.nodes || []).forEach(r => {{ mainNodesById.set(r[0], r); mainAdjMap.set(r[0], []); }});
    (treeDb.main.edges || []).forEach(e => {{
      if (mainAdjMap.has(e[0]) && mainAdjMap.has(e[1])) {{
        mainAdjMap.get(e[0]).push(e[1]);
        mainAdjMap.get(e[1]).push(e[0]);
      }}
    }});
    const ascNodesById = new Map();
    const ascAdjMap = new Map();
    const nodeAscMap = new Map();
    Object.entries(treeDb.ascendancies || {{}}).forEach(([aname, aobj]) => {{
      (aobj.nodes || []).forEach(r => {{
        ascNodesById.set(r[0], r);
        ascAdjMap.set(r[0], []);
        nodeAscMap.set(r[0], aname);
      }});
      (aobj.edges || []).forEach(e => {{
        if (ascAdjMap.has(e[0]) && ascAdjMap.has(e[1])) {{
          ascAdjMap.get(e[0]).push(e[1]);
          ascAdjMap.get(e[1]).push(e[0]);
        }}
      }});
    }});

    for (const graph of [mainAdjMap, ascAdjMap]) graph.forEach(ids => ids.sort((a,b) => a-b));
    const classStartId = (treeDb.classStarts || {{}})[spec.base_class] || null;
    const neededAscs = new Set();
    if (spec.ascendancy && spec.ascendancy !== "None") neededAscs.add(spec.ascendancy);
    if (spec.endgame_pivot_ascendancy && spec.endgame_pivot_ascendancy !== "None") neededAscs.add(spec.endgame_pivot_ascendancy);

    const stageOut = [];
    let prevMainSet = new Set();
    let prevMainOrder = null;
    let prevAscOrder = null;

    for (const st of (spec.stages || [])) {{
      const ch = (st.live_stats && st.live_stats.character) || {{}};
      let alloc = (ch.allocated_node_ids || []).map(Number).filter(id => mainNodesById.has(id) || ascNodesById.has(id));
      let attrMap = Object.assign({{}}, st.attr_overrides || {{}});
      let ws1 = (st.weapon_set_1 || []).map(Number);
      let ws2 = (st.weapon_set_2 || []).map(Number);
      if ((!alloc.length || !Object.keys(attrMap).length || (!ws1.length && !ws2.length)) && st.pob_code) {{
        const dec = await decodePobNodeAndAttr(st.pob_code);
        if (!alloc.length) alloc = dec.nodes.filter(id => mainNodesById.has(id) || ascNodesById.has(id));
        if (!Object.keys(attrMap).length) attrMap = dec.attrs;
        if (!ws1.length) ws1 = dec.ws1 || [];
        if (!ws2.length) ws2 = dec.ws2 || [];
      }}
      const mainAlloc = [];
      const ascAlloc = [];
      let ascName = (ch.ascendancy_name && ch.ascendancy_name !== "None") ? ch.ascendancy_name : "";
      alloc.forEach(nid => {{
        if (nodeAscMap.has(nid)) {{
          ascAlloc.push(nid);
          if (!ascName) ascName = nodeAscMap.get(nid);
          neededAscs.add(nodeAscMap.get(nid));
        }} else if (mainNodesById.has(nid)) {{
          mainAlloc.push(nid);
        }}
      }});
      if (ascName) neededAscs.add(ascName);

      const authoredAll = (st.allocation_order || []).map(Number);
      const authoredMain = authoredAll.filter(id => mainNodesById.has(id));
      const authoredAsc = authoredAll.filter(id => ascNodesById.has(id));
      const ascStartId = ascName ? ((treeDb.ascStarts || {{}})[ascName] || null) : null;

      const mainOrder = computeConnectedOrder(mainAlloc, mainAdjMap, classStartId, prevMainOrder, authoredMain, mainNodesById, ws1.concat(ws2));
      const ascOrder = computeConnectedOrder(ascAlloc, ascAdjMap, ascStartId, ascAlloc.length ? prevAscOrder : null, authoredAsc, ascNodesById, []);

      const newInStage = mainOrder.filter(id => !prevMainSet.has(id));
      const notables = [];
      mainOrder.forEach(nid => {{
        const r = mainNodesById.get(nid);
        if (r && (r[3] === 2 || r[3] === 3 || r[3] === 4)) {{
          notables.push({{ id: nid, name: r[4] || (r[3] === 4 ? "Jewel Socket" : ""), kind: r[3], asc: "", isNew: !prevMainSet.has(nid) }});
        }}
      }});
      ascOrder.forEach(nid => {{
        const r = ascNodesById.get(nid);
        if (r && (r[3] === 2 || r[3] === 3)) {{
          notables.push({{ id: nid, name: r[4] || "", kind: r[3], asc: ascName, isNew: true }});
        }}
      }});
      mainAlloc.forEach(id => prevMainSet.add(id));
      prevMainOrder = mainOrder;
      if (ascOrder.length) prevAscOrder = ascOrder;

      const mainPaid = mainAlloc.filter(id => id !== classStartId).length;
      const ascPaid = ascAlloc.filter(id => id !== ascStartId).length;

      stageOut.push({{
        allocated: mainAlloc,
        order: mainOrder,
        newInStage,
        paidCount: mainPaid,
        ascName,
        ascAllocated: ascAlloc,
        ascOrder: ascOrder,
        ascPaidCount: ascPaid,
        attrMap,
        ws1,
        ws2,
        notables
      }});
    }}

    const ascOut = {{}};
    neededAscs.forEach(a => {{
      if (treeDb.ascendancies && treeDb.ascendancies[a]) ascOut[a] = treeDb.ascendancies[a];
    }});

    return {{
      orbitRadii: treeDb.orbitRadii || [],
      baseClass: spec.base_class || "Shadow",
      classStartId,
      classBgRect: (treeDb.classBgRects && treeDb.classBgRects[spec.base_class]) || [0, 0, 1500, 1500],
      groupBgSprites: treeDb.groupBgSprites || {{}},
      spriteFrames: treeDb.spriteFrames || treeDb.frameSprites || {{}},
      spriteIcons: treeDb.spriteIcons || [],
      nodeGameIds: treeDb.nodeGameIds || {{}},
      main: treeDb.main,
      ascendancies: ascOut,
      stages: stageOut
    }};
  }}

  function buildGemMetaForSpec(spec, gemDb) {{
    const out = {{}};
    const normMap = new Map();
    Object.keys(gemDb).forEach(k => normMap.set(k.toLowerCase(), k));
    const addGem = (raw) => {{
      const g = String(raw || "").trim();
      if (!g || out[g]) return;
      if (gemDb[g]) {{ out[g] = gemDb[g]; return; }}
      const low = g.toLowerCase();
      if (normMap.has(low)) {{ out[g] = gemDb[normMap.get(low)]; return; }}
      const clean = g.split(/\\s*(?:->|\\u2192)\\s*/).pop().replace(/\\s*\\([^)]*\\)\\s*/g, "").trim();
      if (gemDb[clean]) {{ out[g] = gemDb[clean]; out[clean] = gemDb[clean]; return; }}
      if (normMap.has(clean.toLowerCase())) {{
        const hit = gemDb[normMap.get(clean.toLowerCase())];
        out[g] = hit; out[clean] = hit; return;
      }}
      out[g] = {{ color: "hyb", type: "", spirit: 0, mana: 0, tags: "", desc: "", matched: "", iconUrl: "", tier: 0, lineage: false }};
    }};
    (spec.stages || []).forEach(st => {{
      (st.skills || []).forEach(sk => (sk.gems || []).forEach(addGem));
      (st.leveling_steps || []).forEach(lv => (lv.uncut_picks || []).forEach(addGem));
    }});
    return out;
  }}

{viewer_helpers_js}
  function runGuideEngine(DATA) {{
    {engine_js}
  }}

  async function mountGuide(spec, rawShareCode, explicitShareUrl) {{
    document.getElementById("loadingBox").style.display = "block";
    document.getElementById("landingRoot").style.display = "none";
    const mountEl = document.getElementById("guideMount");
    mountEl.style.display = "none";
    try {{
      const {{ treeDb, gemDb, itemDb }} = await ensureStaticData();
      const treePayload = await buildTreePayloadForSpec(spec, treeDb);
      const gemMeta = buildGemMetaForSpec(spec, gemDb);
      const sortedBases = Object.keys(itemDb || {{}}).filter(k => (itemDb[k] && itemDb[k].rarity !== "unique")).sort((a, b) => b.length - a.length);
      const equippedByStage = [];
      for (const st of (spec.stages || [])) {{
        equippedByStage.push(!st.pob_code && st.live_stats?.view_gear || await decodePobEquippedJs(st.pob_code, sortedBases));
      }}
      const clsSlug = String(spec.base_class || "shadow").toLowerCase().replace(/[^a-z0-9]+/g, "");
      const treeAssets = {{
        frameUrl: "./assets/tree/frame.webp",
        skillsUrl: "./assets/tree/skills.webp",
        groupBgUrl: "./assets/tree/group-background.webp",
        classBgUrl: "./assets/tree/background-" + clsSlug + ".webp"
      }};
      const viewToken = await encodeCompactViewToken(spec);
      const shareUrl = explicitShareUrl || (PUBLIC_BASE_URL + "#" + viewToken);
      const shareCode = rawShareCode || viewToken;
      const agentSnippet = "Load this PoE2 " + (spec.patch || "1.0.0") + " build guide ('" + spec.title + "' - " + spec.base_class + "/" + spec.ascendancy + ") via `import_build_guide` so we can track, customize, or simulate it live:\\n" + shareCode;

      const tagsHtml = (spec.playstyle_tags || []).map(t => '<span class="badge">' + escHtml(t) + '</span>').join("");
      const pivotBadge = spec.endgame_pivot_ascendancy ? '<span class="badge accent">Optional Pivot: ' + escHtml(spec.endgame_pivot_ascendancy) + '</span>' : "";
      const heroMechText = String(spec.core_mechanic || spec.overview || "").trim();
      const heroMechHtml = heroMechText ? '<div class="hero-mechanic"><span class="hero-mechanic-lbl">Core Mechanic</span>' + escHtml(heroMechText) + '</div>' : "";
      const hasLvlStage = (spec.stages || []).some(st => /campaign|level|act/i.test(String(st.stage_type || "")));
      const mainSecTitle = ((spec.stages || []).length <= 1)
        ? "Passive Tree, Skill Links &amp; Gear"
        : (hasLvlStage ? "Passive Skill Tree, Gem Links &amp; Progression" : "Endgame Setup, Passive Tree &amp; Gear");

      const replacements = {{
        "__TITLE_ESC__": escHtml(spec.title || "PoE2 Build Guide"),
        "__SUBTITLE_ESC__": escHtml(spec.subtitle || String(spec.overview || "").slice(0, 160)),
        "__HERO_MECHANIC_HTML__": heroMechHtml,
        "__MAIN_SECTION_TITLE__": mainSecTitle,
        "__PATCH_ESC__": escHtml(String(spec.patch || "1.0.0").replace(/^patch\\s+/i, "")),
        "__CLASS_ESC__": escHtml(spec.base_class || ""),
        "__ASC_ESC__": escHtml(spec.ascendancy || ""),
        "__BUDGET_HTML__": spec.budget ? `<span class="badge">Cost: ${{escHtml(BUDGET_LABELS[String(spec.budget).trim().toLowerCase().replace(/[- ]/g, "_")] || spec.budget)}}</span>` : "",
        "__PIVOT_BADGE__": pivotBadge,
        "__TAGS_HTML__": tagsHtml,
        "__OVERVIEW_ESC__": escHtml(spec.overview || ""),
        "__MECH_LI__": (spec.mechanic_proof || []).map(m => "<li>" + escHtml(m) + "</li>").join(""),
        "__PROS_LI__": (spec.pros || []).map(p => "<li>" + escHtml(p) + "</li>").join(""),
        "__CONS_LI__": (spec.cons || []).map(c => "<li>" + escHtml(c) + "</li>").join("")
      }};

      let markup = GUIDE_MARKUP_TEMPLATE;
      Object.entries(replacements).forEach(([k, v]) => {{ markup = markup.split(k).join(v); }});
      mountEl.innerHTML = markup;
      document.title = (spec.title || "Build Guide") + " — PoE2 1.0 Viewer";

      const DATA = {{
        slug: spec.slug || "shared-build",
        title: spec.title || "Shared Build",
        baseClass: spec.base_class || "",
        ascendancy: spec.ascendancy || "",
        // A guide opened from a pasted code has no page of its own: its share link carries the whole guide.
        guideLink: new URLSearchParams(location.search).get("g") ? "" : (shareUrl || ""),
        shareCode,
        shareUrl,
        agentSnippet,
        howToPlay: normalizeHowToPlay(spec.how_to_play, spec.stages),
        tradeLeague: "{current_league()}",
        selfFound: spec.player_limits?.self_found === true,
        stages: (spec.stages || []).map(normalizeStage),
        validationFindings: normalizeFindings(spec.validation_findings),
        verificationTests: spec.verification_tests || [],
        scorecard: spec.scorecard || null,
        tree: treePayload,
        treeAssets,
        gemMeta,
        itemMeta: itemDb || {{}},
        equippedByStage
      }};

      document.getElementById("loadingBox").style.display = "none";
      mountEl.style.display = "block";
      document.getElementById("btnTogglePaste").style.display = "inline-flex";
      runGuideEngine(DATA);
    }} catch (err) {{
      document.getElementById("loadingBox").style.display = "none";
      document.getElementById("landingRoot").style.display = "block";
      showErr("Failed to open build guide: " + (err && err.message ? err.message : String(err)));
    }}
  }}

  async function loadFeatured() {{
    const grid = document.getElementById("featuredGrid");
    if (!grid) return;
    try {{
      const list = await fetch("./guides/index.json").then(r => r.json());
      if (!Array.isArray(list) || !list.length) {{
        grid.innerHTML = '<div style="font-size:12px;color:var(--muted-foreground);">Paste any POE2GUIDE1: or POE2VIEW1: code above to open it.</div>';
        return;
      }}
      grid.innerHTML = list.map(g =>
        '<button type="button" class="feat-card" data-slug="' + escHtml(g.slug) + '">' +
          '<div class="feat-title">' + escHtml(g.title) + '</div>' +
          '<div class="feat-sub">' + escHtml(g.subtitle) + '</div>' +
          '<div class="badges">' +
            '<span class="badge accent">' + escHtml(g.base_class) + ' &rarr; ' + escHtml(g.ascendancy) + '</span>' +
            '<span class="badge">Final version: ' + (g.score === null ? 'not graded' : escHtml(g.grade) + ' (' + escHtml(g.score) + '/10)') + '</span>' +
            '<span class="badge">Patch ' + escHtml(g.patch) + '</span>' +
          '</div>' +
        '</button>'
      ).join("");
      grid.querySelectorAll(".feat-card").forEach(btn => {{
        btn.addEventListener("click", () => {{
          const slug = btn.getAttribute("data-slug");
          history.pushState(null, "", "?g=" + encodeURIComponent(slug));
          bootFromLocation();
        }});
      }});
    }} catch (e) {{
      grid.innerHTML = '<div style="font-size:12px;color:var(--muted-foreground);">Paste any POE2GUIDE1: or POE2VIEW1: code above.</div>';
    }}
  }}

  async function bootFromLocation() {{
    showErr("");
    const hash = window.location.hash || "";
    if (CODE_RE.test(hash)) {{
      try {{
        const dec = await decodeGuideToken(hash);
        await mountGuide(dec.spec, dec.token, window.location.href);
        return;
      }} catch (e) {{
        showErr("Could not decode URL share code: " + (e && e.message ? e.message : String(e)));
      }}
    }}
    const params = new URLSearchParams(window.location.search || "");
    const slug = params.get("g");
    if (slug && /^[a-z0-9_-]+$/i.test(slug)) {{
      document.getElementById("loadingBox").style.display = "block";
      document.getElementById("landingRoot").style.display = "none";
      try {{
        const payload = await fetch("./guides/" + slug + ".guide.json").then(r => {{
          if (!r.ok) throw new Error("Guide '" + slug + "' not found");
          return r.json();
        }});
        await mountGuide(payload.spec || payload, payload.share_code || "", PUBLIC_BASE_URL + "?g=" + slug);
        return;
      }} catch (e) {{
        document.getElementById("loadingBox").style.display = "none";
        document.getElementById("landingRoot").style.display = "block";
        showErr(e && e.message ? e.message : String(e));
      }}
    }}
    document.getElementById("guideMount").style.display = "none";
    document.getElementById("landingRoot").style.display = "block";
    document.getElementById("btnTogglePaste").style.display = "none";
  }}

  document.getElementById("btnOpenPaste").addEventListener("click", async () => {{
    showErr("");
    const raw = document.getElementById("pasteInput").value;
    try {{
      const dec = await decodeGuideToken(raw);
      const compact = await encodeCompactViewToken(dec.spec);
      history.replaceState(null, "", "#" + compact);
      await mountGuide(dec.spec, dec.token, PUBLIC_BASE_URL + "#" + compact);
    }} catch (e) {{
      showErr(e && e.message ? e.message : String(e));
    }}
  }});

  document.getElementById("btnMakeLink").addEventListener("click", async () => {{
    showErr("");
    const raw = document.getElementById("pasteInput").value;
    try {{
      const dec = await decodeGuideToken(raw);
      const compact = await encodeCompactViewToken(dec.spec);
      const url = PUBLIC_BASE_URL + "#" + compact;
      await navigator.clipboard.writeText(url);
      const t = document.getElementById("landingToast");
      t.textContent = "Copied public link (" + Math.round(url.length / 1024 * 10) / 10 + " KB)!";
      setTimeout(() => {{ t.textContent = ""; }}, 3000);
    }} catch (e) {{
      showErr(e && e.message ? e.message : String(e));
    }}
  }});

  document.getElementById("btnTogglePaste").addEventListener("click", () => {{
    document.getElementById("guideMount").style.display = "none";
    document.getElementById("landingRoot").style.display = "block";
    document.getElementById("btnTogglePaste").style.display = "none";
    history.pushState(null, "", "./");
  }});

  document.getElementById("viewerHomeLink").addEventListener("click", (e) => {{
    e.preventDefault();
    document.getElementById("guideMount").style.display = "none";
    document.getElementById("landingRoot").style.display = "block";
    document.getElementById("btnTogglePaste").style.display = "none";
    history.pushState(null, "", "./");
  }});

  window.addEventListener("hashchange", bootFromLocation);
  window.addEventListener("popstate", bootFromLocation);
  loadFeatured();
  bootFromLocation();
}})();
</script>
</body>
</html>
"""
    # Only this page's own script may run, so nothing hidden in a shared guide can. Browsers hash it with plain line ends.
    script = html_doc[html_doc.index("<script>") + len("<script>") : html_doc.rindex("</script>")].replace("\r\n", "\n")
    own = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii")
    html_doc = html_doc.replace(
        "__CSP__",
        f"default-src 'none'; script-src 'sha256-{own}'; style-src 'unsafe-inline'; img-src 'self' data: https://cdn.poe2db.tw; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'",
        1,
    )
    out_path = docs_dir / "index.html"
    out_path.write_text(html_doc, encoding="utf-8")
    return out_path


def build_pages_viewer(docs_dir: Path = DOCS_DIR) -> dict[str, Any]:
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / ".nojekyll").write_text("", encoding="utf-8")
    copied_assets = _copy_tree_assets(docs_dir)
    tree_info = _export_full_tree_json(docs_dir)
    gem_info = _export_gem_meta_json(docs_dir)
    item_info = _export_item_meta_json(docs_dir)
    featured = _export_showcase_guides(docs_dir)
    index_path = _build_index_html(docs_dir)
    return {
        "index_html": str(index_path),
        "index_kb": round(index_path.stat().st_size / 1024, 1),
        "tree_assets_count": len(copied_assets),
        "tree_json": tree_info,
        "gem_meta_json": gem_info,
        "item_meta_json": item_info,
        "featured_guides": len(featured),
    }


if __name__ == "__main__":
    res = build_pages_viewer()
    print(json.dumps(res, indent=2))
