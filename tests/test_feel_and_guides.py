"""Tests for Maxroll Feel Good scorecard, BuildGuideSpec POE2GUIDE1 codec, and HTML/tracker generator."""

from __future__ import annotations

from pathlib import Path

from poe2_mcp import feel_audit, tree_layout, web_guide
from poe2_mcp.web_guide import render_guide_html
from poe2_mcp.guide_schema import (
    BuildGuideSpec,
    ChecklistItem,
    GearSlotPriority,
    LevelingStep,
    ProgressionStageSpec,
    SkillGroupSpec,
    VerificationTest,
    decode_guide_share_code,
    encode_guide_share_code,
)


def _sample_stats(dps: float = 180000.0, max_hit: float = 11000.0, res: float = 75.0, spirit_unres: float = 40.0, warnings: list[str] | None = None) -> dict:
    return {
        "character": {
            "name": "TestChar",
            "level": 90,
            "class_name": "Shadow",
            "ascendancy_name": "Assassin",
            "passive_points_used": 95,
            "ascendancy_points_used": 8,
        },
        "offense": {
            "main_skill_name": "Poisonburst Arrow",
            "combined_dps": dps,
            "full_dps": dps,
            "total_dps": dps * 0.4,
            "total_dot_dps": dps * 0.6,
            "poison_dps": dps * 0.6,
            "speed": 2.3,
            "mana_cost": 22.0,
            "aoe_radius_m": 2.4,
        },
        "defense": {
            "life": 2800.0,
            "life_unreserved": 2800.0,
            "mana": 900.0,
            "mana_unreserved": 900.0,
            "energy_shield": 1400.0,
            "spirit": 160.0,
            "spirit_unreserved": spirit_unres,
            "phys_max_hit": max_hit,
            "fire_max_hit": max_hit * 1.4,
            "cold_max_hit": max_hit * 1.4,
            "lightning_max_hit": max_hit * 1.4,
            "chaos_max_hit": max_hit * 1.1,
            "fire_res": res,
            "cold_res": res,
            "lightning_res": res,
            "chaos_res": 35.0,
            "chaos_inoculation": False,
            "net_life_regen": 120.0,
            "net_es_regen": 80.0,
            "life_leech_rate": 150.0,
            "mana_regen": 55.0,
            "mana_leech_rate": 45.0,
            "movement_speed_mod": 1.30,
        },
        "skills": [
            {
                "index": 1,
                "label": "Poisonburst Arrow",
                "enabled": True,
                "is_main": True,
                "gems": [{"name": "Poisonburst Arrow", "enabled": True, "support": False}],
            },
            {
                "index": 2,
                "label": "Herald of Plague",
                "enabled": True,
                "is_main": False,
                "gems": [{"name": "Herald of Plague", "enabled": True, "support": False}],
            },
        ],
        "warnings": warnings or [],
    }


def test_feel_audit_distinguishes_good_vs_glass_cannon() -> None:
    good = feel_audit.audit_build_feel(_sample_stats(), stage_type="endgame", active_buttons=2, ramp_time_s=1.0)
    assert good["overall_score"] >= 8.0
    assert good["grade"] in ("S+", "S", "A")
    assert all(g["status"] != "FAIL" for g in good["gates"])
    assert "physical, 15,400 elemental or 12,100 chaos" in good["scores"]["survivability"]["note"]
    assert "chaos" in good["scores"]["survivability"]["note"]

    # Campaign build with un-overridden future quest Spirit defaults (100 Spirit at Lv 14) must WARN
    camp_stale = _sample_stats(dps=600.0, max_hit=600.0, res=50.0, spirit_unres=70.0)
    camp_stale["character"]["level"] = 14
    camp_stale["defense"]["spirit"] = 100.0
    fa_stale = feel_audit.audit_build_feel(camp_stale, stage_type="campaign_early")
    assert any(g["category"] == "Campaign Spirit" and g["status"] == "WARN" for g in fa_stale["gates"])

    camp_true = _sample_stats(dps=600.0, max_hit=600.0, res=50.0, spirit_unres=0.0)
    camp_true["character"]["level"] = 14
    camp_true["defense"]["spirit"] = 30.0
    fa_true = feel_audit.audit_build_feel(camp_true, stage_type="campaign_early")
    assert any(g["category"] == "Spirit" and g["status"] == "PASS" for g in fa_true["gates"])

    bait = feel_audit.audit_build_feel(
        _sample_stats(dps=9000.0, max_hit=1800.0, res=20.0, spirit_unres=-20.0, warnings=["Unmet Dexterity: 80 / 160"]),
        stage_type="endgame",
        active_buttons=5,
        ramp_time_s=4.0,
    )
    assert bait["overall_score"] < 5.0
    assert bait["grade"] in ("C", "D")
    assert any(g["status"] == "FAIL" for g in bait["gates"])


