"""Incinerate-style fuel-limited channel: finite fuel, ramp, breaks and a lingering Ignite, with no double counting."""

from __future__ import annotations

import json

import pytest

from poe2_mcp import encounter_profile as ep
from poe2_mcp import encounter_runner as run
from poe2_mcp.encounter import TIME_FIELDS, simulate

PULSE = 0.25


def channel(**kw):
    base = dict(fuel_seconds=2.0, max_fuel_seconds=5.0, min_fuel_seconds=1.0, min_channel_seconds=0.6,
                fuel_per_mana=0.002, ramp=[{"seconds": 0.0, "hit": 10.0, "dot_dps": 100.0},
                                           {"seconds": 1.0, "hit": 20.0, "dot_dps": 200.0}])
    base.update(kw)
    return base


def profile(**kw):
    base = dict(skill="Incinerate", hit=10.0, action_seconds=PULSE, mana_cost=0.0, life_cost=0.0, mana=1000.0,
                life=1000.0, energy_shield=0.0, mana_regen=0.0, life_regen=0.0, mana_leech=0.0, life_leech=0.0,
                phys_max_hit=1000.0, block_chance=0.0, dot_dps=100.0, dot_seconds=4.0, channel=channel())
    base.update(kw)
    return base


def scenario(**kw):
    base = dict(kind="boss", seconds=30.0, target_life=1e12, packs=1, kills_per_pack=1, travel_seconds=0.0,
                active_seconds=0.0, period_seconds=0.0, incoming_hit=0.0, incoming_interval=1.0, dodge_chance=0.0,
                dodge_seconds=0.0, use_flasks=False, use_curse=False, life_threshold=0.5, mana_threshold=0.5)
    base.update(kw)
    return base


def test_finite_fuel_then_lingering_ignite_is_counted_once():
    r = simulate(profile(), scenario(), trace_limit=100)
    # 2 s of fuel is 8 pulses: 4 at the 0 s step, 4 at the 1 s step.
    assert r["main_uses"] == 8 and r["channel_starts"] == 1
    assert r["fuel_spent_seconds"] == pytest.approx(2.0) and r["end_fuel_seconds"] == pytest.approx(0.0)
    assert r["hit_damage"] == pytest.approx(4 * 10 + 4 * 20)
    # The Ignite starts when the first pulse lands (0.25 s), runs at the lower step until the first higher-step pulse
    # lands (1.25 s), then at the higher step until 4 s after the last pulse lands (2 s): finite, after the channel stops.
    assert r["dot_damage"] == pytest.approx(100 * (1.25 - 0.25) + 200 * (6.0 - 1.25), rel=1e-6)
    assert r["damage"] == pytest.approx(r["hit_damage"] + r["dot_damage"])
    assert r["dot_applications"] == 8  # refreshed, never stacked
    assert r["stall_reason"] == "fuel" and r["fuel_wait_seconds"] == pytest.approx(28.0)
    assert sum(r[f] for f in TIME_FIELDS) == pytest.approx(r["elapsed_seconds"])


def test_too_little_fuel_never_starts_and_override_is_used():
    r = simulate(profile(), scenario(start_fuel_seconds=0.9))
    assert r["main_uses"] == 0 and r["damage"] == 0 and r["start_fuel_seconds"] == pytest.approx(0.9)
    assert simulate(profile(), scenario(start_fuel_seconds=99))["start_fuel_seconds"] == pytest.approx(5.0)


