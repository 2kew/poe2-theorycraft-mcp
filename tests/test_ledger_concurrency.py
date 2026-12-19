"""Concurrency and crash-safety of the mechanics ledger writer.

Regression: four simultaneous record_finding calls left corrupt JSON or kept only one of the four.
Every test works on a ledger inside pytest's tmp_path; the project's real ledger is never touched.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from poe2_mcp import ledger

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _record(path: Path, title: str, **kw) -> dict:
    return ledger.record_finding(
        title=title,
        category="interaction",
        status="hypothesis",
        details=f"details for {title}",
        mechanics_tags=["test"],
        ledger_path=path,
        **kw,
    )


def _titles(path: Path) -> set[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {e["title"] for e in data["entries"]}


def _leftover_temp_files(path: Path) -> list[Path]:
    return [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.parametrize("workers", [4, 16])
def test_simultaneous_threads_keep_every_finding(tmp_path: Path, workers: int) -> None:
    path = tmp_path / "ledger.json"
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []

    def work(i: int) -> None:
        try:
            barrier.wait()
            for j in range(5):
                _record(path, f"thread {i} finding {j}")
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    assert _titles(path) == {f"thread {i} finding {j}" for i in range(workers) for j in range(5)}
    assert not _leftover_temp_files(path)


def test_simultaneous_updates_to_one_finding_stay_valid(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    barrier = threading.Barrier(8)

    def work(i: int) -> None:
        barrier.wait()
        _record(path, "Shared Finding", pob_custom_mods=[f"mod {i}"])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1
    assert data["entries"][0]["title"] == "Shared Finding"


_WORKER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    from poe2_mcp import ledger
    path, start, ident = Path(sys.argv[2]), float(sys.argv[3]), sys.argv[4]
    while time.time() < start:
        time.sleep(0.001)
    for j in range(5):
        ledger.record_finding(
            title=f"process {ident} finding {j}", category="interaction", status="hypothesis",
            details="x", ledger_path=path,
        )
    """
)


