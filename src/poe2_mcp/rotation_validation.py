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
from poe2_mcp.guide_preflight import (
    _matches_live, damage_range, measured_dps, profile_confidence, unmeasured_mana_claims,
)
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


_IN_GAME_RE = re.compile(r"\bin[- ]game\b", re.I)
# "Unverified in-game" and "untested in game" deny a test. The negation list only knows whole words like "not".
_DENIES_TEST_RE = re.compile(r"\b(?:un(?:verified|tested|measured|confirmed|recorded)|nobody|no one|yet to be)\b", re.I)


def _claims_in_game(text: str) -> bool:
    """True when `text` says a figure came from the game, not when it says the opposite."""
    return _asserts(_DENIES_TEST_RE.sub(" not ", text), _IN_GAME_RE)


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
        if _claims_in_game(method):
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


# An explicit press in a step's text: a verb that tells the player to use the named skill now.
_PRESS_VERB_RE = r"(?:press|cast|use|activate|channel|fire|throw|drop|place|summon|then|immediately|instantly|follow(?:ed)?(?: up)? with)"
# A sentence that only says when a skill may help ("use Blink if the boss slams") adds no core button. A timing in
# the player's own rotation ("press Shadow Assault when you reach 20 spikes", "only then cast it") is still a press.
_CONDITIONAL_RE = re.compile(r"\b(?:if|unless|in case|as needed|if needed|optional(?:ly)?|can|could|may|might)\b", re.I)
_REACTIVE_WHEN_RE = re.compile(
    r"\bwhen(?:ever)?\s+(?:[\w']+\s+){0,3}?(?:the boss|bosses|an? enemy|enemies|monsters?|danger|slams?|attacks?|you need|needed|"
    r"in trouble|low|surrounded|it is safe|you are hit|getting hit)\b",
    re.I,
)
# "Never use Blink here", "Do not cast Despair again": a skill the step tells the player not to press.
_NEGATED_RE = re.compile(r"\b(?:never|not|don't|dont|avoid|skip|without|no need to|instead of)\b", re.I)
_SENTENCE_RE = re.compile(r"(?<!\d)[.;!?](?!\d)|\n")


def _optional_sentence(sentence: str) -> bool:
    return bool(_CONDITIONAL_RE.search(sentence) or _REACTIVE_WHEN_RE.search(sentence))


def step_presses(names: re.Pattern[str] | None, step: _Step) -> set[str]:
    """Skills a step presses: its skill field, plus skills its text explicitly tells the player to press.

    "Cast Despair, then press Blink" adds Blink, and so does a timed press ("then press Shadow Assault when you reach
    20 spikes"). A conditional or reactive use ("Use Blink if the boss slams", "when the boss slams"), a skill the
    text says not to use ("Never use Blink") and "Blink away after" (no press) add nothing; of "Cast Despair or
    Shroud", one is pressed. A step written as plain text has no skill field, so every skill it names outside such
    sentences counts. The guide's scorecard (web_guide._rotation_buttons) and the comfort check both use this.
    """
    if names is None:
        return set()
    own = {m.group(0).lower() for m in names.finditer(step.skill)} if step.skill else set()
    detail = step.text[len(step.skill) + 2:] if step.skill and step.text.startswith(f"{step.skill}. ") else step.text
    extra: set[str] = set()
    for sentence in _SENTENCE_RE.split(detail):
        if not sentence.strip() or _optional_sentence(sentence):
            continue
        found = []
        for m in names.finditer(sentence):
            before = sentence[: m.start()]
            if _NEGATED_RE.search(before):
                continue
            if not step.skill or re.search(_PRESS_VERB_RE + r"\s+(?:(?:your|the|a|an|another|one|it|then)\s+){0,2}$", before, re.I):
                found.append(m.group(0).lower())
        if re.search(r"\bor\b", sentence, re.I) and found:
            found = [] if set(found) & own else found[:1]  # alternatives: one press, none when the step's own skill is one
        extra.update(found)
    return own | extra


def rotation_presses(spec: Any, stage: Any, phase: str, names: re.Pattern[str] | None) -> set[str]:
    """Distinct skills the required steps of one phase press for `stage`."""
    return {name for s in _rotation_steps(spec, phase, stage) if not s.optional for name in step_presses(names, s)}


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
        # A step with a skill presses that skill, and others only when its text explicitly says to press them.
        used = rotation_presses(spec, stage, phase, names)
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


