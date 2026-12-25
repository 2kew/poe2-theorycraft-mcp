"""A main skill that cannot work alone is drafted with the skill it needs."""

from __future__ import annotations

import pytest

from poe2_mcp import db, drafting, partners, server, skill_sources
from poe2_mcp.pob_client import get_pob_client


@pytest.fixture(scope="module")
def conn():
    with db.connect_db() as c:
        yield c


def _row(conn, name):
    return conn.execute("SELECT * FROM gems WHERE name = ? AND gem_type != 'Support' ORDER BY unique_triggered LIMIT 1", (name,)).fetchone()


def _offered(conn, name, held, level=88, blocked=lambda _: False):
    row = _row(conn, name)
    return [c["name"] for c in partners.candidates(conn, row, partners.need_of(row), level, held, blocked)]


@pytest.mark.parametrize(("name", "kind"), [
    ("Eviscerate", "charges"), ("Detonate Dead", "corpse"), ("Living Bomb", "detonate"), ("Incinerate", "fuel"), ("Twister", "whirlwind"), ("Entangle", "limited"),
])  # fmt: skip
def test_the_need_of_a_skill_is_read_from_its_own_data(conn, name, kind):
    assert partners.need_of(_row(conn, name))["kind"] == kind


@pytest.mark.parametrize("name", ["Fireball", "Comet", "Ice Strike", "Lightning Arrow", "Boneshatter", "Contagion"])
def test_a_skill_that_works_alone_needs_no_partner(conn, name):
    assert partners.need_of(_row(conn, name)) is None


def test_a_charge_source_that_works_on_a_boss_comes_before_one_that_needs_a_kill(conn):
    offered = _offered(conn, "Eviscerate", {"Two Hand Sword"})
    assert offered[0] == "Sniper's Mark" and offered.index("Blood Rage") > 0


def test_a_partner_fits_the_weapon_the_level_and_the_players_limits(conn):
    assert "Whirling Slash" in _offered(conn, "Twister", {"Spear"})
    assert _offered(conn, "Twister", {"Wand"}) == []
    assert "Sniper's Mark" not in _offered(conn, "Eviscerate", {"Two Hand Sword"}, blocked=lambda n: n == "Sniper's Mark")


def test_a_draft_brings_the_partner_and_puts_it_before_the_main_skill():
    d = server.draft_stage("Twister", 40, "Huntress", weapon_type="Spear")
    try:
        assert d["partner"]["skill"] == "Whirling Slash" and d["partner"]["why"]
        for phase in ("mapping", "bossing"):
            order = [s["skill"] for s in d["how_to_play"][phase]]
            assert order.index("Whirling Slash") < order.index("Twister")
        groups = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]["skills"]
        partner = next(g for g in groups if g["gems"] and g["gems"][0]["name"] == "Whirling Slash")
        assert d["boss_damage"]["skill"] == "Twister" and "whirlwind" in " ".join([d["boss_damage"]["what_you_do"], *d["boss_damage"]["what_limits_it"]]).lower()
        step = next(s for s in d["how_to_play"]["bossing"] if s["skill"] == "Whirling Slash")
        assert step["detail"].startswith("Optional") == ("Whirling Slash" not in d["boss_damage"]["what_you_do"])  # the steps say what the number rests on
        assert d["measured"]["damage"] == d["boss_damage"]["dps"] and d["measured"]["whole_build_damage"] == d["damage_budget"]["graded_value"]
        assert not partner.get("include_in_full_dps") and d["guide_stage"]["damage_profiles"]["ordinary"]["skill"].startswith("Twister")
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_bomb_is_planted_before_the_skill_that_sets_it_off():
    steps = {p: [{"skill": "Living Bomb", "detail": ""}] for p in ("mapping", "bossing")}
    partners.fix_rotation(steps, {"gem": "Living Bomb", "name": "Living Bomb", "partner": {"skill": "Fireball", "packs": "x", "boss": "y", "first": False}}, ["s"])
    assert [s["skill"] for s in steps["bossing"]] == ["Living Bomb", "Fireball"]


