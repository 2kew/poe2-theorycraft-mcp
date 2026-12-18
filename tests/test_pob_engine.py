"""Live headless PoB2 1.0 simulation tests (Deadeye & Shadow, items, skills, passives, round-trip)."""

from __future__ import annotations

import pytest

from poe2_mcp import profiles
from poe2_mcp.db import connect_db, resolve_passive_ids
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_codec import decode_pob_code


@pytest.fixture(scope="module")
def pob_client():
    c = PoB2Client()
    yield c
    c.close()


def test_deadeye_build_and_roundtrip(pob_client: PoB2Client) -> None:
    created = pob_client.call("create_build", class_name="Deadeye", level=90, name="DeadeyeTest")
    bid = created["build_id"]
    assert created["stats"]["character"]["class_name"] == "Ranger"
    assert created["stats"]["character"]["ascendancy_name"] == "Deadeye"
    assert created["stats"]["character"]["tree_version"] == "1_0"

    bow_raw = """Rarity: Rare
Storm Gale
Heavy Bow
Adds 75 to 140 Physical Damage
+24% increased Attack Speed
+2.5% to Critical Hit Chance"""
    pob_client.call("equip_item", build_id=bid, raw_text=bow_raw, slot_name="Weapon 1")

    chest_raw = """Rarity: Rare
Ranger Coat
Waxed Jacket
+90 to maximum Life
+40% to Fire Resistance
+40% to Cold Resistance
+40% to Lightning Resistance
+40 to Spirit"""
    pob_client.call("equip_item", build_id=bid, raw_text=chest_raw, slot_name="Body Armour")

    with connect_db() as conn:
        node_ids = resolve_passive_ids(conn, ["Honed Instincts", "Gathering Winds"])

    pob_client.call("modify_passives", build_id=bid, alloc_ids=node_ids)
    pob_client.call(
        "set_skill_setup" if False else "set_skill_group",
        build_id=bid,
        group_index=1,
        gems=[
            {"name": "Lightning Arrow", "level": 20, "quality": 20},
            {"name": "Charged Shots II", "level": 1},
        ],
        set_as_main=True,
    )
    cfg = pob_client.call(
        "set_config",
        build_id=bid,
        config={"enemyIsBoss": "Pinnacle", "useFrenzyCharges": True},
    )
    st = cfg["stats"]
    assert st["offense"]["combined_dps"] > 200
    assert st["defense"]["life"] > 800
    assert st["defense"]["spirit"] >= 40
    assert st["character"]["passive_points_used"] >= 5
    assert st["character"]["ascendancy_points_used"] >= 2

    # Clone isolation check
    cloned = pob_client.call("clone_build", source_build_id=bid)
    cid = cloned["build_id"]
    assert cloned["stats"]["offense"]["combined_dps"] == pytest.approx(st["offense"]["combined_dps"], rel=1e-5)
    pob_client.call("unequip_slot", build_id=cid, slot_name="Weapon 1")
    orig_after = pob_client.call("get_stats", build_id=bid)["stats"]
    assert orig_after["offense"]["combined_dps"] == pytest.approx(st["offense"]["combined_dps"], rel=1e-5)

    # Export -> decode -> re-import exact round trip
    exp = pob_client.call("export_build", build_id=bid)
    xml_decoded = decode_pob_code(exp["pob_code"])
    assert "<PathOfBuilding" in xml_decoded
    reimp = pob_client.call("import_build", code_or_xml=exp["pob_code"], name="Reimported")
    rst = reimp["stats"]
    assert rst["character"]["class_name"] == "Ranger"
    assert rst["character"]["ascendancy_name"] == "Deadeye"
    assert rst["offense"]["combined_dps"] == pytest.approx(st["offense"]["combined_dps"], rel=1e-4)
    assert rst["defense"]["life"] == st["defense"]["life"]
    assert rst["character"]["passive_points_used"] == st["character"]["passive_points_used"]


