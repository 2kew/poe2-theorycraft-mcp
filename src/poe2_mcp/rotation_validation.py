"""Check that a guide's damage numbers, conditional mechanics and rotations agree with each other.

`validate_rotations(spec)` is read-only and never raises on guide content, so legacy or partial guides
stay readable. It checks what the guide *claims* against its own saved PoB2 snapshot. It cannot prove that
a claim is true in game: a clean result means "consistent and documented", not "verified".

Optional stage fields (read with `getattr`, so older schemas work):
  damage_profiles   {"ordinary"|"buffed"|"rotation": {dps, skill, variant, enemy, assumptions, method}}
                    `dps` may be None or "unverified" when the number is honestly unknown.
  mechanic_upkeep   [{mechanic, source, action, when}]
  simulation_only   bool
Dict rotation steps may carry `stage` or `stages` (stage ids) to limit a step to those stages.
"""

from __future__ import annotations

import html
import math
import re
import sqlite3
from typing import Any, Iterable, NamedTuple

from poe2_mcp.db import connect_db
from poe2_mcp.guide_preflight import damage_range
from poe2_mcp.pob_codec import decode_pob_code
from poe2_mcp.progression_validation import is_basic_attack
from poe2_mcp.usage_limits import UsageLimit, load_usage_limits

PROFILE_KEYS = ("ordinary", "buffed", "rotation")
UPKEEP_KEYS = ("mechanic", "source", "action", "when")

_PLACEHOLDERS = {"", "-", "?", "...", "tbd", "todo", "tba", "fixme"}
_UNKNOWN_RE = re.compile(
    r"\b(?:unknown|unverified|untested|unmodell?ed|not (?:verified|tested|modell?ed|measured)|"
    r"(?:does not|doesn't|cannot|can't) model|hypothe\w+)\b",
    re.I,
)
_HEDGE_RE = re.compile(r"\b(?:estimat\w+|upper bound|approx\w*|rough\w*)\b", re.I)
_BASIS_RE = re.compile(
    r"\b(?:pob2?|path of building|simulat\w+|combat[ _]loop|in[- ]game|calculat\w+|modell?ed|manual\w*|measured)\b", re.I
)
_SUM_HANDLED_RE = re.compile(r"\b(?:cast time|overlap\w*|uptime|downtime|simulat\w+|combat[ _]loop|time[- ]weighted|because (?:it|this) (?:adds?|includes?|also counts?))\b", re.I)
_SAME_DAMAGE_RE = re.compile(
    r"\bsame (?:as|damage|value|number|dps)\b|\bidentical\b|\bunchanged\b|\bequals? (?:the )?(?:ordinary|buffed)\b"
    r"|\bno (?:damage[- ]?|temporary |active )*(?:buffs?|changing|downtime)\b|\bnothing (?:to buff|changes)\b"
    r"|\b(?:does|do)(?: not|n't) change\b",
    re.I,
)
_AUTOMATIC_RE = re.compile(
    r"\b(?:automatic\w*|passive(?:ly)?|no (?:extra |separate )?(?:button|action|press)\w*|stays? (?:on|up|active)|always (?:on|active)|"
    r"persistent(?:ly)?|reserv(?:es|ed|ation)|permanent(?:ly)?)\b",
    re.I,
)
_VAGUE_ACTION_RE = re.compile(
    r"^(?:keep (?:it |this )?(?:up|active)|maintain(?: it)?|upkeep|as needed|use it|always|yes)[.!]?$", re.I
)
_BOSS_RE = re.compile(r"\b(?:boss|pinnacle|uber|guardian)\w*\b", re.I)
_OPTIONAL_RE = re.compile(r"\boptional(?:ly)?\b", re.I)
_NEGATION_RE = re.compile(
    r"\b(?:no|not|non|without|un|never|excludes?|excluding|excluded|disabled|off|inactive|ignor\w+|neither|nor|zero)\b", re.I
)
_POSITIVE_RE = re.compile(r"\b(?:with|every|each|active|on|assum\w+|but|while|applied|enabled|maintained|always)\b", re.I)

_CAMPAIGN_STAGE_RE = re.compile(r"campaign|level|\bact", re.I)
_ENDGAME_STAGE_RE = re.compile(r"map|endgame|pinnacle|boss|uber", re.I)
_PASSIVE_ROLE_RE = re.compile(r"aura|spirit|persist|passive|reserv|herald", re.I)
_OPTIONAL_ROLE_RE = re.compile(r"move|travel|mobility|optional", re.I)
_UPKEEP_NOTE_RE = re.compile(r"\bkeep\b[^.;]{0,40}\bup\b|\bupkeep\b|100% uptime|\brefresh\b", re.I)
_GRANTED_RE = re.compile(r"\bgrant(?:s|ed)\b|\bcomes? with\b", re.I)  # the warning asks the guide to say this
_NOT_A_GEM_RE = re.compile(r"\b(?:flasks?|charms?|dodge(?: roll)?)\b", re.I)
_STAGE_CUE_RE = re.compile(
    r"\bacts?\s*\d|\b(?:lv|lvl|level)\.?\s*\d|\bonce you\b|\bunlock|\bafter (?:act|level)|"
    r"\b(?:maps?|bosse?s?|pinnacles?|endgame)[ -]only\b|\bonly (?:in|for|on) (?:maps?|bosse?s?|pinnacles?|endgame)\b",
    re.I,
)


class _Family(NamedTuple):
    key: str
    label: str
    text: re.Pattern[str]
    config: re.Pattern[str] | None


def _family(key: str, label: str, text: str, config: str | None = None) -> _Family:
    return _Family(key, label, re.compile(text, re.I), re.compile(config) if config else None)


# Conditions that routinely decide whether a headline number is reachable.
_FAMILIES = (
    _family("infusion", "Elemental Infusion", r"(?<!non-)(?<!un-)\binfus(?:ed|ions?)\b", r"Infusion"),
    _family("power_charge", "Power Charges", r"\bpower charges?\b", r"PowerCharge"),
    _family("frenzy_charge", "Frenzy Charges", r"\bfrenzy charges?\b", r"FrenzyCharge"),
    _family("endurance_charge", "Endurance Charges", r"\bendurance charges?\b", r"EnduranceCharge"),
    _family(
        "recent_kill",
        "Recent kills",
        r"\bkill(?:ed|s|ing)?\b[^.;,]{0,30}\brecent(?:ly)?\b|\brecent(?:ly)?\b[^.;,]{0,12}\bkill(?:s|ed)?\b",
        r"^conditionKilled",
    ),
    _family("shock", "Shock", r"(?<!non-)(?<!un-)\bshock(?:ed|s)?\b", r"EnemyShocked|ShockedEnemy"),
)

# Timed buffs that need a button press. They matter as soon as they are socketed.
_TIMED_BUFFS = (
    _family("blood_sacrifice", "Blood Sacrifice", r"\bblood sacr(?:ifice|ament)\b"),
    _family("sigil_of_power", "Sigil of Power", r"\bsigil of power\b"),
    _family("offering", "Offering", r"\b(?:bone|pain|soul) offering\b"),
    _family("warcry", "Warcry", r"\b(?:infernal|seismic|ancestral|fortifying|exposing) cry\b|\bwarcry\b"),
    _family("charged_staff", "Charged Staff", r"\bcharged staff\b"),
)

