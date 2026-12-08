"""In-process MR-Mem read & direct-write seam for Mind-Runtime (ADR-0036).

Zero-dependency guarantee:
- All ``mr_mem.*`` imports happen lazily inside functions/methods so importing
  ``mind_runtime`` (including ``clean-install`` and ``tests`` CI jobs without
  ``mr-mem`` installed) never raises ``ImportError``.
- Each agent gets its own physically isolated ``agent_dir / "mr_mem.sqlite"``
  bound to its ``facts.sqlite`` via ``SqliteFactsRecordResolver``.
- Authoritative raw text remains in ``facts.sqlite`` under primary key
  ``f"evidence-{interaction_id}"``; ``mr_mem.sqlite`` stores only compiled
  semantic blocks anchored by verified ``SourceRef`` pointers.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation
from mind_runtime.contracts.historical import HistoricalContextBundle, HistoricalContextItem
from mind_runtime.facts.persistence import FactBackend
from mind_runtime.memory.retrieval import DEFAULT_SURFACE_BUDGET, MemorySurfaceBudget
from mind_runtime.memory.retrieval_composition import _query_text
from mind_runtime.semantic_ir.contracts import DurableSemanticUnit

_logger = logging.getLogger("mind_runtime.integrations.mr_mem_host_seam")

_SOURCE_NAMESPACE = "mind-runtime.user-evidence"
_SOURCE_REVISION = "v1"
_COMPILER_VERSION = "mr-semantic-ir-v1"


def is_mr_mem_available() -> bool:
    """Return True iff the paired ``mr_mem.integrations.host_seam`` module is importable."""
    try:
        return importlib.util.find_spec("mr_mem.integrations.host_seam") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _extract_evidence_text(payload: object) -> str | None:
    if isinstance(payload, Mapping):
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            return text
        return None
    if isinstance(payload, str) and payload.strip():
        return payload
    return None


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _short_tag(raw_id: str) -> str:
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]


class _TurnClock:
    """Turn-aligned UTC clock passed to ``HostMemoryEngine``."""

    def __init__(self) -> None:
        self._override: datetime | None = None

    def set(self, at: datetime | None) -> None:
        self._override = at.astimezone(UTC) if at is not None else None

    def now(self) -> datetime:
        if self._override is not None:
            return self._override
        return datetime.now(UTC)


class _InProcessAuthorizer:
    """Fail-closed per-agent ACL authorizer bound to one runtime/user pair."""

    def __init__(self, *, principal_id: str, workspace_id: str, user_id: str) -> None:
        self._principal_id = principal_id
        self._workspace_id = workspace_id
        self._user_id = user_id

    def assert_allowed(
        self, *, principal_id: str, workspace_id: str, user_id: str, action: str
    ) -> None:
        if (
            principal_id != self._principal_id
            or workspace_id != self._workspace_id
            or user_id != self._user_id
            or action not in ("memory.read", "memory.write")
        ):
            raise PermissionError(
                f"unauthorized in-process memory access: principal={principal_id!r} "
                f"workspace={workspace_id!r} user={user_id!r} action={action!r}"
            )


class SqliteFactsRecordResolver:
    """Authoritative ``HostRecordResolver`` over ``facts.sqlite`` user evidence.

    Aligns with ``runtime_adapter.py``'s real primary key ``f"evidence-{interaction_id}"``
    and dictionary payload ``{"text": user_message}`` (with plain ``str`` fallback).
    """

    SOURCE_NAMESPACE = _SOURCE_NAMESPACE

    def __init__(self, fact_backend: FactBackend, *, user_id: str) -> None:
        self._fact_backend = fact_backend
        self._user_id = user_id
        self._user_scope = Scope(domain=ScopeDomain.USER, user_id=user_id)

    @staticmethod
    def evidence_record_id(interaction_id: str) -> str:
        return f"evidence-{interaction_id}"

    def build_source_ref(self, *, interaction_id: str, session_id: str) -> Any | None:
        """Build the authoritative ``SourceRef`` for a committed turn's user evidence."""
        from mr_mem.memory.source import SourceRef

        record_id = self.evidence_record_id(interaction_id)
        pair = self._fact_backend.find_evidence(self._user_scope, record_id)
        if pair is None:
            return None
        evidence, _stored_ix = pair
        text = _extract_evidence_text(evidence.payload)
        if text is None:
            return None
        effective_session = session_id.strip() or interaction_id
        return SourceRef(
            source_namespace=self.SOURCE_NAMESPACE,
            session_id=effective_session,
            record_id=evidence.id,
            occurred_at=evidence.occurred_at.astimezone(UTC),
            revision=_SOURCE_REVISION,
            fingerprint=_sha256_hex(text),
        )

    def current_record_ref(
        self,
        *,
        context: Any,
        source_namespace: str,
        session_id: str,
        record_id: str,
    ) -> Any | None:
        from mr_mem.memory.source import SourceRef

        if (
            source_namespace != self.SOURCE_NAMESPACE
            or getattr(context, "user_id", None) != self._user_id
            or not isinstance(session_id, str)
            or not session_id.strip()
            or not isinstance(record_id, str)
            or not record_id.strip()
        ):
            return None
        pair = self._fact_backend.find_evidence(self._user_scope, record_id)
        if pair is None:
            return None
        evidence, _stored_ix = pair
        text = _extract_evidence_text(evidence.payload)
        if text is None:
            return None
        return SourceRef(
            source_namespace=self.SOURCE_NAMESPACE,
            session_id=session_id,
            record_id=evidence.id,
            occurred_at=evidence.occurred_at.astimezone(UTC),
            revision=_SOURCE_REVISION,
            fingerprint=_sha256_hex(text),
        )

    def render_record(
        self,
        *,
        context: Any,
        source_namespace: str,
        session_id: str,
        record_id: str,
        expected_ref: Any | None = None,
    ) -> str | None:
        current = self.current_record_ref(
            context=context,
            source_namespace=source_namespace,
            session_id=session_id,
            record_id=record_id,
        )
        if current is None:
            return None
        if expected_ref is not None and current != expected_ref:
            return None
        pair = self._fact_backend.find_evidence(self._user_scope, record_id)
        if pair is None:
            return None
        return _extract_evidence_text(pair[0].payload)


