"""Live PoB2-backed optimizers for support gems, passive tree nodes, and slot uniques."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from functools import lru_cache
from typing import Any

from poe2_mcp import damage_coverage, item_classes, progression_validation
from poe2_mcp.config import POB2_SRC_DIR

from poe2_mcp.db import get_reachable_notables_and_keystones, search_uniques
from poe2_mcp.interactions import find_synergies
from poe2_mcp.pob_client import PoB2Client
from poe2_mcp.usage_limits import load_conditional_supports, load_usage_limits


MAX_SUPPORTS_PER_SKILL = 5
MAX_ASCENDANCY_POINTS = 8
# How many supports a link is filled from, after each was measured alone. tests/test_support_shortlist.py checks that it
# gives the same link as measuring all of them at every step.
FILL_SHORTLIST = 35


# The words find_upgrades and players use for the same goals.
_OBJECTIVE_ALIASES = {"survival": "ehp", "toughness": "ehp", "defence": "ehp", "defense": "ehp", "damage": "dps"}


def _checked_objective(value: str, choices: tuple[str, ...]) -> str:
    name = value.strip().lower()
    if name not in choices and _OBJECTIVE_ALIASES.get(name) in choices:
        name = _OBJECTIVE_ALIASES[name]
    if name not in choices:
        raise ValueError(f"Unknown objective {value!r}. Choose from {', '.join(choices)}.")
    return name


@lru_cache(maxsize=1)
def _vendor_gem_tiers() -> dict[str, int]:
    """Gem name -> PoB2 ``Tier`` read (read-only) from vendor Gems.lua; fallback for indexes built before gem_tier existed."""
    path = POB2_SRC_DIR / "Data" / "Gems.lua"
    out: dict[str, int] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for block in re.split(r"\n\t\[\"", text):
        m_name = re.search(r'\bname = "((?:[^"\\]|\\.)*)"', block)
        m_tier = re.search(r"\bTier = (\d+)", block)
        if m_name and m_tier:
            name, tier = m_name.group(1).lower(), int(m_tier.group(1))
            # Some names have several variants (e.g. a hidden Tier 0 one): prefer a known positive tier.
            cur = out.get(name)
            if cur is None or (cur <= 0 < tier):
                out[name] = tier
    return out


def _support_tier_map(conn: sqlite3.Connection) -> dict[str, int]:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    if "crafting_level" in cols and "gem_tier" in cols:
        rows = conn.execute(
            "SELECT name, crafting_level, gem_tier FROM gems WHERE gem_type = 'Support'"
        ).fetchall()
        tiers = {
            str(r[0]).lower(): int(r[1] or 0) if int(r[1] or 0) > 0 else int(r[2] or 0)
            for r in rows
        }
        if any(tiers.values()):
            return tiers
    if "gem_tier" in cols:
        rows = conn.execute("SELECT name, gem_tier FROM gems WHERE gem_type = 'Support'").fetchall()
        tiers = {str(r[0]).lower(): int(r[1] or 0) for r in rows}
        if any(tiers.values()):
            return tiers
    return _vendor_gem_tiers()


def resolve_support_tier_cap(max_support_tier: int | None, progression_profile: str | None) -> int | None:
    """Explicit cap wins; otherwise use the campaign profile's ``max_support_tier`` (None = uncapped)."""
    if max_support_tier is not None:
        return int(max_support_tier)
    if progression_profile:
        from poe2_mcp.profiles import PROGRESSION_PROFILES

        prof = PROGRESSION_PROFILES.get(progression_profile)
        if prof is None:
            raise ValueError(
                f"Unknown progression_profile '{progression_profile}'. Valid: {sorted(PROGRESSION_PROFILES)}"
            )
        cap = prof.get("max_support_tier")
        return int(cap) if cap is not None else None
    return None


# Supports such as Uhtred's Exodus only work with an exact number of other supports, e.g. the stat
# "supported_active_skill_gem_level_+_if_no_other_supports".
_LINK_SIZE_CONDITION_RE = re.compile(r"_if_(no|one|two|three|four)_other_supports?\b")
_OTHER_SUPPORT_COUNTS = {"no": 0, "one": 1, "two": 2, "three": 3, "four": 4}


def _exact_link_sizes(conn: sqlite3.Connection) -> dict[str, int]:
    """Lower-case support name -> the only total support count at which it grants its bonus."""
    out: dict[str, int] = {}
    for r in conn.execute("SELECT name, stats_text FROM gems WHERE gem_type = 'Support'").fetchall():
        m = _LINK_SIZE_CONDITION_RE.search(r["stats_text"] or "")
        if m:
            out[str(r["name"]).lower()] = _OTHER_SUPPORT_COUNTS[m.group(1)] + 1
    return out


def _families(conn: sqlite3.Connection, name: str) -> set[str]:
    row = conn.execute(
        "SELECT gem_families_json FROM gems WHERE LOWER(name) = ? LIMIT 1", (str(name or "").lower(),)
    ).fetchone()
    return {f.lower() for f in json.loads(row["gem_families_json"])} if row else set()


def family_blocked(conn: sqlite3.Connection, name: str, gems: list[dict[str, Any]]) -> str | None:
    """A socketed support of the same family as `name` that does nothing while `name` is in the link, or the one that
    stops `name` itself when `name` is the dead one. Only one support of a family works on a skill."""
    mine = _families(conn, name)
    me = next((g for g in gems if str(g.get("name") or "").lower() == str(name).lower()), None)
    if not mine or not me or me.get("enabled") is False:
        return None
    for g in gems:
        other = str(g.get("name") or "")
        if not g.get("support") or g.get("enabled") is False or not other or other.lower() == str(name).lower() or not (mine & _families(conn, other)):
            continue
        # Exactly one of the two works: that is the one PoB2 kept, and the other is the one it dropped.
        if bool(g.get("not_applied")) != bool(me.get("not_applied")):
            return other
    return None


# Falling Thunder's slam is the usual Shock starter of the Siphoning Strike loop (Siphon consumes Shock for a Power
# Charge, Falling Thunder spends it on projectiles), so its Shock is protected unless the caller says otherwise.
DEFAULT_SHOCK_STARTERS = frozenset({"falling thunder"})
_CHARGE_SPENDERS = frozenset(
    {"ConsumesCharges", "SkillConsumesPowerChargesOnUse", "SkillConsumesFrenzyChargesOnUse", "SkillConsumesEnduranceChargesOnUse"}
)
# Support stats that stop a skill from consuming what it spends, and the skill types that spend it.
_SPEND_BLOCKERS = {
    "cannot_consume_power_frenzy_endurance_charges": (_CHARGE_SPENDERS, "Charges"),
    "cannot_consume_infusions": (frozenset({"ConsumesInfusion"}), "Infusions"),
}
_NEVER = {"Shock": "never_shock", "Ignite": "never_ignite", "Freeze": "never_freeze"}


def _skill_traits(conn: sqlite3.Connection, active_names: list[str]) -> dict[str, Any]:
    """Text, tags and skill types of the active gems, read once for the conflict checks."""
    rows = [
        conn.execute(
            "SELECT description, stats_text, tags_json, skill_types_json FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' LIMIT 1",
            (str(n or "").lower(),),
        ).fetchone()
        for n in active_names
    ]
    rows = [r for r in rows if r]
    return {
        "skill": active_names[0] if active_names else "",
        "names": {str(n or "").lower() for n in active_names},
        "text": " ".join(f"{r[0] or ''} {r[1] or ''}" for r in rows),
        "stats": " ".join(str(r[1] or "") for r in rows),
        "tags": {t for r in rows for t in json.loads(r[2] or "[]")},
        "types": {t for r in rows for t in json.loads(r[3] or "[]")},
    }


def _denied_ailments(stats_text: str) -> set[str]:
    return {a for flag, ails in _DENIES.items() if flag in stats_text for a in ails}


def _inflicts(traits: dict[str, Any], ailment: str) -> bool:
    """False when the skill itself can never inflict the ailment (Siphoning Strike never Shocks): stopping it changes nothing."""
    flag = _NEVER.get(ailment)
    return not (flag and re.search(rf"\b{flag}\b", traits["stats"]))