def test_window_break_restarts_ramp_and_needs_start_fuel():
    # 1.5 s windows every 3 s: a 1 s commit fits, the ramp's second step is reached once per window.
    r = simulate(profile(channel=channel(fuel_seconds=5.0)), scenario(active_seconds=1.5, period_seconds=3.0), trace_limit=200)
    assert r["channel_starts"] >= 2
    starts = [e["t"] for e in r["trace"] if e["event"] == "channel_start"]
    assert all(abs((t / 3.0) - round(t / 3.0)) < 1e-6 for t in starts)
    pulses = [e for e in r["trace"] if e["event"] == "main"]
    for e in pulses:  # the step comes from when the pulse started within its own channel
        began = e["t"] - PULSE - max(s for s in starts if s <= e["t"] - PULSE + 1e-9)
        assert e["damage"] == pytest.approx(20.0 if began >= 1.0 - 1e-9 else 10.0)
    assert {e["damage"] for e in pulses} == {10.0, 20.0}
    # Fuel left below the start threshold is stranded.
    assert r["end_fuel_seconds"] < 1.0


def test_min_channel_must_fit_before_a_planned_dodge():
    # Channel commit is ceil(0.6 / 0.25) pulses = 0.75 s; a window of 0.5 s can never hold it.
    r = simulate(profile(), scenario(active_seconds=0.5, period_seconds=2.0))
    assert r["main_uses"] == 0 and r["stall_reason"] in ("window", None)


def test_curse_mana_buys_fuel_but_not_while_channelling():
    curse = dict(action_seconds=0.5, delay=0.0, seconds=3.0, mana_cost=250.0, life_cost=0.0, hit=10.0, dot_dps=100.0)
    ramp = [{"seconds": 0.0, "hit": 10.0, "dot_dps": 100.0, "curse_hit": 15.0, "curse_dot_dps": 150.0}]
    p = profile(curse=curse, channel=channel(fuel_seconds=0.0, ramp=ramp), mana_regen=100.0)
    r = simulate(p, scenario(use_curse=True, seconds=20.0))
    assert r["curse_casts"] >= 2
    assert r["fuel_gained_seconds"] + r["fuel_wasted_seconds"] == pytest.approx(r["curse_casts"] * 250 * 0.002)
    assert r["fuel_spent_seconds"] == pytest.approx(r["fuel_gained_seconds"] - r["end_fuel_seconds"])
    assert r["main_uses"] > 0


def test_runner_validation_rejects_inconsistent_channels():
    good = profile()
    run.Profile.model_validate(good)
    for bad in (dict(skill="Arc"), dict(hit=11.0), dict(cooldown=1.0),
                dict(channel=channel(fuel_seconds=6.0)), dict(channel=channel(ramp=[{"seconds": 1.0, "hit": 10.0, "dot_dps": 100.0}]))):
        with pytest.raises(ValueError):
            run.Profile.model_validate({**good, **bad})
    curse = dict(action_seconds=0.5, delay=0.0, seconds=3.0, mana_cost=250.0, life_cost=0.0, hit=10.0, dot_dps=100.0)
    with pytest.raises(ValueError, match="cursed"):
        run.Profile.model_validate({**good, "curse": curse})
    assert run.scenario_inputs({"kind": "boss", "target_life": 1e6})["start_fuel_seconds"] is None
    with pytest.raises(ValueError):
        run.scenario_inputs({"kind": "boss", "target_life": 1e6, "start_fuel_seconds": -1.0})


def _row(**kw):
    base = dict(role="main", skill="Incinerate", stat_set_label="Incinerate", stat_set_index=1, action_time=PULSE,
                channelled=True, shows_average=True, hit_dps=0, dot_dps=1100.0, ignite_dps=1000.0, burning_dps=100.0,
                ignite_duration=7.6, impale_dps=0, time_hitting=1, charges={}, mana_cost=0,
                channel_fuel=dict(gain_ms_per_mana=2, max_ms=5000, min_ms=1000, min_channel_ms=600, stage_ms=250,
                                  max_stages=1, consumes_infusion=True, level=24))
    base.update(kw)
    return base


