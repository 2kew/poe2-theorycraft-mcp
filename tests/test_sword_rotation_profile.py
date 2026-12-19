"""Bloodied Blade contacts with Sword Slash's plain Strike as the basic attack, from scripted rows and real PoB2."""

from __future__ import annotations

import copy
import json
from contextlib import closing
from typing import Any

import pytest

from poe2_mcp import encounter_profile as ep
from poe2_mcp.encounter import BASIC_ATTACK_FIELDS

CHARGES = {"Power": 0, "Frenzy": 0, "Blood": 5}
SLASH_SETS = ("Strike", "Shockwave", "Blood Wave", "Sand Disk")


# ----- scripted PoB2 ----------------------------------------------------------


def _hand(name: str, damage: float, speed: float) -> dict[str, Any]:
    return {"hand": name, "average_damage": damage, "average_hit": damage * 5, "hit_chance": 20, "speed": speed,
            "time": 1 / speed, "mana_on_hit": 0, "life_on_hit": 0, "es_on_hit": 0}


def _row(skill: str, group: int, *, damage: float, speed: float, dual: bool = False, **kw: Any) -> dict[str, Any]:
    hands = [_hand("MainHand", damage, speed)] + ([_hand("OffHand", damage, speed)] if dual else [])
    base = {"role": "main", "skill": skill, "measured_skill": skill, "group": group, "matches": True,
            "stat_set_index": 1, "stat_set_label": skill, "current": True, "action_time": 1 / speed,
            "cast_rate": speed, "uses_per_second": speed, "repeats": 1, "hit_dps": damage * speed, "dot_dps": 0,
            "impale_dps": 0, "mana_cost": 0, "life_cost": 0, "es_cost": 0, "time_hitting": 1,
            "charges": dict(CHARGES), "support_count": 0, "mana_leech_rate": 0.0, "life_leech_rate": 0.0,
            "hands": hands, "double_hits": False, "shows_average": False, "channelled": False}
    base.update(kw)
    return base


def _slash_rows(group: int = 1, *, selected: str = "Strike", dual: bool = False, **strike: Any) -> list[dict]:
    rows = []
    for i, label in enumerate(SLASH_SETS, 1):
        kw = dict(stat_set_index=i, stat_set_label=label, current=label == selected, group_source="Default Attack",
                  skill_id="MeleeSwordSwordPlayer" if dual else "Melee1HSwordPlayer")
        if label == "Shockwave":
            kw.update(shows_average=True, damage=0.505)
        if label == "Blood Wave":
            kw.update(dot_dps=3.3)
        if label == "Strike":
            kw.update(strike)
        kw.setdefault("damage", 0.37875)
        rows.append(_row("Sword Slash", group, speed=2.015 if dual else 1.55, dual=dual, **kw))
    return rows


def _blade_rows(group: int = 3, *, dual: bool = False, **strikes: Any) -> list[dict]:
    kw = dict(skill_id="ChannelledBloodiedBladePlayer", stat_set_label="Strikes", damage=0.22725, speed=0.7859,
              mana_cost=9, dual=dual)
    kw.update(strikes)
    return [_row("Bloodied Blade", group, **kw),
            _row("Bloodied Blade", group, skill_id="ChannelledBloodiedBladePlayer", stat_set_index=2,
                 stat_set_label="Explosion", current=False, damage=0.2525, speed=0.7859, mana_cost=9, dot_dps=1.55,
                 dual=dual)]


def _parry_rows(group: int = 2, **kw: Any) -> list[dict]:
    base = dict(skill_id="ParrySwordPlayer", group_source="Default Attack", stat_set_label="Parry",
                shows_average=True, cast_rate=None, dual=True)
    base.update(kw)
    return [_row("Parry", group, damage=0.7875, speed=1.4335, **base)]


