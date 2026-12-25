"""Replay the deliverable, not the author's cached scorecard, before handing it over."""

from __future__ import annotations

import math
import re
import uuid
from contextlib import closing
from typing import Any

from poe2_mcp import db
from poe2_mcp.condition_checks import CYCLE_SKILLS, measure_curses, measure_setup
from poe2_mcp.pob_codec import check_build_xml, decode_pob_code


def already_limited(profile: dict, offense: dict) -> bool:
    """Interpret legacy kept_up_dps profiles as rate estimates, even after rounding."""
    if profile.get("damage_basis") in ("raw", "sustained"):
        return profile["damage_basis"] == "sustained"
    if re.search(r"\b(?:kept[ _-]up|sustained)[ _-](?:damage|dps)\b", str(profile.get("method")), re.I):
        return True
    rate, kept, raw = (profile.get("dps"), offense.get("kept_up_dps"), offense.get("combined_dps"))
    return (all(type(x) in (float, int) and x > 0 for x in (rate, kept, raw))
            and kept < raw - 1 and math.isclose(rate, kept, abs_tol=0.51))


def boss_grade_inputs(review, stats, ordinary, rotation, previous):
    """Use comparable figures only. Replayed boss damage is already isolated from setup."""
    target = review["scorecard_enemy"]
    rate = review["boss_ordinary_dps"]
    fallback = {"boss_stats": stats, "ordinary_dps": rate}
    profile = rotation if "guide_dps" in previous else ordinary
    enemy = str(profile.get("enemy") or "").lower()
    named = next((name for name in ("Uber", "Pinnacle", "Boss") if name.lower() in enemy), None)
    if (review["original_enemy"] != target or named != target
            or profile.get("damage_basis") not in (None, "raw", "sustained")):
        return fallback
    if "guide_dps" in previous:
        return {"boss_stats": stats, "guide_dps": previous["guide_dps"]}
    if rate is None or "ordinary_dps" not in previous:
        return fallback
    # A lower same-target ordinary rate can be intentional. Never promote an inflated figure.
    fallback["ordinary_dps"] = min(rate, previous["ordinary_dps"])
    if previous.get("ordinary_is_sustained"):
        fallback.update(ordinary_is_sustained=True, resource_base_dps=rate)
    return fallback


def _identity(stats: dict) -> tuple:
    off = stats["offense"]
    group = next((g for g in stats.get("skills", []) if g.get("is_main")), {})
    gems = tuple((g.get("name"), g.get("level"), g.get("enabled", True)) for g in group.get("gems", []))
    return (stats["character"].get("level"), off.get("main_skill_name"), off.get("main_skill_stat_set_label"),
            group.get("effective_weapon_set"), gems)


def _ordinary(client, work, stats):
    curses = measure_curses(client, work, stats)
    setup = measure_setup(client, work, stats, curses)
    if not curses.get("unverified") and setup.get("without_setup") is not None:
        return setup["without_setup"]  # measured, even when one of the removed skills does nothing to this enemy
    if setup.get("unverified") or curses.get("unverified"):
        raise ValueError("Could not isolate the ordinary boss hit")
    return setup.get("without_setup", curses.get("without_curses", stats["offense"].get("combined_dps")))


_TOGGLE_CHARGES = ("Power", "Frenzy", "Endurance", "Siphoning", "Challenger", "Blitz")
_COUNT_CHARGES = _TOGGLE_CHARGES + ("Inspiration", "Blood", "Spirit")
_ALL_CHARGES = _COUNT_CHARGES + ("Brutal", "Absorption", "Affliction")


def _zero_charges(row):
    actual = row.get("charges") or {}
    return all(actual.get(name) == 0 for name in _ALL_CHARGES)