def test_shadow_assassin_build(pob_client: PoB2Client) -> None:
    created = pob_client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=93, name="Shadow93")
    bid = created["build_id"]
    assert created["stats"]["character"]["class_name"] == "Shadow"
    assert created["stats"]["character"]["ascendancy_name"] == "Assassin"
    assert created["stats"]["character"]["level"] == 93

    claw_raw = """Rarity: Rare
Nightfang
Forked Claw
Adds 45 to 95 Physical Damage
+20% increased Attack Speed
+3% to Critical Hit Chance"""
    # Use a Dagger/Claw base present in 1.0 bases if Forked Claw isn't, let's look up a real 1.0 Claw or Dagger from DB
    with connect_db() as conn:
        from poe2_mcp.db import search_bases_and_runes
        res = search_bases_and_runes(conn, "", kind="bases", slot_or_type="Dagger", limit=1)
        base_name = res["bases"][0]["name"]

    dagger_raw = f"""Rarity: Rare
Nightfang
{base_name}
Adds 45 to 95 Physical Damage
+22% increased Attack Speed
+2% to Critical Hit Chance"""
    eq = pob_client.call("equip_item", build_id=bid, raw_text=dagger_raw, slot_name="Weapon 1")
    assert eq["stats"]["equipment"]["Weapon 1"]["base_name"] == base_name


def test_shadow_native_patch_10_dagger_skills(pob_client: PoB2Client) -> None:
    created = pob_client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=26, name="Dagger10")
    bid = created["build_id"]
    pob_client.call("set_config", build_id=bid, config={"enemyIsBoss": "None"})
    pob_client.call(
        "equip_item",
        build_id=bid,
        slot_name="Weapon 1",
        raw_text="""Rarity: Rare
Test Moon Dagger
Moon Dagger
Adds 9 to 18 Physical Damage
60% increased Physical Damage
12% increased Attack Speed
+150 to Accuracy Rating
""",
    )
    pob_client.call(
        "equip_item",
        build_id=bid,
        slot_name="Weapon 2",
        raw_text="""Rarity: Rare
Test Skinning Knife
Skinning Knife
Adds 8 to 15 Physical Damage
55% increased Physical Damage
10% increased Attack Speed
+150 to Accuracy Rating
""",
    )
    # Allocate enough Dex/Int to equip Moon Dagger + Lv 8 gems cleanly
    pob_client.call(
        "modify_passives",
        build_id=bid,
        alloc_ids=[44683, 10364, 55342, 17248, 53960, 49220, 8975, 61196, 56045, 11604, 17088],
        attr_switches={"55342": "dex", "17248": "dex", "53960": "int", "8975": "dex", "61196": "int", "56045": "dex", "11604": "int", "17088": "int"},
    )
    for skill_name in ("Blade of Night", "Shadow Assault", "Cobra Lash"):
        res = pob_client.call(
            "set_skill_group",
            build_id=bid,
            group_index=1,
            label=skill_name,
            gems=[{"name": skill_name, "level": 5}, {"name": "Rapid Attacks I", "level": 1}],
            set_as_main=True,
        )
        off = res["stats"]["offense"]
        assert res["stats"]["warnings"] == []
        assert off["main_skill_name"] == skill_name
        assert off["combined_dps"] > 50.0
        assert off["crit_chance"] >= 14.0
        assert off["speed"] > 1.5


