"""Read-only Steam/GGPK datamining, schema-driven .datc64 decoder, patch diff, and proxy skill bridge."""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import struct
import subprocess
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from poe2_mcp import keywords

from poe2_mcp import db
from poe2_mcp.config import DATAMINE_DIR, ensure_directories
from poe2_mcp.pob_client import PoB2Client

OOZ_RELEASE_URL = "https://github.com/zao/ooz/releases/download/v0.2.4/bun-0.2.4-x64-Release.zip"
DAT_SCHEMA_URL = "https://github.com/poe-tool-dev/dat-schema/releases/download/latest/schema-poe2.min.json"

CORE_DATC64_PATHS: list[str] = [
    "data/balance/activeskills.datc64",
    "data/balance/activeskilltype.datc64",
    "data/balance/activeskillweaponrequirement.datc64",
    "data/balance/ascendancy.datc64",
    "data/balance/baseitemtypes.datc64",
    "data/balance/blightcraftingitems.datc64",
    "data/balance/blightcraftingrecipes.datc64",
    "data/balance/blightcraftingresults.datc64",
    "data/balance/characters.datc64",
    "data/balance/clientstrings.datc64",
    "data/balance/clientstrings2.datc64",
    "data/balance/costtypes.datc64",
    "data/balance/flavourtext.datc64",
    "data/balance/gemeffects.datc64",
    "data/balance/gemtags.datc64",
    "data/balance/grantedeffectlabels.datc64",
    "data/balance/grantedeffectqualitystats.datc64",
    "data/balance/grantedeffects.datc64",
    "data/balance/grantedeffectsperlevel.datc64",
    "data/balance/grantedeffectstatsets.datc64",
    "data/balance/grantedeffectstatsetsperlevel.datc64",
    "data/balance/itemclasses.datc64",
    "data/balance/itemvisualidentity.datc64",
    "data/balance/keywordpopups.datc64",
    "data/balance/leaguenames.datc64",
    "data/balance/mods.datc64",
    "data/balance/passiveskills.datc64",
    "data/balance/skillgems.datc64",
    "data/balance/soulcores.datc64",
    "data/balance/soulcorestats.datc64",
    "data/balance/soulcoretypes.datc64",
    "data/balance/stats.datc64",
    "data/balance/supportgemfamily.datc64",
    "data/balance/supportgems.datc64",
    "data/balance/tags.datc64",
    "data/balance/uncutgems.datc64",
    "data/balance/uncutgemtiers.datc64",
    "data/balance/uniquestashlayout.datc64",
    "data/balance/weaponclasses.datc64",
    "data/balance/wieldableclasses.datc64",
    "data/balance/words.datc64",
]

CSD_REGEX_PATTERNS: list[str] = [
    r"^data/statdescriptions/[\w/]+\.csd$",
]

_DAT_MAGIC = b"\xBB" * 8
_NULL_32 = 0xFEFEFEFE
_NULL_64 = 0xFEFEFEFEFEFEFEFE
_SCALAR_WIDTHS: dict[str, int] = {
    "bool": 1,
    "i16": 2,
    "u16": 2,
    "i32": 4,
    "u32": 4,
    "f32": 4,
    "enumrow": 4,
    "string": 8,
    "row": 8,
    "foreignrow": 16,
}


# ---------------------------------------------------------------------------
# 1. Read-Only Steam / Standalone Client Detection
# ---------------------------------------------------------------------------


def _parse_steam_library_paths(vdf_path: Path) -> list[Path]:
    """Extract Steam library root folders from Steam's libraryfolders.vdf."""
    if not vdf_path.is_file():
        return []
    text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    libs: list[Path] = []
    for raw_match in re.findall(r'"path"\s+"([^"]+)"', text):
        cleaned = raw_match.replace("\\\\", "\\")
        p = Path(cleaned)
        if p not in libs:
            libs.append(p)
    return libs


def _is_valid_poe2_install(path: Path) -> bool:
    if path.is_file() and path.name.lower() == "content.ggpk":
        return True
    if path.is_dir():
        if (path / "Bundles2").is_dir() or (path / "Content.ggpk").is_file():
            return True
    return False