def _charge_opener(client, work, siphon, blockers):
    """Read the zero-charge melee hit even if the projectile view is selected."""
    clone = client.call("clone_build", source_build_id=work)["build_id"]
    try:
        config = {f"use{name}Charges": False for name in _TOGGLE_CHARGES}
        config.update({f"override{name}Charges": 0 for name in _COUNT_CHARGES})
        stats = client.call("set_config", build_id=clone, config=config)["stats"]
        rows = client.call("skill_windows", build_id=clone, main_only=True)["rows"]
        melee = next((r for r in rows if r.get("matches") and r.get("stat_set_label") == "Melee"), {})
        if not _zero_charges(melee):
            return {
                "starting_power_charges": (melee.get("charges") or {}).get("Power"),
                "measured_charges": melee.get("charges"), "config": config,
                "shock_percent_per_hit": None, "expected_landed_hits_until_shock": None,
                "alternate_source": None, "unverified": True,
                "sequence": "PoB2 could not verify a melee hit with all charges at zero.",
            }
        chance = melee.get("shock_chance")
        alternate = _another_shock_source(client, clone, stats) if siphon and not chance else None
        sequence = "No Siphoning Strike linked. Identify a charge source before relying on projectiles."
        if any("from consuming" in p["why"] for p in blockers):
            sequence = "Charge spending is blocked. Repair the link before counting projectiles."
        elif alternate:
            sequence = (f"Apply Shock with {alternate}, use Siphoning Strike on the Shocked enemy, "
                        "then spend the Power Charge with Falling Thunder. Reapply Shock before repeating.")
        elif siphon and not chance:
            sequence = "This slam cannot reliably start the loop. Verify another Shock source or change the links."
        elif siphon:
            sequence = ("Slam until Shock lands, then hit with Siphoning Strike to consume Shock and gain a Power Charge. "
                        "Spend it on Falling Thunder. Check for a fresh Shock before repeating.")
        return {
            "starting_power_charges": 0, "measured_charges": melee["charges"],
            "config": config, "shock_percent_per_hit": chance,
            "expected_landed_hits_until_shock": round(100 / chance, 2) if chance else None,
            "sequence": sequence, "alternate_source": alternate,
            "assumption": "Independent landed hits at the measured chance. A charged projectile snapshot is not repeatable DPS.",
        }
    finally:
        client.call("delete_session", build_id=clone)


def _another_shock_source(client, work, stats):
    for group in stats["skills"]:
        if group.get("is_main") or not group.get("enabled", True) or group.get("granted"):
            continue
        probe = client.call("skill_windows", build_id=work, group=group["index"], main_only=True)
        for row in probe.get("rows", []):
            if row.get("matches") and row.get("current") and _zero_charges(row) and (row.get("shock_chance") or 0) > 0:
                return row["skill"]
    return None


