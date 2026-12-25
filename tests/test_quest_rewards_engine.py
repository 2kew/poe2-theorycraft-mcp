"""The campaign's rewards are passive tree nodes in PoB2 0.28. Builds, saves and the old config names must agree on them."""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from poe2_mcp import quest_rewards, server
from poe2_mcp.guide_schema import BuildGuideSpec, ProgressionStageSpec
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_codec import encode_pob_code
from poe2_mcp.progression_validation import validate_progression

KING = "questAct 1FreythornKing In The Mists"
VENOM = "questAct 3Venom CryptsVenom Draught"
FIXED = [r["config_key"] for r in quest_rewards.REWARDS if r["node"] and not r["options"]]


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    yield client
    client.close()


def _spirit(stats: dict[str, Any]) -> float:
    return stats["defense"]["spirit_from_quests"]


def _new(pob: PoB2Client, **config: Any) -> dict[str, Any]:
    return pob.call("create_build", class_name="Monk", level=80, name="Quests", config=config)


def test_config_names_switch_the_rewards(pob: PoB2Client) -> None:
    made = _new(pob)
    bid = made["build_id"]
    assert _spirit(made["stats"]) == 100
    assert _spirit(pob.call("set_config", build_id=bid, config={KING: False})["stats"]) == 70
    assert _spirit(pob.call("set_config", build_id=bid, config={KING: None})["stats"]) == 100
    # A choice: one option at a time, and "None" takes it back.
    for value in ("25% increased Stun Threshold", "25% increased Mana Regeneration Rate"):
        pob.call("set_config", build_id=bid, config={VENOM: value})
        assert pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"][VENOM] == value
    pob.call("set_config", build_id=bid, config={VENOM: "None"})
    assert VENOM not in pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"]


def test_rewards_are_not_passives_the_player_paid_for(pob: PoB2Client) -> None:
    ids = set(_new(pob)["stats"]["character"]["allocated_node_ids"])
    assert not ids & {r["node"] for r in quest_rewards.REWARDS}


def test_a_character_without_any_reward_stays_without(pob: PoB2Client) -> None:
    bid = _new(pob, **{key: False for key in FIXED})["build_id"]
    copy = pob.call("clone_build", source_build_id=bid)
    assert _spirit(copy["stats"]) == 0
    assert not any("quest" in w for w in copy["stats"]["warnings"])


def _export(pob: PoB2Client, level: int = 80, *inputs: str, **saved: float) -> str:
    """A file without quest nodes, as older versions wrote it: these config inputs, and these numbers saved with it."""
    bid = pob.call("create_build", class_name="Monk", level=level, name="Old")["build_id"]
    xml = pob.call("get_session_xml", build_id=bid)["xml"]
    pob.call("delete_session", build_id=bid)
    nodes = {str(r["node"]) for r in quest_rewards.REWARDS if r["node"]}

    def without(match: re.Match[str]) -> str:
        return 'nodes="' + ",".join(n for n in match.group(1).split(",") if n not in nodes) + '"'

    xml = re.sub(r'<Input [^>]*name="quest[^>]*/>\s*', "", re.sub(r'nodes="([\d,]*)"', without, xml))
    xml = re.sub(r"<PlayerStat [^>]*/>\s*", "", xml)
    stats = "".join(f'<PlayerStat stat="{k}" value="{v}"/>' for k, v in saved.items())
    out = xml.replace("</ConfigSet>", "".join(inputs) + "</ConfigSet>", 1).replace("</Build>", stats + "</Build>", 1)
    assert "PlayerStat" in out or not saved
    return out


def _off(key: str) -> str:
    return f'<Input name="{key}" boolean="false"/>'


PICK = f'<Input name="{VENOM}" string="25% increased Mana Regeneration Rate"/>'
PILLARS = '<Input name="questInterlude 2QimahSeven Pillars" string="+5 to all Attributes"/>'


def _import(pob: PoB2Client, xml: str) -> tuple[str, dict[str, Any], str]:
    """(build id, stats, what it says about campaign rewards)"""
    res = pob.call("import_build", code_or_xml=xml)
    notes = [w for w in res["stats"]["warnings"] if "quest reward" in w]
    assert len(notes) <= 1 and res["stats"].get("quest_note") == (notes[0] if notes else None)
    return res["build_id"], res["stats"], notes[0] if notes else ""


