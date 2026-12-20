"""PoB2 boundary checks found by the advisor pressure test (live headless PoB2).

Each test reproduces one way a change to a copy measured something other than what was asked: the wrong companion,
the swap weapon set, a higher character level, or an ascendancy the character cannot have.
"""

from __future__ import annotations

import re

import pytest

from poe2_mcp import server
from poe2_mcp.db import connect_db
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_worker import normalize_attr_switches

WASP, SILVERFIST = "Companion: Gargantuan Wasp", "Companion: Mighty Silverfist"


@pytest.fixture(scope="module")
def pob_client():
    c = PoB2Client()
    yield c
    c.close()


@pytest.fixture(scope="module")
def conn():
    c = connect_db()
    yield c
    c.close()


def _stats(client: PoB2Client, bid: str) -> dict:
    return client.call("get_stats", build_id=bid)["stats"]


def _group(stats: dict, index: int) -> dict:
    return next(g for g in stats["skills"] if g["index"] == index)


def _passives(client: PoB2Client, bid: str, **kw) -> dict:
    params = {"alloc_ids": [], "dealloc_ids": [], "attr_switches": {}, "weapon_set": 0, "passive_choices": {}, **kw}
    return client.call("modify_passives", build_id=bid, **params)["stats"]


def _drop(client: PoB2Client, *bids: str) -> None:
    for bid in bids:
        client.call("delete_session", build_id=bid)


# --- Companions --------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def companions(pob_client: PoB2Client) -> str:
    bid = pob_client.call("create_build", class_name="Huntress", level=80, name="Companions")["build_id"]
    for name in (WASP, SILVERFIST):
        pob_client.call("set_skill_group", build_id=bid, gems=[{"name": name, "level": 16}], set_as_main=False)
    yield bid
    _drop(pob_client, bid)


def test_companion_names_pick_their_own_beast(pob_client: PoB2Client, companions: str) -> None:
    st = _stats(pob_client, companions)
    assert [g["gems"][0]["name"] for g in st["skills"][-2:]] == [WASP, SILVERFIST]
    with pytest.raises(RuntimeError, match="no companion called Nobody"):
        pob_client.call("set_skill_group", build_id=companions, gems=["Companion: Nobody"], set_as_main=False)


@pytest.mark.parametrize("payload", ["name_and_id", "id_only"])
def test_selecting_a_companion_group_measures_that_companion(pob_client: PoB2Client, companions: str, payload: str) -> None:
    """Re-sending a group as the server does (or by gem id alone) keeps its beast, and the readout names it."""
    base = _stats(pob_client, companions)
    indexes = {g["gems"][0]["name"]: g["index"] for g in base["skills"]}
    dps = {}
    for name in (WASP, SILVERFIST):
        copy = pob_client.call("clone_build", source_build_id=companions)["build_id"]
        try:
            gem = _group(base, indexes[name])["gems"][0]
            sent = {"gem_id": gem["gem_id"], "level": gem["level"]}
            if payload == "name_and_id":
                sent.update(name=gem["name"], variant_id=gem["variant_id"])
            st = pob_client.call("set_skill_group", build_id=copy, group_index=indexes[name], gems=[sent], set_as_main=True)["stats"]
            assert st["offense"]["main_socket_group"] == indexes[name]
            assert st["offense"]["main_skill_name"] == name
            assert [g["gems"][0]["name"] for g in st["skills"] if g["index"] in indexes.values()] == [WASP, SILVERFIST]
            dps[name] = st["offense"]["combined_dps"]
        finally:
            _drop(pob_client, copy)
    assert dps[WASP] > 0 and dps[SILVERFIST] > 0 and dps[WASP] != dps[SILVERFIST]


def test_server_group_switch_keeps_companion(pob_client: PoB2Client, companions: str, monkeypatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)
    index = next(g["index"] for g in _stats(pob_client, companions)["skills"] if g["gems"][0]["name"] == SILVERFIST)
    copy = pob_client.call("clone_build", source_build_id=companions)["build_id"]
    try:
        out = server.set_skill_setup(copy, group_index=index, set_as_main=True)
        assert out["stats"]["offense"]["main_skill_name"] == SILVERFIST
    finally:
        _drop(pob_client, copy)


