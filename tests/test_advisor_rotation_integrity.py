"""The rotation estimator, the fight simulator and the Impale estimator agree on what PoB2 measures, and say what it does not.

Crossbow shots: PoB2 adds the reload to the speed of a shot and copies the shot's cost from its Load skill, which lists
none. A shot whose own level data lists a Mana cost then reads as free, which is not a measurement; a shot whose own data
lists none (Crossbow Shot, Requiem, Graven Stakes) is genuinely free. Plasma Blast's charge and release are not verified.
Spell Impales: PoB2 reads the stored hit per weapon hand, and a Spell has none. Extraction: counted per landed hit, never
per press, since a press can hold several hits (Shadow Assault: three Strikes, the first and third with both hands).

The rule tests need no PoB2, database or local guide, so they run on a clean checkout.
"""

from __future__ import annotations

import inspect
import json
import math
from contextlib import closing
from pathlib import Path
from typing import Any, Iterator

import pytest

from poe2_mcp import config
from poe2_mcp import encounter_profile as ep
from poe2_mcp import impale, rotation_cost
from poe2_mcp.encounter_runner import _best_case_mana, forecast

ROOT = Path(__file__).parents[1]
PLASMA = ROOT / "guides" / "gemling-crossbow-plasma-galvanic-endgame.guide.json"
BONESTORM = ROOT / "guides" / "battle-neon-pro-spectral-bonestorm-infiltrator.guide.json"
DAGGER = ROOT / "docs" / "guides" / "shadow-infiltrator-spectral-impale-dagger.guide.json"
POB_INSTALLED = (config.POB2_SRC_DIR / "Data" / "Gems.lua").is_file()
needs_pob = pytest.mark.skipif(not POB_INSTALLED, reason="PoB2 is not installed (vendor/pob2)")


def _code(path: Path, stage: int) -> str:
    if path in (PLASMA, BONESTORM) and not path.is_file():
        pytest.skip(f"Optional local guide is absent: {path.name}")
    return json.loads(path.read_text(encoding="utf-8"))["spec"]["stages"][stage]["pob_code"]


# ----- a small PoB2 data tree, so the crossbow rule is tested without PoB2 installed --------------------------------

_LEVELS = "\tlevels = {{\n\t\t[1] = {{ levelRequirement = 0, {cost}}},\n\t\t[2] = {{ levelRequirement = 3, {cost}}},\n\t}},\n"


def _skill(sid: str, name: str, types: list[str], cost: str = "") -> str:
    kinds = ", ".join(f"[SkillType.{t}] = true" for t in types)
    return (f'skills["{sid}"] = {{\n\tname = "{name}",\n\tskillTypes = {{ {kinds}, }},\n\tcastTime = 1,\n'
            + _LEVELS.format(cost=cost) + "\tstatSets = {\n\t\t[1] = {\n\t\t\tlevels = {\n\t\t\t\t[1] = { cost = { Mana = 99, }, },\n"
            "\t\t\t},\n\t\t},\n\t},\n}\n")


def _gem(key: str, name: str, *effects: str) -> str:
    ids = f'\t\tgrantedEffectId = "{effects[0]}",\n' + "".join(
        f'\t\tadditionalGrantedEffectId{n} = "{e}",\n' for n, e in enumerate(effects[1:], 1))
    return f'\t["{key}"] = {{\n\t\tname = "{name}",\n{ids}\t}},\n'