def _intrinsic_conflict(
    traits: dict[str, Any], support: str, stats_text: str, shock_source: bool | None = None, consumers: list[str] | None = None
) -> str | None:
    """A conflict that follows from the skill and support alone, with no live build: the support stops the skill spending
    the Charges or Infusions its payoff needs, or stops the Shock of a default Shock starter.

    ``consumers`` are the build's skills that consume the Shock, when known. Only they are named: a build without
    Siphoning Strike is never told that Siphoning Strike needs the Shock."""
    skill = traits["skill"]
    for flag, (spenders, what) in _SPEND_BLOCKERS.items():
        if re.search(rf"\b{flag}\b", stats_text) and spenders & traits["types"]:
            return (
                f"{support} stops {skill} from consuming {what}, and {skill} spends them for its payoff"
                + (" (no Power Charges spent means no projectiles)" if "zero_projectiles_if_no_power_charges" in traits["stats"] else "")
                + ". PoB2 still counts its damage bonus."
            )
    if (
        shock_source is not False
        and "Shock" in _denied_ailments(stats_text)
        and _inflicts(traits, "Shock")
        and (shock_source or traits["names"] & DEFAULT_SHOCK_STARTERS)
    ):
        why = f" ({', '.join(consumers)} consumes the Shock)" if consumers else ""
        return (
            f"{support} stops Shock, and {skill} is treated as the build's Shock starter{why}. "
            "PoB2 still counts its damage. If another skill applies the Shock, this does not matter."
        )
    return None


def _rank_compatible_supports(
    conn: sqlite3.Connection,
    active_gem_names: list[str],
    existing_support_names: set[str],
    all_used_support_names: set[str],
    enforce_unique_supports: bool,
    max_candidates: int | None,
    max_support_tier: int | None = None,
    tier_excluded: list[str] | None = None,
    shock_source: bool | None = None,
    conflict_excluded: dict[str, str] | None = None,
) -> tuple[list[str], int]:
    """Supports that fit these skills, best guess first, and how many there are.

    One skill never holds two supports of a family. Other skills do not matter to an ordinary support: since patch 0.3.0
    it may sit in as many of them as the player likes. Of `all_used_support_names` only lineage supports are left out;
    pass `spent_lineage`, which knows how many copies the character may carry. `enforce_unique_supports` does nothing any
    more and is only there so that older calls still fit."""
    active_skill_types: set[str] = set()
    active_tags: set[str] = set()
    for gname in active_gem_names:
        row = conn.execute(
            "SELECT skill_types_json, tags_json FROM gems WHERE LOWER(name) = ? AND unique_triggered = 0 LIMIT 1",
            (gname.strip().lower(),),
        ).fetchone()
        if row:
            active_skill_types.update(json.loads(row["skill_types_json"]))
            active_tags.update(json.loads(row["tags_json"]))
    # A gem that only places something (a ballista, a totem) deals its damage with a second skill, and supports fit that one too.
    skills = [active_skill_types]
    if not active_skill_types & {"Damage", "Hit"}:
        skills += [t for n in active_gem_names for t in progression_validation.further_skill_types(n) if t & {"Damage", "Hit"}]

    existing_families: set[str] = set()
    for sname in existing_support_names:
        row = conn.execute(
            "SELECT gem_families_json FROM gems WHERE LOWER(name) = ? LIMIT 1",
            (sname.strip().lower(),),
        ).fetchone()
        if row:
            existing_families.update(f.lower() for f in json.loads(row["gem_families_json"]))

    gem_cols = {r[1] for r in conn.execute("PRAGMA table_info(gems)").fetchall()}
    avail_clause = " AND availability != 'retired_or_unavailable'" if "availability" in gem_cols else ""
    rows = conn.execute(
        f"""
        SELECT name, tags_json, require_skill_types_json, exclude_skill_types_json, gem_families_json, stats_text
        FROM gems
        WHERE gem_type = 'Support' AND unique_triggered = 0{avail_clause}
        ORDER BY name
        """
    ).fetchall()

    tiers = _support_tier_map(conn) if max_support_tier is not None else {}
    traits = _skill_traits(conn, active_gem_names)
    spent = all_used_support_names & _lineage_supports(conn)
    scored: list[tuple[int, str]] = []
    for r in rows:
        name = r["name"]
        nl = name.lower()
        if nl in existing_support_names:
            continue
        # Tier 0 includes Lineage supports. Only positive tiers establish that
        # a gem can be cut with the campaign's available Uncut Support Gems.
        if max_support_tier is not None and not (1 <= tiers.get(nl, 0) <= max_support_tier):
            if tier_excluded is not None:
                tier_excluded.append(name)
            continue
        if nl in spent:
            continue
        fams = {f.lower() for f in json.loads(r["gem_families_json"])}
        if fams.intersection(existing_families):
            continue

        req = set(json.loads(r["require_skill_types_json"]))
        exc = set(json.loads(r["exclude_skill_types_json"]))
        sup_tags = set(json.loads(r["tags_json"]))

        if active_skill_types and not any(not exc & types and (not req or req & types) for types in skills):
            continue
        # Left out of every ranking and draft fill, not only of the live optimizer, because PoB2 still shows the bonus.
        if why := _intrinsic_conflict(traits, name, r["stats_text"] or "", shock_source):
            if conflict_excluded is not None:
                conflict_excluded[name] = why
            continue

        # Prioritize actual damage/ailment/speed/crit/gem-level supports so max_candidates never drops top links
        st_lower = (r["stats_text"] or "").lower()
        tier_score = 3 if name.endswith(" III") else (2 if name.endswith(" II") else 1)
        overlap = len(sup_tags.intersection(active_tags))
        power_bonus = 0
        for kw, pts in (
            ("+%_final", 12),
            ("damage", 8),
            ("poison", 10),
            ("bleed", 8),
            ("ignite", 8),
            ("ailment", 8),
            ("speed", 6),
            ("crit", 6),
            ("gem_level", 10),
            ("additional", 6),
        ):
            if kw in st_lower:
                power_bonus += pts
        scored.append((power_bonus + overlap * 6 + tier_score, name))

    scored.sort(key=lambda x: (-x[0], x[1]))
    total_eligible = len(scored)
    # max_candidates=None (default) evaluates every compatible support: the keyword prior above is only
    # an ordering hint and previously pushed real links (Cold Attunement, Rapid Attacks I) past the cut.
    limit = None if max_candidates is None or int(max_candidates) <= 0 else int(max_candidates)
    return [name for _, name in scored[:limit]], total_eligible


def _filter_compatible_supports(
    conn: sqlite3.Connection,
    active_gem_names: list[str],
    existing_support_names: set[str],
    all_used_support_names: set[str],
    enforce_unique_supports: bool,
    max_candidates: int | None,
    max_support_tier: int | None = None,
    shock_source: bool | None = None,
) -> list[str]:
    selected, _ = _rank_compatible_supports(
        conn,
        active_gem_names,
        existing_support_names,
        all_used_support_names,
        enforce_unique_supports=enforce_unique_supports,
        max_candidates=max_candidates,
        max_support_tier=max_support_tier,
        shock_source=shock_source,
    )
    return selected


def _fill_shortlist(
    conn: sqlite3.Connection, rows: list[dict[str, Any]], gain: Any, exact_sizes: dict[str, int], size: int | None
) -> set[str]:
    """Names worth measuring again while a link is filled: the ``size`` best measured alone, at most two grades of one
    kind of support. A support that only works at an exact support count is always kept, because alone it shows nothing."""
    if size is None:
        return {r["name"] for r in rows}
    kept: set[str] = set()
    grades: dict[str, int] = {}
    for r in sorted(rows, key=gain, reverse=True):
        families = _families(conn, r["name"].lower())
        if len(kept) >= size or any(grades.get(f, 0) >= 2 for f in families):
            continue
        kept.add(r["name"])
        for f in families:
            grades[f] = grades.get(f, 0) + 1
    return kept | {r["name"] for r in rows if r["name"].lower() in exact_sizes}


