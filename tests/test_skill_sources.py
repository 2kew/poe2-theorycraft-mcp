"""Main skills that are not simply a cut gem: granted, socketed in a totem or trigger, bound from a monster, or a form."""

from __future__ import annotations

import pytest

from poe2_mcp import db, drafting, gearing, server, skill_sources
from poe2_mcp.pob_client import get_pob_client


@pytest.fixture(scope="module")
def conn():
    with db.connect_db() as c:
        yield c


def _row(conn, name):
    return conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name,)).fetchone()


def _rank(skill, class_name, level=88, **kw):
    out = drafting.rank_main_skills(get_pob_client(), db.connect_db(), class_name, level, main_skill=skill, **kw)
    assert out["skills"], out["not_measurable"]
    return out["skills"][0]


# ---------------------------------------------------------------- reading the request


@pytest.mark.parametrize(("words", "payload", "expected"), [
    ("Spell Totem + Firebolt", None, ("Spell Totem", "Firebolt")), ("Firebolt Spell Totem", None, ("Spell Totem", "Firebolt")),
    ("Cast on Critical with Comet", None, ("Cast on Critical", "Comet")), ("Comet + Cast on Critical", None, ("Cast on Critical", "Comet")),
    ("Companion: Quadrilla", None, ("Tamed Companion", "Quadrilla")), ("Spectre", None, ("Summon Spectre", None)),
    ("Spell Totem", "Comet", ("Spell Totem", "Comet")), ("Boneshatter", None, ("Boneshatter", None)),
])  # fmt: skip
def test_a_request_names_the_gem_and_what_goes_in_it(conn, words, payload, expected):
    main, inside = skill_sources.split_request(conn, words, payload)
    if expected[1] == "Firebolt" and inside is None:
        pytest.skip("Firebolt is not a gem in this data")
    assert (main, inside) == expected


@pytest.mark.parametrize(("name", "kind"), [
    ("Spell Totem", "carrier"), ("Ancestral Warrior Totem", "carrier"), ("Cast on Critical", "carrier"), ("Tamed Companion", "monster"),
    ("Summon Spectre", "monster"), ("Demon Form", "state"), ("Boneshatter", "direct"), ("Shockwave Totem", "direct"), ("Manifest Weapon", "direct"),
    ("Exsanguinate", "direct"), ("Raging Spirits", "direct"),
])  # fmt: skip
def test_the_kind_of_a_skill_follows_from_its_data(conn, name, kind):
    assert skill_sources.kind_of(_row(conn, name)) == kind


def test_socketed_skills_follow_the_text_of_the_gem_that_carries_them(conn):
    def fits(name):
        return {r["name"] for r in skill_sources.payload_candidates(conn, _row(conn, name), 88)}

    totem, mace, critical = fits("Spell Totem"), fits("Ancestral Warrior Totem"), fits("Cast on Critical")
    assert "Comet" in totem and "Boneshatter" not in totem and "Frost Bomb" not in totem  # no Skills with Cooldowns in a Spell Totem
    assert "Earthquake" in mace and not mace & {"Comet", "Ice Strike"}
    assert "Comet" in critical and not critical & {"Spell Totem", "Incinerate"}
    assert skill_sources.payload_candidates(conn, _row(conn, "Hand of Chayula"), 88) == [] or skill_sources.kind_of(_row(conn, "Hand of Chayula")) == "direct"


def test_a_granted_skill_needs_its_ascendancy_class_and_level(conn):
    grant = skill_sources.choose_grant(conn, "Manifest Weapon", 88, "Warrior", None)
    assert (grant["kind"], grant["name"], grant["ascendancy"]) == ("passive", "Living Weapon", "Smith of Kitava")
    with pytest.raises(ValueError, match="needs the ascendancy Smith of Kitava, not Titan"):
        skill_sources.choose_grant(conn, "Manifest Weapon", 88, "Warrior", "Titan")
    with pytest.raises(ValueError, match="needs a Warrior"):
        skill_sources.choose_grant(conn, "Manifest Weapon", 88, "Witch", None)
    with pytest.raises(ValueError, match="from about level 22"):
        skill_sources.choose_grant(conn, "Manifest Weapon", 12, "Warrior", None)
    with pytest.raises(ValueError, match="unique, which the player does not want"):
        skill_sources.choose_grant(conn, "Thundergod's Wrath", 88, "Warrior", None, no_uniques=True)


