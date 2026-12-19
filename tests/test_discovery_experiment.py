"""Two-factor discovery experiments: synthetic worker for the logic, one real PoB2 run."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from poe2_mcp import db
from poe2_mcp import discovery_experiment as de


class FakeWorker:
    """Answers the worker actions an experiment uses, with damage from a formula over the build's state."""

    def __init__(self, dps: Callable[[dict[str, Any]], float], *, fail: Callable[[str, dict[str, Any]], None] | None = None) -> None:
        self.dps = dps
        self.fail = fail
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.not_applied: set[str] = set()
        self.item_lines: dict[str, list[str]] = {}  # item name -> lines PoB2 uses only in part
        self.main_skill_after_unique: str | None = None
        self.minion = False
        self.sessions: dict[str, dict[str, Any]] = {
            "src": {"supports": [], "config": {}, "items": {}, "passives": set(), "level": 70}
        }
        self.n = 0

    # -- stats ----------------------------------------------------------
    def _stats(self, bid: str) -> dict[str, Any]:
        s = self.sessions[bid]
        dps = float(self.dps(s))
        name = self.main_skill_after_unique if (self.main_skill_after_unique and s["items"]) else "Boneshatter"
        gems = [{"name": "Boneshatter", "support": False, "level": 20}] + [
            {"name": n, "support": True, "level": 1, **({"not_applied": True} if n in self.not_applied else {})} for n in s["supports"]
        ]
        off: dict[str, Any] = {
            "combined_dps": dps, "total_dps": dps, "total_dot_dps": 0, "main_skill_name": name, "main_socket_group": 1,
            "main_skill_stat_set_index": 1, "main_skill_stat_set_label": "Initial Strike", "enemy": s["config"].get("enemyIsBoss", "Pinnacle"),
            "speed": 2.0, "mana_cost": 5.0 + 2 * len(s["supports"]), "hit_chance": 90,
        }  # fmt: skip
        if self.minion:
            off["minion"] = {"note": "minions"}
        return {
            "character": {"level": s["level"], "class_name": "Warrior", "allocated_node_ids": list(s["passives"]), "passive_points_used": len(s["passives"]), "ascendancy_points_used": 0},
            "offense": off,
            "defense": {"life": 2000, "mana": 300, "mana_regen": 12.0, "phys_max_hit": 3000, "fire_max_hit": 2500, "cold_max_hit": 2500,
                        "lightning_max_hit": 2500, "chaos_max_hit": 2000, "total_ehp": 5000, "fire_res": 75, "cold_res": 75,
                        "lightning_res": 75, "chaos_res": 0, "movement_speed_mod": 1.1, "spirit_unreserved": 0},
            "skills": [{"index": 1, "is_main": True, "enabled": True, "label": "", "main_active_skill": 1, "gems": gems}],
            "warnings": ["Unmet Strength" for _ in s["items"] if self.item_lines],
            "attributes": {},
            "equipment": dict(s["items"]),
        }

    # -- worker protocol ---------------------------------------------------
    def call(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append((action, params))
        if self.fail:
            self.fail(action, params)
        bid = params.get("build_id")
        if action == "clone_build":
            self.n += 1
            new = f"clone{self.n}"
            self.sessions[new] = copy.deepcopy(self.sessions[params["source_build_id"]])
            return {"build_id": new, "stats": self._stats(new)}
        if action == "delete_session":
            self.sessions.pop(bid, None)
            return {"deleted": bid}
        if action == "config_options":
            return {"options": [{"var": "enemyLevel", "type": "number"}, {"var": "buffOnslaught", "type": "check"}, {"var": "enemyIsBoss", "type": "list", "values": ["None", "Boss", "Pinnacle"]}]}
        s = self.sessions[bid]
        if action == "set_skill_group":
            s["supports"] = [g["name"] for g in params["gems"][1:]]
        elif action == "equip_item":
            s["items"][params["slot_name"]] = params["raw_text"].splitlines()[1]
            st = self._stats(bid)
            st["equipped_slot"] = params["slot_name"]
            return {"build_id": bid, "stats": st}
        elif action == "modify_passives":
            s["passives"] |= set(params["alloc_ids"])
        elif action == "set_config":
            s["config"].update(params["config"])
        elif action == "audit_unparsed_mods":
            items = [{"item_name": n, "line": line, "status": "partial_ignored"} for n in s["items"].values() for line in self.item_lines.get(n, [])]
            return {"build_id": bid, "stats": self._stats(bid), "items": items, "gems": [], "passives": [], "custom_mod_blocks": []}
        elif action != "get_stats":
            raise AssertionError(f"unexpected action {action}")
        return {"build_id": bid, "stats": self._stats(bid)}

    def clean(self) -> bool:
        return set(self.sessions) == {"src"}

    def actions(self) -> set[str]:
        return {a for a, _ in self.calls}


SUPPORT = {"kind": "support", "name": "Brutality I"}
ONSLAUGHT = {"kind": "config", "config": {"buffOnslaught": True}}
UNIQUE = {"kind": "unique", "name": "Brain Rattler"}


def mult(s: dict[str, Any], base: float = 100.0) -> float:
    return base * (1.5 if "Brutality I" in s["supports"] else 1) * (1.2 if s["config"].get("buffOnslaught") else 1)


# ---------------------------------------------------------------------------
# Schema and refusals
# ---------------------------------------------------------------------------


def test_factor_schema_lists_every_kind_and_its_examples_validate() -> None:
    schema = de.factor_schema()
    kinds = [v["title"] for v in schema["oneOf"]]
    assert kinds == ["support", "unique", "item", "passives", "config"]
    for v in schema["oneOf"]:
        assert v["additionalProperties"] is False and "kind" in v["required"]
        normalized, problems = de.validate_factor(v["examples"][0])
        assert problems == [] and normalized["kind"] == v["title"]


@pytest.mark.parametrize(
    ("a", "b", "needle"),
    [
        ({"kind": "tool", "name": "x"}, SUPPORT, "Unknown factor kind"),
        ({"kind": "support", "name": "Brutality I", "action": "export_build"}, ONSLAUGHT, "Unknown key"),
        ({"kind": "support", "name": "  "}, ONSLAUGHT, "empty"),
        ({"kind": "passives", "nodes": []}, ONSLAUGHT, "non-empty list"),
        ({"kind": "config", "config": {}}, SUPPORT, "at least one"),
        ({"kind": "support", "name": "Admixture"}, ONSLAUGHT, "no longer in the current game"),
        ({"kind": "support", "name": "Boneshatter"}, ONSLAUGHT, "not a support gem"),
        ({"kind": "unique", "name": "Brain Rat"}, SUPPORT, "No unique is named exactly"),
        (SUPPORT, dict(SUPPORT), "same change"),
        (UNIQUE, {"kind": "unique", "name": "Chober Chaber"}, "second would replace the first"),
        (ONSLAUGHT, {"kind": "config", "config": {"buffOnslaught": False}}, "overwrite"),
        (SUPPORT, {"kind": "config", "config": {"conditionOnslaught": True}}, "Unknown config input"),
        (SUPPORT, {"kind": "config", "config": {"enemyIsBoss": "Huge"}}, "does not accept"),
    ],
)
def test_bad_or_conflicting_factors_are_refused_before_any_clone(a: dict[str, Any], b: dict[str, Any], needle: str) -> None:
    worker = FakeWorker(mult)
    res = de.run_experiment(worker, "src", a, b)
    assert res["ok"] is False and res["error"] == "invalid_factor"
    assert needle in res["message"]
    assert "clone_build" not in worker.actions() and worker.clean()


def test_impossible_item_needs_simulation_only() -> None:
    bad = {"kind": "item", "slot": "Gloves", "raw_text": "Rarity: Rare\nGrim Grip\nRiveted Mitts\n+900 to maximum Life"}
    _, problems = de.validate_factor(bad)
    assert problems and "simulation_only" in problems[0]
    ok, problems = de.validate_factor({**bad, "simulation_only": True})
    assert problems == [] and ok["_item_check"]["obtainable"] is False


def test_guard_allows_only_listed_actions_on_own_clones() -> None:
    worker = FakeWorker(mult)
    guard = de._Guard(worker, "src")
    for action, params in [
        ("export_build", {"build_id": "src"}),
        ("set_config", {"build_id": "src", "config": {}}),
        ("delete_session", {"build_id": "src"}),
        ("clone_build", {"source_build_id": "other"}),
    ]:
        with pytest.raises(PermissionError):
            guard.call(action, **params)
    bid = guard.call("clone_build", source_build_id="src")["build_id"]
    guard.call("set_config", build_id=bid, config={"buffOnslaught": True})
    assert guard.cleanup() == {"clones_created": 1, "clones_deleted": 1, "not_deleted": []}
    assert worker.clean()


# ---------------------------------------------------------------------------
# Interaction maths
# ---------------------------------------------------------------------------


def test_independent_multipliers_are_labelled_and_every_clone_is_deleted() -> None:
    worker = FakeWorker(mult)
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert res["ok"] and res["status"] == "measured"
    up = res["uplift_over_baseline"]
    assert up["a"]["raw"] == {"abs": 50.0, "pct": 50.0} and up["b"]["raw"]["pct"] == 20.0 and up["both"]["raw"]["pct"] == 80.0
    raw = res["interaction"]["raw"]
    assert raw["label"] == "independent_multipliers"
    assert raw["multiplicative_expected"] == 180.0 and raw["additive_expected"] == 170.0 and raw["excess_vs_additive"] == 10.0
    assert res["order_check"]["consistent"] is True
    assert res["cleanup"] == {"clones_created": 5, "clones_deleted": 5, "not_deleted": []} and worker.clean()
    assert worker.actions() <= de.ALLOWED_ACTIONS
    # The player's build is only read, never changed.
    assert all(p.get("build_id") != "src" for a, p in worker.calls if a in de._MUTATING_ACTIONS)
    assert "Nothing here is verified in game" in res["claim_scope"]
    assert "verified" not in str({k: v for k, v in res.items() if k != "claim_scope"}).lower()
    assert any("falsified" in step for step in res["falsification"])
    # The support costs mana, so its sustained uplift is below the raw one and both are reported.
    assert up["a"]["sustained"]["pct"] < up["a"]["raw"]["pct"]
    assert res["variants"]["a"]["grade"] is not None and res["variants"]["a"]["hit_limits"]["phys"] == 3000


@pytest.mark.parametrize(
    ("formula", "label"),
    [
        (lambda s: 100 + 10 * ("Brutality I" in s["supports"]) + 20 * bool(s["config"].get("buffOnslaught")), "additive"),
        (lambda s: 100 * (3 if ("Brutality I" in s["supports"] and s["config"].get("buffOnslaught")) else 1.1 if s["supports"] or s["config"] else 1), "more_than_independent"),
        (lambda s: 100 * (1.05 if ("Brutality I" in s["supports"] and s["config"].get("buffOnslaught")) else 1.5 if s["supports"] or s["config"] else 1), "less_than_either_expectation"),
    ],
)
def test_interaction_labels(formula: Callable[[dict[str, Any]], float], label: str) -> None:
    res = de.run_experiment(FakeWorker(formula), "src", SUPPORT, ONSLAUGHT)
    assert res["interaction"]["raw"]["label"] == label


def test_zero_baseline_has_no_multiplicative_expectation() -> None:
    worker = FakeWorker(lambda s: 50 * ("Brutality I" in s["supports"]) + 30 * bool(s["config"].get("buffOnslaught")))
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    raw = res["interaction"]["raw"]
    assert raw["multiplicative_expected"] is None and "baseline is 0" in raw["multiplicative_note"]
    assert raw["additive_expected"] == 80.0 and raw["label"] == "additive"
    assert res["uplift_over_baseline"]["a"]["raw"]["pct"] is None


    assert "disproves additivity" in " ".join(res["falsification"])


def test_source_id_never_becomes_an_experiment_clone():
    worker = FakeWorker(mult)
    call = worker.call
    worker.call = lambda action, **kw: {"build_id": "src"} if action == "clone_build" else call(action, **kw)
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert res["status"] == "invalid" and worker.clean()
    assert res["cleanup"]["clones_created"] == 0
    assert not worker.actions() & {"set_skill_group", "set_config", "delete_session"}


def test_enemy_swap_is_not_an_interaction():
    worker = FakeWorker(mult)
    res = de.run_experiment(worker, "src", SUPPORT, {"kind": "config", "config": {"enemyIsBoss": "Boss"}}, check_order=False)
    assert res["interaction"] is None and res["status"] == "partial"
    assert "Reverse the order" not in " ".join(res["falsification"])


def test_minion_damage_withholds_the_sustained_interaction() -> None:
    worker = FakeWorker(mult)
    worker.minion = True
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert res["interaction"]["raw"]["label"] == "independent_multipliers"
    assert "withheld" in res["interaction"]["sustained"]


# ---------------------------------------------------------------------------
# Invalid, partial and failing variants
# ---------------------------------------------------------------------------


def test_a_failing_factor_withholds_the_interaction_and_still_cleans_up() -> None:
    def fail(action: str, params: dict[str, Any]) -> None:
        if action == "equip_item":
            raise RuntimeError("PoB2 crashed")

    worker = FakeWorker(mult, fail=fail)
    res = de.run_experiment(worker, "src", SUPPORT, UNIQUE)
    assert res["status"] == "partial" and res["interaction"] is None
    assert "PoB2 crashed" in res["variants"]["b"]["error"] and "a" in res["uplift_over_baseline"] and "b" not in res["uplift_over_baseline"]
    assert any("Nothing is extrapolated" in c for c in res["caveats"])
    assert worker.clean() and res["cleanup"]["clones_deleted"] == res["cleanup"]["clones_created"]


def test_an_escaping_error_still_deletes_every_clone(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = FakeWorker(mult)
    calls = {"n": 0}
    real = de._measure

    def measure(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 2:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(de, "_measure", measure)
    with pytest.raises(KeyboardInterrupt):
        de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert worker.clean()


def test_a_failed_baseline_makes_the_experiment_invalid() -> None:
    def fail(action: str, params: dict[str, Any]) -> None:
        if action == "audit_unparsed_mods":
            raise RuntimeError("no stats")

    worker = FakeWorker(mult, fail=fail)
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert res["status"] == "invalid" and res["interaction"] is None and res["uplift_over_baseline"] == {}
    assert worker.clean()


def test_a_support_pob2_does_not_apply_is_not_measured() -> None:
    worker = FakeWorker(mult)
    worker.not_applied = {"Brutality I"}
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert res["status"] == "partial" and res["interaction"] is None
    assert any("does not support the main skill" in m for m in res["variants"]["a"]["blocking"])


def test_unreported_enemy_level_change_is_not_counted():
    result = de.run_experiment(FakeWorker(mult), "src", SUPPORT, {"kind": "config", "config": {"enemyLevel": 80}})
    assert result.get("status") != "measured" and not result.get("interaction")


@pytest.mark.parametrize("field", ["enemy_level", "character_level"])
def test_passive_that_changes_effective_levels_invalidates_comparison(field):
    worker = FakeWorker(mult)
    call = worker.call

    def level_change(action, **kw):
        response = call(action, **kw)
        if action == "audit_unparsed_mods":
            char = response["stats"]["character"]
            increase = int(bool(char["allocated_node_ids"]))
            if field == "enemy_level":
                response["build_context"] = {"enemy_level": 70 + increase}
            else:
                char["level"] += increase
        return response

    worker.call = level_change
    result = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade"]}, ONSLAUGHT)
    assert result["status"] == "partial" and result["interaction"] is None
    assert field in str(result["variants"]["a"]["blocking"])


def test_incomplete_passives_and_unapplied_choices_are_blocked():
    worker = FakeWorker(mult)
    call = worker.call
    def partial(action, **kw):
        if action == "modify_passives":
            kw["alloc_ids"] = kw["alloc_ids"][:1]
        return call(action, **kw)
    worker.call = partial
    result = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade", "Behemoth"]}, ONSLAUGHT)
    assert result["status"] == "partial" and "requested nodes" in str(result["variants"]["a"]["blocking"])
    result = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade"], "choices": {"Heavy Blade": "bad"}}, ONSLAUGHT)
    assert result["status"] == "partial" and "requested choice" in str(result["variants"]["a"]["blocking"])


def test_a_change_of_main_skill_is_not_compared() -> None:
    worker = FakeWorker(mult)
    worker.main_skill_after_unique = "Mace Strike"
    res = de.run_experiment(worker, "src", SUPPORT, UNIQUE)
    assert res["status"] == "partial" and res["interaction"] is None
    assert res["comparability"]["b"]["same_main_skill_and_conditions"] is False
    assert any("Not the same main skill" in m for m in res["variants"]["b"]["blocking"])


def test_lines_pob2_ignores_and_new_warnings_are_reported() -> None:
    worker = FakeWorker(mult)
    worker.item_lines = {"Brain Rattler": ["Your Hits are Crushing Blows"]}
    res = de.run_experiment(worker, "src", SUPPORT, UNIQUE)
    b = res["variants"]["b"]
    assert b["unparsed_or_partial_lines_added"][0]["line"] == "Your Hits are Crushing Blows"
    assert b["warnings_added"] and any("ignores or uses only in part" in c for c in res["caveats"])
    assert res["variants"]["b"]["applied"][0]["equipped_slot"] == "Weapon 1"


def test_passives_report_points_and_refuse_a_no_op() -> None:
    worker = FakeWorker(lambda s: 100 + 25 * bool(s["passives"]))
    res = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade"]}, ONSLAUGHT)
    assert res["status"] == "measured"
    assert res["variants"]["a"]["applied"][0]["points_spent"]["passive"] == 1

    worker = FakeWorker(lambda s: 100)
    with db.connect_db() as conn:
        worker.sessions["src"]["passives"] = set(db.resolve_passive_ids(conn, ["Heavy Blade"]))
    res = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade"]}, ONSLAUGHT)
    assert res["status"] == "partial" and any("No passive point was spent" in m for m in res["variants"]["a"]["blocking"])


def test_support_already_socketed_or_full_group_is_blocking() -> None:
    worker = FakeWorker(mult)
    worker.sessions["src"]["supports"] = ["Brutality I"]
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert any("already in the main skill's group" in m for m in res["variants"]["a"]["blocking"])

    worker = FakeWorker(mult)
    worker.sessions["src"]["supports"] = ["Heavy Swing", "Concentrated Area", "Acrimony", "Aftershock I", "Advancing Storm"]
    res = de.run_experiment(worker, "src", SUPPORT, ONSLAUGHT)
    assert any("support sockets of the main skill are full" in m for m in res["variants"]["a"]["blocking"])
    res = de.run_experiment(worker, "src", {**SUPPORT, "replace": "Heavy Swing"}, ONSLAUGHT)
    assert res["status"] == "measured" and res["variants"]["a"]["applied"][0]["replaced_support"] == "Heavy Swing"


# ---------------------------------------------------------------------------
# Feasibility: point budgets, attributes and Spirit of every measured variant
# ---------------------------------------------------------------------------

HEAVY_BLADE = {"kind": "passives", "nodes": ["Heavy Blade"]}
BEHEMOTH = {"kind": "passives", "nodes": ["Behemoth"]}


def patched(worker: FakeWorker, edit: Callable[[str, dict[str, Any], dict[str, Any]], None]) -> FakeWorker:
    """Let ``edit(action, stats, response)`` change what the worker reports, in the real field shape."""
    call = worker.call

    def wrapped(action: str, **kw: Any) -> dict[str, Any]:
        res = call(action, **kw)
        if isinstance(res.get("stats"), dict):
            edit(action, res["stats"], res)
        return res

    worker.call = wrapped  # type: ignore[method-assign]
    return worker


def test_combination_over_the_point_budget_is_blocked_while_each_factor_alone_is_legal() -> None:
    # Level 30: at most 53 points with every quest (29 + 24). Three sets could share 48 more.
    worker = FakeWorker(lambda s: 100 * (1.3 if len(s["passives"]) == 1 else 1.8 if s["passives"] else 1))
    worker.sessions["src"]["level"] = 30

    def points(action: str, stats: dict[str, Any], res: dict[str, Any]) -> None:
        stats["character"]["passive_points_used"] = 52 * len(stats["character"]["allocated_node_ids"])

    res = de.run_experiment(patched(worker, points), "src", HEAVY_BLADE, BEHEMOTH)
    v, feas = res["variants"], res["feasibility"]
    assert res["status"] == "partial" and res["interaction"] is None
    assert v["baseline"]["measurement"] == v["a"]["measurement"] == v["b"]["measurement"] == "comparable"
    assert feas["a"]["passive_points"]["status"] == "possible_with_quests_ahead_of_level" and feas["a"]["timing"] and not feas["a"]["issues"]
    assert set(res["uplift_over_baseline"]) == {"a", "b"} and "measurement" not in res["uplift_over_baseline"]["a"]
    both = v["both"]
    assert both["measurement"] == "diagnostic_only" and both["raw_dps"] == 180.0  # the number is kept for diagnosis
    assert feas["both"]["passive_points"] == {
        "used": 104, "most_possible": 53, "usual_by_level": 39, "extra_from_items_and_passives": 0,
        "weapon_set_nodes_seen": 0, "weapon_set_sharing_allowance": 48, "status": "impossible",
    }  # fmt: skip
    assert feas["both"]["codes"] == ["passive_points_impossible"] and feas["both"]["new_vs_baseline"] == ["passive_points_impossible"]
    assert any("Impossible point totals" in m and "Remove at least 3 passive points" in m for m in both["blocking"])
    assert v["both_reversed"]["measurement"] == "diagnostic_only"
    assert worker.clean() and res["cleanup"]["not_deleted"] == []


@pytest.mark.parametrize(("seen_per_set", "measurement"), [(0, "bare_prototype"), (5, "comparable")])
def test_weapon_set_spending_is_not_blocked(seen_per_set: int, measurement: str) -> None:
    worker = FakeWorker(mult)
    worker.sessions["src"]["level"] = 30

    def weapon_sets(action: str, stats: dict[str, Any], res: dict[str, Any]) -> None:
        stats["character"]["passive_points_used"] = 58  # 5 over the 53 a level 30 character has, unless shared by weapon sets
        if action == "audit_unparsed_mods":
            res["passives"] = [{"node_id": 900 + 10 * ws + i, "node_name": f"n{ws}{i}", "weapon_set": ws, "line": "x", "status": "unparsed"}
                               for ws in (1, 2) for i in range(seen_per_set)]  # fmt: skip

    res = de.run_experiment(patched(worker, weapon_sets), "src", SUPPORT, ONSLAUGHT)
    assert res["status"] == "measured" and res["interaction"] is not None
    assert {v["measurement"] for v in res["variants"].values()} == {measurement}
    pp = res["feasibility"]["baseline"]["passive_points"]
    assert pp["weapon_set_nodes_seen"] == 2 * seen_per_set
    if measurement == "bare_prototype":
        assert pp["status"] == "only_with_weapon_set_sharing" and "weapon-set passives" in res["feasibility"]["a"]["issues"][0]
        assert res["uplift_over_baseline"]["a"]["measurement"] == "bare_prototype" and res["interaction"]["measurement"] == "bare_prototype"
        assert res["feasibility"]["a"]["new_vs_baseline"] == []
    else:
        assert pp["status"] != "impossible" and "measurement" not in res["interaction"]


def test_more_than_eight_ascendancy_points_blocks_the_variant_and_says_how_to_fix_it() -> None:
    worker = FakeWorker(lambda s: 100 * (1.4 if s["passives"] else 1) * (1.2 if s["config"].get("buffOnslaught") else 1))

    def asc(action: str, stats: dict[str, Any], res: dict[str, Any]) -> None:
        stats["character"]["ascendancy_points_used"] = 9 if stats["character"]["allocated_node_ids"] else 6

    res = de.run_experiment(patched(worker, asc), "src", HEAVY_BLADE, ONSLAUGHT)
    v, feas = res["variants"], res["feasibility"]
    assert res["status"] == "partial" and res["interaction"] is None and set(res["uplift_over_baseline"]) == {"b"}
    assert v["a"]["measurement"] == "diagnostic_only" and v["a"]["raw_dps"] == 140.0
    assert feas["a"]["ascendancy_points"] == {"used": 9, "most_possible": 8, "usual_by_level": 6, "status": "impossible"}
    assert any("Remove 1 ascendancy passives" in m for m in v["a"]["blocking"])
    assert feas["baseline"]["ascendancy_points"]["status"] == "ok" and v["b"]["measurement"] == "comparable"
    assert worker.clean()


def test_ascendancy_points_ahead_of_level_are_timing_not_a_block() -> None:
    worker = FakeWorker(mult)
    worker.sessions["src"]["level"] = 30
    res = de.run_experiment(patched(worker, lambda a, st, r: st["character"].update(ascendancy_points_used=6)), "src", SUPPORT, ONSLAUGHT)
    asc = res["feasibility"]["baseline"]["ascendancy_points"]
    assert res["status"] == "measured" and asc["status"] == "possible_with_trials_ahead_of_level" and asc["usual_by_level"] == 2
    assert res["variants"]["baseline"]["measurement"] == "comparable" and res["feasibility"]["baseline"]["timing"]


def test_unmet_attributes_and_negative_spirit_leave_a_marked_bare_prototype() -> None:
    worker = FakeWorker(lambda s: mult(s) * (1.25 if s["items"] else 1))

    def gear(action: str, stats: dict[str, Any], res: dict[str, Any]) -> None:
        stats["attributes"] = {"str": 100, "dex": 40, "int": 20, "req_str": 150 if stats["equipment"] else 90, "req_dex": 0, "req_int": 0}
        stats["defense"]["spirit_unreserved"] = -30 if stats["equipment"] else 10

    res = de.run_experiment(patched(worker, gear), "src", SUPPORT, UNIQUE)
    v, feas = res["variants"], res["feasibility"]
    assert res["status"] == "measured" and res["interaction"]["measurement"] == "bare_prototype"
    assert res["interaction"]["bare_prototype_variants"] == ["b", "both"]
    assert v["baseline"]["measurement"] == v["a"]["measurement"] == "comparable"
    assert v["b"]["measurement"] == "bare_prototype" and not v["b"]["blocking"]
    assert feas["b"]["unmet_attributes"] == {"str": 50.0} and feas["b"]["spirit_unreserved"] == -30
    assert feas["b"]["codes"] == ["unmet_strength", "negative_spirit"] == feas["b"]["new_vs_baseline"]
    assert any("Unmet Strength: 100 of the 150" in i for i in feas["b"]["issues"])
    assert any("Free 30 Spirit" in c for c in feas["b"]["corrections"])
    up = res["uplift_over_baseline"]
    assert up["b"]["measurement"] == "bare_prototype" and up["b"]["raw"]["pct"] == 25.0 and "measurement" not in up["a"]
    assert any("Bare prototype measurement" in c for c in res["caveats"])


def test_an_impossible_baseline_invalidates_the_experiment_but_keeps_every_number() -> None:
    worker = FakeWorker(mult)
    res = de.run_experiment(patched(worker, lambda a, st, r: st["character"].update(passive_points_used=200)), "src", SUPPORT, ONSLAUGHT)
    assert res["status"] == "invalid" and res["uplift_over_baseline"] == {} and res["interaction"] is None
    assert all(v["measurement"] == "diagnostic_only" and v["raw_dps"] > 0 for v in res["variants"].values())
    assert res["feasibility"]["baseline"]["passive_points"]["status"] == "impossible"
    assert worker.clean() and res["cleanup"]["clones_deleted"] == 5


# ---------------------------------------------------------------------------
# One real PoB2 experiment
# ---------------------------------------------------------------------------


def test_real_pob2_experiment_support_and_onslaught() -> None:
    from poe2_mcp.pob_client import PoB2Client

    client = PoB2Client()
    try:
        bid = client.call("create_build", class_name="Warrior", level=60, name="ExperimentTest")["build_id"]
        client.call("equip_item", build_id=bid, raw_text="Rarity: Rare\nDoom Bash\nTemple Maul\nAdds 30 to 50 Physical Damage", slot_name="Weapon 1")
        client.call("set_skill_group", build_id=bid, gems=[{"name": "Boneshatter"}], set_as_main=True)
        before = client.call("get_stats", build_id=bid)["stats"]

        res = de.run_experiment(client, bid, SUPPORT, ONSLAUGHT)

        assert res["ok"] and res["status"] == "measured", res.get("caveats")
        assert res["metric"]["name"] == "combined_dps"
        base, both = res["variants"]["baseline"], res["variants"]["both"]
        assert base["main_skill"]["name"] == both["main_skill"]["name"] == "Boneshatter"
        assert base["raw_dps"] == pytest.approx(before["offense"]["combined_dps"], rel=1e-3)
        up = res["uplift_over_baseline"]
        assert up["a"]["raw"]["pct"] > 0 and up["b"]["raw"]["pct"] > 0
        assert res["interaction"]["raw"]["label"] in {"independent_multipliers", "additive", "more_than_independent", "less_than_either_expectation", "between_additive_and_multiplicative"}
        assert res["order_check"]["consistent"] is True
        assert base["sustained_dps"] is not None and base["grade"]["grade"]
        # The feasibility summary reads the worker's real fields.
        feas = res["feasibility"]["baseline"]
        assert feas["passive_points"]["used"] == before["character"]["passive_points_used"]
        assert feas["ascendancy_points"]["used"] == before["character"]["ascendancy_points_used"]
        assert {"str", "dex", "int", "req_str", "req_dex", "req_int"} <= set(before["attributes"])
        short = {k: before["attributes"][f"req_{k}"] - before["attributes"][k] for k in ("str", "dex", "int")}
        assert feas["unmet_attributes"] == {k: pytest.approx(v) for k, v in short.items() if v > 0}
        assert feas["spirit_unreserved"] == before["defense"]["spirit_unreserved"]
        assert base["measurement"] == ("bare_prototype" if feas["issues"] else "comparable")
        assert res["cleanup"] == {"clones_created": 5, "clones_deleted": 5, "not_deleted": []}
        assert client.call("list_sessions")["build_ids"] == [bid]
        after = client.call("get_stats", build_id=bid)["stats"]
        assert after["offense"]["combined_dps"] == pytest.approx(before["offense"]["combined_dps"], rel=1e-6)
        assert [g["name"] for g in after["skills"][-1]["gems"]] == [g["name"] for g in before["skills"][-1]["gems"]]
    finally:
        client.close()
