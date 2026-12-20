"""Draft integrity: ascendancy order, ascendancy passives that do nothing, already-applied factors, Spectral Impale discovery
and ring tiers. Synthetic workers only; no PoB2 session is started."""

from __future__ import annotations

from typing import Any

import pytest

from poe2_mcp import db, drafting, gear_validation, gearing, upgrades
from poe2_mcp import discovery_experiment as de
from poe2_mcp.discovery_concepts import analyze_line, generate_concepts

from test_discovery_experiment import ONSLAUGHT, SUPPORT, UNIQUE, FakeWorker, mult


@pytest.fixture(scope="module")
def conn():
    c = db.connect_db()
    yield c
    c.close()


def test_automatic_mana_swap_preserves_charge_support_and_requires_applicable_replacement(conn, monkeypatch):
    class Worker:
        def call(self, method, **args):
            if method == "get_stats":
                return {"stats": {"offense": {"combined_dps": 100}}}
            assert method == "eval_supports"
            if args.get("measure_removals"):
                return {"removals": [{"name": "Perpetual Charge", "gem_index": 2},
                                     {"name": "Efficiency I", "gem_index": 3, "delta_combined_dps": -10}]}
            assert args["replace_index"] == 3
            assert args["candidates"] == ["Mana Leech"]
            return {"results": [{"name": "Mana Leech", "applied": False, "kept_up_dps": 500}]}

    monkeypatch.setattr(upgrades, "runs_dry", lambda _: True)
    monkeypatch.setattr(drafting.optimizer, "_filter_compatible_supports", lambda *args: ["Charged Shots II", "Mana Leech"])
    supports = ["Perpetual Charge", "Efficiency I"]
    assert drafting._save_mana(Worker(), conn, "draft", 1, "Falling Thunder", supports, 90) is None
    assert supports == ["Perpetual Charge", "Efficiency I"]


def _node(conn, name: str, ascendancy: str) -> dict[str, Any]:
    row = conn.execute("SELECT id, name, stats_text FROM passives WHERE name = ? AND ascendancy = ?", (name, ascendancy)).fetchone()
    assert row, name
    return {"id": row["id"], "name": row["name"], "stats": [l for l in row["stats_text"].splitlines() if l.strip()], "ascendancy": True}


# ---------------------------------------------------------------------------
# Ascendancy passives that do nothing for the build
# ---------------------------------------------------------------------------

SPELL_BONESTORM = {"spell", "physical", "projectile", "area", "channelling", "bone", "curse"}


def test_weapon_master_is_dead_because_the_tree_allocates_no_weapon_set_passives(conn) -> None:
    why = gearing.dead_passive(conn, _node(conn, "Weapon Master", "Witchhunter"), {"attack", "melee", "physical"})
    assert why and "weapon-set" in why


@pytest.mark.parametrize("name", ["Target: The Lord's Labyrinth", "Leave No Trace"])
def test_hazard_and_detonator_nodes_are_dead_on_a_spell_infiltrator(conn, name: str) -> None:
    assert gearing.dead_passive(conn, _node(conn, name, "Infiltrator"), SPELL_BONESTORM)


@pytest.mark.parametrize("name", ["Target: Maligaro's Workshop", "Target: Cadigan's Forge", "Perfect Crime", "The Grand Heist",
                                  "Stolen Sight", "Expert Planning"])
def test_legitimate_infiltrator_options_stay_open_for_a_spell_build(conn, name: str) -> None:
    assert gearing.dead_passive(conn, _node(conn, name, "Infiltrator"), SPELL_BONESTORM) is None


def test_a_node_comes_back_when_the_build_uses_what_it_needs(conn) -> None:
    assert gearing.dead_passive(conn, _node(conn, "Target: The Lord's Labyrinth", "Infiltrator"), SPELL_BONESTORM | {"hazard"}) is None


def test_keyword_only_nodes_are_not_called_dead(conn) -> None:
    for name in ("Judge, Jury, and Executioner", "Pitiless Killer", "No Mercy"):
        assert gearing.dead_passive(conn, _node(conn, name, "Witchhunter"), SPELL_BONESTORM) is None, name


