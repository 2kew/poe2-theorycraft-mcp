"""Progression checks: earliest usable gems/bases, point budgets, level gaps and exported weapon sets."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from xml.sax.saxutils import quoteattr

import pytest

from poe2_mcp import progression_validation as pv, quest_rewards, tree_layout
from poe2_mcp.config import DB_PATH, POB2_SRC_DIR
from poe2_mcp.guide_schema import BuildGuideSpec, LevelingStep, ProgressionStageSpec, SkillGroupSpec
from poe2_mcp.pob_codec import encode_pob_code
from poe2_mcp.progression_validation import validate_progression

pytestmark = pytest.mark.skipif(
    not DB_PATH.is_file() or not (POB2_SRC_DIR / "Data" / "Gems.lua").is_file(),
    reason="needs data/poe2.db and vendor/pob2",
)

DUELIST_START = 50986  # ClassStart node in the Duelist exports
LESSONS_IN_WAR = 635


def skill(*gems: Any, set1: bool = True, set2: bool = True, source: str = "", enabled: bool = True, removed: bool = False) -> str:
    out = []
    for g in gems:
        name, level = g if isinstance(g, tuple) else (g, 1)
        out.append(f'<Gem nameSpec={quoteattr(name)} level="{level}" enabled="true"/>')
    attrs = f'enabled="{str(enabled).lower()}" set1="{str(set1).lower()}" set2="{str(set2).lower()}"'
    attrs += f" source={quoteattr(source)}" if source else ""
    attrs += ' removed="true"' if removed else ""
    return f"<Skill {attrs}>{''.join(out)}</Skill>"


def pob(
    level: int,
    skills: str = "",
    items: dict[str, str] | None = None,
    nodes: list[int] | None = None,
    ws: tuple[list[int], list[int]] = ([], []),
    stats: dict[str, int] | None = None,
) -> str:
    items = items or {}
    item_xml = "".join(f'<Item id="{i}">{text}</Item>' for i, text in enumerate(items.values(), 1))
    slot_xml = "".join(f'<Slot name="{slot}" itemId="{i}"/>' for i, slot in enumerate(items, 1))
    tree = ""
    if nodes is not None:
        sets = "".join(f'<WeaponSet{i} nodes="{",".join(map(str, s))}"/>' for i, s in enumerate(ws, 1) if s)
        tree = f'<Tree activeSpec="1"><Spec nodes="{",".join(map(str, nodes))}">{sets}</Spec></Tree>'
    stat_xml = "".join(f'<PlayerStat stat="{k}" value="{v}"/>' for k, v in (stats or {}).items())
    return encode_pob_code(
        f'<PathOfBuilding2><Build level="{level}">{stat_xml}</Build>'
        f'<Skills activeSkillSet="2"><SkillSet id="1">{skill(("Entangle", 40))}</SkillSet><SkillSet id="2">{skills}</SkillSet></Skills>'
        f'<Items activeItemSet="1">{item_xml}<ItemSet id="1">{slot_xml}</ItemSet></Items>{tree}</PathOfBuilding2>'
    )


def guide(*stages: ProgressionStageSpec) -> BuildGuideSpec:
    return BuildGuideSpec(slug="t", title="t", base_class="Druid", ascendancy="Shaman", stages=list(stages))


def stage(level_range: str = "Lv 1-45", code: str | None = None, **kw: Any) -> ProgressionStageSpec:
    kw.setdefault("stage_type", "campaign_early")
    return ProgressionStageSpec(stage_id="s", label="s", level_range=level_range, pob_code=pob(45) if code is None else code, **kw)


def step(level: str, **kw: Any) -> LevelingStep:
    return LevelingStep(id=level, level=level, headline="h", **kw)


def run(*stages: ProgressionStageSpec) -> list[dict[str, str]]:
    found = validate_progression(guide(*stages))
    assert all(set(f) == {"severity", "code", "path", "message"} and f["severity"] in ("error", "warning") for f in found)
    return found


def pick(found: list[dict[str, str]], code: str) -> list[tuple[str, str]]:
    return [(f["severity"], f["path"]) for f in found if f["code"] == code]


def main_nodes(count: int) -> list[int]:
    data = pv._game_data(DB_PATH, POB2_SRC_DIR)
    plain = [n for n, (kind, asc) in sorted(data.node_types.items()) if kind == "Normal" and not asc]
    return [DUELIST_START, LESSONS_IN_WAR, *plain[:count]]


# -- checkpoints ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(("char", "gem", "ok"), [(30, 9, False), (30, 8, True), (45, 12, False), (45, 11, True), (46, 12, True)])
def test_checkpoint_gem_level_matches_audited_shaman_levels(char: int, gem: int, ok: bool) -> None:
    found = run(stage(code=pob(char, skill(("Entangle", gem), "Concentrated Area")), level_range="Lv 1-50"))
    assert pick(found, "gem_level_requirement") == ([] if ok else [("error", "stages[0].pob_code.skills[Entangle]")])


def test_checkpoint_counts_gem_tier_as_the_lowest_usable_level() -> None:
    # Thrashing Vines is Tier 9 (level 31): a level 1 copy cannot be cut earlier.
    found = run(stage(code=pob(20, skill(("Thrashing Vines", 1)))))
    assert pick(found, "gem_level_requirement") == [("error", "stages[0].pob_code.skills[Thrashing Vines]")]
    assert "cannot be cut below gem level 9, which needs character level 31" in next(f["message"] for f in found if f["code"] == "gem_level_requirement")


def test_checkpoint_ignores_granted_removed_and_inactive_skills() -> None:
    skills = skill(("Sigil of Power", 40), source="Item:1:Staff") + skill(("Entangle", 40), removed=True)
    items = {"Weapon 1": "Rarity: RARE\nStaff\nChiming Staff\nLevelReq: 25\nImplicits: 0"}
    assert run(stage(code=pob(45, skills, items))) == []


def test_disabled_gem_group_is_only_a_warning() -> None:
    found = run(stage(code=pob(30, skill(("Entangle", 9), enabled=False)), level_range="1-30"))
    assert [s for s, _ in pick(found, "gem_level_requirement")] == ["warning"]


def test_checkpoint_item_levels() -> None:
    items = {
        "Weapon 1": "Rarity: RARE\nStorm Spire\nChiming Staff\nLevelReq: 25\nImplicits: 0",
        "Weapon 1 Swap": "Rarity: MAGIC\nHeavy Druidic Staff of Skill\nImplicits: 0",
        "Amulet": "Rarity: UNIQUE\nSome Unique\nStellar Amulet\nLevelReq: 8\nImplicits: 0",
        "Ring 1": "Rarity: RARE\nLoop\nSapphire Ring\nLevelReq: 44\nImplicits: 0",
    }
    found = run(stage(code=pob(10, items=items)))
    assert pick(found, "item_level_requirement") == [
        ("error", "stages[0].pob_code.items[Weapon 1]"),
        ("error", "stages[0].pob_code.items[Weapon 1 Swap]"),
        ("error", "stages[0].pob_code.items[Ring 1]"),
    ]


def test_checkpoint_attributes_come_from_the_export() -> None:
    found = run(stage(code=pob(45, stats={"Str": 10, "ReqStr": 11, "Dex": 5, "ReqDex": 5})))
    assert pick(found, "attribute_requirement") == [("error", "stages[0].pob_code.attributes.str")]


def test_live_stats_are_used_without_a_pob_code() -> None:
    live = {
        "character": {"level": 30, "passive_points_used": 35},
        "attributes": {"str": 5, "req_str": 9},
        "equipment": {"Weapon 1": {"name": "X", "base_name": "Flourished Longsword", "rarity": "RARE"}},
        "skills": [{"enabled": True, "gems": [{"name": "Entangle", "granted_effect_id": "EntanglePlayer", "level": 9, "enabled": True}]}],
    }
    found = run(stage(code="", live_stats=live))
    assert [(f["severity"], f["code"], f["path"]) for f in found] == [
        ("error", "gem_level_requirement", "stages[0].live_stats.skills[Entangle]"),
        ("error", "item_level_requirement", "stages[0].live_stats.items[Weapon 1]"),
        ("error", "attribute_requirement", "stages[0].live_stats.attributes.str"),
    ]


@pytest.mark.parametrize(
    ("code", "expected"),
    [("", "checkpoint_missing"), ("eNrtAAAAAA==", "pob_code_unreadable"), ("https://pobb.in/abc", "pob_code_unresolved"), ("<PathOfBuilding2/>", "pob_code_unreadable")],
)
def test_unverifiable_checkpoints_warn_without_rejecting(code: str, expected: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("network used"))
    assert [(f["severity"], f["code"]) for f in run(stage(code=code))] == [("warning", expected)]


# -- passive points ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "points", "expected"),
    [
        (45, 52, []),  # audited Shaman Act 3 snapshot
        (40, 50, []),  # audited Duelist Act 3 snapshot
        (40, 31, [("warning", "passive_points_unspent")]),  # audited Frost Fuse route
        (4, 4, [("warning", "passive_point_budget")]),
        (80, 107, [("error", "passive_point_budget")]),
    ],
)
def test_checkpoint_point_budget(level: int, points: int, expected: list[tuple[str, str]]) -> None:
    found = run(stage(code=pob(level, nodes=main_nodes(points)), level_range="1-100"))
    assert [(f["severity"], f["code"]) for f in found] == expected


def test_campaign_rewards_in_the_tree_cost_no_points() -> None:
    """PoB2 0.28 saves them among the passives."""
    free = sorted(quest_rewards.TREE_NODES)
    live = {"character": {"level": 45, "passive_points_used": 52}}
    assert run(stage(code=pob(45, nodes=main_nodes(52) + free), live_stats=live)) == []
    found = run(stage(code=pob(80, nodes=main_nodes(107) + free), level_range="80"))
    assert pick(found, "passive_point_budget") == [("error", "stages[0].pob_code.passives")]
    assert next(f["message"] for f in found if f["code"] == "passive_point_budget").startswith("107 passive points")
    # A share code gives the viewer and the in-game file the same list.
    assert tree_layout.extract_pob_allocated_ids(pob(45, nodes=[LESSONS_IN_WAR, *free])) == [LESSONS_IN_WAR]


def test_every_reward_node_of_the_tree_is_known() -> None:
    tree = POB2_SRC_DIR / "TreeData" / "1_0" / "tree.lua"
    if not tree.is_file() or "isQuestReward" not in (text := tree.read_text(encoding="utf-8")):
        pytest.skip("needs PoB2 0.28's passive tree")
    nodes = re.findall(r"\n\t\t\[(\d+)\]=\{(.*?)\n\t\t\}", text[text.index("\n\tnodes="):], re.S)
    assert {int(n) for n, body in nodes if "isQuestReward=true" in body} == quest_rewards.TREE_NODES


def test_authored_stats_cannot_hide_spent_points() -> None:
    live = {"character": {"level": 10, "passive_points_used": 9}}
    found = run(stage(code=pob(10, nodes=main_nodes(100)), live_stats=live, level_range="10"))
    assert pick(found, "passive_point_budget") == [("error", "stages[0].pob_code.passives")]
    assert pick(found, "passive_points_mismatch") == [("warning", "stages[0].pob_code.passives")]


def test_weapon_set_points_are_paid_once() -> None:
    nodes = main_nodes(60)
    ws = (nodes[-20:-10], nodes[-10:])
    assert run(stage(code=pob(45, nodes=nodes, ws=ws))) == []  # 60 nodes cost 50 points
    assert pick(run(stage(code=pob(45, nodes=nodes))), "passive_point_budget")


# -- weapon sets ---------------------------------------------------------------------------------------


def test_tree_granted_skill_enabled_in_both_sets_needs_a_manual_assignment() -> None:
    skills = skill(("Conduit of the Stormy Seas", 8), source="Tree:635")
    found = run(stage(code=pob(45, skills, nodes=main_nodes(44)), skills=[SkillGroupSpec(label="rod", gems=["Conduit of the Stormy Seas"], weapon_set="Set 2")]))
    assert [(f["severity"], f["code"], f["path"]) for f in found] == [("warning", "weapon_set_not_enforced", "stages[0].skills[0].weapon_set")]
    assert "Tree:635" in found[0]["message"] and "assign it to Set 2 in game" in found[0]["message"]


@pytest.mark.parametrize(
    ("declared", "sets", "expected"),
    [
        ("Set 2", (False, True), []),
        ("Set 1", (False, True), [("error", "weapon_set_mismatch")]),
        ("Set 2", (True, False), [("error", "weapon_set_mismatch")]),
        ("Both", (True, False), [("error", "weapon_set_mismatch")]),
        ("Both", (True, True), []),
        ("Set 1", (True, True), []),  # nothing is set up in Set 2
        ("", (False, True), []),
        ("main hand", (True, True), [("warning", "weapon_set_unparsed")]),
        ("Set 1 (Lv 2)", (False, True), [("error", "weapon_set_mismatch")]),
        ("Weapon swap (Set 2)", (True, False), [("error", "weapon_set_mismatch")]),
    ],
)
def test_declared_weapon_set_against_export(declared: str, sets: tuple[bool, bool], expected: list[tuple[str, str]]) -> None:
    code = pob(45, skill(("Entangle", 5), set1=sets[0], set2=sets[1]))
    found = run(stage(code=code, skills=[SkillGroupSpec(label="x", gems=["Entangle (Lv 5)"], weapon_set=declared)]))
    assert [(f["severity"], f["code"]) for f in found] == expected


def test_granted_skill_in_the_other_set_does_not_block() -> None:
    skills = skill(("Conduit of the Stormy Seas", 8), source="Tree:635", set2=False)
    found = run(stage(code=pob(45, skills, nodes=main_nodes(44)), skills=[SkillGroupSpec(label="rod", gems=["Conduit of the Stormy Seas"], weapon_set="Set 2")]))
    assert [s for s, _ in pick(found, "weapon_set_mismatch")] == ["warning"]


@pytest.mark.parametrize(
    ("text", "flagged"),
    [
        ("Thunderstorm, upgrade Entangle to Lv 12", ["Entangle"]),
        ("Upgrade Entangle and Thunderstorm to Lv 12", ["Entangle", "Thunderstorm"]),
    ],
)
def test_upgrade_level_belongs_to_the_gems_it_names(text: str, flagged: list[str]) -> None:
    found = run(stage(level_range="31-38", code=pob(38), leveling_steps=[step("Lv 31-38", socket_changes=[text])]))
    messages = [f["message"] for f in found if f["code"] == "gem_level_requirement"]
    assert [m.split(" level")[0] for m in messages] == flagged


def test_set_1_restriction_matters_once_set_2_has_a_weapon() -> None:
    items = {"Weapon 1 Swap": "Rarity: NORMAL\nDruidic Staff\nImplicits: 0"}
    found = run(stage(code=pob(45, skill(("Entangle", 5)), items), skills=[SkillGroupSpec(label="x", gems=["Entangle"], weapon_set="Set 1")]))
    assert pick(found, "weapon_set_not_enforced") == [("error", "stages[0].skills[0].weapon_set")]


def test_duplicate_groups_are_matched_by_supports() -> None:
    skills = skill(("Entangle", 5), "Hourglass", set2=False) + skill(("Entangle", 5), "Concentrated Area", set1=False)
    declared = [
        SkillGroupSpec(label="a", gems=["Entangle", "Hourglass"], weapon_set="Set 1"),
        SkillGroupSpec(label="b", gems=["Entangle", "Concentrated Area"], weapon_set="Set 2"),
        SkillGroupSpec(label="c", gems=["Volcano"]),
    ]
    found = run(stage(code=pob(45, skills), skills=declared))
    assert [(f["code"], f["path"]) for f in found] == [("skill_not_exported", "stages[0].skills[2].gems")]


def test_compact_links_without_an_export_do_not_report_missing_skills() -> None:
    shared = stage(code="", skills=[SkillGroupSpec(label="a", gems=["Entangle"])], live_stats={"character": {"level": 45}})
    assert pick(run(shared), "skill_not_exported") == []


# -- structured steps ----------------------------------------------------------------------------------


def test_structured_step_is_checked_at_its_first_level() -> None:
    good = step("Lv 31-38", gem_levels={"Thrashing Vines": 9, "Deliberation": 1}, gear_bases=["Chiming Staff"])
    assert run(stage(level_range="31-38", code=pob(38), leveling_steps=[good])) == []
    bad = step("Lv 31-38", gem_levels={"Thrashing Vines": 12, "Entangle": 0, "Not A Gem": 3}, gear_bases=["Flourished Longsword", "Nonsense"])
    found = run(stage(level_range="31-38", code=pob(38), leveling_steps=[bad]))
    at = "stages[0].leveling_steps[0]"
    assert [(f["severity"], f["code"], f["path"]) for f in found] == [
        ("error", "gem_level_requirement", f"{at}.gem_levels[Thrashing Vines]"),
        ("error", "gem_level_invalid", f"{at}.gem_levels[Entangle]"),
        ("warning", "gem_unknown", f"{at}.gem_levels[Not A Gem]"),
        ("error", "base_level_requirement", f"{at}.gear_bases[0]"),
        ("warning", "base_unknown", f"{at}.gear_bases[1]"),
    ]


def test_structured_support_tier_is_a_convention_warning() -> None:
    found = run(stage(level_range="1-10", code=pob(10), leveling_steps=[step("1-10", gem_levels={"Deliberation": 1})]))
    assert pick(found, "support_tier_early") == [("warning", "stages[0].leveling_steps[0].gem_levels[Deliberation]")]


# -- legacy text ---------------------------------------------------------------------------------------


def text_findings(level: str, *, level_range: str = "1-100", **kw: Any) -> list[tuple[str, str]]:
    found = run(stage(level_range=level_range, stage_type="endgame", code=pob(99), leveling_steps=[step(level, **kw)]))
    return [(f["severity"], f["code"]) for f in found]


@pytest.mark.parametrize(
    ("level", "text", "expected"),
    [
        # Explicit gem level that the step never reaches: provable.
        ("Lv 31–38", "BOSS: Thrashing Vines (Lv 12) + Concentrated Area", "error"),
        ("Lv 39–45", "Upgrade Entangle and Thunderstorm to Gem Level 12.", "error"),
        ("Lv 22–30", "Uncut Skill Gem Lv 9 → Upgrade Entangle to Lv 9", "error"),
        # Reached inside the step, hedged, or no stated gem level: ambiguous.
        ("Lv 13–15", "Uncut Skill Gem Lv 5 → Thunderstorm", "warning"),
        ("Lv 31–38", "Later, upgrade Entangle to Lv 12", "warning"),
        ("Lv 1–4", "Thunderstorm", "warning"),
        # Usable, or the text says when.
        ("Lv 31–38", "Uncut Skill Gem Lv 9+ → Thrashing Vines (Wet boss killer)", None),
        ("Lv 39–45", "Upgrade Entangle to Lv 12 at level 46", None),
        ("Lv 12–14", "Entangle level 5 needs Lv 14, 17 Dex", None),
        ("Lv 10–12", "Uncut Support Gem Tier 1 → Hourglass (save for Thunderstorm)", None),
        ("Lv 10–12", "Save Hourglass for Thunderstorm", None),
        ("Lv 90–95", "Entangle level 24 with gear", None),
    ],
)
def test_gem_levels_in_text(level: str, text: str, expected: str | None) -> None:
    for field in ("uncut_picks", "socket_changes"):
        codes = {(s, c) for s, c in text_findings(level, **{field: [text]}) if c != "support_tier_early"}
        assert codes == ({(expected, "gem_level_requirement")} if expected else set())


def test_support_tier_must_match_the_uncut_gem_in_text() -> None:
    assert text_findings("31-38", uncut_picks=["Uncut Support Gem Tier 2 → Deliberation, Brutality II"]) == [("warning", "support_tier_mismatch")]


@pytest.mark.parametrize(
    ("level", "tip", "flagged"),
    [
        ("Lv 10–12", "Equip Chiming Staff with 2x Iron Rune.", True),
        ("Lv 10–12", "Equip Chiming Staff (Lv 11).", True),
        ("Lv 10–12", "Equip Druidic Staff (Lv 11, 23 Int).", False),
        ("6", "Take a Vampiric Longsword from level 9 for leech.", False),
        ("Lv 25–30", "Equip Chiming Staff.", False),
        ("Lv 1–4", "Pick up a Ruby or any Ring.", False),
    ],
)
def test_bases_in_gear_tips_only_warn(level: str, tip: str, flagged: bool) -> None:
    assert text_findings(level, gear_or_vendor_tip=tip) == ([("warning", "base_level_requirement")] if flagged else [])


def test_audited_shaman_opening_gap_and_points() -> None:
    steps = [
        step("Lv 1–4", passive_tip="Pts 1–4: Path straight out"),
        step("Lv 10–12", passive_tip="Pts 5–14: Continue"),
        step("Lv 13–15", passive_tip="Pts 15–18: Take the nodes"),
    ]
    found = run(stage(level_range="Lv 1–15 (18 Passives incl. 4 quest points)", code=pob(15), leveling_steps=steps))
    assert [(f["severity"], f["code"], f["path"]) for f in found] == [
        ("warning", "passive_point_budget", "stages[0].leveling_steps[0].passive_tip"),
        ("warning", "level_gap", "stages[0].leveling_steps[1].level"),
    ]
    assert "5-9" in found[1]["message"]


def test_single_level_steps_run_until_the_next_one() -> None:
    steps = [step("1", uncut_picks=["Charged Slash"]), step("6", uncut_picks=["Earthrend"]), step("11")]
    assert run(stage(level_range="1-14", code=pob(14), leveling_steps=steps)) == []


def test_gaps_between_stages_points_and_bad_ranges() -> None:
    first = stage(level_range="1-10", code=pob(10), leveling_steps=[step("1-8", passive_tip="Pts 1-5: a"), step("??")])
    second = stage(level_range="15-20", code=pob(25), leveling_steps=[step("18-16", passive_tip="Pts 8-9: b"), step("15-20", passive_tip="Pts 12-13: c")])
    assert [(f["code"], f["path"]) for f in run(first, second)] == [
        ("step_level_unparsed", "stages[0].leveling_steps[1].level"),
        ("level_gap", "stages[0].leveling_steps"),
        ("level_gap", "stages[1].level_range"),
        ("checkpoint_outside_range", "stages[1].level_range"),
        ("step_level_order", "stages[1].leveling_steps[0].level"),
        ("level_gap", "stages[1].leveling_steps[0].level"),
        ("step_level_order", "stages[1].leveling_steps[1].level"),
        ("passive_order_gap", "stages[1].leveling_steps[1].passive_tip"),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Lv 1–15 (18 Passives incl. 4 quest points)", (1, 15, True)),
        ("Act 1 (Lv 1-14)", (1, 14, True)),
        ("Acts 1-3, level 5 to 35", (5, 35, True)),
        ("72+", (72, None, False)),
        ("6", (6, None, False)),
        ("Endgame", None),
    ],
)
def test_level_parsing(text: str, expected: tuple[int, int | None, bool] | None) -> None:
    got = pv._parse_levels(text)
    assert (got and (got.start, got.end, got.is_range)) == expected


# -- robustness ----------------------------------------------------------------------------------------


def test_missing_game_data_is_reported_once_and_rejects_nothing(tmp_path: Path) -> None:
    spec = guide(stage(code=pob(10, skill(("Entangle", 20)), nodes=main_nodes(200)), leveling_steps=[step("1-4", uncut_picks=["Thunderstorm (Lv 20)"])]))
    found = validate_progression(spec, db_path=tmp_path / "none.db", pob_src_dir=tmp_path)
    assert [f["code"] for f in found if f["severity"] == "error"] == []
    assert [f["code"] for f in found].count("validation_data_missing") == 1
    assert not (tmp_path / "none.db").exists()


def test_validation_does_not_change_the_guide() -> None:
    spec = guide(stage(code=pob(30, skill(("Entangle", 9))), leveling_steps=[step("1-4", gem_levels={"Entangle": 1})]))
    before = spec.model_dump_json()
    validate_progression(spec)
    assert spec.model_dump_json() == before


def test_skills_that_cannot_be_cut_need_a_source() -> None:
    copy = skill(("Lightning Bolt", 15), ("Supercritical", 1))
    granted = skill(("Lightning Bolt", 15), source="Item:1:Choir of the Storm, Jade Amulet")

    items = {"Amulet": "Rarity: UNIQUE\nChoir of the Storm\nJade Amulet\nLevelReq: 69\nImplicits: 0"}

    def codes(*groups: str) -> list[str]:
        return [f["code"] for f in run(stage(code=pob(80, "".join(groups), items), level_range="80")) if f["code"] in ("duplicate_granted_skill", "skill_without_source")]

    assert codes(copy, granted) == ["duplicate_granted_skill"]
    assert codes(copy) == ["skill_without_source"]
    severity = {f["code"]: f["severity"] for f in run(stage(code=pob(80, copy), level_range="80"))}
    assert severity["skill_without_source"] == "error"
    assert codes(granted, skill(("Comet", 11)), skill(("Maul", 5)), skill(("Dagger Stab", 5))) == []


def test_a_grant_marker_must_name_something_the_build_has() -> None:
    drain = ("Mana Drain", 15)
    items = {"Weapon 1": "Rarity: RARE\nDrainer\nAttuned Wand\nLevelReq: 50\nImplicits: 0"}

    def errors(source: str, **kw: Any) -> set[str]:
        found = run(stage(code=pob(80, skill(drain, source=source), **kw), level_range="80"))
        return {f["code"] for f in found if f["severity"] == "error"}

    assert errors("Item:Imaginary") >= {"grant_source_missing", "skill_without_source"}
    assert "grant_source_missing" in errors("Item:7:Drainer, Attuned Wand", items=items)
    assert "grant_source_missing" not in errors("Item:1:Drainer, Attuned Wand", items=items)
    assert "grant_source_missing" in errors("Tree:635", nodes=[DUELIST_START])
    assert "grant_source_missing" not in errors("Tree:635", nodes=main_nodes(60))
    assert "grant_source_missing" in errors("Anything else")


def test_a_skill_needs_a_weapon_it_works_with_in_its_set() -> None:
    bow = "Rarity: NORMAL\nCrude Bow\nImplicits: 0"
    knife = "Rarity: NORMAL\nCrone Knife\nImplicits: 0"

    def mismatch(items: dict[str, str], **kw: Any) -> list[str]:
        code = pob(80, skill(("Cobra Lash", 5), **kw), items)
        return [f["severity"] for f in run(stage(code=code, level_range="80")) if f["code"] == "weapon_type_mismatch"]

    assert mismatch({"Weapon 1": bow}) == ["error"]
    assert mismatch({}) == ["error"]
    assert mismatch({"Weapon 1": knife}) == []
    assert mismatch({"Weapon 1": bow, "Weapon 1 Swap": knife}) == []
    assert mismatch({"Weapon 1": bow, "Weapon 1 Swap": knife}, set2=False) == ["error"]
    assert mismatch({"Weapon 1": "Rarity: UNIQUE\nOdd Bow\nCrude Bow\nImplicits: 0\nCounts as all One Handed Melee Weapon Types"}) == ["warning"]


def test_a_shield_skill_takes_every_kind_of_shield_but_not_a_missing_one() -> None:
    """PoB2 0.28 lists only "Targe" for these skills."""
    mace = "Rarity: NORMAL\nWooden Club\nImplicits: 0"

    def mismatch(name: str, off_hand: str) -> list[str]:
        items = {"Weapon 1": mace, **({"Weapon 2": f"Rarity: NORMAL\n{off_hand}\nImplicits: 0"} if off_hand else {})}
        found = run(stage(code=pob(80, skill((name, 5)), items), level_range="80"))
        return [f["severity"] for f in found if f["code"] == "weapon_type_mismatch"]

    for name in ("Resonating Shield", "Shield Charge", "Shield Wall"):
        for off_hand in ("Splintered Tower Shield", "Hardwood Targe", "Blazon Crest Shield"):
            assert mismatch(name, off_hand) == [], (name, off_hand)
        assert mismatch(name, "") == ["error"], name


@pytest.mark.parametrize("level", [0, 41, 999])
def test_gem_levels_outside_the_game_data_are_errors(level: int) -> None:
    found = run(stage(code=pob(90, skill(("Comet", level))), level_range="90"))
    assert [s for s, _ in pick(found, "gem_level_invalid")] == ["error"]

def test_gems_the_game_no_longer_has_are_errors() -> None:
    def found(*gems: str, **kw: Any) -> list[tuple[str, str]]:
        return pick(run(stage(code=pob(45, skill(("Poisonburst Arrow", 9), *gems)), **kw)), "gem_retired")

    assert found("Poison III") == [("error", "stages[0].pob_code.skills[Poison III]")]
    assert found("Escalating Poison") == []
    assert found(skills=[SkillGroupSpec(label="x", gems=["Poisonburst Arrow", "Poison I (Tier 1)"])]) == [("error", "stages[0].skills[0].gems")]
    assert found(leveling_steps=[step("Lv 1-45", uncut_picks=["Cut Poison I, then apply Poison in every pack"])]) == [
        ("error", "stages[0].leveling_steps[0].uncut_picks")
    ]
    assert found(leveling_steps=[step("Lv 1-45", uncut_picks=["Poison in every pack causes a Daze"])]) == []


def test_passive_of_another_class_is_reported() -> None:
    """Node 34168 is Crashing Wave for a Monk and Assassinate for a Shadow."""
    def found(text: str, cls: str = "Shadow", nodes: list[int] | None = None) -> list:
        spec = guide(stage(code=pob(45, nodes=nodes or []), passive_milestones=[text])).model_copy(update={"base_class": cls, "ascendancy": ""})
        return pick(validate_progression(spec), "passive_wrong_class_name")

    at = "stages[0].passive_milestones[0]"
    assert found("Take Crashing Wave", nodes=[34168]) == [("error", at)]
    assert found("Take Crashing Wave") == [("warning", at)]
    assert found("Take Assassinate", nodes=[34168]) == []
    assert found("Take Crashing Wave", "Monk", [34168]) == []
    assert found("Take Assassinate", "Monk", [34168]) == [("error", at)]
    assert found("Mindful Awareness, then Feathered Fletching") == []
