"""Structured build-discovery records kept in the mechanics ledger.

A discovery is research: a combination of uniques, passives, supports and skills that seemed to do
something useful, with its requirements, cheapest cost, measured gain, setup, how to reproduce it,
limitations and where the evidence came from. Records live in the same ledger file as the older
findings (``ledger.py``), under the same cross-process writer lock, so older readers keep working.

Rules this module enforces:

* Nothing is written unless the caller passes ``confirm_write=True``, hypotheses included.
* A record is keyed by ``<key>@<patch>``: the same discovery on another patch is a separate record,
  so a new patch never overwrites what was found on an older one.
* Discovery records never carry ``match_conditions``, ``pob_custom_mods`` or ``sandbox_override``,
  so the ledger matcher and sandbox never apply them to a build as stat overrides.
* Raw build data (PoB XML, share or guide codes) and personal data (accounts, emails, tokens, local
  folder paths) are refused.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poe2_mcp import ledger, privacy
from poe2_mcp.config import ensure_directories

SCHEMA_VERSION = 1
RECORD_TYPE = "discovery"

STATUSES: dict[str, str] = {
    "unverified": "An idea or reading of the game text; nothing measured yet.",
    "pob_tested": "Measured in PoB2 (or the project's simulator); not yet seen working in the game.",
    "confirmed_in_game": "Reproduced in the game client on the stated patch.",
    "disproved": "Tested and found not to work (or no longer to work) on the stated patch.",
}

# Old ledger statuses and common spellings, mapped onto the four evidence levels.
STATUS_ALIASES: dict[str, str] = {
    "unverified": "unverified",
    "hypothesis": "unverified",
    "untested": "unverified",
    "needs_ingame_test": "unverified",
    "needs_ingame_test_per_combo": "unverified",
    "pob_tested": "pob_tested",
    "pob2_tested": "pob_tested",
    "pob_verified": "pob_tested",
    "tested_in_pob": "pob_tested",
    "confirmed_in_game": "confirmed_in_game",
    "confirmed": "confirmed_in_game",
    "in_game_confirmed": "confirmed_in_game",
    "verified": "unverified",
    "verified_baseline": "unverified",
    "disproved": "disproved",
    "disproven": "disproved",
    "busted": "disproved",
    "refuted": "disproved",
}

_STATUS_RANK = {"confirmed_in_game": 3, "pob_tested": 2, "unverified": 1, "disproved": 0}

COMPONENT_KINDS = ("uniques", "passives", "supports", "skills", "base_items", "other")
MEASUREMENT_METHODS = ("pob2", "in_game", "simulation", "calculation")
PROVENANCE_SOURCES = (
    "pob2_measurement",
    "in_game_test",
    "simulation",
    "datamine",
    "patch_notes",
    "game_text",
    "community_report",
    "reasoning",
)

# Keys that would make the ledger apply a record to builds. Research never does.
_OVERRIDE_KEYS = {
    "match_conditions",
    "pob_custom_mods",
    "sandbox_override",
    "stat_overrides",
    "overrides",
    "custom_mods",
    "auto_apply",
}

_TOP_KEYS = {
    "title",
    "status",
    "patch",
    "key",
    "summary",
    "category",
    "mechanics",
    "keywords",
    "components",
    "requirements",
    "cost_floor",
    "measured_improvement",
    "setup",
    "reproduction",
    "limitations",
    "provenance",
}
_REQUIRED_KEYS = ("title", "status", "patch", "summary")
_REQUIREMENT_KEYS = {"type", "value", "note"}
_COST_KEYS = {"amount", "currency", "note"}
_MEASURE_KEYS = {"metric", "method", "baseline", "result", "unit", "improvement_percent", "conditions"}
_PROVENANCE_KEYS = {"source", "pob2_version", "tested_on", "references", "notes"}

MAX_TEXT = 4000
MAX_SHORT = 200
MAX_LIST = 50
MAX_ENTRY_BYTES = 64 * 1024
MAX_LIMIT = 100

_PATCH_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})(?:\.(\d{1,3}))?([a-z]?)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RAW_BUILD_RE = re.compile(r"<\s*PathOfBuilding|POE2GUIDE\d*:|[A-Za-z0-9_\-+/]{200,}={0,2}", re.I)

_NO_AUTO_APPLY_NOTE = (
    "Discovery records are research. They are never applied to a build as stat overrides; "
    "test them in PoB2 or the game before relying on them."
)


class DiscoveryValidationError(ValueError):
    """The record does not fit the schema; ``problems`` lists every reason."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


