"""The core of the power search: scoring, gates, the one damage reading, and accepting or refusing a build."""

from __future__ import annotations

import json
import math
import time
from types import SimpleNamespace
from typing import Any

import pytest

from poe2_mcp import db, feel_audit, power
from poe2_mcp.power import Condition, Ctx, Damage, Goal

HIT = {"Physical": 5000.0, "Fire": 9000.0, "Cold": 9000.0, "Lightning": 9000.0, "Chaos": 5000.0}
RES = {"Fire": 75.0, "Cold": 75.0, "Lightning": 75.0, "Chaos": 30.0}


def _row(dps: float = 100_000.0, **over: Any) -> dict[str, Any]:
    row = {
        "dps": dps, "others_dps": 0.0, "combined_dps": dps, "hits": dict(HIT), "total_ehp": 20_000.0, "resists": dict(RES), "spirit": 0.0,
        "unmet": {}, "main_skill_name": "Spark", "main_skill_stat_set_index": 1, "cast_rate": 2.0, "hit_speed": 2.0, "speed": 2.0,
    }  # fmt: skip
    for key, value in over.items():
        row[key] = {**row[key], **value} if key in ("hits", "resists") else value
    return row


def _score(goal: Goal, row: dict[str, Any]) -> float:
    return goal.score(row, row["dps"])


# ---------------------------------------------------------------- objective


def test_utility_follows_its_four_slopes() -> None:
    e = math.e
    assert power.utility(1, 10, 100, 1000) == 0 and power.utility(0, 10, 100, 1000) == 0
    assert power.utility(e, 10, 100, 1000) == pytest.approx(1.6)
    below, good, great = 1.6 * math.log(10), math.log(10), 0.5 * math.log(10)
    assert power.utility(10 * e, 10, 100, 1000) == pytest.approx(below + 1)
    assert power.utility(100 * e, 10, 100, 1000) == pytest.approx(below + good + 0.5)
    assert power.utility(1000 * e, 10, 100, 1000) == pytest.approx(below + good + great + 0.15)
    assert power.utility(None, 10, 100, 1000) > power.utility(1e6, 10, 100, 1000)  # immune


def test_score_is_the_formula_of_the_plan() -> None:
    t = feel_audit.STAGE_TARGETS["endgame"]
    dps, hit = (t["dps_floor"], t["dps_good"], t["dps_great"]), (t["max_hit_floor"], t["max_hit_good"], t["max_hit_great"])
    expected = (
        power.utility(100_000, *dps) + 0.65 * power.utility(5000, *hit) + 0.25 * power.utility(9000 / 1.6, *hit)
        + 0.08 * power.utility(5000, *hit) + 0.1 * math.log(20_000)
    )  # fmt: skip
    goal = Goal("endgame")
    assert _score(goal, _row()) == pytest.approx(expected)
    assert _score(goal, _row(resists={"Fire": 65.0})) == pytest.approx(expected - 0.12)
    assert _score(goal, _row(resists={"Chaos": 5.0})) == pytest.approx(expected - 0.08)


def test_missing_resistance_is_judged_by_the_stage() -> None:
    low = _row(resists={"Fire": 30.0, "Cold": 30.0, "Lightning": 30.0, "Chaos": 0.0})
    capped = _row(resists={"Chaos": 0.0})
    assert _score(Goal("campaign_early"), low) == pytest.approx(_score(Goal("campaign_early"), capped))
    assert _score(Goal("campaign_late"), capped) - _score(Goal("campaign_late"), low) == pytest.approx(0.012 * 60)


def test_damage_past_great_is_worth_less_than_the_hit_it_costs() -> None:
    goal = Goal("endgame")
    glass = _row(400_000.0 * 1.2, hits={"Physical": 3000.0})
    sturdy = _row(400_000.0, hits={"Physical": 4000.0})
    assert _score(goal, sturdy) > _score(goal, glass)