def optimize_supports(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    group_index: int | None = None,
    objective: str = "combined_dps",
    top_n: int = 10,
    max_candidates: int | None = None,
    fill_slots: int = 0,
    max_support_tier: int | None = None,
    progression_profile: str | None = None,
    max_mana_cost: float | None = None,
    include_lineage: bool = False,
    exclude_supports: frozenset[str] = frozenset(),
    shock_source: bool | None = None,
    support_sockets: int | None = None,
    shortlist: int | None = FILL_SHORTLIST,
    full_dps: bool = True,
) -> dict[str, Any]:
    """Evaluate compatible support gems in live PoB2 and optionally build a multi-support link.

    ``support_sockets`` is how many support sockets the skill really has (None: the most a gem can have). With every
    socket filled, candidates are measured as swaps, never as an extra support. ``shock_source`` True protects this
    skill's Shock, False says another skill Shocks, None decides from the skill (Falling Thunder) and the build (a skill
    that consumes Shock).

    ``max_candidates`` None (default) evaluates every compatible support. ``max_support_tier`` or a
    campaign ``progression_profile`` excludes supports above the obtainable Uncut Support tier.
    ``max_mana_cost`` drops supports whose resulting per-use mana cost exceeds the budget from the
    ranking and from ``fill_slots`` picks (``mana_rejected_count`` says how many).
    ``group_index`` None uses the build's main skill. When all support sockets are full, candidates are
    measured in place of the weakest current support instead of as an impossible extra one.

    A fill (``fill_slots``) measures every candidate once and then only the ``shortlist`` best of them again on the
    growing link (None: all of them each time, several times slower for the same link). ``full_dps`` False leaves
    PoB2's Full DPS out of the rows, which is much faster on a build with an army; the full_dps objective always has it.
    """
    objective = _checked_objective(
        objective, ("combined_dps", "dps", "total_dps", "full_dps", "bleed_dps", "ignite_dps", "poison_dps", "efficiency")
    )
    with_full = full_dps or objective == "full_dps"
    tier_cap = resolve_support_tier_cap(max_support_tier, progression_profile)
    st_resp = client.call("get_stats", build_id=build_id)
    stats = st_resp["stats"]
    skills = stats.get("skills", [])
    if group_index is None:
        group_index = next((int(g["index"]) for g in skills if g.get("is_main")), 1)
    target_grp = next((g for g in skills if g["index"] == group_index), None)
    if not target_grp:
        raise ValueError(f"Skill group {group_index} not found in build '{build_id}'.")

    active_names = [g["name"] for g in target_grp.get("gems", []) if not g.get("support") and g.get("name")]
    existing_supports = {g["name"].lower() for g in target_grp.get("gems", []) if g.get("support") and g.get("name")}
    spent = spent_lineage(conn, stats, group_index)

    def _objective_delta(r: dict[str, Any]) -> float:
        obj = objective.lower()
        if obj == "efficiency":
            d_dps = float(r.get("delta_combined_dps", 0.0))
            d_mana = max(1.0, float(r.get("delta_mana_cost", 0.0)) + 1.0)
            return d_dps / d_mana
        key = f"delta_{obj}" if obj in ("total_dps", "full_dps", "bleed_dps", "ignite_dps", "poison_dps") else "delta_combined_dps"
        return float(r.get(key, 0.0))

    warnings: list[str] = []
    # A support that is switched off for calculation still fills its socket.
    socketed = [g for g in target_grp.get("gems", []) if g.get("support")]
    sockets = MAX_SUPPORTS_PER_SKILL if support_sockets is None else max(len(socketed), min(MAX_SUPPORTS_PER_SKILL, int(support_sockets)))
    open_sockets = max(0, sockets - len(socketed))
    current_supports: list[dict[str, Any]] = []
    replaced: dict[str, Any] | None = None
    ignored = _unmapped_lines(client, build_id, problems=warnings)
    limited = load_conditional_supports(conn)
    traits = _skill_traits(conn, active_names)
    used_mechanics = _used_mechanics(client, build_id)
    # A socketed support that is switched off, or that PoB2 does not apply to this skill, does nothing here.
    inactive = {
        str(g.get("name") or "").lower() for g in socketed if g.get("enabled") is False or g.get("not_applied")
    }
    protected: dict[str, list[str]] = {}
    # True when every socketed support does something PoB2 cannot value, so no swap can be recommended.
    sacrifices_unmeasured = False

    def _fair_removal(r: dict[str, Any]) -> float:
        """The removal delta counting a one-in-N support only on the uses that get its bonus (PoB2 counts all uses)."""
        delta = _objective_delta(r)
        row_limit = limited.get(str(r.get("name") or "").lower())
        share = row_limit.share_of_uses() if row_limit else None
        return delta * share if share is not None and objective != "efficiency" and delta < 0 else delta

    if socketed:
        measured = client.call(
            "eval_supports", build_id=build_id, group_index=group_index, candidates=[], measure_removals=True, full=with_full
        )
        # Least harmful removal first; among equal ones a support that does nothing here goes first.
        current_supports = sorted(
            measured.get("removals", []),
            key=lambda r: (_fair_removal(r), str(r.get("name") or "").lower() in inactive),
            reverse=True,
        )
        # A support whose effect for this skill PoB2 ignores (Perpetual Charge keeping the Power Charges Falling Thunder
        # spends) is not the weakest support, whatever its measured removal: that figure can move by a few percent for
        # reasons that have nothing to do with the support (one support fewer in the link). Swapping it out for raw
        # damage throws away an effect nobody measured. Only an active support whose ignored line matters counts.
        for r in current_supports:
            key = str(r.get("name") or "").lower()
            if key in inactive or key in limited:
                continue
            if relevant := _relevant_ignored(ignored.get(key, []), traits, used_mechanics):
                protected[r["name"]] = relevant
        if current_supports and not open_sockets:
            replaced = next((r for r in current_supports if r["name"] not in protected), None)
            if replaced is None:
                # Every support does something PoB2 cannot value. The swaps are still measured so the player can see
                # what they would gain, but none is recommended: what each one loses is not in the figure.
                replaced, sacrifices_unmeasured = current_supports[0], True
                warnings.append(
                    "Every socketed support does something for this skill that PoB2 does not count, so no swap is "
                    "recommended: `top_supports` is empty and `swaps_not_recommended` shows what PoB2 measures for each "
                    "swap, leaving out what the replaced support does."
                )
            existing_supports.discard(replaced["name"].lower())
            warnings.append(
                f"All {sockets} support sockets are full, so each candidate was measured in place of "
                f"'{replaced['name']}', the support whose removal costs the least {objective}"
                + (" among the ones PoB2 can measure" if not sacrifices_unmeasured and protected else "")
                + "."
            )
            if (fair := _fair_removal(replaced)) != _objective_delta(replaced):
                warnings.append(
                    f"'{replaced['name']}' is chosen by its share of uses ({fair:,.0f} instead of PoB2's "
                    f"{_objective_delta(replaced):,.0f}): {limited[replaced['name'].lower()].condition}. Every swap figure "
                    "counts its full loss; `gain_beyond_removal` is what each candidate adds by itself."
                )
            # A support whose bonus depends on a supply PoB2 assumes never runs out may cost less than measured, so
            # whether it or the chosen one is the fairer swap is not known. Say so rather than pick silently.
            for r in current_supports:
                row_limit = limited.get(str(r.get("name") or "").lower())
                if (
                    r is not replaced and row_limit and row_limit.share_of_uses() is None
                    and str(r["name"]).lower() not in inactive and _objective_delta(r) < _fair_removal(replaced)
                ):
                    warnings.append(
                        f"'{r['name']}' may cost less to remove than PoB2's {_objective_delta(r):,.0f}: "
                        f"{row_limit.condition}. Whether it or '{replaced['name']}' is the fairer swap is unknown."
                    )
        for name, lines in protected.items():
            delta = _objective_delta(next(r for r in current_supports if r["name"] == name))
            measured_text = (
                f"shows no {objective} change because PoB2 ignores '{lines[0]}'"
                if abs(delta) <= 1e-6 else
                f"measures {delta:,.0f} {objective} on removal, but PoB2 ignores '{lines[0]}', so that figure leaves out what it does"
            )
            warnings.append(
                f"'{name}' {measured_text}. "
                + ("It was kept out of the swap. " if replaced and replaced["name"] != name else
                   "Every support here does something PoB2 cannot value, so no swap is recommended. " if replaced else "")
                + "Judge it by that effect, not by its measured value."
            )
        for r in current_supports:
            row_limit = limited.get(r["name"].lower())
            if row_limit and row_limit.kind not in ("move", "combo", "glory") and r["name"].lower() not in inactive:
                warnings.append(
                    f"The group already has '{row_limit.support}': {row_limit.condition}. Its share of the damage here is "
                    "the case where that never runs out."
                )
        for r in current_supports:
            gain = _objective_delta(r)
            if gain <= 1e-6:
                continue
            mate = family_blocked(conn, r["name"], target_grp.get("gems", []))
            warnings.append(
                f"Removing '{r['name']}' on its own raises {objective} by {gain:,.0f}"
                + (f", because it is the same kind of support as '{mate}', and only one of a kind works on a skill: "
                   f"'{mate}' does nothing while both are socketed" if mate else "")
                + "."
                + (" Every gain in top_supports includes this; `gain_beyond_removal` is what the candidate adds by itself."
                   if replaced is r else "")
            )

    tier_excluded: list[str] = []
    candidates, total_eligible = _rank_compatible_supports(
        conn,
        active_names,
        existing_supports,
        spent,
        enforce_unique_supports=True,
        max_candidates=max_candidates,
        max_support_tier=tier_cap,
        tier_excluded=tier_excluded,
        shock_source=shock_source,
        conflict_excluded=(intrinsic := {}),
    )
    conflicts = _support_conflicts(
        client, conn, build_id, active_names, [*candidates, *[g["name"] for g in socketed if g.get("name")]], shock_source=shock_source
    )
    conflicts = {**intrinsic, **conflicts}
    candidates = [name for name in candidates if name not in conflicts and name not in exclude_supports]
    for g in socketed:
        if g.get("name") in conflicts:
            warnings.append(f"Socketed now: {conflicts[g['name']]}")
    swap: dict[str, Any] = {}
    if replaced:
        kept = [name for name in candidates if name.lower() != replaced["name"].lower()]
        total_eligible -= len(candidates) - len(kept)
        candidates = kept
        swap = {"replace_index": replaced["gem_index"]}

    eval_res = client.call(
        "eval_supports",
        build_id=build_id,
        group_index=group_index,
        candidates=candidates,
        full=with_full,
        **swap,
    )
    rows = eval_res.get("results", [])
    baseline = eval_res.get("baseline", {})
    exact_sizes = _exact_link_sizes(conn)
    # PoB2 counts these at full value although the skill is blocked between uses, spends flask charges or charges on
    # each use, or gets the bonus on only some uses, so their gain is not comparable.
    blocked = limited
    # Only a support PoB2 applies to this skill can do anything unmeasured for it (Ngamahu's Fire on Rain of Arrows does
    # not apply at all), and a conditional support is never offered as an unmeasured fallback: its own limit is the
    # reason it is held back.
    applied = {str(r["name"]).lower() for r in rows if r.get("applied")}
    unmeasured = _unmeasured_supports(
        client, build_id, [n for n in candidates if n.lower() in applied and n.lower() not in blocked],
        lines=ignored, used=used_mechanics, traits=traits,
    )
    # In a swap each figure includes what removing the replaced support alone changes. That part is not the
    # candidate's, so only the rest is bounded: +500 from the removal and +1,100 for the swap is at most +700 with a
    # one-in-3 bonus, never +367. One use in N scales a damage gain, not a damage-per-mana ratio: efficiency gets no bound.
    per_use_bound = objective != "efficiency"
    removal_part = _objective_delta(replaced) if replaced else 0.0
    usage_limited = []
    for r in rows:
        row_limit = blocked.get(r["name"].lower())
        own = _objective_delta(r) - removal_part
        # Only a support PoB2 applies to this skill: Charged Shots on a crossbow shot does nothing at all.
        if not row_limit or not r.get("applied") or own <= 1e-6:
            continue
        entry: dict[str, Any] = {
            "name": r["name"],
            "kind": row_limit.kind,
            "condition": row_limit.condition,
            "unlimited_objective_delta": round(_objective_delta(r), 2),
        }
        if replaced:
            entry["replaces"] = replaced["name"]
            entry["gain_beyond_removal"] = round(own, 2)
        if per_use_bound and (share := row_limit.share_of_uses()) is not None:
            # A tier upgrade can replace another one-in-N bonus. Both sides must use their own frequency.
            entry["at_most_objective_delta"] = round((_fair_removal(replaced) if replaced else 0.0) + own * share, 2)
        usage_limited.append(entry)
    evaluated = len(rows)
    # An unapplied gem can still show a gain from removing the old gem or changing the socket count.
    rows = [r for r in rows if r.get("applied") and r["name"].lower() not in blocked]
    for r in rows:
        if r["name"].lower() in exact_sizes:
            r["works_only_at_support_count"] = exact_sizes[r["name"].lower()]
        if replaced:
            r["replaces"] = replaced["name"]
            if (freed := _objective_delta(replaced)) > 1e-6 or _fair_removal(replaced) != freed:
                r["gain_beyond_removal"] = round(_objective_delta(r) - freed, 2)
            if sacrifices_unmeasured:
                r["loses_unmeasured_effect"] = protected[replaced["name"]]
        if (life := float(r.get("delta_life_cost") or 0)) >= 1:
            r["warning"] = f"Makes each use cost {life:,.0f} Life. Check that the build can pay it."
        if r.get("needs"):
            r["needs"] = {a: {k: round(v) for k, v in r["needs"][a].items()} for a in ("Strength", "Dexterity", "Intelligence") if a in r["needs"]}

    for name in sorted(n for n in existing_supports & blocked.keys() if blocked[n].kind in ("move", "combo", "glory")):
        warnings.append(
            f"The group already has '{blocked[name].support}': {blocked[name].condition}. PoB2 ignores this, so every "
            "damage figure here assumes the skill is always ready."
        )
    for name in sorted(existing_supports & exact_sizes.keys()):
        if not replaced and len(existing_supports) >= exact_sizes[name]:
            warnings.append(
                f"The group already has '{name}', which only works with exactly {exact_sizes[name]} support(s) in total. "
                "Adding another support removes its bonus. Remove it first to measure a longer link."
            )
    if objective == "full_dps" and target_grp.get("include_in_full_dps") is False:
        warnings.append(
            f"Skill group {group_index} is not included in Full DPS, so full_dps cannot measure its supports. "
            "Use objective='combined_dps', or set include_in_full_dps=true on the group."
        )
    elif "combined_dps" in baseline and float(baseline["combined_dps"] or 0.0) <= 0:
        warnings.append(
            "The skill has 0 Combined DPS before adding supports, so percentage supports cannot be ranked. "
            "Equip a weapon the skill can use and check that the skill deals damage itself."
        )

    def _mana_ok(r: dict[str, Any]) -> bool:
        if max_mana_cost is None:
            return True
        # A channelled skill pays per second while held, and a support can raise that without changing the cost of a use.
        held = float(baseline.get("mana_cost_per_s") or 0.0)
        return float(r.get("mana_cost", 0.0) or 0.0) <= float(max_mana_cost) + 1e-9 and float(r.get("mana_cost_per_s") or 0.0) <= held + 1e-6

    for r in rows:
        r["within_mana_budget"] = _mana_ok(r)
    mana_rejected = [r["name"] for r in rows if not r["within_mana_budget"]]

    ranked = sorted((r for r in rows if r["within_mana_budget"]), key=_objective_delta, reverse=True)
    top_results = ranked[:top_n]

    recommended_link: list[dict[str, Any]] | None = None
    link_alternatives: list[dict[str, Any]] = []
    fill_stop_reason: str | None = None
    if fill_slots > 0 and not open_sockets:
        fill_stop_reason = "The link is already full. Use top_supports for swaps, or remove supports first."
    fill_slots = min(fill_slots, open_sockets)
    if fill_slots > 0 and active_names:
        # Iteratively pick non-overlapping best supports on a cloned temp build
        clone = client.call("clone_build", source_build_id=build_id)
        tmp_id = clone["build_id"]
        try:
            chosen_gems: list[dict[str, Any]] = []
            for g in target_grp.get("gems", []):
                if g.get("name"):
                    entry: dict[str, Any] = {
                        "name": g["name"],
                        "level": g.get("level", 20),
                        "quality": g.get("quality", 0),
                    }
                    if g.get("stat_set_index") is not None:
                        entry["stat_set_index"] = g["stat_set_index"]
                    if g.get("skill_part") is not None:
                        entry["skill_part"] = g["skill_part"]
                    if g.get("stage_count") is not None:
                        entry["stage_count"] = g["stage_count"]
                    chosen_gems.append(entry)
            chosen_names = {g["name"].lower() for g in chosen_gems}
            lineage = set() if include_lineage else _lineage_supports(conn)
            chosen_families: set[str] = set()
            for nm in chosen_names:
                row = conn.execute("SELECT gem_families_json FROM gems WHERE LOWER(name) = ? LIMIT 1", (nm,)).fetchone()
                if row:
                    chosen_families.update(f.lower() for f in json.loads(row["gem_families_json"]))

            def _link_gain(steps: list[dict[str, Any]]) -> float:
                """Objective gain of a whole link: each step was measured on top of the steps before it."""
                totals: dict[str, Any] = {}
                for step in steps:
                    for key, val in step.items():
                        if key.startswith("delta_"):
                            totals[key] = totals.get(key, 0.0) + float(val or 0.0)
                return _objective_delta(totals)

            picked_steps: list[dict[str, Any]] = []
            # Links that end with an exact-count support. The main link never takes one: its bonus disappears
            # when the next support is added, so a greedy fill would stop there with slots still empty.
            exact_links: list[list[dict[str, Any]]] = []
            # Every candidate was just measured on the link as it stands, which is the first step of the fill. The later
            # steps measure only the ones that did best alone, so one weak keyword never decides what gets measured.
            step_rows = eval_res.get("results", [])
            kept_names = _fill_shortlist(conn, [r for r in rows if _mana_ok(r) and r["name"].lower() not in lineage], _objective_delta, exact_sizes, shortlist)
            for step in range(fill_slots):
                if step:
                    allowed, _ = _rank_compatible_supports(
                        conn,
                        active_names,
                        chosen_names,
                        spent,
                        enforce_unique_supports=True,
                        max_candidates=None,
                        max_support_tier=tier_cap,
                        shock_source=shock_source,
                    )
                    step_cands = [n for n in allowed if n in kept_names]
                    if not step_cands:
                        fill_stop_reason = "No compatible support is left."
                        break
                    step_rows = client.call(
                        "eval_supports", build_id=tmp_id, group_index=group_index, candidates=step_cands, full=with_full
                    ).get("results", [])
                # A recommended link has to be something the player can get, so the rare lineage supports stay out of it.
                step_ranked = sorted(
                    (r for r in step_rows if r.get("applied") and r["name"].lower() not in blocked and r["name"].lower() not in lineage),
                    key=_objective_delta, reverse=True,
                )
                usable = [r for r in step_ranked if _objective_delta(r) > 0 and _mana_ok(r)]
                exact = next((r for r in usable if r["name"].lower() in exact_sizes), None)
                if exact:
                    exact["works_only_at_support_count"] = exact_sizes[exact["name"].lower()]
                    exact_links.append([*picked_steps, exact])
                best = next((r for r in usable if r["name"].lower() not in exact_sizes), None)
                if not best:
                    over_budget = any(_objective_delta(r) > 0 and not _mana_ok(r) for r in [*step_ranked, *(r for r in rows if r["name"] not in kept_names)])
                    fill_stop_reason = (
                        f"Every remaining support that raises {objective} exceeds max_mana_cost."
                        if over_budget
                        else f"No remaining support raises {objective}."
                    )
                    break
                fam_row = conn.execute(
                    "SELECT gem_families_json, natural_max_level FROM gems WHERE LOWER(name) = ? LIMIT 1",
                    (best["name"].lower(),),
                ).fetchone()
                lvl = int(fam_row["natural_max_level"]) if fam_row else 1
                if fam_row:
                    chosen_families.update(f.lower() for f in json.loads(fam_row["gem_families_json"]))
                chosen_names.add(best["name"].lower())
                chosen_gems.append({"name": best["name"], "level": lvl})
                picked_steps.append(best)
                if step == fill_slots - 1:
                    break
                client.call(
                    "set_skill_group",
                    build_id=tmp_id,
                    group_index=group_index,
                    label=target_grp.get("label", ""),
                    slot=target_grp.get("slot"),
                    gems=chosen_gems,
                    set_as_main=True,
                    include_in_full_dps=target_grp.get("include_in_full_dps", False),
                    main_active_skill=target_grp.get("main_active_skill", 1),
                )
            links = sorted([picked_steps, *exact_links], key=_link_gain, reverse=True)
            recommended_link = links[0]
            link_alternatives = [
                {"supports": [r["name"] for r in link], "objective_gain": round(_link_gain(link), 2)}
                for link in links[1:]
                if link
            ]
            if recommended_link is not picked_steps:
                last = recommended_link[-1]
                fill_stop_reason = (
                    f"{last['name']} only works with exactly {last['works_only_at_support_count']} support(s) in total. "
                    "This shorter link measured higher than the longest link found; see link_alternatives."
                )
        finally:
            try:
                client.call("delete_session", build_id=tmp_id)
            except Exception:
                pass

    # Every socketed support adds to what the gems ask for, a second copy of one as well. A step names what it left short itself.
    needs: dict[str, dict[str, float]] = {}
    for r in recommended_link or []:
        needs.update(r.get("needs") or {})
    if needs:
        warnings.append("With this link the gems need " + " and ".join(f"{n['need']:.0f} {a} (you have {n['have']:.0f})" for a, n in needs.items()) + ".")
    if not any(abs(_objective_delta(r)) > 1e-6 for r in ranked):
        # Without this, a list of zeros looks like a ranking.
        warnings.append(f"No support changed {objective}, so `top_supports` is not a ranking.")
    rare = _lineage_supports(conn)
    for r in {id(r): r for r in [*top_results, *(recommended_link or [])]}.values():
        r["works_with_skill"] = r.pop("applied", False)
    for r in top_results:
        if r["name"].lower() in rare:
            r["cost"] = "lineage support: a rare drop, often very expensive. Not for a budget build."
    # With every support doing something PoB2 cannot value, a measured swap is not a recommendation: the rows move out
    # of top_supports so nothing downstream offers them as upgrades.
    not_recommended, top_results = (top_results, []) if sacrifices_unmeasured else ([], top_results)
    return {
        "build_id": build_id,
        "group_index": group_index,
        "active_skills": active_names,
        "objective": objective,
        "total_eligible_candidates": total_eligible,
        "evaluated_candidates": evaluated,
        "truncated_count": max(0, total_eligible - evaluated),
        "candidates_tested": evaluated,
        "support_tier_cap": tier_cap,
        "tier_excluded_count": len(tier_excluded),
        "max_mana_cost": max_mana_cost,
        "mana_rejected_count": len(mana_rejected),
        **({"left_out_for_mana": mana_rejected[:10]} if mana_rejected else {}),
        "baseline": baseline,
        "open_support_sockets": open_sockets,
        "support_sockets": sockets,
        "current_supports": [
            {
                "name": r["name"],
                "removal_changes_objective_by": round(_objective_delta(r), 2),
                **({"not_measured_by_pob2": protected[r["name"]]} if r["name"] in protected else {}),
                **(
                    {"removal_scaled_to_share_of_uses": round(_fair_removal(r), 2)}
                    if _fair_removal(r) != _objective_delta(r) else {}
                ),
                **({"limited": limited[r["name"].lower()].condition} if r["name"].lower() in limited else {}),
                **({"inactive": True} if r["name"].lower() in inactive else {}),
            }
            for r in current_supports
        ],
        "top_supports": top_results,
        **({"swaps_not_recommended": not_recommended} if sacrifices_unmeasured else {}),
        "usage_limited_supports": usage_limited,
        "unmeasured_supports": unmeasured,
        "recommended_added_links": recommended_link,
        **(
            {"next_step": "Nothing was added to the build. To use this link: set_skill_setup with this group_index and gems=" + json.dumps([*active_names, *[g["name"] for g in socketed if g.get("name")], *[r["name"] for r in recommended_link]], ensure_ascii=False)}
            if recommended_link else {}
        ),
        "fill_stop_reason": fill_stop_reason,
        "link_alternatives": link_alternatives,
        **({"left_out_because_they_work_against_the_skill": [{"name": n, "why": w} for n, w in conflicts.items()]} if conflicts else {}),
        "warnings": warnings,
    }


