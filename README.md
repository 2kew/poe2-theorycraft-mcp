# PoE2 Theorycraft MCP

**Ask your AI what to fix first on the Path of Exile 2 character you already play.** Give it a saved build, a Path of Building export or a character name. Tell it what feels wrong and what you want to keep.

> My level 80 Ranger keeps dying in early maps. Keep Ice Shot and my bow. I play self-found. What can I fix tonight with the gear I have?

The advisor uses [Path of Building for PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2) (PoB2) on your PC to check the build and test changes on copies. It gives you priorities, the trade-offs behind them and a way to check the result in game. You can also compare builds, simulate a fight or make a leveling guide.

[Setup](#setup-on-windows) · [Load a character](#load-a-character) · [Example guides](https://2kew.github.io/poe2-theorycraft-mcp/) · [Encounter simulations](ENCOUNTERS.md) · [Agent playbook](AGENT_PLAYBOOK.md)

## What to ask

| You want | Say |
|---|---|
| To stop dying | “I die to big physical hits in maps. What can I change for free before I buy anything?” |
| More boss damage | “Keep Falling Thunder. I can attack for one second in four. Which upgrade helps most if I have to dodge?” |
| Enough mana | “My Cyclone runs dry halfway through a boss. Check my supports and show me what I lose if I swap one.” |
| A gear shopping list | “I have 50 exalted total and a limit of 10 per item. Keep my weapon. Compare the best two changes together.” |
| A guide check | “I'm level 85. My guide has level 80 and 92 trees. Compare my actual character with the earlier checkpoint.” |
| A new build | “Make me a self-found Shadow leveling guide with daggers. Show me what to use before I find the final weapon.” |

### What an answer looks like

In one Ice Shot build, replacing **Freeze** with **Mana Leech** left PoB2 damage at **120,876 DPS**. Estimated time to empty a full mana pool during continuous attacks went from **3.0 to 3.7 seconds**. The swap still left a mana deficit and gave up Freeze effects the damage number misses. Before making that trade, check how often you can attack in a real boss fight and how much you rely on freezing packs.

That's why the advisor checks your selected skill, weapon set, attributes, Spirit, enemy and level before ranking changes. When the wrong guide stage is loaded, gear is missing or PoB2 is showing the wrong skill, it can pause the ranking and tell you what to verify. If the guide skips your level, bring your current character for a comparison at the level you actually play.

## Setup on Windows

You need [64-bit Python 3.12 or newer](https://www.python.org/downloads/), [Git](https://git-scm.com/download/win) and an AI app that can run a local [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server. The setup script prints connection instructions for Claude Code, Claude Desktop, Codex and OpenCode.

Run these commands in PowerShell.

```powershell
git clone https://github.com/2kew/poe2-theorycraft-mcp.git
Set-Location poe2-theorycraft-mcp
python scripts/setup.py
```

Setup creates `.venv`, downloads the tested PoB2 revision, builds the local search index and runs a test simulation. It writes `.mcp.json` for Claude Code if the file is absent. Follow the printed instructions for your app, restart it and ask it to check the PoE2 installation with `get_patch_info`.

| If you need to… | Run from the project folder |
|---|---|
| Check the installation | `.\.venv\Scripts\poe2-tc.exe doctor` |
| Show connection settings again | `.\.venv\Scripts\poe2-tc.exe connect` |
| Browse your local guides | `.\.venv\Scripts\poe2-tc.exe ui --open` |

To update, run `git pull --ff-only` followed by `python scripts/setup.py`. Setup resets `vendor/pob2` to the project's tested revision. Keep personal files and edits outside that directory. If your existing `.venv` uses Python 3.11, close the MCP server, move the old environment out of the project and rerun setup with Python 3.12 or newer.

## Load a character

Pick whichever source you already have. The first two options work without signing into your game account through the advisor.

| Source | How to use it |
|---|---|
| **Saved PoB2 build** | Ask the AI to list your saved builds and open one by name. It reads the XML again on each request. Set `POE2_BUILDS_DIR` for a custom Builds folder. |
| **PoB2 export** | Give the AI a share code, a pobb.in link or exported XML. Include your actual level, main skill and what you want to improve. |
| **Character name** | Use the optional Windows integration below. Once connected, ask the AI to refresh your character by exact name. |

If you use PoB2's Character Import screen, load both **Passive Tree and Jewels** and **Items and Skills** before saving. Check the active weapon set and buffs against the game. A Spirit deficit after import can mean missing quest rewards.

<details>
<summary>Connect to a live character through PoB2 (experimental)</summary>

The integration uses PoB2's Character Import controls in a separate portable copy. Your regular PoB2 window can stay open. Use these commands from the project folder, or ask your MCP client to do the same steps.

```powershell
.\.venv\Scripts\poe2-tc.exe pob probe
.\.venv\Scripts\poe2-tc.exe pob login
.\.venv\Scripts\poe2-tc.exe pob list
.\.venv\Scripts\poe2-tc.exe pob refresh "CharacterName"
```

Sign in only if needed. Review the official authorization page in your browser. PoB2 may request profile, league, character and trade permissions and may copy a private link to the clipboard. Never paste that link, passwords, redirect URLs, cookies or tokens into chat. Keep the profile in `%LOCALAPPDATA%\PoE2Theorycraft\PoBPortable` private. You can [review or revoke access](https://www.pathofexile.com/my-account/applications) through your account. Revocation can also affect regular PoB2.

Each refresh is manual. The CLI exits after each command. Use your AI app to keep a build open across several comparisons.

</details>

## Compare changes before spending

- **Start with free fixes.** Check the import, unmet gem requirements, unused passive points and reservations. Say whether you want to keep your gear, weapon, skill or companion. Keeping all gear also excludes new amulet anoints.
- **Set a budget.** Say “no trading” for drops and crafting only. Give total and per-item limits separately. The advisor tracks exalted and divine totals separately, with no assumed exchange rate. Trade links open searches. Check current prices and the cost of the whole set before buying.
- **Ask for a matched comparison.** Test changes on copies at the same level, against the same enemy and with the same buffs. Ask what happens to mana, area, charge generation, survivability and attribute requirements. Individual gains can overlap.
- **Check the fight you play.** A skill's damage while attacking and the damage you sustain through a fight answer different questions. Ask for a comparison with time to dodge, reloads, flask use and setup skills. Some crossbow costs, totem placement rates and conditional effects need an in-game check. See [how encounters are simulated](ENCOUNTERS.md).

PoB2 calculates the build under the settings supplied. The advisor labels estimates and flags figures it cannot verify. Encounter forecasts depend on assumptions about the enemy and your actions. An observed in-game result needs its own evidence.

## Explore builds and make guides

Ask for a leveling route, an endgame build or a change of direction for your current character. Give the class, weapon or skill you want, your budget, available Spirit and how many buttons or weapon sets you are willing to manage.

| Mode | What you get |
|---|---|
| Standard | A quick benchmark to compare against |
| Creative | Several ideas tested in PoB2, including a control build. The default for new guides. |
| Discovery | A wider search for interactions, local mechanic research and prototype comparisons |

A prototype is a starting point. Ask for a full draft with gear and passives before comparing finalists. The advisor can test two changes separately and together, check Ascendancy prerequisites, report unspent points and compare the finished build against the original.

[Example guides](https://2kew.github.io/poe2-theorycraft-mcp/) show skill links, passive progression, gear and what to press on packs or bosses. Validated guides can be saved locally as interactive HTML, Markdown and a shareable guide code. Use `import_build_guide` for guide codes and `import_build` for PoB2 exports. Generated guides and native `.build` exports stay in `guides/` by default. Installing a tree into the game's BuildPlanner folder requires an explicit request.

## For developers and MCP clients

The [agent playbook](AGENT_PLAYBOOK.md) covers the questions, checks and evidence expected for each workflow. These are useful entry points.

| Task | Tools |
|---|---|
| Improve a character | `start_here` with `task="improve_character"`, then `import_build`, `simulate_saved_build` or `refresh_pob_character` |
| Check the baseline | `get_build_stats`, `audit_unparsed_mods`, `audit_build_feel` |
| Compare options | `find_upgrades`, `clone_build`, `optimize_supports`, `optimize_passives`, `review_build` |
| Test a fight | `estimate_rotation_cost`, `simulate_encounter`, `simulate_combat_loop`, `estimate_impale_combo` |
| Explore interactions | `discover_builds`, `investigate_mechanic`, `test_interaction`, `search_discoveries` |
| Create a guide | `draft_stage`, `get_guide_template`, `validate_build_guide`, `publish_build_guide`, `save_in_game_build_file` |

Pass `preferences.find_upgrades` from `start_here` to `find_upgrades` with the imported `build_id`. Read `advice.next_steps` first. If `advice.rankings_held` is present, resolve the reported mismatch before recommending a change. Use `review_build` with `baseline_build_id` to compare the edited copy with the original.

Use `player_limits.total_exalted` and `player_limits.total_divines` for totals. Record purchase amounts in `cost_exalted` or `cost_divines` with an optional `quantity`. Use `budget_exalted` for a per-item search limit. Item-specific requests still need to be checked against each suggestion.

<details>
<summary>Working with damage estimates and conditional mechanics</summary>

For Ice Nova with Frost Bomb, try `get_build_stats(build_id, mapping_skills=["Frost Bomb"], mapping_uptime=0.9)` if nine out of ten uses hit exposed enemies. The mapping estimate weights two PoB2 readings. It excludes time spent casting the bomb or dodging. Account for setup time separately and count the Exposure benefit once.

For a boss, include the entire rotation when checking costs. An Essence Drain comparison can use `active_seconds=1` and `period_seconds=4` for a one-second casting window every four seconds. Compare raw and sustained results at the same pace.

Count Impale extraction per landed hit. A single button press can land several hits. When the tool cannot measure stored damage from a spell's Impales, leave the damage figure out. For an observed rotation, supply `measurement_source="in_game"`, `recorded_seconds`, `total_damage`, matching `dps` and a description in `method`. Blade Vortex needs `starting_impales=0` and Duplicity needs `incoming_hits`. Validation checks arithmetic and conditions. The player still has to verify the observation.

</details>

### Local development

```powershell
python scripts/setup.py --dev
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider tests
.\.venv\Scripts\poe2-tc.exe search gems "Viper Strike"
```

The [configuration](src/poe2_mcp/config.py) pins the tested PoB2 commit. Running `python scripts/sync_pob2.py --branch dev` resets the vendor checkout to upstream development data. `python scripts/build_index.py` rebuilds the index. Set `POE2_TRADE_LEAGUE` to override the league for trade searches.

## Privacy and data sources

The server runs locally and makes no AI provider calls of its own. Your AI app and its configured model can receive character names, equipment, stats and other tool results. A saved build avoids the live login flow. Keep sensitive information out of chat.

The repository includes a mechanics ledger and small lookup files for removed gems, anoints, identifiers, icons and keywords. It excludes the vendor checkout, local database, credentials, personal builds and locally generated guides. Recording a discovery or mechanics finding requires explicit permission. Set `POE2_LEDGER_PATH` outside the repository to keep a separate ledger.

Normal use requires no access to game files. Leave the experimental game-file extractor unused. See [Grinding Gear Games' third-party policy](https://www.pathofexile.com/developer/docs).

[MIT license](LICENSE). This product isn't affiliated with or endorsed by Grinding Gear Games in any way. It is independent of the Path of Building maintainers.
