"""Build or rebuild the SQLite + FTS5 PoE2 knowledge index and interaction graph."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import uuid
from pathlib import Path
from typing import Any

from poe2_mcp import datamine, discovery_mining
from poe2_mcp.config import DATA_DIR, DB_PATH, POB2_DIR, ensure_directories
from poe2_mcp.db import get_patch_info, populate_from_dump
from poe2_mcp.interactions import build_interaction_graph
from poe2_mcp.pob_client import PoB2Client

# Sanity floor for a real PoE2 1.0 index; a broken dump must never replace a working database.
DEFAULT_MIN_COUNTS = {"passives": 1000, "gems": 200}


def _get_pob2_commit() -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(POB2_DIR), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _unique_sibling(path: Path, tag: str) -> Path:
    """Unique temp path in the destination directory (same volume, so os.replace stays atomic)."""
    return path.with_name(f"{path.name}.{tag}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp")


def _remove_db_files(path: Path) -> None:
    """Remove a *temporary* database and its own sidecars. Never call this on the live index."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        cand = Path(str(path) + suffix)
        try:
            cand.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _install_database(tmp_db: Path, db_path: Path) -> str:
    """Publish a finished, validated temp database at ``db_path`` without breaking live readers.

    * No destination yet: atomic ``os.replace``.
    * Destination exists (possibly open by the MCP server, in WAL mode): copy pages with SQLite's
      online backup API through a normal connection. SQLite applies it as one write transaction, so
      readers see either the old or the new index, and the destination's own ``-wal``/``-shm`` files
      are managed by SQLite. Deleting those sidecars by hand can discard committed pages or corrupt a
      reader's view, so this function never touches them.
    """
    if not db_path.exists():
        os.replace(tmp_db, db_path)
        return "replaced"
    src = sqlite3.connect(str(tmp_db))
    dst = sqlite3.connect(str(db_path), timeout=60.0)
    try:
        dst.execute("PRAGMA busy_timeout = 60000")
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return "online_backup"


def build_index(
    use_existing_dump: bool = False,
    db_path: Path | None = None,
    dump_path: Path | None = None,
    min_counts: dict[str, int] | None = None,
    datamine_snapshot: dict[str, Any] | None = None,
    use_datamine_overlay: bool = True,
    discovery_scan: bool = True,
) -> dict[str, Any]:
    ensure_directories()
    db_path = Path(db_path or DB_PATH)
    dump_path = Path(dump_path or (DATA_DIR / "pob2_dump.json"))
    floors = DEFAULT_MIN_COUNTS if min_counts is None else min_counts

    if not use_existing_dump or not dump_path.exists():
        # Dump to a unique temp file first so a crashed/partial dump never replaces the last good one.
        tmp_dump = _unique_sibling(dump_path, "dump")
        client = PoB2Client()
        try:
            client.call("dump_game_data", out_json_path=str(tmp_dump))
        except Exception:
            tmp_dump.unlink(missing_ok=True)
            raise
        finally:
            client.close()
        try:
            with open(tmp_dump, "r", encoding="utf-8") as f:
                json.load(f)
        except Exception:
            tmp_dump.unlink(missing_ok=True)
            raise
        os.replace(tmp_dump, dump_path)

    with open(dump_path, "r", encoding="utf-8") as f:
        dump = json.load(f)

    snapshot_overlay = datamine_snapshot
    if snapshot_overlay is None and use_datamine_overlay:
        snapshot_overlay = datamine.load_overlay()

    # Build into a unique temp database -> validate -> publish.
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = _unique_sibling(db_path, "build")
    conn = sqlite3.connect(str(tmp_db))
    conn.row_factory = sqlite3.Row
    try:
        populate_from_dump(
            conn,
            dump,
            pob2_commit=_get_pob2_commit(),
            datamine_snapshot=snapshot_overlay,
        )
        m_nodes, m_edges = build_interaction_graph(conn)
        info = get_patch_info(conn)
        info["counts"]["mechanic_nodes"] = m_nodes
        info["counts"]["mechanic_edges"] = m_edges
        low = {k: info["counts"].get(k, 0) for k, floor in floors.items() if info["counts"].get(k, 0) <= floor}
        if low:
            raise RuntimeError(f"Atomic DB validation failed: suspicious counts {low} (floors {floors})")
        if discovery_scan:
            # Mine unusual modifiers into the staging database and compare with the installed index
            # (opened read-only). A failed scan is reported, never fatal, and leaves no partial tables.
            info["discovery"] = discovery_mining.run_discovery_scan_safe(
                conn, previous_db=db_path if db_path.exists() else None
            )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.commit()
        check = conn.execute("PRAGMA quick_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"Atomic DB validation failed: quick_check={check}")
    except Exception:
        conn.close()
        _remove_db_files(tmp_db)
        raise
    conn.close()

    try:
        info["install_mode"] = _install_database(tmp_db, db_path)
    finally:
        _remove_db_files(tmp_db)
    return info


if __name__ == "__main__":
    info = build_index()
    print(json.dumps(info, indent=2))
