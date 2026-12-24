"""Unit tests for src/poe2_mcp/pob_refresh.lua executed via PoB2's bundled LuaJIT."""

from __future__ import annotations

import faulthandler
import json
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import quest_rewards
from poe2_mcp.config import POB2_RUNTIME_DIR, WORKSPACE_ROOT
from poe2_mcp.pob_worker import LuaJITBridge


ADDON_PATH = Path(__file__).resolve().parents[1] / "src" / "poe2_mcp" / "pob_refresh.lua"
RUNTIME_LUA_DIR = POB2_RUNTIME_DIR / "lua"


def _lua_str(value: str) -> str:
    return json.dumps(value)


def _run_lua_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    env: dict[str, str],
    scenario_lua: str,
    max_frames: int = 30,
    load_twice: bool = False,
) -> dict[str, Any]:
    """Run pob_refresh.lua inside PoB2's real bundled lua51.dll + dkjson.lua."""
    monkeypatch.chdir(tmp_path)
    bridge = LuaJITBridge(POB2_RUNTIME_DIR)
    try:
        addon_path_lua = _lua_str(str(ADDON_PATH).replace("\\", "/"))
        runtime_lua_path = _lua_str((str(RUNTIME_LUA_DIR) + "/?.lua").replace("\\", "/"))

        env_entries = ", ".join(
            f"[{_lua_str(k)}] = {_lua_str(v)}" for k, v in env.items()
        )
        load_snippet = f"{quest_rewards.LUA}\nassert(loadfile({addon_path_lua}))()"
        if load_twice:
            load_snippet = f"{load_snippet}\n{load_snippet}"

        harness = f"""
package.path = {runtime_lua_path} .. ";" .. package.path
local dkjson = require("dkjson")

local _mockEnv = {{ {env_entries} }}
local _origGetenv = os.getenv
os.getenv = function(key)
    if _mockEnv[key] ~= nil then
        return _mockEnv[key]
    end
    if key == "POE2_POB_ACTION" or key == "POE2_POB_CHARACTER" then
        return nil
    end
    return _origGetenv(key)
end

_G._testTimeMs = 1000
function GetTime()
    return _G._testTimeMs
end

_G._testLog = {{
    exited = false,
    exitCount = 0,
    authClicks = 0,
    downloadListCalls = 0,
    downloadCharCalls = 0,
    selectedCharName = nil,
    selectedLeagueLabel = nil,
    importOrder = {{}},
    saveDbArgs = {{}},
    setModeCalls = {{}},
    resetModFlagsCalls = 0,
    origOnFrameCalls = 0,
}}

function Exit()
    _G._testLog.exited = true
    _G._testLog.exitCount = _G._testLog.exitCount + 1
end

local function makeBuild(opts)
    opts = opts or {{}}
    local allChars = opts.characters or {{
        {{ name = "AlphaRanger", level = 82, class = "Deadeye", league = "Standard" }},
        {{ name = "ZetaShadow", level = 91, class = "Infiltrator", league = "Dawn" }},
    }}
    local importTab = nil
    if not opts.noImportTab then
        local controls = {{}}
        controls.authenticateButton = {{
            onClick = function()
                _G._testLog.authClicks = _G._testLog.authClicks + 1
                if opts.onAuthClick then
                    opts.onAuthClick(importTab, launch)
                end
            end,
        }}
        controls.charSelectLeague = {{
            list = {{}},
            selIndex = 1,
            selFunc = function(_, val)
                importTab:BuildCharacterList(val and val.league or nil)
            end,
        }}
        controls.charSelect = {{
            list = {{}},
            selIndex = 1,
        }}

        importTab = {{
            charImportMode = opts.initialAuthMode or "AUTHENTICATION",
            charImportStatus = opts.initialAuthStatus or "^xFF9922Not authenticated",
            controls = controls,
            lastCharList = nil,
            BuildCharacterList = function(self, league)
                local list = {{}}
                for _, ch in ipairs(self.lastCharList or {{}}) do
                    if not league or ch.league == league then
                        list[#list + 1] = {{ label = ch.name, char = ch }}
                    end
                end
                table.sort(list, function(a, b)
                    return a.char.name:lower() < b.char.name:lower()
                end)
                self.controls.charSelect.list = list
                self.controls.charSelect.selIndex = 1
            end,
            populateCharacters = function(self, chars)
                self.lastCharList = chars
                local leaguesSeen = {{}}
                local leagues = {{}}
                for _, ch in ipairs(chars) do
                    if ch.league and not leaguesSeen[ch.league] then
                        leaguesSeen[ch.league] = true
                        leagues[#leagues + 1] = ch.league
                    end
                end
                table.sort(leagues)
                local dropList = {{}}
                for _, lg in ipairs(leagues) do
                    dropList[#dropList + 1] = {{ label = lg, league = lg }}
                end
                dropList[#dropList + 1] = {{ label = "All" }}
                self.controls.charSelectLeague.list = dropList
                self.controls.charSelectLeague.selIndex = 1
                self.charImportMode = "SELECTCHAR"
                self.charImportStatus = "Character list successfully retrieved."
                local defaultLeague = dropList[1] and dropList[1].league
                self:BuildCharacterList(defaultLeague)
            end,
            DownloadCharacterList = function(self)
                _G._testLog.downloadListCalls = _G._testLog.downloadListCalls + 1
                if opts.onDownloadCharacterList then
                    opts.onDownloadCharacterList(self, launch, allChars)
                else
                    self:populateCharacters(allChars)
                end
            end,
            DownloadCharacter = function(self, callback)
                _G._testLog.downloadCharCalls = _G._testLog.downloadCharCalls + 1
                local entry = self.controls.charSelect.list[self.controls.charSelect.selIndex]
                local lgEntry = self.controls.charSelectLeague.list[self.controls.charSelectLeague.selIndex]
                _G._testLog.selectedCharName = entry and entry.char and entry.char.name or nil
                _G._testLog.selectedLeagueLabel = lgEntry and lgEntry.label or nil
                if opts.onDownloadCharacter then
                    opts.onDownloadCharacter(self, launch, entry and entry.char, callback)
                else
                    self.charImportMode = "SELECTCHAR"
                    callback({{
                        name = entry.char.name,
                        level = entry.char.level,
                        class = entry.char.class,
                        league = entry.char.league,
                        passives = {{ hashes = {{ 1, 2 }} }},
                        equipment = {{}},
                        skills = {{}},
                    }})
                end
            end,
            ImportPassiveTreeAndJewels = function(self, charData)
                _G._testLog.importOrder[#_G._testLog.importOrder + 1] = "tree:" .. tostring(charData.name)
                if opts.failOnTree then
                    error("tree boom")
                end
            end,
            ImportItemsAndSkills = function(self, charData)
                _G._testLog.importOrder[#_G._testLog.importOrder + 1] = "items:" .. tostring(charData.name)
                if opts.failOnItems then
                    error("items boom")
                end
            end,
        }}
        if opts.corruptImportTab then
            opts.corruptImportTab(importTab)
        end
    end

    local build = {{
        dbFileName = opts.dbFileName == nil and false or opts.dbFileName,
        buildName = opts.buildName or "Unnamed build",
        unsaved = true,
        abortSave = false,
        spec = {{
            CountAllocNodes = function()
                return opts.allocNodes or 0
            end,
        }},
        importTab = importTab,
        calcsTab = {{
            BuildOutput = function()
                _G._testLog.importOrder[#_G._testLog.importOrder + 1] = "calcs"
                if opts.failOnCalcs then
                    error("calcs boom")
                end
            end,
        }},
        SaveDB = function(self, arg)
            _G._testLog.saveDbArgs[#_G._testLog.saveDbArgs + 1] = arg
            if opts.saveDbFunc then
                return opts.saveDbFunc(self, arg)
            end
            return "<PathOfBuilding2><Build level=\\"91\\"/></PathOfBuilding2>"
        end,
        ResetModFlags = function(self)
            _G._testLog.resetModFlagsCalls = _G._testLog.resetModFlagsCalls + 1
            self.modFlag = false
        end,
    }}
    return build
end

function GetScriptPath() return "C:/test-portable" end
function GetRuntimePath() return "C:/test-portable" end
launch = {{
    OnInit = function(self) _G._testLog.initialized = true end,
    subScripts = {{}},
    promptMsg = nil,
    main = nil,
    OnFrame = function(self)
        _G._testLog.origOnFrameCalls = _G._testLog.origOnFrameCalls + 1
        if self.main and self.main.OnFrame then
            self.main:OnFrame()
        end
    end,
}}

local function makeMain(buildOpts, mainOpts)
    mainOpts = mainOpts or {{}}
    local m = {{
        userPath = GetScriptPath() .. "/",
        mode = mainOpts.initialMode or "BUILD",
        newMode = mainOpts.initialNewMode,
        newModeArgs = mainOpts.initialNewModeArgs,
        uniqueDB = {{ loading = mainOpts.uniqueLoading or false }},
        rareDB = {{ loading = mainOpts.rareLoading or false }},
        modes = {{
            LIST = {{}},
            BUILD = makeBuild(buildOpts),
        }},
        SetMode = function(self, mode, ...)
            local args = {{ ... }}
            _G._testLog.setModeCalls[#_G._testLog.setModeCalls + 1] = mode
            self.newMode = mode
            self.newModeArgs = args
        end,
        OnFrame = function(self)
            if self.newMode then
                self.mode = self.newMode
                self.newMode = nil
                if self.mode == "BUILD" and self.newModeArgs and self.newModeArgs[1] == false then
                    self.modes["BUILD"] = makeBuild(mainOpts.freshBuildOpts or buildOpts)
                end
            end
        end,
    }}
    return m
end

local _frameHooks = {{}}
{scenario_lua}

{load_snippet}

launch:OnInit()
for frame = 1, {max_frames} do
    if _frameHooks[frame] then
        _frameHooks[frame]()
    end
    launch:OnFrame()
    if _G._testLog.exited then
        break
    end
end

_G._testLog.finalUnsaved = launch.main
    and launch.main.modes
    and launch.main.modes["BUILD"]
    and launch.main.modes["BUILD"].unsaved
return dkjson.encode(_G._testLog)
"""
        was_enabled = faulthandler.is_enabled()
        if was_enabled:
            faulthandler.disable()
        try:
            raw_log = bridge.execute(harness, "@test_pob_refresh")
        finally:
            if was_enabled:
                faulthandler.enable()
        assert raw_log is not None
        log = json.loads(raw_log)
    finally:
        bridge.lib.lua_close(bridge.L)

    result_path = tmp_path / "tc-result.json"
    build_path = tmp_path / "tc-build.xml"
    return {
        "log": log,
        "result": json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else None,
        "result_raw": result_path.read_text(encoding="utf-8") if result_path.exists() else None,
        "build_xml": build_path.read_text(encoding="utf-8") if build_path.exists() else None,
    }


