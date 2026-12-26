"""An ordinary support may sit in several skills (patch 0.3.0); a lineage support only as often as the character may carry it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from poe2_mcp import db, optimizer, server, support_review
from poe2_mcp.pob_client import PoB2Client

HELMET = """Rarity: Rare
Test Crown
Grand Visage
You can Socket an additional copy of each Lineage Support Gem, in different Skills"""
RING = """Rarity: Rare
Test Band
Iron Ring
+80 to Intelligence"""
LINEAGE = "Uhtred's Exodus"


@pytest.fixture(scope="module")
def conn() -> Iterator[Any]:
    c = db.connect_db()
    yield c
    c.close()


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    c = PoB2Client()
    yield c
    c.close()


@pytest.fixture()
def lich(pob: PoB2Client) -> Iterator[Any]:
    ids: list[str] = []

    def make(first: list[str], second: list[str], helmet: str | None = None) -> str:
        bid = pob.call("create_build", class_name="Witch", ascendancy="Lich", level=70, name="t")["build_id"]
        ids.append(bid)
        pob.call("equip_item", build_id=bid, slot_name="Ring 1", raw_text=RING)
        if helmet:
            pob.call("equip_item", build_id=bid, slot_name="Helmet", raw_text=helmet)
        for i, (skill, supports) in enumerate((("Contagion", first), ("Essence Drain", second)), 1):
            pob.call("set_skill_group", build_id=bid, group_index=i, gems=[{"name": skill, "level": 12}, *({"name": s} for s in supports)], set_as_main=i == 2)
        return str(bid)

    yield make
    for bid in ids:
        pob.call("delete_session", build_id=bid)


def _offered(pob: PoB2Client, conn: Any, bid: str, **kw: Any) -> dict[str, dict[str, Any]]:
    found = optimizer.optimize_supports(pob, conn, bid, group_index=2, top_n=500, full_dps=False, **kw)
    return {r["name"]: r for r in found["top_supports"]}


def test_a_support_of_another_skill_is_offered_with_the_attributes_its_copy_costs(pob: PoB2Client, conn: Any, lich: Any) -> None:
    alone, shared = lich([], []), lich(["Extraction", "Controlled Destruction"], [])
    rows = _offered(pob, conn, shared)
    assert {"Extraction", "Controlled Destruction"} <= set(rows)
    # The gain is that of the same support without the other copy.
    assert rows["Extraction"]["delta_combined_dps"] == pytest.approx(_offered(pob, conn, alone)["Extraction"]["delta_combined_dps"])

    before = pob.call("get_stats", build_id=shared)["stats"]
    assert not any(support_review.shortfall(before).values())
    # Raise what the gems need by filling both skills until a further copy no longer fits the attributes.
    full = lich(["Extraction", "Controlled Destruction", "Deliberation", "Concentrated Area"], ["Extraction", "Controlled Destruction", "Deliberation"])
    base = pob.call("get_stats", build_id=full)["stats"]
    offered = _offered(pob, conn, full)
    some = [*[n for n, r in offered.items() if r.get("needs")][:4], *[n for n, r in offered.items() if not r.get("needs")][:4]]
    assert len(some) == 8
    for name, row in ((n, offered[n]) for n in some):
        gems = [{k: g[k] for k in ("name", "level")} for g in base["skills"][1]["gems"]]
        copy = pob.call("clone_build", source_build_id=full)["build_id"]
        after = pob.call("set_skill_group", build_id=copy, group_index=2, gems=[*gems, {"name": name}], set_as_main=True)["stats"]
        pob.call("delete_session", build_id=copy)
        assert row.get("needs", {}) == support_review.check_change(base, after, group_index=2, added=name)["needs"], name


def test_a_filled_link_says_which_attributes_it_needs(pob: PoB2Client, conn: Any, lich: Any) -> None:
    supports = ["Extraction", "Controlled Destruction", "Deliberation", "Concentrated Area", "Magnified Area I"]
    bid = lich(supports, [])
    # A third skill with the same five: each copy counts, so the Witch's own attributes run out.
    pob.call("set_skill_group", build_id=bid, group_index=3, gems=[{"name": "Bone Cage", "level": 9}, *({"name": s} for s in supports)], set_as_main=False)
    found = optimizer.optimize_supports(pob, conn, bid, group_index=2, fill_slots=5, full_dps=False)
    link = [r["name"] for r in found["recommended_added_links"]]
    assert set(link) & set(supports)
    stats = pob.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Essence Drain", "level": 12}, *({"name": n} for n in link)], set_as_main=True)["stats"]
    short = {a: v for a, v in support_review.shortfall(stats).items() if v}
    said = [w for w in found["warnings"] if w.startswith("With this link the gems need")]
    assert said and short
    for a in short:
        assert f"{stats['attributes'][f'req_{a}']:.0f} {support_review._ATTRIBUTES[a]} (you have {stats['attributes'][a]:.0f})" in said[0]


def test_a_lineage_support_worn_elsewhere_is_offered_again_only_with_the_item_for_it(pob: PoB2Client, conn: Any, lich: Any) -> None:
    assert LINEAGE in _offered(pob, conn, lich(["Extraction"], []))
    assert LINEAGE not in _offered(pob, conn, lich([LINEAGE], []))
    bid = lich([LINEAGE], [], HELMET)
    assert pob.call("get_stats", build_id=bid)["stats"]["character"]["lineage_copies"] == 2
    assert LINEAGE in _offered(pob, conn, bid)
    pob.call("set_skill_group", build_id=bid, group_index=3, gems=[{"name": "Bone Cage", "level": 9}, {"name": LINEAGE}], set_as_main=False)
    assert LINEAGE not in _offered(pob, conn, bid)


def test_a_lineage_support_worn_too_often_is_a_problem_and_an_ordinary_one_is_not(pob: PoB2Client, lich: Any) -> None:
    def warned(stats: dict[str, Any]) -> list[str]:
        return [w for w in stats["warnings"] if "lineage support" in w]

    ordinary = pob.call("get_stats", build_id=lich(["Extraction"], ["Extraction"]))["stats"]
    assert not warned(ordinary)
    bid = lich([LINEAGE], [])
    before = pob.call("get_stats", build_id=bid)["stats"]
    after = pob.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Essence Drain", "level": 12}, {"name": LINEAGE}], set_as_main=True)["stats"]
    assert not warned(before) and "socketed 2 times, but this character can use only 1" in warned(after)[0]
    assert any("lineage support" in p for p in support_review.check_change(before, after, group_index=2, added=LINEAGE)["problems"])
    assert not warned(pob.call("get_stats", build_id=lich([LINEAGE], [LINEAGE], HELMET))["stats"])


def test_the_tool_teaches_the_rule_and_has_no_switch_for_it() -> None:
    assert "enforce_unique_supports" not in server.optimize_supports.__code__.co_varnames
    assert "the same support may sit in several skills" in server.optimize_supports.__doc__
