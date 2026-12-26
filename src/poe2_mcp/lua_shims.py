"""Pure-Lua compatibility shims and PoB2 headless API helpers."""

from __future__ import annotations

from poe2_mcp import item_classes, quest_rewards

LUA_UTF8_SHIM = r'''
package.preload["lua-utf8"] = function()
	local M = {}

	local function utf8_starts(s)
		local starts = {}
		local len = #s
		local i = 1
		while i <= len do
			starts[#starts + 1] = i
			local b = s:byte(i)
			if b < 0x80 then
				i = i + 1
			elseif b < 0xE0 then
				i = i + 2
			elseif b < 0xF0 then
				i = i + 3
			else
				i = i + 4
			end
		end
		return starts
	end

	function M.len(s, i, j)
		s = tostring(s or "")
		i = i or 1
		j = j or #s
		if i < 0 then i = #s + 1 + i end
		if j < 0 then j = #s + 1 + j end
		local count = 0
		local idx = 1
		local len = #s
		while idx <= len do
			if idx >= i and idx <= j then
				count = count + 1
			end
			local b = s:byte(idx)
			if b < 0x80 then
				idx = idx + 1
			elseif b < 0xE0 then
				idx = idx + 2
			elseif b < 0xF0 then
				idx = idx + 3
			else
				idx = idx + 4
			end
		end
		return count
	end

	function M.next(s, i, step)
		s = tostring(s or "")
		step = step or 1
		local len = #s
		if len == 0 then
			return nil
		end
		local starts = utf8_starts(s)
		if #starts == 0 then
			return nil
		end
		if i == nil then
			if step >= 0 then
				return starts[1 + step]
			else
				local idx = #starts + 1 + step
				return idx >= 1 and starts[idx] or nil
			end
		end
		if i < 0 then
			i = len + 1 + i
		end
		if step == 0 then
			for k = #starts, 1, -1 do
				if starts[k] <= i then
					return starts[k]
				end
			end
			return nil
		elseif step > 0 then
			local cur = 0
			for k = 1, #starts do
				if starts[k] > i then
					cur = cur + 1
					if cur == step then
						return starts[k]
					end
				end
			end
			return nil
		else
			local cur = 0
			for k = #starts, 1, -1 do
				if starts[k] < i then
					cur = cur - 1
					if cur == step then
						return starts[k]
					end
				end
			end
			return nil
		end
	end

	function M.reverse(s)
		s = tostring(s or "")
		local starts = utf8_starts(s)
		if #starts <= 1 then
			return s
		end
		local out = {}
		local len = #s
		for k = #starts, 1, -1 do
			local a = starts[k]
			local b = (k < #starts) and (starts[k + 1] - 1) or len
			out[#out + 1] = s:sub(a, b)
		end
		return table.concat(out)
	end

	function M.sub(s, i, j)
		s = tostring(s or "")
		local starts = utf8_starts(s)
		local n = #starts
		if n == 0 then
			return ""
		end
		i = i or 1
		j = j or n
		if i < 0 then i = n + 1 + i end
		if j < 0 then j = n + 1 + j end
		if i < 1 then i = 1 end
		if j > n then j = n end
		if i > j then return "" end
		local byte_start = starts[i]
		local byte_end = (j < n) and (starts[j + 1] - 1) or #s
		return s:sub(byte_start, byte_end)
	end

	function M.gsub(s, pattern, repl, n)
		return string.gsub(tostring(s or ""), pattern, repl, n)
	end

	function M.find(s, pattern, init, plain)
		return string.find(tostring(s or ""), pattern, init, plain)
	end

	function M.match(s, pattern, init)
		return string.match(tostring(s or ""), pattern, init)
	end

	function M.gmatch(s, pattern)
		return string.gmatch(tostring(s or ""), pattern)
	end

	function M.lower(s)
		return string.lower(tostring(s or ""))
	end

	function M.upper(s)
		return string.upper(tostring(s or ""))
	end

	function M.byte(s, i, j)
		return string.byte(s, i, j)
	end

	function M.char(...)
		return string.char(...)
	end

	return M
end
'''


def build_bootstrap_lua(script_path: str, runtime_path: str, user_path: str) -> str:
    sp = script_path.replace("\\", "/")
    rp = runtime_path.replace("\\", "/")
    up = user_path.replace("\\", "/")
    return (
        f'arg = arg or {{}}\n'
        f'_TC_SCRIPT_PATH = "{sp}"\n'
        f'_TC_RUNTIME_PATH = "{rp}"\n'
        f'_TC_USER_PATH = "{up}"\n'
        + r'''
package.path = "../runtime/lua/?.lua;../runtime/lua/?/init.lua;./?.lua;./?/init.lua;" .. package.path
'''
        + LUA_UTF8_SHIM
        + r'''
package.preload["lzip"] = function() return nil end

-- Redirect Lua stdout prints strictly to stderr so worker IPC stays clean
function print(...)
	local n = select("#", ...)
	local parts = {}
	for i = 1, n do
		parts[i] = tostring(select(i, ...))
	end
	io.stderr:write(table.concat(parts, "\t") .. "\n")
end

local _tc_orig_dofile = dofile
function dofile(path)
	local res = _tc_orig_dofile(path)
	if path == "_SimpleGraphic.def.lua" then
		GetScriptPath = function() return _TC_SCRIPT_PATH end
		GetRuntimePath = function() return _TC_RUNTIME_PATH end
		GetUserPath = function() return _TC_USER_PATH end
		ConPrintf = function(fmt, ...)
			local ok, msg = pcall(string.format, tostring(fmt), ...)
			io.stderr:write((ok and msg or tostring(fmt)) .. "\n")
		end
		Deflate = function(data, isGzip)
			if not data then return nil end
			local b64 = common.base64.encode(data)
			local out_b64 = _py_deflate_b64(b64, isGzip and true or false)
			if not out_b64 then return nil end
			return common.base64.decode(out_b64)
		end
		Inflate = function(data)
			if not data then return nil end
			local b64 = common.base64.encode(data)
			local out_b64 = _py_inflate_b64(b64)
			if not out_b64 then return nil end
			return common.base64.decode(out_b64)
		end
	end
	return res
end

_tc_orig_dofile("HeadlessWrapper.lua")
dofile = _tc_orig_dofile

if __mainObject__ and __mainObject__.main and __mainObject__.main.uniqueDB then
	local guard = 0
	while __mainObject__.main.uniqueDB.loading and guard < 100 do
		runCallback("OnFrame")
		guard = guard + 1
	end
end

-- Infer missing baseFlags on newly exported Patch 1.0 Attack skills (e.g. Dagger/Shadow gems)
-- at the individual stat-set level, skipping explicit no-hit/no-damage modes and recording provenance.
_tc_inferred_base_flags = {}
local _tc_no_dmg_stats = {
	base_deal_no_damage = true,
	display_statset_no_hit_damage = true,
	minions_deal_no_damage = true,
}
local _tc_sk_types = SkillType or (data and data.skillType)
if data and data.skills and _tc_sk_types then
	for skill_id, skill in pairs(data.skills) do
		local st = (type(skill) == "table") and skill.skillTypes or nil
		if st and not skill.support and st[_tc_sk_types.Attack]
			and not (
				(_tc_sk_types.Buff and st[_tc_sk_types.Buff])
				or (_tc_sk_types.Herald and st[_tc_sk_types.Herald])
				or (_tc_sk_types.OngoingSkill and st[_tc_sk_types.OngoingSkill])
				or (_tc_sk_types.Minion and st[_tc_sk_types.Minion])
			)
		then
			for ss_idx, statSet in ipairs(skill.statSets or {}) do
				if type(statSet.baseFlags) == "table" and next(statSet.baseFlags) == nil then
					local noDamage = false
					local hasAreaStat = false
					for _, statName in ipairs(statSet.stats or {}) do
						if _tc_no_dmg_stats[statName] then
							noDamage = true
							break
						end
						if statName == "is_area_damage" then
							hasAreaStat = true
						end
					end
					if not noDamage then
						for _, cs in ipairs(statSet.constantStats or {}) do
							local csName = (type(cs) == "table") and cs[1] or cs
							if csName and _tc_no_dmg_stats[csName] then
								noDamage = true
								break
							end
						end
					end
					if not noDamage then
						statSet.baseFlags.attack = true
						if _tc_sk_types.Melee and st[_tc_sk_types.Melee] then statSet.baseFlags.melee = true end
						if _tc_sk_types.Projectile and st[_tc_sk_types.Projectile] then statSet.baseFlags.projectile = true end
						if (_tc_sk_types.Area and st[_tc_sk_types.Area]) or hasAreaStat then statSet.baseFlags.area = true end
						if _tc_sk_types.Duration and st[_tc_sk_types.Duration] then statSet.baseFlags.duration = true end
						if _tc_sk_types.Channel and st[_tc_sk_types.Channel] then statSet.baseFlags.channelling = true end
						if _tc_sk_types.Trap and st[_tc_sk_types.Trap] then statSet.baseFlags.trap = true end

						local flags_list = {}
						for fk, fv in pairs(statSet.baseFlags) do
							if fv then table.insert(flags_list, tostring(fk)) end
						end
						table.sort(flags_list)
						_tc_inferred_base_flags[tostring(skill_id) .. "#" .. tostring(ss_idx)] = {
							skill_id = tostring(skill_id),
							skill_name = tostring(skill.name or skill_id),
							stat_set_index = ss_idx,
							stat_set_label = tostring(statSet.label or ("Set " .. tostring(ss_idx))),
							flags = flags_list,
						}
					end
				end
			end
		end
	end
end
'''
    )


