"""Measured basic attacks and cooldown-limited action clocks, from scripted rows and from real PoB2."""

from __future__ import annotations

import copy
import json
import math
from contextlib import closing
from xml.etree import ElementTree as ET
from typing import Any

import pytest

from poe2_mcp import encounter_profile as ep
from poe2_mcp.encounter import BASIC_ATTACK_ASSUMPTIONS, BASIC_ATTACK_FIELDS, TIME_FIELDS, simulate
from poe2_mcp.encounter_runner import Profile, forecast, scenario_inputs

CHARGES = {"Power": 0, "Frenzy": 0, "Blood": 5}


# ----- scripted PoB2 ----------------------------------------------------------


def _row(skill: str, group: int, **kw: Any) -> dict[str, Any]:
    base = {"role": "main", "skill": skill, "measured_skill": skill, "group": group, "matches": True,
            "stat_set_index": 1, "stat_set_label": skill, "current": True, "action_time": 0.5, "cast_rate": 2.0,
            "uses_per_second": 2.0, "repeats": 1, "hit_dps": 100.0, "dot_dps": 0, "impale_dps": 0, "mana_cost": 0,
            "life_cost": 0, "es_cost": 0, "time_hitting": 1, "charges": dict(CHARGES), "support_count": 0,
            "mana_leech_rate": 0.0, "life_leech_rate": 0.0, "cooldown_not_consumed": 0, "cooldown_does_not_limit": False}
    base.update(kw)
    return base


def _shroud(**kw: Any) -> dict[str, Any]:
    """Shroud as PoB2 reads it at level 1: Speed capped at one use per 9.009 s cooldown, CastRate 1.48."""
    base = dict(action_time=9.009, cast_rate=1.48, uses_per_second=1 / 9.009, cooldown=9.009, stored_uses=1,
                hit_dps=1.4716 / 9.009, mana_cost=12)
    base.update(kw)
    return _row("Shroud", 2, **base)


def _stab(**kw: Any) -> dict[str, Any]:
    base = dict(group_source="Default Attack", skill_id="MeleeDaggerDaggerPlayer", action_time=1 / 2.405,
                cast_rate=2.405, uses_per_second=2.405, hit_dps=6.0394 * 2.405)
    base.update(kw)
    return _row(base.pop("skill", "Dagger Stab"), base.pop("group", 1), **base)


