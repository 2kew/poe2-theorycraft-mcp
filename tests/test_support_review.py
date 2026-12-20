"""Mana-starved support advice and the supports that break a Shock or charge loop (fresh-player trials, e19c)."""

from __future__ import annotations

import sqlite3
from typing import Any, Iterator

import pytest

from poe2_mcp import optimizer, support_review, upgrades
from poe2_mcp.config import DB_PATH
from poe2_mcp.pob_client import PoB2Client

BOW = """Rarity: Rare
Test Bow
Recurve Bow
Adds 10 to 20 Physical Damage"""
LEVEL_16_LINK = ["Lightning Arrow", "Lightning Attunement", "Elemental Armament I", "Mana Leech"]


@pytest.fixture(scope="module")
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    c = PoB2Client()
    yield c
    c.close()


@pytest.fixture()
def builds(pob: PoB2Client) -> Iterator[list[str]]:
    ids: list[str] = []
    yield ids
    for bid in ids:
        pob.call("delete_session", build_id=bid)


def _bow_16(pob: PoB2Client, builds: list[str], *, strength: int = 3) -> tuple[str, dict[str, Any]]:
    bid = pob.call("create_build", class_name="Ranger", level=16)["build_id"]
    builds.append(bid)
    pob.call("equip_item", build_id=bid, raw_text=BOW, slot_name="Weapon 1")
    # The bow needs 41 Dex. Keeping Elemental Armament I alongside Efficiency I needs 10 Str.
    ring = f"Rarity: Rare\nTest Band\nIron Ring\n+26 to Dexterity\n+{strength} to Strength"
    pob.call("equip_item", build_id=bid, raw_text=ring, slot_name="Ring 1")
    gems = [{"name": LEVEL_16_LINK[0], "level": 7}, *({"name": n} for n in LEVEL_16_LINK[1:])]
    stats = pob.call("set_skill_group", build_id=bid, group_index=1, gems=gems, set_as_main=True)["stats"]
    return bid, stats


def _ranked(conn: sqlite3.Connection, skill: str, **kw: Any) -> tuple[list[str], dict[str, str]]:
    left: dict[str, str] = {}
    names, _ = optimizer._rank_compatible_supports(conn, [skill], set(), set(), True, None, conflict_excluded=left, **kw)
    return names, left


# --- No live build needed ------------------------------------------------------


def test_socket_count_never_exceeds_what_the_skill_has_early() -> None:
    assert support_review.support_sockets(16, 2) == 2
    assert support_review.support_sockets(16, 3) == 3  # what the player already socketed is real
    assert support_review.support_sockets(40, 2) == 3
    assert support_review.support_sockets(90, 2) == 5


def test_time_to_empty_and_fight_damage() -> None:
    stats = {
        "offense": {"mana_cost": 14, "speed": 1.0, "combined_dps": 100},
        "defense": {"mana_regen": 4, "mana_leech_rate": 0, "mana_unreserved": 100},
    }
    m = support_review._metrics(stats, 30)
    assert m["seconds_to_empty"] == 10.0 and m["sustained_dps"] == pytest.approx(100 * 4 / 14, abs=0.1)
    assert m["dps"] > m["fight_dps"] > m["sustained_dps"] and support_review._starved(m)
    stats["offense"]["mana_cost"] = 3
    assert support_review._metrics(stats, 30)["seconds_to_empty"] is None


def test_falling_thunder_keeps_its_shock_and_its_charges(conn: sqlite3.Connection) -> None:
    names, left = _ranked(conn, "Falling Thunder")
    assert {"Elemental Focus", "Elemental Confluence", "Charge Inhibitor"} <= set(left)
    assert not {"Elemental Focus", "Charge Inhibitor"} & set(names)
    assert "projectiles" in left["Charge Inhibitor"] and "Shock" in left["Elemental Focus"]
    # Told that another skill Shocks, Elemental Focus is fine again; the charge spending is still protected.
    names, left = _ranked(conn, "Falling Thunder", shock_source=False)
    assert "Elemental Focus" in names and "Charge Inhibitor" in left
    # The draft's own filter uses the same rule.
    assert "Elemental Focus" not in optimizer._filter_compatible_supports(conn, ["Falling Thunder"], set(), set(), True, None)


def test_no_blanket_restrictions_on_other_skills(conn: sqlite3.Connection) -> None:
    for skill in ("Lightning Arrow", "Siphoning Strike"):
        names, left = _ranked(conn, skill)
        assert "Elemental Focus" in names and "Elemental Focus" not in left, skill
    # Siphoning Strike gains Power Charges, it does not spend them.
    assert "Charge Inhibitor" not in _ranked(conn, "Siphoning Strike")[1]


# --- Live PoB2 -----------------------------------------------------------------


def test_shock_consumer_in_the_build_protects_the_lightning_skill(pob: PoB2Client, conn: sqlite3.Connection, builds: list[str]) -> None:
    bid = pob.call("create_build", class_name="Monk", level=45)["build_id"]
    builds.append(bid)
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Lightning Arrow"}], set_as_main=True)
    assert "Elemental Focus" not in optimizer._support_conflicts(pob, conn, bid, ["Lightning Arrow"], ["Elemental Focus"])
    pob.call("set_skill_group", build_id=bid, group_index=2, gems=[{"name": "Siphoning Strike"}], set_as_main=False)
    found = optimizer._support_conflicts(pob, conn, bid, ["Lightning Arrow"], ["Elemental Focus"])
    assert "Siphoning Strike" in found["Elemental Focus"]
    assert not optimizer._support_conflicts(pob, conn, bid, ["Lightning Arrow"], ["Elemental Focus"], shock_source=False)
    # Siphoning Strike never Shocks, so stopping its ailments costs the loop nothing.
    assert "Elemental Focus" not in optimizer._support_conflicts(pob, conn, bid, ["Siphoning Strike"], ["Elemental Focus"])