def test_immune_is_not_zero() -> None:
    goal = Goal("endgame")
    immune = _row(hits={"Chaos": None}, resists={"Chaos": 0.0})
    assert _score(goal, immune) > _score(goal, _row())
    assert goal.gates(_row(), immune) == []
    assert goal.gates(immune, _row(resists={"Chaos": 0.0}))  # the immunity goes and leaves less than the stage asks
    assert goal.gates(_row(), _row(total_ehp=None)) == [] and _score(goal, _row(total_ehp=None)) > _score(goal, _row())


def test_setup_damage_counts_half_and_only_for_its_uptime() -> None:
    goal = Goal("endgame", {"Shocked": Condition(0.5, "Spark", {"conditionEnemyShocked": True}), "Cursed": Condition(0.8, "Despair", {"x": 1})})
    assert goal.config == {"conditionEnemyShocked": True, "x": 1} and goal.uptime == 0.5
    row = _row(100_000.0, setup=_row(140_000.0))
    assert goal.setup_damage(row, 100_000.0) == pytest.approx(120_000)
    assert goal.setup_damage(row, 40_000.0) == pytest.approx(48_000)  # the same share on the reachable part
    t = feel_audit.STAGE_TARGETS["endgame"]
    gain = _score(goal, row) - _score(goal, _row(100_000.0))
    assert gain == pytest.approx(0.5 * math.log(120_000 / 100_000)) and t["dps_good"] == 120_000


# ---------------------------------------------------------------- gates


@pytest.mark.parametrize(
    ("before", "after", "word"),
    [
        ({}, {"spirit": -1.0}, "Spirit"),
        ({"spirit": -180.0}, {"spirit": -181.0}, "Spirit"),
        ({}, {"unmet": {"Str": 3.0}}, "Str"),
        ({"unmet": {"Str": 3.0}}, {"unmet": {"Str": 4.0}}, "Str"),
        ({}, {"resists": {"Cold": 74.0}}, "Cold"),
        ({"resists": {"Cold": 60.0}}, {"resists": {"Cold": 59.0}}, "Cold"),
        ({}, {"resists": {"Chaos": 24.0}}, "Chaos"),
        ({}, {"hits": {"Physical": 4400.0}}, "physical hit"),
        ({}, {"total_ehp": 18_900.0}, "toughness"),
        ({}, {"orphans": [1, 2]}, "connected"),
    ],
)
def test_a_gate_closes(before: dict, after: dict, word: str) -> None:
    reasons = Goal("endgame").gates(_row(**before), _row(**after))
    assert len(reasons) == 1 and word in reasons[0]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"spirit": -180.0}, {"spirit": -180.0}),  # broken before, no worse now
        ({"unmet": {"Str": 3.0}}, {"unmet": {"Str": 2.0}}),
        ({"resists": {"Cold": 80.0}}, {"resists": {"Cold": 75.0}}),
        ({"resists": {"Chaos": 60.0}}, {"resists": {"Chaos": 25.0}}),
        ({"hits": {"Physical": 9000.0}}, {"hits": {"Physical": 4500.0}}),  # still at the floor of the stage
        ({"hits": {"Physical": 2000.0}}, {"hits": {"Physical": 1901.0}}),
        ({}, {"total_ehp": 19_001.0}),
    ],
)
def test_a_gate_stays_open(before: dict, after: dict) -> None:
    assert Goal("endgame").gates(_row(**before), _row(**after)) == []


def test_a_count_is_only_refused_when_it_grows() -> None:
    goal = Goal("endgame")
    assert "Raise Zombie" in goal.gates(_row(), _row(too_many={"Raise Zombie": 7}))[0]
    assert not goal.gates(_row(too_many={"Spark": 2}), _row(too_many={"Spark": 2}))  # how the player set up the given build


def test_a_change_that_failed_is_refused() -> None:
    assert Goal("endgame").gates(_row(), {"error": "No such item"}) == ["No such item"]


# ---------------------------------------------------------------- damage: a cheap guess, then a confirmation


def _damage(value: float | None, sheet: float = 100.0, confidence: str = "derived", **over: Any) -> Damage:
    return Damage(value, sheet, confidence, **{"low": value, "high": value, "row": _row(sheet), "context": "ctx", **over})


