"""Regressions from the fresh-model runs of 2026-12-16: real players' questions, answered by models that had never seen the tools."""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from poe2_mcp import damage_coverage, feel_audit, guide_preflight, guide_schema, impale, profiles, progression_validation, server, usage_limits, web_guide
from poe2_mcp.pob_client import get_pob_client


@pytest.fixture()
def builds() -> Iterator[list[str]]:
    ids: list[str] = []
    yield ids
    for bid in ids:
        get_pob_client().call("delete_session", build_id=bid)


def _new(builds: list[str], *args: Any, **kwargs: Any) -> str:
    bid = server.create_build(*args, **kwargs)["build_id"]
    builds.append(bid)
    return bid


# --- Builds that used to break -----------------------------------------------


def test_chaos_inoculation_guide_renders_and_says_immune(builds: list[str]) -> None:
    bid = _new(builds, "Sorceress", level=90)
    server.modify_passives(bid, alloc_nodes=["Chaos Inoculation"])
    stats = get_pob_client().call("get_stats", build_id=bid)["stats"]
    assert stats["defense"].get("chaos_max_hit") is None and stats["defense"]["chaos_inoculation"]
    audit = feel_audit.audit_build_feel(stats, "endgame")
    assert "is immune to chaos damage" in audit["scores"]["survivability"]["note"] and "chaos immune" in audit["scores"]["survivability"]["note"]
    stage = guide_schema.ProgressionStageSpec(stage_id="a", label="A", level_range="90", stage_type="endgame", live_stats=stats, feel_audit=audit)
    spec = guide_schema.BuildGuideSpec(slug="ci", title="CI", base_class="Sorceress", ascendancy="Stormweaver", stages=[stage])
    assert "Chaos Max Hit `immune`" in web_guide.render_guide_markdown(spec, "")
    web_guide.render_guide_html(spec, "")


def test_minion_skills_report_the_damage_of_their_minions(builds: list[str]) -> None:
    bid = _new(builds, "Witch", level=90)
    one = server.set_skill_setup(bid, [{"name": "Skeletal Sniper"}])["stats"]["offense"]
    assert one["combined_dps"] > 0 and one["minion"]["count"] == 1
    three = server.set_skill_setup(bid, [{"name": "Skeletal Sniper", "count": 3}], group_index=1)["stats"]["offense"]
    assert three["combined_dps"] == pytest.approx(3 * one["combined_dps"], rel=0.01)
    assert any(row["delta_combined_dps"] > 0 for row in server.optimize_supports(bid, top_n=3, max_candidates=12)["top_supports"])


# --- Inputs that were silently misread ---------------------------------------


def test_gem_level_defaults_to_what_the_character_can_use(builds: list[str]) -> None:
    bid = _new(builds, "Warrior", level=14)
    set_up = server.set_skill_setup(bid, ["Earthrend"])
    assert set_up["stats"]["skills"][0]["gems"][0]["level"] == 5
    assert "gem_levels_too_high" not in set_up
    # Passing the character level as the gem level is the mistake a new user makes.
    wrong = server.set_skill_setup(bid, [{"name": "Earthrend", "level": 14}], group_index=1)
    assert "highest is 5" in wrong["gem_levels_too_high"] and "gem level" in wrong["gem_levels_too_high"]


def test_second_ring_does_not_replace_the_first(builds: list[str]) -> None:
    bid = _new(builds, "Warrior", level=60)
    ring = "Rarity: RARE\n{} Loop\nSapphire Ring\nItem Level: 60\n+30 to maximum Life\n"
    assert server.equip_item(bid, raw_text=ring.format("First"))["equipped_slot"] == "Ring 1"
    second = server.equip_item(bid, raw_text=ring.format("Second"))
    assert second["equipped_slot"] == "Ring 2" and "replaced_item" not in second
    assert "First" in server.equip_item(bid, raw_text=ring.format("Third"))["replaced_item"]


def test_hypothesis_refuses_inputs_it_would_ignore(builds: list[str]) -> None:
    bid = _new(builds, "Warrior", level=20)
    with pytest.raises(ValueError, match="Unknown params for multi_hit_overlap: overlap.*expected_overlaps"):
        server.simulate_mechanic_hypothesis(bid, "multi_hit_overlap", {"overlap": 3})


