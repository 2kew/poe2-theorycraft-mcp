"""Regression checks for the frost, minion and dagger player trials."""

import pytest

from poe2_mcp import drafting, server, workflows
from poe2_mcp.guide_preflight import run_preflight
from poe2_mcp.guide_schema import BuildGuideSpec, ProgressionStageSpec
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.rotation_validation import validate_rotations
from poe2_mcp.web_guide import _compact_stage_for_ui, _damage_markdown, _hydrate_guide


def test_live_exposure_at_exact_followup_level(monkeypatch):
    client = PoB2Client()
    monkeypatch.setattr(server, "get_pob_client", lambda: client)
    try:
        bid = server.create_build("Sorceress", level=18)["build_id"]
        server.set_skill_setup(bid, [{"name": "Ice Nova", "level": 5}], set_as_main=True)
        server.set_skill_setup(bid, [{"name": "Frost Bomb", "level": 5}], set_as_main=False)
        client.call("set_config", build_id=bid, config={"enemyIsBoss": "Boss"})
        before = client.call("get_stats", build_id=bid)["stats"]["offense"]
        for share in (0, 0.9, 1):
            result = server.get_build_stats(bid, mapping_uptime=share, mapping_skills=["Frost Bomb"])
            checked = result["setup_check"]
            assert result["dps_to_quote"]["pob2"]["main_skill"] == round(checked["without_setup"], 1)
            assert result["dps_to_quote"]["mapping_estimate"] == checked["mapping"]["dps"]
            mapping = checked["mapping"]
            assert mapping["with"] > mapping["without"] > 0
            assert checked["with_setup"] > checked["without_setup"] > 0
            assert checked["with_setup"] == before["combined_dps"]
            assert mapping["dps"] == round((1 - share) * mapping["without"] + share * mapping["with"], 1)
        invalid = server.get_build_stats(bid, mapping_uptime=1, mapping_skills=["Pain Offering"])["setup_check"]
        assert invalid["unverified"] and "mapping" not in invalid
        assert client.call("get_stats", build_id=bid)["stats"]["offense"] == before
        assert client.call("list_sessions")["build_ids"] == [bid]
        client.call("set_class", build_id=bid, class_name=None, ascendancy=None, level=85)
        stats = client.call("get_stats", build_id=bid)["stats"]
        bomb = next(g["index"] for g in stats["skills"] if g["gems"][0]["name"] == "Frost Bomb")
        server.set_skill_setup(bid, [{"name": "Frost Bomb", "level": 1}], group_index=bomb, set_as_main=False)
        for fraction in (None, 0.95):
            result = server.get_build_stats(bid, mapping_uptime=fraction)
            assert result["dps_to_quote"]["main_skill"] is None
            assert result["setup_check"]["unverified"]
            assert not {"with_setup", "mapping", "without_each"}.intersection(result["setup_check"])
    finally:
        client.close()


def guide(**stage_fields):
    stage = ProgressionStageSpec(stage_id="first", label="First", level_range="Lv 18", **stage_fields)
    return BuildGuideSpec(slug="test", title="Test", base_class="Sorceress", ascendancy="", stages=[stage])


def test_no_double_count_and_required_mapping_step():
    setup = {"skills": ["Frost Bomb"], "without_setup": 689, "with_setup": 895,
             "without_each": {"Frost Bomb": 689},
             "mapping": {"skills": ["Frost Bomb"], "summary": "Estimate with 90% coverage"}}
    spec = guide(live_stats={"setup_check": setup}, mapping_uptime=0.9, mapping_skills=["Frost Bomb"],
                 damage_profiles={"ordinary": {"dps": 895}},
                 damage_gaps=[{"mechanic": "Exposure and Penetration", "effect": "Frost Bomb",
                               "handled": "Not included", "counted_in": "none"}])
    stage = spec.stages[0]
    checks = {"mapping_setup_missing", "ordinary_includes_setup", "exposure_already_counted"}
    assert checks <= {f["code"] for f in validate_rotations(spec)}
    spec.how_to_play = {"mapping": [{"skill": "Frost Bomb", "detail": "Cast on each large pack."}]}
    stage.damage_gaps[0]["handled"] = "Base Exposure already included"
    stage.damage_profiles["ordinary"]["dps"] = 689
    assert not checks.intersection(f["code"] for f in validate_rotations(spec))
    assert "90% coverage" in " ".join(_damage_markdown(stage))
    assert _compact_stage_for_ui(stage)["live_stats"]["setup_check"]["mapping"] == setup["mapping"]


