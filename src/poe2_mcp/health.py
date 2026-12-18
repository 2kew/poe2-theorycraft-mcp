"""Is this installation complete? Used by `poe2-tc doctor`, setup and get_patch_info, so that a half-finished install is
reported to the player instead of quietly giving worse advice."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

from poe2_mcp.config import DB_PATH, POB2_DIR, TESTED_POB2_COMMIT, WORKSPACE_ROOT

_FIX = "Run `python scripts/setup.py` in the project folder."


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
    if not DB_PATH.exists():
        add("The game data index is missing.", "Searches for gems, items and passives do not work.")
    return out


def notes() -> list[str]:
    """Things that are fine but worth knowing."""
    res = subprocess.run(["git", "-C", str(POB2_DIR), "rev-parse", "HEAD"], capture_output=True, text=True)
    head = res.stdout.strip()
    if head and head != TESTED_POB2_COMMIT:
        return [f"PoB2 is at {head[:7]}, but this version of the project was tested with {TESTED_POB2_COMMIT[:7]}."]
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
