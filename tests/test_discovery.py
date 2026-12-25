"""Cross-module checks, including the same entry points a player agent sees."""
import asyncio

import pytest

from poe2_mcp import discovery, server


def test_mcp_exposes_discovery_and_no_implicit_writes():
    available = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"discover_builds", "investigate_mechanic", "test_interaction", "scan_unusual_modifiers",
            "search_discoveries", "record_discovery"} <= available
    assert server.record_discovery()["saved"] is False
    assert server.test_interaction("unused")["factor_schema"]["oneOf"]


@pytest.mark.parametrize("task,level", [("leveling_guide", 55), ("endgame_guide", 85)])
def test_preference_roundtrip(task, level):
    player = server.start_here(task, class_name="Shadow", weapon_type="daggers", main_skill="Cobra Lash")
    assert player["preferences"]["discover_builds"] == {
        "class_name": "Shadow", "weapon_type": "Dagger", "main_skill": "Cobra Lash", "level": level, "mode": "creative"
    }
    assert "discover_builds" in player["steps"][1] and "test_interaction" in player["steps"][2]
    hammer = server.start_here(task, weapon_type="big hammer", playstyle="clear", mode="discovery")
    assert hammer["preferences"]["discover_builds"]["weapon_type"] == "Two Hand Mace"
    assert hammer["preferences"]["discover_builds"]["playstyle"] == "clear"
    fast = server.start_here(task, mode="standard")
    assert not any("discover_builds" in step for step in fast["steps"])
    assert "discover_builds" not in server.start_here("improve_character")["preferences"]


def test_invalid_modes_do_not_start_a_worker():
    with pytest.raises(ValueError):
        server.start_here("leveling_guide", mode="mystery")
    with pytest.raises(ValueError):
        discovery.discover(None, None, "Shadow", 55, mode="mystery")


def test_specialists_are_independent_and_reproducible():
    result = server.investigate_mechanic("Cobra Lash", "Shadow", axis="crit")
    roles = {entry["role"]: entry for entry in result["independent_briefs"]}
    assert set(roles) == {"mechanics", "triggers", "scaling", "uniques"}
    assert roles["uniques"]["leads"] and all(r["type"] == "unique" for r in roles["uniques"]["leads"])
    assert set(result["after_research"]) == {"optimizer", "skeptic"}
    assert server.investigate_mechanic(**roles["scaling"]["tool_args"])["independent_briefs"] == [roles["scaling"]]
    with pytest.raises(ValueError):
        server.investigate_mechanic("x", role="bad")


def test_probes_retain_control_and_diversity_and_reject_failed_trials():
    concepts = [
        dict(id=k, skill=s, family=f, discovery_score=v) for k, s, f, v in
        [("base", "x", "hits", 1), ("p", "x", "channeled", 90), ("a", "y", "hits", 85), ("b", "z", "trigger", 95)]
    ]
    picks = discovery._shortlist(concepts, ["p", "b", "a"], 3)
    assert [c["id"] for c in picks] == ["base", "b", "a"]
    probes = [{"id": c["id"], "baseline": {"dps": 100, "sustained_dps": 15}} for c in concepts]
    probes[-1] = {"id": "b", "error": "failure"}
    assert [r["id"] for r in discovery._finalists(concepts, probes, 2)] == ["base", "p"]
    assert discovery._quality({"baseline": {"dps": 100, "sustained_dps": 0}}) == 0


