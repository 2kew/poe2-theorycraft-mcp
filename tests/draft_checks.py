"""What must be true of every draft, whatever the skill. Each check returns what is wrong, so one run shows everything."""
from __future__ import annotations

from typing import Any

from poe2_mcp import db, legality, server, skill_sources, upgrades
from poe2_mcp.pob_client import get_pob_client


def problems_of(draft: dict[str, Any], requested: str) -> list[str]:
    """`requested` is the name the player used for the skill."""
    client, build = get_pob_client(), draft["build_id"]
    stats = client.call("get_stats", build_id=build)["stats"]
    boss, out = draft.get("boss_damage"), []
    with db.connect_db() as conn:
        # 1. The headline is about the skill the player asked for.
        if not skill_sources.names_the_measured_skill(conn, stats, requested):
            out.append(f"asked for {requested}, measured {stats['offense'].get('main_skill_name')}")
        if boss and not skill_sources.names_the_measured_skill(conn, stats, boss["skill"]):
            out.append(f"the headline is about {boss['skill']}")
        # 2. One number: shown, graded, quoted and in the feel check.
        numbers = {"shown": draft["measured"]["damage"], "graded": draft["damage_budget"].get("graded_value"),
                   "quoted": server.get_build_stats(build)["dps_to_quote"]["main_skill"], "felt": server.audit_build_feel(build, stage_type="endgame")["dps"].get("graded_value")}
        if boss:
            numbers["headline"] = boss["dps"]
        if len({None if v is None else round(v) for v in numbers.values()}) != 1:
            out.append(f"different numbers: {numbers}")
        # 3. The listed supports are in what the player gets.
        copy = server.import_build(server.export_build(build)["pob_code"])["build_id"]
        try:
            groups = client.call("get_stats", build_id=copy)["stats"]["skills"]
        finally:
            client.call("delete_session", build_id=copy)
        linked = {g["name"] for grp in groups if grp.get("is_main") for g in grp["gems"] if g.get("support") and g.get("enabled", True)}
        if missing := set(draft["supports"]) - linked:
            out.append(f"supports not in the export: {sorted(missing)}")
        # 4. The game allows what is reserved.
        out += [p["message"] for p in legality.of_build(conn, stats)]
        if float(stats["defense"].get("spirit_unreserved") or 0) < 0 and not any("Spirit" in m for m in draft["not_good_yet"]):
            out.append("more Spirit reserved than there is, and the draft does not say so")
        # 5. Whatever the loop uses up has a source, or the draft says that it has none.
        if boss and boss.get("missing") and not any(boss["missing"] in m for m in draft["not_good_yet"]):
            out.append(f"needs {boss['missing']}, and the draft does not say so")
        if boss and not boss["dps"] and not boss.get("missing"):
            out.append("no damage on a lone boss, and nothing says what is missing")
        if boss and boss.get("whole_build") and 2 * boss["dps"] < boss["whole_build"]["dps"] and not any(boss["skill"] in m and "of the" in m for m in draft["not_good_yet"]):
            out.append("another skill carries the damage, and the draft does not say so")
        # 6. Upgrade advice understands the player's name for the skill.
        out += [i["why"] for i in upgrades.target_issues(conn, stats, expected_skill=requested) if i["kind"] == "skill_mismatch"]
    return out
