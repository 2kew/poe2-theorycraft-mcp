"""Where a main skill that is not simply a cut gem comes from, and what it needs before it deals damage.

A player's main damage can come from a skill an ascendancy, item or base grants (Demon Form, Exsanguinate, a djinn), a monster bound
into a gem (spectres, companions), a skill socketed in another gem (Spell Totem, Cast on Critical) or a state that only
changes other skills. The functions here read that from the game data and set it up in PoB2; drafting.py and server.py use them.
Nothing is keyed to one build: the kind of a skill follows from its types and text, and every choice is measured."""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
from typing import Any

from poe2_mcp import db, draft_preferences, headline, item_classes, progression_validation
from poe2_mcp.reachable_damage import rate_known

ASCENDANCY_FROM_LEVEL = 22
# Minions made from a monster: the gem is cut by using the second one on that monster.
BOUND_MINIONS = {"Summon Spectre": "Bind Spectre", "Tamed Companion": "Tame Beast"}
_BOUND_KIND = {"Summon Spectre": "Spectre", "Tamed Companion": "Companion"}
_GRANT_RE = re.compile(r"^(?:\{[^}]*\})*Grants Skill: (?:Level \S+ )?(.+?)\s*$", re.M)
_NO_PLAYER_WEAPON = ("Suggested Weapon",)
# A monster's skill that only goes off when it dies or as the second half of another one: PoB2 counts it used back to back.
_SECONDARY_RE = re.compile(r"death|explo|impact|cliff|empowered|donut", re.I)
_MOST_ATTACKS = 5.0  # a second. A few monsters have no attack time in the data, and PoB2 then lets them attack 30 times a second


def cut_level(gem: str, level: int) -> int | None:
    """Gem level a character of this level can have. A bound monster's gem is as high as the gem that binds it."""
    return progression_validation.best_gem_level(_cut_from(gem), level)


def usable_from(gem: str) -> int | None:
    """Character level from which this gem can be had, read the same way."""
    return progression_validation.usable_from_level(_cut_from(gem))


def _cut_from(gem: str) -> str:
    cut = BOUND_MINIONS.get(gem, gem)
    if gem in BOUND_MINIONS and progression_validation.usable_from_level(cut) is None:  # newer data has no gem Bind Spectre
        return next((c for c in BOUND_MINIONS.values() if progression_validation.usable_from_level(c) is not None), cut)  # cut at the same level
    return cut


# ---------------------------------------------------------------- what the player asked for


def split_request(conn: sqlite3.Connection, text: str, payload: str | None = None) -> tuple[str, str | None]:
    """('Spell Totem', 'Firebolt') from 'Spell Totem + Firebolt', 'Firebolt Spell Totem' or 'Cast on Critical with Comet';
    ('Tamed Companion', 'Quadrilla') from 'Companion: Quadrilla'. The named payload argument wins."""
    return resolve_request(conn, text, payload)[:2]


_SAME_NAME = 0.88  # this close, a misspelt name is not doubted
_MONSTER_WORDS = {"companion": "Tamed Companion", "beast companion": "Tamed Companion", "spectre": "Summon Spectre", "raise spectre": "Summon Spectre"}


def resolve_request(conn: sqlite3.Connection, text: str, payload: str | None = None) -> tuple[str, str | None, list[str]]:
    """The gem, what goes in it, and a sentence for every name that was read as another one. Each part of a combination counts: one
    that names no skill is refused, never left out."""
    text, payload = str(text or "").strip(), (str(payload).strip() if payload and str(payload).strip() else None)
    read: list[str] = []
    gem, inside = _parts_of(conn, text, read)
    if payload and gem not in BOUND_MINIONS:  # a monster's name is looked up in PoB2's own list
        payload = _skill_named(conn, payload, read)
    if payload and inside and inside.lower() != payload.lower():
        read.append(f"payload names {payload}, so {inside} in the skill's name was not used.")
    return gem, payload or inside, read


def request_names(conn: sqlite3.Connection, text: str) -> list[str]:
    """The skills a request names, read as draft_stage reads it: the gem, then what goes in it. A name that is no gem (PoB2's own name for
    a part of one) stays as written, so that a tool can still compare it with what it measured."""
    try:
        return [n for n in resolve_request(conn, text)[:2] if n]
    except ValueError:
        return [p.strip() for p in str(text).split("+") if p.strip()]


def request_text(conn: sqlite3.Connection, text: str) -> tuple[str, str]:
    """(the request in the form every tool reads, what to tell the player about it). Nothing is refused here."""
    asked = " ".join(str(text or "").split())
    try:
        gem, inside, read = resolve_request(conn, asked)
    except ValueError as exc:
        return asked, str(exc)
    plain = f"{gem} + {inside}" if inside else gem
    return plain, " ".join([*read, "Check that this is what the player meant."]) if read else ""


def _in_a_totem(conn: sqlite3.Connection, text: str) -> tuple[str, str] | None:
    """('Spell Totem', 'Fireball') from 'Fireball totem': players name the skill, not the gem that lets a totem use it."""
    said = re.fullmatch(r"(.+?)\s+totems?", text, re.I)
    if not said or _split(conn, text) or any(c.lower() in text.lower() for c in _carrier_names(conn)) or _close(conn, text, _SAME_NAME)[0]:
        return None
    skill = _known(conn, said.group(1)) or _close(conn, said.group(1), _SAME_NAME)[0]
    row = _gem_row(conn, skill) if skill else None
    if row is None:
        return None
    mine, uses = set(json.loads(row["tags_json"] or "[]")), {w for w in str(row["weapon_types"] or "").split(", ") if w}
    for totem in conn.execute("SELECT * FROM gems WHERE gem_type = 'Totem' AND availability = 'craftable' ORDER BY name"):
        rule = _payload_rule(totem) if kind_of(totem) == "carrier" else None
        if rule and rule[0] <= mine and (not rule[1] or uses & set(rule[1])):
            return totem["name"], skill
    return None


def _parts_of(conn: sqlite3.Connection, text: str, read: list[str]) -> tuple[str, str | None]:
    if known := _known(conn, text):
        return known, None
    if placed := _in_a_totem(conn, text):
        read.append(f"'{text}' was read as {placed[0]} + {placed[1]}.")
        return placed
    spoken = re.sub(r"\bcast on crit(?:ical)?s?(?: (?:strike|hit)s?)?\b", "Cast on Critical", text, flags=re.I)  # its name in the first game
    if spoken != text:
        read.append(_read_as(text, spoken) if _known(conn, spoken) else f"'{text}' was read as {spoken}.")
        text = spoken
        if known := _known(conn, text):
            return known, None
    if found := re.match(r"^(?:tamed )?(companion|(?:summon |raise )?spectre)s?\s*[:(+]\s*(.+?)\)?$", text, re.I):
        return "Tamed Companion" if found.group(1).lower() == "companion" else "Summon Spectre", found.group(2).strip()
    if gem := _MONSTER_WORDS.get(text.lower().rstrip("s")):
        return gem, None
    # The parts come first: 'Cast on Elemental Ailment + Arc' is so close to one gem's name that Arc would be lost as a misspelling.
    # The whole text is compared only when no part of it is a gem: 'Shok and Awe'.
    parts, whole = _split(conn, text) or _beside_a_carrier(conn, text, sure=True), None
    if not any(_known(conn, p) for p in parts) and (whole := _close(conn, text, _SAME_NAME)[0]):
        parts = []
    elif not parts:
        parts = _beside_a_carrier(conn, text, sure=False)  # 'CoC Comet'
    if len(parts) < 2:
        if whole:
            read.append(_read_as(text, whole))
        return whole or _skill_named(conn, text, read), None
    names = list(dict.fromkeys(_skill_named(conn, p, read, whole=text) for p in parts))
    if len(names) > 2:
        raise ValueError(f"'{text}' names {len(names)} skills ({', '.join(names)}). Name the main skill and at most one that goes in it. The draft adds the other buttons itself.")
    if len(names) < 2:
        return names[0], None
    kinds = {n: kind_of(_gem_row(conn, n)) for n in names}
    first = next((n for k in ("carrier", "state") for n in names if kinds[n] == k), names[0])
    return first, next(n for n in names if n != first)


_BETWEEN = re.compile(r"\s*(?:[+/>:,&()\[\]]|(?<=\s)[-–—]+>?(?=\s)|\b(?:with|using|and|casting|triggering|inside)\b)\s*", re.I)


def _split(conn: sqlite3.Connection, text: str) -> list[str]:
    """The parts of a text with separators, else []. A gem with one in its own name ('Shock and Awe') stays whole."""
    held = [name for low, name in _names(conn)[0].items() if low in text.lower() and _BETWEEN.search(name)]
    names = "|".join(re.escape(n) for n in sorted(held, key=len, reverse=True))
    parts = [p.strip() for p in (re.split(f"({names})|{_BETWEEN.pattern}", text, flags=re.I) if held else _BETWEEN.split(text)) if p and p.strip()]
    return parts if len(parts) > 1 else []


def _beside_a_carrier(conn: sqlite3.Connection, text: str, sure: bool) -> list[str]:
    """The two halves of a text without a separator when one is a totem, trigger or other meta gem, else []. `sure`: written in full."""
    words, carriers = text.split(), set(_carrier_names(conn))
    for at in sorted(range(1, len(words)), key=lambda i: -max(i, len(words) - i)):
        sides = [" ".join(words[:at]), " ".join(words[at:])]
        if carriers & {_known(conn, p) or (None if sure else _initials(conn, p) or _close(conn, p, _SAME_NAME)[0]) for p in sides}:
            return sides
    return []


def _read_as(asked: str, name: str) -> str:
    return f"'{asked}' is not a gem name and was read as {name}."


def _skill_named(conn: sqlite3.Connection, asked: str, read: list[str], whole: str | None = None) -> str:
    """The skill gem with this name, these initials or one clearly closest to it. Raises when there is none."""
    if known := _known(conn, asked):
        return known
    name, close = _initials(conn, asked), []
    if not name:
        name, close = _close(conn, asked)
    if not name:
        where = f" in '{whole}'" if whole else ""
        hint = f" Did you mean: {', '.join(close)}?" if close else ""
        support = conn.execute("SELECT name FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' LIMIT 1", (asked.lower(),)).fetchone()
        raise ValueError(f"'{asked}'{where} is {'a support gem, which the draft chooses itself' if support else 'not a skill gem'}.{hint} Find one with search_gems.")
    read.append(_read_as(asked, name))
    return name


def _initials(conn: sqlite3.Connection, asked: str) -> str | None:
    """'CoC' is Cast on Critical. Only three letters or more that fit one gem."""
    if not re.fullmatch(r"[A-Za-z]{3,6}", asked):
        return None
    found = {r[0] for r in conn.execute("SELECT DISTINCT name FROM gems WHERE gem_type != 'Support' AND availability = 'craftable'")
             if "".join(w[0] for w in r[0].lower().split()) == asked.lower()}
    return found.pop() if len(found) == 1 else None


def _close(conn: sqlite3.Connection, asked: str, least: float = 0.0) -> tuple[str | None, list[str]]:
    """(the one gem this name can only mean, or None, and the gems it may mean). A name with a word that belongs to no part of the
    gem's name is not that gem: 'Boneshatter Comet' is not a misspelt Boneshatter."""
    names = [r[0] for r in conn.execute("SELECT name FROM gems WHERE gem_type != 'Support' AND unique_triggered = 0 ORDER BY availability != 'craftable', name")]
    close = draft_preferences.closest_skill_names(asked, names)

    def alike(a: str, b: str) -> float:
        a, b = (re.sub(r"[^a-z0-9]+", "", t.lower()) for t in (a, b))
        return difflib.SequenceMatcher(None, a, b).ratio()

    def covers(name: str) -> bool:
        if len(asked.split()) < len(name.split()) and not name.lower().startswith(asked.lower()) and alike(asked, name) < 0.75:
            return False  # 'minions' is a word in a gem's name, not the gem
        return alike(asked, name) >= _SAME_NAME or all(max(alike(w, n) for n in name.split()) >= 0.6 for w in asked.split())

    if sum(asked.lower() in n.lower() for n in close) > 1:
        return None, close  # 'concoction' or 'ballista': several gems share the word
    fits = [n for n in close if covers(n) and alike(asked, n) >= least]
    if len(fits) > 1:
        fits = [n for n in fits if alike(asked, n) >= max(_SAME_NAME, max(alike(asked, o) for o in fits if o != n) + 0.05)]
    return (fits[0] if len(fits) == 1 else None), close