def test_noop_when_action_unset_or_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for env in ({}, {"POE2_POB_ACTION": ""}):
        out = _run_lua_scenario(
            tmp_path,
            monkeypatch,
            env=env,
            scenario_lua='launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })',
            max_frames=3,
        )
        assert out["log"]["exited"] is False
        assert out["log"]["origOnFrameCalls"] == 3
        assert out["log"]["authClicks"] == 0
        assert out["log"]["downloadListCalls"] == 0
        assert out["result"] is None
        assert out["build_xml"] is None


def test_invalid_action_and_missing_character(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_invalid = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "exec_anything"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "GETACCOUNTNAME" })',
    )
    assert out_invalid["result"] == {"ok": False, "error": "invalid_action"}
    assert out_invalid["log"]["exited"] is True
    assert out_invalid["log"]["authClicks"] == 0
    assert out_invalid["build_xml"] is None

    out_missing = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "   "},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "GETACCOUNTNAME" })',
    )
    assert out_missing["result"] == {"ok": False, "error": "missing_character"}
    assert out_missing["log"]["exited"] is True
    assert out_missing["log"]["downloadListCalls"] == 0
    assert out_missing["build_xml"] is None


@pytest.mark.parametrize("case", ["split_paths", "installed_marker", "installed_mode", "other_profile"])
def test_nonportable_launch_refused_before_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    if case == "installed_marker":
        (tmp_path / "installed.cfg").touch()
    setup = {
        "split_paths": 'function GetRuntimePath() return "C:/elsewhere" end',
        "installed_marker": "",
        "installed_mode": "_frameHooks[1] = function() launch.installedMode = true end",
        "other_profile": 'launch.main.userPath = "C:/test-portable-other/"',
    }
    out = _run_lua_scenario(
        tmp_path, monkeypatch, env={"POE2_POB_ACTION": "login"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })\n' + setup[case],
    )
    assert out["result"] == {"ok": False, "error": "isolation_check_failed"}
    assert bool(out["log"].get("initialized")) == (case in {"other_profile", "installed_mode"})
    assert out["log"]["origOnFrameCalls"] == out["log"]["authClicks"] == 0
    assert out["log"]["exited"] and out["build_xml"] is None


