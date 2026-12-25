"""Regressions from the 2026-12-15 fresh-player audit: strict inputs, honest labels and class-correct text."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import re
import zlib
from typing import Any, Iterator

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from poe2_mcp import combat_sim, db, feel_audit, guide_schema, interactions, optimizer, server, web_guide
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_codec import encode_pob_code
from poe2_mcp.usage_limits import load_usage_limits


@pytest.fixture()
def conn() -> Iterator[Any]:
    c = db.connect_db()
    yield c
    c.close()


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    yield client
    client.close()


# --- Combat simulator inputs -------------------------------------------------


def _error(**kwargs: Any) -> str:
    with pytest.raises(ValueError) as exc:
        combat_sim.simulate_combat_loop(2.0, **kwargs)
    return str(exc.value)


def test_audited_mana_typos_are_rejected_with_the_right_keys() -> None:
    skill = {"casts_per_sec": 2, "mana_cost": 100}
    msg = _error(primary_skill=skill, resources={"mana_pool": 1, "mana_regen": 0})
    assert "resources.mana_pool is not a known key. Did you mean 'max_mana'?" in msg
    assert "resources.mana_regen is not a known key. Did you mean 'mana_regen_per_sec'?" in msg

    out = combat_sim.simulate_combat_loop(2.0, primary_skill=skill, resources={"max_mana": 1, "mana_regen_per_sec": 0})
    assert (out["primary_skill"]["casts_executed"], out["primary_skill"]["casts_attempted"]) == (0, 4)


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"primary_skill": {"cast_per_sec": 2}}, "Did you mean 'casts_per_sec'?"),
        ({"primary_skill": {"max_mana": 500}}, "'max_mana' belongs in `resources`"),
        ({"primary_skill": {"casts_per_sec": "2"}}, "primary_skill.casts_per_sec must be a number, got str '2'"),
        ({"primary_skill": {"casts_per_sec": True}}, "must be a number, got bool"),
        ({"primary_skill": {"mana_cost": -5}}, "primary_skill.mana_cost must be 0 or more"),
        ({"primary_skill": {"mana_cost": math.inf}}, "must be a finite number"),
        ({"primary_skill": {"name": 3}}, "primary_skill.name must be text"),
        ({"primary_skill": ["Comet"]}, "primary_skill must be an object"),
        ({"primary_skill": {"ailment_chances": 0.3}}, "primary_skill.ailment_chances must be an object"),
        ({"primary_skill": {"ailment_chances": {"poisn": 0.3}}}, "Did you mean 'poison'?"),
        ({"primary_skill": {"ailment_type": "shok"}}, "Did you mean 'shock'?"),
        ({"primary_skill": {"generates_charges": "power"}}, "generates_charges must be an object"),
        ({"primary_skill": {"generates_charges": {"rage": 1}}}, "generates_charges.rage is not a known type"),
        ({"primary_skill": {"requires_charges": True}}, "no charge is named"),
        ({"triggers": {"name": "CoC"}}, "triggers must be a list"),
        ({"triggers": [{"trigger_on": "hit"}, {"cooldown": 100}]}, "triggers[1].cooldown is not a known key. Did you mean 'icd_ms'?"),
        ({"triggers": [{"trigger_on": "critt"}]}, "Did you mean 'crit'?"),
        ({"triggers": [{"can_feed_self": "yes"}]}, "triggers[0].can_feed_self must be true or false"),
        ({"charges": {"max_power": 2.5}}, "charges.max_power must be a whole number"),
    ],
)
def test_invalid_nested_inputs_name_the_field(kwargs: dict[str, Any], expected: str) -> None:
    assert expected in _error(**kwargs)


def test_all_input_problems_are_reported_together() -> None:
    msg = _error(primary_skill={"damage": 5}, resources={"max_mana": "lots"}, charges={"max_rage": 3})
    assert "Did you mean 'base_hit_damage'?" in msg
    assert "resources.max_mana must be a number" in msg
    # No lookalike is suggested for a charge that is not modeled.
    assert "charges.max_rage is not a known key." in msg and "'max_frenzy'?" not in msg


def test_defaults_and_clamps_are_visible() -> None:
    out = combat_sim.simulate_combat_loop(
        2.0,
        primary_skill={"casts_per_sec": 1, "mana_cost": 0, "crit_chance": 150},
        resources={"max_mana": 100, "starting_mana": 500, "life_regen_per_sec": -10},
    )
    assert out["defaulted_inputs"]["resources.mana_regen_per_sec"] == 40.0
    assert "resources.max_mana" not in out["defaulted_inputs"]
    assert any("crit_chance 150 clamped to 100" in c for c in out["input_clamps"])
    assert any("starting_mana 500 clamped to 100" in c for c in out["input_clamps"])


def test_trigger_charge_requirement_by_name_is_enforced() -> None:
    def procs(starting: int) -> int:
        out = combat_sim.simulate_combat_loop(
            3.0,
            primary_skill={"casts_per_sec": 2, "mana_cost": 0},
            triggers=[{"energy_per_event": 100, "icd_ms": 0, "requires_charges": "power charge"}],
            charges={"starting_power": starting},
        )
        return out["triggers"][0]["procs"]

    assert procs(0) == 0
    assert procs(2) == 2


# --- Feel audit: stages and DPS metric ---------------------------------------


def _stats(offense: dict[str, Any], level: int = 40) -> dict[str, Any]:
    return {"character": {"level": level}, "offense": offense, "defense": {}, "skills": []}


@pytest.mark.parametrize(
    ("name", "level", "stage"),
    [
        ("campaign_early", None, "campaign_early"),
        ("Campaign Late", None, "campaign_late"),
        ("act1", None, "campaign_early"),
        ("Act 2", None, "campaign_early"),
        ("campaign_act_3", None, "campaign_late"),
        ("act2_trial1", None, "campaign_early"),
        ("leveling", 12, "campaign_early"),
        ("campaign", 45, "campaign_late"),
        ("maps", 70, "early_maps"),
        ("maps", 95, "endgame"),
        ("uber", None, "pinnacle"),
    ],
)
def test_stage_names_resolve_explicitly(name: str, level: int | None, stage: str) -> None:
    assert feel_audit.resolve_stage_type(name, level) == stage


def test_unknown_or_ambiguous_stage_is_rejected() -> None:
    with pytest.raises(ValueError, match="Did you mean 'campaign_early'.*Accepted stages: campaign_early"):
        feel_audit.audit_build_feel(_stats({}), stage_type="campain_early")
    with pytest.raises(ValueError, match="Accepted stages"):
        feel_audit.resolve_stage_type("banana")
    with pytest.raises(ValueError, match="needs a character level"):
        feel_audit.resolve_stage_type("campaign")


def test_campaign_alias_uses_campaign_targets() -> None:
    fa = feel_audit.audit_build_feel(_stats({"combined_dps": 5000.0}), stage_type="act 3")
    assert (fa["stage_type"], fa["stage_type_input"]) == ("campaign_late", "act 3")
    assert next(g for g in fa["gates"] if g["category"] == "DPS")["status"] == "PASS"


def test_one_average_hit_is_not_graded_as_dps() -> None:
    # Saved stats for "average damage" skills hold one hit (1,491) as Combined DPS; hit + DoT is per second.
    fa = feel_audit.audit_build_feel(
        _stats({"main_skill_name": "Charged Slash", "combined_dps": 1491.0, "total_dps": 2737.0, "full_dps": 0}),
        stage_type="campaign_late",
    )
    assert (fa["dps"]["metric"], fa["dps"]["value"], fa["dps"]["skill"]) == ("hit_plus_dot_dps", 2737.0, "Charged Slash")
    assert "2,737 Hit + DoT DPS" in fa["scores"]["bossing"]["note"] and "charge-up" in fa["dps"]["note"]


def test_full_dps_sum_is_reported_but_not_graded() -> None:
    one = feel_audit.audit_build_feel(_stats({"combined_dps": 3000.0}), stage_type="campaign_late")
    summed = feel_audit.audit_build_feel(
        _stats({"combined_dps": 3000.0, "full_dps": 8873.0}), stage_type="campaign_late"
    )
    assert summed["scores"]["bossing"]["score"] == one["scores"]["bossing"]["score"]
    assert summed["dps"]["full_dps"] == 8873.0 and "not graded" in summed["dps"]["note"]


def test_dps_metric_falls_back_to_hit_dps_and_says_when_unmodeled() -> None:
    hit = feel_audit.audit_build_feel(_stats({"combined_dps": 0, "total_dps": 900.0, "full_dps": 5000.0}), "endgame")
    assert (hit["dps"]["metric"], hit["dps"]["label"], hit["dps"]["value"]) == ("total_dps", "Hit DPS", 900.0)
    none = feel_audit.audit_build_feel(_stats({"full_dps": 5000.0}), "endgame")
    assert none["dps"]["value"] == 0 and "no DPS" in none["dps"]["note"]


def test_boss_stats_are_labeled_and_wrong_sim_results_are_rejected() -> None:
    fa = feel_audit.audit_build_feel(
        _stats({"combined_dps": 9000.0}), "endgame", boss_stats={"offense": {"combined_dps": 4000.0, "full_dps": 9999.0}}
    )
    assert (fa["dps"]["scope"], fa["dps"]["value"]) == ("boss_sustained", 4000.0)
    with pytest.raises(ValueError, match="bottleneck_diagnosis"):
        feel_audit.audit_build_feel(_stats({}), "endgame", combat_sim_result={"uptime": 1})


# --- Search ------------------------------------------------------------------


@pytest.mark.parametrize("query", ["Dialla's Desire", "dialla\u2019s desire", "Fireball", "Arc", "Tasalio's Charge"])
def test_exact_gem_name_is_first(conn: Any, query: str) -> None:
    hits = db.search_gems(conn, query, limit=1)
    assert hits[0]["name"].lower() == query.replace("\u2019", "'").lower()


def test_every_available_gem_is_first_for_its_own_name(conn: Any) -> None:
    names = conn.execute(
        "SELECT DISTINCT name FROM gems WHERE unique_triggered = 0 AND availability != 'retired_or_unavailable'"
    ).fetchall()
    assert [n for (n,) in names if db.search_gems(conn, n, limit=1)[0]["name"].lower() != n.lower()] == []


def test_exact_gem_match_still_respects_filters(conn: Any) -> None:
    assert all(g["gem_type"] == "Support" for g in db.search_gems(conn, "Fireball", gem_type="Support"))


def test_passive_text_belongs_to_the_requested_class(conn: Any) -> None:
    shadow = db.search_passives(conn, "Assassinate", class_name="Shadow")[0]
    assert shadow["name"] == "Assassinate" and "Critical Hit Chance" in shadow["stats"][0]
    # An ascendancy identifies its class.
    assert db.search_passives(conn, "Assassinate", class_name="Assassin")[0]["stats"] == shadow["stats"]
    # Without a class, the default text is listed and the matching class is named.
    default = db.search_passives(conn, "Assassinate")[0]
    assert default["name"] == "Crashing Wave" and default["matched_class_variants"] == ["Shadow"]
    # Another class's name or stats never bring a node in.
    assert db.search_passives(conn, "Assassinate", class_name="Ranger") == []
    assert all(n["id"] != 1143 for n in db.search_passives(conn, "Life Regeneration", class_name="Ranger", limit=60))
    with pytest.raises(ValueError, match="Did you mean 'Shadow'"):
        db.search_passives(conn, "Assassinate", class_name="Shadw")


def test_alternate_ascendancy_uses_its_own_text(conn: Any) -> None:
    nodes = db.get_class_overview(conn, "Abyssal Lich")["ascendancy_nodes"]["Abyssal Lich"]
    assert "Steward of Kulemak" in {n["name"] for n in nodes}
    lich = db.get_class_overview(conn, "Lich")["ascendancy_nodes"]["Lich"]
    assert "Price of Power" in {n["name"] for n in lich}
    hit = db.search_passives(conn, "Steward of Kulemak", ascendancy="Abyssal Lich")[0]
    assert hit["name"] == "Steward of Kulemak"
    assert db.resolve_passive_ids(conn, ["Steward of Kulemak"], class_name="Witch") == [hit["id"]]
    start = conn.execute(
        "SELECT id FROM passives WHERE ascendancy = 'Lich' AND node_type = 'AscendClassStart'"
    ).fetchone()[0]
    route = db.find_shortest_passive_path(conn, [start], hit["id"], "Abyssal Lich", class_name="Witch")
    assert route["found"] and route["target_name"] == "Steward of Kulemak"


def test_live_passive_ranking_pairs_names_with_the_same_class_text(pob: PoB2Client, conn: Any) -> None:
    for class_name, ascendancy in (("Shadow", "Assassin"), ("Witch", "Abyssal Lich")):
        bid = pob.call("create_build", class_name=class_name, ascendancy=ascendancy, level=40, name="t")["build_id"]
        res = optimizer.optimize_passives(pob, conn, bid, max_distance=10, max_candidates=80, top_n=80)
        checked = 0
        keys = db._class_variant_keys(conn, class_name, ascendancy)
        for n in res["top_nodes"]:
            opts = conn.execute("SELECT options_json FROM passives WHERE id = ?", (n["node_id"],)).fetchone()[0]
            own = db._class_variant(json.loads(opts) if opts else None, keys)
            if own:
                # `name` comes from live PoB2 and `stats` from the index; they must describe the same version.
                assert (n["name"], n["stats"]) == (own[1]["name"], own[1]["stats"])
                checked += 1
        assert checked


# --- Support fill ------------------------------------------------------------


class _LinkClient:
    """Scripted PoB2: Exodus gives +30 alone, Augury gives a configurable bonus as the third support."""

    PLAIN = {"Extraction": 20.0, "Controlled Destruction": 15.0, "Deliberation": 10.0}

    def __init__(self, augury: float = 0.0, **group: Any) -> None:
        self.augury = augury
        self.links: dict[str, list[str]] = {"b": ["Essence Drain"]}
        self.group = group

    def call(self, action: str, **p: Any) -> dict[str, Any]:
        bid = p.get("build_id", "b")
        if action == "get_stats":
            gems = [{"name": "Essence Drain", "support": False, "level": 1}]
            return {"stats": {"skills": [{"index": 1, "label": "", "gems": gems, **self.group}]}}
        if action == "clone_build":
            self.links["tmp"] = list(self.links["b"])
            return {"build_id": "tmp"}
        if action == "set_skill_group":
            self.links[bid] = [g["name"] for g in p["gems"]]
            return {}
        if action == "delete_session":
            return {}
        if action == "unmapped_support_stats":
            return {"lines": []}
        if action == "audit_unparsed_mods":
            return {}
        assert action == "eval_supports"
        supports = len(self.links[bid]) - 1
        gains = dict(self.PLAIN)
        gains["Uhtred's Exodus"] = 30.0 if supports == 0 else 0.0
        gains["Uhtred's Augury"] = self.augury if supports == 2 else 0.0
        rows = [
            {"name": n, "applied": True, "delta_combined_dps": gains.get(n, 0.0), "mana_cost": 0.0}
            for n in p["candidates"]
        ]
        return {"baseline": {"combined_dps": 50.0}, "results": rows}


def _fill(conn: Any, client: _LinkClient, **kwargs: Any) -> dict[str, Any]:
    return optimizer.optimize_supports(client, conn, "b", **{"fill_slots": 3, "include_lineage": True, **kwargs})  # type: ignore[arg-type]


def test_support_fill_is_not_trapped_by_a_lone_support_bonus(conn: Any) -> None:
    res = _fill(conn, _LinkClient())
    assert [r["name"] for r in res["recommended_added_links"]] == ["Extraction", "Controlled Destruction", "Deliberation"]
    assert {"supports": ["Uhtred's Exodus"], "objective_gain": 30.0} in res["link_alternatives"]
    top = res["top_supports"][0]
    assert top["name"] == "Uhtred's Exodus" and top["works_only_at_support_count"] == 1
    assert res["warnings"] == []


def test_exact_count_support_still_wins_when_its_link_is_stronger(conn: Any) -> None:
    res = _fill(conn, _LinkClient(augury=40.0))
    assert [r["name"] for r in res["recommended_added_links"]] == ["Extraction", "Controlled Destruction", "Uhtred's Augury"]
    assert "exactly 3 support(s)" in res["fill_stop_reason"]
    one_slot = _fill(conn, _LinkClient(), fill_slots=1)
    assert [r["name"] for r in one_slot["recommended_added_links"]] == ["Uhtred's Exodus"]


def test_support_fill_explains_early_stops(conn: Any) -> None:
    res = _fill(conn, _LinkClient(), fill_slots=5)
    assert res["fill_stop_reason"] == "No remaining support raises combined_dps."
    full = _fill(conn, _LinkClient(include_in_full_dps=False), objective="full_dps")
    assert any("not included in Full DPS" in w for w in full["warnings"])


def test_live_support_fill_passes_the_lone_support_trap(pob: PoB2Client, conn: Any) -> None:
    bid = pob.call("create_build", class_name="Witch", ascendancy="Lich", level=40, name="t")["build_id"]
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Essence Drain", "level": 9}], set_as_main=True)
    res = optimizer.optimize_supports(pob, conn, bid, fill_slots=2, include_lineage=True)
    solo = next(a for a in res["link_alternatives"] if a["supports"] == ["Uhtred's Exodus"])
    assert len(res["recommended_added_links"]) == 2
    assert sum(r["delta_combined_dps"] for r in res["recommended_added_links"]) > solo["objective_gain"] > 0


# --- Custom modifier groups --------------------------------------------------


def test_custom_mod_clear_reports_its_scope(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Witch", level=40, name="t")["build_id"]

    def mods(mode: str, title: str | None = None, lines: list[str] | None = None) -> dict[str, Any]:
        extra = {"group_title": title} if title else {}
        return pob.call("set_custom_mods", build_id=bid, mode=mode, mods=lines or [], **extra)

    base = pob.call("get_stats", build_id=bid)["stats"]["defense"]["life"]
    added = mods("replace", "poe2-tc: Life Test", ["+100 to maximum Life"])
    boosted = added["stats"]["defense"]["life"]
    assert boosted > base and added["active_groups"] == ["poe2-tc: Life Test"]

    # Clearing the default group leaves the named group active, and the reply says so.
    missed = mods("clear")
    assert missed["stats"]["defense"]["life"] == boosted
    assert (missed["scope"], list(missed["cleared_groups"])) == ("single_group", [])
    assert "Nothing was cleared" in missed["message"] and "Still active: poe2-tc: Life Test" in missed["message"]

    hit = mods("clear", "poe2-tc: Life Test")
    assert hit["cleared_groups"] == ["poe2-tc: Life Test"] and list(hit["active_groups"]) == []
    assert hit["stats"]["defense"]["life"] == base

    mods("replace", "poe2-tc: A", ["+10 to maximum Life"])
    mods("replace", "My notes", ["+20 to maximum Life"])
    swept = mods("clear", "*")
    assert swept["scope"] == "all_poe2_tc_groups"
    assert swept["cleared_groups"] == ["poe2-tc: A"] and swept["active_groups"] == ["My notes"]

    with pytest.raises(Exception, match="Use replace, append or clear"):
        mods("remove", "My notes")
    assert pob.call("get_stats", build_id=bid)["stats"]["defense"]["life"] > base


# --- Average-damage skills and Config inputs ---------------------------------


@pytest.fixture(scope="module")
def viper_build() -> Any:
    from poe2_mcp.pob_client import PoB2Client

    client = PoB2Client()
    try:
        bid = client.call("create_build", class_name="Shadow", level=40)["build_id"]
        client.call(
            "equip_item", build_id=bid, slot_name="Weapon 1",
            raw_text="Rarity: NORMAL\nCinquedea\nItem Level: 60\nImplicits: 0",
        )
        client.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Viper Strike", "level": 8}], set_as_main=True)
        yield client, bid
    finally:
        client.close()


def test_average_damage_skill_reports_rate_and_poison(viper_build: Any) -> None:
    client, bid = viper_build
    off = client.call("get_stats", build_id=bid)["stats"]["offense"]
    assert off["shows_average_damage"] is True and off["poison_dps"] > 0
    assert off["combined_dps"] == pytest.approx(off["total_dps"] + off["total_dot_dps"], rel=0.01)


def test_viper_strike_keeps_two_poisons_only_while_dual_wielding(viper_build: Any) -> None:
    client, bid = viper_build
    # A normal dagger in the off hand adds no poison stats, so any gain comes from the second poison.
    dual = client.call("clone_build", source_build_id=bid)["build_id"]
    single = client.call("get_stats", build_id=bid)["stats"]["offense"]["poison_dps"]
    raw = "Rarity: NORMAL\nCinquedea\nItem Level: 60\nImplicits: 0"
    off = client.call("equip_item", build_id=dual, slot_name="Weapon 2", raw_text=raw)["stats"]["offense"]
    # Dual wielding makes each hit 30% weaker, so one poison would be about 0.7x and two are well above 1x.
    assert off["poison_dps"] > 1.15 * single


def test_ordinary_skill_keeps_the_pob2_combined_dps(viper_build: Any) -> None:
    client, bid = viper_build
    other = client.call("clone_build", source_build_id=bid)["build_id"]
    gems = [{"name": "Frostbolt", "level": 8}]
    off = client.call("set_skill_group", build_id=other, group_index=1, gems=gems, set_as_main=True)["stats"]["offense"]
    assert off["shows_average_damage"] is False and off["combined_dps"] >= off["total_dps"] > 0


def test_support_ranking_counts_poison_on_average_damage_skills(viper_build: Any) -> None:
    client, bid = viper_build
    res = client.call("eval_supports", build_id=bid, group_index=1, candidates=["Deadly Poison I"])
    row = res["results"][0]
    assert row["delta_poison_dps"] > 0
    assert row["delta_combined_dps"] == pytest.approx(row["delta_total_dps"] + row["delta_poison_dps"], rel=0.02)


def test_ignored_config_inputs_are_explained(viper_build: Any) -> None:
    from poe2_mcp.profiles import build_progression_config, check_config_inputs

    client, _ = viper_build
    options = client.call("config_options")["options"]
    for key in ("rage", "conditionRageIsActive"):  # both were accepted and did nothing
        assert "multiplierRage" in check_config_inputs({key: 40}, options)[0]
    assert "does not accept 'Zana'" in check_config_inputs({"enemyIsBoss": "Zana"}, options)[0]
    assert check_config_inputs({"multiplierRage": 30, "enemyIsBoss": "Pinnacle", "useFrenzyCharges": None}, options) == []
    for profile in ("act1_end", "endgame", "pinnacle"):
        assert check_config_inputs(build_progression_config(profile), options) == []


def test_supports_stay_on_the_granted_skill_they_were_added_to(viper_build: Any, conn: Any) -> None:
    client, _ = viper_build
    bid = client.call("create_build", class_name="Huntress", level=90)["build_id"]
    spear = db.get_unique_by_name(conn, "Atziri's Contempt")["raw_text"]
    client.call("equip_item", build_id=bid, raw_text=spear, slot_name="Weapon 1")

    def groups(stats: dict[str, Any]) -> dict[str, list[list[str]]]:
        out: dict[str, list[list[str]]] = {}
        for g in stats["skills"]:
            names = [x["name"] for x in g["gems"]]
            out.setdefault(names[0], []).append(names[1:])
        return out

    skills = client.call("get_stats", build_id=bid)["stats"]["skills"]
    index = next(g["index"] for g in skills if g["gems"][0]["name"] == "Shattering Spite")
    for supports in (["Concentrated Area", "Elemental Focus"], ["Concentrated Area"]):
        gems = [{"name": n} for n in ("Shattering Spite", *supports)]
        stats = client.call("set_skill_group", build_id=bid, group_index=index, gems=gems, set_as_main=True)["stats"]
        found = groups(stats)
        assert found["Shattering Spite"] == [supports] and found["Spear Throw"] == [[]]
        assert stats["offense"]["main_skill_name"] == "Shattering Spite"
        index = stats["group_index"]


def test_ignored_lightning_resistance_and_jewel_socket_hint(pob: PoB2Client, conn: Any) -> None:
    bid = pob.call("create_build", class_name="Huntress", level=90)["build_id"]
    before = pob.call("get_stats", build_id=bid)["stats"]
    assert not before["defense"]["resists_ignored"]
    chest = db.get_unique_by_name(conn, "Doryani's Prototype")["raw_text"]
    stats = pob.call("equip_item", build_id=bid, raw_text=chest, slot_name="Body Armour")["stats"]
    assert stats["defense"]["resists_ignored"] == ["lightning"]

    stats["defense"].update(fire_res=75, cold_res=75, lightning_res=-60)
    gates = feel_audit.audit_build_feel(stats, "endgame")["gates"]
    assert [g["status"] for g in gates if g["category"] == "Resists"] == ["PASS"]
    stats["defense"]["resists_ignored"] = []
    gates = feel_audit.audit_build_feel(stats, "endgame")["gates"]
    assert [g["status"] for g in gates if g["category"] == "Resists"] == ["FAIL"]

    jewel = "Rarity: RARE\nTest Jewel\nEmerald\n"
    for slot in ("Jewel", "Jewel 1"):
        with pytest.raises(Exception, match="No jewel socket is allocated"):
            pob.call("equip_item", build_id=bid, raw_text=jewel, slot_name=slot)


def test_unstated_budget_and_unique_count_are_not_invented() -> None:
    spec = guide_schema.BuildGuideSpec(slug="x", title="X", base_class="Huntress", ascendancy="Ritualist")
    for text in (web_guide.render_guide_html(spec, ""), web_guide.render_guide_markdown(spec, "")):
        assert "Budget" not in text and "league_start" not in text
    assert "Why It Works" not in web_guide.render_guide_markdown(spec, "")
    note = feel_audit.audit_build_feel(_stats({}), "endgame")["scores"]["swap_smoothness"]["note"]
    assert "required unique" not in note


def test_attribute_switches_that_cannot_apply_are_reported(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Shadow", level=20)["build_id"]
    stats = pob.call("modify_passives", build_id=bid, alloc_ids=[55342], attr_switches={"55342": "Int"})["stats"]
    assert not [w for w in stats["warnings"] if "switch attribute" in w]
    before = stats["attributes"]
    bad = {"55342": "luck", "Attribute": "int", "17248": "int"}
    stats = pob.call("modify_passives", build_id=bid, attr_switches=bad)["stats"]
    warning = next(w for w in stats["warnings"] if "switch attribute" in w)
    assert "55342 ('luck' is not str, dex or int)" in warning
    assert "Attribute (not the ID" in warning and "17248 (not the ID" in warning
    assert stats["attributes"] == before


def test_campaign_spirit_gate_only_counts_quest_rewards(pob: PoB2Client) -> None:
    def spirit_gates(defense: dict[str, Any]) -> list[str]:
        stats = {**_stats({}, level=45), "defense": defense}
        gates = feel_audit.audit_build_feel(stats, "campaign_late")["gates"]
        return [g["status"] for g in gates if "Spirit" in g["category"]]

    assert spirit_gates({"spirit": 100, "spirit_from_quests": 60}) == ["PASS"]
    assert spirit_gates({"spirit": 100, "spirit_from_quests": 100}) == ["WARN"]
    assert spirit_gates({"spirit": 100}) == ["WARN"]  # older saved stats

    bid = pob.call("create_build", class_name="Druid", level=45)["build_id"]
    defense = pob.call("get_stats", build_id=bid)["stats"]["defense"]
    assert 0 < defense["spirit_from_quests"] == defense["spirit"]


def test_active_gem_type_means_every_non_support_gem(conn: Any) -> None:
    found = db.search_gems(conn, gem_type="Active", limit=50)
    assert found and all(g["gem_type"] != "Support" for g in found)


def test_config_checks_work_without_an_active_build(monkeypatch: pytest.MonkeyPatch) -> None:
    client = PoB2Client()
    try:
        monkeypatch.setattr(server, "get_pob_client", lambda: client)
        keep = client.call("create_build", class_name="Druid", level=20)["build_id"]
        other = client.call("create_build", class_name="Druid", level=20)["build_id"]
        client.call("delete_session", build_id=other)
        assert server.set_config(keep, {"rage": 5})["error"] == "invalid_config_input"
        assert "set_custom_mods" in server.set_config(keep, {"customMods": "10% increased Damage"})["message"]
        assert server.set_config(keep, {"multiplierRage": 5})["build_id"] == keep
    finally:
        client.close()


def test_current_stats_are_graded_on_combined_dps() -> None:
    old = {"combined_dps": 100.0, "total_dps": 900.0, "total_dot_dps": 50.0}
    assert feel_audit.select_dps_metric(old) == ("hit_plus_dot_dps", 950.0)
    capped = {**old, "combined_dps": 940.0, "shows_average_damage": False}
    assert feel_audit.select_dps_metric(capped) == ("combined_dps", 940.0)


def test_imported_codes_do_not_replace_a_different_local_guide(tmp_path: Any) -> None:
    def spec(title: str) -> guide_schema.BuildGuideSpec:
        return guide_schema.BuildGuideSpec(slug="my-build-guide", title=title, base_class="Druid", ascendancy="Shaman")

    def load(title: str, encode: Any) -> dict[str, Any]:
        return web_guide.import_guide(encode(spec(title)), load_stages_into_pob=False, guides_dir=tmp_path)

    full, view = guide_schema.encode_guide_share_code, guide_schema.encode_guide_view_code
    assert load("Mine", full)["slug"] == "my-build-guide"
    assert load("Mine", full)["slug"] == "my-build-guide"  # the same guide again is not a conflict
    for encode in (full, view):
        theirs = load("Theirs", encode)
        assert theirs["slug"] == "my-build-guide-shared" and "already have a different guide" in theirs["note"]
    assert "Mine" in (tmp_path / "my-build-guide.guide.json").read_text(encoding="utf-8")


def test_oversized_and_truncated_guide_codes_are_refused() -> None:
    def code(data: bytes) -> str:
        return "POE2GUIDE1:" + base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

    bomb = zlib.compress(b" " * (guide_schema._MAX_GUIDE_BYTES + 10))
    with pytest.raises(ValueError, match="more than 20 MiB"):
        guide_schema.decode_guide_share_code(code(bomb))
    with pytest.raises(ValueError, match="cut off"):
        guide_schema.decode_guide_share_code(code(zlib.compress(b'{"slug": "x"}' * 50)[:-6]))


def test_synergies_cover_skills_without_tracked_mechanics(conn: Any) -> None:
    """Entangle has no charge, ailment or scaling tag, so the search used to return nothing for it."""
    found = interactions.find_synergies(conn, "Entangle", class_name="Druid", limit=25)
    assert [s["name"] for s in found["matched_seeds"]] == ["Entangle"]
    names = {s["name"] for s in found["synergies"]}
    assert {"Wildsurge Incantation", "Boundless Growth", "Accelerated Growth", "Thrashing Vines", "Thunderstorm"} <= names
    assert "Entangle" not in names and all(s["reasons"] for s in found["synergies"])
    only = interactions.find_synergies(conn, "Entangle", entity_types=["keystone"])["synergies"]
    assert only and {s["type"] for s in only} == {"keystone"}

    unknown = interactions.find_synergies(conn, "not a real skill")
    assert unknown["synergies"] == [] and "is not in the index" in unknown["note"]


def _call_tool(name: str, **arguments: Any) -> Any:
    return asyncio.run(server.mcp.call_tool(name, arguments))


def test_tool_errors_tell_the_model_what_went_wrong(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    """The MCP SDK hides exception text unless it is a ToolError."""
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Duelist", level=40)["build_id"]
    for tool, arguments, reason in (
        ("equip_item", {"raw_text": "junk"}, "Could not parse item text"),
        ("set_skill_setup", {"gems": ["Earthrend"], "stat_set_index": "Charged"}, "Valid: 1=Fissures, 2=Earthrend"),
        ("equip_item", {"unique_name": "Not A Unique"}, "not found"),
    ):
        with pytest.raises(ToolError, match=re.escape(reason)):
            _call_tool(tool, build_id=bid, **arguments)

    def crash(**_: Any) -> None:
        raise AttributeError("internal detail")

    monkeypatch.setattr(server.db, "search_uniques", crash)
    with pytest.raises(ToolError) as exc:
        _call_tool("search_uniques", query="x")
    assert "internal detail" not in str(exc.value)

    assert server.set_skill_setup(bid, gems=[{"name": "Earthrend", "stat_set": 2}])["error"] == "unknown_gem_key"


def test_null_resets_a_config_input(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Duelist", level=40)["build_id"]
    for value, present in ((True, True), (None, False)):
        pob.call("set_config", build_id=bid, config={"conditionCritRecently": value})
        assert ("conditionCritRecently" in pob.call("export_build", build_id=bid)["xml"]) is present


def test_passive_choices(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)

    def first_skill(reply: dict[str, Any]) -> str:
        return reply["stats"]["skills"][0]["gems"][0]["name"]

    bid = pob.call("create_build", class_name="Duelist", ascendancy="Master at Arms", level=40)["build_id"]
    default = server.modify_passives(bid, alloc_nodes=["Lessons in War"])
    assert any("lets you choose: Redblade, Mutewind, Brinerot" in w for w in default["stats"]["warnings"])
    for choice in ("Brinerot", "Conduit of the Stormy Seas", 3):
        server.modify_passives(bid, passive_choices={"Lessons in War": "Mutewind"})
        picked = server.modify_passives(bid, passive_choices={"Lessons in War": choice})
        assert first_skill(picked) == "Conduit of the Stormy Seas" and not picked["stats"]["warnings"]
    wrong = server.modify_passives(bid, passive_choices={"Lessons in War": "Nope"})
    assert "Choose one of: Redblade, Mutewind, Brinerot" in wrong["stats"]["warnings"][0]
    assert first_skill(wrong) == "Conduit of the Stormy Seas"

    # A passive behind the choice can be allocated in the same call, and the choice survives export and import.
    other = pob.call("create_build", class_name="Duelist", ascendancy="Master at Arms", level=40)["build_id"]
    both = server.modify_passives(other, alloc_nodes=["Lessons in War", "Deadly Current"], passive_choices={"Lessons in War": "Brinerot"})
    assert both["stats"]["warnings"] == [] and first_skill(both) == "Conduit of the Stormy Seas"
    code = pob.call("export_build", build_id=other)["pob_code"]
    copy = pob.call("import_build", code_or_xml=code, name="copy")["build_id"]
    assert first_skill(pob.call("get_stats", build_id=copy)) == "Conduit of the Stormy Seas"


def test_a_slowly_emptying_pool_is_not_called_sustainable() -> None:
    skill = {"casts_per_sec": 2, "mana_cost": 10}

    def run(regen: float) -> dict[str, Any]:
        return combat_sim.simulate_combat_loop(15.0, primary_skill=skill, resources={"max_mana": 300, "mana_regen_per_sec": regen})

    out = run(5)
    assert out["primary_skill"]["oom_skips"] == 0 and out["bottleneck_diagnosis"] == "Draining mana"
    assert "runs out after about 20s" in out["notes"][0]
    assert run(19.9)["bottleneck_diagnosis"] == "Sustainable loop"


def test_attack_stats_that_pob_keeps_per_hand_are_reported(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Duelist", level=40)["build_id"]
    sword = "Rarity: RARE\nTest Sword\nShortsword\nAdds 20 to 60 Lightning Damage"
    pob.call("equip_item", build_id=bid, raw_text=sword, slot_name="Weapon 1")
    offense = pob.call("set_skill_group", build_id=bid, gems=[{"name": "Charged Slash", "level": 9}], set_as_main=True)["stats"]["offense"]
    assert offense["combined_dps"] > 0
    assert offense["average_hit"] > 0 and offense["shock_chance_on_hit"] > 0 and offense["hit_speed"] > 0


# --- Findings from the endgame trial ------------------------------------------


def _full_link(pob: PoB2Client) -> str:
    bid = pob.call("create_build", class_name="Witch", ascendancy="Lich", level=80, name="t")["build_id"]
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Contagion", "level": 18}], set_as_main=False)
    supports = ["Extraction", "Controlled Destruction", "Deliberation", "Concentrated Area", "Magnified Area I"]
    pob.call(
        "set_skill_group",
        build_id=bid,
        group_index=2,
        gems=[{"name": "Essence Drain", "level": 18}, *({"name": n, "level": 1} for n in supports)],
        set_as_main=True,
    )
    return str(bid)


def test_full_link_is_measured_as_swaps_on_the_main_skill(pob: PoB2Client, conn: Any) -> None:
    bid = _full_link(pob)
    before = pob.call("get_stats", build_id=bid)["stats"]
    res = optimizer.optimize_supports(pob, conn, bid, fill_slots=3, include_lineage=True)
    assert res["group_index"] == 2 and res["active_skills"] == ["Essence Drain"]
    assert res["open_support_sockets"] == 0 and len(res["current_supports"]) == 5
    weakest = res["current_supports"][0]["name"]
    assert all(r["replaces"] == weakest for r in res["top_supports"])
    assert "already full" in res["fill_stop_reason"] and not res["recommended_added_links"]

    after = pob.call("get_stats", build_id=bid)["stats"]
    assert after["skills"] == before["skills"]
    assert after["offense"]["combined_dps"] == pytest.approx(before["offense"]["combined_dps"])

    # The reported swap gain is what the player gets after making that swap.
    best = res["top_supports"][0]
    gems = [{"name": g["name"], "level": g["level"]} for g in before["skills"][1]["gems"] if g["name"] != weakest]
    pob.call("set_skill_group", build_id=bid, group_index=2, gems=[*gems, {"name": best["name"], "level": 1}], set_as_main=True)
    swapped = pob.call("get_stats", build_id=bid)["stats"]["offense"]["combined_dps"]
    assert swapped - before["offense"]["combined_dps"] == pytest.approx(best["delta_combined_dps"], rel=1e-6, abs=1e-6)


class _PassiveClient:
    def __init__(self, used: int) -> None:
        self.used = used
        self.asked: list[int] = []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        if action == "get_stats":
            return {
                "stats": {
                    "character": {
                        "class_name": "Witch",
                        "ascendancy_name": "Blood Mage",
                        "ascendancy_points_used": self.used,
                        "allocated_node_ids": [],
                    }
                }
            }
        self.asked = params["candidate_ids"]
        return {"baseline": {}, "results": [{"node_id": i, "ascendancy": "Blood Mage", "points_cost": 2} for i in self.asked]}


def test_passive_advice_respects_spent_ascendancy_points(conn: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    node = {"id": 1, "name": "Sunder the Flesh", "node_type": "Notable", "ascendancy": "Blood Mage", "distance": 2, "stats": []}
    monkeypatch.setattr(optimizer, "get_reachable_notables_and_keystones", lambda *a, **k: [dict(node)])
    for used, expected in ((8, 0), (7, 0), (6, 1)):
        res = optimizer.optimize_passives(_PassiveClient(used), conn, "b")  # type: ignore[arg-type]
        assert len(res["top_nodes"]) == expected and res["ascendancy_points_left"] == 8 - used


def test_feel_audit_counts_life_costs() -> None:
    def gate(leech: float) -> dict[str, Any]:
        stats = {
            "character": {"level": 92},
            "offense": {"combined_dps": 200000, "speed": 0.8, "life_cost": 1500, "mana_cost": 0},
            "defense": {"life": 3000, "life_unreserved": 3000, "mana_unreserved": 100, "life_leech_rate": leech},
        }
        res = feel_audit.audit_build_feel(stats, stage_type="endgame")
        return next(g for g in res["gates"] if g["category"] == "Life Sustain")

    assert gate(1300)["status"] == "PASS"
    # 900 leeched while attacking cannot fund 1,200 spent per second with no passive regeneration.
    assert gate(900)["status"] == "FAIL"


def test_compact_replies_preserve_measurement_context_when_present() -> None:
    from poe2_mcp.saved_builds import compact_stats

    context = {"level_held": {"level": 75, "auto_level": 84}, "measured_weapon_set": 2, "weapon_set_note": "Set 2"}
    assert context.items() <= compact_stats(context).items()
    assert not context.keys() & compact_stats({}).keys()


def test_editing_replies_stay_small_and_usable(pob: PoB2Client) -> None:
    from poe2_mcp.saved_builds import compact_stats

    raw = pob.call("get_stats", build_id=_full_link(pob))["stats"]
    skills = compact_stats(raw)["skills"]
    active, support = skills[1]["gems"][:2]
    assert active["name"] == "Essence Drain" and active["gem_id"]
    assert support == {"name": "Extraction", "level": 1, "support": True}
    assert skills[1]["is_main"] is True and "enabled" not in skills[1]
    assert len(json.dumps(skills)) < 0.45 * len(json.dumps(raw["skills"]))
    disabled = compact_stats({"skills": [{"index": 1, "enabled": False, "gems": [{"name": "X", "enabled": False, "quality": 20}]}]})
    assert disabled["skills"][0]["enabled"] is False
    assert disabled["skills"][0]["gems"] == [{"name": "X", "enabled": False, "quality": 20}]


def test_average_damage_skills_report_leech(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Duelist", level=40, name="t")["build_id"]
    sword = "\n".join(
        ["Rarity: RARE", "Test Sword", "Ancestral Sword", "Implicits: 0", "Leeches 6% of Physical Damage as Mana", "Leeches 6% of Physical Damage as Life"]
    )
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=sword)
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Charged Slash", "level": 9}], set_as_main=True)
    stats = pob.call("get_stats", build_id=bid)["stats"]
    assert stats["offense"]["shows_average_damage"] is True
    assert stats["defense"]["mana_leech_rate"] > 0 and stats["defense"]["life_leech_rate"] > 0


CHOIR = "\n".join(
    ["Rarity: UNIQUE", "Choir of the Storm", "Jade Amulet", "Implicits: 1", "Grants Skill: Level 15 Lightning Bolt", "Trigger Lightning Bolt Skill on Critical Hit"]
)


def _bolts(stats: dict[str, Any]) -> list[dict[str, Any]]:
    return [g for g in stats["skills"] if any(x["name"] == "Lightning Bolt" for x in g["gems"])]


def test_item_granted_skill_is_edited_instead_of_copied(pob: PoB2Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Sorceress", level=70, name="t")["build_id"]
    server.set_skill_setup(bid, gems=["Arc"])
    pob.call("equip_item", build_id=bid, slot_name="Amulet", raw_text=CHOIR)
    res = server.set_skill_setup(bid, gems=["Lightning Bolt", "Supercritical"], set_as_main=False, include_in_full_dps=True)
    (bolt,) = _bolts(res["stats"])
    assert "already grants" in res["note"] and res["group_index"] == bolt["index"]
    assert [g["name"] for g in bolt["gems"]] == ["Lightning Bolt", "Supercritical"]
    # A skill that can be cut still gets its own group.
    assert "note" not in server.set_skill_setup(bid, gems=["Comet"], set_as_main=False)

    amulet = "Rarity: RARE\nPlain\nLapis Amulet\nImplicits: 0\n+30 to maximum Mana"
    assert not _bolts(pob.call("equip_item", build_id=bid, slot_name="Amulet", raw_text=amulet)["stats"])


def test_editing_a_group_keeps_what_is_left_out(pob: PoB2Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Sorceress", level=70, name="t")["build_id"]
    first = server.set_skill_setup(bid, gems=[{"name": "Arc", "level": 12}, "Zenith II"], label="Clear", include_in_full_dps=True, weapon_set=1)
    edited = server.set_skill_setup(bid, group_index=first["group_index"], label="Boss")
    group = next(g for g in edited["stats"]["skills"] if g["index"] == first["group_index"])
    assert [(g["name"], g["level"]) for g in group["gems"]][0] == ("Arc", 12) and len(group["gems"]) == 2
    assert group["label"] == "Boss" and group["include_in_full_dps"] is True
    assert 'set2="false"' in pob.call("export_build", build_id=bid)["xml"].split('label="Boss"')[1].split(">")[0]
    with pytest.raises(ValueError, match="gems"):
        server.set_skill_setup(bid)


# --- Damage and Spirit measured the way the character plays ------------------


def _poison_dagger(pob: PoB2Client, build_id: str) -> None:
    pob.call("create_build", build_id=build_id, class_name="Shadow", level=90)
    raw = "Rarity: NORMAL\nOrnate Knife\nImplicits: 0"
    for slot in ("Weapon 1", "Weapon 1 Swap"):
        pob.call("equip_item", build_id=build_id, raw_text=raw, slot_name=slot)


def test_sustained_dps_leaves_out_bonuses_against_unpoisoned_enemies(pob: PoB2Client) -> None:
    """Low Tolerance is +60% Poison on targets that are not Poisoned: one hit, not every hit."""
    _poison_dagger(pob, "lt")
    plain = pob.call("set_skill_group", build_id="lt", gems=["Viper Strike"], set_as_main=True)["stats"]["offense"]
    assert plain["poison_dps"] > 0 and "first_hit_only" not in plain
    with_node = pob.call("modify_passives", build_id="lt", alloc_ids=[42959], dealloc_ids=[], attr_switches={}, weapon_set=0)
    offense = with_node["stats"]["offense"]
    assert offense["first_hit_only"]["passives"] == ["Low Tolerance"]
    assert offense["first_hit_only"]["combined_dps"] > offense["combined_dps"]


def test_spirit_stays_reserved_when_the_main_skill_uses_set_2(pob: PoB2Client) -> None:
    _poison_dagger(pob, "ws")
    aura = pob.call("set_skill_group", build_id="ws", gems=["Grim Bargain"], set_as_main=False)["stats"]["defense"]
    assert aura["spirit_reserved"] > 0
    after = pob.call("set_skill_group", build_id="ws", gems=["Viper Strike"], weapon_set=2, set_as_main=True)["stats"]["defense"]
    assert after["spirit_reserved"] == aura["spirit_reserved"]
    assert re.search(r'<ItemSet\b[^>]*weaponSet="2"', pob.call("export_build", build_id="ws")["xml"])


def test_weapon_rolls_are_valued_together_with_the_rest_of_the_item(pob: PoB2Client) -> None:
    """On an empty dagger, % physical looks nearly worthless. With the item's flat damage it is a top stat."""
    _poison_dagger(pob, "tw")
    raw = (
        "Rarity: RARE\nTest Fang\nOrnate Knife\nItem Level: 82\nImplicits: 0\n"
        "160% increased Physical Damage\nAdds 35 to 60 Physical Damage\n+3 to Level of all Melee Skills"
    )
    pob.call("equip_item", build_id="tw", raw_text=raw, slot_name="Weapon 1")
    pob.call("set_skill_group", build_id="tw", gems=["Viper Strike"], set_as_main=True, weapon_set=1)
    items = {i["key"]: i for i in pob.call("trade_weights", build_id="tw")["items"]}
    means = {w["id"]: w["mean"] for w in items["Weapon 1"]["weights"]}
    assert means["explicit.stat_1509134228"] > 50
    assert items["Weapon 1"]["category"] == "weapon.dagger"