def _gem_row(conn: sqlite3.Connection, name: str) -> Any:
    return conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered, availability != 'craftable' LIMIT 1", (name,)).fetchone()


def _known(conn: sqlite3.Connection, name: str) -> str | None:
    return _names(conn)[0].get(name.lower())


def _carrier_names(conn: sqlite3.Connection) -> list[str]:
    return list(_names(conn)[1])


_NAMES: dict[tuple[str, float], tuple[dict[str, str], list[str]]] = {}


def _names(conn: sqlite3.Connection) -> tuple[dict[str, str], list[str]]:
    """({lower-case name: skill gem}, [the meta gems]), read once per database file: one request asks for them dozens of times."""
    from poe2_mcp.discovery_concepts import _db_identity

    ident = _db_identity(conn)
    if ident and ident in _NAMES:
        return _NAMES[ident]
    gems: dict[str, str] = {}
    carriers: dict[str, None] = {}
    for name, tags in conn.execute("SELECT name, tags_json FROM gems WHERE gem_type != 'Support'"):
        gems.setdefault(name.lower(), name)
        if '"meta"' in str(tags):
            carriers[name] = None
    if ident:
        _NAMES.clear()
        _NAMES[ident] = (gems, list(carriers))
    return gems, list(carriers)


def gem_name(shown: str) -> str:
    """The gem behind the name PoB2 shows: 'Companion: Quadrilla' is a Tamed Companion."""
    found = re.match(r"^(Companion|Spectre)\s*:", str(shown))
    return {"Companion": "Tamed Companion", "Spectre": "Summon Spectre"}[found.group(1)] if found else str(shown)


def carrier_focus(stats: dict[str, Any]) -> set[str]:
    """{'totem'} when a totem uses the measured skill, so that totem passives count as fitting it."""
    group = next((g for g in stats.get("skills") or [] if g.get("is_main")), None) or {}
    used = next((a for a in group.get("active_skills") or [] if a.get("index") == group.get("main_active_skill")), {})
    return {"totem"} if used.get("carried") and used.get("totem") else set()


def kind_of(row: Any) -> str:
    """'monster' (spectre, companion), 'carrier' (deals damage through a skill socketed in it), 'state' (a buff or form that only
    changes other skills) or 'direct'."""
    if row["name"] in BOUND_MINIONS:
        return "monster"
    types, tags = set(json.loads(row["skill_types_json"] or "[]")), set(json.loads(row["tags_json"] or "[]"))
    idle = "base_deal_no_damage" in str(row["stats_text"] or "")
    if "Meta" in types or "meta" in tags:
        # Hand of Chayula hits by itself: what is socketed is a Mark or Curse, which deals no damage.
        return "direct" if "Damage" in types and not idle else "state" if _payload_rule(row) is None else "carrier"
    if "CreatesMinion" in types or "SummonsTotem" in types or "minion" in tags:
        return "direct"
    if any("Hit" in t for t in progression_validation.further_skill_types(row["name"])) or "Damage" in types and "HasReservation" not in types:
        return "direct"  # one part of it deals none (loading crossbow bolts, ringing in a bell), another part does
    if idle or row["gem_type"] in ("Buff", "Banner", "Shapeshift") and "Damage" not in types:
        return "state"
    return "direct"


# What a gem's own text lets a player socket in it: (pattern in its text, tags the skill needs, weapon it is used with).
_PAYLOADS: tuple[tuple[str, frozenset[str], tuple[str, ...]], ...] = (
    (r"socketed Mace Skill", frozenset({"attack"}), ("One Hand Mace", "Two Hand Mace")),
    (r"socketed Quarterstaff Skills", frozenset({"attack"}), ("Quarterstaff",)),
    (r"socketed (?:Bear|Shapeshifting)", frozenset({"attack"}), ("Talisman",)),
    (r"socketed Projectile Attacks", frozenset({"projectile", "attack"}), ()),
    (r"socketed Melee Attack", frozenset({"melee", "attack"}), ()),
    (r"socketed Fire Spells?", frozenset({"spell", "fire"}), ()),
    (r"socketed Lightning Spells?", frozenset({"spell", "lightning"}), ()),
    (r"socketed Spells?", frozenset({"spell"}), ()),
    (r"socketed (?:Grenade|Skills? that fires? Grenades)|Grenades?", frozenset({"grenade"}), ()),
    (r"Socketed Traps?", frozenset({"trap"}), ()),
    (r"socketed Skills", frozenset(), ()),
)


def _payload_rule(row: Any) -> tuple[frozenset[str], tuple[str, ...]] | None:
    text = str(row["description"] or "")
    if re.search(r"socketed (?:Marks?|Curses?)\b|socketed (?:Mark|Curse) Skill", text, re.I) and not re.search(r"socketed (?:\w+ )?Spells?\b", text, re.I):
        return None
    return next(((tags, weapons) for pattern, tags, weapons in _PAYLOADS if re.search(pattern, text, re.I)), None)


def _dependable(row: Any) -> bool:
    """Whether a skill deals its damage by itself each time it is used, so that it can be a default. One that moves the player, or
    only pays off with something else in place (a corpse, enough damage dealt, another skill's arrows), is the player's choice."""
    return not {"Movement", "Travel"} & set(json.loads(row["skill_types_json"] or "[]")) and not re.search(
        r"corpse|frozen enem|heavy stunned enem|primed|dealing enough damage to the enemy|empowering your next|lingering", str(row["description"]), re.I)


def _dependable_named(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT description, skill_types_json FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name,)).fetchone()
    return row is not None and _dependable(row)


def payload_candidates(conn: sqlite3.Connection, carrier: Any, level: int) -> list[sqlite3.Row]:
    """Skill gems a player of this level can cut that the carrier's text allows. PoB2 confirms each one when it is measured."""
    rule = _payload_rule(carrier)
    if rule is None:
        return []
    tags, weapons = rule
    text = str(carrier["description"] or "")
    barred = {"Movement", "Travel"} | ({"Cooldown"} if re.search(r"Skills with Cooldowns", text) else set()) | ({"Channel"} if re.search(r"Channelling Skills|cannot perform Channelled", text) else set())
    held = {w for w in str(carrier["weapon_types"] or "").split(", ") if w and w != "None"} | set(weapons)
    out = []
    for r in conn.execute(
        "SELECT name, gem_type, weapon_types, tags_json, skill_types_json, description, stats_text, cast_time FROM gems WHERE gem_type IN ('Attack', 'Spell') "
        "AND spirit_cost = 0 AND availability = 'craftable' AND unique_triggered = 0 ORDER BY name"
    ):
        mine, uses = set(json.loads(r["tags_json"] or "[]")), {w for w in str(r["weapon_types"] or "").split(", ") if w and w != "None"}
        if not tags <= mine or "meta" in mine or mine & {"totem", "channelling", "payoff", "combo", "curse"} or "trap" in mine and "trap" not in tags:
            continue
        if held and uses and not held & uses or weapons and not uses:
            continue
        if "base_deal_no_damage" in str(r["stats_text"] or "") or "active_skill_requires" in str(r["stats_text"] or ""):
            continue
        if barred & set(json.loads(r["skill_types_json"] or "[]")):
            continue
        # A skill that only pays off with something else in place (a corpse, enough damage dealt, another skill's arrows) is no default.
        if not _dependable(r) or draft_preferences.setup_requirement(r["description"]):
            continue
        if progression_validation.best_gem_level(r["name"], level) is not None:
            out.append(r)
    return out


# ---------------------------------------------------------------- what grants a skill


def grants(conn: sqlite3.Connection, name: str) -> list[dict[str, Any]]:
    """Every passive, base and unique that grants the skill: {kind, name, ...}. Bases that let a player choose one of many skills are
    left out, because those skills are gems too."""
    wanted, found = name.strip().lower(), []

    def gives(text: str) -> bool:
        return any(m.lower() == wanted for m in _GRANT_RE.findall(text or ""))

    like = f"%Grants Skill:%{name.strip()}%"
    for r in conn.execute("SELECT id, name, ascendancy, stats_text FROM passives WHERE stats_text LIKE ? ORDER BY id", (like,)):
        if not gives(r["stats_text"]):
            continue
        lines = [ln.strip() for ln in r["stats_text"].splitlines()]
        at = next(i for i, ln in enumerate(lines) if gives(ln))
        several = sum(ln.startswith("Grants Skill:") for ln in lines) > 1
        found.append({"kind": "passive", "name": r["name"], "id": int(r["id"]), "ascendancy": r["ascendancy"] or "",
                      **({"choice": lines[at - 1]} if several and at else {})})
    for r in conn.execute(
        "SELECT name, item_class, slot, req_level, implicit FROM bases WHERE implicit LIKE ? AND name NOT LIKE 'Runeforged %' AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name", (like,)
    ):
        if gives(r["implicit"]) and "{variant" not in r["implicit"]:
            found.append({"kind": "base", "name": r["name"], "item_class": r["item_class"], "slot": "Weapon 1" if str(r["slot"]).startswith("Weapon") else "Weapon 2" if item_classes.is_shield(r["item_class"]) or r["item_class"] in ("Focus", "Quiver") else r["slot"],
                          "level": int(r["req_level"] or 0)})
    for r in conn.execute("SELECT name, item_class, slot, mods_text, raw_text FROM uniques WHERE mods_text LIKE ? ORDER BY name", (like,)):
        if gives(r["mods_text"]):
            need = re.search(r"LevelReq: (\d+)", r["raw_text"] or "")
            found.append({"kind": "unique", "name": r["name"], "item_class": r["item_class"], "slot": r["slot"], "level": int(need.group(1)) if need else 0})
    return found


def _where_from(conn: sqlite3.Connection, name: str) -> str:
    found = grants(conn, name)
    return f"it is granted by {describe_grant(found[0])}" if found else "nothing in the data grants it to a player"


def _owner(conn: sqlite3.Connection, ascendancy: str) -> str | None:
    """The class an ascendancy belongs to."""
    for r in conn.execute("SELECT name, ascendancies_json FROM classes"):
        if any(a["name"].lower() == ascendancy.lower() for a in json.loads(r["ascendancies_json"] or "[]")):
            return r["name"]
    return None


def describe_grant(grant: dict[str, Any]) -> str:
    if grant["kind"] == "passive":
        where = f"the {grant['ascendancy']} passive {grant['name']}" if grant["ascendancy"] else f"the passive {grant['name']}"
        return where + (f" (choose {grant['choice']})" if grant.get("choice") else "")
    return f"the {grant['item_class']} base {grant['name']}" if grant["kind"] == "base" else f"the unique {grant['name']}"


