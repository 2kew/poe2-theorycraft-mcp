"""A player who just cloned the project, knows little about the game and asks a vague question must still get good help."""

from __future__ import annotations

import inspect
import io
import json
import re
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlsplit

import pytest

from poe2_mcp import damage_coverage, datamine, db, drafting, gear_validation, guide_preflight, health, keywords, progression_validation, server, trade_search, upgrades, web_guide, workflows
from poe2_mcp.config import DATA_DIR
from poe2_mcp.pob_client import get_pob_client

ROOT = Path(__file__).resolve().parents[1]


# --- Installation -------------------------------------------------------------


def test_every_library_the_code_needs_is_declared() -> None:
    declared = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for name in ("lupa", "mcp", "pydantic", "pywin32"):
        assert f'"{name}>=' in declared


def test_setup_and_readme_use_the_tested_pob2_revision() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "python scripts/setup.py" in readme
    assert "fetch --depth 1 origin" not in readme, "a revision typed into the README goes out of date"


def test_an_install_without_a_local_snapshot_knows_removed_gems_and_anoints(tmp_path: Path) -> None:
    from scripts.build_index import build_index

    if not (DATA_DIR / "pob2_dump.json").exists():
        pytest.skip("needs the index built once")
    lookup = json.loads(datamine.PACKAGED_LOOKUP.read_text(encoding="utf-8"))
    assert "game_path" not in lookup and "fingerprint" not in lookup
    path = tmp_path / "new.db"
    build_index(use_existing_dump=True, db_path=path, datamine_snapshot=lookup)
    with db.connect_db(path) as conn:
        assert "Bleed I" not in {g["name"] for g in db.search_gems(conn, "Bleed I", gem_type="Support")}
        assert conn.execute("SELECT COUNT(*) FROM passives WHERE anoint_recipe_json != '[]'").fetchone()[0] > 500
        assert conn.execute("SELECT COUNT(*) FROM gems WHERE availability = 'unknown'").fetchone()[0] < 50


def test_nobody_is_sent_to_read_game_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(datamine, "detect_poe2_install", lambda *_: tmp_path)
    monkeypatch.setattr(datamine, "_client_fingerprint", lambda *_: {"game": "newer"})
    found = datamine.check_client_freshness(datamine_dir=tmp_path)
    assert found["client_detected"] and not found["needs_datamine"]


def test_a_half_finished_install_is_reported_with_its_fix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert health.setup_problems() == []
    for module in (health, server):
        monkeypatch.setattr(module, "DB_PATH", tmp_path / "none.db")
    reply = server.get_patch_info()
    assert "setup.py" in reply["setup_problems"][0]["fix"]
    monkeypatch.setattr(health, "POB2_DIR", tmp_path)
    assert "not installed" in health.setup_problems()[0]["problem"]


def test_connection_help_names_this_computers_paths() -> None:
    text = health.connect_help()
    assert health.mcp_entry()["command"] in text and "\\" not in health.mcp_entry()["command"]
    for app in ("Claude Code", "Claude Desktop", "Codex", "OpenCode"):
        assert app in text


# --- Guidance for the AI --------------------------------------------------------


def test_the_important_rules_survive_a_cut_after_2000_characters() -> None:
    start = server.INSTRUCTIONS[:2000]
    for needed in ("start_here", "find_upgrades", "damage_not_counted", "get_patch_info", "improve_before_publishing", "setup_problems"):
        assert needed in start, needed