# PoB2 inputs that describe the encounter or a steady state, not something the player has to maintain.
_CONFIG_IGNORED_RE = re.compile(
    r"^(?:quest|enemy|resistance)|FullLife|FullEnergyShield|FullMana|Stationary|Moving|AtCloseRange|RareOrUnique|EnemyDistance", re.I
)


class _Mechanic(NamedTuple):
    key: str
    label: str
    text: re.Pattern[str]
    decisive: bool
    evidence: str


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, dict):
        return "; ".join(f"{k}: {_text(v)}" for k, v in value.items())
    if isinstance(value, (list, tuple, set)):
        return "; ".join(t for t in (_text(v) for v in value) if t)
    return str(value).strip()


def _blank(value: Any) -> bool:
    return _text(value).lower() in _PLACEHOLDERS


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _close(a: float, b: float, tolerance: float = 0.01) -> bool:
    return a > 0 and b > 0 and abs(a - b) <= tolerance * max(a, b)


def _asserts(text: str, pattern: re.Pattern[str]) -> bool:
    """True when `text` states `pattern` positively ("no shock, infusions or charges" does not)."""
    for sentence in re.split(r"[.;\n]+|\bbut\b", text, flags=re.I):
        negated = False
        for clause in sentence.split(","):
            if _NEGATION_RE.search(clause):
                negated = True
            elif _POSITIVE_RE.search(clause):
                negated = False
            if not negated and pattern.search(clause):
                return True
    return False


def _config_inputs(pob_code: str) -> dict[str, Any] | None:
    """Enabled inputs of the active PoB2 config set, or None when the code cannot be read offline."""
    if not pob_code or re.match(r"\s*(?:https?://|pobb\.in)", pob_code, re.I):
        return None  # Validation must never fetch a remote build.
    try:
        xml = decode_pob_code(pob_code, allow_remote=False)
    except Exception:
        return None
    if "<PathOfBuilding" not in xml:
        return None
    block = re.search(r"<Config\b([^>]*)>(.*?)</Config>", xml, re.S)
    if not block:
        return {}
    body = block.group(2)
    active = re.search(r'activeConfigSet="([^"]*)"', block.group(1))
    sets = re.findall(r"<ConfigSet\b([^>]*)>(.*?)</ConfigSet>", body, re.S)
    active_id = active.group(1) if active else "1"
    if sets:
        body = sets[0][1]  # PoB falls back to the first set for an invalid ID.
    for attrs, inner in sets:
        if re.search(rf'\bid="{re.escape(active_id)}"', attrs):
            body = inner
            break
    enabled: dict[str, Any] = {}
    for raw in re.findall(r"<Input\b([^>]*?)/?>", body):
        attrs = {k: html.unescape(v) for k, v in re.findall(r'(\w+)="([^"]*)"', raw)}
        name = attrs.get("name", "").strip('"')
        if not name:
            continue
        if attrs.get("boolean") == "true":
            enabled[name] = True
        elif "number" in attrs:
            try:
                number = float(attrs["number"])
            except ValueError:
                continue
            if number > 0:
                enabled[name] = number
    return enabled


def _config_mechanics(inputs: dict[str, Any]) -> list[_Mechanic]:
    found: list[_Mechanic] = []
    for name in inputs:
        if not re.match(r"condition|multiplier|use[A-Z]\w*Charges$", name) or _CONFIG_IGNORED_RE.search(name):
            continue
        evidence = f"PoB2 input `{name}`"
        fam = next((f for f in _FAMILIES if f.config and f.config.search(name)), None)
        if fam:
            found.append(_Mechanic(fam.key, fam.label, fam.text, True, evidence))
            continue
        bare = re.sub(r"^(?:condition|multiplier|use)", "", name)
        words = re.findall(r"[A-Z]?[a-z]+|\d+", bare)
        # Match on the distinctive words so "Blinded" is satisfied by "Blind" and "Buried Blades" by "buried blade".
        stems = [re.escape(re.sub(r"(?:ed|s)$", "", w.lower())) for w in words if w.lower() not in {"enemy", "recently", "in", "presence", "you", "on", "are", "is"}]
        pattern = re.compile(r"\b" + r"\w*\W+(?:\w+\W+){0,2}?".join(stems) if stems else r"(?!)", re.I)
        found.append(_Mechanic(f"config:{name}", " ".join(words) or name, pattern, False, evidence))
    return found


def _active_gem(skill: Any) -> str:
    gems = getattr(skill, "gems", None) or []
    return str(gems[0]).strip() if gems else ""


def _is_persistent(skill: Any) -> bool:
    return float(getattr(skill, "spirit_cost", 0) or 0) > 0 or bool(_PASSIVE_ROLE_RE.search(str(getattr(skill, "role", "") or "")))


def _stage_mechanics(stage: Any, profiles: dict[str, Any], inputs: dict[str, Any] | None) -> list[_Mechanic]:
    found: list[_Mechanic] = []
    variant = _text(_dict(_dict(getattr(stage, "live_stats", None)).get("offense")).get("main_skill_stat_set_label"))
    for fam in _FAMILIES:
        if _asserts(variant, fam.text):
            found.append(_Mechanic(fam.key, fam.label, fam.text, True, f"saved PoB2 skill variant `{variant}`"))
    found.extend(_config_mechanics(inputs or {}))
    for key in ("buffed", "rotation"):
        profile = _dict(profiles.get(key))
        claim = f"{_text(profile.get('variant'))}. {_text(profile.get('assumptions'))}"
        for fam in (*_FAMILIES, *_TIMED_BUFFS):
            if _asserts(claim, fam.text):
                found.append(_Mechanic(fam.key, fam.label, fam.text, True, f"damage_profiles.{key}"))
    for skill in getattr(stage, "skills", None) or []:
        name = _active_gem(skill)
        if not name or _is_persistent(skill):
            continue
        fam = next((f for f in _TIMED_BUFFS if f.text.search(name)), None)
        if fam:
            found.append(_Mechanic(fam.key, name, fam.text, True, "timed buff in this stage's skills"))
        elif _UPKEEP_NOTE_RE.search(str(getattr(skill, "notes", "") or "")):
            pattern = re.compile(rf"\b{re.escape(name)}\b", re.I)
            found.append(_Mechanic(f"skill:{name.lower()}", name, pattern, False, "skill note asks for upkeep"))
    unique: dict[str, _Mechanic] = {}
    for mech in found:
        unique.setdefault(mech.key, mech)
    return list(unique.values())


class _Step(NamedTuple):
    path: str
    skill: str
    text: str
    optional: bool


