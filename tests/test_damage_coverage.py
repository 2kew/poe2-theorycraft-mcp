"""Damage PoB2 leaves out: it is listed next to the DPS, defined by the game's own rules, and a guide must answer it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from poe2_mcp import damage_coverage, datamine, guide_preflight, impale, keywords, optimizer, server, web_guide
from poe2_mcp.pob_client import PoB2Client

GUIDE = Path(__file__).parents[1] / "docs" / "guides" / "shadow-infiltrator-spectral-impale-dagger.guide.json"


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    code = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][2]["pob_code"]
    client.call("import_build", code_or_xml=code, build_id="inf")
    yield client
    client.close()


def _audit(level: int = 90, **rows: Any) -> dict[str, Any]:
    return {"stats": {"character": {"level": level}, "offense": {"main_socket_group": 1}}, **rows}


def _index(client: PoB2Client, name: str) -> int:
    return next(g["index"] for g in client.call("get_stats", build_id="inf")["stats"]["skills"] if g["gems"][0]["name"] == name)


@pytest.mark.parametrize(
    ("line", "mechanics"),
    [
        ("12% increased Impale Magnitude", ("Impale",)),
        ("Recover 20 Life when you Extract an Impale", ()),
        ("16% increased Damage if your Hits have Extracted Impale in the past 8 seconds", ("Damage",)),
        ("Your Impale explosions apply Neurotoxin", ("Impale", "Neurotoxin")),
        ("1% increased Magnitude of Poison you inflict per Impale on target", ("Poison",)),
        ("Empowers your next 5 Melee Attacks to Trigger Virulent Burst on Hit", ("Triggered damage", "Empowering buffs")),
        ("Hits from Supported Skills inflict 1 Wind Blade", ("Triggered damage",)),
        ("Supported Skills deal 30% more Damage and have 20% increased Cost", ("Damage",)),
        ("Supported Fire Spells consume an Endurance Charge to become Ancestrally Boosted", ("Empowering buffs",)),
        ("Fully Broken Armour you inflict with Supported Skill also increases Cold Damage Taken from Hits", ("Armour Break",)),
        ("15% increased Damage with Ambushing Skills", ("Ambush",)),
        ("Debuffs you inflict have 4% increased Slow Magnitude", ()),
        ("26% increased Charges gained", ()),
    ],
)
def test_lines_are_sorted_by_mechanic(line: str, mechanics: tuple[str, ...]) -> None:
    assert damage_coverage.mechanics_of(line) == mechanics


def test_summary_merges_repeats_and_puts_main_damage_first() -> None:
    side = {"group_index": 2, "gem_name": "Cobra Lash", "line": "Chains +4 times"}
    nodes = [{"node_name": "Impale Magnitude", "line": "12% increased Impale Magnitude"}] * 5
    charm = {"slot": "Charm 1", "item_name": "Charm", "line": "10% increased Damage"}
    out = damage_coverage.summarize(_audit(gems=[side], passives=nodes, items=[charm]))
    assert [(g["mechanic"], g["needs_answer"]) for g in out["mechanics"]] == [("Impale", True), ("Extra hits", False)]
    assert out["mechanics"][0]["lines"] == ["12% increased Impale Magnitude (Impale Magnitude, x5)"]
    assert out["mechanics"][0]["look_up"] == ["Impale"]


def test_every_skill_in_full_dps_needs_an_answer() -> None:
    gem = {"group_index": 2, "gem_name": "Whirling Blades", "line": "Impales on Hit"}
    audit = _audit(gems=[gem])
    audit["stats"]["skills"] = [{"index": 2, "include_in_full_dps": True}]
    assert damage_coverage.summarize(audit)["mechanics"][0]["needs_answer"]


def test_wrapped_item_lines_are_joined() -> None:
    items = [
        {"slot": "Weapon 1", "item_name": "Pledge", "line": "Ambushing Hits with this Weapon inflict Corrupted Blood on"},
        {"slot": "Weapon 1", "item_name": "Pledge", "line": "Hit equal to 25% of Damage dealt"},
    ]
    group = damage_coverage.summarize(_audit(items=items))["mechanics"][0]
    assert group["mechanic"] == "Bleeding"
    assert "inflict Corrupted Blood on Hit equal to 25% of Damage dealt" in group["lines"][0]


@pytest.mark.parametrize(("level", "warned"), [(70, False), (96, True)])
def test_curse_below_its_level_limit_is_called_out(level: int, warned: bool) -> None:
    gem = {"group_index": 1, "gem_name": "Despair", "line": "Does not apply to enemies above level 78"}
    assert bool(damage_coverage.summarize(_audit(level, gems=[gem])).get("counted_but_has_no_effect")) is warned
    low_enemy = _audit(level, gems=[gem], build_context={"enemy_level": 70})
    assert "counted_but_has_no_effect" not in damage_coverage.summarize(low_enemy)


def test_pob_reports_the_despair_limit(pob: PoB2Client) -> None:
    group = _index(pob, "Despair")
    for level, warned in ((17, True), (18, False)):
        pob.call("clone_build", source_build_id="inf", new_build_id="d")
        pob.call("set_skill_group", build_id="d", group_index=group, gems=[{"name": "Despair", "level": level}])
        assert ("counted_but_has_no_effect" in damage_coverage.for_build(pob, "d")) is warned
        pob.call("delete_session", build_id="d")


def test_definitions_come_from_the_game() -> None:
    out = keywords.explain(["Impales", "Neurotoxin", "Surpassing", "made up"])
    assert "stores 30%" in out["definitions"]["Impale"]["definition"]
    assert "Immobilises" in out["definitions"]["Neurotoxin"]["definition"]
    assert "Premitigation" in out["definitions"]["Impale"]["related"]
    assert "made up" in out["not_defined_by_the_game"]
    assert "Surpassing Chance" in out["not_defined_by_the_game"].get("Surpassing", list(out["definitions"]))


def test_local_datamine_replaces_packaged_definitions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {"Id": "Impale", "Term": "Impale", "Definition": "New [Hit|Hits] rule."},
        {"Id": "Old", "Term": "DNT old", "Definition": "x"},
    ]
    monkeypatch.setattr(keywords, "_local_copy", lambda: tmp_path / "keyword_definitions.json")
    try:
        assert datamine.write_keyword_definitions({"keywordpopups": SimpleNamespace(rows=rows)}, tmp_path) == 1
        assert keywords.lookup("impale") == {"term": "Impale", "definition": "New Hits rule.", "related": ["Hit"]}
        assert keywords.lookup("Neurotoxin")
    finally:
        keywords.load_keywords.cache_clear()
        keywords._by_name.cache_clear()


def _stage(gaps: list[dict[str, str]], stage_type: str = "endgame", needs: bool = True, **coverage: Any) -> Any:
    group = {"mechanic": "Impale", "needs_answer": needs, "lines": ["12% increased Impale Magnitude"], "look_up": ["Impale"]}
    live = {"character": {"level": 92}, "damage_not_counted": {"mechanics": [group], **coverage}}
    live["offense"] = {"main_skill_name": "Viper Strike", "combined_dps": 94476.2, "full_dps": 0}
    profiles = {"ordinary": {"dps": 94476, "method": "PoB2"}, "rotation": {"dps": None, "total_damage": [410000, 560000], "method": "Estimate"}}
    return SimpleNamespace(stage_type=stage_type, damage_gaps=gaps, live_stats=live, damage_profiles=profiles)


def test_a_guide_must_answer_each_gap() -> None:
    (error,) = guide_preflight.check_damage_gaps(_stage([]), "stages[0]")
    assert (error["severity"], error["code"]) == ("error", "damage_gap_unanswered")
    assert "stores 30%" in error["rules"]["Impale"]
    assert guide_preflight.check_damage_gaps(_stage([guide_preflight._EXAMPLE_GAP]), "stages[0]") == []
    codes = [f["code"] for f in guide_preflight.check_damage_gaps(_stage([{"mechanic": "Impale"}]), "stages[0]")]
    assert codes == ["damage_gap_incomplete", "damage_gap_unanswered"]


@pytest.mark.parametrize(
    "change",
    [
        {"mechanic": "No Impale"}, {"effect": "N/A"}, {"handled": True}, {"handled": "not modelled"},
        {"counted_in": "yes"}, {"effect": "This sentence says nothing useful"}, {"effect": "Impale Impale Impale Impale"},
        {"handled": "yes yes yes yes"}, {"handled": "Not in any figure, real damage is higher"}, {"adds": None}, {"adds": 0}, {"adds": [5, 1]},
        {"adds": True}, {"counted_in": "buffed"}, {"counted_in": "ordinary"}, {"counted_in": "none"},
        {"counted_in": "none", "adds": None, "handled": "Already included in the ordinary DPS figure"},
        {"counted_in": "none", "adds": None, "handled": "The ordinary figure includes Impale damage already"},
        {"effect": "Impale is not modeled by PoB2 currently", "handled": "Not modeled in PoB2 currently, skipped"},
        {"effect": "Impale is an important mechanic to consider"}, {"handled": "This mechanic should be taken into account"},
    ],
)  # fmt: skip
def test_filler_is_not_an_answer(change: dict[str, Any]) -> None:
    found = guide_preflight.check_damage_gaps(_stage([{**guide_preflight._EXAMPLE_GAP, **change}]), "stages[0]")
    assert "damage_gap_unanswered" in [f["code"] for f in found if f["severity"] == "error"]


@pytest.mark.parametrize("text", ["No Impale extraction or Ambush", "0 Impales on the boss", "Impales are ignored", "Impale damage omitted", "Impale isn't included"])
def test_a_figure_cannot_include_what_its_assumptions_leave_out(text: str) -> None:
    stage = _stage([guide_preflight._EXAMPLE_GAP])
    stage.damage_profiles["rotation"]["assumptions"] = [text]
    (error,) = [f for f in guide_preflight.check_damage_gaps(stage, "s") if f["code"] == "damage_gap_incomplete"]
    assert text in error["message"]


@pytest.mark.parametrize(
    "text",
    [
        "No additional Impales are extracted beyond the base one per hit", "Not all Impales are ripped out", "31 Impales on the boss, not Poisoned yet",
        "Impale extraction is counted and the Ambush bonus is ignored", "Excludes conditional Impale magnitude from Necrosectomy", "Boss is not poisoned before Impale extraction", "No Despair on the boss, 31 Impales", "The boss does not move while Impales build up", "Impales stay on a boss that is not Blinded",
    ],
)  # fmt: skip
def test_honest_assumptions_are_accepted(text: str) -> None:
    stage = _stage([guide_preflight._EXAMPLE_GAP])
    stage.damage_profiles["rotation"]["assumptions"] = [text]
    assert guide_preflight.check_damage_gaps(stage, "s") == []


@pytest.mark.parametrize(
    ("figure", "adds", "ok"),
    [(94576, 100, True), (94476, 1000, False), (94500, 10000, False), (94476.2, 5, False), (110000, 15500, True)],
)
def test_a_small_honest_addition_is_not_mistaken_for_the_pob2_number(figure: float, adds: float, ok: bool) -> None:
    stage = _stage([{**guide_preflight._EXAMPLE_GAP, "adds": adds}])
    stage.damage_profiles["rotation"] = {"dps": figure, "method": "Estimate"}
    assert (guide_preflight.check_damage_gaps(stage, "s") == []) is ok


@pytest.mark.parametrize("figure", [{"dps": None, "total_damage": 94476}, {"dps": 120000}, {"dps": None, "total_damage": 15333.7}, {"dps": 62098}])
def test_other_pob2_numbers_are_recognised_too(figure: dict[str, Any]) -> None:
    """PoB2's DPS pasted as a burst total, its first-hit figure, its average hit and one entry of its Full DPS."""
    stage = _stage([{**guide_preflight._EXAMPLE_GAP, "adds": 1000}])
    stage.live_stats["offense"]["first_hit_only"] = {"combined_dps": 120000.4}
    stage.live_stats["offense"] |= {"average_hit": 15333.678140218, "full_dps_breakdown": [{"name": "Viper Strike", "count": 1, "dps": 62098.2}]}
    stage.damage_profiles["rotation"] = {**figure, "method": "Estimate"}
    assert "PoB2's own" in guide_preflight.check_damage_gaps(stage, "s")[0]["message"]