def detect_poe2_install(
    game_path: str | None = None,
    steam_vdf_paths: list[Path] | None = None,
) -> Path:
    """Locate local Steam or standalone Path of Exile 2 client directory (read-only)."""
    searched: list[str] = []

    if game_path:
        p = Path(game_path).expanduser().resolve()
        searched.append(str(p))
        if _is_valid_poe2_install(p):
            return (p / "Content.ggpk") if (p.is_dir() and (p / "Content.ggpk").is_file() and not (p / "Bundles2").is_dir()) else p
        raise FileNotFoundError(f"Provided game_path is not a valid PoE2 install (needs Bundles2/ or Content.ggpk): {p}")

    env_path = os.environ.get("POE2_GAME_PATH")
    if env_path:
        p = Path(env_path).expanduser().resolve()
        searched.append(str(p))
        if _is_valid_poe2_install(p):
            return p

    vdf_candidates = steam_vdf_paths or [
        Path(r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf"),
        Path(r"C:\Program Files\Steam\steamapps\libraryfolders.vdf"),
    ]
    lib_roots: list[Path] = []
    for vdf in vdf_candidates:
        searched.append(str(vdf))
        for lib in _parse_steam_library_paths(vdf):
            if lib not in lib_roots:
                lib_roots.append(lib)

    for lib in lib_roots:
        cand = (lib / "steamapps" / "common" / "Path of Exile 2").resolve()
        searched.append(str(cand))
        if _is_valid_poe2_install(cand):
            return cand

    fallbacks = [
        Path(r"C:\Program Files (x86)\Steam\steamapps\common\Path of Exile 2"),
        Path(r"D:\SteamLibrary\steamapps\common\Path of Exile 2"),
        Path(r"C:\Program Files (x86)\Grinding Gear Games\Path of Exile 2\Content.ggpk"),
        Path(r"C:\Program Files (x86)\Grinding Gear Games\Path of Exile 2"),
    ]
    for fb in fallbacks:
        searched.append(str(fb))
        if _is_valid_poe2_install(fb):
            return fb.resolve()

    raise FileNotFoundError(
        "Could not locate local Path of Exile 2 Steam or standalone install. "
        f"Searched: {', '.join(searched)}"
    )


def _client_fingerprint(game_path: Path) -> dict[str, Any]:
    """Compute a lightweight read-only mtime+size fingerprint for cache invalidation."""
    probe_files = []
    if game_path.is_file():
        probe_files.append(game_path)
    else:
        for rel in ("PathOfExileSteam.exe", "PathOfExile_x64Steam.exe", "Bundles2/Shared.bundle.bin", "Bundles2/_.index.bin"):
            cand = game_path / rel
            if cand.is_file():
                probe_files.append(cand)
    entries = {}
    for pf in probe_files:
        st = pf.stat()
        entries[pf.name] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    return {"game_path": str(game_path), "files": entries}


# ---------------------------------------------------------------------------
# 2. Extractor Tool & Schema Bootstrap
# ---------------------------------------------------------------------------


def ensure_extractor_tools(
    datamine_dir: Path | None = None,
    force: bool = False,
) -> Path:
    """Ensure zao/ooz `bun_extract_file.exe` + DLLs exist inside `datamine_dir/tools/`."""
    ensure_directories()
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    tools_dir = base / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    exe_path = tools_dir / "bun_extract_file.exe"
    if not force and exe_path.is_file() and (tools_dir / "libbun.dll").is_file() and (tools_dir / "libooz.dll").is_file():
        return exe_path

    req = urllib.request.Request(OOZ_RELEASE_URL, headers={"User-Agent": "poe2-theorycraft"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        raw_zip = resp.read()
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        for member in zf.namelist():
            fname = Path(member).name
            if fname in {"bun_extract_file.exe", "libbun.dll", "libooz.dll"}:
                (tools_dir / fname).write_bytes(zf.read(member))
    if not exe_path.is_file():
        raise RuntimeError(f"Failed to unpack bun_extract_file.exe from {OOZ_RELEASE_URL}")
    return exe_path


def ensure_dat_schema(
    datamine_dir: Path | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Download/load PoE2 `.datc64` community schema JSON (`schema-poe2.min.json`)."""
    ensure_directories()
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    base.mkdir(parents=True, exist_ok=True)
    schema_path = base / "schema-poe2.min.json"
    if refresh or not schema_path.is_file():
        req = urllib.request.Request(DAT_SCHEMA_URL, headers={"User-Agent": "poe2-theorycraft"})
        with urllib.request.urlopen(req, timeout=45) as resp:
            schema_bytes = resp.read()
        schema_path.write_bytes(schema_bytes)
    return json.loads(schema_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 3. Selective Bundle Extraction (Strictly Read-Only on Game Folder)
# ---------------------------------------------------------------------------


def extract_client_tables(
    game_path: Path,
    datamine_dir: Path | None = None,
    force_extract: bool = False,
) -> dict[str, Any]:
    """Extract balance `.datc64` and `.csd` stat descriptions from local PoE2 bundles."""
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    extracted_dir = base / "extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = base / "extract_manifest.json"

    fp = _client_fingerprint(game_path)
    if not force_extract and manifest_path.is_file():
        try:
            prev = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                prev.get("fingerprint") == fp
                and prev.get("datc64_requested") == len(CORE_DATC64_PATHS)
                and (extracted_dir / "data" / "balance" / "skillgems.datc64").is_file()
                and (extracted_dir / "data" / "balance" / "blightcraftingrecipes.datc64").is_file()
            ):
                return {
                    "extracted_dir": str(extracted_dir),
                    "cached": True,
                    "fingerprint": fp,
                }
        except Exception:
            pass

    exe_path = ensure_extractor_tools(base)
    tools_dir = exe_path.parent

    # Pass 1: exact lowercase .datc64 paths
    res1 = subprocess.run(
        [str(exe_path), "extract-files", str(game_path), str(extracted_dir)],
        input="\n".join(CORE_DATC64_PATHS) + "\n",
        text=True,
        cwd=str(tools_dir),
        capture_output=True,
        check=False,
    )
    if res1.returncode != 0:
        raise RuntimeError(
            f"bun_extract_file.exe failed on balance tables (rc={res1.returncode}): "
            f"{(res1.stderr or res1.stdout)[-1200:]}"
        )

    # Pass 2: regex stat description .csd files
    res2 = subprocess.run(
        [str(exe_path), "extract-files", "--regex", str(game_path), str(extracted_dir)],
        input="\n".join(CSD_REGEX_PATTERNS) + "\n",
        text=True,
        cwd=str(tools_dir),
        capture_output=True,
        check=False,
    )
    if res2.returncode != 0:
        raise RuntimeError(
            f"bun_extract_file.exe failed on .csd files (rc={res2.returncode}): "
            f"{(res2.stderr or res2.stdout)[-1200:]}"
        )

    manifest = {
        "fingerprint": fp,
        "extracted_at": datetime.now(timezone.utc).isoformat(),
        "datc64_requested": len(CORE_DATC64_PATHS),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return {
        "extracted_dir": str(extracted_dir),
        "cached": False,
        "fingerprint": fp,
    }


# ---------------------------------------------------------------------------
# 4. Schema-Driven .datc64 Binary Decoder + Schema-Drift Fallback
# ---------------------------------------------------------------------------


def _col_byte_width(col: dict[str, Any]) -> int:
    if col.get("array") or col.get("type") == "array":
        return 16
    if col.get("interval"):
        return 8
    return _SCALAR_WIDTHS.get(str(col.get("type") or ""), 4)


def _find_datc64_magic(raw: bytes, row_count: int) -> int:
    if len(raw) < 4:
        return len(raw)
    if row_count <= 0:
        pos = raw.find(_DAT_MAGIC, 4)
        return pos if pos != -1 else len(raw)
    idx = 4
    first_pos = -1
    while True:
        pos = raw.find(_DAT_MAGIC, idx)
        if pos == -1:
            break
        if first_pos == -1:
            first_pos = pos
        if (pos - 4) % row_count == 0:
            return pos
        idx = pos + 1
    return first_pos if first_pos != -1 else len(raw)


def _read_utf16_string(raw: bytes, abs_offset: int) -> str:
    if abs_offset < 0 or abs_offset + 1 >= len(raw):
        return ""
    end = abs_offset
    n = len(raw)
    while end + 1 < n and not (raw[end] == 0 and raw[end + 1] == 0):
        end += 2
    try:
        return raw[abs_offset:end].decode("utf-16-le", errors="replace")
    except Exception:
        return ""


def extract_utf16_strings(raw: bytes, data_offset: int, limit: int = 2000) -> list[str]:
    """Recover clean UTF-16LE null-terminated strings from a .datc64 variable-data section."""
    start = min(len(raw), max(4, data_offset + 8))
    chunk = raw[start:]
    try:
        decoded = chunk.decode("utf-16-le", errors="ignore")
    except Exception:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in decoded.split("\x00"):
        s = part.strip()
        if len(s) >= 2 and all(32 <= ord(ch) < 127 for ch in s):
            if s not in seen:
                seen.add(s)
                out.append(s)
                if len(out) >= limit:
                    break
    return out


class Dat64Table:
    """Decoded `.datc64` table with schema-drift metadata and safe row/ref accessors."""

    def __init__(
        self,
        name: str,
        rows: list[dict[str, Any]],
        row_count: int,
        actual_row_size: int,
        expected_row_size: int,
        schema_status: str,
        columns: list[dict[str, Any]],
        fallback_strings: list[str] | None = None,
    ) -> None:
        self.name = name
        self.rows = rows
        self.row_count = row_count
        self.actual_row_size = actual_row_size
        self.expected_row_size = expected_row_size
        self.schema_status = schema_status
        self.columns = columns
        self.fallback_strings = fallback_strings or []

    def get(self, idx: int | None) -> dict[str, Any] | None:
        if idx is None or idx < 0 or idx >= len(self.rows):
            return None
        return self.rows[idx]

    def health(self) -> dict[str, Any]:
        return {
            "row_count": self.row_count,
            "actual_row_size": self.actual_row_size,
            "expected_row_size": self.expected_row_size,
            "schema_status": self.schema_status,
        }


def _decode_scalar(raw: bytes, offset: int, data_offset: int, col_type: str, is_interval: bool) -> Any:
    if is_interval:
        if offset + 8 > len(raw):
            return None
        a, b = struct.unpack_from("<ii", raw, offset)
        return [a, b]
    if col_type == "bool":
        return raw[offset] != 0 if offset < len(raw) else False
    if col_type == "i16":
        return struct.unpack_from("<h", raw, offset)[0] if offset + 2 <= len(raw) else 0
    if col_type == "u16":
        return struct.unpack_from("<H", raw, offset)[0] if offset + 2 <= len(raw) else 0
    if col_type == "i32":
        return struct.unpack_from("<i", raw, offset)[0] if offset + 4 <= len(raw) else 0
    if col_type == "u32":
        return struct.unpack_from("<I", raw, offset)[0] if offset + 4 <= len(raw) else 0
    if col_type == "f32":
        return round(float(struct.unpack_from("<f", raw, offset)[0]), 6) if offset + 4 <= len(raw) else 0.0
    if col_type == "enumrow":
        if offset + 4 > len(raw):
            return None
        val = struct.unpack_from("<I", raw, offset)[0]
        return None if val == _NULL_32 else struct.unpack_from("<i", raw, offset)[0]
    if col_type == "string":
        if offset + 8 > len(raw):
            return ""
        rel = struct.unpack_from("<Q", raw, offset)[0]
        return _read_utf16_string(raw, data_offset + rel)
    if col_type == "row":
        if offset + 8 > len(raw):
            return None
        val = struct.unpack_from("<Q", raw, offset)[0]
        return None if val >= _NULL_32 else int(val)
    if col_type == "foreignrow":
        if offset + 16 > len(raw):
            return None
        val, _ = struct.unpack_from("<QQ", raw, offset)
        return None if val >= _NULL_32 else int(val)
    return None


def parse_datc64(raw: bytes, schema_table: dict[str, Any]) -> Dat64Table:
    """Decode a raw `.datc64` binary buffer using a `schema-poe2.min.json` table definition."""
    name = str(schema_table.get("name") or "")
    columns = schema_table.get("columns") or []

    if len(raw) < 4:
        return Dat64Table(name, [], 0, 0, 0, "empty_file", columns)

    row_count = struct.unpack_from("<I", raw, 0)[0]
    data_offset = _find_datc64_magic(raw, row_count)
    actual_row_size = (data_offset - 4) // row_count if row_count > 0 else 0

    col_specs: list[tuple[str, str, bool, bool, int, int]] = []
    offset = 0
    for col in columns:
        w = _col_byte_width(col)
        cname = col.get("name")
        ctype = str(col.get("type") or "")
        is_arr = bool(col.get("array")) or ctype == "array"
        is_intv = bool(col.get("interval"))
        if cname:
            col_specs.append((str(cname), ctype, is_arr, is_intv, offset, w))
        offset += w
    expected_row_size = offset

    if row_count == 0 or expected_row_size == actual_row_size:
        schema_status = "exact"
    else:
        schema_status = "drift_detected"

    active_specs = [
        spec for spec in col_specs if spec[4] + spec[5] <= actual_row_size
    ]

    rows: list[dict[str, Any]] = []
    for r_idx in range(row_count):
        row_base = 4 + r_idx * actual_row_size
        if row_base + actual_row_size > len(raw):
            break
        rec: dict[str, Any] = {"_row": r_idx}
        for cname, ctype, is_arr, is_intv, col_off, _ in active_specs:
            cell_off = row_base + col_off
            if is_arr:
                if cell_off + 16 > len(raw):
                    rec[cname] = []
                    continue
                cnt, rel = struct.unpack_from("<QQ", raw, cell_off)
                if ctype == "array" or cnt == 0 or cnt > 2048:
                    rec[cname] = []
                    continue
                elem_w = 8 if is_intv else _SCALAR_WIDTHS.get(ctype, 0)
                if elem_w <= 0:
                    rec[cname] = []
                    continue
                elem_off = data_offset + rel
                vals: list[Any] = []
                for _i in range(cnt):
                    if elem_off + elem_w > len(raw):
                        break
                    val = _decode_scalar(raw, elem_off, data_offset, ctype, is_intv)
                    if val is not None:
                        vals.append(val)
                    elem_off += elem_w
                rec[cname] = vals
            else:
                rec[cname] = _decode_scalar(raw, cell_off, data_offset, ctype, is_intv)
        rows.append(rec)

    fallback = extract_utf16_strings(raw, data_offset) if schema_status == "drift_detected" else []
    return Dat64Table(
        name=name,
        rows=rows,
        row_count=row_count,
        actual_row_size=actual_row_size,
        expected_row_size=expected_row_size,
        schema_status=schema_status,
        columns=columns,
        fallback_strings=fallback,
    )


# ---------------------------------------------------------------------------
# 5. Plain-Text .csd Stat Description Parser
# ---------------------------------------------------------------------------


def _read_text_auto(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe"):
        return raw[2:].decode("utf-16-le", errors="replace")
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="replace")
    if len(raw) >= 4 and raw[1] == 0 and raw[3] == 0:
        return raw.decode("utf-16-le", errors="replace")
    return raw.decode("utf-8", errors="replace")


def parse_csd_text(text: str) -> dict[str, list[str]]:
    """Parse a PoE2 `.csd` stat description file into `{stat_id: [template_lines...]}`."""
    out: dict[str, list[str]] = {}
    lines = text.splitlines()
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i].strip()
        if line == "description":
            i += 1
            while i < n and not lines[i].strip():
                i += 1
            if i >= n:
                break
            header = lines[i].strip()
            hdr_tokens = header.replace('"', " ").split()
            if hdr_tokens and hdr_tokens[0].isdigit():
                hdr_tokens = hdr_tokens[1:]
            stat_ids = [tok for tok in hdr_tokens if tok and not tok.startswith("#")]
            i += 1
            templates: list[str] = []
            in_lang_section = False
            # Scan English description lines until next top-level keyword or localized `lang` block
            while i < n:
                cur = lines[i].strip()
                if cur in {"description"} or cur.startswith("no_description") or cur.startswith("include "):
                    break
                if cur.startswith("lang "):
                    in_lang_section = True
                    i += 1
                    continue
                if not cur or in_lang_section:
                    i += 1
                    continue
                m = re.search(r'"((?:[^"\\]|\\.)*)"', cur)
                if m:
                    tmpl = m.group(1).replace("\\n", " ").replace('\\"', '"').strip()
                    if tmpl and tmpl not in templates:
                        templates.append(tmpl)
                i += 1
            for sid in stat_ids:
                existing = out.setdefault(sid, [])
                for tmpl in templates:
                    if tmpl not in existing:
                        existing.append(tmpl)
            continue
        i += 1
    return out


def load_csd_descriptions(extracted_dir: Path) -> dict[str, list[str]]:
    """Load all extracted `.csd` stat descriptions under `extracted_dir/data/statdescriptions`."""
    csd_root = extracted_dir / "data" / "statdescriptions"
    if not csd_root.is_dir():
        return {}
    merged: dict[str, list[str]] = {}
    for csd_file in sorted(csd_root.rglob("*.csd")):
        parsed = parse_csd_text(_read_text_auto(csd_file))
        for sid, tmpls in parsed.items():
            target = merged.setdefault(sid, [])
            for t in tmpls:
                if t not in target:
                    target.append(t)
    return merged


# ---------------------------------------------------------------------------
# 6. Snapshot Builder & Patch Diff Against data/poe2.db
# ---------------------------------------------------------------------------


def _load_schema_lookup(schema: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(tbl["name"]).lower(): tbl
        for tbl in (schema.get("tables") or [])
        if tbl.get("name")
    }


def _load_tables(
    extracted_dir: Path,
    schema_lookup: dict[str, dict[str, Any]],
) -> dict[str, Dat64Table]:
    tables: dict[str, Dat64Table] = {}
    bal_dir = extracted_dir / "data" / "balance"
    for dat_file in sorted(bal_dir.glob("*.datc64")) if bal_dir.is_dir() else []:
        tname = dat_file.stem.lower()
        stbl = schema_lookup.get(tname)
        if not stbl:
            continue
        tables[tname] = parse_datc64(dat_file.read_bytes(), stbl)
    return tables


def _existing_db_names(conn: sqlite3.Connection) -> dict[str, set[str]]:
    def _col_set(table: str) -> set[str]:
        rows = conn.execute(f"SELECT name FROM {table}").fetchall()
        return {str(r[0]).strip().lower() for r in rows if r and r[0]}

    return {
        "gems": _col_set("gems"),
        "passives": _col_set("passives"),
        "bases": _col_set("bases"),
        "uniques": _col_set("uniques"),
    }


def _ref_str(tbl: Dat64Table | None, idx: int | None, *keys: str) -> str:
    row = tbl.get(idx) if tbl else None
    if not row:
        return ""
    for k in keys:
        val = row.get(k)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _resolve_weapon_reqs(
    active_row: dict[str, Any],
    tables: dict[str, Dat64Table],
) -> list[str]:
    req_tbl = tables.get("activeskillweaponrequirement")
    wield_tbl = tables.get("wieldableclasses")
    ic_tbl = tables.get("itemclasses")

    req_row = req_tbl.get(active_row.get("WeaponRequirements")) if req_tbl else None
    if not req_row:
        return []
    wield_refs = req_row.get("WieldableClasses") or []
    names: list[str] = []
    seen: set[str] = set()
    for ref_id in wield_refs:
        if not isinstance(ref_id, int):
            continue
        wrow = wield_tbl.get(ref_id) if wield_tbl else None
        if not wrow:
            continue
        ic_id = wrow.get("ItemClass")
        if not isinstance(ic_id, int):
            continue
        ic = _ref_str(ic_tbl, ic_id, "Name", "Id")
        if ic and ic not in seen:
            seen.add(ic)
            names.append(ic)
    return names


def _build_snapshot(
    tables: dict[str, Dat64Table],
    csd_map: dict[str, list[str]],
    conn: sqlite3.Connection,
    game_path: Path,
    fingerprint: dict[str, Any],
) -> dict[str, Any]:
    existing = _existing_db_names(conn)

    t_skillgems = tables.get("skillgems")
    t_gemeffects = tables.get("gemeffects")
    t_ge = tables.get("grantedeffects")
    t_ge_lvl = tables.get("grantedeffectsperlevel")
    t_ss = tables.get("grantedeffectstatsets")
    t_ss_lvl = tables.get("grantedeffectstatsetsperlevel")
    t_active = tables.get("activeskills")
    t_atype = tables.get("activeskilltype")
    t_gemtags = tables.get("gemtags")
    t_bases = tables.get("baseitemtypes")
    t_ic = tables.get("itemclasses")
    t_ivi = tables.get("itemvisualidentity")
    t_stats = tables.get("stats")
    t_passives = tables.get("passiveskills")
    t_asc = tables.get("ascendancy")
    t_words = tables.get("words")
    t_uniques = tables.get("uniquestashlayout")
    t_sup = tables.get("supportgems")
    t_sup_fam = tables.get("supportgemfamily")
    t_soulcores = tables.get("soulcores")

    # Index GrantedEffects by Id & build per-level lookups
    ge_by_id: dict[str, int] = {}
    if t_ge:
        for row in t_ge.rows:
            gid = str(row.get("Id") or "")
            if gid:
                ge_by_id[gid] = row["_row"]

    ge_levels: dict[int, list[dict[str, Any]]] = {}
    if t_ge_lvl:
        for row in t_ge_lvl.rows:
            ge_idx = row.get("GrantedEffect")
            if isinstance(ge_idx, int):
                ge_levels.setdefault(ge_idx, []).append(row)
        for rows in ge_levels.values():
            rows.sort(key=lambda r: int(r.get("Level") or 0))

    ss_levels: dict[int, list[dict[str, Any]]] = {}
    ss_by_ge: dict[int, int] = {}
    if t_ss_lvl:
        for row in t_ss_lvl.rows:
            ss_idx = row.get("StatSet")
            if isinstance(ss_idx, int):
                ss_levels.setdefault(ss_idx, []).append(row)
            for g_idx in row.get("GrantedEffects") or []:
                if isinstance(g_idx, int) and isinstance(ss_idx, int):
                    ss_by_ge.setdefault(g_idx, ss_idx)
        for rows in ss_levels.values():
            rows.sort(key=lambda r: int(r.get("GemLevel") or 0))

    sup_by_sg: dict[int, dict[str, Any]] = {}
    if t_sup:
        for row in t_sup.rows:
            sg_idx = row.get("SkillGem")
            if isinstance(sg_idx, int):
                sup_by_sg[sg_idx] = row

    def _describe_stat_id(stat_idx: int | None) -> tuple[str, str]:
        sid = _ref_str(t_stats, stat_idx, "Id")
        if not sid:
            return "", ""
        tmpls = csd_map.get(sid) or []
        return sid, (tmpls[0] if tmpls else sid)

    def _extract_ge_metrics(ge_idx: int | None) -> dict[str, Any]:
        ge_row = t_ge.get(ge_idx) if (t_ge and isinstance(ge_idx, int)) else None
        ge_lvl_list = ge_levels.get(ge_idx, []) if isinstance(ge_idx, int) else []
        lvl20 = next(
            (r for r in reversed(ge_lvl_list) if int(r.get("Level") or 0) <= 20),
            ge_lvl_list[-1] if ge_lvl_list else None,
        )

        ss_direct = ge_row.get("StatSet") if ge_row else None
        ss_idx = ss_direct if isinstance(ss_direct, int) else (ss_by_ge.get(ge_idx) if isinstance(ge_idx, int) else None)
        ss_row = t_ss.get(ss_idx) if (t_ss and isinstance(ss_idx, int)) else None
        ss_lvl_list = ss_levels.get(ss_idx, []) if isinstance(ss_idx, int) else []
        ss_lvl20 = next(
            (r for r in reversed(ss_lvl_list) if int(r.get("GemLevel") or 0) <= 20),
            ss_lvl_list[-1] if ss_lvl_list else None,
        )

        stat_lines: list[dict[str, Any]] = []
        if ss_row:
            c_stats = ss_row.get("ConstantStats") or []
            c_vals = ss_row.get("ConstantStatsValues") or []
            for idx_s, st_id in enumerate(c_stats):
                sid, desc = _describe_stat_id(st_id)
                if sid:
                    val = c_vals[idx_s] if idx_s < len(c_vals) else None
                    stat_lines.append({"stat_id": sid, "value": val, "description": desc})
        if ss_lvl20:
            f_stats = ss_lvl20.get("FloatStats") or []
            b_vals = ss_lvl20.get("BaseResolvedValues") or []
            for idx_s, st_id in enumerate(f_stats):
                sid, desc = _describe_stat_id(st_id)
                if sid and not any(x["stat_id"] == sid for x in stat_lines):
                    val = b_vals[idx_s] if idx_s < len(b_vals) else None
                    stat_lines.append({"stat_id": sid, "value": val, "description": desc})

        raw_atk_spd = lvl20.get("AttackSpeedMultiplier") if lvl20 else None
        atk_spd_pct = (100 + int(raw_atk_spd)) if raw_atk_spd is not None else None

        crit_pct = None
        if ss_lvl20:
            raw_crit = ss_lvl20.get("AttackCritChance") or ss_lvl20.get("SpellCritChance") or 0
            if raw_crit:
                crit_pct = round(float(raw_crit) / 100.0, 2)

        dmg_eff_pct = None
        if ss_lvl20 and ss_lvl20.get("BaseMultiplier") is not None:
            dmg_eff_pct = round(100.0 + float(ss_lvl20["BaseMultiplier"]) / 100.0, 2)

        return {
            "ge_row": ge_row,
            "cast_time_ms": ge_row.get("CastTime") if ge_row else None,
            "attack_speed_mult_pct": atk_spd_pct,
            "cost_multiplier_pct": lvl20.get("CostMultiplier") if lvl20 else None,
            "cooldown_ms": lvl20.get("Cooldown") if lvl20 else None,
            "crit_chance_pct": crit_pct,
            "damage_effectiveness_pct": dmg_eff_pct,
            "stat_lines": stat_lines,
        }

    # 1. Decode SkillGems + GrantedEffects
    gems_out: list[dict[str, Any]] = []
    seen_gem_names: set[str] = set()
    gem_out_by_name: dict[str, dict[str, Any]] = {}
    gem_name_by_row: dict[int, str] = {}
    if t_skillgems:
        for row in t_skillgems.rows:
            base_row = t_bases.get(row.get("BaseItemType")) if t_bases else None
            base_name = str(base_row.get("Name") or "").strip() if base_row else ""
            ge_eff_idx = (row.get("GemEffects") or [None])[0]
            ge_eff_row = t_gemeffects.get(ge_eff_idx) if t_gemeffects else None
            ge_idx = ge_eff_row.get("GrantedEffect") if ge_eff_row else None
            ge_metrics = _extract_ge_metrics(ge_idx)
            ge_row = ge_metrics["ge_row"]

            display_name = base_name or _ref_str(t_gemeffects, ge_eff_idx, "Name", "SupportName")
            active_idx = ge_row.get("ActiveSkill") if ge_row else None
            active_row = t_active.get(active_idx) if (t_active and isinstance(active_idx, int)) else None
            if not display_name and active_row:
                display_name = str(active_row.get("DisplayedName") or active_row.get("Id") or "").strip()
            if display_name:
                gem_name_by_row[row["_row"]] = display_name.lower()
            if display_name and display_name.lower() in seen_gem_names:
                # Some names cover a legacy row and a live one (Elemental Penetration, Skeletal Sniper): the craftable row decides.
                earlier = gem_out_by_name.get(display_name.lower())
                dup_level = int(row.get("CraftingLevel") or 0)
                dup_types = [int(x) for x in (row.get("CraftingTypes") or []) if isinstance(x, int)]
                if earlier is not None and (dup_level > 0 or dup_types) and earlier["availability"] != "craftable":
                    earlier.update(availability="craftable", crafting_level=dup_level, crafting_types=dup_types)
                continue
            if not display_name:
                continue
            seen_gem_names.add(display_name.lower())

            is_support = bool(ge_row.get("IsSupport")) if ge_row else False
            gem_tags = [
                _ref_str(t_gemtags, tidx, "Name", "Id")
                for tidx in ((ge_eff_row.get("GemTags") if ge_eff_row else None) or [])
            ]
            gem_tags = [t for t in gem_tags if t]

            active_types: list[str] = []
            if active_row and t_atype:
                for at_idx in active_row.get("ActiveSkillTypes") or []:
                    at = _ref_str(t_atype, at_idx, "Id")
                    if at:
                        active_types.append(at)

            allowed_types: list[str] = []
            if ge_row and t_atype:
                for at_idx in ge_row.get("AllowedActiveSkillTypes") or []:
                    at = _ref_str(t_atype, at_idx, "Id")
                    if at:
                        allowed_types.append(at)

            sup_families: list[str] = []
            sup_row = sup_by_sg.get(row["_row"])
            if sup_row and t_sup_fam:
                for f_idx in sup_row.get("Family") or []:
                    fn = _ref_str(t_sup_fam, f_idx, "Name", "Id")
                    if fn:
                        sup_families.append(fn)

            weapon_reqs = _resolve_weapon_reqs(active_row, tables) if active_row else []
            crafting_level = int(row.get("CraftingLevel") or 0)
            crafting_types = [int(x) for x in (row.get("CraftingTypes") or []) if isinstance(x, int)]
            is_lineage = bool(sup_row.get("IsLineage")) if sup_row else False
            dname_low = display_name.lower()
            is_dnt = dname_low.startswith("[dnt") or dname_low == "coming soon"
            if is_dnt:
                availability = "retired_or_unavailable"
            elif crafting_level > 0 or crafting_types:
                availability = "craftable"
            elif is_lineage:
                availability = "lineage"
            elif is_support:
                availability = "retired_or_unavailable"
            else:
                availability = "non_craftable"

            icon_path = str(
                (sup_row.get("Icon") if sup_row else None)
                or (active_row.get("Icon") if active_row else None)
                or ""
            ).strip()

            gems_out.append(
                {
                    "name": display_name,
                    "granted_effect_id": str(ge_row.get("Id") or "") if ge_row else "",
                    "icon_path": icon_path,
                    "is_support": is_support,
                    "gem_type": "Support" if is_support else ("Spell" if "Spell" in active_types else "Attack"),
                    "min_level_req": row.get("MinLevelReq") or 1,
                    "crafting_level": crafting_level,
                    "crafting_types": crafting_types,
                    "is_lineage": is_lineage,
                    "availability": availability,
                    "tags": gem_tags,
                    "active_skill_types": active_types[:20],
                    "allowed_support_types": allowed_types[:20],
                    "support_families": sup_families,
                    "weapon_requirements": weapon_reqs,
                    "description": str((active_row.get("Description") if active_row else None) or (ge_eff_row.get("SupportText") if ge_eff_row else "") or "").strip(),
                    "cast_time_ms": ge_metrics["cast_time_ms"],
                    "attack_speed_mult_pct": ge_metrics["attack_speed_mult_pct"],
                    "cost_multiplier_pct": ge_metrics["cost_multiplier_pct"],
                    "cooldown_ms": ge_metrics["cooldown_ms"],
                    "crit_chance_pct": ge_metrics["crit_chance_pct"],
                    "damage_effectiveness_pct": ge_metrics["damage_effectiveness_pct"],
                    "stats": ge_metrics["stat_lines"][:25],
                    "is_new": display_name.lower() not in existing["gems"],
                }
            )
            gem_out_by_name[display_name.lower()] = gems_out[-1]

        # A gem made by using another one (Spectre from Bind Spectre, Companion from Tame Beast) is as easy to get as that gem.
        for row in t_skillgems.rows:
            made = gem_out_by_name.get(gem_name_by_row.get(row["_row"], ""))
            source = gem_out_by_name.get(gem_name_by_row.get(row.get("BaseSkillGem"), "")) if isinstance(row.get("BaseSkillGem"), int) else None
            if made is not None and source is not None and made is not source and source["availability"] == "craftable" and made["availability"] == "non_craftable":
                made.update(availability="craftable", crafting_level=source["crafting_level"], obtained_from=source["name"])

    # Also capture any player-facing ActiveSkills not yet in SkillGems
    if t_active:
        for arow in t_active.rows:
            dname = str(arow.get("DisplayedName") or "").strip()
            if not dname or dname.lower() in seen_gem_names:
                continue
            if arow.get("HideOnWebsite") and not arow.get("IsGem"):
                continue
            seen_gem_names.add(dname.lower())
            ge_str = str(arow.get("GrantedEffect") or "")
            ge_idx = ge_by_id.get(ge_str)
            ge_metrics = _extract_ge_metrics(ge_idx)
            active_types: list[str] = []
            if t_atype:
                for at_idx in arow.get("ActiveSkillTypes") or []:
                    at = _ref_str(t_atype, at_idx, "Id")
                    if at:
                        active_types.append(at)
            weapon_reqs = _resolve_weapon_reqs(arow, tables)
            gems_out.append(
                {
                    "name": dname,
                    "granted_effect_id": ge_str,
                    "is_support": False,
                    "gem_type": "Spell" if "Spell" in active_types else ("Attack" if "Attack" in active_types else "ActiveSkill"),
                    "min_level_req": 1,
                    "tags": [],
                    "active_skill_types": active_types[:20],
                    "allowed_support_types": [],
                    "support_families": [],
                    "weapon_requirements": weapon_reqs,
                    "description": str(arow.get("Description") or "").strip(),
                    "cast_time_ms": ge_metrics["cast_time_ms"],
                    "attack_speed_mult_pct": ge_metrics["attack_speed_mult_pct"],
                    "cost_multiplier_pct": ge_metrics["cost_multiplier_pct"],
                    "cooldown_ms": ge_metrics["cooldown_ms"],
                    "crit_chance_pct": ge_metrics["crit_chance_pct"],
                    "damage_effectiveness_pct": ge_metrics["damage_effectiveness_pct"],
                    "stats": ge_metrics["stat_lines"][:25],
                    "is_new": dname.lower() not in existing["gems"],
                }
            )

    # 2. Decode PassiveSkills
    passives_out: list[dict[str, Any]] = []
    seen_passives: set[str] = set()
    if t_passives:
        for prow in t_passives.rows:
            pname = str(prow.get("Name") or "").strip()
            if not pname:
                continue
            graph_id = prow.get("PassiveSkillGraphId")
            dedup_key = f"{pname.lower()}#{graph_id}"
            if dedup_key in seen_passives:
                continue
            seen_passives.add(dedup_key)
            asc_name = _ref_str(t_asc, prow.get("VisibleForAscendancy"), "Name", "Id")
            st_ids = prow.get("Stats") or []
            st_vals = [prow.get(f"Stat{i}Value") for i in range(1, 8)]
            p_stats: list[dict[str, Any]] = []
            for idx_s, st_ref in enumerate(st_ids):
                sid, desc = _describe_stat_id(st_ref)
                if sid:
                    p_stats.append(
                        {
                            "stat_id": sid,
                            "value": st_vals[idx_s] if idx_s < len(st_vals) else None,
                            "description": desc,
                        }
                    )
            passives_out.append(
                {
                    "id": str(prow.get("Id") or "").strip(),
                    "name": pname,
                    "graph_id": graph_id,
                    "ascendancy": asc_name,
                    "is_keystone": bool(prow.get("IsKeystone")),
                    "is_notable": bool(prow.get("IsNotable")),
                    "stats": p_stats,
                    "is_new": pname.lower() not in existing["passives"],
                }
            )

    # 3. Decode BaseItemTypes + SoulCores
    soulcore_set: set[int] = set()
    if t_soulcores:
        for scrow in t_soulcores.rows:
            if isinstance(scrow.get("BaseItemType"), int):
                soulcore_set.add(scrow["BaseItemType"])

    bases_out: list[dict[str, Any]] = []
    seen_bases: set[str] = set()
    if t_bases:
        for brow in t_bases.rows:
            bname = str(brow.get("Name") or "").strip()
            if not bname or bname.lower() in seen_bases:
                continue
            seen_bases.add(bname.lower())
            ic_name = _ref_str(t_ic, brow.get("ItemClass"), "Name", "Id")
            icon_path = _ref_str(t_ivi, brow.get("ItemVisualIdentity"), "DDSFile")
            bases_out.append(
                {
                    "name": bname,
                    "id": str(brow.get("Id") or ""),
                    "item_class": ic_name,
                    "drop_level": brow.get("DropLevel") or 1,
                    "is_soul_core": brow["_row"] in soulcore_set,
                    "icon_path": icon_path,
                    "is_new": bname.lower() not in existing["bases"],
                }
            )

    # 4. Decode Unique Names from UniqueStashLayout -> Words
    uniques_out: list[dict[str, Any]] = []
    seen_uniques: set[str] = set()
    if t_uniques and t_words:
        for urow in t_uniques.rows:
            uname = _ref_str(t_words, urow.get("WordsKey"), "Text2", "Text")
            if not uname or uname.lower() in seen_uniques:
                continue
            seen_uniques.add(uname.lower())
            u_icon = _ref_str(t_ivi, urow.get("ItemVisualIdentityKey"), "DDSFile")
            uniques_out.append(
                {
                    "name": uname,
                    "icon_path": u_icon,
                    "is_new": not any(uname.lower() == u or uname.lower() in u for u in existing["uniques"]),
                }
            )

    # 4b. Decode Live Patch Anoint Recipes from BlightCraftingRecipes -> Results -> PassiveSkills
    anoint_recipes_out: dict[str, dict[str, Any]] = {}
    t_bci = tables.get("blightcraftingitems")
    t_bcr = tables.get("blightcraftingrecipes")
    t_bcres = tables.get("blightcraftingresults")
    if t_bci and t_bcr and t_bcres and t_passives:
        oil_info: dict[int, tuple[str, int]] = {}
        for i_row in t_bci.rows:
            short = str(i_row.get("NameShort") or "").strip()
            tier = int(i_row.get("Tier") or 0)
            if short:
                oil_info[i_row["_row"]] = (short, tier)
        for r_row in t_bcr.rows:
            res_idx = r_row.get("BlightCraftingResult")
            res_row = t_bcres.get(res_idx) if isinstance(res_idx, int) else None
            if not res_row:
                continue
            ps_idx = res_row.get("PassiveSkill")
            ps_row = t_passives.get(ps_idx) if isinstance(ps_idx, int) else None
            if not ps_row:
                continue
            graph_id = ps_row.get("PassiveSkillGraphId")
            pname = str(ps_row.get("Name") or "").strip()
            oil_refs = r_row.get("BlightCraftingItems") or []
            oils: list[str] = []
            max_tier = 0
            for oidx in oil_refs:
                if isinstance(oidx, int) and oidx in oil_info:
                    oname, otier = oil_info[oidx]
                    oils.append(oname)
                    if otier > max_tier:
                        max_tier = otier
            if graph_id is not None and oils:
                anoint_recipes_out[str(int(graph_id))] = {
                    "passive_id": int(graph_id),
                    "passive_name": pname,
                    "oils": oils,
                    "max_oil_tier": max_tier,
                }

    table_health = {name: tbl.health() for name, tbl in sorted(tables.items())}
    league_name = ""
    t_ln = tables.get("leaguenames")
    if t_ln and t_ln.rows:
        for row in reversed(t_ln.rows):
            for k, v in row.items():
                if not k.startswith("_") and isinstance(v, str) and v.strip():
                    league_name = v.strip()
                    break
            if league_name:
                break

    return {
        "schema_version": 2,
        "extracted_at": datetime.now(timezone.utc).isoformat(),
        "game_path": str(game_path),
        "fingerprint": fingerprint,
        "latest_league_string": league_name,
        "table_health": table_health,
        "csd_stat_count": len(csd_map),
        "gems": gems_out,
        "passives": passives_out,
        "bases": bases_out,
        "uniques": uniques_out,
        "anoint_recipes": anoint_recipes_out,
        "stat_descriptions": {k: v[:2] for k, v in csd_map.items()},
    }


def write_keyword_definitions(tables: dict[str, Dat64Table], base: Path) -> int:
    """Save the client's keyword popups where `keywords` reads them. Returns how many there are."""
    table = tables.get("keywordpopups")
    found: dict[str, dict[str, str]] = {}
    for row in table.rows if table else []:
        key, term, text = (str(row.get(k) or "").strip() for k in ("Id", "Term", "Definition"))
        if key and term and text and term != "Test" and "DNT" not in term + text:
            found[key] = {"term": term, "definition": text.replace("\r\n", "\n")}
    if found:
        (base / "keyword_definitions.json").write_text(json.dumps({"keywords": found}, ensure_ascii=False, indent=0), encoding="utf-8")
        keywords.load_keywords.cache_clear()
        keywords._by_name.cache_clear()
    return len(found)


def _matches_query(rec: dict[str, Any], q_low: str) -> bool:
    if not q_low:
        return True
    blob = json.dumps(rec, ensure_ascii=False).lower()
    tokens = [t for t in re.findall(r"[a-z0-9_]+", q_low) if t]
    return all(tok in blob for tok in tokens)


def datamine_local_client(
    conn: sqlite3.Connection,
    game_path: str | None = None,
    refresh_schema: bool = False,
    force_extract: bool = False,
    filter_query: str | None = None,
    datamine_dir: Path | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Read-only datamine of local Steam/GGPK PoE2 client -> diff against `data/poe2.db`."""
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    base.mkdir(parents=True, exist_ok=True)

    install_path = detect_poe2_install(game_path)
    ext_meta = extract_client_tables(install_path, datamine_dir=base, force_extract=force_extract)
    schema = ensure_dat_schema(datamine_dir=base, refresh=refresh_schema)
    schema_lookup = _load_schema_lookup(schema)
    extracted_dir = Path(ext_meta["extracted_dir"])
    tables = _load_tables(extracted_dir, schema_lookup)
    csd_map = load_csd_descriptions(extracted_dir)

    keyword_count = write_keyword_definitions(tables, base)

    snapshot = _build_snapshot(tables, csd_map, conn, install_path, ext_meta["fingerprint"])
    snap_path = (base / "latest_snapshot.json").resolve()
    snap_path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")

    new_gems = [g for g in snapshot["gems"] if g["is_new"]]
    new_passives = [p for p in snapshot["passives"] if p["is_new"]]
    new_bases = [b for b in snapshot["bases"] if b["is_new"]]
    new_uniques = [u for u in snapshot["uniques"] if u["is_new"]]

    q_low = (filter_query or "").strip().lower()
    filtered = {}
    if q_low:
        filtered = {
            "query": filter_query,
            "gems": [g for g in snapshot["gems"] if _matches_query(g, q_low)][:limit],
            "passives": [p for p in snapshot["passives"] if _matches_query(p, q_low)][:limit],
            "bases": [b for b in snapshot["bases"] if _matches_query(b, q_low)][:limit],
            "uniques": [u for u in snapshot["uniques"] if _matches_query(u, q_low)][:limit],
        }

    drifted = {k: v for k, v in snapshot["table_health"].items() if v.get("schema_status") != "exact"}
    return {
        "game_path": str(install_path),
        "cached_extraction": ext_meta["cached"],
        "snapshot_path": str(snap_path),
        "latest_league_string": snapshot["latest_league_string"],
        "counts": {
            "total_gems_and_skills": len(snapshot["gems"]),
            "total_passives": len(snapshot["passives"]),
            "total_bases": len(snapshot["bases"]),
            "total_uniques": len(snapshot["uniques"]),
            "csd_stat_descriptions": snapshot["csd_stat_count"],
            "keyword_definitions": keyword_count,
            "new_gems_vs_pob2_db": len(new_gems),
            "new_passives_vs_pob2_db": len(new_passives),
            "new_bases_vs_pob2_db": len(new_bases),
            "new_uniques_vs_pob2_db": len(new_uniques),
        },
        "table_health_summary": {
            "tables_decoded": len(snapshot["table_health"]),
            "exact_tables": len(snapshot["table_health"]) - len(drifted),
            "drifted_tables": list(drifted.keys()),
            "drifted_details": drifted,
        },
        "new_gems_preview": new_gems[:limit],
        "new_passives_preview": new_passives[:limit],
        "new_bases_preview": new_bases[:limit],
        "new_uniques_preview": new_uniques[:limit],
        "filtered_results": filtered,
    }


# ---------------------------------------------------------------------------
# 7. Snapshot Search & Pre-PoB2 Proxy Skill Bridge
# ---------------------------------------------------------------------------


def _load_snapshot(datamine_dir: Path | None = None) -> dict[str, Any]:
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    snap_path = base / "latest_snapshot.json"
    if not snap_path.is_file():
        raise FileNotFoundError(
            f"No datamined snapshot found at {snap_path}. Run `datamine_local_client` / `poe2-tc datamine` first."
        )
    return json.loads(snap_path.read_text(encoding="utf-8"))


def load_latest_snapshot(datamine_dir: Path | None = None) -> dict[str, Any] | None:
    """Best-effort loader for ``latest_snapshot.json``; returns ``None`` if absent or unreadable."""
    try:
        return _load_snapshot(datamine_dir=datamine_dir)
    except Exception:
        return None


# Gem availability, anoint recipes, ids and icon names for installs without a local snapshot (scripts/export_game_lookup.py).
PACKAGED_LOOKUP = Path(__file__).with_name("game_lookup.json")


def load_overlay() -> dict[str, Any] | None:
    """Game facts PoB2 does not have: the local snapshot if this PC has one, otherwise the lookup shipped with the project."""
    snap = load_latest_snapshot()
    if snap is not None:
        return snap
    try:
        return json.loads(PACKAGED_LOOKUP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def check_client_freshness(
    datamine_dir: Path | None = None,
    game_path: str | None = None,
) -> dict[str, Any]:
    """Fast, strictly read-only (<5ms) check comparing installed PoE2 client vs cached datamine snapshot."""
    base = Path(datamine_dir or DATAMINE_DIR).resolve()
    snap_path = base / "latest_snapshot.json"
    snap: dict[str, Any] | None = None
    if snap_path.is_file():
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
        except Exception:
            snap = None

    client_path: Path | None = None
    live_fp: dict[str, Any] | None = None
    try:
        client_path = detect_poe2_install(game_path)
        live_fp = _client_fingerprint(client_path)
    except Exception:
        client_path = None
        live_fp = None

    snap_fp = snap.get("fingerprint") if isinstance(snap, dict) else None
    schema_ver = int(snap.get("schema_version") or 0) if isinstance(snap, dict) else 0
    has_availability = bool(
        isinstance(snap, dict)
        and schema_ver >= 2
        and isinstance(snap.get("anoint_recipes"), dict)
    )
    matches = bool(live_fp and snap_fp and live_fp == snap_fp)
    # Without a local snapshot the packaged lookup is used, so an ordinary player is never sent to read game files.
    needs_datamine = bool(client_path is not None and snap is not None and (not matches or not has_availability))
    return {
        "client_detected": client_path is not None,
        "client_path": str(client_path) if client_path else None,
        "snapshot_exists": snap is not None,
        "snapshot_schema_version": schema_ver,
        "snapshot_extracted_at": snap.get("extracted_at") if isinstance(snap, dict) else None,
        "latest_league_string": snap.get("latest_league_string") if isinstance(snap, dict) else None,
        "client_matches_snapshot": matches,
        "has_availability_and_anoints": has_availability,
        "needs_datamine": needs_datamine,
    }


def search_datamined_data(
    query: str,
    kind: str = "all",
    only_new: bool = False,
    limit: int = 25,
    datamine_dir: Path | None = None,
) -> dict[str, Any]:
    """Search `latest_snapshot.json` across gems, passives, bases, uniques, and stat descriptions."""
    snap = _load_snapshot(datamine_dir)
    q_low = (query or "").strip().lower()
    k_norm = (kind or "all").strip().lower()
    limit = max(1, min(100, int(limit)))

    results: dict[str, Any] = {
        "query": query,
        "kind": k_norm,
        "only_new": only_new,
    }
    buckets = ("gems", "passives", "bases", "uniques") if k_norm == "all" else (k_norm,)
    for b in buckets:
        if b == "stat_descriptions":
            matches = [
                {"stat_id": sid, "templates": tmpls}
                for sid, tmpls in (snap.get("stat_descriptions") or {}).items()
                if (not q_low or q_low in sid.lower() or any(q_low in t.lower() for t in tmpls))
            ]
            results[b] = matches[:limit]
            continue
        if b not in ("gems", "passives", "bases", "uniques"):
            raise ValueError(f"Unsupported datamine search kind '{kind}'. Use all, gems, passives, bases, uniques, or stat_descriptions.")
        items = snap.get(b) or []
        if only_new:
            items = [it for it in items if it.get("is_new")]
        results[b] = [it for it in items if _matches_query(it, q_low)][:limit]

    if k_norm == "all":
        sd = snap.get("stat_descriptions") or {}
        results["stat_descriptions"] = [
            {"stat_id": sid, "templates": tmpls}
            for sid, tmpls in sd.items()
            if (not q_low or q_low in sid.lower() or any(q_low in t.lower() for t in tmpls))
        ][:limit]
    return results


# GGPK ItemClasses names (plural) -> PoB2 `weaponTypes` keys (lower-case). PoB2 labels
# Quarterstaves as weapon type "Staff" (Data.lua: Staff = { label = "Quarterstaff" }) and
# unarmed skills as "None".
_WEAPON_TOKEN_ALIASES = {
    "quarterstaves": "staff",
    "quarterstaff": "staff",
    "staves": "staff",
    "warstaff": "staff",
    "unarmed": "none",
}


def _weapon_tokens(val: Any) -> set[str]:
    items = val if isinstance(val, (list, tuple)) else str(val or "").split(",")
    out: set[str] = set()
    for raw in items:
        t = str(raw or "").strip().lower()
        if not t:
            continue
        if t in _WEAPON_TOKEN_ALIASES:
            t = _WEAPON_TOKEN_ALIASES[t]
        elif t.endswith("staves"):
            t = t[:-6] + "staff"
        elif t.endswith("s") and len(t) > 3:
            t = t[:-1]
        out.add(t)
    return out


def _normalize_eff_pct(raw_eff: Any) -> float:
    val = float(raw_eff or 0.0)
    if val <= 0.0:
        return 0.0
    if val <= 20.0:
        return round(val * 100.0, 2)
    return round(val, 2)


def _pick_proxy_gem(
    conn: sqlite3.Connection,
    dm_gem: dict[str, Any],
) -> str:
    dm_name = str(dm_gem.get("name") or "").strip()
    is_sup = bool(dm_gem.get("is_support"))
    rows = conn.execute(
        "SELECT * FROM gems WHERE unique_triggered = 0 ORDER BY name"
    ).fetchall()

    # Prefer exact gem name match first (handles re-calibration of existing PoB2 skills cleanly).
    for r in rows:
        if str(r["name"] or "").strip().lower() == dm_name.lower() and (
            (str(r["gem_type"] or "").lower() == "support") == is_sup
        ):
            return str(r["name"])

    reqs = _weapon_tokens(dm_gem.get("weapon_requirements") or [])
    gem_type = str(dm_gem.get("gem_type") or "").strip().lower()
    dm_tags = {
        str(t).strip().lower()
        for t in (dm_gem.get("tags") or []) + (dm_gem.get("active_skill_types") or [])
        if str(t).strip()
    }
    dm_eff_pct = dm_gem.get("damage_effectiveness_pct")
    dm_eff_val = float(dm_eff_pct) if dm_eff_pct is not None else 0.0

    best_name: str | None = None
    best_score = -1e9
    for r in rows:
        gt_str = str(r["gem_type"] or "").strip().lower()
        if (gt_str == "support") != is_sup:
            continue
        w_tokens = _weapon_tokens(r["weapon_types"])
        score = 0.0
        if reqs:
            overlap = reqs & w_tokens
            if overlap:
                score += 6.0 * len(overlap)
            elif w_tokens:
                score -= 4.0
        if gem_type and gt_str == gem_type:
            score += 3.0
        r_tags = {
            tok.strip().lower()
            for tok in re.split(r"[,;\s]+", f"{r['tag_string'] or ''} {r['tags_text'] or ''}")
            if tok.strip()
        }
        score += 1.2 * len(dm_tags & r_tags)
        p_eff = _normalize_eff_pct(r["damage_eff"])
        if dm_eff_val > 0 and p_eff > 0:
            score += max(0.0, 1.5 - abs(dm_eff_val - p_eff) / 100.0)
        # Prefer proxies whose speed/crit/effectiveness need the smallest calibration delta.
        score -= min(1.5, _calibration_distance(dm_gem, r) / 50.0)
        if best_name is None or score > best_score:
            best_score = score
            best_name = str(r["name"])
    if best_name is None:
        kind = "support" if is_sup else "active skill"
        raise ValueError(
            f"No indexed {kind} gem can proxy '{dm_name}'; pass proxy_skill_name explicitly."
        )
    return best_name


def _row_get(row: Any, key: str) -> Any:
    try:
        return row[key] if key in set(row.keys()) else None
    except (AttributeError, TypeError):
        return row.get(key) if isinstance(row, dict) else None


def _is_attack_gem(gem_type: Any) -> bool:
    return "attack" in str(gem_type or "").lower()


def compute_proxy_calibration(dm_gem: dict[str, Any], proxy_row: Any) -> dict[str, Any]:
    """Compare a datamined gem against an indexed PoB2 proxy row in matching units.

    Units (both sides): attack speed = signed delta folded to percent of base (100 = no change,
    PoB2 ``attackSpeedMultiplier`` -20 -> 80); damage effectiveness = percent (PoB2 ``baseMultiplier``
    1.72 -> 172); crit = percent; cast time = seconds (datamine ``cast_time_ms`` / 1000).
    Attack skills are calibrated only on attack speed, spells only on cast time.
    Returns the PoB2 custom-mod lines plus the raw numeric deltas (empty mods == exact match).
    """
    mods: list[str] = []
    rationale: list[str] = []
    deltas: dict[str, float] = {}

    is_attack = _is_attack_gem(dm_gem.get("gem_type")) or _is_attack_gem(_row_get(proxy_row, "gem_type"))
    raw_proxy_spd = _row_get(proxy_row, "attack_speed_mult_pct")
    proxy_atk_spd_pct = float(raw_proxy_spd) if (raw_proxy_spd is not None and float(raw_proxy_spd) > 0) else 100.0
    proxy_cast_time = float(_row_get(proxy_row, "cast_time") or 0.0)
    proxy_crit = float(_row_get(proxy_row, "base_crit") or 0.0)
    proxy_dmg_eff = _normalize_eff_pct(_row_get(proxy_row, "damage_eff"))

    speed_ratio: float | None = None
    if is_attack:
        dm_atk_spd = dm_gem.get("attack_speed_mult_pct")
        if dm_atk_spd is not None and float(dm_atk_spd) > 0:
            speed_ratio = float(dm_atk_spd) / proxy_atk_spd_pct
            speed_src = f"datamined attack speed {float(dm_atk_spd):g}% vs proxy {proxy_atk_spd_pct:g}%"
    else:
        dm_cast_ms = dm_gem.get("cast_time_ms")
        if dm_cast_ms and float(dm_cast_ms) > 0 and proxy_cast_time > 0:
            speed_ratio = proxy_cast_time / (float(dm_cast_ms) / 1000.0)
            speed_src = f"datamined cast time {float(dm_cast_ms) / 1000.0:g}s vs proxy {proxy_cast_time:g}s"
    if speed_ratio is not None:
        pct = round((speed_ratio - 1.0) * 100.0, 1)
        deltas["speed_more_pct"] = pct
        if abs(pct) >= 0.5:
            mod_word = "Attack Speed" if is_attack else "Cast Speed"
            mods.append(f"{abs(pct):g}% {'more' if pct >= 0 else 'less'} {mod_word}")
            rationale.append(f"Speed calibrated: {speed_src}.")

    dm_crit = dm_gem.get("crit_chance_pct")
    if dm_crit is not None and float(dm_crit) > 0 and proxy_crit > 0:
        crit_diff = round(float(dm_crit) - proxy_crit, 2)
        deltas["crit_chance_flat_pct"] = crit_diff
        if abs(crit_diff) >= 0.1:
            mods.append(f"{'+' if crit_diff >= 0 else ''}{crit_diff:g}% to Critical Hit Chance")
            rationale.append(f"Base crit calibrated: datamined {dm_crit}% vs proxy {proxy_crit}%.")

    dm_dmg_pct = dm_gem.get("damage_effectiveness_pct")
    if dm_dmg_pct is not None and float(dm_dmg_pct) > 0 and proxy_dmg_eff > 0:
        more_pct = round(((float(dm_dmg_pct) / proxy_dmg_eff) - 1.0) * 100.0, 1)
        deltas["damage_more_pct"] = more_pct
        if abs(more_pct) >= 0.5:
            mods.append(f"{abs(more_pct):g}% {'more' if more_pct >= 0 else 'less'} Damage")
            rationale.append(f"Damage effectiveness calibrated: {dm_dmg_pct}% vs proxy {proxy_dmg_eff}%.")

    return {"mods": mods, "rationale": rationale, "deltas": deltas}


def _calibration_distance(dm_gem: dict[str, Any], proxy_row: Any) -> float:
    return sum(abs(v) for v in compute_proxy_calibration(dm_gem, proxy_row)["deltas"].values())


def _select_proxy_row(conn: sqlite3.Connection, proxy_name: str, dm_gem: dict[str, Any]) -> Any:
    """Pick the indexed variant of ``proxy_name`` (e.g. single vs dual-wield Dagger Stab) closest to the datamined numbers."""
    rows = conn.execute(
        "SELECT * FROM gems WHERE lower(name) = lower(?) ORDER BY id", (proxy_name,)
    ).fetchall()
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    return min(rows, key=lambda r: _calibration_distance(dm_gem, r))


def build_proxy_skill_override(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    datamined_skill_name: str,
    proxy_skill_name: str | None = None,
    gem_level: int = 20,
    apply_to_build: bool = False,
    datamine_dir: Path | None = None,
) -> dict[str, Any]:
    """Calibrate an explicit PoB2 proxy skill + `set_custom_mods` delta for a newly datamined skill."""
    snap = _load_snapshot(datamine_dir)
    q_low = (datamined_skill_name or "").strip().lower()
    gems = snap.get("gems") or []
    dm_gem = next((g for g in gems if str(g.get("name") or "").lower() == q_low), None)
    if dm_gem is None:
        dm_gem = next((g for g in gems if q_low in str(g.get("name") or "").lower()), None)
    if dm_gem is None:
        raise ValueError(f"Datamined skill '{datamined_skill_name}' not found in latest_snapshot.json.")

    chosen_proxy = proxy_skill_name or _pick_proxy_gem(conn, dm_gem)
    proxy_row = _select_proxy_row(conn, chosen_proxy, dm_gem)
    if proxy_row is None:
        raise ValueError(f"Proxy skill '{chosen_proxy}' not found in data/poe2.db.")

    calib = compute_proxy_calibration(dm_gem, proxy_row)
    calibration_mods: list[str] = calib["mods"]
    rationale: list[str] = calib["rationale"]
    if not calibration_mods:
        # Exact match: no custom mods at all (a placeholder line would just be noise or fail to parse).
        rationale.append("Numeric base delta matched proxy within tolerance; review unmodeled stat lines below.")

    unmodeled_stats = [
        f"{st.get('stat_id')}: {st.get('description')} (val={st.get('value')})"
        for st in (dm_gem.get("stats") or [])
    ]

    before_stats = client.call("get_stats", build_id=build_id)["stats"]
    applied_report: dict[str, Any] | None = None
    after_stats: dict[str, Any] = before_stats
    group_title = f"poe2-tc: Datamine Proxy ({dm_gem['name']})"

    if apply_to_build:
        main_grp_idx = int((before_stats.get("offense") or {}).get("main_socket_group") or 1)
        existing_grp = next(
            (g for g in (before_stats.get("skills") or []) if int(g.get("index") or 0) == main_grp_idx),
            None,
        )
        # Pin the exact indexed variant (e.g. dual-wield vs single Dagger Stab) the calibration was computed for.
        proxy_gem: dict[str, Any] = {"name": _row_get(proxy_row, "name") or chosen_proxy, "level": gem_level}
        if _row_get(proxy_row, "id"):
            proxy_gem["gem_id"] = _row_get(proxy_row, "id")
        if _row_get(proxy_row, "variant_id"):
            proxy_gem["variant_id"] = _row_get(proxy_row, "variant_id")
        new_gems: list[dict[str, Any]] = [proxy_gem]
        if existing_grp:
            for eg in existing_grp.get("gems") or []:
                if eg.get("support") and eg.get("name"):
                    new_gems.append(
                        {
                            "name": eg["name"],
                            "level": int(eg.get("level") or 1),
                            "quality": int(eg.get("quality") or 0),
                            "enabled": eg.get("enabled", True),
                        }
                    )
        client.call(
            "set_skill_group",
            build_id=build_id,
            group_index=main_grp_idx,
            label=f"{dm_gem['name']} [Proxy: {chosen_proxy}]",
            slot=existing_grp.get("slot") if existing_grp else None,
            gems=new_gems,
            set_as_main=True,
            include_in_full_dps=existing_grp.get("include_in_full_dps", True) if existing_grp else True,
        )
        if calibration_mods:
            mod_res = client.call(
                "set_custom_mods",
                build_id=build_id,
                mods=calibration_mods,
                group_title=group_title,
                mode="replace",
                enabled=True,
            )
        else:
            # Exact match: drop any stale calibration group left by an earlier proxy application.
            mod_res = client.call("set_custom_mods", build_id=build_id, group_title=group_title, mode="clear")
        applied_report = {
            "group_title": group_title,
            "parsed_lines": mod_res.get("parsed_lines") or [],
            "unparsed_lines": mod_res.get("unparsed_lines") or [],
        }
        after_stats = mod_res["stats"]

    return {
        "build_id": build_id,
        "provenance": "datamined_proxy_unverified",
        "datamined_skill": {
            "name": dm_gem["name"],
            "gem_type": dm_gem.get("gem_type"),
            "weapon_requirements": dm_gem.get("weapon_requirements"),
            "tags": dm_gem.get("tags"),
            "crit_chance_pct": dm_gem.get("crit_chance_pct"),
            "attack_speed_mult_pct": dm_gem.get("attack_speed_mult_pct"),
            "cooldown_ms": dm_gem.get("cooldown_ms"),
            "description": dm_gem.get("description"),
        },
        "proxy_skill_used": chosen_proxy,
        "proxy_variant_id": _row_get(proxy_row, "variant_id"),
        "calibration_mods": calibration_mods,
        "calibration_deltas": calib["deltas"],
        "calibration_rationale": rationale,
        "unmodeled_datamined_stats": unmodeled_stats,
        "applied_to_build": apply_to_build,
        "applied_report": applied_report,
        "offense_comparison": {
            "before_proxy_combined_dps": round(float((before_stats.get("offense") or {}).get("combined_dps") or 0.0), 2),
            "after_proxy_combined_dps": round(float((after_stats.get("offense") or {}).get("combined_dps") or 0.0), 2),
            "after_proxy_poison_dps": round(float((after_stats.get("offense") or {}).get("poison_dps") or 0.0), 2),
        },
        "note": "Proxy DPS uses real PoB2 weapon/tree/crit/speed math calibrated via Config custom mods and is explicitly tagged datamined_proxy_unverified until in-game verification or poe2-tc sync.",
    }
