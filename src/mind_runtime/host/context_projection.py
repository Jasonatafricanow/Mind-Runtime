"""Host-facing noise reduction and configurable section projection for turn_context_block.

Mind-Runtime's internal ``SURFACE_V1`` pipeline (``DecisionContextCompiler`` and
``DeterministicContextRenderer``) always produces and audits the complete
isolation-verified bundle for OW traceability and core invariants.

This module sits purely at the HTTP host projection boundary so foreground hosts
with a strong persona prompt (e.g. ``SOUL.md``) can suppress zero-gain boilerplate
(``[ACTION] selected_action: text_message``, ``[PERSONA_STYLE]``, baseline
``[SURFACE_GUIDANCE]``, and ``schedule_norm_relevance: normal``) without touching
core cognitive or isolation invariants.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from mind_runtime.contracts import (
    ProjectedMindState,
    RuntimeState,
    Scope,
    ScopeDomain,
    SyncFields,
)
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.dynamics.policies import ContinuousReturnToBaselinePolicy
from mind_runtime.expression.expression_map import map_surface_to_qualitative_guidance
from mind_runtime.expression.renderer import DeterministicContextRenderer
from mind_runtime.surface.cognition import project_surface_for_cognition
from mind_runtime.surface.projector import DeterministicSurfaceProjector

# Qualitative natural-language tone cues for significant fast-state shifts away
# from persona baseline. Strictly free of internal dimension names or floats so
# provider information isolation invariants always hold.
_AFFECT_SHIFT_CUES: dict[str, dict[str, str]] = {
    "agent.affect.excitement": {
        "high": "心境偏雀跃轻快，语气可以自然带点兴致和活力",
        "strong_high": "此刻兴致很高、明显雀跃，回应可以更鲜活热络",
        "low": "兴致略低，节奏放缓些、不必硬撑热闹",
    },
    "agent.affect.closeness_craving": {
        "high": "此刻很想靠近亲近，说话可以更软、更贴近一点",
        "strong_high": "此刻非常想黏着亲近，语气自然流露柔软与依恋",
        "low": "略微保留一点空间感，不必过度粘腻",
    },
    "agent.affect.longing": {
        "high": "有点想念牵挂，语气里可以自然流露一点在意",
        "strong_high": "想念和牵挂比较明显，回应里带点久别重逢的温热",
        "low": "刚聊得比较满足安心，状态舒展平稳",
    },
    "agent.affect.curiosity": {
        "high": "对刚才聊的话题挺有好奇心，可以自然顺着多问一两句",
        "strong_high": "对当前话题好奇心很强，可以主动追问细节展开聊",
    },
    "agent.affect.sharing_urge": {
        "high": "有分享欲，除了接话也可以自然抛一点自己的想法或小细节",
        "strong_high": "很想和对方多聊点自己的想法，回应可以主动延展一点",
    },
    "agent.affect.sadness": {
        "high": "心里略有一点低落委屈，语气轻缓真实、不用强装开心",
        "strong_high": "情绪明显有些低落难过，回应放慢、坦诚流露柔软和在意",
    },
    "agent.affect.anger": {
        "high": "心里有点介意或不痛快，可以直白表达底线、不必一味顺着说",
        "strong_high": "明显有些生气或被触到边界，态度直接坚定、不敷衍带过",
    },
    "agent.affect.irritation": {
        "high": "略有一点烦躁耐性变薄，说话利落直接些、少绕弯子",
        "strong_high": "当下耐性偏低、有点不耐烦，回应简短直率即可",
    },
    "agent.affect.anxiety": {
        "high": "心里有点惦记或拿不准，会更在意确认对方的状态与安心感",
        "strong_high": "有些担心紧绷，回应里自然流露关切与确认感",
    },
    "agent.affect.diligence_pressure": {
        "high": "心里记挂着还没落地的约定或事项，记得自然跟进一下",
        "strong_high": "对未完成约定牵挂较深，可以主动提醒或推进落实",
    },
}


_CADENCE_CUES: dict[str, str] = {
    "lively_burst": "回复节奏可以轻快些，适合拆成两三句短话带点随想",
    "restrained_brief": "回复保持克制简短，单段直说即可，不必强撑热闹",
}


def compute_affect_behavior_signals(
    state_snapshots: Mapping[str, tuple[float, datetime]],
    persona: PersonaProfile,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Derive qualitative behavioral action hints from decayed fast affect states.

    Strictly returns discrete flags/labels (never raw floats) so hosts can
    trigger cooling-off restraint, mood-congruent memory recall, voice/cadence
    variation, background curiosity/diligence checks, or private reflection.
    """
    policy = ContinuousReturnToBaselinePolicy()
    deltas: dict[str, float] = {}
    for profile in persona.dimensions:
        snap = state_snapshots.get(profile.dimension)
        if snap is None:
            deltas[profile.dimension] = 0.0
            continue
        raw_val, updated_at = snap
        elapsed = now - updated_at
        if elapsed < timedelta(0):
            elapsed = timedelta(0)
        decayed = policy.apply(profile.dimension, profile, raw_val, elapsed)
        deltas[profile.dimension] = decayed - profile.baseline

    d_anger = deltas.get("agent.affect.anger", 0.0)
    d_irrit = deltas.get("agent.affect.irritation", 0.0)
    d_sad = deltas.get("agent.affect.sadness", 0.0)
    d_anx = deltas.get("agent.affect.anxiety", 0.0)
    d_excite = deltas.get("agent.affect.excitement", 0.0)
    d_close = deltas.get("agent.affect.closeness_craving", 0.0)
    d_long = deltas.get("agent.affect.longing", 0.0)
    d_curious = deltas.get("agent.affect.curiosity", 0.0)
    d_share = deltas.get("agent.affect.sharing_urge", 0.0)
    d_dilig = deltas.get("agent.affect.diligence_pressure", 0.0)

    cooling_off = (d_anger >= 0.22) or (d_irrit >= 0.22)
    negative_high = cooling_off or (d_sad >= 0.18) or (d_anger >= 0.16) or (d_irrit >= 0.16)

    prefer_voice = (
        not negative_high
        and (d_close >= 0.14 or d_long >= 0.14 or d_excite >= 0.15)
    )

    if negative_high:
        cadence_style = "restrained_brief"
    elif d_excite >= 0.18 or d_share >= 0.18:
        cadence_style = "lively_burst"
    else:
        cadence_style = "normal"

    recall_bias: str | None = None
    if d_anger >= 0.16 or d_anx >= 0.18:
        recall_bias = "boundary_context"
    elif d_long >= 0.14 or d_close >= 0.14:
        recall_bias = "warm_memories"

    proactive_hooks: list[str] = []
    if d_curious >= 0.18:
        proactive_hooks.append("curiosity_explore")
    if d_dilig >= 0.14:
        proactive_hooks.append("diligence_followup")
    if d_anx >= 0.16:
        proactive_hooks.append("anxiety_care_check")
    if d_sad >= 0.20:
        proactive_hooks.append("sadness_private_journal")

    return {
        "cooling_off": cooling_off,
        "prefer_voice": prefer_voice,
        "cadence_style": cadence_style,
        "recall_bias": recall_bias,
        "proactive_hooks": proactive_hooks,
    }