@pytest.mark.parametrize(
    "handled",
    [
        "Virulent Burst is part of the rotation in practice, though left out of our numbers.", "Not yet counted in the rotation figure; real damage is up to 20% higher.",
        "The ordinary figure includes the hit but not the Impales.", "The rotation figure includes the weapon hit; Impale extraction is excluded",
        "The weapon hit is included in the rotation figure. Impales come on top.",
    ],
)  # fmt: skip
def test_honest_notes_about_uncounted_damage_are_accepted(handled: str) -> None:
    gap = {"mechanic": "Impale", "effect": "Knives store damage as an Impale.", "handled": handled, "counted_in": "none"}
    assert guide_preflight.check_damage_gaps(_stage([gap]), "s") == []


def test_plain_words_and_skill_names_describe_a_mechanic() -> None:
    stage = _stage([])
    stage.skills = [SimpleNamespace(gems=["Despair"])]
    for mechanic, line, effect in (
        ("Critical Hits", "10% increased Critical Hit Chance against Low Life", "You crit slightly more often near the end."),
        ("Curses and Marks", "2% increased Magnitude of Curses per Impale", "Despair lowers Chaos Resistance further as stacks build."),
    ):
        stage.live_stats["damage_not_counted"]["mechanics"] = [{"mechanic": mechanic, "needs_answer": True, "lines": [line]}]
        stage.damage_gaps = [{"mechanic": mechanic, "effect": effect, "handled": "Real damage is higher than shown.", "counted_in": "none"}]
        assert guide_preflight.check_damage_gaps(stage, "s") == []


