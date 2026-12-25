"""What a finished draft does with gems the character cannot use, and which skill leads beside a lone granted minion. Offline."""
import copy

from poe2_mcp import drafting, gearing, partners, skill_sources


class Character:
    """A build whose gems ask for 8 Intelligence per level."""

    def __init__(self, intelligence, **levels):
        self.int, self.main = intelligence, 1
        self.groups = {i: {"index": i, "gems": [{"name": n, "level": lv}]} for i, (n, lv) in enumerate(levels.items(), 1)}

    def call(self, action, **a):
        if action == "set_skill_group":
            self.groups[a["group_index"]]["gems"] = copy.deepcopy(a["gems"])
            self.main = a["group_index"] if a["set_as_main"] else self.main
        skills = copy.deepcopy(list(self.groups.values()))
        for g in skills:
            g["is_main"] = g["index"] == self.main
            g["gems"][0]["needs"] = {"str": 0, "dex": 0, "int": 8 * g["gems"][0]["level"]}
        req = max(g["gems"][0]["needs"]["int"] for g in skills)
        return {"stats": {"skills": skills, "attributes": {"str": 0, "dex": 0, "int": self.int, "req_str": 0, "req_dex": 0, "req_int": req}}}


def _lower(monkeypatch, character, links):
    monkeypatch.setattr(gearing, "settle_attributes", lambda *a: 0)
    return drafting._lower_unusable_gems(character, None, "b", "Spark", links)


def test_only_the_gems_the_character_cannot_use_are_lowered_and_the_main_skill_stays_selected(monkeypatch):
    it, links = Character(143, Spark=17, Cast=19), [{"skill": "Cast", "gem_level": 19}]
    said = _lower(monkeypatch, it, links)
    assert [g["gems"][0]["level"] for g in it.groups.values()] == [17, 17]
    assert it.main == 1 and links == [{"skill": "Cast", "gem_level": 17}]
    assert said == ["Cast is set to gem level 17 instead of 19: at the higher level this character lacks the attributes for it."]


def test_nothing_changes_when_every_gem_works(monkeypatch):
    it = Character(160, Spark=17, Cast=19)
    assert _lower(monkeypatch, it, []) == [] and it.groups[2]["gems"][0]["level"] == 19


def test_a_gem_far_out_of_reach_loses_five_levels_at_most(monkeypatch):
    it = Character(40, Spark=5, Cast=19)
    _lower(monkeypatch, it, [])
    assert it.groups[2]["gems"][0]["level"] == 14


def _lead(monkeypatch, options, **skill):
    class Client:
        def call(self, action, **a):
            return {"build_id": "copy"}

    monkeypatch.setattr(drafting, "_set_skill", lambda *a, **k: None)
    monkeypatch.setattr(skill_sources, "_source_rows", lambda *a, **k: [{"skill": o["name"]} for o in options])
    monkeypatch.setattr(skill_sources, "_hold", lambda *a, **k: None)
    monkeypatch.setattr(skill_sources, "_finished_power", lambda *a, **k: None)
    monkeypatch.setattr(partners, "_on_a_boss", lambda *a, **k: options)
    return partners.lead_for(Client(), None, "b", {"name": "Ruzhan", "gem": "Ruzhan", "link": ["Ruzhan"], "kind": "direct", "grant": "x", "minion": True, **skill}, 88, {})


def test_a_weak_lone_minion_gets_a_build_around_the_strongest_spell(monkeypatch):
    options = [{"name": "Spark", "named": 6000.0, "whole": 20000.0}, {"name": "Comet", "named": 6000.0, "whole": 40000.0}]
    assert _lead(monkeypatch, options) == "Comet"


def test_a_minion_that_carries_the_build_and_one_you_can_have_several_of_keep_theirs(monkeypatch):
    options = [{"name": "Spark", "named": 20000.0, "whole": 40000.0}]
    assert _lead(monkeypatch, options) is None
    assert _lead(monkeypatch, [{"name": "Comet", "named": 1.0, "whole": 40000.0}], several=True) is None


def test_two_supports_of_one_family_never_fill_the_sockets(monkeypatch):
    from poe2_mcp import db, optimizer

    fits = [{"name": n, "works_with_skill": True, "delta_combined_dps": 0.0} for n in ("Physical Mastery", "Minion Mastery", "Hulking Minions", "Feeding Frenzy II")]
    monkeypatch.setattr(optimizer, "optimize_supports", lambda *a, **k: {"recommended_added_links": [], "top_supports": fits})
    monkeypatch.setattr(drafting, "_set_skill", lambda *a, **k: {"skills": [], "offense": {"combined_dps": 100.0}})
    found = drafting._link(None, db.connect_db(), "b", "Kelari, the Tainted Sands", 1, 88, "endgame")
    assert found[:3] == ["Physical Mastery", "Hulking Minions", "Feeding Frenzy II"] and "Minion Mastery" not in found


def test_a_draft_never_links_a_support_whose_life_cost_pob2_leaves_out(monkeypatch):
    from poe2_mcp import db, optimizer

    seen = []
    monkeypatch.setattr(optimizer, "optimize_supports", lambda *a, **k: seen.append(k["exclude_supports"]) or {})
    monkeypatch.setattr(drafting, "_set_skill", lambda *a, **k: {"skills": [], "offense": {}})
    conn = db.connect_db()
    drafting._link(None, conn, "b", "Essence Drain", 1, 88, "endgame")
    takes = {r["name"] for r in conn.execute("SELECT name FROM gems WHERE gem_type = 'Support' AND is_lineage = 0 AND stats_text LIKE '%sacrifice_\\%_life_on_skill_use%' ESCAPE '\\'")}
    assert takes - {"Sacrificial Offering"} <= seen[0]  # that one supports Offerings, used once in several seconds
