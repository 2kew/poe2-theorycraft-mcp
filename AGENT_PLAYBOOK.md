# PoE2 Theorycrafting Agent Playbook (Patch 1.0.0+)

Call `start_here` first with the task and any class, weapon, skill or style the player already chose. Carry the returned preferences into ranking, every draft and the guide. A Shadow dagger player wants a Shadow wielding a Dagger. For a big hammer that clears the screen, pass `weapon_type="Two Hand Mace"` and `playstyle="clear"`. Compare how several skills reach packs. Explain what starts a chain and what happens on a lone boss. Respect a named skill even if another ranks higher. When the player leaves the choice open, compare different ways to play from the shortlist.

Keep exports local. Use `install_to_game=true` only on an explicit request to install. Keep hypotheses in the guide. To persist a finding the player asked to save, pass `confirm_write=true`.

Separate uninterrupted damage from what the player can afford to keep casting. Check the mana and life budgets, leech and shield recovery. For a curse, use the measured pre-curse number as ordinary damage and describe when to reapply it. Verify which button consumes Glory and which skills can actually trigger refills.

**Do not wait for the player to notice what is missing.** Most players do not know that a build needs an anoint, that a buff has to be kept up while mapping, or that a damage number leaves something out. Every check below exists because an experienced player once had to point it out.

## 1. Anti-Hallucination Rules (Strict)
- **Never guess PoE1 rules.** PoE2 uses Spirit reservations, tiered support gem families, single-step damage conversion, Meta-gem energy triggers, and Weapon Set passives.
- **Verify every name & stat with tools.** Always query `get_class_overview`, `search_gems`, `search_uniques`, and `search_passives` before naming items, ascendancy notables, or keystones.
- **Never quote fake DPS or EHP.** Build the character live via `create_build` / `equip_item` / `set_skill_setup` / `modify_passives` and cite only numbers observed from `get_build_stats` or `optimize_*`.
- **Check the Mechanics Ledger.** Call `query_mechanics_ledger` first, and whenever an interaction relies on triggers, shotgunning, AoE overlaps, or internal cooldowns, state what PoB2 proved mathematically vs what needs a quick in-game confirmation.

## 2. Theorycrafting Workflow

### Refreshing a player's character

When asked to refresh a live character, use `refresh_pob_character` with the chosen name. Use `list_pob_characters` if the name is unclear. If sign-in is required, prompt the user to authorize via `pob_login` and let PoB handle the browser interaction. Never ask for keys, cookies or callback URLs. Retry the original request after sign-in. Only start a login at the user's request.

Keep the returned build ID as the baseline and clone it for changes. Verify the active weapon set, primary skill, reservations and unparsed modifiers. Report the source and time. If a refresh fails, identify the error. A local save from `simulate_saved_build` is a separate, potentially older snapshot. Never silently substitute it for fresh character data.

If a live import reports negative Spirit, check PoB's quest reward settings before recommending a gear or aura change. PoB can import the Spirit rewards for King In The Mists, Ignagduk and Lythara as unchecked. Test confirmed rewards on a clone. Label unconfirmed rewards as assumptions and keep the raw result available for comparison.

### Improving a character ("what should I upgrade?")

1. `refresh_pob_character`, or `import_build` for a code or link. Mention `import_warnings` first.
2. `find_upgrades(build_id, goal, budget_exalted)`. It measures realistic replacements for every worn rare, every possible anoint, supports and reachable passives, and lists unused slots and unmet requirements in `fix_first`. On an Impale build it measures the whole combo.
3. Check surprising gains on a `clone_build`. Put the top changes together there, because the gains do not add up exactly.
4. Answer with free fixes first, then three to five upgrades (gain, what to look for, trade link), then what is already good.