def test_skill_windows_names_the_measured_companion(pob_client: PoB2Client, companions: str) -> None:
    index = next(g["index"] for g in _stats(pob_client, companions)["skills"] if g["gems"][0]["name"] == WASP)
    rows = pob_client.call("skill_windows", build_id=companions, group=index, main_only=True)["rows"]
    assert rows and all(r["skill"] == WASP and r["measured_skill"] == WASP and r["matches"] for r in rows)


def test_companion_sharing_a_name_keeps_its_beast(pob_client: PoB2Client, monkeypatch) -> None:
    """Porcupine Crab is several beasts in PoB2; naming the gem again must not swap QuillCrabBig for QuillCrab."""
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)
    bid = pob_client.call("create_build", class_name="Huntress", level=80, name="Crab")["build_id"]
    try:
        st = pob_client.call("set_skill_group", build_id=bid, gems=[{"name": "Companion: Porcupine Crab", "level": 16}], set_as_main=True)["stats"]
        index = st["group_index"]
        xml = pob_client.call("export_build", build_id=bid)["xml"]
        first = re.search(r'skillMinion="([^"]+)"', xml).group(1)
    finally:
        _drop(pob_client, bid)
    other = "Metadata/Monsters/QuillCrab/QuillCrabBig"
    if first == other:
        other = "Metadata/Monsters/QuillCrab/QuillCrab"
    loaded = pob_client.call("import_build", code_or_xml=xml.replace(first, other))["build_id"]
    try:
        before = _stats(pob_client, loaded)["offense"]["combined_dps"]
        server.set_skill_setup(loaded, group_index=index, set_as_main=True)
        pob_client.call("set_skill_group", build_id=loaded, group_index=index,
                        gems=[{"name": "Companion: Porcupine Crab", "level": 16}], set_as_main=True)
        xml2 = pob_client.call("export_build", build_id=loaded)["xml"]
        assert re.findall(r'skillMinion="([^"]+)"', xml2) == [other]
        assert _stats(pob_client, loaded)["offense"]["combined_dps"] == pytest.approx(before)
    finally:
        _drop(pob_client, loaded)


# --- Default Attack groups ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def spear(pob_client: PoB2Client) -> str:
    """A spear grants two Default Attack groups on its slot: Spear Stab and Spear Throw."""
    bid = pob_client.call("create_build", class_name="Huntress", level=60, name="Spear")["build_id"]
    pob_client.call("equip_item", build_id=bid, raw_text="Rarity: Normal\nHardwood Spear", slot_name="Weapon 1")
    pob_client.call("set_skill_group", build_id=bid, group_index=1, gems=["Spear Stab", "Maim"], set_as_main=True)
    yield bid
    _drop(pob_client, bid)


def _layout(stats: dict) -> list[tuple]:
    return [(g["index"], g.get("slot"), g.get("weapon_set"), tuple(x["name"] for x in g["gems"])) for g in stats["skills"]]


def _default_groups(xml: str) -> list[str]:
    return [m.group(0) for m in re.finditer(r'<Skill [^>]*source="Default Attack"[^>]*>', xml)]


def test_supported_default_attack_keeps_its_group(pob_client: PoB2Client, spear: str) -> None:
    st = _stats(pob_client, spear)
    assert [x["name"] for x in _group(st, 1)["gems"]] == ["Spear Stab", "Maim"]
    assert [x["name"] for x in next(g for g in st["skills"] if g["gems"][0]["name"] == "Spear Throw")["gems"]] == ["Spear Throw"]
    assert len(st["skills"]) == 2 and st["offense"]["main_skill_name"] == "Spear Stab"
    assert len(_default_groups(pob_client.call("export_build", build_id=spear)["xml"])) == 2


