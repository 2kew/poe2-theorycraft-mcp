"""Unit tests and real isolated Windows probe test for ``poe2_mcp.pob_refresh``."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import types
from typing import Any

import pytest

from poe2_mcp import pob_refresh
from poe2_mcp.config import POB2_DIR
from poe2_mcp.pob_refresh import LaunchOutcome


def _make_fake_vendor_repo(root: Path, *, with_git: bool = True) -> Path:
    """Create a minimal fake vendored PoB2 tree with tracked + untracked/forbidden files."""
    repo = root / "vendor_pob2"
    (repo / "runtime" / "SimpleGraphic").mkdir(parents=True)
    (repo / "src" / "Modules").mkdir(parents=True)
    (repo / "src" / "Export").mkdir(parents=True)
    (repo / "src" / "Builds").mkdir(parents=True)

    (repo / "runtime" / pob_refresh.POB_EXE_SOURCE_NAME).write_bytes(b"FAKE_EXE")
    (repo / "runtime" / "lua51.dll").write_bytes(b"FAKE_DLL")
    (repo / "runtime" / "SimpleGraphic" / "font.tga").write_bytes(b"FONT")
    (repo / "src" / "Launch.lua").write_text("#@ SimpleGraphic\nlaunch = {}\n", encoding="utf-8")
    (repo / "src" / "Modules" / "Main.lua").write_text("main = {}\n", encoding="utf-8")
    (repo / "src" / "Export" / "DatView.lua").write_text("-- export tool\n", encoding="utf-8")

    if with_git:
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "add", "runtime", "src"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=str(repo),
            check=True,
            capture_output=True,
        )

    # Add untracked / forbidden user artifacts that must NEVER be copied.
    (repo / "src" / "Settings.xml").write_text("<PathOfBuilding2><Accounts lastToken='SECRET'/></PathOfBuilding2>", encoding="utf-8")
    (repo / "src" / "poe_api_response.json").write_text('{"token":"SECRET"}', encoding="utf-8")
    (repo / "src" / "Builds" / "Private.xml").write_text("<PathOfBuilding2/>", encoding="utf-8")
    (repo / "runtime" / "installed.cfg").write_text("1", encoding="utf-8")
    (repo / "src" / "manifest.xml").write_text("<PoBVersion/>", encoding="utf-8")
    (repo / "runtime" / "untracked_runtime_extra.txt").write_text("do not copy", encoding="utf-8")
    return repo


def _make_fake_addon(root: Path, body: str = "-- test addon\n") -> Path:
    addon = root / "pob_refresh.lua"
    addon.write_text(body, encoding="utf-8")
    return addon


def test_ensure_portable_pob_stages_tracked_only_and_renames_exe(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=True)
    addon = _make_fake_addon(tmp_path, "local _tc_addon = true\n")
    portable = tmp_path / "PoBPortable"

    vendor_launch_before = (repo / "src" / "Launch.lua").read_text(encoding="utf-8")

    exe_path = pob_refresh.ensure_portable_pob(
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
    )

    assert exe_path == (portable / pob_refresh.POB_EXE_NAME).resolve()
    assert exe_path.is_file()
    assert not (portable / pob_refresh.POB_EXE_SOURCE_NAME).exists()
    assert (portable / "lua51.dll").is_file()
    assert (portable / "SimpleGraphic" / "font.tga").is_file()
    assert (portable / "Modules" / "Main.lua").is_file()

    # Omitted Export, untracked files, settings, builds, and non-portable markers.
    assert not (portable / "Export").exists()
    assert not (portable / "Settings.xml").exists()
    assert not (portable / "poe_api_response.json").exists()
    assert not (portable / "Builds").exists()
    assert not (portable / "installed.cfg").exists()
    assert not (portable / "manifest.xml").exists()
    assert not (portable / "untracked_runtime_extra.txt").exists()

    # Launch.lua has vendor header + addon appended exactly once, vendor Launch.lua untouched.
    staged_launch = (portable / "Launch.lua").read_text(encoding="utf-8")
    assert staged_launch.startswith("#@ SimpleGraphic")
    assert staged_launch.count(pob_refresh.ADDON_BEGIN_MARKER) == 1
    assert "local _tc_addon = true" in staged_launch
    assert (repo / "src" / "Launch.lua").read_text(encoding="utf-8") == vendor_launch_before

    # Re-running staging is idempotent and does not duplicate the addon.
    pob_refresh.ensure_portable_pob(portable_dir=portable, pob2_dir=repo, addon_path=addon)
    staged_launch_2 = (portable / "Launch.lua").read_text(encoding="utf-8")
    assert staged_launch_2 == staged_launch


def test_preserves_portable_settings_and_builds_across_calls(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"
    portable.mkdir(parents=True)

    sentinel_settings = "<PathOfBuilding2><Misc custom='keep-me'/></PathOfBuilding2>"
    settings_file = portable / "Settings.xml"
    settings_file.write_text(sentinel_settings, encoding="utf-8")
    (portable / "Builds").mkdir()
    saved_build = portable / "Builds" / "Existing.xml"
    saved_build.write_text("<PathOfBuilding2/>", encoding="utf-8")
    # Also ensure stray non-portable marker is removed without touching Settings.xml.
    (portable / "installed.cfg").write_text("stale", encoding="utf-8")

    def fake_launcher(
        exe_path: Path,
        cwd: Path,
        *,
        action: str,
        character_name: str,
        timeout_s: float,
    ) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": True, "sign_in_required": False}),
            encoding="utf-8",
        )
        (cwd / pob_refresh.API_RESPONSE_FILENAME).write_text('{"raw":"secret"}', encoding="utf-8")
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=fake_launcher,
    )

    assert res["ok"] is True
    assert res["signed_in"] is True
    assert settings_file.read_text(encoding="utf-8") == sentinel_settings
    assert saved_build.is_file()
    assert not (portable / "installed.cfg").exists()
    assert not (portable / pob_refresh.RESULT_FILENAME).exists()
    assert not (portable / pob_refresh.API_RESPONSE_FILENAME).exists()


def test_staging_io_failure_omits_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_copy(*args, **kwargs):
        raise PermissionError("private-folder-name")

    monkeypatch.setattr(pob_refresh, "ensure_portable_pob", fail_copy)
    result = pob_refresh._run_impl("probe", portable_dir=tmp_path, launcher=fail_copy)
    assert result["error"] == "portable_io_error"
    assert "private-folder-name" not in str(result)


def test_missing_addon_returns_safe_error(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    portable = tmp_path / "PoBPortable"
    missing_addon = tmp_path / "does_not_exist.lua"

    res = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=missing_addon,
        launcher=lambda *a, **k: LaunchOutcome(0, False, True),
    )

    assert res["ok"] is False
    assert res["error"] == "addon_missing"
    assert res["action"] == "probe"


def test_validate_action_and_name() -> None:
    with pytest.raises(ValueError):
        pob_refresh.run("bogus")
    with pytest.raises(ValueError):
        pob_refresh.run("refresh", "")
    with pytest.raises(ValueError):
        pob_refresh.run("refresh", "   ")
    with pytest.raises(ValueError):
        pob_refresh.run("refresh", "Bad\nName")


def test_probe_sign_in_required_directs_to_pob_login_and_strips_extras(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"

    def fake_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps(
                {
                    "ok": True,
                    "sign_in_required": True,
                    "account": "LEAK_ACCOUNT",
                    "token": "LEAK_TOKEN",
                }
            ),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=fake_launcher,
    )

    assert res["ok"] is True
    assert res["action"] == "probe"
    assert res["signed_in"] is False
    assert res["sign_in_required"] is True
    assert res["next_action"] == "pob_login"
    assert "pob_login" in res["message"]
    assert res["source"] == pob_refresh.SOURCE_TAG
    serialized = json.dumps(res)
    assert "LEAK_ACCOUNT" not in serialized
    assert "LEAK_TOKEN" not in serialized


def test_list_sanitizes_characters_and_handles_sign_in_required(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"

    def list_ok_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps(
                {
                    "ok": True,
                    "accountName": "SECRET_ACC#1234",
                    "characters": [
                        {
                            "name": "ShadowMain",
                            "level": 92,
                            "class": "Assassin",
                            "league": "Standard",
                            "account": "SECRET_ACC",
                            "sessionId": "SECRET_SESS",
                        },
                        {
                            "name": "Alt\nMonk",
                            "level": "70",
                            "className": "Invoker",
                            "league": "Dawn",
                        },
                        {"level": 10},  # Missing name -> dropped
                    ],
                }
            ),
            encoding="utf-8",
        )
        (cwd / pob_refresh.API_RESPONSE_FILENAME).write_text('{"secret":"raw"}', encoding="utf-8")
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res = pob_refresh._run_impl(
        "list",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=list_ok_launcher,
    )

    assert res["ok"] is True
    assert res["action"] == "list"
    assert res["sign_in_required"] is False
    assert res["count"] == 2
    assert res["characters"] == [
        {"name": "ShadowMain", "level": 92, "class": "Assassin", "league": "Standard"},
        {"name": "Alt Monk", "level": 70, "class": "Invoker", "league": "Dawn"},
    ]
    serialized = json.dumps(res)
    assert "SECRET_ACC" not in serialized
    assert "SECRET_SESS" not in serialized
    assert not (portable / pob_refresh.API_RESPONSE_FILENAME).exists()

    def list_auth_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": False, "error": "sign_in_required"}),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res_auth = pob_refresh._run_impl(
        "list",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=list_auth_launcher,
    )
    assert res_auth["ok"] is False
    assert res_auth["error"] == "sign_in_required"
    assert res_auth["sign_in_required"] is True
    assert res_auth["next_action"] == "pob_login"
    assert "pob_login" in res_auth["message"]


def test_login_success_and_incomplete(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"

    def login_ok(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": True, "sign_in_required": False, "token": "TOP_SECRET"}),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=False)

    res_ok = pob_refresh._run_impl(
        "login",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=login_ok,
    )
    assert res_ok["ok"] is True
    assert res_ok["signed_in"] is True
    assert res_ok["sign_in_required"] is False
    assert "TOP_SECRET" not in json.dumps(res_ok)

    def login_still_required(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": True, "sign_in_required": True}),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=False)

    res_req = pob_refresh._run_impl(
        "login",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=login_still_required,
    )
    assert res_req["ok"] is False
    assert res_req["error"] == "sign_in_required"
    assert res_req["next_action"] == "pob_login"


def test_refresh_imports_build_and_strips_xml_and_credentials(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"

    sample_xml = '<?xml version="1.0" encoding="UTF-8"?><PathOfBuilding2><Build level="88"/></PathOfBuilding2>'
    captured_calls: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def call(self, action: str, **kwargs: Any) -> dict[str, Any]:
            captured_calls.append((action, kwargs))
            return {
                "build_id": "build_refreshed_01",
                "xml": sample_xml,
                "pob_code": "SHOULD_NOT_APPEAR",
                "account": "SHOULD_NOT_APPEAR_ACC",
                "stats": {
                    "character": {
                        "level": 88,
                        "class": "Ranger",
                        "allocated_node_ids": [101, 102],
                        "account_name": "LEAK_IN_CHAR",
                        "token": "LEAK_TOK",
                    },
                    "offense": {"total_dps": 123456.0},
                    "defense": {"life": 2800},
                    "attributes": {"dex": 210},
                    "skills": [],
                    "equipment": {},
                    "warnings": [],
                    "raw_xml": "<LEAK/>",
                },
            }

    def refresh_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        assert kwargs["action"] == "refresh"
        assert kwargs["character_name"] == "MyDeadeye"
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": True, "accountName": "LEAK_RESULT_ACC"}),
            encoding="utf-8",
        )
        (cwd / pob_refresh.BUILD_XML_FILENAME).write_text(sample_xml, encoding="utf-8")
        (cwd / pob_refresh.API_RESPONSE_FILENAME).write_text(
            '{"access_token":"LEAK_RAW_API"}',
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res = pob_refresh._run_impl(
        "refresh",
        "MyDeadeye",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=refresh_launcher,
        client_getter=lambda: FakeClient(),
    )

    assert len(captured_calls) == 1
    assert captured_calls[0][0] == "import_build"
    assert captured_calls[0][1]["code_or_xml"] == sample_xml
    assert captured_calls[0][1]["name"] == "MyDeadeye"

    assert res["ok"] is True
    assert res["action"] == "refresh"
    assert res["character"] == "MyDeadeye"
    assert res["build_id"] == "build_refreshed_01"
    assert res["source"] == pob_refresh.SOURCE_TAG
    assert res["timestamp"].endswith("Z")
    assert res["stats"]["offense"]["total_dps"] == 123456.0
    assert res["stats"]["character"] == {"level": 88, "class": "Ranger"}

    serialized = json.dumps(res)
    for forbidden in (
        "PathOfBuilding2",
        "SHOULD_NOT_APPEAR",
        "LEAK_IN_CHAR",
        "LEAK_TOK",
        "LEAK_RESULT_ACC",
        "LEAK_RAW_API",
        "allocated_node_ids",
        "raw_xml",
    ):
        assert forbidden not in serialized

    # Known outputs cleaned up completely.
    for fn in pob_refresh.KNOWN_OUTPUT_FILES:
        assert not (portable / fn).exists()


def test_stale_outputs_removed_before_launch_and_failure_modes(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"
    portable.mkdir(parents=True)

    # Plant stale outputs from an earlier run.
    (portable / pob_refresh.RESULT_FILENAME).write_text(
        json.dumps({"ok": True, "sign_in_required": False}),
        encoding="utf-8",
    )
    (portable / pob_refresh.BUILD_XML_FILENAME).write_text("<PathOfBuilding2/>", encoding="utf-8")
    (portable / pob_refresh.API_RESPONSE_FILENAME).write_text('{"stale":true}', encoding="utf-8")

    # Launcher crashes without writing new files -> stale result MUST NOT be read.
    def crash_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        for fn in pob_refresh.KNOWN_OUTPUT_FILES:
            assert not (cwd / fn).exists()
        return LaunchOutcome(exit_code=1, timed_out=False, used_private_desktop=True)

    res_crash = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=crash_launcher,
    )
    assert res_crash["ok"] is False
    assert res_crash["error"] == "pob_crashed"

    # Timeout cleans up partial outputs.
    def timeout_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text('{"ok":true}', encoding="utf-8")
        (cwd / pob_refresh.API_RESPONSE_FILENAME).write_text('{"secret":"1"}', encoding="utf-8")
        return LaunchOutcome(exit_code=None, timed_out=True, used_private_desktop=True)

    res_to = pob_refresh._run_impl(
        "list",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        timeout_s=5.0,
        launcher=timeout_launcher,
    )
    assert res_to["ok"] is False
    assert res_to["error"] == "timeout"
    for fn in pob_refresh.KNOWN_OUTPUT_FILES:
        assert not (portable / fn).exists()

    # Partial failure: refresh ok:true without tc-build.xml.
    def missing_xml_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text('{"ok":true}', encoding="utf-8")
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res_noxml = pob_refresh._run_impl(
        "refresh",
        "Hero",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=missing_xml_launcher,
    )
    assert res_noxml["ok"] is False
    assert res_noxml["error"] == "missing_build_xml"

    # Corrupt JSON.
    def bad_json_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text("{not-json", encoding="utf-8")
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res_bad = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=bad_json_launcher,
    )
    assert res_bad["ok"] is False
    assert res_bad["error"] == "invalid_result"

    # Unsafe verbose Lua error string gets sanitized to generic safe code.
    def unsafe_err_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": False, "error": "Bearer SUPER_SECRET_TOKEN stack trace!"}),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    res_err = pob_refresh._run_impl(
        "list",
        portable_dir=portable,
        pob2_dir=repo,
        addon_path=addon,
        launcher=unsafe_err_launcher,
    )
    assert res_err["ok"] is False
    assert res_err["error"] == "pob_error"
    assert "SUPER_SECRET_TOKEN" not in json.dumps(res_err)


def test_concurrent_invocation_rejected(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"

    entered = threading.Event()
    release = threading.Event()
    first_result: dict[str, Any] = {}

    def slow_launcher(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        entered.set()
        release.wait(timeout=5.0)
        (cwd / pob_refresh.RESULT_FILENAME).write_text(
            json.dumps({"ok": True, "sign_in_required": False}),
            encoding="utf-8",
        )
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    def worker() -> None:
        first_result.update(
            pob_refresh._run_impl(
                "probe",
                portable_dir=portable,
                pob2_dir=repo,
                addon_path=addon,
                launcher=slow_launcher,
            )
        )

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert entered.wait(timeout=5.0)
        second = pob_refresh._run_impl(
            "probe",
            portable_dir=portable,
            pob2_dir=repo,
            addon_path=addon,
            launcher=lambda *a, **k: LaunchOutcome(0, False, True),
        )
        assert second["ok"] is False
        assert second["error"] == "already_running"
    finally:
        release.set()
        t.join(timeout=5.0)

    assert first_result.get("ok") is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only lock check")
def test_cross_process_lock_rejected(tmp_path: Path) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"
    portable.mkdir(parents=True)
    lock_file = portable / pob_refresh.LOCK_FILENAME

    # Hold the OS lock in a child Python process until stdin closes.
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import msvcrt, os, sys; "
                "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR); "
                "os.write(fd, b'1'); os.lseek(fd, 0, os.SEEK_SET); "
                "msvcrt.locking(fd, msvcrt.LK_NBLCK, 1); "
                "print('LOCKED', flush=True); "
                "sys.stdin.read()"
            ),
            str(lock_file),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        res = pob_refresh._run_impl(
            "probe",
            portable_dir=portable,
            pob2_dir=repo,
            addon_path=addon,
            launcher=lambda *a, **k: LaunchOutcome(0, False, True),
        )
        assert res["ok"] is False
        assert res["error"] == "already_running"
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=5.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only launcher test")
def test_windows_launcher_desktop_and_env_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portable = tmp_path / "PoBPortable"
    portable.mkdir()
    exe = portable / pob_refresh.POB_EXE_NAME
    exe.write_bytes(b"EXE")

    calls: dict[str, Any] = {
        "create_desktop": [],
        "switch_desktop_called": False,
        "close_desktop": 0,
        "create_process": [],
        "job_assigned": 0,
        "resumed": 0,
    }

    class FakeDesktop:
        def CloseDesktop(self) -> None:
            calls["close_desktop"] += 1

    class FakeStartupInfo:
        def __init__(self) -> None:
            self.lpDesktop: str | None = None
            self.dwFlags: int = 0
            self.wShowWindow: int = 0

    fake_win32service = types.SimpleNamespace(
        UOI_NAME=2,
        CreateDesktop=lambda name, flags, access, sa: (
            calls["create_desktop"].append(name) or FakeDesktop()
        ),
        SwitchDesktop=lambda *a: calls.__setitem__("switch_desktop_called", True),
        GetProcessWindowStation=lambda: "WINSTA",
        GetUserObjectInformation=lambda h, idx: "WinSta0",
    )
    fake_win32process = types.SimpleNamespace(
        STARTUPINFO=FakeStartupInfo,
        CreateProcess=lambda app, cmd, pa, ta, inherit, flags, env, cwd, si: (
            calls["create_process"].append(
                {"app": app, "cmd": cmd, "flags": flags, "env": dict(env), "cwd": cwd, "si": si}
            )
            or ("HPROC", "HTHREAD", 1234, 5678)
        ),
        ResumeThread=lambda ht: calls.__setitem__("resumed", calls["resumed"] + 1),
        GetExitCodeProcess=lambda hp: 0,
        TerminateProcess=lambda hp, code: None,
    )
    fake_win32job = types.SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        CreateJobObject=lambda sa, name: "HJOB",
        QueryInformationJobObject=lambda hj, cls: {"BasicLimitInformation": {"LimitFlags": 0}},
        SetInformationJobObject=lambda hj, cls, info: None,
        AssignProcessToJobObject=lambda hj, hp: calls.__setitem__(
            "job_assigned", calls["job_assigned"] + 1
        ),
        TerminateJobObject=lambda hj, code: None,
    )
    fake_win32event = types.SimpleNamespace(
        WAIT_OBJECT_0=0,
        WaitForSingleObject=lambda hp, ms: 0,
    )
    fake_win32api = types.SimpleNamespace(CloseHandle=lambda h: None)
    fake_win32con = types.SimpleNamespace(
        STARTF_USESHOWWINDOW=1,
        SW_HIDE=0,
        MAXIMUM_ALLOWED=0x02000000,
        CREATE_NEW_PROCESS_GROUP=0x200,
        CREATE_UNICODE_ENVIRONMENT=0x400,
        CREATE_SUSPENDED=0x4,
    )
    fake_pywintypes = types.SimpleNamespace(error=RuntimeError)

    monkeypatch.setitem(sys.modules, "win32service", fake_win32service)
    monkeypatch.setitem(sys.modules, "win32process", fake_win32process)
    monkeypatch.setitem(sys.modules, "win32job", fake_win32job)
    monkeypatch.setitem(sys.modules, "win32event", fake_win32event)
    monkeypatch.setitem(sys.modules, "win32api", fake_win32api)
    monkeypatch.setitem(sys.modules, "win32con", fake_win32con)
    monkeypatch.setitem(sys.modules, "pywintypes", fake_pywintypes)
    monkeypatch.setenv("POE2_POB_CHARACTER", "STALE_ENV_CHAR")
    monkeypatch.setenv("PRIVATE_HOST_SECRET", "never pass to PoB")
    monkeypatch.setenv("NO_PROXY", "localhost")

    # Non-login (refresh): private desktop, SW_HIDE, Job Object, POE2_POB_CHARACTER set.
    out_refresh = pob_refresh._launch_portable_pob(
        exe, portable, action="refresh", character_name="TargetChar", timeout_s=5.0
    )
    assert out_refresh.used_private_desktop is True
    assert len(calls["create_desktop"]) == 1
    assert calls["switch_desktop_called"] is False
    assert calls["close_desktop"] == 1
    assert calls["job_assigned"] == 1
    assert calls["resumed"] == 1
    cp_refresh = calls["create_process"][0]
    assert cp_refresh["cwd"] == str(portable.resolve())
    assert cp_refresh["app"] == str(exe.resolve())
    assert cp_refresh["si"].lpDesktop.startswith("WinSta0\\PoE2TC_")
    assert cp_refresh["si"].wShowWindow == 0  # SW_HIDE
    assert cp_refresh["env"]["POE2_POB_ACTION"] == "refresh"
    assert cp_refresh["env"]["POE2_POB_CHARACTER"] == "TargetChar"
    assert "PRIVATE_HOST_SECRET" not in cp_refresh["env"]
    assert cp_refresh["env"]["NO_PROXY"] == "localhost"

    # Login: NO private desktop, NO job object, SW_HIDE, POE2_POB_CHARACTER removed.
    out_login = pob_refresh._launch_portable_pob(
        exe, portable, action="login", character_name="", timeout_s=5.0
    )
    assert out_login.used_private_desktop is False
    assert len(calls["create_desktop"]) == 1  # unchanged
    assert calls["job_assigned"] == 1  # unchanged
    cp_login = calls["create_process"][1]
    assert cp_login["si"].lpDesktop is None
    assert cp_login["si"].wShowWindow == 0  # SW_HIDE
    assert cp_login["env"]["POE2_POB_ACTION"] == "login"
    assert "POE2_POB_CHARACTER" not in cp_login["env"]
    assert "PRIVATE_HOST_SECRET" not in cp_login["env"]

    def fail_job(*args):
        raise OSError("cannot isolate")

    monkeypatch.setattr(fake_win32job, "AssignProcessToJobObject", fail_job)
    with pytest.raises(pob_refresh._StagingError, match="Could not run"):
        pob_refresh._launch_portable_pob(exe, portable, action="list", character_name="", timeout_s=5)
    assert calls["resumed"] == 1  # failed process never resumed

    monkeypatch.setattr(fake_win32job, "CreateJobObject", fail_job)
    with pytest.raises(pob_refresh._StagingError, match="Could not create"):
        pob_refresh._launch_portable_pob(exe, portable, action="probe", character_name="", timeout_s=5)
    assert len(calls["create_process"]) == 3


def test_get_portable_dir_uses_localappdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert pob_refresh.get_portable_dir() == (tmp_path / "PoE2Theorycraft" / "PoBPortable").resolve()


def test_public_run_entrypoint_wiring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(pob_refresh, "POB2_DIR", repo)
    monkeypatch.setattr(pob_refresh, "get_addon_path", lambda: addon)

    sample_xml = "<PathOfBuilding2><Build level='75'/></PathOfBuilding2>"
    client_calls: list[tuple[str, dict[str, Any]]] = []

    class FakeClient:
        def call(self, action: str, **kwargs: Any) -> dict[str, Any]:
            client_calls.append((action, kwargs))
            return {"build_id": "pub_bid_1", "stats": {"character": {"level": 75}}}

    def fake_launch(exe: Path, cwd: Path, **kwargs: Any) -> LaunchOutcome:
        assert cwd == (tmp_path / "PoE2Theorycraft" / "PoBPortable").resolve()
        (cwd / pob_refresh.RESULT_FILENAME).write_text('{"ok":true}', encoding="utf-8")
        (cwd / pob_refresh.BUILD_XML_FILENAME).write_text(sample_xml, encoding="utf-8")
        return LaunchOutcome(exit_code=0, timed_out=False, used_private_desktop=True)

    monkeypatch.setattr(pob_refresh, "_launch_portable_pob", fake_launch)
    monkeypatch.setattr(pob_refresh, "get_pob_client", lambda: FakeClient())

    res = pob_refresh.run("refresh", "PublicHero")
    assert res["ok"] is True
    assert res["build_id"] == "pub_bid_1"
    assert res["character"] == "PublicHero"
    assert client_calls == [("import_build", {"code_or_xml": sample_xml, "name": "PublicHero", "keep_unlinked": True})]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only launcher test")
def test_windows_launcher_fails_closed_when_private_desktop_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _make_fake_vendor_repo(tmp_path, with_git=False)
    addon = _make_fake_addon(tmp_path)
    portable = tmp_path / "PoBPortable"
    create_process_called = False

    class FakeStartupInfo:
        def __init__(self) -> None:
            self.lpDesktop: str | None = None
            self.dwFlags: int = 0
            self.wShowWindow: int = 0

    class FakeWinError(Exception):
        pass

    def fail_create_process(*a: Any) -> Any:
        nonlocal create_process_called
        create_process_called = True
        raise AssertionError("CreateProcess must not be called when private desktop creation fails")

    fake_win32service = types.SimpleNamespace(
        UOI_NAME=2,
        CreateDesktop=lambda *a: (_ for _ in ()).throw(FakeWinError("denied")),
        GetProcessWindowStation=lambda: "WINSTA",
        GetUserObjectInformation=lambda h, idx: "WinSta0",
    )
    fake_win32process = types.SimpleNamespace(
        STARTUPINFO=FakeStartupInfo,
        CreateProcess=fail_create_process,
        ResumeThread=lambda ht: None,
        GetExitCodeProcess=lambda hp: 0,
        TerminateProcess=lambda hp, code: None,
    )
    fake_win32job = types.SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        CreateJobObject=lambda sa, name: "HJOB",
        QueryInformationJobObject=lambda hj, cls: {"BasicLimitInformation": {"LimitFlags": 0}},
        SetInformationJobObject=lambda hj, cls, info: None,
        AssignProcessToJobObject=lambda hj, hp: None,
        TerminateJobObject=lambda hj, code: None,
    )
    fake_win32event = types.SimpleNamespace(
        WAIT_OBJECT_0=0,
        WaitForSingleObject=lambda hp, ms: 0,
    )
    fake_win32api = types.SimpleNamespace(CloseHandle=lambda h: None)
    fake_win32con = types.SimpleNamespace(
        STARTF_USESHOWWINDOW=1,
        SW_HIDE=0,
        MAXIMUM_ALLOWED=0x02000000,
        CREATE_NEW_PROCESS_GROUP=0x200,
        CREATE_UNICODE_ENVIRONMENT=0x400,
        CREATE_SUSPENDED=0x4,
    )
    fake_pywintypes = types.SimpleNamespace(error=FakeWinError)

    monkeypatch.setitem(sys.modules, "win32service", fake_win32service)
    monkeypatch.setitem(sys.modules, "win32process", fake_win32process)
    monkeypatch.setitem(sys.modules, "win32job", fake_win32job)
    monkeypatch.setitem(sys.modules, "win32event", fake_win32event)
    monkeypatch.setitem(sys.modules, "win32api", fake_win32api)
    monkeypatch.setitem(sys.modules, "win32con", fake_win32con)
    monkeypatch.setitem(sys.modules, "pywintypes", fake_pywintypes)

    for act, char_name in (("probe", ""), ("list", ""), ("refresh", "Hero")):
        res = pob_refresh._run_impl(
            act,
            char_name,
            portable_dir=portable,
            pob2_dir=repo,
            addon_path=addon,
            timeout_s=5.0,
        )
        assert res["ok"] is False
        assert res["error"] == "private_desktop_failed"
        assert create_process_called is False


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only launcher test")
def test_windows_launcher_timeout_terminates_job_and_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    portable = tmp_path / "PoBPortable"
    portable.mkdir()
    exe = portable / pob_refresh.POB_EXE_NAME
    exe.write_bytes(b"EXE")

    events: list[str] = []

    class FakeDesktop:
        def CloseDesktop(self) -> None:
            events.append("close_desktop")

    class FakeStartupInfo:
        def __init__(self) -> None:
            self.lpDesktop: str | None = None
            self.dwFlags: int = 0
            self.wShowWindow: int = 0

    fake_win32service = types.SimpleNamespace(
        UOI_NAME=2,
        CreateDesktop=lambda *a: FakeDesktop(),
        GetProcessWindowStation=lambda: "WINSTA",
        GetUserObjectInformation=lambda h, idx: "WinSta0",
    )
    fake_win32process = types.SimpleNamespace(
        STARTUPINFO=FakeStartupInfo,
        CreateProcess=lambda *a: ("HPROC", "HTHREAD", 1, 2),
        ResumeThread=lambda ht: events.append("resume"),
        GetExitCodeProcess=lambda hp: 0,
        TerminateProcess=lambda hp, code: events.append("term_proc"),
    )
    fake_win32job = types.SimpleNamespace(
        JobObjectExtendedLimitInformation=9,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000,
        CreateJobObject=lambda sa, name: "HJOB",
        QueryInformationJobObject=lambda hj, cls: {"BasicLimitInformation": {"LimitFlags": 0}},
        SetInformationJobObject=lambda hj, cls, info: None,
        AssignProcessToJobObject=lambda hj, hp: events.append("assign_job"),
        TerminateJobObject=lambda hj, code: events.append("term_job"),
    )
    fake_win32event = types.SimpleNamespace(
        WAIT_OBJECT_0=0,
        WaitForSingleObject=lambda hp, ms: 258,  # WAIT_TIMEOUT
    )
    fake_win32api = types.SimpleNamespace(CloseHandle=lambda h: events.append(f"close:{h}"))
    fake_win32con = types.SimpleNamespace(
        STARTF_USESHOWWINDOW=1,
        SW_HIDE=0,
        MAXIMUM_ALLOWED=0x02000000,
        CREATE_NEW_PROCESS_GROUP=0x200,
        CREATE_UNICODE_ENVIRONMENT=0x400,
        CREATE_SUSPENDED=0x4,
    )
    fake_pywintypes = types.SimpleNamespace(error=RuntimeError)

    monkeypatch.setitem(sys.modules, "win32service", fake_win32service)
    monkeypatch.setitem(sys.modules, "win32process", fake_win32process)
    monkeypatch.setitem(sys.modules, "win32job", fake_win32job)
    monkeypatch.setitem(sys.modules, "win32event", fake_win32event)
    monkeypatch.setitem(sys.modules, "win32api", fake_win32api)
    monkeypatch.setitem(sys.modules, "win32con", fake_win32con)
    monkeypatch.setitem(sys.modules, "pywintypes", fake_pywintypes)

    out = pob_refresh._launch_portable_pob(
        exe, portable, action="probe", character_name="", timeout_s=0.5
    )
    assert out.timed_out is True
    assert out.exit_code is None
    assert out.used_private_desktop is True
    assert "assign_job" in events
    assert "resume" in events
    assert "term_job" in events
    assert "term_proc" in events
    assert "close:HPROC" in events
    assert "close:HTHREAD" in events
    assert "close:HJOB" in events
    assert "close_desktop" in events


@pytest.mark.skipif(
    sys.platform != "win32" or not (POB2_DIR / "runtime" / pob_refresh.POB_EXE_SOURCE_NAME).is_file(),
    reason="Requires Windows and vendored PoB2 runtime",
)
def test_real_isolated_probe_on_private_desktop(tmp_path: Path) -> None:
    """Real end-to-end isolated PoB2 probe on a private Windows desktop using a scratch profile.

    Uses a throwaway tmp_path directory (never touching LOCALAPPDATA/PoE2Theorycraft/PoBPortable,
    installed PoB, Documents, or vendor/pob2), makes zero login/network calls, verifies
    portable standalone userPath isolation, and confirms clean exit and output cleanup.
    """
    portable = tmp_path / "PoBPortable"
    sibling_addon = pob_refresh.get_addon_path()
    if sibling_addon.is_file():
        probe_addon = sibling_addon
    else:
        probe_addon = tmp_path / "pob_refresh.lua"
        probe_addon.write_text(
            (
                "local _tc_orig_on_frame = launch.OnFrame\n"
                "local _tc_done = false\n"
                "function launch:OnFrame()\n"
                "    if _tc_orig_on_frame then\n"
                "        _tc_orig_on_frame(self)\n"
                "    end\n"
                "    if not _tc_done and self.main and self.main.userPath then\n"
                "        _tc_done = true\n"
                "        local act = os.getenv('POE2_POB_ACTION') or ''\n"
                "        local same = (GetScriptPath() == GetRuntimePath()) and (not self.installedMode)\n"
                "        local f = io.open('tc-result.json', 'w')\n"
                "        if f then\n"
                "            if act == 'probe' and same then\n"
                "                f:write('{\"ok\":true,\"sign_in_required\":true}')\n"
                "            else\n"
                "                f:write('{\"ok\":false,\"error\":\"isolation_check_failed\"}')\n"
                "            end\n"
                "            f:close()\n"
                "        end\n"
                "        Exit()\n"
                "    end\n"
                "end\n"
            ),
            encoding="utf-8",
        )

    res = pob_refresh._run_impl(
        "probe",
        portable_dir=portable,
        pob2_dir=POB2_DIR,
        addon_path=probe_addon,
        timeout_s=45.0,
    )

    assert res["ok"] is True
    assert res["action"] == "probe"
    assert res["signed_in"] is False
    assert res["sign_in_required"] is True
    assert res["next_action"] == "pob_login"
    assert res["source"] == pob_refresh.SOURCE_TAG

    # Portable mode verified: Settings.xml written strictly inside scratch portable dir,
    # non-portable markers absent, Export omitted, known outputs cleaned up.
    assert (portable / pob_refresh.POB_EXE_NAME).is_file()
    assert not (portable / pob_refresh.POB_EXE_SOURCE_NAME).exists()
    assert not (portable / "Export").exists()
    assert not (portable / "installed.cfg").exists()
    assert not (portable / "manifest.xml").exists()
    assert (portable / "Settings.xml").is_file()
    for fn in pob_refresh.KNOWN_OUTPUT_FILES:
        assert not (portable / fn).exists()


def test_import_problems_become_plain_warnings() -> None:
    notes, warnings = pob_refresh._import_problems({
        "quest_rewards": {
            "assumed": [{"quest": "Freythorn (King In The Mists)", "reward": "+30 to Spirit"}],
            "unknown_choices": ["Valley of the Titans (Medallion)"],
        },
        "dropped_items": [{
            "slot": "IncursionArmLeft", "name": "", "base": "Maligaro's Perfection",
            "mods": ["Extract an additional [Impale|Impale] on Hit"],
        }],
        "empty_main_hands": [{"set": 1, "filled": True}, {"set": 2, "filled": False}],
    })
    assert "+30 to Spirit from Freythorn (King In The Mists)" in warnings[0]
    assert "NOT counted" in warnings[0] and "Medallion" in warnings[0]
    assert "Extract an additional Impale on Hit" in warnings[1]
    assert "Weapon Set 1" in warnings[2] and "put in both sets" in warnings[2]
    assert "Weapon Set 2" in warnings[3] and "Ask the player" in warnings[3]
    assert notes["items_not_imported"][0]["name"] == "Maligaro's Perfection"
    assert pob_refresh._import_problems(None) == ({}, [])


def test_maligaros_perfection_extracts_one_more_impale() -> None:
    """The passive only says it grants the item, and PoB2 has no such item, so its line has to come from us."""
    from poe2_mcp.impale import _active_lines

    audit = {"passives": [{"line": "Grants Item: Maligaro's Perfection", "weapon_set": 0}], "items": []}
    assert ("", "Extract an additional Impale on Hit") in _active_lines(audit, 2)
    assert _active_lines({"passives": [], "items": []}, 2) == []