def test_build_defining_lines_come_first_and_darkness_follows_ambush() -> None:
    passives = [{"line": "15% increased Impale Magnitude", "node_name": "Small", "node_type": "Normal"}] * 3
    passives += [{"line": "Impales inflicted are Spectral", "node_name": "Big", "node_type": "Notable"}]
    passives += [{"line": "15% increased Impale Magnitude per Necrotic Poison on target", "node_name": "Necrosectomy", "node_type": "Notable"}]
    passives += [{"line": "30% increased Damage with Ambushing Skills", "node_name": "Shadows", "node_type": "Notable"}]
    gems = [{"group_index": 9, "gem_name": "Viper Strike", "line": "Ambushing Empowers your next 4 Attacks to Trigger Virulent Burst"}]
    gems += [{"group_index": 4, "gem_name": "Conceal", "line": "Gain 10 Darkness when you enter Stealth"}]
    groups = {g["mechanic"]: g for g in damage_coverage.summarize({"passives": passives, "gems": gems})["mechanics"]}
    assert "Big" in groups["Impale"]["lines"][0] or "Necrosectomy" in groups["Impale"]["lines"][0]
    assert "x3" in groups["Impale"]["lines"][-1]
    assert "Poison" not in groups and "Empowering buffs" not in groups
    assert groups["Darkness"]["needs_answer"]