@pytest.mark.parametrize("how", ["server", "server_main", "names", "supports_only"])
def test_resending_a_default_attack_changes_nothing(pob_client: PoB2Client, spear: str, monkeypatch, how: str) -> None:
    """The server re-sends a group to switch the main skill: the supports must stay on Spear Stab, in place."""
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)
    copy = pob_client.call("clone_build", source_build_id=spear)["build_id"]
    try:
        base = _stats(pob_client, copy)
        base_xml = pob_client.call("export_build", build_id=copy)["xml"]  # PoB2 fills unset flags in on the first load
        if how == "server":
            server.set_skill_setup(copy, group_index=1, include_in_full_dps=False)
        elif how == "server_main":
            server.set_skill_setup(copy, group_index=1, set_as_main=True)
        elif how == "names":
            pob_client.call("set_skill_group", build_id=copy, group_index=1, gems=["Spear Stab", "Maim"], set_as_main=True)
        else:
            pob_client.call("set_skill_group", build_id=copy, group_index=1, gems=["Maim"], set_as_main=True)
        st = _stats(pob_client, copy)
        assert _layout(st) == _layout(base)
        assert st["offense"]["main_skill_name"] == "Spear Stab"
        assert st["offense"]["combined_dps"] == pytest.approx(base["offense"]["combined_dps"])
        assert _default_groups(pob_client.call("export_build", build_id=copy)["xml"]) == _default_groups(base_xml)
    finally:
        _drop(pob_client, copy)


def test_other_skill_in_a_default_attack_group_takes_its_own_supports(pob_client: PoB2Client, spear: str) -> None:
    copy = pob_client.call("clone_build", source_build_id=spear)["build_id"]
    try:
        st = pob_client.call("set_skill_group", build_id=copy, group_index=1, gems=["Rake", "Maim"], set_as_main=True)["stats"]
        names = {g["gems"][0]["name"]: [x["name"] for x in g["gems"]] for g in st["skills"]}
        assert names["Rake"] == ["Rake", "Maim"]
        assert names["Spear Throw"] == ["Spear Throw"]  # the replaced group's supports do not move to it
        assert names["Spear Stab"] == ["Spear Stab"]  # PoB2 gives the weapon its default attack back
        assert _group(st, 1)["gems"][0]["name"] == "Rake" and _group(st, 1).get("slot") is None
        assert st["offense"]["main_skill_name"] == "Rake"
    finally:
        _drop(pob_client, copy)


# --- Settings left out of a request ------------------------------------------------------------------------------


def test_label_edit_preserves_full_dps_count_and_global_toggles(pob_client: PoB2Client, monkeypatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)
    bid = pob_client.call("create_build", class_name="Witch", level=60, name="Count")["build_id"]
    try:
        pob_client.call("set_skill_group", build_id=bid, gems=["Spark"], set_as_main=True, include_in_full_dps=True)
        xml = pob_client.call("export_build", build_id=bid)["xml"]
        xml = re.sub(r' groupCount="[^"]*"', "", xml).replace("<Skill ", '<Skill groupCount="3" ', 1)
        xml = xml.replace('enableGlobal1="true"', 'enableGlobal1="false"').replace('enableGlobal2="true"', 'enableGlobal2="false"')
        loaded = pob_client.call("import_build", code_or_xml=xml)["build_id"]
        try:
            before = _stats(pob_client, loaded)["offense"]["full_dps"]
            server.set_skill_setup(loaded, group_index=1, label="counted")
            after = pob_client.call("export_build", build_id=loaded)
            assert before > 0 and after["stats"]["offense"]["full_dps"] == pytest.approx(before)
            for attr in ('groupCount="3"', 'enableGlobal1="false"', 'enableGlobal2="false"', 'label="counted"'):
                assert attr in after["xml"]
        finally:
            _drop(pob_client, loaded)
    finally:
        _drop(pob_client, bid)