### A. Fresh Build ("I want an OP Deadeye / Assassin / etc.")
1. Call `get_patch_info` and `get_class_overview(class_name)`.
2. Follow `start_here`. For quick standard requests, use `rank_main_skills`. For creative (default) or discovery requests, pass the returned preferences to `discover_builds` before choosing a skill. Preserve every player choice. If a skill is locked, compare different ways to enable it. A later unlock needs an earlier compatible starter.
   - Check `search_discoveries` for failed attempts and patch differences. For deeper work, use `investigate_mechanic`. If the host and player allow delegation, distribute the four independent research briefs in parallel. Otherwise use their index results locally. The optimizer and skeptic follow after merging the evidence.
   - Read the actual source lines. Trace what produces each required state, who gets it, what consumes it, and what happens on a lone boss. Confirm trigger restrictions, cost, cooldown, weapon sets and any rare drops. A tag match only gives a lead.
   - The first concept is the control. Use the other prototypes to pick a distinct alternative. Pass each finalist?s `draft_args` to `draft_stage` with its `discovery_factors` intact. Try both on equal budgets and check required drops separately. Only the exact factors and links in a test were measured. Include passive travel costs and recheck prerequisites on the completed tree.
   - Use `test_interaction` on a full build for pivotal claims. Omit factors for their schema. Compare the baseline, each factor, both, the reverse order and the best sustainable result. Separate independent gains from extra interaction effects. Check trigger cadence with `simulate_combat_loop`. For missing effects, give a short in-game test and what would disprove the idea. Explain one rejected alternative.
   - Only at the player's request, preview `record_discovery` and then set `confirm_write=true` for an approved record. Do not install game files as part of research.
3. Spin up two live PoB2 builds (`create_build` -> `clone_build`):
   - **Leveling / Pre-Swap** (campaign-friendly skills, cheap rares, no build-enabling uniques required)
   - **Endgame / Post-Swap** (full interaction loop, optimized passives, uniques, supports)
   - For an endgame guide, make a ladder: `early_maps` with cheap gear, `endgame` with an ordinary budget, `pinnacle` with the best items. Do not publish only the most expensive version.
4. Start from a measured base instead of inventing one. `rank_main_skills` shows which skills are strong at a level. `draft_stage` then builds a whole stage (weapon, supports, tree, aura, runes, gear, flasks, anoint) and returns the filled-in `guide_stage`; call it again with `from_build_id` and a higher level or price for the next stage. `equip_realistic_gear` and `spend_passive_points` do the single parts. Then run `optimize_supports`, `optimize_passives`, and `rank_uniques_for_slot`, then `find_upgrades` on every endgame stage, and apply what it finds. Publishing repeats the gear and anoint part and lists weak points in `improve_before_publishing`.
5. Check playability floors via `get_build_stats` **and run `audit_build_feel`** on every stage:
   - `spirit_unreserved >= 0`
   - `fire_res >= 75`, `cold_res >= 75`, `lightning_res >= 75`, positive `chaos_res` (or `chaos_inoculation`)
   - Unmet attribute warnings == `[]`
   - Strong `phys_max_hit` and `total_ehp`
   - Mana / life sustain validated via `simulate_combat_loop` if triggers or high cast rates are used.
