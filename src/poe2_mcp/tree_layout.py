"""Pure-Python Patch 1_0 Passive Skill Tree geometry and progression extractor."""

from __future__ import annotations

import html
import json
import math
import re
import sqlite3
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any

from poe2_mcp import quest_rewards
from poe2_mcp.config import DB_PATH, POB2_DIR
from poe2_mcp.guide_schema import BuildGuideSpec
from poe2_mcp.pob_codec import decode_pob_code


KIND_CODE_MAP: dict[str, int] = {
    "small": 0,
    "attr": 1,
    "notable": 2,
    "keystone": 3,
    "jewel": 4,
    "start": 5,
    "asc_start": 6,
}

_ATTR_OVERRIDE_RE = re.compile(r"<AttributeOverride\b([^>]*)/?>", re.IGNORECASE)
_ATTR_PROP_RE = re.compile(r'(dexNodes|intNodes|strNodes)="([^"]*)"')
_SPEC_NODES_RE = re.compile(r'<Spec\b[^>]*\bnodes="([^"]*)"', re.IGNORECASE)
_SPEC_ASC_RE = re.compile(r'<Spec\b[^>]*\bascendancyInternalId="([^"]*)"', re.IGNORECASE)
_WS1_RE = re.compile(r'<WeaponSet1\b[^>]*\bnodes="([^"]*)"', re.IGNORECASE)
_WS2_RE = re.compile(r'<WeaponSet2\b[^>]*\bnodes="([^"]*)"', re.IGNORECASE)


def _unescape_lua_str(raw: str) -> str:
    return (
        raw.replace("\\n", "\n")
        .replace('\\"', '"')
        .replace("\\\\", "\\")
    )


def _default_tree_lua_path() -> Path:
    return (POB2_DIR / "src" / "TreeData" / "1_0" / "tree.lua").resolve()


def web_tree_assets() -> Path:
    """Use one matching set of WebP sheets and coordinates, even on PoB2's DDS export."""
    vendor = _default_tree_lua_path().parent
    if (vendor / "skills.webp").is_file() and (vendor / "frame.webp").is_file():
        return vendor
    return Path(__file__).resolve().parents[2] / "docs" / "assets" / "tree"


