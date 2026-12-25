"""Burst-window rotations for skills whose damage is split across stat sets (Essence Drain hit + debuff)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poe2_mcp import skill_windows as sw

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "guides" / "fresh-dodge-e19c.guide.json"


def _ed(hit_dps: float, dot_dps: float, current_set: int = 1) -> list[dict]:
    base = {"role": "main", "skill": "Essence Drain", "group": 1, "matches": True, "action_time": 0.462428,
            "uses_per_second": 2.1625, "mana_cost": 74}
    return [
        {**base, "stat_set_index": 1, "stat_set_label": "Projectile", "current": current_set == 1,
         "hit_dps": hit_dps, "dot_dps": 0, "average_hit": hit_dps / 2.1625},
        {**base, "stat_set_index": 2, "stat_set_label": "Damage over Time", "current": current_set == 2,
         "hit_dps": 0, "dot_dps": dot_dps, "duration": 6.534},
    ]


DESPAIR = {"role": "curse", "skill": "Despair", "group": 3, "matches": True, "stat_set_index": 1, "current": True,
           "action_time": 0.343137, "curse_delay": 1.518, "duration": 14.685, "hit_dps": 0, "dot_dps": 0,
           "mana_cost": 204}

CURSED = _ed(16018.71875, 8735.79) + [DESPAIR]
UNCURSED = _ed(12814.975, 6988.63)


def test_despair_rotation_beats_unassisted_without_double_counting() -> None:
    res = sw.rank_rotations(CURSED, UNCURSED, active_seconds=1.0, period_seconds=4.0)
    by = {r["rotation"]: r for r in res["rotations"]}
    kept = by["Despair kept up + Essence Drain"]
    bare = by["Essence Drain only, no curse"]
    # Despair lasts 14.685 s, so it is recast every 3 windows: 1 + 2 + 2 Essence Drains per 3 windows.
    assert kept["curse_every_windows"] == 3
    assert kept["main_uses_per_window"] == pytest.approx(5 / 3, abs=1e-3)
    assert kept["dot_dps"] == pytest.approx(8735.8, abs=0.5) and kept["dot_uptime"] == 1.0
    assert kept["dps"] == pytest.approx(8735.79 + (5 / 3) * 7407.5 / 4, abs=1)
    # The guide's simpler estimate: two uncursed hits per window and one ongoing debuff, about 9,950.
    assert bare["dps"] == pytest.approx(6988.63 + 2 * 5926 / 4, abs=1)
    assert res["best"] == "Despair kept up + Essence Drain" and kept["rank"] == 1 and bare["rank"] == 2
    assert kept["mana_per_window"] == pytest.approx((5 / 3) * 74 + 204 / 3, abs=0.1)
    assert any("1.861 s" in a and "uncursed" in a for a in res["assumptions"])
    timings = {(t["skill"], t["stat_set"]): t for t in res["timings"]}
    assert timings[("Despair", 1)]["curse_delay"] == 1.518
    assert timings[("Essence Drain", "Damage over Time")]["duration"] == 6.534
    assert timings[("Essence Drain", "Projectile")]["curse_delay"] is None
    assert res["suggestions"] and "stat_set_index 2" in res["suggestions"][0]


def test_curse_that_does_not_fit_is_infeasible_and_short_debuff_loses_uptime() -> None:
    res = sw.rank_rotations(CURSED, UNCURSED, active_seconds=0.5, period_seconds=4.0)
    by = {r["rotation"]: r for r in res["rotations"]}
    assert by["Despair kept up + Essence Drain"]["feasible"] is False
    assert "do not fit" in by["Despair kept up + Essence Drain"]["reason"]
    rows = _ed(16000, 8000)
    rows[1]["duration"] = 2.0
    alone = sw.rank_rotations(rows, active_seconds=1.0, period_seconds=4.0)["rotations"][0]
    # Applied at 0.462 and 0.925 s, gone at 2.925 s, back at 4.462 s: 1.537 s of 4 s without the debuff.
    assert alone["dot_uptime"] == pytest.approx(1 - 1.537 / 4, abs=1e-3)


def test_short_curse_blends_with_uncursed_values() -> None:
    short = {**DESPAIR, "duration": 2.0}
    res = sw.rank_rotations(_ed(16000, 8000) + [short], _ed(12000, 6000), active_seconds=1.0, period_seconds=4.0)
    kept = res["rotations"][[r["rotation"] for r in res["rotations"]].index("Despair kept up + Essence Drain")]
    assert kept["curse_every_windows"] == 1 and "50%" in kept["curse"]
    assert kept["dps"] == pytest.approx(0.5 * (8000 + 16000 / 2.1625 / 4) + 0.5 * (6000 + 12000 / 2.1625 / 4), abs=1)


def test_unknown_duration_is_reported_not_guessed() -> None:
    rows = _ed(16000, 8000)
    del rows[1]["duration"]
    rot = sw.rank_rotations(rows)["rotations"][0]
    assert rot["dps"] is None and rot["feasible"] is False
    assert "duration" in rot["unknown"]


class _FakeClient:
    def __init__(self, rows, uncursed=None):
        self.rows, self.uncursed, self.calls = rows, uncursed, []

    def call(self, action, **params):
        self.calls.append((action, params))
        if action == "clone_build":
            return {"build_id": "copy"}
        if action == "skill_windows":
            if params.get("disable_groups"):
                return {"main_group": 1, "rows": self.uncursed}
            return {"main_group": 1, "rows": self.rows, "enemy": "Boss"}
        return {}


def test_single_stat_set_skill_returns_empty_without_pob_work() -> None:
    client = _FakeClient([])
    stats = {"offense": {"available_stat_sets": []}}
    assert sw.measure_window(client, "b", stats) == {}
    assert client.calls == []


def test_alternate_set_without_missed_damage_returns_empty_and_deletes_copy() -> None:
    rows = _ed(16000, 0)
    rows[1]["hit_dps"] = 15000  # another hit view, nothing the shown set lacks
    client = _FakeClient(rows)
    stats = {"offense": {"available_stat_sets": [{"index": 1}, {"index": 2}]}}
    assert sw.measure_window(client, "b", stats) == {}
    assert [a for a, _ in client.calls] == ["clone_build", "skill_windows", "delete_session"]


def test_measure_window_disables_only_curse_groups_on_the_copy() -> None:
    client = _FakeClient(CURSED, UNCURSED)
    stats = {"offense": {"available_stat_sets": [{"index": 1}, {"index": 2}]}}
    res = sw.measure_window(client, "b", stats)
    assert res["best"] == "Despair kept up + Essence Drain" and res["enemy"] == "Boss"
    second = [p for a, p in client.calls if a == "skill_windows"][1]
    assert second["build_id"] == "copy" and second["disable_groups"] == [3]
    assert client.calls[-1] == ("delete_session", {"build_id": "copy"})
    assert all(p.get("build_id") != "b" for a, p in client.calls if a != "clone_build")


@pytest.mark.skipif(not GUIDE.exists(), reason="local fresh-dodge-e19c guide not present")
def test_live_essence_drain_lich_windows() -> None:
    from poe2_mcp.pob_client import PoB2Client

    code = json.loads(GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][-1]["pob_code"]
    client = PoB2Client()
    try:
        imported = client.call("import_build", code_or_xml=code, name="window-live")
        bid, stats = imported["build_id"], imported["stats"]
        res = sw.measure_window(client, bid, stats)
        timings = {(t["skill"], t["stat_set"]): t for t in res["timings"]}
        assert timings[("Essence Drain", "Damage over Time")]["duration"] == pytest.approx(6.534, abs=1e-3)
        assert timings[("Essence Drain", "Projectile")]["action_time"] == pytest.approx(0.449, abs=1e-3)  # PoB2 0.28.1: Potent Incantation no longer slows casting
        assert timings[("Despair", "Despair")]["curse_delay"] == pytest.approx(1.518, abs=1e-3)
        assert timings[("Despair", "Despair")]["action_time"] == pytest.approx(0.335, abs=1e-3)
        by = {r["rotation"]: r for r in res["rotations"]}
        assert by["Despair kept up + Essence Drain"]["dot_dps"] == pytest.approx(8861.5, abs=2)  # and a passive that weakens cursed enemies now counts
        assert by["Essence Drain only, no curse"]["dps"] == pytest.approx(9860, abs=10)
        assert res["best"] == "Despair kept up + Essence Drain"
        # The build itself is untouched: same shown set and headline, and the copy is gone.
        after = client.call("get_stats", build_id=bid)["stats"]["offense"]
        assert after["combined_dps"] == pytest.approx(stats["offense"]["combined_dps"])
        assert after["main_skill_stat_set_index"] == stats["offense"]["main_skill_stat_set_index"]
        assert client.call("list_sessions")["build_ids"] == [bid]
    finally:
        client.close()


def test_uncertain_and_extreme_windows():
    failed = _ed(1000, 200)
    failed[1]["matches"] = False
    for incomplete in (failed, _ed(1000, 200) + [dict(DESPAIR, group=1)]):
        result = sw.measure_window(_FakeClient(incomplete), "b", {"offense": {"available_stat_sets": [1, 2]}})
        assert result["best"] is None and result["unknown"]
    for broken in (UNCURSED[:1], [UNCURSED[0], dict(UNCURSED[1], matches=False)]):
        result = sw.rank_rotations(CURSED, broken)
        assert all(not r["feasible"] for r in result["rotations"] if "no curse" in r["rotation"])
        assert not sw.rank_rotations(CURSED[:2] + [dict(DESPAIR, duration=2)], broken)["best"]
    rows = _ed(1000, 200)
    rows[0]["uses_per_second"] = 0
    assert sw.rank_rotations(rows)["best"] is None
    assert sw.rank_rotations([dict(r, skill="Different modes") for r in UNCURSED])["best"] is None
    result = sw.rank_rotations(CURSED + [dict(DESPAIR, skill="Another curse")], UNCURSED)
    assert result["best"] == "Essence Drain only, no curse"
    assert sw._dot_uptime([[0.4, 0.8]], 0.1, 4) == pytest.approx(0.05)
    assert not sw.rank_rotations(UNCURSED, active_seconds=1e20, period_seconds=1e20)["best"]
    with pytest.raises(ValueError):
        sw.rank_rotations(UNCURSED, period_seconds=float("inf"))
