"""Live PoB2 checks that a build's display name survives session switches, clones, deletes and failed actions.

PoB2's XML does not hold the build name, so the worker must pass it again on every reload. These tests read the name
PoB2 itself reports in the stats rather than assuming anything about the XML.
"""

from __future__ import annotations

import json
import sys
import uuid

import pytest

from poe2_mcp.encounter_profile import measure_profile
from poe2_mcp.pob_client import PoB2Client


@pytest.fixture(scope="module")
def pob_client():
    c = PoB2Client()
    yield c
    c.close()


@pytest.fixture(autouse=True)
def clear_sessions(pob_client):
    yield
    for bid in pob_client.call("list_sessions")["build_ids"]:
        pob_client.call("delete_session", build_id=bid)


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:6]}"


def _name(client: PoB2Client, build_id: str) -> str:
    return client.call("get_stats", build_id=build_id)["stats"]["character"]["name"]


def _switch_away(client: PoB2Client) -> str:
    other = _uid("names_other")
    client.call("create_build", build_id=other, class_name="Shadow")
    return other


def test_created_named_build_keeps_name_across_switch_clone_and_delete(pob_client: PoB2Client) -> None:
    bid = _uid("names_created")
    created = pob_client.call("create_build", build_id=bid, class_name="Ranger", ascendancy="Deadeye", name="Created Named Build")
    shown = created["stats"]["character"]["name"]
    assert shown == "Created Named Build"

    other = _switch_away(pob_client)
    assert _name(pob_client, bid) == shown

    clone = pob_client.call("clone_build", source_build_id=bid)
    assert clone["stats"]["character"]["name"] == clone["build_id"]
    assert _name(pob_client, clone["build_id"]) == clone["build_id"]
    pob_client.call("delete_session", build_id=clone["build_id"])

    assert _name(pob_client, bid) == shown
    _switch_away(pob_client)
    assert _name(pob_client, bid) == shown
    assert _name(pob_client, other) == other  # an unnamed build loads under its build_id


def test_imported_named_build_keeps_name_across_switch_clone_and_delete(pob_client: PoB2Client) -> None:
    src = _uid("names_src")
    pob_client.call("create_build", build_id=src, class_name="Shadow", ascendancy="Assassin")
    code = pob_client.call("export_build", build_id=src)["pob_code"]

    bid = _uid("names_imported")
    imported = pob_client.call("import_build", code_or_xml=code, build_id=bid, name="Imported Named Build")
    shown = imported["stats"]["character"]["name"]
    assert shown == "Imported Named Build"

    _switch_away(pob_client)
    assert _name(pob_client, bid) == shown

    for _ in range(2):
        clone_id = pob_client.call("clone_build", source_build_id=bid)["build_id"]
        assert _name(pob_client, clone_id) == clone_id
        pob_client.call("delete_session", build_id=clone_id)
        assert _name(pob_client, bid) == shown
        _switch_away(pob_client)
        assert _name(pob_client, bid) == shown