def test_probe_unauthenticated_and_authenticated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_need = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })',
    )
    assert out_need["result"] == {"ok": True, "sign_in_required": True}
    assert out_need["log"]["exited"] is True
    assert out_need["log"]["authClicks"] == 0
    assert out_need["log"]["downloadListCalls"] == 0
    assert out_need["build_xml"] is None

    out_ok = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.subScripts[99] = { type = "UPDATE" } -- background update check must not block
launch.main = makeMain({ initialAuthMode = "GETACCOUNTNAME", initialAuthStatus = "Authenticated" })
""",
    )
    assert out_ok["result"] == {"ok": True, "sign_in_required": False}
    assert out_ok["log"]["exited"] is True
    assert out_ok["log"]["authClicks"] == 0
    assert out_ok["log"]["downloadListCalls"] == 0


def test_probe_waits_for_async_startup_auth_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.subScripts[1] = { type = "DOWNLOAD" }
launch.subScripts[2] = { type = "UPDATE" }
launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })
_frameHooks[4] = function()
    launch.subScripts[1] = nil
    launch.main.modes.BUILD.importTab.charImportMode = "GETACCOUNTNAME"
    launch.main.modes.BUILD.importTab.charImportStatus = "Authenticated"
end
""",
    )
    assert out["result"] == {"ok": True, "sign_in_required": False}
    assert out["log"]["origOnFrameCalls"] == 4
    assert out["log"]["exited"] is True
    assert out["log"]["authClicks"] == 0
    assert out["log"]["downloadListCalls"] == 0