def test_too_many_passives_and_unmet_attributes_are_called_out(builds: list[str]) -> None:
    bid = _new(builds, "Witch", level=2)
    assert "at most" in server.modify_passives(bid, alloc_nodes=["Chaos Inoculation", "Blood Magic", "Resolute Technique"])["over_budget"]
    server.set_skill_setup(bid, [{"name": "Earthrend", "level": 10}])
    assert "Fix the attributes first" in server.optimize_passives(bid, max_distance=3, max_candidates=4)["attribute_warning"]


# --- Search ------------------------------------------------------------------


def test_bases_can_be_limited_to_a_character_level() -> None:
    rows = server.search_bases_and_runes(slot_or_type="bow", kind="bases", max_level=14)["bases"]
    assert rows and max(r["req_level"] for r in rows) <= 14


def test_granted_skills_are_not_called_craftable() -> None:
    unleash = [g for g in server.search_gems("Unleash", limit=5) if g["name"] == "Unleash"]
    assert {g["gem_type"]: g["availability"] for g in unleash} == {"Spell": "granted_only", "Support": "craftable"}
    assert server.search_gems("Comet", limit=1)[0]["availability"] == "craftable"


def test_campaign_rewards_cover_spirit_passives_and_choices() -> None:
    rewards = guide_preflight.schema_help("leveling")["campaign_rewards"]
    assert any("King In The Mists gives +30 to Spirit" in r for r in rewards)
    assert any("Weapon Set Passive Skill Points" in r for r in rewards)
    assert any(" OR " in r for r in rewards)
    assert "campaign_rewards" not in guide_preflight.schema_help("endgame")
    # Passive points are not config switches, so the simulator's own list still leaves them out.
    assert not any("Passive Skill Points" in r["stat"] for r in profiles.load_quest_rewards())


# --- Damage coverage ---------------------------------------------------------


def test_fuelled_skill_variant_is_not_taken_as_permanent() -> None:
    audit = {"stats": {"offense": {"main_skill_name": "Comet", "main_skill_stat_set_label": "Fire-Infused"}}}
    assert "every Comet as 'Fire-Infused'" in damage_coverage.summarize(audit)["counted_on_every_use"][0]
    audit["stats"]["offense"]["main_skill_stat_set_label"] = "Projectile"
    assert "counted_on_every_use" not in damage_coverage.summarize(audit)


def test_blasphemy_wording_is_not_missing_damage() -> None:
    assert damage_coverage.mechanics_of("Socketed Curse Skills apply in an Aura around you") == ()


# --- What players read -------------------------------------------------------


def _audit(**defense: Any) -> dict[str, Any]:
    base = {k: 20000 for k in ("phys_max_hit", "fire_max_hit", "cold_max_hit", "lightning_max_hit", "chaos_max_hit")}
    res = {"fire_res": 75, "cold_res": 75, "lightning_res": 75, "chaos_res": 75, "life": 3000, "life_unreserved": 3000, "movement_speed_mod": 1.3}
    return feel_audit.audit_build_feel(
        {"offense": {"combined_dps": 500000.0, "speed": 2.0}, "defense": {**base, **res, **defense}, "skills": [], "character": {"level": 95}}, "pinnacle"
    )


def test_verdict_names_the_problem_in_plain_words() -> None:
    bad = _audit(phys_max_hit=900)
    assert bad["verdict"] == "Risky for pinnacle bosses. Below the safe minimum: surviving ordinary hits."
    for text in (bad["verdict"], *(g["message"] for g in bad["gates"])):
        assert "ship" not in text and "gate" not in text and "pinnacle floor" not in text


def test_a_weak_spot_caps_the_grade() -> None:
    weak = _audit(phys_max_hit=7200)
    assert weak["scores"]["survivability"]["score"] < 5 and weak["grade"] in ("B", "C")
    assert "surviving hits" in weak["verdict"]


