"""Install Path of Building 2 data and rebuild the index.

The default is the revision this project was tested with. `--branch dev` takes the newest upstream data instead, which can
be ahead of the checks in this project.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from poe2_mcp import datamine, db  # noqa: E402
from poe2_mcp.config import DB_PATH, POB2_DIR, POB2_REMOTE, TESTED_POB2_COMMIT  # noqa: E402
from poe2_mcp.health import CHOSEN_KEY, chosen_value  # noqa: E402


def checkout_pob2(branch: str = "tested") -> str:
    """Put vendor/pob2 on the tested revision, or on the newest commit of an upstream branch. Returns the short hash."""
    def git(*args: str, timeout: int = 900) -> str:
        res = subprocess.run(["git", "-C", str(POB2_DIR), *args], capture_output=True, text=True, timeout=timeout)
        if res.returncode:
            raise RuntimeError(f"git {args[0]} failed for Path of Building 2: {(res.stderr or res.stdout).strip()[-400:]}")
        return res.stdout.strip()

    if not (POB2_DIR / ".git").exists():
        POB2_DIR.mkdir(parents=True, exist_ok=True)
        git("init", "-q")
        git("remote", "add", "origin", POB2_REMOTE)
    have = subprocess.run(["git", "-C", str(POB2_DIR), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30).stdout.strip()
    if branch == "tested" and have == TESTED_POB2_COMMIT:
        return git("rev-parse", "--short", "HEAD")  # already there: leave the folder exactly as it is
    # Never throw away someone's own edits (POE2_POB2_DIR can point at a checkout the player works in).
    if have and git("status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError(
            f"{POB2_DIR} has changes of its own, so it was left alone. Commit or stash them there, or point POE2_POB2_DIR at another folder, and run setup again."
        )
    git("fetch", "--depth", "1", "origin", TESTED_POB2_COMMIT if branch == "tested" else branch)
    # Ignored files of the player's own (settings, builds) are never overwritten by a tracked file of the same name.
    git("checkout", "-q", "--no-overwrite-ignore", "--detach", TESTED_POB2_COMMIT if branch == "tested" else "FETCH_HEAD")
    if branch != "tested":
        git("config", CHOSEN_KEY, chosen_value(git("rev-parse", "HEAD")))  # so that this choice is not reported as an outdated install
    return git("rev-parse", "--short", "HEAD")


def sync_pob2(branch: str = "tested", refresh_datamine: bool = True) -> dict:
    from scripts.build_index import build_index

    checkout_pob2(branch)
    if refresh_datamine:
        fresh = datamine.check_client_freshness()
        if fresh.get("client_detected") and fresh.get("needs_datamine") and DB_PATH.exists():
            with db.connect_db() as conn:
                datamine.datamine_local_client(conn, limit=5)

    return build_index(use_existing_dump=False)


def main() -> None:
    parser = argparse.ArgumentParser(description="Install PathOfBuilding-PoE2 data and rebuild the PoE2 index.")
    parser.add_argument("--branch", default="tested", help="'tested' (default), or an upstream branch such as dev")
    args = parser.parse_args()
    print(json.dumps(sync_pob2(branch=args.branch), indent=2))


if __name__ == "__main__":
    main()