# Prose claims that no tool measured. They are fine as hypotheses, but a reader has to be told which they are.
# A clause ends at a sentence, a line, " / ", or a semicolon that starts a new subject ("...; Stage 2 ...").
# "...estimate: 896k; standing on a Leyline pushes it to 1.68M" stays one hedged clause.
_CLAUSE_SPLIT_RE = re.compile(r"\n|(?<!\d)\.(?!\d)|\s/\s|;\s*(?=[A-Z0-9])")
_PROSE_AMOUNT_RE = re.compile(
    r"(?<![\w.])~?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(k|m|million)?(?![\w%])(?!\s*%)", re.I
)
_NOT_DAMAGE_AFTER_RE = re.compile(
    r"^\s*(?:effective\s+)?(?:[a-z]+\s+)?(?:max(?:imum)? hit|life|es\b|energy shield|ward|armou?r|evasion|mana|e?hp|"
    r"gold|ex(?:alted)?\b|div(?:ine)?s?\b|chaos orbs?|spirit|accuracy|stacks?|seconds?|s\b|levels?|points?)",
    re.I,
)
_DAMAGE_WORD_RE = re.compile(r"\b(?:dps|damage)\b", re.I)
# Max hit, written three ways: "9.9k Phys Max Hit (~12k with Ward)", "9.9k max physical hit", "max hit of ~9.9k".
_HIT_NUM = r"~?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*(k)?(?!\s*%)"
_HIT_KIND = r"(phys(?:ical)?|fire|cold|lightning|chaos|elemental|ele)"
_MAX_HIT_RES = (
    # number, then the kind, then "max hit"; an optional bracketed number after it is the larger claim
    (re.compile(_HIT_NUM + r"\s+(?:effective\s+)?(?:(?!phys|fire|cold|lightning|chaos|ele)\w+\s+)?(?:" + _HIT_KIND
                + r"\s+)?max(?:imum)?\s+hit(?:\s*\(\s*" + _HIT_NUM + r")?", re.I), 1, 3, 4),
    (re.compile(_HIT_NUM + r"\s+(?:effective\s+)?max(?:imum)?\s+" + _HIT_KIND + r"\s+hit", re.I), 1, 3, None),
    (re.compile(r"(?:" + _HIT_KIND + r"\s+)?max(?:imum)?\s+(?:" + r"(phys(?:ical)?|fire|cold|lightning|chaos|elemental|ele)"
                + r"\s+)?hit(?:\s+taken)?(?:\s+(?:of|is|at|around|near|about|up to|reaches|reaching))?\s*[:=]?\s*" + _HIT_NUM, re.I), 3, (1, 2), None),
)
_HIT_KEYS = {"phys": ("phys_max_hit",), "fire": ("fire_max_hit",), "cold": ("cold_max_hit",),
             "lightning": ("lightning_max_hit",), "chaos": ("chaos_max_hit",), "ele": ("fire_max_hit", "cold_max_hit", "lightning_max_hit")}
