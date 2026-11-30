"""BodySemanticIRConsumer — deterministic MR proposal parser & in-lease stager.

Consumes Body LLM's trailing `<mr_ir>` proposal, hard-grounds every quote
against the user's raw text, projects bounded `DynamicsEngine` impulses and
longitudinal candidates, and stages them INSIDE the active `TurnOrchestrator`
admission lease before `commit_turn()` atomically persists them.

Zero extra LLM calls. Never writes directly to SQLite and never fabricates
HomeostasisGate decisions.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Protocol

from mind_runtime.semantic_ir.contracts import BodyIRApplicationResult
from mind_runtime.semantic_ir.parser import extract_body_ir, ground_semantic_ir
from mind_runtime.semantic_ir.projector import project_to_durable_units, project_to_impulses


class BodyIRStageTarget(Protocol):
    """In-lease staging contract implemented by TurnOrchestrator."""

    def stage_body_semantic_ir(
        self,
        *,
        interaction_id: str,
        impulses: Sequence[Any],
        longitudinal_proposals: Sequence[Any],
        evidence_id: str,
        now: datetime | None = None,
    ) -> tuple[tuple[tuple[str, float], ...], bool]: ...


class BodySemanticIRConsumer:
    """Extracts, grounds, projects, and stages Body `<mr_ir>` proposals in-lease."""

    def __init__(self, *, orchestrator: BodyIRStageTarget) -> None:
        self._orchestrator = orchestrator

    def apply(
        self,
        *,
        interaction_id: str,
        raw_user_text: str,
        raw_body_response: str,
        occurred_at: datetime | None = None,
    ) -> BodyIRApplicationResult:
        """Extract `<mr_ir>`, hard-ground against user text, and stage into active turn."""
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

        if not impulses and not long_proposals:
            return BodyIRApplicationResult(
                prose=extracted.prose,
                applied=False,
                affect_deltas=(),
                longitudinal_proposals=long_proposals,
                durable_units=durable_units,
                dropped_ungrounded=grounded.dropped_ungrounded,
            )

        now = occurred_at or datetime.now(UTC)
        deltas, slow_accepted = self._orchestrator.stage_body_semantic_ir(
            interaction_id=interaction_id,
            impulses=impulses,
            longitudinal_proposals=long_proposals,
            evidence_id=evidence_id,
            now=now,
        )
        return BodyIRApplicationResult(
            prose=extracted.prose,
            applied=bool(deltas) or slow_accepted,
            affect_deltas=deltas,
            longitudinal_proposals=long_proposals,
            durable_units=durable_units,
            dropped_ungrounded=grounded.dropped_ungrounded,
        )