def _child_env(path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["POE2_LEDGER_PATH"] = str(path)  # belt and braces: even the default path is the temp one
    return env


def test_independent_processes_keep_every_finding(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    script = tmp_path / "worker.py"
    script.write_text(_WORKER, encoding="utf-8")
    start = time.time() + 3.0  # all children begin writing at the same moment
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), str(SRC_DIR), str(path), repr(start), str(i)],
            env=_child_env(path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    for p in procs:
        out, err = p.communicate(timeout=120)
        assert p.returncode == 0, err
    assert _titles(path) == {f"process {i} finding {j}" for i in range(4) for j in range(5)}
    assert not _leftover_temp_files(path)


def test_lock_held_by_another_process_blocks_then_times_out(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "ledger.json"
    _record(path, "before")
    ready = tmp_path / "ready"
    holder = tmp_path / "holder.py"
    holder.write_text(
        textwrap.dedent(
            """
            import sys, time
            from pathlib import Path
            sys.path.insert(0, sys.argv[1])
            from poe2_mcp import ledger
            with ledger.ledger_lock(Path(sys.argv[2])):
                Path(sys.argv[3]).write_text("1")
                time.sleep(float(sys.argv[4]))
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(holder), str(SRC_DIR), str(path), str(ready), "4"], env=_child_env(path)
    )
    try:
        deadline = time.time() + 30
        while not ready.exists():
            assert time.time() < deadline, "lock holder never started"
            assert proc.poll() is None, "lock holder exited early"
            time.sleep(0.01)
        monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SECONDS", 0.3)
        with pytest.raises(ledger.LedgerLockTimeout):
            _record(path, "blocked")
        monkeypatch.setattr(ledger, "LOCK_TIMEOUT_SECONDS", 60.0)
        _record(path, "after")  # waits for the holder to release, then succeeds
    finally:
        proc.wait(timeout=60)
    assert _titles(path) == {"before", "after"}


def test_readers_never_see_partial_writes(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _record(path, "seed")
    stop = threading.Event()
    reader_errors: list[BaseException] = []
    seen_counts: list[int] = []

    def reader() -> None:
        while not stop.is_set():
            try:
                seen_counts.append(len(ledger.load_ledger(path)["entries"]))
                ledger.query_ledger("finding", ledger_path=path)
            except BaseException as exc:
                reader_errors.append(exc)
                return

    def writer(i: int) -> None:
        for j in range(10):
            # Large details make a torn write likely if the file were rewritten in place.
            _record(path, f"writer {i} finding {j}", sandbox_override={"pad": "x" * 5000})

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(i,)) for i in range(3)]
    for t in readers + writers:
        t.start()
    for t in writers:
        t.join(timeout=120)
    stop.set()
    for t in readers:
        t.join(timeout=30)
    assert not reader_errors, reader_errors
    assert seen_counts and min(seen_counts) >= 1
    assert len(_titles(path)) == 1 + 3 * 10


def test_failed_replace_keeps_old_ledger_and_releases_lock(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "ledger.json"
    _record(path, "kept")
    before = path.read_bytes()

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ledger, "_replace", boom)
    with pytest.raises(OSError, match="disk full"):
        _record(path, "lost")
    monkeypatch.undo()
    assert path.read_bytes() == before
    assert not _leftover_temp_files(path)
    _record(path, "next")  # the lock was released
    assert _titles(path) == {"kept", "next"}


def test_unserializable_finding_never_touches_the_file(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _record(path, "kept")
    before = path.read_bytes()
    with pytest.raises(TypeError):
        _record(path, "bad", sandbox_override={"obj": object()})
    with pytest.raises(ValueError):
        _record(path, "bad conditions", match_conditions={"passive": ["typo"]})
    assert path.read_bytes() == before
    assert not _leftover_temp_files(path)
    _record(path, "next")
    assert _titles(path) == {"kept", "next"}


def test_exception_inside_held_lock_releases_it(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    with pytest.raises(RuntimeError):
        with ledger.ledger_lock(path):
            raise RuntimeError("mutator failed")
    done = threading.Event()

    def other_thread() -> None:
        _record(path, "from other thread")
        done.set()

    t = threading.Thread(target=other_thread)
    t.start()
    t.join(timeout=30)
    assert done.is_set()


@pytest.mark.parametrize("content", ["{not json", "", "[]", '{"entries": {}}', b"\xff\xfe\x00bad"])
def test_malformed_ledger_is_refused_not_clobbered(tmp_path: Path, content) -> None:
    path = tmp_path / "ledger.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ledger.LedgerCorruptError):
        _record(path, "would clobber")
    with pytest.raises(ValueError):  # LedgerCorruptError is a ValueError, as JSONDecodeError was
        ledger.load_ledger(path)
    assert path.read_bytes() == before
    assert not _leftover_temp_files(path)


def test_save_ledger_is_reentrant_inside_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    with ledger.ledger_lock(path):
        data = ledger.load_ledger(path)
        data["entries"].append({"id": "manual", "title": "Manual"})
        ledger.save_ledger(data, path)
    assert _titles(path) == {"Manual"}


def test_colliding_experiment_names_keep_distinct_stable_ids(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    a, b = ("A" * 64 + suffix for suffix in [" test one", " test two"])
    first, second = _record(path, a), _record(path, b)
    assert first["entry"]["id"] != second["entry"]["id"]
    assert _record(path, b)["entry"]["id"] == second["entry"]["id"]
    assert _titles(path) == {a, b}


def test_missing_ledger_reads_as_empty(tmp_path: Path) -> None:
    assert ledger.load_ledger(tmp_path / "absent.json") == {"version": 1, "entries": []}
    assert ledger.query_ledger(ledger_path=tmp_path / "absent.json") == []


@pytest.mark.skipif(os.name != "nt", reason="Windows rename fallback")
def test_replace_falls_back_when_posix_rename_is_unavailable(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "ledger.json"
    attempts = []

    def unsupported(*_a, **_k):
        attempts.append(True)
        raise OSError("not supported on this volume")

    monkeypatch.setattr(ledger, "_posix_rename_windows", unsupported)
    _record(path, "one")
    _record(path, "two")
    assert len(attempts) == 2
    assert _titles(path) == {"one", "two"}
    assert not _leftover_temp_files(path)


def test_fresh_config_does_not_resolve_replaced_ledger(tmp_path):
    path = tmp_path / "during-replace.json"
    _record(path, "original")
    # Model the Windows handle resolving to a retired file at import time.
    probe = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
expected = Path(os.environ["POE2_LEDGER_PATH"])
real = Path.resolve
Path.resolve = lambda p, *a, **kw: p.with_suffix(".retired") if p == expected else real(p, *a, **kw)
from poe2_mcp import config
assert config.LEDGER_PATH == expected
"""
    subprocess.run([sys.executable, "-c", probe, str(SRC_DIR)], env=_child_env(path), check=True)
