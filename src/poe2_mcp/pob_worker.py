"""Long-lived isolated subprocess worker running Path of Building 2 via bundled lua51.dll."""

from __future__ import annotations

import base64
import ctypes
import contextlib
import json
import os
import re
import sys
import traceback
import uuid
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any, Callable

from poe2_mcp.config import DATA_DIR, POB2_RUNTIME_DIR, POB2_SRC_DIR, ensure_directories
from poe2_mcp.lua_shims import LUA_HELPERS_SCRIPT, build_bootstrap_lua
from poe2_mcp.pob_codec import decode_pob_code, encode_pob_code


LUA_GLOBALSINDEX = -10002
LUA_CFUNCTION = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)


class LuaJITBridge:
    """Thin ctypes wrapper around PoB2's bundled 64-bit lua51.dll."""

    def __init__(self, runtime_dir: Path) -> None:
        runtime_str = str(runtime_dir.resolve())
        if hasattr(os, "add_dll_directory"):
            self._dll_dir_handle = os.add_dll_directory(runtime_str)
        os.environ["PATH"] = runtime_str + os.pathsep + os.environ.get("PATH", "")
        self.lib = ctypes.CDLL(str(runtime_dir / "lua51.dll"))

        self.lib.luaL_newstate.restype = ctypes.c_void_p
        self.lib.luaL_openlibs.argtypes = [ctypes.c_void_p]
        self.lib.luaL_openlibs.restype = None

        self.lib.luaL_loadbuffer.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_char_p,
        ]
        self.lib.luaL_loadbuffer.restype = ctypes.c_int

        self.lib.lua_pcall.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        self.lib.lua_pcall.restype = ctypes.c_int

        self.lib.lua_getfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        self.lib.lua_getfield.restype = None

        self.lib.lua_setfield.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p]
        self.lib.lua_setfield.restype = None

        self.lib.lua_pushlstring.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        self.lib.lua_pushlstring.restype = None

        self.lib.lua_pushnil.argtypes = [ctypes.c_void_p]
        self.lib.lua_pushnil.restype = None

        self.lib.lua_pushcclosure.argtypes = [ctypes.c_void_p, LUA_CFUNCTION, ctypes.c_int]
        self.lib.lua_pushcclosure.restype = None

        self.lib.lua_tolstring.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        self.lib.lua_tolstring.restype = ctypes.c_void_p

        self.lib.lua_toboolean.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.lua_toboolean.restype = ctypes.c_int

        self.lib.lua_type.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.lua_type.restype = ctypes.c_int

        self.lib.lua_gettop.argtypes = [ctypes.c_void_p]
        self.lib.lua_gettop.restype = ctypes.c_int

        self.lib.lua_settop.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.lib.lua_settop.restype = None

        self.lib.lua_close.argtypes = [ctypes.c_void_p]
        self.lib.lua_close.restype = None

        self.L = self.lib.luaL_newstate()
        if not self.L:
            raise RuntimeError("luaL_newstate() returned NULL")
        self.lib.luaL_openlibs(self.L)
        self._callbacks: list[Any] = []

    def _pop_string(self, idx: int = -1) -> str | None:
        sz = ctypes.c_size_t(0)
        ptr = self.lib.lua_tolstring(self.L, idx, ctypes.byref(sz))
        if not ptr:
            return None
        return ctypes.string_at(ptr, sz.value).decode("utf-8", errors="replace")

    def _get_arg_string(self, state: int, idx: int) -> str | None:
        sz = ctypes.c_size_t(0)
        ptr = self.lib.lua_tolstring(state, idx, ctypes.byref(sz))
        if not ptr:
            return None
        return ctypes.string_at(ptr, sz.value).decode("utf-8", errors="replace")

    def register_cfunc(self, name: str, handler: Callable[[LuaJITBridge, int], int]) -> None:
        @LUA_CFUNCTION
        def _trampoline(state: int) -> int:
            try:
                return handler(self, state)
            except Exception as exc:
                sys.stderr.write(f"[Lua callback {name} error]: {exc}\n")
                self.lib.lua_pushnil(state)
                return 1

        self._callbacks.append(_trampoline)
        self.lib.lua_pushcclosure(self.L, _trampoline, 0)
        self.lib.lua_setfield(self.L, LUA_GLOBALSINDEX, name.encode("utf-8"))

    def execute(self, code: str, chunk_name: str = "@chunk") -> str | None:
        raw = code.encode("utf-8")
        try:
            rc = self.lib.luaL_loadbuffer(self.L, raw, len(raw), chunk_name.encode("utf-8"))
            if rc != 0:
                err = self._pop_string(-1) or f"Lua load error ({rc})"
                raise RuntimeError(err)
            rc = self.lib.lua_pcall(self.L, 0, 1, 0)
            if rc != 0:
                err = self._pop_string(-1) or f"Lua runtime error ({rc})"
                raise RuntimeError(err)
            if self.lib.lua_gettop(self.L) >= 1 and self.lib.lua_type(self.L, -1) != 0:
                return self._pop_string(-1)
            return None
        finally:
            self.lib.lua_settop(self.L, 0)

    def call_global(self, fn_name: str, *args: str) -> str:
        try:
            self.lib.lua_getfield(self.L, LUA_GLOBALSINDEX, fn_name.encode("utf-8"))
            if self.lib.lua_type(self.L, -1) == 0:
                raise RuntimeError(f"Lua global function '{fn_name}' is nil")
            for a in args:
                ab = str(a).encode("utf-8")
                self.lib.lua_pushlstring(self.L, ab, len(ab))
            rc = self.lib.lua_pcall(self.L, len(args), 1, 0)
            if rc != 0:
                err = self._pop_string(-1) or f"Lua error calling {fn_name} ({rc})"
                raise RuntimeError(err)
            res = self._pop_string(-1)
            if res is None:
                raise RuntimeError(f"Lua function '{fn_name}' returned nil")
            return res
        finally:
            self.lib.lua_settop(self.L, 0)


