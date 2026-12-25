"""Filling a link from the supports that measure best alone gives the link that measuring all of them at every step gives."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

from poe2_mcp import db, drafting, optimizer
from poe2_mcp.pob_client import PoB2Client

TYPES = {
    "spell": ("Sorceress", "Stormweaver", "Spark", None),
    "bow": ("Ranger", "Deadeye", "Lightning Arrow", ("Warmonger Bow", 60)),
    "slam": ("Warrior", "Titan", "Earthquake", ("Massive Greathammer", 60)),
    "quarterstaff": ("Monk", "Martial Artist", "Falling Thunder", ("Aegis Quarterstaff", 60)),
    "chaos over time": ("Witch", "Lich", "Essence Drain", None),
    "storm mages": ("Witch", "Infernalist", "Skeletal Storm Mage", None),
    "zombies": ("Witch", "Infernalist", "Raise Zombie", None),
}  # fmt: skip


@pytest.fixture(scope="module")
def pob() -> Iterator[PoB2Client]:
    client = PoB2Client()
    yield client
    client.close()


@pytest.mark.parametrize("kind", TYPES)
def test_the_shortlist_finds_the_link_of_the_full_search(pob: PoB2Client, kind: str, record_property: Any) -> None:
    class_name, ascendancy, skill, weapon = TYPES[kind]
    bid = pob.call("create_build", class_name=class_name, ascendancy=ascendancy, level=85, name=kind)["build_id"]
    if weapon:
        pob.call("equip_item", build_id=bid, slot_name="Weapon 1", raw_text=f"Rarity: NORMAL\n{weapon[0]}\nItem Level: 80\nImplicits: 0")
    stats = pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": skill, "level": 18}], set_as_main=True)["stats"]
    assert stats["offense"]["combined_dps"] > 0
    links, seconds, rows = {}, {}, {}
    with db.connect_db() as conn:
        for name, size in (("short", optimizer.FILL_SHORTLIST), ("full", None)):
            started = time.perf_counter()
            res = optimizer.optimize_supports(pob, conn, bid, group_index=1, fill_slots=5, shortlist=size, full_dps=False)
            seconds[name] = round(time.perf_counter() - started, 2)
            links[name], rows[name] = [r["name"] for r in res["recommended_added_links"]], res["evaluated_candidates"]
    pob.call("delete_session", build_id=bid)
    record_property("seconds", seconds)
    print(f"{kind}: {seconds} for {rows['short']} supports, {links['short']}")
    assert len(links["short"]) >= 2 and links["short"] == links["full"]
    assert rows["short"] == rows["full"]  # every support is measured once either way


def test_a_minion_link_can_leave_full_dps_out(pob: PoB2Client) -> None:
    bid = pob.call("create_build", class_name="Witch", ascendancy="Infernalist", level=85, name="army")["build_id"]
    pob.call("set_skill_group", build_id=bid, group_index=1, gems=[{"name": "Skeletal Storm Mage", "level": 18}], set_as_main=True, include_in_full_dps=True)
    pob.call("set_skill_group", build_id=bid, group_index=None, gems=[{"name": "Raise Zombie", "level": 18}], include_in_full_dps=True)
    names = ["Muster", "Feeding Frenzy II", "Minion Mastery"]
    whole = pob.call("eval_supports", build_id=bid, group_index=1, candidates=names)
    fast = pob.call("eval_supports", build_id=bid, group_index=1, candidates=names, full=False)
    pob.call("delete_session", build_id=bid)
    assert [r["delta_combined_dps"] for r in fast["results"]] == pytest.approx([r["delta_combined_dps"] for r in whole["results"]])
    assert whole["baseline"]["full_dps"] > 0 and "full_dps" not in fast["baseline"] and "delta_full_dps" not in fast["results"][0]


def test_a_link_has_one_grade_of_a_support_and_the_better_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sockets that no measured support fills take unmeasured ones, but never a second grade of a support already there."""
    found = {
        "recommended_added_links": [{"name": "Feeding Frenzy II"}],
        "unmeasured_supports": [{"name": n} for n in ("Minion Splash II", "Minion Splash I", "Feeding Frenzy I", "Muster")],
    }
    asked = {}
    monkeypatch.setattr(optimizer, "optimize_supports", lambda *a, **k: asked.update(k) or found)
    monkeypatch.setattr(drafting, "_set_skill", lambda *a, **k: {"offense": {"combined_dps": 1.0}})
    with db.connect_db() as conn:
        link = drafting._link(None, conn, "b", "Skeletal Brute", 1, 88, "endgame", extra=True)  # type: ignore[arg-type]
    assert link[:3] == ["Feeding Frenzy II", "Minion Splash II", "Muster"] and not {"Minion Splash I", "Feeding Frenzy I"} & set(link)
    assert asked["max_candidates"] == 40 and asked["full_dps"] is False