def test_workflows_only_name_tools_that_exist() -> None:
    tools = {m.group(1) for m in re.finditer(r"@mcp\.tool\(\)\ndef (\w+)", (ROOT / "src/poe2_mcp/server.py").read_text(encoding="utf-8"))}
    other = {  # fields, stage types and other words with an underscore
        "how_to_play", "weapon_set", "mechanic_upkeep", "baseline_build_id", "second_pass", "live_checks_run", "improve_before_publishing", "damage_not_counted", "campaign_early", "campaign_late",
        "early_maps", "leveling_steps", "gem_levels", "gear_bases", "progression_profile", "max_level", "sign_in_required", "import_warnings",
        "build_id", "endgame_guide", "still_to_fix", "weapon_base", "class_name", "from_build_id", "guide_stage", "not_good_yet",
        "setup_check", "fix_first", "main_skill_name", "player_limits",
    }  # fmt: skip
    upgrade_args = {"budget_exalted", "keep_gear", "self_found"}
    assert upgrade_args <= inspect.signature(server.find_upgrades).parameters.keys()
    other.update(upgrade_args)
    for task, flow in workflows.WORKFLOWS.items():
        assert 1 <= len(flow["questions"]) <= 3
        words = set(re.findall(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b", " ".join(flow["steps"])))
        assert words <= tools | other, (task, words - tools - other)


def test_start_here_never_leaves_a_new_player_stuck() -> None:
    assert set(server.start_here()["choose_task"]) == set(workflows.WORKFLOWS)
    reply = server.start_here("Leveling guide")
    assert all(q["default"] for q in reply["ask_once"]["questions"])
    assert server.start_here("improve_character")["steps"]


# --- Finding upgrades -------------------------------------------------------------

BAD_RING = "Rarity: RARE\nBad Ring\nRuby Ring\nItem Level: 80\nImplicits: 1\n+25% to Fire Resistance\n+12 to Strength\n+30 to Accuracy Rating"
AMULET = "Rarity: RARE\nPlain Amulet\nGold Amulet\nItem Level: 80\nImplicits: 2\n{enchant}Allocates Insulated Treads\n15% increased Rarity of Items found\n+60 to maximum Life"
BOW = "Rarity: RARE\nGood Bow\nGemini Bow\nItem Level: 82\nImplicits: 1\n+1 to maximum number of Arrows\n150% increased Physical Damage\nAdds 25 to 45 Physical Damage"


@pytest.fixture(scope="module")
def ranger() -> Iterator[str]:
    bid = server.create_build("Ranger", "Deadeye", level=90)["build_id"]
    for slot, text in (("Weapon 1", BOW), ("Ring 1", BAD_RING), ("Amulet", AMULET)):
        server.equip_item(bid, slot, raw_text=text, simulation_only=True)
    server.set_skill_setup(bid, ["Lightning Arrow"])
    yield bid
    get_pob_client().call("delete_session", build_id=bid)


@pytest.fixture(scope="module")
def found(ranger: str) -> dict[str, Any]:
    return server.find_upgrades(ranger, goal="damage", budget_exalted=30)


def test_upgrades_are_measured_and_explained(found: dict[str, Any]) -> None:
    by_change = {r["change"]: r for r in found["upgrades"]}
    ring = next(r for name, r in by_change.items() if "Ring 1" in name)
    assert ring["damage_pct"] > 3 and ring["look_for"]
    query = json.loads(parse_qs(urlsplit(ring["trade_url"]).query)["q"][0])["query"]
    assert query["filters"]["trade_filters"]["filters"]["price"]["max"] == 30 and query["stats"][0]["type"] == "weight"
    anoint = next(r for name, r in by_change.items() if name.startswith("Anoint"))
    assert anoint["now"] == "Insulated Treads" and anoint["cost"].count(",") == 2
    assert any(name.startswith("Lightning Arrow: add") for name in by_change)
    assert not any(key.startswith("_") for row in found["upgrades"] + found["other_anoints"] + found["best_for_survival"] for key in row)
    # The same measurements ranked by toughness, so a build that dies sees what keeps it alive without a second scan.
    assert found["best_for_survival"] and all(r["toughness_pct"] >= 2 and r["change"] for r in found["best_for_survival"])
    assert isinstance(found["passive_points_left"], int) and "toughness_pct" in found["how_to_use"]


def test_free_fixes_come_first(found: dict[str, Any]) -> None:
    text = " ".join(f["fix"] for f in found["fix_first"])
    assert "Boots: empty" in text and "Raise resistances to 75%" in text and "ascendancy points" in text


def test_existing_character_can_skip_trade_even_outside_ssf(ranger: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args, **kwargs):
        pytest.fail("Self-found advice must not construct a trade search")

    monkeypatch.setattr(upgrades.trade_search, "trade_url", unexpected)
    result = server.find_upgrades(ranger, goal="damage", areas=["gear"], self_found=True)
    assert result["upgrades"] and "trade_url" not in json.dumps(result)
    assert "Buy " not in json.dumps(result)
    assert all(row["change"].startswith("Find or craft") for row in result["upgrades"])


def test_suggested_items_are_possible_in_the_game(ranger: str) -> None:
    items = upgrades.gear_upgrades(get_pob_client(), ranger, "damage", league="Standard")["upgrades"]
    assert {"Ring 1", "Amulet"} <= {r["slot"] for r in items}
    for r in items:
        errors = [f for f in gear_validation.validate_item(r["_raw"]) if f["severity"] == "error"]
        assert not errors, (r["slot"], errors)


def test_a_suggested_item_keeps_resistances_and_what_pob2_cannot_count() -> None:
    item = {
        "key": "Ring 1", "base_name": "Ruby Ring", "category": "accessory.ring",
        "weights": [{"id": "explicit.stat_1", "text": "# to maximum Life", "weight": 1.0, "mean": 50}],
        "lines": [{"text": "10% increased Impale Magnitude", "kind": "explicit", "n": 1}, {"text": "+9 to Strength", "kind": "explicit", "n": 2}],
    }  # fmt: skip
    plan = upgrades.realistic_item(item, 90, {"10% increased Impale Magnitude"}, ("#% to cold resistance",))
    assert [line["n"] for line in plan["keep"]] == [1]
    assert any("Cold Resistance" in line["text"] for line in plan["lines"]) and any("maximum Life" in line["text"] for line in plan["lines"])


def test_bad_arguments_are_explained(ranger: str) -> None:
    for kwargs in ({"goal": "dps"}, {"budget_exalted": -1}, {"areas": ["gems"]}):
        with pytest.raises(Exception, match="Use|goal is|above 0"):
            server.find_upgrades(ranger, **kwargs)


# --- Guides -------------------------------------------------------------------------


def test_a_guide_with_a_weak_item_says_so_before_publishing(ranger: str) -> None:
    spec = guide_preflight.guide_template("endgame")
    text = json.dumps(spec)
    spec = json.loads(re.sub(r"<replace:[^>]*>", "text", text))
    spec["stages"][0] |= {"build_id": ranger, "stage_type": "endgame", "damage_gaps": [], "trade_budget": 70}
    spec["stages"][0]["skills"][0]["gems"] = ["Lightning Arrow"]
    parsed, _ = guide_preflight.parse_guide_spec(spec)
    parsed.stages[0].pob_code = get_pob_client().call("export_build", build_id=ranger)["pob_code"]
    rows = web_guide._check_weak_points(parsed, get_pob_client())
    assert {"weak_item"} <= {r["code"] for r in rows}
    assert web_guide._add_trade_searches(parsed, get_pob_client(), remeasure=True) == []
    assert parsed.stages[0].trade_searches["Ring 1"]["max"] == 70
    report = guide_preflight.build_report(rows)
    assert report["ok"] and "Ring 1" in " ".join(report["improve_before_publishing"])


# --- Trade league -------------------------------------------------------------------


def test_links_follow_the_running_league(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POE2_TRADE_LEAGUE", raising=False)
    leagues = [{"id": n, "realm": "poe2"} for n in ("HC New League", "New League", "Standard", "Hardcore")]
    monkeypatch.setattr(trade_search, "urlopen", lambda *a, **k: io.BytesIO(json.dumps({"result": leagues}).encode()))
    trade_search.current_league.cache_clear()
    try:
        assert trade_search.current_league() == "New League"
        trade_search.current_league.cache_clear()

        def offline(*a: Any, **k: Any) -> None:
            raise OSError

        monkeypatch.setattr(trade_search, "urlopen", offline)
        assert trade_search.current_league() == trade_search.TRADE_LEAGUE
    finally:
        trade_search.current_league.cache_clear()


def _sketch(**stage):
    from poe2_mcp.guide_schema import BuildGuideSpec

    char = {"level": 12, "passive_points_used": 0, "ascendancy_points_used": 0}
    base = {
        "stage_id": "act1", "label": "Act 1", "level_range": "Lv 1-15", "stage_type": "campaign_early",
        "live_stats": {"character": char, "skills": [{"gems": [{"name": "Mace Strike", "support": False}]}]},
        "feel_audit": {"grade": "D", "gates": [{"status": "FAIL", "message": "Damage is low."}]},
    }
    return BuildGuideSpec(slug="x", title="x", base_class="Warrior", ascendancy="None", stages=[{**base, **stage}])


def test_a_sketch_is_not_a_finished_guide():
    """A fresh model published one stage with no passives and no supports as a beginner's leveling guide."""
    from poe2_mcp.guide_preflight import check_finished

    found = check_finished(_sketch())
    assert {f["code"] for f in found if f["severity"] == "error"} == {
        "unfinished_supports", "unfinished_passives", "not_playable", "leveling_guide_stops_early", "no_damage",
    }
    assert all(f["repair"] for f in found)
    # Hypothetical gear is an experiment, and a part of the campaign can be what the player asked for.
    spec = _sketch(simulation_only=True)
    spec.covers_only = "Act 1, as asked"
    assert [(f["severity"], f["code"]) for f in check_finished(spec)] == [("warning", "partial_guide")]


def test_supports_on_a_side_skill_or_switched_off_do_not_count():
    from poe2_mcp.guide_preflight import check_finished
    from poe2_mcp.guide_schema import BuildGuideSpec

    off = [{"name": f"Support {i}", "support": True, "enabled": False} for i in range(5)]
    stage = {
        "stage_id": "end", "label": "Endgame", "level_range": "Lv 90+", "stage_type": "endgame",
        "live_stats": {
            "character": {"level": 90, "passive_points_used": 110, "ascendancy_points_used": 8},
            "offense": {"combined_dps": 1},
            "skills": [{"is_main": True, "gems": [{"name": "Arc", "support": False}]}, {"is_main": False, "enabled": False, "gems": [{"name": "Spark", "support": False}, *off]}],
        },
        "feel_audit": {"grade": "C", "gates": []},
    }
    spec = BuildGuideSpec(slug="x", title="x", base_class="Sorceress", ascendancy="Stormweaver", stages=[stage, {**stage, "stage_id": "end2"}])
    codes = {f["code"] for f in check_finished(spec) if f["severity"] == "error"}
    assert {"unfinished_supports", "no_damage", "one_price_only"} <= codes


def test_the_published_guides_are_finished():
    from poe2_mcp.guide_preflight import check_finished
    from poe2_mcp.guide_schema import BuildGuideSpec

    for path in (ROOT / "docs" / "guides").glob("*.guide.json"):
        spec = BuildGuideSpec(**json.loads(path.read_text(encoding="utf-8"))["spec"])
        assert [f["message"] for f in check_finished(spec) if f["severity"] == "error"] == [], path.name


def test_realistic_gear_fills_a_naked_character():
    """A fresh model had to invent twelve items by hand, left both flasks empty and stopped at 38% cold resistance."""
    build_id = server.create_build("Monk", level=85, name="Gear")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Falling Thunder"}])
    got = server.equip_realistic_gear(build_id, price="medium", weapon_base="Aegis Quarterstaff")
    slots = {row["slot"] for row in got["equipped"]}
    assert {"Weapon 1", "Body Armour", "Helmet", "Gloves", "Boots", "Belt", "Amulet", "Ring 1", "Ring 2", "Flask 1", "Flask 2"} <= slots
    assert min(v for k, v in got["after"]["resistances"].items() if k != "Chaos") >= 75
    assert got["after"]["damage"] > 0 and "do_this_first" in got
    boots = next(row for row in got["equipped"] if row["slot"] == "Boots")
    assert any("Movement Speed" in mod for mod in boots["mods"])
    xml = get_pob_client().call("export_build", build_id=build_id)["xml"]
    assert [f["message"] for f in gear_validation.validate_gear(xml) if f["severity"] == "error"] == []
    # What is worn stays, unless the caller asks for a replacement.
    assert server.equip_realistic_gear(build_id, price="expensive")["equipped"] == []
    better = server.equip_realistic_gear(build_id, price="expensive", replace=True)
    assert better["after"]["damage"] > got["after"]["damage"]


def test_spending_passive_points_leaves_none_over():
    """Fresh models left 11 of 11 and 20 of 84 passive points unspent."""
    build_id = server.create_build("Monk", ascendancy="Invoker", level=50, name="Points")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Falling Thunder"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Quarterstaff", price="cheap")
    got = server.spend_passive_points(build_id)
    assert got["points_left"] <= 3 and got["ascendancy_points_left"] == 0
    assert got["after"]["damage"] > 2 * got["before"]["damage"]
    char = get_pob_client().call("get_stats", build_id=build_id)["stats"]["character"]
    assert char["passive_points_used"] <= progression_validation.usual_passive_points(50) and char["ascendancy_points_used"] == 4


def test_a_level_brings_its_resistance_penalty_and_quest_rewards():
    low = server.create_build("Warrior", level=12, name="Low")
    high = server.create_build("Warrior", level=90, name="High")
    assert (low["progression"], high["progression"]) == ("act1_end", "endgame")
    assert low["stats"]["defense"]["fire_res"] >= 0 > high["stats"]["defense"]["fire_res"]
    raised = server.set_class_and_level(low["build_id"], level=90)
    assert raised["progression"] == "endgame" and raised["stats"]["defense"]["fire_res"] == high["stats"]["defense"]["fire_res"]


def test_adding_an_aura_keeps_the_main_skill():
    build_id = server.create_build("Ranger", level=45, name="Aura")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Lightning Arrow"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Zealot Bow")
    got = server.set_skill_setup(build_id, gems=[{"name": "Wind Dancer"}])
    assert got["main_skill_kept"] and got["stats"]["offense"]["main_skill_name"] == "Lightning Arrow"
    assert len(get_pob_client().call("get_stats", build_id=build_id)["stats"]["skills"]) >= 2


def test_adding_a_herald_keeps_the_main_skill_unless_asked():
    """Herald of Ash shows a little damage of its own, which used to make it the main skill of an imported character."""
    build_id = server.create_build("Ranger", level=45, name="Herald")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Lightning Arrow"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Zealot Bow")
    got = server.set_skill_setup(build_id, gems=[{"name": "Herald of Ash"}])
    assert got["main_skill_kept"] and got["stats"]["offense"]["main_skill_name"] == "Lightning Arrow"
    chosen = server.set_skill_setup(build_id, group_index=got["group_index"], set_as_main=True)
    assert "main_skill_kept" not in chosen and chosen["stats"]["offense"]["main_skill_name"] != "Lightning Arrow"


