"""Trade searches: what a guide's trade links ask the trade site for."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from poe2_mcp import web_guide
from poe2_mcp.pob_client import get_pob_client
from poe2_mcp.pob_codec import decode_pob_code, encode_pob_code, strip_code_identifiers, strip_identifiers
from poe2_mcp.trade_search import MAX_WEIGHTED_STATS, _site_stats, build_trade_searches

LIFE, FIRE, SPEED = "3299347043", "3372524247", "2250533757"


def line(text: str, value: float | None, *hashes: str, kind: str = "explicit") -> dict[str, Any]:
    return {"text": text, "value": value, "hashes": list(hashes), "kind": kind}


def weight(stat: str, per_point: float, mean: float, kind: str = "explicit") -> dict[str, Any]:
    return {"id": f"{kind}.stat_{stat}", "text": stat, "weight": per_point, "mean": mean}


def item(key: str = "Boots", category: str = "armour.boots", **fields: Any) -> dict[str, Any]:
    return {
        "key": key, "name": "Test Item", "base_name": "Pious Leggings", "rarity": "RARE", "category": category,
        "weights": [], "lines": [], "rollable": [], **fields,
    }


def search(it: dict[str, Any], stage_type: str = "endgame", level: int = 90) -> dict[str, Any]:
    return build_trade_searches({"items": [it]}, stage_type, level)[it["key"]]


def weights(query: dict[str, Any]) -> dict[str, float]:
    return {stat: float(w) for stat, w in (pair.split(":") for pair in query["weights"].split(" "))}


BOOTS = item(
    weights=[weight(FIRE, 2.0, 50), weight(LIFE, 0.2, 18)],
    lines=[
        line("+40% to Fire Resistance", 40, FIRE),
        line("+100 to maximum Life", 100, LIFE),
        line("35% increased Movement Speed", 35, SPEED),
    ],
    evasion=500,
)


def test_rare_search_scores_the_guide_item_at_100() -> None:
    found = search(BOOTS)
    worth = weights(found)
    assert 40 * worth[FIRE] + 100 * worth[LIFE] + 35 * worth[SPEED] == pytest.approx(100, abs=5)
    assert found["min"] == 40 and found["category"] == "armour.boots"


def test_later_stages_have_a_larger_budget() -> None:
    budgets = [search(BOOTS, t)["max"] for t in ("campaign_early", "campaign_late", "early_maps", "endgame")]
    assert budgets == sorted(set(budgets))
    assert "max" not in search(BOOTS, "pinnacle")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_sends_rares_best_first_within_the_budget(tmp_path: Path) -> None:
    """The site shows 100 listings. Cheapest first, those were all 1 Exalted items that barely passed."""
    source = web_guide._HTML_TEMPLATE
    start = source.index("function tradeQuery")
    body = source[start : source.index("\n  }\n", start) + 4]
    script = tmp_path / "check.js"
    asked = [search(BOOTS), search(BOOTS, "pinnacle"), {"name": "Ingenuity", "stats": {}}]
    script.write_text(f"{body}\nconsole.log(JSON.stringify({json.dumps(asked)}.map(tradeQuery)));", encoding="utf-8")
    sent = json.loads(subprocess.run(["node", str(script)], check=True, capture_output=True, text=True).stdout)
    assert [s["sort"] for s in sent] == [{"statgroup.0": "desc"}, {"statgroup.0": "desc"}, {"price": "asc"}]
    prices = [s["query"]["filters"].get("trade_filters") for s in sent]
    assert prices == [{"filters": {"price": {"max": asked[0]["max"]}}}, None, None]


def test_movement_speed_is_required_not_just_scored() -> None:
    assert search(BOOTS, "pinnacle")["stats"] == {f"explicit.stat_{SPEED}": 30}
    assert search(BOOTS)["stats"] == {f"explicit.stat_{SPEED}": 25}


def test_leveling_items_must_be_wearable() -> None:
    assert search(BOOTS, level=31)["lvl"] == 31
    assert search(BOOTS, level=80)["lvl"] == 80
    assert "lvl" not in search(BOOTS, level=0)
    # The exported build knows its level even when the guide's own stats do not.
    assert build_trade_searches({"items": [BOOTS], "level": 44}, "campaign_late")["Boots"]["lvl"] == 44


def test_unmeasured_stats_count_as_a_typical_mod() -> None:
    """PoB2 does not model Impale. A jewel chosen for it must not accept any jewel with one good stat."""
    impale, crit = "859094198", "3556824919"
    jewel = item("Jewel 1", "jewel", base_name="Emerald", weights=[weight(crit, 2.0, 30)], lines=[
        line("12% increased Impale Magnitude", 12, impale),
        line("3% increased Critical Damage Bonus", 3, crit),
    ])
    query = search(jewel)
    worth = weights(query)
    assert 12 * worth[impale] > 3 * worth[crit]
    assert "type" not in query
    assert search(jewel, "pinnacle")["type"] == "Emerald"


def test_weapon_search_needs_its_damage_its_base_and_the_local_stat() -> None:
    local, global_ = "210067635", "681332047"
    dagger = item(
        "Weapon 1", "weapon.dagger", base_name="Ornate Knife", base_has_implicit=True, pdps=600.0, dps=600.0,
        weights=[weight("1509134228", 0.5, 50)], rollable=[f"explicit.stat_{local}"],
        lines=[line("170% increased Physical Damage", 170, "1509134228"), line("20% increased Attack Speed", 20, global_, local)],
    )
    query = search(dagger, "pinnacle")
    assert query["type"] == "Ornate Knife"
    assert query["equipment"] == {"pdps": 270}  # fewer are for sale when only one base will do
    assert search({**dagger, "base_has_implicit": False}, "pinnacle")["equipment"] == {"pdps": 360}
    assert local in weights(query) and global_ not in weights(query)


def test_one_base_weapon_scores_skill_levels_instead_of_requiring_them() -> None:
    levels = "9187492"
    dagger = item("Weapon 1", "weapon.dagger", base_name="Cinquedea", pdps=700.0, dps=700.0, weights=[weight(levels, 90.0, 270)],
                  lines=[line("+4 to Level of all Melee Skills", 4, levels)])  # fmt: skip
    assert search(dagger, "pinnacle")["stats"] == {f"explicit.stat_{levels}": 3}
    fixed = search({**dagger, "base_has_implicit": True}, "pinnacle")
    assert fixed["min"] == 45
    assert "stats" not in fixed and levels in weights(fixed)


@pytest.mark.parametrize("stage_type", ["campaign_early", "campaign_late", "early_maps", "endgame"])
def test_only_the_top_end_insists_on_the_guides_own_base(stage_type: str) -> None:
    """Earlier stages show every base of the item type within a budget, so players can buy what they can afford."""
    levels, spirit = "9187492", "3981240776"
    dagger = item("Weapon 1", "weapon.dagger", base_name="Cinquedea", base_has_implicit=True, pdps=700.0, dps=700.0,
                  weights=[weight(levels, 90.0, 270), weight("1509134228", 0.5, 50)],
                  lines=[line("+4 to Level of all Melee Skills", 4, levels)])  # fmt: skip
    found = search(dagger, stage_type)
    assert found["category"] == "weapon.dagger" and found["equipment"] == {"pdps": 350}
    assert not {"type", "stats"} & set(found) and levels in weights(found)

    amulet = item("Amulet", "accessory.amulet", base_name="Solar Amulet", weights=[weight(LIFE, 0.2, 18)],
                  lines=[line("+15 to Spirit", 15, spirit, kind="implicit"), line("+90 to maximum Life", 90, LIFE)])  # fmt: skip
    assert "stats" not in search(amulet, stage_type)  # only a Solar Amulet has that line
    assert search(amulet, "pinnacle")["stats"] == {f"implicit.stat_{spirit}": 9}


def test_a_mod_the_item_cannot_roll_is_never_searched() -> None:
    """Attack-only physical damage is for rings and gloves. Asked of a dagger, it finds nothing."""
    attacks, local = "3032590688", "1940865751"
    dagger = item("Weapon 1", "weapon.dagger", weights=[weight(local, 2.0, 60)], rollable=[f"explicit.stat_{local}"],
                  lines=[line("Adds 10 to 20 Physical Damage", 15, local), line("Adds 10 to 20 Physical Damage to Attacks", 15, attacks)])  # fmt: skip
    found = search(dagger)
    assert attacks not in weights(found) and 15 * weights(found)[local] == pytest.approx(100, abs=5)


def test_published_searches_only_ask_for_mods_the_items_can_roll() -> None:
    client = get_pob_client()
    checked = 0
    for path in (Path(__file__).resolve().parents[1] / "docs" / "guides").glob("*.guide.json"):
        for stage in json.loads(path.read_text(encoding="utf-8"))["spec"]["stages"]:
            items = {i["key"]: i for i in client.call("measure_trade_weights", code_or_xml=stage["pob_code"])["items"]}
            for slot, query in stage["trade_searches"].items():
                if not query.get("weights"):
                    continue
                twin = slot.removesuffix(" Swap") if slot.endswith(" Swap") else f"{slot} Swap"
                can = set(items[slot]["rollable"]) | set(items.get(twin, {}).get("rollable") or [])
                asked = set(query.get("stats") or {}) | {("implicit.stat_" + s[1:]) if s[0] == "i" else f"explicit.stat_{s}" for s in weights(query)}
                assert asked <= can, f"{path.name} {stage['stage_id']} {slot}: {asked - can}"
                checked += 1
    assert checked > 60


def test_spell_weapon_is_not_filtered_by_physical_dps() -> None:
    wand = item("Weapon 1", "weapon.wand", pdps=40.0, dps=40.0, weights=[weight(LIFE, 0.2, 18)], lines=[line("+90 to maximum Life", 90, LIFE)])
    assert "equipment" not in search(wand)


def test_weapon_in_the_unmeasured_set_uses_its_twin() -> None:
    worn = item("Weapon 1 Swap", "weapon.dagger", weights=[weight(LIFE, 0.2, 18)], lines=[line("+90 to maximum Life", 90, LIFE)])
    found = build_trade_searches({"items": [{**worn, "key": "Weapon 1", "weights": []}, worn]}, "endgame", 90)
    assert found["Weapon 1"] == found["Weapon 1 Swap"]


def test_unique_search_names_the_variant_but_not_a_perfect_roll() -> None:
    prism = item("Jewel 1", "jewel", name="Prism of Belief", base_name="Diamond", rarity="UNIQUE",
                 lines=[line("+3 to Level of all Viper Strike Skills", None)])
    query = search(prism)
    assert (query["name"], query["type"]) == ("Prism of Belief", "Diamond")
    assert query["stats"] == {"explicit.stat_448592698|246": 2}


def test_small_flask_rolls_keep_a_real_minimum() -> None:
    flask = item("Flask 1", "flask.life", base_name="Ultimate Life Flask", lines=[line("Gains 0.15 Charges per Second", 0.15, "1873752457")])
    assert search(flask)["stats"] == {"explicit.stat_1873752457": 0.09}


def test_search_stays_inside_the_site_limits_with_real_stat_ids() -> None:
    known = sorted(i for i in _site_stats()[0] if i.startswith("explicit.stat_") and "|" not in i)[:60]
    crowded = item(weights=[{"id": i, "text": i, "weight": 1.0, "mean": 20.0} for i in known], lines=[line("x 10", 10, known[0].split("_")[1])])
    worth = weights(search(crowded))
    assert len(worth) == MAX_WEIGHTED_STATS
    assert 54 + 4 * len(worth) + 40 < 200  # the site's cost for a logged-in search, with room for the other filters


class TradeClient:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        self.calls.append(action)
        if action == "measure_trade_weights":
            if self.fail:
                raise RuntimeError("boom")
            return {"items": [BOOTS]}
        return {"build_id": params.get("build_id")}


@pytest.mark.parametrize("fail", [False, True])
def test_measuring_never_blocks_a_guide(fail: bool) -> None:
    from poe2_mcp.guide_schema import BuildGuideSpec

    spec = BuildGuideSpec.model_validate({
        "slug": "x", "title": "x", "base_class": "Shadow", "ascendancy": "Infiltrator",
        "stages": [{"stage_id": "a", "label": "a", "level_range": "90", "pob_code": "code"}],
    })
    client = TradeClient(fail)
    findings = web_guide._add_trade_searches(spec, client, remeasure=True)
    assert client.calls == ["measure_trade_weights"]
    assert [f["severity"] for f in findings] == (["warning"] if fail else [])
    assert bool(spec.stages[0].trade_searches) is not fail


def test_published_codes_carry_no_account_identifiers() -> None:
    xml = '<P><Import lastRealm="PC" lastAccountHash="a1" lastCharacterHash="b2"/><Item>Rarity: RARE\nUnique ID: abc\nItem Level: 80\n</Item></P>'
    assert strip_identifiers(xml) == '<P><Import lastRealm="PC"/><Item>Rarity: RARE\nItem Level: 80\n</Item></P>'


@pytest.mark.parametrize("build", [
    "<PathOfBuilding2><Import lastAccountHash='foobar' lastCharacterHash = 'foobar'/></PathOfBuilding2>",
    '<PathOfBuilding2><Notes>https://example.test</Notes><Import note="a>b" lastAccountHash="foobar"/></PathOfBuilding2>',
    "<PathOfBuilding2><Items><Item>Rarity: RARE\n&#85;nique ID: foobar\nX</Item></Items></PathOfBuilding2>",
])
def test_identifiers_are_found_however_the_xml_is_written(build: str) -> None:

    for code in (build, encode_pob_code(build)):
        assert "foobar" not in decode_pob_code(strip_code_identifiers(code))


def test_the_pages_builder_ignores_the_share_code_saved_in_a_guide(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import build_pages_viewer
    from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code, encode_guide_share_code
    from poe2_mcp.pob_codec import encode_pob_code

    def spec(code: str) -> BuildGuideSpec:
        stage = {"stage_id": "a", "label": "a", "level_range": "1-5", "stage_type": "campaign_early", "pob_code": code}
        return BuildGuideSpec.model_validate({"slug": "x", "title": "x", "base_class": "Shadow", "ascendancy": "Assassin", "stages": [stage]})

    spare = '<PathOfBuilding2><Items><Item id="1">\nWorn\n</Item>\n<Item id="2">\nTried once\n</Item>\n<Item id="3">\nJewel\n</Item>\n<Slot name="Belt" itemId="1"/></Items><Tree><Socket nodeId="9" itemId="3"/></Tree></PathOfBuilding2>'
    cleaned = decode_pob_code(strip_code_identifiers(encode_pob_code(spare)))
    assert "Worn" in cleaned and "Jewel" in cleaned and "Tried once" not in cleaned

    secret = encode_pob_code('<PathOfBuilding2><Build level="5"/><Import lastAccountHash="foobar"/></PathOfBuilding2>')
    clean = spec(encode_pob_code('<PathOfBuilding2><Build level="5"/></PathOfBuilding2>'))
    saved = {"share_code": encode_guide_share_code(spec(secret)), "spec": clean.model_dump()}
    (tmp_path / "x.guide.json").write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(build_pages_viewer, "GUIDES_DIR", tmp_path)
    monkeypatch.setattr(build_pages_viewer, "SHOWCASE_SLUGS", ("x",))
    monkeypatch.setattr(build_pages_viewer, "UNLISTED_SLUGS", ())
    monkeypatch.setattr(build_pages_viewer, "run_preflight", lambda _spec: [])
    build_pages_viewer._export_showcase_guides(tmp_path / "docs")
    published = json.loads((tmp_path / "docs" / "guides" / "x.guide.json").read_text(encoding="utf-8"))
    assert decode_guide_share_code(published["share_code"]).stages[0].pob_code == clean.stages[0].pob_code


def test_hand_given_codes_lose_their_identifiers_before_publishing() -> None:
    from poe2_mcp.guide_schema import BuildGuideSpec, decode_guide_share_code
    from poe2_mcp.pob_codec import decode_pob_code, encode_pob_code

    xml = (
        '<PathOfBuilding2><Build level="5"/><Import lastAccountHash="acct1" lastCharacterHash="char1"/>'
        "<Items><Item id=\"1\">Rarity: NORMAL\nCrone Knife\nUnique ID: item1\nImplicits: 0\n</Item></Items></PathOfBuilding2>"
    )
    spec = BuildGuideSpec.model_validate({
        "slug": "x", "title": "x", "base_class": "Shadow", "ascendancy": "Assassin",
        "stages": [{"stage_id": "a", "label": "a", "level_range": "5", "pob_code": encode_pob_code(xml)}],
    })
    _, _, outputs = web_guide._check_and_render(spec, None, render_despite_errors=True)
    assert outputs is not None
    sent = decode_pob_code(decode_guide_share_code(outputs["share_code"]).stages[0].pob_code)
    assert "Crone Knife" in sent
    assert not any(secret in sent for secret in ("acct1", "char1", "item1"))


def test_a_build_open_in_the_session_is_cleaned_too() -> None:
    from poe2_mcp.guide_schema import BuildGuideSpec
    from poe2_mcp.pob_codec import decode_pob_code

    class Client:
        def call(self, action: str, **_: object) -> dict:
            worn, old = ('<Item id="%d">\nRarity: NORMAL\n%s\nUnique ID: item%d\n</Item>\n' % (i, n, i) for i, n in ((1, "Crone Knife"), (2, "Tried once")))
            xml = (
                '<PathOfBuilding2><Build level="5"/><Import lastAccountHash="acct1"/>'
                f'<Items>{worn}{old}<ItemSet id="1"><Slot name="Weapon 1" itemId="1"/></ItemSet></Items></PathOfBuilding2>'
            )
            return {"xml": xml, "stats": {"character": {"level": 5}, "offense": {}, "defense": {}, "attributes": {}, "skills": [], "equipment": {}, "warnings": []}}

    spec = BuildGuideSpec.model_validate({
        "slug": "x", "title": "x", "base_class": "Shadow", "ascendancy": "Assassin",
        "stages": [{"stage_id": "a", "label": "a", "level_range": "5", "build_id": "live"}],
    })
    web_guide._hydrate_guide(spec, Client())  # type: ignore[arg-type]
    sent = decode_pob_code(spec.stages[0].pob_code)
    assert "Crone Knife" in sent
    assert not any(text in sent for text in ("Tried once", "acct1", "item1"))


TRADE = "https://www.pathofexile.com/trade2/search/poe2/Standard"
BAD_LINKS = [
    "javascript:alert(1)", "http://www.pathofexile.com/trade2/search/poe2/x", "https://evil.example/trade2/search/poe2/x",
    "https://www.pathofexile.com.evil.example/trade2/search/", "https://www.pathofexile.com@evil.example/trade2/search/",
    "https://www.pathofexile.com:444/trade2/search/x", "https://www.pathofexile.com/forum", "//evil.example/trade2/search/",
    "https://www.pathofexile.com/trade2/search/%2e%2e/%2e%2e/forum", "https://www.pathofexile.com/trade2/search/../../forum",
    "https://www.pathofexile.com/trade2/search/.%2E/..\\..\\forum", "https://user@www.pathofexile.com/trade2/search/x",
]


def test_only_trade_site_searches_pass_the_guide_check() -> None:
    from poe2_mcp.guide_preflight import is_trade_search_url

    assert is_trade_search_url(TRADE)
    assert is_trade_search_url("https://www.pathofexile.com:443/trade2/search/poe2/./Standard")
    assert not [u for u in BAD_LINKS if is_trade_search_url(u)]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_only_opens_trade_site_searches(tmp_path: Path) -> None:
    source = web_guide._HTML_TEMPLATE
    start = source.index("function safeTradeUrl")
    body = source[start : source.index("\n  }\n", start) + 4]
    script = tmp_path / "check.js"
    script.write_text(f"{body}\nconsole.log(JSON.stringify({json.dumps([TRADE, *BAD_LINKS])}.map(safeTradeUrl)));", encoding="utf-8")
    out = json.loads(subprocess.run(["node", str(script)], check=True, capture_output=True, text=True).stdout)
    assert out == [TRADE, *[""] * len(BAD_LINKS)]
    assert source.count(".trade_url") == 1  # nothing else reads the author's link


def test_low_level_uniques_are_limited_to_what_the_player_can_wear() -> None:
    unique = item(rarity="UNIQUE", lines=[line("+100 to maximum Life", 100, LIFE)])
    assert search(unique, "campaign_early", level=20)["lvl"] == 20
