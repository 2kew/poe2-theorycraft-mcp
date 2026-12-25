"""Thread-safe subprocess client for the headless PoB2 LuaJIT worker."""

from __future__ import annotations

import atexit
from collections import deque
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import uuid
from typing import Any

from poe2_mcp.config import WORKSPACE_ROOT

# Actions whose success changes a build session; the client checkpoints that build's XML afterwards.
_CHECKPOINT_ACTIONS = frozenset(
    {
        "create_build",
        "import_build",
        "clone_build",
        "set_class",
        "modify_passives",
        "set_skill_group",
        "remove_skill_group",
        "equip_item",
        "unequip_slot",
        "set_config",
        "set_custom_mods",
    }
)

# Long-running actions get a larger default deadline than ordinary requests.
_LOG = logging.getLogger(__name__)
_ACTION_TIMEOUTS = {
    "dump_game_data": 900.0,
    "eval_supports": 900.0,
    "eval_passives": 900.0,
    "eval_uniques": 900.0,
    "minion_options": 600.0,  # measures every monster of a kind with each of its skills
}


class PoB2Client:
    """Lazy, auto-restarting client communicating with `poe2_mcp.pob_worker`.

    Every request has a deadline; a hung or crashed worker is killed and its stderr tail is reported.
    After each *successful* build mutation the client keeps the build's XML as a checkpoint. When the
    worker has to be restarted, those last-good checkpoints are restored into the new worker; the
    action that failed is never replayed, so a crashing request cannot crash the replacement too.
    """

    def __init__(self, startup_timeout: float = 60.0, request_timeout: float = 120.0) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._startup_timeout = float(startup_timeout)
        self._request_timeout = float(request_timeout)
        self._stdout_q: queue.Queue[str | None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._checkpoints: dict[str, str] = {}
        # Explicit display names matching those checkpoints (PoB2's XML does not hold the name). Kept in memory
        # only and sent back on restore; a checkpoint without one restores under its build_id.
        self._checkpoint_names: dict[str, str] = {}
        # Builds whose latest successful mutation could not be checkpointed (recovery would lose it).
        self._stale_checkpoints: set[str] = set()
        self.last_recovery: dict[str, Any] | None = None
        self._worker_cmd: list[str] = [sys.executable, "-m", "poe2_mcp.pob_worker"]
        atexit.register(self.close)

    def _spawn_readers_locked(self, proc: subprocess.Popen[str]) -> queue.Queue[str | None]:
        out_q: queue.Queue[str | None] = queue.Queue()
        self._stderr_tail.clear()

        def _drain_stdout() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    out_q.put(line)
            except Exception:
                pass
            finally:
                out_q.put(None)

        def _drain_stderr() -> None:
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    self._stderr_tail.append(line.rstrip("\r\n"))
            except Exception:
                pass

        threading.Thread(target=_drain_stdout, daemon=True).start()
        threading.Thread(target=_drain_stderr, daemon=True).start()
        return out_q

    def _stderr_snippet(self) -> str:
        return "\n".join(self._stderr_tail)[-2000:]

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return

        env = os.environ.copy()
        env["POE2_WORKSPACE"] = str(WORKSPACE_ROOT)
        env["PYTHONIOENCODING"] = "utf-8"

        self._proc = subprocess.Popen(
            list(self._worker_cmd),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
            cwd=str(WORKSPACE_ROOT),
        )
        self._stdout_q = self._spawn_readers_locked(self._proc)
        try:
            ready_line = self._stdout_q.get(timeout=self._startup_timeout)
        except queue.Empty:
            tail = self._stderr_snippet()
            self.close()
            raise TimeoutError(
                f"PoB2 worker timed out after {self._startup_timeout}s waiting for ready handshake. stderr:\n{tail}"
            )
        if not ready_line:
            tail = self._stderr_snippet()
            self.close()
            raise RuntimeError(f"PoB2 worker exited before ready. stderr:\n{tail}")
        ready = json.loads(ready_line)
        if not ready.get("ready"):
            err = ready.get("error", "Unknown PoB2 worker startup failure")
            self.close()
            raise RuntimeError(f"PoB2 worker failed to initialize: {err}")
        if self._checkpoints:
            try:
                restore: dict[str, Any] = {"sessions": dict(self._checkpoints)}
                names = {b: n for b, n in self._checkpoint_names.items() if b in self._checkpoints}
                if names:
                    restore["display_names"] = names  # an older worker ignores it and restores XML only
                res = self._request_locked("restore_sessions", self._request_timeout, restore)
            except Exception:
                # Never leave a live worker that silently lacks the checkpointed builds: stop it so the next
                # call spawns a fresh worker and retries the restore (checkpoints are kept).
                self._kill_locked()
                raise
            restored = [str(b) for b in res.get("restored", [])]
            self.last_recovery = {
                "restored_build_ids": restored,
                "stale_build_ids": sorted(self._stale_checkpoints & set(restored)),
            }

    def checkpoint_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._checkpoints)

    def call(self, action: str, *, request_timeout: float | None = None, **params: Any) -> dict[str, Any]:
        with self._lock:
            self._start_locked()
            deadline = float(
                request_timeout
                if request_timeout is not None
                else max(self._request_timeout, _ACTION_TIMEOUTS.get(action, 0.0))
            )
            resp = self._request_full_locked(action, deadline, params)
            data = resp["data"]
            if action == "delete_session":
                bid = str(params.get("build_id") or "")
                self._checkpoints.pop(bid, None)
                self._checkpoint_names.pop(bid, None)
                self._stale_checkpoints.discard(bid)
            elif action in _CHECKPOINT_ACTIONS and isinstance(data, dict) and data.get("build_id"):
                bid = str(data["build_id"])
                cp = resp.get("checkpoint")
                matching = isinstance(cp, dict) and str(cp.get("build_id")) == bid
                xml = cp.get("xml") if matching else None
                name = cp.get("name") if matching and xml else None
                if not xml:
                    # Older worker without inline checkpoints: fall back to an explicit snapshot request.
                    try:
                        xml = self._request_locked("get_session_xml", self._request_timeout, {"build_id": bid}).get("xml")
                    except Exception:
                        xml = None
                if xml:
                    self._checkpoints[bid] = xml
                    # The name travels with the same checkpoint: none (unnamed, or an older worker) clears it.
                    if isinstance(name, str) and name:
                        self._checkpoint_names[bid] = name
                    else:
                        self._checkpoint_names.pop(bid, None)
                    self._stale_checkpoints.discard(bid)
                else:
                    # The action succeeded but recovery would restore an older state: say so, never silently.
                    self._stale_checkpoints.add(bid)
                    data = dict(data)
                    data["checkpoint_warning"] = (
                        "Build change succeeded but no recovery checkpoint was saved; if the PoB2 worker restarts, "
                        "this build reverts to its previous checkpoint (or is lost if it never had one)."
                    )
            return data

    def _request_locked(self, action: str, deadline: float, params: dict[str, Any]) -> dict[str, Any]:
        return self._request_full_locked(action, deadline, params)["data"]

    def _request_full_locked(self, action: str, deadline: float, params: dict[str, Any]) -> dict[str, Any]:
        """Send one request and return the whole successful response envelope (data + optional checkpoint)."""
        assert (
            self._proc is not None
            and self._proc.stdin is not None
            and self._stdout_q is not None
        )
        req_id = uuid.uuid4().hex
        payload = {"id": req_id, "action": action, "params": params}
        try:
            self._proc.stdin.write(json.dumps(payload) + "\n")
            self._proc.stdin.flush()
        except OSError as exc:
            self.close()
            raise RuntimeError(f"PoB2 worker pipe failure on {action}: {exc}") from exc

        try:
            resp_line = self._stdout_q.get(timeout=deadline)
        except queue.Empty:
            tail = self._stderr_snippet()
            self._kill_locked(f"no answer to '{action}' within {deadline:g} s")
            raise TimeoutError(
                f"PoB2 worker timed out after {deadline}s during '{action}'. stderr:\n{tail}"
            )

        if not resp_line:
            rc = self._proc.poll()
            tail = self._stderr_snippet()
            self.close()
            raise RuntimeError(
                f"PoB2 worker terminated unexpectedly (rc={rc}) during '{action}'. stderr:\n{tail}"
            )

        resp = json.loads(resp_line)
        if resp.get("id") and resp.get("id") != req_id:
            self.close()
            raise RuntimeError(
                f"PoB2 worker protocol desync on '{action}': expected id {req_id}, got {resp.get('id')}"
            )
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", f"PoB2 worker error on '{action}'"))
        return resp

    @staticmethod
    def _close_pipes(proc: subprocess.Popen[str]) -> None:
        # Close our pipe ends explicitly: a dead worker's stdin would otherwise raise when finalized.
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is None:
                continue
            try:
                stream.close()
            except Exception:
                pass

    def _kill_locked(self, why: str = "it did not start") -> None:
        """Hard-stop a hung worker (no graceful shutdown handshake: it is not reading stdin)."""
        proc = self._proc
        if proc is not None:
            _LOG.warning("Stopping the PoB2 worker (pid %s): %s. Builds go on from their last checkpoint.", proc.pid, why)
        self._proc = None
        self._stdout_q = None
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        if proc is not None:
            self._close_pipes(proc)

    def close(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
            self._stdout_q = None
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"action": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=3.0)
            except Exception:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()
            self._close_pipes(proc)


_DEFAULT_CLIENT: PoB2Client | None = None
_DEFAULT_LOCK = threading.Lock()


def get_pob_client() -> PoB2Client:
    global _DEFAULT_CLIENT
    with _DEFAULT_LOCK:
        if _DEFAULT_CLIENT is None:
            _DEFAULT_CLIENT = PoB2Client()
        return _DEFAULT_CLIENT
