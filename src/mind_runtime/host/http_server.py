"""Multi-agent isolated HTTP server for Mind-Runtime (ADR-0034).

Provides a thin, language-agnostic FastAPI boundary so external Hosts
(such as Node.js `xiyue-pi` and `kayla-pi` gateways) can run full Mind-Runtime
turns without sharing SQLite files, in-memory state, persona traits, or
memory namespaces across agents.

Isolation & safety guarantees:
- Every `agent_id` gets its own dedicated storage directory
  `<storage_root>/<agent_id>/` (`facts`, `cognition_state`, `intents`, `delivery`).
- Every `agent_id` runs full `SURFACE_V1` compilation/rendering with qualitative
  `AffectExpressionRule` bands, durable Intent/Policy/Delivery handoff, and
  admitted `HISTORY` transport (no raw numeric affect or superseded scalar
  slow-state scores leak into Body prompts).
- Every `agent_id` gets its own single-thread executor (SQLite thread affinity)
  and non-blocking turn concurrency guard: an overlapping `begin_turn` while a
  non-expired turn is already active returns HTTP 409 immediately instead of
  deadlocking the worker thread; expired turns auto-abort on both `begin_turn`
  and `commit_turn` (`reason="turn_expired"`).
- Missing `message_id` is assigned a unique server-generated ID so consecutive
  turns in the same session never collide on `interaction_id`.
- `xiyue` and `kayla` load distinct PersonaProfile trait dimensions by default.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, MutableMapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from mind_runtime.binding_registry import BindingRegistry
from mind_runtime.cognition.modes import CognitiveMode
from mind_runtime.cognition.tick import (
    CognitiveTicker,
    PolicyFactReader,
    observation_fact_reader,
)
from mind_runtime.contracts import (
    AffectiveDimensionProfile,
    BehavioralDisposition,
    ExpressionDisposition,
    HostTurnStatus,
    InspirationMaterial,
    IntentStatus,
    PreviousExpression,
    Scope,
    ScopeDomain,
    StateDefinition,
    StateDomain,
    StateValueType,
    WakeSignal,
)
from mind_runtime.contracts.emotional_transition import EmotionalTransitionResult
from mind_runtime.contracts.intent import ReconsiderationPolicy
from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.context import (
    AffectBand,
    AffectExpressionRule,
    DecisionContextConfig,
)
from mind_runtime.expression.guards import (
    DeterministicExpressionGuardChain,
    ExpressionGuardConfig,
)
from mind_runtime.facts.persistence import SqliteFactBackend
from mind_runtime.homeostasis.policy import (
    FixedSalienceThresholdConfig,
    SalienceThresholdPolicy,
)
from mind_runtime.host.context_projection import (
    HostInjectionConfig,
    compute_affect_behavior_signals,
    compute_affect_shift_cues,
    compute_baseline_guidance,
    project_turn_context,
)
from mind_runtime.host.interaction_quantification import (
    build_interaction_quantification_payload,
    load_interaction_baseline,
)
from mind_runtime.host.memory_sync_outbox import MemorySyncOutbox
from mind_runtime.host.memory_watermark import (
    MemoryWatermarkStore,
    NormalizedFlushTurn,
    clean_dialogue_text,
    content_fingerprint,
    parse_timestamp_utc,
)
from mind_runtime.host.proactive_ledger import ProactiveDeliveryLedger
from mind_runtime.host.process_lock import (
    AgentDirectoryLock,
    AgentDirectoryLockedError,
)
from mind_runtime.host.runtime_adapter import MindRuntimeHostAdapter
from mind_runtime.host.xiyue_adapter import (
    MrTurnHandle,
    XiyueMRAdapter,
    render_bounded_context,
)
from mind_runtime.integrations.mr_mem_core import (
    MrMemClient,
    MrMemUnavailable,
    _select_truespan_rows,
)
from mind_runtime.integrations.mr_mem_core_history import MrMemCoreHistory
from mind_runtime.integrations.mr_mem_host_seam import (
    MrMemInProcessBinding,
    is_mr_mem_available,
)
from mind_runtime.integrations.truespan_inline_adapter import (
    CompactedSpanWindow,
    ExplicitMemoryEntry,
    TrueSpanInlineMemoryEngine,
    build_explicit_write_payload,
    build_proactive_inspiration_dismiss_hint,
    render_warm_session_context,
    strip_body_inline_proposal,
)
from mind_runtime.integrations.truespan_inspiration import (
    TrueSpanCoreHistory,
    TrueSpanInspirationBackgroundWorker,
)
from mind_runtime.intents.engine import DeterministicIntentEngine, IntentRule
from mind_runtime.intents.lifecycle import IntentLifecycleService
from mind_runtime.intents.policy import ActionPolicyConfig, IntentPolicyRule
from mind_runtime.persona_publication import PersonaConfigPublicationRepository
from mind_runtime.pipeline.orchestrator import TurnOrchestrator
from mind_runtime.pipeline.ports import HistoricalContextPort
from mind_runtime.runtime_binding import RuntimeBinding, RuntimeEnvironment
from mind_runtime.semantic_ir.consumer import BodySemanticIRConsumer
from mind_runtime.semantic_ir.parser import BODY_IR_INSTRUCTION, extract_body_ir
from mind_runtime.shadow.runtime_loop import build_runtime_stack
from mind_runtime.state.definitions import StateDefinitionRegistry
from mind_runtime.state.persistence import (
    SqliteCommitMarkerStore,
    SqliteStateBackend,
)
from mind_runtime.surface.recipe import ALL_DECLARED_DYNAMICS_ROOTS
from observation_window.binding import (
    AssistantMessageSource,
    CausalTraceStore,
    ObservationContext,
    RuntimeStatusProjection,
    StateSurface,
    TelemetrySource,
)
from observation_window.live_trace import OWLiveTraceSource
from observation_window.transient_trace_journal import TransientTraceJournal
from observation_window.web import LiveTraceCache
from observation_window.web.api import (
    build_router,
    register_scoped_binding_error_handler,
)
from observation_window.web.wiring import (
    OrchestratorLiveTraceSink,
    build_dashboard_data_sources,
    wire_live_trace_after_turn,
)

_logger = logging.getLogger("mind_runtime.host.http_server")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_T = TypeVar("_T")
_STATIC_INSTRUCTION_SHA256 = hashlib.sha256(BODY_IR_INSTRUCTION.encode("utf-8")).hexdigest()[:16]
MemoryMode = Literal["in_process", "http", "disabled"]


def xiyue_v0_profile() -> PersonaProfile:
    """Distinct baseline persona trait profile for Xiyue (separate from Kayla).

    ``recovery_rate`` is in s^-1 (consumed by ContinuousReturnToBaselinePolicy
    as ``exp(-recovery_rate * elapsed_seconds)``), calibrated for realistic
    3h–24h half-lives suited to normal multi-hour gaps between chat sessions.
    """
    return PersonaProfile(
        persona_id="xiyue_v0",
        dimensions=(
            AffectiveDimensionProfile(
                dimension="agent.affect.longing",
                initial_value=0.32,
                baseline=0.62,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000008,  # ~24h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.closeness_craving",
                initial_value=0.30,
                baseline=0.45,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.75,
                recovery_rate=0.000012,  # ~16h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.curiosity",
                initial_value=0.22,
                baseline=0.22,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.sharing_urge",
                initial_value=0.20,
                baseline=0.20,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.80,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.sadness",
                initial_value=0.12,
                baseline=0.12,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.75,
                recovery_rate=0.000016,  # ~12h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.anger",
                initial_value=0.10,
                baseline=0.10,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.55,
                recovery_rate=0.000032,  # ~6h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.diligence_pressure",
                initial_value=0.25,
                baseline=0.25,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.65,
                recovery_rate=0.000019,  # ~10h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.irritation",
                initial_value=0.15,
                baseline=0.15,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.52,
                recovery_rate=0.000064,  # ~3h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.anxiety",
                initial_value=0.22,
                baseline=0.22,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.68,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.excitement",
                initial_value=0.34,
                baseline=0.34,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000048,  # ~4h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
        ),
    )


def assistant_default_profile() -> PersonaProfile:
    """Neutral built-in assistant persona profile for generic deployments."""
    base = kayla_v0_profile()
    return PersonaProfile(persona_id="assistant_default", dimensions=base.dimensions)


def _load_personas_from_dir(personas_dir: Path | str) -> dict[str, PersonaProfile]:
    """Load external persona profiles from JSON (or YAML if PyYAML installed) files."""
    root = Path(personas_dir)
    if not root.is_dir():
        return {}
    loaded: dict[str, PersonaProfile] = {}
    for entry in sorted(root.iterdir()):
        if not entry.is_file() or entry.suffix.lower() not in (".json", ".yaml", ".yml"):
            continue
        raw_text = entry.read_text(encoding="utf-8")
        if entry.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            try:
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(raw_text)
            except ImportError:
                _logger.warning("Skipping YAML persona %s: PyYAML not installed", entry.name)
                continue
        if not isinstance(data, dict):
            continue
        agent_key = validate_agent_id(str(data.get("agent_id") or entry.stem))
        persona_id = str(data.get("persona_id") or f"{agent_key}_v0").strip()
        raw_dims = data.get("dimensions")
        if isinstance(raw_dims, list) and raw_dims:
            dims = tuple(
                AffectiveDimensionProfile(
                    dimension=str(d["dimension"]),
                    initial_value=float(d["initial_value"]),
                    baseline=float(d["baseline"]),
                    floor=float(d.get("floor", 0.0)),
                    ceiling=float(d.get("ceiling", 1.0)),
                    sensitivity=float(d.get("sensitivity", 0.7)),
                    recovery_rate=float(d.get("recovery_rate", 0.1)),
                    growth_profile=(),
                    coupling_profile=(),
                )
                for d in raw_dims
            )
        else:
            dims = assistant_default_profile().dimensions
        raw_disp = data.get("behavioral_disposition")
        raw_ver = data.get("profile_version", data.get("version", 1))
        profile_version = int(raw_ver) if isinstance(raw_ver, int) and raw_ver >= 1 else 1
        if isinstance(raw_disp, Mapping):
            disp = BehavioralDisposition(
                attachment_approach=float(raw_disp["attachment_approach"]),
                confrontation_readiness=float(raw_disp["confrontation_readiness"]),
                expressive_restraint=float(raw_disp["expressive_restraint"]),
                expressive_warmth_bias=float(raw_disp["expressive_warmth_bias"]),
            )
            loaded[agent_key] = PersonaProfile(
                persona_id=persona_id,
                dimensions=dims,
                version=profile_version,
                behavioral_disposition=disp,
                schema_version=2,
            )
        else:
            loaded[agent_key] = PersonaProfile(
                persona_id=persona_id,
                dimensions=dims,
                version=profile_version,
            )
    return loaded


def _default_affect_rules() -> tuple[AffectExpressionRule, ...]:
    """Qualitative affect-to-expression bands (no internal numbers exposed)."""
    return (
        AffectExpressionRule(
            dimension="agent.affect.anxiety",
            output_key="affect_unease_tone",
            bands=(
                AffectBand(upper_bound=0.28, label="calm_and_grounded"),
                AffectBand(upper_bound=0.55, label="cautious_and_attentive"),
                AffectBand(upper_bound=1.0, label="guarded_and_reassurance_seeking"),
            ),
            priority=1,
        ),
        AffectExpressionRule(
            dimension="agent.affect.irritation",
            output_key="affect_boundary_tone",
            bands=(
                AffectBand(upper_bound=0.25, label="relaxed_and_patient"),
                AffectBand(upper_bound=0.50, label="measured_and_direct"),
                AffectBand(upper_bound=1.0, label="firm_and_concise"),
            ),
            priority=2,
        ),
        AffectExpressionRule(
            dimension="agent.affect.excitement",
            output_key="affect_energy_tone",
            bands=(
                AffectBand(upper_bound=0.35, label="steady_and_composed"),
                AffectBand(upper_bound=0.60, label="warm_and_engaged"),
                AffectBand(upper_bound=1.0, label="bright_and_enthusiastic"),
            ),
            priority=3,
        ),
        AffectExpressionRule(
            dimension="agent.affect.longing",
            output_key="affect_closeness_tone",
            bands=(
                AffectBand(upper_bound=0.35, label="natural_distance"),
                AffectBand(upper_bound=0.60, label="affectionate_and_present"),
                AffectBand(upper_bound=1.0, label="deeply_attuned"),
            ),
            priority=4,
        ),
        AffectExpressionRule(
            dimension="agent.affect.curiosity",
            output_key="affect_inquiry_tone",
            bands=(
                AffectBand(upper_bound=0.30, label="settled_and_unhurried"),
                AffectBand(upper_bound=0.55, label="inquisitive_and_open"),
                AffectBand(upper_bound=1.0, label="keenly_inquisitive"),
            ),
            priority=5,
        ),
        AffectExpressionRule(
            dimension="agent.affect.sharing_urge",
            output_key="affect_expression_tone",
            bands=(
                AffectBand(upper_bound=0.30, label="quiet_and_receptive"),
                AffectBand(upper_bound=0.55, label="open_and_conversational"),
                AffectBand(upper_bound=1.0, label="forthcoming_and_vivid"),
            ),
            priority=6,
        ),
        AffectExpressionRule(
            dimension="agent.affect.sadness",
            output_key="affect_heaviness_tone",
            bands=(
                AffectBand(upper_bound=0.25, label="light_and_steady"),
                AffectBand(upper_bound=0.55, label="reflective_and_soft"),
                AffectBand(upper_bound=1.0, label="subdued_and_tender"),
            ),
            priority=7,
        ),
    )


def _default_decision_context_config(
    *, allow_mr_mem_projection: bool = False
) -> DecisionContextConfig:
    if allow_mr_mem_projection:
        max_history_items = int(os.environ.get("MR_MEM_MAX_HISTORY_ITEMS", "8"))
        max_item_chars = int(os.environ.get("MR_MEM_MAX_ITEM_CHARS", "24000"))
        max_items = 24
        max_render_chars = int(os.environ.get("MR_MEM_MAX_RENDER_CHARS", "36000"))
    else:
        max_history_items = 4
        max_item_chars = 240
        max_items = 16
        max_render_chars = 2048
    return DecisionContextConfig(
        allowed_situation_facts=(
            "time.daypart",
            "conversation_mode",
            "recent_interaction_recency",
            "schedule_norm_relevance",
        ),
        affect_rules=_default_affect_rules(),
        persona_style_constraints=(("language", "zh-CN"), ("channel", "chat")),
        allowed_history_kinds=(
            ("memory.mr_mem_projection",) if allow_mr_mem_projection else ()
        ),
        max_history_items=max_history_items,
        max_prior_expression_chars=240,
        max_item_chars=max_item_chars,
        max_items=max_items,
        max_render_chars=max_render_chars,
        mode="SURFACE_V1",
    )


def _default_intent_rules() -> tuple[IntentRule, ...]:
    return (
        IntentRule(
            rule_id="g14",
            kind="respond",
            base_strength=0.7,
            dimension_weights=(),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.5,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
        ),
        IntentRule(
            rule_id="scheduled-follow-up",
            kind="scheduled_follow_up",
            base_strength=0.2,
            dimension_weights=(),
            event_kind="follow_up_due",
            event_bonus=0.4,
            minimum_strength=0.5,
            due_at_attribute="due_at",
            expires_after=timedelta(hours=4),
            reconsideration_policy=ReconsiderationPolicy.ON_DUE,
        ),
        IntentRule(
            rule_id="proactive-contact",
            kind="reach_out",
            base_strength=0.10,
            dimension_weights=(),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.52,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            surface_control_weights=(("contact_seeking", 1.0),),
        ),
        IntentRule(
            rule_id="proactive-inquiry",
            kind="proactive_inquiry",
            base_strength=0.05,
            dimension_weights=(("agent.affect.curiosity", 1.0),),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.45,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            minimum_initiative=0.22,
        ),
        IntentRule(
            rule_id="proactive-share",
            kind="spontaneous_share",
            base_strength=0.05,
            dimension_weights=(("agent.affect.sharing_urge", 1.0),),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.40,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            minimum_initiative=0.22,
        ),
    )


def _default_action_policy_config() -> ActionPolicyConfig:
    return ActionPolicyConfig(
        rules=(
            IntentPolicyRule(
                intent_kind="respond",
                action_type="text_message",
                proactive=False,
                interrupts_active_conversation=False,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="scheduled_follow_up",
                action_type="text_message",
                proactive=False,
                interrupts_active_conversation=False,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="reach_out",
                action_type="proactive_message",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="proactive_inquiry",
                action_type="proactive_question",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="spontaneous_share",
                action_type="proactive_share",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
        ),
        proactive_cooldown=timedelta(minutes=180),
        quiet_hours_local=(23, 8),
        timezone_name=os.environ.get("MR_USER_TZ", "Asia/Shanghai"),
        max_unanswered_proactive=1,
        max_proactive_per_day=2,
    )


def _default_expression_guard() -> DeterministicExpressionGuardChain:
    return DeterministicExpressionGuardChain(
        config=ExpressionGuardConfig(
            prefix_length=8,
            transport_markers=("【助手】",),
            banned_openings=(
                "刚忙完",
                "刚闲下来",
                "刚闲了",
                "忙完了没",
                "在干嘛",
                "好久不见",
                "最近怎么样",
                "打扰一下",
            ),
            temporal_rules=(),
        )
    )


def _default_state_definitions() -> StateDefinitionRegistry:
    reg = StateDefinitionRegistry()
    all_keys = dict.fromkeys(
        (
            "agent.affect.longing",
            "agent.affect.irritation",
            "agent.affect.anxiety",
            "agent.affect.excitement",
            *ALL_DECLARED_DYNAMICS_ROOTS,
        )
    )
    for key in all_keys:
        reg.register(
            StateDefinition(
                key=key,
                domain=StateDomain.AGENT,
                value_type=StateValueType.SCALAR,
                dynamics_policy="decay",
                default_validity_policy=None,
                bounds=(0.0, 1.0),
            )
        )
    return reg


def _ensure_surface_persona_binding(
    *,
    agent_dir: Path,
    agent_id: str,
    persona: PersonaProfile,
) -> tuple[
    PersonaConfigPublicationRepository,
    BindingRegistry,
    str,
    RuntimeEnvironment,
    PersonaProfile,
]:
    """Durably publish and bind an agent's PersonaProfile for SURFACE_V1."""
    is_xiyue = persona.persona_id == "xiyue_v0"
    disposition = persona.behavioral_disposition or (
        {
            "attachment_approach": 0.65,
            "confrontation_readiness": 0.35,
            "expressive_restraint": 0.35,
            "expressive_warmth_bias": 0.84,
        }
        if is_xiyue
        else {
            "attachment_approach": 0.55,
            "confrontation_readiness": 0.50,
            "expressive_restraint": 0.45,
            "expressive_warmth_bias": 0.55,
        }
    )
    dims_list = [
        {
            "dimension": d.dimension,
            "baseline": float(d.baseline),
            "initial_value": float(d.initial_value),
            "sensitivity": float(d.sensitivity),
            "recovery_rate": float(d.recovery_rate),
            "floor": float(d.floor),
            "ceiling": float(d.ceiling),
            "growth_profile": [[k, float(v)] for k, v in d.growth_profile],
            "coupling_profile": [[k, float(v)] for k, v in d.coupling_profile],
        }
        for d in persona.dimensions
    ]
    declared_dims = {entry["dimension"] for entry in dims_list}
    for root_dim in ALL_DECLARED_DYNAMICS_ROOTS:
        if root_dim not in declared_dims:
            base_val = 0.25 if is_xiyue else 0.20
            dims_list.append(
                {
                    "dimension": root_dim,
                    "baseline": base_val,
                    "initial_value": base_val,
                    "sensitivity": 0.75 if is_xiyue else 0.70,
                    "recovery_rate": 0.10,
                    "floor": 0.0,
                    "ceiling": 1.0,
                    "growth_profile": [],
                    "coupling_profile": [],
                }
            )
    payload = {
        "schema_version": 2,
        "profile_version": int(persona.version),
        "persona_id": persona.persona_id,
        "dimensions": dims_list,
        "behavioral_disposition": {
            "attachment_approach": float(disposition["attachment_approach"]),
            "confrontation_readiness": float(disposition["confrontation_readiness"]),
            "expressive_restraint": float(disposition["expressive_restraint"]),
            "expressive_warmth_bias": float(disposition["expressive_warmth_bias"]),
        },
    }
    publication = PersonaConfigPublicationRepository(agent_dir / "published")
    binding_id = f"http-{agent_id.replace('_', '-')}"[:64]
    env = RuntimeEnvironment.PRODUCTION
    registry_dir = agent_dir / "registry"
    registry = BindingRegistry(registry_dir)
    if not registry_dir.exists() or not any(registry_dir.iterdir()):
        registry.initialize()

    def _same_persona_traits(current: PersonaProfile, desired_payload: Mapping[str, Any]) -> bool:
        if current.persona_id != desired_payload["persona_id"]:
            return False
        cur_disp = current.behavioral_disposition
        des_disp = desired_payload["behavioral_disposition"]
        if cur_disp is None:
            return False
        for key in (
            "attachment_approach",
            "confrontation_readiness",
            "expressive_restraint",
            "expressive_warmth_bias",
        ):
            if abs(float(cur_disp[key]) - float(des_disp[key])) > 1e-9:
                return False
        cur_dims = {d.dimension: d for d in current.dimensions}
        des_dims = desired_payload["dimensions"]
        if len(cur_dims) != len(des_dims):
            return False
        for d in des_dims:
            cd = cur_dims.get(d["dimension"])
            if cd is None:
                return False
            for field_name in (
                "baseline",
                "initial_value",
                "sensitivity",
                "recovery_rate",
                "floor",
                "ceiling",
            ):
                if abs(float(getattr(cd, field_name)) - float(d[field_name])) > 1e-9:
                    return False
        return True

    base_binding_id = f"http-{agent_id.replace('_', '-')}"[:56]
    pinned_binding_id: str | None = None
    pinned_persona: PersonaProfile | None = None
    best_version = 0
    for desc in registry.list_bindings(environment=env):
        if desc.binding_id != base_binding_id and not desc.binding_id.startswith(
            f"{base_binding_id}-v"
        ):
            continue
        try:
            rev = registry.resolve_persona_revision(desc.binding_id, environment=env)
            prof = publication.resolve(rev).profile
        except Exception:  # noqa: BLE001
            continue
        if prof.version >= best_version:
            best_version = prof.version
            pinned_binding_id = desc.binding_id
            pinned_persona = prof

    if pinned_persona is not None and pinned_binding_id is not None and _same_persona_traits(
        pinned_persona, payload
    ):
        binding_id = pinned_binding_id
        resolved_persona = pinned_persona
    else:
        if pinned_persona is not None:
            next_ver = max(int(persona.version), int(pinned_persona.version) + 1)
            payload["profile_version"] = next_ver
            binding_id = f"{base_binding_id}-v{next_ver}"[:64]
            storage_ns = f"production/{agent_id}/v{next_ver}"
        else:
            binding_id = base_binding_id
            storage_ns = f"production/{agent_id}"
        profile_path = agent_dir / "persona_profile.json"
        profile_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        revision = publication.publish(profile_path)
        resolved_persona = publication.resolve(revision).profile
        try:
            registry.resolve_binding(binding_id, environment=env)
        except Exception:  # noqa: BLE001
            binding = RuntimeBinding(
                persona_id=resolved_persona.persona_id,
                agent_id=agent_id,
                runtime_id=agent_id,
                storage_namespace=storage_ns,
                environment=env,
            )
            registry.register(binding, binding_id)
        registry.pin_persona_revision(binding_id, revision)
    return publication, registry, binding_id, env, resolved_persona


