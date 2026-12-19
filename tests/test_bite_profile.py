"""End-to-end and refusal checks for the optional Viper's Bite measurement."""
from contextlib import closing
from copy import deepcopy

import pytest

from poe2_mcp.encounter_profile import _bite_group, _bite_parts
from poe2_mcp.encounter_runner import forecast, scenario_inputs
from poe2_mcp.pob_client import PoB2Client


@pytest.fixture(scope="module")
def readings():
    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Shadow", level=75)["build_id"]
        for slot in ("Weapon 1", "Weapon 2"):
            client.call("equip_item", build_id=bid, slot_name=slot,
                        raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        client.call("set_config", build_id=bid, config={"enemyIsBoss": "Boss"})
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Viper Strike", level=15)])
        options = dict(kind="boss", seconds=22, target_life=1e8, bite_after_stabs=2)
        with pytest.raises(ValueError, match="one enabled Viper's Bite"):
            forecast(client, bid, options)
        assert client.call("list_sessions")["build_ids"] == [bid]
        client.call("set_skill_group", build_id=bid, group_index=2, set_as_main=False,
                    gems=[dict(name="Viper's Bite", level=12), dict(name="Rapid Attacks I", level=1)])
        before = client.call("get_stats", build_id=bid)["stats"]
        result = forecast(client, bid, options, trace_limit=120, trials=3, seed=9)
        bare = forecast(client, bid, {**options, "bite_after_stabs": 0}, trials=3, seed=9)
        after = client.call("get_stats", build_id=bid)["stats"]
        for key in ("skills", "equipment", "offense", "defense"):
            assert before[key] == after[key]
        assert client.call("list_sessions")["build_ids"] == [bid]
        client.call("set_config", build_id=bid,
                    config={"conditionEnemyPoisoned": True, "multiplierPoisonOnEnemy": 2})
        probe = client.call("skill_windows", build_id=bid, group=2, main_only=True, bite=True)
        return probe["rows"], result, bare


def test_live_bite_strike_only_and_direct_baseline(readings):
    rows, result, bare = readings
    strike, serpent = rows
    assert strike["stat_set_label"] == "Strike" and serpent["stat_set_label"] == "Serpent"
    bite = result["profile"]["poison"]["bite"]
    assert result["measured"]["bite"]["group"] == 2
    assert bite["mana_cost"] == strike["mana_cost"] > 0
    assert bite["action_seconds"] == pytest.approx(1 / strike["uses_per_second"])
    expected = sum(h["hit"] * h["hit_chance"] for h in bite["hands"])
    assert expected == pytest.approx(strike["hit_dps"] / strike["uses_per_second"])
    assert "bite" not in bare["profile"]["poison"]
    assert result["alternatives"]["without_bite"] == bare["prediction"]
    assert result["prediction"]["bite"]["uses"] > 0
    assert result["prediction"]["bite"]["conversions"] > 0
    assert 0 < result["prediction"]["bite"]["necrotic_damage"] <= result["prediction"]["poison"]["damage"]
    assert any("Serpent" in warning for warning in result["warnings"])
    assert result["gameplay_accuracy"] is None


@pytest.mark.parametrize("fault", ["swap", "timing", "mana", "charges", "hit", "poison", "combo", "cooldown",
                                   "hand", "strike", "double", "dot"])
def test_bad_strike_is_refused(readings, fault):
    rows = deepcopy(readings[0])
    strike = rows[0]
    if fault == "swap":
        strike["matches"] = False
    elif fault == "timing":
        strike["action_time"] *= 2
    elif fault == "mana":
        del strike["mana_cost"]
    elif fault == "charges":
        strike["charges"]["Frenzy"] = 1
    elif fault == "hit":
        strike["hit_dps"] *= 2
    elif fault == "poison":
        strike["bite"]["hands"][0]["poison_crit"] = 25
    elif fault == "combo":
        strike["bite"]["usage_limits"] = [dict(kind="combo")]
    elif fault == "cooldown":
        strike["cooldown"] = 1
    elif fault == "hand":
        strike["bite"]["hands"].pop()
    elif fault == "strike":
        rows.pop(0)
    elif fault == "double":
        rows.append(strike)
    elif fault == "dot":
        strike["dot_dps"] = strike["hit_dps"]
    with pytest.raises(ValueError, match="Viper's Bite"):
        _bite_parts(rows, 2, 2, [])


@pytest.mark.parametrize("kwargs", [{"bite_after_stabs": True}, {"bite_after_stabs": -1},
                                    {"bite_after_stabs": 10001}, {"bite_after_stabs": "3"},
                                    {"bite_conversion": "strongest"}, {"bite_conversion": "guess"}])
def test_invalid_bite_options(kwargs):
    with pytest.raises(ValueError):
        scenario_inputs({"target_life": 10000, **kwargs})


def test_wrong_weapon_or_ambiguous_bite_groups():
    main = dict(gems=[dict(name="Viper Strike")], effective_weapon_set=1)
    bite = dict(gems=[dict(name="Viper's Bite")], effective_weapon_set=1)
    assert _bite_group({1: main, 2: bite}, 1) == 2
    for groups in ({1: main, 2: {**bite, "effective_weapon_set": 2}},
                   {1: main, 2: {**bite, "enabled": False}}, {1: main, 2: bite, 3: bite},
                   {1: main, 2: {**bite, "gems": bite["gems"] + main["gems"]}}):
        with pytest.raises(ValueError, match="Viper's Bite"):
            _bite_group(groups, 1)


def test_live_bite_rejects_weapon_swap_and_impale_even_with_zero_impale_dps():
    with closing(PoB2Client()) as c:
        bid = c.call("create_build", class_name="Shadow", level=75)["build_id"]
        for slot in ("Weapon 1", "Weapon 1 Swap"):
            c.call("equip_item", build_id=bid, slot_name=slot, raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        c.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True, weapon_set=1,
               gems=[dict(name="Viper Strike", level=15)])
        options = dict(kind="boss", target_life=1e7, bite_after_stabs=2)
        bite = dict(name="Viper's Bite", level=12)
        c.call("set_skill_group", build_id=bid, group_index=2, set_as_main=False, weapon_set=2, gems=[bite])
        with pytest.raises(ValueError, match="same measured weapon set"):
            forecast(c, bid, options)
        c.call("set_skill_group", build_id=bid, group_index=2, set_as_main=False, weapon_set=1,
               gems=[bite, dict(name="Impale", level=1)])
        strike = c.call("skill_windows", build_id=bid, group=2, main_only=True, bite=True)["rows"][0]
        assert strike["bite"]["impales"] and not strike["impale_dps"]
        with pytest.raises(ValueError, match="Impale"):
            forecast(c, bid, options)
        assert c.call("list_sessions")["build_ids"] == [bid]

        c.call("set_skill_group", build_id=bid, group_index=2, set_as_main=False, weapon_set=1,
               gems=[bite, dict(name="Combo Finisher II", level=1)])
        strike = c.call("skill_windows", build_id=bid, group=2, main_only=True, bite=True)["rows"][0]
        assert any(limit["kind"] == "combo" and limit["amount"] == 8 for limit in strike["bite"]["usage_limits"])
        with pytest.raises(ValueError, match="unrestricted"):
            forecast(c, bid, options)
        assert c.call("list_sessions")["build_ids"] == [bid]
