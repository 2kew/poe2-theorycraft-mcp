"""Sword Slash as the main skill and the Bloodied Blade contacts hypothesis, from scripted rows and from real PoB2."""

from __future__ import annotations

import copy
import json
from contextlib import closing
from typing import Any

import pytest

from poe2_mcp import encounter_profile as ep
from poe2_mcp.encounter import simulate
from poe2_mcp.encounter_runner import forecast, scenario_inputs

CHARGES = {"Power": 0, "Frenzy": 0, "Blood": 5}
SWORD_ID = "Melee1HSwordPlayer"


# ----- scripted PoB2 ----------------------------------------------------------


def _hand(name: str, damage: float, speed: float) -> dict[str, Any]:
    return {"hand": name, "average_damage": damage, "average_hit": damage * 5, "hit_chance": 20, "speed": speed,
            "time": 1 / speed, "mana_on_hit": 0, "life_on_hit": 0, "es_on_hit": 0}


def _row(skill: str, group: int, *, damage: float = 0.5, speed: float = 2.0, dual: bool = False,
         **kw: Any) -> dict[str, Any]:
    hands = [_hand("MainHand", damage, speed)] + ([_hand("OffHand", damage, speed)] if dual else [])
    base = {"role": "main", "skill": skill, "measured_skill": skill, "group": group, "matches": True,
            "stat_set_index": 1, "stat_set_label": skill, "current": True, "action_time": 1 / speed,
            "cast_rate": speed, "uses_per_second": speed, "repeats": 1, "hit_dps": damage * speed, "dot_dps": 0,
            "impale_dps": 0, "mana_cost": 0, "life_cost": 0, "es_cost": 0, "time_hitting": 1,
            "charges": dict(CHARGES), "support_count": 0, "mana_leech_rate": 0.0, "life_leech_rate": 0.0,
            "hands": hands, "double_hits": False, "shows_average": False, "channelled": False}
    base.update(kw)
    return base


def _slash_rows(selected: str = "Strike", dual: bool = False, **strike: Any) -> list[dict[str, Any]]:
    rows = []
    for i, label in enumerate(("Strike", "Shockwave", "Blood Wave", "Sand Disk"), 1):
        kw = dict(stat_set_index=i, stat_set_label=label, current=label == selected, group_source="Default Attack",
                  skill_id="MeleeSwordSwordPlayer" if dual else SWORD_ID)
        if label == "Shockwave":
            kw.update(shows_average=True, damage=0.6)
        if label == "Blood Wave":
            kw.update(dot_dps=3.3)
        if label == "Strike":
            kw.update(strike)
        rows.append(_row("Sword Slash", 1, dual=dual, **kw))
    return rows


def _blade_rows(*, dual: bool = False, explosion: bool = True, **strikes: Any) -> list[dict[str, Any]]:
    kw = dict(skill_id="ChannelledBloodiedBladePlayer", stat_set_label="Strikes", damage=0.22725,
              speed=0.7859, mana_cost=9, dual=dual)
    kw.update(strikes)
    rows = [_row("Bloodied Blade", 2, **kw)]
    if explosion:
        rows.append(_row("Bloodied Blade", 2, skill_id="ChannelledBloodiedBladePlayer", stat_set_index=2,
                         stat_set_label="Explosion", current=False, damage=0.2525, speed=0.7859, mana_cost=9,
                         dot_dps=1.55, dual=dual))
    return rows


def _slash_group(**kw: Any) -> dict[str, Any]:
    base = {"index": 1, "enabled": True, "slot": "Weapon 1", "weapon_set": 1, "effective_weapon_set": 1,
            "granted": True, "gems": [{"name": "Sword Slash", "enabled": True}]}
    base.update(kw)
    return base


def _blade_group() -> dict[str, Any]:
    return {"index": 2, "enabled": True, "weapon_set": None, "effective_weapon_set": 1, "is_main": True,
            "gems": [{"name": "Bloodied Blade", "enabled": True}]}


