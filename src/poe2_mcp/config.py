"""Workspace, database, Path of Building 2, and user directory configuration."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_workspace_root() -> Path:
    env_root = os.environ.get("POE2_WORKSPACE")
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


WORKSPACE_ROOT: Path = resolve_workspace_root()
VENDOR_DIR: Path = WORKSPACE_ROOT / "vendor"
POB2_DIR: Path = Path(os.environ.get("POE2_POB2_DIR", str(VENDOR_DIR / "pob2"))).resolve()
POB2_SRC_DIR: Path = POB2_DIR / "src"
POB2_RUNTIME_DIR: Path = POB2_DIR / "runtime"
# The PoB2 revision this version of the project was tested with. Setup installs exactly this one.
TESTED_POB2_COMMIT = "cce19dded62c037ef570ebbcb7080dc18adb83cb"
TESTED_POB2_COMMIT_TIME = 1798120133  # its `git show -s --format=%ct`: a later commit was taken on purpose
POB2_REMOTE = "https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git"
DATA_DIR: Path = WORKSPACE_ROOT / "data"
DATAMINE_DIR: Path = Path(
    os.environ.get("POE2_DATAMINE_DIR", str(DATA_DIR / "datamine"))
).resolve()
DB_PATH: Path = Path(os.environ.get("POE2_DB_PATH", str(DATA_DIR / "poe2.db"))).resolve()
LEDGER_PATH: Path = Path(os.path.abspath(
    os.environ.get("POE2_LEDGER_PATH", str(DATA_DIR / "mechanics_ledger.json"))
))
GUIDES_DIR: Path = Path(os.environ.get("POE2_GUIDES_DIR", str(WORKSPACE_ROOT / "guides"))).resolve()
AGENT_PLAYBOOK_PATH: Path = WORKSPACE_ROOT / "AGENT_PLAYBOOK.md"
DEFAULT_USER_POB2_BUILDS_DIR: Path = (
    Path.home() / "Documents" / "Path of Building (PoE2)" / "Builds"
)
USER_POB2_BUILDS_DIR: Path = (
    Path(os.environ["POE2_BUILDS_DIR"].strip()).expanduser().resolve()
    if os.environ.get("POE2_BUILDS_DIR", "").strip()
    else DEFAULT_USER_POB2_BUILDS_DIR
)


def resolve_user_pob2_builds_dir() -> Path:
    """Resolve the PoB2 saved builds directory (POE2_BUILDS_DIR env override or USER_POB2_BUILDS_DIR)."""
    env_dir = os.environ.get("POE2_BUILDS_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return USER_POB2_BUILDS_DIR.expanduser().resolve()


def ensure_directories() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATAMINE_DIR.mkdir(parents=True, exist_ok=True)
    GUIDES_DIR.mkdir(parents=True, exist_ok=True)
