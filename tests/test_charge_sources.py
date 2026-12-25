"""A skill that costs charges gets something that pays for them: an item, a keystone or a support, within what the player allows."""

from __future__ import annotations

import re

import pytest

from poe2_mcp import charge_sources, db, drafting, headline, partners, player_limits, server, skill_sources, upgrades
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
    assert (found["support"], found["seconds"], found["life"], found["back"]) == ("Guatelitzi's Ablation", 4.0, 25, 5.0) and found["host"].endswith("Offering") and found["skeletons"]
    assert charge_sources.offering(conn, ["Endurance"], 88, lambda _: False) is None
    no_minions = lambda name: player_limits.excluded_skill(name, {"no_minions": True}, conn)
    assert charge_sources.offering(conn, ["Power"], 88, no_minions) is None


def test_sources_the_player_rules_out_are_named_with_the_reason(conn):
    free = charge_sources.others(conn, POWER, TOTEM, 88, {}, lambda _: False)
    assert [any(name in line for line in free) for name in ("Redflare Conduit", "Ancestral Bond", "Guatelitzi's Ablation", "Infusion of Power")] == [True] * 4
    assert not any("ruled out" in line for line in free)
    assert any("Redflare Conduit" in line and "ruled out: no uniques" in line for line in charge_sources.others(conn, POWER, TOTEM, 88, {"no_uniques": True}, lambda _: False))
    assert any("Guatelitzi" in line and "the player buys nothing" in line for line in charge_sources.others(conn, POWER, TOTEM, 88, {"self_found": True}, lambda _: False))


def test_both_what_the_offering_takes_and_what_it_gives_back_are_told(conn):
    line = next(x for x in charge_sources.others(conn, POWER, TOTEM, 88, {}, lambda _: False) if "Guatelitzi" in x)
    assert "25% of Life per use" in line and "5% of your Life and Mana back per second" in line


ASKS = re.compile(r"\bcharges?\b", re.I)


def asks_for_charges(steps):
    """The steps that still speak of charges, other than to say that none are needed."""
    return [s["detail"] for phase in ("mapping", "bossing") for s in steps[phase] if ASKS.search(re.sub(r"(?:costs )?no charges", "", s["detail"], flags=re.I))]


@pytest.mark.parametrize("partner", [True, False])
def test_no_step_asks_for_charges_once_the_keystone_is_taken(conn, partner):
    skill = {"kind": "carrier", "gem": "Spell Totem", "name": "Fireball", "payload": "Fireball", "charges": TOTEM["charges"]}
    paid = {**skill, "charge_source": {"kind": "keystone", "source": "Ancestral Bond", "how_to_use": charge_sources._placed("Spell Totem", 8.0, not partner)}}
    if partner:
        paid["partner"] = {"skill": "Ember Fusillade", "packs": "Use it on every pack.", "boss": "Use it all the time.", "first": False, "main_step": paid["charge_source"]["how_to_use"], "kind": "filler"}
    charge_sources.settle(paid, {"loop": "Keep 1 Spell Totem (with Fireball) standing: each lasts 9.6 s and costs no charges."})
    told = {}
    for name, one in (("keystone", paid), ("plain", skill)):
        told[name] = {"mapping": [], "bossing": []}
        skill_sources.fix_rotation(conn, told[name], one, {"offense": {}}, ["s"])
        partners.fix_rotation(told[name], one, ["s"])
    assert asks_for_charges(told["plain"]) and not asks_for_charges(told["keystone"])
    boss = next(s["detail"] for s in told["keystone"]["bossing"] if s["skill"] == "Spell Totem")
    assert "every 9.6 s" in boss and "once per fight" not in boss and ("your other skill" in boss) == partner
    notes = [drafting._count_notes({}, paid["charges"], free)[0] for free in (True, False)]
    assert "charge" not in notes[0].lower() and "lasts 9.6 s" in notes[0] and "Charges" in notes[1]