class Scripted:
    """skill_windows answers for the main group; every other call is the minimal copy flow."""

    def __init__(self, skill: str, groups: list[dict[str, Any]], rows: list[dict[str, Any]], main_group: int, *,
                 leech: float = 0.0) -> None:
        self.skill, self.groups, self.rows, self.main_group, self.calls = skill, groups, rows, main_group, []
        self.stats = {
            "offense": {"main_skill_name": skill, "combined_dps": 1.0, "main_skill_stat_set_index": 1,
                        "enemy": "Boss"},
            "defense": {"life_unreserved": 60, "mana_unreserved": 56, "energy_shield": 0, "net_mana_regen": 2.2,
                        "net_life_regen": 0, "mana_leech_rate": leech, "life_leech_rate": 0,
                        "phys_max_hit": 80, "block_chance": 0},
            "skills": groups, "equipment": {}, "warnings": [],
        }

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
            assert params.get("group", self.main_group) == self.main_group, params
            return {"main_group": self.main_group, "rows": copy.deepcopy(self.rows), "flasks": []}
        raise AssertionError(f"unexpected action {action}")


def _slash(rows=None, group=None) -> Scripted:
    return Scripted("Sword Slash", [group or _slash_group()], rows or _slash_rows(), 1)


def _blade(rows=None, **kw: Any) -> Scripted:
    return Scripted("Bloodied Blade", [_slash_group(), _blade_group()], rows or _blade_rows(), 2, **kw)


def _measure(client: Scripted, **kw: Any) -> dict[str, Any]:
    return ep.measure_profile(client, "orig", enemy="Boss", **kw)


def _refused(client: Scripted, match: str, **kw: Any) -> None:
    with pytest.raises(ValueError, match=match):
        _measure(client, **kw)
    assert client.calls[-1] == ("delete_session", {"build_id": "copy"})


# ----- Sword Slash as the main skill -------------------------------------------


@pytest.mark.parametrize("dual", [False, True])
def test_selected_plain_strike_is_the_profiled_hit_and_the_stance_variants_are_left_out(dual: bool) -> None:
    res = _measure(_slash(_slash_rows(dual=dual), _slash_group()))
    p = res["profile"]
    assert p["skill"] == "Sword Slash" and p["hit"] == pytest.approx(0.5) and p["action_seconds"] == 0.5
    assert p["mana_cost"] == 0 and "basic_attack" not in p
    assert res["measured"]["hit"]["stat_set_label"] == "Strike"
    assert any("selected plain Strike" in a for a in res["assumptions"])
    assert any("Shockwave, Blood Wave, Sand Disk" in w for w in res["warnings"])
    assert "bloodied_blade" not in res["measured"]


@pytest.mark.parametrize("change,match", [
    (dict(selected="Shockwave"), "selected as Shockwave, a stance variant"),
    (dict(selected="Blood Wave"), "selected as Blood Wave"),
    (dict(charges={"Frenzy": 1}), "still counts charges"),
    (dict(support_count=1), "supports"),
    (dict(repeats=2), "repeats"),
    (dict(shows_average=True), "shows average damage"),  # the generic guards still hold for the Strike
    (dict(triggered=True), "triggered"),
    (dict(mana_cost=0, hit_dps=2.0), "not the mean of its hands"),  # double-counted hands
    (dict(double_hits=True), "combines or doubles"),
])
def test_unsuitable_sword_slash_strikes_are_refused(change: dict[str, Any], match: str) -> None:
    selected = change.pop("selected", "Strike")
    _refused(_slash(_slash_rows(selected, **change)), match)


def test_sword_slash_identities_must_all_verify() -> None:
    rows = _slash_rows()
    _refused(_slash(rows[:3]), "four known stat sets")
    odd = copy.deepcopy(rows)
    odd[2]["skill_id"] = "SomethingElse"
    _refused(_slash(odd), "four known stat sets")
    _refused(_slash(rows, _slash_group(granted=False)), "four known stat sets")
    _refused(_slash(rows, _slash_group(gems=[{"name": "Sword Slash"}, {"name": "Martial Tempo", "support": True}])),
             "four known stat sets")
    moved = copy.deepcopy(rows)
    moved[0]["group_source"] = None
    _refused(_slash(moved), "four known stat sets")


def test_sword_slash_main_beside_its_own_basic_attack_is_refused() -> None:
    _refused(_slash(), "enabled default attack for weapon set 1, found none", with_basic_attack=True)


# ----- Bloodied Blade contacts ----------------------------------------------------


def test_bloodied_blade_default_keeps_one_hit_and_warns_that_it_likely_undercounts() -> None:
    res = _measure(_blade())
    p = res["profile"]
    assert p["hit"] == pytest.approx(0.22725) and p["mana_cost"] == 9
    assert p["action_seconds"] == pytest.approx(1 / 0.7859)
    assert ep.BLOODIED_BLADE_OMITTED in res["warnings"]
    assert "bloodied_blade" not in res["measured"]