@pytest.fixture
def fake_pob(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """PoB2-shaped data: a paid shot whose Load lists no cost, a free shot, a channelled shot, a shot with no Load,
    a Load that lists a cost, and a grenade. The shared check then reads this tree instead of the installed PoB2."""
    shot, load = ["Attack", "CrossbowSkill", "Projectile"], ["CrossbowAmmoSkill", "Attack"]
    skills = "".join([
        _skill("FreeVariant", "Paid Rounds", shot),
        _skill("PaidShot", "Paid Rounds", shot, "cost = { Mana = 12, }, "), _skill("PaidLoad", "Paid Rounds", load),
        _skill("FreeShot", "Crossbow Shot", shot, "cost = { Mana = 0, }, "), _skill("FreeLoad", "Unload", load),
        _skill("ChargeShot", "Plasma Blast", [*shot, "Channel"], "cost = { Mana = 40, }, "), _skill("ChargeLoad", "Plasma Blast", load),
        _skill("LoneShot", "Lone Bolt", shot, "cost = { Mana = 5, }, "),
        _skill("CostedShot", "Costed Bolt", shot, "cost = { Mana = 7, }, "), _skill("CostedLoad", "Costed Bolt", load, "cost = { Mana = 7, }, "),
        _skill("Grenade", "Gas Grenade", [*shot, "Grenade"], "cost = { Mana = 9, }, "),
        _skill("Comet", "Comet", ["Spell"], "cost = { Mana = 30, }, "),
    ])
    (tmp_path / "Data" / "Skills").mkdir(parents=True)
    (tmp_path / "Data" / "Skills" / "act_test.lua").write_text(skills, encoding="utf-8")
    gems = "".join([_gem("G1", "Paid Rounds", "PaidLoad", "PaidShot"), _gem("G2", "Crossbow Shot", "FreeShot", "FreeLoad"),
                    _gem("G3", "Plasma Blast", "ChargeLoad", "ChargeShot"), _gem("G4", "Lone Bolt", "LoneShot"),
                    _gem("G5", "Costed Bolt", "CostedLoad", "CostedShot"), _gem("G6", "Gas Grenade", "Grenade")])
    (tmp_path / "Data" / "Gems.lua").write_text("return {\n" + gems + "}\n", encoding="utf-8")
    data = rotation_cost.crossbow_shot_data(str(tmp_path))
    monkeypatch.setattr(rotation_cost, "crossbow_shot_data", lambda src_dir=None: data)
    return data


# ----- rules, without PoB2 ------------------------------------------------------


def test_crossbow_shots_are_read_from_pob2_data_with_their_own_and_load_costs(fake_pob: dict[str, dict[str, Any]]) -> None:
    assert set(fake_pob) == {"paid rounds", "crossbow shot", "plasma blast", "lone bolt", "costed bolt"}  # no grenade, no spell
    assert fake_pob["paid rounds"]["own_mana_cost"] and fake_pob["paid rounds"]["load_skills"] == ["PaidLoad"]
    assert not fake_pob["paid rounds"]["load_lists_cost"] and not fake_pob["paid rounds"]["channelled"]
    assert not fake_pob["crossbow shot"]["own_mana_cost"]  # Mana = 0 in its own levels, and the statSet cost is ignored
    assert fake_pob["plasma blast"]["channelled"] and fake_pob["lone bolt"]["load_skills"] == []
    assert rotation_cost.crossbow_skills(["Paid Rounds", "crossbow shot", "Comet", "Gas Grenade"]) == {"Paid Rounds", "crossbow shot"}


def test_only_the_missing_load_cost_counts_as_unknown_mana(fake_pob: dict[str, dict[str, Any]]) -> None:
    unknown = rotation_cost.crossbow_mana_unknown
    assert list(inspect.signature(unknown).parameters) == ["skill", "mana_cost"]
    assert unknown("Paid Rounds", 0) and unknown("Plasma Blast", 0.0)
    assert not unknown("Paid Rounds", 12)  # a positive reading is PoB2's measurement
    assert not unknown("Crossbow Shot", 0)  # genuinely free: its own data lists no cost
    assert not unknown("Lone Bolt", 0)  # no Load skill: PoB2 keeps the shot's own cost
    assert not unknown("Costed Bolt", 0)  # the Load lists a cost, so PoB2's reading is its own
    assert not unknown("Comet", 0) and not unknown("Gas Grenade", 0) and not unknown("", 0)
    row = {"skill": "Paid Rounds", "measured_skill": "Paid Rounds", "reload_time": 0.7, "mana_cost": 0, "life_cost": 0}
    assert ep.crossbow_cost_unmeasured(row) and not ep.crossbow_cost_unmeasured({**row, "mana_cost": 12})
    assert not ep.crossbow_cost_unmeasured({**row, "skill": "Crossbow Shot", "measured_skill": "Crossbow Shot"})
    with pytest.raises(ValueError, match="zero mana cost could not be verified"):
        ep._refuse_main({**row, "skill": "Unlisted Shot", "measured_skill": "Unlisted Shot"}, {})


@needs_pob
def test_installed_pob2_data_flags_paid_shots_and_spares_free_ones() -> None:
    unknown = rotation_cost.crossbow_mana_unknown
    for name in ("Plasma Blast", "Galvanic Rounds", "Fragmentation Rounds"):
        assert unknown(name, 0) and not unknown(name, 10), name
    for name in ("Crossbow Shot", "Requiem", "Graven Stakes", "Comet", "Elemental Weakness"):
        assert not unknown(name, 0), name
    assert rotation_cost.crossbow_shot_data()["plasma blast"]["channelled"]
    assert rotation_cost.crossbow_skills(["Plasma Blast", "Galvanic Rounds", "Crossbow Shot", "Comet", "Elemental Weakness"]) == {
        "Plasma Blast", "Galvanic Rounds", "Crossbow Shot"}


def _row(**kw: Any) -> dict[str, Any]:
    base = {"role": "main", "skill": "Plasma Blast", "measured_skill": "Plasma Blast", "stat_set_label": "Projectile",
            "current": True, "channelled": True, "mana_cost": 0, "life_cost": 0, "es_cost": 0, "reload_time": 0.45,
            "time_hitting": 1, "action_time": 1.85, "uses_per_second": 0.54, "cast_rate": 0.65}
    base.update(kw)
    return base


def test_a_charged_crossbow_shot_is_refused_for_what_is_actually_unmeasured(fake_pob: dict[str, dict[str, Any]]) -> None:
    zero = {"offense": {"mana_cost_while_channelling": 0, "life_cost_while_channelling": 0}}
    with pytest.raises(ValueError) as refused:
        ep._refuse_main(_row(), zero)
    said = str(refused.value)
    assert "channelled" in said and "charge each shot" in said and "Load skill" in said
    assert "paying per second" not in said  # Plasma Blast pays nothing per second in PoB2
    # A channel that does pay per second (Bonestorm, Blade Vortex) keeps the per-second reason and no crossbow reason.
    with pytest.raises(ValueError) as per_second:
        ep._refuse_main(_row(reload_time=None, skill="Bonestorm", measured_skill="Bonestorm"), {"offense": {"mana_cost_while_channelling": 134}})
    assert "paying per second" in str(per_second.value) and "Load skill" not in str(per_second.value)


def test_extraction_is_bounded_per_landed_hit_never_per_press() -> None:
    # Shadow Assault with a Cinquedea in each hand, as the Bonestorm guide's endgame build measures: 3.85 per hit.
    per_hit = impale.extraction_per_landed_hit([3.85, 3.85])
    assert per_hit == {"expected_by_hand": [3.85, 3.85], "fewest": 3, "most": 4}
    assert impale.landed_hits_to_extract(31, per_hit) == {"fewest": 8, "most": 11}
    mixed = impale.extraction_per_landed_hit([2.4, 1.0])
    assert (mixed["fewest"], mixed["most"]) == (1, 3)
    assert impale.landed_hits_to_extract(20, mixed) == {"fewest": 7, "most": 20}
    assert impale.landed_hits_to_extract(0, mixed) == {"fewest": 0, "most": 0}
    assert impale.extraction_per_landed_hit([2.0])["fewest"] == impale.extraction_per_landed_hit([2.0])["most"] == 2
    # No per-press or per-use counts, and no parameter that caps the Impales by an assumed number of presses.
    for gone in ("extraction_per_use", "uses_to_extract"):
        assert not hasattr(impale, gone)
    assert "extracting_uses" not in inspect.signature(impale.estimate_impale_combo).parameters


# ----- the rotation estimator on a stand-in client ------------------------------


class _Client:
    """Just enough of the PoB2 worker for estimate_rotation_cost: one group per skill, each with fixed offence numbers."""

    def __init__(self, skills: dict[str, dict[str, float]], regen: float, pool: float) -> None:
        self.skills, self.regen, self.pool = skills, regen, pool
        self.groups = [{"index": n, "enabled": True, "gems": [{"name": name, "enabled": True}]} for n, name in enumerate(skills, 1)]

    def call(self, method: str, **kw: Any) -> dict[str, Any]:
        if method == "clone_build":
            return {"build_id": "work"}
        if method == "delete_session":
            return {}
        if method == "get_stats":
            return {"stats": {"skills": self.groups, "defense": {"mana_regen": self.regen, "mana_unreserved": self.pool}}}
        if method == "set_skill_group":
            name = self.groups[kw["group_index"] - 1]["gems"][0]["name"]
            return {"stats": {"offense": {"main_skill_name": name, **self.skills[name]}, "defense": {}}}
        raise AssertionError(method)


@pytest.fixture
def no_finishers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rotation_cost, "_finishers", lambda skills: {})


