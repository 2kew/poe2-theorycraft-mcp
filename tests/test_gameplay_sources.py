import json

import pytest

from poe2_mcp import gameplay_sources as gs
from poe2_mcp.pob_codec import encode_pob_code

XML = """<?xml version="1.0" encoding="UTF-8"?>
<PathOfBuilding2>
  <Build level="92" className="Monk" ascendClassName="Invoker" targetVersion="0_3" mainSocketGroup="1">
    <PlayerStat stat="Life" value="1"/>
  </Build>
  <Import lastAccountHash="acc123" lastCharacterHash="char456" exportParty="false"/>
  <Tree activeSpec="1">
    <Spec title="Map {1}" treeVersion="0_3" nodes="1,2,3"/>
    <Spec title="Boss {2}" treeVersion="0_2" nodes="1,2"/>
  </Tree>
  <Skills activeSkillSet="1">
    <SkillSet id="1" title="Map {1}">
      <Skill enabled="true" slot="Weapon 1" label="Main">
        <Gem nameSpec="Ice Strike" enabled="true"/>
        <Gem nameSpec="Martial Tempo" enabled="true"/>
      </Skill>
    </SkillSet>
    <SkillSet id="2" title="Boss {2}">
      <Skill enabled="true"><Gem nameSpec="Tempest Flurry" enabled="true"/></Skill>
    </SkillSet>
  </Skills>
  <Items activeItemSet="1">
    <Item id="1">Rarity: RARE
Doom Grip
Quarterstaff
Unique ID: deadbeef</Item>
    <ItemSet id="1" title="Map {1}"><Slot name="Weapon 1" itemId="1"/></ItemSet>
    <ItemSet id="2" title="Boss {2}"><Slot name="Weapon 1" itemId="1"/></ItemSet>
  </Items>
  <Config activeConfigSet="1"><ConfigSet id="1" title="Map {1}"/><ConfigSet id="2" title="Boss {2}"/></Config>
  <Notes>my secret notes, mail me at someone@example.com</Notes>
</PathOfBuilding2>
"""


def fetcher(body, seen=None):
    def fetch(url):
        if seen is not None:
            seen.append(url)
        return body
    return fetch


@pytest.mark.parametrize("url,download", [
    ("https://pob.codes/b/AbC_12-x", "https://api.pob.codes/AbC_12-x/raw"),
    ("https://pob.codes/b/AbC/", "https://api.pob.codes/AbC/raw"),
    ("https://pobb.in/xYz9", "https://pobb.in/xYz9/raw"),
])
def test_build_urls_accepted(url, download):
    assert gs.parse_build_url(url)["download_url"] == download


@pytest.mark.parametrize("url", [
    "http://pob.codes/b/abc", "https://evil.com/b/abc", "https://pob.codes.evil.com/b/abc",
    "https://user:pw@pob.codes/b/abc", "https://pob.codes:8443/b/abc", "https://pob.codes/b/abc?x=1",
    "https://pob.codes/b/abc#f", "https://pobb.in/a/b", "https://pobb.in/../etc", "https://pobb.in/" + "a" * 65,
    "https://pobb.in/abc def", "https://pobb.in/" + "a" * 3000, "", "https://maxroll.gg/poe2/pob/abc",
])
def test_build_urls_rejected_without_echo(url):
    with pytest.raises(gs.SourceError) as err:
        gs.parse_build_url(url)
    if len(url) > 12:
        assert url not in str(err.value)


@pytest.mark.parametrize("url,kind,canonical", [
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42&si=track", "youtube_video", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ("https://youtu.be/dQw4w9WgXcQ?si=abc", "youtube_video", "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ("https://www.youtube.com/clip/UgkxABCDEFGHIJ", "youtube_clip", "https://www.youtube.com/clip/UgkxABCDEFGHIJ"),
    ("https://www.twitch.tv/videos/123456789?t=1h", "twitch_vod", "https://www.twitch.tv/videos/123456789"),
    ("https://www.twitch.tv/somechannel/clip/Funny-Clip_1", "twitch_clip", "https://clips.twitch.tv/Funny-Clip_1"),
    ("https://clips.twitch.tv/Funny-Clip_1", "twitch_clip", "https://clips.twitch.tv/Funny-Clip_1"),
    ("https://old.reddit.com/r/PathOfExile2/comments/abc123/my_build/?utm_source=x", "reddit_post",
     "https://www.reddit.com/r/PathOfExile2/comments/abc123/"),
])
def test_source_urls_metadata_only(url, kind, canonical):
    info = gs.parse_source_url(url)
    assert (info["kind"], info["url"], info["fetched"]) == (kind, canonical, False)


