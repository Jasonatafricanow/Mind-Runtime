"""In-process MR-Mem read & direct-write seam for Mind-Runtime (ADR-0036).

Zero-dependency guarantee:
- All ``mr_mem.*`` and ``mr_mem_aml.*`` imports happen lazily inside functions
  or methods so importing ``mind_runtime`` (including ``clean-install`` and
  ``tests`` CI jobs without ``mr-mem`` installed) never raises ``ImportError``.
- Each agent gets its own physically isolated ``agent_dir / "mr_mem_aml"``
  directory backed by ``mr_mem_aml.server.RuntimeHost`` + ``MemoryRuntime``
  with ``policy_profile="production_assistant"``, ``search_mode="path_a"``,
  ``tenant_isolation="per_user"``, and ``line_read={"profile": "elastic"}``.
- Long-term memory receives complete, ``<mr_ir>``-stripped ``{user, assistant}``
  message pairs post-commit after passing ``ExpressionGuard``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation
from mind_runtime.contracts.historical import HistoricalContextBundle, HistoricalContextItem
from mind_runtime.integrations.mr_mem_core_history import MR_MEM_ELASTIC_SURFACE_BUDGET
from mind_runtime.memory.retrieval import MemorySurfaceBudget
from mind_runtime.memory.retrieval_composition import _query_text

_logger = logging.getLogger("mind_runtime.integrations.mr_mem_host_seam")

_IGNORED_META_IDS = frozenset({"meta:no_recorded_evidence"})
_NEW_SECTION_RE = re.compile(r"\nNEW[:：]\n")
_SBS_SECTION_RE = re.compile(r"\nSBS[:：]\n")
_MESSAGE_LINE_RE = re.compile(r"^\[M(\d+)[^\]]*?\s(\S+)\] ?(.*)$")


def is_mr_mem_available() -> bool:
    """Return True iff ``mr_mem_aml.server`` (or legacy host seam) is importable."""
    for module_name in ("mr_mem_aml.server", "mr_mem.integrations.host_seam"):
        try:
            if importlib.util.find_spec(module_name) is not None:
                return True
        except (ImportError, ModuleNotFoundError, ValueError):
            continue
    return False


def _short_tag(raw_id: str) -> str:
    return hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]


def _resolve_tz_minutes(tz_name: str | None = None) -> int:
    """Convert an IANA timezone name (default ``MR_USER_TZ`` / ``Asia/Shanghai``) to UTC offset."""
    raw_env = os.environ.get("MR_USER_TZ", "Asia/Shanghai")
    effective = (tz_name if tz_name is not None else raw_env).strip() or "Asia/Shanghai"
    offset = None
    try:
        offset = datetime.now(ZoneInfo(effective)).utcoffset()
    except Exception:  # noqa: BLE001
        try:
            dateutil_tz = importlib.import_module("dateutil.tz")
            tzinfo = dateutil_tz.gettz(effective)
            if tzinfo is not None:
                offset = datetime.now(tzinfo).utcoffset()
        except Exception:  # noqa: BLE001
            offset = None
    if offset is None:
        return 480 if effective == "Asia/Shanghai" else 0
    minutes = int(round(offset.total_seconds() / 60.0))
    return max(-840, min(840, minutes))


class _TurnClock:
    """Turn-aligned UTC clock passed to ``MemoryRuntime`` for bitemporal consistency."""

    def __init__(self) -> None:
        self._override: datetime | None = None

    def set(self, at: datetime | None) -> None:
        self._override = at.astimezone(UTC) if at is not None else None

    def now(self) -> datetime:
        if self._override is not None:
            return self._override
        return datetime.now(UTC)


class _OfflinePassThroughCompiler:
    """Deterministic zero-network compiler fixture matching ``MR-Mem/scripts/smoke_offline.py``.

    Used only when ``MR_MEM_RUNTIME_CONFIG`` is unset (offline unit tests and CI without
    external model credentials), allowing ``RuntimeHost.add`` -> ``SourceStore`` /
    ``line_read`` -> ``RuntimeHost.search`` -> ``RuntimeHost.purge`` to run end-to-end
    with zero network calls.
    """

    def complete(self, prompt: str) -> str:
        if _SBS_SECTION_RE.search(prompt):
            body = _SBS_SECTION_RE.split(prompt, maxsplit=1)[1]
            opened = len(re.findall(r"^o\d+\b", body, re.M))
            sbs = len(re.findall(r"^s\d+\b", body, re.M))
            start = "o1" if opened else "s1"
            end = f"s{max(sbs, 1)}"
            archive_end = "ARCHIVE_END" in prompt
            stretch: dict[str, Any] = {
                "sbs": f"{start}-{end}",
                "from": None,
                "closed": archive_end,
            }
            if archive_end:
                stretch["summary"] = "offline pass-through stretch summary"
            return json.dumps({"stretches": [stretch], "settles": {}}, ensure_ascii=False)

        parts = _NEW_SECTION_RE.split(prompt, maxsplit=1)
        body = parts[1] if len(parts) > 1 else prompt
        messages = [
            match
            for line in body.split("\n")
            if (match := _MESSAGE_LINE_RE.match(line)) is not None
        ]
        if not messages:
            return "JSON:\n[]\nSTOP: M0"
        sbs_rows = [
            {
                "turns": f"M{m.group(1)}",
                "text": m.group(3),
                "when": "before",
                "status": "confirmed",
                "standing": False,
            }
            for m in messages
        ]
        return (
            "JSON:\n"
            + json.dumps(sbs_rows, ensure_ascii=False)
            + f"\nSTOP: M{messages[-1].group(1)}"
        )


class MrMemInProcessHistory:
    """``HistoricalContextPort`` backed by an in-process ``MrMemInProcessBinding``."""

    def __init__(
        self,
        binding: MrMemInProcessBinding,
        *,
        budget: MemorySurfaceBudget = MR_MEM_ELASTIC_SURFACE_BUDGET,
        enforce_bitemporal_cutoff: bool = False,
    ) -> None:
        self._binding = binding
        self._budget = budget
        self.enforce_bitemporal_cutoff = bool(enforce_bitemporal_cutoff)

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
            limit=min(self._budget.max_items, 100),
            as_of=clock if self.enforce_bitemporal_cutoff else None,
        )
        remaining = self._budget.max_characters
        seen_ids: set[str] = set()
        seen_content: set[str] = set()
        selected: list[HistoricalContextItem] = []

        for rank, row in enumerate(hits):
            if isinstance(row, Mapping):
                raw_id = str(row.get("id", f"hit-{rank}")).strip()
                content = str(row.get("content", "")).strip()
            else:
                raw_id = str(getattr(row, "item_id", f"hit-{rank}")).strip()
                content = str(getattr(row, "content", "")).strip()
            if raw_id in _IGNORED_META_IDS:
                continue
            if (
                not raw_id
                or not content
                or raw_id in seen_ids
                or content in seen_content
                or len(content) > remaining
            ):
                continue
            short_id = _short_tag(raw_id)
            locator = f"mrmem-ip:{self._binding.agent_id}:{short_id}"
            selected.append(
                HistoricalContextItem(
                    item_id=f"mrmem-ip:{rank:03d}:{short_id}",
                    scope=scope,
                    external_id=raw_id,
                    kind="memory.mr_mem_projection",
                    proposition=content,
                    source_refs=(locator,),
                    confidence=None,
                    relevance_hint=None,
                )
            )
            seen_ids.add(raw_id)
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
    """Single-agent in-process ``mr_mem_aml.server.RuntimeHost`` read/write binding."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        agent_id: str,
        user_id: str,
        db_path: Path | str | None = None,
        runtime_config_path: Path | str | None = None,
    ) -> None:
        from mr_mem_aml.compiler import SemanticCompiler
        from mr_mem_aml.config import RuntimeConfig
        from mr_mem_aml.runtime import MemoryRuntime
        from mr_mem_aml.server import RuntimeHost

        if data_dir is not None:
            resolved_dir = Path(data_dir)
        elif db_path is not None:
            candidate = Path(db_path)
            resolved_dir = (
                candidate.parent / "mr_mem_aml"
                if candidate.suffix == ".sqlite"
                else candidate
            )
        else:
            raise ValueError("data_dir is required for MrMemInProcessBinding")

        self.agent_id = agent_id
        self.user_id = user_id
        self.user_scope = Scope(domain=ScopeDomain.USER, user_id=user_id)
        self.data_dir = resolved_dir
        self._clock = _TurnClock()

        tz_minutes = _resolve_tz_minutes()
        cfg_env = os.environ.get("MR_MEM_RUNTIME_CONFIG", "").strip()
        effective_cfg_path = runtime_config_path or (cfg_env if cfg_env else None)

        if effective_cfg_path is not None:
            loaded = RuntimeConfig.load(effective_cfg_path)
            config = dataclasses.replace(
                loaded,
                data_dir=self.data_dir,
                policy_profile="production_assistant",
                search_mode="path_a",
                tenant_isolation="per_user",
                raw_base=True,
                raw_pieces=True,
                line_read=loaded.line_read or {"profile": "elastic"},
                tz_minutes=loaded.tz_minutes if loaded.tz_minutes != 0 else tz_minutes,
            )

            def _build_runtime(tenant_cfg: Any) -> Any:
                return MemoryRuntime(tenant_cfg, clock=self._clock)
        else:
            config = RuntimeConfig(
                data_dir=self.data_dir,
                compiler={"type": "command", "argv": ["unused"]},
                policy_profile="production_assistant",
                search_mode="path_a",
                tenant_isolation="per_user",
                raw_base=True,
                raw_pieces=True,
                line_read={"profile": "elastic"},
                tz_minutes=tz_minutes,
                compile_before_search=False,
                keep_raw_on_compile_failure=True,
            )

            def _build_runtime(tenant_cfg: Any) -> Any:
                return MemoryRuntime(
                    tenant_cfg,
                    compiler=SemanticCompiler(
                        _OfflinePassThroughCompiler(),
                        scene=tenant_cfg.scene,
                        tz_minutes=tenant_cfg.tz_minutes,
                    ),
                    clock=self._clock,
                )

        self._config = config
        self._host = RuntimeHost(_build_runtime, config=config)

    def history_provider(
        self,
        *,
        budget: MemorySurfaceBudget = MR_MEM_ELASTIC_SURFACE_BUDGET,
        enforce_bitemporal_cutoff: bool = False,
    ) -> MrMemInProcessHistory:
        return MrMemInProcessHistory(
            self,
            budget=budget,
            enforce_bitemporal_cutoff=enforce_bitemporal_cutoff,
        )

    def search_as_of(
        self,
        query_text: str,
        *,
        limit: int = 8,
        as_of: datetime | str | None = None,
    ) -> tuple[dict[str, Any], ...]:
        bounded_limit = max(1, min(int(limit), 100))
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query_text[:4096],
            "top_k": bounded_limit,
        }
        if as_of is not None:
            if isinstance(as_of, datetime):
                payload["as_of"] = as_of.astimezone(UTC).isoformat()
            elif isinstance(as_of, str) and as_of.strip():
                payload["as_of"] = as_of.strip()
            else:
                raise ValueError("MR-Mem as_of must be a datetime or nonempty timestamp string")
        result = self._host.search(
            payload,
            "path_a",
            policy_profile="production_assistant",
        )
        data = result.get("data")
        if not isinstance(data, list):
            return ()
        return tuple(row for row in data if isinstance(row, dict))

    def commit_turn_messages(
        self,
        *,
        interaction_id: str,
        session_id: str,
        user_message: str,
        assistant_prose: str,
        occurred_at: datetime,
    ) -> list[dict[str, Any]]:
        """Persist a complete, ``<mr_ir>``-stripped ``{user, assistant}`` turn into MR-Mem."""
        if not user_message.strip() or not assistant_prose.strip():
            return []
        effective_session = session_id.strip() or f"default:{self.agent_id}"
        request_id = f"mr-turn:{self.agent_id}:{interaction_id}"
        occurred_utc = occurred_at.astimezone(UTC)
        ts_ms = int(occurred_utc.timestamp() * 1000)
        messages = [
            {
                "role": "user",
                "content": user_message,
                "timestamp": ts_ms,
            },
            {
                "role": "assistant",
                "content": assistant_prose,
                "timestamp": ts_ms,
            },
        ]
        self._clock.set(occurred_utc)
        try:
            self._host.add(
                {
                    "request_id": request_id,
                    "user_id": self.user_id,
                    "session_id": effective_session,
                    "messages": messages,
                }
            )
        finally:
            self._clock.set(None)
        return [
            {
                "request_id": request_id,
                "session_id": effective_session,
                "record_ids": [f"{request_id}:0", f"{request_id}:1"],
            }
        ]

    def discover(
        self,
        query_text: str,
        *,
        top_k: int = 2,
        as_of: datetime | None = None,
    ) -> dict[str, Any]:
        """Orthogonal V_logic discovery interface (never mixed into routine history readout)."""
        bounded_top_k = max(1, min(int(top_k), 100))
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query_text[:4096],
            "top_k": bounded_top_k,
        }
        if as_of is not None:
            payload["as_of"] = as_of.astimezone(UTC).isoformat()
        result: dict[str, Any] = self._host.discover(payload)
        return result

    def purge(
        self,
        *,
        session_id: str | None = None,
        record_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Six-layer physical cascade erase bound to this agent's user scope."""
        payload: dict[str, Any] = {"user_id": self.user_id}
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("session_id must be a nonempty string")
            payload["session_id"] = session_id.strip()
        if record_ids is not None:
            if not isinstance(record_ids, list) or any(
                not isinstance(r, str) or not r.strip() for r in record_ids
            ):
                raise ValueError("record_ids must be a list of nonempty strings")
            payload["record_ids"] = [r.strip() for r in record_ids]
        result: dict[str, Any] = self._host.purge(payload)
        return result

    def close(self) -> None:
        self._host.close()
