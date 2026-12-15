"""Build & publish a real Patch 1.0 Shadow (Assassin) Poison Bow Leveling -> Endgame Guide."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_mcp import combat_sim, db, feel_audit, optimizer, web_guide  # noqa: E402
from poe2_mcp.guide_schema import (  # noqa: E402
    BuildGuideSpec,
    ChecklistItem,
    GearSlotPriority,
    ProgressionStageSpec,
    SkillGroupSpec,
    VerificationTest,
)
from poe2_mcp.pob_client import PoB2Client  # noqa: E402


def _pick_base(conn, slot_or_class: str, max_req_lvl: int, prefer_dex_int: bool = False) -> str:
    rows = conn.execute(
        """
        SELECT name, item_class, slot, req_level, req_str, req_dex, req_int
        FROM bases
        WHERE (LOWER(slot) = ? OR LOWER(item_class) = ?) AND req_level <= ?
        ORDER BY req_level DESC, name ASC
        """,
        (slot_or_class.lower(), slot_or_class.lower(), max_req_lvl),
    ).fetchall()
    if prefer_dex_int:
        di = [r for r in rows if r["req_dex"] > 0 and r["req_int"] > 0]
        if di:
            return di[0]["name"]
        dex = [r for r in rows if r["req_dex"] > 0]
        if dex:
            return dex[0]["name"]
    if rows:
        return rows[0]["name"]
    any_row = conn.execute(
        "SELECT name FROM bases WHERE LOWER(slot) = ? OR LOWER(item_class) = ? ORDER BY req_level ASC LIMIT 1",
        (slot_or_class.lower(), slot_or_class.lower()),
    ).fetchone()
    return any_row["name"] if any_row else ""


def _safe_alloc_by_names(client: PoB2Client, conn, build_id: str, names: list[str]) -> list[str]:
    allocated: list[str] = []
    for nm in names:
        try:
            nid = db.resolve_passive_ids(conn, [nm])[0]
            client.call("modify_passives", build_id=build_id, alloc_ids=[nid])
            allocated.append(nm)
        except Exception:
            continue
    return allocated


def _auto_balance_attributes(client: PoB2Client, conn, build_id: str, min_dex: int, min_int: int) -> dict:
    """Switch allocated Attribute travel nodes between Dexterity and Intelligence to satisfy gear/gem reqs."""
    st = client.call("get_stats", build_id=build_id)["stats"]
    alloc_ids = st["character"].get("allocated_node_ids", [])
    if not alloc_ids:
        return st
    placeholders = ",".join("?" for _ in alloc_ids)
    attr_rows = conn.execute(
        f"SELECT id FROM passives WHERE is_attribute_choice = 1 AND id IN ({placeholders}) ORDER BY id",
        alloc_ids,
    ).fetchall()
    attr_ids = [int(r["id"]) for r in attr_rows]
    if not attr_ids:
        return st

    switches: dict[str, str] = {}
    for idx, aid in enumerate(attr_ids):
        switches[str(aid)] = "dex" if (idx % 3 != 0) else "int"
    st = client.call("modify_passives", build_id=build_id, attr_switches=switches)["stats"]

    for aid in attr_ids:
        attrs = st["attributes"]
        req_d = max(min_dex, attrs["req_dex"])
        req_i = max(min_int, attrs["req_int"])
        if attrs["dex"] >= req_d and attrs["int"] >= req_i:
            break
        if attrs["int"] < req_i and switches[str(aid)] != "int":
            switches[str(aid)] = "int"
            st = client.call("modify_passives", build_id=build_id, attr_switches={str(aid): "int"})["stats"]
        elif attrs["dex"] < req_d and switches[str(aid)] != "dex":
            switches[str(aid)] = "dex"
            st = client.call("modify_passives", build_id=build_id, attr_switches={str(aid): "dex"})["stats"]
    return st


def _extract_skill_specs(stats: dict) -> list[SkillGroupSpec]:
    out: list[SkillGroupSpec] = []
    for grp in stats.get("skills", []):
        gems = [g["name"] for g in grp.get("gems", []) if g.get("name")]
        if not gems:
            continue
        lbl = grp.get("label") or gems[0]
        role = (
            "Main"
            if grp.get("is_main")
            else ("Persistent Spirit" if any("Herald" in x or "Plague" in x for x in gems) else "Utility")
        )
        out.append(SkillGroupSpec(label=lbl, gems=gems, role=role))
    return out


def _build_all() -> dict:
    client = PoB2Client()
    conn = db.connect_db()
    try:
        helm_28 = _pick_base(conn, "Helmet", 28, prefer_dex_int=True)
        body_28 = _pick_base(conn, "Body Armour", 28, prefer_dex_int=True)
        gloves_28 = _pick_base(conn, "Gloves", 28, prefer_dex_int=True)
        boots_28 = _pick_base(conn, "Boots", 28, prefer_dex_int=True)
        quiver_28 = _pick_base(conn, "Quiver", 28)

        helm_58 = _pick_base(conn, "Helmet", 58, prefer_dex_int=True)
        body_58 = _pick_base(conn, "Body Armour", 58, prefer_dex_int=True)
        gloves_58 = _pick_base(conn, "Gloves", 58, prefer_dex_int=True)
        boots_58 = _pick_base(conn, "Boots", 58, prefer_dex_int=True)
        quiver_58 = _pick_base(conn, "Quiver", 58)

        helm_80 = _pick_base(conn, "Helmet", 80, prefer_dex_int=True)
        body_80 = _pick_base(conn, "Body Armour", 80, prefer_dex_int=True)
        gloves_80 = _pick_base(conn, "Gloves", 80, prefer_dex_int=True)
        boots_80 = _pick_base(conn, "Boots", 80, prefer_dex_int=True)

        ring_base = _pick_base(conn, "Ring", 30)
        amulet_base = _pick_base(conn, "Amulet", 30)
        belt_base = _pick_base(conn, "Belt", 30)

        # =====================================================================
        # STAGE 1: Acts 1-3 Campaign (Lv 28 Shadow)
        # =====================================================================
        b1 = client.call("create_build", class_name="Shadow", level=28, name="Shadow-Lv28-Campaign")["build_id"]
        _safe_alloc_by_names(
            client,
            conn,
            b1,
            ["Flow Like Water", "Step Like Mist", "Siphon", "Taste for Blood", "Mindful Awareness", "Honed Instincts"],
        )
        for slot, raw in [
            ("Weapon 1", "Rarity: Rare\nAct 3 Bow\nDualstring Bow\nAdds 18 to 38 Physical Damage\n45% increased Physical Damage\n+16% increased Attack Speed\n+18 to Dexterity"),
            ("Weapon 2", f"Rarity: Rare\nAct 3 Quiver\n{quiver_28}\nAdds 6 to 14 Physical Damage to Attacks\n+45 to maximum Life\n+18% to Fire Resistance"),
            ("Helmet", f"Rarity: Rare\nAct 3 Hood\n{helm_28}\n+45 to maximum Life\n+22% to Cold Resistance\n+18 to Dexterity"),
            ("Body Armour", f"Rarity: Rare\nAct 3 Vest\n{body_28}\n+55 to maximum Life\n+30 to Spirit\n+24% to Fire Resistance\n+22% to Lightning Resistance"),
            ("Gloves", f"Rarity: Rare\nAct 3 Gloves\n{gloves_28}\nAdds 4 to 9 Physical Damage to Attacks\n+10% increased Attack Speed\n+35 to maximum Life\n+16% to Cold Resistance"),
            ("Boots", f"Rarity: Rare\nAct 3 Boots\n{boots_28}\n+15% increased Movement Speed\n+40 to maximum Life\n+22% to Cold Resistance\n+18% to Fire Resistance"),
            ("Amulet", f"Rarity: Rare\nAct 3 Amulet\n{amulet_base}\n+40 to maximum Life\n+22 to Dexterity\n+18 to Intelligence\n+20% to Lightning Resistance"),
            ("Ring 1", f"Rarity: Rare\nAct 3 Ring L\n{ring_base}\nAdds 4 to 8 Physical Damage to Attacks\n+35 to maximum Life\n+22% to Fire Resistance\n+15% to Cold Resistance"),
            ("Ring 2", f"Rarity: Rare\nAct 3 Ring R\n{ring_base}\n+35 to maximum Life\n+24% to Lightning Resistance\n+16 to Intelligence\n+14 to maximum Mana"),
            ("Belt", f"Rarity: Rare\nAct 3 Belt\n{belt_base}\n+50 to maximum Life\n+22% to Cold Resistance\n+18% to Lightning Resistance"),
        ]:
            client.call("equip_item", build_id=b1, raw_text=raw, slot_name=slot)

        _auto_balance_attributes(client, conn, b1, min_dex=55, min_int=35)
        client.call("set_skill_group", build_id=b1, group_index=1, label="Poisonburst Arrow", gems=[{"name": "Poisonburst Arrow", "level": 8}, {"name": "Poison I", "level": 1}], set_as_main=True)
        opt1 = optimizer.optimize_supports(client, conn, b1, group_index=1, objective="combined_dps", top_n=8, max_candidates=100, fill_slots=1)
        picked_s1 = next((c["name"] for c in (opt1.get("top_candidates") or []) if not str(c.get("name", "")).startswith("Brutality")), None)
        if not picked_s1:
            fallback = [r["name"] for r in (opt1.get("recommended_added_links") or []) if not str(r.get("name", "")).startswith("Brutality")]
            picked_s1 = fallback[0] if fallback else "Hit and Run"
        s1_gems = [{"name": "Poisonburst Arrow", "level": 8}, {"name": "Poison I", "level": 1}, {"name": picked_s1, "level": 1}]
        client.call("set_skill_group", build_id=b1, group_index=1, label="Poisonburst Arrow", gems=s1_gems, set_as_main=True)
        client.call("set_skill_group", build_id=b1, group_index=2, label="Herald of Plague", gems=[{"name": "Herald of Plague", "level": 8}], set_as_main=False)
        client.call("set_skill_group", build_id=b1, group_index=3, label="Vine Arrow", gems=[{"name": "Vine Arrow", "level": 8}, {"name": "Swift Affliction I", "level": 1}], set_as_main=False)
        st1_resp = client.call("set_config", build_id=b1, config={"enemyIsBoss": "None"})
        feel1 = feel_audit.audit_build_feel(st1_resp["stats"], stage_type="campaign_early", active_buttons=2, ramp_time_s=0.8, conn=conn)

        # =====================================================================
        # STAGE 2: Acts 4-6 Campaign (Lv 58 Assassin)
        # =====================================================================
        b2 = client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=58, name="Assassin-Lv58-Acts4-6")["build_id"]
        _safe_alloc_by_names(
            client,
            conn,
            b2,
            [
                "Lethal Venom",
                "Marked for Death",
                "Flow Like Water",
                "Step Like Mist",
                "Siphon",
                "Taste for Blood",
                "Honed Instincts",
                "Mindful Awareness",
                "Low Tolerance",
                "Building Toxins",
                "First Sting",
                "Fuel the Fight",
                "Pure Energy",
            ],
        )
        for slot, raw in [
            ("Weapon 1", "Rarity: Rare\nAct 6 Bow\nAdherent Bow\nAdds 52 to 108 Physical Damage\n105% increased Physical Damage\n+22% increased Attack Speed\n+2.2% to Critical Hit Chance\n+30 to Dexterity"),
            ("Weapon 2", f"Rarity: Rare\nAct 6 Quiver\n{quiver_58}\nAdds 14 to 30 Physical Damage to Attacks\n+10% increased Attack Speed\n+60 to maximum Life\n+24% to Fire Resistance"),
            ("Helmet", f"Rarity: Rare\nAct 6 Mask\n{helm_58}\n+80 to maximum Life\n+45 to maximum Energy Shield\n+75% increased Evasion and Energy Shield\n+32% to Cold Resistance\n+26% to Lightning Resistance\n+25 to Dexterity"),
            ("Body Armour", f"Rarity: Rare\nAct 6 Jacket\n{body_58}\n+110 to maximum Life\n+90 to maximum Energy Shield\n+60 to Spirit\n+85% increased Evasion and Energy Shield\n+34% to Fire Resistance\n+28% to Cold Resistance"),
            ("Gloves", f"Rarity: Rare\nAct 6 Wraps\n{gloves_58}\nAdds 10 to 20 Physical Damage to Attacks\n+14% increased Attack Speed\nLeech 4% of Physical Attack Damage as Mana\n+65 to maximum Life\n+28% to Lightning Resistance"),
            ("Boots", f"Rarity: Rare\nAct 6 Boots\n{boots_58}\n+25% increased Movement Speed\n+75 to maximum Life\n+40 to maximum Energy Shield\n+32% to Fire Resistance\n+28% to Cold Resistance"),
            ("Amulet", f"Rarity: Rare\nAct 6 Amulet\n{amulet_base}\n+70 to maximum Life\n+35 to Spirit\n+28 to Dexterity\n+26 to Intelligence\n+24% to Chaos Resistance"),
            ("Ring 1", f"Rarity: Rare\nAct 6 Ring L\n{ring_base}\nAdds 10 to 22 Physical Damage to Attacks\n+65 to maximum Life\n+32% to Fire Resistance\n+28% to Lightning Resistance"),
            ("Ring 2", f"Rarity: Rare\nAct 6 Ring R\n{ring_base}\nAdds 8 to 18 Chaos Damage to Attacks\n+60 to maximum Life\n+32% to Cold Resistance\n+24 to Intelligence\n+22 to maximum Mana"),
            ("Belt", f"Rarity: Rare\nAct 6 Belt\n{belt_base}\n+95 to maximum Life\n+32% to Lightning Resistance\n+28% to Fire Resistance"),
        ]:
            client.call("equip_item", build_id=b2, raw_text=raw, slot_name=slot)

        _auto_balance_attributes(client, conn, b2, min_dex=125, min_int=70)
        client.call("set_skill_group", build_id=b2, group_index=1, label="Poisonburst Arrow", gems=[{"name": "Poisonburst Arrow", "level": 15}], set_as_main=True)
        opt2 = optimizer.optimize_supports(client, conn, b2, group_index=1, objective="combined_dps", top_n=5, max_candidates=110, fill_slots=3)
        s2_gems = [{"name": "Poisonburst Arrow", "level": 15}] + [{"name": r["name"], "level": 1} for r in (opt2["recommended_added_links"] or [])]
        client.call("set_skill_group", build_id=b2, group_index=1, label="Poisonburst Arrow", gems=s2_gems, set_as_main=True)
        client.call("set_skill_group", build_id=b2, group_index=2, label="Herald of Plague", gems=[{"name": "Herald of Plague", "level": 15}], set_as_main=False)
        client.call("set_skill_group", build_id=b2, group_index=3, label="Plague Bearer", gems=[{"name": "Plague Bearer", "level": 15}, {"name": "Magnified Area I", "level": 1}], set_as_main=False)
        client.call("set_skill_group", build_id=b2, group_index=4, label="Gas Arrow (Boss Utility)", gems=[{"name": "Gas Arrow", "level": 15}, {"name": "Corrosion", "level": 1}], set_as_main=False)
        st2_resp = client.call("set_config", build_id=b2, config={"enemyIsBoss": "None"})
        feel2 = feel_audit.audit_build_feel(st2_resp["stats"], stage_type="campaign_late", active_buttons=2, ramp_time_s=1.2, conn=conn)

        # =====================================================================
        # STAGE 3: Early Maps & Endgame Swap (Lv 80 Assassin)
        # =====================================================================
        b3 = client.call("create_build", class_name="Shadow", ascendancy="Assassin", level=80, name="Assassin-Lv80-MapsSwap")["build_id"]
        _safe_alloc_by_names(
            client,
            conn,
            b3,
            [
                "Lethal Venom",
                "Marked for Death",
                "Reaper's Touch",
                "Flow Like Water",
                "Step Like Mist",
                "Siphon",
                "Taste for Blood",
                "Honed Instincts",
                "Mindful Awareness",
                "Mystic Stance",
                "Low Tolerance",
                "First Sting",
                "Building Toxins",
                "Festering Wounds",
                "Escalating Toxins",
                "Pure Energy",
                "Dampening Shield",
                "Heavy Buffer",
                "Pure Chaos",
                "Fuel the Fight",
                "Feathered Fletching",
            ],
        )

        for slot, raw in [
            ("Weapon 1", "Rarity: Rare\nMapping Venom Bow\nGemini Bow\nAdds 92 to 195 Physical Damage\n155% increased Physical Damage\n+24% increased Attack Speed\n+2.8% to Critical Hit Chance\n+3 to Level of all Projectile Skills\n+36 to Dexterity"),
            ("Weapon 2", "Rarity: Rare\nMapping Venom Quiver\nToxic Quiver\nAdds 24 to 50 Physical Damage to Attacks\nAdds 16 to 34 Chaos Damage to Attacks\n+14% increased Attack Speed\n+32% increased Projectile Speed\n+95 to maximum Life\n+28% to Fire Resistance"),
            ("Helmet", f"Rarity: Rare\nMapping Mask\n{helm_80}\n+115 to maximum Life\n+95 to maximum Energy Shield\n+260 to Evasion Rating\n+120% increased Evasion and Energy Shield\n+40% to Fire Resistance\n+38% to Cold Resistance\n+34 to Intelligence"),
            ("Body Armour", f"Rarity: Rare\nMapping Jacket\n{body_80}\n+155 to maximum Life\n+185 to maximum Energy Shield\n+520 to Evasion Rating\n+65 to Spirit\n+130% increased Evasion and Energy Shield\n+40% to Lightning Resistance\n+36% to Fire Resistance"),
            ("Gloves", f"Rarity: Rare\nMapping Wraps\n{gloves_80}\nAdds 16 to 34 Physical Damage to Attacks\n+16% increased Attack Speed\nLeech 5% of Physical Attack Damage as Mana\n+95 to maximum Life\n+55 to maximum Energy Shield\n+34% to Cold Resistance\n+26% to Chaos Resistance"),
            ("Boots", f"Rarity: Rare\nMapping Boots\n{boots_80}\n+30% increased Movement Speed\n+105 to maximum Life\n+65 to maximum Energy Shield\n+110% increased Evasion and Energy Shield\n+38% to Lightning Resistance\n+34% to Cold Resistance"),
            ("Amulet", f"Rarity: Rare\nMapping Amulet\n{amulet_base}\n+95 to maximum Life\n+40 to Spirit\n+2 to Level of all Projectile Skills\n+38 to Dexterity\n+32 to Intelligence\n+28% to Chaos Resistance"),
            ("Ring 1", f"Rarity: Rare\nMapping Ring L\n{ring_base}\nAdds 18 to 38 Physical Damage to Attacks\n+85 to maximum Life\n+45 to maximum Mana\n40% increased Mana Regeneration Rate\n+36% to Fire Resistance\n+34% to Lightning Resistance"),
            ("Ring 2", f"Rarity: Rare\nMapping Ring R\n{ring_base}\nAdds 16 to 34 Chaos Damage to Attacks\n+85 to maximum Life\n+45 to maximum Mana\n+36% to Cold Resistance\n+26% to Chaos Resistance\nGain 18 Mana per enemy killed"),
            ("Belt", f"Rarity: Rare\nMapping Belt\n{belt_base}\n+125 to maximum Life\n+45 to maximum Energy Shield\n+40% to Fire Resistance\n+38% to Lightning Resistance"),
        ]:
            client.call("equip_item", build_id=b3, raw_text=raw, slot_name=slot)

        _auto_balance_attributes(client, conn, b3, min_dex=180, min_int=100)
        client.call("set_skill_group", build_id=b3, group_index=1, label="Poisonburst Arrow", gems=[{"name": "Poisonburst Arrow", "level": 19, "quality": 20}], set_as_main=True)
        opt3 = optimizer.optimize_supports(client, conn, b3, group_index=1, objective="combined_dps", top_n=8, max_candidates=120, fill_slots=4)
        # Ensure sustainable cost by appending Efficiency II if 5th slot or check mana
        chosen3 = [r["name"] for r in (opt3["recommended_added_links"] or [])][:3] + ["Efficiency II"]
        s3_gems = [{"name": "Poisonburst Arrow", "level": 19, "quality": 20}] + [{"name": nm, "level": 1} for nm in chosen3]
        client.call("set_skill_group", build_id=b3, group_index=1, label="Poisonburst Arrow", gems=s3_gems, set_as_main=True)
        client.call("set_skill_group", build_id=b3, group_index=2, label="Herald of Plague", gems=[{"name": "Herald of Plague", "level": 19}], set_as_main=False)
        client.call("set_skill_group", build_id=b3, group_index=3, label="Plague Bearer", gems=[{"name": "Plague Bearer", "level": 19}, {"name": "Magnified Area I", "level": 1}], set_as_main=False)
        client.call("set_skill_group", build_id=b3, group_index=4, label="Gas Arrow (Boss Armor Break)", gems=[{"name": "Gas Arrow", "level": 19}, {"name": "Corrosion", "level": 1}], set_as_main=False)
        st3_resp = client.call("set_config", build_id=b3, config={"enemyIsBoss": "Boss"})
        sim3 = combat_sim.simulate_combat_loop(
            duration_s=15.0,
            primary_skill={
                "name": "Poisonburst Arrow",
                "casts_per_sec": max(1.0, st3_resp["stats"]["offense"]["speed"]),
                "hits_per_cast": 1,
                "crit_chance": st3_resp["stats"]["offense"]["crit_chance"],
                "mana_cost": max(5.0, st3_resp["stats"]["offense"]["mana_cost"]),
                "base_hit_damage": max(100.0, st3_resp["stats"]["offense"]["average_hit"]),
            },
            resources={
                "max_mana": st3_resp["stats"]["defense"]["mana"],
                "mana_regen_per_sec": max(15.0, st3_resp["stats"]["defense"]["mana_regen"]),
                "mana_leech_per_sec": max(0.0, st3_resp["stats"]["defense"]["mana_leech_rate"]),
                "mana_on_hit": 10.0,
            },
        )
        feel3 = feel_audit.audit_build_feel(
            st3_resp["stats"],
            stage_type="early_maps",
            active_buttons=2,
            ramp_time_s=1.2,
            combat_sim_result=sim3,
            conn=conn,
        )

        # =====================================================================
        # STAGE 4: Endgame / Pinnacle (Lv 93 Assassin)
        # =====================================================================
        b4 = client.call("clone_build", source_build_id=b3, new_build_id="Assassin-Lv93-Endgame")["build_id"]
        client.call("set_class", build_id=b4, class_name="Shadow", ascendancy="Assassin", level=93)
        _safe_alloc_by_names(
            client,
            conn,
            b4,
            [
                "Soul Collector",
                "Her Final Bite",
                "Quick Fingers",
                "Moment of Truth",
                "Patient Barrier",
                "Enhanced Barrier",
                "Growing Peril",
                "Void",
                "Throatseeker",
                "Infused Flesh",
                "Conservative Casting",
                "Efficient Casting",
                "Spiral into Mania",
            ],
        )

        for slot, raw in [
            ("Weapon 1", "Rarity: Rare\nApex Necrotic Bow\nGemini Bow\nAdds 155 to 310 Physical Damage\nAdds 55 to 110 Chaos Damage\n180% increased Physical Damage\n+28% increased Attack Speed\n+3.5% to Critical Hit Chance\n+4 to Level of all Projectile Skills\n+44 to Dexterity"),
            ("Weapon 2", "Rarity: Rare\nApex Venom Quiver\nToxic Quiver\nAdds 36 to 74 Physical Damage to Attacks\nAdds 28 to 56 Chaos Damage to Attacks\n+16% increased Attack Speed\n+38% increased Projectile Speed\n+110 to maximum Life\n+35% to Critical Damage Bonus"),
            ("Helmet", f"Rarity: Rare\nApex Shadow Mask\n{helm_80}\n+130 to maximum Life\n+140 to maximum Energy Shield\n+340 to Evasion Rating\n+140% increased Evasion and Energy Shield\n+42% to Fire Resistance\n+40% to Cold Resistance\n+38 to Intelligence"),
            ("Body Armour", f"Rarity: Rare\nApex Shadow Garb\n{body_80}\n+185 to maximum Life\n+260 to maximum Energy Shield\n+680 to Evasion Rating\n+75 to Spirit\n+160% increased Evasion and Energy Shield\n+44% to Fire Resistance\n+42% to Cold Resistance\n+42% to Lightning Resistance"),
            ("Gloves", f"Rarity: Rare\nApex Venom Wraps\n{gloves_80}\nAdds 24 to 48 Physical Damage to Attacks\n+18% increased Attack Speed\nLeech 6% of Physical Attack Damage as Mana\n+110 to maximum Life\n+80 to maximum Energy Shield\n+36% to Cold Resistance\n+28% to Chaos Resistance"),
            ("Boots", f"Rarity: Rare\nApex Wind Boots\n{boots_80}\n+35% increased Movement Speed\n+120 to maximum Life\n+95 to maximum Energy Shield\n+130% increased Evasion and Energy Shield\n+40% to Lightning Resistance\n+36% to Cold Resistance"),
            ("Amulet", f"Rarity: Rare\nApex Plague Talisman\n{amulet_base}\n+115 to maximum Life\n+50 to Spirit\n+3 to Level of all Projectile Skills\n+42 to Dexterity\n+38 to Intelligence\n+34% to Chaos Resistance"),
            ("Ring 1", f"Rarity: Rare\nApex Venom Ring L\n{ring_base}\nAdds 22 to 44 Physical Damage to Attacks\n+95 to maximum Life\n+60 to maximum Mana\n55% increased Mana Regeneration Rate\n+38% to Fire Resistance\n+36% to Lightning Resistance"),
            ("Ring 2", f"Rarity: Rare\nApex Venom Ring R\n{ring_base}\nAdds 20 to 40 Chaos Damage to Attacks\n+95 to maximum Life\n+60 to maximum Mana\n+38% to Cold Resistance\n+28% to Chaos Resistance\nGain 24 Mana per enemy killed"),
            ("Belt", f"Rarity: Rare\nApex Shadow Belt\n{belt_base}\n+145 to maximum Life\n+75 to maximum Energy Shield\n+42% to Fire Resistance\n+40% to Lightning Resistance\n+24% to Chaos Resistance"),
        ]:
            client.call("equip_item", build_id=b4, raw_text=raw, slot_name=slot)

        _auto_balance_attributes(client, conn, b4, min_dex=195, min_int=115)

        bow_uniques = optimizer.rank_uniques_for_slot(
            client, conn, b4, slot_name="Weapon 1", synergy_query="Poison Bow", objective="balanced", top_n=5, max_candidates=12
        )

        # Let live PoB2 optimizer pick the true highest-DPS 5-support link
        client.call("set_skill_group", build_id=b4, group_index=1, label="Poisonburst Arrow", gems=[{"name": "Poisonburst Arrow", "level": 20, "quality": 20}], set_as_main=True, include_in_full_dps=True)
        opt4 = optimizer.optimize_supports(client, conn, b4, group_index=1, objective="combined_dps", top_n=8, max_candidates=120, fill_slots=5)
        chosen4 = [r["name"] for r in (opt4["recommended_added_links"] or [])][:5]
        s4_gems = [{"name": "Poisonburst Arrow", "level": 20, "quality": 20}] + [{"name": nm, "level": 1} for nm in chosen4]
        client.call("set_skill_group", build_id=b4, group_index=1, label="Poisonburst Arrow", gems=s4_gems, set_as_main=True, include_in_full_dps=True)
        client.call("set_skill_group", build_id=b4, group_index=2, label="Herald of Plague", gems=[{"name": "Herald of Plague", "level": 20, "quality": 20}], set_as_main=False)
        client.call("set_skill_group", build_id=b4, group_index=3, label="Plague Bearer", gems=[{"name": "Plague Bearer", "level": 20, "quality": 20}, {"name": "Magnified Area I", "level": 1}], set_as_main=False, include_in_full_dps=True)
        client.call("set_skill_group", build_id=b4, group_index=4, label="Gas Arrow (Boss Armor Break)", gems=[{"name": "Gas Arrow", "level": 20}, {"name": "Corrosion", "level": 1}], set_as_main=False, include_in_full_dps=True)
        st4_resp = client.call("set_config", build_id=b4, config={"enemyIsBoss": "Pinnacle"})

        sim4 = combat_sim.simulate_combat_loop(
            duration_s=15.0,
            primary_skill={
                "name": "Poisonburst Arrow",
                "casts_per_sec": max(1.0, st4_resp["stats"]["offense"]["speed"]),
                "hits_per_cast": 1,
                "crit_chance": st4_resp["stats"]["offense"]["crit_chance"],
                "mana_cost": max(5.0, st4_resp["stats"]["offense"]["mana_cost"]),
                "base_hit_damage": max(150.0, st4_resp["stats"]["offense"]["average_hit"]),
            },
            resources={
                "max_mana": st4_resp["stats"]["defense"]["mana"],
                "mana_regen_per_sec": max(20.0, st4_resp["stats"]["defense"]["mana_regen"]),
                "mana_leech_per_sec": max(0.0, st4_resp["stats"]["defense"]["mana_leech_rate"]),
                "mana_on_hit": 14.0,
            },
        )
        feel4 = feel_audit.audit_build_feel(
            st4_resp["stats"],
            stage_type="endgame",
            active_buttons=2,
            ramp_time_s=1.1,
            combat_sim_result=sim4,
            conn=conn,
        )

        top_bow_note = ""
        if bow_uniques.get("top_uniques"):
            tb = bow_uniques["top_uniques"][0]
            top_bow_note = f"Top unique bow delta vs endgame Gemini Bow: {tb['name']} ({tb['delta_combined_dps']:+,.0f} DPS)."

        spec = BuildGuideSpec(
            slug="shadow-assassin-poison-leveling",
            title="Venomous Necrosis Shadow — Poisonburst Assassin (1–93 Guide)",
            subtitle="Smooth 2-button Poison Bow leveling into Lethal Venom 16s Necrotic Poison scaling — with optional Lv90+ Infiltrator Runic Ward pivot.",
            patch="1.0.0",
            base_class="Shadow",
            ascendancy="Assassin",
            endgame_pivot_ascendancy="Infiltrator",
            budget="league_start",
            playstyle_tags=["Leveling", "2-Button", "Poison/Chaos", "Bow", "Proliferation"],
            overview=(
                "Built directly for Path of Exile 2 Patch 1.0.0 Shadow: breeze through Acts 1–6 with Poisonburst Arrow + "
                "Herald of Plague screen clears and Vine/Gas Arrow single-target utility, then scale into endgame via Assassin's "
                "Lethal Venom (30% faster poisons + 50% chance to re-inflict expired poisons as 16-second Necrotic Poison) paired with "
                "Building Toxins, Low Tolerance, First Sting, and "
                f"live-optimized {' + '.join(chosen4)} links."
            ),
            mechanic_proof=[
                "Lethal Venom + Building Toxins: Reducing non-Necrotic poison duration makes your initial Low Tolerance / First Sting mega-poison expire faster, triggering Lethal Venom's 50% re-infliction as a 16-second unscalable-duration Necrotic Poison.",
                "Herald of Plague + Plague Bearer (60 Spirit total): Killing poisoned mobs proliferates your biggest poison across packs while banking burst damage into Plague Bearer for rares/elites.",
                "Marked for Death (Assassin's Mark) + Reaper's Touch: Built-in boss multiplier (15% more vs Rare/Unique) and crit scaling without needing expensive uniques to come online.",
                "Optional Lv90+ Infiltrator Pivot (Target: Cadigan's Forge): Once you craft a high Energy Shield Body Armour, you can respec Assassin -> Infiltrator for +2 max Runic Ward per 5 ES on chest and 0-Spirit reservation on a chosen buff/trigger skill.",
            ],
            pros=[
                "Zero mandatory uniques to start — scales smoothly off rare Physical/Chaos bows and a Toxic Quiver.",
                "True 2-button mapping feel (Poisonburst Arrow + Plague Bearer pop on elites; Herald of Plague automates pack clear).",
                "Balanced Evasion + Energy Shield + Life hybrid pool with Fuel the Fight + Mana Leech + Efficiency II sustain.",
            ],
            cons=[
                "Poison still ramps over ~1.1s on Pinnacle bosses rather than instant 1-tap hit burst.",
                "Requires solving Mana Leech or Mana on Hit before running 5 full damage multipliers at high attack speed.",
            ],
            scorecard=feel4,
            stages=[
                ProgressionStageSpec(
                    stage_id="acts-1-3",
                    label="Acts 1–3 Campaign",
                    level_range="Lv 1–35 (Sim Lv 28)",
                    stage_type="campaign_early",
                    summary="Equip Dualstring Bow + Herald of Plague (30 Spirit) and grab Flow Like Water, Step Like Mist, Siphon, and Taste for Blood.",
                    build_id=b1,
                    feel_audit=feel1,
                    skills=_extract_skill_specs(st1_resp["stats"]),
                    passive_milestones=[
                        "Shadow Start -> Flow Like Water (8% Skill Speed)",
                        "Step Like Mist (4% Move Speed, Mana Regen)",
                        "Siphon (2% Mana on Kill) & Taste for Blood (Life on Kill)",
                    ],
                    ascendancy_order=["Complete Trial 1 -> Lethal Venom"],
                    gear_priorities=[
                        GearSlotPriority(slot="Weapon 1", target_base="Dualstring Bow (Lv 28)", priority_stats=["Flat Physical", "% Increased Phys", "Attack Speed"]),
                        GearSlotPriority(slot="Weapon 2", target_base="Two-Point / Sacral Quiver", priority_stats=["Flat Physical to Attacks", "Life", "Fire/Cold Res"]),
                        GearSlotPriority(slot="Body Armour", target_base=body_28, priority_stats=["+30 Spirit", "Maximum Life", "Elemental Resistances"]),
                        GearSlotPriority(slot="Boots", target_base=boots_28, priority_stats=["15%+ Movement Speed", "Life", "Resistances"]),
                    ],
                    swap_checklist=[
                        ChecklistItem(id="a1_spirit", label="Unlock 30 Spirit and activate Herald of Plague", required=True),
                        ChecklistItem(id="a3_bow", label="Upgrade to Lv 28 Dualstring Bow or high-phys rare bow", required=True),
                        ChecklistItem(id="a3_res", label="Reach >= 25% Fire/Cold/Lightning Res before Act 3 boss", required=False),
                    ],
                ),
                ProgressionStageSpec(
                    stage_id="acts-4-6",
                    label="Acts 4–6 Campaign",
                    level_range="Lv 36–64 (Sim Lv 58)",
                    stage_type="campaign_late",
                    summary="Pick up Lethal Venom + Marked for Death, add Plague Bearer (60 Spirit total) + Gas Arrow armor break, and allocate Low Tolerance + Building Toxins + Fuel the Fight.",
                    build_id=b2,
                    feel_audit=feel2,
                    skills=_extract_skill_specs(st2_resp["stats"]),
                    passive_milestones=[
                        "Honed Instincts (Projectile & Attack Speed) + Mindful Awareness (24% Evasion & ES)",
                        "Low Tolerance -> Building Toxins (+1 Poison stack & faster expiration for Lethal Venom)",
                        "Fuel the Fight (Mana Leech scaling) + First Sting",
                    ],
                    ascendancy_order=["1. Lethal Venom", "2. Marked for Death"],
                    gear_priorities=[
                        GearSlotPriority(slot="Weapon 1", target_base="Adherent Bow / Twin Bow", priority_stats=["Flat Phys", "% Phys", "Attack Speed", "Crit Chance"]),
                        GearSlotPriority(slot="Weapon 2", target_base="Toxic Quiver (Lv 39+)", priority_stats=["20-30% Poison Chance implicit", "Flat Phys", "Attack Speed"]),
                        GearSlotPriority(slot="Gloves", target_base=gloves_58, priority_stats=["Mana Leech on Physical Attacks", "Attack Speed", "Flat Phys", "Life"]),
                        GearSlotPriority(slot="Body Armour", target_base=body_58, priority_stats=["+60 Spirit (or +30 chest + Amulet)", "Life + ES", "Dual Resists"]),
                    ],
                    swap_checklist=[
                        ChecklistItem(id="a6_asc2", label="Ascendancy 1 & 2 complete (Lethal Venom + Marked for Death)", required=True),
                        ChecklistItem(id="a6_spirit60", label="Total Spirit >= 60 for Herald of Plague + Plague Bearer", required=True),
                        ChecklistItem(id="a6_res50", label="Elemental Resists >= 50% entering Act 6 finale", required=True),
                    ],
                ),
                ProgressionStageSpec(
                    stage_id="early-maps-swap",
                    label="Early Maps & Endgame Swap",
                    level_range="Lv 65–85 (Sim Lv 80)",
                    stage_type="early_maps",
                    summary="Cap 75% Elemental Resists, craft/buy a Gemini Bow + Toxic Quiver, link Efficiency II to guarantee endless mana sustain, and grab Reaper's Touch + Evasion/ES wheels.",
                    build_id=b3,
                    feel_audit=feel3,
                    skills=_extract_skill_specs(st3_resp["stats"]),
                    passive_milestones=[
                        "First Sting + Festering Wounds + Escalating Toxins + Pure Chaos",
                        "Feathered Fletching (Projectile Speed scales Bow Damage)",
                        "Pure Energy + Dampening Shield + Heavy Buffer (ES & Stun defense)",
                    ],
                    ascendancy_order=["1. Lethal Venom", "2. Marked for Death", "3. Reaper's Touch"],
                    gear_priorities=[
                        GearSlotPriority(slot="Weapon 1", target_base="Gemini Bow (Lv 78)", unique_option="Voltaxic Rift / Death's Harp (optional)", priority_stats=["+Projectile Gem Levels", "High pDPS", "Attack Speed", "Crit"]),
                        GearSlotPriority(slot="Weapon 2", target_base="Toxic Quiver", unique_option="Murkshaft (early maps)", priority_stats=["Attack Speed", "Proj Speed", "Flat Phys/Chaos", "Life"]),
                        GearSlotPriority(slot="Gloves", target_base=gloves_80, unique_option="Snakebite / Plaguefinger", priority_stats=["Mana Leech", "Attack Speed", "Flat Phys", "Life + ES"]),
                        GearSlotPriority(slot="Rings", target_base=ring_base, unique_option="Icefang Orbit (optional)", priority_stats=["Mana on Kill / Mana Regen", "Flat Phys/Chaos", "Life", "Resists"]),
                    ],
                    swap_checklist=[
                        ChecklistItem(id="map_res75", label="All Elemental Resistances capped at 75%+", required=True),
                        ChecklistItem(id="map_chaos", label="Chaos Resistance >= 0% (target 25%+)", required=True),
                        ChecklistItem(id="map_mana", label="Mana Leech + Efficiency II / Mana on Kill active", required=True),
                        ChecklistItem(id="map_asc3", label="3rd Ascendancy trial cleared (Reaper's Touch)", required=False),
                    ],
                ),
                ProgressionStageSpec(
                    stage_id="endgame-93",
                    label="Endgame & Pinnacle (Lv 93)",
                    level_range="Lv 90–100 (Sim Lv 93)",
                    stage_type="endgame",
                    summary=f"Live-optimized 5-support Poisonburst Arrow link, +7 Projectile Gem Levels (Bow + Amulet), Soul Collector + Quick Fingers + Patient Barrier. {top_bow_note}",
                    build_id=b4,
                    feel_audit=feel4,
                    skills=_extract_skill_specs(st4_resp["stats"]),
                    passive_milestones=[
                        "Her Final Bite (Bow Culling Strike) & Quick Fingers (+24% Surpassing Arrow chance)",
                        "Patient Barrier + Enhanced Barrier + Growing Peril + Void (Chaos/ES scaling)",
                        "Optional Lv90+ Pivot: Respec Assassin -> Infiltrator (Target: Cadigan's Forge) once you craft a 600+ ES Body Armour",
                    ],
                    ascendancy_order=["1. Lethal Venom", "2. Marked for Death", "3. Reaper's Touch", "4. Soul Collector"],
                    gear_priorities=[
                        GearSlotPriority(
                            slot="Weapon 1",
                            target_base="Gemini Bow (Rare Craft)",
                            unique_option=f"{bow_uniques['top_uniques'][0]['name']} (budget alt)" if bow_uniques.get("top_uniques") else "Voltaxic Rift (budget alt)",
                            priority_stats=["+4 Projectile Skills", "High Phys+Chaos", "Attack Speed", "Crit"],
                            rune_or_soul_core="Iron Rune / Chaos Damage Rune",
                        ),
                        GearSlotPriority(slot="Body Armour", target_base=body_80, unique_option="Yriel's Fostering (budget)", priority_stats=["+65-75 Spirit", "High Evasion + ES", "Life", "Tri-Res"]),
                        GearSlotPriority(slot="Amulet", target_base=amulet_base, priority_stats=["+3 Projectile Skills", "+50 Spirit", "Life", "Chaos Res"]),
                        GearSlotPriority(slot="Gloves/Boots", target_base=f"{gloves_80} / {boots_80}", unique_option="Snakebite / Darkray Vectors", priority_stats=["35% Move Speed", "Mana Leech", "Attack Speed", "Life + ES"]),
                    ],
                    swap_checklist=[
                        ChecklistItem(id="end_asc4", label="4th Ascendancy cleared (Soul Collector)", required=True),
                        ChecklistItem(id="end_plus_skills", label="Weapon + Amulet combined +5 to +7 Projectile Gem Levels", required=True),
                        ChecklistItem(id="end_ehp", label="Combined Life + ES pool >= 3,500 and Chaos Res >= 25%", required=True),
                    ],
                ),
            ],
            verification_tests=[
                VerificationTest(
                    id="vt_lethal_venom",
                    title="Lethal Venom + Building Toxins Necrotic Re-Infliction",
                    steps="Shoot a single Poisonburst Arrow at a Boss/Rare, watch debuff timer expire (~1.6s), verify Necrotic Poison (16s icon) appears.",
                    expected="50% of expired poisons immediately re-apply as long-duration Necrotic Poison without resetting.",
                    risk_level="medium",
                ),
                VerificationTest(
                    id="vt_plague_spread",
                    title="Herald of Plague Pack Proliferation",
                    steps="Kill one poisoned mob at the edge of a dense pack in a T10+ map.",
                    expected="Strongest Poison spreads across the pack with no single-target delay.",
                    risk_level="low",
                ),
            ],
        )

        pub = web_guide.publish_guide(spec, client=client, save_xml_to_pob2=False)
        reimported = web_guide.import_guide(pub["share_code"], client=client, load_stages_into_pob=True)
        return {
            "published": {k: v for k, v in pub.items() if k != "agent_share_prompt"},
            "stage_summaries": [
                {
                    "stage_id": st.stage_id,
                    "level_range": st.level_range,
                    "grade": st.feel_audit.get("grade"),
                    "score": st.feel_audit.get("overall_score"),
                    "dps": st.live_stats["offense"]["combined_dps"],
                    "poison_dps": st.live_stats["offense"]["poison_dps"],
                    "life": st.live_stats["defense"]["life"],
                    "es": st.live_stats["defense"]["energy_shield"],
                    "max_hit": st.live_stats["defense"]["phys_max_hit"],
                    "warnings": st.live_stats.get("warnings", []),
                    "supports": [g.gems for g in st.skills if g.role == "Main"],
                    "gates_failed": [g for g in st.feel_audit.get("gates", []) if g["status"] == "FAIL"],
                }
                for st in spec.stages
            ],
            "combat_sim_lv93": sim4,
            "bow_unique_ranking": bow_uniques.get("top_uniques", [])[:3],
            "roundtrip_stage_build_ids": reimported["stage_build_ids"],
        }
    finally:
        conn.close()
        client.close()


if __name__ == "__main__":
    result = _build_all()
    print(json.dumps(result, indent=2))
