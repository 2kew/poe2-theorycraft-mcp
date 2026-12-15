"""Standardized Maxroll-style BuildGuideSpec schema and POE2GUIDE1: agent-to-agent share codec."""

from __future__ import annotations

import base64
import re
import zlib
from typing import Any

from pydantic import BaseModel, Field


_GUIDE_CODE_RE = re.compile(r"POE2GUIDE1:([A-Za-z0-9_-]+=*)")


class SkillGroupSpec(BaseModel):
    label: str
    gems: list[str]
    spirit_cost: float = 0.0
    role: str = "Main"
    notes: str = ""


class GearSlotPriority(BaseModel):
    slot: str
    target_base: str = ""
    unique_option: str = ""
    priority_stats: list[str] = Field(default_factory=list)
    rune_or_soul_core: str = ""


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
    skills: list[SkillGroupSpec] = Field(default_factory=list)
    leveling_steps: list[LevelingStep] = Field(default_factory=list)
    passive_milestones: list[str] = Field(default_factory=list)
    allocation_order: list[int] = Field(default_factory=list)
    ascendancy_order: list[str] = Field(default_factory=list)
    gear_priorities: list[GearSlotPriority] = Field(default_factory=list)
    easy_upgrades: list[str] = Field(default_factory=list)
    swap_checklist: list[ChecklistItem] = Field(default_factory=list)


class VerificationTest(BaseModel):
    id: str
    title: str
    steps: str
    expected: str
    risk_level: str = "medium"


class BuildGuideSpec(BaseModel):
    schema_version: str = "1.0"
    slug: str
    title: str
    subtitle: str = ""
    core_mechanic: str = ""
    patch: str = "1.0.0"
    base_class: str
    ascendancy: str
    endgame_pivot_ascendancy: str | None = None
    budget: str = "league_start"
    playstyle_tags: list[str] = Field(default_factory=list)
    overview: str = ""
    mechanic_proof: list[str] = Field(default_factory=list)
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    scorecard: dict[str, Any] = Field(default_factory=dict)
    stages: list[ProgressionStageSpec] = Field(default_factory=list)
    verification_tests: list[VerificationTest] = Field(default_factory=list)
    author: str = "poe2-theorycraft"


def encode_guide_share_code(spec: BuildGuideSpec) -> str:
    """Compress & encode a BuildGuideSpec into a portable POE2GUIDE1: token."""
    payload = spec.model_dump_json(exclude_none=True)
    compressed = zlib.compress(payload.encode("utf-8"), level=9)
    b64 = base64.urlsafe_b64encode(compressed).decode("ascii")
    return f"POE2GUIDE1:{b64}"


def decode_guide_share_code(text: str) -> BuildGuideSpec:
    """Extract and decode a POE2GUIDE1: token from raw code or surrounding chat text."""
    m = _GUIDE_CODE_RE.search((text or "").strip())
    if not m:
        raise ValueError("No valid POE2GUIDE1: share code found in input.")
    token = m.group(1)
    pad = (-len(token)) % 4
    if pad:
        token += "=" * pad
    raw = base64.urlsafe_b64decode(token.encode("ascii"))
    json_bytes = zlib.decompress(raw)
    return BuildGuideSpec.model_validate_json(json_bytes.decode("utf-8"))


def format_agent_share_snippet(spec: BuildGuideSpec, share_code: str) -> str:
    """Format a copy-paste message any player can give to another PoE2 agent."""
    return (
        f"Load this PoE2 {spec.patch} build guide ('{spec.title}' - {spec.base_class}/{spec.ascendancy}) "
        f"via `import_build_guide` so we can track, customize, or simulate it live:\n{share_code}"
    )
