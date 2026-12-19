"""Offline mining of unusual modifiers: rule-benders, conversions, triggers, restrictions.

Scans every current gem and support, passive, unique, item affix and rune for wording that bends a
rule ("instead of", "also applies", "counts as", "whenever", "gain as extra", "reflect", "consume",
"excess", "per X", "cannot", "all damage contributes", ...). Each hit keeps the exact lines that
matched as evidence, a category, resource tags, provenance and a stable id.

Two ways in:

* ``run_discovery_scan(conn, previous_db=...)`` runs during an index build against the *staging*
  database, before it is installed. It writes ``discovery_entities`` and ``discovery_meta`` and
  compares the result with the previous installed index, so new and changed entities (ordinary new
  mechanics too) are marked. Kinds the previous index never covered are marked ``baseline``, never
  ``new``, so the first scan does not flag everything.
* ``scan_modifiers(conn, ...)`` reads those tables. On an index built before this module existed it
  mines the index tables in memory instead, read-only, and caches the result.

Everything is offline: game data comes from the index and the vendored PoB2 Lua tables. Nothing is
sent anywhere, and results carry no local paths.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

SCAN_VERSION = "1"
MAX_LIMIT = 200
_MAX_QUERY_CHARS = 200
_MAX_TEXT_CHARS = 600
_MAX_EVIDENCE_CHARS = 240
_MAX_EVIDENCE_PER_PATTERN = 3

KINDS = ("gem", "support", "passive", "unique", "affix", "rune")
_KIND_ALIASES = {
    "gems": "gem",
    "skill": "gem",
    "skills": "gem",
    "supports": "support",
    "passives": "passive",
    "uniques": "unique",
    "affixes": "affix",
    "mod": "affix",
    "mods": "affix",
    "runes": "rune",
}
# Passive node types that can be asked for directly as a kind.
_PASSIVE_SUBKINDS = {"keystone": "Keystone", "notable": "Notable"}

CHANGE_NEW = "new"
CHANGE_CHANGED = "changed"
CHANGE_VALUES = "values_changed"
CHANGE_REMOVED = "removed"
CHANGE_UNCHANGED = "unchanged"
CHANGE_BASELINE = "baseline"
CHANGE_CARRIED = "carried"
CHANGE_UNKNOWN = "unknown"
CHANGED_STATES = (CHANGE_NEW, CHANGE_CHANGED, CHANGE_VALUES, CHANGE_REMOVED)
_CHANGE_RANK = {CHANGE_NEW: 0, CHANGE_CHANGED: 1, CHANGE_VALUES: 2, CHANGE_REMOVED: 3}
_CHANGE_BONUS = {CHANGE_NEW: 5.0, CHANGE_CHANGED: 3.0, CHANGE_VALUES: 1.0}

# (id, label, category, regex). Matched per line, case-insensitive, with "_" read as a space so
# stat ids such as ``..._to_gain_as_chaos`` are covered too.
PATTERNS: tuple[tuple[str, str, str, str], ...] = (
    ("instead_of", "Instead of", "replacement", r"\binstead\b|\bin place of\b"),
    (
        "also_applies",
        "Also applies",
        "rule_extension",
        r"\balso (?:appl(?:y|ies)|affects?|grants?|counts?|gains?|benefits?|inflicts?|has|have)\b"
        r"|\bas well\b",
    ),
    (
        "modifiers_apply",
        "Modifiers apply elsewhere",
        "rule_extension",
        r"\bmodifiers? to .{0,60}\bappl(?:y|ies) to\b"
        r"|\bincreases and reductions to .{0,60}\bappl(?:y|ies)\b",
    ),
    ("counts_as", "Counts as", "identity", r"\bcounts? as\b|\btreated as\b|\bconsidered (?:to be|as|an?)\b"),
    (
        "whenever",
        "Whenever / every N",
        "trigger",
        r"\bwhenever\b|\beach time\b|\bevery \d+(?:\.\d+)? (?:seconds?|times?)\b"
        r"|\bevery (?:second|third|fourth|fifth|sixth|tenth|other)\b|\bevery \d+(?:st|nd|rd|th)\b",
    ),
    ("triggers", "Triggers", "trigger", r"\btrigger(?:s|ed|ing)?\b"),
    ("gain_as_extra", "Gain as extra", "conversion", r"\bas extra\b|\bgain as\b"),
    ("conversion", "Converted", "conversion", r"\bconvert(?:s|ed|ing)?\b|\bconversion\b"),
    ("reflect", "Reflect", "reflect", r"\breflect(?:s|ed|ion)?\b"),
    ("consume", "Consume", "consume", r"\bconsum(?:e|es|ed|ing|ption)\b"),
    (
        "excess",
        "Excess / overflow",
        "overflow",
        r"\bexcess\b|\boverflow(?:s|ing)?\b|\boverkill\b|\boverheal\w*|\babove (?:the |your )?maximum\b"
        r"|\bbeyond (?:the |your )?maximum\b",
    ),
    ("per_x", "Per X", "scaling", r"\bper (?!second\b|seconds\b|minute\b|cent\b)[a-z#+]\w*|\bfor (?:each|every)\b"),
    (
        "cannot",
        "Cannot",
        "restriction",
        r"\bcannot\b|\bcan't\b|\bcan not\b|\bunable to\b|\bimmune to\b|\bimmunity\b",
    ),
    ("never_always", "Never / always", "absolute", r"\bnever\b|\balways\b"),
    (
        "negated",
        "Does not / unaffected / ignores",
        "restriction",
        r"\bdo(?:es)? not\b|\bunaffected by\b|\bnot affected by\b|\bno longer\b|\bignor(?:e|es|ed|ing)\b"
        r"|\bbypass(?:es|ed)?\b",
    ),
    (
        "damage_contributes",
        "Damage contributes",
        "ailment_rule",
        r"\ball damage\b.{0,60}\bcontribut\w*|\bcontribut(?:e|es|ion|ing) to\b",
    ),
    ("only", "Only", "restriction", r"\bonly\b"),
    ("lucky", "Lucky / unlucky", "probability", r"\b(?:un)?lucky\b"),
    ("random", "Random", "probability", r"\brandom(?:ly)?\b"),
    (
        "repeat",
        "Repeat / twice",
        "repeat",
        r"\btwice\b|\badditional times?\b|\brepeats?\b|\brepeated\b|\becho(?:es|ed)?\b",
    ),
    (
        "equal_to",
        "Derived value",
        "derived",
        r"\bequal to\b|\bbased on\b|\bis set to\b|\bscales? with\b|\bdetermined by\b",
    ),
    (
        "resource_redirect",
        "Cost / damage redirect",
        "resource_redirect",
        r"\btaken from\b|\bbefore (?:life|mana|energy shield)\b|\b(?:life|energy shield|rage|spirit) costs?\b"
        r"|\bcosts? (?:life|energy shield|rage)\b|\bpaid (?:with|from)\b|\bsacrific(?:e|es|ed|ing)\b",
    ),
    (
        "drawback",
        "Drawback",
        "drawback",
        r"\blose all\b|\bremoves? all\b|\bdisabl(?:e|es|ed)\b|\bhave no\b|\bhas no\b"
        r"|\bno (?:mana|life|energy shield|spirit|evasion|armour)\b",
    ),
    (
        "doubled",
        "Doubled / reversed",
        "rule_bender",
        r"\bdoubled\b|\btripled\b|\bhalved\b|\breversed\b|\binverted\b|\bswap(?:s|ped)?\b|\bmirror(?:s|ed)?\b",
    ),
)
_COMPILED = tuple((pid, label, cat, re.compile(rx, re.IGNORECASE)) for pid, label, cat, rx in PATTERNS)
PATTERN_IDS = tuple(p[0] for p in PATTERNS)
_PATTERN_CATEGORY = {p[0]: p[2] for p in PATTERNS}
_PATTERN_LABEL = {p[0]: p[1] for p in PATTERNS}

# Resource and mechanic tags (a bounded vocabulary, so tags stay comparable between scans).
_TAGS: tuple[tuple[str, str], ...] = (
    ("life", r"\blife\b"),
    ("mana", r"\bmana\b"),
    ("energy_shield", r"\benergy shield\b"),
    ("spirit", r"\bspirit\b"),
    ("rage", r"\brage\b"),
    ("power_charge", r"\bpower charges?\b"),
    ("frenzy_charge", r"\bfrenzy charges?\b"),
    ("endurance_charge", r"\bendurance charges?\b"),
    ("charges", r"\bcharges?\b"),
    ("flask", r"\bflasks?\b"),
    ("charm", r"\bcharms?\b"),
    ("armour", r"\barmour\b"),
    ("evasion", r"\bevasion\b"),
    ("block", r"\bblock(?:ing|ed|s)?\b"),
    ("ignite", r"\bignit\w*"),
    ("shock", r"\bshock\w*"),
    ("freeze", r"\bfreez\w*|\bfrozen\b"),
    ("chill", r"\bchill\w*"),
    ("bleed", r"\bbleed\w*"),
    ("poison", r"\bpoison\w*"),
    ("electrocute", r"\belectrocut\w*"),
    ("physical", r"\bphysical\b"),
    ("fire", r"\bfire\b"),
    ("cold", r"\bcold\b"),
    ("lightning", r"\blightning\b"),
    ("chaos", r"\bchaos\b"),
    ("elemental", r"\belemental\b"),
    ("minion", r"\bminions?\b"),
    ("totem", r"\btotems?\b"),
    ("curse", r"\bcurse\w*|\bhex\w*"),
    ("aura", r"\bauras?\b|\bpresence\b"),
    ("projectile", r"\bprojectiles?\b"),
    ("area", r"\barea\b"),
    ("critical", r"\bcritical\b"),
    ("cooldown", r"\bcooldowns?\b"),
    ("cost", r"\bcosts?\b"),
    ("reservation", r"\breserv\w*"),
    ("leech", r"\bleech\w*"),
    ("regeneration", r"\bregenerat\w*"),
    ("recoup", r"\brecoup\w*"),
    ("recovery", r"\brecover\w*"),
    ("glory", r"\bglory\b"),
    ("combo", r"\bcombo\b"),
    ("infusion", r"\binfusions?\b"),
    ("remnant", r"\bremnants?\b"),
    ("exposure", r"\bexposure\b"),
    ("stun", r"\bstun\w*"),
    ("daze", r"\bdaze\w*"),
    ("armour_break", r"\bbreak\w*|\bfully broken\b"),
    ("companion", r"\bcompanions?\b"),
    ("ally", r"\ball(?:y|ies)\b"),
)
# Patterns that raw stat ids express reliably; the rest are noise there ("each_time", "never_...").
_STAT_PATTERNS = frozenset(
    {
        "instead_of",
        "also_applies",
        "counts_as",
        "triggers",
        "gain_as_extra",
        "conversion",
        "reflect",
        "consume",
        "excess",
        "per_x",
        "cannot",
        "damage_contributes",
    }
)
# Display and bookkeeping flags, not mechanics.
_DISPLAY_STAT = re.compile(r"(?:^|_)(?:show|display|displayed|visual|ui|hidden|cosmetic|tooltip|description)(?:_|$)|^is_")
_COMPILED_TAGS = tuple((tag, re.compile(rx, re.IGNORECASE)) for tag, rx in _TAGS)

_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")
_RANGE = re.compile(r"\(\s*#\s*(?:-|to)\s*#\s*\)")
_WORD = re.compile(r"[a-z][a-z'-]{3,}")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_PATHISH = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\|/(?:home|users|mnt|tmp|var|opt)/)[^\s'\"]*", re.IGNORECASE)

_AFFIX_FILES = {
    "Item": "ModItem.lua",
    "Jewel": "ModJewel.lua",
    "Desecrated": "ModVeiled.lua",
    "Corruption": "ModCorrupted.lua",
    "Exclusive": "ModItemExclusive.lua",
    "Flask": "ModFlask.lua",
    "Charm": "ModCharm.lua",
}
_ENTITY_COLUMNS = (
    "id",
    "kind",
    "subkind",
    "name",
    "text",
    "patterns_json",
    "categories_json",
    "tags_json",
    "evidence_json",
    "provenance_json",
    "new_terms_json",
    "fingerprint",
    "shape",
    "change",
    "first_seen",
    "score",
    "present",
)


# ---------------------------------------------------------------------------
# Text analysis
# ---------------------------------------------------------------------------


def analyse_lines(
    lines: Iterable[str], machine_lines: Iterable[str] = ()
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ({pattern_id: evidence lines}, sorted resource tags) for some modifier lines.

    ``machine_lines`` are raw stat ids (``stat_id = value``). Only patterns that stat ids express
    reliably are read from them, display flags are skipped, and their evidence is marked ``[stat]``
    and only used when no worded line shows the same pattern.
    """
    evidence: dict[str, list[str]] = {}
    tags: set[str] = set()
    worded = [(" ".join(str(raw).split()), False) for raw in lines]
    stats = [(" ".join(str(raw).split()), True) for raw in machine_lines]
    for line, machine in worded + stats:
        if not line or (machine and _DISPLAY_STAT.search(line.split("=")[0])):
            continue
        probe = line.replace("_", " ")
        for pid, _label, _cat, rx in _COMPILED:
            if machine and pid not in _STAT_PATTERNS:
                continue
            if rx.search(probe):
                found = evidence.setdefault(pid, [])
                if machine and any(not e.startswith("[stat] ") for e in found):
                    continue
                shown = _clip(("[stat] " if machine else "") + line, _MAX_EVIDENCE_CHARS)
                if len(found) < _MAX_EVIDENCE_PER_PATTERN and shown not in found:
                    found.append(shown)
        for tag, rx in _COMPILED_TAGS:
            if tag not in tags and rx.search(probe):
                tags.add(tag)
    return evidence, sorted(tags)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _normal_lines(lines: Iterable[str]) -> list[str]:
    return sorted({" ".join(str(line).split()).lower() for line in lines if str(line).strip()})


