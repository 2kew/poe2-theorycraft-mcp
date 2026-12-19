"""Player-facing comparisons, locked setups and reserve prototypes."""
import pytest

from poe2_mcp import discovery, discovery_concepts, draft_preferences, server


def experiment(values=(100, 150, 120, 184), *, sustained=(100, 130, 115, 120)):
    variants = {
        key: {"raw_dps": raw, "sustained_dps": sustain, "hit_limits": {"phys": 1000, "fire": 6360}}
        for key, raw, sustain in zip(("baseline", "a", "b", "both"), values, sustained)
    }
    variants["both"]["hit_limits"] = {"phys": 1200, "fire": 2313}
    return {"status": "measured", "variants": variants, "uplift_over_baseline": {"both": {}},
            "interaction": {"raw": {"label": "more_than_independent"}, "sustained": {"label": "additive"}}}


def test_best_single_factor_outperforms_the_pair_despite_an_impressive_raw_result(monkeypatch):
    result = experiment()
    result["variants"]["a"]["hit_limits"]["fire"] = 4626
    from poe2_mcp import discovery_experiment
    for module in (discovery_experiment, discovery):
        monkeypatch.setattr(module, "run_experiment", lambda *a, **kw: result)
    monkeypatch.setattr(server, "get_pob_client", lambda: None)
    full = server.test_interaction("trial", {}, {})["comparison"]
    compact = discovery._pair_test(None, None, "trial", [{}, {}])
    assert full == compact["comparison"]
    assert full["raw"]["extra_dps"] == 34
    assert full["outcome"] == "no_sustained_advantage"
    assert full["sustained"]["best_simpler_arm"] == compact["best_sustained_arm"] == "a"
    assert full["sustained"]["extra_dps"] == -10
    assert full["sustained"]["extra_pct"] == -7.69
    assert full["hit_losses_vs_baseline"] == {"fire": {"from": 6360, "to": 2313, "loss_pct": 63.6}}
    assert full["sustained"]["hit_losses_vs_simpler"]["fire"]["loss_pct"] == 50.0


def test_ties_zero_unknown_and_incomplete_measurements(monkeypatch):
    tied = experiment(sustained=(100, 80, 90, 100.1))
    tied["interaction"]["sustained"]["tolerance"] = 0.2
    comp = discovery.comparison(tied)
    assert comp["sustained"]["best_simpler_arm"] == "baseline"
    assert not comp["sustained"]["beats_simpler"]
    monkeypatch.setattr(discovery, "run_experiment", lambda *a, **kw: tied)
    assert discovery._pair_test(None, None, "trial", [{}, {}])["best_sustained_arm"] == "both"
    assert discovery.comparison(experiment(sustained=(0, 0, 0, 15)))["sustained"]["extra_pct"] is None
    unknown = discovery.comparison(experiment(sustained=(20, None, 30, 40)))
    assert "sustained" not in unknown and unknown["outcome"] == "sustain_unknown"
    blocked = {"status": "partial", "variants": {"both": {"blocking": ["Over budget"]}}}
    assert discovery.comparison(blocked) == {"issues": {"both": ["Over budget"]}, "outcome": "inconclusive"}


def test_ineligible_gear_does_not_hide_prototype_requirements(monkeypatch):
    result = experiment()
    result["variants"]["b"]["feasibility"] = {"issues": ["Missing Dexterity"]}
    monkeypatch.setattr(discovery, "run_experiment", lambda *a, **kw: result)
    compact = discovery._pair_test(None, None, "trial", [{}, {}])
    assert compact["comparison"]["issues"] == {"b": ["Missing Dexterity"]}
    assert compact["comparison"]["measurement"] == "bare_prototype"
    assert compact["cautions"]


def test_count_actual_weapon_sets_instead_of_assuming_sharing():
    from poe2_mcp.discovery_experiment import _feasibility
    from poe2_mcp.progression_validation import most_passive_points

    cap = most_passive_points(55)
    char = {"level": 55, "passive_points_used": cap + 1, "ascendancy_points_used": 9}
    counts = {"used": cap + 1, "weapon_sets": [0, 0, 0], "extra": 0, "weapon_set_limit": 24,
              "ascendancy": 8, "secondary_ascendancy": 1}
    audit = {"build_context": {"passive_allocation": counts}}
    with server._conn() as conn:
        def check():
            return _feasibility({"character": char}, audit, conn)

        assert "passive_points_impossible" in check()[0]["codes"]
        counts["weapon_sets"] = [1, 1, 0]
        assert not check()[1]  # Two parallel points cost one. The two ascendancies have separate caps.
        counts["weapon_sets"] = [0, 0, 0]
        counts["extra"] = 1
        assert not check()[1]
        counts.update(used=cap + 5, extra=0, weapon_sets=[3, 2, 3], third_set_unlocked=False)
        assert "third_weapon_set_locked" in check()[0]["codes"] and check()[1]
        counts.pop("third_set_unlocked")
        assert "third_weapon_set_unverified" in check()[0]["codes"] and not check()[1]
        counts["third_set_unlocked"] = True
        assert not check()[1]  # The largest of all three sets costs three.
        counts["weapon_sets"] = [25, 6, 0]
        assert "weapon_set_points_impossible" in check()[0]["codes"]
        assert check()[0]["passive_points"]["status"] == "impossible"
        counts.update(weapon_sets=[3, 2, 3], secondary_ascendancy=9)
        assert check()[1]