def test_omitted_group_settings_are_kept(pob_client: PoB2Client, monkeypatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)
    bid = pob_client.call("create_build", class_name="Huntress", level=60, name="Omitted")["build_id"]
    try:
        pob_client.call("set_skill_group", build_id=bid, gems=["Spark"], set_as_main=True)
        st = pob_client.call("set_skill_group", build_id=bid, gems=["Fireball"], weapon_set=2, enabled=False,
                             include_in_full_dps=True, main_active_skill=1, set_as_main=False)["stats"]
        index = st["group_index"]
        before = _group(st, index)
        assert before["enabled"] is False and before["weapon_set"] == 2

        server.set_skill_setup(bid, group_index=index, label="kept")
        pob_client.call("set_skill_group", build_id=bid, group_index=index, gems=["Fireball"], set_as_main=False)
        after = _group(_stats(pob_client, bid), index)
        assert after["enabled"] is False and after["weapon_set"] == 2 and after["include_in_full_dps"] is True
        assert after["label"] == "kept"
        xml = pob_client.call("export_build", build_id=bid)["xml"]
        assert 'mainActiveSkillCalcs="nil"' not in "".join(re.findall(r'<Skill [^>]*label="kept"[^>]*>', xml))
        # Asked for explicitly, the settings do change.
        pob_client.call("set_skill_group", build_id=bid, group_index=index, gems=["Fireball"], enabled=True, weapon_set=1, set_as_main=False)
        changed = _group(_stats(pob_client, bid), index)
        assert changed["enabled"] is True and changed["weapon_set"] == 1
    finally:
        _drop(pob_client, bid)


# --- Weapon sets -------------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def two_sets(pob_client: PoB2Client) -> tuple[str, int]:
    """Spear in set 1, sceptre in the swap set, and a skill only the swap set uses (not the main one)."""
    bid = pob_client.call("create_build", class_name="Huntress", level=60, name="TwoSets")["build_id"]
    pob_client.call("equip_item", build_id=bid, raw_text="Rarity: Normal\nHardwood Spear", slot_name="Weapon 1")
    pob_client.call("equip_item", build_id=bid, raw_text="Rarity: Normal\nStoic Sceptre", slot_name="Weapon 1 Swap")
    st = pob_client.call("set_skill_group", build_id=bid, gems=["Spark"], weapon_set=2, set_as_main=False)["stats"]
    assert _group(st, st["group_index"])["effective_weapon_set"] == 1
    yield bid, st["group_index"]
    _drop(pob_client, bid)


def _swap_main(client: PoB2Client, two_sets: tuple[str, int]) -> str:
    """A copy whose main skill is the swap-only one, so the swap set shows."""
    bid, spark = two_sets
    copy = client.call("clone_build", source_build_id=bid)["build_id"]
    st = client.call("set_skill_group", build_id=copy, group_index=spark, gems=["Spark"], set_as_main=True)["stats"]
    assert _group(st, spark)["effective_weapon_set"] == 2
    return copy


@pytest.mark.parametrize("skill", ["Spark", "Rake"])
def test_new_shared_group_is_not_measured_on_the_swap_set(pob_client: PoB2Client, two_sets, skill: str) -> None:
    """A new skill reads the same whether or not a swap-only skill was the main one just before."""
    from_swap = _swap_main(pob_client, two_sets)
    from_main = pob_client.call("clone_build", source_build_id=two_sets[0])["build_id"]
    try:
        a = pob_client.call("set_skill_group", build_id=from_swap, gems=[skill], set_as_main=True)["stats"]
        b = pob_client.call("set_skill_group", build_id=from_main, gems=[skill], set_as_main=True)["stats"]
        assert a["offense"]["main_skill_name"] == b["offense"]["main_skill_name"] == skill
        assert _group(a, a["group_index"])["effective_weapon_set"] == 1
        assert a["offense"]["combined_dps"] == pytest.approx(b["offense"]["combined_dps"])
        assert a["defense"]["spirit_unreserved"] == b["defense"]["spirit_unreserved"]
        assert "weapon set 1" in a["weapon_set_note"] and "weapon_set_note" not in b
        if skill == "Rake":
            assert a["offense"]["combined_dps"] > 0  # measured with the spear, not the sceptre it cannot use
    finally:
        _drop(pob_client, from_swap, from_main)