def test_guide_share_code_roundtrip_and_html_publish(tmp_path: Path) -> None:
    st = _sample_stats()
    fa = feel_audit.audit_build_feel(st, stage_type="endgame", active_buttons=2)
    spec = BuildGuideSpec(
        slug="test-shadow-guide",
        title="Test Shadow Guide",
        subtitle="Poison Bow Tester",
        base_class="Shadow",
        ascendancy="Assassin",
        budget="league_start",
        playstyle_tags=["2-Button", "Poison"],
        overview="Solid league-start poison bow build.",
        mechanic_proof=["Lethal Venom + Building Toxins"],
        pros=["Fast clear"],
        cons=["DoT ramp"],
        scorecard=fa,
        stages=[
            ProgressionStageSpec(
                stage_id="endgame",
                label="Endgame",
                level_range="Lv 90",
                stage_type="endgame",
                summary="Endgame setup.",
                pob_code="eNrtAAAAAA==",
                live_stats=st,
                feel_audit=fa,
                skills=[SkillGroupSpec(label="Main", gems=["Poisonburst Arrow", "Deadly Poison II"], role="Main")],
                leveling_steps=[
                    LevelingStep(
                        id="lv1-start",
                        level="Lv 1",
                        zone_or_quest="Riverbank -> Clearfell",
                        headline="Start with Dagger Stab -> pick Shroud",
                        uncut_picks=["1st Uncut Skill Gem I -> Shroud"],
                        socket_changes=["Equip Shroud on hotbar"],
                        passive_tip="Attack Damage -> Dex",
                        gear_or_vendor_tip="Buy 2nd weapon",
                        combat_tip="Shroud -> Ambush",
                    )
                ],
                passive_milestones=["Lethal Venom"],
                ascendancy_order=["Lethal Venom", "Marked for Death"],
                gear_priorities=[GearSlotPriority(slot="Weapon 1", target_base="Gemini Bow", priority_stats=["Phys", "Attack Speed"])],
                swap_checklist=[ChecklistItem(id="c1", label="Cap resists", required=True)],
            )
        ],
        verification_tests=[VerificationTest(id="v1", title="Test Necrotic", steps="Shoot boss", expected="16s debuff")],
    )

    code = encode_guide_share_code(spec)
    assert code.startswith("POE2GUIDE1:")

    # Extract code even when embedded inside natural chat text
    pasted = f"Hey Neon, check out this friend's build:\n\n{code}\n\nCan we upgrade the bow?"
    decoded = decode_guide_share_code(pasted)
    assert decoded.slug == spec.slug
    assert decoded.title == spec.title
    assert decoded.stages[0].skills[0].gems == ["Poisonburst Arrow", "Deadly Poison II"]
    assert len(decoded.stages[0].leveling_steps) == 1
    assert decoded.stages[0].leveling_steps[0].headline == "Start with Dagger Stab -> pick Shroud"

    pub = web_guide.publish_guide(spec, client=None, guides_dir=tmp_path)
    html_text = Path(pub["html_path"]).read_text(encoding="utf-8")
    embed_text = Path(pub["embed_html_path"]).read_text(encoding="utf-8")
    md_text = Path(pub["md_path"]).read_text(encoding="utf-8")
    assert "Copy for an AI Assistant" in html_text
    assert "<svg " in html_text
    assert 'id="treeCanvas"' in html_text
    assert 'id="treeStepSlider"' in html_text
    assert "skill-chain" in html_text
    assert "Step-by-Step Leveling" in html_text
    assert "1st Uncut Skill Gem I" in html_text
    assert "Step-by-Step Leveling" in embed_text
    assert "Start with Dagger Stab -> pick Shroud" in md_text
    assert "Passive Milestones" in md_text
    assert "Gear & Rune Priorities" in md_text
    assert md_text.index("## Agent-to-Agent Share Code") > md_text.index("## 2-Minute In-Game Verification Checklist")
    assert "Poisonburst Arrow" in html_text
    assert "localStorage" in html_text
    assert "vh" not in embed_text.split("<script>")[0]

    reimp = web_guide.import_guide(pasted, client=None, load_stages_into_pob=False, guides_dir=tmp_path)
    assert reimp["slug"] == "test-shadow-guide"
    listed = web_guide.list_guides(guides_dir=tmp_path)
    assert len(listed) == 1
    assert listed[0]["slug"] == "test-shadow-guide"


