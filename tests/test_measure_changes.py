"""Changes measured in one call give what PoB2 shows after making the same changes for real, and never touch the build."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from poe2_mcp import db
from poe2_mcp.pob_client import PoB2Client

HELMET = "Rarity: RARE\nTest\nIron Crown\nItem Level: 80\nImplicits: 0\n+90 to maximum Life\n+30% to Fire Resistance"
MAUL = "Rarity: RARE\nTest\nMassive Greathammer\nItem Level: 80\nImplicits: 0\n150% increased Physical Damage\nAdds 20 to 40 Physical Damage"
AXE = "Rarity: RARE\nTest\nDull Hatchet\nItem Level: 80\nImplicits: 0\nAdds 40 to 80 Physical Damage"
SHIELD = "Rarity: RARE\nTest\nSplintered Tower Shield\nItem Level: 80\nImplicits: 0\n+60 to maximum Life"
RING = "Rarity: RARE\nTest\nRuby Ring\nItem Level: 80\nImplicits: 0\nAdds 10 to 20 Physical Damage to Attacks"
AMULET = "Rarity: RARE\nTest\nStellar Amulet\nItem Level: 80\nImplicits: 0\n+200 to Strength\n+600 to maximum Mana\n400% increased Mana Regeneration Rate\n200 Life Regeneration per second"
JEWEL = "Rarity: RARE\nTest\nRuby\nItem Level: 80\nImplicits: 0\n12% increased Physical Damage\n8% increased maximum Life"


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    yield client
    client.close()


@pytest.fixture(scope="module")
def warrior(pob: PoB2Client) -> dict[str, Any]:
    """A level 85 Titan with a maul, a jewel socket, two skills and a persistent buff."""
    bid = pob.call("create_build", class_name="Warrior", ascendancy="Titan", level=85, name="warrior")["build_id"]
    with db.connect_db() as conn:
        sockets = [r[0] for r in conn.execute("SELECT id FROM passives WHERE is_jewel_socket = 1 AND ascendancy = '' ORDER BY id")]
        near = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT id, neighbors_json FROM passives")}
        kind = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT id, node_type, ascendancy FROM passives")}
        choice = {r[0] for r in conn.execute("SELECT id FROM passives WHERE is_attribute_choice = 1")}
    assert sockets
    start = set(pob.call("get_stats", build_id=bid)["stats"]["character"]["allocated_node_ids"])
    socket = _nearest(start, set(sockets), near, kind)
    pob.call("modify_passives", build_id=bid, alloc_ids=[socket])
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=MAUL)
    pob.call("equip_item", build_id=bid, slot_name="Helmet", raw_text=HELMET)
    pob.call("equip_item", build_id=bid, slot_name="Ring 1", raw_text=RING)
    pob.call("equip_item", build_id=bid, slot_name="Amulet", raw_text=AMULET)
    pob.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
             gems=[{"name": "Earthquake", "level": 9}, {"name": "Brutality I", "level": 1}, {"name": "Heft", "level": 1}])  # fmt: skip
    stats = pob.call("set_skill_group", build_id=bid, group_index=None, gems=[{"name": "Boneshatter", "level": 9}])["stats"]
    taken = set(stats["character"]["allocated_node_ids"])

    def ordinary(node: int) -> bool:
        return node != socket and kind.get(node, ("",))[0] in ("Normal", "Notable") and not kind[node][1] and node not in choice

    # Two passives that end a branch: one is taken now, to be swapped for the other.
    ends = [m for n in sorted(taken) for m in near.get(n, []) if m not in taken and ordinary(m)]
    leaf, fresh = ends[0], next(m for m in ends[1:] if m not in near[ends[0]] and m != ends[0])
    pob.call("modify_passives", build_id=bid, alloc_ids=[leaf])
    travel = next(n for n in sorted(taken) if n in choice)
    return {"id": bid, "socket": f"Jewel {socket}", "leaf": leaf, "fresh": fresh, "travel": travel}


def _nearest(start: set[int], wanted: set[int], near: dict[int, list[int]], kind: dict[int, Any]) -> int:
    queue, seen = list(start), set(start)
    while queue:
        node = queue.pop(0)
        if node in wanted:
            return node
        for other in near.get(node, []):
            if other not in seen and other in kind and not kind[other][1]:
                seen.add(other)
                queue.append(other)
    raise AssertionError("no socket in reach")


def _saved(pob: PoB2Client, build_id: str) -> str:
    """The build as a file, without an empty setting of a tree search window that appears once a build was loaded again."""
    return pob.call("export_build", build_id=build_id)["xml"].replace(' socketFilterDistance="0"', "")


def _from_stats(stats: dict[str, Any]) -> dict[str, Any]:
    o, d, a = stats["offense"], stats["defense"], stats["attributes"]
    return {
        "combined_dps": o["combined_dps"], "cast_rate": o["cast_rate"], "hit_speed": o["hit_speed"], "main_skill_name": o["main_skill_name"],
        "main_skill_stat_set_index": o["main_skill_stat_set_index"], "phys_max_hit": d["phys_max_hit"], "total_ehp": d["total_ehp"],
        "fire_hit": d["fire_max_hit"], "chaos_hit": d["chaos_max_hit"], "fire": d["fire_res"], "chaos": d["chaos_res"], "life": d["life"],
        "energy_shield": d["energy_shield"], "spirit": d["spirit_unreserved"],
        "unmet": {k: a["req_" + k.lower()] - a[k.lower()] for k in ("Str", "Dex", "Int") if a["req_" + k.lower()] > a[k.lower()]},
    }  # fmt: skip


def _from_row(row: dict[str, Any]) -> dict[str, Any]:
    out = {k: row[k] for k in ("combined_dps", "cast_rate", "hit_speed", "main_skill_name", "main_skill_stat_set_index", "phys_max_hit", "total_ehp",
                               "life", "energy_shield", "spirit")}  # fmt: skip
    return {**out, "fire_hit": row["hits"].get("Fire"), "chaos_hit": row["hits"].get("Chaos"), "fire": row["resists"]["Fire"],
            "chaos": row["resists"]["Chaos"], "unmet": row["unmet"] or {}}  # fmt: skip


def _same(measured: dict[str, Any], real: dict[str, Any]) -> None:
    for key, value in real.items():
        assert measured[key] == (pytest.approx(value, rel=1e-6) if isinstance(value, (int, float, dict)) else value), key


def _changes(w: dict[str, Any]) -> dict[str, dict[str, Any]]:
    tree = {"nodes": [w["fresh"]], "drop": [w["leaf"]]}
    return {
        "item": {"slot": "Helmet", "empty": True},
        "item text": {"slot": "Helmet", "keep": [1], "add": ["+20% to Chaos Resistance"]},
        "jewel": {"items": [{"slot": w["socket"], "raw": JEWEL}]},
        "tree swap": tree,
        "attribute of a travel passive": {"attributes": {str(w["travel"]): "int"}},
        "gem swap": {"groups": [{"index": 1, "without": ["Heft"], "add": [{"name": "Concentrated Area", "level": 1}]}]},
        "new skill": {"groups": [{"gems": [{"name": "Vulnerability", "level": 15}]}]},
        "other main skill": {"groups": [{"index": 2, "main": True}]},
        "weapon to shield": {"items": [{"slot": "Weapon 1", "raw": AXE}, {"slot": "Weapon 2", "raw": SHIELD}]},
        "config": {"config": {"conditionEnemyShocked": True, "enemyLevel": 70}},
        "everything": {
            "items": [{"slot": "Ring 1", "empty": True}, {"slot": "Ring 2", "raw": RING}, {"slot": w["socket"], "raw": JEWEL}], **tree,
            "attributes": {str(w["travel"]): "dex"},
            "groups": [{"index": 1, "without": ["Brutality I"], "add": [{"name": "Brutality II", "level": 1}]}, {"index": 2, "remove": True}],
            "config": {"conditionEnemyShocked": True},
        },
    }  # fmt: skip


def test_measured_changes_equal_the_same_changes_made_for_real(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    changes = _changes(warrior)
    before = pob.call("get_stats", build_id=warrior["id"])["stats"]
    xml = _saved(pob, warrior["id"])
    res = pob.call("measure_changes", build_id=warrior["id"], changes=list(changes.values()), row_errors=True)
    assert _saved(pob, warrior["id"]) == xml and pob.call("get_stats", build_id=warrior["id"])["stats"] == before
    _same(_from_row(res["baseline"]), _from_stats(before))
    assert res["baseline"]["dps"] > 0 and not res["baseline"]["unmet"]
    for (name, change), row in zip(changes.items(), res["results"], strict=True):
        assert not row.get("error"), (name, row)
        copy = pob.call("clone_build", source_build_id=warrior["id"])["build_id"]
        try:
            _same(_from_row(row), _from_stats(pob.call("apply_change", build_id=copy, change=change)["stats"]))
        finally:
            pob.call("delete_session", build_id=copy)
        if name != "config":
            assert _from_row(row) != _from_row(res["baseline"]), name  # the change really did something


def test_changes_that_cannot_be_made_say_why_and_leave_no_trace(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    bid = warrior["id"]
    xml = _saved(pob, bid)
    wrong = [
        {"slot": "Nose", "raw": RING},
        {"items": [{"slot": "Ring 2", "raw": RING}, {"slot": "Helmet", "raw": "Rarity: RARE\nTest\nNo Such Base\nImplicits: 0"}]},
        {"nodes": [999999999]},
        {"groups": [{"gems": [{"name": "No Such Gem"}]}]},
        {"groups": [{"index": 99, "remove": True}]},
        {"wat": 1},
    ]
    fine = {"slot": "Helmet", "empty": True}
    rows = pob.call("measure_changes", build_id=bid, changes=[*wrong, fine], row_errors=True)["results"]
    assert all(r.get("error") for r in rows[:-1]), rows[:-1]
    alone = pob.call("measure_changes", build_id=bid, changes=[fine], row_errors=True)["results"][0]
    _same(_from_row(rows[-1]), _from_row(alone))  # a failure does not colour the next row
    copy = pob.call("clone_build", source_build_id=bid)["build_id"]
    copy_xml = _saved(pob, copy)
    for change in wrong:
        with pytest.raises(RuntimeError):
            pob.call("apply_change", build_id=copy, change=change)
        assert _saved(pob, copy) == copy_xml
    pob.call("delete_session", build_id=copy)
    assert _saved(pob, bid) == xml


def _check(pob: PoB2Client, build_id: str, change: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """The measured row, after comparing it with the change made for real, and the copy that has it."""
    row = pob.call("measure_changes", build_id=build_id, changes=[change], row_errors=True)["results"][0]
    assert not row.get("error"), row
    copy = pob.call("clone_build", source_build_id=build_id)["build_id"]
    _same(_from_row(row), _from_stats(pob.call("apply_change", build_id=copy, change=change)["stats"]))
    return row, copy


@pytest.mark.parametrize(("passive", "skill", "main", "off"), [
    ("Giant's Blood", "Earthquake", "Massive Greathammer", "Massive Greathammer"),
    ("Giant's Blood", "Earthquake", "Massive Greathammer", "Splintered Tower Shield"),
    ("Arcane Archery", "Lightning Arrow", "Warmonger Bow", "Withered Wand"),
    ("Lord of the Wilds", "Boneshatter", "Talisman", "Sceptre"),
])  # fmt: skip
def test_an_off_hand_that_only_a_keystone_allows_is_measured(pob: PoB2Client, passive: str, skill: str, main: str, off: str) -> None:
    def item(base: str, *lines: str) -> str:
        return "\n".join(["Rarity: RARE", "Test", base, "Item Level: 80", "Implicits: 0", *lines])

    with db.connect_db() as conn:
        keystone = conn.execute("SELECT id FROM passives WHERE name = ?", (passive,)).fetchone()[0]
        main, off = (
            r[0] if (r := conn.execute("SELECT name FROM bases WHERE item_class = ? AND name NOT LIKE 'Runeforged %' ORDER BY req_level LIMIT 1", (b,)).fetchone()) else b
            for b in (main, off)
        )
    bid = pob.call("create_build", class_name="Warrior", ascendancy="Titan", level=92, name="off hand")["build_id"]
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=item(main, "Adds 20 to 40 Physical Damage"))
    pob.call("equip_item", build_id=bid, slot_name="Amulet", raw_text=item("Stellar Amulet", "+900 to all Attributes", "+600 to maximum Mana"))
    before = pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": skill, "level": 10}], set_as_main=True)["stats"]
    probe = pob.call("clone_build", source_build_id=bid)["build_id"]
    taken = pob.call("modify_passives", build_id=probe, alloc_ids=[keystone])["stats"]["character"]["allocated_node_ids"]
    path = sorted(set(taken) - set(before["character"]["allocated_node_ids"]))
    second = {"slot": "Weapon 2", "raw": item(off, "+60 to maximum Life")}
    ring = {"slot": "Ring 1", "raw": item("Ruby Ring", "+50 to maximum Life")}

    row, with_both = _check(pob, bid, {"nodes": path, "items": [second]})  # the keystone and the item together
    assert not row.get("unequipped")
    worn = pob.call("measure_changes", build_id=with_both, changes=[])["baseline"]
    row, copy = _check(pob, with_both, ring)  # any other change on a build that has both
    assert not row.get("unequipped") and row["life"] == pytest.approx(worn["life"] + (row["life"] - worn["life"])) and row["life"] > worn["life"]
    row, last = _check(pob, with_both, {"drop": [keystone]})  # and without the keystone the off hand has to go
    assert row["unequipped"] == ["Weapon 2"]
    refused = pob.call("measure_changes", build_id=bid, changes=[{"items": [second]}], row_errors=True)["results"][0]
    assert "cannot be worn" in refused["error"]
    for build in (bid, probe, with_both, copy, last):
        pob.call("delete_session", build_id=build)


def test_a_new_skill_does_not_hide_a_wrong_group_number(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    change = {"groups": [{"gems": [{"name": "Fireball", "level": 5}]}, {"index": 77, "enabled": False}]}
    row = pob.call("measure_changes", build_id=warrior["id"], changes=[change], row_errors=True)["results"][0]
    assert "no skill group 77" in row["error"]


def test_a_count_above_what_the_character_can_have_is_reported(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Witch", ascendancy="Infernalist", level=88, name="army")["build_id"]
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Raise Zombie", "level": 18}], set_as_main=True)
    pob.call("set_skill_group", build_id=bid, group_index=None, gems=[{"name": "Skeletal Warrior", "level": 10}])
    pob.call("set_skill_group", build_id=bid, group_index=None, gems=[{"name": "Fireball", "level": 10}])
    base, rows = (r := pob.call("measure_changes", build_id=bid, changes=[{"groups": [{"index": i, "count": 40}]} for i in (1, 2, 3)]))["baseline"], r["results"]
    pob.call("delete_session", build_id=bid)
    assert not base["too_many"]
    zombies, warriors, spell = rows
    assert 0 < zombies["too_many"]["Raise Zombie"] < 40 and spell["too_many"] == {"Fireball": 39}
    assert not warriors["too_many"] and warriors["spirit"] < 0  # these pay with Spirit


def test_counted_hits_are_added_by_weight(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    def base(**kw: Any) -> dict[str, Any]:
        return pob.call("measure_changes", build_id=warrior["id"], changes=[], **kw)["baseline"]

    first, second = base(parts=[[1, 1.0]]), base(parts=[[2, 1.0]])
    both = base(parts=[[1, 1.0], [2, 0.25]])
    assert first["dps"] > 0 and first["dps"] != second["dps"] and both["dps"] == pytest.approx(first["dps"] + 0.25 * second["dps"])
    assert [(p["stat_set"], p["weight"], p["main_skill_stat_set_index"]) for p in both["parts"]] == [(1, 1.0, 1), (2, 0.25, 2)]
    assert both["phys_max_hit"] == base()["phys_max_hit"] and base()["dps"] == first["dps"]


def test_the_fast_readings_agree_with_the_full_one(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    changes = [{"slot": "Ring 1", "empty": True}, {"config": {"conditionEnemyShocked": True}}]
    full = pob.call("measure_changes", build_id=warrior["id"], changes=changes)["results"]
    for kw in ({"full": False}, {"damage_only": True}):
        fast = pob.call("measure_changes", build_id=warrior["id"], changes=changes, **kw)["results"]
        assert [r["dps"] for r in fast] == pytest.approx([r["dps"] for r in full])


def test_immune_to_chaos_is_null_not_zero(pob: PoB2Client, warrior: dict[str, Any]) -> None:
    with db.connect_db() as conn:
        keystone = conn.execute("SELECT id FROM passives WHERE name = 'Chaos Inoculation'").fetchone()[0]
    copy = pob.call("clone_build", source_build_id=warrior["id"])["build_id"]
    pob.call("modify_passives", build_id=copy, alloc_ids=[keystone])
    row = pob.call("measure_changes", build_id=copy, changes=[])["baseline"]
    pob.call("delete_session", build_id=copy)
    assert row["hits"].get("Chaos") is None and row["hits"]["Fire"] > 0 and row["life"] == 1


@pytest.mark.parametrize(("level", "spirit"), [(12, 30), (45, 60), (90, 100)])
def test_a_stage_starts_with_the_spirit_of_its_campaign(pob: PoB2Client, level: int, spirit: int) -> None:
    from poe2_mcp import profiles

    made = pob.call("create_build", class_name="Monk", level=level, name="spirit", config=profiles.campaign_state(level)[1])
    pob.call("delete_session", build_id=made["build_id"])
    assert made["stats"]["defense"]["spirit_from_quests"] == spirit
