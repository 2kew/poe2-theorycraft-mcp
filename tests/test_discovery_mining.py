"""Offline unusual-modifier mining: patterns, snapshots, change detection, fallback and the build hook."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from poe2_mcp import discovery_mining as dm


# ---------------------------------------------------------------------------
# Fixtures: a tiny index and fake vendor PoB2 tables
# ---------------------------------------------------------------------------


def _mod(mod_id: str, text: str, *, group: str = "", level: int = 1, side: str = "prefix", tags=()):
    return SimpleNamespace(id=mod_id, group=group or mod_id, level=level, text=text, side=side, tags=frozenset(tags))


def _vendor(extra_affix: bool = False, rune_text: str = "+10 to Armour"):
    item = {
        "LifeT1": _mod("LifeT1", "+(10-19) to maximum Life", group="IncreasedLife", level=1),
        "LifeT2": _mod("LifeT2", "+(20-29) to maximum Life", group="IncreasedLife", level=20),
        "Overkill": _mod("Overkill", "Deal 30% of Overkill damage to enemies within 2 metres", side="suffix"),
        "ManaCost": _mod("ManaCost", "12% of Skill Mana Costs Converted to Life Costs", side="suffix"),
    }
    if extra_affix:
        item["Echo"] = _mod("Echo", "Spells Echo an additional time", side="suffix")
    return SimpleNamespace(
        tables={"Item": item, "Jewel": {}},
        runes={
            "armour": [_mod("Iron Rune (armour)", rune_text), _mod("Iron Rune (armour, Bonded)", "Bonded: Minions take 10% of damage instead of you")],
            "caster": [_mod("Iron Rune (caster)", rune_text)],
        },
    )


GEMS = [
    ("Metadata/Gem/Fireball", "Fireball", "Spell", "craftable", "Launches a ball of fire.", "base_skill_show_average_damage_instead_of_dps = 1"),
    (
        "Metadata/Gem/Bloodletting",
        "Bloodletting",
        "Support",
        "craftable",
        "Supported Skills cost Life instead of Mana. Supported Skills also Gain a portion of their Life cost as extra Physical damage.",
        "base_skill_cost_life_instead_of_mana_% = 100",
    ),
    ("Metadata/Gem/OldThing", "Old Thing", "Spell", "retired_or_unavailable", "Reflects all damage.", ""),
]
PASSIVES = [
    (1, "Zealot's Oath", "Keystone", "", "passive_keystone_zealots_oath", "Excess Life Recovery from Regeneration is applied to Energy Shield\nEnergy Shield does not Recharge"),
    (2, "Toughness", "Notable", "", "toughness", "10% increased maximum Life"),
    (3, "Start", "ClassStart", "", "", "+5 to all Attributes"),
    (4, "Blood Price", "Notable", "Witch", "blood_price", "Lose 2 Life per Power Charge consumed"),
]
UNIQUES = [
    ("Bramblejack", "Plate", "Body Armour", "Body Armour", "250% of Melee Physical Damage taken reflected to Attacker"),
    ("Plain Boots", "Boots", "Boots", "Boots", "20% increased Movement Speed"),
]
RUNES = [("Iron Rune", "armour", "Rune", "+10 to Armour"), ("Iron Rune", "caster", "Rune", "+10 to Armour")]


def _make_index(path: Path | str, *, gems=GEMS, passives=PASSIVES, uniques=UNIQUES, runes=RUNES, built_at="2026-01-01") -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE gems (id TEXT PRIMARY KEY, name TEXT, gem_type TEXT, availability TEXT, description TEXT, stats_text TEXT);
        CREATE TABLE passives (id INTEGER PRIMARY KEY, name TEXT, node_type TEXT, ascendancy TEXT, game_id TEXT, stats_text TEXT);
        CREATE TABLE uniques (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, base_type TEXT, item_class TEXT, slot TEXT, mods_text TEXT);
        CREATE TABLE runes (name TEXT, item_type TEXT, rune_type TEXT, mods_text TEXT, PRIMARY KEY (name, item_type));
        """
    )
    conn.executemany("INSERT INTO meta VALUES (?, ?)", [("built_at", built_at), ("pob2_commit", "abc1234")])
    conn.executemany("INSERT INTO gems VALUES (?, ?, ?, ?, ?, ?)", gems)
    conn.executemany("INSERT INTO passives VALUES (?, ?, ?, ?, ?, ?)", passives)
    conn.executemany("INSERT INTO uniques (name, base_type, item_class, slot, mods_text) VALUES (?, ?, ?, ?, ?)", uniques)
    conn.executemany("INSERT INTO runes VALUES (?, ?, ?, ?)", runes)
    conn.commit()
    return conn


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    dm.clear_cache()
    monkeypatch.setattr(dm, "_VENDOR_LOADER", lambda: _vendor())
    yield
    dm.clear_cache()