# Power, Frenzy and Endurance Charges. Flask, charm and other charges, and "recharge", are not what PoB2 holds fixed.
_NAMED_CHARGE = r"(?:power|frenzy|endurance)\s+charges?"
# Counts of Impales or named charges removed per hit: PoB2 values neither.
_EXTRACTION_RE = re.compile(
    r"\b\d+(?:\s*[-–]\s*\d+)?\+?\s+(?:[\w'-]+\s+){0,2}?(impales?|" + _NAMED_CHARGE + r")\s+(?:per|each|every|in\s+\d)",
    re.I,
)
_RETENTION_RE = re.compile(
    r"\b(?:keeps?|kept|retain\w*|preserv\w+|refund\w*|never (?:lose|spend|consume)s?|(?:does not|doesn't|without) (?:consum|remov|spend)\w*)\b"
    r"[^.;]{0,40}\b(" + _NAMED_CHARGE + r")\b|\b(" + _NAMED_CHARGE + r")\b[^.;]{0,30}\b(?:are |is )?(?:kept|retained|preserved|refunded|not (?:consumed|removed|lost))\b",
    re.I,
)
_TRIGGER_RE = re.compile(r"\btrigger(?:s|ed|ing)?\b", re.I)
# "100% mana sustain", "mana positive", "never runs out of mana": a claim that mana keeps up over the fight.
_MANA_CLAIM_RE = re.compile(
    r"\b100\s*%\s*(?:[\w-]+\s+){0,2}?(?:sustain\w*|uptime)\b|\bmana[- ](?:positive|neutral)\b|\bpositive mana\b|\bmana surplus\b|"
    r"\bfull(?:y)?\s+(?:mana[- ])?sustain\w*|\bnever runs? (?:out|dry) of mana\b|\binfinite mana\b|\bcosts? (?:no|0) mana\b|\bfree to (?:cast|use)\b",
    re.I,
)
_PRICE_RE = re.compile(
    r"(?<![\w.,])~?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?:\s*(?:-|–|to)\s*~?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?))?\s*(k\b)?[\s-]*"
    r"(ex(?:alted)?(?:\s+orbs?)?|div(?:ine)?s?(?:\s+orbs?)?|chaos\s+orbs?)\b(?!\s*max)",
    re.I,
)
_CURRENCY = {"ex": "exalted", "di": "divine", "ch": "chaos"}
_COST_FIELD = {"exalted": "cost_exalted", "divine": "cost_divines"}
_LIMIT_FIELD = {"exalted": "total_exalted", "divine": "total_divines"}
# A stated budget names the ceiling ("a 20-Divine budget", "built for 40 exalted"); anything else is a cost.
_BUDGET_BEFORE_RE = re.compile(r"\b(?:budget|limit|cap|within|under|up to|at most|no more than|built (?:for|on|around)|spend(?:ing)?)\b[^.;]{0,25}$", re.I)
_BUDGET_AFTER_RE = re.compile(r"^\s*(?:orbs?\s+)?(?:total\s+)?(?:budget|limit|cap)\b", re.I)
# Leveling guides say "cheap" for vendor gear. An endgame stage that calls its rares achievable needs prices.
_COST_WORD_RE = re.compile(r"\b(?:cheap|affordable|inexpensive|budget[- ]friendly|achievable|realistic)\b", re.I)
# A per-hit or per-use number is not a damage rate: "282k per railgun hit", "455k Plasma Blast hits".
# "Damage per second" and "burst DPS" are rates.
_PER_HIT_AFTER_RE = re.compile(
    r"^\s*(?:[\w'-]+\s+){0,3}?(?:per\b(?!\s+sec)|hits?\b|average\b|crits?\b|burst\b(?!\s+(?:dps|damage per sec)))", re.I
)
_ATTRIBUTED_RE = re.compile(r"\b(?:pob2?|path of building(?: 2)?|measured|models?|modell?ed|simulat\w+|recorded)\b", re.I)
# "Ignored by PoB2" or "PoB2 does not count" names PoB2 without crediting it with the number.
_DISOWNED_RE = re.compile(
    r"\b(?:ignor\w*|not|never|without|beyond|outside|miss\w*|exclud\w*|fails?|unmodell?ed|unmeasured|can't|cannot|doesn't|don't|isn't)\b", re.I
)


# Words that say where a number came from. "Roughly", "about" and "~" only round it, so they hedge nothing.
_PROSE_HEDGE_RE = re.compile(
    r"\b(?:estimat\w*|theor\w*|hypothe\w*|arithmetic|game[- ]rules?|hand[- ]calc\w*|by hand|guess\w*|projected|"
    r"extrapolat\w*|upper bound|unverified|untested|unmeasured|unmodell?ed|unconfirmed|on paper|"
    r"not (?:verified|tested|measured|modell?ed|confirmed|simulated|recorded))",
    re.I,
)
_CONTRAST_RE = re.compile(r"\b(?:but|yet|though|although|however|whereas|while)\b", re.I)
# A bracket right after the number that only says what it is: "1.3M DPS (estimate)", "(game-rules estimate, untested)".
_HEDGE_AFTER_RE = re.compile(
    r"^\s*(?:[\w%-]+\s+){0,3}?\(\s*(?:(?:an?|my|our|the|rough|roughly|about)\s+)?(?:[\w-]+\s+){0,2}?" + _PROSE_HEDGE_RE.pattern
    + r"\s*(?:only|[,;][^()]*)?\)",
    re.I,
)
_FULL_WORDS_RE = re.compile(r"\bfull[ _](?:dps|damage)\b", re.I)


