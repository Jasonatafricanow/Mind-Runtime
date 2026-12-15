"""HI-1-R1: MindRuntimeHostAdapter — the production Host adapter.

The adapter is the single, thin wrapper that lets any Agent Host call
Mind Runtime through the `MindRuntimeHostPort` surface. It does NOT
duplicate domain logic: it converts Host requests into existing
production types (Interaction, Evidence) and delegates to the canonical
`TurnOrchestrator`. The orchestrator owns all cognitive authority.

Hard rules:

  1. No second pipeline, no second appraisal engine, no second memory
     writer. The orchestrator is the only consumer of facts, appraisal,
     intent, and dynamics.
  2. No Host-visible numeric affect, shock, timescale, persona mutation,
     appraisal verdict. The contract types carry refs only.
  3. Host-level replay/idempotency: a replayed `interaction_id` that is
     already terminal (committed or aborted) returns ALREADY_PROCESSED
     WITHOUT re-entering the cognition pipeline. The Host gets the
     previous terminal result. This is the at-least-once delivery
     contract.
  4. Fact-layer replay: a replayed `interaction_id` with identical
     evidence bytes is handled by the fact plane (REPLAY disposition);
     the adapter surfaces this as OK.
  5. Provider failure (timeout, invalid output, unavailable) is treated
     as FAILED. The Host is not crashed. No projection is promoted.
  6. Authority / binding / scope mismatches fail closed as FAILED.
  7. HostTurnResult.bounded_context exposes a HostDecisionContext
     (human-readable summaries) so the Host can compile the next
     reply LLM input. This is separate from `decision_context_ref`
     (OW correlation) and `debug_ref` (trace access).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from mind_runtime.cognition.express import (
    ProactiveContextPreparer,
    ProactiveExpressionPreparer,
)
from mind_runtime.contracts import (
    Authority,
    AuthorityLevel,
    Evidence,
    ExpressionDisposition,
    IntentStatus,
    Interaction,
    InteractionStatus,
    Scope,
    SyncFields,
)
from mind_runtime.contracts.host import (
    HostAbortReceipt,
    HostAbortRequest,
    HostCommitReceipt,
    HostCommitRequest,
    HostDecisionContext,
    HostInspectRequest,
    HostInspectResult,
    HostProactiveTurnResult,
    HostProviderProseRequest,
    HostProviderProseResult,
    HostStatus,
    HostTurnRequest,
    HostTurnResult,
    HostTurnStatus,
    HostWakeNotification,
)
from mind_runtime.contracts.intent import WakeSignal
from mind_runtime.pipeline.orchestrator import (
    PostCommitPublicationError,
    StaleProjectionError,
    TurnOrchestrator,
    TurnState,
)
from mind_runtime.pipeline.trace import TraceRecorder


@dataclass(frozen=True, slots=True)
class _GuardAdmission:
    disposition: ExpressionDisposition
    guard_ref: str | None
    accepted_at: datetime


_logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _interaction_from_request(request: HostTurnRequest) -> Interaction:
    """Translate HostTurnRequest into a production Interaction."""
    return Interaction(
        interaction_id=request.interaction_id,
        scope=request.scope,
        channel=request.channel,
        session_id=request.session_id or request.interaction_id,
        turn_id=f"turn-{request.interaction_id}",
        started_at=request.occurred_at,
        committed_at=None,
        status=InteractionStatus.OPEN,
    )


def _evidence_from_request(request: HostTurnRequest) -> Evidence:
    """Translate HostTurnRequest into a single user-message Evidence.

    The Host contract carries one user message per turn. The Host
    cannot supply AppraisalResult, numeric affect, or any other
    authority-bearing payload — by construction.

    `received_at` is anchored to `occurred_at` (not wall-clock) so the
    evidence bytes are deterministic across a replayed HostTurnRequest
    with the same interaction_id + payload. This is what makes
    fact-plane REPLAY work for the idempotency contract.
    """
    evidence_id = f"evidence-{request.interaction_id}"
    sync = SyncFields(
        scope=request.scope,
        origin_runtime_id=request.runtime_id,
        object_id=evidence_id,
        version=1,
        idempotency_key=f"idem-{evidence_id}",
    )
    return Evidence(
        id=evidence_id,
        scope=request.scope,
        origin_runtime_id=request.runtime_id,
        source_type="user_message",
        source_id=f"host-{request.interaction_id}",
        authority_level=AuthorityLevel.ASSERTED,
        authority=Authority(
            scope=request.scope,
            level=AuthorityLevel.ASSERTED,
            source_id=f"host-{request.interaction_id}",
        ),
        occurred_at=request.occurred_at,
        received_at=request.occurred_at,
        payload={"text": request.user_message},
        sync=sync,
    )


def _decision_context_ref(orchestrator: TurnOrchestrator) -> str | None:
    ctx = orchestrator.decision_context
    return ctx.context_id if ctx is not None else None


def _expression_ref(orchestrator: TurnOrchestrator) -> str | None:
    outcome = orchestrator.expression_outcome
    return outcome.outcome_id if outcome is not None else None


def _projection_ref(orchestrator: TurnOrchestrator) -> str | None:
    projection = orchestrator.turn_projection
    return projection.projection_id if projection is not None else None


def _situation_ref(orchestrator: TurnOrchestrator) -> str | None:
    situation = orchestrator.situation
    return situation.situation_id if situation is not None else None


def _to_turn_status(state: TurnState) -> HostTurnStatus:
    if state is TurnState.BEGIN:
        return HostTurnStatus.BEGIN
    if state in (
        TurnState.INGESTING,
        TurnState.PROCESSING,
        TurnState.DISPATCHING,
        TurnState.AWAITING_COMMIT,
    ):
        return HostTurnStatus.PROCESSING
    if state is TurnState.COMMITTED:
        return HostTurnStatus.COMMITTED
    if state is TurnState.ABORTED:
        return HostTurnStatus.ABORTED
    return HostTurnStatus.FAILED


def _bounded_context(orchestrator: TurnOrchestrator) -> HostDecisionContext | None:
    """Build a HostDecisionContext from the orchestrator's current state.

    Returns None if the orchestrator has no decision context yet.
    The summaries are human-readable strings, never numeric values.
    """
    ctx = orchestrator.decision_context
    if ctx is None:
        return None
    compiler = getattr(orchestrator, "decision_context_compiler", None)
    configured_surface = getattr(getattr(compiler, "_config", None), "mode", None) == "SURFACE_V1"
    if configured_surface or any(
        getattr(it, "kind", None) == "surface_guidance" for it in ctx.expression_context
    ):
        request = orchestrator.surface_handoff_request()
        if (
            request is None
            or request.surface_handoff is None
            or request.surface_handoff.context_id != ctx.context_id
        ):
            raise ValueError("SURFACE_V1 has no matching durable admitted handoff")
        envelope_text = request.payload_bytes.decode("utf-8", errors="strict")
        from mind_runtime.expression.renderer import DeterministicContextRenderer

        DeterministicContextRenderer.verify_provider_information_isolation(envelope_text)
        return HostDecisionContext(
            intent_summary=ctx.selected_intent_kind,
            emotional_state="admitted Surface expression guidance",
            situation_summary="admitted situation context",
            action_taken=ctx.selected_action_type,
            next_steps=None,
            provider_envelope_text=envelope_text,
        )
    # The selected_intent_kind is a stable enum-like string; safe to
    # surface. We never expose the underlying numeric affect, numeric slow
    # state (retained in SQLite for read-only observation_window inspection),
    # the ResolvedAppraisal, or any other MR internal object.
    intent_summary = ctx.selected_intent_kind
    emotional_state = f"intent={ctx.selected_intent_kind}; attempt={ctx.attempt}"
    situation_summary = f"situation_ref={ctx.situation_ref}"
    renderer = orchestrator.context_renderer
    meaning = (
        renderer.render_cognitive_meaning(ctx)
        if hasattr(renderer, "render_cognitive_meaning")
        else None
    )
    return HostDecisionContext(
        intent_summary=intent_summary,
        emotional_state=emotional_state,
        situation_summary=situation_summary,
        action_taken=ctx.selected_action_type,
        next_steps=None,
        cognitive_meaning=meaning,
    )


def _empty_bounded_context(reason: str) -> HostDecisionContext:
    """Return a minimal bounded context for replay/already-processed cases."""
    return HostDecisionContext(
        intent_summary=reason,
        emotional_state=reason,
        situation_summary=reason,
        action_taken=None,
        next_steps=None,
    )


def _replay_key(request: HostTurnRequest) -> tuple[str, Scope, str]:
    return (request.runtime_id, request.scope, request.interaction_id)


def _request_fingerprint(
    request: HostTurnRequest,
) -> tuple[
    datetime,
    str,
    str,
    str | None,
    tuple[tuple[str, str], ...],
]:
    """Authoritative Host payload identity inside one replay namespace."""
    return (
        request.occurred_at,
        request.user_message,
        request.channel,
        request.session_id,
        request.host_metadata,
    )


# ---------------------------------------------------------------------------
# Replay / terminal-state store
# ---------------------------------------------------------------------------


class _TerminalRecord:
    """Completed Host turn, bound to one runtime/scope/interaction identity."""

    __slots__ = (
        "interaction_id",
        "runtime_id",
        "scope",
        "request_fingerprint",
        "bounded_context",
        "turn_id",
        "terminal_status",
        "terminal_at",
        "decision_context_ref",
        "situation_ref",
        "expression_ref",
        "projection_ref",
    )

    def __init__(
        self,
        *,
        request: HostTurnRequest,
        bounded_context: HostDecisionContext | None,
        turn_id: str,
        terminal_status: HostTurnStatus,
        terminal_at: datetime,
        decision_context_ref: str | None,
        situation_ref: str | None,
        expression_ref: str | None,
        projection_ref: str | None,
    ) -> None:
        self.interaction_id = request.interaction_id
        self.runtime_id = request.runtime_id
        self.scope = request.scope
        self.request_fingerprint = _request_fingerprint(request)
        self.bounded_context = bounded_context
        self.turn_id = turn_id
        self.terminal_status = terminal_status
        self.terminal_at = terminal_at
        self.decision_context_ref = decision_context_ref
        self.situation_ref = situation_ref
        self.expression_ref = expression_ref
        self.projection_ref = projection_ref


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class MindRuntimeHostAdapter:
    """Production implementation of `MindRuntimeHostPort`.

    Wraps one `TurnOrchestrator`. The adapter does not own a separate
    pipeline; it normalizes Host requests and delegates to the
    orchestrator's existing begin_turn / ingest / run / commit_turn /
    abort_turn / recover API.

    Host-level replay/idempotency is implemented via an in-memory
    terminal record store (full result and payload check, current process
    only) backed by the durable commit marker (survives restart; committed
    turns only, payload not verifiable). When `begin_turn` is called with an
    `interaction_id` that is already terminal, the adapter returns
    ALREADY_PROCESSED without re-entering the cognition pipeline.
    """

    def __init__(
        self,
        *,
        orchestrator: TurnOrchestrator,
        trace: TraceRecorder | None = None,
        expression_preparer: ProactiveContextPreparer | ProactiveExpressionPreparer | None = None,
    ) -> None:
        if orchestrator is None:
            raise ValueError("orchestrator is required")
        self._orchestrator = orchestrator
        self._trace = trace or TraceRecorder()
        self._expression_preparer = expression_preparer
        self._consumed_wakes: dict[str, WakeSignal] = {}
        self._proactive_turn_results: dict[str, HostProactiveTurnResult] = {}
        self._pending_wake_contexts: dict[str, dict[str, Any]] = {}
        self._pending_exec_contexts: dict[str, Any] = {}
        self._guard_admissions: dict[str, _GuardAdmission] = {}
        # Replay namespace is runtime + scope + interaction. A collision on
        # interaction_id across namespaces fails closed rather than exposing
        # another scope's bounded context.
        self._terminal: dict[tuple[str, Scope, str], _TerminalRecord] = {}
        # Interactions whose COMMITTED outcome is known only from the durable
        # commit marker (e.g. after a process restart emptied ``_terminal``).
        # Maps (scope, interaction_id) -> turn_id handed back to the Host.
        self._durable_commits: dict[tuple[Scope, str], str] = {}
        # One orchestrator owns one active turn, so pending Host requests may
        # be indexed by interaction_id while the turn is non-terminal.
        self._pending_requests: dict[str, HostTurnRequest] = {}

    @property
    def orchestrator(self) -> TurnOrchestrator:
        """INTERNAL. The wrapped TurnOrchestrator. Tests use it; Hosts do not."""
        return self._orchestrator

    # ----- begin_turn --------------------------------------------------

    def begin_turn(self, request: HostTurnRequest) -> HostTurnResult:
        # REPLAY GUARD (Host-level idempotency).
        # If interaction_id is already terminal, return the previous
        # terminal result without re-entering the cognition pipeline.
        # This is the at-least-once delivery contract.
        terminal = self._terminal.get(_replay_key(request))
        if terminal is not None:
            return self._handle_replay(request, terminal)
        if self._has_durable_commit(request.scope, request.interaction_id):
            return self._handle_durable_replay(request)
        if any(
            record.interaction_id == request.interaction_id
            for record in self._terminal.values()
        ):
            return HostTurnResult(
                turn_id=f"turn-{request.interaction_id}",
                interaction_id=request.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                bounded_context=None,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{request.interaction_id}",
                reason_codes=("interaction_id_conflict", "identity_mismatch"),
            )

        interaction = _interaction_from_request(request)
        evidence = _evidence_from_request(request)
        try:
            self._orchestrator.begin_turn(interaction)
            ingest_outcome = self._orchestrator.ingest(evidence)
            if ingest_outcome is None and evidence.id not in (
                ev.id for ev in self._orchestrator.observations
            ):
                # C9-W1B deferred admission: surface as DEGRADED so the
                # Host knows the evidence is pending and a follow-up
                # accept_pending is required. Hosts that do not use
                # the pending overlay can ignore this.
                outcome = HostStatus.DEGRADED
                reason_codes = ("fact_pending",)
            else:
                outcome = HostStatus.OK
                reason_codes = ("ingest_committed",)
            self._orchestrator.run()
            bounded = _bounded_context(self._orchestrator)
            # Preserve the authoritative Host request so terminal replay can
            # validate runtime/scope and the complete idempotent payload.
            self._pending_requests[request.interaction_id] = request
            return HostTurnResult(
                turn_id=interaction.turn_id,
                interaction_id=request.interaction_id,
                status=_to_turn_status(self._orchestrator.state),
                outcome=outcome,
                bounded_context=bounded,
                decision_context_ref=_decision_context_ref(self._orchestrator),
                expression_ref=_expression_ref(self._orchestrator),
                debug_ref=f"debug-{request.interaction_id}",
                reason_codes=reason_codes,
            )
        except Exception as exc:
            _logger.warning("HI-1 begin_turn failed: %s", exc)
            try:
                self._orchestrator.abort_turn()
            except Exception as _abort_err:
                _logger.debug("HI-1 abort_turn on begin_turn failure: %s", _abort_err)
            return HostTurnResult(
                turn_id=interaction.turn_id,
                interaction_id=request.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                bounded_context=None,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{request.interaction_id}",
                reason_codes=("begin_failed", type(exc).__name__),
            )

    def _has_durable_commit(self, scope: Scope, interaction_id: str) -> bool:
        markers = getattr(self._orchestrator, "commit_marker_store", None)
        if markers is None:
            return False
        return bool(markers.has_commit(interaction_id=interaction_id, scope=scope))

    def _handle_durable_replay(self, request: HostTurnRequest) -> HostTurnResult:
        """Replay of an interaction committed in a previous process.

        Only the durable commit marker survives a restart: the original payload
        and bounded context are gone, so payload equality cannot be verified.
        Report the turn as already committed and never re-enter the pipeline.
        """
        turn_id = f"turn-{request.interaction_id}"
        self._durable_commits[(request.scope, request.interaction_id)] = turn_id
        return HostTurnResult(
            turn_id=turn_id,
            interaction_id=request.interaction_id,
            status=HostTurnStatus.ALREADY_PROCESSED,
            outcome=HostStatus.ALREADY_PROCESSED,
            bounded_context=None,
            decision_context_ref=None,
            expression_ref=None,
            debug_ref=f"debug-{request.interaction_id}",
            reason_codes=("replay", "no_reentry", "durable_marker_only", "payload_unverified"),
        )

    def _durable_commit_turn_id(self, turn_id: str, interaction_id: str) -> str | None:
        """Turn id if this (turn, interaction) was committed per the durable marker."""
        if self._current_turn_matches(turn_id=turn_id, interaction_id=interaction_id):
            return None
        for (scope, iid), tid in self._durable_commits.items():
            if iid == interaction_id and tid == turn_id:
                return tid if self._has_durable_commit(scope, iid) else None
        return None

    def _handle_replay(self, request: HostTurnRequest, terminal: _TerminalRecord) -> HostTurnResult:
        """Handle a replay of a terminal interaction_id.

        - Same user_message: return ALREADY_PROCESSED + previous bounded
          context. No re-entry into the cognition pipeline.
        - Different user_message: fail closed with interaction_id_conflict.
        """
        if (
            terminal.runtime_id != request.runtime_id
            or terminal.scope != request.scope
            or terminal.request_fingerprint != _request_fingerprint(request)
        ):
            return HostTurnResult(
                turn_id=terminal.turn_id,
                interaction_id=request.interaction_id,
                status=terminal.terminal_status,
                outcome=HostStatus.FAILED,
                bounded_context=None,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{request.interaction_id}",
                reason_codes=("interaction_id_conflict", "payload_mismatch"),
            )
        # Compatible replay: return ALREADY_PROCESSED + previous result.
        return HostTurnResult(
            turn_id=terminal.turn_id,
            interaction_id=request.interaction_id,
            status=HostTurnStatus.ALREADY_PROCESSED,
            outcome=HostStatus.ALREADY_PROCESSED,
            bounded_context=terminal.bounded_context,
            decision_context_ref=terminal.decision_context_ref,
            expression_ref=terminal.expression_ref,
            debug_ref=f"debug-{request.interaction_id}",
            reason_codes=("replay", "no_reentry"),
        )

    def _terminal_for_turn(
        self,
        *,
        turn_id: str | None,
        interaction_id: str,
    ) -> _TerminalRecord | None:
        matches = [
            record
            for record in self._terminal.values()
            if record.interaction_id == interaction_id
            and (turn_id is None or record.turn_id == turn_id)
        ]
        if len(matches) > 1:
            raise ValueError("HOST_TURN_IDENTITY_AMBIGUOUS")
        return matches[0] if matches else None

    def _current_turn_matches(
        self,
        *,
        turn_id: str | None,
        interaction_id: str,
    ) -> bool:
        try:
            turn = self._orchestrator._require_turn()
        except RuntimeError:
            return False
        return (
            turn.interaction.interaction_id == interaction_id
            and (turn_id is None or turn.interaction.turn_id == turn_id)
        )

    def _bind_turn_operation(
        self,
        *,
        turn_id: str,
        interaction_id: str,
    ) -> _TerminalRecord | None:
        """Bind a mutating Host operation to current or historical identity."""
        if self._current_turn_matches(
            turn_id=turn_id,
            interaction_id=interaction_id,
        ):
            return None
        terminal = self._terminal_for_turn(
            turn_id=turn_id,
            interaction_id=interaction_id,
        )
        if terminal is not None:
            return terminal
        raise ValueError("HOST_TURN_IDENTITY_MISMATCH")

    def _require_current_turn_identity(
        self,
        *,
        turn_id: str,
        interaction_id: str,
    ) -> None:
        if not self._current_turn_matches(
            turn_id=turn_id,
            interaction_id=interaction_id,
        ):
            raise ValueError("HOST_TURN_IDENTITY_MISMATCH")

    # ----- commit_turn -------------------------------------------------

    def commit_turn(self, request: HostCommitRequest) -> HostCommitReceipt:
        if self._durable_commit_turn_id(request.turn_id, request.interaction_id) is not None:
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.OK,
                committed_at=datetime.now(UTC),
                commit_marker_ref=f"commit-marker-{request.interaction_id}",
                reason_codes=("already_committed", "durable_marker_only"),
            )
        try:
            terminal = self._bind_turn_operation(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
            )
        except ValueError:
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                committed_at=datetime.now(UTC),
                reason_codes=("turn_identity_mismatch",),
            )
        if terminal is not None:
            return HostCommitReceipt(
                turn_id=terminal.turn_id,
                interaction_id=terminal.interaction_id,
                status=(
                    HostStatus.OK
                    if terminal.terminal_status is HostTurnStatus.COMMITTED
                    else HostStatus.FAILED
                ),
                committed_at=terminal.terminal_at,
                projected_state_refs=(
                    (terminal.projection_ref,)
                    if terminal.projection_ref is not None
                    else ()
                ),
                commit_marker_ref=(
                    f"commit-marker-{terminal.interaction_id}"
                    if terminal.terminal_status is HostTurnStatus.COMMITTED
                    else None
                ),
                reason_codes=(
                    ("already_committed",)
                    if terminal.terminal_status is HostTurnStatus.COMMITTED
                    else ("cannot_commit_aborted",)
                ),
            )
        if self._orchestrator.state is TurnState.COMMITTED:
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.OK,
                committed_at=datetime.now(UTC),
                projected_state_refs=(),
                commit_marker_ref=None,
                reason_codes=("already_committed",),
            )
        if self._orchestrator.state is TurnState.ABORTED:
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                committed_at=datetime.now(UTC),
                reason_codes=("cannot_commit_aborted",),
            )
        try:
            if self._orchestrator.surface_handoff_request() is not None:
                self._orchestrator.acknowledge_surface_delivery()
            self._orchestrator.commit_turn()
        except PostCommitPublicationError as exc:
            _logger.warning("HI-1 post-commit publication warning: %s", exc)
            self._record_terminal(request.interaction_id, committed=True)
            projection_ref = _projection_ref(self._orchestrator)
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.DEGRADED,
                committed_at=datetime.now(UTC),
                projected_state_refs=(
                    (projection_ref,) if projection_ref is not None else ()
                ),
                commit_marker_ref=f"commit-marker-{request.interaction_id}",
                reason_codes=(
                    "projection_committed",
                    (
                        "post_commit_publication_recovered"
                        if exc.canonical_reloaded
                        else "post_commit_publication_requires_recovery"
                    ),
                ),
            )
        except (StaleProjectionError, RuntimeError, ValueError) as exc:
            _logger.warning("HI-1 commit_turn failed: %s", exc)
            # MR-RUNTIME-05: a failed admission must not leave the turn open
            # — abort (releasing the namespace admission lease) so other
            # consumers on the same runtime are never wedged.
            try:
                self._orchestrator.abort_turn()
            except Exception as _abort_err:
                _logger.debug("HI-1 abort on commit failure: %s", _abort_err)
            return HostCommitReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                committed_at=datetime.now(UTC),
                reason_codes=("commit_failed", type(exc).__name__),
            )
        # Record the terminal state for future Host-level replays.
        self._record_terminal(request.interaction_id, committed=True)
        projection_ref = _projection_ref(self._orchestrator)
        return HostCommitReceipt(
            turn_id=request.turn_id,
            interaction_id=request.interaction_id,
            status=HostStatus.OK,
            committed_at=datetime.now(UTC),
            projected_state_refs=(projection_ref,) if projection_ref is not None else (),
            commit_marker_ref=f"commit-marker-{request.interaction_id}",
            reason_codes=("projection_committed",),
        )

    def guard_provider_prose(self, request: HostProviderProseRequest) -> HostProviderProseResult:
        """SURFACE_V1 Guard gate before the Host sends provider prose outward."""
        try:
            self._require_current_turn_identity(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
            )
            verdict = self._orchestrator.guard_surface_provider_prose(request.prose)
            return HostProviderProseResult(
                interaction_id=request.interaction_id,
                status=(
                    HostStatus.OK
                    if verdict.disposition is ExpressionDisposition.ACCEPT
                    else HostStatus.FAILED
                ),
                reason_codes=tuple(verdict.violations),
            )
        except (ValueError, RuntimeError) as exc:
            return HostProviderProseResult(
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                reason_codes=(type(exc).__name__,),
            )

    # ----- abort_turn --------------------------------------------------

    def abort_turn(self, request: HostAbortRequest) -> HostAbortReceipt:
        if self._durable_commit_turn_id(request.turn_id, request.interaction_id) is not None:
            return HostAbortReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                aborted_at=datetime.now(UTC),
                ingested_facts_retained=True,
                reason_codes=("cannot_abort_committed", "durable_marker_only"),
            )
        try:
            terminal = self._bind_turn_operation(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
            )
        except ValueError:
            return HostAbortReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                aborted_at=datetime.now(UTC),
                ingested_facts_retained=True,
                reason_codes=("turn_identity_mismatch",),
            )
        if terminal is not None:
            return HostAbortReceipt(
                turn_id=terminal.turn_id,
                interaction_id=terminal.interaction_id,
                status=(
                    HostStatus.OK
                    if terminal.terminal_status is HostTurnStatus.ABORTED
                    else HostStatus.FAILED
                ),
                aborted_at=terminal.terminal_at,
                ingested_facts_retained=True,
                reason_codes=(
                    ("already_aborted",)
                    if terminal.terminal_status is HostTurnStatus.ABORTED
                    else ("cannot_abort_committed",)
                ),
            )
        if self._orchestrator.state is TurnState.ABORTED:
            return HostAbortReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.OK,
                aborted_at=datetime.now(UTC),
                ingested_facts_retained=True,
                reason_codes=("already_aborted",),
            )
        if self._orchestrator.state is TurnState.COMMITTED:
            return HostAbortReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                aborted_at=datetime.now(UTC),
                ingested_facts_retained=True,
                reason_codes=("cannot_abort_committed",),
            )
        try:
            self._orchestrator.abort_turn()
        except (RuntimeError, ValueError) as exc:
            _logger.warning("HI-1 abort_turn failed: %s", exc)
            return HostAbortReceipt(
                turn_id=request.turn_id,
                interaction_id=request.interaction_id,
                status=HostStatus.FAILED,
                aborted_at=datetime.now(UTC),
                ingested_facts_retained=True,
                reason_codes=("abort_failed", type(exc).__name__),
            )
        # Record the terminal state for future Host-level replays.
        self._record_terminal(request.interaction_id, committed=False)
        return HostAbortReceipt(
            turn_id=request.turn_id,
            interaction_id=request.interaction_id,
            status=HostStatus.OK,
            aborted_at=datetime.now(UTC),
            ingested_facts_retained=True,
            reason_codes=("projection_discarded",),
        )

    # ----- inspect -----------------------------------------------------

    def inspect(self, request: HostInspectRequest) -> HostInspectResult:
        current = self._current_turn_matches(
            turn_id=request.turn_id,
            interaction_id=request.interaction_id,
        )
        terminal = None
        if not current:
            try:
                terminal = self._terminal_for_turn(
                    turn_id=request.turn_id,
                    interaction_id=request.interaction_id,
                )
            except ValueError:
                terminal = None
        if not current and terminal is None:
            return HostInspectResult(
                interaction_id=request.interaction_id,
                turn_id=request.turn_id,
                turn_status=HostTurnStatus.FAILED,
                decision_context_ref=None,
                situation_ref=None,
                expression_ref=None,
                projection_ref=None,
                trace=(),
                recovery_decision=None,
            )

        if request.include_trace:
            trace = self._trace.trace(request.interaction_id)
            trace_pairs = tuple(
                (entry.stage, entry.outcome, entry.ref, _iso(entry.at)) for entry in trace
            )
        else:
            trace_pairs = ()

        if terminal is not None:
            return HostInspectResult(
                interaction_id=terminal.interaction_id,
                turn_id=terminal.turn_id,
                turn_status=terminal.terminal_status,
                decision_context_ref=(
                    terminal.decision_context_ref
                    if request.include_decision_context
                    else None
                ),
                situation_ref=terminal.situation_ref,
                expression_ref=terminal.expression_ref,
                projection_ref=(
                    terminal.projection_ref
                    if request.include_projection
                    else None
                ),
                trace=trace_pairs,
                recovery_decision=None,
            )

        recovery = None
        try:
            decision = self._orchestrator.recover(request.interaction_id)
            recovery = str(decision)
        except (RuntimeError, ValueError):
            recovery = None
        turn = self._orchestrator._require_turn()
        return HostInspectResult(
            interaction_id=request.interaction_id,
            turn_id=turn.interaction.turn_id,
            turn_status=_to_turn_status(self._orchestrator.state),
            decision_context_ref=(
                _decision_context_ref(self._orchestrator)
                if request.include_decision_context
                else None
            ),
            situation_ref=_situation_ref(self._orchestrator),
            expression_ref=_expression_ref(self._orchestrator),
            projection_ref=(
                _projection_ref(self._orchestrator)
                if request.include_projection
                else None
            ),
            trace=trace_pairs,
            recovery_decision=recovery,
        )

    def consume_wake(self, wake: WakeSignal) -> HostWakeNotification:
        """HI-1: Smallest typed consumer of proactive wake signals at the Host boundary.

        Authoritatively validates wake lineage and records host admission.
        """
        if not isinstance(wake, WakeSignal):
            raise ValueError("wake must be a WakeSignal")

        # Replay guard check
        if wake.wake_id in self._consumed_wakes:
            prev = self._consumed_wakes[wake.wake_id]
            if prev == wake:
                return HostWakeNotification(
                    wake_id=wake.wake_id,
                    runtime_id=wake.runtime_id,
                    scope=wake.scope,
                    intent_id=wake.intent_id,
                    action_type=wake.action_type,
                    occurred_at=wake.woken_at,
                    eligible=True,
                    intent_version=wake.intent_version,
                    interaction_id=wake.interaction_id,
                    policy_decision_ref=wake.policy_decision_ref,
                    reason="already_consumed",
                )
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:conflicting_wake_payload",
            )

        # 1. Validate runtime_id
        orch_runtime_id = getattr(self._orchestrator, "runtime_id", None) or getattr(
            self._orchestrator, "_runtime_id", None
        )
        if orch_runtime_id and wake.runtime_id != orch_runtime_id:
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:runtime_id_mismatch",
            )

        # 2. Validate against intent lifecycle (FAIL CLOSED)
        components = getattr(self._orchestrator, "cognitive_tick_components", None) or {}
        lifecycle = (
            components.get("lifecycle")
            or components.get("intent_lifecycle")
            or getattr(self._orchestrator, "intent_lifecycle", None)
            or getattr(self._orchestrator, "_intent_lifecycle", None)
        )
        if lifecycle is None or not hasattr(lifecycle, "backend"):
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:intent_authority_unavailable",
            )

        # 3. Validate against action policy (FAIL CLOSED)
        action_policy = (
            components.get("policy")
            or components.get("action_policy")
            or getattr(self._orchestrator, "action_policy", None)
            or getattr(self._orchestrator, "_action_policy", None)
        )
        if action_policy is None or not hasattr(action_policy, "_rules"):
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:policy_authority_unavailable",
            )

        current_intent = None
        try:
            history = lifecycle.backend.history(wake.scope, wake.intent_id)
            if history:
                current_intent = history[-1]
        except Exception:
            current_intent = None

        if current_intent is None:
            exists_other_scope = False
            conn = getattr(lifecycle.backend, "_conn", None)
            if conn is not None:
                try:
                    row = conn.execute(
                        "SELECT 1 FROM intents WHERE intent_id = ? LIMIT 1",
                        (wake.intent_id,),
                    ).fetchone()
                    if row is not None:
                        exists_other_scope = True
                except Exception:
                    pass
            raw_hist = getattr(lifecycle.backend, "_history", None)
            if isinstance(raw_hist, dict):
                for (sc, i_id), _ in raw_hist.items():
                    if i_id == wake.intent_id and sc != wake.scope:
                        exists_other_scope = True
                        break

            reason = (
                "rejected:scope_mismatch" if exists_other_scope else "rejected:unknown_intent_id"
            )
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason=reason,
            )

        # Validate intent status
        if current_intent.status is not IntentStatus.ALLOWED:
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:intent_not_allowed",
            )

        # Validate intent version
        if current_intent.sync.version != wake.intent_version:
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:intent_version_mismatch",
            )

        # Validate action_type
        rule = action_policy._rules.get(current_intent.kind)
        if rule is None:
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:unsupported_intent_action",
            )
        if not getattr(rule, "proactive", False):
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:intent_not_proactive",
            )
        if wake.action_type != rule.action_type:
            return HostWakeNotification(
                wake_id=wake.wake_id,
                runtime_id=wake.runtime_id,
                scope=wake.scope,
                intent_id=wake.intent_id,
                action_type=wake.action_type,
                occurred_at=wake.woken_at,
                eligible=False,
                intent_version=wake.intent_version,
                interaction_id=wake.interaction_id,
                policy_decision_ref=wake.policy_decision_ref,
                reason="rejected:action_type_mismatch",
            )

        # Admitted!
        self._consumed_wakes[wake.wake_id] = wake
        if hasattr(self._orchestrator, "trace") and self._orchestrator.trace is not None:
            self._orchestrator.trace.record(
                wake.interaction_id,
                "host_wake_admitted",
                ref=wake.wake_id,
                outcome=wake.action_type,
                at=wake.woken_at,
            )
        return HostWakeNotification(
            wake_id=wake.wake_id,
            runtime_id=wake.runtime_id,
            scope=wake.scope,
            intent_id=wake.intent_id,
            action_type=wake.action_type,
            occurred_at=wake.woken_at,
            eligible=True,
            intent_version=wake.intent_version,
            interaction_id=wake.interaction_id,
            policy_decision_ref=wake.policy_decision_ref,
            reason="proactive_intent_allowed",
        )

    def _resolve_expression_preparer(
        self,
    ) -> ProactiveContextPreparer | ProactiveExpressionPreparer | None:
        if self._expression_preparer is not None:
            return self._expression_preparer
        direct_ctx: object = getattr(self._orchestrator, "proactive_context_preparer", None)
        if isinstance(
            direct_ctx, (ProactiveContextPreparer, ProactiveExpressionPreparer)
        ):
            return direct_ctx
        direct_expr: object = getattr(self._orchestrator, "proactive_expression_preparer", None)
        if isinstance(
            direct_expr, (ProactiveContextPreparer, ProactiveExpressionPreparer)
        ):
            return direct_expr
        components = getattr(self._orchestrator, "cognitive_tick_components", None)
        if isinstance(components, dict):
            prep: object = components.get("context_preparer") or components.get("expression_preparer")
            if isinstance(prep, (ProactiveContextPreparer, ProactiveExpressionPreparer)):
                return prep
        return None

    def _resolve_inspiration_worker(self) -> object | None:
        components = getattr(self._orchestrator, "cognitive_tick_components", None)
        if isinstance(components, dict):
            return components.get("inspiration_worker")
        return None

    def _release_inspiration(self, wake_id: str) -> None:
        worker = self._resolve_inspiration_worker()
        if worker is not None and hasattr(worker, "release_for_wake"):
            try:
                worker.release_for_wake(wake_id)
            except Exception as exc:
                _logger.warning("release inspiration reservation failed: %s", exc)

    def _consume_inspiration(self, wake_id: str) -> None:
        worker = self._resolve_inspiration_worker()
        if worker is not None and hasattr(worker, "consume_for_wake"):
            try:
                worker.consume_for_wake(wake_id)
            except Exception as exc:
                # Delivery already succeeded. Derived queue cleanup must not
                # retroactively fail the authoritative outbound lifecycle.
                _logger.warning("consume inspiration material failed: %s", exc)

    def _verify_inspiration_before_delivery(self, wake_id: str) -> tuple[bool, str]:
        """Pre-delivery atomic H1 support interlock for wakes carrying an inspiration material."""
        tick_ctx = self._pending_wake_contexts.get(wake_id)
        if not isinstance(tick_ctx, dict) or tick_ctx.get("inspiration_material") is None:
            return True, ""
        worker = self._resolve_inspiration_worker()
        verify_fn = getattr(worker, "verify_for_delivery", None) if worker is not None else None
        if not callable(verify_fn):
            return True, ""
        try:
            res = verify_fn(wake_id)
        except Exception as exc:
            _logger.warning(
                "pre-delivery inspiration H1 verification failed (fail-closed) wake=%s: %s",
                wake_id,
                exc,
            )
            return False, f"inspiration_verify_error:{type(exc).__name__}"
        if isinstance(res, Mapping):
            if res.get("invalidated_by_support") is True or res.get("consumed") is False:
                reason = str(res.get("reason") or "invalidated_by_support")
                return False, reason
        return True, ""

    def _resolve_tick_context(self, wake: WakeSignal) -> dict[str, Any] | None:
        if wake.wake_id in self._pending_wake_contexts:
            return self._pending_wake_contexts[wake.wake_id]
        components = getattr(self._orchestrator, "cognitive_tick_components", None)
        if isinstance(components, dict):
            ticker = components.get("ticker")
            if ticker is not None and hasattr(ticker, "get_pending_wake_context"):
                ctx = ticker.get_pending_wake_context(wake.wake_id)
                if isinstance(ctx, dict):
                    return ctx
        return None

    def begin_proactive_turn(self, wake: WakeSignal) -> HostProactiveTurnResult:
        """HI-1: Admit wake and prepare bounded execution context for external Body."""
        if not isinstance(wake, WakeSignal):
            raise ValueError("wake must be a WakeSignal")

        # Process-local replay check
        if wake.wake_id in self._proactive_turn_results:
            cached = self._proactive_turn_results[wake.wake_id]
            if wake.wake_id in self._consumed_wakes and self._consumed_wakes[wake.wake_id] != wake:
                return HostProactiveTurnResult(
                    wake_id=wake.wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=None,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    reason_codes=("wake_conflict", "conflicting_wake_payload"),
                )
            return replace(
                cached,
                status=HostTurnStatus.ALREADY_PROCESSED,
                outcome=HostStatus.ALREADY_PROCESSED,
            )

        # Admission check
        notification = self.consume_wake(wake)
        if not notification.eligible:
            self._release_inspiration(wake.wake_id)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("wake_rejected", notification.reason),
            )

        # Clear any prior guard admission for this wake_id
        self._guard_admissions.pop(wake.wake_id, None)

        now = wake.woken_at
        if hasattr(self._orchestrator, "trace") and self._orchestrator.trace is not None:
            self._orchestrator.trace.record(
                wake.interaction_id,
                "proactive_body_entry",
                ref=wake.wake_id,
                outcome=wake.action_type,
                at=now,
            )

        preparer = self._resolve_expression_preparer()
        if preparer is None:
            self._release_inspiration(wake.wake_id)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("unwired_expression_preparer",),
            )

        tick_ctx = self._resolve_tick_context(wake)
        if tick_ctx is None:
            self._release_inspiration(wake.wake_id)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("missing_authoritative_wake_context",),
            )

        self._pending_wake_contexts[wake.wake_id] = tick_ctx

        # Soul preparation (compile DecisionContext)
        try:
            exec_ctx = preparer.prepare_context(
                interaction_id=wake.interaction_id,
                intent=tick_ctx["intent"],
                policy_result=tick_ctx["policy_result"],
                situation=tick_ctx["situation"],
                projected=tick_ctx["projected"],
                assessment_trace_ref=tick_ctx.get("assessment_trace_ref", "none"),
                state_rows=tick_ctx["state_rows"],
                persona_ref=tick_ctx.get("persona_ref"),
                now=now,
                accepted_appraisals=tick_ctx.get("accepted_appraisals", ()),
                surface=tick_ctx.get("surface"),
                mode=tick_ctx.get("mode"),
                persona_version=tick_ctx.get("persona_version"),
                persona_content_digest=tick_ctx.get("persona_content_digest"),
                inspiration_material=tick_ctx.get("inspiration_material"),
            )
        except (TypeError, ValueError, RuntimeError) as exc:
            self._release_inspiration(wake.wake_id)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("prepare_context_failed", type(exc).__name__),
            )
        if exec_ctx is None:
            self._release_inspiration(wake.wake_id)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("prepare_context_failed",),
            )

        self._pending_exec_contexts[wake.wake_id] = exec_ctx

        envelope_text = None
        renderer = getattr(self._orchestrator, "context_renderer", None)
        if renderer is not None and hasattr(renderer, "render"):
            try:
                provider_context = renderer.render(exec_ctx.context)
                envelope_text = (
                    getattr(provider_context, "text", None)
                    or str(provider_context)
                )
                if (
                    envelope_text
                    and hasattr(
                        renderer,
                        "verify_provider_information_isolation",
                    )
                ):
                    renderer.verify_provider_information_isolation(
                        envelope_text
                    )
            except (AssertionError, TypeError, ValueError) as exc:
                self._release_inspiration(wake.wake_id)
                self._pending_exec_contexts.pop(
                    wake.wake_id,
                    None,
                )
                self._pending_wake_contexts.pop(
                    wake.wake_id,
                    None,
                )
                return HostProactiveTurnResult(
                    wake_id=wake.wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    reason_codes=(
                        "provider_context_rejected",
                        type(exc).__name__,
                    ),
                )

        bounded = HostDecisionContext(
            intent_summary=f"proactive:{wake.action_type}",
            emotional_state="admitted proactive expression context",
            situation_summary=f"interaction={wake.interaction_id}; wake_id={wake.wake_id}",
            action_taken=wake.action_type,
            next_steps=None,
            provider_envelope_text=envelope_text,
        )

        result = HostProactiveTurnResult(
            wake_id=wake.wake_id,
            interaction_id=wake.interaction_id,
            status=HostTurnStatus.PROCESSING,
            outcome=HostStatus.OK,
            decision_context_ref=exec_ctx.context.context_id,
            expression_ref=None,
            debug_ref=f"debug-{wake.interaction_id}",
            bounded_context=bounded,
            reason_codes=(),
        )
        return result

    def guard_proactive_prose(self, wake_id: str, prose: str) -> HostProactiveTurnResult:
        """HI-1: Guard Body-generated prose against ExpressionGuard before delivery."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("wake_id must be a non-empty string")
        if not isinstance(prose, str):
            raise ValueError("prose must be a string")

        exec_ctx = self._pending_exec_contexts.get(wake_id)
        wake = self._consumed_wakes.get(wake_id)
        if exec_ctx is None or wake is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=f"unknown-{wake_id}",
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake_id}",
                reason_codes=("missing_authoritative_wake_context",),
            )

        preparer = self._resolve_expression_preparer()
        guard = None
        if (
            preparer is not None
            and hasattr(preparer, "_coordinator")
            and hasattr(preparer._coordinator, "_guard")
        ):
            guard = preparer._coordinator._guard
        if guard is None:
            guard = getattr(self._orchestrator, "expression_guard", None)
        if guard is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("guard_unavailable",),
            )

        from mind_runtime.expression.guards import (  # type: ignore[attr-defined]
            ExpressionGuardInput,
        )

        guard_input = ExpressionGuardInput(
            draft_id=f"proactive-{wake_id}",
            decision_context=exec_ctx.context,
            expression=prose,
            attempt=exec_ctx.context.attempt,
        )
        guard_res = guard.guard(guard_input)

        if hasattr(self._orchestrator, "trace") and self._orchestrator.trace is not None:
            self._orchestrator.trace.record(
                wake.interaction_id,
                "expression_guard",
                ref=guard_res.guard_id if hasattr(guard_res, "guard_id") else None,
                outcome=guard_res.disposition.value,
                at=wake.woken_at,
            )

        now = getattr(
            getattr(self._orchestrator, "clock", None), "now", lambda: datetime.now(UTC)
        )()

        if guard_res.disposition is ExpressionDisposition.ACCEPT:
            insp_ok, insp_reason = self._verify_inspiration_before_delivery(wake_id)
            if not insp_ok:
                components = getattr(self._orchestrator, "cognitive_tick_components", None) or {}
                lifecycle = (
                    components.get("lifecycle")
                    or components.get("intent_lifecycle")
                    or getattr(self._orchestrator, "intent_lifecycle", None)
                    or getattr(self._orchestrator, "_intent_lifecycle", None)
                )
                if lifecycle is not None:
                    try:
                        lifecycle.transition(
                            scope=wake.scope,
                            intent_id=wake.intent_id,
                            to_status=IntentStatus.SUPERSEDED,
                            reason_codes=(
                                "inspiration_invalidated_by_support",
                                insp_reason or "invalidated_by_support",
                            ),
                            occurred_at=now,
                            idempotency_key=(
                                f"proactive-insp-invalid-{wake.intent_id}-v{wake.intent_version}"
                            ),
                        )
                    except Exception as exc:
                        _logger.warning(
                            "guard_proactive_prose inspiration invalidation transition failed: %s",
                            exc,
                        )
                self._guard_admissions.pop(wake_id, None)
                self._pending_exec_contexts.pop(wake_id, None)
                self._pending_wake_contexts.pop(wake_id, None)
                ticker = components.get("ticker")
                if ticker is not None and hasattr(ticker, "_pending_wake_contexts"):
                    ticker._pending_wake_contexts.pop(wake_id, None)
                aborted = HostProactiveTurnResult(
                    wake_id=wake.wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.ABORTED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    disposition=ExpressionDisposition.REJECT,
                    would_send=None,
                    reason_codes=(
                        "inspiration_invalidated_by_support",
                        insp_reason or "invalidated_by_support",
                    ),
                )
                self._proactive_turn_results[wake_id] = aborted
                return aborted

            self._guard_admissions[wake_id] = _GuardAdmission(
                disposition=ExpressionDisposition.ACCEPT,
                guard_ref=getattr(guard_res, "guard_id", f"guard-{wake_id}"),
                accepted_at=now,
            )
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.PROCESSING,
                outcome=HostStatus.OK,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=getattr(guard_res, "guard_id", f"guard-{wake_id}"),
                debug_ref=f"debug-{wake.interaction_id}",
                disposition=ExpressionDisposition.ACCEPT,
                would_send=prose,
                reason_codes=(),
            )
        elif guard_res.disposition is ExpressionDisposition.REWRITE:
            self._guard_admissions[wake_id] = _GuardAdmission(
                disposition=ExpressionDisposition.REWRITE,
                guard_ref=getattr(guard_res, "guard_id", f"guard-{wake_id}"),
                accepted_at=now,
            )
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.PROCESSING,
                outcome=HostStatus.DEGRADED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=getattr(guard_res, "guard_id", f"guard-{wake_id}"),
                debug_ref=f"debug-{wake.interaction_id}",
                disposition=ExpressionDisposition.REWRITE,
                would_send=None,
                reason_codes=tuple(guard_res.violations),
            )
        else:
            components = getattr(self._orchestrator, "cognitive_tick_components", None) or {}
            lifecycle = (
                components.get("lifecycle")
                or components.get("intent_lifecycle")
                or getattr(self._orchestrator, "intent_lifecycle", None)
                or getattr(self._orchestrator, "_intent_lifecycle", None)
            )
            if lifecycle is None:
                return HostProactiveTurnResult(
                    wake_id=wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    reason_codes=("intent_authority_unavailable",),
                )
            try:
                lifecycle.transition(
                    scope=wake.scope,
                    intent_id=wake.intent_id,
                    to_status=IntentStatus.SUPERSEDED,
                    reason_codes=("proactive_guard_rejected", *guard_res.violations),
                    occurred_at=now,
                    idempotency_key=f"proactive-reject-{wake.intent_id}-v{wake.intent_version}",
                )
            except Exception as exc:
                _logger.warning("guard_proactive_prose reject transition failed: %s", exc)
                return HostProactiveTurnResult(
                    wake_id=wake.wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    disposition=guard_res.disposition,
                    would_send=None,
                    reason_codes=("reject_transition_failed", str(exc)),
                )

            self._release_inspiration(wake_id)
            self._guard_admissions.pop(wake_id, None)
            self._pending_exec_contexts.pop(wake_id, None)
            self._pending_wake_contexts.pop(wake_id, None)
            ticker = components.get("ticker")
            if ticker is not None and hasattr(ticker, "_pending_wake_contexts"):
                ticker._pending_wake_contexts.pop(wake_id, None)

            result = HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.ABORTED,
                outcome=HostStatus.FAILED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                disposition=guard_res.disposition,
                would_send=None,
                reason_codes=tuple(guard_res.violations),
            )
            self._proactive_turn_results[wake_id] = result
            return result

    def commit_proactive_turn(self, wake_id: str) -> HostProactiveTurnResult:
        """HI-1: Complete proactive turn lifecycle following successful external delivery."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("wake_id must be a non-empty string")

        if wake_id in self._proactive_turn_results:
            cached = self._proactive_turn_results[wake_id]
            if cached.status is HostTurnStatus.COMMITTED:
                return replace(
                    cached,
                    status=HostTurnStatus.ALREADY_PROCESSED,
                    outcome=HostStatus.ALREADY_PROCESSED,
                )

        wake = self._consumed_wakes.get(wake_id)
        if wake is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=f"unknown-{wake_id}",
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake_id}",
                reason_codes=("unknown_wake_id",),
            )

        exec_ctx = self._pending_exec_contexts.get(wake_id)
        if exec_ctx is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("missing_authoritative_wake_context",),
            )

        # Enforce Guard ACCEPT required before commit
        guard_adm = self._guard_admissions.get(wake_id)
        if guard_adm is None or guard_adm.disposition is not ExpressionDisposition.ACCEPT:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("rejected:not_delivery_eligible",),
            )

        components = getattr(self._orchestrator, "cognitive_tick_components", None) or {}
        lifecycle = (
            components.get("lifecycle")
            or components.get("intent_lifecycle")
            or getattr(self._orchestrator, "intent_lifecycle", None)
            or getattr(self._orchestrator, "_intent_lifecycle", None)
        )
        if lifecycle is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("intent_authority_unavailable",),
            )

        # Verify Intent is still in ALLOWED status and version matches wake
        if hasattr(lifecycle, "backend"):
            try:
                history = lifecycle.backend.history(wake.scope, wake.intent_id)
                current_intent = history[-1]
            except Exception as exc:
                return HostProactiveTurnResult(
                    wake_id=wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    reason_codes=("intent_lookup_failed", str(exc)),
                )
            if (
                current_intent.status is not IntentStatus.ALLOWED
                or current_intent.sync.version != wake.intent_version
            ):
                return HostProactiveTurnResult(
                    wake_id=wake_id,
                    interaction_id=wake.interaction_id,
                    status=HostTurnStatus.FAILED,
                    outcome=HostStatus.FAILED,
                    decision_context_ref=exec_ctx.context.context_id,
                    expression_ref=None,
                    debug_ref=f"debug-{wake.interaction_id}",
                    reason_codes=(
                        "intent_not_allowed",
                        f"status={current_intent.status.value}",
                        f"version={current_intent.sync.version}",
                    ),
                )

        now = getattr(
            getattr(self._orchestrator, "clock", None), "now", lambda: datetime.now(UTC)
        )()
        try:
            lifecycle.transition(
                scope=wake.scope,
                intent_id=wake.intent_id,
                to_status=IntentStatus.COMPLETED,
                reason_codes=("proactive_delivery_committed",),
                occurred_at=now,
                idempotency_key=f"proactive-commit-{wake.intent_id}-v{wake.intent_version}",
            )
        except Exception as exc:
            _logger.warning("commit_proactive_turn transition failed: %s", exc)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=exec_ctx.context.context_id,
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("commit_transition_failed", str(exc)),
            )

        self._consume_inspiration(wake_id)
        self._guard_admissions.pop(wake_id, None)
        self._pending_exec_contexts.pop(wake_id, None)
        self._pending_wake_contexts.pop(wake_id, None)
        ticker = components.get("ticker")
        if ticker is not None and hasattr(ticker, "_pending_wake_contexts"):
            ticker._pending_wake_contexts.pop(wake_id, None)

        if hasattr(self._orchestrator, "trace") and self._orchestrator.trace is not None:
            self._orchestrator.trace.record(
                wake.interaction_id,
                "proactive_turn_committed",
                ref=wake.wake_id,
                outcome="completed",
                at=now,
            )

        result = HostProactiveTurnResult(
            wake_id=wake.wake_id,
            interaction_id=wake.interaction_id,
            status=HostTurnStatus.COMMITTED,
            outcome=HostStatus.OK,
            decision_context_ref=exec_ctx.context.context_id,
            expression_ref=None,
            debug_ref=f"debug-{wake.interaction_id}",
            reason_codes=("proactive_delivery_committed",),
        )
        self._proactive_turn_results[wake_id] = result
        return result

    def abort_proactive_turn(self, wake_id: str, reason: str = "") -> HostProactiveTurnResult:
        """HI-1: Abort proactive turn lifecycle on delivery failure."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("wake_id must be a non-empty string")

        if wake_id in self._proactive_turn_results:
            cached = self._proactive_turn_results[wake_id]
            if cached.status in (HostTurnStatus.COMMITTED, HostTurnStatus.ABORTED):
                return replace(
                    cached,
                    status=HostTurnStatus.ALREADY_PROCESSED,
                    outcome=HostStatus.ALREADY_PROCESSED,
                )

        wake = self._consumed_wakes.get(wake_id)
        if wake is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=f"unknown-{wake_id}",
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=None,
                expression_ref=None,
                debug_ref=f"debug-{wake_id}",
                reason_codes=("unknown_wake_id",),
            )

        pending_exec = self._pending_exec_contexts.get(wake_id)

        components = getattr(self._orchestrator, "cognitive_tick_components", None) or {}
        lifecycle = (
            components.get("lifecycle")
            or components.get("intent_lifecycle")
            or getattr(self._orchestrator, "intent_lifecycle", None)
            or getattr(self._orchestrator, "_intent_lifecycle", None)
        )
        if lifecycle is None:
            return HostProactiveTurnResult(
                wake_id=wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=(
                    pending_exec.context.context_id if pending_exec is not None else None
                ),
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("intent_authority_unavailable",),
            )

        now = getattr(
            getattr(self._orchestrator, "clock", None), "now", lambda: datetime.now(UTC)
        )()
        try:
            lifecycle.transition(
                scope=wake.scope,
                intent_id=wake.intent_id,
                to_status=IntentStatus.SUPERSEDED,
                reason_codes=("proactive_delivery_aborted", reason or "host_abort"),
                occurred_at=now,
                idempotency_key=f"proactive-abort-{wake.intent_id}-v{wake.intent_version}",
            )
        except Exception as exc:
            _logger.warning("abort_proactive_turn transition failed: %s", exc)
            return HostProactiveTurnResult(
                wake_id=wake.wake_id,
                interaction_id=wake.interaction_id,
                status=HostTurnStatus.FAILED,
                outcome=HostStatus.FAILED,
                decision_context_ref=(
                    pending_exec.context.context_id if pending_exec is not None else None
                ),
                expression_ref=None,
                debug_ref=f"debug-{wake.interaction_id}",
                reason_codes=("abort_transition_failed", str(exc)),
            )

        self._release_inspiration(wake_id)
        self._guard_admissions.pop(wake_id, None)
        exec_ctx = self._pending_exec_contexts.pop(wake_id, None)
        self._pending_wake_contexts.pop(wake_id, None)
        ticker = components.get("ticker")
        if ticker is not None and hasattr(ticker, "_pending_wake_contexts"):
            ticker._pending_wake_contexts.pop(wake_id, None)

        result = HostProactiveTurnResult(
            wake_id=wake.wake_id,
            interaction_id=wake.interaction_id,
            status=HostTurnStatus.ABORTED,
            outcome=HostStatus.FAILED,
            decision_context_ref=exec_ctx.context.context_id if exec_ctx else None,
            expression_ref=None,
            debug_ref=f"debug-{wake.interaction_id}",
            reason_codes=("proactive_delivery_aborted", reason or "host_abort"),
        )
        self._proactive_turn_results[wake_id] = result
        return result

    # ----- internal: terminal record management -----------------------

    def _record_terminal(self, interaction_id: str, *, committed: bool) -> None:
        """Freeze the current Host identity and result for safe replay."""
        turn = self._orchestrator._require_turn()
        if turn.interaction.interaction_id != interaction_id:
            raise RuntimeError("terminal record interaction does not match current turn")
        request = self._pending_requests.pop(interaction_id, None)
        if request is None:
            raise RuntimeError("terminal record has no bound Host request")
        bounded = _bounded_context(self._orchestrator)
        terminal_status = (
            HostTurnStatus.COMMITTED if committed else HostTurnStatus.ABORTED
        )
        record = _TerminalRecord(
            request=request,
            bounded_context=bounded,
            turn_id=turn.interaction.turn_id,
            terminal_status=terminal_status,
            terminal_at=datetime.now(UTC),
            decision_context_ref=_decision_context_ref(self._orchestrator),
            situation_ref=_situation_ref(self._orchestrator),
            expression_ref=_expression_ref(self._orchestrator),
            projection_ref=_projection_ref(self._orchestrator),
        )
        self._terminal[_replay_key(request)] = record


def _iso(value: datetime) -> str:
    return value.isoformat()