@pytest.mark.parametrize("dual,contacts", [(False, 1), (False, 2), (True, 2), (True, 3)])
def test_contacts_multiply_the_averaged_hit_once_per_press_and_keep_cost_and_time(dual: bool, contacts: int) -> None:
    base = _measure(_blade(_blade_rows(dual=dual)))["profile"]
    res = _measure(_blade(_blade_rows(dual=dual)), bloodied_blade_contacts=contacts)
    p, blade = res["profile"], res["measured"]["bloodied_blade"]
    # The hands are averaged, never summed: dual wielding does not double the per-contact hit.
    assert blade["hit_per_contact"] == pytest.approx(0.22725) == pytest.approx(blade["pob2_hit_per_use"])
    assert p["hit"] == pytest.approx(0.22725 * contacts) == pytest.approx(blade["hit_per_press"])
    assert p["action_seconds"] == base["action_seconds"] and p["mana_cost"] == base["mana_cost"] == 9
    assert blade["contacts"] == contacts and blade["dual_wielding"] is dual and len(blade["hands"]) == (2 if dual else 1)
    assert any("(hypothesis)" in a and "Parry" in a for a in res["assumptions"])
    assert any("scenario hypothesis" in w for w in res["warnings"])
    assert ep.BLOODIED_BLADE_OMITTED not in res["warnings"]
    assert any("Explosion" in w for w in res["warnings"])  # the other stat set is left out, not added


@pytest.mark.parametrize("rows,match,kw", [
    (_blade_rows(), "at most 2 with one sword", {}),
    (_blade_rows(support_count=1), "supports are applied", {}),
    (_blade_rows(repeats=2), "it repeats", {}),
    (_blade_rows(mana_leech_rate=0.4), "leeches mana", {}),
    (_blade_rows(dot_dps=1.0), "damage over time", {}),
    (_blade_rows(dot_dps=0.00001), "it deals damage over time", {}),
    (_blade_rows(impale_dps=1.0), "Impale", {}),
    (_blade_rows(charges={"Frenzy": 1}), "charges", {}),
    (_blade_rows(double_hits=True), "combines or doubles", {}),
    (_blade_rows(hit_dps=0.22725 * 0.7859 * 2), "not the mean of its hands", {}),
    (_blade_rows(stat_set_label="Strike"), "Strikes stat set selected", {}),
    (_blade_rows(skill_id="SomethingElse"), "ChannelledBloodiedBladePlayer", {}),
])
def test_unclean_bloodied_blade_contacts_are_refused(rows, match: str, kw: dict) -> None:
    contacts = 3 if match.startswith("at most") else 2
    _refused(_blade(rows, **kw), match, bloodied_blade_contacts=contacts)


def test_gain_on_hit_unequal_hands_leech_and_other_stat_sets_are_refused() -> None:
    gain = _blade_rows()
    gain[0]["hands"][0]["mana_on_hit"] = 1
    _refused(_blade(gain), "gains mana on hit", bloodied_blade_contacts=2)
    uneven = _blade_rows(dual=True)
    uneven[0]["hands"][1].update(average_damage=0.3)
    uneven[0]["hit_dps"] = (0.22725 + 0.3) / 2 * 0.7859
    _refused(_blade(uneven), "equal main hand and off hand", bloodied_blade_contacts=2)
    slow = _blade_rows(dual=True)
    slow[0]["hands"][1].update(speed=0.5)
    _refused(_blade(slow), "equal main hand and off hand", bloodied_blade_contacts=2)
    _refused(_blade(leech=0.3), "PoB2 shows leech", bloodied_blade_contacts=2)
    extra = _blade_rows()
    extra.append(dict(extra[1], stat_set_index=3, stat_set_label="Gore Burst"))
    _refused(_blade(extra), "Strikes stat set selected", bloodied_blade_contacts=2)


@pytest.mark.parametrize("value", [0, 4, True, 2.0, "2"])
def test_contacts_argument_is_strict(value: Any) -> None:
    with pytest.raises(ValueError, match="integer from 1 to 3"):
        _measure(_blade(), bloodied_blade_contacts=value)


def test_contacts_need_bloodied_blade_and_cannot_use_bite() -> None:
    _refused(_slash(), "requires Bloodied Blade", bloodied_blade_contacts=2)
    with pytest.raises(ValueError, match="cannot be combined"):
        _measure(_blade(), bloodied_blade_contacts=2, with_bite=True)