class _SlotClock:
    """Controllable UTC clock per agent slot (defaults to wall-clock UTC)."""

    def __init__(self) -> None:
        self._override: datetime | None = None

    def set(self, at: datetime | None) -> None:
        self._override = at.astimezone(UTC) if at is not None else None

    def now(self) -> datetime:
        if self._override is not None:
            return self._override
        return datetime.now(UTC)


class _Closeable(Protocol):
    def close(self) -> None: ...


class _CompositePolicyFactReader:
    """Combines admitted observation facts with durable proactive delivery ledger facts."""

    def __init__(
        self,
        *,
        base_reader: PolicyFactReader,
        ledger: ProactiveDeliveryLedger,
        fact_backend: SqliteFactBackend,
        is_active_turn: Callable[[], bool],
        clock: _SlotClock,
        timezone_name: str,
    ) -> None:
        self._base_reader = base_reader
        self._ledger = ledger
        self._fact_backend = fact_backend
        self._is_active_turn = is_active_turn
        self._clock = clock
        self._timezone_name = timezone_name

    def facts(self, scope: Scope) -> tuple[tuple[str, str], ...]:
        merged: dict[str, str] = dict(self._base_reader.facts(scope))
        for key, value in self._ledger.policy_facts(
            fact_backend=self._fact_backend,
            active_turn=self._is_active_turn(),
            now=self._clock.now(),
            timezone_name=self._timezone_name,
        ):
            merged[key] = value
        return tuple(sorted(merged.items()))


class _LedgerPreviousExpressionPort:
    """Read-only PreviousExpressionPort backed by ProactiveDeliveryLedger."""

    def __init__(self, ledger: ProactiveDeliveryLedger, runtime_id: str) -> None:
        self._ledger = ledger
        self._runtime_id = runtime_id

    def previous(self, *, scope: Scope, action_type: str) -> PreviousExpression | None:
        return self._ledger.latest_previous_expression(
            scope=scope,
            origin_runtime_id=self._runtime_id,
            action_type=action_type,
        )


@dataclass
class _PendingProactiveTurn:
    wake: WakeSignal
    transition_result: EmotionalTransitionResult | None = None
    clean_prose: str = ""
    inspiration_material_id: str | None = None


class _HttpAgentStatusProvider:
    """Readiness projection for an active multi-agent HTTP slot."""

    def projection(self) -> RuntimeStatusProjection:
        return RuntimeStatusProjection(
            status="READY",
            summary_code="CORE_READY",
            observed_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )


class AgentAccessForbiddenError(Exception):
    """Raised when an agent_id is outside the pool's allowed_agents policy."""