def test_real_audit_includes_weapon_points_even_when_all_lines_parse():
    from poe2_mcp.pob_client import PoB2Client

    worker = PoB2Client()
    try:
        bid = worker.call("create_build", class_name="Shadow", level=55, name="Set count")["build_id"]
        for mode, node in enumerate((7809, 31172), 1):
            worker.call("modify_passives", build_id=bid, alloc_ids=[node], dealloc_ids=[],
                        attr_switches={}, weapon_set=mode, passive_choices={})
        audit = worker.call("audit_unparsed_mods", build_id=bid)
        counts = audit["build_context"]["passive_allocation"]
        one, two, three = counts["weapon_sets"]
        assert one > 0 and two > 0 and three == 0
        assert counts["used"] == one + two
        assert counts["weapon_set_limit"] >= max(one, two)
        assert counts["third_set_unlocked"] is False

        duelist = worker.call("create_build", class_name="Duelist", ascendancy="Master at Arms",
                              level=55, name="Third set")["build_id"]
        worker.call("modify_passives", build_id=duelist, alloc_ids=[50042], dealloc_ids=[],
                    attr_switches={}, weapon_set=0, passive_choices={})  # Manifold Master
        unlocked = worker.call("audit_unparsed_mods", build_id=duelist)["build_context"]["passive_allocation"]
        assert unlocked["third_set_unlocked"] is True
    finally:
        worker.close()


def test_legacy_unknown_allocation_may_share_points_across_three_sets():
    from poe2_mcp.discovery_experiment import _feasibility
    from poe2_mcp.progression_validation import most_passive_points

    char = {"level": 55, "passive_points_used": most_passive_points(55) + 30}
    with server._conn() as conn:
        result, blocked = _feasibility({"character": char}, {}, conn)
    assert not blocked and "passive_points_need_weapon_sets" in result["codes"]
    # Manifold Master converts six points per set. Force a second SQL chunk and a duplicate ID.
    char.update(passive_points_used=138, allocated_node_ids=[*range(-500, 0), 50042, 50042])
    with server._conn() as conn:
        result, blocked = _feasibility({"character": char}, {}, conn)
        assert not blocked and result["passive_points"]["weapon_set_sharing_allowance"] == 60
        assert "passive_points_need_weapon_sets" in result["codes"]
        char["passive_points_used"] += 1
        assert _feasibility({"character": char}, {}, conn)[1]


def test_duplicate_support_pairs_leave_room_for_another_finalist():
    a, b = ({"kind": "support", "name": name} for name in ("Fire Attunement", "Heavy Swing"))
    def same(x, y):
        return discovery._same_draft({"skill": "Slam", "setup_factors": [x, y]},
                                     {"skill": "Slam", "setup_factors": [y, x]})
    assert same(a, b)
    assert not same(a, {"kind": "passives", "nodes": [7809]})


def test_failed_or_duplicate_optimizations_leave_space_for_the_next_idea(monkeypatch):
    rows = [{"skill": k, "weapon": "Dagger"} for k in ("Control", "First", "Backup", "Unused")]
    concepts = [dict(id=str(i), skill=rows[j]["skill"], family=str(i), discovery_score=100 - i)
                for i, j in enumerate((0, 1, 0, 2, 3))]
    monkeypatch.setattr(discovery.drafting, "rank_main_skills", lambda *a, **kw: dict(skills=rows, shortlist=[]))
    monkeypatch.setattr(discovery_concepts, "generate_concepts", lambda *a, **kw: dict(concepts=list(concepts)))
    monkeypatch.setattr(discovery, "_prior", lambda _: {})
    attempted = []

    def snapshot(_client, _conn, _row, _class, _asc, _level, concept, optimize, blocked=frozenset()):
        if optimize:
            attempted.append(concept["id"])
            if concept["skill"] == "First":
                raise ValueError("Path too long")
        return dict(id=concept["id"], skill=concept["skill"], baseline={"dps": 10}, setup_factors=[])

    monkeypatch.setattr(discovery, "_snapshot", snapshot)
    result = discovery.discover(None, None, "Shadow", 55)
    assert [f["skill"] for f in result["finalists"]] == ["Control", "Backup"]
    assert attempted == ["0", "1", "3"]
    assert next(p for p in result["prototypes"] if p["id"] == "1")["hypothesis_only"]
    attempted.clear()
    monkeypatch.setattr(discovery_concepts, "generate_concepts", lambda *a, **kw: dict(concepts=concepts[:3]))
    short = discovery.discover(None, None, "Shadow", 55)
    assert short["finalist_shortfall"] == 1
    assert attempted == ["0", "1"]
    assert [f["skill"] for f in short["finalists"]] == ["Control"]


@pytest.mark.parametrize("skill, keyword", [("Duplicity", "incoming hit"), ("Blade Vortex", "Impales")])
def test_conditional_attack_remains_available_when_requested(skill, keyword):
    with server._conn() as conn:
        desc = conn.execute("SELECT description FROM gems WHERE name=? AND availability='craftable'", (skill,)).fetchone()[0]
        gate = draft_preferences.setup_requirement(desc)
        assert keyword in gate
        assert discovery.drafting._read_skill(conn, skill, 55)["setup_requirement"] == gate
        rows = [{"skill": skill, "weapon": "Dagger", "setup_requirement": gate, "needs_setup": True},
                {"skill": "Viper Strike", "weapon": "Dagger"}]
        args = dict(ranked_rows=rows, class_name="Shadow", weapon_type="Dagger", level=55)
        assert discovery_concepts.generate_concepts(conn, **args)["concepts"][0]["skill"] == "Viper Strike"
        locked = discovery_concepts.generate_concepts(conn, main_skill=skill, **args)["concepts"][0]
        assert locked["skill"] == skill and gate in locked["requirements"]
