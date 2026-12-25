"""What a player asks for is read in full, checked before anything is built, and named in the guide. No simulator needed."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from poe2_mcp import db, draft_preferences, drafting, partners, progression_validation, skill_sources, upgrades, workflows
from poe2_mcp.guide_schema import SkillGroupSpec


@pytest.fixture(scope="module")
def conn():
    with db.connect_db() as c:
        yield c


@pytest.mark.parametrize(("words", "gem", "inside", "reported"), [
    ("Spell Totem + Commet", "Spell Totem", "Comet", ["Commet"]), ("CoC Comet", "Cast on Critical", "Comet", ["CoC"]),
    ("fire ball spell totem", "Spell Totem", "Fireball", ["fire ball"]), ("Firestorm Cast on Crit", "Cast on Critical", "Firestorm", ["Cast on Critical"]),
    ("Cast on Critical Strike", "Cast on Critical", None, ["Cast on Critical Strike"]), ("Ember Fusillade + Demon Form", "Demon Form", "Ember Fusillade", []),
    ("Ruzhan", "Ruzhan, the Blazing Sword", None, ["Ruzhan"]), ("Shock and Awe", "Shock and Awe", None, []), ("Raise Spectre", "Summon Spectre", None, []),
])  # fmt: skip
def test_every_part_of_a_request_is_read_and_each_changed_name_reported(conn, words, gem, inside, reported):
    main, payload, read = skill_sources.resolve_request(conn, words)
    assert (main, payload) == (gem, inside)
    assert all(word in " ".join(read) for word in reported) and bool(read) == bool(reported)


_ACTIVE = "SELECT DISTINCT name FROM gems WHERE gem_type != 'Support' AND availability = 'craftable' ORDER BY name"
with db.connect_db() as _c:
    CARRIERS = sorted(skill_sources._carrier_names(_c))
    SKILLS = [r[0] for r in _c.execute(_ACTIVE) if r[0] not in CARRIERS]


@pytest.mark.parametrize("form", ["{0} + {1}", "{1} {0}", "{0} {1}", "{0} ({1})", "{0} with {1}", "{0} - {1}", "{1} + {0}"])
@pytest.mark.parametrize("carrier", CARRIERS)
def test_no_socketed_skill_is_lost_in_any_way_of_naming_the_pair(conn, carrier, form):
    lost = {s: read for s in SKILLS if set((read := skill_sources.resolve_request(conn, form.format(carrier, s)))[:2]) != {carrier, s} or read[2]}
    assert not lost


@pytest.mark.parametrize(("words", "gem", "inside"), [
    ("Shok and Awe", "Shock and Awe", None), ("Cast on Elemental Ailmet", "Cast on Elemental Ailment", None), ("Cast on Critical Hits - Comet", "Cast on Critical", "Comet"),
    ("CoC (Ember Fusilade)", "Cast on Critical", "Ember Fusillade"), ("Spectre (Vaal Guard)", "Summon Spectre", "Vaal Guard"), ("Cast on Critical + Arcc", "Cast on Critical", "Arc"),
])  # fmt: skip
def test_a_misspelling_is_still_read_after_the_text_is_split(conn, words, gem, inside):
    assert skill_sources.resolve_request(conn, words)[:2] == (gem, inside)


@pytest.mark.parametrize(("words", "gem", "inside"), [
    ("Fireball totem", "Spell Totem", "Fireball"), ("fire ball Totems", "Spell Totem", "Fireball"), ("Sunder totem", "Ancestral Warrior Totem", "Sunder"), ("Fireball Spell Totem", "Spell Totem", "Fireball"),
    ("Shockwave Totem", "Shockwave Totem", None), ("Spell Totems", "Spell Totem", None), ("Ancestral Warrior Totem", "Ancestral Warrior Totem", None),
])  # fmt: skip
def test_a_skill_named_as_a_totem_goes_into_the_totem_that_can_use_it(conn, words, gem, inside):
    main, payload, read = skill_sources.resolve_request(conn, words)
    assert (main, payload) == (gem, inside)
    if words == "Fireball totem":
        assert read == ["'Fireball totem' was read as Spell Totem + Fireball."]


def test_a_skill_no_totem_can_use_is_refused(conn):
    with pytest.raises(ValueError, match="not a skill gem"):
        skill_sources.resolve_request(conn, "Lightning Arrow totem")


class _Hands:
    """A character whose damage depends on what it holds. No simulator."""

    def __init__(self, level, dps, dex=60):
        self.level, self.dps, self.dex, self.held = level, dps, dex, {}

    def call(self, action, **kw):
        if action == "equip_item":
            self.held[kw["slot_name"]] = {"base_name": kw["raw_text"]}
        elif action == "unequip_slot":
            self.held.pop(kw["slot_name"], None)
        elif action == "measure_changes":
            return {"results": [self.dps(c["raw"]) for c in kw["changes"]]}
        two = (self.held.get("Weapon 2") or {}).get("base_name")
        return {"stats": {"character": {"level": self.level}, "attributes": {"dex": self.dex}, "equipment": dict(self.held), "offense": {"combined_dps": self.dps(two)["dps"]}}}


@pytest.mark.parametrize(("level", "gain", "held"), [(88, 1.5, "Tasalian Focus"), (64, 1.5, "Hallowed Focus|Oracular Focus"), (88, 1.005, "a shield")])
def test_the_hand_beside_a_wand_holds_the_best_focus_of_the_level(conn, monkeypatch, level, gain, held):
    hands = _Hands(level, lambda two: {"dps": 1000 * (gain if two and "Focus" in two else 1)})
    monkeypatch.setattr(drafting.gearing, "_plain", lambda conn, slot, base, level: base)
    monkeypatch.setattr(drafting.gearing, "equip_realistic_gear", lambda *a, **k: {"equipped": []})
    monkeypatch.setattr(drafting, "_shield_in_empty_hand", lambda client, *a: client.call("equip_item", slot_name="Weapon 2", raw_text="a shield"))
    drafting._focus_in_empty_hand(hands, conn, "b", level, "medium", "endgame")
    assert hands.held["Weapon 2"]["base_name"] in held.split("|")


def test_a_bow_held_for_the_skill_beside_a_trigger_may_need_dexterity_still_to_come(conn, monkeypatch):
    # The tree and gear add some Dexterity: a bow a few points out of reach is taken, one far out of reach is not.
    need = {r["name"]: r["req_dex"] for r in conn.execute("SELECT name, req_dex FROM bases WHERE item_class = 'Bow'")}
    monkeypatch.setattr(drafting.gearing, "_plain", lambda conn, slot, base, level: base)
    asked = {}

    def spared(level, dex, ranks):
        hands = _Hands(level, lambda bow: {"dps": 100 + need.get(bow, 0), "unmet": {"Dex": max(0, need.get(bow, 0) - dex)}}, dex)
        real = drafting.gearing.best_weapon_base
        with monkeypatch.context() as m:
            m.setattr(drafting, "_index_of", lambda client, build_id, name: name)
            m.setattr(drafting, "_reselect", lambda client, build_id, name: asked.setdefault(bool(ranks), []).append(name))
            m.setattr(drafting.gearing, "best_weapon_base", lambda *a, **k: asked.setdefault("base", real(*a, **k)))
            m.setattr(drafting.gearing, "equip_realistic_gear", lambda *a, **k: {"equipped": []})
            asked.pop("base", None)
            return need[drafting._arm(hands, conn, "b", {"name": "Lightning Arrow", "weapon_types": ["Bow"], "attack": True, **({"rank_weapon_by": ranks} if ranks else {})}, None, level, "medium", "endgame")]

    ranks = ("Lightning Arrow", "Comet")
    top = max(need.values())
    assert spared(88, top - 24, None) <= top - 24 and spared(88, top - 24, ranks) == top
    assert spared(88, top - 26, ranks) < top  # never more than 25 points
    assert spared(45, 60, None) <= 60 < spared(45, 60, ranks) <= 75  # a third of the level
    assert asked[True] == [*ranks] * 3 and False not in asked  # ranked by the attack that uses it, then put back


def test_two_skills_that_hold_nothing_are_refused_with_the_reason(conn):
    with pytest.raises(ValueError, match="Essence Drain and Contagion are two skills the player presses.*Give main_skill the one whose damage matters most"):
        drafting._read_skill(conn, "Essence Drain + Contagion", 88)


@pytest.mark.parametrize("words", ["Spell Totem + Comet", "Comet Spell Totem", "Spell Totem (Commet)", "Comet with Spell Totem", "Spell Totem - Comet", "Comet"])
def test_every_tool_reads_a_request_the_same_way(conn, words):
    used = {"index": 1, "carried": True, "gem": "Comet", "name": "Comet"}
    stats = {"offense": {"main_skill_name": "Comet", "combined_dps": 100}, "character": {"level": 88},
             "skills": [{"index": 1, "is_main": True, "main_active_skill": 1, "gems": [{"name": "Spell Totem"}, {"name": "Comet"}], "active_skills": [used]}]}
    assert skill_sources.names_the_measured_skill(conn, stats, words) and not skill_sources.names_the_measured_skill(conn, stats, "Spell Totem (Arc)")
    assert not [i for i in upgrades.target_issues(conn, stats, expected_skill=words) if i["kind"] == "skill_mismatch"]
    plain = "Comet" if words == "Comet" else "Spell Totem + Comet"
    started = workflows.start_here("endgame_guide", class_name="Sorceress", main_skill=words)["preferences"]
    assert started["draft_stage"]["main_skill"] == plain and ("Commet" in started.get("check_skill_name", "")) == ("Commet" in words)
    assert workflows.start_here("improve_character", character="export", main_skill=words)["preferences"]["find_upgrades"]["expected_skill"] == plain


@pytest.mark.parametrize(("words", "why"), [
    ("Spell Totem + qwerty", "'qwerty' in 'Spell Totem \\+ qwerty' is not a skill gem"), ("boneshatter comet", "is not a skill gem"),
    ("Spell Totem + Comet + Fireball", "names 3 skills"), ("Spell Totem + Comet + Heavy Swing", "support gem"), ("minions", "is not a skill gem"),
    ("concoction", "Did you mean: Acidic Concoction"),
])  # fmt: skip
def test_a_part_that_names_no_skill_is_refused_and_not_left_out(conn, words, why):
    with pytest.raises(ValueError, match=why):
        skill_sources.resolve_request(conn, words)


def test_a_misspelt_payload_argument_is_read_and_reported_too(conn):
    skill = drafting._read_skill(conn, "Spell Totem", 88, "Commet")
    assert skill["payload"] == "Comet" and "Commet" in drafting._name_resolved(skill)


def test_only_a_gem_the_character_can_cut_is_socketed(conn):
    with pytest.raises(ValueError, match="not a gem a player can cut: it is granted by the Blood Mage passive"):
        drafting._read_skill(conn, "Spell Totem + Exsanguinate", 88, None, "Sorceress")
    with pytest.raises(ValueError, match="Comet can first be used at level"):
        drafting._read_skill(conn, "Spell Totem + Comet", 15)
    with pytest.raises(ValueError, match="meta gem itself"):
        drafting._read_skill(conn, "Spell Totem", 88, "Cast on Critical")


def test_a_skill_used_with_a_form_needs_a_source_the_same_character_can_have(conn):
    used = drafting._read_skill(conn, "Demon Form + Exsanguinate", 88, None, "Witch", "Infernalist")["used_with"]
    assert used["grant"]["kind"] == "base" and used["grant"]["ascendancy" if "ascendancy" in used["grant"] else "name"] != "Blood Mage"
    with pytest.raises(ValueError, match="needs the ascendancy Smith of Kitava, not Infernalist|needs a Warrior"):
        drafting._read_skill(conn, "Demon Form + Manifest Weapon", 88, None, "Witch", "Infernalist")
    with pytest.raises(ValueError, match="not used by the player directly"):
        drafting._read_skill(conn, "Demon Form", 88, "Spell Totem", "Witch")
    with pytest.raises(ValueError, match="is a unique, which the player does not want"):
        drafting._read_skill(conn, "Thundergod's Wrath", 88, None, "Warrior", None, True)


@pytest.mark.parametrize(("words", "meant"), [
    ("Unarmed", True), ("hollow palm", True), ("no weapon", True), ("no weapons, please", True), ("bare hands", True), ("fists", True),
    ("no weapon preference", False), ("no weapon swap", False), ("Quarterstaff or fists", False), ("quarterstaff or unarmed", False), ("not unarmed", False), ("", False),
])  # fmt: skip
def test_only_a_request_for_bare_hands_is_read_as_one(words, meant):
    assert draft_preferences.asks_unarmed(words) is meant


def test_bare_hands_are_refused_for_a_skill_that_needs_a_weapon(conn):
    palm = drafting._read_skill(conn, "Ice Strike", 88)
    skill_sources.bare_hands(palm)
    assert palm["hollow_palm"]
    for name in ("Boneshatter", "Manifest Weapon"):
        with pytest.raises(ValueError, match="bare hands"):
            skill_sources.bare_hands(drafting._read_skill(conn, name, 88, None, "Warrior"))


def test_start_here_keeps_bare_hands_for_every_later_step():
    hints = workflows.start_here("endgame_guide", class_name="Monk", weapon_type="Unarmed")["preferences"]
    assert hints["discover_builds"]["weapon_type"] == hints["draft_stage"]["weapon_type"] == "Unarmed"
    assert draft_preferences.resolve_weapon(hints["guide"]["requested_weapon"], db.weapon_class) == "None"  # what the guide check compares with


@pytest.mark.parametrize("exported", ["Spectre: Vaal Guard", "Spectre: {0}"])
def test_a_guide_for_a_bound_monster_finds_its_gem_in_the_export(exported):
    found = []
    check = SimpleNamespace(add=lambda *a, **k: found.append(a))
    group = SimpleNamespace(gems=[SimpleNamespace(name=exported)], enabled=True)
    snap = SimpleNamespace(groups=[group])
    for listed in ("Spectre: Vaal Guard", "Summon Spectre"):
        progression_validation._Validator.check_weapon_set(check, SkillGroupSpec(label="x", gems=[listed]), snap, "stages[0].skills[0]")
    assert not found
    progression_validation._Validator.check_weapon_set(check, SkillGroupSpec(label="x", gems=["Tamed Companion"]), snap, "stages[0].skills[0]")
    assert [f[1] for f in found] == ["skill_not_exported"]
    assert progression_validation.bound_gem(exported) in progression_validation._UNCUT_EXCEPTIONS


def test_a_guide_lists_the_item_its_main_skill_comes_from_first():
    gear = [{"slot": "Helmet", "target_base": "Hood", "priority_stats": ["Life"]}, {"slot": "Weapon 1", "target_base": "Hammer", "priority_stats": ["Damage"]}]
    unique = {"kind": "unique", "name": "Mjolner", "slot": "Weapon", "item_class": "One Hand Mace"}
    out = skill_sources.with_granting_items(gear, [unique, {"kind": "passive", "name": "Living Weapon", "ascendancy": "Smith of Kitava"}])
    assert out[0]["slot"] == "Weapon 1" and out[0]["unique_option"] == "Mjolner" and out[0]["priority_stats"][0].startswith("Grants the main skill")
    assert [e["slot"] for e in out] == ["Weapon 1", "Helmet"]
    assert skill_sources.with_granting_items([], [{**unique, "kind": "base", "name": "Offering Wand"}])[0]["target_base"] == "Offering Wand"


def test_a_spell_gets_a_spell_to_fill_the_time_and_an_attack_an_attack(conn, monkeypatch):
    asked = []
    monkeypatch.setattr(skill_sources, "_source_rows", lambda c, n, b, skill, *a, **k: asked.append(skill) or [])
    for skill in ({"gem": "Cast on Dodge", "payload": "Tornado"}, {"gem": "Boneshatter"}):
        partners._damaging(None, conn, "b", skill, 88, frozenset(), {"Quarterstaff"}, {})
    assert (asked[0]["fed_by"], asked[0]["fixed_weapon"]) == ({"spell"}, "Wand")
    assert (asked[1]["fed_by"], asked[1]["fixed_weapon"]) == (set(), "Quarterstaff")


def _options(**extra):
    row = {"id": "x", "name": "Guard", "spirit": 200.0, "reservation": 60, "areas": ["Aggorat"], "skills": [{"index": 1, "id": "a", "name": "Strike", "dps": 100.0, "speed": 1.0}], **extra}
    return SimpleNamespace(call=lambda *a, **k: {"results": [row]})


def test_a_spirit_limit_decides_how_many_spectres_are_counted():
    assert skill_sources.monsters(_options(), "b", 1, "Spectre")[0]["score"] == 300
    assert skill_sources.monsters(_options(), "b", 1, "Spectre", None, 130)[0]["score"] == 200
    assert skill_sources.monsters(_options(), "b", 1, "Spectre", None, 50) == []


def test_stopping_a_stuck_simulator_says_why(caplog):
    from poe2_mcp.pob_client import _ACTION_TIMEOUTS, PoB2Client

    client = PoB2Client()
    client._proc = SimpleNamespace(pid=1, poll=lambda: 0, stdin=None, stdout=None, stderr=None)
    with caplog.at_level(logging.WARNING):
        client._kill_locked("no answer to 'minion_options' within 600 s")
    assert "minion_options" in caplog.text and _ACTION_TIMEOUTS["minion_options"] >= 600


def test_the_life_a_form_burns_is_not_a_reason_the_skill_cannot_be_paid_for():
    from poe2_mcp import feel_audit

    offense, defense = {"speed": 1.0, "life_cost": 10}, {"net_life_regen": -163, "life_regen": 0, "mana_regen": 50}
    assert feel_audit.sustained_dps_estimate(offense, defense, 1000, "combined_dps", 88)["sustained_dps"] == 0
    formed = feel_audit.sustained_dps_estimate(offense, {**defense, "in_timed_form": True}, 1000, "combined_dps", 88)
    assert formed["sustained_dps"] == 1000 and "shortens the form" in " ".join(formed["assumptions"])