def test_a_build_saved_before_the_nodes_existed_keeps_its_rewards(pob: PoB2Client) -> None:
    # Older PoB2 saved nothing when every fixed reward was on.
    _, loaded, note = _import(pob, _export(pob))
    assert _spirit(loaded) == 100 and "does not say" in note
    # It saved the ones that were off.
    _, loaded, note = _import(pob, _export(pob, 80, _off(KING)))
    assert _spirit(loaded) == 70 and not note
    # Seven Pillars has no node, so its reward becomes a modifier. It says nothing about the fixed rewards.
    _, after, note = _import(pob, _export(pob, 80, PILLARS))
    assert after["attributes"]["str"] == pytest.approx(loaded["attributes"]["str"] + 5)
    assert _spirit(after) == 100 and "does not say" in note


@pytest.mark.parametrize("level, spirit, cold, lightning", [(5, 0, 10, 0), (20, 30, 10, 0), (30, 30, 10, 0), (45, 60, 10, 10)])
def test_a_picked_option_does_not_prove_the_fixed_rewards(pob: PoB2Client, level: int, spirit: int, cold: int, lightning: int) -> None:
    bid, stats, note = _import(pob, _export(pob, level, PICK))
    none = pob.call("set_config", build_id=bid, config={key: False for key in FIXED})["stats"]
    assert _spirit(stats) == spirit and "does not say" in note
    assert stats["defense"]["cold_res"] - none["defense"]["cold_res"] == cold
    assert stats["defense"]["lightning_res"] - none["defense"]["lightning_res"] == lightning


def test_the_saved_spirit_shows_that_no_reward_was_counted(pob: PoB2Client) -> None:
    for level in (28, 80):
        bid, stats, note = _import(pob, _export(pob, level, PICK, PILLARS, Spirit=0))
        assert _spirit(stats) == 0 and stats["defense"]["spirit"] == 0
        assert "saved without the campaign quest rewards" in note and "read low here" in note and "Counted now: none" in note
        assert not pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"]
    # Even when some fixed rewards are named: PoB2 0.28 keeps old inputs and ignores them.
    _, stats, note = _import(pob, _export(pob, 80, _off(KING), Spirit=0))
    assert _spirit(stats) == 0 and "saved without" in note


def test_the_saved_spirit_shows_that_every_fixed_reward_was_counted(pob: PoB2Client) -> None:
    bid, stats, note = _import(pob, _export(pob, 80, PICK, Spirit=100))
    assert _spirit(stats) == 100 and "count every fixed one" in note and "Counted now: every fixed reward" in note and "read low" not in note
    assert pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"][VENOM]
    # Older PoB2 counted them at any level. A level 28 character has none from Act 3's end or later.
    _, stats, note = _import(pob, _export(pob, 28, PICK, Spirit=100))
    assert _spirit(stats) == 30 and "Not counted at level 28, because their areas come later" in note and "Kriar Village (Lythara)" in note


def test_saved_life_decides_when_the_file_has_no_spirit(pob: PoB2Client) -> None:
    bid, stats, _ = _import(pob, _export(pob, 80, PICK))
    without = pob.call("set_config", build_id=bid, config={key: False for key in FIXED})["stats"]
    assert _spirit(_import(pob, _export(pob, 80, PICK, Life=without["defense"]["life"]))[1]) == 0
    assert _spirit(_import(pob, _export(pob, 80, PICK, Life=stats["defense"]["life"]))[1]) == 100


def test_unclear_numbers_keep_the_closer_total_and_say_so(pob: PoB2Client) -> None:
    for saved, counted in ((40, 0), (70, 100)):
        _, stats, note = _import(pob, _export(pob, 80, PICK, Spirit=saved))
        assert _spirit(stats) == counted and "not clear" in note and f"saved with {saved}" in note