def test_extract_pob_attr_overrides_synthetic_code() -> None:
    from poe2_mcp.pob_codec import encode_pob_code

    xml = (
        '<PathOfBuilding2><Tree><Spec nodes="44683,10364,42857">'
        '<AttributeOverride dexNodes="42857,7576" intNodes="17088" strNodes=""/>'
        "</Spec></Tree></PathOfBuilding2>"
    )
    attrs = tree_layout.extract_pob_attr_overrides(encode_pob_code(xml))
    assert attrs == {"42857": "D", "7576": "D", "17088": "I"}
    assert tree_layout.extract_pob_attr_overrides("") == {}


def test_endgame_guide_hero_mechanic_and_no_leveling_clutter(tmp_path: Path) -> None:
    st = _sample_stats()
    fa = feel_audit.audit_build_feel(st, stage_type="endgame", active_buttons=2)
    spec = BuildGuideSpec(
        slug="test-endgame-infiltrator",
        title="Spectral Impale Viper Strike Infiltrator",
        subtitle="Dual Weapon-Set Dagger Mapper & Boss One-Shot",
        core_mechanic="Clear packs with Set 1 bleed chains, stack Spectral Impales with Ethereal Knives, then auto-swap to Set 2 Viper Strike to detonate bosses.",
        base_class="Shadow",
        ascendancy="Infiltrator",
        budget="mid_budget",
        overview="Endgame dagger infiltrator.",
        scorecard=fa,
        stages=[
            ProgressionStageSpec(
                stage_id="endgame",
                label="Endgame T15+",
                level_range="Lv 88–94",
                stage_type="endgame",
                pob_code="eNrtAAAAAA==",
                live_stats=st,
                feel_audit=fa,
                skills=[SkillGroupSpec(label="Boss Finisher", gems=["Viper Strike", "Heavy Swing"], role="Main")],
                gear_priorities=[GearSlotPriority(slot="Mainhand", target_base="Hexed Blade", priority_stats=["150%+ Phys"])],
                easy_upgrades=["Anoint Leeching Toxins (Greed + Suffering + Suffering)"],
            )
        ],
    )
    pub = web_guide.publish_guide(spec, client=None, guides_dir=tmp_path)
    html_text = Path(pub["html_path"]).read_text(encoding="utf-8")
    md_text = Path(pub["md_path"]).read_text(encoding="utf-8")
    assert "hero-mechanic" in html_text
    assert "Clear packs with Set 1 bleed chains" in html_text
    assert "Passive Tree, Skill Links & Gear" in html_text
    assert "Easy Upgrades & Quick Wins" in md_text
    assert "Step-by-Step Leveling Walkthrough" not in md_text
    assert "Copy Public Link" in html_text
    assert pub["share_url"].startswith("https://2kew.github.io/poe2-theorycraft-mcp/#POE2VIEW1:")
    decoded_url = decode_guide_share_code(pub["share_url"])
    assert decoded_url.slug == spec.slug
    assert decoded_url.core_mechanic == spec.core_mechanic
    assert decoded_url.stages[0].easy_upgrades == spec.stages[0].easy_upgrades


def test_allocation_order_is_always_connected_branch_by_branch() -> None:
    # Start node 100 (NOT in alloc_set — simulates PoB2 omitting classStart from allocated_node_ids)
    # Branch A: 100 - 1 - 2 - 3 (notable)
    # Branch B: 100 - 10 - 11 - 12 (notable)
    adj = {
        100: {1, 10},
        1: {100, 2},
        2: {1, 3},
        3: {2},
        10: {100, 11},
        11: {10, 12},
        12: {11},
    }
    alloc = [12, 3, 11, 2, 10, 1]  # intentionally scrambled / reverse IDs
    kinds = {3: 2, 12: 2}
    order = tree_layout.compute_allocation_order(alloc, adj, start_id=100, node_kinds=kinds)
    assert len(order) == len(alloc)
    # Every single step MUST be adjacent to start_id or an earlier placed node!
    placed = {100}
    for nid in order:
        assert any(nb in placed for nb in adj[nid]), f"Node {nid} placed without connected parent in {order}"
        placed.add(nid)
    # Branch-by-branch: must finish one notable branch (1->2->3) BEFORE jumping to the other (10->11->12)!
    assert order[:3] == [1, 2, 3]
    assert order[3:] == [10, 11, 12]