_AILMENT_TEXT = {"Shock": r"\bshock(?!wave)", "Ignite": r"\bignit|\bburning", "Freeze": r"\bfreez|\bfrozen|\bchill", "Bleeding": r"\bbleed"}
# Support stats that stop an ailment, and the ailments they stop.
_DENIES = {
    "cannot_inflict_elemental_ailments": ("Shock", "Ignite", "Freeze"), "never_ignite": ("Ignite",), "never_shock": ("Shock",),
    "never_freeze": ("Freeze",), "cannot_cause_bleeding": ("Bleeding",),
}  # fmt: skip
_COVERAGE_AILMENT = {"Shock": "Shock", "Ignite": "Ignite", "Elemental build-up": "Freeze", "Bleeding": "Bleeding"}


def _shock_consumers(client: PoB2Client, conn: sqlite3.Connection, build_id: str, skip: set[str]) -> list[str]:
    """Other enabled skills of the build that consume Shock on the enemy (Siphoning Strike), so need another skill to Shock."""
    try:
        groups = client.call("get_stats", build_id=build_id)["stats"].get("skills") or []
    except Exception:
        return []
    names = {
        str(g.get("name") or "") for grp in groups if grp.get("enabled", True)
        for g in grp.get("gems") or [] if not g.get("support") and g.get("name") and g.get("enabled", True)
    }  # fmt: skip
    out = []
    for n in sorted(names):
        if n.lower() in skip:
            continue
        row = conn.execute("SELECT skill_types_json FROM gems WHERE LOWER(name) = ? AND gem_type != 'Support' LIMIT 1", (n.lower(),)).fetchone()
        if row and "SkillConsumesShock" in json.loads(row[0] or "[]"):
            out.append(n)
    return out


