"""A project updated without its PoB2 or its index has to say so, and only then: a PoB2 someone chose is left alone."""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from poe2_mcp import config, db, gear_validation, health, item_classes, keywords, server
from scripts import build_index as index_script, sync_pob2

OLD_TIME, NEW_TIME = config.TESTED_POB2_COMMIT_TIME - 86400, config.TESTED_POB2_COMMIT_TIME + 86400


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=True).stdout.strip()


def _checkout(folder: Path, when: int, *, bases: str = "buckler") -> str:
    """A small PoB2 repository whose one commit was made at `when`. Returns the commit."""
    (folder / "src" / "Data" / "Bases").mkdir(parents=True)
    (folder / "src" / "Data" / "Bases" / f"{bases}.lua").write_text("", encoding="utf-8")
    _git(folder, "init", "-q")
    _git(folder, "add", "-A")
    subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x", "--date", f"@{when} +0000"],
        check=True, env={**os.environ, "GIT_COMMITTER_DATE": f"@{when} +0000"},
    )  # fmt: skip
    return _git(folder, "rev-parse", "HEAD")


def _index(path: Path, commit: str, classes: tuple[str, ...]) -> None:
    """The installed index with only the item classes and commit of another PoB2."""
    with sqlite3.connect(f"file:{Path(db.DB_PATH).as_posix()}?mode=ro", uri=True) as live, sqlite3.connect(path) as conn:
        live.backup(conn)
        marks = ",".join("?" * len(classes))
        conn.execute(f"DELETE FROM bases WHERE item_class NOT IN ({marks})", classes)
        conn.execute("UPDATE meta SET value = ? WHERE key = 'pob2_commit'", (commit,))
    conn.close()
    live.close()


OLD_CLASSES = ("Bow", "Shield", "Staff")
NEW_CLASSES = (*item_classes.SHIELDS, "Quarterstaff", "Bow")


@pytest.fixture
def install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """install(when, bases, classes, index_commit): point the server at that checkout and index."""
    if not Path(db.DB_PATH).exists():
        pytest.skip("the game data index is not built")
    monkeypatch.setattr(gear_validation, "_load_data", lambda: None)
    monkeypatch.setattr("poe2_mcp.datamine.check_client_freshness", lambda: {})

    def make(when: int = NEW_TIME, bases: str = "buckler", classes: tuple[str, ...] = NEW_CLASSES, index_commit: str = "") -> str:
        folder, path = tmp_path / "pob2", tmp_path / "poe2.db"
        head = _checkout(folder, when, bases=bases)
        _index(path, index_commit or _git(folder, "rev-parse", "--short", "HEAD"), classes)
        for module in (health, db, sync_pob2):
            monkeypatch.setattr(module, "POB2_DIR", folder)
        for module in (health, db, server):
            monkeypatch.setattr(module, "DB_PATH", path)
        return head

    return make


def test_an_old_checkout_with_its_own_old_index_is_reported(install) -> None:
    install(OLD_TIME, "shield", OLD_CLASSES)
    info = server.get_patch_info()
    problem, fresh = info["setup_problems"][0], info["freshness"]
    assert "older" in problem["problem"] and "sync_latest_patch" in problem["fix"]
    assert fresh["db_matches_pob2_head"] and fresh["status"] == "stale_pob2"  # they agree with each other, and are both old
    assert any("vendor/pob2" in w for w in fresh["warnings"]) and any("Buckler" in w for w in fresh["warnings"])
    assert "sync_latest_patch()" in fresh["recommended_action"]


def test_an_old_index_next_to_the_right_checkout_is_reported(install) -> None:
    install(NEW_TIME, classes=OLD_CLASSES)
    info = server.get_patch_info()
    assert "Quarterstaff" in info["setup_problems"][0]["problem"] and len(info["setup_problems"]) == 1
    assert info["freshness"]["status"] == "stale_index"


def test_a_slightly_older_checkout_is_outdated_unless_someone_chose_it(install) -> None:
    head = install(OLD_TIME)
    assert health.pob2_state(health.POB2_DIR)["state"] == "outdated" and health.setup_problems()
    _git(health.POB2_DIR, "config", health.CHOSEN_KEY, health.chosen_value(head))
    assert health.pob2_state(health.POB2_DIR) == {"state": "chosen", "head": head[:7]}
    assert health.setup_problems() == [] and server.get_patch_info()["freshness"]["status"] == "fresh"


def test_a_choice_ends_when_the_project_needs_another_pob2(install, monkeypatch: pytest.MonkeyPatch) -> None:
    head = install(OLD_TIME)
    _git(health.POB2_DIR, "config", health.CHOSEN_KEY, health.chosen_value(head))
    assert health.pob2_state(health.POB2_DIR)["state"] == "chosen"
    monkeypatch.setattr(health, "TESTED_POB2_COMMIT", "f" * 40)  # the project was updated
    assert health.pob2_state(health.POB2_DIR)["state"] == "outdated" and health.setup_problems()
    # The form without the tested commit says nothing about this version either.
    _git(health.POB2_DIR, "config", health.CHOSEN_KEY, head)
    assert health.pob2_state(health.POB2_DIR)["state"] == "outdated"


