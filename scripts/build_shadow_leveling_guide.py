"""Publish the Shadow (Assassin) Poisonburst Arrow guide from its four saved PoB2 builds.

The builds live in the published guide itself, so this script only measures them and writes the text around them.
Change a build by replacing that stage's `pob_code` in docs/guides/<slug>.guide.json, then run this again.
"""

from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from poe2_mcp import web_guide  # noqa: E402
from poe2_mcp.guide_schema import BuildGuideSpec  # noqa: E402
from poe2_mcp.pob_client import PoB2Client  # noqa: E402
from poe2_mcp.pob_codec import decode_pob_code  # noqa: E402

SLUG = "shadow-assassin-poison-leveling"
SOURCE = ROOT / "docs" / "guides" / f"{SLUG}.guide.json"
MAIN = "Poisonburst Arrow"
ENEMY = {"None": "Normal enemy", "Boss": "Map boss", "Pinnacle": "Pinnacle boss"}
LATER = ["acts-4-6", "early-maps-swap", "endgame-93"]  # stages with Assassin points and persistent buffs
WITHER_STACKS = 4  # Withering Presence adds one 6-second stack about every 1.4-1.5 seconds.
_SLOTS = {
    "Weapon 1": "Bow", "Weapon 2": "Quiver", "Helmet": "Helmet", "Body Armour": "Body Armour", "Gloves": "Gloves",
    "Boots": "Boots", "Amulet": "Amulet", "Ring 1": "Ring 1", "Ring 2": "Ring 2", "Belt": "Belt",
}
_NOT_A_MOD_RE = re.compile(r"^(?:Evasion|Energy Shield|Runic Ward|Armour|LevelReq|Unique ID|Quality|Item Level|Charm Slots|Sockets|Rune|Implicits):")


def measure(client: PoB2Client, code: str, bid: str) -> dict[str, Any]:
    """The saved build, plus the poison the burst adds, which PoB2 keeps in a second part of the skill."""
    stats = client.call("import_build", code_or_xml=code, name=bid, build_id=bid)["stats"]
    if stats["warnings"]:
        raise SystemExit(f"{bid} has PoB2 warnings: {stats['warnings']}")
    group = next(g for g in stats["skills"] if g["is_main"])
    gems = [{"name": g["name"], "level": g["level"], "quality": g["quality"]} for g in group["gems"]]
    gems[0]["stat_set_index"] = 2
    temp = client.call("clone_build", source_build_id=bid)["build_id"]
    client.call("set_skill_group", build_id=temp, group_index=group["index"], gems=gems, set_as_main=True)

    def poison(count: int, wither: int = 0) -> float:
        config = {"conditionEnemyPoisoned": True, "multiplierPoisonOnEnemy": count, "multiplierWitheredStackCount": wither}
        return float(client.call("set_config", build_id=temp, config=config)["stats"]["offense"]["poison_dps"])

    out = {
        "stats": stats, "links": [g["name"] for g in group["gems"]], "hit": float(stats["offense"]["combined_dps"]),
        "one": poison(1), # Lethal Venom allows one normal poison. The Necrotic Poison comes on top and is worth one more average poison.
        "two_withered": 2 * poison(1, WITHER_STACKS),
    }
    client.call("delete_session", build_id=temp)
    return out


def gear_rows(code: str) -> list[dict[str, Any]]:
    """What the saved build wears, as base plus the modifiers to look for."""
    root = ET.fromstring(decode_pob_code(code, allow_remote=False))
    texts = {i.get("id"): "".join(i.itertext()) for i in root.iterfind("Items/Item")}
    rows = []
    for slot in root.iterfind("Items/ItemSet[1]/Slot"):
        label = _SLOTS.get(slot.get("name", ""))
        lines = [ln.strip() for ln in texts.get(slot.get("itemId"), "").splitlines() if ln.strip()]
        if not label or len(lines) < 3:
            continue
        start = next(i for i, ln in enumerate(lines) if ln.startswith("Implicits:"))
        rolled = start + 1 + int(lines[start].split()[1])
        anoint = [re.sub(r"^\{.*?\}Allocates ", "Anoint: ", ln) for ln in lines[start + 1 : rolled] if "Allocates " in ln]
        mods = anoint + [ln for ln in lines[rolled:] if not _NOT_A_MOD_RE.match(ln)]
        rows.append({"slot": label, "target_base": lines[2], "priority_stats": mods})
    order = list(_SLOTS.values())
    return sorted(rows, key=lambda r: order.index(r["slot"]))