def test_attack_only_lines_are_dead_without_an_attack(conn) -> None:
    option = {"name": "x", "stats": ["Attacks have 20% increased Attack Speed"]}
    assert gearing.dead_passive(conn, option, SPELL_BONESTORM)
    assert gearing.dead_passive(conn, option, SPELL_BONESTORM | {"attack"}) is None
    assert gearing.dead_passive(conn, {"name": "y", "stats": ["Companions deal 30% increased Damage"]}, SPELL_BONESTORM)


@pytest.mark.parametrize("line", [
    "10% increased Attack and Cast Speed",
    "+10% chance to Block Attack Damage",
    "20% less Damage taken from Attack Hits",
    "Enemies in your Presence have 10% reduced Attack Speed",
    "Minions have 12% increased Attack and Cast Speed",
    "Allies in your Presence gain added Attack Damage equal to 20% of your main hand Weapon's damage",
])
def test_attack_wording_that_is_not_the_players_own_attacks_is_not_dead(conn, line: str) -> None:
    tags = SPELL_BONESTORM | {"minion"}
    assert gearing.dead_passive(conn, {"name": "x", "stats": [line]}, tags) is None, line


def test_offensive_attack_lines_stay_dead_for_a_spell_build(conn) -> None:
    for line in ("10% increased Attack Damage per 100 Item Armour and Evasion on Equipped Shield", "Martial Master: Gain Combo from all Attack Hits"):
        assert gearing.dead_passive(conn, {"name": "x", "stats": [line]}, SPELL_BONESTORM), line


COMPANION_SPELL = SPELL_BONESTORM | {"minion", "companion", "persistent"}


def test_the_morrigans_balance_helps_a_companion_build_without_attacks(conn) -> None:
    node = _node(conn, "The M\u00f3rrigan's Balance", "Spirit Walker")
    assert gearing.dead_passive(conn, node, COMPANION_SPELL) is None, "the Companion attacks, not the player"
    assert gearing.dead_passive(conn, node, SPELL_BONESTORM), "no Companion: nothing gains the damage"


EXPLOSIVE_GRENADE = {"area", "attack", "detonator", "dexterity", "fire", "grenade", "projectile", "strength"}
FLASH_GRENADE = {"area", "attack", "dexterity", "grenade", "projectile", "strength"}


@pytest.mark.parametrize("tags", [EXPLOSIVE_GRENADE, FLASH_GRENADE, SPELL_BONESTORM | {"fire"}])
def test_leave_no_trace_is_open_to_grenades_and_fire_area_skills(conn, tags: set[str]) -> None:
    assert gearing.dead_passive(conn, _node(conn, "Leave No Trace", "Infiltrator"), tags) is None


def test_a_hazard_detonation_line_still_needs_hazards_on_a_grenade_build(conn) -> None:
    assert gearing.dead_passive(conn, {"name": "x", "stats": ["Trigger Dart Traps when one of your Hazards detonate"]}, EXPLOSIVE_GRENADE)


TRAP_ATTACK = {"attack", "trap", "projectile", "physical"}
TOTEM_ATTACK = {"attack", "totem", "melee", "physical", "slam"}


@pytest.mark.parametrize("tags", [TRAP_ATTACK, {"attack", "melee", "physical"}, EXPLOSIVE_GRENADE])
def test_dart_traps_are_no_use_when_nothing_detonates_a_hazard(conn, tags: set[str]) -> None:
    """Lord's Labyrinth grants Dart Traps, an attack Trap, but only triggers them when a Hazard detonates: an attack or
    trap build without Hazards cannot use them, so the grant does not make the passive worth a point."""
    why = gearing.dead_passive(conn, _node(conn, "Target: The Lord's Labyrinth", "Infiltrator"), tags)
    assert why and "Hazards" in why
    assert gearing.dead_passive(conn, _node(conn, "Target: The Lord's Labyrinth", "Infiltrator"), tags | {"hazard"}) is None


@pytest.mark.parametrize("tags", [{"attack", "melee", "physical"}, SPELL_BONESTORM, COMPANION_SPELL])
def test_ancestral_spirits_are_no_use_without_totems(conn, tags: set[str]) -> None:
    why = gearing.dead_passive(conn, _node(conn, "Answered Call", "Warbringer"), tags)
    assert why and "Totems" in why
    assert gearing.dead_passive(conn, _node(conn, "Answered Call", "Warbringer"), TOTEM_ATTACK) is None


