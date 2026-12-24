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


def test_a_build_saved_before_the_nodes_existed_keeps_its_rewards(pob: PoB2Client) -> None:
    bid = _new(pob)["build_id"]
    xml = pob.call("get_session_xml", build_id=bid)["xml"]
    nodes = {str(r["node"]) for r in quest_rewards.REWARDS if r["node"]}

    def without(match: re.Match[str]) -> str:
        return 'nodes="' + ",".join(n for n in match.group(1).split(",") if n not in nodes) + '"'

    bare = re.sub(r'<Input [^>]*name="quest[^>]*/>\s*', "", re.sub(r'nodes="([\d,]*)"', without, xml))
    assert bare != xml
    # Older PoB2 saved nothing when every fixed reward was on.
    loaded = pob.call("import_build", code_or_xml=bare)["stats"]
    assert _spirit(loaded) == 100 and any("quest rewards" in w for w in loaded["warnings"])
    # It saved the ones that were off.
    told = bare.replace("</ConfigSet>", f'<Input name="{KING}" boolean="false"/></ConfigSet>', 1)
    assert told != bare
    loaded = pob.call("import_build", code_or_xml=told)["stats"]
    assert _spirit(loaded) == 70 and not any("quest rewards" in w for w in loaded["warnings"])
    # Seven Pillars has no node, so its reward becomes a modifier.
    pillars = bare.replace("</ConfigSet>", '<Input name="questInterlude 2QimahSeven Pillars" string="+5 to all Attributes"/></ConfigSet>', 1)
    after = pob.call("import_build", code_or_xml=pillars)
    assert after["stats"]["attributes"]["str"] == pytest.approx(loaded["attributes"]["str"] + 5)
