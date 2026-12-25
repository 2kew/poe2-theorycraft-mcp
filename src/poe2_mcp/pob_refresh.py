"""One-shot, isolated portable Path of Building 2 launcher for Windows.

Manages a private copy of vendored PoB2 under ``%LOCALAPPDATA%\\PoE2Theorycraft\\PoBPortable``
with tracked ``runtime`` and ``src`` (omitting ``Export``) merged into a single directory
without ``installed.cfg`` or ``manifest.xml`` so PoB2 runs strictly in portable mode with its
own independent settings.

Security & isolation invariants:
- Never modifies ``vendor/pob2`` or any user-installed Path of Building 2 directory.
- Never opens, reads, or copies ``Settings.xml``, tokens, credentials, or user builds.
- Makes zero direct PoE OAuth/API network calls; all network/auth work stays inside PoB2.
- Non-login actions run on a private Windows desktop (without calling ``SwitchDesktop``)
  and with hidden startup so the user's desktop and open PoB2 windows stay untouched.
- Explicit ``login`` runs with hidden startup on the user's desktop so PoB2 can launch the
  native browser sign-in flow.
- Enforces single-flight execution via in-process and cross-process locking.
- Cleans only the three known output files (``tc-result.json``, ``tc-build.xml``,
  ``poe_api_response.json``) in the isolated directory before launch and in ``finally``.
- Never logs raw PoB/API outputs or returns raw XML, credentials, or account identifiers.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from poe2_mcp import quest_rewards
from poe2_mcp.config import POB2_DIR
from poe2_mcp.pob_client import get_pob_client

VALID_ACTIONS: tuple[str, ...] = ("probe", "login", "list", "refresh")
SOURCE_TAG = "pob2_portable"

PORTABLE_SUBDIR = Path("PoE2Theorycraft") / "PoBPortable"
POB_EXE_SOURCE_NAME = "Path{space}of{space}Building-PoE2.exe"
POB_EXE_NAME = "Path of Building-PoE2.exe"

RESULT_FILENAME = "tc-result.json"
BUILD_XML_FILENAME = "tc-build.xml"
API_RESPONSE_FILENAME = "poe_api_response.json"
KNOWN_OUTPUT_FILES: tuple[str, ...] = (
    RESULT_FILENAME,
    BUILD_XML_FILENAME,
    API_RESPONSE_FILENAME,
)

LOCK_FILENAME = ".tc-refresh.lock"
ADDON_FILENAME = "pob_refresh.lua"
ADDON_BEGIN_MARKER = "-- === BEGIN POE2_MCP POB_REFRESH ADDON ==="
ADDON_END_MARKER = "-- === END POE2_MCP POB_REFRESH ADDON ==="

# Let the add-on return a phase-specific error before the launcher stops PoB.
# Allow startup/exit overhead plus INIT and AUTH_CHECK, then 35s per fetch.
# Login may need a second list request if the existing sign-in was rejected.
_INITIAL_BUDGET = 20.0 + 25.0 + 15.0
DEFAULT_TIMEOUTS: dict[str, float] = {
    "probe": _INITIAL_BUDGET,
    "list": _INITIAL_BUDGET + 35.0,
    "refresh": _INITIAL_BUDGET + 2 * 35.0,
    "login": _INITIAL_BUDGET + 2 * 35.0 + 150.0,
}

MAX_RESULT_BYTES = 2 * 1024 * 1024
MAX_XML_BYTES = 20 * 1024 * 1024

_SAFE_ERROR_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_SIGN_IN_ERROR_CODES = frozenset(
    {
        "sign_in_required",
        "auth_required",
        "not_signed_in",
        "token_expired",
        "unauthorized",
        "no_auth_token",
    }
)

_FORBIDDEN_COPY_NAMES = frozenset(
    {
        "settings.xml",
        "installed.cfg",
        "manifest.xml",
        "manifest.cfg",
        "manifest-updated.xml",
        "first.run",
        "poe_api_response.json",
        "tc-result.json",
        "tc-build.xml",
        "imgui.ini",
        "simplegraphic.log",
        ".gitignore",
        ".gitattributes",
        LOCK_FILENAME.lower(),
    }
)

_FORBIDDEN_COPY_DIRS = frozenset(
    {
        "export",
        "builds",
        "screenshots",
        ".git",
        ".vs",
        ".vscode",
        ".idea",
        "__pycache__",
    }
)

_FORBIDDEN_COPY_EXTS = frozenset({".cfg", ".log", ".bak", ".lnk"})

_FORBIDDEN_PORTABLE_MODE_FILES: tuple[str, ...] = (
    "installed.cfg",
    "manifest.xml",
    "manifest.cfg",
    "first.run",
)

_ALLOWED_STAT_SECTIONS: tuple[str, ...] = (
    "character",
    "offense",
    "defense",
    "attributes",
    "skills",
    "equipment",
    "warnings",
)

_LOCKS_GUARD = threading.Lock()
_IN_PROCESS_LOCKS: dict[Path, threading.Lock] = {}


class _AlreadyRunningError(RuntimeError):
    """Raised internally when another isolated PoB2 operation holds the lock."""


class _StagingError(RuntimeError):
    """Raised internally with a safe error code when portable PoB staging fails."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class LaunchOutcome:
    """Sanitized process execution metadata (contains no raw process output)."""

    exit_code: int | None
    timed_out: bool
    used_private_desktop: bool


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_portable_dir() -> Path:
    """Return the dedicated private portable PoB2 directory under LOCALAPPDATA."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else (Path.home() / "AppData" / "Local")
    return (base / PORTABLE_SUBDIR).resolve()


def get_addon_path() -> Path:
    """Return the sibling ``pob_refresh.lua`` addon path."""
    return Path(__file__).resolve().with_name(ADDON_FILENAME)


def _validate_action_and_name(action: str, name: str) -> tuple[str, str]:
    if not isinstance(action, str):
        raise ValueError("Action must be a string.")
    clean_action = action.strip().lower()
    if clean_action not in VALID_ACTIONS:
        raise ValueError(
            f"Unsupported PoB refresh action {action!r}. Expected one of: {', '.join(VALID_ACTIONS)}."
        )
    if not isinstance(name, str):
        raise ValueError("Character name must be a string.")
    if _CONTROL_CHARS_RE.search(name):
        raise ValueError("Character name contains invalid control characters.")
    clean_name = name.strip()
    if clean_action == "refresh" and not clean_name:
        raise ValueError("Character name is required for 'refresh' action.")
    if len(clean_name) > 128:
        raise ValueError("Character name exceeds maximum allowed length.")
    return clean_action, clean_name


def _sanitize_error_code(raw: Any, default: str = "pob_error") -> str:
    if not isinstance(raw, str):
        return default
    candidate = raw.strip().lower()
    if _SAFE_ERROR_CODE_RE.fullmatch(candidate):
        return candidate
    return default


def _sanitize_short_text(raw: Any, max_len: int = 128) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len]


def _sanitize_level(raw: Any) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 200 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
        return val if 0 <= val <= 200 else None
    return None


def _sanitize_characters(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        char_name = _sanitize_short_text(entry.get("name"))
        if not char_name:
            continue
        char_class = _sanitize_short_text(entry.get("class") or entry.get("className"))
        char_league = _sanitize_short_text(entry.get("league"))
        char_level = _sanitize_level(entry.get("level"))
        result.append(
            {
                "name": char_name,
                "level": char_level,
                "class": char_class,
                "league": char_league,
            }
        )
    return result


_FORBIDDEN_CHARACTER_STAT_KEYS = frozenset(
    {
        "allocated_node_ids",
        "account",
        "account_name",
        "accountname",
        "token",
        "access_token",
        "refresh_token",
        "session_id",
        "sessionid",
        "poesessid",
        "credentials",
        "xml",
        "pob_code",
    }
)


def _sanitize_stats(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _ALLOWED_STAT_SECTIONS:
        if key not in raw:
            continue
        val = raw[key]
        if key == "character" and isinstance(val, dict):
            out["character"] = {
                k: v
                for k, v in val.items()
                if str(k).lower() not in _FORBIDDEN_CHARACTER_STAT_KEYS
            }
        else:
            out[key] = val
    if raw.get("inferred_base_flags"):
        out["inferred_base_flags"] = raw["inferred_base_flags"]
    return out


def _plain_mod_text(raw: Any) -> str:
    """One mod line without the game's ``[Key|Shown text]`` markup."""
    text = re.sub(r"\[(?:[^\[\]|]*\|)?([^\[\]|]*)\]", r"\1", str(raw or ""))
    return " ".join(text.split())[:300]