def test_author_only_notes_stay_out_of_the_players_list() -> None:
    def note(code: str, message: str, severity: str = "warning") -> str:
        return web_guide.player_note({"severity": severity, "code": code, "message": message})

    assert note("rotation_above_buffed", "Rotation dps exceeds the buffed peak. Explain which overlapping damage adds to it.") == ""
    assert note("damage_gap_unanswered", "PoB2 leaves out part of this build's damage (Poison): x. The guide does not say so.") == (
        "The damage shown does not include this build's Poison."
    )
    assert "'Viper's Pledge'" in note("unknown_unique", "'Viper's Pledge' is not in the unique item database, so only impossible values were checked.")
    assert note("anything", "Comet needs level 9", "error") == "Comet needs level 9"

    findings = [
        {"severity": "warning", "code": "x", "path": "stages[0]", "message": "Add it to the list.", "player": ""},
        {"severity": "warning", "code": "y", "path": "stages[0]", "message": "raw", "player": "Damage is low here."},
    ]
    spec = guide_schema.BuildGuideSpec(slug="x", title="X", base_class="Witch", ascendancy="Lich", patch="Patch 1.0", validation_findings=findings)
    text = web_guide.render_guide_markdown(spec, "")
    player, author = text.split("## Notes for Whoever Maintains This Guide")
    assert "Damage is low here." in player and "Add it to the list." not in player and "Add it to the list." in author
    assert "**Patch:** 1.0" in text


def test_leveling_guides_explain_the_games_words() -> None:
    stage = guide_schema.ProgressionStageSpec(stage_id="a", label="Act 1", level_range="1-15", stage_type="campaign_early")
    spec = guide_schema.BuildGuideSpec(slug="x", title="X", base_class="Witch", ascendancy="Lich", stages=[stage])
    assert "**Spirit:**" in web_guide.render_guide_markdown(spec, "")
    page = web_guide.render_guide_html(spec, "")
    assert "__GLOSSARY_JSON__" not in page and "New to the game?" in page


# --- From the high-end runs --------------------------------------------------


def test_two_handed_weapon_filter_accepts_the_usual_spelling() -> None:
    assert {g["name"] for g in server.search_gems(weapon_type="Two Handed Sword", limit=50)} == {
        g["name"] for g in server.search_gems(weapon_type="Two Hand Sword", limit=50)
    } != set()


def test_shared_notable_name_asks_which_one(builds: list[str]) -> None:
    bid = _new(builds, "Duelist", level=90)
    with pytest.raises(ValueError, match="1155.*48006"):
        server.modify_passives(bid, alloc_nodes=["Devastation"])


def test_too_many_ascendancy_points_are_called_out(builds: list[str]) -> None:
    bid = _new(builds, "Duelist", "Master at Arms", level=90)
    with server._conn() as conn:
        notables = [r["id"] for r in conn.execute("SELECT id FROM passives WHERE ascendancy = 'Master at Arms' AND node_type = 'Notable'")]
    before = get_pob_client().call("get_stats", build_id=bid)["stats"]["character"]
    refused = server.modify_passives(bid, alloc_nodes=notables)
    assert refused["ok"] is False and refused["error"] == "ascendancy_over_budget"
    assert "a character gets 8" in refused["ascendancy_over_budget"] and "Nothing was changed" in refused["ascendancy_over_budget"]
    # The whole change was rolled back: the same points as before, and the build still works.
    after = get_pob_client().call("get_stats", build_id=bid)["stats"]["character"]
    for kind in ("passive_points_used", "ascendancy_points_used"):
        assert after.get(kind) == before.get(kind), kind
    assert set(after.get("allocated_node_ids") or []) == set(before.get("allocated_node_ids") or [])
    assert server.modify_passives(bid, alloc_nodes=notables[:1])["points_spent"]["ascendancy"] >= 1


def test_skill_charged_in_stages_is_not_read_as_dps(builds: list[str]) -> None:
    bid = _new(builds, "Duelist", level=90)
    server.equip_item(bid, raw_text="Rarity: RARE\nBig\nBalanced Longsword\nItem Level: 82\n", simulation_only=True)
    server.set_skill_setup(bid, ["Worldcutter"])
    assert "measured at 1 of 3 stages" in server.get_build_stats(bid)["damage_not_counted"]["counted_on_every_use"][0]
    server.set_skill_setup(bid, ["Rending Dash"])
    assert "counted_on_every_use" not in server.get_build_stats(bid).get("damage_not_counted", {})


def test_supports_that_need_glory_are_usage_limited() -> None:
    with server._conn() as conn:
        assert "50 Glory" in usage_limits.load_usage_limits(conn)["zerphi's infamy"].condition


