"""SQLite + FTS5 game knowledge index, passive graph BFS, and search helpers."""

from __future__ import annotations

import difflib
import heapq
import json
import re
import sqlite3
import subprocess
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poe2_mcp import item_classes
from poe2_mcp.config import DB_PATH, POB2_DIR


_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9']+")
_GRAPH_CACHE: dict[str, tuple[float, dict[int, dict[str, Any]]]] = {}
# Class and ascendancy start nodes are granted for free and never cost a passive point.
_FREE_PASSIVE_TYPES = ("ClassStart", "AscendClassStart")


def connect_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    if not path.exists():
        raise FileNotFoundError(
            f"The game data index is missing ({path}), so setup did not finish. Run `python scripts/setup.py` in the project folder."
        )
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        PRAGMA journal_mode=WAL;
        PRAGMA synchronous=NORMAL;

        DROP TABLE IF EXISTS meta;
        DROP TABLE IF EXISTS classes;
        DROP TABLE IF EXISTS passives;
        DROP TABLE IF EXISTS passives_fts;
        DROP TABLE IF EXISTS gems;
        DROP TABLE IF EXISTS gems_fts;
        DROP TABLE IF EXISTS uniques;
        DROP TABLE IF EXISTS uniques_fts;
        DROP TABLE IF EXISTS bases;
        DROP TABLE IF EXISTS bases_fts;
        DROP TABLE IF EXISTS runes;
        DROP TABLE IF EXISTS runes_fts;
        DROP TABLE IF EXISTS mechanic_nodes;
        DROP TABLE IF EXISTS mechanic_edges;

        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE classes (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            base_str INTEGER NOT NULL,
            base_dex INTEGER NOT NULL,
            base_int INTEGER NOT NULL,
            start_node_id INTEGER NOT NULL,
            ascendancies_json TEXT NOT NULL
        );

        CREATE TABLE passives (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            node_type TEXT NOT NULL,
            ascendancy TEXT NOT NULL,
            class_start_id INTEGER,
            is_keystone INTEGER NOT NULL,
            is_notable INTEGER NOT NULL,
            is_jewel_socket INTEGER NOT NULL,
            is_attribute_choice INTEGER NOT NULL,
            stats_text TEXT NOT NULL,
            stats_json TEXT NOT NULL,
            neighbors_json TEXT NOT NULL,
            options_json TEXT,
            unlock_requires_json TEXT NOT NULL DEFAULT '[]',
            anoint_recipe_json TEXT NOT NULL DEFAULT '[]',
            game_id TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE passives_fts USING fts5(
            id UNINDEXED,
            name,
            ascendancy,
            node_type,
            stats_text
        );

        CREATE TABLE gems (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            base_type TEXT NOT NULL,
            game_id TEXT NOT NULL,
            variant_id TEXT NOT NULL,
            gem_type TEXT NOT NULL,
            tag_string TEXT NOT NULL,
            tags_text TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            weapon_types TEXT NOT NULL,
            skill_types_json TEXT NOT NULL,
            require_skill_types_json TEXT NOT NULL,
            exclude_skill_types_json TEXT NOT NULL,
            add_skill_types_json TEXT NOT NULL,
            gem_families_json TEXT NOT NULL,
            spirit_cost REAL NOT NULL,
            mana_cost REAL NOT NULL,
            base_crit REAL NOT NULL,
            cast_time REAL NOT NULL,
            damage_eff REAL NOT NULL,
            attack_speed_mult_pct REAL NOT NULL DEFAULT 100.0,
            natural_max_level INTEGER NOT NULL,
            req_str INTEGER NOT NULL,
            req_dex INTEGER NOT NULL,
            req_int INTEGER NOT NULL,
            unique_triggered INTEGER NOT NULL,
            description TEXT NOT NULL,
            stats_text TEXT NOT NULL,
            gem_tier INTEGER NOT NULL DEFAULT 0,
            availability TEXT NOT NULL DEFAULT 'unknown',
            crafting_level INTEGER NOT NULL DEFAULT 0,
            is_lineage INTEGER NOT NULL DEFAULT 0,
            icon_path TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE gems_fts USING fts5(
            id UNINDEXED,
            name,
            gem_type,
            tag_string,
            weapon_types,
            description,
            stats_text
        );

        CREATE TABLE uniques (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            base_type TEXT NOT NULL,
            item_class TEXT NOT NULL,
            slot TEXT NOT NULL,
            mods_text TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            icon_path TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE uniques_fts USING fts5(
            id UNINDEXED,
            name,
            base_type,
            item_class,
            slot,
            mods_text
        );

        CREATE TABLE bases (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            item_class TEXT NOT NULL,
            sub_type TEXT NOT NULL,
            slot TEXT NOT NULL,
            req_level INTEGER NOT NULL,
            req_str INTEGER NOT NULL,
            req_dex INTEGER NOT NULL,
            req_int INTEGER NOT NULL,
            implicit TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            icon_path TEXT NOT NULL DEFAULT ''
        );

        CREATE VIRTUAL TABLE bases_fts USING fts5(
            id UNINDEXED,
            name,
            item_class,
            slot,
            implicit
        );

        CREATE TABLE runes (
            name TEXT NOT NULL,
            item_type TEXT NOT NULL,
            rune_type TEXT NOT NULL,
            level_req INTEGER NOT NULL,
            mods_text TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            PRIMARY KEY (name, item_type)
        );

        CREATE VIRTUAL TABLE runes_fts USING fts5(
            name,
            item_type,
            rune_type,
            mods_text
        );

        CREATE TABLE mechanic_nodes (
            entity_key TEXT PRIMARY KEY,
            entity_type TEXT NOT NULL,
            name TEXT NOT NULL,
            slot_or_asc TEXT NOT NULL,
            triggers_json TEXT NOT NULL,
            generates_json TEXT NOT NULL,
            consumes_json TEXT NOT NULL,
            conversions_json TEXT NOT NULL,
            scaling_axes_json TEXT NOT NULL,
            rule_benders_json TEXT NOT NULL,
            summary TEXT NOT NULL
        );

        CREATE TABLE mechanic_edges (
            src_key TEXT NOT NULL,
            dst_key TEXT NOT NULL,
            relation TEXT NOT NULL,
            shared_tag TEXT NOT NULL,
            weight REAL NOT NULL
        );

        CREATE INDEX idx_edges_src ON mechanic_edges(src_key);
        CREATE INDEX idx_edges_dst ON mechanic_edges(dst_key);
        CREATE INDEX idx_edges_tag ON mechanic_edges(shared_tag);
        CREATE INDEX idx_edges_rel ON mechanic_edges(relation);
        CREATE INDEX idx_uniques_slot ON uniques(slot);
        CREATE INDEX idx_passives_type ON passives(node_type);
        CREATE INDEX idx_passives_asc ON passives(ascendancy);
        """
    )
    conn.commit()


def _propagate_ascendancy_ownership(passives: list[dict[str, Any]]) -> dict[int, str]:
    """Infer ascendancy ownership for ascendancy nodes that upstream PoB2 left untagged (e.g. Lethal Venom).

    Any node flagged as an ascendancy frame OR unreachable from the main ClassStart tree while
    connected to an ascendancy component inherits that component's ascendancy name.
    """
    by_id: dict[int, dict[str, Any]] = {}
    adj: dict[int, set[int]] = {}
    for p in passives:
        nid = int(p["id"])
        by_id[nid] = p
        adj.setdefault(nid, set())
    for p in passives:
        u = int(p["id"])
        for v_raw in p.get("neighbors") or []:
            v = int(v_raw)
            if v in by_id:
                adj[u].add(v)
                adj[v].add(u)

    # Mark main-tree reachable nodes from ClassStart (without traversing explicit ascendancy nodes)
    main_reachable: set[int] = set()
    q_main: deque[int] = deque()
    for nid, p in by_id.items():
        if p.get("node_type") == "ClassStart" or p.get("class_start_id") is not None:
            if not p.get("ascendancy") and not p.get("is_ascendancy_frame"):
                main_reachable.add(nid)
                q_main.append(nid)
    while q_main:
        u = q_main.popleft()
        for v in adj.get(u, ()):
            if v in main_reachable:
                continue
            pv = by_id[v]
            if pv.get("ascendancy") or pv.get("is_ascendancy_frame") or pv.get("node_type") == "AscendClassStart":
                continue
            main_reachable.add(v)
            q_main.append(v)

    inferred: dict[int, str] = {}
    q_asc: deque[int] = deque()
    for nid, p in by_id.items():
        asc = str(p.get("ascendancy") or "").strip()
        if asc:
            inferred[nid] = asc
            q_asc.append(nid)

    while q_asc:
        u = q_asc.popleft()
        asc = inferred[u]
        for v in adj.get(u, ()):
            if v in inferred:
                continue
            pv = by_id[v]
            if pv.get("node_type") == "ClassStart":
                continue
            if pv.get("is_ascendancy_frame") or (main_reachable and v not in main_reachable):
                inferred[v] = asc
                q_asc.append(v)
    return inferred


def _index_datamine_overlay(
    datamine_snapshot: dict[str, Any] | None,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[int, list[str]],
    dict[int, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
]:
    """Build fast lookups from a live local client datamine snapshot for gems, passives, items, & anoint recipes."""
    gem_by_ge: dict[str, dict[str, Any]] = {}
    gem_by_name: dict[str, dict[str, Any]] = {}
    anoint_by_id: dict[int, list[str]] = {}
    passive_game_id_by_gid: dict[int, str] = {}
    gem_base_id_by_name: dict[str, str] = {}
    base_icon_by_name: dict[str, str] = {}
    unique_icon_by_name: dict[str, str] = {}
    if not isinstance(datamine_snapshot, dict):
        return (
            gem_by_ge,
            gem_by_name,
            anoint_by_id,
            passive_game_id_by_gid,
            gem_base_id_by_name,
            base_icon_by_name,
            unique_icon_by_name,
        )

    for g in datamine_snapshot.get("gems") or []:
        if not isinstance(g, dict):
            continue
        if "availability" not in g:
            continue
        ge_id = str(g.get("granted_effect_id") or "").strip().lower()
        name = str(g.get("name") or "").strip().lower()
        if ge_id and ge_id not in gem_by_ge:
            gem_by_ge[ge_id] = g
        if name and name not in gem_by_name:
            gem_by_name[name] = g

    for p in datamine_snapshot.get("passives") or []:
        if not isinstance(p, dict):
            continue
        gid = p.get("graph_id")
        pid_str = str(p.get("id") or "").strip()
        if gid is not None and pid_str:
            try:
                passive_game_id_by_gid.setdefault(int(gid), pid_str)
            except (TypeError, ValueError):
                pass

    for b in datamine_snapshot.get("bases") or []:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("id") or "").strip()
        bname = str(b.get("name") or "").strip().lower()
        bicon = str(b.get("icon_path") or "").strip()
        if bname and "/Gem" in bid and bname not in gem_base_id_by_name:
            gem_base_id_by_name[bname] = bid
        if bname and bicon and bname not in base_icon_by_name:
            base_icon_by_name[bname] = bicon

    for u in datamine_snapshot.get("uniques") or []:
        if not isinstance(u, dict):
            continue
        uname = str(u.get("name") or "").strip().lower()
        uicon = str(u.get("icon_path") or "").strip()
        if uname and uicon and uname not in unique_icon_by_name:
            unique_icon_by_name[uname] = uicon

    recipes = datamine_snapshot.get("anoint_recipes") or {}
    if isinstance(recipes, dict):
        for k, v in recipes.items():
            if not isinstance(v, dict):
                continue
            oils = [str(o) for o in (v.get("oils") or []) if str(o).strip()]
            if not oils:
                continue
            try:
                pid = int(v.get("passive_id", k))
                anoint_by_id[pid] = oils
            except (TypeError, ValueError):
                continue
    return (
        gem_by_ge,
        gem_by_name,
        anoint_by_id,
        passive_game_id_by_gid,
        gem_base_id_by_name,
        base_icon_by_name,
        unique_icon_by_name,
    )


def populate_from_dump(
    conn: sqlite3.Connection,
    dump: dict[str, Any],
    pob2_commit: str = "unknown",
    datamine_snapshot: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Populate all core game tables + FTS5 indexes from tc_dump_game_data output (with optional live datamine overlay)."""
    init_schema(conn)
    cur = conn.cursor()

    (
        gem_by_ge,
        gem_by_name,
        anoint_by_id,
        passive_game_id_by_gid,
        gem_base_id_by_name,
        base_icon_by_name,
        unique_icon_by_name,
    ) = _index_datamine_overlay(datamine_snapshot)

    classes = dump.get("classes", [])
    for c in classes:
        cur.execute(
            "INSERT INTO classes VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(c["id"]),
                c["name"],
                int(c.get("base_str", 0)),
                int(c.get("base_dex", 0)),
                int(c.get("base_int", 0)),
                int(c.get("start_node_id", 0)),
                json.dumps(c.get("ascendancies", [])),
            ),
        )

    passives = dump.get("passives", [])
    inferred_asc = _propagate_ascendancy_ownership(passives)
    for p in passives:
        nid = int(p["id"])
        asc_name = inferred_asc.get(nid, str(p.get("ascendancy") or ""))
        stats_list = [str(s) for s in (p.get("stats") or [])]
        stats_text = "\n".join(stats_list)
        opts = p.get("options")
        unlock_reqs = [int(x) for x in (p.get("unlock_requires") or []) if isinstance(x, (int, float))]
        anoint_oils = anoint_by_id.get(nid) or [str(o) for o in (p.get("anoint_recipe") or []) if str(o).strip()]
        fts_name = p.get("name", "")
        fts_stats = stats_text
        if isinstance(opts, dict):
            extra_names: list[str] = []
            extra_stats: list[str] = []
            base_n_low = fts_name.strip().lower()
            for opt_val in opts.values():
                if not isinstance(opt_val, dict):
                    continue
                oname = str(opt_val.get("name") or "").strip()
                if oname and oname.lower() != base_n_low and oname not in extra_names:
                    extra_names.append(oname)
                for st in opt_val.get("stats") or []:
                    st_s = str(st).strip()
                    if st_s and st_s not in extra_stats:
                        extra_stats.append(st_s)
            if extra_names:
                fts_name = " | ".join([fts_name, *extra_names]).strip(" |")
            if extra_stats:
                fts_stats = "\n".join([s for s in [fts_stats, *extra_stats] if s])
        cur.execute(
            "INSERT INTO passives VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                nid,
                p.get("name", ""),
                p.get("node_type", "Normal"),
                asc_name,
                p.get("class_start_id"),
                1 if p.get("is_keystone") else 0,
                1 if p.get("is_notable") else 0,
                1 if p.get("is_jewel_socket") else 0,
                1 if p.get("is_attribute_choice") else 0,
                stats_text,
                json.dumps(stats_list),
                json.dumps(p.get("neighbors", [])),
                json.dumps(opts) if opts else None,
                json.dumps(unlock_reqs),
                json.dumps(anoint_oils),
                passive_game_id_by_gid.get(nid, ""),
            ),
        )
        cur.execute(
            "INSERT INTO passives_fts VALUES (?, ?, ?, ?, ?)",
            (
                nid,
                fts_name,
                asc_name,
                p.get("node_type", "Normal"),
                fts_stats,
            ),
        )

    # Lua lists tables in random order, and some names are shared. A fixed order keeps lookups by name the same each build.
    gems = sorted(dump.get("gems", []), key=lambda g: str(g.get("id")))
    for g in gems:
        tags = g.get("tags") or []
        wtypes = g.get("weapon_types") or []
        stat_lines = [str(s) for s in (g.get("stat_lines") or [])]
        stats_text = "\n".join(stat_lines)
        tags_text = ", ".join(tags)
        wtypes_text = ", ".join(wtypes)
        gname = str(g.get("name") or "")
        gname_low = gname.strip().lower()
        ge_key = str(g.get("granted_effect_id") or "").strip().lower()
        dm_rec = (gem_by_ge.get(ge_key) if ge_key else None) or gem_by_name.get(gname_low)
        if gname_low.startswith("[dnt") or gname_low == "coming soon":
            availability = "retired_or_unavailable"
            crafting_level = 0
            is_lineage = 0
        elif dm_rec is not None:
            availability = str(dm_rec.get("availability") or "unknown")
            crafting_level = int(dm_rec.get("crafting_level") or 0)
            is_lineage = 1 if dm_rec.get("is_lineage") else 0
        else:
            availability = "unknown"
            crafting_level = 0
            is_lineage = 0
        icon_path = str(g.get("icon_path") or "").strip()
        if not icon_path and dm_rec is not None:
            icon_path = str(dm_rec.get("icon_path") or "").strip()
        game_id_val = gem_base_id_by_name.get(gname_low) or str(g.get("game_id") or "")
        cur.execute(
            "INSERT INTO gems VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                g["id"],
                gname,
                g.get("base_type", ""),
                game_id_val,
                g.get("variant_id", ""),
                g.get("gem_type", ""),
                g.get("tag_string", ""),
                tags_text,
                json.dumps(tags),
                wtypes_text,
                json.dumps(g.get("skill_types") or []),
                json.dumps(g.get("require_skill_types") or []),
                json.dumps(g.get("exclude_skill_types") or []),
                json.dumps(g.get("add_skill_types") or []),
                json.dumps(g.get("gem_families") or []),
                float(g.get("spirit_cost") or 0.0),
                float(g.get("mana_cost") or 0.0),
                float(g.get("base_crit") or 0.0),
                float(g.get("cast_time") or 0.0),
                float(g.get("damage_eff") or 0.0),
                float(g.get("attack_speed_mult_pct") if g.get("attack_speed_mult_pct") is not None else 100.0),
                int(g.get("natural_max_level") or 20),
                int(g.get("req_str") or 0),
                int(g.get("req_dex") or 0),
                int(g.get("req_int") or 0),
                1 if g.get("unique_triggered") else 0,
                g.get("description", ""),
                stats_text,
                int(g.get("gem_tier") or 0),
                availability,
                crafting_level,
                is_lineage,
                icon_path,
            ),
        )
        cur.execute(
            "INSERT INTO gems_fts VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                g["id"],
                g.get("name", ""),
                g.get("gem_type", ""),
                g.get("tag_string", "") + " " + tags_text,
                wtypes_text,
                g.get("description", ""),
                stats_text,
            ),
        )

    uniques = sorted(dump.get("uniques", []), key=lambda u: (str(u.get("name")), str(u.get("base_type")), str(u.get("raw_text"))))
    for u in uniques:
        mods_text = "\n".join(str(m) for m in (u.get("mods") or []))
        uname = u.get("name", "")
        ubase = u.get("base_type", "")
        u_icon = (
            str(u.get("icon_path") or "").strip()
            or unique_icon_by_name.get(uname.strip().lower(), "")
            or base_icon_by_name.get(ubase.strip().lower(), "")
        )
        cur.execute(
            "INSERT INTO uniques (name, base_type, item_class, slot, mods_text, raw_text, icon_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                uname,
                ubase,
                u.get("item_class", ""),
                u.get("slot", ""),
                mods_text,
                u.get("raw_text", ""),
                u_icon,
            ),
        )
        uid = cur.lastrowid
        cur.execute(
            "INSERT INTO uniques_fts VALUES (?, ?, ?, ?, ?, ?)",
            (
                uid,
                u.get("name", ""),
                u.get("base_type", ""),
                u.get("item_class", ""),
                u.get("slot", ""),
                mods_text,
            ),
        )

    bases = sorted(dump.get("bases", []), key=lambda b: str(b.get("id")))
    for b in bases:
        bname = b.get("name", "")
        b_icon = str(b.get("icon_path") or "").strip() or base_icon_by_name.get(bname.strip().lower(), "")
        cur.execute(
            "INSERT INTO bases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                b["id"],
                bname,
                b.get("item_class", ""),
                b.get("sub_type", ""),
                b.get("slot", ""),
                int(b.get("req_level") or 0),
                int(b.get("req_str") or 0),
                int(b.get("req_dex") or 0),
                int(b.get("req_int") or 0),
                b.get("implicit", ""),
                json.dumps(b),
                b_icon,
            ),
        )
        cur.execute(
            "INSERT INTO bases_fts VALUES (?, ?, ?, ?, ?)",
            (
                b["id"],
                b.get("name", ""),
                b.get("item_class", ""),
                b.get("slot", ""),
                b.get("implicit", ""),
            ),
        )

    runes = dump.get("runes", [])
    for r in runes:
        mods_text = "\n".join(str(m) for m in (r.get("mods") or []))
        cur.execute(
            "INSERT OR REPLACE INTO runes VALUES (?, ?, ?, ?, ?, ?)",
            (
                r.get("name", ""),
                r.get("item_type", ""),
                r.get("rune_type", "Rune"),
                int(r.get("level_req") or 0),
                mods_text,
                json.dumps(r),
            ),
        )
        cur.execute(
            "INSERT INTO runes_fts VALUES (?, ?, ?, ?)",
            (
                r.get("name", ""),
                r.get("item_type", ""),
                r.get("rune_type", "Rune"),
                mods_text,
            ),
        )

    counts = {
        "classes": len(classes),
        "passives": len(passives),
        "gems": len(gems),
        "uniques": len(uniques),
        "bases": len(bases),
        "runes": len(runes),
    }

    meta_rows = {
        "tree_version": str(dump.get("tree_version", "1_0")),
        "pob_version": str(dump.get("pob_version", "?")),
        "pob2_commit": pob2_commit,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "counts_json": json.dumps(counts),
        "datamine_overlay": "1" if (gem_by_ge or gem_by_name or anoint_by_id) else "0",
        "overlay_source": str(datamine_snapshot.get("source") or "local") if isinstance(datamine_snapshot, dict) else "",
        "datamine_extracted_at": str(datamine_snapshot.get("extracted_at", "")) if isinstance(datamine_snapshot, dict) else "",
        "datamine_league": str(datamine_snapshot.get("latest_league_string", "")) if isinstance(datamine_snapshot, dict) else "",
        "datamine_fingerprint_json": json.dumps(datamine_snapshot.get("fingerprint")) if isinstance(datamine_snapshot, dict) and datamine_snapshot.get("fingerprint") else "",
        "anoint_recipes_count": str(len(anoint_by_id)),
    }
    for k, v in meta_rows.items():
        cur.execute("INSERT INTO meta VALUES (?, ?)", (k, v))

    conn.commit()
    _GRAPH_CACHE.clear()
    return counts


