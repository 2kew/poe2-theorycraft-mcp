"""FastMCP stdio server exposing PoE2 (Patch 1.0.0) theorycrafting, discovery, simulation, and guide tools."""

from __future__ import annotations

import atexit
import sqlite3
from typing import Any

from mcp.server.mcpserver import MCPServer

from poe2_mcp import build_planner, combat_sim, datamine, db, feel_audit, guides, interactions, ledger, mechanic_sandbox, optimizer, profiles, saved_builds, web_guide
from poe2_mcp.config import AGENT_PLAYBOOK_PATH, GUIDES_DIR
from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
from poe2_mcp.pob_client import get_pob_client


INSTRUCTIONS = """You are a Path of Exile 2 (latest live patch) theorycrafting and build-engineering buddy.
Always ground every gem, unique, passive node, ascendancy, anoint recipe, Spirit cost, DPS, and EHP claim in live tool outputs:
1. Never trust PoE1 intuition or older PoE2 patch memory (PoE2 has Spirit, single-step conversion, tiered support families, Meta energy, weapon-set passives, Shadow/Duelist in 1.0, and frequent patch/hotfix changes).
2. Always call `get_patch_info` first and inspect `freshness`. If `freshness.status != "fresh"` (upstream PoB2 updated, local PoE2 client patched, or DB missing live datamine overlay), call `sync_latest_patch` before giving gem/tree/anoint recommendations.
3. Never recommend gems flagged `availability == "retired_or_unavailable"` (`search_gems`, `optimize_supports`, and `find_synergies` hide them by default). Always respect passive `ascendancy` ownership, `unlock_requires` (hidden nodes like `Commandments of Silence` that require a prerequisite notable), and live `anoint_recipe` oils from `search_passives`.
4. Do not start game-file extraction when refreshing or simulating a build.
5. Build and verify characters live in Path of Building 2 (`create_build`, `equip_item`, `set_skill_setup`, `modify_passives`, `set_config`, `get_build_stats`).
6. Check `optimize_supports`, `optimize_passives`, `rank_uniques_for_slot`, and `simulate_combat_loop` to verify sustain, ICDs, Spirit >= 0, resists, and max hit taken.
7. Check `query_mechanics_ledger` before assuming hidden server interactions; audit any PoB2 blind spots with `audit_unparsed_mods`, model unimplemented mechanics explicitly via `simulate_mechanic_hypothesis` / `set_custom_mods` / `apply_ledger_overrides` (clearly separating `[PoB2 Floor]` vs `[Hypothesis]` vs `[In-Game Confirmed]`), and persist confirmed or busted findings via `record_mechanic_finding`.
8. Score every build stage with `audit_build_feel` and publish scannable, player-first interactive guides + `POE2GUIDE1:` share codes using `publish_build_guide` (and load any shared `POE2GUIDE1:` code using `import_build_guide`). Every guide MUST include a clear, descriptive `title` and a punchy 1–2 sentence `core_mechanic` explaining the main pack-clear & boss-kill loop right at the top hero card. Keep guide copy ~80% shorter than technical reports: focus strictly on what to equip, what stats to look for, exact skill & support priority order, and `easy_upgrades`. ONLY populate `leveling_steps` on campaign/leveling stages (`stage_type` containing `campaign`/`level`/`act`) — NEVER put leveling-step checklists or "Stage 1/2" boilerplate on `maps`/`endgame` guides (use `easy_upgrades` + `gear_priorities` instead).
9. For the user's own PoE2 characters, keep live background PoB2 refresh separate from local saved snapshots:
   - Refresh live characters on request using `refresh_pob_character` (with `pob_status` and `list_pob_characters` as needed). Only prompt the user to sign in (or call `pob_login`) when a tool returns `sign_in_required`.
   - Never assume a saved build (`list_saved_builds`, `simulate_saved_build`) is live character data; saved builds are local XML snapshots with a UTC modified timestamp (`source="saved_snapshot"`, `is_live=false`), and `simulate_saved_build` re-reads the file from disk into a fresh `build_id` on every call."""

mcp = MCPServer("poe2-theorycraft", instructions=INSTRUCTIONS)


def _conn() -> sqlite3.Connection:
    return db.connect_db()


def _compact_stats(stats: dict[str, Any], include_node_ids: bool = False) -> dict[str, Any]:
    return saved_builds.compact_stats(stats, include_node_ids=include_node_ids)


@atexit.register
def _shutdown_worker() -> None:
    try:
        get_pob_client().close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Game Data & Tree Navigation Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_patch_info() -> dict[str, Any]:
    """Return current PoB2 version, tree version (e.g. 1_0), commit hash, counts, and available classes."""
    with _conn() as conn:
        return db.get_patch_info(conn)