def compute_affect_shift_cues(
    state_snapshots: Mapping[str, tuple[float, datetime]],
    persona: PersonaProfile,
    *,
    now: datetime,
    threshold: float = 0.16,
    strong_threshold: float = 0.30,
    max_cues: int = 2,
) -> tuple[str, ...]:
    """Derive up to ``max_cues`` qualitative tone cues for significant fast-state shifts.

    Applies continuous return-to-baseline decay up to ``now`` so cues always
    reflect the live decayed affect state rather than stale committed values.
    Returns an empty tuple when all dimensions remain near baseline.
    """
    if not state_snapshots or max_cues < 1:
        return ()
    policy = ContinuousReturnToBaselinePolicy()
    candidates: list[tuple[float, str, str]] = []
    for profile in persona.dimensions:
        snap = state_snapshots.get(profile.dimension)
        if snap is None:
            continue
        raw_val, updated_at = snap
        elapsed = now - updated_at
        if elapsed < timedelta(0):
            elapsed = timedelta(0)
        decayed = policy.apply(profile.dimension, profile, raw_val, elapsed)
        delta = decayed - profile.baseline
        if abs(delta) < threshold:
            continue
        cue_map = _AFFECT_SHIFT_CUES.get(profile.dimension)
        if not cue_map:
            continue
        if delta > 0:
            is_strong = delta >= strong_threshold and "strong_high" in cue_map
            key = "strong_high" if is_strong else "high"
        else:
            key = "low"
        cue = cue_map.get(key)
        if cue:
            candidates.append((abs(delta), profile.dimension, cue))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return tuple(cue for _, _, cue in candidates[:max_cues])