def _build_fts_expr(query: str, mode: str = "AND") -> str:
    tokens = [t.replace("'", "") for t in _FTS_TOKEN_RE.findall(query or "")]
    tokens = [t for t in tokens if t]
    if not tokens:
        return ""
    if mode == "OR":
        return " OR ".join(f'"{t}"*' for t in tokens)
    return " AND ".join(f'"{t}"*' for t in tokens)


def _exact_name_rows(
    conn: sqlite3.Connection, table: str, alias: str, query: str, where: list[str], params: list[Any]
) -> list[sqlite3.Row]:
    """Rows named exactly ``query`` (any case, straight or curly apostrophe) that also pass the caller's filters."""
    name = (query or "").strip().replace("\u2019", "'")
    if not name:
        return []
    return conn.execute(
        f"SELECT {alias}.* FROM {table} {alias} WHERE {alias}.name = ? COLLATE NOCASE "
        f"AND {' AND '.join(where)} ORDER BY {alias}.id",
        [name, *params],
    ).fetchall()


def _exact_first(exact: list[sqlite3.Row], ranked: list[sqlite3.Row], limit: int) -> list[sqlite3.Row]:
    """Text relevance can rank a gem that mentions the query above the gem called that; put the named one first."""
    ids = {r["id"] for r in exact}
    return [*exact, *(r for r in ranked if r["id"] not in ids)][: max(0, limit)]


