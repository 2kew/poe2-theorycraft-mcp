"""Regression tests for patch freshness detection, live gem availability, ascendancy propagation, unlock chains, and live anoint recipes."""

from __future__ import annotations

import sqlite3

from poe2_mcp import db, interactions, optimizer, server


def test_patch_info_reports_freshness_block() -> None:
    info = server.get_patch_info()
    assert "freshness" in info
    fresh = info["freshness"]
    # "client_updated" only says that the game on this computer is newer than the last snapshot of its files.
    assert fresh["status"] in ("fresh", "client_updated")
    assert fresh["db_matches_pob2_head"] is True
    assert fresh["datamine_overlay_active"] is True
    assert bool(fresh["warnings"]) == (fresh["status"] == "client_updated")
    assert info["counts"].get("anoint_recipes", 0) > 500
    avail = info["counts"].get("gems_by_availability", {})
    assert avail.get("craftable", 0) > 500
    assert avail.get("retired_or_unavailable", 0) > 20


def test_retired_supports_filtered_by_default_and_live_supports_keep_metadata() -> None:
    retired = ("Poison I", "Bleed I", "Pinpoint Critical", "Excise", "Blindside", "Overextend")
    for name in retired:
        default_names = {g["name"] for g in server.search_gems(name, gem_type="Support", limit=25)}
        assert name not in default_names, f"Retired support '{name}' leaked into default search_gems"

    # Explicit opt-in still lets tools inspect legacy entries
    opt_in = server.search_gems("Poison I", gem_type="Support", limit=25, include_unavailable=True)
    poison_one = next((g for g in opt_in if g["name"] == "Poison I"), None)
    assert poison_one is not None
    assert poison_one["availability"] == "retired_or_unavailable"

    # Live Patch 1.0 supports expose true availability and Uncut Support Gem tier
    for name, expected_tier in (
        ("Find Weakness", 1),
        ("Supercritical", 3),
        ("Deadly Poison II", 4),
        ("Inner Rage", 5),
    ):
        hits = server.search_gems(name, gem_type="Support", limit=10)
        rec = next((g for g in hits if g["name"] == name), None)
        assert rec is not None, f"Live support '{name}' missing from search_gems"
        assert rec["availability"] == "craftable"
        assert rec["crafting_level"] == expected_tier
        assert rec["is_lineage"] is False


def test_optimizer_excludes_retired_supports() -> None:
    with db.connect_db() as conn:
        candidates, _ = optimizer._rank_compatible_supports(
            conn,
            active_gem_names=["Viper Strike"],
            existing_support_names=set(),
            all_used_support_names=set(),
            enforce_unique_supports=False,
            max_candidates=None,
            max_support_tier=None,
        )
    cand_set = set(candidates)
    for retired in ("Poison I", "Poison II", "Bleed I", "Pinpoint Critical", "Excise", "Blindside"):
        assert retired not in cand_set


def test_ascendancy_propagation_tags_lethal_venom_as_assassin() -> None:
    hits = server.search_passives("Lethal Venom")
    lv = next((p for p in hits if p["id"] == 22050), None)
    assert lv is not None
    assert lv["ascendancy"] == "Assassin"

    blocked = server.find_shortest_passive_path([45406], "Lethal Venom", allowed_ascendancy="Infiltrator")
    assert blocked["found"] is False
    assert "Assassin" in blocked.get("error", "")


def test_unlock_requires_and_live_anoint_recipes_exposed() -> None:
    cos_hits = server.search_passives("Commandments of Silence")
    cos = next((p for p in cos_hits if p["id"] == 49819), None)
    assert cos is not None
    assert cos.get("unlock_requires") == [{"id": 10451, "name": "Teachings of the Brotherhood"}]

    # Live 1.0 anoint recipes from BlightCraftingRecipes.datc64
    debt = next(
        (p for p in server.search_passives("A Debt to Darkness", node_type="Notable") if p["name"] == "A Debt to Darkness"),
        None,
    )
    assert debt is not None
    assert debt.get("anoint_recipe") == ["Greed", "Guilt", "Suffering"]

    disorient = next(
        (p for p in server.search_passives("Disorientation", node_type="Notable") if p["name"] == "Disorientation"),
        None,
    )
    assert disorient is not None
    assert disorient.get("anoint_recipe") == ["Disgust", "Paranoia", "Disgust"]


def test_stale_commit_triggers_stale_index_warning() -> None:
    # Build an in-memory DB with an intentionally mismatched pob2_commit to verify freshness detection
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    dump = {
        "tree_version": "1_0",
        "pob_version": "0.25.0",
        "classes": [{"id": 4, "name": "Shadow", "base_str": 7, "base_dex": 11, "base_int": 11, "start_node_id": 1, "ascendancies": []}],
        "passives": [
            {"id": 1, "name": "Shadow", "node_type": "ClassStart", "class_start_id": 4, "neighbors": [2], "stats": []},
            {"id": 2, "name": "Test Notable", "node_type": "Notable", "is_notable": True, "neighbors": [1], "stats": ["+10% Damage"]},
        ],
        "gems": [
            {
                "id": "g_retired",
                "name": "[DNT-UNUSED] Old Gem",
                "gem_type": "Support",
                "tags": ["support"],
                "stat_lines": ["+10% Damage"],
            }
        ],
        "uniques": [],
        "bases": [],
        "runes": [],
    }
    db.populate_from_dump(conn, dump, pob2_commit="0000000", datamine_snapshot=None)
    interactions.build_interaction_graph(conn)

    # [DNT-UNUSED] gem is automatically marked retired even without a datamine snapshot
    assert db.search_gems(conn, "Old Gem", gem_type="Support") == []
    assert len(db.search_gems(conn, "Old Gem", gem_type="Support", include_unavailable=True)) == 1

    info = db.get_patch_info(conn)
    assert info["freshness"]["status"] in ("stale_index", "client_updated")
    assert info["freshness"]["db_matches_pob2_head"] is False
    assert info["freshness"]["warnings"]
    conn.close()