def _parts(clause: str) -> list[str]:
    """The clause split at ", " outside brackets: "1.3M DPS (estimate, untested)" stays one part."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(clause):
        depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(ch, 0)
        if ch == "," and depth <= 0 and clause[i + 1:i + 2].isspace():
            parts.append(clause[start:i])
            start = i + 2
    parts.append(clause[start:])
    return parts


def _hedged(part: str, start: int, end: int) -> bool:
    """True when the part calls its own number an estimate: a hedge before it with no "but" between, or a bracket
    right after it that only says so. A hedge about something else ("my rough early guess", "PoB2 is untested on this
    patch, but the build deals 3M") or a bracket about something else ("projected league-start gear") does not count."""
    last = None
    for last in _PROSE_HEDGE_RE.finditer(part[:start]):
        pass
    if last is not None and not _CONTRAST_RE.search(part[last.end():start]) and not _PRICE_RE.search(part[last.end():start]):
        return True
    return bool(_HEDGE_AFTER_RE.match(part[end:]))


def _hedged_at(clause: str, m: re.Match[str]) -> bool:
    """_hedged for a claim found in the whole clause: read within its own comma-separated part."""
    offset = 0
    for part in _parts(clause):
        begin = clause.find(part, offset)
        if begin <= m.start() < begin + len(part):
            return _hedged(part, m.start() - begin, min(m.end(), begin + len(part)) - begin)
        offset = begin + len(part)
    return False


def _prose_fields(spec: Any, stages: list[Any]) -> list[tuple[str, str]]:
    fields = [(key, _text(getattr(spec, key, ""))) for key in ("title", "subtitle", "overview", "core_mechanic")]
    fields += [(f"{key}[{n}]", _text(v)) for key in ("mechanic_proof", "pros", "cons") for n, v in enumerate(getattr(spec, key, None) or [])]
    fields += [(f"stages[{i}].summary", _text(getattr(st, "summary", ""))) for i, st in enumerate(stages)]
    for phase in ("mapping", "bossing"):
        fields += [(s.path, s.text) for s in _rotation_steps(spec, phase)]
    tips = _dict(getattr(spec, "how_to_play", None)).get("tips")
    fields += [(f"how_to_play.tips[{n}]", _text(t)) for n, t in enumerate(tips if isinstance(tips, list) else [])]
    return [(path, text) for path, text in fields if text]


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_SPLIT_RE.split(text) if c and c.strip()]


def _amount(number: str, suffix: str | None) -> float:
    value = float(number.replace(",", ""))
    return value * {"k": 1e3, "m": 1e6, "million": 1e6}.get((suffix or "").lower(), 1.0)


def _quote(clause: str, match: re.Match[str] | None = None) -> str:
    """The clause, or the part of a long one around `match`."""
    start = max(0, match.start() - 50) if match else 0
    part = " ".join(clause[start:].split())
    return ("..." if start else "") + (part if len(part) <= 120 else part[:117].rstrip() + "...")


def _is_million(clause: str, m: re.Match[str]) -> bool:
    """"1.30M DPS" is a million; "(1.5m)" or "a 1.5m radius" is metres."""
    suffix = m.group(2) or ""
    if suffix.lower() != "m" or suffix == "M":
        return True
    return bool(re.match(r"[^.;()]{0,25}\b(?:dps|damage)\b", clause[m.end():], re.I))


def _hit_claims(clause: str) -> list[tuple[float, str, re.Match[str]]]:
    """(claimed max hit, damage kind or '', match) for every max hit wording in the clause."""
    out = []
    for pattern, number, kinds, bracket in _MAX_HIT_RES:
        for m in pattern.finditer(clause):
            value = _amount(m.group(number), m.group(number + 1))
            if bracket and m.group(bracket):
                value = max(value, _amount(m.group(bracket), m.group(bracket + 1)))
            word = next((m.group(k) for k in (kinds if isinstance(kinds, tuple) else (kinds,)) if m.group(k)), "") or ""
            out.append((value, next((k for k in _HIT_KEYS if word.lower().startswith(k)), ""), m))
    return out


def _path_stages(path: str, stages: list[Any]) -> list[Any]:
    """The stages a prose field speaks for: its own stage for a stage summary, else all of them."""
    m = re.match(r"stages\[(\d+)\]", path)
    return [stages[int(m.group(1))]] if m and int(m.group(1)) < len(stages) else stages


