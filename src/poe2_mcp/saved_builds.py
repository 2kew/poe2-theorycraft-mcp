"""Read-only local Path of Building (PoE2) saved build discovery, safe XML validation, on-demand simulation, and background PoB refresh wiring."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import stat
from typing import Any, Callable
import xml.etree.ElementTree as ET

from poe2_mcp import config


MAX_BUILD_XML_BYTES: int = 10 * 1024 * 1024  # 10 MiB safety cap
VALID_POB_ROOT_TAGS: frozenset[str] = frozenset({"PathOfBuilding2"})
_FORBIDDEN_XML_TAGS: frozenset[str] = frozenset({"Accounts", "Account"})
_FORBIDDEN_XML_ATTRS: frozenset[str] = frozenset(
    {
        "lasttoken",
        "lastrefreshtoken",
        "sessionid",
        "poesessid",
        "password",
        "auth_token",
        "refresh_token",
    }
)
_FORBIDDEN_FILENAMES: frozenset[str] = frozenset({"settings.xml"})
_WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_DOCTYPE_OR_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_SENSITIVE_RESULT_KEYS: frozenset[str] = frozenset(
    {
        "xml",
        "raw_xml",
        "token",
        "auth_token",
        "lasttoken",
        "refresh_token",
        "lastrefreshtoken",
        "session_id",
        "sessionid",
        "poesessid",
        "cookie",
        "cookies",
        "password",
        "secret",
        "credentials",
        "traceback",
        "stacktrace",
        "account_hash",
        "lastaccounthash",
        "lastcharacterhash",
    }
)
_VALID_POB_REFRESH_ACTIONS: frozenset[str] = frozenset({"probe", "login", "list", "refresh"})

POB_SAVE_INSTRUCTIONS: str = (
    "No saved Path of Building (PoE2) builds were found. To create a local saved snapshot:\n"
    "1. Open Path of Building (PoE2) and go to Import/Export > Character Import.\n"
    "2. Sign in with your Path of Exile account using PoB2's built-in sign-in, then select your league and character.\n"
    "3. Click 'Passive Tree and Jewels' and 'Items and Skills' to import your character.\n"
    "4. Click Save to write the build XML to your PoB2 Builds folder "
    "(or set the POE2_BUILDS_DIR environment variable if you store saves in a custom folder).\n"
    "5. Re-run list_saved_builds (CLI: `poe2-tc saves`) and simulate_saved_build (CLI: `poe2-tc simulate-save NAME`)."
)


class SavedBuildError(ValueError):
    """Sanitized validation or read error for local saved PoB2 builds."""


def rounded(value: Any) -> Any:
    if isinstance(value, float):
        return round(value, 1 if abs(value) >= 1000 else 4)
    if isinstance(value, dict):
        return {k: rounded(v) for k, v in value.items()}
    if isinstance(value, list):
        return [rounded(v) for v in value]
    return value


def _compact_gem(gem: dict[str, Any]) -> dict[str, Any]:
    """Drop internal ids and default values. An active gem keeps `gem_id`, because some share a name."""
    drop = {"variant_id", "granted_effect_id"}
    if gem.get("support"):
        drop.add("gem_id")
    else:
        drop.add("support")
    if not gem.get("available_stat_sets"):
        drop |= {"stat_set_index", "stat_set_label"}
    defaults = {"enabled": True, "quality": 0, "count": 1}
    return {k: v for k, v in gem.items() if k not in drop and v is not None and not (k in defaults and v == defaults[k])}


def _compact_skill(group: dict[str, Any]) -> dict[str, Any]:
    defaults = {"enabled": True, "is_main": False, "main_active_skill": 1, "label": ""}
    out = {k: v for k, v in group.items() if v is not None and not (k in defaults and v == defaults[k])}
    out["gems"] = [_compact_gem(g) for g in group.get("gems") or []]
    return out


def compact_stats(stats: dict[str, Any], include_node_ids: bool = False, include_item_mods: bool = False) -> dict[str, Any]:
    """Return PoB2 build stats without internal ids, default values and excess decimals.

    Every editing tool replies with this, so its size decides how far a model with a small quota gets.
    """
    char = dict(stats.get("character", {}))
    if not include_node_ids:
        char = {k: v for k, v in char.items() if k != "allocated_node_ids"}
    out: dict[str, Any] = {
        "character": char,
        "offense": rounded(stats.get("offense", {})),
        "defense": rounded(stats.get("defense", {})),
        "attributes": stats.get("attributes", {}),
        "skills": [_compact_skill(g) for g in stats.get("skills", [])],
        "equipment": {
            slot: item if include_item_mods or not isinstance(item, dict) else {k: v for k, v in item.items() if k != "mods"}
            for slot, item in (stats.get("equipment") or {}).items()
        },
        "warnings": stats.get("warnings", []),
    }
    if stats.get("unused_slots"):
        out["unused_slots"] = stats["unused_slots"]
    if stats.get("inferred_base_flags"):
        out["inferred_base_flags"] = stats["inferred_base_flags"]
    for field in ("level_held", "measured_weapon_set", "weapon_set_note"):
        if stats.get(field) is not None:
            out[field] = stats[field]
    return out


def _format_utc_mtime(mtime: float) -> str:
    return (
        datetime.fromtimestamp(mtime, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or NTFS junction/mount-point (without rejecting cloud placeholders)."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True

    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None:
        try:
            if isjunction(path):
                return True
        except OSError:
            return True

    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True

    reparse_tag = getattr(st, "st_reparse_tag", 0)
    symlink_tag = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
    mount_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    if reparse_tag and reparse_tag in (symlink_tag, mount_tag):
        return True
    return False


def _resolve_builds_dir(builds_dir: Path | str | None = None) -> tuple[Path, str]:
    if builds_dir is not None:
        return Path(builds_dir).expanduser().resolve(), "explicit"
    env_dir = os.environ.get("POE2_BUILDS_DIR", "").strip()
    if env_dir:
        return config.resolve_user_pob2_builds_dir(), "POE2_BUILDS_DIR"
    return config.resolve_user_pob2_builds_dir(), "default"


def _validate_relative_build_name(name: str) -> tuple[list[str], str]:
    """Validate a build name relative to the builds directory; prevent traversal and absolute/device paths."""
    if not isinstance(name, str):
        raise SavedBuildError("Build name must be a non-empty string.")
    raw = name.strip()
    if not raw:
        raise SavedBuildError("Build name must be a non-empty string.")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in raw):
        raise SavedBuildError("Build name contains invalid control characters.")
    if ":" in raw or raw.startswith(("/", "\\")) or raw.endswith(("/", "\\")):
        raise SavedBuildError("Build name must be a relative build name inside the PoB2 builds folder.")
    if (
        Path(raw).is_absolute()
        or PureWindowsPath(raw).is_absolute()
        or PurePosixPath(raw).is_absolute()
    ):
        raise SavedBuildError("Absolute paths are not allowed; provide a relative build name.")

    segments = raw.replace("\\", "/").split("/")
    for seg in segments:
        if not seg or seg in (".", ".."):
            raise SavedBuildError("Path traversal and empty path segments are not allowed.")
        cleaned_seg = seg.rstrip(". ")
        if not cleaned_seg or cleaned_seg in (".", ".."):
            raise SavedBuildError("Invalid build path segment.")
        base_part = cleaned_seg.split(".", 1)[0].lower()
        if base_part in _WINDOWS_RESERVED_NAMES:
            raise SavedBuildError("Build name contains a reserved filesystem name.")

    last = segments[-1]
    if last.rstrip(". ").lower() in _FORBIDDEN_FILENAMES:
        raise SavedBuildError("Settings files are not valid saved builds.")

    if last.lower().endswith(".xml"):
        stem = last[:-4]
    else:
        stem = last

    if not stem or not stem.rstrip(". ") or stem.rstrip(". ").lower() == "settings":
        raise SavedBuildError("Invalid saved build name.")

    return segments[:-1], stem


def _parse_and_validate_build_xml(xml_text: str) -> dict[str, Any]:
    """Validate PoB2 build XML structure and extract only safe build header metadata."""
    if not xml_text or not xml_text.strip():
        raise SavedBuildError("Saved build file is empty.")
    if _DOCTYPE_OR_ENTITY_RE.search(xml_text):
        raise SavedBuildError("XML DOCTYPE/ENTITY declarations are not allowed in saved builds.")

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise SavedBuildError("Saved build file is not valid XML.") from exc

    if root.tag not in VALID_POB_ROOT_TAGS:
        raise SavedBuildError("File is not a valid Path of Building (PoE2) build XML.")

    build_elem = root.find("Build")
    if build_elem is None:
        raise SavedBuildError("XML does not contain a <Build> section.")

    for elem in root.iter():
        if elem.tag in _FORBIDDEN_XML_TAGS:
            raise SavedBuildError("Account/settings XML files cannot be loaded as builds.")
        for attr_key in elem.attrib:
            if attr_key.lower() in _FORBIDDEN_XML_ATTRS:
                raise SavedBuildError("XML contains disallowed account/credential fields.")

    raw_level = (build_elem.attrib.get("level") or "").strip()
    level: int | None = None
    if raw_level:
        try:
            parsed_level = int(raw_level)
            if 0 <= parsed_level <= 100:
                level = parsed_level
        except ValueError:
            level = None

    return {
        "class_name": str(build_elem.attrib.get("className") or ""),
        "ascendancy_name": str(build_elem.attrib.get("ascendClassName") or "None"),
        "level": level,
    }


def _read_validated_build_file(
    candidate: Path,
    root_resolved: Path,
) -> tuple[str, dict[str, Any], str, float, Path]:
    """Read, containment-check, and validate a single saved build XML file."""
    if _is_link_or_junction(candidate):
        raise SavedBuildError("Symlinks and directory junctions are not allowed in saved builds.")
    if candidate.name.lower() in _FORBIDDEN_FILENAMES or candidate.suffix.lower() != ".xml":
        raise SavedBuildError("Only saved PoB2 build .xml files can be read.")

    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise SavedBuildError("Saved build file was not found.") from exc
    except OSError as exc:
        raise SavedBuildError("Could not resolve saved build file.") from exc

    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise SavedBuildError("Saved build resolves outside the configured PoB2 builds directory.")

    try:
        with open(resolved, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise SavedBuildError("Saved build target is not a regular file.")
            raw_bytes = fh.read(MAX_BUILD_XML_BYTES + 1)
    except SavedBuildError:
        raise
    except OSError as exc:
        raise SavedBuildError("Could not read saved build file.") from exc

    if len(raw_bytes) > MAX_BUILD_XML_BYTES:
        raise SavedBuildError("Saved build XML exceeds the maximum allowed size.")

    try:
        xml_text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SavedBuildError("Saved build XML is not valid UTF-8 text.") from exc

    meta = _parse_and_validate_build_xml(xml_text)
    modified_utc = _format_utc_mtime(st.st_mtime)
    return xml_text, meta, modified_utc, st.st_mtime, resolved


def _canonical_name_and_folder(resolved_file: Path, root_resolved: Path) -> tuple[str, str]:
    rel = resolved_file.relative_to(root_resolved)
    rel_posix = rel.as_posix()
    canonical_name = rel_posix[:-4] if rel_posix.lower().endswith(".xml") else rel_posix
    rel_folder = rel.parent.as_posix()
    if rel_folder == ".":
        rel_folder = ""
    return canonical_name, rel_folder


def list_saved_builds(builds_dir: Path | str | None = None) -> dict[str, Any]:
    """List valid locally saved Path of Building (PoE2) build XML snapshots inside the configured builds folder."""
    root_dir, configured_via = _resolve_builds_dir(builds_dir)
    if not root_dir.exists() or not root_dir.is_dir():
        return {
            "ok": True,
            "status": "builds_dir_missing",
            "source": "saved_snapshot",
            "is_live": False,
            "builds_dir_configured_via": configured_via,
            "builds_dir_exists": False,
            "count": 0,
            "builds": [],
            "instructions": POB_SAVE_INSTRUCTIONS,
        }

    root_resolved = root_dir.resolve()
    entries: list[tuple[float, dict[str, Any]]] = []
    visited_dirs: set[tuple[int, int]] = set()
    stack: list[Path] = [root_resolved]

    while stack:
        current_dir = stack.pop()
        try:
            dir_stat = os.stat(current_dir)
        except OSError:
            continue
        dir_key = (dir_stat.st_dev, dir_stat.st_ino)
        if dir_key in visited_dirs:
            continue
        visited_dirs.add(dir_key)

        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    if _is_link_or_junction(entry_path):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            resolved_sub = entry_path.resolve(strict=True)
                            if resolved_sub.is_relative_to(root_resolved) and resolved_sub != root_resolved:
                                stack.append(resolved_sub)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue

                    if entry_path.suffix.lower() != ".xml" or entry_path.name.lower() in _FORBIDDEN_FILENAMES:
                        continue

                    try:
                        _xml_text, meta, modified_utc, mtime_f, resolved_file = _read_validated_build_file(
                            entry_path, root_resolved
                        )
                    except (SavedBuildError, OSError):
                        continue

                    canonical_name, rel_folder = _canonical_name_and_folder(resolved_file, root_resolved)
                    entries.append(
                        (
                            mtime_f,
                            {
                                "name": canonical_name,
                                "folder": rel_folder,
                                "class_name": meta["class_name"],
                                "ascendancy_name": meta["ascendancy_name"],
                                "level": meta["level"],
                                "modified_utc": modified_utc,
                                "source": "saved_snapshot",
                                "is_live": False,
                            },
                        )
                    )
        except OSError:
            continue

    entries.sort(key=lambda pair: (-pair[0], pair[1]["name"].lower()))
    builds = [item for _, item in entries]

    if not builds:
        return {
            "ok": True,
            "status": "empty",
            "source": "saved_snapshot",
            "is_live": False,
            "builds_dir_configured_via": configured_via,
            "builds_dir_exists": True,
            "count": 0,
            "builds": [],
            "instructions": POB_SAVE_INSTRUCTIONS,
        }

    return {
        "ok": True,
        "status": "ok",
        "source": "saved_snapshot",
        "is_live": False,
        "builds_dir_configured_via": configured_via,
        "builds_dir_exists": True,
        "count": len(builds),
        "builds": builds,
        "snapshot_notice": (
            "These entries are locally saved Path of Building (PoE2) XML snapshots, not live Path of Exile 2 character data. "
            "To update a snapshot, re-import and Save in Path of Building (PoE2), then run simulate_saved_build again."
        ),
    }


def _resolve_target_build_file(name: str, root_resolved: Path) -> Path:
    parent_parts, stem = _validate_relative_build_name(name)
    current = root_resolved
    for part in parent_parts:
        next_dir = current / part
        if _is_link_or_junction(next_dir):
            raise SavedBuildError("Symlinks and directory junctions are not allowed in saved builds.")
        current = next_dir

    candidate = current / f"{stem}.xml"
    if _is_link_or_junction(candidate):
        raise SavedBuildError("Symlinks and directory junctions are not allowed in saved builds.")

    if not candidate.exists() and os.name != "nt":
        alt_candidate = current / f"{stem}.XML"
        if _is_link_or_junction(alt_candidate):
            raise SavedBuildError("Symlinks and directory junctions are not allowed in saved builds.")
        if alt_candidate.exists():
            candidate = alt_candidate

    if not candidate.exists():
        raise SavedBuildError("not_found")

    return candidate


def simulate_saved_build(
    name: str,
    *,
    client: Any | None = None,
    client_factory: Callable[[], Any] | None = None,
    close_client: bool = False,
    builds_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Re-read a locally saved PoB2 build XML from disk and simulate it into a fresh worker build_id."""
    try:
        parent_parts, stem = _validate_relative_build_name(name)
    except SavedBuildError as exc:
        return {
            "ok": False,
            "status": "invalid_name",
            "source": "saved_snapshot",
            "is_live": False,
            "error": str(exc),
        }

    requested_label = "/".join([*parent_parts, stem])
    root_dir, _configured_via = _resolve_builds_dir(builds_dir)
    if not root_dir.exists() or not root_dir.is_dir():
        return {
            "ok": False,
            "status": "builds_dir_missing",
            "source": "saved_snapshot",
            "is_live": False,
            "error": "Path of Building (PoE2) builds directory was not found.",
            "instructions": POB_SAVE_INSTRUCTIONS,
        }

    root_resolved = root_dir.resolve()
    try:
        candidate = _resolve_target_build_file(name, root_resolved)
    except SavedBuildError as exc:
        if str(exc) == "not_found":
            listing = list_saved_builds(builds_dir=root_resolved)
            out: dict[str, Any] = {
                "ok": False,
                "status": "not_found",
                "source": "saved_snapshot",
                "is_live": False,
                "error": (
                    f"Saved build '{requested_label}' was not found. "
                    "Run list_saved_builds (CLI: `poe2-tc saves`) to see available saves."
                ),
            }
            if listing.get("count", 0) == 0:
                out["instructions"] = POB_SAVE_INSTRUCTIONS
            return out
        return {
            "ok": False,
            "status": "invalid_path",
            "source": "saved_snapshot",
            "is_live": False,
            "error": str(exc),
        }

    try:
        xml_text, _meta, modified_utc, _mtime_f, resolved_file = _read_validated_build_file(
            candidate, root_resolved
        )
    except SavedBuildError as exc:
        return {
            "ok": False,
            "status": "invalid_build_xml",
            "source": "saved_snapshot",
            "is_live": False,
            "error": str(exc),
        }

    canonical_name, rel_folder = _canonical_name_and_folder(resolved_file, root_resolved)

    active_client = client
    created_here = False
    try:
        if active_client is None:
            if client_factory is None:
                from poe2_mcp.pob_client import PoB2Client

                active_client = PoB2Client()
                created_here = True
            else:
                active_client = client_factory()
                created_here = close_client
        # Always omit build_id so the worker allocates a brand-new build_id on every request.
        imp = active_client.call("import_build", code_or_xml=xml_text, name=canonical_name)
        if not isinstance(imp, dict) or not imp.get("build_id") or not isinstance(imp.get("stats"), dict):
            raise SavedBuildError("Invalid PoB2 import response.")
    except Exception:
        return {
            "ok": False,
            "status": "simulation_error",
            "source": "saved_snapshot",
            "is_live": False,
            "name": canonical_name,
            "folder": rel_folder,
            "modified_utc": modified_utc,
            "error": "Failed to simulate the saved build in the PoB2 worker.",
        }
    finally:
        if (close_client or created_here) and active_client is not None and client is None:
            try:
                active_client.close()
            except Exception:
                pass

    return {
        "ok": True,
        "name": canonical_name,
        "folder": rel_folder,
        "source": "saved_snapshot",
        "is_live": False,
        "modified_utc": modified_utc,
        "build_id": imp["build_id"],
        "stats": compact_stats(imp["stats"], include_item_mods=True),
        "snapshot_notice": (
            f"Simulated from locally saved PoB2 XML snapshot '{canonical_name}' "
            f"(modified {modified_utc}), not live Path of Exile 2 character data. "
            "Re-import and Save in PoB2, then run simulate_saved_build again to refresh."
        ),
    }