def test_darkness_is_asked_for_even_when_nothing_mentions_it() -> None:
    passives = [{"line": "30% increased Damage with Ambushing Skills", "node_name": "Shadows", "node_type": "Notable"}]
    groups = {g["mechanic"]: g for g in damage_coverage.summarize({"passives": passives})["mechanics"]}
    assert groups["Darkness"]["needs_answer"] and groups["Darkness"]["look_up"] == ["Ambushing", "Darkness"]


def test_a_separate_empowering_buff_is_kept() -> None:
    lines = [f"Empowers your next {n} Attacks to Trigger Virulent Burst" for n in range(2, 9)] + ["1% more Attack Damage per Rage"]
    passives = [{"line": line, "node_name": "X", "node_type": "Notable"} for line in lines]
    assert "Empowering buffs" in {g["mechanic"] for g in damage_coverage.summarize({"passives": passives})["mechanics"]}


def test_small_amounts_are_not_shown_as_zero() -> None:
    assert (web_guide._md_range(0.25), web_guide._md_range([5, 1200]), web_guide._md_range(7)) == ("0.25", "5 to 1,200", "7")


def test_the_same_burst_in_two_figures_must_count_the_same_mechanics() -> None:
    gap = guide_preflight._EXAMPLE_GAP
    stage = _stage([gap])
    stage.damage_profiles["buffed"] = dict(stage.damage_profiles["rotation"])
    assert "same as the buffed figure" in guide_preflight.check_damage_gaps(stage, "s")[0]["message"]
    stage.damage_gaps = [gap, {**gap, "counted_in": "buffed"}]
    assert guide_preflight.check_damage_gaps(stage, "s") == []