def test_custom_modifier_can_put_a_mechanic_into_the_pob_figure() -> None:
    stage = guide_schema.ProgressionStageSpec(
        stage_id="a", label="A", level_range="90", stage_type="endgame",
        live_stats={"offense": {"combined_dps": 176540.0}, "damage_not_counted": {}},
        damage_profiles={"buffed": {"dps": 176540.0}},
    )  # fmt: skip
    gap = {"mechanic": "Damage", "effect": "Each stage adds damage.", "counted_in": "buffed", "adds": 90000}
    plain = {**gap, "handled": "Estimated from the skill text."}
    assert "PoB2's own" in guide_preflight._figure_problem(plain, stage, stage.live_stats["offense"])
    via_mod = {**gap, "handled": "Added through a custom modifier in PoB2."}
    assert "PoB2's own" in guide_preflight._figure_problem(via_mod, stage, stage.live_stats["offense"])
    stage.live_stats["damage_not_counted"]["custom_modifiers_active"] = True
    assert guide_preflight._figure_problem(via_mod, stage, stage.live_stats["offense"]) is None


# --- From the models' critiques of each other --------------------------------


def _skills(builds: list[str], *names: str) -> str:
    bid = _new(builds, "Sorceress", level=90)
    for name in names:
        server.set_skill_setup(bid, [name])
    return bid


def test_rotation_cost_counts_every_button_and_leaves_the_build_alone(builds: list[str]) -> None:
    bid = _skills(builds, "Frost Bomb", "Comet")
    before = server.get_build_stats(bid)["stats"]["offense"]
    out = server.estimate_rotation_cost(bid, [{"skill": "Frost Bomb", "uses": 3}, {"skill": "comet"}], cycle_seconds=1)
    bomb, comet = out["steps"]
    assert bomb["mana_per_use"] > 0 and comet["mana_per_use"] == before["mana_cost"] > 0
    assert out["mana_per_round"] == pytest.approx(3 * bomb["mana_per_use"] + comet["mana_per_use"], abs=0.2)
    assert out["shortest_round_s"] >= out["mana_per_round"] / out["mana_regen_per_s"] - 0.1
    assert out["at_your_pace"]["mana_short_per_round"] > 0 and "too_fast" in out["at_your_pace"]
    after = server.get_build_stats(bid)["stats"]["offense"]
    assert (after["main_skill_name"], after["combined_dps"]) == (before["main_skill_name"], before["combined_dps"])


def test_rotation_cost_refuses_what_it_cannot_measure(builds: list[str]) -> None:
    bid = _skills(builds, "Comet")
    for steps, message in (
        ([], "Pass the rotation"),
        ([{"skill": "Spark"}], "Not a skill of this build: Spark. It has: Comet"),
        ([{"skill": "Comet", "uses": 0}], "above 0"),
        ([{"skill": "Comet", "seconds": 2}], "pays per use"),
        ([{"skill": "Comet", "casts": 2}], "'uses'"),
    ):
        with pytest.raises(ValueError, match=message):
            server.estimate_rotation_cost(bid, steps)


def test_channelled_skill_costs_mana_per_second(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=90)
    server.equip_item(bid, raw_text="Rarity: RARE\nBig\nCinquedea\nItem Level: 82\n", simulation_only=True)
    off = server.set_skill_setup(bid, ["Blade Vortex"])["stats"]["offense"]
    assert off["mana_cost"] == 0 and off["mana_cost_while_channelling"] > 10
    with pytest.raises(ValueError, match="channelled"):
        server.estimate_rotation_cost(bid, [{"skill": "Blade Vortex"}])
    out = server.estimate_rotation_cost(bid, [{"skill": "Blade Vortex", "seconds": 3}])
    assert out["mana_per_round"] == pytest.approx(3 * off["mana_cost_while_channelling"], abs=0.2)
    server.set_skill_setup(bid, ["Viper Strike"])
    assert server.get_build_stats(bid)["stats"]["offense"]["mana_cost_while_channelling"] == 0