def test_probe_async_auth_timeout_and_missing_import_tab(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_timeout = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.subScripts[1] = { type = "DOWNLOAD" }
launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })
_frameHooks[3] = function()
    _G._testTimeMs = _G._testTimeMs + 25000
end
""",
    )
    assert out_timeout["result"] == {"ok": False, "error": "auth_check_timeout"}
    assert out_timeout["log"]["exited"] is True

    out_missing_tab = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="launch.main = makeMain({ noImportTab = true })",
    )
    assert out_missing_tab["result"] == {"ok": False, "error": "import_tab_unavailable"}
    assert out_missing_tab["log"]["exited"] is True


def test_waits_for_fresh_blank_build_and_db_loading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.main = makeMain(
    { dbFileName = "existing.xml", allocNodes = 12, initialAuthMode = "AUTHENTICATION" },
    {
        initialMode = "LIST",
        uniqueLoading = true,
        rareLoading = true,
        freshBuildOpts = { dbFileName = false, allocNodes = 0, initialAuthMode = "GETACCOUNTNAME" },
    }
)
_frameHooks[4] = function()
    launch.main.uniqueDB.loading = false
    launch.main.rareDB.loading = false
end
""",
    )
    assert out["result"] == {"ok": True, "sign_in_required": False}
    assert out["log"]["setModeCalls"] == ["BUILD"]
    assert out["log"]["origOnFrameCalls"] == 4
    assert out["log"]["exited"] is True

    # Also when already in BUILD mode but with an existing saved build file
    out_nonblank = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.main = makeMain(
    { dbFileName = "C:/old/build.xml", allocNodes = 25, initialAuthMode = "AUTHENTICATION" },
    {
        initialMode = "BUILD",
        freshBuildOpts = { dbFileName = false, allocNodes = 0, initialAuthMode = "GETACCOUNTNAME" },
    }
)
""",
    )
    assert out_nonblank["result"] == {"ok": True, "sign_in_required": False}
    assert out_nonblank["log"]["setModeCalls"] == ["BUILD"]
    assert out_nonblank["log"]["exited"] is True


def test_pob_prompt_error_and_init_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_err = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.promptMsg = "^1Fatal startup error"
""",
    )
    assert out_err["result"] == {"ok": False, "error": "pob_error"}
    assert out_err["log"]["exited"] is True

    out_to = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "probe"},
        scenario_lua="""
launch.main = nil
_frameHooks[3] = function()
    _G._testTimeMs = _G._testTimeMs + 35000
end
""",
    )
    assert out_to["result"] == {"ok": False, "error": "init_timeout"}
    assert out_to["log"]["exited"] is True