def test_incinerate_parts_split_burning_and_ignite_without_overlap():
    warnings = []
    ground = _row(stat_set_label="Ignited Ground", stat_set_index=2, dot_dps=9e4, ignite_dps=9e4, burning_dps=0)
    part = ep._incinerate_parts([_row(), ground], warnings)
    assert part["hit"] == pytest.approx(100.0 * PULSE) and part["dot_dps"] == 1000.0 and part["dot_seconds"] == 7.6
    assert any("Ignited Ground" in w and "Fire Infusion" in w for w in warnings)
    with pytest.raises(ValueError, match="not its Ignite"):
        ep._incinerate_parts([_row(dot_dps=1500.0)], [])
    with pytest.raises(ValueError, match="no duration"):
        ep._incinerate_parts([_row(ignite_duration=None)], [])
    with pytest.raises(ValueError, match="fuel stat"):
        ep._incinerate_parts([_row(channel_fuel={"gain_ms_per_mana": 2})], [])
    # Channelling and average-damage display are accepted only with fuel data.
    ep._refuse_main(_row(), {"offense": {}})
    with pytest.raises(ValueError, match="channelled"):
        ep._refuse_main(_row(channel_fuel=None), {"offense": {}})


# ----- Compounding Ignite -------------------------------------------------------------------------------------------

ONE_STEP = [{"seconds": 0.0, "hit": 10.0, "dot_dps": 100.0}]


def compounding(interval=0.075, **kw):
    return profile(channel=channel(ramp=ONE_STEP, compounding_ignite={"interval_seconds": interval}, **kw))


def _counts(r):
    return [(e["t"], e["count"]) for e in r["trace"] if e["event"] == "compound_ignite"]


def test_fixture_without_compounding_metadata_is_unchanged():
    plain = simulate(profile(), scenario(), trace_limit=100)
    assert "compounding_ignite" not in plain and not any(e["event"] == "compound_ignite" for e in plain["trace"])
    assert not any("Compounding Ignite" in a for a in plain["assumptions"])
    assert plain["dot_damage"] == pytest.approx(100 * (1.25 - 0.25) + 200 * (6.0 - 1.25), rel=1e-6)


def test_compounding_counts_every_interval_of_one_use_and_lingers_once():
    r = simulate(compounding(), scenario(), trace_limit=200)
    counts = [c for _, c in _counts(r)]
    assert counts == list(range(1, 27))
    expected = sum(range(1, 26)) * 100 * 0.075 + 26 * 100 * 4
    assert r["dot_damage"] == pytest.approx(expected, rel=1e-9)
    assert r["hit_damage"] == pytest.approx(8 * 10)  # the skill's own burning is never compounded
    assert r["compounding_ignite"] == {"interval_seconds": 0.075, "applications": 26, "max_count": 26}
    assert r["dot_applications"] == 26 and any("Compounding Ignite" in a for a in r["assumptions"])
    assert r["damage"] == pytest.approx(r["hit_damage"] + r["dot_damage"])


def test_short_fire_shorter_than_the_interval_applies_nothing_until_it_is_reached():
    r = simulate(compounding(interval=0.3, fuel_seconds=1.0), scenario(), trace_limit=100)
    assert _counts(r) == [(0.3, 1), (0.6, 2), (0.9, 3)]  # nothing at 0.25 s: the first Ignite lands at 0.3 s
    expected = 100 * 0.3 + 200 * 0.3 + 300 * 4
    assert r["dot_damage"] == pytest.approx(expected, rel=1e-9)


def test_restart_resets_count_and_only_the_strongest_running_ignite_burns():
    p = compounding(fuel_seconds=5.0)
    r = simulate(p, scenario(seconds=6.0, active_seconds=1.5, period_seconds=3.0), trace_limit=200)
    assert r["channel_starts"] == 2
    counts = _counts(r)
    assert [c for _, c in counts] == list(range(1, 21)) * 2
    # The first use's 20x Ignite outburns every weaker application of the second use.
    expected = 0.075 * 100 * sum(range(1, 20)) + 2000 * (6.0 - 1.5)
    assert r["dot_damage"] == pytest.approx(expected, rel=1e-9)
    assert r["compounding_ignite"]["max_count"] == 20 and r["compounding_ignite"]["applications"] == 40