def test_rotation_with_unmeasured_costs_and_charge_claims_only_bounds(fake_pob: Any, no_finishers: None) -> None:
    client = _Client({"Curse": {"mana_cost": 30, "cast_rate": 2, "speed": 2},
                      "Paid Rounds": {"mana_cost": 0, "cast_rate": 2, "speed": 1.6},
                      "Plasma Blast": {"mana_cost": 0, "cast_rate": 0.65, "speed": 0.5}}, regen=20, pool=300)
    steps = [{"skill": "Curse", "uses": 1}, {"skill": "Paid Rounds", "uses": 2}, {"skill": "Plasma Blast", "uses": 5}]
    out = rotation_cost.estimate_rotation_cost(client, "b", steps, cycle_seconds=12)
    curse, paid, blast = out["steps"]
    assert paid["seconds"] == pytest.approx(2 / 1.6, abs=0.01) and paid["reload_s_per_use"] > 0 and "Load skill" in paid["cost_unverified"]
    assert blast["release_time"] == "unknown" and blast["seconds_basis"] == "unverified" and "charge" in blast["note"]
    assert "cost_unverified" not in curse and "seconds_basis" not in curse
    assert out["costs_unverified"] == ["Paid Rounds", "Plasma Blast"]
    assert out["limited_by"] is None and "limits_s" in out and out["limits_s"]["using the skills"]["basis"] == "unverified"
    assert "mana_per_round" in out["lower_bounds"] and "shortest_round_s" in out["unverified"]
    assert out["burst_from_full_mana"] == {"one_round_paid": None, "unknown_because": out["burst_from_full_mana"]["unknown_because"]}
    pace = out["at_your_pace"]
    assert pace["mana_left_over"] is None and "too_fast" not in pace and "pace_unverified" in pace
    assert "sustainable" in pace["mana_unverified"] and "lower bound" in pace["mana_unverified"]
    assert "mana positive" in out["warning"] and "Average the damage" not in out["note"]
    # A shortfall is still a fact, as a lower bound.
    short = rotation_cost.estimate_rotation_cost(_Client({"Curse": {"mana_cost": 300, "cast_rate": 2, "speed": 2},
                                                          "Paid Rounds": {"mana_cost": 0, "cast_rate": 2, "speed": 1.6}}, 1, 500),
                                                 "b", [{"skill": "Curse"}, {"skill": "Paid Rounds", "uses": 3}], cycle_seconds=10)
    assert short["at_your_pace"]["mana_short_per_round_at_least"] == pytest.approx(290)
    assert short["limited_by"] is None and "runs_out_at" not in short["at_your_pace"]
    assert "mana_short_per_round" not in short["at_your_pace"] and "full_rounds_before_empty" not in short["at_your_pace"]