def _scan(conn, prev=None, vendor=None, when="2026-01-01T00:00:00"):
    return dm.run_discovery_scan(
        conn,
        previous_db=prev,
        vendor_loader=(lambda: vendor) if vendor is not None else None,
        now=datetime.fromisoformat(when).replace(tzinfo=timezone.utc),
    )


# ---------------------------------------------------------------------------
# Pattern coverage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "pattern"),
    [
        ("Ignite deals Chaos Damage instead of Fire Damage", "instead_of"),
        ("Banners also grant 2% of Life Regenerated per second", "also_applies"),
        ("Increases and Reductions to Minion Damage also apply to you", "modifiers_apply"),
        ("Your Spells count as Attacks", "counts_as"),
        ("Whenever you Dodge Roll, gain a Frenzy Charge", "whenever"),
        ("Every 10 seconds, gain a random Shrine buff", "whenever"),
        ("Trigger Chaotic Surge when you Consume a Charge", "triggers"),
        ("Gain 20% of Physical Damage as extra Fire Damage", "gain_as_extra"),
        ("Skill Mana Costs Converted to Life Costs", "conversion"),
        ("250% of Melee Physical Damage taken reflected to Attacker", "reflect"),
        ("Consumes a Power Charge on use", "consume"),
        ("Excess Life Recovery added as Guard", "excess"),
        ("Deal 30% of Overkill damage to nearby enemies", "excess"),
        ("5% increased Damage per Frenzy Charge", "per_x"),
        ("10% more Damage for each Elemental Ailment", "per_x"),
        ("You cannot be Stunned", "cannot"),
        ("Energy Shield does not Recharge", "negated"),
        ("Your speed is unaffected by Slows", "negated"),
        ("All Damage taken from Hits Contributes to Magnitude of Chill inflicted on you", "damage_contributes"),
        ("Damage with Hits is Lucky", "lucky"),
        ("Spells Echo an additional time", "repeat"),
        ("Gain Critical Hit Chance equal to 10% of excess chance to Hit", "equal_to"),
        ("Damage is taken from Mana before Life", "resource_redirect"),
        ("You have no Life Regeneration", "drawback"),
        ("Effect of Shrine buffs is doubled", "doubled"),
    ],
)
def test_each_unusual_phrase_is_found_with_its_line_as_evidence(line: str, pattern: str) -> None:
    evidence, _tags = dm.analyse_lines([line])
    assert pattern in evidence, (line, sorted(evidence))
    assert evidence[pattern] == [line]


def test_ordinary_lines_and_display_stats_are_not_unusual() -> None:
    evidence, tags = dm.analyse_lines(
        ["Regenerate 2 Life per second", "+(20-29) to maximum Life", "10% increased Cast Speed"],
        ["base_skill_show_average_damage_instead_of_dps = 1", "crossbow_uses_manual_cooldown_each_time = 1"],
    )
    assert evidence == {}
    assert "life" in tags and "regeneration" in tags


def test_stat_ids_count_only_when_no_worded_line_shows_the_pattern() -> None:
    evidence, _ = dm.analyse_lines(["Cost Life instead of Mana"], ["base_skill_cost_life_instead_of_mana_% = 100"])
    assert evidence["instead_of"] == ["Cost Life instead of Mana"]
    evidence, _ = dm.analyse_lines([], ["all_damage_%_to_gain_as_chaos = 20", "never_ignite = 1"])
    assert evidence == {"gain_as_extra": ["[stat] all_damage_%_to_gain_as_chaos = 20"]}


# ---------------------------------------------------------------------------
# Build-time scan, first run and change detection
# ---------------------------------------------------------------------------


