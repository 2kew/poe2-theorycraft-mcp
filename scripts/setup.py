"""One-step installation: python scripts/setup.py

Creates .venv, installs the project, downloads the tested Path of Building 2 revision, builds the index, runs a test
simulation and prints the lines to paste into your AI app. Safe to run again, for example after `git pull`.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV = ROOT / ".venv"
PYTHON = VENV / "Scripts" / "python.exe"


def stop(text: str) -> None:
    raise SystemExit(f"\nSetup stopped: {text}")


def run(step: str, *cmd: str) -> None:
    print(f"\n== {step}", flush=True)
    if subprocess.run(cmd, cwd=ROOT, stdin=subprocess.DEVNULL).returncode:
        stop(f"'{step}' failed. The reason is printed above. Fix it and run this again; finished steps are quick.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Install PoE2 Theorycraft MCP.")
    parser.add_argument("--dev", action="store_true", help="also install the test tools")
    parser.add_argument("--no-mcp-json", action="store_true", help="do not write .mcp.json (used by Claude Code in this folder)")
    args = parser.parse_args()

    if sys.platform != "win32":
        stop("Windows is required, because the Path of Building 2 runtime used here is Windows only.")
    if sys.version_info < (3, 11) or struct.calcsize("P") != 8:
        stop(f"64-bit Python 3.11 or newer is required, this is {sys.version.split()[0]}. Get it from https://www.python.org/downloads/")
    if not shutil.which("git"):
        stop("Git is missing. Get it from https://git-scm.com/download/win and open a new window.")

    if not PYTHON.exists():
        run("Create the Python environment", sys.executable, "-m", "venv", str(VENV))
    run("Install the project", str(PYTHON), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-e", ".[dev]" if args.dev else ".")
    run("Download Path of Building 2 and build the index (about a minute)", str(PYTHON), "scripts/sync_pob2.py")
    run("Check the installation", str(PYTHON), "-m", "poe2_mcp.cli", "doctor")

    if not args.no_mcp_json and not (ROOT / ".mcp.json").exists():
        entry = {"command": PYTHON.as_posix(), "args": ["-m", "poe2_mcp.server"], "env": {"POE2_WORKSPACE": ROOT.as_posix()}}
        (ROOT / ".mcp.json").write_text(json.dumps({"mcpServers": {"poe2-theorycraft": entry}}, indent=2) + "\n", encoding="utf-8")
        print("\nWrote .mcp.json, so Claude Code finds the tools when you start it in this folder.")
    print("\nSetup is complete.\n", flush=True)
    subprocess.run([str(PYTHON), "-m", "poe2_mcp.cli", "connect"], cwd=ROOT)


if __name__ == "__main__":
    main()
