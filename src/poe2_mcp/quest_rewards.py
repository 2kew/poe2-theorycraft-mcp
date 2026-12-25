"""Permanent campaign rewards, and how PoB2 holds them.

Until 0.27 PoB2 had a `Data/QuestRewards.lua` table and one config input per reward ("questAct 1ClearfellBeira"). Since
0.28 the passive tree has a free node per reward instead, and the table (with the area levels, and the quests that give
passive points) is gone. The table lives here now. The old input names stay the way tools, guides and saved builds name a
reward; `LUA` gives the engine the node behind each one.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

_POINTS = "+2 Weapon Set Passive Skill Points"


def _reward(act: int, description: str, area: str, info: str, level: int, *, stat: str = "", options: tuple[str, ...] = (),
            node: int | None = None, effects: tuple[int, ...] = ()) -> dict[str, Any]:
    return {
        "act": act, "description": description, "area": area, "info": info, "area_level": level, "stat": stat, "options": options,
        "node": node, "effects": effects, "points": 2 if stat == _POINTS else 0, "config_key": f"quest{description}{area}{info}",
    }  # fmt: skip


# `options`: the player picks one; its lines are separated as PoB2 wrote them. `effects`: the node's choice for each option.
REWARDS: tuple[dict[str, Any], ...] = (
    _reward(1, "Act 1", "Clearfell", "Beira", 2, stat="+10% to Cold Resistance", node=34570),
    _reward(1, "Act 1", "Hunting Grounds", "Crowbell", 10, stat=_POINTS),
    _reward(1, "Act 1", "Freythorn", "King In The Mists", 11, stat="+30 to Spirit", node=46213),
    _reward(1, "Act 1", "Ogham Farmlands", "Una's Lute", 12, stat=_POINTS),
    _reward(1, "Act 1", "Ogham Manor", "Candlemass", 15, stat="+20 to maximum Life", node=17386),
    _reward(2, "Act 2", "Keth", "Kabala", 25, stat=_POINTS),
    _reward(2, "Act 2", "Valley of the Titans", "Medallion", 26, node=22820, effects=(59392, 53229), options=(
        "30% increased Charm Charges Gained\n\t+1 Charm Slot",
        "30% increased Charm Effect Duration\n\t+1 Charm Slot",
    )),
    _reward(2, "Act 2", "Deshar", "The Final Letter", 28, stat=_POINTS),
    _reward(2, "Act 2", "Spires of Deshar", "Sisters of Garukhan Shrine", 30, stat="+10% to Lightning Resistance", node=49308),
    _reward(3, "Act 3", "Jungle Ruins", "Mighty Silverfist", 34, stat=_POINTS),
    _reward(3, "Act 3", "Azak Bog", "Ignagduk", 36, stat="+30 to Spirit", node=14354),
    _reward(3, "Act 3", "Venom Crypts", "Venom Draught", 35, node=52660, effects=(51539, 1322, 23584), options=(
        "25% increased Stun Threshold",
        "30% increased Elemental Ailment Threshold",
        "25% increased Mana Regeneration Rate",
    )),
    _reward(3, "Act 3", "Jiquani's Machinarium", "Blackjaw", 37, stat="+10% to Fire Resistance", node=49123),
    _reward(3, "Act 3", "Aggorat", "Blood Sacrifice", 44, stat=_POINTS),
    _reward(4, "Act 4", "Isle Of Kin", "Blind Beast", 51, stat=_POINTS),
    _reward(4, "Act 4", "Eye of Hinekora", "Silent Hall", 51, stat="5% increased Maximum Mana", node=9654),
    _reward(4, "Act 4", "Eye of Hinekora", "Tribal Medicine", 51, node=61963, effects=(53541, 28333), options=(
        "30% increased Global Armour, Evasion and Energy Shield",
        "+15% of Armour also applies to Elemental Damage\n\tGain Deflection Rating equal to 12% of Evasion Rating\n\t12% faster start of Energy Shield Recharge",
    )),
    _reward(4, "Act 4", "Halls Of The Dead", "Tawhoa's Test", 52, node=30762, effects=(27836, 24890), options=(
        "+5 to Dexterity", "+5% to Lightning Resistance")),
    _reward(4, "Act 4", "Halls Of The Dead", "Tasalio's Test", 52, node=61559, effects=(29191, 37405), options=(
        "+5 to Intelligence", "+5% to Cold Resistance")),
    _reward(4, "Act 4", "Halls Of The Dead", "Ngamahu's Test", 52, node=7855, effects=(28411, 47471), options=(
        "+5 to Strength", "+5% to Fire Resistance")),
    _reward(4, "Act 4", "Trial Of The Ancestors", "Hinekora", 51, stat=_POINTS),
    _reward(4, "Act 4", "Abandoned Prison", "Goddess of Justice", 51, node=64768, effects=(37114, 57480), options=(
        "30% increased Life Recovery from Flasks", "30% increased Mana Recovery from Flasks")),
    _reward(5, "Interlude 1", "Wolvenhold", "Oswin", 64, stat=_POINTS),
    _reward(5, "Interlude 2", "Khari Bazaar", "Clearing The Way", 61, stat=_POINTS),
    _reward(5, "Interlude 2", "Khari Crossing", "Molten Shrine", 61, stat="5% increased maximum Life", node=48343),
    # PoB2's tree has no node for this one, so it can only be counted as custom modifiers.
    _reward(5, "Interlude 2", "Qimah", "Seven Pillars", 63, options=(
        "+5% to all Elemental Resistances",
        "3% increased Movement Speed",
        "15% increased Global Armour, Evasion and Energy Shield",
        "20% increased Presence Area Of Effect",
        "12% increased Cooldown Recovery Rate",
        "+5 to all Attributes",
        "5% increased Experience Gain\n\t-5% to all Elemental Resistances\n\t3% reduced Movement Speed\n\t15% reduced Global Armour, Evasion and Energy Shield"
        "\n\t20% reduced Presence Area Of Effect\n\t12% reduced Cooldown Recovery Rate\n\t5% reduced Attributes",
    )),
    _reward(5, "Interlude 3", "Kriar Village", "Lythara", 61, stat="+40 to Spirit", node=55625),
    _reward(5, "Interlude 3", "Howling Caves", "Abominable Yeti", 62, stat=_POINTS),
    _reward(6, "Epilog", "Kingsmarch", "Siege Of Oriath", 62, stat=_POINTS),
)

# Every node PoB2's tree marks as a quest reward: the ones above and three boons that no config input stood for. They are
# free, so a list of the passives a character paid for has to leave them out. PoB2 saves them among the others.
TREE_NODES = frozenset(r["node"] for r in REWARDS if r["node"]) | {7753, 44745, 57906}

# Inputs a saved build can hold that PoB2 has no node for any more.
UNSUPPORTED_KEYS = frozenset(r["config_key"] for r in REWARDS if r["options"] and not r["node"])
CUSTOM_MODS_TITLE = "Campaign Quest Rewards"


def without_rewards(nodes: Iterable[int]) -> list[int]:
    """The passives of a saved tree that cost points, in the same order."""
    return [n for n in nodes if n not in TREE_NODES]


def passive_points() -> tuple[tuple[int, int], ...]:
    """(area level, passive points) of every quest that gives passive points."""
    return tuple(sorted((r["area_level"], r["points"]) for r in REWARDS if r["points"]))


def build_warnings(stats: dict[str, Any]) -> list[str]:
    """The warnings about the build itself, without the lasting notes on what its file left open (quest rewards, passive choices)."""
    notes = {stats.get("quest_note"), *(stats.get("choice_notes") or [])}
    return [w for w in stats.get("warnings") or [] if w not in notes]


def _lua_text(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t") + '"'


def lua_table() -> str:
    """The rewards that are not passive points, as a Lua table: `effects` pairs with `options`; no `node` when PoB2 has none."""
    rows = []
    for r in REWARDS:
        if r["points"]:
            continue
        parts = [f"key = {_lua_text(r['config_key'])}", f"label = {_lua_text(r['area'] + ' (' + r['info'] + ')')}", f"level = {r['area_level']}"]
        if r["node"]:
            parts.append(f"node = {r['node']}")
        if r["stat"]:
            parts.append(f"stat = {_lua_text(r['stat'])}")
        if r["options"]:
            parts.append("options = { " + ", ".join(map(_lua_text, r["options"])) + " }")
        if r["effects"]:
            parts.append("effects = { " + ", ".join(map(str, r["effects"])) + " }")
        rows.append("\t{ " + ", ".join(parts) + " },")
    return "{\n" + "\n".join(rows) + "\n}"


# Runs before the helpers in lua_shims.py, and before pob_refresh.lua in the PoB2 that imports a character.
LUA = f'TC_QUEST_MODS_TITLE = "{CUSTOM_MODS_TITLE}"\nTC_QUEST_REWARDS = ' + lua_table() + r'''

-- Allocate or drop a reward's node. `value` is what the old config input held: true/false, an option's text or "None".
function TC_SetQuest(spec, quest, value)
	local node = quest.node and spec and spec.nodes and spec.nodes[quest.node]
	if not node or not node.isQuestReward then return false end
	local on = value and value ~= "None"
	if on and quest.options then
		local effect
		for i, option in ipairs(quest.options) do
			if option == value then effect = quest.effects[i] end
		end
		if not effect or not spec:SwitchVariantNode(quest.node, effect) then return false end
	end
	node.alloc = on and true or false
	node.allocMode = 0
	spec.allocNodes[quest.node] = on and node or nil
	if not on and quest.options and spec.hashOverrides[quest.node] then
		spec.hashOverrides[quest.node] = nil
		spec:ReplaceNode(node, spec.tree.nodes[quest.node])
	end
	return true
end

-- What the old config input would hold for this tree: true/false, or the chosen option's text (nil when none is chosen).
function TC_GetQuest(spec, quest)
	local on = quest.node and spec and spec.allocNodes and spec.allocNodes[quest.node]
	if not quest.options then return on and true or false end
	local held = on and spec.hashOverrides[quest.node]
	for i, effect in ipairs(quest.effects or {}) do
		if held and held.variantEffectId == effect then return quest.options[i] end
	end
	return nil
end

function TC_HasQuestNodes(spec)
	for _, node in pairs(spec and spec.allocNodes or {}) do
		if node.isQuestReward then return true end
	end
	return false
end

-- Write the rewards into the config inputs before a save. PoB2 ignores them there, but a build whose character has done
-- no quest is then not taken for an older one, which counted every fixed reward unless told otherwise.
function TC_NoteQuests(build)
	local tab, spec = build.configTab, build.spec
	if not (tab and tab.input and spec) then return end
	tab.defaultState = tab.defaultState or {}
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		if quest.node and (spec.nodes[quest.node] or {}).isQuestReward then
			if not quest.options then tab.defaultState[quest.key] = true end
			tab.input[quest.key] = TC_GetQuest(spec, quest)
		end
	end
end
'''