@pytest.mark.parametrize(
    ("rotation", "code"),
    [
        ({"total_damage": None}, "damage_gap_incomplete"),  # says it counts Impale but has no number
        ({"dps": 94476}, "damage_gap_incomplete"),  # PoB2's own number under another name
        ({"total_damage": 400000}, "damage_gap_too_big"),
        ({"total_damage": [300000, 560000]}, "damage_gap_too_big"),
    ],
)
def test_a_counted_mechanic_must_fit_the_figure(rotation: dict[str, Any], code: str) -> None:
    stage = _stage([guide_preflight._EXAMPLE_GAP])
    stage.damage_profiles["rotation"].update(rotation)
    assert code in [f["code"] for f in guide_preflight.check_damage_gaps(stage, "s")]


def test_honest_left_out_mechanic_passes() -> None:
    gap = {"mechanic": "Impale", "effect": "Knives store damage as an Impale.", "handled": "Real damage is higher than shown.", "counted_in": "none"}
    assert guide_preflight.check_damage_gaps(_stage([gap]), "s") == []


def test_reader_sees_the_checked_status_not_the_authors_claim() -> None:
    gap = {**guide_preflight._EXAMPLE_GAP}
    profiles = {"rotation": {"dps": None, "total_damage": [410000, 560000]}}
    assert web_guide._md_gap_status(gap, profiles) == "About 310,000 to 450,000 of the rotation figure."
    for change, shown in (({"counted_in": "none"}, profiles), ({"adds": None}, profiles), ({}, {}), ({}, {"rotation": {"dps": None}})):
        assert web_guide._md_gap_status({**gap, **change}, shown) == "Not in any figure."


@pytest.mark.parametrize(
    ("kind", "needs", "severity"), [("early_maps", True, "error"), ("early_maps", False, "warning"), ("campaign_early", True, "warning")]
)
def test_side_skills_and_campaign_stages_only_get_a_warning(kind: str, needs: bool, severity: str) -> None:
    (found,) = guide_preflight.check_damage_gaps(_stage([], kind, needs), "stages[0]")
    assert found["severity"] == severity


def _one_stage(**change: Any) -> dict[str, Any]:
    spec = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]
    return {**spec, "covers_only": "one stage, for this test", "stages": [{**spec["stages"][2], **change}]}


@pytest.mark.parametrize("code", ["<PathOfBuilding/>", "<PathOfBuilding2/>", "<PathOfBuilding2><Build level='20' className='Nope'/></PathOfBuilding2>"])
def test_a_broken_code_is_refused_and_later_imports_work(pob: PoB2Client, code: str) -> None:
    report = web_guide.validate_guide(_one_stage(build_id=None, pob_code=code), client=pob)
    assert not report["ok"] and not report["live_checks_run"]
    assert "damage_not_checked" in [f["code"] for f in report["errors"]]
    good = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][2]["pob_code"]
    for _ in range(2):
        pob.call("import_build", code_or_xml=good, build_id="after")
        pob.call("delete_session", build_id="after")


def test_failed_import_with_nothing_else_open_does_not_poison_the_worker() -> None:
    good = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][2]["pob_code"]
    client = PoB2Client()
    try:
        client.call("import_build", code_or_xml=good, build_id="first")
        client.call("delete_session", build_id="first")
        with pytest.raises(RuntimeError):
            client.call("import_build", code_or_xml="<PathOfBuilding/>", build_id="bad")
        assert client.call("import_build", code_or_xml=good, build_id="again")["stats"]["character"]["level"] == 96
    finally:
        client.close()


