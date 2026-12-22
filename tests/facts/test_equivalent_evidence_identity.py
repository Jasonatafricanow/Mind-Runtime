"""Equivalent-evidence identity case for the long-horizon failure suite.

One underlying event can arrive twice as two incoming records with distinct
transport or summary identities. Current contracts identify Evidence by
``(scope, id)`` and provenance by ``(scope, evidence_id)``. ADR-0009 forbids
inferring replay identity from payload text.

This fixture records which fields currently make those records the same or
different. Current contracts do not define an equivalent-event identity, so
this case documents that gap and does not change runtime semantics.
"""

from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

from mind_runtime.contracts import Evidence
from mind_runtime.facts.persistence import SqliteFactBackend
from mind_runtime.facts.ports import FactAdmissionDisposition, FactAdmissionResult
from mind_runtime.facts.service import FactIngestService
from mind_runtime.memory.admission import MemoryAdmissionService
from mind_runtime.memory.store import CanonicalMemoryStore
from tests.golden.fixtures.common import make_evidence, make_scope
from tests.support.fake_clock import FakeClock

NOW = datetime(2026, 8, 20, 21, 0, tzinfo=UTC)
EVENT_TEXT = "the Thursday planning meeting is cancelled"
EVENT_OCCURRED_AT = NOW - timedelta(hours=1)


def make_transport_record() -> Evidence:
    return make_evidence(
        text=EVENT_TEXT,
        evidence_id="evidence-chat-42",
        source_id="chat-message-42",
        source_type="user_message",
        occurred_at=EVENT_OCCURRED_AT,
        received_at=NOW,
    )


def make_summary_record() -> Evidence:
    return make_evidence(
        text=EVENT_TEXT,
        evidence_id="evidence-summary-42",
        source_id="summary-42",
        source_type="typed_event",
        occurred_at=EVENT_OCCURRED_AT,
        received_at=NOW + timedelta(minutes=5),
    )


def admit(
    service: FactIngestService, evidence: Evidence, *, interaction_id: str
) -> FactAdmissionResult:
    return service.admit(
        evidence,
        interaction_id=interaction_id,
        writing_runtime="runtime-1",
        writing_persona_id=None,
    )


def test_equivalent_records_are_distinct_under_current_identity(tmp_path: Path) -> None:
    transport = make_transport_record()
    summary = make_summary_record()

    # Fixture-level sameness: one underlying event, same payload and occurrence.
    assert transport.scope == summary.scope == make_scope()
    assert transport.payload == summary.payload == {"text": EVENT_TEXT}
    assert transport.occurred_at == summary.occurred_at == EVENT_OCCURRED_AT
    assert transport.authority_level == summary.authority_level

    # Current contract identity: distinct transport/summary records differ here.
    assert transport.id != summary.id
    assert transport.source_id != summary.source_id
    assert transport.source_type != summary.source_type
    assert transport.sync.object_id != summary.sync.object_id
    assert transport.sync.idempotency_key != summary.sync.idempotency_key
    assert transport.received_at != summary.received_at

    backend = SqliteFactBackend(tmp_path / "facts.sqlite")
    store = CanonicalMemoryStore(tmp_path / "memory.sqlite")
    admission = MemoryAdmissionService(
        store=store,
        facts=backend,
        clock=FakeClock(NOW),
        origin_runtime_id="runtime-1",
        enabled=True,
    )
    service = FactIngestService(clock=FakeClock(NOW), backend=backend, after_admission=admission)

    first = admit(service, transport, interaction_id="interaction-transport")
    assert first.disposition is FactAdmissionDisposition.NEW
    replay = admit(service, transport, interaction_id="interaction-replay")
    assert replay.disposition is FactAdmissionDisposition.REPLAY
    assert service.evidence.count() == 1
    assert service.observations.count() == 1
    assert len(service.provenance.all()) == 1
    assert len(store.load_all()) == 1

    second = admit(service, summary, interaction_id="interaction-summary")
    assert second.disposition is FactAdmissionDisposition.NEW
    assert first.observation.id != second.observation.id
    assert first.observation.evidence_refs == (transport.id,)
    assert second.observation.evidence_refs == (summary.id,)

    # Provenance stays one-entry-per-(scope, evidence_id); source_id is audit
    # metadata, not the identity key that would collapse equivalent records.
    entries = service.provenance.all()
    assert len(entries) == 2
    assert {entry.evidence_id for entry in entries} == {transport.id, summary.id}
    assert {entry.source_ref for entry in entries} == {transport.source_id, summary.source_id}

    memories = store.load_all()
    assert len(memories) == 2
    assert {memory.content for memory in memories} == {EVENT_TEXT}
    assert {memory.provenance.evidence_refs for memory in memories} == {
        (transport.id,),
        (summary.id,),
    }
    assert {memory.provenance.interaction_id for memory in memories} == {
        "interaction-transport",
        "interaction-summary",
    }

    # Gap: Evidence has no equivalent-event field, and replay identity is
    # (scope, id) plus byte-identical content. Payload equality is not a
    # contract key, so these two records cannot be collapsed safely here.
    evidence_fields = {field.name for field in fields(Evidence)}
    assert evidence_fields == {
        "id",
        "source_type",
        "source_id",
        "authority_level",
        "occurred_at",
        "received_at",
        "payload",
        "scope",
        "origin_runtime_id",
        "authority",
        "sync",
    }
    store.close()
    backend.close()