@pytest.mark.parametrize("name, asc", [
    ("Elemental Surge", "Amazon"),  # triggered on consuming a Charge, which any build can do
    ("Tempest Caller", "Stormweaver"),  # triggered by spell crits
    ("Wild Protector", "Spirit Walker"),  # granted, nothing triggers it
    ("Primal Bounty", "Spirit Walker"),  # triggered on Dodge
    ("Pyromantic Pact", "Infernalist"),
])
def test_a_granted_skill_the_build_can_use_still_counts(conn, name: str, asc: str) -> None:
    assert gearing.dead_passive(conn, _node(conn, name, asc), SPELL_BONESTORM | {"fire", "lightning", "cold"}) is None


def test_a_granted_skill_name_is_not_read_as_a_kind(conn) -> None:
    """"Trigger Dart Traps when..." says nothing about the player's Traps: with Hazards it is live whatever the build throws."""
    option = {"name": "x", "stats": ["Trigger Dart Traps when one of your Hazards detonate", "Grants Skill: Dart Traps"]}
    assert gearing.dead_passive(conn, option, SPELL_BONESTORM | {"hazard"}) is None


# ---------------------------------------------------------------------------
# What spend_passive_points reports about ascendancy passives it skipped
# ---------------------------------------------------------------------------

from poe2_mcp import progression_validation  # noqa: E402

LEVEL = 30  # two ascendancy points


class SpendClient:
    """A spell Infiltrator whose normal points are already spent. `grants`: node id -> skill gem added when it is taken."""

    def __init__(self, grants: dict[int, str] | None = None) -> None:
        self.alloc: set[int] = set()
        self.asc_used = 0
        self.grants = grants or {}
        self.gems = ["Bonestorm"]

    def stats(self) -> dict[str, Any]:
        return {
            "character": {"level": LEVEL, "allocated_node_ids": sorted(self.alloc), "ascendancy_points_used": self.asc_used,
                          "passive_points_used": progression_validation.usual_passive_points(LEVEL),
                          "ascendancy_name": "Infiltrator", "class_name": "Shadow"},
            "offense": {"main_skill_name": "Bonestorm"}, "skills": [{"gems": [{"name": g} for g in self.gems]}], "attributes": {},
        }  # fmt: skip

    def call(self, op: str, **kw: Any) -> dict[str, Any]:
        if op == "get_stats":
            return {"stats": self.stats()}
        if op == "measure_changes":
            base = {"dps": 100.0, "life": 1, "energy_shield": 0, "phys_max_hit": 1, "resists": {}}
            return {"baseline": base, "results": [dict(base) for _ in kw.get("changes") or []]}
        if op == "modify_passives":
            new = set(kw["alloc_ids"]) - self.alloc
            self.alloc |= new
            self.asc_used += len(new)
            self.gems += [self.grants[n] for n in sorted(new) if n in self.grants]
            return {"stats": self.stats()}
        raise AssertionError(op)


def _spend(conn, monkeypatch, client: SpendClient, offers) -> dict[str, Any]:
    """`offers(allocated)`: [(node, path)] the tree offers from what is allocated."""
    def reachable(_conn, allocated, **kw):
        if not kw.get("ascendancy_name"):
            return []
        had = {int(n) for n in allocated}
        out = []
        for node, path in offers(had):
            rest = [p for p in path if p not in had]
            if node["id"] not in had and rest:
                out.append({**node, "node_type": "Notable", "path": rest, "distance": len(rest)})
        return out

    monkeypatch.setattr(gearing.db, "get_reachable_notables_and_keystones", reachable)
    monkeypatch.setattr(gearing.upgrades, "score", lambda *a, **k: 1.0)
    monkeypatch.setattr(gearing, "_weights", lambda *a, **k: ((1.0, 1.0), False))
    return gearing.spend_passive_points(client, conn, "b1")


def test_a_dead_passive_allocated_on_the_way_is_not_reported_skipped(conn, monkeypatch) -> None:
    dead, live = _node(conn, "Leave No Trace", "Infiltrator"), _node(conn, "Stolen Sight", "Infiltrator")
    out = _spend(conn, monkeypatch, SpendClient(), lambda had: [(dead, [dead["id"]]), (live, [dead["id"], live["id"]])])
    assert [t["passive"] for t in out["taken_in_order"]] == ["Stolen Sight"]
    assert "ascendancy_passives_skipped" not in out and "ascendancy_points_not_spent" not in out


