"""A player who asks for a weapon, a feel or a skill in their own words gets what they asked for."""

from __future__ import annotations

from typing import Any

import pytest

from poe2_mcp import db, draft_preferences as prefs, drafting, server


@pytest.mark.parametrize(
    ("words", "kind"),
    [
        ("big hammer", "Two Hand Mace"), ("a big hammer that blows up the screen", "Two Hand Mace"), ("two handed mace", "Two Hand Mace"),
        ("Two-Handed Mace", "Two Hand Mace"), ("2h mace", "Two Hand Mace"), ("hammer", "Two Hand Mace"), ("one handed hammer", "One Hand Mace"),
        ("Shadow dagger", "Dagger"), ("daggers", "Dagger"), ("knives", "Dagger"), ("greatsword", "Two Hand Sword"), ("quarterstaff", "Quarterstaff"), ("staff", "Quarterstaff"),
        ("xbow", "Crossbow"), ("bows", "Bow"),
    ],
)  # fmt: skip
def test_weapon_words_resolve_to_the_game_weapon(words: str, kind: str):
    assert prefs.resolve_weapon(words, db.weapon_class) == kind


def test_exact_weapon_names_and_errors_stay_as_they_were():
    assert prefs.resolve_weapon("Two Hand Mace", db.weapon_class) == "Two Hand Mace"
    assert prefs.resolve_weapon("Trap Tool", db.weapon_class) == "Trap"
    with pytest.raises(ValueError, match="Unknown weapon_type"):
        prefs.resolve_weapon("lute", db.weapon_class)


@pytest.mark.parametrize(
    ("words", "style"),
    [("", ""), ("clear", "clear"), ("AoE", "clear"), ("blow up the screen", "clear"), ("clear them all", "clear"), ("boss", "boss"),
     ("single target", "boss"), ("balanced", "balanced")],
)  # fmt: skip
def test_playstyle_words(words: str, style: str):
    assert prefs.resolve_playstyle(words) == style


def test_unknown_playstyle_is_refused():
    with pytest.raises(ValueError, match="playstyle is one of"):
        prefs.resolve_playstyle("cozy")


def _row(skill: str, damage: float, weapon: str, tags: list[str], **extra: Any) -> dict[str, Any]:
    return {"skill": skill, "damage": damage, "weapon": weapon, "tags": tags, "usable_from_level": 1, **extra}


ROWS = [
    _row("Boss Smash", 900, "Two Hand Mace", ["melee", "strike"]),
    _row("Quake", 700, "Two Hand Mace", ["melee", "slam", "area"]),
    _row("Stab", 650, "Dagger", ["melee", "strike"]),
    _row("Arrow Rain", 600, "Bow", ["projectile", "area"]),
    _row("Arrow Two", 590, "Bow", ["projectile"]),
    _row("Corpse Pop", 580, "Wand, or any caster weapon", ["spell", "area"], needs_setup=True),
    _row("Bolt", 500, "Wand, or any caster weapon", ["spell", "chaining"]),
    _row("Skelly", 400, "Sceptre", [], minions=True),
    _row("Finisher", 5000, "Two Hand Mace", ["melee", "area"], needs_resource="Glory"),
]


def test_clear_puts_pack_skills_first_but_keeps_measured_order_inside():
    ordered = [r["skill"] for r in prefs.order_for_playstyle(ROWS, "clear")]
    assert ordered.index("Quake") < ordered.index("Boss Smash") and ordered.index("Arrow Rain") < ordered.index("Stab")
    area = [r for r in prefs.order_for_playstyle(ROWS, "clear") if "area" in r["tags"] and not r.get("needs_resource")]
    assert [r["damage"] for r in area] == sorted((r["damage"] for r in area), reverse=True)
    assert ordered[-1] == "Finisher", "a finisher still comes last"
    assert prefs.order_for_playstyle(ROWS, "boss") == ROWS and prefs.order_for_playstyle(ROWS, "") == ROWS


def test_the_shortlist_spans_families_and_skips_what_the_player_cannot_use():
    short = prefs.diverse_shortlist(ROWS)
    names = [r["skill"] for r in short]
    assert len({r["family"] for r in short}) == len(short)
    assert "Finisher" not in names and "Corpse Pop" not in names
    assert {"Boss Smash", "Stab", "Arrow Rain", "Bolt", "Skelly"} <= set(names)
    assert all(r["clears_packs"] for r in prefs.diverse_shortlist(ROWS, playstyle="clear"))


def test_common_skill_names_resolve():
    names = ["Lightning Arrow", "Oil Barrage", "Hammer of the Gods", "Boneshatter", "Fireball"]
    assert prefs.closest_skill_names("oil barage", names) == ["Oil Barrage"]
    assert prefs.closest_skill_names("lightning arrows", names) == ["Lightning Arrow"]
    assert prefs.closest_skill_names("hammer of the gods", names) == ["Hammer of the Gods"]
    assert prefs.closest_skill_names("fire ball", names) == ["Fireball"]
    assert prefs.closest_skill_names("qwerty", names) == []


def test_drafting_reads_a_misspelt_skill_and_says_so():
    with server._conn() as conn:
        got = drafting._read_skill(conn, "boneshater", 40)
        assert got["name"] == "Boneshatter" and got["asked_as"] == "boneshater"
        with pytest.raises(ValueError, match="is not a skill gem"):
            drafting._read_skill(conn, "qwertyuiop", 40)


def test_a_dagger_build_starts_with_a_dagger_skill(monkeypatch):
    calls: list[str | None] = []

    def fake_rank(client, conn, class_name, level, weapon_type=None, top=12, **_):
        calls.append(weapon_type)
        if weapon_type == "Dagger":
            return {"skills": [_row("Dagger Starter", 50, "Dagger", ["melee"])]}
        return {"skills": [_row("Bow Starter", 90, "Bow", ["projectile"]), _row("Mace Starter", 80, "One Hand Mace", ["melee"])]}

    monkeypatch.setattr(drafting, "rank_main_skills", fake_rank)
    assert drafting._starter(None, None, "Ranger", ["Dagger"], 10, held="Dagger") == ("Dagger Starter", "Dagger")
    assert calls == [None, "Dagger"]
    calls.clear()
    assert drafting._starter(None, None, "Warrior", ["One Hand Mace", "Dagger"], 10, held="One Hand Mace") == ("Mace Starter", "One Hand Mace")
    assert calls == [None], "the class's own list had the weapon, so nothing more is measured"


def test_rank_main_skills_takes_player_words_live():
    with server._conn() as conn:
        got = drafting.rank_main_skills(server.get_pob_client(), conn, "Warrior", 20, weapon_type="big hammer", top=20, playstyle="clear")
    assert got["weapon_type"] == "Two Hand Mace" and got["playstyle"] == "clear"
    assert got["shortlist"] and all(row["weapon"] == got["skills"][0]["weapon"] for row in got["shortlist"])
    assert got["skills"] and {r["weapon"] for r in got["skills"]} == {"Two Hand Mace"}
    flags = [bool(r.get("clears_packs")) for r in got["skills"] if not r.get("attributes_missing") and not r.get("needs_resource")]
    assert flags == sorted(flags, reverse=True), "skills that hit packs come first"