def test_scenario_option_is_strict_and_absent_from_the_echo_when_omitted() -> None:
    base = {"kind": "boss", "target_life": 100}
    assert "bloodied_blade_contacts" not in scenario_inputs(base)
    assert "bloodied_blade_contacts" not in scenario_inputs({**base, "bloodied_blade_contacts": None})
    assert scenario_inputs({**base, "bloodied_blade_contacts": 3})["bloodied_blade_contacts"] == 3
    for bad in (0, 4, True, 2.0, "2"):
        with pytest.raises(ValueError):
            scenario_inputs({**base, "bloodied_blade_contacts": bad})
    assert scenario_inputs(dict(base, bloodied_blade_contacts=2, use_basic_attack=True))["use_basic_attack"]
    with pytest.raises(ValueError, match="bloodied_blade_contacts cannot be combined"):
        scenario_inputs(dict(base, bloodied_blade_contacts=2, bite_after_stabs=2))


def _fixture(hit: float) -> dict[str, Any]:
    return dict(skill="Bloodied Blade", hit=hit, action_seconds=1 / 0.7859, mana_cost=9, life_cost=0, mana=56,
                life=60, energy_shield=0, mana_regen=2.2, life_regen=0, mana_leech=0, life_leech=0, phys_max_hit=80,
                block_chance=0)


def test_forecast_passes_contacts_only_when_set_and_counts_them_per_completed_press(monkeypatch) -> None:
    calls = []

    def measured(client, build_id, **kw):
        calls.append(kw)
        n = kw.get("bloodied_blade_contacts", 1)
        return {"profile": _fixture(0.22725 * n), "assumptions": [], "warnings": [],
                "measured": {"bloodied_blade": {"contacts": n}} if "bloodied_blade_contacts" in kw else {}}

    monkeypatch.setattr(ep, "measure_profile", measured)
    scenario = {"kind": "boss", "target_life": 1e9, "seconds": 30, "active_seconds": 4, "period_seconds": 4,
                "use_flasks": False}
    off = forecast(None, "b", scenario, trials=2, trace_limit=200)
    on = forecast(None, "b", {**scenario, "bloodied_blade_contacts": 2}, trials=2, trace_limit=200)
    assert calls == [{"enemy": "Boss"}, {"enemy": "Boss", "bloodied_blade_contacts": 2}]
    assert "bloodied_blade_contacts" not in off["scenario"] and on["scenario"]["bloodied_blade_contacts"] == 2
    # Same presses at the same times, each costing the same mana; only damage per press doubles.
    press = lambda res: [e["t"] for e in res["example"]["trace"] if e["event"] == "main"]
    assert press(on) == press(off) and press(on)
    assert on["prediction"]["damage"] == pytest.approx(2 * off["prediction"]["damage"], abs=2e-4)
    assert on["prediction"]["mana_wait_seconds"] == off["prediction"]["mana_wait_seconds"]

    def unconfirmed(client, build_id, **kw):
        return {"profile": _fixture(0.5), "assumptions": [], "warnings": [], "measured": {}}

    monkeypatch.setattr(ep, "measure_profile", unconfirmed)
    with pytest.raises(ValueError, match="did not confirm the requested Bloodied Blade contacts"):
        forecast(None, "b", {**scenario, "bloodied_blade_contacts": 2}, trials=1)
    with pytest.raises(ValueError, match="combo"):
        forecast(None, "b", {**scenario, "bloodied_blade_contacts": 2}, trials=1, combo=dict(
            shock_chance=0.1, shock_seconds=1, builder_seconds=1, builder_hit=1, builder_mana_cost=0,
            builder_life_cost=0, extra_hit=1))


def test_engine_counts_one_grouped_hit_per_completed_press() -> None:
    inputs = scenario_inputs({"kind": "boss", "target_life": 1e9, "seconds": 20, "active_seconds": 4,
                              "period_seconds": 4, "use_flasks": False})
    one, two = simulate(_fixture(0.3), inputs, seed=0), simulate(_fixture(0.6), inputs, seed=0)
    assert two["damage"] == pytest.approx(2 * one["damage"]) and one["damage"] > 0
    assert two["elapsed_seconds"] == one["elapsed_seconds"]