def test_first_hit_bonuses_stay_out_of_full_dps_and_its_breakdown(pob: PoB2Client) -> None:
    """Viper Strike poisons through Full DPS while Dagger Stab is the main skill."""
    _poison_dagger(pob, "mix")
    pob.call("set_skill_group", build_id="mix", gems=["Viper Strike"], set_as_main=False, include_in_full_dps=True)
    plain = pob.call("set_skill_group", build_id="mix", gems=["Dagger Stab"], set_as_main=True, include_in_full_dps=True)["stats"]["offense"]
    assert plain["poison_dps"] == 0 and any(r["name"] == "Best Poison DPS" for r in plain["full_dps_breakdown"])
    offense = pob.call("modify_passives", build_id="mix", alloc_ids=[42959], dealloc_ids=[], attr_switches={}, weapon_set=0)["stats"]["offense"]
    assert offense["first_hit_only"]["passives"] == ["Low Tolerance"]
    assert offense["first_hit_only"]["full_dps"] > offense["full_dps"]
    # Comparisons start from the same sustained figure as the guide.
    assert pob.call("trade_weights", build_id="mix")["base_dps"] == pytest.approx(offense["full_dps"], rel=0.001)
    supports = pob.call("eval_supports", build_id="mix", candidates=[])["baseline"]
    assert supports["full_dps"] == pytest.approx(offense["full_dps"], rel=0.001)
    assert sum(r["dps"] * r["count"] for r in offense["full_dps_breakdown"]) == pytest.approx(offense["full_dps"], rel=0.01)