def test_a_newer_checkout_is_allowed_and_never_replaced_by_the_advice(install) -> None:
    install(NEW_TIME)
    info = server.get_patch_info()
    assert "setup_problems" not in info and info["freshness"]["status"] == "fresh" and info["freshness"]["recommended_action"] is None
    assert "tested with" in health.notes()[0]
    # Its index went stale: rebuild that, and leave the checkout.
    with sqlite3.connect(db.DB_PATH) as conn:
        conn.execute("UPDATE meta SET value = '0000000' WHERE key = 'pob2_commit'")
    conn.close()
    fresh = server.get_patch_info()["freshness"]
    assert fresh["status"] == "stale_index" and "pull_pob2=False" in fresh["recommended_action"]


def test_asking_for_another_branch_is_remembered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    upstream, folder = tmp_path / "upstream", tmp_path / "pob2"
    head = _checkout(upstream, OLD_TIME)
    _git(upstream, "branch", "dev")
    monkeypatch.setattr(sync_pob2, "POB2_DIR", folder)
    monkeypatch.setattr(sync_pob2, "POB2_REMOTE", upstream.as_uri())
    assert head.startswith(sync_pob2.checkout_pob2("dev"))
    assert health.pob2_state(folder)["state"] == "chosen"


def test_a_copied_folder_without_git_is_judged_by_its_files(tmp_path: Path) -> None:
    bases = tmp_path / "src" / "Data" / "Bases"
    bases.mkdir(parents=True)
    assert health.pob2_state(tmp_path) == {"state": "outdated", "head": ""}
    (bases / "buckler.lua").write_text("", encoding="utf-8")
    assert health.pob2_state(tmp_path) == {"state": "unknown", "head": ""}


def test_the_tested_commit_time_is_the_commits_own() -> None:
    if health.pob2_state()["state"] != "tested":
        pytest.skip("another PoB2 is installed")
    assert int(_git(config.POB2_DIR, "show", "-s", "--format=%ct", "HEAD")) == config.TESTED_POB2_COMMIT_TIME


@pytest.fixture
def quiet_sync(monkeypatch: pytest.MonkeyPatch):
    """sync_latest_patch without a download, a worker or a rebuild."""
    monkeypatch.setattr(server, "get_pob_client", lambda: type("Client", (), {"close": lambda self: None})())
    monkeypatch.setattr(index_script, "build_index", lambda **_: {"counts": {}})
    monkeypatch.setattr(sync_pob2, "checkout_pob2", lambda branch: "0000000")


def test_a_failed_update_is_not_reported_as_done(quiet_sync, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(branch: str) -> str:
        raise RuntimeError("no network")

    assert server.sync_latest_patch(refresh_datamine=False)["ok"] is True
    monkeypatch.setattr(sync_pob2, "checkout_pob2", fail)
    done = server.sync_latest_patch(refresh_datamine=False)
    assert done["ok"] is False and done["steps"]["pob2_sync"]["error"] == "no network"


def test_a_sync_replaces_the_item_tables_in_the_running_server(quiet_sync, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tables come from PoB2's files, which a sync replaces while the server runs."""
    live = Path(gear_validation.POB2_SRC_DIR)
    if not (live / "Data" / "Bases" / "buckler.lua").is_file():
        pytest.skip("PoB2 is not installed")
    old = tmp_path / "src"
    for path in (live / "Data").rglob("*.lua"):
        if path.parent.name in ("Bases", "Uniques", "Data") or path.name.startswith("Mod"):
            text = path.read_text(encoding="utf-8")
            if path.parent.name == "Bases":
                text = text.replace('type = "Tower Shield"', 'type = "Shield"').replace('type = "Quarterstaff"', 'type = "Staff"')
            (target := old / path.relative_to(live)).parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def kinds() -> tuple[str, str]:
        bases = gear_validation._load_data().bases
        return bases["Vaal Tower Shield"][0]["type"], bases["Long Quarterstaff"][0]["type"]

    health.clear_data_caches()
    try:
        monkeypatch.setattr(gear_validation, "POB2_SRC_DIR", old)
        assert kinds() == ("Shield", "Staff")
        monkeypatch.setattr(gear_validation, "POB2_SRC_DIR", live)
        assert kinds() == ("Shield", "Staff")  # read once, then remembered
        server.sync_latest_patch(refresh_datamine=False)
        assert kinds() == ("Tower Shield", "Quarterstaff")
    finally:
        monkeypatch.undo()
        health.clear_data_caches()


def test_every_table_is_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2_mcp import discovery_concepts, drafting, rotation_validation

    keywords.load_keywords()
    assert keywords.load_keywords.cache_info().currsize == 1
    monkeypatch.setattr(rotation_validation, "_usage_limits_cache", {"x": None})
    monkeypatch.setitem(db._GRAPH_CACHE, "x", (0.0, {}))
    monkeypatch.setitem(discovery_concepts._POOL_CACHE, ("x", 0.0), {})
    monkeypatch.setitem(drafting._ASCENDANCY_ORDER, "build", ["Kept"])  # a note about a build, not game data
    health.clear_data_caches()
    assert keywords.load_keywords.cache_info().currsize == 0 and rotation_validation._usage_limits_cache is None
    assert not db._GRAPH_CACHE and not discovery_concepts._POOL_CACHE and drafting._ASCENDANCY_ORDER["build"] == ["Kept"]
