"""Pure-Lua compatibility shims and PoB2 headless API helpers."""

from __future__ import annotations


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


LUA_HELPERS_SCRIPT = r'''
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

local function _tc_flush()
	if not build then return end
	build.modFlag = true
	build.buildFlag = true
	runCallback("OnFrame")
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

local function _tc_collect_stats_table()
	local out = build.calcsTab and build.calcsTab.mainOutput or {}
	local spec = build.spec
	local cls = spec and spec.tree and spec.tree.classes[spec.curClassId]
	local asc = cls and cls.classes and cls.classes[spec.curAscendClassId]

	local alloc_ids = {}
	local asc_points = 0
	local tree_points = 0
	for nid, node in pairs(spec.allocNodes or {}) do
		table.insert(alloc_ids, nid)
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
		main_skill_name = (age and age.name) or main_group.label or ""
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
				quality = gem.quality or 0,
				enabled = gem.enabled ~= false,
				count = gem.count or 1,
				support = ge and ge.support or false,
				stat_set_index = cur_ss_idx,
				stat_set_label = cur_ss_label,
				available_stat_sets = avail_sets,
				skill_part = gem.skillPart,
				err = gem.errMsg,
			})
		end
		table.insert(skills_summary, {
			index = idx,
			label = grp.label or "",
			enabled = grp.enabled ~= false,
			include_in_full_dps = grp.includeInFullDPS == true,
			slot = grp.slot,
			is_main = (idx == build.mainSocketGroup),
			main_active_skill = grp.mainActiveSkill or 1,
			gems = g_list,
		})
	end

	local full_dps_breakdown = {}
	for _, entry in ipairs(out.SkillDPS or {}) do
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
				}
			end
		end
	end

	local warnings = {}
	local str_v = _tc_num(out.Str)
	local dex_v = _tc_num(out.Dex)
	local int_v = _tc_num(out.Int)
	local req_str = _tc_num(out.ReqStr)
	local req_dex = _tc_num(out.ReqDex)
	local req_int = _tc_num(out.ReqInt)
	if req_str > str_v then table.insert(warnings, string.format("Unmet Strength: %d / %d", str_v, req_str)) end
	if req_dex > dex_v then table.insert(warnings, string.format("Unmet Dexterity: %d / %d", dex_v, req_dex)) end
	if req_int > int_v then table.insert(warnings, string.format("Unmet Intelligence: %d / %d", int_v, req_int)) end
	local spirit_total = _tc_num(out.Spirit)
	local spirit_unres = _tc_num(out.SpiritUnreserved, spirit_total)
	if spirit_unres < 0 then table.insert(warnings, string.format("Negative unreserved Spirit: %d", spirit_unres)) end
	local mana_unres = _tc_num(out.ManaUnreserved, _tc_num(out.Mana))
	if mana_unres < 0 then table.insert(warnings, string.format("Negative unreserved Mana: %d", mana_unres)) end
	local life_unres = _tc_num(out.LifeUnreserved, _tc_num(out.Life))
	if life_unres <= 0 and _tc_num(out.Life) > 0 then table.insert(warnings, string.format("Unreserved Life <= 0: %d", life_unres)) end

	return {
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
		},
		offense = {
			main_skill_name = main_skill_name,
			main_socket_group = build.mainSocketGroup or 1,
			main_skill_stat_set_index = main_skill_stat_set_index,
			main_skill_stat_set_label = main_skill_stat_set_label,
			available_stat_sets = main_available_stat_sets,
			total_dps = _tc_num(out.TotalDPS),
			combined_dps = _tc_num(out.CombinedDPS),
			full_dps = _tc_num(out.FullDPS),
			full_dps_breakdown = full_dps_breakdown,
			full_dot_dps = _tc_num(out.FullDotDPS),
			total_dot_dps = _tc_num(out.TotalDotDPS or out.TotalDot),
			average_hit = _tc_num(out.AverageHit),
			average_damage = _tc_num(out.AverageDamage),
			speed = _tc_num(out.Speed),
			hit_speed = _tc_num(out.HitSpeed),
			crit_chance = _tc_num(out.CritChance),
			pre_effective_crit_chance = _tc_num(out.PreEffectiveCritChance),
			crit_multiplier = _tc_num(out.CritMultiplier),
			hit_chance = _tc_num(out.HitChance),
			bleed_dps = _tc_num(out.BleedDPS),
			ignite_dps = _tc_num(out.IgniteDPS),
			poison_dps = _tc_num(out.PoisonDPS),
			shock_chance_on_hit = _tc_num(out.ShockChanceOnHit),
			ignite_chance_on_hit = _tc_num(out.IgniteChanceOnHit),
			freeze_chance_on_hit = _tc_num(out.FreezeChanceOnHit),
			mana_cost = _tc_num(out.ManaCost),
			life_cost = _tc_num(out.LifeCost),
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
			chaos_res = _tc_num(out.ChaosResist),
			fire_res_overcap = _tc_num(out.FireResistOverCap),
			cold_res_overcap = _tc_num(out.ColdResistOverCap),
			lightning_res_overcap = _tc_num(out.LightningResistOverCap),
			chaos_res_overcap = _tc_num(out.ChaosResistOverCap),
			chaos_inoculation = out.ChaosInoculation and true or false,
			life_regen = _tc_num(out.LifeRegenRecovery),
			net_life_regen = _tc_num(out.NetLifeRegen),
			mana_regen = _tc_num(out.ManaRegenRecovery),
			net_mana_regen = _tc_num(out.NetManaRegen),
			es_regen = _tc_num(out.EnergyShieldRegenRecovery),
			net_es_regen = _tc_num(out.NetEnergyShieldRegen),
			life_leech_rate = _tc_num(out.LifeLeechGainRate),
			mana_leech_rate = _tc_num(out.ManaLeechGainRate),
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
		warnings = warnings,
		inferred_base_flags = inferred_used,
	}
end

function tc_new_build(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local saved_xml = nil
	if build and build.spec and build.spec.tree then
		local cid_chk, aid_chk, err_chk = _tc_resolve_class_and_asc(args.class_name or args.class_id, args.ascendancy)
		if err_chk then return _tc_err(err_chk) end
	end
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
	if type(args.config) == "table" then
		for k, v in pairs(args.config) do
			if v == dkjson.null then
				build.configTab.input[k] = nil
			else
				build.configTab.input[k] = v
			end
		end
	end
	build.configTab:BuildModList()
	build.spec:BuildAllDependsAndPaths()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

function tc_load_xml(xml_text, name)
	loadBuildFromXML(xml_text, name or "Imported Build")
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

function tc_save_xml()
	local xml_text = build:SaveDB("code")
	if not xml_text then
		return _tc_err("Failed to serialize build XML")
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

function tc_modify_passives(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local spec = build.spec
	local dealloc_ids = args.dealloc_ids or {}
	local alloc_ids = args.alloc_ids or {}
	local attr_switches = args.attr_switches or {}
	local weapon_set = tonumber(args.weapon_set) or 0
	local failed_alloc = {}

	for _, id in ipairs(dealloc_ids) do
		local nid = tonumber(id)
		local node = nid and spec.nodes[nid]
		if node and node.alloc then
			spec:DeallocNode(node)
		end
	end

	local prev_mode = spec.allocMode or 0
	spec.allocMode = weapon_set
	spec:BuildAllDependsAndPaths()

	for _, id in ipairs(alloc_ids) do
		local nid = tonumber(id)
		local node = nid and spec.nodes[nid]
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
	for nid_str, choice in pairs(attr_switches) do
		local nid = tonumber(nid_str)
		local idx = tonumber(choice) or attr_map[tostring(choice):lower()]
		if nid and idx then
			spec:SwitchAttributeNode(nid, idx)
		end
	end

	spec:BuildAllDependsAndPaths()
	spec:AddUndoState()
	_tc_flush()
	local stats = _tc_collect_stats_table()
	if #failed_alloc > 0 then
		table.insert(stats.warnings, "Could not allocate passive node(s): " .. table.concat(failed_alloc, ", "))
	end
	return _tc_ok(stats)
end

local function _tc_is_dual_wielding()
	if not (build and build.itemsTab and build.itemsTab.slots) then return false end
	local s1 = build.itemsTab.slots["Weapon 1"]
	local s2 = build.itemsTab.slots["Weapon 2"]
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

function tc_set_skill_group(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local sgl = build.skillsTab.socketGroupList
	local idx = tonumber(args.group_index)
	if not idx or idx < 1 or idx > #sgl then
		idx = #sgl + 1
	end

	local existing = sgl[idx]
	local grp = {
		label = args.label or (existing and existing.label) or "",
		enabled = (args.enabled == nil) and true or (args.enabled == true),
		includeInFullDPS = (args.include_in_full_dps == true),
		slot = args.slot or (existing and existing.slot),
		mainActiveSkill = tonumber(args.main_active_skill) or 1,
		skillPart = tonumber(args.skill_part),
		gemList = {},
	}
	if args.weapon_set == 1 then
		grp.set1 = true
		grp.set2 = false
	elseif args.weapon_set == 2 then
		grp.set1 = false
		grp.set2 = true
	else
		grp.set1 = true
		grp.set2 = true
	end

	local gem_errors = {}
	local applied_group_ss = false
	for _, g in ipairs(args.gems or {}) do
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

			table.insert(grp.gemList, gem_entry)
		end
	end

	if #gem_errors > 0 then
		return _tc_err(table.concat(gem_errors, "; "))
	end

	sgl[idx] = grp
	build.skillsTab:ProcessSocketGroup(grp)
	if build.skillsTab.controls and build.skillsTab.controls.groupList then
		build.skillsTab.controls.groupList.selIndex = idx
		build.skillsTab.controls.groupList.selValue = grp
	end
	if build.skillsTab.SetDisplayGroup then
		build.skillsTab:SetDisplayGroup(grp)
	end
	if args.set_as_main == true or (args.set_as_main == nil and idx == 1) then
		build.mainSocketGroup = idx
	end
	if build.skillsTab.AddUndoState then
		build.skillsTab:AddUndoState()
	end
	_tc_flush()
	local stats = _tc_collect_stats_table()
	stats.group_index = idx
	return _tc_ok(stats)
end

function tc_remove_skill_group(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local idx = tonumber(args.group_index)
	local sgl = build.skillsTab.socketGroupList
	if not idx or not sgl[idx] then
		return _tc_err("Invalid skill group index: " .. tostring(args.group_index))
	end
	table.remove(sgl, idx)
	if (build.mainSocketGroup or 1) > #sgl then
		build.mainSocketGroup = math.max(1, #sgl)
	end
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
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
	end

	local jewel_node_id = tostring(target_slot):match("^Jewel%s+(%d+)$") or tostring(target_slot):match("^(%d+)$")
	if jewel_node_id then
		local nid = tonumber(jewel_node_id)
		local sock = build.itemsTab.sockets and build.itemsTab.sockets[nid]
		if not sock then
			build.itemsTab:DeleteItem(item, true)
			return _tc_err("Jewel socket node not found: " .. tostring(nid))
		end
		sock:SetSelItemId(item.id)
		build.spec.jewels[nid] = item.id
	else
		local slot = build.itemsTab.slots and build.itemsTab.slots[target_slot]
		if not slot then
			build.itemsTab:DeleteItem(item, true)
			return _tc_err("Unknown equipment slot: " .. tostring(target_slot))
		end
		if not build.itemsTab:IsItemValidForSlot(item, target_slot) then
			build.itemsTab:DeleteItem(item, true)
			return _tc_err("Item '" .. tostring(item.name) .. "' (" .. tostring(item.type) .. ") is not valid for slot '" .. tostring(target_slot) .. "'")
		end
		slot:SetSelItemId(item.id)
		if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[target_slot] then
			build.itemsTab.activeItemSet[target_slot].selItemId = item.id
		end
	end

	build.itemsTab:PopulateSlots()
	build.itemsTab:AddUndoState()
	_tc_flush()
	local stats = _tc_collect_stats_table()
	stats.equipped_slot = target_slot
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
		if sock then sock:SetSelItemId(0) end
		if build.spec and build.spec.jewels then build.spec.jewels[nid] = 0 end
	else
		local slot = build.itemsTab.slots and build.itemsTab.slots[target_slot]
		if not slot then
			return _tc_err("Unknown equipment slot: " .. tostring(target_slot))
		end
		slot:SetSelItemId(0)
		if build.itemsTab.activeItemSet and build.itemsTab.activeItemSet[target_slot] then
			build.itemsTab.activeItemSet[target_slot].selItemId = 0
		end
	end
	build.itemsTab:PopulateSlots()
	build.itemsTab:AddUndoState()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
end

function tc_set_config(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local cfg = args.config or args
	for k, v in pairs(cfg) do
		if v == dkjson.null then
			build.configTab.input[k] = nil
		else
			build.configTab.input[k] = v
		end
	end
	build.configTab:BuildModList()
	_tc_flush()
	return _tc_ok(_tc_collect_stats_table())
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
		if n_name ~= "" then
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
	local seen_item_ids = {}
	local function _audit_item(slot_label, it)
		if not it or seen_item_ids[it] then return end
		seen_item_ids[it] = true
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

	for slot_name, slot in pairs((build.itemsTab and build.itemsTab.slots) or {}) do
		if slot.selItemId and slot.selItemId ~= 0 then
			_audit_item(slot_name, build.itemsTab.items[slot.selItemId])
		end
	end
	for nid, sock in pairs((build.itemsTab and build.itemsTab.sockets) or {}) do
		if sock.selItemId and sock.selItemId ~= 0 then
			_audit_item("Jewel " .. tostring(nid), build.itemsTab.items[sock.selItemId])
		end
	end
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
														seen_gem_issue[dedup_k] = true
														table.insert(gem_issues, {
															group_index = gidx,
															group_label = grp.label or "",
															gem_name = g_name,
															stat_set = statSet.label or tostring(sidx),
															stat_id = tostring(statName),
															stat_value = _tc_serialize_stat_val(stats[statName]),
															line = tostring(line),
															status = "unmapped_skill_stat",
														})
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

	return _tc_ok({
		passives = passive_issues,
		items = item_issues,
		gems = gem_issues,
		custom_mod_blocks = custom_mod_blocks,
		build_context = {
			allocated_nodes = alloc_node_names,
			equipped_items = equipped_items,
			socketed_gems = socketed_gems,
		},
		stats = _tc_collect_stats_table(),
	})
end

function tc_set_custom_mods(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local group_title = tostring(args.group_title or "poe2-tc: Custom Mods")
	if group_title == "" then group_title = "poe2-tc: Custom Mods" end
	local mode = tostring(args.mode or "replace"):lower()
	local enabled = (args.enabled == nil) and true or (args.enabled == true)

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
	if mode == "clear" then
		if group_title == "*" then
			local kept = {}
			for _, blk in ipairs(cfgSet.customModsList) do
				local title = tostring(blk.title or "")
				if not title:match("^poe2%-tc:") then
					table.insert(kept, blk)
				end
			end
			cfgSet.customModsList = kept
		else
			local kept = {}
			for _, blk in ipairs(cfgSet.customModsList) do
				if tostring(blk.title or "") ~= group_title then
					table.insert(kept, blk)
				end
			end
			cfgSet.customModsList = kept
		end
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
	for _, blk in ipairs(cfgSet.customModsList) do
		local p_l, u_l = _tc_validate_mod_lines(blk.text or "")
		table.insert(blocks_out, {
			title = blk.title or "Default",
			enabled = blk.enabled ~= false,
			text = blk.text or "",
			parsed_lines = p_l,
			unparsed_lines = u_l,
		})
	end

	return _tc_ok({
		group_title = group_title,
		mode = mode,
		enabled = enabled,
		parsed_lines = parsed_lines,
		unparsed_lines = unparsed_lines,
		blocks = blocks_out,
		stats = _tc_collect_stats_table(),
	})
end

function tc_eval_support_candidates(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local idx = tonumber(args.group_index) or build.mainSocketGroup or 1
	local grp = build.skillsTab.socketGroupList[idx]
	if not grp then
		return _tc_err("Skill group not found at index " .. tostring(idx))
	end

	local orig_gems = {}
	for i, g in ipairs(grp.gemList) do
		orig_gems[i] = g
	end
	local orig_main_group = build.mainSocketGroup
	build.mainSocketGroup = idx
	_tc_flush()
	local base_out = build.calcsTab.mainOutput or {}
	local base_combined = _tc_num(base_out.CombinedDPS)
	local base_total = _tc_num(base_out.TotalDPS)
	local base_full = _tc_num(base_out.FullDPS)
	local base_bleed = _tc_num(base_out.BleedDPS)
	local base_ignite = _tc_num(base_out.IgniteDPS)
	local base_poison = _tc_num(base_out.PoisonDPS)
	local base_mana = _tc_num(base_out.ManaCost)
	local base_spirit_unres = _tc_num(base_out.SpiritUnreserved, _tc_num(base_out.Spirit))

	local results = {}
	for _, cand_name in ipairs(args.candidates or {}) do
		local gem_data = _tc_resolve_gem(cand_name)
		if gem_data then
			local test_gem = {
				gemId = gem_data.id,
				nameSpec = gem_data.name,
				level = gem_data.naturalMaxLevel or 1,
				quality = 0,
				enabled = true,
				count = 1,
				enableGlobal1 = true,
				enableGlobal2 = true,
				corrupted = false,
				corruptLevel = 0,
			}
			grp.gemList[#orig_gems + 1] = test_gem
			build.skillsTab:ProcessSocketGroup(grp)
			_tc_flush()

			local out = build.calcsTab.mainOutput or {}
			local comb = _tc_num(out.CombinedDPS)
			local tot = _tc_num(out.TotalDPS)
			local full = _tc_num(out.FullDPS)
			local bleed = _tc_num(out.BleedDPS)
			local ign = _tc_num(out.IgniteDPS)
			local pois = _tc_num(out.PoisonDPS)
			local mana = _tc_num(out.ManaCost)
			local sp_unres = _tc_num(out.SpiritUnreserved, _tc_num(out.Spirit))

			local applied = false
			local main_skill = build.calcsTab and build.calcsTab.mainEnv and build.calcsTab.mainEnv.player and build.calcsTab.mainEnv.player.mainSkill
			if main_skill and main_skill.effectList then
				for _, eff in ipairs(main_skill.effectList) do
					if eff.grantedEffect and eff.grantedEffect.id == gem_data.grantedEffectId then
						applied = true
						break
					end
				end
			end

			table.insert(results, {
				name = gem_data.name,
				gem_id = gem_data.id,
				applied = applied,
				err = test_gem.errMsg,
				combined_dps = comb,
				delta_combined_dps = comb - base_combined,
				pct_combined_dps = (base_combined > 0) and ((comb - base_combined) / base_combined * 100.0) or 0,
				total_dps = tot,
				delta_total_dps = tot - base_total,
				full_dps = full,
				delta_full_dps = full - base_full,
				delta_bleed_dps = bleed - base_bleed,
				delta_ignite_dps = ign - base_ignite,
				delta_poison_dps = pois - base_poison,
				mana_cost = mana,
				delta_mana_cost = mana - base_mana,
				delta_spirit_reserved = base_spirit_unres - sp_unres,
			})

			grp.gemList[#orig_gems + 1] = nil
		end
	end

	grp.gemList = orig_gems
	build.skillsTab:ProcessSocketGroup(grp)
	build.mainSocketGroup = orig_main_group
	_tc_flush()

	return _tc_ok({
		baseline = {
			combined_dps = base_combined,
			total_dps = base_total,
			full_dps = base_full,
			mana_cost = base_mana,
		},
		results = results,
	})
end

function tc_eval_passive_candidates(payload_json)
	local args = dkjson.decode(payload_json or "{}") or {}
	local spec = build.spec
	local saved_state = spec:CreateUndoState()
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
			spec:RestoreUndoState(saved_state)
		end
	end

	spec:RestoreUndoState(saved_state)
	spec:BuildAllDependsAndPaths()
	_tc_flush()

	return _tc_ok({
		baseline = {
			combined_dps = base_comb,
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
			total_ehp = base_ehp,
			phys_max_hit = base_mhit,
		},
		results = results,
	})
end

function tc_dump_game_data(out_json_path)
	local data = build.data
	local tree = build.spec.tree

	-- Invert SkillType enum for readable tags
	local skill_type_names = {}
	if SkillType then
		for name, id in pairs(SkillType) do
			skill_type_names[id] = name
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
		if type(nid) == "number" and node.type ~= "OnlyImage" then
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
				if v then table.insert(wtypes, tostring(k)) end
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
			elseif slot == "Quiver" or slot == "Shield" then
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