def _rotation_steps(spec: Any, phase: str, stage: Any | None = None) -> list[_Step]:
    """Normalize a str, list[str], list[dict] or mixed rotation, limited to `stage` when one is given."""
    raw = _dict(getattr(spec, "how_to_play", None)).get(phase)
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    steps: list[_Step] = []
    for i, item in enumerate(items):
        path = f"how_to_play.{phase}[{i}]" if isinstance(raw, (list, tuple)) else f"how_to_play.{phase}"
        if isinstance(item, dict):
            scope = item.get("stages") or item.get("stage")
            if scope and stage is not None:
                wanted = {_text(s).lower() for s in (scope if isinstance(scope, (list, tuple)) else [scope])}
                if not wanted & {_text(stage.stage_id).lower(), _text(stage.label).lower()}:
                    continue
            skill, detail = _text(item.get("skill")), _text(item.get("detail"))
            optional = item.get("optional") is True
        else:
            skill, detail, optional = "", _text(item), False
        if skill or detail:
            steps.append(_Step(path, skill, f"{skill}. {detail}" if skill else detail, optional or bool(_OPTIONAL_RE.search(detail))))
    return steps


def _check_scopes(report: _Report, spec: Any, stages: list[Any]) -> None:
    """A mistyped stage name hides the step from every reader."""
    known = {_text(v).lower() for s in stages for v in (s.stage_id, s.label)}
    for phase in ("mapping", "bossing"):
        raw = _dict(getattr(spec, "how_to_play", None)).get(phase)
        for i, item in enumerate(raw if isinstance(raw, (list, tuple)) else []):
            scope = item.get("stages") or item.get("stage") if isinstance(item, dict) else None
            names = [_text(s) for s in (scope if isinstance(scope, (list, tuple)) else [scope]) if _text(s)]
            wrong = [n for n in names if n.lower() not in known]
            if wrong:
                report.add(
                    "error", "rotation_stage_unknown", f"how_to_play.{phase}[{i}].stages",
                    f"No stage is called {', '.join(wrong)}. Use a stage_id: {', '.join(_text(s.stage_id) for s in stages)}.",
                )


def _stage_phases(stage: Any) -> tuple[str, ...]:
    kind = str(getattr(stage, "stage_type", "") or "")
    if re.search(r"pinnacle|boss|uber", kind, re.I):
        return ("bossing",)
    if re.search(r"map", kind, re.I):
        return ("mapping",)
    return ("mapping", "bossing")


def _names_pattern(names: Iterable[str]) -> re.Pattern[str] | None:
    ordered = sorted({n for n in names if n}, key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(n) for n in ordered) + r")\b", re.I) if ordered else None


def is_endgame_stage(stage: Any) -> bool:
    kind = str(getattr(stage, "stage_type", "") or "")
    return bool(_ENDGAME_STAGE_RE.search(kind)) and not _CAMPAIGN_STAGE_RE.search(kind)


def is_substantive_stage(spec: Any, stage: Any) -> bool:
    """An endgame stage that publishes a real build: it has a damage figure or build, plus more than a text stub."""
    offense = _dict(_dict(getattr(stage, "live_stats", None)).get("offense"))
    profiles = getattr(stage, "damage_profiles", None)
    has_numbers = bool(
        profiles
        or getattr(stage, "pob_code", "")
        or getattr(stage, "build_id", None)
        or any((_number(offense.get(k)) or 0) > 0 for k in ("combined_dps", "total_dps", "full_dps"))
    )
    modeled = getattr(stage, "pob_code", "") and (_number(offense.get("combined_dps")) or 0) > 0
    authored = bool(
        modeled  # An exported build with a damage figure is a real checkpoint, however little text it has.
        or profiles
        or getattr(stage, "mechanic_upkeep", None)
        or getattr(spec, "how_to_play", None)
        or len(getattr(stage, "skills", None) or []) >= 2
    )
    return is_endgame_stage(stage) and has_numbers and authored


class _Report:
    def __init__(self) -> None:
        self.findings: list[dict[str, str]] = []

    def add(self, severity: str, code: str, path: str, message: str) -> None:
        finding = {"severity": severity, "code": code, "path": path, "message": message}
        if finding not in self.findings:
            self.findings.append(finding)