def test_measuring_a_guide_keeps_the_open_build(pob: PoB2Client) -> None:
    _poison_dagger(pob, "other")
    code = pob.call("export_build", build_id="other")["pob_code"]
    pob.call("create_build", build_id="prior", class_name="Shadow", level=20)
    assert pob.call("measure_trade_weights", code_or_xml=code)["items"]
    sessions = pob.call("list_sessions")
    assert sessions["active_build_id"] == "prior" and "trade-weights" not in sessions["build_ids"]
    assert pob.call("get_stats")["stats"]["character"]["level"] == 20
    with pytest.raises(Exception):
        pob.call("measure_trade_weights", code_or_xml="<PathOfBuilding2><Build")
    assert pob.call("list_sessions")["active_build_id"] == "prior"


def test_minion_gear_is_valued_without_the_full_dps_checkbox(pob: PoB2Client) -> None:
    pob.call("create_build", build_id="minion", class_name="Witch", level=90)
    raw = "Rarity: RARE\nTest Rod\nRattling Sceptre\nItem Level: 82\nImplicits: 0\n+3 to Level of all Minion Skills"
    pob.call("equip_item", build_id="minion", raw_text=raw, slot_name="Weapon 1")
    pob.call("set_skill_group", build_id="minion", gems=["Skeletal Arsonist"], set_as_main=True, include_in_full_dps=False)
    res = pob.call("trade_weights", build_id="minion")
    assert res["base_dps"] > 0
    texts = [w["text"] for w in next(i for i in res["items"] if i["key"] == "Weapon 1")["weights"]]
    assert any("Minion" in t for t in texts)
    # Another skill in Full DPS adds to the minion's damage instead of replacing it.
    pob.call("set_skill_group", build_id="minion", gems=["Spark"], set_as_main=False, include_in_full_dps=True)
    both = pob.call("trade_weights", build_id="minion")
    assert both["base_dps"] > res["base_dps"]
    texts = [w["text"] for w in next(i for i in both["items"] if i["key"] == "Weapon 1")["weights"]]
    assert any("Minion" in t for t in texts)