def _import_problems(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """What the live import had to guess or leave out: structured, and as plain warnings."""
    if not isinstance(raw, dict):
        return {}, []
    notes: dict[str, Any] = {}
    warnings: list[str] = []

    quests = raw.get("quest_rewards")
    if isinstance(quests, dict):
        assumed = [
            {"quest": _plain_mod_text(q.get("quest")), "reward": _plain_mod_text(q.get("reward"))}
            for q in quests.get("assumed") or [] if isinstance(q, dict)
        ]
        unknown = [_plain_mod_text(q) for q in quests.get("unknown_choices") or []]
        notes["quest_rewards"] = {"assumed_done": assumed, "unknown_choices": unknown}
        text = "The game's character service did not send the campaign rewards, so they were filled in by level."
        if assumed:
            text += " Counted as done: " + "; ".join(f"{q['reward']} from {q['quest']}" for q in assumed) + "."
        if unknown:
            text += (
                " Rewards where the player picks one are NOT counted, because the pick is unknown: "
                + "; ".join(unknown) + ". Ask the player what they picked before judging resistances, life or charm slots."
            )
        warnings.append(text)

    items = [i for i in raw.get("dropped_items") or [] if isinstance(i, dict)]
    if items:
        notes["items_not_imported"] = []
        for item in items:
            entry = {
                "slot": _plain_mod_text(item.get("slot")),
                "name": ", ".join(x for x in (_plain_mod_text(item.get("name")), _plain_mod_text(item.get("base"))) if x),
                "mods": [_plain_mod_text(m) for m in item.get("mods") or []],
            }
            notes["items_not_imported"].append(entry)
            warnings.append(
                f"The character wears {entry['name']}, but Path of Building cannot import it, so nothing it gives is in "
                f"these numbers: {'; '.join(entry['mods']) or 'no mod lines were sent'}."
            )

    passives = raw.get("dropped_passives")
    if isinstance(passives, dict) and int(passives.get("missing") or 0) > 0:
        sent, missing, gone = (int(passives.get(k) or 0) for k in ("sent", "missing", "not_in_tree"))
        notes["passives_not_loaded"] = {"in_game": sent, "not_loaded": missing, "not_in_current_tree": gone}
        if ids := [int(i) for i in passives.get("ids") or [] if str(i).isdigit()]:
            notes["passives_not_loaded"]["node_ids"] = ids
        one = missing == 1
        warnings.append(
            f"The character has {sent} passives allocated in the game, but {missing} of them {'is' if one else 'are'} not in this build"
            + (f" ({gone} {'is' if gone == 1 else 'are'} not in PoB2's passive tree, which can lag behind the game's)" if gone else "")
            + f". Every number here, and any count of unspent points, is without {'it' if one else 'them'}. Tell the player, and ask them to "
            "check the tree in game before acting on passive, attribute or Spirit advice."
        )
    if (unconnected := int(raw.get("unconnected_passives") or 0)) > 0:
        notes["passives_kept_unconnected"] = unconnected
        warnings.append(
            f"PoB2's tree cannot link {unconnected} of the character's passives to its start, because the game's tree differs from it. "
            "They are kept and counted here, as the game has them. The Path of Building app would drop them if this build is opened there."
        )

    hands = [h for h in raw.get("empty_main_hands") or [] if isinstance(h, dict) and h.get("set") in (1, 2)]
    if hands:
        notes["weapon_sets_without_main_hand"] = [
            {"set": h["set"], "assumed_shared": h.get("filled") is True} for h in hands
        ]
        for hand in hands:
            number = hand["set"]
            start = f"Weapon Set {number} came through with an off hand but no main hand weapon. "
            warnings.append(
                start + f"The main hand weapon of Set {3 - number} was put in both sets, because a weapon worn in both is "
                "sent only once. If the player holds something else there, equip that instead."
                if hand.get("filled") is True else
                start + f"Damage for attacks used on Set {number} is far too low here. Ask the player what they hold "
                "there and equip it before judging those skills."
            )
    return notes, warnings


def _sign_in_required_response(
    action: str,
    timestamp: str,
    *,
    ok: bool = False,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "ok": ok,
        "action": action,
        "sign_in_required": True,
        "next_action": "pob_login",
        "message": (
            "Path of Building 2 sign-in is required in the isolated portable instance. "
            "Run `pob_login` to complete browser sign-in through PoB2."
        ),
        "timestamp": timestamp,
        "source": SOURCE_TAG,
    }
    if ok:
        resp["signed_in"] = False
    else:
        resp["error"] = "sign_in_required"
    return resp


def _error_response(
    action: str,
    code: str,
    message: str,
    timestamp: str | None = None,
    *,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "ok": False,
        "action": action,
        "error": _sanitize_error_code(code),
        "message": message,
        "timestamp": timestamp or _utc_now_iso(),
        "source": SOURCE_TAG,
    }
    if extra:
        resp.update(extra)
    return resp


def _message_for_error(code: str, action: str) -> str:
    messages = {
        "character_not_found": "The requested character was not found in PoB2.",
        "cancelled": "The PoB2 sign-in flow was cancelled.",
        "rate_limited": "Path of Exile API rate limit reached; retry shortly.",
        "network_error": "PoB2 could not reach the Path of Exile API.",
        "export_failed": "PoB2 failed to export the refreshed character build.",
        "save_build_failed": "PoB2 failed to save the refreshed build export.",
        "login_failed": "PoB2 sign-in did not complete.",
        "auth_failed": "PoB2 sign-in did not complete.",
        "auth_timeout": "PoB2 sign-in timed out before completing.",
        "profile_private": "Your Path of Exile profile or characters tab appears to be private.",
        "private_desktop_failed": (
            "Could not create a private Windows desktop for off-screen PoB2 execution; "
            "refusing to launch on the interactive desktop."
        ),
        "timeout": f"Isolated PoB2 '{action}' timed out.",
    }
    return messages.get(code, f"Isolated PoB2 '{action}' failed with error '{code}'.")


def _is_allowed_vendor_relpath(section: str, rel_parts: tuple[str, ...]) -> bool:
    if section not in ("runtime", "src") or not rel_parts:
        return False
    for part in rel_parts:
        if not part or part in (".", "..") or ":" in part or "\\" in part or "/" in part:
            return False
    lower_parts = tuple(p.lower() for p in rel_parts)
    if section == "src" and lower_parts[0] == "export":
        return False
    if any(p in _FORBIDDEN_COPY_DIRS for p in lower_parts[:-1]):
        return False
    filename = lower_parts[-1]
    if filename in _FORBIDDEN_COPY_NAMES:
        return False
    if filename.endswith("_currency_values.json"):
        return False
    if Path(filename).suffix.lower() in _FORBIDDEN_COPY_EXTS:
        return False
    return True


def _enumerate_vendor_files(pob2_dir: Path) -> list[tuple[Path, Path]]:
    """Return ``(src_file, dst_rel_path)`` for tracked ``runtime`` and ``src`` files.

    Uses ``git ls-files`` when ``pob2_dir`` is a git repository so untracked settings,
    account files, builds, or logs can never be copied. Falls back to filtered walking
    only for non-git directories (such as packaged trees or test fixtures), while always
    enforcing the strict denylist and omitting ``src/Export`` and ``src/Launch.lua``.
    """
    pob2_resolved = pob2_dir.resolve()
    runtime_dir = pob2_resolved / "runtime"
    src_dir = pob2_resolved / "src"
    if not runtime_dir.is_dir() or not src_dir.is_dir():
        raise _StagingError(
            "pob2_missing",
            "Vendored PoB2 runtime or src directory is missing.",
        )

    raw_entries: list[tuple[str, tuple[str, ...]]] = []
    if (pob2_resolved / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(pob2_resolved), "ls-files", "-z", "--", "runtime", "src"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=15.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _StagingError(
                "vendor_inventory_failed",
                "Failed to enumerate tracked files from vendored PoB2 repository.",
            ) from exc
        if proc.returncode != 0:
            raise _StagingError(
                "vendor_inventory_failed",
                "Failed to enumerate tracked files from vendored PoB2 repository.",
            )
        for raw_bytes in proc.stdout.split(b"\x00"):
            if not raw_bytes:
                continue
            rel_str = raw_bytes.decode("utf-8", errors="surrogateescape")
            parts = tuple(p for p in rel_str.replace("\\", "/").split("/") if p)
            if len(parts) < 2 or parts[0] not in ("runtime", "src"):
                continue
            raw_entries.append((parts[0], parts[1:]))
    else:
        for section, root_dir in (("runtime", runtime_dir), ("src", src_dir)):
            for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
                cur_dir = Path(dirpath)
                rel_dir = cur_dir.relative_to(root_dir)
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d.lower() not in _FORBIDDEN_COPY_DIRS
                    and not (section == "src" and len(rel_dir.parts) == 0 and d.lower() == "export")
                    and not (cur_dir / d).is_symlink()
                ]
                for fn in filenames:
                    rel_parts = rel_dir.parts + (fn,)
                    raw_entries.append((section, rel_parts))

    file_pairs: list[tuple[Path, Path]] = []
    seen_dsts: set[str] = set()
    for section, rel_parts in raw_entries:
        if not _is_allowed_vendor_relpath(section, rel_parts):
            continue
        if section == "src" and len(rel_parts) == 1 and rel_parts[0].lower() == "launch.lua":
            # Launch.lua is assembled separately from vendor Launch.lua + sibling pob_refresh.lua.
            continue

        src_path = pob2_resolved / section / Path(*rel_parts)
        if src_path.is_symlink() or not src_path.is_file():
            continue
        try:
            src_real = src_path.resolve(strict=True)
            src_real.relative_to(pob2_resolved)
        except (OSError, ValueError):
            continue

        if section == "runtime":
            dst_parts = tuple(p.replace("{space}", " ") for p in rel_parts)
        else:
            dst_parts = rel_parts
        dst_rel = Path(*dst_parts)
        dst_key = str(dst_rel).lower()
        if dst_key in seen_dsts:
            raise _StagingError(
                "staging_collision",
                "Unexpected filename collision between vendored PoB2 runtime and src.",
            )
        seen_dsts.add(dst_key)
        file_pairs.append((src_real, dst_rel))

    return file_pairs


def _needs_copy(src: Path, dst: Path) -> bool:
    if dst.is_symlink() or not dst.is_file():
        return True
    try:
        s_stat = src.stat()
        d_stat = dst.stat()
    except OSError:
        return True
    if s_stat.st_size != d_stat.st_size:
        return True
    return abs(s_stat.st_mtime_ns - d_stat.st_mtime_ns) >= 1_000_000


def _write_launch_lua_with_addon(
    vendor_launch_path: Path,
    addon_path: Path,
    dst_launch_path: Path,
) -> None:
    if not vendor_launch_path.is_file():
        raise _StagingError("pob2_missing", "Vendored PoB2 Launch.lua is missing.")
    if not addon_path.is_file():
        raise _StagingError(
            "addon_missing",
            f"Required PoB2 refresh Lua addon '{ADDON_FILENAME}' was not found.",
        )

    base_text = vendor_launch_path.read_text(encoding="utf-8")
    addon_text = quest_rewards.LUA + addon_path.read_text(encoding="utf-8")
    combined_bytes = (
        f"{base_text.rstrip()}\n\n"
        f"{ADDON_BEGIN_MARKER}\n"
        f"{addon_text.rstrip()}\n"
        f"{ADDON_END_MARKER}\n"
    ).encode("utf-8")

    if dst_launch_path.is_file() and not dst_launch_path.is_symlink():
        try:
            if dst_launch_path.read_bytes() == combined_bytes:
                return
        except OSError:
            pass

    tmp_path = dst_launch_path.parent / f".Launch.lua.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        tmp_path.write_bytes(combined_bytes)
        os.replace(tmp_path, dst_launch_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def ensure_portable_pob(
    portable_dir: Path | None = None,
    pob2_dir: Path | None = None,
    addon_path: Path | None = None,
) -> Path:
    """Synchronize tracked vendored PoB2 files into the isolated portable directory.

    Preserves portable PoB2's own independent ``Settings.xml`` and any PoB-managed files
    across invocations. Never opens or reads ``Settings.xml`` or modifies ``vendor/pob2``.
    Returns the path to the isolated ``Path of Building-PoE2.exe``.
    """
    dst_root = (portable_dir or get_portable_dir()).resolve()
    src_root = (pob2_dir or POB2_DIR).resolve()
    lua_addon = (addon_path or get_addon_path()).resolve()

    vendor_launch = src_root / "src" / "Launch.lua"
    if not vendor_launch.is_file():
        raise _StagingError("pob2_missing", "Vendored PoB2 source tree is incomplete.")
    if not lua_addon.is_file():
        raise _StagingError(
            "addon_missing",
            f"Required PoB2 refresh Lua addon '{ADDON_FILENAME}' was not found.",
        )

    file_pairs = _enumerate_vendor_files(src_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    # Guarantee portable/standalone mode: never allow installed.cfg, manifest.*, or first.run.
    for forbidden_name in _FORBIDDEN_PORTABLE_MODE_FILES + (POB_EXE_SOURCE_NAME,):
        candidate = dst_root / forbidden_name
        if candidate.is_symlink() or candidate.is_file():
            try:
                candidate.unlink()
            except OSError as exc:
                raise _StagingError(
                    "staging_failed",
                    "Failed to enforce isolated portable mode in portable PoB2 directory.",
                ) from exc

    for src_file, dst_rel in file_pairs:
        dst_file = dst_root / dst_rel
        # Defend against path escape.
        try:
            dst_file.resolve().relative_to(dst_root)
        except ValueError as exc:
            raise _StagingError("staging_failed", "Invalid staging destination path.") from exc
        if _needs_copy(src_file, dst_file):
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            if dst_file.is_symlink():
                dst_file.unlink()
            shutil.copy2(src_file, dst_file)

    _write_launch_lua_with_addon(vendor_launch, lua_addon, dst_root / "Launch.lua")

    exe_path = dst_root / POB_EXE_NAME
    if not exe_path.is_file():
        raise _StagingError(
            "pob2_missing",
            f"Isolated PoB2 executable '{POB_EXE_NAME}' was not staged from vendored runtime.",
        )
    return exe_path


def _clean_known_outputs(portable_dir: Path, *, strict: bool) -> None:
    """Delete ONLY the three known output files inside ``portable_dir``."""
    root = portable_dir.resolve()
    for filename in KNOWN_OUTPUT_FILES:
        target = root / filename
        if not (target.exists() or target.is_symlink()):
            continue
        try:
            target.unlink()
        except OSError:
            if strict:
                raise


def _get_thread_lock(portable_dir: Path) -> threading.Lock:
    key = portable_dir.resolve()
    with _LOCKS_GUARD:
        lock = _IN_PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _IN_PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _acquire_portable_lock(portable_dir: Path) -> Iterator[None]:
    """Enforce non-blocking single-flight execution across threads and processes."""
    root = portable_dir.resolve()
    t_lock = _get_thread_lock(root)
    if not t_lock.acquire(blocking=False):
        raise _AlreadyRunningError("Another isolated PoB2 refresh operation is already running.")

    fd: int | None = None
    locked_os = False
    try:
        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / LOCK_FILENAME
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"1")
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise _AlreadyRunningError(
                    "Another isolated PoB2 refresh operation is already running."
                ) from exc
            locked_os = True
        yield
    finally:
        if fd is not None:
            if locked_os and sys.platform == "win32":
                try:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        t_lock.release()


def _current_window_station_name(win32service: Any) -> str:
    try:
        hwinsta = win32service.GetProcessWindowStation()
        name = win32service.GetUserObjectInformation(hwinsta, win32service.UOI_NAME)
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    return "WinSta0"


def _build_child_env(action: str, character_name: str) -> dict[str, str]:
    # PoB needs the Windows user environment, not the MCP host's API keys.
    allowed = {
        "ALLUSERSPROFILE", "APPDATA", "COMSPEC", "HOMEDRIVE", "HOMEPATH",
        "LOCALAPPDATA", "PATH", "PATHEXT", "PROGRAMDATA", "PROGRAMFILES",
        "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMDRIVE", "SYSTEMROOT",
        "TEMP", "TMP", "USERPROFILE", "USERNAME", "WINDIR",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "CURL_CA_BUNDLE", "SSL_CERT_FILE",
        "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
        "PUBLIC", "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    }
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env["POE2_POB_ACTION"] = action
    if action == "refresh":
        env["POE2_POB_CHARACTER"] = character_name
    return env


def _launch_portable_pob(
    exe_path: Path,
    portable_dir: Path,
    *,
    action: str,
    character_name: str,
    timeout_s: float,
) -> LaunchOutcome:
    """Launch isolated portable PoB2 on Windows and wait until exit or timeout.

    - Non-login actions (``probe``, ``list``, ``refresh``) run on a newly created private
      Windows desktop (``CreateDesktop`` + ``STARTUPINFO.lpDesktop``, never calling
      ``SwitchDesktop``) with ``SW_HIDE`` and a ``KILL_ON_JOB_CLOSE`` Job Object.
    - Explicit ``login`` runs on the current interactive desktop with ``SW_HIDE`` and
      without a kill-on-close Job Object so PoB2 can launch the user's native browser
      sign-in prompt and leave the browser intact on exit.
    """
    if sys.platform != "win32":
        raise _StagingError("windows_only", "Isolated portable PoB2 launcher requires Windows.")

    try:
        import pywintypes
        import win32api
        import win32con
        import win32event
        import win32job
        import win32process
        import win32service
    except ImportError as exc:
        raise _StagingError(
            "pywin32_unavailable",
            "pywin32 is required to launch isolated portable PoB2 on Windows.",
        ) from exc

    use_private_desktop = action != "login"
    hdesk = None
    hjob = None
    hproc = None
    hthread = None
    actually_used_private_desktop = False

    si = win32process.STARTUPINFO()
    si.dwFlags = win32con.STARTF_USESHOWWINDOW
    si.wShowWindow = win32con.SW_HIDE

    if use_private_desktop:
        desk_name = f"PoE2TC_{uuid.uuid4().hex[:12]}"
        try:
            hdesk = win32service.CreateDesktop(desk_name, 0, win32con.MAXIMUM_ALLOWED, None)
            if not hdesk:
                raise OSError("CreateDesktop returned null handle")
            winsta = _current_window_station_name(win32service)
            si.lpDesktop = f"{winsta}\\{desk_name}"
            actually_used_private_desktop = True
        except (pywintypes.error, OSError) as exc:
            if hdesk is not None:
                try:
                    hdesk.CloseDesktop()
                except Exception:
                    pass
            raise _StagingError(
                "private_desktop_failed",
                (
                    "Could not create a private Windows desktop for off-screen PoB2 execution; "
                    "refusing to launch on the interactive desktop."
                ),
            ) from exc

    env = _build_child_env(action, character_name)
    exe_str = str(exe_path.resolve())
    cwd_str = str(portable_dir.resolve())

    creation_flags = win32con.CREATE_NEW_PROCESS_GROUP | win32con.CREATE_UNICODE_ENVIRONMENT
    if use_private_desktop:
        creation_flags |= win32con.CREATE_SUSPENDED
        try:
            hjob = win32job.CreateJobObject(None, "")
            info = win32job.QueryInformationJobObject(
                hjob, win32job.JobObjectExtendedLimitInformation
            )
            info["BasicLimitInformation"]["LimitFlags"] |= (
                win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            )
            win32job.SetInformationJobObject(
                hjob, win32job.JobObjectExtendedLimitInformation, info
            )
        except (pywintypes.error, OSError) as exc:
            if hjob is not None:
                try:
                    win32api.CloseHandle(hjob)
                except Exception:
                    pass
            hdesk.CloseDesktop()
            raise _StagingError("job_failed", "Could not create an isolated PoB2 process job.") from exc

    timed_out = False
    exit_code: int | None = None
    try:
        try:
            hproc, hthread, _pid, _tid = win32process.CreateProcess(
                exe_str,
                f'"{exe_str}"',
                None,
                None,
                False,
                creation_flags,
                env,
                cwd_str,
                si,
            )
        except (pywintypes.error, OSError) as exc:
            raise _StagingError("launch_failed", "Failed to start isolated portable PoB2.") from exc

        try:
            if use_private_desktop:
                win32job.AssignProcessToJobObject(hjob, hproc)
                win32process.ResumeThread(hthread)

            deadline = time.monotonic() + max(0.5, float(timeout_s))
            while True:
                remaining_ms = int((deadline - time.monotonic()) * 1000.0)
                if remaining_ms <= 0:
                    timed_out = True
                    break
                wait_slice = min(remaining_ms, 250)
                rc = win32event.WaitForSingleObject(hproc, wait_slice)
                if rc == win32event.WAIT_OBJECT_0:
                    break
        except (pywintypes.error, OSError) as exc:
            _terminate_process_handles(win32job, win32process, win32event, hjob, hproc)
            raise _StagingError("launch_failed", "Could not run isolated PoB2.") from exc
        except BaseException:
            _terminate_process_handles(win32job, win32process, win32event, hjob, hproc)
            raise

        if timed_out:
            _terminate_process_handles(win32job, win32process, win32event, hjob, hproc)
        else:
            try:
                exit_code = int(win32process.GetExitCodeProcess(hproc))
            except Exception:
                exit_code = None

        return LaunchOutcome(
            exit_code=exit_code,
            timed_out=timed_out,
            used_private_desktop=actually_used_private_desktop,
        )
    finally:
        if hthread is not None:
            try:
                win32api.CloseHandle(hthread)
            except Exception:
                pass
        if hproc is not None:
            try:
                win32api.CloseHandle(hproc)
            except Exception:
                pass
        if hjob is not None:
            try:
                win32api.CloseHandle(hjob)
            except Exception:
                pass
        if hdesk is not None:
            try:
                hdesk.CloseDesktop()
            except Exception:
                pass


def _terminate_process_handles(
    win32job: Any,
    win32process: Any,
    win32event: Any,
    hjob: Any,
    hproc: Any,
) -> None:
    if hjob is not None:
        try:
            win32job.TerminateJobObject(hjob, 1)
        except Exception:
            pass
    if hproc is not None:
        try:
            win32process.TerminateProcess(hproc, 1)
        except Exception:
            pass
        try:
            win32event.WaitForSingleObject(hproc, 5000)
        except Exception:
            pass


def _read_result_json(portable_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read and parse ``tc-result.json`` safely. Returns ``(payload, error_code)``."""
    path = portable_dir.resolve() / RESULT_FILENAME
    if path.is_symlink():
        return None, "invalid_result"
    if not path.is_file():
        return None, None
    try:
        if path.stat().st_size > MAX_RESULT_BYTES:
            return None, "invalid_result"
        raw_text = path.read_text(encoding="utf-8")
    except OSError:
        return None, "invalid_result"
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        return None, "invalid_result"
    if not isinstance(parsed, dict):
        return None, "invalid_result"
    return parsed, None


def _read_build_xml(portable_dir: Path) -> str | None:
    """Read ``tc-build.xml`` safely into memory. Returns XML text or ``None``."""
    path = portable_dir.resolve() / BUILD_XML_FILENAME
    if path.is_symlink() or not path.is_file():
        return None
    try:
        size = path.stat().st_size
        if size <= 0 or size > MAX_XML_BYTES:
            return None
        xml_text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    stripped = xml_text.strip()
    if not stripped or "<PathOfBuilding" not in stripped[:512]:
        return None
    return stripped


def _run_impl(
    action: str,
    name: str = "",
    *,
    portable_dir: Path | None = None,
    pob2_dir: Path | None = None,
    addon_path: Path | None = None,
    timeout_s: float | None = None,
    launcher: Callable[..., LaunchOutcome] | None = None,
    client_getter: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    clean_action, clean_name = _validate_action_and_name(action, name)
    ts = _utc_now_iso()

    if launcher is None and sys.platform != "win32":
        return _error_response(
            clean_action,
            "windows_only",
            "Isolated portable PoB2 launcher is only supported on Windows.",
            ts,
        )

    dst_dir = (portable_dir or get_portable_dir()).resolve()
    effective_timeout = float(
        timeout_s if timeout_s is not None else DEFAULT_TIMEOUTS[clean_action]
    )
    launch_fn = launcher or _launch_portable_pob

    xml_text: str | None = None
    payload: dict[str, Any] | None = None
    read_err: str | None = None
    outcome: LaunchOutcome | None = None

    try:
        with _acquire_portable_lock(dst_dir):
            exe_path = ensure_portable_pob(
                portable_dir=dst_dir,
                pob2_dir=pob2_dir,
                addon_path=addon_path,
            )

            # Remove any stale outputs strictly before launching so previous runs cannot leak.
            try:
                _clean_known_outputs(dst_dir, strict=True)
            except OSError:
                return _error_response(
                    clean_action,
                    "cleanup_failed",
                    "Could not clear previous temporary output files in isolated PoB2 directory.",
                    ts,
                )

            try:
                outcome = launch_fn(
                    exe_path,
                    dst_dir,
                    action=clean_action,
                    character_name=clean_name,
                    timeout_s=effective_timeout,
                )
                if not outcome.timed_out:
                    payload, read_err = _read_result_json(dst_dir)
                    if (
                        clean_action == "refresh"
                        and payload is not None
                        and payload.get("ok") is True
                        and payload.get("sign_in_required") is not True
                    ):
                        xml_text = _read_build_xml(dst_dir)
            finally:
                # Always remove known outputs (including poe_api_response.json & tc-build.xml).
                _clean_known_outputs(dst_dir, strict=False)
    except _AlreadyRunningError:
        return _error_response(
            clean_action,
            "already_running",
            "Another isolated PoB2 refresh operation is already running. Wait for it to finish and retry.",
            ts,
        )
    except _StagingError as exc:
        return _error_response(clean_action, exc.code, exc.message, ts)
    except (OSError, UnicodeError):
        return _error_response(
            clean_action, "portable_io_error",
            "Could not read or write the isolated PoB2 files. Check permissions and available disk space.",
            ts,
        )

    ts = _utc_now_iso()

    assert outcome is not None
    if outcome.timed_out:
        return _error_response(
            clean_action,
            "timeout",
            f"Isolated PoB2 '{clean_action}' timed out after {int(effective_timeout)}s.",
            ts,
        )

    if read_err is not None:
        return _error_response(
            clean_action,
            read_err,
            "Isolated PoB2 wrote a malformed result payload.",
            ts,
        )

    if payload is None:
        err_code = "no_result" if outcome.exit_code == 0 else "pob_crashed"
        return _error_response(
            clean_action,
            err_code,
            "Isolated PoB2 exited without producing a result.",
            ts,
            extra={"exit_code": outcome.exit_code} if outcome.exit_code is not None else None,
        )

    ok_flag = payload.get("ok")
    if not isinstance(ok_flag, bool):
        return _error_response(
            clean_action,
            "invalid_result",
            "Isolated PoB2 result payload is missing a boolean 'ok' status.",
            ts,
        )

    sign_in_flag = payload.get("sign_in_required") is True
    raw_error_code = _sanitize_error_code(payload.get("error")) if not ok_flag else ""

    if not ok_flag:
        if sign_in_flag or raw_error_code in _SIGN_IN_ERROR_CODES:
            return _sign_in_required_response(clean_action, ts, ok=False)
        return _error_response(
            clean_action,
            raw_error_code,
            _message_for_error(raw_error_code, clean_action),
            ts,
            extra={"sign_in_required": False},
        )

    # ok_flag is True
    if clean_action == "probe":
        raw_sign_in = payload.get("sign_in_required")
        if not isinstance(raw_sign_in, bool):
            return _error_response(
                "probe",
                "invalid_result",
                "Isolated PoB2 probe result is missing a boolean 'sign_in_required' status.",
                ts,
            )
        if raw_sign_in:
            return _sign_in_required_response("probe", ts, ok=True)
        return {
            "ok": True,
            "action": "probe",
            "signed_in": True,
            "sign_in_required": False,
            "timestamp": ts,
            "source": SOURCE_TAG,
        }

    if sign_in_flag:
        return _sign_in_required_response(clean_action, ts, ok=False)

    if clean_action == "login":
        resp: dict[str, Any] = {
            "ok": True,
            "action": "login",
            "signed_in": True,
            "sign_in_required": False,
            "timestamp": ts,
            "source": SOURCE_TAG,
        }
        if isinstance(payload.get("characters"), list):
            chars = _sanitize_characters(payload.get("characters"))
            resp["characters"] = chars
            resp["count"] = len(chars)
        return resp

    if clean_action == "list":
        if not isinstance(payload.get("characters"), list):
            return _error_response(
                "list",
                "invalid_result",
                "Isolated PoB2 list result is missing a character list.",
                ts,
            )
        chars = _sanitize_characters(payload.get("characters"))
        return {
            "ok": True,
            "action": "list",
            "sign_in_required": False,
            "characters": chars,
            "count": len(chars),
            "timestamp": ts,
            "source": SOURCE_TAG,
        }

    # clean_action == "refresh"
    if not xml_text:
        return _error_response(
            "refresh",
            "missing_build_xml",
            "Isolated PoB2 reported success but did not produce a valid build XML export.",
            ts,
        )

    get_client = client_getter or get_pob_client
    try:
        imported = get_client().call("import_build", code_or_xml=xml_text, name=clean_name, keep_unlinked=True)
    except Exception:
        return _error_response(
            "refresh",
            "import_failed",
            "Refreshed build was exported by PoB2 but could not be imported into the PoB2 worker.",
            ts,
        )

    if not isinstance(imported, dict) or not imported.get("build_id") or not isinstance(imported.get("stats"), dict):
        return _error_response(
            "refresh",
            "import_failed",
            "PoB2 worker returned an invalid import response.",
            ts,
        )

    notes, import_warnings = _import_problems(payload.get("import_notes"))
    response: dict[str, Any] = {
        "ok": True,
        "action": "refresh",
        "sign_in_required": False,
        "character": clean_name,
        "build_id": str(imported["build_id"]),
        "stats": _sanitize_stats(imported.get("stats")),
        "timestamp": ts,
        "source": SOURCE_TAG,
    }
    league = next((c["league"] for c in _sanitize_characters(payload.get("characters")) if c["name"] == clean_name), None)
    if league:
        response["league"] = league
    if import_warnings:
        response["import_warnings"] = import_warnings
        response["import_notes"] = notes
    return response


def run(action: str, name: str = "") -> dict[str, Any]:
    """Run a one-shot isolated portable PoB2 action: ``probe``, ``login``, ``list``, or ``refresh``.

    Returns a strictly sanitized dictionary containing no raw XML, credentials, or
    account identifiers. For ``refresh``, imports the exported character into the
    headless PoB2 worker via ``get_pob_client().call('import_build', ...)`` and returns
    the fresh ``build_id``, sanitized ``stats``, ``timestamp``, and ``source``.
    """
    return _run_impl(action, name)