def test_a_skill_granted_on_the_way_revives_a_skipped_passive(conn, monkeypatch) -> None:
    dead, live = _node(conn, "Target: The Lord's Labyrinth", "Infiltrator"), _node(conn, "Stolen Sight", "Infiltrator")
    client = SpendClient(grants={live["id"]: "Fungal Terrain"})  # a Hazard spell
    # The Hazard node is one point further than Stolen Sight, so Stolen Sight comes first, then the Hazard node is judged again.
    out = _spend(conn, monkeypatch, client, lambda had: [(dead, [dead["id"]]), (live, [live["id"]])])
    assert [t["passive"] for t in out["taken_in_order"]] == ["Stolen Sight", "Target: The Lord's Labyrinth"]
    assert "ascendancy_passives_skipped" not in out


def test_leftover_ascendancy_points_are_blamed_on_dead_passives_only_when_they_were_the_reason(conn, monkeypatch) -> None:
    dead, live = _node(conn, "Target: The Lord's Labyrinth", "Infiltrator"), _node(conn, "Stolen Sight", "Infiltrator")
    # Still in reach after Stolen Sight: the point is left because the Hazard node does nothing.
    out = _spend(conn, monkeypatch, SpendClient(), lambda had: [(dead, [dead["id"]]), (live, [live["id"]])])
    assert [s["passive"] for s in out["ascendancy_passives_skipped"]] == ["Target: The Lord's Labyrinth"]
    assert "Hazards" in out["ascendancy_passives_skipped"][0]["why"]
    assert out["ascendancy_points_left"] == 1 and "do nothing" in out["ascendancy_points_not_spent"]
    # Out of reach after Stolen Sight: it was skipped once, but the point is left for another reason.
    out = _spend(conn, monkeypatch, SpendClient(), lambda had: [(dead, [dead["id"]]), (live, [live["id"]])] if not had else [])
    assert [s["passive"] for s in out["ascendancy_passives_skipped"]] == ["Target: The Lord's Labyrinth"]
    assert out["ascendancy_points_left"] == 1 and "ascendancy_points_not_spent" not in out


def test_a_draft_passes_on_what_the_passive_spending_left_alone() -> None:
    skipped = [{"passive": "Target: The Lord's Labyrinth", "why": "Not taken: it works through Hazards, which the build does not use."}]
    tree = {"taken_in_order": [], "points_left": 0, "ascendancy_points_left": 1, "ascendancy_passives_skipped": skipped,
            "ascendancy_points_not_spent": "1 ascendancy point(s) were left because the passives still in reach do nothing for these skills."}
    notes = drafting.tree_notes(tree)
    assert notes["ascendancy_passives_skipped"] == skipped
    assert notes["ascendancy_points_not_spent"] == tree["ascendancy_points_not_spent"]
    # Skipped once but out of reach later: the point is left for another reason, and the draft still says so.
    partial = drafting.tree_notes({**tree, "ascendancy_points_not_spent": None})
    assert partial["ascendancy_passives_skipped"] == skipped and "1 ascendancy point(s) are still free" in partial["ascendancy_points_not_spent"]
    assert drafting.tree_notes({"ascendancy_points_left": 2, "ascendancy": "No ascendancy is chosen."}) == {}
    assert drafting.tree_notes({"points_left": 3, "points_not_spent": "3 point(s) were left unspent", "ascendancy_points_left": 0}) == {
        "points_not_spent": "3 point(s) were left unspent"}
    assert drafting.tree_notes({"taken_in_order": [], "points_left": 0, "ascendancy_points_left": 0}) == {}


def test_draft_stage_passes_the_tree_notes_and_price_check_into_its_answer() -> None:
    import inspect

    source = inspect.getsource(drafting.draft_stage)
    assert "out.update(tree_notes(tree))" in source and "price_check(limits)" in source


@pytest.mark.parametrize("limits, expected", [
    ({"total_divines": 2}, True), ({"total_exalted": 50}, True), ({"total_divines": 0}, True), ({"level": 60}, False), ({}, False),
])
def test_a_divine_budget_alone_asks_for_a_price_check(limits: dict[str, Any], expected: bool) -> None:
    from poe2_mcp.player_limits import normalize_limits

    assert bool(drafting.price_check(normalize_limits(limits))) is expected


