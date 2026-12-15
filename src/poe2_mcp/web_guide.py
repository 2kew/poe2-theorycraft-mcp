"""Maxroll-style interactive HTML guide generator, local library server, and agent share/import."""

from __future__ import annotations

import html
import http.server
import json
import math
import re
import socketserver
import sqlite3
import webbrowser
from pathlib import Path
from typing import Any

from poe2_mcp.config import DB_PATH, GUIDES_DIR, USER_POB2_BUILDS_DIR, ensure_directories
from poe2_mcp.feel_audit import audit_build_feel
from poe2_mcp.guide_schema import (
    BuildGuideSpec,
    decode_guide_share_code,
    encode_guide_share_code,
    format_agent_share_snippet,
)
from poe2_mcp.pob_client import PoB2Client, get_pob_client
from poe2_mcp.pob_codec import decode_pob_code
from poe2_mcp.tree_layout import build_guide_tree_payload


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

    for cand in candidates:
        row = conn.execute(
            "SELECT name, gem_type, spirit_cost, req_str, req_dex, req_int, tag_string, description "
            "FROM gems WHERE LOWER(name) = ? LIMIT 1",
            (cand.lower(),),
        ).fetchone()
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
    if "->" in text:
        text = text.split("->", 1)[1].strip()
    return _PAREN_RE.sub(" ", text).strip()


def _build_gem_meta_map(
    spec: BuildGuideSpec,
    db_path: Path | None = None,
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
                meta[raw_gem] = {
                    "color": _classify_gem_color(raw_gem, row),
                    "type": str(row["gem_type"] or ""),
                    "spirit": float(row["spirit_cost"] or 0.0),
                    "tags": str(row["tag_string"] or ""),
                    "desc": str(row["description"] or ""),
                    "matched": str(row["name"] or ""),
                    "preview": is_preview,
                }
            else:
                meta[raw_gem] = {
                    "color": _classify_gem_color(raw_gem, None),
                    "type": "Pre-Launch 1.0" if is_preview else "",
                    "spirit": 0.0,
                    "tags": "Pre-Launch 1.0 Reveal" if is_preview else "",
                    "desc": (
                        "Brand-new Patch 1.0 launch skill — exact scaling & tags are verified once Steam patches."
                        if is_preview
                        else ""
                    ),
                    "matched": "",
                    "preview": is_preview,
                }
    finally:
        if conn is not None:
            conn.close()
    return meta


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
        }
    return d


def _render_radar_svg(scores: dict[str, Any]) -> str:
    cx, cy, r = 160.0, 110.0, 68.0
    n = len(_RADAR_AXES)
    rings = []
    for frac in (0.25, 0.5, 0.75, 1.0):
        pts = []
        for i in range(n):
            ang = -math.pi / 2 + (2 * math.pi * i) / n
            pts.append(f"{cx + r * frac * math.cos(ang):.1f},{cy + r * frac * math.sin(ang):.1f}")
        rings.append(
            f'<polygon points="{" ".join(pts)}" fill="none" stroke="var(--border)" stroke-width="1" opacity="0.65"/>'
        )

    spokes = []
    labels = []
    data_pts = []
    dots = []
    for i, (key, label) in enumerate(_RADAR_AXES):
        ang = -math.pi / 2 + (2 * math.pi * i) / n
        ex = cx + r * math.cos(ang)
        ey = cy + r * math.sin(ang)
        spokes.append(
            f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{ex:.1f}" y2="{ey:.1f}" stroke="var(--border)" stroke-width="1" opacity="0.65"/>'
        )

        val = float((scores.get(key) or {}).get("score", 0.0))
        frac = max(0.05, min(1.0, val / 10.0))
        dx = cx + r * frac * math.cos(ang)
        dy = cy + r * frac * math.sin(ang)
        data_pts.append(f"{dx:.1f},{dy:.1f}")
        dots.append(
            f'<circle cx="{dx:.1f}" cy="{dy:.1f}" r="3.5" fill="var(--primary)" stroke="var(--card)" stroke-width="1.5"/>'
        )

        lx = cx + (r + 14.0) * math.cos(ang)
        ly = cy + (r + 16.0) * math.sin(ang) + 4.0
        anchor = "middle"
        if math.cos(ang) > 0.35:
            anchor = "start"
        elif math.cos(ang) < -0.35:
            anchor = "end"
        labels.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}" '
            f'fill="var(--foreground)" font-size="11" font-weight="600">{html.escape(label)} {val:.1f}</text>'
        )

    return (
        '<svg viewBox="0 0 320 220" width="290" height="200" role="img" aria-label="Playability Radar">'
        + "".join(rings)
        + "".join(spokes)
        + f'<polygon points="{" ".join(data_pts)}" fill="var(--primary)" fill-opacity="0.22" stroke="var(--primary)" stroke-width="2"/>'
        + "".join(dots)
        + "".join(labels)
        + "</svg>"
    )


_THEME_CSS = """:root {
  --background: #0d1017;
  --foreground: #e8ecf4;
  --muted: #161b26;
  --muted-foreground: #9aa6bd;
  --card: #131823;
  --popover: #181f2e;
  --secondary: #1e2638;
  --border: #2a344a;
  --ring: #f59e0b;
  --primary: #f59e0b;
  --primary-foreground: #111318;
  --accent: #38bdf8;
  --accent-surface: rgba(56, 189, 248, 0.14);
  --success: #22c55e;
  --warning: #f59e0b;
  --warning-surface: rgba(245, 158, 11, 0.14);
  --destructive: #ef4444;
  --destructive-surface: rgba(239, 68, 68, 0.14);
  --info: #38bdf8;
  --code-background: #0b0e14;
  --chart-1: #f59e0b;
  --chart-2: #38bdf8;
  --chart-3: #22c55e;
  --chart-4: #a855f7;
  --radius: 10px;
  --font-sans: "Segoe UI", system-ui, -apple-system, sans-serif;
  --font-mono: "Cascadia Code", Consolas, monospace;
}"""

_SHELL_EMBED_CSS = """
:where(:root) {
  --background: #0d1017;
  --foreground: #e8ecf4;
  --muted: #161b26;
  --muted-foreground: #9aa6bd;
  --card: #131823;
  --popover: #181f2e;
  --secondary: #1e2638;
  --border: #2a344a;
  --ring: #f59e0b;
  --primary: #f59e0b;
  --primary-foreground: #111318;
  --accent: #38bdf8;
  --accent-surface: rgba(56, 189, 248, 0.14);
  --success: #22c55e;
  --warning: #f59e0b;
  --warning-surface: rgba(245, 158, 11, 0.14);
  --destructive: #ef4444;
  --destructive-surface: rgba(239, 68, 68, 0.14);
  --info: #38bdf8;
  --code-background: #0b0e14;
  --radius: 10px;
  --font-sans: "Segoe UI", system-ui, -apple-system, sans-serif;
  --font-mono: "Cascadia Code", Consolas, monospace;
}
html, body {
  margin: 0;
  padding: 0;
  font-family: var(--font-sans);
  color: var(--foreground);
  font-size: 14px;
  line-height: 1.5;
}
.outer {
  width: 100%;
  box-sizing: border-box;
}
"""

_SHELL_FULL_CSS = """
html, body {
  margin: 0;
  padding: 0;
  background: var(--background);
  color: var(--foreground);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.5;
}
.outer {
  max-width: 1080px;
  margin: 0 auto;
  padding: 20px 16px 44px 16px;
  box-sizing: border-box;
}
"""

