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
import ipaddress
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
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
    IntentStatus,
    PreviousExpression,
    Scope,
    ScopeDomain,
    WakeSignal,
)
from mind_runtime.contracts.emotional_transition import EmotionalTransitionResult
from mind_runtime.contracts.intent import ReconsiderationPolicy
from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.context import (
    DecisionContextConfig,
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
from mind_runtime.host.default_profiles import (  # noqa: F401
    _default_action_policy_config,
    _default_affect_rules,
    _default_decision_context_config,
    _default_expression_guard,
    _default_intent_rules,
    _default_state_definitions,
    _load_personas_from_dir,
    _proactive_active_window,
    _proactive_stale_allowed_ttl,
    assistant_default_profile,
    validate_agent_id,
    xiyue_v0_profile,
)
from mind_runtime.host.interaction_quantification import (
    build_interaction_quantification_payload,
    load_interaction_baseline,
)
from mind_runtime.host.memory_routes import (  # noqa: F401
    ExplicitMemoryItemPayload,
    MemoryCompactFlushPayload,
    MemoryPurgePayload,
    MemorySearchPayload,
    MemorySessionSearchPayload,
    MemorySleepPayload,
    MemoryWritePayload,
    _require_aware_utc,
    register_agent_memory_routes,
)
from mind_runtime.host.memory_sync_outbox import MemorySyncOutbox
from mind_runtime.host.memory_watermark import (
    MemoryWatermarkStore,
)
from mind_runtime.host.proactive_ledger import ProactiveDeliveryLedger
from mind_runtime.host.proactive_routes import (  # noqa: F401
    ProactiveAbortPayload,
    ProactiveBeginPayload,
    ProactiveCommitPayload,
    ProactiveGuardPayload,
    WakeSignalPayload,
    _settle_recovered_intent,
    register_proactive_routes,
)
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
)
from mind_runtime.integrations.mr_mem_core_history import MrMemCoreHistory
from mind_runtime.integrations.mr_mem_host_seam import (
    MrMemInProcessBinding,
    is_mr_mem_available,
)
from mind_runtime.integrations.truespan_inline_adapter import (
    TrueSpanInlineMemoryEngine,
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
from mind_runtime.intents.policy import ActionPolicyConfig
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
_SAFE_INTERACTION_PART_PATTERN = r"^[A-Za-z0-9_.:@-]+$"
_SAFE_OPTIONAL_INTERACTION_PART_PATTERN = r"^[A-Za-z0-9_.:@-]*$"
_CSP_NONCE_RE = re.compile(r"'nonce-([A-Za-z0-9_-]+)'")
_T = TypeVar("_T")


def _is_loopback_host(host: str) -> bool:
    """Return True iff *host* is a loopback bind address (localhost, 127.0.0.0/8, ::1)."""
    normalized = (host or "").strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _validate_host_bind_auth(host: str, *, has_auth_token: bool) -> None:
    """Fail closed when binding a non-loopback host without configured authentication."""
    if not _is_loopback_host(host) and not has_auth_token:
        raise ValueError(
            f"Refusing to bind Mind-Runtime HTTP server on non-loopback host {host!r} "
            "without authentication; configure MR_HTTP_TOKEN, MR_HTTP_ADMIN_TOKEN, "
            "or scoped tokens."
        )
_STATIC_INSTRUCTION_SHA256 = hashlib.sha256(BODY_IR_INSTRUCTION.encode("utf-8")).hexdigest()[:16]
MemoryMode = Literal["in_process", "http", "disabled"]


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
        active_window: timedelta = timedelta(minutes=15),
    ) -> None:
        self._base_reader = base_reader
        self._ledger = ledger
        self._fact_backend = fact_backend
        self._is_active_turn = is_active_turn
        self._clock = clock
        self._timezone_name = timezone_name
        self._active_window = active_window

    def facts(self, scope: Scope) -> tuple[tuple[str, str], ...]:
        merged: dict[str, str] = dict(self._base_reader.facts(scope))
        for key, value in self._ledger.policy_facts(
            fact_backend=self._fact_backend,
            active_turn=self._is_active_turn(),
            now=self._clock.now(),
            timezone_name=self._timezone_name,
            active_window=self._active_window,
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
        self._prefetched_search: Mapping[str, Any] | None = None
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

    def set_prefetched_search(self, raw: Mapping[str, Any] | None) -> None:
        self._prefetched_search = raw if isinstance(raw, Mapping) and raw else None

    def consume_prefetched_search(self) -> Mapping[str, Any] | None:
        raw = self._prefetched_search
        self._prefetched_search = None
        return raw

    def clear_active(self) -> None:
        self._active_session_id = None
        self._active_recent_texts = ()
        self._prefetched_search = None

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
    proactive_kinds: frozenset[str] = frozenset()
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
    """Fail-soft mood-congruent memory snippet lookup via configured MR-Mem client or TrueSpan."""
    if not recall_bias or (slot.mr_mem_client is None and slot.truespan_inline_engine is None):
        return []
    query = _MOOD_RECALL_QUERIES.get(recall_bias)
    if not query:
        return []
    try:
        if slot.mr_mem_client is not None:
            raw: Mapping[str, Any] = slot.mr_mem_client.search(query, top_k=max(limit * 2, 4))
        else:
            assert slot.truespan_inline_engine is not None
            raw = slot.truespan_inline_engine.search_raw(query)
    except Exception as exc:  # noqa: BLE001 — fail-soft recall bias
        _logger.debug("mood recall skipped agent=%s bias=%s: %s", slot.agent_id, recall_bias, exc)
        return []
    if raw.get("abstained") is True:
        return []
    rows = (
        raw.get("data")
        or raw.get("summaries")
        or raw.get("results")
        or raw.get("memories")
        or raw.get("items")
        or []
    )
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


def _visible_ow_agents(
    pool: MultiAgentRuntimePool,
    authorized_agents: frozenset[str],
    current_agent_id: str,
) -> tuple[str, ...]:
    ids = [
        aid
        for aid in pool.available_agent_ids()
        if "*" in authorized_agents or aid in authorized_agents
    ]
    if current_agent_id not in ids:
        ids.append(current_agent_id)
    return tuple(sorted(set(ids)))


def _build_ow_pool_selector_shim(
    *,
    prefix: str,
    agent_id: str | None,
    available_agents: Sequence[str],
) -> str:
    if not agent_id or not available_agents:
        return ""
    agents_json = json.dumps(list(available_agents)).replace("<", "\\u003c")
    cur_json = json.dumps(agent_id).replace("<", "\\u003c")
    return (
        f"var curAgent={cur_json},poolAgents={agents_json};"
        "var agentLabels={xiyue:'\\u6eaa\\u6708 (xiyue)',kayla:'Kayla (kayla)'};"
        "var dropParams=['runtime','interaction_id','turn_id','before','dimension',"
        "'selected_moment','selectedMoment','moment_id','causal','causal_id',"
        "'causal_selection','causalSelection'];"
        "function switchAgentUrl(target){"
        "var u=new URL(window.location.href);"
        "var sub=u.pathname.startsWith(p+'/')?u.pathname.slice(p.length):'/';"
        "if(!sub){sub='/';}"
        "for(var i=0;i<dropParams.length;i++){u.searchParams.delete(dropParams[i]);}"
        "return '/ow/'+encodeURIComponent(target)+sub+u.search+u.hash;}"
        "function mountPoolSel(el){"
        "var c=el||document.getElementById('runtime-selector');"
        "if(!c){return null;}"
        "if(c.dataset&&c.dataset.owPoolMounted===curAgent){return c.querySelector('select');}"
        "c.textContent='';c.removeAttribute('aria-disabled');"
        "c.classList.remove('runtime-selector-unavailable');"
        "if(c.dataset){c.dataset.owPoolMounted=curAgent;}"
        "var lb=document.createElement('label');"
        "lb.className='runtime-selector-label';"
        "lb.textContent='\\u667a\\u80fd\\u4f53';"
        "var sel=document.createElement('select');"
        "sel.className='runtime-selector-input';"
        "sel.setAttribute('aria-label','\\u5207\\u6362\\u89c2\\u5bdf\\u5bf9\\u8c61');"
        "for(var i=0;i<poolAgents.length;i++){"
        "var aid=poolAgents[i];var opt=document.createElement('option');"
        "opt.value=aid;opt.textContent=agentLabels[aid]||aid;"
        "opt.selected=(aid===curAgent);sel.appendChild(opt);}"
        "sel.disabled=(poolAgents.length<=1);"
        "sel.addEventListener('change',function(){"
        "if(sel.value&&sel.value!==curAgent){"
        "window.location.assign(switchAgentUrl(sel.value));}});"
        "lb.appendChild(sel);c.appendChild(lb);return sel;}"
        "var _owSel;"
        "try{Object.defineProperty(window,'OWRuntimeSelector',{"
        "configurable:true,enumerable:true,"
        "get:function(){return _owSel;},"
        "set:function(v){if(v&&typeof v==='object'){"
        "v.bootstrap=function(_s,opts){"
        "mountPoolSel(opts&&opts.container);"
        "return Promise.resolve({status:'READY',fetched:false,agentIds:poolAgents.slice()});};}"
        "_owSel=v;}});}catch(e){}"
        "document.addEventListener('DOMContentLoaded',function(){mountPoolSel();});"
    )


def _rewrite_ow_html(
    html: str,
    prefix: str,
    *,
    nonce: str | None = None,
    agent_id: str | None = None,
    available_agents: Sequence[str] = (),
) -> str:
    """Adapt root-relative OW static/navigation/API links for mounted ``/ow/{agent_id}``."""
    script_open = f'<script nonce="{nonce}">' if nonce else "<script>"
    pool_shim = _build_ow_pool_selector_shim(
        prefix=prefix,
        agent_id=agent_id,
        available_agents=available_agents,
    )
    nav_shim = (
        f"{script_open}"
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
        f"{pool_shim}"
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
    *,
    available_agents: Sequence[str] = (),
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
    csp_header = ""
    for raw_key, raw_value in raw_headers:
        key_lower = raw_key.decode("latin-1").lower()
        if key_lower == "content-type":
            content_type = raw_value.decode("latin-1").lower()
        elif key_lower == "content-security-policy":
            csp_header = raw_value.decode("latin-1")
    if content_type.startswith("text/html"):
        nonce_match = _CSP_NONCE_RE.search(csp_header)
        nonce = nonce_match.group(1) if nonce_match else None
        body = _rewrite_ow_html(
            body.decode("utf-8"),
            prefix,
            nonce=nonce,
            agent_id=agent_id,
            available_agents=available_agents,
        ).encode("utf-8")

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
        self.proactive_kinds = bundle.proactive_kinds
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
                        prefetched_search_provider=history_context.consume_prefetched_search,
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
                        prefetched_search_provider=history_context.consume_prefetched_search,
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
                active_window=_proactive_active_window(),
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
                proactive_kinds=frozenset(proactive_kinds),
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
    channel: str = Field(
        default="default",
        min_length=1,
        max_length=64,
        pattern=_SAFE_INTERACTION_PART_PATTERN,
    )
    session_id: str = Field(
        default="default",
        max_length=256,
        pattern=_SAFE_OPTIONAL_INTERACTION_PART_PATTERN,
    )
    message_id: str = Field(
        default="",
        max_length=512,
        pattern=_SAFE_OPTIONAL_INTERACTION_PART_PATTERN,
    )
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


_ONLINE_PRE_TURN_AS_OF_GRACE_SECONDS = 300.0


def _pre_turn_as_of(
    payload_occurred_at: datetime | None,
    effective_occurred_at: datetime,
    *,
    now_utc: datetime | None = None,
) -> datetime | None:
    """Pass ``as_of`` only for explicitly backdated historical turns (>5m behind now).

    Live online turns omit ``as_of`` so MR-Mem / TrueSpan reuses its O(1)
    generation-cached ``ProjectTreeForest`` instead of running a full historical
    time-travel rebuild on every message.
    """
    if payload_occurred_at is None:
        return None
    ref_now = now_utc if now_utc is not None else datetime.now(UTC)
    if (ref_now - effective_occurred_at).total_seconds() > _ONLINE_PRE_TURN_AS_OF_GRACE_SECONDS:
        return effective_occurred_at
    return None


def _handle_begin_turn(
    pool: MultiAgentRuntimePool,
    payload: BeginTurnPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    effective_occurred_at = (
        _require_aware_utc(payload.occurred_at, "occurred_at")
        if payload.occurred_at is not None
        else datetime.now(UTC)
    )
    effective_message_id = payload.message_id.strip() or f"srv-{uuid.uuid4().hex[:12]}"
    slot = resolve_slot(payload.agent_id)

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
        pending_insp_id: str | None = None
        proposal_instruction = ""
        proposal_static_prefix = ""
        proposal_dynamic_tail = ""
        warm_session_context = ""
        try:
            if slot.truespan_inline_engine is not None:
                pending_insp_id = slot.proactive_ledger.get_pending_proactive_inspiration(
                    agent_id=slot.agent_id,
                    now=effective_occurred_at,
                )
                try:
                    turn_ctx = slot.truespan_inline_engine.pre_turn(
                        session_id=payload.session_id,
                        user_message=payload.message,
                        as_of=_pre_turn_as_of(payload.occurred_at, effective_occurred_at),
                        include_inspiration_piggyback=bool(
                            slot.truespan_inspiration_worker is not None
                        ),
                        pending_proactive_inspiration_id=pending_insp_id,
                    )
                    slot.history_context.set_prefetched_search(turn_ctx.raw_search)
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
        if h is None:
            return "failed", None, None, "", "", "", "", (), {}
        slot.active_handle = h
        slot.active_expires_at = time.monotonic() + slot.turn_ttl_s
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


def _handle_commit_turn(
    pool: MultiAgentRuntimePool,
    slot: _AgentSlot,
    payload: CommitTurnPayload,
) -> dict[str, Any]:
    def _unapplied(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "reason": reason,
            "prose": extract_body_ir(payload.raw_body_response).prose,
            "applied": False,
            "affect_deltas": {},
            "durable_units": [],
            "memory_receipts": [],
        }

    def _do_commit() -> dict[str, Any]:
        if slot.expire_stale_handle_locked() == payload.interaction_id:
            return _unapplied("turn_expired")
        handle = slot.active_handle
        if handle is None or handle.interaction_id != payload.interaction_id:
            return _unapplied("unknown_interaction_id")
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
                request_id = f"mr-turn:{slot.agent_id}:{handle.interaction_id}"
                memory_request_id = request_id
                ts_ms = int(effective_commit_at.astimezone(UTC).timestamp() * 1000)
                if pool._mr_mem_async_write and slot.truespan_inline_engine is None:
                    slot.memory_sync_outbox.enqueue(
                        request_id=request_id,
                        agent_id=slot.agent_id,
                        interaction_id=handle.interaction_id,
                        session_id=effective_commit_session,
                        user_message=handle.user_message,
                        assistant_prose=ir_result.prose,
                        occurred_at=effective_commit_at,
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
                            session_id=effective_commit_session,
                            user_message=handle.user_message,
                            assistant_prose=ir_result.prose,
                            occurred_at=effective_commit_at,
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
                            session_id=effective_commit_session,
                            user_message=handle.user_message,
                            assistant_prose=ir_result.prose,
                            occurred_at=effective_commit_at,
                            interaction_id=handle.interaction_id,
                            window_id=win_id,
                        )
                    except Exception as exc:  # noqa: BLE001 — fail-soft host memory boundary
                        slot.memory_sync_outbox.enqueue(
                            request_id=request_id,
                            agent_id=slot.agent_id,
                            interaction_id=handle.interaction_id,
                            session_id=effective_commit_session,
                            user_message=handle.user_message,
                            assistant_prose=ir_result.prose,
                            occurred_at=effective_commit_at,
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
                and slot.truespan_inline_engine is not None
                and slot.truespan_inspiration_worker is not None
            ):
                raw_dismissed = stripped_proposal.proposal.get("dismissed_inspiration_ids")
                raw_items = (
                    raw_dismissed if isinstance(raw_dismissed, (list, tuple)) else ()
                )
                dismissed_ids = (
                    [raw_dismissed.strip()]
                    if isinstance(raw_dismissed, str) and raw_dismissed.strip()
                    else [
                        str(mid).strip()
                        for mid in raw_items
                        if isinstance(mid, str) and mid.strip()
                    ]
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


def _handle_abort_turn(slot: _AgentSlot, payload: AbortTurnPayload) -> dict[str, Any]:
    def _do_abort() -> bool:
        if slot.expire_stale_handle_locked() == payload.interaction_id:
            return False
        handle = slot.active_handle
        if handle is None or handle.interaction_id != payload.interaction_id:
            return False
        slot.active_handle = None
        slot.active_expires_at = 0.0
        return slot.adapter.abort_turn(handle, reason=payload.reason)

    return {"ok": slot.run(_do_abort)}


def _cleanup_pending_wake_for_intent(slot: _AgentSlot, intent_id: str) -> None:
    """Drop stale ticker wake context and release any reserved inspiration for `intent_id`."""
    pending_map = getattr(slot.ticker, "_pending_wake_contexts", None)
    if not isinstance(pending_map, dict):
        return
    matched = [
        wid
        for wid, ctx in pending_map.items()
        if isinstance(ctx, dict) and getattr(ctx.get("intent"), "intent_id", None) == intent_id
    ]
    for wid in matched:
        pending_map.pop(wid, None)
        if slot.truespan_inspiration_worker is not None:
            slot.truespan_inspiration_worker.release_for_wake(wid)


def _reclaim_stale_allowed_proactive_intents(
    slot: _AgentSlot,
    effective_now: datetime,
    *,
    stale_after: timedelta,
) -> None:
    """Reclaim orphaned ALLOWED proactive intents so `active_kinds` never deadlocks."""
    if not slot.proactive_kinds:
        return
    active_intent_ids = {p.wake.intent_id for p in slot.pending_proactive.values()}
    committed_intent_ids = {r["intent_id"] for r in slot.proactive_ledger.list_receipts()}
    for existing in slot.intent_lifecycle.backend.current(slot.user_scope):
        if existing.status is not IntentStatus.ALLOWED:
            continue
        if existing.kind not in slot.proactive_kinds:
            continue
        if existing.intent_id in active_intent_ids:
            continue
        prev_tx = slot.intent_lifecycle.backend.transitions(slot.user_scope, existing.intent_id)
        allowed_at = prev_tx[-1].occurred_at if prev_tx else existing.earliest_at
        if allowed_at is None or (effective_now - allowed_at) < stale_after:
            continue
        target_status = (
            IntentStatus.COMPLETED
            if existing.intent_id in committed_intent_ids
            else IntentStatus.SUPERSEDED
        )
        reason_codes = (
            ("proactive_delivery_committed",)
            if target_status is IntentStatus.COMPLETED
            else ("stale_allowed_reclaimed",)
        )
        _logger.warning(
            "Reclaiming stale ALLOWED proactive intent=%s kind=%s -> %s agent=%s",
            existing.intent_id,
            existing.kind,
            target_status.value,
            slot.agent_id,
        )
        slot.intent_lifecycle.transition(
            slot.user_scope,
            existing.intent_id,
            target_status,
            reason_codes,
            effective_now,
            f"tick-reclaim-allowed-{existing.intent_id}-v{existing.sync.version}",
        )
        _cleanup_pending_wake_for_intent(slot, existing.intent_id)


def _handle_run_tick(
    payload: TickPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    effective_now = (
        _require_aware_utc(payload.now, "now") if payload.now is not None else datetime.now(UTC)
    )
    slot = resolve_slot(payload.agent_id)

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
            _reclaim_stale_allowed_proactive_intents(
                slot, effective_now, stale_after=_proactive_stale_allowed_ttl()
            )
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
            _settle_recovered_intent(
                slot,
                wake.intent_id,
                IntentStatus.SUPERSEDED,
                reason_codes=("affect_cooling_off",),
                occurred_at=effective_now,
                idempotency_prefix="tick-cooling-off",
            )
            _cleanup_pending_wake_for_intent(slot, wake.intent_id)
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
                f"mr-proactive:{slot.agent_id}:{wake.wake_id}" if wake is not None else None
            ),
        }

    return slot.run(_do_tick)


def _handle_reflection(
    agent_id: str,
    payload: ReflectionPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    effective_at = (
        _require_aware_utc(payload.occurred_at, "occurred_at")
        if payload.occurred_at is not None
        else datetime.now(UTC)
    )
    clean_text = payload.text.strip()
    if not clean_text:
        raise HTTPException(status_code=400, detail="reflection text must be non-empty")
    slot = resolve_slot(agent_id)

    def _do_reflect() -> dict[str, Any]:
        # MR_COGNITIVE_MODES_V0 invariant: offline introspection is non-canonical candidate
        # trace and must never self-pollute canonical MR-Mem dialogue evidence.
        req_id = f"reflect-{slot.agent_id}-{uuid.uuid4().hex[:12]}"
        slot.orchestrator.trace.record(
            req_id,
            "introspective_reflection",
            outcome=f"mood={payload.mood_tag};chars={len(clean_text)}",
            at=effective_at,
        )
        return {
            "ok": True,
            "agent_id": slot.agent_id,
            "status": "recorded_non_canonical",
            "request_id": req_id,
        }

    return slot.run(_do_reflect)


def _handle_intimate_pulse(
    agent_id: str,
    payload: IntimatePulsePayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    effective_at = (
        _require_aware_utc(payload.occurred_at, "occurred_at")
        if payload.occurred_at is not None
        else datetime.now(UTC)
    )
    slot = resolve_slot(agent_id)
    tone_label = _INTIMATE_TONE_LABELS.get(payload.tone, "温存余韵")
    effective_intensity: Literal["low", "medium", "high"] = (
        "low" if payload.tone == "abrupt_stop" else payload.intensity
    )
    marker = (
        f"[私密陪伴 · 情感浓度:{effective_intensity} · {tone_label} · {payload.turns}轮]"
    )
    fallback_prose = f"刚才结束了一段私密陪伴（{tone_label}），心里还留着余温。"
    clean_note = " ".join(_INTIMATE_TAG_RE.sub("", payload.afterglow_note or "").split()).strip()[
        :180
    ]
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

    def _skipped(reason: str) -> dict[str, Any]:
        return {
            "ok": False,
            "agent_id": slot.agent_id,
            "reason": reason,
            "applied": False,
            "affect_deltas": {},
            "memory_sync_status": "isolated_skipped",
        }

    def _do_pulse() -> dict[str, Any]:
        slot.expire_stale_handle_locked()
        if slot.active_handle is not None:
            return _skipped("agent_turn_in_progress")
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
                return _skipped("begin_pulse_failed")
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
                with suppress(Exception):
                    slot.adapter.abort_turn(handle, reason="intimate_pulse_error")
            slot.clock.set(None)

    return slot.run(_do_pulse)


def _compute_slot_quantification(slot: _AgentSlot, *, window_days: int) -> dict[str, Any]:
    tz_name = os.environ.get("MR_USER_TZ", "Asia/Shanghai")

    def _compute() -> dict[str, Any]:
        return build_interaction_quantification_payload(
            slot.fact_backend,
            scope_id=slot.agent_id,
            now=datetime.now(UTC),
            window_days=window_days,
            historical_baseline=load_interaction_baseline(slot.storage_dir),
            timezone_name=tz_name,
        )

    return slot.run(_compute)


def create_app(
    pool: MultiAgentRuntimePool,
    *,
    bearer_token: str | None = None,
    admin_bearer_token: str | None = None,
    scoped_tokens: Mapping[str, Mapping[str, Any]] | None = None,
    require_separate_admin: bool = False,
    mr_mem_admin_token_env: str | None = None,
    host: str | None = None,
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

    has_auth_token = bool(norm_bearer or norm_admin or norm_scoped)
    if host is not None:
        _validate_host_bind_auth(host, has_auth_token=has_auth_token)
    auth_enabled = bool(has_auth_token or require_separate_admin)
    separate_admin_enforced = bool(norm_admin or norm_scoped or require_separate_admin)

    def _authorize_request(
        authorization: str | None,
        *,
        required_capability: str = "chat",
        agent_id: str | None = None,
    ) -> frozenset[str]:
        if not auth_enabled:
            return frozenset({"*"})
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="unauthorized")
        presented = authorization[len("Bearer ") :].strip()
        if not presented:
            raise HTTPException(status_code=401, detail="unauthorized")
        presented_bytes = presented.encode("utf-8")

        matched_agents: frozenset[str] | None = None
        matched_caps: frozenset[str] | None = None

        if norm_admin is not None and hmac.compare_digest(
            presented_bytes, norm_admin.encode("utf-8")
        ):
            matched_agents = frozenset({"*"})
            matched_caps = frozenset({"chat", "proactive", "memory.admin"})
        else:
            for tok_key, (a_set, c_set) in norm_scoped.items():
                if hmac.compare_digest(presented_bytes, tok_key.encode("utf-8")):
                    matched_agents = a_set
                    matched_caps = c_set
                    break
            if (
                matched_caps is None
                and norm_bearer is not None
                and hmac.compare_digest(presented_bytes, norm_bearer.encode("utf-8"))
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
        return matched_agents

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

    def _require_auth_dep(required_capability: str = "chat") -> Callable[..., frozenset[str]]:
        def _dep(authorization: str | None = Header(default=None)) -> frozenset[str]:
            return _authorize_request(authorization, required_capability=required_capability)

        return _dep

    def _agent_auth_dep(required_capability: str = "chat") -> Callable[..., str]:
        def _dep(
            agent_id: str,
            authorization: str | None = Header(default=None),
        ) -> str:
            _authorize_request(
                authorization, required_capability=required_capability, agent_id=agent_id
            )
            return agent_id

        return _dep

    def _agent_auth_scope_dep(
        required_capability: str = "chat",
    ) -> Callable[..., tuple[str, frozenset[str]]]:
        def _dep(
            agent_id: str,
            authorization: str | None = Header(default=None),
        ) -> tuple[str, frozenset[str]]:
            authorized = _authorize_request(
                authorization, required_capability=required_capability, agent_id=agent_id
            )
            return agent_id, authorized

        return _dep

    chat_auth = Depends(_require_auth_dep("chat"))
    chat_agent = Depends(_agent_auth_dep("chat"))
    chat_agent_scope = Depends(_agent_auth_scope_dep("chat"))
    proactive_agent = Depends(_agent_auth_dep("proactive"))

    @app.get("/health")
    def health(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        if auth_enabled:
            try:
                authorized_agents = _authorize_request(
                    authorization, required_capability="chat"
                )
            except HTTPException:
                return {"status": "ok", "memory_mode": pool.memory_mode}
        else:
            authorized_agents = frozenset({"*"})
        all_agents = list(pool.agent_ids())
        all_status = pool.agent_status()
        if "*" not in authorized_agents:
            all_agents = [aid for aid in all_agents if aid in authorized_agents]
            all_status = {
                aid: info for aid, info in all_status.items() if aid in authorized_agents
            }
        return {
            "status": "ok",
            "agents": all_agents,
            "agent_status": all_status,
            "body_semantic_ir": True,
            "memory_mode": pool.memory_mode,
            "mr_mem_api_mode": pool._mr_mem_api_mode,
            "mr_mem_decision_mode": pool._mr_mem_decision_mode,
            "truespan_inspiration_enabled": pool._truespan_inspiration_enabled,
        }

    @app.get("/v1/prompt-contract")
    def prompt_contract(_: frozenset[str] = chat_auth) -> dict[str, Any]:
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
        _authorize_request(authorization, required_capability="chat", agent_id=payload.agent_id)
        return _handle_begin_turn(pool, payload, resolve_slot=_resolve_slot)

    @app.post("/v1/turns/commit")
    def commit_turn(
        payload: CommitTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _authorize_request(authorization, required_capability="chat", agent_id=payload.agent_id)
        return _handle_commit_turn(pool, _resolve_slot(payload.agent_id), payload)

    @app.post("/v1/turns/abort")
    def abort_turn(
        payload: AbortTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _authorize_request(authorization, required_capability="chat", agent_id=payload.agent_id)
        return _handle_abort_turn(_resolve_slot(payload.agent_id), payload)

    @app.post("/v1/ticks")
    @app.post("/v1/ticks/run")
    def run_tick(
        payload: TickPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _authorize_request(
            authorization, required_capability="proactive", agent_id=payload.agent_id
        )
        return _handle_run_tick(payload, resolve_slot=_resolve_slot)

    register_proactive_routes(
        app,
        pool=pool,
        authorize_request=_authorize_request,
        resolve_slot=_resolve_slot,
        pending_turn_cls=_PendingProactiveTurn,
        affect_shift_cues_fn=_slot_affect_shift_cues,
        behavior_signals_fn=_slot_behavior_signals,
        recall_mood_memories_fn=_recall_mood_memories,
    )

    register_agent_memory_routes(
        app,
        pool=pool,
        agent_auth_dep=_agent_auth_dep,
        resolve_slot=_resolve_slot,
        flush_memory_sync_outbox=_flush_memory_sync_outbox,
    )

    @app.get("/v1/agents/{agent_id}/status")
    def get_agent_status(agent_id: str = chat_agent) -> dict[str, Any]:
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
        payload: ReflectionPayload,
        agent_id: str = proactive_agent,
    ) -> dict[str, Any]:
        return _handle_reflection(agent_id, payload, resolve_slot=_resolve_slot)

    @app.post("/v1/agents/{agent_id}/intimate-pulse")
    def record_intimate_pulse(
        payload: IntimatePulsePayload,
        agent_id: str = chat_agent,
    ) -> dict[str, Any]:
        """Record a sanitized emotional-density pulse from the isolated intimate route."""
        return _handle_intimate_pulse(agent_id, payload, resolve_slot=_resolve_slot)

    @app.get("/v1/agents/{agent_id}/interaction-quantification")
    def get_interaction_quantification(
        window_days: int = Query(default=7, ge=1, le=90),
        agent_id: str = chat_agent,
    ) -> dict[str, Any]:
        return _compute_slot_quantification(_resolve_slot(agent_id), window_days=window_days)

    @app.get("/ow")
    def ow_index(authorized_agents: frozenset[str] = chat_auth) -> dict[str, Any]:
        active = set(pool.agent_ids())
        visible_agents = [
            aid
            for aid in pool.available_agent_ids()
            if "*" in authorized_agents or aid in authorized_agents
        ]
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
                for aid in visible_agents
            ],
        }

    @app.get("/ow/{agent_id}")
    async def ow_agent_root(
        request: Request,
        auth_ctx: tuple[str, frozenset[str]] = chat_agent_scope,
    ) -> Response:
        agent_id, authorized_agents = auth_ctx
        slot = _resolve_slot(agent_id)
        visible_agents = _visible_ow_agents(pool, authorized_agents, slot.agent_id)
        return await _forward_to_ow_app(
            slot.ow_app,
            request,
            "",
            slot.agent_id,
            available_agents=visible_agents,
        )

    @app.get("/ow/{agent_id}/{subpath:path}")
    async def ow_agent_subpath(
        subpath: str,
        request: Request,
        auth_ctx: tuple[str, frozenset[str]] = chat_agent_scope,
    ) -> Response:
        agent_id, authorized_agents = auth_ctx
        slot = _resolve_slot(agent_id)
        if subpath == "api/interaction-quantification":
            return JSONResponse(_compute_slot_quantification(slot, window_days=7))
        visible_agents = _visible_ow_agents(pool, authorized_agents, slot.agent_id)
        if subpath == "api/pool-agents":
            active = set(pool.agent_ids())
            return JSONResponse(
                {
                    "current_agent_id": slot.agent_id,
                    "agents": [
                        {
                            "agent_id": aid,
                            "active": aid in active,
                            "panel_url": f"/ow/{aid}/",
                        }
                        for aid in visible_agents
                    ],
                }
            )
        return await _forward_to_ow_app(
            slot.ow_app,
            request,
            subpath,
            slot.agent_id,
            available_agents=visible_agents,
        )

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

    has_auth_token = bool(
        (token and token.strip())
        or (admin_token and admin_token.strip())
        or (
            isinstance(scoped_tokens, Mapping)
            and any(
                isinstance(k, str) and k.strip() and isinstance(v, Mapping)
                for k, v in scoped_tokens.items()
            )
        )
    )
    _validate_host_bind_auth(args.host, has_auth_token=has_auth_token)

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
    app = create_app(
        pool,
        bearer_token=token,
        admin_bearer_token=admin_token,
        scoped_tokens=scoped_tokens,
        require_separate_admin=require_admin,
        host=args.host,
    )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
