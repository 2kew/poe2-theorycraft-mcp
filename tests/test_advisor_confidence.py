"""Damage confidence: an estimate from the game's rules is never shown, graded or reviewed as measured damage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poe2_mcp import build_review, rotation_validation as rv, web_guide
from poe2_mcp.guide_preflight import check_damage_gaps, damage_range, gap_range, measured_dps, profile_confidence
from poe2_mcp.guide_schema import BuildGuideSpec, ProgressionStageSpec

ROOT = Path(__file__).resolve().parents[1]
BONESTORM = ROOT / "guides" / "battle-neon-pro-spectral-bonestorm-infiltrator.guide.json"

ESTIMATE = {
    "skill": "Bonestorm -> Shadow Assault", "variant": "load and extract cycle", "enemy": "Pinnacle boss",
    "assumptions": ["60% of the explosion hits the boss"], "dps": 1_299_408,
    "method": "Game-rules arithmetic estimate (not modeled by PoB2, not tested live)",
}
MEASURED = {"skill": "Bonestorm", "variant": "Projectile", "enemy": "Pinnacle boss", "assumptions": ["Despair on"],
            "dps": 612_999, "method": "Path of Building 2 combined DPS"}


def _stage(**kw) -> ProgressionStageSpec:
    base = dict(
        stage_id="s2", label="Pinnacle", level_range="95", stage_type="pinnacle",
        live_stats={"offense": {"main_skill_name": "Bonestorm", "combined_dps": 612_999.4},
                    "defense": {"phys_max_hit": 7546, "chaos_max_hit": 23156, "fire_max_hit": 26777}},
        damage_profiles={"ordinary": {**MEASURED, "dps": 599_102}, "buffed": MEASURED, "rotation": ESTIMATE},
    )
    base.update(kw)
    return ProgressionStageSpec(**base)


def _spec(stage: ProgressionStageSpec | None = None, **kw) -> BuildGuideSpec:
    return BuildGuideSpec(slug="t", title="Test", base_class="Shadow", ascendancy="Infiltrator",
                          stages=[stage or _stage()], **kw)


def _codes(spec: BuildGuideSpec) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for f in rv.validate_rotations(spec):
        out.setdefault(f["code"], []).append(f)
    return out


# --- what a figure is ---------------------------------------------------------------------------------

LIVE_1000 = {"offense": {"main_skill_name": "X", "combined_dps": 1000.0}}


@pytest.mark.parametrize("method, expected, unmatched", [
    ("Game-rules arithmetic estimate (not modeled by PoB2, not tested live)", "estimate", "estimate"),
    ("Path of Building 2 combined DPS (100% sustained)", "measured", "unverified"),
    ("simulate_combat_loop over 60 s", "measured", "unverified"),
    ("Theoretical upper bound from the gem text", "estimate", "estimate"),
    ("PoB2 plus a hand calculation for Impale", "estimate", "estimate"),
    ("", "unknown", "unknown"),
])
def test_profile_confidence_reads_the_method(method, expected, unmatched):
    # A tool's name only makes the number measured when it is one of the stage's PoB2 numbers.
    assert profile_confidence({"dps": 1000.0, "method": method}, LIVE_1000) == expected
    assert profile_confidence({"dps": 1000.0, "method": method}) == unmatched


def test_recorded_needs_a_recording_and_no_profile_without_a_number_is_measured():
    recorded = {"dps": 50_000.0, "total_damage": 1_500_000.0, "recorded_seconds": 30.0,
                "measurement_source": "in_game", "method": "Recorded on a training dummy"}
    assert profile_confidence(recorded) == "recorded"
    assert profile_confidence({**recorded, "recorded_seconds": None}) == "unverified"  # the word alone is no recording
    assert profile_confidence({"dps": None, "method": "Path of Building 2"}) == "unknown"


def test_measured_dps_ignores_estimates():
    assert measured_dps(_stage()) == pytest.approx(612_999.4)
    assert measured_dps(_stage(live_stats={}, damage_profiles={"rotation": ESTIMATE})) is None


# --- a mechanic that can add nothing ----------------------------------------------------------------

def test_gap_range_allows_a_zero_floor_but_figures_do_not():
    assert gap_range([0, 387_348]) == (0.0, 387_348.0)
    assert gap_range(1000) == (1000.0, 1000.0)
    for bad in ([0, 0], [-1, 10], [5, 1], [0, float("nan")], [True, 4], "10"):
        assert gap_range(bad) is None
    assert damage_range([0, 387_348]) is None  # a damage figure itself still needs a positive number


def test_zero_low_gap_estimate_is_accepted_and_rendered():
    gap = {"mechanic": "Impale", "effect": "Shadow Assault extracts stored Impales as Chaos explosions.",
           "handled": "Estimated from the game's rules; nothing if the explosion misses the boss.",
           "counted_in": "rotation", "adds": [0, 387_348]}
    st = _stage(damage_gaps=[gap], live_stats={"offense": {"combined_dps": 612_999.4}})
    assert not [f for f in check_damage_gaps(st, "stages[0]") if f["code"] in ("damage_gap_incomplete", "damage_gap_too_big")]
    assert web_guide._md_gap_status(gap, st.damage_profiles) == "About 0 to 387,348 of the rotation figure."
    too_big = {**gap, "adds": [0, 2_000_000]}
    assert [f["code"] for f in check_damage_gaps(_stage(damage_gaps=[too_big]), "s")].count("damage_gap_too_big") == 1


# --- in-game wording -------------------------------------------------------------------------------

@pytest.mark.parametrize("text, claims", [
    ("Unverified in-game; game-rules estimate", False),
    ("Untested in game", False),
    ("Estimate. Not tested in game", False),
    ("Nobody has measured this in-game", False),
    ("Recorded in-game over 30 s on a pinnacle boss", True),
    ("Measured in game, unverified by PoB2", True),
])
def test_in_game_claims_are_read_with_their_denials(text, claims):
    assert rv._claims_in_game(text) is claims


def test_unverified_in_game_method_raises_no_claim_warning():
    profile = {**ESTIMATE, "method": "Game-rules estimate, unverified in-game"}
    spec = _spec(_stage(damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": profile}))
    assert "profile_in_game_claim" not in _codes(spec)
    claimed = {**ESTIMATE, "method": "Tested in-game against the Arbiter"}
    spec = _spec(_stage(damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": claimed}))
    assert "profile_in_game_claim" in _codes(spec)


# --- buttons -------------------------------------------------------------------------------------

def _skills():
    return [{"label": name, "gems": [name]} for name in ("Bonestorm", "Shadow Assault", "Despair", "Blink", "Shroud")]


def test_prose_naming_other_skills_does_not_add_buttons():
    htp = {"bossing": [
        {"skill": "Despair", "detail": "Drop it under the boss."},
        {"skill": "Bonestorm", "detail": "Channel to 20 spikes. Use Blink if the boss slams, then Shroud."},
        {"skill": "Shadow Assault", "detail": "Rip the Impales; Blink away after."},
    ]}
    stage = _stage(skills=_skills(), feel_audit={"scores": {"button_comfort": {"note": "3 buttons to press"}}})
    codes = _codes(_spec(stage, how_to_play=htp))
    assert "comfort_button_mismatch" not in codes
    # Plain-text steps have no skill field, so their prose is all there is.
    text = {"bossing": ["Despair, then Bonestorm, then Shadow Assault, then Blink"]}
    assert "comfort_button_mismatch" in _codes(_spec(_stage(skills=_skills(), feel_audit=stage.feel_audit), how_to_play=text))


# --- prose that outruns the measurement ----------------------------------------------------------------

HEADLINE = ("Stage 2 scales for 613k PoB2 baseline / ~1.30M off-Leyline Pinnacle DPS with 100% mana sustain "
            "and ~9.9k effective Phys Max Hit.")


def test_unmeasured_headline_and_defense_claims_are_flagged():
    codes = _codes(_spec(overview=HEADLINE))
    damage, = codes["unmeasured_headline_damage"]
    assert damage["path"] == "overview" and "1,300,000" in damage["message"] and "612,999" in damage["message"]
    defense, = codes["unmeasured_defense_claim"]
    assert "9,900" in defense["message"] and "7,546" in defense["message"]
    bracket = _codes(_spec(_stage(summary="7,546 PoB2 Phys Max Hit (~9.9k with Ward + Shade), 100% mana sustain")))
    assert "unmeasured_defense_claim" in bracket


def test_hedged_or_measured_numbers_and_metres_are_not_flagged():
    hedged = ("Stage 2 measures 613k PoB2 DPS. Its game-rules estimate is ~1.30M Pinnacle DPS, not tested in game; "
              "standing on a Leyline pushes that to ~1.68M.")
    assert "unmeasured_headline_damage" not in _codes(_spec(overview=hedged))
    assert "unmeasured_headline_damage" not in _codes(_spec(overview="613k Pinnacle DPS measured by PoB2, 7,500 Phys Max Hit."))
    metres = "Each stack deals 60% stored as a Chaos AoE explosion (1.5m) that inflicts Neurotoxin for extra damage."
    assert "unmeasured_headline_damage" not in _codes(_spec(mechanic_proof=[metres]))


RECORDED = {"skill": "Shadow Assault", "variant": "v", "enemy": "Pinnacle boss", "assumptions": ["none"],
            "dps": 400_000.0, "total_damage": 12_000_000.0, "recorded_seconds": 30.0,
            "measurement_source": "in_game", "method": "Recorded against the Arbiter"}


def _mechanic_paths(spec) -> set[str]:
    return {f["path"] for f in _codes(spec).get("unmeasured_mechanic_claim", [])}


def test_counts_charges_and_triggers_need_a_related_recording():
    gaps = [{"mechanic": "Neurotoxin", "effect": "Immobilises the boss.", "handled": "Not in any figure.", "counted_in": "none"}]
    htp = {"bossing": [{"skill": "Shadow Assault", "detail": "Rip 4-5+ Spectral Impales per hit, triggering Neurotoxin at 50% buildup."}]}
    proof = ["Perpetual Charge keeps most Power Charges, so every cast is charged."]
    spec = _spec(_stage(damage_gaps=gaps, skills=_skills()), how_to_play=htp, mechanic_proof=proof)
    assert _mechanic_paths(spec) == {"how_to_play.bossing[0]", "mechanic_proof[0]"}
    # A recording of Shadow Assault backs the step about Shadow Assault, not the unrelated charge claim.
    spec = _spec(_stage(damage_gaps=gaps, skills=_skills(), damage_profiles={"ordinary": MEASURED, "rotation": RECORDED}),
                 how_to_play=htp, mechanic_proof=proof)
    assert _mechanic_paths(spec) == {"mechanic_proof[0]"}
    charged = {**RECORDED, "assumptions": ["Power Charges counted before and after each cast"]}
    spec = _spec(_stage(damage_gaps=gaps, skills=_skills(), damage_profiles={"ordinary": MEASURED, "rotation": charged}),
                 how_to_play=htp, mechanic_proof=proof)
    assert _mechanic_paths(spec) == set()
    # A recording of another skill backs neither, and an all-measured guide does not excuse the counts.
    other = {**RECORDED, "skill": "Despair"}
    spec = _spec(_stage(damage_gaps=gaps, skills=_skills(), damage_profiles={"ordinary": MEASURED, "rotation": other}),
                 how_to_play=htp, mechanic_proof=proof)
    assert _mechanic_paths(spec) == {"how_to_play.bossing[0]", "mechanic_proof[0]"}
    measured = _stage(damage_gaps=gaps, skills=_skills(), damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": MEASURED})
    assert _mechanic_paths(_spec(measured, how_to_play=htp, mechanic_proof=proof)) == {"how_to_play.bossing[0]", "mechanic_proof[0]"}


@pytest.mark.parametrize("text", [
    "Flask charges are kept between packs.", "Keeps your charm charges topped up.", "Energy shield recharge is never lost.",
    "Keeps its charges for the next pack.", "Gains 3 flask charges per kill.",
])
def test_flask_charm_and_generic_charges_are_not_charge_claims(text):
    assert not _mechanic_paths(_spec(overview=text, mechanic_proof=[text]))


def test_charge_supports_ignore_flask_and_charm_charges():
    from contextlib import closing
    from poe2_mcp import db
    with closing(db.connect_db()) as conn:
        for name in ("Ambrosia II", "Bounty", "Concoct I", "Gorge", "Elemental Discharge", "Efficiency II"):
            assert build_review._charge_text(conn, name) is None, name
        for name in ("Perpetual Charge", "Heightened Charges", "Ferocity"):
            assert build_review._charge_text(conn, name), name
    assert build_review._charge_text(None, "Flask Recharge") is None
    assert build_review._charge_text(None, "Heightened Charges") == "Heightened Charges"


def _price_codes(stage=None, **kw) -> set[str]:
    return {c for c in _codes(_spec(stage, **kw)) if c in ("unpriced_budget_claim", "price_claim_mismatch")}


def test_price_words_need_comparable_priced_purchases():
    overview = "Achievable endgame rares for about 40 divines."
    assert _price_codes(overview=overview) == {"unpriced_budget_claim"}
    # Priced in another currency, or not priced at all: nothing backs the divine price. No exchange rate is assumed.
    exalted = _stage(purchases=[{"item": "Offering Wand", "cost_exalted": 300}])
    found, = _codes(_spec(exalted, overview=overview))["unpriced_budget_claim"]
    assert "exalted orbs; no exchange rate" in found["message"]
    assert _price_codes(_stage(purchases=[{"item": "Offering Wand"}]), overview=overview) == {"unpriced_budget_claim"}
    divine = _stage(purchases=[{"item": "Offering Wand", "cost_divines": 30}, {"item": "Solar Amulet", "cost_divines": 8}])
    assert _price_codes(divine, overview=overview) == set()
    # 300 against 5: priced, but the totals disagree.
    cheap = _stage(purchases=[{"item": "Offering Wand", "cost_exalted": 5}])
    found, = _codes(_spec(cheap, overview="The wand costs about 300 exalted."))["price_claim_mismatch"]
    assert "add up to 5" in found["message"]
    assert _price_codes(cheap, overview="The wand costs about 5 exalted.") == set()
    assert _price_codes(_stage(purchases=[{"item": "Wand", "cost_exalted": 300}]), overview="Under 5 ex total budget.") == {"price_claim_mismatch"}


def test_a_budget_limit_backs_a_stated_budget_but_not_a_cost():
    limits = {"total_divines": 20}
    assert _price_codes(overview="Built on roughly a 20-Divine total budget.", player_limits=limits) == set()
    assert _price_codes(overview="Fits within your full ~20-Divine budget.", player_limits=limits) == set()
    assert _price_codes(overview="Built on roughly a 20-Divine total budget.") == {"unpriced_budget_claim"}
    assert _price_codes(overview="Built on a 40-Divine budget.", player_limits=limits) == {"price_claim_mismatch"}
    # The player's limit says what may be spent, not what the gear costs.
    assert _price_codes(overview="The gear costs about 20 divines.", player_limits=limits) == {"unpriced_budget_claim"}
    assert _price_codes(overview="Built for about 40 exalted.", player_limits={"total_exalted": 40}) == set()
    assert _price_codes(overview="Built for about 40 exalted.", player_limits={"total_divines": 40}) == {"unpriced_budget_claim"}
    # A range is checked against the stage's own priced purchases, in the same currency.
    stage = _stage(summary="Runs on ~8-10 Divines invested.", purchases=[{"item": "Wand", "cost_divines": 9}])
    assert _price_codes(stage) == set()
    stage = _stage(summary="Runs on ~1-2 Divines of budget rare gear.", purchases=[{"item": "Wand", "cost_divines": 9}])
    assert _price_codes(stage) == {"price_claim_mismatch"}
    unpriced = _stage(summary="Achievable endgame setup on realistic rares.", purchases=[{"item": "Wand"}])
    assert _price_codes(unpriced) == {"unpriced_budget_claim"}


def test_cost_words_only_count_on_endgame_stages_and_budgets_count_as_prices():
    assert "unpriced_budget_claim" in _codes(_spec(_stage(summary="Achievable endgame setup on realistic rares.")))
    leveling = _stage(stage_type="campaign_late", summary="Cheap vendor gear carries you to Act 3.")
    assert "unpriced_budget_claim" not in _codes(_spec(leveling, overview="A cheap starter for new players."))
    assert "unpriced_budget_claim" not in _codes(_spec(_stage(summary="25606 chaos max hit with capped resistances.")))
    limited = _spec(overview="Built for about 40 exalted.", player_limits={"total_exalted": 40})
    assert "unpriced_budget_claim" not in _codes(limited)
    assert "unpriced_budget_claim" not in _codes(_spec(overview="Assumed budget: about 5 Divine Orbs."))


def _two_stages(**kw) -> BuildGuideSpec:
    maps = _stage(stage_id="s1", label="Maps", stage_type="early_maps", damage_profiles={"ordinary": {**MEASURED, "dps": 845_757}},
                  live_stats={"offense": {"main_skill_name": "Bonestorm", "combined_dps": 845_757.0}, "defense": {}})
    return BuildGuideSpec(slug="t", title="Test", base_class="Shadow", ascendancy="Infiltrator", stages=[maps, _stage()], **kw)


def test_hit_sizes_and_numbers_credited_to_pob2_are_not_damage_rates():
    for text in ("152,809 buffed Pinnacle DPS (282k per railgun hit)", "delivering 955k Plasma Blast hits and 600k DPS",
                 "456,083 average Comet hit damage"):
        assert "unmeasured_headline_damage" not in _codes(_spec(overview=text)), text
    assert "unmeasured_headline_damage" not in _codes(_two_stages(overview="PoB2 models 845,757 mapping and 604,592 pinnacle DPS"))


@pytest.mark.parametrize("text", [
    "~1.3M Pinnacle DPS from Impale, ignored by PoB2", "PoB2 shows 2.5M DPS on the boss", "1.3M damage per second on bosses",
    "1.3M burst DPS during the window",
    "1.3M Pinnacle DPS per rotation.", "Reaches 5M DPS average over the fight.", "2.5M DPS on crit.",
    "With an estimated 20 divines of gear this deals 5M DPS.",
])
def test_pob2_mentions_and_rate_wordings_do_not_hide_unmeasured_damage(text):
    assert "unmeasured_headline_damage" in _codes(_spec(overview=text)), text


def test_headline_damage_is_checked_per_stage_and_without_any_measurement():
    # 700k is below the maps stage's 845,757 but above what the pinnacle stage measured.
    spec = _two_stages(overview="Up to 700k DPS.")
    spec.stages[1].summary = "Reaches 700k Pinnacle DPS."
    found = {f["path"] for f in _codes(spec).get("unmeasured_headline_damage", [])}
    assert found == {"stages[1].summary"}
    bare = _stage(live_stats={}, damage_profiles={"rotation": ESTIMATE}, summary="Deals 400k boss DPS.")
    found, = _codes(_spec(bare))["unmeasured_headline_damage"]
    assert "no tool measured damage for this stage" in found["message"]
    assert "No tool measured" in web_guide.player_note(found)


@pytest.mark.parametrize("text", [
    "Phys max hit of ~9.9k with Ward.", "Survives with a 9.9k max physical hit.", "Phys max hit: 9,900 after Ward.",
])
def test_alternate_max_hit_wordings_and_cons_are_checked(text):
    assert "unmeasured_defense_claim" in _codes(_spec(cons=[text])), text
    assert "unmeasured_defense_claim" not in _codes(_spec(cons=["Phys max hit of 7,546 in PoB2."]))


def test_verified_guide_gets_none_of_the_new_findings():
    recorded = {**RECORDED, "skill": "Bonestorm", "assumptions": ["5 Impales per hit counted on the dummy"]}
    stage = _stage(damage_profiles={"ordinary": {**MEASURED, "dps": 599_102}, "buffed": MEASURED, "rotation": recorded},
                   summary="613k Pinnacle DPS in Path of Building, 7,546 Phys Max Hit.")
    new = {"unmeasured_headline_damage", "unmeasured_defense_claim", "unmeasured_mechanic_claim", "unmeasured_mana_claim"}
    assert not new & set(_codes(_spec(stage, overview="Bonestorm deals 599k DPS and rips 5 Impales per hit.")))


# --- scorecard ---------------------------------------------------------------------------------------

AUDIT = {
    "dps": {"label": "DPS over the whole rotation", "value": 1_299_408.0, "enemy": "Pinnacle", "input_basis": "rotation",
            "raw_dps": 612_999.4, "graded_value": 612_999.4, "graded_on": "sustained"},
    "scores": {"bossing": {"score": 9.4, "note": "1,299,408 DPS over the whole rotation against a pinnacle boss; "
                                                 "graded on about 612,999 sustained over a long fight"}},
}


def test_capped_grade_names_the_measured_figure_and_the_estimate():
    out = web_guide.confident_audit(AUDIT, _stage())
    note = out["scores"]["bossing"]["note"]
    assert note.startswith("Graded on 612,999 DPS measured by PoB2 against a pinnacle boss")
    assert "1,299,408 DPS rotation figure is an estimate" in note and "sustained over a long fight" not in note
    assert out["dps"]["confidence"] == "estimate" and out["dps"]["graded_basis"] == "measured"
    assert out["dps"]["label"] == "Estimated rotation DPS (not measured)"
    assert out["scores"]["bossing"]["score"] == 9.4  # the grade itself is unchanged
    assert web_guide.confident_audit(out, _stage()) == out
    assert AUDIT["scores"]["bossing"]["note"].startswith("1,299,408")  # the input is not edited


def test_resource_limited_and_estimate_graded_notes():
    limited = {**AUDIT, "dps": {**AUDIT["dps"], "graded_value": 300_000.0}}
    assert "limited by resources" in web_guide.confident_audit(limited, _stage())["scores"]["bossing"]["note"]
    low = {**ESTIMATE, "dps": 200_000}
    under = {**AUDIT, "dps": {**AUDIT["dps"], "value": 200_000.0, "graded_value": 200_000.0}}
    out = web_guide.confident_audit(under, _stage(damage_profiles={"rotation": low}))
    assert out["dps"]["graded_basis"] == "estimate" and "It is not measured" in out["scores"]["bossing"]["note"]


def test_measured_rotation_keeps_its_note():
    stage = _stage(damage_profiles={"rotation": {**MEASURED, "method": "simulate_combat_loop"}})
    out = web_guide.confident_audit(AUDIT, stage)
    assert out["scores"] == AUDIT["scores"] and out["dps"]["confidence"] == "measured"
    plain = {"dps": {"input_basis": "raw", "value": 5.0}, "scores": {}}
    assert web_guide.confident_audit(plain, stage) is plain


def test_estimate_is_never_graded_above_the_measurement():
    live = {"offense": {"combined_dps": 612_999.4}}
    assert web_guide.graded_rotation(ESTIMATE, live) == (612_999.4, "estimated rotation DPS (not measured)")
    assert web_guide.graded_rotation({**ESTIMATE, "dps": 100.0}, live)[0] == 100.0
    assert web_guide.graded_rotation({**MEASURED, "dps": 612_999.4}, live) == (612_999.4, "DPS over the whole rotation")
    # "Path of Building 2" on a number PoB2 never reported for the stage is not a measurement.
    assert web_guide.graded_rotation({**MEASURED, "dps": 700_000}, live) == (612_999.4, "rotation DPS (not verified against PoB2)")


# --- pages --------------------------------------------------------------------------------------------

def test_markdown_labels_estimates_and_leads_with_the_measurement():
    stage = _stage(feel_audit=AUDIT)
    md = web_guide.render_guide_markdown(_spec(stage, overview=HEADLINE, scorecard=AUDIT), "CODE")
    assert "**Rotation (estimate, not measured):** `1,299,408.0` DPS" in md
    assert "**Buffed:** `612,999.0` DPS" in md
    assert "> **Damage confidence:** Pinnacle: PoB2 measured 612,999 DPS. The 1,299,408 DPS rotation figure is an estimate" in md
    assert "Its scorecard grades the measured figure." in md
    assert "Graded on 612,999 DPS measured by PoB2" in md and "graded on about 612,999 sustained" not in md


def test_html_payload_carries_confidence():
    stage = _stage(feel_audit=AUDIT)
    ui = web_guide._compact_stage_for_ui(stage)
    assert ui["damage_profiles"]["rotation"]["confidence"] == "estimate"
    assert ui["damage_profiles"]["buffed"]["confidence"] == "measured"
    assert ui["feel_audit"]["scores"]["bossing"]["note"].startswith("Graded on 612,999")
    assert stage.damage_profiles["rotation"].get("confidence") is None  # the spec itself is unchanged
    template = web_guide._HTML_TEMPLATE
    assert "CONFIDENCE_TAGS[p.confidence]" in template and "function gapRange" in template


def test_player_notes_for_the_new_findings():
    for f in rv.validate_rotations(_spec(overview=HEADLINE)):
        if f["code"].startswith("unmeasured_"):
            note = web_guide.player_note(f)
            assert note and ("estimate" in note.lower() or "Path of Building measured" in note)


@pytest.mark.skipif(not BONESTORM.exists(), reason="the published Bonestorm guide is not in this checkout")
def test_published_bonestorm_guide_renders_with_honest_labels():
    spec = BuildGuideSpec.model_validate(json.loads(BONESTORM.read_text(encoding="utf-8"))["spec"])
    md = web_guide.render_guide_markdown(spec, "CODE")
    bossing = next(line for line in md.splitlines() if line.startswith("- **Bossing:**"))
    assert "Graded on 612,999 DPS measured by PoB2" in bossing and "estimate" in bossing
    assert "DPS over the whole rotation" not in bossing
    assert md.count("**Rotation (estimate, not measured):**") == 2
    assert "Damage confidence:" in md
    codes = {f["code"] for f in rv.validate_rotations(spec)}
    assert {"unmeasured_headline_damage", "unmeasured_defense_claim", "unmeasured_mechanic_claim"} <= codes
    assert "comfort_button_mismatch" not in codes and "profile_in_game_claim" not in codes


# --- review --------------------------------------------------------------------------------------------

def _stats(*supports: str) -> dict:
    gems = [{"name": "Falling Thunder", "support": False}] + [{"name": s, "support": True} for s in supports]
    return {"offense": {"main_skill_name": "Falling Thunder"}, "skills": [{"is_main": True, "gems": gems}]}


def test_review_flags_a_dropped_charge_support():
    before = _stats("Ricochet II", "Perpetual Charge", "Heightened Charges")
    after = _stats("Ricochet II", "Efficiency II", "Heightened Charges")
    found, = build_review.removed_supports(after, before)
    assert found["code"] == "review_removed_charge_support" and "Perpetual Charge" in found["message"]
    assert not build_review.removed_supports(_stats("Efficiency II", "Perpetual Charge", "Heightened Charges"), before)
    from contextlib import closing
    from poe2_mcp import db
    with closing(db.connect_db()) as conn:
        found, = build_review.removed_supports(after, before, conn=conn)
        assert "chance not to remove each Charge" in found["message"]


def test_review_flags_a_suggested_swap_that_drops_charges():
    supports = {"superior": True, "best_swap": {"remove": "Perpetual Charge", "add": "Efficiency II"},
                "sustainable_swap": {"remove": "Ricochet II", "add": "Efficiency II"}}
    problems = build_review._charge_swap_problems(supports, "Falling Thunder")
    assert len(problems) == 1 and "Perpetual Charge" in problems[0][0]
    assert not build_review._charge_swap_problems({**supports, "superior": False, "sustainable_swap": None}, "Falling Thunder")


# --- method and live damage together ------------------------------------------------------------------

LIVE = {"offense": {"main_skill_name": "Plasma Blast", "combined_dps": 31_126.0, "total_dps": 31_126.0, "full_dps": 90_000.0}}
ARITHMETIC = "Averaged 12s rotation from PoB2 average_hit (56,453.9 x 5 / 12s) validated by estimate_rotation_cost"


def test_pob2_hit_arithmetic_is_an_estimate_even_below_the_measurement():
    assert profile_confidence({"dps": 23_886.2, "method": ARITHMETIC}, LIVE) == "estimate"
    assert profile_confidence({"dps": 107_912.0, "method": "Time-weighted PoB2 combined_dps over 10s (0.82 x 131,600)"},
                              {"offense": {"combined_dps": 131_600.0}}) == "estimate"
    assert profile_confidence({"dps": 52_000.0, "method": ARITHMETIC}, LIVE) == "estimate"
    assert profile_confidence({"dps": 23_886.2, "method": ARITHMETIC}) == "estimate"  # nothing to bound it by
    assert profile_confidence({"dps": 80_000.0, "method": "PoB2 hit damage x 4 stacks per cast"}, LIVE) == "estimate"
    # Full DPS adds other skills, so it is not the ceiling.
    assert profile_confidence({"dps": 85_000.0, "method": "PoB2 average hit times casts per second"}, LIVE) == "estimate"


def test_tool_names_and_qualifiers_do_not_turn_a_measurement_into_an_estimate():
    assert profile_confidence({"dps": 31_126.0, "method": "PoB2 combined_dps, mana checked with estimate_rotation_cost"}, LIVE) == "measured"
    assert profile_confidence({"dps": 31_126.0, "method": "PoB2 combined DPS; Impale and Leylines are not modeled"}, LIVE) == "measured"
    assert profile_confidence({"dps": 60_000.0, "method": "PoB2 combined DPS; Impale and Leylines are not modeled"}, LIVE) == "estimate"
    assert profile_confidence({"dps": 31_126.0, "method": "Game-rules estimate"}, LIVE) == "estimate"


def test_measured_dps_and_the_grade_cap_use_the_main_skill_metric():
    dot = {"offense": {"total_dot_dps": 40_000.0, "full_dps": 400_000.0}}
    assert measured_dps(_stage(live_stats=dot, damage_profiles={"rotation": ESTIMATE})) == 40_000.0
    assert measured_dps(_stage(live_stats={"offense": {"full_dps": 400_000.0}}, damage_profiles={})) is None
    assert web_guide.graded_rotation(ESTIMATE, dot) == (40_000.0, "estimated rotation DPS (not measured)")
    unknown = {**ESTIMATE, "method": "From the forum"}
    assert web_guide.graded_rotation(unknown, dot) == (40_000.0, "rotation DPS (basis not stated)")


def test_unknown_rotation_is_labeled_as_unknown_not_as_an_estimate():
    stage = _stage(damage_profiles={"rotation": {**ESTIMATE, "method": "From the forum"}})
    out = web_guide.confident_audit(AUDIT, stage)
    assert out["dps"]["label"] == "Rotation DPS (basis not stated)" and out["dps"]["confidence"] == "unknown"
    note = out["scores"]["bossing"]["note"]
    assert "does not say how it was obtained" in note and "estimate" not in note
    md = web_guide._damage_markdown(stage)
    assert any("**Rotation (basis not stated):**" in line for line in md)


def test_resource_limit_is_named_only_with_evidence_and_ramp_time_is_kept():
    below = {**AUDIT, "dps": {**AUDIT["dps"], "graded_value": 300_000.0, "graded_on": "guide"}}
    note = web_guide.confident_audit(below, _stage())["scores"]["bossing"]["note"]
    assert "limited by" not in note and "does not record why" in note
    mana = {**AUDIT, "dps": {**AUDIT["dps"], "graded_value": 300_000.0,
                             "sustained_summary": "Over a long fight the skill is up about 49% of the time, limited by mana"}}
    assert "limited by mana over a long fight" in web_guide.confident_audit(mana, _stage())["scores"]["bossing"]["note"]
    ramp = {**AUDIT, "scores": {"bossing": {"score": 9.4, "note": "1,299,408 DPS over the whole rotation, reached after 7.7s"}}}
    assert web_guide.confident_audit(ramp, _stage())["scores"]["bossing"]["note"].endswith("Full damage is reached after 7.7s.")


def test_guide_scorecard_is_matched_to_the_stage_it_came_from():
    early = _stage(stage_id="s1", label="Maps", stage_type="endgame",
                   damage_profiles={"rotation": {**ESTIMATE, "dps": 468_269}},
                   feel_audit={"stage_type": "endgame", "dps": {"value": 468_269.0, "raw_dps": 204_568.0, "skill": "Bonestorm"}})
    late = _stage(feel_audit={"stage_type": "pinnacle", "dps": {"value": 1_299_408.0, "raw_dps": 612_999.4, "skill": "Bonestorm"}})
    spec = BuildGuideSpec(slug="t", title="T", base_class="Shadow", ascendancy="Infiltrator", stages=[early, late])
    copy = {"stage_type": "endgame", "dps": {"value": 468_269.0, "raw_dps": 204_568.0, "skill": "Bonestorm", "label": "old"}}
    assert web_guide._audit_stage(spec, copy) is spec.stages[0]
    assert web_guide._audit_stage(spec, {"stage_type": "x", "dps": {"value": 468_269.0}}) is spec.stages[0]
    assert web_guide._audit_stage(spec, {"stage_type": "pinnacle", "dps": {}}) is spec.stages[1]
    assert web_guide._audit_stage(spec, {"dps": {}}) is spec.stages[1]


# --- a saved 0 mana success ------------------------------------------------------------------------------

CROSSBOW_LIVE = {"character": {"level": 95}, "offense": {"main_skill_name": "Plasma Blast", "mana_cost": 0, "combined_dps": 237_084.2,
                                                          "total_dps": 237_084.2, "speed": 0.52},
                 "defense": {"spirit_unreserved": 0, "mana_regen": 133.3, "phys_max_hit": 7730}}
SAVED = {
    "grade": "A", "overall_score": 7.5, "verdict": "Works.",
    "dps": {"metric": "combined_dps", "label": "DPS over the whole rotation", "value": 192_712.8, "skill": "Plasma Blast",
            "enemy": "Pinnacle", "input_basis": "rotation", "raw_dps": 237_084.2, "sustained_dps": 237_084.2,
            "sustained_summary": "Mana and life keep the skill up the whole fight, so sustained damage equals the 237,084 shown.",
            "sustained_assumptions": ["Uses the skill back to back."], "sustained": {"uptime": 1.0, "mana_uptime": 1.0, "mana_spent_per_s": 0.0},
            "graded_value": 192_712.8, "graded_on": "guide"},
    "scores": {"bossing": {"score": 6.8, "note": "192,713 DPS over the whole rotation against a pinnacle boss"},
               "sustain": {"score": 8.8, "note": "0 Spirit left. Mana: 133 back per second, 0 spent while holding the skill down"},
               "survivability": {"score": 6.0, "note": "ok"}},
    "gates": [{"status": "PASS", "category": "Spirit", "message": "Enough Spirit."},
              {"status": "PASS", "category": "Combat Loop", "message": "Combat simulation confirmed sustainable trigger & resource loop."}],
    "remediation": [],
}
CROSSBOW_ROTATION = {"skill": "Plasma Blast", "variant": "12 s rotation", "enemy": "Pinnacle", "assumptions": ["Shock up"],
                     "dps": 192_712.8, "method": "Averaged 12s rotation from PoB2 average_hit (454,989.9 x 5 / 12s) validated by estimate_rotation_cost"}


def _crossbow(**kw) -> ProgressionStageSpec:
    base = dict(stage_id="pinnacle-95", label="Pinnacle", level_range="95", stage_type="pinnacle", live_stats=CROSSBOW_LIVE,
                damage_profiles={"buffed": {**CROSSBOW_ROTATION, "dps": 237_084.2, "method": "PoB2 combined_dps"}, "rotation": CROSSBOW_ROTATION},
                feel_audit=SAVED)
    base.update(kw)
    return ProgressionStageSpec(**base)


def test_saved_zero_mana_success_is_replaced_in_the_scorecard():
    out = web_guide.confident_audit(SAVED, _crossbow())
    dps, sustain = out["dps"], out["scores"]["sustain"]
    assert dps["sustained_dps"] is None and dps["sustained_summary"].startswith("No sustained figure: PoB2 reads 0 mana per use for Plasma Blast")
    assert dps["sustained"] == {"mana_cost_measured": False} and dps["sustained_assumptions"] == []
    assert sustain["score"] == 6.8 and sustain["mana_cost_measured"] is False
    assert sustain["note"] == "0 Spirit left. Mana: 133 back per second; the cost of Plasma Blast is not measured by PoB2, so its mana use is unknown"
    categories = [(g["status"], g["category"]) for g in out["gates"]]
    assert ("PASS", "Combat Loop") not in categories and ("WARN", "Mana Sustain") in categories
    assert out["overall_score"] == 7.3 and out["grade"] == "B"
    assert web_guide.confident_audit(out, _crossbow()) == out
    assert SAVED["scores"]["sustain"]["score"] == 8.8  # the saved guide is not edited
    # PoB2 arithmetic (average hit x 5 / 12s) is an estimate, even below the measured damage; it is graded as it is
    # because it is lower, and labeled so.
    assert dps["confidence"] == "estimate" and dps["graded_basis"] == "estimate"
    assert "which is below PoB2's measurement" in out["scores"]["bossing"]["note"]


def test_fresh_or_measured_mana_scorecards_are_unchanged():
    fresh = {**SAVED, "dps": {**SAVED["dps"], "sustained": {"mana_cost_measured": False}},
             "scores": {**SAVED["scores"], "sustain": {"score": 6.8, "note": "x", "mana_cost_measured": False}}}
    assert web_guide.unmeasured_mana_audit(fresh, _crossbow()) is fresh
    paid = {**CROSSBOW_LIVE, "offense": {**CROSSBOW_LIVE["offense"], "mana_cost": 18}}
    assert web_guide.unmeasured_mana_audit(SAVED, _crossbow(live_stats=paid)) is SAVED


def test_html_payload_and_markdown_drop_the_stale_mana_success():
    stage = _crossbow()
    ui = web_guide._compact_stage_for_ui(stage)
    assert ui["feel_audit"]["dps"]["sustained_summary"].startswith("No sustained figure")
    assert ui["feel_audit"]["scores"]["sustain"]["score"] == 6.8
    md = web_guide.render_guide_markdown(BuildGuideSpec(slug="t", title="T", base_class="Mercenary", ascendancy="Gemling Legionnaire",
                                                        stages=[stage], scorecard=SAVED), "CODE")
    assert "keep the skill up the whole fight" not in md and "0 spent while holding" not in md
    assert "- **Resource check** No sustained figure: PoB2 reads 0 mana per use for Plasma Blast" in md
    assert "**Sustain:** 6.8/10" in md and "**Feel Grade:** B (7.3/10)" in md


@pytest.mark.parametrize("stage, reason", [
    (lambda: _crossbow(), "PoB2 reads 0 mana per use for Plasma Blast"),
    (lambda: _stage(damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": MEASURED},
                    feel_audit={"dps": {"sustained": {"mana_uptime": 0.62}}}), "only 62%"),
    (lambda: _stage(), "the rotation is an estimate"),
])
def test_unsupported_full_mana_sustain_is_flagged(stage, reason):
    found, = [f for f in _codes(_spec(stage(), overview="Runs with 100% mana sustain across the loop."))["unmeasured_mana_claim"]
              if f["path"] == "overview"]
    assert reason in found["message"]
    assert "estimate" in web_guide.player_note(found)


def test_measured_mana_sustain_is_not_flagged():
    stage = _stage(damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": MEASURED},
                   feel_audit={"dps": {"sustained": {"mana_uptime": 1.0}}})
    assert "unmeasured_mana_claim" not in _codes(_spec(stage, overview="Runs with 100% mana sustain, mana positive."))
    assert "unmeasured_mana_claim" not in _codes(_spec(_stage(), overview="Bonestorm costs 30 mana per second."))


# --- explicit presses ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("detail, buttons", [
    ("Channel to 20 spikes, then press Blink to reset.", 4),
    ("Cast Shroud first, then press Blink.", 5),
    ("Channel to 20 spikes. Use Blink if the boss slams.", 3),
    ("Channel; Blink away after.", 3),
    ("Despair makes it hit harder.", 3),
])
def test_explicit_extra_presses_count_in_the_check_and_the_scorecard(detail, buttons):
    htp = {"bossing": [{"skill": "Despair", "detail": "Drop it."}, {"skill": "Bonestorm", "detail": detail},
                       {"skill": "Shadow Assault", "detail": "Rip the Impales."}]}
    note = {"scores": {"button_comfort": {"note": f"{buttons} buttons to press"}}}
    spec = _spec(_stage(skills=_skills(), feel_audit=note), how_to_play=htp)
    assert web_guide._rotation_buttons(spec, spec.stages[0]) == buttons
    assert "comfort_button_mismatch" not in _codes(spec)
    fewer = _spec(_stage(skills=_skills(), feel_audit={"scores": {"button_comfort": {"note": f"{buttons - 1} buttons to press"}}}), how_to_play=htp)
    assert "comfort_button_mismatch" in _codes(fewer)


def test_measured_main_skill_mana_rates_are_not_a_rotation_claim():
    text = "612,999 buffed Pinnacle DPS (100% sustained, 192.4 mana/s vs 162.6/s) and 180,622 ordinary"
    assert "unmeasured_mana_claim" not in _codes(_spec(mechanic_proof=[text]))
    loop = "100% sustained mana across the full weapon-swap loop (192.4 mana/s vs 162.6/s channel cost)"
    assert "unmeasured_mana_claim" in _codes(_spec(mechanic_proof=[loop]))


# --- R3: a method word is not a measurement ---------------------------------------------------------------

@pytest.mark.parametrize("method", [
    "PoB2", "measured", "Recorded", "PoB2 combined DPS", "PoB2 buffed config with all flasks",
    "Simulated in my head", "Not simulated; PoB2 has no number",
])
def test_a_tool_word_alone_never_measures_or_raises_the_ceiling(method):
    profile = {**ESTIMATE, "dps": 5_000_000.0, "method": method}
    stage = _stage(damage_profiles={"ordinary": MEASURED, "buffed": MEASURED, "rotation": profile})
    assert profile_confidence(profile, stage.live_stats) not in ("measured", "recorded")
    assert measured_dps(stage) == pytest.approx(612_999.4)
    assert web_guide.graded_rotation(profile, stage.live_stats)[0] == pytest.approx(612_999.4)
    assert "unmeasured_headline_damage" in _codes(_spec(stage, overview="Deals 4.9M Pinnacle DPS."))
    assert "Pinnacle: PoB2 measured 612,999 DPS" in web_guide.damage_confidence_note(_spec(stage))


def test_matching_numbers_curse_checks_and_explicit_full_dps_stay_measured():
    live = {"offense": {"combined_dps": 1000.0, "full_dps": 2500.0}, "curse_check": {"without_curses": 900.0}}
    assert profile_confidence({"dps": 900.0, "method": "PoB2 combined_dps on a copy without the curse"}, live) == "measured"
    assert profile_confidence({"dps": 2500.0, "method": "PoB2 Full DPS"}, live) == "measured"
    assert profile_confidence({"dps": 2500.0, "method": "PoB2 combined DPS"}, live) == "unverified"
    assert profile_confidence({"dps": 880.0, "method": "PoB2 with Despair off, on a copy"}, live) == "unverified"
    # Full DPS adds other skills: it is never graded above the main skill or raises the ceiling.
    stage = _stage(live_stats=live, damage_profiles={"rotation": {"dps": 2500.0, "method": "PoB2 Full DPS"}})
    assert web_guide.graded_rotation(stage.damage_profiles["rotation"], live)[0] == 1000.0
    assert measured_dps(stage) == 1000.0


def test_an_unmeasured_rotation_gets_no_credit_without_a_measurement():
    for live in ({}, {"offense": {"full_dps": 400_000.0}}, {"offense": {"combined_dps": 0}}):
        assert web_guide.graded_rotation(ESTIMATE, live) == (0.0, "estimated rotation DPS (not measured)")
        assert web_guide.graded_rotation({**ESTIMATE, "method": "From the forum"}, live)[0] == 0.0


@pytest.mark.skipif(not BONESTORM.exists(), reason="the published Bonestorm guide is not in this checkout")
def test_fresh_audit_of_an_estimate_with_no_pob2_damage_grades_as_no_damage():
    from poe2_mcp import feel_audit
    spec = BuildGuideSpec.model_validate(json.loads(BONESTORM.read_text(encoding="utf-8"))["spec"])
    st = spec.stages[-1]
    bare = {**st.live_stats, "offense": {**st.live_stats["offense"], "combined_dps": 0, "total_dps": 0, "total_dot_dps": 0}}
    stage = _stage(live_stats=bare, damage_profiles={"rotation": st.damage_profiles["rotation"]})
    graded = feel_audit.audit_build_feel(bare, stage_type="pinnacle", guide_dps=web_guide.graded_rotation(stage.damage_profiles["rotation"], bare))
    without = feel_audit.audit_build_feel(bare, stage_type="pinnacle")
    out = web_guide.confident_audit(graded, stage)
    assert out["scores"]["bossing"]["score"] == without["scores"]["bossing"]["score"]
    assert (out["grade"], out["overall_score"]) == (without["grade"], without["overall_score"])
    assert out["dps"]["graded_basis"] == "none" and out["scores"]["bossing"]["note"].startswith("No tool measured")


SIX = {"clear_speed": 5.2, "bossing": 10.0, "survivability": 6.0, "button_comfort": 6.5, "sustain": 6.8, "swap_smoothness": 9.4}


def _six(**changes) -> dict:
    return {k: {"score": changes.get(k, v), "note": "1,299,408 DPS over the whole rotation, reached after 1.0s" if k == "bossing" else "x"}
            for k, v in SIX.items()}


def _overall(scores: dict) -> float:
    return round(sum(w * scores[k]["score"] for k, w in web_guide._SCORE_WEIGHTS.items()), 1)


def test_ordinary_card_uses_the_remeasured_boss_target():
    stage = _stage(live_stats={"offense": {"combined_dps": 100_000, "enemy": "Pinnacle"}}, damage_profiles={})
    card = {"dps": {"input_basis": "raw", "label": "Ordinary DPS", "raw_dps": 150_000,
                    "value": 150_000, "graded_value": 150_000, "enemy": "Boss"}}
    assert web_guide.confident_audit(card, stage) == card


def test_a_saved_grade_on_an_estimate_above_the_measurement_is_graded_again():
    scores = _six()
    saved = {"stage_type": "pinnacle", "overall_score": _overall(scores), "grade": "A", "verdict": "Works.",
             "dps": {"label": "DPS over the whole rotation", "value": 1_299_408.0, "enemy": "Pinnacle", "input_basis": "rotation",
                     "raw_dps": 612_999.4, "graded_value": 1_299_408.0, "graded_on": "guide"},
             "scores": scores, "gates": [{"status": "PASS", "category": "DPS", "message": "1,299,408 is comfortable"}], "remediation": []}
    out = web_guide.confident_audit(saved, _stage())
    assert out["dps"]["graded_value"] == 612_999.4 and out["dps"]["graded_basis"] == "measured"
    assert out["scores"]["bossing"]["score"] < 10.0
    assert out["overall_score"] == _overall(out["scores"]) <= saved["overall_score"]
    assert out["scores"]["bossing"]["note"].startswith("Graded on 612,999 DPS measured by PoB2")
    assert [g["message"] for g in out["gates"] if g["category"] == "DPS"] == ["612,999 DPS measured by PoB2 is comfortable for pinnacle bosses (250,000 or more)."]
    assert web_guide.confident_audit(out, _stage()) == out
    assert saved["dps"]["graded_value"] == 1_299_408.0 and saved["scores"]["bossing"]["score"] == 10.0  # not edited
    # A graded value between the measurement and the estimate was not measured either.
    between = {**saved, "dps": {**saved["dps"], "graded_value": 780_000.0, "graded_on": "sustained"}}
    assert web_guide.confident_audit(between, _stage())["dps"]["graded_value"] == 612_999.4


def test_a_missing_raw_figure_is_read_from_the_stage_or_graded_as_nothing():
    scores = _six()
    saved = {"stage_type": "pinnacle", "overall_score": _overall(scores), "grade": "A", "verdict": "Works.",
             "dps": {"value": 1_299_408.0, "enemy": "Pinnacle", "input_basis": "rotation", "raw_dps": None, "graded_value": 300_000.0},
             "scores": scores, "gates": [{"status": "PASS", "category": "DPS", "message": "ok"}], "remediation": []}
    out = web_guide.confident_audit(saved, _stage())
    assert out["dps"]["measured_dps"] == pytest.approx(612_999.4) and out["dps"]["graded_basis"] == "measured"
    none = web_guide.confident_audit(saved, _stage(live_stats={}))
    assert none["dps"]["measured_dps"] is None and none["dps"]["graded_basis"] == "none"
    assert none["scores"]["bossing"]["score"] == 0.0 and none["verdict"].startswith("Risky for pinnacle bosses")
    assert ("FAIL", "DPS") in [(g["status"], g["category"]) for g in none["gates"]]
    assert none["grade"] in ("C", "D") and web_guide.confident_audit(none, _stage(live_stats={})) == none


def test_overall_is_summed_again_from_the_components_before_rounding():
    # The saved Gemling pinnacle scorecard: 6.4 (B) with 8.8 sustain. With 6.8 the components give 6.12, so C 6.1.
    scores = {"clear_speed": {"score": 5.2}, "bossing": {"score": 6.8, "note": "192,713 DPS over the whole rotation"},
              "survivability": {"score": 4.5}, "button_comfort": {"score": 6.5},
              "sustain": {"score": 8.8, "note": "0 Spirit left. Mana: 133 back per second, 0 spent while holding the skill down"},
              "swap_smoothness": {"score": 9.4}}
    saved = {**SAVED, "overall_score": 6.4, "grade": "B", "scores": scores}
    out = web_guide.confident_audit(saved, _crossbow(feel_audit=saved))
    assert out["scores"]["sustain"]["score"] == 6.8 and (out["overall_score"], out["grade"]) == (6.1, "C")
    # When the saved overall is not the weighted sum of its scores, only the weighted change is taken off.
    odd = {**saved, "overall_score": 7.0, "grade": "A"}
    assert web_guide.confident_audit(odd, _crossbow(feel_audit=odd))["overall_score"] == 6.8


# --- R3: provenance belongs to its own number -------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("Roughly 1.30M Pinnacle DPS with 100% mana sustain and 9.9k Phys Max Hit.",
     {"unmeasured_headline_damage", "unmeasured_mana_claim", "unmeasured_defense_claim"}),
    ("Approximately 5M DPS on bosses.", {"unmeasured_headline_damage"}),
    ("In theory nothing can stop this: 5M DPS, 100% mana sustain, 9.9k Phys Max Hit, keeps all Power Charges.",
     {"unmeasured_mana_claim", "unmeasured_defense_claim", "unmeasured_mechanic_claim"}),
    ("1.30M Pinnacle DPS, far above my rough early guess.", {"unmeasured_headline_damage"}),
    ("PoB2 is untested on this patch, but the build deals 3M DPS.", {"unmeasured_headline_damage"}),
    ("5M DPS (projected league-start gear is weaker).", {"unmeasured_headline_damage"}),
])
def test_a_hedge_word_does_not_cover_other_claims(text, expected):
    assert expected <= set(_codes(_spec(overview=text)))


@pytest.mark.parametrize("text", [
    "Estimated 1.30M Pinnacle DPS.", "~1.3M DPS (game-rules estimate, not tested in game).",
    "A theoretical 1.3M DPS on bosses.",
])
def test_a_number_that_calls_itself_an_estimate_is_not_flagged(text):
    assert "unmeasured_headline_damage" not in _codes(_spec(overview=text))


def test_full_dps_is_credited_only_when_called_full_dps():
    full = _stage(live_stats={"offense": {"main_skill_name": "Bonestorm", "combined_dps": 612_999.4, "full_dps": 2_500_000.0}, "defense": {}})
    for text in ("PoB2 shows 2.5M DPS on the boss", "PoB2 shows 2.5M Bonestorm DPS on the boss"):
        assert "unmeasured_headline_damage" in _codes(_spec(full, overview=text)), text
    for text in ("PoB2 Full DPS of 2.5M on the boss", "2,500,000 Full DPS in PoB2", "2.5M Full DPS [PoB2 Floor] before unmodeled extras"):
        assert "unmeasured_headline_damage" not in _codes(_spec(full, overview=text)), text


def test_chaos_prices_are_not_told_to_use_exalted():
    for overview in ("The gear costs about 150 chaos orbs.", "Budget of 150 chaos orbs."):
        stage = _stage(purchases=[{"item": "Wand", "cost_exalted": 3}])
        found, = _codes(_spec(stage, overview=overview))["unpriced_budget_claim"]
        assert "cost_exalted" not in found["message"] and "priced in exalted orbs;" not in found["message"]
        assert "cannot be checked" in found["message"]


# --- R3: mana nobody measured ----------------------------------------------------------------------------

STALE = {**CROSSBOW_ROTATION, "assumptions": ["12.0s cycle: 5x Plasma Blast shots (7.66s, 0 Mana), +28.8 Mana net surplus per cycle", "Shock up"]}


def test_stale_profile_mana_is_flagged_and_marked_but_kept():
    stage = _crossbow(damage_profiles={"rotation": STALE})
    before = stage.model_dump()
    found = [f for f in _codes(_spec(stage))["unmeasured_mana_claim"] if f["path"] == "stages[0].damage_profiles.rotation"]
    assert len(found) == 1 and "PoB2 reads 0 mana per use for Plasma Blast" in found[0]["message"]
    assert "mana for Plasma Blast that Path of Building did not measure" in web_guide.player_note(found[0])
    md = "\n".join(web_guide._damage_markdown(stage))
    assert "5x Plasma Blast shots (7.66s, 0 Mana), +28.8 Mana net surplus per cycle **[unverified: PoB2 reads 0 mana" in md
    assert "Shock up **[" not in md  # only the mana claims are marked
    ui = web_guide._compact_stage_for_ui(stage)["damage_profiles"]["rotation"]
    assert ui["unverified_mana"][0] == STALE["assumptions"][0] and ui["mana_note"].startswith("unverified")
    assert ui["assumptions"] == STALE["assumptions"] and stage.model_dump() == before
    assert "function manaMark" in web_guide._HTML_TEMPLATE
    # A measured mana cost makes the same words fine.
    paid = {**CROSSBOW_LIVE, "offense": {**CROSSBOW_LIVE["offense"], "mana_cost": 18}}
    assert not [f for f in _codes(_spec(_crossbow(live_stats=paid, damage_profiles={"rotation": STALE}))).get("unmeasured_mana_claim", [])
                if "damage_profiles" in f["path"]]


@pytest.mark.parametrize("profiles", [
    {"ordinary": MEASURED, "buffed": MEASURED, "rotation": MEASURED},
    {"ordinary": MEASURED},
    {"ordinary": MEASURED, "rotation": {**MEASURED, "dps": 300_000.0, "method": "PoB2 average hit x 5 / 12s"}},
])
def test_full_mana_sustain_needs_evidence(profiles):
    stage = _stage(damage_profiles=profiles)
    assert "unmeasured_mana_claim" in _codes(_spec(stage, overview="Runs with 100% mana sustain across the loop."))


# --- R3: presses and evidence ------------------------------------------------------------------------------

@pytest.mark.parametrize("skill, text, pressed", [
    ("", "Despair, then Bonestorm. Use Blink if the boss slams.", {"despair", "bonestorm"}),
    ("Bonestorm", "Bonestorm. Channel, then press Shadow Assault when you reach 20 spikes.", {"bonestorm", "shadow assault"}),
    ("Bonestorm", "Bonestorm. Channel to 20 spikes and only then cast Shadow Assault.", {"bonestorm", "shadow assault"}),
    ("Bonestorm", "Bonestorm. Channel to 20 spikes, immediately Shadow Assault to rip them.", {"bonestorm", "shadow assault"}),
    ("Bonestorm", "Bonestorm. Never use Blink here.", {"bonestorm"}),
    ("Bonestorm", "Bonestorm. Do not cast Despair again.", {"bonestorm"}),
    ("Bonestorm", "Bonestorm. Use Blink when the boss slams.", {"bonestorm"}),
    ("Bonestorm", "Bonestorm. Cast Despair or Shroud first.", {"bonestorm", "despair"}),
])
def test_presses_read_timing_negation_and_conditions(skill, text, pressed):
    names = rv._names_pattern(["Bonestorm", "Shadow Assault", "Despair", "Blink", "Shroud"])
    assert rv.step_presses(names, rv._Step("p", skill, text, False)) == pressed


@pytest.mark.parametrize("profile", [
    {**RECORDED, "skill": "Despair", "assumptions": ["Emergency Reload empowered clip"]},
    {**RECORDED, "skill": "Despair", "assumptions": ["Power Charges were not counted"]},
    {**MEASURED, "method": "PoB2 combined DPS, not simulated", "assumptions": ["Power Charges fixed at 3"]},
])
def test_negative_or_partial_word_evidence_does_not_back_a_charge_claim(profile):
    gaps = [{"mechanic": "Neurotoxin", "effect": "x", "handled": "Not in any figure.", "counted_in": "none"}]
    proof = ["Perpetual Charge keeps most Power Charges, so every cast is charged."]
    sp = _spec(_stage(damage_gaps=gaps, skills=_skills(), damage_profiles={"ordinary": MEASURED, "rotation": profile}), mechanic_proof=proof)
    assert "mechanic_proof[0]" in _mechanic_paths(sp)


# --- R3: one grade everywhere, read-only -----------------------------------------------------------------

GEMLING = ROOT / "guides" / "gemling-crossbow-plasma-galvanic-endgame.guide.json"


@pytest.mark.skipif(not GEMLING.exists(), reason="the saved Gemling guide is not in this checkout")
def test_saved_gemling_guide_shows_one_corrected_grade_everywhere(tmp_path):
    import re as _re
    raw = GEMLING.read_bytes()
    spec = BuildGuideSpec.model_validate(json.loads(raw)["spec"])
    before = spec.model_dump()
    page = web_guide.guide_scorecard(spec)
    assert (page["grade"], page["overall_score"]) == ("C", 6.1) and page["scores"]["sustain"]["score"] == 6.8
    md = web_guide.render_guide_markdown(spec, "CODE")
    assert "**Feel Grade:** C (6.1/10)" in md
    html = web_guide.render_guide_html(spec, "CODE")
    assert _re.search(r'"scorecard":\s*\{[^{]*?"overall_score":\s*6\.1', html) or '"overall_score": 6.1' in html
    assert spec.model_dump() == before  # rendering edits nothing
    (tmp_path / GEMLING.name).write_bytes(raw)
    listed, = web_guide.list_guides(tmp_path)
    assert (listed["grade"], listed["score"]) == ("C", 6.1)
    out = tmp_path / "out"
    pub = web_guide.import_guide(str(tmp_path / GEMLING.name), load_stages_into_pob=False, guides_dir=out)
    assert (pub["overall_grade"], pub["overall_score"]) == ("C", 6.1)
    corrected = [web_guide.confident_audit(st.feel_audit, st) for st in spec.stages]
    assert [s["grade"] for s in pub["stages_summary"]] == [a["grade"] for a in corrected]
    exported = json.loads(Path(pub["json_path"]).read_text(encoding="utf-8"))["spec"]
    assert exported["scorecard"]["overall_score"] == 6.1 and exported["scorecard"]["scores"]["sustain"]["score"] == 6.8
    assert exported["stages"][1]["damage_profiles"] == json.loads(raw)["spec"]["stages"][1]["damage_profiles"]  # author text kept
    assert "**Feel Grade:** C (6.1/10)" in Path(pub["md_path"]).read_text(encoding="utf-8")
    assert "unmeasured_mana_claim" in {f["code"] for f in pub["validation"]["warnings"]}
    assert GEMLING.read_bytes() == raw and (tmp_path / GEMLING.name).read_bytes() == raw