def test_the_note_stays_on_the_build_until_the_rewards_are_set(pob: PoB2Client) -> None:
    bid, _, note = _import(pob, _export(pob, 80, PICK, Spirit=0))
    other = _new(pob)["build_id"]  # another build loads in between, so this one comes back from its saved form
    assert note in pob.call("get_stats", build_id=bid)["stats"]["warnings"]
    copy = pob.call("clone_build", source_build_id=bid)
    assert copy["stats"]["warnings"].count(note) == 1
    assert not any("quest reward" in w for w in pob.call("get_stats", build_id=other)["stats"]["warnings"])
    assert not any("quest reward" in w for w in pob.call("set_config", build_id=bid, config={key: True for key in FIXED})["stats"]["warnings"])
    assert not any("quest reward" in w for w in pob.call("get_stats", build_id=bid)["stats"]["warnings"])
    assert note in pob.call("get_stats", build_id=copy["build_id"])["stats"]["warnings"]


def test_a_pasted_file_cannot_write_the_note(pob: PoB2Client) -> None:
    xml = _export(pob, 80, _off(KING)).replace("<PathOfBuilding2>", "<!-- tc-quest none 100 0 0 - -->\n<PathOfBuilding2>", 1)
    assert "tc-quest" in xml and not _import(pob, xml)[2]


def _passives(pob: PoB2Client, bid: str, alloc: list[str], dealloc: list[str]) -> dict[str, Any]:
    return pob.call("modify_passives", build_id=bid, alloc_ids=alloc, dealloc_ids=dealloc, attr_switches={}, weapon_set=0, passive_choices={})["stats"]


def test_the_note_follows_the_rewards_the_level_and_the_tree(pob: PoB2Client) -> None:
    bid, _, _ = _import(pob, _export(pob, 80, PICK, Spirit=0))
    # One reward settles that reward only.
    note = pob.call("set_config", build_id=bid, config={KING: True})["stats"]["quest_note"]
    assert "Counted now: Freythorn (King In The Mists)" in note and "Kriar Village (Lythara)" in note.split("these too")[1]
    # So does its node in the tree, also when the build is loaded again.
    nodes = {r["config_key"]: str(r["node"]) for r in quest_rewards.REWARDS if r["node"]}
    kriar = next(key for key in FIXED if "Kriar" in key)
    note = _passives(pob, bid, [nodes[kriar]], [])["quest_note"]
    assert "Kriar Village (Lythara)" not in note.split("these too")[1]
    _new(pob)
    assert pob.call("get_stats", build_id=bid)["stats"]["quest_note"] == note
    # Taking one off is an answer too.
    assert "King In The Mists" not in _passives(pob, bid, [], [nodes[KING]])["quest_note"]
    # A lower level has fewer of these quests behind it.
    low = pob.call("set_class", build_id=bid, class_name="Monk", level=20)["stats"].get("quest_note") or ""
    assert len(low) < len(note) and "A level 80" not in low
    pob.call("set_class", build_id=bid, class_name="Monk", level=80)
    assert "quest_note" not in pob.call("set_config", build_id=bid, config={key: True for key in FIXED})["stats"]


def test_a_level_change_moves_the_line_between_counted_and_left_out(pob: PoB2Client) -> None:
    bid, stats, note = _import(pob, _export(pob, 28, PICK, Spirit=100))
    assert _spirit(stats) == 30 and "Not counted at level 28" in note and "read low" not in note
    after = pob.call("set_class", build_id=bid, class_name="Monk", level=80)["stats"]["quest_note"]
    assert "Not counted at level" not in after and "A level 80 character has normally done these too" in after and "Kriar Village (Lythara)" in after


def test_a_file_that_marks_every_reward_as_not_done_gets_a_note_at_high_level(pob: PoB2Client) -> None:
    every = [_off(key) for key in FIXED]
    for level, more, noted in ((80, [], True), (65, [PICK], True), (64, [], False), (30, [], False)):
        _, stats, note = _import(pob, _export(pob, level, *every, *more, Spirit=0))
        assert _spirit(stats) == 0 and bool(note) is noted
        assert not noted or ("marks every fixed campaign quest reward as not done" in note and "Spirit, life and resistances read low here" in note and "switch the rewards on" in note)
    # One reward on is a file somebody filled in.
    assert not _import(pob, _export(pob, 80, *every[1:], Spirit=30))[2]


def test_a_saved_spirit_that_fits_the_level_is_not_called_lower(pob: PoB2Client) -> None:
    _, stats, note = _import(pob, _export(pob, 36, PICK, Spirit=60))
    assert _spirit(stats) == 60 and "its saved Spirit fits the ones its level can have" in note
    assert "lower" not in note and "read low" not in note and "not clear" not in note


FORGE, BREW = "15622", "57141"


