"""Sync PathOfBuilding-PoE2 upstream data and rebuild the PoE2 knowledge index."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_mcp import datamine, db  # noqa: E402
from poe2_mcp.config import DB_PATH, POB2_DIR  # noqa: E402
from scripts.build_index import build_index  # noqa: E402


def sync_pob2(branch: str = "dev", refresh_datamine: bool = True) -> dict:
    if not (POB2_DIR / ".git").exists():
        POB2_DIR.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "--branch",
                branch,
                "--depth",
                "1",
                "--single-branch",
                "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git",
                str(POB2_DIR),
            ],
            check=True,
        )
    else:
        subprocess.run(
            ["git", "-C", str(POB2_DIR), "fetch", "--depth", "1", "origin", branch],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(POB2_DIR), "reset", "--hard", "FETCH_HEAD"],
            check=True,
        )

    if refresh_datamine:
        fresh = datamine.check_client_freshness()
        if fresh.get("client_detected") and fresh.get("needs_datamine") and DB_PATH.exists():
            with db.connect_db() as conn:
                datamine.datamine_local_client(conn, limit=5)

    return build_index(use_existing_dump=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync PathOfBuilding-PoE2 and rebuild PoE2 index.")
    parser.add_argument("--branch", default="dev", help="PoB2 branch to sync (default: dev)")
    args = parser.parse_args()
    info = sync_pob2(branch=args.branch)
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
