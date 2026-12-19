"""Persistent verified mechanics ledger (in-game test ground truths & PoE2 1.0 baselines)."""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poe2_mcp.config import LEDGER_PATH, ensure_directories

# Game patch the indexed PoB2 data targets (tree version 1_0). Used when a caller does not say which
# patch it is evaluating, so ledger findings from another major.minor patch never apply silently.
DEFAULT_GAME_PATCH = "1.0.0"

_MATCH_CONDITION_KEYS = {
    "passives",
    "uniques",
    "skills",
    "unparsed_substrings",
    "match_mode",
    "any_patch",
    "prerequisites",
}
_PREREQ_KEYS = {"passives", "uniques", "skills"}


_LIST_CONDITION_KEYS = ("passives", "uniques", "skills", "unparsed_substrings")


def _validate_str_list(value: Any, where: str) -> None:
    # A bare string must not be accepted: iterating it would match individual characters.
    if not isinstance(value, list):
        raise ValueError(f"{where} must be a list of strings, got {type(value).__name__}.")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{where} must contain only non-empty strings, got {item!r}.")


def validate_match_conditions(mc: dict[str, Any]) -> None:
    """Reject misspelled or unsupported match_conditions so a finding can never silently match nothing/everything."""
    if not isinstance(mc, dict):
        raise ValueError("match_conditions must be an object.")
    unknown = set(mc) - _MATCH_CONDITION_KEYS
    if unknown:
        raise ValueError(f"Unknown match_conditions keys {sorted(unknown)}; allowed: {sorted(_MATCH_CONDITION_KEYS)}.")
    for key in _LIST_CONDITION_KEYS:
        if key in mc:
            _validate_str_list(mc[key], f"match_conditions.{key}")
    mode = mc.get("match_mode", "any")
    if not isinstance(mode, str) or mode.lower() not in ("any", "all"):
        raise ValueError("match_conditions.match_mode must be 'any' or 'all'.")
    if "any_patch" in mc and not isinstance(mc["any_patch"], bool):
        raise ValueError("match_conditions.any_patch must be a boolean (true/false).")
    pre = mc.get("prerequisites")
    if pre is not None:
        if not isinstance(pre, dict):
            raise ValueError("match_conditions.prerequisites must be an object.")
        bad = set(pre) - _PREREQ_KEYS
        if bad:
            raise ValueError(f"Unknown prerequisites keys {sorted(bad)}; allowed: {sorted(_PREREQ_KEYS)}.")
        for key, val in pre.items():
            _validate_str_list(val, f"match_conditions.prerequisites.{key}")


def _item_name_matches(wanted: str, equipped: str) -> bool:
    """Exact item match; PoB2 names may be "Title, Base" so allow either comma-separated part."""
    w = wanted.strip().lower()
    if not w:
        return False
    if equipped == w:
        return True
    parts = [p.strip() for p in equipped.split(",")]
    return w in parts


class LedgerCorruptError(ValueError):
    """The ledger file exists but is not a valid ledger; it is never overwritten automatically."""


class LedgerLockTimeout(TimeoutError):
    """Another writer held the ledger lock for longer than the allowed wait."""


# How long a writer waits for another writer (thread or process) before giving up.
LOCK_TIMEOUT_SECONDS = 30.0
_LOCK_POLL_SECONDS = 0.01
# Windows refuses to replace or open a file for a moment while another handle has it open.
_SHARING_RETRY_SECONDS = 5.0

_registry_guard = threading.Lock()
_path_locks: dict[str, "_PathLock"] = {}


class _PathLock:
    """Re-entrant lock for one ledger path: a thread lock plus an OS lock on a sidecar file.

    The thread lock serializes writers inside this process; the sidecar ``<ledger>.lock`` file is
    locked with ``msvcrt``/``fcntl`` so independent processes serialize too. The OS lock is taken
    only by the outermost holder, so ``save_ledger`` may be called while ``record_finding`` holds it.
    The sidecar file is left in place on purpose: deleting lock files reopens the race.
    """

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = lock_file
        self.thread_lock = threading.RLock()
        self.depth = 0
        self.fd: int | None = None

    @contextlib.contextmanager
    def hold(self, timeout: float) -> Iterator[None]:
        deadline = time.monotonic() + timeout
        if not self.thread_lock.acquire(timeout=max(timeout, 0.0)):
            raise LedgerLockTimeout(f"Timed out after {timeout:.0f}s waiting for {self.lock_file}.")
        try:
            if self.depth == 0:
                self.fd = _acquire_os_lock(self.lock_file, deadline)
            self.depth += 1
            try:
                yield
            finally:
                self.depth -= 1
                if self.depth == 0 and self.fd is not None:
                    fd, self.fd = self.fd, None
                    _release_os_lock(fd)
        finally:
            self.thread_lock.release()