def test_rotation_with_a_free_crossbow_shot_counts_its_reload_and_claims_its_numbers(fake_pob: Any, no_finishers: None) -> None:
    client = _Client({"Crossbow Shot": {"mana_cost": 0, "cast_rate": 2.34, "speed": 2.1},
                      "Curse": {"mana_cost": 30, "cast_rate": 2, "speed": 2}}, regen=20, pool=300)
    out = rotation_cost.estimate_rotation_cost(client, "b", [{"skill": "Crossbow Shot", "uses": 5}, {"skill": "Curse"}], cycle_seconds=12)
    shot = out["steps"][0]
    assert shot["seconds"] == pytest.approx(5 / 2.1, abs=0.01) and shot["reload_s_per_use"] == pytest.approx(1 / 2.1 - 1 / 2.34, abs=0.01)
    assert "cost_unverified" not in shot and "costs_unverified" not in out
    assert out["limited_by"] == "using the skills" and not {"lower_bounds", "unverified", "limits_s"} & set(out)
    assert out["burst_from_full_mana"]["one_round_paid"] is True and "lowest_mana" in out["burst_from_full_mana"]
    assert out["at_your_pace"]["mana_left_over"] == pytest.approx(12 * 20 - 30)
    assert out["note"].endswith("Average the damage of a round over this time.")