def test_a_skill_that_runs_dry_is_reported():
    build_id = server.create_build("Monk", level=85, name="Dry")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Falling Thunder"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Aegis Quarterstaff")
    with server._conn() as conn:
        fixes = [row["fix"] for row in upgrades.fix_first(get_pob_client(), conn, build_id)]
    assert any("runs out of mana" in fix for fix in fixes), fixes


def test_no_build_is_called_hand_adjusted_by_default():
    """PoB2 keeps an empty block for custom modifiers, so every guide used to say that its numbers were changed by hand."""
    build_id = server.create_build("Monk", level=20, name="Plain")["build_id"]
    assert "custom_modifiers_active" not in str(server.get_build_stats(build_id))
    server.set_custom_mods(build_id, mods=["+30 to Spirit"], group_title="Campaign Quest Rewards")
    assert "custom_modifiers_active" in str(server.get_build_stats(build_id)), "PoB2's quest setting already gives this Spirit"
    server.set_custom_mods(build_id, mods=[], group_title="Campaign Quest Rewards", mode="clear")
    server.set_config(build_id, config={"questAct 1FreythornKing In The Mists": False})
    server.set_custom_mods(build_id, mods=["+30 to Spirit"], group_title="Campaign Quest Rewards")
    assert "custom_modifiers_active" not in str(server.get_build_stats(build_id)), "every player has the quest rewards of their level"
    server.set_custom_mods(build_id, mods=["+1000 to Spirit"], group_title="Campaign Quest Rewards")
    assert "+1000 to Spirit" in str(server.get_build_stats(build_id)["damage_not_counted"]["custom_modifiers_active"])
    server.set_custom_mods(build_id, mods=[], group_title="Campaign Quest Rewards", mode="clear")
    server.set_custom_mods(build_id, mods=["+30 to Spirit", "+30 to Spirit", "+40 to Spirit"], group_title="Campaign Quest Rewards")
    assert "custom_modifiers_active" in str(server.get_build_stats(build_id)), "a level 20 character cannot have the Spirit of Act 3 and 4 yet"
    server.set_custom_mods(build_id, mods=[], group_title="Campaign Quest Rewards", mode="clear")
    server.set_custom_mods(build_id, mods=["50% more Damage"], group_title="Campaign Quest Rewards")
    assert "custom_modifiers_active" in str(server.get_build_stats(build_id))