def _acquire_os_lock(lock_file: Path, deadline: float) -> int:
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError:
                if time.monotonic() >= deadline:
                    raise LedgerLockTimeout(f"Timed out waiting for another process holding {lock_file}.")
                time.sleep(_LOCK_POLL_SECONDS)
    except BaseException:
        os.close(fd)
        raise


def _release_os_lock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _resolve(ledger_path: Path | str | None) -> Path:
    # Not Path.resolve(): on Windows it resolves through an open handle and, while a writer is
    # replacing the file, can return the old file's "$Extend\$Deleted" path instead of the ledger.
    return Path(os.path.abspath(ledger_path or LEDGER_PATH))


@contextlib.contextmanager
def ledger_lock(ledger_path: Path | str | None = None, timeout: float | None = None) -> Iterator[Path]:
    """Hold the exclusive writer lock for a ledger across threads and processes; yields its path.

    Wrap a whole read-modify-write in it so no concurrent update is lost. Re-entrant per thread.
    """
    path = _resolve(ledger_path)
    key = os.path.normcase(str(path))
    with _registry_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = _path_locks[key] = _PathLock(path.with_name(path.name + ".lock"))
    with lock.hold(LOCK_TIMEOUT_SECONDS if timeout is None else timeout):
        yield path


def _retry_sharing(action, what: Path):
    """Run ``action`` and retry briefly on Windows sharing violations caused by concurrent handles."""
    deadline = time.monotonic() + _SHARING_RETRY_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if os.name != "nt" or time.monotonic() >= deadline:
                raise
            time.sleep(_LOCK_POLL_SECONDS)


_create_file_w = None


