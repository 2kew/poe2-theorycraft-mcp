"""Sustained damage and fragile-hit checks in the feel audit. Plain dicts, no PoB2 needed."""

from __future__ import annotations

import copy

import pytest

from poe2_mcp import feel_audit


def _stats(level: int = 90) -> dict:
    return {
        "character": {"level": level},
        "offense": {
            "main_skill_name": "Lightning Arrow", "combined_dps": 200000.0, "full_dps": 200000.0,
            "total_dps": 200000.0, "total_dot_dps": 0.0, "speed": 2.0, "mana_cost": 20.0, "aoe_radius_m": 2.4,
        },
        "defense": {
            "life": 3000.0, "life_unreserved": 3000.0, "mana": 900.0, "mana_unreserved": 900.0, "energy_shield": 0.0,
            "spirit": 100.0, "spirit_unreserved": 30.0, "phys_max_hit": 11000.0, "fire_max_hit": 14000.0,
            "cold_max_hit": 14000.0, "lightning_max_hit": 14000.0, "chaos_max_hit": 10000.0,
            "fire_res": 75.0, "cold_res": 75.0, "lightning_res": 75.0, "chaos_res": 40.0,
            "net_life_regen": 150.0, "life_leech_rate": 0.0, "mana_regen": 60.0, "mana_leech_rate": 0.0,
            "movement_speed_mod": 1.3,
        },
        "skills": [],
        "warnings": [],
    }  # fmt: skip


def _gate(audit: dict, category: str) -> dict | None:
    return next((g for g in audit["gates"] if g["category"] == category), None)


def test_sustained_equals_raw_when_mana_and_life_keep_up() -> None:
    audit = feel_audit.audit_build_feel(_stats(), "endgame")
    dps = audit["dps"]
    assert dps["value"] == dps["raw_dps"] == dps["sustained_dps"] == 200000.0
    assert dps["graded_on"] == "raw" and dps["sustained"]["uptime"] == 1.0
    assert "whole fight" in dps["sustained_summary"]
    assert any("back to back" in a for a in dps["sustained_assumptions"])


def test_mana_starved_skill_is_graded_on_sustained_damage() -> None:
    stats = _stats()
    stats["offense"]["mana_cost"] = 60.0  # 120 mana/s against 60 back
    full = feel_audit.audit_build_feel(_stats(), "endgame")
    starved = feel_audit.audit_build_feel(stats, "endgame")
    dps = starved["dps"]
    assert dps["value"] == 200000.0  # the shown figure stays PoB2's
    assert dps["sustained_dps"] == pytest.approx(100000.0)
    assert feel_audit.audit_build_feel(stats, "endgame", ordinary_dps=150000)["dps"]["graded_value"] == 75000
    assert dps["graded_on"] == "sustained" and dps["graded_value"] == dps["sustained_dps"]
    assert dps["sustained"]["mana_uptime"] < 1 and dps["sustained"]["life_uptime"] == 1.0
    assert "limited by mana" in dps["sustained_summary"]
    assert starved["scores"]["bossing"]["score"] < full["scores"]["bossing"]["score"]
    assert "sustained" in starved["scores"]["bossing"]["note"] and "sustained" in _gate(starved, "DPS")["message"]


def test_life_costs_limit_sustained_damage_and_leech_is_labelled() -> None:
    stats = _stats()
    stats["offense"].update(mana_cost=0.0, life_cost=100.0)  # 200 life/s against 50 regen
    stats["defense"].update(life_unreserved=1000.0, net_life_regen=50.0)  # empty in about 7 s: a flask between packs does not cover it
    dps = feel_audit.audit_build_feel(stats, "endgame")["dps"]
    assert dps["sustained"]["life_uptime"] == pytest.approx(50 / 200, abs=1e-3)
    assert "limited by life" in dps["sustained_summary"]
    assert dps["sustained_dps"] == pytest.approx(200000.0 * dps["sustained"]["life_uptime"], rel=1e-3)

    leech = copy.deepcopy(_stats())
    leech["offense"]["mana_cost"] = 60.0
    leech["defense"].update(mana_regen=20.0, mana_leech_rate=40.0)
    out = feel_audit.audit_build_feel(leech, "endgame")["dps"]
    assert out["sustained"]["mana_uptime"] == 0.25  # 20 / (120 - 40), no leech during pauses
    assert any("leech" in a and "while hits land" in a and "without it" in a for a in out["sustained_assumptions"])