def _support_conflicts(
    client: PoB2Client, conn: sqlite3.Connection, build_id: str, active_names: list[str], names: list[str], shock_source: bool | None = None
) -> dict[str, str]:
    """Supports that work against the skill: they stop an ailment the skill or build is made around, stop the skill spending
    the Charges its payoff needs, or pay only up close on a ranged skill.

    An ailment the skill itself never inflicts (Siphoning Strike never Shocks) is not protected on it. Shock is protected
    on a lightning skill when another skill of the build consumes Shock, and on a default Shock starter (Falling
    Thunder). ``shock_source`` False says another skill applies the Shock, True that this one does.
    PoB2 still shows their damage, because it does not know what the build relies on."""
    if not names or not active_names:
        return {}
    traits = _skill_traits(conn, active_names)
    relied = {a for a, pattern in _AILMENT_TEXT.items() if re.search(pattern, traits["text"], re.I)}
    relied |= {_COVERAGE_AILMENT[g["mechanic"]] for g in damage_coverage.for_build(client, build_id).get("mechanics") or [] if g["mechanic"] in _COVERAGE_AILMENT}
    relied = {a for a in relied if _inflicts(traits, a)}
    consumers: list[str] = []
    if shock_source is False:
        relied.discard("Shock")
    elif _inflicts(traits, "Shock") and ("lightning" in traits["tags"] or shock_source or traits["names"] & DEFAULT_SHOCK_STARTERS):
        consumers = _shock_consumers(client, conn, build_id, traits["names"])
    ranged = bool({"projectile", "bow", "crossbow"} & traits["tags"]) and "melee" not in traits["tags"]
    skill = active_names[0]
    out: dict[str, str] = {}
    for name in names:
        row = conn.execute("SELECT stats_text FROM gems WHERE name = ? AND gem_type = 'Support' LIMIT 1", (name,)).fetchone()
        stats = str(row[0] or "") if row else ""
        denied = _denied_ailments(stats)
        stopped = sorted(denied & relied)
        if stopped:
            out[name] = f"{name} stops {' and '.join(stopped)}, which {skill} or this build relies on. PoB2 still counts its damage."
        elif why := _intrinsic_conflict(traits, name, stats, shock_source, consumers):
            out[name] = why
        elif consumers and "Shock" in denied:
            out[name] = (
                f"{name} stops {skill} from Shocking, and {', '.join(consumers)} needs a Shocked enemy to consume. "
                "PoB2 still counts its damage. If another skill applies the Shock, this does not matter."
            )
        elif ranged and "close_combat" in stats and "from_distance" in stats:
            out[name] = f"{name} adds damage only to enemies close to you, and {skill} hits from range. PoB2 counts it at full value."
    return out