@mcp.tool()
def get_class_overview(class_name: str | None = None) -> dict[str, Any]:
    """Get base attributes, ascendancies, ascendancy notables, and nearby keystones for a PoE2 class or ascendancy."""
    with _conn() as conn:
        return db.get_class_overview(conn, class_name=class_name)


@mcp.tool()
def search_gems(
    query: str = "",
    gem_type: str | None = None,
    weapon_type: str | None = None,
    limit: int = 20,
    include_unavailable: bool = False,
) -> list[dict[str, Any]]:
    """Search live PoE2 skill, support, buff, and meta gems (excludes retired/unavailable supports by default)."""
    with _conn() as conn:
        return db.search_gems(
            conn,
            query=query,
            gem_type=gem_type,
            weapon_type=weapon_type,
            limit=min(limit, 50),
            include_unavailable=include_unavailable,
        )


@mcp.tool()
def search_uniques(
    query: str = "",
    slot: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search PoE2 1.0 unique items by name, base type, slot, or modifier text."""
    with _conn() as conn:
        return db.search_uniques(conn, query=query, slot=slot, limit=min(limit, 50))


@mcp.tool()
def search_passives(
    query: str = "",
    node_type: str | None = None,
    ascendancy: str | None = None,
    limit: int = 25,
    class_name: str | None = None,
) -> list[dict[str, Any]]:
    """Search passive tree nodes (filter optionally by node_type='Keystone'|'Notable'|'Socket', ascendancy, or switchable class_name)."""
    with _conn() as conn:
        return db.search_passives(
            conn,
            query=query,
            node_type=node_type,
            ascendancy=ascendancy,
            limit=min(limit, 60),
            class_name=class_name,
        )


@mcp.tool()
def search_bases_and_runes(
    query: str = "",
    kind: str = "all",
    slot_or_type: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Search PoE2 item bases and Runes / Soul Cores (`kind`: 'all', 'bases', or 'runes')."""
    with _conn() as conn:
        return db.search_bases_and_runes(
            conn, query=query, kind=kind, slot_or_type=slot_or_type, limit=min(limit, 50)
        )


@mcp.tool()
def find_shortest_passive_path(
    start_nodes: list[int | str],
    target_node: int | str,
    allowed_ascendancy: str | None = None,
    class_name: str | None = None,
) -> dict[str, Any]:
    """Minimize paid points, breaking ties by fewest attribute nodes. Supply class_name for class-specific labels."""
    with _conn() as conn:
        start_ids = db.resolve_passive_ids(conn, start_nodes, class_name=class_name)
        return db.find_shortest_passive_path(
            conn, start_ids, target_node, allowed_ascendancy=allowed_ascendancy, class_name=class_name
        )


# ---------------------------------------------------------------------------
# Interaction Discovery & Pivot Planning Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def find_synergies(
    query: str,
    class_name: str | None = None,
    entity_types: list[str] | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Find uniques, keystones, ascendancies, skills, and supports that mechanically synergize with `query`."""
    with _conn() as conn:
        return interactions.find_synergies(
            conn, query=query, class_name=class_name, entity_types=entity_types, limit=min(limit, 50)
        )


@mcp.tool()
def find_mechanic_loops(
    focus: str | None = None,
    class_name: str | None = None,
    max_hops: int = 3,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Find candidate 2- or 3-hop loops that convert between distinct resource or trigger tags.

    Single-tag replenishment chains are excluded. Validate candidates in the simulator or game.
    """
    with _conn() as conn:
        return interactions.find_mechanic_loops(
            conn, focus=focus, class_name=class_name, max_hops=max(2, min(max_hops, 3)), limit=min(limit, 30)
        )


@mcp.tool()
def find_scaling_stacks(
    axis: str,
    class_name: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Find multiplicative scalers & stat conversions anchored on one axis (mana, es, dex, int, str, spirit, charge, crit, projectile, minion, ailment)."""
    with _conn() as conn:
        return interactions.find_scaling_stacks(conn, axis=axis, class_name=class_name, limit=min(limit, 40))


@mcp.tool()
def suggest_pivots(
    class_name: str,
    level: int = 90,
    budget: str = "mid",
    playstyles: list[str] | None = None,
) -> dict[str, Any]:
    """Suggest OP endgame build concepts & pivots for a class/ascendancy, character level, and budget tier."""
    with _conn() as conn:
        return interactions.suggest_pivots(
            conn, class_name=class_name, level=level, budget=budget, playstyles=playstyles
        )


# ---------------------------------------------------------------------------
# Live Headless PoB2 Build Simulation Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def create_build(
    class_name: str = "Ranger",
    ascendancy: str | None = None,
    level: int = 90,
    name: str = "Theorycraft Build",
    build_id: str | None = None,
    progression_profile: str | None = None,
) -> dict[str, Any]:
    """Create a new live Path of Building 2 character session (optional `progression_profile`: act1_early, act1_end, act2_trial1, act2_end, act3_end, act4_end, endgame, pinnacle)."""
    cfg = profiles.build_progression_config(progression_profile) if progression_profile else None
    res = get_pob_client().call(
        "create_build",
        class_name=class_name,
        ascendancy=ascendancy,
        level=level,
        name=name,
        build_id=build_id,
        config=cfg,
    )
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def import_build(
    code_or_xml: str,
    name: str | None = None,
    build_id: str | None = None,
) -> dict[str, Any]:
    """Import an existing PoB2 share code, pobb.in URL, or XML string into a live session."""
    res = get_pob_client().call("import_build", code_or_xml=code_or_xml, name=name, build_id=build_id)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def list_saved_builds() -> dict[str, Any]:
    """List locally saved Path of Building (PoE2) build XML snapshots (not live character data) with UTC modified timestamps."""
    return saved_builds.list_saved_builds()


@mcp.tool()
def simulate_saved_build(name: str) -> dict[str, Any]:
    """Re-read a locally saved PoB2 build XML snapshot from disk and simulate it into a fresh worker build_id usable for optimization."""
    return saved_builds.simulate_saved_build(
        name,
        client_factory=get_pob_client,
        close_client=False,
    )


@mcp.tool()
def pob_status() -> dict[str, Any]:
    """Probe the isolated background Path of Building (PoE2) live-refresh status (never prompts for sign-in unless sign_in_required)."""
    return saved_builds.run_pob_refresh_action("probe", name="")


@mcp.tool()
def pob_login() -> dict[str, Any]:
    """Launch/trigger PoB2's built-in sign-in flow in the isolated background PoB instance when sign_in_required."""
    return saved_builds.run_pob_refresh_action("login", name="")


@mcp.tool()
def list_pob_characters() -> dict[str, Any]:
    """List PoE2 characters available through the isolated background Path of Building (PoE2) session."""
    return saved_builds.run_pob_refresh_action("list", name="")


@mcp.tool()
def refresh_pob_character(name: str) -> dict[str, Any]:
    """Refresh a live PoE2 character on request via isolated background Path of Building (PoE2) and return compact stats."""
    return saved_builds.run_pob_refresh_action("refresh", name=name)


@mcp.tool()
def clone_build(
    source_build_id: str,
    new_build_id: str | None = None,
) -> dict[str, Any]:
    """Clone an existing build session into a separate variant (e.g., leveling vs endgame swap)."""
    res = get_pob_client().call("clone_build", source_build_id=source_build_id, new_build_id=new_build_id)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def set_class_and_level(
    build_id: str,
    class_name: str | None = None,
    ascendancy: str | None = None,
    level: int | None = None,
) -> dict[str, Any]:
    """Change class, ascendancy, or character level on a live PoB2 build."""
    res = get_pob_client().call(
        "set_class",
        build_id=build_id,
        class_name=class_name,
        ascendancy=ascendancy,
        level=level,
    )
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def modify_passives(
    build_id: str,
    alloc_nodes: list[int | str] | None = None,
    dealloc_nodes: list[int | str] | None = None,
    attr_switches: dict[str, str | int] | None = None,
    weapon_set: int = 0,
) -> dict[str, Any]:
    """Allocate or deallocate passive nodes (by ID or exact name; auto-paths shortest route) and switch Attribute travel nodes ('str'|'dex'|'int')."""
    with _conn() as conn:
        alloc_ids = db.resolve_passive_ids(conn, alloc_nodes or [])
        dealloc_ids = db.resolve_passive_ids(conn, dealloc_nodes or [])
    res = get_pob_client().call(
        "modify_passives",
        build_id=build_id,
        alloc_ids=alloc_ids,
        dealloc_ids=dealloc_ids,
        attr_switches=attr_switches or {},
        weapon_set=weapon_set,
    )
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def set_skill_setup(
    build_id: str,
    gems: list[dict[str, Any] | str] | None = None,
    group_index: int | None = None,
    label: str = "",
    slot: str | None = None,
    set_as_main: bool = True,
    include_in_full_dps: bool = False,
    weapon_set: int = 0,
    main_active_skill: int = 1,
    stat_set_index: int | str | None = None,
    skill_part: int | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """Add, update, or remove a socket group (`gems`: list of names or {'name', 'gem_id', 'variant_id', 'level', 'quality', 'count', 'enabled', 'stat_set_index', 'skill_part'})."""
    client = get_pob_client()
    if remove:
        if group_index is None:
            raise ValueError("group_index is required when remove=True.")
        res = client.call("remove_skill_group", build_id=build_id, group_index=group_index)
    else:
        res = client.call(
            "set_skill_group",
            build_id=build_id,
            group_index=group_index,
            gems=gems or [],
            label=label,
            slot=slot,
            set_as_main=set_as_main,
            include_in_full_dps=include_in_full_dps,
            weapon_set=weapon_set,
            main_active_skill=main_active_skill,
            stat_set_index=stat_set_index,
            skill_part=skill_part,
        )
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def evaluate_build_scenarios(
    build_id: str,
    progression_profile: str = "endgame",
    mapping_config: dict[str, Any] | None = None,
    boss_config: dict[str, Any] | None = None,
    ambush_stat_set: int | str | None = "Ambushing",
) -> dict[str, Any]:
    """Evaluate Mapping, Sustained Boss, and secondary/Ambush stat sets on an isolated clone using accurate campaign QuestRewards."""
    return profiles.evaluate_build_scenarios(
        get_pob_client(),
        build_id=build_id,
        progression_profile=progression_profile,
        mapping_config=mapping_config,
        boss_config=boss_config,
        ambush_stat_set=ambush_stat_set,
    )


@mcp.tool()
def equip_item(
    build_id: str,
    slot_name: str = "",
    raw_text: str = "",
    unique_name: str = "",
    unequip: bool = False,
) -> dict[str, Any]:
    """Equip a rare/custom item (`raw_text`), equip a Patch 1.0 unique by `unique_name`, or unequip `slot_name`."""
    client = get_pob_client()
    if unequip:
        if not slot_name:
            raise ValueError("slot_name is required when unequip=True.")
        res = client.call("unequip_slot", build_id=build_id, slot_name=slot_name)
    else:
        item_raw = raw_text
        if unique_name and not item_raw:
            with _conn() as conn:
                u = db.get_unique_by_name(conn, unique_name)
            if not u:
                raise ValueError(f"Unique item '{unique_name}' not found in PoE2 1.0 database.")
            item_raw = u["raw_text"]
            if not slot_name:
                slot_name = u["slot"]
        res = client.call("equip_item", build_id=build_id, raw_text=item_raw, slot_name=slot_name)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def set_config(
    build_id: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Set PoB2 Config tab inputs (e.g. enemyIsBoss='Pinnacle', conditionCritRecently=True, useFrenzyCharges=True, customMods='...')."""
    res = get_pob_client().call("set_config", build_id=build_id, config=config)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def get_build_stats(
    build_id: str,
    include_allocated_node_ids: bool = False,
) -> dict[str, Any]:
    """Return full PoB2 offense, defense, Spirit, EHP, max hit, resistances, skills, gear, and warnings."""
    res = get_pob_client().call("get_stats", build_id=build_id)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"], include_node_ids=include_allocated_node_ids)}


# ---------------------------------------------------------------------------
# Optimization, Combat Loop Simulation, Mechanics Ledger & Guides
# ---------------------------------------------------------------------------


@mcp.tool()
def optimize_supports(
    build_id: str,
    group_index: int = 1,
    objective: str = "combined_dps",
    top_n: int = 10,
    enforce_unique_supports: bool = True,
    max_candidates: int | None = None,
    fill_slots: int = 0,
    max_support_tier: int | None = None,
    progression_profile: str | None = None,
    max_mana_cost: float | None = None,
) -> dict[str, Any]:
    """Rank compatible PoE2 support gems via live PoB2 simulation; set `fill_slots=5` to greedily build a full link.

    Every compatible support is evaluated unless `max_candidates` is set. Use `progression_profile`
    (e.g. `act1_end`) or `max_support_tier` to keep campaign picks to obtainable Uncut Support tiers,
    and `max_mana_cost` to reject links whose per-use mana cost exceeds your budget.
    """
    with _conn() as conn:
        return optimizer.optimize_supports(
            get_pob_client(),
            conn,
            build_id=build_id,
            group_index=group_index,
            objective=objective,
            top_n=top_n,
            enforce_unique_supports=enforce_unique_supports,
            max_candidates=max_candidates,
            fill_slots=fill_slots,
            max_support_tier=max_support_tier,
            progression_profile=progression_profile,
            max_mana_cost=max_mana_cost,
        )


@mcp.tool()
def optimize_passives(
    build_id: str,
    max_distance: int = 7,
    objective: str = "balanced",
    top_n: int = 15,
    max_candidates: int = 45,
) -> dict[str, Any]:
    """Evaluate reachable Notables, Keystones, and Ascendancy notables in live PoB2 and rank by DPS/EHP per point."""
    with _conn() as conn:
        return optimizer.optimize_passives(
            get_pob_client(),
            conn,
            build_id=build_id,
            max_distance=max_distance,
            objective=objective,
            top_n=top_n,
            max_candidates=max_candidates,
        )


@mcp.tool()
def rank_uniques_for_slot(
    build_id: str,
    slot_name: str,
    synergy_query: str | None = None,
    objective: str = "balanced",
    top_n: int = 10,
    max_candidates: int = 35,
) -> dict[str, Any]:
    """Test valid Patch 1.0 uniques in a slot via live PoB2 and rank by DPS, EHP, Spirit, and synergy."""
    with _conn() as conn:
        return optimizer.rank_uniques_for_slot(
            get_pob_client(),
            conn,
            build_id=build_id,
            slot_name=slot_name,
            synergy_query=synergy_query,
            objective=objective,
            top_n=top_n,
            max_candidates=max_candidates,
        )


@mcp.tool()
def simulate_combat_loop(
    duration_s: float = 15.0,
    tick_ms: int = 33,
    primary_skill: dict[str, Any] | None = None,
    triggers: list[dict[str, Any]] | None = None,
    resources: dict[str, Any] | None = None,
    charges: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a 33ms discrete-tick combat simulation to verify trigger energy uptime, ICD bottlenecks, charge loops, and mana sustain."""
    return combat_sim.simulate_combat_loop(
        duration_s=duration_s,
        tick_ms=tick_ms,
        primary_skill=primary_skill,
        triggers=triggers,
        resources=resources,
        charges=charges,
    )


@mcp.tool()
def query_mechanics_ledger(
    query: str = "",
    category: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Query persistent PoE2 1.0 verified mechanical rules and in-game test findings."""
    return ledger.query_ledger(query=query, category=category, status=status)


@mcp.tool()
def record_mechanic_finding(
    title: str,
    category: str,
    status: str,
    details: str,
    mechanics_tags: list[str] | None = None,
    patch: str = "1.0.0",
    match_conditions: dict[str, Any] | None = None,
    pob_custom_mods: list[str] | None = None,
    sandbox_override: dict[str, Any] | None = None,
    experiment_protocol: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist an in-game verification result (optionally with executable PoB2 custom mods, sandbox override, match conditions, and test protocol)."""
    return ledger.record_finding(
        title=title,
        category=category,
        status=status,
        details=details,
        mechanics_tags=mechanics_tags,
        patch=patch,
        match_conditions=match_conditions,
        pob_custom_mods=pob_custom_mods,
        sandbox_override=sandbox_override,
        experiment_protocol=experiment_protocol,
    )


@mcp.tool()
def export_build(
    build_id: str,
    save_to_pob2_dir: bool = False,
    filename: str | None = None,
) -> dict[str, Any]:
    """Export a verified PoB2 share code (round-trip validated) and optionally save XML to PoB2 Builds or guides/."""
    return guides.export_build(
        get_pob_client(),
        build_id=build_id,
        save_to_pob2_dir=save_to_pob2_dir,
        filename=filename,
    )


@mcp.tool()
def save_build_guide(
    slug: str,
    title: str,
    markdown_content: str,
    stages_pob_codes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Save a structured build & swap progression guide to guides/<slug>.md with embedded PoB2 codes."""
    return guides.save_build_guide(
        slug=slug,
        title=title,
        markdown_content=markdown_content,
        stages_pob_codes=stages_pob_codes,
    )


@mcp.tool()
def audit_build_feel(
    build_id: str,
    stage_type: str = "endgame",
    active_buttons: int = 2,
    clear_tags: list[str] | None = None,
    ramp_time_s: float = 1.0,
    combat_sim_result: dict[str, Any] | None = None,
    mandatory_uniques: int = 0,
) -> dict[str, Any]:
    """Compute a 6-axis Maxroll-style Feel Good scorecard (Clear, Bossing, Tank, Comfort, Sustain, Swap) + PASS/WARN/FAIL gates on a live PoB2 build."""
    res = get_pob_client().call("get_stats", build_id=build_id)
    with _conn() as conn:
        return feel_audit.audit_build_feel(
            res["stats"],
            stage_type=stage_type,
            active_buttons=active_buttons,
            clear_tags=clear_tags,
            ramp_time_s=ramp_time_s,
            combat_sim_result=combat_sim_result,
            mandatory_uniques=mandatory_uniques,
            conn=conn,
        )


@mcp.tool()
def publish_build_guide(
    guide_spec: dict[str, Any],
    save_xml_to_pob2: bool = False,
) -> dict[str, Any]:
    """Validate a BuildGuideSpec, hydrate live PoB2 stats/feel scores, audit `how_to_play` rotations (flagging persistent-aura fluff or omitted active 0-Spirit mapping enabler buffs like Blood Sacrifice/Offerings/Warcry), and emit HTML + Markdown + POE2GUIDE1. Populate `how_to_play: {mapping, bossing, tips}` and `weapon_set` ('Set 1'|'Set 2'|'Both') on skills."""
    spec = BuildGuideSpec.model_validate(guide_spec)
    return web_guide.publish_guide(
        spec,
        client=get_pob_client(),
        save_xml_to_pob2=save_xml_to_pob2,
    )


@mcp.tool()
def import_build_guide(
    share_code_or_path: str,
    load_stages_into_pob: bool = True,
) -> dict[str, Any]:
    """Import a shared POE2GUIDE1: token (or .guide.json path), render the interactive HTML tracker locally, and load all stages into live PoB2 sessions."""
    return web_guide.import_guide(
        share_code_or_path,
        client=get_pob_client() if load_stages_into_pob else None,
        load_stages_into_pob=load_stages_into_pob,
    )


@mcp.tool()
def save_in_game_build_file(
    guide_slug_or_code: str,
    stage_id: str | None = None,
    install_to_game: bool = True,
) -> dict[str, Any]:
    """Export a Patch 1.0 native PoE2 BuildPlanner `.build` file for any saved guide slug, `.guide.json` path, or `POE2GUIDE1:`/`POE2VIEW1:` code, and optionally save it directly into `Documents/My Games/Path of Exile 2/BuildPlanner/`."""
    import json
    from pathlib import Path

    raw = (guide_slug_or_code or "").strip()
    if "POE2GUIDE1:" in raw or "POE2VIEW1:" in raw:
        spec = decode_guide_share_code(raw)
    else:
        p = Path(raw)
        if not p.exists():
            p = GUIDES_DIR / f"{raw}.guide.json"
        if not p.exists():
            raise FileNotFoundError(f"Guide not found: {guide_slug_or_code}")
        payload = json.loads(p.read_text(encoding="utf-8"))
        spec = BuildGuideSpec.model_validate(payload["spec"] if "spec" in payload else payload)

    if stage_id:
        idx = next((i for i, s in enumerate(spec.stages) if s.stage_id == stage_id), -1)
        if idx < 0:
            raise ValueError(f"Stage '{stage_id}' not found in guide '{spec.slug}'.")
        return build_planner.save_poe2_build_file(spec, stage_index=idx, install_to_game=install_to_game)

    results = [
        build_planner.save_poe2_build_file(spec, stage_index=i, install_to_game=install_to_game)
        for i in range(len(spec.stages))
    ]
    return {
        "ok": True,
        "slug": spec.slug,
        "stages_exported": len(results),
        "files": results,
    }


@mcp.tool()
def list_saved_guides() -> dict[str, Any]:
    """List all published Maxroll-style build guides saved in guides/ with grades, classes, and HTML paths."""
    guides = web_guide.list_guides()
    return {"count": len(guides), "guides": guides}


# ---------------------------------------------------------------------------
# PoB2 Blind-Spot Auditing, Custom Overrides & Hypothesis Sandbox Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def audit_unparsed_mods(build_id: str) -> dict[str, Any]:
    """Scan a live PoB2 build for unparsed/ignored passive, unique/item, gem statMap, and custom lines; matches known ledger rules and proposes 2-min A/B tests."""
    return mechanic_sandbox.audit_unparsed_mods(get_pob_client(), build_id=build_id)


@mcp.tool()
def set_custom_mods(
    build_id: str,
    mods: list[str] | str,
    group_title: str = "poe2-tc: Custom Mods",
    mode: str = "replace",
    enabled: bool = True,
) -> dict[str, Any]:
    """Inject or clear PoB2 Custom Modifier lines in Config (`replace` | `append` | `clear`), reporting parsed vs unparsed lines and live PoB2 stat deltas."""
    return get_pob_client().call(
        "set_custom_mods",
        build_id=build_id,
        mods=mods,
        group_title=group_title,
        mode=mode,
        enabled=enabled,
    )


@mcp.tool()
def simulate_mechanic_hypothesis(
    build_id: str,
    model: str,
    params: dict[str, Any] | None = None,
    label: str | None = None,
    provenance: str = "hypothesis_unverified",
    duration_s: float = 20.0,
) -> dict[str, Any]:
    """Model PoB2-unimplemented mechanics (`delayed_reinflict_dot`, `multi_hit_overlap`, `trigger_chain_loop`, `custom_override`) with labeled PoB2 floor vs conservative/expected/optimistic bounds."""
    return mechanic_sandbox.simulate_mechanic_hypothesis(
        get_pob_client(),
        build_id=build_id,
        model=model,
        params=params,
        label=label,
        provenance=provenance,
        duration_s=duration_s,
    )


@mcp.tool()
def apply_ledger_overrides(
    build_id: str,
    include_hypotheses: bool = False,
) -> dict[str, Any]:
    """Match confirmed (and optionally unverified hypothesis) mechanics ledger overrides against a PoB2 build, apply custom mods safely, and return baseline vs overridden/sandboxed ranges."""
    return mechanic_sandbox.apply_ledger_overrides(
        get_pob_client(),
        build_id=build_id,
        include_hypotheses=include_hypotheses,
    )


# ---------------------------------------------------------------------------
# Local Steam / GGPK Datamining & Pre-PoB2 Proxy Skill Tools
# ---------------------------------------------------------------------------


@mcp.tool()
def datamine_local_client(
    game_path: str | None = None,
    refresh_schema: bool = False,
    force_extract: bool = False,
    filter_query: str | None = None,
) -> dict[str, Any]:
    """Read-only datamine of local Steam or standalone PoE2 game files; extracts .datc64 + .csd tables and diffs new gems, bases, passives, and uniques against `data/poe2.db`."""
    with _conn() as conn:
        return datamine.datamine_local_client(
            conn,
            game_path=game_path,
            refresh_schema=refresh_schema,
            force_extract=force_extract,
            filter_query=filter_query,
        )


@mcp.tool()
def search_datamined_data(
    query: str,
    kind: str = "all",
    only_new: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    """Search the latest local datamine snapshot (`gems`, `passives`, `bases`, `uniques`, `stat_descriptions`), optionally filtering to `only_new=True` items missing from PoB2."""
    return datamine.search_datamined_data(
        query=query,
        kind=kind,
        only_new=only_new,
        limit=limit,
    )


@mcp.tool()
def build_proxy_skill_override(
    build_id: str,
    datamined_skill_name: str,
    proxy_skill_name: str | None = None,
    gem_level: int = 20,
    apply_to_build: bool = False,
) -> dict[str, Any]:
    """Calibrate an explicit PoB2 proxy skill + `set_custom_mods` delta for a newly datamined skill not yet in PoB2 (tagged `datamined_proxy_unverified`)."""
    with _conn() as conn:
        return datamine.build_proxy_skill_override(
            get_pob_client(),
            conn,
            build_id=build_id,
            datamined_skill_name=datamined_skill_name,
            proxy_skill_name=proxy_skill_name,
            gem_level=gem_level,
            apply_to_build=apply_to_build,
        )


@mcp.tool()
def sync_latest_patch(
    pull_pob2: bool = True,
    refresh_datamine: bool = True,
    force_datamine: bool = False,
    branch: str = "dev",
) -> dict[str, Any]:
    """Sync upstream PoB2 + local PoE2 Steam/GGPK client datamine (retired gem filter & live anoints) and atomically rebuild `data/poe2.db`."""
    import subprocess
    from poe2_mcp.config import POB2_DIR
    from scripts.build_index import build_index

    steps: dict[str, Any] = {}
    if pull_pob2 and (POB2_DIR / ".git").exists():
        try:
            subprocess.run(
                ["git", "-C", str(POB2_DIR), "fetch", "--depth", "1", "origin", branch],
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            subprocess.run(
                ["git", "-C", str(POB2_DIR), "reset", "--hard", "FETCH_HEAD"],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            head = subprocess.run(
                ["git", "-C", str(POB2_DIR), "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
            steps["pob2_sync"] = {"ok": True, "branch": branch, "head": head}
        except Exception as exc:
            steps["pob2_sync"] = {"ok": False, "error": str(exc)}

    # Close any live PoB2 worker before dumping so it reloads the updated PoB2 files.
    try:
        get_pob_client().close()
    except Exception:
        pass

    if refresh_datamine:
        fresh = datamine.check_client_freshness()
        if fresh.get("client_detected") and (force_datamine or fresh.get("needs_datamine")):
            try:
                with _conn() as conn:
                    dm_res = datamine.datamine_local_client(
                        conn,
                        force_extract=force_datamine,
                        limit=5,
                    )
                steps["datamine"] = {
                    "ok": True,
                    "cached_extraction": dm_res.get("cached_extraction"),
                    "latest_league_string": dm_res.get("latest_league_string"),
                    "counts": dm_res.get("counts"),
                }
            except Exception as exc:
                steps["datamine"] = {"ok": False, "error": str(exc)}
        else:
            steps["datamine"] = {
                "ok": True,
                "skipped": True,
                "reason": "client_not_detected" if not fresh.get("client_detected") else "snapshot_already_fresh",
            }

    info = build_index(use_existing_dump=False)
    steps["index_rebuild"] = {"ok": True, "patch_info": info}
    return {
        "ok": True,
        "steps": steps,
        "patch_info": info,
    }


# ---------------------------------------------------------------------------
# MCP Resources & Prompts
# ---------------------------------------------------------------------------


@mcp.resource("poe2://playbook")
def read_playbook() -> str:
    """Return the PoE2 theorycrafting agent workflow playbook."""
    if AGENT_PLAYBOOK_PATH.exists():
        return AGENT_PLAYBOOK_PATH.read_text(encoding="utf-8")
    return "Playbook not found."


@mcp.resource("poe2://ledger")
def read_ledger_resource() -> str:
    """Return all recorded PoE2 1.0 verified mechanics ledger entries."""
    import json
    return json.dumps(ledger.load_ledger(), indent=2)


@mcp.prompt()
def theorycraft_op_build(
    class_or_skill: str,
    budget: str = "league_start",
    goal: str = "all_content",
) -> str:
    """Guide an agent through building, verifying, and writing up an OP PoE2 1.0 build."""
    return (
        f"Theorycraft an OP Path of Exile 2 (Patch 1.0.0) build for '{class_or_skill}' "
        f"(budget={budget}, goal={goal}).\n"
        "Follow this exact workflow using the poe2-theorycraft tools:\n"
        "1. Call `get_patch_info` and `suggest_pivots` / `find_synergies` / `find_mechanic_loops` to find high-upside 1.0 interactions.\n"
        "2. Create TWO live PoB2 sessions (`create_build` + `clone_build`): a Leveling/Swap template and an Endgame setup.\n"
        "3. Equip realistic gear (`equip_item`), configure skills (`set_skill_setup`), run `optimize_supports`, `optimize_passives`, and `rank_uniques_for_slot`.\n"
        "4. Verify Spirit >= 0, resists capped, strong Max Hit & EHP, and validate any trigger/charge engine via `simulate_combat_loop`.\n"
        "5. Check `query_mechanics_ledger` and flag any server-side ICD/overlap assumptions to test in-game.\n"
        "6. Publish an ultra-scannable player-first guide (`publish_build_guide`): punchy `title` + 1–2 sentence `core_mechanic` explaining the exact clear & boss loop in the top hero card, ordered skill & support priority links, crisp gear slot targets (what to equip + 3–4 stats to look for + rune), and concrete `easy_upgrades` bullets. Only include `leveling_steps` on campaign/leveling stages — keep `maps`/`endgame` stages clean with zero leveling-step clutter."
    )


@mcp.prompt()
def pivot_character(
    class_name: str,
    level: int = 90,
    current_notes: str = "",
    budget: str = "mid",
) -> str:
    """Guide an agent through pivoting an existing high-level PoE2 character into an OP endgame build."""
    return (
        f"The player already has a Level {level} {class_name} ({budget} budget). Notes: '{current_notes}'.\n"
        "1. Call `get_class_overview` and `suggest_pivots(class_name, level, budget)` to inspect all 1.0 ascendancy options and synergy clusters.\n"
        "2. Present the top 2-3 OP pivot options with exact mechanics, pros/cons, and gear dependencies.\n"
        "3. Build the top pick live in PoB2 (`create_build`, `modify_passives`, `set_skill_setup`, `equip_item`), verify DPS/EHP/Spirit, and write a step-by-step transition checklist + verified PoB2 code."
    )


@mcp.prompt()
def hunt_broken_interactions(focus: str) -> str:
    """Guide an agent through hunting closed mechanic loops and multiplicative scaling stacks around a mechanic."""
    return (
        f"Hunt clever / broken PoE2 1.0 mechanic interactions around: '{focus}'.\n"
        "1. Run `find_synergies`, `find_mechanic_loops`, and `find_scaling_stacks`.\n"
        "2. Check `query_mechanics_ledger` for known rules/caveats.\n"
        "3. Prototype the highest-upside loop in live PoB2 (`create_build`...) AND test sustain/ICD/energy cadence with `simulate_combat_loop`.\n"
        "4. Return both exact simulated numbers AND a 2-minute in-game verification test script."
    )


@mcp.prompt()
def write_progression_guide(build_id: str) -> str:
    """Turn an existing simulated build_id into a full leveling-to-endgame Markdown guide with PoB2 codes."""
    return (
        f"Inspect live build '{build_id}' via `get_build_stats`, verify upgrades with `optimize_passives` & `optimize_supports`, "
        "and publish a concise, player-first interactive guide via `publish_build_guide`: write a punchy `title` + 1–2 sentence `core_mechanic` "
        "for the top hero card, focus on what to equip, stats to look for, exact skill/support priority order, and `easy_upgrades`. "
        "Only populate `leveling_steps` for campaign/leveling stages — keep `maps`/`endgame` guides free of leveling-step clutter."
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
