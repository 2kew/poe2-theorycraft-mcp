"""Focused regressions for datamine calibration (P3), discovery/optimizer/sim/ledger (P4), and index/worker ops (P5)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import combat_sim, datamine, db, interactions, ledger, optimizer, tree_layout
from poe2_mcp.config import DATA_DIR, DATAMINE_DIR

SNAPSHOT = DATAMINE_DIR / "latest_snapshot.json"


def _snapshot_gems() -> dict[str, dict[str, Any]]:
    if not SNAPSHOT.exists():
        pytest.skip("datamine snapshot not present")
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    return {g["name"]: g for g in snap.get("gems") or []}


# ---------------------------------------------------------------------------
# P3: datamine foreign keys, units, proxy calibration
# ---------------------------------------------------------------------------


class _FakeTable:
    def __init__(self, rows: dict[int, dict[str, Any]]) -> None:
        self._rows = rows

    def get(self, idx: Any) -> dict[str, Any] | None:
        return self._rows.get(idx) if isinstance(idx, int) else None


def test_weapon_requirements_follow_schema_foreign_keys_only() -> None:
    tables = {
        "activeskillweaponrequirement": _FakeTable({0: {"WieldableClasses": [1, 0, 7], "Junk": [3, 4]}}),
        "wieldableclasses": _FakeTable({0: {"ItemClass": 2}, 1: {"ItemClass": 5}}),
        "itemclasses": _FakeTable(
            {2: {"Name": "Daggers"}, 5: {"Name": "Claws"}, 3: {"Name": "Life Flasks"}, 4: {"Name": "Fishing Rods"}}
        ),
    }
    # Only ActiveSkills.WeaponRequirements -> WieldableClasses[] -> ItemClass -> ItemClasses.Name; the
    # unrelated integer columns (Junk) and dangling refs (7) must not leak in.
    reqs = datamine._resolve_weapon_reqs({"WeaponRequirements": 0, "Other": 3}, tables)
    assert reqs == ["Claws", "Daggers"]
    assert datamine._resolve_weapon_reqs({"WeaponRequirements": 9}, tables) == []


def test_weapon_tokens_map_item_classes_to_pob_weapon_types() -> None:
    assert datamine._weapon_tokens(["Quarterstaves"]) == {"quarterstaff"}
    assert datamine._weapon_tokens(["Unarmed"]) == {"none"}
    assert datamine._weapon_tokens(["One Hand Maces", "Daggers"]) == {"one hand mace", "dagger"}
    assert datamine._weapon_tokens("Staff, Two Hand Mace") == {"staff", "two hand mace"}


def test_snapshot_units_match_index_for_known_skills() -> None:
    gems = _snapshot_gems()
    bon = gems["Blade of Night"]
    assert bon["weapon_requirements"] == ["Daggers"]
    assert bon["attack_speed_mult_pct"] == 80  # signed -20 delta folded to percent
    assert bon["damage_effectiveness_pct"] == pytest.approx(172.0)
    with db.connect_db() as conn:
        row = conn.execute("SELECT * FROM gems WHERE name = 'Blade of Night'").fetchone()
        assert datamine._normalize_eff_pct(row["damage_eff"]) == pytest.approx(172.0)
        assert float(row["attack_speed_mult_pct"]) == pytest.approx(80.0)


def test_every_indexed_active_skill_self_proxies_with_zero_delta() -> None:
    gems = _snapshot_gems()
    with db.connect_db() as conn:
        conn.row_factory = sqlite3.Row
        indexed = {r[0].lower() for r in conn.execute("SELECT name FROM gems WHERE unique_triggered = 0")}
        checked = 0
        lagging = []
        for name, g in gems.items():
            if g.get("is_support") or name.lower() not in indexed:
                continue
            assert datamine._pick_proxy_gem(conn, g).lower() == name.lower()
            row = datamine._select_proxy_row(conn, name, g)
            cal = datamine.compute_proxy_calibration(g, row)
            if cal["mods"] or any(abs(v) >= 0.5 for v in cal["deltas"].values()):
                lagging.append((name, cal))
            checked += 1
        assert checked > 300
        # A balance hotfix reaches the game before PoB2. A wrong unit would show on far more skills than that.
        assert len(lagging) <= 5, lagging


def test_cross_proxy_calibration_signs_units_and_variants() -> None:
    gems = _snapshot_gems()
    with db.connect_db() as conn:
        conn.row_factory = sqlite3.Row
        # A "new" quarterstaff skill must land on a Quarterstaff proxy (Quarterstaves -> PoB2 "Quarterstaff").
        ice = dict(gems["Ice Strike"], name="Zz Unreleased Staff Strike")
        proxy = datamine._pick_proxy_gem(conn, ice)
        prow = datamine._select_proxy_row(conn, proxy, ice)
        assert "quarterstaff" in datamine._weapon_tokens(prow["weapon_types"])

        dagger_stab = conn.execute(
            "SELECT * FROM gems WHERE name = 'Dagger Stab' AND attack_speed_mult_pct = 100"
        ).fetchone()
        faster = {"name": "x", "gem_type": "Attack", "attack_speed_mult_pct": 120, "damage_effectiveness_pct": 312.0}
        assert datamine.compute_proxy_calibration(faster, dagger_stab)["mods"] == ["20% more Attack Speed"]
        slower = dict(faster, attack_speed_mult_pct=80, damage_effectiveness_pct=156.0)
        assert datamine.compute_proxy_calibration(slower, dagger_stab)["mods"] == [
            "20% less Attack Speed",
            "50% less Damage",
        ]
        # Attacks ignore cast time; spells use cast time (seconds vs ms) and never attack speed.
        attack_ct = dict(faster, attack_speed_mult_pct=100, cast_time_ms=500)
        assert datamine.compute_proxy_calibration(attack_ct, dagger_stab)["mods"] == []
        fireball = conn.execute("SELECT * FROM gems WHERE name = 'Fireball'").fetchone()
        spell = {"name": "y", "gem_type": "Spell", "cast_time_ms": 800, "attack_speed_mult_pct": 100, "crit_chance_pct": 7.0}
        expected = round((float(fireball["cast_time"]) / 0.8 - 1.0) * 100.0, 1)
        assert datamine.compute_proxy_calibration(spell, fireball)["deltas"]["speed_more_pct"] == expected

        # Same-name variants: a dual-wield datamined entry picks the dual-wield Dagger Stab row.
        dw = dict(gems["Dagger Stab"], attack_speed_mult_pct=130)
        row = datamine._select_proxy_row(conn, "Dagger Stab", dw)
        assert float(row["attack_speed_mult_pct"]) == pytest.approx(130.0)
        assert datamine.compute_proxy_calibration(dw, row)["mods"] == []


# ---------------------------------------------------------------------------
# P4: directional loops, optimizer filters, routing, combat sim, ledger
# ---------------------------------------------------------------------------


def test_causal_pairs_are_directional() -> None:
    assert interactions.extract_causal_pairs("Gain a Frenzy Charge when you Poison an Enemy") == {
        ("poison", "frenzy_charge")
    }
    assert interactions.extract_causal_pairs("While you have a Power Charge, 20% chance to Shock") == {
        ("power_charge", "shock")
    }
    # Flat stat grants / scalers never close a loop.
    assert interactions.extract_causal_pairs("15% increased Effect of your Mark Skills\n+20 to Spirit") == set()
    mech = interactions.extract_mechanics("Gain a Frenzy Charge when you Poison an Enemy")
    assert "frenzy_charge" in mech["generates"]
    assert "poison" in mech["consumes"] and "poison" not in mech["generates"]


def test_strict_loops_reject_shared_tag_chains() -> None:
    with db.connect_db() as conn:
        loose = interactions.find_mechanic_loops(conn, limit=30, strict_causal=False)
        strict = interactions.find_mechanic_loops(conn, limit=30)
        names = lambda loops: [{e["name"] for e in lp["entities"]} for lp in loops]  # noqa: E731
        assert any("Yriel's Fostering" in s for s in names(loose))
        assert not any("Yriel's Fostering" in s for s in names(strict))
        assert strict
        for lp in strict:
            keys = [e["entity_key"] for e in lp["entities"]]
            for i, key in enumerate(keys):
                txt, is_skill = interactions._entity_full_text(conn, key)
                pairs = interactions.extract_causal_pairs(txt, is_active_skill=is_skill)
                assert (lp["tags"][i - 1], lp["tags"][i]) in pairs, (lp["chain"], key)


def test_support_ranking_has_no_default_truncation_and_respects_tier_cap() -> None:
    with db.connect_db() as conn:
        everything, total = optimizer._rank_compatible_supports(conn, ["Blade of Night"], set(), set(), True, None)
        assert len(everything) == total > 120
        assert {"Cold Attunement", "Rapid Attacks I"} <= set(everything)

        excluded: list[str] = []
        t1, _ = optimizer._rank_compatible_supports(
            conn, ["Blade of Night"], set(), set(), True, None, max_support_tier=1, tier_excluded=excluded
        )
        tiers = optimizer._support_tier_map(conn)
        assert t1 and all(tiers.get(n.lower()) == 1 for n in t1)
        assert excluded and all(tiers.get(n.lower()) != 1 for n in excluded)
        assert "Zerphi's Infamy" in excluded and "Zerphi's Infamy" in everything
        assert "Rapid Attacks I" in t1

    assert optimizer.resolve_support_tier_cap(None, "act1_end") == 1
    assert optimizer.resolve_support_tier_cap(None, "act2_trial1") == 2
    assert optimizer.resolve_support_tier_cap(None, "endgame") is None
    assert optimizer.resolve_support_tier_cap(3, "act1_end") == 3
    with pytest.raises(ValueError):
        optimizer.resolve_support_tier_cap(None, "act9")


class _ScriptedClient:
    """Offline stand-in for PoB2Client: scripted eval_supports deltas and mana costs."""

    def __init__(self, table: dict[str, tuple[float, float]]) -> None:
        self.table = table
        self.evaluated: list[list[str]] = []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        if action == "get_stats":
            return {
                "stats": {
                    "skills": [
                        {"index": 1, "label": "", "gems": [{"name": "Blade of Night", "support": False, "level": 1}]}
                    ]
                }
            }
        if action == "eval_supports":
            self.evaluated.append(list(params["candidates"]))
            rows = [
                {
                    "name": n,
                    "applied": n in self.table,
                    "delta_combined_dps": self.table.get(n, (0.0, 10.0))[0],
                    "mana_cost": self.table.get(n, (0.0, 10.0))[1],
                }
                for n in params["candidates"]
            ]
            return {"baseline": {"mana_cost": 10.0}, "results": rows}
        if action == "unmapped_support_stats":
            return {"lines": []}
        if action == "audit_unparsed_mods":
            return {}
        raise AssertionError(action)


def test_optimize_supports_mana_budget_and_full_candidate_set() -> None:
    client = _ScriptedClient({"Rapid Attacks I": (50.0, 30.0), "Cold Attunement": (40.0, 12.0)})
    with db.connect_db() as conn:
        res = optimizer.optimize_supports(client, conn, "b1", max_mana_cost=20.0, progression_profile="act1_end")
    assert res["support_tier_cap"] == 1
    assert res["truncated_count"] == 0 and res["evaluated_candidates"] == res["total_eligible_candidates"]
    assert res["mana_rejected_count"] == 1
    assert res["top_supports"][0]["name"] == "Cold Attunement"
    assert all(r["within_mana_budget"] for r in res["top_supports"])


def test_routing_prefers_damage_over_attribute_travel_and_enforces_ascendancy() -> None:
    with db.connect_db() as conn:
        shadow = db.get_class_overview(conn, "Shadow")["class"]["start_node_id"]
        res = db.find_shortest_passive_path(conn, [shadow], 49220)
        assert res["extra_points"] == 5
        assert res["attribute_travel_nodes"] == 0
        assert res["path_ids"] == [10364, 42857, 7576, 33866, 49220]
        route = db.find_shortest_passive_path(conn, [shadow], "Assassinate", class_name="Shadow")
        assert route["target_name"] == "Assassinate"
        assert route["path_nodes"][4]["name"] == "Nimble Hands"

        start = conn.execute(
            "SELECT id FROM passives WHERE ascendancy = 'Assassin' AND node_type = 'AscendClassStart'"
        ).fetchone()[0]
        target = conn.execute(
            "SELECT id FROM passives WHERE ascendancy = 'Assassin' AND node_type = 'Notable' ORDER BY id LIMIT 1"
        ).fetchone()[0]
        ok = db.find_shortest_passive_path(conn, [start], target, allowed_ascendancy="Assassin")
        assert ok["found"] and start not in ok["path_ids"]
        assert ok["extra_points"] == len(ok["path_ids"])
        bad = db.find_shortest_passive_path(conn, [start], target, allowed_ascendancy="Infiltrator")
        assert bad["found"] is False and "conflicts" in bad["error"]
        assert not db.find_shortest_passive_path(conn, [start, shadow], 49220, "Infiltrator")["found"]
        typo = db.find_shortest_passive_path(conn, [start], target, allowed_ascendancy="Assasin")
        assert typo["found"] is False and "Unknown ascendancy" in typo["error"]


def test_class_aware_passive_lookup() -> None:
    with db.connect_db() as conn:
        assert db.resolve_passive_ids(conn, ["Nimble Hands", "Assassinate"], class_name="Shadow") == [49220, 34168]
        hits = db.search_passives(conn, "Nimble Hands", class_name="Shadow")
        assert hits and hits[0]["name"] == "Nimble Hands" and hits[0]["variant_class"] == "Shadow"
        assert db.search_passives(conn, "Nimble Hands", class_name="Ranger") == []
        with pytest.raises(ValueError):
            db.resolve_passive_ids(conn, ["Nimble Hands"], class_name="Ranger")


def test_combat_sim_event_specific_triggers() -> None:
    base = {"casts_per_sec": 4.0, "hits_per_cast": 2, "mana_cost": 5, "base_hit_damage": 100}
    res = {"max_mana": 2000, "mana_regen_per_sec": 500}
    # Explicit 0% crit stays 0 (was silently treated as 25%).
    zero = combat_sim.simulate_combat_loop(
        5.0, primary_skill=dict(base, crit_chance=0), triggers=[{"name": "CoC", "trigger_on": "crit"}], resources=res
    )
    assert zero["triggers"][0]["events_received"] == 0 and zero["triggers"][0]["procs"] == 0
    assert zero["assumed_defaults"] == ["primary_skill.ailment_chance missing -> assumed 35% untyped"]

    typed = combat_sim.simulate_combat_loop(
        5.0,
        primary_skill=dict(base, crit_chance=0, ailment_chances={"poison": 0.5}),
        triggers=[
            {"name": "OnShock", "trigger_on": "shock", "energy_per_event": 50},
            {"name": "OnPoison", "trigger_on": "poison", "energy_per_event": 50, "icd_ms": 0},
            {"name": "OnAny", "trigger_on": "ailment", "energy_per_event": 50, "icd_ms": 0},
        ],
        resources=res,
    )
    t = {x["name"]: x for x in typed["triggers"]}
    assert t["OnShock"]["procs"] == 0 and t["OnShock"]["events_received"] == 0
    assert t["OnPoison"]["procs"] > 0 and t["OnAny"]["procs"] > 0
    assert any("listens for shock" in n for n in typed["notes"])

    # Blocked counters count ticks, once per tick, never more than the simulated ticks.
    icd = combat_sim.simulate_combat_loop(
        5.0,
        primary_skill=dict(base, crit_chance=1.0, hits_per_cast=5, casts_per_sec=10),
        triggers=[{"name": "Slow", "trigger_on": "crit", "energy_per_event": 100, "icd_ms": 2000}],
        resources=res,
    )
    ticks = int(round(5000 / 33))
    assert icd["triggers"][0]["procs"] == 3
    assert icd["triggers"][0]["procs"] < icd["triggers"][0]["icd_blocked_ticks"] <= ticks
    assert icd["triggers"][0]["energy_wasted_at_cap"] > 0

    # Self-feed: a trigger whose own hits re-trigger it only cascades when can_feed_self is set.
    def _run(feed: bool) -> int:
        out = combat_sim.simulate_combat_loop(
            3.0,
            primary_skill=dict(base, crit_chance=0, casts_per_sec=1, hits_per_cast=1),
            triggers=[
                {"name": "Echo", "trigger_on": "hit", "energy_per_event": 100, "icd_ms": 0, "can_feed_self": feed}
            ],
            resources=res,
        )
        return out["triggers"][0]["procs"]

    assert _run(True) > _run(False) > 0

    with pytest.raises(ValueError):
        combat_sim.simulate_combat_loop(1.0, triggers=[{"trigger_on": "on_kill"}])


def test_ledger_matching_is_patch_and_prerequisite_strict(tmp_path: Path) -> None:
    lp = tmp_path / "ledger.json"
    lp.write_text(json.dumps({"version": 1, "entries": []}), encoding="utf-8")
    ledger.record_finding(
        "Venom Rule", "interaction", "confirmed", "d", patch="1.0.2",
        match_conditions={"passives": ["Lethal Venom"], "prerequisites": {"uniques": ["Bones of Ullr"]}},
        ledger_path=lp,
    )
    ledger.record_finding(
        "Old Patch Rule", "interaction", "confirmed", "d", patch="0.4.0",
        match_conditions={"passives": ["Lethal Venom"]}, ledger_path=lp,
    )
    ledger.record_finding(
        "Any Patch Rule", "interaction", "confirmed", "d", patch="0.4.0",
        match_conditions={"passives": ["Lethal Venom"], "any_patch": True}, ledger_path=lp,
    )
    ctx = {"allocated_nodes": ["Lethal Venom"], "equipped_items": ["Bones of Ullr, Silk Slippers"]}
    ids = {e["id"] for e in ledger.match_ledger_entries(ctx, ledger_path=lp)}
    assert ids == {"venom-rule", "any-patch-rule"}  # default patch 1.0 excludes the 0.4 entry
    ids_04 = {e["id"] for e in ledger.match_ledger_entries(ctx, ledger_path=lp, current_patch="0.4.1")}
    assert ids_04 == {"old-patch-rule", "any-patch-rule"}

    missing_prereq = dict(ctx, equipped_items=["Bones of Ullrich"])  # substring must not count
    assert "venom-rule" not in {e["id"] for e in ledger.match_ledger_entries(missing_prereq, ledger_path=lp)}

    with pytest.raises(ValueError):
        ledger.record_finding("Typo", "x", "confirmed", "d", match_conditions={"passive": ["A"]}, ledger_path=lp)


# ---------------------------------------------------------------------------
# P5: atomic index rebuild, authored tree order, worker recovery
# ---------------------------------------------------------------------------


def test_atomic_rebuild_keeps_live_reader_and_sidecars(tmp_path: Path) -> None:
    from scripts.build_index import build_index

    dump = DATA_DIR / "pob2_dump.json"
    if not dump.exists():
        pytest.skip("pob2_dump.json not present")
    target = tmp_path / "idx.db"
    first = build_index(use_existing_dump=True, db_path=target, dump_path=dump)
    assert first["install_mode"] == "replaced"

    reader = sqlite3.connect(str(target))
    try:
        reader.execute("PRAGMA journal_mode=WAL")
        reader.execute("CREATE TABLE stale_marker(x)")
        reader.commit()
        assert Path(str(target) + "-wal").exists()

        second = build_index(use_existing_dump=True, db_path=target, dump_path=dump)
        assert second["install_mode"] == "online_backup"
        # The live reader still works, sees the new index, and the WAL/SHM sidecars were not deleted.
        assert reader.execute("SELECT count(*) FROM gems").fetchone()[0] == second["counts"]["gems"]
        assert reader.execute("SELECT name FROM sqlite_master WHERE name = 'stale_marker'").fetchone() is None
        assert Path(str(target) + "-wal").exists() and Path(str(target) + "-shm").exists()
        assert reader.execute("PRAGMA quick_check").fetchone()[0] == "ok"

        # A build that fails validation never touches the published index and leaves no temp files.
        with pytest.raises(RuntimeError):
            build_index(use_existing_dump=True, db_path=target, dump_path=dump, min_counts={"gems": 10**9})
        assert reader.execute("SELECT count(*) FROM gems").fetchone()[0] == second["counts"]["gems"]
    finally:
        reader.close()
    assert not [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp") or ".tmp-" in p.name]


def test_authored_allocation_order_stays_connected() -> None:
    adj = {0: {1, 4}, 1: {0, 2}, 2: {1, 3}, 3: {2}, 4: {0, 5}, 5: {4}, 10: {11}, 11: {10}}
    order = tree_layout.compute_allocation_order([0, 1, 2, 3, 4, 5], adj, 0, authored_order=[3, 4, 5, 1, 2])
    # The viewer completes the path to the first requested target before changing branches.
    assert order == [0, 1, 2, 3, 4, 5]
    assert tree_layout.compute_allocation_order(
        [0, 1, 2, 3, 4, 5], adj, 0, authored_order=[5, 3]
    ) == [0, 4, 5, 1, 2, 3]
    order = tree_layout.compute_allocation_order(
        [0, 1, 2, 3, 4, 5, 10, 11], adj, 0, prev_order=[0, 4], authored_order=[11, 10, 1, 2, 3, 5]
    )
    # Preserve the previous stage and finish reachable nodes before disconnected islands.
    assert order == [0, 4, 1, 2, 3, 5, 10, 11]
    placed: set[int] = set()
    for i, n in enumerate(order):
        if i and n != 10:
            assert adj[n] & placed, n
        placed.add(n)


def _build_state(stats: dict[str, Any]) -> dict[str, Any]:
    # An unnamed build can acquire its build_id as a label on reload. Explicit names
    # are checked separately in test_encounter_session_name.py.
    character = {k: v for k, v in (stats.get("character") or {}).items() if k != "name"}
    return {"character": character, "dps": (stats.get("offense") or {}).get("combined_dps")}


def test_worker_recovers_checkpoints_without_replaying_failures() -> None:
    from poe2_mcp.pob_client import PoB2Client

    client = PoB2Client()
    try:
        bid = client.call("create_build", class_name="Shadow", level=20)["build_id"]
        client.call("set_config", build_id=bid, config={"enemyIsBoss": "Boss"})
        client.call(
            "set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Ice Strike", "level": 10}], set_as_main=True
        )
        before = client.call("get_stats", build_id=bid)["stats"]
        assert bid in client.checkpoint_ids()

        # A failing mutation is rolled back inside the worker (no half-applied state is persisted).
        with pytest.raises(RuntimeError):
            client.call("equip_item", build_id=bid, raw_text="not an item", slot_name="Weapon 1")
        assert _build_state(client.call("get_stats", build_id=bid)["stats"]) == _build_state(before)

        # A hung request is killed after its deadline; the next call restarts the worker and restores the
        # last good checkpoint instead of replaying the request that timed out.
        old_pid = client._proc.pid
        with pytest.raises(TimeoutError):
            client.call(
                "eval_supports",
                build_id=bid,
                group_index=1,
                candidates=["Rapid Attacks I", "Martial Tempo I", "Cold Attunement", "Concentrated Effect"] * 10,
                request_timeout=0.001,
            )
        after = client.call("get_stats", build_id=bid)["stats"]
        assert client._proc.pid != old_pid
        assert client.last_recovery and bid in client.last_recovery["restored_build_ids"]
        assert _build_state(after) == _build_state(before)

        client.call("delete_session", build_id=bid)
        assert bid not in client.checkpoint_ids()
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Second-pass regressions: sim cast accounting, ledger types, worker rollback/checkpoints,
# exact proxy overrides, loop enumeration, objective-consistent support fill.
# ---------------------------------------------------------------------------


def test_combat_sim_counts_every_cast_in_a_tick() -> None:
    # 25 casts/s with 100ms ticks: 2.5 casts per tick must all happen (was one per tick -> 20 casts).
    out = combat_sim.simulate_combat_loop(
        2.0,
        100,
        primary_skill={"casts_per_sec": 25, "mana_cost": 0, "crit_chance": 0, "ailment_chances": {"poison": 0.5}},
        triggers=[{"name": "P", "trigger_on": "poison", "energy_per_event": 1, "energy_threshold": 1e6, "icd_ms": 0}],
    )
    assert out["primary_skill"]["casts_attempted"] == out["primary_skill"]["casts_executed"] == 50
    assert out["damage"]["effective_dps_multiplier"] == pytest.approx(1.0)
    # Typed ailments of every cast in a tick are aggregated (50 casts * 1 hit * 50% poison).
    assert out["triggers"][0]["events_received"] == pytest.approx(25.0)

    # Each cast in a tick still pays its own cost: 100 mana / 10 per cast = exactly 10 casts, no regen.
    oom = combat_sim.simulate_combat_loop(
        2.0, 100, primary_skill={"casts_per_sec": 25, "mana_cost": 10}, resources={"max_mana": 100, "mana_regen_per_sec": 0}
    )
    assert oom["primary_skill"]["casts_executed"] == 10 and oom["primary_skill"]["oom_skips"] == 40
    assert oom["resources"]["time_to_oom_s"] == pytest.approx(0.4)

    # Absurd rates are clamped (bounded work) and reported, never silently.
    fast = combat_sim.simulate_combat_loop(2.0, 100, primary_skill={"casts_per_sec": 1e12, "mana_cost": 0})
    assert fast["primary_skill"]["casts_attempted"] == int(2 * combat_sim.MAX_CASTS_PER_SEC)
    assert fast["input_clamps"]
    with pytest.raises(ValueError):
        combat_sim.simulate_combat_loop(1.0, primary_skill={"casts_per_sec": float("nan")})

    # Interval triggers faster than the tick also fire every interval (50ms interval, 100ms ticks, 2s -> 40).
    iv = combat_sim.simulate_combat_loop(
        2.0, 100, primary_skill={"casts_per_sec": 1, "mana_cost": 0},
        triggers=[{"name": "I", "trigger_on": "interval", "interval_ms": 50}],
    )
    assert iv["triggers"][0]["events_received"] == pytest.approx(40.0)


def test_ledger_rejects_non_list_conditions_and_ignores_invalid_stored_entries(tmp_path: Path) -> None:
    lp = tmp_path / "ledger.json"
    lp.write_text(json.dumps({"version": 1, "entries": []}), encoding="utf-8")
    bad_conditions = [
        {"passives": "Lethal Venom"},  # a string would match its single characters
        {"skills": ["Ice Strike", 3]},
        {"uniques": [""]},
        {"prerequisites": {"uniques": "Bones of Ullr"}},
        {"prerequisites": {"passives": [None]}},
        {"passives": ["A"], "any_patch": "yes"},
        {"passives": ["A"], "match_mode": ["all"]},
    ]
    for mc in bad_conditions:
        with pytest.raises(ValueError):
            ledger.record_finding("Bad", "x", "confirmed", "d", match_conditions=mc, ledger_path=lp)

    # Hand-edited / legacy entries with invalid shapes never match (here: "a" in "Lethal Venom" chars).
    stored = {
        "version": 1,
        "entries": [
            {"id": "str-list", "patch": "1.0.0", "match_conditions": {"passives": "ab"}},
            {"id": "str-prereq", "patch": "1.0.0",
             "match_conditions": {"passives": ["a"], "prerequisites": {"passives": "a"}}},
            {"id": "truthy-any-patch", "patch": "0.4.0", "match_conditions": {"passives": ["a"], "any_patch": "false"}},
            {"id": "ok", "patch": "1.0.0", "match_conditions": {"passives": ["a"]}},
        ],
    }
    lp.write_text(json.dumps(stored), encoding="utf-8")
    ids = {e["id"] for e in ledger.match_ledger_entries({"allocated_nodes": ["a", "b"]}, ledger_path=lp)}
    assert ids == {"ok"}


class _FakeLuaRuntime:
    """Offline stand-in for the Lua side of PoB2Runtime: `state` is the build XML currently loaded in Lua."""

    def __init__(self) -> None:
        self.state: str | None = None
        self.fail: set[str] = set()
        self.bad_load_names: set[str] = set()
        self.loads: list[str] = []  # the display name of every tc_load_xml, in order

    def call(self, fn: str, *args: str) -> dict[str, Any]:
        if fn == "tc_save_xml":
            return {"xml": self.state}
        if fn == "tc_load_xml":
            self.loads.append(args[1])
            self.state = f"half-loaded:{args[1]}"
            if fn in self.fail or args[1] in self.bad_load_names:
                raise RuntimeError("load failed")
            self.state = args[0]
            return {"loaded": args[1]}
        if fn == "tc_new_build":
            self.state = "half-new"
            if fn in self.fail:
                raise RuntimeError("new build failed")
            self.state = f"<new {json.loads(args[0]).get('class_name')}/>"
            return {"character": {"name": json.loads(args[0]).get("name") or "Unnamed"}}
        if fn == "tc_set_config":
            self.state = f"{self.state}+cfg"
            if fn in self.fail:
                raise RuntimeError("config failed")
            return {}
        if fn == "tc_get_stats":
            return {"xml": self.state}
        raise AssertionError(fn)


def _fake_runtime() -> tuple[Any, _FakeLuaRuntime]:
    from poe2_mcp.pob_worker import PoB2Runtime

    lua = _FakeLuaRuntime()
    rt = PoB2Runtime.__new__(PoB2Runtime)
    rt.sessions = {}
    rt.active_build_id = None
    rt.display_names = {}
    rt._call = lua.call  # type: ignore[method-assign]
    return rt, lua


def test_worker_rolls_back_failed_create_clone_and_session_switch() -> None:
    rt, lua = _fake_runtime()
    rt.handle("create_build", {"build_id": "A", "class_name": "Shadow", "name": "Alpha"})
    rt.handle("set_config", {"build_id": "A", "config": {}})
    good = dict(rt.sessions)
    assert good == {"A": "<new Shadow/>+cfg"} and lua.state == good["A"]
    assert rt.display_names == {"A": "Alpha"}
    assert rt.checkpoint_for("set_config", {"build_id": "A"}) == {"build_id": "A", "xml": good["A"], "name": "Alpha"}
    assert rt.checkpoint_for("get_stats", {"build_id": "A"}) is None

    def _assert_rolled_back() -> None:
        assert rt.sessions == good
        assert rt.display_names == {"A": "Alpha"}
        assert rt.active_build_id == "A" and lua.state == good["A"]
        assert lua.loads[-1] == "Alpha"  # the rollback reload passed the build's name, not its id

    lua.fail = {"tc_new_build"}
    with pytest.raises(RuntimeError):
        rt.handle("create_build", {"build_id": "B", "class_name": "Ranger"})
    _assert_rolled_back()
    # A failed re-create of A under a new name keeps A's XML and its old name.
    with pytest.raises(RuntimeError):
        rt.handle("create_build", {"build_id": "A", "class_name": "Ranger", "name": "Replacement"})
    _assert_rolled_back()

    lua.fail = set()
    lua.bad_load_names = {"C"}
    with pytest.raises(RuntimeError):
        rt.handle("clone_build", {"source_build_id": "A", "new_build_id": "C"})
    _assert_rolled_back()  # the failed clone was never registered

    with pytest.raises(Exception):
        rt.handle("import_build", {"code_or_xml": "definitely not a build", "build_id": "D"})
    _assert_rolled_back()

    # A failed session switch (corrupt saved XML) reloads the previous build instead of keeping half-loaded state.
    rt.sessions["Z"] = "<corrupt/>"
    good = dict(rt.sessions)
    lua.bad_load_names = {"Z"}
    with pytest.raises(RuntimeError):
        rt.handle("get_stats", {"build_id": "Z"})
    _assert_rolled_back()
    # A mutation that fails after switching builds leaves both builds untouched.
    lua.bad_load_names = set()
    lua.fail = {"tc_set_config"}
    with pytest.raises(RuntimeError):
        rt.handle("set_config", {"build_id": "Z", "config": {}})
    _assert_rolled_back()

    # If even the rollback reload fails, no build stays active (the next use reloads from saved XML).
    lua.fail = {"tc_new_build", "tc_load_xml"}
    with pytest.raises(RuntimeError):
        rt.handle("create_build", {"build_id": "E"})
    assert rt.sessions == good and rt.active_build_id is None
    assert rt.display_names == {"A": "Alpha"}
    # The next use reloads A from its saved XML, still under its name.
    lua.fail = set()
    rt.handle("get_stats", {"build_id": "A"})
    assert lua.loads[-1] == "Alpha" and lua.state == good["A"]


def test_worker_rollback_restores_names_after_partial_replacement(monkeypatch: pytest.MonkeyPatch) -> None:
    rt, lua = _fake_runtime()
    rt.handle("create_build", {"build_id": "A", "class_name": "Shadow", "name": "Alpha"})
    original = dict(rt.sessions)
    set_name = rt._set_display_name

    def fail_after_rename(*args: Any) -> None:
        set_name(*args)
        assert rt.display_names["A"] == "Replacement"
        raise RuntimeError("after rename")

    monkeypatch.setattr(rt, "_set_display_name", fail_after_rename)
    with pytest.raises(RuntimeError, match="after rename"):
        rt.handle("create_build", {"build_id": "A", "class_name": "Ranger", "name": "Replacement"})
    assert rt.display_names == {"A": "Alpha"}
    assert rt.sessions == original and lua.state == original["A"]
    assert lua.loads[-1] == "Alpha"


class _RepeatingUuid:
    """uuid4 stand-in that returns the same value every time."""

    hex = "abcd" + "0" * 28


def test_worker_generated_ids_never_replace_an_open_build(monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2_mcp import pob_worker

    rt, lua = _fake_runtime()
    rt.handle("create_build", {"build_id": "A", "class_name": "Shadow", "name": "Alpha"})
    # An open build already holds the id the next generated clone id would take.
    rt.handle("create_build", {"build_id": "A_copy_abcd", "class_name": "Ranger", "name": "Occupant"})
    occupant_xml = rt.sessions["A_copy_abcd"]
    monkeypatch.setattr(pob_worker.uuid, "uuid4", lambda: _RepeatingUuid())

    # Even when every random id repeats, the worker picks an unused one and stops.
    clones = [rt.handle("clone_build", {"source_build_id": "A"})["build_id"] for _ in range(3)]
    assert clones == ["A_copy_abcd_2", "A_copy_abcd_3", "A_copy_abcd_4"]
    assert rt.sessions["A_copy_abcd"] == occupant_xml and rt.display_names["A_copy_abcd"] == "Occupant"
    assert all(c not in rt.display_names for c in clones)  # a clone is labelled by its own id

    # Throwaway-copy cleanup deletes only the copies; the occupant keeps its XML and name.
    for clone in clones:
        rt.handle("delete_session", {"build_id": clone})
    assert rt.sessions == {"A": rt.sessions["A"], "A_copy_abcd": occupant_xml}
    rt.handle("get_stats", {"build_id": "A_copy_abcd"})
    assert lua.loads[-1] == "Occupant" and lua.state == occupant_xml

    # Automatic create/import ids are just as safe; an explicit id still replaces an open build.
    first = rt.handle("create_build", {"class_name": "Shadow", "name": "First"})["build_id"]
    second = rt.handle("create_build", {"class_name": "Ranger"})["build_id"]
    assert (first, second) == ("build_abcd0000", "build_abcd0000_2")
    assert rt.display_names[first] == "First" and second not in rt.display_names
    from poe2_mcp.pob_codec import encode_pob_code

    third = rt.handle("import_build", {"code_or_xml": encode_pob_code("<PathOfBuilding2/>")})["build_id"]
    assert third == "build_abcd0000_3"
    explicit = rt.handle("clone_build", {"source_build_id": "A", "new_build_id": "A_copy_abcd"})["build_id"]
    assert explicit == "A_copy_abcd" and rt.sessions["A_copy_abcd"] == rt.sessions["A"]
    assert "A_copy_abcd" not in rt.display_names


def test_worker_restores_names_with_matching_checkpoints_and_reads_legacy_restores() -> None:
    rt, lua = _fake_runtime()
    rt.handle("create_build", {"build_id": "open", "class_name": "Shadow", "name": "Open Name"})
    res = rt.handle(
        "restore_sessions",
        {
            "sessions": {"named": "<a/>", "legacy": "<b/>", "open": "<other/>", "bad": "<c/>", "empty": ""},
            "display_names": {"named": "Named Build", "open": "Hijack", "bad": 7, "ghost": "No XML"},
        },
    )
    assert res == {"restored": ["named", "legacy", "bad"]}
    # Only restored builds take a name, only a non-empty string; an open build keeps its XML and name.
    assert rt.display_names == {"open": "Open Name", "named": "Named Build"}
    assert rt.sessions["open"] != "<other/>" and "ghost" not in rt.sessions
    for bid, shown in (("named", "Named Build"), ("legacy", "legacy"), ("bad", "bad")):
        rt.handle("get_stats", {"build_id": bid})
        assert lua.loads[-1] == shown

    # A restore payload from an older client (XML only, or a malformed names field) restores under build_ids.
    rt2, lua2 = _fake_runtime()
    assert rt2.handle("restore_sessions", {"sessions": {"x": "<x/>"}}) == {"restored": ["x"]}
    assert rt2.handle("restore_sessions", {"sessions": {"y": "<y/>"}, "display_names": ["y"]}) == {"restored": ["y"]}
    assert rt2.handle("restore_sessions", {"sessions": "not a mapping"}) == {"restored": []}
    assert rt2.display_names == {}
    rt2.handle("get_stats", {"build_id": "x"})
    assert lua2.loads[-1] == "x"

    # The checkpoint carries the name only while the build has one.
    assert rt.checkpoint_for("create_build", {"build_id": "open"})["name"] == "Open Name"
    rt.handle("create_build", {"build_id": "open", "class_name": "Ranger"})
    assert "name" not in rt.checkpoint_for("create_build", {"build_id": "open"})


_FAKE_WORKER = r'''
import json, sys, pathlib
d = pathlib.Path(sys.argv[1])
spawn_file = d / "spawns"
n = int(spawn_file.read_text()) + 1 if spawn_file.exists() else 1
spawn_file.write_text(str(n))
mode = (d / "mode").read_text() if (d / "mode").exists() else ""
log = open(d / "log", "a")
sys.stdout.write(json.dumps({"ready": True}) + "\n"); sys.stdout.flush()
sessions = {}
for line in sys.stdin:
    req = json.loads(line)
    a, p = req["action"], req.get("params") or {}
    log.write(f"{n}:{a}\n"); log.flush()
    resp = {"id": req.get("id"), "ok": True, "data": {}}
    if a == "shutdown":
        sys.stdout.write(json.dumps(resp) + "\n"); sys.stdout.flush()
        break
    if a == "crash":
        sys.exit(3)
    if a == "restore_sessions":
        with open(d / "restores", "a") as f:
            f.write(json.dumps(p) + "\n")
        if "fail_restore_on_2" in mode and n == 2:
            resp = {"id": req.get("id"), "ok": False, "error": "restore boom"}
        else:
            sessions.update(p["sessions"])
            resp["data"] = {"restored": sorted(p["sessions"])}
    elif a == "create_build":
        bid = p.get("build_id") or "b1"
        sessions[bid] = "<xml v1/>"
        resp["data"] = {"build_id": bid}
        if "no_inline" not in mode:
            resp["checkpoint"] = {"build_id": bid, "xml": sessions[bid]}
            if "named" in mode and p.get("name"):
                resp["checkpoint"]["name"] = p["name"]
            if "mismatched_name" in mode:
                resp["checkpoint"] = {"build_id": "someone_else", "xml": "<x/>", "name": "Wrong"}
    elif a == "delete_session":
        sessions.pop(p.get("build_id"), None)
        resp["data"] = {"deleted": p.get("build_id")}
    elif a == "get_session_xml":
        if "fail_snapshot" in mode:
            resp = {"id": req.get("id"), "ok": False, "error": "snapshot boom"}
        else:
            resp["data"] = {"build_id": p["build_id"], "xml": sessions[p["build_id"]]}
    elif a == "list_sessions":
        resp["data"] = {"build_ids": sorted(sessions)}
    sys.stdout.write(json.dumps(resp) + "\n"); sys.stdout.flush()
'''


def _fake_worker_client(tmp_path: Path, mode: str) -> Any:
    import sys

    from poe2_mcp.pob_client import PoB2Client

    script = tmp_path / "fake_worker.py"
    script.write_text(_FAKE_WORKER, encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    (state / "mode").write_text(mode, encoding="utf-8")
    client = PoB2Client(startup_timeout=30.0, request_timeout=30.0)
    client._worker_cmd = [sys.executable, str(script), str(state)]
    return client, state


def test_client_uses_inline_checkpoints_and_never_keeps_an_unrestored_worker(tmp_path: Path) -> None:
    client, state = _fake_worker_client(tmp_path, "fail_restore_on_2")
    try:
        assert client.call("create_build", build_id="b1")["build_id"] == "b1"
        assert client.checkpoint_ids() == ["b1"]
        assert "get_session_xml" not in (state / "log").read_text()  # no extra snapshot round trip

        with pytest.raises(RuntimeError):
            client.call("crash")
        # Restart #2 fails to restore: the call fails and no live, empty worker is left behind.
        with pytest.raises(RuntimeError, match="restore boom"):
            client.call("list_sessions")
        assert client._proc is None and client.checkpoint_ids() == ["b1"]
        # Restart #3 restores the checkpoint before serving the request.
        assert client.call("list_sessions")["build_ids"] == ["b1"]
        assert client.last_recovery and client.last_recovery["restored_build_ids"] == ["b1"]
    finally:
        client.close()


def _restores(state: Path) -> list[dict[str, Any]]:
    path = state / "restores"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_client_restores_names_only_from_matching_checkpoints(tmp_path: Path) -> None:
    client, state = _fake_worker_client(tmp_path, "named")
    try:
        client.call("create_build", build_id="named", name="Secret Name")
        client.call("create_build", build_id="plain")
        client.call("create_build", build_id="renamed", name="Old Name")
        client.call("create_build", build_id="renamed")  # an unnamed replacement clears the old name
        client.call("create_build", build_id="gone", name="Gone Name")
        client.call("delete_session", build_id="gone")
        client.call("create_build", build_id="reused", name="First Name")
        client.call("delete_session", build_id="reused")
        client.call("create_build", build_id="reused", name="Second Name")
        with pytest.raises(RuntimeError):
            client.call("crash")
        client.call("list_sessions")
        (restore,) = _restores(state)
        assert sorted(restore["sessions"]) == ["named", "plain", "renamed", "reused"]
        assert restore["display_names"] == {"named": "Secret Name", "reused": "Second Name"}
        # Recovery diagnostics name builds only by id.
        shown = json.dumps(client.last_recovery)
        assert not any(n in shown for n in ("Secret Name", "Second Name", "Old Name", "Gone Name"))
        assert client.last_recovery["restored_build_ids"] == ["named", "plain", "renamed", "reused"]
    finally:
        client.close()


def test_client_sends_legacy_restores_for_unnamed_or_older_checkpoints(tmp_path: Path) -> None:
    # An older worker sends checkpoints without names: the restore payload is the old XML-only shape.
    client, state = _fake_worker_client(tmp_path, "")
    try:
        client.call("create_build", build_id="b1", name="Ignored By Old Worker")
        with pytest.raises(RuntimeError):
            client.call("crash")
        client.call("list_sessions")
        assert _restores(state) == [{"sessions": {"b1": "<xml v1/>"}}]
    finally:
        client.close()

    # A checkpoint for another build is ignored, name included; the snapshot fallback carries no name.
    (tmp_path / "mismatch").mkdir()
    client, state = _fake_worker_client(tmp_path / "mismatch", "named mismatched_name")
    try:
        client.call("create_build", build_id="b1", name="Real Name")
        with pytest.raises(RuntimeError):
            client.call("crash")
        client.call("list_sessions")
        assert _restores(state) == [{"sessions": {"b1": "<xml v1/>"}}]
    finally:
        client.close()


def test_client_flags_success_without_checkpoint(tmp_path: Path) -> None:
    client, _ = _fake_worker_client(tmp_path, "no_inline fail_snapshot")
    try:
        data = client.call("create_build", build_id="b2")
        assert data["build_id"] == "b2" and "checkpoint_warning" in data
        assert client.checkpoint_ids() == []
    finally:
        client.close()


class _ProxyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append((action, params))
        stats = {
            "offense": {"main_socket_group": 1, "combined_dps": 100.0},
            "skills": [
                {"index": 1, "gems": [{"name": "Old", "support": False}, {"name": "Rapid Attacks I", "support": True, "level": 3}]}
            ],
        }
        if action == "get_stats":
            return {"stats": stats}
        if action == "set_skill_group":
            return {"build_id": params["build_id"], "stats": stats}
        if action == "set_custom_mods":
            return {"build_id": params["build_id"], "stats": stats, "parsed_lines": [], "unparsed_lines": []}
        raise AssertionError(action)


def test_exact_proxy_override_has_no_mods_clears_stale_group_and_pins_variant(tmp_path: Path) -> None:
    gems = _snapshot_gems()
    dw = dict(gems["Dagger Stab"], attack_speed_mult_pct=130)  # matches the dual-wield Dagger Stab variant
    (tmp_path / "latest_snapshot.json").write_text(json.dumps({"gems": [dw]}), encoding="utf-8")
    client = _ProxyClient()
    with db.connect_db() as conn:
        res = datamine.build_proxy_skill_override(
            client, conn, "b1", "Dagger Stab", apply_to_build=True, datamine_dir=tmp_path  # type: ignore[arg-type]
        )
    assert res["calibration_mods"] == []
    assert res["proxy_variant_id"] == "PlayerDefaultDaggerDagger"
    group = next(p for a, p in client.calls if a == "set_skill_group")
    assert group["gems"][0]["gem_id"] == "Metadata/Items/Gems/SkillGemPlayerDefaultDaggerDagger"
    assert group["gems"][0]["variant_id"] == "PlayerDefaultDaggerDagger"
    assert [g["name"] for g in group["gems"][1:]] == ["Rapid Attacks I"]
    mods = next(p for a, p in client.calls if a == "set_custom_mods")
    assert mods["mode"] == "clear" and mods["group_title"] == res["applied_report"]["group_title"]
    assert not mods.get("mods")


def test_proxy_pick_has_no_hardcoded_fallback() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE gems (name TEXT, gem_type TEXT, unique_triggered INT, weapon_types TEXT, tag_string TEXT,"
        " tags_text TEXT, damage_eff REAL, attack_speed_mult_pct REAL, cast_time REAL, base_crit REAL)"
    )
    with pytest.raises(ValueError, match="proxy_skill_name"):
        datamine._pick_proxy_gem(conn, {"name": "New Skill", "gem_type": "Attack"})
    conn.execute("INSERT INTO gems VALUES ('Some Support', 'Support', 0, '', '', '', 0, 100, 0, 0)")
    with pytest.raises(ValueError):
        datamine._pick_proxy_gem(conn, {"name": "New Skill", "gem_type": "Attack"})
    conn.execute("INSERT INTO gems VALUES ('Only Attack', 'Attack', 0, 'Dagger', '', '', 1.0, 100, 0, 5)")
    assert datamine._pick_proxy_gem(conn, {"name": "New Skill", "gem_type": "Attack"}) == "Only Attack"


def test_mechanic_loops_keep_low_weight_edges_tags_and_orientations(monkeypatch: pytest.MonkeyPatch) -> None:
    pairs: dict[str, set[tuple[str, str]]] = {
        "A": {("frenzy", "poison"), ("power", "shock")},
        "B": {("poison", "frenzy"), ("shock", "power")},
        "C": {("t3", "t1"), ("u3", "u1")},
        "D": {("t1", "t2"), ("u2", "u3")},
        "E": {("t2", "t3"), ("u1", "u2")},
    }
    gen = {"A": ["poison", "shock"], "B": ["frenzy", "power"], "C": ["t1", "u1"], "D": ["t2", "u3"], "E": ["t3", "u2"]}
    con = {"A": ["frenzy", "power"], "B": ["poison", "shock"], "C": ["t3", "u3"], "D": ["t1", "u2"], "E": ["t2", "u1"]}
    edges = [
        ("A", "B", "poison", 0.1), ("B", "A", "frenzy", 0.1), ("A", "B", "shock", 0.1), ("B", "A", "power", 0.1),
        ("A", "B", "poison", 0.1),  # duplicate row
        ("C", "D", "t1", 1.0), ("D", "E", "t2", 1.0), ("E", "C", "t3", 1.0),
        ("C", "E", "u1", 1.0), ("E", "D", "u2", 1.0), ("D", "C", "u3", 1.0),
    ]
    for i in range(30):  # 30 heavier dead-end edges used to push A -> B past the old 25-edge cutoff
        key = f"J{i:02d}"
        pairs[key] = {("poison", "junk")}
        gen[key], con[key] = [], ["poison"]
        edges.append(("A", key, "poison", 10.0))
    nodes = {
        k: {"entity_key": k, "entity_type": "passive", "name": k, "slot_or_asc": "", "summary": k,
            "triggers": [], "generates": gen[k], "consumes": con[k], "rule_benders": []}
        for k in pairs
    }
    monkeypatch.setattr(interactions, "_load_all_mechanic_nodes", lambda conn, class_name=None: (nodes, {}))
    monkeypatch.setattr(interactions, "_class_passives", lambda conn, class_name: {})
    monkeypatch.setattr(interactions, "_entity_full_text", lambda conn, key: (key, False))
    monkeypatch.setattr(interactions, "extract_causal_pairs", lambda txt, is_active_skill=False: pairs[txt])
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE mechanic_edges (src_key TEXT, dst_key TEXT, shared_tag TEXT, weight REAL)")
    conn.executemany("INSERT INTO mechanic_edges VALUES (?, ?, ?, ?)", edges)

    loops = interactions.find_mechanic_loops(conn, limit=100)
    got = sorted((tuple(e["entity_key"] for e in lp["entities"]), tuple(lp["tags"])) for lp in loops)
    assert got == [
        (("A", "B"), ("poison", "frenzy")),
        (("A", "B"), ("shock", "power")),
        (("C", "D", "E"), ("t1", "t2", "t3")),
        (("C", "E", "D"), ("u1", "u2", "u3")),
    ]


class _ObjectiveClient:
    """Scripted eval: Cold Attunement only raises poison DPS, Rapid Attacks I only raises hit DPS."""

    TABLE = {"Cold Attunement": (0.0, 100.0), "Rapid Attacks I": (50.0, 0.0)}

    def __init__(self) -> None:
        self.links: list[list[str]] = []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        if action == "get_stats":
            return {"stats": {"skills": [{"index": 1, "label": "", "gems": [{"name": "Blade of Night", "support": False, "level": 1}]}]}}
        if action == "clone_build":
            return {"build_id": "tmp"}
        if action == "set_skill_group":
            self.links.append([g["name"] for g in params["gems"]])
            return {"build_id": params["build_id"]}
        if action == "delete_session":
            return {}
        if action == "eval_supports":
            rows = []
            for n in params["candidates"]:
                hit, poison = self.TABLE.get(n, (0.0, 0.0))
                # Socket-count bonuses can increase DPS even for a support the skill cannot use.
                rows.append({"name": n, "applied": n in self.TABLE, "delta_combined_dps": hit,
                             "delta_poison_dps": poison if n in self.TABLE else 500.0, "mana_cost": 0.0})
            return {"baseline": {}, "results": rows}
        if action == "unmapped_support_stats":
            return {"lines": []}
        if action == "audit_unparsed_mods":
            return {}
        raise AssertionError(action)


def test_support_fill_follows_chosen_objective() -> None:
    client = _ObjectiveClient()
    with db.connect_db() as conn:
        res = optimizer.optimize_supports(client, conn, "b1", objective="poison_dps", fill_slots=2)  # type: ignore[arg-type]
    assert [r["name"] for r in res["top_supports"]] == ["Cold Attunement", "Rapid Attacks I"]
    assert [r["name"] for r in res["recommended_added_links"]] == ["Cold Attunement"]
    assert client.links == [["Blade of Night", "Cold Attunement"]]


def test_leading_ailment_effect_clause_and_vendor_tier_fallback() -> None:
    assert interactions.extract_causal_pairs("Poison an Enemy when you gain a Frenzy Charge") == {
        ("frenzy_charge", "poison")
    }
    assert interactions.extract_causal_pairs("Enemies you Poison take 10% increased Damage") == set()
    tiers = optimizer._vendor_gem_tiers()
    if tiers:
        assert tiers.get("elemental penetration", 0) > 0
