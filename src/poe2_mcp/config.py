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
DATA_DIR: Path = WORKSPACE_ROOT / "data"
DATAMINE_DIR: Path = Path(
    os.environ.get("POE2_DATAMINE_DIR", str(DATA_DIR / "datamine"))
).resolve()
DB_PATH: Path = Path(os.environ.get("POE2_DB_PATH", str(DATA_DIR / "poe2.db"))).resolve()
LEDGER_PATH: Path = Path(
    os.environ.get("POE2_LEDGER_PATH", str(DATA_DIR / "mechanics_ledger.json"))
).resolve()
GUIDES_DIR: Path = Path(os.environ.get("POE2_GUIDES_DIR", str(WORKSPACE_ROOT / "guides"))).resolve()
AGENT_PLAYBOOK_PATH: Path = WORKSPACE_ROOT / "AGENT_PLAYBOOK.md"
USER_POB2_BUILDS_DIR: Path = Path.home() / "Documents" / "Path of Building (PoE2)" / "Builds"


def ensure_directories() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATAMINE_DIR.mkdir(parents=True, exist_ok=True)
    GUIDES_DIR.mkdir(parents=True, exist_ok=True)
