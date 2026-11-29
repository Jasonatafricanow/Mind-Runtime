"""BodySemanticIRConsumer — deterministic MR state evolution from Body <mr_ir>.

Consumes Body LLM's trailing `<mr_ir>` proposal, hard-grounds every quote
against the user's raw text, steps `DynamicsEngine` from the latest durable
affect state, and atomically persists updated canonical `RuntimeState` rows.
Zero extra LLM calls.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from mind_runtime.contracts import (
    RuntimeState,
    Scope,
    ScopeDomain,
    SyncFields,
)
from mind_runtime.dynamics.engine import DynamicsEngine
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.homeostasis.contracts import (
    CandidateStateDelta,
    StateUpdateDecision,
    StateUpdateDisposition,
)
from mind_runtime.semantic_ir.contracts import BodyIRApplicationResult, LongitudinalProposal
from mind_runtime.semantic_ir.parser import extract_body_ir, ground_semantic_ir
from mind_runtime.semantic_ir.projector import project_to_durable_units, project_to_impulses
from mind_runtime.slow_plasticity.writer import SlowPlasticityWriter
from mind_runtime.state.persistence import SqliteStateBackend


class BodySemanticIRConsumer:
    """Applies Body LLM's <mr_ir> trailer to MR's fast affect & slow longitudinal planes."""

    def __init__(
        self,
        *,
        persona: PersonaProfile,
        state_backend: SqliteStateBackend,
        runtime_id: str,
        agent_id: str | None = None,
        slow_plasticity_writer: SlowPlasticityWriter | None = None,
    ) -> None:
        self._engine = DynamicsEngine(persona=persona)
        self._state_backend = state_backend
        self._runtime_id = runtime_id
        self._slow_writer = slow_plasticity_writer
        self._agent_scope = Scope(
            domain=ScopeDomain.AGENT,
            agent_id=agent_id or persona.persona_id,
            persona_id=persona.persona_id,
        )

    def _current_affect(
        self,
    ) -> tuple[dict[str, float], dict[str, RuntimeState], datetime | None]:
        baseline = {d.dimension: d.initial_value for d in self._engine.persona.dimensions}
        latest_by_dim: dict[str, RuntimeState] = {}
        latest_ts: datetime | None = None

        for row in self._state_backend.load_states():
            if row.scope != self._agent_scope or row.dimension not in baseline:
                continue
            prev = latest_by_dim.get(row.dimension)
            if prev is None or row.version > prev.version:
                latest_by_dim[row.dimension] = row

        current = dict(baseline)
        for dim, row in latest_by_dim.items():
            if isinstance(row.value, (int, float)) and not isinstance(row.value, bool):
                current[dim] = float(row.value)
            if latest_ts is None or row.updated_at > latest_ts:
                latest_ts = row.updated_at
        return current, latest_by_dim, latest_ts

    def apply(
        self,
        *,
        interaction_id: str,
        raw_user_text: str,
        raw_body_response: str,
        occurred_at: datetime | None = None,
    ) -> BodyIRApplicationResult:
        """Extract `<mr_ir>`, hard-ground against user text, and evolve MR affect."""
        extracted = extract_body_ir(raw_body_response)
        if extracted.ir is None:
            return BodyIRApplicationResult(
                prose=extracted.prose,
                applied=False,
                affect_deltas=(),
                longitudinal_proposals=(),
                durable_units=(),
                parse_error=extracted.parse_error,
            )

        evidence_id = f"ev-{interaction_id}"
        grounded = ground_semantic_ir(
            extracted.ir,
            raw_user_text=raw_user_text,
            evidence_id=evidence_id,
        )
        impulses, long_proposals = project_to_impulses(grounded)
        durable_units = project_to_durable_units(grounded)

        if not impulses:
            return BodyIRApplicationResult(
                prose=extracted.prose,
                applied=False,
                affect_deltas=(),
                longitudinal_proposals=long_proposals,
                durable_units=durable_units,
                dropped_ungrounded=grounded.dropped_ungrounded,
            )

        now = occurred_at or datetime.now(UTC)
        current, latest_by_dim, latest_ts = self._current_affect()
        elapsed = (
            max(timedelta(0), now - latest_ts) if latest_ts is not None else timedelta(0)
        )
        step_result = self._engine.step(
            current=current,
            elapsed=elapsed,
            impulses=impulses,
        )
        proposed = dict(step_result.proposed)

        deltas: list[tuple[str, float]] = []
        to_save: list[RuntimeState] = []
        for dim, new_val in proposed.items():
            old_val = current.get(dim, 0.0)
            delta = round(new_val - old_val, 4)
            if abs(delta) <= 1e-6:
                continue
            prev = latest_by_dim.get(dim)
            next_version = (prev.version + 1) if prev is not None else 1
            state_id = f"sir:{dim}:{interaction_id}:v{next_version}"
            deltas.append((dim, delta))
            to_save.append(
                RuntimeState(
                    state_id=state_id,
                    scope=self._agent_scope,
                    dimension=dim,
                    value=round(new_val, 6),
                    status="active",
                    valid_from=now,
                    valid_until=None,
                    relevant_until=None,
                    last_observed_at=now,
                    evidence_refs=(evidence_id,),
                    transition_refs=(),
                    updated_at=now,
                    origin_runtime_id=self._runtime_id,
                    version=next_version,
                    sync=SyncFields(
                        scope=self._agent_scope,
                        origin_runtime_id=self._runtime_id,
                        object_id=state_id,
                        version=next_version,
                        idempotency_key=f"sir:{self._runtime_id}:{interaction_id}:{dim}",
                    ),
                )
            )

        if to_save:
            with self._state_backend.transaction():
                for row in to_save:
                    self._state_backend.save_state(row)

        slow_flushed = self._apply_longitudinal(long_proposals, now=now)

        return BodyIRApplicationResult(
            prose=extracted.prose,
            applied=bool(to_save) or slow_flushed,
            affect_deltas=tuple(deltas),
            longitudinal_proposals=long_proposals,
            durable_units=durable_units,
            dropped_ungrounded=grounded.dropped_ungrounded,
        )

    def _apply_longitudinal(
        self,
        proposals: tuple[LongitudinalProposal, ...],
        *,
        now: datetime,
    ) -> bool:
        """Persist qualifying longitudinal proposals via SlowPlasticityWriter (ADR-0017)."""
        if not proposals or self._slow_writer is None:
            return False
        accepted_any = False
        for idx, prop in enumerate(proposals):
            salience = 0.85 if ":high:" in prop.reason else 0.70
            candidate = CandidateStateDelta(
                target_dimension=prop.dimension,
                proposed_value=prop.proposed_value,
                scope=self._agent_scope,
                evidence_refs=(prop.evidence_id,),
                salience=salience,
                confidence=0.90,
                source_event_ref=f"semantic_ir:{prop.evidence_id}:long{idx}",
                observed_at=now,
            )
            decision = StateUpdateDecision(
                candidate=candidate,
                prior_value=None,
                decision=StateUpdateDisposition.SLOW_ACCEPT,
                reason_code=f"semantic_ir:{prop.reason}",
                decided_at=now,
            )
            if self._slow_writer.accept(decision, target_scope=self._agent_scope) is not None:
                accepted_any = True
        if not accepted_any:
            return False
        flushed = self._slow_writer.flush(self._agent_scope)
        return bool(flushed)