@lru_cache(maxsize=2)
def load_tree_layout(tree_lua_path: str | None = None) -> dict[str, Any]:
    """Parse PoB2 Patch 1_0 `tree.lua` geometry, connections, and class-switchable options."""
    path = Path(tree_lua_path) if tree_lua_path else _default_tree_lua_path()
    if not path.exists():
        return {"orbit_radii": [], "nodes": {}, "class_starts": {}, "asc_starts": {}}

    txt = path.read_text(encoding="utf-8", errors="replace")

    m_const = re.search(r"^\tconstants=\{(.*?)\n\t\},", txt, re.M | re.S)
    if not m_const:
        return {"orbit_radii": [], "nodes": {}, "class_starts": {}, "asc_starts": {}}
    const_txt = m_const.group(1)

    m_radii = re.search(r"orbitRadii=\{(.*?)\}", const_txt, re.S)
    orbit_radii = (
        [float(x) for x in re.findall(r"\[\d+\]=([-0-9.eE]+)", m_radii.group(1))]
        if m_radii
        else []
    )

    m_ang_blk = re.search(r"orbitAnglesByOrbit=\{(.*?)\n\t\t\},", const_txt, re.S)
    orbit_angles: dict[int, list[float]] = {}
    if m_ang_blk:
        for m_o in re.finditer(r"\[(\d+)\]=\{(.*?)\}", m_ang_blk.group(1), re.S):
            oid = int(m_o.group(1)) - 1
            orbit_angles[oid] = [
                float(x) for x in re.findall(r"\[\d+\]=([-0-9.eE]+)", m_o.group(2))
            ]

    groups: dict[int, tuple[float, float]] = {}
    m_grp = re.search(r"^\tgroups=\{(.*?)\n\t\},", txt, re.M | re.S)
    if m_grp:
        for m_g in re.finditer(r"\t\t\[(\d+)\]=\{(.*?)\n\t\t\}", m_grp.group(1), re.S):
            gid = int(m_g.group(1))
            body = m_g.group(2)
            mx = re.search(r"\bx=([-0-9.eE]+)", body)
            my = re.search(r"\by=([-0-9.eE]+)", body)
            if mx and my:
                groups[gid] = (float(mx.group(1)), float(my.group(1)))

    # Parse spriteCoords for real PoE2 passive icons (skills.webp) and ornate frames (frame.webp)
    frame_sprites: dict[str, list[int]] = {}
    skill_sprites: dict[str, list[int]] = {}
    m_fr = re.search(r'\["frame\.webp"\]=\{(.*?)\n\t\t\},?', txt, re.S)
    if m_fr:
        for fm in re.finditer(
            r'([A-Za-z0-9_]+)=\{\s*h=(\d+),\s*w=(\d+),\s*x=(\d+),\s*y=(\d+)\s*\}',
            m_fr.group(1),
        ):
            frame_sprites[fm.group(1)] = [int(fm.group(4)), int(fm.group(5)), int(fm.group(3)), int(fm.group(2))]
    m_sk = re.search(r'\["skills\.webp"\]=\{(.*?)\n\t\t\},?', txt, re.S)
    if m_sk:
        for sm in re.finditer(
            r'\["([^"]+)"\]=\{\s*h=(\d+),\s*w=(\d+),\s*x=(\d+),\s*y=(\d+)\s*\}',
            m_sk.group(1),
        ):
            skill_sprites[sm.group(1)] = [int(sm.group(4)), int(sm.group(5)), int(sm.group(3)), int(sm.group(2))]

    # Parse background-<class>.webp & group-background.webp sprite rects + ascendancy background centers
    bg_sprites: dict[str, list[int]] = {}
    for bgm in re.finditer(r'\["(background-[a-z]+\.webp|group-background\.webp)"\]=\{(.*?)\n\t\t\},?', txt, re.S):
        body = bgm.group(2)
        for sm in re.finditer(
            r'(?:\["([^"]+)"\]|([A-Za-z0-9_]+))=\{\s*h=(\d+),\s*w=(\d+),\s*x=(\d+),\s*y=(\d+)\s*\}',
            body,
        ):
            key = sm.group(1) or sm.group(2)
            bg_sprites[key] = [int(sm.group(5)), int(sm.group(6)), int(sm.group(4)), int(sm.group(3))]

    # Recent PoB2 uses DDS textures. The viewer already ships WebP sheets. Look
    # up their rectangles by art path, keeping all gameplay data in the new tree.
    atlas = web_tree_assets() / "atlas.json"
    if not skill_sprites and not frame_sprites and atlas.is_file():
        coords = json.loads(atlas.read_text(encoding="utf-8"))
        frame_sprites = coords["frames"]
        bg_sprites = coords["backgrounds"]
        skill_sprites = {key + ext: rect for key, rect in coords["icons"].items() for ext in (".dds", ".png")}

    asc_backgrounds: dict[str, dict[str, Any]] = {}
    class_backgrounds: dict[str, dict[str, Any]] = {}
    m_cls_blk = re.search(r"^\tclasses=\{(.*?)\n\t\},", txt, re.M | re.S)
    if m_cls_blk:
        cls_chunks = m_cls_blk.group(1).split("\n\t\t[")
        for cch in cls_chunks[1:]:
            m_cn = re.search(r'\n\t\t\tname="([^"]+)"', cch)
            if not m_cn:
                continue
            cname = m_cn.group(1)
            m_cbg = re.search(r'\n\t\t\tbackground=\{(.*?)\n\t\t\t\},', cch, re.S)
            if m_cbg:
                m_img = re.search(r'image="([^"]+)"', m_cbg.group(1))
                if m_img:
                    img_key = m_img.group(1)
                    class_backgrounds[cname] = {
                        "image": img_key,
                        "rect": bg_sprites.get(img_key),
                    }
            m_ascs = re.search(r"\n\t\t\tascendancies=\{(.*?)\n\t\t\t\},", cch, re.S)
            if m_ascs:
                for ach in m_ascs.group(1).split("\n\t\t\t\t[")[1:]:
                    m_an = re.search(r'\n\t\t\t\t\tname="([^"]+)"', ach)
                    m_iid = re.search(r'\n\t\t\t\t\tinternalId="([^"]+)"', ach)
                    m_abg = re.search(r"\n\t\t\t\t\tbackground=\{(.*?)\n\t\t\t\t\t\}", ach, re.S)
                    if m_an and m_abg:
                        aname = m_an.group(1)
                        ab = m_abg.group(1)
                        mx = re.search(r"\bx=([-0-9.eE]+)", ab)
                        my = re.search(r"\by=([-0-9.eE]+)", ab)
                        m_img = re.search(r'image="([^"]+)"', ab)
                        img_key = m_img.group(1) if m_img else ""
                        asc_backgrounds[aname] = {
                            "x": float(mx.group(1)) if mx else 0.0,
                            "y": float(my.group(1)) if my else 0.0,
                            "image": img_key,
                            "rect": bg_sprites.get(img_key),
                            "class": cname,
                            "internal_id": m_iid.group(1) if m_iid else "",
                        }

    nodes: dict[int, dict[str, Any]] = {}
    class_starts: dict[str, int] = {}
    asc_starts: dict[str, int] = {}

    m_nodes = re.search(r"^\tnodes=\{(.*?)\n\t\},", txt, re.M | re.S)
    if m_nodes:
        chunks = m_nodes.group(1).split("\n\t\t[")
        for ch in chunks[1:]:
            m_id = re.match(r"(\d+)\]=\{", ch)
            if not m_id:
                continue
            if "\n\t\t\tisOnlyImage=true" in ch or "\n\t\t\tisProxy=true" in ch:
                continue
            # Quest rewards are free and have no graph edges. Some real
            # ascendancy choices are also free, so keep those on the tree.
            if '\n\t\t\tstringId="QuestFlagRewardPassive' in ch:
                continue
            nid = int(m_id.group(1))
            m_g = re.search(r"\n\t\t\tgroup=(\d+)", ch)
            m_o = re.search(r"\n\t\t\torbit=(\d+)", ch)
            m_oi = re.search(r"\n\t\t\torbitIndex=(\d+)", ch)
            if not (m_g and m_o and m_oi):
                continue
            gid, o, oi = int(m_g.group(1)), int(m_o.group(1)), int(m_oi.group(1))
            if gid not in groups or o >= len(orbit_radii) or o not in orbit_angles or oi >= len(orbit_angles[o]):
                continue

            gx, gy = groups[gid]
            r = orbit_radii[o]
            ang = orbit_angles[o][oi]
            x = int(round(gx + math.sin(ang) * r))
            y = int(round(gy - math.cos(ang) * r))

            m_nm = re.search(r'\n\t\t\tname="((?:[^"\\]|\\.)*)"', ch)
            name = _unescape_lua_str(m_nm.group(1)) if m_nm else ""
            m_asc = re.search(r'\n\t\t\tascendancyName="([^"]+)"', ch)
            asc = m_asc.group(1) if m_asc else ""
            m_ic = re.search(r'\n\t\t\ticon="([^"]+)"', ch)
            icon_key = m_ic.group(1) if m_ic else ""
            icon_rect = skill_sprites.get(icon_key)
            is_asc_frame = "AscendancyFrame" in ch
            unlock_reqs: list[int] = []
            m_uc = re.search(r"\n\t\t\tunlockConstraint=\{(.*?)\n\t\t\t\}", ch, re.S)
            if m_uc:
                unlock_reqs = [int(u) for u in re.findall(r"\[\d+\]=(\d+)", m_uc.group(1))]

            classes_start: list[str] = []
            m_cs = re.search(r"\n\t\t\tclassesStart=\{(.*?)\n\t\t\t\}", ch, re.S)
            if m_cs:
                classes_start = re.findall(r'"([^"]+)"', m_cs.group(1))
                for cname in classes_start:
                    class_starts[cname] = nid

            is_asc_start = "\n\t\t\tisAscendancyStart=true" in ch
            if is_asc_start and asc:
                asc_starts[asc] = nid

            is_keystone = "\n\t\t\tisKeystone=true" in ch
            is_notable = "\n\t\t\tisNotable=true" in ch
            is_jewel = "\n\t\t\tisJewelSocket=true" in ch
            is_attr = "\n\t\t\tisAttribute=true" in ch

            if classes_start:
                kind = "start"
            elif is_asc_start:
                kind = "asc_start"
            elif is_keystone:
                kind = "keystone"
            elif is_notable:
                kind = "notable"
            elif is_jewel:
                kind = "jewel"
            elif is_attr:
                kind = "attr"
            else:
                kind = "small"

            conns: list[tuple[int, int]] = []
            m_con = re.search(r"\n\t\t\tconnections=\{(.*?)\n\t\t\t\}", ch, re.S)
            if m_con:
                for mc in re.finditer(r"id=(\d+),\s*orbit=([-0-9]+)", m_con.group(1)):
                    target_id = int(mc.group(1))
                    raw_orbit = int(mc.group(2))
                    orbit = (
                        raw_orbit
                        if (raw_orbit != 0 and abs(raw_orbit) < len(orbit_radii))
                        else 0
                    )
                    conns.append((target_id, orbit))

            stats: list[str] = []
            m_st = re.search(r"\n\t\t\tstats=\{(.*?)\n\t\t\t\}", ch, re.S)
            if m_st:
                stats = [
                    _unescape_lua_str(s)
                    for s in re.findall(r'\[\d+\]="((?:[^"\\]|\\.)*)"', m_st.group(1))
                ]

            options: dict[str, dict[str, Any]] = {}
            m_opt = re.search(r"\n\t\t\toptions=\{(.*?)\n\t\t\t\}", ch, re.S)
            if m_opt:
                for mo in re.finditer(r"\t\t\t\t([A-Za-z]+)=\{(.*?)\n\t\t\t\t\}", m_opt.group(1), re.S):
                    cname = mo.group(1)
                    ob = mo.group(2)
                    onm = re.search(r'name="((?:[^"\\]|\\.)*)"', ob)
                    ost = re.search(r"stats=\{(.*?)\}", ob, re.S)
                    opt_stats = (
                        [
                            _unescape_lua_str(s)
                            for s in re.findall(r'\[\d+\]="((?:[^"\\]|\\.)*)"', ost.group(1))
                        ]
                        if ost
                        else list(stats)
                    )
                    options[cname] = {
                        "name": _unescape_lua_str(onm.group(1)) if onm else name,
                        "stats": opt_stats,
                        "icon_rect": skill_sprites.get(oic.group(1)) if (oic := re.search(r'icon="([^"]+)"', ob)) else None,
                    }

            nodes[nid] = {
                "id": nid,
                "x": x,
                "y": y,
                "name": name,
                "asc": asc,
                "is_asc_frame": is_asc_frame,
                "kind": kind,
                "kind_code": KIND_CODE_MAP[kind],
                "class_start": classes_start,
                "conns": conns,
                "stats": stats,
                "options": options,
                "icon_key": icon_key,
                "icon_rect": icon_rect,
                "unlock_reqs": unlock_reqs,
            }

    # Propagate ascendancy ownership onto untagged ascendancy-frame nodes (e.g. Lethal Venom -> Assassin)
    if nodes:
        undir: dict[int, set[int]] = {nid: set() for nid in nodes}
        for nid, nd in nodes.items():
            for tid, _ in nd["conns"]:
                if tid in undir:
                    undir[nid].add(tid)
                    undir[tid].add(nid)
        q_asc: deque[int] = deque(nid for nid, nd in nodes.items() if nd["asc"])
        while q_asc:
            u = q_asc.popleft()
            asc_val = nodes[u]["asc"]
            for v in undir.get(u, ()):
                if not nodes[v]["asc"] and nodes[v].get("is_asc_frame") and nodes[v]["kind"] != "start":
                    nodes[v]["asc"] = asc_val
                    q_asc.append(v)

    return {
        "orbit_radii": orbit_radii,
        "nodes": nodes,
        "class_starts": class_starts,
        "asc_starts": asc_starts,
        "frame_sprites": frame_sprites,
        "bg_sprites": bg_sprites,
        "class_backgrounds": class_backgrounds,
        "asc_backgrounds": asc_backgrounds,
    }


