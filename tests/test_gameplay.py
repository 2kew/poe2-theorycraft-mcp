"""Synthetic scoring fixtures only. These do not measure gameplay accuracy."""
import json
import shutil
import subprocess
import sys
from io import StringIO
from pathlib import Path

import pytest

from poe2_mcp import gameplay as gp


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setattr(gp.db, "connect_db", StringIO)
    monkeypatch.setattr(gp.db, "get_patch_info", lambda conn: {
        "pob2_commit": "fixture", "tree_version": "test", "freshness": {"status": "fresh"},
    })
    (tmp_path / "build.txt").write_text('<PathOfBuilding2><Build className="Ranger"/></PathOfBuilding2>')
    (tmp_path / "clip").write_bytes(b"fixture")
    (tmp_path / "copy").write_bytes(b"fixture")
    monkeypatch.setattr(gp, "_video", lambda path: (path.read_bytes().hex(), 100.0))

    class Worker:
        sessions = set()

        def call(self, action, **kwargs):
            if action == "import_build":
                self.sessions.add("new")
                return {"build_id": "new"}
            assert action == "delete_session"
            self.sessions.remove(kwargs["build_id"])

    def predict(*args, **kwargs):
        return {"profile": {"skill": "fixture"}, "scenario": {"kind": "boss", "seconds": 30},
                "prediction": {"outcome": "kill", "elapsed_seconds": 11, "mana_flask_uses": 2,
                               "life_flask_uses": 0, "death_probability": 0.2, "mana_wait_probability": 0.25}}

    monkeypatch.setattr(gp, "forecast", predict)
    plan = gp.Plan(patch="1.0.0", fights=[
        gp.Fight(id=str(i), session="day1", build="build.txt", target="boss", scenario={"target_life": 500}, split="holdout")
        for i in range(2)])
    frozen, observations = gp.prepare(tmp_path, plan, Worker())
    assert not Worker.sessions
    for i, row in enumerate(observations):
        row.update(start=10*i, end=10*i+10, clip="clip", outcome="kill", life_flask_uses=0,
                   mana_flask_uses=1, mana_wait=False, confirmed_in_game=True)
    return tmp_path, frozen, observations


def test_score_reports_misses_and_limits(batch):
    root, frozen, obs = batch
    obs[1]["outcome"] = "death"
    report = gp.score(root, frozen, obs)
    h = report["holdout"]
    assert h["within_tolerance"] == 0.5
    assert h["death_brier"] == pytest.approx(0.34)
    assert h["mana_flask_mae"] == 1
    assert h["mana_wait_brier"] == 0.0625
    assert h["unadjusted_fight_wilson_95"][0] < 0.5 < h["unadjusted_fight_wilson_95"][1]
    assert "wilson_95" not in h
    assert report["calibration"]["within_tolerance"] is None
    assert not report["sample_target_met"]
    obs[1].update(outcome="kill", end=19.99)
    assert gp.score(root, frozen, obs)["holdout"]["hits"] == 1
    obs[1].update(end=20)
    result = gp.score(root, frozen, obs)
    assert result["holdout"]["hits"] == 2 and not result["sample_target_met"]


@pytest.mark.parametrize("changes", [
    {"confirmed_in_game": 1}, {"confirmed_in_game": False}, {"start": True}, {"end": float("inf")},
    {"end": 10}, {"clip": "copy", "start": 9}, {"outcome": "timeout"}, {"patch": "different"},
    {"build_hash": "other"}, {"target": "another"}, {"mana_wait": 1}, {"mana_flask_uses": -1},
    {"start": 99, "end": 102}, {"outcome": "simulation"}, {"id": "0"},
])
def test_invalid_or_duplicate_observation(batch, changes):
    root, frozen, obs = batch
    obs[1].update(**changes)
    with pytest.raises(ValueError):
        gp.score(root, frozen, obs)


def test_cannot_drop_misses_or_edit_predictions(batch):
    root, frozen, obs = batch
    with pytest.raises(ValueError, match="exactly once"):
        gp.score(root, frozen, obs[:1])
    frozen["predictions"]["fights"]["0"]["split"] = "calibration"
    with pytest.raises(ValueError, match="changed"):
        gp.score(root, frozen, obs)
    frozen["checksum"] = gp._digest(frozen["predictions"])
    with pytest.raises(ValueError, match="separate"):
        gp.score(root, frozen, obs)
    (root / "calibration").write_bytes(b"independent")
    obs[0]["clip"] = "calibration"
    frozen["predictions"]["fights"]["0"]["session"] = obs[0]["session"] = "day0"
    frozen["checksum"] = gp._digest(frozen["predictions"])
    obs[1]["outcome"] = "death"
    report = gp.score(root, frozen, obs)
    assert report["calibration"]["hits"] == 1 and report["holdout"]["hits"] == 0