def _pob2_numbers(stage: Any, full: bool = False) -> list[float]:
    """Every damage rate PoB2 itself reported for the stage's main skill, and its measured or recorded profiles.
    Full DPS adds other skills up, so it is credited only to text that calls its number Full DPS (`full`)."""
    live = getattr(stage, "live_stats", None)
    offense = _dict(_dict(live).get("offense"))
    values = _measured_dps({k: v for k, v in offense.items() if full or k != "full_dps"})
    for p in _dict(getattr(stage, "damage_profiles", None)).values():
        dps = _number(_dict(p).get("dps"))
        confidence = profile_confidence(p, live) if dps else None
        if confidence == "recorded" or (confidence == "measured" and (full or _matches_live(dps, live))):
            values.append(dps)
    return values


def _profile_text(p: Any) -> str:
    p = _dict(p)
    return " ".join(_text(p.get(k)) for k in ("skill", "variant", "method", "assumptions")).lower()


# "Power Charges were not counted", "fixed at 3", "excludes Emergency Reload": the profile names the mechanic to say it
# is left out, which is no evidence for it.
_NEGATIVE_EVIDENCE_RE = re.compile(
    r"\b(?:not|no|never|without|exclud\w*|ignor\w*|fixed|held|assum\w*|unmeasured|uncounted|unrecorded)\b", re.I)
_SIMULATED_RE = re.compile(r"(?<!not )(?<!un)\bsimulat\w*|\bcombat[ _]loop\b", re.I)


def _profile_sentences(p: Any) -> list[str]:
    p = _dict(p)
    assumptions = p.get("assumptions")
    texts = [_text(p.get(k)) for k in ("skill", "variant", "method")]
    texts += [_text(a) for a in (assumptions if isinstance(assumptions, list) else [assumptions])]
    return [s for t in texts if t for s in _SENTENCE_RE.split(t) if s.strip()]


def _supports_mechanic(stages: list[Any], keys: list[str]) -> bool:
    """A recorded test (or a measured simulation) that names the mechanic, or the skill the claim is about, as
    something it counted. A whole word or name is needed ("empowered" is not Power Charges), and a sentence that
    names it as left out, fixed or assumed is not evidence."""
    patterns = [re.compile(r"\b" + re.escape(k.lower()) + r"(?:e?s)?\b", re.I) for k in keys if k]
    if not patterns:
        return False
    for st in stages:
        live = getattr(st, "live_stats", None)
        for p in _dict(getattr(st, "damage_profiles", None)).values():
            confidence = profile_confidence(p, live)
            if confidence not in ("recorded", "measured"):
                continue
            sentences = _profile_sentences(p)

            def counted(pattern: re.Pattern[str]) -> bool:
                return any(pattern.search(s) and not _NEGATIVE_EVIDENCE_RE.search(s) for s in sentences)

            simulated = confidence == "measured" and any(_SIMULATED_RE.search(s) and not _NEGATIVE_EVIDENCE_RE.search(s)
                                                         for s in _SENTENCE_RE.split(_text(_dict(p).get("method"))))
            if confidence == "recorded" and any(counted(pt) for pt in patterns):
                return True
            if simulated and counted(patterns[0]):
                return True
    return False


# "192.4 mana/s vs 162.6/s" quotes PoB2's own rates for the main skill; a loop or rotation is more than that skill.
_MANA_RATES_RE = re.compile(r"\d\s*mana\s*(?:/\s*s|per second)", re.I)
_LOOP_RE = re.compile(r"\b(?:loop|rotation|cycle|swap\w*|combo)\b", re.I)


def _mana_doubt(stages: list[Any], clause: str = "") -> str | None:
    """Why a claim that mana keeps up has nothing to stand on, or None when every stage it speaks for measured it.

    Evidence is a scorecard whose resource check kept the main skill up on mana for the whole fight with a measured
    cost, and for a loop or rotation a measured or recorded rotation. Without it the claim is unsupported."""
    from poe2_mcp.feel_audit import unmeasured_mana_skill

    main_skill_only = bool(_MANA_RATES_RE.search(clause)) and not _LOOP_RE.search(clause)
    for st in stages:
        live = _dict(getattr(st, "live_stats", None))
        offense = _dict(live.get("offense"))
        if skill := unmeasured_mana_skill(offense):
            return f"PoB2 reads 0 mana per use for {skill}, which is not a measurement of its cost"
        audit = _dict(getattr(st, "feel_audit", None))
        sustained = _dict(_dict(audit.get("dps")).get("sustained"))
        uptime = _number(sustained.get("mana_uptime"))
        if uptime is not None and uptime < 0.99:
            return f"the scorecard keeps the main skill up only {uptime:.0%} of a long fight on mana"
        if any(_dict(g).get("category") == "Mana Sustain" and _dict(g).get("status") in ("WARN", "FAIL") for g in audit.get("gates") or []):
            return "the scorecard's mana check does not pass"
        if main_skill_only:
            continue  # "192.4 mana/s vs 162.6/s" quotes PoB2's own rates for the main skill
        rotation = _dict(getattr(st, "damage_profiles", None)).get("rotation")
        confidence = profile_confidence(rotation, live) if rotation else None
        if confidence == "estimate":
            return "the rotation is an estimate, so nothing measured the mana it spends"
        if confidence in ("unverified", "unknown"):
            return "the rotation is not measured, so nothing measured the mana it spends"
        if uptime is None or sustained.get("mana_cost_measured") is False:
            return "no scorecard measured the mana this build spends over a fight"
    return None