@pytest.mark.parametrize("url", [
    "https://example.com/video", "https://www.youtube.com/watch?v=short", "https://www.youtube.com/@channel",
    "https://user@youtu.be/dQw4w9WgXcQ", "https://www.reddit.com/user/someone", "https://www.twitch.tv/somechannel",
    "http://youtu.be/dQw4w9WgXcQ", "https://youtu.be:444/dQw4w9WgXcQ",
])
def test_source_urls_rejected(url):
    with pytest.raises(gs.SourceError):
        gs.parse_source_url(url)


def test_stage_writes_sanitized_candidate(tmp_path):
    seen = []
    out = tmp_path / "cand"
    cand = gs.stage(str(out), "https://pob.codes/b/abc", ["https://youtu.be/dQw4w9WgXcQ"],
                    fetch=fetcher(encode_pob_code(XML).encode(), seen))
    assert seen == ["https://api.pob.codes/abc/raw"]
    xml = (out / "build.xml").read_text(encoding="utf-8")
    for secret in ("acc123", "char456", "deadbeef", "secret notes", "someone@example.com", "lastAccountHash"):
        assert secret not in xml
    assert "Doom Grip" in xml
    on_disk = json.loads((out / "candidate.json").read_text(encoding="utf-8"))
    assert on_disk == cand
    import hashlib
    assert cand["build_xml"]["sha256"] == hashlib.sha256((out / "build.xml").read_bytes()).hexdigest()
    assert cand["status"] == "development_only"
    assert cand["character"] == {"class": "Monk", "ascendancy": "Invoker", "level": 92}
    assert cand["tree"]["versions"] == ["0_2", "0_3"]
    assert cand["main_skill"]["name"] == "Ice Strike" and not cand["main_skill"]["reliable"]
    assert [lo["link_id"] for lo in cand["loadouts"]["linked"]] == ["1", "2"]
    assert cand["loadouts"]["ambiguous"] is False
    assert cand["gear"]["sets"][0]["slots"] == {"Weapon 1": "Doom Grip"}
    assert cand["claims"]["game_results"] is None and "observed_game_results" in cand["missing_metadata"]
    assert "acc123" not in json.dumps(cand)


def test_ambiguous_loadouts_and_unreliable_main_skill(tmp_path):
    xml = (XML.replace(" {1}", "").replace(" {2}", "").replace('mainSocketGroup="1"', 'mainSocketGroup="7"'))
    cand = gs.stage(str(tmp_path / "c"), "https://pobb.in/abc", ["https://youtu.be/dQw4w9WgXcQ"], fetch=fetcher(xml.encode()))
    assert cand["loadouts"]["ambiguous"] and cand["loadouts"]["reasons"]
    assert cand["main_skill"]["reliable"] is False and cand["main_skill"]["name"] is None
    assert "main_skill" in cand["missing_metadata"]
    assert "confirm which loadout the gameplay used" in cand["manual_check"]


def test_active_selection_outside_loadout_is_flagged(tmp_path):
    xml = XML.replace('activeItemSet="1"', 'activeItemSet="2"')
    cand = gs.stage(str(tmp_path / "c"), "https://pobb.in/abc", ["https://youtu.be/dQw4w9WgXcQ"], fetch=fetcher(xml.encode()))
    assert "the active selections do not form one linked loadout" in cand["loadouts"]["reasons"]


def test_never_overwrites(tmp_path):
    out = tmp_path / "exists"
    out.mkdir()
    called = []
    with pytest.raises(gs.SourceError):
        gs.stage(str(out), "https://pobb.in/abc", ["https://youtu.be/dQw4w9WgXcQ"], fetch=fetcher(XML.encode(), called))
    assert called == [] and list(out.iterdir()) == []