def test_config_inputs_need_the_type_pob2_expects() -> None:
    from poe2_mcp.profiles import check_config_inputs

    listed = [{"var": "EHPUnluckyWorstOf", "type": "list", "values": [1, 2, 4]}]
    assert "does not accept True" in check_config_inputs({"EHPUnluckyWorstOf": True}, listed)[0]
    assert check_config_inputs({"EHPUnluckyWorstOf": 1.0}, listed) == []
    options = [{"var": "conditionFullLife", "type": "check"}, {"var": "multiplierRage", "type": "count"}, {"var": "x", "type": "float"}]
    for bad in ({"conditionFullLife": "false"}, {"conditionFullLife": 1}, {"multiplierRage": "garbage"}, {"multiplierRage": True},
                {"multiplierRage": 1.5}, {"multiplierRage": -3}, {"x": float("nan")}):
        assert "does not accept" in check_config_inputs(bad, options)[0], bad
    assert check_config_inputs({"conditionFullLife": False, "multiplierRage": 30, "x": 1.5}, options) == []
    assert check_config_inputs({"conditionFullLife": None}, options) == []


@pytest.mark.parametrize("hits", [1, 5])
def test_proc_count_does_not_depend_on_tick_size(hits: int) -> None:
    """Each hit brings enough energy for one proc, and there is no cooldown."""
    counts = [
        combat_sim.simulate_combat_loop(
            1.0, tick_ms=tick, resources={"max_mana": 1000},
            primary_skill={"casts_per_sec": 20, "hits_per_cast": hits},
            triggers=[{"name": "t", "trigger_on": "hit", "energy_threshold": 10, "energy_per_event": 10, "icd_ms": 0}],
        )["triggers"][0]["procs"]
        for tick in (10, 50, 100)
    ]
    assert counts == [20 * hits] * 3


