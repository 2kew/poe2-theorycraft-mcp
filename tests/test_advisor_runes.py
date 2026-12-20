"""'Rune:' lines must name a rune PoB2 knows: PoB2 skips any other value, so that socket silently gives nothing."""

from __future__ import annotations

from typing import Any

from poe2_mcp import gear_validation, server
from poe2_mcp.gear_validation import validate_gear, validate_item
from poe2_mcp.pob_client import get_pob_client


def robe(*runes: str, implicits: tuple[str, ...] = ()) -> str:
    lines = ["Rarity: RARE", "Rune Shell", "Vile Robe", "Item Level: 80", "Quality: 0", "Sockets: S S"]
    lines += [f"Rune: {rune}" for rune in runes]
    return "\n".join([*lines, f"Implicits: {len(implicits)}", *implicits, "+50 to maximum Life"])


def rune_findings(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in findings if f["code"] == "unknown_rune_name"]


def test_a_modifier_written_as_a_rune_name_is_an_error_per_socket() -> None:
    found = rune_findings(validate_item(robe("+13% to Chaos Resistance", "+13% to Chaos Resistance")))
    assert [f["severity"] for f in found] == ["error", "error"]
    assert [f["details"]["socket"] for f in found] == [1, 2]
    assert [f["path"] for f in found] == ["runes[0]", "runes[1]"]
    for finding in found:
        details = finding["details"]
        assert details["looks_like_modifier"] is True
        assert details["lookup"]["tool"] == "search_bases_and_runes"
        assert details["lookup"]["kind"] == "runes"
        # No rune is guessed from the modifier: the reply only says where to look the name up.
        assert "exact_name" not in details
        assert "Soul Core" not in finding["message"]
        assert "search_bases_and_runes" in finding["message"]


def test_exact_names_none_and_rune_lines_pass() -> None:
    assert validate_item(robe("Soul Core of Tacati", "Soul Core of Tacati")) == []
    assert validate_item(robe("Soul Core of Tacati", "None")) == []
    assert validate_item(robe("None", "None")) == []
    assert validate_item(robe()) == []
    tacati = ("{rune}+26% to Chaos Resistance",)
    assert validate_item(robe("Soul Core of Tacati", "Soul Core of Tacati", implicits=tacati)) == []
    assert validate_item(robe(implicits=tacati)) == []


def test_every_name_in_the_vendored_rune_table_is_accepted() -> None:
    names = gear_validation._load_data().rune_table_names
    assert "Soul Core of Tacati" in names and len(names) > 100
    for name in sorted(names):
        assert not rune_findings(validate_item(robe(name))), name


def test_a_wrongly_cased_name_gets_the_exact_spelling() -> None:
    finding = rune_findings(validate_item(robe("soul core of tacati")))[0]
    assert finding["details"]["exact_name"] == "Soul Core of Tacati"
    assert "'Rune: Soul Core of Tacati'" in finding["message"]


def test_empty_or_misspelled_placeholder_explains_empty_socket() -> None:
    for value in ("", "none"):
        finding, = rune_findings(validate_item(robe(value)))
        assert "Rune: None" in finding["message"]
        assert "lookup" not in finding["details"]


def test_an_unknown_name_is_not_corrected_to_a_near_match() -> None:
    finding = rune_findings(validate_item(robe("Soul Core of Tacatti")))[0]
    assert finding["details"]["looks_like_modifier"] is False
    assert "exact_name" not in finding["details"]


def test_existing_socket_checks_still_run_with_known_names() -> None:
    data = gear_validation._load_data()
    base = data.bases["Crone Knife"][0]
    texts = {
        mod.id.rpartition(" (")[0]: mod.text
        for slot in gear_validation._rune_slots(base)
        for mod in data.runes[slot]
        if "Bonded" not in mod.id
    }
    fire, cold = texts["Greater Desert Rune"], texts["Greater Glacial Rune"]
    knife = "\n".join(
        ["Rarity: RARE", "Test", "Crone Knife", "Item Level: 82", "Sockets: S", "Rune: Greater Desert Rune",
         "Implicits: 2", f"{{rune}}{fire}", f"{{rune}}{cold}"]
    )
    codes = [f["code"] for f in validate_item(knife)]
    assert "runes_do_not_fit" in codes and "unknown_rune_name" not in codes


def test_gear_validation_reports_bad_rune_names_in_a_build() -> None:
    xml = (
        '<PathOfBuilding2><Items activeItemSet="1">'
        f'<Item id="1">\n{robe("+13% to Chaos Resistance", "None")}\n</Item>'
        '<ItemSet id="1"><Slot name="Body Armour" itemId="1"/></ItemSet></Items></PathOfBuilding2>'
    )
    assert [f["code"] for f in validate_gear(xml)].count("unknown_rune_name") == 1


def test_live_equip_refuses_a_bad_rune_name_and_keeps_the_worn_item() -> None:
    client = get_pob_client()
    build_id = server.create_build(class_name="Witch", level=90, name="rune-name-check")["build_id"]
    try:
        good = server.equip_item(build_id=build_id, slot_name="Body Armour",
                                 raw_text=robe("Soul Core of Tacati", "Soul Core of Tacati"))
        assert good["item_validation"]["obtainable"] is True
        before = client.call("get_stats", build_id=build_id)["stats"]
        refused = server.equip_item(build_id=build_id, slot_name="Body Armour",
                                    raw_text=robe("+13% to Chaos Resistance", "+13% to Chaos Resistance"))
        assert refused["equipped"] is False
        assert rune_findings(refused["item_validation"]["findings"])
        after = client.call("get_stats", build_id=build_id)["stats"]
        assert after["equipment"] == before["equipment"]
        assert after["defense"]["chaos_res"] == before["defense"]["chaos_res"]
        # PoB2's own export of the item keeps exact names, so it passes the same check.
        exported = client.call("export_build", build_id=build_id)["pob_code"]
        assert not [f for f in validate_gear(exported) if f["code"] == "unknown_rune_name"]
    finally:
        client.call("delete_session", build_id=build_id)
