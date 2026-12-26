"""Support ranking keeps conditional supports and unmeasured enablers honest, and never calls a support dead from tags.

Ambrosia II on Galvanic Rounds was ranked for continuous use although each use spends 35% of the mana flask's charges;
Perpetual Charge was offered as the swap victim because PoB2 measures its charge retention at nothing. Rain of Arrows
with a lightning bow gains from elemental supports although the skill has no elemental tag."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import damage_coverage, db, feel_audit, optimizer, rotation_cost
from poe2_mcp.usage_limits import load_conditional_supports

ROOT = Path(__file__).parents[1]
GALVANIC_GUIDE = ROOT / "guides" / "gemling-crossbow-plasma-galvanic-endgame.guide.json"
BOW_GUIDE = ROOT / "guides" / "battle-opus-noob-lightning-arrow-deadeye.guide.json"
RAIN_GUIDE = ROOT / "guides" / "rain-of-arrows-ranger-deadeye.guide.json"
POB_DATA = rotation_cost.crossbow_mana_unknown("Galvanic Rounds", 0)  # the installed PoB2 data reads crossbow shots


@pytest.fixture(scope="module")
def conn() -> Iterator[Any]:
    c = db.connect_db()
    yield c
    c.close()


def test_conditional_supports_come_from_gem_data(conn: Any) -> None:
    limits = load_conditional_supports(conn)
    ambrosia = limits["ambrosia ii"]
    assert (ambrosia.kind, ambrosia.amount, ambrosia.resource) == ("flask", 35.0, "mana")
    assert "35% of your maximum Mana Flask charges" in ambrosia.condition and "full flask on every use" in ambrosia.condition
    assert limits["concoct i"].kind == "flask" and limits["concoct i"].resource == "life"
    shots = limits["charged shots ii"]
    assert shots.kind == "every" and shots.share_of_uses() == pytest.approx(1 / 3)
    assert limits["abiding hex"].kind == "spends" and "Power Charge" in limits["abiding hex"].condition
    assert limits["rageforged i"].kind == "spends" and "Rage" in limits["rageforged i"].condition
    assert limits["hit and run"].kind == "move"  # the usage limits are kept
    # An enabler or a plain damage support is not a limit.
    assert "perpetual charge" not in limits and "elemental focus" not in limits and "longshot ii" not in limits


def test_elemental_supports_are_not_demoted_by_skill_tags(conn: Any) -> None:
    # Rain of Arrows has no elemental tag, but a lightning bow gives it Lightning damage that these supports scale.
    names, _ = optimizer._rank_compatible_supports(conn, ["Rain of Arrows"], set(), set(), True, 90)
    assert {"Elemental Focus", "Elemental Armament II"} <= set(names)


def test_shock_starter_text_names_only_real_consumers(conn: Any) -> None:
    traits = optimizer._skill_traits(conn, ["Galvanic Rounds"])
    stats = optimizer._support_stats(conn, "Elemental Focus")
    plain = optimizer._intrinsic_conflict(traits, "Elemental Focus", stats, shock_source=True)
    assert plain and "stops Shock" in plain and "Siphoning" not in plain
    named = optimizer._intrinsic_conflict(traits, "Elemental Focus", stats, shock_source=True, consumers=["Siphoning Strike"])
    assert "Siphoning Strike consumes the Shock" in named
    falling = optimizer._intrinsic_conflict(optimizer._skill_traits(conn, ["Falling Thunder"]), "Elemental Focus", stats)
    assert falling and "Siphoning" not in falling


def test_an_ordinary_support_used_on_another_skill_stays_on_offer(conn: Any) -> None:
    ranked, _ = optimizer._rank_compatible_supports(conn, ["Sword Slash"], set(), {"rapid attacks i"}, True, None)
    assert {"Rapid Attacks I", "Rapid Attacks II"} <= set(ranked)
    # Inside one skill the other grade is still the same support.
    own, _ = optimizer._rank_compatible_supports(conn, ["Sword Slash"], {"rapid attacks i"}, set(), True, None)
    assert not {"Rapid Attacks I", "Rapid Attacks II"} & set(own)


def test_a_lineage_support_goes_into_as_many_skills_as_the_character_may_carry(conn: Any) -> None:
    def stats(copies: int | None, *worn: int) -> dict[str, Any]:
        gems = [{"name": "Uhtred's Exodus", "support": True}, {"name": "Extraction", "support": True}]
        return {"character": {"lineage_copies": copies}, "skills": [{"index": i, "gems": gems if i in worn else []} for i in (1, 2, 3)]}

    assert optimizer.spent_lineage(conn, stats(None, 2), 1) == {"uhtred's exodus"}  # never the ordinary one
    assert optimizer.spent_lineage(conn, stats(None, 1), 1) == set()  # its own copy is not in the way
    assert optimizer.spent_lineage(conn, stats(2, 2), 1) == set() and optimizer.spent_lineage(conn, stats(2, 2, 3), 1) == {"uhtred's exodus"}
    # Passing every name used elsewhere, as older callers do, is safe too, with or without the old switch.
    for old_switch in (True, False):
        names, _ = optimizer._rank_compatible_supports(conn, ["Essence Drain"], set(), {"uhtred's exodus", "extraction"}, old_switch, None)
        assert "Extraction" in names and "Uhtred's Exodus" not in names


def test_dependency_and_defence_lines_are_reported() -> None:
    dep = damage_coverage.dependency_of
    assert dep("Supported Skills have 25% chance to not remove Charges but still count as consuming them") == ("Charges",)
    assert dep("25% chance to load a bolt into all Crossbow skills on dealing a Killing Blow with Supported Skill") == ("Ammunition",)
    assert dep("One in every 3 shots with Supported Skills is a Charged Shot") == ("One use in N",)
    assert dep("Requires 100 Glory to use") == ("Glory and Combo",)
    assert dep("Gain 5 Life Flask, Mana Flask and Charm Charges when you kill an enemy with Supported Skills") == ("Flask charges",)
    assert dep("12% increased Impale Magnitude") == ()
    audit = {
        "stats": {"character": {"level": 90}, "offense": {"main_socket_group": 1}},
        "passives": [
            {"node_name": "Perfect Crime", "ascendancy": "Infiltrator", "line": "20% of Damage from Hits is taken from your nearest Shade's Life before you"},
            {"node_name": "Target: Cadigan's Forge", "ascendancy": "Infiltrator", "line": "+2 to maximum Runic Ward per 5 Energy Shield on Equipped Body Armour"},
        ],
        "gems": [
            {"group_index": 1, "gem_name": "Eclipse", "line": "Requires 100 Glory to use"},
            {"group_index": 7, "gem_name": "Side Skill", "line": "Supported Skills consume an Endurance Charge on Use"},
        ],
    }  # fmt: skip
    out = damage_coverage.summarize(audit)
    depends = {d["what"]: d["lines"] for d in out["use_depends_on"]}
    assert depends == {"Glory and Combo": ["Requires 100 Glory to use (Eclipse)"]}  # a side skill's line is not core
    defence = {d["what"] for d in out["defence_not_counted"]}
    assert {"Hits taken by another", "Runic Ward", "Shades"} <= defence


def test_maligaros_perfection_is_an_item_not_an_empowering_buff() -> None:
    assert damage_coverage.mechanics_of("Maligaro's Perfection") == ()
    assert damage_coverage.mechanics_of("Grants Item: Maligaro's Perfection") == ()
    assert damage_coverage.mechanics_of("You have Perfection") == ("Empowering buffs",)
    audit = {
        "stats": {"character": {"level": 90}, "offense": {"main_socket_group": 1}},
        "passives": [{"node_name": "The Grand Heist", "ascendancy": "Infiltrator", "line": "Maligaro's Perfection"}],
    }
    assert "Empowering buffs" not in {g["mechanic"] for g in damage_coverage.summarize(audit).get("mechanics") or []}
    # The Impale estimate has no number for a Spell's Impales, so the advice does not promise one.
    assert "no_supported_estimate" in damage_coverage.NOTE and "quote no number" in damage_coverage.NOTE


def _feel_stats(phys: float) -> dict[str, Any]:
    return {
        "character": {"level": 90},
        "offense": {"main_skill_name": "Plasma Blast", "combined_dps": 200000.0, "full_dps": 200000.0, "total_dps": 200000.0,
                    "total_dot_dps": 0.0, "speed": 2.0, "mana_cost": 20.0, "aoe_radius_m": 2.4},
        "defense": {"life": 3000.0, "life_unreserved": 3000.0, "mana": 900.0, "mana_unreserved": 900.0, "energy_shield": 2700.0,
                    "spirit": 100.0, "spirit_unreserved": 30.0, "phys_max_hit": phys, "fire_max_hit": 26000.0,
                    "cold_max_hit": 26000.0, "lightning_max_hit": 26000.0, "chaos_max_hit": 10800.0, "fire_res": 75.0,
                    "cold_res": 75.0, "lightning_res": 75.0, "chaos_res": 44.0, "net_life_regen": 150.0, "life_leech_rate": 0.0,
                    "mana_regen": 60.0, "mana_leech_rate": 0.0, "movement_speed_mod": 1.3},
        "skills": [], "warnings": [],
    }  # fmt: skip


@pytest.mark.parametrize("phys", [2000.0, 5000.0, 7730.0, 9000.0, 20000.0])
@pytest.mark.parametrize("stage", ["endgame", "pinnacle"])
def test_full_shield_caveat_is_said_once(phys: float, stage: str) -> None:
    audit = feel_audit.audit_build_feel(_feel_stats(phys), stage)
    one_shot = next(g for g in audit["gates"] if g["category"] == "1-Shot Safety")
    assert one_shot["message"].count("full Energy Shield") == 1
    assert sum(r.count("PoB2's limits assume full Energy Shield") for r in audit["remediation"]) <= 1


class _FakePoB:
    """One skill group measured by fixed numbers. ``socketed`` maps a support to its removal delta."""

    def __init__(
        self,
        skill: str,
        socketed: dict[str, float],
        gains: dict[str, float],
        unmapped: list[tuple[str, str]],
        disabled: frozenset[str] = frozenset(),
        not_applied: frozenset[str] = frozenset(),
        unmapped_fails: type[Exception] | None = None,
    ) -> None:
        self.skill, self.socketed, self.gains, self.unmapped = skill, socketed, gains, unmapped
        self.disabled, self.not_applied, self.unmapped_fails = disabled, not_applied, unmapped_fails
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, action: str, **kw: Any) -> dict[str, Any]:
        self.calls.append((action, kw))
        if action == "get_stats":
            gems = [{"name": self.skill, "support": False}] + [
                {"name": n, "support": True, **({"enabled": False} if n in self.disabled else {})} for n in self.socketed
            ]
            return {"stats": {"skills": [{"index": 1, "is_main": True, "gems": gems}], "offense": {"main_socket_group": 1}}}
        if action == "eval_supports" and kw.get("measure_removals"):
            removals = [{"name": n, "gem_index": i + 2, "delta_combined_dps": d, "delta_mana_cost": 0.0} for i, (n, d) in enumerate(self.socketed.items())]
            return {"removals": removals, "baseline": {"combined_dps": 10000.0}}
        if action == "eval_supports":
            rows = [
                {"name": n, "applied": n not in self.not_applied, "delta_combined_dps": self.gains.get(n, 0.0), "delta_mana_cost": 0.0,
                 "mana_cost": 10.0}
                for n in kw["candidates"]
            ]
            return {"results": rows, "baseline": {"combined_dps": 10000.0}}
        if action == "unmapped_support_stats":
            if self.unmapped_fails:
                raise self.unmapped_fails("worker restarted")
            return {"lines": [{"name": n, "line": line} for n, line in self.unmapped]}
        if action == "audit_unparsed_mods":
            return {}
        raise AssertionError(f"unexpected call {action}")


_PERPETUAL = ("Perpetual Charge", "Supported Skills have 25% chance to not remove Charges but still count as consuming them")


def _swap_index(pob: _FakePoB) -> int:
    return next(kw for action, kw in pob.calls if action == "eval_supports" and kw.get("candidates"))["replace_index"]


def _evaluated(pob: _FakePoB) -> list[str]:
    return next(kw for action, kw in pob.calls if action == "eval_supports" and kw.get("candidates"))["candidates"]


def test_charge_enabler_is_kept_out_of_the_swap_for_a_charge_spender(conn: Any) -> None:
    # One support fewer in the link moves the figure by a few percent (here -0.4%), so Perpetual Charge measures as
    # the cheapest removal although what it does for Falling Thunder is not in the figure at all.
    pob = _FakePoB(
        "Falling Thunder",
        {"Perpetual Charge": -40.0, "Elemental Focus": -150.0, "Rapid Attacks II": -300.0, "Heft": -200.0, "Concoct II": -500.0},
        {"Ambrosia II": 900.0, "Ambrosia I": 700.0, "Brutality I": 120.0, "Elemental Armament II": 766.0},
        [_PERPETUAL, ("Ambrosia II", "Supported Skills consume 35% of your maximum Mana Flask charges"),
         ("Charged Shots II", "One in every 3 shots with Supported Skills is a Charged Shot")],
    )  # fmt: skip
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, top_n=50)
    assert _swap_index(pob) == 3  # the next cheapest, Elemental Focus: nothing PoB2 ignores protects it
    assert all(r["replaces"] == "Elemental Focus" for r in res["top_supports"])
    current = {r["name"]: r for r in res["current_supports"]}
    assert current["Perpetual Charge"]["not_measured_by_pob2"] == [_PERPETUAL[1]]
    assert "not_measured_by_pob2" not in current["Elemental Focus"]
    assert "Mana Flask" not in current["Concoct II"]["limited"] and "Life Flask" in current["Concoct II"]["limited"]
    text = " ".join(res["warnings"])
    assert "'Perpetual Charge' measures -40 combined_dps on removal, but PoB2 ignores" in text and "kept out of the swap" in text
    assert "The group already has 'Concoct II'" in text
    # Concoct II looks the most harmful to remove, but PoB2 counts a full flask on every use: the fair choice is open.
    assert "'Concoct II' may cost less to remove than PoB2's -500" in text and "fairer swap is unknown" in text
    assert "does nothing" not in text  # no tag-only dead claims

    top = [r["name"] for r in res["top_supports"]]
    assert "Ambrosia II" not in top and "Ambrosia I" not in top
    assert top[0] == "Elemental Armament II" and "Brutality I" in top
    limited = {r["name"]: r for r in res["usage_limited_supports"]}
    assert limited["Ambrosia II"]["kind"] == "flask" and limited["Ambrosia II"]["unlimited_objective_delta"] == 900.0
    assert "Mana Flask" in limited["Ambrosia II"]["condition"]
    # Conditional supports are not offered again as unmeasured supports.
    unmeasured = {r["name"] for r in res["unmeasured_supports"]}
    assert not unmeasured & {"Ambrosia II", "Charged Shots II"}
    assert {"Ambrosia II", "Charged Shots II"} <= set(_evaluated(pob))  # measured, then held back for their limit


def test_every_support_unmeasured_means_no_swap_is_recommended(conn: Any) -> None:
    pob = _FakePoB("Falling Thunder", {"Perpetual Charge": -300.0}, {"Brutality I": 900.0, "Heft": 400.0}, [_PERPETUAL])
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, support_sockets=1, top_n=50)
    assert _swap_index(pob) == 2  # still measured, so the player sees the numbers
    assert res["top_supports"] == []  # nothing downstream offers sacrificing it as an upgrade
    swaps = {r["name"]: r for r in res["swaps_not_recommended"]}
    assert swaps["Brutality I"]["replaces"] == "Perpetual Charge"
    assert swaps["Brutality I"]["loses_unmeasured_effect"] == [_PERPETUAL[1]]
    text = " ".join(res["warnings"])
    assert "no swap is recommended" in text and "No support changed" not in text


def test_inactive_or_irrelevant_unmapped_supports_are_swapped_before_a_measured_one(conn: Any) -> None:
    pob = _FakePoB(
        "Boneshatter",
        {"Brutality I": -400.0, "Cadence": 0.0, "Living Lightning II": 0.0, "Crater": 0.0, "Perpetual Charge": 0.0},
        {"Heft": 150.0},
        [("Living Lightning II", "Supported Skill Triggers Living Lightning on dealing Lightning Damage Hits"),
         ("Crater", "Supported Skills Trigger Crater on landing"),
         ("Cadence", "Supported Skills have 8% more Attack speed for each time they've been used Recently"),
         _PERPETUAL],  # Boneshatter generates charges but never spends them
        disabled=frozenset({"Cadence"}),
    )  # fmt: skip
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, top_n=50)
    assert _swap_index(pob) == 3  # the switched-off Cadence, never Brutality
    current = {r["name"]: r for r in res["current_supports"]}
    assert current["Cadence"]["inactive"] and not any("not_measured_by_pob2" in r for r in current.values())
    assert "kept out of the swap" not in " ".join(res["warnings"])
    # Perpetual Charge also measures 0, but Boneshatter never spends charges, so it is not protected either: the
    # disabled Cadence wins the tie only because it does nothing at all.
    assert [r["name"] for r in res["current_supports"]][0] == "Cadence"


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError])
def test_unmapped_failure_is_reported(conn: Any, error: type[Exception]) -> None:
    pob = _FakePoB("Falling Thunder", {"Perpetual Charge": 0.0, "Heft": -200.0}, {}, [], unmapped_fails=error)
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, support_sockets=2, top_n=5)
    assert any("could not list the support lines it ignores" in w for w in res["warnings"])
    assert _swap_index(pob) == 2 and res["unmeasured_supports"] == []


def test_unmeasured_supports_are_applied_and_matter_to_the_skill(conn: Any) -> None:
    pob = _FakePoB(
        "Falling Thunder", {}, {},
        [_PERPETUAL,  # Falling Thunder spends Power Charges: the kept charges matter
         ("Crater", "Supported Skills Trigger Crater on landing"),
         ("Ngamahu's Fire", "Supported Skills Trigger Ngamahu's Flame Pillar on Hit"),
         ("Heft", "25% chance to load a bolt into all Crossbow skills on dealing a Killing Blow with Supported Skill")],
        not_applied=frozenset({"Ngamahu's Fire"}),
    )  # fmt: skip
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, top_n=5)
    assert {"Perpetual Charge", "Crater", "Ngamahu's Fire", "Heft"} <= set(_evaluated(pob))
    # Ngamahu's Fire does not apply to the skill at all; a bolt line means nothing to a skill without ammunition.
    assert [r["name"] for r in res["unmeasured_supports"]] == ["Perpetual Charge", "Crater"]


def test_ignored_penalties_and_other_charge_types_are_not_enablers(conn: Any) -> None:
    traits = optimizer._skill_traits(conn, ["Rain of Arrows"])
    lines = {
        "Enduring Impact II": ["Gain an Endurance Charge on Heavy Stunning with Supported Skills"],
        "Frenzied Riposte": ["Supported Skills Consume Parried Debuff on Hit to grant a Frenzy Charge"],
        "Prototype Seventeen": ["Lose all Rage when you deal a Critical Hit with Supported Skills"],
        "Hyrri's Draw": ["Supported Skills have 20% less Projectile speed"],
        "Inner Rage": ["Supported Skills grant Rage equal to 100% of Darkness Consumed"],
        "Perpetual Charge": [_PERPETUAL[1]],
    }
    used = {"Empowering buffs"}
    assert optimizer._relevant_ignored([v[0] for v in lines.values()], traits, used) == [_PERPETUAL[1]]
    rows = optimizer._unmeasured_supports(
        _FakePoB("Rain of Arrows", {}, {}, []), "b", list(lines), lines={k.lower(): v for k, v in lines.items()},
        used=used, traits=traits,
    )
    assert [row["name"] for row in rows] == ["Perpetual Charge"]


def test_minion_pact_needs_a_minion_that_can_pay_for_each_use(conn: Any) -> None:
    gains = {"Minion Pact I": 3000.0, "Minion Pact II": 42000.0}
    pob = _FakePoB("Ice Shot", {}, gains, [])
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, top_n=50)
    limited = {r["name"]: r for r in res["usage_limited_supports"]}
    for name in gains:
        assert limited[name]["kind"] == "spends"
        assert "nearby minion" in limited[name]["condition"]
        assert all(r["name"] != name for k in ("top_supports", "unmeasured_supports") for r in res[k])


def test_one_in_n_bound_in_a_swap_scales_only_the_candidates_own_gain(conn: Any) -> None:
    # Removing Heft alone raises damage by 500. Charged Shots II measures +1,100 in its place, so it adds 600 itself,
    # a third of which is real: at most 500 + 200 = 700. Charged Shots I's +400 is all removal, so it is no gain.
    pob = _FakePoB("Lightning Arrow", {"Heft": 500.0}, {"Charged Shots II": 1100.0, "Charged Shots I": 400.0}, [])
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, support_sockets=1, top_n=50)
    limited = {r["name"]: r for r in res["usage_limited_supports"]}
    shots = limited["Charged Shots II"]
    assert (shots["replaces"], shots["gain_beyond_removal"], shots["unlimited_objective_delta"]) == ("Heft", 600.0, 1100.0)
    assert shots["at_most_objective_delta"] == pytest.approx(700.0)
    assert "Charged Shots I" not in limited


def test_upgrading_a_one_in_three_support_accounts_for_both_tiers(conn: Any) -> None:
    pob = _FakePoB("Lightning Arrow", {"Charged Shots I": -900.0}, {"Charged Shots II": 200.0}, [])
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, support_sockets=1)
    row = next(r for r in res["usage_limited_supports"] if r["name"] == "Charged Shots II")
    assert row["gain_beyond_removal"] == 1100.0
    assert row["at_most_objective_delta"] == pytest.approx(66.67)


def test_a_socketed_one_in_n_support_is_compared_by_its_share_of_uses(conn: Any) -> None:
    # PoB2 counts Charged Shots II's bonus on every shot (-900 to remove), but only one shot in 3 gets it: about -300,
    # cheaper than losing Brutality I (-400).
    pob = _FakePoB("Lightning Arrow", {"Charged Shots II": -900.0, "Brutality I": -400.0}, {"Heft": 350.0}, [])
    res = optimizer.optimize_supports(pob, conn, "b", group_index=1, support_sockets=2, top_n=50)
    assert _swap_index(pob) == 2
    current = {r["name"]: r for r in res["current_supports"]}
    assert current["Charged Shots II"]["removal_scaled_to_share_of_uses"] == pytest.approx(-300.0)
    assert "removal_scaled_to_share_of_uses" not in current["Brutality I"]
    heft = next(r for r in res["top_supports"] if r["name"] == "Heft")
    assert heft["replaces"] == "Charged Shots II" and heft["gain_beyond_removal"] == pytest.approx(1250.0)
    assert any("chosen by its share of uses" in w for w in res["warnings"])


def test_one_in_n_limit_needs_the_support_to_apply_and_bounds_only_damage(conn: Any) -> None:
    def limited(skill: str, objective: str = "combined_dps", not_applied: frozenset[str] = frozenset()) -> dict[str, Any]:
        pob = _FakePoB(skill, {}, {"Charged Shots II": 600.0}, [], not_applied=not_applied)
        res = optimizer.optimize_supports(pob, conn, "b", group_index=1, objective=objective, top_n=50)
        assert "Charged Shots II" not in {r["name"] for r in res["top_supports"]}
        return {r["name"]: r for r in res["usage_limited_supports"]}

    bow = limited("Lightning Arrow")["Charged Shots II"]
    assert bow["kind"] == "every" and bow["at_most_objective_delta"] == pytest.approx(200.0)
    # A damage-per-mana ratio is not scaled by the share of uses, so no bound is given for it.
    assert "at_most_objective_delta" not in limited("Lightning Arrow", "efficiency")["Charged Shots II"]
    # On a crossbow shot PoB2 does not apply it, so there is no limited gain to report.
    assert "Charged Shots II" not in limited("Galvanic Rounds", not_applied=frozenset({"Charged Shots II"}))


@pytest.mark.skipif(not POB_DATA, reason="PoB2 is not installed (vendor/pob2)")
@pytest.mark.parametrize("legacy", [False, True])
def test_unmeasured_crossbow_mana_is_never_called_free_or_sustained(legacy: bool) -> None:
    stats = _feel_stats(20000.0)
    stats["offense"].update(main_skill_name="Galvanic Rounds", mana_cost=0.0)
    if legacy:  # older saved stats: no skill name or mana cost in offense, the name only in the main group
        del stats["offense"]["main_skill_name"], stats["offense"]["mana_cost"]
        stats["skills"] = [{"index": 1, "is_main": True, "gems": [{"name": "Galvanic Rounds", "support": False}]}]
    audit = feel_audit.audit_build_feel(stats, "endgame")
    assert audit["dps"]["sustained_dps"] is None and "not measured" in audit["dps"]["sustained_summary"]
    assert audit["dps"]["graded_on"] != "sustained"
    gate = next(g for g in audit["gates"] if g["category"] == "Mana Sustain")
    assert gate["status"] == "WARN" and "Galvanic Rounds" in gate["message"]
    sustain = audit["scores"]["sustain"]
    assert sustain["score"] <= 6.8 and sustain["mana_cost_measured"] is False and "0 spent" not in sustain["note"]
    # A combat simulation fed that cost cannot confirm the mana either: no PASS next to the WARN, and no score credit.
    loop = feel_audit.audit_build_feel(stats, "endgame", combat_sim_result={
        "bottleneck_diagnosis": "Sustainable loop", "resources": {"mana_spent_per_sec": 0.0}})
    loops = [g for g in loop["gates"] if g["category"] == "Combat Loop"]
    assert [g["status"] for g in loops] == ["WARN"] and "does not measure" in loops[0]["message"]
    assert loop["scores"]["sustain"]["score"] <= 6.8
    # The weapon's own Crossbow Shot is genuinely free and a non-crossbow skill is measured: both keep the full reading.
    for skill in ("Crossbow Shot", "Plasma Blast"):
        other = _feel_stats(20000.0)
        other["offense"].update(main_skill_name=skill, mana_cost=20.0 if skill == "Plasma Blast" else 0.0)
        kept = feel_audit.audit_build_feel(other, "endgame", combat_sim_result={"bottleneck_diagnosis": "Sustainable loop"})
        assert kept["dps"]["sustained_dps"] is not None and "mana_cost_measured" not in kept["scores"]["sustain"]
        assert [g["status"] for g in kept["gates"] if g["category"] == "Combat Loop"] == ["PASS"]


@pytest.mark.skipif(not POB_DATA, reason="PoB2 is not installed (vendor/pob2)")
@pytest.mark.parametrize(("chosen", "unmeasured"), [(1, False), (2, True)])
def test_legacy_stats_read_the_groups_chosen_skill(chosen: int, unmeasured: bool) -> None:
    # Older saved stats: no skill name in offense. The group's chosen skill decides, not its first gem.
    stats = _feel_stats(20000.0)
    del stats["offense"]["main_skill_name"]
    stats["offense"]["mana_cost"] = 0.0
    stats["skills"] = [{"index": 1, "is_main": True, "main_active_skill": chosen, "gems": [
        {"name": "Crossbow Shot", "support": False}, {"name": "Galvanic Rounds", "support": False}]}]
    audit = feel_audit.audit_build_feel(stats, "endgame")
    assert any(g["category"] == "Mana Sustain" and "Galvanic Rounds" in g["message"] for g in audit["gates"]) is unmeasured
    assert (audit["dps"]["sustained_dps"] is None) is unmeasured


@pytest.mark.skipif(not GALVANIC_GUIDE.is_file(), reason="Optional local Galvanic Rounds guide is absent")
def test_galvanic_rounds_never_ranks_ambrosia_for_continuous_use(conn: Any) -> None:
    from poe2_mcp.pob_client import PoB2Client

    code = json.loads(GALVANIC_GUIDE.read_text(encoding="utf-8"))["spec"]["stages"][0]["pob_code"]
    pob = PoB2Client()
    try:
        pob.call("import_build", code_or_xml=code, build_id="galv")
        groups = pob.call("get_stats", build_id="galv")["stats"]["skills"]
        index = next(g["index"] for g in groups if g["gems"] and g["gems"][0]["name"] == "Galvanic Rounds")
        res = optimizer.optimize_supports(pob, conn, "galv", group_index=index, top_n=200, fill_slots=1)
    finally:
        pob.close()
    shown = {r["name"] for r in [*res["top_supports"], *(res["recommended_added_links"] or [])]}
    assert not shown & {"Ambrosia I", "Ambrosia II", "Concoct I", "Concoct II", "Charged Shots I", "Charged Shots II"}
    limited = {r["name"]: r for r in res["usage_limited_supports"]}
    assert limited["Ambrosia II"]["kind"] == "flask" and limited["Ambrosia II"]["unlimited_objective_delta"] > 0
    assert "Charged Shots II" not in limited  # it does not apply to a crossbow shot
    assert "Ngamahu's Fire" not in {r["name"] for r in res["unmeasured_supports"]}  # PoB2 does not apply it here
    assert not any("Siphoning" in r["why"] for r in res.get("left_out_because_they_work_against_the_skill") or [])


def _optimize_guide(conn: Any, guide: Path, skill: str) -> dict[str, Any]:
    from poe2_mcp.pob_client import PoB2Client

    stages = json.loads(guide.read_text(encoding="utf-8"))["spec"]["stages"]
    pob = PoB2Client()
    try:
        pob.call("import_build", code_or_xml=stages[-1]["pob_code"], build_id="bow")
        groups = pob.call("get_stats", build_id="bow")["stats"]["skills"]
        index = next(g["index"] for g in groups if g["gems"] and g["gems"][0]["name"] == skill)
        return optimizer.optimize_supports(pob, conn, "bow", group_index=index, top_n=300)
    finally:
        pob.close()


@pytest.mark.skipif(not BOW_GUIDE.is_file(), reason="Optional local Lightning Arrow guide is absent")
def test_charged_shots_on_a_bow_is_limited_to_one_use_in_three(conn: Any) -> None:
    res = _optimize_guide(conn, BOW_GUIDE, "Lightning Arrow")
    assert not {r["name"] for r in res["top_supports"]} & {"Charged Shots I", "Charged Shots II"}
    shots = {r["name"]: r for r in res["usage_limited_supports"]}["Charged Shots II"]
    assert shots["kind"] == "every" and shots["unlimited_objective_delta"] > 0
    own = shots.get("gain_beyond_removal", shots["unlimited_objective_delta"])  # the removal part is not bounded
    assert shots["at_most_objective_delta"] == pytest.approx(shots["unlimited_objective_delta"] - own + own / 3, abs=0.02)


@pytest.mark.skipif(not RAIN_GUIDE.is_file(), reason="Optional local Rain of Arrows guide is absent")
def test_rain_of_arrows_keeps_its_measured_elemental_supports(conn: Any) -> None:
    res = _optimize_guide(conn, RAIN_GUIDE, "Rain of Arrows")
    top = {r["name"]: r for r in res["top_supports"]}
    assert top["Elemental Focus"]["delta_combined_dps"] > 0  # a lightning bow: no elemental tag, real elemental damage
    assert not any("does nothing" in w for w in res["warnings"])
    # Only supports PoB2 applies to Rain of Arrows are offered as doing something it does not count.
    assert "Ngamahu's Fire" not in {r["name"] for r in res["unmeasured_supports"]}
