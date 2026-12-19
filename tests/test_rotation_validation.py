"""Rotation/damage-claim validation, plus the public viewer's cleanup of the same fields."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from poe2_mcp.guide_schema import BuildGuideSpec
from poe2_mcp.pob_codec import encode_pob_code
from poe2_mcp.rotation_validation import _asserts, _FAMILIES, validate_rotations

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _skill(*gems: str, **kw: Any) -> SimpleNamespace:
    base = {"label": gems[0], "gems": list(gems), "spirit_cost": 0.0, "role": "Main", "weapon_set": "Both", "notes": ""}
    return SimpleNamespace(**{**base, **kw})


def _pob(*inputs: str) -> str:
    body = "".join(f"<Input {i}/>" for i in inputs)
    return encode_pob_code(
        '<PathOfBuilding2><Config activeConfigSet="2"><ConfigSet id="1"><Input boolean="true" name="useFrenzyCharges"/></ConfigSet>'
        f'<ConfigSet id="2">{body}</ConfigSet></Config></PathOfBuilding2>'
    )


def _profile(dps: Any, **kw: Any) -> dict[str, Any]:
    base = {
        "dps": dps, "skill": "Comet", "variant": "Uninfused", "enemy": "Pinnacle boss",
        "assumptions": ["no Shock, infusions or charges"], "method": "PoB2 combined_dps",
    }
    return {**base, **kw}


def _comet_stage(**kw: Any) -> SimpleNamespace:
    base = {
        "stage_id": "pinnacle", "label": "Pinnacle", "stage_type": "endgame", "build_id": None,
        "pob_code": _pob('boolean="true" name="conditionInfusionConsumedRecently"', 'name="enemyIsBoss" string="Pinnacle"'),
        "live_stats": {"offense": {"combined_dps": 421596.0, "full_dps": 421596.0, "main_skill_stat_set_label": "Fire-Infused",
                                   "full_dps_breakdown": [{"name": "Comet", "dps": 421596.0, "count": 1}]}},
        "feel_audit": {}, "scenarios": {}, "simulation_only": False,
        "skills": [_skill("Comet", "Cold Mastery"), _skill("Living Bomb", role="Infusion"), _skill("Archmage", role="Spirit", spirit_cost=91.0)],
        "damage_profiles": {
            "ordinary": _profile(198048.0),
            "buffed": _profile(421596.0, variant="Fire-Infused", assumptions="Every Comet consumes a Fire Infusion"),
            "rotation": _profile(310000.0, variant="Fire-Infused", assumptions="One Living Bomb per Comet", method="Manual estimate from cast time"),
        },
        "mechanic_upkeep": [
            {"mechanic": "Fire Infusion", "source": "Living Bomb", "action": "Cast Living Bomb, then collect the remnant", "when": "before every Comet"}
        ],
    }
    return SimpleNamespace(**{**base, **kw})


def _guide(*stages: SimpleNamespace, how_to_play: Any = None) -> SimpleNamespace:
    if how_to_play is None:
        how_to_play = {"mapping": ["Plant Living Bomb, then drop Comet on it."], "bossing": [
            {"skill": "Living Bomb", "detail": "Plant one for the Fire Infusion."}, {"skill": "Comet", "detail": "Drop it on the boss."}]}
    return SimpleNamespace(stages=list(stages), how_to_play=how_to_play)


def _codes(spec: Any, severity: str | None = None) -> set[str]:
    out = validate_rotations(spec)
    assert all(set(f) == {"severity", "code", "path", "message"} and f["severity"] in ("error", "warning") for f in out)
    return {f["code"] for f in out if severity in (None, f["severity"])}


def test_documented_endgame_guide_is_clean() -> None:
    assert validate_rotations(_guide(_comet_stage())) == []


def test_missing_profiles_upkeep_and_rotation_are_errors_for_real_endgame_stages() -> None:
    bare = _comet_stage(damage_profiles={}, mechanic_upkeep=[])
    assert {"profiles_missing", "upkeep_missing"} <= _codes(_guide(bare), "error")
    assert "rotation_missing" in _codes(_guide(bare, how_to_play={}), "error")
    partial = _comet_stage()
    del partial.damage_profiles["rotation"]
    partial.damage_profiles["buffed"]["enemy"] = "tbd"
    assert {"profile_missing", "profile_field_missing"} <= _codes(_guide(partial), "error")


def test_older_stage_objects_without_new_fields_do_not_crash() -> None:
    old = _comet_stage()
    for name in ("damage_profiles", "mechanic_upkeep", "simulation_only"):
        delattr(old, name)
    assert "profiles_missing" in _codes(_guide(old), "error")


def test_campaign_and_stub_stages_never_produce_errors() -> None:
    campaign = _comet_stage(stage_type="campaign_early", damage_profiles={}, mechanic_upkeep=[], pob_code="eNrtAAAAAA==")
    stub = _comet_stage(skills=[_skill("Comet")], damage_profiles={}, mechanic_upkeep=[], pob_code="")
    assert _codes(_guide(campaign), "error") == set()
    assert "profiles_missing" in _codes(_guide(campaign), "warning")
    # One skill is enough to be a real build once it exports a damage figure.
    real = _comet_stage(skills=[_skill("Comet")], damage_profiles={}, mechanic_upkeep=[], pob_code="eNrtAAAAAA==")
    assert "profiles_missing" in _codes(SimpleNamespace(stages=[real], how_to_play={}), "error")
    assert _codes(SimpleNamespace(stages=[stub], how_to_play={}), "error") == set()
    assert validate_rotations(SimpleNamespace(stages=[], how_to_play=None)) == []


@pytest.mark.parametrize("raw", ["text", ["a"], {"buffed": "x", "ordinary": None, "rotation": {"dps": "lots"}}])
def test_malformed_profiles_are_reported_not_raised(raw: Any) -> None:
    assert _codes(_guide(_comet_stage(damage_profiles=raw, mechanic_upkeep="x")), "error")


def test_unknown_figures_are_allowed_when_labeled_and_rejected_when_silent() -> None:
    stage = _comet_stage()
    stage.damage_profiles["rotation"] = _profile(None, method="PoB2 does not model this rotation")
    assert _codes(_guide(stage)) == {"profile_unverified"}
    stage.damage_profiles["rotation"]["method"] = "PoB2 combined_dps"
    assert "profile_dps_missing" in _codes(_guide(stage), "error")


def test_claimed_number_cannot_rest_on_an_unknown_source() -> None:
    stage = _comet_stage()
    stage.mechanic_upkeep[0]["source"] = "Unverified, possibly Living Bomb"
    assert "claim_on_unverified_source" in _codes(_guide(stage), "error")
    stage.damage_profiles["buffed"]["method"] = "PoB2 combined_dps, unverified"
    assert _codes(_guide(stage)) == {"upkeep_unverified"}


def test_in_game_claims_are_flagged_unless_denied() -> None:
    stage = _comet_stage()
    stage.damage_profiles["rotation"]["method"] = "Tested in-game with cast time"
    assert "profile_in_game_claim" in _codes(_guide(stage))
    stage.damage_profiles["rotation"]["method"] = "Estimate from cast time, not tested in-game"
    assert "profile_in_game_claim" not in _codes(_guide(stage))


def test_ordinary_profile_cannot_borrow_the_conditional_snapshot() -> None:
    stage = _comet_stage()
    stage.damage_profiles["ordinary"]["dps"] = 421596.0
    assert "ordinary_is_conditional" in _codes(_guide(stage), "error")


def test_config_conditions_use_the_active_set_and_need_upkeep() -> None:
    stage = _comet_stage(pob_code=_pob('boolean="true" name="conditionEnemyShocked"', 'boolean="false" name="usePowerCharges"'))
    found = [f for f in validate_rotations(_guide(stage)) if f["code"] == "upkeep_missing"]
    assert len(found) == 1 and "Shock" in found[0]["message"] and found[0]["severity"] == "error"


def test_remote_pob_links_are_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    def _fail(*_: Any, **__: Any) -> None:
        calls.append(True)
        raise AssertionError("network access")

    monkeypatch.setattr("urllib.request.urlopen", _fail)
    assert "config_unreadable" in _codes(_guide(_comet_stage(pob_code="https://pobb.in/abc123")))
    assert "config_unreadable" in _codes(_guide(_comet_stage(pob_code="see pobb.in/abc123")))
    assert "config_unreadable" in _codes(_guide(_comet_stage(pob_code="Build: https://pobb.in/abc123")))
    assert not calls


def test_config_fallback_and_contrasting_clauses() -> None:
    import re
    from poe2_mcp.rotation_validation import _asserts, _config_inputs

    xml = ('<PathOfBuilding2><Config activeConfigSet="99"><ConfigSet id="1"></ConfigSet>'
           '<ConfigSet id="2"><Input name="usePowerCharges" boolean="true"/></ConfigSet>'
           '</Config></PathOfBuilding2>')
    assert _config_inputs(xml) == {}
    assert _asserts("Comet not infused, but Living Bomb infused", re.compile("infused"))


def test_timed_buff_needs_upkeep_and_a_rotation_cue() -> None:
    stage = _comet_stage()
    stage.skills.append(_skill("Blood Sacrifice", role="Utility"))
    errors = _codes(_guide(stage), "error")
    assert {"upkeep_missing", "rotation_cue_missing"} <= errors
    stage.mechanic_upkeep.append(
        {"mechanic": "Blood Sacrament", "source": "Blood Sacrifice", "action": "Press Blood Sacrifice", "when": "when the buff timer runs low"}
    )
    steps = {"mapping": "Blood Sacrifice first, then Living Bomb into Comet.", "bossing": ["Refresh Blood Sacrifice", "Living Bomb", "Comet"]}
    assert _codes(_guide(stage, how_to_play=steps), "error") == set()


def test_automatic_upkeep_needs_no_button() -> None:
    stage = _comet_stage(pob_code=_pob('boolean="true" name="conditionEnemyShocked"'))
    stage.mechanic_upkeep.append({"mechanic": "Shock", "source": "Lightning hits", "action": "Automatic on hit", "when": "every hit"})
    assert validate_rotations(_guide(stage)) == []


def test_inflated_sum_and_boss_recent_kills_warn() -> None:
    stage = _comet_stage()
    stage.live_stats["offense"].update(
        combined_dps=2783.5, full_dps=8873.4, main_skill_stat_set_label="Base",
        full_dps_breakdown=[{"name": "Thrashing Vines", "dps": 4000}, {"name": "Entangle", "dps": 4873.4}],
    )
    stage.damage_profiles["rotation"] = _profile(8873.4, method="PoB2 full_dps", assumptions="killed recently")
    stage.mechanic_upkeep.append({"mechanic": "Killed recently", "source": "Boss adds", "action": "Kill adds with Comet", "when": "each add wave"})
    assert {"profile_inflated_sum", "recent_kill_on_boss"} <= _codes(_guide(stage), "warning")


def test_stage_skill_gaps_and_stage_cues() -> None:
    act1 = _comet_stage(stage_id="act1", label="Act 1", stage_type="campaign_early", skills=[_skill("Comet")], mechanic_upkeep=[])
    boss = ["Living Bomb into Comet"]
    assert "rotation_skill_missing_in_stage" in _codes(_guide(act1, _comet_stage(), how_to_play={"mapping": boss, "bossing": boss}))
    cued = ["Living Bomb (Act 2 on)", "Comet"]
    assert "rotation_skill_missing_in_stage" not in _codes(_guide(act1, _comet_stage(), how_to_play={"mapping": cued, "bossing": cued}))
    scoped = [{"skill": "Living Bomb", "detail": "Plant it.", "stages": ["pinnacle"]}, {"skill": "Comet", "detail": "Drop it."}]
    assert "rotation_skill_missing_in_stage" not in _codes(_guide(act1, _comet_stage(), how_to_play={"mapping": scoped, "bossing": scoped}))
    assert "stage_skill_not_in_rotation" in _codes(_guide(_comet_stage(), how_to_play={"mapping": "Comet", "bossing": "Comet"}))


@pytest.mark.parametrize("note", ["1 active button(s), Speed 0.69/s", "1 button to press, 0.69 uses per second"])
def test_comfort_score_is_compared_with_the_rotation(note) -> None:
    stage = _comet_stage(feel_audit={"scores": {"button_comfort": {"note": note}}})
    assert _codes(_guide(stage)) == {"comfort_button_mismatch"}
    steps = [{"skill": "Comet", "detail": "Drop it."}, {"skill": "Living Bomb", "detail": "Fire Infusion.", "optional": True}]
    assert _codes(_guide(stage, how_to_play={"mapping": steps, "bossing": steps})) == set()


@pytest.mark.parametrize(
    ("text", "expected"),
    [("Fire-Infused", True), ("uninfused", False), ("Non-infused", False), ("no shock, infusions or charges", False),
     ("no Shock, every Comet infused", True), ("infusion off", False), ("without charges; infusion active", True)],
)
def test_negated_conditions_are_not_claims(text: str, expected: bool) -> None:
    infusion = next(f for f in _FAMILIES if f.key == "infusion")
    assert _asserts(text, infusion.text) is expected


def test_real_schema_round_trip() -> None:
    spec = BuildGuideSpec.model_validate({
        "slug": "s", "title": "t", "base_class": "Witch", "ascendancy": "Lich",
        "stages": [{"stage_id": "a", "label": "A", "level_range": "1", "stage_type": "endgame"}],
    })
    assert _codes(spec, "error") == set()


@pytest.fixture(scope="module")
def viewer_html(tmp_path_factory: pytest.TempPathFactory) -> str:
    sys.path.insert(0, str(SCRIPTS_DIR))
    try:
        import build_pages_viewer
    finally:
        sys.path.remove(str(SCRIPTS_DIR))
    return build_pages_viewer._build_index_html(tmp_path_factory.mktemp("docs")).read_text(encoding="utf-8")


def test_viewer_passes_the_new_fields_to_the_engine(viewer_html: str) -> None:
    for token in ("damage_profiles", "mechanic_upkeep", "simulation_only", ".map(normalizeStage)", "normalizeFindings(spec.validation_findings)"):
        assert token in viewer_html
    assert '<div class="stat-k">Effective DPS</div>' not in viewer_html


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_viewer_script_parses_and_normalizes_untrusted_fields(viewer_html: str, tmp_path: Path) -> None:
    script = re.findall(r"<script>(.*?)</script>", viewer_html, re.S)[-1]
    full = tmp_path / "viewer.js"
    full.write_text(script, encoding="utf-8")
    subprocess.run(["node", "--check", str(full)], check=True, capture_output=True)

    helpers = script[script.index("function plainText") : script.index("function runGuideEngine")]
    check = tmp_path / "check.js"
    check.write_text(
        helpers
        + """
