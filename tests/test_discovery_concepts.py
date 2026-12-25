"""Evidence-driven concept generation: locks, restrictions, diversity, evidence, tight pools and optional mining."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from poe2_mcp import db, discovery_concepts as dc
from poe2_mcp.item_classes import SHIELDS

REQUIRED = ("id", "skill", "family", "title", "hypothesis", "requirements", "evidence", "test", "discovery_score")
_WEAPON_CLASSES = {"Bow", "Crossbow", "Spear", "Quarterstaff", "Staff", "Talisman", "Two Hand Axe", "Two Hand Mace", "Two Hand Sword", "Claw", "Dagger", "Flail",
                   "One Hand Axe", "One Hand Mace", "One Hand Sword", "Wand", "Sceptre"}  # fmt: skip


@pytest.fixture(scope="module")
def live() -> sqlite3.Connection:
    """The real index, opened read-only: these tests never write to live data."""
    if not Path(db.DB_PATH).exists():
        pytest.skip("the game data index is not built")
    conn = sqlite3.connect(f"file:{Path(db.DB_PATH).as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


def _rows(conn: sqlite3.Connection, weapon: str) -> list[dict]:
    """rank_main_skills-like rows for skills of one weapon (the order and numbers are placeholders, not measurements)."""
    out = []
    for r in conn.execute(
        "SELECT name, weapon_types, tags_json FROM gems WHERE gem_type = 'Attack' AND availability = 'craftable' AND unique_triggered = 0 ORDER BY name"
    ):
        kinds = [w for w in r["weapon_types"].split(", ") if w]
        if weapon in kinds and len(kinds) <= 3:
            tags = [t for t in json.loads(r["tags_json"]) if t in ("area", "melee", "slam", "strike", "projectile", "chaining")]
            out.append({"skill": r["name"], "weapon": weapon, "damage": 100.0 - len(out), "tags": tags})
    return out


def _check_shape(res: dict) -> None:
    concepts = res["concepts"]
    assert concepts[0]["family"] == "baseline" and res["baseline_id"] == concepts[0]["id"]
    ids = [c["id"] for c in concepts]
    assert len(ids) == len(set(ids))
    for c in concepts:
        for k in REQUIRED:
            assert k in c, (k, c["id"])
        assert isinstance(c["requirements"], list) and all(isinstance(r, str) for r in c["requirements"])
        assert isinstance(c["discovery_score"], int) and 0 <= c["discovery_score"] <= 100
        assert c["evidence"] and all({"source", "name", "kind", "text"} <= set(e) for e in c["evidence"])
        assert {"steps", "falsified_if", "pob_measurable"} <= set(c["test"])
        assert not {"dps", "damage", "estimated_damage"} & set(c)  # no invented damage numbers
    assert 1 <= len(res["prototype_ids"]) <= 5
    assert set(res["prototype_ids"]) <= set(ids[1:])


def _check_evidence_verbatim(conn: sqlite3.Connection, res: dict, class_name: str) -> None:
    """Every quoted line exists in the data it names (class-specific passive text included)."""
    variants = dc._class_passives(conn, class_name)
    for c in res["concepts"]:
        for e in c["evidence"]:
            kind, _, ident = e["source"].partition(":")
            if e.get("derived"):
                assert e["kind"] in ("skill_type", "ranked_row")  # written from gem fields, and marked so
                continue
            if kind == "unique":
                text = conn.execute("SELECT mods_text FROM uniques WHERE id = ?", (ident,)).fetchone()[0]
            elif kind == "passive":
                text = variants.get(e["source"], (None, ""))[1] + "\n" + conn.execute("SELECT stats_text FROM passives WHERE id = ?", (ident,)).fetchone()[0]
            elif kind == "gem":
                r = conn.execute("SELECT description, stats_text FROM gems WHERE id = ?", (ident,)).fetchone()
                text = f"{r[0]}\n{r[1]}"
            else:
                continue  # keyword definitions, skill types, measured rows
            assert e["text"] in text, (c["id"], e["source"], e["text"])


def _unique_classes(conn: sqlite3.Connection, res: dict) -> set[str]:
    out = set()
    for c in res["concepts"]:
        for i in c.get("interventions") or []:
            if i["kind"] == "unique":
                out.add(conn.execute("SELECT item_class FROM uniques WHERE id = ?", (i["entity_key"].split(":")[1],)).fetchone()[0])
    return out


def test_shadow_dagger_gives_many_distinct_evidence_backed_concepts(live: sqlite3.Connection) -> None:
    rows = _rows(live, "Dagger")
    res = dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", weapon_type="dagger", limit=18)
    _check_shape(res)
    _check_evidence_verbatim(live, res, "Shadow")
    concepts = res["concepts"]
    assert res["class_name"] == "Shadow" and res["weapon_type"] == "Dagger" and res["locked"]["weapon"]
    assert 10 <= len(concepts) <= 18
    assert len({c["family"] for c in concepts[1:]}) >= 6
    assert {c["skill"] for c in concepts} <= {r["skill"] for r in rows}
    primaries = [c["intervention"]["entity_key"] for c in concepts[1:] if c.get("intervention")]
    assert len(primaries) == len(set(primaries))  # one concept per intervention
    assert _unique_classes(live, res) <= {"Dagger"} | ({c for c in ("Amulet", "Belt", "Body Armour", "Boots", "Gloves", "Helmet", "Ring", "Jewel", "Charm", *SHIELDS, "Focus", "Flask")})
    for c in concepts:
        for i in c.get("interventions") or []:
            if i["kind"] == "ascendancy_passive":
                assert i["ascendancy"] in ("Assassin", "Infiltrator")
            if i["kind"] in ("support", "skill", "meta"):
                avail = live.execute("SELECT availability FROM gems WHERE id = ?", (i["entity_key"].split(":", 1)[1],)).fetchone()[0]
                assert avail != "retired_or_unavailable"
    # Multi-step cause and effect, not only one-line tag overlap.
    assert any(c["family"] in ("chain", "trigger", "combo") for c in concepts)


def test_big_hammer_clear_keeps_the_weapon_and_class(live: sqlite3.Connection) -> None:
    rows = _rows(live, "Two Hand Mace")
    res = dc.generate_concepts(live, ranked_rows=rows, class_name="warrior", weapon_type="big hammer", playstyle="blow up the screen clear", limit=16)
    _check_shape(res)
    assert res["weapon_type"] == "Two Hand Mace" and res["playstyle"] == "clear" and res["class_name"] == "Warrior"
    assert len(res["concepts"]) >= 10
    classes = _unique_classes(live, res)
    assert not (classes & _WEAPON_CLASSES) - {"Two Hand Mace"}
    assert not classes & {*SHIELDS, "Focus", "Quiver"}  # a two-handed weapon leaves no off hand
    for c in res["concepts"]:
        for i in c.get("interventions") or []:
            if i["kind"] == "ascendancy_passive":
                assert i["ascendancy"] in ("Titan", "Warbringer", "Smith of Kitava")
        for e in c["evidence"]:
            if e["kind"] in ("unique", "notable", "keystone", "ascendancy", "support"):
                assert not re.search(r"(?<!cross)\bbows?\b|\bspears?\b|\bdaggers?\b|\bclaws?\b", e["text"], re.I), (c["id"], e["text"])


def test_locked_main_skill_is_used_by_every_concept(live: sqlite3.Connection) -> None:
    rows = _rows(live, "Dagger")
    res = dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", weapon_type="Dagger", main_skill="viper strike", mode="balanced", limit=14)
    _check_shape(res)
    assert res["main_skill"] == "Viper Strike" and res["locked"]["main_skill"] and res["skills_considered"] == ["Viper Strike"]
    assert {c["skill"] for c in res["concepts"]} == {"Viper Strike"}
    assert len(res["concepts"]) >= 8
    # Viper Strike poisons explicitly, so at least one concept pays off on that Poison.
    assert any("poison" in c["mechanics"]["produces"] or "poison" in c["mechanics"]["consumes"] for c in res["concepts"][1:])


def test_locked_ascendancy_excludes_the_other_ascendancy(live: sqlite3.Connection) -> None:
    res = dc.generate_concepts(live, ranked_rows=_rows(live, "Dagger"), class_name="Shadow", ascendancy="infiltrator", weapon_type="Dagger", limit=20)
    assert res["ascendancy"] == "Infiltrator"
    assessed = [i for c in res["concepts"] for i in c.get("interventions") or [] if i["kind"] == "ascendancy_passive"]
    assert all(i["ascendancy"] == "Infiltrator" for i in assessed)
    for c in res["concepts"]:
        assert "(Assassin)" not in " ".join(c["requirements"])


def test_invalid_requests_are_refused(live: sqlite3.Connection) -> None:
    rows = _rows(live, "Dagger")
    with pytest.raises(ValueError, match="cannot be used with a Two Hand Mace"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", weapon_type="big hammer", main_skill="Viper Strike")
    with pytest.raises(ValueError, match="not a Shadow ascendancy"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", ascendancy="Titan")
    with pytest.raises(ValueError, match="Unknown class"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Necromancer")
    with pytest.raises(ValueError, match="mode"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", mode="random")
    with pytest.raises(ValueError, match="not an available active skill"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", main_skill="Viper Strikee")
    with pytest.raises(ValueError, match="No ranked skill"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Shadow", weapon_type="Bow")


# --- Line reading ------------------------------------------------------------------------------------------------------------


def test_implicit_weapon_and_charge_owner():
    ctx = object.__new__(dc._Context)
    ctx.weapon = ""
    ctx.level = 85
    ctx.pool = {"entities": {"off": {"kind": "unique", "item_class": "Tower Shield"}}}
    profile = {"weapon_types": ["Two Hand Mace"]}
    assert not ctx.entity_ok("off", profile)
    assert ctx.entity_ok("off", {"weapon_types": ["Dagger"]})
    assert not ctx.entity_ok("off", {"weapon_types": ["Dagger", "Two Hand Mace"],
                                     "row": {"weapon": "Two Hand Mace"}})
    assert dc._condition("power_charge").startswith("you sustain")
    assert dc._condition("poison").startswith("the enemy")
    for family in ("combo", "trigger"):
        idea = {"family": family, "evidence": [{"kind": "skill", "text": "When a companion hits"}]}
        assert not dc.discovery_scope.plausible(dict(tags=[], types=[], description=""), idea)


def test_line_reading_keeps_direction_and_actor() -> None:
    a = dc.analyze_line("Gain 3 Rage when you kill a Bleeding Enemy")
    assert a["outputs"] == {"rage"} and {"kill", "bleed"} <= a["inputs"]
    assert "hit" not in dc.analyze_line("Gain 3 Rage when Hit by an Enemy")["inputs"]  # being hit is not hitting
    assert "self:ignite" in dc.analyze_line("50% increased Fire Damage while Ignited")["inputs"]
    assert "poison" not in dc.analyze_line("Cannot inflict non-Necrotic Poison on targets already inflicted with Poison")["outputs"]
    assert "heavy_stun" not in dc.analyze_line("Avoiding damage in this way causes you to accumulate Heavy Stun buildup")["outputs"]
    assert dc.analyze_line("Attacks have 10% chance to Maim on Hit")["outputs"] == {"maim"}
    assert dc.analyze_line("40% increased Attack Damage against Maimed Enemies")["inputs"] == {"maim"}
    assert dc.analyze_line("Gain 4% of Physical Damage as extra Chaos Damage")["convert"] == ("physical", "chaos")
    assert "corpse" in dc.analyze_line("Cause a Corpse to violently explode, damaging surrounding enemies.")["inputs"]
    assert not dc.analyze_line("-10 Physical damage taken from Projectile Attacks")["offense"]


def test_support_requirement_expressions() -> None:
    assert dc._support_fits({"require": ["Attack", "Damage", "AND"]}, {"Attack", "Damage"})
    assert not dc._support_fits({"require": ["Attack", "Damage", "AND"]}, {"Attack"})
    assert dc._support_fits({"require": ["Projectile", "ProjectileSpeed"]}, {"ProjectileSpeed"})
    assert not dc._support_fits({"require": [], "exclude": ["Triggered"]}, {"Triggered", "Spell"})


# --- A tiny index: tight pools, forbidden entries, optional mining -------------------------------------------------------------


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _gem(**kw) -> dict:
    base = {"id": "", "name": "", "base_type": "", "game_id": "", "variant_id": "", "gem_type": "Attack", "tag_string": "", "tags_text": "", "tags_json": "[]",
            "weapon_types": "", "skill_types_json": "[]", "require_skill_types_json": "[]", "exclude_skill_types_json": "[]", "add_skill_types_json": "[]",
            "gem_families_json": "[]", "spirit_cost": 0, "mana_cost": 10, "base_crit": 0, "cast_time": 1, "damage_eff": 1, "natural_max_level": 20,
            "req_str": 0, "req_dex": 0, "req_int": 0, "unique_triggered": 0, "description": "", "stats_text": "", "availability": "craftable"}  # fmt: skip
    base.update(kw)
    base["game_id"] = base["base_type"] = base["variant_id"] = base["id"]
    return base


def _passive(pid: int, name: str, node_type: str, text: str, neighbors: list[int], ascendancy: str = "", notable: int = 1) -> dict:
    return {"id": pid, "name": name, "node_type": node_type, "ascendancy": ascendancy, "class_start_id": None, "is_keystone": 0, "is_notable": notable,
            "is_jewel_socket": 0, "is_attribute_choice": 0, "stats_text": text, "stats_json": json.dumps(text.splitlines() if text else []),
            "neighbors_json": json.dumps(neighbors), "options_json": None, "unlock_requires_json": "[]", "anoint_recipe_json": "[]", "game_id": f"n{pid}"}  # fmt: skip


@pytest.fixture()
def tiny(tmp_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(tmp_path / "tiny.db"))
    conn.row_factory = sqlite3.Row
    db.init_schema(conn)
    asc = [{"id": 1, "internal_id": "Shadow1", "name": "Assassin"}, {"id": 2, "internal_id": "Shadow2", "name": "Infiltrator"}]
    _insert(conn, "classes", {"id": 4, "name": "Shadow", "base_str": 10, "base_dex": 15, "base_int": 15, "start_node_id": 1, "ascendancies_json": json.dumps(asc)})
    _insert(conn, "passives", _passive(1, "SHADOW", "ClassStart", "", [2], notable=0))
    _insert(conn, "passives", _passive(2, "Venom Craft", "Notable", "40% increased Damage against Poisoned Enemies", [1]))
    _insert(conn, "passives", _passive(3, "Lethal Test", "Notable", "Poisons you inflict deal Damage 30% faster", [], ascendancy="Assassin"))
    _insert(conn, "passives", _passive(4, "Other Path", "Notable", "50% increased Damage against Poisoned Enemies", [], ascendancy="Infiltrator"))
    _insert(conn, "gems", _gem(id="g/viper", name="Viper Strike", weapon_types="Dagger", tags_json='["attack", "chaos", "melee", "strike"]',
                               skill_types_json='["Attack", "Melee", "Damage", "MeleeSingleTarget"]', description="Perform a noxious stab that Poisons enemies."))
    _insert(conn, "gems", _gem(id="g/boost", name="Venom Boost", gem_type="Support", require_skill_types_json='["Attack"]', tags_json='["support"]',
                               description="Supports Attacks, causing them to deal more damage against Poisoned enemies."))
    _insert(conn, "gems", _gem(id="g/old", name="Old Venom", gem_type="Support", availability="retired_or_unavailable", require_skill_types_json='["Attack"]',
                               description="Supports Attacks, causing them to deal 90% more damage against Poisoned enemies."))
    _insert(conn, "gems", _gem(id="g/spellonly", name="Spell Venom", gem_type="Support", require_skill_types_json='["Spell"]',
                               description="Supports Spells, causing them to deal more damage against Poisoned enemies."))
    for name, cls, slot, mods in (
        ("Bow of Venom", "Bow", "Weapon 1", "100% increased Damage against Poisoned Enemies"),
        ("Venom Ring", "Ring", "Ring 1", "30% increased Damage against Poisoned Enemies"),
        ("Burning Band", "Ring", "Ring 2", "30% increased Damage against Ignited Enemies"),
    ):
        _insert(conn, "uniques", {"name": name, "base_type": f"{name} Base", "item_class": cls, "slot": slot, "mods_text": mods, "raw_text": mods})
    conn.commit()
    yield conn
    conn.close()


_ROW = [{"skill": "Viper Strike", "weapon": "Dagger", "damage": 50.0, "tags": ["melee", "strike"]}]


def _no_mining(monkeypatch: pytest.MonkeyPatch, hits: list[dict] | None = None, error: Exception | None = None) -> None:
    from poe2_mcp import discovery_mining

    def scan(conn, query="", *, changed_only=False, limit=20, kind=""):
        if error:
            raise error
        return {"hits": list(hits or []) if changed_only else []}

    monkeypatch.setattr(discovery_mining, "scan_modifiers", scan)


def test_tight_pool_reports_a_shortfall_and_never_offers_forbidden_entries(tiny: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_mining(monkeypatch)
    res = dc.generate_concepts(tiny, ranked_rows=_ROW, class_name="Shadow", ascendancy="Assassin", weapon_type="Dagger", main_skill="Viper Strike", limit=14)
    names = {i["name"] for c in res["concepts"] for i in c.get("interventions") or []}
    assert {"Venom Craft", "Venom Ring", "Venom Boost"} <= names
    assert "Lethal Test" in names  # the chosen ascendancy's passive scales the skill's Poison
    for forbidden in ("Bow of Venom", "Old Venom", "Other Path", "Spell Venom", "Burning Band"):
        assert forbidden not in names, forbidden  # other weapon, retired gem, other ascendancy, spell-only support, unmet condition
    assert "shortfall" in res and len(res["concepts"]) < 10
    assert {c["skill"] for c in res["concepts"]} == {"Viper Strike"}
    venom = next(c for c in res["concepts"] if c.get("intervention", {}).get("name") == "Venom Craft")
    assert venom["family"] == "ailment" and venom["test"]["conditions"] == ["the enemy is affected by Poison"]
    assert any(e["text"] == "Perform a noxious stab that Poisons enemies." for e in venom["evidence"])
    assert venom["intervention"]["path_points"] == 1


def test_mining_hits_become_patch_concepts_and_failures_are_contained(tiny: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    ring_id = tiny.execute("SELECT id FROM uniques WHERE name = 'Venom Ring'").fetchone()[0]
    hit = {"id": "unique:Venom Ring|Venom Ring Base", "name": "Venom Ring", "kind": "unique", "change": "value_changed", "patterns": ["conditional"],
           "provenance": {"base_type": "Venom Ring Base"}, "evidence": [{"text": "30% increased Damage against Poisoned Enemies"}]}  # fmt: skip
    bow = {**hit, "id": "unique:Bow of Venom|Bow of Venom Base", "name": "Bow of Venom", "provenance": {"base_type": "Bow of Venom Base"},
           "evidence": [{"text": "100% increased Damage against Poisoned Enemies"}]}  # fmt: skip
    _no_mining(monkeypatch, hits=[bow, hit])
    res = dc.generate_concepts(tiny, ranked_rows=_ROW, class_name="Shadow", weapon_type="Dagger", main_skill="Viper Strike")
    assert res["sources"]["mining"] == "used"
    patch = [c for c in res["concepts"] if c["family"] == "patch_change"]
    assert [c["intervention"]["entity_key"] for c in patch] == [f"unique:{ring_id}"]  # the bow hit is still refused
    assert patch[0]["evidence"][-1]["change"] == "value_changed"

    _no_mining(monkeypatch, error=RuntimeError("scan broke"))
    res = dc.generate_concepts(tiny, ranked_rows=_ROW, class_name="Shadow", weapon_type="Dagger", main_skill="Viper Strike")
    assert res["sources"]["mining"].startswith("error: RuntimeError") and len(res["concepts"]) >= 2

    monkeypatch.setitem(sys.modules, "poe2_mcp.discovery_mining", None)
    res = dc.generate_concepts(tiny, ranked_rows=_ROW, class_name="Shadow", weapon_type="Dagger", main_skill="Viper Strike")
    assert res["sources"]["mining"] == "unavailable"


def test_limit_and_unlisted_main_skill(tiny: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_mining(monkeypatch)
    res = dc.generate_concepts(tiny, ranked_rows=[], class_name="Shadow", main_skill="Viper Strike", limit=2)
    assert len(res["concepts"]) == 2 and res["weapon_type"] == "Dagger"  # the gem's only weapon
    assert any("not in the ranked rows" in n for n in res["notes"])
    assert not any(e["kind"] == "measured" for e in res["concepts"][0]["evidence"])
