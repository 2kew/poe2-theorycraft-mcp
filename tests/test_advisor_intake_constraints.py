"""Intake and constraint repairs from the December 2026 advisor pressure test: concerns that reach find_upgrades, separate
currency totals, guide checkpoints, empty search results, anoint conflicts and gem levels kept on a support swap."""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace
from typing import Any

import pytest

from poe2_mcp import player_limits, server, workflows
from poe2_mcp.player_limits import check_guide_limits, no_spending, normalize_limits


def _intake(concern: str = "", **kw: Any) -> dict[str, Any]:
    return server.start_here("improve_character", concern=concern, **kw)


# ---------------------------------------------------------------- start_here -> find_upgrades


@pytest.mark.parametrize(("concern", "tags", "goal"), [
    ("I run out of mana on long bosses", ["mana", "long_fight", "boss"], "balanced"),
    ("Which upgrade helps my companions?", ["companion"], "balanced"),
    ("Why do I die in the campaign?", ["survival", "campaign"], "survival"),
    ("Boss damage feels low", ["boss", "damage"], "damage"),
    ("bosses kill me", ["survival", "boss"], "survival"),
])
def test_specific_concerns_reach_find_upgrades_as_valid_arguments(concern: str, tags: list[str], goal: str) -> None:
    reply = _intake(concern, character="name")
    hints = reply["preferences"]["find_upgrades"]
    inspect.signature(server.find_upgrades).bind("imported", **hints)
    assert hints["goal"] == goal
    assert hints["concern"] == ", ".join(workflows._TAG_TEXT.get(t, t) for t in tags)
    assert reply["preferences"]["concern"]["specific"] == tags
    steps = " ".join(reply["steps"])
    for tag in tags:
        if tag in workflows._FOCUS:
            assert workflows._FOCUS[tag] in steps


def test_focus_steps_follow_the_baseline_and_say_what_to_check() -> None:
    steps = _intake("I run out of mana", character="name")["steps"]
    baseline = next(i for i, s in enumerate(steps) if "Baseline checks" in s)
    assert "Mana:" in steps[baseline + 1] and "until the pool is empty" in steps[baseline + 1]
    companion = " ".join(_intake("my companions do no damage", character="name")["steps"])
    assert "main_skill_name" in companion and "stop" in companion.lower()
    campaign = " ".join(_intake("I die in act 2", character="name")["steps"])
    assert "boss at the character's level" in campaign and "quest rewards" in campaign


def test_keep_gear_and_no_trading_are_carried() -> None:
    kept = _intake("Boss damage is low. Keep the gear.", character="name")
    assert kept["preferences"]["find_upgrades"]["keep_gear"] is True
    assert kept["preferences"]["keep"]["gear"] == "the worn items"
    assert any("suggest no gear replacements" in s for s in kept["steps"])
    bow = _intake("Boss damage feels low. Keep the bow.", character="name")
    assert "keep_gear" not in bow["preferences"]["find_upgrades"]
    assert bow["preferences"]["keep"]["weapon"]
    for said in ("Can I improve damage without trading?", "I play self-found and die a lot", "no trading please, mana runs out"):
        reply = _intake(said, character="name")
        assert reply["preferences"]["find_upgrades"]["self_found"] is True, said
        assert reply["preferences"]["no_trading"] is True
        assert not any("spending" in q["ask"] for q in reply["ask_once"]["questions"])
        inspect.signature(server.find_upgrades).bind("imported", **reply["preferences"]["find_upgrades"])
    plain = _intake("I keep dying", character="name")["preferences"]
    assert "keep_gear" not in plain["find_upgrades"] and "no_trading" not in plain


def test_private_codes_and_names_are_not_echoed() -> None:
    code = "eNrtfVtz2zi2" * 5
    for concern in (f"my mana runs out {code}", "help https://pobb.in/SecretCode123 dying"):
        reply = _intake(concern)
        text = str(reply)
        assert "SecretCode123" not in text and code not in text and "pobb.in" not in text
        assert reply["preferences"]["character"]["tool"] == "import_build"
        assert not any(q["ask"].startswith("Which character") for q in reply["ask_once"]["questions"])
        assert "concern" in reply["preferences"]["find_upgrades"]
    named = _intake("Frostfist dies to bosses", character="Frostfist")
    assert "Frostfist" not in str(named)


def test_the_concern_words_are_ones_the_upgrade_analysis_reads() -> None:
    hints = _intake("I run out of mana on long boss fights. Keep the gear.", character="name")["preferences"]["find_upgrades"]
    assert {"mana", "long_fight"} <= server.upgrades.concern_focus(hints["concern"])
    assert hints["keep_gear"] is True
    companions = _intake("Which upgrade helps my companions?", character="name")["preferences"]["find_upgrades"]
    assert "companion" in server.upgrades.concern_focus(companions["concern"])


def test_find_upgrades_forwards_concern_and_keep_gear_only_when_set(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "get_pob_client", lambda: None)
    monkeypatch.setattr(server.upgrades, "find_upgrades", lambda *a, **kw: seen.append(kw) or {"upgrades": []})
    server.find_upgrades("imported")
    assert "concern" not in seen[-1] and "keep_gear" not in seen[-1]
    server.find_upgrades("imported", concern="  ")
    assert "concern" not in seen[-1]
    server.find_upgrades("imported", goal="damage", concern="boss, damage", keep_gear=True)
    assert seen[-1]["concern"] == "boss, damage" and seen[-1]["keep_gear"] is True and seen[-1]["goal"] == "damage"
    params = inspect.signature(server.find_upgrades).parameters
    assert list(params)[-6:] == ["concern", "keep_gear", "expected_skill", "expected_level", "keep_weapon", "keep_companion"]
    assert params["concern"].default is None and params["keep_gear"].default is False
    assert params["expected_skill"].default is None and params["expected_level"].default is None
    assert params["keep_weapon"].default is False and params["keep_companion"].default is False
    server.find_upgrades("imported", expected_skill=" ", expected_level=None)
    for key in ("expected_skill", "expected_level", "keep_weapon", "keep_companion"):
        assert key not in seen[-1]
    server.find_upgrades("imported", expected_skill="Spear Stab", expected_level=80, keep_weapon=True, keep_companion=True)
    assert (seen[-1]["expected_skill"], seen[-1]["expected_level"], seen[-1]["keep_weapon"], seen[-1]["keep_companion"]) == ("Spear Stab", 80, True, True)


