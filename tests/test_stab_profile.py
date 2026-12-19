"""Check the timed Viper Strike inputs independently of the player's videos."""
from contextlib import closing
from copy import deepcopy

import pytest

from poe2_mcp.encounter_profile import _recent_poison_durations, _stab_parts, _stab_readings
from poe2_mcp.encounter_runner import Profile, forecast
from poe2_mcp.pob_client import PoB2Client


@pytest.fixture(scope="module")
def live():
    with closing(PoB2Client()) as c:
        bid = c.call("create_build", class_name="Shadow", level=75)["build_id"]
        c.call("modify_passives", build_id=bid, alloc_ids=[42959], dealloc_ids=[],
               attr_switches={}, weapon_set=0, passive_choices={})
        c.call("set_config", build_id=bid, config={"enemyIsBoss": "Boss"})
        cases = []
        for n in (1, 2):
            c.call("equip_item", build_id=bid, slot_name=f"Weapon {n}",
                   raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
            c.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
                   gems=[dict(name="Viper Strike", level=15)])
            snapshot = c.call("get_stats", build_id=bid)["stats"]
            row = c.call("skill_windows", build_id=bid, main_only=True)["rows"][0]
            hits = _stab_readings(c, bid)
            c.call("set_config", build_id=bid, config={"conditionEnemyPoisoned": False, "multiplierPoisonOnEnemy": 0})
            result = forecast(c, bid, dict(kind="boss", target_life=1e7, seconds=10),
                              trials=8, seed=123, trace_limit=10)
            after = c.call("get_stats", build_id=bid)["stats"]
            for k in ("equipment", "skills", "offense", "defense"):
                assert after[k] == snapshot[k]
            assert c.call("list_sessions")["build_ids"] == [bid]
            cases.append((row, hits, result))
        return cases


@pytest.mark.parametrize("n", [1, 2])
def test_live_stab_reconstructs_one_application_and_separates_low_tolerance(live, n):
    row, hits, result = live[n-1]
    p = result["profile"]
    assert p["dot_dps"] == 0 and p["poison"]["limit"] == n
    assert "durations_by_recent_count" not in p["poison"]
    assert len(p["poison"]["hands"]) == n
    assert p["hit"] == pytest.approx(row["hit_dps"] / row["uses_per_second"])
    for i, h in enumerate(p["poison"]["hands"]):
        source = hits["hands"][i]["poison_source"]
        assert h["first_dps"] > h["repeat_dps"] > 0
        # The path to Low Tolerance makes poison 5% faster. Total damage per
        # application stays at four seconds of base poison, paid out sooner.
        span = p["poison"]["seconds"]
        assert span == pytest.approx(4 / 1.05)
        total = source * .2 * 4 * hits["poison_taken"]
        assert h["first_dps"] * span == pytest.approx(total * hits["poison_magnitude_first"])
        assert h["repeat_dps"] * span == pytest.approx(total * hits["poison_magnitude_later"])
    diag = result["prediction"]["poison"]
    assert diag["peak_stacks"] == n and diag["applications"] > diag["first_applications"] > 0
    assert 0 < diag["damage"] < result["prediction"]["damage"]
    assert any("Virulent Burst" in w for w in result["warnings"])
    assert result["gameplay_accuracy"] is None


@pytest.mark.parametrize("fault", ["duration", "application", "ground", "hand", "limit", "chance", "source", "extra"])
def test_refuses_unverified_poison_measurements(live, fault):
    row, hits, _ = deepcopy(live[1])
    later = hits["stab"]["subsequent"]
    if fault in ("duration", "application", "limit"):
        later[fault] *= 2
    elif fault == "ground":
        later["ground"] = True
    elif fault == "hand":
        hits["hits_with_both"] = False
    elif fault == "extra":
        later["total"] += 100
    else:
        for state in hits["stab"].values():
            state["hands"][0]["poison_crit" if fault == "chance" else "source"] = 0
    with pytest.raises(ValueError):
        _stab_parts(row, hits, [])


def test_stab_ignores_roundoff_but_checks_later_weapon_damage(live):
    row, hits, _ = deepcopy(live[1])
    hand = hits["stab"]["subsequent"]["hands"][0]
    hand["source"] += 1e-11
    _stab_parts(row, hits, [])
    hand["source"] += 1
    with pytest.raises(ValueError, match="weapon damage"):
        _stab_parts(row, hits, [])


def test_stab_has_one_damage_model(live):
    _, _, result = live[0]
    p = result["profile"]
    for override in [dict(hit=p["hit"]*2), dict(dot_dps=100, dot_seconds=1), dict(skill="Spark")]:
        with pytest.raises(ValueError):
            Profile.model_validate({**p, **override})


@pytest.mark.parametrize("curve", [[4.] * 10, [4.] * 12, [4.] * 10 + [0], [4.] * 10 + [float("nan")],
                                   [4.] * 10 + ["4"], [4.] * 11])
