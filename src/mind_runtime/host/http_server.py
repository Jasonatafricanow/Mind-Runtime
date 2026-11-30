"""Multi-agent isolated HTTP server for Mind-Runtime (ADR-0034).

Provides a thin, language-agnostic FastAPI boundary so external Hosts
(such as Node.js `xiyue-pi` and `kayla-pi` gateways) can run full Mind-Runtime
turns without sharing SQLite files, in-memory state, persona traits, or
memory namespaces across agents.

Isolation & safety guarantees:
- Every `agent_id` gets its own dedicated storage directory
  `<storage_root>/<agent_id>/{facts.sqlite, cognition_state.sqlite}`.
- Every `agent_id` gets its own single-thread executor (SQLite thread affinity)
  and non-blocking turn concurrency guard: an overlapping `begin_turn` while a
  non-expired turn is already active returns HTTP 409 immediately instead of
  deadlocking the worker thread, and abandoned turns expire via `turn_ttl_s`
  and auto-abort cleanly.
- Missing `message_id` is assigned a unique server-generated ID so consecutive
  turns in the same session never collide on `interaction_id`.
- `xiyue` and `kayla` load distinct PersonaProfile trait dimensions by default.
"""

from __future__ import annotations

import argparse
import hmac
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from mind_runtime.contracts import (
    AffectiveDimensionProfile,
    StateDefinition,
    StateDomain,
    StateValueType,
)
from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.context import DecisionContextConfig
from mind_runtime.homeostasis.policy import (
    FixedSalienceThresholdConfig,
    SalienceThresholdPolicy,
)
from mind_runtime.host.runtime_adapter import MindRuntimeHostAdapter
from mind_runtime.host.xiyue_adapter import (
    MrTurnHandle,
    XiyueMRAdapter,
    render_bounded_context,
)
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.mr_mem_core_history import MrMemCoreHistory
from mind_runtime.semantic_ir.consumer import BodySemanticIRConsumer
from mind_runtime.semantic_ir.parser import BODY_IR_INSTRUCTION, extract_body_ir
from mind_runtime.shadow.runtime_loop import build_runtime_stack
from mind_runtime.state.definitions import StateDefinitionRegistry

_logger = logging.getLogger("mind_runtime.host.http_server")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_T = TypeVar("_T")


def xiyue_v0_profile() -> PersonaProfile:
    """Distinct baseline persona trait profile for Xiyue (separate from Kayla)."""
    return PersonaProfile(
        persona_id="xiyue_v0",
        dimensions=(
            AffectiveDimensionProfile(
                dimension="agent.affect.longing",
                initial_value=0.35,
                baseline=0.35,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.88,
                recovery_rate=0.08,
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
                recovery_rate=0.14,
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
                recovery_rate=0.11,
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
                recovery_rate=0.12,
                growth_profile=(),
                coupling_profile=(),
            ),
        ),
    )


def _default_decision_context_config(
    *, allow_mr_mem_projection: bool = False
) -> DecisionContextConfig:
    return DecisionContextConfig(
        allowed_situation_facts=(),
        affect_rules=(),
        persona_style_constraints=(),
        allowed_history_kinds=(
            ("memory.mr_mem_projection",) if allow_mr_mem_projection else ()
        ),
        max_history_items=4,
        max_prior_expression_chars=32,
        max_item_chars=160,
        max_items=16,
        max_render_chars=2048,
    )


def _default_state_definitions() -> StateDefinitionRegistry:
    reg = StateDefinitionRegistry()
    for key in (
        "agent.affect.longing",
        "agent.affect.irritation",
        "agent.affect.anxiety",
        "agent.affect.excitement",
    ):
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
    reg.register(
        StateDefinition(
            key="agent.longitudinal.relationship_security",
            domain=StateDomain.AGENT,
            value_type=StateValueType.SCALAR,
            dynamics_policy="accumulator",
            default_validity_policy=None,
            bounds=(0.0, 1.0),
        )
    )
    return reg