def _check_profiles(report: _Report, stage: Any, path: str, raw: Any, strict: bool, inputs: dict[str, Any] | None) -> None:
    required = "error" if strict else "warning"
    base = f"{path}.damage_profiles"
    if raw and not isinstance(raw, dict):
        report.add(required, "profiles_malformed", base, "damage_profiles must be an object with ordinary, buffed and rotation entries.")
        return
    profiles = _dict(raw)
    if not profiles:
        if strict or is_endgame_stage(stage):
            report.add(
                required,
                "profiles_missing",
                base,
                f"Stage '{stage.label}' has one unlabeled damage figure. Add ordinary (no temporary conditions), buffed (named conditions) "
                "and rotation (time spent on setup included) profiles, each with dps, skill, variant, enemy, assumptions and method. "
                "Use dps: null with a method explaining why when a figure is unknown.",
            )
        elif getattr(stage, "pob_code", "") and (_number(_dict(_dict(getattr(stage, "live_stats", None)).get("offense")).get("combined_dps")) or 0) > 0:
            report.add(
                "warning",
                "profiles_missing",
                base,
                f"Stage '{stage.label}' shows a damage figure without saying what it assumes. Add an ordinary profile, "
                "and a buffed or rotation profile if the figure counts on temporary conditions.",
            )
        return
    for key in profiles:
        if key not in PROFILE_KEYS:
            report.add("warning", "profile_unknown_key", f"{base}.{key}", f"Unknown profile '{key}'. Use ordinary, buffed or rotation.")

    offense = _dict(_dict(getattr(stage, "live_stats", None)).get("offense"))
    combined = _number(offense.get("combined_dps")) or 0.0
    full = _number(offense.get("full_dps")) or 0.0
    rows = _summed_rows(offense)
    values: dict[str, float] = {}
    for key in PROFILE_KEYS:
        ppath = f"{base}.{key}"
        profile = profiles.get(key)
        if profile is None:
            # A beginner's campaign and first maps often have no temporary buffs to show.
            early = str(getattr(stage, "stage_type", "") or "") == "early_maps"
            if strict or key == "ordinary" or (is_endgame_stage(stage) and not early):
                report.add(required, "profile_missing", ppath, f"Missing the {key} damage profile.")
            continue
        if not isinstance(profile, dict):
            report.add(required, "profile_malformed", ppath, f"The {key} profile must be an object.")
            continue
        for field in ("skill", "variant", "enemy", "assumptions", "method"):
            # A figure that is left open has nothing to assume; its method says why.
            if field == "assumptions" and profile.get("dps") is None and profile.get("total_damage") is None:
                continue
            if _blank(profile.get(field)):
                report.add(
                    required,
                    "profile_field_missing",
                    f"{ppath}.{field}",
                    f"The {key} profile needs '{field}' so the number can be interpreted"
                    + (" ('none' is fine)." if field in ("variant", "assumptions") else "."),
                )
        method, assumptions, variant = (_text(profile.get(f)) for f in ("method", "assumptions", "variant"))
        raw_dps = profile.get("dps")
        dps = _number(raw_dps)
        if dps is None:
            unknown = raw_dps is None or (isinstance(raw_dps, str) and (_blank(raw_dps) or _UNKNOWN_RE.search(raw_dps)))
            if not unknown:
                report.add(required, "profile_dps_invalid", f"{ppath}.dps", f"The {key} dps must be a positive number, or null when unknown.")
            elif damage_range(profile.get("total_damage")):
                if not (_BASIS_RE.search(method) or _UNKNOWN_RE.search(method) or _HEDGE_RE.search(method)):
                    report.add("warning", "profile_method_unclear", f"{ppath}.method", f"State how the {key} damage was obtained: simulation, manual estimate or in-game test.")
            elif _UNKNOWN_RE.search(f"{_text(raw_dps)} {method} {assumptions}"):
                report.add("warning", "profile_unverified", f"{ppath}.dps", f"The {key} figure is left blank as not measured. Nothing to fix: the page says it was not measured.")
            else:
                report.add(
                    required,
                    "profile_dps_missing",
                    f"{ppath}.dps",
                    f"The {key} profile has no dps. Give a number, or say in method that it is unverified or not modeled.",
                )
            continue
        if dps <= 0:
            report.add(required, "profile_dps_invalid", f"{ppath}.dps", f"The {key} dps must be above 0. Use null when it is unknown.")
            continue
        values[key] = dps
        _check_figure(report, ppath, key, dps, profile, stage)

        if method and not (_BASIS_RE.search(method) or _UNKNOWN_RE.search(method) or _HEDGE_RE.search(method)):
            report.add(
                "warning",
                "profile_method_unclear",
                f"{ppath}.method",
                f"State how the {key} number was obtained: PoB2, simulation, manual estimate or in-game test.",
            )
        if _asserts(method, re.compile(r"\bin[- ]game\b", re.I)):
            report.add(
                "warning",
                "profile_in_game_claim",
                f"{ppath}.method",
                f"The {key} figure claims an in-game result. This check cannot confirm it, so link or describe the recorded test.",
            )

        # Summoned minions do all fight at once, so their sum is real damage.
        is_sum = len(rows) > 1 and full > combined * 1.05 and _close(dps, full, 0.02) and not offense.get("minion")
        if is_sum and (key != "rotation" or not _SUM_HANDLED_RE.search(f"{method} {assumptions}")):
            report.add(
                "warning",
                "profile_inflated_sum",
                f"{ppath}.dps",
                f"The {key} dps matches PoB2 Full DPS, which adds {len(rows)} entries ({', '.join(rows[:4])}). "
                "They are not all cast at once. Use one named skill, or account for cast time, overlap and upkeep.",
            )

        enemy = _text(profile.get("enemy"))
        recent = next(f for f in _FAMILIES if f.key == "recent_kill")
        if _asserts(enemy, _BOSS_RE) and _asserts(f"{variant}. {assumptions}", recent.text):
            report.add(
                "warning",
                "recent_kill_on_boss",
                f"{ppath}.assumptions",
                f"The {key} profile assumes recent kills against '{enemy}'. Say which adds supply them, or turn the condition off.",
            )

    ordinary = _dict(profiles.get("ordinary"))
    if "ordinary" in values:
        ppath = f"{base}.ordinary"
        saved_variant = _text(offense.get("main_skill_stat_set_label"))
        for fam in _FAMILIES:
            if _asserts(_text(ordinary.get("variant")), fam.text):
                report.add(
                    required, "ordinary_is_conditional", f"{ppath}.variant",
                    f"The ordinary profile uses a variant that needs {fam.label}. Use the variant available without setup.",
                )
            elif _asserts(_text(ordinary.get("assumptions")), fam.text):
                report.add(
                    "warning", "ordinary_is_conditional", f"{ppath}.assumptions",
                    f"The ordinary profile assumes {fam.label}. Move that condition to the buffed profile.",
                )
            elif _close(values["ordinary"], combined) and _asserts(saved_variant, fam.text):
                report.add(
                    required, "ordinary_is_conditional", f"{ppath}.dps",
                    f"The ordinary dps equals the saved snapshot, which uses the '{saved_variant}' variant and needs {fam.label}.",
                )
        active = sorted({m.label for m in _config_mechanics(inputs or {}) if m.decisive})
        if active and _close(values["ordinary"], combined):
            report.add(
                "warning", "ordinary_uses_saved_conditions", f"{ppath}.dps",
                f"The ordinary dps equals the saved snapshot, which has these enabled: {', '.join(active)}. Measure it with them off.",
            )

    def same_context(a: str, b: str) -> bool:
        left, right = _dict(profiles.get(a)), _dict(profiles.get(b))
        return all(_text(left.get(f)).lower() == _text(right.get(f)).lower() for f in ("skill", "enemy"))

    if len(values) == 3 and len(set(values.values())) == 1:
        # A build with no damage buff and no downtime really does have one number, but the guide has to say so.
        explained = all(
            _SAME_DAMAGE_RE.search(f"{_text(_dict(profiles[k]).get('assumptions'))} {_text(_dict(profiles[k]).get('method'))}")
            for k in ("buffed", "rotation")
        )
        if not explained:
            report.add(
                required, "profiles_not_distinct", base,
                "All three profiles repeat one number. Measure each state, or set the unknown ones to null with an unverified method. "
                "If they really are equal, say why in the assumptions of buffed and rotation, e.g. 'No damage buff, same as ordinary'.",
            )
        return
    if {"ordinary", "buffed"} <= values.keys() and same_context("ordinary", "buffed"):
        if values["buffed"] < values["ordinary"] * 0.99:
            report.add("warning", "profile_order", f"{base}.buffed.dps", "Buffed dps is below ordinary dps for the same skill and enemy. Check the settings.")
    if {"buffed", "rotation"} <= values.keys():
        if values["rotation"] > values["buffed"] * 1.02:
            handled = _SUM_HANDLED_RE.search(_text(_dict(profiles["rotation"]).get("method")) + " " + _text(_dict(profiles["rotation"]).get("assumptions")))
            if not handled:
                report.add(
                    "warning", "rotation_above_buffed", f"{base}.rotation.dps",
                    "Rotation dps exceeds the buffed peak. Explain which overlapping damage adds to it after cast time and downtime.",
                )
        elif _close(values["rotation"], values["buffed"], 0.001) and same_context("buffed", "rotation"):
            report.add(
                "warning", "rotation_equals_buffed", f"{base}.rotation.dps",
                "Rotation dps equals the buffed peak, which means no time is spent on setup, curses or movement.",
            )


_usage_limits_cache: dict[str, UsageLimit] | None = None


def _usage_limits() -> dict[str, UsageLimit]:
    global _usage_limits_cache
    if _usage_limits_cache is None:
        try:
            conn = connect_db()
            try:
                _usage_limits_cache = load_usage_limits(conn)
            finally:
                conn.close()
        except (FileNotFoundError, sqlite3.Error):
            return {}  # No index yet: the guide can still be read.
    return _usage_limits_cache


