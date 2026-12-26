"""PoB2 has "in Demon Form" switched on for every character. It counts only for one who has the form and uses it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from poe2_mcp import feel_audit
from poe2_mcp.pob_client import PoB2Client

BOW = "Rarity: Rare\nTest Bow\nRecurve Bow\nAdds 10 to 20 Physical Damage"
PAYS_LIFE = {"name": "Lifetap"}  # turns the mana cost into a Life cost


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    c = PoB2Client()
    yield c
    c.close()


def _stats(pob: PoB2Client, *skills: list[dict[str, Any]], config: dict[str, Any] | None = None, bow: bool = False) -> dict[str, Any]:
    """An Infernalist whose first skill is the main one, and what the feel audit makes of the Life it costs."""
    bid = pob.call("create_build", class_name="Witch", ascendancy="Infernalist", level=80, config=config or {}, name="t")["build_id"]
    try:
        if bow:
            pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=BOW)
        for i, gems in enumerate(skills, 1):
            pob.call("set_skill_group", build_id=bid, group_index=i, gems=gems, set_as_main=i == 1)
        return dict(pob.call("get_stats", build_id=bid)["stats"])
    finally:
        pob.call("delete_session", build_id=bid)


def _sustained(stats: dict[str, Any]) -> float:
    metric, dps = feel_audit.select_dps_metric(stats["offense"])
    assert dps > 0 and float(stats["offense"]["life_cost"]) > 0
    return float(feel_audit.sustained_dps_estimate(stats["offense"], stats["defense"], dps, metric, 80)["sustained_dps"]) / dps


FIREBALL, FORM = [{"name": "Fireball", "level": 18}, PAYS_LIFE], [{"name": "Demon Form", "level": 18}]


def test_a_character_without_the_form_pays_life_for_every_use(pob: PoB2Client) -> None:
    stats = _stats(pob, FIREBALL)
    assert not stats["defense"].get("in_timed_form")
    assert _sustained(stats) < 0.5  # no regeneration or leech to speak of


def test_a_spell_used_in_the_form_is_not_stopped_by_its_life_cost(pob: PoB2Client) -> None:
    stats = _stats(pob, FIREBALL, FORM)
    assert stats["defense"]["in_timed_form"] is True and _sustained(stats) == pytest.approx(1, abs=0.001)


def test_the_form_switched_off_or_ended_by_an_attack_does_not_count(pob: PoB2Client) -> None:
    assert not _stats(pob, FIREBALL, FORM, config={"inDemonForm": False})["defense"].get("in_timed_form")
    # "Revert to human form if you ... use a Skill that isn't a Spell."
    shot = _stats(pob, [{"name": "Lightning Arrow", "level": 18}, PAYS_LIFE], FORM, bow=True)
    assert not shot["defense"].get("in_timed_form") and _sustained(shot) < 0.5


def test_life_costs_are_paid_from_half_the_pool_and_half_the_worn_flask(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Witch", level=80, name="t")["build_id"]
    try:
        bare = pob.call("set_skill_group", build_id=bid, group_index=1, gems=FIREBALL, set_as_main=True)["stats"]
        assert bare["defense"]["life_to_spend_per_s"] == pytest.approx(bare["defense"]["life_unreserved"] / 120)
        flask = "Rarity: Magic\nUltimate Life Flask\nUltimate Life Flask"
        worn = pob.call("equip_item", build_id=bid, slot_name="Flask 1", raw_text=flask)["stats"]
        uses = 60 / 120 * (75 // 10) * 920  # the plain flask: 75 charges, 10 a use, 920 Life
        assert worn["defense"]["life_to_spend_per_s"] - bare["defense"]["life_to_spend_per_s"] == pytest.approx(uses / 60, rel=0.02)
        assert 0 < _sustained(bare) < _sustained(worn)
        free = pob.call("set_skill_group", build_id=bid, group_index=1, gems=FIREBALL[:1], set_as_main=True)["stats"]
        assert free["defense"].get("life_to_spend_per_s") is None  # nothing to pay with Life
    finally:
        pob.call("delete_session", build_id=bid)