# ---------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower()).strip("-")[:64].strip("-")


def normalize_status(value: Any) -> str | None:
    """The evidence level for a status or alias; None when it is not one."""
    key = re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())
    return STATUS_ALIASES.get(key)


def evidence_level(entry_status: Any) -> str:
    """Evidence level for any ledger entry's status; unknown old statuses count as unverified."""
    if str(entry_status).strip().lower() == "confirmed":
        return "unverified"  # Legacy confirmation did not require in-game evidence.
    return normalize_status(entry_status) or "unverified"


def normalize_patch(value: Any) -> str | None:
    """``0.4`` -> ``0.4.0``; ``0.3.1b`` stays; None when it is not a patch number."""
    m = _PATCH_RE.match(str(value or "").strip().lower())
    if not m:
        return None
    major, minor, micro, letter = m.groups()
    return f"{int(major)}.{int(minor)}.{int(micro or 0)}{letter}"


def _patch_matches(entry_patch: Any, wanted: str) -> bool:
    """A two-part filter (``0.4``) matches every 0.4.x patch; a three-part filter matches exactly."""
    norm = normalize_patch(entry_patch)
    if norm is None:
        return False
    w = wanted.strip().lower()
    if re.fullmatch(r"\d{1,3}\.\d{1,3}", w):
        return norm.split(".")[:2] == [str(int(p)) for p in w.split(".")]
    wn = normalize_patch(w)
    return wn is not None and norm == wn


def _text(value: Any, where: str, problems: list[str], *, max_len: int = MAX_TEXT, required: bool = False) -> str:
    if value is None:
        if required:
            problems.append(f"{where} is required.")
        return ""
    if not isinstance(value, str):
        problems.append(f"{where} must be text, got {type(value).__name__}.")
        return ""
    out = value.strip()
    if required and not out:
        problems.append(f"{where} must not be empty.")
    if len(out) > max_len:
        problems.append(f"{where} is longer than {max_len} characters.")
    return out


def _text_list(value: Any, where: str, problems: list[str], *, max_len: int = MAX_TEXT) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):  # one step or name given on its own
        value = [value]
    if not isinstance(value, list):
        problems.append(f"{where} must be a list of text, got {type(value).__name__}.")
        return []
    if len(value) > MAX_LIST:
        problems.append(f"{where} has more than {MAX_LIST} items.")
    out: list[str] = []
    seen: set[str] = set()
    for i, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            problems.append(f"{where}[{i}] must be non-empty text.")
            continue
        s = item.strip()
        if len(s) > max_len:
            problems.append(f"{where}[{i}] is longer than {max_len} characters.")
        if s.casefold() not in seen:
            seen.add(s.casefold())
            out.append(s)
    return out


def _number(value: Any, where: str, problems: list[str], *, minimum: float | None = None) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        problems.append(f"{where} must be a finite number.")
        return None
    if minimum is not None and value < minimum:
        problems.append(f"{where} must be at least {minimum:g}.")
    return value


def _unknown(obj: dict[str, Any], allowed: set[str], where: str, problems: list[str]) -> None:
    extra = sorted(set(obj) - allowed)
    if extra:
        problems.append(f"{where} has unknown fields {extra}; allowed: {sorted(allowed)}.")


