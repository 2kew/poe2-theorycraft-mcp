"""Regressions from the final fresh-model round (2026-12-18): a live character review, a sword leveling guide and an
endgame sword guide."""

from __future__ import annotations

import sqlite3
from typing import Any, Iterator

import pytest

from poe2_mcp import damage_coverage, feel_audit, gearing, guide_preflight, mechanic_sandbox, optimizer, pob_refresh, server, trade_search
from poe2_mcp.config import DB_PATH
from poe2_mcp.db import search_gems


@pytest.fixture()
def conn() -> Iterator[sqlite3.Connection]:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    yield c
    c.close()


# --- A live character ---------------------------------------------------------


def test_a_character_in_an_ended_league_trades_in_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trade_search, "_trade_leagues", lambda: ("Conquerors of Wraeclast", "HC Conquerors of Wraeclast", "Standard", "Hardcore"))
    assert trade_search.trade_league_for("Early Access") == "Standard"
    assert trade_search.trade_league_for("Hardcore Early Access") == "Hardcore"
    assert trade_search.trade_league_for("conquerors of wraeclast") == "Conquerors of Wraeclast"
    assert trade_search.trade_league_for("SSF Conquerors of Wraeclast") is None
    assert trade_search.trade_league_for(None) is None


def test_passives_that_did_not_load_are_reported() -> None:
    notes, warnings = pob_refresh._import_problems({"dropped_passives": {"sent": 152, "missing": 81, "not_in_tree": 1}})
    assert notes["passives_not_loaded"] == {"in_game": 152, "not_loaded": 81, "not_in_current_tree": 1}
    assert len(warnings) == 1 and "81 of them" in warnings[0] and "no longer exist" in warnings[0]


def test_a_support_blocked_by_its_own_kind_is_named(conn: sqlite3.Connection) -> None:
    gems = [
        {"name": "Shred", "support": False},
        {"name": "Rigwald's Ferocity", "support": True},
        {"name": "Rapid Attacks II", "support": True, "not_applied": True},
        {"name": "Close Combat I", "support": True},
    ]
    assert optimizer.family_blocked(conn, "Rapid Attacks II", gems) == "Rigwald's Ferocity"
    assert optimizer.family_blocked(conn, "Rigwald's Ferocity", gems) == "Rapid Attacks II"
    assert optimizer.family_blocked(conn, "Close Combat I", gems) is None
    # A switched-off gem blocks nothing.
    gems[1]["enabled"] = False
    assert optimizer.family_blocked(conn, "Rapid Attacks II", gems) is None


def test_loot_lines_need_no_combat_test() -> None:
    class Client:
        def call(self, cmd: str, **kw: Any) -> dict[str, Any]:
            return {
                "stats": {"offense": {"main_socket_group": 1}},
                "items": [
                    {"line": "6% increased Quantity of Gold Dropped by Slain Enemies", "item_name": "Ring", "slot": "Ring 1", "rarity": "UNIQUE"},
                    {"line": "Gain 10% of Damage as Extra Cold Damage", "item_name": "Ring", "slot": "Ring 1", "rarity": "UNIQUE"},
                    {"line": "Gain 5% of Damage as Extra Fire Damage", "item_name": "Ring", "slot": "Ring 1", "rarity": "UNIQUE"},
                ],
            }

    out = mechanic_sandbox.audit_unparsed_mods(Client(), "x")
    assert out["items"][0]["impact"] == "none"
    # One test covers both "as extra" lines of the same ring.
    assert len(out["suggested_experiments"]) == 1


# --- The sword leveling guide -------------------------------------------------


def test_a_passive_whose_skill_needs_a_slam_does_not_suit_a_strike(conn: sqlite3.Connection) -> None:
    focus = gearing._focus_words(conn, "Charged Slash")
    slam_only = {"stats": ["Grants Skill: Blades of the Blackguard"]}
    banner_only = {"stats": ["Grants Skill: Maraketh Standard"]}
    strike = {"stats": ["Grants Skill: Honourbound Blade"]}
    assert gearing._fit(conn, slam_only, focus) < 0 and gearing._fit(conn, banner_only, focus) < 0
    assert gearing._fit(conn, strike, focus) > gearing._fit(conn, slam_only, focus)


def test_a_two_handed_build_is_not_asked_about_dual_wielding() -> None:
    audit = {
        "build_context": {"dual_wielding": False},
        "gems": [{"line": "Performs 2 additional Hits while Dual Wielding", "gem_name": "Charged Slash", "group_index": 1}],
        "passives": [{"line": "25% reduced Armour Break taken", "node_name": "Steadfast", "node_type": "Notable"}],
        "stats": {"offense": {"main_socket_group": 1}},
    }
    assert "mechanics" not in damage_coverage.summarize(audit)
    audit["build_context"]["dual_wielding"] = True
    assert [g["mechanic"] for g in damage_coverage.summarize(audit)["mechanics"]] == ["Extra hits"]


def test_plain_sword_finds_both_kinds_of_sword(conn: sqlite3.Connection) -> None:
    names = {g["name"] for g in search_gems(conn, "", None, "Sword", 500)}
    one = {g["name"] for g in search_gems(conn, "", None, "One Hand Sword", 500)}
    two = {g["name"] for g in search_gems(conn, "", None, "Two Hand Sword", 500)}
    assert one and two and names == one | two


def test_no_sword_uniques_is_said_plainly() -> None:
    with pytest.raises(ValueError, match="no sword uniques"):
        server.search_uniques(slot="One Hand Sword")
    assert server.search_uniques(slot="Amulet", limit=1)


