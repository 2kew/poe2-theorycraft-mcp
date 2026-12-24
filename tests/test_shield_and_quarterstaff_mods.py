"""PoB2 0.28.1's table of rollable modifiers lost the ordinary ones of quarterstaves and shields (`_tc_load_query_mods` adds them)."""

from __future__ import annotations

from typing import Iterator

import pytest

from poe2_mcp.pob_client import PoB2Client

LIFE, FIRE, CHAOS = "explicit.stat_3299347043", "explicit.stat_3372524247", "explicit.stat_2923486259"
PHYSICAL, SPEED = "explicit.stat_1509134228", "explicit.stat_210067635"


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    yield client
    client.close()


def _item(pob: PoB2Client, slot: str, base: str) -> dict:
    bid = pob.call("create_build", class_name="Monk", level=88)["build_id"]
    pob.call("equip_item", build_id=bid, slot_name=slot, raw_text=f"Rarity: Rare\nTest\n{base}")
    if slot == "Weapon 1":
        pob.call("set_skill_group", build_id=bid, gems=[{"name": "Ice Strike", "level": 18}], set_as_main=True)
    return next(i for i in pob.call("trade_weights", build_id=bid)["items"] if i["key"] == slot)


def test_a_quarterstaff_can_roll_damage(pob: PoB2Client) -> None:
    item = _item(pob, "Weapon 1", "Long Quarterstaff")
    assert item["category"] == "weapon.warstaff"
    assert {PHYSICAL, SPEED} <= set(item["rollable"])
    assert PHYSICAL in {w["id"] for w in item["weights"]}


@pytest.mark.parametrize(("base", "category"), [
    ("Desert Buckler", "armour.buckler"), ("Golden Targe", "armour.targe"),
    ("Blacksteel Crest Shield", "armour.crestshield"), ("Tawhoan Tower Shield", "armour.towershield"),
])  # fmt: skip
def test_every_shield_can_roll_life_and_resistances(pob: PoB2Client, base: str, category: str) -> None:
    item = _item(pob, "Weapon 2", base)
    assert item["category"] == category
    assert {LIFE, FIRE, CHAOS} <= set(item["rollable"])