def test_login_invokes_native_authenticate_and_lists_all_leagues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "AUTHENTICATION",
    onAuthClick = function(tab, l)
        l.subScripts[10] = { type = "DOWNLOAD" }
        tab.charImportStatus = function() return "Logging in... (59) - URL copied to clipboard" end
    end,
    onDownloadCharacterList = function(tab, l, chars)
        tab.charImportMode = "DOWNLOADCHARLIST"
        tab.charImportStatus = "Retrieving character list..."
        l.subScripts[11] = { type = "DOWNLOAD" }
        _frameHooks[6] = function()
            l.subScripts[11] = nil
            tab:populateCharacters(chars)
        end
    end,
})
_frameHooks[4] = function()
    launch.subScripts[10] = nil
    local tab = launch.main.modes.BUILD.importTab
    tab.charImportMode = "GETACCOUNTNAME"
    tab.charImportStatus = "Authenticated"
    tab:DownloadCharacterList()
end
""",
    )
    assert out["result"] == {
        "ok": True,
        "characters": [
            {"name": "AlphaRanger", "level": 82, "class": "Deadeye", "league": "Standard"},
            {"name": "ZetaShadow", "level": 91, "class": "Infiltrator", "league": "Dawn"},
        ],
    }
    assert out["log"]["authClicks"] == 1
    assert out["log"]["downloadListCalls"] == 1
    assert out["log"]["exited"] is True
    assert out["build_xml"] is None


def test_login_skips_auth_button_when_already_authorized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    initialAuthStatus = "Authenticated",
})
""",
    )
    assert out["result"]["ok"] is True
    assert len(out["result"]["characters"]) == 2
    assert out["log"]["authClicks"] == 0
    assert out["log"]["downloadListCalls"] == 1
    assert out["log"]["exited"] is True


def test_login_falls_back_to_auth_button_if_cached_token_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
local attempt = 0
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    initialAuthStatus = "Authenticated",
    onDownloadCharacterList = function(tab, l, chars)
        attempt = attempt + 1
        if attempt == 1 then
            tab.charImportMode = "AUTHENTICATION"
            tab.charImportStatus = "^xFF9922Not authenticated"
        else
            tab:populateCharacters(chars)
        end
    end,
    onAuthClick = function(tab, l)
        tab.charImportMode = "GETACCOUNTNAME"
        tab.charImportStatus = "Authenticated"
        tab:DownloadCharacterList()
    end,
})
""",
    )
    assert out["result"]["ok"] is True
    assert len(out["result"]["characters"]) == 2
    assert out["log"]["authClicks"] == 1
    assert out["log"]["downloadListCalls"] == 2


def test_login_failure_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out_fail = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "AUTHENTICATION",
    onAuthClick = function(tab)
        tab.charImportStatus = "^xDD0022Authentication failed: OAuth state mismatch"
    end,
})
""",
    )
    assert out_fail["result"] == {"ok": False, "error": "auth_failed"}
    assert out_fail["log"]["authClicks"] == 1

    out_to = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "AUTHENTICATION",
    onAuthClick = function(tab)
        tab.charImportStatus = "^xDD0022Authentication failed: Timeout reached without a response"
    end,
})
""",
    )
    assert out_to["result"] == {"ok": False, "error": "auth_timeout"}

    out_hard_to = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "login"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "AUTHENTICATION",
    onAuthClick = function(tab, l)
        l.subScripts[5] = { type = "DOWNLOAD" }
        tab.charImportStatus = function() return "Logging in... (60)" end
    end,
})
_frameHooks[3] = function()
    _G._testTimeMs = _G._testTimeMs + 185000
end
""",
    )
    assert out_hard_to["result"] == {"ok": False, "error": "auth_timeout"}


def test_list_never_opens_browser_when_unauthenticated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })',
    )
    assert out["result"] == {"ok": False, "error": "sign_in_required"}
    assert out["log"]["authClicks"] == 0
    assert out["log"]["downloadListCalls"] == 0
    assert out["log"]["exited"] is True
    assert out["build_xml"] is None