def test_existing_falling_thunder_setup_is_flagged(pob: PoB2Client, conn: sqlite3.Connection, builds: list[str]) -> None:
    bid = pob.call("create_build", class_name="Monk", level=45)["build_id"]
    builds.append(bid)
    gems = [{"name": n} for n in ("Falling Thunder", "Elemental Focus", "Charge Inhibitor")]
    stats = pob.call("set_skill_group", build_id=bid, group_index=1, gems=gems, set_as_main=True)["stats"]
    found = support_review.review_supports(pob, conn, bid, stats)
    flagged = {p["support"]: p for p in found["setup_problems"]}
    assert {"Elemental Focus", "Charge Inhibitor"} <= set(flagged)
    assert flagged["Elemental Focus"]["gem_index"] == 2 and flagged["Charge Inhibitor"]["gem_index"] == 3
    fixes = " ".join(f["fix"] for f in upgrades.fix_first(pob, conn, bid))
    assert "Elemental Focus stops Shock" in fixes and "Charge Inhibitor stops Falling Thunder" in fixes


def test_level_16_bow_cannot_keep_both_strength_supports_when_short(pob: PoB2Client, conn: sqlite3.Connection, builds: list[str]) -> None:
    bid, stats = _bow_16(pob, builds, strength=2)
    assert stats["attributes"]["str"] == 9 and not stats["warnings"]
    found = support_review.review_supports(pob, conn, bid, stats)
    blocked = next(r for r in found["needs_prerequisite"] if r["remove"] == "Mana Leech" and r["add"] == "Efficiency I")
    assert blocked["needs"]["Strength"] == {"have": 9, "need": 10}
    assert (found["best_swap"]["remove"], found["best_swap"]["add"]) != ("Mana Leech", "Efficiency I")


def test_level_16_bow_swaps_mana_leech_for_efficiency(pob: PoB2Client, conn: sqlite3.Connection, builds: list[str]) -> None:
    bid, stats = _bow_16(pob, builds)
    found = support_review.review_supports(pob, conn, bid, stats)
    assert found["starved"] and found["superior"] and found["enemy"] == "Boss"
    best, cur = found["best_swap"], found["current"]
    assert (best["remove"], best["add"], best["remove_gem_index"]) == ("Mana Leech", "Efficiency I", 4)
    assert best["dps"] == pytest.approx(cur["dps"], rel=0.01)
    assert best["mana_per_use"] < cur["mana_per_use"] and best["seconds_to_empty"] > cur["seconds_to_empty"]
    assert best["fight_dps"] > cur["fight_dps"]
    updated = found["set_skill_setup"]["gems"]
    assert [g["name"] for g in updated] == ["Lightning Arrow", "Lightning Attunement", "Elemental Armament I", "Efficiency I"]
    assert updated[0]["level"] == stats["skills"][0]["gems"][0]["level"]
    assert "replace Mana Leech (gem 4) with Efficiency I" in found["fix"]
    # The review worked on a clone: the build keeps its supports and its enemy setting.
    after = pob.call("get_stats", build_id=bid)["stats"]
    assert [g["name"] for g in after["skills"][0]["gems"]] == LEVEL_16_LINK
    assert after["offense"]["enemy"] == stats["offense"]["enemy"]


def test_level_16_find_upgrades_gives_the_swap_and_no_invented_socket(pob: PoB2Client, conn: sqlite3.Connection, builds: list[str]) -> None:
    bid, _ = _bow_16(pob, builds)
    found = upgrades.find_upgrades(pob, conn, bid, areas=("supports",))
    changes = [u["change"] for u in found["upgrades"]]
    assert "Lightning Arrow: swap Mana Leech for Efficiency I" in changes
    assert not any(" add " in f" {c} " for c in changes)
    assert not any(r.get("uses_free_socket") for r in found["other_supports"])
    assert any("replace Mana Leech (gem 4) with Efficiency I" in f["why"] for f in found["fix_first"])
    assert found["support_review"]["best_swap"]["add"] == "Efficiency I"
    # The optimizer measures a full early link as swaps.
    sup = optimizer.optimize_supports(pob, conn, bid, top_n=3, max_candidates=20, support_sockets=support_review.support_sockets(16, 3))
    assert sup["open_support_sockets"] == 0 and all(r.get("replaces") for r in sup["top_supports"])


def test_mana_candidates_leave_out_supports_counted_at_an_unlimited_best_case(conn: sqlite3.Connection) -> None:
    from poe2_mcp.usage_limits import load_conditional_supports

    conditional = set(load_conditional_supports(conn))
    names = support_review._candidates(conn, ["Lightning Arrow"], set(), None, None)
    assert names and not {n.lower() for n in names} & conditional
    assert "charged shots i" in conditional and "Charged Shots I" not in names