def test_timeouts_do_not_buy_success(batch):
    root, frozen, obs = batch
    for f in frozen["predictions"]["fights"].values():
        f["forecast"]["prediction"].update(outcome="timeout", elapsed_seconds=30)
    frozen["checksum"] = gp._digest(frozen["predictions"])
    for i, o in enumerate(obs):
        o.update(start=30*i, end=30*(i+1), outcome="timeout")
    h = gp.score(root, frozen, obs)["holdout"]
    assert h["outcome_accuracy"] == 1 and h["within_tolerance"] == 0
    assert h["median_relative_time_error"] is None


def test_cannot_open_files_outside_run(tmp_path):
    with pytest.raises(ValueError, match="inside"):
        gp._file(tmp_path, str(Path(__file__).resolve()))

def test_session_and_history_guards(batch):
    root, frozen, obs = batch
    report = gp.score(root, frozen, obs)
    assert report["session_count"] == 1 and not report["session_lower_bound_met"]
    with pytest.raises(ValueError, match="previous benchmark"):
        gp.score(root, frozen, obs, prior=[report])
    (root / "clip").write_bytes(b"re-encoded fixture")
    with pytest.raises(ValueError, match="previous benchmark"):
        gp.score(root, frozen, obs, prior=[report])


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="needs FFmpeg tools")
def test_cli_reads_video_stream_bounds(tmp_path, monkeypatch, capsys):
    # A blank clip tests media handling only, never earn a gameplay score from it.
    path = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=16x16:rate=2:duration=3",
                    "-f", "lavfi", "-i", "anullsrc=duration=6", "-c:v", "mpeg4", "-c:a", "aac", str(path)],
                   check=True)
    assert gp._video(path)[1] == 3
    with pytest.raises(ValueError, match="video stream"):
        gp._video(tmp_path / "missing.mp4")
    monkeypatch.setattr(sys, "argv", ["gameplay", "score", str(tmp_path)])
    record = {"fights": {}, "model": "fixture", "pob2_commit": "fixture", "patch": "1.0.0"}
    (tmp_path / "predictions.json").write_text(json.dumps({"predictions": record, "checksum": gp._digest(record)}))
    (tmp_path / "observations.json").write_text("[]")
    gp.main()
    result = json.loads(capsys.readouterr().out)
    assert result["holdout"]["n"] == 0 and not result["sample_target_met"]


PUBLIC = dict(video_id="youtube:abcd1234", creator="streamer", upload_date="2025-01-02",
              target_life_basis="datamined_table", target_life_reference="monster table row",
              patch_evidence="patch notes shown in VOD title", build_evidence="creator_pob_link",
              build_matched=True, unedited_vod=True, has_cuts=False, exposure="unseen",
              outcome_blind=True, preselected=True)


def _plan(fights, **extra):
    return gp.Plan(patch="1.0.0", fights=[gp.Fight(**{
        "build": "build.txt", "target": "boss", "scenario": {"target_life": 500}, **f}) for f in fights], **extra)


def _fill(root, observations, *, clips=False):
    for i, row in enumerate(observations):
        clip = f"clip{i}" if clips else "clip"
        (root / clip).write_bytes(f"fixture{i}".encode() if clips else b"fixture")
        row.update(start=0 if clips else 10*i, end=10 if clips else 10*i+10, clip=clip, outcome="kill",
                   life_flask_uses=0, mana_flask_uses=1, mana_wait=False, confirmed_in_game=True)
    return observations


@pytest.mark.parametrize("change", [{"exposure": "highlight_or_clip"}, {"exposure": "seen_before"},
                                    {"has_cuts": True}, {"unedited_vod": False}, {"outcome_blind": False},
                                    {"preselected": False}, {"build_evidence": "none"}, {"build_matched": False}])
def test_public_holdout_needs_strict_evidence(change):
    with pytest.raises(ValueError, match="retrospective"):
        gp.Fight(id="p", session="s", build="b", target="boss", scenario={}, split="holdout",
                 source={**PUBLIC, **change})
    gp.Fight(id="p", session="s", build="b", target="boss", scenario={}, split="retrospective",
             source={**PUBLIC, **change})


