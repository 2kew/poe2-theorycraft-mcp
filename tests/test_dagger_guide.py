"""Regression tests for the Shadow Dagger day-1 guide (scripts/build_dagger_guide.py + guides/shadow-dagger-day1-ascendancy1.*)."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest

from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.tree_layout import build_guide_tree_payload
from poe2_mcp.web_guide import render_guide_html, render_guide_markdown

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_dagger_guide.py"
SLUG = "shadow-dagger-day1-ascendancy1"
# Freshly generated if there is one, otherwise the published copy, so the tests also run on a new clone.
GUIDES = next((d for d in (ROOT / "guides", ROOT / "docs" / "guides") if (d / f"{SLUG}.guide.json").is_file()), ROOT / "docs" / "guides")


@pytest.fixture(scope="module")
def plan():
    spec = importlib.util.spec_from_file_location("build_dagger_guide", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def guide() -> tuple[BuildGuideSpec, str]:
    data = json.loads((GUIDES / f"{SLUG}.guide.json").read_text(encoding="utf-8"))
    return BuildGuideSpec.model_validate(data["spec"]), data["share_code"]


def test_plan_verifies_prefixes_budget_gems_and_gear(plan) -> None:
    assert plan.plan_problems() == []


def test_step_starts_use_equippable_gems_and_bases(plan, monkeypatch) -> None:
    checkpoints = plan.CHECKPOINTS
    for i, cp in enumerate(checkpoints):
        lo, _ = cp["levels"]
        groups, gear = plan.starting_loadout(cp, checkpoints[i - 1] if i else {})
        assert all(plan.gem_requirements(a, rank)["level"] <= lo for a, rank, _ in groups)
        assert all(plan.base_data()[name]["level"] <= lo for name in gear)
        if lo == 12:
            assert dict((a, rank) for a, rank, _ in groups)["Blade of Night"] == 4
        if lo == 15:
            assert "Crone Knife" in gear and "Skinning Knife" not in gear
    # An early mistake must not hide errors in later steps.
    monkeypatch.setitem(checkpoints[0], "points", 1)
    monkeypatch.setitem(checkpoints[6], "start_levels", {"Blade of Night": 5})
    monkeypatch.setitem(checkpoints[10], "start_levels", {"Wind Dancer": 6, "Cobra Lash": 7})
    problems = plan.plan_problems()
    assert any("points >" in p for p in problems)
    assert any("Blade of Night level 5 unavailable at start" in p for p in problems)
    assert any("setup needs 35 dex" in p for p in problems)


def test_illegal_prefix_is_detected(plan, monkeypatch) -> None:
    bad = list(plan.MAIN_ORDER)
    # Dex attribute 53960 hangs off Nimble Hands (49220); taking it first is not a connected prefix.
    i, j = bad.index(49220), bad.index(53960)
    bad[i], bad[j] = bad[j], bad[i]
    monkeypatch.setattr(plan, "MAIN_ORDER", bad)
    assert any("not adjacent" in p for p in plan.plan_problems())


def test_attribute_rules_match_pob_formulas(plan) -> None:
    # Gem requirement scales with gem level; supports add 5 per gem of their colour.
    assert plan.gem_requirements("Wind Dancer", 4) == {"level": 10, "str": 0, "dex": 21, "int": 0}
    assert plan.gem_requirements("Wind Dancer", 8)["dex"] == 48
    assert plan.gem_requirements("Sniper's Mark", 7)["dex"] == 41
    assert plan.gem_requirements("Blade of Night", 8) == {"level": 26, "str": 0, "dex": 28, "int": 28}
    assert plan.support_colour("Cold Attunement") == "int"
    assert plan.support_colour("Execute I") == "str"
    four_int = [("Blade of Night", 4, ["Concentrated Area", "Cold Attunement"]),
                ("Ethereal Knives", 4, ["Find Weakness"]), ("Shroud", 4, ["Volatile Shades"])]
    assert plan.setup_requirements(four_int, [])["int"] == 20
    # Why the Dex -> Int pair sits at Pts 8-9: 16 Int before it, 21 after.
    assert plan.tree_attributes(7) == {"str": 7, "dex": 16, "int": 16}
    assert plan.tree_attributes(8)["dex"] == 21
    assert plan.tree_attributes(9) == {"str": 7, "dex": 21, "int": 21}
    assert plan.tree_attributes(len(plan.MAIN_ORDER)) == {"str": 7, "dex": 36, "int": 36}
    # Quest points (PoB2 QuestRewards questPoints) fit the stage passive counts.
    assert plan.points_available(14) == len(plan.STAGE1_MAIN) == 17
    assert plan.points_available(26) == len(plan.MAIN_ORDER) == 31


def test_published_guide_matches_plan(plan, guide) -> None:
    spec, share_code = guide
    assert spec.slug == SLUG
    assert len(spec.stages) == 2
    s1, s2 = spec.stages
    assert s1.allocation_order == plan.STAGE1_NODES
    assert s2.allocation_order == plan.STAGE2_NODES

    steps = [lv for st in spec.stages for lv in st.leveling_steps]
    assert len(steps) >= 12
    assert [lv.id for lv in steps] == [cp["step"] for cp in plan.CHECKPOINTS]
    for before, after in zip(plan.CHECKPOINTS, plan.CHECKPOINTS[1:]):
        assert before["levels"][1] + 1 == after["levels"][0]
    assert "first Lesser Jeweller's Orb on Blade of Night" in " ".join(steps[5].socket_changes)
    shroud = " ".join(steps[8].socket_changes)
    assert "With two sockets keep Second Wind I and Conceal" in shroud
    assert shroud.index("next Lesser Jeweller's Orb") < shroud.index("add Explosive Retreat")

    for st, nodes in ((s1, plan.STAGE1_NODES), (s2, plan.STAGE2_NODES)):
        assert st.stage_type == "campaign_early"
        assert {"mapping", "boss_sustained", "ambush_burst"} <= set(st.scenarios)
        assert st.live_stats["warnings"] == []
        assert set(st.live_stats["character"]["allocated_node_ids"]) == set(nodes)
        attr_gate = [g for g in st.feel_audit["gates"] if g["category"] == "Attributes"]
        assert attr_gate and attr_gate[0]["status"] == "PASS"
    assert s1.live_stats["character"]["level"] == plan.STAGE1_LEVEL
    assert s2.live_stats["character"]["level"] == plan.STAGE2_LEVEL

    # Walkthrough "Pts a–b" ranges cover every point exactly once, in order, within each stage.
    for st, first, last in ((s1, 1, len(plan.STAGE1_MAIN)), (s2, len(plan.STAGE1_MAIN) + 1, len(plan.MAIN_ORDER))):
        covered: list[int] = []
        for lv in st.leveling_steps:
            m = re.match(r"Passive points? (\d+)(?:–(\d+))? \(", lv.passive_tip)
            if m:
                a, b = int(m.group(1)), int(m.group(2) or m.group(1))
                covered.extend(range(a, b + 1))
                # every node named in the tip is the node at that point
                nodes = plan.MAIN_ORDER[a - 1: b]
                assert lv.passive_tip.split("): ", 1)[1].startswith(", then ".join(plan._node_label(n) for n in nodes) + ". ")
        assert covered == list(range(first, last + 1))

    # The rendered tree follows the authored order.
    payload = build_guide_tree_payload(spec)
    assert payload["stages"][0]["order"] == plan.STAGE1_NODES
    assert payload["stages"][1]["order"] == [n for n in plan.STAGE2_NODES if n not in plan.ASC_ORDER]
    assert payload["stages"][1]["ascOrder"] == plan.ASC_ORDER
    assert payload["stages"][1]["ascName"] == "Assassin"

    decoded = decode_guide_share_code(share_code)
    assert decoded.stages[1].allocation_order == plan.STAGE2_NODES


def test_rendered_outputs_have_no_stale_claims(guide) -> None:
    spec, share_code = guide
    md = render_guide_markdown(spec, share_code)
    html = render_guide_html(spec, share_code, embed_mode=False)
    embed = render_guide_html(spec, share_code, embed_mode=True)
    for text in (md, html, embed):
        for stale in (
            "Unmet Dexterity",
            "Dagger Stab has no dual-wield modifier",
            "ends the boss mana problem",
            "Lesser Body Rune (+30 ES)",
            "+30% MORE ASPD Dual-Wielding",
            "support gems have no attribute requirement",
            "uses 5 Str total",
            "Spirit supports like Clarity I",
        ):
            assert stale not in text, stale
    assert "21 Dexterity before Wind Dancer (passive point 8) and 21 Intelligence before Cold Attunement (passive point 9)" in md
    assert "every socketed support adds 5 of its colour" in md.lower()
    assert "130% of base attack speed" in md
    assert "Before passive point 29 you have 31 Dex" in md


@pytest.fixture(scope="module")
def pob_client():
    c = PoB2Client()
    yield c
    c.close()


def test_every_checkpoint_has_no_unmet_requirements_in_pob(plan, pob_client: PoB2Client) -> None:
    rows, problems = plan.verify_checkpoints_in_pob(pob_client)
    assert problems == []
    assert [r["step"] for r in rows] == [cp["step"] for cp in plan.CHECKPOINTS]
    assert all(r["warnings"] == [] for r in rows)