def test_the_guides_own_damage_figure_is_what_gets_graded(builds: list[str]) -> None:
    bid = _skills(builds, "Comet")
    stats = get_pob_client().call("get_stats", build_id=bid)["stats"]
    stats["offense"]["combined_dps"] = stats["offense"]["total_dps"] = 2_000_000.0
    held = feel_audit.audit_build_feel(stats, "endgame")
    real = feel_audit.audit_build_feel(stats, "endgame", guide_dps=(100_000, "DPS over the whole rotation"))
    assert real["scores"]["bossing"]["score"] < held["scores"]["bossing"]["score"]
    assert "whole rotation" in real["scores"]["bossing"]["note"] and "against" in real["scores"]["bossing"]["note"]
    assert "reached after" not in held["scores"]["bossing"]["note"]
    assert real["scores"]["bossing"]["note"].startswith("100,000 ")


def test_weapon_set_badge_only_where_it_tells_the_player_something() -> None:
    def text(*sets: str) -> str:
        skills = [guide_schema.SkillGroupSpec(label=f"S{i}", gems=["Comet"], weapon_set=s) for i, s in enumerate(sets)]
        stage = guide_schema.ProgressionStageSpec(stage_id="a", label="A", level_range="90", stage_type="endgame", skills=skills)
        spec = guide_schema.BuildGuideSpec(
            slug="x", title="X", base_class="Witch", ascendancy="Lich", stages=[stage],
            how_to_play={"mapping": [{"skill": "Comet", "weapon_set": "Both", "detail": "Cast it."}]},
        )  # fmt: skip
        return web_guide.render_guide_markdown(spec, "")

    assert "[Both]" not in text("Both", "Both")
    assert "[Both]" in text("Both", "Set 2")


def test_basic_attacks_need_no_gem_entry() -> None:
    assert progression_validation.is_basic_attack("Bow Shot") and not progression_validation.is_basic_attack("Comet")


def test_required_unique_is_named_first() -> None:
    def text(worn: str) -> str:
        stage = guide_schema.ProgressionStageSpec(
            stage_id="a", label="A", level_range="90", stage_type="endgame",
            live_stats={"equipment": {"Helmet": {"name": worn}}},
            gear_priorities=[{"slot": "Helmet", "target_base": "Wicker Tiara", "unique_option": "Visage", "must_have_stats": ["Life"]}],
        )  # fmt: skip
        return web_guide.render_guide_markdown(guide_schema.BuildGuideSpec(slug="x", title="X", base_class="Witch", ascendancy="Lich", stages=[stage]), "")

    assert "Visage (Wicker Tiara)" in text("Visage, Wicker Tiara")
    assert "Wicker Tiara, or the unique Visage" in text("Brood Crown, Wicker Tiara")


def test_player_is_told_about_hand_edited_numbers() -> None:
    note = web_guide.player_note({"code": "custom_modifiers_active", "severity": "warning", "message": "x"})
    assert "changed the Path of Building numbers by hand" in note


def test_held_skill_is_measured_at_the_chosen_stage(builds: list[str]) -> None:
    bid = _new(builds, "Sorceress", level=90)
    quick = server.set_skill_setup(bid, ["Flameblast"])["stats"]["offense"]
    full = server.set_skill_setup(bid, [{"name": "Flameblast", "stage_count": 99}])["stats"]["offense"]
    assert quick["charged_in_stages"]["stages"] < full["charged_in_stages"]["stages"] == full["charged_in_stages"]["max_stages"]
    assert full["average_hit"] > quick["average_hit"]
    said = server.get_build_stats(bid)["damage_not_counted"]["counted_on_every_use"][0]
    assert "stage_count" in said


DAGGER = "Rarity: RARE\nTwin\nCinquedea\nItem Level: 82\nExtracts an additional Impale on Hit\n"


def test_dagger_used_in_both_weapon_sets_is_listed_for_both(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=90)
    server.equip_item(bid, raw_text=DAGGER, slot_name="Weapon 1", simulation_only=True)

    client = get_pob_client()
    raw = client.call("export_build", build_id=bid)["xml"]
    item_id = re.search(r'<Slot itemId="(\d+)"[^>]*name="Weapon 1"', raw).group(1)  # type: ignore[union-attr]
    shared = re.sub(r'<Slot itemId="\d+"([^>]*name="Weapon 1 Swap")', rf'<Slot itemId="{item_id}"\1', raw)
    assert shared != raw
    both = client.call("import_build", code_or_xml=shared)["build_id"]
    builds.append(both)
    rows = [i for i in client.call("audit_unparsed_mods", build_id=both)["items"] if "additional Impale" in i["line"]]
    assert [r["slots"] for r in rows] == [["Weapon 1", "Weapon 1 Swap"]]
    audit = {"passives": [], "items": rows}
    assert impale._active_lines(audit, 1) == [("Weapon 1", rows[0]["line"])]
    assert impale._active_lines(audit, 2) == [("Weapon 1 Swap", rows[0]["line"])]