class MrMemInProcessHistory:
    """``HistoricalContextPort`` backed by an in-process ``MrMemInProcessBinding``."""

    def __init__(
        self,
        binding: MrMemInProcessBinding,
        *,
        budget: MemorySurfaceBudget = DEFAULT_SURFACE_BUDGET,
    ) -> None:
        self._binding = binding
        self._budget = budget

    def read(
        self,
        *,
        interaction_id: str,
        context: Situation,
        observations: tuple[Observation, ...],
        scope: Scope,
        clock: datetime,
    ) -> HistoricalContextBundle | None:
        if (
            scope != self._binding.user_scope
            or context.scope != scope
            or any(o.scope != scope for o in observations)
        ):
            return None
        query_text = _query_text(interaction_id, observations)
        if (
            not query_text.strip()
            or self._budget.max_items <= 0
            or self._budget.max_characters <= 0
        ):
            return None

        hits = self._binding.search_as_of(
            query_text,
            limit=min(self._budget.max_items * 2, 100),
            as_of=clock,
        )
        remaining = self._budget.max_characters
        seen_content: set[str] = set()
        selected: list[HistoricalContextItem] = []

        for rank, item in enumerate(hits):
            content = str(getattr(item, "content", "")).strip()
            if not content or content in seen_content or len(content) > remaining:
                continue
            raw_id = str(getattr(item, "item_id", f"hit-{rank}"))
            short_id = _short_tag(raw_id)
            locator = f"mrmem-ip:{self._binding.agent_id}:{short_id}"
            selected.append(
                HistoricalContextItem(
                    item_id=f"mrmem-ip:{rank:02d}:{short_id}",
                    scope=scope,
                    external_id=f"mrmem-{short_id}",
                    kind="memory.mr_mem_projection",
                    proposition=content,
                    source_refs=(locator,),
                    confidence=None,
                    relevance_hint=None,
                )
            )
            seen_content.add(content)
            remaining -= len(content)
            if len(selected) >= self._budget.max_items:
                break

        if not selected:
            return None
        items = tuple(selected)
        return HistoricalContextBundle(
            bundle_id=f"mrmem-ip:{interaction_id}",
            scope=scope,
            origin_runtime_id=context.origin_runtime_id,
            episodes=items,
            stable_facts=(),
            relationship_events=(),
            pattern_summaries=(),
            source_refs=tuple(i.source_refs[0] for i in items),
            provider_trace="mr-mem-in-process:path_a",
        )