def test_a_disabled_support_still_fills_its_socket(pob: PoB2Client, conn: Any) -> None:
    bid = _full_link(pob)
    gems = [g for g in pob.call("get_stats", build_id=bid)["stats"]["skills"][1]["gems"]]
    kept = [{"name": g["name"], "level": g["level"], "enabled": i != len(gems) - 1} for i, g in enumerate(gems)]
    pob.call("set_skill_group", build_id=bid, group_index=2, gems=kept, set_as_main=True)
    res = optimizer.optimize_supports(pob, conn, bid, group_index=2)
    assert res["open_support_sockets"] == 0
    assert all(r["replaces"] for r in res["top_supports"])


def test_synergy_search_rejects_input_it_cannot_use(conn: Any) -> None:
    for bad in ({"query": "%"}, {"query": "  "}, {"query": "Comet", "entity_types": ["wepon"]}, {"query": "Comet", "limit": -1}):
        with pytest.raises(ValueError):
            interactions.find_synergies(conn, **bad)
    assert interactions.find_synergies(conn, "x%y")["matched_seeds"] == []


def test_every_imported_guide_gets_its_own_name(tmp_path: Any) -> None:
    def code(title: str) -> str:
        return guide_schema.encode_guide_share_code(
            guide_schema.BuildGuideSpec(slug="audit", title=title, base_class="Witch", ascendancy="Lich", core_mechanic="x")
        )

    def load(title: str) -> str:
        return str(web_guide.import_guide(code(title), load_stages_into_pob=False, guides_dir=tmp_path)["slug"])

    assert [load(t) for t in "abcd"] == ["audit", "audit-shared", "audit-shared-2", "audit-shared-3"]
    assert load("b") == "audit-shared"  # the same guide again is not a new copy

    # A token made before account hashes were removed still matches the cleaned copy on disk.
    old = guide_schema.BuildGuideSpec(slug="old", title="old", base_class="Witch", ascendancy="Lich", core_mechanic="x", stages=[
        guide_schema.ProgressionStageSpec(
            stage_id="s", label="S", stage_type="campaign_early", level_range="1-5",
            pob_code=encode_pob_code('<PathOfBuilding2><Build level="5"/><Import lastAccountHash="foobar"/></PathOfBuilding2>'),
        )
    ])
    token = guide_schema.encode_guide_share_code(old)
    slugs = [web_guide.import_guide(token, load_stages_into_pob=False, guides_dir=tmp_path)["slug"] for _ in range(3)]
    assert slugs == ["old"] * 3