@pytest.mark.parametrize("pair", ["Fire and Cold", "Fire and Lightning", "Cold and Lightning"])
def test_every_two_stone_ring_is_possible(pair):
    raw = f"Rarity: RARE\nLoop\nTwo-Stone Ring\nItem Level: 60\nImplicits: 1\n+14% to {pair} Resistances\n+50 to maximum Life"
    assert guide_preflight.validate_raw_item(raw)["obtainable"] is True


def test_a_quarterstaff_can_be_found_by_its_name():
    found = server.search_bases_and_runes(kind="bases", slot_or_type="Quarterstaff", max_level=85)["bases"]
    assert found and all("Quarterstaff" in b["name"] for b in found[:5])
    assert "slot_or_type" in server.search_bases_and_runes(query="evasion energy shield", kind="bases")["no_match"]


def test_a_recommended_link_is_affordable():
    build_id = server.create_build("Monk", level=85, name="Link")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Falling Thunder"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Aegis Quarterstaff")
    got = server.optimize_supports(build_id, fill_slots=5, max_candidates=120)
    with server._conn() as conn:
        rare = {r[0] for r in conn.execute("SELECT name FROM gems WHERE is_lineage = 1")}
    assert got["recommended_added_links"] and not {r["name"] for r in got["recommended_added_links"]} & rare
    assert all("cost" in r for r in got["top_supports"] if r["name"] in rare)