def test_first_scan_is_a_baseline_and_covers_every_kind(tmp_path: Path) -> None:
    conn = _make_index(tmp_path / "a.db")
    summary = _scan(conn)
    assert summary["status"] == "ok" and summary["previous"]["source"] == "none"
    assert summary["counts"]["changes"] == {"baseline": summary["counts"]["changes"]["baseline"]}
    assert set(summary["counts"]["entities_by_kind"]) == {"gem", "support", "passive", "unique", "affix", "rune"}

    result = dm.scan_modifiers(conn, limit=50)
    assert result["source"] == "snapshot" and "error" not in result
    ids = {h["id"] for h in result["hits"]}
    # Retired gems, class starts and plain modifiers are not listed; stable ids by kind.
    assert "gem:Metadata/Gem/OldThing" not in ids
    assert "passive:passive_keystone_zealots_oath" in ids
    assert "support:Metadata/Gem/Bloodletting" in ids
    assert "unique:Bramblejack|Plate" in ids
    assert "affix:Item:Overkill" in ids and "affix:Item:IncreasedLife" not in ids
    assert "rune:Iron Rune" in ids  # from the vendor table, with its Bonded line
    assert "gem:Metadata/Gem/Fireball" not in ids  # its only match is a display flag
    hit = next(h for h in result["hits"] if h["id"] == "unique:Bramblejack|Plate")
    for key in ("id", "name", "kind", "text", "patterns", "tags", "change", "evidence", "categories", "provenance"):
        assert key in hit
    assert hit["patterns"] == ["reflect"] and hit["change"] == "baseline"
    assert hit["evidence"] == [{"pattern": "reflect", "category": "reflect", "text": UNIQUES[0][4]}]
    assert "physical" in hit["tags"]
    assert hit["provenance"]["source"] == "index:uniques"
    affix = next(h for h in result["hits"] if h["id"] == "affix:Item:Overkill")
    assert affix["provenance"]["source"] == "pob2:Data/ModItem.lua"
    assert dm.scan_modifiers(conn, changed_only=True)["hits"] == []
    assert result["coverage"]["unavailable"] == {}
    conn.close()


def test_second_build_marks_new_changed_value_changed_and_removed(tmp_path: Path) -> None:
    old_path = tmp_path / "old.db"
    old = _make_index(old_path)
    _scan(old, vendor=_vendor())
    old.close()

    gems = GEMS + [("Metadata/Gem/Plain", "Plain Strike", "Attack", "craftable", "Strikes with Glorbstorm force.", "")]
    passives = [p if p[0] != 2 else (2, "Toughness", "Notable", "", "toughness", "15% increased maximum Life") for p in PASSIVES]
    uniques = [UNIQUES[0], ("Plain Boots", "Boots", "Boots", "Boots", "Cannot be Slowed below base speed")]
    new = _make_index(tmp_path / "new.db", gems=gems, passives=passives, uniques=uniques, built_at="2026-02-01")
    summary = _scan(new, prev=old_path, vendor=_vendor(extra_affix=True, rune_text="+12 to Armour"), when="2026-02-01T00:00:00")
    assert summary["previous"]["source"] == "snapshot"
    assert set(summary["compared_kinds"]) == {"gem", "support", "passive", "unique", "affix", "rune"}

    changed = dm.scan_modifiers(new, changed_only=True, limit=50)
    states = {h["id"]: h["change"] for h in changed["hits"]}
    assert states == {
        "gem:Metadata/Gem/Plain": "new",  # an ordinary new mechanic is reported even with no pattern
        "affix:Item:Echo": "new",
        "unique:Plain Boots|Boots": "changed",
        "passive:toughness": "values_changed",
        "rune:Iron Rune": "values_changed",
    }
    assert [h["change"] for h in changed["hits"]][:2] == ["new", "new"]
    plain = next(h for h in changed["hits"] if h["id"] == "gem:Metadata/Gem/Plain")
    assert plain["patterns"] == [] and "glorbstorm" in plain["new_terms"]
    assert "glorbstorm" in changed["new_terms"]
    assert plain["first_seen"].startswith("2026-02-01")
    kept = dm.scan_modifiers(new, "reflect", kind="unique")["hits"][0]
    assert kept["change"] == "unchanged" and kept["first_seen"].startswith("2026-01-01")

    # A third build without the new gem reports it as removed, keeping its last text.
    new.close()
    third = _make_index(tmp_path / "third.db", passives=passives, uniques=uniques, built_at="2026-03-01")
    _scan(third, prev=tmp_path / "new.db", vendor=_vendor(extra_affix=True, rune_text="+12 to Armour"))
    gone = dm.scan_modifiers(third, changed_only=True, kind="gem")["hits"]
    assert [(h["id"], h["change"], h["text"]) for h in gone] == [
        ("gem:Metadata/Gem/Plain", "removed", "Strikes with Glorbstorm force.")
    ]
    assert dm.scan_modifiers(third, "glorbstorm")["hits"] == []  # removed entities only show as changes
    third.close()


