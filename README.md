# PoE2 Theorycraft MCP

Bring the Path of Exile 2 character you already play. Give your AI a character name or a Path of Building export and tell it where you're struggling.

> My Ranger keeps dying in maps. Keep Lightning Arrow. I don't trade. What can I fix tonight with what I already have?

The advisor checks your setup in [Path of Building for PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2), tests changes on copies and explains what each one gains and gives up. Start with free fixes. If you trade, name a total budget or a limit per item. Trade links are searches, and prices need checking.

The tools run on your PC and work with Claude, Codex, OpenCode or any other app that supports MCP tools.

MIT licensed (see [LICENSE](LICENSE)). This project is independent of Grinding Gear Games and the Path of Building maintainers. This product isn't affiliated with or endorsed by Grinding Gear Games in any way.

## Set up (about 5 minutes, Windows)

You need [Python 3.11 or newer (64-bit)](https://www.python.org/downloads/), [Git](https://git-scm.com/download/win) and an AI app. No AI subscription? [OpenCode](https://opencode.ai) had a free model, DeepSeek V4.1 Flash Free, that finished a three-stage guide in our test in December 2026. It was slow, and free models come and go. Free services may also keep what you send, so leave your own character out of it.

Open PowerShell and run:

```powershell
git clone https://github.com/2kew/poe2-theorycraft-mcp.git
cd poe2-theorycraft-mcp
python scripts/setup.py
```

That downloads everything, tests it, and prints the exact lines to paste into your AI app. Restart the app afterwards.

- Something does not work? Run `.\.venv\Scripts\poe2-tc.exe doctor`. It says what is wrong and how to fix it.
- Need the connection lines again? Run `.\.venv\Scripts\poe2-tc.exe connect`.
- After a game patch, run `git pull` and `python scripts/setup.py` again.

## What to ask

You do not need to know the game well. The AI asks at most three short questions, uses sensible defaults for the rest, and checks the things an experienced player would check.

Already playing a character? Start there. The AI reads it, keeps your skill and class, finds what holds it back, and suggests free fixes before anything you have to buy.

| You want | Say |
|---|---|
| To stop dying | "Why does my character *Name* keep dying, and what fixes it?" |
| More damage | "My character *Name* kills bosses too slowly. What is holding the damage back?" |
| Enough mana | "*Name* runs out of mana in long fights. Fix it without dropping my main skill." |
| Your character improved | "Look at my character *Name* and tell me the best upgrades, cheapest first. I don't trade." |
| A first character | "I'm new to Path of Exile 2. Make me a leveling guide for an easy, safe build." |
| A specific weapon | "I want to play Shadow with daggers. What do I take first and how do I get to maps with gear I find?" |
| A way to play | "I want a big hammer that blows up the screen. Start cheap and show me how to handle bosses." |
| A strong endgame build | "Make me an endgame guide for a Deadeye. I can spend about 50 exalted per item." |
| Something different | "I have a level 90 Monk. What else could I play?" |

For an existing character, expect up to three priorities, the evidence behind each one and a way to check it in game. If the import looks incomplete, verify it before spending currency.

**Test a fight.** Ask the agent to compare a lone boss and a pack with your available mana flask, time to dodge and attack windows. The [encounter guide](ENCOUNTERS.md) explains the simulation assumptions. Real-game accuracy has not been established.

Starting fresh? [Example guides](https://2kew.github.io/poe2-theorycraft-mcp/) show what to press while mapping and on bosses, the passive tree step by step, gear at three budgets and a build file you can follow inside the game.

Guides and exported trees stay in `guides/` by default. Ask for installation explicitly to copy a tree into the game's BuildPlanner folder. Recording a finding in the shared mechanics ledger also requires a separate opt-in.

The resource check estimates how much damage you can keep dealing after your starting pools run out. It counts leech while attacking and excludes flask refills. Ordinary damage for a drafted build excludes manually applied curses. The buffed estimate can include them. A skill with good pack coverage still needs testing in maps.

Refreshing your character by name uses Path of Building's own sign-in on the official website. You can also supply a build export. Never paste a password, cookie or token into a chat.

**How far to trust it.** Damage numbers are Path of Building calculations plus labelled estimates for things it does not model. They are good for comparing two choices and are not a promise of what you will see in the game. Traps are counted once per cooldown, and their poison, ignite and bleed are scaled to match, which is close but not exact. Totems show one totem's damage, with a note that estimates the total when you can place more than one. A weaker AI model can still make mistakes, so use the strongest one you have for a full guide.

## Explore a build idea

Try “I want a Shadow with daggers on gear I find” or “Give me a big hammer that clears packs.” The assistant keeps your class, weapon, skill and playstyle where specified. It can explore several ways to use the same skill.

| Mode | What the assistant compares |
| --- | --- |
| Standard | A quick benchmark with the usual guide checks |
| Creative (default for new guides) | Up to 14 concepts, five PoB2 prototypes including a control, and two finalists |
| Discovery | Up to 20 concepts, five prototypes, three finalists and four independent research searches |

Use `start_here` with `mode` set to `standard`, `creative` or `discovery`. Follow its preferences into `discover_builds`. Ask for the evidence and a reason to reject the most interesting alternative. Narrow requests can produce fewer candidates.

**Check the finished build.** Call `review_build` with the player's limits and the boss target. It imports the export into a temporary session, checks the skill, passive costs and links, and tests same-socket mana fixes. For a player who dodges for three seconds out of four, pass `active_seconds=1` and `period_seconds=4`. Essence Drain estimates include the hit, debuff duration and curse timing. Test repairs on a copy, update the instructions, then check again. Guide validation and strict publication run this review automatically and return it in `second_pass`. For one checkpoint use a plain string such as `covers_only="Level 76 only"`.

**Keep the player's limits.** A request like “I'm level 72, I have 100 Spirit and I can manage two buttons” can travel through the tools as `player_limits={"level":72,"spirit":100,"max_buttons":2}`. The guide needs a measured checkpoint at that level. The Spirit limit applies to reservations even when the proposed gear supplies more. You can also set `no_swap`, `no_uniques`, `no_minions` (or `no_pets`), `no_totems`, `self_found` and `total_exalted`. Record each stage's estimated purchases with `item`, `cost_exalted` and optional `quantity`. A trade search price applies to one item. A list with missing prices cannot establish affordability.

**Count what you can keep up.** For Ice Nova with Frost Bomb, try `get_build_stats(build_id, mapping_skills=["Frost Bomb"], mapping_uptime=0.9)` if nine out of ten main-skill uses hit exposed enemies. The setup check measures the skill with and without the bomb on separate copies. The mapping estimate weights those two readings against normal enemies. It assumes the coverage you supplied and excludes time spent casting the bomb or dodging. Keep the same fields on the guide stage and describe the pack rotation. Never add the measured Exposure gain a second time. For bosses, use the boss profile and account for setup time separately.

**Compare the selected attack.** Impale estimates use the selected skill variants and weapon sets. Standard Ethereal Knives and the version thrown from Stealth are separate cases. Blade Vortex extracts on a timer, so a single hit cannot establish how much a ten-second opener deals from zero stacks.

For Blade Vortex or Duplicity, leave ordinary and buffed DPS blank. To report an observed rotation, use `measurement_source="in_game"` and supply `recorded_seconds`, `total_damage`, matching `dps` and a description of the measurement in `method`. Blade Vortex requires `starting_impales=0`. Duplicity requires the observed `incoming_hits` count. The tool checks the arithmetic and starting conditions. It cannot verify a player's recording or guarantee the result will repeat.

Pass each finalist's `draft_args` to `draft_stage` intact. The optional `discovery_factors` keep up to two defining supports, unique items or passive selections in the full build. If a setup cannot be retained, the draft reports the problem. Check the cost of required drops separately from the budget for rare items. A trigger or secondary skill that needs manual testing remains a hypothesis. An equipped item alone does not establish uptime for charges or other conditional effects.

**Read the numbers separately.** Discovery scores prioritize ideas worth testing. A prototype uses a typical weapon with no developed passive tree. Its damage can be limited by the empty character's attributes and mana. Compare complete `draft_stage` builds on the same budget before making a purchase. If a proposed setup fails during optimization, discovery tries the next prototype. A `finalist_shortfall` means it ran out of distinct alternatives.

**Is the second change worth it?** `test_interaction` tries each change alone and both together on disposable copies. Its `comparison` identifies the strongest simpler option among the original build, A alone and B alone. Read `raw` and `sustained` separately. The latter can be missing when resource costs do not predict damage. An improvement over one change can still be consistent with independent multipliers. Check `hit_losses_vs_baseline` against the original build and `hit_losses_vs_simpler` against the stronger alternative for that metric and resolve any `issues` before spending currency.

Follow `setup_requirement` when present. For Duplicity, estimate damage per retaliation and how often enemies actually hit you. For Blade Vortex, specify how the enemy gets Impales before counting Extraction damage. Neither gate prevents you from exploring that skill.

**Research stays local.** `investigate_mechanic` runs four index searches for related mechanics, uniques, scaling and triggers. Hosts with permission to delegate can split the briefs between researchers. The server makes no AI provider calls. `scan_unusual_modifiers` includes source lines and can filter for changes since the previous index build. The first scan establishes a baseline. Older indexes can be searched without a rebuild.

Use `search_discoveries` to look up past experiments, including failed ones. Call `record_discovery` with no arguments for the schema or with a record to preview it. Saving takes explicit permission and `confirm_write=true`. Different patches have separate entries. A PoB2 result needs an in-game reproduction before it can be called confirmed.

## What it can do

- Search gems, item bases, uniques, ascendancies and passives in a local index.
- Import or create a build, and measure supports, items, anoints and passives under the same conditions.
- Find the best upgrades for a character or build by trying them.
- List the damage that Path of Building leaves out, and estimate part of it.
- Publish an interactive guide after checking it for impossible items, removed gems, wrong levels, weak gear and missing explanations.

## Read your own character

The Windows integration uses an **experimental PoB2 add-on**. It runs PoB2's own Character Import controls in an isolated portable copy. Your normal PoB window can stay open. The add-on depends on PoB2's own screens, so keep the PoB2 revision that setup installs (see For developers below).

1. Run `poe2-tc pob probe` to check the portable copy. The first run prepares its files.
2. Run `poe2-tc pob login` when sign-in is required. Review the permissions in the browser and approve only if you want to connect this PoB session. Never paste a password, redirect URL, session cookie or token into chat.
3. Run `poe2-tc pob list` and choose an exact character name.
4. Run `poe2-tc pob refresh "CharacterName"` after changing gear or passives. Each request imports a fresh build. There is no scheduled polling.

The commands above assume an activated virtual environment. Alternatively use `.\.venv\Scripts\poe2-tc.exe` in place of `poe2-tc`.

In an MCP client, ask the assistant to refresh your chosen character, check warnings, and compare upgrades using the returned build ID. Use `pob_status`, `pob_login`, `list_pob_characters` and `refresh_pob_character`. The CLI is a one-shot process. Use MCP to run several experiments on the same in-memory build.

**What stays local.** The separate PoB profile under `%LOCALAPPDATA%\PoE2Theorycraft\PoBPortable` manages its own login. PoB can request profile, league, character and trade permissions as part of its built-in flow. The add-on only requests lists and character imports. PoB may copy its authorization link to your clipboard. Keep that link and the portable directory private. You can [review and revoke authorizations](https://www.pathofexile.com/my-account/applications) in your Path of Exile account. Review the app name before revoking access because this can also affect regular PoB.

**What the client sees.** Listing characters returns names and summary information. A simulation can return skills, equipment, character stats and warnings to the MCP client and its configured model. Importing a character does not reproduce every toggle, quest reward, reservation or enemy setting. Check warnings and weapon sets before comparing results.

If PoB reports negative Spirit after a refresh, compare its quest reward settings with your in-game progress. The import can leave Spirit rewards unchecked. Test changes on a clone to preserve the imported build.

### Use a saved build instead

PoB2's **Import/Export → Character Import** lets you load **Passive Tree and Jewels** and **Items and Skills**. Save the build in your usual PoB2 window. Run `poe2-tc saves` and `poe2-tc simulate-save "BuildName"` or use `list_saved_builds` and `simulate_saved_build`. These commands reread the local XML on every request. The modification time tells you which snapshot was used. Set `POE2_BUILDS_DIR` for a custom Builds folder.

## Check whether a build survives a hit

Try asking **“Draft Charged Slash for a level 88 Duelist, Master at Arms, on a medium budget. Continue it to 95 on an expensive budget. Show the biggest physical hit I can take, damage and mana per second at each step.”**

For a level 80+ attack draft that misses its stage's single-hit target, `draft_stage` can try a Life and Energy Shield setup on a copy. It keeps the weapons and skips builds with retained uniques. The alternative needs enough mana for the first attack and enough recovery to keep attacking, capped elemental resistances, and the stage's minimum damage and hit limits. The budgets describe item rolls. Check trade prices before buying.

When the alternative passes, `defensive_swap` shows both sets of PoB2 numbers. Compare evasion as well as damage. The hit limit assumes a full shield and mana pool. Patient Barrier delays recharge, so a second hit can be lethal. Mana figures cover repeated uses of the main skill. Leave extra for curses and other active skills.

## For developers

`python scripts/setup.py --dev` also installs the test tools.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\poe2-tc.exe search gems "Viper Strike"
.\.venv\Scripts\poe2-tc.exe ui --open
```

Setup installs the Path of Building revision this version was tested with (`TESTED_POB2_COMMIT` in `src/poe2_mcp/config.py`). `scripts/sync_pob2.py --branch dev` takes the newest upstream data instead. Both **hard-reset `vendor/pob2`**, so keep nothing of your own in there. `scripts/build_index.py` rebuilds the index from what is installed. `POE2_TRADE_LEAGUE` overrides the league used in trade links.

See the [agent playbook](AGENT_PLAYBOOK.md) for how the AI is told to work.

## Privacy and data sources

The repository excludes the vendor checkout, game data dumps, the database, player builds, credentials and generated guides. The example guide generators and a mechanics ledger are included. Keep personal findings separate by setting `POE2_LEDGER_PATH` outside this repository.

The normal workflow needs only PoB2 and the small lookup files in this repository: names of removed gems, anoint recipes, ids, icon names and keyword texts. Nobody has to touch their game files. The experimental local game-file extractor is separate from this workflow. GGG's [third-party policy](https://www.pathofexile.com/developer/docs) restricts interaction with game files. Leave extraction unused. No game files or extraction tools are distributed here.

## Tool reference

- **Start:** `start_here` (which questions, defaults and steps fit a request; `improve_character` for a character you already play), `find_upgrades` (what would improve a build most), `rank_main_skills` (which skills are strong at a level), `draft_stage` (a complete, measured guide stage in one call), `spend_passive_points` and `equip_realistic_gear` (its tree and gear parts on their own)
- **Game Data & Routing:** `get_patch_info`, `get_class_overview`, `search_gems`, `search_uniques`, `search_passives`, `search_bases_and_runes`, `find_shortest_passive_path`
- **Interaction Discovery:** `find_synergies`, `find_mechanic_loops`, `find_scaling_stacks`, `suggest_pivots`
- **Live PoB2 Builder:** `create_build`, `import_build`, `clone_build`, `set_class_and_level`, `modify_passives`, `set_skill_setup`, `equip_item`, `set_config`, `get_build_stats`
- **Optimization, Sim, Feel Scorecard & Guides:** `optimize_supports`, `optimize_passives`, `rank_uniques_for_slot`, `simulate_combat_loop`, `audit_build_feel`, `export_build`, `save_build_guide`, `publish_build_guide`, `import_build_guide`, `list_saved_guides`
- **PoB2 Blind-Spot Auditing, Hypothesis Sandbox & Ledger Overrides:** `audit_unparsed_mods`, `set_custom_mods`, `simulate_mechanic_hypothesis`, `apply_ledger_overrides`, `query_mechanics_ledger`, `record_mechanic_finding`
- **Local Steam/GGPK Datamining & Proxy Skills:** `datamine_local_client`, `search_datamined_data`, `build_proxy_skill_override`
- **Prompts:** `improve_my_character`, `beginner_leveling_guide`, `theorycraft_op_build`, `pivot_character`, `hunt_broken_interactions`, `write_progression_guide`
- **Resources:** `poe2://playbook`, `poe2://ledger`