def test_explicit_swap_set_for_a_new_group_is_kept(pob_client: PoB2Client, two_sets) -> None:
    copy = _swap_main(pob_client, two_sets)
    try:
        st = pob_client.call("set_skill_group", build_id=copy, gems=["Fireball"], weapon_set=2, set_as_main=True)["stats"]
        assert _group(st, st["group_index"])["effective_weapon_set"] == 2 and "weapon_set_note" not in st
    finally:
        _drop(pob_client, copy)


def test_swap_set_shown_by_the_build_is_named(pob_client: PoB2Client, two_sets) -> None:
    """A build saved showing its swap set with a shared main skill keeps that set, and the new skill says so."""
    shared = _swap_main(pob_client, two_sets)
    try:
        xml = pob_client.call("export_build", build_id=shared)["xml"]
        xml = re.sub(r'set1="false"', 'set1="true"', xml)  # Spark on every set, with the swap set showing
        assert 'weaponSet="2"' in xml
        loaded = pob_client.call("import_build", code_or_xml=xml)["build_id"]
        try:
            st = pob_client.call("set_skill_group", build_id=loaded, gems=["Fireball"], set_as_main=True)["stats"]
            assert st["measured_weapon_set"] == 2 and "weapon set 2" in st["weapon_set_note"]
        finally:
            _drop(pob_client, loaded)
    finally:
        _drop(pob_client, shared)


def test_weapon_set_note_names_the_set_actually_measured(pob_client: PoB2Client) -> None:
    """Sceptre in set 1, spear in the swap set: a new spear skill moves to set 1 and back, and the note says set 2."""
    bid = pob_client.call("create_build", class_name="Huntress", level=60, name="Reverse")["build_id"]
    try:
        pob_client.call("equip_item", build_id=bid, raw_text="Rarity: Normal\nStoic Sceptre", slot_name="Weapon 1")
        pob_client.call("equip_item", build_id=bid, raw_text="Rarity: Normal\nHardwood Spear", slot_name="Weapon 1 Swap")
        pob_client.call("set_skill_group", build_id=bid, gems=["Spark"], weapon_set=2, set_as_main=True)
        st = pob_client.call("set_skill_group", build_id=bid, gems=["Rake"], set_as_main=True)["stats"]
        assert st["offense"]["main_skill_name"] == "Rake"
        measured = _group(st, st["group_index"])["effective_weapon_set"]
        assert measured == 2 and st["measured_weapon_set"] == measured
        assert "weapon set 2" in st["weapon_set_note"] and "weapon set 1," not in st["weapon_set_note"]
    finally:
        _drop(pob_client, bid)


# --- Auto level --------------------------------------------------------------------------------------------------


def _far_notable(client: PoB2Client, conn, bid: str) -> list[int]:
    """A notable whose path needs enough points to move auto level."""
    have = set(_stats(client, bid)["character"]["allocated_node_ids"])
    for (nid,) in conn.execute("SELECT id FROM passives WHERE is_notable = 1 AND ascendancy = '' ORDER BY id"):
        if int(nid) in have:
            continue
        ev = client.call("eval_passives", build_id=bid, candidate_ids=[int(nid)])["results"]
        if ev and ev[0]["points_cost"] >= 6:
            return [int(nid)]
    pytest.skip("no notable far enough away")


@pytest.fixture(scope="module")
def auto_level(pob_client: PoB2Client, conn) -> str:
    """A build that sets its level from the passives used, as many exported guides do."""
    bid = pob_client.call("create_build", class_name="Ranger", level=60, name="AutoLevel")["build_id"]
    _passives(pob_client, bid, alloc_ids=_far_notable(pob_client, conn, bid))
    xml = pob_client.call("export_build", build_id=bid)["xml"]
    _drop(pob_client, bid)
    assert 'characterLevelAutoMode="false"' in xml
    loaded = pob_client.call("import_build", code_or_xml=xml.replace('characterLevelAutoMode="false"', 'characterLevelAutoMode="true"'))
    assert loaded["stats"]["character"]["level_auto"] is True
    yield loaded["build_id"]
    _drop(pob_client, loaded["build_id"])