@pytest.mark.parametrize(("skill", "class_name"), [("Living Bomb", "Sorceress"), ("Detonate Dead", "Witch")])
def test_damage_that_repeats_without_a_pause_is_graded_on_what_one_boss_takes(skill, class_name):
    d = server.draft_stage(skill, 88, class_name)
    try:
        profiles, boss = d["guide_stage"]["damage_profiles"], d["boss_damage"]
        whole = boss.get("whole_build", boss)["dps"]
        assert 0 < boss["dps"] < 0.6 * profiles["ordinary"]["dps"] and profiles["rotation"]["dps"] == round(whole)
        assert "Estimate" in profiles["rotation"]["method"] and d["damage_budget"]["graded_value"] == whole
        assert any("boss_damage" in a for a in profiles["ordinary"]["assumptions"])
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_no_button_left_for_the_partner_is_said():
    d = server.draft_stage("Twister", 40, "Huntress", weapon_type="Spear", player_limits={"max_buttons": 1})
    try:
        assert "partner" not in d and any("Whirlwind" in str(n) and "buttons" in str(n) for n in d["about_this_skill"])
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_one_handed_weapon_never_leaves_the_other_hand_empty():
    d = server.draft_stage("Perforate", 60, "Duelist", weapon_type="One Hand Sword")
    try:
        worn = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]["equipment"]
        assert worn.get("Weapon 1") and worn.get("Weapon 2")
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_corpses_for_a_boss_stay_within_the_players_spirit_limit():
    d = server.draft_stage("Detonate Dead", 88, "Witch", player_limits={"spirit": 60})
    try:
        assert d["measured"]["spirit_free"] >= 0 and "partner" not in d
        assert any("lone boss leaves none" in n and "Spirit does not cover" in n for n in d["about_this_skill"])
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_trigger_that_needs_dying_minions_brings_them_and_goes_off_no_faster_than_they_revive():
    d = server.draft_stage("Cast on Minion Death", 88, "Witch", ascendancy="Lich", payload="Firestorm")
    try:
        assert d["partner"]["skill"].startswith("Skeletal") and d["measured"]["spirit_free"] >= 0
        assert d["trigger"]["estimated"] and "once every" in d["trigger"]["how_often"]
        stats = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]
        assert 0 < stats["offense"]["trigger"]["triggers_per_s"] < 0.5
        for g in stats["skills"]:  # without them it never fires
            if g["gems"] and g["gems"][0]["name"] == d["partner"]["skill"]:
                get_pob_client().call("remove_skill_group", build_id=d["build_id"], group_index=g["index"])
        offence = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]["offense"]
        assert offence["trigger"]["triggers_per_s"] == 0
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_minion_that_only_heals_is_not_credited_with_the_damage_of_the_others(conn):
    offence = {"minion": {"count": 1, "dps_each": 0}, "combined_dps": 5000}
    skill = {"kind": "direct", "gem": "Navira, the Last Mirage", "name": "Navira, the Last Mirage", "link": ["Navira, the Last Mirage"], "minion": True, "grant": None}
    assert "deals no damage" in skill_sources.report(conn, skill, {"offense": offence})["about_this_skill"][0]
    assert any("other minions" in a for a in skill_sources.shown(skill, offence)[2])
    offence["minion"]["dps_each"] = 5000
    assert not skill_sources.shown(skill, offence)[2]


@pytest.mark.parametrize(("name", "words"), [("Kelari, the Tainted Sands", "Command it"), ("Ruzhan, the Blazing Sword", "strikes each time you use")])
def test_a_djinn_is_used_the_way_its_own_text_says(conn, name, words):
    steps = {"mapping": [], "bossing": []}
    skill = {"kind": "direct", "gem": name, "name": name, "link": [name], "minion": True, "grant": {"x": 1}}
    skill_sources.fix_rotation(conn, steps, skill, {"offense": {"minion": {"count": 1}}}, ["s"])
    assert words in steps["mapping"][0]["detail"]


def test_charges_from_a_corpse_are_not_promised_on_a_lone_boss(conn):
    row = _row(conn, "Spell Totem")
    best = next(c for c in partners.candidates(conn, row, partners.need_of(row), 88, {"Wand"}, lambda _: False) if c["name"] == "Profane Ritual")
    assert "none that can be counted on" in partners._how("Spell Totem", partners.need_of(row), "Profane Ritual", {**best, "named": 0, "spirit": 0})[2]


