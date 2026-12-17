"""PoB2 build code & XML encoder/decoder (zlib + URL-safe base64 + pobb.in support)."""

from __future__ import annotations

import base64
import re
import urllib.request
import xml.etree.ElementTree as ET
import zlib


_POBBIN_RE = re.compile(r"https?://(?:www\.)?pobb\.in/([A-Za-z0-9_-]+)")


def fetch_pobb_in_code(url: str, timeout: float = 15.0) -> str:
    """Fetch a raw PoB export code from a pobb.in URL."""
    m = _POBBIN_RE.search(url.strip())
    if not m:
        raise ValueError(f"Unrecognised pobb.in URL: {url}")
    paste_id = m.group(1)
    raw_url = f"https://pobb.in/{paste_id}/raw"
    req = urllib.request.Request(
        raw_url,
        headers={"User-Agent": "poe2-theorycraft-mcp/0.1 (+https://github.com)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace").strip()


def decode_pob_code(code_or_xml: str, *, allow_remote: bool = True) -> str:
    """Decode a PoB2 share code, pobb.in URL, or raw XML string into build XML."""
    text = (code_or_xml or "").strip()
    if not text:
        raise ValueError("Empty PoB2 build code or XML.")

    if text.startswith("<") or "<PathOfBuilding" in text[:256]:
        return text

    if _POBBIN_RE.search(text):
        if not allow_remote:
            raise ValueError("Offline validation requires an exported PoB code or XML.")
        text = fetch_pobb_in_code(text)
        if text.startswith("<") or "<PathOfBuilding" in text[:256]:
            return text

    cleaned = re.sub(r"\s+", "", text)
    b64_standard = cleaned.replace("-", "+").replace("_", "/")
    pad = (-len(b64_standard)) % 4
    if pad:
        b64_standard += "=" * pad

    try:
        compressed = base64.b64decode(b64_standard)
    except Exception as exc:
        raise ValueError(f"Invalid base64 in PoB2 build code: {exc}") from exc

    for wbits in (zlib.MAX_WBITS, 16 + zlib.MAX_WBITS, -zlib.MAX_WBITS):
        try:
            stream = zlib.decompressobj(wbits)
            raw_xml = stream.decompress(compressed, 10 * 1024 * 1024 + 1)
            if len(raw_xml) > 10 * 1024 * 1024:
                raise ValueError("PoB build exceeds the 10 MiB limit.")
            if not stream.eof:
                continue
            return raw_xml.decode("utf-8", errors="replace")
        except zlib.error:
            continue

    raise ValueError("Failed to zlib-decompress PoB2 build code.")


_OWNER_ATTRIBUTES = ("lastAccountHash", "lastCharacterHash")
_OWNER_ATTRIBUTE_RE = re.compile(rf"""\s+(?:{'|'.join(_OWNER_ATTRIBUTES)})\s*=\s*(?:"[^"]*"|'[^']*')""")
_IMPORT_TAG_RE = re.compile(r"""<Import\b(?:[^>"']|"[^"]*"|'[^']*')*>""")
_NOTES_RE = re.compile(r"(<Notes\b[^>]*>)[^<]*(</Notes\s*>)")
_ITEM_ID_RE = re.compile(r"(?m)^[ \t]*Unique ID:.*(?:\r?\n|$)")


def strip_identifiers(xml_text: str) -> str:
    """Remove what links a build to its owner: account and character hashes, the game's item ids, and their private notes."""
    # Edit the text first, because PoB2 reads its own spacing back and rewriting the XML could change it.
    xml_text = _IMPORT_TAG_RE.sub(lambda m: _OWNER_ATTRIBUTE_RE.sub("", m.group()), xml_text)
    xml_text = _ITEM_ID_RE.sub("", xml_text)
    xml_text = _NOTES_RE.sub(lambda m: m.group() if not m.group()[len(m.group(1)) : -len(m.group(2))].strip() else m.group(1) + m.group(2), xml_text)
    if re.search(r"<!(?:DOCTYPE|ENTITY)", xml_text, re.I):
        return xml_text  # never parsed: preflight rejects it
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return xml_text  # preflight reports it
    # XML has more than one way to write the same thing, so check the parsed build as well.
    found = False
    for element in root.iter():
        if element.tag == "Notes" and ("".join(element.itertext()).strip() or element.attrib):
            element.clear()
            found = True
        for name in _OWNER_ATTRIBUTES:
            found |= element.attrib.pop(name, None) is not None
        for part in ("text", "tail"):
            text = getattr(element, part)
            if text and _ITEM_ID_RE.search(text):
                setattr(element, part, _ITEM_ID_RE.sub("", text))
                found = True
    return ET.tostring(root, encoding="unicode") if found else xml_text


_ITEM_BLOCK_RE = re.compile(r"""[ \t]*<Item\s[^>]*?\bid\s*=\s*["'](\d+)["'][^>]*>.*?</Item>\n?""", re.S)


def drop_unequipped_items(xml_text: str) -> str:
    """Remove items that no slot or jewel socket uses. PoB2 keeps every item version a build has ever tried."""
    used = set(re.findall(r"""\bitemId\s*=\s*["'](\d+)["']""", xml_text))
    if not used:
        return xml_text
    return _ITEM_BLOCK_RE.sub(lambda m: m.group() if m.group(1) in used else "", xml_text)


def check_build_xml(xml_text: str) -> ET.Element:
    """The <Build> of a Path of Building document. Raises ValueError for anything PoB2 could not open as a character."""
    root = ET.fromstring(xml_text)
    if root.tag != "PathOfBuilding2":  # PoB2 refuses the first game's builds too
        raise ValueError(f"it holds <{root.tag}>, not a Path of Building 2 build")
    build = root.find("Build")
    if build is None or not build.get("className"):
        raise ValueError("it holds no character")
    return build


def strip_code_identifiers(code: str) -> str:
    """Clean an import code or XML text for sharing: no owner identifiers, no unequipped items.

    Links and unreadable text come back unchanged.
    """
    text = (code or "").strip()
    is_xml = text.startswith("<") or "<PathOfBuilding" in text[:256]
    if not text or (not is_xml and ("://" in text[:200] or "pobb.in/" in text[:200])):
        return code
    try:
        xml = decode_pob_code(code, allow_remote=False)
    except ValueError:
        return code  # preflight reports it
    clean = strip_identifiers(drop_unequipped_items(xml))
    return code if clean == xml else encode_pob_code(clean)


def encode_pob_code(xml_text: str) -> str:
    """Encode PoB2 build XML into a standard shareable PoB2 import code."""
    if not xml_text or not xml_text.strip():
        raise ValueError("Cannot encode empty XML.")
    compressed = zlib.compress(xml_text.encode("utf-8"), level=9)
    return base64.urlsafe_b64encode(compressed).decode("ascii")