def _priced_rows(stages: list[Any]) -> list[list[tuple[float, str]]]:
    """Per stage, (price x quantity, currency) of each purchase that has a price."""
    out = []
    for st in stages:
        rows = []
        for p in getattr(st, "purchases", None) or []:
            p = _dict(p)
            qty = _number(p.get("quantity")) or 1.0
            for currency, field in _COST_FIELD.items():
                if (cost := _number(p.get(field))) is not None and cost >= 0:
                    rows.append((cost * qty, currency))
                    break
        out.append(rows)
    return out


def _limit(spec: Any, stages: list[Any], currency: str) -> float | None:
    field = _LIMIT_FIELD.get(currency)
    values = [_number(_dict(getattr(owner, "player_limits", None)).get(field)) for owner in (spec, *stages)] if field else []
    values = [v for v in values if v is not None]
    return min(values) if values else None


def _price_problem(spec: Any, stages: list[Any], clause: str, m: re.Match[str], here: bool) -> tuple[str, str] | None:
    """(code, message) when a quoted price has no comparable priced purchase, or disagrees with them."""
    scale = 1e3 if m.group(3) else 1.0
    low = float(m.group(1).replace(",", "")) * scale
    high = float(m.group(2).replace(",", "")) * scale if m.group(2) else low
    currency = _CURRENCY[m.group(4)[:2].lower()]
    budget = bool(_BUDGET_BEFORE_RE.search(clause[: m.start()]) or _BUDGET_AFTER_RE.match(clause[m.end():]))
    rows = _priced_rows(stages)
    totals = [sum(c for c, cur in r if cur == currency) for r in rows if any(cur == currency for _, cur in r)]
    singles = [c for r in rows for c, cur in r if cur == currency]
    others = sorted({cur for r in rows for _, cur in r if cur != currency})
    limit = _limit(spec, stages, currency)
    shown = f"{low:g}" if low == high else f"{low:g}-{high:g}"
    where = " on this stage" if here else ""
    other = f" The purchases are priced in {' and '.join(others)} orbs; no exchange rate is assumed." if others else ""
    field = _COST_FIELD.get(currency)
    # Purchases take exalted or divine prices only. A chaos price cannot be checked, and is not converted.
    fix = (f" List purchases with {field}, or drop the claim." if field else
           f" Purchases are priced only in exalted or divine orbs and no exchange rate is assumed, so a {currency} price "
           "cannot be checked. Say it is unchecked, or drop it.")
    other = other if field else ""
    if budget:
        if limit is not None and high > limit * 1.05:
            return "price_claim_mismatch", f"'{_quote(clause, m)}' states a budget of {shown} {currency}, but the player's limit is {limit:g} {currency}."
        if totals and max(totals) > high * 1.05:
            return "price_claim_mismatch", (f"'{_quote(clause, m)}' states a budget of {shown} {currency}, but the purchases priced in "
                                            f"{currency} orbs add up to {max(totals):g}{where}.")
        if limit is not None or totals:
            return None
        return "unpriced_budget_claim", (f"'{_quote(clause, m)}' states a budget of {shown} {currency}, but no purchase{where} is priced in "
                                         f"{currency} orbs and the player gave no {currency} limit.{other}{fix}")
    if not totals:
        return "unpriced_budget_claim", (f"'{_quote(clause, m)}' quotes {shown} {currency}, but no purchase{where} is priced in {currency} orbs."
                                         f"{other}" + (" A budget limit does not show what the gear costs." if field else "") + fix)
    candidates = totals + singles + [sum(totals[: i + 1]) for i in range(len(totals))]
    if any(low / 1.25 <= c <= high * 1.25 for c in candidates):
        return None
    return "price_claim_mismatch", (f"'{_quote(clause, m)}' quotes {shown} {currency}, but the purchases priced in {currency} orbs add up to "
                                    f"{', '.join(f'{t:g}' for t in totals)}{where}. Correct the price or the purchases.")


