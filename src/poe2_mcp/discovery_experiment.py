"""Two-factor experiments on a live PoB2 build: baseline vs A vs B vs both.

Each variant runs on its own throwaway clone of the build, so no factor can leak into another and the player's build is
never changed. Every clone is deleted again, also when a factor fails part-way.

Only a closed set of practical changes is allowed (see ``factor_schema``): add a real support to the main skill, wear a
unique or a given item, allocate passives, or set Config tab inputs PoB2 offers. Nothing here calls arbitrary worker
actions, and nothing here is a game test: every number is PoB2's calculation for this build under these conditions.
The interaction is reported only when all four variants measured cleanly on the same main skill and conditions.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from poe2_mcp import damage_coverage, db, feel_audit, gearing, guide_preflight, optimizer, profiles, progression_validation

# The only worker actions an experiment may use. Mutating ones may only touch clones this experiment created.
_READ_ACTIONS = frozenset({"get_stats", "audit_unparsed_mods", "config_options"})
_MUTATING_ACTIONS = frozenset({"set_skill_group", "equip_item", "modify_passives", "set_config"})
_SESSION_ACTIONS = frozenset({"clone_build", "delete_session"})
ALLOWED_ACTIONS = _READ_ACTIONS | _MUTATING_ACTIONS | _SESSION_ACTIONS

_GEM_KEYS = ("name", "gem_id", "variant_id", "level", "quality", "count", "enabled", "stat_set_index", "skill_part", "stage_count")

FACTOR_KINDS: dict[str, dict[str, Any]] = {
    "support": {
        "required": {"name": str},
        "optional": {"replace": str},
        "description": "Add a real support gem to the main skill's group. `replace` names a support already in that group to swap out "
        "(needed when all supports sockets are full).",
        "example": {"kind": "support", "name": "Brutality I"},
    },
    "unique": {
        "required": {"name": str},
        "optional": {"slot": str},
        "description": "Wear a unique by its exact name, in its usual slot unless `slot` is given (e.g. 'Ring 2', 'Weapon 2').",
        "example": {"kind": "unique", "name": "Brain Rattler"},
    },
    "item": {
        "required": {"raw_text": str, "slot": str},
        "optional": {"simulation_only": bool},
        "description": "Wear an item given as raw item text in `slot`. Items with impossible rolls are refused unless "
        "`simulation_only` is true, and then every result says so.",
        "example": {"kind": "item", "slot": "Gloves", "raw_text": "Rarity: Rare\nGrim Grip\nRiveted Mitts\n+80 to maximum Life"},
    },
    "passives": {
        "required": {"nodes": list},
        "optional": {"choices": dict},
        "description": "Allocate passives by exact name or node id. PoB2 takes the shortest path from the allocated tree, so travel "
        "nodes on the way are part of the factor and their points are reported. `choices` picks an option of a passive that offers several.",
        "example": {"kind": "passives", "nodes": ["Heavy Blade"]},
    },
    "config": {
        "required": {"config": dict},
        "optional": {},
        "description": "Set Config tab inputs PoB2 offers (unknown names or values are refused), e.g. a condition the build keeps up. "
        "The uplift only exists in play when the condition really holds.",
        "example": {"kind": "config", "config": {"buffOnslaught": True}},
    },
}

CLAIM_SCOPE = (
    "PoB2 calculations for this build under the conditions below. Nothing here is verified in game, and no number may be "
    "carried over to another build, level, item or condition without measuring it again."
)


def factor_schema() -> dict[str, Any]:
    """JSON Schema for one factor, with a description and an example for each kind."""
    variants = []
    for kind, spec in FACTOR_KINDS.items():
        props: dict[str, Any] = {"kind": {"const": kind}}
        for key, typ in {**spec["required"], **spec["optional"]}.items():
            props[key] = {"type": {str: "string", bool: "boolean", list: "array", dict: "object"}[typ]}
        if kind == "passives":
            props["nodes"] = {"type": "array", "minItems": 1, "items": {"type": ["string", "integer"]}}
        if kind == "config":
            props["config"] = {"type": "object", "minProperties": 1}
        variants.append(
            {
                "title": kind,
                "type": "object",
                "description": spec["description"],
                "properties": props,
                "required": ["kind", *spec["required"]],
                "additionalProperties": False,
                "examples": [spec["example"]],
            }
        )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Discovery experiment factor",
        "description": "One change to test. factor_a and factor_b must be different changes that do not overwrite each other "
        "(not the same support, gear slot or config input).",
        "oneOf": variants,
    }


# ---------------------------------------------------------------------------
# Factor validation (no worker calls)
# ---------------------------------------------------------------------------


def validate_factor(factor: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """The factor with clean values, or None and the reasons it is refused."""
    if not isinstance(factor, dict):
        return None, ["A factor must be an object with a `kind`."]
    kind = factor.get("kind")
    spec = FACTOR_KINDS.get(kind) if isinstance(kind, str) else None
    if spec is None:
        return None, [f"Unknown factor kind {kind!r}. Use one of: {', '.join(FACTOR_KINDS)}."]
    problems: list[str] = []
    allowed = {"kind", *spec["required"], *spec["optional"]}
    if extra := sorted(set(factor) - allowed):
        problems.append(f"Unknown key(s) for a {kind} factor: {', '.join(extra)}. Allowed: {', '.join(sorted(allowed))}.")
    out: dict[str, Any] = {"kind": kind}
    for key, typ in {**spec["required"], **spec["optional"]}.items():
        if key not in factor:
            if key in spec["required"]:
                problems.append(f"A {kind} factor needs `{key}`.")
            continue
        value = factor[key]
        if typ is bool and not isinstance(value, bool) or typ is not bool and not isinstance(value, typ):
            problems.append(f"`{key}` of a {kind} factor must be a {typ.__name__}.")
            continue
        if typ is str:
            value = value.strip()
            if not value:
                problems.append(f"`{key}` of a {kind} factor is empty.")
                continue
        out[key] = value
    if kind == "passives" and isinstance(out.get("nodes"), list):
        nodes = out["nodes"]
        if not nodes or not all(isinstance(n, (str, int)) and not isinstance(n, bool) and str(n).strip() for n in nodes):
            problems.append("`nodes` must be a non-empty list of passive names or node ids.")
        else:
            out["nodes"] = [n.strip() if isinstance(n, str) else n for n in nodes]
    if kind == "config" and isinstance(out.get("config"), dict) and not out["config"]:
        problems.append("`config` must set at least one input.")
    if kind == "item" and "raw_text" in out:
        check = guide_preflight.validate_raw_item(out["raw_text"])
        if check["obtainable"] is False and not out.get("simulation_only"):
            errors = [f.get("message") for f in check["findings"] if f.get("severity") == "error"]
            problems.append("The item cannot exist in the game: " + " ".join(str(e) for e in errors) + " Pass simulation_only=true to test it anyway.")
        out["_item_check"] = {"checked": check["checked"], "obtainable": check["obtainable"]}
    return (None, problems) if problems else (out, [])


def _resolve_static(factor: dict[str, Any], conn: sqlite3.Connection) -> list[str]:
    """Look names up in the local game data. Fills canonical names and default slots; returns refusals."""
    kind = factor["kind"]
    if kind == "support":
        for key in ("name", "replace"):
            if key not in factor:
                continue
            row = conn.execute(
                "SELECT name, availability FROM gems WHERE LOWER(name) = ? AND gem_type = 'Support' "
                "ORDER BY availability = 'retired_or_unavailable' LIMIT 1",
                (factor[key].lower(),),
            ).fetchone()
            if row is None:
                return [f"'{factor[key]}' is not a support gem in the current game data."]
            if key == "name" and row["availability"] in ("retired_or_unavailable", "granted_only"):
                return [f"'{row['name']}' is no longer in the current game, so it is not tested."]
            factor[key] = row["name"]
    elif kind == "unique":
        u = db.get_unique_by_name(conn, factor["name"])
        if not u or u["name"].lower() != factor["name"].lower():
            close = f" Did you mean '{u['name']}'?" if u else ""
            return [f"No unique is named exactly '{factor['name']}'.{close}"]
        factor["name"] = u["name"]
        factor.setdefault("slot", u["slot"])
        if factor["slot"] == "Charm":
            factor["slot"] = "Charm 1"
    return []


def _slot_key(slot: str) -> str:
    return " ".join(slot.lower().split())


def _conflicts(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    """Why A and B are not two separate changes (the 'both' build would not contain both)."""
    public = lambda f: {k: v for k, v in f.items() if not k.startswith("_")}  # noqa: E731
    if public(a) == public(b):
        return ["factor_a and factor_b are the same change."]
    gear = ("unique", "item")
    if a["kind"] in gear and b["kind"] in gear and _slot_key(a.get("slot", "")) == _slot_key(b.get("slot", "")):
        return [f"Both factors put an item in {a['slot']}, so the second would replace the first."]
    if a["kind"] == b["kind"] == "support":
        names_a = {a["name"].lower(), a.get("replace", "").lower()} - {""}
        names_b = {b["name"].lower(), b.get("replace", "").lower()} - {""}
        if names_a & names_b:
            return ["Both support factors add or replace the same gem, so they cannot both apply."]
    if a["kind"] == b["kind"] == "config" and (shared := sorted(set(a["config"]) & set(b["config"]))):
        return [f"Both factors set {', '.join(shared)}, so the second would overwrite the first."]
    return []


# ---------------------------------------------------------------------------
# Guarded worker access
# ---------------------------------------------------------------------------


class _Guard:
    """Lets the experiment use only ALLOWED_ACTIONS, and change only the clones it made."""

    def __init__(self, client: Any, source_id: str) -> None:
        self._client = client
        self.source_id = source_id
        self.created: list[str] = []
        self.deleted: list[str] = []

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        if action not in ALLOWED_ACTIONS:
            raise PermissionError(f"Worker action '{action}' is not allowed in an experiment.")
        if action in _MUTATING_ACTIONS and params.get("build_id") not in self.created:
            raise PermissionError(f"An experiment may only change its own clones, not '{params.get('build_id')}'.")
        if action == "delete_session" and params.get("build_id") not in self.created:
            raise PermissionError("An experiment may only delete its own clones.")
        if action == "clone_build" and params.get("source_build_id") != self.source_id:
            raise PermissionError("An experiment may only clone the build it was given.")
        res = self._client.call(action, **params)
        if action == "clone_build":
            new_id = res.get("build_id")
            if not isinstance(new_id, str) or not new_id or new_id == self.source_id or new_id in self.created:
                raise RuntimeError("Worker did not return a distinct experiment clone.")
            self.created.append(new_id)
        return res

    def cleanup(self) -> dict[str, Any]:
        failed: list[dict[str, str]] = []
        for bid in list(self.created):
            if bid in self.deleted:
                continue
            try:
                self._client.call("delete_session", build_id=bid)
                self.deleted.append(bid)
            except Exception as exc:  # keep deleting the others
                failed.append({"build_id": bid, "error": f"{type(exc).__name__}: {exc}"})
        return {"clones_created": len(self.created), "clones_deleted": len(self.deleted), "not_deleted": failed}


# ---------------------------------------------------------------------------
# Applying factors to a clone
# ---------------------------------------------------------------------------


def _main_group(stats: dict[str, Any]) -> dict[str, Any] | None:
    return next((g for g in stats.get("skills") or [] if g.get("is_main")), None)


def _wears_unique(worn: Any, name: str) -> bool:
    """Whether the item in a slot is this very unique: the same title (PoB2 names it "Title, Base") and Unique rarity.
    A title that only contains the name ("Guiding Palm of the Heart" for "Guiding Palm") is another unique."""
    if not worn:
        return False
    if isinstance(worn, dict):
        if str(worn.get("rarity") or "UNIQUE").upper() != "UNIQUE":
            return False
        title, base = str(worn.get("name") or ""), str(worn.get("base_name") or "")
    else:
        title, base = str(worn), ""
    if base and title.endswith(f", {base}"):
        titles = {title[: -len(base) - 2]}
    else:
        titles = {title, title.rsplit(", ", 1)[0]}
    return name.strip().casefold() in {t.strip().casefold() for t in titles}


def _apply(guard: _Guard, bid: str, factor: dict[str, Any], conn: sqlite3.Connection) -> dict[str, Any]:
    """Apply one factor. Returns what was done and any blocking problems (the measurement is not valid then)."""
    kind = factor["kind"]
    done: dict[str, Any] = {"kind": kind, "blocking": [], "caveats": []}
    if kind == "support":
        stats = guard.call("get_stats", build_id=bid)["stats"]
        group = _main_group(stats)
        if group is None:
            done["blocking"].append("The build has no main skill to support.")
            return done
        gems = [{k: g[k] for k in _GEM_KEYS if g.get(k) is not None} for g in group.get("gems") or []]
        names = [str(g.get("name") or "").lower() for g in gems]
        if factor["name"].lower() in names:
            done["blocking"].append(f"{factor['name']} is already in the main skill's group, so this factor changes nothing.")
            return done
        if "replace" in factor:
            if factor["replace"].lower() not in names[1:]:
                done["blocking"].append(f"{factor['replace']} is not a support of the main skill, so it cannot be replaced.")
                return done
            gems = [g for g in gems if str(g.get("name") or "").lower() != factor["replace"].lower()]
        supports = [g for g in group.get("gems") or [] if g.get("support")]
        if len(supports) - ("replace" in factor) >= optimizer.MAX_SUPPORTS_PER_SKILL:
            done["blocking"].append(
                f"All {optimizer.MAX_SUPPORTS_PER_SKILL} support sockets of the main skill are full. Name a support to swap out with `replace`."
            )
            return done
        res = guard.call(
            "set_skill_group", build_id=bid, group_index=group["index"], gems=[*gems, {"name": factor["name"]}],
            label=group.get("label") or "", set_as_main=True, include_in_full_dps=bool(group.get("include_in_full_dps")),
            main_active_skill=group.get("main_active_skill") or 1,
        )  # fmt: skip
        after = _main_group(res["stats"]) or {}
        added = next((g for g in after.get("gems") or [] if str(g.get("name") or "").lower() == factor["name"].lower()), None)
        if added is None:
            done["blocking"].append(f"PoB2 did not keep {factor['name']} in the main skill's group.")
        elif added.get("err"):
            done["blocking"].append(f"PoB2 reports an error for {factor['name']}: {added['err']}.")
        elif added.get("not_applied"):
            mate = optimizer.family_blocked(conn, factor["name"], after.get("gems") or [])
            why = f" It is the same kind of support as {mate}, and only one of a kind works." if mate else " It does not fit this skill."
            done["blocking"].append(f"{factor['name']} does not support the main skill in PoB2.{why}")
        if "replace" in factor:
            done["replaced_support"] = factor["replace"]
    elif kind in ("unique", "item"):
        raw = factor.get("raw_text")
        if kind == "unique":
            u = db.get_unique_by_name(conn, factor["name"])
            raw = u["raw_text"] if u else None
            if not raw:
                done["blocking"].append(f"No item text for {factor['name']}.")
                return done
            worn = (guard.call("get_stats", build_id=bid)["stats"].get("equipment") or {}).get(factor["slot"])
            if _wears_unique(worn, factor["name"]):
                # A draft made with discovery_factors already wears it: equipping it again measures nothing.
                done["blocking"].append(
                    f"{factor['name']} is already worn in {factor['slot']}, so this factor changes nothing. "
                    f"Test it on a copy without it (put the item it replaced back), or test another factor."
                )
                return done
        elif factor.get("_item_check", {}).get("obtainable") is False:
            done["caveats"].append("simulation_only: this item has rolls the game cannot make. It is not a shopping target.")
        elif factor.get("_item_check", {}).get("checked") is False:
            done["caveats"].append("The item check did not run, so the item's rolls are unverified.")
        res = guard.call("equip_item", build_id=bid, raw_text=raw, slot_name=factor["slot"])
        st = res["stats"]
        done["equipped_slot"] = st.get("equipped_slot")
        if old := st.get("replaced_item"):
            done["replaced_item"] = old
        if _slot_key(str(st.get("equipped_slot") or "")) != _slot_key(factor["slot"]):
            done["blocking"].append(f"PoB2 put the item in {st.get('equipped_slot')!r}, not {factor['slot']!r}.")
    elif kind == "passives":
        before = guard.call("get_stats", build_id=bid)["stats"]
        char = before.get("character") or {}
        try:
            ids = db.resolve_passive_ids(conn, factor["nodes"], class_name=char.get("class_name"))
            choices = {str(db.resolve_passive_ids(conn, [n], class_name=char.get("class_name"))[0]): pick for n, pick in (factor.get("choices") or {}).items()}
        except Exception as exc:
            done["blocking"].append(f"Passives not found: {exc}")
            return done
        had = {int(n) for n in char.get("allocated_node_ids") or []}
        if ids and set(ids) <= had and not choices:
            # A draft made with discovery_factors already has them: the baseline and the variant would be the same build.
            done["blocking"].append("No passive point was spent: every requested passive is already allocated in the baseline, so this factor changes nothing. "
                                    "Test it on a copy with those passives removed, or test another factor.")
            return done
        if already := sorted(set(ids) & had):
            done["caveats"].append(f"{len(already)} of the requested passives are already allocated in the baseline, so the uplift is only "
                                   "for the rest, not for the whole factor.")
        res = guard.call("modify_passives", build_id=bid, alloc_ids=ids, dealloc_ids=[], attr_switches={}, weapon_set=0, passive_choices=choices)
        after = res["stats"].get("character") or {}
        allocated = {int(n) for n in after.get("allocated_node_ids") or []}
        if missing := (set(ids) - allocated):
            done["blocking"].append(f"PoB2 did not allocate requested nodes {sorted(missing)}.")
        applied_choices = res["stats"].get("applied_passive_choices") or {}
        for node_id, requested in choices.items():
            if not isinstance(applied_choices, dict) or applied_choices.get(node_id) != requested:
                done["blocking"].append(f"PoB2 did not apply the requested choice on node {node_id}.")
        spent = {k: int(after.get(f"{k}_points_used") or 0) - int(char.get(f"{k}_points_used") or 0) for k in ("passive", "ascendancy")}
        done["points_spent"] = spent
        if not any(spent.values()):
            done["blocking"].append("No passive point was spent: the passives are already allocated or cannot be reached.")
        # Point budgets are checked on every measured variant as a whole (see _feasibility), not per factor.
    elif kind == "config":
        guard.call("set_config", build_id=bid, config=dict(factor["config"]))
        done["conditions_changed"] = sorted(factor["config"])
    return done


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------


def _metric_value(offense: dict[str, Any], metric: str) -> float:
    if metric == "hit_plus_dot_dps":
        return float(offense.get("total_dps") or 0) + float(offense.get("total_dot_dps") or 0)
    return float(offense.get(metric) or 0)


def _issue_keys(audit: dict[str, Any]) -> set[tuple[str, str, str, str]]:
    """Every line PoB2 did not (fully) use, as (where, source, line, status)."""
    keys: set[tuple[str, str, str, str]] = set()
    for item in audit.get("items") or []:
        keys.add(("item", str(item.get("item_name") or item.get("slot") or ""), str(item.get("line") or ""), str(item.get("status") or "")))
    for p in audit.get("passives") or []:
        keys.add(("passive", str(p.get("name") or p.get("node_name") or ""), str(p.get("line") or ""), str(p.get("status") or "")))
    for g in audit.get("gems") or []:
        keys.add(("gem", str(g.get("gem_name") or ""), str(g.get("line") or ""), str(g.get("status") or "")))
    for block in audit.get("custom_mod_blocks") or []:
        for line in block.get("unparsed_lines") or []:
            keys.add(("custom", str(block.get("title") or ""), str(line.get("line") if isinstance(line, dict) else line), "unparsed"))
    return keys


_ATTRIBUTE_NAMES = {"str": "Strength", "dex": "Dexterity", "int": "Intelligence"}
_TO_WEAPON_SET_RE = re.compile(r"(\d+) Passive Skill Points? become Weapon Set Skill Points?", re.I)


def _legacy_point_modifiers(stats: dict[str, Any], conn: sqlite3.Connection) -> tuple[int, int]:
    """Estimate extra points and conversions separately when the native count is unavailable."""
    ids = sorted({int(n) for n in (stats.get("character") or {}).get("allocated_node_ids") or []})
    extra = converted = 0
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        rows = conn.execute(f"SELECT stats_text FROM passives WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        for (text,) in rows:
            extra += max(map(int, progression_validation._EXTRA_POINTS_RE.findall(text or "")), default=0)
            converted += max(map(int, _TO_WEAPON_SET_RE.findall(text or "")), default=0)
    for item in (stats.get("equipment") or {}).values():
        if isinstance(item, dict):
            for line in item.get("mods") or []:
                extra += sum(map(int, progression_validation._EXTRA_POINTS_RE.findall(str(line))))
                converted += sum(map(int, _TO_WEAPON_SET_RE.findall(str(line))))
    return extra, converted


def _feasibility(stats: dict[str, Any], audit: dict[str, Any], conn: sqlite3.Connection) -> tuple[dict[str, Any], list[str]]:
    """What the game would not allow in this variant, from the worker's own fields. Returns (summary, impossible).

    ``impossible`` lists point totals no character can have: such a variant is not compared. Everything else in
    ``issues`` (unmet attributes, negative Spirit, totals only weapon-set sharing can explain) leaves a bare prototype
    measurement. ``timing`` holds totals that are possible at this level but more than a character usually has by then.
    """
    char, dfn, attrs = stats.get("character") or {}, stats.get("defense") or {}, stats.get("attributes") or {}
    issues: list[str] = []
    impossible: list[str] = []
    timing: list[str] = []
    corrections: list[str] = []
    codes: list[str] = []
    level = int(char.get("level") or 0)

    counts = (audit.get("build_context") or {}).get("passive_allocation") or {}
    passive: dict[str, Any] | None = None
    if level >= 1 and char.get("passive_points_used") is not None:
        used = int(counts.get("used", char["passive_points_used"]))
        extra, converted = (int(counts["extra"]), 0) if counts else _legacy_point_modifiers(stats, conn)
        cap = progression_validation.most_passive_points(level) + extra
        usual = progression_validation.usual_passive_points(level) + extra
        quest_total = progression_validation.most_passive_points(level) - (level - 1)
        if counts:
            # The active worker uses PoB's complete tree, including nodes with no audit warnings.
            sizes = counts["weapon_sets"]
            shared_seen = allowance = sum(sizes) - max(sizes)
            set_limit = counts["weapon_set_limit"]
            if sizes[2] > 0 and not counts.get("third_set_unlocked"):
                if counts.get("third_set_unlocked") is False:
                    msg = "Points are allocated to weapon set 3 without the additional weapon set unlock."
                    codes.append("third_weapon_set_locked")
                    impossible.append(msg)
                else:
                    msg = "The worker could not verify the unlock for weapon set 3."
                    codes.append("third_weapon_set_unverified")
                issues.append(msg)
                corrections.append("Unlock the additional weapon set or remove the points allocated to set 3.")
            if max(sizes) > set_limit:
                codes.append("weapon_set_points_impossible")
                msg = f"The fullest weapon set uses {max(sizes)} points, exceeding its limit of {set_limit}."
                fix = f"Reduce each weapon set to at most {set_limit} points."
                impossible.append(f"{msg} {fix}")
                issues.append(msg)
                corrections.append(fix)
        else:
            # A legacy worker may expose only a subset of allocated nodes in its modifier audit.
            sets: dict[int, set[int]] = {}
            for row in audit.get("passives") or []:
                if int(row.get("weapon_set") or 0) > 0 and row.get("node_id") is not None:
                    sets.setdefault(int(row["weapon_set"]), set()).add(int(row["node_id"]))
            sizes = [len(nodes) for nodes in sets.values()] or [0]
            shared_seen = sum(sizes) - max(sizes)
            # Without full allocation data we cannot exclude a third set sharing the same pool.
            legacy_limit = quest_total + converted
            allowance = max(shared_seen, 2 * min(cap, legacy_limit))
        over_any_reading = used - allowance - cap
        over_seen = used - shared_seen - cap
        passive = {
            "used": used, "most_possible": cap, "usual_by_level": usual, "extra_from_items_and_passives": extra,
            "weapon_set_nodes_seen": sum(sizes), "weapon_set_sharing_allowance": allowance,
        }  # fmt: skip
        if counts:
            passive.update(points_charged=used - shared_seen, weapon_sets=sizes, weapon_set_limit=set_limit,
                           third_set_unlocked=counts.get("third_set_unlocked"))
        if over_any_reading > 0:
            passive["status"] = "impossible"
            codes.append("passive_points_impossible")
            msg = (f"After weapon-set sharing, {used - allowance} passive points are required. "
                   f"A level {level} character can have at most {cap} ({level - 1} from levels, "
                   f"{quest_total} from quests, {extra} from items and passives).")
            fix = f"Remove at least {over_any_reading} passive points, or raise the character level, before comparing this variant."
            impossible.append(f"{msg} {fix}")
            issues.append(msg)
            corrections.append(fix)
        elif over_seen > 0:
            passive["status"] = "only_with_weapon_set_sharing"
            codes.append("passive_points_need_weapon_sets")
            issues.append(f"{used} passive points are allocated, {over_seen} more than the {cap} a level {level} character can have, "
                          "unless weapon-set passives share enough points. Full weapon-set data is unavailable.")
            corrections.append(f"Verify at least {over_seen} shared points and any third set unlock, or reduce spending.")
        elif used - shared_seen > usual:
            passive["status"] = "possible_with_quests_ahead_of_level"
            timing.append(f"{used - shared_seen} passive points are spent; a level {level} character usually has about {usual} "
                          f"(at most {cap} with every campaign quest done).")
        else:
            passive["status"] = "ok"
        if impossible:
            passive["status"] = "impossible"
        elif "third_weapon_set_unverified" in codes:
            passive["status"] = "third_weapon_set_unverified"

    asc_info: dict[str, Any] | None = None
    if char.get("ascendancy_points_used") is not None:
        asc = int(counts.get("ascendancy", char["ascendancy_points_used"]))
        usual_asc = gearing._ascendancy_points(level) if level else None
        asc_info = {"used": asc, "most_possible": optimizer.MAX_ASCENDANCY_POINTS, "usual_by_level": usual_asc}
        if asc > optimizer.MAX_ASCENDANCY_POINTS:
            asc_info["status"] = "impossible"
            codes.append("ascendancy_points_impossible")
            msg = f"{asc} ascendancy points are allocated, but a character gets {optimizer.MAX_ASCENDANCY_POINTS} at most."
            fix = f"Remove {asc - optimizer.MAX_ASCENDANCY_POINTS} ascendancy passives, including the small ones that connect them."
            impossible.append(f"{msg} {fix}")
            issues.append(msg)
            corrections.append(fix)
        elif usual_asc is not None and asc > usual_asc:
            asc_info["status"] = "possible_with_trials_ahead_of_level"
            timing.append(f"{asc} ascendancy points are spent; a level {level} character usually has {usual_asc} from the trials done by then.")
        else:
            asc_info["status"] = "ok"

        if counts:
            secondary = counts["secondary_ascendancy"]
            asc_info["secondary_used"] = secondary
            if secondary > optimizer.MAX_ASCENDANCY_POINTS:
                codes.append("secondary_ascendancy_points_impossible")
                asc_info["status"] = "impossible"
                msg = f"{secondary} secondary ascendancy points are allocated."
                fix = f"Reduce secondary ascendancy spending to {optimizer.MAX_ASCENDANCY_POINTS} points."
                impossible.append(f"{msg} {fix}")
                issues.append(msg)
                corrections.append(fix)

    unmet: dict[str, float] = {}
    for key, name in _ATTRIBUTE_NAMES.items():
        if attrs.get(f"req_{key}") is None or attrs.get(key) is None:
            continue
        have, need = float(attrs[key]), float(attrs[f"req_{key}"])
        if need > have:
            unmet[key] = need - have
            codes.append(f"unmet_{name.lower()}")
            issues.append(f"Unmet {name}: {have:g} of the {need:g} the gems or items need.")
            corrections.append(f"Add {need - have:g} {name} (gear or attribute passives) or lower the gem or item that needs it.")

    spirit = dfn.get("spirit_unreserved")
    if spirit is not None and float(spirit) < 0:
        codes.append("negative_spirit")
        issues.append(f"Unreserved Spirit is {float(spirit):g}: more is reserved than the character has.")
        corrections.append(f"Free {-float(spirit):g} Spirit (remove a reservation or add Spirit) before using this setup in game.")

    summary = {
        "issues": issues,
        "impossible": impossible,
        "timing": timing,
        "corrections": corrections,
        "codes": codes,
        "passive_points": passive,
        "ascendancy_points": asc_info,
        "unmet_attributes": unmet,
        "spirit_unreserved": spirit,
    }
    return summary, impossible


def _measure(guard: _Guard, bid: str, metric: str | None, stage_type: str, conn: sqlite3.Connection) -> dict[str, Any]:
    audit = guard.call("audit_unparsed_mods", build_id=bid)
    stats = audit["stats"]
    off, dfn, char = stats.get("offense") or {}, stats.get("defense") or {}, stats.get("character") or {}
    if metric is None:
        metric, _ = feel_audit.select_dps_metric(off)
    raw = _metric_value(off, metric)
    level = float(char.get("level") or 0)
    sustained = feel_audit.sustained_dps_estimate(off, dfn, raw, metric, level)
    group = _main_group(stats) or {}
    main_gem = (group.get("gems") or [{}])[0]
    out: dict[str, Any] = {
        "main_skill": {
            "name": off.get("main_skill_name"),
            "group_index": off.get("main_socket_group"),
            "weapon_set": group.get("effective_weapon_set") or group.get("weapon_set") or 1,
            "stat_set_index": off.get("main_skill_stat_set_index"),
            "stat_set_label": off.get("main_skill_stat_set_label"),
            "skill_part": main_gem.get("skill_part"),
            "enemy": off.get("enemy"),
            "enemy_level": (audit.get("build_context") or {}).get("enemy_level", off.get("enemy_level")),
            "character_level": level,
        },
        "raw_dps": round(raw, 1),
        "sustained_dps": sustained.get("sustained_dps"),
        "sustained": {k: sustained.get(k) for k in ("uptime", "mana_uptime", "life_uptime", "mana_spent_per_s", "mana_back_per_s", "life_spent_per_s", "life_back_per_s")},
        "sustained_summary": sustained.get("summary"),
        "hit_chance": off.get("hit_chance"),
        "hit_limits": {k: dfn.get(f"{k}_max_hit") for k in ("phys", "fire", "cold", "lightning", "chaos")},
        "defense": {k: dfn.get(k) for k in ("life", "energy_shield", "mana", "total_ehp", "spirit_unreserved")},
        "warnings": list(stats.get("warnings") or []),
        "_metric": metric,
        "_raw": raw,
        "_sustained": sustained.get("sustained_dps"),
        "_issues": _issue_keys(audit),
    }
    try:
        feel = feel_audit.audit_build_feel(stats, stage_type=stage_type, conn=conn)
        out["grade"] = {
            "grade": feel.get("grade"),
            "overall_score": feel.get("overall_score"),
            "graded_dps": (feel.get("dps") or {}).get("graded_value"),
            "graded_on": (feel.get("dps") or {}).get("graded_on"),
            "failed_checks": [g["category"] for g in feel.get("gates") or [] if g.get("status") == "FAIL"],
        }
    except Exception as exc:
        out["grade"] = None
        out["grade_error"] = f"{type(exc).__name__}: {exc}"
    coverage = damage_coverage.summarize(audit)
    out["damage_not_counted"] = sorted({g["mechanic"] for g in coverage.get("mechanics") or []})
    out["feasibility"], out["_impossible"] = _feasibility(stats, audit, conn)
    return out


def _uplift(base: float | None, value: float | None) -> dict[str, Any] | None:
    if base is None or value is None:
        return None
    return {"abs": round(value - base, 1), "pct": round((value - base) / base * 100, 2) if base > 0 else None}


def _interaction(b: float, a: float, bb: float, ab: float) -> dict[str, Any]:
    """Compare the measured 'both' with what two separate changes would give if they did not interact."""
    # PoB2 is deterministic; this only absorbs rounding in its own calculation (0.2%, at least 0.05 DPS).
    tol = max(0.05, 0.002 * max(abs(b), abs(a), abs(bb), abs(ab)))
    additive = a + bb - b
    out: dict[str, Any] = {
        "measured_both": round(ab, 1),
        "additive_expected": round(additive, 1),
        "excess_vs_additive": round(ab - additive, 1),
        "tolerance": round(tol, 2),
    }
    if b > 0:
        mult = a * bb / b
        out.update(
            multiplicative_expected=round(mult, 1),
            excess_vs_multiplicative=round(ab - mult, 1),
            excess_vs_multiplicative_pct_of_baseline=round((ab - mult) / b * 100, 2),
            excess_vs_additive_pct_of_baseline=round((ab - additive) / b * 100, 2),
        )
        lo, hi = min(additive, mult), max(additive, mult)
        if abs(ab - mult) <= tol:
            label = "independent_multipliers"
        elif abs(ab - additive) <= tol:
            label = "additive"
        elif ab > hi + tol:
            label = "more_than_independent"
        elif ab < lo - tol:
            label = "less_than_either_expectation"
        else:
            label = "between_additive_and_multiplicative"
    else:
        out["multiplicative_expected"] = None
        out["multiplicative_note"] = "The baseline is 0, so a multiplier has nothing to multiply: only the additive expectation applies."
        label = "additive" if abs(ab - additive) <= tol else ("more_than_additive" if ab > additive else "less_than_additive")
    out["label"] = label
    return out


_FALSIFY_BY_KIND = {
    "support": "Socket {name} into the main skill in game with nothing else changed and compare the skill's DPS on the same target "
    "for the same time; it should change by about {pct}. The PoB2 number is wrong for you if it does not.",
    "unique": "Equip {name} in {slot} in game and compare the skill's tooltip damage before and after; it should change by about {pct}.",
    "item": "Equip the item in {slot} and compare the skill's tooltip damage before and after; it should change by about {pct}.",
    "passives": "Allocate {name} in game (or in PoB2 by hand from the same tree) and compare the tooltip damage; about {pct}.",
    "config": "{name} is a condition, not gear: confirm it really holds in play (watch the buff bar or enemy) before counting its {pct}.",
}


def _factor_label(f: dict[str, Any]) -> str:
    if f["kind"] == "passives":
        return ", ".join(str(n) for n in f["nodes"])
    if f["kind"] == "config":
        return ", ".join(f"{k}={v!r}" for k, v in f["config"].items())
    if f["kind"] == "item":
        return f"the given item in {f['slot']}"
    return str(f.get("name"))


def _falsification(factors: dict[str, dict[str, Any]], uplift: dict[str, Any], interaction: dict[str, Any] | None, unmodelled: list[str], check_order: bool = True) -> list[str]:
    steps = [
        "Re-run this experiment unchanged: PoB2 is deterministic, so any difference beyond rounding means a variant did not apply as reported.",
    ]
    if check_order:
        steps.append("Reverse the order of A and B. A different result requires investigating ordering effects.")
    for key in ("a", "b"):
        f = factors[key]
        raw = (uplift.get(key) or {}).get("raw") or {}
        if not raw:
            steps.append(f"Factor {key.upper()} had no comparable result. Verify that it applies before testing its gain.")
            continue
        pct = f"{raw['pct']:+.1f}%" if raw.get("pct") is not None else f"{raw.get('abs', 0):+,.0f} DPS"
        steps.append(
            f"Factor {key.upper()}: " + _FALSIFY_BY_KIND[f["kind"]].format(name=_factor_label(f), slot=f.get("slot", ""), pct=pct)
        )
    if interaction:
        raw = interaction["raw"]
        exp = raw.get("multiplicative_expected")
        exp_text = (f"{exp:,.1f} (independent multipliers) or {raw['additive_expected']:,.1f} (additive)" if exp is not None
                    else f"{raw['additive_expected']:,.1f} (additive; the baseline is 0)")
        check = ("Measure on the same target: damage with both / damage with A only, and damage with B only / baseline. ")
        if raw["label"] == "independent_multipliers":
            verdict = "If those two ratios differ by more than your test noise, the factors interact in game and this result is falsified."
        elif exp is None:
            check = "Compare the combined gain with the sum of the separate gains on the same target. "
            verdict = ("A difference greater than the test noise disproves additivity." if raw["label"] == "additive"
                       else f"If they match within test noise, the '{raw['label']}' label is falsified.")
        else:
            verdict = f"If those two ratios match within your test noise, the factors do not interact in game and the '{raw['label']}' label is falsified."
        steps.append(f"Interaction: with both applied PoB2 gives {raw['measured_both']:,.1f} against {exp_text}. {check}{verdict}")
    if unmodelled:
        steps.append(f"PoB2 does not count {', '.join(unmodelled)} on at least one variant; test those mechanics separately, since they can reverse the ranking.")
    return steps


def _default_stage(level: float) -> str:
    return feel_audit.resolve_stage_type("campaign" if level <= 60 else "maps", level or 1)


def run_experiment(
    client: Any,
    build_id: str,
    factor_a: dict[str, Any],
    factor_b: dict[str, Any],
    *,
    stage_type: str | None = None,
    check_order: bool = True,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Measure baseline, A, B and A+B on separate clones of ``build_id`` and report uplift and interaction.

    Refusals (bad factors, conflicting factors, config inputs PoB2 ignores) come back as ``ok: false`` before any clone is
    made. ``status`` is ``measured`` only when every variant applied cleanly on the same main skill and conditions;
    otherwise ``partial`` or ``invalid``, and no interaction is reported.
    """
    factors: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for key, raw in (("a", factor_a), ("b", factor_b)):
        f, why = validate_factor(raw)
        problems += [f"factor_{key}: {w}" for w in why]
        if f:
            factors[key] = f
    if problems:
        return {"ok": False, "error": "invalid_factor", "message": " ".join(problems), "schema_hint": "See factor_schema()."}

    own_conn = conn is None
    conn = conn or db.connect_db()
    guard = _Guard(client, build_id)
    try:
        for key, f in factors.items():
            problems += [f"factor_{key}: {w}" for w in _resolve_static(f, conn)]
        if not problems:
            problems += _conflicts(factors["a"], factors["b"])
        configs = [f["config"] for f in factors.values() if f["kind"] == "config"]
        if not problems and configs:
            options = guard.call("config_options", build_id=build_id)["options"]
            problems += [p for c in configs for p in profiles.check_config_inputs(c, options)]
        if problems:
            result = {"ok": False, "error": "invalid_factor", "message": " ".join(problems)}
        else:
            result = _run(guard, build_id, factors, stage_type, check_order, conn)
    finally:
        # Runs on every exit, exceptions included: no clone of this experiment stays behind in the worker.
        cleanup = guard.cleanup()
        if own_conn:
            conn.close()
    result["cleanup"] = cleanup
    if cleanup["not_deleted"]:
        result.setdefault("caveats", []).append("Some clones could not be deleted: " + ", ".join(c["build_id"] for c in cleanup["not_deleted"]))
    return result