def profiles(m: dict[str, Any], enemy: str, necrotic: bool) -> dict[str, Any]:
    links = "Arrow hit {:,.0f} + poison {:,.0f}, both measured in Path of Building"
    common = {"skill": MAIN, "enemy": ENEMY[enemy]}
    near = ["Enemy 5 metres away"] if necrotic else []
    out: dict[str, Any] = {
        "ordinary": {
            **common, "dps": round(m["hit"] + m["one"]), "variant": "Arrow hit and one poison",
            "assumptions": ["One average poison on the target", "First-hit bonuses left out", *near],
            "method": links.format(m["hit"], m["one"]),
        }
    }
    if necrotic:
        out["buffed"] = {
            **common, "dps": round(m["hit"] + m["two_withered"]), "variant": "Arrow hit, fresh poison and Necrotic Poison",
            "assumptions": ["Lethal Venom has left a Necrotic Poison next to the fresh one", f"{WITHER_STACKS} Withered from Withering Presence", *near],
            "method": links.format(m["hit"], m["two_withered"]) + ". Estimate: PoB2 does not model Necrotic Poison, so it is counted as a second average poison",
        }
        out["rotation"] = {
            **common, "dps": None, "variant": "With Plague Bearer and Gas Arrow", "assumptions": [],
            "method": "Not modeled: Path of Building cannot calculate Plague Bearer's stored burst or the Necrotic Poison it leaves. Expect more than the ordinary figure.",
        }
    return out


UPKEEP = [
    {"mechanic": "Necrotic Poison", "source": "Lethal Venom (Assassin)", "action": "Keep hitting the target with Poisonburst Arrow. Half of your normal poisons come back as a 16-second Necrotic Poison when they run out.", "when": "Builds up in the first few seconds of a boss fight"},
    {"mechanic": "Withered", "source": "Withering Presence (30 Spirit)", "action": "Stay near the boss. The aura adds a stack about every 1.5 seconds.", "when": "Automatic while the enemy is in your Presence"},
]
GAPS = {
    "Poison": {"mechanic": "Poison (Necrotic)", "effect": "Half of your normal poisons come back as a 16-second Necrotic Poison. These do not count towards the poison limit, so several can run at once.",
               "handled": "Counted as one extra average poison. A long boss fight usually has more, so real damage is higher.", "counted_in": "buffed"},
    "Critical Hits": {"mechanic": "Critical Hits (Critical Weakness)", "effect": "Assassin's Mark adds up to +10% Critical Hit Chance on the target for 8 seconds.",
                      "handled": "Use the mark on Rares and bosses.", "counted_in": "none"},
    "Extra hits": {"mechanic": "Extra hits (bow arrows)", "effect": "The bow has a 50% chance to fire one more arrow.",
                   "handled": "It mostly helps with packs.", "counted_in": "none"},
    "Damage": {"mechanic": "Damage (Weak Points)", "effect": "16% increased Damage for 8 seconds after you poison something. The Impale half of the passive does nothing here.",
               "handled": "Real damage is slightly higher than shown.", "counted_in": "none"},
    "Armour Break": {"mechanic": "Armour Break", "effect": "Corrosion on Gas Arrow breaks Armour, so the arrow hit itself gets stronger.",
                     "handled": "Keep the cloud on Rares and bosses.", "counted_in": "none"},
}
STAGE_GAPS = {
    "acts-1-3": ["Extra hits", "Damage"], "acts-4-6": ["Poison", "Critical Hits", "Armour Break", "Damage"],
    "early-maps-swap": ["Poison", "Critical Hits", "Extra hits", "Armour Break", "Damage"],
    "endgame-93": ["Poison", "Critical Hits", "Extra hits", "Armour Break", "Damage"],
}
BUFFS = [
    {"label": "Withering Presence", "gems": ["Withering Presence"], "spirit_cost": 30, "role": "Persistent Spirit", "notes": "Withers nearby enemies, so your poisons deal more damage."},
    {"label": "Ghost Dance", "gems": ["Ghost Dance"], "spirit_cost": 30, "role": "Persistent Spirit", "notes": "Getting hit gives back Energy Shield based on your Evasion."},
    {"label": "Wind Dancer", "gems": ["Wind Dancer"], "spirit_cost": 30, "role": "Persistent Spirit", "notes": "More Evasion until you are hit."},
]


