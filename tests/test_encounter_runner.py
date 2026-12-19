"""Check the public forecast contract, including live replay on local trial exports."""
import json
from pathlib import Path

import pytest

from poe2_mcp import encounter_runner as run, server


@pytest.mark.parametrize("bad", [
    {}, {"target_life": 0}, {"target_life": -1}, {"target_life": True}, {"target_life": float("nan")},
    {"target_life": 1, "kind": "Boss"}, {"target_life": 1, "incoming_hit": "500"},
    {"target_life": 1, "dodge_chance": 90}, {"target_life": 1, "packs": 2},
    {"target_life": 1, "active_seconds": 6}, {"target_life": 1, "period_seconds": 0},
    {"target_life": 1, "seconds": 301}, {"target_life": 1, "unlimited_mana": True},
])
def test_scenario_validation(bad):
    with pytest.raises(ValueError):
        run.scenario_inputs(bad)


def test_mcp_validation_errors_are_actionable(monkeypatch):
    class Missing:
        def call(self, *args, **kwargs):
            raise RuntimeError("Unknown build_id")
    monkeypatch.setattr(server, "get_pob_client", Missing)
    error = server.simulate_encounter("x", {"target_life": -1})
    assert "target_life" in error["message"] and "input_type" not in error["message"]
    assert server.simulate_encounter("x", {"target_life": 100})["error"] == "unknown_build"


def test_presets_and_tie():
    assert run.scenario_inputs(dict(target_life=100, kind="mapping"))["packs"] == 5
    for k in run.PRESETS:
        assert run.scenario_inputs(dict(target_life=100, kind=k))["kind"] == k
    metrics = dict(mana_wait_seconds=0, damage=90, dps=5, main_uses=2, mana_flask_uses=1,
                   life_flask_uses=0, end_life=0, end_mana=2)
    rows = [dict(metrics, outcome=k, elapsed_seconds=t) for k, t in
            [("kill", 10), ("death", 18), ("kill", 12), ("death", 22)]]
    got = run._summary(rows)
    assert got["outcome"] == "death" and got["elapsed_seconds"] == 20
    assert got["death_probability"] == 0.5


FLASK = dict(capacity=75, charges=75, cost=10, seconds=2.5, recovery=110)


def test_same_bow_limited_flask_paired_with_none(monkeypatch):
    from poe2_mcp import encounter_profile

    profile = dict(skill="fixture", hit=100, action_seconds=0.5, mana=100, mana_regen=1, mana_leech=0,
                   mana_cost=10, life=500, life_cost=0, life_regen=0, life_leech=0, energy_shield=0,
                   block_chance=0, phys_max_hit=500)
    monkeypatch.setattr(server, "get_pob_client", object)
    monkeypatch.setattr(encounter_profile, "measure_profile", lambda *a, **k: {"profile": profile})
    args = dict(build_id="x", scenario={"target_life": 99999, "seconds": 30},
                flask_overrides={"mana_flask": FLASK}, trace_limit=5, trials=2)
    got = server.simulate_encounter(**args)
    assert got == server.simulate_encounter(**args)
    assert got["source"] == "pob2_simulation" and got["gameplay_accuracy"] is None
    baseline = got["alternatives"]["without_flasks"]
    assert 0 < got["prediction"]["mana_flask_uses"] <= 7
    assert got["prediction"]["damage"] > baseline["damage"]
    assert baseline["mana_flask_uses"] == 0
    assert "mana_flask" not in profile
    assert not server.simulate_encounter(**{**args, "trials": 101})["ok"]
    assert not server.simulate_encounter(**{**args, "flask_overrides": {"mana_flask": dict(FLASK, charges=76)}})["ok"]
    assert not server.simulate_encounter(**{**args, "flask_overrides": {"skill": "other"}})["ok"]


@pytest.mark.parametrize("guide", ["bow", "dodge", "shield"])
def test_live_forecasts(guide):
    path = Path(f"guides/fresh-{guide}-e19c.guide.json")
    if not path.exists():
        pytest.skip("local playtest build unavailable")
    from poe2_mcp.pob_client import PoB2Client
    client = PoB2Client()
    try:
        code = json.loads(path.read_text(encoding="utf8"))["spec"]["stages"][0]["pob_code"]
        bid = client.call("import_build", code_or_xml=code)["build_id"]
        before = client.call("get_stats", build_id=bid)["stats"]
        report = run.forecast(client, bid, dict(kind="boss", target_life=1000000, seconds=30,
                              active_seconds=1 if guide == "dodge" else 3),
                              flask_overrides={"mana_flask": FLASK}, trials=2)
        assert report["prediction"]["damage"] > 0
        if guide == "dodge":
            assert report["profile"]["dot_dps"] > 0 and report["profile"]["curse"]["delay"] > 0
            assert "without_curse" in report["alternatives"]
        elif guide == "shield":
            p = report["profile"]
            assert p["mana_cost"] / p["action_seconds"] == pytest.approx(before["offense"]["mana_cost_while_channelling"])
            assert p["life_cost"] / p["action_seconds"] == pytest.approx(before["offense"]["life_cost_while_channelling"])
            assert any("pulse" in warning for warning in report["warnings"])
        else:
            assert report["prediction"]["mana_flask_uses"] > 0
        assert client.call("list_sessions")["build_ids"] == [bid]
        after = client.call("get_stats", build_id=bid)["stats"]
        assert after["skills"] == before["skills"]
        assert after["offense"]["combined_dps"] == before["offense"]["combined_dps"]
    finally:
        client.close()


def test_uber_target_reaches_measurement_only_for_pinnacle(monkeypatch):
    from poe2_mcp import encounter_profile

    def measure(client, bid, *, enemy):
        assert enemy == "Uber"
        raise ValueError("Reached Uber measurement")

    monkeypatch.setattr(encounter_profile, "measure_profile", measure)
    scenario = dict(kind="pinnacle", uber=True, target_life=1000)
    with pytest.raises(ValueError, match="Reached Uber measurement"):
        run.forecast(object(), "test", scenario)
    for wrong in [dict(kind="boss"), dict(kind="mapping"), dict(uber=1)]:
        with pytest.raises(ValueError, match="uber"):
            run.scenario_inputs({**scenario, **wrong})


def test_live_uber_profile_counts_phase_pauses_and_warns_on_short_horizon():
    from contextlib import closing
    from poe2_mcp.pob_client import PoB2Client

    with closing(PoB2Client()) as client:
        bid = client.call("create_build", class_name="Witch", level=70)["build_id"]
        client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Spark"}], set_as_main=True)
        setup = dict(kind="pinnacle", uber=True, seconds=4, target_life=2, phases=[{"life": 1, "pause_after": 4},
                                                                                {"life": 1}])
        r = run.forecast(client, bid, setup, trials=1, trace_limit=20)
        assert r["enemy"] == "Uber" and r["prediction"]["phases_completed"] == 1
        assert r["prediction"]["outcome"] == "timeout" and r["prediction"]["target_life_remaining"] == 1
        assert r["prediction"]["dps"] == pytest.approx(0.25)
        assert any("pauses alone" in w for w in r["warnings"])
        assert any("raw boss life" in w for w in r["warnings"])