def test_pacing_alternatives_keep_starts_and_real_cooldown(monkeypatch):
    def measured(client, build_id, **kwargs):
        p = dict(_fixture(12), cooldown=2)
        if kwargs.get("with_basic_attack"):
            p["basic_attack"] = dict(skill="Sword Slash", hit=7, action_seconds=0.5, mana_leech=0, life_leech=0)
        return dict(profile=p, measured={"bloodied_blade": {"contacts": 3}})

    monkeypatch.setattr(ep, "measure_profile", measured)
    main = dict(target_life=1e5, seconds=35, active_seconds=4, period_seconds=4,
                start_life=35, start_mana=1, bloodied_blade_contacts=3)
    both = dict(main, use_basic_attack=True)
    paced = forecast(None, "b", dict(both, pace_main_by_mana=True), trials=2)
    assert paced["start_resources"]["life"] == 35
    assert paced["alternatives"]["without_basic_attack"] == forecast(None, "b", main, trials=2)["prediction"]
    assert paced["alternatives"]["without_pacing"] == forecast(None, "b", both, trials=2)["prediction"]
    assert paced["prediction"]["main_spacing_seconds"] == pytest.approx(9 / 2.2)
    assert paced["profile"]["cooldown"] == 2


@pytest.mark.parametrize("bad", [1, "true", None, 1.0])
def test_pacing_requires_a_boolean_and_a_basic_attack(bad):
    base = dict(target_life=500)
    with pytest.raises(ValueError, match="pace_main_by_mana"):
        scenario_inputs(dict(base, use_basic_attack=True, pace_main_by_mana=bad))
    with pytest.raises(ValueError, match="requires use_basic_attack"):
        scenario_inputs(dict(base, pace_main_by_mana=True))
    assert scenario_inputs(base) == scenario_inputs(dict(base, pace_main_by_mana=False))


# ----- real PoB2 ------------------------------------------------------------------


def test_live_mana_paced_slashes_keep_the_real_cooldown_and_reproduce_both_alternatives(pob):
    client, ids = pob
    bid = ids["blade2"]
    one = dict(target_life=10000, seconds=30, bloodied_blade_contacts=3, start_life=40,
               incoming_hit=4, incoming_interval=2, dodge_chance=0.45)
    both = dict(one, use_basic_attack=True)
    settings = dict(both, pace_main_by_mana=True)
    kw = dict(trials=3, seed=6, trace_limit=100)
    before = _snapshot(client, bid)
    result = forecast(client, bid, settings, **kw)
    ordinary = forecast(client, bid, both, **kw)
    alone = forecast(client, bid, one, **kw)
    assert result["profile"] == ordinary["profile"]
    assert result["profile"]["cooldown"] == alone["profile"]["cooldown"] == 0
    assert result["alternatives"]["without_pacing"] == ordinary["prediction"]
    assert result["alternatives"]["without_basic_attack"] == alone["prediction"]
    assert result["prediction"]["basic_attack"]["skill"] == "Sword Slash"
    assert result["prediction"]["basic_attack"]["uses"] > 0
    assert result["prediction"]["main_uses"] < ordinary["prediction"]["main_uses"]
    spacing = result["profile"]["mana_cost"] / result["profile"]["mana_regen"]
    assert result["prediction"]["main_spacing_seconds"] == pytest.approx(spacing)
    assert "main_spacing_seconds" not in ordinary["prediction"]
    assert "without_pacing" not in ordinary["alternatives"]
    assert result["example"]["start_life"] == 40
    times = [e["t"] for e in result["example"]["trace"] if e["event"] == "main"]
    assert len(times) >= 2 and all(b - a >= spacing - 1e-5 for a, b in zip(times, times[1:]))
    assert _snapshot(client, bid) == before


@pytest.fixture(scope="module")
def pob():
    from poe2_mcp.pob_client import PoB2Client

    setups = {
        "slash1": (None, None), "slash2": ("Shortsword", None),
        "blade1": (None, "Bloodied Blade"), "blade2": ("Shortsword", "Bloodied Blade"),
    }
    with closing(PoB2Client()) as client:
        builds = {}
        try:
            for name, (offhand, gem) in setups.items():
                bid = client.call("create_build", class_name="Duelist", level=1, name=f"swords-{name}")["build_id"]
                builds[name] = bid
                for slot, item in (("Weapon 1", "Shortsword"), ("Weapon 2", offhand)):
                    if item:
                        client.call("equip_item", build_id=bid, slot_name=slot,
                                    raw_text=f"Rarity: NORMAL\n{item}\nItem Level: 1\nImplicits: 0")
                if gem:
                    client.call("set_skill_group", build_id=bid, gems=[dict(name=gem, level=1)], set_as_main=True)
            yield client, builds
        finally:
            for bid in builds.values():
                client.call("delete_session", build_id=bid)