def replay(client: Any, code: str, original: dict, *, enemy: str, path: str,
           active_seconds: float = 1.0, period_seconds: float = 4.0) -> tuple[dict, dict, list[dict]]:
    """Reimport one exported checkpoint. Never edit or delete the caller's build."""
    from poe2_mcp.discovery_experiment import _feasibility
    from poe2_mcp.skill_windows import measure_window
    from poe2_mcp.support_review import review_supports

    if enemy not in ("Boss", "Pinnacle", "Uber"):
        raise ValueError("Use Boss, Pinnacle or Uber for the scorecard.")
    if not 0 < active_seconds <= period_seconds < math.inf:
        raise ValueError("Use a positive active_seconds at most period_seconds.")
    xml = decode_pob_code(code, allow_remote=False)
    check_build_xml(xml)
    work = "review-" + uuid.uuid4().hex
    result = client.call("import_build", code_or_xml=xml, build_id=work)
    if result["build_id"] != work:
        raise ValueError("Worker did not confirm the isolated review session.")
    findings = []
    def issue(severity, code, message, repair):
        findings.append(dict(severity=severity, code=code, path=path, message=message, repair=repair))

    try:
        stats = result["stats"]
        off = stats["offense"]
        skill = off["main_skill_name"]
        review = {"path": path, "skill": skill, "level": stats["character"]["level"],
                  "original_enemy": off.get("enemy"), "scorecard_enemy": enemy}
        if _identity(stats) != _identity(original):
            issue("error", "export_changed_skill", "The exported level, main skill, links, variant or weapon set changed.",
                  "Reopen the exported code and repair the skill group before quoting damage.")
            return review, {}, findings
        audit = client.call("audit_unparsed_mods", build_id=work)
        with closing(db.connect_db()) as conn:
            feasibility, impossible = _feasibility(stats, audit, conn)
        review["passive_points"] = feasibility["passive_points"]
        review["ascendancy_points"] = feasibility["ascendancy_points"]
        for message, repair in zip(feasibility["issues"], feasibility["corrections"]):
            if message not in impossible:
                missing = bool(feasibility["unmet_attributes"]) or (feasibility["spirit_unreserved"] or 0) < 0
                issue("error" if missing else "warning", "review_unmet_requirement", message, repair)
        if impossible:
            issue("error", "review_over_budget", " ".join(impossible),
                  " ".join(feasibility["corrections"]) or "Remove excess passives and recheck the full path.")
            return review, {}, findings
        if stats["defense"].get("spirit_reserved") != original["defense"].get("spirit_reserved"):
            issue("error", "export_changed_spirit", "Spirit reservation changed after importing the export.",
                  "Check enabled groups, gem levels and available Spirit on the exported build.")
        if off.get("enemy") != enemy:
            stats = client.call("set_config", build_id=work, config={"enemyIsBoss": enemy})["stats"]
            if stats["offense"].get("enemy") != enemy or _identity(stats) != _identity(original):
                raise ValueError("Could not keep the selected skill on the requested boss")
            issue("warning", "boss_remeasured",
                  f"The damage profile used {off.get('enemy') or 'normal monsters'}. Bossing was remeasured against {enemy}.",
                  "Keep the two targets separate. Use scorecard_enemy to request a different boss.")
        defense = stats["defense"]
        review["survival"] = {k: defense.get(k) for k in ("life", "energy_shield", "phys_max_hit", "chaos_max_hit")}
        review["spirit_reserved"] = defense.get("spirit_reserved")
        if review["level"] >= 30 and not stats["character"].get("ascendancy_points_used"):
            issue("warning", "review_no_ascendancy", "No ascendancy points spent.",
                  "Choose and allocate the requested ascendancy or state that this checkpoint precedes the trial.")
        if review["level"] >= 65 and defense.get("chaos_res") is not None and not defense.get("chaos_inoculation"):
            chaos = defense["chaos_res"]
            if chaos < 20:
                issue("warning", "review_low_chaos", f"Chaos resistance is {chaos:g}%.",
                      "Check chaos hits and prioritise chaos resistance without losing other caps.")
        if defense.get("phys_max_hit"):
            review["missed_block"] = f"A single physical hit above {defense['phys_max_hit']:,.0f} can kill through a missed block at full pools."
        if skill == "Shield Wall":
            issue("warning", "review_wall_shatter", "Shield Wall damage depends on who shatters the wall.",
                  "Use a Slam, Warcry or Shield Charge to shatter it yourself. Do not quote full shatter damage for enemy breaks.")
        for group in stats["skills"]:
            if not group.get("enabled", True):
                continue
            for gem in group.get("gems", []):
                if not gem.get("enabled", True) or not gem.get("support"):
                    continue
                if gem.get("name", "").startswith("Ambrosia"):
                    issue("warning", "review_flask_dependency", f"{gem['name']} spends mana flask charges.",
                          "Check the number of uses without kills and give a repeatable alternative.")
                if group.get("is_main"):
                    continue
                if any(gem["name"] == main_gem["name"] and main_gem.get("enabled", True)
                       for g in stats["skills"] if g.get("is_main") for main_gem in g.get("gems", [])):
                    issue("warning", "review_shared_support", f"{gem['name']} appears on the main skill and group {group['index']}.",
                          "Confirm a second copy is available or use a different support for the secondary skill.")
        if skill not in CYCLE_SKILLS:
            review["boss_ordinary_dps"] = _ordinary(client, work, stats)
        else:
            review["requires_recorded_cycle"] = True
        main = next((g for g in stats["skills"] if g.get("is_main")), {})
        linked = [g["name"] for g in main.get("gems", []) if g.get("support") and g.get("enabled", True)]
        if review["level"] <= 32 and len(linked) > 2:
            issue("warning", "extra_socket_assumed",
                  f"{skill} uses {len(linked)} supports. A new player may only have two sockets.",
                  "Give a two-support starter link and explain which socket upgrade unlocks the next one.")
        if skill not in CYCLE_SKILLS:
            with closing(db.connect_db()) as conn:
                supports = review_supports(client, conn, work, stats, enemy=enemy)
            if supports:
                review["supports"] = supports
                active = {g.get("name") for group in stats["skills"] if group.get("enabled", True)
                          for g in group.get("gems", []) if g.get("enabled", True) and not g.get("support")}
                if skill == "Falling Thunder":
                    review["opener"] = _charge_opener(client, work, "Siphoning Strike" in active, supports.get("setup_problems", []))
                    if review["opener"].get("unverified"):
                        issue("error", "review_charges_unverified", review["opener"]["sequence"],
                              "Check minimum or forced charges and confirm the melee stat set before quoting the opener.")
                    elif ("Siphoning Strike" in active and not review["opener"]["shock_percent_per_hit"]
                            and not any("Shock" in p["why"] for p in supports.get("setup_problems", []))):
                        if not review["opener"]["alternate_source"]:
                            issue("error", "review_no_shock", "No measured way to Shock the lone boss from zero charges.",
                                  "Give Falling Thunder a working Shock source or change the opener.")
                for problem in supports.get("setup_problems", []):
                    why = problem["why"]
                    # A separate Shock source can make Elemental Focus intentional.
                    blocks = ("stops" in why and "from consuming" in why) or (
                        skill == "Falling Thunder" and "Siphoning Strike" in active and "Shock" in why
                        and not review["opener"]["alternate_source"])
                    issue("error" if blocks else "warning", "support_conflict", why,
                          f"Replace {problem['support']} and recheck the opener without charges, or document another source.")
                if supports.get("superior"):
                    issue("warning", "support_swap", supports["fix"],
                          "Test the proposed links at the same socket count and explain any damage tradeoff.")
                for message, repair in _charge_swap_problems(supports, skill):
                    issue("warning", "review_swap_removes_charge_support", message, repair)
            window = measure_window(client, work, stats, active_seconds=active_seconds, period_seconds=period_seconds)
            if window:
                review["action_window"] = window
                for unknown in window.get("unknown", []):
                    issue("warning", "window_unverified", unknown, "Verify separate stat sets and curse groups before quoting timed DPS.")
                for suggestion in window.get("suggestions", []):
                    issue("warning", "damage_components", suggestion, "Check the hit and debuff on the same target.")
        return review, stats, findings
    finally:
        client.call("delete_session", build_id=work)