def extract_pob_weapon_sets(pob_code: str) -> tuple[list[int], list[int]]:
    """Decode a PoB2 share code and extract `<WeaponSet1>` and `<WeaponSet2>` node ID lists."""
    if not pob_code or not str(pob_code).strip():
        return [], []
    try:
        xml_text = decode_pob_code(pob_code.strip())
    except Exception:
        return [], []
    ws1: list[int] = []
    ws2: list[int] = []
    m1 = _WS1_RE.search(xml_text)
    if m1:
        ws1 = [int(t.strip()) for t in html.unescape(m1.group(1)).split(",") if t.strip().isdigit()]
    m2 = _WS2_RE.search(xml_text)
    if m2:
        ws2 = [int(t.strip()) for t in html.unescape(m2.group(1)).split(",") if t.strip().isdigit()]
    return ws1, ws2


def extract_pob_attr_overrides(pob_code: str) -> dict[str, str]:
    """Decode a PoB2 share code and extract AttributeOverride Dex/Int/Str node choices."""
    if not pob_code or not str(pob_code).strip():
        return {}
    try:
        xml_text = decode_pob_code(pob_code.strip())
    except Exception:
        return {}

    out: dict[str, str] = {}
    code_map = {"dexNodes": "D", "intNodes": "I", "strNodes": "S"}
    for m in _ATTR_OVERRIDE_RE.finditer(xml_text):
        attrs_raw = html.unescape(m.group(1))
        for prop_m in _ATTR_PROP_RE.finditer(attrs_raw):
            label = code_map[prop_m.group(1)]
            for tok in prop_m.group(2).split(","):
                tok = tok.strip()
                if tok.isdigit():
                    out[tok] = label
    return out