def point_budget(stats: dict[str, Any], conn: sqlite3.Connection, audit: dict[str, Any] | None = None) -> dict[str, Any]:
    """Passive and ascendancy point feasibility of one setup, for comparing alternatives outside run_experiment.

    `stats` are get_stats stats and `audit` the audit_unparsed_mods result (its ``build_context.passive_allocation`` gives
    exact weapon-set sharing). ``ok`` is False when no character of that level could have the points spent; such a setup
    must not be compared or recommended. ``passive_points`` and ``ascendancy_points`` are _feasibility's summaries.
    """
    summary, impossible = _feasibility(stats or {}, audit or {}, conn)
    passive = summary.get("passive_points") or {}
    over = None
    if passive.get("used") is not None and passive.get("most_possible") is not None:
        charged = passive.get("points_charged", passive["used"] - passive.get("weapon_set_sharing_allowance", 0))
        over = max(0, int(charged) - int(passive["most_possible"]))
    return {"ok": not impossible, "impossible": impossible, "over_budget_by": over,
            "passive_points": summary.get("passive_points"), "ascendancy_points": summary.get("ascendancy_points"),
            "codes": [c for c in summary.get("codes", []) if "points" in c or "weapon_set" in c]}


def budget_matched(candidate: dict[str, Any], baseline: dict[str, Any], conn: sqlite3.Connection, *,
                   candidate_audit: dict[str, Any] | None = None, baseline_audit: dict[str, Any] | None = None) -> dict[str, Any]:
    """Whether `candidate` stats can be compared with `baseline` stats on passive points (for example armour against a
    99-point baseline). ``comparable`` is False when either setup is impossible at its level, or the candidate spends more
    passive or ascendancy points than the baseline: a gain bought with points the baseline did not have is not a fair win.
    ``reasons`` say why; ``extra_points`` is how many more points the candidate spends (negative when it spends fewer)."""
    cand, base = point_budget(candidate, conn, candidate_audit), point_budget(baseline, conn, baseline_audit)
    reasons = [f"Candidate: {m}" for m in cand["impossible"]] + [f"Baseline: {m}" for m in base["impossible"]]
    extra: dict[str, int | None] = {}
    for key in ("passive_points", "ascendancy_points"):
        left, right = cand.get(key) or {}, base.get(key) or {}
        a = left.get("points_charged", left.get("used"))
        b = right.get("points_charged", right.get("used"))
        extra[key] = None if a is None or b is None else int(a) - int(b)
        if extra[key] is not None and extra[key] > 0:
            label = key.replace("_", " ")
            reasons.append(f"The candidate spends {a} {label}, {extra[key]} more than the baseline's {b}; match the point cost first.")
        elif extra[key] is None:
            reasons.append(f"The {key.replace('_', ' ')} used are unknown for one setup, so the point cost is not matched.")
    return {"comparable": not reasons, "reasons": reasons, "extra_points": extra, "candidate": cand, "baseline": base}


