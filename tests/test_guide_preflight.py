"""Guide preflight: actionable errors, refusal before writing, labeled damage, and simulation-only marking."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import guide_preflight, server, web_guide
from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code, encode_guide_share_code, encode_guide_view_code
from poe2_mcp.pob_codec import encode_pob_code

XML = "<PathOfBuilding2><Build className='Shadow' level='20'/></PathOfBuilding2>"


def _finding(severity: str, code: str, path: str = "", message: str = "msg") -> dict[str, str]:
    return {"severity": severity, "code": code, "path": path, "message": message}


@pytest.fixture(autouse=True)
def validators(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, str]]]:
    """Stand in for the sibling validator modules so these tests cover only the preflight wiring."""
    results: dict[str, list[dict[str, str]]] = {"gear": [], "item": [], "progression": [], "rotation": []}

    def install(module: str, **funcs: Any) -> None:
        mod = types.ModuleType(module)
        for name, func in funcs.items():
            setattr(mod, name, func)
        monkeypatch.setitem(sys.modules, module, mod)

    install(
        "poe2_mcp.gear_validation",
        validate_gear=lambda code: [dict(f) for f in results["gear"]],
        validate_item=lambda raw: [dict(f) for f in results["item"]],
    )
    install("poe2_mcp.progression_validation", validate_progression=lambda spec: [dict(f) for f in results["progression"]])
    install("poe2_mcp.rotation_validation", validate_rotations=lambda spec: [dict(f) for f in results["rotation"]])
    # These guides are one tiny stage on purpose.
    monkeypatch.setattr("poe2_mcp.guide_preflight.check_finished", lambda spec: [])
    return results


class FakeClient:
    def __init__(self, offense: dict[str, Any] | None = None, fail: bool = False) -> None:
        self.offense = {"combined_dps": 1500.0, "total_dps": 2700.0} if offense is None else offense
        self.fail = fail
        self.calls: list[str] = []

    def call(self, action: str, **_: Any) -> dict[str, Any]:
        self.calls.append(action)
        if self.fail:
            raise RuntimeError("unknown build")
        return {
            "build_id": "b1",
            "xml": XML,
            "pob_code": encode_pob_code(XML),
            "stats": {
                "character": {"level": 20},
                "offense": self.offense,
                "defense": {"life": 500},
                "attributes": {},
                "skills": [],
                "equipment": {},
                "warnings": [],
            },
        }


def _profile(dps: Any = 1200.0) -> dict[str, Any]:
    return {
        "dps": dps,
        "skill": "Comet",
        "variant": "uninfused",
        "enemy": "Pinnacle boss",
        "assumptions": ["no Shock"],
        "method": "PoB2 combined_dps",
    }


def _guide(**stage: Any) -> dict[str, Any]:
    return {
        "slug": "preflight-test",
        "title": "Preflight Test",
        "core_mechanic": "Cast Comet.",
        "base_class": "Sorceress",
        "ascendancy": "Stormweaver",
        "how_to_play": {
            "mapping": [{"skill": "Comet", "detail": "Cast."}],
            "bossing": [{"skill": "Comet", "detail": "Cast."}, {"skill": "Frost Wall", "detail": "Block.", "optional": True}],
        },
        "stages": [
            {
                "stage_id": "act1",
                "label": "Act 1",
                "level_range": "Lv 1-20",
                "stage_type": "campaign_early",
                "build_id": "b1",
                "skills": [{"label": "Main", "gems": ["Comet"]}, {"label": "Wall", "gems": ["Frost Wall"]}],
                "damage_profiles": {"ordinary": _profile()},
                "mechanic_upkeep": [
                    {"mechanic": "Exposure", "source": "Frost Bomb", "action": "Cast Frost Bomb", "when": "every 8 s"}
                ],
                "leveling_steps": [
                    {"id": "s1", "level": "Lv 1-5", "headline": "Start", "gem_levels": {"Comet": 3}, "gear_bases": ["Withered Wand"]}
                ],
                **stage,
            }
        ],
    }


def _codes(report: dict[str, Any], key: str = "errors") -> set[str]:
    return {f["code"] for f in report[key]}


@pytest.mark.parametrize("kind", ["leveling", "endgame"])
def test_template_matches_schema_but_cannot_be_published_unfilled(kind: str, tmp_path: Path) -> None:
    help_ = guide_preflight.schema_help(kind, include_json_schema=True)
    assert {"total_divines", "total_exalted"} <= set(help_["accepted_values"]["player_limits"])
    assert {"cost_divines", "cost_exalted"} <= set(help_["accepted_values"]["purchases fields"])
    spec, found = guide_preflight.parse_guide_spec(help_["template"])
    assert spec is not None and found == []
    assert "properties" in help_["json_schema"]
    client = FakeClient()
    report = web_guide.validate_guide(help_["template"], client=client)
    assert _codes(report) == {"template_placeholder"}
    assert client.calls == []  # a marker never reaches PoB2
    with pytest.raises(guide_preflight.GuidePreflightError):
        web_guide.publish_guide(spec, client=client, guides_dir=tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_example_guide_is_valid() -> None:
    spec, found = guide_preflight.parse_guide_spec(guide_preflight._EXAMPLE_GUIDE)
    assert spec is not None and found == []
    assert guide_preflight.check_authored_fields(spec) == []


def test_unknown_template_kind_names_the_choices() -> None:
    with pytest.raises(ValueError, match="leveling"):
        guide_preflight.guide_template("maps")


def test_schema_errors_have_paths_and_examples() -> None:
    raw = _guide()
    raw["stages"][0]["skills"][0]["gems"] = "Comet"
    raw["stages"][0]["leveling_steps"][0]["gem_levels"] = {"Comet": "three"}
    raw["stages"][0]["damage_profile"] = {}
    del raw["title"]
    spec, found = guide_preflight.parse_guide_spec(raw)
    assert spec is None
    by_path = {f["path"]: f for f in found}
    assert by_path["stages[0].skills[0].gems"]["example"] == ["Frostbolt", "Cold Penetration"]
    assert by_path["stages[0].leveling_steps[0].gem_levels.Comet"]["example"] == 1
    assert by_path["title"]["example"]
    assert by_path["stages[0].damage_profile"]["severity"] == "warning"
    assert "damage_profiles" in by_path["stages[0].damage_profile"]["message"]


@pytest.mark.parametrize("dps", [0, -5, "1200", True, float("nan")])
def test_meaningless_dps_is_an_error(dps: Any) -> None:
    report = web_guide.validate_guide(_guide(damage_profiles={"ordinary": _profile(dps)}), client=FakeClient())
    assert [f["path"] for f in report["errors"]] == ["stages[0].damage_profiles.ordinary.dps"]


def test_damage_and_upkeep_need_every_label() -> None:
    prof = _profile()
    del prof["enemy"]
    raw = _guide(
        damage_profiles={"ordinary": prof, "burst": _profile()},
        mechanic_upkeep=[{"mechanic": "Shock", "source": "", "action": "Hit", "when": "always"}],
    )
    report = web_guide.validate_guide(raw, client=FakeClient())
    assert {f["path"] for f in report["errors"]} == {
        "stages[0].damage_profiles.ordinary.enemy",
        "stages[0].damage_profiles.burst",
        "stages[0].mechanic_upkeep[0].source",
    }


def test_validate_only_writes_nothing_and_leaves_input_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_write(*_: Any, **__: Any) -> None:
        raise AssertionError("validate_guide wrote a file")

    monkeypatch.setattr(Path, "write_text", no_write)
    spec = BuildGuideSpec.model_validate(_guide())
    before = spec.model_dump()
    report = web_guide.validate_guide(spec, client=FakeClient())
    assert report["ok"], report["errors"]
    assert report["files_written"] is False
    assert spec.model_dump() == before


def test_checks_see_hydrated_code_and_errors_refuse_before_writing(validators: dict[str, list[Any]], tmp_path: Path) -> None:
    validators["gear"] = [_finding("error", "affix_unobtainable", "Weapon 1", "+5 cannot roll")]
    validators["progression"] = [_finding("warning", "gem_level_early", "stages[0].leveling_steps[0]")]
    validators["rotation"] = [_finding("error", "weapon_set_mismatch", "stages[0].skills[0]")]
    out = tmp_path / "out"
    with pytest.raises(guide_preflight.GuidePreflightError) as err:
        web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(), guides_dir=out)
    report = err.value.report
    assert _codes(report) == {"affix_unobtainable", "weapon_set_mismatch"}
    assert "gem_level_early" in _codes(report, "warnings")
    gear = next(f for f in report["errors"] if f["code"] == "affix_unobtainable")
    assert gear["path"] == "stages[0].gear.Weapon 1"
    assert "simulation_only" in gear["repair"]
    assert not out.exists()


def test_simulation_only_allows_gear_and_marks_outputs(validators: dict[str, list[Any]], tmp_path: Path) -> None:
    validators["gear"] = [_finding("error", "affix_unobtainable", "Weapon 1", "+5 cannot roll")]
    spec = BuildGuideSpec.model_validate(_guide(simulation_only=True))
    pub = web_guide.publish_guide(spec, client=FakeClient(), guides_dir=tmp_path)
    assert pub["published"] and pub["validation"]["ok"]
    md = Path(pub["md_path"]).read_text(encoding="utf-8")
    html = Path(pub["html_path"]).read_text(encoding="utf-8")
    assert "[SIMULATION ONLY]" in md and "Simulation only: +5 cannot roll" in md
    assert '"simulation_only":true' in html.replace(": ", ":")
    assert "Simulation only: +5 cannot roll" in html
    assert "renderNoticesHtml(st)" in html

    # It excuses gear, not a bad rotation.
    validators["rotation"] = [_finding("error", "weapon_set_mismatch")]
    with pytest.raises(guide_preflight.GuidePreflightError):
        web_guide.publish_guide(spec, client=FakeClient(), guides_dir=tmp_path)


def test_published_outputs_show_new_fields_and_share_codes_keep_them(validators: dict[str, list[Any]], tmp_path: Path) -> None:
    validators["progression"] = [_finding("warning", "gem_level_early", "stages[0]", "Comet needs level 9")]
    raw = _guide(damage_profiles={"ordinary": _profile(), "rotation": _profile(None)})
    spec = BuildGuideSpec.model_validate(raw)
    pub = web_guide.publish_guide(spec, client=FakeClient(), guides_dir=tmp_path)
    md = Path(pub["md_path"]).read_text(encoding="utf-8")
    # The author's 1,200 differs from the 1,500 measured by FakeClient.
    assert "**Ordinary (not verified: PoB2's saved numbers for this stage do not include it):** `1,200.0` DPS — Comet, uninfused vs Pinnacle boss" in md
    assert "**Rotation:** not modeled" in md
    assert "**Exposure:** Cast Frost Bomb (every 8 s). Source: Frost Bomb" in md
    assert "Gem levels at step start: Comet 3" in md
    assert "Wearing at step start: Withered Wand" in md
    assert "Comet needs level 9" in md
    assert "PoB2 Damage Metrics" not in md  # one labeled number, not a second unlabeled one
    for path in ("html_path", "embed_html_path"):
        text = Path(pub[path]).read_text(encoding="utf-8")
        assert "Comet needs level 9" in text and "Withered Wand" in text and "no Shock" in text

    for code in (encode_guide_share_code(spec), encode_guide_view_code(spec)):
        st = decode_guide_share_code(code).stages[0]
        assert st.damage_profiles["ordinary"] == raw["stages"][0]["damage_profiles"]["ordinary"]
        assert "rotation" in st.damage_profiles
        assert st.mechanic_upkeep == raw["stages"][0]["mechanic_upkeep"]
        assert st.leveling_steps[0].gem_levels == {"Comet": 3}
        assert st.leveling_steps[0].gear_bases == ["Withered Wand"]
    assert decode_guide_share_code(pub["share_url"]).validation_findings


@pytest.mark.parametrize("measured", [0, 1500])
def test_ordinary_claim_alone_cannot_raise_a_fresh_or_saved_grade(measured: int) -> None:
    spec = BuildGuideSpec.model_validate(_guide(damage_profiles={"ordinary": _profile(900000), "rotation": _profile(None)}))
    web_guide._hydrate_guide(spec, FakeClient(offense={"combined_dps": measured}))
    stage = spec.stages[0]
    audit = stage.feel_audit
    assert audit["dps"]["value"] == measured
    stale = {**audit, "dps": {**audit["dps"], "value": 900000, "graded_value": 900000}}
    corrected = web_guide.confident_audit(stale, stage)
    assert corrected["dps"]["graded_value"] == measured
    assert corrected == web_guide.confident_audit(corrected, stage)
    assert stale["dps"]["value"] == 900000


def test_unmodeled_damage_is_not_printed_as_zero(tmp_path: Path) -> None:
    raw = _guide(damage_profiles={}, scenarios={"mapping": {"combined_dps": 0, "full_dps": 0}})
    pub = web_guide.publish_guide(BuildGuideSpec.model_validate(raw), client=FakeClient(offense={"combined_dps": 0}), guides_dir=tmp_path)
    md = Path(pub["md_path"]).read_text(encoding="utf-8")
    assert "**PoB2 Damage Metrics:** not modeled" in md
    assert "Mapping Clear not modeled" in md
    assert "`0.0`" not in md
    assert "damage_profiles_missing" in _codes(pub["validation"], "warnings")


def test_missing_or_broken_validator_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "poe2_mcp.progression_validation", None)

    def boom(_: Any) -> None:
        raise KeyError("x")

    monkeypatch.setattr(sys.modules["poe2_mcp.rotation_validation"], "validate_rotations", boom)
    report = web_guide.validate_guide(_guide(), client=FakeClient())
    notes = [f for f in report["warnings"] if f["code"] == "check_not_run"]
    assert {f["path"] for f in notes} == {"progression", "rotation"}
    assert report["checks_not_run"] == ["progression", "rotation"] and report["live_checks_run"] is False
    assert any("unverified" in s for s in report["repair_steps"])


def test_stage_type_typo_is_an_error_but_aliases_pass() -> None:
    report = web_guide.validate_guide(_guide(stage_type="endgmae"), client=FakeClient())
    err = next(f for f in report["errors"] if f["code"] == "stage_type_unknown")
    assert err["path"] == "stages[0].stage_type" and "endgame" in err["message"]
    assert web_guide.validate_guide(_guide(stage_type="maps"), client=FakeClient())["ok"]


def test_dead_build_id_is_a_structured_error(tmp_path: Path) -> None:
    report = web_guide.validate_guide(_guide(), client=FakeClient(fail=True))
    err = next(f for f in report["errors"] if f["code"] == "build_export_failed")
    assert err["path"] == "stages[0].build_id" and err["repair"]
    with pytest.raises(guide_preflight.GuidePreflightError):
        web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(fail=True), guides_dir=tmp_path / "o")
    assert not (tmp_path / "o").exists()
    legacy = web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(fail=True),
                                     guides_dir=tmp_path / "legacy", strict=False)
    assert "build_export_failed" in _codes(legacy["validation"], "errors")
    assert "unknown build" in Path(legacy["md_path"]).read_text("utf-8")


def test_old_guide_with_errors_still_imports_and_shows_them(validators: dict[str, list[Any]], tmp_path: Path) -> None:
    validators["progression"] = [_finding("error", "gem_level_too_high", "stages[0]", "Comet needs level 9")]
    old = _guide()
    for new_field in ("damage_profiles", "mechanic_upkeep", "leveling_steps"):
        del old["stages"][0][new_field]
    old["stages"][0]["pob_code"] = encode_pob_code(XML)
    code = encode_guide_share_code(BuildGuideSpec.model_validate(old))
    pub = web_guide.import_guide(code, load_stages_into_pob=False, guides_dir=tmp_path)
    assert pub["published"] and not pub["validation"]["ok"]
    assert "**Problem:** Comet needs level 9" in Path(pub["md_path"]).read_text(encoding="utf-8")


def test_rotation_given_as_one_string_is_one_step(tmp_path: Path) -> None:
    raw = _guide()
    raw["how_to_play"] = {"mapping": "Cast Comet into packs.", "bossing": [{"skill": "Comet", "detail": "Cast.", "stages": ["act1"]}]}
    pub = web_guide.publish_guide(BuildGuideSpec.model_validate(raw), client=FakeClient(), guides_dir=tmp_path)
    md = Path(pub["md_path"]).read_text(encoding="utf-8")
    assert "1. Cast Comet into packs." in md
    assert "1. **Comet**: [Act 1 only] Cast." in md


def test_same_field_is_reported_once(validators: dict[str, list[Any]]) -> None:
    path = "stages[0].damage_profiles.ordinary.dps"
    validators["rotation"] = [_finding("warning", "profile_dps_invalid", path), _finding("error", "upkeep_missing", "stages[0].mechanic_upkeep")]
    report = web_guide.validate_guide(_guide(damage_profiles={"ordinary": _profile(0)}), client=FakeClient())
    assert [f["code"] for f in report["errors"] + report["warnings"] if f["path"] == path] == ["damage_profile_dps_invalid"]
    missing = next(f for f in report["errors"] if f["code"] == "upkeep_missing")
    assert missing["example"][0]["source"] == "Frost Bomb"


def test_offline_rendering_shows_errors_instead_of_refusing(validators: dict[str, list[Any]], tmp_path: Path) -> None:
    validators["rotation"] = [_finding("error", "profiles_missing", "stages[0]", "Label the damage")]
    raw = _guide()
    pub = web_guide.publish_guide(BuildGuideSpec.model_validate(raw), client=None, guides_dir=tmp_path)
    assert not pub["validation"]["ok"]
    assert "**Problem:** Label the damage" in Path(pub["md_path"]).read_text(encoding="utf-8")
    with pytest.raises(guide_preflight.GuidePreflightError):
        web_guide.publish_guide(BuildGuideSpec.model_validate(raw), client=None, guides_dir=tmp_path, strict=True)


def test_optional_steps_do_not_count_as_core_buttons() -> None:
    raw = _guide()
    spec = BuildGuideSpec.model_validate(raw)
    assert web_guide._rotation_buttons(spec, spec.stages[0]) == 1
    del raw["how_to_play"]["bossing"][1]["optional"]
    spec = BuildGuideSpec.model_validate(raw)
    assert web_guide._rotation_buttons(spec, spec.stages[0]) == 2


def test_mcp_tools_return_reports_instead_of_raising(
    validators: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: FakeClient())
    monkeypatch.setattr(web_guide, "GUIDES_DIR", tmp_path)
    assert server.get_guide_template("endgame")["template"]["stages"]
    assert server.publish_build_guide({"slug": "x"})["published"] is False

    validators["gear"] = [_finding("error", "affix_unobtainable")]
    refused = server.publish_build_guide(_guide())
    assert refused["published"] is False and refused["repair_steps"]
    assert list(tmp_path.iterdir()) == []

    validators["gear"] = []
    assert server.validate_build_guide(_guide())["ok"]
    raw = _guide(sumary="typo")
    pub = server.publish_build_guide(raw)
    assert pub["published"] is True
    assert "unknown_field" in _codes(pub["validation"], "warnings")
    assert "sumary" in Path(pub["md_path"]).read_text("utf-8")
    assert server.validate_build_guide(_guide())["live_checks_run"]
    assert not web_guide.validate_guide(_guide(build_id=None))["live_checks_run"]


def test_equip_item_refuses_impossible_gear_unless_simulating(validators: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient()
    monkeypatch.setattr(server, "get_pob_client", lambda: client)
    validators["item"] = [_finding("error", "affix_unobtainable", "line 4")]
    raw = "Rarity: RARE\nX\nWithered Wand"
    refused = server.equip_item("b1", slot_name="Weapon 1", raw_text=raw)
    assert client.calls == [] and refused["equipped"] is False
    assert refused["item_validation"]["findings"][0]["path"] == "line 4"
    res = server.equip_item("b1", slot_name="Weapon 1", raw_text=raw, simulation_only=True)
    assert client.calls == ["equip_item"]
    assert res["item_validation"]["obtainable"] is False
    assert res["item_validation"]["findings"][0]["path"] == "line 4"
    assert "item_validation" not in server.equip_item("b1", slot_name="Weapon 1", unequip=True)


@pytest.mark.parametrize("stage_id", ["/../../escaped", "act:1", "act1/maps", "", "x" * 65])
def test_stage_id_cannot_name_a_path(stage_id: str) -> None:
    report = web_guide.validate_guide(_guide(stage_id=stage_id), client=FakeClient())
    assert "stage_id_invalid" in _codes(report, "errors")


def test_legacy_stage_id_stays_inside_the_builds_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    builds = tmp_path / "a" / "b" / "builds"
    monkeypatch.setattr(web_guide, "USER_POB2_BUILDS_DIR", builds)
    spec = BuildGuideSpec.model_validate(_guide(stage_id="/../../escaped"))
    web_guide.publish_guide(spec, client=FakeClient(), guides_dir=tmp_path / "g", strict=False, save_xml_to_pob2=True)
    assert [p.parent for p in tmp_path.rglob("*.xml")] == [builds]


@pytest.mark.parametrize("field", [{"scenarios": {"mapping": "x"}}, {"how_to_play": {"mapping": 5}}])
def test_misshapen_fields_are_reported_and_keep_the_old_guide(field: dict[str, Any], tmp_path: Path) -> None:
    good = web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(), guides_dir=tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.*")}
    assert Path(good["json_path"]).name in before
    raw = {**_guide(), **field} if "how_to_play" in field else _guide(**field)
    assert web_guide.validate_guide(raw, client=FakeClient())["ok"] is False
    with pytest.raises(guide_preflight.GuidePreflightError):
        web_guide.publish_guide(BuildGuideSpec.model_validate(raw), client=FakeClient(), guides_dir=tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.*")} == before


def test_failed_write_leaves_the_old_guide_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(), guides_dir=tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.glob("*.*")}
    real = Path.write_text

    def full_disk(self: Path, *args: Any, **kwargs: Any) -> int:
        if ".md." in self.name:
            raise OSError("disk full")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", full_disk)
    with pytest.raises(OSError):
        web_guide.publish_guide(BuildGuideSpec.model_validate(_guide()), client=FakeClient(), guides_dir=tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.glob("*.*")} == before


def test_failed_feel_gate_is_a_visible_warning() -> None:
    report = web_guide.validate_guide(_guide(), client=FakeClient(offense={"combined_dps": 1}))
    assert "feel_audit_failed" in _codes(report, "warnings")


def test_saved_guide_can_be_checked_in_a_later_session() -> None:
    class NewSession(FakeClient):
        def call(self, action: str, **_: Any) -> dict[str, Any]:
            raise RuntimeError("Unknown build_id 'b1'. Create or import a build first.")

    live = FakeClient().call("export_build")
    stats = {k: v for k, v in live["stats"].items()}
    report = web_guide.validate_guide(_guide(pob_code=live["pob_code"], live_stats=stats), client=NewSession())
    assert "build_export_failed" not in _codes(report) and "build_not_in_session" in _codes(report, "warnings")
    assert "build_export_failed" in _codes(web_guide.validate_guide(_guide(), client=NewSession()))


def test_damage_gap_examples_fit_the_mechanic_and_pass() -> None:
    """Every error used to show an Impale example, which a Warrior guide cannot use."""
    group = {"mechanic": "Triggered damage", "needs_answer": True, "lines": ["Wave causes Shockwaves from up to 7 Enemies in each Area (Sunder)"]}

    def stage(kind: str, gaps: list[dict[str, Any]]) -> Any:
        return types.SimpleNamespace(
            stage_type=kind, skills=[], damage_profiles={}, damage_gaps=gaps,
            live_stats={"damage_not_counted": {"mechanics": [group]}, "offense": {}},
        )  # fmt: skip

    [error] = guide_preflight.check_damage_gaps(stage("early_maps", []), "stages[0]")
    assert error["severity"] == "error" and error["example"]["mechanic"] == "Triggered damage"
    assert "Impale" not in str(error["example"])
    assert guide_preflight.check_damage_gaps(stage("early_maps", [error["example"]]), "stages[0]") == []
    # While levelling, what a calculator leaves out is advice and not a reason to refuse the guide.
    assert [f["severity"] for f in guide_preflight.check_damage_gaps(stage("campaign_early", []), "stages[0]")] == ["warning"]