@pytest.mark.parametrize("change", [{"build_id": None}, {"build_id": "closed-session"}, {"build_id": "closed-session", "live_stats": {}}])
def test_leaving_out_the_open_build_does_not_skip_the_check(pob: PoB2Client, change: dict[str, Any]) -> None:
    report = web_guide.validate_guide(_one_stage(**change), client=pob)
    assert report["ok"] and report["live_checks_run"]
    report = web_guide.validate_guide(_one_stage(**change, damage_gaps=[]), client=pob)
    unanswered = [f for f in report["errors"] if f["code"] == "damage_gap_unanswered"]
    assert any("Impale" in f["message"] for f in unanswered)


def test_saved_stats_cannot_hide_what_the_code_measures(pob: PoB2Client) -> None:
    """The guide's own stats may be edited. The saved code is measured again."""
    spec = _one_stage(build_id=None)
    (stage,) = spec["stages"]
    temp = pob.call("import_build", code_or_xml=stage["pob_code"], build_id="measure")
    measured = temp["stats"]["offense"]["combined_dps"]
    pob.call("delete_session", build_id="measure")
    stage["live_stats"] = {"character": {"level": 92}, "offense": {"combined_dps": 1.0}}
    stage["damage_profiles"]["rotation"] |= {"dps": measured, "total_damage": None}
    for gap in stage["damage_gaps"]:
        if gap["counted_in"] == "rotation":
            gap["adds"] = 1000
    report = web_guide.validate_guide(spec, client=pob)
    assert any("PoB2's own combined_dps" in e["message"] for e in report["errors"])


def test_a_burst_total_needs_no_dps(pob: PoB2Client) -> None:
    spec = _one_stage(build_id=None)
    spec["stages"][0]["damage_profiles"]["rotation"]["method"] = "Estimate from the game's rules using estimate_impale_combo"
    report = web_guide.validate_guide(spec, client=pob)
    assert report["errors"] == [] and not [w for w in report["warnings"] if w["code"] == "profile_unverified"]
    (compared,) = report["compare_with_game_rules"]["stages"]
    impale_row = next(row for row in compared["gaps"] if row["mechanic"] == "Impale")
    assert "stores 30%" in impale_row["game_rules"]["Impale"] and "store 30%" in impale_row["you_wrote"]


def test_ignored_custom_modifiers_are_listed(pob: PoB2Client) -> None:
    code = _one_stage()["stages"][0]["pob_code"]
    pob.call("import_build", code_or_xml=code, build_id="custom")
    try:
        server_lines = "777% increased Impale Magnitude"
        pob.call("set_custom_mods", build_id="custom", mods=server_lines, group_title="Test block")
        groups = {g["mechanic"]: g for g in damage_coverage.summarize(pob.call("audit_unparsed_mods", build_id="custom"), 50)["mechanics"]}
        assert f"{server_lines} (custom modifiers: Test block)" in groups["Impale"]["lines"]
    finally:
        pob.call("delete_session", build_id="custom")


def test_damage_that_does_not_apply_is_always_an_error() -> None:
    stage = _stage([guide_preflight._EXAMPLE_GAP], counted_but_has_no_effect=["Despair does nothing"])
    (error,) = guide_preflight.check_damage_gaps(stage, "stages[0]")
    assert (error["severity"], error["code"]) == ("error", "effect_does_not_apply")


def _hits(**over: Any) -> dict[str, Any]:
    hand = {"physical": 100.0, "poison_source": 100.0, "mitigated_hit": 50.0, "chaos_taken": 0.5, "physical_taken": 0.8}
    base = {
        "hands": [hand, dict(hand)], "hits_with_both": True, "poison_chance": 100, "poisons_at_once": 2, "poison_magnitude_first": 1.0,
        "poison_magnitude_later": 1.0, "poison_taken": 1.0, "poison_duration": 5.0,
    }  # fmt: skip
    return {**base, **over}


def test_extra_impales_add_damage_but_no_second_poison() -> None:
    """Each of the two hits takes 2 Impales of 10: 4 reach the Poisons, the other 6 only add to hits and explosions."""
    out = impale.combine([10.0], 20, [2.0, 2.0], 10, _hits(), spectral=True)
    assert out == pytest.approx(
        {"impales_extracted": 10, "weapon_hits": 100, "extracted_impales": 50, "explosions": 30, "poison": 240}
    )