const st = normalizeStage({ stage_id: "p", damage_profiles: { ordinary: { dps: "<b>9</b>", assumptions: "none" }, buffed: 4, evil: {} },
  mechanic_upkeep: [null, "x", { mechanic: { a: 1 }, action: null }], simulation_only: "yes" });
const htp = normalizeHowToPlay({ mapping: "Cast Comet", bossing: [null, { skill: "Frost Bomb", detail: "Place it.", stages: ["p"], optional: true }] },
  [{ stage_id: "p", label: "Pinnacle" }]);
console.log(JSON.stringify({ st, htp, empty: normalizeStage(null), findings: normalizeFindings([null, { message: "m", severity: "fatal" }]) }));
""",
        encoding="utf-8",
    )
    out = json.loads(subprocess.run(["node", str(check)], check=True, capture_output=True, text=True, encoding="utf-8").stdout)
    assert out["st"]["damage_profiles"] == {
        "ordinary": {"dps": None, "skill": "", "variant": "", "enemy": "", "assumptions": ["none"], "method": ""}
    }
    assert out["st"]["mechanic_upkeep"] == [{"mechanic": "a: 1", "source": "", "action": "action not stated", "when": ""}]
    assert out["st"]["simulation_only"] is False
    assert out["empty"]["damage_profiles"] == {} and out["empty"]["mechanic_upkeep"] == []
    assert out["htp"]["mapping"] == ["Cast Comet"]
    step = out["htp"]["bossing"][0]
    assert (step["detail"], step["stages"], step["optional"]) == ("Place it.", ["p"], True)
    assert out["findings"] == [{"severity": "warning", "code": "", "path": "", "message": "m"}]


def test_flasks_in_a_rotation_are_not_missing_skills() -> None:
    def codes(skill: str) -> set[str]:
        steps = {"mapping": ["Drop Comet on the pack."], "bossing": [{"skill": skill, "detail": "Use it when you drop low."}]}
        return {f["code"] for f in validate_rotations(_guide(_comet_stage(), how_to_play=steps))}

    assert "rotation_skill_not_in_build" not in codes("Life Flask")
    assert "rotation_skill_not_in_build" in codes("Frostbolt")


def test_equal_profiles_are_fine_when_the_guide_says_why() -> None:
    def stage(assumptions: str) -> SimpleNamespace:
        profiles = {k: _profile(4.55) for k in ("ordinary", "buffed", "rotation")}
        for key in ("buffed", "rotation"):
            profiles[key]["assumptions"] = assumptions
        return _comet_stage(damage_profiles=profiles)

    assert "profiles_not_distinct" in _codes(_guide(stage("none")), "error")
    assert "profiles_not_distinct" not in _codes(_guide(stage("No damage buff, same as ordinary")))


def test_damage_may_not_ignore_a_support_that_blocks_the_skill() -> None:
    def codes(dps: float, *supports: str, speed: float = 2.7, assumptions: str = "none") -> set[str]:
        stage = _comet_stage(
            live_stats={"offense": {"combined_dps": 1000.0, "speed": speed, "main_skill_name": "Comet"}, "defense": {"movement_speed_mod": 1.3}},
            skills=[_skill("Comet", *supports)],
            damage_profiles={"ordinary": _profile(dps, assumptions=assumptions), "buffed": _profile(None), "rotation": _profile(None)},
        )
        return _codes(_guide(stage), "error")

    assert "usage_condition_ignored" in codes(1000.0, "Hit and Run")
    assert "usage_condition_ignored" in codes(1000.0, "Hit and Run", assumptions="You keep moving")  # words do not lift the limit
    assert "usage_condition_ignored" not in codes(178.0, "Hit and Run")
    assert "usage_condition_ignored" not in codes(1000.0, "Hit and Run", speed=0.4)
    assert "usage_condition_ignored" not in codes(1000.0, "Cold Mastery")
    assert "usage_condition_ignored" in codes(1000.0, "Combo Finisher I")
    assert "usage_condition_ignored" not in codes(300.0, "Combo Finisher I", assumptions="One use per 6 Combo, 30% of uses")