def compute_baseline_guidance(
    persona: PersonaProfile,
    *,
    runtime_id: str,
) -> dict[str, str]:
    """Derive the persona's equilibrium qualitative Surface guidance bundle.

    Evaluates the canonical Surface projector once with every affect dimension
    at its declared ``baseline`` so ``delta`` guidance mode can suppress
    unchanged baseline boilerplate while still surfacing genuine affect shifts.
    """
    if not persona.is_surface_eligible:
        return {}
    now = datetime(2026, 1, 1, tzinfo=UTC)
    agent_scope = Scope(
        domain=ScopeDomain.AGENT,
        agent_id=persona.persona_id,
        persona_id=persona.persona_id,
    )
    states = tuple(
        RuntimeState(
            state_id=f"baseline-{d.dimension}",
            scope=agent_scope,
            dimension=d.dimension,
            value=float(d.baseline),
            status="active",
            valid_from=now,
            valid_until=None,
            relevant_until=None,
            last_observed_at=now,
            evidence_refs=(),
            transition_refs=(),
            updated_at=now,
            origin_runtime_id=runtime_id,
            version=1,
            sync=SyncFields(
                agent_scope,
                runtime_id,
                f"baseline-{d.dimension}",
                1,
                f"base-{d.dimension}",
            ),
        )
        for d in persona.dimensions
    )
    proj_id = f"baseline-proj-{runtime_id}"
    projected = ProjectedMindState(
        projection_id=proj_id,
        scope=agent_scope,
        origin_runtime_id=runtime_id,
        projected_states=states,
        sync=SyncFields(agent_scope, runtime_id, proj_id, 1, f"idem-{proj_id}"),
        committed=False,
    )
    surface = project_surface_for_cognition(
        surface_port=DeterministicSurfaceProjector(),
        persona=persona,
        projected=projected,
        runtime_id=runtime_id,
        scope=agent_scope,
        interaction_or_tick_ref=f"interaction:baseline-{runtime_id}",
    )
    if surface is None or surface.status != "AVAILABLE":
        return {}
    return map_surface_to_qualitative_guidance(surface)

_VALID_PROFILES = frozenset({"full", "lean", "minimal"})
_VALID_GUIDANCE_MODES = frozenset({"always", "delta", "off"})
_SECTION_HEADER_RE = re.compile(r"^\[([A-Z0-9_]+)\]$")
_KV_LINE_RE = re.compile(
    r"^- (?:(?:\[DATA\]|\[UNTRUSTED_DATA\]|\[APPRAISAL_DATA\]) )?([^:]+):\s*(.*)$"
)


@dataclass(frozen=True)
class HostInjectionConfig:
    """Controls which rendered sections are forwarded in ``turn_context_block``."""

    profile: str = "full"
    surface_guidance_mode: str | None = None
    omit_sections: frozenset[str] = frozenset()
    omit_default_chat_action: bool | None = None
    omit_normal_schedule_norm: bool | None = None

    def __post_init__(self) -> None:
        if self.profile not in _VALID_PROFILES:
            raise ValueError(
                f"invalid inject profile {self.profile!r}; "
                f"expected one of {sorted(_VALID_PROFILES)}"
            )
        if (
            self.surface_guidance_mode is not None
            and self.surface_guidance_mode not in _VALID_GUIDANCE_MODES
        ):
            raise ValueError(
                f"invalid surface_guidance_mode {self.surface_guidance_mode!r}; "
                f"expected one of {sorted(_VALID_GUIDANCE_MODES)}"
            )

    @property
    def effective_guidance_mode(self) -> str:
        if self.surface_guidance_mode is not None:
            return self.surface_guidance_mode
        if self.profile == "full":
            return "always"
        if self.profile == "lean":
            return "delta"
        return "off"

    @property
    def effective_omit_sections(self) -> frozenset[str]:
        base: set[str] = set(s.strip().upper() for s in self.omit_sections if s.strip())
        if self.profile in ("lean", "minimal"):
            base.add("PERSONA_STYLE")
        if self.effective_guidance_mode == "off":
            base.add("SURFACE_GUIDANCE")
        return frozenset(base)

    @property
    def effective_omit_default_chat_action(self) -> bool:
        if self.omit_default_chat_action is not None:
            return self.omit_default_chat_action
        return self.profile in ("lean", "minimal")

    @property
    def effective_omit_normal_schedule_norm(self) -> bool:
        if self.omit_normal_schedule_norm is not None:
            return self.omit_normal_schedule_norm
        return self.profile in ("lean", "minimal")

    @classmethod
    def from_env(cls, *, default_profile: str = "lean") -> HostInjectionConfig:
        raw_profile = os.environ.get("MR_INJECT_PROFILE", default_profile).strip().lower()
        profile = raw_profile if raw_profile in _VALID_PROFILES else default_profile

        raw_guidance = os.environ.get("MR_SURFACE_GUIDANCE_MODE", "").strip().lower()
        guidance_mode = raw_guidance if raw_guidance in _VALID_GUIDANCE_MODES else None

        raw_omit = os.environ.get("MR_OMIT_SECTIONS", "").strip()
        omit_sections = (
            frozenset(s.strip().upper() for s in raw_omit.split(",") if s.strip())
            if raw_omit
            else frozenset()
        )
        return cls(
            profile=profile,
            surface_guidance_mode=guidance_mode,
            omit_sections=omit_sections,
        )