# ---------------------------------------------------------------------------
# Ascendancy order comes from the build, not only from memory
# ---------------------------------------------------------------------------


def _ids(conn, *names: str) -> list[int]:
    return [conn.execute("SELECT id FROM passives WHERE name = ? AND ascendancy != ''", (n,)).fetchone()["id"] for n in names]


def _paths(conn, asc: str) -> list[int]:
    return [r["id"] for r in conn.execute("SELECT id FROM passives WHERE ascendancy = ? AND node_type = 'Normal'", (asc,))]


def _before(order: list[str], *pairs: tuple[str, str]) -> None:
    for first, then in pairs:
        assert order.index(first) < order.index(then), (first, then, order)


INFILTRATOR_PAIRS = (("Stolen Sight", "Perfect Crime"),)
WITCHHUNTER_PAIRS = (("Witchbane", "No Mercy"), ("Obsessive Rituals", "Ceremonial Ablution"), ("Pitiless Killer", "Judge, Jury, and Executioner"))
WITCHHUNTER_SIX = ["Witchbane", "No Mercy", "Obsessive Rituals", "Ceremonial Ablution", "Pitiless Killer", "Judge, Jury, and Executioner"]


def test_a_copied_build_is_ordered_by_its_tree_not_its_node_ids(conn) -> None:
    ids = sorted(_ids(conn, "Perfect Crime", "Stolen Sight"))
    assert conn.execute("SELECT name FROM passives WHERE id = ?", (ids[0],)).fetchone()["name"] == "Perfect Crime", "the trap: id order is wrong"
    stats = {"character": {"allocated_node_ids": sorted([*ids, *_paths(conn, "Infiltrator")])}}
    assert drafting.ascendancy_order(conn, stats, []) == ["Stolen Sight", "Perfect Crime"]
    # Only notables listed (no small passives): the tree's own small passives still give the order.
    assert drafting.ascendancy_order(conn, {"character": {"allocated_node_ids": ids}}, []) == ["Stolen Sight", "Perfect Crime"]


def test_witchhunter_has_several_inversions_and_all_are_fixed(conn) -> None:
    ids = sorted([*_ids(conn, *WITCHHUNTER_SIX), *_paths(conn, "Witchhunter")])
    order = drafting.ascendancy_order(conn, {"character": {"allocated_node_ids": ids}}, [])
    assert sorted(order) == sorted(WITCHHUNTER_SIX)
    _before(order, *WITCHHUNTER_PAIRS)


def test_a_partly_remembered_order_with_an_inversion_is_corrected(conn) -> None:
    stats = {"character": {"allocated_node_ids": sorted([*_ids(conn, *WITCHHUNTER_SIX), *_paths(conn, "Witchhunter")])}}
    # Remembered: No Mercy before Witchbane, which it sits behind, and Ceremonial Ablution before Obsessive Rituals.
    order = drafting.ascendancy_order(conn, stats, ["No Mercy", "Ceremonial Ablution", "Witchbane"])
    _before(order, *WITCHHUNTER_PAIRS)
    assert order.index("Ceremonial Ablution") < order.index("No Mercy") or order.index("Witchbane") < order.index("Ceremonial Ablution")
    assert order[:3] == ["Obsessive Rituals", "Pitiless Killer", "Judge, Jury, and Executioner"], "unremembered ones were taken earlier"
    stolen = {"character": {"allocated_node_ids": sorted([*_ids(conn, "Perfect Crime", "Stolen Sight", "Target: Maligaro's Workshop"), *_paths(conn, "Infiltrator")])}}
    assert drafting.ascendancy_order(conn, stolen, ["Perfect Crime", "Stolen Sight"]) == ["Target: Maligaro's Workshop", "Stolen Sight", "Perfect Crime"]


def test_a_compatible_remembered_order_is_kept(conn) -> None:
    stats = {"character": {"allocated_node_ids": sorted([*_ids(conn, *WITCHHUNTER_SIX), *_paths(conn, "Witchhunter")])}}
    known = ["Pitiless Killer", "Witchbane", "Judge, Jury, and Executioner", "Obsessive Rituals", "No Mercy", "Ceremonial Ablution"]
    assert drafting.ascendancy_order(conn, stats, known) == known


