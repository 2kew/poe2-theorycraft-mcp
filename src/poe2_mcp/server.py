"""FastMCP stdio server exposing PoE2 (Patch 1.0.0) theorycrafting, discovery, simulation, and guide tools."""

from __future__ import annotations

import atexit
import contextlib
import functools
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from poe2_mcp import build_planner, build_review, combat_sim, damage_coverage, datamine, db, drafting, feel_audit, gearing, guide_preflight, guides, headline, health, impale, interactions, keywords, ledger, legality, mechanic_sandbox, optimizer, profiles, progression_validation, rotation_cost, saved_builds, skill_sources, trade_search, upgrades, web_guide, workflows
from poe2_mcp.config import AGENT_PLAYBOOK_PATH, DB_PATH, GUIDES_DIR, WORKSPACE_ROOT
from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
from poe2_mcp.item_classes import singular
from poe2_mcp.pob_client import get_pob_client


# Some apps cut this text after about 2,000 characters, so everything a model must know stands before DETAILS.
INSTRUCTIONS = """You help Path of Exile 2 players build, check and improve characters. Many are new and do not know what to ask, so do the thinking for them.

START: call `start_here` first. A player with a character or a problem (dying, low damage, mana, upgrades) gets improve_character: fix that character, no new build. leveling_guide, endgame_guide or change_build only when they ask for a guide, new build or reroll. Pass class_name, weapon_type, main_skill and playstyle when known and keep them. "Shadow dagger" means Shadow + Dagger. "Big hammer that blows up the screen" means Two Hand Mace + clear. Use the returned preferences throughout. Install into the game or record findings only on explicit request.

RULES
1. Every gem, item, passive, oil and number comes from a tool result in this conversation. PoE1 knowledge and memories of older PoE2 patches are wrong here.
2. Call `get_patch_info` once. If it returns `setup_problems`, tell the player how to fix them first. If `freshness.status` is not "fresh", do its `recommended_action` once.
3. PoB2's DPS is not the whole build. Read `damage_not_counted` in `get_build_stats`, look each mechanic up with `explain_keywords`, estimate it (`estimate_impale_combo`, `simulate_mechanic_hypothesis`), and say what a number leaves out.
4. For new guides call `discover_builds` before `draft_stage` (creative by default, standard for quick builds, discovery for unusual interactions). Compare different mechanisms against a benchmark. Use `test_interaction` for pivotal effects.
5. Before you recommend or publish a build, run `find_upgrades` on it. It finds weak items, missing anoints, empty slots and better supports by measuring them.
6. Before answering, call review_build on the finished build. Re-read the original request and follow-ups. Test the suggested fixes on a copy, correct the build AND its advice, then recheck. For guides use get_guide_template, validate_build_guide (read second_pass and improve_before_publishing), repair and repeat until ok and live_checks_run, then publish_build_guide.
7. Never recommend a gem marked `retired_or_unavailable`, a `granted_only` one without its `granted_by` source, or a passive of another ascendancy.
8. Do not start game-file extraction when refreshing or simulating a build.
9. Write for the person playing: item names, levels, numbers, buttons. No tool names. Explain game terms to new players.

DETAILS
- Preserve player_limits (level, spirit, max_buttons, no_swap, no_uniques, no_minions/no_pets, no_totems, self_found, total_exalted, total_divines) through start_here, discover_builds, draft_stage and guide_spec. Run a checkpoint at the exact requested level. Use covers_only for one requested version. Total prices in purchases are separate from per-item filters. Exalted and divine totals are separate; never assume an exchange rate.
- Check setup_check from get_build_stats before quoting damage. Manual debuffs belong in buffed, not added again. Count sustained pack Exposure using stage mapping_skills and mapping_uptime (0 to 1, share of main-skill uses, explain assumptions). Compare a lone boss from zero stacks against the same skill, gear, time and target. Never claim which wins if setup is unmeasured.
- Build and verify live in PoB2: `create_build`, `set_skill_setup`, `equip_item`, `modify_passives`, `set_config`, `get_build_stats`. Check Spirit >= 0, resistances, attributes, mana (`estimate_rotation_cost`, `simulate_combat_loop`) and comfort (`audit_build_feel`).
- Respect `unlock_requires` (hidden passives that need another notable first) and take anoint oils from `anoint_recipe` in `search_passives`.
- A support, skill or item with no PoB2 gain can still be good: see `unmeasured_supports` in `optimize_supports`. Never infer a rule from a keyword's name.
- Check `query_mechanics_ledger` before assuming hidden interactions and `audit_unparsed_mods` for everything PoB2 ignored. Keep hypotheses inside the guide. Only record confirmed or disproved findings with the player's permission.
- Guides put every damage number in `damage_profiles` (ordinary, buffed, rotation) with skill, variant, enemy, assumptions and method, and use null when nothing models it. Every `damage_not_counted` mechanic needs an entry in `damage_gaps`, or publishing is refused. List what keeps conditions active in `mechanic_upkeep`.
- `stage_type` is `campaign_early`, `campaign_late`, `early_maps`, `endgame` or `pinnacle`. Only campaign stages have `leveling_steps`, each with `gem_levels` and `gear_bases`. Gear that cannot be obtained needs `simulation_only: true`.
- Every guide has a clear `title` and a `core_mechanic` of one or two sentences on how it clears packs and kills bosses. Keep the text short: what to equip, which stats, the order of skills and supports, and `easy_upgrades`.
- Load a shared `POE2GUIDE1:` code with `import_build_guide`.
- The player's own characters: `refresh_pob_character` reads the live one (`pob_status`, `list_pob_characters` if needed). Ask for a sign-in (`pob_login`) only when a tool returns `sign_in_required`. Never assume a saved build is live: `list_saved_builds` and `simulate_saved_build` read local files (`source="saved_snapshot"`, `is_live=false`)."""

# Bad input and PoB2 worker errors: the message tells the model what to correct.
_EXPLAINED_ERRORS = (ValueError, KeyError, RuntimeError, TimeoutError, FileNotFoundError)


