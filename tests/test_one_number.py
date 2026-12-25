"""One number for a skill everywhere, legal reservations, and buttons that come from the gem's own text."""
import pytest

from draft_checks import problems_of
from poe2_mcp import db, drafting, feel_audit, headline, legality, server, skill_sources, upgrades
from poe2_mcp.pob_client import get_pob_client


@pytest.fixture(scope="module")
def conn():
    with db.connect_db() as c:
        yield c


REACH = {"main_skill_dps": 4000.0, "main_skill_range": [3000.0, 5000.0], "reachable_boss_dps": 90_000.0, "confidence": "estimated",
         "loop": "Keep casting.", "limits": [], "boosts": [], "assumptions": [],
         "split": {"Raging Spirits": 4000.0, "Ember Fusillade": 86_000.0}}
STATS = {"character": {"level": 60}, "offense": {"combined_dps": 129_000, "main_skill_name": "Raging Spirits"}, "defense": {}}


def test_the_quote_is_the_main_skill_and_the_rest_of_the_build_stands_next_to_it():
    sheet = {"main_skill": 129_000.0, "all_skills_together": 129_000.0, "note": "combined_dps is 129,000."}
    got = headline.quote(sheet, STATS, REACH)
    assert got["main_skill"] == 4000 and got["whole_build"]["dps"] == got["all_skills_together"] == 90_000 and got["pob2"]["main_skill"] == 129_000
    assert "only 4,000 of the 90,000" in got["note"] and "Ember Fusillade" in got["note"]
    assert headline.carried_by_others("Raging Spirits", {**REACH, "main_skill_dps": 60_000.0}) == ""


def test_the_range_belongs_to_the_number_it_stands_next_to():
    found = headline.boss_damage(STATS, REACH, {"graded_value": 2000.0, "graded_on": "sustained"})
    # 2,000 of the 90,000 the loop deals at first are kept up, so the named skill keeps the same share of its own.
    assert found["dps"] == pytest.approx(4000 / 45, abs=0.1) and found["range"] == pytest.approx([3000 / 45, 5000 / 45], abs=0.1) and found["before_mana_and_life_run_out"] == 4000
    assert found["whole_build"]["dps"] == 2000 and sum(found["whole_build"]["split"].values()) == pytest.approx(2000, abs=0.2)


def test_a_skill_another_one_beats_is_not_called_a_boss_skill():
    alone = {"main_skill": "Shield Wall", "main_skill_dps": 0.0, "main_skill_range": [0, 9000], "reachable_boss_dps": 0.0, "split": {"Shield Wall": 0.0}, "confidence": "estimated",
             "loop": "x", "needs": "a Slam, a Warcry or Shield Charge", "better_without": {"skill": "Mace Strike", "dps": 700.0}}
    found = headline.boss_damage(STATS, alone)
    assert found["skill"] == "Shield Wall" and found["dps"] == 0 and "Mace Strike used alone deals 700" in found["who_deals_the_damage"]
    stage = {"damage_profiles": {"ordinary": {"dps": 129_000}}}
    headline.rotation_profile(stage, headline.boss_damage(STATS, REACH))
    assert stage["damage_profiles"]["rotation"]["dps"] == 90_000 and "Ember Fusillade 86,000" in stage["damage_profiles"]["rotation"]["method"]


def test_damage_nobody_can_work_out_is_not_quoted_as_pob2_shows_it():
    sheet = {"main_skill": 129_000.0, "all_skills_together": 129_000.0, "note": "combined_dps is 129,000."}
    got = headline.quote(sheet, STATS, {"reachable_boss_dps": None, "confidence": "none", "loop": "x"})
    assert got["main_skill"] is None and got["pob2"]["main_skill"] == 129_000
    assert headline.quote(sheet, STATS, {"reachable_boss_dps": None, "confidence": "none", "error": "PoB2 failed"}) == sheet


def _kinds(conn, skills, held=(), passives=()):
    return [p["kind"] for p in legality.problems(conn, [(s, 1) if isinstance(s, str) else s for s in skills], set(held), set(passives))]


