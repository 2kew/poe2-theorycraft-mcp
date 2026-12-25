"""Rules about persistent skills that PoB2 does not enforce: it counts a second Companion, a mount without the weapon it needs, or
Raging Spirits nobody summons as if they worked. Read from the gems' own descriptions."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

_WIELDING_RE = re.compile(r"while you(?:'re| are) wielding an? ([A-Z][\w ]*?(?:(?:,| or) (?:an? )?[A-Z][\w ]*?)*)[.,]")


def _gem(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    plain = {"Spectre": "Summon Spectre", "Companion": "Tamed Companion"}.get(name.split(":")[0].strip(), name) if ":" in name else name
    return conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered, availability = 'retired_or_unavailable' LIMIT 1", (plain,)).fetchone()


def _types(row: sqlite3.Row) -> set[str]:
    return set(json.loads(row["skill_types_json"] or "[]"))


def _counts_as_companion(row: sqlite3.Row) -> bool:
    return {"CreatesCompanion", "HasReservation"} <= _types(row) and "does not count toward your Companion limit" not in str(row["description"])


def _fire_spell(row: sqlite3.Row) -> bool:
    tags = {str(t).lower() for t in json.loads(row["tags_json"] or "[]")}
    return row["gem_type"] == "Spell" and "fire" in tags and not {"persistent", "minion", "curse"} & tags


def problems(conn: sqlite3.Connection, skills: list[tuple[str, int]], held: set[str], passives: set[int]) -> list[dict[str, str]]:
    """What the game would not allow. `skills` are (name, how many) of the enabled active gems, `held` the weapon classes in hand."""
    rows = [(name, count, row) for name, count in skills if (row := _gem(conn, name))]
    out: list[dict[str, str]] = []
    companions = [(name, count) for name, count, row in rows if _counts_as_companion(row)]
    allowed = 1
    if passives:
        marks = ",".join("?" * len(passives))
        if conn.execute(f"SELECT 1 FROM passives WHERE id IN ({marks}) AND stats_text LIKE '%two Companions of different types%' LIMIT 1", list(passives)).fetchone():
            allowed = 2
    several = next((name for name, count in companions if count > 1), None)
    if several or len(companions) > allowed:
        names = [name for name, _ in companions]
        out.append({"skill": several or names[-1], "kind": "companion_limit", "message":
                    f"The game allows {'two Companions of different types' if allowed == 2 else 'one Companion'}, and this build has {sum(c for _, c in companions)}: {', '.join(names)}. "
                    + ("Take one out." if allowed == 2 else "Take one out, or allocate Trusted Kinship, which allows two of different types.")})
    for name, _, row in rows:
        text = str(row["description"] or "")
        if (found := _WIELDING_RE.search(text)) and "Persistent" in _types(row):
            kinds = [k.strip() for k in re.split(r",| or ", found.group(1)) if k.strip()]
            if not set(kinds) & held:
                out.append({"skill": name, "kind": "weapon", "message": f"{name} only works while you wield a {' or '.join(kinds)}, and this build holds {' and '.join(sorted(held)) or 'no weapon'}. Take it out and use the Spirit for something else."})
        if re.search(r"Fire Spells you\b.*\bsummon Raging Spirits", text) and not any(_fire_spell(r) for n, _, r in rows if n != name):
            out.append({"skill": name, "kind": "no_fire_spell", "message": f"{name} are only summoned by Fire Spells you cast, and this build has none, so the Spirit is wasted. Add a Fire Spell or take {name} out."})
    return out


def _of_build(conn: sqlite3.Connection, stats: dict[str, Any]) -> tuple[list[tuple[str, int]], set[str], set[int]]:
    skills = []
    for group in stats.get("skills") or []:
        if group.get("enabled", True):
            skills += [(str(g["name"]), int(float(g.get("count") or 1))) for g in group.get("gems") or [] if g.get("name") and not g.get("support") and g.get("enabled", True)]
    worn = stats.get("equipment") or {}
    held = set()
    for slot in ("Weapon 1", "Weapon 2"):
        base = str((worn.get(slot) or {}).get("base_name") or "")
        if base and (row := conn.execute("SELECT item_class FROM bases WHERE name = ? LIMIT 1", (base,)).fetchone()):
            held.add(str(row["item_class"]))
    return skills, held, set(map(int, (stats.get("character") or {}).get("allocated_node_ids") or []))


def of_build(conn: sqlite3.Connection, stats: dict[str, Any]) -> list[dict[str, str]]:
    return problems(conn, *_of_build(conn, stats))


def allows(conn: sqlite3.Connection, stats: dict[str, Any], name: str) -> bool:
    """Whether adding this skill keeps the build legal. What is wrong already does not count against it."""
    skills, held, passives = _of_build(conn, stats)
    return len(problems(conn, [*skills, (name, 1)], held, passives)) <= len(problems(conn, skills, held, passives))
