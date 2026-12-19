"""Local prediction and video annotation benchmark. No game hooks or external uploads."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import subprocess
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Literal

from datetime import date

from pydantic import Field, model_validator

from poe2_mcp import db
from poe2_mcp.encounter_runner import Inputs, forecast
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_codec import check_build_xml, decode_pob_code


class PublicSource(Inputs):
    """Provenance declared by the annotator for public footage. Declarations are not authentication."""
    video_id: str = Field(pattern=r"^(youtube|twitch|kick|other):[A-Za-z0-9_-]{4,64}$")
    creator: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    upload_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    # Target life must come from somewhere other than the footage being scored.
    target_life_basis: Literal["datamined_table", "in_game_tooltip", "third_party_calculator"]
    target_life_reference: str = Field(pattern=r"\S", max_length=300)
    patch_evidence: str = Field(pattern=r"\S", max_length=300)
    build_evidence: Literal["creator_pob_link", "creator_pob_export", "inventory_and_tree_on_screen", "none"]
    build_matched: bool
    unedited_vod: bool
    has_cuts: bool
    exposure: Literal["unseen", "seen_before", "highlight_or_clip"]
    outcome_blind: bool
    preselected: bool

    @model_validator(mode="after")
    def _date(self):
        if date.fromisoformat(self.upload_date) > date.today():
            raise ValueError("Upload date is in the future.")
        return self

    def holdout_problems(self):
        checks = {"unedited full VOD": self.unedited_vod and not self.has_cuts,
                  "footage not seen before predictions": self.exposure == "unseen",
                  "outcome not known when predicting": self.outcome_blind,
                  "fight chosen before viewing outcomes": self.preselected,
                  "build matched from creator evidence": self.build_matched and self.build_evidence != "none"}
        return [name for name, ok in checks.items() if not ok]


class Fight(Inputs):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    build: str
    target: str = Field(min_length=1)
    session: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    scenario: dict
    flask_overrides: dict | None = None
    combo: dict | None = None
    split: Literal["calibration", "holdout", "retrospective"]
    source: PublicSource | None = None

    @model_validator(mode="after")
    def _public_holdout(self):
        if self.split == "holdout" and self.source and (missing := self.source.holdout_problems()):
            raise ValueError(f"Public fight {self.id} cannot be holdout without: {', '.join(missing)}. "
                             "Use the retrospective split.")
        if self.split == "retrospective" and not self.source:
            raise ValueError("The retrospective split is for public footage with provenance.")
        return self


class Plan(Inputs):
    patch: str = Field(pattern=r"^\d+\.\d+(?:\.\d+)?[a-z]?$")
    fights: list[Fight] = Field(min_length=1)
    # Frozen roster for the independent-unit check: one holdout fight per creator (public) or session (private).
    independent_units: list[str] | None = None


def _unit(fight):
    return f"creator:{fight.source.creator.casefold()}" if fight.source else f"session:{fight.session}"


class Observation(Inputs):
    id: str
    patch: str
    build_hash: str
    target: str
    session: str
    clip: str
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    outcome: Literal["kill", "death", "timeout"]
    # Secondary endpoints. The keys are always required. Explicit null means "not visible in the footage"
    # and is accepted only for retrospective fights (checked in score). Null is never read as false or zero.
    mana_flask_uses: int | None = Field(ge=0)
    life_flask_uses: int | None = Field(ge=0)
    mana_wait: bool | None
    confirmed_in_game: bool
    source_id: str | None = None


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _file(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Use a local file inside the benchmark folder.")
    return path


def prepare(root: Path, plan: Plan, client) -> tuple[dict, list]:
    """Freeze the full roster before collecting outcomes. No clips or results are read."""
    if len({fight.id for fight in plan.fights}) != len(plan.fights):
        raise ValueError("Each fight needs a distinct ID.")
    sessions = {}
    for fight in plan.fights:
        if sessions.setdefault(fight.session, fight.split) != fight.split:
            raise ValueError("A play session cannot span splits.")
    sources = {}
    source_owners = {}
    for fight in plan.fights:
        if fight.source and sources.setdefault(fight.source.video_id, fight.split) != fight.split:
            raise ValueError("A public recording cannot span splits.")
        if fight.source:
            owner = (_unit(fight), fight.session)
            if source_owners.setdefault(fight.source.video_id, owner) != owner:
                raise ValueError("A single recording must have one creator and one session.")
    units = {}
    for fid in plan.independent_units or ():
        fight = next((f for f in plan.fights if f.id == fid), None)
        if fight is None or fight.split != "holdout":
            raise ValueError(f"Independent unit {fid} must be a planned holdout fight.")
        if _unit(fight) in units:
            raise ValueError(f"Choose only one independent fight per creator or session ({_unit(fight)}).")
        units[_unit(fight)] = fid
    if units and set(units) != {_unit(f) for f in plan.fights if f.split == "holdout"}:
        raise ValueError("Include one preselected fight from every holdout creator or private session.")
    with closing(db.connect_db()) as conn:
        patch = db.get_patch_info(conn)
    if patch["freshness"]["status"] != "fresh":
        raise ValueError("Refresh the PoB2 data before freezing a gameplay benchmark.")
    modules = ("encounter.py", "encounter_profile.py", "encounter_runner.py", "lua_shims.py")
    record = {"patch": plan.patch, "pob2_commit": patch["pob2_commit"],
              "model": _digest([Path(__file__).with_name(m).read_text(encoding="utf8") for m in modules]),
              "tree": patch["tree_version"], "fights": {}, "scoring_version": _scoring_version(),
              "independent_roster": {fid: unit for unit, fid in units.items()} if plan.independent_units else None}
    template = []
    cache = {}
    for fight in plan.fights:
        xml = decode_pob_code(_file(root, fight.build).read_text(encoding="utf-8-sig"), allow_remote=False)
        check_build_xml(xml)
        build_hash = _digest(xml)
        key = _digest([build_hash, fight.scenario, fight.flask_overrides, fight.combo])
        if key not in cache:
            bid = client.call("import_build", code_or_xml=xml)["build_id"]
            try:
                cache[key] = forecast(client, bid, fight.scenario, flask_overrides=fight.flask_overrides,
                                      combo=fight.combo, trials=50, compare=False)
            finally:
                client.call("delete_session", build_id=bid)
        result = cache[key]
        identity = dict(id=fight.id, session=fight.session, build_hash=build_hash, target=fight.target, patch=plan.patch)
        source = fight.source.model_dump() if fight.source else None
        record["fights"][fight.id] = dict(**identity, split=fight.split, forecast=result, source=source)
        extra = {"source_id": fight.source.video_id} if fight.source else {}
        template.append(dict(**identity, clip="", start=None, end=None, outcome=None, **extra,
                             mana_flask_uses=None, life_flask_uses=None, mana_wait=None, confirmed_in_game=False))
    return {"predictions": record, "checksum": _digest(record)}, template


def _video(path):
    """Bind annotations to actual video bytes and check clip boundaries. No content recognition."""
    try:
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mov,matroska,webm,mp4,m4a,3gp,3g2,mj2",
             "-select_streams", "V:0", "-show_entries", "stream=duration:stream_tags=DURATION",
             "-of", "json", str(path)],
            capture_output=True, check=True, timeout=30,
        )
        stream = json.loads(proc.stdout)["streams"][0]
        if "duration" in stream:
            seconds = float(stream["duration"])
        else:
            h, m, s = stream["tags"]["DURATION"].split(":")
            seconds = int(h)*3600 + int(m)*60 + float(s)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except FileNotFoundError as exc:
        raise ValueError("Install ffprobe on PATH before scoring video.") from exc
    except (OSError, subprocess.SubprocessError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Cannot read video stream duration for {path.name}. Use a timed MP4, MKV or WebM.") from exc
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest(), seconds


def _wilson(hits, n):
    z = 1.96
    p = hits / n
    middle = p + z*z/(2*n)
    delta = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n))
    return [max(0, (middle-delta)/(1+z*z/n)), min(1, (middle+delta)/(1+z*z/n))]


SECONDARY = (("mana_wait", "wait_error", "mana_wait_brier"), ("mana_flask_uses", "mana_error", "mana_flask_mae"),
             ("life_flask_uses", "life_error", "life_flask_mae"))
SECONDARY_NOTE = ("Retrospective mana wait, mana flask and life flask metrics use only fights where that value was "
                  "visible. Each *_n field is its denominator; a metric is null when no fight showed it. "
                  "Unsighted values are never counted as false or zero.")


def _metrics(rows, *, partial=False):
    """Holdout and calibration rows always carry every secondary error. Retrospective rows (partial) may not."""
    if not rows:
        return {"n": 0, "within_tolerance": None}
    n = len(rows)
    hits = sum(row["match"] for row in rows)
    errors = [r["timing_error"] for r in rows if r["timing_error"] is not None]
    mean = statistics.mean
    result = dict(n=n, hits=hits, within_tolerance=hits/n, unadjusted_fight_wilson_95=_wilson(hits, n),
                  outcome_accuracy=mean(r["correct_outcome"] for r in rows),
                  timed_matches=len(errors), median_relative_time_error=statistics.median(errors) if errors else None,
                  death_brier=mean(r["death_error"] for r in rows))
    for _, error, name in SECONDARY:
        known = [r[error] for r in rows if r[error] is not None]
        if not partial and len(known) != n:
            raise ValueError("Only retrospective fights may leave secondary endpoints unsighted.")
        result[name] = mean(known) if known else None
        if partial:
            result[name.rsplit("_", 1)[0] + "_n"] = len(known)
    return result


def _independent(record, rows):
    """One frozen fight per independent creator or session, scored with a Wilson 95% lower bound."""
    roster = record.get("independent_roster")
    if not roster:
        return {"configured": False, "lower_bound_met": False,
                "reasons": ["Prediction file has no frozen independent-unit roster. Freeze one in a new benchmark."]}
    by_id = {r["id"]: r for r in rows}
    reasons = []
    if any(by_id[f]["split"] != "holdout" for f in roster):
        reasons.append("Every independent unit must be a holdout fight.")
    units = Counter(roster.values())
    if len(units) != len(roster):
        reasons.append("Independent units repeat a creator or session.")
    sessions = Counter(by_id[f]["session"] for f in roster)
    if any(n > 1 for n in sessions.values()):
        reasons.append("Independent units share a play session.")
    hits = sum(by_id[f]["match"] for f in roster)
    interval = _wilson(hits, len(roster))
    if interval[0] < 0.90:
        reasons.append(f"Wilson 95% lower bound {interval[0]:.3f} over {len(roster)} independent units is below 0.90.")
    return {"configured": True, "units": len(roster), "hits": hits, "wilson_95": interval,
            "roster": roster, "lower_bound_met": not reasons, "reasons": reasons}


def _scoring_version():
    return _digest(Path(__file__).read_text(encoding="utf8"))


def score(root: Path, frozen: dict, observations: list, *, prior=(), exposed=()) -> dict:
    record = frozen["predictions"]
    if frozen["checksum"] != _digest(record):
        raise ValueError("Prediction file changed. Start a new benchmark.")
    roster = record["fights"]
    if not isinstance(observations, list):
        raise ValueError("Expected a list of observations.")
    observed = [Observation.model_validate(row) for row in observations]
    if Counter(o.id for o in observed) != Counter(roster.keys()):
        raise ValueError("Score every planned fight exactly once, including deaths and timeouts.")
    try:
        seen_sessions = {row["session"] for report in prior for row in report["fights"]}
        seen_clips = {row["video_id"] for report in prior for row in report["fights"]}
        seen_sources = {row.get("source_id") for report in prior for row in report["fights"]} - {None}
    except (KeyError, TypeError) as exc:
        raise ValueError("Invalid prior report. Each fight needs session and video_id.") from exc
    source_splits = {}
    media = {}
    intervals = defaultdict(list)
    splits = {}
    rows = []
    for obs in observed:
        if not obs.confirmed_in_game:
            raise ValueError("Only confirmed gameplay annotations can be scored.")
        fight = roster[obs.id]
        unsighted = [field for field, _, _ in SECONDARY if getattr(obs, field) is None]
        if unsighted and (fight["split"] != "retrospective" or not fight.get("source")):
            raise ValueError(f"{obs.id} leaves {', '.join(unsighted)} null. Only retrospective public footage may "
                             "mark a secondary endpoint as not visible; record every value for calibration and holdout.")
        if any(fight[k] != getattr(obs, k) for k in ("patch", "target", "build_hash", "session")):
            raise ValueError(f"{obs.id} does not match its planned build, patch or target.")
        source = fight.get("source")
        source_id = source["video_id"] if source else None
        if obs.source_id != source_id:
            raise ValueError(f"{obs.id} does not name its planned public recording.")
        if source_id and source_splits.setdefault(source_id, fight["split"]) != fight["split"]:
            raise ValueError("Keep calibration, holdout and retrospective recordings separate.")
        if fight["split"] == "holdout" and source_id in exposed:
            raise ValueError("A development source cannot be used as holdout footage.")
        if fight["split"] == "holdout" and source_id in seen_sources:
            raise ValueError("A previous benchmark already used this recording or session.")
        forecast_data = fight["forecast"]
        pred, scenario = forecast_data["prediction"], forecast_data["scenario"]
        path = _file(root, obs.clip)
        if path not in media:
            media[path] = _video(path)
        video_id, duration = media[path]
        if fight["split"] == "holdout" and (obs.session in seen_sessions or video_id in seen_clips):
            raise ValueError("A previous benchmark already used this recording or session.")
        if splits.setdefault(video_id, (fight["split"], obs.session)) != (fight["split"], obs.session):
            raise ValueError("Keep calibration, holdout and retrospective recordings separate.")
        elapsed = obs.end - obs.start
        if (elapsed <= 0 or obs.end > duration or elapsed > scenario["seconds"] + 0.05
                or (obs.outcome == "timeout" and abs(elapsed - scenario["seconds"]) > 0.05)):
            raise ValueError(f"{obs.id} has impossible timestamps or a timeout at the wrong horizon.")
        if any(a < obs.end and b > obs.start for a, b in intervals[video_id]):
            raise ValueError("Overlapping footage cannot be counted twice.")
        intervals[video_id].append((obs.start, obs.end))
        same = obs.outcome == pred["outcome"]
        # Timeouts are censored observations. They cannot earn a timing success by construction.
        error = abs(pred["elapsed_seconds"] - elapsed)/elapsed if same and obs.outcome != "timeout" else None
        rows.append(dict(id=obs.id, kind=scenario["kind"], split=fight["split"], video_id=video_id,
                         source_id=source_id, creator=source["creator"] if source else None, session=obs.session, build=fight["build_hash"], skill=forecast_data["profile"]["skill"],
                         prediction=pred["outcome"], observed=obs.outcome,
                         predicted_seconds=pred["elapsed_seconds"], observed_seconds=elapsed,
                         correct_outcome=same, timing_error=error, match=error is not None and error <= 0.1 + 1e-12,
                         death_error=(pred["death_probability"] - (obs.outcome == "death"))**2,
                         wait_error=None if obs.mana_wait is None else (pred["mana_wait_probability"] - obs.mana_wait)**2,
                         mana_error=None if obs.mana_flask_uses is None else abs(pred["mana_flask_uses"] - obs.mana_flask_uses),
                         life_error=None if obs.life_flask_uses is None else abs(pred["life_flask_uses"] - obs.life_flask_uses)))
    held = [r for r in rows if r["split"] == "holdout"]
    metrics = _metrics(held)
    counts = Counter(r["kind"] for r in held)
    reasons = []
    if len(held) < 30:
        reasons.append("Fewer than 30 held-out fights.")
    if len({r["skill"] for r in held}) < 3 or len({r["video_id"] for r in held}) < 3:
        reasons.append("Need at least three distinct measured main skills and three held-out recordings.")
    if any(counts[k] < 5 for k in ("mapping", "rare", "boss", "pinnacle", "emergency")):
        reasons.append("Need at least five held-out fights per encounter type.")
    if not held or metrics["within_tolerance"] < 0.90:
        reasons.append("Fewer than 90% of held-out fights match outcome and time within 10%.")
    # Repeated attempts within one session are correlated. Give each session one vote.
    grouped = defaultdict(list)
    for row in held:
        grouped[row["session"]].append(row["match"])
    successes = sum(all(group) for group in grouped.values())
    interval = _wilson(successes, len(grouped)) if grouped else None
    independent = _independent(record, rows)
    impossible = [f["id"] for f in held if any(
        warning.startswith(("PoB2: Negative unreserved Spirit", "PoB2: Unmet "))
        for warning in roster[f["id"]]["forecast"].get("warnings", [])
    )]
    if impossible:
        independent["reasons"].append("PoB2 reported unmet requirements or overspent Spirit in " + ", ".join(impossible))
        independent["lower_bound_met"] = False
    same_rules = record.get("scoring_version") == _scoring_version()
    if not same_rules:
        independent["reasons"].append("Scoring rules are missing or changed since preparation.")
        independent["lower_bound_met"] = False
    retro = [r for r in rows if r["split"] == "retrospective"]
    return {
        "session_count": len(grouped), "perfect_sessions": successes, "perfect_session_wilson_95": interval,
        "session_lower_bound_met": bool(not reasons and interval and interval[0] >= 0.90),
        "independent_units": independent,
        "reliability_90_supported": bool(not reasons and interval and interval[0] >= 0.90 and independent["lower_bound_met"]),
        "prior_reports_checked": len(prior), "development_sources_checked": len(exposed),
        "scoring_version_matched": same_rules,
        "history_scope": "Only the supplied earlier reports and development source IDs were checked.",
        "patch_source": "declared by recorder, not verified from video",
        "provenance": "Public footage provenance and holdout checklist are annotator declarations, not authentication.",
        "scope": "User-annotated footage, outcome and timing only. Review annotations and split independence manually.",
        "patch": record["patch"], "pob2_commit": record["pob2_commit"], "model": record["model"],
        "sample_target_met": not reasons, "limitations": reasons, "holdout": metrics,
        "by_kind": {k: _metrics([r for r in held if r["kind"] == k]) for k in counts},
        "calibration": _metrics([r for r in rows if r["split"] == "calibration"]),
        "retrospective": _metrics(retro, partial=True),
        "retrospective_by_kind": {k: _metrics([r for r in retro if r["kind"] == k], partial=True)
                                  for k in Counter(r["kind"] for r in retro)},
        "retrospective_note": "Pre-seen or edited public footage. Never pooled with holdout or used for reliability claims.",
        "retrospective_secondary_note": SECONDARY_NOTE,
        "fights": rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "score"])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--prior", type=Path, action="append", default=[], help="Earlier score report. Repeat for each run.")
    parser.add_argument("--exclude-sources", type=Path, help="Text file of previously seen platform IDs, one per line.")
    args = parser.parse_args()
    root = args.folder.resolve()

    def read(name):
        return json.loads(_file(root, name).read_text(encoding="utf-8-sig"))

    if args.action == "prepare":
        plan = Plan.model_validate(read("plan.json"))
        if any((root / name).exists() for name in ("predictions.json", "observations.json")):
            parser.error("Use a new folder to avoid overwriting a benchmark.")
        with closing(PoB2Client()) as client:
            predictions, template = prepare(root, plan, client)
        for name, content in (("predictions.json", predictions), ("observations.json", template)):
            with (root / name).open("x", encoding="utf8") as stream:
                json.dump(content, stream, indent=2, allow_nan=False)
        print(f"Prepared {len(template)} predictions. Fill observations.json from real gameplay.")
    else:
        prior = [json.loads(p.read_text(encoding="utf-8-sig")) for p in args.prior]
        exposed = set()
        if args.exclude_sources:
            exposed = {line.strip() for line in args.exclude_sources.read_text(encoding="utf-8-sig").splitlines() if line.strip()}
        report = score(root, read("predictions.json"), read("observations.json"), prior=prior, exposed=exposed)
        print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