def _slash_group(index: int = 1, *, dual: bool = False, **kw: Any) -> dict[str, Any]:
    base = {"index": index, "enabled": True, "slot": "Weapon 1", "weapon_set": 1, "effective_weapon_set": 1,
            "granted": True, "gems": [{"name": "Sword Slash", "enabled": True, "support": False,
                                       "granted_effect_id": "MeleeSwordSwordPlayer" if dual else "Melee1HSwordPlayer",
                                       "stat_set_index": 1, "stat_set_label": "Strike"}]}
    base.update(kw)
    return base


def _parry_group(index: int = 2, **gem: Any) -> dict[str, Any]:
    g = {"name": "Parry", "enabled": True, "support": False, "granted_effect_id": "ParrySwordPlayer",
         "stat_set_index": 1, "stat_set_label": "Parry"}
    g.update(gem)
    return {"index": index, "enabled": True, "slot": "Weapon 1", "weapon_set": 1, "effective_weapon_set": 1,
            "granted": True, "gems": [g]}


def _blade_group(index: int = 3) -> dict[str, Any]:
    return {"index": index, "enabled": True, "weapon_set": None, "effective_weapon_set": 1, "is_main": True,
            "gems": [{"name": "Bloodied Blade", "enabled": True, "support": False,
                      "granted_effect_id": "ChannelledBloodiedBladePlayer"}]}