def test_order_lists_every_allocated_ascendancy_notable(conn) -> None:
    # Gemling: Integrated Efficiency sits behind Gem Studded, Enhanced Effectiveness behind Adaptive Capability.
    tree = (("Gem Studded", "Integrated Efficiency"), ("Adaptive Capability", "Enhanced Effectiveness"))
    four = ["Integrated Efficiency", "Enhanced Effectiveness", "Adaptive Capability", "Gem Studded"]
    stats = {"character": {"allocated_node_ids": [*_ids(conn, *four), 1, 2]}}
    # The stage was continued from a copy: only this stage's two notables are remembered.
    order = drafting.ascendancy_order(conn, stats, ["Adaptive Capability", "Gem Studded"])
    assert len(order) == 4 and set(order) == set(four)
    _before(order, *tree, ("Adaptive Capability", "Gem Studded"))
    # An unremembered notable that can be taken comes first.
    with_paths = {"character": {"allocated_node_ids": [*_ids(conn, *four, "Essence of Virtue"), *_paths(conn, "Gemling Legionnaire")]}}
    assert drafting.ascendancy_order(conn, with_paths, ["Adaptive Capability", "Gem Studded"])[0] == "Essence of Virtue"
    valid = ["Adaptive Capability", "Enhanced Effectiveness", "Gem Studded", "Integrated Efficiency"]
    assert drafting.ascendancy_order(conn, stats, valid) == valid
    _before(drafting.ascendancy_order(conn, stats, four), *tree)


def test_order_drops_a_notable_that_was_swapped_out(conn) -> None:
    stats = {"character": {"allocated_node_ids": _ids(conn, "Integrated Efficiency", "Gem Studded")}}
    assert drafting.ascendancy_order(conn, stats, ["Integrated Efficiency", "Enhanced Effectiveness", "Gem Studded"]) == [
        "Gem Studded", "Integrated Efficiency"], "Enhanced Effectiveness is gone, and Integrated Efficiency sits behind Gem Studded"


def test_order_falls_back_to_memory_without_allocation_data(conn) -> None:
    assert drafting.ascendancy_order(conn, {"character": {}}, ["A", "B", "A"]) == ["A", "B"]


def _base_ids(conn, asc: str, *names: str) -> list[int]:
    return [conn.execute("SELECT id FROM passives WHERE name = ? AND ascendancy = ?", (n, asc)).fetchone()["id"] for n in names]


def test_an_abyssal_lich_order_uses_the_names_the_abyssal_lich_sees(conn) -> None:
    # Abyssal Lich reuses the Lich nodes: Price of Power is Steward of Kulemak, Necromantic Conduit is Umbral Well.
    ids = [*_base_ids(conn, "Lich", "Price of Power", "Necromantic Conduit"), *_paths(conn, "Lich")]
    abyssal = {"character": {"class_name": "Witch", "ascendancy_name": "Abyssal Lich", "allocated_node_ids": ids}}
    order = drafting.ascendancy_order(conn, abyssal, [])
    assert sorted(order) == ["Steward of Kulemak", "Umbral Well"], order
    # The remembered order (spend_passive_points' names, which are the variant's) is matched by those names.
    assert drafting.ascendancy_order(conn, abyssal, ["Umbral Well", "Steward of Kulemak"]) == ["Umbral Well", "Steward of Kulemak"]
    assert drafting.ascendancy_order(conn, abyssal, ["Steward of Kulemak", "Umbral Well"]) == ["Steward of Kulemak", "Umbral Well"]
    lich = {"character": {"class_name": "Witch", "ascendancy_name": "Lich", "allocated_node_ids": ids}}
    assert sorted(drafting.ascendancy_order(conn, lich, [])) == ["Necromantic Conduit", "Price of Power"]
    # An unknown ascendancy name does not break the order: the tree's own names are used.
    odd = {"character": {"class_name": "Witch", "ascendancy_name": "Nobody", "allocated_node_ids": ids}}
    assert sorted(drafting.ascendancy_order(conn, odd, [])) == ["Necromantic Conduit", "Price of Power"]


SACRED_UNITY_NEEDS = ("Vivid Stampede", "Wild Protector", "Primal Bounty")