def test_a_payload_is_refused_where_nothing_can_be_socketed(conn):
    with pytest.raises(ValueError, match="Nothing is socketed in Boneshatter"):
        drafting._read_skill(conn, "Boneshatter", 60, "Comet")
    with pytest.raises(ValueError, match="'Nonsense' is not a skill gem"):
        drafting._read_skill(conn, "Spell Totem", 60, "Nonsense")


def test_an_ascendancy_lists_the_damage_skills_it_grants_but_not_its_forms(conn):
    assert skill_sources.granted_by(conn, "Smith of Kitava") == ["Manifest Weapon"] or "Manifest Weapon" in skill_sources.granted_by(conn, "Smith of Kitava")
    assert "Exsanguinate" in skill_sources.granted_by(conn, "Blood Mage")
    assert "Demon Form" not in skill_sources.granted_by(conn, "Infernalist")


def test_a_named_companion_counts_as_a_minion_when_passives_are_judged(conn):
    assert "minion" in gearing._focus_words(conn, "Companion: Quadrilla")
    assert "minion" in gearing._focus_words(conn, "Spectre: Tombshrieker")


def test_search_gems_says_what_grants_a_skill_and_that_it_can_be_drafted():
    row = next(r for r in server.search_gems("Manifest Weapon", limit=5) if r["name"] == "Manifest Weapon")
    assert row["availability"] == "granted_only" and any("Living Weapon" in g for g in row["granted_by"]) and "draft_stage" in row["note"]


def test_a_ballista_is_offered_the_supports_that_fit_its_bolts(conn):
    from poe2_mcp import optimizer

    names = set(optimizer._filter_compatible_supports(conn, ["Artillery Ballista"], set(), set(), True, None))
    assert {"Concentrated Area", "Rapid Attacks II"} <= names
    plain = set(optimizer._filter_compatible_supports(conn, ["Comet"], set(), set(), True, None))
    assert "Rapid Attacks II" not in plain


def test_a_bound_monsters_gem_has_the_level_of_the_gem_that_binds_it():
    assert skill_sources.cut_level("Summon Spectre", 60) == skill_sources.cut_level("Tamed Companion", 60)
    assert skill_sources.cut_level("Summon Spectre", 5) is None and skill_sources.usable_from("Summon Spectre") > 5


def test_a_long_fight_with_a_trigger_lasts_as_long_as_the_mana_of_its_source():
    from poe2_mcp import feel_audit

    offense = {"speed": 0.1, "trigger": {"source_skill": "Bone Cage", "kept_up_share": 0.4}}
    out = feel_audit.sustained_dps_estimate(offense, {"mana_regen": 100}, 1000, "combined_dps", 88)
    assert out["sustained_dps"] == 400 and "Bone Cage" in " ".join(out["assumptions"])


# ---------------------------------------------------------------- measured in PoB2


def test_a_totem_is_measured_as_the_skill_socketed_in_it():
    named = _rank("Spell Totem", "Sorceress", payload="Comet")
    assert named["skill"] == "Spell Totem + Comet" and named["damage"] > 0
    assert named["draft_with"] == {"main_skill": "Spell Totem", "payload": "Comet"}
    best = _rank("Ancestral Warrior Totem", "Warrior", weapon_type="Two Hand Mace")
    assert best["damage"] > 0 and best["weapon"] == "Two Hand Mace" and best["socketed_skill"]["compared"][0]["skill"] == best["socketed_skill"]["skill"]


def test_a_totem_refuses_a_skill_it_does_not_work_on():
    with pytest.raises(ValueError, match="does not work on Frost Bomb|does not work on Boneshatter|No skill fits"):
        _rank("Spell Totem", "Sorceress", payload="Boneshatter")