class _ExplainingServer(MCPServer):
    """The SDK hides the text of every exception but ToolError, so a model would see only "Error executing tool equip_item"."""

    def tool(self, *args: Any, **kwargs: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        register = super().tool(*args, **kwargs)

        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            @functools.wraps(fn)
            def explained(*a: Any, **kw: Any) -> Any:
                try:
                    return fn(*a, **kw)
                except _EXPLAINED_ERRORS as exc:
                    text = f"missing {exc}" if isinstance(exc, KeyError) else str(exc)
                    raise ToolError(text or type(exc).__name__) from exc

            register(explained)
            # A misspelt or invented option would otherwise be dropped in silence, and the caller believes it worked.
            tool = self._tool_manager.get_tool(kwargs.get("name") or fn.__name__)
            if tool is not None:
                tool.fn_metadata.arg_model.model_config["extra"] = "forbid"
                tool.fn_metadata.arg_model.model_rebuild(force=True)
                tool.parameters["additionalProperties"] = False
            return fn

        return decorate

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        tool = self._tool_manager.get_tool(name)
        if tool is not None:
            options = tool.parameters.get("properties") or {}
            wrong = sorted(set(arguments) - set(options))
            missing = [o for o in tool.parameters.get("required") or [] if o not in arguments]
            if wrong or missing:
                said = [f"{name} has no option called {', '.join(wrong)}."] if wrong else []
                said += [f"{name} needs {', '.join(missing)}."] if missing else []
                raise ToolError(" ".join([*said, f"Its options are: {', '.join(options) or 'none'}. Nothing was done."]))
        result = await super().call_tool(name, arguments, context)
        # An empty list reaches the model as no content at all (mcp 2.3) or as a bare "[]" (from 2.4), which reads like a failed call.
        # Say that nothing matched.
        # The structured result stays the same list, so its schema and Python callers are unchanged.
        if (isinstance(result, CallToolResult) and not result.is_error
                and all(getattr(c, "text", None) == "[]" for c in result.content)
                and isinstance(result.structured_content, dict) and result.structured_content.get("result") == []):
            note = _NO_MATCHES.get(name, "Nothing matched these options. The call worked; try broader options.")
            result = result.model_copy(update={"content": [TextContent(type="text", text=note)]})
        return result


# What an empty result means, for tools that return a list.
_NO_MATCHES = {
    "search_gems": "No gems matched. The search worked. Try a shorter query, another gem_type or weapon_type, or include_unavailable=true "
                   "to include retired gems (never recommend those). Do not name a gem that no search returned.",
    "query_mechanics_ledger": "No ledger entries matched. The search worked. Nothing has been recorded about this, so treat the interaction "
                              "as unverified: measure it in PoB2 where possible and suggest a short in-game test.",
}


mcp = _ExplainingServer("poe2-theorycraft", instructions=INSTRUCTIONS)


_GEM_KEYS = {"name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count"}


@contextlib.contextmanager
def _conn() -> Iterator[sqlite3.Connection]:
    """The game data, closed afterwards. `with sqlite3.connect()` alone only commits: every call left a connection open."""
    conn = db.connect_db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _import_scripts() -> None:
    """The server runs as a module, so the project folder is not always importable."""
    if str(WORKSPACE_ROOT) not in sys.path:
        sys.path.insert(0, str(WORKSPACE_ROOT))


def _compact_stats(stats: dict[str, Any], include_node_ids: bool = False, include_item_mods: bool = False) -> dict[str, Any]:
    return saved_builds.compact_stats(stats, include_node_ids=include_node_ids, include_item_mods=include_item_mods)


def _with_gem_levels(gems: list[Any], char_level: int, attributes: dict[str, Any] | None = None) -> list[Any]:
    """Give skill gems without a level the highest one the character can use, attributes included. PoB2 would assume level 20 for everyone."""
    out = []
    for gem in gems:
        spec = {"name": gem} if isinstance(gem, str) else dict(gem)
        name = str(spec.get("name") or "")
        best = (progression_validation.best_gem_level_within(name, char_level, attributes) if attributes else None) or progression_validation.best_gem_level(name, char_level)
        if not spec.get("level") and best:
            gem = {**spec, "level": min(best, 20)}
        out.append(gem)
    return out


_GEM_REQ_INC = re.compile(r"equipment and skill gems have (\d+(?:\.\d+)?)% (reduced|increased) attribute requirements")
_GEM_REQ_MORE = re.compile(r"skill gems have (\d+(?:\.\d+)?)% (more|less) attribute requirements")


_SET_SLOTS = {"1": ("Weapon 1", "Weapon 2"), "2": ("Weapon 1 Swap", "Weapon 2 Swap"), "3": ("Weapon 1 Set 3", "Weapon 2 Set 3")}


def _worn_now(slot: str, stats: dict[str, Any]) -> bool:
    """Whether the item in this slot counts now: every slot but the weapons of the weapon sets the main skill does not use."""
    weapons = {s for pair in _SET_SLOTS.values() for s in pair}
    if slot not in weapons:
        return True
    main = next((g for g in stats.get("skills") or [] if g.get("is_main")), {})
    active = str(main.get("effective_weapon_set") or main.get("weapon_set") or 1)
    return slot in _SET_SLOTS.get(active, _SET_SLOTS["1"])


def _gem_attributes(stats: dict[str, Any]) -> dict[str, Any]:
    """The attributes that count against gem requirements: PoB2's own rules for worn items and allocated passives.

    "Equipment and Skill Gems have X% reduced Attribute Requirements" adds up, "Skill Gems have X% more" multiplies, and
    Adaptive Capability lets the highest attribute meet every gem requirement. Dividing the attributes by the multiplier
    is the same test as multiplying each requirement.
    """
    have = {k: float(v or 0) for k, v in (stats.get("attributes") or {}).items() if k in ("str", "dex", "int")}
    if not have:
        return {}
    lines = [str(m) for slot, item in (stats.get("equipment") or {}).items() if isinstance(item, dict) and _worn_now(slot, stats)
             for m in item.get("mods") or []]
    nodes = [int(n) for n in (stats.get("character") or {}).get("allocated_node_ids") or [] if str(n).lstrip("-").isdigit()]
    if nodes:
        with _conn() as conn:
            for start in range(0, len(nodes), 500):
                part = nodes[start:start + 500]
                rows = conn.execute(f"SELECT stats_json FROM passives WHERE id IN ({','.join('?' * len(part))})", part).fetchall()
                lines += [str(line) for row in rows for line in json.loads(row["stats_json"] or "[]")]
    inc, more, highest = 0.0, 1.0, False
    for line in (text.lower().replace("satisified", "satisfied") for text in lines):
        if "skill gems have no attribute requirements" in line:
            more = 0.0
        if m := _GEM_REQ_INC.search(line):
            inc += float(m[1]) * (-1 if m[2] == "reduced" else 1)
        if m := _GEM_REQ_MORE.search(line):
            more *= 1 + float(m[1]) / 100 * (1 if m[2] == "more" else -1)
        if "attribute requirements of gems can be satisfied by your highest attribute" in line:
            highest = True
    if highest:
        top = max(have.values())
        have = {k: top for k in have}
    mult = max(0.0, 1 + inc / 100) * max(0.0, more)
    if mult <= 0:
        return {k: float("inf") for k in have}
    return {k: v / mult for k, v in have.items()}


def _is_persistent(gems: list[Any] | None) -> bool:
    """Whether the first gem named is a persistent buff (a Herald, aura or other always-on buff), by its game data tags.

    The game also tags persistent minions and companions, and meta gems that cast other skills, as persistent. Those are
    damage sources, not buffs, so they are not counted here."""
    first = next(iter(gems or []), None)
    name = str((first.get("name") if isinstance(first, dict) else first) or "").strip()
    if not name:
        return False
    with _conn() as conn:
        row = conn.execute("SELECT tags_json FROM gems WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    try:
        tags = set(json.loads(row["tags_json"] or "[]")) if row else set()
        return {"persistent", "buff"} <= tags and not tags & {"minion", "companion", "meta"}
    except (TypeError, ValueError):
        return False


def _ranking_caution(build_id: str) -> str | None:
    """Rankings use PoB2's DPS. Say so when that leaves out a mechanic this build is made of."""
    missing = [g["mechanic"] for g in damage_coverage.for_build(get_pob_client(), build_id).get("mechanics") or [] if g["needs_answer"]]
    if not missing:
        return None
    check = " Re-measure your top picks with estimate_impale_combo before recommending them." if "Impale" in missing else " Check your top picks against that before recommending them."
    return f"PoB2's DPS leaves out {', '.join(missing)} on this build, so this ranking can be wrong for the real damage.{check}"


def _pick_main_skill(build_id: str, choose: Callable[[list[dict[str, Any]]], dict[str, Any] | None] | None = None) -> list[dict[str, Any]]:
    """Measure every skill of an imported character and select the strongest one. PoB2 just selects the first it finds.
    `choose` picks another row, or None to leave the selection as it is.

    In a totem, trigger or other meta gem the socketed skill is measured, because the gem itself deals no damage. Skills that items and
    passives grant count too. A finisher comes after the skills used all the time: PoB2 counts it used back to back."""
    client = get_pob_client()
    work = client.call("clone_build", source_build_id=build_id)["build_id"]
    rows: list[dict[str, Any]] = []

    def select(target: str, group: dict[str, Any], active: int) -> dict[str, Any]:
        return client.call("set_skill_group", build_id=target, group_index=group["index"], only_main=True, main_active_skill=active,
                           shown_weapon_set=group.get("effective_weapon_set"))["stats"]

    try:
        groups = [g for g in client.call("get_stats", build_id=work)["stats"]["skills"]
                  if g.get("enabled", True) and not g.get("default_attack") and g.get("gems") and (g["gems"][0].get("gem_id") or g.get("granted"))]
        for group in groups:
            if group.get("include_in_full_dps"):  # otherwise every minion shows the damage of all ticked skills together
                client.call("set_skill_group", build_id=work, group_index=group["index"], only_full_dps=False)
        for group in groups:
            carried = [a for a in group.get("active_skills") or [] if a.get("carried")]
            for active in [int(a["index"]) for a in carried] or [int(group.get("main_active_skill") or 1)]:
                offense = select(work, group, active)["offense"]
                if (offense.get("combined_dps") or 0) > 0:
                    name = group["gems"][0].get("name") or offense.get("main_skill_name")
                    row = {"skill": name, "group_index": group["index"], "combined_dps": round(offense["combined_dps"])}
                    if carried:
                        inside = next(a for a in carried if int(a["index"]) == active)
                        row.update(skill=inside.get("gem") or inside.get("name"), used_by=name, main_active_skill=active)
                        if trigger := offense.get("trigger"):
                            row["how_often"] = skill_sources.trigger_text(trigger, str(row["skill"]))
                    rows.append(row)
        finishers = rotation_cost._finishers([str(r["skill"]) for r in rows])
        for row in rows:
            if row["skill"] in finishers and "used_by" not in row:
                row["needs_first"] = finishers[row["skill"]]
        rows.sort(key=lambda r: ("needs_first" in r, -r["combined_dps"]))
        row = (choose(rows) if choose else rows[0]) if rows else None
        if row:
            best = next(g for g in groups if g["index"] == row["group_index"])
            select(build_id, best, int(row.get("main_active_skill") or best.get("main_active_skill") or 1))
    finally:
        client.call("delete_session", build_id=work)
    return rows


_MUCH_STRONGER = 3.0


def _find_damage_skill(res: dict[str, Any]) -> dict[str, Any]:
    """An export can have a buff, an empty totem placement or a trigger gem selected, which deals no damage. Select the skill that
    does (the one in the selected group first) and say so. A selected skill that deals damage stays; one far stronger is only named."""
    offense = res["stats"]["offense"]
    had, was = float(offense.get("combined_dps") or 0), str(offense.get("main_skill_name") or "no skill")
    group = next((g["index"] for g in res["stats"].get("skills") or [] if g.get("is_main")), None)
    picked: list[dict[str, Any]] = []

    def choose(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
        if had > 0:
            return None
        picked.append(next((r for r in rows if r["group_index"] == group), rows[0]))
        return picked[0]

    try:
        rows = _pick_main_skill(res["build_id"], choose)
        if picked:
            res = {**res, "stats": get_pob_client().call("get_stats", build_id=res["build_id"])["stats"]}
    except (RuntimeError, TimeoutError, KeyError, StopIteration):
        return res
    if not rows:
        return res

    def named(row: dict[str, Any]) -> str:
        return row["skill"] + (f" (used by {row['used_by']})" if row.get("used_by") else "")

    other = "If the player's main skill is another one in skill_dps, select its group with set_skill_setup before judging anything."
    if picked:
        return {**res, "skill_dps": rows, "main_skill_note": f"The export had {was} selected, which PoB2 measures at 0 damage, so {named(picked[0])} is now the main skill. {other}"}
    if rows[0]["group_index"] != group and "needs_first" not in rows[0] and rows[0]["combined_dps"] >= _MUCH_STRONGER * had:
        return {**res, "skill_dps": rows, "main_skill_note": (
            f"The export has {was} selected ({had:,.0f} damage per second), but {named(rows[0])} deals {rows[0]['combined_dps']:,.0f}. "
            f"Ask the player which one is the main skill, or judge the stronger one. {other}")}
    return res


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
def start_here(task: str = "", class_name: str = "", weapon_type: str = "", playstyle: str = "", main_skill: str = "", mode: str = "creative",
               player_limits: dict[str, Any] | None = None, ascendancy: str = "", character: str = "", concern: str = "") -> dict[str, Any]:
    """Call this first when a player wants help with their character, a build or a guide.

    `task`: improve_character (the default route whenever the player has a character or a concern such as dying, low damage,
    mana or what to upgrade), leveling_guide, endgame_guide or change_build (only for a new build, guide or reroll).
    For improve_character pass `character` (use "export" for a code or link, "name" for a named character) and `concern` in the player's words when
    given; it returns only the missing questions and the steps to fix that character. Guides return the questions worth
    asking (with defaults), and matching rank, draft and guide fields. Use weapon_type="shield" for shield attacks,
    "mace and shield" for both hands, max_buttons for controller limits. Pass class_name, ascendancy, main_skill
    and playstyle (clear, boss, balanced). Pass hard requirements in player_limits: level (exact checkpoint),
    spirit (reservation ceiling), max_buttons, no_swap, no_uniques, no_minions (no_pets), no_totems, self_found, total_exalted and
    total_divines (each the total for all purchases in that currency, 0 allowed; never converted into each other). A price per item is
    not a total: pass it to find_upgrades as budget_exalted instead. Leave undecided fields blank. A big hammer is a Two Hand Mace. Choose standard for speed, creative by default or discovery for deep research."""
    return workflows.start_here(task, class_name, weapon_type, playstyle, main_skill, mode, player_limits, ascendancy, character, concern)


@mcp.tool()
def get_patch_info() -> dict[str, Any]:
    """Return the PoB2 and tree version, how fresh the data is, and the classes. If `setup_problems` is present, the
    installation is incomplete: tell the player the problem and its fix before anything else."""
    problems = health.setup_problems()
    if problems and not DB_PATH.exists():
        return {"setup_problems": problems}
    with _conn() as conn:
        info = db.get_patch_info(conn)
    return {"setup_problems": problems, **info} if problems else info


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
    """Search live PoE2 gems (retired gems excluded by default). Use crafting_level for cutting gems
    where available. `usable_from_character_level` is the earliest level at which a player can use the gem at all.
    gem_tier is the PoB tier (0 if unspecified), distinct from natural_max_level.
    gem_type: 'Support', or 'Active' for every non-support gem, or one kind such as 'Attack', 'Spell', 'Buff', 'Minion',
    'Warcry', 'Totem' or 'Mark'. An empty list means no gem matched."""
    with _conn() as conn:
        rows = db.search_gems(
            conn,
            query=query,
            gem_type=gem_type,
            weapon_type=weapon_type,
            limit=min(limit, 50),
            include_unavailable=include_unavailable,
        )
    for row in rows:
        if (level := progression_validation.usable_from_level(row["name"])) is not None:
            row["usable_from_character_level"] = level
        # Tier 0 means no uncut gem becomes it. Some names (Spark, Unleash) have a granted version next to the normal gem.
        if row.get("gem_type") != "Support" and not row.get("gem_tier") and not row.get("is_lineage"):
            if source := drafting._BOUND_MINIONS.get(row["name"]):
                row["availability"], row["obtained_from"] = "from_another_gem", source
                row["note"] = (f"No uncut gem becomes it directly: cut {source}, and using {source} on a monster gives you this skill for that monster. "
                               f"draft_stage takes {row['name']} as main_skill and picks a monster (payload names one).")
                continue
            row["availability"] = "granted_only"
            row["note"] = "No uncut gem becomes this skill. An item, passive or other gem has to grant it."
            with _conn() as conn:
                sources = [skill_sources.describe_grant(g) for g in skill_sources.grants(conn, row["name"])]
            if sources:
                row["granted_by"] = sources[:6]
                row["note"] += " draft_stage takes it as main_skill and allocates or equips a source."
    return rows


@mcp.tool()
def search_uniques(
    query: str = "",
    slot: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search PoE2 1.0 unique items by name, base type, slot, or modifier text."""
    with _conn() as conn:
        found = db.search_uniques(conn, query=query, slot=slot, limit=min(limit, 50))
        # "Sword" as the slot means the item class, and so does a whole query that found nothing. A query that found
        # items (one whose text mentions swords) keeps them. Some weapon classes have no uniques in PoB2's data at all.
        for asked, decides in ((slot, True), (query, not slot)):
            word = singular(re.sub(r"^(?:one|two)[- ]hand(?:ed)? ", "", str(asked or "").strip().lower()))
            if not decides or word not in ("sword", "axe", "mace", "dagger", "claw", "flail", "spear", "bow", "crossbow", "wand", "staff", "sceptre"):
                continue
            if not conn.execute("SELECT 1 FROM uniques WHERE LOWER(item_class) LIKE ? LIMIT 1", (f"%{word}%",)).fetchone():
                if asked is slot or not found:
                    raise ValueError(
                        f"PoB2's data has no {word} uniques for this patch, so none can be recommended or measured. "
                        "Use a rare weapon: equip_realistic_gear picks one, and find_upgrades links a trade search for it."
                    )
        return found


@mcp.tool()
def search_passives(
    query: str = "",
    node_type: str | None = None,
    ascendancy: str | None = None,
    limit: int = 25,
    class_name: str | None = None,
) -> list[dict[str, Any]]:
    """Search passives by node_type, ascendancy or class_name. class_name accepts a class or ascendancy.
    node_type is Normal, Notable, Keystone, Socket (a jewel socket), ClassStart or AscendClassStart. The small attribute
    nodes are Normal nodes named 'Attribute': search query='Attribute'. Unknown names are rejected.
    matched_class_variants identifies matching versions of a shared node."""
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
    max_level: int | None = None,
) -> dict[str, Any]:
    """Search PoE2 item bases and Runes / Soul Cores (`kind`: 'all', 'bases', or 'runes').

    Bases are listed from the highest level requirement down. For a leveling character pass `max_level` with the character
    level, e.g. slot_or_type='bow', max_level=14."""
    with _conn() as conn:
        return db.search_bases_and_runes(
            conn, query=query, kind=kind, slot_or_type=slot_or_type, limit=min(limit, 50), max_level=max_level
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
    """Find uniques, keystones, ascendancies, skills, and supports that mechanically synergize with `query`.

    `entity_types` narrows the kinds: unique, keystone, ascendancy, notable, skill, support ("passive" means notable and keystone).
    A match only shares a mechanic: check each one's own text for what it cannot support (minions, totems, a weapon)."""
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
    """Create a new live Path of Building 2 character.

    The resistance penalty and the quest rewards (such as Spirit) follow from the level. `progression_profile` sets another
    point in the campaign: act1_early, act1_end, act2_trial1, act2_end, act3_end, act4_end, endgame or pinnacle."""
    assumed, by_level = profiles.campaign_state(level)
    cfg = profiles.build_progression_config(progression_profile) if progression_profile else by_level
    res = get_pob_client().call(
        "create_build",
        class_name=class_name,
        ascendancy=ascendancy,
        level=level,
        name=name,
        build_id=build_id,
        config=cfg,
    )
    upgrades.BUILD_ORIGIN.pop(str(res["build_id"]), None)
    return {"build_id": res["build_id"], "progression": progression_profile or assumed, "stats": _compact_stats(res["stats"])}


@mcp.tool()
def import_build(
    code_or_xml: str,
    name: str | None = None,
    build_id: str | None = None,
) -> dict[str, Any]:
    """Import an existing PoB2 share code, pobb.in URL, or XML string into a live session.

    When the skill selected in the export deals no damage, the strongest skill is selected instead: read `main_skill_note` and `skill_dps`."""
    res = get_pob_client().call("import_build", code_or_xml=code_or_xml, name=name, build_id=build_id)
    upgrades.BUILD_ORIGIN.pop(str(res["build_id"]), None)
    res = _find_damage_skill(res)
    return {"build_id": res["build_id"], **{k: res[k] for k in ("main_skill_note", "skill_dps") if k in res}, "stats": _compact_stats(res["stats"])}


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
    """Refresh a live PoE2 character on request via isolated background Path of Building (PoE2) and return compact stats.

    Read `import_warnings` first: it lists what the import had to assume or could not bring in (campaign rewards,
    granted items, a weapon worn in both sets). Tell the player about them before you judge the numbers.
    `equipment` lists every item with its stats, so name the weakest piece and the stat to replace. `skill_dps` is PoB2's
    sustained DPS for each skill; the strongest one is selected as the main skill. Then call `find_upgrades` for what to improve.
    """
    res = saved_builds.run_pob_refresh_action("refresh", name=name)
    if res.get("ok") and res.get("build_id"):
        origin: dict[str, Any] = {}
        upgrades.BUILD_ORIGIN[str(res["build_id"])] = origin
        # The league is kept as the game names it and matched to a trade league when links are made, so a refresh
        # while the trade site is down does not pin a league that has since ended.
        origin["league"] = res.get("league")
        if not trade_search.can_trade(res.get("league")):
            origin["can_trade"] = False
        elif trade := trade_search.trade_league_for(res.get("league")):
            res["trade_league"] = trade
        notes = res.get("import_notes") or {}
        if missing := notes.get("passives_not_loaded"):
            origin["passives_not_loaded"] = int(missing.get("not_loaded") or 0)
        if dropped := notes.get("items_not_imported"):
            origin["missing_items"] = len(dropped)
        if hands := notes.get("weapon_sets_without_main_hand"):
            origin["check_weapon_sets"] = tuple(hand["set"] for hand in hands if not hand.get("assumed_shared"))
        try:
            res["skill_dps"] = _pick_main_skill(res["build_id"])
        except (RuntimeError, TimeoutError, KeyError):
            return res  # The character itself came in; only the ranking is missing.
        res["stats"] = _compact_stats(get_pob_client().call("get_stats", build_id=res["build_id"])["stats"], include_item_mods=True)
    return res


@mcp.tool()
def clone_build(
    source_build_id: str,
    new_build_id: str | None = None,
) -> dict[str, Any]:
    """Clone a build into a separate variant. Omit new_build_id for a fresh ID.

    An explicit ID replaces any other build at that ID. The source ID returns the original unchanged.
    """
    res = get_pob_client().call("clone_build", source_build_id=source_build_id, new_build_id=new_build_id)
    if source_build_id in upgrades.BUILD_ORIGIN:
        upgrades.BUILD_ORIGIN[str(res["build_id"])] = dict(upgrades.BUILD_ORIGIN[source_build_id])
    else:
        upgrades.BUILD_ORIGIN.pop(str(res["build_id"]), None)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def set_class_and_level(
    build_id: str,
    class_name: str | None = None,
    ascendancy: str | None = None,
    level: int | None = None,
    progression_profile: str | None = None,
) -> dict[str, Any]:
    """Change class, ascendancy, or character level on a live PoB2 build.

    A new level also sets the resistance penalty and the quest rewards a character of that level has (see `progression`).
    `progression_profile` sets another point in the campaign, with the same names as in create_build."""
    client = get_pob_client()
    res = client.call(
        "set_class",
        build_id=build_id,
        class_name=class_name,
        ascendancy=ascendancy,
        level=level,
    )
    out: dict[str, Any] = {"build_id": res["build_id"]}
    if level is not None or progression_profile:
        if progression_profile:
            out["progression"], cfg = progression_profile, profiles.build_progression_config(progression_profile)
        else:
            out["progression"], cfg = profiles.campaign_state(int(level or 1))
        res = client.call("set_config", build_id=res["build_id"], config=cfg)
    return {**out, "stats": _compact_stats(res["stats"])}


_ASC_REFUSED = re.compile(r"This change would use (?P<used>\d+) (?P<kind>(?:secondary )?ascendancy) points, but a character has \d+")


@mcp.tool()
def modify_passives(
    build_id: str,
    alloc_nodes: list[int | str] | None = None,
    dealloc_nodes: list[int | str] | None = None,
    attr_switches: dict[str, str | int] | None = None,
    weapon_set: int = 0,
    passive_choices: dict[str, str | int] | None = None,
) -> dict[str, Any]:
    """Allocate or deallocate passive nodes (by ID or exact name; auto-paths shortest route) and switch Attribute travel nodes.

    `attr_switches` maps the ID of an allocated Attribute node to 'str', 'dex' or 'int', e.g. {"55342": "dex"}. Entries that
    cannot be applied are listed in the returned stats' `warnings`.
    `passive_choices` picks the option of a passive that offers several, by node name or ID, e.g.
    {"Lessons in War": "Brinerot"} or {"Brew Concoction": "Fulminating Concoction"}. Without it the first option is used.
    `points_spent` is the net change, including the travel nodes on the way to a distant passive.
    To follow an `optimize_passives` row, pass its name here. Attribute nodes on the way give Strength until you switch them.
    An anoint is not a tree point: put it on the amulet with `equip_item(build_id, anoint="Name")`.
    """
    with _conn() as conn:
        alloc_ids = db.resolve_passive_ids(conn, alloc_nodes or [])
        dealloc_ids = db.resolve_passive_ids(conn, dealloc_nodes or [])
        choices = {str(db.resolve_passive_ids(conn, [node])[0]): pick for node, pick in (passive_choices or {}).items()}
    before = get_pob_client().call("get_stats", build_id=build_id)["stats"]["character"]
    try:
        res = get_pob_client().call(
            "modify_passives",
            build_id=build_id,
            alloc_ids=alloc_ids,
            dealloc_ids=dealloc_ids,
            attr_switches=attr_switches or {},
            weapon_set=weapon_set,
            passive_choices=choices,
        )
    except RuntimeError as exc:
        # PoB2 refuses a change that would spend more ascendancy points than a character has, and keeps the build as it was.
        if not (m := _ASC_REFUSED.search(str(exc))):
            raise
        asc = int(m["used"])
        return {
            "ok": False,
            "error": "ascendancy_over_budget",
            "build_id": build_id,
            "ascendancy_over_budget": f"This change would use {asc} {m['kind']} points, but a character gets {optimizer.MAX_ASCENDANCY_POINTS}. "
                                      f"Nothing was changed. Remove {asc - optimizer.MAX_ASCENDANCY_POINTS} of them in the same call, or pick a closer passive.",
            "message": str(exc)[m.start():].strip(),
            "points_spent": {"passive": 0, "ascendancy": 0},
        }
    after = res["stats"]["character"]
    spent = {
        kind: int(after.get(f"{kind}_points_used") or 0) - int(before.get(f"{kind}_points_used") or 0)
        for kind in ("passive", "ascendancy")
    }
    out = {"build_id": res["build_id"], "points_spent": spent, "stats": _compact_stats(res["stats"])}
    if (asc := int(after.get("ascendancy_points_used") or 0)) > optimizer.MAX_ASCENDANCY_POINTS:
        out["ascendancy_over_budget"] = f"{asc} ascendancy points are used, but a character gets {optimizer.MAX_ASCENDANCY_POINTS}. Remove {asc - optimizer.MAX_ASCENDANCY_POINTS}."
    used, level = int(after.get("passive_points_used") or 0), int(after.get("level") or 0)
    if level and used > (most := progression_validation.most_passive_points(level)):
        out["over_budget"] = (
            f"{used} passives are allocated, but a level {level} character has at most {most} points with every campaign quest done. "
            "Remove some, unless the difference is passives that only one weapon set uses or extra points from an item."
        )
    return out


@mcp.tool()
def set_skill_setup(
    build_id: str,
    gems: list[dict[str, Any] | str] | None = None,
    group_index: int | None = None,
    label: str | None = None,
    slot: str | None = None,
    set_as_main: bool | None = None,
    include_in_full_dps: bool | None = None,
    weapon_set: int | None = None,
    main_active_skill: int | None = None,
    stat_set_index: int | str | None = None,
    skill_part: int | None = None,
    remove: bool = False,
) -> dict[str, Any]:
    """Add, update, or remove a socket group. Omit `group_index` to add one; the reply's `group_index` is where it ended up.
    When you change an existing group, everything you leave out (gems, label, weapon set, Full DPS) stays as it is.
    A new skill becomes the main one, unless the main skill deals damage and the new one deals none or is a persistent buff (a Herald or aura, even with a little damage of its own; a persistent minion, companion or meta gem that casts other skills is not a buff and becomes the main skill as usual). Changing an existing group keeps the main skill as it is; pass set_as_main=true to switch.
    `level` is the gem level, not the character level. Leave it out to get the highest one this character's level and attributes allow
    (reduced gem attribute requirements and Adaptive Capability included). A gem already in the group keeps its level, quality
    and enabled state when you name it again without them.
    To support a skill granted by an item or passive, pass that skill's current group_index with the skill first (`gems`: list of names or {'name', 'gem_id', 'variant_id', 'level', 'quality', 'count', 'enabled', 'stat_set_index', 'skill_part', 'stage_count'}). `stage_count` sets how many stages a held skill is released at."""
    known = _GEM_KEYS
    unknown = sorted({k for g in gems or [] if isinstance(g, dict) for k in g} - known)
    if unknown:
        return {
            "ok": False,
            "error": "unknown_gem_key",
            "message": f"Unknown gem key(s): {', '.join(unknown)}. Use: {', '.join(sorted(known))}. Nothing was changed.",
        }
    client = get_pob_client()
    keep_main: dict[str, Any] | None = None
    buff_kept = False
    if remove:
        if group_index is None:
            raise ValueError("group_index is required when remove=True.")
        res = client.call("remove_skill_group", build_id=build_id, group_index=group_index)
    else:
        was = client.call("get_stats", build_id=build_id)["stats"]
        groups = was.get("skills", []) if group_index is not None else []
        if group_index is None and set_as_main is None and float(was["offense"].get("combined_dps") or 0) > 0:
            keep_main = next((g for g in was.get("skills") or [] if g.get("is_main")), None)
            # A Herald, aura or other persistent buff can show a little damage of its own, but the skill it helps stays the main one.
            if keep_main and _is_persistent(gems):
                set_as_main = False
                buff_kept = True
        current = next((g for g in groups if g["index"] == group_index), None)
        if gems is not None and current is not None:
            # A gem named again keeps the level, quality and enabled state it had in this group, unless new ones are given:
            # a gem the player switched off stays off when named again without an `enabled` flag.
            had = {str(g.get("name") or "").strip().lower(): g for g in current.get("gems") or []}
            kept = []
            for gem in gems:
                spec = {"name": gem} if isinstance(gem, str) else dict(gem)
                old = had.get(str(spec.get("name") or "").strip().lower())
                if old:
                    spec.update({k: old[k] for k in ("level", "quality", "enabled") if spec.get(k) is None and old.get(k) is not None})
                kept.append(spec)
            gems = kept
        if gems is None:
            if current is None:
                raise ValueError("Pass `gems`, or the `group_index` of an existing group to change its other settings.")
            replaced = {k for k, v in (("stat_set_index", stat_set_index), ("skill_part", skill_part)) if v is not None}
            gems = [
                {k: v for k, v in g.items() if k in known and v is not None and not (k in replaced and not g.get("support"))}
                for g in current["gems"]
            ]
        if current:
            label = current.get("label") if label is None else label
            include_in_full_dps = current.get("include_in_full_dps") if include_in_full_dps is None else include_in_full_dps
            main_active_skill = current.get("main_active_skill") if main_active_skill is None else main_active_skill
            if set_as_main is None:
                set_as_main = bool(current.get("is_main"))  # changing a group does not make it the main skill
        char_level = int(was["character"].get("level") or 0)
        # Before the tree is spent the attributes say nothing yet: a new level 85 build has 37 Dexterity.
        spent = int(was["character"].get("passive_points_used") or 0) >= progression_validation.usual_passive_points(char_level) * 0.75
        gems = _with_gem_levels(gems, char_level, _gem_attributes(was) if spent else None)
        res = client.call(
            "set_skill_group",
            build_id=build_id,
            group_index=group_index,
            gems=gems,
            label=label or "",
            slot=slot,
            set_as_main=set_as_main is not False,
            include_in_full_dps=bool(include_in_full_dps),
            weapon_set=weapon_set,
            main_active_skill=main_active_skill or 1,
            stat_set_index=stat_set_index,
            skill_part=skill_part,
        )
    if keep_main and not float(res["stats"]["offense"].get("combined_dps") or 0):
        added = res["stats"].get("group_index")
        out = set_skill_setup(build_id, group_index=keep_main["index"], set_as_main=True)
        return {**out, "group_index": added, "main_skill_kept": f"The new skill deals no damage of its own, so {keep_main['gems'][0]['name']} stays the main skill."}
    out = {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}
    if res["stats"].get("group_index"):
        out["group_index"] = res["stats"]["group_index"]
    if buff_kept and keep_main:
        out["main_skill_kept"] = (f"The new skill is a persistent buff, so {keep_main['gems'][0]['name']} stays the main skill. "
                                  "Pass set_as_main=true to measure the buff itself.")
    if res["stats"].get("used_granted_group"):
        out["note"] = "An item or passive already grants this skill, so its own group was changed instead of adding a second copy."
    level = int((res["stats"].get("character") or {}).get("level") or 0)
    names = [str(g.get("name") or "") if isinstance(g, dict) else str(g) for g in gems or []]
    early = [f"{n} (level {need})" for n in names if level and (need := progression_validation.usable_from_level(n)) and need > level]
    too_high = [
        f"{g['name']} level {g['level']} (highest is {best})"
        for g in gems or []
        if isinstance(g, dict) and g.get("level") and (best := progression_validation.best_gem_level(str(g.get("name") or ""), level)) and int(g["level"]) > best
    ]
    if too_high:
        out["gem_levels_too_high"] = f"A character at level {level} cannot use: {', '.join(too_high)}. `level` means gem level here."
    if early:
        out["too_early"] = f"A level {level} character cannot use these yet, whatever gem level you set: {', '.join(early)}. Pick others for this stage."
    return out


@mcp.tool()
def evaluate_build_scenarios(
    build_id: str,
    progression_profile: str = "endgame",
    mapping_config: dict[str, Any] | None = None,
    boss_config: dict[str, Any] | None = None,
    ambush_stat_set: int | str | None = "Ambushing",
) -> dict[str, Any]:
    """Evaluate Mapping, Sustained Boss, and secondary/Ambush stat sets on an isolated clone using accurate campaign quest rewards."""
    if rejected := _config_problems(build_id, mapping_config, boss_config):
        return rejected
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
    simulation_only: bool = False,
    anoint: str = "",
) -> dict[str, Any]:
    """Equip a rare/custom item (`raw_text`), equip a Patch 1.0 unique by `unique_name`, or unequip `slot_name`.

    Use one `Rune: Soul Core of Tacati` line per socket for that soul core. Use search_bases_and_runes
    for exact names. Do not put a modifier such as +13% to Chaos Resistance in the name field.

    `anoint` alone anoints the worn amulet with that passive (replacing its anoint) and returns the oils it takes; it costs
    no passive points. It cannot be combined with `raw_text`, `unique_name` or `unequip`: equip the amulet first, then call
    again with `anoint` only. `find_upgrades` with areas=['anoint'] measures every anoint first.

    A `raw_text` item is checked first and returned as `item_validation`. Gear with impossible rolls, too many affixes
    or mods its base cannot have is not equipped; each finding says what the limit is. Pass `simulation_only=True` to
    test it anyway. Guides refuse such gear unless the stage sets `simulation_only`.
    """
    item_validation: dict[str, Any] | None = None
    # Refuse a mix before anything changes: an anoint with an item would otherwise be dropped in silence.
    if anoint.strip() and (raw_text.strip() or unique_name.strip() or unequip):
        given = ", ".join(n for n, v in (("raw_text", raw_text.strip()), ("unique_name", unique_name.strip()), ("unequip", unequip)) if v)
        raise ValueError(f"`anoint` cannot be combined with {given}. Nothing was changed. Equip the amulet first, then call equip_item "
                         "again with only build_id and anoint.")
    if anoint.strip() and slot_name.strip() and slot_name.strip().lower() != "amulet":
        raise ValueError(f"Only an amulet can be anointed, not {slot_name.strip()}. Nothing was changed. Leave slot_name out or use Amulet.")
    client = get_pob_client()
    if anoint.strip():
        with _conn() as conn:
            row = conn.execute(
                "SELECT name, anoint_recipe_json FROM passives WHERE lower(name) = lower(?) AND anoint_recipe_json NOT IN ('', '[]')",
                (anoint.strip(),),
            ).fetchone()
        if row is None:
            raise ValueError(f"'{anoint}' cannot be anointed. Pick a notable from find_upgrades(areas=['anoint']) or search_passives (anoint_recipe).")
        if not (client.call("get_stats", build_id=build_id)["stats"].get("equipment") or {}).get("Amulet"):
            raise ValueError("No amulet is equipped. Equip one first, then anoint it.")
        upgrades._apply_anoint(client, build_id, row["name"])
        stats = client.call("get_stats", build_id=build_id)["stats"]
        return {"build_id": build_id, "anointed": row["name"], "oils": json.loads(row["anoint_recipe_json"]), "stats": _compact_stats(stats)}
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
        if raw_text:
            item_validation = guide_preflight.validate_raw_item(raw_text)
            if item_validation["obtainable"] is False and not simulation_only:
                item_validation["note"] = "Correct the lines in `findings`, or pass simulation_only=True to test impossible gear."
                return {"build_id": build_id, "equipped": False, "item_validation": item_validation}
        res = client.call("equip_item", build_id=build_id, raw_text=item_raw, slot_name=slot_name)
    out = {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}
    if not unequip:
        out["equipped_slot"] = res["stats"].get("equipped_slot")
        if old := res["stats"].get("replaced_item"):
            out["replaced_item"] = old
    if item_validation is not None:
        out["item_validation"] = item_validation
    return out


def _config_problems(build_id: str, *configs: dict[str, Any] | None) -> dict[str, Any] | None:
    """An error reply when PoB2 would ignore any of these config inputs, else None."""
    given = [c for c in configs if c]
    if not given:
        return None
    options = get_pob_client().call("config_options", build_id=build_id)["options"]
    problems = [p for c in given for p in profiles.check_config_inputs(c, options)]
    if not problems:
        return None
    return {"ok": False, "error": "invalid_config_input", "message": " ".join(problems) + " Nothing was changed."}


@mcp.tool()
def set_config(
    build_id: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Set PoB2 Config tab inputs (e.g. enemyIsBoss='Pinnacle', conditionCritRecently=True, useFrenzyCharges=True, multiplierRage=30).

    Unknown names or values are rejected with suggestions and nothing is changed. Pass null to reset an input.
    """
    if rejected := _config_problems(build_id, config):
        return rejected
    res = get_pob_client().call("set_config", build_id=build_id, config=config)
    return {"build_id": res["build_id"], "stats": _compact_stats(res["stats"])}


@mcp.tool()
def get_build_stats(
    build_id: str,
    include_allocated_node_ids: bool = False,
    include_item_mods: bool = False,
    mapping_uptime: float | None = None,
    mapping_skills: list[str] | None = None,
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
) -> dict[str, Any]:
    """Return full PoB2 offense, defense, Spirit, EHP, max hit, resistances, skills, gear, and warnings.

    When a skill has separate hit and damage-over-time views, action_window compares rotations on copies.
    Set active_seconds (safe time to cast) and period_seconds (time between openings). The default example
    is one second in four. Report curse activation delay separately from steady-state damage.
    setup_check compares manual effects on copies. Optional mapping_uptime (0 to 1) estimates the share of
    main skill uses with the named mapping_skills active against normal monsters. Omission means unknown.
    Skill entries leave out default values: a gem without `enabled`, `quality` or `count` is enabled, has 0 quality and
    counts once. `include_item_mods` adds the stats on every equipped item.

    `damage_not_counted` lists the damage PoB2 leaves out of the DPS shown, by mechanic. Read it before quoting or
    comparing DPS: a guide must answer every entry in `damage_gaps`. `counted_but_has_no_effect` is damage to remove.

    Quote `dps_to_quote`: `main_skill` is what the main skill itself deals to a lone boss, `whole_build` the loop it is part of with
    the split by skill (that is what is graded), `pob2` what PoB2 shows.
    `reachable_damage` is what the build can keep up on a lone boss from an empty start: charges, corpses, Glory,
    cooldowns and placement limits taken off, the skill's own second hit, stages and Shock added, each with its arithmetic.
    What each number is:
    - `reachable_boss_dps`: the best button loop that uses the main skill, all its skills together. `loop` says what to press.
    - `split`: that same total by skill. `main_skill_dps` is the main skill's own part (`main_skill` names it: the socketed
      skill when a trigger or totem gem is selected). Quote this one when you say what the skill deals, never the total.
    - `better_without`: another skill of the build that deals more when used alone. It is not in the other numbers: tell the
      player, because the main skill is then not worth using on a boss.
    - `sheet_dps`: PoB2's combined_dps, which counts the skill as always ready. Do not compare builds on it.
    Give the `range` (`main_skill_range` for the main skill) when `confidence` is "estimated", or `range_decided_by` when that
    is there: then one unknown thing decides the number and the range says little.
    `needs` names something the skill cannot work without and this build lacks (corpses, charges): fix that first. With
    `confidence` "none" the numbers are null: say why (`loop`), and do not present combined_dps as what the build deals."""
    client = get_pob_client()
    if not 0 < active_seconds <= period_seconds < float("inf"):
        raise ValueError("Use a positive active_seconds at most period_seconds.")
    res = client.call("audit_unparsed_mods", build_id=build_id)  # carries the stats too, so PoB2 calculates once
    out = {"build_id": res["build_id"], "stats": _compact_stats(res["stats"], include_node_ids=include_allocated_node_ids, include_item_mods=include_item_mods)}
    from poe2_mcp.condition_checks import measure_curses, measure_setup

    out["dps_to_quote"] = _dps_to_quote(out["stats"])
    missing = damage_coverage.summarize(res)
    setup = measure_setup(client, build_id, res["stats"], measure_curses(client, build_id, res["stats"]),
                          mapping_uptime, mapping_skills, coverage=missing)
    if setup:
        out["setup_check"] = setup
        if setup.get("unverified"):
            out["dps_to_quote"] = {"main_skill": None, "all_skills_together": None, "note": setup["unverified"]}
        elif out["dps_to_quote"].get("main_skill") is not None:
            out["dps_to_quote"] = {
                **({"totems_allowed": n} if (n := out["dps_to_quote"].get("totems_allowed")) else {}),
                "main_skill": round(setup["without_setup"], 1), "all_skills_together": None,
                "with_setup": round(setup["with_setup"], 1),
                "mapping_estimate": (setup.get("mapping") or {}).get("dps"),
                "note": (f"Configured DPS includes {', '.join(setup['skills'])}. For ordinary damage use "
                         f"{setup['without_setup']:,.1f} DPS without those skills. See setup_check for the button tests."),
            }
    name = res["stats"]["offense"].get("main_skill_name")
    if name in ("Blade Vortex", "Duplicity"):
        quote = out["dps_to_quote"]
        quote.clear()
        quote.update(snapshot_dps=res["stats"]["offense"].get("combined_dps"), main_skill=None, all_skills_together=None)
        if name == "Blade Vortex":
            producer = any(impale._INFLICTS_RE.search(line.get("line", "")) for line in res.get("gems", []))
            quote["note"] = ("Check the selected Impale source and its actual hit rate. " if producer else
                             "No Impale source detected for Extraction. ") + (
                "PoB's Blade Vortex snapshot is not cycle DPS. Start from zero stacks on a lone boss. "
                "Measure setup time, timed extractions and blade uptime before comparing it to ordinary attacks.")
        else:
            quote["note"] = "Duplicity requires incoming hits. Its snapshot cannot establish sustained damage."
    out["reachable_damage"] = headline.measure(client, build_id, res["stats"])
    if name not in ("Blade Vortex", "Duplicity") and not setup.get("unverified"):
        out["dps_to_quote"] = headline.quote(out["dps_to_quote"], res["stats"], out["reachable_damage"])
    out["damage_not_counted"] = {"note": damage_coverage.NOTE, **missing} if missing else {"note": "Nothing: PoB2 counts every damage line it found on this build."}
    from poe2_mcp.skill_windows import measure_window
    window = measure_window(client, build_id, res["stats"], active_seconds=active_seconds, period_seconds=period_seconds)
    if window:
        out["action_window"] = window
    if window.get("best"):
        note = "The selected stat set omits another damage component. Read action_window before quoting damage."
        out["dps_to_quote"]["note"] = note
        out["damage_not_counted"]["note"] = note
    return out


def _dps_to_quote(stats: dict[str, Any]) -> dict[str, Any]:
    """Which of PoB2's damage numbers to quote, because three different ones sit side by side."""
    off = stats.get("offense") or {}
    name = off.get("main_skill_name") or "the main skill"
    main = float(off.get("combined_dps") or 0)
    full = float(off.get("full_dps") or 0)
    ticked = [g for g in stats.get("skills") or [] if g.get("include_in_full_dps") and g.get("enabled", True)]
    main_ticked = any(g.get("is_main") for g in ticked)
    words = (
        f"combined_dps ({main:,.0f}) is {name} used without a pause: its hits plus the ailments PoB2 counts. total_dps is the hits alone."
    )
    if off.get("shows_average_damage"):
        words = (
            f"combined_dps is {main:,.0f} per second. PoB2 shows {name}'s damage per use: average_damage ({float(off.get('average_damage') or 0):,.0f}) is one use, "
            "and combined_dps is that at the rate the skill can be used. Quote average_damage only when you talk about one use, such as a finisher."
        )
    all_skills = main
    trigger = off.get("trigger") or {}
    carrier = next((g for g in stats.get("skills") or [] if g.get("is_main")), {})
    if trigger:
        words = f"combined_dps is {main:,.0f}. " + skill_sources.trigger_text(trigger, name) + (f" {trigger['note']}" if trigger.get("note") else "")
    elif next((a for a in carrier.get("active_skills") or [] if a.get("carried") and a["index"] == carrier.get("main_active_skill")), None):
        words += f" {name} is used by {carrier['gems'][0]['name']}, not by the player."
    if trigger.get("other_skills_dps"):
        pass  # the skills ticked for Full DPS are already in combined_dps
    elif full > 0 and str((off.get("minion") or {}).get("note") or "").startswith("combined_dps is all the minions"):
        words = f"combined_dps ({main:,.0f}) is every minion of the build together, already including full_dps."
    elif full > 0 and not off.get("shows_average_damage"):
        all_skills = full if main_ticked else full + main
        names = ", ".join(dict.fromkeys(str(e.get("name")) for e in off.get("full_dps_breakdown") or [] if e.get("name")))
        words += (
            f" full_dps ({full:,.0f}) adds up only the skills ticked for Full DPS ({names})"
            + ("." if main_ticked else f", and {name} is not one of them, so with everything together it is about {all_skills:,.0f}.")
        )
    if name != "the main skill" and (need := rotation_cost._finishers([name]).get(name)):
        words = (
            f"Do not quote combined_dps ({main:,.0f}) for {name}: it can only be used after you build up {need}, and PoB2 counts it used back to back. "
            f"Quote average_damage ({float(off.get('average_damage') or 0):,.0f}) as its damage per use, and make the skill that builds {need} the main one."
        )
        return {"main_skill": None, "damage_per_use": round(float(off.get("average_damage") or 0), 1), "all_skills_together": None, "note": words}
    trap_cd = float(off.get("trap_cooldown") or 0)
    if trap_cd > 0:
        uses = int(off.get("stored_uses") or 1)
        words += (
            f" {name} has a {trap_cd:g} s cooldown, so combined_dps counts one throw every {trap_cd:g} s, not the throwing speed."
            + (f" It stores {uses} uses, so a fight can open with {uses} throws at once: about {uses} x average_damage if all of them trigger on the same enemy. "
               "After that it is one throw per cooldown." if uses > 1 else "")
        )
    totems = float(off.get("totems_allowed") or 0)
    if totems > 1:
        hits = float(off.get("total_dps") or 0)
        words += (
            f" combined_dps is one totem's hits ({hits:,.0f}) plus ailments as PoB2 counts them. Up to {totems:.0f} can be placed at once, "
            f"so with all of them on the same enemies it is about {main + hits * (totems - 1):,.0f}."
        )
    return {"main_skill": round(main, 1), "all_skills_together": round(all_skills, 1), "note": words, **({"totems_allowed": int(totems)} if totems > 1 else {})}


@mcp.tool()
def explain_keywords(terms: list[str]) -> dict[str, Any]:
    """The game's own definition of each keyword (e.g. Impale, Spectral Impale, Neurotoxin, Surpassing Chance, Pre-mitigation Damage).

    Use it before describing or calculating any mechanic. Names mislead: Neurotoxin deals no damage itself, it paralyses and adds 20% Chaos damage taken.
    `related` names further keywords the rule depends on; terms the game does not define come back with close matches."""
    return keywords.explain(terms)


@mcp.tool()
def estimate_impale_combo(
    build_id: str,
    impale_group: int,
    extract_group: int,
    impale_weapon_set: int | None = None,
    extract_weapon_set: int | None = None,
    impales_extracted: float | None = None,
    impale_stat_set: int | None = None,
    extract_stat_set: int | None = None,
    compare_versions: bool = True,
) -> dict[str, Any]:
    """Estimate stacking Impales with one skill and ripping them out with another, which PoB2 leaves out entirely.

    Groups are skill `index` values from get_build_stats. Uses the actual weapon sets and selected skill variants
    unless overridden. Alternatives are separate. Timed extractions may withhold numbers. Returns damage per combo (not DPS) for one use, half the stack
    and the whole stack: weapon hits, extracted Impales, explosions and the Poison they feed. Extraction is counted per landed
    hit, never per press or second. A Spell (or another skill PoB2 reads without weapon hands) as a thrower is not measured, so
    `guide_numbers` is withheld (null) instead of zero. It is an estimate from the game's rules, not a PoB2 result, so say so in the guide."""
    return impale.estimate_impale_combo(
        get_pob_client(),
        build_id=build_id,
        impale_group=impale_group,
        extract_group=extract_group,
        impale_weapon_set=impale_weapon_set,
        extract_weapon_set=extract_weapon_set,
        impales_extracted=impales_extracted,
        impale_stat_set=impale_stat_set, extract_stat_set=extract_stat_set, compare_versions=compare_versions,
    )


# ---------------------------------------------------------------------------
# Optimization, Combat Loop Simulation, Mechanics Ledger & Guides
# ---------------------------------------------------------------------------


@mcp.tool()
def review_build(
    build_id: str,
    player_limits: dict[str, Any] | None = None,
    enemy: str = "Boss",
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
    baseline_build_id: str | None = None,
) -> dict[str, Any]:
    """Second pass before handing over a build. Replay its export in a disposable session.

    Supply the player's limits, target (Boss, Pinnacle or Uber), and safe casting window in seconds.
    For a proposed swap, pass baseline_build_id to check the full path cost against the original.
    Check the opener with no kills or charges. Test repairs on a clone and update your draft before
    running this again. Guide validation additionally checks required buttons, stage text and total price.
    No files are written. The review never applies changes to the original build.
    """
    from poe2_mcp.player_limits import check_limits, normalize_limits
    from poe2_mcp.pob_codec import drop_unequipped_items, encode_pob_code, strip_identifiers

    limits = normalize_limits(player_limits)
    client = get_pob_client()
    export = client.call("export_build", build_id=build_id)
    code = encode_pob_code(strip_identifiers(drop_unequipped_items(export["xml"])))
    review, stats, findings = build_review.replay(client, code, export["stats"], enemy=enemy, path="build",
                                                active_seconds=active_seconds, period_seconds=period_seconds)
    if stats:
        with _conn() as conn:
            findings.extend(check_limits(limits, None, stats, path="build", conn=conn))
            findings.extend(guide_preflight.finding("error", f"review_{p['kind']}", "build", p["message"]) for p in legality.of_build(conn, stats))
            if baseline_build_id:
                from poe2_mcp.discovery_experiment import budget_matched
                before = client.call("get_stats", build_id=baseline_build_id)["stats"]
                comparison = budget_matched(stats, before, conn,
                    candidate_audit=client.call("audit_unparsed_mods", build_id=build_id),
                    baseline_audit=client.call("audit_unparsed_mods", build_id=baseline_build_id))
                if before["character"]["level"] != stats["character"]["level"]:
                    comparison["comparable"] = False
                    comparison["reasons"].append("The levels differ.")
                review["point_comparison"] = comparison
                findings.extend(build_review.removed_supports(stats, before, conn=conn))
                if not comparison["comparable"]:
                    findings.append(guide_preflight.finding("error", "review_unequal_budget", "build",
                        " ".join(comparison["reasons"]), repair="Remove extra path points and recheck at the original level."))
    return {**guide_preflight.build_report(findings), **build_review.report([review], findings)}


@mcp.tool()
def find_upgrades(
    build_id: str,
    goal: str = "balanced",
    budget_exalted: float | None = None,
    areas: list[str] | None = None,
    active_seconds: float = 1.0,
    period_seconds: float = 4.0,
    self_found: bool = False,
    equipment_checked: bool = False,
    concern: str | None = None,
    keep_gear: bool = False,
    expected_skill: str | None = None,
    expected_level: int | None = None,
    keep_weapon: bool = False,
    keep_companion: bool = False,
) -> dict[str, Any]:
    """What would improve this build most? Measures it the way an experienced player checks a character.

    Read `advice.next_steps` first. Each step names the action, evidence and how to check it. When
    `purchases_held_back` is present, treat rankings as provisional until you fix the setup and measure again.
    Set equipment_checked=True only after verifying the missing gear against the game and correcting the copy.
    This applies to one call and leaves other setup warnings in place.
    Set self_found=True to skip shopping for any build, including imported codes. Check import warnings and
    the active weapon set before deciding whether a change fits. `fix_first` lists unused slots, unmet
    requirements, low resistances and gem levels. `upgrades` ranks realistic gear for every worn rare (with a trade link),
    every possible anoint and better supports, each with its measured gain in damage and toughness. `best_for_survival` ranks
    the same changes by toughness alone, so there is no need to run it again for a character that dies. `next_passives` are the best
    reachable passives. `goal`: 'damage', 'survival' or 'balanced'. `budget_exalted` is the highest price per item.
    For Essence Drain set active_seconds and period_seconds to the safe casting window and its repeat interval.
    It takes one or two minutes. `areas` limits it to some of 'gear', 'anoint', 'supports', 'passives' if your app stops long calls.
    `concern` is what the player is worried about, such as the `concern` start_here returns in preferences.find_upgrades (mana,
    long boss fights, companion, survival, boss, campaign); never put a character name, code or link in it. `keep_gear=True` keeps the worn items
    (no gear or anoint changes): use it when the player said to keep their gear. `keep_weapon=True` keeps only the weapon and
    `keep_companion=True` the companion. `expected_skill` is the main skill the player named and `expected_level` the level they
    asked about: the analysis holds its rankings when the build measures another skill or level. Pass the values start_here
    returns in preferences.find_upgrades unchanged."""
    # Only pass the new options when they are used, so the defaults stay those of the analysis itself.
    extra: dict[str, Any] = {}
    if concern is not None and str(concern).strip():
        extra["concern"] = str(concern).strip()
    if keep_gear:
        extra["keep_gear"] = True
    if expected_skill is not None and str(expected_skill).strip():
        extra["expected_skill"] = str(expected_skill).strip()
    if expected_level is not None:
        extra["expected_level"] = int(expected_level)
    if keep_weapon:
        extra["keep_weapon"] = True
    if keep_companion:
        extra["keep_companion"] = True
    with _conn() as conn:
        origin = upgrades.BUILD_ORIGIN.get(build_id, {})
        can_trade = not self_found and origin.get("can_trade") is not False
        found = upgrades.find_upgrades(
            get_pob_client(), conn, build_id, goal=goal, budget=budget_exalted, areas=areas or upgrades.AREAS,
            league=trade_search.trade_league_for(origin.get("league")) if can_trade and origin.get("league") else None,
            can_trade=can_trade, active_seconds=active_seconds, period_seconds=period_seconds, equipment_checked=equipment_checked,
            **extra,
        )
    if not can_trade:
        # A solo self-found character cannot buy: the items are what to look for in drops and crafts.
        for key in ("upgrades", "best_for_survival"):
            for row in found.get(key) or []:
                row.pop("trade_url", None)
        found["trade_note"] = "Trading is disabled for this analysis. Look for these stats on drops and crafts."
    return found


@mcp.tool()
def discover_builds(
    class_name: str, level: int = 85, weapon_type: str = "", main_skill: str = "", playstyle: str = "",
    ascendancy: str = "", mode: str = "creative", focus: str = "", detailed: bool = False,
    player_limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Explore before drafting. Keep all player choices. Use level 55 for campaign planning or 85 for maps.

    Standard returns a benchmark. Creative compares different mechanisms by default. Discovery digs deeper.
    Runs inexpensive PoB2 prototypes and optimizes the finalists. Set detailed=true for full evidence and test steps. Only the tested changes have measured gains.
    Use draft_stage to check real costs, defenses and playability. No saves, game installs or ledger writes.
    """
    from poe2_mcp.discovery import discover
    from poe2_mcp.player_limits import normalize_limits

    limits = normalize_limits(player_limits)
    level = limits.get("level", level)

    with _conn() as conn:
        result = discover(get_pob_client(), conn, class_name, level, weapon_type=weapon_type, main_skill=main_skill,
                        playstyle=playstyle, ascendancy=ascendancy, mode=mode, focus=focus, no_uniques=limits.get("no_uniques", False), player_limits=limits)
    if limits:
        result["player_limits"] = limits
        kept = []
        for finalist in result.get("finalists", []):
            args = finalist["draft_args"]
            if limits.get("no_uniques") and any(f["kind"] == "unique" for f in args.get("discovery_factors", [])):
                continue
            args["player_limits"] = limits
            kept.append(finalist)
        if "finalists" in result:
            removed = len(result["finalists"]) - len(kept)
            if removed:
                result["finalist_shortfall"] = result.get("finalist_shortfall", 0) + removed
            result["finalists"] = kept
    if not detailed:
        for c in result.get("concepts", []):
            c.pop("intervention", None)
            c["evidence"] = [{"source": e["source"], "text": e["text"][:180], "derived": e.get("derived", False)} for e in c["evidence"]]
            c["test"] = {k: v for k, v in c["test"].items() if k in {"pob_measurable", "conditions", "falsified_if"}}
    return result


@mcp.tool()
def investigate_mechanic(focus: str, class_name: str = "", role: str = "all", axis: str = "") -> dict[str, Any]:
    """Research a skill or mechanic from four independent angles. Pass all or mechanics, uniques, scaling or triggers.

    For scaling give the axis to investigate, such as mana or energy shield. Independent role briefs can be
    distributed by a host with permission to delegate. This server never starts another AI or contacts a provider.
    """
    from poe2_mcp.discovery import investigate

    with _conn() as conn:
        return investigate(conn, focus, class_name, role, axis)


@mcp.tool()
def scan_unusual_modifiers(query: str = "", changed_only: bool = False, limit: int = 20, kind: str = "") -> dict[str, Any]:
    """Find unusual wording across game data. After a patch use changed_only for leads from the last index rebuild."""
    from poe2_mcp.discovery_mining import scan_modifiers

    with _conn() as conn:
        return scan_modifiers(conn, query, changed_only=changed_only, limit=limit, kind=kind)


@mcp.tool()
def test_interaction(build_id: str, factor_a: dict[str, Any] | None = None, factor_b: dict[str, Any] | None = None) -> dict[str, Any]:
    """Measure baseline, A, B, and both on temporary copies of one PoB2 build. Omit both factors for accepted shapes.

    Use the actual proposed factors. Read comparison first for the gain over the best simpler setup, hit limit
    losses against baseline, and unmet requirements. Check sustainable uplift and independent gains separately.
    A missing modeled effect needs a falsifiable in-game test. Never treat missing output as proof of failure.
    """
    from poe2_mcp.discovery import comparison
    from poe2_mcp.discovery_experiment import factor_schema, run_experiment

    if factor_a is None or factor_b is None:
        return {"ok": False, "required": ["factor_a", "factor_b"], "factor_schema": factor_schema()}
    result = run_experiment(get_pob_client(), build_id, factor_a, factor_b)
    return {"comparison": comparison(result), **result}


@mcp.tool()
def search_discoveries(query: str = "", patch: str = "", status: str = "", limit: int = 20) -> dict[str, Any]:
    """Search local research before testing. Check evidence, patch, cost and reproducibility, including disproved ideas."""
    from poe2_mcp.discovery_records import search_discoveries as search

    return search(query, patch=patch, status=status, limit=limit)


@mcp.tool()
def record_discovery(record: dict[str, Any] | None = None, confirm_write: bool = False) -> dict[str, Any]:
    """Omit record to get the research schema. Only persist with explicit player permission and confirm_write=true.

    Record provenance, patch, required pieces, minimum investment, measured effects and steps to reproduce.
    Distinguish unverified, pob_tested, confirmed_in_game and disproved. PoB alone cannot establish in-game behavior.
    """
    from poe2_mcp.discovery_records import record_discovery as save, record_schema

    if record is None:
        return {"saved": False, "schema": record_schema()}
    return save(record, confirm_write=confirm_write)


@mcp.tool()
def rank_main_skills(
    class_name: str,
    level: int,
    ascendancy: str | None = None,
    weapon_type: str | None = None,
    top: int = 12,
    kind: str | None = None,
    playstyle: str = "",
    player_limits: dict[str, Any] | None = None,
    main_skill: str = "",
    payload: str | None = None,
) -> dict[str, Any]:
    """Which skills are strong at this level? Measures every skill gem the character can already use, each with a fitting weapon.

    Use it before choosing a main skill, above all for leveling: many skills that are good later do almost no damage early on.
    `weapon_type` limits it, e.g. 'Bow' or 'Quarterstaff'. `kind` limits it to one kind of skill: trap, totem, minion, spell,
    attack, projectile, melee, slam, strike, channelling, warcry or grenade. Pass playstyle='clear' for pack coverage,
    'boss' or 'balanced'. Stick to the requested class and weapon. Compare distinct options before choosing.
    `main_skill` measures one skill only, also a totem, trigger, spectre, companion or a skill granted by an ascendancy or item;
    `payload` is then the socketed skill or the monster (the best one is chosen without it). Give the ascendancy to see the skills it grants."""
    with _conn() as conn:
        return drafting.rank_main_skills(get_pob_client(), conn, class_name, level, ascendancy=ascendancy, weapon_type=weapon_type, top=top, kind=kind, playstyle=playstyle, player_limits=player_limits, main_skill=main_skill, payload=payload)


@mcp.tool()
def draft_stage(
    main_skill: str,
    level: int,
    class_name: str | None = None,
    ascendancy: str | None = None,
    from_build_id: str | None = None,
    price: str = "medium",
    weapon_type: str | None = None,
    stage_type: str | None = None,
    discovery_factors: list[dict[str, Any]] | None = None,
    player_limits: dict[str, Any] | None = None,
    payload: str | None = None,
) -> dict[str, Any]:
    """Build one complete guide stage in one call: weapon, supports, passive tree, ascendancy, aura, runes, gear, flasks and anoint.

    Pass a discover_builds finalist's draft_args intact. discovery_factors pins up to two verified
    supports, unique items or passive selections. Check the resulting stats and item costs.
    `main_skill` can be any skill a player can use: also a totem, trigger or other gem that carries a skill, a spectre or companion, a form,
    or a skill granted by an ascendancy, item or passive (the draft takes the source and says so). `payload` names the socketed skill,
    the monster, or the skill used with a form; without it the best one is chosen by measurement. 'Spell Totem + Comet' works too.
    Start every guide with this instead of assembling a build by hand. Give `class_name` for the first stage and `from_build_id`
    for the next ones, so that the passive tree grows instead of starting over. `level` is the level the stage ends at.
    `price`: 'cheap', 'medium' or 'expensive'. Returns the live build_id, a grade, what is still wrong, and `guide_stage`,
    the filled-in entry for the guide's `stages`. The result is an ordinary build: improve it with the other tools.
    Use start_here's player_limits. Resolve limit_findings before recommending a draft.
    Read damage_budget for sustained damage and resource costs. curse_check separates ordinary hits from cursed hits.
    When `defensive_swap` is present, explain the before/after damage, evasion, hit limits and mana budget. The selected
    gear needs a full Energy Shield for those hit limits. Allow time to recharge between hits. Drafting takes a few minutes."""
    with _conn() as conn:
        return drafting.draft_stage(
            get_pob_client(), conn, main_skill, level, class_name=class_name, ascendancy=ascendancy, from_build_id=from_build_id,
            price=price, weapon_type=weapon_type, stage_type=stage_type, discovery_factors=discovery_factors, player_limits=player_limits, payload=payload,
        )  # fmt: skip


@mcp.tool()
def equip_realistic_gear(
    build_id: str,
    price: str = "medium",
    weapon_base: str | None = None,
    slots: list[str] | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """Fill the empty gear slots of a build with items a player of its level can get, so you do not have to invent them.

    It picks bases, resistances up to the maximum, life and the damage mods that measure best, adds flasks and charms, and
    never makes an impossible item. Set the main skill first and name a `weapon_base` it can use. `price` is 'cheap', 'medium' or
    'expensive'; use a clone_build with replace=true for the next price step. Worn items stay unless `replace` is true."""
    with _conn() as conn:
        return gearing.equip_realistic_gear(get_pob_client(), conn, build_id, price=price, slots=slots, weapon_base=weapon_base, replace=replace)


@mcp.tool()
def optimize_supports(
    build_id: str,
    group_index: int | None = None,
    objective: str = "combined_dps",
    top_n: int = 10,
    max_candidates: int | None = None,
    fill_slots: int = 0,
    max_support_tier: int | None = None,
    progression_profile: str | None = None,
    max_mana_cost: float | None = None,
    include_lineage: bool = False,
    support_sockets: int | None = None,
    shock_source: bool | None = None,
) -> dict[str, Any]:
    """Rank compatible PoE2 support gems via live PoB2 simulation; set `fill_slots=5` to greedily build a full link.

    Set support_sockets to the actual limit (1 to 5). Set shock_source=True for the Shock starter,
    False only if another skill demonstrably supplies Shock. Leave it unset to infer from the links.
    Without `group_index` the build's main skill is used. If its support sockets are full, candidates are measured as
    swaps for an eligible current support (`replaces`). Check `current_supports` for inactive gems, conditional
    effects (`limited`) and protected effects (`not_measured_by_pob2`).
    Every compatible support is evaluated unless `max_candidates` is set. Use `progression_profile`
    (e.g. `act1_end`) or `max_support_tier` to keep campaign picks to obtainable Uncut Support tiers,
    and `max_mana_cost` to reject links whose per-use mana cost exceeds your budget.
    Conditional supports are listed in `usage_limited_supports`, not ranked, because PoB2 counts them as always on: ones that
    block the skill between uses (move, combo, glory: Hit and Run, Combo Finisher), cost flask charges (flask), make the skill
    spend charges, Rage or minion Life (spends), or help only one use in N (every).
    Compare unlimited_objective_delta with at_most_objective_delta when the frequency is known.
    For swaps, gain_beyond_removal isolates the new support's contribution. A socketed one-in-N support may have
    removal_scaled_to_share_of_uses for comparison. If every removal loses an effect PoB2 cannot measure,
    swaps_not_recommended lists the comparisons with loses_unmeasured_effect and top_supports is empty.
    `unmeasured_supports` have a damage effect PoB2 ignores, so a low rank says nothing about them. Judge them by their text.
    One skill takes only one support of a kind, but the same support may sit in several skills. Each socketed copy raises
    the attributes the gems need (`needs` when the character falls short). A lineage support, a rare drop, goes into one
    skill per character unless an item allows more. A filled link leaves them out unless `include_lineage` is true.
    A missing `delta_*` is 0. Check warnings, fill_stop_reason and link_alternatives for shorter links and skill limitations.
    """
    if support_sockets is not None and not 1 <= support_sockets <= 5:
        raise ValueError("support_sockets must be from 1 to 5.")
    with _conn() as conn:
        res = optimizer.optimize_supports(
            get_pob_client(),
            conn,
            build_id=build_id,
            group_index=group_index,
            objective=objective,
            top_n=top_n,
            max_candidates=max_candidates,
            fill_slots=fill_slots,
            max_support_tier=max_support_tier,
            progression_profile=progression_profile,
            max_mana_cost=max_mana_cost,
            include_lineage=include_lineage, support_sockets=support_sockets, shock_source=shock_source,
        )
    for key in ("top_supports", "recommended_added_links", "swaps_not_recommended"):
        rows = res.get(key) or []
        for row in rows:
            row.pop("gem_id", None)
            for name in [k for k, v in row.items() if k.startswith("delta_") and not v and k != "delta_combined_dps"]:
                del row[name]
        if rows:
            res[key] = saved_builds.rounded(rows)
    if caution := _ranking_caution(build_id):
        res["caution"] = caution
    return res


@mcp.tool()
def spend_passive_points(build_id: str, goal: str = "balanced") -> dict[str, Any]:
    """Spend every unused passive and ascendancy point of a build, always taking the passive that measures best per point.

    Set the main skill, a weapon and the ascendancy first. `goal`: 'damage', 'survival' or 'balanced'. The returned order also
    works as a leveling order. Existing passives stay. Refine the result with `optimize_passives` and `modify_passives`."""
    with _conn() as conn:
        return gearing.spend_passive_points(get_pob_client(), conn, build_id, goal=goal)


@mcp.tool()
def optimize_passives(
    build_id: str,
    max_distance: int = 7,
    objective: str = "balanced",
    top_n: int = 15,
    max_candidates: int = 45,
) -> dict[str, Any]:
    """Evaluate reachable Notables, Keystones, and Ascendancy notables in live PoB2 and rank by DPS/EHP per point.

    Read each row's `warning`. `no_measured_effect` lists passives PoB2 cannot judge: a 0 there does not mean useless."""
    with _conn() as conn:
        res = optimizer.optimize_passives(
            get_pob_client(),
            conn,
            build_id=build_id,
            max_distance=max_distance,
            objective=objective,
            top_n=top_n,
            max_candidates=max_candidates,
        )
    if caution := _ranking_caution(build_id):
        res["caution"] = caution
    return res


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
def simulate_encounter(
    build_id: str,
    scenario: dict[str, Any],
    flask_overrides: dict[str, Any] | None = None,
    combo: dict[str, Any] | None = None,
    trials: int = 20,
    seed: int = 0,
    trace_limit: int = 0,
) -> dict[str, Any]:
    """Test a player's actual attack windows, flask decisions and curse timing on a copy of a PoB2 build.

    Example scenario={"kind":"boss","target_life":50000,"active_seconds":1,"period_seconds":4}.
    Supply target_life per enemy or pack. Label estimates. Never infer it from the fight being tested.
    kind is mapping, rare, boss, pinnacle or emergency. Optional seconds (max 300), use_flasks, use_curse,
    mana_threshold, life_threshold, incoming_hit (raw physical, default 0), incoming_interval, dodge_chance,
    dodge_seconds. Mapping also takes packs, kills_per_pack and travel_seconds. Probabilities range from 0 to 1.
    For pinnacle, uber=true uses PoB2 Uber defenses. For an actual campaign target (boss, rare, mapping,
    emergency, never pinnacle or uber) enemy_defences takes the enemy's level (required, 1-85) and the known
    whole-number armour, evasion, fire_resist, cold_resist, lightning_resist and chaos_resist (-100..75).
    A supplied 0 overrides the build. Omitted values keep saved settings where present, otherwise PoB2's
    defaults. For example, {"level":1,"armour":3,"fire_resist":0} leaves evasion and other resistances alone.
    Supply the enemy's own resistances, not values after your penetration. enemy_target reads back what
    PoB2 applied and where each value came from. Boss and pinnacle can specify phases, a list of
    2-8 objects with life and optional pause_after in seconds. Phase life must sum to target_life.
    Incinerate accepts start_fuel_seconds. Assume full fuel only when the player can prepare it.
    Viper Strike models close-range stabs. Set bite_after_stabs to a positive integer to use a linked
    Viper's Bite after that many presses. bite_conversion selects all live regular poisons ("all")
    or just the damaging stacks ("strongest"). Both are hypotheses. Serpent hits, Ambush, Virulent
    Burst and Plague Bearer releases are omitted. Compare prediction.bite with alternatives.without_bite.
    Optional start_life and start_mana are absolute points at first control, at most the measured maxima.
    Life must be at least 0.000001. Mana can be zero. Omitted pools start full. Neither value resets between targets.
    use_basic_attack=true (default false) also measures the enabled weapon default attack PoB2 grants on the
    main skill's own weapon set (for example Dagger Stab beside Shroud, or Bow Shot) and swings it during
    mana or cooldown waits. With that option, pace_main_by_mana=true also spaces main starts by at least
    mana cost divided by positive passive mana regeneration. Compare alternatives.without_pacing for ordinary
    fallback and without_basic_attack for the main skill alone. The main skill must deal standalone direct hits.
    The fallback must be a single unambiguous free attack with no cooldown, supports, reload or damage over time.
    It must have one stat set except for the Sword Slash pairing below.
    Swaps, curses, Sigil, channels, poison, combos and damage-over-time profiles are refused. Compare
    prediction.basic_attack with alternatives.without_basic_attack. A main skill PoB2 limits by its cooldown
    uses 1/cast rate for each use and waits out the cooldown separately.
    Sword Slash (the sword default attack) can be the main skill only as its selected plain Strike.
    To use that Strike between Bloodied Blade taps, set use_basic_attack=true and bloodied_blade_contacts
    together. This leaves Parry and stance variants unused.
    bloodied_blade_contacts (integer, optional) is a hypothesis of connected Strikes per tap of uncharged
    Bloodied Blade: 1 or 2 with one sword, up to 3 when dual wielding. Each counts PoB2's averaged hit per use;
    cost and time stay per press. Without it Bloodied Blade counts one hit and warns that this likely undercounts.
    Only a clean direct hit with equal hands is accepted. Check measured.bloodied_blade.
    For Sigil of Power set sigil_position to return (default) or leave after movement. If the skill
    uses another weapon set supply sigil_swap_seconds for both swaps combined or set use_sigil=false.
    flask_overrides accepts mana_flask or life_flask with charges, capacity, cost, recovery, seconds, per_kill
    and per_second. Use measured values. No free refills. For Falling Thunder only, optional combo hypotheses
    need shock_chance, shock_seconds, builder_seconds, builder_hit, builder_mana_cost, builder_life_cost, extra_hit.
    Compare prediction with alternatives on identical settings. trace_limit (0..200) shows the first trial.
    These are simulations. Never present them as gameplay observations or as verified accuracy.
    """
    from pydantic import ValidationError
    from poe2_mcp.encounter_runner import forecast

    try:
        return forecast(get_pob_client(), build_id, scenario, flask_overrides=flask_overrides,
                        combo=combo, trials=trials, seed=seed, trace_limit=trace_limit)
    except ValidationError as exc:
        errors = []
        for issue in exc.errors()[:6]:
            location = ".".join(map(str, issue["loc"])) or exc.title
            errors.append(f"{location}: {issue['msg']}")
        return {"ok": False, "error": "invalid_encounter", "message": ". ".join(errors)}
    except (RuntimeError, KeyError) as exc:
        if "Unknown build_id" in str(exc):
            return {"ok": False, "error": "unknown_build", "message": "Create or import the build first."}
        raise
    except ValueError as exc:
        return {"ok": False, "error": "invalid_encounter", "message": str(exc)}


@mcp.tool()
def simulate_combat_loop(
    duration_s: float = 15.0,
    tick_ms: int = 33,
    primary_skill: dict[str, Any] | None = None,
    triggers: list[dict[str, Any]] | None = None,
    resources: dict[str, Any] | None = None,
    charges: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run a combat simulation that handles every cast, hit and cooldown at its own time to verify trigger energy uptime, ICD bottlenecks, charge loops, and mana sustain.

    Use the exact keys below. Unknown keys are rejected with suggested corrections.
    Check `defaulted_inputs` for omitted values and `input_clamps` for adjustments.
    - `primary_skill`: name, casts_per_sec, hits_per_cast, base_hit_damage, crit_chance, mana_cost, life_cost,
      ailment_chance, ailment_type, ailment_chances ({"shock": 0.2}), generates_charges, consumes_charges, requires_charges.
    - `resources`: max_mana, starting_mana, mana_regen_per_sec, mana_leech_per_sec, mana_on_hit, mana_on_crit,
      max_life, starting_life, life_regen_per_sec, life_leech_per_sec, life_on_hit.
    - `triggers` (list): name, trigger_on (hit, crit, ailment, interval, or shock/freeze/chill/ignite/electrocute/poison/bleed),
      energy_per_event, energy_threshold, icd_ms, interval_ms, base_hit_damage, hits_per_proc, crit_chance, mana_cost, life_cost,
      ailment_chance, ailment_type, ailment_chances, generates_charges, consumes_charges, requires_charges, can_feed_self.
    - `charges`: max_frenzy, max_power, max_endurance, starting_frenzy, starting_power, starting_endurance.

    Example: primary_skill={"name": "Comet", "casts_per_sec": 0.84, "mana_cost": 577},
    resources={"max_mana": 2400, "mana_regen_per_sec": 415}.
    """
    try:
        return combat_sim.simulate_combat_loop(
            duration_s=duration_s,
            tick_ms=tick_ms,
            primary_skill=primary_skill,
            triggers=triggers,
            resources=resources,
            charges=charges,
        )
    except ValueError as exc:
        return {"ok": False, "error": "invalid_combat_input", "message": str(exc)}


@mcp.tool()
def query_mechanics_ledger(
    query: str = "",
    category: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Query persistent PoE2 1.0 verified mechanical rules and in-game test findings. An empty list means nothing is recorded:
    treat the interaction as unverified."""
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
    confirm_write: bool = False,
) -> dict[str, Any]:
    """Persist a finding only if the player asked to save it (confirm_write=true). Drafting a guide never requires this."""
    if not confirm_write:
        return {"saved": False, "reason": "Keep the hypothesis in the guide. Only pass confirm_write=true if the player asked to update the shared ledger."}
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
    mandatory_uniques: int | None = None,
    rotation_dps: float | None = None,
) -> dict[str, Any]:
    """Compute a 6-axis Maxroll-style Feel Good scorecard (Clear, Bossing, Tank, Comfort, Sustain, Swap) + PASS/WARN/FAIL gates on a live PoB2 build.

    `stage_type` selects the score targets: campaign_early, campaign_late, early_maps, endgame or pinnacle. Names such as
    'act1' or 'maps' are mapped to one of these; anything else is an error.
    `active_buttons` is the number of core buttons in the rotation. Leave out optional movement skills.
    `rotation_dps` is the damage averaged over the real button sequence. When given, it is graded. Otherwise the damage
    the main skill's loop can keep up on a lone boss is graded (`reachable_damage` in the reply), not PoB2's back-to-back
    number. `dps.split` names whose damage that is. If the skill needs something the build lacks (corpses, charges), only
    what is left without it is graded, often 0. If nothing says how often the skill is ready, or PoB2 shows no damage for
    it, damage is left ungraded and `overall_score` and `grade` are null: say why.
    Sustain covers the selected skill only. Use `estimate_rotation_cost` for the whole rotation.
    """
    try:
        feel_audit.resolve_stage_type(stage_type, 1)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_stage", "message": str(exc), "accepted": list(feel_audit.STAGE_TYPES)}
    if combat_sim_result and not combat_sim_result.get("bottleneck_diagnosis"):
        return {
            "ok": False,
            "error": "invalid_combat_sim_result",
            "message": "combat_sim_result has no 'bottleneck_diagnosis'. Pass the whole simulate_combat_loop result.",
        }
    client = get_pob_client()
    res = client.call("get_stats", build_id=build_id)
    reachable = None if rotation_dps else headline.measure(client, build_id, res["stats"])
    with _conn() as conn:
        report = feel_audit.audit_build_feel(
            res["stats"],
            stage_type=stage_type,
            active_buttons=active_buttons,
            clear_tags=clear_tags,
            ramp_time_s=ramp_time_s,
            guide_dps=(rotation_dps, "DPS over the whole rotation") if rotation_dps else None,
            combat_sim_result=combat_sim_result,
            mandatory_uniques=mandatory_uniques,
            conn=conn,
            reachable=reachable,
        )
    return {**report, "reachable_damage": reachable} if reachable else report


@mcp.tool()
def estimate_rotation_cost(
    build_id: str,
    steps: list[dict[str, Any]],
    cycle_seconds: float | None = None,
) -> dict[str, Any]:
    """Mana, Life and shortest time for one whole round of a rotation. Run it before writing a rotation DPS.

    `get_build_stats` shows the cost of the selected skill only, which leaves out curses, dashes and setup skills.
    `steps` lists every button the damage depends on, e.g. [{"skill": "Frost Bomb", "uses": 3}, {"skill": "Comet"}].
    Use the sequence the player actually presses, or the one the guide tells them to press. Do not invent counts or a pace
    to make a number look sustainable: when the real sequence is unknown, give one use of each skill, say so, and ask.
    Give "seconds" only to a skill that pays per second while held. Many channelled or held skills (released at stages)
    pay once per use instead and take "uses"; the reply says which a skill needs if you choose wrong.
    With `cycle_seconds` it also says whether the mana lasts at your pace. A crossbow shot that PoB2 reads at 0 mana while its
    own data lists a cost is marked `cost_unverified`: its cost is unmeasured, not free, so quote no burst or sustain figure for it.
    The build is not changed."""
    return rotation_cost.estimate_rotation_cost(get_pob_client(), build_id, steps, cycle_seconds)


@mcp.tool()
def publish_build_guide(
    guide_spec: dict[str, Any],
    save_xml_to_pob2: bool = False,
) -> dict[str, Any]:
    """Publish a guide as HTML + Markdown + POE2GUIDE1. Start from `get_guide_template` and run `validate_build_guide` first.

    Stats are refreshed from each stage's `build_id`, then gear, progression and rotation checks run before any file is
    written. On a definite error nothing is written: the reply has `published: false`, `errors` (path, message, example)
    and `repair_steps`. Warnings do not block; they are returned in `validation.warnings` and shown in the guide.
    Populate `how_to_play: {mapping, bossing, tips}` and `weapon_set` ('Set 1'|'Set 2'|'Both') on skills. Mark movement
    or situational rotation steps with `"optional": true` so they are not counted as core buttons.
    """
    spec, spec_findings = guide_preflight.parse_guide_spec(guide_spec)
    if spec is None:
        return {"published": False, **guide_preflight.build_report(spec_findings)}
    try:
        result = web_guide.publish_guide(
            spec,
            client=get_pob_client(),
            save_xml_to_pob2=save_xml_to_pob2,
            input_warnings=spec_findings,
        )
    except guide_preflight.GuidePreflightError as exc:
        return {"published": False, **guide_preflight.build_report(exc.findings + spec_findings)}
    # The code holds every stage, so repeating it three times here would overflow the reply of most models.
    for key in ("share_code", "share_url", "agent_share_prompt"):
        if len(str(result.get(key) or "")) > 4000:
            del result[key]
            result["share_code_note"] = "The share code is too long to print. It is `share_code` in the file at json_path, and the page has a button that copies it."
    return result


@mcp.tool()
def get_guide_template(
    kind: str = "leveling",
    include_json_schema: bool = False,
) -> dict[str, Any]:
    """Return a minimal guide spec to fill in (`kind`: 'leveling' or 'endgame'), the accepted enum values, and optionally the full JSON schema."""
    try:
        return guide_preflight.schema_help(kind, include_json_schema=include_json_schema)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_template_kind", "message": str(exc)}


@mcp.tool()
def validate_build_guide(guide_spec: dict[str, Any]) -> dict[str, Any]:
    """Check the finished guide. No files written. Each exported stage is replayed on a disposable copy.

    Read second_pass even on success. Check the actual opening sequence, boss target and support tradeoffs.
    Apply fixes to your working build and the written steps, validate again, then publish.

    Returns `ok`, `errors` and `warnings` (severity, code, path, message, sometimes a valid `example`), and
    `repair_steps`. Fix the errors and call it again until `ok` is true. Then work through `improve_before_publishing`
    (weak items, missing anoints, empty slots) and call `publish_build_guide`.
    """
    return web_guide.validate_guide(guide_spec, client=get_pob_client())


# Path of Building links and codes: a character, never a guide.
_POB_LINK = re.compile(r"^(?:https?://)?(?:www\.)?(?:pobb\.in|pob\.codes|poe\.ninja/(?:poe2/)?pob|pastebin\.com)(?:/|$)", re.I)
_POB_CODE = re.compile(r"^[A-Za-z0-9_\-+/=]{40,}$")


def _character_export(raw: str) -> bool:
    """Whether import_build_guide was given a character's export instead of a guide, decided without starting PoB2 or reading a guide."""
    if not raw or "POE2GUIDE1:" in raw or "POE2VIEW1:" in raw:
        return False
    if raw.startswith("<") or _POB_LINK.match(raw):
        return True
    if re.match(r"https?://", raw, re.I):
        return False  # a guide page
    if raw.lower().endswith(".xml"):
        return True
    if raw.lower().endswith(".json"):
        return False
    try:
        path = Path(raw)
        if path.is_file():
            with path.open("rb") as fh:
                return fh.read(256).lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<")
    except (OSError, ValueError):
        pass
    return bool(_POB_CODE.match(raw))


@mcp.tool()
def import_build_guide(
    share_code_or_path: str,
    load_stages_into_pob: bool = True,
) -> dict[str, Any]:
    """Import a shared POE2GUIDE1: token, a guide page link (https://...?g=<guide name>) or a .guide.json path, render the interactive
    HTML tracker locally, and load all stages into live PoB2 sessions. Questions copied from a guide page with "Ask your AI" carry the link.
    A character's Path of Building export (code, pobb.in or pob.codes link, XML text or .xml file) is not a guide: use import_build."""
    raw = (share_code_or_path or "").strip()
    if _character_export(raw):
        return {"ok": False, "published": False, "error": "not_a_guide",
                "message": "This is a Path of Building character export, not a guide. Pass it to import_build instead "
                           "(for an .xml file, pass the file's text)."}
    hint = "Pass a POE2GUIDE1: code, a guide page link or a saved .guide.json path. For a character, use import_build."
    if not ("POE2GUIDE1:" in raw or "POE2VIEW1:" in raw or re.match(r"https?://", raw, re.I)):
        try:
            found = bool(raw) and Path(raw).is_file()
        except (OSError, ValueError):
            found = False
        if not found:  # checked before PoB2 starts
            return {"ok": False, "published": False, "error": "import_failed", "message": "No guide code, guide link or guide file was found.", "hint": hint}
    try:
        return web_guide.import_guide(
            raw,
            client=get_pob_client() if load_stages_into_pob else None,
            load_stages_into_pob=load_stages_into_pob,
        )
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        # The input can be a private path or token and the file can hold anything: the message is built from the kind of
        # problem only, never from the exception's text, which can repeat a path (also escaped), a code or the file's contents.
        return {"ok": False, "published": False, "error": "import_failed",
                "message": f"{type(exc).__name__}: {_guide_import_error(exc, raw)}", "hint": hint}


# A field name from the guide format, safe to show: never a value or a key the player wrote.
_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")


def _guide_field_names() -> frozenset[str]:
    """Every field name of the guide format and its parts. A key the player chose (a trade search's name, an extra key) is not one,
    even when it looks like a field name, so an error never repeats it: stages.0.trade_searches.MyPrivateKey shows as stages.0.trade_searches.…"""
    from pydantic import BaseModel

    names: set[str] = set()
    todo: list[Any] = [BuildGuideSpec]
    seen: set[Any] = set()
    while todo:
        model = todo.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in model.model_fields.items():
            names.add(name)
            if field.alias:
                names.add(field.alias)
            stack = [field.annotation]
            while stack:
                tp = stack.pop()
                if isinstance(tp, type) and issubclass(tp, BaseModel):
                    todo.append(tp)
                stack.extend(getattr(tp, "__args__", ()) or ())
    return frozenset(names)


def _guide_place(part: Any, fields: frozenset[str]) -> str:
    return str(part) if isinstance(part, int) or (isinstance(part, str) and part in fields) else "…"


def _guide_import_error(exc: BaseException, raw: str) -> str:
    """What went wrong importing a guide, in words that repeat nothing of the input: no path, code, page or file contents."""
    from pydantic import ValidationError

    fields = _guide_field_names()
    if isinstance(exc, ValidationError):
        places = []
        for issue in exc.errors(include_url=False, include_context=False, include_input=False)[:3]:
            where = ".".join(_guide_place(p, fields) for p in issue.get("loc") or ())
            kind = str(issue.get("type") or "invalid")
            places.append(f"{where or 'the guide'} ({kind if _FIELD_NAME.fullmatch(kind) else 'invalid'})")
        more = exc.error_count() - len(places)
        return f"The guide does not match the guide format at {', '.join(places)}" + (f" and {more} more places" if more > 0 else "") + "."
    if isinstance(exc, json.JSONDecodeError):
        return f"The guide file is not valid JSON (line {exc.lineno}, column {exc.colno})."
    if isinstance(exc, UnicodeDecodeError):
        return "The guide file is not UTF-8 text."
    if isinstance(exc, KeyError):
        key = exc.args[0] if exc.args else ""
        return f"The guide has no '{key}' field." if isinstance(key, str) and key in fields else "The guide is missing a field it needs."
    if isinstance(exc, FileNotFoundError):
        return "No guide file was found there."
    if isinstance(exc, PermissionError):
        return "The guide file could not be opened: permission denied."
    if isinstance(exc, OSError):
        return "The guide page could not be fetched." if re.match(r"https?://", raw, re.I) else "The guide file could not be read."
    if isinstance(exc, RuntimeError):
        return "Path of Building could not load one of the guide's stages."
    if "POE2GUIDE1:" in raw or "POE2VIEW1:" in raw:
        return "The guide code could not be read; it may be cut off or changed. Copy it again in full."
    return "The guide could not be read." if not re.match(r"https?://", raw, re.I) else "The guide page did not hold a readable guide."


@mcp.tool()
def save_in_game_build_file(
    guide_slug_or_code: str,
    stage_id: str | None = None,
    install_to_game: bool = False,
) -> dict[str, Any]:
    """Export a native PoE2 .build beside the guide. Set install_to_game=true only if the player explicitly asked to install into BuildPlanner."""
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
    mods: list[str] | str | None = None,
    group_title: str = "poe2-tc: Custom Mods",
    mode: str = "replace",
    enabled: bool = True,
) -> dict[str, Any]:
    """Add or remove PoB2 Custom Modifier lines in Config. Returns parsed and unparsed lines, every remaining group in `blocks`, and new stats.

    Every mode acts on ONE group, the one named by `group_title`. Omitting it means the default group 'poe2-tc: Custom Mods'.
    - `replace`: overwrite that group's lines. Other groups stay active.
    - `append`: add lines to that group.
    - `clear`: delete that group only. Pass the same `group_title` you used when adding the mods; clearing the default
      group leaves named groups active. `group_title="*"` with `clear` deletes every group whose title starts with 'poe2-tc:'.
      A group with any other title must be cleared by name.
    Omit mods for clear. Check `message` and `active_groups` after clearing.
    """
    if mods is None and mode != "clear":
        return {"ok": False, "error": "mods_required", "message": "Supply mods for replace or append."}
    return get_pob_client().call(
        "set_custom_mods",
        build_id=build_id,
        mods=mods if mods is not None else [],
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
    """Model a mechanic PoB2 does not count, as PoB2 floor vs conservative/expected/optimistic figures.

    `model` and its `params` (unknown names are refused):
    - `multi_hit_overlap`: several hits of one use land on the same enemy. `expected_overlaps` (how many land; default 1, so
      it equals PoB2 until you give it), `min_overlaps` (default 1), `max_overlaps` (default 4), `applies_to`
      (`hits` default, `ailments` or `all`).
    - `delayed_reinflict_dot`: an ailment that comes back later. `reinflict_chance` (0-1, default 0.5), `reinflict_duration_s`,
      `non_necrotic_duration_s`, `apply_cadence_s`, `single_stack_dot_dps`, `pob_assumed_stacks`, `optimistic_snapshot_mult`.
    - `trigger_chain_loop`: a Meta skill that fills energy and triggers. `trigger_name`, `trigger_on` (crit, hit, ...),
      `energy_per_event`, `energy_threshold`, `icd_ms`, `trigger_mana_cost`, `trigger_hit_damage`, `hits_per_cast`,
      `mana_on_hit`, `crit_chance`, `ailment_chance`.
    - `custom_override`: plain multipliers when no model fits. `dps_mult`, `poison_dps_mult`, `ehp_mult`, `max_hit_mult`
      (a number or [low, expected, high]), `added_dps`, `added_ehp`, `notes`.
    Base every number on the skill's own text, and say where it came from in the guide's damage_gaps.
    `provenance` is one of `hypothesis_unverified` (default), `pob2_verified`, `in_game_confirmed` or `in_game_busted`;
    put where the numbers came from in `label`, not here.
    """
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
    branch: str = "tested",
) -> dict[str, Any]:
    """Rebuild the game data index from PoB2. `branch="tested"` uses the PoB2 revision this project was checked with.
    After a new game patch the player should first update the project (`git pull`); `branch="dev"` takes PoB2's newest,
    untested data. Game files are only read on a PC that already has a local data snapshot."""
    _import_scripts()
    from scripts.build_index import build_index
    from scripts.sync_pob2 import checkout_pob2

    steps: dict[str, Any] = {}
    # Close any live PoB2 worker first, so that it does not read files while they change and loads the new ones later.
    try:
        get_pob_client().close()
    except Exception:
        pass
    if pull_pob2:
        try:
            steps["pob2_sync"] = {"ok": True, "branch": branch, "head": checkout_pob2(branch)}
        except Exception as exc:
            steps["pob2_sync"] = {"ok": False, "error": str(exc)}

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

    health.clear_data_caches()  # the item tables are read from PoB2's files, which may be others now
    info = build_index(use_existing_dump=False)
    steps["index_rebuild"] = {"ok": True, "patch_info": info}
    health.clear_data_caches()  # and the rest from the index
    return {
        # False when PoB2 could not be updated: calling again does not help until the error in steps is dealt with.
        "ok": steps.get("pob2_sync", {}).get("ok", True),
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


def _steps(task: str) -> str:
    flow = workflows.start_here(task)
    return "\n".join([*flow["steps"], "", *(f"- {rule}" for rule in flow["quality_bar"])])


@mcp.prompt()
def improve_my_character(character_name: str, goal: str = "balanced", budget_exalted: str = "") -> str:
    """Read my live character, find what holds it back and tell me how to fix it, cheapest first."""
    money = f" They can spend about {budget_exalted} exalted orbs per item." if budget_exalted else " They named no spending limit: free fixes first, and price anything that costs currency."
    return (f"Help the player fix their existing character '{character_name}' (goal: {goal}). Keep the character; do not make a new build.{money}\n"
            + _steps("improve_character"))


@mcp.prompt()
def beginner_leveling_guide(class_or_style: str = "you pick") -> str:
    """Make a leveling guide for someone new to the game."""
    return f"Make a leveling guide for a player who is new to Path of Exile 2. Class or style: {class_or_style}.\n" + _steps("leveling_guide")


@mcp.prompt()
def theorycraft_op_build(
    class_or_skill: str,
    budget: str = "league_start",
    goal: str = "all_content",
) -> str:
    """Guide an agent through building, verifying, and writing up an OP PoE2 1.0 build."""
    return f"Theorycraft a very strong Path of Exile 2 build for '{class_or_skill}' (budget={budget}, goal={goal}).\n" + _steps("endgame_guide")


@mcp.prompt()
def pivot_character(
    class_name: str,
    level: int = 90,
    current_notes: str = "",
    budget: str = "mid",
) -> str:
    """Guide an agent through pivoting an existing high-level PoE2 character into an OP endgame build."""
    return f"The player already has a level {level} {class_name} ({budget} budget). Notes: '{current_notes}'.\n" + _steps("change_build")


@mcp.prompt()
def hunt_broken_interactions(focus: str) -> str:
    """Guide an agent through hunting closed mechanic loops and multiplicative scaling stacks around a mechanic."""
    return (
        f"Hunt clever / broken PoE2 1.0 mechanic interactions around: '{focus}'.\n"
        "1. Run `investigate_mechanic` and `scan_unusual_modifiers`. Follow independent research briefs where authorized.\n"
        "2. Check `search_discoveries` for past failures, then `discover_builds` in discovery mode with player constraints.\n"
        "3. Run `test_interaction` against a conventional control and test costs and trigger cadence with `simulate_combat_loop`.\n"
        "4. Return both exact simulated numbers AND a 2-minute in-game verification test script."
    )


@mcp.prompt()
def write_progression_guide(build_id: str) -> str:
    """Turn an existing simulated build_id into a full leveling-to-endgame Markdown guide with PoB2 codes."""
    return (
        f"Inspect live build '{build_id}' via `get_build_stats`, verify upgrades with `optimize_passives` & `optimize_supports`, "
        "and publish a concise, player-first interactive guide via `get_guide_template`, `validate_build_guide` and `publish_build_guide`: write a punchy `title` + 1–2 sentence `core_mechanic` "
        "for the top hero card, focus on what to equip, stats to look for, exact skill/support priority order, and `easy_upgrades`. "
        "Only populate `leveling_steps` for campaign/leveling stages — keep `maps`/`endgame` guides free of leveling-step clutter."
    )


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
