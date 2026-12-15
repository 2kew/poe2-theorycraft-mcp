"""Tests for read-only PoE2 datamining, .datc64 binary decoding, .csd parsing, and proxy overrides."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from poe2_mcp import datamine, db
from poe2_mcp.pob_client import PoB2Client


def _pack_datc64(rows_bytes: list[bytes], var_data: bytes) -> bytes:
    header = struct.pack("<I", len(rows_bytes))
    body = b"".join(rows_bytes)
    magic = b"\xBB" * 8
    # Note: variable-data offsets are relative to data_offset (start of magic bytes)
    return header + body + magic + var_data


def _utf16_z(text: str) -> bytes:
    return text.encode("utf-16-le") + b"\x00\x00"


def test_datc64_decoder_primitives_arrays_strings_refs_and_drift() -> None:
    schema_tbl = {
        "name": "TestSynthetic",
        "columns": [
            {"name": "Flag", "type": "bool", "array": False},
            {"name": "Signed16", "type": "i16", "array": False},
            {"name": "Unsigned16", "type": "u16", "array": False},
            {"name": "Signed32", "type": "i32", "array": False},
            {"name": "Unsigned32", "type": "u32", "array": False},
            {"name": "FloatVal", "type": "f32", "array": False},
            {"name": "EnumVal", "type": "enumrow", "array": False},
            {"name": "RangeVal", "type": "i32", "array": False, "interval": True},
            {"name": "Label", "type": "string", "array": False},
            {"name": "SelfRef", "type": "row", "array": False},
            {"name": "ForeignRef", "type": "foreignrow", "array": False},
            {"name": "IntArr", "type": "i32", "array": True},
            {"name": "StrArr", "type": "string", "array": True},
            {"name": "ForeignArr", "type": "foreignrow", "array": True},
        ],
    }

    # Variable section starts at data_offset (`magic` is bytes 0..7 of variable section).
    var = bytearray()
    s_off_1 = 8 + len(var)
    var.extend(_utf16_z("Shadowstrike"))
    s_off_2 = 8 + len(var)
    var.extend(_utf16_z("Alpha"))
    s_off_3 = 8 + len(var)
    var.extend(_utf16_z("Beta"))

    int_arr_off = 8 + len(var)
    var.extend(struct.pack("<iii", 10, 20, -5))

    str_arr_off = 8 + len(var)
    var.extend(struct.pack("<QQ", s_off_2, s_off_3))

    fgn_arr_off = 8 + len(var)
    var.extend(struct.pack("<QQQQ", 42, 0, 0xFEFEFEFEFEFEFEFE, 0))

    row1 = struct.pack(
        "<BhHiIfiiiQQQQQQQQQQ",
        1,              # Flag
        -12,            # Signed16
        500,            # Unsigned16
        -42,            # Signed32
        999,            # Unsigned32
        1.5,            # FloatVal
        3,              # EnumVal
        5, 15,          # RangeVal interval
        s_off_1,        # Label string
        7,              # SelfRef row
        12, 999,        # ForeignRef foreignrow (row_idx=12, hash=999)
        3, int_arr_off, # IntArr
        2, str_arr_off, # StrArr
        2, fgn_arr_off, # ForeignArr (only 42 is non-null)
    )
    row2 = struct.pack(
        "<BhHiIfIiiQQQQQQQQQQ",
        0,                  # Flag
        0,                  # Signed16
        0,                  # Unsigned16
        0,                  # Signed32
        0,                  # Unsigned32
        0.0,                # FloatVal
        0xFEFEFEFE,         # EnumVal null sentinel
        0, 0,               # RangeVal
        s_off_2,            # Label string
        0xFEFEFEFEFEFEFEFE, # SelfRef null sentinel
        0xFEFEFEFEFEFEFEFE, 0,  # ForeignRef null sentinel
        0, 0,               # IntArr empty
        0, 0,               # StrArr empty
        0, 0,               # ForeignArr empty
    )
    # Fix format alignment check: row1 packed 1+2+2+4+4+4+4+8+8+8+16+16+16+16 = 109 bytes!
    # Re-pack row2 cleanly using <BhHiIfIii... wait: <I for EnumVal null sentinel
    assert len(row1) == len(row2) == 109

    raw = _pack_datc64([row1, row2], bytes(var))
    tbl = datamine.parse_datc64(raw, schema_tbl)
    assert tbl.schema_status == "exact"
    assert tbl.row_count == 2
    assert tbl.actual_row_size == tbl.expected_row_size == 109

    r1 = tbl.get(0)
    assert r1 is not None
    assert r1["Flag"] is True
    assert r1["Signed16"] == -12
    assert r1["Unsigned16"] == 500
    assert r1["Signed32"] == -42
    assert r1["Unsigned32"] == 999
    assert abs(r1["FloatVal"] - 1.5) < 1e-5
    assert r1["EnumVal"] == 3
    assert r1["RangeVal"] == [5, 15]
    assert r1["Label"] == "Shadowstrike"
    assert r1["SelfRef"] == 7
    assert r1["ForeignRef"] == 12
    assert r1["IntArr"] == [10, 20, -5]
    assert r1["StrArr"] == ["Alpha", "Beta"]
    assert r1["ForeignArr"] == [42]

    r2 = tbl.get(1)
    assert r2 is not None
    assert r2["Flag"] is False
    assert r2["EnumVal"] is None
    assert r2["SelfRef"] is None
    assert r2["ForeignRef"] is None
    assert r2["IntArr"] == []

    # Test schema drift detection: pad row by 4 extra bytes (row size 113 != 109)
    drifted_raw = _pack_datc64([row1 + b"\x00\x00\x00\x00", row2 + b"\x00\x00\x00\x00"], bytes(var))
    drifted_tbl = datamine.parse_datc64(drifted_raw, schema_tbl)
    assert drifted_tbl.schema_status == "drift_detected"
    assert drifted_tbl.actual_row_size == 113
    assert drifted_tbl.expected_row_size == 109
    assert drifted_tbl.get(0)["Flag"] is True
    assert "Shadowstrike" in drifted_tbl.fallback_strings


def test_csd_parser_and_steam_vdf_detection(tmp_path: Path) -> None:
    csd_dir = tmp_path / "data" / "statdescriptions"
    csd_dir.mkdir(parents=True)

    csd_utf16 = (
        'description\n'
        '\t1 "dagger_ambush_damage_+%_final"\n'
        '\t1\n'
        '\t\t1|# "Deals {0}% more Damage when Ambushing"\n'
        'no_description "internal_hidden_stat"\n'
    )
    (csd_dir / "test_utf16.csd").write_bytes(b"\xff\xfe" + csd_utf16.encode("utf-16-le"))

    csd_utf8 = (
        'description\n'
        '\t2 "poison_min_damage" "poison_max_damage"\n'
        '\t1\n'
        '\t\t1|# "Adds {0} to {1} Chaos Damage"\n'
    )
    (csd_dir / "test_utf8.csd").write_text(csd_utf8, encoding="utf-8")

    parsed = datamine.load_csd_descriptions(tmp_path)
    assert "dagger_ambush_damage_+%_final" in parsed
    assert "Deals {0}% more Damage when Ambushing" in parsed["dagger_ambush_damage_+%_final"]
    assert "poison_min_damage" in parsed
    assert "poison_max_damage" in parsed
    assert "internal_hidden_stat" not in parsed

    steam_lib = tmp_path / "SteamLib"
    poe2_dir = steam_lib / "steamapps" / "common" / "Path of Exile 2"
    (poe2_dir / "Bundles2").mkdir(parents=True)
    vdf_file = tmp_path / "libraryfolders.vdf"
    vdf_file.write_text(
        f'"libraryfolders"\n{{\n\t"0"\n\t{{\n\t\t"path"\t\t"{str(steam_lib).replace(chr(92), chr(92)*2)}"\n\t}}\n}}\n',
        encoding="utf-8",
    )
    detected = datamine.detect_poe2_install(steam_vdf_paths=[vdf_file])
    assert detected == poe2_dir.resolve()


def test_search_datamined_and_proxy_skill_override(tmp_path: Path) -> None:
    snap = {
        "schema_version": 1,
        "gems": [
            {
                "name": "Nightblade Ambush",
                "granted_effect_id": "NightbladeAmbushPlayer",
                "is_support": False,
                "gem_type": "Attack",
                "min_level_req": 12,
                "tags": ["Attack", "Melee", "Dagger"],
                "active_skill_types": ["Attack", "Melee"],
                "allowed_support_types": [],
                "support_families": [],
                "weapon_requirements": ["Dagger"],
                "description": "Dash through an enemy with a Dagger, inflicting heavy Poison.",
                "cast_time_ms": 1000,
                "attack_speed_mult_pct": 125,
                "cost_multiplier_pct": 100,
                "cooldown_ms": 0,
                "crit_chance_pct": 10.5,
                "damage_effectiveness_pct": 145.0,
                "stats": [
                    {
                        "stat_id": "dagger_ambush_damage_+%_final",
                        "value": 30,
                        "description": "Deals {0}% more Damage when Ambushing",
                    }
                ],
                "is_new": True,
            }
        ],
        "passives": [],
        "bases": [],
        "uniques": [],
        "stat_descriptions": {
            "dagger_ambush_damage_+%_final": ["Deals {0}% more Damage when Ambushing"],
        },
    }
    (tmp_path / "latest_snapshot.json").write_text(json.dumps(snap, indent=2), encoding="utf-8")

    search_res = datamine.search_datamined_data("Dagger", kind="gems", only_new=True, datamine_dir=tmp_path)
    assert len(search_res["gems"]) == 1
    assert search_res["gems"][0]["name"] == "Nightblade Ambush"

    client = PoB2Client()
    conn = db.connect_db()
    try:
        bid = client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=45, name="ProxyDaggerTest")["build_id"]
        client.call(
            "equip_item",
            build_id=bid,
            slot_name="Weapon 1",
            raw_text=(
                "Rarity: Rare\n"
                "Starter Fang\n"
                "Moon Dagger\n"
                "Adds 25 to 55 Physical Damage\n"
                "90% increased Physical Damage\n"
                "+15% increased Attack Speed"
            ),
        )
        res = datamine.build_proxy_skill_override(
            client,
            conn,
            build_id=bid,
            datamined_skill_name="Nightblade Ambush",
            gem_level=12,
            apply_to_build=True,
            datamine_dir=tmp_path,
        )
        assert res["provenance"] == "datamined_proxy_unverified"
        assert res["datamined_skill"]["name"] == "Nightblade Ambush"
        assert res["proxy_skill_used"]
        assert res["applied_to_build"] is True
        assert res["applied_report"]["parsed_lines"]
        assert res["offense_comparison"]["after_proxy_combined_dps"] > 0
        assert any("dagger_ambush_damage_+%_final" in s for s in res["unmodeled_datamined_stats"])
    finally:
        conn.close()
        client.close()
