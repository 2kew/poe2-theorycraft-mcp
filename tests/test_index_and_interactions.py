"""Tests for PoE2 1.0 SQLite/FTS5 index, passive BFS routing, and mechanic interaction discovery."""

from __future__ import annotations

from poe2_mcp import db, interactions


def test_index_patch_1_0_and_classes() -> None:
    with db.connect_db() as conn:
        info = db.get_patch_info(conn)
        assert info["tree_version"] == "1_0"
        assert info["counts"]["passives"] > 1000
        assert info["counts"]["gems"] > 200
        assert info["counts"]["uniques"] > 200
        assert info["counts"]["mechanic_nodes"] > 500
        assert info["counts"]["mechanic_edges"] > 1000

        class_names = {c["name"] for c in info["classes"]}
        assert {"Ranger", "Shadow", "Duelist", "Witch", "Monk", "Druid"}.issubset(class_names)

        sh = db.get_class_overview(conn, "Shadow")
        assert sh["class"]["name"] == "Shadow"
        assert {a["name"] for a in sh["class"]["ascendancies"]} == {"Assassin", "Infiltrator"}


def test_fts5_search_and_punctuation_safety() -> None:
    with db.connect_db() as conn:
        gems = db.search_gems(conn, "Cast on", limit=10)
        assert any("Cast on" in g["name"] for g in gems)

        ks = db.search_passives(conn, "Zealot's Oath", node_type="Keystone")
        assert any(k["name"] == "Zealot's Oath" for k in ks)

        uniques = db.search_uniques(conn, "Voltaxic", limit=5)
        assert any("Voltaxic Rift" in u["name"] for u in uniques)

        br = db.search_bases_and_runes(conn, "Soul Core", kind="runes", limit=5)
        assert len(br["runes"]) > 0


def test_bfs_shortest_path() -> None:
    with db.connect_db() as conn:
        ov = db.get_class_overview(conn, "Ranger")
        start_id = ov["class"]["start_node_id"]
        path = db.find_shortest_passive_path(conn, [start_id], "Resonance")
        assert path["found"] is True
        assert path["target_name"] == "Resonance"
        assert path["extra_points"] >= 1
        assert len(path["path_ids"]) == path["extra_points"]


def test_shared_start_respects_class_ascendancies() -> None:
    with db.connect_db() as conn:
        start = db.get_class_overview(conn, "Shadow")["class"]["start_node_id"]
        monk_node = conn.execute(
            "SELECT id FROM passives WHERE ascendancy = 'Acolyte of Chayula' AND node_type = 'Notable' LIMIT 1"
        ).fetchone()[0]
        route = db.find_shortest_passive_path
        assert route(conn, [start], monk_node, class_name="monk")["found"]
        assert not route(conn, [start], monk_node, class_name="Shadow")["found"]
        assert not route(conn, [start], 49220, "Infernalist", "Shadow")["found"]
        assert not route(conn, [start, monk_node], 49220, class_name="Shadow")["found"]
        assert route(conn, [start], 12799, "assassin", "shadow")["extra_points"] == 2


def test_synergies_loops_stacks_and_pivots() -> None:
    with db.connect_db() as conn:
        syn = interactions.find_synergies(conn, "Frenzy Charge", limit=10)
        assert len(syn["synergies"]) > 0
        assert any(s["name"] in ("Resonance", "Avidity", "Darkray Vectors", "Valako's Roar") for s in syn["synergies"])

        loops = interactions.find_mechanic_loops(conn, limit=10)
        assert len(loops) > 0
        assert all(len(l["chain"]) >= 2 for l in loops)
        assert all(len(l["verification_risks"]) >= 1 for l in loops)

        stacks = interactions.find_scaling_stacks(conn, "mana", limit=10)
        assert stacks["total_matches"] > 20
        assert len(stacks["top_stack_pieces"]) > 0

        # One passive is Crashing Wave for a Monk and Assassinate (Critical Damage) for a Shadow.
        def crit(class_name: str) -> set[str]:
            found = interactions.find_scaling_stacks(conn, "crit", class_name=class_name, limit=2000)["top_stack_pieces"]
            return {m["name"] for m in found}

        assert "Assassinate" in crit("Assassin") and "Crashing Wave" not in crit("Assassin")
        assert "Assassinate" not in crit("Monk")

        piv_shadow = interactions.suggest_pivots(conn, "Shadow", level=93, budget="mid")
        assert piv_shadow["class"] == "Shadow"
        assert len(piv_shadow["pivots"]) == 2
        assert all(len(p["synergy_uniques"]) > 0 for p in piv_shadow["pivots"])

        piv_deadeye = interactions.suggest_pivots(conn, "Deadeye", level=90, budget="league_start")
        assert piv_deadeye["selected_ascendancy"] == "Deadeye"
        assert len(piv_deadeye["pivots"]) == 1
        assert "frenzy_charge" in piv_deadeye["pivots"][0]["core_mechanics"]
