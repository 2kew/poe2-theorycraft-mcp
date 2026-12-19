"""Integration checks for timed Sigil measurements. All results here are simulated."""
from contextlib import closing

import pytest

from poe2_mcp.encounter import simulate
from poe2_mcp.encounter_profile import _config_inputs, _sigil_group, _sigil_ratios
from poe2_mcp.encounter_runner import Sigil, forecast, scenario_inputs
from poe2_mcp.pob_client import PoB2Client


def test_live_sigil_uses_cast_rate_and_unbuffed_baseline_and_preserves_swap():
    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Witch", level=78)["build_id"]
        for index, name in enumerate(("Essence Drain", "Sigil of Power"), 1):
            client.call("set_skill_group", build_id=bid, group_index=index, set_as_main=index == 1,
                        gems=[dict(name=name, level=14)], weapon_set=index)
        client.call("set_config", build_id=bid, config={"sigilOfPowerStages": 4, "enemyIsBoss": "Boss"})
        plain = client.call("skill_windows", build_id=bid, disable_groups=[2])["rows"]
        boosted = client.call("skill_windows", build_id=bid)["rows"]
        # PoB2 can add default editor fields such as socketFilterDistance on a second export.
        config = _config_inputs(client.call("export_build", build_id=bid)["xml"])
        original = client.call("get_stats", build_id=bid)["stats"]
        settings = dict(target_life=1e7)
        with pytest.raises(ValueError, match="sigil_swap_seconds"):
            forecast(client, bid, settings, trials=1)
        result = forecast(client, bid, dict(settings, sigil_swap_seconds=.5), trials=1)
        off = forecast(client, bid, dict(settings, use_sigil=False), trials=1)
        assert result["alternatives"]["without_sigil"] == off["prediction"]
        assert off["prediction"]["sigil_casts"] == 0
        assert result["prediction"]["sigil_casts"] > 0
        data, profile = result["measured"]["sigil"], result["profile"]
        sigil = profile["sigil"]
        assert data["requires_swap"] and data["weapon_set"] == 2 and data["main_weapon_set"] == 1
        assert data["cast_seconds"] == pytest.approx(.6)
        assert sigil["action_seconds"] == pytest.approx(1.1)
        assert sigil["cooldown"] > 9
        assert sigil["mana_per_stage"] == data["maximum_mana"] / 2
        assert profile["dot_dps"] == pytest.approx(plain[1]["dot_dps"])
        assert profile["dot_dps"] * sigil["dot_multipliers"][3] == pytest.approx(boosted[1]["dot_dps"])
        assert profile["hit"] * sigil["multipliers"][3] == pytest.approx(
            boosted[0]["hit_dps"] / boosted[0]["uses_per_second"])
        assert _config_inputs(client.call("export_build", build_id=bid)["xml"]) == config
        current = client.call("get_stats", build_id=bid)["stats"]
        for key in ("skills", "equipment", "offense", "defense"):
            assert current[key] == original[key]
        assert client.call("list_sessions")["build_ids"] == [bid]


def test_stage_can_boost_ignite_but_leave_direct_damage_alone():
    sigil = dict(action_seconds=.5, mana_cost=0, life_cost=0, seconds=4, cooldown=5, mana_per_stage=30,
                 stage_delay=1, multipliers=[1], dot_multipliers=[2])
    profile = dict(skill="Test", hit=100, dot_dps=10, dot_seconds=3, action_seconds=1, mana_cost=0, life_cost=0,
                   energy_shield=0, mana_regen=0, life_regen=0, mana_leech=0, life_leech=0,
                   mana=100, life=100, sigil=Sigil.model_validate(sigil).model_dump())
    result = simulate(profile, scenario_inputs(dict(seconds=2.5, target_life=10000)))
    assert result["hit_damage"] == 200 and result["dot_damage"] == 20
    with pytest.raises(ValueError, match="each stage"):
        Sigil.model_validate(dict(sigil, dot_multipliers=[1, 2]))


def test_live_second_wind_replaces_circle_after_leaving_before_first_recharge():
    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Witch", level=78)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Essence Drain", level=14)])
        client.call("set_skill_group", build_id=bid, group_index=2, set_as_main=False,
                    gems=[dict(name="Sigil of Power", level=12), dict(name="Second Wind II", level=1)])
        client.call("set_custom_mods", build_id=bid, group_title="Test", enabled=True, mode="replace",
                    mods=["10% of Spell Damage Leeched as Life"])
        result = forecast(client, bid, dict(target_life=1e7, sigil_position="leave", seconds=14),
                          trials=1, trace_limit=100)
        sigil = result["profile"]["sigil"]
        assert sigil["stored_uses"] == 2 and sigil["cooldown"] > 14
        assert sigil["leech"][-1]["life"] > sigil["leech"][0]["life"] > result["profile"]["life_leech"] > 0
        casts = [e["t"] for e in result["example"]["trace"] if e["event"] == "sigil_cast"]
        assert casts == pytest.approx([.6, 4.6])


@pytest.mark.parametrize("bad", [dict(sigil_position="stay"), dict(use_sigil=0),
                                 dict(sigil_swap_seconds=0), dict(sigil_swap_seconds="1")])
def test_bad_inputs(bad):
    with pytest.raises(ValueError):
        scenario_inputs(dict(bad, target_life=1e6))


def test_ambiguous_cast_and_unrepresented_changes_are_refused():
    group = dict(gems=[dict(name="Sigil of Power")])
    assert _sigil_group(dict(skills=[dict(group, enabled=False)])) is None
    with pytest.raises(ValueError, match="single separate"):
        _sigil_group(dict(skills=[group, group]))
    with pytest.raises(ValueError, match="mana_cost"):
        _sigil_ratios(dict(hit=1, mana_cost=25), dict(hit=2, mana_cost=10))
    with pytest.raises(ValueError, match="components"):
        _sigil_ratios(dict(hit=0), dict(hit=10))