def test_one_companion_unless_trusted_kinship_is_allocated(conn):
    kinship = int(conn.execute("SELECT id FROM passives WHERE name = 'Trusted Kinship'").fetchone()[0])
    two = ["Manifest Weapon", "Companion: Mighty Silverfist"]
    assert _kinds(conn, two) == ["companion_limit"] and _kinds(conn, two, passives=[kinship]) == []
    assert _kinds(conn, [("Tamed Companion", 2)], passives=[kinship]) == ["companion_limit"]  # two of different types
    assert _kinds(conn, ["Manifest Weapon", "Wild Protector"]) == []  # the bear says it does not count


def test_a_mount_needs_the_weapon_its_text_names(conn):
    assert _kinds(conn, ["Rhoa Mount"], held={"Two Hand Mace"}) == ["weapon"]
    assert _kinds(conn, ["Rhoa Mount"], held={"Bow", "Quiver"}) == _kinds(conn, ["Rhoa Mount"], held={"Spear"}) == []


def test_raging_spirits_need_a_fire_spell_of_the_player(conn):
    assert _kinds(conn, ["Raging Spirits", "Ice Nova"]) == ["no_fire_spell"]
    assert _kinds(conn, ["Raging Spirits", "Ember Fusillade"]) == []


def _stats(gems, main_active=1, shown=None, others=(), actives=()):
    groups = [{"index": 1, "is_main": True, "main_active_skill": main_active, "gems": [{"name": g} for g in gems], "active_skills": list(actives)},
              *({"index": i, "gems": [{"name": n}]} for i, n in enumerate(others, 2))]
    return {"offense": {"main_skill_name": shown or gems[-1], "combined_dps": 100, "speed": 1}, "skills": groups, "character": {"level": 88}}


def test_a_player_may_name_the_totem_the_trigger_or_the_monster(conn):
    carried = [{"index": 1, "name": "Cast on Critical", "gem": "Cast on Critical"}, {"index": 2, "name": "Firestorm", "gem": "Firestorm", "carried": True}]
    coc = _stats(["Cast on Critical", "Firestorm"], 2, actives=carried, others=["Bone Cage", "War Banner"])
    named = lambda stats, name: skill_sources.names_the_measured_skill(conn, stats, name)
    assert all(named(coc, n) for n in ("Cast on Critical", "firestorm", "Cast on Critical + Firestorm", "War Banner"))
    assert not named(coc, "Bone Cage") and not named(coc, "Comet") and not named(coc, "Cast on Critical + Comet")
    owl = _stats(["Spectre: Vaal Guard"], shown="Spectre: Vaal Guard")
    assert all(named(owl, n) for n in ("Summon Spectre", "Spectre", "Vaal Guard", "Spectre: Vaal Guard")) and not named(owl, "Companion") and not named(owl, "Spectre: Tombshrieker")
    # One gem whose part has a name of its own.
    assert named(_stats(["Artillery Ballista"], shown="Ballista Bolt"), "Artillery Ballista")
    # Two skills that merely share a group are still two skills.
    assert not named(_stats(["Fireball", "Frostbolt"], 2, actives=[{"index": 1, "name": "Fireball"}, {"index": 2, "name": "Frostbolt"}]), "Fireball")
    assert not [i for i in upgrades.target_issues(conn, coc, expected_skill="Cast on Critical") if i["kind"] == "skill_mismatch"]


def test_the_skill_socketed_in_a_totem_takes_a_support_socket():
    group = {"gems": [{"name": "Spell Totem"}, {"name": "Fireball"}, *({"name": f"S{i}", "support": True} for i in range(4))]}
    assert skill_sources.support_room(group, 5, 4) == 4
    assert skill_sources.support_room({"gems": [{"name": "Fireball"}]}, 5, 0) == 5


@pytest.mark.parametrize(("skill", "source", "boss_says"), [
    ("Elemental Invocation", "Spark", "Press Elemental Invocation"), ("Feral Invocation", None, "Press Feral Invocation"),
    ("Cast on Dodge", None, "Dodge roll often"), ("Hollow Form", None, "Hold it next to the boss"), ("Cast on Critical", "Spark", "Nothing to press"),
])
def test_buttons_follow_the_gems_own_text(conn, skill, source, boss_says):
    steps = {"mapping": [], "bossing": []}
    entry = {"kind": "carrier", "gem": skill, "name": "Comet", "payload": "Comet", "link": [skill, "Comet"], **({"source": {"name": source}} if source else {})}
    skill_sources.fix_rotation(conn, steps, entry, {"offense": {}}, ["s"])
    assert boss_says in next(s["detail"] for s in steps["bossing"] if s["skill"] == skill)