def _shape(line: str) -> str:
    return _RANGE.sub("#", _NUMBER.sub("#", line))


def _digest(lines: Iterable[str]) -> str:
    return hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()[:16]


def _fingerprints(lines: list[str]) -> tuple[str, str]:
    normal = _normal_lines(lines)
    return _digest(normal), _digest(sorted({_shape(line) for line in normal}))


def _words(lines: Iterable[str]) -> set[str]:
    return {w for line in lines for w in _WORD.findall(str(line).lower())}


def _safe_error(exc: BaseException) -> str:
    """An error summary without local paths."""
    message = _PATHISH.sub("<path>", str(exc)).strip()
    return _clip(f"{type(exc).__name__}: {message}" if message else type(exc).__name__, 200)


# ---------------------------------------------------------------------------
# Entity collection
# ---------------------------------------------------------------------------


def _rows(conn: sqlite3.Connection, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    cur = conn.execute(sql, tuple(params))
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)).fetchone()
        is not None
    )


def _entity(
    eid: str,
    kind: str,
    subkind: str,
    name: str,
    lines: list[str],
    provenance: dict[str, Any],
    machine_lines: list[str] | None = None,
) -> dict[str, Any]:
    lines = [" ".join(str(line).split()) for line in lines if str(line).strip()]
    machine = [" ".join(str(line).split()) for line in (machine_lines or []) if str(line).strip()]
    return {
        "id": eid,
        "kind": kind,
        "subkind": subkind,
        "name": name,
        "lines": lines,
        "machine_lines": machine,
        "provenance": provenance,
    }


