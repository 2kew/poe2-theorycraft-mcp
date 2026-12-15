"""Tests for live PoB2 optimizers, discrete combat simulator, mechanics ledger, and guides."""

from __future__ import annotations

from pathlib import Path

import pytest

from poe2_mcp import combat_sim, db, guides, ledger, optimizer
from poe2_mcp.pob_client import PoB2Client


@pytest.fixture(scope="module")
def pob_client():
    c = PoB2Client()
    yield c
    c.close()


def test_unknown_objectives_fail_before_simulation() -> None:
    with pytest.raises(ValueError, match="poison_dps"):
        optimizer.optimize_supports(None, None, "unused", objective="poison")
    with pytest.raises(ValueError, match="max_hit"):
        optimizer.optimize_passives(None, None, "unused", objective="maxhit")
    with pytest.raises(ValueError, match="balanced"):
        optimizer.rank_uniques_for_slot(None, None, "unused", "Helmet", objective="balnced")


def test_live_optimizers(pob_client: PoB2Client) -> None:
    b = pob_client.call("create_build", class_name="Deadeye", level=90, name="OptTest")
    bid = b["build_id"]
    bow_raw = """Rarity: Rare
Test Bow
Heavy Bow
Adds 70 to 130 Physical Damage
+25% increased Attack Speed"""
    pob_client.call("equip_item", build_id=bid, raw_text=bow_raw, slot_name="Weapon 1")
    pob_client.call(
        "set_skill_group",
        build_id=bid,
        group_index=1,
        gems=[{"name": "Lightning Arrow", "level": 20}],
        set_as_main=True,
    )

    with db.connect_db() as conn:
        sup = optimizer.optimize_supports(pob_client, conn, bid, group_index=1, top_n=5, max_candidates=40, fill_slots=2)
        assert len(sup["top_supports"]) > 0
        assert sup["top_supports"][0]["delta_combined_dps"] > 0
        assert sup["recommended_added_links"] is not None
        assert len(sup["recommended_added_links"]) >= 1

        pas = optimizer.optimize_passives(pob_client, conn, bid, max_distance=7, top_n=8, max_candidates=20)
        assert len(pas["top_nodes"]) > 0
        assert any(n["delta_combined_dps"] > 0 for n in pas["top_nodes"])

        uniq = optimizer.rank_uniques_for_slot(
            pob_client, conn, bid, slot_name="Weapon 1", synergy_query="Lightning Arrow", top_n=5, max_candidates=12
        )
        assert len(uniq["top_uniques"]) > 0
        assert uniq["top_uniques"][0]["delta_combined_dps"] > 0


def test_combat_loop_simulator_regimes() -> None:
    # 1. Sustainable trigger loop
    sustained = combat_sim.simulate_combat_loop(
        duration_s=10.0,
        primary_skill={"name": "LA", "casts_per_sec": 3.0, "hits_per_cast": 2, "crit_chance": 0.4, "mana_cost": 25, "base_hit_damage": 1500},
        triggers=[{"name": "Cast on Crit", "trigger_on": "crit", "energy_per_event": 35, "energy_threshold": 100, "icd_ms": 150, "mana_cost": 40, "base_hit_damage": 5000, "hits_per_proc": 1}],
        resources={"max_mana": 1000, "mana_regen_per_sec": 130, "mana_on_hit": 4},
    )
    assert sustained["bottleneck_diagnosis"] == "Sustainable loop"
    assert sustained["triggers"][0]["procs"] >= 5
    assert sustained["damage"]["effective_dps"] > sustained["damage"]["baseline_primary_dps"]

    # 2. Mana-starved loop
    starved = combat_sim.simulate_combat_loop(
        duration_s=10.0,
        primary_skill={"name": "Spam", "casts_per_sec": 5.0, "hits_per_cast": 1, "crit_chance": 0.5, "mana_cost": 80, "base_hit_damage": 1000},
        resources={"max_mana": 200, "mana_regen_per_sec": 10},
    )
    assert starved["bottleneck_diagnosis"] == "Mana starved"
    assert starved["primary_skill"]["oom_skips"] > 0
    assert starved["resources"]["time_to_oom_s"] is not None

    # 3. ICD-capped loop
    icd_capped = combat_sim.simulate_combat_loop(
        duration_s=10.0,
        primary_skill={"name": "FastHit", "casts_per_sec": 10.0, "hits_per_cast": 5, "crit_chance": 0.9, "mana_cost": 5, "base_hit_damage": 500},
        triggers=[{"name": "SlowICD", "trigger_on": "crit", "energy_per_event": 100, "energy_threshold": 100, "icd_ms": 2000, "mana_cost": 10, "base_hit_damage": 5000}],
        resources={"max_mana": 2000, "mana_regen_per_sec": 200},
    )
    assert icd_capped["bottleneck_diagnosis"] == "ICD capped"
    assert icd_capped["triggers"][0]["icd_blocked_ticks"] > icd_capped["triggers"][0]["procs"]


def test_ledger_and_guide_writer(tmp_path: Path) -> None:
    entries = ledger.query_ledger("spirit")
    assert len(entries) >= 1

    tmp_ledger = tmp_path / "ledger.json"
    res = ledger.record_finding(
        title="Test ICD Finding",
        category="triggers",
        status="verified_ingame",
        details="Confirmed 150ms ICD in hideout.",
        mechanics_tags=["icd", "meta_energy"],
        ledger_path=tmp_ledger,
    )
    assert res["action"] == "created"
    found = ledger.query_ledger("150ms", ledger_path=tmp_ledger)
    assert len(found) == 1
    assert found[0]["status"] == "verified_ingame"

    guide_res = guides.save_build_guide(
        slug="test-deadeye",
        title="Test Deadeye Guide",
        markdown_content="## Overview\nOp bow guide.",
        stages_pob_codes={"Endgame": "DUMMY_CODE_123"},
        guides_dir=tmp_path,
    )
    p = Path(guide_res["guide_path"])
    assert p.exists()
    content = p.read_text(encoding="utf-8")
    assert "DUMMY_CODE_123" in content
    assert "# Test Deadeye Guide" in content