class _UtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def validate_agent_id(agent_id: str) -> str:
    """Validate and normalize an agent identifier (safe for filesystem paths)."""
    cleaned = agent_id.strip().lower()
    if not _AGENT_ID_RE.match(cleaned):
        raise ValueError(
            f"invalid agent_id {agent_id!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
        )
    return cleaned


class _AgentSlot:
    """Single-thread affinity wrapper for one agent's MR adapter + SQLite handles."""

    def __init__(
        self,
        agent_id: str,
        builder: Callable[[], tuple[XiyueMRAdapter, Path, str]],
        *,
        turn_ttl_s: float = 120.0,
    ) -> None:
        self.agent_id = agent_id
        self.turn_ttl_s = max(0.05, float(turn_ttl_s))
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"mr-agent-{agent_id}"
        )
        self.adapter, self.storage_dir, self.persona_id = self._executor.submit(builder).result()
        self.active_handle: MrTurnHandle | None = None
        self.active_expires_at: float = 0.0

    def run(self, fn: Callable[[], _T]) -> _T:
        return self._executor.submit(fn).result()

    def expire_stale_handle_locked(self) -> bool:
        """Auto-abort an expired in-flight turn (must be called on slot thread)."""
        if self.active_handle is None:
            return False
        if time.monotonic() < self.active_expires_at:
            return False
        stale = self.active_handle
        self.active_handle = None
        self.active_expires_at = 0.0
        _logger.warning(
            "MR HTTP auto-aborting expired turn agent=%s interaction=%s",
            self.agent_id,
            stale.interaction_id,
        )
        self.adapter.abort_turn(stale, reason="ttl_expired")
        return True

    def close(self) -> None:
        def _abort_if_active() -> None:
            if self.active_handle is not None:
                handle = self.active_handle
                self.active_handle = None
                self.active_expires_at = 0.0
                self.adapter.abort_turn(handle, reason="server_shutdown")

        try:
            self._executor.submit(_abort_if_active).result(timeout=5.0)
        except Exception:  # noqa: BLE001
            pass
        self._executor.shutdown(wait=False)