def test_campaign_progression_profiles_and_xml_roundtrip(pob_client: PoB2Client) -> None:
    cfg_act1 = profiles.build_progression_config("act1_end")
    assert cfg_act1["questAct 1FreythornKing In The Mists"] is True
    assert cfg_act1["questAct 3Azak BogIgnagduk"] is False
    assert cfg_act1["questInterlude 3Kriar VillageLythara"] is False

    b1 = pob_client.call(
        "create_build",
        class_name="Shadow",
        level=14,
        name="Act1Profile",
        config=cfg_act1,
    )["build_id"]
    st1 = pob_client.call("get_stats", build_id=b1)["stats"]
    assert st1["defense"]["spirit"] == 30
    assert st1["defense"]["cold_res"] == 10
    assert st1["defense"]["fire_res"] == 0
    assert st1["defense"]["lightning_res"] == 0

    exp = pob_client.call("export_build", build_id=b1)
    b1_reimp = pob_client.call("import_build", code_or_xml=exp["pob_code"], name="Act1Reimp")["build_id"]
    st1_reimp = pob_client.call("get_stats", build_id=b1_reimp)["stats"]
    assert st1_reimp["defense"]["spirit"] == 30
    assert st1_reimp["defense"]["cold_res"] == 10
    assert st1_reimp["defense"]["fire_res"] == 0

    cfg_act2 = profiles.build_progression_config("act2_trial1")
    b2 = pob_client.call("create_build", class_name="Shadow", level=26, name="Act2Profile", config=cfg_act2)["build_id"]
    st2 = pob_client.call("get_stats", build_id=b2)["stats"]
    assert st2["defense"]["spirit"] == 30
    assert st2["defense"]["fire_res"] == -10
    assert st2["defense"]["lightning_res"] == -10


def test_stat_set_ambush_dual_wield_and_no_hit_guard(pob_client: PoB2Client) -> None:
    bid = pob_client.call(
        "create_build",
        class_name="Shadow",
        ascendancy="Assassin",
        level=26,
        name="StatSetTest",
        config=profiles.build_progression_config("act2_trial1", enemy_is_boss="Boss"),
    )["build_id"]
    pob_client.call(
        "modify_passives",
        build_id=bid,
        alloc_ids=[44683, 10364, 55342, 17248, 53960, 49220, 8975, 61196, 56045, 11604, 17088],
        attr_switches={"55342": "dex", "17248": "dex", "53960": "int", "8975": "dex", "61196": "int", "56045": "dex", "11604": "int", "17088": "int"},
    )
    dagger_1 = """Rarity: Rare
Test Moon
Moon Dagger
Adds 9 to 18 Physical Damage
60% increased Physical Damage
12% increased Attack Speed
+150 to Accuracy Rating"""
    dagger_2 = """Rarity: Rare
Test Skinning
Skinning Knife
Adds 8 to 15 Physical Damage
55% increased Physical Damage
10% increased Attack Speed
+150 to Accuracy Rating"""

    # Single-wield baseline (create group 1 then Dagger Stab at group 2)
    pob_client.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=dagger_1)
    sw_bon = pob_client.call(
        "set_skill_group",
        build_id=bid,
        group_index=1,
        gems=[{"name": "Blade of Night", "level": 8, "stat_set_index": 1}],
        set_as_main=True,
    )["stats"]["offense"]["speed"]
    sw_ds = pob_client.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Dagger Stab", "level": 5}], set_as_main=False)
    assert sw_ds["stats"]["skills"][1]["gems"][0]["gem_id"] == "Metadata/Items/Gems/SkillGemPlayerDefaultDagger"

    # Equip off-hand dagger -> Dual-wielding grants +30% MORE ASPD on Normal Strikes and resolves DW Dagger Stab variant
    pob_client.call("equip_item", build_id=bid, slot_name="Weapon 2", raw_text=dagger_2)
    dw_ds = pob_client.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Dagger Stab", "level": 5}], set_as_main=False)
    assert dw_ds["stats"]["skills"][1]["gems"][0]["gem_id"] == "Metadata/Items/Gems/SkillGemPlayerDefaultDaggerDagger"

    r_norm = pob_client.call(
        "set_skill_group",
        build_id=bid,
        group_index=1,
        gems=[{"name": "Blade of Night", "level": 8, "stat_set_index": "Normal Strikes"}],
        set_as_main=True,
        include_in_full_dps=True,
    )
    assert r_norm["stats"]["offense"]["main_skill_stat_set_index"] == 1
    assert r_norm["stats"]["offense"]["main_skill_stat_set_label"] == "Normal Strikes"
    assert r_norm["stats"]["offense"]["speed"] > sw_bon * 1.15

    r_amb = pob_client.call(
        "set_skill_group",
        build_id=bid,
        group_index=1,
        gems=[{"name": "Blade of Night", "level": 8, "stat_set_index": "Ambushing"}],
        set_as_main=True,
        include_in_full_dps=True,
    )
    assert r_amb["stats"]["offense"]["main_skill_stat_set_index"] == 2
    assert r_amb["stats"]["offense"]["main_skill_stat_set_label"] == "Ambushing"
    assert r_amb["stats"]["offense"]["combined_dps"] != pytest.approx(r_norm["stats"]["offense"]["combined_dps"])

    # StatSetIndex survives XML round-trip
    exp = pob_client.call("export_build", build_id=bid)
    reimp = pob_client.call("import_build", code_or_xml=exp["pob_code"], name="AmbushRoundtrip")
    assert reimp["stats"]["offense"]["main_skill_stat_set_index"] == 2
    assert reimp["stats"]["offense"]["main_skill_stat_set_label"] == "Ambushing"

    # Ethereal Knives StatSet 2 ("Stealth") has display_statset_no_hit_damage -> must NOT calculate hit DPS
    ek1 = pob_client.call("set_skill_group", build_id=bid, group_index=3, gems=[{"name": "Ethereal Knives", "level": 5, "stat_set_index": 1}], set_as_main=True)
    ek2 = pob_client.call("set_skill_group", build_id=bid, group_index=3, gems=[{"name": "Ethereal Knives", "level": 5, "stat_set_index": 2}], set_as_main=True)
    assert ek1["stats"]["offense"]["combined_dps"] > 0.0
    assert ek2["stats"]["offense"]["main_skill_stat_set_label"] == "Stealth"
    assert ek2["stats"]["offense"]["combined_dps"] == 0.0