_LIMIT_WORDS = {"combo": r"\bcombo\b", "glory": r"\bglory\b", "move": r"\bmov(?:e|es|ed|ing|ement)\b"}
# Says the limit does not apply: "no Glory is needed", "Glory is ignored", "never needs Combo".
_DENIED = (
    r"\b(?:no|without|zero|ignor\w*)\s+(?:\w+\s+)?{w}|(?:\b(?:not|never|cannot)|n't)\s+(?:need|require|cost|spend|consume|use)\w*\s+(?:\w+\s+)?{w}"
    r"|{w}\s+(?:\w+\s+){{0,3}}(?:not\s+(?:needed|required|necessary|counted|a\s+limit)|unnecessary|ignored|unneeded|irrelevant|unlimited|free)\b"
    r"|{w}\s+(?:is|are)n't\s+(?:needed|required|necessary)"
)
_RATE_RE = re.compile(
    r"\b(?:every|per|each|once\s+(?:every|per|an?|each))\s+(?:about\s+|~\s*)?(?:\d|one\b|two\b|three\b|four\b|five\b|six\b|eight\b|ten\b|other\b|second\b|minute\b|fight\b|boss\b|pack\b|rare\b|round\b|rotation\b|map\b)"
    r"|\d\s*%\s+of\s+(?:the\s+)?(?:uses|time)|\d\s*(?:s|sec|seconds?)\s+(?:apart|between)",
    re.I,
)


def _texts(value: Any) -> list[str]:
    return [_text(v) for v in value] if isinstance(value, (list, tuple)) else [_text(value)]


def _accounts_for(kind: str, texts: list[str]) -> bool:
    """One statement has to name the limit and how often it lets the skill be used. 'No Glory is needed' does the opposite."""
    word = _LIMIT_WORDS[kind]
    if any(re.search(_DENIED.format(w=word), t, re.I) for t in texts):
        return False
    sentences = (s for t in texts for s in re.split(r"[.;\n]+(?:\s|$)", t))
    return any(re.search(word, s, re.I) and (kind == "move" or _RATE_RE.search(s)) for s in sentences)


def _check_usage_limits(report: _Report, stage: Any, path: str, strict: bool) -> None:
    """PoB2 counts a support such as Hit and Run in full although the skill is blocked between uses."""
    live = _dict(getattr(stage, "live_stats", None))
    offense = _dict(live.get("offense"))
    combined, speed = _number(offense.get("combined_dps")) or 0.0, _number(offense.get("speed")) or 0.0
    main = _text(offense.get("main_skill_name")).lower()
    move = _number(_dict(live.get("defense")).get("movement_speed_mod")) or 1.0
    profiles = _dict(getattr(stage, "damage_profiles", None))
    limits = _usage_limits()
    for i, skill in enumerate(getattr(stage, "skills", None) or []):
        gems = [str(g).strip() for g in getattr(skill, "gems", None) or []]
        for gem in gems[1:]:
            limit = limits.get(re.sub(r"\s*\(.*\)$", "", gem).lower())
            if not limit:
                continue
            name = gems[0].lower()
            spath = f"{path}.skills[{i}]"
            cap = limit.max_uses_per_second(move)
            is_main = not main or name in main or main in name
            for key in PROFILE_KEYS:
                profile = _dict(profiles.get(key))
                dps = _number(profile.get("dps")) or 0.0
                if dps <= 0 or name not in _text(profile.get("skill")).lower():
                    continue
                if cap and is_main and combined > 0 and speed > 0:
                    # PoB2's figure already holds this many uses per second, so only a faster skill is overstated.
                    honest = combined * min(1.0, cap / speed)
                    if speed > cap and dps > honest * 1.15:
                        report.add(
                            "error" if strict else "warning", "usage_condition_ignored", f"{path}.damage_profiles.{key}.dps",
                            f"{gem} means {limit.condition}: at most {cap:.2f} uses per second, but PoB2 counts {speed:.2f}. "
                            f"The {key} dps can be about {honest:,.0f} at most. Use that figure or another support.",
                        )
                elif not _accounts_for(limit.kind, [*_texts(profile.get("assumptions")), _text(profile.get("method"))]):
                    report.add(
                        "error" if strict else "warning", "usage_condition_ignored", f"{path}.damage_profiles.{key}.dps",
                        f"{gem} means {limit.condition}. PoB2 ignores this. Say in assumptions how often the skill can really be used (for example 'one use every 12 seconds, once Glory is full') and lower the dps to match.",
                    )
            if not profiles and is_main and combined > 0 and (not cap or speed > cap):
                report.add(
                    "warning", "usage_condition_ignored", spath,
                    f"{gem} means {limit.condition}. PoB2 ignores this, so the {combined:,.0f} damage shown for this stage is too high.",
                )


_AMOUNT = r"\d[\d,]*(?:\.\d+)?\s*(?:k|m|million)?\b"
_SUM_RE = re.compile(rf"{_AMOUNT}(?:\s*(?:\+|plus)\s*(?:[a-z][a-z' ()-]*\s)?{_AMOUNT})+", re.I)


def _amounts(text: str) -> list[float]:
    out = []
    for raw in re.findall(_AMOUNT, text, re.I):
        m = re.match(r"([\d,.]+)\s*(k|m)?", raw, re.I)
        if m:
            out.append(float(m.group(1).replace(",", "").rstrip(".")) * {"k": 1e3, "m": 1e6}.get((m.group(2) or "").lower(), 1))
    return out


def _measured_dps(offense: dict[str, Any]) -> list[float]:
    return [v for k in ("combined_dps", "full_dps", "total_dps", "total_dot_dps", "poison_dps", "bleed_dps") if (v := _number(offense.get(k))) and v > 0]


def _check_scenarios(report: _Report, stage: Any, path: str) -> None:
    """Scenario figures are shown to readers and used for the score, but the author passes them in."""
    measured = _measured_dps(_dict(_dict(getattr(stage, "live_stats", None)).get("offense")))
    for name, scenario in _dict(getattr(stage, "scenarios", None)).items():
        most = max(_measured_dps(_dict(scenario)), default=0.0)
        if measured and most > max(measured) * 5:
            report.add(
                "error", "scenario_far_above_pob2", f"{path}.scenarios.{name}",
                f"This scenario claims {most:,.0f} dps, but the most PoB2 measures for this stage is {max(measured):,.0f}. Run evaluate_build_scenarios again on this build.",
            )


def _check_figure(report: _Report, ppath: str, key: str, dps: float, profile: dict[str, Any], stage: Any) -> None:
    """A number has to agree with its own method and with what PoB2 measured for this stage."""
    method = _text(profile.get("method"))
    from poe2_mcp.condition_checks import recorded_cycle_rate
    name = _dict(_dict(getattr(stage, "live_stats", None)).get("offense")).get("main_skill_name") or profile.get("skill")
    if key == "rotation" and recorded_cycle_rate(name, profile) is not None:
        return  # Recorded damage subtotals sum to total damage, not damage per second.
    sums = [parts for m in _SUM_RE.finditer(method) if len(parts := _amounts(m.group())) > 1 and min(parts) >= 10 and max(parts) >= 100]
    if sums and not any(_close(dps, sum(parts), 0.05) for parts in sums):
        shown = " + ".join(f"{v:,.0f}" for v in sums[0])
        report.add("error", "profile_does_not_add_up", f"{ppath}.dps", f"The {key} dps is {dps:,.0f}, but its method adds {shown} = {sum(sums[0]):,.0f}. Correct the one that is wrong.")
        return
    live = _dict(getattr(stage, "live_stats", None))
    offense = _dict(live.get("offense"))
    skill, main = _text(profile.get("skill")).lower(), _text(offense.get("main_skill_name")).lower()
    # Only what PoB2 measured itself: scenarios are typed in by the author.
    measured = _measured_dps(offense)
    if not measured or (main and main not in skill and skill not in main):
        return
    best, factor = max(measured), {"ordinary": 2.0}.get(key, 5.0)
    if dps <= best * factor:
        return
    hedged = bool(_HEDGE_RE.search(method) or _UNKNOWN_RE.search(method))
    report.add(
        "error" if not hedged or key == "ordinary" else "warning", "profile_far_above_pob2", f"{ppath}.dps",
        f"The {key} dps is {dps:,.0f}, but the most PoB2 measures for this stage is {best:,.0f}. "
        + ("Say in method how you get from one to the other and check it." if hedged else "Use the measured figure, or call it an estimate in method and show the calculation."),
    )


