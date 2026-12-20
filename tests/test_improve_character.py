"""The intake for a player who already has a character: fix it before offering anything new."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from poe2_mcp import server, workflows

ROOT = Path(__file__).resolve().parents[1]


def _text(reply: dict) -> str:
    return " ".join(reply["steps"]).lower()


def test_existing_character_is_the_first_route() -> None:
    choose = server.start_here()
    assert next(iter(choose["choose_task"])) == "improve_character"
    assert "improve_character" in choose["then"] and "dying" in choose["then"]
    start = server.INSTRUCTIONS[: server.INSTRUCTIONS.index("RULES")]
    assert start.index("improve_character") < start.index("leveling_guide")
    assert "reroll" in start  # guides and rerolls stay available on request


def test_improve_character_has_its_own_steps_without_guide_or_draft_hints() -> None:
    reply = server.start_here("improve_character", class_name="Monk", main_skill="Ice Strike", weapon_type="quarterstaff",
                              playstyle="boss", ascendancy="Invoker")
    prefs = reply["preferences"]
    for generation_only in ("draft_stage", "rank_main_skills", "discover_builds", "guide", "compare"):
        assert generation_only not in prefs
    assert prefs["keep"] == {"class_name": "Monk", "ascendancy": "Invoker", "main_skill": "Ice Strike",
                             "weapon_type": prefs["keep"]["weapon_type"], "playstyle": "boss"}
    assert prefs["keep"]["weapon_type"]
    text = _text(reply)
    for guide_only in ("get_guide_template", "validate_build_guide", "publish_build_guide", "draft_stage", "discover_builds"):
        assert guide_only not in text, guide_only
    for needed in ("import_warnings", "clone_build", "weapon set", "swap", "resistances", "mana", "bottleneck", "low-cost",
                   "find_upgrades", "cost", "risk", "review_build", "baseline_build_id", "unknown"):
        assert needed in text, needed
    # free fixes come before paid upgrades, and the original is never edited
    assert text.index("low-cost fixes") < text.index("find_upgrades on the original")
    assert "untouched original" in text


def test_only_missing_questions_are_asked_and_no_budget_is_assumed() -> None:
    blank = server.start_here("improve_character")
    asked = [q["ask"] for q in blank["ask_once"]["questions"]]
    assert len(asked) == 3 and all(q["default"] for q in blank["ask_once"]["questions"])
    assert not any("exalted" in q.lower() for q in asked)
    assert "budget_exalted" not in blank["preferences"]["find_upgrades"]
    assert "10 exalted" not in _text(blank)

    told = server.start_here("improve_character", character="Frostfist", concern="I keep dying to bosses",
                             player_limits={"self_found": True})
    assert told["ask_once"]["questions"] == []
    assert told["preferences"]["character"] == {"tool": "refresh_pob_character"}
    assert "Frostfist" not in str(told)
    assert told["preferences"]["concern"]["means"] == "survival"
    assert told["preferences"]["find_upgrades"]["goal"] == "survival"
    assert told["preferences"]["find_upgrades"]["self_found"] is True
    assert told["preferences"]["player_limits"] == {"self_found": True}
    assert "player_limits" in told["steps"][0]


def test_concerns_map_to_the_matching_goal_and_codes_to_import() -> None:
    def goal(concern: str) -> str:
        return server.start_here("improve_character", concern=concern)["preferences"]["find_upgrades"]["goal"]

    assert goal("my damage is low") == "damage"
    assert goal("my Deadeye's damage is low") == "damage"
    assert goal("bosses are too tough, I can't kill them") == "damage"
    assert goal("bosses take forever to die") == "damage"
    assert goal("enemies don't die fast enough") == "damage"
    assert goal("bosses are too tanky") == "damage"
    assert goal("bosses kill me") == "survival"
    assert goal("my defences are bad") == "survival"
    assert goal("nothing dies") == "damage"
    assert goal("I can't one shot bosses") == "damage"
    assert "choose_task" in server.start_here("reroll", concern="bored")
    assert goal("I die and my damage is low") == "balanced"
    assert goal("what should I upgrade for my skill") == "balanced"
    assert goal("I run out of mana") == "balanced"
    assert goal("what should I upgrade next") == "balanced"
    assert server.start_here("improve_character", concern="out of mana")["preferences"]["concern"]["means"] == "mana"
    link = server.start_here("improve_character", character="https://pobb.in/abc123")
    assert link["preferences"]["character"] == {"tool": "import_build"}
    assert "abc123" not in str(link)
    for value in ("POBB.IN/abc", "www.pobb.in/example", "eNrc1234abcd-_" * 2):
        assert server.start_here(character=value)["preferences"]["character"]["tool"] == "import_build"
    assert server.start_here("fix my character", concern="dying")["task"] == "improve_character"
    budget = server.start_here("improve_character", player_limits={"total_exalted": 40})
    assert budget["preferences"]["player_limits"]["total_exalted"] == 40
    assert budget["preferences"]["find_upgrades"] == {"goal": "balanced"}
    assert not any("spend" in q["ask"] for q in budget["ask_once"]["questions"])


def test_source_or_concern_routes_to_advice_and_hints_are_callable(monkeypatch) -> None:
    assert server.start_here(concern="low damage")["task"] == "improve_character"
    assert server.start_here(character="export")["preferences"]["character"]["tool"] == "import_build"
    for limits in ({"self_found": True}, {"total_exalted": 0}, {"total_exalted": 40, "self_found": True}):
        reply = server.start_here(character="name", concern="I keep dying", player_limits=limits)
        hints = reply["preferences"]["find_upgrades"]
        inspect.signature(server.find_upgrades).bind("imported", **hints)
        assert hints == {"self_found": True, "goal": "survival", "concern": "survival"}
    seen = {}
    monkeypatch.setattr(server, "get_pob_client", lambda: None)
    monkeypatch.setattr(server.upgrades, "find_upgrades", lambda *args, **kw: seen.update(kw) or {"upgrades": [{"trade_url": "hidden"}]})
    out = server.find_upgrades("imported", **hints)
    assert seen["can_trade"] is False and "trade_url" not in str(out)
    server.find_upgrades("imported")
    assert seen["can_trade"] is True


def test_guide_flows_are_unchanged() -> None:
    for task in ("leveling_guide", "endgame_guide"):
        reply = server.start_here(task, class_name="Shadow", weapon_type="daggers")
        assert {"draft_stage", "rank_main_skills", "discover_builds"} <= set(reply["preferences"])
        assert any("get_guide_template" in step for step in reply["steps"])
    assert server.start_here("change_build")["steps"]


def test_docs_put_the_existing_character_first() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    table = readme[readme.index("| You want | Say |"):]
    assert table.index("dying") < table.index("leveling guide")
    playbook = (ROOT / "AGENT_PLAYBOOK.md").read_text(encoding="utf-8")
    assert playbook.index("improve_character") < playbook.index("For guides")
    assert re.search(r"Keep the original", playbook)
    assert workflows.WORKFLOWS["improve_character"]["questions"] == ["character", "problem", "constraints"]