def test_encounter_profile_clone_and_delete_keeps_source_name(pob_client: PoB2Client) -> None:
    bid = _uid("names_profile")
    pob_client.call("create_build", build_id=bid, class_name="Shadow", ascendancy="Assassin", level=20, name="Profiled Build")
    pob_client.call("equip_item", build_id=bid, slot_name="Weapon 1",
                    raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
    pob_client.call("set_skill_group", build_id=bid, group_index=1,
                    gems=[{"name": "Viper Strike", "level": 5}], set_as_main=True)
    before = set(pob_client.call("list_sessions")["build_ids"])
    result = measure_profile(pob_client, bid, enemy="Boss")
    assert result["profile"]["skill"] == "Viper Strike"
    assert set(pob_client.call("list_sessions")["build_ids"]) == before
    assert _name(pob_client, bid) == "Profiled Build"
    _switch_away(pob_client)
    assert _name(pob_client, bid) == "Profiled Build"


def test_failed_action_rolls_back_with_name(pob_client: PoB2Client) -> None:
    bid = _uid("names_failed")
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Rollback Named Build")
    with pytest.raises(Exception):
        pob_client.call("set_class", build_id=bid, class_name="Not A Real Class")
    assert _name(pob_client, bid) == "Rollback Named Build"

    # A failure while another build is active reloads that build, and the named one still reloads by name later.
    other = _switch_away(pob_client)
    with pytest.raises(Exception):
        pob_client.call("set_class", build_id=other, class_name="Not A Real Class")
    with pytest.raises(Exception):
        pob_client.call("clone_build", source_build_id=_uid("names_missing"))
    assert _name(pob_client, bid) == "Rollback Named Build"


def test_delete_and_reuse_clear_old_name(pob_client: PoB2Client) -> None:
    bid = _uid("names_reuse")
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Old Name")
    pob_client.call("delete_session", build_id=bid)
    pob_client.call("create_build", build_id=bid, class_name="Ranger")
    _switch_away(pob_client)
    assert _name(pob_client, bid) == bid

    # Re-creating an id that is still open without a name also drops the old one.
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Second Name")
    _switch_away(pob_client)
    assert _name(pob_client, bid) == "Second Name"
    pob_client.call("create_build", build_id=bid, class_name="Ranger")
    _switch_away(pob_client)
    assert _name(pob_client, bid) == bid

    # Same for a re-import of an open id without a name.
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Third Name")
    code = pob_client.call("export_build", build_id=bid)["pob_code"]
    pob_client.call("import_build", code_or_xml=code, build_id=bid)
    _switch_away(pob_client)
    assert _name(pob_client, bid) == bid


def test_restored_session_loads_under_its_build_id(pob_client: PoB2Client) -> None:
    bid = _uid("names_restore_src")
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Restore Source")
    xml = pob_client.call("get_session_xml", build_id=bid)["xml"]
    restored_id = _uid("names_restored")
    res = pob_client.call("restore_sessions", sessions={restored_id: xml, bid: xml})
    assert res["restored"] == [restored_id]  # an open build is never replaced
    assert _name(pob_client, restored_id) == restored_id
    assert _name(pob_client, bid) == "Restore Source"


def test_special_display_name_is_never_a_pob_loader_command(pob_client: PoB2Client) -> None:
    bid = _uid("names_special")
    pob_client.call("create_build", build_id=bid, name="~~temp~~", class_name="Shadow")
    code = pob_client.call("export_build", build_id=bid)["pob_code"]
    _switch_away(pob_client)
    assert _name(pob_client, bid) == "~~temp~~"
    with pytest.raises(RuntimeError):
        pob_client.call("set_class", build_id=bid, class_name="Not A Real Class")
    assert _name(pob_client, bid) == "~~temp~~"
    other = pob_client.call("import_build", name="~~temp~~", code_or_xml=code)["build_id"]
    assert _name(pob_client, other) == "~~temp~~"


def _restart_worker(client: PoB2Client) -> None:
    """Kill the live worker the way a crash would; the next call starts a new one and restores checkpoints."""
    proc = client._proc
    assert proc is not None
    proc.kill()
    proc.wait(timeout=10)


def test_clone_onto_same_id_keeps_source_name_and_checkpoint(pob_client: PoB2Client) -> None:
    bid = _uid("names_same")
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Original")
    clone = pob_client.call("clone_build", source_build_id=bid, new_build_id=bid)
    assert clone["build_id"] == bid and clone["stats"]["character"]["name"] == "Original"
    assert pob_client.call("list_sessions")["build_ids"] == [bid]
    _restart_worker(pob_client)
    assert _name(pob_client, bid) == "Original"


def test_worker_restart_restores_explicit_names(pob_client: PoB2Client) -> None:
    named = _uid("names_restart")
    pob_client.call("create_build", build_id=named, class_name="Ranger", name="Restart Named Build")
    pob_client.call("set_config", build_id=named, config={"enemyIsBoss": "Boss"})  # a mutation keeps the name
    imported = _uid("names_restart_imp")
    code = pob_client.call("export_build", build_id=named)["pob_code"]
    pob_client.call("import_build", code_or_xml=code, build_id=imported, name="Restart Imported Build")
    plain = _uid("names_restart_plain")
    pob_client.call("create_build", build_id=plain, class_name="Shadow")
    replaced = _uid("names_restart_replaced")
    pob_client.call("create_build", build_id=replaced, class_name="Shadow", name="Dropped Name")
    pob_client.call("create_build", build_id=replaced, class_name="Shadow")  # unnamed replacement
    reused = _uid("names_restart_reused")
    pob_client.call("create_build", build_id=reused, class_name="Shadow", name="Deleted Name")
    pob_client.call("delete_session", build_id=reused)
    pob_client.call("create_build", build_id=reused, class_name="Shadow", name="Reused Name")

    old_pid = pob_client._proc.pid
    _restart_worker(pob_client)
    assert _name(pob_client, named) == "Restart Named Build"
    assert pob_client._proc.pid != old_pid
    recovery = pob_client.last_recovery
    assert recovery and {named, imported, plain, replaced, reused} <= set(recovery["restored_build_ids"])
    shown = json.dumps(recovery)
    assert not any(n in shown for n in ("Restart Named Build", "Restart Imported Build", "Reused Name"))
    assert _name(pob_client, imported) == "Restart Imported Build"
    assert _name(pob_client, plain) == plain
    assert _name(pob_client, replaced) == replaced
    assert _name(pob_client, reused) == "Reused Name"

    # A clone of the restored named source is labelled by its own id; the source keeps its name, also after
    # the clone is deleted and the worker restarts again.
    clone = pob_client.call("clone_build", source_build_id=named)["build_id"]
    assert _name(pob_client, clone) == clone
    pob_client.call("delete_session", build_id=clone)
    _restart_worker(pob_client)
    assert _name(pob_client, named) == "Restart Named Build"
    assert clone not in pob_client.call("list_sessions")["build_ids"]
    assert _name(pob_client, reused) == "Reused Name"


def test_legacy_xml_only_restore_after_restart_loads_under_build_id(pob_client: PoB2Client) -> None:
    bid = _uid("names_legacy")
    pob_client.call("create_build", build_id=bid, class_name="Ranger", name="Legacy Name")
    # A checkpoint saved by an older client carries no name: it restores under the build_id.
    pob_client._checkpoint_names.pop(bid, None)
    _restart_worker(pob_client)
    assert _name(pob_client, bid) == bid


# A real worker whose uuid4 keeps returning one value, so the clone id it generates is known in advance.
_REPEATING_UUID_WORKER = (
    "import uuid\n"
    "class _U:\n"
    "    hex = 'abcd' + '0' * 28\n"
    "uuid.uuid4 = lambda: _U()\n"
    "from poe2_mcp.pob_worker import main\n"
    "main()\n"
)


def test_profile_cleanup_never_deletes_a_build_holding_the_generated_clone_id() -> None:
    client = PoB2Client()
    client._worker_cmd = [sys.executable, "-c", _REPEATING_UUID_WORKER]
    try:
        bid = _uid("names_occupied")
        client.call("create_build", build_id=bid, class_name="Shadow", ascendancy="Assassin", level=20, name="Profiled Source")
        client.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        client.call("set_skill_group", build_id=bid, group_index=1,
                    gems=[{"name": "Viper Strike", "level": 5}], set_as_main=True)
        occupant = f"{bid}_copy_abcd"
        client.call("create_build", build_id=occupant, class_name="Ranger", name="Occupant Build")
        occupant_xml = client.call("get_session_xml", build_id=occupant)["xml"]

        before = set(client.call("list_sessions")["build_ids"])
        result = measure_profile(client, bid, enemy="Boss")
        assert result["profile"]["skill"] == "Viper Strike"
        # The throwaway clone took another id and only it was deleted.
        assert set(client.call("list_sessions")["build_ids"]) == before
        assert client.call("get_session_xml", build_id=occupant)["xml"] == occupant_xml
        assert _name(client, occupant) == "Occupant Build"
        assert client.call("get_stats", build_id=occupant)["stats"]["character"]["class_name"] == "Ranger"
        assert _name(client, bid) == "Profiled Source"

        # Repeated generated ids keep counting up and always end.
        clones = [client.call("clone_build", source_build_id=bid)["build_id"] for _ in range(2)]
        assert clones == [f"{occupant}_2", f"{occupant}_3"]
        for clone in clones:
            client.call("delete_session", build_id=clone)
        assert _name(client, occupant) == "Occupant Build"
    finally:
        client.close()