def test_player_requests_use_real_control_copies_and_keep_skill_lock(monkeypatch, tmp_path):
    from poe2_mcp import ledger
    from poe2_mcp.pob_client import PoB2Client

    monkeypatch.setattr(ledger, "LEDGER_PATH", tmp_path / "trial.json")
    client = PoB2Client()
    monkeypatch.setattr(server, "get_pob_client", lambda: client)
    try:
        plan = server.discover_builds("Shadow", level=55, weapon_type="daggers", main_skill="Cobra Lash")
        assert plan["ok"] and plan["concepts"] and all(c["skill"] == "Cobra Lash" for c in plan["concepts"])
        assert plan["prototypes"] and plan["finalists"]
        assert len(plan["finalists"]) == 2
        control, alternative = plan["finalists"]
        assert "discovery_factors" not in control["draft_args"]
        assert alternative["draft_args"]["discovery_factors"] == alternative["setup_factors"]
        assert alternative["setup_factors"] and alternative["setup_reading"]
        assert alternative["factor_test"]["arms"]
        result = control
        assert result["draft_args"]["weapon_type"] == "Dagger"
        assert result["link_test"]["status"] == "measured"
        assert set(result["link_test"]["arms"]) == {"baseline", "a", "b", "both"}
        fast = server.discover_builds("Warrior", 55, weapon_type="big hammer", mode="standard")
        assert fast["benchmark"]["weapon"] == "Two Hand Mace" and "prototypes" not in fast
        assert not client.call("list_sessions")["build_ids"]
        assert not (tmp_path / "trial.json").exists()
    finally:
        client.close()


def test_caster_weapon_with_open_main_skill():
    from poe2_mcp.pob_client import PoB2Client

    client = PoB2Client()
    try:
        with server._conn() as conn:
            plan = discovery.discover(client, conn, "Witch", 20, weapon_type="Wand", mode="standard")
        assert plan["ok"] and plan["benchmark"]["skill"]
        assert discovery.drafting.ranked_weapon_class(plan["benchmark"]["weapon"]) == "Wand"
    finally:
        client.close()


def test_only_reproducible_setups_advance():
    concepts = [dict(id=k, skill="x", family=k, discovery_score=100) for k in ("base", "unmeasured")]
    probes = [dict(id=c["id"], baseline={"dps": 10}, hypothesis_only=i > 0) for i, c in enumerate(concepts)]
    assert discovery._finalists(concepts, probes, 2) == concepts[:1]


@pytest.mark.parametrize("label, expected", [("Two Hand Mace", "Two Hand Mace"),
                                             ("Wand, or any caster weapon", "Wand"),
                                             ("Quarterstaff", "Quarterstaff")])
def test_open_request_drafts_the_specific_measured_weapon(monkeypatch, label, expected):
    from poe2_mcp import discovery_concepts
    row = dict(skill="Measured skill", weapon=label)
    concept = dict(id="control", family="baseline", skill=row["skill"], discovery_score=1)
    monkeypatch.setattr(discovery.drafting, "rank_main_skills", lambda *a, **kw: dict(skills=[row], shortlist=[]))
    monkeypatch.setattr(discovery_concepts, "generate_concepts", lambda *a, **kw: dict(concepts=[concept]))
    monkeypatch.setattr(discovery, "_prior", lambda _: {})
    monkeypatch.setattr(discovery, "_snapshot", lambda *a: dict(
        id="control", skill=row["skill"], setup_factors=[], baseline={"dps": 10}))
    plan = discovery.discover(None, None, "Warrior", 55)
    assert plan["finalists"][0]["draft_args"]["weapon_type"] == expected


def test_setup_verifies_every_part():
    from copy import deepcopy
    from poe2_mcp import discovery_setup

    stats = {"skills": [{"is_main": True, "gems": [{"name": "Cobra Lash"}, {"name": "Deliberation"}]}],
             "equipment": {"Boots": {"rarity": "UNIQUE", "name": "Powertread"}},
             "character": {"allocated_node_ids": [123]}}
    changes = [{"kind": "unique", "name": "Powertread", "slot": "Boots"},
               {"kind": "passives", "nodes": [123]}, {"kind": "support", "name": "Deliberation"}]
    discovery_setup.verify(stats, changes, "Cobra Lash")
    for field in stats:
        lost = deepcopy(stats)
        lost[field].clear()
        if field == "character":
            lost[field]["allocated_node_ids"] = []
        with pytest.raises(ValueError):
            discovery_setup.verify(lost, changes, "Cobra Lash")
    stats["skills"][0]["gems"][1]["not_applied"] = True
    with pytest.raises(ValueError):
        discovery_setup.verify(stats, changes, "Cobra Lash")
    with pytest.raises(ValueError):
        discovery_setup.validate(None, changes)