def test_in_game_build_planner_export_schema(tmp_path: Path) -> None:
    from poe2_mcp import build_planner

    st = _sample_stats()
    st["character"]["class_name"] = "Shadow"
    st["character"]["ascendancy_name"] = "Infiltrator"
    st["character"]["allocated_node_ids"] = [44683, 45406, 29322, 42151, 41601, 31755]
    spec = BuildGuideSpec(
        slug="test-in-game-export",
        title="Test Infiltrator Build",
        base_class="Shadow",
        ascendancy="Infiltrator",
        stages=[
            ProgressionStageSpec(
                stage_id="endgame",
                label="Endgame",
                level_range="Lv 85-95",
                stage_type="endgame",
                live_stats=st,
                weapon_set_1=[31755],
                weapon_set_2=[41601],
                skills=[SkillGroupSpec(label="Main", gems=["Viper Strike", "Heavy Swing", "Concentrated Area"], role="Main")],
                gear_priorities=[
                    GearSlotPriority(slot="Helmet", target_base="Ancient Visor", unique_option="Decree of Acuity", priority_stats=["Reversed Blind"]),
                    GearSlotPriority(slot="Rings (x2)", target_base="Amethyst Ring", priority_stats=["Flat Phys", "Chaos Res"]),
                ],
            )
        ],
    )
    res = build_planner.save_poe2_build_file(spec, stage_index=0, install_to_game=False, out_dir=tmp_path)
    assert res["ok"] is True
    assert res["ascendancy"] == "Shadow2"
    doc = __import__("json").loads(Path(res["local_build_path"]).read_text(encoding="utf-8"))
    assert doc["name"] == "Test Infiltrator Build"
    assert doc["ascendancy"] == "Shadow2"
    passives_by_id = {p["id"]: p for p in doc["passives"]}
    assert passives_by_id["shadow_impale2"]["weapon_set"] == 1
    assert passives_by_id["shadow_poison3"]["weapon_set"] == 2
    assert "AscendancyShadow2Notable1_" in passives_by_id
    assert doc["skills"][0]["id"] == "Metadata/Items/Gems/SkillGemViperStrike"
    sup_ids = [s["id"] for s in doc["skills"][0]["support_skills"]]
    assert "Metadata/Items/Gems/SupportGemHeavySwing" in sup_ids
    assert "Metadata/Items/Gems/SupportGemConcentratedEffect" in sup_ids
    inv_ids = {s["inventory_id"] for s in doc["inventory_slots"]}
    assert {"Helm1", "Ring1", "Ring2"}.issubset(inv_ids)


def test_tree_layout_geometry_and_pob_overrides() -> None:
    layout = tree_layout.load_tree_layout()
    nodes = layout["nodes"]
    assert 44683 in nodes
    assert layout["class_starts"]["Shadow"] == 44683

    # Shadow class-specific switchable node names (34168 -> Assassinate, 49220 -> Nimble Hands)
    n_34168 = nodes[34168]
    n_49220 = nodes[49220]
    assert n_34168["options"]["Shadow"]["name"] == "Assassinate"
    assert n_49220["options"]["Shadow"]["name"] == "Nimble Hands"

    # Sentinel orbit (2147483647) on ascendancy edges is sanitized to 0
    n_12799 = nodes[12799]
    assert all(abs(orb) < len(layout["orbit_radii"]) for _, orb in n_12799["conns"])

    # AttributeOverride extraction from real published Shadow Dagger stage code
    showcase = Path(__file__).resolve().parents[1] / "docs" / "guides"
    guide_json = showcase / "shadow-dagger-day1-ascendancy1.guide.json"
    if guide_json.exists():
        import json

        raw = json.loads(guide_json.read_text(encoding="utf-8"))
        spec = BuildGuideSpec.model_validate(raw["spec"])
        attrs = tree_layout.extract_pob_attr_overrides(spec.stages[1].pob_code)
        # The published route changes as the guide is re-optimised (the Lv 2-4 attribute spine
        # 55342/17248/53960 was replaced by the Attack Damage chain), so assert the invariant rather than
        # specific node ids: every override is a Str/Dex/Int choice on a real "+5 any Attribute" node
        # that the stage actually allocates.
        stage_alloc = set(tree_layout.extract_pob_allocated_ids(spec.stages[1].pob_code))
        assert set(attrs.values()) <= {"S", "D", "I"}
        for nid in attrs:
            assert nodes[int(nid)].get("kind") == "attr", nid
            assert int(nid) in stage_alloc, nid
        tp = tree_layout.build_guide_tree_payload(spec)
        assert len(tp["stages"]) == 2
        assert len(tp["stages"][1]["order"]) >= 28


