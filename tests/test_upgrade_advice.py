"""The short `advice` block of find_upgrades: setup first, measured numbers only, nothing generic."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterator

import pytest

from poe2_mcp import server, upgrades
from poe2_mcp.config import DB_PATH
from poe2_mcp.pob_client import PoB2Client


def _stats(level: int = 70, **defence: Any) -> dict[str, Any]:
    base = {"fire_res": 75, "cold_res": 75, "lightning_res": 75, "spirit_unreserved": 0, "phys_max_hit": 9000, "fire_max_hit": 9000,
            "cold_max_hit": 9000, "lightning_max_hit": 9000, "mana_regen": 50, "mana_unreserved": 500}
    return {
        "character": {"level": level, "passive_points_used": 999},
        "defense": base | defence,
        "offense": {"mana_cost": 10, "speed": 2, "main_skill_name": "Lightning Arrow"},
        "warnings": [],
        "unused_slots": [],
    }


ITEM = {"change": "Compare a replacement for Ring 1", "cost": "trade", "slot": "Ring 1", "damage_pct": 12.0, "toughness_pct": -3.0,
        "look_for": ["+40 to maximum Life"], "trade_url": "https://example.invalid/trade?q=secret"}
PASSIVE = {"passive": "Thick Skin", "points": 2, "damage_pct": 0.0, "toughness_pct": 6.0, "needs_respec": "Needs 2 points and about 0 are free."}


def _kinds(out: dict[str, Any]) -> list[str]:
    return [s["kind"] for s in out["next_steps"]]


def test_a_healthy_build_gets_only_its_best_measured_change_with_the_trade_off() -> None:
    out = upgrades.advice(_stats(), "balanced", ranked=[ITEM])
    assert _kinds(out) == ["measured_change"]
    step = out["next_steps"][0]
    assert step["step"] == 1 and step["measured"] == {"damage_pct": 12.0, "toughness_pct": -3.0}
    assert "Lowers toughness by 3.0%" in step["trade_off"] and "do not add up" in step["why"]
    # No links, prices or raw item text in the advice.
    text = json.dumps(out)
    assert "trade_url" not in text and "http" not in text and "exalted" not in text.lower()


def test_nothing_to_say_is_said_once_not_padded_with_tips() -> None:
    out = upgrades.advice(_stats(), "balanced")
    assert out["next_steps"] == [] and "note" in out


def test_setup_problems_come_first_and_hold_back_purchases() -> None:
    stats = _stats(spirit_unreserved=-30, fire_res=20)
    stats["warnings"] = ["PoB2: Unmet Dexterity: 80 / 111 (needed by Lightning Arrow)"]
    stats["character"]["passive_points_used"] = 10
    out = upgrades.advice(stats, "damage", ranked=[ITEM])
    assert _kinds(out) == ["unmet_requirement", "spirit_overspent", "low_resistance"]
    assert out["next_steps"][0]["attributes"] == {"Dexterity": {"have": 80, "need": 111}} and "31 more Dexterity" in out["next_steps"][0]["do"] and "unspent" in out["next_steps"][0]["do"]
    assert out["next_steps"][1]["spirit_unreserved"] == -30
    assert "purchases_held_back" in out and "measured_change" not in _kinds(out)
    # Passives that did not load: attributes, Spirit and resistances are not the character's, so only the check remains.
    upgrades.BUILD_ORIGIN["adv-1"] = {"passives_not_loaded": 3}
    try:
        out = upgrades.advice(stats, "damage", build_id="adv-1", ranked=[ITEM])
    finally:
        upgrades.BUILD_ORIGIN.pop("adv-1", None)
    assert _kinds(out) == ["import_incomplete"] and out["next_steps"][0]["passives_not_loaded"] == 3
    assert "purchases_held_back" in out and "rankings_held" in out and "Dexterity" not in json.dumps(out)


def test_weakest_resistance_is_named_with_its_measured_value() -> None:
    out = upgrades.advice(_stats(fire_res=40, cold_res=-10), "balanced", ranked=[ITEM])
    first = out["next_steps"][0]
    assert first["kind"] == "low_resistance" and first["measured"] == {"Fire": 40, "Cold": -10} and "Cold" in first["do"].split(" (")[0]
    assert _kinds(out) == ["low_resistance", "measured_change"]


def test_a_small_max_hit_is_a_benchmark_not_a_safe_minimum() -> None:
    out = upgrades.advice(_stats(level=90, phys_max_hit=2000), "survival", tough=[PASSIVE], ranked=[ITEM])
    hit, measured = out["next_steps"]
    assert hit["kind"] == "small_max_hit" and hit["measured_max_hit"] == 2000 and "benchmark" in hit["why"]
    assert "safe minimum" not in json.dumps(out)
    # Survival prefers the toughest measured change and keeps its respec cost.
    assert measured["do"] == "Take the passive Thick Skin." and "Needs 2 points" in measured["trade_off"]


def test_mana_shortfall_is_a_worst_case_not_a_damage_claim() -> None:
    stats = _stats(mana_regen=5, mana_unreserved=100)
    stats["offense"] |= {"mana_cost": 20, "speed": 3}
    out = upgrades.advice(stats, "damage", ranked=[ITEM])
    assert _kinds(out) == ["mana_shortfall", "measured_change"]
    assert "worst case, not your damage" in out["next_steps"][0]["why"]


def test_unspent_passives_are_a_cheap_step() -> None:
    stats = _stats(level=60)
    stats["character"]["passive_points_used"] = 10
    step = upgrades.advice(stats, "balanced")["next_steps"][0]
    assert step["kind"] == "unspent_passives" and step["points"] >= 5


def test_empty_item_slots_are_a_cheap_step_but_not_flasks_or_anoints() -> None:
    stats = _stats()
    stats["unused_slots"] = ["Boots: empty", "Flask 2: empty", "Amulet: no anoint", "Weapon 2: no quiver"]
    out = upgrades.advice(stats, "balanced")
    assert out["next_steps"][0]["slots"] == ["Boots", "Weapon 2"]
    assert "quiver" in out["next_steps"][0]["do"]


def test_self_found_advice_does_not_send_the_player_shopping() -> None:
    row = ITEM | {"change": "Find or craft a better item for Ring 1", "cost": "drops and crafting"}
    row.pop("trade_url")
    step = upgrades.advice(_stats(), "balanced", ranked=[row], can_trade=False)["next_steps"][0]
    assert step["do"].startswith("Find or craft") and "drops and crafts" in step["check"] and "paying" not in step["check"]


def test_never_more_than_three_steps() -> None:
    stats = _stats(spirit_unreserved=-5, fire_res=0, mana_regen=0, mana_unreserved=50)
    stats["warnings"] = ["PoB2: Unmet Strength: 10 / 50"]
    stats["unused_slots"] = ["Boots: empty"]
    out = upgrades.advice(stats, "balanced", no_effect=["Something counted that does nothing"], ranked=[ITEM])
    assert len(out["next_steps"]) == 3 and _kinds(out)[0] == "unmet_requirement"


def test_damage_goal_keeps_weak_defences_ahead_of_paid_changes() -> None:
    stats = _stats(phys_max_hit=1200, mana_regen=0, mana_unreserved=50)
    stats["unused_slots"] = ["Boots: empty"]
    assert _kinds(upgrades.advice(stats, "damage", ranked=[ITEM])) == ["mana_shortfall", "small_max_hit", "empty_slot"]
    stats["unused_slots"] = []
    warned = ITEM | {"warning": "Lowers toughness by 3.0%, below benchmark."}
    step = upgrades.advice(stats, "damage", ranked=[warned])["next_steps"][-1]
    assert step["trade_off"].count("Lowers toughness") == 1


@pytest.mark.parametrize("notes", [
    {"items_not_imported": [{"slot": "Boots", "name": "private"}]},
    {"weapon_sets_without_main_hand": [{"set": 2, "assumed_shared": False}]},
])
def test_missing_gear_is_not_an_empty_slot_on_refresh_or_clone(monkeypatch, notes) -> None:
    stats = _stats()
    stats["unused_slots"] = ["Boots: empty", "Weapon 1: empty"]
    monkeypatch.setattr(upgrades, "BUILD_ORIGIN", {})
    monkeypatch.setattr(server.saved_builds, "run_pob_refresh_action", lambda *a, **kw:
                        {"ok": True, "build_id": "src", "league": "SSF Standard", "import_notes": notes})
    monkeypatch.setattr(server, "_pick_main_skill", lambda bid, choose=None: [])
    monkeypatch.setattr(server, "_compact_stats", lambda *a, **kw: {})

    class Client:
        def call(self, action, **kw):
            return {"build_id": kw.get("new_build_id") or kw.get("build_id"), "stats": stats}

    monkeypatch.setattr(server, "get_pob_client", Client)
    server.refresh_pob_character("test")
    server.clone_build("src", "copied")
    for bid in ("src", "copied"):
        out = upgrades.advice(stats, "damage", build_id=bid, ranked=[ITEM])
        assert _kinds(out) == ["import_incomplete"] and "purchases_held_back" in out
        assert "private" not in str(upgrades.BUILD_ORIGIN[bid])
    server.import_build("export", build_id="src")
    assert "src" not in upgrades.BUILD_ORIGIN
    server.clone_build("src", "copied")
    assert "copied" not in upgrades.BUILD_ORIGIN
    server.refresh_pob_character("test")
    server.create_build(build_id="src")
    assert "src" not in upgrades.BUILD_ORIGIN


# --- Live PoB2 -----------------------------------------------------------------------

BOW = "Rarity: RARE\nGood Bow\nGemini Bow\nItem Level: 82\nImplicits: 1\n+1 to maximum number of Arrows\n150% increased Physical Damage\nAdds 25 to 45 Physical Damage"


@pytest.fixture(scope="module")
def live() -> Iterator[tuple[PoB2Client, sqlite3.Connection, str]]:
    client = PoB2Client()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    bid = client.call("create_build", class_name="Ranger", level=70)["build_id"]
    client.call("equip_item", build_id=bid, raw_text=BOW, slot_name="Weapon 1")
    client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Lightning Arrow"}], set_as_main=True)
    yield client, conn, bid
    client.call("delete_session", build_id=bid)
    conn.close()
    client.close()


def test_live_find_upgrades_puts_advice_first_and_keeps_old_fields(live: tuple[PoB2Client, sqlite3.Connection, str]) -> None:
    client, conn, bid = live
    found = upgrades.find_upgrades(client, conn, bid, areas=("anoint",))
    keys = list(found)
    assert keys.index("advice") < keys.index("fix_first") < keys.index("upgrades")
    assert {"best_for_survival", "next_passives", "gear_not_checked", "how_to_use"} <= set(found)
    steps = found["advice"]["next_steps"]
    assert 1 <= len(steps) <= 3 and all(s["do"] and s["why"] and s["check"] for s in steps)
    # A fresh level-70 Ranger cannot wield its bow and has no resistances: setup first, then the measured resistances.
    assert [s["kind"] for s in steps[:2]] == ["unmet_requirement", "low_resistance"]
    assert "Dexterity" in steps[0]["attributes"] and "passive points are unspent" in steps[0]["do"]
    assert all(v < 75 for v in steps[1]["measured"].values()) and "purchases_held_back" in found["advice"]
    assert "http" not in json.dumps(found["advice"])
    # fix_first is unchanged and still lists the same resistance problem.
    assert any(f["fix"].startswith("Raise resistances to 75%") for f in found["fix_first"])


def test_equipment_check_is_for_one_call_and_keeps_other_warnings(live, monkeypatch) -> None:
    client, _, bid = live
    monkeypatch.setattr(server, "get_pob_client", lambda: client)
    monkeypatch.setitem(upgrades.BUILD_ORIGIN, bid, {"missing_items": 1, "can_trade": False})
    first = server.find_upgrades(bid, areas=["anoint"])
    # Until the gear is checked, nothing read from the attributes or resistances is advice.
    assert _kinds(first["advice"]) == ["import_incomplete"] and "rankings_held" in first["advice"]
    assert "Boots: empty" not in str(first["fix_first"]) and "Unmet" not in str(first["fix_first"])
    checked = server.find_upgrades(bid, areas=["anoint"], equipment_checked=True)
    assert _kinds(checked["advice"])[0] == "unmet_requirement"
    assert "purchases_held_back" in checked["advice"] and "trade_note" in checked
    assert "Boots: empty" in str(checked["fix_first"])
    assert first == server.find_upgrades(bid, areas=["anoint"])