def test_gems_are_fitted_to_the_attributes_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each gem gets the highest level the character has the attributes for, in a handful of calls for all of them."""
    highest = {"easy": 20, "hard": 13, "first": 1, "never": 0}
    calls = []

    class Client:
        def call(self, action: str, **p: Any) -> dict[str, Any]:
            assert action == "measure_changes" and p["build_id"] == "b" and p["hit_matters"]
            gems = [c["groups"][0]["gems"][0] for c in p["changes"]]
            assert all(c["groups"][0]["include_in_full_dps"] for c in p["changes"])
            calls.append(len(gems))
            rows = [{"dps": g["level"], "unmet": {"Int": 1} if g["level"] > highest[g["name"]] else []} for g in gems]
            return {"baseline": {"dps": 0}, "results": rows}

    monkeypatch.setattr(drafting.progression_validation, "best_gem_level", lambda name, level: 25)
    monkeypatch.setattr(drafting.progression_validation, "gem_tier", lambda name: 1)
    base, fits = drafting._fit_gems(Client(), "b", list(highest), 90, full_dps=True, hit_matters=True)  # type: ignore[arg-type]
    assert base == {"dps": 0} and {n: found for n, (found, _) in fits.items()} == {"easy": 20, "hard": 13, "first": 1, "never": None}
    assert all(row["dps"] == found for found, row in fits.values() if found) and calls[0] == 4 and len(calls) <= 6


@pytest.mark.parametrize(
    ("deals", "spirit", "taken"),
    [((900.0, 1500.0), 10, True), ((900.0, 1010.0), 10, False), ((400.0, 1500.0), 10, False), ((900.0, 1500.0), -5, False)],
)
def test_the_link_is_chosen_again_on_the_finished_build(monkeypatch: pytest.MonkeyPatch, deals: tuple[float, float], spirit: int, taken: bool) -> None:
    """Fresh Clip ranks 92nd by its keywords and doubled a crossbow's damage: every support is measured once the tree and gear are there.
    The new link stays only if the named skill loses nothing, the whole fight gains and the Spirit is enough."""
    calls: list[tuple[str, str]] = []

    class Client:
        def call(self, action: str, **p: Any) -> dict[str, Any]:
            calls.append((action, p.get("build_id") or p.get("source_build_id")))
            return {"build_id": "copy", "stats": {"offense": {"combined_dps": 100.0}}}

    asked: dict[str, Any] = {}
    changed: list[Any] = []
    monkeypatch.setattr(drafting, "_link", lambda *a, **k: asked.update(k, on=a[2]) or ["Fresh Clip", "Heft"])
    monkeypatch.setattr(drafting, "_index_of", lambda *a: 1)
    monkeypatch.setattr(drafting, "_reselect", lambda *a: None)
    monkeypatch.setattr(drafting, "_spirit_left", lambda *a: spirit)
    monkeypatch.setattr(drafting, "_set_skill", lambda _c, bid, _i, names, _l: changed.append((bid, names)))
    monkeypatch.setattr(
        drafting.headline, "measure", lambda _c, bid, _s: dict(zip(("main_skill_dps", "reachable_boss_dps"), deals if bid == "copy" else (800.0, 1000.0)))
    )
    link = drafting._better_link(Client(), None, "b", {"name": "Rapid Shot", "link": ["Rapid Shot"]}, ["Heft", "Muster"], 88, "endgame", frozenset(), None)  # type: ignore[arg-type]
    assert asked["finished"] and asked["on"] == "copy" and ("delete_session", "copy") in calls
    assert link == (["Fresh Clip", "Heft"] if taken else ["Heft", "Muster"])
    assert changed == ([("b", ["Rapid Shot", "Fresh Clip", "Heft"])] if taken else [])