def _object(value: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        problems.append(f"{where} must be an object, got {type(value).__name__}.")
        return None
    return value


def _strings_in(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() for s in (*_strings_in(str(k)), *_strings_in(v))]
    if isinstance(value, (list, tuple)):
        return [s for v in value for s in _strings_in(v)]
    return []


# ---------------------------------------------------------------- normalization


def _normalize_components(value: Any, problems: list[str]) -> dict[str, list[str]]:
    obj = _object(value, "components", problems)
    if obj is None:
        return {}
    _unknown(obj, set(COMPONENT_KINDS), "components", problems)
    out: dict[str, list[str]] = {}
    for kind in COMPONENT_KINDS:
        names = _text_list(obj.get(kind), f"components.{kind}", problems, max_len=MAX_SHORT)
        if names:
            out[kind] = names
    return out


def _normalize_requirements(value: Any, problems: list[str]) -> list[dict[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append("requirements must be a list of {type, value, note} objects.")
        return []
    if len(value) > MAX_LIST:
        problems.append(f"requirements has more than {MAX_LIST} items.")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(value):
        where = f"requirements[{i}]"
        obj = _object(item, where, problems)
        if obj is None:
            continue
        _unknown(obj, _REQUIREMENT_KEYS, where, problems)
        rtype = _text(obj.get("type"), f"{where}.type", problems, max_len=MAX_SHORT, required=True)
        req: dict[str, Any] = {"type": slugify(rtype).replace("-", "_") or rtype.lower()}
        val = obj.get("value")
        if val is not None:
            if isinstance(val, bool) or isinstance(val, str):
                req["value"] = val.strip() if isinstance(val, str) else val
                if isinstance(val, str) and len(val) > MAX_SHORT:
                    problems.append(f"{where}.value is longer than {MAX_SHORT} characters.")
            elif isinstance(val, (int, float)) and math.isfinite(val):
                req["value"] = val
            else:
                problems.append(f"{where}.value must be text, a number or true/false.")
        note = _text(obj.get("note"), f"{where}.note", problems, max_len=MAX_SHORT * 2)
        if note:
            req["note"] = note
        out.append(req)
    return out


def _normalize_cost(value: Any, problems: list[str]) -> dict[str, Any] | None:
    obj = _object(value, "cost_floor", problems)
    if obj is None:
        return None
    _unknown(obj, _COST_KEYS, "cost_floor", problems)
    amount = _number(obj.get("amount"), "cost_floor.amount", problems, minimum=0)
    if obj.get("amount") is None:
        problems.append("cost_floor.amount is required (0 when it costs nothing).")
    currency = _text(obj.get("currency"), "cost_floor.currency", problems, max_len=MAX_SHORT, required=True)
    out: dict[str, Any] = {"amount": amount, "currency": currency}
    note = _text(obj.get("note"), "cost_floor.note", problems, max_len=MAX_SHORT * 2)
    if note:
        out["note"] = note
    return out


def _normalize_measurements(value: Any, problems: list[str]) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        problems.append("measured_improvement must be an object or a list of objects.")
        return []
    if len(value) > MAX_LIST:
        problems.append(f"measured_improvement has more than {MAX_LIST} items.")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(value):
        where = f"measured_improvement[{i}]"
        obj = _object(item, where, problems)
        if obj is None:
            continue
        _unknown(obj, _MEASURE_KEYS, where, problems)
        m: dict[str, Any] = {
            "metric": _text(obj.get("metric"), f"{where}.metric", problems, max_len=MAX_SHORT, required=True),
        }
        method = _text(obj.get("method"), f"{where}.method", problems, max_len=MAX_SHORT, required=True).lower()
        if method and method not in MEASUREMENT_METHODS:
            problems.append(f"{where}.method must be one of {list(MEASUREMENT_METHODS)}.")
        m["method"] = method
        baseline = _number(obj.get("baseline"), f"{where}.baseline", problems)
        result = _number(obj.get("result"), f"{where}.result", problems)
        pct = _number(obj.get("improvement_percent"), f"{where}.improvement_percent", problems)
        if baseline is not None:
            m["baseline"] = baseline
        if result is not None:
            m["result"] = result
        if pct is None and baseline is not None and result is not None and baseline != 0:
            pct = round((result - baseline) / abs(baseline) * 100.0, 2)
        if pct is not None:
            m["improvement_percent"] = pct
        if baseline is None or result is None:
            if pct is None:
                problems.append(f"{where} needs baseline and result, or improvement_percent.")
        for key, limit in (("unit", MAX_SHORT), ("conditions", MAX_TEXT)):
            s = _text(obj.get(key), f"{where}.{key}", problems, max_len=limit)
            if s:
                m[key] = s
        out.append(m)
    return out


def _normalize_provenance(value: Any, problems: list[str]) -> dict[str, Any]:
    obj = _object(value, "provenance", problems)
    if obj is None:
        return {}
    _unknown(obj, _PROVENANCE_KEYS, "provenance", problems)
    source = _text(obj.get("source"), "provenance.source", problems, max_len=MAX_SHORT, required=True).lower()
    if source and source not in PROVENANCE_SOURCES:
        problems.append(f"provenance.source must be one of {list(PROVENANCE_SOURCES)}.")
    out: dict[str, Any] = {"source": source}
    ver = _text(obj.get("pob2_version"), "provenance.pob2_version", problems, max_len=MAX_SHORT)
    if ver:
        out["pob2_version"] = ver
    tested_on = _text(obj.get("tested_on"), "provenance.tested_on", problems, max_len=MAX_SHORT)
    if tested_on:
        if not _DATE_RE.match(tested_on):
            problems.append("provenance.tested_on must be a date like 2026-12-18.")
        out["tested_on"] = tested_on
    refs = _text_list(obj.get("references"), "provenance.references", problems, max_len=500)
    for i, ref in enumerate(refs):
        if not re.match(r"^https?://\S+$", ref):
            problems.append(f"provenance.references[{i}] must be an http(s) link.")
    if refs:
        out["references"] = refs
    notes = _text(obj.get("notes"), "provenance.notes", problems)
    if notes:
        out["notes"] = notes
    return out


def _check_safety(record: dict[str, Any], problems: list[str]) -> None:
    overrides = sorted(_OVERRIDE_KEYS & set(record))
    if overrides:
        problems.append(
            f"{overrides} are not allowed: discovery records are research and are never applied "
            "to builds as stat overrides. Use record_mechanic_finding for a confirmed rule."
        )
    for place, kind in privacy.scan(record):
        where = ".".join(str(p) for p in place) or "record"
        problems.append(f"{where} contains {kind}; remove personal data before saving.")
    for s in _strings_in(record):
        if _RAW_BUILD_RE.search(s):
            problems.append(
                "The record contains a raw build (PoB XML, a share code or a guide code). "
                "Name the uniques, passives and supports instead."
            )
            break


def _check_evidence(rec: dict[str, Any], problems: list[str]) -> None:
    status = rec.get("status")
    d = rec.get("discovery", {})
    if status != "unverified" and not (d.get("provenance") or {}).get("source"):
        problems.append(f"status {status} needs provenance.source saying where the evidence came from.")
    if status == "pob_tested":
        if not any(m.get("method") in ("pob2", "simulation") for m in d.get("measured_improvement", [])):
            problems.append("status pob_tested needs a measured_improvement with method 'pob2' or 'simulation'.")
    elif status == "confirmed_in_game":
        if (d.get("provenance") or {}).get("source") != "in_game_test":
            problems.append("status confirmed_in_game needs provenance.source of in_game_test.")
        if not d.get("reproduction"):
            problems.append("status confirmed_in_game needs reproduction steps someone else can follow.")
    elif status == "disproved":
        if not (d.get("reproduction") or d.get("limitations")):
            problems.append("status disproved needs reproduction steps or limitations saying what failed.")


def normalize_record(record: dict[str, Any]) -> tuple[dict[str, Any], set[str]]:
    """Validate a record and return (normalized fields, which top-level fields were given).

    Raises DiscoveryValidationError listing every problem.
    """
    if not isinstance(record, dict):
        raise DiscoveryValidationError(["record must be an object."])
    problems: list[str] = []
    _check_safety(record, problems)
    _unknown({k: v for k, v in record.items() if k not in _OVERRIDE_KEYS}, _TOP_KEYS, "record", problems)
    given = {k for k in record if k in _TOP_KEYS}

    title = _text(record.get("title"), "title", problems, max_len=MAX_SHORT, required=True)
    status_raw = record.get("status")
    status = normalize_status(status_raw)
    if status is None:
        problems.append(f"status must be one of {list(STATUSES)} (got {status_raw!r}).")
    patch = normalize_patch(record.get("patch"))
    if patch is None:
        problems.append(f"patch must be a game patch number like 0.4.0 or 0.3.1b (got {record.get('patch')!r}).")
    key_src = record.get("key")
    if key_src is not None and not isinstance(key_src, str):
        problems.append("key must be text.")
        key_src = None
    key = slugify(key_src or title)
    if not key:
        problems.append("key (or title) must contain letters or digits.")
    summary = _text(record.get("summary"), "summary", problems, required=True)
    category = _text(record.get("category"), "category", problems, max_len=MAX_SHORT) or "discovery"

    disc: dict[str, Any] = {
        "mechanics": _text_list(record.get("mechanics"), "mechanics", problems, max_len=MAX_SHORT),
        "keywords": _text_list(record.get("keywords"), "keywords", problems, max_len=MAX_SHORT),
        "components": _normalize_components(record.get("components"), problems),
        "requirements": _normalize_requirements(record.get("requirements"), problems),
        "cost_floor": _normalize_cost(record.get("cost_floor"), problems),
        "measured_improvement": _normalize_measurements(record.get("measured_improvement"), problems),
        "setup": _text_list(record.get("setup"), "setup", problems),
        "reproduction": _text_list(record.get("reproduction"), "reproduction", problems),
        "limitations": _text_list(record.get("limitations"), "limitations", problems),
        "provenance": _normalize_provenance(record.get("provenance"), problems),
    }
    if problems:
        raise DiscoveryValidationError(problems)
    rec = {
        "key": key,
        "title": title,
        "status": status,
        "patch": patch,
        "summary": summary,
        "category": category,
        "discovery": disc,
    }
    return rec, given


_FIELD_TO_DISCOVERY = {
    "mechanics",
    "keywords",
    "components",
    "requirements",
    "cost_floor",
    "measured_improvement",
    "setup",
    "reproduction",
    "limitations",
    "provenance",
}


def _tags(disc: dict[str, Any]) -> list[str]:
    return sorted({t.strip().lower() for t in (*disc.get("mechanics", []), *disc.get("keywords", [])) if t.strip()})


def _build_entry(rec: dict[str, Any], *, existing: dict[str, Any] | None, given: set[str], now: str) -> dict[str, Any]:
    """The ledger entry: the legacy fields older readers expect, plus the structured record."""
    if existing is not None:
        old_disc = existing.get("discovery") if isinstance(existing.get("discovery"), dict) else {}
        disc = {**old_disc}
        for field in _FIELD_TO_DISCOVERY & given:
            disc[field] = rec["discovery"][field]
        for field in _FIELD_TO_DISCOVERY - set(disc):
            disc[field] = rec["discovery"][field]
        category = rec["category"] if "category" in given else existing.get("category") or rec["category"]
    else:
        disc = dict(rec["discovery"])
        category = rec["category"]
    entry: dict[str, Any] = {
        "id": f"{rec['key']}@{rec['patch']}",
        "record_type": RECORD_TYPE,
        "schema_version": SCHEMA_VERSION,
        "key": rec["key"],
        "title": rec["title"],
        "category": category,
        "status": rec["status"],
        "patch": rec["patch"],
        "mechanics_tags": _tags(disc),
        "details": rec["summary"],
        "auto_apply": False,
        "discovery": disc,
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
        "revision": int((existing or {}).get("revision") or 0) + 1,
    }
    history = list((existing or {}).get("status_history") or [])
    if not history or history[-1].get("status") != rec["status"]:
        history.append({"status": rec["status"], "at": now})
    entry["status_history"] = history[-MAX_LIST:]
    return entry


# ---------------------------------------------------------------- public API


def record_schema() -> dict[str, Any]:
    """What a discovery record holds, which fields are required and how it is stored."""
    return {
        "schema_version": SCHEMA_VERSION,
        "required": list(_REQUIRED_KEYS),
        "statuses": STATUSES,
        "status_aliases": STATUS_ALIASES,
        "fields": {
            "title": "Short name of the discovery (max 200 characters).",
            "status": f"One of {list(STATUSES)}; aliases such as 'hypothesis' or 'confirmed' are accepted.",
            "patch": "Game patch it was found on, e.g. 0.4.0 or 0.3.1b. 0.4 is stored as 0.4.0.",
            "key": "Optional stable key; defaults to the title as a slug. Reuse it to update the record.",
            "summary": "What it does and why it matters, in plain words.",
            "category": "Optional grouping; defaults to 'discovery'.",
            "mechanics": "List of mechanics involved, e.g. ['impale', 'cast on critical'].",
            "keywords": "List of extra search words.",
            "components": {kind: "List of exact names." for kind in COMPONENT_KINDS},
            "requirements": "List of {type, value?, note?}, e.g. {type: 'level', value: 55} or {type: 'ascendancy', value: 'Witchhunter'}.",
            "cost_floor": "{amount, currency, note?}: the cheapest way to set it up, e.g. {amount: 2, currency: 'exalted'}.",
            "measured_improvement": f"Object or list of {{metric, method ({'|'.join(MEASUREMENT_METHODS)}), baseline, result, unit?, improvement_percent?, conditions?}}.",
            "setup": "List of setup steps (gear, gems, passives, config).",
            "reproduction": "List of steps another player can follow to see the result.",
            "limitations": "List of what it does not do, caveats and what PoB2 cannot model.",
            "provenance": f"{{source ({'|'.join(PROVENANCE_SOURCES)}), pob2_version?, tested_on? (YYYY-MM-DD), references? (http links), notes?}}.",
        },
        "evidence_rules": {
            "pob_tested": "needs a measured_improvement with method 'pob2' or 'simulation'.",
            "confirmed_in_game": "needs in_game_test provenance and reproduction steps.",
            "disproved": "needs reproduction steps or limitations.",
            "any status but unverified": "needs provenance.source.",
        },
        "storage": {
            "id": "<key>@<patch>. The same key on another patch is a separate record and never overwrites it.",
            "update": "Recording the same key and patch again updates that record; fields left out keep their old values.",
            "confirm_write": "Nothing is saved unless confirm_write=true, hypotheses included. Without it the record is only checked and previewed.",
            "ledger": "Stored in the mechanics ledger beside older findings, which are never changed.",
        },
        "never_stored": [
            "match_conditions, pob_custom_mods, sandbox_override or any stat override: records are never auto-applied to builds",
            "PoB XML, build share codes or guide codes",
            "account names, character hashes, emails, login tokens or local folder paths",
        ],
    }


def _find(entries: list[Any], record_id: str) -> tuple[int | None, dict[str, Any] | None]:
    for i, e in enumerate(entries):
        if isinstance(e, dict) and e.get("id") == record_id:
            return i, e
    return None, None


def _id_taken(record_id: str) -> dict[str, Any]:
    return {
        "ok": False,
        "saved": False,
        "error": "id_taken",
        "message": f"Ledger entry {record_id!r} is not a discovery record; choose another key.",
    }


def _conflicting_key(existing: dict | None, rec: dict, given: set[str]) -> bool:
    # An explicit key allows a deliberate rename. A generated slug alone must never overwrite another title.
    return existing is not None and (existing.get("record_type") != RECORD_TYPE or
        ("key" not in given and str(existing.get("title")).casefold() != rec["title"].casefold()))


def record_discovery(
    record: dict[str, Any],
    *,
    confirm_write: bool = False,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Check a discovery record and, only with ``confirm_write=True``, save it to the ledger."""
    try:
        rec, given = normalize_record(record)
    except DiscoveryValidationError as exc:
        return {"ok": False, "saved": False, "error": "invalid_record", "problems": exc.problems}

    record_id = f"{rec['key']}@{rec['patch']}"
    if confirm_write is not True:
        # Read-only look at the ledger so a partial update previews as it would be saved.
        try:
            existing = _find(ledger.load_ledger(ledger_path).get("entries", []), record_id)[1]
        except ledger.LedgerCorruptError as exc:
            return {"ok": False, "saved": False, "error": "ledger_corrupt", "message": str(exc)}
        if _conflicting_key(existing, rec, given):
            return _id_taken(record_id)
        preview = _build_entry(rec, existing=existing, given=given, now=_now())
        problems: list[str] = []
        _check_evidence(preview, problems)
        if problems:
            return {"ok": False, "saved": False, "error": "invalid_record", "problems": problems}
        return {
            "ok": True,
            "saved": False,
            "would": "update" if existing is not None else "create",
            "id": record_id,
            "reason": "Not saved. Keep it in the guide or conversation; pass confirm_write=true only if the player asked to save it.",
            "preview": preview,
            "note": _NO_AUTO_APPLY_NOTE,
        }

    if ledger_path is None:
        ensure_directories()
    try:
        with ledger.ledger_lock(ledger_path) as path:
            data = ledger._read_ledger_file(path)
            if data is None:
                data = {"version": 1, "entries": []}
            entries = data.setdefault("entries", [])
            idx, existing = _find(entries, record_id)
            if _conflicting_key(existing, rec, given):
                return _id_taken(record_id)
            entry = _build_entry(rec, existing=existing, given=given, now=_now())
            problems = []
            _check_evidence(entry, problems)
            if len(json.dumps(entry)) > MAX_ENTRY_BYTES:
                problems.append(f"The record is larger than {MAX_ENTRY_BYTES // 1024} KB; shorten it.")
            if problems:
                return {"ok": False, "saved": False, "error": "invalid_record", "problems": problems}
            if idx is None:
                entries.append(entry)
                action = "created"
            else:
                entries[idx] = entry
                action = "updated"
            ledger._write_atomic(path, data)
            other_patches = sorted(
                str(e.get("id"))
                for e in entries
                if isinstance(e, dict)
                and e.get("record_type") == RECORD_TYPE
                and e.get("key") == rec["key"]
                and e.get("id") != record_id
            )
    except ledger.LedgerCorruptError as exc:
        return {"ok": False, "saved": False, "error": "ledger_corrupt", "message": str(exc)}
    except ledger.LedgerLockTimeout as exc:
        return {"ok": False, "saved": False, "error": "ledger_busy", "message": str(exc)}

    return {
        "ok": True,
        "saved": True,
        "action": action,
        "id": record_id,
        "entry": entry,
        "other_patches": other_patches,
        "note": _NO_AUTO_APPLY_NOTE,
    }


def _haystacks(entry: dict[str, Any]) -> tuple[str, str, str]:
    """(title, names and tags, everything else) in lower case, for matching and ranking."""
    title = str(entry.get("title") or "").lower()
    disc = entry.get("discovery") if isinstance(entry.get("discovery"), dict) else {}
    comps = disc.get("components") if isinstance(disc.get("components"), dict) else {}
    names = " ".join(
        [
            str(entry.get("id") or ""),
            str(entry.get("category") or ""),
            " ".join(str(t) for t in entry.get("mechanics_tags") or [] if isinstance(t, str)),
            " ".join(str(t) for t in disc.get("mechanics") or [] if isinstance(t, str)),
            " ".join(str(t) for t in disc.get("keywords") or [] if isinstance(t, str)),
            " ".join(str(n) for v in comps.values() if isinstance(v, list) for n in v),
        ]
    ).lower()
    rest_parts = [str(entry.get("details") or "")]
    for field in ("requirements", "setup", "reproduction", "limitations", "measured_improvement", "cost_floor"):
        rest_parts.extend(_strings_in(disc.get(field)))
    mc = entry.get("match_conditions") if isinstance(entry.get("match_conditions"), dict) else {}
    rest_parts.extend(_strings_in(mc))
    return title, names, " ".join(rest_parts).lower()


def _result(entry: dict[str, Any]) -> dict[str, Any]:
    is_disc = entry.get("record_type") == RECORD_TYPE
    details = str(entry.get("details") or "")
    out: dict[str, Any] = {
        "id": str(entry.get("id") or ""),
        "title": str(entry.get("title") or ""),
        "status": evidence_level(entry.get("status")),
        "raw_status": str(entry.get("status") or ""),
        "patch": normalize_patch(entry.get("patch")) or str(entry.get("patch") or ""),
        "record_type": RECORD_TYPE if is_disc else "legacy_finding",
        "category": str(entry.get("category") or ""),
        "summary": details if len(details) <= 400 else details[:397] + "...",
        "mechanics_tags": [t for t in entry.get("mechanics_tags") or [] if isinstance(t, str)],
        "auto_apply": False,
    }
    if entry.get("updated_at"):
        out["updated_at"] = entry["updated_at"]
    if is_disc and isinstance(entry.get("discovery"), dict):
        out["key"] = entry.get("key")
        out["record"] = entry["discovery"]
    elif isinstance(entry.get("match_conditions"), dict):
        # Old findings with match conditions are applied only by the explicit ledger tools.
        out["has_match_conditions"] = True
    return out


def search_discoveries(
    query: str = "",
    *,
    patch: str = "",
    status: str = "",
    limit: int = 20,
    ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Search discovery records and older ledger findings.

    Every word of ``query`` must appear (case-insensitive) in the title, mechanics, keywords,
    component names, tags or text. ``patch`` ``0.4`` matches every 0.4.x patch; ``0.4.1`` only
    that one. ``status`` is an evidence level (unverified, pob_tested, confirmed_in_game, disproved),
    an alias of one, or an exact older status such as needs_ingame_test.
    """
    q = str(query or "").strip().lower()
    patch_f = str(patch or "").strip()
    status_f = str(status or "").strip()
    if patch_f and not (re.fullmatch(r"\d{1,3}\.\d{1,3}", patch_f) or normalize_patch(patch_f)):
        return {"ok": False, "error": "invalid_patch", "message": f"patch must look like 0.4 or 0.4.0 (got {patch!r})."}
    try:
        lim = int(limit)
    except (TypeError, ValueError, OverflowError):
        lim = 20
    lim = max(1, min(MAX_LIMIT, lim))
    wanted_level = normalize_status(status_f) if status_f else None
    raw_status_f = status_f.lower()

    try:
        data = ledger.load_ledger(ledger_path)
    except ledger.LedgerCorruptError as exc:
        return {"ok": False, "error": "ledger_corrupt", "message": str(exc)}

    tokens = re.findall(r"\w+", q) or ([q] if q else [])
    phrase = re.sub(r"\s+", " ", q)
    scored: list[tuple[float, int, str, dict[str, Any]]] = []
    for entry in data.get("entries", []):
        if not isinstance(entry, dict):
            continue
        if patch_f and not _patch_matches(entry.get("patch"), patch_f):
            continue
        if status_f:
            raw = str(entry.get("status") or "").strip().lower()
            if wanted_level is not None:
                if evidence_level(raw) != wanted_level:
                    continue
            elif raw != raw_status_f:
                continue
        title, names, rest = _haystacks(entry)
        score = 0.0
        if tokens:
            everything = f"{title} {names} {rest}"
            if not all(t in everything for t in tokens):
                continue
            for t in tokens:
                score += 3 if t in title else 2 if t in names else 1
            if len(tokens) > 1 and phrase and (phrase in title or phrase in names):
                score += 2
        rank = _STATUS_RANK.get(evidence_level(entry.get("status")), 0)
        scored.append((score, rank, str(entry.get("updated_at") or ""), entry))

    scored.sort(key=lambda s: (s[0], s[1], s[2]), reverse=True)
    results = [_result(e) for *_, e in scored[:lim]]
    return {
        "ok": True,
        "query": query,
        "filters": {"patch": patch_f, "status": wanted_level or status_f},
        "total_matches": len(scored),
        "count": len(results),
        "results": results,
        "statuses": list(STATUSES),
        "note": _NO_AUTO_APPLY_NOTE,
    }