@pytest.mark.parametrize(("needs", "kind"), [
    ("Power or Endurance Charges", "charges"), ("a damaging Skill you use yourself", "strikes"), ("an Attack of your own that fires a Projectile", "shots"),
    ("a Fire Spell you cast yourself", "calls"), ("8 Combo from another attack", "builder"), ("another skill while Pounce is on cooldown", "filler"), ("kills", None),
])
def test_what_the_finished_build_lacks_on_a_boss_names_the_partner_it_gets(needs, kind):
    assert (partners._missing({"needs": needs}) or {}).get("kind") == kind


def test_a_charge_source_that_needs_a_parry_gets_a_weapon_that_brings_one(conn):
    strong, bare = {"str": 200, "dex": 200, "int": 50}, {"skills": [], "equipment": {}}
    assert partners.brings_parry(conn, {**bare, "attributes": strong}, {"Two Hand Sword"}, 88) == ("Weapon 1", "Balanced Longsword")
    assert partners.brings_parry(conn, {**bare, "attributes": strong}, {"Two Hand Sword"}, 60) == ("Weapon 1", "Flourished Longsword")
    assert partners.brings_parry(conn, {**bare, "attributes": strong}, {"One Hand Sword"}, 88)[0] == "Weapon 2"
    assert partners.brings_parry(conn, {**bare, "attributes": strong}, {"Two Hand Mace"}, 88) is None
    assert partners.brings_parry(conn, {**bare, "attributes": {}}, {"Two Hand Sword"}, 88) is None  # too weak to hold it
    unique = {"Weapon 1": {"rarity": "UNIQUE"}}
    assert partners.brings_parry(conn, {**bare, "attributes": strong, "equipment": unique}, {"Two Hand Sword"}, 88) is None
    assert partners.brings_parry(conn, {"skills": [{"gems": [{"name": "Parry"}]}], "attributes": strong}, {"Two Hand Sword"}, 88) is None


def test_a_perfectly_timed_skill_with_its_support_supplies_endurance_charges(conn):
    row = _row(conn, "Ancestral Warrior Totem")
    found = lambda held, level=88: {c["name"]: c.get("with") for c in partners.candidates(conn, row, partners.need_of(row), level, held, lambda _: False)}
    assert found({"Two Hand Mace"})["Perfect Strike"] == "Perfected Endurance" and "Perfect Strike" not in found({"Wand"})
    assert partners._gems({"name": "Perfect Strike", "with": "Perfected Endurance", "level": 9}) == [{"name": "Perfect Strike", "level": 9}, {"name": "Perfected Endurance", "level": 1}]


def test_a_wall_brings_something_that_shatters_it(conn):
    need = partners._missing({"needs": "a Slam, a Warcry or Shield Charge"})
    names = {c["name"] for c in partners.candidates(conn, _row(conn, "Shield Wall"), need, 88, {"One Hand Mace", "Tower Shield"}, lambda _: False)}
    assert {"Shield Charge", "Seismic Cry", "Earthquake"} <= names and "Shield Wall" not in names


def test_a_shield_skill_is_not_offered_without_a_shield(conn):
    row = _row(conn, "Spell Totem")
    offered = lambda held: {c["name"] for c in partners.candidates(conn, row, partners.need_of(row), 88, held, lambda _: False)}
    assert "Magma Barrier" not in offered({"Wand", "Focus"}) and "Magma Barrier" in offered({"Wand", "Tower Shield"})


def test_a_thrown_flask_gets_charges_and_poison_not_only_pob2_damage(conn):
    assert partners.throws_flask(conn, "Acidic Concoction") and not partners.throws_flask(conn, "Fireball")
    names = {r["name"] for r in partners._notables(conn, partners._REFILLS_RE, partners._POISONS_RE)}
    assert {"Waters of Life", "First Sting"} <= names and not {"Refills", "The Cup Runneth Over"} & names


def test_a_trigger_that_adds_next_to_nothing_on_a_boss_is_called_a_bonus(conn):
    skill = {"kind": "carrier", "gem": "Cast on Critical", "name": "Comet", "payload": "Comet", "link": ["Cast on Critical", "Comet"], "source": {"name": "Storm Wave"}}
    offence = {"combined_dps": 1000, "trigger": {"triggered_dps": 5, "triggers_per_s": 0.1, "energy_per_s": 5, "energy_needed": 240}}
    assert any("bonus for packs" in n for n in skill_sources.report(conn, skill, {"offense": offence})["about_this_skill"])
    offence["trigger"]["triggered_dps"] = 500
    assert "about_this_skill" not in skill_sources.report(conn, skill, {"offense": offence})