def test_only_dodging_says_nothing_about_monster_power(conn):
    offence = {"combined_dps": 10, "trigger": {"triggered_dps": 10, "triggers_per_s": 0.1, "energy_per_s": 5, "energy_needed": 240}}
    told = lambda gem: skill_sources.report(conn, {"kind": "carrier", "gem": gem, "name": "Comet", "payload": "Comet", "link": [gem, "Comet"]}, {"offense": offence})["trigger"]
    assert "on_packs" in told("Cast on Critical") and "on_packs" not in told("Cast on Dodge")


def test_a_monster_is_ranked_by_what_its_known_skills_deal():
    class Fake:
        def call(self, action, **_):
            basic = {"index": 1, "id": "MeleeAtAnimationSpeed", "name": "Basic Attack", "speed": 1, "cast_time": 1}
            special = {"index": 2, "id": "GSBoom", "name": "Boom", "speed": 1, "cast_time": 1}
            return {"results": [
                {"id": "a", "name": "Loud", "spirit": 100, "reservation": 50, "skills": [{**basic, "dps": 100}, {**special, "dps": 9000}]},
                {"id": "b", "name": "Steady", "spirit": 100, "reservation": 50, "skills": [{**basic, "dps": 500}]},
                {"id": "c", "name": "Unknown", "spirit": 100, "reservation": 50, "skills": [{**special, "dps": 9000}, {**basic, "dps": 0}]}]}

    found = skill_sources.monsters(Fake(), "x", 1, "Spectre")
    assert [m["name"] for m in found] == ["Steady", "Loud"] and found[1]["best_case"]["dps"] == 9000
    shown = skill_sources.monster_report("Spectre", found[1], found)
    assert shown["damage_each"] == 100 and "9,000" in shown["at_most"]


# One of each family that went wrong before. The matrix of all types is measured outside the suite.
@pytest.mark.parametrize(("skill", "more"), [
    ("Shard of Winter", {"class_name": "Witch", "ascendancy": "Lich"}),  # its weapon grants it, and changing that lost the supports
    ("Manifest Weapon", {"class_name": "Warrior", "ascendancy": "Smith of Kitava"}),  # a Companion that copies the main hand
    ("Raging Spirits", {"class_name": "Witch", "ascendancy": "Infernalist"}),  # another skill calls the minions
    ("Cast on Critical", {"class_name": "Sorceress", "ascendancy": "Stormweaver", "payload": "Firestorm"}),
    ("Summon Spectre", {"class_name": "Witch", "ascendancy": "Lich", "payload": "Vaal Guard"}),
    ("War Banner", {"class_name": "Mercenary", "ascendancy": "Tactician", "weapon_type": "Crossbow"}),
])
def test_every_draft_is_legal_complete_and_speaks_with_one_number(skill, more):
    draft = server.draft_stage(skill, 88, **more)
    try:
        assert problems_of(draft, skill) == []
    finally:
        get_pob_client().call("delete_session", build_id=draft["build_id"])


def test_a_review_reports_a_second_companion():
    build = server.create_build("Huntress", level=80)["build_id"]
    server.equip_item(build, "Weapon 1", raw_text="Rarity: RARE\nTest\nWar Spear")
    for name in ("Rhoa Mount", "Raging Spirits"):
        server.set_skill_setup(build, [{"name": name, "level": 5}], group_index=None, set_as_main=False)
    server.set_skill_setup(build, [{"name": "Lightning Spear", "level": 5}], group_index=None, set_as_main=True)
    codes = {f["code"] for f in server.review_build(build)["errors"]}
    assert "review_no_fire_spell" in codes and "review_weapon" not in codes


def test_a_trigger_the_player_never_casts_is_not_charged_for_casting_it_back_to_back():
    offense = {"combined_dps": 1000, "speed": 0.7, "life_cost": 18, "mana_cost": 0}
    cast = feel_audit.sustained_dps_estimate(offense, {"net_life_regen": 0}, 1000, "combined_dps", 88)
    triggered = feel_audit.sustained_dps_estimate({**offense, "trigger": {"estimated": True, "triggers_per_s": 0.07}}, {"net_life_regen": 0}, 1000, "combined_dps", 88)
    assert cast["sustained_dps"] == 0 and triggered["sustained_dps"] == 1000