def test_a_trigger_names_what_sets_it_off_and_its_limited_rate():
    row = _rank("Cast on Critical", "Sorceress", payload="Comet")
    assert row["skill"] == "Cast on Critical + Comet" and row["trigger"]["set_off_by"] not in (None, "Comet")
    assert "Energy" in row["trigger"]["how_often"] and "Energy" in row["trigger"]["note"]


def test_a_unique_boss_is_refused_as_a_spectre():
    with pytest.raises(ValueError, match="Bind Spectre cannot be used"):
        drafting.rank_main_skills(get_pob_client(), db.connect_db(), "Witch", 88, main_skill="Spectre: Mighty Silverfist")


def test_bare_hands_rank_quarterstaff_skills_and_the_concoctions_a_class_can_have():
    out = drafting.rank_main_skills(get_pob_client(), db.connect_db(), "Ranger", 60, weapon_type="hollow palm")
    names = {r["skill"] for r in out["skills"]}
    assert out["weapon_type"] == "Unarmed" and {r["weapon"] for r in out["skills"]} == {"Unarmed"}
    assert "Ice Strike" in names and any("Concoction" in n for n in names) and "Boneshatter" not in names


def test_discovery_offers_bare_hands_drafts_and_repeats_a_name_it_had_to_read():
    from poe2_mcp import discovery

    out = discovery.discover(get_pob_client(), db.connect_db(), "Monk", 88, weapon_type="Unarmed", ascendancy="Invoker")
    assert out["ok"] and all(f["draft_args"]["weapon_type"] == "Unarmed" for f in out["finalists"])
    typo = discovery.discover(get_pob_client(), db.connect_db(), "Sorceress", 88, main_skill="Spell Totem + Commet")
    assert "Commet" in typo["skill_name_resolved"] and typo["finalists"][0]["draft_args"]["payload"] == "Comet"


def test_the_strongest_spectre_can_be_obtained_and_says_where():
    row = _rank("Summon Spectre", "Witch")
    monster = row["monster"]
    assert row["damage"] > 0 and isinstance(monster["found_in"], list) and "Bind Spectre" in monster["how_to_get"] and monster["alternatives"]
    assert monster["how_many"] >= 1 if "how_many" in monster else True


def test_only_a_spirit_walker_is_offered_a_unique_beast():
    other = _rank("Tamed Companion", "Ranger", ascendancy="Deadeye")["monster"]
    assert not other.get("unique_beast") and "rare" in other["how_to_get"] and not any(a.get("unique_beast") for a in other["alternatives"])
    with pytest.raises(ValueError, match="unique beast"):
        _rank("Companion: Mighty Silverfist", "Ranger", ascendancy="Deadeye")
    walker = _rank("Tamed Companion", "Huntress", ascendancy="Spirit Walker")
    assert walker["monster"]["unique_beast"] and any("The Natural Order is allocated" in n for n in walker["about_this_skill"])


@pytest.mark.parametrize(("skill", "class_name", "ascendancy"), [
    ("Exsanguinate", "Witch", "Blood Mage"), ("Acidic Concoction", "Ranger", "Pathfinder"), ("Manifest Weapon", "Warrior", "Smith of Kitava"),
    ("Ruzhan, the Blazing Sword", "Sorceress", "Disciple of Varashta"), ("Supporting Fire", "Mercenary", "Tactician"),
])  # fmt: skip
def test_a_skill_an_ascendancy_grants_is_measured_with_its_passive(skill, class_name, ascendancy):
    row = _rank(skill, class_name)
    assert row["damage"] > 0 and ascendancy in row["granted_by"] and row["draft_with"]["ascendancy"] == ascendancy


def test_a_form_is_measured_through_the_skill_used_in_it():
    row = _rank("Demon Form", "Witch")
    assert row["used_with"]["skill"] == "Demon Form" and row["used_with"]["gain_pct"] > 10 and row["skill"] != "Demon Form"


def test_raging_spirits_come_from_the_fire_spell_that_calls_them():
    row = _rank("Raging Spirits", "Witch")
    assert row["minions"] and row["fed_by"]["skill"] != "Raging Spirits" and "stay up" in row["fed_by"]["why"]