# --- A whole stage in one call ------------------------------------------------


def test_strong_skills_are_ranked_for_the_class_and_level():
    ranked = server.rank_main_skills("Ranger", 14, top=40)
    names = [r["skill"] for r in ranked["skills"]]
    assert "Lightning Arrow" in names and names == [r["skill"] for r in sorted(ranked["skills"], key=lambda r: -r["damage"])]
    assert "Fireball" not in names, "a Ranger cannot pay for its Intelligence"
    for name in names:
        assert progression_validation.best_gem_level(name, 14), name
    only_bow = server.rank_main_skills("Ranger", 14, weapon_type="bow", top=40)["skills"]
    assert only_bow and {r["weapon"] for r in only_bow} == {"Bow"}


@pytest.fixture(scope="module")
def two_stages() -> list[dict[str, Any]]:
    first = server.draft_stage("Boneshatter", 15, class_name="Warrior", price="cheap")
    return [first, server.draft_stage("Sunder", 60, from_build_id=first["build_id"], ascendancy="Titan", price="cheap")]


def test_a_drafted_stage_is_finished_and_playable(two_stages):
    stages = []
    for drafted in two_stages:
        assert drafted["grade"] != "D" and "too_weak" not in drafted
        stats = get_pob_client().call("get_stats", build_id=drafted["build_id"])["stats"]
        assert not [w for w in stats["warnings"] if "Unmet" in w]
        assert stats["defense"]["spirit_unreserved"] >= 0
        main = next(g for g in stats["skills"] if g["is_main"])
        assert [g["name"] for g in main["gems"] if g["support"]] == drafted["supports"] == drafted["guide_stage"]["skills"][0]["gems"][1:]
        stages.append({**drafted["guide_stage"], "live_stats": stats})
    spec = web_guide.BuildGuideSpec(slug="x", title="x", base_class="Warrior", ascendancy="Titan", covers_only="a test", stages=stages)
    assert [f for f in guide_preflight.check_finished(spec) if f["severity"] == "error"] == []
    assert stages[1]["ascendancy_order"] and stages[1]["level_range"] == "Lv 16-60"


def test_the_tree_of_the_next_stage_grows_out_of_the_last_one(two_stages):
    nodes = [set(get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]["character"]["allocated_node_ids"]) for d in two_stages]
    assert len(nodes[0] - nodes[1]) <= 1  # only the class start may differ


def test_a_stage_says_what_to_use_before_its_main_skill_is_available(two_stages):
    early, late = (d["guide_stage"]["leveling_steps"] for d in two_stages)
    assert early[0]["level"].startswith("Lv 1-")
    assert [s["level"] for s in late] == ["Lv 16-30", "Lv 31-60"] and "Boneshatter" in late[0]["headline"]
    for step in (*early, *late):
        start = int(re.search(r"\d+", step["level"])[0])
        for gem, gem_level in step["gem_levels"].items():
            assert gem_level <= progression_validation.best_gem_level(gem, start)
        with server._conn() as conn:
            for base in step["gear_bases"]:
                assert conn.execute("SELECT req_level FROM bases WHERE name = ?", (base,)).fetchone()[0] <= start


def test_a_draft_explains_what_is_wrong(two_stages):
    with pytest.raises(Exception, match="first be used at level"):
        server.draft_stage("Hammer of the Gods", 15, class_name="Warrior")
    with pytest.raises(Exception, match="lowest level to the highest"):
        server.draft_stage("Boneshatter", 12, from_build_id=two_stages[0]["build_id"])
    with pytest.raises(Exception, match="cannot be used with a Bow"):
        server.draft_stage("Boneshatter", 15, class_name="Warrior", weapon_type="Bow")