def _fts_matches(expr: str, texts: list[str]) -> set[int]:
    """Indexes of ``texts`` that match an FTS expression, with the same tokenizer as the passive index."""
    if not expr or not texts:
        return set()
    mem = sqlite3.connect(":memory:")
    try:
        mem.execute("CREATE VIRTUAL TABLE t USING fts5(body)")
        mem.executemany("INSERT INTO t(rowid, body) VALUES (?, ?)", enumerate(texts))
        return {int(r[0]) for r in mem.execute("SELECT rowid FROM t WHERE t MATCH ?", (expr,))}
    finally:
        mem.close()


def _class_variant_keys(
    conn: sqlite3.Connection, class_name: str | None, ascendancy: str | None = None
) -> tuple[str, ...]:
    """Lower-case ``options_json`` keys that apply to a character, most specific first.

    Accepts a class or an ascendancy as ``class_name``. An unknown name raises ValueError, because ignoring it
    would return another class's passive text.
    """
    wanted = [n.strip().lower() for n in (ascendancy, class_name) if n and n.strip()]
    if not wanted:
        return ()
    owner: dict[str, str] = {}
    names: list[str] = []
    for r in conn.execute("SELECT name, ascendancies_json FROM classes ORDER BY id").fetchall():
        cls = str(r["name"])
        for label in [cls, *(str(a["name"]) for a in json.loads(r["ascendancies_json"]))]:
            owner[label.lower()] = cls.lower()
            names.append(label)
    keys: list[str] = []
    for w in wanted:
        if w not in owner:
            close = difflib.get_close_matches(w, list(owner), n=1)
            hint = f" Did you mean '{next(n for n in names if n.lower() == close[0])}'?" if close else ""
            raise ValueError(f"Unknown class or ascendancy '{w}'.{hint}")
        keys.extend(k for k in (w, owner[w]) if k not in keys)
    # An ascendancy entry is more specific than its class, whichever argument it came from.
    return tuple(sorted(keys, key=lambda k: owner[k] == k))