_EXTRA_CSS = """
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px;
  margin-bottom: 14px;
}
.hero {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}
.title {
  font-size: 21px;
  font-weight: 700;
  margin: 0 0 4px 0;
  color: var(--foreground);
}
.subtitle {
  margin: 0 0 10px 0;
  color: var(--muted-foreground);
  font-size: 13px;
}
.badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.badge {
  background: var(--secondary);
  border: 1px solid var(--border);
  color: var(--foreground);
  border-radius: 999px;
  padding: 2px 10px;
  font-size: 11px;
  font-weight: 600;
}
.badge.accent {
  border-color: var(--primary);
  color: var(--primary);
}
.grade-box {
  background: var(--secondary);
  border: 1px solid var(--primary);
  border-radius: var(--radius);
  padding: 8px 14px;
  text-align: center;
  min-width: 82px;
}
.grade-letter {
  font-size: 24px;
  font-weight: 800;
  color: var(--primary);
  line-height: 1.1;
}
.grade-sub {
  font-size: 11px;
  color: var(--muted-foreground);
}
.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
  align-items: center;
}
.btn {
  background: var(--secondary);
  color: var(--foreground);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 6px 11px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.btn.sm { padding: 4px 8px; font-size: 11px; border-radius: 6px; }
.btn.primary {
  background: var(--primary);
  color: var(--primary-foreground, #111);
  border-color: var(--primary);
}
.btn.active {
  background: var(--accent-surface, rgba(56, 189, 248, 0.14));
  border-color: var(--accent);
  color: var(--accent);
}
.btn:hover { opacity: 0.92; }
.toast { font-size: 12px; color: var(--success); font-weight: 600; }
.share-drawer {
  margin-top: 10px;
  background: var(--code-background);
  border: 1px solid var(--border);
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
  font-size: 14px;
  font-weight: 700;
  margin: 0 0 10px 0;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--primary);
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
.bar-fill { height: 100%; background: var(--primary); border-radius: 999px; }
.gates { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
.gate {
  font-size: 11px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--secondary);
}
.gate.PASS { border-color: var(--success); color: var(--success); }
.gate.WARN { border-color: var(--warning); color: var(--warning); }
.gate.FAIL { border-color: var(--destructive); color: var(--destructive); }
.tabs { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.tab {
  background: var(--secondary);
  color: var(--muted-foreground);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 7px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.tab.active {
  background: var(--primary);
  color: var(--primary-foreground, #111);
  border-color: var(--primary);
}
.sec-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
.sec-pill {
  background: var(--muted);
  color: var(--muted-foreground);
  border: 1px solid var(--border);
  border-radius: 999px;
  padding: 4px 11px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}
.sec-pill.active {
  background: var(--accent-surface, rgba(56, 189, 248, 0.14));
  border-color: var(--accent);
  color: var(--accent);
}
.stats-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(115px, 1fr));
  gap: 8px;
  margin-bottom: 14px;
}
.stat-box {
  background: var(--secondary);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
}
.stat-k { font-size: 11px; color: var(--muted-foreground); }
.stat-v { font-size: 14px; font-weight: 700; color: var(--foreground); }
.subpanel {
  background: var(--muted);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 13px;
  margin-bottom: 12px;
}
.subpanel h4 {
  margin: 0 0 8px 0;
  font-size: 13px;
  color: var(--accent);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}
.two-col {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
  gap: 12px;
}
/* Interactive Maxroll Passive Tree */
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
  background: var(--code-background);
  color: var(--foreground);
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 4px 9px;
  font-size: 12px;
  width: 155px;
}
.tree-slider-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 6px 10px;
  margin-bottom: 8px;
}
.tree-slider { flex: 1 1 160px; accent-color: var(--primary); cursor: pointer; }
.tree-step-lbl { font-size: 12px; font-weight: 600; color: var(--primary); min-width: 155px; }
.tree-canvas-wrap {
  position: relative;
  border: 1px solid var(--border);
  border-radius: 8px;
  overflow: hidden;
  background: radial-gradient(circle at 50% 45%, #161d2f 0%, #090c12 100%);
}
.tree-canvas { width: 100%; height: 430px; display: block; cursor: grab; touch-action: none; }
.tree-canvas.dragging { cursor: grabbing; }
.tree-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  font-size: 11px;
  color: var(--muted-foreground);
  padding: 6px 10px;
  background: rgba(11, 14, 20, 0.78);
  border-top: 1px solid var(--border);
}
.leg-dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 999px;
  margin-right: 4px;
  vertical-align: middle;
}
.tree-tooltip {
  position: absolute;
  pointer-events: none;
  background: rgba(11, 14, 20, 0.96);
  border: 1px solid var(--primary);
  border-radius: 7px;
  padding: 7px 10px;
  font-size: 11px;
  color: var(--foreground);
  max-width: 260px;
  z-index: 20;
  display: none;
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.55);
}
.tree-inspector {
  margin-top: 8px;
  background: var(--code-background);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 8px 11px;
  font-size: 12px;
}
.notable-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 8px;
}
.notable-pill {
  background: var(--secondary);
  border: 1px solid var(--border);
  color: var(--foreground);
  border-radius: 6px;
  padding: 3px 8px;
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
}
.notable-pill.is-new { border-color: var(--accent); color: var(--accent); }
.notable-pill.is-asc { border-color: var(--primary); color: var(--primary); }
.notable-pill.selected { background: var(--primary); color: #111318; border-color: var(--primary); }
/* Maxroll Linked Skill Rows */
.spirit-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 7px 10px;
  margin-bottom: 10px;
}
.skill-row {
  background: var(--card);
  border: 1px solid var(--border);
  border-left: 4px solid var(--primary);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 9px;
}
.skill-row.role-Clear { border-left-color: #22d3ee; }
.skill-row.role-Boss { border-left-color: #f97316; }
.skill-row.role-Utility { border-left-color: #a855f7; }
.skill-row-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  margin-bottom: 7px;
}
.role-tag {
  font-size: 10px;
  font-weight: 800;
  text-transform: uppercase;
  padding: 2px 7px;
  border-radius: 4px;
  background: var(--secondary);
  border: 1px solid var(--border);
  color: var(--primary);
}
.skill-chain {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}
.gem-socket {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  background: var(--secondary);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 4px 9px;
  font-size: 12px;
  color: var(--foreground);
  cursor: pointer;
}
.gem-socket.active-gem {
  font-weight: 700;
  border-width: 1.5px;
  background: #1a2234;
}
.gem-socket.selected { box-shadow: 0 0 0 1.5px var(--primary); }
.gem-socket.c-str { border-color: rgba(239, 68, 68, 0.65); }
.gem-socket.c-dex { border-color: rgba(34, 197, 94, 0.65); }
.gem-socket.c-int { border-color: rgba(56, 189, 248, 0.65); }
.gem-socket.c-spirit { border-color: rgba(245, 158, 11, 0.8); }
.gem-socket.c-hyb { border-color: rgba(45, 212, 191, 0.65); }
.sock-dot {
  width: 9px;
  height: 9px;
  border-radius: 999px;
  flex: 0 0 9px;
}
.sock-dot.c-str { background: #ef4444; }
.sock-dot.c-dex { background: #22c55e; }
.sock-dot.c-int { background: #38bdf8; }
.sock-dot.c-spirit { background: #f59e0b; }
.sock-dot.c-hyb { background: #2dd4bf; }
.link-bar {
  display: inline-block;
  width: 14px;
  height: 3px;
  background: linear-gradient(90deg, #b45309, #f59e0b, #b45309);
  border-radius: 2px;
}
.gem-detail-box {
  margin-top: 8px;
  background: var(--code-background);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 8px 11px;
  font-size: 12px;
}
.skill-note { font-size: 11px; color: var(--muted-foreground); margin-top: 6px; }
/* Checklist, Gear & Notes */
.gem-chip {
  display: inline-block;
  background: var(--secondary);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 2px 7px;
  font-size: 11px;
  margin: 2px 4px 2px 0;
}
.gem-chip.main { border-color: var(--primary); color: var(--primary); font-weight: 600; }
.stat-pill {
  display: inline-block;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 1px 6px;
  font-size: 11px;
  margin: 1px 3px 1px 0;
}
.chk-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px solid var(--border);
  font-size: 12px;
}
.chk-item:last-child { border-bottom: none; }
.chk-ready {
  display: inline-block;
  padding: 2px 8px;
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
  padding: 7px 9px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
table.gear-tbl th { color: var(--muted-foreground); font-weight: 600; font-size: 11px; text-transform: uppercase; }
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
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 7px 10px;
  margin-bottom: 9px;
  font-size: 12px;
}
.lvl-step {
  background: var(--card);
  border: 1px solid var(--border);
  border-left: 4px solid var(--muted-foreground);
  border-radius: 8px;
  padding: 9px 11px;
  margin-bottom: 8px;
}
.lvl-step.next-up {
  border-color: rgba(56, 189, 248, 0.55);
  border-left-color: var(--accent);
  box-shadow: 0 0 0 1px rgba(56, 189, 248, 0.16);
}
.lvl-step.done { opacity: 0.72; border-left-color: var(--success); }
.lvl-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 7px;
  cursor: pointer;
}
.lvl-badge {
  background: var(--secondary);
  border: 1px solid var(--primary);
  color: var(--primary);
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 11px;
  font-weight: 800;
}
.lvl-zone { font-size: 11px; color: var(--muted-foreground); }
.lvl-next-pill {
  background: var(--accent-surface, rgba(56, 189, 248, 0.14));
  border: 1px solid var(--accent);
  color: var(--accent);
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 10px;
  font-weight: 800;
  text-transform: uppercase;
  margin-left: auto;
}
.lvl-body { margin-top: 7px; display: flex; flex-direction: column; gap: 5px; font-size: 12px; }
.lvl-picks { display: flex; flex-wrap: wrap; gap: 5px; align-items: center; }
.lvl-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; font-size: 12px; }
.lvl-lbl {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.03em;
  color: var(--muted-foreground);
  min-width: 96px;
}
.lvl-chip {
  display: inline-block;
  background: var(--secondary);
  border: 1px solid var(--border);
  border-radius: 5px;
  padding: 1px 7px;
  font-size: 11px;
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
  <div class="card">
    <div class="hero">
      <div>
        <h1 class="title">__TITLE_ESC__</h1>
        <p class="subtitle">__SUBTITLE_ESC__</p>
        <div class="badges">
          <span class="badge accent">Patch __PATCH_ESC__</span>
          <span class="badge">__CLASS_ESC__ &rarr; __ASC_ESC__</span>
          <span class="badge">Budget: __BUDGET_ESC__</span>
          __PIVOT_BADGE__
          __TAGS_HTML__
        </div>
      </div>
      <div class="grade-box">
        <div class="grade-letter">__GRADE_ESC__</div>
        <div class="grade-sub">__OVERALL_SCORE__ / 10 Feel</div>
      </div>
    </div>
    <div class="toolbar">
      <button class="btn primary" id="btnShareAgent" type="button">Share to Agent (Copy POE2GUIDE1)</button>
      <button class="btn" id="btnCopyPob" type="button">Copy Stage PoB2 Code</button>
      <button class="btn" id="btnResetProgress" type="button">Reset Checklists</button>
      <span class="toast" id="toastMsg"></span>
    </div>
    <div class="share-drawer" id="shareDrawer">
      <div style="font-size:11px;color:var(--muted-foreground);margin-bottom:4px;">Paste this into any PoE2-MCP agent (or send to a friend) to load the full guide &amp; live PoB2 stages:</div>
      <textarea class="share-textarea" id="shareBox" readonly></textarea>
    </div>
  </div>

  <div class="card">
    <div class="section-title">Maxroll Feel &amp; Playability Scorecard</div>
    <div class="score-grid">
      <div class="radar-wrap">__RADAR_SVG__</div>
      <div class="bars-wrap">__BARS_HTML__</div>
    </div>
    <div style="margin-top:8px;font-size:12px;color:var(--muted-foreground);">__VERDICT_ESC__</div>
    <div class="gates">__GATES_HTML__</div>
  </div>

  <div class="card">
    <div class="section-title">Leveling, Passive Tree &amp; Gem Links</div>
    <div class="tabs" id="stageTabs"></div>
    <div class="sec-pills" id="sectionPills"></div>
    <div id="stageBody"></div>
  </div>

  <div class="card">
    <div class="section-title">Why It Works &amp; Tradeoffs</div>
    <p style="margin:0 0 10px 0;font-size:13px;">__OVERVIEW_ESC__</p>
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

  <div class="card">
    <div class="section-title">2-Minute In-Game Verification Tracker</div>
    <div id="verifyList"></div>
  </div>
</div>

<script>
(function() {
  const DATA = __DATA_JSON__;
  const TREE = DATA.tree || { orbitRadii: [], main: { nodes: [], edges: [] }, ascendancies: {}, stages: [] };
  const GEM_META = DATA.gemMeta || {};
  let activeIdx = (DATA.stages.length && DATA.stages[0].leveling_steps && DATA.stages[0].leveling_steps.length) ? 0 : Math.max(0, DATA.stages.length - 1);
  let activeSection = "all";
  let roleFilter = "all";
  let selectedGemKey = null;

  // Interactive Passive Tree state
  let treeViewMode = "main"; // "main" | "asc:<Name>"
  let treeStep = null;       // null = full stage order length
  let treeSearch = "";
  let selectedNodeId = null;
  let hoveredNodeId = null;
  let cam = { x: 0, y: 0, zoom: 0.22 };
  let nodeMap = new Map();
  let screenNodes = [];

  const tabsEl = document.getElementById("stageTabs");
  const secEl = document.getElementById("sectionPills");
  const bodyEl = document.getElementById("stageBody");
  const verifyEl = document.getElementById("verifyList");
  const toastEl = document.getElementById("toastMsg");
  const shareDrawer = document.getElementById("shareDrawer");
  const shareBox = document.getElementById("shareBox");
  shareBox.value = DATA.agentSnippet;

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
    copyText(DATA.agentSnippet, "agent share code");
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

  function renderTabs() {
    tabsEl.innerHTML = DATA.stages.map((st, idx) =>
      '<button type="button" class="tab ' + (idx === activeIdx ? "active" : "") + '" data-idx="' + idx + '">' +
      esc(st.label) + ' (' + esc(st.level_range) + ')</button>'
    ).join("");
    tabsEl.querySelectorAll(".tab").forEach(btn => {
      btn.addEventListener("click", () => {
        activeIdx = Number(btn.getAttribute("data-idx"));
        treeStep = null;
        selectedNodeId = null;
        selectedGemKey = null;
        const ts = TREE.stages[activeIdx];
        if (treeViewMode.startsWith("asc:") && ts && ts.ascName && !TREE.ascendancies[treeViewMode.slice(4)]) {
          treeViewMode = "main";
        }
        renderTabs();
        renderSectionPills();
        renderStage(true);
      });
    });
  }

  function renderSectionPills() {
    const curStage = DATA.stages[activeIdx];
    const hasSteps = !!(curStage && curStage.leveling_steps && curStage.leveling_steps.length);
    if (!hasSteps && activeSection === "leveling") activeSection = "all";
    const secs = [["all", "All Sections"]];
    if (hasSteps) secs.push(["leveling", "Step-by-Step Leveling"]);
    secs.push(
      ["tree", "Passive Tree"],
      ["skills", "Skills & Gems"],
      ["gear", "Gear & Runes"],
      ["checklist", "Checklist & Milestones"]
    );
    secEl.innerHTML = secs.map(([k, lbl]) =>
      '<button type="button" class="sec-pill ' + (activeSection === k ? "active" : "") + '" data-sec="' + k + '">' + esc(lbl) + '</button>'
    ).join("");
    secEl.querySelectorAll(".sec-pill").forEach(b => {
      b.addEventListener("click", () => {
        activeSection = b.getAttribute("data-sec");
        renderSectionPills();
        renderStage(true);
      });
    });
  }

  function buildActiveGraph() {
    nodeMap = new Map();
    let src = TREE.main || { nodes: [], edges: [] };
    if (treeViewMode.startsWith("asc:")) {
      const aname = treeViewMode.slice(4);
      src = (TREE.ascendancies && TREE.ascendancies[aname]) || { nodes: [], edges: [] };
    }
    const nodes = (src.nodes || []).map(arr => {
      const obj = {
        id: arr[0],
        x: arr[1],
        y: arr[2],
        kind: arr[3],
        name: arr[4] || "",
        stats: arr[5] || [],
      };
      nodeMap.set(obj.id, obj);
      return obj;
    });
    return { nodes, edges: src.edges || [] };
  }

  function getActiveTreeState() {
    const ts = (TREE.stages && TREE.stages[activeIdx]) || {
      allocated: [], order: [], newInStage: [], ascName: "", ascAllocated: [], ascOrder: [], attrMap: {}, notables: []
    };
    const isAsc = treeViewMode.startsWith("asc:");
    const fullOrder = isAsc
      ? (ts.ascName === treeViewMode.slice(4) ? (ts.ascOrder || []) : [])
      : (ts.order || []);
    const ascMeta = isAsc ? (TREE.ascendancies && TREE.ascendancies[treeViewMode.slice(4)]) : null;
    const freeStartId = isAsc ? (ascMeta ? ascMeta.startId : null) : TREE.classStartId;
    const hasStart = (freeStartId != null) && fullOrder.includes(freeStartId);
    const paidOrder = (freeStartId != null)
      ? fullOrder.filter(id => id !== freeStartId)
      : fullOrder.slice();
    const maxStep = paidOrder.length;
    const curStep = (treeStep === null || treeStep > maxStep) ? maxStep : Math.max(0, treeStep);
    const activeIds = (hasStart ? [freeStartId] : []).concat(paidOrder.slice(0, curStep));
    const activeSet = new Set(activeIds);
    const newSet = new Set(isAsc ? (ts.ascAllocated || []) : (ts.newInStage || []));
    return {
      ts,
      isAsc,
      order: fullOrder,
      paidOrder,
      freeStartId,
      hasStart,
      maxStep,
      curStep,
      activeSet,
      newSet,
      attrMap: ts.attrMap || {}
    };
  }

  function fitTreeCamera() {
    const canvas = document.getElementById("treeCanvas");
    if (!canvas) return;
    const W = canvas.clientWidth || 680;
    const H = canvas.clientHeight || 430;
    const graph = buildActiveGraph();
    const state = getActiveTreeState();
    let focusNodes = [];
    if (state.isAsc) {
      focusNodes = graph.nodes;
    } else {
      const ids = state.order.length ? state.order : (TREE.classStartId ? [TREE.classStartId] : []);
      focusNodes = ids.map(id => nodeMap.get(id)).filter(Boolean);
      if (!focusNodes.length) focusNodes = graph.nodes;
    }
    if (!focusNodes.length) return;
    let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    focusNodes.forEach(n => {
      if (n.x < minX) minX = n.x;
      if (n.x > maxX) maxX = n.x;
      if (n.y < minY) minY = n.y;
      if (n.y > maxY) maxY = n.y;
    });
    const pad = state.isAsc ? 260 : (focusNodes.length <= 25 ? 480 : 380);
    const spanX = Math.max(600, (maxX - minX) + pad * 2);
    const spanY = Math.max(480, (maxY - minY) + pad * 2);
    cam.x = (minX + maxX) / 2;
    cam.y = (minY + maxY) / 2;
    cam.zoom = clamp(Math.min(W / spanX, H / spanY), 0.06, 0.52);
  }

  function drawNodeShape(ctx, n, sx, sy, r, fill, stroke, lineW) {
    ctx.beginPath();
    if (n.kind === 3 || n.kind === 4) {
      // Keystone / Jewel diamond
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
      stats = ["+5 to " + fullAttr + " (PoB2 AttributeOverride)"];
    }
    return { title, stats };
  }

  function drawTree() {
    const canvas = document.getElementById("treeCanvas");
    if (!canvas) return;
    const W = canvas.clientWidth || 680;
    const H = canvas.clientHeight || 430;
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
    const qLower = treeSearch.trim().toLowerCase();
    const matchSet = new Set();
    if (qLower.length >= 2) {
      graph.nodes.forEach(n => {
        const hay = (n.name + " " + (n.stats || []).join(" ")).toLowerCase();
        if (hay.includes(qLower)) matchSet.add(n.id);
      });
    }

    // Step 1: Draw world-space edges (inactive first, then glowing allocated edges)
    ctx.save();
    ctx.translate(W / 2, H / 2);
    ctx.scale(cam.zoom, cam.zoom);
    ctx.translate(-cam.x, -cam.y);

    const strokeEdge = (uId, vId, orb, color, pxWidth) => {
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
      ctx.lineWidth = pxWidth / cam.zoom;
      ctx.lineCap = "round";
      ctx.stroke();
    };

    const activeEdges = [];
    graph.edges.forEach(e => {
      const a1 = state.activeSet.has(e[0]);
      const a2 = state.activeSet.has(e[1]);
      if (a1 && a2) {
        activeEdges.push(e);
      } else if (a1 || a2) {
        strokeEdge(e[0], e[1], e[2], "rgba(148, 163, 184, 0.38)", 1.6);
      } else {
        strokeEdge(e[0], e[1], e[2], "rgba(148, 163, 184, 0.20)", 1.15);
      }
    });
    activeEdges.forEach(e => {
      const hasNew = state.newSet.has(e[0]) || state.newSet.has(e[1]);
      strokeEdge(e[0], e[1], e[2], hasNew ? "rgba(56, 189, 248, 0.35)" : "rgba(245, 158, 11, 0.32)", 6.5);
      strokeEdge(e[0], e[1], e[2], hasNew ? "#38bdf8" : "#f59e0b", 2.8);
    });
    ctx.restore();

    // Step 2: Project nodes to screen space & sort landmarks on top
    const drawList = graph.nodes.slice().sort((a, b) => {
      const prio = k => (k === 5 || k === 6 ? 4 : k === 3 ? 3 : k === 2 || k === 4 ? 2 : 1);
      const pa = prio(a.kind) + (state.activeSet.has(a.id) ? 5 : 0);
      const pb = prio(b.kind) + (state.activeSet.has(b.id) ? 5 : 0);
      return pa - pb;
    });

    screenNodes = [];
    const scaleFactor = Math.pow(cam.zoom / 0.20, 0.55);
    const placedLabels = [];
    const labelCandidates = [];

    drawList.forEach(n => {
      const sx = (n.x - cam.x) * cam.zoom + W / 2;
      const sy = (n.y - cam.y) * cam.zoom + H / 2;
      if (sx < -30 || sx > W + 30 || sy < -30 || sy > H + 30) return;

      const isAct = state.activeSet.has(n.id);
      const isNew = isAct && state.newSet.has(n.id);
      const isMatch = matchSet.has(n.id);
      const isSel = (n.id === selectedNodeId || n.id === hoveredNodeId);
      const attrCode = state.attrMap[String(n.id)];

      let baseR = 4.2;
      if (n.kind === 2 || n.kind === 4) baseR = 7.8;
      else if (n.kind === 3) baseR = 9.5;
      else if (n.kind === 5 || n.kind === 6) baseR = 11.5;
      else if (n.kind === 1) baseR = 4.6;
      const r = clamp(baseR * scaleFactor, n.kind >= 2 ? 6.0 : 3.2, 16.0);
      screenNodes.push({ n, sx, sy, r: Math.max(r + 4, 9) });

      let fill = "#1e293b";
      let stroke = "#475569";
      let lw = 1.2;

      if (isAct) {
        if (n.kind === 5 || n.kind === 6) {
          fill = "#f59e0b";
          stroke = "#fef08a";
          lw = 2.2;
        } else if (n.kind === 1 && attrCode) {
          fill = attrCode === "D" ? "#166534" : (attrCode === "I" ? "#075985" : "#7f1d1d");
          stroke = attrCode === "D" ? "#4ade80" : (attrCode === "I" ? "#38bdf8" : "#f87171");
          lw = 1.8;
        } else {
          fill = isNew ? "#0e7490" : "#b45309";
          stroke = isNew ? "#38bdf8" : "#fbbf24";
          lw = (n.kind >= 2 ? 2.2 : 1.7);
        }
      } else if (n.kind === 2 || n.kind === 3) {
        fill = "#182032";
        stroke = "#64748b";
        lw = 1.4;
      }

      if (isMatch) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + 5, 0, Math.PI * 2);
        ctx.strokeStyle = "#fde047";
        ctx.lineWidth = 2;
        ctx.stroke();
      }
      if (isSel) {
        ctx.beginPath();
        ctx.arc(sx, sy, r + 4, 0, Math.PI * 2);
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 2;
        ctx.stroke();
      }

      drawNodeShape(ctx, n, sx, sy, r, fill, stroke, lw);

      if (n.kind === 1 && isAct && attrCode && r >= 5.0) {
        ctx.fillStyle = "#f8fafc";
        ctx.font = "bold " + Math.round(clamp(r * 1.15, 8, 12)) + "px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(attrCode, sx, sy + 0.5);
      } else if (n.kind === 5 || n.kind === 6) {
        ctx.fillStyle = "#111827";
        ctx.font = "bold " + Math.round(clamp(r * 0.9, 8, 11)) + "px sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(n.kind === 6 ? "A" : "S", sx, sy + 0.5);
      }

      if ((isAct && (n.kind === 2 || n.kind === 3 || n.kind === 5 || n.kind === 6)) || isSel || isMatch) {
        if (n.name) {
          const pri = isSel ? 100 : (isNew ? 80 : (isAct ? 60 : 40));
          labelCandidates.push({ n, sx, sy, r, isNew, isSel, pri });
        }
      }
    });

    // Step 3: Draw collision-avoided floating landmark labels
    labelCandidates.sort((a, b) => b.pri - a.pri);
    ctx.font = "600 11px Segoe UI, sans-serif";
    ctx.textBaseline = "middle";
    labelCandidates.forEach(c => {
      const txt = c.n.name;
      const tw = ctx.measureText(txt).width + 10;
      const th = 17;
      const lx = clamp(c.sx - tw / 2, 4, W - tw - 4);
      const ly = clamp(c.sy - c.r - th - 4, 4, H - th - 4);
      const collides = placedLabels.some(b =>
        !(lx + tw + 2 < b.x || lx > b.x + b.w + 2 || ly + th + 2 < b.y || ly > b.y + b.h + 2)
      );
      if (collides && !c.isSel) return;
      placedLabels.push({ x: lx, y: ly, w: tw, h: th });
      ctx.fillStyle = "rgba(11, 14, 20, 0.88)";
      ctx.strokeStyle = c.isSel ? "#ffffff" : (c.isNew ? "#38bdf8" : "#f59e0b");
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.roundRect ? ctx.roundRect(lx, ly, tw, th, 4) : ctx.rect(lx, ly, tw, th);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = "#f8fafc";
      ctx.textAlign = "left";
      ctx.fillText(txt, lx + 5, ly + th / 2 + 0.5);
    });
  }

  function updateNodeInspector(nid) {
    const inspEl = document.getElementById("treeInspector");
    if (!inspEl) return;
    const n = nodeMap.get(nid);
    if (!n) {
      inspEl.innerHTML = '<span style="color:var(--muted-foreground);">Click or hover any node on the Passive Tree (or click a Notable pill below) to inspect stats, node ID, and Dex/Int/Str override.</span>';
      return;
    }
    const state = getActiveTreeState();
    const { title, stats } = getNodeTextDetails(n, state.attrMap);
    const badge = state.activeSet.has(n.id)
      ? (state.newSet.has(n.id) ? '<span class="badge accent">New This Stage</span>' : '<span class="badge">Allocated</span>')
      : '<span class="badge">Unallocated</span>';
    inspEl.innerHTML =
      '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;align-items:center;">' +
        '<div><strong>' + esc(title) + '</strong> <span style="font-size:11px;color:var(--muted-foreground);">(ID ' + n.id + ')</span></div>' +
        badge +
      '</div>' +
      (stats.length ? '<div style="margin-top:4px;color:var(--foreground);font-size:11px;">' + stats.map(s => esc(s)).join(" &bull; ") + '</div>' : '');
  }

  function extractPickGem(rawPick) {
    const s = String(rawPick || "").trim();
    const after = s.includes("->") ? s.split("->").slice(1).join("->").trim() : s;
    return after.replace(/\\s*\\([^)]*\\)\\s*/g, " ").trim();
  }

  function updateGemDetail(rawGem) {
    const boxes = [document.getElementById("gemDetailBox"), document.getElementById("lvlGemDetailBox")].filter(Boolean);
    if (!boxes.length) return;
    let htmlOut = '<span style="color:var(--muted-foreground);">Click or hover any gem socket above to see PoE2 base tags, Spirit cost, and skill description.</span>';
    if (rawGem) {
      const gm = GEM_META[rawGem] || {};
      const pills = [
        gm.type ? '<span class="badge">' + esc(gm.type) + '</span>' : '',
        gm.spirit ? '<span class="badge accent">' + gm.spirit + ' Spirit</span>' : '',
        gm.tags ? '<span class="badge">' + esc(gm.tags) + '</span>' : '',
        gm.preview ? '<span class="badge accent">Launch 1.0 Reveal</span>' : '',
      ].filter(Boolean).join(" ");
      htmlOut =
        '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;align-items:center;">' +
          '<strong>' + esc(rawGem) + (gm.matched && gm.matched !== rawGem ? ' <span style="font-weight:400;color:var(--muted-foreground);">(DB: ' + esc(gm.matched) + ')</span>' : '') + '</strong>' +
          '<div>' + pills + '</div>' +
        '</div>' +
        (gm.desc ? '<div style="margin-top:4px;color:var(--muted-foreground);">' + esc(gm.desc) + '</div>' : '');
    }
    boxes.forEach(b => { b.innerHTML = htmlOut; });
  }

  function wireTreeEvents() {
    const canvas = document.getElementById("treeCanvas");
    const tipEl = document.getElementById("treeTooltip");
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

    let drag = { active: false, moved: false, sx: 0, sy: 0, cx: 0, cy: 0 };
    canvas.addEventListener("pointerdown", e => {
      drag = { active: true, moved: false, sx: e.clientX, sy: e.clientY, cx: cam.x, cy: cam.y };
      canvas.classList.add("dragging");
      try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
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
      if (nextHover !== hoveredNodeId) {
        hoveredNodeId = nextHover;
        drawTree();
      }
      if (node && tipEl) {
        const state = getActiveTreeState();
        const { title, stats } = getNodeTextDetails(node, state.attrMap);
        tipEl.innerHTML =
          '<div style="font-weight:700;color:var(--primary);margin-bottom:3px;">' + esc(title) + '</div>' +
          (stats.length ? stats.map(s => '<div>' + esc(s) + '</div>').join("") : '<div style="color:var(--muted-foreground);">Small travel passive</div>');
        const W = canvas.clientWidth || 680;
        const H = canvas.clientHeight || 430;
        tipEl.style.left = clamp(x + 12, 6, W - 265) + "px";
        tipEl.style.top = clamp(y + 12, 6, H - 105) + "px";
        tipEl.style.display = "block";
      } else if (tipEl) {
        tipEl.style.display = "none";
      }
    });
    const endDrag = e => {
      if (drag.active && !drag.moved) {
        const { node } = hitTest(e.clientX, e.clientY);
        selectedNodeId = node ? node.id : null;
        drawTree();
        updateNodeInspector(selectedNodeId);
        document.querySelectorAll(".notable-pill").forEach(p => {
          p.classList.toggle("selected", Number(p.getAttribute("data-nid")) === selectedNodeId);
        });
      }
      drag.active = false;
      canvas.classList.remove("dragging");
    };
    canvas.addEventListener("pointerup", endDrag);
    canvas.addEventListener("pointerleave", () => {
      drag.active = false;
      hoveredNodeId = null;
      canvas.classList.remove("dragging");
      if (tipEl) tipEl.style.display = "none";
      drawTree();
    });
    canvas.addEventListener("wheel", e => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.18 : 0.85;
      cam.zoom = clamp(cam.zoom * factor, 0.04, 1.2);
      drawTree();
    }, { passive: false });
    canvas.addEventListener("dblclick", e => {
      const { node } = hitTest(e.clientX, e.clientY);
      if (node) { cam.x = node.x; cam.y = node.y; }
      cam.zoom = clamp(cam.zoom * 1.35, 0.04, 1.2);
      drawTree();
    });

    const zoomAt = mult => { cam.zoom = clamp(cam.zoom * mult, 0.04, 1.2); drawTree(); };
    document.getElementById("btnTreeZoomIn")?.addEventListener("click", () => zoomAt(1.25));
    document.getElementById("btnTreeZoomOut")?.addEventListener("click", () => zoomAt(0.8));
    document.getElementById("btnTreeFit")?.addEventListener("click", () => { fitTreeCamera(); drawTree(); });

    document.querySelectorAll("[data-tree-mode]").forEach(btn => {
      btn.addEventListener("click", () => {
        treeViewMode = btn.getAttribute("data-tree-mode");
        treeStep = null;
        selectedNodeId = null;
        renderStage(true);
      });
    });

    const slider = document.getElementById("treeStepSlider");
    const stepLbl = document.getElementById("treeStepLbl");
    const setStep = val => {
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
        const targetMode = asc ? ("asc:" + asc) : "main";
        selectedNodeId = nid;
        if (treeViewMode !== targetMode) {
          treeViewMode = targetMode;
          treeStep = null;
          renderStage(false);
        } else {
          buildActiveGraph();
        }
        const n = nodeMap.get(nid);
        if (n) {
          cam.x = n.x;
          cam.y = n.y;
          cam.zoom = Math.max(cam.zoom, asc ? 0.30 : 0.25);
        }
        drawTree();
        updateNodeInspector(nid);
        document.querySelectorAll(".notable-pill").forEach(p => {
          p.classList.toggle("selected", Number(p.getAttribute("data-nid")) === selectedNodeId);
        });
      });
    });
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
    const dps = Math.max(off.combined_dps || 0, off.full_dps || 0, (off.total_dps || 0) + (off.total_dot_dps || 0));
    const crit = off.crit_chance != null ? Number(off.crit_chance).toFixed(1) + "%" : "-";
    const spd = off.speed ? Number(off.speed).toFixed(2) + "/s" : "-";
    const pool = (dfn.life || 0) + (dfn.energy_shield || 0);
    const spTot = dfn.spirit || 0;
    const spUnres = dfn.spirit_unreserved != null ? dfn.spirit_unreserved : spTot;
    const mh = Math.min(dfn.phys_max_hit || 0, dfn.fire_max_hit || 0, dfn.cold_max_hit || 0, dfn.lightning_max_hit || 0);
    const chaosMh = dfn.chaos_max_hit || 0;
    const resStr = Math.round(dfn.fire_res || 0) + " / " + Math.round(dfn.cold_res || 0) + " / " + Math.round(dfn.lightning_res || 0) + " / " + Math.round(dfn.chaos_res || 0);

    let dpsBoxesHtml = '<div class="stat-box"><div class="stat-k">Effective DPS</div><div class="stat-v">' + fmtNum(dps) + '</div></div>';
    if (mapS || bossS) {
      const clearDps = (mapS && mapS.combined_dps != null) ? mapS.combined_dps : (off.combined_dps || dps);
      const fullTrig = (mapS && mapS.full_dps && mapS.full_dps > clearDps * 1.05) ? (' <span style="font-size:11px;color:var(--muted-foreground);">(' + fmtNum(mapS.full_dps) + ' full)</span>') : '';
      const bossDps = (bossS && bossS.combined_dps != null) ? bossS.combined_dps : clearDps;
      const ambTag = (ambS && ambS.combined_dps) ? (' <span style="font-size:11px;color:var(--accent);">(' + esc(ambS.stat_set_label || "Ambush") + ' ' + fmtNum(ambS.combined_dps) + ')</span>') : '';
      const bossLbl = (bossS && bossS.enemy_is_boss && bossS.enemy_is_boss !== "None") ? bossS.enemy_is_boss : "Boss";
      dpsBoxesHtml =
        '<div class="stat-box"><div class="stat-k">Clear DPS (Normal)</div><div class="stat-v">' + fmtNum(clearDps) + fullTrig + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Boss DPS (' + esc(bossLbl) + ')</div><div class="stat-v">' + fmtNum(bossDps) + ambTag + '</div></div>';
    }

    const showSteps = activeSection === "all" || activeSection === "leveling";
    const showTree = activeSection === "all" || activeSection === "tree";
    const showSkills = activeSection === "all" || activeSection === "skills";
    const showGear = activeSection === "all" || activeSection === "gear";
    const showCheck = activeSection === "all" || activeSection === "checklist";

    // Build Granular Step-by-Step Leveling Walkthrough (earliest campaign stages)
    const rawSteps = st.leveling_steps || [];
    let levelingSectionHtml = "";
    let defaultDetailGem = selectedGemKey;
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
        const picksHtml = (lv.uncut_picks || []).map(pick => {
          const gKey = extractPickGem(pick);
          if (!defaultDetailGem && gKey) defaultDetailGem = gKey;
          const gm = GEM_META[gKey] || { color: "hyb" };
          const clr = "c-" + (gm.color || "hyb");
          const isSel = selectedGemKey && gKey && selectedGemKey === gKey;
          return '<button type="button" class="gem-socket ' + clr + (isSel ? " selected" : "") + '" data-gem="' + esc(gKey) + '">' +
            '<span class="sock-dot ' + clr + '"></span>' +
            '<span>' + esc(pick) + '</span>' +
          '</button>';
        }).join("");
        const socketsHtml = (lv.socket_changes || []).map(sc => '<span class="lvl-chip">' + esc(sc) + '</span>').join("");
        return '<div class="lvl-step' + (done ? ' done' : (isNext ? ' next-up' : '')) + '">' +
          '<label class="lvl-head">' +
            '<input type="checkbox" data-k="' + esc(k) + '" ' + (done ? 'checked' : '') + '>' +
            '<span class="lvl-badge">' + esc(lv.level) + '</span>' +
            '<strong>' + esc(lv.headline) + '</strong>' +
            (lv.zone_or_quest ? '<span class="lvl-zone">(' + esc(lv.zone_or_quest) + ')</span>' : '') +
            (isNext ? '<span class="lvl-next-pill">Next Up</span>' : '') +
          '</label>' +
          '<div class="lvl-body">' +
            (picksHtml ? '<div class="lvl-picks"><span class="lvl-lbl">Uncut Gems</span>' + picksHtml + '</div>' : '') +
            (socketsHtml ? '<div class="lvl-row"><span class="lvl-lbl">Socket &amp; Link</span><span>' + socketsHtml + '</span></div>' : '') +
            (lv.passive_tip ? '<div class="lvl-row"><span class="lvl-lbl">Passives Next</span><span>' + esc(lv.passive_tip) + '</span></div>' : '') +
            (lv.gear_or_vendor_tip ? '<div class="lvl-row"><span class="lvl-lbl">Vendor / Gear</span><span>' + esc(lv.gear_or_vendor_tip) + '</span></div>' : '') +
            (lv.combat_tip ? '<div class="lvl-row"><span class="lvl-lbl">Rotation Now</span><span>' + esc(lv.combat_tip) + '</span></div>' : '') +
          '</div>' +
        '</div>';
      }).join("");
      levelingSectionHtml =
        '<div class="subpanel">' +
          '<h4>Step-by-Step Leveling Walkthrough (Exact Gem &amp; Quest Order)</h4>' +
          '<div class="lvl-progress">' +
            '<span><strong>Progress:</strong> <span style="color:var(--primary);">' + stepsDone + ' / ' + rawSteps.length + ' Steps Completed</span></span>' +
            '<span style="color:var(--muted-foreground);">Follow in order from your first Beach drop &rarr; hover/click any gem chip for PoE2 stats</span>' +
          '</div>' +
          stepCardsHtml +
          '<div id="lvlGemDetailBox" class="gem-detail-box"></div>' +
        '</div>';
    }

    // Build Passive Tree Panel HTML
    const ts = (TREE.stages && TREE.stages[activeIdx]) || { allocated: [], order: [], ascName: "", ascAllocated: [], notables: [] };
    const ascKeys = Object.keys(TREE.ascendancies || {});
    const mainPts = (ts.paidCount != null) ? ts.paidCount : Math.max(0, (ts.allocated || []).length - (TREE.classStartId ? 1 : 0));
    const treeModeButtons =
      '<button type="button" class="btn sm ' + (treeViewMode === "main" ? "active" : "") + '" data-tree-mode="main">Main Tree (' + mainPts + ' pts)</button>' +
      ascKeys.map(ak => {
        const cnt = (ts.ascName === ak && ts.ascAllocated && ts.ascAllocated.length)
          ? ((ts.ascPaidCount != null) ? ts.ascPaidCount : Math.max(0, ts.ascAllocated.length - 1))
          : 0;
        const m = "asc:" + ak;
        return '<button type="button" class="btn sm ' + (treeViewMode === m ? "active" : "") + '" data-tree-mode="' + esc(m) + '">' + esc(ak) + (cnt ? " (" + cnt + " pts)" : "") + '</button>';
      }).join("");

    const statePreview = getActiveTreeState();
    const notablePillsHtml = (ts.notables || []).map(nb => {
      const cls = "notable-pill" + (nb.asc ? " is-asc" : (nb.isNew ? " is-new" : "")) + (nb.id === selectedNodeId ? " selected" : "");
      return '<button type="button" class="' + cls + '" data-nid="' + nb.id + '" data-asc="' + esc(nb.asc || "") + '">' +
        (nb.asc ? "Asc: " : "") + esc(nb.name) + (nb.isNew ? " +" : "") + '</button>';
    }).join("");

    const treeSectionHtml = showTree ? (
      '<div class="subpanel">' +
        '<h4>Interactive Passive Skill Tree (Patch 1.0 Geometry)</h4>' +
        '<div class="tree-toolbar">' +
          '<div class="tree-group">' + treeModeButtons + '</div>' +
          '<div class="tree-group">' +
            '<input id="treeSearchInput" class="tree-search" type="search" placeholder="Search passive..." value="' + esc(treeSearch) + '">' +
            '<button type="button" class="btn sm" id="btnTreeZoomIn">+</button>' +
            '<button type="button" class="btn sm" id="btnTreeZoomOut">&minus;</button>' +
            '<button type="button" class="btn sm" id="btnTreeFit">Fit</button>' +
          '</div>' +
        '</div>' +
        '<div class="tree-slider-bar">' +
          '<button type="button" class="btn sm" id="btnStepPrev">&#9664;</button>' +
          '<input id="treeStepSlider" class="tree-slider" type="range" min="0" max="' + statePreview.maxStep + '" value="' + statePreview.curStep + '">' +
          '<button type="button" class="btn sm" id="btnStepNext">&#9654;</button>' +
          '<button type="button" class="btn sm" id="btnStepAll">Full</button>' +
          '<span id="treeStepLbl" class="tree-step-lbl">Step ' + statePreview.curStep + ' / ' + statePreview.maxStep + '</span>' +
        '</div>' +
        '<div class="tree-canvas-wrap">' +
          '<canvas id="treeCanvas" class="tree-canvas"></canvas>' +
          '<div id="treeTooltip" class="tree-tooltip"></div>' +
          '<div class="tree-legend">' +
            '<span><span class="leg-dot" style="background:#f59e0b;"></span>Allocated</span>' +
            '<span><span class="leg-dot" style="background:#38bdf8;"></span>New in Stage</span>' +
            '<span><span class="leg-dot" style="background:#4ade80;"></span>Dex / <span style="color:#38bdf8;">Int</span> / <span style="color:#f87171;">Str</span> Choice</span>' +
            '<span><span class="leg-dot" style="background:#475569;"></span>Nearby Unallocated (Drag to pan, Ctrl+Wheel to zoom)</span>' +
          '</div>' +
        '</div>' +
        '<div id="treeInspector" class="tree-inspector"></div>' +
        (notablePillsHtml ? '<div class="notable-pills">' + notablePillsHtml + '</div>' : '') +
      '</div>'
    ) : "";

    // Build Maxroll Linked Skill Rows
    const stageSkills = st.skills || [];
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
        return (gi > 0 ? '<span class="link-bar" title="Linked Support"></span>' : '') +
          '<button type="button" class="gem-socket ' + clr + (isFirst ? " active-gem" : "") + (isSel ? " selected" : "") + '" data-gem="' + esc(g) + '">' +
            '<span class="sock-dot ' + clr + '"></span>' +
            '<span>' + esc(g) + '</span>' +
          '</button>';
      }).join("");
      const spCost = Number(sk.spirit_cost || 0);
      return '<div class="skill-row role-' + esc(sk.role || "Main") + '">' +
        '<div class="skill-row-head">' +
          '<div><span class="role-tag">' + esc(sk.role || "Main") + '</span> <strong style="margin-left:5px;">' + esc(sk.label) + '</strong></div>' +
          (spCost > 0 ? '<span class="badge accent">' + spCost + ' Spirit</span>' : '<span class="badge">0 Spirit</span>') +
        '</div>' +
        '<div class="skill-chain">' + chainHtml + '</div>' +
        (sk.notes ? '<div class="skill-note">' + esc(sk.notes) + '</div>' : '') +
      '</div>';
    }).join("");

    const skillsSectionHtml = showSkills ? (
      '<div class="subpanel">' +
        '<h4>Skills, Links &amp; Spirit Setup</h4>' +
        '<div class="spirit-bar">' +
          '<div style="font-size:12px;"><strong>Planned Skill Spirit:</strong> <span style="color:var(--primary);">' + totalSkillSpirit + ' Spirit</span> <span style="color:var(--muted-foreground);">(' + Math.round(spTot) + ' PoB2 cap / ' + Math.round(spUnres) + ' unreserved)</span></div>' +
          '<div class="tree-group">' + roleFilterHtml + '</div>' +
        '</div>' +
        skillsRowsHtml +
        '<div id="gemDetailBox" class="gem-detail-box"></div>' +
      '</div>'
    ) : "";

    // Build Full-Width Gear & Rune Table
    const gearRows = (st.gear_priorities || []).map(g => {
      const baseTxt = g.target_base && g.unique_option
        ? (g.target_base + " (Alt: " + g.unique_option + ")")
        : (g.target_base || g.unique_option || "Rare");
      const statsHtml = (g.priority_stats || []).map(s => '<span class="stat-pill">' + esc(s) + '</span>').join("");
      return '<tr><td><strong>' + esc(g.slot) + '</strong></td><td>' + esc(baseTxt) + '</td><td>' + (statsHtml || "-") + '</td><td><span class="gem-chip">' + esc(g.rune_or_soul_core || "-") + '</span></td></tr>';
    }).join("");

    const gearSectionHtml = showGear ? (
      '<div class="subpanel">' +
        '<h4>Gear, Bases &amp; Rune Priorities</h4>' +
        '<table class="gear-tbl"><thead><tr><th style="width:15%;">Slot</th><th style="width:28%;">Base / Unique Target</th><th style="width:39%;">Priority Stats</th><th style="width:18%;">Rune / Core</th></tr></thead><tbody>' + gearRows + '</tbody></table>' +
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
    const readyCls = (reqTotal > 0 && reqDone === reqTotal) ? "ready" : "pending";
    const readyTxt = reqTotal > 0 ? ("Swap Readiness: " + reqDone + " / " + reqTotal + " Required") : "Stage Checklist";

    const checklistSectionHtml = showCheck ? (
      '<div class="two-col">' +
        '<div class="subpanel" style="margin-bottom:0;"><h4>Leveling &amp; Swap Checklist</h4>' +
          (chks.length ? '<div class="chk-ready ' + readyCls + '">' + readyTxt + '</div>' + chkHtml : '<div style="font-size:12px;color:var(--muted-foreground);">No prerequisites listed.</div>') +
        '</div>' +
        '<div class="subpanel" style="margin-bottom:0;"><h4>Passive &amp; Ascendancy Notes</h4>' +
          (ascHtml ? '<div style="margin-bottom:8px;">' + ascHtml + '</div>' : '') +
          '<ul class="clean">' + passivesHtml + '</ul>' +
        '</div>' +
      '</div>'
    ) : "";

    bodyEl.innerHTML =
      '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px;margin-bottom:10px;">' +
        '<div style="font-size:13px;">' + esc(st.summary) + '</div>' +
        '<span class="badge accent">Stage Feel: ' + esc(fa.grade || "A") + ' (' + (fa.overall_score != null ? Number(fa.overall_score).toFixed(1) : "-") + '/10)</span>' +
      '</div>' +
      '<div class="stats-grid">' +
        dpsBoxesHtml +
        '<div class="stat-box"><div class="stat-k">Crit / Speed</div><div class="stat-v">' + esc(crit) + ' &bull; ' + esc(spd) + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Life + ES Pool</div><div class="stat-v">' + fmtNum(pool) + ' (' + fmtNum(dfn.life) + ' / ' + fmtNum(dfn.energy_shield) + ')</div></div>' +
        '<div class="stat-box"><div class="stat-k">Phys/Ele Max Hit</div><div class="stat-v">' + fmtNum(mh) + (chaosMh ? ' <span style="font-size:11px;color:var(--muted-foreground);">(Ch ' + fmtNum(chaosMh) + ')</span>' : '') + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Spirit (Free / Tot)</div><div class="stat-v">' + Math.round(spUnres) + ' / ' + Math.round(spTot) + '</div></div>' +
        '<div class="stat-box"><div class="stat-k">Res (F / C / L / Ch)</div><div class="stat-v" style="font-size:12px;">' + resStr + '</div></div>' +
      '</div>' +
      levelingSectionHtml +
      treeSectionHtml +
      skillsSectionHtml +
      gearSectionHtml +
      checklistSectionHtml;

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
      btn.addEventListener("click", () => {
        selectedGemKey = gName;
        updateGemDetail(gName);
        bodyEl.querySelectorAll('.gem-socket').forEach(b => b.classList.toggle("selected", b.getAttribute("data-gem") === gName));
      });
      btn.addEventListener("mouseenter", () => updateGemDetail(gName));
    });
    if (showSkills || (showSteps && rawSteps.length)) updateGemDetail(defaultDetailGem);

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
      verifyEl.innerHTML = '<div style="font-size:12px;color:var(--muted-foreground);">No server-side risks flagged.</div>';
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
    scorecard = spec.scorecard or (spec.stages[-1].feel_audit if spec.stages else {})
    overall_score = float(scorecard.get("overall_score", 0.0) or 0.0)
    grade = str(scorecard.get("grade", "A"))
    scores = scorecard.get("scores", {})
    radar_svg = _render_radar_svg(scores)

    payload = {
        "slug": spec.slug,
        "title": spec.title,
        "shareCode": share_code,
        "agentSnippet": agent_snippet,
        "stages": [_compact_stage_for_ui(st) for st in spec.stages],
        "verificationTests": [vt.model_dump() for vt in spec.verification_tests],
        "tree": build_guide_tree_payload(spec),
        "gemMeta": _build_gem_meta_map(spec),
    }

    bars_html = []
    for key, lbl in _RADAR_AXES:
        entry = scores.get(key) or {}
        val = float(entry.get("score", 0.0))
        note = str(entry.get("note", ""))
        pct = max(0, min(100, val * 10.0))
        bars_html.append(
            f'<div class="bar-row">'
            f'<div class="bar-head"><span>{html.escape(lbl)}</span><span>{val:.1f} / 10</span></div>'
            f'<div class="bar-track"><div class="bar-fill" style="width:{pct:.1f}%"></div></div>'
            f'<div class="bar-note">{html.escape(note)}</div>'
            f'</div>'
        )

    gates_html = "".join(
        f'<span class="gate {html.escape(g.get("status", "PASS"))}">[{html.escape(g.get("status", "PASS"))}] {html.escape(g.get("category", ""))}: {html.escape(g.get("message", ""))}</span>'
        for g in (scorecard.get("gates") or [])
    )

    tags_html = "".join(f'<span class="badge">{html.escape(t)}</span>' for t in spec.playstyle_tags)
    pivot_badge = (
        f'<span class="badge accent">Optional Pivot: {html.escape(spec.endgame_pivot_ascendancy)}</span>'
        if spec.endgame_pivot_ascendancy
        else ""
    )

    mech_li = "".join(f"<li>{html.escape(m)}</li>" for m in spec.mechanic_proof)
    pros_li = "".join(f"<li>{html.escape(p)}</li>" for p in spec.pros)
    cons_li = "".join(f"<li>{html.escape(c)}</li>" for c in spec.cons)

    replacements = {
        "__THEME_CSS__": "" if embed_mode else _THEME_CSS,
        "__SHELL_CSS__": _SHELL_EMBED_CSS if embed_mode else _SHELL_FULL_CSS,
        "__EXTRA_CSS__": _EXTRA_CSS,
        "__TITLE_ESC__": html.escape(spec.title),
        "__SUBTITLE_ESC__": html.escape(spec.subtitle or spec.overview[:160]),
        "__PATCH_ESC__": html.escape(spec.patch),
        "__CLASS_ESC__": html.escape(spec.base_class),
        "__ASC_ESC__": html.escape(spec.ascendancy),
        "__BUDGET_ESC__": html.escape(spec.budget),
        "__PIVOT_BADGE__": pivot_badge,
        "__TAGS_HTML__": tags_html,
        "__GRADE_ESC__": html.escape(grade),
        "__OVERALL_SCORE__": f"{overall_score:.1f}",
        "__RADAR_SVG__": radar_svg,
        "__BARS_HTML__": "".join(bars_html),
        "__VERDICT_ESC__": html.escape(str(scorecard.get("verdict", ""))),
        "__GATES_HTML__": gates_html,
        "__OVERVIEW_ESC__": html.escape(spec.overview),
        "__MECH_LI__": mech_li,
        "__PROS_LI__": pros_li,
        "__CONS_LI__": cons_li,
        "__DATA_JSON__": _safe_json_for_script(payload),
    }

    doc = _HTML_TEMPLATE
    for k, v in replacements.items():
        doc = doc.replace(k, v)
    return doc


def render_guide_markdown(spec: BuildGuideSpec, share_code: str) -> str:
    """Render a clean Markdown build guide matching the Maxroll schema."""
    sc = spec.scorecard or (spec.stages[-1].feel_audit if spec.stages else {})
    lines = [
        f"# {spec.title}",
        "",
        f"**Patch:** {spec.patch} | **Class:** {spec.base_class} -> {spec.ascendancy} | **Budget:** {spec.budget} | **Feel Grade:** {sc.get('grade', 'A')} ({sc.get('overall_score', 0)}/10)",
        "",
        spec.overview,
        "",
        "## Feel & Playability Scorecard",
        f"- Verdict: {sc.get('verdict', '')}",
    ]
    for key, label in _RADAR_AXES:
        entry = (sc.get("scores") or {}).get(key) or {}
        lines.append(f"- **{label}:** {entry.get('score', 0)}/10 — {entry.get('note', '')}")

    lines.extend(["", "## Why It Works (Mechanic Proof)"])
    for m in spec.mechanic_proof:
        lines.append(f"- {m}")

    for st in spec.stages:
        ls = st.live_stats or {}
        off = ls.get("offense", {})
        dfn = ls.get("defense", {})
        scen = getattr(st, "scenarios", {}) or {}
        map_s = scen.get("mapping") or {}
        boss_s = scen.get("boss_sustained") or {}
        amb_s = scen.get("ambush_burst") or {}
        lines.extend(
            [
                "",
                f"## {st.label} ({st.level_range})",
                st.summary,
                f"- **Stats:** Combined DPS `{off.get('combined_dps', 0):,.1f}` | Full DPS `{off.get('full_dps', 0):,.1f}` | Poison DPS `{off.get('poison_dps', 0):,.1f}` | Life `{dfn.get('life', 0):.0f}` | ES `{dfn.get('energy_shield', 0):.0f}` | Spirit `{dfn.get('spirit_unreserved', 0):.0f}/{dfn.get('spirit', 0):.0f}` | Phys Max Hit `{dfn.get('phys_max_hit', 0):,.0f}` | Chaos Max Hit `{dfn.get('chaos_max_hit', 0):,.0f}`",
                f"- **Resists (F/C/L/Ch):** `{dfn.get('fire_res', 0):.0f}% / {dfn.get('cold_res', 0):.0f}% / {dfn.get('lightning_res', 0):.0f}% / {dfn.get('chaos_res', 0):.0f}%`",
            ]
        )
        if map_s or boss_s or amb_s:
            scen_parts: list[str] = []
            if map_s:
                scen_parts.append(f"Mapping Clear `{map_s.get('combined_dps', 0):,.1f}` DPS (Full w/ triggers `{map_s.get('full_dps', 0):,.1f}`)")
            if boss_s:
                scen_parts.append(f"Boss Sustained ({boss_s.get('enemy_is_boss', 'Boss')}) `{boss_s.get('combined_dps', 0):,.1f}` DPS")
            if amb_s:
                scen_parts.append(f"{amb_s.get('stat_set_label', 'Ambushing')} Burst `{amb_s.get('combined_dps', 0):,.1f}` DPS")
            lines.append(f"- **Scenario Breakdown:** " + " | ".join(scen_parts))
        if getattr(st, "leveling_steps", None):
            lines.append("- **Step-by-Step Leveling Walkthrough:**")
            for idx, lv in enumerate(st.leveling_steps, 1):
                z = f" ({lv.zone_or_quest})" if lv.zone_or_quest else ""
                lines.append(f"  - [ ] **{idx}. {lv.level}{z} — {lv.headline}**")
                if lv.uncut_picks:
                    lines.append(f"    - Uncut Gems: {'; '.join(lv.uncut_picks)}")
                if lv.socket_changes:
                    lines.append(f"    - Socket/Link: {'; '.join(lv.socket_changes)}")
                if lv.passive_tip:
                    lines.append(f"    - Passives Next: {lv.passive_tip}")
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
                    base_str = f"{g.target_base} (Alt: {g.unique_option})"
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


def publish_guide(
    spec: BuildGuideSpec,
    client: PoB2Client | None = None,
    save_xml_to_pob2: bool = False,
    guides_dir: Path | None = None,
    refresh_live: bool = True,
) -> dict[str, Any]:
    """Hydrate fresh stage live stats/PoB codes when `client` is given, encode POE2GUIDE1:, and write HTML/JSON/MD outputs."""
    ensure_directories()
    out_dir = Path(guides_dir or GUIDES_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_slug = re.sub(r"[^a-z0-9_-]+", "-", spec.slug.strip().lower()).strip("-") or "build-guide"
    spec.slug = safe_slug

    xml_paths: dict[str, str] = {}
    for st in spec.stages:
        refreshed = False
        if client is not None and st.build_id and (refresh_live or not st.pob_code or not st.live_stats):
            exp = client.call("export_build", build_id=st.build_id)
            st.pob_code = exp["pob_code"]
            st.live_stats = {
                "character": exp["stats"]["character"],
                "offense": exp["stats"]["offense"],
                "defense": exp["stats"]["defense"],
                "attributes": exp["stats"]["attributes"],
                "skills": exp["stats"]["skills"],
                "equipment": exp["stats"]["equipment"],
                "warnings": exp["stats"]["warnings"],
                "inferred_base_flags": exp["stats"].get("inferred_base_flags", []),
            }
            refreshed = True
            if save_xml_to_pob2:
                USER_POB2_BUILDS_DIR.mkdir(parents=True, exist_ok=True)
                xp = (USER_POB2_BUILDS_DIR / f"{safe_slug}-{st.stage_id}.xml").resolve()
                xp.write_text(exp["xml"], encoding="utf-8")
                xml_paths[st.stage_id] = str(xp)
        if st.live_stats and (refreshed or not st.feel_audit):
            if st.feel_audit and getattr(st, "scenarios", None) and (st.scenarios or {}).get("boss_sustained"):
                bs = st.scenarios["boss_sustained"]
                boss_proxy = {
                    "character": st.live_stats.get("character", {}),
                    "offense": bs,
                    "defense": bs.get("defense", st.live_stats.get("defense", {})),
                    "warnings": st.live_stats.get("warnings", []),
                }
                existing_tags = st.feel_audit.get("clear_tags")
                st.feel_audit = audit_build_feel(
                    st.live_stats,
                    stage_type=st.stage_type,
                    clear_tags=existing_tags,
                    boss_stats=boss_proxy,
                )
            elif not st.feel_audit:
                st.feel_audit = audit_build_feel(st.live_stats, stage_type=st.stage_type)
            else:
                st.feel_audit = audit_build_feel(st.live_stats, stage_type=st.stage_type, clear_tags=st.feel_audit.get("clear_tags"))

    if spec.stages and (not spec.scorecard or any(st.feel_audit for st in spec.stages)):
        for st in reversed(spec.stages):
            if st.feel_audit:
                spec.scorecard = st.feel_audit
                break

    share_code = encode_guide_share_code(spec)
    agent_prompt = format_agent_share_snippet(spec, share_code)

    json_path = (out_dir / f"{safe_slug}.guide.json").resolve()
    html_path = (out_dir / f"{safe_slug}.html").resolve()
    embed_path = (out_dir / f"{safe_slug}.embed.html").resolve()
    md_path = (out_dir / f"{safe_slug}.md").resolve()

    json_path.write_text(
        json.dumps({"share_code": share_code, "spec": spec.model_dump()}, indent=2),
        encoding="utf-8",
    )
    html_path.write_text(render_guide_html(spec, share_code, embed_mode=False), encoding="utf-8")
    embed_path.write_text(render_guide_html(spec, share_code, embed_mode=True), encoding="utf-8")
    md_path.write_text(render_guide_markdown(spec, share_code), encoding="utf-8")

    return {
        "slug": safe_slug,
        "title": spec.title,
        "overall_grade": spec.scorecard.get("grade", "A"),
        "overall_score": spec.scorecard.get("overall_score", 0.0),
        "share_code": share_code,
        "agent_share_prompt": agent_prompt,
        "html_path": str(html_path),
        "embed_html_path": str(embed_path),
        "json_path": str(json_path),
        "md_path": str(md_path),
        "xml_paths": xml_paths,
    }


def import_guide(
    share_code_or_path: str,
    client: PoB2Client | None = None,
    load_stages_into_pob: bool = True,
    guides_dir: Path | None = None,
) -> dict[str, Any]:
    """Decode a POE2GUIDE1: code or .guide.json file, render locally, and optionally load stages into live PoB2."""
    raw_in = (share_code_or_path or "").strip()
    if "POE2GUIDE1:" in raw_in:
        spec = decode_guide_share_code(raw_in)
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

    pub = publish_guide(spec, client=c if load_stages_into_pob else None, guides_dir=guides_dir)
    pub["stage_build_ids"] = stage_build_ids
    pub["stages_summary"] = [
        {
            "stage_id": st.stage_id,
            "label": st.label,
            "level_range": st.level_range,
            "build_id": st.build_id,
            "grade": st.feel_audit.get("grade"),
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
                        f'<span style="color:#f59e0b;font-weight:800;">{html.escape(str(g["grade"]))} ({g["score"]}/10)</span></div>'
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
