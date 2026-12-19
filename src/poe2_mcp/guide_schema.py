"""Standardized Maxroll-style BuildGuideSpec schema and POE2GUIDE1: agent-to-agent share codec."""

from __future__ import annotations

import base64
import re
import zlib
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator


_GUIDE_CODE_RE = re.compile(r"POE2(?:GUIDE|VIEW)1:([A-Za-z0-9_-]+=*)")
PUBLIC_VIEWER_BASE_URL = "https://2kew.github.io/poe2-theorycraft-mcp/"


class SkillGroupSpec(BaseModel):
    label: str
    gems: list[str]
    spirit_cost: float = 0.0
    role: str = "Main"
    weapon_set: str = ""
    notes: str = ""


class GearSlotPriority(BaseModel):
    slot: str
    target_base: str = ""
    unique_option: str = ""
    priority_stats: list[str] = Field(default_factory=list)
    rune_or_soul_core: str = ""
    trade_url: str = ""


class ChecklistItem(BaseModel):
    id: str
    label: str
    required: bool = True
    category: str = "swap"


class LevelingStep(BaseModel):
    id: str
    level: str
    zone_or_quest: str = ""
    headline: str
    uncut_picks: list[str] = Field(default_factory=list)
    socket_changes: list[str] = Field(default_factory=list)
    # What the player actually uses when this step starts, so requirements can be checked against `level`.
    gem_levels: dict[str, int] = Field(default_factory=dict)
    gear_bases: list[str] = Field(default_factory=list)
    passive_tip: str = ""
    gear_or_vendor_tip: str = ""
    combat_tip: str = ""


