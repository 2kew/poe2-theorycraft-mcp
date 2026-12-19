"""Structured discovery records in the mechanics ledger.

Every test uses a ledger inside pytest's tmp_path; the project's real ledger is never touched.
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path

import pytest

from poe2_mcp import discovery_records as dr
from poe2_mcp import ledger

@pytest.fixture(autouse=True)
def isolated_default(monkeypatch, tmp_path):
    monkeypatch.setattr(ledger, "LEDGER_PATH", tmp_path / "preview.json")


LEGACY = {
    "version": 1,
    "entries": [
        {
            "id": "poe2-spirit-reservation",
            "title": "Spirit powers persistent buffs and Meta triggers in PoE2",
            "category": "resource",
            "status": "verified_baseline",
            "patch": "1.0.0",
            "mechanics_tags": ["spirit", "persistent", "meta"],
            "details": "Ongoing buffs reserve Spirit rather than Mana.",
        },
        {
            "id": "impale-stacking-test",
            "title": "Impale stacks with Rending Apex",
            "category": "damage",
            "status": "needs_ingame_test",
            "patch": "0.4.0",
            "mechanics_tags": ["impale"],
            "details": "Hypothesis about Impale.",
            "match_conditions": {"uniques": ["Rending Apex"]},
            "pob_custom_mods": ["10% more Physical Damage"],
        },
        {
            "id": "old-bleed-claim",
            "title": "Bleed doubled on moving enemies",
            "category": "ailments",
            "status": "busted",
            "patch": "0.4.0",
            "mechanics_tags": ["bleed"],
            "details": "Not true in game.",
        },
    ],
}


def _write_legacy(path: Path) -> None:
    path.write_text(json.dumps(LEGACY, indent=2), encoding="utf-8")


def _record(**over) -> dict:
    rec = {
        "title": "Cast on Critical with Frostbolt loop",
        "status": "pob_tested",
        "patch": "0.4.0",
        "summary": "Cast on Critical triggers Frostbolt fast enough to keep Freeze up on bosses.",
        "mechanics": ["Cast on Critical", "Freeze"],
        "keywords": ["coc", "trigger"],
        "components": {
            "uniques": ["Heatshiver"],
            "passives": ["Cold Nature"],
            "supports": ["Cast on Critical", "Martial Tempo"],
            "skills": ["Frostbolt"],
        },
        "requirements": [
            {"type": "level", "value": 55},
            {"type": "Ascendancy", "value": "Stormweaver", "note": "for the extra crit"},
        ],
        "cost_floor": {"amount": 3, "currency": "exalted", "note": "Heatshiver is the only cost"},
        "measured_improvement": {
            "metric": "Boss DPS",
            "method": "pob2",
            "baseline": 100000,
            "result": 150000,
            "unit": "damage per second",
        },
        "setup": ["Socket Frostbolt with Cast on Critical.", "Equip Heatshiver."],
        "reproduction": ["Load the build in PoB2", "Compare Boss DPS with and without Heatshiver"],
        "limitations": ["PoB2 does not model the trigger cooldown exactly."],
        "provenance": {"source": "pob2_measurement", "pob2_version": "9e06f6a", "tested_on": "2026-12-18"},
    }
    rec.update(over)
    return rec


def _entries(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["entries"]


# ---------------------------------------------------------------- opt-in writes


def test_no_write_without_confirm_even_for_hypotheses(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    res = dr.record_discovery(_record(status="hypothesis"), ledger_path=path)
    assert res["ok"] and res["saved"] is False
    assert res["preview"]["status"] == "unverified"
    assert res["would"] == "create"
    assert not path.exists()

    _write_legacy(path)
    before = path.read_bytes()
    res = dr.record_discovery(_record(), confirm_write=False, ledger_path=path)
    assert res["saved"] is False
    assert path.read_bytes() == before
    # A truthy non-bool does not count as consent.
    res = dr.record_discovery(_record(), confirm_write="yes", ledger_path=path)  # type: ignore[arg-type]
    assert res["saved"] is False and path.read_bytes() == before


def test_create_keeps_legacy_entries_and_legacy_shape(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _write_legacy(path)
    res = dr.record_discovery(_record(), confirm_write=True, ledger_path=path)
    assert res["ok"] and res["saved"] and res["action"] == "created"
    assert res["id"] == "cast-on-critical-with-frostbolt-loop@0.4.0"

    entries = _entries(path)
    assert entries[:3] == LEGACY["entries"]  # untouched, same order
    new = entries[3]
    for field in ("id", "title", "category", "status", "patch", "mechanics_tags", "details"):
        assert field in new
    assert isinstance(new["mechanics_tags"], list) and "freeze" in new["mechanics_tags"]
    assert new["auto_apply"] is False
    assert new["revision"] == 1
    for forbidden in ("match_conditions", "pob_custom_mods", "sandbox_override"):
        assert forbidden not in new
    m = new["discovery"]["measured_improvement"][0]
    assert m["improvement_percent"] == 50.0
    assert new["discovery"]["requirements"][1]["type"] == "ascendancy"
    assert new["discovery"]["cost_floor"] == {"amount": 3, "currency": "exalted", "note": "Heatshiver is the only cost"}

    # The old reader still works over the mixed ledger.
    assert [e["id"] for e in ledger.query_ledger("frostbolt", ledger_path=path)] == [res["id"]]
    assert len(ledger.query_ledger("", ledger_path=path)) == 4


def test_old_writer_still_works_after_discovery_records(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _write_legacy(path)
    dr.record_discovery(_record(), confirm_write=True, ledger_path=path)
    ledger.record_finding(
        title="New legacy finding", category="damage", status="hypothesis", details="d", ledger_path=path
    )
    titles = [e["title"] for e in _entries(path)]
    assert "New legacy finding" in titles
    assert "Cast on Critical with Frostbolt loop" in titles
    assert len(titles) == 5
    legacy = ledger.record_finding(
        title="Cast on Critical with Frostbolt loop", category="damage", status="hypothesis", details="d", ledger_path=path
    )
    assert legacy["action"] == "created"
    assert next(e for e in _entries(path) if e.get("record_type") == "discovery")["status"] == "pob_tested"


def test_discoveries_are_never_matched_or_applied_to_builds(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    dr.record_discovery(_record(status="confirmed_in_game", provenance={"source":"in_game_test"}), confirm_write=True, ledger_path=path)
    ctx = {
        "allocated_nodes": ["Cold Nature"],
        "equipped_items": ["Heatshiver"],
        "socketed_gems": ["Frostbolt", "Cast on Critical"],
        "patch": "0.4.0",
    }
    assert ledger.match_ledger_entries(ctx, ["Cast on Critical"], ledger_path=path, current_patch="0.4.0") == []


@pytest.mark.parametrize("key", sorted(dr._OVERRIDE_KEYS))
def test_override_fields_are_refused(tmp_path: Path, key: str) -> None:
    path = tmp_path / "ledger.json"
    res = dr.record_discovery(_record(**{key: {"uniques": ["Heatshiver"]}}), confirm_write=True, ledger_path=path)
    assert res["ok"] is False and res["error"] == "invalid_record"
    assert any("never applied" in p for p in res["problems"])
    assert not path.exists()


# ---------------------------------------------------------------- keys and patches


def test_same_key_other_patch_is_a_separate_record(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    a = dr.record_discovery(_record(), confirm_write=True, ledger_path=path)
    b = dr.record_discovery(
        _record(patch="0.5", status="disproved", summary="Removed in 0.5."), confirm_write=True, ledger_path=path
    )
    assert a["id"].endswith("@0.4.0") and b["id"].endswith("@0.5.0")
    assert b["action"] == "created"
    assert b["other_patches"] == [a["id"]]
    entries = {e["id"]: e for e in _entries(path)}
    assert entries[a["id"]]["status"] == "pob_tested"
    assert entries[a["id"]]["details"].startswith("Cast on Critical triggers")
    assert entries[b["id"]]["status"] == "disproved"


def test_same_key_same_patch_updates_and_keeps_unspecified_fields(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    first = dr.record_discovery(_record(), confirm_write=True, ledger_path=path)
    update = {
        "title": "Cast on Critical with Frostbolt loop",
        "patch": "0.4.0",
        "status": "confirmed_in_game",
        "summary": "Works in game too.",
        "provenance": {"source": "in_game_test", "tested_on": "2026-12-19"},
    }
    preview = dr.record_discovery(update, ledger_path=path)
    assert preview["ok"] and preview["would"] == "update"
    assert preview["preview"]["discovery"]["components"]["uniques"] == ["Heatshiver"]

    res = dr.record_discovery(update, confirm_write=True, ledger_path=path)
    assert res["action"] == "updated" and res["id"] == first["id"]
    entries = _entries(path)
    assert len(entries) == 1
    e = entries[0]
    assert e["status"] == "confirmed_in_game"
    assert e["revision"] == 2
    assert e["created_at"] == first["entry"]["created_at"]
    assert e["discovery"]["components"]["supports"] == ["Cast on Critical", "Martial Tempo"]
    assert e["discovery"]["provenance"]["source"] == "in_game_test"
    assert [h["status"] for h in e["status_history"]] == ["pob_tested", "confirmed_in_game"]


def test_explicit_key_is_stable_across_title_changes(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    a = dr.record_discovery(_record(key="coc-frostbolt"), confirm_write=True, ledger_path=path)
    b = dr.record_discovery(_record(key="coc-frostbolt", title="CoC Frostbolt freeze lock"), confirm_write=True, ledger_path=path)
    assert a["id"] == b["id"] == "coc-frostbolt@0.4.0"
    assert b["action"] == "updated"
    assert [e["title"] for e in _entries(path)] == ["CoC Frostbolt freeze lock"]


def test_id_collision_with_non_discovery_entry_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    data = copy.deepcopy(LEGACY)
    data["entries"].append({"id": "coc-frostbolt@0.4.0", "title": "hand edited", "status": "hypothesis"})
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()
    res = dr.record_discovery(_record(key="coc-frostbolt"), confirm_write=True, ledger_path=path)
    assert res["ok"] is False and res["error"] == "id_taken"
    assert path.read_bytes() == before


def test_patch_normalization_and_rejection() -> None:
    assert dr.normalize_patch("0.4") == "0.4.0"
    assert dr.normalize_patch(" 0.3.1B ") == "0.3.1b"
    assert dr.normalize_patch("1.0.0") == "1.0.0"
    for bad in ("", "latest", "0", "0.4.0.1", None):
        assert dr.normalize_patch(bad) is None
    res = dr.record_discovery(_record(patch="latest"))
    assert res["ok"] is False and any("patch" in p for p in res["problems"])


# ---------------------------------------------------------------- validation


def test_required_fields_and_unknown_fields() -> None:
    res = dr.record_discovery({"title": "x", "build_xml": "<x/>", "account_name": "me"})
    assert res["ok"] is False
    text = " ".join(res["problems"])
    assert "status" in text and "patch" in text and "summary is required" in text
    assert "unknown fields" in text and "build_xml" in text


def test_nested_unknown_fields_and_types() -> None:
    res = dr.record_discovery(
        _record(
            components={"uniques": "Heatshiver", "gloves": ["x"]},
            requirements=[{"type": "level", "value": [1]}],
            cost_floor={"amount": -1, "currency": ""},
            measured_improvement=[{"metric": "dps", "method": "guess"}],
        )
    )
    assert res["ok"] is False
    text = " ".join(res["problems"])
    assert "components has unknown fields" in text
    assert "requirements[0].value" in text
    assert "cost_floor.amount must be at least 0" in text
    assert "cost_floor.currency must not be empty" in text
    assert "method must be one of" in text
    assert "needs baseline and result" in text


def test_no_implicit_confirmation_or_title_collision(tmp_path):
    path = tmp_path / "ledger.json"
    assert not dr.record_discovery(_record(status="confirmed_in_game"))["ok"]
    assert dr.record_discovery(_record(title="Ice + Spark"), confirm_write=True, ledger_path=path)["saved"]
    assert not dr.record_discovery(_record(title="Ice - Spark"), confirm_write=True, ledger_path=path)["saved"]
    assert not dr.search_discoveries("?", ledger_path=path)["results"]


def test_evidence_rules_per_status() -> None:
    no_pob = dr.record_discovery(_record(measured_improvement=None))
    assert no_pob["ok"] is False and any("pob_tested needs" in p for p in no_pob["problems"])
    no_repro = dr.record_discovery(_record(status="confirmed", reproduction=None))
    assert no_repro["ok"] is False and any("reproduction" in p for p in no_repro["problems"])
    no_why = dr.record_discovery(_record(status="disproven", reproduction=None, limitations=None))
    assert no_why["ok"] is False
    no_source = dr.record_discovery(_record(provenance=None))
    assert no_source["ok"] is False and any("provenance.source" in p for p in no_source["problems"])
    bare_idea = dr.record_discovery(
        {"title": "Maybe ignite scales with Spirit", "status": "unverified", "patch": "0.4", "summary": "Idea."}
    )
    assert bare_idea["ok"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"summary": "Tested by someone@example.com"},
        {"setup": ["Saved under C:\\Users\\someone\\Documents\\build.xml"]},
        {"limitations": ["Account Exile#1234 reproduced it"]},
        {"provenance": {"source": "community_report", "references": ["https://pathofexile.com/account/view-profile/Someone"]}},
        {"summary": "POESESSID=abc"},
    ],
)
def test_personal_data_is_refused(tmp_path: Path, bad: dict) -> None:
    path = tmp_path / "ledger.json"
    res = dr.record_discovery(_record(**bad), confirm_write=True, ledger_path=path)
    assert res["ok"] is False and any("personal data" in p for p in res["problems"])
    assert not path.exists()


@pytest.mark.parametrize(
    "raw",
    [
        '<?xml version="1.0"?><PathOfBuilding2><Build/></PathOfBuilding2>',
        "eNrtXW1z2" + "A" * 300,
        "POE2GUIDE1:abcdef",
    ],
)
def test_raw_build_data_is_refused(raw: str) -> None:
    res = dr.record_discovery(_record(setup=[raw]))
    assert res["ok"] is False and any("raw build" in p for p in res["problems"])


# ---------------------------------------------------------------- search


def _seed(path: Path) -> None:
    _write_legacy(path)
    dr.record_discovery(_record(), confirm_write=True, ledger_path=path)
    dr.record_discovery(
        _record(patch="0.5.0", status="confirmed_in_game", provenance={"source": "in_game_test"}),
        confirm_write=True,
        ledger_path=path,
    )
    dr.record_discovery(
        {
            "title": "Impale and Rending Apex on spears",
            "key": "impale-spear",
            "status": "unverified",
            "patch": "0.4.1",
            "summary": "Idea: more Impale stacks with Rending Apex.",
            "mechanics": ["Impale"],
            "components": {"uniques": ["Rending Apex"], "skills": ["Twister"]},
        },
        confirm_write=True,
        ledger_path=path,
    )


def test_search_covers_old_and_new_entries_case_insensitively(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _seed(path)
    res = dr.search_discoveries("IMPALE", ledger_path=path)
    assert res["ok"]
    ids = [r["id"] for r in res["results"]]
    assert "impale-stacking-test" in ids and "impale-spear@0.4.1" in ids
    for r in res["results"]:
        assert {"id", "title", "status", "patch", "record_type", "auto_apply"} <= set(r)
        assert r["auto_apply"] is False
    legacy = next(r for r in res["results"] if r["id"] == "impale-stacking-test")
    assert legacy["record_type"] == "legacy_finding" and legacy["status"] == "unverified"
    assert legacy["raw_status"] == "needs_ingame_test" and legacy["has_match_conditions"] is True

    # Component names, keywords and mechanics are searchable.
    assert [r["id"] for r in dr.search_discoveries("heatshiver", patch="0.4.0", ledger_path=path)["results"]] == [
        "cast-on-critical-with-frostbolt-loop@0.4.0"
    ]
    assert dr.search_discoveries("coc", ledger_path=path)["total_matches"] == 2
    assert dr.search_discoveries("twister rending", ledger_path=path)["results"][0]["id"] == "impale-spear@0.4.1"
    assert dr.search_discoveries("spirit", ledger_path=path)["results"][0]["id"] == "poe2-spirit-reservation"
    assert dr.search_discoveries("nothing-matches-this", ledger_path=path)["results"] == []


def test_search_distinguishes_patches(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _seed(path)
    minor = dr.search_discoveries("frostbolt", patch="0.4", ledger_path=path)
    assert [r["patch"] for r in minor["results"]] == ["0.4.0"]
    exact = dr.search_discoveries("", patch="0.4.1", ledger_path=path)
    assert [r["id"] for r in exact["results"]] == ["impale-spear@0.4.1"]
    all_04 = {r["id"] for r in dr.search_discoveries("", patch="0.4", ledger_path=path)["results"]}
    assert all_04 == {
        "impale-stacking-test",
        "old-bleed-claim",
        "cast-on-critical-with-frostbolt-loop@0.4.0",
        "impale-spear@0.4.1",
    }
    assert dr.search_discoveries("", patch="0.5.0", ledger_path=path)["results"][0]["status"] == "confirmed_in_game"
    bad = dr.search_discoveries("", patch="next", ledger_path=path)
    assert bad["ok"] is False and bad["error"] == "invalid_patch"


def test_search_distinguishes_evidence_levels(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _seed(path)

    def ids(status: str) -> set[str]:
        return {r["id"] for r in dr.search_discoveries("", status=status, ledger_path=path)["results"]}

    assert ids("unverified") == {"impale-stacking-test", "impale-spear@0.4.1", "poe2-spirit-reservation"}
    assert ids("pob_tested") == {"cast-on-critical-with-frostbolt-loop@0.4.0"}
    assert ids("confirmed_in_game") == {"cast-on-critical-with-frostbolt-loop@0.5.0"}
    assert ids("confirmed") == ids("confirmed_in_game")
    assert ids("disproved") == {"old-bleed-claim"}
    assert ids("busted") == {"old-bleed-claim"}
    # Older statuses count as their evidence level; an unknown one is matched exactly.
    assert ids("needs_ingame_test") == ids("unverified")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"].append({"id": "odd", "title": "Odd", "status": "WIP", "patch": "0.4.0", "details": ""})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert ids("wip") == {"odd"}
    assert "odd" in ids("unverified")
    assert ids("Confirmed In Game") == ids("confirmed_in_game")


def test_search_limit_and_ranking(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _seed(path)
    res = dr.search_discoveries("", limit=2, ledger_path=path)
    assert res["count"] == 2 and res["total_matches"] == 6
    assert dr.search_discoveries("", limit=0, ledger_path=path)["count"] == 1
    assert dr.search_discoveries("", limit=10_000, ledger_path=path)["count"] == 6
    # With no query, stronger evidence comes first.
    assert res["results"][0]["status"] == "confirmed_in_game"
    # A title hit outranks a hit only in the text.
    ranked = dr.search_discoveries("frostbolt", ledger_path=path)["results"]
    assert all("Frostbolt" in r["title"] for r in ranked[:2])


def test_search_on_missing_and_corrupt_ledgers(tmp_path: Path) -> None:
    missing = dr.search_discoveries("x", ledger_path=tmp_path / "none.json")
    assert missing["ok"] and missing["results"] == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert dr.search_discoveries("x", ledger_path=bad)["error"] == "ledger_corrupt"
    res = dr.record_discovery(_record(), confirm_write=True, ledger_path=bad)
    assert res["error"] == "ledger_corrupt"
    assert bad.read_text(encoding="utf-8") == "{not json"


# ---------------------------------------------------------------- locking and schema


def test_concurrent_writers_keep_every_record(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    _write_legacy(path)
    workers = 8
    barrier = threading.Barrier(workers)
    errors: list[BaseException] = []

    def work(i: int) -> None:
        try:
            barrier.wait()
            for j in range(3):
                res = dr.record_discovery(_record(key=f"combo-{i}-{j}"), confirm_write=True, ledger_path=path)
                assert res["saved"], res
            ledger.record_finding(
                title=f"legacy {i}", category="x", status="hypothesis", details="d", ledger_path=path
            )
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    ids = {e["id"] for e in _entries(path)}
    assert {f"combo-{i}-{j}@0.4.0" for i in range(workers) for j in range(3)} <= ids
    assert len(ids) == 3 + workers * 3 + workers
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_record_schema_describes_the_contract() -> None:
    schema = dr.record_schema()
    assert schema["required"] == ["title", "status", "patch", "summary"]
    assert set(schema["statuses"]) == {"unverified", "pob_tested", "confirmed_in_game", "disproved"}
    for field in ("components", "requirements", "cost_floor", "measured_improvement", "setup",
                  "reproduction", "limitations", "provenance", "key"):
        assert field in schema["fields"]
    assert "confirm_write" in schema["storage"]
    json.dumps(schema)  # serializable for a tool reply
