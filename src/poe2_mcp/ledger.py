"""Persistent verified mechanics ledger (in-game test ground truths & PoE2 1.0 baselines)."""

from __future__ import annotations

import json
import re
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


def load_ledger(ledger_path: Path | None = None) -> dict[str, Any]:
    path = Path(ledger_path or LEDGER_PATH)
    if not path.exists():
        return {"version": 1, "entries": []}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_ledger(data: dict[str, Any], ledger_path: Path | None = None) -> None:
    ensure_directories()
    path = Path(ledger_path or LEDGER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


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
    data = load_ledger(ledger_path)
    entries = data.setdefault("entries", [])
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
        validate_match_conditions(match_conditions)
        entry["match_conditions"] = match_conditions
    if pob_custom_mods is not None:
        entry["pob_custom_mods"] = [str(m).strip() for m in pob_custom_mods if str(m).strip()]
    if sandbox_override is not None:
        entry["sandbox_override"] = sandbox_override
    if experiment_protocol is not None:
        entry["experiment_protocol"] = experiment_protocol

    for idx, existing in enumerate(entries):
        if existing.get("id") == slug or existing.get("title", "").lower() == title.strip().lower():
            merged = dict(existing)
            merged.update(entry)
            if not mechanics_tags and existing.get("mechanics_tags"):
                merged["mechanics_tags"] = existing["mechanics_tags"]
            entries[idx] = merged
            save_ledger(data, ledger_path)
            return {"action": "updated", "entry": merged}

    entries.append(entry)
    save_ledger(data, ledger_path)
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