def test_each_use_is_capped_by_its_own_length_and_an_equal_later_ignite_extends_it():
    r = simulate(compounding(fuel_seconds=3.0), scenario(seconds=8.0, active_seconds=1.0, period_seconds=3.0), trace_limit=200)
    assert r["channel_starts"] == 3 and [c for _, c in _counts(r)] == list(range(1, 14)) * 3
    assert r["dot_damage"] == pytest.approx(0.075 * 100 * sum(range(1, 13)) + 1300 * (8 - 0.975))


def test_lingering_compounded_ignite_kills_and_expires():
    p = compounding(fuel_seconds=1.0)
    ended = simulate(p, scenario(seconds=10.0))
    assert ended["dot_damage"] == pytest.approx(0.075 * 100 * sum(range(1, 13)) + 1300 * 4, rel=1e-9)
    life = 40 + 0.075 * 100 * sum(range(1, 13)) + 1300 * (3 - 0.975)  # four hits, the ramp-up, then the lingering 13x to 3 s
    killed = simulate(p, scenario(seconds=10.0, target_life=life))
    assert killed["outcome"] == "kill" and killed["first_kill_seconds"] == pytest.approx(3.0, rel=1e-6)


def test_kill_mid_channel_clears_ignites_and_next_pack_starts_fresh():
    p = compounding(fuel_seconds=5.0)
    life = 30 + 0.075 * 100 * sum(range(1, 11)) + 1100 * 0.025  # dies 0.1 s after the third pulse, mid fourth pulse
    r = simulate(p, scenario(kind="rare", seconds=20.0, target_life=life, packs=2, travel_seconds=1.0), trace_limit=300)
    assert r["packs_killed"] == 2 and r["cancelled_uses"] >= 1
    kills = [e["t"] for e in r["trace"] if e["event"] == "kill"]
    assert kills[0] == pytest.approx(0.85, rel=1e-6)
    after = [c for t, c in _counts(r) if t > kills[0]]
    assert after[:3] == [1, 2, 3]  # fresh count; the dead pack's 11x Ignite does not carry over
    assert kills[1] - kills[0] == pytest.approx(1.0 + 0.85, rel=1e-6)  # same fight again after 1 s of travel
    assert r["damage"] == pytest.approx(2 * life)


def test_compounding_uses_the_cursed_ignite_while_cursed():
    curse = dict(action_seconds=0.5, delay=0.0, seconds=30.0, mana_cost=0.0, life_cost=0.0, hit=10.0, dot_dps=100.0)
    ramp = [{"seconds": 0.0, "hit": 10.0, "dot_dps": 100.0, "curse_hit": 10.0, "curse_dot_dps": 150.0}]
    p = profile(curse=curse, channel=channel(ramp=ramp, fuel_seconds=1.0, compounding_ignite={"interval_seconds": 0.075}))
    r = simulate(p, scenario(use_curse=True, seconds=10.0))
    # Cursed from 0.5 s: pulses complete at 0.75, 1.0, 1.25, 1.5 (counts 3, 6, 10, 13); the last lasts until 5.475 s.
    assert r["dot_damage"] == pytest.approx(0.075 * 150 * sum(range(1, 13)) + 1950 * 4, rel=1e-9)


def test_runner_accepts_compounding_and_rejects_bad_intervals():
    run.Profile.model_validate(compounding())
    for bad in (0.0, 0.001, 11.0, "0.075"):
        with pytest.raises(ValueError):
            run.Profile.model_validate(compounding(interval=bad))
    with pytest.raises(ValueError):
        run.Profile.model_validate(profile(channel=channel(compounding_ignite={"interval_seconds": 0.075, "cap": 5})))