def test_empty_slots_are_reported(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=90)
    unused = server.get_build_stats(bid)["stats"]["unused_slots"]
    assert "Amulet: empty" in unused and "Helmet: empty" in unused
    server.equip_item(bid, raw_text="Rarity: RARE\nNeck\nLapis Amulet\nItem Level: 82\n", simulation_only=True)
    server.equip_item(bid, raw_text=DAGGER, slot_name="Weapon 1", simulation_only=True)
    unused = server.get_build_stats(bid)["stats"]["unused_slots"]
    assert "Amulet: no anoint" in unused and any(u.startswith("Weapon 2: empty off hand (a shield") for u in unused)


def test_a_hand_that_should_be_bare_is_not_called_empty(builds: list[str]) -> None:
    def empty(bid: str) -> bool:
        return "Weapon 1: empty" in server.get_build_stats(bid)["stats"]["unused_slots"]

    monk = _new(builds, "Monk", level=90)
    server.set_skill_setup(monk, gems=["Tempest Flurry"], set_as_main=True)
    assert empty(monk)
    server.modify_passives(monk, alloc_nodes=["Hollow Palm Technique"])
    assert not empty(monk)
    thrower = _new(builds, "Ranger", level=90)
    server.set_skill_setup(thrower, gems=["Lightning Arrow"], set_as_main=True)
    assert empty(thrower)
    server.set_skill_setup(thrower, gems=["Acidic Concoction"], group_index=1, set_as_main=True)  # only works with empty hands
    assert not empty(thrower)


def test_author_is_warned_about_pinnacle_labels_tool_words_and_empty_slots() -> None:
    stage = guide_schema.ProgressionStageSpec(
        stage_id="late", label="Endgame (Pinnacle)", level_range="95", stage_type="endgame", summary="One unparsed line.",
        live_stats={"character": {"level": 95}, "unused_slots": ["Amulet: no anoint"]},
    )  # fmt: skip
    spec = guide_schema.BuildGuideSpec(slug="p", title="P", base_class="Shadow", ascendancy="Infiltrator", core_mechanic="Hit things.", stages=[stage])
    codes = {f["code"] for f in guide_preflight.run_preflight(spec)}
    assert {"stage_label_promises_pinnacle", "tool_word_in_player_text", "unused_slot"} <= codes
    stage.stage_type, stage.summary, stage.live_stats["unused_slots"] = "pinnacle", "Fine.", []
    codes = {f["code"] for f in guide_preflight.run_preflight(spec)}
    assert not {"stage_label_promises_pinnacle", "tool_word_in_player_text", "unused_slot"} & codes


def test_an_open_figure_needs_no_assumptions() -> None:
    profile = {"skill": "A", "variant": "B", "enemy": "C", "dps": None, "assumptions": [], "method": "Not modeled."}
    assert guide_preflight._check_damage_profiles({"rotation": profile}, "s") == []
    found = guide_preflight._check_damage_profiles({"rotation": {**profile, "dps": 5}}, "s")
    assert [f["path"] for f in found] == ["s.damage_profiles.rotation.assumptions"]


def test_spirit_per_skill_is_measured(builds: list[str]) -> None:
    bid = _new(builds, "Sorceress", level=90)
    groups = server.set_skill_setup(bid, ["Arctic Armour"])["stats"]["skills"]
    assert groups[0]["spirit_reserved"] > 0


def test_anoint_typed_as_a_plain_line_counts(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=90)
    text = "Rarity: RARE\nNeck\nLapis Amulet\nItem Level: 82\nImplicits: 2\n+14 to Intelligence\nAllocates Lasting Trauma\n"
    server.equip_item(bid, raw_text=text, simulation_only=True)
    assert "Amulet: no anoint" not in server.get_build_stats(bid)["stats"]["unused_slots"]