def _groups(*extra: dict[str, Any], basic: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    stab = {"index": 1, "enabled": True, "slot": "Weapon 1", "weapon_set": 1, "effective_weapon_set": 1,
            "granted": True, "gems": [{"name": "Dagger Stab", "enabled": True}]}
    main = {"index": 2, "enabled": True, "weapon_set": None, "effective_weapon_set": 1, "is_main": True,
            "gems": [{"name": "Shroud", "enabled": True}]}
    return [dict(stab, **(basic or {})), main, *extra]


def _stats(groups: list[dict[str, Any]], *, mana_leech: float = 0.0) -> dict[str, Any]:
    return {
        "offense": {"main_skill_name": "Shroud", "combined_dps": 0.16, "main_skill_stat_set_index": 1, "enemy": "Boss"},
        "defense": {"life_unreserved": 60, "mana_unreserved": 56, "energy_shield": 0, "net_mana_regen": 2.2,
                    "net_life_regen": 0, "mana_leech_rate": mana_leech, "life_leech_rate": mana_leech / 2,
                    "phys_max_hit": 80, "block_chance": 0},
        "skills": groups, "equipment": {}, "warnings": [],
    }


class Scripted:
    """skill_windows answers per group (the main group by default); every other call is the minimal copy flow."""

    def __init__(self, groups: list[dict[str, Any]], rows: dict[int, list[dict[str, Any]]], **stats: Any) -> None:
        self.stats, self.rows, self.calls = _stats(groups, **stats), rows, []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append((action, copy.deepcopy(params)))
        if action == "clone_build":
            return {"build_id": "copy"}
        assert params.get("build_id") == "copy", (action, params)
        if action == "delete_session":
            return {"deleted": "copy"}
        if action in ("get_stats", "set_config", "unequip_slot", "remove_skill_group"):
            return {"stats": copy.deepcopy(self.stats)}
        if action == "export_build":
            return {"xml": '<PathOfBuilding2><Config activeConfigSet="1"><ConfigSet id="1"/></Config></PathOfBuilding2>'}
        if action == "skill_windows":
            rows = self.rows[params.get("group", 2)]
            if params.get("main_only"):
                rows = [r for r in rows if r["role"] == "main"]
            return {"main_group": 2, "rows": copy.deepcopy(rows), "flasks": []}
        raise AssertionError(f"unexpected action {action}")


def _measure(client: Scripted, **kw: Any) -> dict[str, Any]:
    return ep.measure_profile(client, "orig", enemy="Boss", **kw)


def _refused(client: Scripted, match: str, **kw: Any) -> None:
    with pytest.raises(ValueError, match=match):
        _measure(client, **kw)
    assert client.calls[-1] == ("delete_session", {"build_id": "copy"})


# ----- the cooldown clock --------------------------------------------------------


def test_capped_cooldown_skill_acts_at_its_cast_rate_and_keeps_hit_cost_and_leech_per_use() -> None:
    res = _measure(Scripted(_groups(), {1: [_stab()], 2: [_shroud()]}, mana_leech=0.5))
    p = res["profile"]
    assert p["action_seconds"] == pytest.approx(1 / 1.48) and p["cooldown"] == 9.009
    assert p["hit"] == pytest.approx(1.4716) and p["mana_cost"] == 12
    # PoB2's leech is per second of its capped use rate, so it is rescaled to the shorter action.
    assert p["mana_leech"] * p["action_seconds"] == pytest.approx(0.5 * 9.009)
    assert p["life_leech"] * p["action_seconds"] == pytest.approx(0.25 * 9.009)
    assert res["measured"]["clock"] == pytest.approx(
        {"action_seconds": 1 / 1.48, "use_seconds": 9.009, "cooldown": 9.009, "cast_rate": 1.48})
    assert any("one use per 9.009 s cooldown" in a for a in res["assumptions"])
    assert "basic_attack" not in p and "basic_attack" not in res["measured"]


def test_uncapped_and_cooldown_free_skills_keep_pob2_time() -> None:
    for main in (_row("Shroud", 2, action_time=0.8, cast_rate=1.25, uses_per_second=1.25, cooldown=0.5),
                 _row("Shroud", 2, action_time=0.8, cast_rate=None, uses_per_second=1.25, cooldown=0.5),
                 _row("Shroud", 2, action_time=0.8, cast_rate=1.25, uses_per_second=1.25),
                 _row("Shroud", 2, action_time=0.8, uses_per_second=1.25, cast_rate=None, cooldown=4.0)):
        res = _measure(Scripted(_groups(), {1: [_stab()], 2: [main]}, mana_leech=3.0))
        assert res["profile"]["action_seconds"] == 0.8 and res["profile"]["mana_leech"] == 3.0
        assert "clock" not in res["measured"]


@pytest.mark.parametrize("change,match", [
    (dict(cast_rate=None), "no cast rate before"),
    (dict(repeats=2), "it repeats"),
    (dict(reload_time=0.8, firing_rate=1.6), "it reloads"),
    (dict(stored_uses=2), "more than one use"),
    (dict(cooldown_not_consumed=0.2), "chance not to use"),
    (dict(uses_per_second=0.2), "not one use per cooldown"),
    (dict(cast_rate=0.05), "inconsistent"),
])
def test_cooldown_clocks_that_cannot_be_separated_are_refused(change: dict[str, Any], match: str) -> None:
    _refused(Scripted(_groups(), {1: [_stab()], 2: [_shroud(**change)]}), match)


def test_capped_skill_tied_to_a_debuff_curse_or_sigil_is_refused_not_rescaled() -> None:
    parts = ep._main_parts([_shroud()], "Shroud", [])
    with pytest.raises(ValueError, match="debuff, curse, Sigil of Power"):
        ep._cooldown_clock(parts, "Shroud", simple=False)
    assert ep._cooldown_clock(parts, "Shroud", simple=True)["action_seconds"] == pytest.approx(1 / 1.48)


# ----- the basic attack ---------------------------------------------------------


def test_default_attack_is_read_from_its_own_group_on_the_same_copy_with_the_exact_engine_fields() -> None:
    client = Scripted(_groups(), {1: [_stab(mana_leech_rate=1.5, life_leech_rate=0.5)], 2: [_shroud()]})
    res = _measure(client, with_basic_attack=True)
    basic = res["profile"]["basic_attack"]
    assert set(basic) == BASIC_ATTACK_FIELDS
    assert basic == pytest.approx({"skill": "Dagger Stab", "hit": 6.0394, "action_seconds": 1 / 2.405,
                                   "mana_leech": 1.5, "life_leech": 0.5})
    assert res["measured"]["basic_attack"]["group"] == 1 and res["measured"]["basic_attack"]["weapon_set"] == 1
    assert res["profile"]["action_seconds"] == pytest.approx(1 / 1.48)  # the clock fix applies either way
    reads = [p for a, p in client.calls if a == "skill_windows" and p.get("group") == 1]
    assert reads == [{"build_id": "copy", "group": 1, "main_only": True}]
    assert any(a.startswith("Basic attack Dagger Stab") for a in res["assumptions"])
    assert not any(a.startswith("Only the main skill deals damage") for a in res["assumptions"])
    assert Profile.model_validate(res["profile"]).basic_attack is not None


def test_basic_attack_is_not_measured_unless_asked() -> None:
    client = Scripted(_groups(), {1: [_stab()], 2: [_shroud()]})
    res = _measure(client)
    assert "basic_attack" not in res["profile"]
    assert not [p for a, p in client.calls if a == "skill_windows" and p.get("group") == 1]
    with pytest.raises(ValueError, match="true or false"):
        _measure(Scripted(_groups(), {1: [_stab()], 2: [_shroud()]}), with_basic_attack=1)


@pytest.mark.parametrize("stab,match", [
    (dict(mana_cost=3), "costs mana"),
    (dict(life_cost=2), "costs life"),
    (dict(support_count=1), "supports are applied"),
    (dict(dot_dps=0.4), "damage over time"),
    (dict(impale_dps=1), "Impales"),
    (dict(cooldown=2.0), "cooldown or limited uses"),
    (dict(triggered=True), "triggered"),
    (dict(shows_average=True), "average damage"),
    (dict(reload_time=0.8, firing_rate=1.6, uses_per_second=1.35), "reloads"),
    (dict(repeats=2), "repeats"),
    (dict(time_hitting=0.5), "limited over time"),
    (dict(charges={"Frenzy": 1}), "charges"),
    (dict(cast_rate=None), "not one attack per use"),
    (dict(mana_leech_rate=None), "no leech reading"),
    (dict(hit_dps=0), "no hit damage"),
    (dict(matches=False), "did not switch"),
    (dict(group_source=None), "found none"),
])
def test_unsuitable_default_attacks_are_refused(stab: dict[str, Any], match: str) -> None:
    _refused(Scripted(_groups(), {1: [_stab(**stab)], 2: [_shroud()]}), match, with_basic_attack=True)


def test_ambiguous_swapped_disabled_or_extra_gem_groups_are_refused() -> None:
    rows = {1: [_stab()], 2: [_shroud()]}
    sets = [_stab(), _stab(stat_set_index=2, stat_set_label="Shockwave", current=False)]
    _refused(Scripted(_groups(), {1: sets, 2: [_shroud()]}), "2 stat sets", with_basic_attack=True)
    _refused(Scripted(_groups(basic={"weapon_set": 2}), rows), "only on another weapon set", with_basic_attack=True)
    _refused(Scripted(_groups(basic={"enabled": False}), rows), "found none", with_basic_attack=True)
    _refused(Scripted(_groups(basic={"granted": None}), rows), "found none", with_basic_attack=True)
    two = {"index": 3, "enabled": True, "weapon_set": 1, "granted": True, "gems": [{"name": "Dagger Stab"}]}
    _refused(Scripted(_groups(two), {**rows, 3: [_stab(group=3)]}), "More than one", with_basic_attack=True)
    gem = {"gems": [{"name": "Dagger Stab"}, {"name": "Martial Tempo", "support": True}]}
    _refused(Scripted(_groups(basic=gem), rows), "only its own attack", with_basic_attack=True)
    _refused(Scripted(_groups(), {1: [_stab(skill="Bow Shot")], 2: [_shroud()]}), "did not verify",
             with_basic_attack=True)


def test_basic_attack_beside_a_curse_or_bite_is_refused_before_it_is_read() -> None:
    curse = {"role": "curse", "skill": "Despair", "group": 3, "matches": True, "stat_set_index": 1, "current": True,
             "action_time": 0.35, "curse_delay": 1.5, "curse_delay_known": True, "duration": 14.0, "hit_dps": 0,
             "dot_dps": 0, "mana_cost": 20, "life_cost": 0}
    despair = {"index": 3, "enabled": True, "weapon_set": None, "gems": [{"name": "Despair"}]}
    main = _row("Shroud", 2, action_time=0.8, cast_rate=1.25, uses_per_second=1.25)
    client = Scripted(_groups(despair), {1: [_stab()], 2: [main, curse], 3: [main]})
    _refused(client, "standalone direct-hit main skill only", with_basic_attack=True)
    assert not [p for a, p in client.calls if a == "skill_windows" and p.get("group") == 1]
    assert "curse" in _measure(Scripted(_groups(despair), {1: [_stab()], 2: [main, curse], 3: [main]}))["profile"]
    with pytest.raises(ValueError, match="Viper's Bite"):
        ep.measure_profile(Scripted(_groups(), {}), "orig", enemy="Boss", with_bite=True, with_basic_attack=True)


def test_scenario_flag_is_strict_and_absent_from_the_echo_when_off() -> None:
    base = {"kind": "boss", "target_life": 100}
    assert "use_basic_attack" not in scenario_inputs(base)
    assert "use_basic_attack" not in scenario_inputs({**base, "use_basic_attack": False})
    assert scenario_inputs({**base, "use_basic_attack": True})["use_basic_attack"] is True
    with pytest.raises(ValueError):
        scenario_inputs({**base, "use_basic_attack": "yes"})
    with pytest.raises(ValueError, match="bite_after_stabs"):
        scenario_inputs({**base, "use_basic_attack": True, "bite_after_stabs": 3})


def _fixture_profile(**kw: Any) -> dict[str, Any]:
    p = dict(skill="Shroud", hit=1.4716, action_seconds=1 / 1.48, cooldown=9.009, mana_cost=12, life_cost=0,
             mana=56, life=60, energy_shield=0, mana_regen=2.2, life_regen=0, mana_leech=0, life_leech=0,
             phys_max_hit=80, block_chance=0,
             basic_attack=dict(skill="Dagger Stab", hit=6.0394, action_seconds=1 / 2.405, mana_leech=0, life_leech=0))
    p.update(kw)
    return p


def test_forecast_pairs_the_basic_attack_with_the_same_trials_without_it(monkeypatch) -> None:
    calls = []

    def measured(client, build_id, **kw):
        calls.append(kw)
        p = _fixture_profile()
        if not kw.get("with_basic_attack"):
            p.pop("basic_attack")
        return {"profile": p, "assumptions": [], "warnings": [], "measured": {}}

    monkeypatch.setattr(ep, "measure_profile", measured)
    scenario = {"kind": "boss", "target_life": 300, "seconds": 60, "active_seconds": 4, "period_seconds": 4,
                "use_flasks": False}
    off = forecast(None, "b", scenario, trials=3)
    on = forecast(None, "b", {**scenario, "use_basic_attack": True}, trials=3, trace_limit=20)
    assert calls == [{"enemy": "Boss"}, {"enemy": "Boss", "with_basic_attack": True}]  # the old call when off
    assert "basic_attack" not in off["profile"] and "basic_attack" not in off["prediction"]
    assert "use_basic_attack" not in off["scenario"] and "without_basic_attack" not in off["alternatives"]
    assert on["alternatives"]["without_basic_attack"] == off["prediction"]
    pred = on["prediction"]["basic_attack"]
    assert pred["skill"] == "Dagger Stab" and pred["uses"] > 0 and pred["damage"] > 0 and pred["seconds"] > 0
    assert set(pred) == {"skill", "uses", "started", "cancelled", "damage", "seconds", "mana_leech_gained",
                         "life_leech_gained"}
    assert on["prediction"]["damage"] > off["prediction"]["damage"]
    assert set(BASIC_ATTACK_ASSUMPTIONS) <= set(on["assumptions"])
    assert any("fills mana and cooldown waits only" in w for w in on["warnings"])
    assert on["source"] == "pob2_simulation" and on["gameplay_accuracy"] is None
    example = on["example"]
    assert sum(example[f] for f in TIME_FIELDS) == pytest.approx(example["elapsed_seconds"], abs=1e-4)
    with pytest.raises(ValueError, match="combo"):
        forecast(None, "b", {**scenario, "use_basic_attack": True}, combo=dict(
            shock_chance=0.1, shock_seconds=1, builder_seconds=1, builder_hit=1, builder_mana_cost=0,
            builder_life_cost=0, extra_hit=1))


# ----- real PoB2 ------------------------------------------------------------------


@pytest.fixture(scope="module")
def pob():
    from poe2_mcp.pob_client import PoB2Client
    from poe2_mcp.profiles import build_progression_config

    starters = {
        "Shadow": ("Shroud", "Glass Shank", "Glass Shank"),
        "Ranger": ("Lightning Arrow", "Crude Bow", "Broadhead Quiver"),
        "Duelist": ("Bloodied Blade", "Shortsword", None),
        "Mercenary": ("Fragmentation Rounds", "Makeshift Crossbow", None),
    }
    config = build_progression_config("act1_early", enemy_is_boss="Boss")
    config.update({key: False for key in config if key.startswith("quest")})

    with closing(PoB2Client()) as client:
        builds = {}
        try:
            for name, (skill, weapon, offhand) in starters.items():
                bid = client.call("create_build", class_name=name, level=1, name=f"basic-{name}")["build_id"]
                builds[name] = bid
                client.call("set_config", build_id=bid, config=config)
                for slot, item in (("Weapon 1", weapon), ("Weapon 2", offhand),
                                   ("Flask 1", "Lesser Life Flask"), ("Flask 2", "Lesser Mana Flask")):
                    if not item:
                        continue
                    implicit = "1\nAdds 1 to 3 Physical Damage to Attacks" if item == "Broadhead Quiver" else "0"
                    client.call("equip_item", build_id=bid, slot_name=slot,
                                raw_text=f"Rarity: NORMAL\n{item}\nItem Level: 1\nImplicits: {implicit}")
                client.call("set_skill_group", build_id=bid, gems=[dict(name=skill, level=1)], set_as_main=True)
            yield client, builds
        finally:
            for bid in builds.values():
                client.call("delete_session", build_id=bid)


def _snapshot(client: Any, bid: str) -> tuple[dict, list]:
    stats = client.call("get_stats", build_id=bid)["stats"]
    return ({k: stats[k] for k in ("offense", "defense", "equipment", "skills")},
            sorted(client.call("list_sessions")["build_ids"]))


SCENARIO = {"kind": "boss", "target_life": 300, "seconds": 60, "active_seconds": 4, "period_seconds": 4}


def test_live_shroud_clock_and_dagger_stab_on_the_same_copy(pob) -> None:
    client, builds = pob
    bid = builds["Shadow"]
    before = _snapshot(client, bid)
    rows = client.call("skill_windows", build_id=bid, main_only=True)["rows"]
    raw = next(r for r in rows if r["skill"] == "Shroud")
    assert raw["action_time"] == pytest.approx(9.009) and raw["cast_rate"] == pytest.approx(1.48)
    off = forecast(client, bid, SCENARIO, trials=2, trace_limit=40)
    on = forecast(client, bid, {**SCENARIO, "use_basic_attack": True}, trials=2, trace_limit=200)
    assert _snapshot(client, bid) == before  # the build and the session list are untouched
    for res in (off, on):
        p = res["profile"]
        assert p["skill"] == "Shroud" and p["cooldown"] == pytest.approx(9.009)
        assert p["action_seconds"] == pytest.approx(1 / 1.48)
        assert p["hit"] == pytest.approx(raw["hit_dps"] / raw["uses_per_second"])
        assert p["mana_cost"] == raw["mana_cost"]
        assert res["measured"]["clock"]["use_seconds"] == pytest.approx(9.009)
    # Uses start one cooldown apart and each takes 1 / CastRate, so the character is free in between.
    mains = [e["t"] for e in off["example"]["trace"] if e["event"] == "main"]
    assert mains[0] == pytest.approx(1 / 1.48, abs=1e-6)
    assert all(b - a == pytest.approx(9.009, abs=1e-6) for a, b in zip(mains, mains[1:]))
    assert off["example"]["cooldown_wait_seconds"] > 0 and off["example"]["basic_attack_seconds"] == 0
    assert "use_basic_attack" not in off["scenario"] and "basic_attack" not in off["profile"]
    basic = on["profile"]["basic_attack"]
    stab = client.call("skill_windows", build_id=bid, group=on["measured"]["basic_attack"]["group"], main_only=True)
    stab = stab["rows"][0]
    assert stab["group_source"] == "Default Attack" and stab["skill"] == "Dagger Stab"
    assert basic == {"skill": "Dagger Stab", "hit": pytest.approx(stab["hit_dps"] / stab["uses_per_second"]),
                     "action_seconds": pytest.approx(stab["action_time"]), "mana_leech": 0.0, "life_leech": 0.0}
    pred = on["prediction"]["basic_attack"]
    assert pred["uses"] > 0 and pred["damage"] > 0
    assert on["alternatives"]["without_basic_attack"] == off["prediction"]
    assert on["prediction"]["elapsed_seconds"] < off["prediction"]["elapsed_seconds"]
    ex = on["example"]
    assert sum(ex[f] for f in TIME_FIELDS) == pytest.approx(ex["elapsed_seconds"], abs=1e-4)
    assert ex["basic_attack_seconds"] == pytest.approx(ex["basic_attack_uses"] * basic["action_seconds"], abs=1e-4)
    json.dumps(on)


def test_live_bow_shot_fills_mana_gaps_and_default_runs_are_unchanged(pob) -> None:
    client, builds = pob
    bid = builds["Ranger"]
    scenario = {**SCENARIO, "use_flasks": False}
    off = forecast(client, bid, scenario, trials=2)
    explicit = forecast(client, bid, {**scenario, "use_basic_attack": False}, trials=2)
    assert off == explicit
    raw = client.call("skill_windows", build_id=bid, main_only=True)["rows"][0]
    p = off["profile"]
    assert p["skill"] == "Lightning Arrow" and p["action_seconds"] == raw["action_time"]
    assert "clock" not in off["measured"] and not p.get("cooldown")
    assert off["prediction"]["mana_wait_seconds"] > 0  # the gap the basic attack can fill
    inputs = scenario_inputs(scenario)
    assert off["prediction"]["damage"] == pytest.approx(
        sum(simulate(p, inputs, seed=i)["damage"] for i in range(2)) / 2, abs=1e-3)
    on = forecast(client, bid, {**scenario, "use_basic_attack": True}, trials=2)
    assert on["profile"]["basic_attack"]["skill"] == "Bow Shot"
    assert on["prediction"]["basic_attack"]["uses"] > 0
    assert on["prediction"]["mana_wait_seconds"] < off["prediction"]["mana_wait_seconds"]
    assert on["alternatives"]["without_basic_attack"] == off["prediction"]
    assert on["prediction"]["damage"] > off["prediction"]["damage"]


@pytest.mark.parametrize("name,match", [
    ("Duelist", "Sword Slash has 4 stat sets"),
    ("Mercenary", "Crossbow Shot cannot be the basic attack: it reloads"),
])
def test_live_ambiguous_or_reloading_default_attacks_are_refused(pob, name: str, match: str) -> None:
    client, builds = pob
    before = _snapshot(client, builds[name])
    with pytest.raises(ValueError, match=match):
        forecast(client, builds[name], {**SCENARIO, "use_basic_attack": True}, trials=1)
    assert _snapshot(client, builds[name]) == before
    assert "basic_attack" not in forecast(client, builds[name], SCENARIO, trials=1)["profile"]


def test_live_disabled_default_attack_is_refused(pob) -> None:
    client, builds = pob
    root = ET.fromstring(client.call("get_session_xml", build_id=builds["Shadow"])["xml"])
    attack, = root.findall(".//Skill[@source='Default Attack'][@slot='Weapon 1']")
    attack.set("enabled", "false")
    off = ET.tostring(root, encoding="unicode")
    bid = client.call("import_build", code_or_xml=off, name="basic-profile-disabled")["build_id"]
    try:
        with pytest.raises(ValueError, match="enabled default attack for weapon set 1, found none"):
            ep.measure_profile(client, bid, enemy="Boss", with_basic_attack=True)
        assert ep.measure_profile(client, bid, enemy="Boss")["profile"]["action_seconds"] == pytest.approx(1 / 1.48)
    finally:
        client.call("delete_session", build_id=bid)