def test_a_skill_that_cannot_keep_up_most_of_a_fight_fails_the_mana_check() -> None:
    def audit(regen: float) -> dict[str, Any]:
        stats = {
            "character": {"level": 90},
            "offense": {"combined_dps": 120000, "speed": 3.5, "mana_cost": 96, "life_cost": 0},
            "defense": {"life": 4000, "life_unreserved": 4000, "mana_unreserved": 300, "mana_regen": regen},
        }
        return feel_audit.audit_build_feel(stats, stage_type="pinnacle")

    def gate(regen: float) -> dict[str, Any]:
        return next(g for g in audit(regen)["gates"] if g["category"] == "Mana Sustain")

    def grade(regen: float) -> str:
        return str(audit(regen)["grade"])

    assert gate(50)["status"] == "FAIL" and "about 15% of the number shown" in gate(50)["message"]
    assert grade(50) in ("C", "D", "E", "F")
    assert gate(200)["status"] == "WARN"


def test_failed_checks_are_listed_to_improve_before_publishing(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from poe2_mcp import web_guide

    gates = [
        {"status": "FAIL", "category": "1-Shot Safety", "message": "too low"},
        {"status": "WARN", "category": "Mana Sustain", "message": "runs dry"},
        {"status": "WARN", "category": "Resists", "message": "not counted"},
    ]
    spec = SimpleNamespace(stages=[SimpleNamespace(label="Endgame", feel_audit={"grade": "D", "gates": gates})])
    monkeypatch.setattr(web_guide, "run_preflight", lambda spec: [])
    monkeypatch.setattr(web_guide, "audit_how_to_play", lambda spec: [])
    found = web_guide._preflight_hydrated(spec, [])
    found = [f for f in found if f["code"] == "feel_audit_failed"]
    assert [f["message"] for f in found] == ["Endgame: too low", "Endgame: runs dry"]
    report = guide_preflight.build_report(found)
    assert report["ok"] and report["improve_before_publishing"] == ["Endgame: too low", "Endgame: runs dry"]


class _DualClient:
    """Stands in for PoB2: DPS depends only on what the off hand holds."""

    def __init__(self, dps: dict[str, float]) -> None:
        self.dps, self.off, self.calls = dps, None, []

    def call(self, cmd: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(cmd)
        if cmd == "equip_item":
            self.off = "plain"
        elif cmd == "unequip_slot":
            self.off = None
        if cmd == "get_stats":
            worn = {"Weapon 2": {"base_name": "Mortuary Sword"}} if self.off else {}
            return {"stats": {"equipment": worn, "offense": {"combined_dps": self.dps[str(self.off)]}}}
        return {}


@pytest.mark.parametrize(("dressed", "kept"), [(180.0, True), (102.0, False)])
def test_a_second_sword_is_kept_only_with_mods_and_only_if_it_adds_damage(
    monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection, dressed: float, kept: bool
) -> None:
    from poe2_mcp import drafting

    client = _DualClient({"None": 100.0, "plain": 80.0, "rare": dressed})

    def dress(c: _DualClient, *_a: Any, **_k: Any) -> None:
        c.off = "rare"

    monkeypatch.setattr(gearing, "equip_realistic_gear", dress)
    assert drafting._second_weapon(client, conn, "b", "Mortuary Sword", 88, "medium", "endgame") is kept
    # Judged after the mods go on: a plain copy lowers damage in both cases.
    assert (client.off == "rare") is kept and ("unequip_slot" in client.calls) is not kept


# --- From the second review -------------------------------------------------------


def test_a_league_list_outage_is_retried_later_and_does_not_pin_the_league(monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2_mcp import upgrades

    monkeypatch.delenv("POE2_TRADE_LEAGUE", raising=False)
    asked: list[int] = []
    up: dict[str, tuple[str, ...]] = {"names": ()}

    def fetch() -> tuple[str, ...]:
        asked.append(1)
        return up["names"]

    monkeypatch.setattr(trade_search, "_fetch_leagues", fetch)
    trade_search.current_league.cache_clear()
    try:
        assert trade_search.trade_league_for("Early Access") == "Early Access"  # not known whether it ended
        trade_search.trade_league_for("Early Access")
        assert len(asked) == 1  # a minute passes before the site is asked again, not one request per link
        # The refresh stored the league as the game names it; links made after the site is back use Standard.
        up["names"] = ("Conquerors of Wraeclast", "HC Conquerors of Wraeclast", "Standard", "Hardcore")
        trade_search.current_league.cache_clear()
        seen: dict[str, Any] = {}
        monkeypatch.setitem(upgrades.BUILD_ORIGIN, "live-1", {"league": "Early Access"})
        monkeypatch.setattr(upgrades, "find_upgrades", lambda *a, **k: seen.update(k) or {})
        server.find_upgrades("live-1")
        assert seen["league"] == "Standard" and seen["can_trade"] is True
        monkeypatch.setitem(upgrades.BUILD_ORIGIN, "solo-1", {"league": "SSF Standard", "can_trade": False})
        server.find_upgrades("solo-1")
        assert seen["league"] is None and seen["can_trade"] is False
    finally:
        trade_search.current_league.cache_clear()


def test_a_query_that_mentions_swords_keeps_what_it_found() -> None:
    assert server.search_uniques(query="sword")  # items whose text mentions swords
    with pytest.raises(ValueError, match="no dagger uniques"):
        server.search_uniques(query="dagger")


def test_points_are_not_spent_on_a_tree_that_did_not_load(monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection) -> None:
    from poe2_mcp import upgrades

    monkeypatch.setitem(upgrades.BUILD_ORIGIN, "live-2", {"passives_not_loaded": 80})
    with pytest.raises(ValueError, match="80 passives"):
        gearing.spend_passive_points(None, conn, "live-2")  # type: ignore[arg-type]