def _lineage_supports(conn: sqlite3.Connection) -> set[str]:
    return {r[0].lower() for r in conn.execute("SELECT name FROM gems WHERE is_lineage = 1")}


def spent_lineage(conn: sqlite3.Connection, stats: dict[str, Any], group_index: int | None) -> set[str]:
    """Lower-case lineage supports this skill group cannot get, because the other groups hold every copy the character may
    carry: one of each, or more with an item that says so (Solus Ipse; `lineage_copies` is PoB2's MaxLineageCount)."""
    copies = int((stats.get("character") or {}).get("lineage_copies") or 1)
    worn = Counter(
        name for grp in stats.get("skills") or [] if grp.get("index") != group_index
        for name in {str(g.get("name") or "").lower() for g in grp.get("gems") or [] if g.get("support")}
    )  # fmt: skip
    return {name for name in _lineage_supports(conn) if worn[name] >= copies}


def _support_stats(conn: sqlite3.Connection, name: str) -> str:
    row = conn.execute("SELECT stats_text FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' LIMIT 1", (str(name or "").lower(),)).fetchone()
    return str(row[0] or "") if row else ""


def _unmapped_lines(client: PoB2Client, build_id: str, problems: list[str] | None = None) -> dict[str, list[str]]:
    """Lower-case support name -> its lines PoB2 does not calculate, from PoB2's own stat maps.

    When PoB2 cannot list them, a warning goes to ``problems``: no support is then known to be unmeasured."""
    out: dict[str, list[str]] = {}
    try:
        rows = client.call("unmapped_support_stats", build_id=build_id)["lines"]
    # A timeout restarts the worker, which restores the build from its checkpoint, so the rest of the run can go on.
    except (KeyError, TypeError, RuntimeError, TimeoutError) as exc:
        if problems is not None:
            problems.append(
                f"PoB2 could not list the support lines it ignores ({exc}), so no support here is marked as unmeasured "
                "or kept out of a swap for it. A support measured at 0 may still do something PoB2 does not count."
            )
        return out
    for row in rows:
        line = " ".join(str(row.get("line") or "").split())
        shown = out.setdefault(str(row.get("name") or "").lower(), [])
        if line and line not in shown:
            shown.append(line)
    return out


# Mechanics every build "uses": a support that only names one of these is not tied to this build.
_GENERIC_MECHANICS = frozenset({"Damage", "Speed", "Extra hits", "Triggered damage", "Critical Hits", "Empowering buffs"})
_AMMO_TYPES = frozenset({"CrossbowAmmoSkill", "CrossbowSkill"})
_PENALTY = re.compile(r"^(?:lose|limit)\b|\b(?:cannot|less (?:skill speed|projectile speed|damage))\b", re.I)
_CHARGE_TYPE = re.compile(r"\b(power|frenzy|endurance) charges?\b", re.I)