@pytest.mark.parametrize(
    ("change", "metric", "word"),
    [
        ({"minion": {"name": "Skeleton"}}, "combined_dps", "minions"),
        ({"combined_dps": 0.0, "total_dps": 0.0, "total_dot_dps": 50000.0}, "total_dot_dps", "damage over time"),
    ],
)
def test_no_sustained_figure_where_costs_do_not_decide_damage(change: dict, metric: str, word: str) -> None:
    stats = _stats()
    stats["offense"].update(mana_cost=200.0, **change)
    audit = feel_audit.audit_build_feel(stats, "endgame")
    assert audit["dps"]["metric"] == metric
    assert audit["dps"]["sustained_dps"] is None and word in audit["dps"]["sustained_summary"]
    assert audit["dps"]["graded_on"] == "raw"


def test_campaign_reports_sustained_but_grades_the_full_figure() -> None:
    stats = _stats(level=30)
    stats["offense"]["mana_cost"] = 60.0
    dps = feel_audit.audit_build_feel(stats, "campaign_late")["dps"]
    assert dps["sustained_dps"] is not None and dps["sustained_dps"] < dps["value"]
    assert dps["graded_on"] == "raw" and any("Below level 45" in a for a in dps["sustained_assumptions"])


def test_guide_figure_is_not_scaled_twice() -> None:
    stats = _stats()
    stats["offense"]["mana_cost"] = 60.0
    dps = feel_audit.audit_build_feel(stats, "endgame", guide_dps=(80000.0, "DPS over the rotation"))["dps"]
    assert dps["value"] == dps["graded_value"] == 80000.0 and dps["graded_on"] == "guide"
    assert dps["raw_dps"] == 200000.0 and dps["sustained_dps"] < 200000.0
    assert "lower of" in dps["sustained_assumptions"][0]


@pytest.mark.parametrize(("key", "value", "kind"), [("phys_max_hit", 2000.0, "physical"), ("chaos_max_hit", 1500.0, "chaos")])
def test_seriously_fragile_endgame_hits_cap_the_grade_and_lead_remediation(key: str, value: float, kind: str) -> None:
    good = feel_audit.audit_build_feel(_stats(), "endgame")
    stats = _stats()
    stats["defense"][key] = value
    frail = feel_audit.audit_build_feel(stats, "endgame")
    gate = _gate(frail, "Fragile")
    assert gate and gate["status"] == "FAIL" and kind in gate["message"]
    assert frail["grade"] in ("C", "D") and good["grade"] not in ("C", "D")
    assert frail["scores"]["survivability"]["score"] <= 3.5
    assert kind in frail["remediation"][0] and "ordinary hits" in frail["verdict"]
    # Maps before endgame are not held to the endgame line.
    assert _gate(feel_audit.audit_build_feel(stats, "campaign_late"), "Fragile") is None


def test_chaos_hit_below_minimum_warns_and_full_shield_is_stated() -> None:
    stats = _stats()
    stats["defense"].update(chaos_max_hit=3500.0, energy_shield=2000.0, phys_max_hit=6000.0)
    audit = feel_audit.audit_build_feel(stats, "endgame")
    warn = _gate(audit, "Chaos Hits")
    assert warn and warn["status"] == "WARN" and "full Energy Shield" in warn["message"]
    assert _gate(audit, "Fragile") is None
    assert "full Energy Shield" in _gate(audit, "1-Shot Safety")["message"]
    assert any("chaos resistance" in r for r in audit["remediation"])