def _summed_rows(offense: dict[str, Any]) -> list[str]:
    rows: list[str] = []
    for row in offense.get("full_dps_breakdown") or []:
        if isinstance(row, dict) and (_number(row.get("dps")) or 0) > 0:
            count = _number(row.get("count")) or 1
            rows.append(_text(row.get("name")) + (f" x{count:g}" if count > 1 else ""))
    return rows


def _check_mechanics(
    report: _Report, spec: Any, stage: Any, path: str, raw_profiles: Any, strict: bool, inputs: dict[str, Any] | None
) -> None:
    required = "error" if strict else "warning"
    base = f"{path}.mechanic_upkeep"
    raw = getattr(stage, "mechanic_upkeep", None) or []
    if not isinstance(raw, (list, tuple)):
        report.add(required, "upkeep_malformed", base, "mechanic_upkeep must be a list of {mechanic, source, action, when} objects.")
        raw = []
    profiles = _dict(raw_profiles)
    entries: list[tuple[int, dict[str, Any]]] = []
    for i, entry in enumerate(raw):
        epath = f"{base}[{i}]"
        if not isinstance(entry, dict):
            report.add(required, "upkeep_malformed", epath, "Each upkeep entry must be an object with mechanic, source, action and when.")
            continue
        entries.append((i, entry))
        name = _text(entry.get("mechanic")) or "This mechanic"
        for field in UPKEEP_KEYS:
            if _blank(entry.get(field)):
                report.add(required, "upkeep_field_missing", f"{epath}.{field}", f"{name} needs '{field}'.")
        if _VAGUE_ACTION_RE.match(_text(entry.get("action"))):
            report.add("warning", "upkeep_vague", f"{epath}.action", f"Name the button or event that maintains {name}, not just that it stays up.")
        if _UNKNOWN_RE.search(_text(entry.get("source"))):
            buffed = _dict(profiles.get("buffed"))
            labeled = _UNKNOWN_RE.search(_text(buffed.get("method"))) or _HEDGE_RE.search(_text(buffed.get("method")))
            if _number(buffed.get("dps")) is not None and not labeled:
                report.add(
                    required, "claim_on_unverified_source", f"{epath}.source",
                    f"{name} has no verified source, but the buffed dps is stated as a plain result. Label that method unverified, or set dps to null.",
                )
            else:
                report.add("warning", "upkeep_unverified", f"{epath}.source", f"The source of {name} is declared unverified.")

    stage_phases = _stage_phases(stage)
    steps = [s for phase in stage_phases for s in _rotation_steps(spec, phase, stage)]
    if not steps:  # A one-sided guide is reported separately. Still use whatever instructions it has.
        steps = [s for phase in ("mapping", "bossing") for s in _rotation_steps(spec, phase, stage)]
    rotation = "\n".join(s.text for s in steps)
    stage_gems = [_active_gem(s) for s in getattr(stage, "skills", None) or []]
    mechanics = _stage_mechanics(stage, profiles, inputs)
    covered: set[int] = set()

    def has_cue(pattern: re.Pattern[str] | None, linked: list[dict[str, Any]]) -> bool:
        if pattern is not None and pattern.search(rotation):
            return True
        for entry in linked:
            blob = f"{_text(entry.get('mechanic'))} {_text(entry.get('source'))} {_text(entry.get('action'))}"
            if _AUTOMATIC_RE.search(_text(entry.get("action"))):
                return True
            for gem in stage_gems:
                one = _names_pattern([gem])
                if one and one.search(blob) and one.search(rotation):
                    return True
        return False

    for mech in mechanics:
        linked = [(i, e) for i, e in entries if mech.text.search(_text(e.get("mechanic")))]
        covered.update(i for i, _ in linked)
        severity = required if mech.decisive else "warning"
        if not linked:
            report.add(
                severity, "upkeep_missing", base,
                f"Stage '{stage.label}' relies on {mech.label} ({mech.evidence}). Add its source, the action that creates it, and when to refresh it. "
                "If it cannot be maintained, turn it off.",
            )
        if rotation and not has_cue(mech.text, [e for _, e in linked]):
            report.add(
                severity, "rotation_cue_missing", f"how_to_play ({stage.stage_id})",
                f"The rotation for '{stage.label}' never says how to get {mech.label}. Add the step, or mark its upkeep action as automatic.",
            )
    persistent = _names_pattern(_active_gem(s) for s in getattr(stage, "skills", None) or [] if _is_persistent(s))
    for i, entry in entries:
        if i in covered or not rotation or _blank(entry.get("mechanic")):
            continue
        # A Spirit buff stays on by itself: the rotation must not spend a step on it, so it need not mention it either.
        if persistent and persistent.search(f"{_text(entry.get('mechanic'))} {_text(entry.get('source'))}"):
            continue
        if not has_cue(_names_pattern([_text(entry.get("mechanic"))]), [entry]):
            report.add(
                "warning", "rotation_cue_missing", f"how_to_play ({stage.stage_id})",
                f"The rotation for '{stage.label}' never mentions {_text(entry.get('mechanic'))} or the skill that supplies it.",
            )

    ordinary, buffed = (_number(_dict(profiles.get(k)).get("dps")) for k in ("ordinary", "buffed"))
    if ordinary and buffed and buffed > ordinary * 1.1 and not entries and not mechanics:
        report.add(
            required, "upkeep_missing", base,
            f"Buffed dps is {buffed / ordinary:.1f}x ordinary, but no mechanic explains it. List each condition with source, action and when.",
        )


