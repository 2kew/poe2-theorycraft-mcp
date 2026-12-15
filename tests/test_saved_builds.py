"""Tests for local PoB2 saved-build discovery/simulation and background PoB refresh wiring."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

from poe2_mcp import cli, config, saved_builds, server
from poe2_mcp.pob_client import PoB2Client


@pytest.fixture(scope="module")
def pob_client() -> PoB2Client:
    client = PoB2Client()
    yield client
    client.close()


def _make_real_build_xml(
    pob_client: PoB2Client,
    *,
    class_name: str = "Deadeye",
    level: int = 75,
    name: str = "TestBuild",
    with_bow_and_skill: bool = False,
) -> str:
    created = pob_client.call("create_build", class_name=class_name, level=level, name=name)
    bid = created["build_id"]
    if with_bow_and_skill:
        bow_raw = (
            "Rarity: Rare\n"
            "Storm Gale\n"
            "Heavy Bow\n"
            "Adds 75 to 140 Physical Damage\n"
            "+24% increased Attack Speed\n"
            "+2.5% to Critical Hit Chance"
        )
        pob_client.call("equip_item", build_id=bid, raw_text=bow_raw, slot_name="Weapon 1")
        pob_client.call(
            "set_skill_group",
            build_id=bid,
            group_index=1,
            gems=[{"name": "Lightning Arrow", "level": 20, "quality": 20}],
            set_as_main=True,
        )
    xml = pob_client.call("get_session_xml", build_id=bid)["xml"]
    pob_client.call("delete_session", build_id=bid)
    return xml


def _minimal_valid_xml(class_name: str = "Ranger", ascendancy: str = "Deadeye", level: int = 85) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<PathOfBuilding2>\n"
        f'  <Build level="{level}" className="{class_name}" ascendClassName="{ascendancy}" targetVersion="0_1" />\n'
        "</PathOfBuilding2>\n"
    )


# ---------------------------------------------------------------------------
# Config & directory resolution
# ---------------------------------------------------------------------------


def test_config_default_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    default_dir = tmp_path / "default_builds"
    custom_dir = tmp_path / "custom_builds"
    monkeypatch.delenv("POE2_BUILDS_DIR", raising=False)
    monkeypatch.setattr(config, "USER_POB2_BUILDS_DIR", default_dir)

    assert config.resolve_user_pob2_builds_dir() == default_dir.resolve()

    monkeypatch.setenv("POE2_BUILDS_DIR", str(custom_dir))
    assert config.resolve_user_pob2_builds_dir() == custom_dir.resolve()


# ---------------------------------------------------------------------------
# Listing, empty/missing instructions, nested saves, filtering, privacy
# ---------------------------------------------------------------------------


def test_invalid_worker_reply_is_a_simulation_error(tmp_path: Path) -> None:
    class IncompleteWorker:
        def call(self, *args, **kwargs):
            return {"build_id": "incomplete"}

    (tmp_path / "Fixture.xml").write_text(
        '<PathOfBuilding2><Build level="72" className="Shadow"/></PathOfBuilding2>',
        encoding="utf-8",
    )
    result = saved_builds.simulate_saved_build("Fixture", builds_dir=tmp_path, client=IncompleteWorker())
    assert result["status"] == "simulation_error"
    assert "build_id" not in result


def test_list_saved_builds_missing_dir_returns_clear_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_dir = tmp_path / "does_not_exist"
    monkeypatch.setenv("POE2_BUILDS_DIR", str(missing_dir))

    res = saved_builds.list_saved_builds()
    raw_json = json.dumps(res)

    assert res["ok"] is True
    assert res["status"] == "builds_dir_missing"
    assert res["builds_dir_exists"] is False
    assert res["source"] == "saved_snapshot"
    assert res["is_live"] is False
    assert res["count"] == 0
    assert res["builds"] == []
    instr = res["instructions"]
    assert "Import/Export > Character Import" in instr
    assert "Sign in" in instr
    assert "Passive Tree and Jewels" in instr
    assert "Items and Skills" in instr
    assert "Save" in instr
    assert "POE2_BUILDS_DIR" in instr
    assert str(tmp_path) not in raw_json


def test_list_saved_builds_empty_or_non_build_files_returns_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))

    # Populate ONLY disallowed / non-build files
    (tmp_path / "Settings.xml").write_text(
        "<PathOfBuilding2>"
        '<Accounts lastAccountName="acct" lastToken="SECRET_TOKEN_XYZ" lastRefreshToken="SECRET_REFRESH_XYZ">'
        '<Account accountName="acct" sessionID="SECRET_SESS_999" />'
        "</Accounts>"
        "<Misc />"
        "</PathOfBuilding2>",
        encoding="utf-8",
    )
    (tmp_path / "not_pob.xml").write_text("<OtherRoot><Build level='90'/></OtherRoot>", encoding="utf-8")
    (tmp_path / "no_build_child.xml").write_text("<PathOfBuilding2><Misc /></PathOfBuilding2>", encoding="utf-8")
    (tmp_path / "broken.xml").write_text("<PathOfBuilding2><Build", encoding="utf-8")
    (tmp_path / "readme.txt").write_text("not xml", encoding="utf-8")

    res = saved_builds.list_saved_builds()
    raw_json = json.dumps(res)

    assert res["ok"] is True
    assert res["status"] == "empty"
    assert res["builds_dir_exists"] is True
    assert res["count"] == 0
    assert res["builds"] == []
    assert "Import/Export > Character Import" in res["instructions"]
    assert "SECRET_TOKEN_XYZ" not in raw_json
    assert "SECRET_REFRESH_XYZ" not in raw_json
    assert "SECRET_SESS_999" not in raw_json
    assert str(tmp_path) not in raw_json


def test_list_saved_builds_nested_and_sorted_with_utc_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))

    older = tmp_path / "Starter.xml"
    older.write_text(_minimal_valid_xml("Witch", "Infernalist", 65), encoding="utf-8")
    t1 = 1_760_000_000.0
    os.utime(older, (t1, t1))

    nested_dir = tmp_path / "League1" / "Endgame"
    nested_dir.mkdir(parents=True)
    newer = nested_dir / "BossKiller.xml"
    newer.write_text(_minimal_valid_xml("Ranger", "Deadeye", 94), encoding="utf-8")
    t2 = 1_760_003_600.0
    os.utime(newer, (t2, t2))

    # Account/settings file with a <Build> child should still be skipped
    (tmp_path / "hybrid_settings.xml").write_text(
        "<PathOfBuilding2>"
        '<Build level="99" className="Ranger" />'
        '<Accounts lastToken="LEAK_ME" />'
        "</PathOfBuilding2>",
        encoding="utf-8",
    )

    res = saved_builds.list_saved_builds()
    raw_json = json.dumps(res)

    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["source"] == "saved_snapshot"
    assert res["is_live"] is False
    assert res["count"] == 2

    first, second = res["builds"]
    assert first["name"] == "League1/Endgame/BossKiller"
    assert first["folder"] == "League1/Endgame"
    assert first["class_name"] == "Ranger"
    assert first["ascendancy_name"] == "Deadeye"
    assert first["level"] == 94
    assert first["source"] == "saved_snapshot"
    assert first["is_live"] is False
    assert first["modified_utc"] == datetime.fromtimestamp(t2, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    assert second["name"] == "Starter"
    assert second["folder"] == ""
    assert second["level"] == 65
    assert second["modified_utc"] == datetime.fromtimestamp(t1, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")

    assert "LEAK_ME" not in raw_json
    assert "<PathOfBuilding2>" not in raw_json
    assert str(tmp_path) not in raw_json


# ---------------------------------------------------------------------------
# Security: traversal, absolute paths, invalid XML, symlink/junction escapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "../Settings.xml",
        "../../outside",
        "League/../../outside",
        "../outside",
        "/etc/passwd",
        "\\Windows\\win.ini",
        "C:\\Users\\Public\\build.xml",
        "C:build.xml",
        "\\\\server\\share\\build.xml",
        "Settings",
        "Settings.xml",
        "sub/Settings.xml",
        "bad\x00name",
        "CON",
        "nested/NUL",
        "build:ads",
        ".xml",
        "./Starter",
        "sub//Starter",
    ],
)
def test_simulate_saved_build_rejects_invalid_and_traversal_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_name: str
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))
    (tmp_path / "Starter.xml").write_text(_minimal_valid_xml(), encoding="utf-8")

    # Pass a client factory that must NOT even be invoked for invalid names
    def _must_not_run() -> Any:
        raise AssertionError("PoB2 worker should not be started for invalid names")

    res = saved_builds.simulate_saved_build(bad_name, client_factory=_must_not_run)
    raw_json = json.dumps(res)

    assert res["ok"] is False
    assert res["source"] == "saved_snapshot"
    assert res["is_live"] is False
    assert "Traceback" not in raw_json
    assert str(tmp_path) not in raw_json


def test_simulate_saved_build_rejects_invalid_xml_and_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))

    (tmp_path / "wrong_root.xml").write_text("<PathOfBuilding><Build level='90'/></PathOfBuilding>", encoding="utf-8")
    (tmp_path / "no_build.xml").write_text("<PathOfBuilding2><Misc /></PathOfBuilding2>", encoding="utf-8")
    (tmp_path / "doctype.xml").write_text(
        '<!DOCTYPE foo [<!ENTITY xxe "boom">]><PathOfBuilding2><Build level="90"/></PathOfBuilding2>',
        encoding="utf-8",
    )
    (tmp_path / "with_accounts.xml").write_text(
        '<PathOfBuilding2><Build level="90"/><Accounts lastToken="TOK123"/></PathOfBuilding2>',
        encoding="utf-8",
    )
    (tmp_path / "malformed.xml").write_text("<PathOfBuilding2><Build", encoding="utf-8")

    def _must_not_run() -> Any:
        raise AssertionError("Worker should not run on invalid XML")

    for bad in ("wrong_root", "no_build", "doctype", "with_accounts", "malformed", "nonexistent"):
        res = saved_builds.simulate_saved_build(bad, client_factory=_must_not_run)
        raw_json = json.dumps(res)
        assert res["ok"] is False
        assert "TOK123" not in raw_json
        assert "Traceback" not in raw_json
        assert str(tmp_path) not in raw_json


def test_symlink_and_junction_escape_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds_dir = tmp_path / "builds"
    outside_dir = tmp_path / "outside"
    builds_dir.mkdir()
    outside_dir.mkdir()

    outside_file = outside_dir / "SecretOutside.xml"
    outside_file.write_text(_minimal_valid_xml("Shadow", "Assassin", 95), encoding="utf-8")
    (builds_dir / "SafeLocal.xml").write_text(_minimal_valid_xml("Ranger", "Deadeye", 80), encoding="utf-8")

    monkeypatch.setenv("POE2_BUILDS_DIR", str(builds_dir))

    created_escape = False

    # 1) Try directory junction on Windows (works without admin rights!)
    junction_dir = builds_dir / "escaped_dir"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_dir), str(outside_dir)],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            created_escape = True
    else:
        os.symlink(outside_dir, junction_dir, target_is_directory=True)
        created_escape = True

    # 2) Also try direct file symlink if OS permits
    symlink_file = builds_dir / "escaped_file.xml"
    file_symlink_created = False
    try:
        os.symlink(outside_file, symlink_file)
        file_symlink_created = True
        created_escape = True
    except OSError:
        file_symlink_created = False

    assert created_escape, "Expected at least a directory junction or symlink escape fixture to be created"

    listing = saved_builds.list_saved_builds()
    listed_names = [b["name"] for b in listing["builds"]]
    assert listed_names == ["SafeLocal"]

    def _must_not_run() -> Any:
        raise AssertionError("Worker must not run for escaped symlink/junction targets")

    dir_escape_res = saved_builds.simulate_saved_build("escaped_dir/SecretOutside", client_factory=_must_not_run)
    assert dir_escape_res["ok"] is False
    assert str(outside_dir) not in json.dumps(dir_escape_res)

    if file_symlink_created:
        file_escape_res = saved_builds.simulate_saved_build("escaped_file", client_factory=_must_not_run)
        assert file_escape_res["ok"] is False
        assert str(outside_file) not in json.dumps(file_escape_res)


# ---------------------------------------------------------------------------
# Live PoB2 worker simulation, reread after change, fresh build_id & optimization
# ---------------------------------------------------------------------------


def test_simulate_saved_build_live_worker_reread_and_fresh_build_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pob_client: PoB2Client
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))

    xml_v1 = _make_real_build_xml(pob_client, class_name="Deadeye", level=72, name="SnapV1", with_bow_and_skill=False)
    xml_v2 = _make_real_build_xml(pob_client, class_name="Deadeye", level=91, name="SnapV2", with_bow_and_skill=True)

    nested_dir = tmp_path / "Endgame"
    nested_dir.mkdir()
    save_file = nested_dir / "LiveSnap.xml"
    save_file.write_text(xml_v1, encoding="utf-8")
    t1 = 1_760_100_000.0
    os.utime(save_file, (t1, t1))

    sim1 = saved_builds.simulate_saved_build("Endgame/LiveSnap", client=pob_client)
    raw1 = json.dumps(sim1)
    assert sim1["ok"] is True
    assert sim1["name"] == "Endgame/LiveSnap"
    assert sim1["folder"] == "Endgame"
    assert sim1["source"] == "saved_snapshot"
    assert sim1["is_live"] is False
    assert sim1["modified_utc"].endswith("Z")
    assert sim1["stats"]["character"]["level"] == 72
    assert sim1["stats"]["character"]["ascendancy_name"] == "Deadeye"
    assert "allocated_node_ids" not in sim1["stats"]["character"]
    assert "<PathOfBuilding2>" not in raw1
    assert str(tmp_path) not in raw1
    bid1 = sim1["build_id"]
    assert isinstance(bid1, str) and bid1

    # Modify the saved build XML on disk and bump its UTC modified time
    save_file.write_text(xml_v2, encoding="utf-8")
    t2 = t1 + 120.0
    os.utime(save_file, (t2, t2))

    # Re-simulate (also verify .xml suffix & Windows backslash normalization)
    sim2 = saved_builds.simulate_saved_build("Endgame\\LiveSnap.xml", client=pob_client)
    assert sim2["ok"] is True
    assert sim2["name"] == "Endgame/LiveSnap"
    assert sim2["modified_utc"] != sim1["modified_utc"]
    assert sim2["build_id"] != bid1
    assert sim2["stats"]["character"]["level"] == 91
    assert sim2["stats"]["offense"]["combined_dps"] > 0
    assert "Weapon 1" in sim2["stats"]["equipment"]

    # Confirm the fresh build_id is immediately usable for live optimization / mutation
    bid2 = sim2["build_id"]
    mod_res = pob_client.call("set_config", build_id=bid2, config={"useFrenzyCharges": True})
    assert mod_res["stats"]["character"]["level"] == 91

    # Confirm the earlier build_id remains an isolated worker session
    old_stats = pob_client.call("get_stats", build_id=bid1)["stats"]
    assert old_stats["character"]["level"] == 72


# ---------------------------------------------------------------------------
# MCP server tools, INSTRUCTIONS, and background PoB refresh mocks
# ---------------------------------------------------------------------------


def test_mcp_instructions_cover_live_refresh_and_snapshot_semantics() -> None:
    instr = server.INSTRUCTIONS
    assert "Do not start game-file extraction when refreshing or simulating a build." in instr
    assert "refresh_pob_character" in instr
    assert "sign_in_required" in instr
    assert "saved_snapshot" in instr
    assert "simulate_saved_build" in instr
    assert "Never assume a saved build" in instr


def test_mcp_saved_build_tools_and_pob_refresh_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pob_client: PoB2Client
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))
    monkeypatch.setattr(server, "get_pob_client", lambda: pob_client)

    xml_v1 = _make_real_build_xml(pob_client, class_name="Deadeye", level=88, name="ServerSnap", with_bow_and_skill=True)
    (tmp_path / "ServerSnap.xml").write_text(xml_v1, encoding="utf-8")

    listed = server.list_saved_builds()
    assert listed["count"] == 1
    assert listed["builds"][0]["name"] == "ServerSnap"

    sim = server.simulate_saved_build("ServerSnap")
    assert sim["ok"] is True
    assert sim["stats"]["character"]["level"] == 88
    assert "allocated_node_ids" not in sim["stats"]["character"]

    # Mock sibling poe2_mcp.pob_refresh module
    calls: list[tuple[str, str]] = []
    fake_mod = types.ModuleType("poe2_mcp.pob_refresh")

    def _fake_run(action: str, name: str = "") -> dict[str, Any]:
        calls.append((action, name))
        if action == "probe":
            return {"ok": True, "status": "sign_in_required", "sign_in_required": True, "token": "SHOULD_STRIP"}
        if action == "login":
            return {"ok": True, "status": "signed_in", "sessionID": "SHOULD_STRIP"}
        if action == "list":
            return {"ok": True, "characters": [{"name": "HeroOne", "level": 92}]}
        if action == "refresh":
            if name == "NeedsAuth":
                return {"ok": False, "status": "sign_in_required", "sign_in_required": True}
            if name == "MissingBuildId":
                return {"ok": True, "character": name, "stats": {"character": {"level": 90}}}
            if name == "MissingStats":
                return {"ok": True, "character": name, "build_id": "live_build_no_stats"}
            return {
                "ok": True,
                "character": name,
                "build_id": "live_build_123",
                "xml": "<PathOfBuilding2><Build/></PathOfBuilding2>",
                "stats": {
                    "character": {
                        "class_name": "Ranger",
                        "ascendancy_name": "Deadeye",
                        "level": 92,
                        "allocated_node_ids": [1, 2, 3, 4],
                        "token": "SHOULD_STRIP",
                    },
                    "offense": {"combined_dps": 123456.0},
                    "defense": {"life": 3500},
                    "attributes": {"str": 50, "dex": 250, "int": 80},
                    "skills": [],
                    "equipment": {},
                    "warnings": [],
                },
            }
        raise AssertionError(f"Unexpected action: {action}")

    fake_mod.run = _fake_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "poe2_mcp.pob_refresh", fake_mod)

    st = server.pob_status()
    assert st["status"] == "sign_in_required"
    assert "token" not in st

    lg = server.pob_login()
    assert lg["status"] == "signed_in"
    assert "sessionID" not in lg

    ch = server.list_pob_characters()
    assert ch["characters"][0]["name"] == "HeroOne"

    # Refresh returning full stats -> compacted & xml stripped
    rf = server.refresh_pob_character("HeroOne")
    assert rf["ok"] is True
    assert rf["build_id"] == "live_build_123"
    assert rf["stats"]["offense"]["combined_dps"] == 123456.0
    assert "allocated_node_ids" not in rf["stats"]["character"]
    assert "token" not in rf["stats"]["character"]
    assert "128" in server.refresh_pob_character("x" * 129)["error"]
    assert "xml" not in rf

    # Refresh missing build_id or missing stats -> fail closed
    rf_no_bid = server.refresh_pob_character("MissingBuildId")
    assert rf_no_bid["ok"] is False
    assert rf_no_bid["action"] == "refresh"
    assert "build_id" in rf_no_bid["error"]

    rf_no_stats = server.refresh_pob_character("MissingStats")
    assert rf_no_stats["ok"] is False
    assert rf_no_stats["action"] == "refresh"
    assert "stats" in rf_no_stats["error"]

    # Refresh returning sign_in_required -> passed through cleanly
    rf_auth = server.refresh_pob_character("NeedsAuth")
    assert rf_auth["ok"] is False
    assert rf_auth["sign_in_required"] is True

    assert calls == [
        ("probe", ""),
        ("login", ""),
        ("list", ""),
        ("refresh", "HeroOne"),
        ("refresh", "MissingBuildId"),
        ("refresh", "MissingStats"),
        ("refresh", "NeedsAuth"),
    ]


def test_pob_refresh_missing_module_fails_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "poe2_mcp.pob_refresh", raising=False)

    orig_import = saved_builds.importlib.import_module

    def _raise_missing(mod_name: str, *args: Any, **kwargs: Any) -> Any:
        if mod_name == "poe2_mcp.pob_refresh":
            raise ModuleNotFoundError("No module named 'poe2_mcp.pob_refresh'", name="poe2_mcp.pob_refresh")
        return orig_import(mod_name, *args, **kwargs)

    monkeypatch.setattr(saved_builds.importlib, "import_module", _raise_missing)

    res = server.pob_status()
    assert res["ok"] is False
    assert res["action"] == "probe"
    assert "Traceback" not in json.dumps(res)


# ---------------------------------------------------------------------------
# CLI commands: poe2-tc saves, simulate-save, pob probe|login|list|refresh
# ---------------------------------------------------------------------------


def test_cli_saves_and_simulate_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pob_client: PoB2Client,
) -> None:
    monkeypatch.setenv("POE2_BUILDS_DIR", str(tmp_path))
    xml_v1 = _make_real_build_xml(pob_client, class_name="Deadeye", level=83, name="CliSnap", with_bow_and_skill=True)
    (tmp_path / "CliSnap.xml").write_text(xml_v1, encoding="utf-8")

    # Avoid closing the shared module fixture when cli calls PoB2Client()
    class _SharedClientProxy:
        def call(self, action: str, **params: Any) -> dict[str, Any]:
            return pob_client.call(action, **params)

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli, "PoB2Client", _SharedClientProxy)

    cli.main(["saves"])
    saves_out = json.loads(capsys.readouterr().out)
    assert saves_out["count"] == 1
    assert saves_out["builds"][0]["name"] == "CliSnap"

    cli.main(["simulate-save", "CliSnap"])
    sim_out = json.loads(capsys.readouterr().out)
    assert sim_out["ok"] is True
    assert sim_out["build_id"]
    assert sim_out["stats"]["character"]["level"] == 83
    assert "allocated_node_ids" not in sim_out["stats"]["character"]

    # Invalid input exits cleanly with code 1 and JSON (no traceback)
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["simulate-save", "../Settings.xml"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    err_out = json.loads(captured.out)
    assert err_out["ok"] is False
    assert "Traceback" not in captured.err


def test_cli_pob_commands_mocked(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[tuple[str, str]] = []
    fake_mod = types.ModuleType("poe2_mcp.pob_refresh")

    def _fake_run(action: str, name: str = "") -> dict[str, Any]:
        seen.append((action, name))
        if action == "refresh":
            return {
                "ok": True,
                "character": name,
                "build_id": "cli_live_1",
                "stats": {
                    "character": {"class_name": "Shadow", "level": 90, "allocated_node_ids": [10, 20]},
                    "offense": {"combined_dps": 50000.0},
                    "defense": {"life": 2800},
                    "attributes": {},
                    "skills": [],
                    "equipment": {},
                    "warnings": [],
                },
            }
        return {"ok": True, "action": action}

    fake_mod.run = _fake_run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "poe2_mcp.pob_refresh", fake_mod)

    for argv in (["pob", "probe"], ["pob", "login"], ["pob", "list"], ["pob", "refresh", "ShadowMain"]):
        cli.main(argv)
        data = json.loads(capsys.readouterr().out)
        assert data["ok"] is True
        if argv[1] == "refresh":
            assert data["build_id"] == "cli_live_1"
            assert "allocated_node_ids" not in data["stats"]["character"]

    assert seen == [
        ("probe", ""),
        ("login", ""),
        ("list", ""),
        ("refresh", "ShadowMain"),
    ]

    # Missing NAME on refresh exits cleanly with code 1 and no traceback
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["pob", "refresh"])
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    err_out = json.loads(captured.out)
    assert err_out["ok"] is False
    assert "Traceback" not in captured.err