def test_passive_change_keeps_auto_level_and_says_so(pob_client: PoB2Client, conn, auto_level: str) -> None:
    base = _stats(pob_client, auto_level)["character"]
    far = _far_notable(pob_client, conn, auto_level)
    copy = pob_client.call("clone_build", source_build_id=auto_level)["build_id"]
    try:
        st = _passives(pob_client, copy, alloc_ids=far)
        assert st["character"]["passive_points_used"] > base["passive_points_used"]
        assert st["character"]["level"] == base["level"] and st["character"]["level_auto"] is False
        held = st["level_held"]
        assert held["level"] == base["level"] and held["auto_level"] > base["level"]
        assert any("Auto level is now off" in w and str(held["auto_level"]) in w for w in st["warnings"])
        assert _stats(pob_client, copy)["character"]["level"] == base["level"]  # the level stays on later reads
    finally:
        _drop(pob_client, copy)
    assert _stats(pob_client, auto_level)["character"] == base


def test_change_that_keeps_points_leaves_auto_level_on(pob_client: PoB2Client, auto_level: str) -> None:
    copy = pob_client.call("clone_build", source_build_id=auto_level)["build_id"]
    try:
        st = _passives(pob_client, copy)
        assert st["character"]["level_auto"] is True and "level_held" not in st
    finally:
        _drop(pob_client, copy)


def test_passive_ranking_compares_at_the_build_level(pob_client: PoB2Client, conn, auto_level: str) -> None:
    base = _stats(pob_client, auto_level)
    far = _far_notable(pob_client, conn, auto_level)
    row = pob_client.call("eval_passives", build_id=auto_level, candidate_ids=far)["results"][0]
    copy = pob_client.call("clone_build", source_build_id=auto_level)["build_id"]
    try:
        held = _passives(pob_client, copy, alloc_ids=far)
        assert row["delta_life"] == pytest.approx(held["defense"]["life"] - base["defense"]["life"])
    finally:
        _drop(pob_client, copy)
    assert _stats(pob_client, auto_level)["character"] == base["character"]


def test_explicit_level_is_kept_for_passive_changes(pob_client: PoB2Client, conn, auto_level: str) -> None:
    far = _far_notable(pob_client, conn, auto_level)
    copy = pob_client.call("clone_build", source_build_id=auto_level)["build_id"]
    try:
        pob_client.call("set_class", build_id=copy, level=77)
        st = _passives(pob_client, copy, alloc_ids=far)
        assert st["character"]["level"] == 77 and "level_held" not in st
    finally:
        _drop(pob_client, copy)


# --- Ascendancy budget -------------------------------------------------------------------------------------------


def test_ascendancy_path_over_eight_points_is_refused(pob_client: PoB2Client, conn) -> None:
    bid = pob_client.call("create_build", class_name="Deadeye", level=90, name="AscBudget")["build_id"]
    try:
        notables = [int(r[0]) for r in conn.execute(
            "SELECT id FROM passives WHERE ascendancy = 'Deadeye' AND is_notable = 1 ORDER BY id")]
        refused = None
        for nid in notables:
            before = _stats(pob_client, bid)["character"]
            try:
                _passives(pob_client, bid, alloc_ids=[nid])
            except RuntimeError as exc:
                assert "ascendancy points" in str(exc) and "Nothing was changed" in str(exc)
                assert _stats(pob_client, bid)["character"] == before  # rolled back as a whole
                refused = nid
                break
            assert _stats(pob_client, bid)["character"]["ascendancy_points_used"] <= 8
        assert refused is not None, "eight ascendancy points never ran out"

        copy = pob_client.call("clone_build", source_build_id=bid)["build_id"]
        try:
            over = _passives(pob_client, copy, alloc_ids=[refused], allow_ascendancy_over_budget=True)
            assert over["character"]["ascendancy_points_used"] > 8
        finally:
            _drop(pob_client, copy)
    finally:
        _drop(pob_client, bid)


