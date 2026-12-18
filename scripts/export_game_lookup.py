"""Maintainers only: refresh the small lookup file that ships with the project.

Players do not need this. It copies a few facts from the maintainer's local data snapshot (which gems still exist,
anoint recipes, id and icon names) so that a fresh install knows them without touching anyone's game files.
Run it after the snapshot and the index were refreshed for a new patch.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_mcp import datamine, db  # noqa: E402
from poe2_mcp.config import DATA_DIR  # noqa: E402

_GEM_KEYS = ("name", "granted_effect_id", "availability", "crafting_level", "is_lineage", "icon_path")


def build_lookup() -> dict:
    """Same shape as the snapshot, reduced to what the index uses and PoB2 does not supply."""
    snap = datamine.load_latest_snapshot()
    if not snap:
        raise SystemExit("No local data snapshot to export from.")
    with db.connect_db() as conn:
        gems = {r[0].strip().lower() for r in conn.execute("SELECT name FROM gems")}
        passives = {int(r[0]) for r in conn.execute("SELECT id FROM passives")}
        bases = {r[0].strip().lower() for r in conn.execute("SELECT name FROM bases")}
        uniques = {r[0].strip().lower() for r in conn.execute("SELECT name FROM uniques")}

    dump = json.loads((DATA_DIR / "pob2_dump.json").read_text(encoding="utf-8"))
    effects = {str(g.get("granted_effect_id") or "").strip().lower() for g in dump["gems"]} - {""}

    def low(row: dict, key: str) -> str:
        return str(row.get(key) or "").strip().lower()

    return {
        "source": "packaged",
        "schema_version": snap["schema_version"],
        "extracted_at": snap["extracted_at"],
        "latest_league_string": snap["latest_league_string"],
        "gems": [
            {k: g[k] for k in _GEM_KEYS if g.get(k)}
            for g in snap["gems"]
            if "availability" in g and (low(g, "name") in gems or low(g, "granted_effect_id") in effects)
        ],
        "passives": [{"graph_id": p["graph_id"], "id": p["id"]} for p in snap["passives"] if p.get("graph_id") in passives],
        "bases": [
            {k: b[k] for k in ("id", "name", "icon_path") if b.get(k)}
            for b in snap["bases"]
            if ("/Gem" in str(b.get("id")) and low(b, "name") in gems) or low(b, "name") in bases
        ],
        "uniques": [{"name": u["name"], "icon_path": u["icon_path"]} for u in snap["uniques"] if u.get("icon_path") and low(u, "name") in uniques],
        "anoint_recipes": {k: {"passive_id": v["passive_id"], "oils": v["oils"]} for k, v in snap["anoint_recipes"].items()},
    }


def main() -> None:
    data = build_lookup()
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace('},{', '},\n{')
    datamine.PACKAGED_LOOKUP.write_text(text + "\n", encoding="utf-8", newline="\n")
    print({k: len(v) for k, v in data.items() if isinstance(v, (list, dict))}, datamine.PACKAGED_LOOKUP.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