def _check_setup(report: _Report, spec: Any, stage: Any, path: str) -> None:
    """Compare player-facing claims with the current stage, including the pre-curse measurement."""
    stats = _dict(getattr(stage, "live_stats", None))
    check = _dict(stats.get("curse_check"))
    profiles = _dict(getattr(stage, "damage_profiles", None))
    ordinary = _dict(profiles.get("ordinary"))
    value = _number(ordinary.get("dps"))
    offense = _dict(stats.get("offense"))
    from poe2_mcp.condition_checks import CYCLE_SKILLS, recorded_cycle_rate
    skill = offense.get("main_skill_name") or ordinary.get("skill")
    if skill in CYCLE_SKILLS:
        for key in ("ordinary", "buffed", "rotation"):
            p = _dict(profiles.get(key))
            if not (_number(p.get("dps")) or p.get("total_damage")):
                continue
            if key != "rotation" or recorded_cycle_rate(skill, p) is None:
                requirement = "starting_impales=0" if skill == "Blade Vortex" else "a positive incoming_hits count"
                code = "vortex_cycle_unverified" if skill == "Blade Vortex" else "duplicity_cycle_unverified"
                report.add("error", code, path + ".damage_profiles." + key,
                           f"A {skill} snapshot cannot establish a cycle. Use null DPS unless the rotation records "
                           f"measurement_source=in_game, recorded_seconds, total_damage, matching dps, {requirement} and a text method "
                           "describing the observation. Keep tooltip and PoB estimates separate from the recording.")
    setup = _dict(stats.get("setup_check"))
    mapping = _dict(setup.get("mapping"))
    coverage = getattr(stage, "mapping_uptime", None)
    if coverage is not None and (not mapping or setup.get("unverified")):
        report.add("error", "mapping_unverified", path + ".mapping_uptime",
                   setup.get("unverified") or "Remeasure the mapping setup before claiming its uptime.")
    elif coverage and mapping:
        steps = _rotation_steps(spec, "mapping", stage)
        for skill in mapping.get("skills", []):
            if not any(skill.casefold() in s.text.casefold() and not s.optional for s in steps):
                report.add("error", "mapping_setup_missing", path + ".mapping_skills",
                           f"Explain how you use {skill} on packs to reach {coverage:.0%} coverage, or omit mapping_uptime.")
    elif getattr(stage, "mapping_skills", None) and coverage is None:
        report.add("error", "mapping_coverage_missing", path + ".mapping_uptime",
                   "Supply mapping_uptime from 0 to 1 for the named mapping skills.")
    off, on = _number(setup.get("without_setup")), _number(setup.get("with_setup"))
    if off is not None and on is not None and on > off + max(0.51, 0.01 * off):
        manual = ", ".join(setup["skills"])
        if value and value > off + max(0.51, 0.01 * off) and set(setup["skills"]) - set(check.get("curses", [])):
            report.add("error", "ordinary_includes_setup", path + ".damage_profiles.ordinary.dps",
                       f"PoB measured {off:.1f} without {manual}, {on:.1f} with setup. Use the first for ordinary, "
                       "the second for buffed, and mapping_uptime for the share of main-skill uses on packs with setup.")
    for name, without in _dict(setup.get("without_each")).items():
        if on is not None and _number(without) is not None and abs(on - float(without)) < 0.05:
            report.add("warning", "setup_no_measured_gain", path + ".skills",
                       f"Disabling {name} did not change measured DPS. Explain its other benefit or free the button.")
    bomb_off = _number(_dict(setup.get("without_each")).get("Frost Bomb"))
    if bomb_off is not None and on is not None and on > bomb_off + 0.51:
        for i, gap in enumerate(getattr(stage, "damage_gaps", []) or []):
            if gap.get("mechanic") != "Exposure and Penetration":
                continue
            text = f"{gap.get('effect', '')} {gap.get('handled', '')}"
            extra = gap.get("counted_in") not in (None, "none")
            acknowledged = re.search(r"(?:already|partly) (?:included|counts?|counted|modelled|modeled)", text, re.I)
            pulses_only = acknowledged and re.search(r"(?:extra|additional|subsequent|later) pulses?", text, re.I)
            denied = re.search(r"not in any|not (?:counted|modelled|modeled|included)|left out|missing|excludes?", text, re.I)
            if "frost bomb" in text.casefold() and ((extra and not pulses_only) or (denied and not acknowledged)):
                report.add("error", "exposure_already_counted", f"{path}.damage_gaps[{i}]",
                           f"Disabling Frost Bomb changes PoB DPS from {on:.1f} to {bomb_off:.1f}. "
                           "Do not add the whole bonus again. Describe any unverified pulse scaling separately.")
    before, after = _number(check.get("without_curses")), _number(check.get("with_curses"))
    names = ", ".join(map(str, check.get("curses") or []))
    boss_steps = _rotation_steps(spec, "bossing", stage)
    if check.get("unverified"):
        report.add("warning", "curse_unverified", path, _text(check["unverified"]))
    elif before is not None and after and after > before * 1.01:
        if value and value > before + max(0.51, before * 0.01):
            report.add("error", "ordinary_includes_curse", f"{path}.damage_profiles.ordinary.dps",
                       f"{value:,.0f} DPS exceeds the ordinary value without {names}. PoB2 measured {before:.1f} before casting it. "
                       "Use the pre-curse value for ordinary and describe the curse window under buffed.")
        for curse in check.get("curses") or []:
            if not any(str(curse).casefold() in s.text.casefold() for s in boss_steps):
                report.add("warning", "curse_missing_from_rotation", f"{path}.mechanic_upkeep",
                           f"PoB2 counts {curse}. Explain how to apply it and when to refresh it on bosses.")

    skills = getattr(stage, "skills", None) or []
    equipped = {_active_gem(s).lower() for s in skills}
    if "mana remnants" in equipped:
        for i, skill in enumerate(skills):
            supports = getattr(skill, "gems", [])[1:]
            if any(re.fullmatch(r"Controlled Destruction(?: [IVX]+)?", str(g), re.I) for g in supports):
                report.add("warning", "critical_refill_blocked", f"{path}.skills[{i}]",
                           f"Controlled Destruction prevents {_active_gem(skill)} from critting. Mana Remnants can still "
                           "trigger on kills of enemies with elemental ailments or qualifying crits from another skill. "
                           "Explain how to pay for attacks or casts on an isolated boss.")

    offense = _dict(stats.get("offense"))
    if offense.get("main_skill_name") == "Cobra Lash":
        if offense.get("poison_chance") == 0 and not offense.get("poison_dps"):
            report.add("warning", "poison_source_unverified", path,
                       "Cobra Lash replaces an existing Poison. PoB2 shows no chance to Poison with the main hit. "
                       "Name a separate source before counting Necrotic Poison or spending points on Lethal Venom.")
        mapping = _rotation_steps(spec, "mapping", stage)
        if not any(re.search(r"\b(?:stealth|bloodstalker)\b", s.text, re.I) for s in mapping):
            report.add("warning", "chain_requires_stealth", path,
                       "Cobra Lash chains when thrown from Stealth. Explain how to enter Stealth or plan for single targets.")

    if "apocalypse" in equipped:
        steps = _rotation_steps(spec, "mapping", stage) + boss_steps
        mentions = [s for s in steps if re.search(r"\bApocalypse\b", s.text, re.I)]
        action = re.compile(r"\b(?:activate|press|cast|use|pop|trigger manually|turn on)\b", re.I)
        denied = re.compile(r"\b(?:nothing to press|no button|no need to (?:press|cast|activate)|works on its own|(?:don't|do not) (?:press|cast|activate))\b", re.I)
        activation = any(action.search(s.text) and not denied.search(s.text) for s in mentions)
        glory = any("glory" in s.text.lower() for s in steps)
        automatic = any(denied.search(s.text) or re.search(
            r"\bApocalypse (?:itself )?(?:automatically |(?:triggers|activates|casts) (?:automatically|on its own))", s.text, re.I
        ) for s in mentions)
        if automatic or not (activation and glory):
            report.add("error" if automatic else "warning", "glory_activation_missing", f"{path}.skills",
                       "Build 100 Glory with elemental hits and activate Apocalypse. Only the disasters during the buff trigger automatically.")


