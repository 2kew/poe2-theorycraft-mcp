"""Build export and Markdown build guide writer."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from poe2_mcp.config import GUIDES_DIR, USER_POB2_BUILDS_DIR, ensure_directories
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.pob_codec import decode_pob_code, encode_pob_code, strip_code_identifiers, strip_identifiers


def export_build(
    client: PoB2Client,
    build_id: str,
    save_to_pob2_dir: bool = False,
    filename: str | None = None,
) -> dict[str, Any]:
    """Export build to verified PoB2 share code and optionally write XML to disk."""
    res = client.call("export_build", build_id=build_id)
    xml_text = res["xml"]
    pob_code = encode_pob_code(strip_identifiers(xml_text))  # codes get shared; the local XML file keeps its links

    # Round-trip sanity check so we never emit a broken share code
    decoded = decode_pob_code(pob_code)
    if "<PathOfBuilding2" not in decoded and "<PathOfBuilding" not in decoded:
        raise RuntimeError("Exported PoB2 code failed XML round-trip verification.")

    xml_path: str | None = None
    if save_to_pob2_dir or filename:
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", (filename or build_id).strip())
        if not safe_name.endswith(".xml"):
            safe_name += ".xml"
        target_dir = USER_POB2_BUILDS_DIR if save_to_pob2_dir else GUIDES_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        out_file = target_dir / safe_name
        out_file.write_text(xml_text, encoding="utf-8")
        xml_path = str(out_file.resolve())

    st = res["stats"]
    return {
        "build_id": build_id,
        "pob_code": pob_code,
        "xml_path": xml_path,
        "character": st["character"],
        "offense": {
            "main_skill": st["offense"]["main_skill_name"],
            "combined_dps": st["offense"]["combined_dps"],
            "full_dps": st["offense"]["full_dps"],
            "crit_chance": st["offense"]["crit_chance"],
            "speed": st["offense"]["speed"],
        },
        "defense": {
            "life": st["defense"]["life"],
            "energy_shield": st["defense"]["energy_shield"],
            "spirit": st["defense"]["spirit"],
            "spirit_unreserved": st["defense"]["spirit_unreserved"],
            "total_ehp": st["defense"]["total_ehp"],
            "phys_max_hit": st["defense"]["phys_max_hit"],
            "fire_res": st["defense"]["fire_res"],
            "cold_res": st["defense"]["cold_res"],
            "lightning_res": st["defense"]["lightning_res"],
            "chaos_res": st["defense"]["chaos_res"],
        },
        "warnings": st.get("warnings", []),
    }


def save_build_guide(
    slug: str,
    title: str,
    markdown_content: str,
    stages_pob_codes: dict[str, str] | None = None,
    guides_dir: Path | None = None,
) -> dict[str, Any]:
    """Write a complete Markdown build guide to `guides/<slug>.md`."""
    ensure_directories()
    out_dir = Path(guides_dir or GUIDES_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)

    safe_slug = re.sub(r"[^a-z0-9_-]+", "-", slug.strip().lower()).strip("-") or "build-guide"
    out_path = (out_dir / f"{safe_slug}.md").resolve()

    body = markdown_content.strip()
    if not body.startswith("# "):
        body = f"# {title.strip()}\n\n{body}"

    if stages_pob_codes:
        sections = ["\n\n---\n\n## Path of Building 2 Import Codes\n"]
        for stage, code in stages_pob_codes.items():
            sections.append(f"### {stage}\n```text\n{strip_code_identifiers(code).strip()}\n```\n")
        body += "".join(sections)

    body += "\n"
    out_path.write_text(body, encoding="utf-8")
    return {
        "slug": safe_slug,
        "title": title.strip(),
        "guide_path": str(out_path),
        "bytes_written": out_path.stat().st_size,
    }