def test_sacred_unity_comes_after_the_three_notables_that_unlock_it(conn) -> None:
    graph = db._load_passive_graph(conn)
    unity = _base_ids(conn, "Spirit Walker", "Sacred Unity")[0]
    assert sorted(graph[unity]["unlock_requires"]) == sorted(_base_ids(conn, "Spirit Walker", *SACRED_UNITY_NEEDS))
    four = ["Sacred Unity", *SACRED_UNITY_NEEDS]
    char = {"class_name": "Huntress", "ascendancy_name": "Spirit Walker"}
    with_paths = {"character": {**char, "allocated_node_ids": sorted([*_base_ids(conn, "Spirit Walker", *four), *_paths(conn, "Spirit Walker")])}}
    bare = {"character": {**char, "allocated_node_ids": sorted(_base_ids(conn, "Spirit Walker", *four))}}
    for stats in (with_paths, bare):
        for known in ([], ["Sacred Unity", "Primal Bounty", "Wild Protector", "Vivid Stampede"], ["Wild Protector", "Sacred Unity"]):
            order = drafting.ascendancy_order(conn, stats, known)
            assert sorted(order) == sorted(four), (known, order)
            _before(order, *(((n, "Sacred Unity")) for n in SACRED_UNITY_NEEDS))
    # A valid remembered order is kept as it is.
    valid = ["Primal Bounty", "Vivid Stampede", "Wild Protector", "Sacred Unity"]
    assert drafting.ascendancy_order(conn, with_paths, valid) == valid
    # A build that lacks one of the three (an import missing a node) still lists Sacred Unity, after the two it has.
    two = {"character": {**char, "allocated_node_ids": sorted([*_base_ids(conn, "Spirit Walker", "Sacred Unity", "Vivid Stampede", "Wild Protector"),
                                                                *_paths(conn, "Spirit Walker")])}}
    order = drafting.ascendancy_order(conn, two, ["Sacred Unity"])
    assert order[-1] == "Sacred Unity" and len(order) == 3, order


# ---------------------------------------------------------------------------
# A factor the baseline already has is never measured as a change
# ---------------------------------------------------------------------------


def test_a_unique_already_worn_is_not_tested_again(conn) -> None:
    factor, errors = de.validate_factor(dict(UNIQUE))
    assert not errors and not de._resolve_static(factor, conn)
    worker = FakeWorker(mult)
    worker.sessions["src"]["items"][factor["slot"]] = UNIQUE["name"]
    res = de.run_experiment(worker, "src", SUPPORT, UNIQUE, conn=conn)
    assert res["status"] == "partial" and res["interaction"] is None
    assert "b" not in res["uplift_over_baseline"]
    assert any("already worn" in m for m in res["variants"]["b"]["blocking"])
    assert worker.clean()


def test_passives_already_allocated_are_not_tested_again(conn) -> None:
    ids = db.resolve_passive_ids(conn, ["Heavy Blade"], class_name="Warrior")
    worker = FakeWorker(mult)
    worker.sessions["src"]["passives"] = set(ids)
    res = de.run_experiment(worker, "src", {"kind": "passives", "nodes": ["Heavy Blade"]}, ONSLAUGHT, conn=conn)
    assert res["status"] == "partial" and "a" not in res["uplift_over_baseline"]
    assert any("already allocated" in m for m in res["variants"]["a"]["blocking"])


def test_a_new_unique_is_still_measured(conn) -> None:
    res = de.run_experiment(FakeWorker(mult), "src", SUPPORT, UNIQUE, conn=conn)
    assert "b" in res["uplift_over_baseline"]
    assert not any("already worn" in m for m in res["variants"]["b"]["blocking"])


@pytest.mark.parametrize("worn, expected", [
    ({"name": "Guiding Palm, Shrine Sceptre", "base_name": "Shrine Sceptre", "rarity": "UNIQUE"}, True),
    ({"name": "Guiding Palm of the Heart, Shrine Sceptre", "base_name": "Shrine Sceptre", "rarity": "UNIQUE"}, False),
    ({"name": "Guiding Palm of the Mind", "base_name": "", "rarity": "UNIQUE"}, False),
    ({"name": "Guiding Palm, Shrine Sceptre", "base_name": "Shrine Sceptre", "rarity": "RARE"}, False),
    ("Guiding Palm", True),
    ("Guiding Palm of the Eye", False),
    (None, False),
])
def test_only_the_same_unique_counts_as_already_worn(worn, expected: bool) -> None:
    assert de._wears_unique(worn, "Guiding Palm") is expected
    assert de._wears_unique(worn, "Guiding Palm of the Eye") is (worn == "Guiding Palm of the Eye")