def test_carry_limits_and_exclude_unusable_spirit():
    assert drafting._level_range(72, 72, "early_maps") == "Lv 72"
    limits = {"level": 72, "max_buttons": 2, "spirit": 100, "no_swap": True, "total_exalted": 20}
    hints = workflows.start_here("endgame_guide", class_name="Witch", main_skill="minions",
                                 player_limits=limits)["preferences"]
    assert hints["rank_main_skills"]["kind"] == "minion"
    assert "main_skill" not in hints["draft_stage"]
    assert hints["discover_builds"]["level"] == hints["draft_stage"]["level"] == 72
    stats = {"character": {"level": 72}, "defense": {"spirit_reserved": 86, "spirit_unreserved": 198}}
    assert drafting._spirit_left(stats, 100) == 14
    spec = guide(player_limits=hints["draft_stage"]["player_limits"], live_stats=stats,
                 purchases=[{"item": "Ring", "quantity": 2, "cost_exalted": 11}])
    assert spec.player_limits == limits
    codes = {f["code"] for f in run_preflight(spec)}
    assert "limit_budget_exceeded" in codes and "unused_spirit" not in codes
    stats["character"]["level"] = 75
    assert "limit_level_missing" in {f["code"] for f in run_preflight(spec)}
    spells = ["Raise Zombie", "Unearth"]
    spec = guide(player_limits={"max_buttons": 1}, live_stats={
        "character": {"level": 18}, "skills": [{"gems": [{"name": name}]} for name in spells]})
    spec.how_to_play = {"mapping": [{"skill": name, "detail": "Cast on a corpse"} for name in spells]}
    assert "limit_buttons_exceeded" in {f["code"] for f in run_preflight(spec)}
    for step in spec.how_to_play["mapping"]:
        step["optional"] = True
    assert "limit_buttons_exceeded" not in {f["code"] for f in run_preflight(spec)}


def test_swap_three_and_overfull_reservation():
    spec = guide(player_limits={"no_swap": True, "spirit": 100}, live_stats={
        "character": {"level": 18}, "defense": {"spirit_reserved": 143, "spirit_unreserved": 141},
        "skills": [{"weapon_set": 3, "gems": [{"name": "Ice Nova"}]}]})
    assert {"limit_swap_used", "limit_spirit_exceeded"} <= {f["code"] for f in run_preflight(spec)}


@pytest.mark.parametrize("coverage", [-1, 1.01, True, "90%"])
def test_mapping_coverage_fraction(coverage):
    with pytest.raises(ValueError):
        guide(mapping_uptime=coverage)


