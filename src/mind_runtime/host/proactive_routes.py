"""Canonical `/v1/proactive/*` HTTP gateway routes and payloads."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from mind_runtime.contracts import (
    EmotionalTransitionResult,
    ExpressionDisposition,
    HostTurnStatus,
    InspirationMaterial,
    IntentStatus,
    WakeSignal,
)
from mind_runtime.host.context_projection import project_turn_context
from mind_runtime.host.memory_routes import _require_aware_utc, run_slot_endpoint
from mind_runtime.host.xiyue_adapter import render_bounded_context
from mind_runtime.semantic_ir import extract_body_ir

if TYPE_CHECKING:
    from mind_runtime.host.http_server import (
        MultiAgentRuntimePool,
        _AgentSlot,
        _PendingProactiveTurn,
    )

_logger = logging.getLogger("mind_runtime.host.http_server")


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


def _pop_ticker_wake_context(slot: _AgentSlot, wake_id: str) -> dict[str, Any] | None:
    pending_map = getattr(slot.ticker, "_pending_wake_contexts", None)
    if isinstance(pending_map, dict):
        ctx = pending_map.pop(wake_id, None)
        if isinstance(ctx, dict):
            return ctx
    return None


def _find_wake_intent(slot: _AgentSlot, wake_id: str) -> tuple[str | None, IntentStatus | None]:
    ticker_ctx = _pop_ticker_wake_context(slot, wake_id)
    if isinstance(ticker_ctx, dict):
        intent_obj = ticker_ctx.get("intent")
        intent_id = getattr(intent_obj, "intent_id", None)
        if isinstance(intent_id, str) and intent_id:
            try:
                history = slot.intent_lifecycle.backend.history(slot.user_scope, intent_id)
                if history:
                    return intent_id, history[-1].status
            except KeyError:
                pass
    if not wake_id.startswith("wake-"):
        return None, None
    prefix = f"intent-{wake_id.removeprefix('wake-')}-"
    superseded_match: str | None = None
    for intent in slot.intent_lifecycle.backend.current(slot.user_scope):
        if not intent.intent_id.startswith(prefix):
            continue
        if intent.status is IntentStatus.ALLOWED:
            return intent.intent_id, IntentStatus.ALLOWED
        if intent.status is IntentStatus.SUPERSEDED and superseded_match is None:
            superseded_match = intent.intent_id
    if superseded_match is not None:
        return superseded_match, IntentStatus.SUPERSEDED
    return None, None


def _settle_unbegun_wake_intent(
    slot: _AgentSlot,
    wake_id: str,
    *,
    reason: str,
    occurred_at: datetime,
) -> str:
    """Settle an ALLOWED proactive intent aborted before `/v1/proactive/begin`."""
    intent_id, status = _find_wake_intent(slot, wake_id)
    if intent_id is None:
        return "unknown"
    if slot.truespan_inspiration_worker is not None:
        slot.truespan_inspiration_worker.release_for_wake(wake_id)
    if status is IntentStatus.SUPERSEDED:
        return "already_aborted"
    if status is not IntentStatus.ALLOWED:
        return "unknown"
    _settle_recovered_intent(
        slot,
        intent_id,
        IntentStatus.SUPERSEDED,
        reason_codes=("proactive_delivery_aborted", reason or "host_abort"),
        occurred_at=occurred_at,
        idempotency_prefix="proactive-abort",
    )
    return "aborted"


def _proactive_error(
    wake_id: str, reason_codes: list[str], *, code: int = 409
) -> tuple[int, dict[str, Any]]:
    return code, {"ok": False, "wake_id": wake_id, "reason_codes": reason_codes}


def _handle_proactive_begin(
    pool: MultiAgentRuntimePool,
    payload: ProactiveBeginPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
    pending_turn_cls: type[_PendingProactiveTurn],
    affect_shift_cues_fn: Callable[[_AgentSlot, datetime], tuple[str, ...]],
    behavior_signals_fn: Callable[[_AgentSlot, datetime], dict[str, Any]],
    recall_mood_memories_fn: Callable[..., list[str]],
) -> dict[str, Any]:
    woken_at_utc = _require_aware_utc(payload.wake.woken_at, "wake.woken_at")
    slot = resolve_slot(payload.agent_id)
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

    def _do_begin() -> tuple[int, dict[str, Any]]:
        slot.clock.set(woken_at_utc)
        try:
            pending_ctx = slot.ticker.get_pending_wake_context(wake.wake_id)
            transition_result = (
                pending_ctx.get("transition_result") if isinstance(pending_ctx, dict) else None
            )
            result = slot.adapter.begin_proactive_turn(wake)
        finally:
            slot.clock.set(None)

        if result.status is HostTurnStatus.FAILED:
            if (
                "wake_conflict" not in result.reason_codes
                and "wake_rejected" not in result.reason_codes
            ):
                _pop_ticker_wake_context(slot, wake.wake_id)
                _settle_recovered_intent(
                    slot,
                    wake.intent_id,
                    IntentStatus.SUPERSEDED,
                    reason_codes=("proactive_begin_failed", *result.reason_codes),
                    occurred_at=woken_at_utc,
                    idempotency_prefix="proactive-begin-fail",
                )
            status_code = 409 if "wake_conflict" in result.reason_codes else 422
            return _proactive_error(result.wake_id, list(result.reason_codes), code=status_code)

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
            slot.pending_proactive[wake.wake_id] = pending_turn_cls(
                wake=wake,
                transition_result=(
                    transition_result
                    if isinstance(transition_result, EmotionalTransitionResult)
                    else None
                ),
                inspiration_material_id=insp_mat_id,
            )
        raw_rendered = render_bounded_context(result.bounded_context) or ""
        affect_cues = affect_shift_cues_fn(slot, wake.woken_at)
        signals = behavior_signals_fn(slot, wake.woken_at)
        recalled_memories = recall_mood_memories_fn(slot, signals.get("recall_bias"), limit=2)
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

    return run_slot_endpoint(slot, _do_begin)


def _handle_proactive_guard(
    payload: ProactiveGuardPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    clean_prose = extract_body_ir(payload.raw_body_response).prose.strip()
    if not clean_prose:
        raise HTTPException(status_code=400, detail="proactive prose must be non-empty")
    slot = resolve_slot(payload.agent_id)

    def _do_guard() -> tuple[int, dict[str, Any]]:
        pending = slot.pending_proactive.get(payload.wake_id)
        if pending is not None:
            slot.clock.set(pending.wake.woken_at)
        try:
            result = slot.adapter.guard_proactive_prose(payload.wake_id, clean_prose)
        finally:
            slot.clock.set(None)

        if result.status is HostTurnStatus.FAILED and result.disposition is None:
            return _proactive_error(result.wake_id, list(result.reason_codes))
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
                return _proactive_error(payload.wake_id, [str(exc)])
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

    return run_slot_endpoint(slot, _do_guard)


def _handle_proactive_commit(
    payload: ProactiveCommitPayload,
    *,
    resolve_slot: Callable[[str], _AgentSlot],
) -> dict[str, Any]:
    receipt_id = payload.delivery_receipt_id.strip()
    if not receipt_id:
        raise HTTPException(status_code=400, detail="delivery_receipt_id must be non-empty")
    channel = payload.channel.strip()
    if not channel:
        raise HTTPException(status_code=400, detail="channel must be non-empty")
    explicit_delivered_at = (
        _require_aware_utc(payload.delivered_at, "delivered_at")
        if payload.delivered_at is not None
        else None
    )
    slot = resolve_slot(payload.agent_id)

    def _do_commit() -> tuple[int, dict[str, Any]]:
        existing_receipt = slot.proactive_ledger.get_receipt(payload.wake_id)
        if existing_receipt is not None:
            if existing_receipt["agent_id"] != slot.agent_id:
                return _proactive_error(payload.wake_id, ["wake_agent_mismatch"])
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
            return _proactive_error(payload.wake_id, ["conflicting_delivery_receipt_id"])

        auth = slot.proactive_ledger.get_authorization(payload.wake_id)
        if auth is not None and auth["status"] == "aborted":
            return _proactive_error(payload.wake_id, ["wake_already_aborted"])

        pending = slot.pending_proactive.get(payload.wake_id)
        recovered_from_stub = False
        if pending is not None:
            committed_at = explicit_delivered_at or pending.wake.woken_at
            slot.clock.set(committed_at)
            try:
                result = slot.adapter.commit_proactive_turn(payload.wake_id)
            finally:
                slot.clock.set(None)
            if result.status not in (HostTurnStatus.COMMITTED, HostTurnStatus.ALREADY_PROCESSED):
                return _proactive_error(result.wake_id, list(result.reason_codes))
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
            return _proactive_error(payload.wake_id, ["unknown_wake_id"])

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

    return run_slot_endpoint(slot, _do_commit)


def _handle_proactive_abort(slot: _AgentSlot, payload: ProactiveAbortPayload) -> dict[str, Any]:
    def _do_abort() -> tuple[int, dict[str, Any]]:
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
            return _proactive_error(payload.wake_id, [str(exc)])
        if pending is not None:
            slot.clock.set(pending.wake.woken_at)
        try:
            result = slot.adapter.abort_proactive_turn(payload.wake_id, reason=payload.reason)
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
        if result.status not in (HostTurnStatus.ABORTED, HostTurnStatus.ALREADY_PROCESSED):
            unbegun_status = _settle_unbegun_wake_intent(
                slot,
                payload.wake_id,
                reason=payload.reason,
                occurred_at=aborted_at,
            )
            if unbegun_status in ("aborted", "already_aborted"):
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "wake_id": payload.wake_id,
                    "status": (
                        HostTurnStatus.ABORTED.value
                        if unbegun_status == "aborted"
                        else HostTurnStatus.ALREADY_PROCESSED.value
                    ),
                    "reason_codes": (
                        ["proactive_delivery_aborted", payload.reason or "host_abort"]
                        if unbegun_status == "aborted"
                        else []
                    ),
                }
        return 200, {
            "ok": result.status in (HostTurnStatus.ABORTED, HostTurnStatus.ALREADY_PROCESSED),
            "agent_id": slot.agent_id,
            "wake_id": result.wake_id,
            "status": result.status.value,
            "reason_codes": list(result.reason_codes),
        }

    return run_slot_endpoint(slot, _do_abort)


def register_proactive_routes(
    app: FastAPI,
    *,
    pool: MultiAgentRuntimePool,
    authorize_request: Callable[..., Any],
    resolve_slot: Callable[[str], _AgentSlot],
    pending_turn_cls: type[_PendingProactiveTurn],
    affect_shift_cues_fn: Callable[[_AgentSlot, datetime], tuple[str, ...]],
    behavior_signals_fn: Callable[[_AgentSlot, datetime], dict[str, Any]],
    recall_mood_memories_fn: Callable[..., list[str]],
) -> None:
    """Mount all `/v1/proactive/*` endpoints onto `app`."""

    @app.post("/v1/proactive/begin")
    def proactive_begin(
        payload: ProactiveBeginPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize_request(
            authorization, required_capability="proactive", agent_id=payload.agent_id
        )
        return _handle_proactive_begin(
            pool,
            payload,
            resolve_slot=resolve_slot,
            pending_turn_cls=pending_turn_cls,
            affect_shift_cues_fn=affect_shift_cues_fn,
            behavior_signals_fn=behavior_signals_fn,
            recall_mood_memories_fn=recall_mood_memories_fn,
        )

    @app.post("/v1/proactive/guard")
    def proactive_guard(
        payload: ProactiveGuardPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize_request(
            authorization, required_capability="proactive", agent_id=payload.agent_id
        )
        return _handle_proactive_guard(payload, resolve_slot=resolve_slot)

    @app.post("/v1/proactive/commit")
    def proactive_commit(
        payload: ProactiveCommitPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize_request(
            authorization, required_capability="proactive", agent_id=payload.agent_id
        )
        return _handle_proactive_commit(payload, resolve_slot=resolve_slot)

    @app.post("/v1/proactive/abort")
    def proactive_abort(
        payload: ProactiveAbortPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        authorize_request(
            authorization, required_capability="proactive", agent_id=payload.agent_id
        )
        return _handle_proactive_abort(resolve_slot(payload.agent_id), payload)
