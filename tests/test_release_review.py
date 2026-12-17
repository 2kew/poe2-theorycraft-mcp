"""Regressions from the Sol 6.2 release review of 2026-12-16."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import guide_preflight, impale, privacy, rotation_cost, rotation_validation, web_guide
from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
from poe2_mcp.pob_codec import decode_pob_code, encode_pob_code, strip_code_identifiers

DOCS = Path(__file__).resolve().parents[1] / "docs" / "guides"
BOW = "shadow-assassin-poison-leveling"


def _bow() -> BuildGuideSpec:
    return BuildGuideSpec.model_validate(json.loads((DOCS / f"{BOW}.guide.json").read_text(encoding="utf-8"))["spec"])


def _codes(spec: BuildGuideSpec) -> set[str]:
    return {f["code"] for f in guide_preflight.run_preflight(spec) if f["severity"] == "error"}


@pytest.mark.parametrize("secret", ["player@example.com", r"C:\Users\Someone\builds", "/home/someone/x", "SomePlayer#1234", "POESESSID=abc"])
def test_private_data_stops_publishing_and_is_not_repeated(secret: str, tmp_path: Path) -> None:
    for change in ({"author": secret}, {"overview": f"Made by {secret}."}):
        spec = _bow().model_copy(update=change, deep=True)
        found = [f for f in guide_preflight.run_preflight(spec) if f["code"] == "private_data"]
        assert found and all(f["severity"] == "error" and secret not in json.dumps(f) for f in found)
        with pytest.raises(web_guide.GuidePreflightError):
            web_guide.publish_guide(spec, client=None, guides_dir=tmp_path, strict=True)
        assert not list(tmp_path.iterdir())


def test_ordinary_guide_text_is_not_private() -> None:
    assert privacy.kinds_in("Anoint #1: Fear + Guilt. +3 to Level, T15+, 20/20, https://www.pathofexile.com/trade2/search/poe2/x") == []
    for path in DOCS.glob("*.guide.json"):
        assert guide_preflight.check_private_data(BuildGuideSpec.model_validate(json.loads(path.read_text(encoding="utf-8"))["spec"])) == []


def test_notes_and_session_names_do_not_reach_a_shared_guide(tmp_path: Path) -> None:
    spec = _bow()
    xml = decode_pob_code(spec.stages[0].pob_code, allow_remote=False)
    start, end = xml.index("<Notes>"), xml.index("</Notes>")
    noted = encode_pob_code(xml[:start] + "<Notes>meet me at my place" + xml[end:])
    assert "my place" not in decode_pob_code(strip_code_identifiers(noted), allow_remote=False)
    spec.stages[0].build_id = "my_character_name"
    out = web_guide.publish_guide(spec, client=None, guides_dir=tmp_path, strict=False)
    assert all(st.build_id is None for st in decode_guide_share_code(out["share_code"]).stages)
    assert not any("my_character_name" in p.read_text(encoding="utf-8") for p in tmp_path.iterdir() if p.suffix in (".html", ".md", ".json"))


def test_code_without_a_character_is_refused() -> None:
    spec = _bow()
    ours = decode_pob_code(spec.stages[0].pob_code, allow_remote=False)
    first_game = ours.replace("<PathOfBuilding2", "<PathOfBuilding").replace("</PathOfBuilding2>", "</PathOfBuilding>")  # PoB2 refuses it
    for xml in ("<UnrelatedDocument/>", "<PathOfBuilding2><Build level='3'/></PathOfBuilding2>", first_game):
        spec.stages[0].pob_code = encode_pob_code(xml)
        assert "pob_code_invalid" in _codes(spec)


def test_invented_damage_is_refused() -> None:
    assert not {"profile_does_not_add_up", "profile_far_above_pob2"} & _codes(_bow())
    for method, code in ((None, "profile_does_not_add_up"), ("Measured in PoB2", "profile_far_above_pob2")):
        spec = _bow()
        for key in ("ordinary", "buffed"):
            profile = spec.stages[3].damage_profiles[key]
            profile["dps"] = 1_000_000_000
            profile["method"] = method or profile["method"]
        assert code in _codes(spec)


def test_amounts_with_units_add_up() -> None:
    assert [sum(rotation_validation._amounts(m.group())) for m in rotation_validation._SUM_RE.finditer("Hit 1.2m + poison 300k")] == [1_500_000]


def _row(cost: float, seconds: float = 1.0, uses: float = 1) -> dict[str, Any]:
    return {"skill": "A", "uses": uses, "mana_per_use": cost, "seconds": seconds}


def test_mana_is_paid_one_use_at_a_time() -> None:
    assert rotation_cost._pay_for_rounds([_row(60, 2, 2)], 100, 45, 2, 1)[0] == 1  # 100-60+45 = 85, enough for the second
    assert rotation_cost._pay_for_rounds([_row(70)], 100, 10, 3, 500)[:2] == (1, "A")  # 100 - 70 + 30 = 60
    assert rotation_cost._pay_for_rounds([_row(30)], 100, 10, 3, 500)[:2] == (500, "")


def test_a_skill_used_every_second_round_costs_its_full_mana() -> None:
    assert rotation_cost._pay_for_rounds([_row(60, uses=0.5)], 50, 60, 1, 500)[:2] == (0, "A")  # the pool never holds 60
    rounds, _, lowest = rotation_cost._pay_for_rounds([_row(60, uses=0.5)], 100, 10, 3, 500)
    assert (rounds, lowest) == (500, 40)  # 60 back every two rounds
    assert rotation_cost._pay_for_rounds([_row(25, 1, 0.5)], 25, 10, 1, 500)[0] < 5  # a 2-second use fills both rounds: 20 back, 25 spent


def test_glory_limit_must_be_answered_with_glory() -> None:
    spec = _bow()
    spec.stages[3].skills[0].gems = [spec.stages[3].skills[0].gems[0], "Meginord's Pride"]
    limits = rotation_validation._usage_limits()
    if "meginord's pride" not in limits:
        pytest.skip("support not in this database")

    def refused(text: str) -> bool:
        work = copy.deepcopy(spec)
        for profile in work.stages[3].damage_profiles.values():
            profile["assumptions"] = [text]
        return "usage_condition_ignored" in {f["code"] for f in rotation_validation.validate_rotations(work)}

    assert refused("Glory is required when using this skill") and refused("No Glory is necessary, every pack grants Glory")
    assert refused("Needs 30 Glory for each use, earned from packs")  # not how often that is
    assert refused("Needs movement") and refused("No Glory is needed") and refused("Glory is ignored here") and refused("Uses Glory")
    assert not refused("One use every 12 seconds, once Glory is full, without moving")
    assert not refused("Glory does not fill quickly, so this is one use per boss")


def test_hit_without_chaos_gets_nothing_from_spectral_impales() -> None:
    hand = {"hand": "MainHand", "physical": 100.0, "physical_taken": 1.0, "chaos_taken": 1.0, "mitigated_hit": 100.0, "poison_source": 50.0}
    hits = {"hands": [hand], "poison_chance": 100, "poisons_at_once": 1, "poison_magnitude_first": 1, "poison_magnitude_later": 1, "poison_taken": 1, "poison_duration": 4}
    normal = impale.combine([10.0], 10, [4.0], None, hits, True)
    blocked = impale.combine([10.0], 10, [4.0], None, {**hits, "deals_no_chaos": True}, True)
    assert normal["extracted_impales"] > 0 and normal["explosions"] > 0
    assert blocked["extracted_impales"] == blocked["explosions"] == 0 and blocked["poison"] < normal["poison"]


def test_step_for_a_stage_that_does_not_exist_is_an_error() -> None:
    spec = _bow()
    spec.how_to_play["mapping"] = [{"skill": "Poisonburst Arrow", "detail": "Shoot.", "stages": ["Act 22"]}, *spec.how_to_play["mapping"]]
    assert "rotation_stage_unknown" in _codes(spec)


def test_a_scenario_cannot_vouch_for_invented_damage() -> None:
    spec = _bow()
    spec.stages[3].damage_profiles["ordinary"].update(dps=1_000_000_000, method="Measured in PoB2")
    spec.stages[3].scenarios = {"boss_sustained": {"combined_dps": 1_000_000_000}}
    assert {"profile_far_above_pob2", "scenario_far_above_pob2"} <= _codes(spec)
    campaign = _bow()
    campaign.stages[0].damage_profiles = {}  # the page then shows the scenario figure
    campaign.stages[0].scenarios = {"mapping": {"combined_dps": 1_000_000_000}}
    assert "scenario_far_above_pob2" in _codes(campaign)


def test_one_mistyped_stage_in_a_list_is_an_error() -> None:
    spec = _bow()
    spec.how_to_play["bossing"].append({"skill": "Gas Arrow", "detail": "Fire it.", "stages": [spec.stages[0].stage_id, "Act 22"]})
    assert "rotation_stage_unknown" in _codes(spec)


class _NoSessions:
    def call(self, method: str, **_: Any) -> Any:
        raise RuntimeError("Unknown build_id")


def test_notes_about_a_guide_do_not_name_its_owner() -> None:
    spec = _bow()
    spec.stages[0].build_id = "my_character_name"
    _, findings = web_guide._hydrate_guide(spec, _NoSessions())  # type: ignore[arg-type]
    assert "build_not_in_session" in {f["code"] for f in findings} and "my_character_name" not in json.dumps(findings)

    spec.validation_findings = [{"severity": "warning", "code": "x", "path": "guide", "message": r"Failed in C:\Users\Someone\builds", "player": ""}]
    spec.validation_findings.append({"severity": "warning", "code": "y", "path": "guide", "message": "Fine", "repair": "Mail player@example.com"})
    shared = web_guide.public_copy(spec).model_dump_json()
    assert "player@example.com" not in shared and '"Fine"' in shared
    assert "my_character_name" not in shared and "Someone" not in shared
    assert spec.stages[0].build_id == "my_character_name"  # the author's own copy keeps it


def test_private_name_of_a_field_is_not_repeated() -> None:
    found = privacy.scan({"live_stats": {"player@example.com": {"note": "player@example.com"}}})
    assert found and "player@example.com" not in json.dumps(found)


@pytest.mark.parametrize("link", ["https://pobb.in/abc?by=player@example.com", "https://example.com/x?by=player%40example.com", "https://poe.ninja/poe2/profile/SomePlayer-1234/character/Doom"])
def test_build_links_are_checked_for_private_data(link: str) -> None:
    spec = _bow()
    spec.stages[0].pob_code = link
    assert "private_data" in _codes(spec)