# --- Nothing is ignored in silence -------------------------------------------


def test_an_unknown_option_is_an_error_and_not_ignored():
    import asyncio

    with pytest.raises(Exception, match="not_an_option.*options are: task"):
        asyncio.run(server.mcp.call_tool("start_here", {"task": "leveling_guide", "not_an_option": 1}))


def test_weapon_types_match_whole_names():
    for wanted, forbidden in (("Bow", "Crossbow"), ("Quarterstaff", "Bow")):
        rows = server.search_gems(weapon_type=wanted, limit=50)
        assert rows and all(wanted in r["weapon_types"] for r in rows)
        assert any(forbidden not in r["weapon_types"] for r in rows)
    with pytest.raises(Exception, match="Use one of"):
        server.search_gems(weapon_type="Laser")


def test_a_recommended_link_says_that_nothing_was_added(ranger: str):
    res = server.optimize_supports(ranger, fill_slots=2, max_candidates=20)
    if res["recommended_added_links"]:
        assert "Nothing was added" in res["next_step"] and all("applied" not in r for r in res["recommended_added_links"])


def test_balanced_looks_after_the_weaker_side():
    from poe2_mcp import gearing

    need = {"resists": {}, "dps": 70000.0, "phys_max_hit": 1500.0}
    assert gearing._weights("balanced", need, "endgame") == (upgrades.GOALS["survival"], True)
    assert gearing._weights("balanced", {**need, "dps": 5000.0, "phys_max_hit": 4000.0}, "endgame")[0] == upgrades.GOALS["damage"]
    assert gearing._weights("damage", need, "endgame")[0] == upgrades.GOALS["damage"]


def _rain_of_arrows(*supports):
    build_id = server.create_build("Ranger", level=88, name="Rain")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Rain of Arrows"}])
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Zealot Bow")
    if supports:
        server.set_skill_setup(build_id, gems=[{"name": n} for n in ("Rain of Arrows", *supports)], group_index=1)
    return get_pob_client().call("get_stats", build_id=build_id)["stats"]["offense"]


def test_a_cooldown_stops_the_arrows_from_raining():
    """PoB2 counts falling arrows without a pause, so Hourglass (a 10 second cooldown) looked like more damage."""
    plain, hourglass = _rain_of_arrows(), _rain_of_arrows("Hourglass")
    assert plain["time_hitting"] == 1 and hourglass["cooldown"] > 8
    assert 0.1 < hourglass["time_hitting"] < 0.6
    assert hourglass["combined_dps"] < plain["combined_dps"]


def test_a_skill_that_pretends_to_hit_with_everything_is_called_a_best_case():
    said = damage_coverage.summarize({"stats": {"offense": _rain_of_arrows()}})
    assert "best case" in str(said["counted_on_every_use"])
    rows = server.rank_main_skills("Ranger", level=88)
    marked = {r["skill"] for r in rows["skills"] if r.get("every_hit_counted")}
    assert "Rain of Arrows" in marked and "Lightning Arrow" not in marked and rows["ascendancies_to_choose_from"]


def test_charges_and_passive_names_are_explained():
    got = keywords.explain(["Frenzy Charge", "Avidity"])
    assert "Charges" in got["definitions"] and "Frenzy Charge" in got["names_of_passives"]["Avidity"]


def test_buffs_that_cannot_work_are_not_suggested():
    with server._conn() as conn:
        offense = {"bleed_dps": 0, "poison_dps": 0, "shock_chance_on_hit": 0, "freeze_chance_on_hit": 0}
        names = ["Arcane Parry", "Magma Barrier", "Herald of Blood", "War Banner", "Barkskin"]
        kept = {b["skill"] for b in drafting._buffs_to_consider(conn, 100, names, "Rain of Arrows", offense, "Fire Quiver")}
    assert kept == {"War Banner", "Barkskin"}


def test_a_new_player_is_told_which_ascendancies_there_are():
    with server._conn() as conn:
        assert drafting._ascendancies(conn, "Ranger") == ["Deadeye", "Pathfinder"]


def test_a_wand_that_grants_a_skill_does_not_mix_up_the_stages():
    """The next stage swaps the wand. Its granted skill then moves in the list, and the main skill used to be written over it."""
    first = server.draft_stage("Arc", 75, class_name="Sorceress", ascendancy="Stormweaver", price="cheap")
    second = server.draft_stage("Arc", 88, from_build_id=first["build_id"], ascendancy="Stormweaver", price="medium")
    groups = get_pob_client().call("get_stats", build_id=second["build_id"])["stats"]["skills"]
    arcs = [g for g in groups if g["gems"][0]["name"] == "Arc"]
    assert len(arcs) == 1 and arcs[0]["is_main"] and "weapon_set" not in arcs[0]
    granted = next(g for g in groups if g.get("slot") == "Weapon 1")
    with pytest.raises(Exception, match="an item or passive grants"):
        server.set_skill_setup(second["build_id"], gems=[{"name": "Fireball"}], group_index=granted["index"])