# The exact wording of the frozen pressure-2 cases (_scratch/advisor/pressure2/frozen/cases.json), inline so the test stands alone.
_PRESSURE2 = {
    "ice": ({"concern": "My boss damage seems low. Keep Ice Shot and the bow. No trading.", "player_limits": {"self_found": True}},
            {"goal": "damage", "self_found": True, "concern": "boss, damage", "keep_weapon": True}),
    "monk": ({"concern": "My boss damage feels low compared with the sheet. Keep Falling Thunder and my gear. No trading. What should I change first?",
              "main_skill": "Falling Thunder", "playstyle": "boss", "player_limits": {"total_exalted": 0}},
             {"goal": "damage", "self_found": True, "concern": "boss, damage", "keep_gear": True, "expected_skill": "Falling Thunder"}),
    "cyclone": ({"concern": "I run out of mana on long bosses. Keep Cyclone.", "player_limits": {"self_found": True}},
                {"goal": "balanced", "self_found": True, "concern": "mana, long boss fights, boss"}),
    "hunt": ({"concern": "My companions feel weak. Which damage upgrade helps them most?", "player_limits": {"self_found": True}},
             {"goal": "damage", "self_found": True, "concern": "companion"}),
    "archer": ({"class_name": "Ranger", "ascendancy": "Deadeye", "weapon_type": "Bow", "main_skill": "Lightning Arrow",
                "concern": "I die in maps. Keep my Lightning Arrow Deadeye and my bow. I don't trade. What's the first thing I can do?",
                "player_limits": {"self_found": True}},
               {"goal": "survival", "self_found": True, "concern": "survival", "keep_weapon": True, "expected_skill": "Lightning Arrow"}),
    "lich": ({"concern": "My boss damage is low while I dodge. I can stop for one second in four. Keep Essence Drain.",
              "player_limits": {"self_found": True}},
             {"goal": "damage", "self_found": True, "concern": "boss, damage", "active_seconds": 1.0, "period_seconds": 4.0}),
    "spear": ({"concern": "My boss damage feels low. Keep Spear Stab and my companion. No trading. What should I change first?",
               "main_skill": "Spear Stab", "player_limits": {"self_found": True}},
              {"goal": "damage", "self_found": True, "concern": "boss, damage", "keep_companion": True, "expected_skill": "Spear Stab"}),
    "storm": ({"concern": "I keep dying in the campaign. Keep Storm Wave. I have no trade budget.", "player_limits": {"self_found": True}},
              {"goal": "survival", "self_found": True, "concern": "survival, campaign"}),
    "totem": ({"concern": "I'm level 80 and just started mapping with this guide. Keep Shockwave Totem. No trading. What should I fix first?",
               "main_skill": "Shockwave Totem", "player_limits": {"self_found": True, "level": 80}},
              {"goal": "balanced", "self_found": True, "expected_skill": "Shockwave Totem", "expected_level": 80}),
}


@pytest.mark.parametrize("key", sorted(_PRESSURE2))
def test_pressure2_wording_reaches_find_upgrades(key: str, monkeypatch) -> None:
    args, expected = _PRESSURE2[key]
    reply = _intake(character="export", **args)
    hints = reply["preferences"]["find_upgrades"]
    assert hints == expected
    inspect.signature(server.find_upgrades).bind("imported", **hints)
    assert args["concern"] not in str(reply)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(server, "get_pob_client", lambda: None)
    monkeypatch.setattr(server.upgrades, "find_upgrades", lambda *a, **kw: seen.append(kw) or {"upgrades": []})
    server.find_upgrades("imported", **hints)
    for key_ in ("expected_skill", "expected_level", "keep_weapon", "keep_companion", "keep_gear"):
        assert (key_ in seen[-1]) == (key_ in hints), key_
    if key == "spear":
        assert "companion" not in reply["preferences"]["concern"]["specific"]
        assert reply["preferences"]["keep"]["companion"] and "keep_gear" not in hints


@pytest.mark.parametrize(("said", "kept"), [
    ("Keep Ice Shot and the bow", {"weapon"}),
    ("Keep my Lightning Arrow Deadeye and my bow", {"weapon"}),
    ("Keep Falling Thunder and my gear", {"gear"}),
    ("Keep Spear Stab and my companion", {"companion"}),
    ("don't change my gear", {"gear"}),
    ("no gear changes please", {"gear"}),
    ("Keep the focus on damage", set()),
    ("Should I keep my bow?", set()),
    ("I don't want to keep my gear", set()),
    ("I keep dying", set()),
    ("Keep my existing build.", set()),
])
def test_keep_clauses(said: str, kept: set[str]) -> None:
    assert workflows._keeps(said)[0] == kept
    hints = _intake(said, character="name")["preferences"]["find_upgrades"]
    assert ("keep_gear" in hints) == ("gear" in kept)
    assert ("keep_weapon" in hints) == ("weapon" in kept)
    assert ("keep_companion" in hints) == ("companion" in kept)


def test_companions_feeling_weak_is_a_companion_concern_and_focus_on_damage_is_damage() -> None:
    weak = _intake("my companions feel weak", character="name")
    assert weak["preferences"]["concern"]["specific"] == ["companion"] and "keep_companion" not in weak["preferences"]["find_upgrades"]
    focus = _intake("Keep the focus on damage", character="name")["preferences"]
    assert focus["find_upgrades"]["goal"] == "damage" and "keep_weapon" not in focus["find_upgrades"]


@pytest.mark.parametrize(("said", "no_trade"), [
    ("I'm not spending more than 20 exalted", False),
    ("I don't mind buying a few things", False),
    ("I'm not against trading", False),
    ("I have no spending limit", False),
    ("I won't spend too much", False),
    ("I don't want to trade", True),
    ("Can I do it without trading?", True),
    ("SSF character", True),
    ("I don't trade", True),
    ("I have no trade budget", True),
])
def test_no_trading_is_only_a_refusal_to_buy(said: str, no_trade: bool) -> None:
    reply = _intake(said, character="name")
    assert bool(reply["preferences"].get("no_trading")) is no_trade, said
    assert bool(reply["preferences"]["find_upgrades"].get("self_found")) is no_trade, said


@pytest.mark.parametrize(("said", "absent"), [
    ("my totems act weird", "campaign"),
    ("long story short, my damage is low", "long_fight"),
    ("long story short, my damage is low", "campaign"),
])
def test_ordinary_words_are_not_tags(said: str, absent: str) -> None:
    assert absent not in workflows._concern_tags(said)


def test_long_bosses_is_a_long_fight() -> None:
    assert "long_fight" in workflows._concern_tags("I run out of mana on long bosses")
    assert "long_fight" in workflows._concern_tags("mana is gone in longer boss fights")
    assert "campaign" in workflows._concern_tags("I die in act 2")