def test_poison_belongs_to_the_hit_that_took_the_impale() -> None:
    """One Impale of 100 and one Poison slot: the hit that took it leaves a 200 Poison, not an average one."""
    one = impale.combine([100.0], 1, [1.0, 1.0], None, _hits(poisons_at_once=1), spectral=True)
    assert one["poison"] == pytest.approx(200)
    half = impale.combine([100.0], 1, [1.0, 1.0], None, _hits(poisons_at_once=1, poison_chance=50), spectral=True)
    assert half["poison"] == pytest.approx(200 * 0.5 + 100 * 0.25)


def test_a_hit_without_poison_damage_does_not_use_up_the_first_poison_bonus() -> None:
    hits = _hits(poisons_at_once=1, poison_magnitude_first=2.0, poison_duration=1.0)
    hits["hands"][0]["poison_source"] = 0.0
    assert impale.combine([1.0], 20, [0.0, 0.0], None, hits, spectral=True)["poison"] == pytest.approx(40)


def test_surpassing_chance_is_averaged_over_real_outcomes() -> None:
    """2.5 Impales per hit with 2 on the target can never take more than 2."""
    out = impale.combine([10.0], 2, [2.5], None, {**_hits(), "hands": _hits()["hands"][:1]}, spectral=True)
    assert out["impales_extracted"] == pytest.approx(2)


def test_each_hit_uses_its_own_mitigation() -> None:
    hits = _hits(poison_chance=0)
    hits["hands"][1]["physical_taken"] = 0.5
    assert impale.combine([100.0], 2, [1.0, 1.0], None, hits, spectral=False)["extracted_impales"] == pytest.approx(130)


def test_armour_stops_less_of_a_bigger_hit() -> None:
    hits = _hits(poison_chance=0, enemy_armour=1000.0, armour_ratio=10.0, armour_cap=90.0)
    added = impale.combine([100.0], 1, [1.0], None, {**hits, "hands": hits["hands"][:1]}, spectral=False)["extracted_impales"]
    assert added > 100 * 0.8


def test_weapons_that_take_turns_are_averaged() -> None:
    hits = _hits(poison_chance=0, hits_with_both=False)
    hits["hands"][1]["mitigated_hit"] = 150.0
    assert impale._combine_use([10.0], 20, [1.0, 3.0], None, hits, True)["weapon_hits"] == 100
    assert impale._combine_use([10.0], 20, [1.0, 3.0], None, hits, True)["impales_extracted"] == 2


def test_strongest_impales_come_out_first() -> None:
    out = impale.combine([10.0, 4.0], 20, [12.0], 12, _hits(poison_chance=0), spectral=False)
    assert out["extracted_impales"] == pytest.approx((10 * 10 + 2 * 4) * 0.8)


def test_combo_estimate_on_the_published_infiltrator(pob: PoB2Client) -> None:
    before = pob.call("get_stats", build_id="inf")["stats"]["offense"]["combined_dps"]
    knives, strike = _index(pob, "Ethereal Knives"), _index(pob, "Viper Strike")
    out = impale.estimate_impale_combo(pob, "inf", knives, strike)
    cases = out["cases"]
    assert out["max_impales"] == 31
    assert cases["one_use"]["total"] < cases["half_the_stack"]["total"] < cases["whole_stack"]["total"]
    assert cases["one_use"]["poison"] == cases["whole_stack"]["poison"] > cases["one_use"]["weapon_hits"]
    assert pob.call("get_stats", build_id="inf")["stats"]["offense"]["combined_dps"] == before
    with pytest.raises(ValueError, match="cannot extract"):
        impale.estimate_impale_combo(pob, "inf", strike, strike)
    with pytest.raises(ValueError, match="inflicts Impale"):
        impale.estimate_impale_combo(pob, "inf", strike, knives)