@pytest.mark.parametrize(("trigger", "class_name", "ascendancy", "weapon"), [("Fire Spell on Hit", "Warrior", "Smith of Kitava", "Two Hand Mace")])
def test_a_trigger_set_off_by_weapon_attacks_gets_a_weapon(trigger, class_name, ascendancy, weapon):
    d = server.draft_stage(trigger, 88, class_name, ascendancy=ascendancy, weapon_type=weapon)
    try:
        stats = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]
        assert stats["equipment"]["Weapon 1"]["type"] == weapon and stats["offense"]["trigger"]["triggers_per_s"] > 0
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_companion_build_walks_to_distant_passives_instead_of_leaving_points_unspent():
    d = server.draft_stage("Wild Protector", 88, "Huntress", ascendancy="Spirit Walker")
    try:
        used = get_pob_client().call("get_stats", build_id=d["build_id"])["stats"]["character"]["passive_points_used"]
        assert used > 90 and len(d["guide_stage"]["passive_milestones"]) > 5
    finally:
        get_pob_client().call("delete_session", build_id=d["build_id"])


def test_a_buff_the_finished_build_cannot_pay_for_is_left_out_again():
    client = get_pob_client()
    b = client.call("create_build", class_name="Sorceress", level=60)["build_id"]
    try:
        for name in ("Spark", "Elemental Conflux", "Wind Dancer", "Herald of Ice", "Herald of Thunder"):
            client.call("set_skill_group", build_id=b, group_index=None, gems=[{"name": name, "level": 10}], label="", set_as_main=name == "Spark", include_in_full_dps=False, main_active_skill=1)
        auras = [{"skill": n, "spirit": 30} for n in ("Elemental Conflux", "Wind Dancer", "Herald of Ice", "Herald of Thunder")]
        notes = drafting._drop_unpaid_buffs(client, b, "Spark", auras, None)
        stats = client.call("get_stats", build_id=b)["stats"]
        assert notes and stats["defense"]["spirit_unreserved"] >= 0 and stats["offense"]["main_skill_name"] == "Spark"
        assert auras[0]["skill"] == "Elemental Conflux" and "Herald of Thunder" not in {g["gems"][0]["name"] for g in stats["skills"] if g["gems"]}
    finally:
        client.call("delete_session", build_id=b)


def test_a_further_minion_the_finished_build_cannot_pay_for_goes_but_one_the_main_skill_needs_stays():
    client = get_pob_client()
    b = client.call("create_build", class_name="Witch", level=60)["build_id"]
    try:
        for name, count in (("Raging Spirits", 1), ("Skeletal Cleric", 1), ("Skeletal Brute", 4), ("Pain Offering", 1)):
            client.call("set_skill_group", build_id=b, group_index=None, gems=[{"name": name, "level": 10, "count": count}], label="", set_as_main=name == "Raging Spirits", include_in_full_dps=False, main_active_skill=1)
        assert client.call("get_stats", build_id=b)["stats"]["defense"]["spirit_unreserved"] < 0
        needed = {"skill": "Skeletal Cleric", "role": "Minion", "spirit": 50, "damage_pct": 0.0}
        extra = {"skill": "Skeletal Brute", "role": "Minion", "spirit": 200, "damage_pct": 9.5}
        offering = {"skill": "Pain Offering", "role": "Minion buff", "spirit": 0, "damage_pct": 12.0}
        auras = [needed, extra, offering]
        notes = drafting._drop_unpaid_buffs(client, b, "Raging Spirits", auras, None)
        assert [n.split(" was")[0] for n in notes] == ["Skeletal Brute"] and auras == [needed, offering]
        assert client.call("get_stats", build_id=b)["stats"]["defense"]["spirit_unreserved"] >= 0
        # Without the Cleric nothing is left for the Offering to be made from.
        client.call("set_skill_group", build_id=b, group_index=None, gems=[{"name": "Skeletal Brute", "level": 10, "count": 4}], label="", set_as_main=False, include_in_full_dps=False, main_active_skill=1)
        auras = [extra, offering]
        drafting._drop_unpaid_buffs(client, b, "Raging Spirits", auras, None)
        assert auras == []
    finally:
        client.call("delete_session", build_id=b)