class MrMemInProcessBinding:
    """Single-agent in-process ``HostMemoryEngine`` read/write binding."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        fact_backend: FactBackend,
        agent_id: str,
        user_id: str,
    ) -> None:
        from mr_mem.integrations.host_seam import HostMemoryEngine
        from mr_mem.integrations.workbench_host import UserContextBinder

        self.agent_id = agent_id
        self.user_id = user_id
        self.user_scope = Scope(domain=ScopeDomain.USER, user_id=user_id)
        self.db_path = Path(db_path)

        self._clock = _TurnClock()
        self._engine = HostMemoryEngine(
            self.db_path,
            origin_runtime_id=agent_id,
            clock=self._clock,
        )
        self._resolver = SqliteFactsRecordResolver(fact_backend, user_id=user_id)
        principal_id = f"mind-runtime:{agent_id}"
        workspace_id = f"agent:{agent_id}"
        self._authorizer = _InProcessAuthorizer(
            principal_id=principal_id,
            workspace_id=workspace_id,
            user_id=user_id,
        )
        binder = UserContextBinder(self._authorizer)
        resolvers = {SqliteFactsRecordResolver.SOURCE_NAMESPACE: self._resolver}
        self._read_session = self._engine.bind_session(
            binder=binder,
            authorizer=self._authorizer,
            resolvers=resolvers,
            authenticated_principal_id=principal_id,
            workspace_id=workspace_id,
            target_user_id=user_id,
            capability="memory.read",
        )
        self._write_session = self._engine.bind_session(
            binder=binder,
            authorizer=self._authorizer,
            resolvers=resolvers,
            authenticated_principal_id=principal_id,
            workspace_id=workspace_id,
            target_user_id=user_id,
            capability="memory.write",
        )

    def history_provider(
        self, *, budget: MemorySurfaceBudget = DEFAULT_SURFACE_BUDGET
    ) -> MrMemInProcessHistory:
        return MrMemInProcessHistory(self, budget=budget)

    def search_as_of(
        self,
        query_text: str,
        *,
        limit: int = 8,
        as_of: datetime | None = None,
    ) -> tuple[Any, ...]:
        bounded_limit = max(1, min(int(limit), 100))
        return tuple(
            self._read_session.search(
                query_text,
                limit=bounded_limit,
                mode="path_a",
                as_of=as_of,
            )
        )

    def _find_active_memory_to_supersede(self, *queries: str) -> str | None:
        from mr_mem.memory.contracts import MemoryLifecycle

        for raw_query in queries:
            query = raw_query.strip()
            if not query:
                continue
            hits = self._read_session.search(query, limit=3, mode="baseline")
            for hit in hits:
                raw_id = str(getattr(hit, "item_id", ""))
                parent_id = getattr(hit, "parent_id", None)
                if raw_id.startswith("memory:"):
                    candidate_id = raw_id.removeprefix("memory:")
                elif isinstance(parent_id, str) and parent_id.startswith("memory:"):
                    candidate_id = parent_id.removeprefix("memory:")
                else:
                    continue
                existing = self._read_session.get_by_id(candidate_id)
                if existing is not None and existing.lifecycle is MemoryLifecycle.ACTIVE:
                    return str(existing.memory_id)
        return None

    def commit_durable_units(
        self,
        *,
        interaction_id: str,
        session_id: str,
        occurred_at: datetime,
        durable_units: Sequence[DurableSemanticUnit],
    ) -> list[dict[str, Any]]:
        """Persist grounded durable units into this agent's ``mr_mem.sqlite`` post-commit."""
        if not durable_units:
            return []

        from mr_mem.integrations.path_a_ingest import CommitSignal, ThreadSignal

        ref = self._resolver.build_source_ref(
            interaction_id=interaction_id,
            session_id=session_id,
        )
        if ref is None:
            _logger.warning(
                "MR-Mem skip direct write: authoritative evidence-%s missing in facts.sqlite",
                interaction_id,
            )
            return []

        receipts: list[dict[str, Any]] = []
        self._clock.set(occurred_at)
        try:
            for unit in durable_units:
                content = unit.summary.strip()
                if not content:
                    continue
                attrs: list[tuple[str, str]] = [("kind", unit.kind)]
                if unit.time_expr is not None and unit.time_expr.strip():
                    attrs.append(("time_expr", unit.time_expr.strip()))

                if unit.action == "admit":
                    commit_sig = (
                        CommitSignal(question=content, summary=content)
                        if unit.kind == "commitment"
                        else None
                    )
                    thread_sig = (
                        ThreadSignal(action="track", question=content, summary=content)
                        if unit.kind == "question"
                        else None
                    )
                    receipt = self._write_session.write(
                        content=content,
                        source_refs=(ref,),
                        compiler_version=_COMPILER_VERSION,
                        attributes=tuple(attrs),
                        thread_signal=thread_sig,
                        commit_signal=commit_sig,
                    )
                    receipts.append(
                        {
                            "memory_id": receipt.memory_id,
                            "action": unit.action,
                            "kind": unit.kind,
                        }
                    )
                elif unit.action == "retract":
                    supersedes_id = self._find_active_memory_to_supersede(
                        content, unit.quote
                    )
                    attrs.append(("action", "retract"))
                    receipt = self._write_session.write(
                        content=content,
                        source_refs=(ref,),
                        compiler_version=_COMPILER_VERSION,
                        attributes=tuple(attrs),
                        supersedes_memory_id=supersedes_id,
                    )
                    entry: dict[str, Any] = {
                        "memory_id": receipt.memory_id,
                        "action": unit.action,
                        "kind": unit.kind,
                    }
                    if supersedes_id is not None:
                        entry["supersedes_memory_id"] = supersedes_id
                    receipts.append(entry)
        finally:
            self._clock.set(None)
        return receipts

    def close(self) -> None:
        self._engine.close()
