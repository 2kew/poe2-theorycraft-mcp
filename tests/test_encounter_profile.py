"""Fight profiles measured on a disposable PoB2 copy: what is counted once, what is refused, and that the build is untouched."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import encounter_profile as ep

ROOT = Path(__file__).resolve().parents[1]
GUIDES = {name: ROOT / "guides" / f"fresh-{name}-e19c.guide.json" for name in ("bow", "monk", "dodge")}
REQUIRED = {"skill", "hit", "action_seconds", "mana_cost", "life_cost", "mana", "life", "energy_shield", "mana_regen",
            "life_regen", "mana_leech", "life_leech", "phys_max_hit", "block_chance"}
FLASK_KEYS = {"charges", "capacity", "cost", "recovery", "seconds", "per_kill", "per_second"}

ED = {"role": "main", "skill": "Essence Drain", "group": 1, "matches": True, "action_time": 0.5, "uses_per_second": 2.0,
      "mana_cost": 70, "life_cost": 0, "charges": {"Power": 0, "Blood": 5}}
DESPAIR = {"role": "curse", "skill": "Despair", "group": 3, "matches": True, "stat_set_index": 1, "current": True,
           "action_time": 0.35, "curse_delay": 1.5, "curse_delay_known": True, "duration": 14.0, "hit_dps": 0,
           "dot_dps": 0, "mana_cost": 200, "life_cost": 0}


def _ed_rows(hit_dps: float, dot_dps: float) -> list[dict[str, Any]]:
    return [
        {**ED, "stat_set_index": 1, "stat_set_label": "Projectile", "current": True, "hit_dps": hit_dps, "dot_dps": 0},
        {**ED, "stat_set_index": 2, "stat_set_label": "Damage over Time", "current": False, "hit_dps": 0,
         "dot_dps": dot_dps, "duration": 6.0},
    ]


def _stats(skill: str = "Essence Drain", groups: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "offense": {"main_skill_name": skill, "combined_dps": 1000.0, "main_skill_stat_set_index": 1, "enemy": "Boss",
                    "time_hitting": 1, "minion": None},
        "defense": {"life_unreserved": 1400, "mana_unreserved": 800, "energy_shield": 2000, "net_mana_regen": 160,
                    "net_life_regen": -5, "mana_leech_rate": 12, "life_leech_rate": 30, "phys_max_hit": 4300,
                    "block_chance": 25},
        "skills": groups if groups is not None else [
            {"index": 1, "is_main": True, "enabled": True, "gems": [{"name": skill}]},
            {"index": 2, "enabled": True, "gems": [{"name": "Spellslinger"}]},
            {"index": 3, "enabled": True, "gems": [{"name": "Despair"}]},
        ],
        "equipment": {"Flask 1": {"base_name": "Ultimate Life Flask"}, "Flask 2": {"base_name": "Ultimate Mana Flask"},
                      "Charm 1": {"base_name": "Thawing Charm"}},
        "warnings": [],
    }


def _flask(kind: str, **kw: Any) -> dict[str, Any]:
    base = {"slot": "Flask 1" if kind == "life" else "Flask 2", "kind": kind, "name": f"Ultimate {kind.title()} Flask",
            "base_name": f"Ultimate {kind.title()} Flask", "rarity": "NORMAL", "base_recovery": 900, "base_seconds": 3,
            "recovery": 900.0, "seconds": 3.0, "capacity": 75, "cost": 10, "per_second": 0, "instant_percent": 0,
            "chance_not_consumed": 0, "gained_inc": 0, "low_life_more": 1, "cannot_recover": False}
    return {**base, **kw}


def _xml(inputs: dict[str, str] | None = None, custom: str = "") -> str:
    lines = "".join(f'<Input name="{k}" {"boolean" if v in ("true", "false") else "string"}="{v}"/>'
                    for k, v in (inputs or {"enemyIsBoss": "Boss"}).items())
    return (f'<PathOfBuilding2><Config activeConfigSet="1"><ConfigSet id="1" title="Default">{lines}'
            f'<CustomModifierBlock enabled="true" title="Default">{custom}</CustomModifierBlock></ConfigSet></Config>'
            "</PathOfBuilding2>")


class FakeClient:
    """Scripted PoB2 worker: rows per set of disabled groups, flasks and stats, recording every call."""

    def __init__(self, stats: dict[str, Any], rows: list[dict[str, Any]], *, by_disabled: dict[int, list] | None = None,
                 flasks: list[dict[str, Any]] | None = None, xml: str | None = None,
                 stats_with_flasks: dict[str, Any] | None = None) -> None:
        self.stats, self.rows, self.by_disabled = stats, rows, by_disabled or {}
        self.flasks = flasks if flasks is not None else [_flask("life"), _flask("mana")]
        self.xml = xml or _xml()
        self.stats_with_flasks = stats_with_flasks
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.enemy = stats["offense"]["enemy"]
        self.equipped = set(stats["equipment"])

    def _now(self) -> dict[str, Any]:
        s = copy.deepcopy(self.stats if not self.equipped or self.stats_with_flasks is None else self.stats_with_flasks)
        s["offense"]["enemy"] = self.enemy
        s["equipment"] = {k: v for k, v in self.stats["equipment"].items() if k in self.equipped}
        return s

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append((action, copy.deepcopy(params)))
        if action == "clone_build":
            return {"build_id": "copy"}
        assert params.get("build_id") == "copy", (action, params)
        if action == "delete_session":
            return {"deleted": "copy"}
        if action == "get_stats":
            return {"stats": self._now()}
        if action == "export_build":
            return {"xml": self.xml}
        if action == "set_config":
            self.enemy = params["config"].get("enemyIsBoss", self.enemy)
            return {"stats": self._now()}
        if action == "unequip_slot":
            self.equipped.discard(params["slot_name"])
            return {"stats": self._now()}
        if action == "remove_skill_group":
            return {"stats": self._now()}
        if action == "skill_windows":
            off = tuple(params.get("disable_groups") or ())
            rows = self.by_disabled.get(off[0], self.rows) if off else self.rows
            if params.get("main_only"):
                rows = [r for r in rows if r["role"] == "main"]
            out: dict[str, Any] = {"main_group": 1, "rows": copy.deepcopy(rows), "enemy": self.enemy}
            if params.get("flasks"):
                out["flasks"] = copy.deepcopy(self.flasks)
            return out
        raise AssertionError(f"unexpected action {action}")


def _ed_client(**kw: Any) -> FakeClient:
    cursed = _ed_rows(2000, 1000) + [DESPAIR]
    return FakeClient(_stats(), cursed, by_disabled={3: _ed_rows(1600, 800)}, **kw)


def test_essence_drain_profile_counts_hit_debuff_and_curse_once() -> None:
    client = _ed_client()
    res = ep.measure_profile(client, "orig", enemy="Normal")
    p = res["profile"]
    assert REQUIRED <= set(p) and p["skill"] == "Essence Drain"
    assert p["hit"] == pytest.approx(800) and p["dot_dps"] == 800 and p["dot_seconds"] == 6.0  # uncursed
    assert p["curse"] == {"action_seconds": 0.35, "delay": 1.5, "seconds": 14.0, "mana_cost": 200, "life_cost": 0,
                          "hit": pytest.approx(1000), "dot_dps": 1000}
    assert p["action_seconds"] == 0.5 and p["mana_cost"] == 70 and p["block_chance"] == 0.25 and p["life_regen"] == -5
    assert p["mana"] == 800 and p["life"] == 1400 and p["mana_leech"] == 12 and p["life_leech"] == 30
    assert set(p["life_flask"]) == FLASK_KEYS and p["life_flask"]["per_kill"] == 0 and p["mana_flask"]["recovery"] == 900
    assert res["enemy"] == "Normal" and res["enemy_setting"] == "None"
    assert ("set_config", {"build_id": "copy", "config": {"enemyIsBoss": "None"}}) in client.calls
    assert {p["slot_name"] for a, p in client.calls if a == "unequip_slot"} == {"Flask 1", "Flask 2", "Charm 1"}
    # The curse-free read switches off only Despair, after the other group was checked on its own.
    disabled = [p.get("disable_groups") for a, p in client.calls if a == "skill_windows" and p.get("disable_groups")]
    assert disabled == [[2], [3]]
    assert ("remove_skill_group", {"build_id": "copy", "group_index": 3}) in client.calls
    assert [a for a, _ in client.calls].count("clone_build") == 1 and client.calls[-1] == ("delete_session", {"build_id": "copy"})
    assert any("starts full" in a for a in res["assumptions"])


@pytest.mark.parametrize("enemy,setting", list(ep.ENEMY_SETTINGS.items()))
def test_each_enemy_is_set_on_the_copy(enemy: str, setting: str) -> None:
    client = _ed_client()
    assert ep.measure_profile(client, "orig", enemy=enemy)["enemy_setting"] == setting
    assert client.enemy == setting


def test_bad_arguments_are_refused_before_any_work() -> None:
    client = _ed_client()
    for enemy in ("normal", "Map", None):
        with pytest.raises(ValueError, match="enemy must be one of"):
            ep.measure_profile(client, "orig", enemy=enemy)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ep.measure_profile(client, "", enemy="Boss")
    assert client.calls == []


def test_caller_data_is_not_changed_and_results_repeat() -> None:
    client = _ed_client()
    stats, rows, flasks = copy.deepcopy(client.stats), copy.deepcopy(client.rows), copy.deepcopy(client.flasks)
    first = ep.measure_profile(client, "orig", enemy="Boss")
    first["profile"]["curse"]["hit"] = -1  # editing a result must not leak into the next one
    second = ep.measure_profile(client, "orig", enemy="Boss")
    assert client.stats == stats and client.rows == rows and client.flasks == flasks
    assert second["profile"]["curse"]["hit"] == pytest.approx(1000)
    assert all(p.get("build_id") in (None, "copy") for a, p in client.calls if a != "clone_build")
    assert ("clone_build", {"source_build_id": "orig"}) in client.calls


def _refused(client: FakeClient, match: str, enemy: str = "Boss") -> None:
    with pytest.raises(ValueError, match=match):
        ep.measure_profile(client, "orig", enemy=enemy)
    assert client.calls[-1] == ("delete_session", {"build_id": "copy"})


@pytest.mark.parametrize("flag,text", [("minion", "minions"), ("triggered", "triggered"), ("totem", "totems"),
                                       ("channelled", "channelled"), ("shows_average", "average damage")])
def test_main_skills_one_use_cannot_describe_are_refused(flag: str, text: str) -> None:
    rows = [dict(r, **{flag: True}) for r in _ed_rows(2000, 1000)]
    _refused(FakeClient(_stats(groups=[{"index": 1, "is_main": True, "enabled": True, "gems": []}]), rows), text)


def test_measurement_gaps_and_ambiguous_curses_are_refused() -> None:
    broken = _ed_rows(2000, 1000)
    broken[1]["matches"] = False
    _refused(FakeClient(_stats(), broken + [DESPAIR]), "did not switch")
    _refused(FakeClient(_stats(), _ed_rows(2000, 0) + [DESPAIR]), "hit and its debuff")
    _refused(FakeClient(_stats(), _ed_rows(2000, 1000) + [dict(DESPAIR, curse_delay_known=False)]), "curse delay")
    two = _stats(groups=_stats()["skills"] + [{"index": 4, "enabled": True, "gems": [{"name": "Enfeeble"}]}])
    _refused(FakeClient(two, _ed_rows(2000, 1000) + [DESPAIR, dict(DESPAIR, skill="Enfeeble", group=4)]), "More than one curse")
    _refused(FakeClient(_stats(), _ed_rows(2000, 1000) + [dict(DESPAIR, group=1)]), "main skill's own group")
    _refused(FakeClient(_stats(), _ed_rows(2000, 1000) + [dict(DESPAIR, triggered=True)]), "triggered")
    no_rate = _ed_rows(2000, 1000)
    no_rate[0]["uses_per_second"] = 0
    _refused(FakeClient(_stats(), no_rate), "no use rate")


def test_aura_curse_is_kept_on_and_not_switched_off() -> None:
    stats = _stats()
    stats["skills"][2]["spirit_reserved"] = 60
    client = FakeClient(stats, _ed_rows(2000, 1000) + [DESPAIR], by_disabled={3: _ed_rows(1600, 800)})
    res = ep.measure_profile(client, "orig", enemy="Boss")
    assert "curse" not in res["profile"] and res["profile"]["hit"] == pytest.approx(1000)
    assert any("reserves Spirit" in a and "Despair" in a for a in res["assumptions"])
    assert not any(a == "remove_skill_group" for a, _ in client.calls)


def test_hand_used_buff_is_refused_but_spirit_buff_is_reported() -> None:
    stats = _stats(groups=[{"index": 1, "is_main": True, "enabled": True, "gems": [{"name": "Essence Drain"}]},
                           {"index": 2, "enabled": True, "gems": [{"name": "Some Warcry"}]}])
    _refused(FakeClient(stats, _ed_rows(2000, 1000), by_disabled={2: _ed_rows(1500, 1000)}), "Some Warcry changes")
    stats["skills"][1]["spirit_reserved"] = 30
    res = ep.measure_profile(FakeClient(stats, _ed_rows(2000, 1000), by_disabled={2: _ed_rows(1500, 1000)}), "orig", enemy="Boss")
    assert res["profile"]["hit"] == pytest.approx(1000) and "curse" not in res["profile"]
    assert any("Some Warcry reserves Spirit" in a and "+33.3%" in a for a in res["assumptions"])


def _single(skill: str, sets: list[tuple[str, float, float]], **row: Any) -> list[dict[str, Any]]:
    base = {"role": "main", "skill": skill, "group": 1, "matches": True, "action_time": 0.8, "uses_per_second": 1.25,
            "mana_cost": 38, "life_cost": 0, "charges": {"Power": 0}}
    return [{**base, "stat_set_index": i, "stat_set_label": label, "current": i == 1, "hit_dps": hit, "dot_dps": dot, **row}
            for i, (label, hit, dot) in enumerate(sets, 1)]


def _one_group(skill: str) -> dict[str, Any]:
    return _stats(skill, groups=[{"index": 1, "is_main": True, "enabled": True, "gems": [{"name": skill}]}])


def test_other_skills_use_the_shown_set_and_small_ailments_are_left_out() -> None:
    rows = _single("Lightning Arrow", [("Projectile", 1000, 0.9), ("Beam", 1100, 0.9)])
    res = ep.measure_profile(FakeClient(_one_group("Lightning Arrow"), rows), "orig", enemy="Boss")
    assert res["profile"]["hit"] == pytest.approx(800) and "dot_dps" not in res["profile"]
    assert any("Beam" in w for w in res["warnings"]) and any("0.90 damage over time" in w for w in res["warnings"])
    _refused(FakeClient(_one_group("Lightning Arrow"), _single("Lightning Arrow", [("Projectile", 1000, 50)])), "damage over time")
    _refused(FakeClient(_one_group("Lightning Arrow"), _single("Lightning Arrow", [("Projectile", 1000, 0)], impale_dps=40)), "Impale")
    cooldown = ep.measure_profile(FakeClient(_one_group("Slam"), _single("Slam", [("Slam", 1000, 0)], cooldown=4.0)), "orig", enemy="Boss")
    assert cooldown["profile"]["cooldown"] == 4.0


def test_falling_thunder_profiles_only_the_uncharged_melee_hit() -> None:
    rows = _single("Falling Thunder", [("Projectile", 1600, 0), ("Melee", 2000, 0)])
    client = FakeClient(_one_group("Falling Thunder"), rows, xml=_xml({"enemyIsBoss": "Boss", "usePowerCharges": "true"}))
    res = ep.measure_profile(client, "orig", enemy="Pinnacle")
    assert res["profile"]["hit"] == pytest.approx(1600)  # 2000 / 1.25 from the Melee set, not the shown Projectile set
    assert ("set_config", {"build_id": "copy", "config": {"enemyIsBoss": "Pinnacle", "usePowerCharges": False}}) in client.calls
    assert any("uncharged" in a for a in res["assumptions"]) and any("Projectile" in w for w in res["warnings"])
    charged = _single("Falling Thunder", [("Melee", 2000, 0)], charges={"Power": 3})
    _refused(FakeClient(_one_group("Falling Thunder"), charged), "not the uncharged hit")
    _refused(FakeClient(_one_group("Falling Thunder"), _single("Falling Thunder", [("Projectile", 1600, 0)])), "no Melee stat set")


def test_flasks_are_taken_out_and_never_free() -> None:
    with_flasks = _stats()
    with_flasks["defense"]["net_life_regen"] = 300  # an active flask's recovery would otherwise count as regeneration
    client = _ed_client(stats_with_flasks=with_flasks, flasks=[_flask("life", cannot_recover=True), _flask("mana", cost=0)])
    res = ep.measure_profile(client, "orig", enemy="Boss")
    p = res["profile"]
    assert p["life_regen"] == -5 and "life_flask" not in p and "mana_flask" not in p
    assert any("net_life_regen" in w for w in res["warnings"])
    assert any("cannot recover" in w for w in res["warnings"]) and any("incomplete flask data" in w for w in res["warnings"])
    two = ep.measure_profile(_ed_client(flasks=[_flask("life"), _flask("life", slot="Flask 2", recovery=50.0)]), "orig", enemy="Boss")
    assert two["profile"]["life_flask"]["recovery"] == 900 and any("second life flask" in w for w in two["warnings"])
    gaining = ep.measure_profile(_ed_client(flasks=[_flask("mana", per_second=0.5, instant_percent=30)]), "orig", enemy="Boss")
    assert gaining["profile"]["mana_flask"]["per_second"] == 0.5 and gaining["profile"]["mana_flask"]["charges"] == 75
    assert any("instant recovery" in a for a in gaining["assumptions"])


def test_kept_up_inputs_charges_and_custom_mods_are_reported() -> None:
    rows = [dict(r, charges={"Power": 3, "Blood": 5}) for r in _ed_rows(2000, 1000)]
    xml = _xml({"enemyIsBoss": "Boss", "usePowerCharges": "true", "questAct 3X": "false", "resistancePenalty": "-10"},
               custom="10% more Damage")
    _refused(FakeClient(_one_group("Essence Drain"), rows, xml=xml), "still counts charges")
    res = ep.measure_profile(FakeClient(_one_group("Essence Drain"), _ed_rows(2000, 1000), xml=xml), "orig", enemy="Boss")
    assert any("uncharged" in a for a in res["assumptions"])
    assert any("10% more Damage" in w for w in res["warnings"]) and not any("Blood" in w for w in res["warnings"])
    assert any("resistancePenalty" in a for a in res["assumptions"]) and not any("quest" in a for a in res["assumptions"])


def test_wrong_enemy_setting_is_refused() -> None:
    class Stubborn(FakeClient):
        def _now(self) -> dict[str, Any]:
            s = super()._now()
            s["offense"]["enemy"] = "Boss"
            return s
    _refused(Stubborn(_stats(), _ed_rows(2000, 1000)), "did not accept the enemy", enemy="Uber")


# Live PoB2 worker on the published fresh e19c guides.

def _live_ready() -> bool:
    return all(path.exists() for path in GUIDES.values())


@pytest.fixture(scope="module")
def live():
    if not _live_ready():
        pytest.skip("published fresh e19c guides not present")
    from poe2_mcp.pob_client import PoB2Client

    client = PoB2Client()
    builds = {}
    try:
        for name, path in GUIDES.items():
            code = json.loads(path.read_text(encoding="utf-8"))["spec"]["stages"][-1]["pob_code"]
            imported = client.call("import_build", code_or_xml=code, name=f"profile-{name}")
            builds[name] = (imported["build_id"], imported["stats"])
        yield client, builds
    finally:
        client.close()


def _unchanged(client: Any, bid: str, stats: dict[str, Any]) -> None:
    after = client.call("get_stats", build_id=bid)["stats"]
    for part in ("offense", "defense", "equipment", "skills"):
        assert after[part] == stats[part], part


def test_live_essence_drain_lich_against_each_enemy(live) -> None:
    client, builds = live
    bid, stats = builds["dodge"]
    sessions = sorted(client.call("list_sessions")["build_ids"])
    boss = ep.measure_profile(client, bid, enemy="Boss")
    p = boss["profile"]
    assert REQUIRED <= set(p) and p["skill"] == "Essence Drain"
    # PoB2 0.28.1: Potent Incantation gives 25% spell damage and no longer slows casting (was 30% and 5% slower).
    # It also reads "Enemies you Curse have -3% to Chaos Resistance", which older versions skipped (28% from curses, was 25%).
    # Curse-free hit and debuff (Despair switched off on the copy) and the cursed values PoB2 shows for the build.
    assert p["hit"] == pytest.approx(5874, rel=2e-3) and p["dot_dps"] == pytest.approx(6923, rel=1e-3)
    assert p["dot_seconds"] == pytest.approx(6.534, abs=1e-3) and p["action_seconds"] == pytest.approx(0.4494, abs=1e-3)
    curse = p["curse"]
    assert curse["hit"] == pytest.approx(stats["offense"]["combined_dps"] / stats["offense"]["cast_rate"], rel=1e-6)
    assert curse["dot_dps"] == pytest.approx(8861.5, abs=1) and curse["delay"] == pytest.approx(1.518, abs=1e-3)
    assert curse["seconds"] == pytest.approx(14.685, abs=1e-3) and curse["mana_cost"] == 204
    assert p["mana"] == 844 and p["energy_shield"] == 2002 and p["mana_regen"] == pytest.approx(169.4)
    assert p["life_flask"] == {"charges": 75, "capacity": 75, "cost": 10, "recovery": 920, "seconds": 3, "per_kill": 0, "per_second": 0}
    assert p["mana_flask"]["recovery"] == 310
    normal = ep.measure_profile(client, bid, enemy="Normal")["profile"]
    uber = ep.measure_profile(client, bid, enemy="Uber")["profile"]
    assert normal["curse"]["hit"] > p["curse"]["hit"] > uber["curse"]["hit"]  # curses and defences differ per enemy
    assert uber["hit"] < p["hit"]
    _unchanged(client, bid, stats)
    assert sorted(client.call("list_sessions")["build_ids"]) == sessions


def test_live_monk_falling_thunder_uncharged_melee(live) -> None:
    client, builds = live
    bid, stats = builds["monk"]
    res = ep.measure_profile(client, bid, enemy="Boss")
    p = res["profile"]
    assert p["skill"] == "Falling Thunder" and "dot_dps" not in p
    assert p["curse"]["hit"] == pytest.approx(stats["offense"]["combined_dps"] / stats["offense"]["speed"], rel=1e-6)
    assert p["hit"] < p["curse"]["hit"]  # Elemental Weakness is off in the base hit
    assert p["curse"]["seconds"] == pytest.approx(8.415, abs=1e-3) and p["curse"]["mana_cost"] == 79
    assert res["measured"]["hit"]["stat_set_label"] == "Melee"
    assert any("Projectile" in w for w in res["warnings"])
    _unchanged(client, bid, stats)


def test_live_lightning_arrow_without_curse_or_free_flasks(live) -> None:
    client, builds = live
    bid, stats = builds["bow"]
    boss = ep.measure_profile(client, bid, enemy="Boss")
    normal = ep.measure_profile(client, bid, enemy="Normal")
    assert "curse" not in boss["profile"] and boss["profile"]["skill"] == "Lightning Arrow"
    assert normal["profile"]["hit"] == pytest.approx(stats["offense"]["total_dps"] / stats["offense"]["speed"], rel=1e-6)
    assert boss["profile"]["hit"] < normal["profile"]["hit"]
    for res in (boss, normal):
        for kind in ("life_flask", "mana_flask"):
            flask = res["profile"][kind]
            assert set(flask) == FLASK_KEYS and flask["per_kill"] == 0 and flask["charges"] <= flask["capacity"]
    assert any("Beam" in w for w in boss["warnings"])
    _unchanged(client, bid, stats)


def test_zero_uptime_cannot_become_full():
    stats = _one_group("Essence Drain")
    rows = [dict(r, time_hitting=0) for r in _ed_rows(2000, 1000)]
    _refused(FakeClient(stats, rows), "spread over")
    stats["offense"]["time_hitting"] = 0
    _refused(FakeClient(stats, _ed_rows(2000, 1000)), "spread over")


def test_live_flask_rate_and_finite_frenzy(live):
    client, builds = live
    original, _ = builds["bow"]
    bid = client.call("clone_build", source_build_id=original)["build_id"]
    try:
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[{"name": "Lightning Arrow"}, {"name": "Ferocity"}])
        base = ep.measure_profile(client, bid, enemy="Boss")["profile"]
        client.call("set_config", build_id=bid, config={"useFrenzyCharges": True, "overrideFrenzyCharges": 3})
        client.call("set_custom_mods", build_id=bid, group_title="Test", enabled=True, mode="replace",
                    mods=["50% reduced Mana Recovery Rate"])
        got = ep.measure_profile(client, bid, enemy="Boss")
        assert got["profile"]["action_seconds"] == pytest.approx(base["action_seconds"])
        assert got["profile"]["mana_flask"]["recovery"] == pytest.approx(base["mana_flask"]["recovery"] / 2)
        assert any("Frenzy Charges" in a for a in got["assumptions"])
    finally:
        client.call("delete_session", build_id=bid)


def test_recharge_respects_pob_recovery_cap_and_requires_delay():
    from poe2_mcp.encounter_runner import Profile

    client = _ed_client()
    d = client.stats["defense"]
    d.update(es_recovery_cap=850, es_recharge_rate=125, es_recharge_delay=0)
    result = ep.measure_profile(client, "orig", enemy="Boss")
    p = result["profile"]
    assert p["energy_shield"] == 850
    assert p["es_recharge"] == {"rate": 125, "delay": 0, "cap": 850}
    assert any("recoverable limit" in w for w in result["warnings"])
    Profile.model_validate(p)
    with pytest.raises(ValueError, match="cap"):
        Profile.model_validate({**p, "energy_shield": 849})
    del d["es_recharge_delay"]
    with pytest.raises(ValueError, match="es_recharge_delay"):
        ep.measure_profile(client, "orig", enemy="Boss")
    d.update(es_recharge_rate=0)
    assert "es_recharge" not in ep.measure_profile(client, "orig", enemy="Boss")["profile"]


def test_live_energy_shield_recharge_modifiers_and_disabled_recharge():
    from contextlib import closing
    from poe2_mcp.encounter_runner import forecast
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Witch", level=55)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Spark", level=1)])
        ring = "Rarity: RARE\nRecharge Probe\nIron Ring\nImplicits: 0\n+200 to maximum Energy Shield"
        client.call("equip_item", build_id=bid, slot_name="Ring 1", raw_text=ring)
        baseline = client.call("get_stats", build_id=bid)["stats"]["defense"]
        assert baseline["es_recharge_delay"] == 4
        low = client.call("set_config", build_id=bid, config={"conditionLowEnergyShield": True})["stats"]["defense"]
        assert low["es_recovery_cap"] < low["energy_shield"]
        assert low["phys_max_hit"] == low["life"] + low["es_recovery_cap"]
        client.call("set_config", build_id=bid, config={"conditionLowEnergyShield": False})
        ring += "\n100% faster start of Energy Shield Recharge\n50% increased Energy Shield Recharge Rate"
        for disabled in (False, True):
            client.call("equip_item", build_id=bid, slot_name="Ring 1",
                        raw_text=ring + ("\nEnergy Shield does not Recharge" if disabled else ""))
            d = client.call("get_stats", build_id=bid)["stats"]["defense"]
            assert d["energy_shield"] > 0
            scenario = dict(kind="boss", target_life=1e8, seconds=7, incoming_hit=150,
                            incoming_interval=4, use_flasks=False)
            result = forecast(client, bid, scenario, trials=2, seed=2, trace_limit=20)
            if disabled:
                assert "es_recharge" not in result["profile"]
                assert "energy_shield_recharged" not in result["prediction"]
            else:
                recharge = result["profile"]["es_recharge"]
                assert recharge["delay"] == 2
                assert recharge["rate"] == pytest.approx(d["energy_shield"] * 0.125 * 1.5, abs=0.051)
                # One hit at 4 seconds, two seconds of delay and one second of recharge.
                assert result["prediction"]["energy_shield_recharged"] == pytest.approx(recharge["rate"], abs=0.0001)
                assert result["prediction"]["end_energy_shield"] == pytest.approx(
                    d["energy_shield"] - result["example"]["energy_shield_damage_taken"] + recharge["rate"],
                    abs=0.0001,
                )


def test_live_runic_ward_and_bypass_use_the_same_hit_pool_as_pob2():
    from contextlib import closing
    from poe2_mcp.encounter_runner import forecast
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Shadow", level=55)["build_id"]
        client.call("equip_item", build_id=bid, slot_name="Weapon 1",
                    raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Viper Strike", level=1)])
        ring = ("Rarity: RARE\nWard Probe\nIron Ring\nImplicits: 0\n+120 to maximum Runic Ward"
                "\n50% increased Runic Ward Regeneration Rate")
        for bypass in (False, True):
            client.call("equip_item", build_id=bid, slot_name="Ring 1",
                        raw_text=ring + ("\nAll Damage taken bypasses Runic Ward" if bypass else ""))
            d = client.call("get_stats", build_id=bid)["stats"]["defense"]
            assert (d["ward"], d["ward_regen"]) == (120, 9)
            assert d["phys_max_hit"] == d["life"] + (0 if bypass else 120)
            scenario = dict(kind="boss", target_life=1e8, seconds=1.5, incoming_hit=d["life"] + 54,
                            incoming_interval=1, use_flasks=False)
            result = forecast(client, bid, scenario, trials=2, seed=2, trace_limit=20)
            pred = result["prediction"]
            if bypass:
                assert result["profile"]["ward"] == 0
                assert pred["outcome"] == "death"
                assert any("bypasses" in w for w in result["warnings"])
            else:
                assert result["profile"]["ward"] == 120
                assert pred["outcome"] == "timeout"
                assert pred["ward_damage_taken"] == 55
                assert pred["ward_regen_gained"] == 4.5
                assert pred["end_ward"] == result["example"]["end_ward"] == 69.5


def test_ward_requires_known_bypass_and_regeneration():
    for missing in ("ward_regen", "ward_bypass"):
        client = _ed_client()
        d = client.stats["defense"]
        d.update(ward=120, ward_bypass=0, ward_regen=6)
        del d[missing]
        with pytest.raises(ValueError, match=missing):
            ep.measure_profile(client, "orig", enemy="Boss")


def test_live_incinerate_uses_effective_gem_quality_and_advanced_thaumaturgy():
    from contextlib import closing
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Mercenary", ascendancy="Gemling Legionnaire", level=85)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[{"name": "Incinerate", "level": 18, "quality": 20}])
        ordinary = client.call("skill_windows", build_id=bid)["rows"][0]["channel_fuel"]
        assert ordinary["max_ms"] == 5000 and ordinary["min_ms"] == 1000
        assert ordinary["consumes_infusion"] and ordinary["min_channel_ms"] == 600
        client.call("modify_passives", build_id=bid, alloc_ids=[14429], dealloc_ids=[],
                    attr_switches={}, weapon_set=0, passive_choices={})
        fuel = client.call("skill_windows", build_id=bid)["rows"][0]["channel_fuel"]
        assert fuel["quality"] >= 20
        assert fuel["max_ms"] == 5000 + 100 * fuel["quality"]
        channel = ep.measure_profile(client, bid, enemy="Boss")["profile"]["channel"]
        assert channel["max_fuel_seconds"] == pytest.approx(fuel["max_ms"] / 1000)
        assert channel["fuel_per_mana"] == pytest.approx(fuel["gain_ms_per_mana"] / 1000)
        assert client.call("list_sessions")["build_ids"] == [bid]


def test_live_saved_burgeon_starts_at_zero_and_original_keeps_two_seconds():
    from contextlib import closing
    from poe2_mcp.pob_client import PoB2Client
    from poe2_mcp.encounter_runner import forecast

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Sorceress", level=85)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                    gems=[dict(name="Incinerate", level=18, quality=20), dict(name="Burgeon II")])
        client.call("set_config", build_id=bid, config={"multiplierChannelling": 2})
        before = ep._config_inputs(client.call("export_build", build_id=bid)["xml"])
        result = forecast(client, bid, dict(kind="boss", target_life=1e8, seconds=12), trials=1)
        steps = result["profile"]["channel"]["ramp"]
        assert [s["seconds"] for s in steps] == [0, 1, 2]
        assert steps[0]["hit"] < steps[1]["hit"] < steps[2]["hit"]
        assert result["prediction"]["fuel_wait_seconds"] > 0
        assert any("waiting for fuel" in w for w in result["warnings"])
        assert ep._config_inputs(client.call("export_build", build_id=bid)["xml"]) == before
        assert client.call("list_sessions")["build_ids"] == [bid]