def _evidence_files(tmp_path, *, csd=True, stat=True, read_by_pob=False, keyword=True):
    pob = tmp_path / "pob"
    (pob / "Data" / "Skills").mkdir(parents=True)
    (pob / "Modules").mkdir()
    stats = '"active_skill_compounding_ignites",' if stat else ""
    (pob / "Data" / "Skills" / "act_int.lua").write_text(
        'skills["IncineratePlayer"] = {\n statSets = { [1] = { label = "Incinerate", stats = { "x", ' + stats + ' } },\n'
        ' [2] = { label = "Ignited Ground", stats = { "active_skill_compounding_ignites" } } } }\nskills["Other"] = {}\n',
        encoding="utf-8")
    (pob / "Data" / "SkillStatMap.lua").write_text("return {}", encoding="utf-8")
    (pob / "Modules" / "CalcOffence.lua").write_text("-- active_skill_compounding_ignites" if read_by_pob else "--",
                                                     encoding="utf-8")
    mine = tmp_path / "datamine"
    folder = mine.joinpath(*ep._INCINERATE_CSD[:-1])
    folder.mkdir(parents=True)
    text = ('description\n\t1 active_skill_compounding_ignites\n'
            'description\n\t2 spell_minimum_base_fire_damage spell_maximum_base_fire_damage\n\t1\n\t\t# # '
            '"[Ignite|Ignites] as though dealing {0} to {1} [Fire] damage, every 0.075 seconds"\n')
    (folder / "statset_0.csd").write_bytes(b"\xff\xfe" + (text if csd else "nothing").encode("utf-16-le"))
    kw = tmp_path / "kw.json"
    definition = ("When [Ignite|Igniting] a target which has already been [Ignite|Ignited] by the same use of this Skill, "
                  "the existing [Ignite] is removed to boost the new [Ignite], multiplying its [BuffMagnitude|Magnitude] "
                  "by the total number of [Ignite|Ignites] compounded this way.") if keyword else ""
    kw.write_text(json.dumps({"keywords": {"CompoundIgnite": {"definition": definition}}}), encoding="utf-8")
    return dict(pob_src=pob, datamine_dir=mine, keywords=kw)


def test_compounding_evidence_needs_every_source(tmp_path):
    row, offense = {"stat_set_index": 1}, {"main_skill_stat_set_index": 1, "ignite_chance_on_hit": 100}
    warnings = []
    got = ep._compounding_evidence(row, offense, warnings, **_evidence_files(tmp_path / "ok"))
    assert got["interval_seconds"] == 0.075 and len(got["sources"]) == 4 and warnings == []
    cases = [
        (dict(csd=False), offense, "stat descriptions"),
        (dict(stat=False), offense, "PoB2's Incinerate stat set"),
        (dict(read_by_pob=True), offense, "already count it"),
        (dict(keyword=False), offense, "Compounding Ignite definition"),
        ({}, {**offense, "ignite_chance_on_hit": 80}, "100% Ignite chance"),
        ({}, {**offense, "main_skill_stat_set_index": 2}, "100% Ignite chance"),
    ]
    for i, (files, off, why) in enumerate(cases):
        warnings = []
        assert ep._compounding_evidence(row, off, warnings, **_evidence_files(tmp_path / str(i), **files)) is None
        assert len(warnings) == 1 and why in warnings[0] and "not modelled" in warnings[0]


def test_compounding_evidence_from_the_real_sources():
    from poe2_mcp import config
    if not config.DATAMINE_DIR.joinpath(*ep._INCINERATE_CSD).is_file():
        pytest.skip("no extracted game data")
    warnings = []
    got = ep._compounding_evidence({"stat_set_index": 1}, {"main_skill_stat_set_index": 1, "ignite_chance_on_hit": 100},
                                   warnings)
    assert got and got["interval_seconds"] == 0.075 and warnings == []


def test_ignite_breaks_phase_before_first_pulse_and_restarts_at_one():
    p = compounding(interval=0.1)
    r = simulate(p, scenario(target_life=10, phases=[dict(life=5, pause_after=1), dict(life=5, pause_after=0)]),
                 trace_limit=40)
    assert r["elapsed_seconds"] == pytest.approx(1.3)
    assert r["cancelled_uses"] == 2 and r["hit_damage"] == 0
    assert r["fuel_spent_seconds"] == pytest.approx(2 * PULSE)
    assert _counts(r) == [(0.1, 1), (1.25, 1)]