def gaps(m: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    necrotic = {"adds": round(m["two_withered"] / 2)}  # the second of the two average poisons
    return [GAPS[name] | (necrotic if GAPS[name]["counted_in"] == "buffed" else {}) for name in STAGE_GAPS[stage]]


def skills(m: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    early = stage == "acts-1-3"
    rows = [
        {"label": MAIN, "gems": m["links"], "role": "Main", "notes": "Every shot poisons the area around the target, with no Poison support needed."},
        {"label": "Herald of Plague", "gems": ["Herald of Plague"], "spirit_cost": 30, "role": "Persistent Spirit", "notes": "Kills spread their poison to the rest of the pack."},
    ]
    if early:
        rows.append({"label": "Vine Arrow", "gems": ["Vine Arrow", "Swift Affliction I"], "role": "Utility", "notes": "Holds Rares and bosses in place."})
        return rows
    rows += [
        {"label": "Plague Bearer", "gems": ["Plague Bearer", "Magnified Area I"], "spirit_cost": 30, "role": "Persistent Spirit", "notes": "Fills up from your poison damage. Press it to unload on a Rare or boss."},
        *(BUFFS if stage != "acts-4-6" else BUFFS[:2]),  # Wind Dancer needs the later Spirit quest
        {"label": "Gas Arrow", "gems": ["Gas Arrow", "Corrosion"], "role": "Utility", "notes": "The cloud applies Necrotic Poison, and Corrosion breaks Armour."},
        {"label": "Assassin's Mark", "gems": ["Assassin's Mark"], "role": "Utility", "notes": "Comes from Marked for Death. You do not cut this gem."},
    ]
    return rows


STEPS = {
    "acts-1-3": [
        {"id": "a1", "level": "Lv 1-5", "headline": "Cut Poisonburst Arrow and shoot packs", "gem_levels": {MAIN: 1}, "gear_bases": ["Crude Bow"],
         "gear_or_vendor_tip": "Poisonburst Arrow needs a bow. Pick up the first one that drops, or buy one from a vendor in the first town. Use your starting weapon until then.",
         "combat_tip": "Shoot the middle of the pack. The burst poisons everything around the target."},
        {"id": "a2", "level": "Lv 6-13", "headline": "Add Vine Arrow for tougher enemies", "gem_levels": {MAIN: 3, "Vine Arrow": 3, "Fire Attunement": 1}, "gear_bases": ["Shortbow"],
         "passive_tip": "Path to Nimble Hands, then Concussive Attack."},
        {"id": "a3", "level": "Lv 14-25", "headline": "Second support and a better bow", "gem_levels": {MAIN: 5, "Vine Arrow": 5, "Heavy Projectiles I": 1}, "gear_bases": ["Warden Bow"],
         "gear_or_vendor_tip": "Check vendors for a bow with added Physical Damage after each level-up.", "passive_tip": "Mindful Awareness, Careful Planning, then Blinding Strike."},
        {"id": "a4", "level": "Lv 26-35", "headline": "Herald of Plague makes packs melt", "gem_levels": {MAIN: 8, "Herald of Plague": 8, "Vine Arrow": 8}, "gear_bases": ["Recurve Bow"],
         "passive_tip": "Agile Succession, Shimmering, then Clean Shot.", "gear_or_vendor_tip": "Switch to a Dualstring Bow at level 28."},
    ],
    "acts-4-6": [
        {"id": "b1", "level": "Lv 36-51", "headline": "Lethal Venom, Plague Bearer and Gas Arrow", "gem_levels": {MAIN: 10, "Herald of Plague": 10, "Plague Bearer": 10, "Gas Arrow": 10, "Withering Presence": 10, "Chaos Attunement": 1}, "gear_bases": ["Dualstring Bow", "Two-Point Quiver"],
         "passive_tip": "Master Fletching, then Subterfuge Mask. Skip Stacking Toxins nearby: with Lethal Venom its extra poison never lands, and it makes your poison 20% weaker."},
        {"id": "b2", "level": "Lv 52-64", "headline": "Fill your Spirit and cap resistances", "gem_levels": {MAIN: 13, "Ghost Dance": 13, "Projectile Acceleration": 1, "Deliberation": 1}, "gear_bases": ["Dualstring Bow", "Two-Point Quiver"],
         "passive_tip": "Escape Velocity, Maiming Strike, then Honed Instincts.",
         "gear_or_vendor_tip": "Get Mana Leech on your gloves. Take an Adherent Bow at level 59."},
    ],
}
MILESTONES = {
    "acts-1-3": ["Nimble Hands and Concussive Attack (speed and damage)", "Mindful Awareness and Careful Planning (defence and speed)", "Blinding Strike and Agile Succession (damage and Attack Speed)", "Shimmering and Clean Shot"],
    "acts-4-6": ["Master Fletching (stronger quiver)", "Subterfuge Mask (Evasion from your helmet)", "Poison Damage (stronger poison) instead of Stacking Toxins", "Escape Velocity, Maiming Strike and Honed Instincts"],
    "early-maps-swap": ["Feathered Fletching (projectile speed becomes bow damage)", "Sniper and Honed Blade (bosses)", "Wrapped Quiver and Material Solidification", "Assassinate (Critical Damage, and Mana when a Critical Hit kills)"],
    "endgame-93": ["First Principle of the Hollow (Evasion, Energy Shield and Resistances)", "Crippling Toxins (stronger poison)", "Bow Critical Damage and Critical Damage", "Nothing to refund: every stage builds on the one before"],
}
ASCENDANCY = ["1. Lethal Venom", "2. Marked for Death", "3. Reaper's Touch", "4. Soul Collector"]
STAGES = [
    ("acts-1-3", "Acts 1-3", "Lv 1-35", "campaign_early", "None", 0),
    ("acts-4-6", "Acts 4-6", "Lv 36-64", "campaign_late", "None", 2),
    ("early-maps-swap", "Early Maps", "Lv 65-85", "early_maps", "Boss", 3),
    ("endgame-93", "Endgame", "Lv 86-100", "endgame", "Pinnacle", 4),
]
UPGRADES = {
    "early-maps-swap": ["Bow first: +3 Projectile Skills and high Physical Damage", "Quiver: 32% Projectile Speed. Feathered Fletching turns it into damage", "+2 Projectile Skills on the amulet", "Chaos Resistance to 75%"],
    "endgame-93": ["Anoint your amulet with Chakra of Thought (Fear, Disgust and Guilt): about 6% more damage and you survive slightly bigger hits", "+4 Projectile Skills bow", "+3 Projectile Skills amulet", "+1 Projectile Skills quiver", "Chest with Evasion and Energy Shield. The Spirit you needed in early maps now comes from your amulet, so skip Spirit here"],
}


def checklist(stage: str) -> list[dict[str, Any]]:
    rows = {
        "acts-1-3": [("Herald of Plague active (30 Spirit)", True), ("Dualstring Bow at level 28", True), ("30% or more Fire, Cold and Lightning Resistance (the example gear only has 20% Fire, so fix that one first)", False)],
        "acts-4-6": [("Lethal Venom and Marked for Death taken", True), ("120 Spirit for four persistent buffs", True), ("Mana Leech on gloves", True), ("Elemental Resistances close to 75%", True)],
        "early-maps-swap": [("75% Fire, Cold and Lightning Resistance", True), ("Efficiency II linked, so Mana holds", True), ("Reaper's Touch taken", True), ("12 Strength for Brutality II", True)],
        "endgame-93": [("Soul Collector taken", True), ("+8 Projectile Skills from bow, amulet and quiver", True), ("75% Chaos Resistance", True)],
    }[stage]
    return [{"id": f"{stage}-{i}", "label": label, "required": need} for i, (label, need) in enumerate(rows, 1)]


def build_spec(codes: dict[str, str], data: dict[str, dict[str, Any]]) -> BuildGuideSpec:
    stages = []
    for sid, label, levels, kind, enemy, trials in STAGES:
        m = data[sid]
        d, char = m["stats"]["defense"], m["stats"]["character"]
        prof = profiles(m, enemy, necrotic=trials > 0)
        pool = f"{(d['life'] + d['energy_shield']):,.0f} Life + Energy Shield"
        summary = f"Build shown at level {char['level']}. " + {
            "acts-1-3": "One button: Poisonburst Arrow. Herald of Plague at level 26 spreads the poison for you.",
            "acts-4-6": f"Lethal Venom adds lasting Necrotic Poison. Four persistent buffs fit into 120 Spirit. {pool}.",
            "early-maps-swap": f"Wind Dancer joins your buffs. Gemini Bow, Toxic Quiver and Efficiency II. {pool}, {d['total_ehp'] / 1000:.1f}k effective HP.",
            "endgame-93": f"Five supports, +8 Projectile Skills and 75% in all four resistances. {pool}, {d['total_ehp'] / 1000:.1f}k effective HP.",
        }[sid]
        stages.append({
            "stage_id": sid, "label": label, "level_range": levels, "stage_type": kind, "summary": summary,
            "pob_code": codes[sid], "build_id": f"poison_{sid}", "skills": skills(m, sid), "damage_profiles": prof,
            "mechanic_upkeep": UPKEEP if trials else [], "damage_gaps": gaps(m, sid), "leveling_steps": STEPS.get(sid, []), "passive_milestones": MILESTONES[sid],
            "ascendancy_order": ASCENDANCY[:trials], "gear_priorities": gear_rows(codes[sid]), "easy_upgrades": UPGRADES.get(sid, []),
            "swap_checklist": checklist(sid), "feel_audit": {"clear_tags": ["aoe", "proliferation", "projectile"]},
        })
    end = data["endgame-93"]["stats"]["defense"]
    return BuildGuideSpec.model_validate({
        "slug": SLUG,
        "title": "Poisonburst Shadow: Assassin Bow Leveling to Endgame (Lv 1-100)",
        "subtitle": "A poison bow that clears maps with one button and adds four more for bosses. No unique items needed.",
        "core_mechanic": "Maps: shoot Poisonburst Arrow into a pack, then Herald of Plague spreads the poison with every kill. Bosses: keep shooting so Lethal Venom stacks a long Necrotic Poison on top, and unload Plague Bearer when it is full.",
        "base_class": "Shadow", "ascendancy": "Assassin", "budget": "league_start",
        "playstyle_tags": ["Leveling", "Poison/Chaos", "Bow", "Ranged"],
        "overview": "Poisonburst Arrow poisons an area with every shot, so the build works from level 1 and only gets better gear and supports. Assassin adds Necrotic Poison for bosses. Every item shown is a rare with rolls that exist at that level.",
        "how_to_play": {
            "mapping": [
                {"skill": MAIN, "detail": "Shoot the middle of the pack once or twice. The burst poisons everyone near the target."},
                {"skill": "Herald of Plague", "detail": "Nothing to press. Each poisoned kill passes its poison on, so keep walking."},
                {"skill": "Withering Presence", "detail": "Nothing to press. Enemies near you become Withered and take more poison damage.", "stages": LATER},
                {"skill": "Plague Bearer", "detail": "Press it on a Rare once it is full.", "stages": LATER},
            ],
            "bossing": [
                {"skill": "Assassin's Mark", "detail": "Mark the boss first.", "stages": LATER},
                {"skill": "Gas Arrow", "detail": "Drop the cloud under the boss for Necrotic Poison and Armour Break.", "stages": LATER},
                {"skill": "Vine Arrow", "detail": "Plant it under the boss first.", "stages": ["acts-1-3"]},
                {"skill": MAIN, "detail": "Keep shooting until the boss dies."},
                {"skill": "Withering Presence", "detail": "Stand close enough that the boss becomes Withered. Lethal Venom builds the Necrotic Poison meanwhile.", "stages": LATER},
                {"skill": "Plague Bearer", "detail": "Unload it every time it fills.", "stages": LATER},
            ],
            "tips": [
                "Once Deliberation is linked (level 52), you move slower while you shoot. Stop shooting when you need to dodge.",
                "Do not use Hit and Run here. It locks the skill until you have moved 10 metres, so you shoot about once every two seconds.",
            ],
        },
        "mechanic_proof": [
            "Poisonburst Arrow: its burst always poisons. The old Poison I, II and III supports no longer drop, and you do not need them.",
            "Lethal Venom allows only one fresh poison at a time. Half of them return as Necrotic Poison for 16 seconds, and both hurt the target together.",
            "Feathered Fletching turns projectile speed into bow damage, which is why quiver speed, and Projectile Acceleration in the endgame, are damage here.",
        ],
        "pros": ["No unique items needed", "One button clears packs", "You fight from range"],
        "cons": [
            f"Physical hits are the weak spot: about {end['phys_max_hit'] / 1000:.1f}k in one hit at level {data['endgame-93']['stats']['character']['level']}",
            "Necrotic Poison takes a few seconds to build up on a boss",
            "Mana is tight until you have Mana Leech and Efficiency II",
        ],
        "stages": stages,
        "verification_tests": [
            {"id": "vt_lethal_venom", "title": "Necrotic Poison appears", "steps": "Shoot a Rare a few times and watch its debuffs when the first poison runs out.", "expected": "About half of the time a 16-second Necrotic Poison replaces it.", "risk_level": "medium"},
            {"id": "vt_plague_spread", "title": "Herald of Plague spreads poison", "steps": "Kill one poisoned enemy at the edge of a dense pack.", "expected": "Its poison jumps to the enemies next to it.", "risk_level": "low"},
        ],
    })


def main() -> None:
    codes = {s["stage_id"]: s["pob_code"] for s in json.loads(SOURCE.read_text(encoding="utf-8"))["spec"]["stages"]}
    client = PoB2Client()
    try:
        data = {sid: measure(client, code, f"poison_{sid}") for sid, code in codes.items()}
        for sid, m in data.items():
            print(sid, {k: round(m[k]) for k in ("hit", "one", "two_withered")}, m["links"][1:])
        try:
            pub = web_guide.publish_guide(build_spec(codes, data), client=client, save_xml_to_pob2=False)
        except web_guide.GuidePreflightError as exc:
            raise SystemExit("REFUSED\n" + json.dumps(getattr(exc, "findings", str(exc)), indent=1, default=str))
    finally:
        client.close()
    for f in pub.get("validation_findings") or []:
        print(f)
    print({k: pub[k] for k in ("slug", "overall_grade", "overall_score", "json_path")})


if __name__ == "__main__":
    main()