def test_list_empty_characters_encodes_json_array_and_handles_http_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_empty = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab)
        tab.charImportMode = "GETACCOUNTNAME"
        tab.charImportStatus = "^xDD0022The account has no characters to import."
    end,
})
""",
    )
    assert out_empty["result"] == {"ok": True, "characters": []}
    assert '"characters":[]' in out_empty["result_raw"]

    out_private = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab)
        tab.charImportMode = "GETSESSIONID"
        tab.charImportStatus = "^xDD0022Account profile is private."
    end,
})
""",
    )
    assert out_private["result"] == {"ok": False, "error": "profile_private"}
    assert out_private["log"]["authClicks"] == 0

    out_rate = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab)
        tab.charImportMode = "GETACCOUNTNAME"
        tab.charImportStatus = function()
            return "^xDD0022Requests are being sent too fast, try again in 12 seconds."
        end
    end,
})
""",
    )
    assert out_rate["result"] == {"ok": False, "error": "rate_limited"}
    assert out_rate["log"]["authClicks"] == 0

    out_401 = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab)
        tab.charImportMode = "GETSESSIONID"
        tab.charImportStatus = "^xDD0022Sign-in is required."
    end,
})
""",
    )
    assert out_401["result"] == {"ok": False, "error": "sign_in_required"}
    assert out_401["log"]["authClicks"] == 0

    out_list_to = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "list"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab, l)
        tab.charImportMode = "DOWNLOADCHARLIST"
        l.subScripts[3] = { type = "DOWNLOAD" }
    end,
})
_frameHooks[3] = function()
    _G._testTimeMs = _G._testTimeMs + 50000
end
""",
    )
    assert out_list_to["result"] == {"ok": False, "error": "character_list_timeout"}


def test_refresh_happy_path_selects_across_all_leagues_imports_and_saves_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Default league sorted alphabetically is "Dawn" (contains ZetaShadow).
    # Request "AlphaRanger" in "Standard" to prove league is switched to "All".
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab, l, chars)
        tab.charImportMode = "DOWNLOADCHARLIST"
        l.subScripts[1] = { type = "DOWNLOAD" }
        _frameHooks[3] = function()
            l.subScripts[1] = nil
            tab:populateCharacters(chars)
        end
    end,
    onDownloadCharacter = function(tab, l, charObj, callback)
        tab.charImportMode = "IMPORTING"
        l.subScripts[2] = { type = "DOWNLOAD" }
        _frameHooks[6] = function()
            l.subScripts[2] = nil
            tab.charImportMode = "SELECTCHAR"
            callback({
                name = charObj.name,
                level = charObj.level,
                class = charObj.class,
                league = charObj.league,
                passives = { hashes = { 10, 20 } },
                equipment = {},
                skills = {},
            })
        end
    end,
})
""",
        load_twice=True,
    )
    assert out["result"] == {
        "ok": True,
        "characters": [
            {"name": "AlphaRanger", "level": 82, "class": "Deadeye", "league": "Standard"},
            {"name": "ZetaShadow", "level": 91, "class": "Infiltrator", "league": "Dawn"},
        ],
    }
    assert out["build_xml"] == '<PathOfBuilding2><Build level="91"/></PathOfBuilding2>'
    assert out["log"]["authClicks"] == 0
    assert out["log"]["downloadListCalls"] == 1
    assert out["log"]["downloadCharCalls"] == 1
    assert out["log"]["selectedLeagueLabel"] == "All"
    assert out["log"]["selectedCharName"] == "AlphaRanger"
    assert out["log"]["importOrder"] == ["tree:AlphaRanger", "calcs", "items:AlphaRanger"]
    assert out["log"]["saveDbArgs"] == ["code"]
    assert out["log"]["resetModFlagsCalls"] == 1
    assert out["log"]["finalUnsaved"] is False
    assert out["log"]["exitCount"] == 1


def test_refresh_exact_character_match_and_unauthenticated_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_unauth = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "AUTHENTICATION" })',
    )
    assert out_unauth["result"] == {"ok": False, "error": "sign_in_required"}
    assert out_unauth["log"]["authClicks"] == 0
    assert out_unauth["build_xml"] is None

    # Wrong case must NOT match
    out_wrong_case = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "alpharanger"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "GETACCOUNTNAME" })',
    )
    assert out_wrong_case["result"] == {"ok": False, "error": "character_not_found"}
    assert out_wrong_case["log"]["downloadCharCalls"] == 0
    assert out_wrong_case["build_xml"] is None

    # Substring must NOT match
    out_partial = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "Alpha"},
        scenario_lua='launch.main = makeMain({ initialAuthMode = "GETACCOUNTNAME" })',
    )
    assert out_partial["result"] == {"ok": False, "error": "character_not_found"}
    assert out_partial["log"]["downloadCharCalls"] == 0
    assert out_partial["build_xml"] is None