LUA_HELPERS_SCRIPT = item_classes.LUA + quest_rewards.LUA + r'''
local dkjson = require("dkjson")

local function _tc_ok(payload)
	return dkjson.encode({ ok = true, data = payload })
end

local function _tc_err(msg)
	return dkjson.encode({ ok = false, error = tostring(msg) })
end

local function _tc_num(v, default)
	if v == nil then return default or 0 end
	local n = tonumber(v)
	return n or (default or 0)
end

-- PoB2 shows some skills (Viper Strike, Charged Slash) as average damage. For those its CombinedDPS is one
-- average hit, without use rate or damage over time, so rebuild the per-second total from its own parts.
local function _tc_shows_average()
	local env = build and build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	return (skill and skill.skillData and skill.skillData.showAverage) and true or false
end

-- How many of the main skill's minions the build runs. Each extra copy of a persistent minion gem is one more minion.
-- Channelled skills pay per second of channelling, not per use. For every other skill PoB2 fills the same field with
-- cost x speed, which would count the cost twice.
local function _tc_cost_per_s(out, resource)
	if _tc_num(out[resource .. "Cost"]) > 0 then
		return 0
	end
	local percent = _tc_num(out[resource .. "PercentPerSecondCost"]) / 100 * _tc_num(out[resource])
	return _tc_num(out[resource .. "PerSecondCost"]) + percent
end

-- Raging Spirits come from the player's own Fire Spells: PoB2 shows the damage of one. Kept up: spirits per cast x casts
-- per second x their duration, up to the limit. Nil for every other minion, and without a Fire Spell to summon them.
local function _tc_spirits_kept_up(env, skill)
	local data_ = skill and skill.minion and skill.minion.minionData
	if not (data_ and data_.limit == "ActiveRagingSpiritLimit") then return nil end
	local per_use = 1
	for _, set in ipairs(skill.activeEffect.grantedEffect.statSets or {}) do
		for _, st in ipairs(set.constantStats or {}) do
			if st[1] == "skill_raging_spirits_max_per_action" then per_use = _tc_num(st[2], 1) end
		end
	end
	local rate, from = 0, nil
	for _, other in ipairs(env.player.activeSkillList or {}) do
		local ge = other.activeEffect and other.activeEffect.grantedEffect
		local types = other.skillTypes or {}
		if other ~= skill and ge and types[SkillType.Spell] and types[SkillType.Fire] and not types[SkillType.Triggered] and not types[SkillType.Persistent] and not other.triggeredBy
			and not types[SkillType.UsedByTotem] and not (other.skillFlags and other.skillFlags.disable) and _tc_num(ge.castTime) > 0 then
			local casts = calcLib.mod(other.skillModList, other.skillCfg, "Speed") / ge.castTime
			local cooldown = _tc_num(other.skillData and other.skillData.cooldown)
			if cooldown > 0 then casts = math.min(casts, 1 / cooldown) end
			if casts > rate then rate, from = casts, ge.name end
		end
	end
	if not from then return nil end
	local out = env.player.output or {}
	local limit = _tc_num(out.ActiveMinionLimit, _tc_num(out.ActiveRagingSpiritLimit, 10))
	local seconds = _tc_num(out.Duration, 5)
	if seconds <= 0 then seconds = 5 end
	return math.max(1, math.min(limit > 0 and limit or 10, per_use * rate * seconds)), from, limit
end

local function _tc_minion_count()
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local gem = skill and skill.activeEffect and skill.activeEffect.srcInstance
	-- A skill an item grants (a sceptre's minions) has its count on the group, and PoB2 reads that one first.
	local group = skill and skill.socketGroup
	return _tc_spirits_kept_up(env, skill) or math.max(1, _tc_num(group and group.groupCount or gem and gem.count, 1))
end

-- Skills such as Worldcutter: hold the button to add stages, release to hit. PoB2 counts quick uses at its attack speed.
-- Projectiles that rain on an area and each deal area damage, such as a ballista's bolts: PoB2 counts one of them per use, unless the
-- skill has a multiplier of its own for it.
local function _tc_rain_projectiles(out)
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local types = skill and skill.skillTypes or {}
	local count = _tc_num(out.ProjectileCount or (out.MainHand and out.MainHand.ProjectileCount))
	if not (types[SkillType.Rain] and types[SkillType.Area]) or count <= 1 or _tc_num(out.DpsMultiplier, 1) ~= 1 then return nil end
	return count
end

-- How many totems the main skill can have out. PoB2 leaves the totem gem's own base out of ActiveTotemLimit
-- when the damage comes from the skill the totem uses (it adds it only for Spell Totem), so it is added here.
local function _tc_totems_allowed(out)
	local grp = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local list = grp and grp.displaySkillList
	local act = list and list[grp.mainActiveSkill or 1]
	local placer = list and list[1]
	local function effect_of(a)
		return a and a.activeEffect and a.activeEffect.grantedEffect
	end
	local main_effect, placer_effect = effect_of(act), effect_of(placer)
	-- The skill's own types at run time: a support such as Spell Totem adds UsedByTotem there, not to the gem's data.
	local main_types = (act and act.skillTypes) or (main_effect and main_effect.skillTypes) or {}
	if not main_types[SkillType.UsedByTotem] then
		return nil
	end
	local reported = _tc_num(out.ActiveTotemLimit)
	for _, eff in ipairs((act and act.effectList) or {}) do
		if eff.grantedEffect and eff.grantedEffect.id == "SupportMetaTotemSpellTotemPlayer" then
			return reported > 0 and reported or nil
		end
	end
	if not (placer ~= act and placer_effect and placer_effect.skillTypes and placer_effect.skillTypes[SkillType.SummonsTotem]) then
		return reported > 0 and reported or nil
	end
	-- The placer's own limit at its level and quality, the way PoB2 reads it for Spell Totem.
	-- On most totems the extra totem is an alternate quality, which counts only with Gemling quality.
	local env = build.calcsTab and build.calcsTab.mainEnv
	local alt = env and env.useAltGemQualityStats or false
	local base = 0
	local ok, stats = pcall(calcLib.buildSkillInstanceStats, placer.activeEffect, placer_effect, (placer_effect.statSets or {})[1], alt)
	if ok and type(stats) == "table" then
		base = _tc_num(stats.base_number_of_totems_allowed)
	end
	if base <= 0 then
		for _, set in ipairs(placer_effect.statSets or {}) do
			for _, st in ipairs(set.constantStats or {}) do
				if st[1] == "base_number_of_totems_allowed" then base = math.max(base, _tc_num(st[2])) end
			end
		end
	end
	local list_ = act.skillModList
	if not list_ then
		return (reported + base) > 0 and (reported + base) or nil
	end
	local cfg = act.skillCfg
	local override = list_:Override(cfg, "ActiveTotemLimit", "ActiveBallistaLimit")
	if override then return override end
	-- Added before the "more" and "doubled" limit modifiers, as the game does.
	local total = (list_:Sum("BASE", cfg, "ActiveTotemLimit", "ActiveBallistaLimit") + base) * calcLib.mod(list_, cfg, "ActiveTotemLimit")
	return total > 0 and math.floor(total + 1e-9) or nil
end

local function _tc_charged_in_stages()
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local gem = skill and skill.activeEffect and skill.activeEffect.gemData
	local tags = gem and gem.tags or {}
	if not (tags.stages and tags.channelling) then return nil end
	local key = "Multiplier:" .. skill.activeEffect.grantedEffect.name:gsub("%s+", "")
	local most = skill.skillModList:Sum("BASE", skill.skillCfg, key .. "MaxStages")
	return {
		modelled = most > 0,
		stages = most > 0 and math.min(most, skill.skillModList:Sum("BASE", skill.skillCfg, key .. "Stage")) or nil,
		max_stages = most > 0 and most or nil,
	}
end

-- Places for power that are still empty. PoB2 says nothing about them, so nobody notices a missing anoint.
local function _tc_unused_slots()
	local tab, found = build.itemsTab, {}
	local function item_in(name)
		local slot = tab.slots[name]
		return slot and _tc_num(slot.selItemId) ~= 0 and tab.items[slot.selItemId] or nil
	end
	-- Hollow Palm Technique and a skill that only works without a weapon want the hand empty.
	local bare = false
	for _, node in pairs(build.spec.allocNodes or {}) do bare = bare or node.dn == "Hollow Palm Technique" end
	local main = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
	local kinds = main and main.activeEffect and main.activeEffect.grantedEffect and main.activeEffect.grantedEffect.weaponTypes
	if type(kinds) == "table" and kinds["None"] then
		local other = false
		for kind, on in pairs(kinds) do other = other or (on and kind ~= "None") end
		bare = bare or not other
	end
	for _, name in ipairs({ "Weapon 1", "Helmet", "Body Armour", "Gloves", "Boots", "Amulet", "Ring 1", "Ring 2", "Belt", "Flask 1", "Flask 2" }) do
		if not item_in(name) and not (bare and name == "Weapon 1") then
			table.insert(found, name .. ": empty")
		end
	end
	for _, pair in ipairs({ { "Weapon 1", "Weapon 2" }, { "Weapon 1 Swap", "Weapon 2 Swap" } }) do
		local main = item_in(pair[1])
		local tags = main and main.base and main.base.tags or {}
		if main and (tags.onehand or tags.bow) and not item_in(pair[2]) then
			table.insert(found, pair[2] .. (tags.bow and ": no quiver" or ": empty off hand (a shield, focus or second one-hand weapon)"))
		end
	end
	local amulet = item_in("Amulet")
	if amulet and not amulet.corrupted then
		local anointed = false -- typed item text often lists the anoint as a plain implicit
		for _, list in ipairs({ amulet.enchantModLines or {}, amulet.implicitModLines or {}, amulet.explicitModLines or {} }) do
			for _, line in ipairs(list) do anointed = anointed or (line.line or ""):find("^Allocates ") ~= nil end
		end
		if not anointed then table.insert(found, "Amulet: no anoint") end
	end
	local names, seen = {}, {}
	for name in pairs(tab.slots) do table.insert(names, name) end
	table.sort(names)
	for _, name in ipairs(names) do
		local it = item_in(name)
		if it and not seen[it] then
			seen[it] = true
			local free = 0
			for i = 1, _tc_num(it.itemSocketCount) do
				if not it.runes or not it.runes[i] or it.runes[i] == "None" then free = free + 1 end
			end
			if free > 0 then
				table.insert(found, string.format("%s: %d empty rune socket%s", name, free, free > 1 and "s" or ""))
			end
		end
	end
	-- The belt's slots and the ones from passives and the Act 2 quest.
	local charms, most = 0, _tc_num((build.calcsTab.mainOutput or {}).CharmLimit)
	for i = 1, 6 do if item_in("Charm " .. i) then charms = charms + 1 end end
	if charms < most then
		table.insert(found, string.format("Charms: %d of %d used", charms, most))
	end
	local jewels = 0
	for nid, sock in pairs(tab.sockets or {}) do
		if build.spec.allocNodes[nid] and _tc_num(sock.selItemId) == 0 then jewels = jewels + 1 end
	end
	if jewels > 0 then
		table.insert(found, string.format("Passive tree: %d jewel socket%s without a jewel", jewels, jewels > 1 and "s" or ""))
	end
	return #found > 0 and found or nil
end

-- Rain of Arrows, Firestorm and Ball Lightning keep hitting after the button press, and PoB2 counts those hits as if they
-- never stopped. With a cooldown (Hourglass) they do stop. This is the part of the time in which the skill really hits.
-- The second value is true when the length of one use is not known and the skill's base use time stands in for it.
-- A trap is two skills in PoB2: throwing it, which has the cooldown, and the hidden explosion, which has the damage.
-- PoB2 counts the explosion at full throwing speed, as if there were no cooldown. Returns the throw's cooldown and stored uses.
-- PoB2's form for "Skills which Throw Traps have ..." makes a whole word optional with a pattern Lua cannot express,
-- so every such line on a Trap ("+1 Cooldown Use", cooldown recovery) is left unread. Read the rest of the line as a trap modifier.
-- Expert Planning's "Non-Instant Skills with Cooldowns have ..." has no form at all; it is read the same way for those skills.
do
	local parse = modLib and modLib.parseMod
	if parse and not modLib._tc_trap_lines then
		modLib._tc_trap_lines = true
		modLib.parseMod = function(line, ...)
			local list, extra = parse(line, ...)
			if extra and type(line) == "string" then
				local rest = line:match("^[Ss]kills [Ww]hich [Tt]hrow [Tt]raps [Hh]ave (.+)$")
				local planned = not rest and line:match("^[Nn]on%-[Ii]nstant [Ss]kills [Ww]ith [Cc]ooldowns [Hh]ave (.+)$")
				local sub, left
				if rest or planned then
					sub, left = parse(rest or planned, ...)
				end
				if sub and #sub > 0 and not left then
					for _, m in ipairs(sub) do
						if rest then
							m.keywordFlags = bit.bor(m.keywordFlags or 0, KeywordFlag.Trap)
						else
							table.insert(m, { type = "SkillType", skillType = SkillType.Cooldown })
							table.insert(m, { type = "SkillType", skillType = SkillType.Instant, neg = true })
						end
					end
					return sub, nil
				end
			end
			return list, extra
		end
		-- The passive trees and unique items were read before this wrapper existed: read their lines of this kind again.
		local function ours(line)
			local low = tostring(line or ""):lower()
			return low:find("^skills which throw traps have ") or low:find("^non%-instant skills with cooldowns have ")
		end
		local main = __mainObject__ and __mainObject__.main
		for _, tree in pairs((main and main.tree) or {}) do
			for _, node in pairs(tree.nodes or {}) do
				for _, line in ipairs(node.sd or {}) do
					if ours(line) then
						pcall(tree.ProcessStats, tree, node)
						break
					end
				end
			end
		end
		for _, item in pairs((main and main.uniqueDB and main.uniqueDB.list) or {}) do
			for _, ml in ipairs(item.explicitModLines or {}) do
				if ours(ml.line) then
					pcall(item.BuildAndParseRaw, item)
					break
				end
			end
		end
	end
end

local function _tc_trap_throw(skill)
	local env = build and build.calcsTab and build.calcsTab.mainEnv
	skill = skill or (env and env.player and env.player.mainSkill)
	if not (skill and skill.skillTypes and skill.skillTypes[SkillType.TriggeredByTrap]) then return 0, nil end
	local actor = skill.actor or (env and env.player)
	local src = skill.activeEffect and skill.activeEffect.srcInstance
	for _, other in ipairs((actor and actor.activeSkillList) or {}) do
		if other ~= skill and other.socketGroup == skill.socketGroup and other.skillTypes and other.skillTypes[SkillType.ThrowsTrap]
			and (not src or (other.activeEffect and other.activeEffect.srcInstance == src))
			and other.skillData and _tc_num(other.skillData.cooldown) > 0 then
			local cfg = other.skillCfg
			local cooldown, extra = _tc_num(other.skillData.cooldown), 0
			if other.skillModList then
				extra = other.skillModList:Sum("BASE", cfg, "AdditionalCooldownUses")
				if type(calcSkillCooldown) == "function" then
					-- PoB2's own rule: flat changes, overrides and server-tick rounding as well as recovery speed.
					local ok, value = pcall(calcSkillCooldown, other.skillModList, cfg, other.skillData)
					if ok and tonumber(value) then cooldown = tonumber(value) end
				else
					cooldown = cooldown / math.max(calcLib.mod(other.skillModList, cfg, "CooldownRecovery"), 0.01)
				end
			end
			local uses = _tc_num(other.skillData.storedUses, 1) + _tc_num(extra)
			return cooldown, uses
		end
	end
	return 0, nil
end

-- Where the selected trap's own throw sits in its group's skill list, so a tool can select it to read what the throw costs.
-- A gem can grant more than one skill (Null Trap: the explosion, Grasp of Darkness, then the throw), so the next index is not always the throw.
local function _tc_trap_throw_index()
	local grp = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local list = grp and grp.displaySkillList
	local act = list and list[grp.mainActiveSkill or 1]
	local src = act and act.activeEffect and act.activeEffect.srcInstance
	if not (src and act.skillTypes and act.skillTypes[SkillType.TriggeredByTrap]) then return nil end
	for i, other in ipairs(list) do
		if other ~= act and other.skillTypes and other.skillTypes[SkillType.ThrowsTrap] and other.activeEffect and other.activeEffect.srcInstance == src then
			return i
		end
	end
	return nil
end

-- What a trap's cooldown leaves of its damage: the share of hits, and the ailment damage per second it takes away.
-- Poison stacks per hit, so it falls with the hits. Ignite and bleed do not stack: they stay up for their duration out of each cooldown.
-- A calculation stamps its own trap timing on its output (see the perform wrapper), so gear comparisons use theirs.
local function _tc_trap_share(out, skill)
	local cd = out.TcTrapCooldown
	if cd == nil then cd = _tc_trap_throw(skill) end
	local uses = _tc_num(out.Speed)
	if _tc_num(cd) <= 0 or uses * cd <= 1 then return 1, 0 end
	local share = 1 / (uses * cd)
	local lost = _tc_num(out.TotalPoisonDPS or out.PoisonDPS) * (1 - share)
	for _, ailment in ipairs({ "Ignite", "Bleed" }) do
		local dps = _tc_num(out["Total" .. ailment .. "DPS"] or out[ailment .. "DPS"])
		local seconds = _tc_num(out[ailment .. "Duration"])
		local up = seconds > 0 and math.min(1, seconds / cd) or share
		lost = lost + dps * (1 - up)
	end
	return share, lost
end

local function _tc_sigil_data(skill, ss, alt, out)
	local ae = skill and skill.activeEffect
	local ge = ae and ae.grantedEffect
	if not ge or ge.name ~= "Sigil of Power" or not (ge.statSets or {})[ss] then return nil end
	local stats = calcLib.buildSkillInstanceStats(ae, ge, ge.statSets[ss], alt)
	-- CastRate includes action speed and precedes cooldown capping in CalcOffence.
	local rate = tonumber(out.CastRate) or 0
	-- This PoB2 revision applies Second Wind's cooldown penalty but lacks a stat map
	-- for its doubled uses. Only count supports PoB actually linked to this skill.
	local doubled, life_on_use = false, false
	for _, effect in ipairs(skill.effectList or {}) do
		for _, set in ipairs(effect.grantedEffect.statSets or {}) do
			for _, stat in ipairs(set.stats or {}) do
				if stat == "support_double_number_of_cooldown_uses" then doubled = true end
			end
			for _, pair in ipairs(set.constantStats or {}) do
				if pair[1] == "restore_%_life_on_skill_use_per_1000_ms_cooldown" then life_on_use = true end
			end
		end
	end
	return {
		cast_seconds = rate > 0 and 1 / rate or nil,
		stored_uses = tonumber(out.StoredUses),
		doubled_uses = doubled,
		life_on_use = life_on_use,
		weapon_set = build.itemsTab.activeItemSet.weaponSet,
		max_stages = stats.circle_of_power_max_stages,
		mana_pct = stats["base_circle_of_power_mana_%_spend_per_upgrade"],
		delay_flag = stats.display_sigil_of_power_stage_gain_delay,
	}
end

-- Use the same level and quality calculation as PoB2, including Gemling's alternate quality stats.
local function _tc_channel_fuel(skill, ss, alt)
	local ae = skill and skill.activeEffect
	local ge = ae and ae.grantedEffect
	if not ge or ge.name ~= "Incinerate" then return nil end
	local set = (ge.statSets or {})[ss]
	if not set then return nil end
	local stats = calcLib.buildSkillInstanceStats(ae, ge, set, alt)
	local cfg, mods = skill.skillCfg, skill.skillModList
	return {
		gain_ms_per_mana = stats.incinerate_fuel_gain_per_mana_spent,
		max_ms = stats.incinerate_maximum_fuel,
		min_ms = stats.incinerate_minimum_fuel_to_use,
		min_channel_ms = stats.base_minimum_channel_time_ms,
		stage_ms = stats.incinerate_gain_stage_every_x_ms,
		max_stages = mods and mods:Sum("BASE", cfg, "Multiplier:IncinerateMaxStages") or nil,
		consumes_infusion = (function()
			for _, stat in ipairs(set.stats or {}) do
				if stat == "active_skill_consumes_a_fire_infusion" then return true end
			end
			return false
		end)(),
		quality = tonumber(skill.activeEffect.quality) or 0,
		level = tonumber(skill.activeEffect.level) or nil,
	}
end

local function _tc_time_hitting(out, skill)
	local uses = _tc_num(out.Speed)
	-- Other skills with a cooldown are held to one use per cooldown; a trap's explosion is held to the same here.
	local trap = _tc_trap_share(out, skill)
	if trap < 1 then
		return trap, false
	end
	if _tc_num(out.Cooldown) <= 0 or uses <= 0 or _tc_num(out.HitSpeed) <= uses * 1.01 then return 1, false end
	local env = build and build.calcsTab and build.calcsTab.mainEnv
	skill = skill or (env and env.player and env.player.mainSkill)
	local granted = skill and skill.activeEffect and skill.activeEffect.grantedEffect
	local seconds = _tc_num(out.Duration)
	for _, set in ipairs(granted and granted.statSets or {}) do
		for _, stat in ipairs(set.constantStats or {}) do
			if stat[1] == "rain_of_arrows_delay_per_arrow" then
				seconds = math.max(seconds, _tc_num(out.ProjectileCount or (out.MainHand and out.MainHand.ProjectileCount)) * stat[2] / 1000)
			end
		end
	end
	local estimated = seconds <= 0
	if estimated then
		seconds = _tc_num(granted and granted.castTime, 1) -- not the current cast speed: faster casting does not shorten the hits
	end
	return math.min(1, seconds * uses), estimated
end

-- Hit damage per second that a cooldown takes away. Ailments and other damage over time are left as PoB2 has them.
local function _tc_hits_lost(out)
	return (_tc_num(out.TotalDPS) + _tc_num(out.ImpaleDPS)) * (1 - _tc_time_hitting(out))
end

-- PoB2 adds up Full DPS from one calculation per ticked skill. Each of those gets the same correction before it is
-- added, so the total and its breakdown agree with combined_dps whichever skill is selected.
-- Every new build loads PoB2's calculation modules again, which puts the originals back, so this runs before each calculation.
local function _tc_install_full_dps_fix()
	local calcs = build and build.calcsTab and build.calcsTab.calcs
	if not calcs or not calcs.calcFullDPS or not calcs.perform then return end
	calcs._tc_full_pass = calcs._tc_full_pass or 0
	if calcs.calcFullDPS ~= calcs._tc_full_wrap then
		local full = calcs.calcFullDPS
		calcs._tc_full_wrap = function(...)
			calcs._tc_full_pass = calcs._tc_full_pass + 1
			local ok, a, b, c = pcall(full, ...)
			calcs._tc_full_pass = calcs._tc_full_pass - 1
			if not ok then error(a, 0) end
			return a, b, c
		end
		calcs.calcFullDPS = calcs._tc_full_wrap
	end
	if calcs.perform == calcs._tc_perform_wrap then return end
	local perform = calcs.perform
	calcs._tc_perform_wrap = function(env, ...)
		local a, b, c = perform(env, ...)
		local skill = env and env.player and env.player.mainSkill
		if skill and env.player.output then
			-- Every calculation, including a comparison with other gear, keeps its own trap timing.
			local cd, uses = _tc_trap_throw(skill)
			env.player.output.TcTrapCooldown = cd
			env.player.output.TcTrapUses = uses
		end
		local out = calcs._tc_full_pass > 0 and env and env.player and env.player.output
		if out then
			-- Full DPS adds up these fields per skill, so they are corrected in place, in their own units.
			local share = _tc_time_hitting(out, skill)
			if share < 1 then
				local average = skill and skill.skillData and skill.skillData.showAverage
				local impale_per_second = _tc_num(out.ImpaleDPS) * (average and _tc_num(out.HitSpeed or out.Speed) or 1)
				local lost = (_tc_num(out.TotalDPS) + impale_per_second) * (1 - share)
				out.TotalDPS = _tc_num(out.TotalDPS) * share
				-- Full DPS adds ImpaleDPS as damage per second, so a skill shown per use gives it per second here.
				out.ImpaleDPS = out.ImpaleDPS and impale_per_second * share or nil
				if not average then
					out.CombinedDPS = math.max(0, _tc_num(out.CombinedDPS) - lost)
				end
			end
			local trap, _ = _tc_trap_share(out, skill)
			if trap < 1 then
				out.PoisonDPS = out.PoisonDPS and _tc_num(out.PoisonDPS) * trap or nil
				for _, ailment in ipairs({ "Ignite", "Bleed" }) do
					local seconds = _tc_num(out[ailment .. "Duration"])
					local up = seconds > 0 and math.min(1, seconds / _tc_num(out.TcTrapCooldown)) or trap
					out[ailment .. "DPS"] = out[ailment .. "DPS"] and _tc_num(out[ailment .. "DPS"]) * up or nil
				end
			end
		end
		return a, b, c
	end
	calcs.perform = calcs._tc_perform_wrap
end

-- Full DPS: corrected per skill as PoB2 adds it up (see above).
local function _tc_full_dps(out)
	return _tc_num(out.FullDPS)
end

local function _tc_combined_dps_raw(out)
	local _, ailments_lost = _tc_trap_share(out)
	local combined = math.max(0, _tc_num(out.CombinedDPS) - _tc_hits_lost(out) - ailments_lost)
	if combined <= 0 and out.Minion then -- the skill's damage is its minions'
		return _tc_num(out.Minion.CombinedDPS) * _tc_minion_count()
	end
	if not _tc_shows_average() then
		return combined
	end
	local impale = _tc_num(out.ImpaleDPS)
	local per_use = _tc_num(out.AverageDamage) + impale
	-- Here CombinedDPS is damage per use, so the share of time the skill can really be used applies to the per-second hits.
	local share = _tc_time_hitting(out)
	local raw = _tc_num(out.CombinedDPS)
	local per_second = (_tc_num(out.TotalDPS) + impale * _tc_num(out.HitSpeed or out.Speed)) * share + math.max(0, _tc_num(out.TotalDotDPS) - ailments_lost)
	if per_second <= 0 then
		return combined
	end
	-- CombinedDPS / per_use is the culling and reservation multiplier PoB2 applied.
	return per_second * ((per_use > 0 and raw > 0) and raw / per_use or 1)
end

-- PoB2 has no rate for some triggers and then shows the damage as if the skill were cast back to back. Energy bounds the real
-- rate, so estimate it from the meta gem's own numbers and one stated assumption. Nil when PoB2 has a rate or nothing triggers it.
-- Returns { rate, share (of PoB2's uses), energy_per_s, needed, assumption }.
-- How often your Persistent Minions can die at most: each one again as soon as it has revived. Returns deaths a second and the minions counted.
local function _tc_minion_deaths()
	local env = build.calcsTab and build.calcsTab.mainEnv
	local rate, bodies = 0, 0
	for _, active in ipairs(env and env.player and env.player.activeSkillList or {}) do
		local mods, cfg = active.skillModList, active.skillCfg
		if mods and mods:Flag(cfg, "RevivingMinion") then
			local base = mods:Override(cfg, "BaseReviveTime") or (active.skillTypes[SkillType.CreatesCompanion] and data.misc.CompanionRevivalTimeBase or data.misc.MinionRevivalTimeBase)
			local gem, group = active.activeEffect and active.activeEffect.srcInstance, active.socketGroup
			local count = math.max(1, _tc_num(group and group.groupCount or gem and gem.count, 1))
			rate, bodies = rate + count * calcLib.mod(mods, cfg, "MinionRevivalSpeed") / math.max(0.1, _tc_num(base, 1)), bodies + count
		end
	end
	return rate, bodies
end
local TC_ENERGY = {
	["Cast on Minion Death"] = { stat = "cast_on_minion_death_gain_1_energy_per_X_minion_relative_defensiveness_%", per_s = function(v) return 100 / v * (_tc_minion_deaths()) end,
		assumes = function()
			local rate, bodies = _tc_minion_deaths()
			if bodies == 0 then return "you have no minion that revives, so none can die and it never fires. Add Skeletons" end
			return string.format("each of your %d reviving minions dies as soon as it is back (one death every %.1f s) and is as tough as an ordinary minion. Fewer deaths mean less damage", bodies, 1 / rate)
		end },
	["Barrier Invocation"] = { stat = "barrier_invocation_gain_1_energy_per_X_energy_shield_damage_taken_when_hit", per_s = function(v, out) return _tc_num(out.EnergyShield) / v / 10 end,
		assumes = "hits take your whole Energy Shield once every 10 seconds" },
	["Reaper's Invocation"] = { needs_kills = true, stat = "melee_kill_invocation_gain_X_centienergy_per_monster_power_on_melee_kill", per_s = function(v) return v / 100 end,
		assumes = "one ordinary monster dies to your melee attacks every second. A lone boss gives no Energy" },
	["Spellslinger"] = { stat = "spellslinger_invocation_gain_X_centienergy_per_10ms_base_cast_time", per_s = function(v, out, skill)
			return v * math.max(1, _tc_num(out.Speed) * _tc_num(skill.activeEffect.grantedEffect.castTime, 1)) end,
		assumes = "you cast other spells without a pause" },
	["Feral Invocation"] = { stat = "feral_invocation_gain_1_energy_per_X_mana_spent", per_s = function(v, out) return _tc_num(out.ManaRegenRecovery) / v end,
		assumes = "you spend all the Mana you regenerate on other skills" },
	["Cast on Charm Use"] = { stat = nil, per_s = function(_, _, _, meta) return 5 * _tc_num(meta.skillData.energyPerCharmCharge) end,
		assumes = "your charms use 5 charges per second" },
	["Cast on Block"] = { assumes = "PoB2 finds no chance to block on this character, so nothing sets it off" },
}
-- The share of the time a storm or damage area is there when it goes off `rate` times a second. Nil for a skill that simply hits.
local function _tc_lasting_share(out, skill, rate)
	if not (skill.skillData and skill.skillData.hitTimeOverride) and _tc_num(out.TotalDot) <= 0 then return nil end
	local lasts = _tc_num(out.Duration)
	return math.min(1, rate * (lasts > 0 and lasts or 1))
end
local function _tc_trigger_estimate(out)
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local effect = skill and skill.activeEffect
	if not effect or not skill.socketGroup then return nil end
	local alone = tostring(skill.infoMessage2 or ""):find("Self%-Cast") ~= nil
	local visage = (skill.skillTypes or {})[SkillType.SupportedByFeralInvocation]
	if not alone and not visage then return nil end
	local meta
	for _, other in ipairs(env.player.activeSkillList or {}) do
		if other ~= skill and other.socketGroup == skill.socketGroup and other.skillTypes[SkillType.Meta] then meta = other break end
	end
	if not meta then return nil end
	local name = tostring(meta.activeEffect.grantedEffect.name)
	local rule = TC_ENERGY[name]
	local uses = _tc_num(out.Speed)
	if not rule or not rule.per_s then
		-- No skill that sets it off, or no Energy at all: it never fires.
		return { by = name, rate = 0, share = 0, energy_per_s = 0,
			assumption = rule and rule.assumes or "no other skill of this character sets it off, so it never fires. Add one that does" }
	end
	local stat = 0
	for _, set in ipairs(meta.activeEffect.grantedEffect.statSets or {}) do
		for _, st in ipairs(set.constantStats or {}) do
			if st[1] == rule.stat then stat = _tc_num(st[2]) end
		end
	end
	if rule.stat and stat <= 0 then return nil end
	local energy = rule.per_s(stat, out, skill, meta) * calcLib.mod(meta.skillModList, meta.skillCfg, "EnergyGenerated")
	local needed = 0
	for _, other in ipairs(env.player.activeSkillList) do
		if other.socketGroup == skill.socketGroup and other ~= meta and (other.skillData.energyPerCastTimeMs or (visage and other.skillTypes[SkillType.SupportedByFeralInvocation])) then
			local base = _tc_num(other.activeEffect.grantedEffect.castTime, 1)
			if visage then
				local weapon = env.player.weaponData1
				base = 1 / math.max(0.5, _tc_num(weapon and weapon.AttackRate, 1))
			end
			needed = needed + 100 * base + 200 * other.skillModList:Sum("BASE", other.skillCfg, "TotalCastTime")
		end
	end
	if needed <= 0 then needed = 100 end
	local rate = energy / needed
	local lasting = _tc_lasting_share(out, skill, rate)
	return { by = name, needs_kills = rule.needs_kills, rate = rate, share = lasting or (uses > 0 and math.min(1, rate / uses)) or 0, energy_per_s = energy, needed = needed,
		assumption = type(rule.assumes) == "function" and rule.assumes() or rule.assumes }
end

-- What PoB2 counts too much for a skill it has a trigger rate for: a storm or a damage-over-time area is shown as if one were
-- always there, however rarely it goes off.
local function _tc_trigger_excess(out)
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local data_ = skill and skill.skillData
	if not data_ or not data_.triggered or not out.SkillTriggerRate then return 0, 0 end
	local lasting = _tc_lasting_share(out, skill, _tc_num(out.SkillTriggerRate))
	if not lasting then return 0, 0 end
	return (data_.hitTimeOverride and _tc_num(out.TotalDPS) or 0) * (1 - lasting), _tc_num(out.TotalDot) * (1 - lasting)
end

-- Damage per second as the game deals it: an estimated trigger only counts as often as its Energy allows.
local function _tc_combined_dps(out)
	local estimate = _tc_trigger_estimate(out)
	local raw = _tc_combined_dps_raw(out)
	if estimate then return raw * estimate.share end
	local hits, dots = _tc_trigger_excess(out)
	return math.max(0, raw - hits - dots)
end

-- Leech per second, without the flat gains on hit. For a skill shown as average damage PoB2 gives the leech of one use:
-- no instant part per second, and the rest as if a leech were always running. Both follow from how often it hits.
local function _tc_leech_only(out, res)
	if tonumber(out[res .. "LeechGainRate"]) then return _tc_num(out[res .. "LeechRateTotal"]) end
	if _tc_num(out[res .. "LeechAmountTotal"]) <= 0 then return 0 end
	local hits = _tc_num(out.HitChance, 100) / 100 * _tc_num(out.HitSpeed or out.Speed)
	return _tc_num(out[res .. "LeechAmountInstant"]) * hits
		+ _tc_num(out[res .. "LeechRateOverTime"]) * math.min(1, hits * _tc_num(out[res .. "LeechDuration"]))
end

local function _tc_leech_rate(out, res)
	return tonumber(out[res .. "LeechGainRate"]) or (_tc_leech_only(out, res) + _tc_num(out[res .. "OnHitRate"]))
end

-- In a long boss fight regeneration continues during pauses, while leech is earned only during attacks.
-- Do not assume permanent flask charges. Campaign ranking still prioritises short bursts until level 45.
-- The skill that sets off a triggered main skill, and PoB2's own numbers for using it.
local function _tc_trigger_source()
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	local uuid = skill and skill.skillData and skill.skillData.triggerSourceUUID
	if not uuid then return nil end
	for _, other in ipairs(env.player.activeSkillList or {}) do
		if other ~= skill and cacheSkillUUID(other, env) == uuid then
			local cached = GlobalCache.cachedData[env.mode] and GlobalCache.cachedData[env.mode][uuid]
			return other, cached and cached.Env and cached.Env.player and cached.Env.player.output or nil
		end
	end
end

-- Whether the main skill is used in Demon Form. PoB2 has that setting on for every character, so the form has to be there too, and
-- the main skill has to be a Spell: any other skill ends the form.
local function _tc_in_timed_form()
	local player = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player
	local main = player and player.mainSkill
	if not main or not player.modDB:Flag(nil, "Condition:DemonForm") then return nil end
	for _, skill in ipairs(player.activeSkillList or {}) do
		if skill.activeEffect.grantedEffect.id == "DemonFormPlayer" then
			return skill == main or (main.skillTypes or {})[SkillType.Spell] or nil
		end
	end
end

-- Life a skill that costs Life can use up in each second of a 60 second fight besides what comes back: half of the pool and of what
-- the worn Life flasks hold when full. The other half has to keep the character alive. Charges gained in the fight are left out.
local function _tc_life_to_spend(out)
	if _tc_num(out.LifeCost) <= 0 and _tc_cost_per_s(out, "Life") <= 0 then return nil end
	local flasks = 0
	for _, name in ipairs({ "Flask 1", "Flask 2" }) do
		local slot = build.itemsTab.slots[name]
		local it = slot and build.itemsTab.items[slot.selItemId or 0]
		local held = it and it.base and it.base.flask and it.base.flask.life and it.flaskData
		if held and _tc_num(held.chargesUsed) > 0 then
			flasks = flasks + math.floor(_tc_num(held.chargesMax) / held.chargesUsed) * _tc_num(held.lifeBase)
		end
	end
	return (_tc_num(out.LifeUnreserved, _tc_num(out.Life)) + flasks) / 2 / 60
end

-- How much of a long fight the character can pay for. A triggered skill lasts as long as the one that sets it off, which the player pays for.
local function _tc_mana_share(out, drafting)
	if _tc_num(build.characterLevel, 1) < 45 then return 1 end
	-- A minion or totem pays when it is summoned or placed, not for each of its hits: PoB2's speed is theirs, not yours.
	local env = build.calcsTab and build.calcsTab.mainEnv
	local flags = env and env.player and env.player.mainSkill and env.player.mainSkill.skillFlags or {}
	if flags.minion or flags.totem or _tc_trigger_estimate(out) then return 1 end
	local source, used = _tc_trigger_source()
	local function share(resource, regen)
		local spend = _tc_num(out[resource .. "Cost"]) * _tc_num(out.Speed) + _tc_cost_per_s(out, resource)
		if used and not (source.skillFlags or source.activeEffect.statSet and source.activeEffect.statSet.skillFlags or {}).totem then
			spend = spend + _tc_num(used[resource .. "Cost"]) * _tc_num(used.Speed) + _tc_cost_per_s(used, resource)
		end
		if spend <= 0 then return 1 end
		local leech = _tc_leech_rate(out, resource)
		-- An unfinished character lacks its final recovery gear. Give burst damage a
		-- one-third weight only while choosing equipment and paths, never in reported DPS.
		if drafting then return math.min(1, math.max(0, (_tc_num(regen) + leech) / spend) + 1/3) end
		local net = spend - leech
		if net <= 0 then return 1 end
		return math.min(1, math.max(0, _tc_num(regen) / net))
	end
	return math.min(share("Mana", out.ManaRegenRecovery), share("Life", out.NetLifeRegen or out.LifeRegenRecovery))
end

-- PoB2 measures the main skill with its own weapon set, but auras and Spirit with the selected one. When they differ,
-- Spirit shows as unreserved, so always select the set the main skill uses.
local function _tc_select_main_weapon_set()
	local group = build.skillsTab and build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local item_set = build.itemsTab and build.itemsTab.activeItemSet
	if not group or not item_set then return end
	local set = build.skillsTab:GetSocketGroupWeaponSet(group)
	if item_set.weaponSet ~= set then
		item_set.weaponSet = set
		build.itemsTab:PopulateSlots()
		return true
	end
	return false
end

-- Every companion (and spectre) is the same skill, whose shared name PoB2 overwrites with the last minion it
-- calculated ("Companion: {0}" becomes "Companion: Mighty Silverfist" for every companion). Name the skill after the
-- minion this use of it summons, so the name matches the damage measured.
local function _tc_skill_display_name(act)
	local ge = act and act.activeEffect and act.activeEffect.grantedEffect
	if not ge then return nil end
	local name = tostring(ge.name or "")
	local base = tostring(ge.baseTypeName or name)
	local minion = act.minion and act.minion.minionData
	if minion and minion.name then
		if base:match("^Companion") or name:match("^Companion") then return "Companion: " .. minion.name end
		if base:match("^Spectre") or name:match("^Spectre") then return "Spectre: " .. minion.name end
	end
	return name
end

-- An ascendancy passive that offers a choice, in a build that does not say which option was taken.
local function _tc_choice_open(spec, node)
	return node.isMultipleChoiceVariant and not node.isQuestReward and not (spec.hashOverrides or {})[node.id]
end

-- PoB2 reads such a passive from the text it shows, which lists every option, so it would count them all. Only what the
-- passive gives with any option counts. And a passive can say that the skill it grants has no base Reservation.
local function _tc_install_choice_fix()
	local calcs = build and build.calcsTab and build.calcsTab.calcs
	if not calcs or not calcs.buildModListForNode or calcs.buildModListForNode == calcs._tc_node_wrap then return end
	local build_node = calcs.buildModListForNode
	calcs._tc_node_wrap = function(env, node, ...)
		if _tc_choice_open(build.spec, node) then node.modList = (build.spec.tree.nodes[node.id] or node).modList end
		local list = build_node(env, node, ...)
		if node.grantedSkills and node.grantedSkills[1] then
			for _, line in ipairs(node.sd or {}) do
				if line:lower():find("no base reservation", 1, true) then
					for _, skill in ipairs(node.grantedSkills) do skill.noReservation = true end
				end
			end
		end
		return list
	end
	calcs.buildModListForNode = calcs._tc_node_wrap
end

local function _tc_flush()
	if not build then return end
	_tc_install_full_dps_fix()
	_tc_install_choice_fix()
	_tc_select_main_weapon_set()
	build.modFlag = true
	build.buildFlag = true
	runCallback("OnFrame")
	-- The calculation can rule the main group out of the set it was measured with (a spear skill added while the
	-- sceptre set shows). Then the output belongs to a set the skill is not used in: measure again with its own set.
	if _tc_select_main_weapon_set() then
		build.modFlag = true
		build.buildFlag = true
		runCallback("OnFrame")
	end
end

local function _tc_resolve_class_and_asc(class_arg, ascend_arg)
	local tree = build.spec.tree
	local target_class_id = build.spec.curClassId or 2
	local target_asc_id = build.spec.curAscendClassId or 0

	if class_arg ~= nil and class_arg ~= "" then
		if type(class_arg) == "number" or tonumber(class_arg) then
			local cid = tonumber(class_arg)
			if tree.classes[cid] then
				target_class_id = cid
			end
		else
			local q = tostring(class_arg):lower():gsub("^%s+", ""):gsub("%s+$", "")
			local matched = false
			for cid, cls in pairs(tree.classes) do
				if cls.name and cls.name:lower() == q then
					target_class_id = cid
					matched = true
					break
				end
			end
			if not matched then
				-- Allow passing ascendancy name as class_arg (e.g. "Deadeye" or "Assassin")
				for cid, cls in pairs(tree.classes) do
					for aid, asc in pairs(cls.classes or {}) do
						if (asc.name and asc.name:lower() == q) or (asc.id and asc.id:lower() == q) then
							target_class_id = cid
							target_asc_id = aid
							matched = true
							break
						end
					end
					if matched then break end
				end
			end
			if not matched then
				return nil, nil, "Unknown class or ascendancy: " .. tostring(class_arg)
			end
		end
	end

	if ascend_arg ~= nil and ascend_arg ~= "" then
		local cls = tree.classes[target_class_id]
		if type(ascend_arg) == "number" or tonumber(ascend_arg) then
			local aid = tonumber(ascend_arg)
			if cls and cls.classes and cls.classes[aid] then
				target_asc_id = aid
			else
				return nil, nil, "Unknown ascendancy id: " .. tostring(ascend_arg)
			end
		else
			local q = tostring(ascend_arg):lower():gsub("^%s+", ""):gsub("%s+$", "")
			if q == "none" then
				target_asc_id = 0
			else
				local found = false
				for aid, asc in pairs(cls.classes or {}) do
					if (asc.name and asc.name:lower() == q) or (asc.id and asc.id:lower() == q) then
						target_asc_id = aid
						found = true
						break
					end
				end
				if not found then
					return nil, nil, "Unknown ascendancy '" .. tostring(ascend_arg) .. "' for class " .. tostring(cls.name)
				end
			end
		end
	elseif class_arg ~= nil and class_arg ~= "" and target_asc_id == build.spec.curAscendClassId and target_class_id ~= build.spec.curClassId then
		target_asc_id = 0
	end

	return target_class_id, target_asc_id, nil
end

-- One positive value for both hands, or nil when it is missing or the hands disagree.
local function _tc_same_hand_stat(out, stat)
	local top = tonumber(out[stat])
	if top then return top > 0 and top or nil end
	local a = out.MainHand and tonumber(out.MainHand[stat])
	local b = out.OffHand and tonumber(out.OffHand[stat])
	if a and b and math.abs(a - b) > 1e-9 * math.max(1, a, b) then return nil end
	local v = a or b
	return (v and v > 0) and v or nil
end

-- PoB keeps some attack stats per hand only. With two weapons, report the better hand.
local function _tc_hand_stat(out, stat)
	if out[stat] then return _tc_num(out[stat]) end
	return math.max(_tc_num(out.MainHand and out.MainHand[stat]), _tc_num(out.OffHand and out.OffHand[stat]))
end

-- PoB2 applies "on targets that are not Poisoned" to every hit unless the enemy is set to Poisoned, but a build that
-- poisons only gets it on the first.
-- Returns those passives as a node set and their names, or nil when there are none.
local function _tc_first_hit_passives(out)
	local env = build.calcsTab and build.calcsTab.mainEnv
	if not env then return nil end
	-- The skill that poisons can be another one that Full DPS includes.
	local poisons = _tc_num(out.PoisonDPS) > 0
	for _, entry in ipairs(out.SkillDPS or {}) do
		if entry.name == "Best Poison DPS" and _tc_num(entry.dps) > 0 then poisons = true end
	end
	local enemy = env.enemyDB
	if not poisons or (enemy and enemy:Flag(nil, "Condition:Poisoned")) then return nil end
	local nodes, names = {}, {}
	for _, node in pairs(env.allocNodes or {}) do
		for _, mod in ipairs(node.modList or {}) do
			local tag = type(mod[1]) == "table" and mod[1] or {}
			if tag.type == "ActorCondition" and tag.actor == "enemy" and tag.var == "Poisoned" and tag.neg then
				nodes[node] = true
				table.insert(names, node.dn or node.name or "?")
				break
			end
		end
	end
	if not next(nodes) then return nil end
	table.sort(names)
	return nodes, names
end

-- The same build without those passives and their names, or nil when there are none.
local function _tc_without_first_hit_passives(out)
	local nodes, names = _tc_first_hit_passives(out)
	if not nodes then return nil end
	local calc_func = build.calcsTab:GetMiscCalculator()
	return calc_func({ removeNodes = nodes }, true), names
end

-- The damage a build keeps up. Compare options with this, as the stats report it.
local function _tc_sustained_output()
	local out = build.calcsTab.mainOutput or {}
	return (_tc_without_first_hit_passives(out)) or out
end

-- What sets off the main skill, when it is triggered: PoB2's own Energy and trigger-rate model. `assumed_self_cast` means
-- PoB2 found no rate and shows the damage as if the player cast the skill back to back, which a triggered skill never does.
local function _tc_trigger_info(out)
	local env = build.calcsTab and build.calcsTab.mainEnv
	local skill = env and env.player and env.player.mainSkill
	if not skill then return nil end
	local by = skill.infoTrigger ~= "" and skill.infoTrigger or nil
	local alone = tostring(skill.infoMessage2 or ""):find("Self%-Cast") ~= nil
	local estimate = _tc_trigger_estimate(out)
	if estimate then
		return { by = estimate.by, estimated = true, triggers_per_s = estimate.rate, energy_per_s = estimate.energy_per_s,
			energy_needed = estimate.needed, assumption = estimate.assumption, message = skill.infoMessage and tostring(skill.infoMessage) or nil }
	end
	if not alone and not (by and skill.skillData and skill.skillData.triggered) then return nil end
	local source, used = _tc_trigger_source()
	return {
		by = by,
		source_skill = source and source.activeEffect.grantedEffect.name or nil,
		-- below 1, Mana or Life runs out for the skill the player presses, and both it and the trigger drop to this share
		kept_up_share = used and _tc_mana_share(out) or nil,
		source_mana_per_s = used and _tc_num(used.ManaCost) * _tc_num(used.Speed) + _tc_cost_per_s(used, "Mana") or nil,
		assumed_self_cast = alone or nil,
		message = skill.infoMessage and tostring(skill.infoMessage) or nil,
		triggers_per_s = not alone and _tc_num(out.SkillTriggerRate or (skill.skillData and skill.skillData.triggerRate)) or nil,
		trigger_rate_cap = out.TriggerRateCap and out.TriggerRateCap < math.huge and _tc_num(out.TriggerRateCap) or nil,
		energy_per_s = out.EnergyPerSecond and _tc_num(out.EnergyPerSecond) or nil,
		energy_needed = out.MaxEnergy and _tc_num(out.MaxEnergy) or nil,
	}
end

-- Every skill of a group in PoB2's order, which is what main_active_skill counts: a meta gem or totem comes first and the skill
-- socketed in it, which deals the damage, after it.
local function _tc_group_skills(grp)
	local list = grp and grp.displaySkillList
	if not list or #list < 2 then return nil end
	local out, first = {}, grp.gemList[1]
	for i, act in ipairs(list) do
		local ge = act.activeEffect and act.activeEffect.grantedEffect
		local src = act.activeEffect and act.activeEffect.srcInstance
		local types = act.skillTypes or (ge and ge.skillTypes) or {}
		local carried = nil -- the first gem of the group works on this skill: it is legally socketed in it
		for _, eff in ipairs(act.effectList or {}) do
			if i > 1 and first and eff.srcInstance == first and src ~= first then carried = true end
		end
		table.insert(out, {
			index = i,
			name = _tc_skill_display_name(act) or "",
			id = ge and ge.id or nil,
			gem = src and src.nameSpec or nil,
			triggered = (types[SkillType.Triggered] or act.triggeredBy ~= nil) or nil,
			totem = types[SkillType.UsedByTotem] or nil,
			minion = act.minion ~= nil or nil,
			carried = carried,
		})
	end
	return out
end

-- Everything below measures a changed build without PoB2's full recalculation. That one calculates every skill of the build,
-- several times; a comparison needs the main skill once. PoB2's calculator mode reads the worn items, the gems and the config
-- as they are at that moment, so a change is made in place, calculated and taken back.

-- What the calculation makes PoB2 add or take away by itself: skills that items and passives grant, a weapon's default
-- attack, and the off hand that only a keystone allows. Only PoB2's main mode does that (see _tc_sync).
local TC_WEAPON_FLAGS = { "GiantsBlood", "InstrumentsOfPower", "LordOfTheWilds", "ArcaneArchery" }
-- A keystone is only a name until PoB2 calculates (mergeKeystones), so before that its own lines are read from the tree.
local function _tc_flag(env, flag)
	if env.modDB:Flag(nil, flag) then return true end
	for _, name in ipairs(env.modDB:List(nil, "Keystone")) do
		local keystone = env.spec.tree.keystoneMap[name]
		for _, mod in ipairs(keystone and keystone.modList or {}) do
			if mod.name == flag and mod.value then return true end
		end
	end
	return false
end
local function _tc_signature(env)
	local list = {}
	for _, skill in ipairs(env.grantedSkills or {}) do
		if skill.source ~= "Default Attack" then
			table.insert(list, tostring(skill.source) .. "|" .. tostring(skill.slotName) .. "|" .. tostring(skill.skillId) .. "|" .. tostring(skill.level))
		end
	end
	local tab = build.itemsTab
	for _, pair in ipairs({ { "Weapon 1", "Weapon 2" }, { "Weapon 1 Swap", "Weapon 2 Swap" } }) do
		local a, b = tab.slots[pair[1]], tab.slots[pair[2]]
		local main, off = itemLib.getDefaultSkills(a and tab.items[a.selItemId or 0], b and tab.items[b.selItemId or 0])
		for hand, gems in ipairs({ main or {}, off or {} }) do
			for _, gem in ipairs(gems) do
				if gem then table.insert(list, pair[hand] .. "|" .. tostring(gem.grantedEffectId)) end
			end
		end
	end
	for _, flag in ipairs(TC_WEAPON_FLAGS) do
		if _tc_flag(env, flag) then table.insert(list, flag) end
	end
	table.sort(list)
	return table.concat(list, ";")
end

-- The set the main skill is used in, as _tc_select_main_weapon_set does, without rebuilding the item lists.
local function _tc_use_main_weapon_set()
	local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local item_set = build.itemsTab.activeItemSet
	if group and item_set then item_set.weaponSet = build.skillsTab:GetSocketGroupWeaponSet(group) end
end

-- Take off what the changed build cannot wear (a shield next to a bow). Returns the slots, or nil.
local function _tc_drop_invalid(env)
	local flags = {
		giantsBlood = _tc_flag(env, "GiantsBlood"), instrumentsOfPower = _tc_flag(env, "InstrumentsOfPower"),
		lordOfTheWilds = _tc_flag(env, "LordOfTheWilds"), arcaneArchery = _tc_flag(env, "ArcaneArchery"),
	}
	local tab, dropped = build.itemsTab, nil
	for _, slot in ipairs(tab.orderedSlots) do
		local item = not slot.nodeId and tab.items[slot.selItemId or 0]
		if item and not tab:IsItemValidForSlot(item, slot.slotName, nil, flags) then
			slot.selItemId = 0
			if tab.activeItemSet[slot.slotName] then tab.activeItemSet[slot.slotName].selItemId = 0 end
			dropped = dropped or {}
			table.insert(dropped, slot.slotName)
		end
	end
	return dropped
end

-- Let PoB2 add and remove the groups that items, passives and weapons grant, and count the support gems.
local function _tc_sync(override)
	_tc_use_main_weapon_set()
	build.calcsTab.calcs.initEnv(build, "MAIN", copyTable(override or {}, true))
	_tc_use_main_weapon_set()
end

-- PoB2's view of the build as it stands now plus `override` (passives). `state.signature` says which granted skills the
-- build's group list holds; `state.items` that worn items changed. Nothing is calculated yet: see _tc_run.
local function _tc_env(override, state)
	_tc_install_full_dps_fix()
	local calcs = build.calcsTab.calcs
	for _ = 1, 6 do
		_tc_use_main_weapon_set()
		local env, player, enemy, minion = calcs.initEnv(build, "CALCULATOR", copyTable(override or {}, true))
		local dropped = (state.items or state.nodes) and _tc_drop_invalid(env)
		if dropped then
			state.unequipped = state.unequipped or {}
			for _, name in ipairs(dropped) do table.insert(state.unequipped, name) end
		else
			local signature = _tc_signature(env)
			if state.signature == nil then state.signature = signature end
			if signature == state.signature then return env, { cachedPlayerDB = player, cachedEnemyDB = enemy, cachedMinionDB = minion } end
			_tc_sync(override)
			state.synced = true
			state.signature = signature
		end
	end
	error("PoB2 does not settle on one set of granted skills for this change", 0)
end

-- Calculate it. With `full` the groups ticked for Full DPS are added; `skip_ehp` leaves out effective HP and hits survived.
local function _tc_perform(env, cached, override, full, skip_ehp)
	local calcs = build.calcsTab.calcs
	env.triggerSourceCache = {}
	calcs.perform(env, skip_ehp)
	local out = env.player.output
	if full then
		local ticked = false
		for _, group in ipairs(build.skillsTab.socketGroupList) do ticked = ticked or group.includeInFullDPS == true end
		if ticked then
			local sum = calcs.calcFullDPS(build, "CALCULATOR", copyTable(override or {}, true), {
				cachedPlayerDB = cached.cachedPlayerDB, cachedEnemyDB = cached.cachedEnemyDB, cachedMinionDB = cached.cachedMinionDB,
				triggerSourceCache = env.triggerSourceCache,
			})
			out.SkillDPS, out.FullDPS, out.FullDotDPS = sum.skills, sum.combinedDPS, sum.TotalDotDPS
		end
	end
	return out
end

-- Call fn while the build's stats are read from `env`: the helpers above take the main skill from there.
local function _tc_reading(env, fn, ...)
	local tab = build.calcsTab
	local before = tab.mainEnv
	tab.mainEnv = env
	local ok, a, b, c, d = pcall(fn, ...)
	tab.mainEnv = before
	if not ok then error(a, 0) end
	return a, b, c, d
end

-- Returns the whole output (defences, costs), the damage output (without passives that only raise the first hit) and the env.
local function _tc_run(override, state, full, skip_ehp, env, cached)
	if not env then env, cached = _tc_env(override, state) end
	local whole = _tc_perform(env, cached, override, full, skip_ehp)
	local first_hit = _tc_reading(env, _tc_first_hit_passives, whole)
	if not first_hit then return whole, whole, env end
	local without = copyTable(override or {}, true)
	without.removeNodes = copyTable(without.removeNodes or {}, true)
	for node in pairs(first_hit) do without.removeNodes[node] = true end
	if without.addNodes then
		local kept = {}
		for node in pairs(without.addNodes) do
			if not first_hit[node] then kept[node] = true end
		end
		without.addNodes = kept
	end
	local _, player, enemy, minion
	_, player, enemy, minion = build.calcsTab.calcs.initEnv(build, "CALCULATOR", copyTable(without, true))
	local hit = _tc_perform(_, { cachedPlayerDB = player, cachedEnemyDB = enemy, cachedMinionDB = minion }, without, full, true)
	return whole, hit, env
end

-- The minions a build's damage comes from, and their damage together when other groups are ticked for Full DPS too. The same for a
-- triggered skill and what sets it off, with what PoB2 knows about the trigger as the third result.
local function _tc_minion_summary(dps_out)
	local minion = nil
	local all_minions = nil -- a summoner's damage is every kind of minion at once, not only the selected one
	if dps_out.Minion and _tc_num(dps_out.CombinedDPS) <= 0 then
		local count = _tc_minion_count()
		local env_ = build.calcsTab.mainEnv
		local _, kept_up_from, limit = _tc_spirits_kept_up(env_, env_ and env_.player and env_.player.mainSkill)
		local each = _tc_num(dps_out.Minion.CombinedDPS)
		local active = build.calcsTab.mainEnv and build.calcsTab.mainEnv.minion
		local full = _tc_full_dps(dps_out)
		local main_group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		if full > 0 then
			all_minions = (main_group and main_group.includeInFullDPS) and math.max(full, each * count) or full + each * count
		end
		minion = {
			name = active and active.minionData and active.minionData.name or nil,
			count = count,
			kept_up = kept_up_from and string.format("%.1f of at most %d stay up while %s is cast without a pause", count, limit or count, kept_up_from) or nil,
			dps_each = each,
			life = _tc_num(dps_out.Minion.Life),
			note = (all_minions and string.format("combined_dps is all the minions together: these (%.0f) and the other groups ticked for Full DPS. It is not the character's own damage.", each * count))
				or (each > 0 and "combined_dps is the damage of these minions together, not of the character.")
				or "PoB2 shows no damage for this minion skill, so the 0 does not mean it deals none. Try another skill_part, stat_set_index or the minion's own skill.",
		}
	end
	-- A triggered skill and the skill that sets it off are one rotation: with the other groups ticked for Full DPS, both count.
	local trigger = _tc_trigger_info(dps_out)
	if trigger and not minion then
		trigger.triggered_dps = _tc_combined_dps(dps_out)
		local group_ = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		local full = _tc_full_dps(dps_out)
		if full > 0 and group_ and not group_.includeInFullDPS then
			trigger.other_skills_dps = full
			all_minions = full + trigger.triggered_dps
			trigger.note = string.format("combined_dps is the triggered skill (%.0f) and the skills ticked for Full DPS that are used with it (%.0f).", trigger.triggered_dps, full)
		end
	end
	return minion, all_minions, trigger
end

local function _tc_collect_stats_table()
	local out = build.calcsTab and build.calcsTab.mainOutput or {}
	local spec = build.spec
	local cls = spec and spec.tree and spec.tree.classes[spec.curClassId]
	local asc = cls and cls.classes and cls.classes[spec.curAscendClassId]

	local alloc_ids = {}
	local asc_points = 0
	local tree_points = 0
	for nid, node in pairs(spec.allocNodes or {}) do
		-- Quest rewards are free nodes beside the tree: nobody paths to them or spends points on them.
		if not node.isQuestReward then table.insert(alloc_ids, nid) end
		if node.type ~= "ClassStart" and node.type ~= "AscendClassStart" and not node.isFreeAllocate then
			if node.ascendancyName then
				asc_points = asc_points + 1
			else
				tree_points = tree_points + 1
			end
		end
	end
	table.sort(alloc_ids)

	local main_group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
	local main_skill_name = ""
	local main_skill_stat_set_index = 1
	local main_skill_stat_set_label = ""
	local main_available_stat_sets = {}
	if main_group and main_group.displaySkillList and main_group.displaySkillList[main_group.mainActiveSkill or 1] then
		local act = main_group.displaySkillList[main_group.mainActiveSkill or 1]
		local age = act.activeEffect and act.activeEffect.grantedEffect
		main_skill_name = (age and _tc_skill_display_name(act)) or main_group.label or ""
		local ss_idx = (act.activeEffect and act.activeEffect.statSet and act.activeEffect.statSet.index) or 1
		main_skill_stat_set_index = tonumber(ss_idx) or 1
		if age and age.statSets then
			if age.statSets[main_skill_stat_set_index] and age.statSets[main_skill_stat_set_index].label then
				main_skill_stat_set_label = tostring(age.statSets[main_skill_stat_set_index].label)
			end
			if #age.statSets > 1 then
				for i, ss in ipairs(age.statSets) do
					table.insert(main_available_stat_sets, {
						index = i,
						label = tostring(ss.label or ("Set " .. tostring(i))),
					})
				end
			end
		end
	elseif main_group and main_group.gemList and main_group.gemList[1] then
		main_skill_name = main_group.gemList[1].nameSpec or ""
	end

	local skills_summary = {}
	local active_ge_ids = {}
	for idx, grp in ipairs(build.skillsTab.socketGroupList or {}) do
		local g_list = {}
		-- Supports PoB2 applies to a skill of this group: a support that fits none of them does nothing.
		local applied, has_actives = {}, false
		for _, active in ipairs(build.calcsTab.mainEnv and build.calcsTab.mainEnv.player.activeSkillList or {}) do
			if active.socketGroup == grp then
				has_actives = true
				for _, eff in ipairs(active.effectList or {}) do
					if eff.srcInstance then applied[eff.srcInstance] = true end
				end
			end
		end
		for _, gem in ipairs(grp.gemList or {}) do
			local ge = gem.grantedEffect or (gem.gemData and gem.gemData.grantedEffect) or (gem.skillId and build.data.skills[gem.skillId])
			local ge_id = (ge and ge.id) or (gem.gemData and gem.gemData.grantedEffectId) or gem.skillId
			if ge_id then active_ge_ids[tostring(ge_id)] = true end
			if gem.gemData and gem.gemData.additionalGrantedEffectId1 then
				active_ge_ids[tostring(gem.gemData.additionalGrantedEffectId1)] = true
			end
			if gem.gemData and gem.gemData.additionalGrantedEffectId2 then
				active_ge_ids[tostring(gem.gemData.additionalGrantedEffectId2)] = true
			end
			local cur_ss_idx = 1
			local cur_ss_label = nil
			local avail_sets = nil
			if ge and ge.id and gem.statSet and gem.statSet[ge.id] then
				cur_ss_idx = tonumber(gem.statSet[ge.id]) or 1
			end
			if ge and ge.statSets then
				if ge.statSets[cur_ss_idx] and ge.statSets[cur_ss_idx].label then
					cur_ss_label = tostring(ge.statSets[cur_ss_idx].label)
				end
				if #ge.statSets > 1 then
					avail_sets = {}
					for i, ss in ipairs(ge.statSets) do
						table.insert(avail_sets, {
							index = i,
							label = tostring(ss.label or ("Set " .. tostring(i))),
						})
					end
				end
			end
			table.insert(g_list, {
				name = gem.nameSpec or "",
				gem_id = gem.gemId or (gem.gemData and gem.gemData.id) or nil,
				variant_id = gem.gemData and gem.gemData.variantId or nil,
				granted_effect_id = ge_id,
				level = gem.level or 1,
				-- attributes the gem asks for at this level
				needs = not (ge and ge.support) and gem.reqStr and { str = gem.reqStr, dex = gem.reqDex, int = gem.reqInt } or nil,
				quality = gem.quality or 0,
				enabled = gem.enabled ~= false,
				count = (gem == grp.gemList[1] and grp.groupCount) or gem.count or 1,
				support = ge and ge.support or false,
				stat_set_index = cur_ss_idx,
				stat_set_label = cur_ss_label,
				available_stat_sets = avail_sets,
				skill_part = gem.skillPart,
				stage_count = gem.skillStageCount,
				err = gem.errMsg,
				not_applied = (ge and ge.support and gem.enabled ~= false and has_actives and not applied[gem]) or nil,
			})
		end
		local spirit_reserved = 0 -- supports and efficiency included
		for _, active in ipairs(build.calcsTab.mainEnv and build.calcsTab.mainEnv.player.activeSkillList or {}) do
			if active.socketGroup == grp then
				spirit_reserved = spirit_reserved + _tc_num(active.skillData and active.skillData.SpiritReservedBase)
			end
		end
		table.insert(skills_summary, {
			spirit_reserved = spirit_reserved > 0 and spirit_reserved or nil,
			index = idx,
			label = grp.label or "",
			enabled = grp.enabled ~= false,
			include_in_full_dps = grp.includeInFullDPS == true,
			slot = grp.slot,
			weapon_set = not build.skillsTab:IsSocketGroupInAllWeaponSets(grp) and build.skillsTab:GetSocketGroupWeaponSet(grp) or nil,
			effective_weapon_set = build.itemsTab.activeItemSet.weaponSet,
			is_main = (idx == build.mainSocketGroup),
			main_active_skill = grp.mainActiveSkill or 1,
			active_skills = _tc_group_skills(grp),
			gems = g_list,
			-- PoB2 adds groups like Thorns by itself; their gem has no name and nothing is socketed
			added_by_pob2 = (#g_list == 1 and g_list[1].name == "" and grp.source ~= nil) or nil,
			-- An item or passive grants the skill: PoB2 owns the group and remakes it when it is removed.
			granted = grp.source ~= nil or nil,
			default_attack = grp.source == "Default Attack" or nil,
		})
	end

	-- Sustained damage is the headline. The higher first-hit figure is reported separately.
	local sustained, first_hit_passives = _tc_without_first_hit_passives(out)
	local first_hit_only = sustained and {
		passives = first_hit_passives,
		combined_dps = _tc_combined_dps(out),
		full_dps = _tc_full_dps(out),
		note = "These passives only work on enemies that are not Poisoned yet, so combined_dps and full_dps leave them out.",
	} or nil
	local dps_out = sustained or out

	-- PoB2 keeps minion damage apart from the character's own, which is 0 for these skills.
	local minion, all_minions, trigger = _tc_minion_summary(dps_out)

	local full_dps_breakdown = {}
	for _, entry in ipairs(dps_out.SkillDPS or {}) do
		table.insert(full_dps_breakdown, {
			name = tostring(entry.name or ""),
			dps = _tc_num(entry.dps),
			count = _tc_num(entry.count, 1),
			trigger = entry.trigger and tostring(entry.trigger) or nil,
			skill_part = entry.skillPart and tostring(entry.skillPart) or nil,
		})
	end

	local inferred_used = {}
	for _, info in pairs(_tc_inferred_base_flags or {}) do
		if active_ge_ids[info.skill_id] then
			table.insert(inferred_used, info)
		end
	end
	table.sort(inferred_used, function(a, b)
		if a.skill_id ~= b.skill_id then return a.skill_id < b.skill_id end
		return (a.stat_set_index or 1) < (b.stat_set_index or 1)
	end)

	local resists_ignored = {}
	local player = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player
	for _, element in ipairs({ "Fire", "Cold", "Lightning" }) do
		if player and player.modDB and player.modDB:Flag(nil, "SelfIgnore" .. element .. "Resistance") then
			table.insert(resists_ignored, element:lower())
		end
	end

	local quest_spirit = 0
	if player and player.modDB then
		for _, entry in ipairs(player.modDB:Tabulate("BASE", nil, "Spirit")) do
			local node = spec.nodes[tonumber(tostring(entry.mod.source or ""):match("^Tree:(%d+)")) or 0]
			if node and node.isQuestReward then
				quest_spirit = quest_spirit + (tonumber(entry.value) or 0)
			end
		end
	end

	local function item_mods(it)
		local mods = {}
		for _, list in ipairs({ it.enchantModLines or {}, it.runeModLines or {}, it.implicitModLines or {}, it.explicitModLines or {} }) do
			for _, ml in ipairs(list) do
				if ml.line and not ml.disabled and it:CheckModLineVariant(ml) then
					local text = ml.line
					if ml.range and text:find("%(") then text = itemLib.applyRange(text, ml.range, ml.valueScalar) end
					table.insert(mods, (ml.rune and "Rune: " or "") .. text)
				end
			end
		end
		return mods
	end

	local equipment = {}
	for slot_name, slot in pairs(build.itemsTab.slots or {}) do
		if slot.selItemId and slot.selItemId ~= 0 then
			local it = build.itemsTab.items[slot.selItemId]
			if it then
				equipment[slot_name] = {
					name = it.name or "",
					base_name = it.baseName or "",
					rarity = it.rarity or "",
					type = it.type or "",
					mods = item_mods(it),
				}
			end
		end
	end
	for nid, sock in pairs(build.itemsTab.sockets or {}) do
		if sock.selItemId and sock.selItemId ~= 0 then
			local it = build.itemsTab.items[sock.selItemId]
			if it then
				equipment["Jewel " .. tostring(nid)] = {
					name = it.name or "",
					base_name = it.baseName or "",
					rarity = it.rarity or "",
					type = it.type or "",
					mods = item_mods(it),
				}
			end
		end
	end

	local warnings = {}
	-- What asks for more of an attribute than the character has, so the player knows what to fix.
	local function needed_by(attr, have)
		local env = build.calcsTab and build.calcsTab.mainEnv
		local over, top, top_name, seen = {}, 0, nil, {}
		for _, r in ipairs(env and env.requirementsTable or {}) do
			local v = tonumber(r[attr]) or 0
			if v > 0 then
				local name = r.source
				if r.sourceItem then
					name = string.format("%s (%s)", r.sourceItem.name or "an item", tostring(r.sourceSlot or "item"))
				elseif r.sourceGem then
					local gem = r.sourceGem
					name = string.format("%s level %s", (gem.gemData and gem.gemData.name) or gem.nameSpec or "a gem", tostring(gem.level or "?"))
				end
				if v > have and not seen[name] then seen[name] = true; table.insert(over, name) end
				if v > top then top, top_name = v, name end
			end
		end
		if #over == 0 and top_name then over[1] = top_name end
		return #over > 0 and (" (needed by " .. table.concat(over, ", ") .. ")") or ""
	end
	local str_v = _tc_num(out.Str)
	local dex_v = _tc_num(out.Dex)
	local int_v = _tc_num(out.Int)
	local req_str = _tc_num(out.ReqStr)
	local req_dex = _tc_num(out.ReqDex)
	local req_int = _tc_num(out.ReqInt)
	if req_str > str_v then table.insert(warnings, string.format("Unmet Strength: %d / %d", str_v, req_str) .. needed_by("Str", str_v)) end
	if req_dex > dex_v then table.insert(warnings, string.format("Unmet Dexterity: %d / %d", dex_v, req_dex) .. needed_by("Dex", dex_v)) end
	if req_int > int_v then table.insert(warnings, string.format("Unmet Intelligence: %d / %d", int_v, req_int) .. needed_by("Int", int_v)) end
	local spirit_total = _tc_num(out.Spirit)
	local spirit_unres = _tc_num(out.SpiritUnreserved, spirit_total)
	if spirit_unres < 0 then table.insert(warnings, string.format("Negative unreserved Spirit: %d", spirit_unres)) end
	local mana_unres = _tc_num(out.ManaUnreserved, _tc_num(out.Mana))
	if mana_unres < 0 then table.insert(warnings, string.format("Negative unreserved Mana: %d", mana_unres)) end
	local life_unres = _tc_num(out.LifeUnreserved, _tc_num(out.Life))
	if life_unres <= 0 and _tc_num(out.Life) > 0 then table.insert(warnings, string.format("Unreserved Life <= 0: %d", life_unres)) end
	if asc_points > 8 then
		table.insert(warnings, string.format("%d ascendancy points are spent, but the game gives 8 at most. Remove ascendancy passives, including the small ones that connect them.", asc_points))
	end

	-- Ordinary supports may sit in any number of skills. A lineage support may not, and PoB2 counts every copy anyway.
	local lineage_copies = build.calcsTab.mainEnv and build.calcsTab.mainEnv.modDB:Sum("BASE", nil, "MaxLineageCount") or 1
	local lineage_worn = {}
	for _, grp in ipairs(build.skillsTab.socketGroupList or {}) do
		for _, gem in ipairs(grp.enabled ~= false and grp.gemList or {}) do
			local ge = gem.enabled ~= false and gem.gemData and gem.gemData.grantedEffect
			if ge and ge.support and ge.isLineage then lineage_worn[gem.gemData.name] = (lineage_worn[gem.gemData.name] or 0) + 1 end
		end
	end
	for name, worn in pairs(lineage_worn) do
		if worn > lineage_copies then
			table.insert(warnings, string.format("%s is a lineage support and is socketed %d times, but this character can use only %d. PoB2 counts them all.", name, worn, lineage_copies))
		end
	end

	-- PoB2 applies these supports' bonuses but not the condition that blocks the skill between uses.
	local usage_limits = {}
	local usage_skill = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player
		and build.calcsTab.mainEnv.player.mainSkill
	for _, eff in ipairs(usage_skill and usage_skill.effectList or {}) do
		local ge = eff.grantedEffect
		local set = ge and ge.support and ge.statSets and ge.statSets[1]
		for _, stat in ipairs(set and set.constantStats or {}) do
			if stat[1] == "skill_unusable_until_moved_X_distance" and _tc_num(stat[2]) > 0 then
				local cap = 37 * _tc_num(out.EffectiveMovementSpeedMod, 1) / stat[2]
				table.insert(usage_limits, { support = ge.name, kind = "move", amount = stat[2], max_uses_per_second = cap })
				if _tc_num(out.Speed) > cap then
					table.insert(warnings, string.format(
						"%s: the skill cannot be used again until you move %g metres, about %.2f uses per second at most. PoB2 ignores this and counts %.2f, so the damage shown is about %.1f times too high.",
						ge.name, stat[2] / 10, cap, _tc_num(out.Speed), _tc_num(out.Speed) / cap))
				end
			elseif stat[1] == "support_combo_finisher_required_number_of_combo_stacks" and _tc_num(stat[2]) > 0 then
				table.insert(usage_limits, { support = ge.name, kind = "combo", amount = stat[2] })
				table.insert(warnings, string.format(
					"%s: each use needs %d Combo, built with hits from other attacks. PoB2 ignores this, so the damage shown assumes the skill is always ready.",
					ge.name, stat[2]))
			end
		end
	end

	-- What the build itself does not say. These stay until it does (quest_rewards.build_warnings leaves them out).
	local quest_note, choice_notes = _tc_quest_note(), {}
	if quest_note then table.insert(warnings, quest_note) end
	for id, node in pairs(spec.allocNodes or {}) do
		if _tc_choice_open(spec, node) then
			local whole = spec.tree.nodes[id]
			table.insert(choice_notes, string.format("%s (%d) lets the character choose one of: %s. This build does not say which, so none of them is counted. Set the option the character took.",
				whole.dn, id, table.concat(_tc_choice_labels(whole), ", ")))
		end
	end
	table.sort(choice_notes)
	for _, note in ipairs(choice_notes) do table.insert(warnings, note) end

	return {
		quest_note = quest_note,
		choice_notes = #choice_notes > 0 and choice_notes or nil,
		character = {
			name = build.buildName or "Unnamed build",
			level = build.characterLevel or 1,
			class_id = spec.curClassId,
			class_name = cls and cls.name or "",
			ascendancy_id = spec.curAscendClassId,
			ascendancy_name = asc and asc.name or "None",
			tree_version = spec.treeVersion,
			passive_points_used = tree_points,
			ascendancy_points_used = asc_points,
			allocated_node_ids = alloc_ids,
			level_auto = build.characterLevelAutoMode == true,
			lineage_copies = lineage_copies ~= 1 and lineage_copies or nil,
		},
		offense = {
			main_skill_name = main_skill_name,
			main_socket_group = build.mainSocketGroup or 1,
			main_skill_stat_set_index = main_skill_stat_set_index,
			main_skill_stat_set_label = main_skill_stat_set_label,
			available_stat_sets = main_available_stat_sets,
			total_dps = (_tc_num(dps_out.TotalDPS) - (_tc_trigger_excess(dps_out))) * _tc_time_hitting(dps_out) * ((_tc_trigger_estimate(dps_out) or {}).share or 1),
			combined_dps = all_minions or _tc_combined_dps(dps_out),
			-- The main skill's damage over a long fight, with what its mana pays for (the gear and passive rankings use it).
			kept_up_dps = (all_minions or _tc_combined_dps(dps_out)) * _tc_mana_share(build.calcsTab.mainOutput or {}),
			time_hitting = _tc_time_hitting(dps_out),
			time_hitting_estimated = select(2, _tc_time_hitting(dps_out)) or nil,
			first_hit_only = first_hit_only,
			minion = minion,
			trigger = trigger,
			usage_limits = #usage_limits > 0 and usage_limits or nil,
			shows_average_damage = _tc_shows_average(),
			charged_in_stages = _tc_charged_in_stages(),
			ailment_threshold = _tc_num(out.EnemyAilmentThreshold),
			revive_seconds = _tc_num(out.MinionRevivalSpeed),
			rain_projectiles = _tc_rain_projectiles(out),
			-- PoB2 shows one totem's damage. With more allowed, the player places them all.
			totems_allowed = _tc_totems_allowed(out),
			trap_cooldown = (_tc_num(out.TcTrapCooldown) > 0) and _tc_num(out.TcTrapCooldown) or nil,
			stored_uses = (_tc_num(out.TcTrapCooldown) > 0) and out.TcTrapUses or nil,
			trap_throw_skill = (_tc_num(out.TcTrapCooldown) > 0) and _tc_trap_throw_index() or nil,
			enemy = build.configTab and build.configTab.input and build.configTab.input.enemyIsBoss or nil,
			full_dps = _tc_full_dps(dps_out),
			full_dps_breakdown = full_dps_breakdown,
			full_dot_dps = _tc_num(dps_out.FullDotDPS),
			total_dot_dps = _tc_num(dps_out.TotalDotDPS or dps_out.TotalDot),
			average_hit = _tc_hand_stat(dps_out, "AverageHit"),
			average_damage = _tc_num(dps_out.AverageDamage),
			speed = _tc_num(out.Speed),
			hit_speed = _tc_num(out.HitSpeed or out.Speed),
			crit_chance = _tc_num(dps_out.CritChance),
			pre_effective_crit_chance = _tc_hand_stat(dps_out, "PreEffectiveCritChance"),
			crit_multiplier = _tc_num(dps_out.CritMultiplier),
			hit_chance = _tc_num(out.HitChance),
			bleed_dps = _tc_num(dps_out.BleedDPS),
			ignite_dps = _tc_num(dps_out.IgniteDPS),
			poison_dps = _tc_num(dps_out.PoisonDPS),
			poison_chance = _tc_num(dps_out.PoisonChance),
			shock_chance_on_hit = _tc_hand_stat(out, "ShockChanceOnHit"),
			ignite_chance_on_hit = _tc_hand_stat(out, "IgniteChanceOnHit"),
			freeze_chance_on_hit = _tc_hand_stat(out, "FreezeChanceOnHit"),
			mana_cost = _tc_num(out.ManaCost),
			life_cost = _tc_num(out.LifeCost),
			-- Only channelled skills cost per second; every other skill costs mana_cost per use.
			mana_cost_while_channelling = _tc_cost_per_s(out, "Mana"),
			life_cost_while_channelling = _tc_cost_per_s(out, "Life"),
			mana_spent_per_s = _tc_num(out.ManaCost) * _tc_num(out.Speed) + _tc_cost_per_s(out, "Mana"), -- used back to back
			cast_rate = _tc_num(out.CastRate or (out.MainHand and out.MainHand.CastRate) or out.Speed),
			es_cost = _tc_num(out.ESCost),
			cooldown = _tc_num(out.Cooldown),
			aoe_radius_m = _tc_num(out.AreaOfEffectRadiusMetres),
		},
		defense = {
			life = _tc_num(out.Life),
			life_unreserved = life_unres,
			mana = _tc_num(out.Mana),
			mana_unreserved = mana_unres,
			energy_shield = _tc_num(out.EnergyShield),
			es_recovery_cap = _tc_num(out.EnergyShieldRecoveryCap, out.EnergyShield),
			es_recharge_rate = out.EnergyShieldRechargeAppliesToEnergyShield and out.EnergyShieldRecharge or 0,
			es_recharge_delay = out.EnergyShieldRechargeDelay,
			es_recharge_to_life = out.EnergyShieldRechargeAppliesToLife and true or false,
			ward = _tc_num(out.Ward),
			ward_regen = _tc_num(out.WardRegenRecovery),
			ward_bypass = player and player.modDB and player.modDB:Sum("BASE", nil, "WardBypass") or nil,
			spirit = spirit_total,
			spirit_unreserved = spirit_unres,
			spirit_reserved = spirit_total - spirit_unres,
			armour = _tc_num(out.Armour),
			evasion = _tc_num(out.Evasion),
			deflection_rating = _tc_num(out.DeflectionRating),
			deflect_chance = _tc_num(out.DeflectChance),
			physical_damage_reduction = _tc_num(out.PhysicalDamageReduction),
			block_chance = _tc_num(out.EffectiveBlockChance or out.BlockChance),
			spell_block_chance = _tc_num(out.EffectiveSpellBlockChance or out.SpellBlockChance),
			total_ehp = _tc_num(out.TotalEHP),
			phys_max_hit = _tc_num(out.PhysicalMaximumHitTaken),
			fire_max_hit = _tc_num(out.FireMaximumHitTaken),
			cold_max_hit = _tc_num(out.ColdMaximumHitTaken),
			lightning_max_hit = _tc_num(out.LightningMaximumHitTaken),
			chaos_max_hit = _tc_num(out.ChaosMaximumHitTaken),
			fire_res = _tc_num(out.FireResist),
			cold_res = _tc_num(out.ColdResist),
			lightning_res = _tc_num(out.LightningResist),
			spirit_from_quests = quest_spirit,
			resists_ignored = resists_ignored, -- e.g. Doryani's Prototype: this resistance does not change damage taken
			chaos_res = _tc_num(out.ChaosResist),
			fire_res_overcap = _tc_num(out.FireResistOverCap),
			cold_res_overcap = _tc_num(out.ColdResistOverCap),
			lightning_res_overcap = _tc_num(out.LightningResistOverCap),
			chaos_res_overcap = _tc_num(out.ChaosResistOverCap),
			chaos_inoculation = out.ChaosInoculation and true or false,
			life_regen = _tc_num(out.LifeRegenRecovery),
			net_life_regen = _tc_num(out.NetLifeRegen or out.LifeRegenRecovery),  -- PoB2 sets Net* only when the build has a degen
			mana_regen = _tc_num(out.ManaRegenRecovery),
			-- Demon Form burns Life until it ends by itself: that drain is no reason a skill cannot be paid for.
			in_timed_form = _tc_in_timed_form(),
			life_to_spend_per_s = _tc_life_to_spend(out),
			net_mana_regen = _tc_num(out.NetManaRegen or out.ManaRegenRecovery),
			es_regen = _tc_num(out.EnergyShieldRegenRecovery),
			net_es_regen = _tc_num(out.NetEnergyShieldRegen or out.EnergyShieldRegenRecovery),
			life_leech_rate = _tc_leech_rate(out, "Life"),
			mana_leech_rate = _tc_leech_rate(out, "Mana"),
			movement_speed_mod = _tc_num(out.EffectiveMovementSpeedMod, 1),
		},
		attributes = {
			str = str_v,
			dex = dex_v,
			int = int_v,
			req_str = req_str,
			req_dex = req_dex,
			req_int = req_int,
		},
		skills = skills_summary,
		equipment = equipment,
		unused_slots = _tc_unused_slots(),
		warnings = warnings,
		inferred_base_flags = inferred_used,
	}
end

-- A load that failed leaves an error popup, which stops PoB2 from processing the next one, and a build without
-- its tabs, which PoB2 would try to autosave when it is replaced.
local function _tc_forget_failed_load()
	__mainObject__.promptMsg = nil
	if build and not build.savers then build.abortSave = true end
end

local TC_QUEST_BY_KEY = {}
TC_QUEST_BY_NODE = {}  -- the fixed ones
for _, quest in ipairs(TC_QUEST_REWARDS) do
	TC_QUEST_BY_KEY[quest.key] = quest
	if quest.node and not quest.options then TC_QUEST_BY_NODE[quest.node] = quest end
end

-- The rewards a build has when only the old config inputs say so (see quest_rewards.py): the fixed ones unless switched
-- off, and the options that were picked. `reach` leaves out rewards from areas above that level.
function _tc_default_quests(spec, inputs, reach)
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		local value = inputs[quest.key]
		if value == nil and not quest.options then value = not reach or quest.level <= reach end
		TC_SetQuest(spec, quest, value)
	end
end

-- Config inputs, with the quest rewards going to their nodes in the passive tree. null resets an input.
-- Returns the rewards this build's tree has no node for.
function _tc_set_inputs(config)
	local missing, changed = {}, false
	for k, v in pairs(config) do
		local quest = TC_QUEST_BY_KEY[k]
		if v == dkjson.null then v = nil end
		if quest and quest.node then
			if v == nil and not quest.options then v = true end
			if TC_SetQuest(build.spec, quest, v) then
				_tc_quest_decided(quest.node)
			elseif v and v ~= "None" then
				table.insert(missing, quest.label)
			end
			changed = true
		else
			build.configTab.input[k] = v
		end
	end
	if changed then build.spec:BuildAllDependsAndPaths() end
	table.sort(missing)
	return missing
end

-- A character is taken to have done the quests of areas at least this many levels below it. When the file's own numbers
-- count a reward, only areas this many levels above the character rule it out.
local TC_QUEST_DONE_BELOW, TC_QUEST_REACH_ABOVE = 3, 6
-- From this level a character has passed every quest, so a file that marks them all as not done is a website's default.
local TC_QUEST_ALL_DONE = 65

-- How an import counted the fixed rewards. build.tcQuest holds the kind, the Spirit numbers at that time and the nodes
-- of the rewards someone has set since; the note about it is written from the build as it is now.
local TC_QUEST_ORIGIN = {
	none = "The imported file was saved without the campaign quest rewards",
	all = "The imported file does not list the campaign quest rewards, but its saved numbers count every fixed one",
	part = "The imported file does not list the campaign quest rewards, but its saved Spirit fits the ones its level can have",
	unclear = "It is not clear whether the imported file counted the fixed campaign quest rewards. The closer total was kept",
	unsaid = "The imported file does not say which campaign quest rewards the character has",
	off = "The imported file marks every fixed campaign quest reward as not done",
	other = "The imported file has campaign quest rewards in another of its passive trees, but none in this one",
}

function _tc_quest_decided(id)
	if build.tcQuest and TC_QUEST_BY_NODE[tonumber(id)] then build.tcQuest.set[tonumber(id)] = true end
end

function _tc_quest_note()
	local spec, from = build.spec, build.tcQuest
	if not (spec.nodes[TC_QUEST_REWARDS[1].node] or {}).isQuestReward then
		return "This build uses the older passive tree " .. tostring(spec.treeVersion) .. ", where PoB2 has no campaign quest rewards, so their Spirit, resistances and life are not counted."
	end
	if not from then return nil end
	local level = _tc_num(build.characterLevel, 1)
	local fixed, undecided, on, due, later, early = 0, 0, {}, {}, {}, {}
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		if quest.node and not quest.options then
			fixed = fixed + 1
			local counted, name = spec.allocNodes[quest.node] and true or false, quest.label .. ": " .. quest.stat
			if counted then table.insert(on, name) end
			if not from.set[quest.node] then
				undecided = undecided + 1
				if counted and quest.level > level + TC_QUEST_REACH_ABOVE then
					table.insert(early, name)
				elseif not counted then
					table.insert(level >= quest.level + TC_QUEST_DONE_BELOW and due or later, name)
				end
			end
		end
	end
	local missing = from.kind == "none" or from.kind == "off" or from.kind == "other"
	if undecided == 0 or (missing and #due + #early == 0) or (from.kind == "off" and level < TC_QUEST_ALL_DONE) then return nil end
	local out = { TC_QUEST_ORIGIN[from.kind] }
	if from.with then
		out[1] = out[1] .. string.format(": Spirit was %d with them and %d without, and the file was saved with %s", from.with, from.without, from.saved and string.format("%d", from.saved) or "no Spirit value")
	end
	table.insert(out, "Counted now: " .. (#on == fixed and "every fixed reward" or #on == 0 and "none of the fixed rewards" or table.concat(on, "; ")))
	if #due > 0 then
		table.insert(out, string.format("A level %d character has normally done %s, so its Spirit, life and resistances read low here. If it has, switch the rewards on",
			level, #due == fixed and "all of these quests" or "these too: " .. table.concat(due, "; ")))
	end
	if #later > 0 and not missing then table.insert(out, string.format("Not counted at level %d, because their areas come later: %s", level, table.concat(later, "; "))) end
	if #early > 0 then table.insert(out, string.format("A level %d character cannot have these yet: %s", level, table.concat(early, "; "))) end
	if #due == 0 and not missing then table.insert(out, "Compare maximum Spirit with the game") end
	return table.concat(out, ". ") .. "."
end

local function _tc_saved_number(xml_text, name)
	for tag in tostring(xml_text or ""):gmatch("<PlayerStat%s[^>]*>") do
		if tag:match('%sstat="([^"]*)"') == name then return tonumber(tag:match('%svalue="([^"]*)"')) end
	end
end

-- Which of two results the saved number belongs to: "file" or "none", or nil when it does not say.
local function _tc_quest_match(saved, with, without, slack)
	if not saved or math.abs(with - without) <= 2 * slack then return nil end
	local is_with, is_without = math.abs(with - saved) <= slack, math.abs(without - saved) <= slack
	if is_with == is_without then return nil end
	return is_with and "file" or "none"
end

-- Until 0.27 PoB2 held the quest rewards as config inputs. It counted every fixed one at any level and saved only those
-- switched off; an option was saved when picked. Since 0.28 a reward counts when its node is in the tree, and leftover
-- inputs do nothing. So a file without such nodes counted either what its inputs say or nothing, and its saved Spirit
-- (or Life) tells which. Allocate the nodes to match. Returns what _tc_quest_note needs, or nil when the file is clear.
local function _tc_load_quests(xml_text, pasted)
	local inputs = build.configTab.input
	local level = _tc_num(build.characterLevel, 1)
	local told, picked, any_on, all_off = false, false, false, true
	local has_nodes, open, active, from = false, {}, false, nil
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		local value = inputs[quest.key]
		-- Only a fixed reward says something about the others: an option is saved whether or not they count.
		if value ~= nil and not quest.options then told = true end
		if value ~= false and not quest.options then all_off = false end
		if value and value ~= "None" then picked = true end
		if picked or (value == nil and not quest.options) then any_on = true end  -- a fixed reward the file leaves out was on
	end
	for _, spec in ipairs(build.treeTab.specList or {}) do
		if (spec.nodes[TC_QUEST_REWARDS[1].node] or {}).isQuestReward then
			if TC_HasQuestNodes(spec) then
				has_nodes = true
			else
				table.insert(open, spec)
				active = active or spec == build.spec
			end
		end
	end
	local function set(values, reach)
		for _, spec in ipairs(open) do
			_tc_default_quests(spec, values, reach)
			spec:BuildAllDependsAndPaths()
		end
	end
	local function measure(values, reach)
		set(values, reach)
		build.configTab:BuildModList()
		_tc_flush()
		local out = build.calcsTab and build.calcsTab.mainOutput or {}
		return { spirit = _tc_num(out.Spirit), life = _tc_num(out.Life) }
	end
	local none, done, reachable = 0, level - TC_QUEST_DONE_BELOW, level + TC_QUEST_REACH_ABOVE

	if has_nodes then
		-- Saved by 0.28, which counts nothing for these trees.
		set({}, none)
		if active and any_on then
			from = { kind = "other" }
			inputs = {}
		end
	elseif #open > 0 and not active then
		set(inputs, not told and done or nil)
	elseif active and any_on then
		local saved_spirit, saved_life = _tc_saved_number(xml_text, "Spirit"), _tc_saved_number(xml_text, "Life")
		local with, without, verdict, kind, reach
		if saved_spirit or saved_life then
			without, with = measure({}, none), measure(inputs)
			verdict = _tc_quest_match(saved_spirit, with.spirit, without.spirit, 2)
				or _tc_quest_match(saved_life, with.life, without.life, math.max(2, 0.004 * _tc_num(saved_life)))
			if not verdict and not told and saved_spirit and with.spirit ~= without.spirit then
				for _, try in ipairs({ reachable, done }) do
					if kind ~= "part" and math.abs(measure(inputs, try).spirit - saved_spirit) <= 2 then verdict, kind, reach = "file", "part", try end
				end
				if not verdict then
					verdict = math.abs(with.spirit - saved_spirit) <= math.abs(without.spirit - saved_spirit) and "file" or "none"
					kind = "unclear"
				end
			end
		end
		if verdict == "none" then
			set({}, none)
			inputs = {}  -- its options were not counted either
			from = { kind = kind or "none" }
		elseif told then
			set(inputs)
		elseif verdict == "file" then
			set(inputs, reach or reachable)
			from = { kind = kind or "all" }
		else
			set(inputs, done)
			from = { kind = "unsaid" }
		end
		if from and with then from.with, from.without, from.saved = with.spirit, without.spirit, saved_spirit end
	end
	-- Only a pasted file: in a build of this server, rewards that are off were switched off here.
	if pasted and active and all_off and not from then from = { kind = "off" } end
	if from then from.set = {} end
	if inputs ~= build.configTab.input then
		for _, quest in ipairs(TC_QUEST_REWARDS) do build.configTab.input[quest.key] = nil end
	end
	-- One reward has no node: count a pick saved by an older PoB2 as custom modifiers, as it was counted there.
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		local pick = not quest.node and inputs[quest.key]
		if pick then
			inputs[quest.key] = nil
			local set = build.configTab.configSets[build.configTab.activeConfigSetId or 1]
			if pick ~= "None" and set and set.customModsList then
				table.insert(set.customModsList, { title = TC_QUEST_MODS_TITLE, enabled = true, text = (tostring(pick):gsub("\t", "")) })
			end
		end
	end
	build.configTab:BuildModList()
	return from
end

-- A choice the file leaves open, although it holds the skill of exactly one option: either listed as granted by this
-- passive, or a skill that only passives grant.
local function _tc_load_choices(xml_text)
	local spec, found = build.spec, {}
	for id, node in pairs(spec.allocNodes) do
		if _tc_choice_open(spec, node) then
			local held, granted = {}, {}
			for group in xml_text:gmatch('<Skill [^>]*source="Tree:' .. id .. '"[^>]*>(.-)</Skill>') do granted[#granted + 1] = group end
			granted = table.concat(granted)
			for _, option in ipairs(spec.tree.nodes[id].options) do
				for _, mod in ipairs(option.modList or {}) do
					local skill = mod.name == "ExtraSkill" and mod.value.skillId
					local gem = skill and 'skillId="' .. skill .. '"'
					if gem and (granted:find(gem, 1, true) or ((data.skills[skill] or {}).fromTree and xml_text:find(gem, 1, true))) then
						held[#held + 1] = option.effectId
					end
				end
			end
			if #held == 1 then found[id] = held[1] end
		end
	end
	if next(found) then
		for id, effect in pairs(found) do spec:SwitchVariantNode(id, effect) end
		spec:BuildAllDependsAndPaths()
	end
end

-- The comment that keeps build.tcQuest: kind, three Spirit numbers ("-" for none) and the nodes that were set.
local function _tc_quest_comment()
	local from = build.tcQuest
	if not from then return "" end
	local ids = {}
	for id in pairs(from.set) do ids[#ids + 1] = id end
	table.sort(ids)
	return string.format("<!-- tc-quest %s %s %s %s %s -->\n", from.kind, from.with or "-", from.without or "-", from.saved or "-", #ids > 0 and table.concat(ids, ",") or "-")
end

local function _tc_read_quest_comment(xml_text)
	local kind, with, without, saved, ids = xml_text:match("<!%-%- tc%-quest (%l+) (%S+) (%S+) (%S+) (%S+) %-%->")
	if not TC_QUEST_ORIGIN[kind or ""] then return nil end
	local from = { kind = kind, with = tonumber(with), without = tonumber(without), saved = tonumber(saved), set = {} }
	for id in ids:gmatch("%d+") do from.set[tonumber(id)] = true end
	return from
end

function tc_new_build(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local saved_xml = nil
	if build and build.spec and build.spec.tree then
		local cid_chk, aid_chk, err_chk = _tc_resolve_class_and_asc(args.class_name or args.class_id, args.ascendancy)
		if err_chk then return _tc_err(err_chk) end
	end
	_tc_forget_failed_load()
	newBuild()
	local cid, aid, err = _tc_resolve_class_and_asc(args.class_name or args.class_id, args.ascendancy)
	if err then return _tc_err(err) end
	if cid and cid ~= build.spec.curClassId then
		build.spec:SelectClass(cid)
	end
	if aid then
		build.spec:SelectAscendClass(aid)
	end
	local lvl = math.max(1, math.min(100, tonumber(args.level) or 90))
	build.characterLevel = lvl
	build.characterLevelAutoMode = false
	if build.controls and build.controls.characterLevel then
		build.controls.characterLevel:SetText(tostring(lvl))
	end
	if args.name and args.name ~= "" then
		build.buildName = tostring(args.name)
	end
	build.tcQuest = nil
	_tc_default_quests(build.spec, {})
	_tc_set_inputs(type(args.config) == "table" and args.config or {})
	build.configTab:BuildModList()
	build.spec:BuildAllDependsAndPaths()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

-- A live character can hold passives that PoB2's tree cannot connect to the class start: the game's tree has a node
-- PoB2's does not (or links them differently). PoB2 drops every such passive, and with it most of the character.
-- While a tree is rebuilt, a passive in `spec.tcKeep` (or, during a load, in TC_KEEP_NODES) is not dropped for that.
-- Variant nodes keep PoB2's own rule. The same code runs in pob_refresh.lua, which imports the character.
local function _tc_keep_game_passives()
	local class = common.classes.PassiveSpec
	if not class or class.tcKeepInstalled then return end
	class.tcKeepInstalled = true
	local build_paths, dealloc = class.BuildAllDependsAndPaths, class.DeallocSingleNode
	function class:DeallocSingleNode(node)
		local keep = self.tcBuilding and node and not node.variantRequirement and not node.ascendancyName
			and ((self.tcKeep or {})[node.id] or (TC_KEEP_NODES or {})[node.id])
		if keep then return end
		return dealloc(self, node)
	end
	function class:BuildAllDependsAndPaths(...)
		self.tcBuilding = true
		local ok, err = pcall(build_paths, self, ...)
		self.tcBuilding = nil
		if not ok then error(err, 0) end
	end
end

-- `pasted`: the file comes from the player, not from this server's own builds.
function tc_load_xml(xml_text, name, pasted)
	_tc_forget_failed_load()
	local app = __mainObject__
	_tc_keep_game_passives()
	-- Only the passives a live import verified are kept unlinked: the import (pob_refresh.lua) and tc_save_xml list them,
	-- tree by tree ("1:id,id;2:id"), in a comment, so they survive the worker's own reloads and clones. The worker strips
	-- the comment from builds pasted in by a player, which get PoB2's usual rule.
	TC_KEEP_NODES = {}
	local by_spec = {}
	local listed = tostring(xml_text or ""):match("<!%-%- tc%-keep%-unlinked ([%d,:;]+) %-%->")
	for index, ids in (listed or ""):gmatch("(%d+):([%d,]+)") do
		by_spec[tonumber(index)] = {}
		for id in ids:gmatch("%d+") do
			TC_KEEP_NODES[tonumber(id)] = true
			by_spec[tonumber(index)][tonumber(id)] = true
		end
	end
	-- PoB2 interprets some names (e.g. ~~temp~~) as instructions to clean up files.
	-- Initialize with a constant label and set the display text only after a successful load.
	local ok_load, load_err = pcall(loadBuildFromXML, xml_text, "Imported Build")
	local protected = TC_KEEP_NODES
	TC_KEEP_NODES = nil
	if not ok_load then error(load_err, 0) end
	if build and name then build.buildName = tostring(name) end
	for index, spec in ipairs((build and build.treeTab and build.treeTab.specList) or {}) do
		spec.tcKeep = nil
		local allowed, stray = by_spec[index] or {}, {}
		for id, node in pairs(spec.allocNodes or {}) do
			if not node.connectedToStart and node.type ~= "ClassStart" and node.type ~= "AscendClassStart" then
				if allowed[id] and not node.ascendancyName then
					spec.tcKeep = spec.tcKeep or {}
					spec.tcKeep[id] = true
				elseif protected[id] then
					-- Listed for another tree only: kept during the load, dropped now. Passives PoB2 itself keeps
					-- unlinked (an Intuitive Leap-like jewel) were never listed, so they are left alone.
					stray[#stray + 1] = node
				end
			end
		end
		if #stray > 0 then
			for _, node in ipairs(stray) do spec:DeallocSingleNode(node) end
			spec:BuildAllDependsAndPaths()
		end
	end
	if app.promptMsg then
		local msg = tostring(app.promptMsg):gsub("%^%d", ""):gsub("%^x%x%x%x%x%x%x", "")
		app.promptMsg = nil
		return _tc_err("PoB2 could not load this build: " .. msg)
	end
	xml_text = tostring(xml_text or "")
	_tc_load_choices(xml_text)
	-- tc_save_xml writes what is known about the quest rewards into a comment, which the worker strips from pasted builds.
	build.tcQuest = nil
	local from = _tc_load_quests(xml_text, pasted)
	build.tcQuest = _tc_read_quest_comment(xml_text) or from
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

-- The comment tc_load_xml reads: the live character's passives PoB2's tree cannot link, still allocated.
local function _tc_keep_comment()
	local parts = {}
	for index, spec in ipairs((build and build.treeTab and build.treeTab.specList) or {}) do
		local ids = {}
		for id in pairs(spec.tcKeep or {}) do
			if spec.allocNodes and spec.allocNodes[id] then ids[#ids + 1] = id end
		end
		table.sort(ids)
		if #ids > 0 then parts[#parts + 1] = index .. ":" .. table.concat(ids, ",") end
	end
	return #parts > 0 and ("<!-- tc-keep-unlinked " .. table.concat(parts, ";") .. " -->\n") or ""
end

function tc_save_xml()
	TC_NoteQuests(build)
	local xml_text = build:SaveDB("code")
	if not xml_text then
		return _tc_err("Failed to serialize build XML")
	end
	local keep = _tc_keep_comment() .. _tc_quest_comment()
	if keep ~= "" then
		-- After the XML declaration, which has to come first.
		local decl = xml_text:match("^<%?xml.-%?>\r?\n?") or ""
		xml_text = decl .. keep .. xml_text:sub(#decl + 1)
	end
	return _tc_ok({ xml = xml_text })
end

function tc_set_class(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local cid, aid, err = _tc_resolve_class_and_asc(args.class_name or args.class_id, args.ascendancy)
	if err then return _tc_err(err) end
	if cid and cid ~= build.spec.curClassId then
		build.spec:SelectClass(cid)
	end
	if aid ~= nil then
		build.spec:SelectAscendClass(aid)
	end
	if args.level ~= nil then
		local lvl = math.max(1, math.min(100, tonumber(args.level) or build.characterLevel))
		build.characterLevel = lvl
		build.characterLevelAutoMode = false
		if build.controls and build.controls.characterLevel then
			build.controls.characterLevel:SetText(tostring(lvl))
		end
	end
	build.configTab:BuildModList()
	build.spec:BuildAllDependsAndPaths()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

-- Passives such as Lessons in War or Brew Concoction let the player pick one of several options.
function _tc_choice_labels(node)
	local counts, labels = {}, {}
	for _, option in ipairs(node.options) do
		counts[option.dn] = (counts[option.dn] or 0) + 1
	end
	for i, option in ipairs(node.options) do
		labels[i] = counts[option.dn] > 1 and tostring(option.sd[#option.sd]) or option.dn
	end
	return labels
end

local function _tc_find_choice(node, choice)
	local idx = tonumber(choice)
	if idx then return node.options[idx] end
	local q = tostring(choice):lower()
	for i, label in ipairs(_tc_choice_labels(node)) do
		local option = node.options[i]
		if q == option.dn:lower() and label == option.dn or q == label:lower() then return option end
	end
	for _, option in ipairs(node.options) do
		for _, line in ipairs(option.sd) do
			if line:lower() == "grants skill: " .. q then return option end
		end
	end
end

-- A character has at most this many points for its ascendancy, and as many again for a secondary one.
local TC_MAX_ASCENDANCY_POINTS = 8

-- A build whose level PoB2 sets from the passives used (auto level) would gain or lose levels with every passive
-- change, so the change would be compared at another level. Hold the level for the change and return what auto
-- level would have made it.
local function _tc_hold_level()
	local held = { auto = build.characterLevelAutoMode == true, level = build.characterLevel }
	build.characterLevelAutoMode = false
	return held
end

local function _tc_set_level(level)
	build.characterLevel = level
	if build.controls and build.controls.characterLevel then
		build.controls.characterLevel:SetText(tostring(level))
	end
	build.configTab:BuildModList()
end

-- The level auto level gives the passives now allocated. Leaves the build at the held level.
local function _tc_auto_level(held)
	build.characterLevelAutoMode = true
	local ok = pcall(build.EstimatePlayerProgress, build)
	local auto = build.characterLevel
	build.characterLevelAutoMode = false
	if build.characterLevel ~= held.level then _tc_set_level(held.level) end
	return ok and auto or nil
end

-- Attribute travel node IDs and choices, read strictly: tonumber would also take "0x21A8" or "8.616e3".
local function _tc_plain_id(v)
	if type(v) == "number" then return (v >= 0 and v == math.floor(v)) and v or nil end
	local digits = tostring(v or ""):match("^%s*(%d+)%s*$")
	return digits and tonumber(digits) or nil
end

function tc_modify_passives(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local spec = build.spec
	local dealloc_ids = args.dealloc_ids or {}
	local alloc_ids = args.alloc_ids or {}
	local attr_switches = args.attr_switches or {}
	local weapon_set = tonumber(args.weapon_set) or 0
	local failed_alloc = {}
	local _, asc_before, secondary_before = spec:CountAllocNodes()
	local held = _tc_hold_level()

	for _, id in ipairs(dealloc_ids) do
		local nid = tonumber(id)
		local node = nid and spec.nodes[nid]
		_tc_quest_decided(id)
		if spec.tcKeep and nid then spec.tcKeep[nid] = nil end  -- taken away on purpose: no longer kept unlinked
		if node and node.alloc then
			spec:DeallocNode(node)
		end
	end

	local prev_mode = spec.allocMode or 0
	spec.allocMode = weapon_set
	-- Choose first: passives behind a choice can only be allocated once it is made.
	local chosen, choice_warnings = {}, {}
	for nid_str, choice in pairs(args.passive_choices or {}) do
		local node = spec.nodes[tonumber(nid_str)]
		if not node or not node.isMultipleChoiceVariant then
			table.insert(choice_warnings, "Passive " .. tostring(nid_str) .. " has no options to choose from.")
		else
			local option = _tc_find_choice(node, choice)
			if option then
				spec:SwitchVariantNode(node.id, option.effectId)
				chosen[node.id] = { effect = option.effectId, requested = choice }
			else
				table.insert(choice_warnings, "'" .. tostring(choice) .. "' is not an option of " .. spec.tree.nodes[node.id].dn .. ". Choose one of: " .. table.concat(_tc_choice_labels(spec.tree.nodes[node.id]), ", ") .. ".")
			end
		end
	end
	spec:BuildAllDependsAndPaths()
	local was_alloc = {}
	for nid in pairs(spec.allocNodes) do was_alloc[nid] = true end

	for _, id in ipairs(alloc_ids) do
		local nid = tonumber(id)
		local node = nid and spec.nodes[nid]
		_tc_quest_decided(id)
		if node then
			if not node.alloc then
				spec:AllocNode(node)
				if not node.alloc then
					table.insert(failed_alloc, tostring(id))
				end
			end
		else
			table.insert(failed_alloc, tostring(id))
		end
	end
	spec.allocMode = prev_mode

	local attr_map = { str = 1, strength = 1, dex = 2, dexterity = 2, int = 3, intelligence = 3 }
	for nid in pairs(chosen) do
		local node = spec.nodes[nid]
		if not node.alloc then
			spec.hashOverrides[nid] = nil
			spec:ReplaceNode(node, spec.tree.nodes[nid])
			table.insert(choice_warnings, node.dn .. " is not allocated, so its option was not set. Add it to alloc_nodes.")
		end
	end
	for nid, node in pairs(spec.allocNodes) do
		if node.isMultipleChoiceVariant and not chosen[nid] and not was_alloc[nid] then
			local labels = _tc_choice_labels(spec.tree.nodes[nid])
			table.insert(choice_warnings, spec.tree.nodes[nid].dn .. " (" .. tostring(nid) .. ") lets you choose: " .. table.concat(labels, ", ") .. ". '" .. labels[1] .. "' was used; set passive_choices to pick another.")
		end
	end
	table.sort(choice_warnings)

	local failed_switch = {}
	local switch_keys = {}
	for key in pairs(type(attr_switches) == "table" and attr_switches or {}) do table.insert(switch_keys, key) end
	table.sort(switch_keys, function(a, b)
		local na, nb = _tc_plain_id(a), _tc_plain_id(b)
		if na and nb and na ~= nb then return na < nb end
		return tostring(a) < tostring(b)
	end)
	for _, nid_str in ipairs(switch_keys) do
		local choice = attr_switches[nid_str]
		local nid = _tc_plain_id(nid_str)
		local idx = _tc_plain_id(choice) or attr_map[tostring(choice):lower():gsub("^%s+", ""):gsub("%s+$", "")]
		local node = nid and spec.nodes[nid]
		if not node or not node.alloc or not node.isAttribute then
			table.insert(failed_switch, tostring(nid_str) .. " (not the ID of an allocated Attribute node)")
		elseif idx ~= 1 and idx ~= 2 and idx ~= 3 then
			table.insert(failed_switch, tostring(nid_str) .. " ('" .. tostring(choice) .. "' is not str, dex or int)")
		else
			spec:SwitchAttributeNode(nid, idx)
		end
	end
	table.sort(failed_switch)
	if #failed_switch > 0 then -- say which IDs would have worked
		local ids = {}
		for nid, node in pairs(spec.allocNodes) do
			if node.isAttribute then table.insert(ids, nid) end
		end
		table.sort(ids)
		local shown = {}
		for i = 1, math.min(#ids, 12) do shown[i] = tostring(ids[i]) end
		table.insert(failed_switch, #ids == 0 and "this build has no Attribute nodes allocated yet: allocate them first (search_passives query='Attribute')"
			or ("the allocated Attribute nodes are " .. table.concat(shown, ", ") .. (#ids > 12 and ", ..." or "")))
	end

	spec:BuildAllDependsAndPaths()
	-- A path to a distant ascendancy passive can take more points than the character has. Refuse the whole change:
	-- the error makes the worker reload the build as it was.
	local _, asc_after, secondary_after = spec:CountAllocNodes()
	if not args.allow_ascendancy_over_budget then
		for _, pair in ipairs({ { asc_before, asc_after, "ascendancy" }, { secondary_before, secondary_after, "secondary ascendancy" } }) do
			if pair[2] > TC_MAX_ASCENDANCY_POINTS and pair[2] > pair[1] then
				local added = {}
				for nid, node in pairs(spec.allocNodes) do
					if node.ascendancyName and not was_alloc[nid] then table.insert(added, nid) end
				end
				table.sort(added)
				local names = {}
				for i = 1, math.min(#added, 6) do names[i] = string.format("%s (%d)", tostring(spec.nodes[added[i]].dn), added[i]) end
				if #added > 6 then names[#names + 1] = string.format("%d more", #added - 6) end
				build.characterLevelAutoMode = held.auto
				return _tc_err(string.format(
					"This change would use %d %s points, but a character has %d (%d before the change). It allocates %s. Nothing was changed. Remove other %s passives in the same call, or choose a passive closer to the ones you have.",
					pair[2], pair[3], TC_MAX_ASCENDANCY_POINTS, pair[1], #names > 0 and table.concat(names, ", ") or "no new passive", pair[3]))
			end
		end
	end
	spec:AddUndoState()
	_tc_flush()
	local level_note = nil
	if held.auto then
		local auto = _tc_auto_level(held)
		if auto == nil or auto == held.level then
			build.characterLevelAutoMode = true -- auto level gives the same level: nothing to hold
		else
			level_note = { level = held.level, auto_level = auto }
		end
		_tc_flush()
	end
	local stats = _tc_collect_stats_table()
	if level_note then
		stats.level_held = level_note
		table.insert(stats.warnings, string.format(
			"This build set its level from the passives used (auto level). Auto level is now off for this build, so the level stays %d and the change is compared at the same level; with auto level it would be %d. Set the level yourself, or turn auto level back on, to change it.",
			level_note.level, level_note.auto_level))
	end
	stats.applied_passive_choices = {}
	for nid, selection in pairs(chosen) do
		local actual = spec.hashOverrides[nid]
		if spec.allocNodes[nid] and actual and actual.variantEffectId == selection.effect then
			stats.applied_passive_choices[tostring(nid)] = selection.requested
		end
	end
	if #failed_alloc > 0 then
		table.insert(stats.warnings, "Could not allocate passive node(s): " .. table.concat(failed_alloc, ", "))
	end
	for _, warning in ipairs(choice_warnings) do
		table.insert(stats.warnings, warning)
	end
	if #failed_switch > 0 then
		table.insert(stats.warnings, "Could not switch attribute node(s): " .. table.concat(failed_switch, ", "))
	end
	return _tc_ok(stats)
end

local function _tc_is_dual_wielding(suffix)
	if not (build and build.itemsTab and build.itemsTab.slots) then return false end
	local s1 = build.itemsTab.slots["Weapon 1" .. (suffix or "")]
	local s2 = build.itemsTab.slots["Weapon 2" .. (suffix or "")]
	if not (s1 and s1.selItemId and s1.selItemId ~= 0 and s2 and s2.selItemId and s2.selItemId ~= 0) then
		return false
	end
	local it1 = build.itemsTab.items[s1.selItemId]
	local it2 = build.itemsTab.items[s2.selItemId]
	return (it1 and it1.base and it1.base.weapon and it2 and it2.base and it2.base.weapon
		and it1.type ~= "Sceptre" and it2.type ~= "Sceptre") and true or false
end

local function _tc_is_dw_gem_variant(gem)
	local gid = tostring((gem and gem.id) or "")
	return gid:match("DaggerDagger$") or gid:match("SwordSword$") or gid:match("MaceMace$")
		or gid:match("ClawClaw$") or gid:match("AxeAxe$")
end

-- "Companion: Mighty Silverfist" names both the gem (every companion is one gem) and the beast it summons.
local function _tc_minion_request(name)
	local kind, minion = tostring(name or ""):match("^%s*(%a+)%s*:%s*(.-)%s*$")
	kind = kind and kind:lower()
	if (kind ~= "companion" and kind ~= "spectre") or not minion or minion == "" or minion == "{0}" then return nil end
	return { kind = kind == "companion" and "Companion" or "Spectre", minion = minion }
end

-- The gem that summons this kind of minion. Its shared skill name changes during calculation, so match the template.
local function _tc_minion_gem(kind)
	local found = {}
	for _, gem in pairs(build.data.gems) do
		local ge = build.data.skills[gem.grantedEffectId or ""]
		if ge and not ge.support and not gem.uniqueTriggered and tostring(ge.baseTypeName or ""):find("^" .. kind .. ": {0}") then
			table.insert(found, gem)
		end
	end
	table.sort(found, function(a, b) return tostring(a.id) < tostring(b.id) end)
	return found[1]
end

-- PoB2's id and name of the companion or spectre called `name`, as PoB2 does when a skill list is pasted. Several
-- beasts can share a name (Porcupine Crab is QuillCrab and QuillCrabBig): one of `prefer` with that name wins, so a
-- gem named again keeps the beast it has.
local function _tc_find_minion(name, prefer)
	local q = tostring(name):lower()
	for _, id in ipairs(prefer or {}) do
		local spectre = build.data.spectres and build.data.spectres[id]
		if spectre and tostring(spectre.name or ""):lower() == q then return id, spectre.name end
	end
	local ids = {}
	for id, spectre in pairs(build.data.spectres or {}) do
		if tostring(spectre.name or ""):lower() == q then table.insert(ids, id) end
	end
	table.sort(ids)
	if ids[1] then return ids[1], build.data.spectres[ids[1]].name end
end

-- The cooldown a minion's skill has in the game data. Without one, PoB2 repeats the skill as fast as the minion attacks or casts.
function _tc_minion_cooldown(act)
	local effect = act and act.activeEffect
	local levels = effect and effect.grantedEffect.levels or {}
	local seconds = _tc_num((levels[effect and effect.level or 1] or levels[1] or {}).cooldown)
	return seconds > 0 and seconds or nil
end

-- Measure the minion skills of one skill group: of its own minion, or with `kind` of every monster a player can bind for a companion
-- or spectre. Nothing is kept. args: group_index, kind, name (only monsters called that), all_skills.
function tc_minion_options(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local grp = build.skillsTab.socketGroupList[tonumber(args.group_index) or build.mainSocketGroup or 1]
	local gem = grp and grp.gemList and grp.gemList[1]
	if not gem then return _tc_err("No skill in that group.") end
	local kind = args.kind
	local list = kind == "Companion" and build.beastList or build.spectreList
	local wanted = tostring(args.name or ""):lower()
	local ids = {}
	-- A unique monster has no spawn area of its own: the areas list it as their boss.
	local boss_of = {}
	for _, area in pairs(kind and build.data.worldAreas or {}) do
		for _, boss in ipairs(area.bossVarieties or {}) do
			boss_of[boss] = boss_of[boss] or {}
			table.insert(boss_of[boss], area.name)
		end
	end
	for _, areas in pairs(boss_of) do table.sort(areas) end
	for id, m in pairs(kind and build.data.spectres or {}) do
		local flags = m.extraFlags or {}
		local found = #(m.spawnLocation or {}) > 0
		local ok = _tc_num(m.attackTime) > 0
		if wanted ~= "" then ok = tostring(m.name):lower() == wanted
		elseif kind == "Companion" then ok = ok and m.monsterCategory == "Beast" and (found or flags.recommendedBeast)
		else ok = ok and found and (_tc_num(m.damage) >= 1.2 or flags.recommendedSpectre) end
		if ok then table.insert(ids, id) end
	end
	table.sort(ids)
	if not kind then ids[1] = false end
	local old, restore = {}, { "skillMinion", "skillMinionCalcs", "skillMinionSkill", "skillMinionSkillCalcs", "nameSpec" }
	for _, key in ipairs(restore) do old[key] = gem[key] end
	local main = build.mainSocketGroup
	for i, g in ipairs(build.skillsTab.socketGroupList) do if g == grp then build.mainSocketGroup = i end end
	local rows = {}
	for _, id in ipairs(ids) do
		local data_ = id and build.data.spectres[id] or {}
		if id then
			table.insert(list, id)
			gem.skillMinion, gem.skillMinionCalcs = id, id
		end
		local bosses = #(data_.spawnLocation or {}) == 0 and boss_of[data_.name or ""] or nil
		local row = { id = id or nil, name = data_.name, areas = bosses or data_.spawnLocation, unique = bosses and true or nil,
			unplaced = id and #(data_.spawnLocation or {}) == 0 and not (data_.extraFlags or {}).recommendedSpectre or nil, skills = {},
			reservation = kind == "Companion" and data_.companionReservation or data_.spectreReservation }
		local i, n = 1, 1
		while i <= n and i <= (args.all_skills and 12 or 1) do
			gem.skillMinionSkill, gem.skillMinionSkillCalcs = i, i
			_tc_flush()
			local env = build.calcsTab.mainEnv
			local out = build.calcsTab.mainOutput or {}
			local active = env and env.player.mainSkill and env.player.mainSkill.minion
			n = active and active.activeSkillList and #active.activeSkillList or 1
			local used = active and active.mainSkill
			local ge = used and used.activeEffect.grantedEffect
			row.name = row.name or (active and active.minionData and active.minionData.name) or nil
			row.spirit = _tc_num(out.Spirit)
			table.insert(row.skills, { index = i, id = ge and ge.id, name = ge and ge.name, dps = _tc_num(out.Minion and out.Minion.CombinedDPS),
				speed = _tc_num(out.Minion and out.Minion.Speed), triggered = used and used.skillTypes[SkillType.Triggered] or nil,
				cooldown = _tc_minion_cooldown(used), cast_time = ge and tonumber(ge.castTime) })
			i = i + 1
		end
		table.insert(rows, row)
		if id then table.remove(list) end
	end
	for _, key in ipairs(restore) do gem[key] = old[key] end
	build.mainSocketGroup = main
	_tc_flush()
	return _tc_ok({ results = rows })
end

local function _tc_resolve_gem(name_or_id, explicit_gem_id, explicit_variant_id)
	local data = build.data
	if explicit_gem_id and explicit_gem_id ~= "" and data.gems[tostring(explicit_gem_id)] then
		return data.gems[tostring(explicit_gem_id)], nil
	end
	if explicit_variant_id and explicit_variant_id ~= "" then
		local vmatches = {}
		local vq = tostring(explicit_variant_id):lower()
		for _, gem in pairs(data.gems) do
			if gem.variantId and gem.variantId:lower() == vq then
				table.insert(vmatches, gem)
			end
		end
		if #vmatches > 0 then
			table.sort(vmatches, function(a, b) return tostring(a.id) < tostring(b.id) end)
			return vmatches[1], nil
		end
	end

	if not name_or_id or name_or_id == "" then return nil, "Empty gem name" end
	local q = tostring(name_or_id):gsub("^%s+", ""):gsub("%s+$", "")
	local ql = q:lower()

	if data.gems[q] then
		return data.gems[q], nil
	end

	-- Match by grantedEffectId / variantId deterministically
	local id_matches = {}
	for _, gem in pairs(data.gems) do
		if (gem.grantedEffectId and gem.grantedEffectId == q) or (gem.variantId and gem.variantId:lower() == ql) then
			table.insert(id_matches, gem)
		end
	end
	if #id_matches > 0 then
		table.sort(id_matches, function(a, b) return tostring(a.id) < tostring(b.id) end)
		return id_matches[1], nil
	end

	-- Deterministic case-insensitive match on gem.name (disambiguates dual-wield variants!)
	local name_matches = {}
	for _, gem in pairs(data.gems) do
		if gem.name and gem.name:lower() == ql then
			table.insert(name_matches, gem)
		end
	end
	if #name_matches > 0 then
		table.sort(name_matches, function(a, b)
			local ua = a.uniqueTriggered and 1 or 0
			local ub = b.uniqueTriggered and 1 or 0
			if ua ~= ub then return ua < ub end
			return tostring(a.id) < tostring(b.id)
		end)
		if #name_matches > 1 and not name_matches[1].uniqueTriggered then
			local want_dw = _tc_is_dual_wielding()
			for _, gem in ipairs(name_matches) do
				if not gem.uniqueTriggered then
					if want_dw and _tc_is_dw_gem_variant(gem) then
						return gem, nil
					elseif not want_dw and not _tc_is_dw_gem_variant(gem) then
						return gem, nil
					end
				end
			end
		end
		return name_matches[1], nil
	end

	-- Deterministic fallback to baseTypeName exact match
	local base_matches = {}
	for _, gem in pairs(data.gems) do
		if gem.baseTypeName and gem.baseTypeName:lower() == ql and not gem.uniqueTriggered then
			table.insert(base_matches, gem)
		end
	end
	if #base_matches > 0 then
		table.sort(base_matches, function(a, b) return tostring(a.id) < tostring(b.id) end)
		return base_matches[1], nil
	end

	local minion = _tc_minion_request(q)
	local minion_gem = minion and _tc_minion_gem(minion.kind)
	if minion_gem then return minion_gem, nil end

	-- Fallback to PoB's built-in FindSkillGem
	local err, found = build.skillsTab:FindSkillGem(q)
	if found then return found, nil end

	return nil, err or ("Gem not found: " .. q)
end

local function _tc_resolve_stat_set_index(ge, spec)
	if not (ge and ge.statSets) then
		return nil, "Skill has no statSets"
	end
	if type(spec) == "number" or tonumber(spec) then
		local idx = tonumber(spec)
		if idx >= 1 and idx <= #ge.statSets then
			return idx, nil
		end
	else
		local q = tostring(spec):lower():gsub("^%s+", ""):gsub("%s+$", "")
		for i, ss in ipairs(ge.statSets) do
			if ss.label and tostring(ss.label):lower() == q then
				return i, nil
			end
		end
	end
	local valid = {}
	for i, ss in ipairs(ge.statSets) do
		table.insert(valid, string.format("%d=%s", i, tostring(ss.label or ("Set " .. i))))
	end
	return nil, "Invalid stat_set_index '" .. tostring(spec) .. "' for " .. tostring(ge.name or ge.id) .. ". Valid: " .. table.concat(valid, ", ")
end

-- Group that an item or passive grants for a skill of this name. Nothing but that source gives such a skill, so a second
-- group with it cannot exist in game. Skills that also exist as a gem you can cut return nil.
local function _tc_granted_group(gem)
	local tbl = (type(gem) == "table") and gem or { name = tostring(gem or "") }
	local gem_data = _tc_resolve_gem(tbl.name or tbl.gem_id or "", tbl.gem_id, tbl.variant_id)
	local ge = gem_data and (gem_data.grantedEffect or build.data.skills[gem_data.grantedEffectId or ""])
	if not gem_data or (tonumber(gem_data.Tier) or 0) > 0 or (ge and ge.support) then
		return nil
	end
	for i, grp in ipairs(build.skillsTab.socketGroupList) do
		local first = grp.gemList and grp.gemList[1]
		if grp.source and grp.source ~= "Default Attack" and first and tostring(first.nameSpec or ""):lower() == gem_data.name:lower() then
			return i
		end
	end
	return nil
end

-- Put a skill group into the group list without calculating anything. Returns what the caller needs next, or nil and
-- the reason. With `quiet` the skills tab is left alone: the group is only measured.
local function _tc_put_group(args, quiet)
	local sgl = build.skillsTab.socketGroupList
	local idx = tonumber(args.group_index)
	local used_granted_group = nil
	if not idx or idx < 1 or idx > #sgl then
		used_granted_group = args.gems and args.gems[1] and _tc_granted_group(args.gems[1])
		idx = used_granted_group or (#sgl + 1)
	end

	local existing = sgl[idx]
	local wanted = args.gems and args.gems[1]
	if existing and existing.source and existing.source ~= "Default Attack" and wanted then
		-- The caller's index is out of date: an item or passive grants the skill that is here now.
		local here = existing.gemList[1] and tostring(existing.gemList[1].nameSpec or "") or ""
		local name = type(wanted) == "table" and (wanted.name or wanted.gem_id) or wanted
		local data = _tc_resolve_gem(tostring(name), type(wanted) == "table" and wanted.gem_id or nil, type(wanted) == "table" and wanted.variant_id or nil)
		local effect = data and (data.grantedEffect or build.data.skills[data.grantedEffectId or ""])
		if here ~= "" and data and not (effect and effect.support) and tostring(data.name):lower() ~= here:lower() then
			return nil, (string.format("Skill group %d holds %s, which an item or passive grants, so %s cannot go there. Leave out group_index to add it as a new skill, or read the current indexes with get_build_stats.", idx, here, tostring(data.name)))
		end
	end
	-- A Default Attack group belongs to its weapon slot. A different skill put in its place is the player's own group:
	-- with the slot it would be read as that weapon's supports and hand them to another skill the weapon grants.
	local replaces_default = false
	if existing and existing.source == "Default Attack" and wanted then
		local name = type(wanted) == "table" and (wanted.name or wanted.gem_id) or wanted
		local data = _tc_resolve_gem(tostring(name), type(wanted) == "table" and wanted.gem_id or nil, type(wanted) == "table" and wanted.variant_id or nil)
		local effect = data and (data.grantedEffect or build.data.skills[data.grantedEffectId or ""])
		local here = existing.gemList[1]
		replaces_default = data ~= nil and not (effect and effect.support) and not (here
			and (data.grantedEffectId == here.skillId or tostring(data.name):lower() == tostring(here.nameSpec or ""):lower()))
	end
	-- Settings the request leaves out stay as the group has them. The skill picked inside the group only stays when
	-- the group keeps its first gem: another skill's list of skills is different.
	local same_first = false
	if existing and existing.gemList[1] and wanted then
		local name = type(wanted) == "table" and (wanted.name or wanted.gem_id) or wanted
		local data = _tc_resolve_gem(tostring(name), type(wanted) == "table" and wanted.gem_id or nil, type(wanted) == "table" and wanted.variant_id or nil)
		local here = existing.gemList[1]
		same_first = data ~= nil and (data.id == here.gemId or data.grantedEffectId == here.skillId
			or tostring(data.name):lower() == tostring(here.nameSpec or ""):lower())
	end
	local main_active = tonumber(args.main_active_skill)
	local grp = {
		label = args.label or (existing and existing.label) or "",
		enabled = (args.enabled == nil) and not (existing and existing.enabled == false) or (args.enabled == true),
		includeInFullDPS = (args.include_in_full_dps == nil and existing and existing.includeInFullDPS == true) or (args.include_in_full_dps == true),
		slot = args.slot or (existing and not replaces_default and existing.slot) or nil,
		mainActiveSkill = main_active or (same_first and tonumber(existing.mainActiveSkill)) or 1,
		groupCount = same_first and existing.groupCount and (type(wanted) == "table" and tonumber(wanted.count) or existing.groupCount) or nil,
		skillPart = tonumber(args.skill_part),
		gemList = {},
	}
	local same_active = same_first and grp.mainActiveSkill == (tonumber(existing.mainActiveSkill) or 1)
	grp.mainActiveSkillCalcs = (same_active and tonumber(existing.mainActiveSkillCalcs)) or grp.mainActiveSkill
	if args.weapon_set == 1 then
		grp.set1 = true
		grp.set2 = false
	elseif args.weapon_set == 2 then
		grp.set1 = false
		grp.set2 = true
	elseif args.weapon_set == nil and existing then
		grp.set1 = existing.set1
		grp.set2 = existing.set2
	else
		grp.set1 = true
		grp.set2 = true
	end
	if existing then grp.set3 = existing.set3 end

	-- PoB2 state a gem keeps that the request cannot spell out (which beast a companion summons, mine counts...) or
	-- did not (a stat set or part left out). A gem that stays in its group keeps it, unless the request sets it.
	local old_gems, taken = (existing and existing.gemList) or {}, {}
	local function previous(pos, entry)
		local function fits(old)
			if not old or taken[old] or old.gemId ~= entry.gemId then return false end
			if entry.skillMinion then return old.skillMinion == entry.skillMinion end
			return true
		end
		local pick = fits(old_gems[pos]) and old_gems[pos] or nil
		for _, old in ipairs(old_gems) do
			if pick then break end
			if fits(old) then pick = old end
		end
		if pick then taken[pick] = true end
		return pick
	end
	local KEPT = { "skillMinion", "skillMinionCalcs", "skillMinionItemSet", "skillMinionItemSetCalcs", "skillMinionSkill",
		"skillMinionSkillCalcs", "skillMinionSkillStatSetIndexLookup", "skillMinionSkillStatSetIndexLookupCalcs",
		"skillMineCount", "skillMineCountCalcs", "note" }

	local gem_errors = {}
	local applied_group_ss = false
	for pos, g in ipairs(args.gems or {}) do
		local g_tbl = (type(g) == "table") and g or { name = tostring(g) }
		local g_name = g_tbl.name or g_tbl.gem_id or ""
		local gem_data, g_err = _tc_resolve_gem(g_name, g_tbl.gem_id, g_tbl.variant_id)
		if not gem_data then
			table.insert(gem_errors, tostring(g_name) .. ": " .. tostring(g_err))
		else
			local default_lvl = gem_data.naturalMaxLevel or 20
			local lvl = tonumber(g_tbl.level) or default_lvl
			local qual = tonumber(g_tbl.quality) or 0
			local cnt = tonumber(g_tbl.count) or 1
			local en = (g_tbl.enabled == nil) and true or (g_tbl.enabled == true)
			local ge = gem_data.grantedEffect or (gem_data.grantedEffectId and build.data.skills[gem_data.grantedEffectId])

			local gem_entry = {
				gemId = gem_data.id,
				skillId = gem_data.grantedEffectId,
				nameSpec = gem_data.name,
				level = lvl,
				quality = qual,
				enabled = en,
				count = cnt,
				enableGlobal1 = true,
				enableGlobal2 = true,
				corrupted = false,
				corruptLevel = 0,
			}

			local ss_spec = g_tbl.stat_set_index
			if ss_spec == nil and args.stat_set_index ~= nil and not applied_group_ss and ge and not ge.support then
				ss_spec = args.stat_set_index
				applied_group_ss = true
			end
			if ss_spec ~= nil and ge and ge.id then
				local ss_idx, ss_err = _tc_resolve_stat_set_index(ge, ss_spec)
				if not ss_idx then
					table.insert(gem_errors, tostring(ss_err))
				else
					gem_entry.statSet = { [ge.id] = ss_idx }
					gem_entry.statSetCalcs = { [ge.id] = ss_idx }
				end
			end

			local sp = tonumber(g_tbl.skill_part)
			if sp == nil and args.skill_part ~= nil and ge and not ge.support then
				sp = tonumber(args.skill_part)
			end
			if sp ~= nil then
				gem_entry.skillPart = sp
				gem_entry.skillPartCalcs = sp
			end

			local stages = tonumber(g_tbl.stage_count)
			if stages ~= nil then
				gem_entry.skillStageCount = stages
				gem_entry.skillStageCountCalcs = stages
			end

			local wanted_minion = ge and not ge.support and _tc_minion_request(g_name)
			if wanted_minion and tostring(ge.baseTypeName or ""):find("^" .. wanted_minion.kind .. ": {0}") then
				local prefer = {}
				for i, old in ipairs(old_gems) do -- the gem in this place first, then the others of this group
					if old.skillMinion and not taken[old] and old.gemId == gem_entry.gemId then
						table.insert(prefer, i == pos and 1 or #prefer + 1, old.skillMinion)
					end
				end
				local id, minion_name = _tc_find_minion(wanted_minion.minion, prefer)
				if not id then
					table.insert(gem_errors, string.format("%s: PoB2 has no %s called %s.", tostring(g_name), wanted_minion.kind:lower(), wanted_minion.minion))
				else
					local list = wanted_minion.kind == "Companion" and build.beastList or build.spectreList
					local listed = false
					for _, v in ipairs(list) do listed = listed or v == id end
					if not listed then table.insert(list, id) end
					gem_entry.skillMinion, gem_entry.skillMinionCalcs = id, id
					gem_entry.nameSpec = wanted_minion.kind .. ": " .. minion_name
				end
			end
			if tonumber(g_tbl.minion_skill) then
				gem_entry.skillMinionSkill, gem_entry.skillMinionSkillCalcs = tonumber(g_tbl.minion_skill), tonumber(g_tbl.minion_skill)
			end

			local old = previous(pos, gem_entry)
			if old then
				gem_entry.enableGlobal1 = old.enableGlobal1 ~= false
				gem_entry.enableGlobal2 = old.enableGlobal2 ~= false
				for _, key in ipairs(KEPT) do
					if gem_entry[key] == nil then gem_entry[key] = type(old[key]) == "table" and copyTable(old[key]) or old[key] end
				end
				if old.skillMinion and gem_entry.skillMinion == old.skillMinion and old.nameSpec then gem_entry.nameSpec = old.nameSpec end
				if old.corrupted then -- the same gem the player owns, so it stays corrupted
					gem_entry.corrupted, gem_entry.corruptLevel = true, old.corruptLevel or 0
				end
				if not gem_entry.statSet and type(old.statSet) == "table" then
					gem_entry.statSet = copyTable(old.statSet)
					gem_entry.statSetCalcs = copyTable(type(old.statSetCalcs) == "table" and old.statSetCalcs or old.statSet)
				end
				if gem_entry.skillPart == nil then gem_entry.skillPart, gem_entry.skillPartCalcs = old.skillPart, old.skillPartCalcs end
				if gem_entry.skillStageCount == nil then
					gem_entry.skillStageCount, gem_entry.skillStageCountCalcs = old.skillStageCount, old.skillStageCountCalcs
				end
			end

			table.insert(grp.gemList, gem_entry)
		end
	end

	if #gem_errors > 0 then
		return nil, table.concat(gem_errors, "; ")
	end

	-- A skill granted by an item or passive owns its group. Replacing that group makes PoB2 add the skill again and
	-- hand the old supports to another granted skill, so edit the granted group in place. A weapon's Default Attack
	-- is granted the same way: named again or given supports, it keeps its group, slot and weapon set.
	local granted = existing and existing.source and existing.gemList[1]
	local first = grp.gemList[1]
	local first_effect = first and build.data.skills[first.skillId]
	-- The granted version can be a separate skill with the same name, such as a triggered Lightning Bolt.
	local same_skill = granted and first
		and (first.skillId == granted.skillId or tostring(first.nameSpec):lower() == tostring(granted.nameSpec or ""):lower())
	if granted and first and (same_skill or (first_effect and first_effect.support)) then
		if same_skill then
			granted.statSet = first.statSet or granted.statSet
			granted.statSetCalcs = first.statSetCalcs or granted.statSetCalcs
			granted.skillPart = first.skillPart or granted.skillPart
			granted.skillPartCalcs = first.skillPartCalcs or granted.skillPartCalcs
			granted.skillStageCount = first.skillStageCount or granted.skillStageCount
			granted.skillStageCountCalcs = first.skillStageCountCalcs or granted.skillStageCountCalcs
			table.remove(grp.gemList, 1)
		end
		table.insert(grp.gemList, 1, granted)
		for _, key in ipairs({ "label", "enabled", "includeInFullDPS", "mainActiveSkill", "mainActiveSkillCalcs", "skillPart", "gemList", "set1", "set2", "set3" }) do
			existing[key] = grp[key]
		end
		existing.groupCount = grp.groupCount or existing.groupCount
		grp = existing
	end

	sgl[idx] = grp
	build.skillsTab:ProcessSocketGroup(grp)
	if not quiet and build.skillsTab.controls and build.skillsTab.controls.groupList then
		build.skillsTab.controls.groupList.selIndex = idx
		build.skillsTab.controls.groupList.selValue = grp
	end
	if not quiet and build.skillsTab.SetDisplayGroup then
		build.skillsTab:SetDisplayGroup(grp)
	end
	local prev_main = sgl[build.mainSocketGroup or 1]
	if args.set_as_main == true or (args.set_as_main == nil and idx == 1) then
		build.mainSocketGroup = idx
	end
	-- A new group on every weapon set is measured with the set that happens to show. When that is a swap set only
	-- because the previous main skill needs it, measure the new skill with set 1. The note is written once the build
	-- is measured: the calculation can still move a skill to the set whose weapons it can use.
	local item_set = build.itemsTab and build.itemsTab.activeItemSet
	local shown = item_set and tonumber(item_set.weaponSet) or 1
	local new_shared = not existing and args.weapon_set == nil and build.mainSocketGroup == idx
	local moved_from = nil
	if new_shared and shown ~= 1 then
		local prev_locked = prev_main and prev_main ~= grp and not build.skillsTab:IsSocketGroupInAllWeaponSets(prev_main)
		if prev_locked then
			item_set.weaponSet = 1
			if not quiet then build.itemsTab:PopulateSlots() end
			moved_from = shown
		end
	end
	return { idx = idx, grp = grp, used_granted_group = used_granted_group, new_shared = new_shared, shown = shown, moved_from = moved_from }
end

-- Some gems hold two skills, and the damage is in the second: a totem's first skill only places the totem
-- (Shockwave Totem's slam, for example). Then the default (1) becomes the skill the totem uses. Other gems keep their first
-- skill: a buff's second skill (Wind Dancer's knockback) deals some damage but is not what the gem is for.
local function _tc_pick_totem_skill(grp)
	local list = grp.displaySkillList
	local function types_of(act)
		return (act and (act.skillTypes or (act.activeEffect and act.activeEffect.grantedEffect and act.activeEffect.grantedEffect.skillTypes))) or {}
	end
	if tonumber(grp.mainActiveSkill) == 1 and list and #list > 1 and types_of(list[1])[SkillType.SummonsTotem] then
		-- Placing the totem does no damage; the skill the totem uses does. Known without a weapon, so it holds before one is equipped.
		for i = 2, #list do
			if types_of(list[i])[SkillType.UsedByTotem] then
				grp.mainActiveSkill = i
				return i
			end
		end
	end
end

function tc_set_skill_group(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local sgl = build.skillsTab.socketGroupList
	local ticked = args.only_full_dps ~= nil and sgl[tonumber(args.group_index) or 0]
	if ticked then
		-- Only tick or untick the group for Full DPS; a granted group keeps its source this way.
		ticked.includeInFullDPS = args.only_full_dps == true
		_tc_flush()
		return _tc_ok(_tc_collect_stats_table())
	end
	local idx_ = tonumber(args.group_index)
	local existing = idx_ and build.skillsTab.socketGroupList[idx_]
	if args.only_enabled ~= nil and existing then
		-- The same for switching a group on or off, such as the weapon's plain attack.
		existing.enabled = args.only_enabled == true
		_tc_flush()
		return _tc_ok(_tc_collect_stats_table())
	end
	if args.only_main and existing then
		-- Look at this group, and at the skill of that number in it, without touching its gems.
		build.mainSocketGroup = idx_
		existing.mainActiveSkill = math.max(1, math.floor(tonumber(args.main_active_skill) or existing.mainActiveSkill or 1))
		-- A skill on every weapon set is measured with the set that shows, and looking at another skill can have changed that.
		local shown = tonumber(args.shown_weapon_set)
		if shown and build.itemsTab.activeItemSet.weaponSet ~= shown then
			build.itemsTab.activeItemSet.weaponSet = shown
			build.itemsTab:PopulateSlots()
		end
		_tc_flush()
		return _tc_ok(_tc_collect_stats_table())
	end
	local put, put_err = _tc_put_group(args)
	if not put then return _tc_err(put_err) end
	local idx, grp, used_granted_group = put.idx, put.grp, put.used_granted_group
	local new_shared, shown, moved_from = put.new_shared, put.shown, put.moved_from
	if build.skillsTab.AddUndoState then
		build.skillsTab:AddUndoState()
	end
	_tc_flush()
	for i, g in ipairs(sgl) do
		if g == grp then
			idx = i -- PoB2 can add or drop granted groups while recalculating.
		end
	end
	local picked_active = _tc_pick_totem_skill(grp)
	if picked_active then _tc_flush() end
	local stats = _tc_collect_stats_table()
	stats.group_index = idx
	stats.main_active_skill_picked = picked_active
	stats.used_granted_group = used_granted_group and true or nil
	local measured = build.itemsTab and build.itemsTab.activeItemSet and tonumber(build.itemsTab.activeItemSet.weaponSet) or 1
	local weapon_set_note = nil
	if new_shared and build.mainSocketGroup == idx then
		if measured == 1 and moved_from then
			weapon_set_note = string.format("This new skill is on every weapon set. It is measured with weapon set 1, not swap set %d, which only the previous main skill needed. Pass weapon_set=%d to use that set.", moved_from, moved_from)
		elseif measured ~= 1 and (moved_from or shown == 1) then
			weapon_set_note = string.format("This new skill is on every weapon set. PoB2 measures it with weapon set %d, the set whose weapons it can use, not set 1.", measured)
		elseif measured ~= 1 then
			weapon_set_note = string.format("This new skill is on every weapon set and is measured with weapon set %d, the set the build shows. Pass weapon_set=1 to measure it with set 1.", measured)
		end
	end
	if weapon_set_note then
		stats.weapon_set_note = weapon_set_note
		stats.measured_weapon_set = measured
	end
	return _tc_ok(stats)
end

function tc_remove_skill_group(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local idx = tonumber(args.group_index)
	local sgl = build.skillsTab.socketGroupList
	if not idx or not sgl[idx] then
		return _tc_err("Invalid skill group index: " .. tostring(args.group_index))
	end
	local was_main = idx == (build.mainSocketGroup or 1)
	table.remove(sgl, idx)
	if idx < (build.mainSocketGroup or 1) then
		build.mainSocketGroup = build.mainSocketGroup - 1 -- the main skill moved up one place
	end
	if (build.mainSocketGroup or 1) > #sgl then
		build.mainSocketGroup = math.max(1, #sgl)
	end
	_tc_flush()
	-- The main skill was removed: make the group that deals the most damage main, not whatever slid into its place.
	if was_main and #sgl > 1 then
		local fallback, best, best_dps = build.mainSocketGroup, nil, 0
		for i, g in ipairs(sgl) do
			if g.enabled ~= false and not g.source then
				build.mainSocketGroup = i
				_tc_flush()
				local dps = _tc_combined_dps(build.calcsTab.mainOutput or {}) -- counts minions and average-damage skills too
				if dps > best_dps then best, best_dps = i, dps end
			end
		end
		build.mainSocketGroup = best or fallback
		_tc_flush()
	end
	return _tc_ok(_tc_collect_stats_table())
end

local function _tc_jewel_socket_hint()
	local names = {}
	for nid in pairs(build.itemsTab.sockets or {}) do
		if build.spec.allocNodes[nid] then
			table.insert(names, "Jewel " .. tostring(nid))
		end
	end
	table.sort(names)
	if #names == 0 then
		return "No jewel socket is allocated. Allocate one with modify_passives first"
	end
	return "Use slot_name for an allocated socket: " .. table.concat(names, ", ")
end

-- Remove an item that no slot, item set or passive tree wears any more, so an exported build lists only what it uses.
-- Equipping and trying items would otherwise leave every replaced copy in the build's item list.
local function _tc_drop_if_unused(item)
	if not item or not item.id then return end
	local tab = build.itemsTab
	for slot_name, slot in pairs(tab.slots or {}) do
		if slot.selItemId == item.id then return end
		for _, item_set in pairs(tab.itemSets or {}) do
			if item_set[slot_name] and item_set[slot_name].selItemId == item.id then return end
		end
	end
	for _, spec in ipairs((build.treeTab and build.treeTab.specList) or { build.spec }) do
		for _, id in pairs(spec.jewels or {}) do
			if id == item.id then return end
		end
	end
	tab:DeleteItem(item, true)
end

function tc_equip_item(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local raw_text = args.raw_text
	if not raw_text or raw_text == "" then
		return _tc_err("raw_text is required")
	end
	local item = new("Item"):Item(raw_text)
	if not item or not item.base then
		return _tc_err("Could not parse item text into a valid PoE2 base item")
	end
	item:BuildModList()
	build.itemsTab:AddItem(item, true)

	local target_slot = args.slot_name
	if not target_slot or target_slot == "" then
		target_slot = item:GetPrimarySlot()
		-- A second ring or charm goes into the next empty slot instead of replacing the first one.
		local kind = tostring(target_slot):match("^(%a+) 1$")
		if kind == "Ring" or kind == "Charm" then
			for n = 1, kind == "Ring" and 2 or math.max(3, _tc_num((build.calcsTab.mainOutput or {}).CharmLimit)) do
				local free = build.itemsTab.slots[kind .. " " .. n]
				if free and _tc_num(free.selItemId) == 0 and build.itemsTab:IsItemValidForSlot(item, kind .. " " .. n) then
					target_slot = kind .. " " .. n
					break
				end
			end
		end
	end
	local replaced_item, jewel_warning = nil, nil

	local jewel_node_id = tostring(target_slot):match("^Jewel%s+(%d+)$") or tostring(target_slot):match("^(%d+)$")
	if jewel_node_id then
		local nid = tonumber(jewel_node_id)
		local sock = build.itemsTab.sockets and build.itemsTab.sockets[nid]
		if not sock then
			build.itemsTab:DeleteItem(item, true)
			return _tc_err("Jewel socket node not found: " .. tostring(nid) .. ". " .. _tc_jewel_socket_hint())
		end
		local old_jewel = build.itemsTab.items[build.spec.jewels[nid] or sock.selItemId or 0]
		sock:SetSelItemId(item.id)
		build.spec.jewels[nid] = item.id
		if old_jewel and old_jewel ~= item then
			replaced_item = old_jewel.name
			_tc_drop_if_unused(old_jewel)
		end
		if not (build.spec.allocNodes or {})[nid] then
			jewel_warning = "Jewel socket " .. nid .. " is not allocated, so this jewel does nothing yet. Allocate the socket first."
		end
	else
		local slot = build.itemsTab.slots and build.itemsTab.slots[target_slot]
		if not slot then
			build.itemsTab:DeleteItem(item, true)
			local hint = (item.type == "Jewel" or tostring(target_slot):match("^Jewel")) and (". " .. _tc_jewel_socket_hint()) or ""
			return _tc_err("Unknown equipment slot: " .. tostring(target_slot) .. hint)
		end
		if not build.itemsTab:IsItemValidForSlot(item, target_slot) then
			build.itemsTab:DeleteItem(item, true)
			return _tc_err("Item '" .. tostring(item.name) .. "' (" .. tostring(item.type) .. ") is not valid for slot '" .. tostring(target_slot) .. "'")
		end
		local old = build.itemsTab.items[slot.selItemId or 0]
		replaced_item = old and old.name or nil
		slot:SetSelItemId(item.id)
		if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[target_slot] then
			build.itemsTab.activeItemSet[target_slot].selItemId = item.id
		end
		if old and old ~= item then _tc_drop_if_unused(old) end
	end

	build.itemsTab:PopulateSlots()
	build.itemsTab:AddUndoState()
	_tc_flush()
	local stats = _tc_collect_stats_table()
	stats.equipped_slot = target_slot
	stats.replaced_item = replaced_item
	if jewel_warning then table.insert(stats.warnings, jewel_warning) end
	stats.equipped_item = item.name
	return _tc_ok(stats)
end

function tc_unequip_slot(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local target_slot = args.slot_name or ""
	local jewel_node_id = tostring(target_slot):match("^Jewel%s+(%d+)$") or tostring(target_slot):match("^(%d+)$")
	if jewel_node_id then
		local nid = tonumber(jewel_node_id)
		local sock = build.itemsTab.sockets and build.itemsTab.sockets[nid]
		local old_jewel = build.itemsTab.items[(build.spec and build.spec.jewels and build.spec.jewels[nid]) or (sock and sock.selItemId) or 0]
		if sock then sock:SetSelItemId(0) end
		if build.spec and build.spec.jewels then build.spec.jewels[nid] = 0 end
		if old_jewel then _tc_drop_if_unused(old_jewel) end
	else
		local slot = build.itemsTab.slots and build.itemsTab.slots[target_slot]
		if not slot then
			return _tc_err("Unknown equipment slot: " .. tostring(target_slot))
		end
		local old = build.itemsTab.items[slot.selItemId or 0]
		slot:SetSelItemId(0)
		if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[target_slot] then
			build.itemsTab.activeItemSet[target_slot].selItemId = 0
		end
		if old then _tc_drop_if_unused(old) end
	end
	build.itemsTab:PopulateSlots()
	build.itemsTab:AddUndoState()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

function tc_set_config(payload_json)
	local args = dkjson.decode(payload_json or "{}", 1, dkjson.null) or {} -- keep null: it resets an input
	local missing = _tc_set_inputs(args.config or args)
	build.configTab:BuildModList()
	_tc_flush()
	local stats = _tc_collect_stats_table()
	if #missing > 0 then
		table.insert(stats.warnings, "Not counted, because this build's passive tree has no such quest reward: " .. table.concat(missing, ", ") .. ".")
	end
	return _tc_ok(stats)
end

function tc_config_options()
	local options = {}
	for _, opt in ipairs(LoadModule("Modules/ConfigOptions")) do
		if opt.var then
			local values
			if opt.type == "list" and opt.list then
				values = {}
				for _, entry in ipairs(opt.list) do
					table.insert(values, entry.val)
				end
			end
			table.insert(options, { var = opt.var, type = opt.type, label = opt.label and StripEscapes(opt.label) or "", values = values })
		end
	end
	for _, quest in ipairs(TC_QUEST_REWARDS) do
		if quest.node then
			local values
			if quest.options then
				values = { "None" }
				for _, option in ipairs(quest.options) do table.insert(values, option) end
			end
			table.insert(options, { var = quest.key, type = values and "list" or "check", label = quest.label, values = values })
		end
	end
	return _tc_ok({ options = options })
end

function tc_get_stats()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

local function _tc_serialize_stat_val(val)
	if val == nil then return nil end
	local t = type(val)
	if t == "number" or t == "boolean" or t == "string" then
		return val
	end
	if t == "table" then
		if val.min ~= nil and val.max ~= nil then
			return { min = val.min, max = val.max }
		end
		return tostring(val)
	end
	return tostring(val)
end

local function _tc_is_comment_or_empty(line)
	local s = (line or ""):gsub("^%s+", ""):gsub("%s+$", "")
	if s == "" then return true end
	if s:match("^#") or s:match("^//") then return true end
	return false
end

local function _tc_validate_mod_lines(text)
	local parsed = {}
	local unparsed = {}
	for raw_line in (text or ""):gmatch("([^\r\n]+)") do
		local trimmed = raw_line:gsub("^%s+", ""):gsub("%s+$", "")
		if not _tc_is_comment_or_empty(trimmed) then
			local clean = (StripEscapes and StripEscapes(trimmed)) or trimmed
			local mods, extra = modLib.parseMod(clean)
			if mods and not extra and #mods > 0 then
				table.insert(parsed, trimmed)
			else
				table.insert(unparsed, {
					line = trimmed,
					extra = extra and tostring(extra) or nil,
					status = (mods and #mods > 0) and "partial_ignored" or "unparsed",
				})
			end
		end
	end
	return parsed, unparsed
end

function tc_audit_unparsed_mods()
	_tc_flush()

	local passive_issues = {}
	local alloc_node_names = {}
	local spec = build.spec
	for nid, node in pairs((spec and spec.allocNodes) or {}) do
		local n_name = node.dn or node.name or ""
		if n_name ~= "" and not node.isQuestReward then
			table.insert(alloc_node_names, n_name)
		end
		local sd = node.sd or {}
		local mods = node.mods or {}
		for i = 1, #sd do
			local line = sd[i]
			local m = mods[i]
			if not (m and m.combined) then
				if not m or not m.list then
					table.insert(passive_issues, {
						node_id = nid,
						node_name = n_name,
						ascendancy = node.ascendancyName or "",
						node_type = node.type or "",
						weapon_set = node.allocMode or 0,
						line = tostring(line or ""),
						status = "unparsed",
						extra = nil,
					})
				elseif m.extra and m.extra ~= "" then
					table.insert(passive_issues, {
						node_id = nid,
						node_name = n_name,
						ascendancy = node.ascendancyName or "",
						node_type = node.type or "",
						weapon_set = node.allocMode or 0,
						line = tostring(line or ""),
						status = "partial_ignored",
						extra = tostring(m.extra),
					})
				end
			end
		end
	end
	table.sort(passive_issues, function(a, b)
		if a.node_name ~= b.node_name then return a.node_name < b.node_name end
		return (a.line or "") < (b.line or "")
	end)

	local item_issues = {}
	local equipped_items = {}
	-- One item can be in several slots (a dagger used in both weapon sets): one row that lists them all, in a fixed order.
	local item_slots, slot_order = {}, {}
	local function _note_item(slot_label, it)
		if not it then return end
		if not item_slots[it] then
			item_slots[it] = {}
			table.insert(slot_order, it)
		end
		table.insert(item_slots[it], slot_label)
	end
	local function _audit_item(it)
		local slot_label = item_slots[it][1]
		local iname = it.name or it.baseName or ""
		if iname ~= "" then
			table.insert(equipped_items, iname)
		end
		if it.baseName and it.baseName ~= "" and it.baseName ~= iname then
			table.insert(equipped_items, it.baseName)
		end
		local sections = {
			{ key = "implicit", list = it.implicitModLines },
			{ key = "explicit", list = it.explicitModLines },
			{ key = "enchant", list = it.enchantModLines },
			{ key = "rune", list = it.runeModLines },
			{ key = "buff", list = it.buffModLines },
			{ key = "scourge", list = it.scourgeModLines },
		}
		for _, sec in ipairs(sections) do
			for _, modLine in ipairs(sec.list or {}) do
				if not modLine.disabled and modLine.extra and modLine.extra ~= "" then
					local has_parsed = (modLine.modList and #modLine.modList > 0) and true or false
					table.insert(item_issues, {
						slot = slot_label,
						slots = item_slots[it],
						item_name = it.name or "",
						base_name = it.baseName or "",
						rarity = it.rarity or "",
						section = sec.key,
						line = tostring(modLine.line or ""),
						status = has_parsed and "partial_ignored" or "unparsed",
						extra = tostring(modLine.extra),
					})
				end
			end
		end
	end

	local worn = {}
	for slot_name, slot in pairs((build.itemsTab and build.itemsTab.slots) or {}) do
		if slot.selItemId and slot.selItemId ~= 0 then worn[slot_name] = slot.selItemId end
	end
	for nid, sock in pairs((build.itemsTab and build.itemsTab.sockets) or {}) do
		if sock.selItemId and sock.selItemId ~= 0 then worn["Jewel " .. tostring(nid)] = sock.selItemId end
	end
	local worn_names = {}
	for slot_name in pairs(worn) do table.insert(worn_names, slot_name) end
	table.sort(worn_names)
	for _, slot_name in ipairs(worn_names) do
		_note_item(slot_name, build.itemsTab.items[worn[slot_name]])
	end
	for _, it in ipairs(slot_order) do _audit_item(it) end
	table.sort(item_issues, function(a, b)
		if a.slot ~= b.slot then return a.slot < b.slot end
		return (a.line or "") < (b.line or "")
	end)

	local gem_issues = {}
	local socketed_gems = {}
	local seen_gem_issue = {}
	for gidx, grp in ipairs((build.skillsTab and build.skillsTab.socketGroupList) or {}) do
		if grp.enabled ~= false then
			for _, gemInstance in ipairs(grp.gemList or {}) do
				if gemInstance.enabled ~= false then
					local g_name = gemInstance.nameSpec or (gemInstance.gemData and gemInstance.gemData.name) or ""
					if g_name ~= "" then
						table.insert(socketed_gems, g_name)
					end
					local grantedEffect = (gemInstance.gemData and gemInstance.gemData.grantedEffect) or gemInstance.grantedEffect
					if not grantedEffect then
						local dedup_k = tostring(gidx) .. "|" .. g_name .. "|unsupported_gem|"
						if not seen_gem_issue[dedup_k] then
							seen_gem_issue[dedup_k] = true
							table.insert(gem_issues, {
								group_index = gidx,
								group_label = grp.label or "",
								gem_name = g_name,
								stat_set = "",
								stat_id = "",
								stat_value = nil,
								line = gemInstance.errMsg or "Gem grantedEffect unavailable in PoB2",
								status = "unsupported_gem",
							})
						end
					else
						local skill_stat_map = (build.data and build.data.skillStatMap) or {}
						for sidx, statSet in ipairs(grantedEffect.statSets or {}) do
							local ok_stats, stats = pcall(calcLib.buildSkillInstanceStats, gemInstance, grantedEffect, statSet)
							if ok_stats and type(stats) == "table" and build.data and build.data.describeStats then
								local scope = statSet.statDescriptionScope or "skill_stat_descriptions"
								local ok_desc, descriptions, lineMap = pcall(build.data.describeStats, stats, scope)
								if ok_desc and type(descriptions) == "table" then
									local raw_stat_map = statSet.statMap or {}
									for _, line in ipairs(descriptions) do
										if line and line ~= "" then
											local statName = lineMap and lineMap[line]
											if statName and statName ~= "" then
												local mapped = (rawget(raw_stat_map, statName) ~= nil) or (skill_stat_map[statName] ~= nil)
												if not mapped then
													local dedup_k = tostring(gidx) .. "|" .. g_name .. "|" .. tostring(statName) .. "|" .. tostring(line)
													if not seen_gem_issue[dedup_k] then
														local stat_sets = { { index = sidx, label = statSet.label or "" } }
														seen_gem_issue[dedup_k] = stat_sets
														table.insert(gem_issues, {
															stat_sets = stat_sets,
															group_index = gidx,
															group_label = grp.label or "",
															gem_name = g_name,
															stat_set = statSet.label or tostring(sidx),
															stat_set_index = sidx,
															stat_id = tostring(statName),
															stat_value = _tc_serialize_stat_val(stats[statName]),
															line = tostring(line),
															status = "unmapped_skill_stat",
														})
													else
														table.insert(seen_gem_issue[dedup_k], { index = sidx, label = statSet.label or "" })
													end
												end
											end
										end
									end
								end
							end
						end
					end
				end
			end
		end
	end

	local custom_mod_blocks = {}
	local cfgSet = build.configTab and build.configTab.configSets and build.configTab.configSets[build.configTab.activeConfigSetId or 1]
	for _, blk in ipairs((cfgSet and cfgSet.customModsList) or {}) do
		local p_lines, u_lines = _tc_validate_mod_lines(blk.text or "")
		table.insert(custom_mod_blocks, {
			title = blk.title or "Default",
			enabled = blk.enabled ~= false,
			parsed_lines = p_lines,
			unparsed_lines = u_lines,
		})
	end

	-- Match PoB's EstimatePlayerProgress, including free nodes and all three weapon sets.
	-- The issue list below contains only lines that the parser could not fully explain.
	local used, ascUsed, secondaryUsed, _, set1, set2, set3 = build.spec:CountAllocNodes()
	local output = build.calcsTab.mainOutput or {}
	-- The UI also displays set 3 when selected in a saved build. Check the actual unlock.
	local modDB = build.calcsTab.mainEnv and build.calcsTab.mainEnv.modDB
	return _tc_ok({
		passives = passive_issues,
		items = item_issues,
		gems = gem_issues,
		custom_mod_blocks = custom_mod_blocks,
		quest_rewards_on = (function()
			local on = {}
			for _, quest in ipairs(TC_QUEST_REWARDS) do on[quest.key] = TC_GetQuest(build.spec, quest) or nil end
			return on
		end)(),
		build_context = {
			passive_allocation = {
				used = used, ascendancy = ascUsed, secondary_ascendancy = secondaryUsed,
				weapon_sets = { set1, set2, set3 },
				third_set_unlocked = modDB and not not modDB:Flag(nil, "AdditionalWeaponSet"),
				extra = output.ExtraPoints or 0,
				weapon_set_limit = (build.maxWeaponSets or 0) + (output.PassivePointsToWeaponSetPoints or 0),
			},
			allocated_nodes = alloc_node_names,
			equipped_items = equipped_items,
			socketed_gems = socketed_gems,
			enemy_level = build.calcsTab.mainEnv and build.calcsTab.mainEnv.enemyLevel,
			-- Either weapon set: a "while dual wielding" line on the tree helps the set that holds two weapons.
			dual_wielding = ((build.calcsTab.mainEnv and build.calcsTab.mainEnv.player.modDB.conditions.DualWielding)
				or _tc_is_dual_wielding() or _tc_is_dual_wielding(" Swap")) and true or false,
		},
		stats = _tc_collect_stats_table(),
	})
end

-- Capture a *single* poison, before PoB selects the strongest rolls of repeated attacks.
-- CalcOffence overwrites PoisonUnmitigatedDamage on each weapon pass. The last pass
-- anchors the scale, while the actual hand ranges come from the individual outputs.
local function _tc_stab_pass(out, skill, enemyDB)
	local hands = {}
	for _, hand in ipairs({ "MainHand", "OffHand" }) do
		local h = out[hand]
		-- PoB leaves an empty OffHand table when only one dagger is equipped.
		if h and h.AverageHit ~= nil then
			local dot = hand == "MainHand" and skill.poisonCfg or skill.OHpoisonCfg
			local cfg = hand == "MainHand" and skill.weapon1Cfg or skill.weapon2Cfg
			local mods = skill.skillModList
			local faster = (calcLib.mod(mods, cfg, "PoisonFaster") + enemyDB:Sum("INC", nil, "SelfPoisonFaster") / 100)
				/ calcLib.mod(mods, cfg, "PoisonSlower")
			local function sum(suffix)
				return _tc_num(h["Physical"..suffix]) + _tc_num(h["Chaos"..suffix])
			end
			table.insert(hands, {
				name = hand, hit = h.AverageHit, hit_chance = h.HitChance,
				mana_on_hit = _tc_num(h.ManaOnHit), life_on_hit = _tc_num(h.LifeOnHit),
				rate_mod = faster, effect_mod = dot and calcLib.mod(mods, dot, "AilmentEffect"),
				can_crit = not mods:Flag(cfg, "AilmentsAreNeverFromCrit"),
				hand_magnitude = dot and calcLib.mod(mods, dot, "AilmentMagnitude"),
				poison_hit = h.PoisonChanceOnHit, poison_crit = h.PoisonChanceOnCrit,
				low = sum("StoredHitMin"), high = sum("StoredHitMax"),
				crit_low = sum("StoredCritMin"), crit_high = sum("StoredCritMax"),
				crit_chance = h.CritChance, source = sum("StoredCombinedAvg"),
				poison_low = _tc_num(h.PoisonPhysicalMin) + _tc_num(h.PoisonChaosMin),
				poison_high = _tc_num(h.PoisonPhysicalMax) + _tc_num(h.PoisonChaosMax),
			})
		end
	end
	return {
		hands = hands, duration = out.PoisonDuration, limit = out.PoisonStacksMax,
		application = out.PoisonUnmitigatedDamage, taken = out.PoisonEffMult,
		mana_leech = _tc_leech_only(out, "Mana"), life_leech = _tc_leech_only(out, "Life"),
		magnitude = out.PoisonMagnitudeEffect, base = data.misc.PoisonPercentBase,
		total = out.TotalDotDPS, poison = out.TotalPoisonDPS or out.PoisonDPS,
		ground = out.CausticGroundFromPoison or false, rate = out.Speed,
	}
end

-- What one use of the main skill deals per hand before mitigation, and how its hits turn into Poison.
function tc_skill_hits()
	_tc_flush()
	local out = build.calcsTab.mainOutput or {}
	local skill = build.calcsTab.mainEnv.player.mainSkill
	local enemyDB = build.calcsTab.mainEnv.enemyDB
	local ignores = skill.skillModList:Flag(skill.skillCfg, "IgnoreEnemyPhysicalDamageReduction") or skill.skillModList:Flag(skill.skillCfg, "IgnoreEnemyArmour")
	local armour = ignores and 0 or math.max(enemyDB:Override(nil, "Armour") or calcLib.val(enemyDB, "Armour") or 0, 0)
	-- PoB2 gives no multiplier for a damage type the hit does not deal, so work out what an Impale would meet.
	local function taken(kind)
		return (1 + enemyDB:Sum("INC", skill.skillCfg, "DamageTaken", kind .. "DamageTaken") / 100) * enemyDB:More(skill.skillCfg, "DamageTaken", kind .. "DamageTaken")
	end
	local chaos_res = math.min(enemyDB:Sum("BASE", nil, "ChaosResist"), 75)
	if chaos_res > 0 then
		chaos_res = math.max(chaos_res - skill.skillModList:Sum("BASE", skill.skillCfg, "ChaosPenetration"), 0)
	end
	local chaos_fallback = (1 - chaos_res / 100) * taken("Chaos")
	local physical_fallback = taken("Physical")
	local hands = {}
	for _, hand in ipairs({ "MainHand", "OffHand" }) do
		local h = out[hand]
		if h and (_tc_num(h.AverageHit) > 0 or _tc_num(h.PhysicalStoredHitAvg) > 0) then
			table.insert(hands, {
				hand = hand,
				physical = _tc_num(h.PhysicalStoredHitAvg),
				physical_with_crits = _tc_num(h.PhysicalStoredCombinedAvg),
				poison_source = _tc_num(h.PhysicalStoredCombinedAvg) + _tc_num(h.ChaosStoredCombinedAvg),
				mitigated_hit = _tc_num(h.AverageHit),
				chaos_taken = _tc_num(h.ChaosEffMult, chaos_fallback),
				impale_chance = _tc_num(h.ImpaleChance),
				physical_taken = _tc_num(h.PhysicalEffMult, physical_fallback),
			})
		end
	end
	-- The description of some versions leaves the ban out, so read the stats of this version and its supports.
	local set_index = tonumber(skill.activeEffect.statSet and skill.activeEffect.statSet.index) or 1
	local extract_ban
	for _, effect in ipairs(skill.effectList or { skill.activeEffect }) do
		for sidx, statSet in ipairs(effect.grantedEffect.statSets or {}) do
			if effect ~= skill.activeEffect or sidx == set_index then
				for _, stat in ipairs(statSet.stats or {}) do
					if stat == "cannot_extract_impale" then
						extract_ban = extract_ban or effect.grantedEffect.name
					end
				end
			end
		end
	end
	local later = _tc_sustained_output()
	return _tc_ok({
		skill = skill.activeEffect.grantedEffect.name,
		extract_ban = extract_ban,
		deals_no_chaos = skill.skillModList:Flag(skill.skillCfg, "DealNoChaos", "DealNoDamage") or false,
		stat_set_index = set_index,
		hands = hands,
		enemy_armour = armour,
		armour_ratio = data.misc.ArmourRatio,
		armour_cap = data.misc.EnemyPhysicalDamageReductionCap,
		hits_with_both = skill.skillData.doubleHitsWhenDualWielding and true or false,
		poison_chance = _tc_num(out.PoisonChance),
		poison_magnitude_first = _tc_num(out.PoisonMagnitudeEffect, 1),
		poison_magnitude_later = _tc_num(later.PoisonMagnitudeEffect, 1),
		poison_duration = _tc_num(out.PoisonDuration),
		poison_taken = _tc_num(out.PoisonEffMult, 1),
		poisons_at_once = _tc_num(out.PoisonStacksMax, 1),
		stab = skill.activeEffect.grantedEffect.name == "Viper Strike" and _tc_stab_pass(out, skill, enemyDB) or nil,
	})
end

-- Life and Mana flasks in their slots, from the item's own flask data and the character's flask modifiers, read with
-- every flask and charm switched off so a flask's own effect or a "while using a flask" bonus cannot feed back in.
-- The slots' switches are put back before returning. PoB2 has no kill-charge data, so none is reported.
local function _tc_flask_readings()
	local tab = build.itemsTab
	local saved = {}
	for _, slot in pairs(tab.slots or {}) do
		local it = tab.items[slot.selItemId or 0]
		if it and (it.type == "Flask" or it.type == "Charm") then
			table.insert(saved, { slot = slot, active = slot.active })
			slot.active = false
		end
	end
	local found = {}
	local function read()
		_tc_flush()
		local env = build.calcsTab and build.calcsTab.mainEnv
		local db = env and env.player and env.player.modDB
		if not db then return end
		for _, name in ipairs({ "Flask 1", "Flask 2", "Flask 3", "Flask 4", "Flask 5" }) do
			local slot = tab.slots[name]
			local it = slot and tab.items[slot.selItemId or 0]
			local fd = it and it.flaskData
			local base = it and it.base and it.base.flask
			if it and it.type == "Flask" and fd and base and (base.life or base.mana) then
				local kind = base.life and "Life" or "Mana"
				local lk = kind:lower()
				local rec_inc = db:Sum("INC", nil, "Flask" .. kind .. "Recovery")
				local rec_more = db:More(nil, "Flask" .. kind .. "Recovery")
				local dur_inc = db:Sum("INC", nil, "FlaskDuration")
				local rate_inc = db:Sum("INC", nil, "FlaskRecoveryRate")
				local kind_rate_inc = db:Sum("INC", nil, "Flask" .. kind .. "RecoveryRate")
				local used_inc = db:Sum("INC", nil, "FlaskChargesUsed", kind .. "FlaskChargesUsed")
				local gained_inc = db:Sum("INC", nil, "FlaskChargesGained", kind .. "FlaskChargesGained") + _tc_num(fd.gainInc)
				local generated = db:Sum("BASE", nil, "FlaskChargesGenerated", kind .. "FlaskChargesGenerated") + _tc_num(fd.gainBase)
				local item_total = _tc_num(fd[lk .. "Base"])
				-- Match ItemsTab: duration and global recovery rate affect only the gradual portion.
				local instant = _tc_num(fd.instantPerc) + db:Sum("BASE", nil, "FlaskInstantRecovery", kind .. "FlaskInstantRecovery")
				local share = math.max(0, math.min(instant / 100, 1))
				local effect = 1 + db:Sum("INC", { actor = "player" }, "FlaskEffect") / 100
				local rate = _tc_num(build.calcsTab.mainOutput[kind .. "RecoveryRateMod"], 1)
				local total = item_total * (1 + rec_inc / 100) * rec_more * effect
					* (share + (1 - share) * (1 + dur_inc / 100) * rate)
				local seconds = _tc_num(fd.duration) * (1 + dur_inc / 100) / (1 + rate_inc / 100) / (1 + kind_rate_inc / 100)
				table.insert(found, {
					slot = name,
					kind = lk,
					name = it.name or "",
					base_name = it.baseName or "",
					rarity = it.rarity or "",
					base_recovery = _tc_num(base[lk]),
					base_seconds = _tc_num(base.duration),
					base_capacity = _tc_num(base.chargesMax),
					base_cost = _tc_num(base.chargesUsed),
					item_recovery = item_total,
					item_seconds = _tc_num(fd.duration),
					instant_percent = instant,
					recovery = total,
					seconds = seconds,
					capacity = _tc_num(fd.chargesMax),
					cost = math.floor(_tc_num(fd.chargesUsed) * (1 + used_inc / 100)),
					per_second = generated * (1 + gained_inc / 100) * _tc_num(fd.gainMod, 1),
					gained_inc = gained_inc,
					chance_not_consumed = db:Sum("BASE", nil, "FlaskChanceNotConsumeCharges"),
					low_life_more = (lk == "life") and db:More(nil, "FlaskLifeRecoveryLowLife") or 1,
					cannot_recover = (lk == "life" and db:Flag(nil, "CannotRecoverLifeOutsideLeech")) or db:Flag(nil, kind .. "FlaskDoesNotApply") or db:Flag(nil, "FlasksDoNotApplyToPlayer") or false,
					also_energy_shield = db:Flag(nil, kind .. "FlaskAppliesToEnergyShield") or false,
					also_life = db:Flag(nil, kind .. "FlaskAppliesToLife") or false,
					effect_not_removed = (fd[lk .. "EffectNotRemoved"] == true or _tc_num(fd[lk .. "EffectNotRemoved"]) ~= 0) or db:Flag(nil, kind .. "FlaskEffectNotRemoved") or false,
				})
			end
		end
	end
	local ok, err = pcall(read)
	for _, s in ipairs(saved) do s.slot.active = s.active end
	_tc_flush()
	if not ok then error(err, 0) end
	return found
end

-- The enemy level and the base defences the Configuration tab gives the calculated enemy. Each field lists the raw
-- BASE values of the config-sourced mods, read from the mod lists directly because Tabulate drops zero values,
-- next to the typed input, PoB2's preset placeholder, any override and the value after other enemy modifiers.
local _TC_ENEMY_DEFENCES = {
	{ key = "armour", var = "enemyArmour", stat = "Armour", source = "Config" },
	{ key = "evasion", var = "enemyEvasion", stat = "Evasion", source = "Config" },
	{ key = "fire_resist", var = "enemyFireResist", stat = "FireResist", source = "EnemyConfig", elemental = true },
	{ key = "cold_resist", var = "enemyColdResist", stat = "ColdResist", source = "EnemyConfig", elemental = true },
	{ key = "lightning_resist", var = "enemyLightningResist", stat = "LightningResist", source = "EnemyConfig", elemental = true },
	{ key = "chaos_resist", var = "enemyChaosResist", stat = "ChaosResist", source = "EnemyConfig", resist = true },
}

local function _tc_enemy_defences()
	local env = build.calcsTab and build.calcsTab.mainEnv
	local enemyDB = env and env.enemyDB
	if not enemyDB then return nil end
	local input = build.configTab.input or {}
	local placeholder = build.configTab.placeholder or {}
	local fields = {}
	for _, f in ipairs(_TC_ENEMY_DEFENCES) do
		local config, others = {}, 0
		local db = enemyDB
		while db do
			for _, mod in ipairs((db.mods and db.mods[f.stat]) or {}) do
				if mod.type == "BASE" and mod.source == f.source then
					table.insert(config, type(mod.value) == "number" and mod.value or tostring(mod.value))
				elseif mod.type == "BASE" then
					others = others + 1
				end
			end
			db = db.parent
		end
		local extra = f.elemental and "ElementalResist" or nil
		local value = enemyDB:Sum("BASE", nil, f.stat, extra) * math.max(calcLib.mod(enemyDB, nil, f.stat, extra), 0)
		local item = {
			config = config, other_base_mods = others,
			input = input[f.var], placeholder = placeholder[f.var],
			override = enemyDB:Override(nil, f.stat), value = value,
		}
		if f.elemental or f.resist then
			-- CalcOffence can replace this base with a character's own resistance.
			local flag = "Enemy"..f.stat.."EqualToYours"
			if item.override == nil then
				if env.modDB:Flag(nil, flag) then
					item.equal_to = "player"
				elseif env.partyMembers and env.partyMembers.modDB and env.partyMembers.modDB:Flag(nil, flag) then
					item.equal_to = "party member"
				end
			end
			item.max = enemyDB:Flag(nil, "DoNotChangeMaxResFromConfig") and data.misc.EnemyMaxResist
				or math.min(math.max(input[f.var] or data.misc.EnemyMaxResist, data.misc.EnemyMaxResist), data.misc.MaxResistCap)
		end
		fields[f.key] = item
	end
	return {
		level = env.enemyLevel, level_input = input.enemyLevel, level_placeholder = placeholder.enemyLevel,
		max_level = data.misc.MaxEnemyLevel, boss = input.enemyIsBoss, fields = fields,
	}
end

-- Timings and damage of the main skill's stat sets and of the curses the build casts, each read from PoB2 with that
-- skill as the main skill. Only the main skill, its stat set and (with disable_groups) group switches change while
-- measuring, and all of them are put back before returning. enemy_defences adds the enemy readback; enemy_only
-- returns just that readback without measuring anything.
function tc_skill_windows(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	_tc_flush()
	if args.enemy_only then
		local eok, enemy = pcall(_tc_enemy_defences)
		if not eok or not enemy then
			return _tc_err("Reading the enemy's defences failed: " .. tostring(enemy))
		end
		return _tc_ok({ enemy = build.configTab.input.enemyIsBoss, enemy_defences = enemy })
	end
	local groups = build.skillsTab.socketGroupList or {}
	local main_idx = tonumber(args.group) or build.mainSocketGroup or 1
	local main_grp = groups[main_idx]
	if not main_grp then
		return _tc_err("No skill group " .. tostring(main_idx) .. ".")
	end
	local saved = { main = build.mainSocketGroup, groups = {}, gems = {} }
	for i, grp in ipairs(groups) do
		saved.groups[i] = { active = grp.mainActiveSkill, enabled = grp.enabled }
		for _, gem in ipairs(grp.gemList or {}) do
			local function copy(t)
				if type(t) ~= "table" then return t end
				local c = {}
				for k, v in pairs(t) do c[k] = v end
				return c
			end
			table.insert(saved.gems, { gem = gem, statSet = copy(gem.statSet), statSetCalcs = copy(gem.statSetCalcs) })
		end
	end
	local disabled = {}
	for _, gi in ipairs(args.disable_groups or {}) do
		gi = tonumber(gi)
		if gi and groups[gi] and gi ~= main_idx then disabled[gi] = true end
	end

	-- Which skills to read: every stat set of the main skill, and the current set of each enabled curse.
	local targets = {}
	local main_k = main_grp.mainActiveSkill or 1
	local main_act = main_grp.displaySkillList and main_grp.displaySkillList[main_k]
	local main_ge = main_act and main_act.activeEffect and main_act.activeEffect.grantedEffect
	if not main_ge then
		return _tc_err("Skill group " .. tostring(main_idx) .. " has no active skill PoB2 can calculate.")
	end
	local main_cur = tonumber(main_act.activeEffect.statSet and main_act.activeEffect.statSet.index) or 1
	for ss = 1, math.max(1, #(main_ge.statSets or {})) do
		table.insert(targets, { gi = main_idx, k = main_k, ss = ss, role = "main", current = (ss == main_cur) })
	end
	if not args.main_only then
		for gi, grp in ipairs(groups) do
			if grp.enabled ~= false and not disabled[gi] then
				for k, act in ipairs(grp.displaySkillList or {}) do
					local ge = act.activeEffect and act.activeEffect.grantedEffect
					if (gi ~= main_idx or k ~= main_k) and ge and not ge.support and ge.skillTypes and ge.skillTypes[SkillType.AppliesCurse] then
						local ss = tonumber(act.activeEffect.statSet and act.activeEffect.statSet.index) or 1
						table.insert(targets, { gi = gi, k = k, ss = ss, role = "curse", current = true })
					end
				end
			end
		end
	end

	local rows = {}
	local function measure()
		for gi in pairs(disabled) do groups[gi].enabled = false end
		for _, t in ipairs(targets) do
			local grp = groups[t.gi]
			local act = grp.displaySkillList and grp.displaySkillList[t.k]
			local ge = act and act.activeEffect and act.activeEffect.grantedEffect
			local src = act and act.activeEffect and act.activeEffect.srcInstance
			if ge and src then
				build.mainSocketGroup = t.gi
				grp.mainActiveSkill = t.k
				src.statSet = src.statSet or {}
				src.statSetCalcs = src.statSetCalcs or {}
				src.statSet[ge.id] = t.ss
				src.statSetCalcs[ge.id] = t.ss
				_tc_flush()
				local out = build.calcsTab.mainOutput or {}
				local skill = build.calcsTab.mainEnv and build.calcsTab.mainEnv.player.mainSkill
				local skill_name = skill and skill.activeEffect and _tc_skill_display_name(skill) or ""
				local now = grp.displaySkillList and grp.displaySkillList[t.k]
				local target_name = (now and _tc_skill_display_name(now)) or ge.name
				local got_ss = tonumber(skill and skill.activeEffect.statSet and skill.activeEffect.statSet.index) or 1
				local time = _tc_hand_stat(out, "Time")
				local speed = _tc_num(out.Speed)
				if time <= 0 and speed > 0 then time = 1 / speed end
				-- Minimums, conversions and forced maxima can override the requested zero-charge setup.
				local charges = {}
				for _, name in ipairs({ "Power", "Frenzy", "Endurance", "Siphoning", "Challenger",
					"Blitz", "Inspiration", "Blood", "Spirit", "Brutal", "Absorption", "Affliction" }) do
					charges[name] = tonumber(out[name .. "Charges"])
				end
				local label = ge.statSets and ge.statSets[t.ss] and ge.statSets[t.ss].label
				-- How the skill is used, so a caller can refuse what one timed use per press cannot describe.
				-- PoB2 keeps the flags on the skill's stat set, not on the skill.
				local set_used = skill and skill.activeEffect and skill.activeEffect.statSet
				local flags = (set_used and set_used.skillFlags) or {}
				local types = (skill and skill.skillTypes) or {}
				local sdata = (skill and skill.skillData) or {}
				local bite
				if args.bite and ge.id == "VipersBitePlayer" and label == "Strike" then
					-- Read the Strike before switching to Serpent. LeechRateTotal excludes flat
					-- gains, which the simulator awards separately for each landed hand.
					bite = _tc_stab_pass(out, skill, build.calcsTab.mainEnv.enemyDB)
					bite.usage_limits = _tc_collect_stats_table().offense.usage_limits
					for _, effect in ipairs(skill.effectList or {}) do
						local support = effect.grantedEffect
						local set = support and support.support and support.statSets and support.statSets[1]
						for _, stat in ipairs(set and set.constantStats or {}) do
							if stat[1] == "inflict_impale_X_times_on_hit" and _tc_num(stat[2]) > 0 then
								bite.impales = true
							end
						end
					end
				end
				-- Every support PoB2 applied to this skill, including ones granted by items or the group.
				local supports = 0
				for _, effect in ipairs(skill and skill.effectList or {}) do
					if effect.grantedEffect and effect.grantedEffect.support then supports = supports + 1 end
				end
				local mods, scfg = skill and skill.skillModList, skill and skill.skillCfg
				-- Each hand's own reading (AverageDamage already includes the chance to hit), so a caller can
				-- check how PoB2 combines dual-wielded hits before counting them per contact.
				local hand_rows = {}
				for _, hand in ipairs({ "MainHand", "OffHand" }) do
					local h = out[hand]
					if type(h) == "table" and h.AverageDamage ~= nil then
						table.insert(hand_rows, {
							hand = hand, average_damage = _tc_num(h.AverageDamage), average_hit = _tc_num(h.AverageHit),
							hit_chance = _tc_num(h.HitChance), speed = _tc_num(h.Speed), time = _tc_num(h.Time),
							mana_on_hit = _tc_num(h.ManaOnHit), life_on_hit = _tc_num(h.LifeOnHit),
							es_on_hit = _tc_num(h.EnergyShieldOnHit),
						})
					end
				end
				table.insert(rows, {
					hands = hand_rows,
					double_hits = (sdata.doubleHitsWhenDualWielding or sdata.combinesHitsWhenDualWielding) and true or false,
					-- The clock before PoB2 caps Speed at the cooldown (CalcOffence sets CastRate first),
					-- and what else shapes Speed, so a caller can tell an action from a use rate.
					cast_rate = _tc_same_hand_stat(out, "CastRate"),
					repeats = tonumber(out.Repeats),
					reload_time = _tc_num(out.ReloadTime) > 0 and _tc_num(out.ReloadTime) or nil,
					firing_rate = _tc_num(out.FiringRate) > 0 and _tc_num(out.FiringRate) or nil,
					stored_uses = tonumber(out.StoredUses),
					cooldown_not_consumed = mods and mods:Sum("BASE", scfg, "CooldownChanceNotConsume") or nil,
					cooldown_does_not_limit = (mods and mods:Flag(scfg, "CooldownDoesNotLimitSkillSpeed")) and true or false,
					group_source = grp.source,
					skill_id = ge.id,
					support_count = supports,
					triggered = (flags.triggered or sdata.triggered) and true or false,
					minion = (flags.minion or out.Minion ~= nil) and true or false,
					totem = flags.totem and true or false,
					trap = flags.trap and true or false,
					mine = flags.mine and true or false,
					channelled = types[SkillType.Channel] and true or false,
					shows_average = sdata.showAverage and true or false,
					impale_dps = _tc_num(out.ImpaleDPS),
					hit_chance = _tc_num(out.HitChance),
					es_cost = _tc_num(out.ESCost),
					curse_delay_known = (t.role == "curse") and (out.CurseDelay ~= nil) or nil,
					group = t.gi,
					group_label = grp.label or "",
					role = t.role,
					skill = target_name,
					measured_skill = skill_name,
					matches = (skill_name == target_name and got_ss == t.ss),
					stat_set_index = t.ss,
					stat_set_label = label and tostring(label) or nil,
					current = t.current,
					action_time = time > 0 and time or nil,
					life_leech_rate = _tc_leech_rate(out, "Life"),
					mana_leech_rate = _tc_leech_rate(out, "Mana"),
					uses_per_second = speed > 0 and speed or nil,
					charges = charges,
					time_hitting = _tc_time_hitting(out, skill),
					shock_chance = _tc_hand_stat(out, "ShockChanceOnHit"),
					duration = _tc_num(out.Duration) > 0 and _tc_num(out.Duration) or nil,
					curse_delay = (t.role == "curse") and _tc_num(out.CurseDelay) or nil,
					cooldown = _tc_num(out.Cooldown) > 0 and _tc_num(out.Cooldown) or nil,
					hit_dps = _tc_num(out.TotalDPS),
					average_hit = _tc_hand_stat(out, "AverageHit"),
					dot_dps = _tc_num(out.TotalDotDPS or out.TotalDot),
					combined_dps = _tc_num(out.CombinedDPS),
					mana_cost = _tc_num(out.ManaCost),
					life_cost = _tc_num(out.LifeCost),
					ignite_dps = _tc_num(out.IgniteDPS),
					-- CalcOffence computes UnmitigatedDamage from one average application before
					-- selecting the strongest roll or multiplying by active ailments.
					ignite_application_dps = out.IgniteUnmitigatedDamage and out.IgniteEffMult
						and _tc_num(out.IgniteDuration) > 0
						and out.IgniteUnmitigatedDamage * out.IgniteEffMult / out.IgniteDuration or nil,
					ignite_chance_on_hit = _tc_hand_stat(out, "IgniteChanceOnHit"),
					ignite_stacks_max = tonumber(out.IgniteStacksMax),
					ignite_can_stack = flags.igniteCanStack and true or false,
					ignite_duration = _tc_num(out.IgniteDuration) > 0 and _tc_num(out.IgniteDuration) or nil,
					burning_dps = _tc_num(out.TotalDot),
					bite = bite,
					channel_fuel = _tc_channel_fuel(skill, t.ss, build.calcsTab.mainEnv.useAltGemQualityStats),
					sigil_data = _tc_sigil_data(skill, t.ss, build.calcsTab.mainEnv.useAltGemQualityStats, out),
				})
			end
		end
	end
	local ok, err = pcall(measure)
	build.mainSocketGroup = saved.main
	for i, grp in ipairs(groups) do
		if saved.groups[i] then
			grp.mainActiveSkill = saved.groups[i].active
			grp.enabled = saved.groups[i].enabled
		end
	end
	for _, s in ipairs(saved.gems) do
		s.gem.statSet = s.statSet
		s.gem.statSetCalcs = s.statSetCalcs
	end
	_tc_flush()
	if not ok then
		return _tc_err("Measuring skill timings failed: " .. tostring(err))
	end
	local disabled_list = {}
	for gi in pairs(disabled) do table.insert(disabled_list, gi) end
	table.sort(disabled_list)
	local flasks
	if args.flasks then
		local fok, found = pcall(_tc_flask_readings)
		if not fok then
			return _tc_err("Reading flasks failed: " .. tostring(found))
		end
		flasks = found
	end
	local enemy_defences
	if args.enemy_defences then
		local eok, found = pcall(_tc_enemy_defences)
		if not eok or not found then
			return _tc_err("Reading the enemy's defences failed: " .. tostring(found))
		end
		enemy_defences = found
	end
	return _tc_ok({
		flasks = flasks,
		enemy_defences = enemy_defences,
		main_group = main_idx,
		skill = main_ge.name,
		current_stat_set_index = main_cur,
		disabled_groups = disabled_list,
		enemy = build.configTab and build.configTab.input and build.configTab.input.enemyIsBoss or nil,
		rows = rows,
	})
end

-- Everything reachable_damage.py needs about the build's skills. `facts` lists every enabled skill with its game stats
-- (each stat set at the gem's own level and quality), cooldown, stored uses, cast time, types and supports; that part
-- costs no calculation. `lines` are the passive and item lines about gaining charges. `measure` = {{group, skill, stat_set,
-- stages, changed}, ...} (the last two may be left out or false; `changed` is a config input to set for that row only, or
-- {minion_skill = n} for another skill of the minion), or "main" for every stat set of the main skill, is one calculation per row plus
-- one to put the build back. Nothing in the build changes.
function tc_reach_facts(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	_tc_flush()
	local groups = build.skillsTab.socketGroupList or {}
	local env = build.calcsTab and build.calcsTab.mainEnv
	if not env then return _tc_err("PoB2 has not calculated this build.") end
	local alt = env.useAltGemQualityStats
	local type_names = {}
	-- PoB2 has two names for some types (Damage and Hit are both 7): always take the first by alphabet.
	for name, id in pairs(SkillType) do
		if not type_names[id] or name < type_names[id] then type_names[id] = name end
	end
	local main_idx = build.mainSocketGroup or 1

	local function numbers(effect, ge, set)
		local ok, stats = pcall(calcLib.buildSkillInstanceStats, effect, ge, set, alt)
		local out = {}
		for k, v in pairs(ok and type(stats) == "table" and stats or {}) do
			if type(v) == "number" then out[tostring(k)] = v end
		end
		return out
	end
	-- displaySkillList is rebuilt from the calculation, so it is what a player can select in PoB2.
	local function fact(gi, grp, k, act)
		local ae = act.activeEffect
		local ge = ae and ae.grantedEffect
		if not ge then return nil end
		local types, sets, supports = {}, {}, {}
		for id, on in pairs(act.skillTypes or ge.skillTypes or {}) do
			if on and type_names[id] then table.insert(types, type_names[id]) end
		end
		table.sort(types)
		for i, set in ipairs(ge.statSets or {}) do
			sets[i] = { index = i, label = tostring(set.label or ge.name), stats = numbers(ae, ge, set) }
		end
		for _, eff in ipairs(act.effectList or {}) do
			local sge = eff.grantedEffect
			if sge and sge.support then
				table.insert(supports, { name = sge.name, stats = sge.statSets and sge.statSets[1] and numbers(eff, sge, sge.statSets[1]) or {} })
			end
		end
		local data_, mods, cfg = act.skillData or {}, act.skillModList, act.skillCfg
		local cooldown = _tc_num(data_.cooldown)
		if cooldown > 0 and mods and type(calcSkillCooldown) == "function" then
			local ok, value = pcall(calcSkillCooldown, mods, cfg, data_)
			if ok and tonumber(value) then cooldown = tonumber(value) end
		end
		local src = ae.srcInstance
		local minion_skills = act.minion and act.minion.activeSkillList and {} or nil
		for i, own in ipairs(minion_skills and act.minion.activeSkillList or {}) do
			local oge = own.activeEffect.grantedEffect
			minion_skills[i] = { index = i, id = oge.id, name = oge.name, cooldown = _tc_minion_cooldown(own), cast_time = tonumber(oge.castTime), triggered = own.skillTypes[SkillType.Triggered] or nil }
		end
		local revives = mods and mods:Flag(cfg, "RevivingMinion")
		return {
			group = gi, skill = k, name = _tc_skill_display_name(act), base_name = ge.name, id = ge.id, types = types, sets = sets,
			supports = supports, stat_set = tonumber(ae.statSet and ae.statSet.index) or 1, level = tonumber(ae.level),
			cast_time = tonumber(ge.castTime), cooldown = cooldown > 0 and cooldown or nil,
			stored_uses = cooldown > 0 and (_tc_num(data_.storedUses, 1) + (mods and mods:Sum("BASE", cfg, "AdditionalCooldownUses") or 0)) or nil,
			duration = tonumber(data_.duration), duration_mod = mods and calcLib.mod(mods, cfg, "Duration") or 1,
			triggered = (data_.triggered or (act.skillFlags or {}).triggered) and true or false,
			is_main = gi == main_idx and k == (grp.mainActiveSkill or 1),
			in_full_dps = grp.includeInFullDPS == true, source = grp.source, count = src and src.count or nil,
			stages = src and src.skillStageCount or nil, weapon_set = not build.skillsTab:IsSocketGroupInAllWeaponSets(grp) and build.skillsTab:GetSocketGroupWeaponSet(grp) or nil,
			minion = act.minion and act.minion.minionData and act.minion.minionData.name or nil,
			minion_skills = minion_skills, minion_skill = minion_skills and (tonumber(src and src.skillMinionSkill) or 1) or nil,
			revive_s = revives and (_tc_num(mods:Override(cfg, "BaseReviveTime") or (act.skillTypes[SkillType.CreatesCompanion] and data.misc.CompanionRevivalTimeBase or data.misc.MinionRevivalTimeBase))
				/ math.max(0.01, calcLib.mod(mods, cfg, "MinionRevivalSpeed"))) or nil,
			-- which charge it gives is only in its text
			charge_text = (act.skillTypes or ge.skillTypes or {})[SkillType.GeneratesCharges] and ge.description or nil,
		}
	end

	local facts = {}
	for gi, grp in ipairs(groups) do
		if grp.enabled ~= false then
			for k, act in ipairs(grp.displaySkillList or {}) do
				local f = fact(gi, grp, k, act)
				if f then table.insert(facts, f) end
			end
		end
	end

	local lines = {}
	local function keep(line)
		line = tostring(line or "")
		if (line:lower():find("gain") and (line:find("Power Charge") or line:find("Frenzy Charge") or line:find("Endurance Charge") or line:find("Flask Charges")))
			or line:lower():find("charges per second") or line:find("Infusion Remnants instead") or line:find("Totems only use Skills when") or line:find("No Charge requirement for placing Totems")
			or line:find("Charges on reaching maximum") or line:find("have two Companions") then table.insert(lines, line) end
	end
	-- Only the lines of the chosen variant, with their rolled value: "(1-2) charges per Second" at 0.5 is 1.5.
	local function keepMod(item, mod)
		if not mod.line or mod.disabled or not item:CheckModLineVariant(mod) then return end
		keep(mod.range and mod.line:find("%(") and itemLib.applyRange(mod.line, mod.range, mod.valueScalar) or mod.line)
	end
	for _, node in pairs(build.spec.allocNodes or {}) do
		for _, line in ipairs(node.sd or {}) do keep(line) end
	end
	for _, item in pairs((env.player or {}).itemList or {}) do
		for _, list in ipairs({ item.enchantModLines or {}, item.runeModLines or {}, item.implicitModLines or {}, item.explicitModLines or {} }) do
			for _, mod in ipairs(list) do keepMod(item, mod) end
		end
	end
	-- Flasks are not in itemList. Only a Mana Flask pays for flask skills.
	for _, slot in ipairs({ "Flask 1", "Flask 2" }) do
		local used = build.itemsTab and build.itemsTab.slots and build.itemsTab.slots[slot]
		local item = used and build.itemsTab.items[used.selItemId or 0]
		if item and tostring(item.baseName or ""):find("Mana") then
			for _, list in ipairs({ item.implicitModLines or {}, item.explicitModLines or {} }) do
				for _, mod in ipairs(list) do keepMod(item, mod) end
			end
		end
	end
	table.sort(lines)

	local enemyDB = env.enemyDB
	local enemy, conditions = {}, {}
	for _, name in ipairs({ "Shocked", "Ignited", "Chilled", "Frozen", "Poisoned", "Bleeding", "Cursed", "Marked", "Stunned", "HeavyStunned", "ArmourFullyBroken",
		"HasFireExposure", "HasColdExposure", "HasLightningExposure", "Intimidated", "Withered", "Immobilised", "Pinned" }) do
		if enemyDB and enemyDB:Flag(nil, "Condition:" .. name) then table.insert(conditions, name) end
	end
	enemy.boss = build.configTab.input.enemyIsBoss
	enemy.conditions = conditions
	enemy.level = env.enemyLevel
	enemy.withered_stacks = enemyDB and enemyDB:Sum("BASE", nil, "Multiplier:WitheredStack") or 0
	enemy.taken_inc = enemyDB and enemyDB:Sum("INC", nil, "DamageTaken") or 0
	enemy.shock = _tc_num((build.calcsTab.mainOutput or {}).CurrentShock)
	local pout = build.calcsTab.mainOutput or {}
	enemy.ailment_threshold = _tc_num(pout.EnemyAilmentThreshold, _tc_num((data.monsterAilmentThresholdTable or {})[env.enemyLevel]))
	local charges = {
		power = _tc_num(pout.PowerCharges), power_max = _tc_num(pout.PowerChargesMax), frenzy = _tc_num(pout.FrenzyCharges), frenzy_max = _tc_num(pout.FrenzyChargesMax),
		endurance = _tc_num(pout.EnduranceCharges), endurance_max = _tc_num(pout.EnduranceChargesMax), rage = _tc_num(pout.Rage), rage_max = _tc_num(pout.MaximumRage),
	}

	-- A skill of the other weapon set makes PoB2 show that set, and a main skill allowed in both would then stay in it.
	local item_set = build.itemsTab and build.itemsTab.activeItemSet or {}
	local saved = { main = build.mainSocketGroup, groups = {}, gems = {}, weapon_set = item_set.weaponSet, minion = {} }
	for i, grp in ipairs(groups) do
		saved.groups[i] = grp.mainActiveSkill or false
		for _, gem in ipairs(grp.gemList or {}) do
			saved.minion[gem] = { gem.skillMinionSkill, gem.skillMinionSkillCalcs }
			-- Measure on copies and put the very same tables back: nil stays nil (an empty table is saved as statSetIndex="nil"),
			-- and a copied table would be written out in another order.
			table.insert(saved.gems, { gem = gem, statSet = gem.statSet, statSetCalcs = gem.statSetCalcs,
				stages = gem.skillStageCount or false, stagesCalcs = gem.skillStageCountCalcs or false })
		end
	end
	local targets = {}
	local main_grp = groups[main_idx]
	if args.measure == "main" and main_grp then
		local k = main_grp.mainActiveSkill or 1
		local act = main_grp.displaySkillList and main_grp.displaySkillList[k]
		local ge = act and act.activeEffect and act.activeEffect.grantedEffect
		for ss = 1, math.max(1, #((ge and ge.statSets) or {})) do table.insert(targets, { main_idx, k, ss }) end
	elseif type(args.measure) == "table" then
		targets = args.measure
	end
	local rows = {}
	local function put_config_back()
		if not saved.config then return end
		for name, old in pairs(saved.config) do build.configTab.input[name] = old[1] end
		saved.config = nil
		build.configTab:BuildModList()
	end
	local function measure()
		for _, s in ipairs(saved.gems) do
			s.gem.statSet = s.statSet and copyTable(s.statSet, true)
			s.gem.statSetCalcs = s.statSetCalcs and copyTable(s.statSetCalcs, true)
		end
		for _, t in ipairs(targets) do
			local grp = groups[t[1]]
			local act = grp and grp.displaySkillList and grp.displaySkillList[t[2]]
			local ge = act and act.activeEffect and act.activeEffect.grantedEffect
			local src = act and act.activeEffect and act.activeEffect.srcInstance
			if ge then
				build.mainSocketGroup = t[1]
				item_set.weaponSet = saved.weapon_set
				grp.mainActiveSkill = t[2]
				if src and t[3] then
					src.statSet = src.statSet or {}
					src.statSetCalcs = src.statSetCalcs or {}
					src.statSet[ge.id] = t[3]
					src.statSetCalcs[ge.id] = t[3]
				end
				if src and t[4] then
					src.skillStageCount = t[4]
					src.skillStageCountCalcs = t[4]
				end
				local other = type(t[5]) == "table" and t[5] or {}
				if src and other.minion_skill then
					src.skillMinionSkill, src.skillMinionSkillCalcs = other.minion_skill, other.minion_skill
				elseif next(other) then
					saved.config = {}
					for name, value in pairs(other) do
						saved.config[name] = { build.configTab.input[name] }
						build.configTab.input[name] = value
					end
					build.configTab:BuildModList()
				end
				_tc_flush()
				local out = build.calcsTab.mainOutput or {}
				local menv = build.calcsTab.mainEnv
				local skill = menv and menv.player.mainSkill
				local got = tonumber(skill and skill.activeEffect.statSet and skill.activeEffect.statSet.index) or 1
				local later = _tc_sustained_output()
				local rated = _tc_trigger_estimate(later)
				local env_ = build.calcsTab.mainEnv
				local dodge = skill and tostring(skill.infoMessage or ""):find("Cast on Dodge") and _tc_num(calcLib.val(env_.modDB, "DodgeRollTime", { skillCond = { DodgeRolledRecently = true } }))
					/ math.sqrt(math.max(0.01, calcLib.mod(env_.modDB, { skillCond = { DodgeRolledRecently = true } }, "DodgeRollSpeed") * _tc_num(out.MovementSpeedMod, 1))) / _tc_num(out.ActionSpeedMod, 1) or nil
				put_config_back()
				if src then src.skillMinionSkill, src.skillMinionSkillCalcs = saved.minion[src] and saved.minion[src][1], saved.minion[src] and saved.minion[src][2] end
				table.insert(rows, {
					changed = t[5] or nil, roll_time = dodge, trigger_estimated = rated and true or nil, trigger_by = rated and rated.by or nil, trigger_assumes = rated and rated.assumption or nil, trigger_needs_kills = rated and rated.needs_kills or nil,
					life = _tc_num(out.LifeUnreserved, _tc_num(out.Life)), life_regen = _tc_num(out.LifeRegenRecovery), life_spent = _tc_num(out.LifeCost) * _tc_num(out.Speed) + _tc_cost_per_s(out, "Life"), minion_speed = out.Minion and _tc_num(out.Minion.Speed) or nil,
					group = t[1], skill = t[2], stat_set = t[3] or got, name = skill and _tc_skill_display_name(skill) or "", id = ge.id,
					matches = skill ~= nil and skill.activeEffect.grantedEffect.id == ge.id and (not t[3] or got == t[3]),
					combined_dps = _tc_combined_dps(later), total_dps = _tc_num(later.TotalDPS), average_damage = _tc_num(later.AverageDamage),
					average_hit = _tc_hand_stat(later, "AverageHit"), speed = _tc_num(out.Speed), hit_speed = _tc_num(out.HitSpeed or out.Speed),
					cast_rate = _tc_num(out.CastRate or (out.MainHand and out.MainHand.CastRate) or out.Speed),
					cooldown = _tc_num(out.Cooldown) > 0 and _tc_num(out.Cooldown) or nil, stored_uses = tonumber(out.StoredUses),
					duration = _tc_num(out.Duration) > 0 and _tc_num(out.Duration) or nil, reload = _tc_num(out.ReloadTime) > 0 and _tc_num(out.ReloadTime) or nil,
					trap_cooldown = _tc_num(out.TcTrapCooldown) > 0 and _tc_num(out.TcTrapCooldown) or nil, trap_uses = out.TcTrapUses,
					projectiles = tonumber(out.ProjectileCount or (out.MainHand and out.MainHand.ProjectileCount)), time_hitting = _tc_time_hitting(out, skill),
					dot_dps = _tc_num(later.TotalDotDPS or later.TotalDot), skill_dot = _tc_num(later.TotalDot), minion_dps = out.Minion and _tc_num(out.Minion.CombinedDPS) or nil,
					poison_dps = _tc_num(later.TotalPoisonDPS or later.PoisonDPS), poison_duration = tonumber(out.PoisonDuration), poison_chance = _tc_num(out.PoisonChance), poison_limit = tonumber(out.PoisonStacksMax),
					poison_one = _tc_num(out.PoisonStacks) > 0 and _tc_num(later.PoisonDPS) or nil, poison_stacks = tonumber(out.PoisonStacks),
					bleed_dps = _tc_num(later.TotalBleedDPS or later.BleedDPS), bleed_duration = tonumber(out.BleedDuration),
					ignite_dps = _tc_num(later.TotalIgniteDPS or later.IgniteDPS), ignite_duration = tonumber(out.IgniteDuration),
					shock_chance = _tc_hand_stat(out, "ShockChanceOnHit") * (1 - _tc_num(out.CritChance) / 100) + _tc_hand_stat(out, "ShockChanceOnCrit") * _tc_num(out.CritChance) / 100, freeze_buildup = _tc_num(out.FreezeBuildupAvg), stun_buildup = _tc_num(out.HeavyStunBuildupAvg),
					stages = t[4], shock_now = _tc_num(out.CurrentShock), shock_max = tonumber(out.MaximumShock), shock_mod = tonumber(out.ShockEffectMod),
					hit_chance = _tc_num(out.HitChance), crit_chance = _tc_num(out.CritChance), perfect_timing = tonumber(out.PerfectTiming),
					trigger_rate = rated and rated.rate or tonumber(out.SkillTriggerRate), trigger_source = tonumber(out.SkillTriggerRate) and skill and tostring(skill.infoMessage or ""):match("'s Trigger: (.+)$") or nil, totem_limit = tonumber(out.ActiveTotemLimit), shows_average = _tc_shows_average(),
					mana_cost = _tc_num(out.ManaCost), radius_m = _tc_num(out.AreaOfEffectRadiusMetres), action_speed = _tc_num(out.ActionSpeedMod, 1),
					phys_share = (function()
						local h = later.MainHand or later
						local total = 0
						for _, kind in ipairs({ "Physical", "Lightning", "Cold", "Fire", "Chaos" }) do total = total + _tc_num(h[kind .. "HitAverage"]) end
						return total > 0 and _tc_num(h.PhysicalHitAverage) / total or 0
					end)(),
				})
			end
		end
	end
	local ok, err = true, nil
	if #targets > 0 then
		ok, err = pcall(measure)
		build.mainSocketGroup = saved.main
		item_set.weaponSet = saved.weapon_set
		for i, grp in ipairs(groups) do grp.mainActiveSkill = saved.groups[i] or nil end
		put_config_back()
		for _, s in ipairs(saved.gems) do
			s.gem.skillMinionSkill, s.gem.skillMinionSkillCalcs = saved.minion[s.gem][1], saved.minion[s.gem][2]
			s.gem.statSet = s.statSet
			s.gem.statSetCalcs = s.statSetCalcs
			s.gem.skillStageCount = s.stages or nil
			s.gem.skillStageCountCalcs = s.stagesCalcs or nil
		end
		_tc_flush()
	end
	if not ok then return _tc_err("Measuring the skills failed: " .. tostring(err)) end
	return _tc_ok({ facts = facts, rows = rows, lines = lines, enemy = enemy, charges = charges, level = build.characterLevel, main_group = main_idx,
		dual_wield = env.player and env.player.modDB and env.player.modDB.conditions and env.player.modDB.conditions.DualWielding == true or false })
end

-- Supports with a damage stat PoB2 ignores, so a ranking by measured damage undervalues them.
function tc_unmapped_support_stats()
	local found = {}
	for _, gem in pairs(build.data.gems or {}) do
		local ge = gem.grantedEffect
		for sidx, set in ipairs((ge and ge.support and ge.statSets) or {}) do
			local inst = { level = 1, quality = 0, qualityId = "Default", statSet = { index = sidx }, gemData = gem, count = 1, enabled = true }
			local ok, stats = pcall(calcLib.buildSkillInstanceStats, inst, ge, set)
			local ok_desc, lines, by_line = false, nil, nil
			if ok and type(stats) == "table" then
				ok_desc, lines, by_line = pcall(build.data.describeStats, stats, set.statDescriptionScope or "gem_stat_descriptions")
			end
			for _, line in ipairs((ok_desc and type(lines) == "table" and lines) or {}) do
				local stat = by_line and by_line[line]
				if stat and not (rawget(set.statMap or {}, stat) or build.data.skillStatMap[stat]) then
					table.insert(found, { name = gem.name, line = line })
				end
			end
		end
	end
	return _tc_ok({ lines = found })
end

function tc_set_custom_mods(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local group_title = tostring(args.group_title or "poe2-tc: Custom Mods")
	if group_title == "" then group_title = "poe2-tc: Custom Mods" end
	local mode = tostring(args.mode or "replace"):lower()
	local enabled = (args.enabled == nil) and true or (args.enabled == true)
	if mode ~= "replace" and mode ~= "append" and mode ~= "clear" then
		return _tc_err("Unknown custom mod mode '" .. mode .. "'. Use replace, append or clear.")
	end

	local lines = {}
	if type(args.mods) == "table" then
		for _, m in ipairs(args.mods) do
			local t = tostring(m or ""):gsub("^%s+", ""):gsub("%s+$", "")
			if t ~= "" then
				table.insert(lines, t)
			end
		end
	elseif type(args.mods) == "string" then
		for raw_line in args.mods:gmatch("([^\r\n]+)") do
			local t = raw_line:gsub("^%s+", ""):gsub("%s+$", "")
			if t ~= "" then
				table.insert(lines, t)
			end
		end
	end

	local cfgTab = build.configTab
	local activeId = cfgTab.activeConfigSetId or 1
	if not cfgTab.configSets[activeId] then
		cfgTab:CreateConfigSet(activeId, "Default")
	end
	local cfgSet = cfgTab.configSets[activeId]
	if not cfgSet.customModsList then
		cfgSet.customModsList = {}
	end

	local target_block = nil
	local cleared_groups = {}
	if mode == "clear" then
		local kept = {}
		for _, blk in ipairs(cfgSet.customModsList) do
			local title = tostring(blk.title or "")
			local matches = title == group_title
			if group_title == "*" then
				matches = title:match("^poe2%-tc:") ~= nil
			end
			if matches then
				table.insert(cleared_groups, title)
			else
				table.insert(kept, blk)
			end
		end
		cfgSet.customModsList = kept
		if #cfgSet.customModsList == 0 then
			table.insert(cfgSet.customModsList, { title = "Default", enabled = true, text = "" })
		end
	else
		for _, blk in ipairs(cfgSet.customModsList) do
			if tostring(blk.title or "") == group_title then
				target_block = blk
				break
			end
		end
		local new_text = table.concat(lines, "\n")
		if not target_block then
			target_block = { title = group_title, enabled = enabled, text = new_text }
			table.insert(cfgSet.customModsList, target_block)
		else
			target_block.enabled = enabled
			if mode == "append" and target_block.text and target_block.text ~= "" and new_text ~= "" then
				target_block.text = target_block.text .. "\n" .. new_text
			else
				target_block.text = new_text
			end
		end
	end

	if cfgTab.UpdateCustomModsControls then
		pcall(cfgTab.UpdateCustomModsControls, cfgTab)
	end
	cfgTab:BuildModList()
	build.buildFlag = true
	_tc_flush()

	local active_text = target_block and target_block.text or ""
	local parsed_lines, unparsed_lines = _tc_validate_mod_lines(active_text)
	local blocks_out = {}
	local active_groups = {}
	for _, blk in ipairs(cfgSet.customModsList) do
		if blk.enabled ~= false and tostring(blk.text or ""):match("%S") then
			table.insert(active_groups, tostring(blk.title or "Default"))
		end
		local p_l, u_l = _tc_validate_mod_lines(blk.text or "")
		table.insert(blocks_out, {
			title = blk.title or "Default",
			enabled = blk.enabled ~= false,
			text = blk.text or "",
			parsed_lines = p_l,
			unparsed_lines = u_l,
		})
	end

	local message
	if mode == "clear" then
		if #cleared_groups > 0 then
			message = "Cleared: " .. table.concat(cleared_groups, ", ") .. "."
		elseif group_title == "*" then
			message = "Nothing was cleared: no group title starts with 'poe2-tc:'."
		else
			message = "Nothing was cleared: no group is titled '" .. group_title .. "'."
		end
	else
		message = "Only '" .. group_title .. "' was changed."
	end
	if #active_groups > 0 then
		message = message .. " Still active: " .. table.concat(active_groups, ", ") .. "."
	else
		message = message .. " No custom modifiers are active."
	end

	return _tc_ok({
		scope = (mode == "clear" and group_title == "*") and "all_poe2_tc_groups" or "single_group",
		cleared_groups = cleared_groups,
		active_groups = active_groups,
		message = message,
		group_title = group_title,
		mode = mode,
		enabled = enabled,
		parsed_lines = parsed_lines,
		unparsed_lines = unparsed_lines,
		blocks = blocks_out,
		stats = _tc_collect_stats_table(),
	})
end

-- A support or skill gem as a new gem in a link.
local function _tc_plain_gem(spec)
	local tbl = type(spec) == "table" and spec or { name = tostring(spec) }
	local gem_data, err = _tc_resolve_gem(tbl.name or tbl.gem_id or "", tbl.gem_id, tbl.variant_id)
	if not gem_data then return nil, err end
	return {
		gemId = gem_data.id,
		nameSpec = gem_data.name,
		level = tonumber(tbl.level) or gem_data.naturalMaxLevel or 1,
		quality = tonumber(tbl.quality) or 0,
		enabled = tbl.enabled ~= false,
		count = tonumber(tbl.count) or 1,
		enableGlobal1 = true,
		enableGlobal2 = true,
		corrupted = false,
		corruptLevel = 0,
	}, nil, gem_data
end

-- Measure supports in one link, one at a time. Only the main skill is calculated for each (_tc_run); with full = false the
-- groups ticked for Full DPS are left out too, which is most of the time on a build with many minions.
function tc_eval_support_candidates(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local idx = tonumber(args.group_index) or build.mainSocketGroup or 1
	local grp = build.skillsTab.socketGroupList[idx]
	if not grp then
		return _tc_err("Skill group not found at index " .. tostring(idx))
	end
	local with_full = args.full ~= false

	local orig_gems = {}
	for i, g in ipairs(grp.gemList) do
		orig_gems[i] = g
	end
	local orig_main_group = build.mainSocketGroup
	build.mainSocketGroup = idx
	_tc_flush()
	local active_skill = grp.mainActiveSkill
	local state = {}

	local function measure(sync)
		if sync then _tc_sync() end
		local whole, out, env = _tc_run(nil, state, with_full, true)
		return _tc_reading(env, function()
			if _tc_num(whole.LifeCost) > 0 or _tc_cost_per_s(whole, "Life") > 0 then
				-- What a life cost can be paid with is known only once the damage taken over time is.
				whole, out = _tc_run(nil, state, with_full)
			end
			local row = {
				combined = _tc_combined_dps(out),
				total = _tc_num(out.TotalDPS) * _tc_time_hitting(out),
				full = _tc_full_dps(out),
				bleed = _tc_num(out.BleedDPS), ignite = _tc_num(out.IgniteDPS), poison = _tc_num(out.PoisonDPS),
				mana = _tc_num(out.ManaCost), mana_ps = _tc_cost_per_s(out, "Mana"),
				life_cost = _tc_num(out.LifeCost) + _tc_cost_per_s(out, "Life"),
				spirit = _tc_num(out.SpiritUnreserved, _tc_num(out.Spirit)),
				supports = {},
				attributes = {
					Strength = { have = _tc_num(out.Str), need = _tc_num(out.ReqStr) },
					Dexterity = { have = _tc_num(out.Dex), need = _tc_num(out.ReqDex) },
					Intelligence = { have = _tc_num(out.Int), need = _tc_num(out.ReqInt) },
				},
			}
			row.kept = row.combined * _tc_mana_share(whole)
			local skill = env.player.mainSkill
			for _, eff in ipairs(skill and skill.effectList or {}) do
				if eff.grantedEffect then row.supports[eff.grantedEffect.id] = true end
			end
			return row
		end)
	end
	-- PoB2 counts support gems (their attribute cost, "most supports are red") in its main mode only, from this field.
	local function counted(gem)
		local effect = gem.gemData and gem.gemData.grantedEffect
		if effect and effect.support then gem.supportEffect = { grantedEffect = effect, isSupporting = {} } end
	end
	-- A support that is a skill as well (Enduring Legacy) needs PoB2 to say which skills it supports.
	local function is_skill_too(gem_data)
		for _, effect in ipairs(gem_data.grantedEffectList or {}) do
			if not effect.support then return true end
		end
		return false
	end

	local base = measure()

	-- The attributes a candidate leaves the character further short of than it already is. Every socketed support counts.
	local function falls_short(row)
		local needs = {}
		for attr, now in pairs(row.attributes) do
			local before = base.attributes[attr]
			if now.need - now.have > math.max(0, before.need - before.have) then needs[attr] = now end
		end
		return next(needs) and needs or nil
	end

	-- What the link loses without each of its supports (delta of removing it; negative = it helps).
	local removals = {}
	if args.measure_removals then
		for i, g in ipairs(orig_gems) do
			local ge = g.grantedEffect or (g.gemData and g.gemData.grantedEffect)
			if ge and ge.support then -- a disabled support still fills a socket
				local rest = {}
				for j, other in ipairs(orig_gems) do
					if j ~= i then
						table.insert(rest, other)
					end
				end
				grp.gemList = rest
				build.skillsTab:ProcessSocketGroup(grp)
				local sync = g.gemData and is_skill_too(g.gemData)
				local row = measure(sync)
				table.insert(removals, {
					gem_index = i,
					name = g.nameSpec or ge.name or "",
					delta_combined_dps = row.combined - base.combined,
					delta_total_dps = row.total - base.total,
					delta_full_dps = with_full and row.full - base.full or nil,
					delta_bleed_dps = row.bleed - base.bleed,
					delta_ignite_dps = row.ignite - base.ignite,
					delta_poison_dps = row.poison - base.poison,
					delta_mana_cost = row.mana + row.mana_ps - base.mana - base.mana_ps,
				})
				grp.gemList = { unpack(orig_gems) }
				grp.mainActiveSkill = active_skill
				if sync then
					build.skillsTab:ProcessSocketGroup(grp)
					_tc_sync()
				end
			end
		end
		build.skillsTab:ProcessSocketGroup(grp)
	end

	-- Candidates take the place of this gem when the link is full; otherwise they are added at the end.
	local replace_index = tonumber(args.replace_index)
	if replace_index and not orig_gems[replace_index] then
		replace_index = nil
	end
	local test_index = replace_index or (#orig_gems + 1)

	local results = {}
	for _, cand_name in ipairs(args.candidates or {}) do
		local test_gem, _, gem_data = _tc_plain_gem(cand_name)
		if test_gem then
			grp.gemList[test_index] = test_gem
			build.skillsTab:ProcessSocketGroup(grp)
			counted(test_gem)
			local sync = is_skill_too(gem_data)
			local row = measure(sync)
			table.insert(results, {
				name = gem_data.name,
				gem_id = gem_data.id,
				applied = row.supports[gem_data.grantedEffectId] == true,
				err = test_gem.errMsg,
				combined_dps = row.combined,
				delta_combined_dps = row.combined - base.combined,
				pct_combined_dps = (base.combined > 0) and ((row.combined - base.combined) / base.combined * 100.0) or 0,
				total_dps = row.total,
				delta_total_dps = row.total - base.total,
				full_dps = with_full and row.full or nil,
				delta_full_dps = with_full and row.full - base.full or nil,
				delta_bleed_dps = row.bleed - base.bleed,
				delta_ignite_dps = row.ignite - base.ignite,
				delta_poison_dps = row.poison - base.poison,
				mana_cost = row.mana,
				mana_cost_per_s = row.mana_ps,
				kept_up_dps = row.kept,
				delta_mana_cost = row.mana + row.mana_ps - base.mana - base.mana_ps,
				delta_life_cost = row.life_cost - base.life_cost,
				delta_spirit_reserved = base.spirit - row.spirit,
				needs = falls_short(row),
			})
			grp.gemList[test_index] = replace_index and orig_gems[replace_index] or nil
			grp.mainActiveSkill = active_skill
			if sync then
				build.skillsTab:ProcessSocketGroup(grp)
				_tc_sync()
			end
		end
	end

	grp.gemList = orig_gems
	build.skillsTab:ProcessSocketGroup(grp)
	build.mainSocketGroup = orig_main_group
	_tc_flush()

	return _tc_ok({
		baseline = {
			combined_dps = base.combined,
			total_dps = base.total,
			full_dps = with_full and base.full or nil,
			mana_cost = base.mana + base.mana_ps,
			kept_up_dps = base.kept,
			mana_cost_per_use = base.mana,
			mana_cost_per_s = base.mana_ps,
		},
		removals = removals,
		results = results,
	})
end

function tc_eval_passive_candidates(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local spec = build.spec
	local saved_state = spec:CreateUndoState()
	-- PoB2 keeps the table it is given and wipes it on the next restore, which would lose ascendancy choices.
	local function restore()
		local state = copyTable(saved_state, true)
		state.hashOverrides = copyTable(saved_state.hashOverrides, true)
		spec:RestoreUndoState(state)
	end
	-- Each candidate is compared at the build's level, not at the level auto level gives the extra points.
	local held = _tc_hold_level()
	_tc_flush()

	local base_stats = _tc_collect_stats_table()
	local base_pts = base_stats.character.passive_points_used
	local base_asc_pts = base_stats.character.ascendancy_points_used
	local base_comb = base_stats.offense.combined_dps
	local base_full = base_stats.offense.full_dps
	local base_ehp = base_stats.defense.total_ehp
	local base_mhit = base_stats.defense.phys_max_hit
	local base_life = base_stats.defense.life
	local base_es = base_stats.defense.energy_shield
	local base_spirit = base_stats.defense.spirit

	local results = {}
	for _, id in ipairs(args.candidate_ids or {}) do
		local nid = tonumber(id)
		local node = nid and spec.nodes[nid]
		if node and not node.alloc then
			spec:AllocNode(node)
			if node.alloc then
				_tc_flush()
				local st = _tc_collect_stats_table()
				local pts_used = (st.character.passive_points_used - base_pts) + (st.character.ascendancy_points_used - base_asc_pts)
				if pts_used > 0 then
					local d_dps = st.offense.combined_dps - base_comb
					local d_kept = _tc_num(st.offense.kept_up_dps) - _tc_num(base_stats.offense.kept_up_dps)
					local d_full = st.offense.full_dps - base_full
					local d_ehp = st.defense.total_ehp - base_ehp
					local d_mhit = st.defense.phys_max_hit - base_mhit
					table.insert(results, {
						node_id = nid,
						name = node.dn or node.name or "",
						node_type = node.type or "",
						ascendancy = node.ascendancyName or "",
						points_cost = pts_used,
						delta_combined_dps = d_dps,
						delta_kept_up_dps = d_kept,
						kept_up_per_point = d_kept / pts_used,
						dps_per_point = d_dps / pts_used,
						pct_dps = (base_comb > 0) and (d_dps / base_comb * 100.0) or 0,
						delta_full_dps = d_full,
						delta_ehp = d_ehp,
						ehp_per_point = d_ehp / pts_used,
						delta_phys_max_hit = d_mhit,
						delta_life = st.defense.life - base_life,
						delta_es = st.defense.energy_shield - base_es,
						delta_spirit = st.defense.spirit - base_spirit,
					})
				end
			end
			restore()
		end
	end

	restore()
	spec:BuildAllDependsAndPaths()
	build.characterLevelAutoMode = held.auto
	_tc_flush()

	return _tc_ok({
		baseline = {
			combined_dps = base_comb,
			kept_up_dps = base_stats.offense.kept_up_dps,
			total_ehp = base_ehp,
			phys_max_hit = base_mhit,
			passive_points_used = base_pts,
		},
		results = results,
	})
end

function tc_eval_unique_candidates(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local slot_name = args.slot_name or ""
	local slot = build.itemsTab.slots and build.itemsTab.slots[slot_name]
	if not slot then
		return _tc_err("Unknown equipment slot: " .. tostring(slot_name))
	end

	local orig_item_id = slot.selItemId or 0
	_tc_flush()
	local base_st = _tc_collect_stats_table()
	local base_comb = base_st.offense.combined_dps
	local base_ehp = base_st.defense.total_ehp
	local base_mhit = base_st.defense.phys_max_hit
	local base_spirit = base_st.defense.spirit
	local base_life = base_st.defense.life
	local base_es = base_st.defense.energy_shield

	local results = {}
	for _, cand in ipairs(args.candidates or {}) do
		local item = new("Item"):Item(cand.raw_text, "UNIQUE", true)
		if item and item.base and build.itemsTab:IsItemValidForSlot(item, slot_name) then
			item:BuildModList()
			build.itemsTab:AddItem(item, true)
			slot:SetSelItemId(item.id)
			if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[slot_name] then
				build.itemsTab.activeItemSet[slot_name].selItemId = item.id
			end
			build.itemsTab:PopulateSlots()
			_tc_flush()

			local st = _tc_collect_stats_table()
			table.insert(results, {
				name = item.name or cand.name or "",
				base_name = item.baseName or "",
				combined_dps = st.offense.combined_dps,
				delta_combined_dps = st.offense.combined_dps - base_comb,
				delta_kept_up_dps = _tc_num(st.offense.kept_up_dps) - _tc_num(base_st.offense.kept_up_dps),
				pct_combined_dps = (base_comb > 0) and ((st.offense.combined_dps - base_comb) / base_comb * 100.0) or 0,
				delta_ehp = st.defense.total_ehp - base_ehp,
				delta_phys_max_hit = st.defense.phys_max_hit - base_mhit,
				delta_spirit = st.defense.spirit - base_spirit,
				delta_life = st.defense.life - base_life,
				delta_es = st.defense.energy_shield - base_es,
				warnings = st.warnings,
			})

			build.itemsTab:DeleteItem(item, true)
		end
	end

	slot:SetSelItemId(orig_item_id)
	if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[slot_name] then
		build.itemsTab.activeItemSet[slot_name].selItemId = orig_item_id
	end
	build.itemsTab:PopulateSlots()
	_tc_flush()

	return _tc_ok({
		baseline = {
			combined_dps = base_comb,
			kept_up_dps = base_st.offense.kept_up_dps,
			total_ehp = base_ehp,
			phys_max_hit = base_mhit,
			warnings = base_st.warnings,
		},
		results = results,
	})
end

-- Measure what each rollable mod is worth on this build, per trade site stat, for every equipped item.
-- Each mod is measured at its middle roll on the equipped item itself, without the item's own roll of that mod.
-- PoB2's own weighted search uses an empty item, which hides how weapon rolls multiply each other.
local _tc_query_mods, _tc_trade_helpers

-- PoB2 0.28.1 renamed the bases of shields and quarterstaves but still looks their modifiers up by the old names, so its table
-- lacks their life, resistances, damage and more. Its own code adds them once the names are right. Entries it has stay the same.
local function _tc_load_query_mods()
	local mods = LoadModule("Data/QueryMods")
	if not common.classes.TradeQueryGenerator then LoadModule("Classes/TradeQueryGenerator") end
	local generator = common.classes.TradeQueryGenerator
	local names, can_spawn
	for i = 1, 60 do
		local name, value = debug.getupvalue(generator.ProcessMod, i)
		if not name then break end
		if name == "tradeCategoryNames" then names = value end
		if name == "canModSpawnForItemCategory" then can_spawn = value end
	end
	if not names or not can_spawn then return mods end
	local mask = {}
	for label, bases in pairs({ Quarterstaff = { "Quarterstaff" }, Buckler = { "Buckler" }, Targe = { "Targe" }, CrestShield = { "Crest Shield" },
		TowerShield = { "Tower Shield" }, Shield = { "Buckler", "Targe", "Crest Shield", "Tower Shield" } }) do
		local found = {}
		for key in pairs(data.itemBaseLists) do
			for _, base in ipairs(bases) do
				if key == base or key:sub(1, #base + 1) == base .. ":" then table.insert(found, key) end
			end
		end
		if names[label] and #found > 0 then
			names[label] = found
			mask[label] = true
		end
	end
	local holder = setmetatable({ modData = mods }, { __index = generator })
	for _, list in ipairs({ "Item", "Desecrated", "Bloodmarked", "Corruption" }) do
		for _, mod in pairsSortByKey(data.itemMods[list] or {}) do
			for label in pairs(mask) do
				if can_spawn(mod, label) then
					generator.ProcessMod(holder, mod, mask)
					break
				end
			end
		end
	end
	return mods
end

-- Damage and effective HP of one calculator result, as the rankings use them.
-- With `hit_matters`, toughness also counts the biggest physical hit survived: evasion raises effective HP but not that.
-- Returns the damage, the toughness, and what the damage is made of: the other ticked groups, the main skill's own part.
-- `whole` is the same build's output with every passive, when `out` leaves out the ones that only raise the first hit.
local function _tc_rank_metric(hit_matters, drafting)
	return function(out, whole)
		whole = whole or out
		local main_group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		-- Damage a skill cannot pay for is not dealt: mana regeneration and leech count when the main skill runs dry.
		-- Only the main skill's own share is scaled; `out` holds its costs, not those of the other ticked groups.
		local main = _tc_combined_dps(out)
		local share = _tc_mana_share(whole, drafting)
		local own, others = main * share, 0
		local full = _tc_full_dps(out)
		if full > 0 and not _tc_shows_average() then
			-- Full DPS covers the ticked groups, so the main skill is added only when it is not one of them. There it is
			-- counted as many times as its count says, and each copy is scaled. Minions are already counted together.
			if main_group and main_group.includeInFullDPS then
				local minions = out.Minion and _tc_num(out.CombinedDPS) <= 0
				local counted = minions and main or main * _tc_minion_count()
				own, others = counted * share, math.max(full - counted, 0)
			else
				-- A trigger and the ticked skill that sets it off run dry together, so there the share holds for both.
				others = _tc_trigger_source() and full * share or full
			end
		end
		local ehp = _tc_num(whole.TotalEHP)
		if hit_matters and ehp < math.huge then ehp = math.sqrt(ehp * math.min(_tc_num(whole.PhysicalMaximumHitTaken), 1e9)) end
		return own + others, ehp, others, own
	end
end

-- Everything a change can touch, so that it can be put back exactly. Tables PoB2 holds on to are refilled, not replaced.
local function _tc_remember()
	local st, tab, spec = build.skillsTab, build.itemsTab, build.spec
	local config = build.configTab
	local removed = st.skillSets[st.activeSkillSetId].removedSocketGroupList
	local function granted_passives()
		local ids = {}
		for id, node in pairs(spec.allocNodes) do
			if node.isGrantedPassive and node.isFreeAllocate then ids[#ids + 1] = id end
		end
		table.sort(ids)
		return table.concat(ids, ",")
	end
	local groups, slots, jewels = {}, {}, copyTable(spec.jewels, true)
	for i, group in ipairs(st.socketGroupList) do
		local gems = {}
		for n, gem in ipairs(group.gemList) do gems[n] = { gem = gem, fields = copyTable(gem, true) } end
		groups[i] = { group = group, fields = copyTable(group, true), list = group.gemList, gems = gems }
	end
	for name, slot in pairs(tab.slots) do
		slots[name] = { id = slot.selItemId, set = not slot.nodeId and tab.activeItemSet[name] and tab.activeItemSet[name].selItemId }
	end
	local main, calcs_group, display = build.mainSocketGroup, build.calcsTab.input.skill_number, st.displayGroup
	local cached = copyTable(removed, true)
	local beasts, spectres = #(build.beastList or {}), #(build.spectreList or {})
	local weapon_set, flags = tab.activeItemSet.weaponSet, tab.lastWeaponFlagState
	local input, placeholder = copyTable(config.input, true), copyTable(config.placeholder, true)
	local passives = granted_passives()

	local function refill(target, source)
		for k in pairs(target) do
			if source[k] == nil then target[k] = nil end
		end
		for k, v in pairs(source) do target[k] = v end
	end
	return function(change_state)
		local list = st.socketGroupList
		for i = #list, 1, -1 do list[i] = nil end
		for i, saved in ipairs(groups) do
			refill(saved.group, saved.fields)
			for n = #saved.list, 1, -1 do saved.list[n] = nil end
			for n, entry in ipairs(saved.gems) do
				refill(entry.gem, entry.fields)
				saved.list[n] = entry.gem
			end
			list[i] = saved.group
		end
		refill(removed, cached)
		build.mainSocketGroup, build.calcsTab.input.skill_number, st.displayGroup = main, calcs_group, display
		for i = #(build.beastList or {}), beasts + 1, -1 do build.beastList[i] = nil end
		for i = #(build.spectreList or {}), spectres + 1, -1 do build.spectreList[i] = nil end
		for name, saved in pairs(slots) do
			tab.slots[name].selItemId = saved.id
			if saved.set then tab.activeItemSet[name].selItemId = saved.set end
		end
		refill(spec.jewels, jewels)
		for id in pairs(change_state.temporary or {}) do tab.items[id] = nil end
		tab.activeItemSet.weaponSet, tab.lastWeaponFlagState = weapon_set, flags
		if change_state.config then
			refill(config.input, input)
			refill(config.placeholder, placeholder)
			config:BuildModList()
		end
		if change_state.synced and granted_passives() ~= passives then _tc_sync() end
	end
end

-- Jewels that rebuild the passive tree itself (passives without a path, conquered passives, cluster sockets).
local function _tc_reshapes_tree(item)
	if not item then return false end
	if item.clusterJewel then return true end
	for key, value in pairs(item.jewelData or {}) do
		if value and (key == "conqueredBy" or tostring(key):find("ntuitiveLeap") or tostring(key):find("mpossibleEscape")) then return true end
	end
	return false
end

-- The item a change puts in a slot: raw text, or the worn item with some of its lines, or its anoint, exchanged.
local function _tc_changed_item(change)
	if change.raw then
		local item = new("Item"):Item(change.raw)
		if not item or not item.base then error("Could not parse the item text for " .. tostring(change.slot), 0) end
		return item
	end
	local slot = build.itemsTab.slots[change.slot]
	local worn = slot and build.itemsTab.items[slot.selItemId or 0]
	if not worn then return nil end
	local test = new("Item"):Item(worn:BuildRaw())
	if change.keep then
		local kept = {}
		for _, n in ipairs(change.keep) do table.insert(kept, test.explicitModLines[n]) end
		for _, line in ipairs(change.add or {}) do table.insert(kept, { line = line, custom = true }) end
		test.explicitModLines = kept
	end
	if change.strip_anoint or change.anoint then
		for _, key in ipairs({ "enchantModLines", "implicitModLines", "explicitModLines" }) do
			local kept = {}
			for _, ml in ipairs(test[key] or {}) do
				if not (ml.line or ""):find("^Allocates ") then table.insert(kept, ml) end
			end
			test[key] = kept
		end
	end
	if change.anoint then table.insert(test.enchantModLines, { line = "Allocates " .. change.anoint, enchant = true }) end
	test:BuildAndParseRaw()
	return test
end

-- Put the items of a change in their slots. Returns the text of an item that was edited.
local function _tc_wear(change, state)
	local tab, spec, raw = build.itemsTab, build.spec, nil
	local list = change.items or {}
	if change.slot then list = { change, unpack(list) } end
	for _, entry in ipairs(list) do
		local slot = tab.slots[entry.slot]
		local named = change.items ~= nil or state.strict
		if not slot then
			if named then error("Unknown equipment slot: " .. tostring(entry.slot), 0) end
		else
			local worn = tab.items[slot.selItemId or 0]
			local item = nil
			if not entry.empty then
				item = _tc_changed_item(entry)
				if not item and named and not entry.nodes then error(tostring(entry.slot) .. " is empty, so there is no item to edit", 0) end
				if item and not entry.raw then raw = item:BuildRaw() end
			end
			if item or entry.empty then
				if _tc_reshapes_tree(item) or (slot.nodeId and _tc_reshapes_tree(worn)) then
					error("The jewel in " .. entry.slot .. " changes the passive tree itself, so it cannot be measured without equipping it. Equip it on a clone.", 0)
				end
				local id = 0
				if item then
					item.id = nil
					id = 1
					while tab.items[id] do id = id + 1 end
					item.id = id
					tab.items[id] = item
					state.temporary[id] = true
					item:BuildModList()
				end
				slot.selItemId = id
				if slot.nodeId then spec.jewels[slot.nodeId] = id
				elseif tab.activeItemSet[entry.slot] then tab.activeItemSet[entry.slot].selItemId = id end
				state.items = state.items or {}
				if item then state.items[entry.slot] = id end
			end
		end
	end
	return raw
end

local TC_ATTRIBUTES = { str = 1, strength = 1, dex = 2, dexterity = 2, int = 3, intelligence = 3 }

-- The passives of a change as PoB2's calculator takes them. Attribute passives get the attribute asked for, or Strength,
-- which is what allocating one gives.
local function _tc_passive_override(change, state)
	local spec, override = build.spec, {}
	local add, remove = {}, {}
	local function attribute_node(node, wanted)
		local index = TC_ATTRIBUTES[tostring(wanted or "str"):lower()]
		if not index then error("'" .. tostring(wanted) .. "' is not str, dex or int", 0) end
		local source = copyTableSafe(spec.tree.nodes[node.id], true, true)
		spec:ReplaceNode(source, source.options[index])
		spec.tree:ProcessStats(source)
		local copy = copyTableSafe(node, true, true)
		spec:ReplaceNode(copy, source)
		return copy
	end
	local attributes = {}
	for id, wanted in pairs(change.attributes or {}) do attributes[tonumber(id) or id] = wanted end
	for _, id in ipairs(change.drop or {}) do
		local node = spec.allocNodes[tonumber(id)]
		if node then
			remove[node] = true
		elseif state.strict then
			error("Passive " .. tostring(id) .. " is not allocated, so it cannot be dropped", 0)
		end
	end
	for _, id in ipairs(change.nodes or {}) do
		local node = spec.nodes[tonumber(id)]
		if not node then
			if state.strict then error("There is no passive " .. tostring(id), 0) end
		elseif not (node.alloc and spec.allocNodes[node.id]) or remove[node] then
			if state.strict and node.isMultipleChoiceVariant and not spec.hashOverrides[node.id] then
				error(tostring(node.dn) .. " lets you choose an option. Allocate it on a clone, where the option can be set.", 0)
			end
			local given = node
			if node.isAttribute then given = attribute_node(node, attributes[node.id]) end
			attributes[node.id] = nil
			local set = tonumber(change.weapon_set) or 0
			if node.ascendancyName or node.type == "Keystone" or node.type == "Socket" or node.containJewelSocket then set = 0 end
			if (given.allocMode or 0) ~= set then
				if given == node then given = copyTableSafe(node, true, true) end
				given.allocMode = set
			end
			add[given] = true
			if node.isMultipleChoiceOption then -- only one option of a choice can be taken
				for _, parent in ipairs(node.linked) do
					for _, option in ipairs(parent.isMultipleChoice and parent.linked or {}) do
						if option ~= node and option.isMultipleChoiceOption and spec.allocNodes[option.id] then remove[option] = true end
					end
				end
			end
		end
	end
	for id, wanted in pairs(attributes) do
		local node = spec.allocNodes[id]
		if not node or not node.isAttribute then error("Passive " .. tostring(id) .. " is not an allocated Attribute passive", 0) end
		remove[node] = true
		local copy = attribute_node(node, wanted)
		add[copy] = true
	end
	if next(add) then override.addNodes = add end
	if next(remove) then override.removeNodes = remove end
	if next(add) or next(remove) then state.nodes = true end
	return override
end

-- The allocated passives that can be reached from the class or ascendancy start.
local function _tc_reached(override)
	local spec, taken = build.spec, {}
	local remove, add = override.removeNodes or {}, override.addNodes or {}
	for id, node in pairs(spec.allocNodes) do
		if not remove[node] then taken[id] = node.allocMode or 0 end
	end
	for node in pairs(add) do taken[node.id] = node.allocMode or 0 end
	local reached, queue = {}, {}
	for id in pairs(taken) do
		local node = spec.nodes[id]
		if node and (node.type == "ClassStart" or node.type == "AscendClassStart") then
			reached[id] = true
			queue[#queue + 1] = node
		end
	end
	local at = 1
	while queue[at] do
		local node = queue[at]
		at = at + 1
		local set = taken[node.id]
		for _, other in ipairs(node.linked or {}) do
			-- Passives of one weapon set carry only passives of the same set.
			if taken[other.id] and not reached[other.id] and (set == 0 or set == taken[other.id]) then
				local open = true
				for _, id in ipairs(other.unlockConstraint and other.unlockConstraint.nodes or {}) do open = open and taken[id] ~= nil end
				if open then -- some passives stay hidden until another one is taken
					reached[other.id] = true
					queue[#queue + 1] = other
				end
			end
		end
	end
	return reached, taken
end

-- Change the skill groups. Every index means the build as it was before the change (`refs`).
local function _tc_change_groups(list, refs, override, state)
	local sgl = build.skillsTab.socketGroupList
	local function place(group)
		for i, g in ipairs(sgl) do
			if g == group then return i end
		end
	end
	for n, change in ipairs(list) do
		local group, idx = refs[n], nil
		if change.index then
			idx = group and place(group)
			if not idx then error("There is no skill group " .. tostring(change.index) .. (group and " any more after this change" or ""), 0) end
		end
		local touched = group
		if change.remove then
			if not idx then error("Say which skill group to remove (index)", 0) end
			if idx == build.mainSocketGroup then
				local named = false
				for _, other in ipairs(list) do named = named or (other.main and other ~= change) end
				if not named then error("This removes the main skill. Mark another group with main = true.", 0) end
			end
			table.remove(sgl, idx)
			if idx < build.mainSocketGroup then build.mainSocketGroup = build.mainSocketGroup - 1 end
			touched = nil
		elseif change.gems then
			local args = copyTable(change, true)
			args.group_index, args.set_as_main = idx, change.main == true
			local put, err = _tc_put_group(args, true)
			if not put then error(err, 0) end
			touched = put.grp
			for m = n + 1, #list do
				if group and refs[m] == group then refs[m] = put.grp end
			end
		elseif not group then
			error("A new skill group needs its gems", 0)
		end
		if touched and not change.remove then
			if not change.gems then
				if change.enabled ~= nil then touched.enabled = change.enabled == true end
				if change.include_in_full_dps ~= nil then touched.includeInFullDPS = change.include_in_full_dps == true end
				if tonumber(change.main_active_skill) then touched.mainActiveSkill = tonumber(change.main_active_skill) end
				if tonumber(change.count) and touched.gemList[1] then
					touched.gemList[1].count = tonumber(change.count)
					if touched.groupCount then touched.groupCount = tonumber(change.count) end
				end
			end
			if change.without or change.add then
				local gone, kept = {}, {}
				for _, name in ipairs(change.without or {}) do gone[tostring(name):lower()] = true end
				for i, gem in ipairs(touched.gemList) do
					local name = tostring(gem.nameSpec or ""):lower()
					if i > 1 and gone[name] then gone[name] = nil else table.insert(kept, gem) end
				end
				if next(gone) then error("This link has no support called " .. tostring(next(gone)), 0) end
				for _, spec in ipairs(change.add or {}) do
					local gem, err = _tc_plain_gem(spec)
					if not gem then error(err, 0) end
					table.insert(kept, gem)
				end
				touched.gemList = kept
			end
			build.skillsTab:ProcessSocketGroup(touched)
			if change.main then build.mainSocketGroup = place(touched) end
			if change.gems and not change.index then
				_tc_sync(override)
				_tc_pick_totem_skill(touched)
			end
		end
	end
end

-- Config inputs of a change. Quest rewards are passives, which PoB2 has to rebuild the tree for.
local function _tc_change_config(config, state)
	for key in pairs(config) do
		local quest = TC_QUEST_BY_KEY[key]
		if quest and quest.node then error("Quest rewards (" .. tostring(key) .. ") are part of the passive tree. Set them on a clone.", 0) end
	end
	state.config = true
	_tc_set_inputs(config)
	build.configTab:BuildModList()
end

local TC_CHANGE_KEYS = {}
for _, key in ipairs({ "slot", "raw", "empty", "keep", "add", "strip_anoint", "anoint", "items", "nodes", "drop", "attributes", "weapon_set",
	"groups", "config" }) do TC_CHANGE_KEYS[key] = true end

-- The skills whose count is higher than the character can have at once: { [name] = how many too many }. A count multiplies the
-- damage, and nothing in PoB2 bounds it. Minions that reserve Spirit for each one pay for it there, others have a limit of
-- their own, and every other skill is one skill.
local function _tc_too_many(env)
	local over = {}
	for _, skill in ipairs(env.player.activeSkillList or {}) do
		local count = _tc_num((build.calcsTab.calcs.getActiveSkillCount(skill)), 1)
		if count > 1 then
			local most, types = 1, skill.skillTypes or {}
			local limit = skill.minion and skill.minion.minionData and skill.minion.minionData.limit
			if types[SkillType.MultipleReservation] and _tc_num(skill.skillData.SpiritReservedBase) > 0 then
				most = count
			elseif limit then
				local mods, cfg = skill.skillModList, skill.skillCfg
				most = math.max(1, math.floor(env.modDB:Override(nil, limit) or (calcLib.val(mods, limit, cfg) + calcLib.val(mods, "ActiveMinionLimit", cfg))))
			end
			local name = _tc_skill_display_name(skill)
			if count > most and name then over[name] = math.max(over[name] or 0, count - most) end
		end
	end
	return over
end

-- The row of one build: damage, defences, and what the damage helpers in Python read. Tables: see tc_measure_changes.
local function _tc_measure_row(override, state, args)
	local metric = _tc_rank_metric(args.hit_matters, args.drafting)
	local reported = args.drafting and _tc_rank_metric(args.hit_matters)
	local full = args.full ~= false
	local row, first
	local parts, total, raw_total, reported_total = {}, 0, 0, 0
	local wanted = args.parts and #args.parts > 0 and args.parts or { {} }
	for n, part in ipairs(wanted) do
		local stat_set, weight = part.stat_set or part[1], tonumber(part.weight or part[2]) or 1
		local group = build.skillsTab.socketGroupList[build.mainSocketGroup or 1]
		if part.active and group then group.mainActiveSkill = tonumber(part.active) end
		local env, cached = _tc_env(override, state)
		local active = env.player.mainSkill and env.player.mainSkill.activeEffect
		if stat_set and active and active.srcInstance then
			local index, err = _tc_resolve_stat_set_index(active.grantedEffect, stat_set)
			if not index then error(err, 0) end
			if not active.statSet or active.statSet.index ~= index then
				active.srcInstance.statSet = { [active.grantedEffect.id] = index }
				env, cached = _tc_env(override, state)
				active = env.player.mainSkill.activeEffect
			end
		end
		local whole, out
		whole, out, env = _tc_run(override, state, full and n == 1, n > 1 or args.damage_only, env, cached)
		if n == 1 and args.damage_only and (_tc_num(whole.LifeCost) > 0 or _tc_cost_per_s(whole, "Life") > 0) then
			-- What a life cost can be paid with is known only once the damage taken over time is.
			whole, out, env = _tc_run(override, state, full, false)
		end
		if first and whole.NetLifeRegen == nil then whole.NetLifeRegen = first.NetLifeRegen end
		first = first or whole
		_tc_reading(env, function()
			local dps, ehp, others, own = metric(out, whole)
			local combined = _tc_combined_dps(out)
			if n == 1 then
				local minion, all_minions = _tc_minion_summary(out)
				local unmet = {}
				for _, attr in ipairs({ "Str", "Dex", "Int" }) do
					local short = _tc_num(whole["Req" .. attr]) - _tc_num(whole[attr])
					if short > 0 then unmet[attr] = short end
				end
				local hits, resists, total_resists = {}, {}, {}
				for _, kind in ipairs({ "Physical", "Fire", "Cold", "Lightning", "Chaos" }) do
					hits[kind] = _tc_num(whole[kind .. "MaximumHitTaken"]) -- infinite is written as null: immune
					if kind ~= "Physical" then
						resists[kind] = _tc_num(whole[kind .. "Resist"])
						total_resists[kind] = _tc_num(whole[kind .. "ResistTotal"], _tc_num(whole[kind .. "Resist"]))
					end
				end
				if minion then minion.note = nil end
				row = {
					ehp = ehp < math.huge and ehp or 0, total_ehp = _tc_num(whole.TotalEHP),
					phys_max_hit = _tc_num(whole.PhysicalMaximumHitTaken), hits = hits,
					life = _tc_num(whole.Life), energy_shield = _tc_num(whole.EnergyShield), spirit = _tc_num(whole.SpiritUnreserved),
					mana_unreserved = _tc_num(whole.ManaUnreserved, _tc_num(whole.Mana)),
					life_unreserved = _tc_num(whole.LifeUnreserved, _tc_num(whole.Life)),
					resists = resists, resists_total = total_resists,
					movement = _tc_num(whole.MovementSpeedMod), unmet = unmet,
					hits_per_use = _tc_num(whole.Speed) > 0 and _tc_num(whole.HitSpeed or whole.Speed) / whole.Speed or 1,
					full_dps = _tc_full_dps(out), combined_dps = all_minions or combined, minion = minion,
					others_dps = others, too_many = _tc_too_many(env),
				}
				total = others
				if reported then reported_total = select(3, reported(out, whole)) end
			end
			local entry = {
				stat_set = stat_set, active = part.active, weight = weight, dps = own, combined_dps = combined,
				cast_rate = _tc_num(whole.CastRate or (whole.MainHand and whole.MainHand.CastRate) or whole.Speed),
				hit_speed = _tc_num(whole.HitSpeed or whole.Speed), speed = _tc_num(whole.Speed),
				main_skill_name = _tc_skill_display_name(env.player.mainSkill),
				main_skill_stat_set_index = active and active.statSet and active.statSet.index or 1,
			}
			total = total + weight * own
			raw_total = raw_total + weight * combined
			if reported then reported_total = reported_total + weight * select(4, reported(out, whole)) end
			if n == 1 then
				for _, key in ipairs({ "cast_rate", "hit_speed", "speed", "main_skill_name", "main_skill_stat_set_index" }) do row[key] = entry[key] end
			end
			parts[n] = entry
		end)
	end
	row.dps, row.raw_dps = total, raw_total
	row.reported_dps = reported and reported_total or nil
	if args.parts and #args.parts > 0 then row.parts = parts end
	return row
end

-- What the build would have with each change, without changing it. One change can hold, all counted together:
--   items      { {slot, raw} | {slot, empty = true} | {slot, keep = line numbers, add = lines, strip_anoint, anoint} }; jewels too ("Jewel <id>")
--              (one item can be given on the change itself: slot, raw, keep, add, strip_anoint, anoint)
--   nodes      passives to add, drop = passives to take away, attributes = { [id] = "str" | "dex" | "int" }, weapon_set for the added ones
--   groups     { {index, without = names, add = gems, enabled, include_in_full_dps, count, main_active_skill, main} | {index, remove = true}
--              | {index, gems = ..., and what set_skill_group takes} | {gems = ...} a new group }; indexes are the build's own
--   config     config inputs, null resets one
-- Arguments: full = false leaves out Full DPS (faster), hit_matters, drafting (see _tc_rank_metric), want_raw = the text of an edited item, damage_only = true
-- leaves out everything about survival (faster; those fields are then meaningless),
-- parts = { {stat_set, weight}, ... } the hits of the main skill whose weighted sum is its damage, row_errors = a change that
-- cannot be made gives { error } in its place instead of failing the call.
function tc_measure_changes(payload_json)
	local args = dkjson.decode(payload_json or "{}", 1, dkjson.null) or {}
	for key, value in pairs(args) do
		if value == dkjson.null then args[key] = nil end
	end
	_tc_flush()
	local base_signature, disturbed = nil, false
	local base_reached = nil

	local function measure(change)
		local state = { signature = base_signature, temporary = {}, strict = args.row_errors == true }
		local restore = _tc_remember()
		local ok, row = pcall(function()
			for key in pairs(change) do
				if not TC_CHANGE_KEYS[key] and state.strict then error("Unknown part of a change: " .. tostring(key), 0) end
			end
			local refs = {}
			for n, group in ipairs(change.groups or {}) do refs[n] = build.skillsTab.socketGroupList[tonumber(group.index) or 0] end
			local raw = _tc_wear(change, state)
			if change.config then _tc_change_config(change.config, state) end
			local override = _tc_passive_override(change, state)
			if change.groups and #change.groups > 0 then
				-- Skills that the new items and passives grant have to be there first.
				if state.items or state.nodes then _tc_env(override, state) end
				_tc_change_groups(change.groups, refs, override, state)
				_tc_sync(override)
				state.synced, state.signature = true, nil
			end
			local result = _tc_measure_row(override, state, args)
			if args.want_raw then result.raw = raw end
			for slot, id in pairs(state.items or {}) do
				if build.itemsTab.slots[slot].selItemId ~= id then error("That item cannot be worn in " .. slot .. " with the rest of this change", 0) end
			end
			result.unequipped = state.unequipped
			if state.nodes and (change.drop or change.nodes) then
				base_reached = base_reached or _tc_reached({})
				local reached, taken = _tc_reached(override)
				local orphans = {}
				for id in pairs(taken) do
					-- Passives the build already holds without a path (a jewel allows it) are no news.
					if not reached[id] and (base_reached[id] or not build.spec.allocNodes[id]) then orphans[#orphans + 1] = id end
				end
				table.sort(orphans)
				if #orphans > 0 then result.orphans = orphans end
			end
			return result
		end)
		restore(state)
		disturbed = disturbed or state.synced or state.items ~= nil or state.config or change.groups ~= nil
		base_signature = base_signature or state.signature
		if ok then return row end
		if not args.row_errors then error(row, 0) end
		return { error = tostring(row) }
	end

	local baseline = measure({})
	if baseline.error then error(baseline.error, 0) end
	local rows = {}
	for i, change in ipairs(args.changes or {}) do rows[i] = measure(change) end
	if disturbed or (args.parts and #args.parts > 0) then _tc_flush() end
	return _tc_ok({ baseline = baseline, results = rows })
end

-- Make one change of tc_measure_changes for real. Everything is put in place before PoB2 calculates, as it is there.
function tc_apply_change(payload_json)
	local change = (dkjson.decode(payload_json or "{}", 1, dkjson.null) or {}).change or {}
	for key, value in pairs(change) do
		if value == dkjson.null then change[key] = nil end
		if not TC_CHANGE_KEYS[key] then error("Unknown part of a change: " .. tostring(key), 0) end
	end
	local tab, state = build.itemsTab, { temporary = {}, strict = true }
	local refs = {}
	for n, group in ipairs(change.groups or {}) do refs[n] = build.skillsTab.socketGroupList[tonumber(group.index) or 0] end
	local worn = {}
	for _, slot in pairs(tab.slots) do worn[#worn + 1] = tab.items[slot.selItemId or 0] end
	_tc_wear(change, state)
	for id in pairs(state.temporary) do table.insert(tab.itemOrderList, id) end
	if change.config then _tc_change_config(change.config, state) end
	if change.nodes or change.drop or change.attributes then
		_tc_passive_override(change, state) -- the same checks
		local spec = build.spec
		local held = _tc_hold_level()
		local function run(args)
			local res = dkjson.decode(tc_modify_passives(dkjson.encode(args)))
			if not res.ok then error(res.error, 0) end
			for _, warning in ipairs(res.data.warnings or {}) do
				if tostring(warning):find("^Could not") then error(warning, 0) end
			end
		end
		tab.lastWeaponFlagState = nil -- a keystone that goes must not take off an off hand that this change already replaced
		local before, wanted = {}, {}
		for id in pairs(spec.allocNodes) do before[id] = true end
		for _, id in ipairs(change.nodes or {}) do wanted[tonumber(id)] = true end
		-- Taking passives away first can cut off the ones that the new passives connect, so those are taken again.
		local alloc = {}
		for _, id in ipairs(change.nodes or {}) do alloc[#alloc + 1] = id end
		if #(change.drop or {}) > 0 then
			local dropped, lost = {}, {}
			for _, id in ipairs(change.drop) do dropped[tonumber(id)] = true end
			local modes, choices = {}, {}
			for id, node in pairs(spec.allocNodes) do
				modes[id] = node.allocMode or 0
				if node.isAttribute then choices[id] = spec.hashOverrides[id] end
			end
			run({ dealloc_ids = change.drop })
			for id in pairs(before) do
				if not dropped[id] and not spec.allocNodes[id] then lost[#lost + 1] = id end
			end
			if #alloc > 0 then run({ alloc_ids = alloc, weapon_set = change.weapon_set }) end
			for _ = 1, #lost do
				local progress = false
				for i = #lost, 1, -1 do
					local node = spec.nodes[lost[i]]
					if node and node.path and #node.path == 1 then
						spec.allocMode = modes[lost[i]]
						spec:AllocNode(node)
						spec.allocMode = 0
						if choices[lost[i]] then
							spec.hashOverrides[lost[i]] = choices[lost[i]]
							spec:BuildAllDependsAndPaths()
						end
						table.remove(lost, i)
						progress = true
					elseif node and node.alloc then
						table.remove(lost, i)
						progress = true
					end
				end
				if not progress then break end
			end
			if #lost > 0 then
				table.sort(lost)
				error("Dropping these passives cuts off " .. table.concat(lost, ", ") .. ". Drop those too or add a path to them.", 0)
			end
			for id in pairs(dropped) do
				if spec.allocNodes[id] and not wanted[id] then error("The new passives need passive " .. id .. ", which this change drops", 0) end
			end
		elseif #alloc > 0 then
			run({ alloc_ids = alloc, weapon_set = change.weapon_set })
		end
		for id in pairs(spec.allocNodes) do
			local node = spec.allocNodes[id]
			if not before[id] and not wanted[id] and not node.isGrantedPassive then
				error(string.format("Passive %d is needed to reach the new ones. Add it to the change.", id), 0)
			end
		end
		if change.attributes and next(change.attributes) then run({ attr_switches = change.attributes }) end
		build.characterLevelAutoMode = held.auto
	end
	if change.groups and #change.groups > 0 then
		_tc_flush()
		_tc_change_groups(change.groups, refs, nil, state)
	end
	tab.lastWeaponFlagState = nil
	_tc_flush()
	local dropped = _tc_drop_invalid(build.calcsTab.mainEnv)
	if dropped then _tc_flush() end
	for slot, id in pairs(state.items or {}) do
		if tab.slots[slot].selItemId ~= id then error("That item cannot be worn in " .. slot .. " with the rest of this change", 0) end
	end
	for _, item in ipairs(worn) do
		if tab.items[item.id] == item then _tc_drop_if_unused(item) end
	end
	tab:PopulateSlots()
	tab:AddUndoState()
	if build.skillsTab.AddUndoState then build.skillsTab:AddUndoState() end
	_tc_flush()
	local stats = _tc_collect_stats_table()
	stats.unequipped = dropped
	return _tc_ok(stats)
end

function tc_trade_weights(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local dps_weight, ehp_weight = args.dps_weight or 1, args.ehp_weight or 0.5
	_tc_trade_helpers = _tc_trade_helpers or LoadModule("Classes/TradeHelpers")
	_tc_query_mods = _tc_query_mods or _tc_load_query_mods()
	_tc_flush()
	local calc_func = build.calcsTab:GetMiscCalculator()
	-- Passives that only raise the first hit would make some mods look better than they are.
	local first_hit_nodes = _tc_first_hit_passives(build.calcsTab.mainOutput or {})
	local function calc(override)
		override.removeNodes = first_hit_nodes
		return calc_func(override, true)
	end
	local base_out = calc({})
	local metric = _tc_rank_metric(args.hit_matters, args.drafting)
	local base_dps, base_ehp = metric(base_out)

	local function score(out)
		local dps, ehp = metric(out)
		local s = 0
		if base_dps > 0 then s = s + dps_weight * math.min(dps / base_dps, 2) end
		if base_ehp > 0 and ehp < math.huge then s = s + ehp_weight * math.min(ehp / base_ehp, 2) end
		return s * 1000
	end

	-- PoB2 writes "-30% to Fire Resistance" style lines from the trade text.
	local function mod_line(entry, value)
		local case = entry.specialCaseData or {}
		local line = ((value == 1 or value == -1) and case.overrideModLineSingular)
			or ((value ~= 1 and value ~= -1) and case.overrideModLinePlural)
			or case.overrideModLine or entry.tradeMod.text
		if entry.invertOnNegative and value < 0 then
			line = _tc_trade_helpers.swapInverse(line):gsub("%-#", "#")
			value = -value
		end
		if line:find("+#", 1, true) and value >= 0 then
			line = line:gsub("#", tostring(value))
		elseif entry.usePositiveSign and value >= 0 then
			line = line:gsub("#", "+" .. tostring(value))
		else
			line = line:gsub("%+?#", tostring(value))
		end
		return (line:gsub("%s*%(Local%)", ""))
	end

	local targets = {}
	for slot_name, slot in pairs(build.itemsTab.slots or {}) do
		local item = slot.selItemId and slot.selItemId ~= 0 and build.itemsTab.items[slot.selItemId]
		local node_id = tonumber(slot_name:match("^Jewel (%d+)$"))
		if item and item.base and (not node_id or build.spec.allocNodes[node_id]) then
			table.insert(targets, { key = slot_name, slot = slot, item = item })
		end
	end
	table.sort(targets, function(a, b) return a.key < b.key end)

	local results = {}
	for _, t in ipairs(targets) do
		local item, slot = t.item, t.slot
		local query_cat, label = _tc_trade_helpers.getTradeCategory(t.key, item)
		if label == "Targe" then query_cat = "armour.targe" end -- PoB2 0.28.1 searches for a Focus
		if label == "Jewel" then label = item.jewelRadiusIndex and "RadiusJewel" or "BaseJewel" end
		local entry_out = {
			key = t.key,
			name = item.title or item.name or "",
			base_name = item.baseName or "",
			rarity = item.rarity or "",
			item_type = item.type or "",
			category = query_cat or "",
			level_req = _tc_num(item.requirements and item.requirements.level),
			base_has_implicit = (item.base.implicit and item.base.implicit ~= "") and true or false,
			corrupted = item.corrupted and true or false,
			weights = {},
			rollable = {}, -- every stat this item type can roll, to tell local stats from global ones
			lines = {},
		}
		local w = item.weaponData and item.weaponData[1]
		if w then
			entry_out.pdps = _tc_num(w.PhysicalDPS)
			entry_out.dps = _tc_num(w.TotalDPS)
		end
		local a = item.armourData
		if a then
			entry_out.armour, entry_out.evasion, entry_out.energy_shield =
				_tc_num(a.Armour), _tc_num(a.Evasion), _tc_num(a.EnergyShield)
		end

		local function add_lines(list, kind)
			for n, ml in ipairs(list or {}) do
				if item:CheckModLineVariant(ml) then
					local text = itemLib.formatModLine(ml) and ml.line or ml.line
					if ml.range and text:find("%(") then text = itemLib.applyRange(text, ml.range, ml.valueScalar) end
					local hashes, value, negate = _tc_trade_helpers.findTradeHash(text)
					local ids = {}
					for _, h in ipairs(hashes or {}) do table.insert(ids, tostring(h)) end
					table.insert(entry_out.lines, { text = text, kind = ml.rune and "rune" or kind, n = n, hashes = ids,
						value = value and (negate and -value or value) or nil })
				end
			end
		end
		add_lines(item.implicitModLines, "implicit")
		add_lines(item.explicitModLines, "explicit")

		if label and item.rarity ~= "UNIQUE" and item.rarity ~= "RELIC" then
			local test = new("Item"):Item(item:BuildRaw())
			local own = { Explicit = test.explicitModLines, Implicit = test.implicitModLines }
			local function score_with(kind, skip, extra)
				test.explicitModLines, test.implicitModLines = {}, {}
				for k, list in pairs(own) do
					local into = k == "Explicit" and test.explicitModLines or test.implicitModLines
					for n, ml in ipairs(list) do
						if not (k == kind and skip and skip[n]) then table.insert(into, ml) end
					end
				end
				if extra then table.insert(test.explicitModLines, { line = extra, custom = true }) end
				test:BuildAndParseRaw()
				return score(calc({ repSlotName = slot.slotName, repItem = test }))
			end
			-- Which of the item's own lines carry each trade stat.
			local own_lines = { Explicit = {}, Implicit = {} }
			for k, list in pairs(own) do
				for n, ml in ipairs(list) do
					if not ml.rune then
						for _, h in ipairs((_tc_trade_helpers.findTradeHash(ml.line))) do
							h = tostring(h)
							own_lines[k][h] = own_lines[k][h] or {}
							own_lines[k][h][n] = true
						end
					end
				end
			end
			local full_score, seen = score_with(), {}
			for _, kind in ipairs({ "Explicit", "Implicit" }) do
				for hash, entry in pairs(_tc_query_mods[kind] or {}) do
					local range = entry[label]
					if range and not seen[entry.tradeMod.id] then
						seen[entry.tradeMod.id] = true
						table.insert(entry_out.rollable, entry.tradeMod.id)
						local value = math.ceil((range.max - range.min) * 0.5 + range.min)
						if value ~= 0 then
							local skip = own_lines[kind][tostring(hash)]
							local without = skip and score_with(kind, skip) or full_score
							local diff = score_with(kind, skip, mod_line(entry, value)) - without
							if diff > 0.5 then
								table.insert(entry_out.weights, {
									id = entry.tradeMod.id, text = entry.tradeMod.text, weight = diff / value, mean = diff,
								})
							end
						end
					end
				end
			end
			table.sort(entry_out.weights, function(x, y)
				if x.mean == y.mean then return x.id < y.id end
				return x.mean > y.mean
			end)
		end
		table.insert(results, entry_out)
	end
	return _tc_ok({ items = results, base_dps = base_dps, base_ehp = base_ehp, level = _tc_num(build.characterLevel) })
end

function tc_dump_game_data(out_json_path)
	local data = build.data
	local tree = build.spec.tree

	-- Invert SkillType enum for readable tags
	local skill_type_names = {}
	if SkillType then
		for name, id in pairs(SkillType) do
			-- Some types have two names. Always take the same one.
			if not skill_type_names[id] or name < skill_type_names[id] then skill_type_names[id] = name end
		end
	end

	-- 1. Classes & Ascendancies
	local classes_out = {}
	for cid, cls in pairs(tree.classes or {}) do
		local ascs = {}
		for aid, asc in pairs(cls.classes or {}) do
			if aid ~= 0 then
				table.insert(ascs, {
					id = aid,
					name = asc.name or "",
					internal_id = asc.internalId or "",
				})
			end
		end
		table.sort(ascs, function(a, b) return a.id < b.id end)
		table.insert(classes_out, {
			id = cid,
			name = cls.name or "",
			base_str = cls.base_str or 0,
			base_dex = cls.base_dex or 0,
			base_int = cls.base_int or 0,
			start_node_id = cls.startNodeId or 0,
			ascendancies = ascs,
		})
	end
	table.sort(classes_out, function(a, b) return a.id < b.id end)

	-- 2. Passive Tree Nodes
	local passives_out = {}
	for nid, node in pairs(tree.nodes or {}) do
		if type(nid) == "number" and node.type ~= "OnlyImage" and not node.isQuestReward then
			local stats_list = {}
			for _, line in ipairs(node.sd or node.stats or {}) do
				table.insert(stats_list, tostring(line))
			end
			local neighbors = {}
			for _, lid in ipairs(node.linkedId or {}) do
				if type(lid) == "number" then
					table.insert(neighbors, lid)
				end
			end
			local opts_out = nil
			if node.isAttribute and node.options then
				opts_out = {}
				for idx, opt in ipairs(node.options) do
					table.insert(opts_out, {
						index = idx,
						name = opt.name or "",
						stats = opt.stats or {},
					})
				end
			elseif node.options then
				local class_opts = {}
				local any_class_opt = false
				for k, opt in pairs(node.options) do
					if type(k) == "string" and type(opt) == "table" then
						any_class_opt = true
						local ostats = {}
						for _, line in ipairs(opt.sd or opt.stats or {}) do
							table.insert(ostats, tostring(line))
						end
						class_opts[k] = {
							name = tostring(opt.dn or opt.name or ""),
							stats = ostats,
						}
					end
				end
				if any_class_opt then
					opts_out = class_opts
				end
			end
			local cs_id = nil
			if node.classesStart then
				for _, cname in ipairs(node.classesStart) do
					if tree.classNameMap and tree.classNameMap[cname] then
						cs_id = tree.classNameMap[cname]
						break
					end
				end
			end
			local unlock_reqs = {}
			if node.unlockConstraint and node.unlockConstraint.nodes then
				for _, uid in ipairs(node.unlockConstraint.nodes) do
					if type(uid) == "number" then
						table.insert(unlock_reqs, uid)
					end
				end
			end
			local anoint_oils = {}
			if node.recipe then
				for _, oil in ipairs(node.recipe) do
					table.insert(anoint_oils, tostring(oil))
				end
			end
			local is_asc_frame = false
			if type(node.nodeOverlay) == "table" then
				for _, ov in pairs(node.nodeOverlay) do
					if type(ov) == "string" and ov:find("AscendancyFrame", 1, true) then
						is_asc_frame = true
						break
					end
				end
			end
			table.insert(passives_out, {
				id = nid,
				name = node.dn or node.name or "",
				node_type = node.type or "Normal",
				ascendancy = node.ascendancyName or "",
				is_ascendancy_frame = is_asc_frame,
				class_start_id = cs_id,
				is_keystone = (node.type == "Keystone"),
				is_notable = (node.type == "Notable"),
				is_jewel_socket = (node.type == "Socket"),
				is_attribute_choice = (node.isAttribute == true),
				stats = stats_list,
				neighbors = neighbors,
				options = opts_out,
				unlock_requires = unlock_reqs,
				anoint_recipe = anoint_oils,
			})
		end
	end
	table.sort(passives_out, function(a, b) return a.id < b.id end)

	-- 3. Gems + Granted Skill Details
	local gems_out = {}
	for gid, gem in pairs(data.gems or {}) do
		local ge = gem.grantedEffect or data.skills[gem.grantedEffectId]
		local tags = {}
		for k, v in pairs(gem.tags or {}) do
			if v then table.insert(tags, tostring(k)) end
		end
		table.sort(tags)

		local wtypes = {}
		if ge and ge.weaponTypes then
			for k, v in pairs(ge.weaponTypes) do
				-- A shield is not the weapon: skills that need one ask for it with RequiresShield, which skill_types holds.
				if v and not TC_SHIELD_CLASSES[k] then table.insert(wtypes, tostring(k)) end
			end
			table.sort(wtypes)
		end

		local req_types, exc_types, add_types, sk_types = {}, {}, {}, {}
		if ge then
			for _, st in ipairs(ge.requireSkillTypes or {}) do
				if type(st) == "number" and skill_type_names[st] then
					table.insert(req_types, skill_type_names[st])
				end
			end
			for _, st in ipairs(ge.excludeSkillTypes or {}) do
				if type(st) == "number" and skill_type_names[st] then
					table.insert(exc_types, skill_type_names[st])
				end
			end
			for _, st in ipairs(ge.addSkillTypes or {}) do
				if type(st) == "number" and skill_type_names[st] then
					table.insert(add_types, skill_type_names[st])
				end
			end
			for st, v in pairs(ge.skillTypes or {}) do
				if v and type(st) == "number" and skill_type_names[st] then
					table.insert(sk_types, skill_type_names[st])
				end
			end
		end

		local max_lvl = gem.naturalMaxLevel or 20
		local lvl_data = ge and ge.levels and (ge.levels[max_lvl] or ge.levels[1]) or {}
		local lvl1_data = ge and ge.levels and ge.levels[1] or {}
		local mana_cost = 0
		if lvl_data and lvl_data.cost and lvl_data.cost.Mana then
			mana_cost = tonumber(lvl_data.cost.Mana) or 0
		end
		local spirit_cost = tonumber(lvl1_data.spiritReservationFlat or lvl_data.spiritReservationFlat or 0) or 0
		local base_crit = tonumber(lvl_data.critChance or (ge and ge.critChance) or 0) or 0
		local dmg_eff = tonumber(lvl_data.baseMultiplier or (ge and ge.baseMultiplier) or 0) or 0
		local raw_asm = (lvl_data and lvl_data.attackSpeedMultiplier) or (lvl1_data and lvl1_data.attackSpeedMultiplier) or (ge and ge.attackSpeedMultiplier)
		local atk_spd_mult = (raw_asm ~= nil) and (100 + tonumber(raw_asm)) or 100.0

		local stat_lines = {}
		if ge and ge.statSets then
			for _, ss in ipairs(ge.statSets) do
				for _, cs in ipairs(ss.constantStats or {}) do
					if cs[1] then
						table.insert(stat_lines, tostring(cs[1]) .. " = " .. tostring(cs[2] or ""))
					end
				end
				for _, s in ipairs(ss.stats or {}) do
					if type(s) == "string" then
						table.insert(stat_lines, s)
					end
				end
			end
		end
		if ge and ge.constantStats then
			for _, cs in ipairs(ge.constantStats) do
				if cs[1] then
					table.insert(stat_lines, tostring(cs[1]) .. " = " .. tostring(cs[2] or ""))
				end
			end
		end

		local gem_families = {}
		if type(gem.gemFamily) == "table" then
			for _, gf in ipairs(gem.gemFamily) do table.insert(gem_families, tostring(gf)) end
		elseif gem.gemFamily then
			table.insert(gem_families, tostring(gem.gemFamily))
		end

		table.insert(gems_out, {
			id = gid,
			name = gem.name or "",
			base_type = gem.baseTypeName or "",
			game_id = gem.gameId or "",
			variant_id = gem.variantId or "",
			granted_effect_id = gem.grantedEffectId or "",
			icon_path = (ge and ge.icon) or "",
			gem_type = gem.gemType or (ge and ge.support and "Support" or "Active"),
			tag_string = gem.tagString or "",
			tags = tags,
			weapon_types = wtypes,
			skill_types = sk_types,
			require_skill_types = req_types,
			exclude_skill_types = exc_types,
			add_skill_types = add_types,
			gem_families = gem_families,
			spirit_cost = spirit_cost,
			mana_cost = mana_cost,
			base_crit = base_crit,
			cast_time = tonumber(ge and ge.castTime or 0) or 0,
			damage_eff = dmg_eff,
			attack_speed_mult_pct = atk_spd_mult,
			natural_max_level = max_lvl,
			gem_tier = tonumber(gem.Tier) or 0,
			req_str = gem.reqStr or 0,
			req_dex = gem.reqDex or 0,
			req_int = gem.reqInt or 0,
			unique_triggered = gem.uniqueTriggered == true,
			description = (ge and ge.description) or "",
			stat_lines = stat_lines,
		})
	end
	table.sort(gems_out, function(a, b) return a.name < b.name end)

	-- 4. Uniques
	local uniques_out = {}
	local seen_uniques = {}
	for category, list in pairs(data.uniques or {}) do
		if type(list) == "table" then
			for _, raw in pairs(list) do
				local item = new("Item"):Item(raw, "UNIQUE", true)
				if item and item.base then
					local key = (item.name or "") .. "|" .. (item.baseName or "")
					if not seen_uniques[key] then
						seen_uniques[key] = true
						local mods = {}
						for _, ml in ipairs(item.implicitModLines or {}) do
							if not ml.disabled and (not item.CheckModLineVariant or item:CheckModLineVariant(ml)) and ml.line then
								table.insert(mods, ml.line)
							end
						end
						for _, ml in ipairs(item.explicitModLines or {}) do
							if not ml.disabled and (not item.CheckModLineVariant or item:CheckModLineVariant(ml)) and ml.line then
								table.insert(mods, ml.line)
							end
						end
						local slot = ""
						local ok_slot, prim = pcall(function() return item:GetPrimarySlot() end)
						if ok_slot and prim then slot = prim end
						table.insert(uniques_out, {
							name = item.title or item.name or "",
							base_type = item.baseName or "",
							item_class = item.type or category,
							slot = slot,
							mods = mods,
							raw_text = item:BuildRaw() or raw,
						})
					end
				end
			end
		end
	end
	table.sort(uniques_out, function(a, b) return a.name < b.name end)

	-- 5. Item Bases
	local bases_out = {}
	for id, base in pairs(data.itemBases or {}) do
		if not base.hidden and base.name then
			local slot = base.type or ""
			if base.weapon or slot == "Wand" or slot == "Sceptre" or slot == "Staff" then
				slot = "Weapon 1"
			elseif slot == "Quiver" or TC_SHIELD_CLASSES[slot] then
				slot = "Weapon 2"
			elseif slot == "Ring" then
				slot = "Ring 1"
			elseif slot == "Flask" then
				slot = "Flask 1"
			end
			table.insert(bases_out, {
				id = id,
				name = base.name,
				item_class = base.type or "",
				sub_type = base.subType or "",
				slot = slot,
				req_level = (base.req and base.req.level) or 0,
				req_str = (base.req and base.req.str) or 0,
				req_dex = (base.req and base.req.dex) or 0,
				req_int = (base.req and base.req.int) or 0,
				implicit = base.implicit or "",
				tags = base.tags or {},
				weapon = base.weapon,
				armour = base.armour,
			})
		end
	end
	table.sort(bases_out, function(a, b) return a.name < b.name end)

	-- 6. Runes & Soul Cores
	local runes_out = {}
	local runes_tbl = data.itemMods and data.itemMods.Runes or {}
	for rname, by_slot in pairs(runes_tbl) do
		if type(by_slot) == "table" then
			for slot_type, entry in pairs(by_slot) do
				if type(entry) == "table" then
					local mods = {}
					for i = 1, #entry do
						if type(entry[i]) == "string" then
							table.insert(mods, entry[i])
						end
					end
					table.insert(runes_out, {
						name = rname,
						item_type = slot_type,
						rune_type = entry.type or "Rune",
						level_req = entry.levelReq or 0,
						mods = mods,
					})
				end
			end
		end
	end
	table.sort(runes_out, function(a, b) return (a.name .. a.item_type) < (b.name .. b.item_type) end)

	local dump = {
		tree_version = build.spec.treeVersion,
		pob_version = launch and launch.versionNumber or "?",
		classes = classes_out,
		passives = passives_out,
		gems = gems_out,
		uniques = uniques_out,
		bases = bases_out,
		runes = runes_out,
	}

	local f, ferr = io.open(out_json_path, "wb")
	if not f then
		return _tc_err("Failed to open dump path: " .. tostring(ferr))
	end
	f:write(dkjson.encode(dump))
	f:close()

	return _tc_ok({
		out_json_path = out_json_path,
		tree_version = dump.tree_version,
		pob_version = dump.pob_version,
		counts = {
			classes = #classes_out,
			passives = #passives_out,
			gems = #gems_out,
			uniques = #uniques_out,
			bases = #bases_out,
			runes = #runes_out,
		},
	})
end

function tc_get_engine_provenance()
	local entries = {}
	for _, info in pairs(_tc_inferred_base_flags or {}) do
		table.insert(entries, info)
	end
	table.sort(entries, function(a, b)
		if a.skill_id ~= b.skill_id then return a.skill_id < b.skill_id end
		return (a.stat_set_index or 1) < (b.stat_set_index or 1)
	end)
	return _tc_ok({
		total_inferred_stat_sets = #entries,
		inferred_base_flags = entries,
	})
end
'''