@pytest.mark.parametrize("change", [{"video_id": "https://youtu.be/abcd1234"}, {"target_life_basis": "fitted_from_video"},
                                    {"upload_date": "2999-01-01"}, {"patch_evidence": ""}])
def test_public_provenance_is_typed(change):
    with pytest.raises(ValueError):
        gp.PublicSource(**{**PUBLIC, **change})
    with pytest.raises(ValueError, match="public footage"):
        gp.Fight(id="p", session="s", build="b", target="boss", scenario={}, split="retrospective")


def test_retrospective_is_reported_separately(batch):
    root = batch[0]
    plan = _plan([dict(id="h", session="mine", split="holdout"),
                  dict(id="r", session="vod", split="retrospective", source={**PUBLIC, "exposure": "highlight_or_clip"})])
    frozen, obs = gp.prepare(root, plan, batch_worker())
    assert obs[1]["source_id"] == PUBLIC["video_id"] and "source_id" not in obs[0]
    report = gp.score(root, frozen, _fill(root, obs, clips=True))
    assert report["holdout"]["n"] == 1 and report["retrospective"]["n"] == 1
    assert set(report["retrospective_by_kind"]) == {"boss"} and report["by_kind"]["boss"]["n"] == 1
    assert not report["reliability_90_supported"]
    obs[1]["source_id"] = "youtube:other123"
    with pytest.raises(ValueError, match="planned public recording"):
        gp.score(root, frozen, obs)


def batch_worker():
    class Worker:
        def call(self, action, **kwargs):
            return {"build_id": "new"} if action == "import_build" else None
    return Worker()


def test_public_recording_cannot_span_splits_or_runs(batch):
    root = batch[0]
    with pytest.raises(ValueError, match="cannot span splits"):
        gp.prepare(root, _plan([dict(id="a", session="s1", split="holdout", source=PUBLIC),
                                dict(id="b", session="s2", split="retrospective", source=PUBLIC)]), batch_worker())
    frozen, obs = gp.prepare(root, _plan([dict(id="a", session="s1", split="holdout", source=PUBLIC)]), batch_worker())
    report = gp.score(root, frozen, _fill(root, obs, clips=True))
    # A new download of the same VOD in a renamed session is still the same recording.
    frozen, obs = gp.prepare(root, _plan([dict(id="a", session="s9", split="holdout", source=PUBLIC)]), batch_worker())
    obs = _fill(root, obs, clips=True)
    (root / "clip0").write_bytes(b"re-download")
    with pytest.raises(ValueError, match="previous benchmark"):
        gp.score(root, frozen, obs, prior=[report])


def test_independent_units_need_frozen_roster(batch, monkeypatch):
    root, frozen, obs = batch
    old = gp.score(root, frozen, obs)["independent_units"]
    assert not old["configured"] and not old["lower_bound_met"] and "roster" in old["reasons"][0]
    with pytest.raises(ValueError, match="one independent fight"):
        gp.prepare(root, _plan([dict(id="a", session="s1", split="holdout", source=PUBLIC),
                                dict(id="b", session="s2", split="holdout",
                                     source={**PUBLIC, "video_id": "youtube:efgh5678"})],
                               independent_units=["a", "b"]), batch_worker())
    with pytest.raises(ValueError, match="holdout fight"):
        gp.prepare(root, _plan([dict(id="a", session="s1", split="calibration")], independent_units=["a"]),
                   batch_worker())
    fights = [dict(id=str(i), session=f"s{i}", split="holdout") for i in range(35)]
    frozen, obs = gp.prepare(root, _plan(fights, independent_units=[f["id"] for f in fights]), batch_worker())
    obs = _fill(root, obs, clips=True)
    unit = gp.score(root, frozen, obs)["independent_units"]
    assert unit["lower_bound_met"] and unit["units"] == 35 and unit["wilson_95"][0] >= 0.9
    obs[0]["outcome"] = "death"
    unit = gp.score(root, frozen, obs)["independent_units"]
    assert not unit["lower_bound_met"] and "below 0.90" in unit["reasons"][0]
    frozen["predictions"]["independent_roster"] = None
    frozen["checksum"] = gp._digest(frozen["predictions"])
    assert not gp.score(root, frozen, obs)["independent_units"]["configured"]


