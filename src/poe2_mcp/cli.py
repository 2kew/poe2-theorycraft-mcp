"""CLI interface for poe2-theorycraft-mcp (`poe2-tc`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from poe2_mcp import datamine, db, interactions, mechanic_sandbox, saved_builds, web_guide
from poe2_mcp.config import WORKSPACE_ROOT
from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
from poe2_mcp.pob_client import PoB2Client


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="poe2-tc", description="PoE2 Theorycraft CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve", help="Run the MCP stdio server")
    sub.add_parser("info", help="Print indexed PoE2 patch & class summary")

    p_sync = sub.add_parser("sync", help="Sync PathOfBuilding-PoE2 upstream and rebuild index")
    p_sync.add_argument("--branch", default="tested", help="'tested' (default), or an upstream branch such as dev")

    p_idx = sub.add_parser("index", help="Rebuild SQLite index from PoB2")
    p_idx.add_argument("--reuse-dump", action="store_true")

    p_search = sub.add_parser("search", help="Search gems, uniques, or passives")
    p_search.add_argument("kind", choices=["gems", "uniques", "passives"])
    p_search.add_argument("query")
    p_search.add_argument("--limit", type=int, default=15)

    p_syn = sub.add_parser("synergies", help="Find mechanic synergies")
    p_syn.add_argument("query")
    p_syn.add_argument("--class-name", default=None)
    p_syn.add_argument("--limit", type=int, default=15)

    p_loops = sub.add_parser("loops", help="Discover closed mechanic loops")
    p_loops.add_argument("--focus", default=None)
    p_loops.add_argument("--class-name", default=None)
    p_loops.add_argument("--limit", type=int, default=10)

    p_piv = sub.add_parser("pivots", help="Suggest OP endgame pivots for a class")
    p_piv.add_argument("class_name")
    p_piv.add_argument("--level", type=int, default=90)
    p_piv.add_argument("--budget", default="mid")

    sub.add_parser("doctor", help="Check the installation and run one test simulation")
    sub.add_parser("connect", help="Show how to add this server to your AI app, with the right paths")
    sub.add_parser("smoke", help="Run quick live PoB2 LuaJIT smoke check")
    sub.add_parser("guides", help="List saved interactive build guides")
    sub.add_parser("saves", help="List locally saved Path of Building (PoE2) build XML snapshots")

    p_sim_save = sub.add_parser("simulate-save", help="Re-read and simulate a locally saved PoB2 build XML snapshot")
    p_sim_save.add_argument("name", help="Saved build name relative to the PoB2 Builds folder")

    p_pob = sub.add_parser("pob", help="Isolated background Path of Building (PoE2) live character refresh")
    p_pob.add_argument("action", choices=["probe", "login", "list", "refresh"])
    p_pob.add_argument("name", nargs="?", default="", help="Character name (required for 'refresh')")

    p_imp = sub.add_parser("import-guide", help="Import a POE2GUIDE1: share code or .guide.json file")
    p_imp.add_argument("source")
    p_imp.add_argument("--no-pob", action="store_true", help="Skip loading stages into PoB2 worker")

    p_ui = sub.add_parser("ui", help="Start local Maxroll-style Build Guide & Tracker web server")
    p_ui.add_argument("--port", type=int, default=8765)
    p_ui.add_argument("--open", action="store_true")

    p_abs = sub.add_parser("audit-blindspots", help="Scan a PoB2 code, XML file, or .guide.json stage for PoB2 blind spots and hypothesis/override deltas")
    p_abs.add_argument("source", help="PoB2 share code, XML path, .guide.json file, or POE2GUIDE1: token")
    p_abs.add_argument("--stage", default=None, help="Stage index (0-based) or stage_id when auditing a guide (default: last stage)")
    p_abs.add_argument("--no-hypotheses", action="store_true", help="Only apply confirmed ledger overrides (omit unverified hypotheses)")

    p_dm = sub.add_parser("datamine", help="Read-only datamine of local Steam/GGPK PoE2 client and diff vs data/poe2.db")
    p_dm.add_argument("--game-path", default=None, help="Optional explicit path to PoE2 install folder or Content.ggpk")
    p_dm.add_argument("--refresh-schema", action="store_true", help="Re-download latest schema-poe2.min.json")
    p_dm.add_argument("--force-extract", action="store_true", help="Force re-extraction from bundles ignoring mtime/size cache")
    p_dm.add_argument("--filter", dest="filter_query", default=None, help="Optional filter query (e.g. Dagger or Shadow)")
    p_dm.add_argument("--limit", type=int, default=25)

    p_dms = sub.add_parser("datamine-search", help="Search the local datamined snapshot (latest_snapshot.json)")
    p_dms.add_argument("query")
    p_dms.add_argument("--kind", default="all", choices=["all", "gems", "passives", "bases", "uniques", "stat_descriptions"])
    p_dms.add_argument("--only-new", action="store_true", help="Show only entries missing from data/poe2.db")
    p_dms.add_argument("--limit", type=int, default=25)

    args = parser.parse_args(argv)

    if args.cmd == "serve":
        from poe2_mcp.server import main as serve_main
        serve_main()
        return

    if args.cmd in ("doctor", "connect"):
        from poe2_mcp import health

        if args.cmd == "connect":
            print(health.connect_help())
            return
        report = health.doctor()
        print(json.dumps(report, indent=2))
        if not report["ok"]:
            sys.exit(1)
        return

    if args.cmd == "sync":
        if str(WORKSPACE_ROOT) not in sys.path:
            sys.path.insert(0, str(WORKSPACE_ROOT))
        from scripts.sync_pob2 import sync_pob2
        print(json.dumps(sync_pob2(branch=args.branch), indent=2))
        return

    if args.cmd == "index":
        if str(WORKSPACE_ROOT) not in sys.path:
            sys.path.insert(0, str(WORKSPACE_ROOT))
        from scripts.build_index import build_index
        print(json.dumps(build_index(use_existing_dump=args.reuse_dump), indent=2))
        return

    if args.cmd == "guides":
        print(json.dumps(web_guide.list_guides(), indent=2))
        return

    if args.cmd == "saves":
        print(json.dumps(saved_builds.list_saved_builds(), indent=2))
        return

    if args.cmd == "simulate-save":
        res = saved_builds.simulate_saved_build(
            args.name,
            client_factory=PoB2Client,
            close_client=True,
        )
        print(json.dumps(res, indent=2))
        if res.get("ok") is False:
            sys.exit(1)
        return

    if args.cmd == "pob":
        res = saved_builds.run_pob_refresh_action(args.action, name=args.name or "")
        print(json.dumps(res, indent=2))
        if res.get("ok") is False:
            sys.exit(1)
        return

    if args.cmd == "import-guide":
        c = None if args.no_pob else PoB2Client()
        try:
            res = web_guide.import_guide(args.source, client=c, load_stages_into_pob=not args.no_pob)
            print(json.dumps(res, indent=2))
        finally:
            if c is not None:
                c.close()
        return

    if args.cmd == "ui":
        web_guide.serve_guides_ui(port=args.port, open_browser=args.open)
        return

    if args.cmd == "audit-blindspots":
        src = args.source.strip()
        src_path = Path(src)
        stage_meta: dict[str, str] = {}
        code_or_xml = src

        spec: BuildGuideSpec | None = None
        if "POE2GUIDE1:" in src:
            spec = decode_guide_share_code(src)
        elif src_path.is_file() and (src_path.name.endswith(".guide.json") or src_path.suffix.lower() == ".json"):
            payload = json.loads(src_path.read_text(encoding="utf-8"))
            spec = BuildGuideSpec.model_validate(payload["spec"] if isinstance(payload, dict) and "spec" in payload else payload)
        elif src_path.is_file():
            code_or_xml = src_path.read_text(encoding="utf-8")

        if spec is not None:
            if not spec.stages:
                raise SystemExit("Guide contains no progression stages.")
            chosen = spec.stages[-1]
            if args.stage is not None:
                if args.stage.isdigit() and 0 <= int(args.stage) < len(spec.stages):
                    chosen = spec.stages[int(args.stage)]
                else:
                    matched = next((s for s in spec.stages if s.stage_id == args.stage), None)
                    if matched is None:
                        raise SystemExit(f"Stage '{args.stage}' not found in guide '{spec.slug}'.")
                    chosen = matched
            if not chosen.pob_code:
                raise SystemExit(f"Stage '{chosen.stage_id}' does not contain a PoB2 share code.")
            code_or_xml = chosen.pob_code
            stage_meta = {"guide_slug": spec.slug, "stage_id": chosen.stage_id, "stage_label": chosen.label}

        c = PoB2Client()
        try:
            imp = c.call("import_build", code_or_xml=code_or_xml, name=stage_meta.get("stage_id") or "AuditBuild")
            bid = imp["build_id"]
            audit = mechanic_sandbox.audit_unparsed_mods(c, bid)
            overrides = mechanic_sandbox.apply_ledger_overrides(
                c,
                bid,
                include_hypotheses=not args.no_hypotheses,
            )
            print(json.dumps({**stage_meta, "audit": audit, "overrides": overrides}, indent=2))
        finally:
            c.close()
        return

    if args.cmd == "smoke":
        c = PoB2Client()
        try:
            b = c.call("create_build", class_name="Deadeye", level=90, name="CLI Smoke")
            print(json.dumps({"ok": True, "character": b["stats"]["character"]}, indent=2))
        finally:
            c.close()
        return

    if args.cmd == "datamine-search":
        print(
            json.dumps(
                datamine.search_datamined_data(
                    args.query,
                    kind=args.kind,
                    only_new=args.only_new,
                    limit=args.limit,
                ),
                indent=2,
            )
        )
        return

    with db.connect_db() as conn:
        if args.cmd == "info":
            out = db.get_patch_info(conn)
        elif args.cmd == "datamine":
            out = datamine.datamine_local_client(
                conn,
                game_path=args.game_path,
                refresh_schema=args.refresh_schema,
                force_extract=args.force_extract,
                filter_query=args.filter_query,
                limit=args.limit,
            )
        elif args.cmd == "search":
            if args.kind == "gems":
                out = db.search_gems(conn, args.query, limit=args.limit)
            elif args.kind == "uniques":
                out = db.search_uniques(conn, args.query, limit=args.limit)
            else:
                out = db.search_passives(conn, args.query, limit=args.limit)
        elif args.cmd == "synergies":
            out = interactions.find_synergies(conn, args.query, class_name=args.class_name, limit=args.limit)
        elif args.cmd == "loops":
            out = interactions.find_mechanic_loops(conn, focus=args.focus, class_name=args.class_name, limit=args.limit)
        elif args.cmd == "pivots":
            out = interactions.suggest_pivots(conn, args.class_name, level=args.level, budget=args.budget)
        else:
            sys.exit(1)

    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
