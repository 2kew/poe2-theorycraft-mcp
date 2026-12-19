"""A safer attack draft must clear the actual stage gates, including after PoB export."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from poe2_mcp import drafting, feel_audit, gear_validation, safety, server, upgrades
from poe2_mcp.pob_client import get_pob_client


def _viable_stats():
    return {
        "attributes": {}, "character": {"level": 88},
        "offense": {"combined_dps": 50000, "mana_cost": 25, "speed": 4},
        "defense": {
            "mana_regen": 100, "mana_unreserved": 500, "spirit_unreserved": 0, "chaos_max_hit": 5000,
            "phys_max_hit": 4500, "fire_max_hit": 6000, "cold_max_hit": 6000, "lightning_max_hit": 6000,
            "fire_res": 75, "cold_res": 75, "lightning_res": 75, "chaos_res": 25,
        },
    }


@pytest.mark.parametrize("section,key,value", [
    ("defense", "phys_max_hit", 4499), ("defense", "cold_max_hit", 4499),
    ("defense", "fire_res", 74), ("defense", "chaos_res", 24), ("defense", "mana_regen", 99),
    ("defense", "spirit_unreserved", -1), ("offense", "combined_dps", 34999),
    ("attributes", "req_int", 121), ("defense", "mana_unreserved", 24),
    ("defense", "chaos_max_hit", 4499), ("defense", "lightning_max_hit", None),
])
def test_defensive_alternative_rejects_a_new_shortfall(section, key, value):
    stats = _viable_stats()
    assert safety._viable(stats, "endgame")
    stats[section][key] = value
    assert not safety._viable(stats, "endgame")


def test_unusable_support_cannot_pass_by_damage_alone():
    stats = _viable_stats()
    stats["skills"] = [{"is_main": True, "gems": [{"not_applied": True}]}]
    assert not safety._viable(stats, "endgame")


def test_rejected_defensive_set_deletes_only_the_disposable_copy(monkeypatch):
    before = _viable_stats()
    before["character"]["allocated_node_ids"] = []
    before["defense"].update(phys_max_hit=2500, chaos_inoculation=False)
    before["skills"] = []
    conn, client = Mock(), Mock()
    conn.execute.return_value.fetchone.return_value = {"id": 10, "anoint_recipe_json": '["Fear"]'}
    monkeypatch.setattr(safety, "_plan", lambda *_: [{"slot": "Boots", "raw": "test"}])
    monkeypatch.setattr(safety.gearing, "settle_attributes", lambda *_: 0)
    client.call.side_effect = [
        {"stats": before}, {"build_id": "trial"}, {},
        {"stats": {"attributes": {"int": 65, "req_int": 140}}}, {},
    ]
    assert safety.defensive_draft(client, conn, "original", "endgame", "medium", "Attack", [], {}, []) is None
    client.call.assert_called_with("delete_session", build_id="trial")
    assert all(call.kwargs.get("build_id") == "trial" for call in client.call.call_args_list[2:])


def test_sword_drafts_survive_landed_hits_and_still_pay_for_the_attack():
    client = get_pob_client()
    sessions = []
    previous = None
    try:
        for level, price, stage in [(88, "medium", "endgame"), (95, "expensive", "pinnacle")]:
            draft = server.draft_stage("Charged Slash", level, "Duelist" if not previous else None,
                                       "Master at Arms", from_build_id=previous, price=price)
            previous = draft["build_id"]
            sessions.append(previous)
            exported = client.call("export_build", build_id=previous)
            assert not [f for f in gear_validation.validate_gear(exported["pob_code"]) if f["severity"] == "error"]
            copy = client.call("import_build", code_or_xml=exported["pob_code"])
            sessions.append(copy["build_id"])
            stats = copy["stats"]
            assert not drafting._FLASK_SUPPORTS.intersection(draft["supports"])
            targets = feel_audit.STAGE_TARGETS[stage]
            assert safety.hit_limit(stats) >= targets["max_hit_floor"]
            assert stats["offense"]["combined_dps"] >= targets["dps_floor"]
            assert upgrades.mana_use(stats)[2] >= upgrades.mana_spend(stats)
            assert not stats["warnings"]
            assert all(stats["defense"][e + "_res"] >= 75 for e in ("fire", "cold", "lightning"))
            assert not [g for g in feel_audit.audit_build_feel(stats, stage_type=stage)["gates"] if g["status"] == "FAIL"]
            guide = draft["guide_stage"]
            assert guide["skills"][0]["gems"] == ["Charged Slash", *draft["supports"]]
            for item in guide["gear_priorities"]:
                assert stats["equipment"][item["slot"]]["base_name"] == item["target_base"]
            if "defensive_swap" in draft:
                comparison = draft["defensive_swap"]
                assert comparison["before"]["phys_max_hit"] < comparison["after"]["phys_max_hit"]
                assert comparison["after"]["phys_max_hit"] == stats["defense"]["phys_max_hit"]
                assert "Wind Dancer" not in [a["skill"] for a in draft["auras"]]
                assert "Patient Barrier" in " ".join(guide["easy_upgrades"])
                for aura in draft["auras"]:
                    if aura["skill"] == "Time of Need":
                        gems = next(g["gems"] for g in guide["skills"] if g["label"] == aura["skill"])
                        assert gems == [aura["skill"], *aura["supports"]]
                        assert gems in [[g["name"] for g in group["gems"]] for group in stats["skills"]]
    finally:
        for session in sessions:
            client.call("delete_session", build_id=session)
