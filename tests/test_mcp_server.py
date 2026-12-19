"""End-to-end stdio MCP server handshake and live tool execution tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from poe2_mcp.config import WORKSPACE_ROOT


async def _run_mcp_smoke() -> None:
    env = os.environ.copy()
    env["POE2_WORKSPACE"] = str(WORKSPACE_ROOT)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "poe2_mcp.server"],
        env=env,
        cwd=str(WORKSPACE_ROOT),
    )

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init = await session.initialize()
            assert init.server_info.name == "poe2-theorycraft"

            tools_resp = await session.list_tools()
            tool_names = {t.name for t in tools_resp.tools}
            assert len(tool_names) >= 39
            for required in (
                "get_patch_info",
                "discover_builds",
                "investigate_mechanic",
                "scan_unusual_modifiers",
                "test_interaction",
                "search_discoveries",
                "record_discovery",
                "suggest_pivots",
                "find_mechanic_loops",
                "create_build",
                "equip_item",
                "set_skill_setup",
                "evaluate_build_scenarios",
                "get_build_stats",
                "explain_keywords",
                "estimate_impale_combo",
                "optimize_supports",
                "simulate_combat_loop",
                "simulate_encounter",
                "audit_build_feel",
                "publish_build_guide",
                "review_build",
                "import_build_guide",
                "list_saved_guides",
                "audit_unparsed_mods",
                "set_custom_mods",
                "simulate_mechanic_hypothesis",
                "apply_ledger_overrides",
                "datamine_local_client",
                "search_datamined_data",
                "build_proxy_skill_override",
                "export_build",
                "save_build_guide",
            ):
                assert required in tool_names

            prompts_resp = await session.list_prompts()
            prompt_names = {p.name for p in prompts_resp.prompts}
            assert {"theorycraft_op_build", "pivot_character", "hunt_broken_interactions", "write_progression_guide"}.issubset(prompt_names)

            resources_resp = await session.list_resources()
            res_uris = {str(r.uri) for r in resources_resp.resources}
            assert "poe2://playbook" in res_uris
            assert "poe2://ledger" in res_uris

            # Execute real tool calls over MCP stdio
            patch_res = await session.call_tool("get_patch_info", {})
            patch_data = json.loads(patch_res.content[0].text)
            assert patch_data["tree_version"] == "1_0"

            intro = await session.call_tool("start_here", {"task": "leveling_guide", "weapon_type": "daggers", "class_name": "Shadow"})
            prefs = json.loads(intro.content[0].text)["preferences"]["discover_builds"]
            assert prefs == dict(mode="creative", class_name="Shadow", weapon_type="Dagger", level=55)
            record = await session.call_tool("record_discovery", {})
            assert json.loads(record.content[0].text)["saved"] is False
            piv_res = await session.call_tool("suggest_pivots", {"class_name": "Shadow", "level": 93})
            piv_data = json.loads(piv_res.content[0].text)
            assert piv_data["class"] == "Shadow"
            assert len(piv_data["pivots"]) == 2

            cb_res = await session.call_tool("create_build", {"class_name": "Deadeye", "level": 90, "name": "MCPDeadeye"})
            cb_data = json.loads(cb_res.content[0].text)
            bid = cb_data["build_id"]
            assert cb_data["stats"]["character"]["ascendancy_name"] == "Deadeye"

            typo = await session.call_tool("simulate_combat_loop", {"resources": {"mana_pool": 1}})
            assert "max_mana" in json.loads(typo.content[0].text)["message"]
            unknown = await session.call_tool("audit_build_feel", {"build_id": bid, "stage_type": "endgme"})
            assert "endgame" in json.loads(unknown.content[0].text)["accepted"]
            gem = await session.call_tool("search_gems", {"query": "Ice Nova", "limit": 1})
            assert json.loads(gem.content[0].text)["gem_tier"] == 1

            eq_res = await session.call_tool("equip_item", {"build_id": bid, "unique_name": "Voltaxic Rift"})
            eq_data = json.loads(eq_res.content[0].text)
            assert "Weapon 1" in eq_data["stats"]["equipment"]

            sk_res = await session.call_tool(
                "set_skill_setup",
                {"build_id": bid, "gems": [{"name": "Lightning Arrow", "level": 20}], "set_as_main": True},
            )
            sk_data = json.loads(sk_res.content[0].text)
            assert sk_data["stats"]["offense"]["combined_dps"] > 0

            forecast = await session.call_tool("simulate_encounter", {
                "build_id": bid, "scenario": {"target_life": 10000, "seconds": 10}, "trials": 2,
            })
            simulated = json.loads(forecast.content[0].text)
            assert simulated["ok"] and simulated["prediction"]["damage"] > 0
            assert simulated["gameplay_accuracy"] is None

            replay = await session.call_tool("review_build", {"build_id": bid, "player_limits": {"no_uniques": True}})
            check = json.loads(replay.content[0].text)
            assert check["status"] == "repair" and not check["ok"]
            assert check["stages"][0]["skill"] == "Lightning Arrow"
            assert any(f["code"] == "limit_unique_used" for f in check["errors"])

            feel_res = await session.call_tool(
                "audit_build_feel",
                {"build_id": bid, "stage_type": "endgame", "active_buttons": 2},
            )
            feel_data = json.loads(feel_res.content[0].text)
            assert "overall_score" in feel_data
            assert "grade" in feel_data

            bs_res = await session.call_tool("audit_unparsed_mods", {"build_id": bid})
            bs_data = json.loads(bs_res.content[0].text)
            assert "pob2_reliability" in bs_data
            assert "summary" in bs_data

            cm_res = await session.call_tool(
                "set_custom_mods",
                {"build_id": bid, "mods": ["50% increased Damage"], "group_title": "poe2-tc: MCPSmoke", "mode": "replace"},
            )
            cm_data = json.loads(cm_res.content[0].text)
            assert "50% increased Damage" in cm_data["parsed_lines"]
            assert cm_data["stats"]["offense"]["combined_dps"] > sk_data["stats"]["offense"]["combined_dps"]
            clear = await session.call_tool("set_custom_mods", {
                "build_id": bid, "group_title": "poe2-tc: MCPSmoke", "mode": "clear"
            })
            assert "poe2-tc: MCPSmoke" in json.loads(clear.content[0].text)["cleared_groups"]

            list_res = await session.call_tool("list_saved_guides", {})
            list_data = json.loads(list_res.content[0].text)
            assert isinstance(list_data["guides"], list)
            assert list_data["count"] == len(list_data["guides"])

            exp_res = await session.call_tool("export_build", {"build_id": bid})
            exp_data = json.loads(exp_res.content[0].text)
            assert len(exp_data["pob_code"]) > 100


def test_mcp_stdio_end_to_end() -> None:
    asyncio.run(_run_mcp_smoke())
