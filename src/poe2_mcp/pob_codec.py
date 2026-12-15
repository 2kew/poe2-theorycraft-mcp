"""PoB2 build code & XML encoder/decoder (zlib + URL-safe base64 + pobb.in support)."""

from __future__ import annotations

import base64
import re
import urllib.request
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


def decode_pob_code(code_or_xml: str) -> str:
    """Decode a PoB2 share code, pobb.in URL, or raw XML string into build XML."""
    text = (code_or_xml or "").strip()
    if not text:
        raise ValueError("Empty PoB2 build code or XML.")

    if text.startswith("<") or "<PathOfBuilding" in text[:256]:
        return text

    if _POBBIN_RE.search(text):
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
            raw_xml = zlib.decompress(compressed, wbits)
            return raw_xml.decode("utf-8", errors="replace")
        except zlib.error:
            continue

    raise ValueError("Failed to zlib-decompress PoB2 build code.")


def encode_pob_code(xml_text: str) -> str:
    """Encode PoB2 build XML into a standard shareable PoB2 import code."""
    if not xml_text or not xml_text.strip():
        raise ValueError("Cannot encode empty XML.")
    compressed = zlib.compress(xml_text.encode("utf-8"), level=9)
    return base64.urlsafe_b64encode(compressed).decode("ascii")