def test_rotation_notes_are_kept_not_overwritten(fake_pob: Any, no_finishers: None) -> None:
    client = _Client({"Paid Rounds": {"mana_cost": 0, "cast_rate": 2, "speed": 0.5, "cooldown": 2, "charged_in_stages": {"stages": 3}}},
                     regen=20, pool=300)
    out = rotation_cost.estimate_rotation_cost(client, "b", [{"skill": "Paid Rounds", "uses": 2}], cycle_seconds=1)
    step = out["steps"][0]
    assert "cooldown" in step["note"] and "Charged in stages" in step["note"] and step["seconds_basis"] == "lower_bound"
    assert "reload_s_per_use" not in step
    assert "costs_unverified" in out["note"] and "at least shortest_round_s" in out["note"]
    # The cooldowns (measured) are the largest limit and the time of the shots is a lower bound, so the bottleneck is unknown.
    assert out["limits_s"]["cooldowns"]["basis"] == "measured" and out["limited_by"] is None
    assert out["at_your_pace"]["too_fast"]  # 1 s is faster than the measured cooldowns allow
    slower = rotation_cost.estimate_rotation_cost(client, "b", [{"skill": "Paid Rounds", "uses": 2}], cycle_seconds=5)
    assert "pace_unverified" in slower["at_your_pace"]


def test_forecast_summaries_with_unmeasured_costs_are_marked_best_case() -> None:
    summary = {"outcome": "kill", "elapsed_seconds": 40.0, "damage": 1e6, "dps": 25000.0, "main_uses": 80.0,
               "mana_wait_seconds": 0.0, "mana_wait_probability": 0.0, "mana_flask_uses": 0.0, "end_mana": 485.0}
    marked = _best_case_mana(summary, ["Paid Rounds"])
    assert marked["end_mana"] is None and summary["end_mana"] == 485.0  # the input is left alone
    basis = marked["mana_basis"]
    assert "outcome" in basis["assumes_free_shots"]
    assert basis["status"] == "best_case_mana" and basis["costs_unverified"] == ["Paid Rounds"] and basis["withheld"] == ["end_mana"]
    assert {"mana_wait_seconds", "mana_wait_probability", "mana_flask_uses", "elapsed_seconds"} <= set(basis["lower_bounds"])
    assert basis["upper_bounds"] == ["damage", "dps", "main_uses"]
    assert "elapsed_seconds" not in _best_case_mana({**summary, "outcome": "timeout"}, ["X"])["mana_basis"]["lower_bounds"]


# ----- real PoB2 ----------------------------------------------------------------


@pytest.fixture(scope="module")
def pob() -> Iterator[Any]:
    if not POB_INSTALLED:
        pytest.skip("PoB2 is not installed (vendor/pob2)")
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        yield client


@pytest.fixture
def plasma(pob: Any) -> Iterator[str]:
    bid = pob.call("import_build", code_or_xml=_code(PLASMA, 1))["build_id"]
    yield bid
    pob.call("delete_session", build_id=bid)


