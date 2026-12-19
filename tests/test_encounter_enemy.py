"""An optional, explicitly supplied campaign target: enemy level and base defences on the measurement copy only."""
from __future__ import annotations

from contextlib import closing

import pytest

from poe2_mcp import encounter_profile as prof, encounter_runner as run, server
from poe2_mcp.encounter_profile import _config_inputs, _enemy_target, measure_profile

LEVEL1 = dict(level=1, armour=3, fire_resist=0, cold_resist=0, lightning_resist=0, chaos_resist=0)
FIELDS = ("armour", "evasion", "fire_resist", "cold_resist", "lightning_resist", "chaos_resist")


# ----- validation and call shape --------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    {}, {"level": 0}, {"level": 86}, {"level": True}, {"level": 1.0}, {"level": "1"}, {"level": None},
    {"level": 1, "armour": -1}, {"level": 1, "armour": 3.5}, {"level": 1, "armour": float("nan")},
    {"level": 1, "evasion": float("inf")}, {"level": 1, "armour": 10_000_001}, {"level": 1, "armour": False},
    {"level": 1, "fire_resist": 76}, {"level": 1, "cold_resist": -101}, {"level": 1, "chaos_resist": "0"},
    {"level": 1, "lightning_resist": 0.0}, {"level": 1, "enemyPhysicalReduction": 10},
    {"level": 1, "config": {"enemyBlockChance": 50}}, {"level": 1, "elemental_resist": 0}, [1], "level 1",
])
def test_enemy_defences_are_strict(bad):
    with pytest.raises(ValueError):
        run.scenario_inputs(dict(kind="boss", target_life=1000, enemy_defences=bad))


@pytest.mark.parametrize("kind", ["boss", "rare", "mapping", "emergency"])
def test_campaign_kinds_accept_targets_and_keep_literal_zero(kind):
    got = run.scenario_inputs(dict(kind=kind, target_life=1000, enemy_defences={**LEVEL1, "evasion": None}))
    assert got["enemy_defences"] == {**LEVEL1, "evasion": None}
    assert got["enemy_defences"]["fire_resist"] == 0 and type(got["enemy_defences"]["fire_resist"]) is int


def test_pinnacle_and_uber_reject_targets():
    for extra in ({}, {"uber": True}):
        with pytest.raises(ValueError, match="enemy_defences"):
            run.scenario_inputs(dict(kind="pinnacle", target_life=1000, enemy_defences={"level": 82}, **extra))
    with pytest.raises(ValueError, match="pinnacle"):
        measure_profile(object(), "x", enemy="Pinnacle", enemy_defences={"level": 82})
    with pytest.raises(ValueError, match="pinnacle"):
        measure_profile(object(), "x", enemy="Uber", enemy_defences={"level": 82})
    with pytest.raises(ValueError):
        measure_profile(object(), "x", enemy="Boss", enemy_defences={"level": 1, "armour": "3"})


def test_absent_option_keeps_scenario_and_measure_call_shape(monkeypatch):
    plain = run.scenario_inputs(dict(kind="boss", target_life=1000))
    assert "enemy_defences" not in plain
    calls = []

    def measure(client, bid, *, enemy):  # the earlier signature: no new keyword reaches it
        calls.append(enemy)
        raise ValueError("measured")

    monkeypatch.setattr(prof, "measure_profile", measure)
    with pytest.raises(ValueError, match="measured"):
        run.forecast(object(), "x", dict(kind="rare", target_life=1000))
    assert calls == ["Normal"]