def test_tree_art_survives_the_dds_export_and_quest_rewards_stay_off_the_map(tmp_path: Path) -> None:
    import json

    layout = tree_layout.load_tree_layout()
    assert layout["frame_sprites"] and layout["bg_sprites"]["BGTree"]
    assert layout["nodes"][49220]["options"]["Shadow"]["icon_rect"]
    assert layout["asc_backgrounds"]["Assassin"]["rect"]
    assert 7753 not in layout["nodes"]  # Uhtred's Boon is a quest reward
    assert 8415 in layout["nodes"]  # free ascendancy choice
    web_guide._stage_tree_assets(tmp_path, "Shadow")
    for name in ("skills.webp", "frame.webp", "group-background.webp", "background-shadow.webp"):
        assert (tmp_path / "assets" / "tree" / name).read_bytes()[8:12] == b"WEBP"
        assert web_guide._inline_tree_asset_data_uri(name).startswith("data:image/webp;base64,")

    public = json.loads((Path(__file__).resolve().parents[1] / "docs/data/tree_1_0.json").read_text(encoding="utf-8"))
    nodes = [*public["main"]["nodes"], *(node for asc in public["ascendancies"].values() for node in asc["nodes"])]
    assert {node[0] for node in nodes} == set(layout["nodes"])
    for node in nodes:
        local = layout["nodes"][node[0]]
        if local["icon_key"]:
            assert node[6] >= 0
            assert public["spriteIcons"][node[6]] == local["icon_rect"]


def test_showcase_embeds_fit_size_budget() -> None:
    import json

    showcase = Path(__file__).resolve().parents[1] / "docs" / "guides"
    for slug in ("shadow-dagger-day1-ascendancy1", "shadow-assassin-poison-leveling"):
        raw = json.loads((showcase / f"{slug}.guide.json").read_text(encoding="utf-8"))
        spec = BuildGuideSpec.model_validate(raw["spec"])
        text = render_guide_html(spec, raw["share_code"], embed_mode=True)
        assert len(text.encode("utf-8")) < 512_000
        assert 'id="treeCanvas"' in text
        assert "vh" not in text.split("<script>")[0]


def test_paper_doll_and_universal_hover_tooltips(tmp_path: Path) -> None:
    from poe2_mcp.pob_codec import encode_pob_code

    sample_xml = """<PathOfBuilding2>
      <Tree><Spec nodes="44683"><Sockets><Socket nodeId="25809" itemId="2"/></Sockets></Spec></Tree>
      <Items activeItemSet="1">
        <Item id="1">Rarity: UNIQUE
Decree of Acuity
Ancient Visor
Armour: 647
Evasion: 589
Item Level: 81
Quality: 20
Rune: Greater Glacial Rune
LevelReq: 65
Implicits: 1
{enchant}{rune}+18% to Cold Resistance
You are Blind
The Effect of Blind on you is reversed</Item>
        <Item id="2">Rarity: RARE
Sol Pause
Emerald
Item Level: 80
Implicits: 0
10% increased Impale Magnitude</Item>
        <ItemSet id="1">
          <Slot name="Helmet" itemId="1"/>
        </ItemSet>
      </Items>
    </PathOfBuilding2>"""
    pob_code = encode_pob_code(sample_xml)
    eq = web_guide._extract_pob_equipped_items(pob_code)
    assert "Helmet" in eq["slots"]
    assert eq["slots"]["Helmet"]["n"] == "Decree of Acuity"
    assert eq["slots"]["Helmet"]["r"] == "unique"
    assert eq["slots"]["Helmet"]["runes"] == ["Greater Glacial Rune"]
    assert eq["slots"]["Helmet"]["rmods"] == ["+18% to Cold Resistance"]
    assert len(eq["jewels"]) == 1
    assert eq["jewels"][0]["b"] == "Emerald"

    st = _sample_stats()
    fa = feel_audit.audit_build_feel(st, stage_type="endgame", active_buttons=2)
    spec = BuildGuideSpec(
        slug="test-paperdoll-guide",
        title="Test Paper-Doll Guide",
        base_class="Shadow",
        ascendancy="Infiltrator",
        stages=[
            ProgressionStageSpec(
                stage_id="endgame",
                label="Endgame",
                level_range="Lv 85+",
                stage_type="endgame",
                pob_code=pob_code,
                live_stats=st,
                feel_audit=fa,
                skills=[SkillGroupSpec(label="Main", gems=["Viper Strike", "Heavy Swing"], role="Main")],
                gear_priorities=[
                    GearSlotPriority(slot="Mainhand", target_base="Hexed Blade", priority_stats=["Phys DPS"]),
                    GearSlotPriority(slot="Helmet", target_base="Ancient Visor", unique_option="Decree of Acuity", priority_stats=["Reversed Blind"]),
                ],
            )
        ],
    )
    pub = web_guide.publish_guide(spec, client=None, guides_dir=tmp_path)
    compact = decode_guide_share_code(pub["share_url"]).stages[0]
    assert not compact.pob_code
    assert compact.live_stats["view_gear"]["slots"]["Helmet"]["n"] == "Decree of Acuity"
    assert compact.live_stats["view_gear"]["jewels"][0]["b"] == "Emerald"
    embed_text = Path(pub["embed_html_path"]).read_text(encoding="utf-8")
    assert Path(pub["embed_html_path"]).stat().st_size < 512_000
    assert 'id="poe2HoverTip"' in embed_text
    assert 'id="gemDetailBox"' not in embed_text
    assert "pd-shell" in embed_text
    assert "pd-trade-pip" in embed_text
    assert "ep-trade-btn" in embed_text
    assert "buildPoE2TradeUrl" in embed_text
    assert "pathofexile.com/trade2/search/poe2/" in embed_text
    assert "renderHowToPlayHtml" in embed_text
    assert "Mapping Rotation" in embed_text
    assert "Boss Damage Rotation" in embed_text
    assert "detectSkillWeaponSet" in embed_text
    assert "Equipment Priority" in embed_text
    assert "buildItemTipHtml" in embed_text
    assert "buildGemTipHtml" in embed_text
    assert '"decree of acuity"' in embed_text.lower()
    assert '"hexed blade"' in embed_text.lower()
    assert "vh" not in embed_text.split("<script>")[0]


