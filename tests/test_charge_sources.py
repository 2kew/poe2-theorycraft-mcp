"""A skill that costs charges gets something that pays for them: an item, a keystone or a support, within what the player allows."""

from __future__ import annotations

import pytest

from poe2_mcp import charge_sources, db, headline, partners, player_limits, server
from poe2_mcp.pob_client import get_pob_client

POWER = {"kind": "charges", "what": "Power or Endurance Charges", "charges": ["Power", "Endurance"]}
TOTEM = {"gem": "Spell Totem", "name": "Spell Totem", "charges": (3, "Power or Endurance Charges", 8.0)}


@pytest.fixture(scope="module")
def conn():
    with db.connect_db() as c:
        yield c


def test_an_item_that_pays_on_any_hit_comes_before_one_that_needs_a_critical_hit(conn):
    assert [u["name"] for u in charge_sources.wearable(conn, ["Power"], 88)] == ["Redflare Conduit", "Voll's Protector"]
    assert [u["name"] for u in charge_sources.wearable(conn, ["Power"], 40)] == ["Redflare Conduit"]  # Voll's Protector needs level 59
    assert charge_sources.wearable(conn, ["Power"], 20) == [] == charge_sources.wearable(conn, ["Endurance"], 88)


def test_the_player_is_told_what_the_item_costs_and_not_to_reach_the_maximum(conn):
    pays = charge_sources._worn(TOTEM, charge_sources.wearable(conn, ["Power"], 88)[0])
    assert "3 Power Charges" in pays["how_to_use"] and "Never let them reach your maximum" in pays["how_to_use"]
    assert "price was not checked" in pays["costs"] and "body armour slot" in pays["costs"]


def test_the_keystone_and_the_offering_are_read_from_their_own_text(conn):
    bond = charge_sources.keystone(conn)
    assert (bond["name"], bond["spirit"]) == ("Ancestral Bond", 75.0)
    found = charge_sources.offering(conn, ["Power"], 88, lambda _: False)
    assert (found["support"], found["seconds"], found["life"]) == ("Guatelitzi's Ablation", 4.0, 25) and found["host"].endswith("Offering") and found["skeletons"]
    assert charge_sources.offering(conn, ["Endurance"], 88, lambda _: False) is None
    no_minions = lambda name: player_limits.excluded_skill(name, {"no_minions": True}, conn)
    assert charge_sources.offering(conn, ["Power"], 88, no_minions) is None


def test_sources_the_player_rules_out_are_named_with_the_reason(conn):
    free = charge_sources.others(conn, POWER, TOTEM, 88, {}, lambda _: False)
    assert [any(name in line for line in free) for name in ("Redflare Conduit", "Ancestral Bond", "Guatelitzi's Ablation", "Infusion of Power")] == [True] * 4
    assert not any("ruled out" in line for line in free)
    assert any("Redflare Conduit" in line and "ruled out: no uniques" in line for line in charge_sources.others(conn, POWER, TOTEM, 88, {"no_uniques": True}, lambda _: False))
    assert any("Guatelitzi" in line and "the player buys nothing" in line for line in charge_sources.others(conn, POWER, TOTEM, 88, {"self_found": True}, lambda _: False))


def test_the_partner_of_a_bomb_can_be_any_strong_spell():
    own = [{"name": n} for n in ("Fireball", "Flame Wall", "Incinerate", "Meteor", "Fire Trap")]
    ranked = [{"name": n} for n in ("Ember Fusillade", "Fireball", "Living Bomb", "Comet", "Arc", "Spark", "Frostbolt")]
    assert [o["name"] for o in partners._with_the_strongest(own, ranked, "Living Bomb")] == ["Fireball", "Flame Wall", "Incinerate", "Meteor", "Ember Fusillade", "Comet", "Arc", "Spark"]


def test_a_named_skill_at_zero_does_not_hide_what_the_build_deals():
    reach = {"main_skill": "Firestorm", "main_skill_dps": 0.0, "main_skill_range": [0, 0], "reachable_boss_dps": 0.0, "split": {"Firestorm": 0.0}, "confidence": "estimated",
             "loop": "x", "needs": "Power Charges", "better_without": {"skill": "Ember Fusillade", "dps": 24_790.0}}
    found = headline.boss_damage({"offense": {"combined_dps": 5000}}, reach, {"graded_value": 0})
    assert found["dps"] == 0 and found["whole_build"] == {"dps": 24_790.0, "split": {"Firestorm": 0.0, "Ember Fusillade": 24_790.0}, "not_graded": True}


@pytest.mark.parametrize(("limits", "source"), [({}, "Redflare Conduit"), ({"no_uniques": True, "max_buttons": 2}, "Ancestral Bond")])
def test_a_spell_totem_draft_can_place_its_totem_on_a_lone_boss(limits, source):
    d = server.draft_stage("Spell Totem + Fireball", 88, "Sorceress", ascendancy="Chronomancer", player_limits=limits or None)
    client = get_pob_client()
    try:
        assert d["charge_source"]["source"] == source and d["charge_source"]["costs"] and d["boss_damage"]["dps"] > 0
        stats = client.call("get_stats", build_id=d["build_id"])["stats"]
        assert len(player_limits.stats_buttons(stats)) <= limits.get("max_buttons", 99) and float(stats["defense"]["spirit_unreserved"]) >= 0
        uniques = [i["name"] for i in stats["equipment"].values() if str(i.get("rarity")).upper() == "UNIQUE"]
        assert any("Redflare" in n for n in uniques) == (not limits)
        assert any(source in str(s.get("detail")) or "Place" in str(s.get("detail")) or "3 Power Charges" in str(s.get("detail")) for s in d["how_to_play"]["bossing"])
    finally:
        client.call("delete_session", build_id=d["build_id"])