def test_supports_that_block_the_skill_are_reported_and_not_ranked(pob: PoB2Client, conn: Any) -> None:
    limits = load_usage_limits(conn)
    assert limits["hit and run"].kind == "move" and limits["hit and run"].max_uses_per_second(1.35) == pytest.approx(0.4995)
    assert limits["combo finisher i"].kind == "combo" and limits["combo finisher i"].max_uses_per_second() is None
    assert "culmination i" not in limits  # it only adds a bonus per Combo, the skill stays usable

    bid = pob.call("create_build", class_name="Ranger", level=60, name="t")["build_id"]
    pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text="Rarity: NORMAL\nWarmonger Bow\nItem Level: 60\nImplicits: 0")
    gems = [{"name": "Poisonburst Arrow", "level": 10}]
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=gems, set_as_main=True)
    res = optimizer.optimize_supports(pob, conn, bid, group_index=1, fill_slots=3, top_n=200)
    names = {r["name"] for r in [*res["top_supports"], *res["recommended_added_links"]]}
    assert "Hit and Run" not in names
    assert "Hit and Run" in {r["name"] for r in res["usage_limited_supports"]}

    stats = pob.call(
        "set_skill_group", build_id=bid, group_index=1, gems=[*gems, {"name": "Hit and Run", "level": 1}], set_as_main=True
    )["stats"]
    limit = stats["offense"]["usage_limits"][0]
    assert limit["support"] == "Hit and Run" and limit["max_uses_per_second"] < stats["offense"]["speed"]
    assert any("cannot be used again until you move 10 metres" in w for w in stats["warnings"])