def test_a_variant_of_the_unique_in_the_slot_is_still_measured(conn) -> None:
    factor, _ = de.validate_factor(dict(UNIQUE))
    assert not de._resolve_static(factor, conn)
    worker = FakeWorker(mult)
    # The fake worker keeps item names only; the dict form PoB2 reports is covered above.
    worker.sessions["src"]["items"][factor["slot"]] = f"{UNIQUE['name']} of the Heart"
    res = de.run_experiment(worker, "src", SUPPORT, UNIQUE, conn=conn)
    assert "b" in res["uplift_over_baseline"]
    assert not any("already worn" in m for m in res["variants"]["b"]["blocking"])


# ---------------------------------------------------------------------------
# Spectral Impale is discoverable, with the game's definition and no damage number
# ---------------------------------------------------------------------------


def test_a_state_variant_line_is_recognised() -> None:
    assert analyze_line("Impales inflicted are Spectral")["variant"] == ("impale", "Spectral")
    assert analyze_line("Your Shades are Spectral")["variant"] is None


def _concepts(conn, ascendancy: str) -> list[dict[str, Any]]:
    rows = [{"skill": "Bonestorm", "weapon": "Wand", "tags": ["spell"], "dps": 1000}]
    return generate_concepts(conn, ranked_rows=rows, class_name="Shadow", ascendancy=ascendancy, main_skill="Bonestorm",
                             level=90, mode="creative", limit=30)["concepts"]


def test_spectral_impale_is_offered_to_an_impaling_infiltrator(conn) -> None:
    found = [c for c in _concepts(conn, "Infiltrator") if "Maligaro" in c["title"]]
    assert len(found) == 1
    concept = found[0]
    assert concept["test"]["pob_measurable"] is False
    assert any(e["kind"] == "keyword" and "unscalable Chaos" in e["text"] for e in concept["evidence"])
    assert any("Extract" in r and "Attack" in r for r in concept["requirements"])
    assert not {k for k in concept if "dps" in k.lower() or "damage" in k.lower()}, "a concept carries no damage estimate"


def test_spectral_impale_needs_a_non_impaling_attack_whatever_the_keyword_text_says(conn, monkeypatch) -> None:
    from poe2_mcp import keywords

    real = keywords.lookup
    # The base Impale text no longer spells out the Extract rule: the requirement stays.
    monkeypatch.setattr(keywords, "lookup", lambda term: {"term": "Impale", "definition": "Impale stores damage."} if term == "Impale" else real(term))
    concept = next(c for c in _concepts(conn, "Infiltrator") if "Maligaro" in c["title"])
    assert any("Attack" in r and "does not Impale" in r and "Extract" in r for r in concept["requirements"])


def test_spectral_impale_is_not_offered_to_another_ascendancy(conn) -> None:
    assert not any("Maligaro" in c["title"] for c in _concepts(conn, "Assassin"))


def test_a_variant_the_game_does_not_define_makes_no_concept() -> None:
    from poe2_mcp.discovery_concepts import _variant_rule

    assert _variant_rule("impale", "Spectral")
    assert _variant_rule("ignite", "Spectral") is None


# ---------------------------------------------------------------------------
# Ring tiers: what the gear step writes is what validation accepts
# ---------------------------------------------------------------------------


def _ring(line: str) -> str:
    return f"Rarity: RARE\nTest Band\nVitalic Ring\nItem Level: 82\n{line}\n"


def test_vitalic_lightning_tiers_agree_between_gear_and_validation() -> None:
    assert not gear_validation.validate_item(_ring("Adds 2 to 35 Lightning damage to Attacks"))
    between = gear_validation.validate_item(_ring("Adds 2 to 32 Lightning damage to Attacks"))
    assert [f["code"] for f in between] == ["value_between_tiers"], "a minimum of 2 only rolls on the (33-40) tier"
    for level in (40, 60, 80, 95):
        for tiers_below, _ in gearing.PRICES.values():
            for mod in upgrades._affix_choices("Vitalic Ring", level, tiers_below):
                text = "\n".join(upgrades._roll_text(mod))  # a hybrid modifier's lines go on the item together
                assert not gear_validation.validate_item(_ring(text)), (level, tiers_below, text)