def test_target_reaches_measurement_and_must_be_confirmed(monkeypatch):
    seen = {}
    profile = dict(skill="fixture", hit=100, action_seconds=0.5, mana=100, mana_regen=1, mana_leech=0,
                   mana_cost=0, life=500, life_cost=0, life_regen=0, life_leech=0, energy_shield=0,
                   block_chance=0, phys_max_hit=500)

    def measure(client, bid, *, enemy, enemy_defences):
        seen.update(enemy=enemy, target=enemy_defences)
        return {"profile": profile, **({"enemy_target": {"level": {"value": 1}}} if seen.get("ok") else {})}

    monkeypatch.setattr(prof, "measure_profile", measure)
    scenario = dict(kind="emergency", target_life=1000, enemy_defences=dict(level=1, armour=0))
    with pytest.raises(ValueError, match="did not confirm"):
        run.forecast(object(), "x", scenario, trials=1)
    assert seen["enemy"] == "Boss"
    assert seen["target"] == {"level": 1, "armour": 0, **{k: None for k in FIELDS if k != "armour"}}
    seen["ok"] = True
    got = run.forecast(object(), "x", scenario, trials=1)
    assert got["enemy"] == "Boss" and got["enemy_target"] == {"level": {"value": 1}}
    assert got["scenario"]["enemy_defences"]["armour"] == 0


def test_mcp_tool_reports_invalid_targets():
    error = server.simulate_encounter("x", dict(kind="boss", target_life=1000, enemy_defences={"level": 1, "armour": -3}))
    assert error["error"] == "invalid_encounter" and "armour" in error["message"]


# ----- fail closed on what PoB2 calculated, not on what it echoes -------------------------------


def readback(level=1, boss="Boss", **fields):
    out = {"level": level, "level_input": level, "max_level": 85, "boss": boss, "fields": {}}
    for key in FIELDS:
        out["fields"][key] = {"config": [7], "placeholder": 7, "value": 7.0, **fields.get(key, {})}
    return out


WANTED = {"level": 1, "armour": 3, "evasion": None, "fire_resist": 0, "cold_resist": None,
          "lightning_resist": None, "chaos_resist": None}


def test_readback_confirms_zero_and_labels_sources():
    read = readback(armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0, "max": 75},
                    cold_resist={"config": [0], "input": 0}, evasion={"config": {}})
    got = _enemy_target(read, WANTED, "Boss", {})
    assert got["level"] == {"value": 1, "source": "scenario"} and got["category"] == "Boss"
    assert got["armour"]["base"] == 3 and got["armour"]["source"] == "scenario"
    assert got["fire_resist"] == {"base": 0, "source": "scenario", "after_enemy_modifiers": 7.0, "maximum": 75}
    assert got["cold_resist"]["source"] == "saved" and got["cold_resist"]["base"] == 0
    assert got["evasion"]["source"] == "pob2_default" and got["evasion"]["base"] is None
    assert got["chaos_resist"]["source"] == "pob2_default"
    assert _enemy_target(readback(armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0}),
                         WANTED, "Boss", {"enemyEvasion": "500"})["evasion"]["source"] == "saved"


@pytest.mark.parametrize("read", [
    None, {}, {"fields": {}},
    readback(level=70, armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0}),
    {**readback(armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0}), "level_input": None},
    readback(boss="None", armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0}),
    # Echoed inputs without a Configuration mod, the preset 30% left in place, or a second value.
    readback(armour={"config": [3], "input": 3}, fire_resist={"config": [], "input": 0}),
    readback(armour={"config": [3], "input": 3}, fire_resist={"config": [30], "input": 0}),
    readback(armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": None}),
    readback(armour={"config": [3, 3], "input": 3}, fire_resist={"config": [0], "input": 0}),
    readback(armour={"config": [3], "input": 3}, fire_resist={"config": [0], "input": 0}, cold_resist={"config": [0, 5]}),
    readback(armour={"config": ["3"], "input": 3}, fire_resist={"config": [0], "input": 0}),
])
def test_readback_fails_closed(read):
    with pytest.raises(ValueError):
        _enemy_target(read, WANTED, "Boss", {})


# ----- live PoB2 -----------------------------------------------------------------------------------


def spark(client, level=70):
    bid = client.call("create_build", class_name="Witch", level=level)["build_id"]
    client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Spark"}], set_as_main=True)
    return bid


def config_of(client, bid):
    return _config_inputs(client.call("export_build", build_id=bid)["xml"])