def _unique_id(seen: set[str], base: str) -> str:
    eid, n = base, 2
    while eid in seen:
        eid, n = f"{base}#{n}", n + 1
    seen.add(eid)
    return eid


def _collect_gems(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT id, name, gem_type, availability, description, stats_text FROM gems "
        "WHERE availability != 'retired_or_unavailable' ORDER BY id",
    )
    out = []
    for r in rows:
        kind = "support" if r["gem_type"] == "Support" else "gem"
        lines = [s for s in _SENTENCE.split(r["description"] or "") if s.strip()]
        stats = (r["stats_text"] or "").splitlines()
        out.append(
            _entity(
                f"{kind}:{r['id']}",
                kind,
                r["gem_type"] or "",
                r["name"],
                lines,
                {"source": "index:gems", "key": r["id"], "availability": r["availability"]},
                machine_lines=stats,
            )
        )
    return out


def _collect_passives(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = _rows(
        conn,
        "SELECT id, name, node_type, ascendancy, game_id, stats_text FROM passives "
        "WHERE node_type NOT IN ('ClassStart', 'AscendClassStart') AND stats_text != '' ORDER BY id",
    )
    seen: set[str] = set()
    out = []
    for r in rows:
        key = r["game_id"] or str(r["id"])
        prov = {"source": "index:passives", "key": r["id"], "node_type": r["node_type"]}
        if r["ascendancy"]:
            prov["ascendancy"] = r["ascendancy"]
        out.append(
            _entity(
                _unique_id(seen, f"passive:{key}"),
                "passive",
                r["node_type"] or "",
                r["name"],
                (r["stats_text"] or "").splitlines(),
                prov,
            )
        )
    return out


def _collect_uniques(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = _rows(conn, "SELECT name, base_type, item_class, slot, mods_text FROM uniques ORDER BY name, base_type, id")
    seen: set[str] = set()
    return [
        _entity(
            _unique_id(seen, f"unique:{r['name']}|{r['base_type']}"),
            "unique",
            r["item_class"] or "",
            r["name"],
            (r["mods_text"] or "").splitlines(),
            {"source": "index:uniques", "base_type": r["base_type"], "slot": r["slot"]},
        )
        for r in rows
    ]


def _group_rune_lines(pairs: Iterable[tuple[str, str]]) -> list[str]:
    """[(slot, line)] -> ['[slot, slot] line'] with identical lines merged across slots."""
    slots_by_line: dict[str, list[str]] = {}
    for slot, line in pairs:
        line = " ".join(str(line).split())
        if line:
            slots = slots_by_line.setdefault(line, [])
            if slot not in slots:
                slots.append(slot)
    return [f"[{', '.join(sorted(slots))}] {line}" for line, slots in sorted(slots_by_line.items())]


def _rune_types(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None or not _has_table(conn, "runes"):
        return {}
    try:
        return {r["name"]: r["rune_type"] for r in _rows(conn, "SELECT DISTINCT name, rune_type FROM runes")}
    except sqlite3.Error:
        return {}


def _collect_runes_from_index(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = _rows(conn, "SELECT name, item_type, rune_type, mods_text FROM runes ORDER BY name, item_type")
    by_name: dict[str, list[tuple[str, str]]] = {}
    types: dict[str, str] = {}
    for r in rows:
        types[r["name"]] = r["rune_type"] or ""
        bucket = by_name.setdefault(r["name"], [])
        for line in (r["mods_text"] or "").splitlines():
            bucket.append((r["item_type"], line))
    return [
        _entity(f"rune:{name}", "rune", types.get(name, ""), name, _group_rune_lines(pairs), {"source": "index:runes"})
        for name, pairs in sorted(by_name.items())
        if pairs
    ]


_RUNE_ID = re.compile(r"^(?P<name>.*) \((?P<slot>[^()]*)\)$")


def _collect_runes_from_vendor(data: Any, rune_types: dict[str, str]) -> list[dict[str, Any]]:
    by_name: dict[str, list[tuple[str, str]]] = {}
    for slot, mods in sorted((getattr(data, "runes", None) or {}).items()):
        for mod in mods:
            match = _RUNE_ID.match(str(mod.id))
            name = match.group("name") if match else str(mod.id)
            spec = match.group("slot") if match else str(slot)
            slot_name = spec.split(",")[0].strip() or str(slot)
            for line in str(mod.text or "").split(" / "):
                by_name.setdefault(name, []).append((slot_name, line))
    out = []
    for name, pairs in sorted(by_name.items()):
        lines = _group_rune_lines(pairs)
        if not lines:
            continue
        subkind = rune_types.get(name) or (name.split()[-1] if name.split() else "")
        out.append(_entity(f"rune:{name}", "rune", subkind, name, lines, {"source": "pob2:Data/ModRunes.lua"}))
    return out


def _collect_affixes(data: Any) -> list[dict[str, Any]]:
    """One entity per (affix table, mod group): tiers collapse, distinct wordings stay."""
    out = []
    for table, mods in sorted((getattr(data, "tables", None) or {}).items()):
        groups: dict[str, list[Any]] = {}
        for mod in mods.values():
            if str(getattr(mod, "text", "") or "").strip():
                groups.setdefault(str(getattr(mod, "group", "") or mod.id), []).append(mod)
        for group, members in sorted(groups.items()):
            members.sort(key=lambda m: (int(getattr(m, "level", 0) or 0), str(m.id)))
            by_shape: dict[str, Any] = {}
            for mod in members:  # highest level wins per wording
                by_shape[_shape(str(mod.text).lower())] = mod
            lines: list[str] = []
            for mod in sorted(by_shape.values(), key=lambda m: str(m.text)):
                for line in str(mod.text).split(" / "):
                    if line.strip() and line not in lines:
                        lines.append(line)
            top = members[-1]
            sides = sorted({str(getattr(m, "side", "") or "") for m in members} - {""})
            mod_tags = sorted({str(t) for m in members for t in (getattr(m, "tags", None) or ())})
            prov: dict[str, Any] = {
                "source": f"pob2:Data/{_AFFIX_FILES.get(table, table)}",
                "table": table,
                "group": group,
                "tiers": len(members),
                "levels": [int(getattr(members[0], "level", 0) or 0), int(getattr(top, "level", 0) or 0)],
                "mod_ids": [str(m.id) for m in members[-5:]],
            }
            if sides:
                prov["sides"] = sides
            if mod_tags:
                prov["mod_tags"] = mod_tags[:12]
            name = _clip(_shape(lines[0]) if lines else group, 90)
            subkind = table + (f"/{sides[0]}" if len(sides) == 1 and sides[0] in ("prefix", "suffix") else "")
            out.append(_entity(f"affix:{table}:{group}", "affix", subkind, name, lines, prov))
    return out


def _default_vendor_loader() -> Any:
    from poe2_mcp import gear_validation

    return gear_validation._load_data()


# Replaceable in tests; must return an object with ``tables`` and ``runes`` like gear_validation's.
_VENDOR_LOADER: Callable[[], Any] = _default_vendor_loader


def collect_entities(
    conn: sqlite3.Connection,
    *,
    vendor_loader: Callable[[], Any] | None = None,
    use_vendor: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], dict[str, str]]:
    """Read every scannable entity. Returns (entities, {kind: source}, {kind: unavailable reason})."""
    entities: list[dict[str, Any]] = []
    sources: dict[str, str] = {}
    unavailable: dict[str, str] = {}

    def take(kinds: tuple[str, ...], table: str, fn: Callable[[], list[dict[str, Any]]], label: str) -> None:
        if not _has_table(conn, table):
            for k in kinds:
                unavailable[k] = f"index has no {table} table"
            return
        try:
            got = fn()
        except sqlite3.Error as exc:
            for k in kinds:
                unavailable[k] = _safe_error(exc)
            return
        entities.extend(got)
        for k in kinds:
            sources[k] = label

    take(("gem", "support"), "gems", lambda: _collect_gems(conn), "index")
    take(("passive",), "passives", lambda: _collect_passives(conn), "index")
    take(("unique",), "uniques", lambda: _collect_uniques(conn), "index")

    data = None
    vendor_error = "vendor PoB2 tables not used"
    if use_vendor:
        try:
            data = (vendor_loader or _VENDOR_LOADER)()
        except Exception as exc:  # lupa missing, vendor folder missing, a Lua error...
            vendor_error = _safe_error(exc)
        if data is None and vendor_error == "vendor PoB2 tables not used":
            vendor_error = "vendor PoB2 tables unavailable"

    if data is not None:
        try:
            affixes = _collect_affixes(data)
        except Exception as exc:
            unavailable["affix"] = _safe_error(exc)
        else:
            if affixes:
                entities.extend(affixes)
                sources["affix"] = "pob2"
            else:
                unavailable["affix"] = "vendor PoB2 affix tables are empty"
    else:
        unavailable["affix"] = vendor_error

    runes: list[dict[str, Any]] = []
    if data is not None:
        try:
            runes = _collect_runes_from_vendor(data, _rune_types(conn))
        except Exception:
            runes = []
        if runes:
            sources["rune"] = "pob2"
    if not runes:
        before = len(entities)
        take(("rune",), "runes", lambda: _collect_runes_from_index(conn), "index")
        runes = entities[before:]
        if not runes and "rune" not in unavailable:
            unavailable["rune"] = "no runes in the index"
            sources.pop("rune", None)
    else:
        entities.extend(runes)
    return entities, sources, unavailable


def _analyse_entities(entities: list[dict[str, Any]]) -> None:
    for e in entities:
        evidence, tags = analyse_lines(e["lines"], e["machine_lines"])
        e["evidence"] = evidence
        e["patterns"] = [pid for pid in PATTERN_IDS if pid in evidence]
        e["categories"] = sorted({_PATTERN_CATEGORY[p] for p in e["patterns"]})
        e["tags"] = tags
        e["fingerprint"], e["shape"] = _fingerprints([e["name"], *e["lines"], *e["machine_lines"]])
        e["text"] = "\n".join(e["lines"] + e["machine_lines"])


def _score(entities: list[dict[str, Any]]) -> None:
    """Rarer patterns, several categories, changes and new terms rank higher."""
    freq = Counter(p for e in entities for p in e["patterns"])
    for e in entities:
        score = sum(1.0 + 3.0 / (1.0 + math.log10(1 + freq[p])) for p in e["patterns"])
        score += 0.5 * max(0, len(e["categories"]) - 1)
        score += _CHANGE_BONUS.get(e.get("change", ""), 0.0)
        score += 0.5 * min(4, len(e.get("new_terms") or []))
        e["score"] = round(score, 3)


# ---------------------------------------------------------------------------
# Snapshots and comparison
# ---------------------------------------------------------------------------


def _open_read_only(path: Path) -> sqlite3.Connection:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _read_meta(conn: sqlite3.Connection, table: str) -> dict[str, str]:
    if not _has_table(conn, table):
        return {}
    return {str(k): str(v) for k, v in conn.execute(f"SELECT key, value FROM {table}").fetchall()}


def load_previous_snapshot(path: Path | None, *, vendor_loader: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Read the installed index's last scan, or mine its tables when it predates this module.

    Never writes. An unreadable or missing index gives ``{"source": "none"}`` so every kind is a
    baseline rather than "new".
    """
    empty: dict[str, Any] = {"source": "none", "entities": {}, "kind_sources": {}, "vocab": set()}
    if path is None or not Path(path).exists():
        return empty
    try:
        conn = _open_read_only(Path(path))
    except sqlite3.Error as exc:
        return {**empty, "error": _safe_error(exc)}
    try:
        meta = _read_meta(conn, "discovery_meta")
        index_meta = _read_meta(conn, "meta")
        if meta.get("scan_version") == SCAN_VERSION and _has_table(conn, "discovery_entities"):
            rows = _rows(
                conn,
                "SELECT id, kind, subkind, name, text, provenance_json, fingerprint, shape, first_seen "
                "FROM discovery_entities WHERE present = 1",
            )
            return {
                "source": "snapshot",
                "entities": {r["id"]: r for r in rows},
                "kind_sources": json.loads(
                    meta.get("compare_sources_json") or meta.get("kind_sources_json") or "{}"
                ),
                "vocab": set(json.loads(meta.get("vocab_json") or "[]")),
                "scanned_at": meta.get("scanned_at", ""),
                "pob2_commit": meta.get("pob2_commit", ""),
            }
        # An index from before this module (or an older scan format): mine its own tables. The vendor
        # tables on disk now are the *new* ones, so they never stand in for the previous affixes.
        entities, kind_sources, _ = collect_entities(conn, use_vendor=False)
        _analyse_entities(entities)
        return {
            "source": "tables",
            "entities": {
                e["id"]: {
                    "id": e["id"],
                    "kind": e["kind"],
                    "subkind": e["subkind"],
                    "name": e["name"],
                    "text": e["text"],
                    "provenance_json": json.dumps(e["provenance"]),
                    "fingerprint": e["fingerprint"],
                    "shape": e["shape"],
                    "first_seen": "",
                }
                for e in entities
            },
            "kind_sources": kind_sources,
            "vocab": _words(line for e in entities for line in e["lines"]),
            "scanned_at": "",
            "pob2_commit": index_meta.get("pob2_commit", ""),
        }
    except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        return {**empty, "error": _safe_error(exc)}
    finally:
        conn.close()


def compare_with_previous(
    entities: list[dict[str, Any]],
    kind_sources: dict[str, str],
    unavailable: dict[str, str],
    previous: dict[str, Any],
    scanned_at: str,
) -> dict[str, Any]:
    """Mark change states in place; returns removed/carried entities, new terms and compared kinds."""
    prev_entities: dict[str, dict[str, Any]] = previous.get("entities") or {}
    prev_kinds = Counter(r["kind"] for r in prev_entities.values())
    prev_sources = previous.get("kind_sources") or {}
    compared = {
        k
        for k in kind_sources
        if prev_kinds.get(k, 0) > 0 and prev_sources.get(k) == kind_sources[k]
    }
    for e in entities:
        known = prev_entities.get(e["id"])
        old = known if e["kind"] in compared else None
        if e["kind"] not in compared:
            e["change"] = CHANGE_BASELINE
        elif old is None:
            e["change"] = CHANGE_NEW
        elif old["fingerprint"] == e["fingerprint"]:
            e["change"] = CHANGE_UNCHANGED
        elif old["shape"] == e["shape"]:
            e["change"] = CHANGE_VALUES
        else:
            e["change"] = CHANGE_CHANGED
        e["first_seen"] = (known or {}).get("first_seen") or scanned_at

    current_ids = {e["id"] for e in entities}
    removed: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    for pid, old in sorted(prev_entities.items()):
        if pid in current_ids:
            continue
        try:
            prov = json.loads(old.get("provenance_json") or "{}")
        except ValueError:
            prov = {}
        e = _entity(pid, old["kind"], old.get("subkind") or "", old["name"], (old.get("text") or "").splitlines(), prov)
        if old["kind"] in compared:
            e["change"] = CHANGE_REMOVED
            removed.append(e)
        elif old["kind"] in unavailable and old["kind"] not in kind_sources and previous.get("source") == "snapshot":
            # Not scanned this time (for example the vendor tables failed to load): keep the last
            # snapshot so the next build can still compare, but say it was not re-scanned.
            e["change"] = CHANGE_CARRIED
            carried.append(e)
        else:
            continue
        e["first_seen"] = old.get("first_seen") or ""
    _analyse_entities(removed + carried)
    for e in removed + carried:  # keep the stored fingerprints, not re-derived ones
        old = prev_entities[e["id"]]
        e["fingerprint"], e["shape"] = old["fingerprint"], old["shape"]

    new_terms: Counter[str] = Counter()
    prev_vocab: set[str] = previous.get("vocab") or set()
    if prev_vocab:
        for e in entities:
            if e["kind"] not in compared or e["change"] not in (CHANGE_NEW, CHANGE_CHANGED):
                continue
            fresh = sorted(_words(e["lines"]) - prev_vocab)
            e["new_terms"] = fresh[:10]
            new_terms.update(fresh)
    # Sources the next build compares against: this scan's, plus kinds carried over unscanned.
    compare_sources = dict(kind_sources)
    for e in carried:
        if e["kind"] in prev_sources:
            compare_sources.setdefault(e["kind"], prev_sources[e["kind"]])
    return {
        "compare_sources": compare_sources,
        "removed": removed,
        "carried": carried,
        "compared_kinds": sorted(compared),
        "new_terms": [t for t, _ in sorted(new_terms.items(), key=lambda kv: (-kv[1], kv[0]))[:50]],
    }


# ---------------------------------------------------------------------------
# Build-time scan (writes only to the staging database it is given)
# ---------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE discovery_entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    subkind TEXT NOT NULL,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    patterns_json TEXT NOT NULL,
    categories_json TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    provenance_json TEXT NOT NULL,
    new_terms_json TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    shape TEXT NOT NULL,
    change TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    score REAL NOT NULL,
    present INTEGER NOT NULL
);
CREATE INDEX idx_discovery_kind ON discovery_entities(kind);
CREATE INDEX idx_discovery_change ON discovery_entities(change);
CREATE TABLE discovery_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _drop_tables(conn: sqlite3.Connection) -> None:
    conn.execute("DROP TABLE IF EXISTS discovery_entities")
    conn.execute("DROP TABLE IF EXISTS discovery_meta")


def _summary_counts(entities: list[dict[str, Any]]) -> dict[str, Any]:
    present = [e for e in entities if e["change"] != CHANGE_REMOVED]
    hit = [e for e in present if e["patterns"]]
    return {
        "entities_by_kind": dict(sorted(Counter(e["kind"] for e in present).items())),
        "hits_by_kind": dict(sorted(Counter(e["kind"] for e in hit).items())),
        "hits_by_pattern": dict(sorted(Counter(p for e in hit for p in e["patterns"]).items())),
        "hits_by_category": dict(sorted(Counter(c for e in hit for c in e["categories"]).items())),
        "changes": dict(sorted(Counter(e["change"] for e in entities).items())),
    }


def run_discovery_scan(
    conn: sqlite3.Connection,
    *,
    previous_db: Path | None = None,
    vendor_loader: Callable[[], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan the staging index ``conn`` and store the results in it, in one transaction.

    ``previous_db`` is the installed index to compare with; it is opened read-only. Raises on
    failure after rolling back, so the staging database is left without discovery tables.
    """
    scanned_at = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    entities, kind_sources, unavailable = collect_entities(conn, vendor_loader=vendor_loader)
    if not entities:
        raise RuntimeError("nothing to scan: the index has no gems, passives, uniques, affixes or runes")
    _analyse_entities(entities)
    previous = load_previous_snapshot(previous_db)
    diff = compare_with_previous(entities, kind_sources, unavailable, previous, scanned_at)
    everything = entities + diff["removed"] + diff["carried"]
    _score(everything)
    counts = _summary_counts(everything)
    index_meta = _read_meta(conn, "meta")
    meta = {
        "scan_version": SCAN_VERSION,
        "scanned_at": scanned_at,
        "pob2_commit": index_meta.get("pob2_commit", ""),
        "kind_sources_json": json.dumps(kind_sources, sort_keys=True),
        "compare_sources_json": json.dumps(diff["compare_sources"], sort_keys=True),
        "unavailable_json": json.dumps(unavailable, sort_keys=True),
        "compared_kinds_json": json.dumps(diff["compared_kinds"]),
        "previous_json": json.dumps(
            {
                "source": previous.get("source", "none"),
                "scanned_at": previous.get("scanned_at", ""),
                "pob2_commit": previous.get("pob2_commit", ""),
                **({"error": previous["error"]} if previous.get("error") else {}),
            },
            sort_keys=True,
        ),
        "counts_json": json.dumps(counts, sort_keys=True),
        "new_terms_json": json.dumps(diff["new_terms"]),
        "vocab_json": json.dumps(sorted(_words(line for e in entities for line in e["lines"]))),
        "patterns_json": json.dumps(list(PATTERN_IDS)),
    }

    if conn.in_transaction:
        conn.commit()
    try:
        conn.execute("BEGIN")
        _drop_tables(conn)
        # executescript() would COMMIT first, so the schema runs statement by statement instead.
        for statement in (s.strip() for s in _SCHEMA.split(";")):
            if statement:
                conn.execute(statement)
        conn.executemany(
            f"INSERT INTO discovery_entities ({', '.join(_ENTITY_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in _ENTITY_COLUMNS)})",
            (_row_values(e) for e in everything),
        )
        conn.executemany("INSERT INTO discovery_meta (key, value) VALUES (?, ?)", sorted(meta.items()))
        conn.commit()
    except BaseException:
        conn.rollback()
        try:
            _drop_tables(conn)
            conn.commit()
        except sqlite3.Error:
            pass
        raise
    return {
        "status": "ok",
        "scan_version": SCAN_VERSION,
        "scanned_at": scanned_at,
        "previous": json.loads(meta["previous_json"]),
        "compared_kinds": diff["compared_kinds"],
        "unavailable": unavailable,
        "counts": counts,
        "new_terms": diff["new_terms"][:20],
    }


def run_discovery_scan_safe(conn: sqlite3.Connection, **kwargs: Any) -> dict[str, Any]:
    """``run_discovery_scan`` for the index build: a failed scan never fails the build."""
    try:
        return run_discovery_scan(conn, **kwargs)
    except Exception as exc:
        return {"status": "failed", "error": _safe_error(exc)}


def _row_values(e: dict[str, Any]) -> tuple[Any, ...]:
    return (
        e["id"],
        e["kind"],
        e["subkind"],
        e["name"],
        e["text"],
        json.dumps(e["patterns"]),
        json.dumps(e["categories"]),
        json.dumps(e["tags"]),
        json.dumps(e["evidence"], sort_keys=True),
        json.dumps(e["provenance"], sort_keys=True),
        json.dumps(e.get("new_terms") or []),
        e["fingerprint"],
        e["shape"],
        e["change"],
        e.get("first_seen") or "",
        float(e.get("score") or 0.0),
        0 if e["change"] == CHANGE_REMOVED else 1,
    )


# ---------------------------------------------------------------------------
# Query API
# ---------------------------------------------------------------------------

_CACHE: dict[tuple[str, ...], dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 4


def _cache_key(conn: sqlite3.Connection) -> tuple[str, ...] | None:
    try:
        files = [str(r[2]) for r in conn.execute("PRAGMA database_list").fetchall() if r[1] == "main"]
        if not files or not files[0]:
            return None  # in-memory database: never cache
        index_meta = _read_meta(conn, "meta")
        scan_meta = _read_meta(conn, "discovery_meta")
    except sqlite3.Error:
        return None
    return (files[0], index_meta.get("built_at", ""), index_meta.get("pob2_commit", ""), scan_meta.get("scanned_at", ""))


def _entities_from_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    meta = _read_meta(conn, "discovery_meta")
    rows = _rows(conn, f"SELECT {', '.join(_ENTITY_COLUMNS)} FROM discovery_entities")
    entities = []
    for r in rows:
        entities.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "subkind": r["subkind"],
                "name": r["name"],
                "text": r["text"],
                "patterns": json.loads(r["patterns_json"]),
                "categories": json.loads(r["categories_json"]),
                "tags": json.loads(r["tags_json"]),
                "evidence": json.loads(r["evidence_json"]),
                "provenance": json.loads(r["provenance_json"]),
                "new_terms": json.loads(r["new_terms_json"]),
                "change": r["change"],
                "first_seen": r["first_seen"],
                "score": r["score"],
            }
        )
    return {
        "source": "snapshot",
        "entities": entities,
        "kind_sources": json.loads(meta.get("kind_sources_json") or "{}"),
        "unavailable": json.loads(meta.get("unavailable_json") or "{}"),
        "compared_kinds": json.loads(meta.get("compared_kinds_json") or "[]"),
        "previous": json.loads(meta.get("previous_json") or "{}"),
        "new_terms": json.loads(meta.get("new_terms_json") or "[]"),
        "scanned_at": meta.get("scanned_at", ""),
        "scan_version": meta.get("scan_version", ""),
        "pob2_commit": meta.get("pob2_commit", ""),
    }


def _entities_from_tables(conn: sqlite3.Connection) -> dict[str, Any]:
    entities, kind_sources, unavailable = collect_entities(conn)
    _analyse_entities(entities)
    for e in entities:
        e["change"] = CHANGE_UNKNOWN
        e["first_seen"] = ""
        e["new_terms"] = []
    _score(entities)
    return {
        "source": "live_fallback",
        "entities": entities,
        "kind_sources": kind_sources,
        "unavailable": unavailable,
        "compared_kinds": [],
        "previous": {},
        "new_terms": [],
        "scanned_at": "",
        "scan_version": SCAN_VERSION,
        "pob2_commit": _read_meta(conn, "meta").get("pob2_commit", ""),
    }


def _load(conn: sqlite3.Connection) -> dict[str, Any]:
    key = _cache_key(conn)
    if key is not None:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
        if hit is not None:
            return hit
    meta = _read_meta(conn, "discovery_meta")
    if meta.get("scan_version") == SCAN_VERSION and _has_table(conn, "discovery_entities"):
        loaded = _entities_from_snapshot(conn)
    else:
        loaded = _entities_from_tables(conn)
        if meta:
            loaded["notes"] = ["The stored scan uses another format; mined the index tables instead."]
    for e in loaded["entities"]:
        e["_hay"] = " ".join(
            [e["name"], e["kind"], e["subkind"], e["text"], *e["patterns"], *e["categories"], *e["tags"]]
        ).lower().replace("_", " ")
    if key is not None:
        with _CACHE_LOCK:
            while len(_CACHE) >= _CACHE_MAX:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = loaded
    return loaded


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _resolve_kind(kind: str) -> tuple[str, str, str | None]:
    """Return (kind, passive node type or '', error)."""
    k = (kind or "").strip().lower()
    if not k:
        return "", "", None
    if k in _PASSIVE_SUBKINDS:
        return "passive", _PASSIVE_SUBKINDS[k], None
    k = _KIND_ALIASES.get(k, k)
    if k not in KINDS:
        return "", "", f"Unknown kind {kind!r}."
    return k, "", None


def _hit(e: dict[str, Any], tokens: list[str]) -> dict[str, Any]:
    evidence = [
        {"pattern": p, "category": _PATTERN_CATEGORY.get(p, ""), "text": line}
        for p in e["patterns"]
        for line in (e["evidence"].get(p) or [])
    ]
    if tokens:  # evidence for a pattern the query names comes first, then lines that show the query
        def focus(item: dict[str, str]) -> int:
            names = " ".join((item["pattern"], _PATTERN_LABEL.get(item["pattern"], ""), item["category"]))
            names = names.lower().replace("_", " ")
            line = item["text"].lower().replace("_", " ")
            if all(t in names for t in tokens):
                return 0
            return 1 if all(t in line or t in names for t in tokens) else 2

        evidence.sort(key=focus)
    return {
        "id": e["id"],
        "name": e["name"],
        "kind": e["kind"],
        "subkind": e["subkind"],
        "text": _clip(e["text"], _MAX_TEXT_CHARS),
        "patterns": list(e["patterns"]),
        "pattern_labels": [_PATTERN_LABEL.get(p, p) for p in e["patterns"]],
        "categories": list(e["categories"]),
        "evidence": evidence,
        "tags": list(e["tags"]),
        "change": e["change"],
        "first_seen": e.get("first_seen") or "",
        "new_terms": list(e.get("new_terms") or []),
        "provenance": dict(e["provenance"]),
        "score": e.get("score", 0.0),
    }


def scan_modifiers(
    conn: sqlite3.Connection,
    query: str = "",
    *,
    changed_only: bool = False,
    limit: int = 20,
    kind: str = "",
) -> dict[str, Any]:
    """Find unusual modifiers in the index, or the entities that changed since the last build.

    * ``query``: words that must all appear in the name, text, pattern ids, categories or tags
      (``"instead of"``, ``"gain_as_extra mana"``, ``"reflect"``...). Empty lists everything.
    * ``changed_only``: entities that are new, changed, value-changed or removed since the previous
      build, including ordinary ones with no unusual wording. Needs a scan made by an index build.
    * ``kind``: gem, support, passive, keystone, notable, unique, affix or rune.
    * ``limit``: 1 to 200 hits, best first.

    Read-only. Returns ``hits``, ``total_matches``, ``counts``, ``coverage`` and ``notes``; on a
    database error or a bad argument it returns those with an ``error`` and no hits.
    """
    try:
        limit = max(1, min(MAX_LIMIT, int(limit)))
    except (TypeError, ValueError):
        limit = 20
    query = str(query or "")[:_MAX_QUERY_CHARS]
    tokens = [t for t in query.lower().replace("_", " ").split() if t][:12]
    want_kind, want_node, kind_error = _resolve_kind(kind)
    base: dict[str, Any] = {
        "query": query,
        "kind": kind or "",
        "changed_only": bool(changed_only),
        "limit": limit,
        "total_matches": 0,
        "hits": [],
        "notes": [],
    }
    if kind_error:
        return {
            **base,
            "error": kind_error,
            "valid_kinds": list(KINDS) + sorted(_PASSIVE_SUBKINDS),
            "counts": {},
            "coverage": {},
        }
    try:
        loaded = _load(conn)
    except (sqlite3.Error, ValueError) as exc:
        return {**base, "error": f"Could not read the index: {_safe_error(exc)}", "counts": {}, "coverage": {}}

    notes = list(loaded.get("notes") or [])
    if loaded["source"] == "live_fallback":
        notes.append("No discovery scan is stored in this index; mined it read-only. Rebuild the index to track changes.")
        if changed_only:
            notes.append("changed_only needs a scan from an index build, so nothing is marked as changed.")

    def keep(e: dict[str, Any]) -> bool:
        if want_kind and e["kind"] != want_kind:
            return False
        if want_node and e["subkind"] != want_node:
            return False
        if changed_only:
            if e["change"] not in CHANGED_STATES:
                return False
        elif not e["patterns"] or e["change"] in (CHANGE_REMOVED,):
            return False
        return all(t in e["_hay"] for t in tokens)

    matched = [e for e in loaded["entities"] if keep(e)]
    if changed_only:
        matched.sort(key=lambda e: (_CHANGE_RANK.get(e["change"], 9), -float(e.get("score") or 0), e["kind"], e["name"], e["id"]))
    else:
        matched.sort(key=lambda e: (-float(e.get("score") or 0), e["kind"], e["name"], e["id"]))

    present = [e for e in loaded["entities"] if e["change"] != CHANGE_REMOVED]
    counts = {
        "entities_by_kind": dict(sorted(Counter(e["kind"] for e in present).items())),
        "unusual_by_kind": dict(sorted(Counter(e["kind"] for e in present if e["patterns"]).items())),
        "changes": dict(sorted(Counter(e["change"] for e in loaded["entities"]).items())),
        "matches_by_kind": dict(sorted(Counter(e["kind"] for e in matched).items())),
        "matches_by_category": dict(sorted(Counter(c for e in matched for c in e["categories"]).items())),
        "matches_by_pattern": dict(sorted(Counter(p for e in matched for p in e["patterns"]).items())),
        "matches_by_change": dict(sorted(Counter(e["change"] for e in matched).items())),
    }
    coverage = {
        "source": loaded["source"],
        "kinds": sorted(loaded["kind_sources"]),
        "kind_sources": dict(loaded["kind_sources"]),
        "unavailable": dict(loaded["unavailable"]),
        "compared_kinds": list(loaded["compared_kinds"]),
        "patterns": [{"id": p[0], "label": p[1], "category": p[2]} for p in PATTERNS],
        "scan_version": loaded["scan_version"],
        "scanned_at": loaded["scanned_at"],
        "pob2_commit": loaded["pob2_commit"],
        "previous": dict(loaded["previous"]),
    }
    if coverage["kind_sources"].get("rune") == "index":
        notes.append("Rune results use stored index text. The full PoB2 rune table was unavailable.")
    for k, reason in sorted(loaded["unavailable"].items()):
        notes.append(f"{k} not covered: {reason}")
    return {
        **base,
        "source": loaded["source"],
        "total_matches": len(matched),
        "hits": [_hit(e, tokens) for e in matched[:limit]],
        "new_terms": list(loaded["new_terms"][:20]),
        "counts": counts,
        "coverage": coverage,
        "notes": notes,
    }