def choose_grant(conn: sqlite3.Connection, name: str, level: int, class_name: str | None = None, ascendancy: str | None = None, no_uniques: bool = False) -> dict[str, Any]:
    """The source this character can use, an ascendancy passive first, then a base, then a unique. Raises with every source when none fits."""
    options = grants(conn, name)
    if not options:
        raise ValueError(
            f"{name} is not a gem a player can cut, and no passive, item base or unique in the data grants it, so a player cannot use it as a main skill. "
            "Choose another one with rank_main_skills."
        )
    why = []
    for g in options:
        if g["kind"] == "passive" and g["ascendancy"]:
            owner = _owner(conn, g["ascendancy"])
            if ascendancy and ascendancy.strip().lower() not in ("none", g["ascendancy"].lower()):
                why.append(f"{describe_grant(g)} needs the ascendancy {g['ascendancy']}, not {ascendancy}")
            elif class_name and owner and class_name.strip().lower() not in (owner.lower(), g["ascendancy"].lower()):
                why.append(f"{describe_grant(g)} needs a {owner}")
            elif level < ASCENDANCY_FROM_LEVEL:
                why.append(f"{describe_grant(g)} can be taken from about level {ASCENDANCY_FROM_LEVEL}")
            else:
                return {**g, "class_name": owner}
        elif g.get("level", 0) > level:
            why.append(f"{describe_grant(g)} needs level {g['level']}")
        elif g["kind"] == "unique" and no_uniques:
            why.append(f"{describe_grant(g)} is a unique, which the player does not want")
        else:
            return dict(g)
    raise ValueError(f"{name} is not a gem: something has to grant it, and this level {level} character can use no source. " + "; ".join(dict.fromkeys(why[:6])) + ".")


def apply_grant(client: Any, conn: sqlite3.Connection, build_id: str, grant: dict[str, Any], level: int) -> list[dict[str, Any]]:
    """Allocate or equip the source. Returns the passives taken, in order, the way the draft records its tree."""
    if grant["kind"] == "passive":
        from poe2_mcp import gearing

        before = client.call("get_stats", build_id=build_id)["stats"]["character"]
        after = client.call(
            "modify_passives", build_id=build_id, alloc_ids=[grant["id"]], dealloc_ids=[], attr_switches={}, weapon_set=0,
            passive_choices={str(grant["id"]): grant["choice"]} if grant.get("choice") else {},
        )["stats"]["character"]
        if grant["id"] not in set(map(int, after["allocated_node_ids"])):
            raise ValueError(f"Could not reach {describe_grant(grant)} on this character.")
        if grant["ascendancy"] and after["ascendancy_points_used"] > gearing._ascendancy_points(level):
            raise ValueError(f"{describe_grant(grant)} takes {after['ascendancy_points_used']} ascendancy points, and a level {level} character has {gearing._ascendancy_points(level)}. Draft it at a later level.")
        new = [n for n in map(int, after["allocated_node_ids"]) if n not in set(map(int, before["allocated_node_ids"])) and n != grant["id"]]
        rows = {int(r["id"]): r for r in conn.execute(f"SELECT id, name, ascendancy, node_type FROM passives WHERE id IN ({','.join('?' * len(new))})", new)} if new else {}
        return [*({"passive": r["name"], "ascendancy": bool(r["ascendancy"])} for r in rows.values() if r["node_type"] == "Notable"),
                {"passive": grant["name"], "ascendancy": bool(grant["ascendancy"])}]
    if grant["kind"] == "unique":
        slot = "Ring 1" if grant["slot"] == "Ring" else grant["slot"]
        client.call("equip_item", build_id=build_id, slot_name=slot, raw_text=db.get_unique_by_name(conn, grant["name"])["raw_text"])
    return []  # a base is worn when the draft arms the character


# ---------------------------------------------------------------- PoB2 set-up


def group_named(stats: dict[str, Any], name: str) -> dict[str, Any] | None:
    """The skill group whose first gem is this skill. Granted versions can carry a longer display name (Fire Spell on Melee Hit)."""
    groups = sorted(stats.get("skills") or [], key=lambda g: not g.get("is_main"))
    return next((g for g in groups if g.get("gems") and str(g["gems"][0].get("name")).lower() == name.lower()), None)


_BOUND_NAMES = {"spectre": "Spectre", "summon spectre": "Spectre", "companion": "Companion", "tamed companion": "Companion", "tame beast": "Companion", "bind spectre": "Spectre"}


def _plain_name(text: Any) -> str:
    return re.sub(r"\s+", " ", re.sub(r"^the\s+|\s+minion$", "", str(text or "").strip().lower().replace("’", "'")))


def names_the_measured_skill(conn: sqlite3.Connection, stats: dict[str, Any], asked: str) -> bool:
    """Whether a player who says this name means the skill PoB2 measures: the totem, trigger or meta gem it sits in, the skill
    socketed there, both in any form draft_stage reads ('X + Y', 'Y X', 'X (Y)'), the monster behind a spectre or companion gem, or a form or buff of the build that deals
    no damage itself, so that the skill used with it is measured. A second skill that merely shares the group is not meant."""
    groups = [g for g in stats.get("skills") or [] if g.get("gems") and g.get("enabled", True)]
    main = next((g for g in groups if g.get("is_main")), None)
    if not main:
        return False
    shown = _plain_name((stats.get("offense") or {}).get("main_skill_name"))
    first = str(main["gems"][0].get("name") or "")
    monster = re.match(r"(Spectre|Companion):\s*(.+)", first)
    used = next((a for a in main.get("active_skills") or [] if a["index"] == main.get("main_active_skill")), {})
    carried = bool(used.get("carried"))
    known = {shown, _plain_name(first)} if carried or monster else {shown}
    if carried:
        known |= {_plain_name(used.get("gem")), _plain_name(used.get("name"))}
    elif str(used.get("gem") or "") == first if used else (
            sum(not g.get("support") for g in main["gems"]) == 1 and shown not in {s.lower() for s in progression_validation._ENGINE_SOURCES}):
        known.add(_plain_name(first))  # one gem, and PoB2 names its part: Artillery Ballista shoots Ballista Bolts
    if monster:
        known |= {_plain_name(monster.group(2)), monster.group(1).lower()}
    if _plain_name(asked) in known:
        return True
    for part in request_names(conn, asked):
        name = _plain_name(part)
        if name in known or monster and (_BOUND_NAMES.get(name) == monster.group(1) or name.startswith(monster.group(1).lower() + ":") and _plain_name(name.split(":", 1)[1]) in known):
            continue
        own = next((str(g["gems"][0]["name"]) for g in groups if _plain_name(g["gems"][0].get("name")) == name), None)
        row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (own,)).fetchone() if own else None
        if not row or kind_of(row) != "state":
            return False
    return True


def support_room(group: dict[str, Any], sockets: int, have: int) -> int:
    """Support sockets of a link: a skill socketed in a totem or trigger takes one of them."""
    socketed = sum(1 for g in (group.get("gems") or [])[1:] if g.get("name") and not g.get("support") and g.get("enabled", True))
    return max(int(have), sockets - socketed)


def payload_index(group: dict[str, Any] | None, payload: str) -> int | None:
    """main_active_skill of the socketed skill, or None when the first gem does not work on it."""
    for a in (group or {}).get("active_skills") or []:
        if a.get("carried") and str(a.get("gem") or a.get("name")).lower() == payload.lower():
            return int(a["index"])
    return None