def _check_unmeasured_claims(report: _Report, spec: Any, stages: list[Any]) -> None:
    """Prose may not present an estimate as measured: damage above what PoB2 measured, max hits PoB2 did not
    find, Impale or charge counts, trigger effects PoB2 does not model, mana sustain nobody measured and prices
    no purchase backs. Each stage summary is held to its own stage; guide-wide text to all of them."""
    defense = {id(st): _dict(_dict(getattr(st, "live_stats", None)).get("defense")) for st in stages}
    unmodeled = {
        _text(g.get("mechanic")).lower()
        for st in stages for g in (getattr(st, "damage_gaps", None) if isinstance(getattr(st, "damage_gaps", None), list) else [])
        if isinstance(g, dict) and g.get("counted_in") == "none" and _text(g.get("mechanic"))
    }
    unmodeled_re = _names_pattern(m for m in unmodeled if len(m) > 3 and m not in ("damage", "extra hits", "critical hits"))
    skills = _names_pattern(_active_gem(s) for st in stages for s in getattr(st, "skills", None) or [])
    step_skill = {s.path: s.skill for phase in ("mapping", "bossing") for s in _rotation_steps(spec, phase)}
    endgame_summaries = {f"stages[{i}].summary" for i, st in enumerate(stages)
                         if str(getattr(st, "stage_type", "") or "") in ("endgame", "pinnacle")}
    for path, text in _prose_fields(spec, stages):
        own = _path_stages(path, stages)
        here = path.startswith("stages[")
        measured = [v for v in (measured_dps(st) for st in own) if v]
        ceiling = max(measured) if measured else None
        credited = max((v for st in own for v in _pob2_numbers(st)), default=0.0)
        credited_full = max((v for st in own for v in _pob2_numbers(st, full=True)), default=0.0)
        fulls = [v for st in own if (v := _number(_dict(_dict(getattr(st, "live_stats", None)).get("offense")).get("full_dps")))]
        damage, hits, mechanics, mana, prices = [], [], [], [], []
        for clause in _clauses(text):
            # "Roughly 20 divines" is still a price: hedging a cost does not price it.
            if not path.startswith("how_to_play") and not re.search(r"\bassum\w*\s+(?:a\s+|the\s+)?budget\b", clause, re.I):
                for m in _PRICE_RE.finditer(clause):
                    if problem := _price_problem(spec, own, clause, m, here):
                        prices.append(problem)
                if path in endgame_summaries and (found := _COST_WORD_RE.search(clause)) and not any(_priced_rows(own)):
                    prices.append(("unpriced_budget_claim", f"'{_quote(clause, found)}' describes the cost, but no purchase on this stage has a "
                                                            "price. List purchases with cost_exalted or cost_divines, or drop the claim."))
            # Each claim is read with its own provenance: a hedge covers the number it is written with, never the
            # rest of the clause ("Roughly 1.30M DPS with 100% mana sustain and 9.9k Phys Max Hit" hedges nothing).
            # Each comma-separated part says where its own number comes from: "PoB2 models 145k mapping".
            for part in _parts(clause) if _DAMAGE_WORD_RE.search(clause) else []:
                attributed = bool(_ATTRIBUTED_RE.search(part)) and not _DISOWNED_RE.search(part)
                full = credited_full if _FULL_WORDS_RE.search(part) else credited
                for m in _PROSE_AMOUNT_RE.finditer(part):
                    if not _is_million(part, m):
                        continue
                    value, after = _amount(m.group(1), m.group(2)), part[m.end():]
                    per_hit = _PER_HIT_AFTER_RE.match(after)
                    if not m.group(2) and value < 10_000 or _NOT_DAMAGE_AFTER_RE.match(after):
                        continue
                    if per_hit and not re.search(r"\b(?:dps|damage per second)\b", per_hit.group(), re.I):
                        continue
                    if _hedged(part, m.start(), m.end()):
                        continue  # the number calls itself an estimate
                    if attributed and full and value <= full * 1.05:
                        continue  # a number PoB2 reported, named as PoB2's (Full DPS only when called Full DPS)
                    if _FULL_WORDS_RE.search(after[:40]) and any(abs(value - f) <= f * 0.05 for f in fulls):
                        continue  # "252,510 Full DPS": PoB2's own Full DPS, named as such
                    if ceiling is None or value > ceiling * 1.05:
                        damage.append((value, _quote(part, m)))
                        break
            for value, kind, m in _hit_claims(clause):
                if _hedged_at(clause, m):
                    continue
                # "7,546 Phys Max Hit (~9.9k with Ward)": the number in brackets is the claim.
                keys = _HIT_KEYS.get(kind) or tuple(k for ks in _HIT_KEYS.values() for k in ks)
                best = max((_number(defense[id(st)].get(k)) or 0.0 for st in own for k in keys), default=0.0)
                if best and value > best * 1.05:
                    hits.append((value, best, _quote(clause, m)))
            trigger = _TRIGGER_RE.search(clause) if unmodeled_re and unmodeled_re.search(clause) else None
            if (found := _EXTRACTION_RE.search(clause) or _RETENTION_RE.search(clause) or trigger) and not _hedged_at(clause, found):
                noun = next((g for g in found.groups() if g), "") if found.re is not _TRIGGER_RE else unmodeled_re.search(clause).group(0)
                noun = re.sub(r"s$", "", " ".join(noun.lower().split()))
                named = [m.group(0) for m in skills.finditer(clause)] if skills else []
                if not _supports_mechanic(own, [noun, *named, step_skill.get(path, "")]):
                    mechanics.append(_quote(clause, found))
            if found := (_MANA_CLAIM_RE.search(clause) if re.search(r"\bmana\b", clause, re.I) else None):
                if not _hedged_at(clause, found) and (reason := _mana_doubt(own, clause)):
                    mana.append((_quote(clause, found), reason))
        where = "this stage" if here else "any stage"
        if damage:
            value, clause = max(damage)
            message = (f"'{clause}' claims {value:,.0f} damage, above the {ceiling:,.0f} PoB2 measured for {where}. "
                       if ceiling is not None else f"'{clause}' claims {value:,.0f} damage, but no tool measured damage for {where}. ")
            report.add("warning", "unmeasured_headline_damage", path,
                       message + "Call it an estimate from the game's rules next to the number, and lead with the measured figure.")
        for value, best, clause in hits[:1]:
            report.add(
                "warning", "unmeasured_defense_claim", path,
                f"'{clause}' claims a max hit of {value:,.0f}, but PoB2 measured at most {best:,.0f}. "
                "Quote the measured max hit, or say the rest is an unmeasured estimate.",
            )
        if mechanics:
            report.add(
                "warning", "unmeasured_mechanic_claim", path,
                f"No tool or recorded test supports: '{'; '.join(dict.fromkeys(mechanics[:3]))}'. "
                "Say these counts, kept charges and triggered effects are estimates from the game's rules, or record them in game.",
            )
        for clause, reason in mana[:1]:
            report.add(
                "warning", "unmeasured_mana_claim", path,
                f"'{clause}' says mana keeps up, but {reason}. Say the mana is unmeasured, or measure it over the rotation.",
            )
        for code in ("unpriced_budget_claim", "price_claim_mismatch"):
            if message := next((msg for c, msg in prices if c == code), None):
                report.add("warning", code, path, message)


def _check_profile_mana(report: _Report, stages: list[Any]) -> None:
    """A damage profile written from PoB2's 0 mana for a skill whose cost PoB2 does not measure ("5x Plasma Blast
    shots (7.66s, 0 Mana)", "+28.8 Mana net surplus") states mana nobody measured. The text is kept as written; the
    page marks it unverified (guide_preflight.unmeasured_mana_claims), and the author is told to measure it."""
    for i, st in enumerate(stages):
        live = getattr(st, "live_stats", None)
        for key, profile in _dict(getattr(st, "damage_profiles", None)).items():
            skill, stale = unmeasured_mana_claims(profile, live)
            if stale:
                report.add(
                    "warning", "unmeasured_mana_claim", f"stages[{i}].damage_profiles.{key}",
                    f"'{_quote(stale[0])}' states mana for the {key} figure, but PoB2 reads 0 mana per use for {skill}, "
                    "which is not a measurement of its cost, so these mana figures and the timing worked out with them are "
                    "unverified. The page marks them so. Measure the cost in game or over the rotation, then update them.",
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
    _check_unmeasured_claims(report, spec, stages)
    _check_profile_mana(report, stages)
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