def test_combo_rejects_hits_that_impale_and_bad_counts(pob: PoB2Client) -> None:
    """A hit that can inflict Impale cannot extract one."""
    knives, strike = _index(pob, "Ethereal Knives"), _index(pob, "Viper Strike")
    pob.call("clone_build", source_build_id="inf", new_build_id="imp")
    pob.call("set_skill_group", build_id="imp", group_index=strike, gems=[{"name": "Viper Strike", "level": 20}, {"name": "Impale", "level": 1}])
    with pytest.raises(ValueError, match="can inflict Impale itself"):
        impale.estimate_impale_combo(pob, "imp", knives, strike)
    pob.call("delete_session", build_id="imp")
    stab = _index(pob, "Whirling Blades")  # its knives Impale on Hit
    with pytest.raises(ValueError, match="can inflict Impale itself"):
        impale.estimate_impale_combo(pob, "inf", knives, stab)
    for count in (-5, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="0 or more"):
            impale.estimate_impale_combo(pob, "inf", knives, strike, impales_extracted=count)


@pytest.mark.parametrize("stat_set", [2, 3])
def test_combo_rejects_a_version_that_cannot_extract(pob: PoB2Client, stat_set: int) -> None:
    """Both blade versions of Blade Vortex carry the ban, but only the first one says so in its description."""
    pob.call("import_build", code_or_xml=_one_stage()["stages"][0]["pob_code"], build_id="vortex")
    try:
        groups = pob.call("get_stats", build_id="vortex")["stats"]["skills"]
        index = {g["gems"][0]["name"]: g["index"] for g in groups}
        gems = [{"name": "Blade Vortex", "level": 20, "stat_set_index": stat_set}]
        pob.call("set_skill_group", build_id="vortex", group_index=index["Viper Strike"], gems=gems, weapon_set=2)
        with pytest.raises(ValueError, match="cannot extract Impales"):
            impale.estimate_impale_combo(pob, "vortex", index["Ethereal Knives"], index["Viper Strike"])
    finally:
        pob.call("delete_session", build_id="vortex")


def test_selected_knives_version_is_kept_and_stealth_is_only_an_alternative(pob: PoB2Client) -> None:
    knives, strike = _index(pob, "Ethereal Knives"), _index(pob, "Viper Strike")
    pob.call("clone_build", source_build_id="inf", new_build_id="bare")
    try:
        pob.call("set_skill_group", build_id="bare", group_index=knives, gems=[{"name": "Ethereal Knives", "level": 20, "stat_set_index": 1}], weapon_set=1)
        out = impale.estimate_impale_combo(pob, "bare", knives, strike)
        assert out["impale_skill"] == "Ethereal Knives (standard)"
        assert out["impale_stat_set"] == {"index": 1, "label": "Standard"}
        assert not any("Stealth" in r for r in out["requirements"])
        (stealth,) = out["other_versions"]
        assert stealth["impale_skill"] == "Ethereal Knives (from Stealth)" and stealth["impale_stat_set"] == 2
        assert any("Stealth" in r for r in stealth["requirements"])
        asked = impale.estimate_impale_combo(pob, "bare", knives, strike, impale_stat_set=2, compare_versions=False)
        assert asked["impale_skill"] == "Ethereal Knives (from Stealth)" and "other_versions" not in asked
        with pytest.raises(ValueError, match="no stat set 9"):
            impale.estimate_impale_combo(pob, "bare", knives, strike, impale_stat_set=9)
    finally:
        pob.call("delete_session", build_id="bare")


def test_throwaway_copies_leave_the_open_build_as_default(pob: PoB2Client) -> None:
    pob.call("get_stats", build_id="inf")
    with pytest.raises(ValueError, match="no skill group"):
        impale.estimate_impale_combo(pob, "inf", 99, 98)
    assert pob.call("get_stats")["build_id"] == "inf"


def test_excision_is_listed_as_unmeasured(pob: PoB2Client) -> None:
    rows = optimizer._unmeasured_supports(pob, "inf", ["Magnified Area II", "Wind Blades", "Excision"])
    assert "Wind Blades" in [r["name"] for r in rows]
    assert {"name": "Excision", "ignored": ["Supported Skills extract 1 additional Impale on Hit"]} in rows
    assert "Magnified Area II" not in [r["name"] for r in rows]


def test_build_stats_show_the_gaps(pob: PoB2Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    out = server.get_build_stats("inf")["damage_not_counted"]
    assert out["mechanics"][0]["mechanic"] == "Impale"
    assert len(json.dumps(out)) < 6000