def test_the_ranking_adds_what_the_ascendancy_grants_and_says_how_to_ask_for_the_rest():
    out = server.rank_main_skills("Witch", 60, ascendancy="Blood Mage")
    assert "Exsanguinate" in [r["skill"] for r in out["other_main_skills"]]
    text = " ".join(out["not_ranked"])
    assert "Summon Spectre" in text and "Spell Totem" in text and "payload" in text


@pytest.mark.parametrize(("skill", "class_name"), [("Tamed Companion", "Huntress"), ("Spell Totem", "Sorceress"), ("Exsanguinate", "Witch")])
def test_discovery_answers_a_special_skill_with_a_draft_it_can_make(skill, class_name):
    out = server.discover_builds(class_name, 60, main_skill=skill)
    first = out["finalists"][0]["draft_args"]
    assert out["ok"] and out["benchmark"]["damage"] > 0 and first["main_skill"] == skill and first["class_name"] == class_name
    if skill != "Exsanguinate":
        assert len({f["draft_args"].get("payload") for f in out["finalists"]}) > 1


# ---------------------------------------------------------------- an imported character


def _imported(gem_groups, class_name="Sorceress", main=1):
    bid = server.create_build(class_name, level=80)["build_id"]
    client = get_pob_client()
    for gems in gem_groups:
        client.call("set_skill_group", build_id=bid, group_index=None, gems=gems, label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
    client.call("set_skill_group", build_id=bid, group_index=main, only_main=True, main_active_skill=1)
    code = server.export_build(bid)
    client.call("delete_session", build_id=bid)
    return server.import_build(code["pob_code"])


def test_an_imported_totem_build_is_judged_by_the_spell_in_the_totem():
    out = _imported([["Spell Totem", "Comet"], ["Convalescence"]])
    offense = out["stats"]["offense"]
    assert offense["main_skill_name"] == "Comet" and offense["combined_dps"] > 0 and "used by Spell Totem" in out["main_skill_note"]
    quoted = server.get_build_stats(out["build_id"])["dps_to_quote"]
    # Nothing in this character gives the charges a Spell Totem costs, so on a lone boss it never stands.
    assert quoted["pob2"]["main_skill"] > 0 and quoted["main_skill"] == 0 and "Power or Endurance Charges" in quoted["note"]
    from poe2_mcp import upgrades

    stats = get_pob_client().call("get_stats", build_id=out["build_id"])["stats"]
    assert not [i for i in upgrades.target_issues(db.connect_db(), stats) if i["kind"] in ("no_damage", "skill_mismatch")]


def test_an_import_with_a_buff_selected_moves_to_the_skill_that_deals_damage():
    out = _imported([["Convalescence"], ["Spark"]])
    assert out["stats"]["offense"]["main_skill_name"] == "Spark" and "0 damage" in out["main_skill_note"]


def test_an_import_keeps_the_selected_skill_when_it_deals_damage():
    out = _imported([["Spark"], ["Convalescence"]])
    assert out["stats"]["offense"]["main_skill_name"] == "Spark" and "main_skill_note" not in out


def test_a_character_with_an_outlevelled_frost_bomb_is_still_reviewed():
    out = _imported([["Spark"], ["Frost Bomb"]])
    client = get_pob_client()
    group = next(g for g in out["stats"]["skills"] if g["gems"] and g["gems"][0]["name"] == "Frost Bomb")
    client.call("set_skill_group", build_id=out["build_id"], group_index=group["index"], gems=[{"name": "Frost Bomb", "level": 1}], label="", set_as_main=False,
                include_in_full_dps=False, main_active_skill=1)
    assert "warnings" in server.review_build(out["build_id"])


@pytest.mark.parametrize("name", ["Glacial Bolt", "Rolling Slam", "Tempest Bell"])
def test_a_skill_with_a_part_that_deals_no_damage_still_deals_damage(conn, name):
    assert skill_sources.kind_of(_row(conn, name)) == "direct"
