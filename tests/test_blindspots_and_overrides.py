"""Tests for PoB2 blind-spot auditing, custom mods, hypothesis sandbox, and executable ledger overrides."""

from __future__ import annotations

from pathlib import Path

import pytest

from poe2_mcp import db, ledger, mechanic_sandbox
from poe2_mcp.pob_client import PoB2Client


def _setup_assassin_poison_build(client: PoB2Client, conn, allocate_lethal_venom: bool = True) -> str:
    bid = client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=90, name="SandboxAssassin")["build_id"]
    if allocate_lethal_venom:
        nid = db.resolve_passive_ids(conn, ["Lethal Venom"])[0]
        client.call("modify_passives", build_id=bid, alloc_ids=[nid])

    client.call(
        "equip_item",
        build_id=bid,
        slot_name="Weapon 1",
        raw_text=(
            "Rarity: Rare\n"
            "Quantum Test Bow\n"
            "Gemini Bow\n"
            "Adds 80 to 160 Physical Damage\n"
            "150% increased Physical Damage\n"
            "+20% increased Attack Speed\n"
            "Poisons inflicted have 33% chance to fracture into Quantum Hamsters"
        ),
    )
    client.call(
        "set_skill_group",
        build_id=bid,
        group_index=1,
        label="Poisonburst Arrow",
        gems=[{"name": "Poisonburst Arrow", "level": 20}, {"name": "Poison I", "level": 1}],
        set_as_main=True,
    )
    return bid


def test_audit_unparsed_mods_detects_lethal_venom_and_item_blindspots() -> None:
    client = PoB2Client()
    conn = db.connect_db()
    try:
        bid = _setup_assassin_poison_build(client, conn, allocate_lethal_venom=True)
        audit = mechanic_sandbox.audit_unparsed_mods(client, bid)

        assert audit["pob2_reliability"] == "major_blind_spots"
        assert audit["summary"]["passive_blind_spots"] >= 1
        assert audit["summary"]["item_blind_spots"] >= 1

        passive_lines = [p["line"] for p in audit["passives"] if p["node_name"] == "Lethal Venom"]
        assert passive_lines, f"Expected Lethal Venom passive blind spots, got {audit['passives']}"
        assert any("Necrotic Poison" in ln for ln in passive_lines)

        matched_ids = {e["id"] for e in audit["matched_ledger_entries"]}
        assert "assassin-lethal-venom-necrotic-poison" in matched_ids

        item_lines = [it for it in audit["items"] if "Quantum Hamsters" in it["line"]]
        assert len(item_lines) == 1
        assert item_lines[0]["status"] == "unparsed"
        assert item_lines[0]["is_covered"] is False

        assert any("Quantum Test Bow" in exp["title"] or "Gemini Bow" in exp["title"] for exp in audit["suggested_experiments"])
    finally:
        conn.close()
        client.close()


def test_set_custom_mods_live_pob_and_xml_roundtrip() -> None:
    client = PoB2Client()
    conn = db.connect_db()
    try:
        bid = _setup_assassin_poison_build(client, conn, allocate_lethal_venom=False)
        base_stats = client.call("get_stats", build_id=bid)["stats"]
        base_poison = float(base_stats["offense"]["poison_dps"])
        assert base_poison > 0

        res = client.call(
            "set_custom_mods",
            build_id=bid,
            mods=["50% increased Magnitude of Poison you inflict", "Nonexistent Foobar Widget +99"],
            group_title="poe2-tc: TestMods",
            mode="replace",
            enabled=True,
        )
        assert "50% increased Magnitude of Poison you inflict" in res["parsed_lines"]
        assert any(u["line"] == "Nonexistent Foobar Widget +99" for u in res["unparsed_lines"])
        boosted_poison = float(res["stats"]["offense"]["poison_dps"])
        assert boosted_poison > base_poison * 1.45

        # Export -> re-import should preserve the CustomModifierBlock effect and audit visibility
        exp = client.call("export_build", build_id=bid)
        imp = client.call("import_build", code_or_xml=exp["pob_code"], name="ReimportedCustomMods")
        reimp_poison = float(imp["stats"]["offense"]["poison_dps"])
        assert abs(reimp_poison - boosted_poison) < 1.0

        re_audit = mechanic_sandbox.audit_unparsed_mods(client, imp["build_id"])
        blk_titles = [b["title"] for b in re_audit["custom_mod_blocks"]]
        assert "poe2-tc: TestMods" in blk_titles

        # Clear custom mod block and verify stats revert cleanly
        cleared = client.call(
            "set_custom_mods",
            build_id=bid,
            mods=[],
            group_title="poe2-tc: TestMods",
            mode="clear",
        )
        cleared_poison = float(cleared["stats"]["offense"]["poison_dps"])
        assert abs(cleared_poison - base_poison) < 0.05
    finally:
        conn.close()
        client.close()