def _loop(tick: int, cast: dict, trigger: dict | None = None, resources: dict | None = None) -> dict:
    return combat_sim.simulate_combat_loop(
        1.0, tick_ms=tick, primary_skill={"casts_per_sec": 20, "mana_cost": 0, **cast}, resources=resources or {"max_mana": 1000},
        triggers=[{"name": "t", "trigger_on": "hit", "energy_threshold": 10, "energy_per_event": 10, "icd_ms": 0, **trigger}] if trigger is not None else None,
    )


def test_cooldowns_partial_hits_and_mana_on_hit_do_not_depend_on_tick_size() -> None:
    ticks = (10, 33, 50, 100)
    # A 50 ms cooldown is over when the next cast lands 50 ms later.
    assert [_loop(t, {}, {"icd_ms": 50})["triggers"][0]["procs"] for t in ticks] == [20] * 4
    # 1.5 hits per cast: the half hit only brings half the energy, so it never fills the trigger by itself.
    assert [_loop(t, {"hits_per_cast": 1.5}, {})["triggers"][0]["procs"] for t in ticks] == [20] * 4
    # Each cast costs the whole pool and its hit gives it back before the next one.
    mana = {"max_mana": 5, "mana_regen_per_sec": 0, "mana_on_hit": 5}
    assert [_loop(t, {"mana_cost": 5}, None, mana)["primary_skill"]["casts_executed"] for t in ticks] == [20] * 4


