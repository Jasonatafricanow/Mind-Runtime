"""TrueSpan v4.3 narrow-contract inspiration queue & background worker (zero lce-core dependency).

Consumes MR-Mem TrueSpan's narrow two-field ``InspirationMaterial(material_id, content)``
contract over HTTP (``HttpTrueSpanInspirationPort``) or in-process TrueSpan service
(``InProcessTrueSpanInspirationPort``).

Architectural invariants:
1. Opportunity != Permission: this module never invokes outbound delivery, never mutates
   canonical ``spans`` / ``semantic_blocks``, and is only polled by ``CognitiveTicker``
   AFTER ``IntentEngine(minimum_initiative)`` + ``DeterministicActionPolicy(ALLOW)``.
2. Fail-soft boundary: all transport / IO failures degrade cleanly to ``None`` so
   ``CognitiveTicker`` and host proactive lifecycles never crash when MR-Mem is unreachable.
3. Dual-rate throttling: default ``tick_refresh_mode == "queue_only"`` performs 0 network
   discovery and 0 LLM calls on routine ``/v1/ticks`` heartbeats; ``throttled_daydream``
   triggers incremental daydream discovery at most once per cooldown window.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote

from mind_runtime.cognition.modes import CognitiveMode
from mind_runtime.contracts import InspirationMaterial, Observation, Scope, ScopeDomain, Situation
from mind_runtime.contracts.historical import HistoricalContextBundle, HistoricalContextItem
from mind_runtime.integrations.mr_mem_core import MrMemClient, _select_truespan_rows
from mind_runtime.integrations.mr_mem_core_history import (
    MR_MEM_ELASTIC_SURFACE_BUDGET,
    _extract_row_kind,
    _extract_row_session_id,
    _normalize_for_dedup,
    _overlaps_recent,
    _parse_row_timestamp,
)
from mind_runtime.memory.retrieval import MemorySurfaceBudget
from mind_runtime.memory.retrieval_composition import _query_text

_logger = logging.getLogger("mind_runtime.integrations.truespan_inspiration")

VALID_TICK_REFRESH_MODES = frozenset({"queue_only", "throttled_daydream"})


@dataclass(frozen=True, slots=True)
class BackgroundInspirationReport:
    """Operability-only result for one bounded background TrueSpan inspiration pass."""

    mode: CognitiveMode
    new_memory_ids: int
    discovered_materials: int
    pending_materials: int
    refreshed: bool = False
    skipped_reason: str | None = None

    @property
    def new_active_sbs(self) -> int:
        return self.new_memory_ids


class TrueSpanInspirationPort(Protocol):
    """Transport-agnostic narrow port to TrueSpan's SQLiteInspirationStore contract."""

    def reserve_next(
        self,
        wake_id: str,
        *,
        lease_ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> InspirationMaterial | None: ...

    def consume_for_wake(
        self,
        wake_id: str,
        *,
        now: datetime | None = None,
    ) -> str | None: ...

    def release_for_wake(self, wake_id: str) -> str | None: ...

    def dismiss(
        self,
        material_id: str,
        *,
        reason: str = "user_dismissed",
    ) -> dict[str, Any]: ...

    def discover_sleep(
        self,
        *,
        mode: str = "daydream",
        now: datetime | None = None,
    ) -> dict[str, Any]: ...


def _parse_narrow_material(raw: Any) -> InspirationMaterial | None:
    if raw is None:
        return None
    if isinstance(raw, InspirationMaterial):
        return raw
    if isinstance(raw, Mapping):
        mat_id = raw.get("material_id")
        content = raw.get("content")
        if (
            isinstance(mat_id, str)
            and mat_id.strip()
            and isinstance(content, str)
            and content.strip()
        ):
            return InspirationMaterial(material_id=mat_id.strip(), content=content.strip())
    return None


def _normalize_consume_detail(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize MR-Mem ``/v1/memory/inspirations/consume`` responses (v0.4.3 + legacy)."""
    mat_raw = raw.get("material_id")
    mat_id = str(mat_raw).strip() if isinstance(mat_raw, str) and mat_raw.strip() else None
    invalidated = bool(raw.get("invalidated_by_support") is True)
    if "consumed" in raw:
        consumed = bool(raw.get("consumed") is True) and not invalidated
    else:
        consumed = (mat_id is not None) and not invalidated
    if invalidated or not consumed:
        mat_id = None
    return {
        "consumed": consumed,
        "valid": bool(raw.get("valid", consumed)) and not invalidated,
        "invalidated_by_support": invalidated,
        "material_id": mat_id,
        "status": str(raw["status"]) if raw.get("status") is not None else None,
        "reason": str(raw.get("reason") or ""),
    }


class HttpTrueSpanInspirationPort:
    """HTTP transport binding over ``MrMemClient`` for TrueSpan inspiration narrow contract."""

    def __init__(self, client: MrMemClient) -> None:
        if not isinstance(client, MrMemClient):
            raise TypeError("client must be a MrMemClient")
        self._client = client

    @property
    def user_id(self) -> str:
        return self._client.user_id

    def reserve_next(
        self,
        wake_id: str,
        *,
        lease_ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> InspirationMaterial | None:
        res = self._client.reserve_inspiration(
            wake_id,
            lease_ttl_minutes=lease_ttl_minutes,
            now=now.astimezone(UTC).isoformat() if now is not None else None,
        )
        return _parse_narrow_material(res.get("material"))

    def consume_for_wake_detail(
        self,
        wake_id: str,
        *,
        now: datetime | None = None,
        as_of: str | None = None,
        verify_only: bool = False,
    ) -> dict[str, Any]:
        res = self._client.consume_inspiration_for_wake(
            wake_id,
            now=now.astimezone(UTC).isoformat() if now is not None else None,
            as_of=as_of,
            verify_only=verify_only,
        )
        return _normalize_consume_detail(res)

    def consume_for_wake(
        self,
        wake_id: str,
        *,
        now: datetime | None = None,
    ) -> str | None:
        detail = self.consume_for_wake_detail(wake_id, now=now, verify_only=False)
        if detail["invalidated_by_support"] or not detail["consumed"]:
            return None
        mat_id = detail["material_id"]
        return str(mat_id).strip() if isinstance(mat_id, str) and mat_id.strip() else None

    def release_for_wake(self, wake_id: str) -> str | None:
        res = self._client.release_inspiration_for_wake(wake_id)
        mat_id = res.get("material_id")
        return str(mat_id).strip() if isinstance(mat_id, str) and mat_id.strip() else None

    def dismiss(
        self,
        material_id: str,
        *,
        reason: str = "user_dismissed",
    ) -> dict[str, Any]:
        return self._client.dismiss_inspiration(material_id, reason=reason)

    def discover_sleep(
        self,
        *,
        mode: str = "daydream",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        del now
        return self._client.truespan_sleep(
            discover_inspirations=True,
            inspiration_mode=mode,
        )


class InProcessTrueSpanInspirationPort:
    """In-process binding over ``TrueSpanV41Service`` or ``TenantTrueSpanPool``."""

    def __init__(self, service: Any, *, user_id: str) -> None:
        if service is None:
            raise ValueError("service is required")
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be a nonempty string")
        self._service = service
        self._user_id = user_id.strip()

    @property
    def user_id(self) -> str:
        return self._user_id

    def reserve_next(
        self,
        wake_id: str,
        *,
        lease_ttl_minutes: int = 30,
        now: datetime | None = None,
    ) -> InspirationMaterial | None:
        payload: dict[str, Any] = {
            "user_id": self._user_id,
            "wake_id": wake_id,
            "lease_ttl_minutes": lease_ttl_minutes,
        }
        if now is not None:
            payload["now"] = now.astimezone(UTC).isoformat()
        res: Mapping[str, Any] = self._service.reserve_inspiration(payload)
        return _parse_narrow_material(res.get("material"))

    def consume_for_wake_detail(
        self,
        wake_id: str,
        *,
        now: datetime | None = None,
        as_of: str | None = None,
        verify_only: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "user_id": self._user_id,
            "wake_id": wake_id,
        }
        if now is not None:
            payload["now"] = now.astimezone(UTC).isoformat()
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        if verify_only:
            payload["verify_only"] = True
        res: Mapping[str, Any] = self._service.consume_inspiration(payload)
        return _normalize_consume_detail(res)

    def consume_for_wake(
        self,
        wake_id: str,
        *,
        now: datetime | None = None,
    ) -> str | None:
        detail = self.consume_for_wake_detail(wake_id, now=now, verify_only=False)
        if detail["invalidated_by_support"] or not detail["consumed"]:
            return None
        mat_id = detail["material_id"]
        return str(mat_id).strip() if isinstance(mat_id, str) and mat_id.strip() else None

    def release_for_wake(self, wake_id: str) -> str | None:
        res: Mapping[str, Any] = self._service.release_inspiration(
            {"user_id": self._user_id, "wake_id": wake_id}
        )
        mat_id = res.get("material_id")
        return str(mat_id).strip() if isinstance(mat_id, str) and mat_id.strip() else None

    def dismiss(
        self,
        material_id: str,
        *,
        reason: str = "user_dismissed",
    ) -> dict[str, Any]:
        res: dict[str, Any] = dict(
            self._service.dismiss_inspiration(
                {
                    "user_id": self._user_id,
                    "material_id": material_id,
                    "reason": reason,
                }
            )
        )
        return res

    def discover_sleep(
        self,
        *,
        mode: str = "daydream",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "user_id": self._user_id,
            "discover_inspirations": True,
            "inspiration_mode": mode,
        }
        if now is not None:
            payload["now"] = now.astimezone(UTC).isoformat()
        res: dict[str, Any] = dict(self._service.sleep(payload))
        return res


class TrueSpanInspirationBackgroundWorker:
    """Fail-soft InspirationMaterialQueue & host lifecycle worker over TrueSpan narrow contract."""

    def __init__(
        self,
        port: TrueSpanInspirationPort,
        *,
        lease_ttl_minutes: int = 30,
        tick_refresh_mode: str = "queue_only",
        daydream_cooldown_minutes: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if (
            isinstance(lease_ttl_minutes, bool)
            or not isinstance(lease_ttl_minutes, int)
            or lease_ttl_minutes < 1
        ):
            raise ValueError("lease_ttl_minutes must be a positive integer")
        mode_norm = (tick_refresh_mode or "queue_only").strip().lower()
        if mode_norm not in VALID_TICK_REFRESH_MODES:
            raise ValueError(
                f"tick_refresh_mode must be one of {sorted(VALID_TICK_REFRESH_MODES)}, "
                f"got {tick_refresh_mode!r}"
            )
        if (
            isinstance(daydream_cooldown_minutes, bool)
            or not isinstance(daydream_cooldown_minutes, int)
            or daydream_cooldown_minutes < 1
        ):
            raise ValueError("daydream_cooldown_minutes must be a positive integer")

        self._port = port
        self._lease_ttl_minutes = lease_ttl_minutes
        self._tick_refresh_mode = mode_norm
        self._daydream_cooldown = timedelta(minutes=daydream_cooldown_minutes)
        self._clock = clock
        self._lock = threading.RLock()
        self._reserved_by_wake: dict[str, str] = {}
        self._last_refresh_at: datetime | None = None

    @classmethod
    def from_http(
        cls,
        client: MrMemClient,
        *,
        lease_ttl_minutes: int = 30,
        tick_refresh_mode: str = "queue_only",
        daydream_cooldown_minutes: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> TrueSpanInspirationBackgroundWorker:
        return cls(
            HttpTrueSpanInspirationPort(client),
            lease_ttl_minutes=lease_ttl_minutes,
            tick_refresh_mode=tick_refresh_mode,
            daydream_cooldown_minutes=daydream_cooldown_minutes,
            clock=clock,
        )

    @classmethod
    def from_in_process(
        cls,
        service: Any,
        *,
        user_id: str,
        lease_ttl_minutes: int = 30,
        tick_refresh_mode: str = "queue_only",
        daydream_cooldown_minutes: int = 60,
        clock: Callable[[], datetime] | None = None,
    ) -> TrueSpanInspirationBackgroundWorker:
        return cls(
            InProcessTrueSpanInspirationPort(service, user_id=user_id),
            lease_ttl_minutes=lease_ttl_minutes,
            tick_refresh_mode=tick_refresh_mode,
            daydream_cooldown_minutes=daydream_cooldown_minutes,
            clock=clock,
        )

    @property
    def tick_refresh_mode(self) -> str:
        return self._tick_refresh_mode

    def _now(self) -> datetime:
        if self._clock is not None:
            current = self._clock()
            if current.tzinfo is not None:
                return current.astimezone(UTC)
            return current.replace(tzinfo=UTC)
        return datetime.now(UTC)

    def get_material_id_for_wake(self, wake_id: str) -> str | None:
        """Read the process-local ``wake_id -> material_id`` snapshot for ledger linkage."""
        with self._lock:
            return self._reserved_by_wake.get(wake_id)

    def reserve_next(self, wake_id: str) -> InspirationMaterial | None:
        """Reserve one pending material for one policy-allowed proactive wake (fail-soft)."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("wake_id must be nonempty")
        clean_wake = wake_id.strip()
        try:
            material = self._port.reserve_next(
                clean_wake,
                lease_ttl_minutes=self._lease_ttl_minutes,
                now=self._now(),
            )
        except Exception as exc:  # noqa: BLE001 — fail-soft queue boundary
            _logger.warning(
                "TrueSpan inspiration reserve_next failed (fail-soft) wake=%s: %s",
                clean_wake,
                exc,
            )
            return None

        with self._lock:
            if material is not None:
                self._reserved_by_wake[clean_wake] = material.material_id
            else:
                self._reserved_by_wake.pop(clean_wake, None)
        return material

    def consume_for_wake_detail(
        self,
        wake_id: str,
        *,
        as_of: str | None = None,
        verify_only: bool = False,
    ) -> dict[str, Any]:
        """Atomically revalidate H1 support (and optionally consume) for ``wake_id``."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            return {
                "consumed": False,
                "valid": False,
                "invalidated_by_support": False,
                "material_id": None,
                "status": None,
                "reason": "empty_wake_id",
            }
        clean_wake = wake_id.strip()
        try:
            detail_fn = getattr(self._port, "consume_for_wake_detail", None)
            if callable(detail_fn):
                raw_detail = detail_fn(
                    clean_wake,
                    now=self._now(),
                    as_of=as_of,
                    verify_only=verify_only,
                )
                detail = _normalize_consume_detail(raw_detail)
            elif verify_only:
                with self._lock:
                    held_id = self._reserved_by_wake.get(clean_wake)
                detail = {
                    "consumed": held_id is not None,
                    "valid": held_id is not None,
                    "invalidated_by_support": False,
                    "material_id": held_id,
                    "status": "RESERVED" if held_id is not None else None,
                    "reason": "" if held_id is not None else "not_found",
                }
            else:
                mat_id = self._port.consume_for_wake(clean_wake, now=self._now())
                detail = {
                    "consumed": mat_id is not None,
                    "valid": mat_id is not None,
                    "invalidated_by_support": False,
                    "material_id": mat_id,
                    "status": "CONSUMED" if mat_id is not None else None,
                    "reason": "" if mat_id is not None else "not_consumed",
                }
        except Exception as exc:  # noqa: BLE001 — fail-soft lifecycle boundary
            _logger.warning(
                "TrueSpan inspiration consume_for_wake_detail failed (fail-soft) wake=%s: %s",
                clean_wake,
                exc,
            )
            return {
                "consumed": False,
                "valid": False,
                "invalidated_by_support": False,
                "material_id": None,
                "status": None,
                "reason": f"error:{type(exc).__name__}",
            }

        if not verify_only or detail["invalidated_by_support"] or not detail["consumed"]:
            with self._lock:
                self._reserved_by_wake.pop(clean_wake, None)
        return detail

    def verify_for_delivery(
        self,
        wake_id: str,
        *,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Pre-delivery atomic H1 support interlock for a RESERVED proactive inspiration."""
        return self.consume_for_wake_detail(wake_id, as_of=as_of, verify_only=True)

    def consume_for_wake(self, wake_id: str) -> str | None:
        """Consume reserved inspiration after atomic H1 support revalidation (fail-soft)."""
        detail = self.consume_for_wake_detail(wake_id, verify_only=False)
        if detail["invalidated_by_support"] or not detail["consumed"]:
            return None
        mat_id = detail["material_id"]
        return str(mat_id).strip() if isinstance(mat_id, str) and mat_id.strip() else None

    def release_for_wake(self, wake_id: str) -> str | None:
        """Release reserved inspiration material on guard REJECT or delivery ABORT (fail-soft)."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            return None
        clean_wake = wake_id.strip()
        try:
            material_id = self._port.release_for_wake(clean_wake)
        except Exception as exc:  # noqa: BLE001 — fail-soft lifecycle boundary
            _logger.warning(
                "TrueSpan inspiration release_for_wake failed (fail-soft) wake=%s: %s",
                clean_wake,
                exc,
            )
            return None

        with self._lock:
            self._reserved_by_wake.pop(clean_wake, None)
        return material_id

    def dismiss_material(
        self,
        material_id: str,
        *,
        reason: str = "user_dismissed",
    ) -> dict[str, Any]:
        """Dismiss an inspiration material (including post-delivery CONSUMED -> DISMISSED)."""
        if not isinstance(material_id, str) or not material_id.strip():
            return {"ok": False, "dismissed": False, "pair_sig": None}
        try:
            return self._port.dismiss(material_id.strip(), reason=reason)
        except Exception as exc:  # noqa: BLE001 — fail-soft dismissal boundary
            _logger.warning(
                "TrueSpan inspiration dismiss failed (fail-soft) material=%s: %s",
                material_id,
                exc,
            )
            return {
                "ok": False,
                "dismissed": False,
                "pair_sig": None,
                "error": type(exc).__name__,
            }

    def refresh(
        self,
        *,
        mode: CognitiveMode,
        now: datetime,
    ) -> BackgroundInspirationReport:
        """Dual-rate throttled background refresh.

        - ``queue_only`` (default): 0 network calls, 0 LLM calls.
        - ``throttled_daydream``: triggers incremental ``daydream`` sleep discovery only when
          cooldown elapsed (fail-soft on transport/runtime failures).
        """
        if mode not in {CognitiveMode.DAYDREAM, CognitiveMode.DREAM}:
            raise ValueError("background inspiration mode must be DAYDREAM or DREAM")
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        now_utc = now.astimezone(UTC)

        if self._tick_refresh_mode == "queue_only":
            return BackgroundInspirationReport(
                mode=mode,
                new_memory_ids=0,
                discovered_materials=0,
                pending_materials=0,
                refreshed=False,
                skipped_reason="queue_only",
            )

        with self._lock:
            if (
                self._last_refresh_at is not None
                and (now_utc - self._last_refresh_at) < self._daydream_cooldown
            ):
                return BackgroundInspirationReport(
                    mode=mode,
                    new_memory_ids=0,
                    discovered_materials=0,
                    pending_materials=0,
                    refreshed=False,
                    skipped_reason="cooldown",
                )

        mode_str = "dream" if mode is CognitiveMode.DREAM else "daydream"
        try:
            raw = self._port.discover_sleep(mode=mode_str, now=now_utc)
        except Exception as exc:  # noqa: BLE001 — fail-soft background refresh
            _logger.warning(
                "TrueSpan inspiration %s refresh failed (fail-soft): %s",
                mode_str,
                exc,
            )
            return BackgroundInspirationReport(
                mode=mode,
                new_memory_ids=0,
                discovered_materials=0,
                pending_materials=0,
                refreshed=False,
                skipped_reason=f"error:{type(exc).__name__}",
            )

        with self._lock:
            self._last_refresh_at = now_utc

        report_obj = raw.get("inspiration_report") if isinstance(raw, Mapping) else None
        report = report_obj if isinstance(report_obj, Mapping) else {}
        return BackgroundInspirationReport(
            mode=mode,
            new_memory_ids=int(report.get("new_active_sbs", 0)),
            discovered_materials=int(report.get("discovered_materials", 0)),
            pending_materials=int(report.get("pending_materials", 0)),
            refreshed=True,
            skipped_reason=None,
        )


class TrueSpanCoreHistory:
    """Fail-soft ``HistoricalContextPort`` over TrueSpan ``/v1/memory/search`` (HTTP or in-proc)."""

    def __init__(
        self,
        *,
        user_id: str,
        client: MrMemClient | None = None,
        in_process_service: Any | None = None,
        budget: MemorySurfaceBudget = MR_MEM_ELASTIC_SURFACE_BUDGET,
        enforce_bitemporal_cutoff: bool = False,
        same_session_recent_window: timedelta | None = None,
        global_recent_window: timedelta | None = None,
        recent_context_provider: Callable[[], tuple[str | None, tuple[str, ...]]] | None = None,
        prefetched_search_provider: Callable[[], Mapping[str, Any] | None] | None = None,
    ) -> None:
        if (client is None) == (in_process_service is None):
            raise ValueError("Specify exactly one of client or in_process_service")
        self._user_id = user_id.strip()
        self._client = client
        self._service = in_process_service
        self._budget = budget
        self._enforce_bitemporal_cutoff = bool(enforce_bitemporal_cutoff)
        self._same_session_recent_window = same_session_recent_window
        self._global_recent_window = global_recent_window
        self._recent_context_provider = recent_context_provider
        self._prefetched_search_provider = prefetched_search_provider
        origin_key = (
            client.base_url.rstrip("/") if client is not None else f"in_process:{self._user_id}"
        )
        origin = hashlib.sha256(origin_key.encode("utf-8")).hexdigest()[:16]
        self._prefix = f"truespan:{origin}:{quote(self._user_id, safe='')}:result:"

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
            scope != Scope(ScopeDomain.USER, user_id=self._user_id)
            or context.scope != scope
            or any(o.scope != scope for o in observations)
        ):
            return None
        text = _query_text(interaction_id, observations)
        if not text.strip() or not self._budget.max_items or not self._budget.max_characters:
            return None
        clock_utc = clock.astimezone(UTC)
        as_of_str = clock_utc.isoformat() if self._enforce_bitemporal_cutoff else None
        current_session_id: str | None = None
        recent_texts: tuple[str, ...] = ()
        if self._recent_context_provider is not None:
            current_session_id, recent_texts = self._recent_context_provider()
        dedup_enabled = bool(
            recent_texts
            or (
                self._same_session_recent_window
                and self._same_session_recent_window > timedelta(0)
            )
            or (self._global_recent_window and self._global_recent_window > timedelta(0))
        )
        recent_norms: tuple[str, ...] = ()
        if dedup_enabled:
            refs = [*recent_texts, text]
            recent_norms = tuple(
                dict.fromkeys(n for n in (_normalize_for_dedup(r) for r in refs) if n)
            )
        prefetched = (
            self._prefetched_search_provider()
            if self._prefetched_search_provider is not None
            else None
        )
        try:
            if isinstance(prefetched, Mapping) and prefetched:
                raw: Mapping[str, Any] = prefetched
            elif self._client is not None:
                raw = self._client.truespan_search(
                    text[:4096],
                    as_of=as_of_str,
                )
            else:
                assert self._service is not None
                payload: dict[str, Any] = {
                    "user_id": self._user_id,
                    "query": text[:4096],
                }
                if as_of_str is not None:
                    payload["as_of"] = as_of_str
                raw = self._service.search(payload)
        except Exception as exc:  # noqa: BLE001 — fail-soft history readout
            _logger.warning("TrueSpanCoreHistory read failed (fail-soft): %s", exc)
            return None

        has_rich_sections = any(
            k in raw
            for k in ("summaries", "standing_blocks", "forget_tombstones", "abstained")
        )
        rows: list[Any]
        if has_rich_sections:
            try:
                rows = _select_truespan_rows(
                    raw,
                    query=text,
                    top_k=min(self._budget.max_items, 100),
                )
            except Exception:  # noqa: BLE001
                raw_data = raw.get("data")
                if not isinstance(raw_data, list):
                    return None
                rows = raw_data
        else:
            raw_data = raw.get("data")
            if not isinstance(raw_data, list):
                return None
            rows = raw_data

        remaining = self._budget.max_characters
        seen: set[str] = set()
        seen_norms: set[str] = set()
        selected: list[HistoricalContextItem] = []
        for rank, row in enumerate(rows):
            if not isinstance(row, Mapping):
                continue
            key = str(row.get("id") or f"item-{rank}").strip()
            content = str(row.get("text") or row.get("content") or "").strip()
            if not key or not content or key in seen or len(content) > remaining:
                continue
            row_kind = _extract_row_kind(row)
            is_pinned = row_kind in {"standing", "forget_tombstone", "macro_overview"}
            if dedup_enabled and not is_pinned:
                row_ts = _parse_row_timestamp(row)
                row_session_id = _extract_row_session_id(row)
                if (
                    self._same_session_recent_window is not None
                    and self._same_session_recent_window > timedelta(0)
                    and current_session_id
                    and row_session_id == current_session_id
                ):
                    if row_ts is not None:
                        age = clock_utc - row_ts
                        if timedelta(0) <= age <= self._same_session_recent_window:
                            continue
                    elif row_kind == "span":
                        continue
                if (
                    self._global_recent_window is not None
                    and self._global_recent_window > timedelta(0)
                    and row_ts is not None
                ):
                    age = clock_utc - row_ts
                    if timedelta(0) <= age <= self._global_recent_window:
                        continue
                cand_norm = _normalize_for_dedup(content)
                if cand_norm and _overlaps_recent(cand_norm, recent_norms):
                    continue
                if cand_norm and cand_norm in seen_norms:
                    continue
                if cand_norm:
                    seen_norms.add(cand_norm)
            locator = self._prefix + quote(key, safe="")
            selected.append(
                HistoricalContextItem(
                    item_id=self._prefix + f"{rank:03d}:" + quote(key, safe=""),
                    scope=scope,
                    external_id=key,
                    kind="memory.mr_mem_projection",
                    proposition=content,
                    source_refs=(locator,),
                    confidence=None,
                    relevance_hint=None,
                )
            )
            seen.add(key)
            remaining -= len(content)
            if len(selected) >= self._budget.max_items:
                break
        if not selected:
            return None
        items = tuple(selected)
        return HistoricalContextBundle(
            bundle_id=f"truespan-history:{interaction_id}",
            scope=scope,
            origin_runtime_id=context.origin_runtime_id,
            episodes=items,
            stable_facts=(),
            relationship_events=(),
            pattern_summaries=(),
            source_refs=tuple(i.source_refs[0] for i in items),
            provider_trace="truespan-search:v43",
        )


__all__ = [
    "VALID_TICK_REFRESH_MODES",
    "BackgroundInspirationReport",
    "HttpTrueSpanInspirationPort",
    "InProcessTrueSpanInspirationPort",
    "TrueSpanCoreHistory",
    "TrueSpanInspirationBackgroundWorker",
    "TrueSpanInspirationPort",
]