def test_live_plasma_round_counts_the_reload_and_the_mana_of_each_shot(pob: Any, plasma: str) -> None:
    stats = pob.call("get_stats", build_id=plasma)["stats"]
    off = stats["offense"]
    assert off["main_skill_name"] == "Plasma Blast" and off["mana_cost"] == 204  # since PoB2 0.28.1; older versions read 0
    assert off["speed"] < off["cast_rate"]  # PoB2's speed adds the reload, its cast rate does not
    steps = [{"skill": "Elemental Weakness", "uses": 1}, {"skill": "Galvanic Rounds", "uses": 2}, {"skill": "Plasma Blast", "uses": 5}]
    out = rotation_cost.estimate_rotation_cost(pob, plasma, steps, cycle_seconds=12)
    curse, galvanic, blast = out["steps"]
    # The guide's 7.66 s for five shots was 5 / cast rate; PoB2's speed with the reload is slower, and the charge is unverified.
    assert blast["seconds"] == pytest.approx(5 / off["speed"], abs=0.02)
    assert blast["seconds"] > 5 / off["cast_rate"] + 1
    assert blast["reload_s_per_use"] > 0 and "reload_s_per_use" not in curse
    assert blast["release_time"] == "unknown" and blast["seconds_basis"] == "unverified"
    assert curse["mana_per_use"] > 0 and "cost_unverified" not in curse
    assert blast["mana_per_use"] == 204 and galvanic["mana_per_use"] > 0
    assert "costs_unverified" not in out and not {"cost_unverified"} & (set(blast) | set(galvanic))
    assert out["mana_per_round"] == pytest.approx(sum(s["mana_per_use"] * s["uses"] for s in out["steps"]), abs=1)
    # The mana is measured, but how long a charged shot takes is not, so no burst or limit is claimed.
    assert out["limited_by"] is None and out["burst_from_full_mana"]["one_round_paid"] is None
    assert "not verified" in out["burst_from_full_mana"]["unknown_because"] and "lowest_mana" not in out["burst_from_full_mana"]
    assert out["at_your_pace"]["mana_short_per_round"] == pytest.approx(out["mana_per_round"] - 12 * out["mana_regen_per_s"], abs=1)
    assert "not confirmed possible" in out["at_your_pace"]["pace_unverified"]
    after = pob.call("get_stats", build_id=plasma)["stats"]["offense"]
    assert (after["main_skill_name"], after["combined_dps"]) == (off["main_skill_name"], off["combined_dps"])


def test_live_crossbow_shot_is_timed_with_its_reload_and_stays_free(pob: Any, plasma: str) -> None:
    out = rotation_cost.estimate_rotation_cost(pob, plasma, [{"skill": "Crossbow Shot", "uses": 5}], cycle_seconds=12)
    shot = out["steps"][0]
    assert shot["reload_s_per_use"] > 0 and shot["mana_per_use"] == 0
    assert "cost_unverified" not in shot and "costs_unverified" not in out and out["limited_by"] == "using the skills"
    assert out["burst_from_full_mana"]["one_round_paid"] is True and out["at_your_pace"]["mana_left_over"] > 0


def test_live_plasma_is_refused_by_the_simulator_for_its_charge_only(pob: Any, plasma: str) -> None:
    with pytest.raises(ValueError) as refused:
        ep.measure_profile(pob, plasma, enemy="Pinnacle")
    said = str(refused.value)
    assert said.startswith("Plasma Blast cannot be profiled as one timed use per press")
    assert "charge each shot" in said and "Load skill" not in said and "paying per second" not in said


def test_live_fragmentation_rounds_pay_the_mana_pob2_measures(pob: Any) -> None:
    from poe2_mcp.profiles import build_progression_config

    bid = pob.call("create_build", class_name="Mercenary", level=1, name="integrity-crossbow")["build_id"]
    try:
        config_ = build_progression_config("act1_early", enemy_is_boss="Boss")
        pob.call("set_config", build_id=bid, config={**config_, **{k: False for k in config_ if k.startswith("quest")}})
        pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: NORMAL\nMakeshift Crossbow\nItem Level: 1\nImplicits: 0")
        pob.call("set_skill_group", build_id=bid, gems=[{"name": "Fragmentation Rounds", "level": 1}], set_as_main=True)
        out = forecast(pob, bid, {"kind": "boss", "target_life": 300, "seconds": 60, "active_seconds": 4, "period_seconds": 4}, trials=1)
    finally:
        pob.call("delete_session", build_id=bid)
    # Before 0.28 PoB2 read 0 mana for every crossbow shot, and the forecast was only a best case.
    assert out["profile"]["mana_cost"] > 0
    assert "costs_unverified" not in out and "costs_unverified" not in out["measured"]
    assert not any("Load skill" in w for w in out["warnings"])
    assert out["prediction"]["end_mana"] is not None