def test_refresh_download_import_and_save_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # DownloadCharacter fails without calling callback
    out_dl_fail = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacter = function(tab)
        tab.charImportMode = "SELECTCHAR"
        tab.charImportStatus = "^xDD0022Failed to retrieve character data, try again."
    end,
})
""",
    )
    assert out_dl_fail["result"] == {"ok": False, "error": "character_download_failed"}
    assert out_dl_fail["build_xml"] is None

    # DownloadCharacter times out
    out_dl_to = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacter = function(tab, l)
        tab.charImportMode = "IMPORTING"
        l.subScripts[7] = { type = "DOWNLOAD" }
    end,
})
_frameHooks[5] = function()
    _G._testTimeMs = _G._testTimeMs + 50000
end
""",
    )
    assert out_dl_to["result"] == {"ok": False, "error": "character_download_timeout"}
    assert out_dl_to["build_xml"] is None

    # ImportItemsAndSkills throws
    out_import_err = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    failOnItems = true,
})
""",
    )
    assert out_import_err["result"] == {"ok": False, "error": "character_import_failed"}
    assert out_import_err["build_xml"] is None

    # SaveDB returns nil
    out_save_err = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    saveDbFunc = function() return nil end,
})
""",
    )
    assert out_save_err["result"] == {"ok": False, "error": "save_build_failed"}
    assert out_save_err["build_xml"] is None

    # Refresh when account has 0 characters -> character_not_found
    out_zero = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacterList = function(tab)
        tab.charImportMode = "GETACCOUNTNAME"
        tab.charImportStatus = "^xDD0022The account has no characters to import."
    end,
})
""",
    )
    assert out_zero["result"] == {"ok": False, "error": "character_not_found"}
    assert out_zero["build_xml"] is None

    # DownloadCharacter returns auth revoked or 429
    out_revoked = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacter = function(tab)
        tab.charImportMode = "AUTHENTICATION"
        tab.charImportStatus = "^xFF9922Not authenticated"
    end,
})
""",
    )
    assert out_revoked["result"] == {"ok": False, "error": "sign_in_required"}
    assert out_revoked["log"]["authClicks"] == 0
    assert out_revoked["build_xml"] is None

    out_429 = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "AlphaRanger"},
        scenario_lua="""
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacter = function(tab)
        tab.charImportMode = "GETACCOUNTNAME"
        tab.charImportStatus = function()
            return "^xDD0022Requests are being sent too fast, try again in 5 seconds."
        end
    end,
})
""",
    )
    assert out_429["result"] == {"ok": False, "error": "rate_limited"}
    assert out_429["build_xml"] is None


def test_addon_static_safety_boundaries() -> None:
    source = ADDON_PATH.read_text(encoding="utf-8")
    forbidden_case_insensitive = [
        "authToken",
        "refreshToken",
        "lastToken",
        "lastRefreshToken",
        "tokenExpiry",
        "client_id",
        "oauth",
        "pathofexile.com",
        "main.api",
        "LaunchServer",
        "DownloadPage",
        "LaunchSubScript",
        "SaveSettings",
        "LoadSettings",
        "Settings.xml",
        "lcurl",
        "socket",
        "OpenURL",
        "loadstring",
        "dofile",
        "os.execute",
        "io.popen",
    ]
    lower = source.lower()
    for token in forbidden_case_insensitive:
        assert token.lower() not in lower, f"Forbidden token found in pob_refresh.lua: {token}"
    # Distinguish PoB's native ImportTab mode string "GETSESSIONID" from credential field access
    assert "sessionID" not in source
    assert "gameAccounts" not in source


def test_concatenated_with_vendor_launch_lua_compiles_in_luajit() -> None:
    """Verify Launch.lua + pob_refresh.lua compiles cleanly in bundled LuaJIT."""
    vendor_launch = WORKSPACE_ROOT / "vendor" / "pob2" / "src" / "Launch.lua"
    combined = (
        vendor_launch.read_text(encoding="utf-8").rstrip()
        + "\n\n-- === BEGIN POE2_MCP POB_REFRESH ADDON ===\n"
        + quest_rewards.LUA
        + ADDON_PATH.read_text(encoding="utf-8").rstrip()
        + "\n-- === END POE2_MCP POB_REFRESH ADDON ===\n"
    )
    bridge = LuaJITBridge(POB2_RUNTIME_DIR)
    try:
        # Compile only (do not execute Launch.lua's SimpleGraphic globals)
        script = f"""
local src = {_lua_str(combined)}
local fn, err = loadstring(src, "@Launch.lua")
if not fn then
    error(err)
end
return "compiled_ok"
"""
        was_enabled = faulthandler.is_enabled()
        if was_enabled:
            faulthandler.disable()
        try:
            res = bridge.execute(script, "@compile_check")
        finally:
            if was_enabled:
                faulthandler.enable()
        assert res == "compiled_ok"
    finally:
        bridge.lib.lua_close(bridge.L)