class _TurnHistoryContext:
    """Slot-local short-term turn context used to deduplicate [HISTORY] recall."""

    def __init__(self, *, max_entries: int = 32) -> None:
        self._active_session_id: str | None = None
        self._active_recent_texts: tuple[str, ...] = ()
        self._committed: deque[tuple[datetime, str, str]] = deque(maxlen=max_entries)

    def set_active(self, session_id: str | None, recent_texts: tuple[str, ...]) -> None:
        cleaned_sid = (
            session_id.strip()
            if isinstance(session_id, str) and session_id.strip()
            else None
        )
        self._active_session_id = cleaned_sid
        self._active_recent_texts = tuple(
            s.strip() for s in recent_texts if isinstance(s, str) and s.strip()
        )

    def clear_active(self) -> None:
        self._active_session_id = None
        self._active_recent_texts = ()

    def record_committed(self, *, occurred_at: datetime, session_id: str, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self._committed.append((occurred_at.astimezone(UTC), session_id.strip(), cleaned))

    def snapshot(
        self,
        *,
        clock: _SlotClock,
        same_session_window: timedelta,
        global_window: timedelta,
    ) -> tuple[str | None, tuple[str, ...]]:
        now = clock.now().astimezone(UTC)
        sid = self._active_session_id
        texts: list[str] = list(self._active_recent_texts)
        for ts, rec_sid, text in self._committed:
            age = now - ts
            if age < timedelta(0):
                continue
            if (
                sid
                and rec_sid == sid
                and same_session_window > timedelta(0)
                and age <= same_session_window
            ):
                texts.append(text)
            elif global_window > timedelta(0) and age <= global_window:
                texts.append(text)
        return sid, tuple(dict.fromkeys(texts))


@dataclass(frozen=True)
class _SlotBundle:
    adapter: XiyueMRAdapter
    storage_dir: Path
    persona_id: str
    persona: PersonaProfile
    orchestrator: TurnOrchestrator
    fact_backend: SqliteFactBackend
    state_backend: SqliteStateBackend
    ow_sink: OrchestratorLiveTraceSink
    ow_app: FastAPI
    mr_mem_client: MrMemClient | None
    mr_mem_binding: MrMemInProcessBinding | None
    clock: _SlotClock
    user_scope: Scope
    proactive_ledger: ProactiveDeliveryLedger
    memory_sync_outbox: MemorySyncOutbox
    memory_watermark_store: MemoryWatermarkStore
    ticker: CognitiveTicker
    intent_lifecycle: IntentLifecycleService
    baseline_guidance: Mapping[str, str]
    history_context: _TurnHistoryContext
    closeables: tuple[_Closeable, ...]
    truespan_inline_engine: TrueSpanInlineMemoryEngine | None = None
    truespan_inspiration_worker: TrueSpanInspirationBackgroundWorker | None = None


def _slot_affect_snapshots(slot: _AgentSlot) -> dict[str, tuple[float, datetime]]:
    """Load latest committed fast-affect scalar values and timestamps for ``slot``."""
    latest: dict[str, tuple[int, float, datetime]] = {}
    for st in slot.state_backend.load_states():
        if not st.dimension.startswith("agent.affect."):
            continue
        if isinstance(st.value, bool) or not isinstance(st.value, (int, float)):
            continue
        prev = latest.get(st.dimension)
        if prev is None or st.version > prev[0] or (
            st.version == prev[0] and st.updated_at > prev[2]
        ):
            latest[st.dimension] = (st.version, float(st.value), st.updated_at)
    return {dim: (val, upd) for dim, (_, val, upd) in latest.items()}


def _slot_affect_shift_cues(slot: _AgentSlot, now: datetime) -> tuple[str, ...]:
    """Read live committed fast-affect states and project significant shift cues."""
    snapshots = _slot_affect_snapshots(slot)
    if not snapshots:
        return ()
    return compute_affect_shift_cues(snapshots, slot.persona, now=now)


def _slot_behavior_signals(slot: _AgentSlot, now: datetime) -> dict[str, Any]:
    """Derive qualitative behavioral action hints from decayed fast affect states."""
    snapshots = _slot_affect_snapshots(slot)
    return compute_affect_behavior_signals(snapshots, slot.persona, now=now)


_MOOD_RECALL_QUERIES: dict[str, str] = {
    "warm_memories": "温暖 开心 回忆 一起 约定 喜欢",
    "boundary_context": "介意 边界 担心 顾虑 约定",
}


def _recall_mood_memories(
    slot: _AgentSlot,
    recall_bias: str | None,
    *,
    limit: int = 2,
) -> list[str]:
    """Fail-soft mood-congruent memory snippet lookup via configured MR-Mem client."""
    if not recall_bias or slot.mr_mem_client is None:
        return []
    query = _MOOD_RECALL_QUERIES.get(recall_bias)
    if not query:
        return []
    try:
        raw = slot.mr_mem_client.search(query, top_k=max(limit * 2, 4))
    except Exception as exc:  # noqa: BLE001 — fail-soft recall bias
        _logger.debug("mood recall skipped agent=%s bias=%s: %s", slot.agent_id, recall_bias, exc)
        return []
    rows = raw.get("results") or raw.get("memories") or raw.get("items") or []
    snippets: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        text = str(
            row.get("content") or row.get("memory") or row.get("text") or row.get("summary") or ""
        ).strip()
        if not text:
            continue
        compact = " ".join(text.split())[:160]
        if compact in seen:
            continue
        seen.add(compact)
        snippets.append(compact)
        if len(snippets) >= limit:
            break
    return snippets


def validate_agent_id(agent_id: str) -> str:
    """Validate and normalize an agent identifier (safe for filesystem paths)."""
    cleaned = agent_id.strip().lower()
    if not _AGENT_ID_RE.match(cleaned):
        raise ValueError(
            f"invalid agent_id {agent_id!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
        )
    return cleaned


def _require_aware_utc(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(
            status_code=400, detail=f"{field_name} must include timezone info"
        )
    return value.astimezone(UTC)


def _rewrite_ow_html(html: str, prefix: str) -> str:
    """Adapt root-relative OW static/navigation/API links for mounted ``/ow/{agent_id}``."""
    nav_shim = (
        "<script>"
        "(function(){"
        f"var p={json.dumps(prefix)};"
        "var roots=['/debug/','/moments','/causal','/timeline','/history',"
        "'/live-trace','/live','/overview','/state','/static/'];"
        "function pref(u){"
        "if(typeof u!=='string'||!u.startsWith('/')||u.startsWith(p+'/')||u===p){return u;}"
        "if(u==='/'||u.startsWith('/?')){return p+u;}"
        "for(var i=0;i<roots.length;i++){if(u.startsWith(roots[i])){return p+u;}}"
        "return u;}"
        "var f=window.fetch;"
        "if(typeof f==='function'){"
        "window.fetch=function(u,o){"
        "if(typeof u==='string'&&u.startsWith('/api/')){u=p+u;}"
        "return f.call(this,u,o);"
        "};}"
        "document.addEventListener('click',function(ev){"
        "var a=ev.target&&ev.target.closest?ev.target.closest('a[href]'):null;"
        "if(!a){return;}"
        "var raw=a.getAttribute('href');"
        "var fixed=pref(raw);"
        "if(fixed!==raw){a.setAttribute('href',fixed);}"
        "},true);"
        "document.addEventListener('DOMContentLoaded',function(){"
        "if(window.OWRuntimeScope&&typeof window.OWRuntimeScope.withRuntime==='function'){"
        "var orig=window.OWRuntimeScope.withRuntime;"
        "window.OWRuntimeScope.withRuntime=function(url,sel){return pref(orig(url,sel));};"
        "}});"
        "})();"
        "</script>"
    )
    rewritten = html.replace('href="/', f'href="{prefix}/').replace(
        'src="/static/', f'src="{prefix}/static/'
    )
    if "<head>" in rewritten:
        return rewritten.replace("<head>", f"<head>\n{nav_shim}", 1)
    return nav_shim + rewritten


async def _forward_to_ow_app(
    ow_app: FastAPI,
    request: Request,
    subpath: str,
    agent_id: str,
) -> Response:
    """Forward a read-only GET request into a slot's isolated OW sub-app."""
    target_path = "/" + subpath.lstrip("/") if subpath else "/"
    prefix = f"/ow/{agent_id}"
    sub_scope = dict(request.scope)
    sub_scope["path"] = target_path
    sub_scope["raw_path"] = target_path.encode("utf-8")
    sub_scope["root_path"] = f"{request.scope.get('root_path', '')}{prefix}"
    for key in ("endpoint", "route", "path_params", "router"):
        sub_scope.pop(key, None)

    status_code = 500
    raw_headers: list[tuple[bytes, bytes]] = []
    body_chunks: list[bytes] = []

    received = False
    done_event = asyncio.Event()

    async def _receive() -> MutableMapping[str, Any]:
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await done_event.wait()
        return {"type": "http.disconnect"}

    async def _send(message: MutableMapping[str, Any]) -> None:
        nonlocal status_code, raw_headers
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            raw_headers = list(message.get("headers", ()))
        elif message["type"] == "http.response.body":
            chunk = message.get("body", b"")
            if chunk:
                body_chunks.append(bytes(chunk))
            if not message.get("more_body", False):
                done_event.set()

    try:
        await ow_app(sub_scope, _receive, _send)
    finally:
        done_event.set()
    body = b"".join(body_chunks)

    content_type = ""
    for raw_key, raw_value in raw_headers:
        if raw_key.decode("latin-1").lower() == "content-type":
            content_type = raw_value.decode("latin-1").lower()
            break
    if content_type.startswith("text/html"):
        body = _rewrite_ow_html(body.decode("utf-8"), prefix).encode("utf-8")

    resp = Response(content=body, status_code=status_code)
    for raw_key, raw_value in raw_headers:
        key_str = raw_key.decode("latin-1")
        if key_str.lower() == "content-length":
            continue
        resp.headers.append(key_str, raw_value.decode("latin-1"))
    return resp


class _AgentSlot:
    """Single-thread affinity wrapper for one agent's MR adapter + SQLite handles."""

    def __init__(
        self,
        agent_id: str,
        builder: Callable[[], _SlotBundle],
        *,
        turn_ttl_s: float = 120.0,
    ) -> None:
        self.agent_id = agent_id
        self.turn_ttl_s = max(0.05, float(turn_ttl_s))
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"mr-agent-{agent_id}"
        )
        try:
            bundle = self._executor.submit(builder).result()
        except Exception:
            self._executor.shutdown(wait=False)
            raise
        self.adapter = bundle.adapter
        self.storage_dir = bundle.storage_dir
        self.persona_id = bundle.persona_id
        self.persona = bundle.persona
        self.orchestrator = bundle.orchestrator
        self.fact_backend = bundle.fact_backend
        self.state_backend = bundle.state_backend
        self.ow_sink = bundle.ow_sink
        self.ow_app = bundle.ow_app
        self.mr_mem_client = bundle.mr_mem_client
        self.mr_mem_binding = bundle.mr_mem_binding
        self.clock = bundle.clock
        self.user_scope = bundle.user_scope
        self.proactive_ledger = bundle.proactive_ledger
        self.memory_sync_outbox = bundle.memory_sync_outbox
        self.memory_watermark_store = bundle.memory_watermark_store
        self.ticker = bundle.ticker
        self.intent_lifecycle = bundle.intent_lifecycle
        self.baseline_guidance = dict(bundle.baseline_guidance)
        self.history_context = bundle.history_context
        self._closeables = bundle.closeables
        self.truespan_inline_engine = bundle.truespan_inline_engine
        self.truespan_inspiration_worker = bundle.truespan_inspiration_worker
        self.active_handle: MrTurnHandle | None = None
        self.active_expires_at: float = 0.0
        self.pending_proactive: dict[str, _PendingProactiveTurn] = {}
        self._outbox_lock = threading.Lock()
        self._bg_sync_thread: threading.Thread | None = None
        self._bg_sync_closed = False

    def trigger_async_memory_sync(self, limit: int = 10) -> None:
        """Drain pending MR-Mem outbox rows on a non-blocking background thread."""
        if self._bg_sync_closed or (self.mr_mem_client is None and self.mr_mem_binding is None):
            return
        with self._outbox_lock:
            if self._bg_sync_thread is not None and self._bg_sync_thread.is_alive():
                return

            def _drain() -> None:
                try:
                    _flush_memory_sync_outbox(self, limit=limit)
                except Exception as exc:  # noqa: BLE001 — fail-soft background drain
                    _logger.warning(
                        "Background MR-Mem outbox drain failed agent=%s: %s",
                        self.agent_id,
                        exc,
                    )

            t = threading.Thread(
                target=_drain, name=f"mr-mem-sync-{self.agent_id}", daemon=True
            )
            self._bg_sync_thread = t
            t.start()

    def run(self, fn: Callable[[], _T]) -> _T:
        return self._executor.submit(fn).result()

    def expire_stale_handle_locked(self) -> str | None:
        """Auto-abort an expired in-flight turn (must be called on slot thread).

        Returns the expired `interaction_id` if a turn was aborted, else None.
        """
        if self.active_handle is None:
            return None
        if time.monotonic() < self.active_expires_at:
            return None
        stale = self.active_handle
        self.active_handle = None
        self.active_expires_at = 0.0
        _logger.warning(
            "MR HTTP auto-aborting expired turn agent=%s interaction=%s",
            self.agent_id,
            stale.interaction_id,
        )
        self.adapter.abort_turn(stale, reason="ttl_expired")
        return stale.interaction_id

    def close(self) -> None:
        self._bg_sync_closed = True
        bg = self._bg_sync_thread
        if bg is not None and bg.is_alive():
            bg.join(timeout=2.0)

        def _abort_and_close() -> None:
            if self.active_handle is not None:
                handle = self.active_handle
                self.active_handle = None
                self.active_expires_at = 0.0
                self.adapter.abort_turn(handle, reason="server_shutdown")
            for resource in self._closeables:
                try:
                    resource.close()
                except Exception:  # noqa: BLE001
                    pass

        try:
            self._executor.submit(_abort_and_close).result(timeout=5.0)
        except Exception:  # noqa: BLE001
            pass
        self._executor.shutdown(wait=False)


class MultiAgentRuntimePool:
    """Manages physically isolated Mind-Runtime instances keyed by `agent_id`."""

    def __init__(
        self,
        storage_root: Path | str,
        *,
        default_user_id: str = "user",
        persona_by_agent: Mapping[str, PersonaProfile] | None = None,
        personas_dir: Path | str | None = None,
        mr_mem_url: str | None = None,
        mr_mem_token_env: str | None = None,
        mr_mem_admin_token_env: str | None = None,
        mr_mem_api_mode: str = "legacy",
        mr_mem_compile_profile: str | None = None,
        mr_mem_decision_mode: str | None = None,
        mr_mem_agents: frozenset[str] | None = None,
        mr_mem_timeout_s: float = 30.0,
        mr_mem_async_write: bool = False,
        mr_mem_in_process: bool | None = None,
        decision_context_config: DecisionContextConfig | None = None,
        definitions: StateDefinitionRegistry | None = None,
        action_policy_config: ActionPolicyConfig | None = None,
        intent_rules: tuple[IntentRule, ...] | None = None,
        slow_plasticity_window_size: int | None = None,
        turn_ttl_s: float = 120.0,
        max_agents: int = 16,
        allowed_agents: frozenset[str] | None = None,
        truespan_inspiration_enabled: bool | None = None,
        truespan_inspiration_tick_refresh_mode: str | None = None,
        truespan_inspiration_daydream_cooldown_minutes: int = 60,
        truespan_inspiration_lease_ttl_minutes: int = 30,
        injection_config: HostInjectionConfig | None = None,
        history_same_session_window_minutes: int = 0,
        history_recent_window_minutes: int = 0,
    ) -> None:
        self._storage_root = Path(storage_root).resolve()
        self._storage_root.mkdir(parents=True, exist_ok=True)
        self._default_user_id = default_user_id
        self._persona_by_agent: dict[str, PersonaProfile] = {
            validate_agent_id(k): v for k, v in (persona_by_agent or {}).items()
        }
        if personas_dir is not None:
            for pid, prof in _load_personas_from_dir(personas_dir).items():
                self._persona_by_agent.setdefault(pid, prof)
        self._mr_mem_url = mr_mem_url.strip() if mr_mem_url else None
        self._mr_mem_token_env = mr_mem_token_env
        self._mr_mem_api_mode = mr_mem_api_mode.strip() or "legacy"
        self._mr_mem_compile_profile = (
            mr_mem_compile_profile.strip()
            if mr_mem_compile_profile and mr_mem_compile_profile.strip()
            else None
        )
        raw_dm = (
            mr_mem_decision_mode
            if mr_mem_decision_mode is not None
            else os.environ.get("MR_MEM_TRUESPAN_DECISION_MODE", "off")
        )
        norm_dm = str(raw_dm or "off").strip().lower()
        self._mr_mem_decision_mode: str = (
            norm_dm if norm_dm in {"off", "uncertain", "always"} else "off"
        )
        self._mr_mem_agents = (
            frozenset(validate_agent_id(a) for a in mr_mem_agents)
            if mr_mem_agents is not None
            else None
        )
        self._mr_mem_timeout_s = max(1.0, float(mr_mem_timeout_s))
        self._mr_mem_async_write = bool(mr_mem_async_write)
        if mr_mem_admin_token_env is not None:
            self._mr_mem_admin_token_env: str | None = mr_mem_admin_token_env.strip() or None
        elif os.environ.get("MR_MEM_ADMIN_TOKEN", "").strip():
            self._mr_mem_admin_token_env = "MR_MEM_ADMIN_TOKEN"
        else:
            self._mr_mem_admin_token_env = None
        self._memory_mode: MemoryMode = self._resolve_memory_mode(
            mr_mem_url=self._mr_mem_url,
            mr_mem_in_process=mr_mem_in_process,
        )
        self._dc_config = decision_context_config
        if (
            self._memory_mode != "disabled"
            and self._dc_config is not None
            and "memory.mr_mem_projection" not in self._dc_config.allowed_history_kinds
        ):
            raise ValueError(
                "DecisionContextConfig must explicitly allow 'memory.mr_mem_projection' "
                "when MR-Mem is enabled (fail-closed)"
            )
        self._definitions = definitions or _default_state_definitions()
        self._action_policy_config = action_policy_config
        self._intent_rules = intent_rules
        self._slow_window = slow_plasticity_window_size
        self._turn_ttl_s = max(0.05, float(turn_ttl_s))
        self._max_agents = max(1, int(max_agents))
        self._allowed_agents = (
            frozenset(validate_agent_id(a) for a in allowed_agents)
            if allowed_agents is not None
            else None
        )
        if truespan_inspiration_enabled is not None:
            self._truespan_inspiration_enabled = bool(truespan_inspiration_enabled)
        else:
            raw_insp_env = os.environ.get("MR_TRUESPAN_INSPIRATION_ENABLED", "").strip().lower()
            self._truespan_inspiration_enabled = raw_insp_env in {"1", "true", "yes", "on"}
        self._truespan_inspiration_tick_refresh_mode = (
            truespan_inspiration_tick_refresh_mode
            or os.environ.get("MR_TRUESPAN_INSPIRATION_TICK_REFRESH_MODE", "")
            or "queue_only"
        ).strip().lower()
        self._truespan_inspiration_daydream_cooldown_minutes = max(
            1, int(truespan_inspiration_daydream_cooldown_minutes)
        )
        self._truespan_inspiration_lease_ttl_minutes = max(
            1, int(truespan_inspiration_lease_ttl_minutes)
        )
        self._injection_config = injection_config or HostInjectionConfig(profile="full")
        self._history_same_session_window = timedelta(
            minutes=max(0, int(history_same_session_window_minutes))
        )
        self._history_recent_window = timedelta(
            minutes=max(0, int(history_recent_window_minutes))
        )
        self._lock = threading.Lock()
        self._slots: dict[str, _AgentSlot] = {}

    def get_slot(self, agent_id: str) -> _AgentSlot:
        aid = validate_agent_id(agent_id)
        with self._lock:
            slot = self._slots.get(aid)
            if slot is None:
                if self._allowed_agents is not None and aid not in self._allowed_agents:
                    raise AgentAccessForbiddenError(
                        f"agent_id {aid!r} is not in allowed_agents"
                    )
                if len(self._slots) >= self._max_agents:
                    raise OverflowError(
                        f"max_agents limit ({self._max_agents}) reached; refusing {aid!r}"
                    )
                slot = _AgentSlot(
                    aid,
                    lambda: self._build_adapter(aid),
                    turn_ttl_s=self._turn_ttl_s,
                )
                self._slots[aid] = slot
            return slot

    @staticmethod
    def _resolve_memory_mode(
        *,
        mr_mem_url: str | None,
        mr_mem_in_process: bool | None,
    ) -> MemoryMode:
        if mr_mem_url is not None:
            return "http"
        requested = mr_mem_in_process
        if requested is None:
            raw_env = os.environ.get("MR_MEM_IN_PROCESS", "").strip().lower()
            if raw_env in {"0", "false", "no", "off"}:
                requested = False
            elif raw_env in {"1", "true", "yes", "on"}:
                requested = True
        if requested is False:
            return "disabled"
        if is_mr_mem_available():
            return "in_process"
        if requested is True:
            raise RuntimeError(
                "mr_mem_in_process=True requires mr_mem_aml.server to be installed"
            )
        return "disabled"

    @property
    def memory_mode(self) -> MemoryMode:
        return self._memory_mode

    def agent_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._slots.keys()))

    def available_agent_ids(self) -> tuple[str, ...]:
        """Return active slots plus persisted agent directories under storage_root."""
        discovered = set(self.agent_ids())
        if self._storage_root.is_dir():
            for child in self._storage_root.iterdir():
                if not child.is_dir():
                    continue
                try:
                    aid = validate_agent_id(child.name)
                except ValueError:
                    continue
                if self._allowed_agents is not None and aid not in self._allowed_agents:
                    continue
                if (child / "cognition_state.sqlite").is_file() or (
                    child / "facts.sqlite"
                ).is_file():
                    discovered.add(aid)
        return tuple(sorted(discovered))

    def agent_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                aid: {
                    "persona_id": slot.persona_id,
                    "active_turn": slot.active_handle is not None,
                    "pending_memory_sync_count": slot.memory_sync_outbox.pending_count(),
                    "truespan_inline_active": slot.truespan_inline_engine is not None,
                    "truespan_inspiration_active": slot.truespan_inspiration_worker is not None,
                    "memory_watermarks_count": slot.memory_watermark_store.session_count(),
                }
                for aid, slot in sorted(self._slots.items())
            }

    def close(self) -> None:
        with self._lock:
            slots = list(self._slots.values())
            self._slots.clear()
        for slot in slots:
            slot.close()

    def _persona_for(self, agent_id: str) -> PersonaProfile:
        if agent_id in self._persona_by_agent:
            return self._persona_by_agent[agent_id]
        if agent_id == "xiyue" or agent_id.startswith("xiyue"):
            return xiyue_v0_profile()
        if agent_id == "kayla" or agent_id.startswith("kayla"):
            return kayla_v0_profile()
        base = assistant_default_profile()
        return PersonaProfile(persona_id=f"{agent_id}_v0", dimensions=base.dimensions)

    def _build_adapter(self, agent_id: str) -> _SlotBundle:
        agent_dir = self._storage_root / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)
        dir_lock = AgentDirectoryLock(agent_dir)
        ow_fact_be: SqliteFactBackend | None = None
        proactive_ledger: ProactiveDeliveryLedger | None = None
        memory_sync_outbox: MemorySyncOutbox | None = None
        memory_watermark_store: MemoryWatermarkStore | None = None
        mr_mem_binding: MrMemInProcessBinding | None = None
        truespan_inline_engine: TrueSpanInlineMemoryEngine | None = None
        truespan_inspiration_worker: TrueSpanInspirationBackgroundWorker | None = None
        ow_state_be: SqliteStateBackend | None = None
        ow_cm_be: SqliteCommitMarkerStore | None = None
        try:
            facts_db = agent_dir / "facts.sqlite"
            state_db = agent_dir / "cognition_state.sqlite"
            intent_db = agent_dir / "intents.sqlite"
            delivery_db = agent_dir / "delivery.sqlite"
            memory_sync_db = agent_dir / "memory_sync.sqlite"
            memory_watermark_db = agent_dir / "memory_watermarks.sqlite"
            trace_db = agent_dir / "observation_trace.sqlite"
            telemetry_sink = TransientTraceJournal(trace_db)

            persona = self._persona_for(agent_id)
            scoped_user_id = f"{self._default_user_id}:{agent_id}"

            publication, binding_registry, binding_id, binding_env, published_persona = (
                _ensure_surface_persona_binding(
                    agent_dir=agent_dir,
                    agent_id=agent_id,
                    persona=persona,
                )
            )

            ow_fact_be = SqliteFactBackend(facts_db, check_same_thread=False)
            proactive_ledger = ProactiveDeliveryLedger(delivery_db, check_same_thread=False)
            memory_sync_outbox = MemorySyncOutbox(memory_sync_db, check_same_thread=False)
            memory_watermark_store = MemoryWatermarkStore(
                memory_watermark_db, check_same_thread=False
            )
            slot_clock = _SlotClock()
            user_scope = Scope(domain=ScopeDomain.USER, user_id=scoped_user_id)
            effective_intent_rules = self._intent_rules or _default_intent_rules()
            effective_policy_cfg = self._action_policy_config or _default_action_policy_config()
            policy_resources = tuple(
                dict.fromkeys(
                    (
                        "text_message",
                        "proactive_message",
                        "proactive_question",
                        "proactive_share",
                        *(r.action_type for r in effective_policy_cfg.rules),
                    )
                )
            )
            mr_mem: MrMemClient | None = None
            history: HistoricalContextPort | None = None
            history_context = _TurnHistoryContext()
            baseline_guidance = compute_baseline_guidance(published_persona, runtime_id=agent_id)
            agent_uses_mr_mem = (
                self._mr_mem_agents is None or agent_id in self._mr_mem_agents
            )
            if self._memory_mode == "http" and self._mr_mem_url and agent_uses_mr_mem:
                mr_mem = MrMemClient(
                    self._mr_mem_url,
                    user_id=scoped_user_id,
                    token_env=self._mr_mem_token_env,
                    admin_token_env=self._mr_mem_admin_token_env,
                    timeout=self._mr_mem_timeout_s,
                    api_mode=self._mr_mem_api_mode,
                    compile_profile=self._mr_mem_compile_profile,
                    decision_mode=(
                        self._mr_mem_decision_mode
                        if self._mr_mem_api_mode == "truespan_v41"
                        else None
                    ),
                )
                if self._truespan_inspiration_enabled:
                    truespan_inline_engine = TrueSpanInlineMemoryEngine.from_http(
                        mr_mem,
                        agent_id=agent_id,
                        compile_profile=self._mr_mem_compile_profile,
                    )
                    truespan_inspiration_worker = TrueSpanInspirationBackgroundWorker.from_http(
                        mr_mem,
                        lease_ttl_minutes=self._truespan_inspiration_lease_ttl_minutes,
                        tick_refresh_mode=self._truespan_inspiration_tick_refresh_mode,
                        daydream_cooldown_minutes=(
                            self._truespan_inspiration_daydream_cooldown_minutes
                        ),
                        clock=slot_clock.now,
                    )
                    history = TrueSpanCoreHistory(
                        user_id=scoped_user_id,
                        client=mr_mem,
                        same_session_recent_window=self._history_same_session_window,
                        global_recent_window=self._history_recent_window,
                        recent_context_provider=lambda: history_context.snapshot(
                            clock=slot_clock,
                            same_session_window=self._history_same_session_window,
                            global_window=self._history_recent_window,
                        ),
                    )
                else:
                    history = MrMemCoreHistory(
                        mr_mem,
                        same_session_recent_window=self._history_same_session_window,
                        global_recent_window=self._history_recent_window,
                        recent_context_provider=lambda: history_context.snapshot(
                            clock=slot_clock,
                            same_session_window=self._history_same_session_window,
                            global_window=self._history_recent_window,
                        ),
                    )
                dc_cfg = self._dc_config or _default_decision_context_config(
                    allow_mr_mem_projection=True
                )
            elif self._memory_mode == "in_process" and agent_uses_mr_mem:
                if self._truespan_inspiration_enabled:
                    truespan_inline_engine = TrueSpanInlineMemoryEngine.from_in_process(
                        agent_dir / "truespan_v41.sqlite",
                        user_id=scoped_user_id,
                        agent_id=agent_id,
                        compile_profile=self._mr_mem_compile_profile,
                    )
                    truespan_inspiration_worker = (
                        TrueSpanInspirationBackgroundWorker.from_in_process(
                            truespan_inline_engine._service,
                            user_id=scoped_user_id,
                            lease_ttl_minutes=self._truespan_inspiration_lease_ttl_minutes,
                            tick_refresh_mode=self._truespan_inspiration_tick_refresh_mode,
                            daydream_cooldown_minutes=(
                                self._truespan_inspiration_daydream_cooldown_minutes
                            ),
                            clock=slot_clock.now,
                        )
                    )
                    history = TrueSpanCoreHistory(
                        user_id=scoped_user_id,
                        in_process_service=truespan_inline_engine._service,
                        same_session_recent_window=self._history_same_session_window,
                        global_recent_window=self._history_recent_window,
                        recent_context_provider=lambda: history_context.snapshot(
                            clock=slot_clock,
                            same_session_window=self._history_same_session_window,
                            global_window=self._history_recent_window,
                        ),
                    )
                else:
                    mr_mem_binding = MrMemInProcessBinding(
                        data_dir=agent_dir / "mr_mem_aml",
                        agent_id=agent_id,
                        user_id=scoped_user_id,
                    )
                    history = mr_mem_binding.history_provider()
                dc_cfg = self._dc_config or _default_decision_context_config(
                    allow_mr_mem_projection=True
                )
            else:
                dc_cfg = self._dc_config or _default_decision_context_config(
                    allow_mr_mem_projection=False
                )

            homeostasis_gate = SalienceThresholdPolicy(
                config=FixedSalienceThresholdConfig(
                    salience_floor_fast_apply=0.7,
                    salience_floor_slow_accept=0.6,
                    confidence_floor_slow=0.8,
                )
            )

            orchestrator, _bridge = build_runtime_stack(
                clock=slot_clock,
                facts_db=facts_db,
                state_db=state_db,
                origin_runtime_id=agent_id,
                user_id=scoped_user_id,
                persona=published_persona,
                definitions=self._definitions,
                decision_context_config=dc_cfg,
                homeostasis_gate=homeostasis_gate,
                telemetry_sink=telemetry_sink,
                historical_context=history,
                slow_plasticity_window_size=self._slow_window,
                intent_rules=effective_intent_rules,
                action_policy_config=effective_policy_cfg,
                policy_resources=policy_resources,
                intent_db=intent_db,
                delivery_db=delivery_db,
                expression_guard=_default_expression_guard(),
                persona_publication=publication,
                surface_binding_registry=binding_registry,
                surface_binding_id=binding_id,
                surface_binding_environment=binding_env,
            )

            tick_components = getattr(orchestrator, "cognitive_tick_components", None)
            assert isinstance(tick_components, dict)
            ticker = tick_components["ticker"]
            intent_lifecycle = tick_components["lifecycle"]
            assert isinstance(ticker, CognitiveTicker)
            assert isinstance(intent_lifecycle, IntentLifecycleService)

            # Partition inbound turn rules vs autonomous proactive tick rules so
            # inbound `respond` never shadows proactive wakes during ticks and
            # proactive rules never hijack inbound user turns.
            proactive_kinds = {r.intent_kind for r in effective_policy_cfg.rules if r.proactive}
            proactive_rules = tuple(
                r for r in effective_intent_rules if r.kind in proactive_kinds
            )
            turn_rules = tuple(r for r in effective_intent_rules if r.kind not in proactive_kinds)
            if proactive_rules:
                proactive_engine = DeterministicIntentEngine(proactive_rules, agent_id)
                ticker._intent_engine = proactive_engine
                tick_components["engine"] = proactive_engine
            if turn_rules:
                orchestrator.intent_engine = DeterministicIntentEngine(turn_rules, agent_id)

            if truespan_inspiration_worker is not None:
                inspiration_kinds = tuple(
                    r.kind for r in proactive_rules if r.minimum_initiative is not None
                )
                tick_components["inspiration_worker"] = truespan_inspiration_worker
                tick_components["inspiration_intent_kinds"] = inspiration_kinds
                ticker._inspiration_queue = truespan_inspiration_worker
                ticker._inspiration_intent_kinds = frozenset(inspiration_kinds)

            def _has_active_turn() -> bool:
                slot_ref = self._slots.get(agent_id)
                return slot_ref is not None and slot_ref.active_handle is not None

            ticker._fact_reader = _CompositePolicyFactReader(
                base_reader=observation_fact_reader(orchestrator),
                ledger=proactive_ledger,
                fact_backend=ow_fact_be,
                is_active_turn=_has_active_turn,
                clock=slot_clock,
                timezone_name=effective_policy_cfg.timezone_name,
            )
            context_preparer = tick_components.get("context_preparer")
            if context_preparer is not None and hasattr(context_preparer, "_previous_expression"):
                context_preparer._previous_expression = _LedgerPreviousExpressionPort(
                    proactive_ledger, agent_id
                )

            consumer = BodySemanticIRConsumer(orchestrator=orchestrator)
            port = MindRuntimeHostAdapter(orchestrator=orchestrator)
            adapter = XiyueMRAdapter(
                port,
                runtime_id=agent_id,
                user_id=scoped_user_id,
                persona_id=published_persona.persona_id,
                memory=mr_mem,
                semantic_ir_consumer=consumer,
                always_enabled=True,
            )

            ow_state_be = SqliteStateBackend(state_db, check_same_thread=False)
            ow_cm_be = SqliteCommitMarkerStore(state_db, check_same_thread=False)
            ow_cache = LiveTraceCache(maxlen=200)
            ow_live_source = OWLiveTraceSource()
            ow_sink = OrchestratorLiveTraceSink(cache=ow_cache, live_source=ow_live_source)
            ow_sources = build_dashboard_data_sources(
                state_backend=ow_state_be,
                fact_backend=ow_fact_be,
                commit_markers=ow_cm_be,
                sink=ow_sink,
                cache=ow_cache,
            )
            ow_surface = StateSurface(
                fast_dimensions=tuple(
                    dict.fromkeys(d.dimension for d in published_persona.dimensions)
                ),
                slow_dimensions=(),
            )
            ow_context = ObservationContext(
                binding_scope_key=f"http:{agent_id}",
                state_surface=ow_surface,
                telemetry_source=TelemetrySource(db_path=trace_db),
                assistant_message_source=AssistantMessageSource(db_path=None),
                runtime_status_provider=_HttpAgentStatusProvider(),
                facts_db=facts_db,
                state_db=state_db,
                causal_trace_store=CausalTraceStore(),
            )
            ow_app = FastAPI(
                title=f"Mind-Runtime Observation Window ({agent_id})",
                docs_url=None,
                redoc_url=None,
                openapi_url=None,
            )
            register_scoped_binding_error_handler(ow_app)
            ow_app.include_router(build_router(ow_sources, ow_context))
            ow_app.state.observation_context = ow_context

            closeable_list: list[_Closeable] = []
            if truespan_inline_engine is not None:
                closeable_list.append(truespan_inline_engine)
            if mr_mem_binding is not None:
                closeable_list.append(mr_mem_binding)
            closeable_list.extend(
                (
                    memory_watermark_store,
                    memory_sync_outbox,
                    proactive_ledger,
                    ow_cm_be,
                    ow_state_be,
                    ow_fact_be,
                    dir_lock,
                )
            )
            closeables: tuple[_Closeable, ...] = tuple(closeable_list)
            return _SlotBundle(
                adapter=adapter,
                storage_dir=agent_dir,
                persona_id=published_persona.persona_id,
                persona=published_persona,
                orchestrator=orchestrator,
                fact_backend=ow_fact_be,
                state_backend=ow_state_be,
                ow_sink=ow_sink,
                ow_app=ow_app,
                mr_mem_client=mr_mem,
                mr_mem_binding=mr_mem_binding,
                clock=slot_clock,
                user_scope=user_scope,
                proactive_ledger=proactive_ledger,
                memory_sync_outbox=memory_sync_outbox,
                memory_watermark_store=memory_watermark_store,
                ticker=ticker,
                intent_lifecycle=intent_lifecycle,
                baseline_guidance=baseline_guidance,
                history_context=history_context,
                closeables=closeables,
                truespan_inline_engine=truespan_inline_engine,
                truespan_inspiration_worker=truespan_inspiration_worker,
            )
        except Exception:
            for resource in (
                truespan_inline_engine,
                mr_mem_binding,
                memory_watermark_store,
                memory_sync_outbox,
                proactive_ledger,
                ow_cm_be,
                ow_state_be,
                ow_fact_be,
                dir_lock,
            ):
                if resource is not None:
                    try:
                        resource.close()
                    except Exception:  # noqa: BLE001
                        pass
            raise


class BeginTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(..., min_length=1)
    channel: str = Field(default="default", min_length=1)
    session_id: str = Field(default="default")
    message_id: str = Field(default="")
    occurred_at: datetime | None = None
    recent_messages: list[str] = Field(default_factory=list)


class CommitTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    interaction_id: str = Field(..., min_length=1)
    raw_body_response: str = Field(...)


class AbortTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    interaction_id: str = Field(..., min_length=1)
    reason: str = Field(default="host_abort", min_length=1)


class TickPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    now: datetime | None = None


class WakeSignalPayload(BaseModel):
    wake_id: str = Field(..., min_length=1)
    runtime_id: str = Field(..., min_length=1)
    intent_id: str = Field(..., min_length=1)
    action_type: str = Field(..., min_length=1)
    policy_decision_ref: str = Field(..., min_length=1)
    interaction_id: str = Field(..., min_length=1)
    woken_at: datetime
    reason: str = Field(default="proactive_intent_allowed", min_length=1)
    intent_version: int = Field(default=1, ge=1)
    scope: dict[str, Any] | None = None


class ProactiveBeginPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    wake: WakeSignalPayload


class ProactiveGuardPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    wake_id: str = Field(..., min_length=1)
    raw_body_response: str = Field(...)


class ProactiveCommitPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    wake_id: str = Field(..., min_length=1)
    delivery_receipt_id: str = Field(...)
    channel: str = Field(default="workbench_outbox", min_length=1)
    delivered_at: datetime | None = None


class ProactiveAbortPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    wake_id: str = Field(..., min_length=1)
    reason: str = Field(default="delivery_failed", min_length=1)


class MemoryPurgePayload(BaseModel):
    session_id: str | None = None
    record_ids: list[str] | None = None


class ExplicitMemoryItemPayload(BaseModel):
    summary: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=2000)
    standing: bool = False
    kind: str = Field(default="", max_length=64)
    facets: list[str] = Field(default_factory=list)
    occurred_at_hint: str | None = Field(default=None, max_length=32)
    source_message: str | None = Field(default=None, max_length=4000)
    action: Literal["new", "updates", "contradicts", "forgets"] = "new"
    target_id: str | None = Field(default=None, max_length=32)


class MemoryWritePayload(BaseModel):
    """Canonical host explicit-write payload (replaces `mr_mem_write` / `<memory>` writes)."""

    session_id: str = Field(default="default", max_length=128)
    request_id: str | None = Field(default=None, max_length=128)
    message_id: str | None = Field(default=None, max_length=128)
    occurred_at: datetime | None = None
    source: str = Field(default="explicit_write", max_length=64)
    compile_profile: str | None = Field(default=None, max_length=32)
    summary: str | None = Field(default=None, max_length=2000)
    text: str | None = Field(default=None, max_length=2000)
    standing: bool = False
    kind: str = Field(default="", max_length=64)
    facets: list[str] = Field(default_factory=list)
    occurred_at_hint: str | None = Field(default=None, max_length=32)
    source_message: str | None = Field(default=None, max_length=4000)
    action: Literal["new", "updates", "contradicts", "forgets"] = "new"
    target_id: str | None = Field(default=None, max_length=32)
    items: list[ExplicitMemoryItemPayload] = Field(default_factory=list)


class MemoryCompactFlushPayload(BaseModel):
    """Canonical incremental pre-compaction flush payload with MR-maintained watermarks."""

    session_id: str = Field(default="default", min_length=1, max_length=128)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    keep_recent_turns: int = Field(default=0, ge=0, le=200)
    defer_compile: bool = True
    compile_profile: str | None = Field(default=None, max_length=32)
    request_id: str | None = Field(default=None, max_length=128)
    register_compacted_window: bool = True


class MemorySearchPayload(BaseModel):
    """Canonical semantic / bitemporal / time-window search exit via Mind-Runtime."""

    query: str = Field(default="", max_length=4096)
    top_k: int = Field(default=6, ge=1, le=100)
    preset: str = Field(default="v4.1_interactive", max_length=64)
    as_of: str | None = Field(default=None, max_length=64)
    time_from: str | None = Field(default=None, max_length=64)
    time_to: str | None = Field(default=None, max_length=64)
    include_spans: bool = True
    include_noop: bool = False
    include_standing: bool = True
    overview_mode: Literal["auto", "always", "off"] | None = None
    filter_session_id: str | None = Field(default=None, max_length=128)
    decision_mode: Literal["off", "uncertain", "always"] | None = None


class MemorySessionSearchPayload(BaseModel):
    """Canonical verbatim raw-span session search exit via Mind-Runtime."""

    query: str = Field(default="", max_length=1024)
    match_mode: Literal["hybrid", "literal", "regex"] = "hybrid"
    session_id: str | None = Field(default=None, max_length=128)
    time_from: str | None = Field(default=None, max_length=64)
    time_to: str | None = Field(default=None, max_length=64)
    msg_from: str | int | None = None
    msg_to: str | int | None = None
    recent_turns: int | None = Field(default=None, ge=1, le=200)
    context_turns: int = Field(default=1, ge=0, le=3)
    roles: list[str] | None = None
    as_of: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=12, ge=1, le=100)
    max_chars: int = Field(default=8000, ge=200, le=64000)


class MemorySleepPayload(BaseModel):
    """Canonical TrueSpan sleep consolidation & inspiration discovery exit via Mind-Runtime."""

    as_of: str | None = Field(default=None, max_length=64)
    auto_wire_high_conf_after: bool = False
    discover_inspirations: bool = False
    inspiration_mode: Literal["daydream", "dream"] = "dream"


class ReflectionPayload(BaseModel):
    text: str = Field(..., min_length=1, max_length=1200)
    mood_tag: str = Field(default="sadness", min_length=1, max_length=64)
    occurred_at: datetime | None = None


class IntimatePulsePayload(BaseModel):
    """Sanitized emotional-density pulse from the isolated intimate specialist (O13-safe)."""

    intensity: Literal["low", "medium", "high"] = "medium"
    tone: Literal[
        "warm_tender", "passionate", "playful", "afterglow", "abrupt_stop"
    ] = "warm_tender"
    turns: int = Field(default=1, ge=1, le=500)
    duration_min: int = Field(default=0, ge=0, le=600)
    afterglow_note: str = Field(default="", max_length=240)
    occurred_at: datetime | None = None


_INTIMATE_TONE_LABELS: dict[str, str] = {
    "warm_tender": "温存余韵",
    "passionate": "热烈亲近",
    "playful": "轻松打趣",
    "afterglow": "余韵绵长",
    "abrupt_stop": "中途收尾",
}
_INTIMATE_TAG_RE = re.compile(r"<[^>]{1,80}>")


def _write_turn_to_mr_mem(
    slot: _AgentSlot,
    *,
    request_id: str,
    interaction_id: str,
    session_id: str,
    user_message: str,
    assistant_prose: str,
    occurred_at: datetime,
    timestamp_ms: int,
    raw_assistant_reply: str | None = None,
) -> list[dict[str, Any]]:
    effective_session = session_id.strip() or f"default:{slot.agent_id}"
    if slot.truespan_inline_engine is not None:
        receipt = slot.truespan_inline_engine.post_turn(
            interaction_id=interaction_id,
            session_id=effective_session,
            user_message=user_message,
            raw_assistant_reply=(
                raw_assistant_reply if raw_assistant_reply is not None else assistant_prose
            ),
            occurred_at=occurred_at,
        )
        return [
            {
                "request_id": request_id,
                "session_id": effective_session,
                "window_id": receipt.window_id,
                "touched_ids": list(receipt.touched_ids),
                "admission_path": receipt.admission_path,
                "compiler_llm_calls": receipt.compiler_llm_calls,
                "proposal_present": receipt.proposal_present,
            }
        ]
    if slot.mr_mem_binding is not None:
        return slot.mr_mem_binding.commit_turn_messages(
            interaction_id=interaction_id,
            session_id=effective_session,
            user_message=user_message,
            assistant_prose=assistant_prose,
            occurred_at=occurred_at,
        )
    if slot.mr_mem_client is not None:
        slot.mr_mem_client.add(
            request_id=request_id,
            session_id=effective_session,
            messages=[
                {
                    "role": "user",
                    "content": user_message,
                    "timestamp": int(timestamp_ms),
                },
                {
                    "role": "assistant",
                    "content": assistant_prose,
                    "timestamp": int(timestamp_ms),
                },
            ],
        )
        return [
            {
                "request_id": request_id,
                "session_id": effective_session,
                "record_ids": [f"{request_id}:0", f"{request_id}:1"],
            }
        ]
    return []


def _settle_recovered_intent(
    slot: _AgentSlot,
    intent_id: str,
    target_status: IntentStatus,
    *,
    reason_codes: tuple[str, ...],
    occurred_at: datetime,
    idempotency_prefix: str,
) -> None:
    """Idempotently advance a recovered ALLOWED intent in intents.sqlite to its terminal status."""
    try:
        history = slot.intent_lifecycle.backend.history(slot.user_scope, intent_id)
    except KeyError:
        return
    if not history:
        return
    current = history[-1]
    if current.status is target_status:
        return
    if current.status is not IntentStatus.ALLOWED:
        _logger.warning(
            "Recovered intent %s for agent=%s has unexpected status=%s (wanted %s); skipping",
            intent_id,
            slot.agent_id,
            current.status.value,
            target_status.value,
        )
        return
    slot.intent_lifecycle.transition(
        scope=slot.user_scope,
        intent_id=intent_id,
        to_status=target_status,
        reason_codes=reason_codes,
        occurred_at=occurred_at,
        idempotency_key=f"{idempotency_prefix}-{intent_id}-v{current.sync.version}",
    )


def _flush_memory_sync_outbox(
    slot: _AgentSlot,
    *,
    limit: int = 5,
    ignore_schedule: bool = False,
) -> dict[str, int]:
    if (
        slot.truespan_inline_engine is None
        and slot.mr_mem_binding is None
        and slot.mr_mem_client is None
    ):
        counts = slot.memory_sync_outbox.counts()
        return {"synced": 0, "pending": counts["pending"], "dead": counts["dead"]}
    flushed = 0
    with slot._outbox_lock:
        rows = slot.memory_sync_outbox.due_pending(
            limit=limit, ignore_schedule=ignore_schedule
        )
        for row in rows:
            req_id = str(row["request_id"])
            try:
                occ_dt = datetime.fromisoformat(str(row["occurred_at"])).astimezone(UTC)
                receipts = _write_turn_to_mr_mem(
                    slot,
                    request_id=req_id,
                    interaction_id=str(row["interaction_id"]),
                    session_id=str(row["session_id"]),
                    user_message=str(row["user_message"]),
                    assistant_prose=str(row["assistant_prose"]),
                    occurred_at=occ_dt,
                    timestamp_ms=int(row["timestamp_ms"]),
                    raw_assistant_reply=(
                        str(row["raw_assistant_reply"])
                        if row.get("raw_assistant_reply") is not None
                        else None
                    ),
                )
                slot.memory_sync_outbox.mark_synced(req_id)
                win_id = (
                    str(receipts[0].get("window_id") or "")
                    if receipts and isinstance(receipts[0], Mapping)
                    else ""
                )
                slot.memory_watermark_store.record_committed_turn(
                    session_id=str(row["session_id"]),
                    user_message=str(row["user_message"]),
                    assistant_prose=str(row["assistant_prose"]),
                    occurred_at=occ_dt,
                    interaction_id=str(row["interaction_id"]),
                    window_id=win_id,
                )
                flushed += 1
            except Exception as exc:  # noqa: BLE001 — durable retry boundary
                slot.memory_sync_outbox.mark_attempt_failed(req_id, error=str(exc))
                _logger.warning(
                    "MR-Mem outbox replay failed agent=%s request_id=%s: %s",
                    slot.agent_id,
                    req_id,
                    exc,
                )
        counts = slot.memory_sync_outbox.counts()
    return {"synced": flushed, "pending": counts["pending"], "dead": counts["dead"]}