def test_known_public_source_and_incomplete_history_are_rejected(batch):
    root = batch[0]
    plan = _plan([dict(id="a", session="s1", split="holdout", source=PUBLIC)])
    frozen, obs = gp.prepare(root, plan, batch_worker())
    obs = _fill(root, obs)
    with pytest.raises(ValueError, match="development source"):
        gp.score(root, frozen, obs, exposed={PUBLIC["video_id"]})
    with pytest.raises(ValueError, match="Invalid prior"):
        gp.score(root, frozen, obs, prior=[{"fights": [{}]}])


def test_roster_includes_all_units_without_renaming_channels(batch):
    root = batch[0]
    fights = [dict(id="a", session="s1", split="holdout", source=PUBLIC),
              dict(id="b", session="s2", split="holdout", source={**PUBLIC, "creator": "Streamer"})]
    with pytest.raises(ValueError, match="one creator"):
        gp.prepare(root, _plan(fights), batch_worker())
    fights[1]["source"]["video_id"] = "youtube:other123"
    with pytest.raises(ValueError, match="one independent fight"):
        gp.prepare(root, _plan(fights, independent_units=["a", "b"]), batch_worker())
    fights[1]["source"]["creator"] = "someoneelse"
    with pytest.raises(ValueError, match="every holdout"):
        gp.prepare(root, _plan(fights, independent_units=["a"]), batch_worker())


def test_synthetic_positive_gate_requires_unchanged_scoring_rules(batch, monkeypatch):
    root = batch[0]
    fights = [dict(id=str(i), session=f"s{i}", split="holdout") for i in range(35)]
    plan = _plan(fights, independent_units=[f["id"] for f in fights])
    frozen, obs = gp.prepare(root, plan, batch_worker())
    for i, row in enumerate(frozen["predictions"]["fights"].values()):
        row["forecast"] = json.loads(json.dumps(row["forecast"]))
        row["forecast"]["profile"]["skill"] = f"fixture{i % 3}"
        row["forecast"]["scenario"]["kind"] = ["mapping", "rare", "boss", "pinnacle", "emergency"][i % 5]
    frozen["checksum"] = gp._digest(frozen["predictions"])
    obs = _fill(root, obs, clips=True)
    assert gp.score(root, frozen, obs)["reliability_90_supported"]
    first = frozen["predictions"]["fights"]["0"]["forecast"]
    first["warnings"] = ["PoB2: Negative unreserved Spirit: -99"]
    frozen["checksum"] = gp._digest(frozen["predictions"])
    report = gp.score(root, frozen, obs)
    assert report["holdout"]["n"] == 35 and not report["reliability_90_supported"]
    del first["warnings"]
    frozen["checksum"] = gp._digest(frozen["predictions"])
    monkeypatch.setattr(gp, "_scoring_version", lambda: "changed")
    assert not gp.score(root, frozen, obs)["reliability_90_supported"]


SECONDARY_FIELDS = ("mana_wait", "mana_flask_uses", "life_flask_uses")


def _mixed_plan(root):
    plan = _plan([dict(id="c", session="cal", split="calibration"),
                  dict(id="h", session="mine", split="holdout"),
                  dict(id="r1", session="vod1", split="retrospective", source={**PUBLIC, "exposure": "seen_before"}),
                  dict(id="r2", session="vod2", split="retrospective",
                       source={**PUBLIC, "video_id": "youtube:efgh5678", "has_cuts": True})])
    frozen, obs = gp.prepare(root, plan, batch_worker())
    return frozen, _fill(root, obs, clips=True)