def _factors(monkeypatch: pytest.MonkeyPatch, *factors: float | None) -> list[dict[str, Any]]:
    """The factor of the accepted build, then of the candidate."""
    seen: list[dict[str, Any]] = []

    def factor(candidate: dict[str, Any], context: Any) -> float | None:
        assert context == "ctx"
        seen.append(candidate["offense"])
        return factors[len(seen) - 1]

    monkeypatch.setattr(power, "reachable_damage", SimpleNamespace(effective_factor=factor))
    return seen


def test_the_guess_scales_the_confirmed_damage(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _factors(monkeypatch, 0.5, 0.25)
    # Twice PoB2's damage from twice the speed on a cooldown gains nothing.
    assert power.estimate(_damage(40.0), _row(200.0)) == pytest.approx(40)
    assert set(seen[0]) == {"combined_dps", "main_skill_name", "main_skill_stat_set_index", "cast_rate", "hit_speed", "speed", "minion"}


@pytest.mark.parametrize("factors", [(0.5, None), (None, 0.5), (0.0, 0.0)])
def test_a_guess_that_cannot_be_made_is_unknown_not_a_number(monkeypatch: pytest.MonkeyPatch, factors: tuple) -> None:
    _factors(monkeypatch, *factors)
    assert power.estimate(_damage(40.0), _row(200.0)) is None


def test_without_a_number_damage_is_never_the_reason_to_change() -> None:
    unknown, known = _damage(None, 100.0, "none"), _damage(50.0, 100.0)
    assert power.comparable(known, _damage(None, 300.0, "none")) == (50, 50)
    assert power.comparable(known, _damage(None, 80.0, "none")) == pytest.approx((50, 40))  # a loss PoB2 shows still counts
    assert power.comparable(unknown, _damage(500.0, 300.0, "measured")) == (100, 100)
    assert power.estimate(unknown, _row(300.0)) == 100


def test_a_looser_label_or_a_new_guess_counts_with_its_low_end() -> None:
    old = _damage(50.0, confidence="derived", low=45.0, high=55.0, assumptions=frozenset({"a"}))
    wide = {"low": 30.0, "high": 90.0}
    assert power.comparable(old, _damage(60.0, confidence="estimated", assumptions=frozenset({"a"}), **wide)) == (50, 30)
    assert power.comparable(old, _damage(60.0, confidence="derived", assumptions=frozenset({"a", "b"}), **wide)) == (50, 30)
    assert power.comparable(old, _damage(60.0, confidence="derived", assumptions=frozenset({"a"}), **wide)) == (50, 60)
    assert power.comparable(old, _damage(60.0, confidence="measured", **wide)) == (50, 60)


def test_confirm_measures_reachable_damage_and_applies_the_mana_share(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()
    client.rows["b"] = _row(90.0, raw_dps=120.0, others_dps=30.0)
    found = {"reachable_boss_dps": 80.0, "range": [40.0, 100.0], "confidence": "estimated", "assumptions": ["0.7 of hits land"], "needs": None}
    asked = []
    module = SimpleNamespace(
        reach_context=lambda c, b: ("context", b), model=lambda context, stats: found,
        remeasure=lambda c, b, context: asked.append((b, context)) or found,
    )  # fmt: skip
    monkeypatch.setattr(power, "reachable_damage", module)
    ctx = Ctx(client, None, "b", "Spark", 90, "medium", "endgame", {}, frozenset(), Goal("endgame"), 0.0)  # type: ignore[arg-type]
    row, damage = power.confirm(ctx, "b")
    assert row["dps"] == 90 and damage.sheet == 60  # its own damage: reachable damage picks the second skill itself
    assert (damage.value, damage.low, damage.high) == (40, 20, 50) and damage.context == ("context", "b")
    assert damage.assumptions == {"# of hits land"}
    found.update(reachable_boss_dps=None, range=None, confidence="none")
    assert power.confirm(ctx, "b")[1].value is None
    # A changed build is measured with the context of the build it came from, and keeps that context.
    assert not asked and power.confirm(ctx, "b", "old")[1].context == "old" and asked == [("b", "old")]


# ---------------------------------------------------------------- measuring and accepting


def _file(what: dict[str, Any]) -> str:
    """A build file with what `_touched` looks at."""
    worn = {"Ring 1": "Ruby Ring", "Helmet": "Iron Crown", "Weapon 1": "Bow", **what.get("worn", {})}
    items = "".join(f'<Item id="{n}">{text}</Item>' for n, text in enumerate(worn.values(), 1))
    slots = "".join(f'<Slot name="{slot}" itemId="{n}"/>' for n, slot in enumerate(worn, 1))
    config = "".join(f'<Input name="{k}" number="{v}"/>' for k, v in what.get("config", {"enemyLevel": 80}).items())
    links = "".join(
        "<Skill enabled='true' source='nil'>" + "".join(f"<Gem enabled='true' nameSpec='{g}' variantId='{g}' skillStageCount='{what.get('stages', 'nil')}'/>" for g in link) + "</Skill>"
        for link in what.get("links", [["Spark", "Heft"], ["Frost Bomb"]])
    )
    return (
        f'<PathOfBuilding2><Build level="{what.get("level", 90)}" className="Witch" ascendClassName="Lich"/><Config activeConfigSet="1"><ConfigSet id="1">{config}</ConfigSet></Config>'
        f'<Items activeItemSet="1">{items}<ItemSet id="1">{slots}</ItemSet></Items><Skills activeSkillSet="1"><SkillSet id="1">{links}</SkillSet></Skills>'
        f'<Tree activeSpec="1"><Spec nodes="{what.get("nodes", "1,2,3")}"><Overrides><AttributeOverride strNodes="{what.get("str", "")}"/></Overrides></Spec></Tree></PathOfBuilding2>'
    )


class _Client:
    """Sessions are names with a scripted row; a change is the row it leads to."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {"start": _row()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, action: str, **p: Any) -> dict[str, Any]:
        self.calls.append((action, p))
        if action == "clone_build":
            new = f"s{len(self.calls)}"
            self.rows[new] = self.rows[p["source_build_id"]]
            return {"build_id": new}
        if action == "delete_session":
            del self.rows[p["build_id"]]
            return {}
        if action == "apply_change":
            if p["change"].get("fails"):
                raise RuntimeError("That item cannot be worn")
            self.rows[p["build_id"]] = {**self.rows[p["build_id"]], **p["change"]["to"]}
            return {"build_id": p["build_id"], "stats": {}}
        if action == "get_stats":
            return {"stats": {}}
        if action == "export_build":
            return {"xml": _file(self.rows[p["build_id"]].get("file") or {})}
        assert action == "measure_changes"
        base = self.rows[p["build_id"]]
        return {"baseline": dict(base), "results": [{**base, **c.get("to", {}), **({"dps": 2 * base["dps"]} if c.get("config") else {})} for c in p["changes"]]}


def _ctx(client: _Client, **over: Any) -> Ctx:
    ctx = Ctx(client, None, "start", "Spark", 90, "medium", "endgame", {}, frozenset(), Goal("endgame"), time.monotonic() + 60, **over)  # type: ignore[arg-type]
    ctx.shared |= {"start_build": "start", "support_gems": frozenset({"Heft", "Brutality II"})}
    ctx.sessions.add("start")
    ctx.row, ctx.damage = power.confirm(ctx, "start")
    ctx.start = ctx.row
    return ctx


def _reach_module(model: Any, factor: Any = None) -> SimpleNamespace:
    """A stand-in for reachable_damage: the context is the build id, and `model(build_id)` answers for that build."""
    return SimpleNamespace(
        reach_context=lambda c, build_id: (c, build_id), model=lambda context, stats: model(*context),
        remeasure=lambda c, build_id, context: model(c, build_id), effective_factor=factor or (lambda stats, context: 1.0),
    )  # fmt: skip


@pytest.fixture(autouse=True)
def _all_reachable(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """All of PoB2's damage is reachable, unless a test says otherwise or runs PoB2 itself."""
    if "end_to_end" in request.node.name:
        return

    def model(client: Any, build_id: str) -> dict[str, Any]:
        dps = client.rows[build_id]["dps"]
        return {"reachable_boss_dps": dps, "range": [dps, dps], "confidence": "measured"}

    monkeypatch.setattr(power, "reachable_damage", _reach_module(model=model))


def test_measure_works_in_batches_and_adds_the_setup_reading() -> None:
    client = _Client()
    ctx = _ctx(client, parts=[(1, 1.0), (2, 0.5)])
    client.calls.clear()
    _, rows = power.measure(ctx, [{"to": {"dps": float(i)}} for i in range(1000)], full=False)
    assert [len(p["changes"]) for _, p in client.calls] == [400, 400, 200] and [r["dps"] for r in rows] == list(range(1000))
    assert all(p["row_errors"] and p["drafting"] and p["full"] is False and p["parts"] == [[1, 1.0], [2, 0.5]] for _, p in client.calls)
    ctx.goal = Goal("endgame", {"Shocked": Condition(1.0, "Spark", {"conditionEnemyShocked": True})})
    client.calls.clear()
    base, rows = power.measure(ctx, [{"config": {"enemyLevel": 80}}])
    assert client.calls[1][1]["changes"] == [
        {"config": {"conditionEnemyShocked": True}}, {"config": {"enemyLevel": 80, "conditionEnemyShocked": True}}]  # fmt: skip
    assert client.calls[1][1]["damage_only"] and base["setup"]["dps"] == 2 * base["dps"] and "setup" in rows[0]


def test_rank_keeps_only_better_changes_that_pass_the_gates() -> None:
    ctx = _ctx(_Client())
    changes = [{"to": {"dps": d, "spirit": s}} for d, s in ((110_000.0, 0.0), (150_000.0, -5.0), (120_000.0, 0.0), (90_000.0, 0.0))]
    assert [c.change["to"]["dps"] for c in power.rank(ctx, changes)] == [120_000, 110_000]


def test_an_accepted_build_gets_its_own_context_and_a_failure_there_keeps_the_old_one(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client()
    ctx = _ctx(client)
    better = {"to": {"dps": 150_000.0}}
    assert power.try_change(ctx, better, {"area": "gear", "piece": "Bow"}) and ctx.damage.context == (client, ctx.build_id)
    kept, row = ctx.build_id, ctx.row

    def broken(c: Any, build_id: str) -> Any:
        raise RuntimeError("PoB2 stopped")

    monkeypatch.setattr(power.reachable_damage, "reach_context", broken)
    with pytest.raises(RuntimeError):
        power.try_change(ctx, {"to": {"dps": 200_000.0}}, {"area": "gear", "piece": "Better bow"})
    assert ctx.build_id == kept and kept in client.rows and ctx.row == row and len(ctx.receipts) == 1


def test_the_shortlist_keeps_unknown_candidates_and_the_confirmation_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guess likes `wrong` best and cannot judge `odd`; the full measurement says the opposite."""
    real = {100_000.0: 50_000.0, 150_000.0: 30_000.0, 90_000.0: 80_000.0}

    def model(client: Any, build_id: str) -> dict[str, Any]:
        value = real[client.rows[build_id]["dps"]]
        return {"reachable_boss_dps": value, "range": [value, value], "confidence": "derived", "assumptions": []}

    monkeypatch.setattr(power, "reachable_damage", _reach_module(
        model=model, factor=lambda stats, context: None if stats["offense"]["cast_rate"] == 9 else 0.5,
    ))  # fmt: skip
    client = _Client()
    client.rows["start"]["raw_dps"] = 100_000.0
    ctx = _ctx(client)
    assert ctx.damage.value == 50_000
    wrong, odd = {"to": {"dps": 150_000.0, "raw_dps": 150_000.0}}, {"to": {"dps": 90_000.0, "raw_dps": 90_000.0, "cast_rate": 9}}
    found = power.rank(ctx, [odd, wrong])
    assert [c.change for c in found] == [wrong, odd] and found[0].gain > 0 and found[1].gain is None
    assert not power.try_change(ctx, wrong, {"area": "supports", "piece": "wrong"})
    assert power.try_change(ctx, odd, {"area": "supports", "piece": "odd"})
    assert ctx.damage.value == 80_000 and ctx.receipts[0]["damage_pct"] == 60 and ctx.receipts[0]["confidence"] == "derived"


def test_commit_keeps_the_winner_and_deletes_the_loser() -> None:
    client = _Client()
    ctx = _ctx(client)
    assert power.try_change(ctx, {"to": {"dps": 120_000.0}}, {"area": "gear", "slot": "Ring 1", "piece": "ring"})
    first = ctx.build_id
    assert first != "start" and set(client.rows) == {"start", first} and client.rows["start"]["dps"] == 100_000
    receipt = ctx.receipts[0]
    assert set(receipt) == set(power.RECEIPT_FIELDS) and receipt["damage_pct"] == 20.0 and receipt["hit_pct"] == 0.0
    assert not power.try_change(ctx, {"to": {"dps": 119_000.0}}, {"area": "gear", "piece": "worse ring"})
    assert not power.try_change(ctx, {"to": {"dps": 500_000.0, "spirit": -1.0}}, {"area": "gear", "piece": "greedy ring"})
    assert not power.try_change(ctx, {"fails": True}, {"area": "gear", "piece": "wrong ring"})
    assert ctx.build_id == first and set(client.rows) == {"start", first} and len(ctx.receipts) == 1
    assert ["no better" in ctx.refused[0], "Spirit" in ctx.refused[1], "cannot be worn" in ctx.refused[2]] == [True] * 3
    with pytest.raises(ValueError, match="piece"):
        power.commit(ctx, "x", {"area": "gear"})
    with pytest.raises(ValueError, match="damage"):
        power.commit(ctx, "x", {"area": "gear", "piece": "a", "damage": 3})


def test_small_losses_of_toughness_do_not_add_up() -> None:
    ctx = _ctx(_Client())
    assert power.try_change(ctx, {"to": {"dps": 150_000.0, "total_ehp": 19_200.0}}, {"area": "tree", "piece": "a"})
    assert not power.try_change(ctx, {"to": {"dps": 250_000.0, "total_ehp": 18_400.0}}, {"area": "tree", "piece": "b"})
    assert "toughness would fall by 8%" in ctx.refused[0]


def test_a_branch_wins_only_when_it_ends_higher() -> None:
    client = _Client()
    ctx = _ctx(client)
    side = power.branch(ctx, power.apply(ctx, {"to": {"dps": 80_000.0}}))
    assert power.try_change(side, {"to": {"dps": 130_000.0}}, {"area": "gear", "piece": "maul"})
    assert ctx.build_id == "start" and power.adopt(ctx, side, {"area": "packages", "piece": "Giant's Blood"})
    assert [r["piece"] for r in ctx.receipts] == ["Giant's Blood", "maul"] and set(client.rows) == {"start", ctx.build_id}


def test_what_the_player_keeps_is_not_changed() -> None:
    ctx = _ctx(_Client(), fixed={"Helmet": "corrupted"})
    assert ctx.may_change("Ring 1") and ctx.may_change("Weapon 1") and not ctx.may_change("Helmet")
    ctx.keep = frozenset({"weapon", "Ring 1", "jewels"})
    assert [ctx.may_change(s) for s in ("Ring 1", "Weapon 2", "Jewel 12", "Boots")] == [False, False, False, True]


@pytest.mark.parametrize(("keep", "file", "word"), [
    (set(), {"config": {"enemyLevel": 80, "enemyFireResist": -60}}, "enemyFireResist"),
    (set(), {"config": {"enemyLevel": 1}}, "enemyLevel"),
    (set(), {"config": {}}, "enemyLevel"),
    (set(), {"level": 95}, "level"),
    (set(), {"stages": 20}, "Spark, stages"),
    ({"gear"}, {"worn": {"Ring 1": "Topaz Ring"}}, "Ring 1"),
    ({"gear"}, {"worn": {"Ring 2": "Topaz Ring"}}, "Ring 2"),
    ({"Ring 1"}, {"worn": {"Ring 1": "Topaz Ring"}}, "Ring 1"),
    ({"weapon"}, {"worn": {"Weapon 1": "Better Bow"}}, "Weapon 1"),
    ({"jewels"}, {"worn": {"Jewel 7": "Ruby"}}, "Jewel 7"),
    ({"tree"}, {"nodes": "1,2,4"}, "passive tree"),
    ({"tree"}, {"str": "2"}, "passive tree"),
    ({"supports"}, {"links": [["Spark", "Brutality II"], ["Frost Bomb"]]}, "supports"),
    ({"skills"}, {"links": [["Spark", "Heft"]]}, "skills"),
])  # fmt: skip
def test_commit_refuses_what_a_search_may_not_change(keep: set[str], file: dict[str, Any], word: str) -> None:
    client = _Client()
    ctx = _ctx(client)
    ctx.keep = frozenset(keep)
    better = {"to": {"dps": 300_000.0, "file": file}}
    assert not power.try_change(ctx, better, {"area": "gear", "piece": "x"}) and word in ctx.refused[0]
    assert ctx.build_id == "start" and set(client.rows) == {"start"}
    if keep:  # only because the player wants it so
        ctx.keep = frozenset({"gear", "tree", "supports", "skills", "jewels"} - keep - ({"gear"} if keep & {"Ring 1", "weapon"} else set()))
        assert power.try_change(ctx, better, {"area": "gear", "piece": "x"}), ctx.refused


def test_a_fixed_item_stays_even_when_a_step_forgets_to_ask() -> None:
    client = _Client()
    ctx = _ctx(client, fixed={"Ring 1": "corrupted"})
    assert not power.try_change(ctx, {"to": {"dps": 300_000.0, "file": {"worn": {"Ring 1": "Topaz Ring"}}}}, {"area": "gear", "piece": "Ring"})
    assert "Ring 1 (corrupted)" in ctx.refused[0]
    assert power.try_change(ctx, {"to": {"dps": 300_000.0, "file": {"worn": {"Helmet": "Crown"}}}}, {"area": "gear", "piece": "Helmet"})


def test_every_step_can_be_loaded() -> None:
    for spec in power.STEPS:
        assert callable(power._resolve(spec.where)) and spec.area in power.AREAS


# ---------------------------------------------------------------- end to end with PoB2


def test_push_build_runs_end_to_end_and_leaves_the_given_build_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    from poe2_mcp.pob_client import PoB2Client

    pob, conn = PoB2Client(), db.connect_db()
    try:
        bid = pob.call("create_build", class_name="Sorceress", ascendancy="Stormweaver", level=70, name="push")["build_id"]
        pob.call("equip_item", build_id=bid, slot_name="Amulet", raw_text="Rarity: UNIQUE\nTest\nStellar Amulet\nItem Level: 70\nImplicits: 0\n+200 to Intelligence\n+30 to maximum Life")
        pob.call("equip_item", build_id=bid, slot_name="Ring 1", raw_text="Rarity: RARE\nTest\nRuby Ring\nItem Level: 70\nImplicits: 0\n+20 to maximum Life\nCorrupted")
        pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Spark", "level": 18}], set_as_main=True)
        pob.call("set_skill_group", build_id=bid, group_index=None, gems=[{"name": "Fireball", "level": 18}])

        # PoB2 writes a few defaults once a build was loaded from its file, so the build is loaded again before it is compared.
        pob.call("delete_session", build_id=pob.call("clone_build", source_build_id=bid)["build_id"])
        pob.call("get_stats", build_id=bid)
        given = pob.call("export_build", build_id=bid)["xml"]
        sessions = pob.call("list_sessions")["build_ids"]

        # Nothing is built yet: the same build comes back as a new one, and the result says what did not run.
        for spec in power.STEPS:
            monkeypatch.setattr(power._resolve(spec.where), "stub", True, raising=False)
        res = power.push_build(pob, conn, bid, seconds=60)
        assert res["build_id"] != bid and res["skill"] == "Spark" and res["stage"] == "early_maps" and res["receipts"] == []
        assert res["before"] == res["after"] and res["after"]["damage"] > 0
        assert any("not built yet" in n or "is built yet" in n for n in res["notes"])

        # One real step: it is measured, applied, receipted, and the rest is skipped on request.
        def level_up(ctx: Ctx) -> None:
            assert ctx.fixed == {"Amulet": "a worn unique", "Ring 1": "corrupted"} and not ctx.may_change("Amulet")
            change = {"groups": [{"index": ctx.main_group, "gems": [{"name": ctx.skill, "level": 20}]}]}
            given_score = ctx.score()
            found = power.rank(ctx, [change])[0]
            assert power.try_change(ctx, found.change, {"area": "supports", "piece": "level 20 gem"})
            # PoB2's figure is the same number; how much of it is reachable was only a guess before.
            assert ctx.row["dps"] == pytest.approx(found.row["dps"]) and ctx.score() - given_score == pytest.approx(found.gain, rel=0.02)
            raise RuntimeError("late failure")

        # What a player assumes, or how often a skill is counted, is not a better build.
        def cheat(ctx: Ctx) -> None:
            main = ctx.main_group
            for n, change in enumerate([
                {"config": {"enemyFireResist": -60, "enemyColdResist": -60, "enemyLightningResist": -60}}, {"config": {"conditionEnemyShocked": True}},
                {"groups": [{"index": main, "count": 10}]}, {"slot": "Ring 2", "raw": "Rarity: RARE\nTest\nTopaz Ring\nItem Level: 70\nImplicits: 0\n+90 to maximum Life"},
                {"nodes": [passive]}, {"groups": [{"index": main, "add": [{"name": "Controlled Destruction", "level": 1}]}]},
                {"groups": [{"index": main + 1, "remove": True}]},
            ]):  # fmt: skip
                assert not power.try_change(ctx, change, {"area": "supports", "piece": str(n)}), change
            assert len(ctx.refused) == 7 and not any("measured no better" in r for r in ctx.refused), ctx.refused

        with db.connect_db() as index:
            near = {r[0]: json.loads(r[1]) for r in index.execute("SELECT id, neighbors_json FROM passives WHERE node_type = 'Normal' AND ascendancy = ''")}
        taken = pob.call("get_stats", build_id=bid)["stats"]["character"]["allocated_node_ids"]
        passive = next(n for n, others in near.items() if n not in taken and set(others) & set(taken))
        monkeypatch.setattr("poe2_mcp.power_gear.gear_and_layers", cheat)
        cheated = power.push_build(pob, conn, bid, areas={"gear"}, keep={"Ring 2", "tree", "supports", "skills"}, seconds=60)
        assert not cheated["receipts"] and not any("stopped early" in n for n in cheated["notes"]), cheated["notes"]
        pob.call("delete_session", build_id=cheated["build_id"])

        before = res["after"]["score"]
        monkeypatch.setattr("poe2_mcp.power_skills.relink", level_up)
        pushed = power.push_build(pob, conn, bid, areas={"supports"}, seconds=60)
        assert [r["piece"] for r in pushed["receipts"]] == ["level 20 gem"] and pushed["after"]["score"] > before
        assert any("late failure" in n for n in pushed["notes"]), pushed["notes"]
        ran = {s["step"] for s in pushed["steps"] if not s["result"].startswith("skipped")}
        assert ran == {"5 supports", "receipts", "9 verify"}
        other = power.push_build(pob, conn, bid, main_skill="fireball", areas=set(), seconds=60)
        assert other["skill"] == "Fireball" and other["after"]["main_skill_name"] == "Fireball"

        assert pob.call("export_build", build_id=bid)["xml"] == given
        for r in (res, pushed, other):
            pob.call("delete_session", build_id=r["build_id"])
        assert pob.call("list_sessions")["build_ids"] == sessions
        for wrong in ({"price": "free"}, {"stage": "act 9"}, {"areas": {"boots"}}, {"keep": {"shoes"}}, {"main_skill": "Arc"}):
            with pytest.raises(ValueError):
                power.push_build(pob, conn, bid, **wrong)  # type: ignore[arg-type]
        assert pob.call("list_sessions")["build_ids"] == sessions
    finally:
        conn.close()
        pob.close()
