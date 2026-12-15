"""SQLite + FTS5 game knowledge index, passive graph BFS, and search helpers."""

from __future__ import annotations

import heapq
import json
import re
import sqlite3
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poe2_mcp.config import DB_PATH


_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9']+")
_GRAPH_CACHE: dict[str, tuple[float, dict[int, dict[str, Any]]]] = {}
# Class and ascendancy start nodes are granted for free and never cost a passive point.
_FREE_PASSIVE_TYPES = ("ClassStart", "AscendClassStart")


def connect_db(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    if not path.exists():
        raise FileNotFoundError(
            f"PoE2 knowledge index not found at {path}. Run `python scripts/build_index.py` first."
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
            options_json TEXT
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
            gem_tier INTEGER NOT NULL DEFAULT 0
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
            raw_text TEXT NOT NULL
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
            raw_json TEXT NOT NULL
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


def populate_from_dump(
    conn: sqlite3.Connection,
    dump: dict[str, Any],
    pob2_commit: str = "unknown",
) -> dict[str, int]:
    """Populate all core game tables + FTS5 indexes from tc_dump_game_data output."""
    init_schema(conn)
    cur = conn.cursor()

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
    for p in passives:
        stats_list = [str(s) for s in (p.get("stats") or [])]
        stats_text = "\n".join(stats_list)
        opts = p.get("options")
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
            "INSERT INTO passives VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(p["id"]),
                p.get("name", ""),
                p.get("node_type", "Normal"),
                p.get("ascendancy", ""),
                p.get("class_start_id"),
                1 if p.get("is_keystone") else 0,
                1 if p.get("is_notable") else 0,
                1 if p.get("is_jewel_socket") else 0,
                1 if p.get("is_attribute_choice") else 0,
                stats_text,
                json.dumps(stats_list),
                json.dumps(p.get("neighbors", [])),
                json.dumps(opts) if opts else None,
            ),
        )
        cur.execute(
            "INSERT INTO passives_fts VALUES (?, ?, ?, ?, ?)",
            (
                int(p["id"]),
                fts_name,
                p.get("ascendancy", ""),
                p.get("node_type", "Normal"),
                fts_stats,
            ),
        )

    gems = dump.get("gems", [])
    for g in gems:
        tags = g.get("tags") or []
        wtypes = g.get("weapon_types") or []
        stat_lines = [str(s) for s in (g.get("stat_lines") or [])]
        stats_text = "\n".join(stat_lines)
        tags_text = ", ".join(tags)
        wtypes_text = ", ".join(wtypes)
        cur.execute(
            "INSERT INTO gems VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                g["id"],
                g.get("name", ""),
                g.get("base_type", ""),
                g.get("game_id", ""),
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

    uniques = dump.get("uniques", [])
    for u in uniques:
        mods_text = "\n".join(str(m) for m in (u.get("mods") or []))
        cur.execute(
            "INSERT INTO uniques (name, base_type, item_class, slot, mods_text, raw_text) VALUES (?, ?, ?, ?, ?, ?)",
            (
                u.get("name", ""),
                u.get("base_type", ""),
                u.get("item_class", ""),
                u.get("slot", ""),
                mods_text,
                u.get("raw_text", ""),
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

    bases = dump.get("bases", [])
    for b in bases:
        cur.execute(
            "INSERT INTO bases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                b["id"],
                b.get("name", ""),
                b.get("item_class", ""),
                b.get("sub_type", ""),
                b.get("slot", ""),
                int(b.get("req_level") or 0),
                int(b.get("req_str") or 0),
                int(b.get("req_dex") or 0),
                int(b.get("req_int") or 0),
                b.get("implicit", ""),
                json.dumps(b),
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
    return {
        "tree_version": rows.get("tree_version", "unknown"),
        "pob_version": rows.get("pob_version", "unknown"),
        "pob2_commit": rows.get("pob2_commit", "unknown"),
        "built_at": rows.get("built_at", ""),
        "counts": counts,
        "classes": classes,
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
        nrows = conn.execute(
            "SELECT id, name, node_type, stats_json FROM passives WHERE ascendancy = ? AND is_notable = 1 ORDER BY id",
            (aname,),
        ).fetchall()
        if not nrows:
            nrows = conn.execute(
                "SELECT id, name, node_type, stats_json FROM passives WHERE ascendancy = ? AND stats_text != '' ORDER BY id",
                (aname,),
            ).fetchall()
        asc_nodes[aname] = [
            {
                "id": nr["id"],
                "name": nr["name"],
                "node_type": nr["node_type"],
                "stats": json.loads(nr["stats_json"]),
            }
            for nr in nrows
        ]

    nearby_keystones = get_reachable_notables_and_keystones(
        conn,
        [matched_cls["start_node_id"]],
        max_distance=16,
    )
    keystones = [k for k in nearby_keystones if k["node_type"] == "Keystone"][:15]

    return {
        "class": matched_cls,
        "selected_ascendancy": matched_asc,
        "ascendancy_nodes": asc_nodes,
        "nearby_keystones": keystones,
    }


def search_gems(
    conn: sqlite3.Connection,
    query: str = "",
    gem_type: str | None = None,
    weapon_type: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    where = ["g.unique_triggered = 0"]
    params: list[Any] = []
    if gem_type:
        where.append("LOWER(g.gem_type) LIKE ?")
        params.append(f"%{gem_type.strip().lower()}%")
    if weapon_type:
        where.append("LOWER(g.weapon_types) LIKE ?")
        params.append(f"%{weapon_type.strip().lower()}%")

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

    return [
        {
            "id": r["id"],
            "name": r["name"],
            "gem_type": r["gem_type"],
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
        where.append("(LOWER(u.slot) LIKE ? OR LOWER(u.item_class) LIKE ?)")
        s = f"%{slot.strip().lower()}%"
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
    if ascendancy:
        where.append("LOWER(p.ascendancy) LIKE ?")
        params.append(f"%{ascendancy.strip().lower()}%")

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
        rows = conn.execute(sql, [expr, *params, limit]).fetchall()
        if not rows:
            expr_or = _build_fts_expr(query, mode="OR")
            if expr_or and expr_or != expr:
                rows = conn.execute(sql, [expr_or, *params, limit]).fetchall()
    else:
        sql = f"""
            SELECT p.* FROM passives p
            WHERE {' AND '.join(where)}
            ORDER BY p.is_keystone DESC, p.is_notable DESC, p.name
            LIMIT ?
        """
        rows = conn.execute(sql, [*params, limit]).fetchall()

    cls_low = (class_name or "").strip().lower()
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
        if isinstance(opts_raw, dict) and opts_raw:
            item["class_variants"] = opts_raw
            if cls_low:
                own = next(
                    (cv for ck, cv in opts_raw.items() if ck.lower() == cls_low and isinstance(cv, dict)),
                    None,
                )
                if own is not None:
                    item["default_name"] = name
                    item["name"] = own.get("name") or name
                    item["stats"] = own.get("stats") or stats
                    item["variant_class"] = next(ck for ck in opts_raw if ck.lower() == cls_low)
                else:
                    # Matched only through another class's switchable variant name: that version of the
                    # node is not available to this class.
                    q_low = (query or "").strip().lower()
                    other_hit = q_low and any(
                        isinstance(cv, dict) and q_low in str(cv.get("name") or "").lower()
                        for cv in opts_raw.values()
                    )
                    if other_hit and q_low not in name.lower():
                        continue
        out.append(item)
    return out


def search_bases_and_runes(
    conn: sqlite3.Connection,
    query: str = "",
    kind: str = "all",
    slot_or_type: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    expr = _build_fts_expr(query)

    if kind in ("all", "bases"):
        where = ["1=1"]
        params: list[Any] = []
        if slot_or_type:
            where.append("(LOWER(b.slot) LIKE ? OR LOWER(b.item_class) LIKE ?)")
            s = f"%{slot_or_type.strip().lower()}%"
            params.extend([s, s])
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
        out["bases"] = [
            {
                "name": r["name"],
                "item_class": r["item_class"],
                "slot": r["slot"],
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
                    if ck.lower() == cls_low and isinstance(cv, dict):
                        if str(cv.get("name") or "").strip().lower() == name:
                            found_id = nid
                            break
                if found_id is not None:
                    break

        if found_id is None:
            row = conn.execute(
                """
                SELECT id FROM passives
                WHERE LOWER(name) = ?
                ORDER BY is_keystone DESC, is_notable DESC, id
                LIMIT 1
                """,
                (name,),
            ).fetchone()
            if row:
                found_id = int(row["id"])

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
                    if cls_low and ck.lower() != cls_low:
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
    rows = conn.execute(
        f"SELECT id, name, node_type, ascendancy, stats_json, neighbors_json, {attr_col} AS is_attr, "
        f"{options_col} AS variants FROM passives"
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

    def display_name(pid: int) -> str:
        node = graph[pid]
        if class_name and isinstance(node["variants"], dict):
            for cls, option in node["variants"].items():
                if cls.lower() == class_name.strip().lower() and isinstance(option, dict):
                    return option.get("name") or node["name"]
        return node["name"]

    target_node = {**graph[target_id], "name": display_name(target_id)}
    allowed_asc_norm = (allowed_ascendancy or "").strip()
    if allowed_asc_norm:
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
        return {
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

    return {"found": False, "target_id": target_id, "target_name": target_node["name"], "error": "No connected path found"}


def get_reachable_notables_and_keystones(
    conn: sqlite3.Connection,
    allocated_ids: list[int],
    max_distance: int = 5,
    ascendancy_name: str | None = None,
) -> list[dict[str, Any]]:
    graph = _load_passive_graph(conn)
    alloc_set = {int(a) for a in allocated_ids if int(a) in graph}
    if not alloc_set:
        return []

    dist: dict[int, int] = {aid: 0 for aid in alloc_set}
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
            if free:
                q.appendleft(nb)
            else:
                q.append(nb)
            if nb_node["node_type"] in ("Notable", "Keystone", "Socket") or nb_asc:
                out.append(
                    {
                        "id": nb,
                        "name": nb_node["name"],
                        "node_type": nb_node["node_type"],
                        "ascendancy": nb_asc,
                        "distance": nd,
                        "stats": nb_node["stats"],
                    }
                )

    out.sort(key=lambda r: (r["distance"], 0 if r["node_type"] == "Keystone" else 1, r["name"]))
    return out