def test_retrospective_secondary_nulls_use_known_values_only(batch):
    root = batch[0]
    frozen, obs = _mixed_plan(root)
    checksum = frozen["checksum"]
    complete = gp.score(root, frozen, obs)
    assert complete["retrospective"]["mana_wait_n"] == 2 and complete["retrospective"]["life_flask_n"] == 2
    # Synthetic metadata: r1 shows only life flasks, r2 shows mana wait and mana flasks.
    obs[2].update(mana_wait=None, mana_flask_uses=None, life_flask_uses=3)
    obs[3].update(mana_wait=True, mana_flask_uses=1, life_flask_uses=None)
    report = gp.score(root, frozen, obs)
    json.dumps(report, allow_nan=False)
    retro = report["retrospective"]
    assert retro["mana_wait_brier"] == 0.5625 and retro["mana_wait_n"] == 1
    assert retro["mana_flask_mae"] == 1 and retro["mana_flask_n"] == 1
    assert retro["life_flask_mae"] == 3 and retro["life_flask_n"] == 1
    assert report["retrospective_by_kind"]["boss"] == retro
    rows = {r["id"]: r for r in report["fights"]}
    assert rows["r1"]["wait_error"] is None and rows["r1"]["mana_error"] is None and rows["r1"]["life_error"] == 3
    assert rows["r2"]["life_error"] is None and rows["r2"]["wait_error"] == 0.5625
    assert "unsighted" in report["retrospective_secondary_note"].casefold()
    # Primary scoring, holdout and calibration are untouched, and the frozen forecasts are unchanged.
    for key in ("n", "hits", "within_tolerance", "outcome_accuracy", "death_brier", "median_relative_time_error"):
        assert retro[key] == complete["retrospective"][key]
    for key in ("holdout", "calibration", "by_kind", "reliability_90_supported", "session_lower_bound_met",
                "independent_units", "limitations"):
        assert report[key] == complete[key]
    assert not any(k.endswith("_n") for k in report["holdout"]) and not any(k.endswith("_n") for k in report["calibration"])
    assert report["holdout"]["mana_wait_brier"] == 0.0625 and report["holdout"]["n"] == 1
    assert frozen["checksum"] == checksum == gp._digest(frozen["predictions"])
    # Session history guards still apply, and a report with nulls is itself a valid prior.
    with pytest.raises(ValueError, match="previous benchmark"):
        gp.score(root, frozen, obs, prior=[report])


def test_unknown_secondary_value_requires_public_source(batch):
    root = batch[0]
    frozen, obs = _mixed_plan(root)
    frozen["predictions"]["fights"]["r1"]["source"] = None
    frozen["checksum"] = gp._digest(frozen["predictions"])
    obs[2].update(source_id=None, mana_wait=None)
    with pytest.raises(ValueError, match="r1 leaves mana_wait null"):
        gp.score(root, frozen, obs)


def test_retrospective_with_no_visible_secondary_value(batch):
    root = batch[0]
    frozen, obs = _mixed_plan(root)
    for row in obs[2:]:
        row.update({field: None for field in SECONDARY_FIELDS})
    report = gp.score(root, frozen, obs)
    retro = report["retrospective"]
    # Null is not false or zero: an all-false fill would give a 0.0625 Brier and a mana flask error of 1.
    for name, count in (("mana_wait_brier", "mana_wait_n"), ("mana_flask_mae", "mana_flask_n"),
                        ("life_flask_mae", "life_flask_n")):
        assert retro[name] is None and retro[count] == 0
    assert retro["n"] == 2 and retro["within_tolerance"] == 1 and retro["death_brier"] == pytest.approx(0.04)
    assert report["holdout"]["mana_flask_mae"] == 1


@pytest.mark.parametrize("field", SECONDARY_FIELDS)
def test_secondary_nulls_rejected_for_holdout_and_calibration(batch, field):
    root, frozen, obs = batch
    obs[1][field] = None
    with pytest.raises(ValueError, match="Only retrospective"):
        gp.score(root, frozen, obs)
    frozen, obs = _mixed_plan(root)
    for index in (0, 1):
        trial = json.loads(json.dumps(obs))
        trial[index][field] = None
        with pytest.raises(ValueError, match="Only retrospective"):
            gp.score(root, frozen, trial)


@pytest.mark.parametrize("change", [
    {"mana_wait": 0}, {"mana_wait": "unknown"}, {"mana_wait": "null"}, {"mana_flask_uses": 1.0},
    {"mana_flask_uses": "1"}, {"life_flask_uses": True}, {"life_flask_uses": -1}, {"mana_flask_uses": float("nan")},
    {"mana_wait_visible": False}, {"life_flask_uses": []},
])
def test_retrospective_secondary_values_stay_typed(batch, change):
    root = batch[0]
    frozen, obs = _mixed_plan(root)
    obs[2].update(change)
    with pytest.raises(ValueError):
        gp.score(root, frozen, obs)


@pytest.mark.parametrize("field", SECONDARY_FIELDS)
def test_retrospective_secondary_keys_are_required(batch, field):
    root = batch[0]
    frozen, obs = _mixed_plan(root)
    del obs[2][field]
    with pytest.raises(ValueError):
        gp.score(root, frozen, obs)