def test_how_to_play_auditor_flags_aura_fluff_and_missing_enablers() -> None:
    st = _sample_stats()
    base_skills = [
        SkillGroupSpec(label="Map Clear (Set 1)", gems=["Whirling Blades", "Fork"], role="Clear", weapon_set="Set 1"),
        SkillGroupSpec(label="Pack Explosions", gems=["Herald of Blood"], spirit_cost=30, role="Aura", weapon_set="Both"),
        SkillGroupSpec(label="Mapping & Boss Enabler (Set 1)", gems=["Blood Sacrifice", "Prolonged Duration II"], role="Utility", weapon_set="Set 1"),
    ]
    bad_spec = BuildGuideSpec(
        slug="test-rot-bad",
        title="Bad Rotation Guide",
        base_class="Shadow",
        ascendancy="Infiltrator",
        how_to_play={
            "mapping": [
                {"skill": "Herald of Blood", "weapon_set": "Both", "detail": "Toggle on Herald of Blood at the start of the map."},
                {"skill": "Whirling Blades", "weapon_set": "Set 1", "detail": "Dash through packs."},
            ],
            "bossing": [
                {"skill": "Blood Sacrifice", "weapon_set": "Set 1", "detail": "Pop before boss."},
            ],
        },
        stages=[
            ProgressionStageSpec(
                stage_id="endgame",
                label="Endgame",
                level_range="Lv 90",
                stage_type="endgame",
                live_stats=st,
                skills=base_skills,
            )
        ],
    )
    warns = web_guide.audit_how_to_play(bad_spec)
    assert any("Herald of Blood" in w and "Persistent Spirit aura" in w for w in warns), warns
    assert any("Blood Sacrifice" in w and "how_to_play.mapping" in w for w in warns), warns

    good_spec = bad_spec.model_copy(
        update={
            "how_to_play": {
                "mapping": [
                    {"skill": "Blood Sacrifice", "weapon_set": "Set 1", "detail": "Keep Blood Sacrament up 100% of the time while mapping so bleed-chains & Herald of Blood pops never drop."},
                    {"skill": "Whirling Blades", "weapon_set": "Set 1", "detail": "Dash through packs on Set 1."},
                ],
                "bossing": [
                    {"skill": "Blood Sacrifice", "weapon_set": "Set 1", "detail": "Refresh Blood Sacrament before burst."},
                ],
            }
        }
    )
    assert web_guide.audit_how_to_play(good_spec) == []
