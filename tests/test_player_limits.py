"""Player limits: strict normalization, per-setup checks against PoB2 stats, and whole-guide budget and level checks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from poe2_mcp.guide_schema import BuildGuideSpec, ProgressionStageSpec
from poe2_mcp.player_limits import (
    check_guide_limits,
    check_limits,
    normalize_limits,
    rotation_buttons,
    stage_level,
    stats_buttons,
)

SAMPLE = Path(__file__).resolve().parents[1] / "guides" / "players-army-18dec.guide.json"


def _gem(name: str, *, support: bool = False, label: str = "", effect: str = "") -> dict[str, Any]:
    return {"name": name, "support": support, "enabled": True, "stat_set_label": label or name, "granted_effect_id": effect or f"{name.replace(' ', '')}Player"}


def _group(name: str, *supports: str, spirit: float | None = None, minion: bool = False, **extra: Any) -> dict[str, Any]:
    gems = [_gem(name, label="Minion Info" if minion else "", effect=f"Summon{name.replace(' ', '')}Player" if minion else "")]
    gems += [_gem(s, support=True) for s in supports]
    group: dict[str, Any] = {"enabled": True, "gems": gems, **extra}
    if spirit is not None:
        group["spirit_reserved"] = spirit
    return group


def _stats(level: int = 60, reserved: float = 30, skills: list[dict[str, Any]] | None = None, equipment: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "character": {"level": level},
        "defense": {"spirit": 100, "spirit_reserved": reserved, "spirit_unreserved": 100 - reserved},
        "skills": skills if skills is not None else [_group("Lightning Arrow", "Pierce"), _group("Herald of Thunder", spirit=30)],
        "equipment": equipment if equipment is not None else {"Weapon 1": {"name": "Storm Bow", "rarity": "RARE"}},
    }


def _codes(findings: list[dict[str, Any]]) -> list[str]:
    return [f["code"] for f in findings]


def _stage(stage_id: str = "maps", level: int = 60, **kw: Any) -> ProgressionStageSpec:
    kw.setdefault("live_stats", {"character": {"level": level}})
    return ProgressionStageSpec(stage_id=stage_id, label=stage_id.title(), level_range=f"Lv {level}", stage_type="early_maps", **kw)


def _spec(stages: list[Any], limits: dict[str, Any] | None = None, how: dict[str, Any] | None = None) -> Any:
    """A real BuildGuideSpec plus the fields the schema will gain (player_limits, stage purchases)."""
    spec = BuildGuideSpec(slug="t", title="T", base_class="Ranger", ascendancy="Deadeye", how_to_play=how or {})
    return SimpleNamespace(**{**dict(spec), "stages": stages, "player_limits": limits})


def _finding_shape(findings: list[dict[str, Any]]) -> None:
    for f in findings:
        assert set(f) == {"severity", "code", "path", "message", "repair"}
        assert f["severity"] in ("error", "warning") and f["message"] and f["repair"]


# ---------------------------------------------------------------- normalize_limits


def test_normalize_absent_and_none_values() -> None:
    assert normalize_limits(None) == {}
    assert normalize_limits({}) == {}
    assert normalize_limits({"level": None, "no_swap": None}) == {}


def test_normalize_keeps_only_given_keys() -> None:
    out = normalize_limits({"level": 60, "spirit": 100, "max_buttons": 3.0, "no_swap": False, "no_uniques": True, "self_found": True, "total_exalted": 12.5})
    assert out == {"level": 60, "spirit": 100, "max_buttons": 3, "no_swap": False, "no_uniques": True, "self_found": True, "total_exalted": 12.5}
    assert isinstance(out["max_buttons"], int)
    assert normalize_limits(out) == out  # idempotent


@pytest.mark.parametrize(
    "limits",
    [
        [],
        "level 60",
        {"levels": 60},
        {"budget": 5},
        {"level": True},
        {"level": "60"},
        {"level": 60.5},
        {"level": 0},
        {"level": 101},
        {"spirit": -1},
        {"spirit": "100"},
        {"spirit": False},
        {"spirit": float("nan")},
        {"max_buttons": 0},
        {"max_buttons": 2.5},
        {"max_buttons": True},
        {"no_swap": 1},
        {"no_uniques": "yes"},
        {"self_found": 0},
        {"total_exalted": -0.1},
        {"total_exalted": float("inf")},
        {"total_exalted": "10"},
    ],
)
def test_normalize_rejects_invalid(limits: Any) -> None:
    with pytest.raises(ValueError):
        normalize_limits(limits)


# ---------------------------------------------------------------- check_limits


def test_no_limits_no_findings() -> None:
    assert check_limits({}, None, _stats()) == []
    assert check_limits(None, None, _stats()) == []  # type: ignore[arg-type]


def test_invalid_limits_reported_not_raised() -> None:
    out = check_limits({"spirit": "lots"}, None, _stats())
    assert _codes(out) == ["player_limits_invalid"]
    _finding_shape(out)


def test_draft_level_mismatch_is_error() -> None:
    out = check_limits({"level": 60}, None, _stats(level=58))
    assert _codes(out) == ["limit_level_mismatch"]
    assert check_limits({"level": 60}, None, _stats(level=60)) == []


def test_guide_stage_at_other_level_skips_character_limits() -> None:
    spec = _spec([])
    stats = _stats(level=80, reserved=90)
    assert check_limits({"level": 60, "spirit": 40, "no_uniques": True}, _stage(level=80), stats, spec=spec) == []
    out = check_limits({"level": 80, "spirit": 40}, _stage(level=80), stats, spec=spec)
    assert _codes(out) == ["limit_spirit_exceeded"]


def test_spirit_is_reservation_not_available() -> None:
    assert check_limits({"spirit": 30}, None, _stats(reserved=30)) == []
    out = check_limits({"spirit": 29}, None, _stats(reserved=30), path="stages[1]")
    assert _codes(out) == ["limit_spirit_exceeded"]
    assert out[0]["path"] == "stages[1].live_stats.defense.spirit_reserved"
    _finding_shape(out)
    # available Spirit far above the limit is fine as long as reservation stays under it
    rich = _stats(reserved=20)
    rich["defense"]["spirit"] = 500
    assert check_limits({"spirit": 25}, None, rich) == []


def test_spirit_falls_back_to_skill_reservations() -> None:
    stats = _stats(skills=[_group("Herald of Ice", spirit=30), _group("Archmage", spirit=60)])
    del stats["defense"]["spirit_reserved"]
    assert _codes(check_limits({"spirit": 80}, None, stats)) == ["limit_spirit_exceeded"]
    stats["skills"] = [_group("Spark")]
    assert _codes(check_limits({"spirit": 80}, None, stats)) == ["limit_spirit_unverified"]


def test_a_placed_totem_is_a_button_and_a_skill_a_passive_brings_along_is_not() -> None:
    skills = [_group("Spell Totem", spirit=75, is_main=True), _group("Ember Fusillade", "Ignite III"), {**_group("Temporal Rift"), "granted": True}]
    assert stats_buttons(_stats(skills=skills)) == ["Spell Totem", "Ember Fusillade"]


def test_buttons_from_stats_skip_persistent_minion_triggered_and_default_attacks() -> None:
    skills = [
        _group("Spark", "Pierce", is_main=True),
        _group("Frost Wall"),
        _group("Herald of Ice", spirit=30),
        _group("Skeletal Warrior", minion=True),
        _group("Cast on Critical", "Comet"),
        _group("Dagger Stab", slot="Weapon 1"),
        {"enabled": False, "gems": [_gem("Flame Wall")]},
    ]
    assert stats_buttons(_stats(skills=skills)) == ["Spark", "Frost Wall"]
    assert check_limits({"max_buttons": 2}, None, _stats(skills=skills)) == []
    out = check_limits({"max_buttons": 1}, None, _stats(skills=skills))
    assert _codes(out) == ["limit_buttons_exceeded"] and "Spark" in out[0]["message"]


def test_buttons_from_rotation_exclude_optional_and_minions_but_count_commands() -> None:
    stage = _stage(skills=[
        {"label": "Brutes", "gems": ["Skeletal Brute"], "spirit_cost": 50, "role": "Main"},
        {"label": "Snipers", "gems": ["Skeletal Sniper"], "role": "Minion"},
        {"label": "Offering", "gems": ["Pain Offering"], "role": "Minion buff"},
        {"label": "Curse", "gems": ["Elemental Weakness"], "role": "Curse"},
    ])
    how = {
        "mapping": [
            {"skill": "Skeletal Brute", "detail": "Summon once per map.", "stages": ["maps"]},
            {"skill": "Pain Offering", "detail": "Press as a fight starts."},
            {"skill": "Elemental Weakness", "detail": "Only on rares.", "optional": True},
            {"skill": "Life Flask", "detail": "Drink when low."},
            {"skill": "Frost Bomb", "detail": "Not this stage.", "stages": ["other"]},
        ],
        "bossing": [
            {"skill": "Elemental Weakness", "detail": "Curse the boss."},
            {"skill": "Skeletal Sniper", "detail": "Command them to fire a gas arrow at the boss."},
        ],
    }
    spec = _spec([stage], how=how)
    buttons, written = rotation_buttons(spec, stage, _stats(skills=[]))
    assert written and sorted(buttons) == ["Elemental Weakness", "Pain Offering", "Skeletal Sniper"]
    assert check_limits({"max_buttons": 3}, stage, _stats(), spec=spec) == []
    out = check_limits({"max_buttons": 2}, stage, _stats(), spec=spec)
    assert _codes(out) == ["limit_buttons_exceeded"] and out[0]["path"] == "how_to_play"


def test_no_swap_flags_set_two_skills_and_steps() -> None:
    skills = [
        _group("Viper Strike", "Momentum", weapon_set=2),
        _group("Dagger Stab", slot="Weapon 1 Swap", weapon_set=2),  # the swap weapon's own attack is not a choice
        _group("Whirling Blades", weapon_set=1),
    ]
    stage = _stage(skills=[{"label": "Finisher (Set 2)", "gems": ["Viper Strike"], "weapon_set": "Set 2"},
                           {"label": "Clear", "gems": ["Ice Shot"], "weapon_set": "Set 2"}],
                   weapon_set_2=[123])
    how = {"bossing": [{"skill": "Viper Strike", "weapon_set": "Set 2", "detail": "Strike."},
                       {"skill": "Whirling Blades", "weapon_set": "Both", "detail": "Dash."}],
           "mapping": [{"skill": "Ice Shot", "weapon_set": "Set 2", "optional": True, "detail": "Rares."}]}
    out = check_limits({"no_swap": True}, stage, _stats(skills=skills), spec=_spec([stage], how=how))
    _finding_shape(out)
    by_path = {(f["code"], f["path"], f["severity"]) for f in out}
    assert ("limit_swap_used", "stage.skills", "error") in by_path  # Viper Strike from stats, not repeated from the stage list
    assert ("limit_swap_used", "stage.skills[1].weapon_set", "error") in by_path
    assert ("limit_swap_passives", "stage.weapon_set_2", "warning") in by_path
    numeric = _spec([stage], how={"bossing": [{"skill": "Ice Shot", "weapon_set": 2}]})
    assert any(f["code"] == "limit_swap_used" and "bossing[0]" in f["path"] and f["severity"] == "error"
               for f in check_limits({"no_swap": True}, stage, _stats(), spec=numeric))
    assert ("limit_swap_used", "how_to_play.bossing[0]", "error") in by_path
    assert ("limit_swap_used", "how_to_play.mapping[0]", "warning") in by_path
    assert len([f for f in out if f["path"] == "stage.skills"]) == 1
    assert check_limits({"no_swap": False}, stage, _stats(skills=skills), spec=_spec([stage], how=how)) == []
    assert check_limits({"no_swap": True}, None, _stats()) == []


def test_no_uniques_flags_equipment_and_suggestions() -> None:
    equipment = {"Helmet": {"name": "Crown of Eyes", "rarity": "UNIQUE"}, "Boots": {"name": "Rare Boots", "rarity": "RARE"}}
    stage = _stage(gear_priorities=[{"slot": "Amulet", "unique_option": "Astramentis"}, {"slot": "Ring"}])
    out = check_limits({"no_uniques": True}, stage, _stats(equipment=equipment), spec=_spec([stage]))
    assert sorted((f["code"], f["path"]) for f in out) == [
        ("limit_unique_suggested", "stage.gear_priorities[0].unique_option"),
        ("limit_unique_used", "stage.live_stats.equipment.Helmet"),
    ]
    assert check_limits({"no_uniques": True}, None, _stats()) == []


def test_guide_limits_ignored_by_check_limits() -> None:
    assert check_limits({"self_found": True, "total_exalted": 0}, None, _stats()) == []


# ---------------------------------------------------------------- check_guide_limits


def test_guide_without_limits_is_quiet() -> None:
    assert check_guide_limits(_spec([_stage()])) == []
    assert check_guide_limits(BuildGuideSpec(slug="t", title="T", base_class="Ranger", ascendancy="Deadeye")) == []


def test_guide_invalid_limits_reported() -> None:
    assert _codes(check_guide_limits(_spec([_stage()], {"level": "sixty"}))) == ["player_limits_invalid"]


def test_guide_needs_one_checkpoint_at_level() -> None:
    early, exact, later = _stage("early", 40), _stage("exact", 60), _stage("later", 90)
    assert check_guide_limits(_spec([early, exact, later], {"level": 60})) == []
    out = check_guide_limits(_spec([early, later], {"level": 60}))
    assert _codes(out) == ["limit_level_missing"] and "40, 90" in out[0]["message"]
    # without saved stats the top of the level range is the checkpoint
    bare = ProgressionStageSpec(stage_id="b", label="B", level_range="Lv 55-60")
    assert stage_level(bare) == 60
    assert check_guide_limits(_spec([bare], {"level": 60})) == []


def test_budget_per_complete_setup() -> None:
    cheap = _stage("cheap")
    cheap_d = {**dict(cheap), "purchases": [{"item": "Bow", "cost_exalted": 4, "quantity": 2}, {"item": "Ring", "cost_exalted": 2}]}
    dear_d = {**dict(_stage("dear")), "purchases": [{"item": "Amulet", "cost_exalted": 11}]}
    stages = [SimpleNamespace(**cheap_d), SimpleNamespace(**dear_d)]
    out = check_guide_limits(_spec(stages, {"total_exalted": 10}))
    _finding_shape(out)
    assert [(f["code"], f["path"]) for f in out] == [("limit_budget_exceeded", "stages[1].purchases")]
    assert "11 exalted" in out[0]["message"] and "not a market price guarantee" in out[0]["message"]


def test_budget_unverified_warnings() -> None:
    none_listed = _stage("a")
    unpriced = SimpleNamespace(**{**dict(_stage("b")), "purchases": [{"item": "Bow"}, {"item": "Ring", "cost_exalted": 3}]})
    out = check_guide_limits(_spec([none_listed, unpriced], {"total_exalted": 10}))
    assert [(f["severity"], f["code"], f["path"]) for f in out] == [
        ("warning", "limit_budget_unverified", "stages[0].purchases"),
        ("warning", "limit_budget_unverified", "stages[1].purchases"),
    ]
    assert "Bow" in out[1]["message"]


def test_invalid_price_claims_are_errors() -> None:
    bad = SimpleNamespace(**{**dict(_stage()), "purchases": [
        {"item": "Bow", "cost_exalted": -1},
        {"item": "Ring", "cost_exalted": "5"},
        {"item": "Belt", "cost_exalted": True},
        {"item": "Gem", "cost_exalted": 1, "quantity": 0},
        {"item": "", "cost_exalted": 1},
        "Amulet for 3ex",
        {"item": "Boots", "cost_exalted": 1, "note": "x"},
    ]})
    out = check_guide_limits(_spec([bad], {"total_exalted": 50}))
    codes = [(f["code"], f["path"]) for f in out]
    assert ("purchase_price_invalid", "stages[0].purchases[0].cost_exalted") in codes
    assert ("purchase_price_invalid", "stages[0].purchases[1].cost_exalted") in codes
    assert ("purchase_price_invalid", "stages[0].purchases[2].cost_exalted") in codes
    assert ("purchase_price_invalid", "stages[0].purchases[3].quantity") in codes
    assert ("purchase_invalid", "stages[0].purchases[4].item") in codes
    assert ("purchase_invalid", "stages[0].purchases[5]") in codes
    assert ("purchase_unknown_field", "stages[0].purchases[6]") in codes
    assert all(f["severity"] == "error" for f in out if f["code"] != "purchase_unknown_field")
    # malformed price claims are reported even without player limits
    assert any(f["code"] == "purchase_price_invalid" for f in check_guide_limits(_spec([bad])))


def test_self_found_forbids_purchases() -> None:
    buys = SimpleNamespace(**{**dict(_stage("buys")), "purchases": [{"item": "Bow", "cost_exalted": 0}]})
    out = check_guide_limits(_spec([_stage("ok"), buys], {"self_found": True, "total_exalted": 0}))
    assert [(f["code"], f["path"]) for f in out] == [("limit_self_found_purchase", "stages[1].purchases[0]")]


# ---------------------------------------------------------------- local sample guide (read only)


@pytest.mark.skipif(not SAMPLE.exists(), reason="local sample guide not present")
def test_sample_players_army_guide() -> None:
    raw = json.loads(SAMPLE.read_text(encoding="utf-8"))["spec"]
    spec = BuildGuideSpec.model_validate(raw)
    stage = spec.stages[0]
    stats = stage.live_stats
    assert stage_level(stage) == 75
    buttons, written = rotation_buttons(spec, stage, stats)
    assert written and sorted(buttons) == ["Elemental Weakness", "Pain Offering"]
    limits = {"level": 75, "spirit": 86, "max_buttons": 2, "no_swap": True, "no_uniques": True}
    assert check_limits(limits, stage, stats, spec=spec, path="stages[0]") == []
    tight = check_limits({**limits, "spirit": 80, "max_buttons": 1}, stage, stats, spec=spec, path="stages[0]")
    assert sorted(_codes(tight)) == ["limit_buttons_exceeded", "limit_spirit_exceeded"]
    guide = SimpleNamespace(**{**dict(spec), "player_limits": {"level": 75, "total_exalted": 20}})
    assert _codes(check_guide_limits(guide)) == ["limit_budget_unverified"]
    guide.player_limits = {"level": 70}
    assert _codes(check_guide_limits(guide)) == ["limit_level_missing"]