def test_imported_over_budget_build_still_loads_and_can_shrink(pob_client: PoB2Client, conn) -> None:
    bid = pob_client.call("create_build", class_name="Deadeye", level=90, name="AscImport")["build_id"]
    try:
        notables = [int(r[0]) for r in conn.execute(
            "SELECT id FROM passives WHERE ascendancy = 'Deadeye' AND is_notable = 1 ORDER BY id")]
        st = _passives(pob_client, bid, alloc_ids=notables, allow_ascendancy_over_budget=True)
        assert st["character"]["ascendancy_points_used"] > 8
        loaded = pob_client.call("import_build", code_or_xml=pob_client.call("export_build", build_id=bid)["xml"])
        try:
            assert loaded["stats"]["character"]["ascendancy_points_used"] > 8
            shrunk = _passives(pob_client, loaded["build_id"], dealloc_ids=[notables[-1]])
            assert shrunk["character"]["ascendancy_points_used"] < loaded["stats"]["character"]["ascendancy_points_used"]
        finally:
            _drop(pob_client, loaded["build_id"])
    finally:
        _drop(pob_client, bid)


# --- Attribute switches ------------------------------------------------------------------------------------------


def test_normalize_attr_switches_keys() -> None:
    assert normalize_attr_switches(None) == {}
    assert normalize_attr_switches({8616: "str", " 3251 ": "dex", 722.0: 3, "1140.0": "int"}) == {
        "8616": "str", "3251": "dex", "722": 3, "1140": "int"}
    assert normalize_attr_switches({"8616": "str", 8616: "str"}) == {"8616": "str"}
    # The same choice spelled twice is one choice, not a conflict.
    assert normalize_attr_switches({"8616": "str", 8616: " STR "}) == {"8616": " STR "}
    assert normalize_attr_switches({"8616.0": 2, "8616": 2.0, 8616: "2"}) == {"8616": "2"}
    with pytest.raises(ValueError, match="two choices"):
        normalize_attr_switches({"8616": "2", 8616: "2.0"})  # PoB2 reads "2.0" as no choice at all
    assert normalize_attr_switches({"0x21A8": "str", True: "dex"}) == {"0x21A8": "str", "True": "dex"}
    with pytest.raises(ValueError, match="two choices"):
        normalize_attr_switches({"8616": "str", 8616: "int"})
    with pytest.raises(ValueError, match="must map"):
        normalize_attr_switches([[8616, "str"]])


def test_attr_switches_accept_numeric_keys_only_as_plain_ids(pob_client: PoB2Client, conn) -> None:
    bid = pob_client.call("create_build", class_name="Ranger", level=60, name="AttrKeys")["build_id"]
    try:
        far = _far_notable(pob_client, conn, bid)
        st = _passives(pob_client, bid, alloc_ids=far)
        attr_ids = {int(r[0]) for r in conn.execute("SELECT id FROM passives WHERE is_attribute_choice = 1")}
        nodes = sorted(attr_ids & set(st["character"]["allocated_node_ids"]))
        if len(nodes) < 2:
            pytest.skip("path has fewer than two Attribute nodes")
        base = st["attributes"]
        st = _passives(pob_client, bid, attr_switches={nodes[0]: "int", float(nodes[1]): 3})
        assert st["attributes"]["int"] > base["int"]
        assert not any("Could not switch" in w for w in st["warnings"])
        before = st["attributes"]
        st = _passives(pob_client, bid, attr_switches={hex(nodes[0]): "dex", str(nodes[1]): "0x2"})
        assert st["attributes"] == before  # neither a hex ID nor a hex choice is read as a number
        assert any("Could not switch" in w for w in st["warnings"])
        # An int key and its text are one node on the way to PoB2 (the JSON request keeps the last spelling).
        st = _passives(pob_client, bid, attr_switches={nodes[0]: "dex"})
        assert st["attributes"]["dex"] > before["dex"] and not any("Could not switch" in w for w in st["warnings"])
    finally:
        _drop(pob_client, bid)