def test_rejects_invalid_recent_poison_tables(live, curve):
    profile = deepcopy(live[0][2]["profile"])
    profile["poison"]["durations_by_recent_count"] = curve
    with pytest.raises(ValueError):
        Profile.model_validate(profile)


@pytest.mark.parametrize("fault", ["uncapped", "hand", "resource", "duration", "later", "rate", "intermediate"])
def test_recent_poison_probes_check_every_count(live, fault):
    hits = live[0][1]
    stats = {"defense": {}, "offense": {}}

    class Probe:
        def call(self, action, *, build_id, config=None):
            if action == "set_config":
                self.later = config["conditionEnemyPoisoned"]
                self.n = config.get("multiplierPoisonAppliedRecently", getattr(self, "n", 0))
                if self.n == 3 and fault == "resource":
                    return {"stats": {**stats, "offense": {"mana_cost": 20}}}
                return {"stats": stats}
            assert action == "skill_hits"
            out = deepcopy(hits["stab"]["subsequent" if self.later else "first"])
            growth = 1 + (self.n if fault == "uncapped" else min(self.n, 10)) / 10
            if fault in ("intermediate", "resource"):
                growth = 1.5 if self.n == 3 else 1.0
            out["duration"] *= growth
            out["application"] *= growth
            if self.n == 3:
                if fault == "hand":
                    out["hands"][0]["hit"] += 1
                if fault == "duration":
                    del out["duration"]
                if fault == "rate":
                    out["application"] *= 2
                if fault == "later" and self.later:
                    out["duration"] *= 2
                    out["application"] *= 2
            return {**hits, "stab": out}

    if fault == "intermediate":
        base = hits["stab"]["first"]["duration"]
        assert _recent_poison_durations(Probe(), "test", hits, stats) == pytest.approx(
            [base * 1.5 if n == 3 else base for n in range(11)])
    else:
        with pytest.raises(ValueError):
            _recent_poison_durations(Probe(), "test", hits, stats)


def test_live_escalating_toxins_replaces_saved_recent_poison_count():
    with closing(PoB2Client()) as c:
        bid = c.call("create_build", class_name="Shadow", level=75)["build_id"]
        c.call("modify_passives", build_id=bid, alloc_ids=[38628], dealloc_ids=[],
               attr_switches={}, weapon_set=0, passive_choices={})
        c.call("equip_item", build_id=bid, slot_name="Weapon 1",
               raw_text="Rarity: NORMAL\nCrone Knife\nImplicits: 0")
        c.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
               gems=[dict(name="Viper Strike", level=15)])
        c.call("set_config", build_id=bid, config={"multiplierPoisonAppliedRecently": 7, "enemyIsBoss": "Boss"})
        # A new PoB2 session gains serialization defaults on its first reload.
        # Compare like-for-like XML after that independent round trip.
        initial = c.call("export_build", build_id=bid)["xml"]
        c.call("delete_session", build_id=bid)
        bid = c.call("import_build", code_or_xml=initial)["build_id"]
        saved = c.call("skill_hits", build_id=bid)["stab"]["duration"]
        before = c.call("export_build", build_id=bid)["xml"]
        result = forecast(c, bid, dict(kind="boss", target_life=1e6), trials=2, seed=42, trace_limit=10)
        assert c.call("export_build", build_id=bid)["xml"] == before
        assert c.call("list_sessions")["build_ids"] == [bid]
        poison = result["profile"]["poison"]
        table = poison["durations_by_recent_count"]
        assert table[0] == poison["seconds"] < saved
        assert table[7] == pytest.approx(saved)
        assert sum(result["example"]["poison"]["applications_by_recent_count"]) > 0
        assert table[7] < table[10]
        assert table == sorted(table)
        assert not any("multiplierPoisonAppliedRecently" in w for w in result["warnings"])


def test_item_opening_bonus_and_flat_recovery_are_measured_separately():
    with closing(PoB2Client()) as c:
        bid = c.call("create_build", class_name="Shadow", level=75)["build_id"]
        c.call("equip_item", build_id=bid, slot_name="Weapon 1",
               raw_text="Rarity: RARE\nTest Stab\nCrone Knife\nImplicits: 0\n"
                        "60% increased Magnitude of Poison you inflict on targets that are not Poisoned\n"
                        "+10 Mana gained for each Enemy Hit\n+5 Life gained for each Enemy Hit")
        c.call("set_skill_group", build_id=bid, group_index=1, set_as_main=True,
               gems=[dict(name="Viper Strike", level=15)])
        c.call("set_config", build_id=bid, config={"conditionEnemyPoisoned": True, "multiplierPoisonOnEnemy": 3})
        p = forecast(c, bid, dict(kind="boss", target_life=1e6), trials=2, seed=42, trace_limit=0)["profile"]
        hand = p["poison"]["hands"][0]
        assert hand["first_dps"] / hand["repeat_dps"] == pytest.approx(1.6)
        assert 0 < hand["hit_chance"] < 1
        assert hand["mana_on_hit"] == 10 and hand["life_on_hit"] == 5
        assert p["mana_leech"] == p["life_leech"] == 0