class ProgressionStageSpec(BaseModel):
    stage_id: str
    label: str
    level_range: str
    stage_type: str = "endgame"
    summary: str = ""
    pob_code: str = ""
    build_id: str | None = None
    live_stats: dict[str, Any] = Field(default_factory=dict)
    scenarios: dict[str, Any] = Field(default_factory=dict)
    feel_audit: dict[str, Any] = Field(default_factory=dict)
    # Keyed ordinary / buffed / rotation; each holds dps, skill, variant, enemy, assumptions, method.
    # dps is null when PoB2 does not model the damage. total_damage (number or [low, high]) is one whole burst combo.
    damage_profiles: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Each entry holds mechanic, source, action, when.
    mechanic_upkeep: list[dict[str, Any]] = Field(default_factory=list)
    # Damage PoB2 leaves out. Each entry holds mechanic, effect, handled, counted_in, adds.
    damage_gaps: list[dict[str, Any]] = Field(default_factory=list)
    # Filled in by publishing: one trade site search per equipped item, keyed by PoB2 slot name.
    trade_searches: dict[str, dict[str, Any]] = Field(default_factory=dict)
    purchases: list[dict[str, Any]] = Field(default_factory=list)
    player_limits: dict[str, Any] = Field(default_factory=dict)
    mapping_uptime: float | None = Field(default=None, ge=0, le=1, strict=True)
    mapping_skills: list[str] = Field(default_factory=list)
    scorecard_enemy: Literal["Boss", "Pinnacle", "Uber"] | None = None
    active_seconds: float = Field(default=1.0, strict=True, gt=0, allow_inf_nan=False)
    period_seconds: float = Field(default=4.0, strict=True, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_action_window(self):
        if self.active_seconds > self.period_seconds:
            raise ValueError("active_seconds cannot exceed period_seconds")
        return self

    # Highest price per item in trade links, independent of the total purchase budget.
    trade_budget: float | None = Field(default=None, gt=0)
    # True allows gear that cannot normally be obtained; every rendered output is marked as hypothetical.
    simulation_only: bool = False
    skills: list[SkillGroupSpec] = Field(default_factory=list)
    leveling_steps: list[LevelingStep] = Field(default_factory=list)
    passive_milestones: list[str] = Field(default_factory=list)
    allocation_order: list[int] = Field(default_factory=list)
    attr_overrides: dict[str, str] = Field(default_factory=dict)
    weapon_set_1: list[int] = Field(default_factory=list)
    weapon_set_2: list[int] = Field(default_factory=list)
    ascendancy_order: list[str] = Field(default_factory=list)
    gear_priorities: list[GearSlotPriority] = Field(default_factory=list)
    easy_upgrades: list[str] = Field(default_factory=list)
    # What the checks would change but the guide keeps, with the reason players read: "spirit", "anoint" or a slot name.
    kept_on_purpose: dict[str, str] = Field(default_factory=dict)
    swap_checklist: list[ChecklistItem] = Field(default_factory=list)


class VerificationTest(BaseModel):
    id: str
    title: str
    steps: str | list[str]  # a list is stored as one numbered text
    expected: str
    risk_level: str = "medium"

    @field_validator("steps", mode="before")
    @classmethod
    def _numbered_steps(cls, value: Any) -> Any:
        """Steps given as a list read as one numbered text."""
        if isinstance(value, list):
            return "\n".join(f"{n}. {str(s).strip()}" for n, s in enumerate(value, 1) if str(s).strip())
        return value


class BuildGuideSpec(BaseModel):
    schema_version: str = "1.0"
    slug: str
    title: str
    subtitle: str = ""
    core_mechanic: str = ""
    patch: str = "1.0.0"
    base_class: str
    player_limits: dict[str, Any] = Field(default_factory=dict)
    requested_weapon: str = ""  # Only set for a player who wants this weapon throughout.
    ascendancy: str
    endgame_pivot_ascendancy: str | None = None
    budget: str = ""  # blank shows as "not stated"
    covers_only: str = ""  # what a deliberately partial guide covers, shown to players
    playstyle_tags: list[str] = Field(default_factory=list)
    overview: str = ""
    how_to_play: dict[str, Any] = Field(default_factory=dict)
    mechanic_proof: list[str] = Field(default_factory=list)
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    scorecard: dict[str, Any] = Field(default_factory=dict)
    stages: list[ProgressionStageSpec] = Field(default_factory=list)
    verification_tests: list[VerificationTest] = Field(default_factory=list)
    author: str = "poe2-theorycraft"
    # Written by publishing (see guide_preflight); anything supplied by an author is replaced.
    validation_findings: list[dict[str, Any]] = Field(default_factory=list)

    @model_validator(mode="after")
    def _carry_limits(self) -> BuildGuideSpec:
        from poe2_mcp.player_limits import normalize_limits

        limits = normalize_limits(self.player_limits)
        for stage in self.stages:
            for key, value in normalize_limits(stage.player_limits).items():
                if key in limits and limits[key] != value:
                    raise ValueError(f"Conflicting player_limits.{key} on stage {stage.stage_id}")
                limits[key] = value
        self.player_limits = limits
        return self

    @field_validator("schema_version", mode="before")
    @classmethod
    def _version_text(cls, value: Any) -> Any:
        return str(value) if isinstance(value, (int, float)) else value

    @field_validator("how_to_play")
    @classmethod
    def _rotation_text_to_list(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Some guides give a rotation as one string; renderers and checks expect a list of steps."""
        return {
            k: [v] if k in ("mapping", "bossing", "tips") and isinstance(v, (str, dict)) else v for k, v in value.items()
        }


def encode_guide_share_code(spec: BuildGuideSpec) -> str:
    """Compress & encode a BuildGuideSpec into a portable POE2GUIDE1: token."""
    payload = spec.model_dump_json(exclude_none=True)
    compressed = zlib.compress(payload.encode("utf-8"), level=9)
    b64 = base64.urlsafe_b64encode(compressed).decode("ascii")
    return f"POE2GUIDE1:{b64}"


def encode_guide_view_code(spec: BuildGuideSpec) -> str:
    """Encode a compact URL-safe POE2VIEW1: token (~4-9 KB) for the static GitHub Pages viewer.

    Strips bulky raw PoB2 XML (`pob_code`) and redundant `live_stats.skills`/`equipment` while
    preserving `allocated_node_ids`, `attr_overrides`, stats, skills, gear cards, and easy upgrades.
    """
    from poe2_mcp.tree_layout import extract_pob_allocated_ids, extract_pob_attr_overrides, extract_pob_weapon_sets
    from poe2_mcp.web_guide import _extract_pob_equipped_items, _load_sorted_base_names

    data = spec.model_dump(exclude_none=True)
    for st in data.get("stages", []):
        pob_code = st.get("pob_code") or ""
        ls = st.get("live_stats") or {}
        if isinstance(ls, dict):
            if pob_code:
                ls["view_gear"] = _extract_pob_equipped_items(pob_code, _load_sorted_base_names())
            char = ls.get("character") if isinstance(ls.get("character"), dict) else {}
            if pob_code and not char.get("allocated_node_ids"):
                pob_nodes = extract_pob_allocated_ids(pob_code)
                if pob_nodes:
                    char["allocated_node_ids"] = pob_nodes
            if pob_code and not st.get("attr_overrides"):
                attrs = extract_pob_attr_overrides(pob_code)
                if attrs:
                    st["attr_overrides"] = attrs
            if pob_code and not st.get("weapon_set_1") and not st.get("weapon_set_2"):
                ws1, ws2 = extract_pob_weapon_sets(pob_code)
                if ws1:
                    st["weapon_set_1"] = ws1
                if ws2:
                    st["weapon_set_2"] = ws2
            for drop_k in ("skills", "equipment", "inferred_base_flags"):
                ls.pop(drop_k, None)
            if char:
                ls["character"] = char
            st["live_stats"] = ls
        st["pob_code"] = ""
    raw_json = __import__("json").dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = zlib.compress(raw_json, level=9)
    b64 = base64.urlsafe_b64encode(compressed).decode("ascii").rstrip("=")
    return f"POE2VIEW1:{b64}"


def format_guide_share_url(spec: BuildGuideSpec, base_url: str = PUBLIC_VIEWER_BASE_URL) -> str:
    """Build a clickable zero-backend GitHub Pages URL decoding the guide client-side."""
    root = base_url.rstrip("/") + "/"
    return f"{root}#{encode_guide_view_code(spec)}"


_MAX_GUIDE_BYTES = 20 * 1024 * 1024


def decode_guide_share_code(text: str) -> BuildGuideSpec:
    """Extract and decode a POE2GUIDE1: or POE2VIEW1: token from raw code, URL, or chat text."""
    m = _GUIDE_CODE_RE.search((text or "").strip())
    if not m:
        raise ValueError("No valid POE2GUIDE1: or POE2VIEW1: share code found in input.")
    token = m.group(1)
    pad = (-len(token)) % 4
    if pad:
        token += "=" * pad
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    stream = zlib.decompressobj()
    json_bytes = stream.decompress(raw, _MAX_GUIDE_BYTES + 1)
    if len(json_bytes) > _MAX_GUIDE_BYTES:
        raise ValueError("This guide code unpacks to more than 20 MiB, so it was not loaded.")
    if not stream.eof:
        raise ValueError("This guide code is cut off. Copy the whole code and try again.")
    return BuildGuideSpec.model_validate_json(json_bytes.decode("utf-8"))


def format_agent_share_snippet(spec: BuildGuideSpec, share_code: str) -> str:
    """Format a copy-paste message any player can give to another PoE2 agent."""
    return (
        f"Load this PoE2 {spec.patch} build guide ('{spec.title}' - {spec.base_class}/{spec.ascendancy}) "
        f"via `import_build_guide` so we can track, customize, or simulate it live:\n{share_code}"
    )
