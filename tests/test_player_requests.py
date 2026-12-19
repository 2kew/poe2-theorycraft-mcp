"""Regression cases from the six public-player trials."""
from __future__ import annotations

from inspect import signature

import pytest

from poe2_mcp import build_planner, guide_preflight, rotation_validation, server, web_guide
from poe2_mcp.condition_checks import measure_curses, prepare_draft
from poe2_mcp.guide_schema import BuildGuideSpec


def _guide(**extra):
    return BuildGuideSpec.model_validate({
        "slug": "test", "title": "A test", "base_class": "Shadow", "ascendancy": "Infiltrator",
        "stages": [{"stage_id": "first", "label": "A", "stage_type": "campaign_early",
                    "level_range": "1-15", **extra}],
    })


@pytest.mark.parametrize("task", ["leveling_guide", "endgame_guide"])
def test_carry_preferences_from_the_first_question(task):
    shadow = server.start_here(task, class_name="Shadow", weapon_type="daggers", main_skill="Whirling Blades")
    prefs = shadow["preferences"]
    assert prefs["rank_main_skills"] == {"class_name": "Shadow", "weapon_type": "Dagger"}
    assert prefs["draft_stage"] == {**prefs["rank_main_skills"], "main_skill": "Whirling Blades"}
    assert prefs["guide"] == {"requested_weapon": "Dagger"}
    assert "way of fighting" not in str(shadow["ask_once"])
    hammer = server.start_here(task, weapon_type="big hammer", playstyle="clear")["preferences"]
    assert hammer["rank_main_skills"] == {"weapon_type": "Two Hand Mace", "playstyle": "clear"}
    assert "coverage" in hammer["compare"]
    assert server.start_here(task)["preferences"]["draft_stage"] == {}


def test_preflight_checks_requested_weapon_on_main_set():
    spec = _guide(live_stats={"character": {"class_name": "Shadow"}, "skills": [{"is_main": True, "weapon_set": 2}],
                              "equipment": {"Weapon 1": {"type": "Dagger"}, "Weapon 1 Swap": {"type": "Bow"}}})
    spec.requested_weapon = "dagger"
    def codes():
        return {f["code"] for f in guide_preflight.run_preflight(spec)}
    assert "wrong_player_weapon" in codes()
    spec.stages[0].live_stats["skills"][0]["weapon_set"] = 1
    assert "wrong_player_weapon" not in codes()
    spec.stages[0].live_stats["character"]["class_name"] = "Druid"
    assert "wrong_player_class" in codes()


def test_no_default_install_or_ledger_write(monkeypatch):
    for fn in (server.save_in_game_build_file, build_planner.save_poe2_build_file):
        assert signature(fn).parameters["install_to_game"].default is False
    monkeypatch.setattr(server.ledger, "record_finding", lambda **kw: kw)
    args = ("trial","test","hypothesis_unverified","not evidence")
    assert server.record_mechanic_finding(*args)["saved"] is False
    assert server.record_mechanic_finding(*args, confirm_write=True)["title"] == "trial"


class Client:
    def __init__(self, fail=False):
        self.removed = []
        self.deleted = []
        self.fail = fail

    def call(self, action, **kw):
        if action == "get_stats":
            return {"stats": {"offense": {"combined_dps": 2000}, "skills": [
                {"index": i, "gems": [{"name": name}]} for i, name in
                enumerate(["Arc", "Elemental Weakness", "Vulnerability"], 1)]}}
        if action == "clone_build":
            assert kw["source_build_id"] == "original"
            return {"build_id": "temp"}
        assert kw["build_id"] == "temp"
        if action == "remove_skill_group":
            self.removed.append(kw["group_index"])
            if self.fail:
                raise RuntimeError("worker error")
            return {"stats": {"offense": {"combined_dps": 1200}}}
        assert action == "delete_session"
        self.deleted.append(kw["build_id"])


def test_measurement_uses_a_clone_and_splits_profiles():
    client = Client()
    curses = measure_curses(client, "original", client.call("get_stats")["stats"])
    result = prepare_draft({"build_id": "original", "guide_stage": {
        "stage_id": "a", "skills": [{"gems": ["Apocalypse"]}],
        "damage_profiles": {"ordinary": {"skill": "Arc", "dps": 2000}}},
        "how_to_play": {"mapping": [], "bossing": []}}, curses)
    assert client.removed == [3, 2] and client.deleted == ["temp"]
    assert "100 Glory" in result["how_to_play"]["bossing"][0]["detail"]
    profiles = result["guide_stage"]["damage_profiles"]
    assert profiles["ordinary"]["dps"] == 1200 and profiles["buffed"]["dps"] == 2000
    profiles["ordinary"]["dps"] = 2000
    spec = _guide(live_stats={"curse_check": result["curse_check"]}, damage_profiles=profiles)
    assert "ordinary_includes_curse" in {f["code"] for f in rotation_validation.validate_rotations(spec)}