def _used_mechanics(client: PoB2Client, build_id: str) -> set[str]:
    """The named damage mechanics this build's own lines use (Impale, Shock, ...), from damage_coverage."""
    return {group["mechanic"] for group in damage_coverage.for_build(client, build_id).get("mechanics") or [] if group.get("needs_answer")}


def _relevant_ignored(lines: list[str], traits: dict[str, Any], used: set[str]) -> list[str]:
    """The ignored lines that matter to this skill: a supply it really spends (Charges for a skill that consumes them,
    bolts for a crossbow shot) or a named mechanic the build already uses. A trigger, speed or generic damage line
    proves nothing, and neither does text about a supply the skill never touches."""
    spends_charges = bool(_CHARGE_SPENDERS & traits["types"])
    ammo = bool(_AMMO_TYPES & traits["types"]) or "ammunition" in traits["tags"] or "crossbow" in traits["tags"]
    cooldown = "Cooldown" in traits["types"]
    out: list[str] = []
    for line in lines:
        if _PENALTY.search(line):
            continue
        depends = set(damage_coverage.dependency_of(line))
        if "Charges" in depends:
            # Generic retention applies to any spender. A named supply has to match the charge it uses.
            kinds = _CHARGE_TYPE.findall(line)
            if not spends_charges or (kinds and not any(f"SkillConsumes{k.title()}ChargesOnUse" in traits["types"] for k in kinds)):
                continue
            if "parried" in line.lower() and "parried" not in traits["text"].lower():
                continue
        if (
            ("Charges" in depends and spends_charges)
            or ("Ammunition" in depends and ammo)
            or ("Cooldown uses" in depends and cooldown)
            or set(damage_coverage.mechanics_of(line)) & (used - _GENERIC_MECHANICS)
        ):
            out.append(line)
    return out