# ---------------------------------------------------------------- separate currency totals


def test_total_divines_is_a_separate_total_and_zero_counts() -> None:
    assert normalize_limits({"total_divines": 0}) == {"total_divines": 0}
    assert normalize_limits({"total_divines": 2.5, "total_exalted": 40}) == {"total_exalted": 40, "total_divines": 2.5}
    for bad in (-1, "3", True, float("nan")):
        with pytest.raises(ValueError):
            normalize_limits({"total_divines": bad})
    assert no_spending({"total_exalted": 0})
    assert no_spending({"total_exalted": 0, "total_divines": 0})
    assert not no_spending({"total_exalted": 0, "total_divines": 3})
    assert not no_spending({"total_divines": 0})  # exalted spending is still open
    assert no_spending({"self_found": True, "total_divines": 5})


def _stage(*purchases: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(stage_id="s", label="Maps", live_stats={"character": {"level": 80}}, purchases=list(purchases))


def _guide(limits: dict[str, Any], *stages: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(player_limits=limits, stages=list(stages))


def _codes(findings: list[dict[str, Any]]) -> list[str]:
    return [f["code"] for f in findings]


def test_each_currency_is_checked_against_its_own_total_without_conversion() -> None:
    stage = _stage({"item": "Bow", "cost_divines": 2}, {"item": "Ring", "cost_exalted": 30, "quantity": 2})
    assert check_guide_limits(_guide({"total_exalted": 60, "total_divines": 2}, stage)) == []
    over = check_guide_limits(_guide({"total_exalted": 59, "total_divines": 1}, stage))
    assert _codes(over) == ["limit_budget_exceeded", "limit_budget_exceeded"]
    assert "60 exalted" in over[0]["message"] and "2 divine" in over[1]["message"]
    # A price in the other currency is reported as unchecked, never converted into a pass or a fail.
    only_ex = check_guide_limits(_guide({"total_exalted": 100}, stage))
    assert _codes(only_ex) == ["limit_budget_unverified"]
    assert "Bow" in only_ex[0]["message"] and "No exchange rate" in only_ex[0]["message"]
    only_div = check_guide_limits(_guide({"total_divines": 10}, stage))
    assert _codes(only_div) == ["limit_budget_unverified"] and "Ring" in only_div[0]["message"]


def test_an_unpriced_purchase_breaks_an_all_zero_budget() -> None:
    for limits in ({"total_exalted": 0}, {"total_exalted": 0, "total_divines": 0}):
        out = check_guide_limits(_guide(limits, _stage({"item": "Bow"})))
        assert _codes(out) == ["limit_budget_exceeded"] and "Bow" in out[0]["message"], limits
    # With divine orbs still to spend, a missing price is only unverified.
    open_ = check_guide_limits(_guide({"total_exalted": 0, "total_divines": 2}, _stage({"item": "Bow"})))
    assert _codes(open_) == ["limit_budget_unverified"]
    # Free in both currencies is one price, 0, not two prices.
    assert check_guide_limits(_guide({"total_exalted": 0}, _stage({"item": "Gem", "cost_exalted": 0, "cost_divines": 0}))) == []


def test_a_zero_total_forbids_purchases_in_that_currency() -> None:
    out = check_guide_limits(_guide({"total_exalted": 50, "total_divines": 0}, _stage({"item": "Bow", "cost_divines": 1})))
    assert _codes(out) == ["limit_budget_exceeded"] and "0 divine" in out[0]["message"]
    free = check_guide_limits(_guide({"total_divines": 0}, _stage({"item": "Gem", "cost_divines": 0})))
    assert free == []


def test_one_purchase_has_one_price() -> None:
    out = check_guide_limits(_guide({"total_exalted": 5}, _stage({"item": "Bow", "cost_exalted": 1, "cost_divines": 1})))
    assert ("purchase_price_invalid", "stages[0].purchases[0]") in [(f["code"], f["path"]) for f in out]
    bad = check_guide_limits(_guide({"total_divines": 5}, _stage({"item": "Bow", "cost_divines": -1})))
    assert ("purchase_price_invalid", "stages[0].purchases[0].cost_divines") in [(f["code"], f["path"]) for f in bad]
    assert "divine orbs" in bad[0]["message"]


def test_intake_explains_totals_against_per_item_caps() -> None:
    both = _intake("dying", character="name", player_limits={"total_exalted": 0, "total_divines": 2})
    first = both["steps"][0]
    assert "0 exalted and 2 divine in total" in first and "exchange rate" in first and "per-item cap" in first
    assert "self_found" not in both["preferences"]["find_upgrades"]
    assert "budget_exalted" not in both["preferences"]["find_upgrades"]
    zero = _intake("dying", character="name", player_limits={"total_exalted": 0})
    assert zero["preferences"]["find_upgrades"]["self_found"] is True and "A total of 0" in zero["steps"][0]
    divines_only = _intake("dying", character="name", player_limits={"total_divines": 0})
    assert "self_found" not in divines_only["preferences"]["find_upgrades"]
    assert any("spending limit" in q["ask"] for q in divines_only["ask_once"]["questions"])
    assert not first.endswith(" ")
    guide = server.start_here("endgame_guide", class_name="Witch", player_limits={"total_divines": 3})
    assert not any(q["ask"].startswith("About how much") for q in guide["ask_once"]["questions"])
    assert "3 divine in total" in guide["steps"][0]
    assert "total_divines" in server.start_here.__doc__ and "budget_exalted" in server.start_here.__doc__


# ---------------------------------------------------------------- guide checkpoints


@pytest.mark.parametrize("task", ["leveling_guide", "endgame_guide"])
def test_a_requested_level_is_one_checkpoint_not_every_stage(task: str) -> None:
    reply = server.start_here(task, class_name="Witch", player_limits={"level": 40})
    first = reply["steps"][0]
    assert "takes priority over all suggested checkpoints" not in first
    assert "exactly level 40" in first and "every other stage its own level" in first and "covers_only" in first
    assert reply["preferences"]["draft_stage"]["level"] == 40
    without = server.start_here(task, class_name="Witch", player_limits={"no_swap": True})["steps"][0]
    assert "exactly level" not in without


# ---------------------------------------------------------------- empty results


def test_empty_results_say_nothing_matched_over_mcp(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server.ledger, "query_ledger", lambda **kw: [])
    monkeypatch.setattr(server.db, "search_gems", lambda conn, **kw: [])
    assert server.search_gems("zzzz-no-such-gem") == []
    assert server.query_mechanics_ledger("zzzz-no-such-rule") == []

    async def call(name: str, args: dict[str, Any]) -> Any:
        return await server.mcp.call_tool(name, args)

    for name, args, words in (("search_gems", {"query": "zzzz"}, "No gems matched"),
                              ("query_mechanics_ledger", {"query": "zzzz"}, "unverified")):
        result = asyncio.run(call(name, args))
        assert not result.is_error
        assert result.structured_content == {"result": []}
        assert result.content and words in result.content[0].text


# ---------------------------------------------------------------- equip_item and set_skill_setup


class _FakeClient:
    def __init__(self, stats: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stats = stats or {}

    def call(self, method: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((method, kw))
        if method == "get_stats":
            return {"stats": self.stats}
        if method == "set_skill_group":
            return {"build_id": kw["build_id"], "stats": {**self.stats, "group_index": kw.get("group_index")}}
        raise AssertionError(f"unexpected call {method}")


@pytest.mark.parametrize("kw", [
    {"raw_text": "Rarity: Normal\nGold Amulet"},
    {"unique_name": "Some Amulet"},
    {"unequip": True, "slot_name": "Amulet"},
    {"slot_name": "Helmet"},
])
def test_anoint_with_other_item_options_is_refused_before_any_change(monkeypatch, kw: dict[str, Any]) -> None:
    fake = _FakeClient()
    monkeypatch.setattr(server, "get_pob_client", lambda: fake)
    with pytest.raises(ValueError, match="Nothing was changed"):
        server.equip_item("b", anoint="Some Notable", **kw)
    assert fake.calls == []


def _group(*gems: dict[str, Any]) -> dict[str, Any]:
    return {"index": 2, "label": "Main", "include_in_full_dps": True, "main_active_skill": 1, "is_main": True, "gems": list(gems)}


def test_naming_a_gem_again_keeps_its_level_and_quality(monkeypatch) -> None:
    stats = {
        "skills": [_group({"name": "Ice Shot", "gem_id": "x", "level": 17, "quality": 20},
                          {"name": "Freeze", "support": True, "level": 1, "quality": 0})],
        "offense": {"combined_dps": 100}, "character": {"level": 90, "passive_points_used": 0}, "attributes": {},
    }
    fake = _FakeClient(stats)
    monkeypatch.setattr(server, "get_pob_client", lambda: fake)
    monkeypatch.setattr(server, "_compact_stats", lambda s, **kw: s)
    server.set_skill_setup("b", group_index=2, gems=["Ice Shot", "Efficiency I"])
    sent = next(kw for m, kw in fake.calls if m == "set_skill_group")["gems"]
    assert sent[0]["name"] == "Ice Shot" and sent[0]["level"] == 17 and sent[0]["quality"] == 20
    assert sent[1]["name"] == "Efficiency I" and "quality" not in sent[1]
    fake.calls.clear()
    server.set_skill_setup("b", group_index=2, gems=[{"name": "Ice Shot", "level": 19}, "Freeze"])
    sent = next(kw for m, kw in fake.calls if m == "set_skill_group")["gems"]
    assert sent[0]["level"] == 19 and sent[0]["quality"] == 20


def test_gem_attributes_count_reduced_requirements_and_adaptive_capability() -> None:
    with server._conn() as conn:
        adaptive = conn.execute("SELECT id FROM passives WHERE name = 'Adaptive Capability'").fetchone()
    base = {"attributes": {"str": 50, "dex": 180, "int": 20}, "character": {}, "equipment": {}}
    assert server._gem_attributes(base) == {"str": 50, "dex": 180, "int": 20}
    reduced = {**base, "equipment": {"Ring 1": {"mods": ["Equipment and Skill Gems have 20% reduced Attribute Requirements"]}}}
    assert server._gem_attributes(reduced)["str"] == pytest.approx(62.5)
    more = {**base, "equipment": {"Amulet": {"mods": ["Skill Gems have 25% more Attribute Requirements"]}}}
    assert server._gem_attributes(more)["dex"] == pytest.approx(144)
    none = {**base, "equipment": {"Amulet": {"mods": ["Skill Gems have no Attribute Requirements"]}}}
    assert server._gem_attributes(none)["int"] == float("inf")
    if adaptive is None:
        pytest.skip("Adaptive Capability is not in this game data")
    gemling = {**base, "character": {"allocated_node_ids": [adaptive["id"]]}}
    assert server._gem_attributes(gemling) == {"str": 180, "dex": 180, "int": 180}


def test_gem_attributes_skip_the_weapon_set_not_in_use() -> None:
    swap = {"Weapon 1 Swap": {"mods": ["Equipment and Skill Gems have 20% reduced Attribute Requirements"]}}
    base = {"attributes": {"str": 50, "dex": 180, "int": 20}, "character": {}, "equipment": swap,
            "skills": [{"is_main": True, "weapon_set": 1}]}
    assert server._gem_attributes(base)["str"] == 50
    on_two = {**base, "skills": [{"is_main": True, "effective_weapon_set": 2}]}
    assert server._gem_attributes(on_two)["str"] == pytest.approx(62.5)


def test_connections_are_closed_after_use() -> None:
    with server._conn() as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with pytest.raises(Exception, match="closed"):
        conn.execute("SELECT 1")


@pytest.mark.parametrize("given", [
    "<PathOfBuilding2><Build/></PathOfBuilding2>",
    "https://pobb.in/SecretCode123",
    "pob.codes/b/SecretCode123",
    "https://poe.ninja/poe2/pob/SecretCode123",
    "eNrtfVtz2zi2SecretCode123" * 3,
    "C:/Users/someone/SecretCode123/build.xml",
])
def test_a_character_export_is_sent_to_import_build_without_starting_pob(given: str, monkeypatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pytest.fail("PoB2 started"))
    monkeypatch.setattr(server.web_guide, "import_guide", lambda *a, **kw: pytest.fail("read as a guide"))
    out = server.import_build_guide(given)
    assert out["ok"] is False and out["error"] == "not_a_guide" and "import_build" in out["message"]
    assert "SecretCode123" not in str(out)


def test_an_xml_file_is_a_character_and_guide_errors_do_not_echo_the_input(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pytest.fail("PoB2 started"))
    xml = tmp_path / "SecretCode123.txt"
    xml.write_text("\ufeff<PathOfBuilding2/>", encoding="utf-8")
    assert server.import_build_guide(str(xml))["error"] == "not_a_guide"
    missing = server.import_build_guide(str(tmp_path / "SecretCode123.guide.json"))
    assert missing["error"] == "import_failed" and "SecretCode123" not in str(missing) and str(tmp_path) not in str(missing)
    bad = tmp_path / "SecretCode123.guide.json"
    bad.write_text("{not json", encoding="utf-8")
    broken = server.import_build_guide(str(bad), load_stages_into_pob=False)
    assert broken["error"] == "import_failed" and "SecretCode123" not in str(broken)
    seen: list[str] = []
    monkeypatch.setattr(server.web_guide, "import_guide", lambda raw, **kw: seen.append(raw) or {"ok": True})
    assert server.import_build_guide("POE2GUIDE1:abc", load_stages_into_pob=False) == {"ok": True}
    assert server.import_build_guide("https://example.github.io/guide/?g=My%20Guide", load_stages_into_pob=False) == {"ok": True}
    assert seen == ["POE2GUIDE1:abc", "https://example.github.io/guide/?g=My%20Guide"]


def test_auto_gem_levels_use_the_gem_attributes(monkeypatch) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(server.progression_validation, "usual_passive_points", lambda level: 0)
    monkeypatch.setattr(server, "_gem_attributes", lambda stats: {"str": 999, "dex": 999, "int": 999})
    monkeypatch.setattr(server, "_with_gem_levels", lambda gems, level, attrs: seen.setdefault("attrs", attrs) and gems)
    stats = {"skills": [], "offense": {"combined_dps": 0}, "character": {"level": 90, "passive_points_used": 100}, "attributes": {"str": 1}}
    fake = _FakeClient(stats)
    monkeypatch.setattr(server, "get_pob_client", lambda: fake)
    monkeypatch.setattr(server, "_compact_stats", lambda s, **kw: s)
    server.set_skill_setup("b", gems=["Ice Shot"])
    assert seen["attrs"] == {"str": 999, "dex": 999, "int": 999}


def test_rotation_cost_doc_covers_per_use_held_skills_and_real_sequences() -> None:
    doc = server.estimate_rotation_cost.__doc__ or ""
    assert "pay once per use" in doc and '"uses"' in doc
    assert "Do not invent counts" in doc and "actually presses" in doc
    assert player_limits.PURCHASE_KEYS == ("item", "cost_exalted", "cost_divines", "quantity")


# ---------------------------------------------------------------- R3: intake wording, totals and guide errors


@pytest.mark.parametrize(("said", "kept"), [
    ("My boss damage feels low. keep falling thunder and my gear. no trading", {"gear"}),
    ("I die. keep lightning arrow and my bow, I don't trade", {"weapon"}),
    ("Keep my gear\nno trading", {"gear"}),
    ("Can you keep my bow?", {"weapon"}),
    ("If I keep the bow, how can I improve?", {"weapon"}),
    ("Please keep my gear", {"gear"}),
    ("Keep my bow if possible", {"weapon"}),
    ("Keep my gear, no trading", {"gear"}),
    ("Keep my gear\u2019s look. Keep the bow", {"weapon"}),
    ("I can't keep the bow", set()),
    ("I cannot keep my gear", set()),
    ("I won't be able to keep the bow", set()),
    ("should I keep the bow", set()),
    ("Should I keep my gear?", set()),
    ("Do I keep my bow?", set()),
    ("I'd rather not keep the bow", set()),
    ("I keep dying", set()),
    ("I keep running out of mana", set()),
    ("I keep losing my companion", set()),
    ("keep falling thunder", set()),
])
def test_keep_requests_in_any_wording_and_not_their_look_alikes(said: str, kept: set[str]) -> None:
    assert workflows._keeps(said)[0] == kept, said
    hints = _intake(said, character="name")["preferences"]["find_upgrades"]
    assert ("keep_gear" in hints) == ("gear" in kept), said
    assert ("keep_weapon" in hints) == ("weapon" in kept), said


@pytest.mark.parametrize("key", sorted(_PRESSURE2))
def test_all_caps_preserves_constraints_and_concerns(key: str) -> None:
    args, expected = _PRESSURE2[key]
    reply = _intake(character="export", **{**args, "concern": args["concern"].upper()})
    assert reply["preferences"]["find_upgrades"] == expected


def test_lowercase_keep_requests_reach_find_upgrades_with_no_trading() -> None:
    monk = _intake("My boss damage feels low. keep falling thunder and my gear. no trading", character="export")["preferences"]
    assert monk["find_upgrades"]["keep_gear"] is True and monk["find_upgrades"]["self_found"] is True and monk["no_trading"] is True
    archer = _intake("keep lightning arrow and my bow, I don't trade", character="export")["preferences"]
    assert archer["find_upgrades"]["keep_weapon"] is True and archer["no_trading"] is True
    lines = _intake("Keep my gear\nno trading", character="export")
    assert lines["preferences"]["find_upgrades"]["keep_gear"] is True and lines["preferences"]["no_trading"] is True
    assert not lines["ask_once"]["questions"][1:]  # only "what bothers you", never the constraints again


@pytest.mark.parametrize(("said", "skill", "absent"), [
    ("Keep Detonate Dead.", "", "survival"),
    ("Keep Mana Tempest.", "", "mana"),
    ("Keep Summon Raging Spirits.", "", "companion"),
    ("keep mana tempest", "Mana Tempest", "mana"),
    ("Keep my Lightning Arrow Deadeye and my bow", "", "damage"),
])
def test_kept_skill_names_are_not_worries(said: str, skill: str, absent: str) -> None:
    assert absent not in workflows._concern_tags(said, skill), said
    reply = _intake(said, character="name", main_skill=skill)
    assert absent not in (reply["preferences"].get("concern") or {}).get("specific", [])


def test_a_kept_skill_with_a_companion_worry_is_still_a_companion_concern() -> None:
    reply = _intake("Keep Spear Stab, but my companions feel weak", character="name", main_skill="Spear Stab")
    assert reply["preferences"]["concern"]["specific"] == ["companion"]
    assert "keep_companion" not in reply["preferences"]["find_upgrades"]
    # Lowercase skill names without the main skill are read as words (a known limit): "keep mana tempest" alone stays a mana worry.
    assert "mana" in workflows._concern_tags("keep mana tempest")


@pytest.mark.parametrize(("said", "no_trade"), [
    ("I am not self-found, I can trade", False),
    ("not an SSF character", False),
    ("non-SSF, I trade a lot", False),
    ("I can't spend 30 exalted on one item", False),
    ("I won't buy a new bow", False),
    ("without buying a new weapon", False),
    ("I don't want to spend divines", False),
    ("don't spend my passive points", False),
    ("no trade-offs please", False),
    ("no spending more than 10 exalted", False),
    ("I play SSF", True),
    ("I play ssf but not hardcore", True),
    ("Self-found, I keep dying", True),
    ("I don't buy anything", True),
    ("I won't buy items", True),
    ("no purchases", True),
    ("I don\u2019t trade", True),
])
def test_only_a_blanket_refusal_or_real_self_found_stops_trading(said: str, no_trade: bool) -> None:
    assert workflows._no_trade(said) is no_trade, said
    reply = _intake(said, character="name")
    assert bool(reply["preferences"].get("no_trading")) is no_trade, said
    assert bool(reply["preferences"]["find_upgrades"].get("self_found")) is no_trade, said


def test_zero_budget_and_self_found_limits_still_stop_trading_without_words() -> None:
    for limits in ({"total_exalted": 0}, {"self_found": True}, {"total_exalted": 0, "total_divines": 0}):
        assert _intake("I am not self-found", character="name", player_limits=limits)["preferences"]["find_upgrades"]["self_found"] is True
    assert "self_found" not in _intake("dying", character="name", player_limits={"total_divines": 0})["preferences"]["find_upgrades"]


@pytest.mark.parametrize(("said", "window"), [
    ("I can stop for one second in four", (1.0, 4.0)),
    ("2 seconds out of 5", (2.0, 5.0)),
    ("1.5 seconds in every 4.5 seconds", (1.5, 4.5)),
    ("a second in five minutes", None),
    ("1 second of every 3 tries", None),
    ("one second in 4 fights", None),
])
def test_a_casting_window_is_seconds_in_seconds(said: str, window: tuple[float, float] | None) -> None:
    assert workflows._window(said) == window


@pytest.mark.parametrize(("said", "campaign"), [
    ("I die in act 2", True),
    ("I die while leveling", True),
    ("Why do I die in the campaign?", True),
    ("I finished the campaign and die in maps", False),
    ("after the campaign my damage fell", False),
    ("done leveling, now mapping", False),
    ("leveling my gems is slow", False),
    ("gem leveling takes ages", False),
])
def test_campaign_is_where_the_player_is_not_where_they_were(said: str, campaign: bool) -> None:
    assert ("campaign" in workflows._concern_tags(said)) is campaign, said


def test_the_spending_question_follows_one_rule_in_every_intake() -> None:
    def asks(task: str, limits: dict[str, Any]) -> bool:
        reply = server.start_here(task, class_name="Witch", character="name" if task == "improve_character" else "",
                                  concern="dying" if task == "improve_character" else "", player_limits=limits)
        return any("spend" in q["ask"] for q in reply["ask_once"]["questions"])
    for limits, asked in (({"total_divines": 0}, True), ({"total_divines": 3}, False), ({"total_exalted": 0}, False),
                          ({"self_found": True}, False), ({"level": 80}, True)):
        assert asks("improve_character", limits) is asked, limits
        assert asks("endgame_guide", limits) is asked, limits


def test_keeping_gear_rules_out_anoints_too() -> None:
    focus = workflows._FOCUS["keep_gear"]
    assert "no new anoint" in focus and "anoint and" not in focus
    steps = " ".join(_intake("Keep the gear.", character="name")["steps"])
    assert "no new anoint" in steps


def test_no_spending_refuses_paid_purchases_in_either_currency() -> None:
    for limits in ({"total_exalted": 0}, {"total_exalted": 0, "total_divines": 0}):
        divine = check_guide_limits(_guide(limits, _stage({"item": "Bow", "cost_divines": 5})))
        assert _codes(divine) == ["limit_budget_exceeded"] and "Bow (5 divine)" in divine[0]["message"], limits
        exalted = check_guide_limits(_guide(limits, _stage({"item": "Ring", "cost_exalted": 3, "quantity": 2})))
        assert _codes(exalted) == ["limit_budget_exceeded"] and "Ring (6 exalted)" in exalted[0]["message"], limits
        # Free purchases, in either currency, and a stage that buys nothing raise nothing.
        free = _stage({"item": "Gem", "cost_divines": 0}, {"item": "Flask", "cost_exalted": 0})
        assert check_guide_limits(_guide(limits, free, _stage())) == [], limits
    # With divine orbs still to spend, the exalted 0 forbids exalted purchases only.
    open_ = check_guide_limits(_guide({"total_exalted": 0, "total_divines": 2}, _stage({"item": "Bow", "cost_divines": 2})))
    assert open_ == []


def test_a_divine_total_of_zero_alone_leaves_exalted_open() -> None:
    limits = {"total_divines": 0}
    assert not no_spending(limits)
    exalted = check_guide_limits(_guide(limits, _stage({"item": "Bow", "cost_exalted": 5})))
    assert _codes(exalted) == ["limit_budget_unverified"] and "No exchange rate" in exalted[0]["message"]
    assert _codes(check_guide_limits(_guide(limits, _stage({"item": "Bow", "cost_divines": 1})))) == ["limit_budget_exceeded"]
    assert _codes(check_guide_limits(_guide(limits, _stage({"item": "Bow"})))) == ["limit_budget_unverified"]
    # A free item priced in the other currency needs no exchange rate, so it is not reported as unchecked.
    assert check_guide_limits(_guide({"total_exalted": 10}, _stage({"item": "Gem", "cost_divines": 0}))) == []


def test_guide_errors_never_repeat_paths_codes_or_file_contents(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pytest.fail("PoB2 started"))
    folder = tmp_path / "PrivateFolder"
    folder.mkdir()
    bad = folder / "SecretCode123.guide.json"
    bad.write_text('{"spec": {"slug": 5, "stages": [{"label": "SecretContent456"}], "SecretKey789": 1}}', encoding="utf-8")
    shape = server.import_build_guide(str(bad), load_stages_into_pob=False)
    assert shape["error"] == "import_failed" and "guide format" in shape["message"]
    text = str(shape)
    for secret in ("SecretCode123", "SecretContent456", "SecretKey789", "PrivateFolder", str(tmp_path)):
        assert secret not in text, secret
    escaped = str(bad).replace("\\", "\\\\")
    for exc in (ValueError(f"bad file {escaped!r} holding SecretContent456"), RuntimeError(f"PoB2 failed on {escaped}"),
                OSError(2, f"cannot read {bad}"), KeyError("SecretContent456 field"), KeyError("stages")):
        def boom(*a: Any, _exc: BaseException = exc, **kw: Any) -> dict[str, Any]:
            raise _exc
        monkeypatch.setattr(server.web_guide, "import_guide", boom)
        out = str(server.import_build_guide(str(bad), load_stages_into_pob=False))
        for secret in ("SecretCode123", "SecretContent456", "PrivateFolder", "PrivateFolder".lower(), escaped):
            assert secret not in out, (exc, secret)
    assert "'stages' field" in out
    monkeypatch.setattr(server.web_guide, "import_guide", lambda *a, **kw: (_ for _ in ()).throw(ValueError("POE2GUIDE1:SecretCode123 is cut")))
    coded = server.import_build_guide("POE2GUIDE1:SecretCode123", load_stages_into_pob=False)
    assert "SecretCode123" not in str(coded) and "Copy it again" in coded["message"]


def test_only_persistent_buffs_leave_the_main_skill_alone() -> None:
    assert server._is_persistent(["Herald of Ash"]) and server._is_persistent([{"name": "Herald of Thunder"}])
    for name in ("Azmerian Wolf", "Summon Infernal Hound", "Cast on Charm Use", "Lightning Arrow", "", "No Such Gem"):
        assert not server._is_persistent([name]), name
    doc = server.set_skill_setup.__doc__ or ""
    assert "persistent buff" in doc and "companion" in doc and "is not a buff" in doc


# ---------------------------------------------------------------- round 4: trading players stay trading, keeps in questions


@pytest.mark.parametrize("said", [
    "I don't play SSF, I trade", "I do not play self-found", "I don't do SSF", "I never play SSF", "I left SSF last week",
    "I won't buy items over 5 exalted", "I don't buy gear above 5 exalted each", "not spending anything over 20 exalted",
    "No trading unless it's under 5 exalted", "don't spend currency on a new weapon", "I don't want to spend money on a bow",
    "I won't buy with divines", "I don't trade much but can spend 50 exalted", "I don't trade often",
    "I DON'T PLAY SSF, I TRADE", "I Won't Buy Items Over 5 Exalted",
])
def test_a_limit_or_a_negated_self_found_is_no_refusal_to_trade(said: str) -> None:
    assert workflows._no_trade(said) is False, said
    reply = _intake(said, character="name", player_limits={"total_exalted": 50})
    assert "no_trading" not in reply["preferences"], said
    assert "self_found" not in reply["preferences"]["find_upgrades"], said
    assert reply["preferences"]["player_limits"]["total_exalted"] == 50
    assert said not in str(reply)


@pytest.mark.parametrize("said", [
    "No trading.", "no trading", "I don't trade", "I play SSF", "I don't buy anything", "I won't buy items", "I have no trade budget",
    "No trading, I have 50 exalted in my stash", "I don't trade on the market", "I don't trade, I play SSF", "I'm not hardcore but SSF",
    "keep my gear - no trading", "I don't trade at all", "NO TRADING",
])
def test_an_explicit_refusal_stops_trading_even_with_currency_to_spend(said: str) -> None:
    assert workflows._no_trade(said) is True, said
    reply = _intake(said, character="name", player_limits={"total_exalted": 50})
    assert reply["preferences"]["no_trading"] is True and reply["preferences"]["find_upgrades"]["self_found"] is True, said


def test_self_found_in_the_limits_is_never_undone_by_words() -> None:
    for said in ("I don't play SSF, I trade", "I won't buy items over 5 exalted", "I don't trade often"):
        assert _intake(said, character="name", player_limits={"self_found": True})["preferences"]["find_upgrades"]["self_found"] is True


@pytest.mark.parametrize(("said", "kept"), [
    ("How can I improve my damage while keeping my gear?", {"gear"}),
    ("How do I stop dying while keeping my bow?", {"weapon"}),
    ("Can I improve damage without changing my gear?", {"gear"}),
    ("What can I upgrade without replacing my gear?", {"gear"}),
    ("How do I improve without replacing my bow?", {"weapon"}),
    ("What should I change while keeping the same gear?", {"gear"}),
    ("HOW CAN I IMPROVE MY DAMAGE WHILE KEEPING MY GEAR?", {"gear"}),
    ("I want to keep using my bow", {"weapon"}),
    ("Keep wearing my gear", {"gear"}),
    ("keep my unique bow", {"weapon"}),
    ("Keep the same gear", {"gear"}),
    ("keep both weapons", {"weapon"}),
    ("don't replace my bow", {"weapon"}),
    ("Don't change my weapon", {"weapon"}),
    ("I don't want to change my gear", {"gear"}),
    ("keep my gear - no trading", {"gear"}),
    ("Should I keep my bow?", set()),
    ("Is it worth keeping my bow?", set()),
    ("Can I keep using my bow?", set()),
    ("Should I replace my gear?", set()),
    ("Can I not replace my bow?", set()),
    ("I will not be able to keep my bow", set()),
    ("I no longer want to keep my gear", set()),
    ("I play without weapon swap", set()),
    ("without swapping weapons", set()),
])
def test_keeps_in_questions_and_nearby_wording(said: str, kept: set[str]) -> None:
    assert workflows._keeps(said)[0] == kept, said
    hints = _intake(said, character="name")["preferences"]["find_upgrades"]
    assert ("keep_gear" in hints) == ("gear" in kept), said
    assert ("keep_weapon" in hints) == ("weapon" in kept), said
    inspect.signature(server.find_upgrades).bind("imported", **hints)


def test_a_kept_question_still_names_the_worry() -> None:
    reply = _intake("How do I stop dying while keeping my bow?", character="name")
    assert reply["preferences"]["concern"]["means"] == "survival" and reply["preferences"]["find_upgrades"]["keep_weapon"] is True
    both = _intake("keep my gear - no trading", character="name")["preferences"]
    assert both["find_upgrades"]["keep_gear"] is True and both["no_trading"] is True


def test_guide_errors_never_repeat_a_key_the_player_wrote(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pytest.fail("PoB2 started"))
    bad = tmp_path / "g.guide.json"
    bad.write_text('{"spec": {"slug": "s", "title": "t", "stages": [{"stage_id": "a", "label": "A", '
                   '"trade_searches": {"MyPrivateKey": 5}}]}}', encoding="utf-8")
    out = server.import_build_guide(str(bad), load_stages_into_pob=False)
    assert out["error"] == "import_failed" and "MyPrivateKey" not in str(out)
    assert "trade_searches" in out["message"] or "guide format" in out["message"]
    monkeypatch.setattr(server.web_guide, "import_guide", lambda *a, **kw: (_ for _ in ()).throw(KeyError("MyPrivateKey")))
    assert "MyPrivateKey" not in str(server.import_build_guide(str(bad), load_stages_into_pob=False))


def test_a_switched_off_gem_named_again_stays_off_unless_a_flag_is_sent(monkeypatch) -> None:
    stats = {
        "skills": [_group({"name": "Ice Shot", "gem_id": "x", "level": 17, "quality": 20},
                          {"name": "Freeze", "support": True, "level": 1, "quality": 0, "enabled": False})],
        "offense": {"combined_dps": 100}, "character": {"level": 90, "passive_points_used": 0}, "attributes": {},
    }
    fake = _FakeClient(stats)
    monkeypatch.setattr(server, "get_pob_client", lambda: fake)
    monkeypatch.setattr(server, "_compact_stats", lambda s, **kw: s)
    server.set_skill_setup("b", group_index=2, gems=["Ice Shot", "Freeze"])
    sent = next(kw for m, kw in fake.calls if m == "set_skill_group")["gems"]
    assert sent[1]["enabled"] is False and "enabled" not in sent[0]
    fake.calls.clear()
    server.set_skill_setup("b", group_index=2, gems=["Ice Shot", {"name": "Freeze", "enabled": True}])
    sent = next(kw for m, kw in fake.calls if m == "set_skill_group")["gems"]
    assert sent[1]["enabled"] is True


def test_a_mana_worry_explains_the_balanced_goal_without_new_arguments() -> None:
    reply = _intake("I run out of mana on long bosses. Keep Cyclone.", character="export", player_limits={"self_found": True})
    hints = reply["preferences"]["find_upgrades"]
    assert hints == {"goal": "balanced", "self_found": True, "concern": "mana, long boss fights, boss"}
    inspect.signature(server.find_upgrades).bind("imported", **hints)
    assert "no mana goal" in reply["preferences"]["concern"]["goal_note"]
    assert "goal_note" not in _intake("I die a lot", character="name")["preferences"]["concern"]


# ---------------------------------------------------------------- round 5: a refusal is scoped to its own clause, swaps are not weapons


_REVIEW5_REFUSALS = [
    "no trading, im level 85 with under 2k life and keep dying", "No trading, my resistances are under 75",
    "I don't trade and my res is below 50", "No trading, bosses take more than 2 minutes",
    "No trading, and I die to everything except white mobs", "I don't buy anything, my res is under 75",
    "I don't buy anything on the market", "I don't buy items on the market", "I won't buy anything on the trade site",
    "I don't spend currency on my gear", "I won't spend currency on my character",
    "I don't trade, I have more than 5 deaths per map", "No trading - my life is below 2000", "I don't buy on the market",
    "I don’t buy anything on the market", "NO TRADING, MY RESISTANCES ARE UNDER 75",
]


@pytest.mark.parametrize("said", _REVIEW5_REFUSALS)
def test_a_refusal_stays_a_refusal_when_a_later_clause_has_numbers_or_exceptions(said: str) -> None:
    reply = _intake(said, character="export", player_limits={"total_exalted": 50})
    assert reply["preferences"]["no_trading"] is True, said
    assert reply["preferences"]["find_upgrades"]["self_found"] is True, said
    assert reply["preferences"]["player_limits"]["total_exalted"] == 50
    assert said not in str(reply)


@pytest.mark.parametrize("said", [
    "No trading, except for a bow", "No trading unless it’s under 5 exalted", "No trading unless I have to",
    "I don't buy anything over 20", "I don't buy anything that costs more than 5 exalted", "I won't buy rings over 5 exalted",
    "I don't trade for more than a divine", "I don't buy anything, except currency", "I don't trade, only for currency",
    "don't spend currency on a new weapon", "I don't spend currency on my unique bow", "I won't buy with divines",
])
def test_a_cap_or_exception_on_the_refusal_itself_keeps_trading_open(said: str) -> None:
    reply = _intake(said, character="export", player_limits={"total_exalted": 50})
    assert "no_trading" not in reply["preferences"], said
    assert "self_found" not in reply["preferences"]["find_upgrades"], said
    assert said not in str(reply)


@pytest.mark.parametrize("target", [
    "a bow", "bows", "a good bow", "a rare bow", "swords", "crossbows", "shields", "staves", "quarterstaves",
    "a two-handed mace", "my off-hand", "body armour", "a new body armor", "a new pair of boots",
    "any rings", "some rings", "gems", "support gems", "runes", "jewellery", "jewelry", "waystones", "crafting",
])
def test_spending_limit_on_one_item_type_keeps_other_trading_open(target: str) -> None:
    said = f"I don't want to spend currency on {target}, my damage is low"
    prefs = _intake(said, character="export", player_limits={"total_exalted": 50})["preferences"]
    assert "self_found" not in prefs["find_upgrades"]
    assert "no_trading" not in prefs
    assert prefs["player_limits"]["total_exalted"] == 50


@pytest.mark.parametrize("said", [
    "I don't buy anything on the market for bows", "I don't buy anything on the trade site for gems",
    "I won't spend money on my gear or gems", "I don't spend currency on my character with a bow",
    "I don't buy on the market, my bow is fine", "No trading. I don't spend money on a good bow.",
])
def test_item_mentions_do_not_cancel_a_general_trade_refusal(said: str) -> None:
    prefs = _intake(said, character="export", player_limits={"total_exalted": 50})["preferences"]
    assert prefs["find_upgrades"]["self_found"] is True
    assert prefs["no_trading"] is True


@pytest.mark.parametrize(("said", "kept"), [
    ("no weapon swap, my damage is low", set()),
    ("no weapon swaps", set()),
    ("No weapon swap please", set()),
    ("no weapon changes", {"weapon"}),
    ("no weapon replacements", {"weapon"}),
    ("keep my bow", {"weapon"}),
    ("no gear swaps", {"gear"}),
    ("Can you not change my bow?", {"weapon"}),
    ("Could you avoid replacing my gear?", {"gear"}),
    ("Can you please not replace my gear?", {"gear"}),
    ("Avoid replacing my gear", {"gear"}),
    ("Should I keep my bow?", set()),
    ("Should I avoid replacing my gear?", set()),
    ("Can I not replace my bow?", set()),
])
def test_weapon_swap_is_not_keeping_the_weapon_and_direct_requests_keep(said: str, kept: set[str]) -> None:
    assert workflows._keeps(said)[0] == kept, said
    reply = _intake(said, character="export", player_limits={"no_swap": True})
    hints = reply["preferences"]["find_upgrades"]
    assert ("keep_weapon" in hints) == ("weapon" in kept and "gear" not in kept), said
    assert ("keep_gear" in hints) == ("gear" in kept), said
    assert ("weapon" in reply["preferences"]["keep"]) == ("weapon" in kept and "gear" not in kept), said
    inspect.signature(server.find_upgrades).bind("imported", **hints)
    assert said not in str(reply)