def _main_supports(stats: dict) -> tuple[str | None, dict[str, str]]:
    off = stats.get("offense") or {}
    group = next((g for g in stats.get("skills") or [] if g.get("is_main")), {})
    gems = {str(g["name"]).casefold(): str(g["name"]) for g in group.get("gems") or []
            if g.get("support") and g.get("enabled", True) and g.get("name")}
    return off.get("main_skill_name"), gems


# Power, Frenzy and Endurance Charges, and the skill types of skills that spend or make them.
_NAMED_CHARGE_RE = re.compile(r"\b(?:power|frenzy|endurance)[ _]charges?\b|\b(?:consumes|generates)charges\b", re.I)
# Flask and charm charges, Voltaic and static charge are other resources: PoB2's charge count says nothing about them.
_OTHER_CHARGE_RE = re.compile(r"\b(?:flask|charm|voltaic|static)\b", re.I)
# Word-bounded, so "recharge" and "discharge" are not charges.
_CHARGE_WORD_RE = re.compile(r"\bcharges?\b", re.I)


def _names_charges(text: str) -> bool:
    """True when the text is about Power, Frenzy or Endurance Charges, not flask, charm or other charges."""
    if _NAMED_CHARGE_RE.search(text):
        return True
    return not _OTHER_CHARGE_RE.search(text) and bool(_CHARGE_WORD_RE.search(text))