def test_removing_an_earlier_skill_keeps_the_main_skill():
    build_id = server.create_build("Ranger", level=45, name="Order")["build_id"]
    for name in ("Vine Arrow", "Lightning Arrow", "Gas Arrow"):
        server.set_skill_setup(build_id, gems=[{"name": name}], set_as_main=name == "Lightning Arrow")
    groups = get_pob_client().call("get_stats", build_id=build_id)["stats"]["skills"]
    vine = next(g["index"] for g in groups if g["gems"][0]["name"] == "Vine Arrow")
    after = get_pob_client().call("remove_skill_group", build_id=build_id, group_index=vine)
    assert after["stats"]["offense"]["main_skill_name"] == "Lightning Arrow"


def test_full_dps_and_cast_speed_agree_with_the_cooldown_correction():
    client = get_pob_client()
    build_id = server.create_build("Ranger", level=88, name="Full")["build_id"]
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Zealot Bow")
    # Isolate the cooldown effect. A bare Ranger cannot fund repeated attacks without help,
    # so Hourglass can legitimately improve long-fight DPS by giving mana time to recover.
    server.set_custom_mods(build_id, mods=["1000% increased Mana Regeneration Rate"], group_title="Test")
    index = server.set_skill_setup(build_id, gems=[{"name": "Rain of Arrows"}], include_in_full_dps=True)["group_index"]
    plain = client.call("measure_changes", build_id=build_id, changes=[])["baseline"]["dps"]
    draft = client.call("measure_changes", build_id=build_id, changes=[], drafting=True)["baseline"]
    assert draft["reported_dps"] == plain
    server.set_skill_setup(build_id, gems=[{"name": "Rain of Arrows"}, {"name": "Hourglass"}], group_index=index, include_in_full_dps=True)
    assert len(client.call("get_stats", build_id=build_id)["stats"]["offense"]["full_dps_breakdown"]) == 1
    assert client.call("measure_changes", build_id=build_id, changes=[])["baseline"]["dps"] < plain

    caster = server.create_build("Sorceress", level=88, name="Ball")["build_id"]
    server.set_skill_setup(caster, gems=[{"name": "Ball Lightning"}, {"name": "Hourglass"}])
    before = client.call("get_stats", build_id=caster)["stats"]["offense"]
    server.set_custom_mods(caster, mods=["100% increased Cast Speed"], group_title="Test")
    after = client.call("get_stats", build_id=caster)["stats"]["offense"]
    assert before["time_hitting_estimated"] and after["combined_dps"] >= before["combined_dps"]


def test_a_two_stone_ring_has_one_pair_of_resistances():
    raw = "Rarity: RARE\nLoop\nTwo-Stone Ring\nItem Level: 60\nImplicits: 2\n+14% to Fire and Cold Resistances\n+14% to Cold and Lightning Resistances\n+50 to maximum Life"
    assert any(f["severity"] == "error" for f in gear_validation.validate_item(raw))



def test_every_trade_link_keeps_the_price_cap():
    measured = {"level": 75, "items": [
        {"key": "Ring 1", "rarity": "UNIQUE", "name": "Ventor's Gamble", "base_name": "Gold Ring", "lines": [], "weights": []},
        {"key": "Flask 1", "rarity": "MAGIC", "name": "Flask", "base_name": "Ultimate Life Flask", "category": "flask.life", "lines": [], "weights": []},
    ]}
    found = trade_search.build_trade_searches(measured, "early_maps", budget=10)
    assert found["Ring 1"]["max"] == 10 and found["Flask 1"]["max"] == 10


def test_an_unmet_attribute_names_what_needs_it_and_a_useless_curse_comes_first():
    """Testers could not tell which gem needed 126 Intelligence, and a level 17 curse was counted on level 82 enemies."""
    build_id = server.create_build("Witch", level=85, name="Needs")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Fireball"}])
    server.set_skill_setup(build_id, gems=[{"name": "Despair", "level": 5}], set_as_main=False)
    with server._conn() as conn:
        fixes = [f["fix"] for f in upgrades.fix_first(get_pob_client(), conn, build_id)]
    assert any(f.startswith("Unmet Intelligence") and "needed by" in f and "Despair level 5" in f for f in fixes)
    assert any("Despair does nothing to enemies above level" in f for f in fixes)


def test_the_stats_say_which_damage_number_to_quote():
    """A tester saw 49,705, 49,441 and 8,108 side by side: Full DPS left out the main skill, which was not ticked."""
    build_id = server.create_build("Witch", level=60, name="Quote")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Fireball"}], include_in_full_dps=False)
    server.set_skill_setup(build_id, gems=[{"name": "Frostbolt"}], set_as_main=False, include_in_full_dps=True)
    stats = server.get_build_stats(build_id)
    quote, off = stats["dps_to_quote"], stats["stats"]["offense"]
    # One number for the skill the build is named after, the same one that is graded. PoB2's own figures stand apart.
    # This character has no Mana for a whole fight, and the text names both numbers.
    assert 0 < quote["main_skill"] < stats["reachable_damage"]["main_skill_dps"]
    assert f"{quote['main_skill']:,.0f}" in quote["note"] and "until the Mana or Life runs out" in quote["note"]
    assert quote["pob2"]["main_skill"] == pytest.approx(off["combined_dps"], rel=1e-3)
    assert off["full_dps"] > 0 and quote["pob2"]["all_skills_together"] == pytest.approx(off["full_dps"] + off["combined_dps"], rel=1e-3)
    assert "is not one of them" in quote["note"]


