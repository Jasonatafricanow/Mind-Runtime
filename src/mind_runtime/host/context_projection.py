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
from datetime import UTC, datetime

from mind_runtime.contracts import (
    ProjectedMindState,
    RuntimeState,
    Scope,
    ScopeDomain,
    SyncFields,
)
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.expression_map import map_surface_to_qualitative_guidance
from mind_runtime.expression.renderer import DeterministicContextRenderer
from mind_runtime.surface.cognition import project_surface_for_cognition
from mind_runtime.surface.projector import DeterministicSurfaceProjector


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
    is_proactive: bool = False,
) -> str:
    """Filter low-gain boilerplate sections from a rendered ``turn_context_block``."""
    text = (rendered_text or "").strip()
    if not text:
        return ""
    if (
        config.profile == "full"
        and not config.omit_sections
        and config.surface_guidance_mode in (None, "always")
        and not config.effective_omit_default_chat_action
        and not config.effective_omit_normal_schedule_norm
    ):
        return text

    omit_sections = config.effective_omit_sections
    guidance_mode = config.effective_guidance_mode
    out_lines: list[str] = []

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

    result = "\n".join(out_lines).strip()
    if result:
        DeterministicContextRenderer.verify_provider_information_isolation(result)
    return result
