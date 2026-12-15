# PoE2 Theorycraft MCP

Evaluate a Path of Exile 2 build with [Path of Building Community for PoE2](https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2), compare gear and passive routes, and turn a progression plan into an interactive HTML guide. Use the command line or connect a local MCP client over stdio.

This project is independent of Grinding Gear Games and the Path of Building maintainers. This product isn't affiliated with or endorsed by Grinding Gear Games in any way.

## What you can do

- Search gems, item bases, uniques, ascendancies and passives in a local SQLite index.
- Import a PoB2 build, clone it for experiments, and compare support gems, equipment or passive allocations under the same conditions.
- Inspect unparsed modifiers and test hypotheses about triggers, resource costs and ailment overlap. The combat model makes assumptions. Check the reported defaults and verify uncertain interactions in game.
- Generate a guide with skill links, a passive allocation timeline, level checkpoints and PoB2 exports. The sample Shadow guide checks its progression against the worker.

The simulator runs PoB2 in a separate process. Results depend on its version, selected skill, weapon set and configuration. Check the active setup before using DPS figures to buy gear.

## Install on Windows

Use 64-bit Python 3.11 or later, Git and PowerShell. The worker loads the Windows LuaJIT runtime supplied by the upstream PoB2 project. Start in a new folder. These commands use the tested PoB2 revision for the 1.0 tree.

```powershell
git clone https://github.com/2kew/poe2-theorycraft-mcp.git
Set-Location poe2-theorycraft-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
git init vendor/pob2
git -C vendor/pob2 remote add origin https://github.com/PathOfBuildingCommunity/PathOfBuilding-PoE2.git
git -C vendor/pob2 fetch --depth 1 origin ef82a74b73d4c7f732090f71e68efab4ce0e043c
git -C vendor/pob2 checkout --detach FETCH_HEAD
.\.venv\Scripts\python.exe scripts/build_index.py
.\.venv\Scripts\poe2-tc.exe smoke
```

Keep the editable installation in the checkout. Use a dedicated vendor folder. `scripts/sync_pob2.py` fetches the upstream dev branch and **hard-resets the vendor checkout** before rebuilding the index. Use `scripts/build_index.py` alone to rebuild from the existing version.

## Refresh a character on demand

The Windows integration uses an **experimental PoB2 add-on**. It runs PoB2's own Character Import controls in an isolated portable copy. Your normal PoB window can stay open. The add-on depends on the upstream UI implementation, so use the tested revision above.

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

## Try the guide and tests

```powershell
.\.venv\Scripts\poe2-tc.exe search gems "Viper Strike"
.\.venv\Scripts\python.exe scripts/build_dagger_guide.py
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\poe2-tc.exe ui --open
```

Generate the example guide before running the tests that read it. Tests for an optional local data snapshot skip when it is absent. The UI reads generated files under `guides/`. Share a guide only after checking the included build exports and notes.

## Connect an MCP client

Replace both example paths with your checkout. Use a trusted local client. The server can open builds, write files and run the PoB2 worker.

```json
{
  "mcpServers": {
    "poe2-theorycraft": {
      "command": "C:/Projects/poe2-theorycraft-mcp/.venv/Scripts/python.exe",
      "args": ["-m", "poe2_mcp.server"],
      "env": { "POE2_WORKSPACE": "C:/Projects/poe2-theorycraft-mcp" }
    }
  }
}
```

Example request for your assistant

> Clone the build I just imported. Compare the next four passive points for boss damage and survivability. Keep elemental resistances capped, report unmet requirements and flag any mechanics PoB doesn't model.

See the [agent playbook](AGENT_PLAYBOOK.md) for more workflows.

## Privacy and data sources

The repository excludes the vendor checkout, game data dumps, the database, player builds, credentials and generated guides. The example guide generators and a mechanics ledger are included. Keep personal findings separate by setting `POE2_LEDGER_PATH` outside this repository.

The normal indexing and simulation workflow needs only PoB2. The experimental local game-file extractor is separate from this workflow. GGG's [third-party policy](https://www.pathofexile.com/developer/docs) restricts interaction with game files. Leave extraction unused. No game files or extraction tools are distributed here.

## Tool reference

- **Game Data & Routing:** `get_patch_info`, `get_class_overview`, `search_gems`, `search_uniques`, `search_passives`, `search_bases_and_runes`, `find_shortest_passive_path`
- **Interaction Discovery:** `find_synergies`, `find_mechanic_loops`, `find_scaling_stacks`, `suggest_pivots`
- **Live PoB2 Builder:** `create_build`, `import_build`, `clone_build`, `set_class_and_level`, `modify_passives`, `set_skill_setup`, `equip_item`, `set_config`, `get_build_stats`
- **Optimization, Sim, Feel Scorecard & Guides:** `optimize_supports`, `optimize_passives`, `rank_uniques_for_slot`, `simulate_combat_loop`, `audit_build_feel`, `export_build`, `save_build_guide`, `publish_build_guide`, `import_build_guide`, `list_saved_guides`
- **PoB2 Blind-Spot Auditing, Hypothesis Sandbox & Ledger Overrides:** `audit_unparsed_mods`, `set_custom_mods`, `simulate_mechanic_hypothesis`, `apply_ledger_overrides`, `query_mechanics_ledger`, `record_mechanic_finding`
- **Local Steam/GGPK Datamining & Proxy Skills:** `datamine_local_client`, `search_datamined_data`, `build_proxy_skill_override`
- **Prompts:** `theorycraft_op_build`, `pivot_character`, `hunt_broken_interactions`, `write_progression_guide`
- **Resources:** `poe2://playbook`, `poe2://ledger`
