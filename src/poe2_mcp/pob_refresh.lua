-- Path of Building 2 isolated character refresh UI addon.
-- Loaded at the end of Launch.lua in an isolated portable Windows PoB2 instance.
-- Operates strictly through PoB2's native ImportTab controls and build:SaveDB("code").

local function installRefreshAddon()
	if type(launch) ~= "table" or launch._tcRefreshInstalled then
		return
	end

	local rawAction = os.getenv("POE2_POB_ACTION")
	if type(rawAction) ~= "string" or rawAction == "" then
		return
	end

	launch._tcRefreshInstalled = true

	local RESULT_FILE = "tc-result.json"
	local BUILD_FILE = "tc-build.xml"

	local INIT_TIMEOUT_SEC = 25
	local AUTH_CHECK_TIMEOUT_SEC = 15
	local LOGIN_TIMEOUT_SEC = 150
	local FETCH_TIMEOUT_SEC = 35

	local VALID_ACTIONS = {
		probe = true,
		login = true,
		list = true,
		refresh = true,
	}

	local action = rawAction:match("^%s*(.-)%s*$"):lower()
	local targetCharacter = os.getenv("POE2_POB_CHARACTER")
	local initialError = nil

	if not VALID_ACTIONS[action] then
		initialError = "invalid_action"
	elseif action == "refresh" then
		if type(targetCharacter) ~= "string" or targetCharacter == "" or not targetCharacter:match("%S") then
			initialError = "missing_character"
		end
	end

	local state = {
		phase = "INIT",
		phaseStart = nil,
		done = false,
		requestedBlankBuild = false,
		authClicked = false,
		characters = nil,
		characterCallbackCalled = false,
		characterData = nil,
	}

	local function nowSeconds()
		if type(GetTime) == "function" then
			local ok, ms = pcall(GetTime)
			if ok and type(ms) == "number" then
				return ms / 1000
			end
		end
		return os.time()
	end

	local function setPhase(newPhase)
		state.phase = newPhase
		state.phaseStart = nowSeconds()
	end

	local function makeJsonArray(list)
		return setmetatable(list, { __jsontype = "array" })
	end

	local function getCurrentBuild(launchObj)
		local mainObj = launchObj and launchObj.main
		if type(mainObj) == "table" and mainObj.mode == "BUILD" and type(mainObj.modes) == "table" then
			local build = mainObj.modes["BUILD"]
			if type(build) == "table" then
				return build
			end
		end
		return nil
	end

	local function hasPendingDownload(launchObj)
		local subs = launchObj and launchObj.subScripts
		if type(subs) ~= "table" then
			return false
		end
		for _, sub in pairs(subs) do
			if type(sub) == "table" and sub.type == "DOWNLOAD" then
				return true
			end
		end
		return false
	end

	local function getStatusText(importTab)
		local status = importTab and importTab.charImportStatus
		if type(status) == "function" then
			local ok, val = pcall(status)
			status = ok and val or ""
		end
		if type(status) ~= "string" then
			return ""
		end
		status = status:gsub("%^x%x%x%x%x%x%x", ""):gsub("%^%d", "")
		return status
	end

	local function writeFile(filename, content)
		local fh = io.open(filename, "wb")
		if not fh then
			return false
		end
		local writeOk = fh:write(content)
		local closeOk = fh:close()
		return writeOk ~= nil and closeOk ~= nil and closeOk ~= false
	end

	local function encodeJson(payload)
		local okReq, dkjson = pcall(require, "dkjson")
		if okReq and type(dkjson) == "table" and type(dkjson.encode) == "function" then
			local okEnc, encoded = pcall(dkjson.encode, payload)
			if okEnc and type(encoded) == "string" then
				return encoded
			end
		end
		return '{"ok":false,"error":"json_encode_failed"}'
	end

	local function clearUnsavedFlags(build)
		if type(build) ~= "table" then
			return
		end
		if type(build.ResetModFlags) == "function" then
			pcall(build.ResetModFlags, build)
		end
		build.unsaved = false
		build.abortSave = true
	end

	local function finish(payload, build)
		if state.done then
			return
		end
		state.done = true
		writeFile(RESULT_FILE, encodeJson(payload))
		clearUnsavedFlags(build)
		if type(Exit) == "function" then
			Exit()
		end
	end

	local function fail(errorCode, build)
		finish({ ok = false, error = errorCode }, build)
	end

	local function selectAllLeagues(importTab)
		local leagueDrop = importTab.controls and importTab.controls.charSelectLeague
		if type(leagueDrop) ~= "table" or type(leagueDrop.list) ~= "table" then
			return
		end
		local allIndex = nil
		for i, entry in ipairs(leagueDrop.list) do
			if type(entry) == "table" and (entry.league == nil or entry.label == "All") then
				allIndex = i
				break
			elseif entry == "All" then
				allIndex = i
				break
			end
		end
		if allIndex then
			leagueDrop.selIndex = allIndex
			if type(importTab.BuildCharacterList) == "function" then
				importTab:BuildCharacterList(nil)
			elseif type(leagueDrop.selFunc) == "function" then
				leagueDrop.selFunc(allIndex, leagueDrop.list[allIndex])
			end
		end
	end

	local function collectCharacters(importTab)
		local out = {}
		local charSelect = importTab.controls and importTab.controls.charSelect
		if type(charSelect) == "table" and type(charSelect.list) == "table" and #charSelect.list > 0 then
			for _, entry in ipairs(charSelect.list) do
				local ch = type(entry) == "table" and (entry.char or entry) or nil
				if type(ch) == "table" and type(ch.name) == "string" and #ch.name > 0 then
					out[#out + 1] = {
						name = ch.name,
						level = tonumber(ch.level) or 0,
						class = tostring(ch.class or ""),
						league = tostring(ch.league or ""),
					}
				end
			end
		elseif type(importTab.lastCharList) == "table" then
			for _, ch in ipairs(importTab.lastCharList) do
				if type(ch) == "table" and type(ch.name) == "string" and #ch.name > 0 then
					out[#out + 1] = {
						name = ch.name,
						level = tonumber(ch.level) or 0,
						class = tostring(ch.class or ""),
						league = tostring(ch.league or ""),
					}
				end
			end
		end
		return makeJsonArray(out)
	end

	local function selectCharacterByExactName(importTab, name)
		local charSelect = importTab.controls and importTab.controls.charSelect
		if type(charSelect) ~= "table" or type(charSelect.list) ~= "table" then
			return false
		end
		for i, entry in ipairs(charSelect.list) do
			if type(entry) == "table" then
				local ch = type(entry.char) == "table" and entry.char or nil
				local entryName = (ch and ch.name) or entry.label
				if entryName == name then
					charSelect.selIndex = i
					return true
				end
			end
		end
		return false
	end

	local function startAuthenticate(build, importTab)
		local btn = importTab.controls and importTab.controls.authenticateButton
		if type(btn) ~= "table" or type(btn.onClick) ~= "function" then
			fail("import_tab_unavailable", build)
			return false
		end
		state.authClicked = true
		setPhase("WAIT_LOGIN")
		local ok = pcall(btn.onClick)
		if not ok then
			fail("auth_failed", build)
			return false
		end
		return true
	end

	local function startDownloadCharacterList(build, importTab)
		if type(importTab.DownloadCharacterList) ~= "function" then
			fail("import_tab_unavailable", build)
			return false
		end
		setPhase("WAIT_CHAR_LIST")
		local ok = pcall(importTab.DownloadCharacterList, importTab)
		if not ok then
			fail("character_list_failed", build)
			return false
		end
		return true
	end

	-- The character service can leave the campaign rewards out of `quest_stats`. PoB2 then switches every
	-- reward off, which drops up to 100 Spirit and a lot of resistance and life. When no reward line was
	-- sent, switch on the fixed rewards the character's level says are done, and name the choice rewards.
	local function fillMissingQuestRewards(build, charData)
		local configTab = build.configTab
		local rewards = type(data) == "table" and data.questRewards
		local level = tonumber(charData.level)
		if type(configTab) ~= "table" or type(configTab.input) ~= "table" or type(rewards) ~= "table" or not level then
			return nil
		end
		local passives = type(charData.passives) == "table" and charData.passives or {}
		for _, line in ipairs(type(passives.quest_stats) == "table" and passives.quest_stats or {}) do
			if not tostring(line):lower():find("broken boss faces", 1, true) then
				return nil
			end
		end
		local assumed, unknown = makeJsonArray({}), makeJsonArray({})
		for _, quest in ipairs(rewards) do
			if quest.useConfig == true and level >= (tonumber(quest.AreaLevel) or 100) + 3 then
				local label = quest.Area .. " (" .. quest.Info .. ")"
				if quest.Stat then
					configTab.input["quest" .. quest.Description .. quest.Area .. quest.Info] = true
					assumed[#assumed + 1] = { quest = label, reward = quest.Stat }
				elseif quest.Options then
					unknown[#unknown + 1] = label
				end
			end
		end
		if #assumed == 0 and #unknown == 0 then
			return nil
		end
		configTab:BuildModList()
		configTab.modFlag = true
		build.buildFlag = true
		return { assumed = assumed, unknown_choices = unknown }
	end

	-- Equipment the character service sent that PoB2 dropped without a word (it has no base for it).
	local function findDroppedItems(build, charData)
		local itemsTab = build.itemsTab
		if type(itemsTab) ~= "table" or type(itemsTab.items) ~= "table" or type(charData.equipment) ~= "table" then
			return nil
		end
		local imported = {}
		for _, item in pairs(itemsTab.items) do
			if item.uniqueID then imported[item.uniqueID] = true end
		end
		local dropped = makeJsonArray({})
		for _, item in ipairs(charData.equipment) do
			if item.id and not imported[item.id] and item.inventoryId ~= "Chakra" then
				local mods = makeJsonArray({})
				for _, field in ipairs({ "implicitMods", "enchantMods", "runeMods", "fracturedMods", "explicitMods", "desecratedMods" }) do
					for _, line in ipairs(type(item[field]) == "table" and item[field] or {}) do
						local text = type(line) == "table" and line.description or line
						if type(text) == "string" then mods[#mods + 1] = text end
					end
				end
				for _, skill in ipairs(type(item.grantedSkills) == "table" and item.grantedSkills or {}) do
					local values = skill.values and skill.values[1] and skill.values[1][1]
					mods[#mods + 1] = tostring(skill.name or "Grants Skill") .. (values and ": " .. tostring(values) or "")
				end
				dropped[#dropped + 1] = {
					slot = tostring(item.inventoryId or ""),
					name = tostring(item.name or ""),
					base = tostring(item.typeLine or item.baseType or ""),
					mods = mods,
				}
			end
		end
		return #dropped > 0 and dropped or nil
	end

	-- Nodes the character has that the current tree does not (or that PoB2 could not allocate) are left out silently.
	local function findDroppedPassives(build, charData)
		local passives, spec = charData.passives, build.spec
		if type(passives) ~= "table" or type(spec) ~= "table" or type(spec.allocNodes) ~= "table" then
			return nil
		end
		local sent, missing, gone, ids = 0, 0, 0, {}
		local function check(id)
			id = tonumber(id)
			if not id then return end
			sent = sent + 1
			if not spec.allocNodes[id] then
				missing = missing + 1
				if not (spec.nodes and spec.nodes[id]) then gone = gone + 1 end
				ids[#ids + 1] = id
			end
		end
		for _, id in ipairs(type(passives.hashes) == "table" and passives.hashes or {}) do check(id) end
		for _, ids in pairs(type(passives.specialisations) == "table" and passives.specialisations or {}) do
			for _, id in ipairs(type(ids) == "table" and ids or {}) do check(id) end
		end
		return missing > 0 and { sent = sent, missing = missing, not_in_tree = gone, ids = ids } or nil
	end

	-- A weapon worn in both sets is sent once, so the other set arrives with an off hand and no main hand. Its attacks
	-- would show close to no damage and PoB2 would assign them to the wrong set. Send the weapon for both sets.
	local function shareMainHand(charData)
		if type(charData.equipment) ~= "table" then
			return nil
		end
		local sent = {}
		for _, item in ipairs(charData.equipment) do
			if item.inventoryId then sent[item.inventoryId] = item end
		end
		local empty = makeJsonArray({})
		for set, slots in ipairs({ { "Weapon", "Offhand", "Weapon2" }, { "Weapon2", "Offhand2", "Weapon" } }) do
			if sent[slots[2]] and not sent[slots[1]] then
				local other = sent[slots[3]]
				if other then
					local shared = {}
					for key, value in pairs(other) do shared[key] = value end
					shared.inventoryId = slots[1]
					charData.equipment[#charData.equipment + 1] = shared
				end
				empty[#empty + 1] = { set = set, filled = other ~= nil }
			end
		end
		return #empty > 0 and empty or nil
	end

	-- The game's tree can hold a node PoB2's lacks, and PoB2 then drops every passive beyond it as unconnected: for one
	-- character 80 of 152. While the tree is rebuilt, the passives the game sent are kept. lua_shims.py has the same code.
	local function keepGamePassives()
		local class = common.classes.PassiveSpec
		if not class or class.tcKeepInstalled then return end
		class.tcKeepInstalled = true
		local buildPaths, dealloc = class.BuildAllDependsAndPaths, class.DeallocSingleNode
		function class:DeallocSingleNode(node)
			local keep = self.tcBuilding and node and not node.variantRequirement and not node.ascendancyName
				and ((self.tcKeep or {})[node.id] or (TC_KEEP_NODES or {})[node.id])
			if keep then return end
			return dealloc(self, node)
		end
		function class:BuildAllDependsAndPaths(...)
			self.tcBuilding = true
			local ok, err = pcall(buildPaths, self, ...)
			self.tcBuilding = nil
			if not ok then error(err, 0) end
		end
	end

	local function sentPassives(charData)
		local ids, passives = {}, charData.passives
		if type(passives) ~= "table" then return ids end
		for _, id in ipairs(type(passives.hashes) == "table" and passives.hashes or {}) do
			if tonumber(id) then ids[tonumber(id)] = true end
		end
		for _, list in pairs(type(passives.specialisations) == "table" and passives.specialisations or {}) do
			for _, id in ipairs(type(list) == "table" and list or {}) do
				if tonumber(id) then ids[tonumber(id)] = true end
			end
		end
		return ids
	end

	local function handleCharacterData(build, importTab)
		local charData = state.characterData
		if type(charData) ~= "table" then
			fail("character_download_failed", build)
			return
		end
		pcall(keepGamePassives)
		TC_KEEP_NODES = sentPassives(charData)
		local okTree = pcall(importTab.ImportPassiveTreeAndJewels, importTab, charData)
		if not okTree then
			fail("character_import_failed", build)
			return
		end
		local okCalcs = pcall(build.calcsTab.BuildOutput, build.calcsTab)
		if not okCalcs then
			fail("character_import_failed", build)
			return
		end
		local notes = {}
		local okHands, hands = pcall(shareMainHand, charData)
		notes.empty_main_hands = okHands and hands or nil
		local okItems = pcall(importTab.ImportItemsAndSkills, importTab, charData)
		if not okItems then
			fail("character_import_failed", build)
			return
		end
		local okQuests, quests = pcall(fillMissingQuestRewards, build, charData)
		notes.quest_rewards = okQuests and quests or nil
		local okDropped, dropped = pcall(findDroppedItems, build, charData)
		notes.dropped_items = okDropped and dropped or nil
		local okPassives, passives = pcall(findDroppedPassives, build, charData)
		notes.dropped_passives = okPassives and passives or nil
		-- From here on only the passives PoB2 cannot connect stay protected, as in the worker after it loads the build.
		local unconnected = {}
		local spec = build.spec
		if type(spec) == "table" and type(spec.allocNodes) == "table" then
			spec.tcKeep = {}
			for id, node in pairs(spec.allocNodes) do
				if TC_KEEP_NODES and TC_KEEP_NODES[id] and not node.connectedToStart and not node.ascendancyName and node.type ~= "ClassStart" and node.type ~= "AscendClassStart" then
					unconnected[#unconnected + 1] = id
					spec.tcKeep[id] = true
				end
			end
		end
		TC_KEEP_NODES = nil
		table.sort(unconnected)
		notes.unconnected_passives = #unconnected > 0 and #unconnected or nil
		local okSave, xmlText = pcall(build.SaveDB, build, "code")
		if not okSave or type(xmlText) ~= "string" or #xmlText == 0 then
			fail("save_build_failed", build)
			return
		end
		if #unconnected > 0 then
			-- The worker keeps exactly these passives unlinked when it loads the build (tc_load_xml in lua_shims.py).
			local decl = xmlText:match("^<%?xml.-%?>\r?\n?") or ""
			local index = (build.treeTab and build.treeTab.activeSpec) or 1
			xmlText = decl .. "<!-- tc-keep-unlinked " .. index .. ":" .. table.concat(unconnected, ",") .. " -->\n" .. xmlText:sub(#decl + 1)
		end
		if not writeFile(BUILD_FILE, xmlText) then
			fail("save_build_failed", build)
			return
		end
		finish({
			ok = true,
			characters = state.characters or makeJsonArray({}),
			import_notes = next(notes) and notes or nil,
		}, build)
	end

	local function handleSelectChar(build, importTab)
		local okLeagues = pcall(selectAllLeagues, importTab)
		if not okLeagues then
			fail("character_list_failed", build)
			return
		end

		local characters = collectCharacters(importTab)
		if action == "list" or action == "login" then
			finish({ ok = true, characters = characters }, build)
			return
		end

		if type(importTab.DownloadCharacter) ~= "function"
			or type(importTab.ImportPassiveTreeAndJewels) ~= "function"
			or type(importTab.ImportItemsAndSkills) ~= "function"
			or type(build.calcsTab) ~= "table"
			or type(build.calcsTab.BuildOutput) ~= "function"
			or type(build.SaveDB) ~= "function"
		then
			fail("import_tab_unavailable", build)
			return
		end

		state.characters = characters
		if not selectCharacterByExactName(importTab, targetCharacter) then
			fail("character_not_found", build)
			return
		end

		state.characterCallbackCalled = false
		state.characterData = nil
		setPhase("WAIT_CHARACTER_DATA")

		local okDl = pcall(importTab.DownloadCharacter, importTab, function(charData)
			if not state.characterCallbackCalled then
				state.characterCallbackCalled = true
				state.characterData = charData
			end
		end)
		if not okDl then
			fail("character_download_failed", build)
			return
		end
		if state.characterCallbackCalled then
			handleCharacterData(build, importTab)
		end
	end

	local function handleCharListNonSelect(build, importTab, mode, statusLower)
		if mode == "AUTHENTICATION" or (mode == "GETSESSIONID" and statusLower:find("sign%-in", 1)) then
			if action == "login" and not state.authClicked then
				startAuthenticate(build, importTab)
				return
			end
			fail("sign_in_required", build)
			return
		end
		if mode == "GETSESSIONID" and statusLower:find("private", 1, true) then
			fail("profile_private", build)
			return
		end
		if mode == "GETACCOUNTNAME" then
			if statusLower:find("no characters", 1, true) then
				if action == "refresh" then
					fail("character_not_found", build)
				else
					finish({ ok = true, characters = makeJsonArray({}) }, build)
				end
				return
			end
			if statusLower:find("too fast", 1, true) or statusLower:find("429", 1, true) then
				fail("rate_limited", build)
				return
			end
		end
		fail("character_list_failed", build)
	end

	local function step(launchObj)
		if state.phaseStart == nil then
			state.phaseStart = nowSeconds()
			if initialError then
				fail(initialError, nil)
				return
			end
		end

		if launchObj.promptMsg ~= nil then
			fail("pob_error", getCurrentBuild(launchObj))
			return
		end

		if state.phase == "INIT" then
			if nowSeconds() - state.phaseStart > INIT_TIMEOUT_SEC then
				fail("init_timeout", getCurrentBuild(launchObj))
				return
			end

			local mainObj = launchObj.main
			if type(mainObj) ~= "table" then
				return
			end
			if mainObj.newMode ~= nil then
				return
			end
			if mainObj.mode ~= "BUILD" then
				if not state.requestedBlankBuild and type(mainObj.SetMode) == "function" then
					state.requestedBlankBuild = true
					mainObj:SetMode("BUILD", false, "Unnamed build")
				end
				return
			end

			local build = getCurrentBuild(launchObj)
			if not build then
				return
			end

			local hasNonBlankFile = build.dbFileName ~= nil and build.dbFileName ~= false and build.dbFileName ~= ""
			local hasAllocNodes = false
			if type(build.spec) == "table" and type(build.spec.CountAllocNodes) == "function" then
				local okNodes, count = pcall(build.spec.CountAllocNodes, build.spec)
				if okNodes and type(count) == "number" and count > 0 then
					hasAllocNodes = true
				end
			end
			if hasNonBlankFile or hasAllocNodes then
				if not state.requestedBlankBuild and type(mainObj.SetMode) == "function" then
					state.requestedBlankBuild = true
					mainObj:SetMode("BUILD", false, "Unnamed build")
				end
				return
			end

			if (type(mainObj.uniqueDB) == "table" and mainObj.uniqueDB.loading)
				or (type(mainObj.rareDB) == "table" and mainObj.rareDB.loading)
			then
				return
			end

			local importTab = build.importTab
			if type(importTab) ~= "table"
				or type(importTab.controls) ~= "table"
				or type(importTab.charImportMode) ~= "string"
			then
				fail("import_tab_unavailable", build)
				return
			end

			setPhase("WAIT_AUTH_SETTLE")
		end

		local build = getCurrentBuild(launchObj)
		local importTab = build and build.importTab
		if type(importTab) ~= "table"
			or type(importTab.controls) ~= "table"
			or type(importTab.charImportMode) ~= "string"
		then
			fail("import_tab_unavailable", build)
			return
		end

		if state.phase == "WAIT_AUTH_SETTLE" then
			if importTab.charImportMode == "AUTHENTICATION" and hasPendingDownload(launchObj) then
				if nowSeconds() - state.phaseStart > AUTH_CHECK_TIMEOUT_SEC then
					fail("auth_check_timeout", build)
				end
				return
			end

			local mode = importTab.charImportMode
			local needsAuth = (mode == "AUTHENTICATION" or mode == "GETSESSIONID")

			if action == "probe" then
				finish({ ok = true, sign_in_required = needsAuth }, build)
				return
			end

			if action == "login" then
				if mode == "SELECTCHAR" then
					handleSelectChar(build, importTab)
				elseif mode == "DOWNLOADCHARLIST" then
					setPhase("WAIT_CHAR_LIST")
				elseif needsAuth then
					startAuthenticate(build, importTab)
				else
					startDownloadCharacterList(build, importTab)
				end
				return
			end

			-- list / refresh: never open browser automatically
			if needsAuth then
				fail("sign_in_required", build)
				return
			end
			if mode == "SELECTCHAR" then
				handleSelectChar(build, importTab)
			elseif mode == "DOWNLOADCHARLIST" then
				setPhase("WAIT_CHAR_LIST")
			else
				startDownloadCharacterList(build, importTab)
			end
			return
		end

		if state.phase == "WAIT_LOGIN" then
			local mode = importTab.charImportMode
			local statusLower = getStatusText(importTab):lower()

			if mode == "SELECTCHAR" then
				handleSelectChar(build, importTab)
				return
			end
			if mode == "DOWNLOADCHARLIST" then
				setPhase("WAIT_CHAR_LIST")
				return
			end
			if mode == "GETACCOUNTNAME" then
				if hasPendingDownload(launchObj) then
					if nowSeconds() - state.phaseStart > LOGIN_TIMEOUT_SEC then
						fail("auth_timeout", build)
					end
					return
				end
				if statusLower == "authenticated" or statusLower == "" then
					startDownloadCharacterList(build, importTab)
				else
					handleCharListNonSelect(build, importTab, mode, statusLower)
				end
				return
			end
			if mode == "GETSESSIONID" then
				handleCharListNonSelect(build, importTab, mode, statusLower)
				return
			end

			-- Still in AUTHENTICATION
			if hasPendingDownload(launchObj) or statusLower:find("logging in", 1, true) then
				if nowSeconds() - state.phaseStart > LOGIN_TIMEOUT_SEC then
					fail("auth_timeout", build)
				end
				return
			end
			if statusLower:find("timeout", 1, true) then
				fail("auth_timeout", build)
			else
				fail("auth_failed", build)
			end
			return
		end

		if state.phase == "WAIT_CHAR_LIST" then
			local mode = importTab.charImportMode
			local statusLower = getStatusText(importTab):lower()

			if mode == "SELECTCHAR" then
				handleSelectChar(build, importTab)
				return
			end
			if mode == "DOWNLOADCHARLIST" or hasPendingDownload(launchObj) then
				if nowSeconds() - state.phaseStart > FETCH_TIMEOUT_SEC then
					fail("character_list_timeout", build)
				end
				return
			end
			handleCharListNonSelect(build, importTab, mode, statusLower)
			return
		end

		if state.phase == "WAIT_CHARACTER_DATA" then
			if state.characterCallbackCalled then
				handleCharacterData(build, importTab)
				return
			end
			local mode = importTab.charImportMode
			if mode == "IMPORTING" or hasPendingDownload(launchObj) then
				if nowSeconds() - state.phaseStart > FETCH_TIMEOUT_SEC then
					fail("character_download_timeout", build)
				end
				return
			end
			local statusLower = getStatusText(importTab):lower()
			if mode == "AUTHENTICATION" then
				fail("sign_in_required", build)
			elseif statusLower:find("too fast", 1, true) or statusLower:find("429", 1, true) then
				fail("rate_limited", build)
			else
				fail("character_download_failed", build)
			end
			return
		end
	end

	-- Mirror the native portable-mode check before Main can load a profile.
	local origOnInit = launch.OnInit
	function launch:OnInit(...)
		local marker = io.open("installed.cfg", "r")
		if marker then marker:close() end
		local scriptPath = GetScriptPath()
		if marker or self.installedMode or not scriptPath or scriptPath == "" or scriptPath ~= GetRuntimePath() then
			self.main = nil
			return fail("isolation_check_failed")
		end
		return origOnInit(self, ...)
	end

	local origOnFrame = launch.OnFrame
	function launch:OnFrame(...)
		if state.done then return end
		if self.installedMode or (self.main and self.main.userPath ~= GetScriptPath() .. "/") then
			-- Prevent the normal shutdown callback from saving a different profile.
			self.main = nil
			return fail("isolation_check_failed")
		end
		if origOnFrame then
			origOnFrame(self, ...)
		end
		if not state.done then
			local ok = pcall(step, self)
			if not ok then
				fail("addon_internal_error", getCurrentBuild(self))
			end
		end
	end
end

installRefreshAddon()
