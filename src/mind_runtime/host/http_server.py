"""Multi-agent Mind-Runtime HTTP service for external Hosts (e.g. Node gateway-1.5.mjs).

Each `agent_id` (such as `xiyue` or `kayla`) gets its own physically isolated
storage directory (`<storage_root>/<agent_id>/`), `TurnOrchestrator`,
`SqliteStateBackend`, `SlowPlasticityWriter`, `BodySemanticIRConsumer`, and
optional `MrMemClient` scope. Zero cross-agent state sharing.

Endpoints:
  GET  /health
  POST /v1/turns/begin   -> begin_turn + rendered DecisionContext + <mr_ir> instruction
  POST /v1/turns/commit  -> commit_turn -> strip <mr_ir> -> fast/slow update -> MR-Mem add
  POST /v1/turns/abort   -> abort_turn
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hmac
import os
import re
import threading
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.context import DecisionContextConfig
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

_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class _UtcClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def validate_agent_id(agent_id: str) -> str:
    """Validate and normalize an agent_id to prevent path traversal or cross-scope drift."""
    cleaned = agent_id.strip().lower()
    if not _AGENT_ID_RE.match(cleaned):
        raise ValueError("agent_id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
    return cleaned


_T = TypeVar("_T")


class _AgentSlot:
    """Dedicated single-owner thread per agent (SQLite thread safety + per-agent isolation)."""

    def __init__(self, agent_id: str, factory: Callable[[], tuple[XiyueMRAdapter, Path]]) -> None:
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix=f"mr-{agent_id}",
        )
        self.adapter, self.storage_dir = self._executor.submit(factory).result()
        self.active_handles: dict[str, MrTurnHandle] = {}

    def run(self, fn: Callable[[], _T]) -> _T:
        return self._executor.submit(fn).result()


def _default_decision_context_config() -> DecisionContextConfig:
    return DecisionContextConfig(
        allowed_situation_facts=(),
        affect_rules=(),
        persona_style_constraints=(),
        allowed_history_kinds=(),
        max_history_items=4,
        max_prior_expression_chars=32,
        max_item_chars=160,
        max_items=16,
        max_render_chars=2048,
    )


class MultiAgentRuntimePool:
    """Physically isolated per-agent Mind-Runtime pool."""

    def __init__(
        self,
        *,
        storage_root: Path,
        default_user_id: str = "user",
        mr_mem_url: str | None = None,
        mr_mem_token_env: str | None = None,
        persona_by_agent: dict[str, PersonaProfile] | None = None,
        definitions: StateDefinitionRegistry | None = None,
        decision_context_config: DecisionContextConfig | None = None,
        slow_plasticity_window_size: int = 8,
    ) -> None:
        self._storage_root = Path(storage_root)
        self._storage_root.mkdir(parents=True, exist_ok=True)
        self._default_user_id = default_user_id
        self._mr_mem_url = mr_mem_url
        self._mr_mem_token_env = mr_mem_token_env
        self._persona_by_agent = dict(persona_by_agent or {})
        self._definitions = definitions
        self._dc_config = decision_context_config or _default_decision_context_config()
        self._slow_window = slow_plasticity_window_size
        self._pool_lock = threading.Lock()
        self._slots: dict[str, _AgentSlot] = {}

    def agent_ids(self) -> tuple[str, ...]:
        with self._pool_lock:
            return tuple(sorted(self._slots))

    def get_slot(self, agent_id: str) -> _AgentSlot:
        aid = validate_agent_id(agent_id)
        with self._pool_lock:
            slot = self._slots.get(aid)
            if slot is not None:
                return slot
            slot = _AgentSlot(aid, lambda: self._build_adapter(aid))
            self._slots[aid] = slot
            return slot

    def _persona_for(self, agent_id: str) -> PersonaProfile:
        if agent_id in self._persona_by_agent:
            return self._persona_by_agent[agent_id]
        base = kayla_v0_profile()
        return PersonaProfile(persona_id=agent_id, dimensions=base.dimensions)

    def _build_adapter(self, agent_id: str) -> tuple[XiyueMRAdapter, Path]:
        agent_dir = self._storage_root / agent_id
        agent_dir.mkdir(parents=True, exist_ok=True)
        facts_db = agent_dir / "facts.sqlite"
        state_db = agent_dir / "cognition_state.sqlite"

        persona = self._persona_for(agent_id)
        scoped_user_id = f"{self._default_user_id}:{agent_id}"

        mr_mem: MrMemClient | None = None
        history = None
        dc_cfg = self._dc_config
        if self._mr_mem_url:
            mr_mem = MrMemClient(
                self._mr_mem_url,
                user_id=scoped_user_id,
                token_env=self._mr_mem_token_env,
            )
            history = MrMemCoreHistory(mr_mem)
            if "memory.mr_mem_projection" not in dc_cfg.allowed_history_kinds:
                dc_cfg = replace(
                    dc_cfg,
                    allowed_history_kinds=(
                        *dc_cfg.allowed_history_kinds,
                        "memory.mr_mem_projection",
                    ),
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
            historical_context=history,
            slow_plasticity_window_size=self._slow_window,
        )
        state_backend = getattr(orchestrator, "_state_backend", None)
        consumer = (
            BodySemanticIRConsumer(
                persona=persona,
                state_backend=state_backend,
                runtime_id=agent_id,
                agent_id=persona.persona_id,
                slow_plasticity_writer=getattr(orchestrator, "_slow_writer", None),
            )
            if state_backend is not None
            else None
        )
        port = MindRuntimeHostAdapter(orchestrator=orchestrator)
        adapter = XiyueMRAdapter(
            port,
            runtime_id=agent_id,
            user_id=scoped_user_id,
            persona_id=persona.persona_id,
            memory=mr_mem,
            semantic_ir_consumer=consumer,
        )
        return adapter, agent_dir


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
    app = FastAPI(title="Mind-Runtime Multi-Agent Host API", version="1.0.0")

    def _check_auth(authorization: str | None) -> None:
        if not bearer_token:
            return
        expected = f"Bearer {bearer_token}"
        if not authorization or not hmac.compare_digest(authorization, expected):
            raise HTTPException(status_code=401, detail="unauthorized")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "agents": list(pool.agent_ids()),
            "body_semantic_ir": True,
        }

    @app.post("/v1/turns/begin")
    def begin_turn(
        payload: BeginTurnPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization)
        try:
            slot = pool.get_slot(payload.agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        def _do_begin() -> MrTurnHandle | None:
            os.environ["MR_ENABLED"] = "true"
            h = slot.adapter.begin_turn(
                message=payload.message,
                channel=payload.channel,
                session_id=payload.session_id,
                message_id=payload.message_id,
                occurred_at=datetime.now(UTC),
            )
            if h is not None:
                slot.active_handles[h.interaction_id] = h
            return h

        handle = slot.run(_do_begin)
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
        try:
            slot = pool.get_slot(payload.agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        def _do_commit() -> dict[str, Any]:
            handle = slot.active_handles.pop(payload.interaction_id, None)
            if handle is None:
                extracted = extract_body_ir(payload.raw_body_response)
                return {
                    "ok": False,
                    "reason": "unknown_interaction_id",
                    "prose": extracted.prose,
                    "applied": False,
                    "affect_deltas": {},
                    "durable_units": [],
                }
            committed = slot.adapter.commit_turn(handle)
            ir_result = slot.adapter.apply_body_semantic_ir(
                handle,
                payload.raw_body_response,
            )
            return {
                "ok": committed,
                "agent_id": validate_agent_id(payload.agent_id),
                "interaction_id": handle.interaction_id,
                "prose": ir_result.prose,
                "applied": ir_result.applied,
                "affect_deltas": dict(ir_result.affect_deltas),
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
        try:
            slot = pool.get_slot(payload.agent_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        def _do_abort() -> dict[str, Any]:
            handle = slot.active_handles.pop(payload.interaction_id, None)
            if handle is None:
                return {"ok": False, "reason": "unknown_interaction_id"}
            ok = slot.adapter.abort_turn(handle, reason=payload.reason)
            return {"ok": ok, "interaction_id": payload.interaction_id}

        return slot.run(_do_abort)

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mind-Runtime Multi-Agent HTTP Server")
    parser.add_argument("--host", default=os.environ.get("MR_HTTP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MR_HTTP_PORT", "8881")))
    parser.add_argument(
        "--storage-root",
        default=os.environ.get("MR_MULTI_AGENT_ROOT", "/var/lib/mr-multi"),
    )
    parser.add_argument("--mr-mem-url", default=os.environ.get("MR_MEM_URL"))
    parser.add_argument("--mr-mem-token-env", default=os.environ.get("MR_MEM_TOKEN_ENV"))
    args = parser.parse_args(argv)

    pool = MultiAgentRuntimePool(
        storage_root=Path(args.storage_root),
        default_user_id=os.environ.get("MR_USER_ID", "user"),
        mr_mem_url=args.mr_mem_url or None,
        mr_mem_token_env=args.mr_mem_token_env or None,
    )
    app = create_app(pool, bearer_token=os.environ.get("MR_HTTP_TOKEN") or None)

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