def create_app(
    pool: MultiAgentRuntimePool,
    *,
    bearer_token: str | None = None,
    admin_bearer_token: str | None = None,
    scoped_tokens: Mapping[str, Mapping[str, Any]] | None = None,
    require_separate_admin: bool = False,
    mr_mem_admin_token_env: str | None = None,
) -> FastAPI:
    """Build the multi-agent Mind-Runtime FastAPI app."""
    if mr_mem_admin_token_env is not None:
        pool._mr_mem_admin_token_env = mr_mem_admin_token_env.strip() or None
    app = FastAPI(title="Mind-Runtime Multi-Agent Host API", version="1.2.0")

    norm_bearer = bearer_token.strip() if bearer_token and bearer_token.strip() else None
    norm_admin = (
        admin_bearer_token.strip()
        if admin_bearer_token and admin_bearer_token.strip()
        else None
    )
    norm_scoped: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    for tok, meta in (scoped_tokens or {}).items():
        if not isinstance(tok, str) or not tok.strip() or not isinstance(meta, Mapping):
            continue
        raw_agents = meta.get("agents") or ()
        raw_caps = meta.get("capabilities") or ()
        agents_set = frozenset(
            "*" if str(a).strip() == "*" else validate_agent_id(str(a))
            for a in raw_agents
            if str(a).strip()
        )
        caps_set = frozenset(str(c).strip() for c in raw_caps if str(c).strip())
        norm_scoped[tok.strip()] = (agents_set, caps_set)

    auth_enabled = bool(
        norm_bearer or norm_admin or norm_scoped or require_separate_admin
    )
    separate_admin_enforced = bool(norm_admin or norm_scoped or require_separate_admin)

    def _authorize_request(
        authorization: str | None,
        *,
        required_capability: str = "chat",
        agent_id: str | None = None,
    ) -> None:
        if not auth_enabled:
            return
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="unauthorized")
        presented = authorization[len("Bearer ") :].strip()
        if not presented:
            raise HTTPException(status_code=401, detail="unauthorized")

        matched_agents: frozenset[str] | None = None
        matched_caps: frozenset[str] | None = None

        if norm_admin is not None and hmac.compare_digest(presented, norm_admin):
            matched_agents = frozenset({"*"})
            matched_caps = frozenset({"chat", "proactive", "memory.admin"})
        else:
            for tok_key, (a_set, c_set) in norm_scoped.items():
                if hmac.compare_digest(presented, tok_key):
                    matched_agents = a_set
                    matched_caps = c_set
                    break
            if (
                matched_caps is None
                and norm_bearer is not None
                and hmac.compare_digest(presented, norm_bearer)
            ):
                matched_agents = frozenset({"*"})
                matched_caps = (
                    frozenset({"chat", "proactive"})
                    if separate_admin_enforced
                    else frozenset({"chat", "proactive", "memory.admin"})
                )

        if matched_caps is None or matched_agents is None:
            raise HTTPException(status_code=401, detail="unauthorized")

        if required_capability not in matched_caps:
            detail = (
                "admin_capability_required"
                if required_capability == "memory.admin"
                else "capability_forbidden"
            )
            raise HTTPException(status_code=403, detail=detail)

        if agent_id is not None and "*" not in matched_agents:
            try:
                norm_aid = validate_agent_id(agent_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            if norm_aid not in matched_agents:
                raise HTTPException(status_code=403, detail="agent_scope_forbidden")

    def _check_auth(
        authorization: str | None,
        *,
        required_capability: str = "chat",
        agent_id: str | None = None,
    ) -> None:
        _authorize_request(
            authorization,
            required_capability=required_capability,
            agent_id=agent_id,
        )

    def _resolve_slot(agent_id: str) -> _AgentSlot:
        try:
            return pool.get_slot(agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except AgentAccessForbiddenError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except PermissionError as exc:
            _logger.error(
                "Agent storage permission error for agent_id=%s: %s", agent_id, exc
            )
            raise HTTPException(
                status_code=503, detail="agent_storage_permission_error"
            ) from None
        except OverflowError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from None
        except AgentDirectoryLockedError:
            raise HTTPException(
                status_code=503,
                detail="agent_storage_locked_by_another_process",
            ) from None

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "agents": list(pool.agent_ids()),
            "agent_status": pool.agent_status(),
            "body_semantic_ir": True,
            "memory_mode": pool.memory_mode,
            "mr_mem_api_mode": pool._mr_mem_api_mode,
            "mr_mem_decision_mode": pool._mr_mem_decision_mode,
            "truespan_inspiration_enabled": pool._truespan_inspiration_enabled,
        }

    @app.get("/v1/prompt-contract")
    def prompt_contract(
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization)
        return {
            "schema_version": "semantic_ir_v1",
            "static_system_instruction": BODY_IR_INSTRUCTION,
            "static_instruction_sha256": _STATIC_INSTRUCTION_SHA256,
            "truespan_inline_enabled": pool._truespan_inspiration_enabled,
        }

    @app.post("/v1/turns/begin")
    def begin_turn(
        payload: BeginTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="chat", agent_id=payload.agent_id)
        if payload.occurred_at is not None:
            if payload.occurred_at.tzinfo is None or payload.occurred_at.utcoffset() is None:
                raise HTTPException(
                    status_code=400, detail="occurred_at must include timezone info"
                )
            effective_occurred_at = payload.occurred_at.astimezone(UTC)
        else:
            effective_occurred_at = datetime.now(UTC)

        slot = _resolve_slot(payload.agent_id)
        effective_message_id = payload.message_id.strip() or f"srv-{uuid.uuid4().hex[:12]}"

        def _do_begin() -> tuple[
            str,
            MrTurnHandle | None,
            str | None,
            str,
            str,
            str,
            str,
            tuple[str, ...],
            dict[str, Any],
        ]:
            slot.expire_stale_handle_locked()
            if slot.active_handle is not None:
                return "busy", None, None, "", "", "", "", (), {}
            slot.clock.set(effective_occurred_at)
            slot.history_context.set_active(
                payload.session_id,
                tuple(payload.recent_messages),
            )
            try:
                h = slot.adapter.begin_turn(
                    message=payload.message,
                    channel=payload.channel,
                    session_id=payload.session_id,
                    message_id=effective_message_id,
                    occurred_at=effective_occurred_at,
                )
            finally:
                slot.history_context.clear_active()
                slot.clock.set(None)
            if h is not None:
                slot.active_handle = h
                slot.active_expires_at = time.monotonic() + slot.turn_ttl_s
                pending_insp_id: str | None = None
                proposal_instruction = ""
                proposal_static_prefix = ""
                proposal_dynamic_tail = ""
                warm_session_context = ""
                if slot.truespan_inline_engine is not None:
                    pending_insp_id = slot.proactive_ledger.get_pending_proactive_inspiration(
                        agent_id=slot.agent_id,
                        now=effective_occurred_at,
                    )
                    try:
                        turn_ctx = slot.truespan_inline_engine.pre_turn(
                            session_id=payload.session_id,
                            user_message=payload.message,
                            as_of=effective_occurred_at,
                            pending_proactive_inspiration_id=pending_insp_id,
                        )
                        proposal_instruction = turn_ctx.body_piggyback_instruction
                        proposal_static_prefix = turn_ctx.body_piggyback_static_prefix
                        proposal_dynamic_tail = turn_ctx.body_piggyback_dynamic_tail
                        if turn_ctx.warm_session_windows and not (
                            turn_ctx.abstained and turn_ctx.forget_tombstones
                        ):
                            warm_session_context = render_warm_session_context(
                                turn_ctx.warm_session_windows
                            )
                    except Exception as exc:  # noqa: BLE001 — fail-soft TrueSpan pre-turn
                        _logger.warning(
                            "TrueSpan pre_turn failed (fail-soft) agent=%s: %s",
                            slot.agent_id,
                            exc,
                        )
                        if pending_insp_id:
                            proposal_instruction = build_proactive_inspiration_dismiss_hint(
                                pending_insp_id
                            )
                            proposal_dynamic_tail = proposal_instruction
                cues = _slot_affect_shift_cues(slot, effective_occurred_at)
                signals = _slot_behavior_signals(slot, effective_occurred_at)
                return (
                    "ok",
                    h,
                    pending_insp_id,
                    proposal_instruction,
                    proposal_static_prefix,
                    proposal_dynamic_tail,
                    warm_session_context,
                    cues,
                    signals,
                )
            return "failed", None, None, "", "", "", "", (), {}

        (
            status,
            handle,
            pending_insp_id,
            proposal_instruction,
            proposal_static_prefix,
            proposal_dynamic_tail,
            warm_session_context,
            affect_cues,
            signals,
        ) = slot.run(_do_begin)
        if status == "busy":
            raise HTTPException(status_code=409, detail="agent_turn_in_progress")
        if handle is None:
            raise HTTPException(status_code=503, detail="begin_turn_failed")

        raw_rendered = render_bounded_context(handle.bounded_context) or ""
        rendered = project_turn_context(
            raw_rendered,
            config=pool._injection_config,
            baseline_guidance=slot.baseline_guidance,
            affect_shift_cues=affect_cues,
            cadence_style=str(signals.get("cadence_style", "normal")),
            is_proactive=False,
        )
        if warm_session_context:
            rendered = (
                f"{rendered}\n\n{warm_session_context}" if rendered else warm_session_context
            )
        prompt_block = (
            f"{rendered}\n\n{BODY_IR_INSTRUCTION}" if rendered else BODY_IR_INSTRUCTION
        )
        if proposal_instruction:
            prompt_block = f"{prompt_block}\n\n{proposal_instruction}"
        resp_body: dict[str, Any] = {
            "ok": True,
            "agent_id": validate_agent_id(payload.agent_id),
            "interaction_id": handle.interaction_id,
            "turn_id": handle.turn_id,
            "prompt_block": prompt_block,
            "static_system_instruction": BODY_IR_INSTRUCTION,
            "static_instruction_sha256": _STATIC_INSTRUCTION_SHA256,
            "turn_context_block": rendered,
            "raw_turn_context_block": raw_rendered,
            "behavior_signals": signals,
        }
        if slot.truespan_inline_engine is not None:
            resp_body["truespan_proposal_instruction"] = proposal_instruction
            resp_body["truespan_proposal_static_prefix"] = proposal_static_prefix
            resp_body["truespan_proposal_dynamic_tail"] = proposal_dynamic_tail
            resp_body["pending_proactive_inspiration_id"] = pending_insp_id
            if warm_session_context:
                resp_body["warm_session_context"] = warm_session_context
        return resp_body

    @app.post("/v1/turns/commit")
    def commit_turn(
        payload: CommitTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="chat", agent_id=payload.agent_id)
        slot = _resolve_slot(payload.agent_id)

        def _do_commit() -> dict[str, Any]:
            expired_id = slot.expire_stale_handle_locked()
            if expired_id == payload.interaction_id:
                extracted = extract_body_ir(payload.raw_body_response)
                return {
                    "ok": False,
                    "reason": "turn_expired",
                    "prose": extracted.prose,
                    "applied": False,
                    "affect_deltas": {},
                    "durable_units": [],
                    "memory_receipts": [],
                }
            handle = slot.active_handle
            if handle is None or handle.interaction_id != payload.interaction_id:
                extracted = extract_body_ir(payload.raw_body_response)
                return {
                    "ok": False,
                    "reason": "unknown_interaction_id",
                    "prose": extracted.prose,
                    "applied": False,
                    "affect_deltas": {},
                    "durable_units": [],
                    "memory_receipts": [],
                }
            slot.active_handle = None
            slot.active_expires_at = 0.0
            stripped_proposal = (
                strip_body_inline_proposal(payload.raw_body_response)
                if slot.truespan_inline_engine is not None
                else None
            )
            ir_input_reply = (
                stripped_proposal.clean_reply
                if stripped_proposal is not None
                else payload.raw_body_response
            )
            # Stage Body <mr_ir> proposals INSIDE the active turn lease first,
            # run ExpressionGuard on the clean prose (required by SURFACE_V1),
            # then commit atomically through TurnOrchestrator.commit_turn().
            slot.clock.set(handle.occurred_at)
            try:
                ir_result = slot.adapter.apply_body_semantic_ir(
                    handle,
                    ir_input_reply,
                    occurred_at=handle.occurred_at,
                )
                guard_ok = slot.adapter.guard_turn_prose(handle, ir_result.prose)
                committed = slot.adapter.commit_turn(handle)
            finally:
                slot.clock.set(None)
            memory_receipts: list[dict[str, Any]] = []
            memory_enabled = (
                slot.truespan_inline_engine is not None
                or slot.mr_mem_binding is not None
                or slot.mr_mem_client is not None
            )
            memory_sync_status = "disabled" if not memory_enabled else "skipped"
            memory_request_id: str | None = None
            if committed:
                if slot.truespan_inline_engine is not None:
                    slot.proactive_ledger.clear_pending_proactive_inspiration(
                        agent_id=slot.agent_id
                    )
                effective_commit_at = handle.occurred_at or datetime.now(UTC)
                effective_commit_session = handle.session_id.strip() or f"default:{slot.agent_id}"
                if handle.user_message.strip():
                    slot.history_context.record_committed(
                        occurred_at=effective_commit_at,
                        session_id=effective_commit_session,
                        text=handle.user_message,
                    )
                if ir_result.prose.strip():
                    slot.history_context.record_committed(
                        occurred_at=effective_commit_at,
                        session_id=effective_commit_session,
                        text=ir_result.prose,
                    )
                    slot.proactive_ledger.record_sent_expression(
                        expression_id=f"reply-{handle.interaction_id}",
                        prose=ir_result.prose,
                        receipt_ref=f"turn:{handle.interaction_id}",
                        sent_at=effective_commit_at,
                    )
                if memory_enabled and not pool._mr_mem_async_write:
                    _flush_memory_sync_outbox(slot, limit=5)
                if (
                    memory_enabled
                    and guard_ok
                    and handle.user_message.strip()
                    and ir_result.prose.strip()
                ):
                    effective_at = handle.occurred_at or datetime.now(UTC)
                    effective_session = (
                        handle.session_id.strip() or f"default:{slot.agent_id}"
                    )
                    request_id = f"mr-turn:{slot.agent_id}:{handle.interaction_id}"
                    memory_request_id = request_id
                    ts_ms = int(effective_at.astimezone(UTC).timestamp() * 1000)
                    if pool._mr_mem_async_write and slot.truespan_inline_engine is None:
                        slot.memory_sync_outbox.enqueue(
                            request_id=request_id,
                            agent_id=slot.agent_id,
                            interaction_id=handle.interaction_id,
                            session_id=effective_session,
                            user_message=handle.user_message,
                            assistant_prose=ir_result.prose,
                            occurred_at=effective_at,
                            timestamp_ms=ts_ms,
                            last_error="async_queued",
                        )
                        memory_sync_status = "queued"
                        slot.trigger_async_memory_sync(limit=10)
                    else:
                        try:
                            memory_receipts = _write_turn_to_mr_mem(
                                slot,
                                request_id=request_id,
                                interaction_id=handle.interaction_id,
                                session_id=effective_session,
                                user_message=handle.user_message,
                                assistant_prose=ir_result.prose,
                                occurred_at=effective_at,
                                timestamp_ms=ts_ms,
                                raw_assistant_reply=payload.raw_body_response,
                            )
                            memory_sync_status = "synced"
                            win_id = (
                                str(memory_receipts[0].get("window_id") or "")
                                if memory_receipts and isinstance(memory_receipts[0], Mapping)
                                else ""
                            )
                            slot.memory_watermark_store.record_committed_turn(
                                session_id=effective_session,
                                user_message=handle.user_message,
                                assistant_prose=ir_result.prose,
                                occurred_at=effective_at,
                                interaction_id=handle.interaction_id,
                                window_id=win_id,
                            )
                        except Exception as exc:  # noqa: BLE001 — fail-soft host memory boundary
                            slot.memory_sync_outbox.enqueue(
                                request_id=request_id,
                                agent_id=slot.agent_id,
                                interaction_id=handle.interaction_id,
                                session_id=effective_session,
                                user_message=handle.user_message,
                                assistant_prose=ir_result.prose,
                                occurred_at=effective_at,
                                timestamp_ms=ts_ms,
                                last_error=str(exc),
                                raw_assistant_reply=payload.raw_body_response,
                            )
                            memory_sync_status = "queued"
                            _logger.warning(
                                "MR-Mem commit queued for durable replay agent=%s "
                                "interaction=%s: %s",
                                slot.agent_id,
                                handle.interaction_id,
                                exc,
                            )
                if (
                    memory_sync_status != "synced"
                    and stripped_proposal is not None
                    and isinstance(stripped_proposal.proposal, Mapping)
                    and slot.truespan_inspiration_worker is not None
                ):
                    raw_dismissed = stripped_proposal.proposal.get("dismissed_inspiration_ids")
                    dismissed_ids: list[str] = []
                    if isinstance(raw_dismissed, str) and raw_dismissed.strip():
                        dismissed_ids.append(raw_dismissed.strip())
                    elif isinstance(raw_dismissed, (list, tuple)):
                        dismissed_ids.extend(
                            str(mid).strip()
                            for mid in raw_dismissed
                            if isinstance(mid, str) and mid.strip()
                        )
                    for mid in dismissed_ids:
                        slot.truespan_inspiration_worker.dismiss_material(
                            mid, reason="user_dismissed"
                        )
                try:
                    wire_live_trace_after_turn(
                        slot.orchestrator, slot.ow_sink, handle.interaction_id
                    )
                except Exception as exc:  # noqa: BLE001 — fail-open OW observer
                    _logger.warning(
                        "OW live trace wiring failed (fail-open) agent=%s interaction=%s: %s",
                        slot.agent_id,
                        handle.interaction_id,
                        exc,
                    )
            return {
                "ok": committed,
                "agent_id": validate_agent_id(payload.agent_id),
                "interaction_id": handle.interaction_id,
                "prose": ir_result.prose,
                "applied": bool(committed and ir_result.applied),
                "affect_deltas": dict(ir_result.affect_deltas) if committed else {},
                "durable_units": [
                    {
                        "evidence_id": u.evidence_id,
                        "summary": u.summary,
                        "quote": u.quote,
                        "kind": u.kind,
                        "action": u.action,
                        "time_expr": u.time_expr,
                    }
                    for u in ir_result.durable_units
                ],
                "memory_receipts": memory_receipts,
                "memory_sync_status": memory_sync_status,
                "memory_request_id": memory_request_id,
                "dropped_ungrounded": ir_result.dropped_ungrounded,
                "parse_error": ir_result.parse_error,
            }

        return slot.run(_do_commit)

    @app.post("/v1/turns/abort")
    def abort_turn(
        payload: AbortTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="chat", agent_id=payload.agent_id)
        slot = _resolve_slot(payload.agent_id)

        def _do_abort() -> bool:
            expired_id = slot.expire_stale_handle_locked()
            if expired_id == payload.interaction_id:
                return False
            handle = slot.active_handle
            if handle is None or handle.interaction_id != payload.interaction_id:
                return False
            slot.active_handle = None
            slot.active_expires_at = 0.0
            return slot.adapter.abort_turn(handle, reason=payload.reason)

        return {"ok": slot.run(_do_abort)}

    @app.post("/v1/ticks")
    @app.post("/v1/ticks/run")
    def run_tick(
        payload: TickPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=payload.agent_id)
        effective_now = (
            _require_aware_utc(payload.now, "now")
            if payload.now is not None
            else datetime.now(UTC)
        )
        slot = _resolve_slot(payload.agent_id)

        def _do_tick() -> dict[str, Any]:
            slot.expire_stale_handle_locked()
            if slot.active_handle is not None:
                return {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "skipped": "turn_in_progress",
                    "wake": None,
                    "workbench_dedupe_key": None,
                }
            slot.clock.set(effective_now)
            try:
                # Supersede stale DEFERRED ON_CONTEXT_CHANGE intents from earlier
                # ticks so context transitions (quiet hours end, active window end,
                # user reply) are freshly reconsidered without blocking forever.
                for existing in slot.intent_lifecycle.backend.current(slot.user_scope):
                    if (
                        existing.status is IntentStatus.DEFERRED
                        and existing.reconsideration_policy
                        is ReconsiderationPolicy.ON_CONTEXT_CHANGE
                    ):
                        prev_tx = slot.intent_lifecycle.backend.transitions(
                            slot.user_scope, existing.intent_id
                        )
                        if not prev_tx or prev_tx[-1].occurred_at < effective_now:
                            slot.intent_lifecycle.transition(
                                slot.user_scope,
                                existing.intent_id,
                                IntentStatus.SUPERSEDED,
                                ("context_changed_reconsider",),
                                effective_now,
                                f"tick-reconsider-{existing.intent_id}-{effective_now.isoformat()}",
                            )
                if slot.truespan_inspiration_worker is not None:
                    try:
                        bg_report = slot.truespan_inspiration_worker.refresh(
                            mode=CognitiveMode.DAYDREAM,
                            now=effective_now,
                        )
                        if bg_report.refreshed or (
                            bg_report.skipped_reason
                            and bg_report.skipped_reason.startswith("error:")
                        ):
                            slot.orchestrator.trace.record(
                                f"cognitive-tick-{effective_now.isoformat()}",
                                "background_truespan_inspiration",
                                outcome=(
                                    f"refreshed={bg_report.refreshed};"
                                    f"new={bg_report.new_memory_ids};"
                                    f"discovered={bg_report.discovered_materials};"
                                    f"pending={bg_report.pending_materials};"
                                    f"skip={bg_report.skipped_reason or 'none'}"
                                ),
                                at=effective_now,
                            )
                    except Exception as exc:  # noqa: BLE001 — fail-soft tick refresh
                        _logger.warning(
                            "TrueSpan background refresh failed (fail-soft) agent=%s: %s",
                            slot.agent_id,
                            exc,
                        )
                report = slot.ticker.tick(scope=slot.user_scope, now=effective_now)
                deferred_reasons: list[str] = []
                for current_intent in slot.intent_lifecycle.backend.current(slot.user_scope):
                    if current_intent.status is not IntentStatus.DEFERRED:
                        continue
                    transitions = slot.intent_lifecycle.backend.transitions(
                        slot.user_scope, current_intent.intent_id
                    )
                    if transitions and transitions[-1].occurred_at == effective_now:
                        deferred_reasons.extend(transitions[-1].reason_codes)
            finally:
                slot.clock.set(None)

            signals = _slot_behavior_signals(slot, effective_now)
            wake = report.wake_signal
            if wake is not None and signals.get("cooling_off"):
                wake = None
                if "affect_cooling_off" not in deferred_reasons:
                    deferred_reasons.append("affect_cooling_off")
            _flush_memory_sync_outbox(slot, limit=5)
            return {
                "ok": True,
                "agent_id": slot.agent_id,
                "tick_ref": report.tick_ref,
                "allowed": 0 if signals.get("cooling_off") else report.policy_allowed,
                "deferred": (
                    report.policy_deferred + (1 if report.wake_signal is not None else 0)
                    if signals.get("cooling_off")
                    else report.policy_deferred
                ),
                "denied": report.policy_denied,
                "deferred_reasons": deferred_reasons,
                "behavior_signals": signals,
                "wake": wake.as_dict() if wake is not None else None,
                "workbench_dedupe_key": (
                    f"mr-proactive:{slot.agent_id}:{wake.wake_id}"
                    if wake is not None
                    else None
                ),
            }

        return slot.run(_do_tick)

    @app.post("/v1/proactive/begin")
    def proactive_begin(
        payload: ProactiveBeginPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=payload.agent_id)
        woken_at_utc = _require_aware_utc(payload.wake.woken_at, "wake.woken_at")
        slot = _resolve_slot(payload.agent_id)
        if payload.wake.scope is not None:
            raw_domain = payload.wake.scope.get("domain")
            raw_user_id = payload.wake.scope.get("user_id")
            if raw_domain != slot.user_scope.domain.value or (
                raw_user_id is not None and raw_user_id != slot.user_scope.user_id
            ):
                raise HTTPException(status_code=422, detail="wake_scope_mismatch")

        wake = WakeSignal(
            wake_id=payload.wake.wake_id,
            runtime_id=payload.wake.runtime_id,
            scope=slot.user_scope,
            intent_id=payload.wake.intent_id,
            action_type=payload.wake.action_type,
            policy_decision_ref=payload.wake.policy_decision_ref,
            interaction_id=payload.wake.interaction_id,
            woken_at=woken_at_utc,
            reason=payload.wake.reason,
            intent_version=payload.wake.intent_version,
        )

        def _do_proactive_begin() -> tuple[int, dict[str, Any]]:
            slot.clock.set(woken_at_utc)
            try:
                pending_ctx = slot.ticker.get_pending_wake_context(wake.wake_id)
                transition_result = (
                    pending_ctx.get("transition_result")
                    if isinstance(pending_ctx, dict)
                    else None
                )
                result = slot.adapter.begin_proactive_turn(wake)
            finally:
                slot.clock.set(None)

            if result.status is HostTurnStatus.FAILED:
                status_code = 409 if "wake_conflict" in result.reason_codes else 422
                return status_code, {
                    "ok": False,
                    "wake_id": result.wake_id,
                    "reason_codes": list(result.reason_codes),
                }

            if wake.wake_id not in slot.pending_proactive:
                insp_mat_id: str | None = None
                if isinstance(pending_ctx, dict):
                    insp_obj = pending_ctx.get("inspiration_material")
                    if isinstance(insp_obj, InspirationMaterial):
                        insp_mat_id = insp_obj.material_id
                if insp_mat_id is None and slot.truespan_inspiration_worker is not None:
                    insp_mat_id = slot.truespan_inspiration_worker.get_material_id_for_wake(
                        wake.wake_id
                    )
                slot.pending_proactive[wake.wake_id] = _PendingProactiveTurn(
                    wake=wake,
                    transition_result=(
                        transition_result
                        if isinstance(transition_result, EmotionalTransitionResult)
                        else None
                    ),
                    inspiration_material_id=insp_mat_id,
                )
            raw_rendered = render_bounded_context(result.bounded_context) or ""
            affect_cues = _slot_affect_shift_cues(slot, wake.woken_at)
            signals = _slot_behavior_signals(slot, wake.woken_at)
            recalled_memories = _recall_mood_memories(slot, signals.get("recall_bias"), limit=2)
            rendered = project_turn_context(
                raw_rendered,
                config=pool._injection_config,
                baseline_guidance=slot.baseline_guidance,
                affect_shift_cues=affect_cues,
                cadence_style=str(signals.get("cadence_style", "normal")),
                is_proactive=True,
            )
            return 200, {
                "ok": True,
                "agent_id": slot.agent_id,
                "wake_id": result.wake_id,
                "interaction_id": result.interaction_id,
                "action_type": wake.action_type,
                "status": result.status.value,
                "turn_context_block": rendered,
                "raw_turn_context_block": raw_rendered,
                "behavior_signals": signals,
                "recalled_memories": recalled_memories,
            }

        code, body = slot.run(_do_proactive_begin)
        if code != 200:
            raise HTTPException(status_code=code, detail=body)
        return body

    @app.post("/v1/proactive/guard")
    def proactive_guard(
        payload: ProactiveGuardPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=payload.agent_id)
        clean_prose = extract_body_ir(payload.raw_body_response).prose.strip()
        if not clean_prose:
            raise HTTPException(status_code=400, detail="proactive prose must be non-empty")
        slot = _resolve_slot(payload.agent_id)

        def _do_proactive_guard() -> tuple[int, dict[str, Any]]:
            pending = slot.pending_proactive.get(payload.wake_id)
            if pending is not None:
                slot.clock.set(pending.wake.woken_at)
            try:
                result = slot.adapter.guard_proactive_prose(payload.wake_id, clean_prose)
            finally:
                slot.clock.set(None)

            if result.status is HostTurnStatus.FAILED and result.disposition is None:
                return 409, {
                    "ok": False,
                    "wake_id": result.wake_id,
                    "reason_codes": list(result.reason_codes),
                }
            accepted = result.disposition is ExpressionDisposition.ACCEPT
            if result.disposition is ExpressionDisposition.REJECT:
                slot.pending_proactive.pop(payload.wake_id, None)
            if accepted and pending is not None:
                pending.clean_prose = clean_prose
                try:
                    slot.proactive_ledger.record_authorization(
                        wake_id=payload.wake_id,
                        agent_id=slot.agent_id,
                        interaction_id=pending.wake.interaction_id,
                        intent_id=pending.wake.intent_id,
                        action_type=pending.wake.action_type,
                        woken_at=pending.wake.woken_at,
                        clean_prose=clean_prose,
                        inspiration_material_id=pending.inspiration_material_id,
                    )
                except ValueError as exc:
                    return 409, {
                        "ok": False,
                        "wake_id": payload.wake_id,
                        "reason_codes": [str(exc)],
                    }
            return 200, {
                "ok": accepted,
                "agent_id": slot.agent_id,
                "wake_id": result.wake_id,
                "disposition": (
                    result.disposition.value if result.disposition is not None else "reject"
                ),
                "clean_prose": clean_prose if accepted else None,
                "reason_codes": list(result.reason_codes),
            }

        code, body = slot.run(_do_proactive_guard)
        if code != 200:
            raise HTTPException(status_code=code, detail=body)
        return body

    @app.post("/v1/proactive/commit")
    def proactive_commit(
        payload: ProactiveCommitPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=payload.agent_id)
        receipt_id = payload.delivery_receipt_id.strip()
        if not receipt_id:
            raise HTTPException(
                status_code=400, detail="delivery_receipt_id must be non-empty"
            )
        channel = payload.channel.strip()
        if not channel:
            raise HTTPException(status_code=400, detail="channel must be non-empty")
        explicit_delivered_at = (
            _require_aware_utc(payload.delivered_at, "delivered_at")
            if payload.delivered_at is not None
            else None
        )
        slot = _resolve_slot(payload.agent_id)

        def _do_proactive_commit() -> tuple[int, dict[str, Any]]:
            # Step 1: Durable ledger short-circuit (cross-restart idempotent replay).
            existing_receipt = slot.proactive_ledger.get_receipt(payload.wake_id)
            if existing_receipt is not None:
                if existing_receipt["agent_id"] != slot.agent_id:
                    return 409, {
                        "ok": False,
                        "wake_id": payload.wake_id,
                        "reason_codes": ["wake_agent_mismatch"],
                    }
                if existing_receipt["delivery_receipt_id"] == receipt_id:
                    committed_dt = datetime.fromisoformat(
                        existing_receipt["committed_at"]
                    ).astimezone(UTC)
                    pending_mem = slot.pending_proactive.pop(payload.wake_id, None)
                    if pending_mem is not None:
                        slot.clock.set(committed_dt)
                        try:
                            slot.adapter.commit_proactive_turn(payload.wake_id)
                        finally:
                            slot.clock.set(None)
                    elif slot.truespan_inspiration_worker is not None:
                        slot.truespan_inspiration_worker.consume_for_wake(payload.wake_id)
                    _settle_recovered_intent(
                        slot,
                        existing_receipt["intent_id"],
                        IntentStatus.COMPLETED,
                        reason_codes=("proactive_delivery_committed",),
                        occurred_at=committed_dt,
                        idempotency_prefix="proactive-commit",
                    )
                    auth_row = slot.proactive_ledger.get_authorization(payload.wake_id)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "wake_id": payload.wake_id,
                        "interaction_id": (
                            auth_row["interaction_id"]
                            if auth_row is not None
                            else existing_receipt["intent_id"]
                        ),
                        "status": HostTurnStatus.ALREADY_PROCESSED.value,
                        "delivery_receipt_id": receipt_id,
                        "channel": existing_receipt["channel"],
                        "committed_at": existing_receipt["committed_at"],
                    }
                return 409, {
                    "ok": False,
                    "wake_id": payload.wake_id,
                    "reason_codes": ["conflicting_delivery_receipt_id"],
                }

            # Step 2: Memory pending + durable authorization stub dual check.
            auth = slot.proactive_ledger.get_authorization(payload.wake_id)
            if auth is not None and auth["status"] == "aborted":
                return 409, {
                    "ok": False,
                    "wake_id": payload.wake_id,
                    "reason_codes": ["wake_already_aborted"],
                }

            pending = slot.pending_proactive.get(payload.wake_id)
            recovered_from_stub = False
            if pending is not None:
                committed_at = explicit_delivered_at or pending.wake.woken_at
                slot.clock.set(committed_at)
                try:
                    result = slot.adapter.commit_proactive_turn(payload.wake_id)
                finally:
                    slot.clock.set(None)
                if result.status not in (
                    HostTurnStatus.COMMITTED,
                    HostTurnStatus.ALREADY_PROCESSED,
                ):
                    return 409, {
                        "ok": False,
                        "wake_id": result.wake_id,
                        "reason_codes": list(result.reason_codes),
                    }
                intent_id = pending.wake.intent_id
                action_type = pending.wake.action_type
                prose = pending.clean_prose
                interaction_id = result.interaction_id
                status_str = result.status.value
                insp_mat_id = pending.inspiration_material_id or (
                    auth.get("inspiration_material_id") if auth is not None else None
                )
            elif (
                auth is not None
                and auth["agent_id"] == slot.agent_id
                and auth["status"] == "authorized"
            ):
                recovered_from_stub = True
                committed_at = explicit_delivered_at or datetime.fromisoformat(
                    auth["woken_at"]
                ).astimezone(UTC)
                intent_id = auth["intent_id"]
                action_type = auth["action_type"]
                prose = auth["clean_prose"]
                interaction_id = auth["interaction_id"]
                status_str = HostTurnStatus.COMMITTED.value
                insp_mat_id = auth.get("inspiration_material_id")
            else:
                return 409, {
                    "ok": False,
                    "wake_id": payload.wake_id,
                    "reason_codes": ["unknown_wake_id"],
                }

            try:
                slot.proactive_ledger.record_delivery(
                    wake_id=payload.wake_id,
                    agent_id=slot.agent_id,
                    intent_id=intent_id,
                    action_type=action_type,
                    prose=prose,
                    delivery_receipt_id=receipt_id,
                    channel=channel,
                    committed_at=committed_at,
                    inspiration_material_id=insp_mat_id,
                )
            except ValueError as exc:
                return 409, {"ok": False, "wake_id": payload.wake_id, "detail": str(exc)}

            if recovered_from_stub:
                _settle_recovered_intent(
                    slot,
                    intent_id,
                    IntentStatus.COMPLETED,
                    reason_codes=("proactive_delivery_committed",),
                    occurred_at=committed_at,
                    idempotency_prefix="proactive-commit",
                )
                if slot.truespan_inspiration_worker is not None:
                    slot.truespan_inspiration_worker.consume_for_wake(payload.wake_id)

            # Fail-open OW real-time stream push (never writes MR-Mem).
            if pending is not None and pending.transition_result is not None:
                try:
                    slot.ow_sink.submit(
                        interaction_id=pending.wake.interaction_id,
                        result=pending.transition_result,
                    )
                except Exception as exc:  # noqa: BLE001 — fail-open OW observer
                    _logger.warning(
                        "OW proactive live trace push failed (fail-open) agent=%s wake=%s: %s",
                        slot.agent_id,
                        payload.wake_id,
                        exc,
                    )
            slot.pending_proactive.pop(payload.wake_id, None)
            return 200, {
                "ok": True,
                "agent_id": slot.agent_id,
                "wake_id": payload.wake_id,
                "interaction_id": interaction_id,
                "status": status_str,
                "delivery_receipt_id": receipt_id,
                "channel": channel,
                "committed_at": committed_at.isoformat(),
            }

        code, body = slot.run(_do_proactive_commit)
        if code != 200:
            raise HTTPException(status_code=code, detail=body)
        return body

    @app.post("/v1/proactive/abort")
    def proactive_abort(
        payload: ProactiveAbortPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=payload.agent_id)
        slot = _resolve_slot(payload.agent_id)

        def _do_proactive_abort() -> tuple[int, dict[str, Any]]:
            pending = slot.pending_proactive.pop(payload.wake_id, None)
            aborted_at = datetime.now(UTC)
            try:
                ledger_status = slot.proactive_ledger.mark_aborted(
                    wake_id=payload.wake_id,
                    agent_id=slot.agent_id,
                    reason=payload.reason,
                    updated_at=aborted_at,
                )
            except ValueError as exc:
                return 409, {
                    "ok": False,
                    "wake_id": payload.wake_id,
                    "reason_codes": [str(exc)],
                }
            if pending is not None:
                slot.clock.set(pending.wake.woken_at)
            try:
                result = slot.adapter.abort_proactive_turn(
                    payload.wake_id, reason=payload.reason
                )
            finally:
                slot.clock.set(None)
            if pending is None and ledger_status in ("aborted", "already_aborted"):
                if slot.truespan_inspiration_worker is not None:
                    slot.truespan_inspiration_worker.release_for_wake(payload.wake_id)
                auth_row = slot.proactive_ledger.get_authorization(payload.wake_id)
                if auth_row is not None:
                    _settle_recovered_intent(
                        slot,
                        auth_row["intent_id"],
                        IntentStatus.SUPERSEDED,
                        reason_codes=("proactive_delivery_aborted", payload.reason or "host_abort"),
                        occurred_at=aborted_at,
                        idempotency_prefix="proactive-abort",
                    )
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "wake_id": payload.wake_id,
                    "status": (
                        HostTurnStatus.ABORTED.value
                        if ledger_status == "aborted"
                        else HostTurnStatus.ALREADY_PROCESSED.value
                    ),
                    "reason_codes": [],
                }
            return 200, {
                "ok": result.status
                in (HostTurnStatus.ABORTED, HostTurnStatus.ALREADY_PROCESSED),
                "agent_id": slot.agent_id,
                "wake_id": result.wake_id,
                "status": result.status.value,
                "reason_codes": list(result.reason_codes),
            }

        code, body = slot.run(_do_proactive_abort)
        if code != 200:
            raise HTTPException(status_code=code, detail=body)
        return body

    @app.post("/v1/agents/{agent_id}/memory/purge")
    def purge_agent_memory(
        agent_id: str,
        payload: MemoryPurgePayload | None = None,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="memory.admin", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        session_id = payload.session_id if payload is not None else None
        record_ids = payload.record_ids if payload is not None else None

        def _do_purge() -> tuple[int, dict[str, Any]]:
            try:
                if slot.mr_mem_binding is not None:
                    res = slot.mr_mem_binding.purge(
                        session_id=session_id,
                        record_ids=record_ids,
                    )
                    if record_ids is None:
                        slot.memory_watermark_store.clear_session(session_id)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "memory_mode": pool.memory_mode,
                        **res,
                    }
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.purge(
                        session_id=session_id,
                        record_ids=record_ids,
                    )
                    if record_ids is None:
                        slot.memory_watermark_store.clear_session(session_id)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "memory_mode": pool.memory_mode,
                        **res,
                    }
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except MrMemUnavailable as exc:
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_purge)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "purge_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/write")
    def write_agent_memory(
        agent_id: str,
        payload: MemoryWritePayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical explicit memory write exit (replaces direct host `mr_mem_write`/`<memory>`)."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        effective_at = (
            _require_aware_utc(payload.occurred_at, "occurred_at")
            if payload.occurred_at is not None
            else datetime.now(UTC)
        )
        entries: list[ExplicitMemoryEntry] = []
        if payload.items:
            for item in payload.items:
                item_text = (item.summary or item.text or "").strip()
                if not item_text:
                    continue
                entries.append(
                    ExplicitMemoryEntry(
                        text=item_text,
                        standing=item.standing,
                        kind=item.kind,
                        facets=tuple(item.facets),
                        occurred_at_hint=item.occurred_at_hint,
                        source_message=item.source_message,
                        action=item.action,
                        target_id=item.target_id,
                    )
                )
        else:
            single_text = (payload.summary or payload.text or "").strip()
            if single_text:
                entries.append(
                    ExplicitMemoryEntry(
                        text=single_text,
                        standing=payload.standing,
                        kind=payload.kind,
                        facets=tuple(payload.facets),
                        occurred_at_hint=payload.occurred_at_hint,
                        source_message=payload.source_message,
                        action=payload.action,
                        target_id=payload.target_id,
                    )
                )
        if not entries:
            raise HTTPException(
                status_code=400,
                detail="explicit memory write requires nonempty summary/text or items",
            )

        slot = _resolve_slot(agent_id)
        eff_session = payload.session_id.strip() or f"default:{slot.agent_id}"
        eff_profile = (
            payload.compile_profile.strip()
            if isinstance(payload.compile_profile, str) and payload.compile_profile.strip()
            else pool._mr_mem_compile_profile
        )

        def _do_write() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    receipt = slot.truespan_inline_engine.write_explicit(
                        entries=entries,
                        session_id=eff_session,
                        request_id=payload.request_id,
                        occurred_at=effective_at,
                        compile_profile=eff_profile,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": receipt.session_id,
                        "request_id": receipt.request_id,
                        "source": payload.source,
                        "status": receipt.status,
                        "written_count": receipt.written_count,
                        "admission_path": receipt.admission_path,
                        "compiler_used": receipt.compiler_used,
                        "compiler_llm_calls": receipt.compiler_llm_calls,
                        "idempotent_hit": receipt.idempotent_hit,
                        "window_id": receipt.window_id,
                        "window_sha256": receipt.window_sha256,
                        "touched_ids": list(receipt.touched_ids),
                        "repaired_block_ids": list(receipt.repaired_block_ids),
                    }
                if slot.mr_mem_client is not None:
                    messages, inline_proposal = build_explicit_write_payload(
                        entries,
                        session_id=eff_session,
                        occurred_at=effective_at,
                    )
                    canonical = json.dumps(
                        {
                            "user_id": slot.mr_mem_client.user_id,
                            "session_id": eff_session,
                            "messages": messages,
                            "inline_proposal": inline_proposal,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    eff_req_id = (
                        payload.request_id.strip()
                        if isinstance(payload.request_id, str) and payload.request_id.strip()
                        else f"mr-write:{slot.agent_id}:{win_sha[:24]}"
                    )
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        res = slot.mr_mem_client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=messages,
                            inline_proposal=inline_proposal,
                            compile_profile=eff_profile,
                            source_kind="user_authored",
                            window_sha256=win_sha,
                        )
                        return 200, {
                            "ok": True,
                            "agent_id": slot.agent_id,
                            "session_id": eff_session,
                            "request_id": eff_req_id,
                            "source": payload.source,
                            "status": str(res.get("status") or "committed"),
                            "written_count": len(messages),
                            "admission_path": str(res.get("admission_path") or "compiler_fallback"),
                            "compiler_used": str(res.get("compiler_used") or ""),
                            "compiler_llm_calls": int(res.get("compiler_llm_calls") or 0),
                            "idempotent_hit": bool(res.get("idempotent_hit")),
                            "window_id": str(res.get("window_id") or ""),
                            "window_sha256": str(res.get("window_sha256") or win_sha),
                            "touched_ids": [str(x) for x in (res.get("touched_ids") or ())],
                            "repaired_block_ids": [
                                str(x) for x in (res.get("repaired_block_ids") or ())
                            ],
                        }
                    ts_ms = int(effective_at.timestamp() * 1000)
                    legacy_msgs = [
                        {
                            "role": "user",
                            "content": str(m["content"]),
                            "timestamp": ts_ms + i,
                        }
                        for i, m in enumerate(messages)
                    ]
                    slot.mr_mem_client.add(
                        request_id=eff_req_id,
                        session_id=eff_session,
                        messages=legacy_msgs,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "request_id": eff_req_id,
                        "source": payload.source,
                        "status": "committed",
                        "written_count": len(legacy_msgs),
                        "admission_path": "legacy_add",
                        "compiler_used": "legacy",
                        "compiler_llm_calls": 0,
                        "idempotent_hit": False,
                        "window_id": "",
                        "window_sha256": win_sha,
                        "touched_ids": [],
                        "repaired_block_ids": [],
                    }
                if slot.mr_mem_binding is not None:
                    combined = "\n".join(e.text for e in entries)
                    eff_req_id = (
                        payload.request_id.strip()
                        if isinstance(payload.request_id, str) and payload.request_id.strip()
                        else f"mr-write:{slot.agent_id}:{uuid.uuid4().hex[:16]}"
                    )
                    receipts = slot.mr_mem_binding.commit_turn_messages(
                        interaction_id=eff_req_id,
                        session_id=eff_session,
                        user_message=combined,
                        assistant_prose=combined,
                        occurred_at=effective_at,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "request_id": eff_req_id,
                        "source": payload.source,
                        "status": "committed",
                        "written_count": len(entries),
                        "admission_path": "in_process_binding",
                        "compiler_used": "in_process",
                        "compiler_llm_calls": 0,
                        "idempotent_hit": False,
                        "window_id": "",
                        "window_sha256": "",
                        "touched_ids": [],
                        "receipts": receipts,
                    }
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_write)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "memory_write_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/compact-flush")
    def compact_flush_agent_memory(
        agent_id: str,
        payload: MemoryCompactFlushPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical incremental pre-compaction flush with durable MR-maintained watermarks."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        eff_session = payload.session_id.strip() or f"default:{slot.agent_id}"
        eff_profile = (
            payload.compile_profile.strip()
            if isinstance(payload.compile_profile, str) and payload.compile_profile.strip()
            else pool._mr_mem_compile_profile
        )

        def _do_compact_flush() -> tuple[int, dict[str, Any]]:
            memory_enabled = (
                slot.truespan_inline_engine is not None
                or slot.mr_mem_client is not None
                or slot.mr_mem_binding is not None
            )
            if not memory_enabled:
                return 503, {
                    "ok": False,
                    "deferred": True,
                    "reason": "mr_mem_disabled",
                    "detail": "mr_mem_disabled",
                }

            raw_list = [m for m in payload.messages if isinstance(m, Mapping)]
            keep_n = int(payload.keep_recent_turns)
            if keep_n > 0:
                if len(raw_list) <= keep_n:
                    wm = slot.memory_watermark_store.get_watermark(eff_session)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "status": "below_hot_tail_floor",
                        "flushed_count": 0,
                        "skipped_count": 0,
                        "kept_tail_count": len(raw_list),
                        "deferred_compile": bool(payload.defer_compile),
                        "watermark": wm,
                    }
                to_consider = raw_list[:-keep_n]
            else:
                to_consider = raw_list

            candidates: list[NormalizedFlushTurn] = []
            for m in to_consider:
                role = str(m.get("role") or "").strip().lower()
                if role not in {"user", "assistant", "system", "tool"}:
                    continue
                content = clean_dialogue_text(m.get("content"))
                if not content or "[COMPACTED_SPAN_WINDOW" in content:
                    continue
                ts_iso, ts_epoch = parse_timestamp_utc(
                    m.get("timestamp") or m.get("createdAt") or m.get("occurred_at")
                )
                raw_mid = m.get("message_id") or m.get("id") or ""
                msg_id = str(raw_mid).strip() if raw_mid is not None else ""
                raw_seq = m.get("seq")
                seq_val = (
                    int(raw_seq)
                    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
                    else None
                )
                speaker = str(
                    m.get("speaker") or ("User" if role == "user" else "Assistant")
                ).strip()
                candidates.append(
                    NormalizedFlushTurn(
                        role=role,
                        speaker=speaker,
                        content=content,
                        content_sha256=content_fingerprint(role, content),
                        timestamp_iso=ts_iso,
                        timestamp_epoch=ts_epoch,
                        message_id=msg_id,
                        seq=seq_val,
                    )
                )

            if not candidates:
                wm = slot.memory_watermark_store.get_watermark(eff_session)
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": eff_session,
                    "status": "empty",
                    "flushed_count": 0,
                    "skipped_count": 0,
                    "deferred_compile": bool(payload.defer_compile),
                    "watermark": wm,
                }

            unseen, skipped_count = slot.memory_watermark_store.filter_unflushed(
                eff_session, candidates
            )
            if not unseen:
                wm = slot.memory_watermark_store.get_watermark(eff_session)
                t_from = candidates[0].timestamp_iso or (
                    str(wm["last_flushed_timestamp"]) if wm else ""
                )
                t_to = candidates[-1].timestamp_iso or (
                    str(wm["last_flushed_timestamp"]) if wm else ""
                )
                m_from = str(wm["last_msg_from"]) if wm else ""
                m_to = str(wm["last_msg_to"]) if wm else ""
                header = (
                    CompactedSpanWindow(
                        session_id=eff_session,
                        time_from=t_from,
                        time_to=t_to,
                        msg_from=m_from,
                        msg_to=m_to,
                        window_id=str(wm["last_window_id"]) if wm else "",
                        window_sha256=str(wm["last_window_sha256"]) if wm else "",
                    ).format_header()
                    if (t_from or t_to or m_from or m_to)
                    else ""
                )
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": eff_session,
                    "status": "noop_up_to_date",
                    "flushed_count": 0,
                    "skipped_count": skipped_count,
                    "deferred_compile": bool(payload.defer_compile),
                    "window_id": str(wm["last_window_id"]) if wm else "",
                    "window_sha256": str(wm["last_window_sha256"]) if wm else "",
                    "msg_range": [m_from, m_to] if (m_from or m_to) else [],
                    "time_range": [t_from, t_to] if (t_from or t_to) else [],
                    "compacted_window_header": header,
                    "watermark": wm,
                }

            base_now = datetime.now(UTC)
            mr_messages: list[dict[str, Any]] = []
            hydrated_unseen: list[NormalizedFlushTurn] = []
            for idx, turn in enumerate(unseen):
                fb_dt = base_now + timedelta(seconds=idx)
                fb_iso = fb_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                eff_iso = turn.timestamp_iso or fb_iso
                eff_ep = turn.timestamp_epoch if turn.timestamp_epoch > 0.0 else fb_dt.timestamp()
                mr_messages.append(
                    turn.to_mr_mem_message(session_id=eff_session, fallback_iso=fb_iso)
                )
                hydrated_unseen.append(
                    NormalizedFlushTurn(
                        role=turn.role,
                        speaker=turn.speaker,
                        content=turn.content,
                        content_sha256=turn.content_sha256,
                        timestamp_iso=eff_iso,
                        timestamp_epoch=eff_ep,
                        message_id=turn.message_id,
                        seq=turn.seq,
                    )
                )

            bound_user_id = (
                slot.truespan_inline_engine.user_id
                if slot.truespan_inline_engine is not None
                else (
                    slot.mr_mem_client.user_id
                    if slot.mr_mem_client is not None
                    else slot.user_scope.user_id
                )
            )
            canonical = json.dumps(
                {
                    "user_id": bound_user_id,
                    "session_id": eff_session,
                    "messages": mr_messages,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            eff_req_id = (
                payload.request_id.strip()
                if isinstance(payload.request_id, str) and payload.request_id.strip()
                else f"mr-compact-flush:{slot.agent_id}:{win_sha[:24]}"
            )

            try:
                add_res: Mapping[str, Any]
                if slot.truespan_inline_engine is not None:
                    if slot.truespan_inline_engine._client is not None:
                        add_res = slot.truespan_inline_engine._client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                            compile_profile=eff_profile,
                            window_sha256=win_sha,
                            defer_compile=bool(payload.defer_compile),
                        )
                    else:
                        assert slot.truespan_inline_engine._service is not None
                        inproc_payload: dict[str, Any] = {
                            "request_id": eff_req_id,
                            "user_id": slot.truespan_inline_engine.user_id,
                            "session_id": eff_session,
                            "messages": mr_messages,
                            "window_sha256": win_sha,
                            "defer_compile": bool(payload.defer_compile),
                        }
                        if eff_profile is not None:
                            inproc_payload["compile_profile"] = eff_profile
                        add_res = slot.truespan_inline_engine._service.add(inproc_payload)
                elif slot.mr_mem_client is not None:
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        add_res = slot.mr_mem_client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                            compile_profile=eff_profile,
                            window_sha256=win_sha,
                            defer_compile=bool(payload.defer_compile),
                        )
                    else:
                        add_res = slot.mr_mem_client.add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                        )
                else:
                    assert slot.mr_mem_binding is not None
                    combined_u = "\n".join(
                        t.content for t in hydrated_unseen if t.role == "user"
                    ) or hydrated_unseen[0].content
                    combined_a = "\n".join(
                        t.content for t in hydrated_unseen if t.role == "assistant"
                    ) or hydrated_unseen[-1].content
                    slot.mr_mem_binding.commit_turn_messages(
                        interaction_id=eff_req_id,
                        session_id=eff_session,
                        user_message=combined_u,
                        assistant_prose=combined_a,
                        occurred_at=base_now,
                    )
                    add_res = {"status": "committed", "window_id": eff_req_id}

                raw_status = str(add_res.get("status") or "")
                if raw_status and raw_status not in {"committed", "duplicate_replayed"}:
                    raise RuntimeError(f"unexpected MR-Mem add status: {raw_status!r}")
            except Exception as exc:  # noqa: BLE001 — fail-closed barrier never advances watermark
                _logger.warning(
                    "MR compact-flush barrier deferred agent=%s session=%s err=%s",
                    slot.agent_id,
                    eff_session,
                    exc,
                )
                return 503, {
                    "ok": False,
                    "deferred": True,
                    "reason": "mr_mem_flush_failed",
                    "detail": {
                        "ok": False,
                        "deferred": True,
                        "reason": "mr_mem_flush_failed",
                        "error": str(exc),
                    },
                }

            window_id = str(add_res.get("window_id") or "")
            raw_mr = add_res.get("msg_range")
            msg_from = ""
            msg_to = ""
            if isinstance(raw_mr, (list, tuple)) and len(raw_mr) == 2:
                msg_from = str(raw_mr[0] or "")
                msg_to = str(raw_mr[1] or "")
            if not msg_from or not msg_to:
                msg_from = "M1"
                msg_to = f"M{len(hydrated_unseen)}"
            time_from = hydrated_unseen[0].timestamp_iso
            time_to = hydrated_unseen[-1].timestamp_iso

            wm = slot.memory_watermark_store.record_flushed(
                session_id=eff_session,
                turns=hydrated_unseen,
                source="compact_flush",
                window_id=window_id,
                window_sha256=win_sha,
                msg_from=msg_from,
                msg_to=msg_to,
            )

            compacted_win = CompactedSpanWindow(
                session_id=eff_session,
                time_from=time_from,
                time_to=time_to,
                msg_from=msg_from,
                msg_to=msg_to,
                window_id=window_id,
                window_sha256=win_sha,
            )
            if slot.truespan_inline_engine is not None:
                seen_set = slot.truespan_inline_engine._committed_turn_keys.setdefault(
                    eff_session, set()
                )
                for t in hydrated_unseen:
                    seen_set.add(t.content_sha256[:24])
                if payload.register_compacted_window:
                    slot.truespan_inline_engine.register_compacted_window(
                        eff_session, compacted_win
                    )

            return 200, {
                "ok": True,
                "agent_id": slot.agent_id,
                "session_id": eff_session,
                "request_id": eff_req_id,
                "status": "flushed",
                "mr_mem_status": str(add_res.get("status") or "committed"),
                "flushed_count": len(hydrated_unseen),
                "skipped_count": skipped_count,
                "deferred_compile": bool(add_res.get("deferred_compile", payload.defer_compile)),
                "compile_status": str(add_res.get("compile_status") or ""),
                "compiler_llm_calls": int(add_res.get("compiler_llm_calls") or 0),
                "window_id": window_id,
                "window_sha256": str(add_res.get("window_sha256") or win_sha),
                "span_ids": [str(s) for s in (add_res.get("span_ids") or ())],
                "msg_range": [msg_from, msg_to],
                "time_range": [time_from, time_to],
                "compacted_window_header": compacted_win.format_header(),
                "watermark": wm,
            }

        code, body = slot.run(_do_compact_flush)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "compact_flush_failed")
            )
        return body

    @app.get("/v1/agents/{agent_id}/memory/watermarks")
    def get_agent_memory_watermarks(
        agent_id: str,
        session_id: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Inspect persisted per-session MR-Mem flush watermarks for an agent."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)

        def _do_get() -> dict[str, Any]:
            if session_id is not None and session_id.strip():
                wm = slot.memory_watermark_store.get_watermark(session_id.strip())
                return {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": session_id.strip(),
                    "watermark": wm,
                }
            return {
                "ok": True,
                "agent_id": slot.agent_id,
                "watermarks": slot.memory_watermark_store.list_watermarks(),
            }

        return slot.run(_do_get)

    @app.post("/v1/agents/{agent_id}/memory/search")
    def search_agent_memory(
        agent_id: str,
        payload: MemorySearchPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical semantic, bitemporal, and time-window memory search exit via MR."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        eff_dm = payload.decision_mode or pool._mr_mem_decision_mode

        def _do_search() -> tuple[int, dict[str, Any]]:
            try:
                raw: Mapping[str, Any]
                if slot.truespan_inline_engine is not None:
                    if slot.truespan_inline_engine._client is not None:
                        raw = slot.truespan_inline_engine._client.truespan_search(
                            payload.query,
                            preset=payload.preset,
                            as_of=payload.as_of,
                            include_spans=payload.include_spans,
                            include_noop=payload.include_noop,
                            time_from=payload.time_from,
                            time_to=payload.time_to,
                            filter_session_id=payload.filter_session_id,
                            overview_mode=payload.overview_mode,
                            include_standing=payload.include_standing,
                            decision_mode=eff_dm,
                        )
                    else:
                        assert slot.truespan_inline_engine._service is not None
                        spayload: dict[str, Any] = {
                            "user_id": slot.truespan_inline_engine.user_id,
                            "query": payload.query.strip(),
                            "preset": payload.preset,
                            "decision_mode": eff_dm,
                        }
                        if not payload.include_spans:
                            spayload["include_spans"] = False
                        if payload.include_noop:
                            spayload["include_noop"] = True
                        if not payload.include_standing:
                            spayload["include_standing"] = False
                        if payload.time_from:
                            spayload["time_from"] = payload.time_from.strip()
                        if payload.time_to:
                            spayload["time_to"] = payload.time_to.strip()
                        if payload.filter_session_id:
                            spayload["filter_session_id"] = payload.filter_session_id.strip()
                        if payload.overview_mode:
                            spayload["overview_mode"] = payload.overview_mode
                        if payload.as_of:
                            spayload["as_of"] = payload.as_of.strip()
                        raw = slot.truespan_inline_engine._service.search(spayload)
                elif slot.mr_mem_client is not None:
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        raw = slot.mr_mem_client.truespan_search(
                            payload.query,
                            preset=payload.preset,
                            as_of=payload.as_of,
                            include_spans=payload.include_spans,
                            include_noop=payload.include_noop,
                            time_from=payload.time_from,
                            time_to=payload.time_to,
                            filter_session_id=payload.filter_session_id,
                            overview_mode=payload.overview_mode,
                            include_standing=payload.include_standing,
                            decision_mode=eff_dm,
                        )
                    else:
                        raw = slot.mr_mem_client.search(
                            payload.query,
                            top_k=payload.top_k,
                            as_of=payload.as_of,
                        )
                else:
                    return 503, {"detail": "mr_mem_disabled"}

                if raw.get("retrieval_mode") == "time_window" and isinstance(
                    raw.get("spans"), list
                ):
                    tombstones = [
                        {
                            "id": f"forget:{ft.get('global_id', '')}",
                            "kind": "forget_tombstone",
                            "content": str(ft.get("text") or "").strip(),
                            "text": str(ft.get("text") or "").strip(),
                            "occurred_at": ft.get("timestamp"),
                        }
                        for ft in (raw.get("forget_tombstones") or ())
                        if isinstance(ft, Mapping) and str(ft.get("text") or "").strip()
                    ]
                    if raw.get("abstained") is True:
                        items: list[dict[str, Any]] = tombstones
                    else:
                        span_items = [
                            {
                                "id": f"span:{sp.get('span_id', '')}",
                                "kind": "span",
                                "speaker": sp.get("speaker") or sp.get("role") or "",
                                "content": str(sp.get("full_text") or "").strip(),
                                "text": str(sp.get("full_text") or "").strip(),
                                "occurred_at": sp.get("timestamp"),
                                **(
                                    {"is_noop": sp["is_noop"]}
                                    if isinstance(sp.get("is_noop"), bool)
                                    else {}
                                ),
                            }
                            for sp in raw["spans"][: max(payload.top_k, 80)]
                            if isinstance(sp, Mapping) and str(sp.get("full_text") or "").strip()
                        ]
                        items = [*tombstones, *span_items]
                elif any(
                    k in raw
                    for k in ("summaries", "standing_blocks", "forget_tombstones", "abstained")
                ):
                    items = _select_truespan_rows(
                        raw,
                        query=payload.query,
                        top_k=payload.top_k,
                    )
                else:
                    raw_data = raw.get("data")
                    items = (
                        [dict(r) for r in raw_data[: payload.top_k] if isinstance(r, Mapping)]
                        if isinstance(raw_data, list)
                        else []
                    )

                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "memory_mode": pool.memory_mode,
                    "engine_mode": str(raw.get("engine_mode") or pool._mr_mem_api_mode),
                    "retrieval_mode": str(raw.get("retrieval_mode") or "standard"),
                    "abstained": bool(raw.get("abstained", False)),
                    "items": items,
                    "standing_blocks": list(raw.get("standing_blocks") or ()),
                    "forget_tombstones": list(raw.get("forget_tombstones") or ()),
                    "macro_overview": raw.get("macro_overview"),
                    "summaries": list(raw.get("summaries") or ()),
                    "spans": list(raw.get("spans") or ()),
                    "conflict_pairs": list(raw.get("conflict_pairs") or ()),
                }
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_search)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "memory_search_failed")
            )
        return body

    @app.post("/v1/agents/{agent_id}/memory/session-search")
    def session_search_agent_memory(
        agent_id: str,
        payload: MemorySessionSearchPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical verbatim raw-span session search exit forwarding to MR-Mem."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)

        def _do_session_search() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    res = slot.truespan_inline_engine.session_search(
                        query=payload.query,
                        match_mode=payload.match_mode,
                        session_id=payload.session_id,
                        time_from=payload.time_from,
                        time_to=payload.time_to,
                        msg_from=payload.msg_from,
                        msg_to=payload.msg_to,
                        recent_turns=payload.recent_turns,
                        context_turns=payload.context_turns,
                        roles=payload.roles,
                        as_of=payload.as_of,
                        limit=payload.limit,
                        max_chars=payload.max_chars,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.truespan_session_search(
                        query=payload.query,
                        match_mode=payload.match_mode,
                        session_id=payload.session_id,
                        time_from=payload.time_from,
                        time_to=payload.time_to,
                        msg_from=payload.msg_from,
                        msg_to=payload.msg_to,
                        recent_turns=payload.recent_turns,
                        context_turns=payload.context_turns,
                        roles=payload.roles,
                        as_of=payload.as_of,
                        limit=payload.limit,
                        max_chars=payload.max_chars,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_session_search)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "session_search_failed")
            )
        return body

    @app.post("/v1/agents/{agent_id}/memory/sleep")
    def sleep_agent_memory(
        agent_id: str,
        payload: MemorySleepPayload | None = None,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical TrueSpan sleep consolidation & inspiration discovery exit via MR."""
        _check_auth(authorization, required_capability="proactive", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        req = payload or MemorySleepPayload()

        def _do_sleep() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    res = slot.truespan_inline_engine.sleep(
                        as_of=req.as_of,
                        auto_wire_high_conf_after=req.auto_wire_high_conf_after,
                        discover_inspirations=req.discover_inspirations,
                        inspiration_mode=req.inspiration_mode,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.truespan_sleep(
                        as_of=req.as_of,
                        auto_wire_high_conf_after=req.auto_wire_high_conf_after,
                        discover_inspirations=req.discover_inspirations,
                        inspiration_mode=req.inspiration_mode,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_sleep)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "memory_sleep_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/sync")
    def sync_agent_memory(
        agent_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="memory.admin", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        result = slot.run(
            lambda: _flush_memory_sync_outbox(slot, limit=100, ignore_schedule=True)
        )
        return {"ok": True, "agent_id": slot.agent_id, **result}

    @app.get("/v1/agents/{agent_id}/status")
    def get_agent_status(
        agent_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        return slot.run(
            lambda: {
                "ok": True,
                "agent_id": slot.agent_id,
                "persona_id": slot.persona_id,
                "active_turn": slot.active_handle is not None,
                "pending_memory_sync_count": slot.memory_sync_outbox.pending_count(),
                "memory_sync": slot.memory_sync_outbox.counts(),
                "truespan_inline_active": slot.truespan_inline_engine is not None,
                "truespan_inspiration_active": slot.truespan_inspiration_worker is not None,
                "memory_watermarks_count": slot.memory_watermark_store.session_count(),
            }
        )

    @app.post("/v1/agents/{agent_id}/reflection")
    def record_private_reflection(
        agent_id: str,
        payload: ReflectionPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="proactive", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        effective_at = (
            _require_aware_utc(payload.occurred_at, "occurred_at")
            if payload.occurred_at is not None
            else datetime.now(UTC)
        )
        clean_text = payload.text.strip()
        if not clean_text:
            raise HTTPException(status_code=400, detail="reflection text must be non-empty")

        def _do_reflect() -> dict[str, Any]:
            if slot.mr_mem_client is None:
                return {"ok": True, "agent_id": slot.agent_id, "status": "memory_disabled"}
            req_id = f"reflect-{slot.agent_id}-{uuid.uuid4().hex[:12]}"
            ts_ms = int(effective_at.timestamp() * 1000)
            slot.memory_sync_outbox.enqueue(
                request_id=req_id,
                agent_id=slot.agent_id,
                interaction_id=req_id,
                session_id=f"reflection:{slot.agent_id}",
                user_message=f"[离线心情独白 · {payload.mood_tag}]",
                assistant_prose=clean_text,
                occurred_at=effective_at,
                timestamp_ms=ts_ms,
                last_error="reflection_queued",
            )
            _flush_memory_sync_outbox(slot, limit=1)
            return {
                "ok": True,
                "agent_id": slot.agent_id,
                "status": "queued",
                "request_id": req_id,
            }

        return slot.run(_do_reflect)

    @app.post("/v1/agents/{agent_id}/intimate-pulse")
    def record_intimate_pulse(
        agent_id: str,
        payload: IntimatePulsePayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Record a sanitized emotional-density pulse from the isolated intimate route.

        Drives canonical fast-affect dynamics and records a sanitized interaction in
        FactBackend (visible in OW metrics/moments), while strictly bypassing
        history_context, proactive_ledger, and MR-Mem persistence (O13 isolation).
        """
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        effective_at = (
            _require_aware_utc(payload.occurred_at, "occurred_at")
            if payload.occurred_at is not None
            else datetime.now(UTC)
        )
        tone_label = _INTIMATE_TONE_LABELS.get(payload.tone, "温存余韵")
        effective_intensity: Literal["low", "medium", "high"] = (
            "low" if payload.tone == "abrupt_stop" else payload.intensity
        )
        marker = (
            f"[私密陪伴 · 情感浓度:{effective_intensity} · "
            f"{tone_label} · {payload.turns}轮]"
        )
        fallback_prose = f"刚才结束了一段私密陪伴（{tone_label}），心里还留着余温。"
        clean_note = _INTIMATE_TAG_RE.sub("", payload.afterglow_note or "")
        clean_note = " ".join(clean_note.split()).strip()[:180]
        prose = clean_note or fallback_prose
        ir_json = json.dumps(
            {
                "schema_version": "semantic_ir_v1",
                "units": [
                    {
                        "quote": marker,
                        "kind": "interpersonal",
                        "status": "settled",
                        "durable": False,
                        "summary": marker,
                        "relational_signal": {
                            "polarity": "warm",
                            "intensity": effective_intensity,
                            "facet": "closeness",
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )

        def _do_pulse() -> dict[str, Any]:
            slot.expire_stale_handle_locked()
            if slot.active_handle is not None:
                return {
                    "ok": False,
                    "agent_id": slot.agent_id,
                    "reason": "agent_turn_in_progress",
                    "applied": False,
                    "affect_deltas": {},
                    "memory_sync_status": "isolated_skipped",
                }
            slot.clock.set(effective_at)
            handle: MrTurnHandle | None = None
            committed = False
            try:
                handle = slot.adapter.begin_turn(
                    message=marker,
                    channel="intimate_specialist",
                    session_id=f"intimate:{slot.agent_id}",
                    message_id=f"intimate-{uuid.uuid4().hex[:12]}",
                    occurred_at=effective_at,
                )
                if handle is None:
                    return {
                        "ok": False,
                        "agent_id": slot.agent_id,
                        "reason": "begin_pulse_failed",
                        "applied": False,
                        "affect_deltas": {},
                        "memory_sync_status": "isolated_skipped",
                    }
                ir_result = slot.adapter.apply_body_semantic_ir(
                    handle,
                    f"{prose}\n<mr_ir>{ir_json}</mr_ir>",
                    occurred_at=effective_at,
                )
                guard_ok = slot.adapter.guard_turn_prose(handle, ir_result.prose)
                if not guard_ok and ir_result.prose != fallback_prose:
                    slot.adapter.guard_turn_prose(handle, fallback_prose)
                committed = slot.adapter.commit_turn(handle)
                if not committed:
                    slot.adapter.abort_turn(handle, reason="intimate_pulse_commit_failed")
                return {
                    "ok": committed,
                    "agent_id": slot.agent_id,
                    "interaction_id": handle.interaction_id,
                    "intensity": effective_intensity,
                    "tone": payload.tone,
                    "applied": ir_result.applied,
                    "affect_deltas": dict(ir_result.affect_deltas),
                    "memory_sync_status": "isolated_skipped",
                }
            finally:
                if handle is not None and not committed:
                    try:
                        slot.adapter.abort_turn(handle, reason="intimate_pulse_error")
                    except Exception:  # noqa: BLE001
                        pass
                slot.clock.set(None)

        return slot.run(_do_pulse)

    @app.get("/v1/agents/{agent_id}/interaction-quantification")
    def get_interaction_quantification(
        agent_id: str,
        window_days: int = Query(default=7, ge=1, le=90),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        tz_name = os.environ.get("MR_USER_TZ", "Asia/Shanghai")

        def _compute() -> dict[str, Any]:
            baseline = load_interaction_baseline(slot.storage_dir)
            return build_interaction_quantification_payload(
                slot.fact_backend,
                scope_id=slot.agent_id,
                now=datetime.now(UTC),
                window_days=window_days,
                historical_baseline=baseline,
                timezone_name=tz_name,
            )

        return slot.run(_compute)

    @app.get("/ow")
    def ow_index(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _check_auth(authorization)
        active = set(pool.agent_ids())
        return {
            "read_only": True,
            "agents": [
                {
                    "agent_id": aid,
                    "active": aid in active,
                    "panel_url": f"/ow/{aid}/",
                    "overview_url": f"/ow/{aid}/api/overview",
                    "states_url": f"/ow/{aid}/api/states",
                    "turns_url": f"/ow/{aid}/api/turns",
                }
                for aid in pool.available_agent_ids()
            ],
        }

    @app.get("/ow/{agent_id}")
    async def ow_agent_root(
        agent_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        return await _forward_to_ow_app(slot.ow_app, request, "", slot.agent_id)

    @app.get("/ow/{agent_id}/{subpath:path}")
    async def ow_agent_subpath(
        agent_id: str,
        subpath: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        if subpath == "api/interaction-quantification":
            tz_name = os.environ.get("MR_USER_TZ", "Asia/Shanghai")

            def _compute_ow_quant() -> dict[str, Any]:
                baseline = load_interaction_baseline(slot.storage_dir)
                return build_interaction_quantification_payload(
                    slot.fact_backend,
                    scope_id=slot.agent_id,
                    now=datetime.now(UTC),
                    window_days=7,
                    historical_baseline=baseline,
                    timezone_name=tz_name,
                )

            return JSONResponse(slot.run(_compute_ow_quant))
        return await _forward_to_ow_app(slot.ow_app, request, subpath, slot.agent_id)

    return app


create_multi_agent_app = create_app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Mind-Runtime Multi-Agent HTTP Server")
    parser.add_argument("--host", default=os.environ.get("MR_HTTP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MR_HTTP_PORT", "8881")))
    parser.add_argument(
        "--storage-root",
        default=os.environ.get("MR_STORAGE_ROOT", "/data/mind-runtime"),
    )
    parser.add_argument(
        "--default-user-id",
        default=os.environ.get("MR_USER_ID", "user"),
    )
    parser.add_argument(
        "--mr-mem-url",
        default=os.environ.get("MR_MEM_URL", ""),
    )
    parser.add_argument(
        "--mr-mem-token-env",
        default=os.environ.get("MR_MEM_TOKEN_ENV", "MRMEM_AML_TOKEN"),
    )
    parser.add_argument(
        "--mr-mem-admin-token-env",
        default=os.environ.get("MR_MEM_ADMIN_TOKEN_ENV", ""),
    )
    parser.add_argument(
        "--turn-ttl-s",
        type=float,
        default=float(os.environ.get("MR_TURN_TTL_S", "120")),
    )
    parser.add_argument(
        "--max-agents",
        type=int,
        default=int(os.environ.get("MR_MAX_AGENTS", "16")),
    )
    parser.add_argument(
        "--personas-dir",
        default=os.environ.get("MR_PERSONAS_DIR", ""),
    )
    parser.add_argument(
        "--scoped-tokens-file",
        default="",
    )
    args = parser.parse_args(argv)

    allowed_raw = os.environ.get("MR_ALLOWED_AGENTS", "").strip()
    allowed_agents = (
        frozenset(a.strip() for a in allowed_raw.split(",") if a.strip())
        if allowed_raw
        else None
    )
    mem_agents_raw = os.environ.get("MR_MEM_AGENTS", "").strip()
    mr_mem_agents = (
        frozenset(a.strip() for a in mem_agents_raw.split(",") if a.strip())
        if mem_agents_raw
        else None
    )
    mr_mem_api_mode = os.environ.get("MR_MEM_API_MODE", "legacy").strip() or "legacy"
    mr_mem_compile_profile = os.environ.get("MR_MEM_COMPILE_PROFILE", "").strip() or None
    mr_mem_decision_mode = (
        os.environ.get("MR_MEM_TRUESPAN_DECISION_MODE", "off").strip().lower() or "off"
    )
    mr_mem_timeout_s = float(os.environ.get("MR_MEM_TIMEOUT_S", "30"))
    mr_mem_async_write = os.environ.get("MR_MEM_ASYNC_WRITE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    raw_insp_env = os.environ.get("MR_TRUESPAN_INSPIRATION_ENABLED", "").strip().lower()
    if raw_insp_env in {"1", "true", "yes", "on"}:
        truespan_inspiration_enabled = True
    elif raw_insp_env in {"0", "false", "no", "off"}:
        truespan_inspiration_enabled = False
    else:
        truespan_inspiration_enabled = bool(
            mr_mem_api_mode == "truespan_v41" and (args.mr_mem_url or "").strip()
        )
    truespan_tick_refresh_mode = (
        os.environ.get("MR_TRUESPAN_INSPIRATION_TICK_REFRESH_MODE", "queue_only").strip().lower()
        or "queue_only"
    )
    truespan_daydream_cooldown_minutes = int(
        os.environ.get("MR_TRUESPAN_INSPIRATION_DAYDREAM_COOLDOWN_MINUTES", "60")
    )
    truespan_lease_ttl_minutes = int(
        os.environ.get("MR_TRUESPAN_INSPIRATION_LEASE_TTL_MINUTES", "30")
    )
    injection_config = HostInjectionConfig.from_env(default_profile="lean")
    history_same_session_window_minutes = int(
        os.environ.get("MR_HISTORY_SAME_SESSION_WINDOW_MINUTES", "60")
    )
    history_recent_window_minutes = int(
        os.environ.get("MR_HISTORY_RECENT_WINDOW_MINUTES", "10")
    )

    pool = MultiAgentRuntimePool(
        storage_root=args.storage_root,
        default_user_id=args.default_user_id,
        personas_dir=args.personas_dir or None,
        mr_mem_url=args.mr_mem_url or None,
        mr_mem_token_env=args.mr_mem_token_env or None,
        mr_mem_admin_token_env=args.mr_mem_admin_token_env or None,
        mr_mem_api_mode=mr_mem_api_mode,
        mr_mem_compile_profile=mr_mem_compile_profile,
        mr_mem_decision_mode=mr_mem_decision_mode,
        mr_mem_agents=mr_mem_agents,
        mr_mem_timeout_s=mr_mem_timeout_s,
        mr_mem_async_write=mr_mem_async_write,
        turn_ttl_s=args.turn_ttl_s,
        max_agents=args.max_agents,
        allowed_agents=allowed_agents,
        truespan_inspiration_enabled=truespan_inspiration_enabled,
        truespan_inspiration_tick_refresh_mode=truespan_tick_refresh_mode,
        truespan_inspiration_daydream_cooldown_minutes=truespan_daydream_cooldown_minutes,
        truespan_inspiration_lease_ttl_minutes=truespan_lease_ttl_minutes,
        injection_config=injection_config,
        history_same_session_window_minutes=history_same_session_window_minutes,
        history_recent_window_minutes=history_recent_window_minutes,
    )
    token = os.environ.get("MR_HTTP_TOKEN") or None
    admin_token = os.environ.get("MR_HTTP_ADMIN_TOKEN") or None
    require_admin = os.environ.get("MR_HTTP_REQUIRE_ADMIN_TOKEN", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    scoped_tokens: dict[str, Any] | None = None
    if args.scoped_tokens_file:
        scoped_tokens = json.loads(
            Path(args.scoped_tokens_file).read_text(encoding="utf-8")
        )
    elif os.environ.get("MR_HTTP_SCOPED_TOKENS_JSON", "").strip():
        scoped_tokens = json.loads(os.environ["MR_HTTP_SCOPED_TOKENS_JSON"])
    app = create_app(
        pool,
        bearer_token=token,
        admin_bearer_token=admin_token,
        scoped_tokens=scoped_tokens,
        require_separate_admin=require_admin,
    )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