def _unmeasured_supports(
    client: PoB2Client,
    build_id: str,
    candidates: list[str],
    limit: int = 15,
    lines: dict[str, list[str]] | None = None,
    used: set[str] | None = None,
    traits: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Compatible supports with a damage line PoB2 ignores, or a line that decides how often the damage happens
    (charges kept, ammunition, cooldown uses). Their measured gain is too low, often 0.

    ``candidates`` should be the supports PoB2 applies to the skill. With the skill's ``traits`` a supply line counts
    only when it matters to the skill (`_relevant_ignored`): charges kept are nothing to a skill that never spends them.
    Supports for a mechanic this build already uses, or a supply the skill spends, come first, then the usual order."""
    used = _used_mechanics(client, build_id) if used is None else used
    order = {name.lower(): n for n, name in enumerate(candidates)}
    found: dict[str, dict[str, Any]] = {}
    by_name = _unmapped_lines(client, build_id) if lines is None else lines
    names = {name.lower(): name for name in candidates}
    for key, ignored in by_name.items():
        if key not in order:
            continue
        for line in ignored:
            if _PENALTY.search(line):
                continue
            mechanics = set(damage_coverage.mechanics_of(line))
            if traits is None:
                relevant = bool(damage_coverage.dependency_of(line) or mechanics & (used - _GENERIC_MECHANICS))
            else:
                relevant = bool(_relevant_ignored([line], traits, used))
                if not relevant and (damage_coverage.dependency_of(line) or "Empowering buffs" in mechanics):
                    continue
            if not (mechanics or relevant):
                continue  # neither damage nor a supply this skill uses
            entry = found.setdefault(key, {"name": names[key], "ignored": [], "rank": 1})
            if line not in entry["ignored"]:
                entry["ignored"].append(line)
            if relevant:
                entry["rank"] = 0
    ranked = sorted(found.values(), key=lambda e: (e["rank"], order[e["name"].lower()]))
    return [{"name": e["name"], "ignored": e["ignored"]} for e in ranked[:limit]]


def optimize_passives(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    max_distance: int = 7,
    objective: str = "balanced",
    top_n: int = 15,
    max_candidates: int = 45,
) -> dict[str, Any]:
    """Find reachable Notables/Keystones/Ascendancy nodes and rank them by live PoB2 deltas per point."""
    objective = _checked_objective(objective, ("balanced", "dps", "combined_dps", "full_dps", "ehp", "max_hit"))
    st_resp = client.call("get_stats", build_id=build_id)
    stats = st_resp["stats"]
    char = stats["character"]
    alloc_ids = char.get("allocated_node_ids", [])
    asc_name = char.get("ascendancy_name") or ""
    if asc_name == "None":
        asc_name = ""
    asc_left = max(0, MAX_ASCENDANCY_POINTS - int(char.get("ascendancy_points_used") or 0))

    reachable = get_reachable_notables_and_keystones(
        conn,
        alloc_ids,
        max_distance=max_distance,
        ascendancy_name=asc_name or None,
        class_name=char.get("class_name") or None,
    )
    # Filter to Notables/Keystones/Sockets (skip small Ascendancy travel nodes)
    reachable = [
        r for r in reachable
        if r["node_type"] in ("Notable", "Keystone", "Socket") and (asc_left or not r["ascendancy"])
    ]
    # Prioritize Keystones, Ascendancy Notables, and close Tree Notables over Sockets
    reachable.sort(
        key=lambda r: (
            0 if r["ascendancy"] else (1 if r["node_type"] == "Keystone" else (2 if r["node_type"] == "Notable" else 3)),
            r["distance"],
            r["name"],
        )
    )
    candidates = reachable[:max_candidates]
    cand_ids = [c["id"] for c in candidates]
    stats_by_id = {c["id"]: c["stats"] for c in candidates}

    if not cand_ids:
        return {
            "build_id": build_id,
            "objective": objective,
            "ascendancy_points_left": asc_left,
            "candidates_tested": 0,
            "top_nodes": [],
        }

    eval_res = client.call("eval_passives", build_id=build_id, candidate_ids=cand_ids)
    base = eval_res.get("baseline", {})
    base_dps = max(1.0, float(base.get("combined_dps") or 1.0))
    base_ehp = max(1.0, float(base.get("total_ehp") or 1.0))
    base_mhit = max(1.0, float(base.get("phys_max_hit") or 1.0))

    obj = objective.lower()
    enriched: list[dict[str, Any]] = []
    for r in eval_res.get("results", []):
        pts = max(1, int(r.get("points_cost") or 1))
        if r.get("ascendancy") and pts > asc_left:
            continue
        # Damage the main skill can keep up with its mana, as the draft ranks passives; the raw delta stays in the row.
        kept = r.get("delta_kept_up_dps")
        kept_base = max(1.0, float(base.get("kept_up_dps") or 0) or base_dps)
        pct_dps = (float(kept) / kept_base if kept is not None else float(r.get("delta_combined_dps", 0.0)) / base_dps) * 100.0
        pct_ehp = (float(r.get("delta_ehp", 0.0)) / base_ehp) * 100.0
        pct_mhit = (float(r.get("delta_phys_max_hit", 0.0)) / base_mhit) * 100.0

        if obj in ("dps", "combined_dps"):
            score = float(r.get("kept_up_per_point", r.get("dps_per_point", 0.0)))
        elif obj == "full_dps":
            score = float(r.get("delta_full_dps", 0.0)) / pts
        elif obj == "ehp":
            score = float(r.get("ehp_per_point", 0.0))
        elif obj == "max_hit":
            score = float(r.get("delta_phys_max_hit", 0.0)) / pts
        else:
            score = (pct_dps + 0.8 * pct_ehp + 0.5 * pct_mhit) / pts

        enriched.append(
            {
                **r,
                "pct_ehp": round(pct_ehp, 2),
                "pct_max_hit": round(pct_mhit, 2),
                "score": round(score, 3),
                "stats": stats_by_id.get(r["node_id"], []),
            }
        )

    for row in enriched:
        if row["pct_ehp"] <= -25:
            row["warning"] = f"Costs {-row['pct_ehp']:.0f}% of the build's effective HP."
    # A passive that wipes out most of the defences is never the first thing to take, whatever the objective.
    enriched.sort(key=lambda x: (x["pct_ehp"] <= -50, -x["score"]))
    unmet = [w for w in stats.get("warnings") or [] if "Unmet " in w]
    deltas = ("delta_combined_dps", "delta_kept_up_dps", "delta_full_dps", "delta_ehp", "delta_phys_max_hit", "delta_spirit")
    unmeasured = [r for r in enriched if r["stats"] and not any(abs(float(r.get(k) or 0)) > 0.5 for k in deltas)]
    return {
        "build_id": build_id,
        "objective": objective,
        "baseline": base,
        "ascendancy_points_left": asc_left,
        **(
            {
                "attribute_warning": f"{'; '.join(unmet)}. Until that is fixed, any path through matching Attribute passives looks far "
                "better than it is, because it also switches the skill or item back on. Fix the attributes first, then run this again."
            }
            if unmet
            else {}
        ),
        # A 0 usually means PoB2 does not model the line, so these have to be judged by their text.
        "no_measured_effect": [{"name": r["name"], "ascendancy": r.get("ascendancy") or "", "stats": r["stats"]} for r in unmeasured[:12]],
        "candidates_tested": len(enriched),
        "top_nodes": enriched[:top_n],
    }


def rank_uniques_for_slot(
    client: PoB2Client,
    conn: sqlite3.Connection,
    build_id: str,
    slot_name: str,
    synergy_query: str | None = None,
    objective: str = "balanced",
    top_n: int = 10,
    max_candidates: int = 35,
) -> dict[str, Any]:
    """Rank unique items valid for an equipment slot using live PoB2 calculations."""
    objective = _checked_objective(objective, ("balanced", "dps", "combined_dps", "ehp"))
    slot_norm = slot_name.strip()
    db_slot_filter = slot_norm.replace(" 2", " 1") if slot_norm in ("Ring 2", "Flask 2", "Charm 2", "Charm 3") else slot_norm
    if slot_norm == "Weapon 1 Swap":
        db_slot_filter = "Weapon 1"
    elif slot_norm == "Weapon 2 Swap":
        db_slot_filter = "Weapon 2"

    # For weapon slots, infer equipped weapon type or main skill's weapon_types
    weapon_class_filter: set[str] = set()
    if db_slot_filter in ("Weapon 1", "Weapon 2"):
        st_resp = client.call("get_stats", build_id=build_id)
        eq = st_resp["stats"].get("equipment", {})
        cur_item = eq.get(slot_norm) or eq.get(db_slot_filter)
        if cur_item and cur_item.get("type"):
            worn = cur_item["type"]
            weapon_class_filter.update(c.lower() for c in (item_classes.SHIELDS if item_classes.is_shield(worn) else (worn,)))
        main_sk = st_resp["stats"].get("offense", {}).get("main_skill_name")
        if main_sk and db_slot_filter == "Weapon 1":
            grow = conn.execute(
                "SELECT weapon_types FROM gems WHERE LOWER(name) = ? LIMIT 1",
                (main_sk.lower(),),
            ).fetchone()
            if grow and grow["weapon_types"]:
                for wt in grow["weapon_types"].split(", "):
                    if wt.strip():
                        weapon_class_filter.add(wt.strip().lower())

    chosen: dict[str, dict[str, Any]] = {}
    if synergy_query:
        syn = find_synergies(conn, synergy_query, entity_types=["unique"], limit=40)
        for s in syn.get("synergies", []):
            row = conn.execute("SELECT name, base_type, item_class, slot, mods_text, raw_text FROM uniques WHERE LOWER(name) = ? LIMIT 1", (s["name"].lower(),)).fetchone()
            if not row:
                continue
            if weapon_class_filter and row["item_class"].lower() not in weapon_class_filter:
                continue
            if db_slot_filter.lower() in row["slot"].lower() or db_slot_filter.lower() in row["raw_text"][:200].lower():
                chosen[row["name"]] = dict(row)

    # Fill remaining candidates from DB uniques matching slot (and weapon class if known)
    slot_rows = conn.execute(
        "SELECT name, base_type, item_class, slot, mods_text, raw_text FROM uniques WHERE LOWER(slot) LIKE ? ORDER BY name",
        (f"%{db_slot_filter.lower()}%",),
    ).fetchall()
    if weapon_class_filter:
        matching_w = [r for r in slot_rows if r["item_class"].lower() in weapon_class_filter]
        if matching_w:
            slot_rows = matching_w + [r for r in slot_rows if r["item_class"].lower() not in weapon_class_filter]
    for r in slot_rows:
        if len(chosen) >= max_candidates:
            break
        if r["name"] not in chosen:
            chosen[r["name"]] = dict(r)

    cands = [{"name": u["name"], "raw_text": u["raw_text"]} for u in list(chosen.values())[:max_candidates]]
    if not cands:
        return {"build_id": build_id, "slot_name": slot_name, "candidates_tested": 0, "top_uniques": []}

    eval_res = client.call(
        "eval_uniques",
        build_id=build_id,
        slot_name=slot_name,
        candidates=cands,
    )
    base = eval_res.get("baseline", {})
    base_dps = max(1.0, float(base.get("combined_dps") or 1.0))
    base_ehp = max(1.0, float(base.get("total_ehp") or 1.0))

    obj = objective.lower()
    ranked: list[dict[str, Any]] = []
    unmet_re = re.compile(r"Unmet (\w+): \d+ / (\d+)")
    # What the build already needs and lacks: a unique asking no more than that is no harder to wear than what is there.
    already = {m.group(1): int(m.group(2)) for w in base.get("warnings") or [] if (m := unmet_re.search(w))}
    for r in eval_res.get("results", []):
        # A unique whose own requirement the character cannot meet does nothing in game until the attributes are there.
        # Only the unique's own requirement counts: the warning names it with its slot, e.g. "Mjolner, Torment Club (Weapon 1)".
        unmet = [w for w in r.get("warnings") or [] if (m := unmet_re.search(w)) and f"({slot_name})" in w and int(m.group(2)) > already.get(m.group(1), 0)]
        if unmet:
            r = {**r, "cannot_wear_yet": unmet}
        # Damage the main skill can keep up with its mana, as gear and passives are ranked; the raw delta stays in the row.
        kept = r.get("delta_kept_up_dps")
        kept_base = float(base.get("kept_up_dps") or 0) or base_dps
        pct_dps = 100.0 * float(kept) / kept_base if kept is not None else float(r.get("pct_combined_dps", 0.0))
        pct_ehp = (float(r.get("delta_ehp", 0.0)) / base_ehp) * 100.0
        if obj in ("dps", "combined_dps"):
            score = float(kept if kept is not None else r.get("delta_combined_dps", 0.0))
        elif obj == "ehp":
            score = float(r.get("delta_ehp", 0.0))
        else:
            score = pct_dps + 0.6 * pct_ehp + (15.0 if r.get("delta_spirit", 0) > 0 else 0.0)
        short_name = r["name"].split(",")[0].strip()
        u_info = chosen.get(r["name"]) or chosen.get(short_name) or {}
        mods_preview = [m for m in str(u_info.get("mods_text", "")).splitlines() if m][:6]
        ranked.append(
            {
                **r,
                "pct_ehp": round(pct_ehp, 2),
                "score": round(score, 2),
                "mods_preview": mods_preview,
            }
        )

    ranked.sort(key=lambda x: (bool(x.get("cannot_wear_yet")), -x["score"]))
    return {
        "build_id": build_id,
        "slot_name": slot_name,
        **({"note": "Uniques with cannot_wear_yet come last: they need more of an attribute than the build has, so their gain is not real yet."}
           if any(x.get("cannot_wear_yet") for x in ranked) else {}),
        "objective": objective,
        "baseline": base,
        "candidates_tested": len(ranked),
        "top_uniques": ranked[:top_n],
    }