@pytest.mark.parametrize("body", [
    b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><PathOfBuilding2><Build className="Monk"/></PathOfBuilding2>',
    b"<PathOfBuilding><Build className='Witch'/></PathOfBuilding>",
    b"<PathOfBuilding2><Build/></PathOfBuilding2>",
    b"not a build code !!!",
    b"",
    b"<PathOfBuilding2><Build className='Monk'>",
    b"A" * (gs.MAX_RAW + 1),
])
def test_bad_builds_rejected_without_writing(tmp_path, body):
    out = tmp_path / "c"
    with pytest.raises(gs.SourceError) as err:
        gs.stage(str(out), "https://pobb.in/abc", ["https://youtu.be/dQw4w9WgXcQ"], fetch=fetcher(body))
    assert not out.exists()
    assert "ENTITY a" not in str(err.value)


def test_requires_and_limits_sources(tmp_path):
    with pytest.raises(gs.SourceError):
        gs.stage(str(tmp_path / "a"), "https://pobb.in/abc", [], fetch=fetcher(XML.encode()))
    with pytest.raises(gs.SourceError):
        gs.stage(str(tmp_path / "b"), "https://pobb.in/abc", ["https://youtu.be/dQw4w9WgXcQ"] * 6, fetch=fetcher(XML.encode()))


def test_fetch_url_refuses_other_hosts():
    with pytest.raises(gs.SourceError):
        gs.fetch_url("https://example.com/raw")


def test_redirects_refused(monkeypatch):
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("no real network")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    handler = gs._NoRedirect()
    with pytest.raises(gs.SourceError):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.com/")


def test_cli_errors_do_not_echo_input(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gs, "fetch_url", lambda url: (_ for _ in ()).throw(AssertionError("no network")))
    rc = gs.main([str(tmp_path / "x"), "https://evil.example/secret-token-abc", "--source", "https://youtu.be/dQw4w9WgXcQ"])
    err = capsys.readouterr().err
    assert rc == 2 and "secret-token-abc" not in err


def test_cli_success(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(gs, "fetch_url", fetcher(encode_pob_code(XML).encode()))
    rc = gs.main([str(tmp_path / "x"), "https://pobb.in/abc", "--source", "https://youtu.be/dQw4w9WgXcQ"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["main_skill"] == "Ice Strike" and "acc123" not in json.dumps(out)


def test_main_skill_can_follow_supports_and_other_active_gems():
    active = XML.replace('slot="Weapon 1"', 'slot="Weapon 1" mainActiveSkill="2"').replace(
        '<Gem nameSpec="Ice Strike"', '<Gem nameSpec="Scouring Flame" gemId="Metadata/Items/Gems/SupportGemScouringFlame"/>'
        '<Gem nameSpec="Incinerate" enabled="true"/><Gem nameSpec="Ice Strike"')
    _, root = gs.sanitize_build(active.encode())
    assert gs.describe_build(root)["main_skill"]["name"] == "Ice Strike"
    group = root.find("./Skills/SkillSet/Skill")
    group.set("mainActiveSkill", "1")
    assert gs.describe_build(root)["main_skill"]["name"] == "Incinerate"
    group.set("mainActiveSkill", "9")
    assert not gs.describe_build(root)["main_skill"]["reliable"]


def test_source_read_timeout_is_actionable(monkeypatch):
    class Offline:
        def open(self, *args, **kwargs):
            raise TimeoutError("internal diagnostic")
    monkeypatch.setattr(gs.urllib.request, "build_opener", lambda *args: Offline())
    with pytest.raises(gs.SourceError, match="network error"):
        gs.fetch_url("https://pobb.in/abc/raw")


def test_main_skill_index_precedes_socket_group_and_xml_is_only_a_hint():
    _, root = gs.sanitize_build(XML.encode())
    from xml.etree import ElementTree as ET
    root.find("Build").set("mainSkillIndex", "2")
    group = ET.SubElement(root.find("./Skills/SkillSet"), "Skill")
    ET.SubElement(group, "Gem", nameSpec="Incinerate")
    main = gs.describe_build(root)["main_skill"]
    assert main["name"] == "Incinerate" and main["socket_group"] == 2
    assert not main["reliable"] and "XML hint" in main["reason"]


def test_strip_author_notes_from_gems_and_item_slots():
    xml = XML.replace("<Gem ", '<Gem note="ordinary private gem text" ').replace(
        "<Slot ", '<Slot note="ordinary private slot text" ')
    clean, root = gs.sanitize_build(xml.encode())
    assert "ordinary private" not in clean
    assert all("note" not in el.attrib for el in root.iter())


def test_separate_loadout_markers():
    assert gs._link_ids("Mapping {2,1} {3} {1}") == ["2", "1", "3"]