def test_a_passive_that_halves_mana_costs_a_totem_build_the_skill_that_feeds_it(monkeypatch):
    """Mind Over Matter was offered at 0% damage, because PoB2 shows the totem's damage and a totem pays no mana for its hits."""
    calls = []

    class Client:
        def call(self, action, **kw):
            calls.append(action)
            return {"build_id": "copy", "stats": {"defense": {"mana_regen": 101 if kw.get("build_id") == "copy" else 203}}}

    def measure(client, build_id, stats):
        low = stats["defense"]["mana_regen"] < 200
        return {"reachable_boss_dps": 80_000 if low else 100_000, "limits": [{"factor": "mana for Ember Fusillade"}] if low else []}

    monkeypatch.setattr(headline, "measure", measure)
    nodes = [{"node_id": 1, "pct_dps": 0.0, "stats": ["50% less Mana Recovery Rate"]}, {"node_id": 2, "pct_dps": 3.0, "stats": ["10% increased Spell Damage"]}]
    totem, spell = ({"offense": {"totems_allowed": n}} for n in (2, 0))
    got = upgrades._paid_by_the_player(Client(), "work", totem, nodes)
    assert got[0]["pct_dps"] == -20 and "too little mana for Ember Fusillade" in got[0]["warning"] and "101 mana" in got[0]["warning"] and got[1] is nodes[1]
    assert calls.count("clone_build") == calls.count("delete_session") == 1
    assert upgrades._paid_by_the_player(None, "work", spell, nodes) is nodes


def test_the_partner_of_a_bomb_can_be_any_strong_spell():
    own = [{"name": n} for n in ("Fireball", "Flame Wall", "Incinerate", "Meteor", "Fire Trap")]
    ranked = [{"name": n} for n in ("Ember Fusillade", "Fireball", "Living Bomb", "Comet", "Arc", "Spark", "Frostbolt")]
    assert [o["name"] for o in partners._with_the_strongest(own, ranked, "Living Bomb")] == ["Fireball", "Flame Wall", "Incinerate", "Meteor", "Ember Fusillade", "Comet", "Arc", "Spark"]


def test_a_named_skill_at_zero_does_not_hide_what_the_build_deals():
    reach = {"main_skill": "Firestorm", "main_skill_dps": 0.0, "main_skill_range": [0, 0], "reachable_boss_dps": 0.0, "split": {"Firestorm": 0.0}, "confidence": "estimated",
             "loop": "x", "needs": "Power Charges", "better_without": {"skill": "Ember Fusillade", "dps": 24_790.0}}
    found = headline.boss_damage({"offense": {"combined_dps": 5000}}, reach, {"graded_value": 0})
    assert found["dps"] == 0 and found["whole_build"] == {"dps": 24_790.0, "split": {"Firestorm": 0.0, "Ember Fusillade": 24_790.0}, "not_graded": True}


@pytest.mark.parametrize(("limits", "source"), [({}, "Redflare Conduit"), ({"no_uniques": True, "max_buttons": 2}, "Ancestral Bond"), ({"max_buttons": 1}, "Ancestral Bond")])
def test_a_spell_totem_draft_can_place_its_totem_on_a_lone_boss(limits, source):
    d = server.draft_stage("Spell Totem + Fireball", 88, "Sorceress", ascendancy="Chronomancer", player_limits=limits or None)
    client = get_pob_client()
    try:
        assert d["charge_source"]["source"] == source and d["charge_source"]["costs"] and d["boss_damage"]["dps"] > 0
        stats = client.call("get_stats", build_id=d["build_id"])["stats"]
        assert len(player_limits.stats_buttons(stats)) <= limits.get("max_buttons", 99) and float(stats["defense"]["spirit_unreserved"]) >= 0
        uniques = [i["name"] for i in stats["equipment"].values() if str(i.get("rarity")).upper() == "UNIQUE"]
        assert any("Redflare" in n for n in uniques) == (not limits)
        if source == "Ancestral Bond":
            notes = [a for p in d["guide_stage"]["damage_profiles"].values() for a in p.get("assumptions") or [] if "totem's damage" in a]
            assert not asks_for_charges(d["how_to_play"]) and notes and not any("harge" in a for a in notes)
            assert "again every" in d["charge_source"]["how_to_use"] and "once per fight" not in str(d)
        assert any(source in str(s.get("detail")) or "Place" in str(s.get("detail")) or "3 Power Charges" in str(s.get("detail")) for s in d["how_to_play"]["bossing"])
    finally:
        client.call("delete_session", build_id=d["build_id"])