def _c_deflate_b64(bridge: LuaJITBridge, state: int) -> int:
    b64_data = bridge._get_arg_string(state, 1)
    is_gzip = bool(bridge.lib.lua_toboolean(state, 2))
    if not b64_data:
        bridge.lib.lua_pushnil(state)
        return 1
    try:
        raw = base64.b64decode(b64_data)
        wbits = (16 + zlib.MAX_WBITS) if is_gzip else zlib.MAX_WBITS
        comp = zlib.compressobj(level=9, wbits=wbits)
        out = base64.b64encode(comp.compress(raw) + comp.flush())
        bridge.lib.lua_pushlstring(state, out, len(out))
        return 1
    except Exception:
        bridge.lib.lua_pushnil(state)
        return 1


def _c_inflate_b64(bridge: LuaJITBridge, state: int) -> int:
    b64_data = bridge._get_arg_string(state, 1)
    if not b64_data:
        bridge.lib.lua_pushnil(state)
        return 1
    try:
        raw = base64.b64decode(b64_data)
        for wbits in (zlib.MAX_WBITS, 16 + zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                out = base64.b64encode(zlib.decompress(raw, wbits))
                bridge.lib.lua_pushlstring(state, out, len(out))
                return 1
            except zlib.error:
                continue
    except Exception:
        pass
    bridge.lib.lua_pushnil(state)
    return 1


def _plain_node_id(key: Any) -> int | None:
    """A passive node ID written as an int, an integral float or plain decimal digits; None for anything else."""
    if isinstance(key, bool):
        return None
    if isinstance(key, int):
        return key if key >= 0 else None
    if isinstance(key, float):
        return int(key) if key.is_integer() and key >= 0 else None
    if isinstance(key, str):
        # A float key reaches the worker as JSON text such as "8616.0".
        m = re.fullmatch(r"\s*([0-9]+)(?:\.0*)?\s*", key)
        return int(m.group(1)) if m else None
    return None


def normalize_attr_switches(value: Any) -> dict[str, Any]:
    """`attr_switches` keyed by the node ID's plain digits, so 8616, 8616.0, "8616" and " 8616 " are one node.

    JSON object keys are text; a Python caller may pass ints, and two spellings of one node must not both reach PoB2
    with different choices. Keys that are not node IDs are passed on as text, and PoB2 reports them in `warnings`.
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("attr_switches must map Attribute node IDs to 'str', 'dex' or 'int', e.g. {\"55342\": \"dex\"}.")

    def same(choice: Any) -> Any:
        # "str", " STR " and "Str" are one choice, as are 2, 2.0 and "2"; PoB2 reads them alike.
        if isinstance(choice, str):
            text = choice.strip().lower()
            return int(text) if text.isdigit() and text.isascii() else text
        number = _plain_node_id(choice)
        return number if number is not None else choice

    out: dict[str, Any] = {}
    for key, choice in value.items():
        node = _plain_node_id(key)
        text = str(node) if node is not None else str(key)
        if text in out and same(out[text]) != same(choice):
            raise ValueError(
                f"attr_switches gives node {text} two choices, {out[text]!r} and {choice!r}. Give it one. Nothing was changed."
            )
        out[text] = choice
    return out


class PoB2Runtime:
    """Manages an initialized LuaJIT PoB2 engine and named build sessions."""

    def __init__(self) -> None:
        ensure_directories()
        if not POB2_SRC_DIR.is_dir():
            raise FileNotFoundError(
                f"PoB2 source directory not found at {POB2_SRC_DIR}. Run scripts/sync_pob2.py first."
            )
        os.chdir(str(POB2_SRC_DIR))
        self.lua = LuaJITBridge(POB2_RUNTIME_DIR)
        self.lua.register_cfunc("_py_deflate_b64", _c_deflate_b64)
        self.lua.register_cfunc("_py_inflate_b64", _c_inflate_b64)

        bootstrap = build_bootstrap_lua(
            script_path=str(POB2_SRC_DIR),
            runtime_path=str(POB2_RUNTIME_DIR),
            user_path=str(DATA_DIR / "pob_user"),
        )
        self.lua.execute(bootstrap, "@bootstrap")
        self.lua.execute(LUA_HELPERS_SCRIPT, "@helpers")
        # PoB2 lets garbage grow to four times its live data (about 1.3 GB per worker). 200 roughly halves that.
        pause = os.environ.get("POE2_LUA_GC_PAUSE", "200")
        self.lua.execute(f'collectgarbage("setpause", {int(pause) if pause.isdigit() else 200})', "@gc")

        self.sessions: dict[str, str] = {}
        self.active_build_id: str | None = None
        # Display names given explicitly at create/import. PoB2's XML does not hold the
        # name, so every reload passes it again; a build without one loads under its build_id.
        self.display_names: dict[str, str] = {}

    def _call(self, fn_name: str, *args: str) -> dict[str, Any]:
        raw_res = self.lua.call_global(fn_name, *args)
        parsed = json.loads(raw_res)
        if not parsed.get("ok"):
            raise RuntimeError(parsed.get("error", f"Lua error in {fn_name}"))
        return parsed["data"]

    def _save_active(self) -> None:
        if self.active_build_id:
            res = self._call("tc_save_xml")
            self.sessions[self.active_build_id] = res["xml"]

    _last_used: tuple[str, ...] = ()  # open builds, oldest first

    def _remember(self, build_id: str) -> None:
        self._last_used = (*(b for b in self._last_used if b != build_id and b in self.sessions), build_id)

    def _display_name(self, build_id: str) -> str:
        return self.display_names.get(build_id) or build_id

    def _set_display_name(self, build_id: str, requested: Any, stats: Any) -> None:
        """Record the name a create/import was explicitly given, as PoB2 reported it; forget any older one."""
        self.display_names.pop(build_id, None)
        if requested is None or requested is False or requested == "":
            return
        shown = (stats.get("character") or {}).get("name") if isinstance(stats, dict) else None
        name = shown if isinstance(shown, str) and shown else str(requested)
        if name:
            self.display_names[build_id] = name

    # Fresh random ids tried before counting up; the count-up always ends because sessions is finite.
    _ID_ATTEMPTS = 8

    def _unused_build_id(self, make: Callable[[], str]) -> str:
        """A generated build_id no open session holds, so an automatic id never replaces another build."""
        for _ in range(self._ID_ATTEMPTS):
            candidate = make()
            if candidate not in self.sessions:
                return candidate
        n = 2
        while f"{candidate}_{n}" in self.sessions:
            n += 1
        return f"{candidate}_{n}"

    def _ensure_active(self, build_id: str) -> None:
        if build_id not in self.sessions:
            raise KeyError(f"Unknown build_id '{build_id}'. Create or import a build first.")
        if self.active_build_id == build_id:
            return
        self._save_active()
        self._call("tc_load_xml", self.sessions[build_id], self._display_name(build_id))
        self.active_build_id = build_id

    # Actions that mutate the active build. If one fails part-way, the Lua state is rolled back to the
    # last saved XML so a later _save_active() can never persist a half-applied (failing) action.
    MUTATING_ACTIONS = frozenset(
        {
            "set_class",
            "modify_passives",
            "set_skill_group",
            "remove_skill_group",
            "equip_item",
            "unequip_slot",
            "set_config",
            "set_custom_mods",
            "apply_change",
        }
    )

    # Successful actions whose resulting build XML is attached to the response as a recovery checkpoint.
    CHECKPOINT_ACTIONS = MUTATING_ACTIONS | {"create_build", "import_build", "clone_build"}

    # Actions that never touch the Lua build state, so a failure needs no rollback.
    _NO_ROLLBACK_ACTIONS = frozenset({"ping", "list_sessions", "restore_sessions", "delete_session"})

    def handle(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action in self._NO_ROLLBACK_ACTIONS:
            return self._handle(action, params)
        if action == "modify_passives":
            # Checked before anything changes, so a bad request needs no rollback.
            params = {**params, "attr_switches": normalize_attr_switches(params.get("attr_switches"))}
        if self.active_build_id:
            self._remember(self.active_build_id)
        # Any other failure (a mutation, create/import/clone, or a session switch inside _ensure_active) may
        # have left the Lua state half-changed. Restore the session table and reload the previously active
        # build's last saved XML, so a later _save_active() can never persist a half-applied action.
        prev_sessions = dict(self.sessions)
        prev_names = dict(self.display_names)
        prev_active = self.active_build_id
        try:
            return self._handle(action, params)
        except Exception:
            self._rollback(prev_sessions, prev_active, prev_names)
            raise

    def _rollback(
        self, prev_sessions: dict[str, str], prev_active: str | None, prev_names: dict[str, str]
    ) -> None:
        self.sessions = prev_sessions
        self.display_names = prev_names
        self.active_build_id = None
        if prev_active and prev_active in self.sessions:
            try:
                self._call("tc_load_xml", self.sessions[prev_active], self._display_name(prev_active))
                self.active_build_id = prev_active
            except Exception:
                # Lua state is unknown: leave no active build so the next use reloads from saved XML.
                self.active_build_id = None
        if self.active_build_id is None:
            # A half-loaded build makes every later load fail, so replace it with a blank one.
            with contextlib.suppress(Exception):
                self._call("tc_new_build", json.dumps({"class_name": "Shadow"}))

    def checkpoint_for(self, action: str, data: Any) -> dict[str, str] | None:
        """Saved XML (and explicit display name, if any) of the build a successful checkpoint action produced.

        None for other actions. A checkpoint without "name" means the build loads under its build_id.
        """
        if action not in self.CHECKPOINT_ACTIONS or not isinstance(data, dict):
            return None
        bid = data.get("build_id")
        if not bid or bid not in self.sessions:
            return None
        checkpoint = {"build_id": str(bid), "xml": self.sessions[bid]}
        name = self.display_names.get(bid)
        if name:
            checkpoint["name"] = name
        return checkpoint

    def _handle(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        if action == "ping":
            return {"pong": True, "active_build_id": self.active_build_id, "sessions": list(self.sessions)}

        if action == "dump_game_data":
            out_path = params.get("out_json_path") or str(DATA_DIR / "pob2_dump.json")
            Path(out_path).parent.mkdir(parents=True, exist_ok=True)
            return self._call("tc_dump_game_data", str(out_path))

        if action == "create_build":
            self._save_active()
            build_id = params.get("build_id") or self._unused_build_id(lambda: f"build_{uuid.uuid4().hex[:8]}")
            stats = self._call("tc_new_build", json.dumps(params))
            self.active_build_id = build_id
            self._save_active()
            self._set_display_name(build_id, params.get("name"), stats)
            return {"build_id": build_id, "stats": stats}

        if action == "import_build":
            self._save_active()
            code_or_xml = params["code_or_xml"]
            xml_text = decode_pob_code(code_or_xml)
            if not params.get("keep_unlinked"):
                # Only a live refresh (or this server's own saved file of one) may keep passives PoB2 cannot link.
                xml_text = re.sub(r"<!-- tc-keep-unlinked [\d,:;]+ -->\r?\n?", "", xml_text)
                # What this server knows about a build it opened: a pasted file has to be read afresh.
                xml_text = re.sub(r"<!-- tc-quest [^<>]*-->\r?\n?", "", xml_text)
            build_id = params.get("build_id") or self._unused_build_id(lambda: f"build_{uuid.uuid4().hex[:8]}")
            stats = self._call("tc_load_xml", xml_text, params.get("name") or build_id, not params.get("keep_unlinked"))
            self.active_build_id = build_id
            self._save_active()
            self._set_display_name(build_id, params.get("name") or None, stats)
            return {"build_id": build_id, "stats": stats}

        if action == "clone_build":
            src_id = params["source_build_id"]
            self._ensure_active(src_id)
            self._save_active()
            # An explicit new_build_id may replace an open build, as before; a generated one never does, or a
            # throwaway copy's cleanup would delete the build it overwrote.
            new_id = params.get("new_build_id") or self._unused_build_id(
                lambda: f"{src_id}_copy_{uuid.uuid4().hex[:4]}"
            )
            if new_id == src_id:
                # There is no separate variant to label. Keep the source and its checkpoint name.
                return {"build_id": src_id, "stats": self._call("tc_get_stats")}
            src_xml = self.sessions[src_id]
            # Keep the existing convention that a clone is labelled by its own id.
            # Register the clone only after it loaded: a failed clone must not leave a session behind.
            stats = self._call("tc_load_xml", src_xml, new_id)
            self.sessions[new_id] = src_xml
            self.display_names.pop(new_id, None)
            self.active_build_id = new_id
            return {"build_id": new_id, "stats": stats}

        if action == "list_sessions":
            return {
                "active_build_id": self.active_build_id,
                "build_ids": list(self.sessions.keys()),
            }

        if action == "get_session_xml":
            bid = params.get("build_id") or self.active_build_id
            if not bid or bid not in self.sessions:
                raise KeyError(f"Unknown build_id '{bid}'.")
            if bid == self.active_build_id:
                self._save_active()
            return {"build_id": bid, "xml": self.sessions[bid]}

        if action == "restore_sessions":
            # Re-register last-good XML checkpoints after a worker restart; builds load lazily on next use.
            # display_names is optional (older clients send XML only): a restored build without a valid
            # name there loads under its build_id. An open build is never replaced, nor is its name.
            sessions = params.get("sessions")
            names = params.get("display_names")
            if not isinstance(sessions, dict):
                sessions = {}
            if not isinstance(names, dict):
                names = {}
            restored = []
            for bid, xml_text in sessions.items():
                bid = str(bid)
                if isinstance(xml_text, str) and xml_text and bid not in self.sessions:
                    self.sessions[bid] = xml_text
                    name = names.get(bid)
                    if isinstance(name, str) and name:
                        self.display_names[bid] = name
                    else:
                        self.display_names.pop(bid, None)
                    restored.append(bid)
            return {"restored": restored}

        if action == "get_engine_provenance":
            return self._call("tc_get_engine_provenance")

        if action == "delete_session":
            del_id = params.get("build_id")
            if not del_id:
                raise ValueError("build_id is required for delete_session.")
            existed = del_id in self.sessions
            self.sessions.pop(del_id, None)
            self.display_names.pop(del_id, None)
            if self.active_build_id == del_id:
                self.active_build_id = None
            self._last_used = tuple(b for b in self._last_used if b != del_id)
            return {"deleted": del_id, "existed": existed}

        if action == "measure_trade_weights":
            # Measures a saved code in a throwaway session, then returns to the build the caller had open.
            xml_text = decode_pob_code(params["code_or_xml"])
            ET.fromstring(xml_text)  # PoB2 loads broken XML without an error and then fails on the next build
            previous = self.active_build_id
            self._save_active()
            self.active_build_id = None
            try:
                self._call("tc_load_xml", xml_text, "trade-weights")
                return self._call("tc_trade_weights", "{}")
            finally:
                if previous:
                    self._ensure_active(previous)

        # After a throwaway copy is deleted, the build that was open before it is the default again.
        build_id = params.get("build_id") or self.active_build_id or (self._last_used[-1] if self._last_used else None)
        if not build_id:
            raise ValueError("build_id is required when no active build exists.")
        self._ensure_active(build_id)

        if action == "set_class":
            stats = self._call("tc_set_class", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "modify_passives":
            stats = self._call("tc_modify_passives", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "set_skill_group":
            stats = self._call("tc_set_skill_group", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "remove_skill_group":
            stats = self._call("tc_remove_skill_group", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "equip_item":
            stats = self._call("tc_equip_item", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "unequip_slot":
            stats = self._call("tc_unequip_slot", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "set_config":
            stats = self._call("tc_set_config", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "config_options":
            return self._call("tc_config_options")

        if action == "get_stats":
            stats = self._call("tc_get_stats")
            return {"build_id": build_id, "stats": stats}

        if action == "audit_unparsed_mods":
            res = self._call("tc_audit_unparsed_mods")
            return {"build_id": build_id, **res}

        if action == "skill_hits":
            return {"build_id": build_id, **self._call("tc_skill_hits")}

        if action == "minion_options":
            # Tries monsters in one companion or spectre gem; the Lua side puts the build back, and nothing is saved.
            return {"build_id": build_id, **self._call("tc_minion_options", json.dumps(params))}

        if action == "skill_windows":
            # Reads timings and alternate stat sets; the Lua side restores the build, and nothing is saved.
            return {"build_id": build_id, **self._call("tc_skill_windows", json.dumps(params))}

        if action == "reach_facts":
            # Reads every skill's game data and measures the named ones; the Lua side restores the build, nothing is saved.
            return {"build_id": build_id, **self._call("tc_reach_facts", json.dumps(params))}

        if action == "unmapped_support_stats":
            return self._call("tc_unmapped_support_stats")

        if action == "set_custom_mods":
            res = self._call("tc_set_custom_mods", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, **res}

        if action == "export_build":
            self._save_active()
            xml_text = self.sessions[build_id]
            stats = self._call("tc_get_stats")
            return {
                "build_id": build_id,
                "xml": xml_text,
                "pob_code": encode_pob_code(xml_text),
                "stats": stats,
            }

        if action == "eval_supports":
            res = self._call("tc_eval_support_candidates", json.dumps(params))
            return {"build_id": build_id, **res}

        if action == "eval_passives":
            res = self._call("tc_eval_passive_candidates", json.dumps(params))
            return {"build_id": build_id, **res}

        if action == "eval_uniques":
            res = self._call("tc_eval_unique_candidates", json.dumps(params))
            return {"build_id": build_id, **res}

        if action == "measure_changes":
            return {"build_id": build_id, **self._call("tc_measure_changes", json.dumps(params))}

        if action == "apply_change":
            stats = self._call("tc_apply_change", json.dumps(params))
            self._save_active()
            return {"build_id": build_id, "stats": stats}

        if action == "trade_weights":
            res = self._call("tc_trade_weights", json.dumps(params))
            return {"build_id": build_id, **res}

        raise ValueError(f"Unknown worker action: {action}")


def main() -> None:
    # Reserve fd 1 strictly for JSON protocol responses; redirect stdout to stderr.
    proto_fd = os.dup(1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    try:
        runtime = PoB2Runtime()
        proto_out.write(json.dumps({"ready": True}) + "\n")
        proto_out.flush()
    except Exception as exc:
        proto_out.write(
            json.dumps(
                {
                    "ready": False,
                    "error": f"{exc}\n{traceback.format_exc()}",
                }
            )
            + "\n"
        )
        proto_out.flush()
        sys.exit(1)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            action = req["action"]
            if action == "shutdown":
                proto_out.write(json.dumps({"id": req_id, "ok": True, "data": {"bye": True}}) + "\n")
                proto_out.flush()
                break
            params = req.get("params") or {}
            data = runtime.handle(action, params)
            resp = {"id": req_id, "ok": True, "data": data}
            checkpoint = runtime.checkpoint_for(action, data)
            if checkpoint is not None:
                # Protocol-level (not in data): the client keeps it for crash recovery without a 2nd request.
                resp["checkpoint"] = checkpoint
        except Exception as exc:
            resp = {
                "id": req_id,
                "ok": False,
                "error": str(exc),
                "traceback": traceback.format_exc(),
            }
        proto_out.write(json.dumps(resp) + "\n")
        proto_out.flush()


if __name__ == "__main__":
    main()