def _group(client: Any, build_id: str, name: str) -> int:
    return next(g["index"] for g in client.call("get_stats", build_id=build_id)["stats"]["skills"] if g["gems"][0]["name"] == name)


def test_live_bonestorm_spell_impales_get_hit_counts_and_no_damage(pob: Any) -> None:
    bid = pob.call("import_build", code_or_xml=_code(BONESTORM, 0))["build_id"]
    try:
        out = impale.estimate_impale_combo(pob, bid, _group(pob, bid, "Bonestorm"), _group(pob, bid, "Shadow Assault"))
    finally:
        pob.call("delete_session", build_id=bid)
    assert out["status"] == "no_supported_estimate" and "is a Spell" in out["numbers_withheld"]
    assert out["cases"] is None and out["guide_numbers"] is None and out["stored_per_impale"] is None
    assert out["total_without_impales"] is None and "PhysicalStoredHitAvg" in out["interface_needed"]
    assert [s["weapon_set"] for s in out["weapon_sets"]] == [1, 2]
    # The guide budgets 119% increased Impale Magnitude (197.1% stored per spike); PoB2's active lines give much less.
    assert out["increased_impale_magnitude"] < 119
    rule = out["storage_rule"]
    assert rule["share_of_impaling_hit"] == pytest.approx(0.3 * (1 + out["increased_impale_magnitude"] / 100) * 3, rel=1e-3)
    assert rule["share_of_impaling_hit"] < 1.971
    # Counted per landed hit. A press of Shadow Assault is three Strikes, the first and third with both hands, so no press count.
    per_hit = out["extraction_per_landed_hit"]
    assert out["landed_hits_to_empty_stack"]["fewest"] == impale.landed_hits_to_extract(out["max_impales"], per_hit)["fewest"]
    assert out["landed_hits_to_empty_stack"]["most"] == impale.landed_hits_to_extract(out["max_impales"], per_hit)["most"]
    use = out["pob2_use"]
    assert "taking turns" in use["is"] and "not one press" in use["is"]
    assert "First and third Attack Hit separately with both weapons" in use["press_not_modelled"]
    assert not {"extraction_per_use", "uses_to_empty_stack"} & set(out)
    assert "landed hits" in out["use_in_guide"] and "uses_to_empty_stack" not in out["use_in_guide"]


def test_live_dagger_combo_keeps_its_numbers_in_pob2_units(pob: Any) -> None:
    bid = pob.call("import_build", code_or_xml=_code(DAGGER, 2))["build_id"]
    try:
        knives, strike = _group(pob, bid, "Ethereal Knives"), _group(pob, bid, "Viper Strike")
        plain = impale.estimate_impale_combo(pob, bid, knives, strike, compare_versions=False)
        with pytest.raises(TypeError):
            impale.estimate_impale_combo(pob, bid, knives, strike, compare_versions=False, extracting_uses=2)  # type: ignore[call-arg]
    finally:
        pob.call("delete_session", build_id=bid)
    cases, guide = plain["cases"], plain["guide_numbers"]
    assert plain["status"] == "estimate_not_confirmed_in_game"
    assert set(cases) == {"one_use", "half_the_stack", "whole_stack"}
    assert not any("extracting_uses_needed" in case for case in cases.values())
    assert guide["total_damage"] == [cases["one_use"]["total"], cases["whole_stack"]["total_if_impaling_hits_can_crit"]]
    assert guide["top_end_needs"] == f"{plain['max_impales']} Impales already on the target"
    assert "not one press" in guide["units"] and "not modelled" in guide["top_end_note"]
    hits = guide["top_end_landed_hits"]
    assert hits == impale.landed_hits_to_extract(plain["max_impales"], plain["extraction_per_landed_hit"])
    assert hits["fewest"] == math.ceil(plain["max_impales"] / plain["extraction_per_landed_hit"]["most"] - 1e-9) > 1
    assert "not one press" in plain["use_in_guide"] and any("not one press" in a for a in plain["assumptions"])
    assert not any("Two uses" in a or "extracting_uses" in a for a in plain["assumptions"])