def _run(guard: _Guard, build_id: str, factors: dict[str, dict[str, Any]], stage_type: str | None, check_order: bool, conn: sqlite3.Connection) -> dict[str, Any]:
    plans = {"baseline": [], "a": ["a"], "b": ["b"], "both": ["a", "b"]}
    if check_order:
        plans["both_reversed"] = ["b", "a"]
    variants: dict[str, dict[str, Any]] = {}
    metric: str | None = None
    for name, steps in plans.items():
        v: dict[str, Any] = {"applied": [], "blocking": [], "caveats": []}
        variants[name] = v
        try:
            bid = str(guard.call("clone_build", source_build_id=build_id)["build_id"])
            for key in steps:
                done = _apply(guard, bid, factors[key], conn)
                v["blocking"] += [f"{key.upper()}: {m}" for m in done.pop("blocking")]
                v["caveats"] += [f"{key.upper()}: {m}" for m in done.pop("caveats")]
                v["applied"].append({"factor": key, **done})
                if v["blocking"]:
                    break
            if not v["blocking"]:
                if stage_type is None:
                    level = float((guard.call("get_stats", build_id=bid)["stats"].get("character") or {}).get("level") or 0)
                    stage_type = _default_stage(level)
                v.update(_measure(guard, bid, metric, stage_type, conn))
                metric = metric or v["_metric"]
        except Exception as exc:  # one failing variant must not stop the others or the cleanup
            v["error"] = f"{type(exc).__name__}: {exc}"
            v["blocking"].append(f"The variant failed: {v['error']}")
        if name == "baseline" and v["blocking"]:
            break

    # A variant no character could have is measured for diagnosis only; it is never compared. Checked after every variant
    # has measured, so an impossible baseline still leaves the other variants' numbers to look at.
    for v in variants.values():
        if v.get("_impossible"):
            v["blocking"].append("Impossible point totals: " + " ".join(v["_impossible"]))

    base = variants["baseline"]
    caveats: list[str] = []
    comparability: dict[str, Any] = {}
    if not base["blocking"]:
        for name, v in variants.items():
            if name == "baseline" or v["blocking"]:
                continue
            changed_conditions = {c for a in v["applied"] for c in a.get("conditions_changed") or []}
            diffs = [
                f"{k}: {base['main_skill'][k]!r} -> {v['main_skill'][k]!r}"
                for k in ("name", "weapon_set", "stat_set_index", "stat_set_label", "skill_part", "enemy_level", "character_level")
                if v["main_skill"][k] != base["main_skill"][k]
            ]
            if any(str(c).lower().startswith(("enemylevel", "enemyisboss", "enemytype", "maptier", "monsterlevel")) for c in changed_conditions):
                diffs.append("the factor changes the target or its level")
            if v["main_skill"]["enemy"] != base["main_skill"]["enemy"]:
                diffs.append(f"enemy: {base['main_skill']['enemy']!r} -> {v['main_skill']['enemy']!r}")
            if diffs:
                v["blocking"].append("Not the same main skill or conditions as the baseline (" + "; ".join(diffs) + ").")
            new_lines = sorted(v["_issues"] - base["_issues"])
            if new_lines:
                v["unparsed_or_partial_lines_added"] = [{"where": w, "source": s, "line": l, "status": st} for w, s, l, st in new_lines]
                v["caveats"].append(f"{len(new_lines)} line(s) PoB2 ignores or uses only in part came with this change; the real effect may differ.")
            if new_warn := [w for w in v["warnings"] if w not in base["warnings"]]:
                v["warnings_added"] = new_warn
                v["caveats"].append("New PoB2 warnings: " + " | ".join(new_warn))
            if extra := sorted(set(v["damage_not_counted"]) - set(base["damage_not_counted"])):
                v["caveats"].append(f"PoB2 does not count {', '.join(extra)} brought by this change, so its DPS leaves that out.")
            comparability[name] = {"same_main_skill_and_conditions": not diffs, "conditions_changed_by_factor": sorted(changed_conditions)}

    base_codes = set((base.get("feasibility") or {}).get("codes") or [])
    for name, v in variants.items():
        if (feas := v.get("feasibility")) is None:
            continue
        if name != "baseline":
            feas["new_vs_baseline"] = [c for c in feas["codes"] if c not in base_codes]
        if v["blocking"]:
            v["measurement"] = "diagnostic_only"
        elif feas["issues"]:
            v["measurement"] = "bare_prototype"
            v["caveats"].append("Bare prototype measurement: PoB2 calculated this setup, but the game would not allow it as it stands ("
                                + " ".join(feas["issues"]) + ")")
        else:
            v["measurement"] = "comparable"

    measured = [n for n, v in variants.items() if not v["blocking"]]
    core = ["baseline", "a", "b", "both"]
    status = "invalid" if base["blocking"] else ("measured" if all(n in measured for n in core) else "partial")

    order_check = None
    if check_order and "both_reversed" in variants:
        rev, both = variants["both_reversed"], variants["both"]
        if not rev["blocking"] and not both["blocking"]:
            tol = max(0.05, 0.001 * abs(both["_raw"]))
            same = abs(rev["_raw"] - both["_raw"]) <= tol
            x, y = rev["sustained_dps"], both["sustained_dps"]
            if x is None or y is None:
                same = same and x is y
            else:
                same = same and abs(x - y) <= max(0.1, abs(y) * 0.001)
            order_check = {"a_then_b": both["raw_dps"], "b_then_a": rev["raw_dps"], "consistent": same}
            if not same:
                caveats.append("Applying the factors in the other order gives a different result, so 'both' depends on order and no interaction is reported.")
                status = "partial" if status == "measured" else status
        else:
            order_check = {"consistent": None, "note": "Not checked: a variant did not measure."}
            if status == "measured":
                status = "partial"

    uplift: dict[str, Any] = {}
    if not base["blocking"]:
        for name in ("a", "b", "both"):
            v = variants.get(name) or {}
            if v and not v["blocking"]:
                uplift[name] = {"raw": _uplift(base["_raw"], v["_raw"]), "sustained": _uplift(base["_sustained"], v["_sustained"])}
                if bare := [n for n in ("baseline", name) if variants[n].get("measurement") == "bare_prototype"]:
                    uplift[name]["measurement"] = "bare_prototype"
                    uplift[name]["bare_prototype_variants"] = bare

    interaction = None
    if status == "measured":
        vals = [variants[n] for n in core]
        interaction = {"raw": _interaction(*(v["_raw"] for v in vals))}
        sustained = [v["_sustained"] for v in vals]
        interaction["sustained"] = (
            _interaction(*sustained) if all(s is not None for s in sustained)
            else {"withheld": "PoB2 resources give no sustained figure for at least one variant (minions or damage over time)."}
        )
        if bare := [n for n in core if variants[n].get("measurement") == "bare_prototype"]:
            interaction["measurement"] = "bare_prototype"
            interaction["bare_prototype_variants"] = bare
            caveats.append(f"The interaction is a bare prototype measurement: {', '.join(bare)} would not be allowed in game as measured "
                           "(see feasibility). It shows how PoB2 combines the factors, not a setup to play.")
    else:
        caveats.append("No interaction is reported: it needs all four variants measured on the same main skill and conditions. Nothing is extrapolated.")

    for name, v in variants.items():
        caveats += [f"{name}: {c}" for c in v["caveats"]]
    unmodelled = sorted({m for v in variants.values() for m in v.get("damage_not_counted") or []})
    if unmodelled:
        caveats.append(f"PoB2's DPS leaves out {', '.join(unmodelled)} here; the numbers are for the counted damage only.")
    if any(f["kind"] == "config" for f in factors.values()):
        caveats.append("A config factor changes the assumed conditions, not the build: its uplift is real only while that condition holds.")

    public = {n: {k: val for k, val in v.items() if not k.startswith("_")} for n, v in variants.items()}
    return {
        "ok": True,
        "status": status,
        "claim_scope": CLAIM_SCOPE,
        "build_id": build_id,
        "stage_type": stage_type,
        "metric": {"name": metric, "label": feel_audit._DPS_METRIC_LABELS.get(metric or "", metric)},
        "factors": {k: {kk: vv for kk, vv in f.items() if not kk.startswith("_")} for k, f in factors.items()},
        "variants": public,
        "feasibility": {n: v["feasibility"] for n, v in variants.items() if "feasibility" in v},
        "comparability": comparability,
        "uplift_over_baseline": uplift,
        "interaction": interaction,
        "order_check": order_check,
        "caveats": caveats,
        "falsification": _falsification(factors, uplift, interaction, unmodelled, check_order),
    }