def extract_pob_allocated_ids(pob_code: str) -> list[int]:
    """Fallback extractor reading `<Spec nodes='...'>` from a PoB2 share code, without the free campaign rewards."""
    if not pob_code or not str(pob_code).strip():
        return []
    try:
        xml_text = decode_pob_code(pob_code.strip())
    except Exception:
        return []

    m = _SPEC_NODES_RE.search(xml_text)
    if not m:
        return []
    out: list[int] = []
    for tok in html.unescape(m.group(1)).split(","):
        tok = tok.strip()
        if tok.isdigit():
            out.append(int(tok))
    return quest_rewards.without_rewards(out)


def compute_allocation_order(
    allocated_ids: list[int],
    adj: dict[int, set[int]],
    start_id: int | None,
    prev_order: list[int] | None = None,
    authored_order: list[int] | None = None,
    node_kinds: dict[int, int] | None = None,
    deferred_ids: set[int] | None = None,
) -> list[int]:
    """Order allocated nodes into a 100% legal, connected branch-by-branch path from `start_id`.

    Every placed node is guaranteed to be adjacent to `start_id` or an earlier node in the returned
    order (within its connected component). Walks cluster-by-cluster toward nearest Notables/Keystones
    instead of hopping across unrelated branches or sorting by arbitrary node IDs.
    """
    alloc_set = {int(x) for x in allocated_ids}
    if not alloc_set:
        return []

    kinds = node_kinds or {}
    deferred = {int(x) for x in (deferred_ids or set())} & alloc_set
    order: list[int] = []
    seen: set[int] = set()
    roots: set[int] = set()

    if start_id is not None:
        roots.add(int(start_id))
        if int(start_id) in alloc_set:
            order.append(int(start_id))
            seen.add(int(start_id))

    def _is_connected(nid: int) -> bool:
        return any(v in roots for v in adj.get(nid, ()))

    def _place(nid: int) -> None:
        if nid in alloc_set and nid not in seen:
            order.append(nid)
            seen.add(nid)
            roots.add(nid)

    def _shortest_path_to(target: int, allowed: set[int]) -> list[int]:
        """Find shortest connected path inside `allowed` from `roots` to `target`."""
        if target in seen or target not in allowed:
            return []
        if not roots:
            return [target]
        # Prefer branching from recently placed nodes on ties so we finish the current cluster first
        seed_list = list(reversed(order))
        if start_id is not None and int(start_id) not in seen:
            seed_list.append(int(start_id))
        visited = set(roots)
        parent: dict[int, int] = {}
        q: deque[int] = deque(seed_list)
        while q:
            u = q.popleft()
            for v in sorted(adj.get(u, ())):
                if v not in allowed or v in visited:
                    continue
                visited.add(v)
                parent[v] = u
                if v == target:
                    path: list[int] = []
                    cur = target
                    while cur not in roots:
                        path.append(cur)
                        cur = parent[cur]
                    path.reverse()
                    return path
                q.append(v)
        return []

    # 1. Preserve previous stage's already-allocated order (strictly connected)
    authored = [int(n) for n in (authored_order or []) if int(n) in alloc_set]
    authored_set = set(authored)
    prev_candidates = [
        int(n) for n in (prev_order or [])
        if int(n) in alloc_set and int(n) not in seen and (not authored or int(n) not in authored_set)
    ]
    for nid in prev_candidates:
        if _is_connected(nid):
            _place(nid)
        else:
            for step_n in _shortest_path_to(nid, alloc_set):
                _place(step_n)

    # 2. Honor guide author's explicit order (auto-filling shortest travel path to each target)
    for target in authored:
        if target in seen:
            continue
        path = _shortest_path_to(target, alloc_set)
        if path:
            for step_n in path:
                _place(step_n)

    # 3. Walk remaining nodes branch-by-branch: core nodes first, then weapon-set deferred nodes
    def _fill_pool(pool: set[int]) -> None:
        while True:
            rem = pool - seen
            if not rem:
                break
            # Compute BFS distances from current `roots` inside `alloc_set`
            seed_list = list(reversed(order))
            if start_id is not None and int(start_id) not in seen:
                seed_list.append(int(start_id))
            if not seed_list:
                nxt = min(rem)
                _place(nxt)
                continue
            dist: dict[int, int] = {r: 0 for r in roots}
            parent: dict[int, int] = {}
            recency: dict[int, int] = {}
            for rank, r in enumerate(seed_list):
                recency[r] = rank
            q: deque[int] = deque(seed_list)
            while q:
                u = q.popleft()
                du = dist[u]
                ru = recency.get(u, 9999)
                for v in sorted(adj.get(u, ())):
                    if v not in alloc_set or v in dist:
                        continue
                    dist[v] = du + 1
                    parent[v] = u
                    recency[v] = ru
                    q.append(v)

            reachable = [n for n in rem if n in dist]
            if not reachable:
                # Truly disconnected island (e.g. Anoint/thread) -> pick closest deterministic node
                _place(min(rem))
                continue

            # Prefer nearest Notable (2), Keystone (3), or Jewel (4) in `pool`, continuing current branch on ties
            landmarks = [n for n in reachable if kinds.get(n, 0) in (2, 3, 4)]
            targets = landmarks if landmarks else reachable
            best = min(targets, key=lambda n: (dist[n], recency.get(n, 9999), n))
            path: list[int] = []
            cur = best
            while cur not in roots:
                path.append(cur)
                cur = parent[cur]
            path.reverse()
            for step_n in path:
                _place(step_n)

    core_pool = alloc_set - deferred
    _fill_pool(core_pool)
    _fill_pool(alloc_set)
    return order


