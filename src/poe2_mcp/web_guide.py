"""Maxroll-style interactive HTML guide generator, local library server, and agent share/import."""

from __future__ import annotations

import base64
import html
import http.server
import itertools
import json
import math
import os
import re
import shutil
import socketserver
import sqlite3
import struct
import urllib.request
import uuid
import webbrowser
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from poe2_mcp import build_review, damage_coverage, privacy
from poe2_mcp.condition_checks import CYCLE_SKILLS, measure_curses, measure_setup, recorded_cycle_rate
from poe2_mcp.config import DATA_DIR, DATAMINE_DIR, DB_PATH, GUIDES_DIR, USER_POB2_BUILDS_DIR, ensure_directories
from poe2_mcp.feel_audit import (
    _grade_from_score,
    _mana_unmeasured_text,
    audit_build_feel,
    resolve_stage_type,
    sustained_dps_estimate,
    unmeasured_mana_skill,
)
from poe2_mcp.guide_preflight import (
    BLOCKING_CODES,
    WORTH_FIXING,
    DAMAGE_PROFILE_KEYS,
    GAP_FIELDS,
    UPKEEP_FIELDS,
    GuidePreflightError,
    build_report,
    check_authored_fields,
    finding,
    compare_with_rules,
    CONFIDENCE_LABELS,
    damage_range,
    figure_range,
    gap_range,
    is_valid_dps,
    kept_on_purpose,
    main_dps,
    measured_dps,
    parse_guide_spec,
    profile_confidence,
    run_preflight,
    unmeasured_mana_claims,
    unverified_mana_mark,
)
# Bound at import, so the scorecard counts buttons with the same rule as the comfort check.
from poe2_mcp.rotation_validation import _names_pattern, rotation_presses
from poe2_mcp.guide_schema import (
    BuildGuideSpec,
    decode_guide_share_code,
    encode_guide_share_code,
    format_agent_share_snippet,
    format_guide_share_url,
)
from poe2_mcp.pob_client import PoB2Client, get_pob_client
from poe2_mcp.pob_codec import check_build_xml, decode_pob_code, drop_unequipped_items, encode_pob_code, strip_code_identifiers, strip_identifiers
from poe2_mcp.rotation_cost import other_set_warnings
from poe2_mcp.trade_search import build_trade_searches, current_league
from poe2_mcp.tree_layout import build_guide_tree_payload, web_tree_assets


_RADAR_AXES = [
    ("clear_speed", "Clear"),
    ("bossing", "Bossing"),
    ("survivability", "Tank"),
    ("button_comfort", "Comfort"),
    ("sustain", "Sustain"),
    ("swap_smoothness", "Swap"),
]

_PAREN_RE = re.compile(r"\s*\([^)]*\)\s*")
_TOKEN_SPLIT_RE = re.compile(r"\s*(?:->|\bOR\b|/|\+)\s*")


def _safe_json_for_script(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


_CDN_IMAGE_BASE = "https://cdn.poe2db.tw/image/"


def _icon_path_to_cdn_url(icon_path: str) -> str:
    cleaned = (icon_path or "").strip().lstrip("/")
    if not cleaned:
        return ""
    webp = re.sub(r"\.(dds|png)$", ".webp", cleaned, flags=re.I)
    return _CDN_IMAGE_BASE + webp


def _stage_tree_assets(out_dir: Path, base_class: str) -> None:
    """Copy real PoE2 passive sprite sheets (frame.webp, skills.webp, class medallion) beside published HTML guides."""
    src_dir = web_tree_assets()
    if not src_dir.is_dir():
        return
    dst_dir = out_dir / "assets" / "tree"
    dst_dir.mkdir(parents=True, exist_ok=True)
    cls_slug = re.sub(r"[^a-z]+", "", (base_class or "").lower())
    files = ["frame.webp", "skills.webp", "group-background.webp"]
    if cls_slug:
        files.append(f"background-{cls_slug}.webp")
    for fname in files:
        src = src_dir / fname
        dst = dst_dir / fname
        if src.is_file():
            try:
                if not dst.is_file() or dst.stat().st_size != src.stat().st_size:
                    shutil.copy2(src, dst)
            except OSError:
                pass


def _inline_tree_asset_data_uri(filename: str) -> str:
    """Inline a PoE2 TreeData/1_0 .webp sprite sheet as a base64 data URI for zero-dependency standalone HTML."""
    fp = web_tree_assets() / filename
    if not fp.is_file():
        return ""
    try:
        b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
        return f"data:image/webp;base64,{b64}"
    except OSError:
        return ""


def _cached_gem_icon_data_uri(icon_path: str) -> str:
    """Return a tiny (~1.8 KB) base64 webp data URI for a PoE2 gem icon, cached locally in data/icon_cache."""
    url = _icon_path_to_cdn_url(icon_path)
    if not url:
        return ""
    rel = re.sub(r"[^A-Za-z0-9._-]+", "_", re.sub(r"\.(dds|png)$", ".webp", icon_path.strip().lstrip("/"), flags=re.I))
    cache_dir = DATA_DIR / "icon_cache"
    cache_file = cache_dir / rel
    raw: bytes | None = None
    if cache_file.is_file() and cache_file.stat().st_size > 100:
        try:
            raw = cache_file.read_bytes()
        except OSError:
            raw = None
    if raw is None:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=4) as resp:
                if resp.status == 200:
                    data = resp.read()
                    if len(data) > 100 and len(data) < 65536:
                        raw = data
                        try:
                            cache_dir.mkdir(parents=True, exist_ok=True)
                            cache_file.write_bytes(raw)
                        except OSError:
                            pass
        except Exception:
            return url
    if raw:
        return "data:image/webp;base64," + base64.b64encode(raw).decode("ascii")
    return url


def _lookup_gem_row(conn: sqlite3.Connection, raw_gem: str) -> sqlite3.Row | None:
    """Resolve a possibly annotated skill string to the closest row in data/poe2.db."""
    text = (raw_gem or "").strip()
    if not text:
        return None
    candidates: list[str] = [text]
    stripped = _PAREN_RE.sub(" ", text).strip()
    if stripped and stripped not in candidates:
        candidates.append(stripped)
    for part in _TOKEN_SPLIT_RE.split(stripped or text):
        p = _PAREN_RE.sub(" ", part).strip()
        if p and p not in candidates:
            candidates.append(p)

    cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    extra_cols = []
    for c in (
        "game_id",
        "icon_path",
        "crafting_level",
        "is_lineage",
        "mana_cost",
        "base_crit",
        "damage_eff",
        "attack_speed_mult_pct",
        "weapon_types",
    ):
        extra_cols.append(c if c in cols else f"'' AS {c}")
    sel = (
        "SELECT name, gem_type, spirit_cost, req_str, req_dex, req_int, tag_string, description, "
        + ", ".join(extra_cols)
        + " FROM gems WHERE LOWER(name) = ? LIMIT 1"
    )
    for cand in candidates:
        row = conn.execute(sel, (cand.lower(),)).fetchone()
        if row is not None:
            return row
    return None


def _classify_gem_color(raw_gem: str, row: sqlite3.Row | None) -> str:
    lower = (raw_gem or "").lower()
    if "herald" in lower or "spirit" in lower:
        return "spirit"
    if row is not None:
        spirit = float(row["spirit_cost"] or 0.0)
        gtype = str(row["gem_type"] or "")
        if spirit > 0 or gtype == "Buff":
            return "spirit"
        rs = int(row["req_str"] or 0)
        rd = int(row["req_dex"] or 0)
        ri = int(row["req_int"] or 0)
        mx = max(rs, rd, ri)
        if mx <= 0:
            return "hyb"
        winners = [k for k, v in (("str", rs), ("dex", rd), ("int", ri)) if v == mx]
        return winners[0] if len(winners) == 1 else "hyb"
    if any(k in lower for k in ("mark", "rapid", "poison", "wind", "arrow")):
        return "dex"
    return "hyb"


def _extract_pick_gem_name(raw_pick: str) -> str:
    """Extract primary gem name from a leveling pick like 'Uncut Skill Gem I -> Shroud (...)'."""
    text = (raw_pick or "").strip()
    for arrow in ("->", "\u2192"):
        if arrow in text:
            text = text.split(arrow, 1)[1].strip()
            break
    return _PAREN_RE.sub(" ", text).strip()


def _build_gem_meta_map(
    spec: BuildGuideSpec,
    db_path: Path | None = None,
    inline_icons: bool = True,
) -> dict[str, dict[str, Any]]:
    """Enrich gem chips across all stages with PoE2 database tooltips and socket colors."""
    gem_names: list[str] = []
    seen: set[str] = set()
    for st in spec.stages:
        for sk in st.skills:
            for g in sk.gems:
                gs = str(g).strip()
                if gs and gs not in seen:
                    seen.add(gs)
                    gem_names.append(gs)
        for lv in getattr(st, "leveling_steps", []) or []:
            for pick in getattr(lv, "uncut_picks", []) or []:
                pg = _extract_pick_gem_name(str(pick))
                if pg and pg not in seen:
                    seen.add(pg)
                    gem_names.append(pg)

    if not gem_names:
        return {}

    target_db = Path(db_path or DB_PATH)
    conn: sqlite3.Connection | None = None
    if target_db.exists():
        try:
            conn = sqlite3.connect(str(target_db))
            conn.row_factory = sqlite3.Row
        except Exception:
            conn = None

    meta: dict[str, dict[str, Any]] = {}
    try:
        for raw_gem in gem_names:
            row = _lookup_gem_row(conn, raw_gem) if conn is not None else None
            lower = raw_gem.lower()
            is_preview = (row is None) and any(
                k in lower
                for k in (
                    "pre-launch",
                    "launch active",
                    "launch reveal",
                )
            )
            if row is not None:
                raw_icon_path = str(row["icon_path"] or "")
                icon_url = (
                    (_cached_gem_icon_data_uri(raw_icon_path) if inline_icons else _icon_path_to_cdn_url(raw_icon_path))
                    if raw_icon_path
                    else ""
                )
                c_lvl = int(row["crafting_level"] or 0) if str(row["crafting_level"] or "").isdigit() else 0
                is_lin = bool(int(row["is_lineage"] or 0)) if str(row["is_lineage"] or "").isdigit() else False
                mana = float(row["mana_cost"] or 0.0) if row["mana_cost"] not in (None, "") else 0.0
                crit = float(row["base_crit"] or 0.0) if row["base_crit"] not in (None, "") else 0.0
                dmg_eff = float(row["damage_eff"] or 0.0) if row["damage_eff"] not in (None, "") else 0.0
                atk_spd = float(row["attack_speed_mult_pct"] or 0.0) if row["attack_speed_mult_pct"] not in (None, "") else 0.0
                wtypes = str(row["weapon_types"] or "").strip()
                meta[raw_gem] = {
                    "color": _classify_gem_color(raw_gem, row),
                    "type": str(row["gem_type"] or ""),
                    "spirit": float(row["spirit_cost"] or 0.0),
                    "mana": mana,
                    "crit": round(crit, 2),
                    "dmgEff": round(dmg_eff, 1),
                    "atkSpd": round(atk_spd, 1),
                    "weapons": wtypes,
                    "tags": str(row["tag_string"] or ""),
                    "desc": str(row["description"] or ""),
                    "matched": str(row["name"] or ""),
                    "gameId": str(row["game_id"] or ""),
                    "iconUrl": icon_url,
                    "tier": c_lvl,
                    "lineage": is_lin,
                    "preview": is_preview,
                }
            else:
                meta[raw_gem] = {
                    "color": _classify_gem_color(raw_gem, None),
                    "type": "Pre-Launch 1.0" if is_preview else "",
                    "spirit": 0.0,
                    "mana": 0.0,
                    "tags": "Pre-Launch 1.0 Reveal" if is_preview else "",
                    "desc": (
                        "Brand-new Patch 1.0 launch skill — exact scaling & tags are verified once Steam patches."
                        if is_preview
                        else ""
                    ),
                    "matched": "",
                    "gameId": "",
                    "iconUrl": "",
                    "tier": 0,
                    "lineage": False,
                    "preview": is_preview,
                }
    finally:
        if conn is not None:
            conn.close()
    return meta


_POB_MOD_TAG_RE = re.compile(r"\{[^}]+\}")
_POB_ITEM_META_PREFIXES = (
    "Unique ID:",
    "Item Level:",
    "Quality:",
    "Sockets:",
    "Rune:",
    "LevelReq:",
    "Implicits:",
    "Armour:",
    "Evasion:",
    "Energy Shield:",
    "Ward:",
    "Charm Slots:",
    "ArmourBasePercentile:",
    "EvasionBasePercentile:",
    "EnergyShieldBasePercentile:",
    "Variant:",
    "Selected Variant:",
    "Selected Variant Group:",
    "Version:",
    "Selected Version:",
    "Has Alt Variant:",
    "Selected Alt Variant:",
    "Radius:",
    "Crafted:",
    "Prefix:",
    "Suffix:",
    "Catalyst:",
    "CatalystQuality:",
    "QualityType:",
    "Corrupted",
    "Mirrored",
    "Split",
    "Sanctified",
    "Unidentified",
    "Limited to:",
)


def _clean_pob_mod_line(line: str) -> tuple[str, bool]:
    is_rune = "{rune}" in line.lower() or "{enchant}" in line.lower()
    cleaned = _POB_MOD_TAG_RE.sub("", line).strip()
    return cleaned, is_rune


def _parse_pob_item_block(raw_text: str, base_names_desc: list[str] | None = None) -> dict[str, Any] | None:
    """Parse a PoB2 `<Item>` text block into compact structured data for the paper-doll & hover tooltip."""
    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    if not lines:
        return None
    idx = 0
    rarity = "rare"
    if lines[0].startswith("Rarity:"):
        rarity = lines[0].split(":", 1)[1].strip().lower()
        idx = 1
    if idx >= len(lines):
        return None
    name = lines[idx]
    idx += 1
    base = ""
    if rarity in ("rare", "unique") and idx < len(lines) and not any(lines[idx].startswith(p) for p in _POB_ITEM_META_PREFIXES):
        base = lines[idx]
        idx += 1
    else:
        # Magic / Normal item: infer base from longest matching base name substring
        base = name
        if base_names_desc:
            nlow = name.lower()
            for bn in base_names_desc:
                if bn.lower() in nlow:
                    base = bn
                    break

    ilvl = 0
    qual = 0
    req = 0
    socks = ""
    defs: list[str] = []
    runes: list[str] = []
    imp_count = 0
    corrupted = False
    while idx < len(lines):
        ln = lines[idx]
        if ln.startswith("Implicits:"):
            try:
                imp_count = int(ln.split(":", 1)[1].strip())
            except ValueError:
                imp_count = 0
            idx += 1
            break
        if ln.startswith("Item Level:"):
            try:
                ilvl = int(ln.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("Quality:"):
            try:
                qual = int(ln.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("LevelReq:"):
            try:
                req = int(ln.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("Sockets:"):
            socks = ln.split(":", 1)[1].strip()
        elif ln.startswith("Rune:"):
            rname = ln.split(":", 1)[1].strip()
            if rname:
                runes.append(rname)
        elif ln.startswith(("Armour:", "Evasion:", "Energy Shield:", "Ward:", "Charm Slots:")):
            defs.append(ln)
        elif ln == "Corrupted":
            corrupted = True
        elif not any(ln.startswith(p) for p in _POB_ITEM_META_PREFIXES):
            break
        idx += 1

    rune_mods: list[str] = []
    implicits: list[str] = []
    for _ in range(imp_count):
        if idx >= len(lines):
            break
        cleaned, is_rune = _clean_pob_mod_line(lines[idx])
        idx += 1
        if not cleaned:
            continue
        if is_rune:
            rune_mods.append(cleaned)
        else:
            implicits.append(cleaned)

    mods: list[str] = []
    while idx < len(lines):
        ln = lines[idx]
        idx += 1
        if ln == "Corrupted":
            corrupted = True
            continue
        if any(ln.startswith(p) for p in ("Unique ID:", "Variant:", "Selected Variant:", "Selected Variant Group:", "Version:", "Selected Version:", "Radius:", "Prefix:", "Suffix:")):
            continue
        cleaned, _ = _clean_pob_mod_line(ln)
        if cleaned:
            mods.append(cleaned)

    out: dict[str, Any] = {"n": name, "b": base, "r": rarity}
    if ilvl:
        out["ilvl"] = ilvl
    if qual:
        out["q"] = qual
    if req:
        out["req"] = req
    if socks:
        out["socks"] = socks
    if defs:
        out["defs"] = defs
    if runes:
        out["runes"] = runes
    if rune_mods:
        out["rmods"] = rune_mods
    if implicits:
        out["imp"] = implicits
    if mods:
        out["mods"] = mods[:14]
    if corrupted:
        out["cor"] = True
    return out


def _extract_pob_equipped_items(pob_code: str, base_names_desc: list[str] | None = None) -> dict[str, Any]:
    """Extract equipped gear slots, flasks, charms, and socketed jewels from a stage's PoB2 code."""
    if not (pob_code or "").strip():
        return {"slots": {}, "jewels": []}
    try:
        xml = decode_pob_code(pob_code.strip())
        root = ET.fromstring(xml)
    except Exception:
        return {"slots": {}, "jewels": []}

    items_el = root.find("Items")
    if items_el is None:
        return {"slots": {}, "jewels": []}

    items_by_id: dict[str, dict[str, Any]] = {}
    for it in items_el.findall("Item"):
        iid = str(it.attrib.get("id") or "")
        if not iid:
            continue
        parsed = _parse_pob_item_block(it.text or "", base_names_desc=base_names_desc)
        if parsed:
            items_by_id[iid] = parsed

    slots_out: dict[str, dict[str, Any]] = {}
    active_set_id = items_el.attrib.get("activeItemSet")
    item_sets = items_el.findall("ItemSet")
    chosen_set = None
    if active_set_id:
        for iset in item_sets:
            if iset.attrib.get("id") == active_set_id:
                chosen_set = iset
                break
    if chosen_set is None and item_sets:
        chosen_set = item_sets[0]

    slot_containers = [chosen_set] if chosen_set is not None else [items_el]
    for cont in slot_containers:
        for sl in cont.findall("Slot"):
            sname = str(sl.attrib.get("name") or "").strip()
            iid = str(sl.attrib.get("itemId") or "0")
            if sname and iid != "0" and iid in items_by_id:
                slots_out[sname] = items_by_id[iid]

    jewels_out: list[dict[str, Any]] = []
    seen_j: set[str] = set()
    tree_el = root.find("Tree")
    if tree_el is not None:
        for sock in tree_el.findall(".//Socket"):
            iid = str(sock.attrib.get("itemId") or "0")
            nid = str(sock.attrib.get("nodeId") or "")
            if iid != "0" and iid in items_by_id and iid not in seen_j:
                seen_j.add(iid)
                j_copy = dict(items_by_id[iid])
                if nid:
                    j_copy["nodeId"] = nid
                jewels_out.append(j_copy)

    return {"slots": slots_out, "jewels": jewels_out}


def _format_base_stats_lines(raw_json_str: str) -> list[str]:
    """Summarize PoE2 base weapon or armour stats from `bases.raw_json`."""
    try:
        raw = json.loads(raw_json_str or "{}")
    except Exception:
        return []
    lines: list[str] = []
    w = raw.get("weapon")
    if isinstance(w, dict):
        dmg_parts: list[str] = []
        for kmin, kmax, lbl in (
            ("PhysicalMin", "PhysicalMax", "Phys"),
            ("FireMin", "FireMax", "Fire"),
            ("ColdMin", "ColdMax", "Cold"),
            ("LightningMin", "LightningMax", "Light"),
            ("ChaosMin", "ChaosMax", "Chaos"),
        ):
            lo, hi = w.get(kmin), w.get(kmax)
            if lo or hi:
                dmg_parts.append(f"{lbl} {int(lo or 0)}-{int(hi or 0)}")
        if dmg_parts:
            lines.append("Base Dmg: " + ", ".join(dmg_parts))
        crit = w.get("CritChanceBase")
        aps = w.get("AttackRateBase")
        meta_parts: list[str] = []
        if crit:
            meta_parts.append(f"Base Crit {crit}%")
        if aps:
            meta_parts.append(f"APS {aps:.2f}" if isinstance(aps, (int, float)) else f"APS {aps}")
        if meta_parts:
            lines.append(" • ".join(meta_parts))
    a = raw.get("armour")
    if isinstance(a, dict):
        aparts: list[str] = []
        for k, lbl in (("Armour", "Armour"), ("Evasion", "Evasion"), ("EnergyShield", "ES"), ("Ward", "Ward")):
            if a.get(k):
                aparts.append(f"Base {lbl}: {int(a[k])}")
        if a.get("BlockChance"):
            aparts.append(f"Block: {a['BlockChance']}%")
        if aparts:
            lines.append(" • ".join(aparts))
    return lines


def _extract_item_lookup_names(raw: str) -> list[str]:
    """Split strings like 'Hexed Blade / Bloodletting Dagger' or 'Ruby + Amethyst Ring' into lookup candidates."""
    text = (raw or "").strip()
    if not text:
        return []
    out: list[str] = [text]
    stripped = _PAREN_RE.sub(" ", text).strip()
    if stripped and stripped not in out:
        out.append(stripped)
    for part in _TOKEN_SPLIT_RE.split(stripped or text):
        p = part.strip()
        if p and p not in out:
            out.append(p)
    # Handle shorthand like 'Ruby / Amethyst Ring' -> 'Ruby Ring', 'Amethyst Ring'
    m_ring = re.match(r"^([A-Za-z]+)\s*[/+]\s*([A-Za-z]+)\s+(Ring|Amulet|Belt|Charm|Flask)$", stripped, re.I)
    if m_ring:
        for prefix in (m_ring.group(1), m_ring.group(2)):
            cand = f"{prefix} {m_ring.group(3)}"
            if cand not in out:
                out.append(cand)
    return out


def _load_datamine_unique_icons() -> dict[str, str]:
    """Fallback unique art lookup from local datamine snapshot for brand-new Patch 1.0 uniques."""
    snap_path = DATAMINE_DIR / "latest_snapshot.json"
    if not snap_path.is_file():
        return {}
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, str] = {}
    for u in snap.get("uniques") or []:
        if not isinstance(u, dict):
            continue
        nm = str(u.get("name") or "").strip().lower()
        ic = str(u.get("icon_path") or "").strip()
        if nm and ic and nm not in out:
            out[nm] = ic
    return out


def _build_item_meta_map(
    spec: BuildGuideSpec,
    equipped_by_stage: list[dict[str, Any]],
    db_path: Path | None = None,
    inline_icons: bool = False,
) -> dict[str, dict[str, Any]]:
    """Build real PoE2 art + base stats + unique mods lookup for all referenced gear, flasks, charms, & jewels."""
    want_names: list[str] = []
    seen: set[str] = set()

    def _add(raw: str) -> None:
        for cand in _extract_item_lookup_names(raw):
            cl = cand.lower()
            if cl and cl not in seen:
                seen.add(cl)
                want_names.append(cand)

    for st in spec.stages:
        for gp in st.gear_priorities:
            _add(gp.target_base)
            _add(gp.unique_option)
    for eq in equipped_by_stage:
        for it in (eq.get("slots") or {}).values():
            _add(str(it.get("n") or ""))
            _add(str(it.get("b") or ""))
        for j in eq.get("jewels") or []:
            _add(str(j.get("n") or ""))
            _add(str(j.get("b") or ""))
    # Ensure default flasks/charms/jewels have art even on guides without PoB equipped items
    for fallback_base in ("Ultimate Life Flask", "Ultimate Mana Flask", "Dousing Charm", "Thawing Charm", "Emerald", "Ruby", "Sapphire"):
        _add(fallback_base)

    target_db = Path(db_path or DB_PATH)
    if not target_db.exists():
        return {}

    dm_unique_icons = _load_datamine_unique_icons()
    meta: dict[str, dict[str, Any]] = {}
    try:
        conn = sqlite3.connect(str(target_db))
        conn.row_factory = sqlite3.Row
    except Exception:
        return {}

    try:
        u_cols = {r[1] for r in conn.execute("PRAGMA table_info(uniques)").fetchall()}
        b_cols = {r[1] for r in conn.execute("PRAGMA table_info(bases)").fetchall()}
        u_icon_sel = "icon_path" if "icon_path" in u_cols else "'' AS icon_path"
        b_icon_sel = "icon_path" if "icon_path" in b_cols else "'' AS icon_path"

        def _resolve_icon(raw_icon: str) -> str:
            if not raw_icon:
                return ""
            return _cached_gem_icon_data_uri(raw_icon) if inline_icons else _icon_path_to_cdn_url(raw_icon)

        for name in want_names:
            nlow = name.lower()
            if nlow in meta:
                continue
            urow = conn.execute(
                f"SELECT name, base_type, item_class, slot, mods_text, {u_icon_sel} FROM uniques WHERE LOWER(name) = ? LIMIT 1",
                (nlow,),
            ).fetchone()
            if urow is not None:
                raw_ic = str(urow["icon_path"] or "") or dm_unique_icons.get(nlow, "")
                # Also grab base stats if available
                brow = conn.execute(
                    f"SELECT req_level, req_str, req_dex, req_int, implicit, raw_json, {b_icon_sel} FROM bases WHERE LOWER(name) = ? LIMIT 1",
                    (str(urow["base_type"] or "").lower(),),
                ).fetchone()
                if not raw_ic and brow is not None:
                    raw_ic = str(brow["icon_path"] or "")
                mods_list = [ln.strip() for ln in str(urow["mods_text"] or "").splitlines() if ln.strip()][:12]
                meta[nlow] = {
                    "name": str(urow["name"] or name),
                    "rarity": "unique",
                    "baseType": str(urow["base_type"] or ""),
                    "itemClass": str(urow["item_class"] or ""),
                    "slot": str(urow["slot"] or ""),
                    "iconUrl": _resolve_icon(raw_ic),
                    "reqLevel": int(brow["req_level"] or 0) if brow is not None else 0,
                    "reqStr": int(brow["req_str"] or 0) if brow is not None else 0,
                    "reqDex": int(brow["req_dex"] or 0) if brow is not None else 0,
                    "reqInt": int(brow["req_int"] or 0) if brow is not None else 0,
                    "baseStats": _format_base_stats_lines(str(brow["raw_json"] or "")) if brow is not None else [],
                    "implicit": str(brow["implicit"] or "") if brow is not None else "",
                    "mods": mods_list,
                }
                continue

            brow = conn.execute(
                f"SELECT name, item_class, sub_type, slot, req_level, req_str, req_dex, req_int, implicit, raw_json, {b_icon_sel} FROM bases WHERE LOWER(name) = ? LIMIT 1",
                (nlow,),
            ).fetchone()
            if brow is not None:
                raw_ic = str(brow["icon_path"] or "")
                meta[nlow] = {
                    "name": str(brow["name"] or name),
                    "rarity": "rare",
                    "baseType": str(brow["name"] or name),
                    "itemClass": str(brow["item_class"] or ""),
                    "slot": str(brow["slot"] or ""),
                    "iconUrl": _resolve_icon(raw_ic),
                    "reqLevel": int(brow["req_level"] or 0),
                    "reqStr": int(brow["req_str"] or 0),
                    "reqDex": int(brow["req_dex"] or 0),
                    "reqInt": int(brow["req_int"] or 0),
                    "baseStats": _format_base_stats_lines(str(brow["raw_json"] or "")),
                    "implicit": str(brow["implicit"] or ""),
                    "mods": [],
                }
                continue

            # Brand-new 1.0 unique present in datamine snapshot (e.g. Viper's Pledge)
            if nlow in dm_unique_icons:
                meta[nlow] = {
                    "name": name,
                    "rarity": "unique",
                    "baseType": "",
                    "itemClass": "",
                    "slot": "",
                    "iconUrl": _resolve_icon(dm_unique_icons[nlow]),
                    "reqLevel": 0,
                    "reqStr": 0,
                    "reqDex": 0,
                    "reqInt": 0,
                    "baseStats": [],
                    "implicit": "",
                    "mods": [],
                }
    finally:
        conn.close()
    return meta


def _load_sorted_base_names(db_path: Path | None = None) -> list[str]:
    target_db = Path(db_path or DB_PATH)
    if not target_db.exists():
        return []
    try:
        with sqlite3.connect(str(target_db)) as conn:
            names = [str(r[0]) for r in conn.execute("SELECT DISTINCT name FROM bases WHERE name != ''").fetchall()]
            names.sort(key=len, reverse=True)
            return names
    except Exception:
        return []


def _compact_stage_for_ui(st: Any) -> dict[str, Any]:
    """Serialize stage data needed by HTML tracker while keeping embed size compact."""
    d = st.model_dump()
    ls = d.get("live_stats") or {}
    if ls:
        d["live_stats"] = {
            "character": {
                k: (ls.get("character") or {}).get(k)
                for k in ("class_name", "ascendancy_name", "level", "passive_points_used", "ascendancy_points_used")
            },
            "offense": ls.get("offense") or {},
            "defense": ls.get("defense") or {},
            **({"setup_check": ls["setup_check"]} if ls.get("setup_check") else {}),
        }
    live = getattr(st, "live_stats", None)
    for key, profile in (d.get("damage_profiles") or {}).items():
        if isinstance(profile, dict):
            profile["confidence"] = profile_confidence(profile, live)
            skill, stale = unmeasured_mana_claims(profile, live)
            if stale:  # shown beside the author's words, which are kept as written
                profile["unverified_mana"], profile["mana_note"] = stale, unverified_mana_mark(skill)
    if d.get("feel_audit"):
        d["feel_audit"] = confident_audit(d["feel_audit"], st)
    return d


_AGAINST = {"None": " against normal monsters", "Boss": " against a map boss", "Pinnacle": " against a pinnacle boss", "Uber": " against an uber boss"}
_GRADES = ("D", "C", "B", "A", "S", "S+")
# Weights of the overall score in feel_audit.audit_build_feel (read here, never changed here).
_SCORE_WEIGHTS = {"clear_speed": 0.22, "bossing": 0.20, "survivability": 0.24, "button_comfort": 0.12, "sustain": 0.12,
                  "swap_smoothness": 0.10}
_UNMEASURED_SUSTAIN_CAP = 6.8
_ROTATION_WHAT = {
    "estimate": "an estimate, not measured",
    "unverified": "not verified: it is credited to a tool, but no PoB2 number saved with this stage matches it",
    "unknown": "not explained: its method does not say how it was obtained",
}
_ROTATION_LABELS = {"estimate": "Estimated rotation DPS (not measured)", "unverified": "Rotation DPS (not verified against PoB2)",
                    "unknown": "Rotation DPS (basis not stated)"}


def _number_or(value: Any, default: float | None) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default


def _regrade(audit: dict[str, Any], scores: dict[str, Any], gates: list[dict[str, Any]], overall: float) -> str:
    """The letter for a lowered score, with feel_audit's caps; never better than the saved letter."""
    graded = min(overall, 7.3) if any((_number_or((v or {}).get("score"), 10.0) or 0.0) < 5.0 for v in scores.values()) else overall
    if any(g.get("status") == "FAIL" and g.get("category") in ("Mana Sustain", "Life Sustain", "Fragile") for g in gates):
        graded = min(graded, 6.1)
    letter = _grade_from_score(graded, sum(1 for g in gates if g.get("status") == "FAIL"))
    old = str(audit.get("grade") or "")
    return min((letter, old), key=_GRADES.index) if old in _GRADES else letter


def _grade_words(card: dict[str, Any], missing: str = "-") -> str:
    """'B (7.1/10)', or 'not graded' when the audit could not work out a total."""
    if "overall_score" in card and card["overall_score"] is None:
        return "not graded"
    return f"{card.get('grade', missing)} ({card.get('overall_score', 0)}/10)"


def _rescored(audit: dict[str, Any], scores: dict[str, Any], gates: list[dict[str, Any]]) -> dict[str, Any]:
    """overall_score and grade after a correction lowered component scores.

    When the saved overall is feel_audit's weighted sum of the six saved scores, the overall is summed again from the
    corrected scores before rounding (5.2, 6.8, 4.5, 6.5, 6.8, 9.4 give 6.12, so 6.1 and C, not the saved 6.4 minus a
    rounded change). Otherwise the weighted change is taken off the saved overall. Never higher than saved."""
    old_overall = _number_or(audit.get("overall_score"), None)
    if old_overall is None:
        return {}
    old_scores = audit.get("scores") or {}

    def score(d: dict[str, Any], k: str) -> float | None:
        return _number_or((d.get(k) or {}).get("score") if isinstance(d.get(k), dict) else None, None)

    olds = {k: score(old_scores, k) for k in _SCORE_WEIGHTS}
    news = {k: score(scores, k) for k in _SCORE_WEIGHTS}
    if all(v is not None for v in (*olds.values(), *news.values())) and abs(
            sum(w * olds[k] for k, w in _SCORE_WEIGHTS.items()) - old_overall) <= 0.051:
        overall = round(sum(w * news[k] for k, w in _SCORE_WEIGHTS.items()), 1)
    else:
        changed = [k for k in _SCORE_WEIGHTS if olds[k] is not None and news[k] is not None]
        overall = round(old_overall - sum(_SCORE_WEIGHTS[k] * (olds[k] - news[k]) for k in changed), 1)
    overall = min(overall, old_overall)
    return {"overall_score": overall, "grade": _regrade(audit, scores, gates, overall)}


def _verdict_after(audit: dict[str, Any], gates: list[dict[str, Any]]) -> str | None:
    """The saved verdict, unless a correction turned a check into a FAIL that the verdict does not name."""
    from poe2_mcp.feel_audit import _GATE_NAMES, STAGE_NAMES

    before = {g.get("category") for g in audit.get("gates") or [] if g.get("status") == "FAIL"}
    after = [g.get("category") for g in gates if g.get("status") == "FAIL"]
    if set(after) <= before:
        return audit.get("verdict")
    place = STAGE_NAMES.get(str(audit.get("stage_type")), str(audit.get("stage_type") or "this content"))
    broken = list(dict.fromkeys(_GATE_NAMES.get(c, c) for c in after))
    return f"Risky for {place}. Below the safe minimum: {', '.join(broken)}."


def unmeasured_mana_audit(audit: dict[str, Any] | None, st: Any) -> dict[str, Any]:
    """A saved scorecard from before PoB2's 0 mana for a crossbow shot was known to be unmeasured.

    It said mana keeps the skill up and gave sustain full credit. Its Resource check, sustain score and note,
    and any passing mana or combat-loop check are replaced with what feel_audit now says for the same stats
    (feel_audit.unmeasured_mana_skill), so the page never shows the old success. A fresh scorecard is unchanged.
    """
    if not audit or not isinstance(audit.get("dps"), dict):
        return audit or {}
    live = getattr(st, "live_stats", None) or {}
    offense, defense = live.get("offense") or {}, live.get("defense") or {}
    dps = audit["dps"]
    unpaid = unmeasured_mana_skill(offense, dps.get("skill"))
    if not unpaid or offense.get("minion") or offense.get("main_skill_name") in CYCLE_SKILLS:
        return audit
    scores = dict(audit.get("scores") or {})
    sustain = dict(scores.get("sustain") or {})
    if (dps.get("sustained") or {}).get("mana_cost_measured") is False and sustain.get("mana_cost_measured") is False:
        return audit
    metric = str(dps.get("metric") or "combined_dps")
    if metric != "total_dot_dps":
        level = float((live.get("character") or {}).get("level") or 90)
        rate = dps.get("raw_dps") if is_valid_dps(dps.get("raw_dps")) else dps.get("value")
        fresh = sustained_dps_estimate(offense, defense, float(rate) if is_valid_dps(rate) else 0.0, metric, level, skill=unpaid)
        dps = {**dps, "sustained_dps": None, "sustained_summary": fresh.get("summary"), "sustained_assumptions": [],
               "sustained": {"mana_cost_measured": False}}
    note = str(sustain.get("note") or "")
    spirit = re.search(r"(-?\d+) Spirit left", note)
    spirit_left = spirit.group(1) if spirit else f"{float(defense.get('spirit_unreserved') or 0):.0f}"
    back = re.search(r"Mana: (\d+) back per second", note)
    mana_back = back.group(1) if back else f"{float(defense.get('mana_regen') or 0) + float(defense.get('mana_leech_rate') or 0):.0f}"
    old_score = float(sustain.get("score") or 0)
    new_score = min(old_score, _UNMEASURED_SUSTAIN_CAP)
    scores["sustain"] = {**sustain, "score": new_score, "mana_cost_measured": False,
                         "note": f"{spirit_left} Spirit left. Mana: {mana_back} back per second; the cost of {unpaid} is not measured by PoB2, so its mana use is unknown"}
    gates = [g for g in audit.get("gates") or []
             if not (g.get("status") == "PASS" and g.get("category") in ("Mana Sustain", "Combat Loop", "Cycle Sustain"))]
    message = f"{_mana_unmeasured_text(unpaid)}, so whether mana keeps up is unknown."
    fix = f"Measure what one {unpaid} costs in game or over the rotation before calling its mana sustainable."
    if not any(g.get("message") == message for g in gates):
        gates.append({"status": "WARN", "category": "Mana Sustain", "message": message, "fix": fix})
    remediation = list(audit.get("remediation") or [])
    if fix not in remediation:
        remediation.append(fix)
    out = {**audit, "dps": dps, "scores": scores, "gates": gates, "remediation": remediation}
    if new_score < old_score:
        out.update(_rescored(audit, scores, gates))
    return out


def _capped_bossing(audit: dict[str, Any], st: Any, value: float) -> dict[str, Any]:
    """A saved scorecard graded on more damage than PoB2 measured, graded again on what PoB2 measured (`value`,
    0 when nothing was measured): its bossing score, its DPS check, then the overall score and grade."""
    from poe2_mcp.feel_audit import STAGE_NAMES, STAGE_TARGETS, _clamp, _log_curve

    dps = {**audit["dps"], "graded_value": round(value, 1), "graded_on": "measured" if value > 0 else "unmeasured"}
    kind = audit.get("stage_type")
    if kind not in STAGE_TARGETS:
        try:
            kind = resolve_stage_type(getattr(st, "stage_type", None) or "endgame",
                                      ((getattr(st, "live_stats", None) or {}).get("character") or {}).get("level"))
        except ValueError:
            kind = None
    scores = dict(audit.get("scores") or {})
    boss = dict(scores.get("bossing") or {})
    old = _number_or(boss.get("score"), None)
    if kind not in STAGE_TARGETS or old is None:
        return {**audit, "dps": dps}
    tgt = STAGE_TARGETS[kind]
    ramp = re.search(r"reached after ([\d.]+)\s*s", str(boss.get("note") or ""))
    penalty = max(0.0, (float(ramp.group(1)) - 1.5) * 0.8) if ramp else 0.0
    boss["score"] = min(old, _clamp(_log_curve(value, tgt["dps_floor"], tgt["dps_good"], tgt["dps_great"]) - penalty))
    scores["bossing"] = boss
    place = STAGE_NAMES.get(kind, kind)
    shown = f"{value:,.0f} DPS measured by PoB2" if value > 0 else "No measured damage"
    if value < tgt["dps_floor"]:
        gate = {"status": "FAIL", "category": "DPS", "message": f"{shown} is low for {place}, where {tgt['dps_floor']:,.0f} is a safe minimum."}
    elif value < tgt["dps_good"]:
        gate = {"status": "WARN", "category": "DPS", "message": f"{shown} is enough for {place}, but fights are slow below {tgt['dps_good']:,.0f}."}
    else:
        gate = {"status": "PASS", "category": "DPS", "message": f"{shown} is comfortable for {place} ({tgt['dps_good']:,.0f} or more)."}
    old_gates = list(audit.get("gates") or [])
    at = next((i for i, g in enumerate(old_gates) if g.get("category") == "DPS"), 0)
    gates = [g for g in old_gates if g.get("category") != "DPS"]
    gates.insert(min(at, len(gates)), gate)
    remediation = [r for r in audit.get("remediation") or []
                   if r not in {g.get("fix") or g.get("message") for g in old_gates if g.get("category") == "DPS"}]
    if gate["status"] != "PASS":
        remediation.append(gate["message"])
    out = {**audit, "dps": dps, "scores": scores, "gates": gates, "remediation": remediation}
    out.update(_rescored(audit, scores, gates))
    out["verdict"] = _verdict_after(audit, gates)
    return out


def confident_audit(audit: dict[str, Any] | None, st: Any) -> dict[str, Any]:
    """The scorecard with its damage labeled by how it was obtained, and never graded on more than was measured.

    A rotation figure that is not measured or recorded (profile_confidence) is shown as what it is, and the note
    names the measured figure the grade uses, so a capped grade is never read as proof of the larger number. A
    saved scorecard that graded such a figure above PoB2's measurement is graded again on the measurement
    (_capped_bossing), and one that took an unmeasured 0 mana cost as free is corrected first
    (unmeasured_mana_audit). The result is the same however often it is applied, and the input is not edited.
    """
    if not audit or not isinstance(audit.get("dps"), dict):
        return audit or {}
    audit = unmeasured_mana_audit(audit, st)
    dps = audit["dps"]
    live = getattr(st, "live_stats", None)
    rotation = (getattr(st, "damage_profiles", None) or {}).get("rotation") or {}
    rotation = rotation if isinstance(rotation, dict) else {}
    confidence = profile_confidence(rotation, live)
    # The card may have been measured against a different boss than the saved stage.
    raw = _number_or(dps.get("raw_dps"), None)
    raw = raw if is_valid_dps(raw) else main_dps(live)
    if dps.get("input_basis") != "rotation":
        # Earlier exports could grade an authored ordinary figure even when no rotation was supplied.
        ordinary = (getattr(st, "damage_profiles", None) or {}).get("ordinary") or {}
        if str(dps.get("label", "")).lower().endswith("ordinary dps") and profile_confidence(ordinary, live) != "recorded":
            measured = raw or 0.0
            if _number_or(dps.get("graded_value", dps.get("value")), 0.0) > measured * 1.01:
                capped = _capped_bossing(audit, st, measured)
                note = f"Graded on {measured:,.0f} DPS measured by PoB2." if measured else "No measured damage to grade."
                scores = capped.get("scores") or {}
                if scores.get("bossing"):
                    capped["scores"] = {**scores, "bossing": {**scores["bossing"], "note": note}}
                capped["dps"] = {**capped["dps"], "value": measured, "sustained_dps": None,
                                 "sustained_summary": "The original ordinary damage figure could not be verified."}
                return capped
        return audit
    graded = _number_or(dps.get("graded_value", dps.get("value")), None)
    graded = graded if is_valid_dps(graded) else 0.0
    if confidence in ("measured", "recorded"):
        # A measured rotation is PoB2's main-skill number; Full DPS (other skills added up) is never graded.
        if confidence == "measured" and graded > (raw or 0.0) * 1.001:
            audit = _capped_bossing(audit, st, raw or 0.0)
        return audit if audit["dps"].get("confidence") == confidence else {**audit, "dps": {**audit["dps"], "confidence": confidence}}
    estimate = float(rotation["dps"]) if is_valid_dps(rotation.get("dps")) else _number_or(dps.get("value"), None)
    if not is_valid_dps(estimate):
        return audit
    if graded > (raw or 0.0) * 1.001:
        audit = _capped_bossing(audit, st, raw or 0.0)
        graded = raw or 0.0
    dps = audit["dps"]
    scores = dict(audit.get("scores") or {})
    old_note = str((scores.get("bossing") or {}).get("note") or "")
    against = _AGAINST.get(str(dps.get("enemy")), "")
    what = _ROTATION_WHAT[confidence]
    if not raw:
        note = (f"No tool measured this build's damage{against}, so it is graded as none. The {estimate:,.0f} DPS rotation "
                f"figure is {what}, so it gives no credit.")
        basis = "none"
    elif graded >= estimate * 0.999:
        kind = "estimate" if confidence == "estimate" else "figure"
        tail = {"estimate": "It is not measured", "unverified": "It is not verified against PoB2",
                "unknown": "Its method does not say how it was obtained"}[confidence]
        note = f"Graded on the {estimate:,.0f} DPS rotation {kind}{against}, which is below PoB2's measurement. {tail}; PoB2 measured {raw:,.0f}."
        basis = confidence
    elif graded >= raw * 0.999:
        note = f"Graded on {graded:,.0f} DPS measured by PoB2{against}. The {estimate:,.0f} DPS rotation figure is {what}, so it does not raise the grade."
        basis = "measured"
    else:
        measured = f"PoB2's measured {raw:,.0f}"
        if dps.get("graded_on") == "sustained":
            limit = re.search(r"limited by (mana|life)", str(dps.get("sustained_summary") or ""))
            why = f"{measured}, limited by {limit.group(1) if limit else 'resources'} over a long fight"
        else:
            why = f"below {measured}; the scorecard does not record why"
        note = f"Graded on about {graded:,.0f} DPS{against}: {why}. The {estimate:,.0f} DPS rotation figure is {what}."
        basis = "measured"
    if ramp := re.search(r"reached after ([\d.]+)\s*s", old_note):
        note += f" Full damage is reached after {ramp.group(1)}s."
    if "bossing" in scores:
        scores["bossing"] = {**scores["bossing"], "note": note}
    labeled = {
        **dps, "label": _ROTATION_LABELS[confidence], "confidence": confidence, "estimate_dps": estimate,
        "measured_dps": raw, "graded_basis": basis,
        "note": (f"The rotation figure is {what}. "
                 + {"measured": "The grade uses the measured figure.", "none": "Nothing was measured, so the grade gives no damage credit."}
                 .get(basis, "The grade uses it, because it is below the measured figure.")),
    }
    return {**audit, "dps": labeled, "scores": scores}


def graded_rotation(rotation: dict[str, Any], live_stats: dict[str, Any] | None) -> tuple[float, str]:
    """The rotation rate and label the scorecard may grade.

    Only a recorded rotation, or a measured one (one of PoB2's own numbers for the main skill), is graded as it is.
    Anything else (an estimate, a figure credited to a tool that the stats do not hold, or one of unstated basis) is
    never graded above the main skill's damage PoB2 measured (feel_audit.select_dps_metric, so hit or damage over time
    when there is no Combined DPS, never Full DPS), and is graded as 0 when PoB2 measured nothing, so a theoretical
    figure cannot buy a better grade. A measured Full DPS is held to the main skill's number too."""
    rate, label = float(rotation["dps"]), "DPS over the whole rotation"
    confidence = profile_confidence(rotation, live_stats)
    if confidence == "recorded":
        return rate, label
    measured = main_dps(live_stats) or 0.0
    if confidence != "measured":
        return min(rate, measured), _ROTATION_LABELS[confidence][0].lower() + _ROTATION_LABELS[confidence][1:]
    return (min(rate, measured) if rate > measured * 1.01 else rate), label


def _audit_stage(spec: Any, audit: dict[str, Any]) -> Any:
    """The stage a guide-wide scorecard was copied from.

    The same audit first; then the stage whose own audit graded the same numbers at the same stage type; then the
    stage whose rotation figure the audit graded; then the last stage of that stage type; else the last stage."""
    stages = list(getattr(spec, "stages", None) or [])
    if not stages or not isinstance(audit, dict):
        return stages[-1] if stages else None
    for st in reversed(stages):
        if st.feel_audit and (st.feel_audit is audit or st.feel_audit == audit):
            return st
    dps, kind = audit.get("dps") or {}, audit.get("stage_type")

    def same(st: Any) -> bool:
        theirs = (st.feel_audit or {}).get("dps") or {}
        return bool(theirs) and (st.feel_audit or {}).get("stage_type") == kind and all(
            theirs.get(k) == dps.get(k) for k in ("value", "raw_dps", "skill"))

    def graded_rotation_of(st: Any) -> bool:
        rot = (st.damage_profiles or {}).get("rotation") or {}
        value = dps.get("estimate_dps", dps.get("value"))
        return is_valid_dps(rot.get("dps")) and is_valid_dps(value) and abs(float(rot["dps"]) - float(value)) <= float(value) * 0.001

    for test in (same, graded_rotation_of, lambda st: bool(kind) and st.stage_type == kind):
        if found := next((st for st in reversed(stages) if test(st)), None):
            return found
    return stages[-1]


def guide_scorecard(spec: Any) -> dict[str, Any]:
    """The guide-wide scorecard every output shows: the saved one (else the last stage's), corrected for the stage
    it came from (confident_audit). Pages, Markdown, the guide list and imports all read it from here."""
    stages = list(getattr(spec, "stages", None) or [])
    sc = getattr(spec, "scorecard", None) or (stages[-1].feel_audit if stages else {})
    return confident_audit(sc, _audit_stage(spec, sc)) if sc else (sc or {})


def damage_confidence_note(spec: Any) -> str:
    """One plain sentence per stage whose damage figure is not measured and larger than what PoB2 measured."""
    parts = []
    for st in getattr(spec, "stages", None) or []:
        measured = measured_dps(st)
        for key in DAMAGE_PROFILE_KEYS:
            p = (st.damage_profiles or {}).get(key) or {}
            p = p if isinstance(p, dict) else {}
            confidence = profile_confidence(p, st.live_stats)
            if confidence in ("measured", "recorded") or not is_valid_dps(p.get("dps")):
                continue
            if measured and p["dps"] <= measured * 1.05:
                continue
            base = f"PoB2 measured {measured:,.0f} DPS" if measured else "No tool measured its damage"
            what = {"estimate": "an estimate; PoB2 does not measure it and nobody has recorded it in game",
                    "unverified": "credited to a tool, but no PoB2 number saved with this stage matches it"}.get(
                        confidence, "not explained: its method does not say how it was measured")
            graded = ((confident_audit(st.feel_audit, st) or {}).get("dps") or {}).get("graded_basis") if key == "rotation" else None
            parts.append(f"{st.label}: {base}. The {p['dps']:,.0f} DPS {key} figure is {what}."
                         + {"measured": " Its scorecard grades the measured figure.", "none": " Its scorecard gives it no damage credit.",
                            "estimate": " Its scorecard grade uses this estimate.", "unverified": " Its scorecard grade uses this figure.",
                            "unknown": " Its scorecard grade uses this figure."}.get(graded, ""))
    if parts:
        parts.append("Any larger damage number in the text is also unmeasured.")
    return " ".join(parts)


_THEME_CSS = """:root {
  --background: #08090d;
  --foreground: #ece6d8;
  --muted: #10131c;
  --muted-foreground: #969082;
  --card: #12151f;
  --popover: #171b27;
  --secondary: #191d2b;
  --border: #2c2820;
  --border-gold: rgba(212, 168, 79, 0.38);
  --ring: #d4a84f;
  --primary: #d4a84f;
  --primary-bright: #f2cf7e;
  --primary-foreground: #0c0d11;
  --accent: #56c2f0;
  --accent-surface: rgba(86, 194, 240, 0.14);
  --success: #34c769;
  --warning: #e6a23c;
  --warning-surface: rgba(230, 162, 60, 0.14);
  --destructive: #e05252;
  --destructive-surface: rgba(224, 82, 82, 0.14);
  --info: #56c2f0;
  --code-background: #090b10;
  --chart-1: #d4a84f;
  --chart-2: #56c2f0;
  --chart-3: #34c769;
  --chart-4: #b57bff;
  --radius: 10px;
  --font-display: Georgia, "Palatino Linotype", "Book Antiqua", serif;
  --font-sans: "Segoe UI", system-ui, -apple-system, sans-serif;
  --font-mono: "Cascadia Code", Consolas, monospace;
}"""

_SHELL_EMBED_CSS = """
:where(:root) {
  --background: #08090d;
  --foreground: #ece6d8;
  --muted: #10131c;
  --muted-foreground: #969082;
  --card: #12151f;
  --popover: #171b27;
  --secondary: #191d2b;
  --border: #2c2820;
  --border-gold: rgba(212, 168, 79, 0.38);
  --ring: #d4a84f;
  --primary: #d4a84f;
  --primary-bright: #f2cf7e;
  --primary-foreground: #0c0d11;
  --accent: #56c2f0;
  --accent-surface: rgba(86, 194, 240, 0.14);
  --success: #34c769;
  --warning: #e6a23c;
  --warning-surface: rgba(230, 162, 60, 0.14);
  --destructive: #e05252;
  --destructive-surface: rgba(224, 82, 82, 0.14);
  --info: #56c2f0;
  --code-background: #090b10;
  --radius: 10px;
  --font-display: Georgia, "Palatino Linotype", "Book Antiqua", serif;
  --font-sans: "Segoe UI", system-ui, -apple-system, sans-serif;
  --font-mono: "Cascadia Code", Consolas, monospace;
}
html, body {
  margin: 0;
  padding: 0;
  background: var(--background);
  font-family: var(--font-sans);
  color: var(--foreground);
  font-size: 14px;
  line-height: 1.5;
}
.outer {
  width: 100%;
  box-sizing: border-box;
  padding: 10px;
}
"""

_SHELL_FULL_CSS = """
html, body {
  margin: 0;
  padding: 0;
  background: radial-gradient(ellipse at 50% 0%, #151824 0%, #08090d 62%);
  color: var(--foreground);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.55;
}
.outer {
  max-width: 1180px;
  margin: 0 auto;
  padding: 24px 18px 56px 18px;
  box-sizing: border-box;
}
"""

_EXTRA_CSS = """
.card {
  background: linear-gradient(180deg, rgba(22, 26, 38, 0.96) 0%, rgba(14, 16, 24, 0.98) 100%);
  border: 1px solid var(--border);
  box-shadow: inset 0 1px 0 rgba(242, 207, 126, 0.08), 0 10px 30px rgba(0, 0, 0, 0.42);
  border-radius: var(--radius);
  padding: 18px 20px;
  margin-bottom: 16px;
}
.hero-card {
  border-color: var(--border-gold);
  background: radial-gradient(circle at 88% 15%, rgba(212, 168, 79, 0.12), transparent 46%),
              linear-gradient(180deg, #171a26 0%, #0e1018 100%);
}
.hero {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
}
.hero > div:first-child {
  flex: 1 1 500px;
  min-width: 260px;
}
.title {
  font-family: var(--font-display);
  font-size: 25px;
  font-weight: 700;
  letter-spacing: 0.02em;
  margin: 0 0 5px 0;
  color: var(--primary-bright, #f2cf7e);
  text-shadow: 0 2px 10px rgba(0, 0, 0, 0.65);
}
.subtitle {
  margin: 0 0 10px 0;
  color: #b7b0a0;
  font-size: 13px;
  max-width: 740px;
}
.hero-mechanic {
  margin: 0 0 12px 0;
  padding: 9px 12px;
  border-radius: 7px;
  border: 1px solid rgba(212, 168, 79, 0.28);
  border-left: 3px solid var(--primary);
  background: rgba(10, 12, 18, 0.72);
  color: #e4ddce;
  font-size: 12.5px;
  line-height: 1.48;
  max-width: 760px;
}
.hero-mechanic-lbl {
  display: inline-block;
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.08em;
  text-transform: uppercase;
  color: var(--primary-bright, #f2cf7e);
  margin-right: 7px;
}
.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge {
  background: rgba(25, 29, 43, 0.9);
  border: 1px solid #353129;
  color: #dfd8c8;
  border-radius: 6px;
  padding: 2px 9px;
  font-size: 11px;
  font-weight: 600;
}
.badge.accent {
  border-color: rgba(212, 168, 79, 0.65);
  background: rgba(212, 168, 79, 0.12);
  color: var(--primary-bright, #f2cf7e);
}
.grade-box {
  background: radial-gradient(circle at 50% 25%, rgba(212, 168, 79, 0.18), rgba(14, 16, 24, 0.96));
  border: 1.5px solid var(--primary);
  border-radius: 10px;
  padding: 10px 16px;
  text-align: center;
  min-width: 88px;
  box-shadow: 0 0 22px rgba(212, 168, 79, 0.16);
}
.grade-letter {
  font-family: var(--font-display);
  font-size: 28px;
  font-weight: 800;
  color: var(--primary-bright, #f2cf7e);
  line-height: 1.05;
}
.grade-sub {
  font-size: 11px;
  color: var(--muted-foreground);
  margin-top: 2px;
}
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid rgba(212, 168, 79, 0.16);
  align-items: center;
}
.btn {
  background: linear-gradient(180deg, #212536 0%, #151824 100%);
  color: #ece6d8;
  border: 1px solid #3a352b;
  border-radius: 7px;
  padding: 6px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s, transform 0.08s;
}
.btn.sm { padding: 4px 9px; font-size: 11px; border-radius: 6px; }
.btn.primary {
  background: linear-gradient(180deg, #e2ba64 0%, #b88732 100%);
  color: #100e09;
  border-color: #f2cf7e;
  font-weight: 700;
}
.btn.active {
  background: linear-gradient(180deg, rgba(212, 168, 79, 0.28), rgba(164, 120, 40, 0.18));
  border-color: var(--primary);
  color: var(--primary-bright, #f2cf7e);
}
.btn.planner-on {
  background: linear-gradient(180deg, rgba(86, 194, 240, 0.25), rgba(30, 90, 130, 0.2));
  border-color: var(--accent);
  color: #b5e8ff;
}
.btn:hover { border-color: var(--primary); }
.toast { font-size: 12px; color: var(--success); font-weight: 600; }
.ask-menu {
  position: fixed;
  z-index: 10000;
  width: 300px;
  max-width: calc(100vw - 16px);
  background: linear-gradient(180deg, #1b1f2d 0%, #11131c 100%);
  border: 1px solid #c99d49;
  border-radius: 8px;
  box-shadow: 0 16px 38px rgba(0, 0, 0, 0.8);
  padding: 6px;
  font-size: 12.5px;
}
.ask-menu[hidden] { display: none; }
.ask-menu-head { padding: 6px 8px 8px; color: #ece6d8; border-bottom: 1px solid #3a352b; margin-bottom: 4px; }
.ask-menu button {
  display: block;
  width: 100%;
  text-align: left;
  background: none;
  border: 0;
  border-radius: 6px;
  color: #ece6d8;
  padding: 8px;
  min-height: 36px;
  font: inherit;
  cursor: pointer;
}
.ask-menu button:hover, .ask-menu button:focus-visible { background: rgba(201, 157, 73, 0.16); outline: none; }
.ask-menu-foot { padding: 6px 8px 4px; font-size: 11px; color: var(--muted-foreground); }
.poe-tip-ask { margin-top: 8px; padding-top: 6px; border-top: 1px solid rgba(201, 157, 73, 0.25); font-size: 10.5px; color: #a89f8c; }
#btnAskMode[aria-pressed="true"] { border-color: #c99d49; color: #f3d28a; }
body.ask-mode .gem-socket, body.ask-mode [data-item-tip], body.ask-mode #treeCanvas { cursor: help; }
.share-drawer {
  margin-top: 10px;
  background: var(--code-background);
  border: 1px solid var(--border-gold);
  border-radius: 8px;
  padding: 10px;
  display: none;
}
.share-drawer.open { display: block; }
.share-textarea {
  width: 100%;
  box-sizing: border-box;
  min-height: 68px;
  background: transparent;
  border: none;
  color: var(--foreground);
  font-family: var(--font-mono);
  font-size: 11px;
  resize: vertical;
}
.section-title {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 700;
  margin: 0 0 12px 0;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--primary-bright, #f2cf7e);
  display: flex;
  align-items: center;
  gap: 8px;
}
.section-title::after {
  content: "";
  flex: 1;
  height: 1px;
  background: linear-gradient(90deg, rgba(212, 168, 79, 0.45), transparent);
}
.score-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 16px;
  align-items: center;
}
.radar-wrap { flex: 0 0 290px; display: flex; justify-content: center; }
.bars-wrap { flex: 1 1 300px; display: flex; flex-direction: column; gap: 8px; }
.bar-row { display: flex; flex-direction: column; gap: 3px; }
.bar-head { display: flex; justify-content: space-between; font-size: 12px; font-weight: 600; }
.bar-note { font-size: 11px; color: var(--muted-foreground); }
.bar-track { height: 7px; background: var(--secondary); border-radius: 999px; overflow: hidden; }
.bar-fill { height: 100%; background: linear-gradient(90deg, #b88732, #f2cf7e); border-radius: 999px; }
.gates { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.notice {
  border: 1px solid rgba(230, 162, 60, 0.65);
  border-radius: 8px;
  padding: 9px 12px;
  margin-bottom: 14px;
  font-size: 12.5px;
  line-height: 1.5;
}
.notice.is-error { border-color: rgba(224, 82, 82, 0.7); }
.notice summary { cursor: pointer; font-weight: 600; }
.notice ul { margin: 8px 0 0 0; padding-left: 18px; }
.notice li { margin-bottom: 4px; overflow-wrap: anywhere; }
.notice.glossary { border-color: var(--border-gold); }
.glossary dl { margin: 8px 0 0 0; }
.glossary dt { font-weight: 600; margin-top: 6px; }
.glossary dd { margin: 0; color: var(--muted-foreground); }
.author-notes { margin-top: 14px; font-size: 11.5px; color: var(--muted-foreground); }
.author-notes summary { cursor: pointer; }
.author-notes li { overflow-wrap: anywhere; }
.dmg-row { padding: 8px 0; border-top: 1px solid #292620; font-size: 12.5px; line-height: 1.5; }
.dmg-row:first-of-type { border-top: 0; }
.dmg-meta { color: var(--muted-foreground); }
.gate {
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--secondary);
}
.gate.PASS { border-color: rgba(52, 199, 105, 0.55); color: var(--success); }
.gate.WARN { border-color: rgba(230, 162, 60, 0.65); color: var(--warning); }
.gate.FAIL { border-color: rgba(224, 82, 82, 0.7); color: var(--destructive); }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.tab {
  background: var(--secondary);
  color: var(--muted-foreground);
  border: 1px solid #312d24;
  border-radius: 7px;
  padding: 7px 14px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.tab.active {
  background: linear-gradient(180deg, #e2ba64 0%, #b88732 100%);
  color: #100e09;
  border-color: #f2cf7e;
  font-weight: 700;
}
.sec-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; }
.sec-pill {
  background: rgba(16, 19, 28, 0.9);
  color: #a69f90;
  border: 1px solid #2b2923;
  border-radius: 999px;
  padding: 4px 12px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
}
.sec-pill.active {
  background: rgba(212, 168, 79, 0.16);
  border-color: var(--primary);
  color: var(--primary-bright, #f2cf7e);
}
.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(128px, 1fr));
  gap: 8px;
  margin-bottom: 16px;
}
.stat-box {
  background: linear-gradient(180deg, #171a26 0%, #10131c 100%);
  border: 1px solid #2d2a22;
  border-radius: 8px;
  padding: 9px 11px;
}
.stat-k { font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted-foreground); }
.stat-v { font-size: 14.5px; font-weight: 700; color: var(--foreground); margin-top: 2px; }
.subpanel {
  background: rgba(11, 13, 20, 0.78);
  border: 1px solid #292620;
  border-radius: 9px;
  padding: 14px 15px;
  margin-bottom: 14px;
}
.subpanel h4 {
  font-family: var(--font-display);
  margin: 0 0 10px 0;
  font-size: 13.5px;
  color: var(--primary-bright, #f2cf7e);
  text-transform: uppercase;
  letter-spacing: 0.06em;
}
.two-col {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: 14px;
}
/* In-Game PoE2 Interactive Passive Skill Tree */
.tree-panel {
  border-color: var(--border-gold);
  padding: 14px;
  background: linear-gradient(180deg, #0d1018 0%, #07080d 100%);
}
.tree-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
}
.tree-group { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.tree-search {
  background: #090b10;
  color: var(--foreground);
  border: 1px solid #3a3428;
  border-radius: 6px;
  padding: 4px 10px;
  font-size: 12px;
  width: 175px;
}
.tree-search:focus { outline: none; border-color: var(--primary); }
.tree-slider-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  background: rgba(18, 21, 31, 0.9);
  border: 1px solid #2c2820;
  border-radius: 7px;
  padding: 6px 10px;
  margin-bottom: 8px;
}
.tree-slider { flex: 1 1 160px; accent-color: var(--primary); cursor: pointer; }
.tree-step-lbl { font-size: 12px; font-weight: 600; color: var(--primary-bright, #f2cf7e); min-width: 175px; }
.tree-canvas-wrap {
  position: relative;
  border: 1.5px solid rgba(212, 168, 79, 0.45);
  border-radius: 8px;
  overflow: hidden;
  background: radial-gradient(circle at 50% 48%, #152232 0%, #0d1622 55%, #070c14 100%);
  box-shadow: inset 0 0 70px rgba(0, 0, 0, 0.72);
}
.tree-canvas-wrap.is-fullscreen {
  position: fixed;
  inset: 0;
  z-index: 9999;
  border-radius: 0;
  display: flex;
  flex-direction: column;
}
.tree-canvas-wrap.is-fullscreen .tree-canvas {
  flex: 1 1 auto;
  height: 100%;
}
.tree-canvas { width: 100%; height: 580px; display: block; cursor: grab; touch-action: none; }
.tree-btn-ws1.active { border-color: #ef4444 !important; color: #fca5a5 !important; background: rgba(239, 68, 68, 0.16) !important; }
.tree-btn-ws2.active { border-color: #22c55e !important; color: #86efac !important; background: rgba(34, 197, 94, 0.16) !important; }
.tree-ws-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-right: 5px; vertical-align: middle; }
.tree-canvas.dragging { cursor: grabbing; }
.tree-canvas.clickable { cursor: pointer; }
.tree-hud {
  position: absolute;
  top: 10px;
  left: 10px;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  pointer-events: none;
  z-index: 12;
}
.tree-hud-pill {
  background: rgba(8, 10, 15, 0.86);
  border: 1px solid rgba(212, 168, 79, 0.42);
  color: #efe5cf;
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 11px;
  font-weight: 600;
  backdrop-filter: blur(4px);
}
.tree-hud-pill strong { color: var(--primary-bright, #f2cf7e); }
.tree-hud-right {
  position: absolute;
  top: 10px;
  right: 10px;
  display: flex;
  gap: 5px;
  z-index: 14;
}
.tree-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  font-size: 11px;
  color: #a69f90;
  padding: 7px 12px;
  background: rgba(7, 9, 14, 0.92);
  border-top: 1px solid rgba(212, 168, 79, 0.22);
}
.leg-dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 999px;
  margin-right: 4px;
  vertical-align: middle;
}
/* Authentic PoE2 Obsidian + Gold-Filigree Hover Tooltip */
.tree-tooltip {
  position: absolute;
  pointer-events: none;
  background: linear-gradient(180deg, rgba(14, 16, 23, 0.98) 0%, rgba(8, 9, 14, 0.98) 100%);
  border: 1.5px solid #c99d49;
  border-radius: 6px;
  padding: 0;
  font-size: 11.5px;
  color: #c8d6f0;
  min-width: 210px;
  max-width: 310px;
  z-index: 30;
  display: none;
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.82), 0 0 0 1px rgba(0, 0, 0, 0.9);
  overflow: hidden;
}
.tt-head {
  background: linear-gradient(180deg, rgba(84, 62, 24, 0.72) 0%, rgba(36, 27, 12, 0.88) 100%);
  border-bottom: 1px solid rgba(212, 168, 79, 0.55);
  padding: 6px 10px;
  font-family: var(--font-display);
  font-size: 13px;
  font-weight: 700;
  color: #f7de9c;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.tt-kind { font-family: var(--font-sans); font-size: 10px; font-weight: 700; text-transform: uppercase; color: #d4b982; opacity: 0.9; }
.tt-body { padding: 7px 10px; display: flex; flex-direction: column; gap: 3px; }
.tt-stat { color: #9ec0ff; line-height: 1.35; }
.tt-anoint {
  margin-top: 4px;
  padding-top: 4px;
  border-top: 1px solid rgba(212, 168, 79, 0.22);
  font-size: 10.5px;
  color: #e2c583;
}
.tt-req {
  margin-top: 3px;
  font-size: 10.5px;
  color: #f08a65;
}
.tt-hint {
  margin-top: 4px;
  padding-top: 4px;
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  font-size: 10px;
  color: #9e9788;
}
.tree-inspector {
  margin-top: 8px;
  background: #0a0c12;
  border: 1px solid #2e2a21;
  border-radius: 7px;
  padding: 9px 12px;
  font-size: 12px;
}
.notable-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 8px;
}
.notable-pill {
  background: #171b27;
  border: 1px solid #353027;
  color: #e6dfc8;
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}
.notable-pill.is-new { border-color: rgba(86, 194, 240, 0.65); color: #8ad8fa; }
.notable-pill.is-asc { border-color: rgba(212, 168, 79, 0.72); color: #f2cf7e; }
.notable-pill.selected { background: var(--primary); color: #100e09; border-color: var(--primary-bright); }
/* In-Game PoE2 Gem Socket Links with Real Art */
.spirit-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  background: rgba(18, 21, 31, 0.92);
  border: 1px solid #2e2a21;
  border-radius: 7px;
  padding: 8px 11px;
  margin-bottom: 12px;
}
.skill-row {
  background: linear-gradient(180deg, #151926 0%, #0e111a 100%);
  border: 1px solid #2e2b24;
  border-left: 4px solid var(--primary);
  border-radius: 9px;
  padding: 11px 13px;
  margin-bottom: 10px;
}
.skill-row.role-Clear { border-left-color: #38bdf8; }
.skill-row.role-Boss { border-left-color: #f97316; }
.skill-row.role-Utility { border-left-color: #b57bff; }
.skill-row.ws-1 {
  background: linear-gradient(135deg, rgba(168, 36, 36, 0.24) 0%, rgba(23, 14, 19, 0.96) 58%, rgba(14, 12, 18, 0.98) 100%);
  border-color: rgba(239, 68, 68, 0.42);
  border-left: 4px solid #ef4444;
  box-shadow: inset 0 1px 0 rgba(239, 68, 68, 0.16);
}
.skill-row.ws-2 {
  background: linear-gradient(135deg, rgba(24, 134, 68, 0.24) 0%, rgba(13, 23, 18, 0.96) 58%, rgba(11, 16, 15, 0.98) 100%);
  border-color: rgba(34, 197, 94, 0.42);
  border-left: 4px solid #22c55e;
  box-shadow: inset 0 1px 0 rgba(34, 197, 94, 0.16);
}
.ws-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  padding: 2px 7px;
  border-radius: 4px;
  margin-left: 5px;
}
.ws-pill.ws-1 {
  background: rgba(239, 68, 68, 0.2);
  border: 1px solid rgba(239, 68, 68, 0.65);
  color: #fca5a5;
}
.ws-pill.ws-2 {
  background: rgba(34, 197, 94, 0.2);
  border: 1px solid rgba(34, 197, 94, 0.65);
  color: #86efac;
}
.ws-pill.ws-both {
  background: rgba(212, 168, 79, 0.14);
  border: 1px solid rgba(212, 168, 79, 0.42);
  color: #e6d19a;
}
/* How to Play: Mapping & Bossing Rotations */
.htp-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 12px;
}
.htp-col {
  background: linear-gradient(180deg, #141825 0%, #0d1018 100%);
  border: 1px solid #2e2a22;
  border-radius: 9px;
  padding: 12px 13px;
}
.htp-col.htp-map { border-top: 2.5px solid #ef4444; }
.htp-col.htp-boss { border-top: 2.5px solid #22c55e; }
.htp-col-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.htp-col-title {
  font-family: var(--font-display);
  font-size: 13px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--primary-bright, #f2cf7e);
}
.htp-steps { display: flex; flex-direction: column; gap: 7px; }
.htp-step {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  background: rgba(9, 11, 18, 0.72);
  border: 1px solid #26231d;
  border-radius: 7px;
  padding: 7px 9px;
}
.htp-num {
  width: 20px;
  height: 20px;
  flex: 0 0 20px;
  border-radius: 999px;
  background: rgba(212, 168, 79, 0.18);
  border: 1px solid rgba(212, 168, 79, 0.65);
  color: var(--primary-bright, #f2cf7e);
  font-size: 11px;
  font-weight: 800;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  margin-top: 2px;
}
.htp-step-body { flex: 1 1 auto; min-width: 0; }
.htp-step-top { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; margin-bottom: 3px; }
.htp-step-txt { font-size: 12px; color: #d6d0c2; line-height: 1.4; }
.htp-tips {
  margin-top: 10px;
  padding: 8px 11px;
  border-radius: 7px;
  background: rgba(212, 168, 79, 0.08);
  border: 1px solid rgba(212, 168, 79, 0.25);
  font-size: 11.5px;
  color: #ded6c4;
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
}
.skill-row-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 9px;
}
.role-tag {
  font-size: 10px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  padding: 2px 7px;
  border-radius: 4px;
  background: rgba(212, 168, 79, 0.14);
  border: 1px solid rgba(212, 168, 79, 0.45);
  color: var(--primary-bright, #f2cf7e);
}
.skill-chain {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 3px;
}
.gem-socket {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  background: linear-gradient(180deg, #1b2030 0%, #11141f 100%);
  border: 1px solid #36332c;
  border-radius: 8px;
  padding: 4px 10px 4px 5px;
  font-size: 12px;
  color: #efe9dc;
  cursor: pointer;
  transition: border-color 0.14s, box-shadow 0.14s, transform 0.08s;
}
.gem-socket:hover {
  border-color: var(--primary);
  box-shadow: 0 0 12px rgba(212, 168, 79, 0.22);
}
.gem-socket.active-gem {
  font-weight: 700;
  border-width: 1.5px;
  padding: 5px 12px 5px 6px;
  background: linear-gradient(180deg, #22273a 0%, #141826 100%);
}
.gem-socket.selected {
  box-shadow: 0 0 0 1.5px var(--primary-bright), 0 0 14px rgba(212, 168, 79, 0.35);
}
.gem-socket.c-str { border-color: rgba(224, 82, 82, 0.7); }
.gem-socket.c-dex { border-color: rgba(52, 199, 105, 0.7); }
.gem-socket.c-int { border-color: rgba(86, 194, 240, 0.72); }
.gem-socket.c-spirit { border-color: rgba(212, 168, 79, 0.85); }
.gem-socket.c-hyb { border-color: rgba(78, 214, 192, 0.7); }
.gem-art-wrap {
  position: relative;
  width: 30px;
  height: 30px;
  flex: 0 0 30px;
  border-radius: 6px;
  background: radial-gradient(circle, #222638 0%, #0b0d14 100%);
  border: 1.5px solid #4c4637;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  box-shadow: inset 0 0 8px rgba(0, 0, 0, 0.7);
}
.gem-socket.active-gem .gem-art-wrap {
  width: 38px;
  height: 38px;
  flex: 0 0 38px;
  border-radius: 7px;
}
.gem-socket.sm-pick .gem-art-wrap {
  width: 22px;
  height: 22px;
  flex: 0 0 22px;
  border-radius: 5px;
}
.gem-art-wrap.c-str { border-color: #d94c4c; box-shadow: inset 0 0 8px rgba(217, 76, 76, 0.35); }
.gem-art-wrap.c-dex { border-color: #34c769; box-shadow: inset 0 0 8px rgba(52, 199, 105, 0.35); }
.gem-art-wrap.c-int { border-color: #4eb8f0; box-shadow: inset 0 0 8px rgba(78, 184, 240, 0.35); }
.gem-art-wrap.c-spirit { border-color: #e6b84c; box-shadow: inset 0 0 10px rgba(230, 184, 76, 0.45); }
.gem-art-wrap.c-hyb { border-color: #4cd4be; box-shadow: inset 0 0 8px rgba(76, 212, 190, 0.35); }
.gem-art-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.gem-tier-tag {
  font-size: 9.5px;
  font-weight: 700;
  color: #b7ad9a;
  background: rgba(8, 10, 16, 0.75);
  border: 1px solid #353027;
  border-radius: 4px;
  padding: 0 4px;
  margin-left: 2px;
}
.gem-tier-tag.lineage {
  color: #d3a6ff;
  border-color: rgba(181, 123, 255, 0.6);
  background: rgba(108, 48, 180, 0.25);
}
.sock-dot {
  width: 10px;
  height: 10px;
  border-radius: 999px;
  flex: 0 0 10px;
}
.sock-dot.c-str { background: #ef4444; }
.sock-dot.c-dex { background: #22c55e; }
.sock-dot.c-int { background: #38bdf8; }
.sock-dot.c-spirit { background: #f59e0b; }
.sock-dot.c-hyb { background: #2dd4bf; }
.link-bar {
  display: inline-block;
  width: 16px;
  height: 4px;
  background: linear-gradient(90deg, #75531d, #f2cf7e, #75531d);
  border-top: 1px solid rgba(255, 240, 190, 0.55);
  border-bottom: 1px solid rgba(30, 20, 8, 0.9);
  border-radius: 2px;
  box-shadow: 0 0 6px rgba(212, 168, 79, 0.4);
}
.gem-detail-box {
  margin-top: 10px;
  background: linear-gradient(180deg, #11141e 0%, #090b10 100%);
  border: 1px solid var(--border-gold);
  border-radius: 8px;
  padding: 10px 13px;
  font-size: 12px;
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.gem-detail-art {
  width: 48px;
  height: 48px;
  flex: 0 0 48px;
  border-radius: 8px;
  border: 1.5px solid var(--primary);
  background: #0a0c12;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: center;
}
.skill-note { font-size: 11.5px; color: #a8a193; margin-top: 7px; }
/* Checklist, Gear & Notes */
.gem-chip {
  display: inline-block;
  background: var(--secondary);
  border: 1px solid #353027;
  border-radius: 5px;
  padding: 2px 7px;
  font-size: 11px;
  margin: 2px 4px 2px 0;
}
.gem-chip.main { border-color: var(--primary); color: var(--primary-bright); font-weight: 600; }
.stat-pill {
  display: inline-block;
  background: #171a26;
  border: 1px solid #2e2b24;
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 11px;
  margin: 1px 3px 1px 0;
}
.chk-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px solid #23201b;
  font-size: 12px;
}
.chk-item:last-child { border-bottom: none; }
.chk-ready {
  display: inline-block;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  margin-bottom: 8px;
  background: var(--secondary);
  border: 1px solid var(--border);
}
.chk-ready.ready { border-color: var(--success); color: var(--success); }
.chk-ready.pending { border-color: var(--warning); color: var(--warning); }
table.gear-tbl { width: 100%; border-collapse: collapse; font-size: 12px; }
table.gear-tbl th, table.gear-tbl td {
  text-align: left;
  padding: 8px 10px;
  border-bottom: 1px solid #25221d;
  vertical-align: top;
}
table.gear-tbl th { color: #b8aa8b; font-weight: 700; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
ul.clean { margin: 0; padding-left: 18px; font-size: 12px; }
ul.clean li { margin-bottom: 5px; }
/* Step-by-Step Leveling Walkthrough */
.lvl-progress {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  background: var(--card);
  border: 1px solid #2e2b24;
  border-radius: 7px;
  padding: 8px 11px;
  margin-bottom: 10px;
  font-size: 12px;
}
.lvl-step {
  background: linear-gradient(180deg, #141723 0%, #0e1119 100%);
  border: 1px solid #2a2720;
  border-left: 4px solid #595244;
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 9px;
}
.lvl-step.next-up {
  border-color: rgba(212, 168, 79, 0.55);
  border-left-color: var(--primary);
  box-shadow: 0 0 0 1px rgba(212, 168, 79, 0.16);
}
.lvl-step.done { opacity: 0.68; border-left-color: var(--success); }
.lvl-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  cursor: pointer;
}
.lvl-badge {
  background: rgba(212, 168, 79, 0.14);
  border: 1px solid var(--primary);
  color: var(--primary-bright, #f2cf7e);
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 11px;
  font-weight: 800;
}
.lvl-zone { font-size: 11px; color: var(--muted-foreground); }
.lvl-next-pill {
  background: rgba(212, 168, 79, 0.16);
  border: 1px solid var(--primary);
  color: var(--primary-bright, #f2cf7e);
  border-radius: 4px;
  padding: 1px 7px;
  font-size: 10px;
  font-weight: 800;
  text-transform: uppercase;
  margin-left: auto;
}
.lvl-body { margin-top: 8px; display: flex; flex-direction: column; gap: 6px; font-size: 12px; }
.lvl-picks { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.lvl-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; font-size: 12px; }
.lvl-lbl {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: #9e9684;
  min-width: 96px;
}
.lvl-chip {
  display: inline-block;
  background: var(--secondary);
  border: 1px solid #343027;
  border-radius: 5px;
  padding: 2px 8px;
  font-size: 11px;
}
.gem-order-num {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 800;
  background: rgba(212, 168, 79, 0.22);
  border: 1px solid rgba(212, 168, 79, 0.72);
  color: var(--primary-bright, #f2cf7e);
  flex: 0 0 16px;
}
.skill-note-fold { margin-top: 6px; font-size: 11.5px; color: #a8a193; }
.skill-note-fold summary { cursor: pointer; color: #9c9586; font-size: 11px; list-style: none; display: inline-block; }
.skill-note-fold summary::-webkit-details-marker { display: none; }
.skill-note-fold[open] summary { color: var(--primary-bright, #f2cf7e); margin-bottom: 3px; }
/* Easy Upgrades + Gear Slot Cards */
.easy-upg-box {
  background: linear-gradient(90deg, rgba(212, 168, 79, 0.12) 0%, rgba(18, 21, 31, 0.92) 100%);
  border: 1px solid rgba(212, 168, 79, 0.42);
  border-radius: 8px;
  padding: 9px 12px;
  margin-bottom: 12px;
}
.easy-upg-title {
  font-size: 11px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--primary-bright, #f2cf7e);
  margin-bottom: 6px;
}
.easy-upg-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.easy-upg-pill {
  background: rgba(12, 14, 22, 0.85);
  border: 1px solid #3c3425;
  color: #efe5cf;
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 11.5px;
}
.gear-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 9px;
}
.gear-card {
  background: linear-gradient(180deg, #151824 0%, #0e111a 100%);
  border: 1px solid #2d2922;
  border-radius: 8px;
  padding: 9px 11px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.gear-card-head {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 8px;
}
.gear-slot-lbl {
  font-size: 11px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--primary-bright, #f2cf7e);
}
.gear-base-lbl {
  font-size: 12px;
  font-weight: 700;
  color: #f0eadc;
  text-align: right;
}
.gear-stats-row { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
.gear-rune-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: #b4aa96;
  padding-top: 4px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
}
/* PoE2 Character Paper-Doll Equipment Panel */
.pd-shell {
  background: radial-gradient(circle at 50% 34%, rgba(28, 33, 50, 0.92), rgba(10, 12, 19, 0.98) 74%);
  border: 1px solid #2e2a21;
  border-radius: 10px;
  padding: 14px 12px 14px 12px;
  margin-bottom: 12px;
}
.pd-top-bar {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 10px;
  margin-bottom: 14px;
  flex-wrap: wrap;
}
.pd-set-pills {
  display: inline-flex;
  background: #0a0c14;
  border: 1px solid #353027;
  border-radius: 7px;
  padding: 2px;
  gap: 2px;
}
.pd-set-btn {
  background: transparent;
  color: #9e9788;
  border: none;
  border-radius: 5px;
  padding: 4px 15px;
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
}
.pd-set-btn.active {
  background: linear-gradient(180deg, #2b3146 0%, #1c2030 100%);
  color: var(--primary-bright, #f2cf7e);
  box-shadow: inset 0 0 0 1px rgba(212, 168, 79, 0.55);
}
.pd-hint { font-size: 11px; color: #8c8577; }
.pd-grid {
  display: grid;
  grid-template-columns: 106px 54px 108px 54px 106px;
  grid-template-rows: 94px 54px 54px 86px;
  gap: 8px;
  justify-content: center;
  margin: 0 auto;
}
.pd-slot {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(180deg, rgba(22, 26, 40, 0.94) 0%, rgba(11, 13, 22, 0.98) 100%);
  border: 1.5px solid #3d3930;
  border-radius: 5px;
  cursor: pointer;
  overflow: hidden;
  padding: 4px;
  box-sizing: border-box;
  transition: border-color 0.14s, box-shadow 0.14s, transform 0.08s;
}
.pd-slot:hover {
  transform: translateY(-1px);
  z-index: 3;
}
.pd-slot.r-unique {
  border-color: #c8742b;
  background: radial-gradient(circle at 50% 45%, rgba(196, 108, 36, 0.2), rgba(14, 13, 18, 0.97) 75%);
  box-shadow: inset 0 0 12px rgba(196, 108, 36, 0.22);
}
.pd-slot.r-unique:hover { border-color: #f09b4a; box-shadow: 0 0 14px rgba(217, 130, 54, 0.42); }
.pd-slot.r-rare {
  border-color: #c9a24b;
  background: radial-gradient(circle at 50% 45%, rgba(212, 168, 79, 0.17), rgba(13, 15, 22, 0.97) 75%);
  box-shadow: inset 0 0 12px rgba(212, 168, 79, 0.16);
}
.pd-slot.r-rare:hover { border-color: #f2cf7e; box-shadow: 0 0 14px rgba(242, 207, 126, 0.36); }
.pd-slot.r-magic {
  border-color: #557bc7;
  background: radial-gradient(circle at 50% 45%, rgba(85, 123, 199, 0.2), rgba(13, 15, 24, 0.97) 75%);
  box-shadow: inset 0 0 12px rgba(85, 123, 199, 0.18);
}
.pd-slot.r-magic:hover { border-color: #7ea6f5; box-shadow: 0 0 14px rgba(126, 166, 245, 0.38); }
.pd-slot.r-empty { border-style: dashed; border-color: #2f2c26; opacity: 0.55; }
.pd-slot img {
  max-width: 92%;
  max-height: 92%;
  object-fit: contain;
  display: block;
  filter: drop-shadow(0 3px 6px rgba(0, 0, 0, 0.8));
}
.pd-fallback {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  text-align: center;
  color: #8f887a;
  line-height: 1.2;
}
.pd-pri-badge {
  position: absolute;
  right: 0;
  bottom: 0;
  min-width: 19px;
  height: 19px;
  padding: 0 4px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 800;
  color: #100e09;
  background: #e2c265;
  border-top-left-radius: 4px;
  box-sizing: border-box;
}
.pd-slot.r-unique .pd-pri-badge, .ep-thumb.r-unique .pd-pri-badge { background: #d98236; color: #120b05; }
.pd-slot.r-magic .pd-pri-badge, .ep-thumb.r-magic .pd-pri-badge { background: #749bf0; color: #09101f; }
.pd-rune-pip {
  position: absolute;
  right: 4px;
  top: 4px;
  width: 7px;
  height: 7px;
  border-radius: 2px;
  transform: rotate(45deg);
  background: #56c2f0;
  border: 1px solid #d4f4ff;
  box-shadow: 0 0 6px rgba(86, 194, 240, 0.8);
}
.pd-trade-pip {
  position: absolute;
  left: 0;
  bottom: 0;
  width: 19px;
  height: 19px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  line-height: 1;
  color: #100e09;
  background: rgba(226, 194, 101, 0.92);
  border-top-right-radius: 4px;
  opacity: 0.85;
  transition: opacity 0.14s, transform 0.1s;
}
.pd-slot.r-unique .pd-trade-pip { background: rgba(217, 130, 54, 0.92); color: #120b05; }
.pd-slot.r-magic .pd-trade-pip { background: rgba(116, 155, 240, 0.92); color: #09101f; }
.pd-slot:hover .pd-trade-pip { opacity: 1; transform: scale(1.06); }
.ep-trade-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  background: rgba(16, 20, 32, 0.92);
  border: 1px solid rgba(212, 168, 79, 0.45);
  color: var(--primary-bright, #f2cf7e);
  border-radius: 6px;
  padding: 5px 10px;
  font-size: 11.5px;
  font-weight: 700;
  cursor: pointer;
  flex: 0 0 auto;
  text-decoration: none;
  transition: background 0.14s, border-color 0.14s;
}
.ep-trade-btn:hover {
  background: rgba(212, 168, 79, 0.2);
  border-color: var(--primary-bright, #f2cf7e);
}
.poe-tip-trade-hint {
  margin-top: 4px;
  padding-top: 4px;
  border-top: 1px solid rgba(255, 255, 255, 0.08);
  font-size: 10.5px;
  color: #c9b98c;
  text-align: center;
}
.pd-mh { grid-column: 1 / 2; grid-row: 1 / 4; }
.pd-helm { grid-column: 3 / 4; grid-row: 1 / 2; }
.pd-oh { grid-column: 5 / 6; grid-row: 1 / 4; }
.pd-ring1 { grid-column: 2 / 3; grid-row: 3 / 4; }
.pd-body { grid-column: 3 / 4; grid-row: 2 / 4; }
.pd-amulet { grid-column: 4 / 5; grid-row: 2 / 3; }
.pd-ring2 { grid-column: 4 / 5; grid-row: 3 / 4; }
.pd-gloves { grid-column: 1 / 3; grid-row: 4 / 5; justify-self: end; width: 100px; }
.pd-belt { grid-column: 3 / 4; grid-row: 4 / 5; align-self: start; height: 52px; }
.pd-boots { grid-column: 4 / 6; grid-row: 4 / 5; justify-self: start; width: 100px; }
.pd-flask-row {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 8px;
  margin-top: 10px;
}
.pd-flask { width: 48px; height: 88px; }
.pd-charm { width: 52px; height: 52px; }
.pd-jewel-row {
  display: flex;
  justify-content: center;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 11px;
  padding-top: 10px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
}
.pd-jewel-lbl {
  font-size: 10.5px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: #9e9684;
  margin-right: 4px;
}
.pd-jewel { width: 48px; height: 48px; }
@media (max-width: 560px) {
  .pd-grid {
    grid-template-columns: 74px 40px 80px 40px 74px;
    grid-template-rows: 72px 42px 42px 68px;
    gap: 5px;
  }
  .pd-gloves, .pd-boots { width: 76px; }
  .pd-belt { height: 42px; }
  .pd-slot { min-width: 0; }
  .ep-row { flex-wrap: wrap; }
  .ep-row-info { flex: 1 1 0; min-width: 0; }
  .ep-row-stats { flex: 1 1 100%; justify-content: flex-start; min-width: 0; }
}
@media (max-width: 400px) {
  .pd-grid { grid-template-columns: 60px 36px 68px 36px 60px; gap: 4px; }
  .pd-gloves, .pd-boots { width: 66px; }
}
.start-here { border-color: var(--primary); }
.start-here ul { margin: 6px 0 8px; }
.stats-caption { font-size: 12px; color: var(--muted-foreground); margin: 0 0 6px; }
.stage-change { font-size: 12.5px; margin-bottom: 8px; }
/* Collapsible Equipment Priority Drawer */
.ep-panel {
  background: linear-gradient(180deg, #131723 0%, #0d1019 100%);
  border: 1px solid #2d2922;
  border-radius: 9px;
  padding: 10px 13px;
}
.ep-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  cursor: pointer;
}
@media (max-width: 700px) {
  .ep-head { flex-wrap: wrap; }
  .ep-head .pd-hint { order: 3; flex-basis: 100%; }
}
.ep-title {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--foreground);
  letter-spacing: 0.02em;
}
.ep-toggle {
  background: transparent;
  border: none;
  color: #b7b0a0;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  padding: 2px 6px;
}
.ep-toggle:hover { color: var(--primary-bright, #f2cf7e); }
.ep-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 10px;
}
.ep-thumb {
  position: relative;
  width: 44px;
  height: 44px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: #0d1018;
  border: 1.5px solid #c9a24b;
  border-radius: 5px;
  padding: 3px;
  box-sizing: border-box;
  cursor: pointer;
}
.ep-thumb.r-unique { border-color: #c8742b; }
.ep-thumb.r-magic { border-color: #557bc7; }
.ep-thumb img { max-width: 92%; max-height: 92%; object-fit: contain; }
.ep-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 10px;
}
.ep-row {
  display: flex;
  align-items: center;
  gap: 11px;
  background: linear-gradient(180deg, #181c2b 0%, #111420 100%);
  border: 1px solid #2f2c25;
  border-radius: 8px;
  padding: 8px 11px;
  cursor: pointer;
  transition: border-color 0.14s;
}
.ep-row:hover { border-color: var(--primary); }
.ep-row-info { flex: 1 1 180px; min-width: 140px; }
.ep-row-slot { font-size: 11px; color: #9c9586; }
.ep-row-name { font-size: 13px; font-weight: 700; color: #f2cf7e; }
.ep-row.r-unique .ep-row-name { color: #e89347; }
.ep-row.r-magic .ep-row-name { color: #84aaf7; }
.ep-row-stats { display: flex; flex-wrap: wrap; gap: 4px; flex: 2 1 240px; justify-content: flex-end; }
/* Universal Floating PoE2 Hover Tooltip (Items, Jewels, Skills) */
.poe-tip {
  position: fixed;
  z-index: 9999;
  pointer-events: none;
  display: none;
  width: 315px;
  max-width: 340px;
  background: linear-gradient(180deg, rgba(13, 15, 22, 0.985) 0%, rgba(7, 8, 13, 0.99) 100%);
  border: 1.5px solid #c99d49;
  border-radius: 6px;
  box-shadow: 0 16px 38px rgba(0, 0, 0, 0.88), 0 0 0 1px rgba(0, 0, 0, 0.95);
  overflow: hidden;
  font-size: 12px;
  line-height: 1.38;
  color: #d6deed;
}
.poe-tip.r-unique { border-color: #c8742b; }
.poe-tip.r-magic { border-color: #5b84d6; }
.poe-tip.r-str { border-color: #d94c4c; }
.poe-tip.r-dex { border-color: #34c769; }
.poe-tip.r-int { border-color: #4eb8f0; }
.poe-tip.r-spirit { border-color: #e6b84c; }
.poe-tip.r-hyb { border-color: #4cd4be; }
.poe-tip-head {
  padding: 7px 11px;
  text-align: center;
  border-bottom: 1px solid rgba(212, 168, 79, 0.45);
  background: linear-gradient(180deg, rgba(96, 72, 26, 0.78) 0%, rgba(36, 27, 11, 0.9) 100%);
}
.poe-tip.r-unique .poe-tip-head {
  border-bottom-color: rgba(200, 116, 43, 0.65);
  background: linear-gradient(180deg, rgba(118, 56, 18, 0.85) 0%, rgba(44, 21, 8, 0.92) 100%);
}
.poe-tip.r-magic .poe-tip-head {
  border-bottom-color: rgba(91, 132, 214, 0.6);
  background: linear-gradient(180deg, rgba(35, 58, 108, 0.82) 0%, rgba(15, 24, 48, 0.92) 100%);
}
.poe-tip-gem-head {
  display: flex;
  align-items: center;
  gap: 9px;
  text-align: left;
  padding: 7px 10px;
}
.poe-tip-gem-img {
  width: 34px;
  height: 34px;
  border-radius: 6px;
  border: 1px solid rgba(242, 207, 126, 0.5);
  background: #0a0c12;
  object-fit: cover;
  flex: 0 0 34px;
}
.poe-tip-name {
  font-family: var(--font-display);
  font-size: 13.5px;
  font-weight: 700;
  color: #f7de9c;
}
.poe-tip.r-unique .poe-tip-name { color: #f59c4d; }
.poe-tip.r-magic .poe-tip-name { color: #96b8ff; }
.poe-tip-base { font-size: 11.5px; color: #dcd3bf; margin-top: 1px; }
.poe-tip-body { padding: 8px 11px; display: flex; flex-direction: column; gap: 4px; }
.poe-tip-meta { font-size: 11px; color: #9fa4b3; text-align: center; }
.poe-tip-sep { height: 1px; background: linear-gradient(90deg, transparent, rgba(212, 168, 79, 0.42), transparent); margin: 3px 0; }
.poe-tip-rune { color: #7ee3ff; font-size: 11.5px; text-align: center; }
.poe-tip-imp { color: #b6d1ff; font-size: 11.5px; text-align: center; }
.poe-tip-mod { color: #8eb3fa; font-size: 11.5px; text-align: center; }
.poe-tip-look {
  background: rgba(212, 168, 79, 0.08);
  border: 1px solid rgba(212, 168, 79, 0.25);
  border-radius: 5px;
  padding: 5px 8px;
  margin-top: 3px;
}
.poe-tip-look-h {
  font-size: 9.5px;
  font-weight: 800;
  text-transform: uppercase;
  letter-spacing: 0.07em;
  color: var(--primary-bright, #f2cf7e);
  margin-bottom: 3px;
}
.poe-tip-look-li { font-size: 11px; color: #ece5d5; }
.poe-tip-desc { font-size: 11.5px; color: #c7d4eb; line-height: 1.42; }
.poe-tip-tags { font-size: 10.5px; color: #a79f8e; }
/* Collapsible Deep-Dive Cards */
details.fold-card {
  background: linear-gradient(180deg, rgba(20, 23, 34, 0.92) 0%, rgba(12, 14, 21, 0.96) 100%);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 12px 18px;
  margin-bottom: 12px;
}
details.fold-card[open] { padding-bottom: 16px; }
details.fold-card > summary {
  cursor: pointer;
  list-style: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-family: var(--font-display);
  font-size: 13.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--primary-bright, #f2cf7e);
}
details.fold-card > summary::-webkit-details-marker { display: none; }
.fold-summary-meta {
  font-family: var(--font-sans);
  font-size: 11px;
  font-weight: 600;
  text-transform: none;
  letter-spacing: 0;
  color: #a69f90;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.fold-inner { margin-top: 14px; }
.lvl-toggle-btn {
  margin-left: auto;
  background: transparent;
  border: 1px solid #353027;
  color: #a8a090;
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 10.5px;
  cursor: pointer;
}
.lvl-toggle-btn:hover { border-color: var(--primary); color: var(--primary-bright); }
.lvl-step.collapsed .lvl-details { display: none; }
.lvl-picks-inline {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  align-items: center;
  margin-top: 6px;
}
.lvl-details {
  margin-top: 7px;
  padding-top: 6px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
}
.hidden { display: none !important; }
"""

_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__TITLE_ESC__</title>
<style>
__THEME_CSS__
__SHELL_CSS__
__EXTRA_CSS__
</style>
</head>
<body>
<div class="outer">
  <div class="card hero-card">
    <div class="hero">
      <div>
        <h1 class="title">__TITLE_ESC__</h1>
        <p class="subtitle">__SUBTITLE_ESC__</p>
        __HERO_MECHANIC_HTML__
        <div class="badges">
          <span class="badge accent">Patch __PATCH_ESC__</span>
          <span class="badge">__CLASS_ESC__ &rarr; __ASC_ESC__</span>
          __BUDGET_HTML__
          __PIVOT_BADGE__
          __TAGS_HTML__
        </div>
      </div>
      <div class="grade-box">
        <div class="grade-letter" id="gradeLetter"></div>
        <div class="grade-sub" id="gradeSub"></div>
      </div>
    </div>
    <div class="toolbar">
      <button class="btn primary" id="btnCopyPob" type="button">Copy PoB2 Code</button>
      <button class="btn primary" id="btnDownloadBuild" type="button">Save In-Game .build</button>
      <button class="btn" id="btnCopyPublicUrl" type="button">Copy Public Link</button>
      <button class="btn" id="btnShareAgent" type="button">Copy for an AI Assistant</button>
      <button class="btn" id="btnAskMode" type="button" aria-pressed="false" title="Right-click a gem, item or passive to ask your AI about it. Turn this on to do it with a click or tap.">Ask mode: off</button>
      <button class="btn" id="btnResetProgress" type="button">Reset Checklists</button>
      <span class="toast" id="toastMsg"></span>
    </div>
    <div class="share-drawer" id="shareDrawer">
      <div style="font-size:11px;color:var(--muted-foreground);margin-bottom:4px;">Paste this to an AI assistant that has the poe2-theorycraft tools. It loads the whole guide, so you can ask questions or change the build:</div>
      <textarea class="share-textarea" id="shareBox" readonly></textarea>
    </div>
  </div>

  <div class="card">
    <div class="section-title" id="mainSectionTitle">__MAIN_SECTION_TITLE__</div>
    <div class="tabs" id="stageTabs"></div>
    <div class="sec-pills" id="sectionPills"></div>
    <div id="stageBody"></div>
  </div>

  <details class="fold-card" id="scoreCard">
    <summary>
      <span id="scoreTitle">How It Plays: Scores and Checks</span>
      <span class="fold-summary-meta">
        <span class="badge accent" id="scoreBadge"></span>
        <span>Show scores &#9662;</span>
      </span>
    </summary>
    <div class="fold-inner" id="scoreBody"></div>
  </details>

  <details class="fold-card">
    <summary>
      <span>Deep Dive: Mechanics, Pros &amp; Cons</span>
      <span class="fold-summary-meta">Optional math &amp; tradeoffs &#9662;</span>
    </summary>
    <div class="fold-inner">
      <p style="margin:0 0 10px 0;font-size:12.5px;color:#c9c2b2;">__OVERVIEW_ESC__</p>
      <div class="two-col">
        <div class="subpanel" style="margin-bottom:0;">
          <h4>Mechanic Proof</h4>
          <ul class="clean">__MECH_LI__</ul>
        </div>
        <div class="subpanel" style="margin-bottom:0;">
          <h4>Pros &amp; Cons</h4>
          <ul class="clean">
            __PROS_LI__
            __CONS_LI__
          </ul>
        </div>
      </div>
    </div>
  </details>

  <details class="fold-card">
    <summary>
      <span>2-Minute In-Game Verification Tracker</span>
      <span class="fold-summary-meta">Optional mechanic checks &#9662;</span>
    </summary>
    <div class="fold-inner">
      <div id="verifyList"></div>
    </div>
  </details>
  <div id="poe2HoverTip" class="poe-tip" aria-hidden="true"></div>
</div>

<script>
(function() {
  const DATA = __DATA_JSON__;
  if (DATA.shareUrlPrefix) DATA.shareUrl = DATA.shareUrlPrefix + DATA.shareCode;
  if (DATA.tree?.main?.geometry) {
    const main = DATA.tree.main;
    const bytes = Uint8Array.from(atob(main.geometry), c => c.charCodeAt(0));
    const view = new DataView(bytes.buffer);
    let i = 0;
    for (const node of main.nodes) {
      node.unshift(view.getUint16(i), view.getInt16(i+2), view.getInt16(i+4));
      i += 6;
    }
    main.edges = [];
    for (; i < bytes.length; i += 5)
      main.edges.push([view.getUint16(i), view.getUint16(i+2), view.getInt8(i+4)]);
  }
  const TREE = DATA.tree || { orbitRadii: [], main: { nodes: [], edges: [] }, ascendancies: {}, stages: [] };
  const GEM_META = DATA.gemMeta || {};
  const ITEM_META = DATA.itemMeta || {};
  const EQUIPPED_BY_STAGE = DATA.equippedByStage || [];
  function isLevelingStage(st) {
    if (!st) return false;
    const t = String(st.stage_type || "").toLowerCase();
    return /campaign|level|act/.test(t);
  }
  let activeIdx = 0;
  let activeSection = "all";
  let roleFilter = "all";
  let selectedGemKey = null;
  let activeWeaponSet = 1;
  let epExpanded = false;
  let expandedSteps = {};    // stepId -> bool
  let expandAllSteps = false;

  // Interactive Unified PoE2 In-Game Passive Tree state
  let activeAscOverride = null; // null = stage's ascendancy
  let allocMode = 0;            // 0 = Main, 1 = Weapon Set I (red), 2 = Weapon Set II (green)
  let treeStep = null;          // null = full stage order length
  let treeSearch = "";
  let selectedNodeId = null;
  let hoveredNodeId = null;
  let hoverPathIds = [];
  let treeFullscreen = false;
  let customTrees = {};         // stageIdx -> { mainSet: Set, ascSet: Set, ws1Set: Set, ws2Set: Set, attrMap: {} }
  let cam = { x: 0, y: 0, zoom: 0.18 };
  let nodeMap = new Map();
  let mainAdj = new Map();
  let ascAdj = new Map();
  let screenNodes = [];
  let treeEditing = false;

  // Load real PoE2 sprite sheets (frame.webp, skills.webp, class medallion, group-background.webp)
  const ASSETS = DATA.treeAssets || {};
  const SPR = { frame: null, skills: null, classBg: null, groupBg: null };
  function loadSprite(url, key, fallbackUrl) {
    if (!url && !fallbackUrl) return;
    const img = new Image();
    img.onload = () => { SPR[key] = img; drawTree(); };
    img.onerror = () => {
      if (fallbackUrl && img.src !== fallbackUrl) {
        img.onerror = null;
        img.src = fallbackUrl;
      }
    };
    img.src = url || fallbackUrl;
  }
  loadSprite(ASSETS.frameDataUri || ASSETS.frameUrl, "frame", ASSETS.frameUrl);
  loadSprite(ASSETS.skillsDataUri || ASSETS.skillsUrl, "skills", ASSETS.skillsUrl);
  loadSprite(ASSETS.classBgDataUri || ASSETS.classBgUrl, "classBg", ASSETS.classBgUrl);
  loadSprite(ASSETS.groupBgDataUri || ASSETS.groupBgUrl, "groupBg", ASSETS.groupBgUrl);

  const tabsEl = document.getElementById("stageTabs");
  const secEl = document.getElementById("sectionPills");
  const bodyEl = document.getElementById("stageBody");
  const verifyEl = document.getElementById("verifyList");
  const toastEl = document.getElementById("toastMsg");
  const shareDrawer = document.getElementById("shareDrawer");
  const shareBox = document.getElementById("shareBox");
  const agentSnippetText = DATA.agentSnippet || ((DATA.agentPrefix || "") + (DATA.shareCode || ""));
  shareBox.value = agentSnippetText;

  function showToast(msg) {
    toastEl.textContent = msg;
    setTimeout(() => { if (toastEl.textContent === msg) toastEl.textContent = ""; }, 3000);
  }

  async function copyText(txt, label) {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(txt);
        showToast("Copied " + label + "!");
        return true;
      }
    } catch (e) {}
    shareDrawer.classList.add("open");
    shareBox.value = txt;
    shareBox.focus();
    shareBox.select();
    try {
      document.execCommand("copy");
      showToast("Copied " + label + "!");
      return true;
    } catch (e2) {
      showToast("Opened text box below to copy " + label);
      return false;
    }
  }

  document.getElementById("btnShareAgent").addEventListener("click", () => {
    shareDrawer.classList.toggle("open");
    copyText(agentSnippetText, "agent share code");
  });

  document.getElementById("btnCopyPublicUrl")?.addEventListener("click", () => {
    if (DATA.shareUrl) {
      copyText(DATA.shareUrl, "public web link");
    } else {
      showToast("No public link available");
    }
  });

  function mapSlotToPoE2InvId(slotName) {
    const s = String(slotName || "").toLowerCase();
    if (!s || s.includes("jewel")) return null;
    if (s.includes("flask")) return { id: "Flask1", x: (s.includes("mana") || s.includes("2")) ? 1 : 0, y: 0 };
    if (s.includes("charm")) return { id: "Charm1", x: 0, y: 0 };
    if (s.includes("helm")) return { id: "Helm1", x: 0, y: 0 };
    if (s.includes("body") || s.includes("chest") || s.includes("armour")) return { id: "BodyArmour1", x: 0, y: 0 };
    if (s.includes("glove")) return { id: "Gloves1", x: 0, y: 0 };
    if (s.includes("boot")) return { id: "Boots1", x: 0, y: 0 };
    if (s.includes("amulet")) return { id: "Amulet1", x: 0, y: 0 };
    if (s.includes("belt")) return { id: "Belt1", x: 0, y: 0 };
    if (s.includes("ring")) return { id: (s.includes("2") && !s.includes("x2")) ? "Ring2" : "Ring1", x: 0, y: 0, both: s.includes("x2") };
    if (s.includes("offhand") || s.includes("weapon 2") || s.includes("shield") || s.includes("quiver") || s.includes("focus")) {
      return { id: (s.includes("set 2") || s.includes("swap")) ? "Offhand2" : "Weapon2", x: 0, y: 0 };
    }
    if (s.includes("mainhand") || s.includes("weapon") || s.includes("dagger") || s.includes("bow") || s.includes("staff")) {
      return { id: "Weapon1", x: 0, y: 0 };
    }
    return null;
  }

  function buildInGameBuildJson() {
    const st = DATA.stages[activeIdx];
    if (!st) return null;
    const treeState = getActiveTreeState();
    const gids = TREE.nodeGameIds || {};
    const ascMeta = (treeState.ascName && TREE.ascendancies && TREE.ascendancies[treeState.ascName]) || {};
    const ascInternal = ascMeta.internalId || "";

    const passivesOut = [];
    const seenP = new Set();
    const orderedMain = treeState.isCustom ? Array.from(treeState.mainSet) : (treeState.order || Array.from(treeState.mainSet));
    orderedMain.forEach(nid => {
      if (nid === TREE.classStartId || !treeState.mainSet.has(nid)) return;
      const pid = gids[String(nid)];
      if (!pid) return;
      const ws = treeState.ws1Set.has(nid) ? 1 : (treeState.ws2Set.has(nid) ? 2 : 0);
      const k = pid + ":" + ws;
      if (seenP.has(k)) return;
      seenP.add(k);
      const entry = { id: pid };
      if (ws === 1 || ws === 2) entry.weapon_set = ws;
      passivesOut.push(entry);
    });
    const orderedAsc = treeState.isCustom ? Array.from(treeState.ascSet) : ((treeState.ts && treeState.ts.ascOrder) || Array.from(treeState.ascSet));
    orderedAsc.forEach(nid => {
      if (nid === treeState.ascStartId || !treeState.ascSet.has(nid)) return;
      const pid = gids[String(nid)];
      if (!pid || seenP.has(pid + ":0")) return;
      seenP.add(pid + ":0");
      passivesOut.push({ id: pid });
    });

    const nums = String(st.level_range || "").match(/\\d+/g) || [];
    const lo = nums.length ? Math.max(1, Number(nums[0])) : 1;
    const lvlInterval = [lo, 100];

    const skillsOut = [];
    (st.skills || []).forEach(sk => {
      const gems = sk.gems || [];
      if (!gems.length) return;
      const am = GEM_META[gems[0]] || {};
      if (!am.gameId) return;
      const sups = [];
      for (let i = 1; i < gems.length; i++) {
        const sm = GEM_META[gems[i]] || {};
        if (sm.gameId) sups.push({ id: sm.gameId });
      }
      const obj = { id: am.gameId, level_interval: lvlInterval };
      if (sups.length) obj.support_skills = sups;
      skillsOut.push(obj);
    });

    const invOut = [];
    const seenInv = new Set();
    (st.gear_priorities || []).forEach(g => {
      const m = mapSlotToPoE2InvId(g.slot);
      if (!m) return;
      const targets = m.both ? [{ id: "Ring1", x: 0, y: 0 }, { id: "Ring2", x: 0, y: 0 }] : [m];
      let head = g.unique_option || g.target_base || g.slot;
      if (g.unique_option && g.target_base) head = g.unique_option + " (" + g.target_base + ")";
      const lines = [head];
      (g.priority_stats || []).forEach((ps, i) => lines.push((i + 1) + ". " + ps));
      if (g.rune_or_soul_core) lines.push("Socket/Anoint: " + g.rune_or_soul_core);
      const txt = lines.join("\\n");
      targets.forEach(t => {
        const k = t.id + ":" + t.x + ":" + t.y;
        if (seenInv.has(k)) return;
        seenInv.add(k);
        invOut.push({ inventory_id: t.id, slot_x: t.x, slot_y: t.y, level_interval: lvlInterval, additional_text: txt });
      });
    });

    const title = DATA.stages.length > 1 ? (DATA.title + " - " + st.label) : DATA.title;
    const doc = {
      name: title,
      author: "poe2-theorycraft",
      link: DATA.shareUrl || "",
      description: st.summary || "",
      passives: passivesOut,
      skills: skillsOut,
      inventory_slots: invOut
    };
    if (ascInternal) doc.ascendancy = ascInternal;
    return { doc, filename: (DATA.slug || "poe2-build") + "-" + (st.stage_id || "stage") + ".build" };
  }

  document.getElementById("btnDownloadBuild")?.addEventListener("click", () => {
    const built = buildInGameBuildJson();
    if (!built) { showToast("No build stage loaded"); return; }
    const blob = new Blob([JSON.stringify(built.doc)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = built.filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { document.body.removeChild(a); URL.revokeObjectURL(url); }, 100);
    showToast("Saved " + built.filename + " -> drop in Documents/My Games/Path of Exile 2/BuildPlanner/");
  });

  document.getElementById("btnCopyPob").addEventListener("click", () => {
    const st = DATA.stages[activeIdx];
    if (st && st.pob_code) {
      copyText(st.pob_code, st.label + " PoB2 code");
    } else {
      showToast("No PoB2 code on this stage");
    }
  });

  document.getElementById("btnResetProgress").addEventListener("click", () => {
    try {
      Object.keys(localStorage).forEach(k => {
        if (k.startsWith("poe2guide:" + DATA.slug + ":")) localStorage.removeItem(k);
      });
    } catch (e) {}
    renderStage();
    renderVerify();
    showToast("Progress reset");
  });

  function lsGet(key) {
    try { return localStorage.getItem(key) === "1"; } catch (e) { return false; }
  }
  function lsSet(key, val) {
    try { localStorage.setItem(key, val ? "1" : "0"); } catch (e) {}
  }
  function fmtNum(n) {
    if (n === undefined || n === null || isNaN(n)) return "0";
    const num = Number(n);
    if (num >= 1000000) return (num / 1000000).toFixed(2) + "M";
    if (num >= 1000) return (num / 1000).toFixed(1) + "K";
    return Math.round(num).toLocaleString();
  }
  function esc(s) {
    return String(s || "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  // "Both Sets" only says something when another skill is tied to one set.
  const usesSets = DATA.stages.some(s => (s.skills || []).some(sk => /[12]/.test(String(sk.weapon_set || ""))));

  // A gem picture that does not load gives way to its coloured dot.
  document.addEventListener("error", ev => {
    const img = ev.target;
    if (!img.classList || !img.classList.contains("gem-art-img")) return;
    if (img.nextElementSibling) img.nextElementSibling.style.display = "inline-block";
    img.remove();
  }, true);

  // Shared codes are written by strangers, so a rarity is one of these words or nothing.
  const RARITIES = ["normal", "magic", "rare", "unique", "empty"];
  const rarityOf = r => { const low = String(r || "").toLowerCase(); return RARITIES.includes(low) ? low : "rare"; };

  function renderTabs() {
    const copyBtn = document.getElementById("btnCopyPob");
    const cur = DATA.stages[activeIdx];
    if (copyBtn) {
      copyBtn.style.display = (cur && cur.pob_code) ? "inline-flex" : "none";
      copyBtn.textContent = (DATA.stages.length > 1 && cur && cur.label)
        ? ("Copy " + cur.label + " PoB2 Code")
        : "Copy PoB2 Code";
    }
    if (DATA.stages.length <= 1) {
      tabsEl.innerHTML = "";
      tabsEl.style.display = "none";
      return;
    }
    tabsEl.style.display = "flex";
    tabsEl.innerHTML = DATA.stages.map((st, idx) =>
      '<button type="button" class="tab ' + (idx === activeIdx ? "active" : "") + '" data-idx="' + idx + '">' +
      esc(st.label) + (st.level_range ? ' (' + esc(st.level_range) + ')' : '') + (st.simulation_only ? ' &bull; Simulation only' : '') + '</button>'
    ).join("");
    tabsEl.querySelectorAll(".tab").forEach(btn => {
      btn.addEventListener("click", () => {
        activeIdx = Number(btn.getAttribute("data-idx"));
        treeStep = null;
        selectedNodeId = null;
        selectedGemKey = null;
        activeAscOverride = null;
        renderTabs();
        renderSectionPills();
        renderStage(true);
      });
    });
  }

  function renderSectionPills() {
    const curStage = DATA.stages[activeIdx];
    const hasSteps = !!(curStage && curStage.leveling_steps && curStage.leveling_steps.length);
    const stepPillLabel = isLevelingStage(curStage) ? "Step-by-Step Leveling" : "Upgrade Roadmap";
    if (!hasSteps && activeSection === "leveling") activeSection = "all";
    const secs = [["all", "Quick Guide"]];
    secs.push(
      ["tree", "Passive Tree"],
      ["play", "How to Play"],
      ["skills", "Skills & Order"],
      ["gear", "Equip & Upgrades"]
    );
    if (hasSteps) secs.push(["leveling", stepPillLabel]);
    secs.push(["checklist", "Checklist"]);
    secEl.innerHTML = secs.map(([k, lbl]) =>
      '<button type="button" class="sec-pill ' + (activeSection === k ? "active" : "") + '" data-sec="' + k + '">' + esc(lbl) + '</button>'
    ).join("");
    secEl.querySelectorAll(".sec-pill").forEach(b => {
      b.addEventListener("click", () => {
        activeSection = b.getAttribute("data-sec");
        renderSectionPills();
        renderStage(true);
        // On a phone the chosen section starts below the fold: bring its top into view.
        const top = secEl.getBoundingClientRect().top;
        if (top < 0 || top > window.innerHeight * 0.5) secEl.scrollIntoView({ block: "start", behavior: "smooth" });
      });
    });
  }

  function getDisplayedAscName() {
    const ts = (TREE.stages && TREE.stages[activeIdx]) || {};
    if (activeAscOverride && TREE.ascendancies && TREE.ascendancies[activeAscOverride]) return activeAscOverride;
    if (ts.ascName && TREE.ascendancies && TREE.ascendancies[ts.ascName]) return ts.ascName;
    const keys = Object.keys(TREE.ascendancies || {});
    return keys.length ? keys[0] : "";
  }

  function buildActiveGraph() {
    nodeMap = new Map();
    mainAdj = new Map();
    ascAdj = new Map();
    const iconTable = TREE.spriteIcons || [];
    const parseNode = (arr, isAsc, ascName) => {
      const icIdx = (arr.length > 6 && typeof arr[6] === "number") ? arr[6] : -1;
      const extra = (arr.length > 7 && arr[7] && typeof arr[7] === "object") ? arr[7] : null;
      const obj = {
        id: arr[0],
        x: arr[1],
        y: arr[2],
        kind: arr[3],
        name: arr[4] || "",
        stats: arr[5] || [],
        icRect: (icIdx >= 0 && icIdx < iconTable.length) ? iconTable[icIdx] : null,
        anoint: extra && extra.anoint ? extra.anoint : null,
        req: extra && extra.req ? extra.req : null,
        isAsc: !!isAsc,
        ascName: ascName || "",
      };
      nodeMap.set(obj.id, obj);
      if (isAsc) ascAdj.set(obj.id, []);
      else mainAdj.set(obj.id, []);
      return obj;
    };

    const mainSrc = TREE.main || { nodes: [], edges: [] };
    const mainNodes = (mainSrc.nodes || []).map(arr => parseNode(arr, false, ""));
    const mainEdges = mainSrc.edges || [];
    mainEdges.forEach(e => {
      if (mainAdj.has(e[0]) && mainAdj.has(e[1])) {
        mainAdj.get(e[0]).push(e[1]);
        mainAdj.get(e[1]).push(e[0]);
      }
    });

    const ascName = getDisplayedAscName();
    const ascSrc = (ascName && TREE.ascendancies && TREE.ascendancies[ascName]) || { nodes: [], edges: [], startId: null, bgRect: null };
    const ascNodes = (ascSrc.nodes || []).map(arr => parseNode(arr, true, ascName));
    const ascEdges = ascSrc.edges || [];
    ascEdges.forEach(e => {
      if (ascAdj.has(e[0]) && ascAdj.has(e[1])) {
        ascAdj.get(e[0]).push(e[1]);
        ascAdj.get(e[1]).push(e[0]);
      }
    });

    return {
      nodes: mainNodes.concat(ascNodes),
      mainNodes,
      ascNodes,
      mainEdges,
      ascEdges,
      ascName,
      ascStartId: ascSrc.startId || null,
      ascBgRect: ascSrc.bgRect || null,
    };
  }

  function treeCustomKey() {
    return activeIdx + ":" + getDisplayedAscName();
  }

  function getActiveTreeState() {
    const ts = (TREE.stages && TREE.stages[activeIdx]) || {
      allocated: [], order: [], newInStage: [], ascName: "", ascAllocated: [], ascOrder: [], attrMap: {}, ws1: [], ws2: [], notables: []
    };
    const ascName = getDisplayedAscName();
    const ascMeta = (ascName && TREE.ascendancies && TREE.ascendancies[ascName]) || null;
    const ascStartId = ascMeta ? ascMeta.startId : null;
    const freeStartId = TREE.classStartId;

    const fullOrder = ts.order || [];
    const hasStart = (freeStartId != null) && (fullOrder.includes(freeStartId) || nodeMap.has(freeStartId));
    const paidOrder = (freeStartId != null) ? fullOrder.filter(id => id !== freeStartId) : fullOrder.slice();
    const maxStep = paidOrder.length;
    const curStep = (treeStep === null || treeStep > maxStep) ? maxStep : Math.max(0, treeStep);
    const guideMainIds = (hasStart && freeStartId != null ? [freeStartId] : []).concat(paidOrder.slice(0, curStep));
    const guideMainSet = new Set(guideMainIds);

    const ascMatches = !!(ascName && ts.ascName === ascName);
    const guideAscIds = ascMatches ? (ts.ascAllocated || []).slice() : [];
    if (ascStartId != null && nodeMap.has(ascStartId) && !guideAscIds.includes(ascStartId)) guideAscIds.unshift(ascStartId);
    const guideAscSet = new Set(guideAscIds);

    const cKey = treeCustomKey();
    const custom = customTrees[cKey];
    const isCustom = !!custom;
    const mainSet = isCustom ? custom.mainSet : guideMainSet;
    const ascSet = isCustom ? custom.ascSet : guideAscSet;
    const ws1Set = isCustom ? custom.ws1Set : new Set((ts.ws1 || []).filter(id => guideMainSet.has(id)));
    const ws2Set = isCustom ? custom.ws2Set : new Set((ts.ws2 || []).filter(id => guideMainSet.has(id)));
    const attrMap = isCustom ? custom.attrMap : (ts.attrMap || {});
    const activeSet = new Set([...mainSet, ...ascSet]);
    const guideSet = new Set([...guideMainSet, ...guideAscSet]);
    const newSet = new Set(ts.newInStage || []);

    let mainBasePts = 0, ws1Pts = 0, ws2Pts = 0, ascPts = 0;
    let strAdd = 0, dexAdd = 0, intAdd = 0;
    mainSet.forEach(nid => {
      const nd = nodeMap.get(nid);
      if (!nd || nd.kind === 5 || nd.kind === 6) return;
      if (ws1Set.has(nid)) ws1Pts++;
      else if (ws2Set.has(nid)) ws2Pts++;
      else mainBasePts++;
      if (nd.kind === 1) {
        const ac = attrMap[String(nid)];
        if (ac === "S") strAdd += 5;
        else if (ac === "D") dexAdd += 5;
        else if (ac === "I") intAdd += 5;
      }
    });
    ascSet.forEach(nid => {
      const nd = nodeMap.get(nid);
      if (!nd || nd.kind === 5 || nd.kind === 6) return;
      ascPts++;
    });

    return {
      ts,
      ascName,
      ascStartId,
      freeStartId,
      isCustom,
      order: fullOrder,
      paidOrder,
      maxStep,
      curStep,
      guideSet,
      mainSet,
      ascSet,
      ws1Set,
      ws2Set,
      activeSet,
      newSet,
      attrMap,
      mainBasePts,
      ws1Pts,
      ws2Pts,
      paidUsed: mainBasePts + Math.max(ws1Pts, ws2Pts),
      ascPts,
      attrTotals: { S: strAdd, D: dexAdd, I: intAdd },
    };
  }

  function ensureCustomTree() {
    const cKey = treeCustomKey();
    if (!customTrees[cKey]) {
      const st = getActiveTreeState();
      customTrees[cKey] = {
        mainSet: new Set(st.mainSet),
        ascSet: new Set(st.ascSet),
        ws1Set: new Set(st.ws1Set),
        ws2Set: new Set(st.ws2Set),
        attrMap: Object.assign({}, st.attrMap),
      };
    }
    return customTrees[cKey];
  }

  function isNodeLocked(n, activeSet) {
    if (!n || !n.req || !n.req.length) return false;
    return n.req.some(r => !activeSet.has(Number(r.id)));
  }

  function findShortestTreePath(targetId, state) {
    const tn = nodeMap.get(targetId);
    if (!tn || state.activeSet.has(targetId)) return [];
    if (isNodeLocked(tn, state.activeSet)) return [];
    const isAsc = tn.isAsc;
    const adj = isAsc ? ascAdj : mainAdj;
    const curSet = isAsc ? state.ascSet : state.mainSet;
    const rootId = isAsc ? state.ascStartId : state.freeStartId;

    // For Weapon Set 1/2 allocation, don't path through the opposing weapon set's nodes
    const blockedSet = (!isAsc && allocMode === 1) ? state.ws2Set : ((!isAsc && allocMode === 2) ? state.ws1Set : null);
    const seeds = [];
    curSet.forEach(id => {
      if (!blockedSet || !blockedSet.has(id)) seeds.push(id);
    });
    if (!seeds.length && rootId != null && nodeMap.has(rootId)) seeds.push(rootId);
    if (!seeds.length) return [];

    const visited = new Set(seeds);
    const parent = new Map();
    const q = seeds.slice();
    let qi = 0;
    while (qi < q.length) {
      const u = q[qi++];
      if (u === targetId) break;
      const nbs = adj.get(u) || [];
      for (let i = 0; i < nbs.length; i++) {
        const v = nbs[i];
        if (visited.has(v)) continue;
        if (blockedSet && blockedSet.has(v)) continue;
        const vn = nodeMap.get(v);
        if (vn && (vn.kind === 5 || vn.kind === 6) && v !== targetId) continue;
        if (vn && isNodeLocked(vn, state.activeSet)) continue;
        visited.add(v);
        parent.set(v, u);
        if (v === targetId) { qi = q.length; break; }
        q.push(v);
      }
    }
    if (!parent.has(targetId)) return [];
    const path = [];
    let cur = targetId;
    while (cur !== undefined && !curSet.has(cur)) {
      path.push(cur);
      cur = parent.get(cur);
    }
    path.reverse();
    return path;
  }

  function canRefundNode(nid, state) {
    const nd = nodeMap.get(nid);
    if (!nd || nd.kind === 5 || nd.kind === 6) return false;
    const isAsc = nd.isAsc;
    const curSet = isAsc ? state.ascSet : state.mainSet;
    const adj = isAsc ? ascAdj : mainAdj;
    const rootId = isAsc ? state.ascStartId : state.freeStartId;
    if (!curSet.has(nid) || nid === rootId) return false;
    if (curSet.size <= 1) return true;
    const remaining = new Set(curSet);
    remaining.delete(nid);
    const root = (rootId != null && remaining.has(rootId)) ? rootId : remaining.values().next().value;
    if (root == null) return true;
    const seen = new Set([root]);
    const q = [root];
    let qi = 0;
    while (qi < q.length) {
      const u = q[qi++];
      const nbs = adj.get(u) || [];
      for (let i = 0; i < nbs.length; i++) {
        const v = nbs[i];
        if (remaining.has(v) && !seen.has(v)) {
          seen.add(v);
          q.push(v);
        }
      }
    }
    return seen.size === remaining.size;
  }

  function updateTreeHud() {
    const hud = document.getElementById("treeHud");
    const resetBtn = document.getElementById("btnTreeResetCustom");
    if (!hud) return;
    const st = getActiveTreeState();
    const modeLabel = allocMode === 1
      ? '<span class="tree-hud-pill" style="border-color:#ef4444;color:#fca5a5;"><strong>Allocating: Weapon Set I</strong></span>'
      : (allocMode === 2
        ? '<span class="tree-hud-pill" style="border-color:#22c55e;color:#86efac;"><strong>Allocating: Weapon Set II</strong></span>'
        : (st.isCustom ? '<span class="tree-hud-pill" style="border-color:var(--accent);color:#8ad8fa;"><strong>Interactive Planner</strong></span>' : ''));
    const ptsTag = '<span class="tree-hud-pill">Passives: <strong>' + st.paidUsed + '</strong>' +
      (st.ascName ? ' &bull; ' + esc(st.ascName) + ': <strong>' + st.ascPts + '/8</strong>' : '') + '</span>';
    const wsTag = (st.ws1Pts || st.ws2Pts)
      ? '<span class="tree-hud-pill"><span style="color:#f87171">Set I: ' + st.ws1Pts + '</span> / <span style="color:#4ade80">Set II: ' + st.ws2Pts + '</span></span>'
      : '';
    const attrTag = (st.attrTotals.S || st.attrTotals.D || st.attrTotals.I)
      ? '<span class="tree-hud-pill"><span style="color:#f87171">+' + st.attrTotals.S + ' Str</span> / <span style="color:#4ade80">+' + st.attrTotals.D + ' Dex</span> / <span style="color:#56c2f0">+' + st.attrTotals.I + ' Int</span></span>'
      : '';
    hud.innerHTML = modeLabel + ptsTag + wsTag + attrTag;
    if (resetBtn) resetBtn.style.display = st.isCustom ? "inline-block" : "none";
  }

  function focusAscendancyCamera() {
    const canvas = document.getElementById("treeCanvas");
    if (!canvas) return;
    const W = canvas.clientWidth || 760;
    const H = canvas.clientHeight || 580;
    cam.x = 0;
    cam.y = 0;
    cam.zoom = clamp(Math.min(W, H) / 3450, 0.12, 0.36);
  }

  function fitTreeCamera() {
    const canvas = document.getElementById("treeCanvas");
    if (!canvas) return;
    const W = canvas.clientWidth || 760;
    const H = canvas.clientHeight || 580;
    const graph = buildActiveGraph();
    const state = getActiveTreeState();
    const ids = Array.from(state.activeSet);
    let focusNodes = ids.map(id => nodeMap.get(id)).filter(Boolean);
    if (!focusNodes.length) focusNodes = graph.nodes;
    if (!focusNodes.length) return;
    let minX = -1550, maxX = 1550, minY = -1550, maxY = 1550;
    focusNodes.forEach(n => {
      if (n.x < minX) minX = n.x;
      if (n.x > maxX) maxX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.y > maxY) maxY = n.y;
    });
    const pad = focusNodes.length <= 35 ? 650 : 480;
    const spanX = Math.max(2600, (maxX - minX) + pad * 2);
    const spanY = Math.max(2200, (maxY - minY) + pad * 2);
    cam.x = (minX + maxX) / 2;
    cam.y = (minY + maxY) / 2;
    cam.zoom = clamp(Math.min(W / spanX, H / spanY), 0.055, 0.32);
  }

  function drawNodeShape(ctx, n, sx, sy, r, fill, stroke, lineW) {
    ctx.beginPath();
    if (n.kind === 3 || n.kind === 4) {
      const d = r * (n.kind === 3 ? 1.28 : 1.08);
      ctx.moveTo(sx, sy - d);
      ctx.lineTo(sx + d, sy);
      ctx.lineTo(sx, sy + d);
      ctx.lineTo(sx - d, sy);
      ctx.closePath();
    } else {
      ctx.arc(sx, sy, r, 0, Math.PI * 2);
    }
    ctx.fillStyle = fill;
    ctx.fill();
    ctx.lineWidth = lineW;
    ctx.strokeStyle = stroke;
    ctx.stroke();
  }

  function getNodeTextDetails(n, attrMap) {
    let title = n.name || (n.kind === 1 ? "Attribute" : ("Node #" + n.id));
    let stats = Array.isArray(n.stats) ? n.stats.slice() : [];
    const attrCode = attrMap[String(n.id)];
    if (n.kind === 1 && attrCode) {
      const fullAttr = attrCode === "D" ? "Dexterity" : (attrCode === "I" ? "Intelligence" : "Strength");
      title = "Attribute -> " + fullAttr;
      stats = ["+5 to " + fullAttr];
    }
    return { title, stats };
  }

  function getNodeKindLabel(n) {
    if (n.kind === 5) return "Class Start";
    if (n.kind === 6) return (n.ascName || "Ascendancy") + " Origin";
    if (n.kind === 3) return "Keystone";
    if (n.kind === 4) return "Jewel Socket";
    if (n.kind === 2) return n.isAsc ? (n.ascName + " Notable") : "Notable";
    if (n.kind === 1) return "Attribute";
    return n.isAsc ? (n.ascName + " Minor") : "Passive";
  }

  function getFrameKey(n, isAct, isPreview) {
    const suffix = isAct ? "Allocated" : (isPreview ? "CanAllocate" : "Unallocated");
    if (n.isAsc) {
      if (n.kind === 2 || n.kind === 3) return "AscendancyFrameNotable" + suffix;
      return "AscendancyFrameNormal" + suffix;
    }
    if (n.kind === 3) return "KeystoneFrame" + suffix;
    if (n.kind === 2) return "NotableFrame" + suffix;
    if (n.kind === 4) return "JewelFrame" + suffix;
    return isAct ? "PSSkillFrameActive" : (isPreview ? "PSSkillFrameHighlighted" : "PSSkillFrame");
  }

  function formatPoE2TooltipHtml(n, state, pathPreview) {
    const locked = isNodeLocked(n, state.activeSet);
    const { title, stats } = getNodeTextDetails(n, state.attrMap);
    const kindLbl = getNodeKindLabel(n);
    const isAct = state.activeSet.has(n.id);
    const wsTag = state.ws1Set.has(n.id)
      ? '<div style="margin-bottom:4px;font-size:10.5px;font-weight:700;color:#fca5a5;">&#9679; Weapon Set I Passive</div>'
      : (state.ws2Set.has(n.id)
        ? '<div style="margin-bottom:4px;font-size:10.5px;font-weight:700;color:#86efac;">&#9679; Weapon Set II Passive</div>'
        : '');
    const statHtml = locked
      ? '<div style="color:#9ca3af;">Unallocated — requires prerequisite unlock</div>'
      : (stats.length
        ? stats.map(s => '<div class="tt-stat">' + esc(s) + '</div>').join("")
        : '<div style="color:var(--muted-foreground);">Travel passive</div>');
    const anointHtml = (!locked && n.anoint && n.anoint.length)
      ? '<div class="tt-anoint"><strong>1.0 Anoint:</strong> ' + n.anoint.map(o => esc(o)).join(" &bull; ") + '</div>'
      : '';
    const reqHtml = (n.req && n.req.length)
      ? '<div class="tt-req"><strong>Requires:</strong> ' + n.req.map(r => esc(r.name || r.id)).join(", ") + '</div>'
      : '';
    let hint = "";
    if (n.kind === 5 || n.kind === 6) {
      hint = "Starting origin";
    } else if (locked) {
      hint = "Allocate prerequisite node first";
    } else if (isAct) {
      if (n.kind === 1) hint = "Left-click to cycle Str / Dex / Int &bull; Right-click to refund";
      else if (canRefundNode(n.id, state)) hint = "Left-click or Right-click to refund (-1 pt)";
      else hint = "Allocated (refund outer nodes first)";
    } else if (pathPreview && pathPreview.length) {
      const mTxt = (!n.isAsc && allocMode === 1) ? " in Weapon Set I" : ((!n.isAsc && allocMode === 2) ? " in Weapon Set II" : "");
      hint = "Click to allocate" + mTxt + " (+" + pathPreview.length + (pathPreview.length === 1 ? " pt)" : " pts)");
    } else {
      hint = "Click to inspect";
    }
    return '<div class="tt-head"><span>' + esc(locked ? "???" : title) + '</span><span class="tt-kind">' + esc(kindLbl) + '</span></div>' +
      '<div class="tt-body">' + wsTag + statHtml + anointHtml + reqHtml + '<div class="tt-hint">' + hint + '</div></div>';
  }

  function drawTree() {
    const canvas = document.getElementById("treeCanvas");
    if (!canvas) return;
    const W = canvas.clientWidth || 760;
    const H = canvas.clientHeight || 580;
    const dpr = window.devicePixelRatio || 1;
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    const graph = buildActiveGraph();
    const state = getActiveTreeState();
    const radii = TREE.orbitRadii || [];
    const frames = TREE.spriteFrames || {};
    const groupBgs = TREE.groupBgSprites || {};
    const hoverPathSet = new Set(hoverPathIds || []);
    const qLower = treeSearch.trim().toLowerCase();
    const matchSet = new Set();
    if (qLower.length >= 2) {
      graph.nodes.forEach(n => {
        const hay = (n.name + " " + (n.stats || []).join(" ") + " " + (n.anoint || []).join(" ")).toLowerCase();
        if (hay.includes(qLower)) matchSet.add(n.id);
      });
    }

    // Step 1: World-space In-Game PoE2 Center Medallion (Ascendancy Portrait + BGTree Ring) & Connectors
    ctx.save();
    ctx.translate(W / 2, H / 2);
    ctx.scale(cam.zoom, cam.zoom);
    ctx.translate(-cam.x, -cam.y);

    // 1A. Ascendancy / Class Portrait centered at (0, 0) matching PoE2's exact 1500-radius medallion
    const medR = 1480;
    if (SPR.classBg) {
      const pRect = graph.ascBgRect || TREE.classBgRect || [0, 0, 1500, 1500];
      ctx.save();
      ctx.beginPath();
      ctx.arc(0, 0, medR, 0, Math.PI * 2);
      ctx.clip();
      ctx.globalAlpha = 0.90;
      ctx.drawImage(SPR.classBg, pRect[0], pRect[1], pRect[2], pRect[3], -1500, -1500, 3000, 3000);
      // Subtle radial vignette so gold Ascendancy lines pop cleanly over the portrait
      const vig = ctx.createRadialGradient(0, 0, medR * 0.45, 0, 0, medR);
      vig.addColorStop(0, "rgba(6, 10, 16, 0.06)");
      vig.addColorStop(1, "rgba(6, 10, 16, 0.42)");
      ctx.fillStyle = vig;
      ctx.fillRect(-1500, -1500, 3000, 3000);
      ctx.restore();
    } else {
      ctx.beginPath();
      ctx.arc(0, 0, medR, 0, Math.PI * 2);
      ctx.fillStyle = "#101925";
      ctx.fill();
    }

    // 1B. PoE2 BGTreeActive (rotated to class start sector) + ornate BGTree iron-gold outer medallion ring
    if (SPR.groupBg) {
      const actR = groupBgs.BGTreeActive || [0, 0, 2000, 2000];
      const bgR = groupBgs.BGTree || [2000, 0, 2000, 2000];
      const csNode = (TREE.classStartId != null) ? nodeMap.get(TREE.classStartId) : null;
      if (csNode) {
        const angleRad = (Math.PI / 2) + Math.atan2(csNode.y, csNode.x);
        ctx.save();
        ctx.rotate(angleRad);
        ctx.drawImage(SPR.groupBg, actR[0], actR[1], actR[2], actR[3], -2000, -2000, 4000, 4000);
        ctx.restore();
      }
      ctx.drawImage(SPR.groupBg, bgR[0], bgR[1], bgR[2], bgR[3], -2000, -2000, 4000, 4000);
    } else {
      ctx.beginPath();
      ctx.arc(0, 0, 1480, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(212, 168, 79, 0.55)";
      ctx.lineWidth = 28;
      ctx.stroke();
    }

    const strokeEdge = (uId, vId, orb, color, worldWidth) => {
      const n1 = nodeMap.get(uId);
      const n2 = nodeMap.get(vId);
      if (!n1 || !n2) return;
      ctx.beginPath();
      if (orb !== 0 && Math.abs(orb) < radii.length) {
        const r = radii[Math.abs(orb)];
        const dx = n2.x - n1.x;
        const dy = n2.y - n1.y;
        const dist = Math.hypot(dx, dy);
        if (dist > 0.5 && dist < r * 2) {
          const perp = Math.sqrt(Math.max(0, r * r - (dist * dist) / 4)) * (orb > 0 ? 1 : -1);
          const cx = n1.x + dx / 2 + perp * (dy / dist);
          const cy = n1.y + dy / 2 - perp * (dx / dist);
          const a1 = Math.atan2(n1.y - cy, n1.x - cx);
          const a2 = Math.atan2(n2.y - cy, n2.x - cx);
          let diff = a2 - a1;
          while (diff <= -Math.PI) diff += Math.PI * 2;
          while (diff > Math.PI) diff -= Math.PI * 2;
          ctx.arc(cx, cy, r, a1, a1 + diff, diff < 0);
        } else {
          ctx.moveTo(n1.x, n1.y);
          ctx.lineTo(n2.x, n2.y);
        }
      } else {
        ctx.moveTo(n1.x, n1.y);
        ctx.lineTo(n2.x, n2.y);
      }
      ctx.strokeStyle = color;
      ctx.lineWidth = Math.max(worldWidth, 0.85 / cam.zoom);
      ctx.lineCap = "round";
      ctx.stroke();
    };

    // Bridge classStart -> ascStart right at the medallion rim
    if (TREE.classStartId != null && graph.ascStartId != null && nodeMap.has(TREE.classStartId) && nodeMap.has(graph.ascStartId)) {
      strokeEdge(TREE.classStartId, graph.ascStartId, 0, "rgba(242, 207, 126, 0.55)", 16);
    }

    const drawEdgeBatch = (edges, isAscBatch) => {
      const activeMain = [], activeWs1 = [], activeWs2 = [], preview = [];
      edges.forEach(e => {
        const a1 = state.activeSet.has(e[0]);
        const a2 = state.activeSet.has(e[1]);
        const p1 = hoverPathSet.has(e[0]);
        const p2 = hoverPathSet.has(e[1]);
        if (a1 && a2) {
          if (!isAscBatch && (state.ws1Set.has(e[0]) || state.ws1Set.has(e[1]))) activeWs1.push(e);
          else if (!isAscBatch && (state.ws2Set.has(e[0]) || state.ws2Set.has(e[1]))) activeWs2.push(e);
          else activeMain.push(e);
        } else if ((p1 && p2) || (p1 && a2) || (p2 && a1)) {
          preview.push(e);
        } else {
          strokeEdge(e[0], e[1], e[2], isAscBatch ? "rgba(18, 16, 14, 0.72)" : "rgba(150, 142, 122, 0.32)", isAscBatch ? 14 : 9);
          if (isAscBatch) strokeEdge(e[0], e[1], e[2], "rgba(195, 175, 130, 0.35)", 5);
        }
      });

      const dimWs1 = allocMode === 2;
      const dimWs2 = allocMode === 1;

      activeMain.forEach(e => {
        strokeEdge(e[0], e[1], e[2], "rgba(235, 185, 85, 0.36)", isAscBatch ? 30 : 26);
        strokeEdge(e[0], e[1], e[2], "#f2cf7e", isAscBatch ? 14 : 13);
        strokeEdge(e[0], e[1], e[2], "#fff8df", isAscBatch ? 6 : 5);
      });
      activeWs1.forEach(e => {
        strokeEdge(e[0], e[1], e[2], dimWs1 ? "rgba(239, 68, 68, 0.16)" : "rgba(239, 68, 68, 0.44)", 28);
        strokeEdge(e[0], e[1], e[2], dimWs1 ? "rgba(248, 113, 113, 0.42)" : "#f87171", 13);
        if (!dimWs1) strokeEdge(e[0], e[1], e[2], "#fee2e2", 5);
      });
      activeWs2.forEach(e => {
        strokeEdge(e[0], e[1], e[2], dimWs2 ? "rgba(34, 197, 94, 0.16)" : "rgba(34, 197, 94, 0.44)", 28);
        strokeEdge(e[0], e[1], e[2], dimWs2 ? "rgba(74, 222, 128, 0.42)" : "#4ade80", 13);
        if (!dimWs2) strokeEdge(e[0], e[1], e[2], "#dcfce7", 5);
      });
      preview.forEach(e => {
        const pGlow = allocMode === 1 ? "rgba(248, 113, 113, 0.48)" : (allocMode === 2 ? "rgba(74, 222, 128, 0.48)" : "rgba(125, 211, 252, 0.45)");
        const pCore = allocMode === 1 ? "#fca5a5" : (allocMode === 2 ? "#86efac" : "#bae6fd");
        strokeEdge(e[0], e[1], e[2], pGlow, 28);
        strokeEdge(e[0], e[1], e[2], pCore, 12);
      });
    };

    drawEdgeBatch(graph.mainEdges, false);
    drawEdgeBatch(graph.ascEdges, true);
    ctx.restore();

    // Step 2: Project & render authentic PoE2 node icons + ornate frames (NO noisy text boxes!)
    const drawList = graph.nodes.slice().sort((a, b) => {
      const prio = k => (k === 5 || k === 6 ? 4 : k === 3 ? 3 : k === 2 || k === 4 ? 2 : 1);
      const pa = prio(a.kind) + (a.isAsc ? 1 : 0) + (state.activeSet.has(a.id) ? 5 : (hoverPathSet.has(a.id) ? 3 : 0));
      const pb = prio(b.kind) + (b.isAsc ? 1 : 0) + (state.activeSet.has(b.id) ? 5 : (hoverPathSet.has(b.id) ? 3 : 0));
      return pa - pb;
    });

    screenNodes = [];
    drawList.forEach(n => {
      const sx = (n.x - cam.x) * cam.zoom + W / 2;
      const sy = (n.y - cam.y) * cam.zoom + H / 2;
      if (sx < -48 || sx > W + 48 || sy < -48 || sy > H + 48) return;

      const isAct = state.activeSet.has(n.id);
      const isPrev = !isAct && hoverPathSet.has(n.id);
      const isWs1 = !n.isAsc && state.ws1Set.has(n.id);
      const isWs2 = !n.isAsc && state.ws2Set.has(n.id);
      const isMatch = matchSet.has(n.id);
      const isSel = (n.id === selectedNodeId || n.id === hoveredNodeId);
      const locked = isNodeLocked(n, state.activeSet);
      const attrCode = state.attrMap[String(n.id)];

      // True PoE2 world-space node scaling: nodes shrink smoothly as you zoom out (never inflate/overlap!)
      let worldR = 35;
      if (n.isAsc) worldR = (n.kind === 2 || n.kind === 3) ? 58 : (n.kind === 6 ? 40 : 42);
      else if (n.kind === 3) worldR = 72;
      else if (n.kind === 2 || n.kind === 4) worldR = 50;
      else if (n.kind === 5) worldR = 50;
      const r = clamp(worldR * cam.zoom, n.kind >= 2 ? 2.4 : 1.3, 46.0);
      screenNodes.push({ n, sx, sy, r: Math.max(r + 3, 7) });

      // Search & hover/weapon-set rings (scale cleanly with r)
      const haloPad = Math.max(1.5, r * 0.32);
      if (isMatch) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + Math.max(4, haloPad * 1.8), 0, Math.PI * 2);
        ctx.fillStyle = "rgba(250, 204, 21, 0.22)";
        ctx.fill();
        ctx.strokeStyle = "#fde047";
        ctx.lineWidth = Math.max(1.4, r * 0.16);
        ctx.stroke();
      }
      if (isWs1 || isWs2) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + haloPad, 0, Math.PI * 2);
        ctx.strokeStyle = isWs1 ? "rgba(248, 113, 113, 0.85)" : "rgba(74, 222, 128, 0.85)";
        ctx.lineWidth = Math.max(1.0, r * 0.15);
        ctx.stroke();
      }
      if (isSel || isPrev) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + haloPad * 1.35, 0, Math.PI * 2);
        ctx.strokeStyle = isSel ? "#fff6d6" : (allocMode === 1 ? "#fca5a5" : (allocMode === 2 ? "#86efac" : "#7dd3fc"));
        ctx.lineWidth = Math.max(1.2, r * 0.16);
        ctx.stroke();
      }

      // Skip ugly placeholder circle on classStart (BGTree ring handles it cleanly)
      if (n.kind === 5) {
        ctx.beginPath();
        ctx.arc(sx, sy, r * 0.65, 0, Math.PI * 2);
        ctx.fillStyle = "rgba(242, 207, 126, 0.85)";
        ctx.fill();
        ctx.strokeStyle = "#fff8df";
        ctx.lineWidth = 1.6;
        ctx.stroke();
        return;
      }

      const fKey = getFrameKey(n, isAct, isPrev);
      const fRect = frames[fKey];
      const hasFrameSpr = !!(SPR.frame && fRect);
      const hasIconSpr = !!(SPR.skills && n.icRect && !locked && n.kind !== 6);

      // Dark backing disc
      ctx.beginPath();
      ctx.arc(sx, sy, r * 0.94, 0, Math.PI * 2);
      ctx.fillStyle = isAct ? "#1b160c" : "#0b0f17";
      ctx.fill();

      // Draw real PoE2 skill art inside node medallion
      if (hasIconSpr) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(sx, sy, r * 0.88, 0, Math.PI * 2);
        ctx.clip();
        ctx.globalAlpha = isAct ? 1.0 : (isPrev ? 0.92 : 0.52);
        const ir = n.icRect;
        ctx.drawImage(SPR.skills, ir[0], ir[1], ir[2], ir[3], sx - r * 0.92, sy - r * 0.92, r * 1.84, r * 1.84);
        ctx.restore();
      } else if (locked) {
        ctx.fillStyle = "rgba(180, 175, 160, 0.72)";
        ctx.font = "bold " + Math.round(clamp(r * 1.05, 8, 16)) + "px Georgia, serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("?", sx, sy + 0.5);
      }

      // Glowing emerald/cyan crystal inside allocated Jewel Sockets (like PoE2 in-game!)
      if (n.kind === 4 && isAct) {
        ctx.save();
        const grd = ctx.createRadialGradient(sx, sy, 1, sx, sy, r * 0.9);
        grd.addColorStop(0, "#e0f2fe");
        grd.addColorStop(0.45, "#38bdf8");
        grd.addColorStop(1, "rgba(14, 116, 144, 0.1)");
        ctx.beginPath();
        ctx.arc(sx, sy, r * 0.88, 0, Math.PI * 2);
        ctx.fillStyle = grd;
        ctx.fill();
        ctx.restore();
      }

      // Draw real PoE2 gilded ornate frame sprite
      if (hasFrameSpr && n.kind !== 6) {
        const frameScale = n.isAsc ? 2.68 : (n.kind === 3 ? 2.65 : (n.kind === 2 || n.kind === 4 ? 2.55 : 2.38));
        const fw = r * frameScale;
        const fh = fw * (fRect[3] / fRect[2]);
        ctx.save();
        ctx.globalAlpha = isAct || isPrev ? 1.0 : 0.78;
        ctx.drawImage(SPR.frame, fRect[0], fRect[1], fRect[2], fRect[3], sx - fw / 2, sy - fh / 2, fw, fh);
        ctx.restore();
      } else {
        const fill = n.kind === 6 ? "#d4a84f" : (isAct ? "#8c611e" : "#141824");
        const stroke = n.kind === 6 ? "#fff6d6" : (isAct ? "#f2cf7e" : "#6c6454");
        drawNodeShape(ctx, n, sx, sy, r, fill, stroke, isAct ? 2.0 : 1.3);
      }

      // Attribute Choice gemstone badge (Str / Dex / Int)
      if (n.kind === 1 && isAct && attrCode) {
        const bCol = attrCode === "D" ? "#22c55e" : (attrCode === "I" ? "#38bdf8" : "#ef4444");
        if (r >= 5.2) {
          const br = clamp(r * 0.62, 4.2, 9.5);
          ctx.beginPath();
          ctx.arc(sx, sy, br, 0, Math.PI * 2);
          ctx.fillStyle = "rgba(8, 10, 15, 0.92)";
          ctx.fill();
          ctx.lineWidth = 1.5;
          ctx.strokeStyle = bCol;
          ctx.stroke();
          ctx.fillStyle = "#ffffff";
          ctx.font = "bold " + Math.round(clamp(br * 1.4, 7, 11)) + "px sans-serif";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(attrCode, sx, sy + 0.5);
        } else {
          ctx.beginPath();
          ctx.arc(sx, sy, Math.max(1.8, r * 0.85), 0, Math.PI * 2);
          ctx.fillStyle = bCol;
          ctx.fill();
        }
      }
    });

    updateTreeHud();
  }

  function updateNodeInspector(nid) {
    const inspEl = document.getElementById("treeInspector");
    if (!inspEl) return;
    const n = nodeMap.get(nid);
    if (!n) {
      inspEl.style.display = "none";
      return;
    }
    inspEl.style.display = "block";
    const state = getActiveTreeState();
    const { title, stats } = getNodeTextDetails(n, state.attrMap);
    const wsBadge = state.ws1Set.has(n.id)
      ? '<span class="badge" style="border-color:#ef4444;color:#fca5a5;">Weapon Set I</span>'
      : (state.ws2Set.has(n.id)
        ? '<span class="badge" style="border-color:#22c55e;color:#86efac;">Weapon Set II</span>'
        : (state.activeSet.has(n.id) ? '<span class="badge accent">Allocated</span>' : '<span class="badge">Unallocated</span>'));
    const anointSpan = (n.anoint && n.anoint.length)
      ? '<div style="margin-top:4px;font-size:11px;color:#e2c583;"><strong>1.0 Anoint:</strong> ' + n.anoint.map(o => esc(o)).join(" + ") + '</div>'
      : '';
    const reqSpan = (n.req && n.req.length)
      ? '<div style="margin-top:3px;font-size:11px;color:#f08a65;"><strong>Hidden until allocated:</strong> ' + n.req.map(r => esc(r.name || r.id)).join(", ") + '</div>'
      : '';
    inspEl.innerHTML =
      '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;align-items:center;">' +
        '<div><strong style="color:var(--primary-bright);">' + esc(title) + '</strong> <span style="font-size:11px;color:var(--muted-foreground);">(' + esc(getNodeKindLabel(n)) + ')</span></div>' +
        wsBadge +
      '</div>' +
      (stats.length ? '<div style="margin-top:4px;color:#b8d0fa;font-size:11.5px;">' + stats.map(s => esc(s)).join(" &bull; ") + '</div>' : '') +
      anointSpan + reqSpan;
  }

  function extractPickGem(rawPick) {
    const s = String(rawPick || "").trim();
    let after = s;
    if (s.includes("->")) after = s.split("->").slice(1).join("->").trim();
    else if (s.includes("\\u2192")) after = s.split("\\u2192").slice(1).join(" ").trim();
    return after.replace(/\\s*\\([^)]*\\)\\s*/g, " ").trim();
  }

  function renderGemArtHtml(rawGem, gm) {
    const clr = "c-" + ((gm && gm.color) || "hyb");
    const url = (gm && gm.iconUrl) || "";
    if (url) {
      return '<span class="gem-art-wrap ' + clr + '">' +
        '<img class="gem-art-img" src="' + esc(url) + '" alt="' + esc(rawGem) + '">' +
        '<span class="sock-dot ' + clr + '" style="display:none;"></span>' +
      '</span>';
    }
    return '<span class="gem-art-wrap ' + clr + '"><span class="sock-dot ' + clr + '"></span></span>';
  }

  function updateGemDetail(rawGem) {
    const boxes = [document.getElementById("gemDetailBox"), document.getElementById("lvlGemDetailBox")].filter(Boolean);
    if (!boxes.length) return;
    let htmlOut = '<span style="color:var(--muted-foreground);">Click or hover any gem socket above to inspect its PoE2 skill art, Spirit/Mana cost, tags, and Patch 1.0 description.</span>';
    if (rawGem) {
      const gm = GEM_META[rawGem] || {};
      const pills = [
        gm.type ? '<span class="badge">' + esc(gm.type) + '</span>' : '',
        gm.lineage ? '<span class="badge" style="border-color:#b57bff;color:#d3a6ff;">Lineage Drop</span>' : (gm.tier > 0 && gm.type === "Support" ? '<span class="badge">Uncut Support T' + gm.tier + '</span>' : ''),
        gm.spirit ? '<span class="badge accent">' + gm.spirit + ' Spirit</span>' : '',
        gm.mana ? '<span class="badge">' + Math.round(gm.mana) + ' Mana</span>' : '',
        gm.tags ? '<span class="badge">' + esc(gm.tags) + '</span>' : '',
        gm.preview ? '<span class="badge accent">Launch 1.0 Reveal</span>' : '',
      ].filter(Boolean).join(" ");
      const artBox = '<div class="gem-detail-art">' +
        (gm.iconUrl
          ? '<img class="gem-art-img" src="' + esc(gm.iconUrl) + '" alt="' + esc(rawGem) + '">'
          : '<span class="sock-dot c-' + (gm.color || "hyb") + '"></span>') +
      '</div>';
      htmlOut =
        artBox +
        '<div style="flex:1 1 auto;">' +
          '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;align-items:center;">' +
            '<strong style="font-family:var(--font-display);font-size:14px;color:var(--primary-bright);">' + esc(rawGem) + (gm.matched && gm.matched !== rawGem ? ' <span style="font-family:var(--font-sans);font-size:11px;font-weight:400;color:var(--muted-foreground);">(' + esc(gm.matched) + ')</span>' : '') + '</strong>' +
            '<div style="display:flex;flex-wrap:wrap;gap:4px;">' + pills + '</div>' +
          '</div>' +
          (gm.desc ? '<div style="margin-top:5px;color:#c9c2b2;line-height:1.45;">' + esc(gm.desc) + '</div>' : '') +
        '</div>';
    }
    boxes.forEach(b => { b.innerHTML = htmlOut; });
  }

  function wireTreeEvents() {
    const canvas = document.getElementById("treeCanvas");
    const tipEl = document.getElementById("treeTooltip");
    const wrapEl = document.getElementById("treeCanvasWrap");
    if (!canvas) return;

    const hitTest = (clientX, clientY) => {
      const rect = canvas.getBoundingClientRect();
      const x = clientX - rect.left;
      const y = clientY - rect.top;
      let best = null, bestD = Infinity;
      for (let i = screenNodes.length - 1; i >= 0; i--) {
        const sn = screenNodes[i];
        const d = Math.hypot(sn.sx - x, sn.sy - y);
        if (d <= sn.r && d < bestD) { best = sn.n; bestD = d; }
      }
      return { node: best, x, y };
    };

    const toggleNodeAllocation = (node, forceRefund) => {
      if (!node || node.kind === 5 || node.kind === 6) return;
      const state = getActiveTreeState();
      if (isNodeLocked(node, state.activeSet)) {
        showToast("Requires prerequisite node first");
        return;
      }
      if (state.activeSet.has(node.id)) {
        if (!forceRefund && node.kind === 1) {
          const ct = ensureCustomTree();
          const cur = ct.attrMap[String(node.id)] || "D";
          const next = cur === "S" ? "D" : (cur === "D" ? "I" : "S");
          ct.attrMap[String(node.id)] = next;
          showToast("Attribute -> " + (next === "D" ? "Dexterity" : (next === "I" ? "Intelligence" : "Strength")));
        } else if (canRefundNode(node.id, state)) {
          const ct = ensureCustomTree();
          if (node.isAsc) {
            ct.ascSet.delete(node.id);
          } else {
            ct.mainSet.delete(node.id);
            ct.ws1Set.delete(node.id);
            ct.ws2Set.delete(node.id);
            delete ct.attrMap[String(node.id)];
          }
        } else {
          showToast("Refund outer connected nodes first");
        }
      } else if (!forceRefund) {
        const path = findShortestTreePath(node.id, state);
        if (path.length) {
          const ct = ensureCustomTree();
          path.forEach(pid => {
            const pn = nodeMap.get(pid);
            if (!pn) return;
            if (pn.isAsc) {
              ct.ascSet.add(pid);
            } else {
              ct.mainSet.add(pid);
              if (allocMode === 1) { ct.ws1Set.add(pid); ct.ws2Set.delete(pid); }
              else if (allocMode === 2) { ct.ws2Set.add(pid); ct.ws1Set.delete(pid); }
              if (pn.kind === 1 && !ct.attrMap[String(pid)]) ct.attrMap[String(pid)] = "D";
            }
          });
        }
      }
      hoverPathIds = [];
      selectNode(node);
    };
    const selectNode = node => {
      selectedNodeId = node.id;
      drawTree();
      updateNodeInspector(node.id);
    };
    const showNodeTip = (node, x, y) => {
      if (!tipEl) return;
      tipEl.innerHTML = formatPoE2TooltipHtml(node, getActiveTreeState(), hoverPathIds);
      const W = canvas.clientWidth || 760;
      const H = canvas.clientHeight || 540;
      tipEl.style.display = "block";
      const tw = tipEl.offsetWidth || 260;
      const th = tipEl.offsetHeight || 110;
      tipEl.style.left = clamp(x + 16, 8, Math.max(8, W - tw - 8)) + "px";
      tipEl.style.top = clamp(y + 14, 8, Math.max(8, H - th - 8)) + "px";
    };
    document.getElementById("btnTreeEdit")?.addEventListener("click", () => {
      treeEditing = !treeEditing;
      renderStage(false);
    });

    let drag = { active: false, moved: false, btn: 0, sx: 0, sy: 0, cx: 0, cy: 0 };
    canvas.addEventListener("pointerdown", e => {
      if (e.button === 2) return;
      drag = { active: true, moved: false, btn: e.button, sx: e.clientX, sy: e.clientY, cx: cam.x, cy: cam.y };
      canvas.classList.add("dragging");
      try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
    });
    canvas.addEventListener("contextmenu", e => {
      e.preventDefault();
      const { node } = hitTest(e.clientX, e.clientY);
      // In edit mode a right-click removes the passive; Alt+right-click still asks about it.
      if (node && treeEditing && !e.altKey) toggleNodeAllocation(node, true);
      else if (node) openAsk(passiveSubject(node), e.clientX, e.clientY);
    });
    canvas.addEventListener("pointermove", e => {
      if (drag.active) {
        const dx = e.clientX - drag.sx;
        const dy = e.clientY - drag.sy;
        if (Math.abs(dx) + Math.abs(dy) > 4) drag.moved = true;
        cam.x = drag.cx - dx / cam.zoom;
        cam.y = drag.cy - dy / cam.zoom;
        if (tipEl) tipEl.style.display = "none";
        drawTree();
        return;
      }
      const { node, x, y } = hitTest(e.clientX, e.clientY);
      const nextHover = node ? node.id : null;
      canvas.classList.toggle("clickable", !!node);
      if (nextHover !== hoveredNodeId) {
        hoveredNodeId = nextHover;
        const st = getActiveTreeState();
        hoverPathIds = (treeEditing && node && !st.activeSet.has(node.id))
          ? findShortestTreePath(node.id, st)
          : [];
        drawTree();
      }
      if (node && tipEl) {
        showNodeTip(node, x, y);
      } else if (tipEl) {
        tipEl.style.display = "none";
      }
    });
    const endDrag = e => {
      if (drag.active && !drag.moved) {
        const { node, x, y } = hitTest(e.clientX, e.clientY);
        if (node && (askMode || e.altKey)) {
          openAsk(passiveSubject(node), e.clientX, e.clientY);  // asking never changes the tree
        } else if (node && treeEditing) {
          toggleNodeAllocation(node, false);
        } else if (node) {
          selectNode(node);
          showNodeTip(node, x, y);
        } else {
          selectedNodeId = null;
          drawTree();
          updateNodeInspector(null);
        }
        document.querySelectorAll(".notable-pill").forEach(p => {
          p.classList.toggle("selected", Number(p.getAttribute("data-nid")) === selectedNodeId);
        });
      }
      drag.active = false;
      canvas.classList.remove("dragging");
    };
    canvas.addEventListener("pointerup", endDrag);
    canvas.addEventListener("pointerleave", e => {
      drag.active = false;
      if (e.pointerType === "touch") return; // lifting the finger must not close what it just opened
      hoveredNodeId = null;
      hoverPathIds = [];
      canvas.classList.remove("dragging");
      canvas.classList.remove("clickable");
      if (tipEl) tipEl.style.display = "none";
      drawTree();
    });
    canvas.addEventListener("wheel", e => {
      e.preventDefault();
      closeAsk();  // zooming the tree moves the passive the menu points at
      const rect = canvas.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const W = canvas.clientWidth || 760;
      const H = canvas.clientHeight || 540;
      const wxBefore = (mx - W / 2) / cam.zoom + cam.x;
      const wyBefore = (my - H / 2) / cam.zoom + cam.y;
      const factor = e.deltaY < 0 ? 1.18 : 0.85;
      cam.zoom = clamp(cam.zoom * factor, 0.05, 1.35);
      cam.x = wxBefore - (mx - W / 2) / cam.zoom;
      cam.y = wyBefore - (my - H / 2) / cam.zoom;
      drawTree();
    }, { passive: false });
    canvas.addEventListener("dblclick", e => {
      const { node } = hitTest(e.clientX, e.clientY);
      if (node) { cam.x = node.x; cam.y = node.y; }
      cam.zoom = clamp(cam.zoom * 1.35, 0.05, 1.35);
      drawTree();
    });

    const zoomAt = mult => { cam.zoom = clamp(cam.zoom * mult, 0.05, 1.35); drawTree(); };
    document.getElementById("btnTreeZoomIn")?.addEventListener("click", () => zoomAt(1.25));
    document.getElementById("btnTreeZoomOut")?.addEventListener("click", () => zoomAt(0.8));
    document.getElementById("btnTreeFit")?.addEventListener("click", () => { fitTreeCamera(); drawTree(); });
    document.getElementById("btnTreeResetCustom")?.addEventListener("click", () => {
      delete customTrees[treeCustomKey()];
      hoverPathIds = [];
      drawTree();
      updateNodeInspector(selectedNodeId);
      showToast("Reset tree to guide route");
    });
    const setFullscreen = on => {
      treeFullscreen = !!on;
      if (wrapEl) wrapEl.classList.toggle("is-fullscreen", treeFullscreen);
      const fsBtn = document.getElementById("btnTreeFullscreen");
      if (fsBtn) fsBtn.textContent = treeFullscreen ? "Exit Fullscreen (Esc)" : "Fullscreen";
      setTimeout(() => { drawTree(); }, 20);
    };
    document.getElementById("btnTreeFullscreen")?.addEventListener("click", () => setFullscreen(!treeFullscreen));
    if (!window._poe2TreeEscBound) {
      window._poe2TreeEscBound = true;
      window.addEventListener("keydown", ev => {
        if (ev.key === "Escape" && treeFullscreen) {
          const w = document.getElementById("treeCanvasWrap");
          if (w) w.classList.remove("is-fullscreen");
          treeFullscreen = false;
          const b = document.getElementById("btnTreeFullscreen");
          if (b) b.textContent = "Fullscreen";
          drawTree();
        }
      });
    }

    document.querySelectorAll("[data-alloc-mode]").forEach(btn => {
      btn.addEventListener("click", () => {
        allocMode = Number(btn.getAttribute("data-alloc-mode")) || 0;
        hoverPathIds = [];
        document.querySelectorAll("[data-alloc-mode]").forEach(b => b.classList.toggle("active", Number(b.getAttribute("data-alloc-mode")) === allocMode));
        drawTree();
      });
    });
    document.querySelectorAll("[data-focus-asc]").forEach(btn => {
      btn.addEventListener("click", () => {
        const ak = btn.getAttribute("data-focus-asc") || "";
        if (ak && TREE.ascendancies && TREE.ascendancies[ak]) activeAscOverride = ak;
        buildActiveGraph();
        focusAscendancyCamera();
        drawTree();
      });
    });

    const slider = document.getElementById("treeStepSlider");
    const stepLbl = document.getElementById("treeStepLbl");
    const setStep = val => {
      delete customTrees[treeCustomKey()];
      const state = getActiveTreeState();
      treeStep = clamp(Number(val), 0, state.maxStep);
      if (slider) slider.value = String(treeStep);
      const lastId = treeStep > 0 ? state.paidOrder[treeStep - 1] : state.freeStartId;
      const lastNode = lastId ? nodeMap.get(lastId) : null;
      const stepName = treeStep > 0
        ? (lastNode ? getNodeTextDetails(lastNode, state.attrMap).title : "Point " + treeStep)
        : "Start";
      if (stepLbl) stepLbl.textContent = "Step " + treeStep + " / " + state.maxStep + ": " + stepName;
      drawTree();
      if (lastNode) updateNodeInspector(lastNode.id);
    };
    slider?.addEventListener("input", () => setStep(slider.value));
    document.getElementById("btnStepPrev")?.addEventListener("click", () => setStep(getActiveTreeState().curStep - 1));
    document.getElementById("btnStepNext")?.addEventListener("click", () => setStep(getActiveTreeState().curStep + 1));
    document.getElementById("btnStepAll")?.addEventListener("click", () => setStep(getActiveTreeState().maxStep));

    const searchInput = document.getElementById("treeSearchInput");
    searchInput?.addEventListener("input", () => {
      treeSearch = searchInput.value;
      drawTree();
    });

    document.querySelectorAll(".notable-pill").forEach(btn => {
      btn.addEventListener("click", () => {
        const nid = Number(btn.getAttribute("data-nid"));
        const asc = btn.getAttribute("data-asc") || "";
        selectedNodeId = nid;
        if (asc && TREE.ascendancies && TREE.ascendancies[asc] && getDisplayedAscName() !== asc) {
          activeAscOverride = asc;
        }
        buildActiveGraph();
        const n = nodeMap.get(nid);
        if (n) {
          cam.x = n.x;
          cam.y = n.y;
          cam.zoom = Math.max(cam.zoom, asc ? 0.28 : 0.24);
        }
        drawTree();
        updateNodeInspector(nid);
        document.querySelectorAll(".notable-pill").forEach(p => {
          p.classList.toggle("selected", Number(p.getAttribute("data-nid")) === selectedNodeId);
        });
      });
    });
  }

  const hoverTipEl = document.getElementById("poe2HoverTip");
  let hoverRegistry = {};

  function positionHoverTip(ev) {
    if (!hoverTipEl || hoverTipEl.style.display === "none") return;
    const pad = 14;
    const tw = hoverTipEl.offsetWidth || 315;
    const th = hoverTipEl.offsetHeight || 180;
    const vw = window.innerWidth || 1200;
    const vh = window.innerHeight || 800;
    let lx = ev.clientX + pad;
    let ty = ev.clientY + pad;
    if (lx + tw + 8 > vw) lx = Math.max(8, ev.clientX - tw - pad);
    if (ty + th + 8 > vh) ty = Math.max(8, vh - th - 8);
    hoverTipEl.style.left = lx + "px";
    hoverTipEl.style.top = ty + "px";
  }

  function showHoverTip(htmlOut, themeCls, ev) {
    if (!hoverTipEl || !htmlOut) return;
    hoverTipEl.className = "poe-tip " + (themeCls || "r-rare");
    hoverTipEl.innerHTML = htmlOut;
    hoverTipEl.style.display = "block";
    if (ev) positionHoverTip(ev);
  }

  function hideHoverTip() {
    if (hoverTipEl) hoverTipEl.style.display = "none";
  }

  function lookupItemMeta(name) {
    const raw = String(name || "").trim();
    if (!raw) return null;
    const low = raw.toLowerCase();
    if (ITEM_META[low]) return ITEM_META[low];
    const clean = raw.replace(/\\s*\\([^)]*\\)\\s*/g, " ").trim();
    if (ITEM_META[clean.toLowerCase()]) return ITEM_META[clean.toLowerCase()];
    const mRing = clean.match(/^([A-Za-z]+)\\s*[/+]\\s*([A-Za-z]+)\\s+(Ring|Amulet|Belt|Charm|Flask)$/i);
    if (mRing) {
      const c1 = (mRing[1] + " " + mRing[3]).toLowerCase();
      if (ITEM_META[c1]) return ITEM_META[c1];
      const c2 = (mRing[2] + " " + mRing[3]).toLowerCase();
      if (ITEM_META[c2]) return ITEM_META[c2];
    }
    const parts = clean.split(/\\s*(?:->|\\bOR\\b|\\/|\\+)\\s*/i);
    for (let i = 0; i < parts.length; i++) {
      const p = parts[i].trim().toLowerCase();
      if (p && ITEM_META[p]) return ITEM_META[p];
    }
    return null;
  }

  // The item classes a recommendation names, by base ("Antler Focus (Lv 10), if you stop dual wielding") or just by kind ("any Focus").
  const ITEM_CLASSES = new Set(Object.values(ITEM_META).map(m => m && m.itemClass).filter(Boolean));
  function classesNamedIn(text) {
    const byBase = [];
    for (const part of String(text || "").split(/\\s*(?:\\u2192|->|[,;/([+\\u00d7]|\\bor\\b|\\bonly\\b|\\bx\\d)\\s*/i)) {
      const hit = ITEM_META[part.trim().toLowerCase()];
      if (hit && hit.itemClass) byBase.push(hit.itemClass);
    }
    const words = " " + String(text || "").toLowerCase().replace(/[^a-z0-9]+/g, " ") + " ";
    return byBase.length ? byBase : [...ITEM_CLASSES].filter(c => words.includes(" " + c.toLowerCase() + " "));
  }

  function buildItemTipHtml(item) {
    if (!item) return "";
    const eq = item.eq || null;
    const gp = item.gp || null;
    const meta = item.meta || null;
    const baseMeta = item.baseMeta || null;
    const rarity = item.rarity || "rare";
    const titleName = item.displayName || item.baseName || item.slotLabel;
    const subBase = (item.baseName && item.baseName.toLowerCase() !== titleName.toLowerCase())
      ? item.baseName
      : (meta && meta.baseType && meta.baseType.toLowerCase() !== titleName.toLowerCase() ? meta.baseType : "");

    const headHtml =
      '<div class="poe-tip-head">' +
        '<div class="poe-tip-name">' + esc(titleName) + '</div>' +
        (subBase ? '<div class="poe-tip-base">' + esc(subBase) + '</div>' : '') +
      '</div>';

    const blocks = [];
    const clsBits = [];
    const iClass = (meta && meta.itemClass) || (baseMeta && baseMeta.itemClass) || item.slotLabel;
    if (iClass) clsBits.push(iClass);
    const reqLvl = (eq && eq.req) || (meta && meta.reqLevel) || (baseMeta && baseMeta.reqLevel) || 0;
    if (reqLvl) clsBits.push("Req Lv " + reqLvl);
    const rStr = (meta && meta.reqStr) || (baseMeta && baseMeta.reqStr) || 0;
    const rDex = (meta && meta.reqDex) || (baseMeta && baseMeta.reqDex) || 0;
    const rInt = (meta && meta.reqInt) || (baseMeta && baseMeta.reqInt) || 0;
    const reqAttrs = [];
    if (rStr) reqAttrs.push(rStr + " Str");
    if (rDex) reqAttrs.push(rDex + " Dex");
    if (rInt) reqAttrs.push(rInt + " Int");
    if (reqAttrs.length) clsBits.push(reqAttrs.join(", "));
    if (clsBits.length) blocks.push('<div class="poe-tip-meta">' + esc(clsBits.join(" • ")) + '</div>');

    if (eq && eq.defs && eq.defs.length) {
      blocks.push('<div class="poe-tip-meta" style="color:#efe6d4;font-weight:600;">' + eq.defs.map(d => esc(d)).join(" &bull; ") + '</div>');
    }
    const bStats = (baseMeta && baseMeta.baseStats && baseMeta.baseStats.length)
      ? baseMeta.baseStats
      : ((meta && meta.baseStats && meta.baseStats.length) ? meta.baseStats : []);
    if (bStats.length) {
      blocks.push(bStats.map(s => '<div class="poe-tip-meta">' + esc(s) + '</div>').join(""));
    }
    if (eq) {
      const subBits = [];
      if (eq.ilvl) subBits.push("iLvl " + eq.ilvl);
      if (eq.q) subBits.push("Quality +" + eq.q + "%");
      if (eq.runes && eq.runes.length) subBits.push("Socketed: " + eq.runes.join(", "));
      if (subBits.length) blocks.push('<div class="poe-tip-meta">' + esc(subBits.join(" • ")) + '</div>');
    }

    if (eq && eq.rmods && eq.rmods.length) {
      blocks.push('<div class="poe-tip-sep"></div>');
      eq.rmods.forEach(m => blocks.push('<div class="poe-tip-rune">' + esc(m) + '</div>'));
    }

    const impLines = (eq && eq.imp && eq.imp.length)
      ? eq.imp
      : ((meta && meta.implicit) ? [meta.implicit] : ((baseMeta && baseMeta.implicit) ? [baseMeta.implicit] : []));
    if (impLines.length) {
      blocks.push('<div class="poe-tip-sep"></div>');
      impLines.forEach(m => blocks.push('<div class="poe-tip-imp">' + esc(m) + '</div>'));
    }

    const modLines = (eq && eq.mods && eq.mods.length)
      ? eq.mods
      : ((meta && meta.mods && meta.mods.length) ? meta.mods : []);
    if (modLines.length) {
      blocks.push('<div class="poe-tip-sep"></div>');
      modLines.forEach(m => blocks.push('<div class="poe-tip-mod">' + esc(m) + '</div>'));
    }

    if (eq && eq.cor) {
      blocks.push('<div class="poe-tip-meta" style="color:#e05252;font-weight:700;">Corrupted</div>');
    }

    if (gp && ((gp.priority_stats && gp.priority_stats.length) || (gp.rune_or_soul_core && gp.rune_or_soul_core !== "-"))) {
      const lookItems = (gp.priority_stats || []).map(s => '<div class="poe-tip-look-li">&bull; ' + esc(s) + '</div>').join("");
      const runeLine = (gp.rune_or_soul_core && gp.rune_or_soul_core !== "-")
        ? '<div class="poe-tip-look-li" style="color:#f2cf7e;margin-top:3px;"><strong>Socket / Anoint:</strong> ' + esc(gp.rune_or_soul_core) + '</div>'
        : '';
      const altLine = (gp.unique_option && (!eq || eq.n.toLowerCase() !== gp.unique_option.toLowerCase()))
        ? '<div class="poe-tip-look-li" style="color:#f59c4d;margin-top:2px;"><strong>Unique Option:</strong> ' + esc(gp.unique_option) + '</div>'
        : '';
      blocks.push(
        '<div class="poe-tip-look">' +
          '<div class="poe-tip-look-h">Build Target &bull; ' + esc(gp.slot) + (item.priority ? ' (Priority #' + item.priority + ')' : '') + '</div>' +
          lookItems + altLine + runeLine +
        '</div>'
      );
    }

    if (buildPoE2TradeUrl(item)) {
      const search = (eq && eq.trade) || {};
      const budget = search.weights && Number(search.max);
      blocks.push('<div class="poe-tip-trade-hint">&#9878; ' + (budget
        ? "Click for the best on PoE2 Trade for up to " + budget + " Exalted. Other bases are fine too"
        : "Click for the best matches on PoE2 Trade") + ' (log in there first)</div>');
    }
    return headHtml + '<div class="poe-tip-body">' + blocks.join("") + '</div>';
  }

  // Guides come from share codes, so an author's link is only used when it opens a search on the official trade site.
  function safeTradeUrl(raw) {
    let url;
    try { url = new URL(String(raw || "")); } catch (err) { return ""; }
    const host = url.hostname === "www.pathofexile.com" || url.hostname === "pathofexile.com";
    const ok = url.protocol === "https:" && host && !url.port && !url.username && !url.password && url.pathname.startsWith("/trade2/search/");
    return ok ? url.href : "";
  }

  // The highest level requirement the stage's character can meet, or 0 when the guide does not say.
  function stageLevel(stage) {
    const live = Number((((stage || {}).live_stats || {}).character || {}).level || 0);
    if (live > 0) return live;
    const stored = Math.max(0, ...Object.values(stage.trade_searches || {}).map(s => Number((s || {}).lvl) || 0));
    if (stored > 0) return stored;
    const named = (String(stage.level_range || "").match(/\\d+/g) || []).map(Number).filter(n => n <= 100);
    return Math.max(0, ...named);
  }

  // The price cap of the stage's stored searches, so a link built here keeps the same budget.
  function stagePriceCap(stage) {
    const caps = Object.values((stage || {}).trade_searches || {}).map(s => Number((s || {}).max) || 0).filter(n => n > 0);
    if (caps.length) return Math.max(...caps);
    return ({ campaign_early: 5, campaign_late: 10, early_maps: 50, endgame: 400 })[String((stage || {}).stage_type || "")] || 0;
  }

  // Publishing measures what each stat is worth on this build and stores one search per item in trade_searches.
  // Guides without them can only be searched by name or item type.
  function buildPoE2TradeUrl(item) {
    if (!item || DATA.selfFound) return "";
    const own = safeTradeUrl(item.gp && item.gp.trade_url);
    if (own) return own;
    if (item.otherKind) return ""; // nothing was measured for it, and a search by type alone finds poor items
    const baseUrl = "https://www.pathofexile.com/trade2/search/poe2/" + encodeURIComponent(DATA.tradeLeague);
    const lvl = stageLevel(DATA.stages[activeIdx] || {});
    const price = stagePriceCap(DATA.stages[activeIdx] || {});
    const cap = { ...(lvl > 0 && lvl < 100 ? { lvl } : {}), ...(price > 0 ? { max: price } : {}) };
    const link = s => baseUrl + "?q=" + encodeURIComponent(JSON.stringify(tradeQuery({ ...cap, ...s })));

    const wanted = (item.gp && item.gp.unique_option) || "";
    const measured = item.eq && item.eq.trade;
    // The priority list can name a unique the build does not wear yet. Search that, not the worn item.
    if (measured && (!wanted || item.rarity !== "unique" || item.eq.r === "unique")) return link(measured);

    const uniqueName = (item.rarity === "unique") ? ((item.eq && item.eq.r === "unique" && item.eq.n) || wanted || item.displayName || "") : "";
    if (uniqueName) {
      // Older guides list alternatives in one field, such as "Snakebite / Darkray Vectors (budget)".
      return link({ name: ITEM_META[uniqueName.toLowerCase()] ? uniqueName : uniqueName.split(/[,/(]/)[0].trim() });
    }
    const slotTxt = String(item.slotLabel || (item.gp && item.gp.slot) || item.key || "").toLowerCase();
    const cats = [["helm", "armour.helmet"], ["body", "armour.chest"], ["chest", "armour.chest"], ["glove", "armour.gloves"],
      ["boot", "armour.boots"], ["amulet", "accessory.amulet"], ["ring", "accessory.ring"], ["belt", "accessory.belt"]];
    const cat = cats.find(c => slotTxt.includes(c[0]));
    const s = {};
    if (cat) s.category = cat[1];
    else if (ITEM_META[String(item.baseName || "").toLowerCase()]) s.type = item.baseName;
    else s.category = slotTxt.includes("jewel") ? "jewel" : "weapon";
    return link(s);
  }

  // The last stage's links chase the guide's own items. Every earlier stage's links are open to other bases.
  function tradeNote(stage) {
    if (DATA.selfFound) return "Self-found gear. Use these stats to compare drops and crafts.";
    const searches = Object.values(stage.trade_searches || {}).filter(s => s && s.weights);
    if (!searches.length) return "Trade links need you logged in to pathofexile.com";
    const budget = Math.max(0, ...searches.map(s => Number(s.max) || 0));
    return (budget
      ? "The bases named here are the goal, not a must. Trade links show the best items of any base for up to " + budget + " Exalted each. Change the price there to fit your budget."
      : "Trade links look for the guide\'s own items, best first and at any price.")
      + " Log in to pathofexile.com first.";
  }

  // Expand a stored search (see trade_search.py) into the trade site's own format.
  function tradeQuery(s) {
    const atLeast = o => Object.fromEntries(Object.entries(o).map(([k, v]) => [k, { min: v }]));
    const query = { status: { option: "securable" }, filters: {}, stats: [] };
    if (s.name) query.name = s.name;
    if (s.type) query.type = s.type;
    const kind = s.name ? {} : { rarity: { option: "nonunique" } };
    if (s.category) kind.category = { option: s.category };
    query.filters.type_filters = { filters: kind };
    if (s.lvl) query.filters.req_filters = { filters: { lvl: { max: s.lvl } } };
    if (s.max) query.filters.trade_filters = { filters: { price: { max: s.max } } };
    if (s.equipment) query.filters.equipment_filters = { filters: atLeast(s.equipment) };
    if (s.weights) {
      query.stats.push({ type: "weight", value: { min: s.min }, filters: s.weights.split(" ").map(w => {
        const [id, weight] = w.split(":");
        return { id: id[0] === "i" ? "implicit.stat_" + id.slice(1) : "explicit.stat_" + id, value: { weight: Number(weight) } };
      }) });
    }
    const needed = Object.entries(s.stats || {});
    if (needed.length) query.stats.push({ type: "and", filters: needed.map(([id, min]) => ({ id, value: { min } })) });
    return { query, sort: s.weights ? { "statgroup.0": "desc" } : { price: "asc" } };
  }

  function detectSkillWeaponSet(sk) {
    const raw = String((sk && sk.weapon_set) || "").trim().toLowerCase();
    if (raw === "1" || raw === "set 1" || raw === "set1" || raw === "ws1") return 1;
    if (raw === "2" || raw === "set 2" || raw === "set2" || raw === "ws2") return 2;
    if (raw === "both" || raw === "all") return 0;
    const blob = (String((sk && sk.label) || "") + " " + String((sk && sk.notes) || "")).toLowerCase();
    const has1 = /\\bset\\s*1\\b|weapon\\s*set\\s*1/.test(blob);
    const has2 = /\\bset\\s*2\\b|weapon\\s*set\\s*2/.test(blob);
    if (has1 && !has2) return 1;
    if (has2 && !has1) return 2;
    return 0;
  }

  function renderHowToPlayHtml(st) {
    const htp = (DATA.howToPlay && (DATA.howToPlay.mapping || DATA.howToPlay.bossing)) ? DATA.howToPlay : null;
    let mapSteps = (htp && Array.isArray(htp.mapping)) ? htp.mapping : [];
    let bossSteps = (htp && Array.isArray(htp.bossing)) ? htp.bossing : [];
    const tips = (htp && Array.isArray(htp.tips)) ? htp.tips : [];

    // Smart auto-fallback if a guide did not explicitly author `how_to_play`
    // Rule: NEVER waste a rotation step on persistent Spirit auras; surface active 0-Spirit upkeep/enabler buffs FIRST!
    if (!mapSteps.length && !bossSteps.length) {
      const sks = st.skills || [];
      const isPersistentAura = (s) => {
        if (s.role === "Aura" || Number(s.spirit_cost || 0) > 0) return true;
        const g0 = (s.gems || [])[0] || "";
        const gm = GEM_META[g0] || {};
        return Number(gm.spirit || 0) > 0;
      };
      const isActiveUpkeepBuff = (s) => {
        if (isPersistentAura(s)) return false;
        const g0 = (s.gems || [])[0] || "";
        const gm = GEM_META[g0] || {};
        const tags = String(gm.tags || "").toLowerCase();
        const desc = String(gm.desc || "").toLowerCase();
        const hasDurSup = (s.gems || []).slice(1).some(g => /duration|persistence/i.test(String(g)));
        return (
          (gm.type === "Buff" && !gm.spirit)
          || (tags.includes("buff") && tags.includes("duration"))
          || (hasDurSup && (tags.includes("buff") || /gain |always inflict|while active|offering|warcry|stealth/.test(desc)))
        );
      };
      const upkeepBuffs = sks.filter(isActiveUpkeepBuff);
      const clears = sks.filter(s => !isPersistentAura(s) && !isActiveUpkeepBuff(s) && (s.role === "Clear" || detectSkillWeaponSet(s) === 1));
      const mains = sks.filter(s => !isPersistentAura(s) && !isActiveUpkeepBuff(s) && (s.role === "Main" || s.role === "Boss" || detectSkillWeaponSet(s) === 2));
      const utils = sks.filter(s => !isPersistentAura(s) && !isActiveUpkeepBuff(s) && s.role === "Utility");

      upkeepBuffs.forEach(b => {
        const ws = detectSkillWeaponSet(b);
        mapSteps.push({
          skill: b.gems[0],
          weapon_set: ws === 1 ? "Set 1" : (ws === 2 ? "Set 2" : "Both"),
          detail: b.notes || ("Keep " + b.gems[0] + " active while mapping to sustain your clear enabler buff.")
        });
      });
      if (clears.length) {
        mapSteps.push({ skill: clears[0].gems[0], weapon_set: "Set 1", detail: clears[0].notes || ("Spam " + clears[0].gems[0] + " to clear packs fast.") });
      } else if (mains.length) {
        mapSteps.push({ skill: mains[0].gems[0], weapon_set: "Set 1", detail: mains[0].notes || ("Clear packs with " + mains[0].gems[0] + ".") });
      }
      upkeepBuffs.slice(0, 1).forEach(b => {
        const ws = detectSkillWeaponSet(b);
        bossSteps.push({ skill: b.gems[0], weapon_set: ws === 1 ? "Set 1" : (ws === 2 ? "Set 2" : "Both"), detail: b.notes || ("Refresh " + b.gems[0] + " before your boss burst window.") });
      });
      utils.slice(0, 2).forEach(u => {
        const ws = detectSkillWeaponSet(u);
        bossSteps.push({ skill: u.gems[0], weapon_set: ws === 1 ? "Set 1" : (ws === 2 ? "Set 2" : "Both"), detail: u.notes || ("Apply " + u.gems[0] + " before burst window.") });
      });
      if (mains.length) {
        bossSteps.push({ skill: mains[0].gems[0], weapon_set: detectSkillWeaponSet(mains[0]) === 2 ? "Set 2" : "Set 1", detail: mains[0].notes || ("Execute boss damage with " + mains[0].gems[0] + ".") });
      }
    }
    // A step can be limited to some stages (by id or label). Show only what the open stage has.
    const inStage = (step) => {
      const scope = [].concat((step && (step.stages || step.stage)) || []).map(s => String(s).trim().toLowerCase());
      return !scope.length || scope.includes(String(st.stage_id || "").toLowerCase()) || scope.includes(String(st.label || "").toLowerCase());
    };
    mapSteps = mapSteps.filter(inStage);
    bossSteps = bossSteps.filter(inStage);
    if (!mapSteps.length && !bossSteps.length) return "";

    // Weapon set labels only help when the build really swaps.
    const setOf = (step) => { const m = /[12]/.exec(String((step && step.weapon_set) || "")); return m ? m[0] : ""; };
    const swaps = [...mapSteps, ...bossSteps].some(s => setOf(s) === "2");
    const setPill = (steps) => {
      const order = steps.map(setOf).filter((s, i, all) => s && all.indexOf(s) === i);
      if (!swaps || !order.length) return "";
      return '<span class="ws-pill ws-' + order[order.length - 1] + '">' + order.map(s => "Set " + s).join(" &rarr; ") + '</span>';
    };

    const renderStepList = (arr) => arr.map((step, i) => {
      const sObj = (typeof step === "string") ? { detail: step } : (step || {});
      const gName = sObj.skill || "";
      const stepNote = (sObj.optional === true && !/^\\W*optional/i.test(sObj.detail || "")) ? "[Optional] " : "";
      const gm = gName ? (GEM_META[gName] || { color: "hyb" }) : null;
      const wsRaw = String(sObj.weapon_set || "").toLowerCase();
      const wsBadge = /1/.test(wsRaw)
        ? '<span class="ws-pill ws-1">Set 1</span>'
        : (/2/.test(wsRaw) ? '<span class="ws-pill ws-2">Set 2</span>' : (wsRaw && usesSets ? '<span class="ws-pill ws-both">' + esc(sObj.weapon_set) + '</span>' : ''));
      const gemBtn = gName
        ? '<button type="button" class="gem-socket sm-pick c-' + (gm.color || "hyb") + '" data-gem="' + esc(gName) + '">' + renderGemArtHtml(gName, gm) + '<span>' + esc(gName) + '</span></button>'
        : '';
      return '<div class="htp-step">' +
        '<span class="htp-num">' + (i + 1) + '</span>' +
        '<div class="htp-step-body">' +
          ((gemBtn || wsBadge) ? '<div class="htp-step-top">' + gemBtn + wsBadge + '</div>' : '') +
          '<div class="htp-step-txt">' + esc(stepNote + (sObj.detail || "")) + '</div>' +
        '</div>' +
      '</div>';
    }).join("");

    const tipsHtml = tips.length
      ? '<div class="htp-tips">' + tips.map(t => '<span>&#9670; ' + esc(t) + '</span>').join("") + '</div>'
      : '';

    return '<div class="subpanel">' +
      '<h4>How to Play &mdash; Mapping &amp; Bossing Rotations</h4>' +
      '<div class="htp-grid">' +
        '<div class="htp-col htp-map">' +
          '<div class="htp-col-head"><span class="htp-col-title">Mapping Rotation</span>' + setPill(mapSteps) + '</div>' +
          '<div class="htp-steps">' + renderStepList(mapSteps) + '</div>' +
        '</div>' +
        '<div class="htp-col htp-boss">' +
          '<div class="htp-col-head"><span class="htp-col-title">Boss Damage Rotation</span>' + setPill(bossSteps) + '</div>' +
          '<div class="htp-steps">' + renderStepList(bossSteps) + '</div>' +
        '</div>' +
      '</div>' +
      tipsHtml +
    '</div>';
  }

  function buildGemTipHtml(rawGem) {
    const gm = GEM_META[rawGem] || {};
    const clr = gm.color || "hyb";
    const metaBits = [];
    if (gm.type) metaBits.push(gm.type);
    if (gm.lineage) metaBits.push("Lineage Support");
    else if (gm.tier > 0 && gm.type === "Support") metaBits.push("Uncut Support T" + gm.tier);
    if (gm.spirit > 0) metaBits.push(gm.spirit + " Spirit");
    if (gm.mana > 0) metaBits.push(Math.round(gm.mana) + " Mana");
    const statBits = [];
    if (gm.dmgEff > 0) statBits.push("Attack/Base Dmg: " + gm.dmgEff + "%");
    if (gm.atkSpd > 0 && gm.atkSpd !== 100) statBits.push("Attack Speed: " + gm.atkSpd + "% of base");
    if (gm.crit > 0) statBits.push("Crit Chance: " + gm.crit + "%");
    if (gm.weapons) statBits.push("Requires: " + gm.weapons);
    return (
      '<div class="poe-tip-head poe-tip-gem-head">' +
        (gm.iconUrl ? '<img class="poe-tip-gem-img" src="' + esc(gm.iconUrl) + '" alt="">' : '') +
        '<div>' +
          '<div class="poe-tip-name">' + esc(gm.matched || rawGem) + '</div>' +
          (metaBits.length ? '<div class="poe-tip-base">' + esc(metaBits.join(" • ")) + '</div>' : '') +
        '</div>' +
      '</div>' +
      '<div class="poe-tip-body">' +
        (gm.tags ? '<div class="poe-tip-tags">' + esc(gm.tags) + '</div>' : '') +
        (statBits.length ? '<div class="poe-tip-sep"></div>' + statBits.map(s => '<div class="poe-tip-imp" style="text-align:left;">' + esc(s) + '</div>').join("") : '') +
        (gm.desc ? '<div class="poe-tip-sep"></div><div class="poe-tip-desc">' + esc(gm.desc) + '</div>' : '<div class="poe-tip-desc" style="color:var(--muted-foreground);">Click socket for details.</div>') +
      '</div>'
    );
  }

  function matchGearPriority(gearList, slotKey, weaponSet) {
    const matchers = {
      mh: s => /main\\s*hand|weapon\\s*1\\b|^weapon\\b|^dagger\\b|^bow\\b|^staff\\b|^wand\\b|^mace\\b|^quarterstaff\\b|^crossbow\\b|^spear\\b/i.test(s) && !/off\\s*hand|weapon\\s*2/i.test(s),
      oh: s => {
        if (!/off\\s*hand|weapon\\s*2|shield|quiver|focus|buckler/i.test(s)) return false;
        if (weaponSet === 2 && /set\\s*2|boss|swap/i.test(s)) return true;
        if (weaponSet === 1 && /set\\s*1|clear/i.test(s)) return true;
        return !/set\\s*1|set\\s*2|boss|clear|swap/i.test(s);
      },
      helm: s => /helm/i.test(s),
      body: s => /body|chest|armour/i.test(s),
      gloves: s => /glove/i.test(s),
      boots: s => /boot/i.test(s),
      amulet: s => /amulet/i.test(s),
      ring1: s => /ring/i.test(s) && (!/ring\\s*2|right\\s*ring/i.test(s) || /x2|rings/i.test(s)),
      ring2: s => /ring\\s*2|right\\s*ring|rings|\\(x2\\)/i.test(s),
      belt: s => /belt/i.test(s),
      flask1: s => /life\\s*flask|flask\\s*1|\\bflask/i.test(s) && !/mana\\s*flask|flask\\s*2/i.test(s),
      flask2: s => /mana\\s*flask|flask\\s*2/i.test(s),
      charm1: s => /charm/i.test(s),
      charm2: s => /charm\\s*2/i.test(s),
      charm3: s => /charm\\s*3/i.test(s),
      jewel: s => /jewel/i.test(s),
    };
    const fn = matchers[slotKey];
    if (!fn) return { gp: null, priority: 0 };
    // Exact weapon-set pass first for offhand
    if (slotKey === "oh") {
      for (let i = 0; i < gearList.length; i++) {
        const sl = String(gearList[i].slot || "");
        if (weaponSet === 2 && /off\\s*hand|weapon\\s*2/i.test(sl) && /set\\s*2|boss|swap/i.test(sl)) return { gp: gearList[i], priority: i + 1 };
        if (weaponSet === 1 && /off\\s*hand|weapon\\s*2/i.test(sl) && /set\\s*1|clear/i.test(sl)) return { gp: gearList[i], priority: i + 1 };
      }
    }
    for (let i = 0; i < gearList.length; i++) {
      if (fn(String(gearList[i].slot || ""))) return { gp: gearList[i], priority: i + 1 };
    }
    return { gp: null, priority: 0 };
  }

  function resolvePaperDollSlot(slotKey, slotLabel, pobSlotName, fallbackBase, eqSlots, gearList, weaponSet) {
    let eq = eqSlots[pobSlotName] || null;
    if (!eq && pobSlotName === "Weapon 1 Swap") eq = eqSlots["Weapon 1"] || null;
    const { gp, priority } = matchGearPriority(gearList, slotKey, weaponSet);

    let rarity = eq ? (eq.r || "rare") : (gp && gp.unique_option ? "unique" : (gp ? "rare" : (fallbackBase ? "magic" : "empty")));
    let displayName = eq ? eq.n : (gp ? (gp.unique_option || gp.target_base || slotLabel) : (fallbackBase || ""));
    let baseName = eq ? (eq.b || eq.n) : (gp ? (gp.target_base || gp.unique_option || "") : (fallbackBase || ""));

    // Handle split dual rings from 'Ruby / Amethyst Ring' when no equipped item
    if (!eq && gp && (slotKey === "ring1" || slotKey === "ring2")) {
      const mR = String(gp.target_base || "").match(/^([A-Za-z]+)\\s*[/+]\\s*([A-Za-z]+)\\s+Ring$/i);
      if (mR) {
        baseName = (slotKey === "ring1" ? mR[1] : mR[2]) + " Ring";
        displayName = baseName;
      }
    }

    const meta = (eq && lookupItemMeta(eq.n))
      || (gp && gp.unique_option && (!eq || eq.r === "unique") && lookupItemMeta(gp.unique_option))
      || lookupItemMeta(baseName)
      || lookupItemMeta(displayName)
      || (fallbackBase ? lookupItemMeta(fallbackBase) : null);
    const baseMeta = lookupItemMeta(baseName) || (meta && meta.baseType ? lookupItemMeta(meta.baseType) : null);
    const iconUrl = (meta && meta.iconUrl) || (baseMeta && baseMeta.iconUrl) || "";
    const hasRune = !!((eq && eq.runes && eq.runes.length) || (gp && gp.rune_or_soul_core && gp.rune_or_soul_core !== "-"));
    if (!eq && !gp && !fallbackBase) rarity = "empty";

    return {
      key: slotKey,
      slotLabel,
      rarity,
      displayName: displayName || slotLabel,
      baseName,
      iconUrl,
      priority,
      hasRune,
      eq,
      gp,
      meta,
      baseMeta,
    };
  }

  function renderPdSlotHtml(item, extraCls, regKey) {
    item.rarity = rarityOf(item.rarity);
    hoverRegistry[regKey] = item;
    const rCls = "r-" + item.rarity;
    const artHtml = item.iconUrl
      ? '<img src="' + esc(item.iconUrl) + '" alt="' + esc(item.displayName) + '">'
      : '<span class="pd-fallback">' + esc(item.slotLabel) + '</span>';
    const priHtml = item.priority ? '<span class="pd-pri-badge">' + item.priority + '</span>' : '';
    const runeHtml = item.hasRune ? '<span class="pd-rune-pip" title="Socketed Rune / Anoint"></span>' : '';
    const tradeHtml = item.rarity !== "empty" ? '<span class="pd-trade-pip" title="Click to open PoE2 Trade search">&#9878;</span>' : '';
    return '<div class="pd-slot ' + extraCls + ' ' + rCls + '" data-item-tip="' + esc(regKey) + '">' + artHtml + runeHtml + tradeHtml + priHtml + '</div>';
  }

  function asList(v) {
    return (Array.isArray(v) ? v : (v == null || v === "" ? [] : [v])).map(x => String(x));
  }
  function hasDps(n) { return typeof n === "number" && isFinite(n) && n > 0; }
  function fmtDps(n) { return hasDps(n) ? fmtNum(n) : "Not modeled"; }
  // A positive number or [low, high]; anything else is unknown.
  function dmgRange(v) {
    const r = Array.isArray(v) ? v : [v, v];
    return r.length === 2 && r.every(hasDps) && r[0] <= r[1] ? r : null;
  }
  // What a mechanic adds may start at 0: "nothing if the explosion misses".
  function gapRange(v) {
    const r = Array.isArray(v) ? v : [v, v];
    return r.length === 2 && r.every(n => typeof n === "number" && isFinite(n) && n >= 0) && r[0] <= r[1] && r[1] > 0 ? r : null;
  }
  function fmtRange(v) {
    const r = gapRange(v);
    const show = n => n < 10 ? String(Number(n.toPrecision(2))) : fmtNum(n);
    return !r ? "" : show(r[0]) === show(r[1]) ? show(r[0]) : show(r[0]) + " to " + show(r[1]);
  }
  const DMG_KEYS = [["ordinary", "Ordinary"], ["buffed", "Buffed"], ["rotation", "Rotation"]];
  const CONFIDENCE_TAGS = { estimate: " (estimate, not measured)", recorded: " (recorded in game)", unverified: " (not verified against PoB2)" };

  // A mana figure the author wrote from PoB2's unmeasured 0 mana: kept as written, marked as unverified.
  function manaMark(p, text) {
    return asList(p.unverified_mana).includes(text) ? ' <strong>[' + esc(p.mana_note || "unverified") + ']</strong>' : "";
  }
  function getDamageProfiles(st) {
    const all = st.damage_profiles || {};
    return DMG_KEYS.filter(([k]) => all[k] && typeof all[k] === "object").map(([k, label]) => ({ label, p: all[k] }));
  }

  function renderDamageProfilesHtml(st) {
    const rows = getDamageProfiles(st);
    const audit = st.feel_audit?.dps || {};
    const sustain = audit.sustained_summary ? '<div class="dmg-row"><strong>Resource check</strong> ' +
      esc(audit.sustained_summary) + '<div class="dmg-meta">' + asList(audit.sustained_assumptions).map(esc).join(' ') + '</div></div>' : '';
    const mapNote = st.live_stats?.setup_check?.mapping?.summary;
    const mapping = mapNote ? '<div class="dmg-row"><strong>Mapping</strong> ' + esc(mapNote) + '</div>' : '';
    if (!rows.length && !sustain && !mapping) return "";
    return '<div class="subpanel"><h4>Damage Estimates</h4>' + mapping + sustain + rows.map(({ label, p }) => {
      const what = [p.skill, p.variant].filter(Boolean).map(esc).join(", ");
      const tag = CONFIDENCE_TAGS[p.confidence] || (p.confidence === "unknown" && (hasDps(p.dps) || dmgRange(p.total_damage)) ? " (basis not stated)" : "");
      return '<div class="dmg-row"><strong>' + label + tag + ': ' + (hasDps(p.dps) ? fmtDps(p.dps) + ' DPS' : dmgRange(p.total_damage) ? 'about ' + fmtRange(p.total_damage) + ' damage per combo' : fmtDps(p.dps)) + '</strong>' +
        (what ? ' &mdash; ' + what : '') + (p.enemy ? ' vs ' + esc(p.enemy) : '') +
        (asList(p.assumptions).length ? '<div class="dmg-meta">Assumes: ' + asList(p.assumptions).map(a => esc(a) + manaMark(p, a)).join("; ") + '</div>' : '') +
        (p.method ? '<div class="dmg-meta">Method: ' + esc(p.method) + manaMark(p, p.method) + '</div>' : '') + '</div>';
    }).join("") + '</div>';
  }

  function renderUpkeepHtml(st) {
    const rows = Array.isArray(st.mechanic_upkeep) ? st.mechanic_upkeep : [];
    if (!rows.length) return "";
    return '<div class="subpanel"><h4>Keep These Active</h4>' + rows.map(u =>
      '<div class="dmg-row"><strong>' + esc(u.mechanic) + '</strong>: ' + esc(u.action) + (u.when ? ' (' + esc(u.when) + ')' : '') +
      '<div class="dmg-meta">Source: ' + esc(u.source || "not stated") + '</div></div>'
    ).join("") + '</div>';
  }

  function renderGapsHtml(st) {
    const rows = Array.isArray(st.damage_gaps) ? st.damage_gaps : [];
    if (!rows.length) return "";
    // The counted/not counted line comes from the checked fields, so the text next to it cannot contradict it unnoticed.
    const figures = st.damage_profiles || {};
    const figureOf = g => gapRange(g.adds) && DMG_KEYS.find(([k]) => k === g.counted_in && figures[k] && (hasDps(figures[k].dps) || dmgRange(figures[k].total_damage)));
    const list = (title, some) => !some.length ? "" : '<div class="dmg-row"><strong>' + title + '</strong></div>' + some.map(g => {
      const figure = figureOf(g);
      return '<div class="dmg-row"><strong>' + esc(g.mechanic) + '</strong>: ' + esc(g.effect) + '<div class="dmg-meta">' +
        (figure ? '<strong>About ' + fmtRange(g.adds) + ' of the ' + figure[1] + ' figure.</strong> ' : '') + esc(g.handled) + '</div></div>';
    }).join("");
    return '<div class="subpanel"><h4>Damage Path of Building Does Not Count</h4>' +
      list("Estimated and included above", rows.filter(figureOf)) + list("Not included in any number above", rows.filter(g => !figureOf(g))) + '</div>';
  }

  const GLOSSARY = __GLOSSARY_JSON__;
  const SCORE_AXES = __SCORE_AXES_JSON__;
  const FIRST_STEPS = __FIRST_STEPS_JSON__;

  // Each stage has its own scorecard: a level 5 player must not be told that the endgame version is too weak.
  const stageAudit = st => (st.feel_audit && st.feel_audit.scores) ? st.feel_audit : (DATA.scorecard || {});

  function radarSvg(scores) {
    const cx = 160, cy = 110, r = 68, n = SCORE_AXES.length;
    const at = (i, radius, dy) => {
      const ang = -Math.PI / 2 + (2 * Math.PI * i) / n;
      return [(cx + radius * Math.cos(ang)).toFixed(1), (cy + radius * Math.sin(ang) + (dy || 0)).toFixed(1), Math.cos(ang)];
    };
    const ring = frac => '<polygon points="' + SCORE_AXES.map((_, i) => at(i, r * frac).slice(0, 2).join(",")).join(" ") + '" fill="none" stroke="var(--border)" opacity="0.65"/>';
    const val = key => Number((scores[key] || {}).score || 0);
    const dots = SCORE_AXES.map(([key], i) => at(i, r * clamp(val(key) / 10, 0.05, 1)));
    return '<svg viewBox="0 0 320 220" width="290" height="200" role="img" aria-label="Scores">' + [0.25, 0.5, 0.75, 1].map(ring).join("") +
      SCORE_AXES.map((_, i) => { const p = at(i, r); return '<line x1="' + cx + '" y1="' + cy + '" x2="' + p[0] + '" y2="' + p[1] + '" stroke="var(--border)" opacity="0.65"/>'; }).join("") +
      '<polygon points="' + dots.map(p => p[0] + "," + p[1]).join(" ") + '" fill="var(--primary)" fill-opacity="0.22" stroke="var(--primary)" stroke-width="2"/>' +
      dots.map(p => '<circle cx="' + p[0] + '" cy="' + p[1] + '" r="3.5" fill="var(--primary)" stroke="var(--card)" stroke-width="1.5"/>').join("") +
      SCORE_AXES.map(([key, label], i) => {
        const p = at(i, r + 15, 4);
        return '<text x="' + p[0] + '" y="' + p[1] + '" text-anchor="' + (p[2] > 0.35 ? "start" : p[2] < -0.35 ? "end" : "middle") + '" fill="var(--foreground)" font-size="11" font-weight="600">' + esc(label) + ' ' + val(key).toFixed(1) + '</text>';
      }).join("") + '</svg>';
  }

  function renderScores(st) {
    const fa = stageAudit(st), scores = fa.scores || {};
    const set = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
    const card = document.getElementById("scoreCard"), hasScores = Object.keys(scores).length > 0;
    if (card) card.style.display = hasScores ? "" : "none";
    document.querySelectorAll(".grade-box").forEach(el => { el.style.display = hasScores ? "" : "none"; });
    if (!hasScores) return;
    const graded = fa.overall_score !== null, total = Number(fa.overall_score || 0).toFixed(1);
    set("gradeLetter", graded ? fa.grade || "" : "?");
    // Each stage has its own grade: say which one this is, so a C at level 20 is not read as the build's grade.
    set("gradeSub", (graded ? total + " / 10 playability" : "Not graded: damage unknown") + (DATA.stages.length > 1 ? " at the stage " + st.label : ""));
    set("scoreTitle", "How It Plays: Scores and Checks" + (DATA.stages.length > 1 ? " for " + st.label : ""));
    set("scoreBadge", (DATA.stages.length > 1 ? "This stage: " : "") + (graded ? (fa.grade || "") + " (" + total + "/10)" : "not graded"));
    const body = document.getElementById("scoreBody");
    if (body) body.innerHTML = '<div class="score-grid"><div class="radar-wrap">' + radarSvg(scores) + '</div><div class="bars-wrap">' +
      SCORE_AXES.filter(([key]) => scores[key]).map(([key, label]) => {
        const val = Number(scores[key].score || 0);
        return '<div class="bar-row"><div class="bar-head"><span>' + esc(label) + '</span><span>' + (scores[key].score === null ? "not graded" : val.toFixed(1) + ' / 10') + '</span></div>' +
          '<div class="bar-track"><div class="bar-fill" style="width:' + clamp(val * 10, 0, 100).toFixed(1) + '%"></div></div>' +
          '<div class="bar-note">' + esc(scores[key].note || "") + '</div></div>';
      }).join("") + '</div></div>' +
      '<div style="margin-top:8px;font-size:12px;color:var(--muted-foreground);">' + esc(fa.verdict || "") + '</div>' +
      '<div class="gates">' + (fa.gates || []).map(g => '<span class="gate ' + esc(g.status || "PASS") + '">[' + esc(g.status || "PASS") + '] ' + esc(g.category || "") + ': ' + esc(g.message || "") + '</span>').join("") + '</div>';
  }

  function renderNoticesHtml(st) {
    let out = "";
    // A failed check changes whether the build is worth starting, so it is never folded away.
    const gates = stageAudit(st).gates || [];
    const failed = gates.filter(g => g.status === "FAIL");
    if (failed.length) {
      out += '<div class="notice is-error"><strong>Weak spot' + (failed.length > 1 ? 's' : '') + ' of this stage</strong><ul>' +
        failed.map(g => '<li>' + esc(g.message) + '</li>').join("") + '</ul></div>';
    }
    if (st.simulation_only) {
      out += '<div class="notice"><strong>Simulation only.</strong> This stage uses hypothetical gear. Do not treat it as a shopping list.</div>';
    }
    // Findings that name another stage are shown on that stage instead.
    const mine = (Array.isArray(DATA.validationFindings) ? DATA.validationFindings : []).filter(f => {
      const m = /^stages\\[(\\d+)\\]/.exec(String(f.path || ""));
      return !m || Number(m[1]) === activeIdx;
    });
    // "player" is the note in words for someone following the guide; "" means only its author can act on it.
    const forPlayer = [], forAuthor = [], seen = {};
    gates.filter(g => g.status === "WARN").forEach(g => { if (g.message && !seen[g.message]) { seen[g.message] = true; forPlayer.push({ text: g.message }); } });
    mine.filter(f => f.code !== "feel_audit_failed").forEach(f => {
      const text = f.player === undefined ? f.message : f.player;
      if (!text) forAuthor.push(f);
      else if (!seen[text]) { seen[text] = true; forPlayer.push({ text: text, error: f.severity === "error" }); }
    });
    if (forPlayer.length) {
      const errs = forPlayer.filter(n => n.error).length;
      const head = errs
        ? errs + (errs === 1 ? ' problem' : ' problems') + ' found in this stage'
        : 'Know before you build: ' + forPlayer.length + (forPlayer.length === 1 ? ' note' : ' notes');
      out += '<details class="notice' + (errs ? ' is-error' : '') + '"' + (errs ? ' open' : '') + '><summary>' + head + '</summary><ul>' +
        forPlayer.map(n => '<li>' + (n.error ? '<strong>Problem:</strong> ' : '') + esc(n.text) + '</li>').join("") + '</ul></details>';
    }
    if (isLevelingStage(st)) {
      const defs = rows => '<dl>' + rows.map(([term, text]) => '<dt>' + esc(term) + '</dt><dd>' + esc(text) + '</dd>').join("") + '</dl></details>';
      out += '<details class="notice glossary"><summary>New to the game? How to do each step</summary>' + defs(FIRST_STEPS) +
        '<details class="notice glossary"><summary>New to the game? What the words in this guide mean</summary>' + defs(GLOSSARY);
    }
    return { top: out, bottom: forAuthor.length
      ? '<details class="author-notes"><summary>' + forAuthor.length + (forAuthor.length === 1 ? ' note' : ' notes') + ' for whoever maintains this guide</summary><ul>' +
        forAuthor.map(f => '<li>' + esc(f.message) + ' <span class="dmg-meta">(' + esc(f.path) + ')</span></li>').join("") + '</ul></details>'
      : "" };
  }

  function renderStage(refitTree) {
    const st = DATA.stages[activeIdx];
    if (!st) return;
    const ls = st.live_stats || {};
    const off = ls.offense || {};
    const dfn = ls.defense || {};
    const fa = st.feel_audit || {};

    const scen = st.scenarios || {};
    const mapS = scen.mapping || null;
    const bossS = scen.boss_sustained || null;
    const ambS = scen.ambush_burst || null;
    const crit = off.crit_chance != null ? Number(off.crit_chance).toFixed(1) + "%" : "-";
    const spd = off.speed ? Number(off.speed).toFixed(2) + "/s" : "-";
    const pool = (dfn.life || 0) + (dfn.energy_shield || 0);
    const spTot = dfn.spirit || 0;
    const spUnres = dfn.spirit_unreserved != null ? dfn.spirit_unreserved : spTot;
    // null means immune: PoB2 has no largest hit for damage that never hurts.
    const hitOf = k => dfn[k] === null ? Infinity : (dfn[k] || 0);
    const hitText = v => v === Infinity ? "immune" : fmtNum(v);
    const eleMh = Math.min(hitOf("fire_max_hit"), hitOf("cold_max_hit"), hitOf("lightning_max_hit"));
    const chaosMh = dfn.chaos_inoculation ? Infinity : hitOf("chaos_max_hit");
    const resStr = [["Fire", "fire_res"], ["Cold", "cold_res"], ["Lightning", "lightning_res"], ["Chaos", "chaos_res"]]
      .map(([name, key]) => name + " " + Math.round(dfn[key] || 0) + "%").join(" &bull; ");

    // Name the PoB2 metric that is shown; never blend several metrics into one number.
    const pobMetric = [["combined_dps", "PoB Combined DPS"], ["full_dps", "PoB Full DPS"], ["total_dps", "PoB Hit DPS"], ["total_dot_dps", "PoB DoT DPS"]]
      .find(([k]) => hasDps(off[k]));
    const dps = pobMetric ? off[pobMetric[0]] : 0;
    const dmgProfiles = getDamageProfiles(st);
    let dpsBoxesHtml = '<div class="stat-box"><div class="stat-k">' + (pobMetric ? pobMetric[1] : 'DPS') + '</div><div class="stat-v">' + fmtDps(dps) + '</div></div>';
    if (dmgProfiles.length) {
      dpsBoxesHtml = dmgProfiles.map(({ label, p }) =>
        '<div class="stat-box"><div class="stat-k">' + label + (!hasDps(p.dps) && dmgRange(p.total_damage) ? ' Damage per Combo' : ' DPS') + '</div><div class="stat-v">' + (hasDps(p.dps) ? fmtDps(p.dps) : fmtRange(p.total_damage) || fmtDps(p.dps)) + '</div></div>'
      ).join("");
    } else if (["Blade Vortex", "Duplicity"].includes(off.main_skill_name)) {
      dpsBoxesHtml = '<div class="stat-box"><div class="stat-k">Cycle DPS</div><div class="stat-v">Unverified</div></div>';
    } else if (mapS || bossS) {
      const clearDps = mapS ? mapS.combined_dps : null;
      const fullTrig = (mapS && mapS.full_dps && mapS.full_dps > clearDps * 1.05) ? (' <span style="font-size:11px;color:var(--muted-foreground);">(' + fmtNum(mapS.full_dps) + ' full)</span>') : '';
      const bossDps = bossS ? bossS.combined_dps : null;
      const ambTag = (ambS && ambS.combined_dps) ? (' <span style="font-size:11px;color:var(--accent);">(' + esc(ambS.stat_set_label || "Ambush") + ' ' + fmtNum(ambS.combined_dps) + ')</span>') : '';
      const bossLbl = (bossS && bossS.enemy_is_boss && bossS.enemy_is_boss !== "None") ? bossS.enemy_is_boss : "Boss";
      dpsBoxesHtml =
        '<div class="stat-box"><div class="stat-k">Clear DPS (Normal)</div><div class="stat-v">' + fmtDps(clearDps) + fullTrig + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Boss DPS (' + esc(bossLbl) + ')</div><div class="stat-v">' + fmtDps(bossDps) + ambTag + '</div></div>';
    }

    const showSteps = activeSection === "all" || activeSection === "leveling";
    const showTree = activeSection === "all" || activeSection === "tree";
    const showPlay = activeSection === "all" || activeSection === "play";
    const showSkills = activeSection === "all" || activeSection === "skills";
    const showGear = activeSection === "all" || activeSection === "gear";
    const showCheck = activeSection === "all" || activeSection === "checklist";

    // Build Granular Step-by-Step Leveling Walkthrough (earliest campaign stages)
    const stageSkills = st.skills || [];
    let defaultDetailGem = selectedGemKey || (stageSkills.length && stageSkills[0].gems && stageSkills[0].gems.length ? stageSkills[0].gems[0] : null);
    const rawSteps = st.leveling_steps || [];
    let levelingSectionHtml = "";
    let startHtml = "";
    const nextIdx = rawSteps.findIndex(lv => !lsGet("poe2guide:" + DATA.slug + ":" + st.stage_id + ":step:" + lv.id));
    if (activeSection === "all" && isLevelingStage(st) && nextIdx >= 0) {
      const lv = rawSteps[nextIdx];
      const actions = [
        ["Gear", lv.gear_or_vendor_tip], ["Gems", (lv.uncut_picks || []).join(", ")], ["Passives", lv.passive_tip], ["Play", lv.combat_tip]
      ].filter(([, text]) => text);
      startHtml = '<div class="notice start-here"><strong>' + (nextIdx === 0 ? 'Start here: ' : 'Do this next: ') + esc(lv.headline) + '</strong> ' +
        '<span class="lvl-badge">' + esc(lv.level) + '</span>' +
        '<ul>' + actions.map(([name, text]) => '<li><strong>' + name + ':</strong> ' + esc(text) + '</li>').join("") + '</ul>' +
        '<button type="button" class="btn sm" data-open-steps="1">Show all ' + rawSteps.length + ' steps</button></div>';
    }
    if (showSteps && rawSteps.length) {
      let stepsDone = 0;
      let firstOpenIdx = -1;
      rawSteps.forEach((lv, idx) => {
        const done = lsGet("poe2guide:" + DATA.slug + ":" + st.stage_id + ":step:" + lv.id);
        if (done) stepsDone++;
        else if (firstOpenIdx === -1) firstOpenIdx = idx;
      });
      const stepCardsHtml = rawSteps.map((lv, idx) => {
        const k = "poe2guide:" + DATA.slug + ":" + st.stage_id + ":step:" + lv.id;
        const done = lsGet(k);
        const isNext = !done && idx === firstOpenIdx;
        const isOpen = expandAllSteps || (expandedSteps[lv.id] !== undefined ? expandedSteps[lv.id] : isNext);
        const picksHtml = (lv.uncut_picks || []).map(pick => {
          const gKey = extractPickGem(pick);
          if (!defaultDetailGem && gKey) defaultDetailGem = gKey;
          const gm = GEM_META[gKey] || { color: "hyb" };
          const clr = "c-" + (gm.color || "hyb");
          const isSel = selectedGemKey && gKey && selectedGemKey === gKey;
          const shortPick = String(pick || "").replace(/\\s*\\([^)]{26,}\\)/g, "").trim();
          return '<button type="button" class="gem-socket sm-pick ' + clr + (isSel ? " selected" : "") + '" data-gem="' + esc(gKey) + '" title="' + esc(pick) + '">' +
            renderGemArtHtml(gKey, gm) +
            '<span>' + esc(shortPick || pick) + '</span>' +
          '</button>';
        }).join("");
        const socketsHtml = (lv.socket_changes || []).map(sc => '<span class="lvl-chip">' + esc(sc) + '</span>').join("");
        const levelsTxt = Object.entries(lv.gem_levels || {}).map(([g, l]) => g + " " + l).join(", ");
        const basesTxt = (lv.gear_bases || []).join(", ");
        const hasDetails = !!(socketsHtml || levelsTxt || basesTxt || lv.passive_tip || lv.gear_or_vendor_tip || lv.combat_tip);
        return '<div class="lvl-step' + (done ? ' done' : (isNext ? ' next-up' : '')) + (isOpen ? '' : ' collapsed') + '" data-step-id="' + esc(lv.id) + '">' +
          '<div class="lvl-head">' +
            '<input type="checkbox" data-k="' + esc(k) + '" ' + (done ? 'checked' : '') + '>' +
            '<span class="lvl-badge">' + esc(lv.level) + '</span>' +
            '<strong style="cursor:pointer;" data-toggle-step="' + esc(lv.id) + '">' + esc(lv.headline) + '</strong>' +
            (lv.zone_or_quest ? '<span class="lvl-zone">(' + esc(lv.zone_or_quest) + ')</span>' : '') +
            (isNext ? '<span class="lvl-next-pill">Next</span>' : '') +
            (hasDetails ? '<button type="button" class="lvl-toggle-btn" data-toggle-step="' + esc(lv.id) + '">' + (isOpen ? 'Hide' : 'Details') + '</button>' : '') +
          '</div>' +
          (picksHtml ? '<div class="lvl-picks-inline">' + picksHtml + '</div>' : '') +
          (hasDetails ? (
            '<div class="lvl-details">' +
              (socketsHtml ? '<div class="lvl-row"><span class="lvl-lbl">Link</span><span>' + socketsHtml + '</span></div>' : '') +
              (levelsTxt ? '<div class="lvl-row"><span class="lvl-lbl">Gem levels</span><span>' + esc(levelsTxt) + '</span></div>' : '') +
              (basesTxt ? '<div class="lvl-row"><span class="lvl-lbl">Wearing</span><span>' + esc(basesTxt) + '</span></div>' : '') +
              (lv.gear_or_vendor_tip ? '<div class="lvl-row"><span class="lvl-lbl">Equip / Buy</span><span>' + esc(lv.gear_or_vendor_tip) + '</span></div>' : '') +
              (lv.passive_tip ? '<div class="lvl-row"><span class="lvl-lbl">Passives</span><span>' + esc(lv.passive_tip) + '</span></div>' : '') +
              (lv.combat_tip ? '<div class="lvl-row"><span class="lvl-lbl">Play</span><span>' + esc(lv.combat_tip) + '</span></div>' : '') +
            '</div>'
          ) : '') +
        '</div>';
      }).join("");
      const stepsHeading = isLevelingStage(st) ? "Step-by-Step Leveling" : "Upgrade Roadmap";
      levelingSectionHtml =
        '<div class="subpanel">' +
          '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px;">' +
            '<h4 style="margin:0;">' + stepsHeading + ' (' + stepsDone + '/' + rawSteps.length + ')</h4>' +
            '<button type="button" class="btn sm" id="btnToggleAllSteps">' + (expandAllSteps ? 'Collapse Steps' : 'Expand All Steps') + '</button>' +
          '</div>' +
          stepCardsHtml +
        '</div>';
    }

    // Build Unified In-Game PoE2 Passive Tree Panel HTML
    const ts = (TREE.stages && TREE.stages[activeIdx]) || { allocated: [], order: [], ascName: "", ascAllocated: [], ws1: [], ws2: [], notables: [] };
    const ascKeys = Object.keys(TREE.ascendancies || {});
    buildActiveGraph();
    const statePreview = getActiveTreeState();
    const hasWs = (ts.ws1 && ts.ws1.length) || (ts.ws2 && ts.ws2.length);
    const treeModeButtons =
      '<button type="button" class="btn sm ' + (allocMode === 0 ? "active" : "") + '" data-alloc-mode="0">Main (' + statePreview.mainBasePts + ')</button>' +
      '<button type="button" class="btn sm tree-btn-ws1 ' + (allocMode === 1 ? "active" : "") + '" data-alloc-mode="1"><span class="tree-ws-dot" style="background:#ef4444;"></span>Set I' + (statePreview.ws1Pts ? ' (' + statePreview.ws1Pts + ')' : '') + '</button>' +
      '<button type="button" class="btn sm tree-btn-ws2 ' + (allocMode === 2 ? "active" : "") + '" data-alloc-mode="2"><span class="tree-ws-dot" style="background:#22c55e;"></span>Set II' + (statePreview.ws2Pts ? ' (' + statePreview.ws2Pts + ')' : '') + '</button>' +
      ascKeys.map(ak => {
        const cnt = (ts.ascName === ak && ts.ascAllocated && ts.ascAllocated.length)
          ? ((ts.ascPaidCount != null) ? ts.ascPaidCount : Math.max(0, ts.ascAllocated.length - 1))
          : 0;
        return '<button type="button" class="btn sm" data-focus-asc="' + esc(ak) + '">&#10022; ' + esc(ak) + (cnt ? ' (' + cnt + '/8)' : '') + '</button>';
      }).join("");

    const notablePillsHtml = (ts.notables || []).map(nb => {
      const cls = "notable-pill" + (nb.asc ? " is-asc" : (nb.isNew ? " is-new" : "")) + (nb.id === selectedNodeId ? " selected" : "");
      return '<button type="button" class="' + cls + '" data-nid="' + nb.id + '" data-asc="' + esc(nb.asc || "") + '">' +
        (nb.asc ? "Asc: " : "") + esc(nb.name) + (nb.isNew ? " +" : "") + '</button>';
    }).join("");

    const showTreeSlider = isLevelingStage(st) || (st.allocation_order && st.allocation_order.length > 0);
    const treeSectionHtml = showTree ? (
      '<div class="subpanel tree-panel">' +
        '<h4>Interactive Passive Skill Tree (In-Game Patch 1.0)</h4>' +
        '<div class="tree-toolbar">' +
          '<div class="tree-group">' + treeModeButtons + '</div>' +
          '<div class="tree-group">' +
            '<input id="treeSearchInput" class="tree-search" type="search" placeholder="Search passive / anoint..." value="' + esc(treeSearch) + '">' +
            '<button type="button" class="btn sm" id="btnTreeResetCustom" style="display:none;border-color:var(--accent);color:#8ad8fa;">Reset to Guide</button>' +
            '<button type="button" class="btn sm' + (treeEditing ? ' active' : '') + '" id="btnTreeEdit">' + (treeEditing ? 'Stop Editing' : 'Edit Tree') + '</button>' +
            '<button type="button" class="btn sm" id="btnTreeZoomIn">+</button>' +
            '<button type="button" class="btn sm" id="btnTreeZoomOut">&minus;</button>' +
            '<button type="button" class="btn sm" id="btnTreeFit">Fit Build</button>' +
            '<button type="button" class="btn sm" id="btnTreeFullscreen">Fullscreen</button>' +
          '</div>' +
        '</div>' +
        '<div class="tree-slider-bar"' + (showTreeSlider ? '' : ' style="display:none;"') + '>' +
          '<button type="button" class="btn sm" id="btnStepPrev">&#9664;</button>' +
          '<input id="treeStepSlider" class="tree-slider" type="range" min="0" max="' + statePreview.maxStep + '" value="' + statePreview.curStep + '">' +
          '<button type="button" class="btn sm" id="btnStepNext">&#9654;</button>' +
          '<button type="button" class="btn sm" id="btnStepAll">Full</button>' +
          '<span id="treeStepLbl" class="tree-step-lbl">Step ' + statePreview.curStep + ' / ' + statePreview.maxStep + '</span>' +
        '</div>' +
        '<div id="treeCanvasWrap" class="tree-canvas-wrap' + (treeFullscreen ? ' is-fullscreen' : '') + '">' +
          '<div id="treeHud" class="tree-hud"></div>' +
          '<canvas id="treeCanvas" class="tree-canvas"></canvas>' +
          '<div id="treeTooltip" class="tree-tooltip"></div>' +
          '<div class="tree-legend">' +
            '<span><span class="leg-dot" style="background:#f2cf7e;"></span>Main</span>' +
            '<span><span class="leg-dot" style="background:#ef4444;"></span>Weapon Set I</span>' +
            '<span><span class="leg-dot" style="background:#22c55e;"></span>Weapon Set II</span>' +
            '<span>' + (treeEditing
              ? 'Click or tap to take a passive or change an Attribute &bull; Right-click, or click again, to remove it &bull; The saved .build file includes your changes'
              : 'Click or tap a passive to read it &bull; Scroll or use + and &minus; to zoom &bull; Drag to move') + '</span>' +
          '</div>' +
        '</div>' +
        '<div id="treeInspector" class="tree-inspector"></div>' +
        (notablePillsHtml ? '<div class="notable-pills">' + notablePillsHtml + '</div>' : '') +
      '</div>'
    ) : "";

    // Build In-Game Linked Skill Rows
    const totalSkillSpirit = stageSkills.reduce((acc, s) => acc + Number(s.spirit_cost || 0), 0);
    const roles = ["all"].concat(Array.from(new Set(stageSkills.map(s => s.role || "Main"))));
    const roleFilterHtml = roles.map(r =>
      '<button type="button" class="btn sm ' + (roleFilter === r ? "active" : "") + '" data-role-filter="' + esc(r) + '">' + (r === "all" ? "All Roles" : esc(r)) + '</button>'
    ).join("");

    const filteredSkills = roleFilter === "all" ? stageSkills : stageSkills.filter(s => (s.role || "Main") === roleFilter);
    const skillsRowsHtml = filteredSkills.map((sk, sIdx) => {
      const gems = sk.gems || [];
      if (!defaultDetailGem && gems.length) defaultDetailGem = gems[0];
      const chainHtml = gems.map((g, gi) => {
        const gm = GEM_META[g] || { color: "hyb" };
        const clr = "c-" + (gm.color || "hyb");
        const isFirst = gi === 0;
        const isSel = selectedGemKey === g;
        const orderPip = !isFirst ? '<span class="gem-order-num" title="Support Priority #' + gi + '">' + gi + '</span>' : '';
        const tierBadge = !isFirst
          ? (gm.lineage ? '<span class="gem-tier-tag lineage">Lineage</span>' : (gm.tier > 0 ? '<span class="gem-tier-tag">T' + gm.tier + '</span>' : ''))
          : '';
        return (gi > 0 ? '<span class="link-bar" title="Support Priority #' + gi + '"></span>' : '') +
          '<button type="button" class="gem-socket ' + clr + (isFirst ? " active-gem" : "") + (isSel ? " selected" : "") + '" data-gem="' + esc(g) + '">' +
            orderPip +
            renderGemArtHtml(g, gm) +
            '<span>' + esc(g) + '</span>' +
            tierBadge +
          '</button>';
      }).join("");
      const spCost = Number(sk.spirit_cost || 0);
      const rawNote = (sk.notes || "").trim();
      const noteHtml = !rawNote ? "" : (
        rawNote.length <= 75
          ? '<div class="skill-note">' + esc(rawNote) + '</div>'
          : '<details class="skill-note-fold"><summary>Usage tip &#9662;</summary><div>' + esc(rawNote) + '</div></details>'
      );
      const ws = detectSkillWeaponSet(sk);
      const wsCls = ws === 1 ? " ws-1" : (ws === 2 ? " ws-2" : "");
      const wsPill = ws === 1
        ? '<span class="ws-pill ws-1">Set 1</span>'
        : (ws === 2 ? '<span class="ws-pill ws-2">Set 2</span>' : (usesSets ? '<span class="ws-pill ws-both">Both Sets</span>' : ''));
      return '<div class="skill-row role-' + esc(sk.role || "Main") + wsCls + '">' +
        '<div class="skill-row-head">' +
          '<div><span class="role-tag">' + esc(sk.role || "Main") + '</span>' + wsPill + ' <strong style="margin-left:5px;">' + esc(sk.label) + '</strong></div>' +
          (spCost > 0 ? '<span class="badge accent">' + spCost + ' Spirit</span>' : '') +
        '</div>' +
        '<div class="skill-chain">' + chainHtml + '</div>' +
        noteHtml +
      '</div>';
    }).join("");

    const howToPlaySectionHtml = showPlay ? renderHowToPlayHtml(st) : "";

    const mainGems = s => Array.from(new Set(((s && s.skills) || []).map(sk => (sk.gems || [])[0]).filter(Boolean)));
    const before = activeIdx > 0 ? mainGems(DATA.stages[activeIdx - 1]) : [], now = mainGems(st);
    const takeOut = before.filter(g => !now.includes(g)), putIn = before.length ? now.filter(g => !before.includes(g)) : [];
    const stageChangeHtml = (takeOut.length || putIn.length)
      ? '<div class="stage-change"><strong>Changed since ' + esc(DATA.stages[activeIdx - 1].label) + '.</strong>' +
        (takeOut.length ? ' Take out: ' + esc(takeOut.join(", ")) + '.' : '') + (putIn.length ? ' Put in: ' + esc(putIn.join(", ")) + '.' : '') + '</div>'
      : '';

    const skillsSectionHtml = showSkills ? (
      '<div class="subpanel">' +
        '<h4>Skill Links &amp; Support Priority Order</h4>' +
        stageChangeHtml +
        '<div class="spirit-bar">' +
          '<div style="font-size:12px;"><strong>Spirit:</strong> <span style="color:var(--primary-bright);">' + totalSkillSpirit + ' / ' + Math.round(spTot) + '</span> <span style="color:var(--muted-foreground);">(' + Math.round(spUnres) + ' free)</span>' +
            (usesSets ? ' <span class="ws-pill ws-1">Set 1</span><span class="ws-pill ws-2">Set 2</span><span class="ws-pill ws-both">Both</span>' : '') +
          '</div>' +
          '<div class="tree-group">' + roleFilterHtml + '</div>' +
        '</div>' +
        skillsRowsHtml +
      '</div>'
    ) : "";

    // Build PoE2 Character Paper-Doll Equipment Grid + Collapsible Equipment Priority Drawer
    const gearList = st.gear_priorities || [];
    let easyUpgrades = Array.isArray(st.easy_upgrades) && st.easy_upgrades.length ? st.easy_upgrades.slice() : [];
    if (!easyUpgrades.length) {
      gearList.forEach(g => {
        if (g.unique_option) easyUpgrades.push(g.slot + ": " + g.unique_option);
        else if (g.rune_or_soul_core && g.rune_or_soul_core !== "-" && easyUpgrades.length < 4) {
          easyUpgrades.push(g.slot + " Rune: " + g.rune_or_soul_core);
        }
      });
      (st.swap_checklist || []).filter(c => c.required).slice(0, 3).forEach(c => {
        if (easyUpgrades.length < 6) easyUpgrades.push(c.label);
      });
    }
    const easyUpgHtml = easyUpgrades.length ? (
      '<div class="easy-upg-box">' +
        '<div class="easy-upg-title">Easy Upgrades &amp; Quick Wins</div>' +
        '<div class="easy-upg-list">' + easyUpgrades.map(u => '<span class="easy-upg-pill">' + esc(u) + '</span>').join("") + '</div>' +
      '</div>'
    ) : "";

    const keptRows = st.kept_on_purpose && typeof st.kept_on_purpose === "object" ? Object.entries(st.kept_on_purpose) : [];
    const keptHtml = keptRows.length ? (
      '<div class="easy-upg-box">' +
        '<div class="easy-upg-title">Kept on purpose</div>' +
        '<div class="easy-upg-list">' + keptRows.map(([k, v]) => '<span class="easy-upg-pill">' + esc((/^spirit$/i.test(k) ? "Spirit" : /^anoint$/i.test(k) ? "Anoint" : k) + ": " + v) + '</span>').join("") + '</div>' +
      '</div>'
    ) : "";

    hoverRegistry = {};
    const stageEq = EQUIPPED_BY_STAGE[activeIdx] || st.equipped || { slots: {}, jewels: [] };
    const eqSlots = stageEq.slots || {};
    const eqJewels = stageEq.jewels || [];
    const searches = st.trade_searches || {};
    Object.keys(eqSlots).forEach(s => { eqSlots[s].trade = searches[s]; });
    eqJewels.forEach(j => { j.trade = searches["Jewel " + j.nodeId]; });
    const hasSet2 = !!(eqSlots["Weapon 1 Swap"] || eqSlots["Weapon 2 Swap"] || gearList.some(g => /set\\s*2|swap/i.test(String(g.slot || ""))));
    const curWs = hasSet2 ? activeWeaponSet : 1;

    const pdMh = resolvePaperDollSlot("mh", "Mainhand", curWs === 2 ? "Weapon 1 Swap" : "Weapon 1", "", eqSlots, gearList, curWs);
    const pdOh = resolvePaperDollSlot("oh", "Offhand", curWs === 2 ? "Weapon 2 Swap" : "Weapon 2", "", eqSlots, gearList, curWs);
    const pdHelm = resolvePaperDollSlot("helm", "Helmet", "Helmet", "", eqSlots, gearList, curWs);
    const pdBody = resolvePaperDollSlot("body", "Body Armour", "Body Armour", "", eqSlots, gearList, curWs);
    const pdAmulet = resolvePaperDollSlot("amulet", "Amulet", "Amulet", "", eqSlots, gearList, curWs);
    const pdRing1 = resolvePaperDollSlot("ring1", "Left Ring", "Ring 1", "", eqSlots, gearList, curWs);
    const pdRing2 = resolvePaperDollSlot("ring2", "Right Ring", "Ring 2", "", eqSlots, gearList, curWs);
    const pdGloves = resolvePaperDollSlot("gloves", "Gloves", "Gloves", "", eqSlots, gearList, curWs);
    const pdBelt = resolvePaperDollSlot("belt", "Belt", "Belt", "", eqSlots, gearList, curWs);
    const pdBoots = resolvePaperDollSlot("boots", "Boots", "Boots", "", eqSlots, gearList, curWs);
    const pdFlask1 = resolvePaperDollSlot("flask1", "Life Flask", "Flask 1", "Ultimate Life Flask", eqSlots, gearList, curWs);
    const pdFlask2 = resolvePaperDollSlot("flask2", "Mana Flask", "Flask 2", "Ultimate Mana Flask", eqSlots, gearList, curWs);
    const pdCharm1 = resolvePaperDollSlot("charm1", "Charm 1", "Charm 1", "Dousing Charm", eqSlots, gearList, curWs);
    const pdCharm2 = resolvePaperDollSlot("charm2", "Charm 2", "Charm 2", "Thawing Charm", eqSlots, gearList, curWs);
    const pdCharm3 = resolvePaperDollSlot("charm3", "Charm 3", "Charm 3", "", eqSlots, gearList, curWs);

    // Jewels tray (from equipped tree sockets or jewel gear_priorities)
    const jewelMatch = matchGearPriority(gearList, "jewel", curWs);
    const jewelItems = [];
    if (eqJewels.length) {
      eqJewels.forEach((j, ji) => {
        const jMeta = lookupItemMeta(j.n) || lookupItemMeta(j.b) || lookupItemMeta("Emerald");
        jewelItems.push({
          key: "jewel_" + ji,
          slotLabel: "Jewel Socket #" + (ji + 1),
          rarity: j.r || "rare",
          displayName: j.n || j.b || "Jewel",
          baseName: j.b || "Emerald",
          iconUrl: (jMeta && jMeta.iconUrl) || "",
          priority: jewelMatch.priority,
          hasRune: false,
          eq: j,
          gp: jewelMatch.gp,
          meta: jMeta,
          baseMeta: lookupItemMeta(j.b || "Emerald"),
        });
      });
    } else if (jewelMatch.gp) {
      const cntM = String(jewelMatch.gp.slot || "").match(/x(\\d+)/i);
      const jCnt = cntM ? Math.min(4, Math.max(1, Number(cntM[1]))) : 1;
      const jBase = jewelMatch.gp.target_base || "Emerald";
      const jMeta = lookupItemMeta(jewelMatch.gp.unique_option || jBase) || lookupItemMeta("Emerald");
      for (let ji = 0; ji < jCnt; ji++) {
        jewelItems.push({
          key: "jewel_" + ji,
          slotLabel: "Jewel #" + (ji + 1),
          rarity: jewelMatch.gp.unique_option ? "unique" : "rare",
          displayName: jewelMatch.gp.unique_option || jBase,
          baseName: jBase,
          iconUrl: (jMeta && jMeta.iconUrl) || "",
          priority: jewelMatch.priority,
          hasRune: false,
          eq: null,
          gp: jewelMatch.gp,
          meta: jMeta,
          baseMeta: lookupItemMeta(jBase),
        });
      }
    }
    const jewelRowHtml = jewelItems.length ? (
      '<div class="pd-jewel-row">' +
        '<span class="pd-jewel-lbl">Jewels</span>' +
        jewelItems.map((ji, idx) => renderPdSlotHtml(ji, "pd-jewel", "pd_j_" + idx)).join("") +
      '</div>'
    ) : "";

    const setToggleHtml = hasSet2 ? (
      '<div class="pd-set-pills">' +
        '<button type="button" class="pd-set-btn ' + (curWs === 1 ? 'active' : '') + '" data-wset="1">Set 1</button>' +
        '<button type="button" class="pd-set-btn ' + (curWs === 2 ? 'active' : '') + '" data-wset="2">Set 2</button>' +
      '</div>'
    ) : '<span class="badge accent">Weapon Set 1</span>';

    const paperDollHtml =
      '<div class="pd-shell">' +
        '<div class="pd-top-bar">' +
          setToggleHtml +
          '<span class="pd-hint">Hover over an item or gem to see its stats, or tap it</span>' +
        '</div>' +
        '<div class="pd-grid">' +
          renderPdSlotHtml(pdMh, "pd-mh", "pd_mh") +
          renderPdSlotHtml(pdHelm, "pd-helm", "pd_helm") +
          renderPdSlotHtml(pdOh, "pd-oh", "pd_oh") +
          renderPdSlotHtml(pdRing1, "pd-ring1", "pd_ring1") +
          renderPdSlotHtml(pdBody, "pd-body", "pd_body") +
          renderPdSlotHtml(pdAmulet, "pd-amulet", "pd_amulet") +
          renderPdSlotHtml(pdRing2, "pd-ring2", "pd_ring2") +
          renderPdSlotHtml(pdGloves, "pd-gloves", "pd_gloves") +
          renderPdSlotHtml(pdBelt, "pd-belt", "pd_belt") +
          renderPdSlotHtml(pdBoots, "pd-boots", "pd_boots") +
        '</div>' +
        '<div class="pd-flask-row">' +
          renderPdSlotHtml(pdFlask1, "pd-flask", "pd_flask1") +
          renderPdSlotHtml(pdCharm1, "pd-charm", "pd_charm1") +
          renderPdSlotHtml(pdCharm2, "pd-charm", "pd_charm2") +
          renderPdSlotHtml(pdCharm3, "pd-charm", "pd_charm3") +
          renderPdSlotHtml(pdFlask2, "pd-flask", "pd_flask2") +
        '</div>' +
        jewelRowHtml +
      '</div>';

    // Collapsible Equipment Priority Drawer (collapsed icon strip <-> expanded priority rows)
    const epEntries = gearList.map((g, idx) => {
      const sl = String(g.slot || "");
      let linkedEq = null;
      if (/off[\\s-]*hand|weapon\\s*2|quiver|shield|focus|buckler/i.test(sl)) linkedEq = (/set\\s*2|boss|swap/i.test(sl) ? (eqSlots["Weapon 2 Swap"] || eqSlots["Weapon 2"]) : eqSlots["Weapon 2"]) || null;
      else if (/main[\\s-]*hand|weapon|bow|staff|wand|sceptre|dagger|claw|spear|sword|mace|axe|flail/i.test(sl)) linkedEq = (/set\\s*2|swap/i.test(sl) ? (eqSlots["Weapon 1 Swap"] || eqSlots["Weapon 1"]) : eqSlots["Weapon 1"]) || null;
      else if (/helm/i.test(sl)) linkedEq = eqSlots["Helmet"] || null;
      else if (/body|chest|armour/i.test(sl)) linkedEq = eqSlots["Body Armour"] || null;
      else if (/glove/i.test(sl)) linkedEq = eqSlots["Gloves"] || null;
      else if (/boot/i.test(sl)) linkedEq = eqSlots["Boots"] || null;
      else if (/amulet/i.test(sl)) linkedEq = eqSlots["Amulet"] || null;
      else if (/ring/i.test(sl)) linkedEq = (/2/i.test(sl) && !/x2/i.test(sl) ? eqSlots["Ring 2"] : eqSlots["Ring 1"]) || null;
      else if (/belt/i.test(sl)) linkedEq = eqSlots["Belt"] || null;
      else if (/jewel/i.test(sl)) linkedEq = eqJewels[0] || null;
      else if (/(charm|flask)\\s*\\d/i.test(sl)) {
        const named = sl.match(/(charm|flask)\\s*(\\d)/i);
        linkedEq = eqSlots[(named[1].toLowerCase() === "charm" ? "Charm " : "Flask ") + named[2]] || null;
      }

      // A row can recommend another kind of item than the one worn, such as a focus instead of a second dagger.
      const wanted = classesNamedIn(g.target_base), wornMeta = linkedEq && lookupItemMeta(linkedEq.b);
      const otherKind = !g.unique_option && !!(wanted.length && wornMeta && wornMeta.itemClass && !wanted.includes(wornMeta.itemClass));
      if (otherKind) linkedEq = null;

      const meta = (g.unique_option && lookupItemMeta(g.unique_option))
        || (linkedEq && lookupItemMeta(linkedEq.n))
        || (linkedEq && lookupItemMeta(linkedEq.b))
        || lookupItemMeta(g.target_base)
        || null;
      const baseMeta = lookupItemMeta(g.target_base) || (linkedEq && lookupItemMeta(linkedEq.b)) || null;
      const rarity = g.unique_option ? "unique" : (linkedEq ? rarityOf(linkedEq.r) : "rare");
      const dispName = g.unique_option
        ? (g.target_base ? g.unique_option + " (" + g.target_base + ")" : g.unique_option)
        : (g.target_base || (linkedEq && linkedEq.b) || "Rare");
      const entryObj = {
        key: "ep_" + idx,
        slotLabel: g.slot,
        rarity,
        displayName: g.unique_option || (linkedEq ? linkedEq.n : (g.target_base || g.slot)),
        baseName: g.target_base || (linkedEq ? linkedEq.b : ""),
        iconUrl: (meta && meta.iconUrl) || (baseMeta && baseMeta.iconUrl) || "",
        priority: idx + 1,
        hasRune: !!(g.rune_or_soul_core && g.rune_or_soul_core !== "-"),
        eq: linkedEq,
        gp: g,
        meta,
        baseMeta,
        labelText: dispName,
        otherKind,
      };
      hoverRegistry["ep_" + idx] = entryObj;
      return entryObj;
    });

    const epStripHtml = '<div class="ep-strip">' + epEntries.map(e => {
      const art = e.iconUrl ? '<img src="' + esc(e.iconUrl) + '" alt="' + esc(e.slotLabel) + '">' : '<span class="pd-fallback">' + esc(e.slotLabel.slice(0, 4)) + '</span>';
      return '<div class="ep-thumb r-' + esc(e.rarity) + '" data-item-tip="' + esc(e.key) + '">' + art + '<span class="pd-pri-badge">' + e.priority + '</span></div>';
    }).join("") + '</div>';

    const epListHtml = '<div class="ep-list">' + epEntries.map(e => {
      const art = e.iconUrl ? '<img src="' + esc(e.iconUrl) + '" alt="' + esc(e.slotLabel) + '">' : '<span class="pd-fallback">' + esc(e.slotLabel.slice(0, 4)) + '</span>';
      const statsPills = (e.gp.priority_stats || []).map(s => '<span class="stat-pill">' + esc(s) + '</span>').join("");
      const runeChip = (e.gp.rune_or_soul_core && e.gp.rune_or_soul_core !== "-")
        ? '<span class="gem-chip main" style="margin:0;">' + esc(e.gp.rune_or_soul_core) + '</span>'
        : '';
      return '<div class="ep-row r-' + esc(e.rarity) + '" data-item-tip="' + esc(e.key) + '">' +
        '<div class="ep-thumb r-' + esc(e.rarity) + '" style="flex:0 0 44px;">' + art + '<span class="pd-pri-badge">' + e.priority + '</span></div>' +
        '<div class="ep-row-info">' +
          '<div class="ep-row-slot">' + esc(e.slotLabel) + '</div>' +
          '<div class="ep-row-name">' + esc(e.labelText) + '</div>' +
        '</div>' +
        '<div class="ep-row-stats">' + statsPills + runeChip + '</div>' +
        (buildPoE2TradeUrl(e) ? '<a class="ep-trade-btn" href="' + esc(buildPoE2TradeUrl(e)) + '" target="_blank" rel="noopener" title="Log in to pathofexile.com first. The trade site only runs weighted searches for logged-in players.">&#9878; Trade</a>' : '') +
      '</div>';
    }).join("") + '</div>';

    const epDrawerHtml = epEntries.length ? (
      '<div class="ep-panel">' +
        '<div class="ep-head" id="epToggleHead">' +
          '<span class="ep-title">Equipment Priority</span>' +
          '<span class="pd-hint">' + tradeNote(st) + '</span>' +
          '<button type="button" class="ep-toggle" id="btnEpToggle">' + (epExpanded ? 'Collapse Priority &#9652;' : 'Expand Priority &#9662;') + '</button>' +
        '</div>' +
        (epExpanded ? epListHtml : epStripHtml) +
      '</div>'
    ) : "";

    const gearSectionHtml = showGear ? (
      '<div class="subpanel">' +
        '<h4>Equipment, Jewels &amp; Upgrade Priority</h4>' +
        easyUpgHtml + keptHtml +
        paperDollHtml +
        epDrawerHtml +
      '</div>'
    ) : "";

    // Build Checklist + Passive/Ascendancy Notes
    const passivesHtml = (st.passive_milestones || []).map(p => '<li>' + esc(p) + '</li>').join("");
    const ascHtml = (st.ascendancy_order || []).map(a => '<div class="gem-chip main" style="display:block;margin-bottom:4px;">' + esc(a) + '</div>').join("");

    const chks = st.swap_checklist || [];
    let reqTotal = 0, reqDone = 0;
    const chkHtml = chks.map(c => {
      const k = "poe2guide:" + DATA.slug + ":" + st.stage_id + ":" + c.id;
      const done = lsGet(k);
      if (c.required) { reqTotal++; if (done) reqDone++; }
      return '<label class="chk-item"><input type="checkbox" data-k="' + esc(k) + '" ' + (done ? "checked" : "") + '><span>' + (c.required ? "<strong>[REQ]</strong> " : "") + esc(c.label) + '</span></label>';
    }).join("");
    const isLvl = isLevelingStage(st);
    const readyCls = (reqTotal > 0 && reqDone === reqTotal) ? "ready" : "pending";
    const readyPrefix = isLvl ? "Swap Readiness: " : "Setup Readiness: ";
    const readyTxt = reqTotal > 0 ? (readyPrefix + reqDone + " / " + reqTotal + " Required") : (isLvl ? "Stage Checklist" : "Build Checklist");
    const chkTitle = isLvl ? "Swap Checklist &amp; Ascendancy Order" : "Build Checklist &amp; Ascendancy";

    const checklistSectionHtml = (activeSection === "checklist") ? (
      '<div class="two-col">' +
        '<div class="subpanel" style="margin-bottom:0;"><h4>' + (isLvl ? 'Swap Checklist' : 'Build Checklist') + '</h4>' +
          (chks.length ? '<div class="chk-ready ' + readyCls + '">' + readyTxt + '</div>' + chkHtml : '<div style="font-size:12px;color:var(--muted-foreground);">No prerequisites listed.</div>') +
        '</div>' +
        '<div class="subpanel" style="margin-bottom:0;"><h4>Ascendancy &amp; Milestones</h4>' +
          (ascHtml ? '<div style="margin-bottom:8px;">' + ascHtml + '</div>' : '') +
          '<ul class="clean">' + passivesHtml + '</ul>' +
        '</div>' +
      '</div>'
    ) : (showCheck && (chks.length || ascHtml || passivesHtml) ? (
      '<details class="fold-card" style="margin-top:8px;">' +
        '<summary><span>' + chkTitle + '</span><span class="fold-summary-meta">' + esc(readyTxt) + ' &#9662;</span></summary>' +
        '<div class="fold-inner two-col">' +
          '<div>' + (chks.length ? chkHtml : '') + '</div>' +
          '<div>' + (ascHtml ? '<div style="margin-bottom:8px;">' + ascHtml + '</div>' : '') + '<ul class="clean">' + passivesHtml + '</ul></div>' +
        '</div>' +
      '</details>'
    ) : "");

    const notices = renderNoticesHtml(st);
    renderScores(st);
    const charLevel = Number((ls.character || {}).level || 0);
    const damageHtml = renderUpkeepHtml(st) + renderDamageProfilesHtml(st) + renderGapsHtml(st);
    const leveling = isLevelingStage(st);
    bodyEl.innerHTML =
      notices.top +
      startHtml +
      (charLevel ? '<div class="stats-caption">Example character: level ' + charLevel + ', wearing the gear shown below.</div>' : '') +
      '<div class="stats-grid">' +
        dpsBoxesHtml +
        '<div class="stat-box"><div class="stat-k">Crit Chance, Uses per Second</div><div class="stat-v">' + esc(crit) + ' &bull; ' + esc(spd) + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Life + Energy Shield</div><div class="stat-v">' + fmtNum(pool) + (dfn.energy_shield ? ' <span style="font-size:11px;color:var(--muted-foreground);">' + fmtNum(dfn.life) + ' + ' + fmtNum(dfn.energy_shield) + '</span>' : '') + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Biggest Hit Survived</div><div class="stat-v">' + hitText(hitOf("phys_max_hit")) + ' <span style="font-size:11px;color:var(--muted-foreground);">physical</span><div style="font-size:11px;color:var(--muted-foreground);">' + hitText(eleMh) + ' elemental, ' + hitText(chaosMh) + ' chaos</div></div></div>' +
        '<div class="stat-box"><div class="stat-k">Spirit</div><div class="stat-v">' + Math.round(spTot) + ' <span style="font-size:11px;color:var(--muted-foreground);">' + Math.round(spUnres) + ' free</span></div></div>' +
        '<div class="stat-box"><div class="stat-k">Resistances</div><div class="stat-v" style="font-size:12px;">' + resStr + '</div></div>' +
      '</div>' +
      howToPlaySectionHtml +
      (leveling
        ? levelingSectionHtml + skillsSectionHtml + gearSectionHtml + treeSectionHtml + checklistSectionHtml + damageHtml
        : damageHtml + treeSectionHtml + skillsSectionHtml + gearSectionHtml + levelingSectionHtml + checklistSectionHtml) +
      notices.bottom;

    bodyEl.querySelector('[data-open-steps]')?.addEventListener("click", () => {
      activeSection = "leveling";
      renderSectionPills();
      renderStage(true);
    });

    bodyEl.querySelectorAll('[data-toggle-step]').forEach(el => {
      el.addEventListener("click", () => {
        const sid = el.getAttribute("data-toggle-step");
        const card = bodyEl.querySelector('.lvl-step[data-step-id="' + sid + '"]');
        const currentlyOpen = card && !card.classList.contains("collapsed");
        expandedSteps[sid] = !currentlyOpen;
        renderStage(false);
      });
    });
    document.getElementById("btnToggleAllSteps")?.addEventListener("click", () => {
      expandAllSteps = !expandAllSteps;
      expandedSteps = {};
      renderStage(false);
    });

    bodyEl.querySelectorAll('input[type="checkbox"]').forEach(cb => {
      cb.addEventListener("change", () => {
        lsSet(cb.getAttribute("data-k"), cb.checked);
        renderStage(false);
      });
    });

    bodyEl.querySelectorAll('[data-role-filter]').forEach(btn => {
      btn.addEventListener("click", () => {
        roleFilter = btn.getAttribute("data-role-filter");
        renderStage(false);
      });
    });

    bodyEl.querySelectorAll('.gem-socket').forEach(btn => {
      const gName = btn.getAttribute("data-gem");
      const gm = GEM_META[gName] || {};
      const gTheme = "r-" + (gm.color || "hyb");
      btn.addEventListener("click", ev => {
        selectedGemKey = gName;
        bodyEl.querySelectorAll('.gem-socket').forEach(b => b.classList.toggle("selected", b.getAttribute("data-gem") === gName));
        showHoverTip(buildGemTipHtml(gName) + ASK_HINT, gTheme, ev);
      });
      btn.addEventListener("mouseenter", ev => {
        showHoverTip(buildGemTipHtml(gName) + ASK_HINT, gTheme, ev);
      });
      btn.addEventListener("mousemove", positionHoverTip);
      btn.addEventListener("mouseleave", hideHoverTip);
    });

    bodyEl.querySelectorAll('[data-wset]').forEach(btn => {
      btn.addEventListener("click", () => {
        activeWeaponSet = Number(btn.getAttribute("data-wset")) || 1;
        hideHoverTip();
        renderStage(false);
      });
    });

    document.getElementById("epToggleHead")?.addEventListener("click", () => {
      epExpanded = !epExpanded;
      hideHoverTip();
      renderStage(false);
    });

    bodyEl.querySelectorAll('[data-item-tip]').forEach(el => {
      const rk = el.getAttribute("data-item-tip");
      el.addEventListener("mouseenter", ev => {
        const it = hoverRegistry[rk];
        if (!it || it.rarity === "empty") return;
        showHoverTip(buildItemTipHtml(it) + ASK_HINT, "r-" + (it.rarity || "rare"), ev);
      });
      el.addEventListener("mousemove", positionHoverTip);
      el.addEventListener("mouseleave", hideHoverTip);
      el.addEventListener("click", ev => {
        if (ev.target.closest("a")) return;
        const it = hoverRegistry[rk];
        if (!it || it.rarity === "empty") return;
        const url = buildPoE2TradeUrl(it);
        if (url) window.open(url, "_blank", "noopener");
      });
    });

    if (showTree) {
      if (refitTree !== false) fitTreeCamera();
      else buildActiveGraph();
      drawTree();
      updateNodeInspector(selectedNodeId);
      wireTreeEvents();
    }
  }

  function renderVerify() {
    const tests = DATA.verificationTests || [];
    if (!tests.length) {
      verifyEl.innerHTML = '<div style="font-size:12px;color:var(--muted-foreground);">Nothing in this guide needs testing in the game: its numbers come from Path of Building.</div>';
      return;
    }
    verifyEl.innerHTML = tests.map(vt => {
      const k = "poe2guide:" + DATA.slug + ":verify:" + vt.id;
      const done = lsGet(k);
      return '<label class="chk-item"><input type="checkbox" data-vk="' + esc(k) + '" ' + (done ? "checked" : "") + '>' +
        '<div><strong>' + esc(vt.title) + '</strong> <span class="badge">' + esc(vt.risk_level) + ' risk</span>' +
        '<div style="color:var(--muted-foreground);margin-top:2px;">Test: ' + esc(vt.steps) + ' &rarr; Expected: ' + esc(vt.expected) + '</div></div></label>';
    }).join("");
    verifyEl.querySelectorAll('input[type="checkbox"]').forEach(cb => {
      cb.addEventListener("change", () => lsSet(cb.getAttribute("data-vk"), cb.checked));
    });
  }

  window.addEventListener("resize", () => {
    if (document.getElementById("treeCanvas")) drawTree();
  });

  // Ask your AI about one gem, item or passive: the question is copied together with the guide, the stage and what the page shows.
  function guideLink() {
    if (DATA.guideLink) return DATA.guideLink;
    if (/^https?:$/.test(location.protocol) && new URLSearchParams(location.search).get("g") === DATA.slug) {
      return location.origin + location.pathname + "?g=" + encodeURIComponent(DATA.slug);
    }
    return DATA.shareUrl || "";
  }
  function gemSubject(name) {
    const gm = GEM_META[name] || {};
    const st = DATA.stages[activeIdx] || {};
    const details = [];
    if (gm.type) details.push("Type: " + gm.type + (gm.tier > 0 ? " (tier " + gm.tier + ")" : "") + (gm.spirit > 0 ? ", " + gm.spirit + " Spirit" : ""));
    (st.skills || []).filter(s => (s.gems || []).includes(name)).forEach(s => {
      details.push("In the guide: " + (s.role || "Main") + " link " + (s.gems || []).join(" + ") + (s.weapon_set && s.weapon_set !== "Both" ? " (" + s.weapon_set + ")" : ""));
    });
    if (gm.desc) details.push("Gem text: " + gm.desc);
    return { kind: "gem", name: name, details: details, questions: gemQuestions(name, gm, st) };
  }
  // Questions that fit what was clicked: a support is not a main skill, a unique is not bought by its stats.
  function gemQuestions(name, gm, st) {
    const link = (st.skills || []).find(s => (s.gems || []).includes(name)) || {};
    const role = String(link.role || "Main");
    const head = (link.gems || [])[0];
    const where = "Where do I get it, and what gem level should it be at this stage?";
    if (gm.type === "Support" || (head && head !== name)) {
      const skill = head || "this skill";
      return ["What does this support add to " + skill + "?", "Is there a better support for " + skill + " at my level?", "Which supports should I add first when I have few sockets?"];
    }
    if (role === "Main") {
      return ["How do I play " + name + ": what do I press, and when?", "Why is " + name + " the main skill, and what makes it stronger?", "What should I change if it feels weak or runs out of mana?"];
    }
    if (gm.spirit > 0 || /buff|aura|minion/i.test(role + " " + (gm.type || ""))) {
      return ["What does " + name + " do for the build, and is it worth its Spirit?", "Do I need to press it, or does it stay on?", "What can I use instead if I am short on Spirit?"];
    }
    return ["When should I use " + name + " in my rotation?", "Is " + name + " worth a button, or can I skip it?", where];
  }
  function itemSubject(it) {
    const eq = it.eq || {}, gp = it.gp || {};
    const generic = /^(suggested|placeholder|any)\\b/i.test(it.displayName || "");
    const shown = (generic && it.baseName ? it.baseName : it.displayName) || it.baseName || "";
    const details = [];
    if (it.slotLabel) details.push("Slot: " + it.slotLabel);
    if (it.baseName && it.baseName !== shown) details.push("Base: " + it.baseName);
    if (it.rarity) details.push("Rarity: " + it.rarity);
    (eq.imp || []).concat(eq.mods || []).forEach(m => details.push(String(m)));
    if (eq.runes && eq.runes.length) details.push("Socketed: " + eq.runes.join(", "));
    if (gp.priority_stats && gp.priority_stats.length) details.push("The guide says to look for: " + gp.priority_stats.join("; "));
    return { kind: "item", name: shown || it.slotLabel || "item", details: details, questions: itemQuestions(it, shown) };
  }
  function itemQuestions(it, shown) {
    const slot = String(it.slotLabel || "");
    const name = shown || "this item";
    if (/flask|charm/i.test(slot)) {
      return ["When should I use " + name + ", and which mods matter on it?", "Is a different " + slot.replace(/\\s*\\d+$/, "").toLowerCase() + " better for this build?"];
    }
    if (String(it.rarity).toLowerCase() === "unique") {
      return ["What does " + name + " do for this build, and why this unique?", "What can I wear until I get it?", "Is it worth buying now, or later in the build?"];
    }
    if (/jewel/i.test(slot)) {
      return ["Which stats matter most on this jewel, in order?", "What should I look for when I buy one, and what is a fair price?"];
    }
    return ["Which stats matter most on my " + (slot || "item").toLowerCase() + ", in order?", "What should I look for when I buy one, and what is a fair price?", "Is my current one good enough, or what should I upgrade first?"];
  }
  function passiveSubject(n) {
    const state = getActiveTreeState();
    const info = getNodeTextDetails(n, state.attrMap);
    const details = [getNodeKindLabel(n) + (state.activeSet.has(n.id) ? ", taken in this stage" : ", not taken in this stage")].concat(info.stats || []);
    return { kind: "passive", name: info.title, details: details, questions: passiveQuestions(n, state.activeSet.has(n.id)) };
  }
  function passiveQuestions(n, taken) {
    if (n.kind === 4) return taken ? ["What jewel should go in this socket?", "Is this socket worth the points it takes?"] : ["Would a jewel socket here be worth the points?"];
    if (n.kind === 1) return taken ? ["Why does the guide take this attribute here?", "Should it be a different attribute for my gear?"] : ["Would I need this attribute for my gems or gear?"];
    if (n.isAsc) return taken ? ["What does this ascendancy passive do for the build?", "In what order should I take my ascendancy passives?"] : ["Why does the guide skip this ascendancy passive?", "Would it be better than one the guide takes?"];
    if (n.kind === 3) return taken ? ["What does this keystone change, and what are its downsides here?", "What should I watch out for after taking it?"] : ["Would this keystone work with the build?", "Why does the guide skip it?"];
    if (!taken) return ["Would this passive help the build, and what would I give up for it?", "Why does the guide skip this passive?"];
    return ["What does this passive do for the build?", "Is it worth the points, or what could I take instead?"];
  }
  const ASK_QUESTIONS = {
    gem: ["What does this gem do, and why is it in this build?", "Is there a better or cheaper choice at this stage?", "Where do I get it, and what level should it be?"],
    item: ["Why does the build want this item, and which stats matter most?", "What should I look for when I buy one, and what is a fair price?", "What can I use until I find a good one?"],
    passive: ["What does this passive do for the build?", "Is it worth the points, or what could I take instead?"],
  };
  function askText(subject, question) {
    const st = DATA.stages[activeIdx] || {};
    const main = (((st.skills || []).find(s => (s.role || "Main") === "Main") || {}).gems || [])[0];
    const who = [DATA.baseClass, DATA.ascendancy].filter(Boolean).join(" / ");
    const link = guideLink();
    return [
      'I am following the Path of Exile 2 build guide "' + (DATA.title || DATA.slug) + '"' + (who ? " (" + who + ")" : "") + ".",
      link ? "Guide: " + link : "Saved guide: " + DATA.slug,
      "Stage: " + (st.label || "") + (st.level_range ? " (" + st.level_range + ")" : "") + (main ? ". Main skill: " + main : "") + ".",
      "",
      "About this " + subject.kind + ": " + subject.name,
    ].concat(subject.details.map(d => "- " + d), [
      "",
      "My question: " + (question || ""),
      "",
      "If you have the poe2-theorycraft tools, " + (link ? "open the guide with import_build_guide('" + link + "')" : "find the guide with list_saved_guides") + " and check your answer in Path of Building.",
    ]).join("\\n");
  }
  let askMode = false;
  let askOpenedAt = 0;
  const ASK_HINT = '<div class="poe-tip-ask">Right-click to ask your AI about this</div>';
  // The viewer can mount another guide on the same page: drop the last guide's menu and listeners first.
  if (typeof window.__askCleanup === "function") window.__askCleanup();
  const askAbort = new AbortController();
  const askOpts = { signal: askAbort.signal };
  const askMenuEl = document.createElement("div");
  window.__askCleanup = () => { askAbort.abort(); askMenuEl.remove(); document.body.classList.remove("ask-mode"); };
  askMenuEl.className = "ask-menu";
  askMenuEl.setAttribute("role", "menu");
  askMenuEl.hidden = true;
  document.body.appendChild(askMenuEl);
  function closeAsk() { askMenuEl.hidden = true; }
  function openAsk(subject, x, y) {
    hideHoverTip();
    const qs = subject.questions || ASK_QUESTIONS[subject.kind] || [];
    askMenuEl.innerHTML =
      '<div class="ask-menu-head">Ask your AI about <strong>' + esc(subject.name) + '</strong></div>' +
      qs.map((q, i) => '<button type="button" role="menuitem" data-ask="' + i + '">' + esc(q) + '</button>').join("") +
      '<button type="button" role="menuitem" data-ask="own">My own question&hellip;</button>' +
      '<div class="ask-menu-foot">Copies the question with this guide and stage. Paste it into your AI chat.</div>';
    askMenuEl.hidden = false;
    const r = askMenuEl.getBoundingClientRect();
    askMenuEl.style.left = Math.max(8, Math.min(x, window.innerWidth - r.width - 8)) + "px";
    askMenuEl.style.top = Math.max(8, Math.min(y, window.innerHeight - r.height - 8)) + "px";
    askOpenedAt = Date.now();
    askMenuEl.querySelectorAll("[data-ask]").forEach(b => b.addEventListener("click", async () => {
      const k = b.getAttribute("data-ask");
      closeAsk();
      if (await copyText(askText(subject, k === "own" ? "" : qs[Number(k)]), "the question")) {
        showToast(k === "own" ? "Copied. Paste it into your AI chat and type your question at the end." : "Copied. Paste it into your AI chat.");
      }
    }));
    const first = askMenuEl.querySelector("button");
    if (first) first.focus();
  }
  function askSubjectAt(target) {
    if (!target || !target.closest) return null;
    const gemBtn = target.closest(".gem-socket");
    if (gemBtn) return gemSubject(gemBtn.getAttribute("data-gem"));
    const itemEl = target.closest("[data-item-tip]");
    const it = itemEl ? hoverRegistry[itemEl.getAttribute("data-item-tip")] : null;
    return it && it.rarity !== "empty" ? itemSubject(it) : null;
  }
  document.addEventListener("contextmenu", e => {
    const subject = askSubjectAt(e.target);
    if (!subject) return;
    e.preventDefault();
    openAsk(subject, e.clientX, e.clientY);
  }, askOpts);
  document.addEventListener("click", e => {
    if (!askMenuEl.hidden && !askMenuEl.contains(e.target) && Date.now() - askOpenedAt > 300) closeAsk();
    if (!(askMode || e.altKey)) return;
    const subject = askSubjectAt(e.target);
    if (!subject) return;
    e.preventDefault();
    e.stopPropagation();
    openAsk(subject, e.clientX, e.clientY);
  }, { capture: true, signal: askAbort.signal });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !askMenuEl.hidden) closeAsk(); }, askOpts);
  window.addEventListener("scroll", () => { if (!askMenuEl.hidden && Date.now() - askOpenedAt > 300) closeAsk(); }, { passive: true, signal: askAbort.signal });
  document.getElementById("btnAskMode")?.addEventListener("click", ev => {
    askMode = !askMode;
    ev.currentTarget.setAttribute("aria-pressed", String(askMode));
    ev.currentTarget.textContent = "Ask mode: " + (askMode ? "on" : "off");
    document.body.classList.toggle("ask-mode", askMode);
    showToast(askMode ? "Ask mode on: click or tap a gem, item or passive to ask your AI about it." : "Ask mode off.");
  }, askOpts);

  renderTabs();
  renderSectionPills();
  renderStage(true);
  renderVerify();
})();
</script>
</body>
</html>
"""


def render_guide_html(spec: BuildGuideSpec, share_code: str, embed_mode: bool = False) -> str:
    """Render a self-contained Maxroll-style interactive guide + passive tree HTML page."""
    agent_snippet = format_agent_share_snippet(spec, share_code)
    scorecard = guide_scorecard(spec)
    confidence_note = damage_confidence_note(spec)

    cls_slug = re.sub(r"[^a-z]+", "", (spec.base_class or "").lower())
    asset_base = (
        "https://2kew.github.io/poe2-theorycraft-mcp/assets/tree/"
        if embed_mode
        else "./assets/tree/"
    )
    tree_assets = {
        "frameUrl": f"{asset_base}frame.webp",
        "skillsUrl": f"{asset_base}skills.webp",
        "groupBgUrl": f"{asset_base}group-background.webp",
        "classBgUrl": f"{asset_base}background-{cls_slug}.webp" if cls_slug else "",
        "frameDataUri": "" if embed_mode else _inline_tree_asset_data_uri("frame.webp"),
        "skillsDataUri": "" if embed_mode else _inline_tree_asset_data_uri("skills.webp"),
        "groupBgDataUri": "" if embed_mode else _inline_tree_asset_data_uri("group-background.webp"),
        "classBgDataUri": "" if (embed_mode or not cls_slug) else _inline_tree_asset_data_uri(f"background-{cls_slug}.webp"),
    }

    share_url = format_guide_share_url(spec)
    base_names_desc = _load_sorted_base_names()
    equipped_by_stage = [
        _extract_pob_equipped_items(st.pob_code, base_names_desc=base_names_desc)
        if st.pob_code else (st.live_stats or {}).get("view_gear", {"slots": {}, "jewels": []})
        for st in spec.stages
    ]
    embed_share_code = share_code
    if embed_mode and "#" in share_url:
        embed_share_code = share_url.split("#", 1)[1]
    eff_snippet = format_agent_share_snippet(spec, embed_share_code) if embed_mode else agent_snippet
    agent_prefix = eff_snippet[: -len(embed_share_code)] if embed_share_code and eff_snippet.endswith(embed_share_code) else ""

    tree_payload = build_guide_tree_payload(spec)
    if embed_mode and isinstance(tree_payload.get("nodeGameIds"), dict):
        keep_ids: set[str] = set()
        for ts in tree_payload.get("stages") or []:
            for nid in (ts.get("allocated") or []) + (ts.get("ascAllocated") or []):
                keep_ids.add(str(nid))
        tree_payload["nodeGameIds"] = {k: v for k, v in tree_payload["nodeGameIds"].items() if k in keep_ids}

    payload = {
        "slug": spec.slug,
        "title": spec.title,
        "baseClass": spec.base_class,
        "ascendancy": spec.ascendancy,
        "shareCode": embed_share_code,
        "shareUrl": share_url,
        "agentPrefix": agent_prefix,
        "agentSnippet": "" if agent_prefix else eff_snippet,
        "howToPlay": getattr(spec, "how_to_play", {}) or {},
        "tradeLeague": current_league(),
        "selfFound": bool(spec.player_limits.get("self_found")),
        "stages": [_compact_stage_for_ui(st) for st in spec.stages],
        "verificationTests": [vt.model_dump() for vt in spec.verification_tests],
        "validationFindings": spec.validation_findings,
        "scorecard": scorecard,
        "tree": tree_payload,
        "treeAssets": tree_assets,
        "gemMeta": _build_gem_meta_map(spec, inline_icons=(not embed_mode)),
        "itemMeta": _build_item_meta_map(spec, equipped_by_stage, inline_icons=(not embed_mode)),
        "equippedByStage": equipped_by_stage,
    }

    if embed_mode:
        # Keep embedded guides small without dropping any visible nodes or connections.
        if embed_share_code and share_url.endswith(embed_share_code):
            payload["shareUrlPrefix"] = share_url[:-len(embed_share_code)]
            del payload["shareUrl"]
        main = tree_payload.get("main") or {}
        if main.get("nodes") and main.get("edges"):
            try:
                geometry = b"".join(struct.pack(">Hhh", *n[:3]) for n in main["nodes"])
                geometry += b"".join(struct.pack(">HHb", *e) for e in main["edges"])
            except struct.error:
                pass  # Preserve ordinary JSON for future trees outside the compact ranges.
            else:
                tree_payload["main"] = {**main, "nodes": [n[3:] for n in main["nodes"]],
                                        "edges": [], "geometry": base64.b64encode(geometry).decode("ascii")}

    tags_html = "".join(f'<span class="badge">{html.escape(t)}</span>' for t in spec.playstyle_tags)
    pivot_badge = (
        f'<span class="badge accent">Optional Pivot: {html.escape(spec.endgame_pivot_ascendancy)}</span>'
        if spec.endgame_pivot_ascendancy
        else ""
    )

    mech_li = "".join(f"<li>{html.escape(m)}</li>" for m in spec.mechanic_proof) or "<li>The author wrote no proof for this build. Its numbers are Path of Building's.</li>"
    pros_li = "".join(f"<li>{html.escape(p)}</li>" for p in spec.pros)
    cons_li = "".join(f"<li>{html.escape(c)}</li>" for c in spec.cons)
    hero_mech_text = (getattr(spec, "core_mechanic", "") or spec.overview or "").strip()
    hero_mech_html = (
        f'<div class="hero-mechanic"><span class="hero-mechanic-lbl">Core Mechanic</span>{html.escape(hero_mech_text)}</div>'
        if hero_mech_text
        else ""
    )
    has_leveling_stage = any(
        re.search(r"campaign|level|act", str(getattr(st, "stage_type", "") or ""), re.I)
        for st in spec.stages
    )
    if len(spec.stages) <= 1:
        main_section_title = "Passive Tree, Skill Links & Gear"
    elif has_leveling_stage:
        main_section_title = "Passive Skill Tree, Gem Links & Progression"
    else:
        main_section_title = "Endgame Setup, Passive Tree & Gear"

    replacements = {
        "__THEME_CSS__": "" if embed_mode else _THEME_CSS,
        "__SHELL_CSS__": _SHELL_EMBED_CSS if embed_mode else _SHELL_FULL_CSS,
        "__EXTRA_CSS__": _EXTRA_CSS,
        "__TITLE_ESC__": html.escape(spec.title),
        "__SUBTITLE_ESC__": html.escape(spec.subtitle or spec.overview[:160]),
        "__HERO_MECHANIC_HTML__": hero_mech_html,
        "__MAIN_SECTION_TITLE__": main_section_title,
        "__PATCH_ESC__": html.escape(patch_label(spec.patch)),
        "__CLASS_ESC__": html.escape(spec.base_class),
        "__ASC_ESC__": html.escape(spec.ascendancy),
        "__BUDGET_HTML__": f'<span class="badge">Cost: {html.escape(budget_label(spec.budget))}</span>' if spec.budget else "",
        "__PIVOT_BADGE__": pivot_badge,
        "__TAGS_HTML__": tags_html,
        "__OVERVIEW_ESC__": html.escape(spec.overview) + (
            '</p><p class="damage-confidence" style="margin:0 0 10px 0;font-size:12.5px;color:var(--warning, #e6a23c);">'
            f"<strong>Damage confidence:</strong> {html.escape(confidence_note)}" if confidence_note else ""),
        "__MECH_LI__": mech_li,
        "__PROS_LI__": pros_li,
        "__CONS_LI__": cons_li,
        "__DATA_JSON__": _safe_json_for_script(payload),
    }

    doc = _HTML_TEMPLATE
    for k, v in replacements.items():
        doc = doc.replace(k, v)
    if embed_mode:
        doc = re.sub(r"\n[ \t]+", "\n", doc)  # indentation is about 5% of the embed's size budget
    return doc


def _md_text(val: Any) -> str:
    """One-line text for a Markdown list item."""
    items = val if isinstance(val, (list, tuple)) else [val]
    return "; ".join(" ".join(str(v).split()) for v in items if v not in (None, ""))


def _md_dps(val: Any) -> str:
    return f"`{val:,.1f}` DPS" if is_valid_dps(val) else "not modeled"


def _md_range(val: Any) -> str:
    low, high = gap_range(val) or (0, 0)
    shown = [f"{n:.2g}" if n < 10 else f"{n:,.0f}" for n in (low, high)]
    return " to ".join(dict.fromkeys(shown))


def _md_gap_status(gap: dict[str, Any], profiles: dict[str, Any]) -> str:
    figure = gap.get("counted_in")
    if figure in DAMAGE_PROFILE_KEYS and figure_range(profiles.get(figure)) and gap_range(gap.get("adds")):
        return f"About {_md_range(gap['adds'])} of the {figure} figure."
    return "Not in any figure."


def _damage_markdown(st: Any) -> list[str]:
    """Labeled damage profiles, or the nonzero PoB2 metrics by name when none were authored."""
    audit = (confident_audit(getattr(st, "feel_audit", None), st) or {}).get("dps") or {}
    resource = []
    if audit.get("sustained_summary"):
        resource.append("- **Resource check** " + _md_text(audit["sustained_summary"]))
        resource.extend("  - " + _md_text(note) for note in audit.get("sustained_assumptions") or [])
    if note := (((st.live_stats or {}).get("setup_check") or {}).get("mapping") or {}).get("summary"):
        resource.append("- **Mapping** " + _md_text(note))
    profiles = [(k, st.damage_profiles[k]) for k in DAMAGE_PROFILE_KEYS if st.damage_profiles.get(k)]
    if profiles:
        lines = ["- **Damage Estimates:**"]
        for key, p in profiles:
            what = ", ".join(t for t in (_md_text(p.get("skill")), _md_text(p.get("variant"))) if t)
            enemy = f" vs {_md_text(p['enemy'])}" if p.get("enemy") else ""
            burst = not is_valid_dps(p.get("dps")) and damage_range(p.get("total_damage"))
            amount = f"about `{_md_range(burst)}` damage per combo" if burst else _md_dps(p.get("dps"))
            confidence = profile_confidence(p, st.live_stats)
            tag = f" ({CONFIDENCE_LABELS[confidence]})" if confidence in ("estimate", "recorded", "unverified") or (confidence == "unknown" and amount != "not modeled") else ""
            lines.append(f"  - **{key.title()}{tag}:** {amount}{f' — {what}' if what else ''}{enemy}")
            skill, stale = unmeasured_mana_claims(p, st.live_stats)
            mark = (lambda text: f" **[{unverified_mana_mark(skill)}]**" if str(text) in stale else "") if stale else (lambda text: "")
            listed = p.get("assumptions") if isinstance(p.get("assumptions"), list) else [p.get("assumptions")]
            if assumes := "; ".join(_md_text(a) + mark(a) for a in listed if _md_text(a)):
                lines.append(f"    - Assumes: {assumes}")
            lines.append(f"    - Method: {(_md_text(p.get('method')) + mark(p.get('method'))) if _md_text(p.get('method')) else 'not stated'}")
        return lines + resource
    off = (st.live_stats or {}).get("offense", {})
    if off.get("main_skill_name") in CYCLE_SKILLS:
        return ["- **Cycle DPS** Unverified. A timed rotation is required."] + resource
    metrics = [
        f"{label} `{off[key]:,.1f}`"
        for key, label in (
            ("combined_dps", "Combined DPS"),
            ("full_dps", "Full DPS"),
            ("total_dps", "Hit DPS"),
            ("total_dot_dps", "DoT DPS"),
            ("poison_dps", "Poison DPS"),
        )
        if is_valid_dps(off.get(key))
    ]
    return [f"- **PoB2 Damage Metrics:** {' | '.join(metrics) if metrics else 'not modeled'}", *resource]


def _step_scope(step: dict[str, Any]) -> list[str]:
    """Stage ids or labels a rotation step is limited to; empty means every stage."""
    raw = step.get("stages") or step.get("stage") or []
    return [str(s).strip() for s in (raw if isinstance(raw, (list, tuple)) else [raw])]


def _rotation_markdown(spec: BuildGuideSpec, steps: list[Any]) -> list[str]:
    labels = {st.stage_id: st.label for st in spec.stages}
    # "Both" only says something when another skill is tied to one set.
    uses_sets = any(re.search("[12]", str(sk.weapon_set or "")) for st in spec.stages for sk in st.skills)
    lines = []
    for idx, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            lines.append(f"{idx}. {step}")
            continue
        sk = step.get("skill") or ""
        ws = f" [{step['weapon_set']}]" if step.get("weapon_set") and uses_sets else ""
        head = f"**{sk}**{ws}: " if sk else ""
        scope = ", ".join(labels.get(s, s) for s in _step_scope(step))
        note = (f"[{scope} only] " if scope else "") + ("[Optional] " if step.get("optional") is True else "")
        lines.append(f"{idx}. {head}{note}{step.get('detail', '')}")
    return lines


def player_note(finding: dict[str, Any]) -> str:
    """What a check result means for someone following the guide, or "" when only its author can act on it."""
    message, code = str(finding.get("message") or ""), finding.get("code")
    if code == "custom_modifiers_active":
        typed = message.split("Typed in: ", 1)[1].rstrip(".") if "Typed in: " in message else ""
        return "This guide's author changed the Path of Building numbers by hand here" + (f" ({typed})" if typed else "") + ", so the numbers can differ from your own character."
    if code == "damage_best_case":
        return "Path of Building counts every hit of this skill on one enemy. Against a single boss part of it misses, so the damage shown is a best case."
    if finding.get("severity") == "error" or code in ("feel_audit_failed", "passive_point_budget", "partial_guide"):
        return message
    if code == "unmeasured_headline_damage" and (m := re.search(r"claims ([\d,]+) damage, above the ([\d,]+)", message)):
        return f"A damage number in this guide's text ({m[1]}) was not measured. Path of Building measured at most {m[2]}."
    if code == "unmeasured_headline_damage" and (m := re.search(r"claims ([\d,]+) damage, but no tool measured", message)):
        return f"A damage number in this guide's text ({m[1]}) was not measured. No tool measured this build's damage."
    if code == "unmeasured_defense_claim" and (m := re.search(r"claims a max hit of ([\d,]+), but PoB2 measured at most ([\d,]+)", message)):
        return f"The text claims a max hit of {m[1]}, but Path of Building measured {m[2]}. Plan around {m[2]}."
    if code == "unmeasured_mechanic_claim":
        return "Counts of Impales or charges and triggered effects in this guide's text are estimates from the game's rules. Nobody has recorded them in the game."
    if code == "unpriced_budget_claim":
        return "The cost described in this guide was not checked against trade prices."
    if code == "price_claim_mismatch":
        return "A price in this guide's text does not match its priced purchases. Treat the cost as unchecked."
    if code == "unmeasured_mana_claim" and ".damage_profiles." in str(finding.get("path") or "") and (m := re.search(r"0 mana per use for ([^,]+),", message)):
        return (f"A damage figure in this guide counts mana for {m[1]} that Path of Building did not measure (it reads 0). "
                "Its mana and timing are unverified. Watch your mana in the first fights.")
    if code == "unmeasured_mana_claim":
        return "The text says mana keeps up, but that is an estimate: nothing measured the mana this rotation spends. Watch your mana in the first fights."
    if code == "profile_unverified" and (m := re.match(r"The (\w+) figure", message)):
        return f"The {m[1]} damage on this stage is an estimate or unknown. Nobody has measured it in the game."
    if code == "damage_gap_unanswered" and (m := re.search(r"damage \(([^)]+)\)", message)):
        what = {"Extra hits": "some extra hits", "Speed": "some speed bonuses", "Damage": "some damage bonuses", "Critical Hits": "some critical hit bonuses"}
        return f"The damage shown does not include {what.get(m[1], f'this build{chr(39)}s {m[1]}')}."
    if code in ("unverified_modifier", "unknown_unique") and (m := re.match(r"'([^']+(?:'[^']+)*?)' (?:has|is)", message)):
        return f"We could not confirm the stats of '{m[1]}'. Check it in the game before you buy."
    return ""


BUDGET_LABELS = {
    "league_start": "cheap, works on day one",
    "budget": "cheap",
    "mid_budget": "medium",
    "high_budget": "expensive",
    "mirror": "extremely expensive",
}


def budget_label(budget: str) -> str:
    """The cost in words a new player knows. A guide's own wording is kept."""
    return BUDGET_LABELS.get(budget.strip().lower().replace("-", "_").replace(" ", "_"), budget)


def patch_label(patch: Any) -> str:
    """The game version without words around it: the page already says "Patch"."""
    text = str(patch or "").strip()
    return re.sub(r"^patch\s+", "", text, flags=re.I) or text


# Shown on campaign stages: a first-time player meets these words on every line of a leveling guide.
GLOSSARY: tuple[tuple[str, str], ...] = (
    ("Skill Gem", "An attack or spell you can use. You find an Uncut Skill Gem, use it, and pick a skill from the list. The level of the uncut gem is the level of the skill."),
    ("Support Gem", "An upgrade placed in the sockets of one Skill Gem. It changes that skill only and is not a button."),
    ("Spirit", "A fixed budget for skills that stay switched on. It does not drain in a fight. Each of these skills keeps part of it for as long as it is on."),
    ("Passive tree", "The big web of bonuses. You get one point per level and more from quests. Type a name from this guide into its search box to find it."),
    ("Ascendancy", "A specialisation of your class with its own small tree. You unlock it by finishing your first Trial of Ascendancy."),
    ("Weapon Set", "You can wear two sets of weapons and tie skills to one of them. The game swaps to the right set when you use the skill."),
    ("Flask and Charm", "Flasks refill life or mana when you press their key, and recharge as you kill. Charms go off by themselves, for example when you get frozen."),
    ("Resistance", "Cuts fire, cold, lightning or chaos damage, normally up to 75%. The game lowers it as you get further, so keep finding more on your gear."),
    ("Energy Shield", "A second health bar that is used up before life. It comes back when you have not been hit for a moment."),
    ("Dodge roll", "The quick roll that gets you out of the way of attacks. Use it when a boss winds up a big hit."),
    ("DPS", "Damage per second. Useful for comparing two setups, not a promise of what you will see in a fight."),
)


# The clicks behind the advice, so that each guide does not have to explain them again.
FIRST_STEPS: tuple[tuple[str, str], ...] = (
    ("Learn a skill", "Right-click an Uncut Skill Gem in your inventory (I) and choose the skill. Then open the skills panel (G) and make sure the skill is on one of your action buttons."),
    ("Make a skill stronger", "Right-click an uncut gem of a higher level and choose the skill you already have. The skill goes up to that level. You do not need a second copy."),
    ("Add a support", "Right-click an Uncut Support Gem and choose the support. Put it in one of the small sockets next to the skill in the skills panel (G), not in your gear. Each skill starts with two of these sockets. Jeweller's Orbs add more."),
    ("Switch on an always-on skill", "Find it in the skills panel (G) and right-click it. If it will not switch on, you need more free Spirit. The campaign bosses that give Spirit are named in the steps."),
    ("Spend passive points", "Open the passive tree (P). A point can only go next to one you already have, so walk towards the names in this guide. On the small Attribute points, choose the attribute your next gem or item asks for. The Hooded One in town takes points back for gold."),
    ("Choose an Ascendancy", "A quest in Act 2 leads to your first Trial of Ascendancy. Finish the trial and use the altar at the end. If you fail, you can try again."),
    ("Judge an item", "For a weapon, compare the damage per second shown on it. For armour, look for life and for the resistance that is furthest below 75%. Your resistances are on the character sheet (C)."),
    ("Open your first map", "After the campaign, put a Waystone into the Map Device and pick a map next to where you are on the Atlas. Start with the lowest tier you have."),
    ("Keys", "On a PC, Space rolls, 1 drinks the life flask and 2 the mana flask unless you changed them. The options menu lists every key."),
)
_HTML_TEMPLATE = _HTML_TEMPLATE.replace("__GLOSSARY_JSON__", json.dumps(GLOSSARY)).replace("__FIRST_STEPS_JSON__", json.dumps(FIRST_STEPS)).replace("__SCORE_AXES_JSON__", json.dumps(_RADAR_AXES))


def _max_hit_text(value: Any) -> str:
    """PoB2 gives no number when the character is immune, e.g. to chaos with Chaos Inoculation."""
    return "immune" if value is None else f"{float(value):,.0f}"


def _scorecard_text(text: Any) -> str:
    """The scorecard calls its input "effective DPS"; name it so it is not read as another damage estimate."""
    return re.sub(r"\beffective DPS\b", "scorecard DPS (PoB2 metric used for grading)", str(text or ""), flags=re.I)


def render_guide_markdown(spec: BuildGuideSpec, share_code: str) -> str:
    """Render a clean Markdown build guide matching the Maxroll schema."""
    sc = guide_scorecard(spec)
    confidence_note = damage_confidence_note(spec)
    lines = [
        f"# {spec.title}",
        "",
        f"**Patch:** {patch_label(spec.patch)} | **Class:** {spec.base_class} -> {spec.ascendancy} | {f'**Cost:** {budget_label(spec.budget)} | ' if spec.budget else ''}**Feel Grade:** {_grade_words(sc, 'A')}",
        "",
        spec.overview,
        "",
        *([f"> **Damage confidence:** {confidence_note}", ""] if confidence_note else []),
        "## Feel & Playability Scorecard",
        f"- Verdict: {sc.get('verdict', '')}",
    ]
    for key, label in _RADAR_AXES:
        entry = (sc.get("scores") or {}).get(key) or {}
        score = "not graded" if entry and entry.get("score", 0) is None else f"{entry.get('score', 0)}/10"
        lines.append(f"- **{label}:** {score} — {_scorecard_text(entry.get('note'))}")

    if spec.mechanic_proof:
        lines.extend(["", "## Why It Works (Mechanic Proof)"])
    for m in spec.mechanic_proof:
        lines.append(f"- {m}")

    htp = getattr(spec, "how_to_play", None) or {}
    if isinstance(htp, dict) and (htp.get("mapping") or htp.get("bossing")):
        lines.extend(["", "## How to Play (Mapping & Bossing Rotations)"])
        if htp.get("mapping"):
            lines.append("### Mapping Rotation")
            lines.extend(_rotation_markdown(spec, htp["mapping"]))
        if htp.get("bossing"):
            lines.append("### Boss Damage Rotation")
            lines.extend(_rotation_markdown(spec, htp["bossing"]))
        if htp.get("tips"):
            lines.append("### Key Rotation Tips")
            for tip in htp["tips"]:
                lines.append(f"- {tip}")

    if spec.validation_findings:
        lines.extend(["", "## Know Before You Build"])
        notes = [(f, f["player"] if "player" in f else str(f.get("message") or "")) for f in spec.validation_findings]
        for text in dict.fromkeys(("**Problem:** " if f.get("severity") == "error" else "") + _md_text(note) for f, note in notes if note):
            lines.append(f"- {text}")

    for st in spec.stages:
        ls = st.live_stats or {}
        dfn = ls.get("defense", {})
        scen = getattr(st, "scenarios", {}) or {}
        map_s = scen.get("mapping") or {}
        boss_s = scen.get("boss_sustained") or {}
        amb_s = scen.get("ambush_burst") or {}
        lines.extend(
            [
                "",
                f"## {st.label} ({st.level_range})" + (" [SIMULATION ONLY]" if st.simulation_only else ""),
                *(
                    ["> **Simulation only.** This stage uses hypothetical gear. Do not treat it as a shopping list.", ""]
                    if st.simulation_only
                    else []
                ),
                st.summary,
                *_damage_markdown(st),
                f"- **Stats:** Life `{dfn.get('life', 0):.0f}` | ES `{dfn.get('energy_shield', 0):.0f}` | Spirit `{dfn.get('spirit', 0):.0f}` ({dfn.get('spirit_unreserved', 0):.0f} free) | Phys Max Hit `{_max_hit_text(dfn.get('phys_max_hit', 0))}` | Chaos Max Hit `{_max_hit_text(dfn.get('chaos_max_hit', 0))}`",
                f"- **Resists (F/C/L/Ch):** `{dfn.get('fire_res', 0):.0f}% / {dfn.get('cold_res', 0):.0f}% / {dfn.get('lightning_res', 0):.0f}% / {dfn.get('chaos_res', 0):.0f}%`",
            ]
        )
        if st.mechanic_upkeep:
            lines.append("- **Keep These Active:**")
            for u in st.mechanic_upkeep:
                mechanic, source, action, when = (_md_text(u.get(k)) for k in UPKEEP_FIELDS)
                lines.append(f"  - **{mechanic}:** {action}{f' ({when})' if when else ''}. Source: {source or 'not stated'}")
        if st.damage_gaps:
            lines.append("- **Damage Path of Building Does Not Count:**")
            for g in st.damage_gaps:
                mechanic, effect, handled = (_md_text(g.get(k)) for k in GAP_FIELDS[:3])
                lines.append(f"  - **{mechanic}:** {effect} {_md_gap_status(g, st.damage_profiles)} {handled}")
        if (map_s or boss_s or amb_s) and ((st.live_stats or {}).get("offense") or {}).get("main_skill_name") not in CYCLE_SKILLS:
            scen_parts: list[str] = []
            if map_s:
                scen_parts.append(f"Mapping Clear {_md_dps(map_s.get('combined_dps'))}" + (f" (Full w/ triggers `{map_s['full_dps']:,.1f}`)" if is_valid_dps(map_s.get("full_dps")) else ""))
            if boss_s:
                scen_parts.append(f"Boss Sustained ({boss_s.get('enemy_is_boss', 'Boss')}) {_md_dps(boss_s.get('combined_dps'))}")
            if amb_s:
                scen_parts.append(f"{amb_s.get('stat_set_label', 'Ambushing')} Burst {_md_dps(amb_s.get('combined_dps'))}")
            lines.append(f"- **Scenario Breakdown:** " + " | ".join(scen_parts))
        if getattr(st, "easy_upgrades", None):
            lines.append("- **Easy Upgrades & Quick Wins:**")
            for u in st.easy_upgrades:
                lines.append(f"  - {u}")
        if getattr(st, "kept_on_purpose", None):
            lines.append("- **Kept on purpose:**")
            for k, v in st.kept_on_purpose.items():
                lines.append(f"  - {k}: {v}")
        if getattr(st, "leveling_steps", None):
            is_lvl_st = bool(re.search(r"campaign|level|act", str(getattr(st, "stage_type", "") or ""), re.I))
            lines.append("- **Step-by-Step Leveling Walkthrough:**" if is_lvl_st else "- **Upgrade Roadmap:**")
            for idx, lv in enumerate(st.leveling_steps, 1):
                z = f" ({lv.zone_or_quest})" if lv.zone_or_quest else ""
                lines.append(f"  - [ ] **{idx}. {lv.level}{z} — {lv.headline}**")
                if lv.uncut_picks:
                    lines.append(f"    - Uncut Gems: {'; '.join(lv.uncut_picks)}")
                if lv.socket_changes:
                    lines.append(f"    - Socket/Link: {'; '.join(lv.socket_changes)}")
                if lv.gem_levels:
                    lines.append(f"    - Gem levels at step start: {', '.join(f'{g} {n}' for g, n in lv.gem_levels.items())}")
                if lv.gear_bases:
                    lines.append(f"    - Wearing at step start: {', '.join(lv.gear_bases)}")
                if lv.passive_tip:
                    lines.append(f"    - Passives Next: {re.sub(r'^next:\s*', '', lv.passive_tip, flags=re.I)}")
                if lv.gear_or_vendor_tip:
                    lines.append(f"    - Vendor/Gear: {lv.gear_or_vendor_tip}")
                if lv.combat_tip:
                    lines.append(f"    - Rotation: {lv.combat_tip}")
        if st.skills:
            lines.append("- **Skill Links:**")
            for sk in st.skills:
                note_part = f" — {sk.notes}" if sk.notes else ""
                lines.append(f"  - *{sk.label}* ({sk.role}): {', '.join(sk.gems)}{note_part}")
        if st.passive_milestones:
            lines.append("- **Passive Milestones:**")
            for pm in st.passive_milestones:
                lines.append(f"  - {pm}")
        if st.ascendancy_order:
            lines.append("- **Ascendancy Order:**")
            for asc in st.ascendancy_order:
                lines.append(f"  - {asc}")
        if st.gear_priorities:
            lines.append("- **Gear & Rune Priorities:**")
            for g in st.gear_priorities:
                base_str = g.target_base or g.unique_option or "Rare"
                if g.target_base and g.unique_option:
                    worn = {str(e.get("name") or "").split(",")[0].lower() for e in ((st.live_stats or {}).get("equipment") or {}).values()}
                    used = g.unique_option.lower() in worn
                    base_str = f"{g.unique_option} ({g.target_base})" if used else f"{g.target_base}, or the unique {g.unique_option}"
                stats_str = ", ".join(g.priority_stats) if g.priority_stats else "-"
                rune_str = f" | Rune: {g.rune_or_soul_core}" if g.rune_or_soul_core else ""
                lines.append(f"  - **{g.slot}:** {base_str} [{stats_str}]{rune_str}")
        if st.swap_checklist:
            lines.append("- **Checklist:**")
            for c in st.swap_checklist:
                req = "[REQUIRED] " if c.required else ""
                lines.append(f"  - [ ] {req}{c.label}")

    if spec.verification_tests:
        lines.extend(["", "## 2-Minute In-Game Verification Checklist"])
        for vt in spec.verification_tests:
            lines.append(f"- **{vt.title}** ({vt.risk_level} risk): {vt.steps} -> Expected: {vt.expected}")

    if any(re.search("campaign", str(st.stage_type or "")) for st in spec.stages):
        lines.extend(["", "## New to the Game? How to Do Each Step"])
        lines.extend(f"- **{term}:** {text}" for term, text in FIRST_STEPS)
        lines.extend(["", "## New to the Game? What the Words Mean"])
        lines.extend(f"- **{term}:** {text}" for term, text in GLOSSARY)

    for_author = [f for f in spec.validation_findings if f.get("player") == ""]
    if for_author:
        lines.extend(["", "## Notes for Whoever Maintains This Guide"])
        lines.extend(f"- (`{f.get('path', '')}`) {_md_text(f.get('message'))}" for f in for_author)

    pob_codes = [(st.label, st.pob_code) for st in spec.stages if st.pob_code]
    if pob_codes:
        lines.extend(["", "## Stage Path of Building 2 Import Codes"])
        for lbl, code in pob_codes:
            lines.extend([f"### {lbl}", f"```text\n{code}\n```"])

    lines.extend(
        [
            "",
            "## Agent-to-Agent Share Code",
            "Paste this into any `poe2-theorycraft` MCP agent to load, simulate, and customize the full build:",
            f"```text\n{share_code}\n```",
            "",
        ]
    )
    return "\n".join(lines)


def audit_how_to_play(spec: BuildGuideSpec, db_path: Path | None = None) -> list[str]:
    """Audit `spec.how_to_play` against live PoE2 skill metadata so guides never waste steps on persistent auras or miss active mapping-enabler buffs."""
    warnings: list[str] = []
    htp = getattr(spec, "how_to_play", None) or {}
    mapping_steps = htp.get("mapping") if isinstance(htp, dict) else None
    bossing_steps = htp.get("bossing") if isinstance(htp, dict) else None
    if not mapping_steps and not bossing_steps:
        warnings.append(
            "Guide has no authored `how_to_play` (`mapping` & `bossing` rotations). Author explicit rotations covering active upkeep buffs and combo sequencing instead of relying on auto-fallback."
        )
        return warnings

    # Inspect all skills across stages via data/poe2.db
    target_db = Path(db_path or DB_PATH)
    conn: sqlite3.Connection | None = None
    if target_db.exists():
        try:
            conn = sqlite3.connect(str(target_db))
            conn.row_factory = sqlite3.Row
        except Exception:
            conn = None

    persistent_auras: set[str] = set()
    active_enablers: dict[str, str] = {}
    try:
        for st in spec.stages:
            for sk in st.skills:
                if not sk.gems:
                    continue
                active_name = str(sk.gems[0]).strip()
                if not active_name:
                    continue
                alow = active_name.lower()
                row = _lookup_gem_row(conn, active_name) if conn is not None else None
                db_spirit = float(row["spirit_cost"] or 0.0) if row is not None else 0.0
                db_type = str(row["gem_type"] or "") if row is not None else ""
                db_tags = str(row["tag_string"] or "").lower() if row is not None else ""
                db_desc = str(row["description"] or "").lower() if row is not None else ""

                if sk.role == "Aura" or float(sk.spirit_cost or 0.0) > 0.0 or db_spirit > 0.0:
                    persistent_auras.add(alow)
                    continue

                # Active 0-Spirit upkeep / mapping-enabler buff detection
                has_dur_support = any(
                    re.search(r"duration|persistence", str(g), re.I) for g in sk.gems[1:]
                )
                is_enabler_buff = (
                    (db_type == "Buff" and db_spirit <= 0.0)
                    or ("buff" in db_tags and "duration" in db_tags)
                    or (
                        has_dur_support
                        and (
                            "buff" in db_tags
                            or any(
                                kw in db_desc
                                for kw in (
                                    "always inflict",
                                    "gain ",
                                    "while active",
                                    "in your presence",
                                    "offering",
                                    "warcry",
                                    "enter stealth",
                                )
                            )
                        )
                    )
                )
                if is_enabler_buff and alow not in active_enablers:
                    active_enablers[alow] = active_name
    finally:
        if conn is not None:
            conn.close()

    def _step_blob(steps: list[Any] | None) -> str:
        parts: list[str] = []
        for s in steps or []:
            if isinstance(s, dict):
                parts.append(f"{s.get('skill', '')} {s.get('detail', '')}")
            else:
                parts.append(str(s))
        return " ".join(parts).lower()

    map_blob = _step_blob(mapping_steps)
    all_steps = list(mapping_steps or []) + list(bossing_steps or [])

    # 1. Flag persistent Spirit auras listed as active rotation steps
    for s in all_steps:
        if not isinstance(s, dict):
            continue
        sk_name = str(s.get("skill") or "").strip()
        detail = str(s.get("detail") or "").lower()
        if sk_name.lower() in persistent_auras and any(
            kw in detail for kw in ("toggle", "turn on", "activate at the start", "keep persistent", "start of the map")
        ):
            warnings.append(
                f"Persistent Spirit aura '{sk_name}' should not occupy a How-to-Play rotation step (persistent reservations are assumed on). Replace with active gameplay / enabler upkeep."
            )

    # 2. Flag active 0-Spirit upkeep/enabler buffs missing from the Mapping Rotation!
    for alow, orig_name in active_enablers.items():
        if alow not in map_blob:
            warnings.append(
                f"Active 0-Spirit enabler/upkeep buff '{orig_name}' is equipped in the build but missing from `how_to_play.mapping` — verify whether it must be maintained while mapping and document why it enables clear."
            )

    return warnings


def _rotation_buttons(spec: BuildGuideSpec, st: Any) -> int | None:
    """Distinct skills this stage presses in its busier rotation; None when no rotation names one of its skills.

    Steps marked `"optional": true` (movement, situational utility) do not count as core buttons. A step presses
    its skill and any skill its text explicitly tells the player to press, counted as the comfort check counts
    them (rotation_validation.step_presses), so the scorecard and the check agree.
    """
    names = _names_pattern(str(g).strip() for sk in st.skills for g in sk.gems[:1])
    return max(len(rotation_presses(spec, st, phase, names)) for phase in ("mapping", "bossing")) or None


def _shown_stats(stats: dict[str, Any]) -> dict[str, Any]:
    keys = ("character", "offense", "defense", "attributes", "skills", "equipment", "warnings")
    return {**{k: stats[k] for k in keys}, "inferred_base_flags": stats.get("inferred_base_flags", []), "unused_slots": stats.get("unused_slots") or []}


def _measured_stats(client: PoB2Client, build_id: str, stats: dict[str, Any], st: Any = None) -> dict[str, Any]:
    shown = _shown_stats(stats)
    if check := measure_curses(client, build_id, stats):
        shown["curse_check"] = check
    coverage = damage_coverage.for_build(client, build_id)
    setup = measure_setup(client, build_id, stats, check, getattr(st, "mapping_uptime", None),
                          getattr(st, "mapping_skills", []), coverage=coverage)
    if setup:
        shown["setup_check"] = setup
    shown["warnings"] = [*(shown["warnings"] or []), *other_set_warnings(client, build_id, stats)]
    return {**shown, "damage_not_counted": coverage}


def _check_saved_code(client: PoB2Client | None, st: Any, i: int, findings: list[dict[str, Any]]) -> bool:
    """Audit a stage that has no open build, from its own code, so leaving out build_id does not skip the check.

    True when the code was measured again, so the stage's grade must be worked out again too."""
    if not st.pob_code:
        return False
    problem = "no PoB2 session is available"
    if client is not None:
        try:
            check_build_xml(decode_pob_code(st.pob_code, allow_remote=False))
            opened = client.call("import_build", code_or_xml=st.pob_code, build_id=f"guide-check-{uuid.uuid4().hex[:8]}")
            temp = opened["build_id"]
            try:
                # The code is what gets published, so its own measurements replace whatever stats came with the guide.
                st.live_stats = _measured_stats(client, temp, opened["stats"], st)
            finally:
                client.call("delete_session", build_id=temp)
            return True
        except Exception as exc:
            problem = str(exc)
    findings.append(
        finding(
            "warning" if client is None else "error",
            "damage_not_checked",
            f"stages[{i}].pob_code",
            f"The damage PoB2 leaves out of this stage could not be listed: {problem}.",
            repair="Open the build with import_build or create_build and give its build_id, or paste a code from export_build.",
        )
    )
    return False


def _hydrate_guide(
    spec: BuildGuideSpec, client: PoB2Client | None, refresh_live: bool = True,
    reviews: list[dict] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Fill stage PoB codes, stats and scorecards in memory. Returns ({stage_id: xml}, findings); writes no files."""
    xml_by_stage: dict[str, str] = {}
    findings: list[dict[str, Any]] = []
    for i, st in enumerate(spec.stages):
        # Codes given by hand or saved by an older version can still name their owner.
        st.pob_code = strip_code_identifiers(st.pob_code)
        refreshed = False
        if client is not None and st.build_id and (refresh_live or not st.pob_code or not st.live_stats):
            try:
                exp = client.call("export_build", build_id=st.build_id)
            except Exception as exc:
                if st.pob_code and "Unknown build_id" in str(exc):
                    # A guide saved in an earlier session still carries its own build code and stats.
                    findings.append(
                        finding(
                            "warning",
                            "build_not_in_session",
                            f"stages[{i}].build_id",
                            "That build is not open in this session, so the stage's saved pob_code was measured again.",
                            repair="To change or re-measure the stage, import its pob_code with import_build and use the new build_id.",
                        )
                    )
                    exp = None
                else:
                    findings.append(
                        finding(
                            "error",
                            "build_export_failed",
                            f"stages[{i}].build_id",
                            f"PoB2 could not export build '{st.build_id}': {exc}",
                            repair="Use a build_id from this session (create_build, import_build or clone_build), or remove build_id and give a pob_code.",
                        )
                    )
                    continue
            if exp is None:
                refreshed = _check_saved_code(client, st, i, findings)
            else:
                exp["xml"] = strip_identifiers(drop_unequipped_items(exp["xml"]))
                st.pob_code = encode_pob_code(exp["xml"])
                st.live_stats = _measured_stats(client, st.build_id, exp["stats"], st)
                refreshed = True
                xml_by_stage[st.stage_id] = exp["xml"]
        elif refresh_live:
            refreshed = _check_saved_code(client, st, i, findings)
        # Supports and reservation efficiency change what a buff costs, so the typed figure is often wrong.
        spirit = {str(g["gems"][0]["name"]).lower(): g["spirit_reserved"] for g in (st.live_stats or {}).get("skills") or [] if g.get("spirit_reserved") and g.get("gems")}
        for sk in st.skills:
            if sk.gems and (measured := spirit.get(str(sk.gems[0]).strip().lower())):
                sk.spirit_cost = float(measured)
        main = (st.live_stats.get("offense") or {}).get("main_skill_name")
        if not main and not refreshed:
            main = next((p.get("skill") for p in st.damage_profiles.values()
                         if isinstance(p.get("skill"), str) and p["skill"] in CYCLE_SKILLS), None)
            if main:
                st.live_stats.setdefault("offense", {})["main_skill_name"] = main
        if main in CYCLE_SKILLS and not refreshed:
            # A pre-upgrade import can have both a cached grade and unsupported profile numbers.
            st.feel_audit = {}
            st.scenarios = {}
            st.live_stats.pop("setup_check", None)
            for key, p in st.damage_profiles.items():
                if key == "rotation" and recorded_cycle_rate(main, p) is not None:
                    continue
                if p.get("dps") or p.get("total_damage"):
                    p.pop("total_damage", None)
                    p.update(dps=None, method="Unverified. Recheck this skill over a measured rotation.")
                    findings.append(finding("warning", "legacy_cycle_unverified", f"stages[{i}].damage_profiles.{key}",
                                            f"Withheld cached {main} damage without an observed cycle."))
        if st.live_stats and (refreshed or not st.feel_audit):
            kwargs: dict[str, Any] = {}
            # Authored scenarios and old scorecards are for display. They cannot override
            # measured costs, recovery, skill tags or damage in the published grade.
            rotation = (st.damage_profiles or {}).get("rotation") or {}
            ordinary = (st.damage_profiles or {}).get("ordinary") or {}
            if st.live_stats.get("offense", {}).get("main_skill_name") in CYCLE_SKILLS:
                kwargs["cycle_profile"] = rotation
            elif is_valid_dps(rotation.get("dps")):
                kwargs["guide_dps"] = graded_rotation(rotation, st.live_stats)
            elif is_valid_dps(ordinary.get("dps")):
                # The same evidence cap applies even when the guide has no rotation.
                kwargs["ordinary_dps"] = graded_rotation(ordinary, st.live_stats)[0]
            else:
                before_curse = (st.live_stats.get("setup_check") or {}).get("without_setup")
                if before_curse is None:
                    before_curse = (st.live_stats.get("curse_check") or {}).get("without_curses")
                if before_curse is not None:
                    kwargs["ordinary_dps"] = float(before_curse)
            off = st.live_stats.get("offense") or {}
            if "ordinary_dps" in kwargs and build_review.already_limited(ordinary, off):
                kwargs["ordinary_is_sustained"] = True
                kwargs["resource_base_dps"] = (st.live_stats.get("setup_check") or {}).get(
                    "without_setup", (st.live_stats.get("curse_check") or {}).get("without_curses"))
            if reviews is not None and client is not None and refreshed and main and st.pob_code:
                target = st.scorecard_enemy or ("Pinnacle" if _stage_kind(st) == "pinnacle" else "Boss")
                try:
                    review, boss, issues = build_review.replay(
                        client, st.pob_code, st.live_stats, enemy=target, path=f"stages[{i}]",
                        active_seconds=st.active_seconds, period_seconds=st.period_seconds)
                except Exception as exc:
                    findings.append(finding("error", "check_not_run", f"stages[{i}].second_pass",
                                            f"Could not replay the exported stage ({type(exc).__name__}).",
                                            repair="Reopen the export and retry validation before publishing."))
                else:
                    reviews.append(review)
                    findings.extend(issues)
                    if boss and main not in CYCLE_SKILLS:
                        kwargs = build_review.boss_grade_inputs(review, boss, ordinary, rotation, kwargs)
            buttons = _rotation_buttons(spec, st)
            if buttons:
                kwargs["active_buttons"] = buttons
            try:
                stage_type = resolve_stage_type(st.stage_type, (st.live_stats.get("character") or {}).get("level"))
            except ValueError:
                stage_type = "endgame"  # preflight reports the bad name; imports must still render
            st.feel_audit = confident_audit(audit_build_feel(st.live_stats, stage_type=stage_type, **kwargs), st)
        elif st.feel_audit:
            # A saved scorecard is kept, but in its corrected form, so the JSON written next, the stage grades, the
            # guide list and the page all show one grade (read-only: the source file is never rewritten here).
            st.feel_audit = confident_audit(st.feel_audit, st)

    if spec.stages and (not spec.scorecard or any(st.feel_audit for st in spec.stages)):
        for st in reversed(spec.stages):
            if st.feel_audit:
                spec.scorecard = st.feel_audit
                break
    if spec.scorecard:
        spec.scorecard = guide_scorecard(spec)
    return xml_by_stage, findings


def _preflight_hydrated(spec: BuildGuideSpec, hydration: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rotation = [finding("warning", "how_to_play_audit", "how_to_play", w) for w in audit_how_to_play(spec)]
    feel = [
        finding("warning", "feel_audit_failed", f"stages[{i}].feel_audit", f"{st.label}: {gate.get('message')}")
        for i, st in enumerate(spec.stages)
        for gate in confident_audit(st.feel_audit, st).get("gates") or []
        # A failed check is not a mistake, but it is the first thing a player would want fixed, as are these warnings.
        if gate.get("status") == "FAIL" or (gate.get("status") == "WARN" and gate.get("category") in WORTH_FIXING)
    ]
    merged = hydration + run_preflight(spec) + rotation + feel
    return sorted(merged, key=lambda f: f["severity"] != "error")


def _add_trade_searches(spec: BuildGuideSpec, client: PoB2Client, remeasure: bool) -> list[dict[str, Any]]:
    """Give each stage one weighted trade search per item. A failure costs the links, never the guide."""
    findings: list[dict[str, Any]] = []
    for i, st in enumerate(spec.stages):
        if not st.pob_code or (st.trade_searches and not remeasure):
            continue
        try:
            # The exported code is measured, because that is the gear the guide shows.
            measured = client.call("measure_trade_weights", code_or_xml=st.pob_code)
            level = int(measured.get("level") or (st.live_stats.get("character") or {}).get("level") or 0)
            try:
                stage_type = resolve_stage_type(st.stage_type, level)
            except ValueError:
                stage_type = "endgame"
            if level >= 95:
                stage_type = "pinnacle"
            st.trade_searches = build_trade_searches(measured, stage_type, level, st.trade_budget)
        except Exception as exc:
            st.trade_searches = {}
            findings.append(
                finding(
                    "warning",
                    "trade_searches_not_built",
                    f"stages[{i}].trade_searches",
                    f"Item values could not be measured, so this stage's trade links only search by item type ({exc}).",
                )
            )
    return findings


_WEAK_POINTS: dict[str, list[dict[str, Any]]] = {}


def _weak_points_of(client: PoB2Client, pob_code: str) -> list[dict[str, Any]]:
    """Remembered, because a guide is usually validated several times while only its text changes."""
    from poe2_mcp import db, upgrades

    if pob_code not in _WEAK_POINTS:
        with db.connect_db() as conn:
            found = upgrades.weak_points(client, conn, pob_code)
        while len(_WEAK_POINTS) >= 32:
            del _WEAK_POINTS[next(iter(_WEAK_POINTS))]
        _WEAK_POINTS[pob_code] = found
    return _WEAK_POINTS[pob_code]


def _check_weak_points(spec: BuildGuideSpec, client: PoB2Client) -> list[dict[str, Any]]:
    """Tell the author which worn items an ordinary replacement would beat. Readers would copy them as they are."""
    findings: list[dict[str, Any]] = []
    for i, st in enumerate(spec.stages):
        if not st.pob_code or st.simulation_only or _stage_kind(st) not in ("endgame", "pinnacle"):
            continue
        try:
            rows = _weak_points_of(client, st.pob_code)
        except Exception as exc:
            findings.append(finding("warning", "check_not_run", f"stages[{i}].gear_strength", f"Item strength could not be measured ({exc})."))
            continue
        for r in rows:
            if kept_on_purpose(st, "anoint" if "anoint" in r else str(r.get("slot") or "")):
                continue
            gain = f"{r['damage_pct']:+.0f}% damage, {r['toughness_pct']:+.0f}% toughness"
            if "anoint" in r:
                text = f"{st.label}: the anoint {r['anoint']} ({r['cost']}) gives {gain} over {r['now']}."
                code = "weak_anoint"
            else:
                keep = f" Keep {', '.join(r['keep_if_possible'])}." if r["keep_if_possible"] else ""
                text = f"{st.label}: {r['slot']} ({r['now']}) is weak. A realistic one with {'; '.join(r['look_for'])} gives {gain}.{keep}"
                code = "weak_item"
            key = "anoint" if code == "weak_anoint" else r["slot"]
            findings.append(finding("warning", code, f"stages[{i}].gear", f"{text} Change it on the build, or give the reason in the stage's kept_on_purpose: {{\"{key}\": \"why it stays\"}}."))
    return findings


def _stage_kind(st: ProgressionStageSpec) -> str:
    try:
        return resolve_stage_type(st.stage_type, (st.live_stats.get("character") or {}).get("level"))
    except ValueError:
        return "endgame"


def public_copy(spec: BuildGuideSpec) -> BuildGuideSpec:
    """The version of a guide that may leave this computer."""
    out = spec.model_copy(deep=True)
    for st in out.stages:
        st.build_id = None  # a session id, which often is a character's name
    notes = [{k: str(f[k]) for k in ("severity", "code", "path", "message", "player") if f.get(k) is not None} for f in out.validation_findings]
    out.validation_findings = [
        # For example a folder path inside an error text.
        {"severity": f.get("severity", "warning"), "code": "note_hidden", "path": "guide", "message": "This note was removed because it held personal data.", "player": ""}
        if privacy.scan(f) else f
        for f in notes
    ]
    return out


def _check_and_render(
    spec: BuildGuideSpec,
    client: PoB2Client | None,
    refresh_live: bool = True,
    input_warnings: list[dict[str, Any]] | None = None,
    render_despite_errors: bool = False,
    trade_searches: bool = False,
    reviews: list[dict] | None = None,
) -> tuple[dict[str, str], list[dict[str, Any]], dict[str, str] | None]:
    """Hydrate, check and render in memory. Returns ({stage_id: xml}, findings, outputs or None); writes no guide files."""
    xml_by_stage, hydration = _hydrate_guide(spec, client, refresh_live, reviews=reviews)
    findings = _preflight_hydrated(spec, hydration)
    if not render_despite_errors and (errors := {f["code"] for f in findings if f["severity"] == "error"}):
        # A stage that is only too weak gets the gear and anoint fixes too: they are how it gets better.
        if errors == {"not_playable"} and refresh_live and client is not None:
            findings.extend(_check_weak_points(spec, client))
        return xml_by_stage, findings, None
    if trade_searches and client is not None and not spec.player_limits.get("self_found"):
        findings.extend(_add_trade_searches(spec, client, remeasure=refresh_live))
    if refresh_live and client is not None:
        findings.extend(_check_weak_points(spec, client))
    findings.extend(input_warnings or [])
    spec.validation_findings = [
        {**{k: f[k] for k in ("severity", "code", "path", "message")}, "player": player_note(f)} for f in findings
    ]
    spec = public_copy(spec)
    share_code = encode_guide_share_code(spec)
    share_url = format_guide_share_url(spec)
    return xml_by_stage, findings, {
        "share_code": share_code,
        "share_url": share_url,
        "json": json.dumps({"share_code": share_code, "share_url": share_url, "spec": spec.model_dump()}, indent=2),
        "html": render_guide_html(spec, share_code, embed_mode=False),
        "embed": render_guide_html(spec, share_code, embed_mode=True),
        "md": render_guide_markdown(spec, share_code),
    }


def _unreadable_guide(exc: Exception) -> dict[str, Any]:
    return finding(
        "error",
        "guide_not_renderable",
        "guide_spec",
        f"A field has the wrong shape, so the guide cannot be built ({type(exc).__name__}: {exc}).",
        repair="Compare the guide with get_guide_template and leave out fields that publishing fills in: live_stats, feel_audit, scenarios, scorecard.",
    )


def validate_guide(guide_spec: BuildGuideSpec | dict[str, Any], client: PoB2Client | None = None) -> dict[str, Any]:
    """Run every publishing check on a copy of the spec. Writes nothing and leaves the input unchanged."""
    spec, findings = parse_guide_spec(guide_spec)
    live_checks_run = False
    to_compare: list[dict[str, Any]] = []
    reviews: list[dict] = []
    if spec is not None:
        spec = spec.model_copy(deep=True)
        authored = check_authored_fields(spec)
        if any(f["code"] in BLOCKING_CODES for f in authored):
            findings = authored + findings
        else:
            try:
                # Rendering too means ok=true is a guide that publish_build_guide can write.
                exports, checked, _ = _check_and_render(spec, client, reviews=reviews)
                findings = checked + findings
                to_compare = [{"stage": st.stage_id, "gaps": rows} for st in spec.stages if (rows := compare_with_rules(st))]
                audited = any(st.pob_code for st in spec.stages) and not any(f["code"] == "damage_not_checked" for f in checked)
                live_checks_run = bool(exports) or (client is not None and audited)
            except Exception as exc:
                findings = [_unreadable_guide(exc), *findings]
    report = build_report(findings)
    report["files_written"] = False
    report["second_pass"] = build_review.report(reviews, findings)
    if to_compare:
        report["compare_with_game_rules"] = {"do": "Read each rule and correct what you wrote if it says something else. This is not checked for you.", "stages": to_compare}
    report["live_checks_run"] = live_checks_run and not report["checks_not_run"]
    if not live_checks_run:
        report["repair_steps"].append("Gear, progression and rotation checks run after these errors are fixed.")
    return report


def _safe_slug(slug: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", slug.strip().lower()).strip("-")[:100].strip("-") or "build-guide"


def publish_guide(
    spec: BuildGuideSpec,
    client: PoB2Client | None = None,
    save_xml_to_pob2: bool = False,
    guides_dir: Path | None = None,
    refresh_live: bool = True,
    strict: bool | None = None,
    input_warnings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Hydrate stages from `client`, run the preflight checks, then encode POE2GUIDE1: and write HTML/JSON/MD.

    With `strict`, a definite error raises GuidePreflightError before any file is written. Otherwise the guide is
    written and every output shows the errors. The default is strict when a live `client` is given (always the case
    for `publish_build_guide`). Offline rendering of saved data and guide imports are not strict.
    """
    if strict is None:
        strict = client is not None
    safe_slug = _safe_slug(spec.slug)
    spec.slug = safe_slug

    if strict:
        authored = [f for f in check_authored_fields(spec) if f["code"] in BLOCKING_CODES]
        if authored:
            raise GuidePreflightError(authored)
    reviews: list[dict] = []
    try:
        xml_by_stage, findings, outputs = _check_and_render(
            spec, client, refresh_live, input_warnings, render_despite_errors=not strict, trade_searches=True,
            reviews=reviews if strict and refresh_live else None,
        )
    except Exception as exc:
        raise GuidePreflightError([_unreadable_guide(exc)]) from exc
    if outputs is None:
        raise GuidePreflightError(findings)
    report = build_report(findings)
    if strict and refresh_live:
        report["second_pass"] = build_review.report(reviews, findings)

    ensure_directories()
    out_dir = Path(guides_dir or GUIDES_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    xml_paths: dict[str, str] = {}
    if save_xml_to_pob2:
        USER_POB2_BUILDS_DIR.mkdir(parents=True, exist_ok=True)
        for stage_id, xml in xml_by_stage.items():
            safe_stage = re.sub(r"[^A-Za-z0-9_-]+", "-", stage_id).strip("-")[:64] or "stage"
            xp = (USER_POB2_BUILDS_DIR / f"{safe_slug}-{safe_stage}.xml").resolve()
            xp.write_text(xml, encoding="utf-8")
            xml_paths[stage_id] = str(xp)

    share_code, share_url = outputs["share_code"], outputs["share_url"]
    agent_prompt = format_agent_share_snippet(spec, share_code)

    json_path = (out_dir / f"{safe_slug}.guide.json").resolve()
    html_path = (out_dir / f"{safe_slug}.html").resolve()
    embed_path = (out_dir / f"{safe_slug}.embed.html").resolve()
    md_path = (out_dir / f"{safe_slug}.md").resolve()

    _stage_tree_assets(out_dir, spec.base_class)
    # Write everything beside the old files first, so a failed write leaves the old guide alone. The JSON is the source
    # of the others and goes last.
    staged: list[tuple[Path, Path]] = []
    try:
        for key, target in (("html", html_path), ("embed", embed_path), ("md", md_path), ("json", json_path)):
            temp = target.with_name(f"{target.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
            staged.append((temp, target))
            temp.write_text(outputs[key], encoding="utf-8")
        for temp, target in staged:
            os.replace(temp, target)
    finally:
        for temp, _ in staged:
            temp.unlink(missing_ok=True)

    return {
        "published": True,
        "slug": safe_slug,
        "title": spec.title,
        "overall_grade": spec.scorecard.get("grade", "A"),
        "overall_score": spec.scorecard.get("overall_score", 0.0),
        "share_code": share_code,
        "share_url": share_url,
        "agent_share_prompt": agent_prompt,
        "rotation_warnings": [f["message"] for f in findings if f["code"] == "how_to_play_audit"],
        "validation": report,
        "html_path": str(html_path),
        "embed_html_path": str(embed_path),
        "json_path": str(json_path),
        "md_path": str(md_path),
        "xml_paths": xml_paths,
    }


def _authored_content(guide: BuildGuideSpec | Path) -> dict[str, Any] | None:
    """What a guide says, without the session ids and stats that every render refreshes. None if it cannot be read."""
    if isinstance(guide, Path):
        try:
            payload = json.loads(guide.read_text(encoding="utf-8"))
            guide = BuildGuideSpec.model_validate(payload.get("spec", payload))
        except (OSError, ValueError, AttributeError):
            return None
    volatile = {"build_id", "live_stats", "feel_audit", "scenarios", "trade_searches"}
    content = guide.model_dump(exclude={"slug": True, "scorecard": True, "validation_findings": True, "stages": {"__all__": volatile}})
    for stage in content["stages"]:
        stage["pob_code"] = strip_code_identifiers(stage["pob_code"])  # saved guides have been through this already
    return content


_GUIDE_FETCH_LIMIT = 8 * 1024 * 1024


def _public_web_address(url: str) -> None:
    """Refuse a link that is not http(s) or that points at this machine or a private network."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("A guide link starts with http:// or https:// and names a website.")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError(f"Could not find the website {parts.hostname}.") from exc
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError(f"{parts.hostname} is not a public website. Open a local guide by its .guide.json file path instead.")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201 - urllib's signature
        _public_web_address(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_guide_page(url: str) -> dict[str, Any]:
    """The spec behind a guide page link (`...?g=<slug>`) or a direct `.guide.json` link, from a public website only."""
    from urllib.parse import parse_qs, urlsplit

    _public_web_address(url)
    parts = urlsplit(url)
    slug = (parse_qs(parts.query).get("g") or [""])[0]
    if slug:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", slug):
            raise ValueError(f"'{slug}' is not a guide name.")
        folder = parts.path if parts.path.endswith("/") else parts.path.rsplit("/", 1)[0] + "/"
        url = f"{parts.scheme}://{parts.netloc}{folder}guides/{slug}.guide.json"
    elif not parts.path.endswith(".guide.json"):
        raise ValueError("A guide link ends in ?g=<guide name> (the page) or .guide.json (the file).")
    req = urllib.request.Request(url, headers={"User-Agent": "poe2-theorycraft"})
    opener = urllib.request.build_opener(_CheckedRedirects)
    with opener.open(req, timeout=20) as resp:  # noqa: S310 - a public http(s) link the user gave
        body = resp.read(_GUIDE_FETCH_LIMIT + 1)
    if len(body) > _GUIDE_FETCH_LIMIT:
        raise ValueError("That link returns far more than a guide file.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise ValueError("That link does not return a guide file.") from exc
    spec = payload.get("spec", payload) if isinstance(payload, dict) else None
    if not isinstance(spec, dict):
        raise ValueError("That link does not return a guide file.")
    return spec


def import_guide(
    share_code_or_path: str,
    client: PoB2Client | None = None,
    load_stages_into_pob: bool = True,
    guides_dir: Path | None = None,
) -> dict[str, Any]:
    """Decode a POE2GUIDE1:/POE2VIEW1: code (or URL) or .guide.json file, render locally, and optionally load stages into live PoB2."""
    raw_in = (share_code_or_path or "").strip()
    from_code = "POE2GUIDE1:" in raw_in or "POE2VIEW1:" in raw_in
    if from_code:
        spec = decode_guide_share_code(raw_in)
        incoming = _authored_content(spec)
    elif re.match(r"https?://", raw_in, re.I):
        spec = BuildGuideSpec.model_validate(_fetch_guide_page(raw_in))
        incoming, from_code = _authored_content(spec), True  # someone else's guide, like a code
    else:
        p = Path(raw_in)
        if not p.exists():
            raise FileNotFoundError(f"Guide file not found and no POE2GUIDE1: code detected: {raw_in}")
        payload = json.loads(p.read_text(encoding="utf-8"))
        spec = BuildGuideSpec.model_validate(payload["spec"] if "spec" in payload else payload)

    stage_build_ids: dict[str, str] = {}
    if load_stages_into_pob:
        c = client or get_pob_client()
        for st in spec.stages:
            if st.pob_code:
                decode_pob_code(st.pob_code)
                imp = c.call(
                    "import_build",
                    code_or_xml=st.pob_code,
                    name=f"{spec.slug}-{st.stage_id}",
                )
                st.build_id = imp["build_id"]
                stage_build_ids[st.stage_id] = imp["build_id"]
            else:
                st.build_id = None  # the sender's session id means nothing here

    # Someone else's guide can have the same slug as a local one, so a code never replaces a guide that differs.
    renamed_from = None
    if from_code:
        slug = _safe_slug(spec.slug)
        folder = Path(guides_dir or GUIDES_DIR)
        candidates = itertools.chain([slug, f"{slug[:93]}-shared"], (f"{slug[:88]}-shared-{n}" for n in itertools.count(2)))
        for candidate in candidates:
            existing = folder / f"{candidate}.guide.json"
            if not existing.is_file() or _authored_content(existing) == incoming:
                break
        if candidate != slug:
            renamed_from = slug
            spec.slug = candidate

    # Guides made before these checks existed must stay importable, so errors are shown instead of refused.
    pub = publish_guide(spec, client=c if load_stages_into_pob else None, guides_dir=guides_dir, strict=False)
    pub["stage_build_ids"] = stage_build_ids
    if renamed_from:
        pub["note"] = f"You already have a different guide named '{renamed_from}', so this one was saved as '{pub['slug']}'."
    pub["stages_summary"] = [
        {
            "stage_id": st.stage_id,
            "label": st.label,
            "level_range": st.level_range,
            "build_id": st.build_id,
            "grade": st.feel_audit.get("grade"),
            "overall_score": st.feel_audit.get("overall_score"),
        }
        for st in spec.stages
    ]
    return pub


def list_guides(guides_dir: Path | None = None) -> list[dict[str, Any]]:
    out_dir = Path(guides_dir or GUIDES_DIR)
    if not out_dir.exists():
        return []
    items: list[dict[str, Any]] = []
    for jp in sorted(out_dir.glob("*.guide.json")):
        try:
            payload = json.loads(jp.read_text(encoding="utf-8"))
            spec = payload.get("spec", payload)
            sc = spec.get("scorecard", {})
            try:
                sc = guide_scorecard(BuildGuideSpec.model_validate(spec)) or sc  # the grade the page shows
            except Exception:
                pass
            items.append(
                {
                    "slug": spec.get("slug", jp.stem),
                    "title": spec.get("title", ""),
                    "patch": spec.get("patch", "1.0.0"),
                    "class": f"{spec.get('base_class', '')} -> {spec.get('ascendancy', '')}",
                    "budget": spec.get("budget", ""),
                    "grade": sc.get("grade", "-"),
                    "score": sc.get("overall_score", 0.0),
                    "stages": len(spec.get("stages", [])),
                    "html_path": str((out_dir / f"{spec.get('slug', jp.stem)}.html").resolve()),
                    "json_path": str(jp.resolve()),
                }
            )
        except Exception:
            continue
    return items


def serve_guides_ui(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
    guides_dir: Path | None = None,
) -> None:
    """Run a lightweight local Maxroll-style library server for saved guides."""
    out_dir = Path(guides_dir or GUIDES_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    class _Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, directory=str(out_dir), **kwargs)

        def do_GET(self) -> None:
            if self.path == "/api/guides":
                body = json.dumps(list_guides(out_dir), indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path in ("/", "/index.html"):
                cards = []
                for g in list_guides(out_dir):
                    cards.append(
                        f'<a href="/{html.escape(g["slug"])}.html" style="display:block;padding:14px 16px;margin-bottom:10px;'
                        f'background:#131823;border:1px solid #2a344a;border-radius:10px;color:#e8ecf4;text-decoration:none;">'
                        f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                        f'<strong style="font-size:16px;">{html.escape(g["title"])}</strong>'
                        f'<span style="color:#f59e0b;font-weight:800;">{html.escape(_grade_words({"grade": g["grade"], "overall_score": g["score"]}))}</span></div>'
                        f'<div style="font-size:12px;color:#9aa6bd;margin-top:4px;">Patch {html.escape(g["patch"])} &bull; {html.escape(g["class"])} &bull; {html.escape(g["budget"])} &bull; {g["stages"]} stages</div>'
                        f'</a>'
                    )
                page = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>PoE2 Theorycraft Guides</title></head>"
                    "<body style='margin:0;background:#0d1017;color:#e8ecf4;font-family:Segoe UI,sans-serif;'>"
                    "<div style='max-width:900px;margin:0 auto;padding:28px 16px;'>"
                    "<h1 style='color:#f59e0b;margin-top:0;'>PoE2 Theorycraft Guide Library</h1>"
                    "<p style='color:#9aa6bd;'>Interactive Maxroll-style progression guides, PoB2 codes, checklists &amp; agent share tokens.</p>"
                    + ("".join(cards) if cards else "<p>No guides saved yet. Ask your agent to theorycraft and publish a guide!</p>")
                    + "</div></body></html>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            super().do_GET()

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((host, port), _Handler) as httpd:
        url = f"http://{host}:{port}/"
        print(f"Serving PoE2 Theorycraft Guides UI at {url} (Ctrl+C to stop)")
        if open_browser:
            webbrowser.open(url)
        httpd.serve_forever()
