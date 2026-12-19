"""The Impale combo keeps the player's choices: the selected versions, the main skill and the weapon sets it really uses."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import db, impale, upgrades
from poe2_mcp.pob_client import PoB2Client

GUIDE = Path(__file__).parents[1] / "docs" / "guides" / "shadow-infiltrator-spectral-impale-dagger.guide.json"


def _group(name: str, weapon_set: int | None = None, active: int = 1) -> dict[str, Any]:
    return {"gems": [{"name": name}], "weapon_set": weapon_set, "effective_weapon_set": active}


def test_weapon_sets_follow_the_groups() -> None:
    sets = impale._weapon_sets(_group("Knives", 1), _group("Strike", 2), (None, None))
    assert [s["weapon_set"] for s in sets] == [1, 2]
    # A skill in both sets goes with its partner, so the combo needs no swap.
    assert [s["weapon_set"] for s in impale._weapon_sets(_group("Knives", 2), _group("Stab"), (None, None))] == [2, 2]
    # Neither is pinned: the set the build has out, not set 1 and 2 by default.
    assert [s["weapon_set"] for s in impale._weapon_sets(_group("Knives", active=2), _group("Stab", active=2), (None, None))] == [2, 2]
    assert [s["weapon_set"] for s in impale._weapon_sets(_group("Knives"), _group("Stab"), (None, 2))] == [2, 2]
    with pytest.raises(ValueError, match="socketed for weapon set 1 only"):
        impale._weapon_sets(_group("Knives", 1), _group("Strike", 2), (2, None))
    with pytest.raises(ValueError, match="set 3"):
        impale._weapon_sets(_group("Knives", 3), _group("Strike", 2), (None, None))


def test_versions_are_named_from_their_labels() -> None:
    assert impale.version_name("Ethereal Knives", "Stealth") == "Ethereal Knives (from Stealth)"
    assert impale.version_name("Ethereal Knives", "Standard") == "Ethereal Knives (standard)"
    assert impale.version_name("Blade Vortex", "Extraction") == "Blade Vortex (Extraction)"
    group = {"gems": [{"name": "Ethereal Knives", "stat_set_index": 2, "stat_set_label": "Stealth",
                       "available_stat_sets": [{"index": 1, "label": "Standard"}, {"index": 2, "label": "Stealth"}]}]}  # fmt: skip
    assert impale._stat_set(group, None, "Impaling") == (2, "Stealth")
    assert impale._stat_set(group, 1, "Impaling") == (1, "Standard")
    with pytest.raises(ValueError, match=r"1 \(Standard\), 2 \(Stealth\)"):
        impale._stat_set(group, 3, "Impaling")


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    code = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][2]["pob_code"]
    client.call("import_build", code_or_xml=code, build_id="sel")
    yield client
    client.close()


def _index(client: PoB2Client, build_id: str, name: str) -> int:
    return next(g["index"] for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g["gems"][0]["name"] == name)


@pytest.fixture
def vortex(pob: PoB2Client) -> Iterator[str]:
    """The published Infiltrator with Blade Vortex (Extraction) as the main skill, in weapon set 1 next to the knives."""
    pob.call("clone_build", source_build_id="sel", new_build_id="bv")
    stab = next(g["index"] for g in pob.call("get_stats", build_id="bv")["stats"]["skills"] if g["gems"][0]["name"] == "Dagger Stab" and g.get("weapon_set") == 1)
    pob.call("set_skill_group", build_id="bv", group_index=stab, gems=[{"name": "Blade Vortex", "level": 20, "stat_set_index": 1}], set_as_main=True, weapon_set=1)
    yield "bv"
    pob.call("delete_session", build_id="bv")


def test_selected_stat_sets_and_weapon_sets_are_reported(pob: PoB2Client) -> None:
    knives, strike = _index(pob, "sel", "Ethereal Knives"), _index(pob, "sel", "Viper Strike")
    out = impale.estimate_impale_combo(pob, "sel", knives, strike)
    assert out["impale_stat_set"] == {"index": 1, "label": "Standard"}
    assert [s["weapon_set"] for s in out["weapon_sets"]] == [1, 2]
    assert any("Swap from weapon set 1 to 2" in r for r in out["requirements"])
    assert [v["impale_stat_set"] for v in out["other_versions"]] == [2]
    copy = pob.call("clone_build", source_build_id="sel")["build_id"]
    try:
        pob.call("set_skill_group", build_id=copy, group_index=strike,
                 gems=[{"name": "Viper Strike", "level": 18}, {"name": "Arbiter's Reach"}],
                 set_as_main=True, weapon_set=2)
        # The support's Guard timer has no bearing on extraction.
        assert impale.estimate_impale_combo(pob, copy, knives, strike)["cases"]
    finally:
        pob.call("delete_session", build_id=copy)
    # Not a cold start: every case says how many Impales it needs on the target first.
    cases = out["cases"]
    assert cases["one_use"]["needs_impales_on_target"] < cases["whole_stack"]["needs_impales_on_target"] == out["max_impales"]
    assert "extracts nothing" in out["stack_setup"]["starts_with"] and out["stack_setup"]["uses_to_fill_stack"] is None
    assert out["guide_numbers"]["top_end_needs"] == f"{out['max_impales']} Impales already on the target"


def test_an_explicit_count_is_capped_and_flagged(pob: PoB2Client) -> None:
    knives, strike = _index(pob, "sel", "Ethereal Knives"), _index(pob, "sel", "Viper Strike")
    out = impale.estimate_impale_combo(pob, "sel", knives, strike, impales_extracted=500, compare_versions=False)
    asked = out["cases"]["as_asked"]
    assert asked["asked"] == 500 and asked["capped_to"] == out["max_impales"]
    assert asked["impales_extracted"] == out["max_impales"] and asked["needs_follow_up_hits"] is True
    assert asked["total"] == out["cases"]["whole_stack"]["total"]
    small = impale.estimate_impale_combo(pob, "sel", knives, strike, impales_extracted=1, compare_versions=False)["cases"]["as_asked"]
    assert "capped_to" not in small and "needs_follow_up_hits" not in small


def test_a_pinned_skill_is_not_moved_to_the_other_weapon_set(pob: PoB2Client) -> None:
    knives, strike = _index(pob, "sel", "Ethereal Knives"), _index(pob, "sel", "Viper Strike")
    with pytest.raises(ValueError, match="Viper Strike is socketed for weapon set 2 only"):
        impale.estimate_impale_combo(pob, "sel", knives, strike, extract_weapon_set=1)


def test_periodic_extraction_gets_no_combo_number(pob: PoB2Client, vortex: str) -> None:
    knives, main = _index(pob, vortex, "Ethereal Knives"), _index(pob, vortex, "Blade Vortex")
    out = impale.estimate_impale_combo(pob, vortex, knives, main)
    assert out["status"] == "no_supported_estimate"
    assert out["cases"] is None and out["guide_numbers"] is None and out["total_without_impales"] is None
    assert out["extract_version"] == "Blade Vortex (Extraction)" and out["impale_skill"] == "Ethereal Knives (standard)"
    assert any("own timer" in r for r in out["requirements"]) and any("How often" in u for u in out["unknowns"])
    assert "Not a combo" in out["per_extracting_hit"]["note"]
    assert all(v.get("guide_numbers") is None for v in out["other_versions"])


def test_main_blade_vortex_is_not_swapped_for_another_extractor(pob: PoB2Client, vortex: str) -> None:
    combo = upgrades.find_impale_combo(pob, vortex)
    assert combo is not None and combo["available"] is False
    assert combo["main_skill"] == "Blade Vortex" and "own timer" in combo["reason"]
    assert "args" not in combo and "extract_skill" not in combo
    for alt in combo["alternatives"]:
        assert alt["extract_skill"] != "Blade Vortex" and "named alternative" in alt["note"]


def test_main_extractor_stays_the_primary_pair(pob: PoB2Client) -> None:
    combo = upgrades.find_impale_combo(pob, "sel")
    assert combo is not None and combo["available"] is True
    assert combo["main_skill"] == combo["extract_skill"] == "Viper Strike"
    assert combo["args"]["impale_stat_set"] == 1 and combo["args"]["extract_weapon_set"] == 2
    assert all(alt["extract_skill"] != "Viper Strike" or alt["args"] != combo["args"] for alt in combo["alternatives"])


def test_no_impale_source_marks_the_main_skill(pob: PoB2Client, vortex: str) -> None:
    pob.call("clone_build", source_build_id=vortex, new_build_id="bv-bare")
    try:
        groups = pob.call("get_stats", build_id="bv-bare")["stats"]["skills"]
        for g in groups:
            if g["gems"] and g["gems"][0]["name"] in ("Ethereal Knives", "Whirling Blades"):
                pob.call("set_skill_group", build_id="bv-bare", group_index=g["index"], gems=[{"name": g["gems"][0]["name"], "enabled": False}], set_as_main=False)
        combo = upgrades.find_impale_combo(pob, "bv-bare")
        assert combo is not None and combo["available"] is False
        assert "Nothing in the build inflicts Impale" in combo["reason"] and "Blade Vortex" in combo["reason"]
    finally:
        pob.call("delete_session", build_id="bv-bare")


def test_upgrades_keep_pob_damage_when_the_combo_is_unavailable(pob: PoB2Client, vortex: str) -> None:
    conn = db.connect_db()
    try:
        found = upgrades.find_upgrades(pob, conn, vortex, areas=())
    finally:
        conn.close()
    assert found["damage_is"].startswith("PoB2 damage of Blade Vortex. Impale is not included:")
    assert "Impale" in found["damage_not_counted"]
    report = found["impale_combo"]
    assert report["available"] is False and report["main_skill"] == "Blade Vortex" and "args" not in report
