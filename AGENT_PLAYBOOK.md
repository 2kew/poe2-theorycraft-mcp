# PoE2 Theorycrafting Agent Playbook (Patch 1.0.0+)

Use this workflow whenever a player asks for an OP build, a crazy interaction, or a pivot guide for an existing character.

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

### A. Fresh Build ("I want an OP Deadeye / Assassin / etc.")
1. Call `get_patch_info` and `get_class_overview(class_name)`.
2. Call `suggest_pivots(class_name, level, budget)` and `find_synergies` / `find_mechanic_loops` / `find_scaling_stacks` to uncover broken multi-axis scaling or closed trigger/charge loops.
3. Spin up two live PoB2 builds (`create_build` -> `clone_build`):
   - **Leveling / Pre-Swap** (campaign-friendly skills, cheap rares, no build-enabling uniques required)
   - **Endgame / Post-Swap** (full interaction loop, optimized passives, uniques, supports)
4. Run `optimize_supports`, `optimize_passives`, and `rank_uniques_for_slot` to squeeze real DPS & EHP per point.
5. Check playability floors via `get_build_stats` **and run `audit_build_feel`** on every stage:
   - `spirit_unreserved >= 0`
   - `fire_res >= 75`, `cold_res >= 75`, `lightning_res >= 75`, positive `chaos_res` (or `chaos_inoculation`)
   - Unmet attribute warnings == `[]`
   - Strong `phys_max_hit` and `total_ehp`
   - Mana / life sustain validated via `simulate_combat_loop` if triggers or high cast rates are used.
6. Publish the standardized interactive guide using `publish_build_guide` (passing `BuildGuideSpec` with stages referencing each live `build_id`). On campaign and early-leveling stages, always populate `leveling_steps` with granular, level-by-level Uncut Skill/Support/Spirit Gem picks (verified against real Uncut Gem Tiers in `data/poe2.db`), socket/link swaps, early passive click order, and vendor checks — while keeping endgame stages concise without `leveling_steps`. This emits a Maxroll-style HTML guide + persistent checklist (`guides/<slug>.html`), verified PoB2 share codes per stage, and a portable `POE2GUIDE1:` agent-to-agent share code (`import_build_guide`).
   - **Early passive routing: damage before attributes.** Route with `find_shortest_passive_path(..., class_name=...)`; among equally short routes it prefers the one with the fewest "+5 to any Attribute" travel nodes (it reports `attribute_travel_nodes`). Only allocate attribute nodes early when `get_build_stats` shows an unmet gem/gear requirement, and name that requirement in the step. (Earlier Shadow guides walked 55342/17248/53960 to Nimble Hands although the Attack Damage chain 42857/7576/33866 is the same 5 points.) Set `allocation_order` on each stage so the tree slider follows the intended click order; it is kept connected automatically.
   - **Campaign supports:** run `optimize_supports(..., progression_profile="act1_end")` (or `max_support_tier`) so recommendations stay within obtainable Uncut Support tiers, and `max_mana_cost` when early mana is tight. The profile tier caps (Act 1 -> T1, Act 2 -> T2, ...) are a campaign convention, not datamined.
   - **How to Play rotations (`how_to_play: {mapping, bossing, tips}`):**
     - **Never waste a rotation step telling players to toggle persistent Spirit auras on** (`Herald of Blood`, `Grim Bargain`, `Wind Dancer`, `Ghost Dance`, `Blasphemy`, etc.) — persistent Spirit reservations are assumed active.
     - **Always identify & explain every active 0-Spirit enabler / maintenance buff** (e.g. `Blood Sacrifice`, `Shroud`, `Bone Offering`, `Infernal Cry`, `Sniper's Mark`, `Charged Staff`, `Tempest Bell`, `Mana Tempest`) in BOTH Mapping and Bossing. Read the skill's exact DB description and explain **why** keeping it up makes the clear loop work (e.g., `Blood Sacrifice` guarantees 100% Bleed on Hit + Presence Corrupted Blood, enabling `Viper's Pledge` bleed-chaining and `Herald of Blood` explosions while mapping).
     - **Always tag `weapon_set` (`Set 1` | `Set 2` | `Both`)** on every `SkillGroupSpec` and every rotation step, matching item-granted skills to the weapon set that holds that item.
     - **Resolve `rotation_warnings` returned by `publish_build_guide`** before finalizing any guide.

### B. Character Pivot ("I already have a Level 93 Shadow, what can I play?")
1. Call `get_class_overview` for that class and `suggest_pivots(class_name, level, budget)`.
2. Present 2–3 distinct high-upside pivots (e.g. Crit/Mark/Remnant vs Poison/Mark vs ES/Evasion/Crit scaling) with key uniques/skills and estimated cost.
3. Build the player's chosen pivot in PoB2, verify stats & sustain, and output a respec + swap guide with a verified PoB2 import code.

### C. PoB2 Blind-Spots, Hypothesis Sandbox & In-Game Verification Loop
- **Never pretend PoB2 models everything.** Run `audit_unparsed_mods(build_id)` before finalizing endgame DPS/EHP so any passive, unique, item modifier, or skill stat PoB2 left unparsed (`node.unknown`/`extra`, `modLine.extra`, or unmapped `skillStatMap`) is flagged explicitly.
- **Separate `[PoB2 Floor]` vs `[Hypothesis]` vs `[In-Game Confirmed]`.** Use `simulate_mechanic_hypothesis` (or `set_custom_mods` in Config) to compute transparent Conservative / Expected / Optimistic ranges for unmodeled loops (e.g. `delayed_reinflict_dot`, `multi_hit_overlap`, `trigger_chain_loop`), or `apply_ledger_overrides` to pull matched ledger findings automatically.
- **2-Minute A/B Verification & Permanent Overrides.** For every unverified interaction, give the player the auto-generated 2-minute in-game A/B test. Once confirmed or busted in-game, persist it via `record_mechanic_finding` with `match_conditions`, `pob_custom_mods`, and/or `sandbox_override` so all future builds automatically model the true Patch 1.0+ game behavior.

### D. When the index is behind a game update
Use the PoB2 revision reported by the index. Mark unsupported skills and interactions as unverified. Do not access the game installation or initiate game-file extraction as part of character refresh or simulation.