def test_mechanic_hypothesis_sandbox_models() -> None:
    client = PoB2Client()
    conn = db.connect_db()
    try:
        bid = _setup_assassin_poison_build(client, conn, allocate_lethal_venom=True)

        dot_res = mechanic_sandbox.simulate_mechanic_hypothesis(
            client,
            build_id=bid,
            model="delayed_reinflict_dot",
            params={"reinflict_chance": 0.5, "reinflict_duration_s": 16.0, "non_necrotic_duration_s": 1.4, "optimistic_snapshot_mult": 1.8},
            label="Lethal Venom Hypothesis",
            duration_s=20.0,
        )
        assert dot_res["provenance"] == "hypothesis_unverified"
        p_dot = dot_res["projections"]
        assert p_dot["pob2_floor_dps"] <= p_dot["conservative_dps"] <= p_dot["expected_dps"] <= p_dot["optimistic_dps"]
        assert p_dot["expected_dps"] > p_dot["pob2_floor_dps"]
        assert len(dot_res["ramp_checkpoints"]) >= 4
        assert "verification_experiment" in dot_res

        ov_res = mechanic_sandbox.simulate_mechanic_hypothesis(
            client,
            build_id=bid,
            model="multi_hit_overlap",
            params={"min_overlaps": 1.0, "expected_overlaps": 2.5, "max_overlaps": 4.0, "applies_to": "hits"},
        )
        p_ov = ov_res["projections"]
        assert p_ov["pob2_floor_dps"] <= p_ov["conservative_dps"] <= p_ov["expected_dps"] <= p_ov["optimistic_dps"]

        trig_res = mechanic_sandbox.simulate_mechanic_hypothesis(
            client,
            build_id=bid,
            model="trigger_chain_loop",
            params={"trigger_name": "Cast on Critical Nova", "trigger_on": "hit", "energy_per_event": 35.0, "icd_ms": 150.0},
            duration_s=12.0,
        )
        p_trig = trig_res["projections"]
        assert p_trig["conservative_dps"] <= p_trig["expected_dps"] <= p_trig["optimistic_dps"]
        assert {"conservative", "expected", "optimistic"}.issubset(trig_res["loop_regimes"].keys())

        cust_res = mechanic_sandbox.simulate_mechanic_hypothesis(
            client,
            build_id=bid,
            model="custom_override",
            params={"dps_mult": [1.1, 1.3, 1.6], "ehp_mult": [1.0, 1.2, 1.4], "added_dps": 100.0},
        )
        p_cust = cust_res["projections"]
        assert p_cust["conservative_dps"] <= p_cust["expected_dps"] <= p_cust["optimistic_dps"]
        assert p_cust["expected_ehp"] >= p_cust["conservative_ehp"]

        with pytest.raises(ValueError):
            mechanic_sandbox.simulate_mechanic_hypothesis(client, build_id=bid, model="multi_hit_overlap", provenance="made_up")
        with pytest.raises(ValueError):
            mechanic_sandbox.simulate_mechanic_hypothesis(client, build_id=bid, model="nonexistent_model")
    finally:
        conn.close()
        client.close()