def test_a_full_trigger_waits_for_its_cooldown_and_its_mana() -> None:
    late = _loop(33, {"casts_per_sec": 1, "hits_per_cast": 2}, {"icd_ms": 300})["triggers"][0]
    assert late["procs"] == 2 and late["icd_blocked_ticks"] == 1
    poor = _loop(33, {"casts_per_sec": 1}, {"mana_cost": 50}, {"max_mana": 100, "starting_mana": 0, "mana_regen_per_sec": 100})["triggers"][0]
    assert poor["procs"] == 1 and poor["oom_blocked_ticks"] == 1


def test_ranking_passives_leaves_the_build_alone(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    """Trying out candidates used to lose the ascendancy choice and give the build the skills of every option."""
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Duelist", ascendancy="Master at Arms", level=40)["build_id"]
    before = server.modify_passives(bid, alloc_nodes=["Lessons in War"], passive_choices={"Lessons in War": "Brinerot"})["stats"]
    for _ in range(2):
        server.optimize_passives(bid, objective="ehp", max_distance=4, max_candidates=4)
    after = server.get_build_stats(bid)["stats"]
    assert [g["gems"][0]["name"] for g in after["skills"]] == [g["gems"][0]["name"] for g in before["skills"]]
    assert after["character"] == before["character"] and after["defense"] == before["defense"]


def test_item_mods_are_shown_on_request(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Warrior", level=40)["build_id"]
    server.equip_item(bid, raw_text="Rarity: RARE\nTest Loop\nRuby Ring\n+50 to maximum Life\n+20 to Strength")
    assert "mods" not in server.get_build_stats(bid)["stats"]["equipment"]["Ring 1"]
    assert "+50 to maximum Life" in server.get_build_stats(bid, include_item_mods=True)["stats"]["equipment"]["Ring 1"]["mods"]


def test_a_gem_the_character_is_too_low_for_is_flagged(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Warrior", level=12)["build_id"]
    assert "Sunder (level 31)" in server.set_skill_setup(bid, gems=["Sunder"])["too_early"]
    assert "too_early" not in server.set_skill_setup(bid, gems=["Earthquake"])
    rows = {r["name"]: r for r in server.search_gems("Sunder", limit=3)}
    assert rows["Sunder"]["usable_from_character_level"] == 31


def test_imported_character_starts_on_its_strongest_skill(monkeypatch: pytest.MonkeyPatch, pob: PoB2Client) -> None:
    monkeypatch.setattr(server, "get_pob_client", lambda: pob)
    bid = pob.call("create_build", class_name="Sorceress", level=60)["build_id"]
    for gem in ({"name": "Spark", "level": 1}, {"name": "Comet", "level": 15}, {"name": "Arc", "level": 1}):
        server.set_skill_setup(bid, gems=[gem])
    rows = server._pick_main_skill(bid)
    offense = server.get_build_stats(bid)["stats"]["offense"]
    assert [r["combined_dps"] for r in rows] == sorted((r["combined_dps"] for r in rows), reverse=True)
    assert offense["main_skill_name"] == rows[0]["skill"] == "Comet"


def test_a_slow_life_drain_costs_less_than_a_fast_one() -> None:
    def sustain(life_cost: float) -> float:
        stats = {
            "character": {"level": 70},
            "offense": {"combined_dps": 20000, "speed": 3.5, "life_cost": life_cost, "mana_cost": 0},
            # Keep some passive recovery so this measures drain speed independently of the zero-uptime failure.
            "defense": {"life": 1800, "life_unreserved": 1800, "mana_unreserved": 600, "net_life_regen": 1},
        }
        res = feel_audit.audit_build_feel(stats, stage_type="early_maps")
        gate = next(g for g in res["gates"] if g["category"] == "Life Sustain")
        assert gate["status"] == "WARN"
        return res["scores"]["sustain"]["score"]

    # 3 Life a cast at 3.5 casts a second empties 1,800 Life in about 189 s. At 60 a cast it lasts about 9 s.
    assert sustain(3) - sustain(60) >= 1.4


def test_timed_uses_know_a_totem_from_a_skill_you_use_yourself(pob: PoB2Client) -> None:
    """PoB2 keeps a skill's flags on its stat set. Read from the skill, they are always empty and a totem looks like a button to time."""
    bid = pob.call("create_build", class_name="Witch", level=60, name="Totem flags")["build_id"]
    for name, totem in (("Dark Effigy", True), ("Fireball", False)):
        pob.call("set_skill_group", build_id=bid, group_index=1, label=name, gems=[{"name": name, "level": 12}])
        rows = pob.call("skill_windows", build_id=bid, main_only=True)["rows"]
        assert rows and {(r["totem"], r["minion"], r["triggered"]) for r in rows} == {(totem, False, False)}, name
