"""Stage a public gameplay build candidate: a sanitized PoB2 build plus metadata for a manual check.

    python -m poe2_mcp.gameplay_sources <new_directory> <build_url> --source <public_video_url>

Only pob.codes (https://pob.codes/b/ID, read through https://api.pob.codes/ID/raw as in the vendored
Modules/BuildSiteTools.lua) and pobb.in (https://pobb.in/ID, read through https://pobb.in/ID/raw) are
downloaded. Gameplay links (YouTube, Twitch, Reddit) are recorded as canonical metadata and never fetched.
Every candidate is development-only: nothing here observes or claims a game result.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any, Callable

from .pob_codec import check_build_xml, decode_pob_code, strip_identifiers
from .privacy import kinds_in
from .quest_rewards import without_rewards

SCHEMA = "poe2_mcp.gameplay_source_candidate/1"
MAX_URL = 2048
MAX_RAW = 2 * 1024 * 1024
MAX_XML = 10 * 1024 * 1024
MAX_SOURCES = 5
TIMEOUT = 15.0
_ID = r"[A-Za-z0-9_-]{1,64}"
_HIDDEN = "(hidden: looked like personal data)"

Fetch = Callable[[str], bytes]


class SourceError(ValueError):
    """A rejected input. The message never repeats the input itself."""


def _parse_https(url: str, what: str) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise SourceError(f"{what}: missing or longer than {MAX_URL} characters")
    if any(ord(c) < 33 or ord(c) > 126 for c in url):
        raise SourceError(f"{what}: contains spaces, control or non-ASCII characters")
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SourceError(f"{what}: not a valid URL") from exc
    if parts.scheme.lower() != "https":
        raise SourceError(f"{what}: only https links are accepted")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise SourceError(f"{what}: links with credentials are refused")
    if port is not None:
        raise SourceError(f"{what}: links with an explicit port are refused")
    return parts


def parse_build_url(url: str) -> dict[str, str]:
    """Canonical build link and the only URL that will be downloaded for it."""
    parts = _parse_https(url, "build URL")
    if parts.query or parts.fragment:
        raise SourceError("build URL: query strings and fragments are refused")
    host, path = parts.hostname or "", parts.path
    if host == "pob.codes" and (m := re.fullmatch(rf"/b/({_ID})/?", path)):
        bid = m.group(1)
        return {"site": "pob.codes", "id": bid, "url": f"https://pob.codes/b/{bid}",
                "download_url": f"https://api.pob.codes/{bid}/raw"}
    if host == "pobb.in" and (m := re.fullmatch(rf"/({_ID})/?", path)):
        bid = m.group(1)
        return {"site": "pobb.in", "id": bid, "url": f"https://pobb.in/{bid}",
                "download_url": f"https://pobb.in/{bid}/raw"}
    raise SourceError("build URL: only https://pob.codes/b/<id> and https://pobb.in/<id> are supported")


def parse_source_url(url: str) -> dict[str, Any]:
    """Canonical metadata for a public gameplay link. Query strings, timestamps and tracking are dropped."""
    parts = _parse_https(url, "source URL")
    host = (parts.hostname or "").lower()
    path = parts.path
    query = urllib.parse.parse_qs(parts.query)

    def out(kind: str, sid: str, canonical: str) -> dict[str, Any]:
        return {"kind": kind, "id": sid, "url": canonical, "fetched": False,
                "content_verified": False, "note": "Recorded as metadata only; the video or post was not fetched or watched."}

    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if path == "/watch" and (ids := query.get("v")) and re.fullmatch(r"[A-Za-z0-9_-]{11}", ids[0]):
            return out("youtube_video", ids[0], f"https://www.youtube.com/watch?v={ids[0]}")
        if m := re.fullmatch(r"/(?:shorts|live)/([A-Za-z0-9_-]{11})/?", path):
            return out("youtube_video", m.group(1), f"https://www.youtube.com/watch?v={m.group(1)}")
        if m := re.fullmatch(r"/clip/([A-Za-z0-9_-]{10,64})/?", path):
            return out("youtube_clip", m.group(1), f"https://www.youtube.com/clip/{m.group(1)}")
    if host == "youtu.be" and (m := re.fullmatch(r"/([A-Za-z0-9_-]{11})/?", path)):
        return out("youtube_video", m.group(1), f"https://www.youtube.com/watch?v={m.group(1)}")
    if host in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        if m := re.fullmatch(r"/videos/(\d{1,20})/?", path):
            return out("twitch_vod", m.group(1), f"https://www.twitch.tv/videos/{m.group(1)}")
        if m := re.fullmatch(r"/[A-Za-z0-9_]{1,25}/clip/([A-Za-z0-9_-]{1,100})/?", path):
            return out("twitch_clip", m.group(1), f"https://clips.twitch.tv/{m.group(1)}")
    if host == "clips.twitch.tv" and (m := re.fullmatch(r"/([A-Za-z0-9_-]{1,100})/?", path)):
        return out("twitch_clip", m.group(1), f"https://clips.twitch.tv/{m.group(1)}")
    if host in ("reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com"):
        if m := re.fullmatch(r"/r/([A-Za-z0-9_]{2,21})/comments/([a-z0-9]{3,12})(?:/[A-Za-z0-9_-]{0,300})?/?", path):
            return out("reddit_post", m.group(2), f"https://www.reddit.com/r/{m.group(1)}/comments/{m.group(2)}/")
    if host == "redd.it" and (m := re.fullmatch(r"/([a-z0-9]{3,12})/?", path)):
        return out("reddit_post", m.group(1), f"https://www.reddit.com/comments/{m.group(1)}/")
    raise SourceError("source URL: only public YouTube videos/clips, Twitch VODs/clips and Reddit posts are supported")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise SourceError("build download: the site answered with a redirect, which is refused")


def fetch_url(url: str) -> bytes:
    """GET one allow-listed build URL: no redirects, no cookies, no proxies, bounded size."""
    if not re.fullmatch(rf"https://(?:api\.pob\.codes|pobb\.in)/{_ID}/raw", url):
        raise SourceError("build download: host is not allow-listed")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(url, headers={"User-Agent": "poe2-theorycraft-mcp/0.1", "Accept": "text/plain"})
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            if resp.status != 200 or resp.geturl() != url:
                raise SourceError(f"build download: unexpected HTTP status {resp.status}")
            body = resp.read(MAX_RAW + 1)
    except urllib.error.HTTPError as exc:
        raise SourceError(f"build download: HTTP {exc.code}") from None
    except (OSError, http.client.HTTPException):
        raise SourceError("build download: network error") from None
    if len(body) > MAX_RAW:
        raise SourceError("build download: response is larger than 2 MiB")
    return body


def sanitize_build(raw: bytes) -> tuple[str, ET.Element]:
    """Decode a downloaded build, refuse DTDs and non-PoB2 documents, and strip owner identifiers and Notes."""
    if len(raw) > MAX_RAW:
        raise SourceError("build: input is larger than 2 MiB")
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise SourceError("build: the site returned nothing")
    try:
        xml = decode_pob_code(text, allow_remote=False)
    except ValueError:
        raise SourceError("build: not a readable PoB2 build code") from None
    if len(xml.encode("utf-8")) > MAX_XML:
        raise SourceError("build: decoded XML is larger than 10 MiB")
    if re.search(r"<!(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST)", xml, re.I):
        raise SourceError("build: XML with a DTD or entity declaration is refused")
    # pob_codec's item-id pattern also eats a closing tag on the same line; remove ids without crossing '<' first.
    xml = re.sub(r"(?m)^[ \t]*Unique ID:[^<\r\n]*(?:\r?\n)?", "", xml)
    clean = strip_identifiers(xml)
    try:
        root = ET.fromstring(clean)
        check_build_xml(clean)
    except ET.ParseError:
        raise SourceError("build: XML does not parse") from None
    except ValueError as exc:
        raise SourceError(f"build: {exc}") from None
    for notes in root.iter("Notes"):  # strip_identifiers keeps whitespace-only Notes; drop them all
        notes.clear()
    for element in root.iter():
        for name in ("lastAccountHash", "lastCharacterHash", "note"):
            element.attrib.pop(name, None)
    clean = ET.tostring(root, encoding="unicode")
    found = [k for k in kinds_in(clean) if k != "an account or character hash"]
    if found or re.search(r"last(?:Account|Character)Hash", clean):
        raise SourceError("build: still holds personal data after cleaning (" + ", ".join(found or ["owner hash"]) + ")")
    return clean, root


def _safe(text: str | None) -> str | None:
    if text is None:
        return None
    text = text.strip()[:200]
    return _HIDDEN if kinds_in(text) else text


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _link_ids(title: str | None) -> list[str]:
    groups = re.findall(r"\{([A-Za-z0-9,]+)\}", title or "")
    return list(dict.fromkeys(x for group in groups for x in group.split(",") if x))


def _item_name(item: ET.Element) -> str:
    lines = [ln.strip() for ln in (item.text or "").splitlines() if ln.strip()]
    if lines and lines[0].lower().startswith("rarity:"):
        lines = lines[1:]
    return _safe(lines[0] if lines else "(unnamed item)") or "(unnamed item)"


def _gems(group: ET.Element) -> list[dict[str, Any]]:
    return [{"name": _safe(g.get("nameSpec") or g.get("skillId") or "(unknown)"),
             "support": g.get("gemId", "").split("/")[-1].startswith("SupportGem")
                        or g.get("skillId", "").startswith("Support"),
             "enabled": g.get("enabled", "true") != "false"} for g in group.findall("Gem")]


def describe_build(root: ET.Element) -> dict[str, Any]:
    """Metadata a person needs to check the candidate by hand. Everything comes from the XML; nothing is inferred."""
    build = root.find("Build")
    if build is None:
        raise SourceError("Missing build in the character export.")
    manual: list[str] = []

    tree = root.find("Tree")
    specs = tree.findall("Spec") if tree is not None else []
    active_spec = _int(tree.get("activeSpec")) if tree is not None else None
    spec_info = [{"index": i, "title": _safe(s.get("title")) or "Default", "tree_version": s.get("treeVersion"),
                  "node_count": len(without_rewards(int(n) for n in re.findall(r"\d+", s.get("nodes") or ""))),
                  "link_ids": _link_ids(s.get("title"))} for i, s in enumerate(specs, 1)]

    skills = root.find("Skills")
    skill_sets = skills.findall("SkillSet") if skills is not None else []
    if skills is not None and not skill_sets:
        skill_sets = [skills]  # older single-set layout keeps <Skill> directly under <Skills>
    active_skill_set = _int(skills.get("activeSkillSet")) if skills is not None else None
    skill_info = []
    for i, s in enumerate(skill_sets, 1):
        groups = [{"index": j, "label": _safe(g.get("label")), "slot": g.get("slot"),
                   "active_skill": _int(g.get("mainActiveSkill", "1")),
                   "enabled": g.get("enabled", "true") != "false", "gems": _gems(g)}
                  for j, g in enumerate(s.findall("Skill"), 1)]
        skill_info.append({"index": i, "id": _int(s.get("id", str(i))), "title": _safe(s.get("title")) or "Default",
                           "link_ids": _link_ids(s.get("title")), "groups": groups})

    items = root.find("Items")
    names = {it.get("id"): _item_name(it) for it in (items.findall("Item") if items is not None else [])}
    item_sets = items.findall("ItemSet") if items is not None else []
    active_item_set = _int(items.get("activeItemSet")) if items is not None else None
    gear_info = [{"index": i, "id": _int(s.get("id", str(i))), "title": _safe(s.get("title")) or "Default",
                  "link_ids": _link_ids(s.get("title")),
                  "slots": {sl.get("name"): names.get(sl.get("itemId"), "(missing item)")
                            for sl in s.findall("Slot") if sl.get("itemId") not in (None, "0")}}
                 for i, s in enumerate(item_sets, 1)]

    config = root.find("Config")
    config_sets = config.findall("ConfigSet") if config is not None else []
    active_config_set = _int(config.get("activeConfigSet")) if config is not None else None
    config_info = [{"index": i, "id": _int(s.get("id", str(i))), "title": _safe(s.get("title")) or "Default",
                    "link_ids": _link_ids(s.get("title"))} for i, s in enumerate(config_sets, 1)]

    # Loadouts, as PoB2 links them: the same {id} in tree, item, skill and config set titles.
    link_ids = sorted({x for group in (spec_info, gear_info, skill_info, config_info) for s in group for x in s["link_ids"]})
    linked = [{"link_id": lid,
               "tree_spec": [s["index"] for s in spec_info if lid in s["link_ids"]],
               "item_set": [s["id"] for s in gear_info if lid in s["link_ids"]],
               "skill_set": [s["id"] for s in skill_info if lid in s["link_ids"]],
               "config_set": [s["id"] for s in config_info if lid in s["link_ids"]]} for lid in link_ids]
    reasons = []
    for lo in linked:
        if any(len(lo[k]) > 1 for k in ("tree_spec", "item_set", "skill_set", "config_set")):
            reasons.append(f"loadout {{{lo['link_id']}}} links more than one set of one kind")
        if not lo["tree_spec"]:
            reasons.append(f"loadout {{{lo['link_id']}}} has no tree spec")
    if not linked and any(len(x) > 1 for x in (spec_info, gear_info, skill_info, config_info)):
        reasons.append("several tree, item, skill or config sets exist without loadout links; which ones the gameplay used is unknown")
    if linked:
        active = [(spec_info, active_spec, "index", "tree_spec"), (gear_info, active_item_set, "id", "item_set"),
                  (skill_info, active_skill_set, "id", "skill_set"), (config_info, active_config_set, "id", "config_set")]
        matched = [lo["link_id"] for lo in linked
                   if all(not group or sel is None or sel in lo[key] for group, sel, _k, key in active)]
        if not matched:
            reasons.append("the active selections do not form one linked loadout")
    for group, sel, key, label in ((spec_info, active_spec, "index", "tree spec"), (gear_info, active_item_set, "id", "item set"),
                                   (skill_info, active_skill_set, "id", "skill set"), (config_info, active_config_set, "id", "config set")):
        if group and sel is not None and sel not in [s[key] for s in group]:
            reasons.append(f"the active {label} points at a set that does not exist")

    # XML lists gems, but PoB2 indexes active effects, including granted and multi-effect skills.
    main: dict[str, Any] = {"name": None, "reliable": False}
    active_set = next((s for s in skill_info if s["id"] == active_skill_set), skill_info[0] if len(skill_info) == 1 else None)
    msg = _int(build.get("mainSkillIndex"))
    if msg is None:
        msg = _int(build.get("mainSocketGroup", "1"))
    if active_set is None:
        main["reason"] = "no unambiguous active skill set"
    elif msg is None or not 1 <= msg <= len(active_set["groups"]):
        main["reason"] = "selected socket group is missing or out of range"
    else:
        group = active_set["groups"][msg - 1]
        enabled = [g for g in group["gems"] if g["enabled"] and not g["support"]]
        index = group["active_skill"]
        if (group["enabled"] and index and 1 <= index <= len(enabled)
                and enabled[index - 1]["name"] not in (None, "(unknown)", _HIDDEN)):
            main = {"name": enabled[index - 1]["name"], "reliable": False, "socket_group": msg, "skill_set": active_set["id"],
                    "reason": "XML hint only. Verify the resolved active effect in PoB2."}
        else:
            main["reason"] = "main socket group is disabled or the selected active skill cannot be identified"
    if not main["reliable"]:
        manual.append("verify the selected main skill in PoB2")

    if reasons:
        manual.append("confirm which loadout the gameplay used")
    manual += ["confirm the gameplay shows this build and version", "confirm gear, tree and skills match the footage"]
    versions = sorted({s["tree_version"] for s in spec_info if s["tree_version"]})
    return {
        "character": {"class": _safe(build.get("className")), "ascendancy": _safe(build.get("ascendClassName")),
                      "level": _int(build.get("level"))},
        "target_version": build.get("targetVersion"),
        "tree": {"versions": versions, "active_spec": active_spec, "specs": spec_info},
        "skills": {"active_skill_set": active_skill_set, "sets": skill_info},
        "gear": {"active_item_set": active_item_set, "sets": gear_info},
        "config": {"active_config_set": active_config_set, "sets": config_info},
        "loadouts": {"linked": linked, "ambiguous": bool(reasons), "reasons": reasons},
        "main_skill": main,
        "manual_check": manual,
    }


def stage(directory: str, build_url: str, sources: list[str], fetch: Fetch | None = None) -> dict[str, Any]:
    """Download, sanitize and write build.xml and candidate.json into a directory that must not exist yet."""
    if not sources:
        raise SourceError("at least one --source is required")
    if len(sources) > MAX_SOURCES:
        raise SourceError(f"at most {MAX_SOURCES} sources are accepted")
    build_src = parse_build_url(build_url)
    gameplay = [parse_source_url(s) for s in sources]
    target = os.path.abspath(directory)
    if os.path.lexists(target):
        raise SourceError("output directory already exists; a fresh directory is required")
    if not os.path.isdir(os.path.dirname(target)):
        raise SourceError("output directory's parent folder does not exist")
    clean, root = sanitize_build((fetch or fetch_url)(build_src["download_url"]))
    data = clean.encode("utf-8")
    meta = describe_build(root)
    missing = ["gameplay_video_content", "observed_game_results", "patch_of_recording", "recording_date",
               "creator_attribution", "build_to_footage_match"]
    if not meta["main_skill"]["reliable"]:
        missing.append("main_skill")
    for key, value in (("class", meta["character"]["class"]), ("ascendancy", meta["character"]["ascendancy"]),
                       ("level", meta["character"]["level"]), ("target_version", meta["target_version"])):
        if value is None:
            missing.append(key)
    candidate = {
        "schema": SCHEMA,
        "status": "development_only",
        "build_source": build_src,
        "gameplay_sources": gameplay,
        "build_xml": {"file": "build.xml", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                      "sanitized": ["lastAccountHash", "lastCharacterHash", "item Unique IDs", "Notes", "note attributes"]},
        **meta,
        "missing_metadata": missing,
        "claims": {"game_results": None, "matches_gameplay": None,
                   "note": "No game result was observed or invented, and no claim is made that this build matches the linked gameplay."},
    }
    os.mkdir(target)  # fails if something appeared meanwhile; never overwrites
    with open(os.path.join(target, "build.xml"), "xb") as fh:
        fh.write(data)
    with open(os.path.join(target, "candidate.json"), "x", encoding="utf-8") as fh:
        json.dump(candidate, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return candidate


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m poe2_mcp.gameplay_sources",
                                     description="Stage a development-only gameplay build candidate.")
    parser.add_argument("directory", help="new output directory (must not exist)")
    parser.add_argument("build_url", help="https://pob.codes/b/<id> or https://pobb.in/<id>")
    parser.add_argument("--source", action="append", default=[], required=True,
                        help="public YouTube/Twitch/Reddit link (metadata only, never fetched); repeatable")
    args = parser.parse_args(argv)
    try:
        cand = stage(args.directory, args.build_url, args.source)
    except SourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"directory": os.path.abspath(args.directory), "sha256": cand["build_xml"]["sha256"],
                      "character": cand["character"], "main_skill": cand["main_skill"]["name"],
                      "main_skill_verified": cand["main_skill"]["reliable"],
                      "loadouts_ambiguous": cand["loadouts"]["ambiguous"], "status": cand["status"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