def test_chaos_inoculation_and_missing_chaos_limits_never_read_as_fragile() -> None:
    ci = _stats()
    ci["defense"].update(chaos_inoculation=True, chaos_max_hit=1.0)
    assert _gate(feel_audit.audit_build_feel(ci, "pinnacle"), "Fragile") is None
    unknown = _stats()
    del unknown["defense"]["chaos_max_hit"]
    assert _gate(feel_audit.audit_build_feel(unknown, "endgame"), "Fragile") is None


def test_rotation_cannot_bypass_resource_limit_and_full_shield_is_disclosed():
    stats = _stats()
    stats["defense"].update(mana_regen=4, life=400, life_unreserved=400, energy_shield=10000)
    audit = feel_audit.audit_build_feel(stats, "endgame", guide_dps=(190000, "Rotation"))
    assert audit["dps"]["graded_value"] == 20000
    assert audit["dps"]["graded_on"] == "sustained"
    checks = {g["category"]: g for g in audit["gates"]}
    assert "full Energy Shield" in checks["1-Shot Safety"]["message"]
    assert checks["Shield Recovery"]["status"] == "WARN"


def test_zero_recovery_cannot_get_a_good_grade_from_a_large_initial_pool():
    stats = _stats()
    stats["defense"].update(mana_regen=0, mana_unreserved=5000, mana=5000)
    result = feel_audit.audit_build_feel(stats, "endgame")
    assert result["grade"] in ("C", "D")
    assert _gate(result, "Mana Sustain")["status"] == "FAIL"


@pytest.mark.parametrize("leech", [0, 1])
def test_life_cost_with_no_recovery_caps_grade(leech):
    stats = _stats()
    stats["offense"]["life_cost"] = 10
    stats["defense"].update(net_life_regen=0, life_leech_rate=leech)
    audit = feel_audit.audit_build_feel(stats, "endgame")
    assert audit["dps"]["graded_value"] == 0
    assert audit["grade"] in ("C", "D")
    assert _gate(audit, "Life Sustain")["status"] == "FAIL"


def test_publishing_uses_live_cost_even_if_authored_scenario_claims_free_casts(monkeypatch):
    from poe2_mcp import web_guide
    from poe2_mcp.guide_schema import BuildGuideSpec
    stats = _stats()
    stats["defense"]["mana_regen"] = 4
    spec = BuildGuideSpec.model_validate({
        "slug": "test", "title": "Test", "base_class": "Ranger", "ascendancy": "Deadeye",
        "stages": [{"stage_id": "x", "label": "Test", "level_range": "90", "stage_type": "endgame",
                    "feel_audit": {"grade": "S"}, "live_stats": stats,
                    "scenarios": {"boss_sustained": {"mana_cost": 0, "combined_dps": 200000}},
                    "damage_profiles": {"rotation": {"dps": 190000}}}],
    })
    monkeypatch.setattr(web_guide, "_check_saved_code", lambda *args: True)
    web_guide._hydrate_guide(spec, None)
    assert spec.stages[0].feel_audit["dps"]["graded_value"] == 20000


@pytest.mark.parametrize("before", [0, 20000])
def test_unmeasured_profile_falls_back_to_measured_precurse_damage(monkeypatch, before):
    from poe2_mcp import web_guide
    from poe2_mcp.guide_schema import BuildGuideSpec
    stats = _stats()
    stats["curse_check"] = {"without_curses": before, "with_curses": 200000}
    spec = BuildGuideSpec.model_validate({
        "slug": "test", "title": "Test", "base_class": "Ranger", "ascendancy": "Deadeye",
        "stages": [{"stage_id": "x", "label": "Test", "level_range": "90", "stage_type": "endgame",
                    "live_stats": stats, "damage_profiles": {"ordinary": {"dps": None}}}],
    })
    monkeypatch.setattr(web_guide, "_check_saved_code", lambda *args: True)
    web_guide._hydrate_guide(spec, None)
    assert spec.stages[0].feel_audit["dps"]["graded_value"] == before
