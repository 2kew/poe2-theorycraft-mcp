"""Check the exported build and the repair loop independently of any authored score."""
import json
from pathlib import Path

import pytest

from poe2_mcp import build_review, server
from poe2_mcp.pob_client import PoB2Client


def test_preferences_and_shield_follow_the_player():
    from poe2_mcp import draft_preferences, discovery_concepts

    result = server.start_here("endgame_guide", "Warrior", "shield", ascendancy="Titan",
                               player_limits={"no_swap": True, "max_buttons": 2})
    for action in ("draft_stage", "discover_builds", "rank_main_skills"):
        args = result["preferences"][action]
        assert args["ascendancy"] == "Titan" and args["weapon_type"] == "shield"
    assert discovery_concepts.limit_reason(None, {"family": "weapon_swap"}, {"no_swap": True})
    for weapon in ("Spear", "Dagger", "Claw", "Flail"):
        assert draft_preferences.shield_main_hand(weapon + " and shield") == weapon


def test_grade_uses_replay_when_authored_target_is_stale():
    replay = dict(scorecard_enemy="Boss", original_enemy="Boss", boss_ordinary_dps=100)
    for enemy in ("Pinnacle boss", "ordinary monster", "Boss"):
        old = dict(ordinary_dps=123456, ordinary_is_sustained=True)
        got = build_review.boss_grade_inputs(replay, {}, dict(enemy=enemy), {}, old)
        assert got["ordinary_dps"] == 100
        if enemy == "Boss":
            assert got["resource_base_dps"] == 100
    got = build_review.boss_grade_inputs(replay, {}, {}, dict(enemy="Pinnacle"), dict(guide_dps=(123456, "rotation")))
    assert got == {"boss_stats": {}, "ordinary_dps": 100}


def test_resource_discount_is_applied_once():
    off = {"kept_up_dps": 7074.3, "combined_dps": 7268}
    assert build_review.already_limited({"dps": 7074}, off)
    assert not build_review.already_limited({"dps": 7074, "damage_basis": "raw"}, off)
    assert not build_review.already_limited({"dps": 7268}, off)


def test_fallback_shock_requires_measured_zero_on_its_own_stat_set():
    class Probe:
        def call(self, action, **kwargs):
            assert action == "skill_windows"
            return {"rows": [dict(skill="Ice Strike", matches=True, current=True, shock_chance=20, charges=counts)]}

    stats = {"skills": [{"index": 2}]}
    counts = dict.fromkeys(build_review._ALL_CHARGES, 0)
    assert build_review._another_shock_source(Probe(), "test", stats) == "Ice Strike"
    for name in list(counts):
        counts[name] = 1
        assert build_review._another_shock_source(Probe(), "test", stats) is None
        counts[name] = 0
    del counts["Power"]
    assert build_review._another_shock_source(Probe(), "test", stats) is None


def test_review_real_export_repairs_on_same_session(monkeypatch):
    client = PoB2Client()
    monkeypatch.setattr(server, "get_pob_client", lambda: client)
    try:
        bid = client.call("create_build", class_name="Monk", level=45)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Falling Thunder"}], set_as_main=True)
        client.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Siphoning Strike"}], set_as_main=False)
        client.call("equip_item", build_id=bid, slot_name="Amulet",
                    raw_text="Rarity: Rare\nTest\nJade Amulet\nImplicits: 0\n+90 to Dexterity\n+90 to Intelligence")
        client.call("set_config", build_id=bid, config={"usePowerCharges": True, "overridePowerCharges": 3})
        missing = server.review_build(bid)
        assert "review_no_shock" in [f["code"] for f in missing["errors"]]
        client.call("equip_item", build_id=bid, slot_name="Weapon 1",
                    raw_text="Rarity: Rare\nTest\nSteelpoint Quarterstaff\nImplicits: 0\nAdds 12 to 60 Lightning Damage")
        for link in ("Elemental Focus", "Charge Inhibitor", "Shock"):
            client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                        gems=[{"name": "Falling Thunder"}, {"name": link}])
            before = client.call("get_stats", build_id=bid)["stats"]
            result = server.review_build(bid)
            assert result["stages"][0]["opener"]["starting_power_charges"] == 0
            if link == "Shock":
                assert result["status"] == "reviewed", result.get("errors")
            else:
                assert result["status"] == "repair"
                assert "support_conflict" in [f["code"] for f in result["errors"]]
            assert client.call("list_sessions")["build_ids"] == [bid]
            assert client.call("get_stats", build_id=bid)["stats"]["skills"] == before["skills"]
        assert server.review_build(bid, baseline_build_id=bid)["stages"][0]["point_comparison"]["comparable"]
        baseline = client.call("clone_build", source_build_id=bid)["build_id"]
        try:
            client.call("set_skill_group", build_id=baseline, group_index=1, set_as_main=True,
                        gems=[{"name": "Falling Thunder"}, {"name": "Perpetual Charge"}])
            comparison = server.review_build(bid, baseline_build_id=baseline)
            assert any(f["code"] == "review_removed_charge_support" for f in comparison["warnings"])
        finally:
            client.call("delete_session", build_id=baseline)
        exported = client.call("export_build", build_id=bid)
        exported["stats"]["character"]["level"] = 46
        _, _, errors = build_review.replay(client, exported["xml"], exported["stats"], enemy="Boss", path="test")
        assert errors[0]["code"] == "export_changed_skill"
        client.call("equip_item", build_id=bid, slot_name="Amulet",
                    raw_text="Rarity: Rare\nTest\nJade Amulet\nImplicits: 0\n+90 to Dexterity\n+90 to Intelligence\n+1 to Minimum Power Charges")
        locked = server.review_build(bid)
        assert "review_charges_unverified" in [f["code"] for f in locked["errors"]], locked.get("errors")
        assert locked["stages"][0]["opener"]["starting_power_charges"] == 1
        assert locked["stages"][0]["opener"]["shock_percent_per_hit"] is None
        assert client.call("list_sessions")["build_ids"] == [bid]
    finally:
        client.close()


@pytest.mark.parametrize("case", ["bow", "monk", "shield", "dodge"])
def test_replay_fresh_trials_when_present(case):
    path = Path("guides") / f"fresh-{case}-e19c.guide.json"
    if not path.exists():
        pytest.skip("requires local mock player trial")
    spec = json.loads(path.read_text(encoding="utf8"))["spec"]
    if case == "shield":
        spec["requested_weapon"] = "mace and shield"
    result = server.validate_build_guide(spec)
    assert result["ok"] and result["live_checks_run"], result.get("errors")
    report = result["second_pass"]
    assert report["status"] == "reviewed" and len(report["stages"]) == len(spec["stages"])
    if case == "bow":
        for stage in report["stages"]:
            assert stage["supports"]["superior"] and stage["supports"]["best_swap"]["add"] == "Efficiency I"
    if case == "dodge":
        assert report["stages"][0]["action_window"]["best"].startswith("Despair")
        client = server.get_pob_client()
        bid = client.call("import_build", code_or_xml=spec["stages"][0]["pob_code"])["build_id"]
        try:
            found = server.find_upgrades(bid, areas=["supports"])
            assert found["action_window"]["best"].startswith("Despair")
            assert found["upgrades"][0]["damage_includes"] == "hit and debuff"
            assert found["upgrades"][0]["window_dps"] > 11800
        finally:
            client.call("delete_session", build_id=bid)
