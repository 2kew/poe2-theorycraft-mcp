"""Regressions from the second round of fresh-model runs (2026-12-17): traps that made models write wrong or padded guides."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace
from typing import Any, Iterator

import pytest

from poe2_mcp import damage_coverage, feel_audit, guide_preflight, mechanic_sandbox, optimizer, privacy, progression_validation, server
from poe2_mcp.config import DB_PATH
from poe2_mcp.pob_client import get_pob_client
from poe2_mcp.rotation_validation import validate_rotations


@pytest.fixture()
def builds() -> Iterator[list[str]]:
    ids: list[str] = []
    yield ids
    for bid in ids:
        get_pob_client().call("delete_session", build_id=bid)


def _new(builds: list[str], *args: Any, **kwargs: Any) -> str:
    bid = server.create_build(*args, **kwargs)["build_id"]
    builds.append(bid)
    return bid


# --- Checks that used to cry wolf ---------------------------------------------


def test_share_codes_are_not_mistaken_for_login_tokens() -> None:
    blob = "POE2GUIDE1:" + "eNrtXG1v2zgS" * 20 + "sk-abcdefghijklmnopqrstuv" + "Qm9vdHM" * 10 + "=="
    assert privacy.kinds_in(blob) == []
    assert privacy.kinds_in("my key is sk-ant-abcdefghijklmnopqrstuvwxyz0123") != []


def test_blind_is_not_a_missing_damage_line() -> None:
    assert damage_coverage.mechanics_of("Enemies you Blind have 20% reduced Accuracy applied to you") == ()
    assert damage_coverage.mechanics_of("30% more Damage against Blinded Enemies") == ("Damage",)


def test_a_reason_silences_unused_spirit_only_when_it_is_a_real_one() -> None:
    st = SimpleNamespace(kept_on_purpose={"Spirit": "kept for a Herald once the amulet has more Spirit"})
    assert guide_preflight.kept_on_purpose(st, "spirit")
    assert not guide_preflight.kept_on_purpose(SimpleNamespace(kept_on_purpose={"spirit": "later"}), "spirit")
    assert not guide_preflight.kept_on_purpose(SimpleNamespace(), "spirit")


def _aura_stage() -> SimpleNamespace:
    skill = lambda name, **kw: SimpleNamespace(**{"label": name, "gems": [name], "spirit_cost": 0.0, "role": "Main", "weapon_set": "Both", "notes": "", **kw})
    return SimpleNamespace(
        stage_id="maps", label="Maps", stage_type="endgame", build_id=None, pob_code="", feel_audit={}, scenarios={}, simulation_only=False,
        live_stats={"offense": {"combined_dps": 1000.0, "full_dps": 1000.0}},
        skills=[skill("Spark"), skill("Herald of Thunder", role="Spirit", spirit_cost=30.0)],
        damage_profiles={
            k: {"dps": 1000.0, "skill": "Spark", "variant": "Default", "enemy": "Map boss", "assumptions": ["Herald of Thunder on"], "method": "PoB2 combined_dps"}
            for k in ("ordinary", "buffed", "rotation")
        },
        mechanic_upkeep=[{"mechanic": "Herald of Thunder", "source": "Herald of Thunder", "action": "Turn it on once", "when": "always"}],
    )


def test_a_spirit_buff_needs_no_rotation_step() -> None:
    spec = SimpleNamespace(stages=[_aura_stage()], how_to_play={"mapping": ["Cast Spark into packs."], "bossing": ["Cast Spark at the boss."]})
    assert "rotation_cue_missing" not in {f["code"] for f in validate_rotations(spec)}


def test_a_null_figure_labeled_unknown_says_nothing_needs_fixing() -> None:
    stage = _aura_stage()
    stage.damage_profiles["rotation"] = {**stage.damage_profiles["rotation"], "dps": None, "method": "PoB2 does not model this rotation"}
    spec = SimpleNamespace(stages=[stage], how_to_play={"mapping": ["Cast Spark into packs."], "bossing": ["Cast Spark at the boss."]})
    found = [f for f in validate_rotations(spec) if f["code"] == "profile_unverified"]
    assert found and "Nothing to fix" in found[0]["message"] and found[0]["severity"] == "warning"


# --- Numbers the tools used to get wrong ---------------------------------------


def test_gem_level_advice_respects_attributes_and_tier() -> None:
    assert progression_validation.best_gem_level_within("Wind Dancer", 88, {"dex": 108}) == 14
    assert progression_validation.best_gem_level_within("Wind Dancer", 90, {"dex": 999}) == 20
    tier = progression_validation.gem_tier("Wind Dancer")
    low = progression_validation.best_gem_level_within("Wind Dancer", 88, {"dex": 0})
    assert low is None or low >= tier


def test_overlap_model_adds_nothing_until_told_how_many_hits_land(builds: list[str]) -> None:
    bid = _new(builds, "Sorceress", level=40)
    server.set_skill_setup(bid, ["Spark"])
    out = mechanic_sandbox.simulate_mechanic_hypothesis(get_pob_client(), build_id=bid, model="multi_hit_overlap")
    assert out["projections"]["expected_dps"] == pytest.approx(out["projections"]["pob2_floor_dps"], rel=0.01)
    assert "expected_overlaps" in out["note"]
    given = mechanic_sandbox.simulate_mechanic_hypothesis(get_pob_client(), build_id=bid, model="multi_hit_overlap", params={"expected_overlaps": 3})
    assert "note" not in given and given["projections"]["expected_dps"] > given["projections"]["pob2_floor_dps"]


def test_running_dry_in_seconds_fails_the_sustain_check(builds: list[str]) -> None:
    bid = _new(builds, "Sorceress", level=30)
    server.set_skill_setup(bid, ["Spark"])
    stats = get_pob_client().call("get_stats", build_id=bid)["stats"]
    stats["offense"].update(mana_cost=60.0, speed=2.0)
    stats["defense"].update(mana_regen=5.0, mana_leech_rate=0.0, mana_unreserved=150.0)
    gate = next(g for g in feel_audit.audit_build_feel(stats, "campaign_late")["gates"] if g["category"] == "Mana Sustain")
    assert gate["status"] == "FAIL" and "runs out" in gate["message"] and "of the number shown" in gate["message"]
    assert feel_audit.audit_build_feel(stats, "campaign_late")["scores"]["sustain"]["score"] < 5


# --- Supports that work against the skill ------------------------------------


def test_close_combat_is_left_out_of_a_ranged_skill_but_longshot_is_not(builds: list[str]) -> None:
    bid = _new(builds, "Ranger", level=60)
    server.set_skill_setup(bid, ["Lightning Arrow"])
    with sqlite3.connect(DB_PATH) as conn:
        found = optimizer._support_conflicts(get_pob_client(), conn, bid, ["Lightning Arrow"], ["Close Combat I", "Longshot I"])
    assert "Close Combat I" in found and "Longshot I" not in found


# --- Tools that were missing a way to do something ---------------------------


def test_anoint_goes_on_the_amulet_without_spending_points(builds: list[str]) -> None:
    bid = _new(builds, "Witch", level=90)
    server.equip_item(bid, slot_name="Amulet", raw_text="Rarity: Normal\nGold Amulet\n--------\nItem Level: 80")
    before = get_pob_client().call("get_stats", build_id=bid)["stats"]["character"]["passive_points_used"]
    with sqlite3.connect(DB_PATH) as conn:
        name = conn.execute("SELECT name FROM passives WHERE anoint_recipe_json NOT IN ('', '[]') ORDER BY name LIMIT 1").fetchone()[0]
    out = server.equip_item(bid, anoint=name)
    assert out["anointed"] == name and out["oils"]
    stats = get_pob_client().call("get_stats", build_id=bid)["stats"]
    assert stats["character"]["passive_points_used"] == before
    assert not any(s.startswith("Amulet: no anoint") for s in stats.get("unused_slots") or [])
    with pytest.raises(ValueError, match="cannot be anointed"):
        server.equip_item(bid, anoint="Not A Passive")


def test_skill_text_from_explain_keywords_is_readable() -> None:
    from poe2_mcp import keywords

    text = keywords.explain(["Galvanic Rounds"]).get("explained_by_these_skills", {}).get("Galvanic Rounds", "")
    assert text and "=" not in text and "_" not in text


# --- Summoners: what the engine measured against the old draft (14.8k damage at level 90) ---


def test_summoner_draft_uses_free_minion_skills_minion_levels_and_a_curse(builds: list[str]) -> None:
    res = server.draft_stage("Skeletal Brute", 90, class_name="Witch", ascendancy="Infernalist", stage_type="endgame")
    builds.append(res["build_id"])
    roles = {a.get("role") for a in res["auras"]}
    assert {"Minion buff", "Curse"} <= roles
    # Free Spirit goes to more minions: other kinds, or more of the same when those add more damage.
    groups = get_pob_client().call("get_stats", build_id=res["build_id"])["stats"]["skills"]
    brutes = next(g["gems"][0] for g in groups if g["gems"] and g["gems"][0]["name"] == "Skeletal Brute")
    assert "Minion" in roles or int(brutes.get("count") or 1) > 1
    assert res["measured"]["spirit_free"] >= 0 and res["measured"]["damage"] > 25_000
    gear = get_pob_client().call("get_stats", build_id=res["build_id"])["stats"]["equipment"]
    for slot in ("Helmet", "Amulet"):
        assert any("Level of all Minion Skills" in m for m in gear[slot]["mods"]), slot


def test_gems_sharing_a_name_with_a_legacy_row_are_available() -> None:
    # A legacy row came first in the game files and hid the live one, so elemental builds never got Elemental Penetration.
    import json

    from poe2_mcp import datamine

    lookup = {g["name"]: g for g in json.loads(datamine.PACKAGED_LOOKUP.read_text(encoding="utf-8"))["gems"]}
    assert lookup["Elemental Penetration"]["availability"] == "craftable"
    assert lookup["Skeletal Sniper"]["availability"] == "craftable"
    # Bind Spectre and Tame Beast turn a monster into these gems.
    assert lookup["Spectre: {0}"]["availability"] == lookup["Companion: {0}"]["availability"] == "craftable"
    with sqlite3.connect(DB_PATH) as conn:
        found = dict(conn.execute("SELECT name, availability FROM gems WHERE name IN ('Elemental Penetration', 'Skeletal Sniper', 'Summon Spectre')"))
    assert set(found.values()) == {"craftable"} and len(found) == 3


def test_a_bound_monster_minion_is_drafted_with_a_monster_and_how_to_get_it(builds: list[str]) -> None:
    d = server.draft_stage("Summon Spectre", 60, "Witch")
    builds.append(d["build_id"])
    assert d["measured"]["damage"] > 0 and "Bind Spectre" in d["monster"]["how_to_get"] and d["monster"]["alternatives"]


def test_a_finisher_that_needs_glory_is_flagged_and_ranked_after_real_main_skills() -> None:
    ranked = server.rank_main_skills("Warrior", 60, weapon_type="Two Hand Mace", top=40)["skills"]
    hammer = next(r for r in ranked if r["skill"] == "Hammer of the Gods")
    assert hammer["needs_resource"] == "Glory"
    assert ranked.index(hammer) > max(i for i, r in enumerate(ranked) if not r.get("needs_resource") and not r.get("attributes_missing"))


def test_a_drafted_ranged_skill_gets_no_support_that_works_against_it(builds: list[str]) -> None:
    # Oil Barrage used to be linked with Close Combat (melee range only) and Elemental Focus (stops the Ignite it relies on).
    d = server.draft_stage("Oil Barrage", 90, "Druid", "Shaman", stage_type="endgame")
    builds.append(d["build_id"])
    assert not {"Close Combat II", "Elemental Focus"} & set(d["supports"])
    assert not [f for f in d["still_to_fix"] if "PoB2 still counts its damage" in f["fix"] or "hits from range" in f["fix"]]


def test_a_guide_page_link_resolves_to_its_guide_file(monkeypatch):
    import io
    import json as _json
    import socket

    from poe2_mcp import web_guide

    seen = {}
    body = {"value": _json.dumps({"spec": {"title": "x"}}).encode()}

    class FakeOpener:
        def open(self, req, timeout=0):
            seen["url"] = req.full_url
            return io.BytesIO(body["value"])

    def fake_dns(host, port, *a, **k):
        ip = {"example.github.io": "185.199.108.153", "internal.example": "10.0.0.5"}.get(host, "127.0.0.1")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(web_guide.socket if hasattr(web_guide, "socket") else socket, "getaddrinfo", fake_dns)
    monkeypatch.setattr(web_guide.urllib.request, "build_opener", lambda *a: FakeOpener())
    assert web_guide._fetch_guide_page("https://example.github.io/site/?g=my_guide") == {"title": "x"}
    assert seen["url"] == "https://example.github.io/site/guides/my_guide.guide.json"
    for bad in ("https://example.github.io/?g=../secret", "file:///C:/x.guide.json", "https://example.github.io/page.html",
                "http://localhost/?g=a", "http://internal.example/?g=a"):
        with pytest.raises(ValueError):
            web_guide._fetch_guide_page(bad)
    body["value"] = b"null"
    with pytest.raises(ValueError, match="guide file"):
        web_guide._fetch_guide_page("https://example.github.io/?g=a")


# --- Third round (2026-12-17): Haiku newbie caster, Sol finisher and traps, Opus summoner -----------------


def test_a_gem_with_a_hidden_tier_0_twin_is_still_cuttable() -> None:
    # PoB2 lists Skeletal Sniper twice under one effect; the hidden Tier 0 copy made the validator refuse every Sniper build.
    data = progression_validation._game_data(progression_validation.Path(DB_PATH), progression_validation.Path(progression_validation.POB2_SRC_DIR))
    assert data.gems_by_effect["SummonSkeletalSnipersPlayer"].tier >= 1
    assert progression_validation.usable_from_level("Skeletal Sniper") == 1


def test_bound_minions_say_where_they_come_from_instead_of_granted_only() -> None:
    row = server.search_gems("Summon Spectre", limit=1)[0]
    assert row["availability"] != "granted_only" and "Bind Spectre" in row["note"]


def test_a_finisher_is_not_averaged_as_if_it_could_be_pressed_back_to_back() -> None:
    from poe2_mcp import rotation_cost

    assert rotation_cost._finishers(["Hammer of the Gods", "Sunder"]) == {"Hammer of the Gods": "Glory"}


def test_twin_start_classes_explain_why_their_rankings_match() -> None:
    with server._conn() as conn:
        out = server.db.get_class_overview(conn, "Sorceress")
    assert out["shares_start_with"] == ["Witch"] and "ascendanc" in out["note"]


def test_passive_is_accepted_as_a_synergy_kind() -> None:
    out = server.find_synergies("life regeneration", entity_types=["passive"], limit=5)
    assert all(s.get("entity_type", s.get("type", "notable")) in ("notable", "keystone") for s in out["synergies"])


def test_verification_steps_may_be_a_list() -> None:
    from poe2_mcp.guide_schema import VerificationTest

    assert VerificationTest(id="a", title="t", steps=["Enter a map", "Hit the boss"], expected="x").steps == "1. Enter a map\n2. Hit the boss"


def test_regen_is_reported_when_nothing_degenerates_life(builds: list[str]) -> None:
    # PoB2 sets NetLifeRegen only when the build has a degen, so a plain build used to report 0 regen to the sustain checks.
    bid = _new(builds, "Warrior", "Titan", 70)
    server.equip_item(bid, raw_text="Rarity: Rare\nRegen Band\nRuby Ring\n--------\nItem Level: 70\n--------\n12 Life Regeneration per second", slot_name="Ring 1")
    defense = server.get_build_stats(bid)["stats"]["defense"]
    assert float(defense["life_regen"]) > 0 and float(defense["net_life_regen"]) == pytest.approx(float(defense["life_regen"]), rel=0.01)


def test_removing_the_main_skill_makes_the_damage_skill_main_not_an_aura(builds: list[str]) -> None:
    bid = _new(builds, "Witch", None, 40)
    first = server.set_skill_setup(bid, ["Fireball"])["group_index"]
    server.set_skill_setup(bid, ["Herald of Ash"])
    server.set_skill_setup(bid, ["Spark"])
    server.set_skill_setup(bid, group_index=first, set_as_main=True)
    server.set_skill_setup(bid, group_index=first, remove=True)
    assert server.get_build_stats(bid)["stats"]["offense"]["main_skill_name"] == "Spark"


def test_a_summoner_prefers_a_passive_that_grants_a_minion_over_one_that_grants_a_spell_form() -> None:
    from poe2_mcp import db, gearing

    conn = db.connect_db()
    focus = gearing._focus_words(conn, "Skeletal Sniper Minion")
    assert "minion" in focus
    hound = {"stats": ["Grants Skill: Summon Infernal Hound"]}
    demon = {"stats": ["Grants Skill: Demon Form"]}
    assert gearing._fit(conn, hound, focus) > 0 > gearing._fit(conn, demon, focus)
    # Defence lines say nothing about the skill.
    assert gearing._fit(conn, {"stats": ["10% reduced Fire Damage taken"]}, focus) == 0


def test_a_draft_says_how_to_play_its_timed_buffs_and_skips_skills_that_stay() -> None:
    from poe2_mcp import db, drafting

    def skill(name: str, role: str, spirit: float = 0) -> dict[str, Any]:
        return {"gems": [name], "role": role, **({"spirit_cost": spirit} if spirit else {})}

    stage = {"stage_id": "late-32", "skills": [
        skill("Skeletal Sniper", "Main"), skill("Pain Offering", "Minion buff"), skill("Summon Infernal Hound", "Minion"),
        skill("Herald of Ash", "Buff", 30), skill("Raise Zombie", "Minion"), skill("Elemental Weakness", "Curse"),
    ]}  # fmt: skip
    htp, upkeep = drafting._rotation(db.connect_db(), stage, True)
    steps = htp["mapping"] + htp["bossing"]
    assert {s["skill"] for s in steps} == {"Skeletal Sniper", "Pain Offering", "Raise Zombie", "Elemental Weakness", "Summon Infernal Hound"}
    hound = [s for s in steps if s["skill"] == "Summon Infernal Hound"]
    assert len(hound) == 1 and hound[0]["optional"] and "once" in hound[0]["detail"]
    assert all(s["stages"] == ["late-32"] for s in steps)
    assert htp["bossing"][0]["skill"] in ("Pain Offering", "Elemental Weakness")
    assert [u["mechanic"] for u in upkeep] == ["Pain Offering"]
    # A main skill that raises corpses or is a warcry is not told to summon once or to hit every pack.
    zombie, _ = drafting._rotation(db.connect_db(), {"stage_id": "s", "skills": [skill("Raise Zombie", "Main")]}, True)
    assert "corpse" in zombie["mapping"][0]["detail"] and zombie["bossing"]
    cry, cry_upkeep = drafting._rotation(db.connect_db(), {"stage_id": "s", "skills": [skill("Infernal Cry", "Main")]}, False)
    assert [u["mechanic"] for u in cry_upkeep] == ["Infernal Cry"]


def test_a_totem_is_measured_by_the_skill_it_uses_not_the_one_that_places_it(builds: list[str]) -> None:
    client = get_pob_client()
    bid = _new(builds, "Warrior", level=40)
    # Chosen before any weapon is equipped, when nothing deals damage yet.
    server.set_skill_setup(bid, [{"name": "Shockwave Totem", "level": 10}], group_index=None, set_as_main=True)
    main = next(g for g in client.call("get_stats", build_id=bid)["stats"]["skills"] if g.get("is_main"))
    assert main["main_active_skill"] == 2
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nMarauding Mace\nAdds 20 to 30 Physical Damage")
    stats = client.call("get_stats", build_id=bid)["stats"]
    assert stats["offense"]["main_skill_name"] == "Shockwave Slam" and stats["offense"]["combined_dps"] > 0
    assert stats["offense"]["totems_allowed"] == 1
    # 1 is every caller's default, so it means "no choice"; a later index chosen by the caller stays.
    client.call("set_skill_group", build_id=bid, group_index=main["index"], gems=[{"name": "Fire Trap", "level": 10}], label="",
                set_as_main=True, include_in_full_dps=False, main_active_skill=2)
    assert client.call("get_stats", build_id=bid)["stats"]["skills"][main["index"] - 1]["main_active_skill"] == 2
    client.call("set_skill_group", build_id=bid, group_index=main["index"], gems=[{"name": "Shockwave Totem", "level": 10}], label="",
                set_as_main=True, include_in_full_dps=False, main_active_skill=1)
    # PoB2 shows one totem; the quote says how many can be out, counting the gem's own one.
    assert "totems_allowed" not in server.get_build_stats(bid)["dps_to_quote"]
    server.equip_item(bid, "Amulet", raw_text="Rarity: RARE\nTest\nCrimson Amulet\n+1 to maximum number of Summoned Totems", simulation_only=True)
    quote = server.get_build_stats(bid)["dps_to_quote"]
    assert quote["totems_allowed"] == 2 and "one totem" in quote["note"]


def test_a_trap_is_counted_once_per_cooldown_not_at_throwing_speed(builds: list[str]) -> None:
    client = get_pob_client()
    bid = _new(builds, "Mercenary", level=40)
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nTaut Crossbow\nAdds 10 to 20 Physical Damage")
    server.set_skill_setup(bid, [{"name": "Fire Trap", "level": 12}], group_index=None, set_as_main=True)
    res = server.get_build_stats(bid)
    off = res["stats"]["offense"]
    assert off["trap_cooldown"] == 6 and off["stored_uses"] == 2
    hits_per_second = off["average_damage"] / off["trap_cooldown"]
    assert hits_per_second * 0.95 <= off["total_dps"] <= hits_per_second * 1.05
    assert hits_per_second <= off["combined_dps"] <= hits_per_second + off["total_dot_dps"] + 1
    assert "6 s cooldown" in res["dps_to_quote"]["note"]
    # Ticked for Full DPS while another skill is selected, it adds the same capped hits.
    trap = next(g for g in res["stats"]["skills"] if g.get("is_main"))
    client.call("set_skill_group", build_id=bid, group_index=trap["index"], only_full_dps=True)
    server.set_skill_setup(bid, [{"name": "Explosive Grenade", "level": 12}], group_index=None, set_as_main=True)
    full = client.call("get_stats", build_id=bid)["stats"]["offense"]["full_dps_breakdown"]
    row = next(e for e in full if e.get("name") == "Fire Trap")
    assert row["dps"] <= hits_per_second * 1.05


def test_a_totem_or_trap_profile_says_what_one_number_stands_for() -> None:
    from poe2_mcp import drafting, upgrades

    assert drafting._count_notes({"totems_allowed": 3}) == ["One totem's damage; up to 3 can stand at once"]
    assert drafting._count_notes({"totems_allowed": 1}) == ["One totem's damage"]
    assert drafting._count_notes({"trap_cooldown": 6}) == ["One throw every 6.0 s, the trap's cooldown"]
    assert drafting._count_notes({"combined_dps": 100}) == []
    assert [upgrades.supports_expected(n) for n in (20, 45, 70)] == [0, 3, 4]


def test_traps_are_thrown_from_a_trap_and_all_of_them_are_ranked() -> None:
    from poe2_mcp import db, drafting

    assert db.weapon_class("Traps") == "Trap"
    assert drafting._weapons_of("", '["attack", "trap", "fire"]', "Attack") == ["Trap"]
    assert drafting._weapons_of("", '["attack", "warcry"]', "Attack") == []
    ranked = server.rank_main_skills("Shadow", 45, kind="trap")["skills"]
    names = [r["skill"] for r in ranked]
    # Several traps, not just the last one measured: the list length must not follow a measured number.
    assert {"Fire Trap", "Null Trap", "Electrocution Trap"} <= set(names)
    assert {r["weapon"] for r in ranked} == {"Trap"}


def test_a_trap_tool_adds_its_cooldown_use_and_a_round_pays_for_the_throw(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=60)
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nClockwork Trap\nSkills which Throw Traps have +1 Cooldown Use\nSkills which Throw Traps have 50% increased Cooldown Recovery Rate")
    server.set_skill_setup(bid, [{"name": "Fire Trap", "level": 12}], group_index=None, set_as_main=True)
    off = server.get_build_stats(bid)["stats"]["offense"]
    # PoB2 leaves "Skills which Throw Traps have ..." unread; the shim reads it as a trap modifier.
    assert off["stored_uses"] == 3
    assert off["trap_cooldown"] == pytest.approx(4.0, abs=0.1)
    step = server.estimate_rotation_cost(bid, steps=[{"skill": "Fire Trap", "uses": 3}])["steps"][0]
    # The explosion costs nothing; the throw does.
    assert step["mana_per_use"] > 0 and step["stored_uses"] == 3 and step["cooldown_s"] == pytest.approx(off["trap_cooldown"], abs=0.01)


def test_expert_planning_adds_a_cooldown_use_to_a_trap(builds: list[str]) -> None:
    bid = _new(builds, "Shadow", level=60)
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nClockwork Trap\nAdds 10 to 20 Physical Damage")
    server.set_skill_setup(bid, [{"name": "Fire Trap", "level": 12}], group_index=None, set_as_main=True)
    before = server.get_build_stats(bid)["stats"]["offense"]["stored_uses"]
    get_pob_client().call("set_custom_mods", build_id=bid, mods=["Non-Instant Skills with Cooldowns have +1 Cooldown Use"], group_title="t", mode="replace", enabled=True)
    assert server.get_build_stats(bid)["stats"]["offense"]["stored_uses"] == before + 1


def test_a_passive_that_gives_traps_a_cooldown_use_counts(builds: list[str]) -> None:
    # The tree is read before the shim starts, so its "Skills which Throw Traps have ..." lines are read again then.
    bid = _new(builds, "Shadow", level=90)
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nClockwork Trap\nAdds 10 to 20 Physical Damage")
    server.set_skill_setup(bid, [{"name": "Fire Trap", "level": 12}], group_index=None, set_as_main=True)
    before = server.get_build_stats(bid)["stats"]["offense"]["stored_uses"]
    server.modify_passives(bid, alloc_nodes=["Engineering Enigma"])
    assert server.get_build_stats(bid)["stats"]["offense"]["stored_uses"] == before + 1


def test_a_round_charges_each_trap_for_its_own_throw(builds: list[str]) -> None:
    # Null Trap grants its explosion, Grasp of Darkness and then the throw, so the throw is not simply the next skill.
    bid = _new(builds, "Shadow", level=60)
    server.equip_item(bid, "Weapon 1", raw_text="Rarity: RARE\nTest\nClockwork Trap\nAdds 10 to 20 Physical Damage")
    server.set_skill_setup(bid, [{"name": "Fire Trap", "level": 12}, {"name": "Null Trap", "level": 12}], group_index=None, set_as_main=True)
    steps = server.estimate_rotation_cost(bid, steps=[{"skill": "Fire Trap", "uses": 1}, {"skill": "Null Trap", "uses": 1}])["steps"]
    fire, null = steps
    assert fire["mana_per_use"] > 0 and null["mana_per_use"] > 0
    assert fire["cooldown_s"] != null["cooldown_s"] or fire["mana_per_use"] != null["mana_per_use"]