def test_evaluate_build_scenarios_and_full_dps_breakdown(pob_client: PoB2Client) -> None:
    bid = pob_client.call(
        "create_build",
        class_name="Shadow",
        ascendancy="Assassin",
        level=26,
        name="ScenarioTest",
        config=profiles.build_progression_config("act2_trial1"),
    )["build_id"]
    pob_client.call("modify_passives", build_id=bid, alloc_ids=[44683, 10364, 55342, 17248, 53960, 49220, 8975, 61196, 56045, 11604, 17088, 62841, 53941, 42750, 37691, 56453], attr_switches={"55342": "dex", "17248": "dex", "53960": "int", "8975": "dex", "61196": "int", "56045": "dex", "11604": "int", "17088": "int"})
    pob_client.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: Rare\nW1\nMoon Dagger\nAdds 9 to 18 Physical Damage\n60% increased Physical Damage\n12% increased Attack Speed\n+150 to Accuracy Rating")
    pob_client.call("equip_item", build_id=bid, slot_name="Weapon 2", raw_text="Rarity: Rare\nW2\nSkinning Knife\nAdds 8 to 15 Physical Damage\n55% increased Physical Damage\n10% increased Attack Speed\n+150 to Accuracy Rating")
    pob_client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Blade of Night", "level": 8}], set_as_main=True, include_in_full_dps=True)

    before_sessions = set(pob_client.call("list_sessions")["build_ids"])
    scen = profiles.evaluate_build_scenarios(pob_client, bid, progression_profile="act2_trial1", mapping_config={"conditionFullLife": True})
    after_sessions = set(pob_client.call("list_sessions")["build_ids"])
    assert after_sessions == before_sessions  # Temp clone deleted cleanly

    sc = scen["scenarios"]
    assert sc["mapping"]["enemy_is_boss"] == "None"
    assert sc["boss_sustained"]["enemy_is_boss"] == "Boss"
    assert sc["boss_sustained"]["defense"]["spirit"] == 30
    assert sc["boss_sustained"]["sustained_dps"] < sc["mapping"]["combined_dps"]
    assert sc["ambush_burst"]["stat_set_label"] == "Ambushing"
    assert len(sc["mapping"]["full_dps_breakdown"]) >= 2
    # PoB2 now writes Blade of Night's attack flags itself; the fallback only fills stat sets left without any.
    assert isinstance(scen["inferred_base_flags"], list)
    assert all(p["flags"] and "attack" in p["flags"] for p in scen["inferred_base_flags"])
    assert sc["mapping"]["combined_dps"] > 0