def _check_stage_rotation(report: _Report, spec: Any, stage: Any, path: str) -> None:
    all_steps = [s for phase in ("mapping", "bossing") for s in _rotation_steps(spec, phase, stage)]
    if not all_steps:
        return
    all_text = "\n".join(s.text for s in all_steps)
    active = [s for s in getattr(stage, "skills", None) or [] if _active_gem(s) and not _is_persistent(s)]
    for skill in active:
        name = _active_gem(skill)
        known = _names_pattern([n for n in (name, _text(getattr(skill, "label", ""))) if n])
        if known and not known.search(all_text) and not _OPTIONAL_ROLE_RE.search(_text(getattr(skill, "role", ""))):
            report.add(
                "warning", "stage_skill_not_in_rotation", f"{path}.skills",
                f"'{name}' is equipped in '{stage.label}' but no rotation step uses it. Add a step, or say it is optional.",
            )

    names = _names_pattern(_active_gem(s) for s in active)
    most = 0
    for phase in _stage_phases(stage):
        steps = [s for s in _rotation_steps(spec, phase, stage) if not s.optional]
        used = {m.group(0).lower() for s in steps for m in (names.finditer(s.text) if names else ())}
        most = max(most, len(used))
        if len(used) >= 5:
            report.add(
                "warning", "rotation_button_load", f"how_to_play.{phase}",
                f"The {phase} rotation uses {len(used)} different buttons in '{stage.label}': {', '.join(sorted(used))}. Mark the optional ones.",
            )
    note = _text(_dict(_dict(_dict(getattr(stage, "feel_audit", None)).get("scores")).get("button_comfort")).get("note"))
    claimed = re.match(r"(\d+) (?:active )?button", note)
    if claimed and most > int(claimed.group(1)):
        report.add(
            "warning", "comfort_button_mismatch", f"{path}.feel_audit.scores.button_comfort",
            f"The comfort score counts {claimed.group(1)} button(s), but the '{stage.label}' rotation uses {most}. Rescore it, or mark steps optional.",
        )


def _check_guide_rotation(report: _Report, spec: Any, stages: list[Any], substantive: list[Any]) -> None:
    raw = getattr(spec, "how_to_play", None)
    phases = {phase: _rotation_steps(spec, phase) for phase in ("mapping", "bossing")}
    needed = {phase for stage in substantive for phase in _stage_phases(stage)}
    has_skills = any(getattr(s, "skills", None) for s in stages)
    for phase, steps in phases.items():
        if not steps and phase in needed:
            report.add("error", "rotation_missing", f"how_to_play.{phase}", f"Add an ordered {phase} rotation.")
        elif not steps and has_skills and not any(phases.values()) and phase == "mapping":
            report.add("warning", "rotation_missing", "how_to_play", "No mapping or bossing rotation is written for this guide.")
    if not isinstance(raw, dict):
        return

    gem_names = {_active_gem(s) for st in stages for s in getattr(st, "skills", None) or []}
    names = _names_pattern(gem_names)
    stage_blob = {
        id(st): " | ".join(f"{_text(getattr(s, 'label', ''))} | {_text(getattr(s, 'gems', []))}" for s in getattr(st, "skills", None) or []).lower()
        for st in stages
    }
    mentions: dict[str, list[tuple[str, str, bool]]] = {}
    for phase, steps in phases.items():
        for step in steps:
            hits = list(names.finditer(step.text)) if names else []
            for i, hit in enumerate(hits):
                end = hits[i + 1].start() if i + 1 < len(hits) else len(step.text)
                cue = bool(_STAGE_CUE_RE.search(step.text[hit.start() : end]))
                mentions.setdefault(hit.group(0).lower(), []).append((phase, step.path, cue))
            if step.skill and has_skills:
                clean = re.sub(r"\s*\([^)]*\)", "", step.skill).strip().lower()
                if clean and not _NOT_A_GEM_RE.search(clean) and not any(clean in blob for blob in stage_blob.values()) and not (names and names.search(step.skill)) and not is_basic_attack(clean) and not _GRANTED_RE.search(step.text):
                    report.add(
                        "warning", "rotation_skill_not_in_build", step.path,
                        f"'{step.skill}' is not a listed skill in any stage. Add it, or say which item or passive grants it.",
                    )
    display = {n.lower(): n for n in gem_names}
    for name, uses in mentions.items():
        if any(cue for _, _, cue in uses):
            continue
        for stage in stages:
            if not getattr(stage, "skills", None) or name in stage_blob[id(stage)]:
                continue
            active_paths = {s.path for phase in _stage_phases(stage) for s in _rotation_steps(spec, phase, stage)}
            hit_path = next((p for _, p, _ in uses if p in active_paths), None)
            if hit_path:
                report.add(
                    "warning", "rotation_skill_missing_in_stage", hit_path,
                    f"The rotation uses '{display[name]}', but '{stage.label}' does not have it yet. "
                    "Say when it starts (for example 'Act 2 on'), or limit the step with `stages`.",
                )


def validate_rotations(spec: Any) -> list[dict[str, str]]:
    """Return findings as {severity: 'error'|'warning', code, path, message}, errors first.

    All stages check setup claims. Full profile requirements apply to substantive endgame stages.
    """
    report = _Report()
    stages = list(getattr(spec, "stages", None) or [])
    substantive = [s for s in stages if is_substantive_stage(spec, s)]
    _check_guide_rotation(report, spec, stages, substantive)
    _check_scopes(report, spec, stages)
    for i, stage in enumerate(stages):
        path = f"stages[{i}]"
        strict = any(stage is s for s in substantive)
        profiles = getattr(stage, "damage_profiles", None)
        pob_code = str(getattr(stage, "pob_code", "") or "")
        inputs = _config_inputs(pob_code)
        if strict and pob_code and inputs is None:
            report.add("warning", "config_unreadable", f"{path}.pob_code", "The PoB2 code could not be read, so its enabled conditions were not checked.")
        _check_scenarios(report, stage, path)
        _check_profiles(report, stage, path, profiles, strict, inputs)
        _check_usage_limits(report, stage, path, strict)
        _check_mechanics(report, spec, stage, path, profiles, strict, inputs)
        _check_stage_rotation(report, spec, stage, path)
        _check_setup(report, spec, stage, path)
        offense = _dict(_dict(getattr(stage, "live_stats", None)).get("offense"))
        rows, full, combined = _summed_rows(offense), _number(offense.get("full_dps")) or 0.0, _number(offense.get("combined_dps")) or 0.0
        if not profiles and len(rows) > 1 and full > combined * 1.05 and not offense.get("minion"):
            report.add(
                "warning", "full_dps_is_a_sum", f"{path}.live_stats.offense.full_dps",
                f"PoB2 Full DPS ({full:,.0f}) adds {len(rows)} entries ({', '.join(rows[:4])}). Present it as a modeled sum, not as rotation damage.",
            )
    return sorted(report.findings, key=lambda f: f["severity"] != "error")
