"""no_minions (no_pets) and no_totems: limits, skill checks, discovery filtering and passive budgets for comparisons."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from poe2_mcp import db, discovery, discovery_experiment as de, player_limits as pl

NO_PETS_OR_TOTEMS = {"no_pets": True, "no_totems": True}


@pytest.fixture(scope="module")
def live() -> sqlite3.Connection:
    """The real index, opened read-only."""
    if not Path(db.DB_PATH).exists():
        pytest.skip("the game data index is not built")
    conn = sqlite3.connect(f"file:{Path(db.DB_PATH).as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    yield conn
    conn.close()


# ---------------------------------------------------------------- limits


def test_no_pets_is_an_alias_for_no_minions() -> None:
    assert pl.normalize_limits({"no_pets": True, "no_totems": True}) == {"no_minions": True, "no_totems": True}
    assert pl.normalize_limits({"no_pets": True, "no_minions": True}) == {"no_minions": True}
    assert pl.normalize_limits({"no_pets": None, "no_minions": False}) == {"no_minions": False}
    with pytest.raises(ValueError, match="mean the same thing"):
        pl.normalize_limits({"no_pets": True, "no_minions": False})
    with pytest.raises(ValueError, match="true or false"):
        pl.normalize_limits({"no_totems": "yes"})
    with pytest.raises(ValueError, match="Unknown"):
        pl.normalize_limits({"no_pet": True})


@pytest.mark.parametrize(("name", "kind"), [
    ("Skeletal Warrior", "minion"), ("Tame Beast", "minion"), ("Wolf Pack", "minion"), ("Raise Zombie", "minion"),
    ("Pain Offering", "minion"), ("Fervent Cry", "minion"), ("Unearth", "minion"),
    ("Bidding I", "minion"), ("Minion Pact I", "minion"), ("Danse Macabre", "minion"), ("Viridi's Lead", "minion"),
    ("Spell Totem", "totem"), ("Artillery Ballista", "totem"), ("Shockwave Totem", "totem"),
    ("Hardy Totems I", "totem"), ("Urgent Totems I", "totem"), ("Splinter Totem I", "totem"),
    ("Essence Drain", None), ("Despair", None), ("Pounce", None), ("Arc", None),
    ("Ancestral Call I", None), ("Brambleslam", None),
])
def test_excluded_skill_reads_gem_tags_and_types(live: sqlite3.Connection, name: str, kind: str | None) -> None:
    reason = pl.excluded_skill(name, pl.normalize_limits(NO_PETS_OR_TOTEMS), live)
    if kind is None:
        assert reason is None
    else:
        assert reason and name in reason and (("minion" in reason) if kind == "minion" else ("totem" in reason))


def test_each_limit_only_excludes_its_own_kind(live: sqlite3.Connection) -> None:
    assert pl.excluded_skill("Spell Totem", {"no_minions": True}, live) is None
    assert pl.excluded_skill("Skeletal Warrior", {"no_totems": True}, live) is None
    assert pl.excluded_skill("Skeletal Warrior", {}, live) is None
    assert pl.excluded_skill("Skeletal Warrior", None, live) is None


def test_names_alone_when_there_is_no_database() -> None:
    limits = {"no_minions": True, "no_totems": True}
    assert pl.excluded_skill("Summon Raging Spirit (Minion)", limits, None)
    assert pl.excluded_skill("Companion: Bear", limits, None)
    assert "totem" in pl.excluded_skill("Siege Ballista", limits, None)
    assert pl.excluded_skill("Essence Drain", limits, None) is None
    assert pl.excluded_supports(limits, None) == frozenset()


def test_excluded_supports_lists_minion_and_totem_supports(live: sqlite3.Connection) -> None:
    blocked = pl.excluded_supports(NO_PETS_OR_TOTEMS, live)
    assert {"Bidding I", "Hardy Totems I", "Splinter Totem I", "Danse Macabre"} <= blocked
    assert not {"Ancestral Call I", "Brambleslam", "Acrimony"} & blocked
    assert pl.excluded_supports({"no_swap": True}, live) == frozenset()


def _stats(*groups: list[dict]) -> dict:
    return {"character": {"level": 80}, "skills": [{"enabled": True, "gems": g} for g in groups]}


def test_check_limits_flags_minions_and_totems_at_every_level(live: sqlite3.Connection) -> None:
    stats = _stats([{"name": "Essence Drain"}, {"name": "Hardy Totems I", "support": True}],
                   [{"name": "Skeletal Warrior", "stat_set_label": "Minion Info"}])
    found = pl.check_limits({"no_pets": True, "no_totems": True, "level": 80}, None, stats, conn=live)
    assert sorted(f["code"] for f in found) == ["limit_minion_used", "limit_totem_used"]
    assert all(f["severity"] == "error" for f in found)
    # A guide stage at another level is not held to character limits, but exclusions still apply.
    stats["character"]["level"] = 40
    stage = {"stage_id": "s1", "skills": [{"label": "Totem", "gems": ["Spell Totem", "Arc"]}]}
    found = pl.check_limits({"no_totems": True, "level": 80}, stage, stats, spec={}, conn=live)
    assert {f["path"] for f in found} == {"stage.skills", "stage.skills[0].gems"}
    # Without the database a minion gem in the stats is still recognised from its PoB2 fields.
    found = pl.check_limits({"no_minions": True}, None, _stats([{"name": "Mystery", "granted_effect_id": "SummonThing"}]))
    assert [f["code"] for f in found] == ["limit_minion_used"]
    assert pl.check_limits({"no_minions": True}, None, _stats([{"name": "Essence Drain"}]), conn=live) == []


# ---------------------------------------------------------------- discovery


def test_concepts_never_use_excluded_skills_or_interventions(live: sqlite3.Connection) -> None:
    from poe2_mcp import discovery_concepts as dc

    rows = [{"skill": s, "weapon": "Staff", "damage": 100.0 - i, "tags": []}
            for i, s in enumerate(["Raise Zombie", "Spell Totem", "Essence Drain", "Contagion", "Unearth"])]
    res = dc.generate_concepts(live, ranked_rows=rows, class_name="Witch", limit=14, player_limits=NO_PETS_OR_TOTEMS)
    limits = pl.normalize_limits(NO_PETS_OR_TOTEMS)
    assert res["concepts"][0]["family"] == "baseline" and res["concepts"][0]["skill"] in {"Essence Drain", "Contagion"}
    for c in res["concepts"]:
        assert dc.limit_reason(live, c, limits) is None, c["title"]
    excluded = {e["name"] for e in res["excluded_by_player_limits"]}
    assert {"Raise Zombie", "Spell Totem", "Unearth"} <= excluded
    with pytest.raises(ValueError, match="no minions"):
        dc.generate_concepts(live, ranked_rows=rows, class_name="Witch", main_skill="Raise Zombie", player_limits={"no_pets": True})
    # Without the limit the same rows still give minion concepts.
    res = dc.generate_concepts(live, ranked_rows=rows, class_name="Witch", main_skill="Raise Zombie")
    assert res["concepts"][0]["skill"] == "Raise Zombie" and "excluded_by_player_limits" not in res


def test_limit_reason_checks_granted_skills(live: sqlite3.Connection) -> None:
    from poe2_mcp import discovery_concepts as dc

    import re

    limits = {"no_minions": True}
    row = next((r for r in live.execute("SELECT id, name, mods_text FROM uniques WHERE mods_text LIKE '%Grants Skill:%'")
                if any(pl.excluded_skill(m.group(1).strip(), limits, live)
                       for m in re.finditer(r"Grants Skill: (?:Level \d+ )?(.+)", r["mods_text"]))), None)
    if row is None:
        pytest.skip("no unique grants a minion skill in this patch")
    concept = {"skill": "Essence Drain", "interventions": [{"kind": "unique", "name": row["name"], "entity_key": f"unique:{row['id']}"}]}
    assert f"{row['name']} grants" in dc.limit_reason(live, concept, limits)
    assert dc.limit_reason(live, {"skill": "Essence Drain", "interventions": []}, limits) is None


def _fake_discovery(monkeypatch, concepts, links=("Bidding I",)):
    from poe2_mcp import discovery_concepts

    seen: dict = {}
    rows = [dict(skill=s, weapon="Staff", tags=[]) for s in ("Skeletal Warrior", "Essence Drain", "Spell Totem")]

    def rank(*a, **kw):
        seen["rank_kwargs"] = kw
        return dict(skills=list(rows), shortlist=[r["skill"] for r in rows])

    def concepts_for(conn, **kw):
        seen["ranked_rows"] = [r["skill"] for r in kw["ranked_rows"]]
        seen["concept_limits"] = kw.get("player_limits")
        return dict(concepts=[dict(c) for c in concepts], prototype_ids=[c["id"] for c in concepts[1:]])

    def snapshot(client, conn, row, cls, asc, level, concept, optimize, blocked=frozenset()):
        seen.setdefault("blocked", set()).update(blocked)
        # Distinct factors per concept, so finalists are not merged as the same draft.
        out = dict(id=concept["id"], skill=row["skill"], setup_factors=[{"kind": "passives", "nodes": [len(concept["id"])]}],
                   baseline={"dps": 10})
        if optimize:
            out["links"] = list(links) if concept["id"] == "bad-links" else ["Despair"]
        return out

    monkeypatch.setattr(discovery.drafting, "rank_main_skills", rank)
    monkeypatch.setattr(discovery_concepts, "generate_concepts", concepts_for)
    monkeypatch.setattr(discovery_concepts, "limit_reason",
                        lambda conn, c, limits: pl.excluded_skill(c["skill"], limits, None)
                        or next((r for i in c.get("interventions", []) if (r := pl.excluded_skill(i["name"], limits, None))), None))
    monkeypatch.setattr(discovery.drafting, "ranked_weapon_class", lambda w: "Staff")
    monkeypatch.setattr(discovery, "_prior", lambda _: {})
    monkeypatch.setattr(discovery, "_snapshot", snapshot)
    monkeypatch.setattr(pl, "excluded_supports", lambda limits, conn: frozenset({"Bidding I"}) if limits.get("no_minions") else frozenset())
    return seen


def test_discover_filters_ranking_concepts_and_finalists(monkeypatch) -> None:
    concepts = [
        dict(id="control", family="baseline", skill="Essence Drain", discovery_score=50),
        dict(id="totem-support", family="enabler", skill="Essence Drain", discovery_score=90,
             interventions=[{"kind": "support", "name": "Ballista Totem Support"}]),
        dict(id="bad-links", family="stacking", skill="Essence Drain", discovery_score=80, interventions=[]),
        dict(id="fine", family="trigger", skill="Essence Drain", discovery_score=70, interventions=[]),
    ]
    seen = _fake_discovery(monkeypatch, concepts, links=("Raise Zombie",))
    plan = discovery.discover(None, None, "Witch", 80, mode="creative", player_limits=NO_PETS_OR_TOTEMS)
    assert seen["ranked_rows"] == ["Essence Drain"]
    assert seen["concept_limits"] == {"no_minions": True, "no_totems": True}
    assert plan["shortlist"] == ["Essence Drain"]
    assert {e["name"] for e in plan["excluded_by_player_limits"]} == {"Skeletal Warrior", "Spell Totem"}
    assert "totem-support" not in {c["id"] for c in plan["concepts"]}
    assert plan["concepts"][0]["id"] == "control"  # the control survives the filter
    assert seen["blocked"] == {"Bidding I"}
    finalists = {f["id"] for f in plan["finalists"]}
    assert "control" in finalists and "bad-links" not in finalists
    dropped = next(p for p in plan["prototypes"] if p["id"] == "bad-links")
    assert dropped["hypothesis_only"] and "Raise Zombie" in dropped["next"]
    for f in plan["finalists"]:
        assert not any(pl.excluded_skill(s, {"no_minions": True, "no_totems": True}, None) for s in f.get("links", []))


def test_discover_rejects_excluded_requests_and_keeps_controls_without_limits(monkeypatch) -> None:
    concepts = [dict(id="control", family="baseline", skill="Skeletal Warrior", discovery_score=50)]
    seen = _fake_discovery(monkeypatch, concepts)
    with pytest.raises(ValueError, match="no minions or pets"):
        discovery.discover(None, None, "Witch", 80, main_skill="minions", player_limits={"no_pets": True})
    with pytest.raises(ValueError, match="totems"):
        discovery.discover(None, None, "Warrior", 80, main_skill="Shockwave Totem", player_limits={"no_totems": True})
    plan = discovery.discover(None, None, "Witch", 80, mode="creative")
    assert seen["ranked_rows"] == ["Skeletal Warrior", "Essence Drain", "Spell Totem"]
    assert seen["concept_limits"] is None and "excluded_by_player_limits" not in plan
    assert plan["finalists"][0]["id"] == "control"


def test_rank_main_skills_receives_limits_when_it_accepts_them(monkeypatch) -> None:
    seen = {}

    def rank(client, conn, class_name, level, *, player_limits=None, **kw):
        seen["limits"] = player_limits
        return dict(skills=[], shortlist=[], not_measurable=[])

    monkeypatch.setattr(discovery.drafting, "rank_main_skills", rank)
    plan = discovery.discover(None, None, "Witch", 80, player_limits={"no_pets": True})
    assert seen["limits"] == {"no_minions": True} and plan["ok"] is False and plan["excluded_count"] == 0


# ---------------------------------------------------------------- passive budgets for comparisons


def _budget_stats(used: int, level: int = 76, asc: int = 6) -> dict:
    return {"character": {"level": level, "passive_points_used": used, "ascendancy_points_used": asc}}


def _audit(used: int, sets=(0, 0, 0), asc: int = 6) -> dict:
    return {"build_context": {"passive_allocation": {
        "used": used, "extra": 0, "weapon_sets": list(sets), "weapon_set_limit": 24,
        "third_set_unlocked": False, "ascendancy": asc, "secondary_ascendancy": 0}}}


def test_overspent_armour_alternative_is_rejected_against_a_99_point_baseline(live: sqlite3.Connection) -> None:
    from poe2_mcp import progression_validation

    level = next(lv for lv in range(1, 101) if progression_validation.most_passive_points(lv) == 99)
    base = de.point_budget(_budget_stats(99, level), live, _audit(99))
    assert base["ok"] and base["over_budget_by"] == 0 and base["passive_points"]["most_possible"] == 99
    armour = de.point_budget(_budget_stats(101, level), live, _audit(101))
    assert not armour["ok"] and armour["over_budget_by"] == 2 and "passive_points_impossible" in armour["codes"]
    assert any("Remove at least 2 passive points" in m for m in armour["impossible"])

    verdict = de.budget_matched(_budget_stats(101, level), _budget_stats(99, level), live,
                                candidate_audit=_audit(101), baseline_audit=_audit(99))
    assert not verdict["comparable"] and verdict["extra_points"]["passive_points"] == 2
    assert any(r.startswith("Candidate:") for r in verdict["reasons"])
    assert any("2 more than the baseline's 99" in r for r in verdict["reasons"])

    unequal = de.budget_matched(_budget_stats(95), _budget_stats(95), live,
                                candidate_audit=_audit(95), baseline_audit=_audit(95, (10, 10, 0)))
    assert unequal["extra_points"]["passive_points"] == 10 and not unequal["comparable"]

    # Equal cost is comparable; fewer points is comparable too.
    ok = de.budget_matched(_budget_stats(99, level), _budget_stats(99, level), live,
                           candidate_audit=_audit(99), baseline_audit=_audit(99))
    assert ok["comparable"] and ok["reasons"] == [] and ok["extra_points"] == {"passive_points": 0, "ascendancy_points": 0}
    assert de.budget_matched(_budget_stats(97, level), _budget_stats(99, level), live,
                             candidate_audit=_audit(97), baseline_audit=_audit(99))["comparable"]


def test_a_possible_but_costlier_candidate_is_still_not_cost_matched(live: sqlite3.Connection) -> None:
    verdict = de.budget_matched(_budget_stats(60, 76), _budget_stats(58, 76), live,
                                candidate_audit=_audit(60), baseline_audit=_audit(58))
    assert verdict["candidate"]["ok"] and not verdict["comparable"]
    assert verdict["extra_points"]["passive_points"] == 2
    unknown = de.budget_matched({"character": {"level": 76}}, _budget_stats(58, 76), live)
    assert not unknown["comparable"] and any("unknown" in r for r in unknown["reasons"])
    json.dumps(verdict)  # plain data for a review report