def test_impale_tool_does_not_force_weapon_swap(monkeypatch):
    monkeypatch.setattr(server, "get_pob_client", lambda: None)
    monkeypatch.setattr(server.impale, "estimate_impale_combo", lambda _, **args: args)
    result = server.estimate_impale_combo("test", 2, 1)
    assert result["impale_weapon_set"] is result["extract_weapon_set"] is None
    assert result["impale_stat_set"] is result["extract_stat_set"] is None
    spec = guide(live_stats={"offense": {"main_skill_name": "Blade Vortex"}},
                 damage_profiles={"ordinary": {"dps": 1575, "method": "PoB2 snapshot"}})
    assert "vortex_cycle_unverified" in {f["code"] for f in validate_rotations(spec)}
    from poe2_mcp.feel_audit import audit_build_feel
    for name, code, start in [("Blade Vortex", "vortex_cycle_unverified", {"starting_impales": 0}),
                              ("Duplicity", "duplicity_cycle_unverified", {"incoming_hits": 3})]:
        stage = spec.stages[0]
        stats = {"offense": {"main_skill_name": name, "combined_dps": 1575}, "character": {"level": 85},
                 "defense": {}, "skills": []}
        stage.live_stats = stats
        p = {"dps": 900, "method": "Not measured. Assume 10 seconds from zero Impales"}
        stage.damage_profiles = {"rotation": p}
        assert code in {f["code"] for f in validate_rotations(spec)}
        p.update(total_damage=9000, recorded_seconds=10, measurement_source="in_game", **start)
        audit = audit_build_feel(stats, clear_tags=[], cycle_profile=p)
        assert audit["dps"]["graded_value"] is None and audit["dps"]["sustained_dps"] is None
        assert not audit["dps"]["sustained_summary"]
        assert "1,575" not in audit["scores"]["bossing"]["note"]
        p.update(method="Recorded a 10 second window", total_damage=500)
        assert code in {f["code"] for f in validate_rotations(spec)}
        p.update(total_damage=9000, method="Recorded by multiplying the PoB2 snapshot by ten seconds")
        assert code in {f["code"] for f in validate_rotations(spec)}
        p.update(method="Recorded the displayed tooltip DPS and multiplied it by 10 seconds.")
        assert code in {f["code"] for f in validate_rotations(spec)}
        for bad in (123, None, "   ", ["measured"], "Recorded the displayed tooltip DPS. Multiplied it by 10 seconds.",
                    "PoB2 snapshot.\nConverted to total damage over 10 seconds."):
            p.update(method=bad)
            assert code in {f["code"] for f in validate_rotations(spec)}
            assert audit_build_feel(stats, clear_tags=[], cycle_profile=p)["dps"]["graded_value"] is None
        p.update(total_damage=90000, dps=9000, method="Recorded 40000 + 50000 damage. Did not use PoB2 or flasks.",
                 assumptions="Assumes a stationary single target.")
        for exclusion in ("PoB2 was not used.", "Did not use PoB2 or the tooltip.",
                          "Without PoB2, tooltip or snapshot.", "Didn't rely on PoB2.",
                          "Neither PoB2 nor the tooltip was used.", "Didn\u2019t use PoB2."):
            record = dict(p, method="Recorded 40000 + 50000 damage. " + exclusion)
            assert audit_build_feel(stats, clear_tags=[], cycle_profile=record)["dps"]["graded_value"] == 9000
        record = dict(p, method="PoB2 was not used. Multiplied the tooltip DPS by 10 seconds.")
        assert audit_build_feel(stats, clear_tags=[], cycle_profile=record)["dps"]["graded_value"] is None
        assert "profile_does_not_add_up" not in {f["code"] for f in validate_rotations(spec)}
        assert not {code, "profile_far_above_pob2"}.intersection(f["code"] for f in validate_rotations(spec))
        audit = audit_build_feel(stats, clear_tags=[], cycle_profile=p)
        assert audit["dps"]["graded_value"] == 9000 and not audit["dps"]["sustained"]
        assert "while holding" not in audit["scores"]["sustain"]["note"]
        stats["offense"].update(life_cost=500, speed=5)
        assert audit_build_feel(stats, clear_tags=[], cycle_profile=p)["scores"]["survivability"] == audit["scores"]["survivability"]
        stage.live_stats = {}
        stage.feel_audit = {"grade": "A", "dps": {"sustained_summary": "stale"}}
        stage.damage_profiles = {"ordinary": {"dps": 1575, "skill": name}}
        _hydrate_guide(spec, None, refresh_live=False)
        assert stage.damage_profiles["ordinary"]["dps"] is None
        assert stage.feel_audit["dps"]["graded_on"] == "unverified"
        assert "stale" not in " ".join(_damage_markdown(stage))
        assert "unverified" in stage.feel_audit["verdict"]