6. Publish the standardized interactive guide using `publish_build_guide` (passing `BuildGuideSpec` with stages referencing each live `build_id`). On campaign and early-leveling stages, always populate `leveling_steps` with granular, level-by-level Uncut Skill/Support/Spirit Gem picks (verified against real Uncut Gem Tiers in `data/poe2.db`), socket/link swaps, early passive click order, and vendor checks — while keeping endgame stages concise without `leveling_steps`. This emits an interactive HTML guide + persistent checklist (`guides/<slug>.html`), verified PoB2 share codes per stage, and a portable `POE2GUIDE1:` agent-to-agent share code (`import_build_guide`).
   - **Publishing workflow:** call `get_guide_template` (`leveling` or `endgame`), fill in every `<replace: ...>` marker, then run `validate_build_guide` until `ok` is true. It writes nothing. `publish_build_guide` runs the same checks and refuses definite errors with `repair_steps`. Warnings do not block, but they appear in the published guide, so fix or explain them.
   - **Label every damage number (`damage_profiles`).** `ordinary` has no temporary buffs, `buffed` has the listed conditions on, and `rotation` is averaged over the real button sequence. Each needs `dps`, `skill`, `variant`, `enemy`, `assumptions` and `method`. Endgame stages need all three. When a figure is unknown, use `dps: null` and say so in `method` (for example "not modeled in PoB2"). Never use 0.
   - **Explain upkeep (`mechanic_upkeep`).** For each condition the damage depends on, give the `mechanic`, its `source`, the player's `action` and `when`.
   - **Leveling steps state what the player has at the start of the step.** Set `gem_levels` (`{"Entangle": 8}`) and `gear_bases` so level requirements can be checked.
   - **Unobtainable gear:** `equip_item` refuses impossible rolls, too many affixes and mods the base cannot have; `item_validation` says what the limits are. Pass `simulation_only=True` to test such gear anyway. To publish such a stage, set `simulation_only: true`. The guide is then marked as hypothetical.
   - **Passives that offer a choice** (Lessons in War, Brew Concoction, The Grand Heist and others) use their first option unless you set `modify_passives(passive_choices={"Lessons in War": "Brinerot"})`. State the pick in the guide.
   - **`stage_type`** must be `campaign_early`, `campaign_late`, `early_maps`, `endgame` or `pinnacle`.
   - **Core buttons:** add `"optional": true` to rotation steps for movement or situational skills. The comfort score counts the others. Use `"stages": ["act2"]` to limit a step to the stages that have the skill.
   - `save_build_guide` writes Markdown without these checks. If you use it as a fallback, say in the guide that it was not validated.
   - **Early passive routing: damage before attributes.** Route with `find_shortest_passive_path(..., class_name=...)`; among equally short routes it prefers the one with the fewest "+5 to any Attribute" travel nodes (it reports `attribute_travel_nodes`). Only allocate attribute nodes early when `get_build_stats` shows an unmet gem/gear requirement, and name that requirement in the step. (Earlier Shadow guides walked 55342/17248/53960 to Nimble Hands although the Attack Damage chain 42857/7576/33866 is the same 5 points.) Set `allocation_order` on each stage so the tree slider follows the intended click order; it is kept connected automatically.
   - **Campaign supports:** run `optimize_supports(..., progression_profile="act1_end")` (or `max_support_tier`) so recommendations stay within obtainable Uncut Support tiers, and `max_mana_cost` when early mana is tight. The profile tier caps (Act 1 -> T1, Act 2 -> T2, ...) are a campaign convention, not datamined.
   - **How to Play rotations (`how_to_play: {mapping, bossing, tips}`):**
     - **Never waste a rotation step telling players to toggle persistent Spirit auras on** (`Herald of Blood`, `Grim Bargain`, `Wind Dancer`, `Ghost Dance`, `Blasphemy`, etc.) — persistent Spirit reservations are assumed active.
     - **Always identify & explain every active 0-Spirit enabler / maintenance buff** (e.g. `Blood Sacrifice`, `Shroud`, `Bone Offering`, `Infernal Cry`, `Sniper's Mark`, `Charged Staff`, `Tempest Bell`, `Mana Tempest`) in BOTH Mapping and Bossing. Read the skill's exact DB description and explain **why** keeping it up makes the clear loop work (e.g., `Blood Sacrifice` guarantees 100% Bleed on Hit + Presence Corrupted Blood, enabling `Viper's Pledge` bleed-chaining and `Herald of Blood` explosions while mapping).
     - **Trade links are made for you.** Publishing measures what each stat is worth on the build and gives every item a weighted trade search. Leave `trade_url` empty unless you need a special search. Players must be logged in to the trade site. Links are open before the top-end stage (`pinnacle`, or level 95+): the best items of any base within a budget the player can change. If the player named a budget, set `trade_budget` (exalted per item) on the stage. So name the base to aim for in `target_base` and say what it adds, but do not call it required unless the build fails without it. Top-end links ask for the exact base of weapons with a built-in bonus, at any price.
     - **Publishing checks the build against game data.** It refuses gems the live game has removed (`gem_retired`), granted skills without their item or passive, skills the weapon cannot use, uniques on the wrong base, changed implicits and rune lines the sockets cannot hold.
     - **Passives change with the class.** Node 34168 is Crashing Wave for a Monk and Assassinate for a Shadow, with other stats. Always pass `class_name` to the search tools. Publishing refuses another class's name for a passive you take (`passive_wrong_class_name`).
     - **Match PoB2's defaults to the character.** PoB2 puts the enemy 2 metres away, so set `enemyDistance` to 50 (5 metres) for a ranged build. It also grants every quest reward at any level, so switch off the ones the character has not reached yet.
     - **Supports that block the skill** (Hit and Run, Combo Finisher) are counted in full by PoB2. `optimize_supports` lists them in `usage_limited_supports` instead of ranking them, and stats show `offense.usage_limits`. Do not publish the unblocked figure.
     - **Damage is sustained damage.** `combined_dps` leaves out passives that only work on enemies that are not Poisoned yet. `first_hit_only` holds the higher first-hit figure; never quote it as sustained DPS.
     - **Always tag `weapon_set` (`Set 1` | `Set 2` | `Both`)** on every `SkillGroupSpec` and every rotation step, matching item-granted skills to the weapon set that holds that item.
     - **Damage that is not really per second.** `damage_not_counted.counted_on_every_use` appears for skills charged in stages (Worldcutter) and for variants that use something up (Fire-Infused Comet). PoB2 assumes unlimited charges and no charge-up. Put the damage of one whole cycle in `rotation` and say how long the cycle takes.
     - **Minion skills:** `combined_dps` is the damage of the minions, and `offense.minion` shows how many are counted.
     - **Write for the person playing.** Name the item, level, number or button. Leave out advice that fits any build ("upgrade your gear"). No tool names, stage ids, internal codes or half sentences. For a beginner, explain a game term the first time it appears, and use `campaign_rewards` from the leveling template to say which boss gives what.
     - **Budget the whole rotation, not one skill.** `get_build_stats` shows the cost of the selected skill. Call `estimate_rotation_cost` with every button, including curses and setup skills. It returns the mana and life per round and the shortest round that mana, cooldowns and cast time allow. Do this before you write a `rotation` figure.
     - **Resolve `rotation_warnings` and `validation.warnings`** before finalizing any guide.

### B. Character Pivot ("I already have a Level 93 Shadow, what can I play?")
1. Call `get_class_overview` for that class and `suggest_pivots(class_name, level, budget)`.
2. Present 2–3 distinct high-upside pivots (e.g. Crit/Mark/Remnant vs Poison/Mark vs ES/Evasion/Crit scaling) with key uniques/skills and estimated cost.
3. Build the player's chosen pivot in PoB2, verify stats & sustain, and output a respec + swap guide with a verified PoB2 import code.

### C. PoB2 Blind-Spots, Hypothesis Sandbox & In-Game Verification Loop
- **Read `damage_not_counted` next to every DPS number.** `get_build_stats` lists the damage PoB2 left out, grouped by mechanic. A build whose main plan is in that list (Impale extraction, triggered hits, Ambush) has no meaningful PoB2 DPS until you estimate it.
- **Look rules up, never guess from a name.** `explain_keywords` returns the game's own definition. "Neurotoxin" reads like a Poison, but it deals no damage itself: it paralyses for 5 seconds and the target takes 20% increased Chaos damage. Check `related` terms too: that extracted Impale damage feeds Poison only follows from Impale + Pre-mitigation Damage + Poison together.
- **Answer every gap in the guide.** Each mechanic needs a `damage_gaps` entry: `mechanic` (the exact name from `damage_not_counted`, a note in brackets is fine), `effect`, `handled`, and `counted_in` (`ordinary`, `buffed`, `rotation` or `none`). If you name a figure, also give `adds`: how much of that figure comes from the mechanic (a number or `[low, high]`). Publishing refuses a figure that is only PoB2's own number, that has no number, or that is smaller than what was added to it. A one-use burst goes in `total_damage` with `dps` null. `estimate_impale_combo` returns both values in `guide_numbers`. `validate_build_guide` also returns `compare_with_game_rules`: your text next to the official rule. Read it, because no check can tell whether your explanation is right. "Not modeled" alone is not an answer: say what it does and whether the real damage is higher.
- **Never pretend PoB2 models everything.** For the full raw list run `audit_unparsed_mods(build_id)` before finalizing endgame DPS/EHP so any passive, unique, item modifier, or skill stat PoB2 left unparsed (`node.unknown`/`extra`, `modLine.extra`, or unmapped `skillStatMap`) is flagged explicitly.
- **Separate `[PoB2 Floor]` vs `[Hypothesis]` vs `[In-Game Confirmed]`.** Use `simulate_mechanic_hypothesis` (or `set_custom_mods` in Config; `clear` removes only the group named by `group_title`) to compute transparent Conservative / Expected / Optimistic ranges for unmodeled loops (e.g. `delayed_reinflict_dot`, `multi_hit_overlap`, `trigger_chain_loop`), or `apply_ledger_overrides` to pull matched ledger findings automatically.
- **2-Minute A/B Verification & Permanent Overrides.** For every unverified interaction, give the player the auto-generated 2-minute in-game A/B test. Once confirmed or busted in-game, persist it via `record_mechanic_finding` with `match_conditions`, `pob_custom_mods`, and/or `sandbox_override` so all future builds automatically model the true Patch 1.0+ game behavior.

### D. When the index is behind a game update

An index rebuild scans game text for unusual rules. After updating, use `scan_unusual_modifiers(changed_only=true)` to examine changes in each relevant item and skill family. Check coverage. A missing baseline, unavailable data, or a failed scan cannot establish that nothing changed. Check new restrictions and removed sources before reusing an older experiment.
Use the PoB2 revision reported by the index. Mark unsupported skills and interactions as unverified. Do not access the game installation or initiate game-file extraction as part of character refresh or simulation.