def test_executable_ledger_overrides_confirmed_hypothesis_and_busted(tmp_path: Path) -> None:
    tmp_ledger = tmp_path / "ledger.json"
    ledger.record_finding(
        title="Confirmed Lethal Venom Poison Bonus",
        category="ailments",
        status="confirmed",
        details="In-game test confirmed +50% more poison multiplier equivalence and independent 16s Necrotic stacks.",
        mechanics_tags=["poison", "lethal_venom"],
        match_conditions={"passives": ["Lethal Venom"]},
        pob_custom_mods=["50% increased Magnitude of Poison you inflict"],
        sandbox_override={
            "model": "delayed_reinflict_dot",
            "label": "Confirmed Necrotic Loop",
            "params": {"reinflict_chance": 0.5, "reinflict_duration_s": 16.0, "non_necrotic_duration_s": 1.4},
        },
        ledger_path=tmp_ledger,
    )
    ledger.record_finding(
        title="Untested Poisonburst Attack Speed Tech",
        category="skills",
        status="needs_ingame_test",
        details="Hypothesis: animation cancel grants effective +20% attack speed.",
        mechanics_tags=["poisonburst_arrow"],
        match_conditions={"skills": ["Poisonburst Arrow"]},
        pob_custom_mods=["20% increased Attack Speed"],
        sandbox_override={
            "model": "multi_hit_overlap",
            "label": "Untested Cloud Overlap",
            "params": {"min_overlaps": 1.0, "expected_overlaps": 2.0, "max_overlaps": 3.0},
        },
        ledger_path=tmp_ledger,
    )
    ledger.record_finding(
        title="Busted Gemini Bow Infinite Damage",
        category="bug_check",
        status="busted",
        details="Tested in-game and confirmed not working.",
        mechanics_tags=["gemini_bow"],
        match_conditions={"uniques": ["Gemini Bow"]},
        pob_custom_mods=["500% more Damage"],
        ledger_path=tmp_ledger,
    )

    client = PoB2Client()
    conn = db.connect_db()
    try:
        bid = _setup_assassin_poison_build(client, conn, allocate_lethal_venom=True)

        # Confirmed-only mode should ignore both untested hypotheses and busted rules
        conf_res1 = mechanic_sandbox.apply_ledger_overrides(client, bid, include_hypotheses=False, ledger_path=tmp_ledger)
        assert conf_res1["applied_pob_custom_mods"] == ["50% increased Magnitude of Poison you inflict"]
        assert conf_res1["after_pob_custom_overrides"]["poison_dps"] > conf_res1["pob2_verified_baseline"]["poison_dps"] * 1.4
        assert len(conf_res1["sandbox_projections"]) == 1
        assert conf_res1["sandbox_projections"][0]["provenance"] == "in_game_confirmed"
        assert len(conf_res1["busted_warnings"]) == 1
        assert conf_res1["busted_warnings"][0]["status"] == "busted"

        # Repeated invocation must remain idempotent with identical baseline
        conf_res2 = mechanic_sandbox.apply_ledger_overrides(client, bid, include_hypotheses=False, ledger_path=tmp_ledger)
        assert conf_res2["pob2_verified_baseline"] == conf_res1["pob2_verified_baseline"]
        assert conf_res2["after_pob_custom_overrides"] == conf_res1["after_pob_custom_overrides"]

        # Hypothesis-inclusive mode adds the untested rule cleanly marked hypothesis_unverified, still skipping busted
        hyp_res = mechanic_sandbox.apply_ledger_overrides(client, bid, include_hypotheses=True, ledger_path=tmp_ledger)
        assert set(hyp_res["applied_pob_custom_mods"]) == {"50% increased Magnitude of Poison you inflict", "20% increased Attack Speed"}
        assert "500% more Damage" not in hyp_res["applied_pob_custom_mods"]
        provs = {p["label"]: p["provenance"] for p in hyp_res["sandbox_projections"]}
        assert provs["Confirmed Necrotic Loop"] == "in_game_confirmed"
        assert provs["Untested Cloud Overlap"] == "hypothesis_unverified"
        assert len(hyp_res["busted_warnings"]) == 1
    finally:
        conn.close()
        client.close()
