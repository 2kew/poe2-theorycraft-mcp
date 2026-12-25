"""Shield attacks are ranked, screened and drafted with a shield in the off hand."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from poe2_mcp import db, draft_preferences, drafting, gear_validation, item_classes, player_limits
from poe2_mcp.pob_client import get_pob_client

_TITAN_LIMITS = {"level": 76, "max_buttons": 2, "no_swap": True, "no_uniques": True}


@pytest.mark.parametrize(("words", "asked", "main_hand"), [
    ("shield", True, None), ("Shield Titan", True, None), ("mace and shield", True, "One Hand Mace"),
    ("hammer and shield", True, "One Hand Mace"), ("sword and board", True, "One Hand Sword"), ("buckler", True, None),
    ("energy shield", False, None), ("One Hand Mace", False, "One Hand Mace"), ("", False, None),
])  # fmt: skip
def test_shield_words(words, asked, main_hand):
    assert draft_preferences.asks_for_shield(words) is asked
    assert draft_preferences.shield_main_hand(words) == main_hand


def test_shield_skills_are_found_from_gem_data():
    conn = db.connect_db()
    shield = {r["name"] for r in conn.execute("SELECT * FROM gems WHERE gem_type != 'Support' AND availability = 'craftable'") if draft_preferences.needs_shield(r)}
    assert {"Resonating Shield", "Shield Charge", "Shield Wall"} <= shield
    assert not shield & {"Boneshatter", "Earthquake", "Ghost Dance", "Magma Barrier"}
    for name in ("Resonating Shield", "Shield Charge"):
        skill = drafting._read_skill(conn, name, 76)
        assert skill["shield"] and skill["attack"]
    assert drafting.typical_off_hand(conn, {"off_hand": "Shield"}, 76).splitlines()[2] == "Vaal Tower Shield"
    assert drafting.typical_off_hand(conn, {}, 76) is None


def test_a_shield_skill_refuses_a_two_handed_weapon_before_touching_pob():
    conn = db.connect_db()
    client = Mock()
    skill = drafting._read_skill(conn, "Resonating Shield", 76)
    with pytest.raises(ValueError, match="one-handed"):
        drafting._arm(client, conn, "b", skill, "Two Hand Mace", 76, "medium", "early_maps")
    client.call.assert_not_called()


def test_ranking_measures_shield_attacks_with_a_shield():
    client, conn = get_pob_client(), db.connect_db()
    ranked = drafting.rank_main_skills(client, conn, "Warrior", 76, ascendancy="Titan", weapon_type="One Hand Mace", top=40)
    rows = {r["skill"]: r for r in ranked["skills"]}
    for name in ("Resonating Shield", "Shield Charge"):
        assert rows[name]["damage"] > 0 and rows[name]["weapon"] == "One Hand Mace" and rows[name]["off_hand"] == "Shield"
    assert "Resonating Shield" not in ranked["not_measurable"]
    assert not rows["Boneshatter"].get("off_hand")  # other skills keep an empty off hand
    plain = drafting.rank_main_skills(client, conn, "Warrior", 76, weapon_type="shield", top=40)
    assert plain["off_hand"] == "Shield" and "weapon_type" not in plain
    assert {r["skill"] for r in plain["skills"]} >= {"Resonating Shield", "Shield Charge"}
    assert all(r.get("off_hand") == "Shield" for r in plain["skills"])


@pytest.mark.parametrize("skill", ["Resonating Shield", "Shield Charge"])
def test_level_76_titan_shield_draft_keeps_a_rare_shield_within_limits(skill):
    client, conn = get_pob_client(), db.connect_db()
    draft = drafting.draft_stage(client, conn, skill, 76, "Warrior", "Titan", weapon_type="One Hand Mace", player_limits=_TITAN_LIMITS)
    sessions = [draft["build_id"]]
    try:
        assert draft["measured"]["damage"] > 0
        assert not [f for f in draft["limit_findings"] if f["severity"] == "error"]
        exported = client.call("export_build", build_id=draft["build_id"])
        assert not [f for f in gear_validation.validate_gear(exported["pob_code"]) if f["severity"] == "error"]
        copy = client.call("import_build", code_or_xml=exported["pob_code"])
        sessions.append(copy["build_id"])
        stats = copy["stats"]
        main, off = stats["equipment"]["Weapon 1"], stats["equipment"]["Weapon 2"]
        assert main["type"] == "One Hand Mace" and item_classes.is_shield(off["type"])
        assert main["rarity"] == off["rarity"] == "RARE"
        assert stats["offense"]["combined_dps"] > 0
        assert len(player_limits.stats_buttons(stats)) <= 2
        assert not [f for f in player_limits.check_limits(_TITAN_LIMITS, None, stats) if f["severity"] == "error"]
        assert any(g["slot"] == "Weapon 2" and g["target_base"] == off["base_name"] for g in draft["guide_stage"]["gear_priorities"])
    finally:
        for build_id in sessions:
            client.call("delete_session", build_id=build_id)


def test_a_plain_shield_request_holds_a_shield_next_to_an_ordinary_attack():
    client, conn = get_pob_client(), db.connect_db()
    draft = drafting.draft_stage(client, conn, "Boneshatter", 40, "Warrior", weapon_type="mace and shield")
    try:
        equipment = client.call("get_stats", build_id=draft["build_id"])["stats"]["equipment"]
        assert equipment["Weapon 1"]["type"] == "One Hand Mace" and item_classes.is_shield(equipment["Weapon 2"]["type"])
    finally:
        client.call("delete_session", build_id=draft["build_id"])
