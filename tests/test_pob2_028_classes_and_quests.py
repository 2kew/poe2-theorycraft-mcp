"""PoB2 0.28 split the shield and staff classes and moved the campaign's rewards onto the passive tree. No simulator needed."""

from __future__ import annotations

import sqlite3

import pytest

from poe2_mcp import db, draft_preferences, gear_validation, item_classes, profiles, progression_validation, quest_rewards, server
from poe2_mcp.config import DB_PATH


@pytest.fixture()
def conn():
    with sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True) as c:
        c.row_factory = sqlite3.Row
        yield c
    c.close()


def test_players_words_reach_the_new_classes(conn) -> None:
    for word in ("quarterstaff", "Quarterstaves", "warstaff", "staff"):
        assert db.weapon_class(word) == "Quarterstaff"
        assert draft_preferences.resolve_weapon(word, db.weapon_class) == "Quarterstaff"
    assert all(draft_preferences.asks_for_shield(w) for w in ("shield", "mace and buckler", "targe", "a tower shield", "crest shield"))
    assert not draft_preferences.asks_for_shield("energy shield")

    def classes(word: str) -> set[str]:
        return {b["item_class"] for b in db.search_bases_and_runes(conn, kind="bases", slot_or_type=word, limit=400)["bases"]}

    assert classes("shield") == set(item_classes.SHIELDS)
    assert classes("quarterstaff") == {"Quarterstaff"}
    assert classes("buckler") == {"Buckler"}
    assert classes("staff") == {"Quarterstaff", "Staff"}
    assert {u["item_class"] for u in db.search_uniques(conn, slot="shield", limit=50)} == set(item_classes.SHIELDS)


def test_a_plain_staff_request_accepts_a_caster_staff() -> None:
    assert item_classes.fits_request("Quarterstaff", "Staff", "staff")
    assert not item_classes.fits_request("Quarterstaff", "Staff", "quarterstaff")
    assert not item_classes.fits_request("Quarterstaff", "Bow", "staff")


def test_the_index_knows_every_shield_as_an_off_hand(conn) -> None:
    rows = conn.execute(f"SELECT DISTINCT item_class, slot FROM bases WHERE item_class IN {item_classes.SHIELD_SQL}").fetchall()
    assert {(r["item_class"], r["slot"]) for r in rows} == {(name, "Weapon 2") for name in item_classes.SHIELDS}
    # A skill that needs a shield is found by its gem, not by a weapon type nobody holds in the main hand.
    named = {w for (kinds,) in conn.execute("SELECT DISTINCT weapon_types FROM gems") for w in str(kinds or "").split(", ")}
    assert not named & set(item_classes.SHIELDS) and "Quarterstaff" in named


def test_runes_follow_the_base_type() -> None:
    assert gear_validation._rune_slots({"type": "Quarterstaff", "weapon": {}}) == {"quarterstaff"}
    assert gear_validation._rune_slots({"type": "Quarterstaff", "weapon": {"PhysicalMin": 1}}) == {"quarterstaff", "weapon"}
    assert gear_validation._rune_slots({"type": "Targe", "armour": {"Armour": 1}}) == {"targe", "armour"}
    assert gear_validation._rune_slots({"type": "Staff"}) == {"staff", "caster"}


def test_quest_rewards_keep_their_old_names_and_points() -> None:
    fixed = {q["config_key"]: q["stat"] for q in profiles.load_quest_rewards() if q["stat"]}
    assert fixed["questAct 1FreythornKing In The Mists"] == "+30 to Spirit"
    assert sum(int(s[1:3]) for s in fixed.values() if "Spirit" in s) == 100
    assert sum(points for _, points in quest_rewards.passive_points()) == 24
    assert all(r["points"] or r["node"] or r["config_key"] in quest_rewards.UNSUPPORTED_KEYS for r in quest_rewards.REWARDS)
    assert all(len(r["effects"]) == len(r["options"]) for r in quest_rewards.REWARDS if r["node"])
    choices = {q["config_key"]: q["options"] for q in progression_validation.quest_reward_choices(100)}
    assert {"#% increased cooldown recovery rate": 12.0} in choices["questInterlude 2QimahSeven Pillars"]


def test_a_reward_pob2_dropped_is_explained() -> None:
    key = next(iter(quest_rewards.UNSUPPORTED_KEYS))
    assert "set_custom_mods" in profiles.check_config_inputs({key: "+5 to all Attributes"}, [])[0]
    assert profiles.check_config_inputs({key: "None"}, []) == []


@pytest.mark.parametrize("words, one", [
    ("bucklers", "Buckler"), ("Tower Shields", "Tower Shield"), ("quarterstaves", "Quarterstaff"), ("targes", "Targe"), ("crest shields", "Crest Shield"), ("daggers", "Dagger"), ("foci", "Focus"), ("focuses", "Focus"),
])
def test_plural_words_find_the_items(conn, words: str, one: str) -> None:
    for found in (db.search_uniques(conn, slot=words, limit=50), server.search_uniques(slot=words, limit=50)):
        assert found and {u["item_class"] for u in found} == {one}
    assert one in {u["item_class"] for u in server.search_uniques(words, limit=50)}
    for asked in ({"slot_or_type": words}, {"query": words}):
        bases = db.search_bases_and_runes(conn, kind="bases", limit=50, **asked)["bases"]
        assert one in {b["item_class"] for b in bases}, asked


def test_singular_leaves_other_words_alone() -> None:
    assert [item_classes.singular(w) for w in ("Boots", "gloves", "Focus", "Two  Hand Swords", "staves", "")] == ["boots", "gloves", "focus", "two hand sword", "staff", ""]


def test_the_lasting_quest_note_is_no_fault_of_the_build() -> None:
    """Checks that turn a build down for its warnings would otherwise turn down most imported builds."""
    note = "None are counted here."
    assert quest_rewards.build_warnings({"warnings": [note], "quest_note": note}) == []
    assert quest_rewards.build_warnings({"warnings": ["Unmet Strength: 1 / 2", note], "quest_note": note}) == ["Unmet Strength: 1 / 2"]
    assert quest_rewards.build_warnings({"warnings": [note, "Open choice."], "choice_notes": ["Open choice."]}) == [note]
    assert quest_rewards.build_warnings({}) == []