def test_curse_arrival_and_expiry_affect_a_lingering_ignite():
    curse = dict(action_seconds=0.5, delay=1.5, seconds=1.0, mana_cost=1000, life_cost=0, hit=10, dot_dps=200)
    ramp = [dict(seconds=0, hit=10, dot_dps=100, curse_hit=10, curse_dot_dps=200)]
    p = profile(curse=curse, channel=channel(ramp=ramp, fuel_seconds=1, fuel_per_mana=0,
                                             compounding_ignite={"interval_seconds": 1}))
    r = simulate(p, scenario(use_curse=True, seconds=6))
    # The only Ignite burns from 1.5 to 5.5, doubled between 2 and 3 only.
    assert r["dot_damage"] == pytest.approx(500)


def test_nested_pob_calculation_disables_compounding(tmp_path):
    files = _evidence_files(tmp_path / "nested")
    module = files["pob_src"] / "Modules" / "Skills" / "Test.lua"
    module.parent.mkdir()
    module.write_text(ep._COMPOUND_STAT)
    warnings = []
    assert ep._compounding_evidence({"stat_set_index": 1}, {"main_skill_stat_set_index": 1,
                                     "ignite_chance_on_hit": 100}, warnings, **files) is None
    assert "already count it" in warnings[0]


def test_a_hit_kill_ends_channel_even_between_adjacent_packs():
    # One 0.25 s pulse leaves 0.75 s of fuel, too little to restart against another pack.
    r = simulate(profile(channel=channel(fuel_seconds=1.0)), scenario(
        kind="mapping", target_life=10, packs=2, travel_seconds=0))
    assert r["packs_killed"] == 1 and r["outcome"] == "timeout"
    assert r["main_uses"] == 1 and r["end_fuel_seconds"] == pytest.approx(0.75)


def test_ignite_uses_one_application_not_strongest_roll_or_stacked_dps():
    row = _row(ignite_application_dps=640, ignite_chance_on_hit=100, ignite_stacks_max=1)
    assert ep._incinerate_parts([row], [], compound=True)["dot_dps"] == 640
    assert ep._incinerate_parts([row], [])["dot_dps"] == 1000
    for change in [dict(ignite_can_stack=True), dict(ignite_stacks_max=2),
                   dict(ignite_application_dps=None), dict(ignite_chance_on_hit=99)]:
        with pytest.raises(ValueError, match="Ignite"):
            ep._incinerate_parts([{**row, **change}], [], compound=True)


def test_delayed_channel_bonus_and_zero_reset():
    class Ramp:
        def call(self, action, **kw):
            if action == "set_config":
                self.seconds = kw["config"]["multiplierChannelling"]
                return {}
            amount = 700 if self.seconds >= 3 else 500 if self.seconds >= 2 else 300
            return {"rows": [_row(ignite_application_dps=amount, ignite_chance_on_hit=100)]}

    client = Ramp()
    steps = ep._ramp(client, "copy", 3, None, compound=True)
    assert [(s["seconds"], s["dot_dps"]) for s in steps] == [(0, 300), (2, 500), (3, 700)]
    assert client.seconds == 0
    # At three seconds the last application lands exactly on the new step and lingers four seconds.
    p = profile(channel=channel(ramp=steps, fuel_seconds=3.0, compounding_ignite={"interval_seconds": 0.075}))
    r = simulate(p, scenario(seconds=8))
    assert r["compounding_ignite"]["max_count"] == 40
    buildup = 0.075 * (300 * sum(range(1, 27)) + 500 * sum(range(27, 40)))
    assert r["dot_damage"] == pytest.approx(buildup + 40 * 700 * 4)
    assert ep._ramp(client, "copy", 2.99, None, compound=True) == steps[:-1]