def test_live_spark_at_thirty_and_zero_lightning_resistance():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = spark(client)
        before_config, before_stats = config_of(client, bid), client.call("get_stats", build_id=bid)["stats"]
        fight = dict(kind="boss", target_life=1e7, seconds=10)
        base = run.forecast(client, bid, fight, trials=1)
        thirty = run.forecast(client, bid, {**fight, "enemy_defences": dict(level=70, lightning_resist=30)}, trials=1)
        zero = run.forecast(client, bid, {**fight, "enemy_defences": dict(level=70, lightning_resist=0)}, trials=1)
        assert "enemy_target" not in base and "enemy_defences" not in base["scenario"]
        # The Boss preset is 30%: supplying 30 measures the same hit, supplying 0 removes the 0.7 factor once.
        assert thirty["profile"]["hit"] == pytest.approx(base["profile"]["hit"], rel=1e-9)
        assert zero["profile"]["hit"] == pytest.approx(base["profile"]["hit"] / 0.7, rel=1e-9)
        assert zero["prediction"]["damage"] == pytest.approx(base["prediction"]["damage"] / 0.7, rel=1e-6)
        for report, value in ((thirty, 30), (zero, 0)):
            target = report["enemy_target"]
            assert report["enemy"] == "Boss" and target["category"] == "Boss"
            assert target["level"] == {"value": 70, "source": "scenario"}
            assert target["lightning_resist"]["base"] == value and target["lightning_resist"]["source"] == "scenario"
            assert target["lightning_resist"]["after_enemy_modifiers"] == value
            assert target["fire_resist"] == {"base": 30, "source": "pob2_default", "after_enemy_modifiers": 30,
                                             "maximum": 75}
            assert target["armour"]["source"] == target["evasion"]["source"] == "pob2_default"
            assert any("Enemy evasion is unknown" in w for w in report["warnings"])
            assert any("level 70" in a and "not datamined" in a for a in report["assumptions"])
        # The user's session is untouched and no measurement copy is left behind.
        assert client.call("list_sessions")["build_ids"] == [bid]
        assert config_of(client, bid) == before_config
        after = client.call("get_stats", build_id=bid)["stats"]
        assert after["offense"]["combined_dps"] == before_stats["offense"]["combined_dps"]
        assert after["offense"]["enemy"] == before_stats["offense"]["enemy"]


def test_live_riverbank_level_one_boss_and_rare_category():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = spark(client, level=5)
        boss = run.forecast(client, bid, dict(kind="boss", target_life=1e6, seconds=10, enemy_defences=LEVEL1), trials=1)
        target = boss["enemy_target"]
        assert target["level"]["value"] == 1 and target["category"] == "Boss"
        assert {k: target[k]["base"] for k in FIELDS} == {**{k: 0 for k in FIELDS}, "armour": 3, "evasion": 24}
        assert target["evasion"]["source"] == "pob2_default"
        assert all(target[k]["source"] == "scenario" for k in FIELDS if k != "evasion")
        rare = run.forecast(client, bid, dict(kind="rare", target_life=1e6, enemy_defences=LEVEL1), trials=1)
        assert rare["enemy"] == "Normal" and rare["enemy_target"]["category"] == "None"
        assert rare["profile"]["hit"] == pytest.approx(boss["profile"]["hit"], rel=1e-9)
        assert any("supplied enemy level" in w for w in rare["warnings"])


@pytest.mark.parametrize("owner", ["player", "party member"])
def test_enemy_resistance_replaced_by_character_resistance_is_refused(owner):
    read = readback(armour={"config": [3], "input": 3},
                    fire_resist={"config": [0], "input": 0, "equal_to": owner})
    with pytest.raises(ValueError, match="replaces enemy fire resist"):
        _enemy_target(read, WANTED, "Boss", {})


def test_live_presence_modifier_replacing_enemy_resistance_is_refused():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = spark(client)
        client.call("set_custom_mods", build_id=bid, group_title="Test", enabled=True, mode="replace",
                    mods=["Enemies in your Presence have Lightning Resistance equal to yours"])
        with pytest.raises(ValueError, match="replaces enemy lightning resist"):
            run.forecast(client, bid, dict(kind="boss", target_life=5000,
                                          enemy_defences=dict(level=1, lightning_resist=30)), trials=1)
        assert client.call("list_sessions")["build_ids"] == [bid]