class MultiAgentRuntimePool:
    """Manages physically isolated Mind-Runtime instances keyed by `agent_id`."""

    def __init__(
        self,
        storage_root: Path | str,
        *,
        default_user_id: str = "jason",
        persona_by_agent: Mapping[str, PersonaProfile] | None = None,
        mr_mem_url: str | None = None,
        mr_mem_token_env: str | None = None,
        decision_context_config: DecisionContextConfig | None = None,
        definitions: StateDefinitionRegistry | None = None,
        slow_plasticity_window_size: int = 1,
        turn_ttl_s: float = 120.0,
        max_agents: int = 16,
        allowed_agents: frozenset[str] | None = None,
    ) -> None:
        self._storage_root = Path(storage_root).resolve()
        self._storage_root.mkdir(parents=True, exist_ok=True)
        self._default_user_id = default_user_id
        self._persona_by_agent: dict[str, PersonaProfile] = {
            validate_agent_id(k): v for k, v in (persona_by_agent or {}).items()
        }
        self._mr_mem_url = mr_mem_url.strip() if mr_mem_url else None
        self._mr_mem_token_env = mr_mem_token_env
        self._dc_config = decision_context_config
        if (
            self._mr_mem_url is not None
            and self._dc_config is not None
            and "memory.mr_mem_projection" not in self._dc_config.allowed_history_kinds
        ):
            raise ValueError(
                "DecisionContextConfig must explicitly allow 'memory.mr_mem_projection' "
                "when mr_mem_url is configured (fail-closed)"
            )
        self._definitions = definitions or _default_state_definitions()
        self._slow_window = slow_plasticity_window_size
        self._turn_ttl_s = max(0.05, float(turn_ttl_s))
        self._max_agents = max(1, int(max_agents))
        self._allowed_agents = (
            frozenset(validate_agent_id(a) for a in allowed_agents)
            if allowed_agents is not None
            else None
        )
        self._lock = threading.Lock()
        self._slots: dict[str, _AgentSlot] = {}

    def get_slot(self, agent_id: str) -> _AgentSlot:
        aid = validate_agent_id(agent_id)
        with self._lock:
            slot = self._slots.get(aid)
            if slot is None:
                if self._allowed_agents is not None and aid not in self._allowed_agents:
                    raise PermissionError(f"agent_id {aid!r} is not in allowed_agents")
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

    def agent_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._slots.keys()))

    def agent_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                aid: {
                    "persona_id": slot.persona_id,
                    "active_turn": slot.active_handle is not None,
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
        base = kayla_v0_profile()
        return PersonaProfile(persona_id=f"{agent_id}_v0", dimensions=base.dimensions)

    def _build_adapter(self, agent_id: str) -> tuple[XiyueMRAdapter, Path, str]:
        agent_dir = self._storage_root / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)
        facts_db = agent_dir / "facts.sqlite"
        state_db = agent_dir / "cognition_state.sqlite"

        persona = self._persona_for(agent_id)
        scoped_user_id = f"{self._default_user_id}:{agent_id}"

        mr_mem: MrMemClient | None = None
        history = None
        if self._mr_mem_url:
            mr_mem = MrMemClient(
                self._mr_mem_url,
                user_id=scoped_user_id,
                token_env=self._mr_mem_token_env,
            )
            history = MrMemCoreHistory(mr_mem)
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
            clock=_UtcClock(),
            facts_db=facts_db,
            state_db=state_db,
            origin_runtime_id=agent_id,
            user_id=scoped_user_id,
            persona=persona,
            definitions=self._definitions,
            decision_context_config=dc_cfg,
            homeostasis_gate=homeostasis_gate,
            historical_context=history,
            slow_plasticity_window_size=self._slow_window,
        )
        consumer = BodySemanticIRConsumer(orchestrator=orchestrator)
        port = MindRuntimeHostAdapter(orchestrator=orchestrator)
        adapter = XiyueMRAdapter(
            port,
            runtime_id=agent_id,
            user_id=scoped_user_id,
            persona_id=persona.persona_id,
            memory=mr_mem,
            semantic_ir_consumer=consumer,
            always_enabled=True,
        )
        return adapter, agent_dir, persona.persona_id


class BeginTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(..., min_length=1)
    channel: str = Field(default="default", min_length=1)
    session_id: str = Field(default="default")
    message_id: str = Field(default="")


class CommitTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    interaction_id: str = Field(..., min_length=1)
    raw_body_response: str = Field(...)


class AbortTurnPayload(BaseModel):
    agent_id: str = Field(..., min_length=1, max_length=64)
    interaction_id: str = Field(..., min_length=1)
    reason: str = Field(default="host_abort", min_length=1)


