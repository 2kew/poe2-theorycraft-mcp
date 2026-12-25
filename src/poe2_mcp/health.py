"""Is this installation complete? Used by `poe2-tc doctor`, setup and get_patch_info, so that a half-finished install is
reported to the player instead of quietly giving worse advice."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from poe2_mcp import item_classes
from poe2_mcp.config import DB_PATH, POB2_DIR, TESTED_POB2_COMMIT, TESTED_POB2_COMMIT_TIME, WORKSPACE_ROOT

_FIX = "Run `python scripts/setup.py` in the project folder."
_SYNC_FIX = "Call `sync_latest_patch()`, or run `python scripts/setup.py` in the project folder."
# scripts/sync_pob2.py writes chosen_value() here when someone asks for another branch than the tested revision.
CHOSEN_KEY = "poe2tc.chosen"


def chosen_value(head: str) -> str:
    """The choice holds for this version of the project only: an update that needs another PoB2 asks again."""
    return f"{head} instead of {TESTED_POB2_COMMIT}"


def _git(folder: Path, *args: str) -> str:
    """The command's output, or "" when git is missing or the command fails."""
    try:
        res = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def pob2_state(folder: Path | None = None) -> dict[str, str]:
    """Whether the installed PoB2 is one this project can work with: `state` and the short commit, `head`.

    tested; newer (than the tested commit) and chosen (another branch was asked for): deliberate, so left alone;
    outdated: the project was updated and PoB2 was not; unknown: no git to ask, but the files look right."""
    folder = Path(folder or POB2_DIR)
    # Without a repository of its own (a copied folder), git would answer for the project around it.
    head = _git(folder, "rev-parse", "HEAD") if (folder / ".git").exists() else ""
    if head == TESTED_POB2_COMMIT:
        state = "tested"
    elif not (folder / "src" / "Data" / "Bases" / "buckler.lua").is_file():
        state = "outdated"  # before 0.28: other item classes, and quest rewards as config inputs. Nothing here reads that.
    elif not head:
        state = "unknown"
    elif _git(folder, "config", "--get", CHOSEN_KEY) == chosen_value(head):
        state = "chosen"
    else:
        when = _git(folder, "show", "-s", "--format=%ct", "HEAD")
        state = "newer" if when.isdigit() and int(when) > TESTED_POB2_COMMIT_TIME else "outdated"
    return {"state": state, "head": head[:7]}


def missing_item_classes(conn: sqlite3.Connection) -> list[str]:
    """Item classes this project searches by that the index does not have: it was built from an older PoB2."""
    have = {r[0] for r in conn.execute("SELECT DISTINCT item_class FROM bases")}
    return [name for name in (*item_classes.SHIELDS, item_classes.QUARTERSTAFF) if name not in have]


def clear_data_caches() -> None:
    """Forget everything read from PoB2's files or the index, in every loaded module of this project.

    Found by looking, so that a new cache is not forgotten here: anything with `cache_clear`, dicts named `..._CACHE`, and
    variables named `..._cache`, where None means not read yet. Per-build notes (not game data) are named otherwise."""
    for name, module in list(sys.modules.items()):
        if not name.startswith("poe2_mcp.") or module is None:
            continue
        for attr, value in list(vars(module).items()):
            if callable(clear := getattr(value, "cache_clear", None)):
                clear()
            elif attr.endswith("_CACHE") and isinstance(value, dict):
                value.clear()
            elif attr.endswith("_cache") and not callable(value):
                setattr(module, attr, None)


