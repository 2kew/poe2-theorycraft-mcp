"""Search for strong builds nobody wrote down: every class and ascendancy, its best-measured main skills, each fully drafted.

    python scripts/discover_builds.py [level] [skills_per_ascendancy]

Results go to _scratch/discovery/: ranks.jsonl (skills measured per class), drafts.jsonl (one finished draft per line,
with its grade, measured numbers and PoB2 code) and leaderboard.md. A run can be stopped and started again: work that is
already in the files is skipped. Everything runs in the local PoB2 engine; nothing is fetched from the internet.
"""

from __future__ import annotations

import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from poe2_mcp import drafting, guides, server
from poe2_mcp.pob_client import get_pob_client

OUT = Path(__file__).resolve().parent.parent / "_scratch" / "discovery"
_GRADES = {"S+": 6, "S": 5, "A": 4, "B": 3, "C": 2, "D": 1}


def _read(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _append(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _classes() -> dict[str, list[str]]:
    with server._conn() as conn:
        names = [r["name"] for r in conn.execute("SELECT name FROM classes ORDER BY id")]
        return {name: drafting._ascendancies(conn, name) for name in names}


def _candidates(rank: dict[str, Any], per_ascendancy: int) -> list[dict[str, Any]]:
    """The strongest usable skills, with the best minion skill always included so summoners get a fair test."""
    # A mount carries the character, and a skill that needs Glory or charges is a finisher: neither is a main skill.
    rows = [r for r in rank["skills"] if not r.get("attributes_missing") and not r.get("needs_resource") and "mount" not in r["skill"].lower()]
    picked = rows[:per_ascendancy]
    minion = next((r for r in rows if r.get("minions")), None)
    if minion and minion not in picked:
        picked.append(minion)
    return picked


def _draft(class_name: str, ascendancy: str, skill: str, level: int, flags: list[str]) -> dict[str, Any]:
    started = time.time()
    res = server.draft_stage(skill, level, class_name=class_name, ascendancy=ascendancy, stage_type="endgame")
    build_id = res["build_id"]
    try:
        code = guides.export_build(get_pob_client(), build_id)["pob_code"]
    finally:
        get_pob_client().call("delete_session", build_id=build_id)
    stage = res.get("guide_stage") or {}
    return {
        "class": class_name, "ascendancy": ascendancy, "skill": skill, "level": level,
        "grade": res.get("grade"), "measured": res.get("measured"), "not_good_yet": res.get("not_good_yet"),
        "supports": res.get("supports"), "extras": [a.get("skill") for a in res.get("auras") or []], "flags": flags,
        "weapon": next((g.get("target_base") for g in stage.get("gear_priorities") or [] if g.get("slot") == "Weapon 1"), None),
        "seconds": round(time.time() - started), "pob_code": code,
    }  # fmt: skip


def _leaderboard(drafts: list[dict[str, Any]]) -> str:
    ok = [d for d in drafts if not d.get("error")]
    ok.sort(key=lambda d: (_GRADES.get(d.get("grade") or "", 0), (d.get("measured") or {}).get("damage") or 0), reverse=True)
    lines = ["| # | Grade | Class / Ascendancy | Main skill | Damage | Life + ES | Phys hit | Extras | Caution |", "|---|---|---|---|---|---|---|---|---|"]
    for i, d in enumerate(ok, 1):
        m = d.get("measured") or {}
        pool = (m.get("life") or 0) + (m.get("energy_shield") or 0)
        lines.append(
            f"| {i} | {d.get('grade')} | {d['class']} / {d['ascendancy']} | {d['skill']} | {m.get('damage', 0):,.0f} | {pool:,.0f} | "
            f"{m.get('physical_hit_survived', 0):,.0f} | {', '.join(x for x in d.get('extras') or [] if x)} | {', '.join(d.get('flags') or [])} |"
        )
    failed = [d for d in drafts if d.get("error")]
    if failed:
        lines += ["", "Failed drafts:", *(f"- {d['class']} / {d['ascendancy']} / {d['skill']}: {d['error']}" for d in failed)]
    return "\n".join(lines) + "\n"


def main() -> None:
    level = int(sys.argv[1]) if len(sys.argv) > 1 else 90
    per = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    OUT.mkdir(parents=True, exist_ok=True)
    ranks_path, drafts_path = OUT / "ranks.jsonl", OUT / "drafts.jsonl"
    ranks = {r["class"]: r for r in _read(ranks_path) if r.get("level") == level}
    done = {(d["class"], d["ascendancy"], d["skill"]) for d in _read(drafts_path) if d.get("level") == level}
    for class_name, ascendancies in _classes().items():
        if class_name not in ranks:
            # The comparison build has no passives yet, so the ranking is the same for every ascendancy of the class.
            rank = server.rank_main_skills(class_name, level, top=40)
            ranks[class_name] = {"class": class_name, "level": level, "skills": rank["skills"]}
            _append(ranks_path, ranks[class_name])
            print(f"ranked {class_name}: {', '.join(r['skill'] for r in rank['skills'][:6])}", flush=True)
        for ascendancy in ascendancies:
            for row in _candidates(ranks[class_name], per):
                key = (class_name, ascendancy, row["skill"])
                if key in done:
                    continue
                try:
                    # PoB2's figure for these is a best case: the leaderboard says so next to the number.
                    flags = [f for f in ("needs_setup", "held_down", "every_hit_counted", "minions") if row.get(f)]
                    result = _draft(class_name, ascendancy, row["skill"], level, flags)
                except Exception as exc:  # one broken draft must not stop the search
                    result = {"class": class_name, "ascendancy": ascendancy, "skill": row["skill"], "level": level,
                              "error": f"{type(exc).__name__}: {exc}"[:400], "trace": traceback.format_exc()[-1500:]}
                _append(drafts_path, result)
                done.add(key)
                m = result.get("measured") or {}
                print(f"{class_name}/{ascendancy}/{row['skill']}: {result.get('grade') or result.get('error')} {m.get('damage', '')}", flush=True)
                (OUT / "leaderboard.md").write_text(_leaderboard([d for d in _read(drafts_path) if d.get("level") == level]), encoding="utf-8")


if __name__ == "__main__":
    main()