def _open_choice(pob: PoB2Client, class_name: str, ascendancy: str, node: str, keep_skill: bool) -> dict[str, Any]:
    """A file with that passive that does not say which of its options was taken."""
    bid = pob.call("create_build", class_name=class_name, ascendancy=ascendancy, level=90, name="Choice")["build_id"]
    assert "choice_notes" not in _passives(pob, bid, [node], [])
    xml = re.sub(rf'<VariantOverride [^>]*nodeId="{node}"[^>]*/>', "", pob.call("get_session_xml", build_id=bid)["xml"])
    if not keep_skill:
        xml = re.sub(r'<Skill [^>]*source="Tree:.*?</Skill>', "", xml, flags=re.S)
    return pob.call("import_build", code_or_xml=xml)


def test_a_choice_the_file_leaves_open_counts_no_option(pob: PoB2Client) -> None:
    res = _open_choice(pob, "Shadow", "Infiltrator", FORGE, keep_skill=False)
    bid, stats = res["build_id"], res["stats"]
    assert stats["defense"]["spirit_unreserved"] == stats["defense"]["spirit"] == 100
    note = stats["choice_notes"][0]
    assert "Target: Cadigan's Forge" in note and "Leylines" in note and "none of them is counted" in note and note in stats["warnings"]
    assert note not in quest_rewards.build_warnings(stats)
    assert pob.call("clone_build", source_build_id=bid)["stats"]["choice_notes"] == [note]
    # The chosen skill has no base Reservation.
    for option in (1, 2):
        picked = pob.call("modify_passives", build_id=bid, alloc_ids=[], dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices={FORGE: option})["stats"]
        assert picked["defense"]["spirit_unreserved"] == 100 and "choice_notes" not in picked


def test_an_open_choice_is_settled_by_the_skill_the_file_holds(pob: PoB2Client) -> None:
    for who in (("Shadow", "Infiltrator", FORGE), ("Ranger", "Pathfinder", BREW)):
        assert "choice_notes" not in _open_choice(pob, *who, keep_skill=True)["stats"]
        assert _open_choice(pob, *who, keep_skill=False)["stats"]["choice_notes"]


def test_a_gem_keeps_its_reservation_next_to_the_forge(pob: PoB2Client) -> None:
    bid = _open_choice(pob, "Shadow", "Infiltrator", FORGE, keep_skill=False)["build_id"]
    stats = pob.call("set_skill_group", build_id=bid, label="Wind Dancer", gems=[{"name": "Wind Dancer", "level": 20}])["stats"]
    assert stats["defense"]["spirit_unreserved"] == 70


def test_drafted_stages_have_no_point_error() -> None:
    """The rewards are saved among the passives a character paid for, so every full endgame tree looked overspent."""
    built = None
    for level, rewards in ((45, 6), (88, 9)):
        draft = server.draft_stage("Boneshatter", level, class_name="Warrior", ascendancy="Titan", price="cheap", from_build_id=built)
        built, stage = draft["build_id"], draft["guide_stage"]
        xml = server.get_pob_client().call("get_session_xml", build_id=built)["xml"]

        def problems(pob_code: str) -> list[tuple[str, str]]:
            made = ProgressionStageSpec(stage_id="s", label="s", stage_type=stage["stage_type"], level_range=f"Lv {level}", pob_code=pob_code)
            found = validate_progression(BuildGuideSpec(slug="t", title="t", base_class="Warrior", ascendancy="Titan", stages=[made]))
            return [(f["severity"], f["code"]) for f in found if f["code"].startswith("passive_point")]

        saved = {int(n) for n in re.search(r'<Spec [^>]*nodes="([^"]*)"', xml)[1].split(",")}
        assert len(saved & quest_rewards.TREE_NODES) == rewards and not [p for p in problems(encode_pob_code(xml)) if p[0] == "error"]
        # A tree that really spends more than the level gives is still refused.
        with server._conn() as conn:
            more = [r[0] for r in conn.execute("SELECT id FROM passives WHERE node_type = 'Normal' AND ascendancy = '' ORDER BY id LIMIT 200") if r[0] not in saved]
        over = xml.replace('nodes="', f'nodes="{",".join(map(str, more[:60]))},', 1)
        assert ("error", "passive_point_budget") in problems(encode_pob_code(over))