def _sanitize_result_value(value: Any) -> Any:
    """Recursively strip sensitive keys (raw XML, tokens, session IDs, tracebacks) from dicts."""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k).lower() in _SENSITIVE_RESULT_KEYS:
                continue
            cleaned[k] = _sanitize_result_value(v)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_result_value(item) for item in value]
    return value


def run_pob_refresh_action(action: str, name: str = "") -> dict[str, Any]:
    """Lazily delegate probe/login/list/refresh actions to sibling `poe2_mcp.pob_refresh.run`."""
    if action not in _VALID_POB_REFRESH_ACTIONS:
        return {
            "ok": False,
            "action": str(action),
            "error": "Invalid PoB refresh action. Expected one of: probe, login, list, refresh.",
        }

    clean_name = ""
    if action == "refresh":
        if not isinstance(name, str) or not name.strip():
            return {
                "ok": False,
                "action": "refresh",
                "error": "Character name must be a non-empty string for refresh.",
            }
        clean_name = name.strip()
        if len(clean_name) > 128:
            return {"ok": False, "action": action, "error": "Character name must be at most 128 characters."}
        if any(ord(ch) < 32 or ch == "\x7f" for ch in clean_name):
            return {
                "ok": False,
                "action": "refresh",
                "error": "Character name contains invalid control characters.",
            }

    try:
        pob_refresh_mod = importlib.import_module("poe2_mcp.pob_refresh")
    except ModuleNotFoundError as exc:
        if exc.name in ("poe2_mcp.pob_refresh", "pob_refresh"):
            return {
                "ok": False,
                "action": action,
                "error": "Background PoB2 refresh module (poe2_mcp.pob_refresh) is not available.",
            }
        return {
            "ok": False,
            "action": action,
            "error": "Background PoB2 refresh failed due to a missing dependency.",
        }
    except Exception:
        return {
            "ok": False,
            "action": action,
            "error": "Background PoB2 refresh module could not be loaded.",
        }

    run_fn = getattr(pob_refresh_mod, "run", None)
    if not callable(run_fn):
        return {
            "ok": False,
            "action": action,
            "error": "Background PoB2 refresh module does not expose a callable run(action, name='') function.",
        }

    try:
        raw_res = run_fn(action, name=clean_name)
    except Exception:
        return {
            "ok": False,
            "action": action,
            "error": f"Background PoB2 refresh action '{action}' failed.",
        }

    if not isinstance(raw_res, dict):
        return {
            "ok": False,
            "action": action,
            "error": f"Background PoB2 refresh action '{action}' returned an invalid response.",
        }

    is_failure_or_signin = (
        raw_res.get("ok") is False
        or bool(raw_res.get("sign_in_required"))
        or raw_res.get("status") == "sign_in_required"
        or bool(raw_res.get("error"))
    )

    out = _sanitize_result_value(raw_res)

    if action == "refresh" and not is_failure_or_signin:
        bid = raw_res.get("build_id")
        stats = out.get("stats")
        if not isinstance(bid, str) or not bid.strip() or not isinstance(stats, dict):
            return {
                "ok": False,
                "action": "refresh",
                "error": "Background PoB2 refresh succeeded without a valid build_id and stats.",
            }
        out["build_id"] = bid.strip()
        out["stats"] = compact_stats(stats, include_item_mods=True)

    return out
