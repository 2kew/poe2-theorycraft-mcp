"""The campaign's rewards are passive tree nodes in PoB2 0.28. Builds, saves and the old config names must agree on them."""

from __future__ import annotations

import re
from typing import Any, Iterator

import pytest

from poe2_mcp import quest_rewards
from poe2_mcp.pob_client import PoB2Client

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
        assert "saved without the campaign quest rewards, although it names some" in note
        assert not pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"]
    # Even when some fixed rewards are named: PoB2 0.28 keeps old inputs and ignores them.
    _, stats, note = _import(pob, _export(pob, 80, _off(KING), Spirit=0))
    assert _spirit(stats) == 0 and "although it names some" not in note and "saved without" in note


def test_the_saved_spirit_shows_that_every_fixed_reward_was_counted(pob: PoB2Client) -> None:
    bid, stats, note = _import(pob, _export(pob, 80, PICK, Spirit=100))
    assert _spirit(stats) == 100 and "count every fixed one" in note and "Left out" not in note
    assert pob.call("audit_unparsed_mods", build_id=bid)["quest_rewards_on"][VENOM]
    # Older PoB2 counted them at any level. A level 28 character has none from Act 3's end or later.
    _, stats, note = _import(pob, _export(pob, 28, PICK, Spirit=100))
    assert _spirit(stats) == 30 and "Left out, because a level 28 character cannot have them yet" in note and "Kriar Village (Lythara)" in note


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
    xml = _export(pob, 80, _off(KING)).replace("<PathOfBuilding2>", "<!-- tc-quest-note Buy this quest reward -->\n<PathOfBuilding2>", 1)
    assert "Buy this" in xml and not _import(pob, xml)[2]