def _charge_text(conn, name: str) -> str | None:
    """The gem's own rule when it changes how charges are gained, spent or kept; None otherwise."""
    row = None
    if conn is not None:
        try:
            row = conn.execute("SELECT description, stats_text, require_skill_types_json FROM gems WHERE name = ? COLLATE NOCASE",
                               (name,)).fetchone()
        except Exception:
            row = None
    if row is None:
        return name if _names_charges(name) else None
    description, stats_text, requires = (str(v or "") for v in tuple(row)[:3])
    if _names_charges(f"{description} {stats_text} {requires}"):
        return description or name
    return None


def _charge_swap_problems(supports: dict, skill: str) -> list[tuple[str, str]]:
    """A proposed swap that takes out a charge support looks free, because PoB2 holds the charge count fixed."""
    proposals = [supports.get("best_swap") if supports.get("superior") else None, supports.get("sustainable_swap")]
    names = list(dict.fromkeys(str(p["remove"]) for p in proposals if isinstance(p, dict) and p.get("remove")))
    if not names:
        return []
    out = []
    with closing(db.connect_db()) as conn:
        for name in names:
            if (rule := _charge_text(conn, name)) is not None:
                out.append((
                    f"The suggested swap removes {name} from {skill} ({rule.rstrip('.')}). PoB2 holds the charge count fixed, "
                    "so the damage comparison gives keeping or gaining charges no value.",
                    f"Before swapping, test the charge cycle with and without {name}, or swap a different support instead.",
                ))
    return out


def removed_supports(candidate: dict, baseline: dict, *, path: str = "build", conn=None) -> list[dict]:
    """Supports that the baseline's main skill had and the candidate silently dropped.

    PoB2 compares the two at fixed charge counts, so a support that keeps or grants charges shows no damage
    and its removal looks free. Name it, so the swap is tested on the charge cycle before it is accepted.
    """
    skill, before = _main_supports(baseline)
    after_skill, after = _main_supports(candidate)
    if not skill or skill != after_skill:
        return []
    out = []
    for key, name in before.items():
        if key in after:
            continue
        rule = _charge_text(conn, name)
        if rule is None:
            continue
        out.append(dict(
            severity="warning", code="review_removed_charge_support", path=path,
            message=(f"The change removes {name} from {skill} ({rule.rstrip('.')}). PoB2 measures both versions at the same "
                     "charge count, so equal damage does not show what keeping or gaining charges is worth."),
            repair=(f"Test the charge cycle with and without {name} on a copy, or keep {name} and replace a different "
                    "support. Say what the player gives up if it goes."),
        ))
    return out


def report(reviews: list[dict], findings: list[dict]) -> dict:
    errors = [f for f in findings if f["severity"] == "error"]
    missing = [f for f in findings if f["code"] == "check_not_run"]
    status = "repair" if errors else "incomplete" if missing or not reviews else "reviewed"
    return {
        "status": status,
        "stages": reviews,
        "next": ("Correct the errors on the build and guide, then validate again." if errors else
                 "Retry the incomplete checks. Disclose anything you cannot verify." if status == "incomplete" else
                 "Compare the guide with the original request and follow-up. Test any better option on a copy, "
                 "fix the live build and matching prose or explain the tradeoff, then revalidate after edits."),
    }