def test_legacy_index_without_a_scan_compares_its_tables_but_not_new_sources(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy.db"
    _make_index(legacy).close()
    gems = GEMS + [("Metadata/Gem/Fresh", "Fresh Bolt", "Spell", "craftable", "Consumes a Shock to fire twice.", "")]
    new = _make_index(tmp_path / "new.db", gems=gems)
    summary = _scan(new, prev=legacy, vendor=_vendor())
    assert summary["previous"]["source"] == "tables"
    # Affixes were never in the index and runes now come from the vendor table: baseline, not new.
    assert "affix" not in summary["compared_kinds"] and "rune" not in summary["compared_kinds"]
    states = {h["id"]: h["change"] for h in dm.scan_modifiers(new, changed_only=True, limit=50)["hits"]}
    assert states == {"gem:Metadata/Gem/Fresh": "new"}
    new.close()


def test_unreadable_previous_index_never_flags_everything_new(tmp_path: Path) -> None:
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"this is not a database at all" * 20)
    conn = _make_index(tmp_path / "a.db")
    summary = _scan(conn, prev=bad)
    assert set(summary["counts"]["changes"]) == {"baseline"}
    assert "error" in summary["previous"] and str(tmp_path) not in json.dumps(summary)
    conn.close()


def test_failed_vendor_load_keeps_index_kinds_and_carries_the_last_affixes(tmp_path: Path) -> None:
    old_path = tmp_path / "old.db"
    old = _make_index(old_path)
    _scan(old, vendor=_vendor())
    old.close()

    def broken():
        raise FileNotFoundError(r"C:\Users\someone\vendor\pob2\src\Data\ModItem.lua missing")

    new = _make_index(tmp_path / "new.db")
    summary = dm.run_discovery_scan(new, previous_db=old_path, vendor_loader=broken)
    assert summary["status"] == "ok"
    assert "<path>" in summary["unavailable"]["affix"] and "someone" not in summary["unavailable"]["affix"]
    result = dm.scan_modifiers(new, limit=100)
    assert result["coverage"]["kind_sources"]["rune"] == "index"  # runes fall back to the index table
    carried = [h for h in result["hits"] if h["kind"] == "affix"]
    assert carried and {h["change"] for h in carried} == {"carried"}
    assert not [h for h in dm.scan_modifiers(new, changed_only=True, limit=100)["hits"] if h["kind"] == "affix"]
    new.close()

    # The next good build still compares affixes with the carried snapshot.
    later = _make_index(tmp_path / "later.db")
    later_summary = _scan(later, prev=tmp_path / "new.db", vendor=_vendor(extra_affix=True))
    assert "affix" in later_summary["compared_kinds"]
    assert {h["id"] for h in dm.scan_modifiers(later, changed_only=True, kind="affix")["hits"]} == {"affix:Item:Echo"}
    later.close()


def test_a_failed_scan_rolls_back_and_the_safe_wrapper_reports_it(tmp_path: Path, monkeypatch) -> None:
    conn = _make_index(tmp_path / "a.db")

    def boom(_e):
        raise RuntimeError(r"disk trouble at C:\Users\someone\data\poe2.db")

    monkeypatch.setattr(dm, "_row_values", boom)
    result = dm.run_discovery_scan_safe(conn, previous_db=None)
    assert result["status"] == "failed" and "someone" not in result["error"]
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not tables & {"discovery_entities", "discovery_meta"}
    assert conn.execute("SELECT count(*) FROM gems").fetchone()[0] == len(GEMS)

    empty = sqlite3.connect(":memory:")
    assert dm.run_discovery_scan_safe(empty)["status"] == "failed"
    conn.close()


# ---------------------------------------------------------------------------
# Query API and the read-only fallback
# ---------------------------------------------------------------------------