def test_live_hand_cast_curse_uses_the_supplied_base_resistance_once():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = spark(client)
        client.call("set_skill_group", build_id=bid, group_index=2,
                    gems=[dict(name="Elemental Weakness", level=10)], set_as_main=False)
        before = config_of(client, bid)
        for resist in (0, 30):
            scenario = dict(kind="boss", seconds=16, target_life=1e7,
                            enemy_defences=dict(level=1, lightning_resist=resist))
            result = run.forecast(client, bid, scenario, trials=1)
            target = result["enemy_target"]["lightning_resist"]
            assert target["base"] == resist
            assert target["after_enemy_modifiers"] < resist
            profile = result["profile"]
            # The readback describes the initial cursed target. Removing the curse for
            # the comparison should restore precisely the requested base resistance.
            ratio = (100 - target["after_enemy_modifiers"]) / (100 - resist)
            assert profile["curse"]["hit"] == pytest.approx(profile["hit"] * ratio)
            assert "without_curse" in result["alternatives"]
            assert any("even if use_curse is false" in a for a in result["assumptions"])
        assert config_of(client, bid) == before
        assert client.call("list_sessions")["build_ids"] == [bid]


def test_live_attack_uses_explicit_level_and_armour():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Shadow", level=55)["build_id"]
        client.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Viper Strike", level=1)])

        def hit(**target):
            report = run.forecast(client, bid, dict(kind="boss", target_life=1e7, seconds=5, use_flasks=False,
                                                    enemy_defences=dict(level=1, evasion=0, **target)), trials=1)
            assert report["enemy_target"]["armour"]["base"] == target.get("armour", 3)
            assert report["enemy_target"]["evasion"] == {"base": 0, "source": "scenario", "after_enemy_modifiers": 0}
            return report["profile"]["hit"]

        bare, riverbank, default, plated = hit(armour=0), hit(armour=3), hit(), hit(armour=100_000)
        assert bare >= riverbank > plated > 0
        assert default == pytest.approx(riverbank, rel=1e-9)  # PoB2's level 1 armour is 3
        assert client.call("list_sessions")["build_ids"] == [bid]


def test_live_saved_enemy_settings_are_replaced_or_reported_on_the_copy_only():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = spark(client)
        client.call("set_config", build_id=bid, config={"enemyLightningResist": 40, "enemyColdResist": 0,
                                                       "enemyEvasion": 5000, "enemyLevel": 60,
                                                       "enemyPhysicalReduction": 10})
        before = config_of(client, bid)
        # PoB2 does not save an input equal to its preset placeholder (50% for the default Pinnacle), so use 40.
        assert before[0]["enemyLightningResist"] == "40" and before[0]["enemyColdResist"] == "0"
        fight = dict(kind="boss", target_life=1e7, seconds=10)
        saved = run.forecast(client, bid, fight, trials=1)
        target = run.forecast(client, bid, {**fight, "enemy_defences": dict(level=1, lightning_resist=0)}, trials=1)
        assert target["profile"]["hit"] == pytest.approx(saved["profile"]["hit"] / 0.6, rel=1e-9)
        got = target["enemy_target"]
        assert got["level"]["value"] == 1 and got["lightning_resist"]["source"] == "scenario"
        assert got["evasion"] == {"base": 5000, "source": "saved", "after_enemy_modifiers": 5000}
        assert got["cold_resist"]["source"] == "saved" and got["cold_resist"]["base"] == 0  # a saved literal zero
        assert got["fire_resist"]["source"] == "pob2_default" and got["fire_resist"]["base"] == 30
        assert any("saved PoB2 setting (5000)" in w for w in target["warnings"])
        assert any("enemyPhysicalReduction = 10" in w for w in target["warnings"])
        assert not any("enemyPhysicalReduction" in a or "enemyEvasion" in a for a in target["assumptions"])
        assert config_of(client, bid) == before
        assert client.call("list_sessions")["build_ids"] == [bid]