def create_app(
    pool: MultiAgentRuntimePool,
    *,
    bearer_token: str | None = None,
) -> FastAPI:
    """Build the multi-agent Mind-Runtime FastAPI app."""
    app = FastAPI(title="Mind-Runtime Multi-Agent Host API", version="1.1.0")

    def _check_auth(authorization: str | None) -> None:
        if not bearer_token:
            return
        expected = f"Bearer {bearer_token}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    def _resolve_slot(agent_id: str) -> _AgentSlot:
        try:
            return pool.get_slot(agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except OverflowError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from None

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "agents": list(pool.agent_ids()),
            "agent_status": pool.agent_status(),
            "body_semantic_ir": True,
        }

    @app.post("/v1/turns/begin")
    def begin_turn(
        payload: BeginTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization)
        slot = _resolve_slot(payload.agent_id)
        effective_message_id = payload.message_id.strip() or f"srv-{uuid.uuid4().hex[:12]}"

        def _do_begin() -> tuple[str, MrTurnHandle | None]:
            slot.expire_stale_handle_locked()
            if slot.active_handle is not None:
                return "busy", None
            h = slot.adapter.begin_turn(
                message=payload.message,
                channel=payload.channel,
                session_id=payload.session_id,
                message_id=effective_message_id,
                occurred_at=datetime.now(UTC),
            )
            if h is not None:
                slot.active_handle = h
                slot.active_expires_at = time.monotonic() + slot.turn_ttl_s
                return "ok", h
            return "failed", None

        status, handle = slot.run(_do_begin)
        if status == "busy":
            raise HTTPException(status_code=409, detail="agent_turn_in_progress")
        if handle is None:
            raise HTTPException(status_code=503, detail="begin_turn_failed")

        rendered = render_bounded_context(handle.bounded_context)
        prompt_block = (
            f"{rendered}\n\n{BODY_IR_INSTRUCTION}" if rendered else BODY_IR_INSTRUCTION
        )
        return {
            "ok": True,
            "agent_id": validate_agent_id(payload.agent_id),
            "interaction_id": handle.interaction_id,
            "turn_id": handle.turn_id,
            "prompt_block": prompt_block,
        }

    @app.post("/v1/turns/commit")
    def commit_turn(
        payload: CommitTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization)
        slot = _resolve_slot(payload.agent_id)

        def _do_commit() -> dict[str, Any]:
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
                }
            slot.active_handle = None
            slot.active_expires_at = 0.0
            # Stage Body <mr_ir> proposals INSIDE the active turn lease first,
            # then commit atomically through TurnOrchestrator.commit_turn().
            ir_result = slot.adapter.apply_body_semantic_ir(
                handle,
                payload.raw_body_response,
            )
            committed = slot.adapter.commit_turn(handle)
            return {
                "ok": committed,
                "agent_id": validate_agent_id(payload.agent_id),
                "interaction_id": handle.interaction_id,
                "prose": ir_result.prose,
                "applied": bool(committed and ir_result.applied),
                "affect_deltas": dict(ir_result.affect_deltas) if committed else {},
                "durable_units": [
                    {
                        "summary": u.summary,
                        "quote": u.quote,
                        "kind": u.kind,
                        "action": u.action,
                        "time_expr": u.time_expr,
                    }
                    for u in ir_result.durable_units
                ],
                "dropped_ungrounded": ir_result.dropped_ungrounded,
                "parse_error": ir_result.parse_error,
            }

        return slot.run(_do_commit)

    @app.post("/v1/turns/abort")
    def abort_turn(
        payload: AbortTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization)
        slot = _resolve_slot(payload.agent_id)

        def _do_abort() -> bool:
            handle = slot.active_handle
            if handle is None or handle.interaction_id != payload.interaction_id:
                return False
            slot.active_handle = None
            slot.active_expires_at = 0.0
            return slot.adapter.abort_turn(handle, reason=payload.reason)

        return {"ok": slot.run(_do_abort)}

    return app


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
        default=os.environ.get("MR_USER_ID", "jason"),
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
        "--turn-ttl-s",
        type=float,
        default=float(os.environ.get("MR_TURN_TTL_S", "120")),
    )
    parser.add_argument(
        "--max-agents",
        type=int,
        default=int(os.environ.get("MR_MAX_AGENTS", "16")),
    )
    args = parser.parse_args(argv)

    allowed_raw = os.environ.get("MR_ALLOWED_AGENTS", "").strip()
    allowed_agents = (
        frozenset(a.strip() for a in allowed_raw.split(",") if a.strip())
        if allowed_raw
        else None
    )

    pool = MultiAgentRuntimePool(
        storage_root=args.storage_root,
        default_user_id=args.default_user_id,
        mr_mem_url=args.mr_mem_url or None,
        mr_mem_token_env=args.mr_mem_token_env or None,
        turn_ttl_s=args.turn_ttl_s,
        max_agents=args.max_agents,
        allowed_agents=allowed_agents,
    )
    token = os.environ.get("MR_HTTP_TOKEN") or None
    app = create_app(pool, bearer_token=token)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