def test_one_quest_gives_one_of_its_rewards():
    """A quest gives one choice. Typing two of Seven Pillars' choices in a quest block, or one of a quest beside PoB2's own setting, is changing numbers by hand."""
    build_id = server.create_build("Monk", level=70, name="Pillars")["build_id"]
    server.set_custom_mods(build_id, mods=["12% increased Cooldown Recovery Rate"], group_title="Campaign Quest Rewards")
    assert "custom_modifiers_active" not in str(server.get_build_stats(build_id))
    refused = server.set_config(build_id, config={"questInterlude 2QimahSeven Pillars": "+5 to all Attributes"})
    assert refused["error"] == "invalid_config_input" and "set_custom_mods" in refused["message"]
    server.set_custom_mods(build_id, mods=["25% increased Stun Threshold"], group_title="Campaign Quest Rewards", mode="replace")
    assert "custom_modifiers_active" not in str(server.get_build_stats(build_id))
    server.set_config(build_id, config={"questAct 3Venom CryptsVenom Draught": "25% increased Mana Regeneration Rate"})
    assert "custom_modifiers_active" in str(server.get_build_stats(build_id)), "PoB2's own setting already picks this quest's reward"
    server.set_config(build_id, config={"questAct 3Venom CryptsVenom Draught": "None"})
    server.set_custom_mods(build_id, mods=["12% increased Cooldown Recovery Rate", "+5% to all Elemental Resistances"], group_title="Campaign Quest Rewards", mode="replace")
    stats = str(server.get_build_stats(build_id))
    assert "custom_modifiers_active" in stats and "all Elemental Resistances" in stats


def test_a_weapon_the_character_can_hold_is_found_even_if_it_is_old():
    """At level 90 every new bow needs about 150 Dexterity. A character with 7 must still get a bow it can use."""
    from poe2_mcp import gearing

    build_id = server.create_build("Witch", level=90, name="Bowless")["build_id"]
    server.set_skill_setup(build_id, gems=[{"name": "Lightning Arrow", "level": 1}])
    with server._conn() as conn:
        base = gearing.best_weapon_base(get_pob_client(), conn, build_id, ["Bow"])
        need = conn.execute("SELECT req_dex FROM bases WHERE name = ?", (base,)).fetchone()["req_dex"] or 0
    assert need <= 7, base


def test_a_new_skill_with_another_weapon_keeps_the_old_weapon_until_it_is_usable():
    """Lightning Arrow until level 21 was paired with the crossbow of the next skill."""
    first = server.draft_stage("Lightning Arrow", 15, class_name="Ranger")
    second = server.draft_stage("Glacial Bolt", 24, from_build_id=first["build_id"])
    steps = second["guide_stage"]["leveling_steps"]
    with server._conn() as conn:
        classes = [conn.execute("SELECT item_class FROM bases WHERE name = ?", (s["gear_bases"][0],)).fetchone()["item_class"] for s in steps]
    assert classes == ["Bow", "Crossbow"], (steps, classes)
    stats = server.get_build_stats(second["build_id"])["stats"]
    assert "Lightning Arrow" not in str(stats["skills"]) and not stats["warnings"]


def test_a_delayed_skill_is_corrected_in_full_dps_when_another_skill_is_selected():
    """Sol: Rain of Arrows with Hourglass, ticked for Full DPS but not the main skill, kept its uncorrected number."""
    client = get_pob_client()
    build_id = server.create_build("Ranger", level=88, name="Both")["build_id"]
    server.equip_realistic_gear(build_id, slots=["Weapon 1"], weapon_base="Zealot Bow")
    rain = server.set_skill_setup(build_id, gems=[{"name": "Rain of Arrows"}, {"name": "Hourglass"}], include_in_full_dps=True)["group_index"]
    alone = client.call("get_stats", build_id=build_id)["stats"]["offense"]["combined_dps"]
    server.set_skill_setup(build_id, gems=[{"name": "Lightning Arrow"}], include_in_full_dps=False)
    off = client.call("get_stats", build_id=build_id)["stats"]["offense"]
    assert off["main_skill_name"] == "Lightning Arrow"
    entry = next(e for e in off["full_dps_breakdown"] if e["name"] == "Rain of Arrows")
    assert entry["dps"] == pytest.approx(alone, rel=0.02) and off["full_dps"] == pytest.approx(alone, rel=0.02)
    assert rain


def test_the_tools_own_group_names_are_not_called_unknown_game_words():
    said = keywords.explain(["Extra hits", "Curses and Marks"])
    assert not said["not_defined_by_the_game"] and set(said["group_names_of_damage_not_counted"]) == {"Extra hits", "Curses and Marks"}


def test_upgrade_and_unique_rankings_take_the_same_goal_words():
    from poe2_mcp import optimizer

    assert optimizer._checked_objective("survival", ("balanced", "dps", "combined_dps", "ehp")) == "ehp"


def test_a_best_case_number_is_explained_to_the_player():
    note = web_guide.player_note({"code": "damage_best_case", "severity": "warning", "message": "PoB2 lets one enemy be hit 9 times per second"})
    assert "best case" in note and "PoB2" not in note