def _class_variant(variants: Any, keys: tuple[str, ...]) -> tuple[str, dict[str, Any]] | None:
    """The (class name, {name, stats}) version of a switchable node for these keys, or None for the default text."""
    if not isinstance(variants, dict):
        return None
    for key in keys:
        for label, option in variants.items():
            if label.lower() == key and isinstance(option, dict):
                return label, option
    return None


def _base_ascendancy(conn: sqlite3.Connection, ascendancy: str) -> str:
    """Tree owner of an ascendancy's nodes: an alternate ascendancy (Abyssal Lich) reuses its base's nodes (Lich)."""
    name = ascendancy.strip()
    if conn.execute("SELECT 1 FROM passives WHERE ascendancy = ? COLLATE NOCASE LIMIT 1", (name,)).fetchone():
        return name
    for r in conn.execute(
        "SELECT ascendancy, options_json FROM passives WHERE ascendancy != '' AND options_json IS NOT NULL"
    ).fetchall():
        if _class_variant(json.loads(r["options_json"]), (name.lower(),)):
            return str(r["ascendancy"])
    return name


def _current_pob2_head() -> str | None:
    if not (POB2_DIR / ".git").exists():
        return None  # a copied folder: git would answer for the project around it
    try:
        res = subprocess.run(
            ["git", "-C", str(POB2_DIR), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None


def get_patch_info(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
    classes = [
        {
            "id": r["id"],
            "name": r["name"],
            "ascendancies": [a["name"] for a in json.loads(r["ascendancies_json"])],
        }
        for r in conn.execute("SELECT id, name, ascendancies_json FROM classes ORDER BY id").fetchall()
    ]
    counts = json.loads(rows.get("counts_json", "{}"))
    node_cnt = conn.execute("SELECT COUNT(*) FROM mechanic_nodes").fetchone()[0]
    edge_cnt = conn.execute("SELECT COUNT(*) FROM mechanic_edges").fetchone()[0]
    counts["mechanic_nodes"] = node_cnt
    counts["mechanic_edges"] = edge_cnt

    gem_cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    if "availability" in gem_cols:
        avail_counts = {
            r["availability"]: int(r["cnt"])
            for r in conn.execute("SELECT availability, COUNT(*) AS cnt FROM gems GROUP BY availability").fetchall()
        }
        counts["gems_by_availability"] = avail_counts
    if rows.get("anoint_recipes_count"):
        try:
            counts["anoint_recipes"] = int(rows["anoint_recipes_count"])
        except ValueError:
            pass

    db_commit = rows.get("pob2_commit", "unknown")
    live_head = _current_pob2_head()
    db_matches_head = (live_head is None) or (db_commit == live_head)

    client_fresh: dict[str, Any] = {}
    try:
        from poe2_mcp import datamine as _dm

        client_fresh = _dm.check_client_freshness()
    except Exception:
        client_fresh = {}

    has_overlay = rows.get("datamine_overlay") == "1"
    db_dm_extracted = rows.get("datamine_extracted_at", "")
    snap_extracted = client_fresh.get("snapshot_extracted_at") or ""
    db_matches_snapshot = bool(has_overlay and (not snap_extracted or db_dm_extracted == snap_extracted))

    warnings: list[str] = []
    status = "fresh"
    from poe2_mcp import health

    pob2 = health.pob2_state(POB2_DIR)
    if missing := health.missing_item_classes(conn):
        status = "stale_index"
        warnings.append(f"The index was built from an older PoB2: it has no {', '.join(missing)}. Run sync_latest_patch.")
    if not db_matches_head:
        status = "stale_index"
        warnings.append(
            f"Knowledge DB was built from PoB2 commit {db_commit}, but vendor/pob2 is at {live_head}. Run sync_latest_patch."
        )
    if client_fresh.get("needs_datamine"):
        status = "client_updated"
        warnings.append(
            "Local PoE2 game client files changed (or snapshot lacks live gem availability/anoint recipes). Run sync_latest_patch."
        )
    elif not has_overlay or (client_fresh.get("snapshot_exists") and not db_matches_snapshot):
        if status == "fresh":
            status = "stale_index"
        warnings.append(
            "The index lacks the current list of removed gems and anoint recipes. Run sync_latest_patch."
        )

    if pob2["state"] == "outdated":
        status = "stale_pob2"  # first of all: a rebuilt index would still be the old one
        warnings.insert(0, f"vendor/pob2 ({pob2['head'] or 'unknown version'}) is older than the PoB2 this version of the project needs. Run sync_latest_patch.")
    # A checkout someone chose is not replaced by the tested one: only its index is rebuilt.
    keeps = pob2["state"] in ("newer", "chosen")

    freshness = {
        "status": status,
        "pob2_checkout": pob2["state"],
        "db_pob2_commit": db_commit,
        "vendor_pob2_head": live_head,
        "db_matches_pob2_head": db_matches_head,
        "datamine_overlay_active": has_overlay,
        "gem_and_anoint_data": rows.get("overlay_source") or None,
        "datamine_extracted_at": db_dm_extracted or None,
        "datamine_league": rows.get("datamine_league") or client_fresh.get("latest_league_string") or None,
        "client_detected": bool(client_fresh.get("client_detected")),
        "client_matches_snapshot": bool(client_fresh.get("client_matches_snapshot")),
        "db_matches_snapshot": db_matches_snapshot,
        "warnings": warnings,
        "recommended_action": None if status == "fresh" else f"Call `sync_latest_patch({'pull_pob2=False' if keeps else ''})`. It rebuilds the index.",
    }

    return {
        "tree_version": rows.get("tree_version", "unknown"),
        "pob_version": rows.get("pob_version", "unknown"),
        "pob2_commit": db_commit,
        "built_at": rows.get("built_at", ""),
        "counts": counts,
        "classes": classes,
        "freshness": freshness,
    }


def get_class_overview(conn: sqlite3.Connection, class_name: str | None = None) -> dict[str, Any]:
    rows = conn.execute("SELECT * FROM classes ORDER BY id").fetchall()
    classes_list = []
    for r in rows:
        ascs = json.loads(r["ascendancies_json"])
        classes_list.append(
            {
                "id": r["id"],
                "name": r["name"],
                "base_str": r["base_str"],
                "base_dex": r["base_dex"],
                "base_int": r["base_int"],
                "start_node_id": r["start_node_id"],
                "ascendancies": ascs,
            }
        )

    if not class_name:
        return {"classes": classes_list}

    q = class_name.strip().lower()
    matched_cls = None
    matched_asc = None
    for cls in classes_list:
        if cls["name"].lower() == q:
            matched_cls = cls
            break
        for asc in cls["ascendancies"]:
            if asc["name"].lower() == q:
                matched_cls = cls
                matched_asc = asc["name"]
                break
        if matched_cls:
            break

    if not matched_cls:
        return {"error": f"Unknown class or ascendancy '{class_name}'", "available_classes": [c["name"] for c in classes_list]}

    asc_names = [matched_asc] if matched_asc else [a["name"] for a in matched_cls["ascendancies"]]
    asc_nodes: dict[str, list[dict[str, Any]]] = {}
    for aname in asc_names:
        tree_asc = _base_ascendancy(conn, aname)
        nrows = conn.execute(
            "SELECT id, name, node_type, stats_json, options_json FROM passives WHERE ascendancy = ? AND is_notable = 1 ORDER BY id",
            (tree_asc,),
        ).fetchall()
        if not nrows:
            nrows = conn.execute(
                "SELECT id, name, node_type, stats_json, options_json FROM passives WHERE ascendancy = ? AND stats_text != '' ORDER BY id",
                (tree_asc,),
            ).fetchall()
        keys = _class_variant_keys(conn, matched_cls["name"], aname)
        asc_nodes[aname] = []
        for nr in nrows:
            own = _class_variant(json.loads(nr["options_json"]) if nr["options_json"] else None, keys)
            option = own[1] if own else {}
            asc_nodes[aname].append(
                {
                    "id": nr["id"],
                    "name": option.get("name") or nr["name"],
                    "node_type": nr["node_type"],
                    "stats": option.get("stats") or json.loads(nr["stats_json"]),
                }
            )

    nearby_keystones = get_reachable_notables_and_keystones(
        conn,
        [matched_cls["start_node_id"]],
        max_distance=16,
        class_name=matched_cls["name"],
    )
    keystones = [k for k in nearby_keystones if k["node_type"] == "Keystone"][:15]

    out = {
        "class": matched_cls,
        "selected_ascendancy": matched_asc,
        "ascendancy_nodes": asc_nodes,
        "nearby_keystones": keystones,
    }
    twins = [c["name"] for c in classes_list if c["start_node_id"] == matched_cls["start_node_id"] and c["name"] != matched_cls["name"]]
    if twins:
        out["shares_start_with"] = twins
        out["note"] = (
            f"{matched_cls['name']} starts at the same place on the passive tree as {', '.join(twins)}, so the same passives and keystones are near. "
            "Any skill can be used by any class: the big difference is the ascendancies, so compare their ascendancy_nodes. "
            "rank_main_skills may still differ, because it measures each class with its usual weapons."
        )
    return out


def weapon_class(name: str) -> str:
    """The game data's name for a weapon type: players write "Two Handed Sword", the data "Two Hand Sword".

    A plain "staff" means a quarterstaff: no skill needs a caster staff, and the class the skills name is "Quarterstaff"."""
    wanted = re.sub(r"\b(one|two)[- ]?hand(?:ed)?\b", r"\1 hand", name.strip().lower())
    wanted = {"staff": "quarterstaff", "staves": "quarterstaff", "quarterstaves": "quarterstaff", "warstaff": "quarterstaff", "trap tool": "trap", "trap tools": "trap"}.get(wanted, wanted)
    known = ("Bow", "Claw", "Crossbow", "Dagger", "Flail", "One Hand Axe", "One Hand Mace", "One Hand Sword", "Quarterstaff", "Spear", "Talisman",
             "Two Hand Axe", "Two Hand Mace", "Two Hand Sword", "Trap", "Wand", "Sceptre", "None")  # fmt: skip
    exact = next((k for k in known if wanted in (k.lower(), f"{k.lower()}s")), None)
    if exact is None:
        raise ValueError(f"Unknown weapon_type '{name}'. Use one of: {', '.join(known[:-1])}. Spells are not tied to a weapon.")
    return exact


def search_gems(
    conn: sqlite3.Connection,
    query: str = "",
    gem_type: str | None = None,
    weapon_type: str | None = None,
    limit: int = 20,
    include_unavailable: bool = False,
) -> list[dict[str, Any]]:
    gem_cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    where = ["g.unique_triggered = 0"]
    params: list[Any] = []
    if not include_unavailable and "availability" in gem_cols:
        where.append("g.availability != 'retired_or_unavailable'")
    if gem_type and gem_type.strip().lower() in ("active", "skill"):
        where.append("g.gem_type != 'Support'")
    elif gem_type:
        where.append("LOWER(g.gem_type) LIKE ?")
        params.append(f"%{gem_type.strip().lower()}%")
    if weapon_type:
        # Whole names only: "Bow" is not "Crossbow". "Sword" alone means either hand.
        plain = weapon_type.strip().lower().removesuffix("s")
        kinds = [f"one hand {plain}", f"two hand {plain}"] if plain in ("sword", "axe", "mace") else [weapon_class(weapon_type).lower()]
        where.append("(" + " OR ".join(["INSTR(', ' || LOWER(g.weapon_types) || ',', ', ' || ? || ',') > 0"] * len(kinds)) + ")")
        params.extend(kinds)

    expr = _build_fts_expr(query)
    if expr:
        sql = f"""
            SELECT g.*, bm25(gems_fts) AS rank
            FROM gems_fts f
            JOIN gems g ON g.id = f.id
            WHERE gems_fts MATCH ? AND {' AND '.join(where)}
            ORDER BY rank, g.name
            LIMIT ?
        """
        rows = conn.execute(sql, [expr, *params, limit]).fetchall()
        if not rows:
            expr_or = _build_fts_expr(query, mode="OR")
            if expr_or and expr_or != expr:
                rows = conn.execute(sql, [expr_or, *params, limit]).fetchall()
    else:
        sql = f"SELECT g.* FROM gems g WHERE {' AND '.join(where)} ORDER BY g.name LIMIT ?"
        rows = conn.execute(sql, [*params, limit]).fetchall()
    rows = _exact_first(_exact_name_rows(conn, "gems", "g", query, where, params), rows, limit)

    return [
        {
            "id": r["id"],
            "name": r["name"],
            "gem_type": r["gem_type"],
            "availability": r["availability"] if "availability" in r.keys() else "unknown",
            "crafting_level": r["crafting_level"] if "crafting_level" in r.keys() else 0,
            "gem_tier": r["gem_tier"] if "gem_tier" in r.keys() else 0,
            "is_lineage": bool(r["is_lineage"]) if "is_lineage" in r.keys() else False,
            "icon_path": r["icon_path"] if "icon_path" in r.keys() else "",
            "tag_string": r["tag_string"],
            "tags": json.loads(r["tags_json"]),
            "weapon_types": [w for w in r["weapon_types"].split(", ") if w],
            "spirit_cost": r["spirit_cost"],
            "mana_cost": r["mana_cost"],
            "base_crit": r["base_crit"],
            "cast_time": r["cast_time"],
            "damage_eff": r["damage_eff"],
            "attack_speed_mult_pct": r["attack_speed_mult_pct"] if "attack_speed_mult_pct" in r.keys() else 100.0,
            "natural_max_level": r["natural_max_level"],
            "description": r["description"],
            "stat_lines": [s for s in r["stats_text"].splitlines() if s][:12],
        }
        for r in rows
    ]


def search_uniques(
    conn: sqlite3.Connection,
    query: str = "",
    slot: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    where = ["1=1"]
    params: list[Any] = []
    if slot:
        if item_classes.singular(slot) == "shield":
            where.append(f"u.item_class IN {item_classes.SHIELD_SQL}")
        else:
            where.append("(LOWER(u.slot) LIKE ? OR LOWER(u.item_class) LIKE ?)")
            s = f"%{item_classes.singular(slot)}%"
            params.extend([s, s])

    expr = _build_fts_expr(query)
    if expr:
        sql = f"""
            SELECT u.*, bm25(uniques_fts) AS rank
            FROM uniques_fts f
            JOIN uniques u ON u.id = f.id
            WHERE uniques_fts MATCH ? AND {' AND '.join(where)}
            ORDER BY rank, u.name
            LIMIT ?
        """
        rows = conn.execute(sql, [expr, *params, limit]).fetchall()
        if not rows:
            expr_or = _build_fts_expr(query, mode="OR")
            if expr_or and expr_or != expr:
                rows = conn.execute(sql, [expr_or, *params, limit]).fetchall()
    else:
        sql = f"SELECT u.* FROM uniques u WHERE {' AND '.join(where)} ORDER BY u.name LIMIT ?"
        rows = conn.execute(sql, [*params, limit]).fetchall()
    rows = _exact_first(_exact_name_rows(conn, "uniques", "u", query, where, params), rows, limit)
    if not rows and (one := item_classes.singular(query)) != " ".join(query.split()).lower():
        return search_uniques(conn, one, slot, limit)  # "bucklers": the texts say Buckler

    return [
        {
            "id": r["id"],
            "name": r["name"],
            "base_type": r["base_type"],
            "item_class": r["item_class"],
            "slot": r["slot"],
            "mods": [m for m in r["mods_text"].splitlines() if m],
        }
        for r in rows
    ]


def get_unique_by_name(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM uniques WHERE LOWER(name) = ? LIMIT 1",
        (name.strip().lower(),),
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT * FROM uniques WHERE LOWER(name) LIKE ? LIMIT 1",
            (f"%{name.strip().lower()}%",),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "base_type": row["base_type"],
        "item_class": row["item_class"],
        "slot": row["slot"],
        "mods": [m for m in row["mods_text"].splitlines() if m],
        "raw_text": row["raw_text"],
    }


def search_passives(
    conn: sqlite3.Connection,
    query: str = "",
    node_type: str | None = None,
    ascendancy: str | None = None,
    limit: int = 25,
    class_name: str | None = None,
) -> list[dict[str, Any]]:
    where = ["1=1"]
    params: list[Any] = []
    if node_type:
        where.append("LOWER(p.node_type) = ?")
        params.append(node_type.strip().lower())
    asc_key: str | None = None
    if ascendancy:
        tree_asc = _base_ascendancy(conn, ascendancy)
        where.append("LOWER(p.ascendancy) LIKE ?")
        params.append(f"%{tree_asc.strip().lower()}%")
        if tree_asc.lower() != ascendancy.strip().lower():
            asc_key = ascendancy
    class_keys = _class_variant_keys(conn, class_name, asc_key)
    # Nodes that only match through another class's text are dropped below, so do not let them use up the limit.
    row_limit = -1 if class_keys and query else limit

    expr = _build_fts_expr(query)
    if expr:
        sql = f"""
            SELECT p.*, bm25(passives_fts) AS rank
            FROM passives_fts f
            JOIN passives p ON p.id = f.id
            WHERE passives_fts MATCH ? AND {' AND '.join(where)}
            ORDER BY p.is_keystone DESC, p.is_notable DESC, rank, p.name
            LIMIT ?
        """
        rows = conn.execute(sql, [expr, *params, row_limit]).fetchall()
        if not rows:
            expr_or = _build_fts_expr(query, mode="OR")
            if expr_or and expr_or != expr:
                rows = conn.execute(sql, [expr_or, *params, row_limit]).fetchall()
                expr = expr_or
    else:
        sql = f"""
            SELECT p.* FROM passives p
            WHERE {' AND '.join(where)}
            ORDER BY p.is_keystone DESC, p.is_notable DESC, p.name
            LIMIT ?
        """
        rows = conn.execute(sql, [*params, row_limit]).fetchall()

    passive_cols = {r[1] for r in conn.execute("PRAGMA table_info(passives)").fetchall()}
    has_unlock = "unlock_requires_json" in passive_cols
    has_anoint = "anoint_recipe_json" in passive_cols

    # Pre-resolve unlock prerequisite node names in a single query
    prereq_ids: set[int] = set()
    if has_unlock:
        for r in rows:
            for uid in json.loads(r["unlock_requires_json"] or "[]"):
                if isinstance(uid, int):
                    prereq_ids.add(uid)
    prereq_names: dict[int, str] = {}
    if prereq_ids:
        placeholders = ",".join("?" for _ in prereq_ids)
        for pr in conn.execute(
            f"SELECT id, name FROM passives WHERE id IN ({placeholders})",
            sorted(prereq_ids),
        ).fetchall():
            prereq_names[int(pr["id"])] = str(pr["name"])

    # For switchable nodes, find which versions of the text the query really matched ("" is the default version).
    version_keys: list[tuple[int, str]] = []
    version_texts: list[str] = []
    if expr:
        for r in rows:
            versions = json.loads(r["options_json"]) if r["options_json"] else None
            if not isinstance(versions, dict):
                continue
            default = {"name": r["name"], "stats": json.loads(r["stats_json"])}
            for label, option in {"": default, **versions}.items():
                if isinstance(option, dict):
                    version_keys.append((int(r["id"]), label))
                    version_texts.append(
                        "\n".join(
                            [str(option.get("name") or ""), r["ascendancy"], r["node_type"], *(option.get("stats") or [])]
                        )
                    )
    matched_versions = {version_keys[i] for i in _fts_matches(expr, version_texts)}

    out: list[dict[str, Any]] = []
    for r in rows:
        name = r["name"]
        stats = json.loads(r["stats_json"])
        opts_raw = json.loads(r["options_json"]) if r["options_json"] else None
        item: dict[str, Any] = {
            "id": r["id"],
            "name": name,
            "node_type": r["node_type"],
            "ascendancy": r["ascendancy"],
            "stats": stats,
        }
        if has_unlock:
            reqs = json.loads(r["unlock_requires_json"] or "[]")
            if reqs:
                item["unlock_requires"] = [
                    {"id": int(uid), "name": prereq_names.get(int(uid), str(uid))}
                    for uid in reqs
                ]
        if has_anoint:
            oils = json.loads(r["anoint_recipe_json"] or "[]")
            if oils:
                item["anoint_recipe"] = oils
        if isinstance(opts_raw, dict) and opts_raw:
            item["class_variants"] = opts_raw
            if class_keys:
                own = _class_variant(opts_raw, class_keys)
                if own is not None:
                    item["default_name"] = name
                    item["name"] = own[1].get("name") or name
                    item["stats"] = own[1].get("stats") or stats
                    item["variant_class"] = own[0]
                # Matched only through text this class does not have on the node.
                if expr and (int(r["id"]), own[0] if own else "") not in matched_versions:
                    continue
            elif expr and (int(r["id"]), "") not in matched_versions:
                # The listed name and stats are the default version; say which classes have the matching one.
                item["matched_class_variants"] = [
                    label for label in opts_raw if (int(r["id"]), label) in matched_versions
                ]
        out.append(item)
    return out[: max(0, limit)]


def search_bases_and_runes(
    conn: sqlite3.Connection,
    query: str = "",
    kind: str = "all",
    slot_or_type: str | None = None,
    limit: int = 20,
    max_level: int | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    expr = _build_fts_expr(query)
    kind = {"base": "bases", "rune": "runes"}.get(kind.strip().lower(), kind.strip().lower())
    if kind not in ("all", "bases", "runes"):
        raise ValueError(f"kind is 'all', 'bases' or 'runes', not '{kind}'.")

    if kind in ("all", "bases"):
        where = ["1=1"]
        params: list[Any] = []
        if slot_or_type:
            kind_of_item = item_classes.singular(slot_or_type)
            if item_classes.is_shield(kind_of_item) or item_classes.is_quarterstaff(kind_of_item.replace(" ", "")):
                classes = item_classes.classes_for(kind_of_item.replace("quarter staff", "quarterstaff"))
                where.append(f"b.item_class IN ({', '.join('?' * len(classes))})")
                params.extend(classes)
            else:
                where.append("(LOWER(b.slot) LIKE ? OR LOWER(b.item_class) LIKE ? OR LOWER(b.sub_type) LIKE ?)")
                params.extend([f"%{kind_of_item}%"] * 3)
        if max_level is not None:
            where.append("b.req_level <= ?")
            params.append(max_level)
        if expr:
            sql = f"""
                SELECT b.*, bm25(bases_fts) AS rank
                FROM bases_fts f
                JOIN bases b ON b.id = f.id
                WHERE bases_fts MATCH ? AND {' AND '.join(where)}
                ORDER BY rank, b.req_level DESC
                LIMIT ?
            """
            rows = conn.execute(sql, [expr, *params, limit]).fetchall()
        else:
            sql = f"SELECT b.* FROM bases b WHERE {' AND '.join(where)} ORDER BY b.req_level DESC, b.name LIMIT ?"
            rows = conn.execute(sql, [*params, limit]).fetchall()
        if not rows and (one := item_classes.singular(query)) != " ".join(query.split()).lower():
            again = search_bases_and_runes(conn, one, "bases", slot_or_type, limit, max_level)  # "quarterstaves"
            if again["bases"]:
                out.update(again)
                return {**out, **search_bases_and_runes(conn, query, "runes", slot_or_type, limit, max_level)} if kind == "all" else out
        if not rows and (words := f"{query} {slot_or_type or ''}".lower().strip()):
            classes = [c for (c,) in conn.execute("SELECT DISTINCT item_class FROM bases ORDER BY item_class")]
            out["no_match"] = (
                f"No base matches '{words}'. Put the item type in slot_or_type ({', '.join(classes)}, Shield), or a defence type such as "
                "'Evasion/Energy Shield', and leave query empty or use part of a base's name."
            )
        out["bases"] = [
            {
                "name": r["name"],
                "item_class": r["item_class"],
                "slot": r["slot"],
                **({"defences": r["sub_type"]} if r["sub_type"] else {}),
                "req_level": r["req_level"],
                "req_str": r["req_str"],
                "req_dex": r["req_dex"],
                "req_int": r["req_int"],
                "implicit": r["implicit"],
            }
            for r in rows
        ]

    if kind in ("all", "runes"):
        where_r = ["1=1"]
        params_r: list[Any] = []
        if slot_or_type:
            where_r.append("LOWER(r.item_type) LIKE ?")
            params_r.append(f"%{slot_or_type.strip().lower()}%")
        if expr:
            sql_r = f"""
                SELECT r.*, bm25(runes_fts) AS rank
                FROM runes_fts f
                JOIN runes r ON r.name = f.name AND r.item_type = f.item_type
                WHERE runes_fts MATCH ? AND {' AND '.join(where_r)}
                ORDER BY rank, r.name
                LIMIT ?
            """
            rows_r = conn.execute(sql_r, [expr, *params_r, limit]).fetchall()
        else:
            sql_r = f"SELECT r.* FROM runes r WHERE {' AND '.join(where_r)} ORDER BY r.name LIMIT ?"
            rows_r = conn.execute(sql_r, [*params_r, limit]).fetchall()
        out["runes"] = [
            {
                "name": r["name"],
                "item_type": r["item_type"],
                "rune_type": r["rune_type"],
                "level_req": r["level_req"],
                "mods": [m for m in r["mods_text"].splitlines() if m],
            }
            for r in rows_r
        ]

    return out


def resolve_passive_ids(
    conn: sqlite3.Connection,
    nodes: list[int | str],
    class_name: str | None = None,
) -> list[int]:
    resolved: list[int] = []
    cls_low = (class_name or "").strip().lower()
    # A class may also use the names its alternate ascendancies give to nodes (Witch -> Abyssal Lich).
    own_variants = {cls_low}
    if cls_low:
        cls_row = conn.execute("SELECT ascendancies_json FROM classes WHERE name = ? COLLATE NOCASE", (cls_low,)).fetchone()
        if cls_row:
            own_variants.update(str(a["name"]).lower() for a in json.loads(cls_row["ascendancies_json"]))
    variant_rows: list[tuple[int, int, int, dict[str, Any]]] | None = None

    def _get_variant_rows() -> list[tuple[int, int, int, dict[str, Any]]]:
        nonlocal variant_rows
        if variant_rows is None:
            variant_rows = []
            for r in conn.execute(
                "SELECT id, is_keystone, is_notable, options_json FROM passives WHERE options_json IS NOT NULL"
            ).fetchall():
                try:
                    opts = json.loads(r["options_json"])
                except Exception:
                    continue
                if isinstance(opts, dict):
                    variant_rows.append((int(r["id"]), int(r["is_keystone"]), int(r["is_notable"]), opts))
            variant_rows.sort(key=lambda t: (-t[1], -t[2], t[0]))
        return variant_rows

    for item in nodes:
        if isinstance(item, int) or (isinstance(item, str) and item.strip().isdigit()):
            resolved.append(int(item))
            continue
        name = str(item).strip().lower()
        found_id: int | None = None

        # Prefer class-specific variant match first if class_name was provided
        if cls_low:
            for nid, _, _, opts in _get_variant_rows():
                for ck, cv in opts.items():
                    if ck.lower() in own_variants and isinstance(cv, dict):
                        if str(cv.get("name") or "").strip().lower() == name:
                            found_id = nid
                            break
                if found_id is not None:
                    break

        if found_id is None:
            rows = conn.execute(
                """
                SELECT id, is_notable, stats_json FROM passives
                WHERE LOWER(name) = ?
                ORDER BY is_keystone DESC, is_notable DESC, id
                """,
                (name,),
            ).fetchall()
            notables = [r for r in rows if r["is_notable"]]
            if len(notables) > 1:
                choices = "; ".join(f"{r['id']} ({', '.join(json.loads(r['stats_json']))})" for r in notables)
                raise ValueError(f"{len(notables)} different notables are called '{item}'. Pass the ID of the one you mean: {choices}.")
            if rows:
                found_id = int(rows[0]["id"])

        if found_id is None and not cls_low:
            for nid, _, _, opts in _get_variant_rows():
                for cv in opts.values():
                    if isinstance(cv, dict) and str(cv.get("name") or "").strip().lower() == name:
                        found_id = nid
                        break
                if found_id is not None:
                    break

        if found_id is None:
            row = conn.execute(
                """
                SELECT id FROM passives
                WHERE LOWER(name) LIKE ?
                ORDER BY is_keystone DESC, is_notable DESC, id
                LIMIT 1
                """,
                (f"%{name}%",),
            ).fetchone()
            if row:
                found_id = int(row["id"])

        if found_id is None:
            for nid, _, _, opts in _get_variant_rows():
                for ck, cv in opts.items():
                    if cls_low and ck.lower() not in own_variants:
                        continue
                    if isinstance(cv, dict) and name in str(cv.get("name") or "").strip().lower():
                        found_id = nid
                        break
                if found_id is not None:
                    break

        if found_id is not None:
            resolved.append(found_id)
        else:
            raise ValueError(f"Could not find passive node matching '{item}'")
    return resolved


def _load_passive_graph(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    db_file = conn.execute("PRAGMA database_list").fetchone()["file"]
    mtime = Path(db_file).stat().st_mtime if db_file and Path(db_file).exists() else 0.0
    cached = _GRAPH_CACHE.get(db_file)
    if cached and cached[0] == mtime:
        return cached[1]

    graph: dict[int, dict[str, Any]] = {}
    cols = {r[1] for r in conn.execute("PRAGMA table_info(passives)").fetchall()}
    attr_col = "is_attribute_choice" if "is_attribute_choice" in cols else "0"
    options_col = "options_json" if "options_json" in cols else "NULL"
    unlock_col = "unlock_requires_json" if "unlock_requires_json" in cols else "'[]'"
    rows = conn.execute(
        f"SELECT id, name, node_type, ascendancy, stats_json, neighbors_json, {attr_col} AS is_attr, "
        f"{options_col} AS variants, {unlock_col} AS unlock_reqs FROM passives"
    ).fetchall()
    for r in rows:
        graph[int(r["id"])] = {
            "id": int(r["id"]),
            "name": r["name"],
            "node_type": r["node_type"],
            "ascendancy": r["ascendancy"],
            "stats": json.loads(r["stats_json"]),
            "neighbors": json.loads(r["neighbors_json"]),
            "is_attribute": bool(r["is_attr"]),
            "variants": json.loads(r["variants"]) if r["variants"] else None,
            "unlock_requires": json.loads(r["unlock_reqs"] or "[]"),
        }
    _GRAPH_CACHE[db_file] = (mtime, graph)
    return graph


def find_shortest_passive_path(
    conn: sqlite3.Connection,
    start_ids: list[int],
    target: int | str,
    allowed_ascendancy: str | None = None,
    class_name: str | None = None,
) -> dict[str, Any]:
    graph = _load_passive_graph(conn)
    target_id = resolve_passive_ids(conn, [target], class_name=class_name)[0]
    if target_id not in graph:
        return {"found": False, "error": f"Unknown passive node ID {target_id}"}

    variant_keys = tuple(n.strip().lower() for n in (allowed_ascendancy, class_name) if n and n.strip())

    def display_name(pid: int) -> str:
        node = graph[pid]
        own = _class_variant(node["variants"], variant_keys)
        return (own[1].get("name") if own else None) or node["name"]

    target_node = {**graph[target_id], "name": display_name(target_id)}
    allowed_asc_norm = (allowed_ascendancy or "").strip()
    if allowed_asc_norm:
        allowed_asc_norm = _base_ascendancy(conn, allowed_asc_norm)
        known_asc = {str(n["ascendancy"]).lower() for n in graph.values() if n["ascendancy"]}
        if allowed_asc_norm.lower() not in known_asc:
            return {
                "found": False,
                "target_id": target_id,
                "target_name": target_node["name"],
                "error": f"Unknown ascendancy '{allowed_ascendancy}'",
            }
    if allowed_asc_norm and target_node["ascendancy"] and target_node["ascendancy"].lower() != allowed_asc_norm.lower():
        return {
            "found": False,
            "target_id": target_id,
            "target_name": target_node["name"],
            "error": f"Target node belongs to ascendancy '{target_node['ascendancy']}', which conflicts with allowed ascendancy '{allowed_ascendancy}'",
        }
    effective_asc = allowed_asc_norm or target_node["ascendancy"]

    start_set = {int(s) for s in start_ids if int(s) in graph}
    if not start_set:
        return {"found": False, "error": "No valid starting node IDs provided"}
    if class_name:
        # Several classes share a starting node. Adjacency alone cannot decide
        # which ascendancies the character is allowed to allocate.
        cls = conn.execute(
            "SELECT ascendancies_json FROM classes WHERE name = ? COLLATE NOCASE",
            (class_name.strip(),),
        ).fetchone()
        if cls is None:
            return {"found": False, "error": f"Unknown class '{class_name}'"}
        allowed = {a["name"].lower() for a in json.loads(cls["ascendancies_json"])}
        for asc in [effective_asc, *(graph[sid]["ascendancy"] for sid in start_set)]:
            if asc and asc.lower() not in allowed:
                return {"found": False, "error": f"Ascendancy '{asc}' is unavailable to {class_name}"}
    if effective_asc:
        for sid in start_set:
            asc = graph[sid]["ascendancy"]
            if asc and asc.lower() != effective_asc.lower():
                return {"found": False, "error": f"Starting ascendancy '{asc}' conflicts with '{effective_asc}'"}

    if target_id in start_set:
        return {
            "found": True,
            "target_id": target_id,
            "target_name": target_node["name"],
            "extra_points": 0,
            "path_ids": [],
            "path_nodes": [],
        }

    # Lexicographic Dijkstra: minimise paid points first, then the number of optional "+5 to any
    # Attribute" travel nodes. Plain BFS returned whichever equal-length route it met first, which for
    # Shadow -> Nimble Hands (49220) was three attribute nodes (55342/17248/53960) instead of the equally
    # short Attack Damage chain (42857/7576/33866); guides then recommended attributes over damage for no
    # reason. Explicit start and target nodes are never penalised.
    best: dict[int, tuple[int, int]] = {sid: (0, 0) for sid in start_set}
    parent: dict[int, int | None] = {sid: None for sid in start_set}
    heap: list[tuple[int, int, int, int]] = []
    seq = 0
    for sid in sorted(start_set):
        heapq.heappush(heap, (0, 0, seq, sid))
        seq += 1
    found = False
    while heap:
        paid, attrs, _, cur = heapq.heappop(heap)
        if best.get(cur) != (paid, attrs):
            continue
        if cur == target_id:
            found = True
            break
        for nb in graph[cur]["neighbors"]:
            if nb not in graph or nb in start_set:
                continue
            nb_node = graph[nb]
            ntype = nb_node["node_type"]
            if ntype in ("OnlyImage", "Mastery"):
                continue
            if ntype == "ClassStart" and nb != target_id:
                continue
            nb_asc = nb_node["ascendancy"]
            if nb_asc and (not effective_asc or nb_asc.lower() != effective_asc.lower()):
                continue
            step_paid = 0 if ntype in _FREE_PASSIVE_TYPES else 1
            step_attr = 1 if (nb_node.get("is_attribute") and nb != target_id) else 0
            cand = (paid + step_paid, attrs + step_attr)
            if nb not in best or cand < best[nb]:
                best[nb] = cand
                parent[nb] = cur
                heapq.heappush(heap, (cand[0], cand[1], seq, nb))
                seq += 1

    if found:
        path_ids: list[int] = []
        walk: int | None = target_id
        while walk is not None and walk not in start_set:
            path_ids.append(walk)
            walk = parent[walk]
        path_ids.reverse()
        paid_count = sum(1 for pid in path_ids if graph[pid]["node_type"] not in _FREE_PASSIVE_TYPES)
        res_payload: dict[str, Any] = {
            "found": True,
            "target_id": target_id,
            "target_name": target_node["name"],
            "extra_points": paid_count,
            "path_ids": path_ids,
            "path_nodes": [
                {
                    "id": pid,
                    "name": display_name(pid),
                    "node_type": graph[pid]["node_type"],
                }
                for pid in path_ids
            ],
            "attribute_travel_nodes": sum(
                1 for pid in path_ids if pid != target_id and graph[pid].get("is_attribute")
            ),
            "tie_break": "fewest_paid_points_then_fewest_attribute_nodes",
        }
        reqs = target_node.get("unlock_requires") or []
        if reqs:
            res_payload["unlock_requires"] = [
                {"id": int(uid), "name": display_name(int(uid)) if int(uid) in graph else str(uid)}
                for uid in reqs
            ]
        return res_payload

    return {"found": False, "target_id": target_id, "target_name": target_node["name"], "error": "No connected path found"}


def get_reachable_notables_and_keystones(
    conn: sqlite3.Connection,
    allocated_ids: list[int],
    max_distance: int = 5,
    ascendancy_name: str | None = None,
    class_name: str | None = None,
) -> list[dict[str, Any]]:
    """List Notables, Keystones, Sockets and ascendancy nodes in range, with the text this class sees on them."""
    graph = _load_passive_graph(conn)
    class_keys = _class_variant_keys(conn, class_name, ascendancy_name)
    if ascendancy_name:
        ascendancy_name = _base_ascendancy(conn, ascendancy_name)
    alloc_set = {int(a) for a in allocated_ids if int(a) in graph}
    if not alloc_set:
        return []

    dist: dict[int, int] = {aid: 0 for aid in alloc_set}
    paths: dict[int, list[int]] = {aid: [] for aid in alloc_set}
    q: deque[int] = deque(alloc_set)
    out: list[dict[str, Any]] = []

    while q:
        cur = q.popleft()
        d = dist[cur]
        if d >= max_distance:
            continue
        for nb in graph[cur]["neighbors"]:
            if nb in dist or nb not in graph:
                continue
            nb_node = graph[nb]
            if nb_node["node_type"] in ("OnlyImage", "Mastery", "ClassStart"):
                continue
            nb_asc = nb_node["ascendancy"]
            if nb_asc and ascendancy_name and nb_asc.lower() != ascendancy_name.lower():
                continue
            if nb_asc and not ascendancy_name:
                continue
            # Ascendancy start nodes are free: 0-1 BFS keeps distances in paid points.
            free = nb_node["node_type"] in _FREE_PASSIVE_TYPES
            nd = d if free else d + 1
            dist[nb] = nd
            paths[nb] = [*paths[cur], nb]
            if free:
                q.appendleft(nb)
            else:
                q.append(nb)
            if nb_node["node_type"] in ("Notable", "Keystone", "Socket") or nb_asc:
                own = _class_variant(nb_node["variants"], class_keys)
                option = own[1] if own else {}
                out.append(
                    {
                        "id": nb,
                        "name": option.get("name") or nb_node["name"],
                        "node_type": nb_node["node_type"],
                        "ascendancy": nb_asc,
                        "distance": nd,
                        "path": paths[nb],
                        "stats": option.get("stats") or nb_node["stats"],
                    }
                )

    out.sort(key=lambda r: (r["distance"], 0 if r["node_type"] == "Keystone" else 1, r["name"]))
    return out