def _read_bytes_shared(path: Path) -> bytes | None:
    """Read a file's bytes; None when it does not exist.

    On Windows the file is opened with FILE_SHARE_DELETE, so a writer's atomic replace can succeed
    while readers have it open (Python's ``open`` would block the replace with "Access is denied").
    """
    if os.name != "nt":
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
    import ctypes
    import msvcrt
    from ctypes import wintypes

    global _create_file_w
    if _create_file_w is None:
        fn = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
        fn.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        fn.restype = wintypes.HANDLE
        _create_file_w = fn
    generic_read, share_all, open_existing, normal = 0x80000000, 0x7, 3, 0x80
    handle = _create_file_w(str(path), generic_read, share_all, None, open_existing, normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        err = ctypes.get_last_error()
        if err in (2, 3):  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
            return None
        raise ctypes.WinError(err)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except BaseException:
        ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise
    with os.fdopen(fd, "rb") as f:
        return f.read()


def _read_ledger_file(path: Path) -> dict[str, Any] | None:
    """Parse the ledger at ``path``; None when it does not exist. Malformed content raises."""
    raw = _retry_sharing(lambda: _read_bytes_shared(path), path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:  # JSONDecodeError and UnicodeDecodeError
        raise LedgerCorruptError(f"Ledger {path} is not valid JSON ({exc}); refusing to use or overwrite it.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries", []), list):
        raise LedgerCorruptError(
            f"Ledger {path} must be an object with an 'entries' list; refusing to use or overwrite it."
        )
    return data


def load_ledger(ledger_path: Path | None = None) -> dict[str, Any]:
    """Read the ledger. Writers replace the file atomically, so readers never see a partial write."""
    data = _read_ledger_file(_resolve(ledger_path))
    return {"version": 1, "entries": []} if data is None else data


def _replace(src: Path, dst: Path) -> None:
    """Atomically move ``src`` over ``dst``.

    On Windows, plain ``os.replace`` fails with "Access is denied" whenever a reader has ``dst``
    open, so a busy reader could starve writers. A POSIX-semantics rename (Windows 10 1809+, NTFS)
    replaces the name even while readers hold it open; readers keep reading the old contents.
    Falls back to ``os.replace`` where that is unavailable.
    """
    if os.name == "nt":
        try:
            if _posix_rename_windows(src, dst):
                return
        except OSError:
            pass
    os.replace(src, dst)


def _posix_rename_windows(src: Path, dst: Path) -> bool:
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    k32.SetFileInformationByHandle.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    name = str(dst)
    name_bytes = len(name.encode("utf-16-le"))

    class _RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", ctypes.c_wchar * (name_bytes // 2 + 1)),
        ]

    delete_access, share_all, open_existing, normal = 0x00010000, 0x7, 3, 0x80
    handle = k32.CreateFileW(str(src), delete_access, share_all, None, open_existing, normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _RenameInfo()
        info.Flags = 0x1 | 0x2  # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS
        info.RootDirectory = None
        info.FileNameLength = name_bytes
        info.FileName = name
        file_rename_info_ex = 22
        if not k32.SetFileInformationByHandle(handle, file_rename_info_ex, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return True
    finally:
        k32.CloseHandle(handle)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write to a temp file beside ``path``, flush it to disk, then atomically replace ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)  # serialize first: a bad value never touches the disk
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        _retry_sharing(lambda: _replace(tmp, path), path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def save_ledger(data: dict[str, Any], ledger_path: Path | None = None) -> None:
    """Replace the whole ledger atomically under the writer lock.

    For changes based on the current contents, hold ``ledger_lock`` around the load and the save
    (as ``record_finding`` does), otherwise a concurrent writer's update can be lost.
    """
    if ledger_path is None:
        ensure_directories()
    with ledger_lock(ledger_path) as path:
        _write_atomic(path, data)


def query_ledger(
    query: str = "",
    category: str | None = None,
    status: str | None = None,
    ledger_path: Path | None = None,
) -> list[dict[str, Any]]:
    data = load_ledger(ledger_path)
    entries = data.get("entries", [])
    q = (query or "").strip().lower()
    cat = (category or "").strip().lower()
    st = (status or "").strip().lower()

    results: list[dict[str, Any]] = []
    for e in entries:
        if cat and e.get("category", "").lower() != cat:
            continue
        if st and e.get("status", "").lower() != st:
            continue
        if q:
            hay = " ".join(
                [
                    e.get("id", ""),
                    e.get("title", ""),
                    e.get("details", ""),
                    e.get("category", ""),
                    " ".join(e.get("mechanics_tags", [])),
                ]
            ).lower()
            tokens = [t for t in re.findall(r"[a-z0-9_]+", q) if t]
            if tokens and not all(t in hay for t in tokens):
                continue
        results.append(e)
    return results


def record_finding(
    title: str,
    category: str,
    status: str,
    details: str,
    mechanics_tags: list[str] | None = None,
    patch: str = "1.0.0",
    match_conditions: dict[str, Any] | None = None,
    pob_custom_mods: list[str] | None = None,
    sandbox_override: dict[str, Any] | None = None,
    experiment_protocol: dict[str, Any] | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    if match_conditions is not None:
        validate_match_conditions(match_conditions)
    slug = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")[:64] or "finding"

    entry: dict[str, Any] = {
        "id": slug,
        "title": title.strip(),
        "category": category.strip(),
        "status": status.strip(),
        "patch": patch.strip(),
        "mechanics_tags": sorted({t.strip().lower() for t in (mechanics_tags or []) if t.strip()}),
        "details": details.strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if match_conditions is not None:
        entry["match_conditions"] = match_conditions
    if pob_custom_mods is not None:
        entry["pob_custom_mods"] = [str(m).strip() for m in pob_custom_mods if str(m).strip()]
    if sandbox_override is not None:
        entry["sandbox_override"] = sandbox_override
    if experiment_protocol is not None:
        entry["experiment_protocol"] = experiment_protocol

    if ledger_path is None:
        ensure_directories()
    # Hold the writer lock across the whole read-modify-write so concurrent findings are never lost.
    # A malformed existing ledger raises LedgerCorruptError here and is left untouched.
    with ledger_lock(ledger_path) as path:
        data = _read_ledger_file(path)
        if data is None:
            data = {"version": 1, "entries": []}
        entries = data.setdefault("entries", [])
        for idx, existing in enumerate(entries):
            if not isinstance(existing, dict):
                continue
            if existing.get("record_type") == "discovery":
                continue  # Research records have patch-specific identity, even when a legacy title matches.
            if str(existing.get("title", "")).casefold() == title.strip().casefold():
                merged = dict(existing)
                merged.update(entry)
                merged["id"] = existing.get("id") or slug
                if not mechanics_tags and existing.get("mechanics_tags"):
                    merged["mechanics_tags"] = existing["mechanics_tags"]
                entries[idx] = merged
                _write_atomic(path, data)
                return {"action": "updated", "entry": merged}

        # Distinct titles can share a truncated slug, especially long experiment names.
        taken = {e.get("id") for e in entries if isinstance(e, dict)}
        suffix = 1
        while entry["id"] in taken:
            suffix += 1
            tail = f"-{suffix}"
            entry["id"] = slug[:64 - len(tail)] + tail
        entries.append(entry)
        _write_atomic(path, data)
        return {"action": "created", "entry": entry}


def _patch_major_minor(patch_str: str | None) -> str:
    m = re.match(r"^\s*(\d+\.\d+)", str(patch_str or "").strip())
    return m.group(1) if m else ""


def match_ledger_entries(
    build_context: dict[str, Any],
    unparsed_lines: list[str] | None = None,
    ledger_path: Path | None = None,
    current_patch: str | None = None,
) -> list[dict[str, Any]]:
    """Return ledger entries whose `match_conditions` apply to this build context or unparsed mods.

    Strict rules: an entry only applies to the same major.minor patch as the evaluated build (missing
    current patch -> DEFAULT_GAME_PATCH; entries without a patch need ``any_patch``), every
    ``prerequisites`` item must be present, items match by exact name (not substring), and
    ``match_mode: all`` requires every listed condition bucket to hit.
    """
    data = load_ledger(ledger_path)
    cur_mm = _patch_major_minor(current_patch or build_context.get("patch") or DEFAULT_GAME_PATCH)
    alloc_nodes = {str(x).strip().lower() for x in (build_context.get("allocated_nodes") or []) if str(x).strip()}
    equipped_items = {str(x).strip().lower() for x in (build_context.get("equipped_items") or []) if str(x).strip()}
    socketed_gems = {str(x).strip().lower() for x in (build_context.get("socketed_gems") or []) if str(x).strip()}
    unparsed_lowers = [str(x).strip().lower() for x in (unparsed_lines or []) if str(x).strip()]

    matched: list[dict[str, Any]] = []
    for entry in data.get("entries", []):
        mc = entry.get("match_conditions")
        if not isinstance(mc, dict) or not mc:
            continue
        try:
            # Entries written before validation existed (or edited by hand) must not match by accident.
            validate_match_conditions(mc)
        except ValueError:
            continue

        entry_mm = _patch_major_minor(entry.get("patch"))
        if mc.get("any_patch") is not True and (not entry_mm or entry_mm != cur_mm):
            continue

        pre = mc.get("prerequisites") if isinstance(mc.get("prerequisites"), dict) else {}
        pre_ok = all(str(p).strip().lower() in alloc_nodes for p in (pre.get("passives") or []) if str(p).strip())
        pre_ok = pre_ok and all(
            any(_item_name_matches(str(u), eq) for eq in equipped_items)
            for u in (pre.get("uniques") or [])
            if str(u).strip()
        )
        pre_ok = pre_ok and all(str(s).strip().lower() in socketed_gems for s in (pre.get("skills") or []) if str(s).strip())
        if not pre_ok:
            continue

        matched_by: list[str] = []
        active_buckets = 0
        hit_buckets = 0

        passives = [str(p).strip() for p in (mc.get("passives") or []) if str(p).strip()]
        if passives:
            active_buckets += 1
            hits = [f"passive:{p}" for p in passives if p.lower() in alloc_nodes]
            if hits:
                hit_buckets += 1
                matched_by.extend(hits)

        uniques = [str(u).strip() for u in (mc.get("uniques") or []) if str(u).strip()]
        if uniques:
            active_buckets += 1
            hits = [
                f"unique:{u}"
                for u in uniques
                if any(_item_name_matches(u, eq) for eq in equipped_items)
            ]
            if hits:
                hit_buckets += 1
                matched_by.extend(hits)

        skills = [str(s).strip() for s in (mc.get("skills") or []) if str(s).strip()]
        if skills:
            active_buckets += 1
            hits = [f"skill:{s}" for s in skills if s.lower() in socketed_gems]
            if hits:
                hit_buckets += 1
                matched_by.extend(hits)

        subs = [str(sub).strip() for sub in (mc.get("unparsed_substrings") or []) if str(sub).strip()]
        if subs:
            active_buckets += 1
            hits = [
                f"unparsed:{sub}"
                for sub in subs
                if any(sub.lower() in line for line in unparsed_lowers)
            ]
            if hits:
                hit_buckets += 1
                matched_by.extend(hits)

        if active_buckets == 0 or not matched_by:
            continue
        if str(mc.get("match_mode", "any")).lower() == "all" and hit_buckets < active_buckets:
            continue

        enriched = dict(entry)
        enriched["matched_by"] = matched_by
        matched.append(enriched)

    return matched