def monsters(client: Any, build_id: str, index: int, kind: str, name: str | None = None, spirit_limit: float | None = None) -> list[dict[str, Any]]:
    """Monsters a player can get for this gem, strongest first, each measured with its best skill of a known rate.

    PoB2 lets a monster use any skill without a pause. Where the data does not say how often it does, that damage is only the
    `best_case`: it never decides which monster is chosen, and a monster with nothing else is left out unless asked for by name.
    `name` limits it to monsters called that. Damage per second counts how many fit in the character's Spirit for spectres; a companion is one of a kind."""
    rows = client.call("minion_options", build_id=build_id, group_index=index, kind=kind, name=name or "", all_skills=True)["results"]
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        usable = [s for s in r.get("skills") or [] if 0 < s["dps"] and s["speed"] <= _MOST_ATTACKS and not s.get("triggered") and not _SECONDARY_RE.search(f"{s.get('id')} {s.get('name')}")]
        if not usable:
            continue
        known = [s for s in usable if rate_known(s, r["skills"])]
        if not known and not name:
            continue
        best, most = max(known or usable, key=lambda s: s["dps"]), max(usable, key=lambda s: s["dps"])
        spirit = min(r["spirit"], spirit_limit) if spirit_limit is not None else r["spirit"]
        if kind == "Spectre" and spirit_limit is not None and r.get("reservation") and r["reservation"] > spirit_limit and not name:
            continue  # the player allows less Spirit than one of them reserves
        fits = 1 if kind == "Companion" else max(1, int(spirit // r["reservation"])) if r.get("reservation") else 1
        row = {"name": r["name"], "id": r["id"], "dps": round(best["dps"], 1), "skill": best["name"], "minion_skill": best["index"], "reservation": r.get("reservation"),
               "areas": r.get("areas") or [], "unique": bool(r.get("unique")), "unplaced": bool(r.get("unplaced")), "score": best["dps"] * fits, **({"best_case": {"dps": round(most["dps"], 1), "skill": most["name"]}} if most["dps"] > 1.01 * best["dps"] else {}), **({} if known else {"rate_unknown": True})}
        if r["name"] not in out or row["score"] > out[r["name"]]["score"]:
            out[r["name"]] = row
    return sorted(out.values(), key=lambda m: -m["score"])


def monster_report(kind: str, chosen: dict[str, Any], others: list[dict[str, Any]]) -> dict[str, Any]:
    """What the player needs to go and get it."""
    def short(m: dict[str, Any]) -> dict[str, Any]:
        return {"name": m["name"], "damage_each": m["dps"], "with": m["skill"],
                **({"at_most": f"{m['best_case']['dps']:,.0f} if it used {m['best_case']['skill']} without a pause. The game data does not say how often it does"} if m.get("best_case") else {}), "spirit": f"{m['reservation']:g}%" if kind == "Companion" else m["reservation"], "found_in": _areas(m),
                **({"unique_beast": True} if kind == "Companion" and m["unique"] else {})}

    gem = "Tame Beast" if kind == "Companion" else "Bind Spectre"
    known = [m for m in others if m["areas"] and m["name"] != chosen["name"]][:2]  # next to the strongest, some with a known place
    top = [m for m in others if m["name"] != chosen["name"] and m not in known][: 4 - len(known)]
    rare = "the boss " if chosen["unique"] or not chosen["areas"] else "a rare " if kind == "Companion" else "a "
    return {
        "monster": chosen["name"], "kind": kind.lower(), **{k: v for k, v in short(chosen).items() if k != "name"},
        "how_to_get": f"Use {gem} on {rare}{chosen['name']}: the gem then becomes this {kind.lower()}.",
        "assumes": (f"It uses {chosen['skill']} without a pause, and the game data does not say how often it really does." if chosen.get("rate_unknown") else
                    f"It uses {chosen['skill']}, whose rate the game data gives."),
        "alternatives": [short(m) for m in [*top, *known]],
    }


def remeasure_monster(client: Any, build_id: str, skill: dict[str, Any]) -> None:
    """The numbers a player sees are those of the finished build, for the chosen monster and the others alike."""
    from poe2_mcp import drafting

    kind = _BOUND_KIND[skill["gem"]]
    names = [skill["monster"]["monster"], *(a["name"] for a in skill["monster"]["alternatives"])]
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        index = drafting._index_of(client, work, skill["name"])
        found = {m["name"]: m for name in names for m in monsters(client, work, index, kind, name)}
    finally:
        client.call("delete_session", build_id=work)
    if chosen := found.get(names[0]):
        others = sorted((m for name, m in found.items() if name != names[0]), key=lambda m: -m["score"])
        skill["monster"] = monster_report(kind, chosen, others)


def add_assumptions(stage: dict[str, Any], skill: dict[str, Any], stats: dict[str, Any]) -> None:
    """The setup and curse checks rewrite the assumptions of a damage number; what the skill itself assumes stays true."""
    if is_plain(skill):
        return
    extra = shown(skill, stats["offense"])[2]
    for name in ("ordinary", "buffed"):
        profile = stage["damage_profiles"].get(name)
        if profile and profile.get("dps"):
            profile["assumptions"] = [*profile["assumptions"], *(a for a in extra if a not in profile["assumptions"])]


def _areas(m: dict[str, Any]) -> list[str] | str:
    return list(dict.fromkeys(m["areas"]))[:4] if m["areas"] else "PoB2's data names no area. Look up where this boss or monster appears before you go."


# ---------------------------------------------------------------- triggers


# What has to happen for each trigger, as a filter for the skill the player uses: tags it must have.
_SOURCES = (
    (re.compile(r"Melee Attacks", re.I), "melee"),
    (re.compile(r"when you cast Spells", re.I), "spell"),
    (re.compile(r"when you spend Mana", re.I), ""),
)


def needs_source(row: Any) -> bool:
    """Whether the carrier is set off by something the player does with another skill."""
    types = set(json.loads(row["skill_types_json"] or "[]"))
    return "GeneratesEnergy" in types or "Trigger a Mirage" in str(row["description"] or "")


def source_tag(row: Any) -> str:
    text = str(row["description"] or "")
    return next((tag for pattern, tag in _SOURCES if pattern.search(text)), "")


def trigger_text(trigger: dict[str, Any], skill: str) -> str:
    """One sentence with the rate and what it assumes."""
    rate = float(trigger.get("triggers_per_s") or 0)
    often = f"about {rate:.2f} times a second" if rate >= 0.1 else f"about once every {1 / rate:,.0f} s" if rate > 0 else "never"
    by = trigger.get("by") or "its trigger"
    if trigger.get("estimated"):
        return f"{by} casts {skill} {often}. This is an estimate, because PoB2 has no rate for it: it assumes {trigger.get('assumption')}."
    source = f" set off by {trigger['source_skill']}" if trigger.get("source_skill") else ""
    return f"{by}{source} casts {skill} {often} against this enemy (PoB2's Energy model: {float(trigger.get('energy_per_s') or 0):.1f} Energy a second, {float(trigger.get('energy_needed') or 0):.0f} needed)."


# ---------------------------------------------------------------- setting a skill up in a draft

_TRIED = 16  # skills tried as the one that sets a trigger off
_PAYLOADS_CHECKED = 4  # payloads compared by what they really reach on a lone boss
_KEEP_SHARE = 0.85  # of the highest trigger rate: among sources this good at setting it off, the strongest one wins
_OWN_WEAPON_RE = re.compile(r"^(Mace|Spear|Quarterstaff|Talisman|Sword|Axe|Flail|Claw|Dagger|Bow|Crossbow)\b")
_SOLO_TYPES = {"CreatesCompanion", "Companion", "Singlular"}


def plan(conn: sqlite3.Connection, row: Any, level: int, payload: str | None = None, class_name: str | None = None, ascendancy: str | None = None, no_uniques: bool = False) -> dict[str, Any]:
    """What drafting._read_skill adds for a skill: its kind, what grants it, and the gems that make up its link."""
    kind = kind_of(row)
    out: dict[str, Any] = {"kind": kind, "link": [row["name"]], "payload": payload, "gem": row["name"]}
    if row["availability"] != "craftable" and kind != "monster":
        out["grant"] = choose_grant(conn, row["name"], level, class_name, ascendancy, no_uniques)
    if payload and kind == "carrier":
        legal = {r["name"].lower(): r["name"] for r in payload_candidates(conn, row, level)}
        if payload.lower() not in legal:
            known = _known(conn, payload)
            examples = f" Examples that fit: {', '.join(list(legal.values())[:8])}."
            if known is None:
                raise ValueError(f"'{payload}' is not a skill gem, so it cannot be socketed in {row['name']}.{examples}")
            if _gem_row(conn, known)["availability"] != "craftable":
                raise ValueError(f"{known} is not a gem a player can cut: {_where_from(conn, known)}, so there is nothing to socket in {row['name']}.{examples}")
            if known in _carrier_names(conn):
                raise ValueError(f"{known} is a meta gem itself and cannot be socketed in {row['name']}.{examples}")
            if cut_level(known, level) is None:
                raise ValueError(f"{known} can first be used at level {usable_from(known)}, so a level {level} character cannot socket it in {row['name']}.{examples}")
            out["payload"] = known  # PoB2 has the last word: the socketed skill is checked when it is set up
        else:
            out["payload"] = legal[payload.lower()]
    elif payload and kind == "state":
        from poe2_mcp import drafting

        # The skill used with a form is a main skill like any other, on the character the form belongs to.
        ascendancy = ascendancy or (out.get("grant") or {}).get("ascendancy") or None
        out["used_with"] = used = drafting._read_skill(conn, payload, level, None, class_name, ascendancy, no_uniques)
        if used["kind"] != "direct" or used.get("source") or used.get("fed_by"):
            raise ValueError(f"{used['name']} is not used by the player directly, so it cannot be the skill {row['name']} is used with. Name a skill that deals its own damage.")
        out["payload"] = used["name"]
    elif payload and kind == "direct":
        raise ValueError(f"{row['name']} and {payload} are two skills the player presses: neither is a totem, trigger or other meta gem that holds the other. "
                         f"Give main_skill the one whose damage matters most, for example {row['name']}. The draft adds the other buttons itself and measures them.")
    if "None" in str(row["weapon_types"] or "").split(", ") and not [w for w in str(row["weapon_types"]).split(", ") if w and w != "None"]:
        out["unarmed"] = True
    if re.search(r"Fire Spells you\b", str(row["description"] or "")) and "minion" in str(row["tags_json"]):
        out["fed_by"] = ("spell", "fire")
    if re.search(r"copy of your main hand", str(row["description"] or ""), re.I):
        out["copies_weapon"] = True
    if kind == "carrier":
        out["minion"] = False  # a summon that uses a socketed skill is measured, armed and supported as that skill
        out["charges"] = charge_cost(conn, row["name"])
    return out


def _class_name(stats: dict[str, Any]) -> str:
    return str((stats.get("character") or {}).get("class_name") or "")


def _hold(client: Any, conn: sqlite3.Connection, build_id: str, kinds: list[str], level: int, skill: dict[str, Any] | None = None) -> str | None:
    """Put an ordinary rare weapon of the first of these kinds in the main hand, to compare skills with. A weapon that grants the
    skill stays there."""
    from poe2_mcp import drafting

    if (skill or {}).get("fixed_weapon"):
        return skill["fixed_weapon"]
    for kind in kinds:
        row = conn.execute(
            "SELECT name FROM bases WHERE item_class = ? AND req_level <= ? AND name NOT LIKE 'Runeforged %' "
            "AND name NOT LIKE 'Golden %' ORDER BY req_level DESC, name LIMIT 1", (kind, max(level, 1)),
        ).fetchone()
        if row:
            client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=drafting._typical_weapon(conn, row["name"], level))
            return kind
    return None


def _at(client: Any, build_id: str, name: str) -> int | None:
    """Where a skill's group is now. A weapon that grants a skill of its own moves the others."""
    group = group_named(client.call("get_stats", build_id=build_id)["stats"], name)
    return int(group["index"]) if group else None


def quiet_plain_attack(client: Any, build_id: str) -> None:
    """Switch off the weapon's plain attack. PoB2 takes the skill that hits most often as the one that sets a trigger off, and
    that is often the plain attack nobody uses."""
    for group in client.call("get_stats", build_id=build_id)["stats"].get("skills") or []:
        if group.get("default_attack") and group.get("enabled", True) and not group.get("is_main"):
            client.call("set_skill_group", build_id=build_id, group_index=group["index"], only_enabled=False)


def hold_for_source(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], weapon_type: str | None, level: int) -> None:
    """With empty hands PoB2 finds no attack that sets the trigger off and measures every weapon at zero, so one is held before they are compared."""
    kinds = (skill.get("source") or {}).get("weapon_types")
    if not kinds or skill.get("fixed_weapon") or (client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}).get("Weapon 1"):
        return
    wanted = skill.get("source_weapon") or (draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None)
    _hold(client, conn, build_id, [wanted if wanted in kinds else kinds[0]], level, skill)
    quiet_plain_attack(client, build_id)


def _weapon_choice(skill_kinds: list[str], wanted: str | None, class_name: str) -> list[str]:
    from poe2_mcp import drafting

    if wanted:
        if skill_kinds and wanted not in skill_kinds:
            raise ValueError(f"This skill cannot be used with a {wanted}. It works with: {', '.join(skill_kinds)}.")
        return [wanted]
    usual = [k for k in drafting._USUAL_WEAPONS.get(class_name.title(), ()) if k in skill_kinds]
    return usual or skill_kinds or ["Wand"]