def test_clone_cleanup_on_error_and_disabled_curses():
    client = Client(fail=True)
    stats = client.call("get_stats")["stats"]
    assert "unverified" in measure_curses(client, "original", stats)
    assert client.deleted == ["temp"]
    stats["skills"][1]["enabled"] = False
    stats["skills"][2]["is_main"] = True
    assert not measure_curses(client, "original", stats)


def test_activation_and_refills():
    spec = _guide(skills=[{"label": name, "gems": [name, *support]} for name, support in
                          [("Apocalypse", []), ("Mana Remnants", []), ("Ember Fusillade", ["Controlled Destruction"])]])
    spec.how_to_play = {"mapping": [{"skill": "Apocalypse", "detail": "Works on its own once Glory fills. Nothing to press."}]}
    assert {"glory_activation_missing", "critical_refill_blocked"} <= {x["code"] for x in rotation_validation.validate_rotations(spec)}
    spec.how_to_play["mapping"][0]["detail"] = "Use at 100 Glory. The disasters trigger automatically."
    assert "glory_activation_missing" not in {x["code"] for x in rotation_validation.validate_rotations(spec)}
    stage = spec.stages[0]
    stage.feel_audit = {"dps": {"sustained_summary": "Limited by mana."}}
    assert "Limited by mana." in " ".join(web_guide._damage_markdown(stage))


def test_requested_weapon_checks_starter_base_and_unrestricted_skill_set():
    spec = _guide(live_stats={"equipment": {"Weapon 1": {"type": "Dagger"}, "Weapon 1 Swap": {"type": "Bow"}},
                              "skills": [{"is_main": True, "effective_weapon_set": 2}]},
                  leveling_steps=[{"id": "a", "level": "1", "headline": "Start", "gear_bases": ["Crude Bow"]}])
    spec.requested_weapon = "daggers"
    paths = {f["path"] for f in guide_preflight.run_preflight(spec) if f["code"] == "wrong_player_weapon"}
    assert "stages[0].build_id" in paths
    assert any(path.endswith("gear_bases[0]") for path in paths)


@pytest.mark.parametrize("claim", [149000, 153000])
def test_rounded_curse_claim_and_separate_glory_steps(claim):
    spec = _guide(live_stats={"curse_check": {"curses": ["Despair"], "without_curses": 100000, "with_curses": 150000}},
                  skills=[{"label": "Apocalypse", "gems": ["Apocalypse"]}],
                  damage_profiles={"ordinary": {"dps": claim}})
    spec.how_to_play = {"bossing": [{"skill": "Spark", "detail": "Build 100 Glory."},
                                   {"skill": "Apocalypse", "detail": "Activate it. Disasters trigger automatically."}]}
    codes = {f["code"] for f in rotation_validation.validate_rotations(spec)}
    assert "ordinary_includes_curse" in codes
    assert "glory_activation_missing" not in codes


def test_cobra_lash_dependencies_are_distinct_from_projectile_damage():
    from poe2_mcp import gearing
    spec = _guide(live_stats={"offense": {"main_skill_name": "Cobra Lash", "poison_chance": 0, "poison_dps": 0}},
                  skills=[{"label": "Main", "gems": ["Cobra Lash"]}])
    spec.how_to_play = {"mapping": [{"skill": "Cobra Lash", "detail": "Throw into packs."}]}
    def codes():
        return {f["code"] for f in rotation_validation.validate_rotations(spec)}
    assert {"chain_requires_stealth", "poison_source_unverified"} <= codes()
    assert gearing._useless(None, {"name": "Lethal Venom"}, set())
    spec.how_to_play["mapping"][0]["detail"] = "Throw from Stealth."
    spec.stages[0].live_stats["offense"]["poison_chance"] = 30
    assert not {"chain_requires_stealth", "poison_source_unverified"} & codes()
    assert not gearing._useless(None, {"name": "Lethal Venom"}, {"applies_poison"})


def test_third_weapon_set_is_respected():
    spec = _guide(live_stats={"equipment": {"Weapon 1": {"type": "Bow"}, "Weapon 1 Set 3": {"type": "Dagger"}},
                              "skills": [{"is_main": True, "effective_weapon_set": 3}]})
    spec.requested_weapon = "daggers"
    assert not any(f["code"] == "wrong_player_weapon" for f in guide_preflight.run_preflight(spec))
    spec.requested_weapon = "Bow"
    assert any(f["code"] == "wrong_player_weapon" for f in guide_preflight.run_preflight(spec))


def test_curse_database_failure_keeps_draft_unverified(monkeypatch):
    import sqlite3
    from poe2_mcp import condition_checks
    def broken():
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(condition_checks.db, "connect_db", broken)
    client = Client()
    assert "unverified" in measure_curses(client, "original", client.call("get_stats")["stats"])


def test_cobra_lash_is_conditional_clear():
    from poe2_mcp.draft_preferences import clears_packs
    row = {"skill": "Cobra Lash", "tags": ["projectile", "chaining"]}
    assert not clears_packs(row)
    assert clears_packs({**row, "stealth_source": "Bloodstalker"})