def _parse_sections(rendered_text: str) -> list[tuple[str | None, list[str]]]:
    sections: list[tuple[str | None, list[str]]] = []
    current_name: str | None = None
    current_lines: list[str] = []
    for line in rendered_text.splitlines():
        match = _SECTION_HEADER_RE.match(line.strip())
        if match is not None:
            if current_name is not None or current_lines:
                sections.append((current_name, current_lines))
            current_name = match.group(1)
            current_lines = []
        else:
            if line.strip():
                current_lines.append(line)
    if current_name is not None or current_lines:
        sections.append((current_name, current_lines))
    return sections


def project_turn_context(
    rendered_text: str,
    *,
    config: HostInjectionConfig,
    baseline_guidance: Mapping[str, str] | None = None,
    affect_shift_cues: tuple[str, ...] = (),
    cadence_style: str = "normal",
    is_proactive: bool = False,
) -> str:
    """Filter low-gain boilerplate sections from a rendered ``turn_context_block``."""
    text = (rendered_text or "").strip()
    cadence_cue = _CADENCE_CUES.get(cadence_style, "")
    include_shifts = (bool(affect_shift_cues) or bool(cadence_cue)) and (
        config.effective_guidance_mode != "off"
    )
    if not text and not include_shifts:
        return ""
    if (
        not include_shifts
        and config.profile == "full"
        and not config.omit_sections
        and config.surface_guidance_mode in (None, "always")
        and not config.effective_omit_default_chat_action
        and not config.effective_omit_normal_schedule_norm
    ):
        return text

    omit_sections = config.effective_omit_sections
    guidance_mode = config.effective_guidance_mode
    out_lines: list[str] = []

    if text:
        for section_name, lines in _parse_sections(text):
            if section_name is None:
                out_lines.extend(lines)
                continue
            if section_name in omit_sections:
                continue

            kept: list[str] = []
            for line in lines:
                m = _KV_LINE_RE.match(line)
                key = m.group(1).strip() if m else ""
                val = m.group(2).strip() if m else ""

                if (
                    section_name == "ACTION"
                    and not is_proactive
                    and config.effective_omit_default_chat_action
                    and key == "selected_action"
                    and val == "text_message"
                ):
                    continue

                if (
                    section_name == "FACT"
                    and config.effective_omit_normal_schedule_norm
                    and key == "schedule_norm_relevance"
                    and val == "normal"
                ):
                    continue

                if section_name == "SURFACE_GUIDANCE" and guidance_mode == "delta":
                    if baseline_guidance is not None and key in baseline_guidance:
                        if val == baseline_guidance[key]:
                            continue
                kept.append(line)

            if kept:
                out_lines.append(f"[{section_name}]")
                out_lines.extend(kept)

    if include_shifts:
        out_lines.append("[MOOD_TONE]")
        for cue in affect_shift_cues:
            out_lines.append(f"- mood_shift: {cue}")
        if cadence_cue:
            out_lines.append(f"- reply_cadence: {cadence_cue}")

    result = "\n".join(out_lines).strip()
    if result:
        DeterministicContextRenderer.verify_provider_information_isolation(result)
    return result