def prepare(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None = None,
            limits: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Take or wear what grants the skill and choose what it needs (monster, socketed skill, the attack that sets it off), each by
    measurement on a copy. Returns the completed skill and the passives taken. The caller sets up the groups."""
    skill = {**skill, "notes": list(skill.get("notes") or []), "assumptions": list(skill.get("assumptions") or [])}
    taken: list[dict[str, Any]] = []
    if skill.get("grant"):
        taken = _take_grant(client, conn, build_id, skill, level, weapon_type)
    if used := skill.get("used_with"):  # what grants the skill a form is used with is needed as much as the form
        if (used.get("grant") or {}).get("kind") in ("base", "unique") and skill.get("fixed_weapon") and used["grant"]["slot"] in ("Weapon", "Weapon 1"):
            raise ValueError(f"{skill['gem']} and {used['name']} each need their own weapon: {describe_grant(skill['grant'])} and {describe_grant(used['grant'])}. Choose one of them.")
        used["notes"], used["assumptions"] = [], []
        if used.get("grant"):
            taken += _take_grant(client, conn, build_id, used, level, weapon_type)
            skill["notes"] += used["notes"]
            skill.update({k: used[k] for k in ("fixed_weapon", "weapon_base") if used.get(k)})
    if skill.get("hollow_palm"):
        taken += take_hollow_palm(client, conn, build_id, level)
        skill["notes"].append("Hollow Palm Technique is allocated: keep both hands empty. Evasion and Energy Shield on armour then add attack speed and critical chance.")
    if skill["kind"] == "state":
        return _with_state(client, conn, build_id, skill, level, weapon_type, limits or {}), taken
    if skill["kind"] == "monster":
        taken += _choose_monster(client, conn, build_id, skill, level, (limits or {}).get("spirit"))
    elif skill["kind"] == "carrier":
        _choose_payload(client, conn, build_id, skill, level, weapon_type, limits or {})
    elif skill.get("fed_by"):
        _choose_source(client, conn, build_id, skill, level, weapon_type, limits or {})
    elif skill.get("minion"):
        _choose_command(client, conn, build_id, skill, level)
    return skill, taken


def _take_grant(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None) -> list[dict[str, Any]]:
    """Take or wear what grants this skill, and note it on the skill. Returns the passives taken."""
    grant, taken = skill["grant"], []
    allocated = set(map(int, client.call("get_stats", build_id=build_id)["stats"]["character"].get("allocated_node_ids") or []))
    if grant["kind"] != "passive" or grant["id"] not in allocated:
        taken = apply_grant(client, conn, build_id, grant, level)
    if grant["kind"] in ("base", "unique") and grant["slot"] in ("Weapon", "Weapon 1"):
        skill["fixed_weapon"] = grant["item_class"]
        if grant["kind"] == "base":
            skill["weapon_base"] = grant["name"]
            client.call("equip_item", build_id=build_id, slot_name="Weapon 1", raw_text=_plain_weapon(conn, grant["name"], level))
        if weapon_type and draft_preferences.resolve_weapon(weapon_type, db.weapon_class) != grant["item_class"]:
            raise ValueError(f"{skill['gem']} comes from {describe_grant(grant)}, so it cannot be used with a {weapon_type}.")
    verb = "allocated" if grant["kind"] == "passive" else "equipped"
    skill["notes"].append(f"{skill['gem']} is granted, not cut from a gem: the draft {verb} {describe_grant(grant)}. Lose that and the skill is gone.")
    return taken


def _plain_weapon(conn: sqlite3.Connection, base: str, level: int) -> str:
    from poe2_mcp import drafting

    return drafting._typical_weapon(conn, base, level)


def _unique_beasts(conn: sqlite3.Connection, ascendancy: str) -> dict[str, Any] | None:
    """The passive that lets Tame Beast capture unique beasts, as a grant. Without it only rare beasts can be tamed."""
    row = conn.execute("SELECT id, name, ascendancy FROM passives WHERE stats_text LIKE '%Tame Beast can capture Unique Beasts%' LIMIT 1").fetchone()
    return {"kind": "passive", "name": row["name"], "id": int(row["id"]), "ascendancy": row["ascendancy"] or ""} if row and (not row["ascendancy"] or row["ascendancy"].lower() == ascendancy.lower()) else None


def _choose_monster(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, spirit_limit: float | None = None) -> list[dict[str, Any]]:
    """Choose the monster, and take the passive a unique beast needs. Returns the passives taken."""
    from poe2_mcp import drafting

    taken: list[dict[str, Any]] = []

    kind, asked = _BOUND_KIND[skill["gem"]], skill.get("payload")
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        _hold(client, conn, work, ["Sceptre"], level)
        gem_level = min(cut_level(skill["gem"], level) or level, 20)
        stats = client.call("set_skill_group", build_id=work, group_index=None, gems=[{"name": skill["gem"], "level": gem_level}], label="", set_as_main=True,
                            include_in_full_dps=False, main_active_skill=1)["stats"]
        index = int(stats.get("group_index") or drafting._main_group(stats)["index"])
        found = monsters(client, work, index, kind, asked, spirit_limit)
        if kind == "Spectre":
            # Only a monster that walks around somewhere can be bound. A unique boss cannot, and the data gives those no area.
            bosses, found = [m for m in found if m["unique"] or m["unplaced"]], [m for m in found if not (m["unique"] or m["unplaced"])]
            if asked and bosses and not found:
                raise ValueError(f"{bosses[0]['name']} is a unique boss or appears in no area in the game data, so Bind Spectre cannot be used on it. Leave the monster out and the strongest one a player can get is chosen.")
        if asked and not found:
            raise ValueError(f"PoB2 has no {kind.lower()} called '{asked}' that deals damage. Leave the monster out and the strongest one a player can get is chosen.")
        others = found if not asked else []
    finally:
        client.call("delete_session", build_id=work)
    if kind == "Companion" and any(m["unique"] for m in found):
        # Only some characters can tame a unique beast.
        character = client.call("get_stats", build_id=build_id)["stats"]["character"]
        key, why = _unique_beasts(conn, str(character.get("ascendancy_name") or "")), "Only a Spirit Walker with The Natural Order can tame a unique beast"
        if key and level >= ASCENDANCY_FROM_LEVEL and found[0]["unique"] and key["id"] not in set(map(int, character.get("allocated_node_ids") or [])):
            try:
                taken = apply_grant(client, conn, build_id, key, level)
            except ValueError as exc:
                key, why = None, str(exc)
        elif level < ASCENDANCY_FROM_LEVEL:
            key = None
        if key:
            if found[0]["unique"]:
                skill["notes"].append(f"{found[0]['name']} is a unique beast: {describe_grant(key)} is allocated, because Tame Beast can only capture rare beasts without it.")
        else:
            if asked and all(m["unique"] for m in found):
                raise ValueError(f"{found[0]['name']} is a unique beast. {why}. Leave the monster out and the strongest rare beast is chosen.")
            found = others = [m for m in found if not m["unique"]]
    if not found:
        raise ValueError(f"PoB2 measures no damage for any monster as a {kind.lower()} at level {level}.")
    best = found[0]
    skill["link"] = [{"name": f"{kind}: {best['name']}", "level": gem_level, "minion_skill": best["minion_skill"]}]
    skill["name"], skill["monster"] = f"{kind}: {best['name']}", monster_report(kind, best, others)
    skill["several"] = kind == "Spectre"
    skill["assumptions"].append(skill["monster"]["assumes"])
    return taken


def _choose_command(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int) -> None:
    """A minion with several skills of its own (a djinn, an animated weapon): PoB2 shows the first one, which is rarely what it is for."""
    from poe2_mcp import drafting

    types = set(json.loads((conn.execute("SELECT skill_types_json FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (skill["gem"],)).fetchone() or ["[]"])[0] or "[]"))
    skill["several"] = not skill.get("grant") and "Persistent" in types and not types & _SOLO_TYPES
    if not skill.get("grant"):
        return  # what a gem's minion does first is its attack; the others are commands with a cooldown
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        kinds = _weapon_choice(skill["weapon_types"], None, _class_name(client.call("get_stats", build_id=work)["stats"]))
        held = _hold(client, conn, work, kinds if skill["weapon_types"] else ["Sceptre", "Wand"], level, skill)
        stats = drafting._set_skill(client, work, None, skill["link"], level)
        index = int(stats.get("group_index") or drafting._main_group(stats)["index"])
        rows = client.call("minion_options", build_id=work, group_index=index, all_skills=True)["results"][0]["skills"]
    finally:
        client.call("delete_session", build_id=work)

    def fits(s: dict[str, Any]) -> bool:
        weapon = _OWN_WEAPON_RE.match(str(s.get("name") or ""))
        return s["dps"] > 0 and s["speed"] <= _MOST_ATTACKS and not s.get("triggered") and (not weapon or weapon.group(1) in str(held))

    usable = [s for s in rows if fits(s)]
    if not usable:
        return
    best = max(usable, key=lambda s: s["dps"])
    if best["index"] != 1:
        skill["link"] = [{"name": skill["gem"], "minion_skill": best["index"]}]
    skill["assumptions"].append(f"The minion uses {best['name']} whenever it is ready" + (f", and nothing in between (its {rows[0]['name']} alone deals {rows[0]['dps'] / best['dps']:.0%} of that)" if best["index"] != 1 and rows[0]["dps"] > 0 else ""))


def _finished_power(client: Any, build_id: str, level: int, attributes: bool = False) -> None:
    """Give a comparison copy about the power tree and gear add by this level. Energy grows with critical hits and damage, so on a
    bare character a trigger hardly ever goes off and the comparison of what sets it off would mean nothing.
    `attributes`: also those a full-level gem needs, where the caller lowers a gem to what the character can use."""
    share = min(1.0, level / 90)
    client.call("set_custom_mods", build_id=build_id, group_title="poe2-tc: comparison only", mods=[
        f"{250 * share:.0f}% increased Damage", f"{200 * share:.0f}% increased Critical Hit Chance", f"{100 * share:.0f}% increased Critical Damage Bonus",
        f"{30 * share:.0f}% increased Attack Speed", f"{30 * share:.0f}% increased Cast Speed", *(["+200 to all Attributes"] if attributes else [])])


def _source_rows(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None, limits: dict[str, Any], later: bool = False) -> list[dict[str, Any]]:
    """Skills a player could press to set the main one off, strongest first. `later`: the caller checks the attributes itself on the
    finished build, whose gem level can be a few lower; the ranking looks at a character without gear."""
    from poe2_mcp import drafting

    cls = _class_name(client.call("get_stats", build_id=build_id)["stats"])
    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    tags = set(skill.get("fed_by") or ()) or ({t} if (t := source_tag(row)) else set())
    ranked = drafting.rank_main_skills(client, conn, cls, level, weapon_type=skill.get("fixed_weapon") or weapon_type, top=40, player_limits=limits or None)
    rows = [r for r in ranked["skills"] or ranked.get("with_weapons_unusual_for_the_class", [])
            if not any(r.get(k) for k in ("needs_setup", "needs_resource", "minions", "held_down", "setup_requirement", "off_hand", *(() if later else ("attributes_missing",))))
            and not {"totem", "trap"} & set(r["tags"]) and r["skill"] != skill.get("payload")]
    kept = [r for r in rows if (not tags or tags <= _all_tags(conn, r["skill"])) and _dependable_named(conn, r["skill"])]
    if not kept:
        skill["notes"].append(f"No {' '.join(sorted(tags)) or 'other'} skill was found to set {skill['gem']} off at this level, so its rate stays unknown. Add one yourself.")
    return kept


def _try_sources(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, rows: list[dict[str, Any]], most: int) -> list[dict[str, Any]]:
    """Each source together with the main skill as linked now: what both deal, and how often it goes off."""
    from poe2_mcp import drafting

    tried: list[dict[str, Any]] = []
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        _finished_power(client, work, level)
        previous = None
        for r in rows[: 2 * most]:
            if len(tried) >= most:
                break
            held = _hold(client, conn, work, [drafting.ranked_weapon_class(r["weapon"]).split(",")[0] if r["weapon"] != "any" else "Wand"], level, skill)
            if previous and (old := _at(client, work, previous)):
                client.call("remove_skill_group", build_id=work, group_index=old)
            after = drafting._set_skill(client, work, None, [r["skill"]], level, main=False)
            if not skill.get("fed_by"):  # minions that casts call are compared by their own damage
                client.call("set_skill_group", build_id=work, group_index=int(after["group_index"]), only_full_dps=True)
            previous = r["skill"]
            quiet_plain_attack(client, work)
            offence = drafting._set_skill(client, work, _at(client, work, skill["gem"]), skill["link"], level)["offense"]
            trigger = offence.get("trigger") or {}
            rate = float(trigger.get("triggers_per_s") or 0)
            if trigger and (not rate or (not trigger.get("estimated") and trigger.get("source_skill") != r["skill"])):
                continue  # PoB2: this skill gives the trigger no Energy (a storm's hits, for example), or another one sets it off
            # A burst is dealt in full and a long fight only as far as Mana lasts, so a source counts halfway between the two.
            lasts = (1 + float(trigger.get("kept_up_share", 1))) / 2
            tried.append({"row": r, "weapon": held, "lasts": lasts, "together": float(offence.get("combined_dps") or 0), "rate": rate, "energy": float(trigger.get("energy_per_s") or 0),
                          "triggered": float(trigger.get("triggered_dps") or 0), "own": float(trigger.get("other_skills_dps") or r.get("damage") or 0)})
    finally:
        client.call("delete_session", build_id=work)
    return tried


def _take_source(conn: sqlite3.Connection, skill: dict[str, Any], tried: list[dict[str, Any]], level: int) -> None:
    """The player asked for the triggered skill, so the source that makes it deal most is right. Between sources that do so about
    equally well, the one that adds most itself is taken."""
    from poe2_mcp import drafting

    if tried:
        # The rate and not PoB2's triggered damage: that counts an Ignite as always burning, however rarely the skill goes off.
        # A minion that is called by casts has no rate: there the total says what it gains.
        value = "rate" if any(t["rate"] for t in tried) else "together"
        peak = max(t[value] * t["lasts"] for t in tried)
        best = max((t for t in tried if t[value] * t["lasts"] >= _KEEP_SHARE * peak), key=lambda t: (t["own"] * t["lasts"], t["rate"]))
        skill["source"], skill["source_weapon"] = drafting._read_skill(conn, best["row"]["skill"], level), best["weapon"]


def better_source(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], sides: list[dict[str, Any]], level: int, limits: dict[str, Any]) -> bool:
    """Compare the sources again on the finished build, whose tree and gear decide how often each one sets the trigger off. Takes a
    clearly better one and says whether it did; its supports are then still to be chosen."""
    from poe2_mcp import drafting

    now, stats = skill["source"]["name"], client.call("get_stats", build_id=build_id)["stats"]
    if not (stats["offense"].get("trigger") or {}).get("triggers_per_s"):
        return False
    base = ((stats.get("equipment") or {}).get("Weapon 1") or {}).get("base_name")
    held = drafting._class_of(conn, str(base)) if base else None
    rows = _source_rows(client, conn, build_id, {**skill, "fixed_weapon": held, "notes": []}, level, None, limits)
    rates: dict[str, float] = {}
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        before = now
        for name in dict.fromkeys([now, *(r["skill"] for r in rows)]):
            drafting._set_skill(client, work, _at(client, work, before), [name], level, main=False)
            before = name
            got = client.call("get_stats", build_id=work)["stats"]["offense"].get("trigger") or {}
            rates[name] = float(got.get("triggers_per_s") or 0) if got.get("estimated") or got.get("source_skill") == name else 0.0
    finally:
        client.call("delete_session", build_id=work)
    best = max(rates, key=lambda n: rates[n])
    if best == now or rates[best] < 1.1 * rates[now]:
        return False
    new = drafting._read_skill(conn, best, level)
    drafting._set_skill(client, build_id, _at(client, build_id, now), new["link"], level, main=False)
    drafting._reselect(client, build_id, _at(client, build_id, skill["gem"]))
    side = next(s for s in sides if s["skill"] == now)
    side.update(skill=best, gem_level=progression_validation.best_gem_level(best, level), supports=[])
    skill["source"] = new
    return True


def _choose_source(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None, limits: dict[str, Any]) -> None:
    """The skill the player presses to set the main one off, by what both deal together."""
    rows = _source_rows(client, conn, build_id, skill, level, weapon_type, limits)
    _take_source(conn, skill, _try_sources(client, conn, build_id, skill, level, rows, _TRIED), level)


def _all_tags(conn: sqlite3.Connection, name: str) -> set[str]:
    row = conn.execute("SELECT tags_json, gem_type FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name,)).fetchone()
    return {str(t).lower() for t in json.loads(row["tags_json"] or "[]")} | {str(row["gem_type"]).lower()} if row else set()


def _choose_payload(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None, limits: dict[str, Any]) -> None:
    """The socketed skill: the one asked for, checked, or the strongest legal one. For a trigger also the skill that sets it off."""
    from poe2_mcp import drafting, partners
    from poe2_mcp.player_limits import excluded_skill

    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    cls = _class_name(client.call("get_stats", build_id=build_id)["stats"])
    asked = skill.get("payload")
    rows = [r for r in payload_candidates(conn, row, level) if not excluded_skill(r["name"], limits, conn)]
    names = [asked] if asked else [r["name"] for r in rows]
    if not names:
        raise ValueError(f"No skill a level {level} character can cut fits in {skill['gem']}. Draft it at a later level or name one with payload.")
    own = drafting._weapons_of(row["weapon_types"], row["tags_json"], row["gem_type"]) or list((_payload_rule(row) or ((), ()))[1])
    wanted = skill.get("fixed_weapon") or (draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None)
    trigger = needs_source(row)
    source_hold: str | None = None

    def held_for(name: str) -> list[str]:
        info = next((r for r in rows if r["name"] == name), None) or conn.execute("SELECT name, weapon_types, tags_json, gem_type FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (name,)).fetchone()
        mine = drafting._weapons_of(info["weapon_types"], info["tags_json"], info["gem_type"])
        return [w for w in own if not mine or w in mine] or mine

    tried: list[dict[str, Any]] = []
    if trigger:
        partners.add_minions_that_die(client, conn, build_id, skill, row, level, lambda n: excluded_skill(n, limits, conn), limits.get("spirit"))
        # Energy comes from the skill that sets it off, and the payload decides how much is needed. So the payloads are compared with
        # the source that gives most, and then the sources with the payload that won.
        skill["link"] = [skill["gem"], asked or names[0]]
        tried = _try_sources(client, conn, build_id, skill, level, _source_rows(client, conn, build_id, skill, level, weapon_type, limits), _TRIED)
        if tried:
            most = max(tried, key=lambda t: (t["energy"], t["rate"], t["together"]))
            skill["source"], source_hold = drafting._read_skill(conn, most["row"]["skill"], level), most["weapon"]
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    best: tuple[float, str, list[str]] | None = None
    measured: list[tuple[float, str]] = []
    weapons: dict[str, str] = {}
    legal = False
    try:
        if trigger:
            _finished_power(client, work, level)
        if skill.get("source"):
            after = drafting._set_skill(client, work, None, skill["source"]["link"], level, main=False)
            client.call("set_skill_group", build_id=work, group_index=int(after["group_index"]), only_full_dps=True)
        held = None
        for name in names:
            if skill.get("source") and name == skill["source"]["name"]:
                continue  # one gem cannot be the trigger's source and its payload, and PoB2 cannot tell them apart
            kinds = held_for(name)
            if source_hold:
                if kinds and source_hold not in kinds:
                    continue
                kinds = [source_hold]
            elif wanted and kinds and wanted not in kinds:
                continue
            else:
                kinds = _weapon_choice(kinds, wanted, cls)
            if held != kinds[0]:
                held = _hold(client, conn, work, kinds, level, skill)
            if trigger:
                quiet_plain_attack(client, work)
            stats = drafting._set_skill(client, work, _at(client, work, skill["gem"]), [skill["gem"], name], level)
            group = drafting._main_group(stats)
            if payload_index(group, name) is None:
                continue
            legal = True
            offence = stats["offense"]
            dps = float(((offence.get("trigger") or {}).get("triggered_dps") if skill.get("source") else None) or offence.get("combined_dps") or 0)
            measured.append((dps, name))
            weapons[name] = kinds[0]
            if best is None or dps > best[0]:
                best = (dps, name, held_for(name))
        if trigger and not asked and len(measured) > 1:
            # PoB2 counts an Ignite as always burning, however rarely the skill goes off, so the best few are compared by what they reach.
            few = sorted(measured, reverse=True)[:_PAYLOADS_CHECKED]
            for at, (dps, name) in enumerate(few):
                if held != weapons[name]:
                    held = _hold(client, conn, work, [weapons[name]], level, skill)
                    quiet_plain_attack(client, work)
                stats = drafting._set_skill(client, work, _at(client, work, skill["gem"]), [skill["gem"], name], level)
                few[at] = (float(headline.measure(client, work, stats).get("main_skill_dps") or 0), name)
            if max(few)[0] > 0:
                measured, best = few, (max(few)[0], max(few)[1], held_for(max(few)[1]))
    finally:
        client.call("delete_session", build_id=work)
    if best is None:
        why = f"PoB2 finds that {skill['gem']} does not work on {asked}" if asked and not legal else f"No skill fits both {skill['gem']} and the weapon"
        raise ValueError(f"{why}. Skills that fit: {', '.join(r['name'] for r in rows[:10])}.")
    if tried and best:
        # The Energy a source gives does not depend on the payload, so this ranks them well enough to measure only the best few again.
        fits = held_for(best[1])
        usable = [t for t in tried if t["row"]["skill"] != best[1] and (not fits or not t["weapon"] or t["weapon"] in fits)]
        few = sorted(usable, key=lambda t: -(t["energy"] or t["rate"]) * t["lasts"])[:5]
        skill["link"] = [skill["gem"], best[1]]
        _take_source(conn, skill, _try_sources(client, conn, build_id, skill, level, [t["row"] for t in few], len(few)), level)
    if skill.get("source") and skill["source"]["name"] == best[1]:
        raise ValueError(f"{best[1]} cannot be both the skill that sets {skill['gem']} off and the one socketed in it. Name another payload.")
    skill["payload"], skill["link"] = best[1], [skill["gem"], best[1]]
    skill["weapon_types"] = best[2]
    payload = drafting._read_skill(conn, best[1], level)
    skill["payload_attack"] = payload["attack"]
    if not asked and len(measured) > 1:
        measured.sort(reverse=True)
        top = measured[0][0] or 1.0
        skill["payload_options"] = [{"skill": n, "compared_with_the_best": f"{d / top:.0%}"} for d, n in measured[:5]]
    types = set(json.loads(row["skill_types_json"] or "[]"))
    if "CreatesMinion" in types:
        skill["assumptions"].append(f"PoB2 measures {best[1]} as if you used it yourself without a pause; {skill['gem']} uses it at its own speed")
    elif "Mirage" in str(row["description"]):
        skill["assumptions"].append(f"A Mirage is always there. It vanishes after a short time, so without a new one ({'dodge roll' if 'dodge' in str(row['description']) else 'attack'} again) the damage is lower")


def _with_state(client: Any, conn: sqlite3.Connection, build_id: str, skill: dict[str, Any], level: int, weapon_type: str | None, limits: dict[str, Any]) -> dict[str, Any]:
    """A form or buff deals no damage itself. The main skill is the one used with it: the one asked for, or the one that gains most."""
    from poe2_mcp import drafting

    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (skill["gem"],)).fetchone()
    text = str(row["description"] or "")
    tag = "spell" if re.search(r"\byour Spells\b|\bisn't a Spell\b", text) else "attack" if re.search(r"\byour (?:\w+ )?Attacks\b", text) else ""
    cls = _class_name(client.call("get_stats", build_id=build_id)["stats"])
    if skill.get("payload"):
        rows = [{"skill": skill["payload"], "weapon": None}]
    else:
        ranked = drafting.rank_main_skills(client, conn, cls, level, weapon_type="Unarmed" if skill.get("hollow_palm") else skill.get("fixed_weapon") or weapon_type or ("Wand" if tag == "spell" else None), top=40, player_limits=limits or None)
        mine = {w for w in str(row["weapon_types"] or "").split(", ") if w and w != "None"}
        rows = [r for r in ranked["skills"] if (not tag or tag in _all_tags(conn, r["skill"])) and not any(r.get(k) for k in ("needs_setup", "needs_resource", "minions", "attributes_missing", "held_down", "setup_requirement"))
                and (not mine or skill.get("hollow_palm") or drafting.ranked_weapon_class(r["weapon"]) in mine) and _dependable_named(conn, r["skill"])][:8]
    if not rows:
        raise ValueError(f"{skill['gem']} deals no damage itself, and no skill of this level gains from it. Name the skill to use with it as payload.")
    best: tuple[float, float, dict[str, Any]] | None = None
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    try:
        drafting._set_skill(client, work, None, [skill["gem"]], level, main=False)
        previous = None
        for r in rows:
            main = skill.get("used_with") or drafting._read_skill(conn, r["skill"], level)
            if not (skill.get("hollow_palm") or main.get("unarmed")):
                _hold(client, conn, work, [drafting.ranked_weapon_class(r["weapon"]).split(",")[0]] if r["weapon"] and r["weapon"] != "any" else _weapon_choice(main["weapon_types"], None, cls), level, skill)
            stats = drafting._set_skill(client, work, _at(client, work, previous) if previous else None, main["link"], level)
            previous = main["name"]
            dps = float(stats["offense"].get("combined_dps") or 0)
            if best is None or dps > best[0]:
                best = (dps, 0.0, main)
        # With and without it, on the chosen skill: what the player gets for the button or the Spirit.
        drafting._set_skill(client, work, _at(client, work, previous), best[2]["link"], level)
        side_index = _at(client, work, skill["gem"])
        off = client.call("set_skill_group", build_id=work, group_index=side_index, gems=[{"name": skill["gem"]}], label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1, enabled=False)["stats"]
        without = float(off["offense"].get("combined_dps") or 0)
    finally:
        client.call("delete_session", build_id=work)
    gain = upgrade_pct(best[0], without)
    most = re.search(r"Maximum (\d+) (\w+)", text)
    main = {**best[2], "notes": [*skill["notes"]], "assumptions": [*skill["assumptions"]]}
    main["state"] = {"skill": skill["gem"], "gain_pct": gain, "granted_by": describe_grant(skill["grant"]) if skill.get("grant") else None, "types": row["gem_type"], "why": _first_sentences(text)}
    main["notes"].insert(0, f"{skill['gem']} deals no damage itself, so the damage is {main['name']}'s with {skill['gem']} up"
                         + (f": {gain:+.0f}% on a bare character." if gain else ". PoB2 shows no change from it, so what it adds is not in the number."))
    if row["gem_type"] == "Shapeshift":
        main["assumptions"].append(f"{skill['gem']} is up the whole time" + (f" at its maximum of {most.group(1)} {most.group(2)}" if most else ""))
    main["grants"] = [g for g in (skill.get("grant"), main.get("grant")) if g]
    for key in ("weapon_base", "fixed_weapon", *(() if main.get("unarmed") else ("hollow_palm",))):
        if skill.get(key):
            main[key] = skill[key]
    return main


def upgrade_pct(after: float, before: float) -> float:
    return round(100 * (after / before - 1), 1) if before > 0 else 0.0


def _first_sentences(text: str, most: int = 260) -> str:
    return text if len(text) <= most else text[:most].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def more_copies(client: Any, build_id: str, index: int, skill: dict[str, Any], supports: list[str], level: int, spirit_limit: float | None) -> int:
    """Summon as many of this minion as the free Spirit pays for. Returns how many there are."""
    from poe2_mcp import drafting

    gem = dict(skill["link"][0]) if isinstance(skill["link"][0], dict) else {"name": skill["link"][0]}
    count = int(gem.get("count") or 1)
    before = client.call("get_stats", build_id=build_id)["stats"]
    while count < 30:
        trial = {**gem, "count": count + 1}
        after = drafting._set_skill(client, build_id, index, [trial, *skill["link"][1:], *supports], level)
        spent = float(before["defense"].get("spirit_unreserved") or 0) - float(after["defense"].get("spirit_unreserved") or 0)
        if spent <= 0 or drafting._spirit_left(after, spirit_limit) < 0 or float(after["offense"].get("combined_dps") or 0) <= 1.01 * float(before["offense"].get("combined_dps") or 0):
            break
        count, before = count + 1, after
    skill["link"] = [{**gem, "count": count}, *skill["link"][1:]]
    drafting._set_skill(client, build_id, index, [*skill["link"], *supports], level)
    return count


def fit_spirit(client: Any, build_id: str, index: int, skill: dict[str, Any], supports: list[str], level: int, spirit_limit: float | None) -> list[str]:
    """Drop the supports that make a persistent main skill reserve more Spirit than there is, the least useful first."""
    from poe2_mcp import drafting

    dropped: list[str] = []
    while supports and drafting._spirit_left(client.call("get_stats", build_id=build_id)["stats"], spirit_limit) < 0:
        trials = []
        for name in supports:
            after = drafting._set_skill(client, build_id, index, [*skill["link"], *(s for s in supports if s != name)], level)
            trials.append((min(0.0, drafting._spirit_left(after, spirit_limit)), float(after["offense"].get("combined_dps") or 0), name))
        now = drafting._set_skill(client, build_id, index, [*skill["link"], *supports], level)
        worst = drafting._spirit_left(now, spirit_limit)
        best = max(trials)
        if best[0] <= worst:
            break  # no support is to blame
        supports.remove(best[2])
        dropped.append(best[2])
        drafting._set_skill(client, build_id, index, [*skill["link"], *supports], level)
    return dropped


def charge_cost(conn: sqlite3.Connection, name: str) -> tuple[int, str, float] | None:
    """(charges, which, seconds a totem lasts) for a totem that costs charges to place."""
    row = conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type = 'Totem' LIMIT 1", (name,)).fetchone()
    need = re.search(r"active_skill_requires_X_(\w+)_charges = (\d+)", str(row["stats_text"] or "")) if row else None
    if not need:
        return None
    lasts = re.search(r"base_totem_duration = (\d+)", row["stats_text"])
    return int(need.group(2)), need.group(1).replace("_", " ").title().replace(" Or ", " or ") + " Charges", int(lasts.group(1)) / 1000 if lasts else 8.0


# ---------------------------------------------------------------- comparing it with other skills


def rank_alone(client: Any, conn: sqlite3.Connection, class_name: str, level: int, skill: dict[str, Any], ascendancy: str | None = None,
               weapon_type: str | None = None, limits: dict[str, Any] | None = None) -> dict[str, Any]:
    """One rank_main_skills row for a skill that is granted, socketed, triggered or bound from a monster: measured like the others,
    bare with a plain weapon of the level, but with what it needs in place."""
    from poe2_mcp import drafting, profiles

    row = conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered, availability != 'craftable' LIMIT 1", (skill["gem"],)).fetchone()
    ascendancy = ascendancy or next((g["ascendancy"] for s in (skill, skill.get("used_with") or {}) if (g := s.get("grant")) and g.get("ascendancy")), None)
    build = client.call("create_build", class_name=class_name, ascendancy=ascendancy, level=level, name="Skill comparison", build_id=None, config=profiles.campaign_state(level)[1])["build_id"]
    try:
        skill, _ = prepare(client, conn, build, skill, level, weapon_type, limits)
        drafting._side_groups(client, build, skill, level)
        drafting._set_skill(client, build, None, skill["link"], level)
        held = None
        if not skill.get("unarmed") and not skill.get("hollow_palm"):
            wanted = skill.get("source_weapon") or (draft_preferences.resolve_weapon(weapon_type, db.weapon_class) if weapon_type else None)
            fits = (skill.get("source") or skill)["weapon_types"]
            kinds = ["Sceptre"] if not fits and not wanted and (skill["kind"] == "monster" or skill.get("minion")) else _weapon_choice(fits, wanted, class_name)
            held = _hold(client, conn, build, kinds, level, skill)
        if skill.get("source"):
            quiet_plain_attack(client, build)
        drafting._reselect(client, build, drafting._index_of(client, build, skill["name"]))
        if skill.get("several"):
            more_copies(client, build, drafting._index_of(client, build, skill["name"]), skill, [], level, None)
        stats = client.call("get_stats", build_id=build)["stats"]
        rate = None
        if stats["offense"].get("trigger") and not stats["offense"]["trigger"].get("estimated"):
            _finished_power(client, build, level)
            rate = trigger_text(client.call("get_stats", build_id=build)["stats"]["offense"]["trigger"], str(stats["offense"].get("main_skill_name")))
    finally:
        client.call("delete_session", build_id=build)
    label, _gems, assumptions = shown(skill, stats["offense"])
    if rate:
        assumptions = [a for a in skill["assumptions"]]
    tags = _all_tags(conn, skill["gem"]) | (_all_tags(conn, skill["payload"]) if skill.get("payload") and skill["kind"] == "carrier" else set())
    minion = bool(stats["offense"].get("minion"))
    told = report(conn, skill, stats)
    if trigger := told.get("trigger"):
        told["trigger"] = {"set_off_by": trigger.get("set_off_by"), "how_often": rate or trigger["how_often"],
                           **({"note": "The rate is for a character with typical finished power, because Energy grows with critical hits and damage. `damage` is bare like every other row, "
                                       "so it is almost only the skill that sets it off. draft_stage measures both for the real build."} if rate else {})}
    return {
        "skill": label, **({"usable_from_level": first} if (first := usable_from(row["name"]) or (ASCENDANCY_FROM_LEVEL if (skill.get("grant") or {}).get("ascendancy") else None)) else {}),
        "damage": round(float(stats["offense"].get("combined_dps") or 0), 1), "weapon": held or ("Unarmed" if skill.get("hollow_palm") or skill.get("unarmed") else "any"), "tags": sorted(t for t in tags if t in drafting._STYLE_TAGS),
        "what_it_does": drafting._clip(str(row["description"]), 240), **({"minions": True} if minion else {}), **told,
        **({"assumes": assumptions} if assumptions else {}),
        "draft_with": {"main_skill": row["name"], **({"payload": skill["payload"]} if skill.get("payload") else {"payload": skill["monster"]["monster"]} if skill.get("monster") else
                                                     {"payload": skill["name"]} if skill.get("state") else {}), **({"ascendancy": ascendancy} if ascendancy else {}),
                       **({"weapon_type": "Unarmed"} if skill.get("hollow_palm") or skill.get("unarmed") else {"weapon_type": weapon_type} if weapon_type else {})},
    }


def granted_by(conn: sqlite3.Connection, ascendancy: str) -> list[str]:
    """The damage skills this ascendancy's passives grant. Buffs and forms are left out: they change another skill."""
    names: list[str] = []
    for r in conn.execute("SELECT stats_text FROM passives WHERE ascendancy = ? COLLATE NOCASE AND stats_text LIKE '%Grants Skill:%' ORDER BY id", (ascendancy.strip(),)):
        names += _GRANT_RE.findall(r["stats_text"])
    out = []
    for name in dict.fromkeys(names):
        row = conn.execute("SELECT * FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name.lower(),)).fetchone()
        if row and kind_of(row) == "direct" and row["availability"] != "craftable" and "base_deal_no_damage" not in str(row["stats_text"] or ""):
            out.append(row["name"])
    return out


def also_possible(conn: sqlite3.Connection, level: int) -> list[str]:
    """What the ranked list leaves out, and how to have it measured."""
    carriers = [r["name"] for r in conn.execute("SELECT * FROM gems WHERE gem_type != 'Support' AND availability = 'craftable' AND unique_triggered = 0 AND tags_json LIKE '%\"meta\"%' ORDER BY name")
                if kind_of(r) == "carrier" and progression_validation.best_gem_level(r["name"], level) is not None]
    monster_gems = [n for n in BOUND_MINIONS if cut_level(n, level) is not None]
    return [
        *([f"{' and '.join(monster_gems)}: made from a monster. Pass one as main_skill here or to draft_stage and the strongest monster a player can get is measured, or name yours with payload."] if monster_gems else []),
        *([f"{', '.join(carriers)}: these use a skill socketed in them. Pass one as main_skill and the best socketed skill is measured, or name it with payload."] if carriers else []),
        "Skills granted by an ascendancy, item or passive: give the ascendancy, or pass the skill's name as main_skill.",
    ]


# ---------------------------------------------------------------- telling the player


def with_granting_items(gear: list[dict[str, Any]], grants_needed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The gear list of a guide with the item the main skill comes from in it, first and by name."""
    out = list(gear)
    for g in reversed([g for g in grants_needed if g["kind"] != "passive"]):
        slot = {"Weapon": "Weapon 1", "Ring": "Ring 1"}.get(g["slot"], g["slot"])
        entry = next((e for e in out if e["slot"] == slot), {"slot": slot, "priority_stats": []})
        named = {"unique_option": g["name"]} if g["kind"] == "unique" else {"target_base": g["name"]}
        first = f"Gives its charges: {g['gives']}" if g.get("gives") else f"Grants the main skill ({g['skill']})" if g.get("skill") else "Grants the main skill"
        out = [{**entry, **named, "priority_stats": [first, *entry["priority_stats"]]}, *(e for e in out if e["slot"] != slot)]
    return out


def bare_hands(skill: dict[str, Any]) -> None:
    """Set a skill up for a player who asked to hold no weapon, or raise when it cannot be used that way."""
    used = skill.get("used_with") or skill
    asks = skill["kind"] == "state" and not skill.get("used_with")  # the skill used with it is still to be chosen among those that can
    if skill.get("copies_weapon"):
        raise ValueError(f"{skill['name']} copies the weapon in your main hand, so it does nothing with bare hands. {_BARE_HANDS}")
    if not asks and not used.get("unarmed") and not {"Staff", "Quarterstaff"} & set(used["weapon_types"]):
        raise ValueError(f"{used['name']} cannot be used with bare hands. {_BARE_HANDS}")
    skill["hollow_palm"] = not used.get("unarmed")


_BARE_HANDS = "Hollow Palm Technique works with Quarterstaff skills, and concoctions need no weapon."


def take_hollow_palm(client: Any, conn: sqlite3.Connection, build_id: str, level: int) -> list[dict[str, Any]]:
    palm = conn.execute("SELECT id, name FROM passives WHERE name = 'Hollow Palm Technique' LIMIT 1").fetchone()
    return apply_grant(client, conn, build_id, {"kind": "passive", "name": palm["name"], "id": int(palm["id"]), "ascendancy": ""}, level) if palm else []


def weaponless(conn: sqlite3.Connection) -> list[str]:
    """Damage skills that only work with empty hands, such as concoctions."""
    return [r["name"] for r in conn.execute("SELECT * FROM gems WHERE weapon_types = 'None' AND gem_type != 'Support' AND unique_triggered = 0 ORDER BY name")
            if kind_of(r) == "direct"]


def is_plain(skill: dict[str, Any]) -> bool:
    """A cut gem that deals its own damage: everything drafting.py did before this module still applies to it."""
    return skill.get("kind", "direct") == "direct" and not any(skill.get(k) for k in ("grant", "source", "state", "unarmed", "hollow_palm", "monster"))


def shown(skill: dict[str, Any], offence: dict[str, Any]) -> tuple[str, list[str], list[str]]:
    """(label, gems, what the damage number assumes) of the main skill in a guide."""
    gems = [g if isinstance(g, str) else g["name"] for g in skill["link"]]
    label = " + ".join(gems)
    if skill.get("monster"):
        gems = [skill["gem"]]
    minion = offence.get("minion") or {}
    extra = [a.rstrip(".") for a in skill.get("assumptions") or []]
    if (count := float(minion.get("count") or 1)) > 1:
        extra.append(minion.get("kept_up") or f"{count:g} of them, all attacking the same enemy")
    if _helps_only(offence):
        extra.append(f"None of it is {gems[-1]}'s, which deals no damage: it is all your other minions'")
    if trigger := offence.get("trigger"):
        extra.append(trigger_text(trigger, gems[-1]).rstrip("."))
        if trigger.get("other_skills_dps"):
            extra.append(f"{trigger.get('triggered_dps', 0):,.0f} of it is {gems[-1]} and {trigger['other_skills_dps']:,.0f} the skill that sets it off")
    return label, gems, extra


_ON_COMMAND_RE = re.compile(r"will only act when you Command", re.I)


def _helps_only(offence: dict[str, Any]) -> bool:
    """A minion with no damage of its own, such as Navira: what PoB2 adds up is the other minions'."""
    return bool(offence.get("minion")) and not float(offence["minion"].get("dps_each") or 0) and float(offence.get("combined_dps") or 0) > 0


def _how_often(reach: dict[str, Any] | None) -> str:
    """The rate the damage number rests on, so that no other rate stands next to it."""
    found = next((x for x in (reach or {}).get("limits") or [] if x["factor"] in ("triggers per second", "dodge rolls")), None)
    if not found:
        return ""
    rate = float(found["value"] or 0)
    often = f"About {rate:.1f} times a second" if rate >= 1 else f"About once every {1 / rate:.1f} s" if rate else "Never"
    return f"{often} on a lone boss. {found['arithmetic']}"


def report(conn: sqlite3.Connection, skill: dict[str, Any], stats: dict[str, Any], reach: dict[str, Any] | None = None) -> dict[str, Any]:
    """The part of a draft that explains a skill that is not a plain gem. Empty for one that is. `reach` is its reachable damage."""
    offence = stats["offense"]
    out: dict[str, Any] = {}
    if skill.get("grant"):
        out["granted_by"] = describe_grant(skill["grant"])
    if skill.get("state"):
        out["used_with"] = {k: skill["state"][k] for k in ("skill", "gain_pct", "granted_by") if skill["state"].get(k) is not None}
    if skill.get("monster"):
        out["monster"] = dict(skill["monster"])
        if (count := int(float((offence.get("minion") or {}).get("count") or 1))) > 1:
            out["monster"]["how_many"] = count
    if skill.get("payload"):
        out["socketed_skill"] = {"skill": skill["payload"], "in": skill["gem"],
                                 **({"compared": skill["payload_options"]} if skill.get("payload_options") else {})}
    if (allowed := int(float(offence.get("totems_allowed") or 0))) > 1 and not charge_cost(conn, skill["gem"]):
        out["totems"] = {"at_once": allowed, "damage_each": round(float(offence.get("combined_dps") or 0)),
                         "note": f"PoB2 shows one totem. Keep all {allowed} standing on the same enemy: boss_damage counts them for the time they stand and fire."}
    if trigger := offence.get("trigger"):
        out["trigger"] = {"how_often": _how_often(reach) or trigger_text(trigger, str(offence.get("main_skill_name"))), "estimated": bool(trigger.get("estimated")) or (reach or {}).get("confidence") == "estimated",
                          "set_off_by": (skill.get("source") or {}).get("name") or trigger.get("source_skill")}
        if trigger.get("energy_per_s") and not trigger.get("estimated") and "dodge" not in _says_when(conn, skill["gem"]):
            out["trigger"]["on_packs"] = "Energy grows with the Power of the monsters hit, so it goes off more often in packs than on a lone boss."
    elif skill.get("source"):
        out["fed_by"] = {"skill": skill["source"]["name"], "why": f"{skill['gem']} needs it: {(offence.get('minion') or {}).get('kept_up') or 'it sets it off'}."}
    if skill.get("source") and (lasts := float((offence.get("trigger") or {}).get("kept_up_share", 1))) < 0.9:
        out["mana"] = f"Mana lasts for about {lasts:.0%} of the uses of {skill['source']['name']} in a long fight, so the damage and the triggers drop to about that share."
    notes = list(skill.get("notes") or [])
    if skill.get("minion") and _helps_only(offence):
        notes.insert(0, f"{skill['gem']} deals no damage: all the damage shown is your other minions'. Keep it as a helper and draft the build around one of them, or around an attack or spell of your own (rank_main_skills).")
    elif skill.get("minion") and skill.get("grant") and not skill.get("several") and not skill.get("source"):
        if not skill.get("partner"):
            notes.append(f"There is only one {skill['gem']}, and it fights beside you. Attack with a skill of your own too: rank_main_skills finds one for the same weapon, and its damage comes on top.")
    trigger = offence.get("trigger") or {}
    alone, total = float(trigger.get("triggered_dps") or 0), float(offence.get("combined_dps") or 0)
    if reach and "main_skill_dps" in reach:
        alone, total = reach["main_skill_dps"], reach["reachable_boss_dps"]
    if skill.get("payload") and skill.get("source") and total and alone < 0.1 * total:
        notes.append(f"On a lone boss {skill['payload']} adds only {alone / total:.0%} of the damage: {skill['source']['name']} deals the rest. "
                     f"Tell the player that {skill['gem']} is a bonus for packs here, and that its Spirit could pay for a buff instead.")
    if notes:
        out["about_this_skill"] = notes
    return out


def _says_when(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT description FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name,)).fetchone()
    return str(row["description"] or "") if row else ""


def _carrier_buttons(text: str, main: str, payload: str, source: str | None) -> tuple[str, str]:
    """(packs, boss) for a trigger or meta gem, from its own description: some fire by themselves, some only when pressed."""
    filled = f" while you use {source}" if source else ""
    if re.search(r"Using the Invocation", text):
        return (f"Switch it on once. It gathers Energy{filled}. Then press {main} to cast {payload}: it never goes off by itself.",
                f"Press {main} as soon as it has the Energy for {payload}. It holds more, so save it for an opening if the boss jumps away.")
    if re.search(r"when you dodge roll", text):
        return (f"Switch it on once. Every dodge roll adds Energy, and when it is full {payload} goes off by itself.",
                f"Dodge roll often, also when nothing threatens you: only rolling makes {payload} go off.")
    if re.match(r"Channel\b", text):
        return (f"Hold the button next to a pack: the images use {payload} for you.", f"Hold it next to the boss and let go to dodge. {payload} only happens while you channel.")
    if source:
        return f"Switch it on once. {payload} then goes off by itself{filled}.", f"Nothing to press: {payload} goes off by itself."
    return f"Switch it on once. {_first_sentences(text, 160)}", f"{payload} does the damage. Keep it going between dodges."


def _minion_buttons(text: str, fed: str | None) -> tuple[str, str]:
    """(packs, boss) for one minion, from its own description."""
    if _ON_COMMAND_RE.search(text):
        return "Summon it once, then Command it onto each pack: it does nothing by itself.", "Command it onto the boss every time it is ready."
    if re.search(r"whenever you use a damaging Skill", text):
        yours = fed or "a damaging Skill of your own"
        return f"Summon it once. It strikes each time you use {yours}, and Command it for its big Fire Spell.", f"Keep using {yours} on the boss: it only strikes when you do. Command it whenever that is ready."
    return "Summon it once; it fights on its own.", "Point your minions at the boss and stay alive."


def fix_rotation(conn: sqlite3.Connection, steps: dict[str, list[dict[str, Any]]], skill: dict[str, Any], stats: dict[str, Any], where: list[str],
                 reach: dict[str, Any] | None = None) -> None:
    """The ordinary rotation says 'use it on every pack', which is wrong for a skill that is triggered, placed or summoned."""
    if is_plain(skill):
        return
    main, payload = skill["gem"], skill.get("payload")
    source, state = (skill.get("source") or {}).get("name"), (skill.get("state") or {}).get("skill")
    minion = bool((stats["offense"].get("minion")))
    first: list[tuple[str, str, str]] = []
    if skill["kind"] == "carrier" and source:
        first = [(source, "This is the button you press on every pack.", "Keep using it on the boss between dodges."),
                 (main, *_carrier_buttons(_says_when(conn, main), main, payload, source))]
    elif skill["kind"] == "carrier":
        row = conn.execute("SELECT gem_type, description FROM gems WHERE name = ? AND gem_type != 'Support' LIMIT 1", (main,)).fetchone()
        if row["gem_type"] == "Totem":
            free = (skill.get("charge_source") or {}).get("kind") == "keystone"  # totems then cost no charges
            cost = (f" Place it again every {skill['charges'][2]:g} s, as soon as it runs out." if free else
                    f" Each one costs {skill['charges'][0]} {skill['charges'][1]}, so build those first.") if skill.get("charges") else ""
            first = [(main, f"Place it at the edge of a pack; it uses {payload} for you.{cost}", f"Keep it standing next to the boss and dodge while it uses {payload}.{cost}")]
        elif minion:
            first = [(main, "Summon it once; it fights on its own.", "Stay alive while it fights.")]
        else:
            first = [(main, *_carrier_buttons(str(row["description"] or ""), main, payload, None))]
    elif source:
        first = [(source, f"Cast it on every pack; each cast calls {main}.", f"Keep casting it: {main} vanish after a few seconds."), (main, "Switch it on once.", "")]
    elif minion:
        first = [(skill["name"], *_minion_buttons(_says_when(conn, skill["gem"]), (skill.get("partner") or {}).get("skill")))]
    elif skill.get("unarmed"):
        first = [(skill["name"], "Throw it at packs. It uses charges of your Mana Flask, so watch the flask.", "Throw it at the boss between dodges while the Mana Flask has charges.")]
    if state:
        first = [(state, f"Use it before a big pack, then {skill['name']}.", f"Use it before the boss, then keep using {skill['name']}.")] if (skill["state"]["types"] == "Shapeshift") else first
    names = {n for n, _, _ in first} | {main} | ({state} if state and first else set())
    if not first:
        return
    for phase, at in (("mapping", 1), ("bossing", 2)):
        rest = [s for s in steps[phase] if s.get("skill") not in names]
        steps[phase][:] = [*({"skill": f[0], "detail": f[at], "stages": where} for f in first if f[at]), *rest]