_IMPORT_GAPS = """
data = {}
launch.main = makeMain({
    initialAuthMode = "GETACCOUNTNAME",
    onDownloadCharacter = function(tab, l, charObj, callback)
        callback({
            name = charObj.name, level = LEVEL, class = charObj.class, league = charObj.league,
            passives = { hashes = {} },
            equipment = {
                { id = "a", inventoryId = "Offhand", name = "Off", typeLine = "Dagger" },
                SET2_WEAPON
                { id = "b", inventoryId = "IncursionArmLeft", name = "", typeLine = "Maligaro's Perfection",
                  explicitMods = { { description = "Extract an additional [Impale|Impale] on Hit" } },
                  grantedSkills = { { name = "Grants Skill", values = { { "Level 19 Extraction", 0 } } } } },
            },
            skills = {},
        })
    end,
})
local build = launch.main.modes["BUILD"]
build.itemsTab = { items = { { uniqueID = "a" }, { uniqueID = "w" } } }
local imported = ""
build.importTab.ImportItemsAndSkills = function(self, charData)
    for _, item in ipairs(charData.equipment) do imported = imported .. item.inventoryId .. "," end
end
build.configTab = { input = {} }
-- PoB2's tree has a node per reward. The character's `hashes` allocate the ones the character service sent.
build.spec = { nodes = {}, allocNodes = {}, hashOverrides = {}, BuildAllDependsAndPaths = function() end }
for _, id in ipairs({ 46213, 55625, 22820 }) do build.spec.nodes[id] = { id = id, isQuestReward = true } end
for _, id in ipairs({ SENT_NODES }) do
    build.spec.nodes[id].alloc = true
    build.spec.allocNodes[id] = build.spec.nodes[id]
end
build.SaveDB = function(self)
    local on = {}
    for key, value in pairs(self.configTab.input) do if value then on[#on + 1] = key .. "=" .. tostring(value) end end
    table.sort(on)
    return "<PathOfBuilding2>" .. imported .. "|" .. table.concat(on, ";") .. "</PathOfBuilding2>"
end
"""


@pytest.mark.parametrize(
    "level, sent_nodes, saved, assumed, set2_weapon",
    [
        # No reward came with the character: fill in what the level says is done.
        (85, "", "questAct 1FreythornKing In The Mists=true;questInterlude 3Kriar VillageLythara=true", 2, True),
        (40, "", "questAct 1FreythornKing In The Mists=true", 1, False),
        # One came: PoB2's own reading stands, also for the reward that is missing.
        (85, "46213", "questAct 1FreythornKing In The Mists=true", 0, True),
    ],
)
def test_refresh_reports_what_the_import_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: int, sent_nodes: str, saved: str, assumed: int,
    set2_weapon: bool,
) -> None:
    out = _run_lua_scenario(
        tmp_path,
        monkeypatch,
        env={"POE2_POB_ACTION": "refresh", "POE2_POB_CHARACTER": "ZetaShadow"},
        scenario_lua=_IMPORT_GAPS.replace("LEVEL", str(level)).replace("SENT_NODES", sent_nodes).replace(
            "SET2_WEAPON", '{ id = "w", inventoryId = "Weapon2", name = "Main", typeLine = "Dagger" },' if set2_weapon else ""
        ),
    )
    assert out["build_xml"] == f"<PathOfBuilding2>Offhand,{'Weapon2,' if set2_weapon else ''}IncursionArmLeft,{'Weapon,' if set2_weapon else ''}|{saved}</PathOfBuilding2>"
    notes = out["result"]["import_notes"]
    assert "unconnected_passives" not in notes  # a reward's node has no path to it
    quests = notes.get("quest_rewards") or {"assumed": []}
    assert len(quests["assumed"]) == assumed
    if assumed:
        assert quests["unknown_choices"][0] == "Valley of the Titans (Medallion)"
        assert ("Qimah (Seven Pillars)" in quests["unknown_choices"]) == (level > 66)
    assert notes["dropped_items"] == [{
        "slot": "IncursionArmLeft", "name": "", "base": "Maligaro's Perfection",
        "mods": ["Extract an additional [Impale|Impale] on Hit", "Grants Skill: Level 19 Extraction"],
    }]
    assert notes["empty_main_hands"] == [{"set": 1, "filled": set2_weapon}]