def _resolve_node_display(node: dict[str, Any], base_class: str) -> tuple[str, list[str]]:
    opt = (node.get("options") or {}).get(base_class)
    if opt:
        name = opt.get("name") or node.get("name") or ""
        stats = list(opt.get("stats") or node.get("stats") or [])
    else:
        name = node.get("name") or ""
        stats = list(node.get("stats") or [])
    if node.get("kind") == "attr" and not stats:
        stats = ["+5 to Strength, Dexterity, or Intelligence"]
    return name, stats


def _class_icon(node: dict[str, Any], base_class: str) -> dict[str, Any]:
    opt = (node.get("options") or {}).get(base_class) or {}
    return opt if opt.get("icon_rect") else node


def build_guide_tree_payload(
    spec: BuildGuideSpec,
    tree_lua_path: str | None = None,
) -> dict[str, Any]:
    """Build compact JSON tree geometry, edges, and step-by-step stage allocations for HTML UI."""
    layout = load_tree_layout(tree_lua_path)
    nodes: dict[int, dict[str, Any]] = layout.get("nodes") or {}
    orbit_radii: list[float] = layout.get("orbit_radii") or []
    class_starts: dict[str, int] = layout.get("class_starts") or {}
    asc_starts: dict[str, int] = layout.get("asc_starts") or {}

    if not nodes:
        return {
            "orbitRadii": [],
            "baseClass": spec.base_class,
            "classStartId": None,
            "main": {"nodes": [], "edges": []},
            "ascendancies": {},
            "stages": [
                {
                    "allocated": [],
                    "order": [],
                    "newInStage": [],
                    "ascName": "",
                    "ascAllocated": [],
                    "ascOrder": [],
                    "attrMap": {},
                    "notables": [],
                }
                for _ in spec.stages
            ],
        }

    # Undirected adjacency lookup split cleanly between main tree and ascendancies
    main_adj: dict[int, set[int]] = {}
    asc_adj: dict[int, set[int]] = {}
    for nid, n in nodes.items():
        is_asc = bool(n["asc"])
        for tid, _orb in n["conns"]:
            tn = nodes.get(tid)
            if not tn:
                continue
            if not is_asc and not tn["asc"]:
                main_adj.setdefault(nid, set()).add(tid)
                main_adj.setdefault(tid, set()).add(nid)
            elif is_asc and tn["asc"] == n["asc"]:
                asc_adj.setdefault(nid, set()).add(tid)
                asc_adj.setdefault(tid, set()).add(nid)

    class_start_id = class_starts.get(spec.base_class)
    all_main_alloc: set[int] = set()
    needed_ascs: set[str] = set()
    if spec.ascendancy and spec.ascendancy != "None":
        needed_ascs.add(spec.ascendancy)
    if spec.endgame_pivot_ascendancy and spec.endgame_pivot_ascendancy != "None":
        needed_ascs.add(spec.endgame_pivot_ascendancy)

    raw_stage_allocs: list[tuple[list[int], str, dict[str, str], list[int], list[int], list[int]]] = []
    for st in spec.stages:
        char = (st.live_stats or {}).get("character") or {}
        alloc_ids = [int(x) for x in (char.get("allocated_node_ids") or []) if int(x) in nodes]
        if not alloc_ids and st.pob_code:
            alloc_ids = [x for x in extract_pob_allocated_ids(st.pob_code) if x in nodes]
        asc_name = str(char.get("ascendancy_name") or "").strip()
        if asc_name in ("", "None"):
            asc_name = ""
            for nid in alloc_ids:
                if nodes[nid]["asc"]:
                    asc_name = nodes[nid]["asc"]
                    break
        if asc_name:
            needed_ascs.add(asc_name)
        for nid in alloc_ids:
            if not nodes[nid]["asc"]:
                all_main_alloc.add(nid)
            else:
                needed_ascs.add(nodes[nid]["asc"])
        attr_map = extract_pob_attr_overrides(st.pob_code) or dict(getattr(st, "attr_overrides", None) or {})
        ws1, ws2 = extract_pob_weapon_sets(st.pob_code)
        if not ws1 and getattr(st, "weapon_set_1", None):
            ws1 = [int(x) for x in st.weapon_set_1]
        if not ws2 and getattr(st, "weapon_set_2", None):
            ws2 = [int(x) for x in st.weapon_set_2]
        raw_stage_allocs.append((alloc_ids, asc_name, attr_map, list(st.allocation_order or []), ws1, ws2))

    # Determine viewport bounding box around allocated main nodes + center Ascendancy medallion (0, 0)
    if all_main_alloc:
        pad = 2200 if len(all_main_alloc) <= 60 else 1200
        xs = [nodes[nid]["x"] for nid in all_main_alloc] + [-2100, 2100]
        ys = [nodes[nid]["y"] for nid in all_main_alloc] + [-2100, 2100]
        min_x, max_x = min(xs) - pad, max(xs) + pad
        min_y, max_y = min(ys) - pad, max(ys) + pad
    elif class_start_id and class_start_id in nodes:
        sx, sy = nodes[class_start_id]["x"], nodes[class_start_id]["y"]
        min_x, max_x = min(sx, 0) - 2400, max(sx, 0) + 2400
        min_y, max_y = min(sy, 0) - 2400, max(sy, 0) + 2400
    else:
        min_x, max_x, min_y, max_y = -2500, 2500, -2500, 2500

    # Nodes within 2 hops of any allocated node get full names/stats for hover inspection
    near_alloc: set[int] = set(all_main_alloc)
    if class_start_id is not None:
        near_alloc.add(class_start_id)
    q = deque((nid, 0) for nid in near_alloc)
    while q:
        u, d = q.popleft()
        if d >= 2:
            continue
        for v in main_adj.get(u, ()):
            if v not in near_alloc:
                near_alloc.add(v)
                q.append((v, d + 1))

    # Load live 1.0 anoint recipes and PassiveSkills.Id (game_id) from data/poe2.db if available
    anoint_by_id: dict[int, list[str]] = {}
    game_id_by_nid: dict[int, str] = {}
    if DB_PATH.exists():
        try:
            with sqlite3.connect(str(DB_PATH)) as _conn:
                pcols = {r[1] for r in _conn.execute("PRAGMA table_info(passives)").fetchall()}
                if "anoint_recipe_json" in pcols:
                    for pid, aj in _conn.execute(
                        "SELECT id, anoint_recipe_json FROM passives WHERE anoint_recipe_json != '[]'"
                    ).fetchall():
                        oils = json.loads(aj or "[]")
                        if oils:
                            anoint_by_id[int(pid)] = oils
                if "game_id" in pcols:
                    for pid, gid_str in _conn.execute(
                        "SELECT id, game_id FROM passives WHERE game_id != ''"
                    ).fetchall():
                        game_id_by_nid[int(pid)] = str(gid_str)
        except Exception:
            pass

    sprite_icons_list: list[list[int]] = []
    sprite_icon_index: dict[tuple[int, int, int, int], int] = {}

    def _icon_idx_for(n_obj: dict[str, Any]) -> int:
        rect = n_obj.get("icon_rect")
        if not rect or len(rect) != 4:
            return -1
        key = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        idx = sprite_icon_index.get(key)
        if idx is None:
            idx = len(sprite_icons_list)
            sprite_icon_index[key] = idx
            sprite_icons_list.append(list(key))
        return idx

    def _extra_meta_for(nid_val: int, n_obj: dict[str, Any]) -> dict[str, Any] | None:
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

    region_ids: set[int] = set()
    main_nodes_out: list[list[Any]] = []
    for nid, n in nodes.items():
        if n["asc"]:
            continue
        if not (min_x <= n["x"] <= max_x and min_y <= n["y"] <= max_y):
            continue
        region_ids.add(nid)
        ic_idx = _icon_idx_for(_class_icon(n, spec.base_class))
        extra = _extra_meta_for(nid, n)
        if nid in near_alloc or n["kind"] == "keystone":
            dname, dstats = _resolve_node_display(n, spec.base_class)
            row_n: list[Any] = [nid, n["x"], n["y"], n["kind_code"], dname, dstats, ic_idx]
            if extra:
                row_n.append(extra)
            main_nodes_out.append(row_n)
        elif n["kind"] in ("notable", "jewel", "start"):
            dname, _dstats = _resolve_node_display(n, spec.base_class)
            row_n = [nid, n["x"], n["y"], n["kind_code"], dname, [], ic_idx]
            if extra:
                row_n.append(extra)
            main_nodes_out.append(row_n)
        else:
            main_nodes_out.append([nid, n["x"], n["y"], n["kind_code"], "", [], ic_idx])

    # Deduplicate undirected edge pairs WITHOUT reversing (u, v, orbit) orientation
    seen_pairs: set[tuple[int, int]] = set()
    main_edges_out: list[list[int]] = []
    for nid in sorted(region_ids):
        for tid, orb in nodes[nid]["conns"]:
            if tid not in region_ids or nodes[tid]["asc"]:
                continue
            pair = (nid, tid) if nid < tid else (tid, nid)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            main_edges_out.append([nid, tid, orb])

    # Serialize relevant Ascendancy islands centered at (0, 0) matching PoE2's in-game center medallion!
    asc_bgs = layout.get("asc_backgrounds") or {}
    cls_bgs = layout.get("class_backgrounds") or {}
    bg_sprites = layout.get("bg_sprites") or {}
    ascendancies_out: dict[str, dict[str, Any]] = {}
    for asc_name in sorted(needed_ascs):
        asc_ids = [nid for nid, n in nodes.items() if n["asc"] == asc_name]
        if not asc_ids:
            continue
        abg = asc_bgs.get(asc_name) or {}
        ox = float(abg.get("x") or 0.0)
        oy = float(abg.get("y") or 0.0)
        asc_id_set = set(asc_ids)
        asc_nodes_out: list[list[Any]] = []
        for nid in sorted(asc_ids):
            n = nodes[nid]
            dname, dstats = _resolve_node_display(n, spec.base_class)
            ic_idx = _icon_idx_for(_class_icon(n, spec.base_class))
            extra = _extra_meta_for(nid, n)
            cx = int(round(n["x"] - ox))
            cy = int(round(n["y"] - oy))
            row_a: list[Any] = [nid, cx, cy, n["kind_code"], dname, dstats, ic_idx]
            if extra:
                row_a.append(extra)
            asc_nodes_out.append(row_a)
        asc_seen: set[tuple[int, int]] = set()
        asc_edges_out: list[list[int]] = []
        for nid in sorted(asc_ids):
            for tid, orb in nodes[nid]["conns"]:
                if tid not in asc_id_set:
                    continue
                pair = (nid, tid) if nid < tid else (tid, nid)
                if pair in asc_seen:
                    continue
                asc_seen.add(pair)
                asc_edges_out.append([nid, tid, orb])
        ascendancies_out[asc_name] = {
            "startId": asc_starts.get(asc_name),
            "internalId": abg.get("internal_id") or "",
            "bgRect": abg.get("rect"),
            "nodes": asc_nodes_out,
            "edges": asc_edges_out,
        }

    # Build stage-by-stage progression orders & notable jump chips
    stage_entries: list[dict[str, Any]] = []
    prev_main_order: list[int] | None = None
    prev_main_set: set[int] = set()
    prev_asc_order: list[int] | None = None
    prev_asc_set: set[int] = set()

    node_kinds_map = {nid: n["kind_code"] for nid, n in nodes.items()}
    for alloc_ids, asc_name, attr_map, authored_all, ws1, ws2 in raw_stage_allocs:
        main_alloc = [nid for nid in alloc_ids if not nodes[nid]["asc"]]
        asc_alloc = [nid for nid in alloc_ids if nodes[nid]["asc"]]
        authored_main = [nid for nid in authored_all if nid in nodes and not nodes[nid]["asc"]] or None
        authored_asc = [nid for nid in authored_all if nid in nodes and nodes[nid]["asc"]] or None

        main_order = compute_allocation_order(
            main_alloc,
            main_adj,
            class_start_id,
            prev_order=prev_main_order,
            authored_order=authored_main,
            node_kinds=node_kinds_map,
            deferred_ids=set(ws1) | set(ws2),
        )
        new_in_stage = [nid for nid in main_order if nid not in prev_main_set]

        stage_asc_name = asc_name or (spec.ascendancy if spec.ascendancy != "None" else "")
        asc_start_id = asc_starts.get(stage_asc_name)
        asc_order = compute_allocation_order(
            asc_alloc,
            asc_adj,
            asc_start_id,
            prev_order=prev_asc_order if asc_alloc else None,
            authored_order=authored_asc if asc_alloc else None,
            node_kinds=node_kinds_map,
        )
        main_paid_count = sum(1 for nid in main_alloc if nodes[nid]["kind"] != "start")
        asc_paid_count = sum(1 for nid in asc_alloc if nodes[nid]["kind"] != "asc_start")

        notables: list[dict[str, Any]] = []
        for nid in main_order:
            n = nodes[nid]
            if n["kind"] in ("notable", "keystone", "jewel"):
                dname, dstats = _resolve_node_display(n, spec.base_class)
                notables.append(
                    {
                        "id": nid,
                        "name": dname or n["name"],
                        "kind": n["kind"],
                        "asc": "",
                        "stats": dstats,
                        "isNew": nid not in prev_main_set,
                    }
                )
        for nid in asc_order:
            n = nodes[nid]
            if n["kind"] in ("notable", "keystone"):
                dname, dstats = _resolve_node_display(n, spec.base_class)
                notables.append(
                    {
                        "id": nid,
                        "name": dname or n["name"],
                        "kind": n["kind"],
                        "asc": n["asc"],
                        "stats": dstats,
                        "isNew": nid not in prev_asc_set,
                    }
                )

        stage_entries.append(
            {
                "allocated": main_alloc,
                "order": main_order,
                "paidCount": main_paid_count,
                "newInStage": new_in_stage,
                "ascName": stage_asc_name,
                "ascAllocated": asc_alloc,
                "ascOrder": asc_order,
                "ascPaidCount": asc_paid_count,
                "attrMap": attr_map,
                "ws1": ws1,
                "ws2": ws2,
                "notables": notables,
            }
        )
        prev_main_order = main_order
        prev_main_set = set(main_alloc)
        prev_asc_order = asc_order if asc_alloc else prev_asc_order
        prev_asc_set = set(asc_alloc) if asc_alloc else prev_asc_set

    wanted_frames = (
        "PSSkillFrame",
        "PSSkillFrameActive",
        "PSSkillFrameHighlighted",
        "NotableFrameUnallocated",
        "NotableFrameAllocated",
        "NotableFrameCanAllocate",
        "KeystoneFrameUnallocated",
        "KeystoneFrameAllocated",
        "KeystoneFrameCanAllocate",
        "JewelFrameUnallocated",
        "JewelFrameAllocated",
        "JewelFrameCanAllocate",
        "AscendancyFrameNormalUnallocated",
        "AscendancyFrameNormalAllocated",
        "AscendancyFrameNormalCanAllocate",
        "AscendancyFrameNotableUnallocated",
        "AscendancyFrameNotableAllocated",
        "AscendancyFrameNotableCanAllocate",
        "AscendancyMiddle",
    )
    all_frames = layout.get("frame_sprites") or {}
    sprite_frames_out = {k: all_frames[k] for k in wanted_frames if k in all_frames}

    all_region_ids = set(region_ids)
    for aobj in ascendancies_out.values():
        for row_a in aobj["nodes"]:
            all_region_ids.add(int(row_a[0]))
    node_game_ids_out = {str(nid): game_id_by_nid[nid] for nid in sorted(all_region_ids) if nid in game_id_by_nid}

    return {
        "orbitRadii": orbit_radii,
        "baseClass": spec.base_class,
        "classStartId": class_start_id,
        "classBgRect": (cls_bgs.get(spec.base_class) or {}).get("rect") or [0, 0, 1500, 1500],
        "groupBgSprites": {
            k: bg_sprites[k] for k in ("BGTree", "BGTreeActive") if k in bg_sprites
        },
        "spriteFrames": sprite_frames_out,
        "spriteIcons": sprite_icons_list,
        "nodeGameIds": node_game_ids_out,
        "main": {
            "nodes": main_nodes_out,
            "edges": main_edges_out,
        },
        "ascendancies": ascendancies_out,
        "stages": stage_entries,
    }