class Scripted:
    """skill_windows answers per group (the main group by default); every other call is the minimal copy flow."""

    def __init__(self, groups: list[dict[str, Any]], rows: dict[int, list[dict]], main_group: int = 3, *,
                 leech: float = 0.0) -> None:
        self.groups, self.rows, self.main_group, self.calls = groups, rows, main_group, []
        self.stats = {
            "offense": {"main_skill_name": "Bloodied Blade", "combined_dps": 1.0, "main_skill_stat_set_index": 1,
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
            return {"main_group": self.main_group, "rows": copy.deepcopy(self.rows[params.get("group", self.main_group)]),
                    "flasks": []}
        raise AssertionError(f"unexpected action {action}")


def _client(*, dual: bool = False, parry: bool | None = None, slash: list[dict] | None = None,
            slash_group: dict | None = None, extra: tuple = (), blade: list[dict] | None = None, **kw: Any) -> Scripted:
    parry = dual if parry is None else parry
    groups = [slash_group or _slash_group(dual=dual), _blade_group()]
    rows = {1: slash if slash is not None else _slash_rows(dual=dual), 3: blade or _blade_rows(dual=dual)}
    if parry:
        groups.insert(1, _parry_group())
        rows[2] = _parry_rows()
    for group, group_rows in extra:
        groups.append(group)
        rows[group["index"]] = group_rows
    return Scripted(groups, rows, **kw)


def _measure(client: Scripted, **kw: Any) -> dict[str, Any]:
    return ep.measure_profile(client, "orig", enemy="Boss", **kw)


def _paired(client: Scripted, contacts: int = 2) -> dict[str, Any]:
    return _measure(client, with_basic_attack=True, bloodied_blade_contacts=contacts)


def _refused(client: Scripted, match: str, **kw: Any) -> None:
    with pytest.raises(ValueError, match=match):
        _measure(client, **kw)
    assert client.calls[-1] == ("delete_session", {"build_id": "copy"})


# ----- the paired profile ------------------------------------------------------


@pytest.mark.parametrize("dual,contacts", [(False, 1), (False, 2), (True, 2), (True, 3)])
def test_strike_is_the_basic_attack_beside_counted_contacts(dual: bool, contacts: int) -> None:
    alone = _measure(_client(dual=dual), bloodied_blade_contacts=contacts)
    res = _paired(_client(dual=dual), contacts)
    p, basic, read = res["profile"], res["profile"]["basic_attack"], res["measured"]["basic_attack"]
    # The Bloodied Blade press is exactly the contacts-only reading: same hit, time and cost, counted once.
    for key in ("skill", "hit", "action_seconds", "mana_cost", "life_cost", "mana_leech", "life_leech"):
        assert p[key] == alone["profile"][key], key
    assert p["hit"] == pytest.approx(0.22725 * contacts) and p["mana_cost"] == 9
    assert res["measured"]["bloodied_blade"] == alone["measured"]["bloodied_blade"]
    # The basic attack is the selected Strike: the mean of its hands, never summed, with its own time and no cost.
    speed = 2.015 if dual else 1.55
    assert set(basic) == set(BASIC_ATTACK_FIELDS)
    assert basic["skill"] == "Sword Slash" and basic["hit"] == pytest.approx(0.37875)
    assert basic["action_seconds"] == pytest.approx(1 / speed) != p["action_seconds"]
    assert basic["mana_leech"] == 0 and basic["life_leech"] == 0
    assert read["stat_set_label"] == "Strike" and read["weapon_set"] == 1 and read["group"] == 1
    assert read["skill_id"] == ("MeleeSwordSwordPlayer" if dual else "Melee1HSwordPlayer")
    assert len(read["hands"]) == (2 if dual else 1)
    assert read["parry_groups_ignored"] == ([{"group": 2, "skill_id": "ParrySwordPlayer"}] if dual else [])
    warning = next(w for w in res["warnings"] if w.startswith("Bloodied Blade with a basic attack"))
    assert "Shockwave, Blood Wave, Sand Disk" in warning and "own PoB2 time and cost" in warning
    assert ("Parry" in warning) is dual
    assert any("scenario hypothesis" in w for w in res["warnings"])
    assert any("(hypothesis)" in a for a in res["assumptions"])
    assert any(a.startswith("Basic attack Sword Slash") for a in res["assumptions"])
    assert any("PoB2's Parry (ParrySwordPlayer)" in a for a in res["assumptions"]) is dual
    assert any(a == "No direct damage is included from Parry." for a in res["assumptions"]) is dual
    json.dumps(res)


def test_only_the_selected_strike_is_read_and_each_group_once() -> None:
    client = _client(dual=True)
    _paired(client)
    windows = [p for a, p in client.calls if a == "skill_windows" and p.get("group") is not None]
    assert sorted(p["group"] for p in windows) == [1, 2]  # Sword Slash and Parry identities, each read once


def test_paths_without_both_options_are_unchanged() -> None:
    # A basic attack without contacts still refuses Sword Slash's four stat sets, and Parry stays ambiguous.
    _refused(_client(), "has 4 stat sets", with_basic_attack=True)
    _refused(_client(dual=True), "More than one enabled default attack", with_basic_attack=True)
    # Contacts alone carry no basic attack.
    res = _measure(_client(dual=True), bloodied_blade_contacts=2)
    assert "basic_attack" not in res["profile"] and "basic_attack" not in res["measured"]
    with pytest.raises(ValueError, match="Viper's Bite"):
        _measure(_client(), bloodied_blade_contacts=2, with_bite=True)


# ----- refusals ------------------------------------------------------------------


@pytest.mark.parametrize("rows,match", [
    (_slash_rows(selected="Shockwave"), "selected as Shockwave, a stance variant"),
    (_slash_rows(selected="Sand Disk"), "selected as Sand Disk"),
    (_slash_rows(support_count=1), "supports"),
    (_slash_rows(repeats=2), "repeats"),
    (_slash_rows(double_hits=True), "combines or doubles"),
    (_slash_rows(hit_dps=0.37875 * 1.55 * 2), "not the mean of its hands"),
    (_slash_rows()[:3], "four known stat sets"),
    (_slash_rows(measured_skill="Dagger Stab"), "four known stat sets"),
    (_slash_rows(mana_cost=4), "it costs mana"),
    (_slash_rows(triggered=True), "it is triggered"),
    (_slash_rows(cooldown=1.0), "cooldown"),
    (_slash_rows(cast_rate=1.0), "attack time is not one attack per use"),
    (_slash_rows(mana_leech_rate=None), "no leech reading"),
    (_slash_rows(dot_dps=1.0), "damage over time"),
    (_slash_rows(charges={"Frenzy": 1}), "charges"),
])
def test_unsuitable_sword_slash_strikes_are_refused(rows: list[dict], match: str) -> None:
    _refused(_client(slash=rows), match, with_basic_attack=True, bloodied_blade_contacts=2)


@pytest.mark.parametrize("gem,match", [
    (dict(granted_effect_id="MeleeSwordSwordPlayer"), "does not confirm"),
    (dict(stat_set_label="Shockwave"), "does not confirm"),
    (dict(stat_set_index=2), "does not confirm"),
])
def test_group_identity_must_agree_with_the_selected_strike(gem: dict, match: str) -> None:
    group = _slash_group()
    group["gems"][0].update(gem)
    _refused(_client(slash_group=group), match, with_basic_attack=True, bloodied_blade_contacts=2)


def test_group_and_weapon_set_refusals() -> None:
    kw = dict(with_basic_attack=True, bloodied_blade_contacts=2)
    _refused(_client(slash_group=_slash_group(enabled=False)), "found none", **kw)
    _refused(_client(slash_group=_slash_group(weapon_set=2, effective_weapon_set=2)), "only on another weapon set", **kw)
    two = _slash_group(gems=_slash_group()["gems"] + [{"name": "Martial Tempo", "enabled": True, "support": True}])
    _refused(_client(slash_group=two), "must hold only its own attack", **kw)
    # A plain default attack that is not Sword Slash is not accepted here.
    stab = [_row("Dagger Stab", 1, damage=0.4, speed=2.0, group_source="Default Attack",
                 skill_id="MeleeDaggerPlayer")]
    stab_group = _slash_group(gems=[{"name": "Dagger Stab", "enabled": True, "support": False,
                                     "granted_effect_id": "MeleeDaggerPlayer"}])
    _refused(_client(slash=stab, slash_group=stab_group), "plain weapon-granted Sword Slash Strike", **kw)
    # A second Sword Slash on the same set is ambiguous.
    extra = (_slash_group(4), _slash_rows(4))
    _refused(_client(extra=(extra,)), "More than one enabled default attack", **kw)
    # The Bloodied Blade guards still hold.
    _refused(_client(leech=0.3), "PoB2 shows leech", **kw)
    _refused(_client(blade=_blade_rows(support_count=1)), "supports are applied", **kw)
    _refused(_client(), "at most 2 with one sword", with_basic_attack=True, bloodied_blade_contacts=3)


@pytest.mark.parametrize("gem,rows", [
    (dict(granted_effect_id="ParryShieldSomething"), dict(skill_id="ParryShieldSomething")),
    (dict(name="Riposte"), {}),
    (dict(granted_effect_id="ParryPlayer"), {}),  # the group and its row disagree
    ({}, dict(measured_skill="Sword Slash")),
    ({}, dict(stat_set_label="Counter")),
    ({}, dict(group_source=None, skill="Parry")),
])
def test_parry_is_set_aside_only_when_pob2_proves_it(gem: dict, rows: dict) -> None:
    client = _client(dual=True)
    client.groups[1]["gems"][0].update(gem)
    client.rows[2][0].update(rows)
    if rows.get("group_source", "Default Attack") is None:
        # Not a default attack at all: it is not a candidate, so the Strike is still the only one.
        assert _paired(client)["measured"]["basic_attack"]["parry_groups_ignored"] == []
        return
    _refused(client, "More than one enabled default attack", with_basic_attack=True, bloodied_blade_contacts=2)


def test_parry_with_extra_stat_sets_or_not_granted_is_not_set_aside() -> None:
    client = _client(dual=True)
    client.rows[2].append(dict(client.rows[2][0], stat_set_index=2, current=False))
    _refused(client, "More than one enabled default attack", with_basic_attack=True, bloodied_blade_contacts=2)
    client = _client(dual=True)
    client.groups[1]["granted"] = None  # not read as a default attack at all
    assert _paired(client)["measured"]["basic_attack"]["parry_groups_ignored"] == []


# ----- real PoB2 ------------------------------------------------------------------


@pytest.fixture(scope="module")
def pob():
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        builds = {}
        try:
            for name, offhand, gem in (("slash1", None, None), ("slash2", "Shortsword", None),
                                       ("blade1", None, "Bloodied Blade"), ("blade2", "Shortsword", "Bloodied Blade")):
                bid = client.call("create_build", class_name="Duelist", level=1, name=f"paired-{name}")["build_id"]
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


@pytest.mark.parametrize("name,contacts,hands", [("blade1", 2, 1), ("blade2", 3, 2)])
def test_live_paired_profile_on_one_and_two_swords(pob, name: str, contacts: int, hands: int) -> None:
    client, builds = pob
    bid = builds[name]
    before = _snapshot(client, bid)
    alone = ep.measure_profile(client, bid, enemy="Boss", bloodied_blade_contacts=contacts)
    res = ep.measure_profile(client, bid, enemy="Boss", with_basic_attack=True, bloodied_blade_contacts=contacts)
    # Sword Slash measured as the main skill on matching weapons, without Bloodied Blade.
    slash = ep.measure_profile(client, builds[name.replace("blade", "slash")], enemy="Boss")
    assert _snapshot(client, bid) == before  # the build and the session list are untouched

    p, basic, read = res["profile"], res["profile"]["basic_attack"], res["measured"]["basic_attack"]
    for key in ("skill", "hit", "action_seconds", "mana_cost", "life_cost", "mana_leech", "life_leech"):
        assert p[key] == alone["profile"][key], key
    assert res["measured"]["bloodied_blade"] == alone["measured"]["bloodied_blade"]
    assert p["hit"] == pytest.approx(res["measured"]["bloodied_blade"]["hit_per_contact"] * contacts)
    assert p["mana_cost"] == 9

    # Same damage and time as Sword Slash's own plain Strike, averaged over the hands and never doubled.
    assert set(basic) == set(BASIC_ATTACK_FIELDS) and basic["skill"] == "Sword Slash"
    assert basic["hit"] == pytest.approx(slash["profile"]["hit"]) and basic["hit"] > 0
    assert basic["action_seconds"] == pytest.approx(slash["profile"]["action_seconds"])
    assert slash["profile"]["mana_cost"] == 0
    assert len(read["hands"]) == hands
    assert basic["hit"] == pytest.approx(sum(h["average_damage"] for h in read["hands"]) / hands)
    assert basic["hit"] == pytest.approx(read["hit_dps"] / read["uses_per_second"])
    assert read["stat_set_label"] == "Strike" and read["weapon_set"] == 1
    assert read["skill_id"] == ("MeleeSwordSwordPlayer" if hands == 2 else "Melee1HSwordPlayer")
    strike = next(r for r in client.call("skill_windows", build_id=bid, group=read["group"], main_only=True)["rows"]
                  if r["current"])
    assert strike["stat_set_label"] == "Strike" and strike["skill"] == "Sword Slash"
    assert basic["action_seconds"] == pytest.approx(strike["action_time"])
    parried = read["parry_groups_ignored"]
    if hands == 2:
        assert [g["skill_id"] for g in parried] == ["ParrySwordPlayer"]
    else:
        assert parried == []
    assert any(w.startswith("Bloodied Blade with a basic attack") for w in res["warnings"])

    # Neither option alone changes: a basic attack without contacts is still refused on these builds.
    match = "More than one enabled default attack" if hands == 2 else "has 4 stat sets"
    with pytest.raises(ValueError, match=match):
        ep.measure_profile(client, bid, enemy="Boss", with_basic_attack=True)
    assert _snapshot(client, bid) == before
    json.dumps(res)