def test_fallback_mines_an_existing_index_read_only(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    _make_index(path).close()
    before = path.read_bytes()
    ro = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    result = dm.scan_modifiers(ro, "instead of", limit=10)
    assert result["source"] == "live_fallback" and "error" not in result
    assert {h["id"] for h in result["hits"]} >= {"support:Metadata/Gem/Bloodletting", "rune:Iron Rune"}
    assert all(h["change"] == "unknown" for h in result["hits"])
    blood = next(h for h in result["hits"] if h["id"] == "support:Metadata/Gem/Bloodletting")
    assert blood["evidence"][0]["text"] == "Supported Skills cost Life instead of Mana."
    assert dm.scan_modifiers(ro, "gain extra")["hits"][0]["evidence"][0]["pattern"] == "gain_as_extra"
    changed = dm.scan_modifiers(ro, changed_only=True)
    assert changed["hits"] == [] and any("changed_only" in n for n in changed["notes"])
    ro.close()
    assert path.read_bytes() == before


def test_fallback_is_cached_per_index_build(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "legacy.db"
    conn = _make_index(path)
    calls = []
    monkeypatch.setattr(dm, "_VENDOR_LOADER", lambda: calls.append(1) or _vendor())
    dm.scan_modifiers(conn)
    dm.scan_modifiers(conn, "reflect")
    assert len(calls) == 1
    conn.execute("UPDATE meta SET value = '2026-05-05' WHERE key = 'built_at'")
    conn.commit()
    dm.scan_modifiers(conn)
    assert len(calls) == 2
    conn.close()


def test_filters_limits_and_bad_arguments(tmp_path: Path) -> None:
    conn = _make_index(tmp_path / "a.db")
    _scan(conn)
    keystones = dm.scan_modifiers(conn, kind="keystone")
    assert [h["name"] for h in keystones["hits"]] == ["Zealot's Oath"]
    assert {h["kind"] for h in dm.scan_modifiers(conn, kind="supports")["hits"]} == {"support"}
    assert dm.scan_modifiers(conn, "excess energy")["hits"][0]["id"] == "passive:passive_keystone_zealots_oath"
    assert dm.scan_modifiers(conn, "excess nothingmatches")["hits"] == []
    assert dm.scan_modifiers(conn, "per_x")["total_matches"] >= 1
    assert len(dm.scan_modifiers(conn, limit=0)["hits"]) == 1
    assert dm.scan_modifiers(conn, limit="lots")["limit"] == 20
    assert dm.scan_modifiers(conn, limit=10**6)["limit"] == dm.MAX_LIMIT
    bad = dm.scan_modifiers(conn, kind="weapon")
    assert bad["hits"] == [] and "error" in bad and "affix" in bad["valid_kinds"]
    long_query = dm.scan_modifiers(conn, "x" * 5000)
    assert len(long_query["query"]) == 200 and long_query["hits"] == []
    counts = dm.scan_modifiers(conn)["counts"]
    assert counts["entities_by_kind"]["passive"] == 3 and counts["unusual_by_kind"]["unique"] == 1
    conn.close()


def test_a_broken_index_returns_an_error_not_an_exception() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE discovery_meta (key TEXT, value TEXT)")
    conn.execute("INSERT INTO discovery_meta VALUES ('scan_version', ?)", (dm.SCAN_VERSION,))
    conn.execute("CREATE TABLE discovery_entities (id TEXT)")  # wrong columns
    result = dm.scan_modifiers(conn)
    assert result["hits"] == [] and "error" in result


# ---------------------------------------------------------------------------
# build_index hook (no PoB2, no live data)
# ---------------------------------------------------------------------------


def test_build_index_scans_the_staging_database_before_install(tmp_path: Path, monkeypatch) -> None:
    import scripts.build_index as bi

    dump = tmp_path / "dump.json"
    dump.write_text("{}", encoding="utf-8")
    target = tmp_path / "idx.db"
    gem_sets = iter([GEMS, GEMS + [("Metadata/Gem/Late", "Late Arrival", "Spell", "craftable", "Arrives late.", "")]])

    def fake_populate(conn, _dump, **_kw):
        rows = next(gem_sets)
        tmp = _make_index(":memory:", gems=rows)
        for line in tmp.iterdump():
            if line not in ("BEGIN TRANSACTION;", "COMMIT;"):
                conn.execute(line)
        conn.commit()
        tmp.close()

    monkeypatch.setattr(bi, "populate_from_dump", fake_populate)
    monkeypatch.setattr(bi, "build_interaction_graph", lambda conn: (0, 0))
    monkeypatch.setattr(bi, "get_patch_info", lambda conn: {"counts": {}})
    monkeypatch.setattr(bi, "_get_pob2_commit", lambda: "test")
    kwargs = dict(use_existing_dump=True, db_path=target, dump_path=dump, min_counts={}, use_datamine_overlay=False)

    first = bi.build_index(**kwargs)
    assert first["discovery"]["status"] == "ok" and first["discovery"]["previous"]["source"] == "none"
    second = bi.build_index(**kwargs)
    assert second["install_mode"] == "online_backup"
    assert second["discovery"]["previous"]["source"] == "snapshot"
    with sqlite3.connect(str(target)) as conn:
        hits = dm.scan_modifiers(conn, changed_only=True)["hits"]
    assert [(h["id"], h["change"]) for h in hits] == [("gem:Metadata/Gem/Late", "new")]

    # A failing scan is reported and the index still installs.
    gem_sets = iter([GEMS])
    monkeypatch.setattr(dm, "run_discovery_scan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("nope")))
    third = bi.build_index(**kwargs)
    assert third["discovery"] == {"status": "failed", "error": "RuntimeError: nope"}
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