def setup_problems() -> list[dict[str, str]]:
    """Fast checks only. Each problem says what it costs the player and how to fix it."""
    out: list[dict[str, str]] = []

    def add(what: str, effect: str, fix: str = _FIX) -> None:
        out.append({"problem": what, "effect": effect, "fix": fix})

    if sys.platform != "win32":
        add("This is not Windows.", "Builds cannot be simulated: the PoB2 runtime used here is Windows only.", "Use a Windows PC.")
    if not (POB2_DIR / "src" / "Data").is_dir():
        add("Path of Building 2 is not installed.", "No build can be simulated and gear cannot be checked.")
        return out
    from poe2_mcp import gear_validation

    try:
        gear_validation._load_data()
    except Exception as exc:
        add(f"Item data cannot be read ({type(exc).__name__}: {exc}).", "Impossible gear would not be noticed.")
    pob2 = pob2_state()
    if pob2["state"] == "outdated":
        add(f"Path of Building 2 ({pob2['head'] or 'unknown version'}) is older than the one this version of the project needs ({TESTED_POB2_COMMIT[:7]}).",
            "Quarterstaff and shield builds fail or are not found, and campaign rewards are counted wrongly.", _SYNC_FIX)
    if not DB_PATH.exists():
        add("The game data index is missing.", "Searches for gems, items and passives do not work.")
    elif pob2["state"] != "outdated" and (missing := _index_gaps()):
        add(f"The game data index was built from an older Path of Building 2: it has no {', '.join(missing)}.",
            "Searches and drafts for these items find nothing.", _SYNC_FIX)
    return out


def _index_gaps() -> list[str]:
    try:
        with closing(sqlite3.connect(f"{DB_PATH.as_uri()}?mode=ro", uri=True, timeout=5)) as conn:
            return missing_item_classes(conn)
    except sqlite3.Error:
        return []  # being rebuilt, or unreadable: the tools that open it say so


def notes() -> list[str]:
    """Things that are fine but worth knowing."""
    pob2 = pob2_state()
    if pob2["head"] and pob2["state"] in ("newer", "chosen"):
        return [f"PoB2 is at {pob2['head']}, but this version of the project was tested with {TESTED_POB2_COMMIT[:7]}."]
    return []


def mcp_entry() -> dict[str, Any]:
    return {"command": sys.executable.replace("\\", "/"), "args": ["-m", "poe2_mcp.server"], "env": {"POE2_WORKSPACE": WORKSPACE_ROOT.as_posix()}}


def connect_help() -> str:
    """How to add the server to the common AI apps, with this computer's real paths.

    The long limits are needed because checking a guide or finding upgrades can take a few minutes."""
    entry = mcp_entry()
    exe, root = entry["command"], entry["env"]["POE2_WORKSPACE"]
    toml = f'[mcp_servers.poe2-theorycraft]\ncommand = "{exe}"\nargs = ["-m", "poe2_mcp.server"]\nenv = {{ POE2_WORKSPACE = "{root}" }}\ntool_timeout_sec = 600'
    opencode = {"mcp": {"poe2-theorycraft": {"type": "local", "command": [exe, *entry["args"]], "environment": entry["env"], "enabled": True, "timeout": 600000}}}
    return "\n".join(
        [
            "CONNECT YOUR AI APP (pick the one you use, then restart it)",
            "",
            "Claude Code, from any folder:",
            f'  claude mcp add poe2-theorycraft -s user -e "POE2_WORKSPACE={root}" -- "{exe}" -m poe2_mcp.server',
            "",
            "Claude Desktop: Settings > Developer > Edit Config, and add:",
            json.dumps({"mcpServers": {"poe2-theorycraft": entry}}, indent=2),
            "",
            "Codex: add to ~/.codex/config.toml:",
            toml,
            "",
            "OpenCode: add to opencode.json:",
            json.dumps(opencode, indent=2),
            "",
            "THEN ASK, for example:",
            '  "I am new to PoE2. Make me a leveling guide for an easy, safe build."',
            '  "Make me an endgame guide for a Deadeye. I have about 50 exalted to spend."',
            '  "Look at my character and tell me the five best upgrades, cheapest first."',
        ]
    )


def doctor() -> dict[str, Any]:
    """Everything setup_problems checks, plus one real simulation."""
    problems = setup_problems()
    result: dict[str, Any] = {"ok": not problems, "problems": problems, "notes": notes()}
    if not problems:
        from poe2_mcp.pob_client import PoB2Client

        client = PoB2Client()
        try:
            stats = client.call("create_build", class_name="Ranger", level=10, name="Doctor")["stats"]
            result["simulation"] = f"works ({stats['character']['class_name']}, level {stats['character']['level']})"
        except Exception as exc:
            result["ok"] = False
            problems.append({"problem": f"The PoB2 worker failed: {exc}", "effect": "Builds cannot be simulated.", "fix": _FIX})
        finally:
            client.close()
    return result