def _snapshot(client: Any, bid: str) -> tuple[dict, list]:
    stats = client.call("get_stats", build_id=bid)["stats"]
    return ({k: stats[k] for k in ("offense", "defense", "equipment", "skills")},
            sorted(client.call("list_sessions")["build_ids"]))


SCENARIO = {"kind": "boss", "target_life": 300, "seconds": 60, "active_seconds": 4, "period_seconds": 4,
            "use_flasks": False}


@pytest.mark.parametrize("name,hands", [("slash1", 1), ("slash2", 2)])
def test_live_plain_sword_slash_strike_is_the_main_skill(pob, name: str, hands: int) -> None:
    client, builds = pob
    bid = builds[name]
    before = _snapshot(client, bid)
    rows = client.call("skill_windows", build_id=bid, main_only=True)["rows"]
    strike = next(r for r in rows if r["current"])
    assert [r["stat_set_label"] for r in rows] == ["Strike", "Shockwave", "Blood Wave", "Sand Disk"]
    assert strike["stat_set_label"] == "Strike" and len(strike["hands"]) == hands
    res = forecast(client, bid, SCENARIO, trials=1)
    assert _snapshot(client, bid) == before
    p, read = res["profile"], res["measured"]["hit"]
    assert p["skill"] == "Sword Slash" and p["mana_cost"] == 0 and read["stat_set_label"] == "Strike"
    # Read on the measured copy (boss enemy), so compare with that reading, not the saved build's.
    assert p["hit"] == pytest.approx(read["hit_dps"] / read["uses_per_second"]) and p["hit"] > 0
    assert p["action_seconds"] == pytest.approx(strike["action_time"])
    assert strike["hit_dps"] / strike["uses_per_second"] == pytest.approx(
        sum(h["average_damage"] for h in strike["hands"]) / hands)
    with pytest.raises(ValueError, match="requires Bloodied Blade"):
        forecast(client, bid, {**SCENARIO, "bloodied_blade_contacts": 2}, trials=1)
    assert _snapshot(client, bid) == before


@pytest.mark.parametrize("name,contacts,too_many", [("blade1", 2, 3), ("blade2", 3, None)])
def test_live_bloodied_blade_contacts_on_one_and_two_swords(pob, name: str, contacts: int, too_many) -> None:
    client, builds = pob
    bid = builds[name]
    before = _snapshot(client, bid)
    off = forecast(client, bid, SCENARIO, trials=1)
    on = forecast(client, bid, {**SCENARIO, "bloodied_blade_contacts": contacts}, trials=1)
    assert _snapshot(client, bid) == before  # the build and the session list are untouched
    rows = client.call("skill_windows", build_id=bid, main_only=True)["rows"]
    strikes = next(r for r in rows if r["stat_set_label"] == "Strikes")
    assert strikes["skill_id"] == "ChannelledBloodiedBladePlayer" and strikes["current"]
    per_use = strikes["hit_dps"] / strikes["uses_per_second"]
    mean = sum(h["average_damage"] for h in strikes["hands"]) / len(strikes["hands"])
    assert per_use == pytest.approx(mean)
    assert ep.BLOODIED_BLADE_OMITTED in off["warnings"]
    blade = on["measured"]["bloodied_blade"]
    measured = off["measured"]["hit"]
    assert off["profile"]["hit"] == pytest.approx(measured["hit_dps"] / measured["uses_per_second"])
    assert blade["pob2_hit_per_use"] == pytest.approx(off["profile"]["hit"])
    assert blade["hit_per_contact"] == pytest.approx(
        sum(h["average_damage"] for h in blade["hands"]) / len(blade["hands"]))
    assert on["profile"]["hit"] == pytest.approx(off["profile"]["hit"] * contacts)
    assert on["profile"]["action_seconds"] == off["profile"]["action_seconds"]
    assert on["profile"]["mana_cost"] == off["profile"]["mana_cost"] == strikes["mana_cost"]
    assert blade["contacts"] == contacts and blade["dual_wielding"] is (name == "blade2")
    assert ep.BLOODIED_BLADE_OMITTED not in on["warnings"]
    if too_many:
        with pytest.raises(ValueError, match="at most 2 with one sword"):
            forecast(client, bid, {**SCENARIO, "bloodied_blade_contacts": too_many}, trials=1)
        assert _snapshot(client, bid) == before
    json.dumps(on)
