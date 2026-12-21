"""Canonical `/v1/agents/{agent_id}/memory/*` HTTP gateway routes and payloads."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from mind_runtime.host.memory_watermark import (
    NormalizedFlushTurn,
    clean_dialogue_text,
    content_fingerprint,
    parse_timestamp_utc,
)
from mind_runtime.integrations.mr_mem_core import (
    MrMemUnavailable,
    _select_truespan_rows,
)
from mind_runtime.integrations.truespan_inline_adapter import (
    CompactedSpanWindow,
    ExplicitMemoryEntry,
    build_explicit_write_payload,
)

if TYPE_CHECKING:
    from mind_runtime.host.http_server import MultiAgentRuntimePool, _AgentSlot

_logger = logging.getLogger("mind_runtime.host.http_server")


def _require_aware_utc(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(
            status_code=400, detail=f"{field_name} must include timezone info"
        )
    return value.astimezone(UTC)


class MemoryPurgePayload(BaseModel):
    session_id: str | None = None
    record_ids: list[str] | None = None


class ExplicitMemoryItemPayload(BaseModel):
    summary: str = Field(default="", max_length=2000)
    text: str = Field(default="", max_length=2000)
    standing: bool = False
    kind: str = Field(default="", max_length=64)
    facets: list[str] = Field(default_factory=list)
    occurred_at_hint: str | None = Field(default=None, max_length=32)
    source_message: str | None = Field(default=None, max_length=4000)
    action: Literal["new", "updates", "contradicts", "forgets"] = "new"
    target_id: str | None = Field(default=None, max_length=32)


class MemoryWritePayload(BaseModel):
    """Canonical host explicit-write payload (replaces `mr_mem_write` / `<memory>` writes)."""

    session_id: str = Field(default="default", max_length=128)
    request_id: str | None = Field(default=None, max_length=128)
    message_id: str | None = Field(default=None, max_length=128)
    occurred_at: datetime | None = None
    source: str = Field(default="explicit_write", max_length=64)
    compile_profile: str | None = Field(default=None, max_length=32)
    summary: str | None = Field(default=None, max_length=2000)
    text: str | None = Field(default=None, max_length=2000)
    standing: bool = False
    kind: str = Field(default="", max_length=64)
    facets: list[str] = Field(default_factory=list)
    occurred_at_hint: str | None = Field(default=None, max_length=32)
    source_message: str | None = Field(default=None, max_length=4000)
    action: Literal["new", "updates", "contradicts", "forgets"] = "new"
    target_id: str | None = Field(default=None, max_length=32)
    items: list[ExplicitMemoryItemPayload] = Field(default_factory=list)


class MemoryCompactFlushPayload(BaseModel):
    """Canonical incremental pre-compaction flush payload with MR-maintained watermarks."""

    session_id: str = Field(default="default", min_length=1, max_length=128)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    keep_recent_turns: int = Field(default=0, ge=0, le=200)
    defer_compile: bool = True
    compile_profile: str | None = Field(default=None, max_length=32)
    request_id: str | None = Field(default=None, max_length=128)
    register_compacted_window: bool = True


class MemorySearchPayload(BaseModel):
    """Canonical semantic / bitemporal / time-window search exit via Mind-Runtime."""

    query: str = Field(default="", max_length=4096)
    top_k: int = Field(default=6, ge=1, le=100)
    preset: str = Field(default="v4.1_interactive", max_length=64)
    as_of: str | None = Field(default=None, max_length=64)
    time_from: str | None = Field(default=None, max_length=64)
    time_to: str | None = Field(default=None, max_length=64)
    include_spans: bool = True
    include_noop: bool = False
    include_standing: bool = True
    overview_mode: Literal["auto", "always", "off"] | None = None
    filter_session_id: str | None = Field(default=None, max_length=128)
    decision_mode: Literal["off", "uncertain", "always"] | None = None


class MemorySessionSearchPayload(BaseModel):
    """Canonical verbatim raw-span session search exit via Mind-Runtime."""

    query: str = Field(default="", max_length=1024)
    match_mode: Literal["hybrid", "literal", "regex"] = "hybrid"
    session_id: str | None = Field(default=None, max_length=128)
    time_from: str | None = Field(default=None, max_length=64)
    time_to: str | None = Field(default=None, max_length=64)
    msg_from: str | int | None = None
    msg_to: str | int | None = None
    recent_turns: int | None = Field(default=None, ge=1, le=200)
    context_turns: int = Field(default=1, ge=0, le=3)
    roles: list[str] | None = None
    as_of: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=12, ge=1, le=100)
    max_chars: int = Field(default=8000, ge=200, le=64000)


class MemorySleepPayload(BaseModel):
    """Canonical TrueSpan sleep consolidation & inspiration discovery exit via Mind-Runtime."""

    as_of: str | None = Field(default=None, max_length=64)
    auto_wire_high_conf_after: bool = False
    discover_inspirations: bool = False
    inspiration_mode: Literal["daydream", "dream"] = "dream"


def register_agent_memory_routes(
    app: FastAPI,
    *,
    pool: MultiAgentRuntimePool,
    _check_auth: Callable[..., None],
    _resolve_slot: Callable[[str], _AgentSlot],
    flush_memory_sync_outbox: Callable[..., dict[str, Any]],
) -> None:
    """Mount all `/v1/agents/{agent_id}/memory/*` endpoints onto `app`."""
    @app.post("/v1/agents/{agent_id}/memory/purge")
    def purge_agent_memory(
        agent_id: str,
        payload: MemoryPurgePayload | None = None,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="memory.admin", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        session_id = payload.session_id if payload is not None else None
        record_ids = payload.record_ids if payload is not None else None

        def _do_purge() -> tuple[int, dict[str, Any]]:
            try:
                if slot.mr_mem_binding is not None:
                    res = slot.mr_mem_binding.purge(
                        session_id=session_id,
                        record_ids=record_ids,
                    )
                    if record_ids is None:
                        slot.memory_watermark_store.clear_session(session_id)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "memory_mode": pool.memory_mode,
                        **res,
                    }
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.purge(
                        session_id=session_id,
                        record_ids=record_ids,
                    )
                    if record_ids is None:
                        slot.memory_watermark_store.clear_session(session_id)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "memory_mode": pool.memory_mode,
                        **res,
                    }
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except MrMemUnavailable as exc:
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_purge)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "purge_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/write")
    def write_agent_memory(
        agent_id: str,
        payload: MemoryWritePayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical explicit memory write exit (replaces direct host `mr_mem_write`/`<memory>`)."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        effective_at = (
            _require_aware_utc(payload.occurred_at, "occurred_at")
            if payload.occurred_at is not None
            else datetime.now(UTC)
        )
        entries: list[ExplicitMemoryEntry] = []
        if payload.items:
            for item in payload.items:
                item_text = (item.summary or item.text or "").strip()
                if not item_text:
                    continue
                entries.append(
                    ExplicitMemoryEntry(
                        text=item_text,
                        standing=item.standing,
                        kind=item.kind,
                        facets=tuple(item.facets),
                        occurred_at_hint=item.occurred_at_hint,
                        source_message=item.source_message,
                        action=item.action,
                        target_id=item.target_id,
                    )
                )
        else:
            single_text = (payload.summary or payload.text or "").strip()
            if single_text:
                entries.append(
                    ExplicitMemoryEntry(
                        text=single_text,
                        standing=payload.standing,
                        kind=payload.kind,
                        facets=tuple(payload.facets),
                        occurred_at_hint=payload.occurred_at_hint,
                        source_message=payload.source_message,
                        action=payload.action,
                        target_id=payload.target_id,
                    )
                )
        if not entries:
            raise HTTPException(
                status_code=400,
                detail="explicit memory write requires nonempty summary/text or items",
            )

        slot = _resolve_slot(agent_id)
        eff_session = payload.session_id.strip() or f"default:{slot.agent_id}"
        eff_profile = (
            payload.compile_profile.strip()
            if isinstance(payload.compile_profile, str) and payload.compile_profile.strip()
            else pool._mr_mem_compile_profile
        )

        def _do_write() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    receipt = slot.truespan_inline_engine.write_explicit(
                        entries=entries,
                        session_id=eff_session,
                        request_id=payload.request_id,
                        occurred_at=effective_at,
                        compile_profile=eff_profile,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": receipt.session_id,
                        "request_id": receipt.request_id,
                        "source": payload.source,
                        "status": receipt.status,
                        "written_count": receipt.written_count,
                        "admission_path": receipt.admission_path,
                        "compiler_used": receipt.compiler_used,
                        "compiler_llm_calls": receipt.compiler_llm_calls,
                        "idempotent_hit": receipt.idempotent_hit,
                        "window_id": receipt.window_id,
                        "window_sha256": receipt.window_sha256,
                        "touched_ids": list(receipt.touched_ids),
                        "repaired_block_ids": list(receipt.repaired_block_ids),
                    }
                if slot.mr_mem_client is not None:
                    messages, inline_proposal = build_explicit_write_payload(
                        entries,
                        session_id=eff_session,
                        occurred_at=effective_at,
                    )
                    canonical = json.dumps(
                        {
                            "user_id": slot.mr_mem_client.user_id,
                            "session_id": eff_session,
                            "messages": messages,
                            "inline_proposal": inline_proposal,
                        },
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                    eff_req_id = (
                        payload.request_id.strip()
                        if isinstance(payload.request_id, str) and payload.request_id.strip()
                        else f"mr-write:{slot.agent_id}:{win_sha[:24]}"
                    )
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        res = slot.mr_mem_client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=messages,
                            inline_proposal=inline_proposal,
                            compile_profile=eff_profile,
                            source_kind="user_authored",
                            window_sha256=win_sha,
                        )
                        return 200, {
                            "ok": True,
                            "agent_id": slot.agent_id,
                            "session_id": eff_session,
                            "request_id": eff_req_id,
                            "source": payload.source,
                            "status": str(res.get("status") or "committed"),
                            "written_count": len(messages),
                            "admission_path": str(res.get("admission_path") or "compiler_fallback"),
                            "compiler_used": str(res.get("compiler_used") or ""),
                            "compiler_llm_calls": int(res.get("compiler_llm_calls") or 0),
                            "idempotent_hit": bool(res.get("idempotent_hit")),
                            "window_id": str(res.get("window_id") or ""),
                            "window_sha256": str(res.get("window_sha256") or win_sha),
                            "touched_ids": [str(x) for x in (res.get("touched_ids") or ())],
                            "repaired_block_ids": [
                                str(x) for x in (res.get("repaired_block_ids") or ())
                            ],
                        }
                    ts_ms = int(effective_at.timestamp() * 1000)
                    legacy_msgs = [
                        {
                            "role": "user",
                            "content": str(m["content"]),
                            "timestamp": ts_ms + i,
                        }
                        for i, m in enumerate(messages)
                    ]
                    slot.mr_mem_client.add(
                        request_id=eff_req_id,
                        session_id=eff_session,
                        messages=legacy_msgs,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "request_id": eff_req_id,
                        "source": payload.source,
                        "status": "committed",
                        "written_count": len(legacy_msgs),
                        "admission_path": "legacy_add",
                        "compiler_used": "legacy",
                        "compiler_llm_calls": 0,
                        "idempotent_hit": False,
                        "window_id": "",
                        "window_sha256": win_sha,
                        "touched_ids": [],
                        "repaired_block_ids": [],
                    }
                if slot.mr_mem_binding is not None:
                    combined = "\n".join(e.text for e in entries)
                    eff_req_id = (
                        payload.request_id.strip()
                        if isinstance(payload.request_id, str) and payload.request_id.strip()
                        else f"mr-write:{slot.agent_id}:{uuid.uuid4().hex[:16]}"
                    )
                    receipts = slot.mr_mem_binding.commit_turn_messages(
                        interaction_id=eff_req_id,
                        session_id=eff_session,
                        user_message=combined,
                        assistant_prose=combined,
                        occurred_at=effective_at,
                    )
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "request_id": eff_req_id,
                        "source": payload.source,
                        "status": "committed",
                        "written_count": len(entries),
                        "admission_path": "in_process_binding",
                        "compiler_used": "in_process",
                        "compiler_llm_calls": 0,
                        "idempotent_hit": False,
                        "window_id": "",
                        "window_sha256": "",
                        "touched_ids": [],
                        "receipts": receipts,
                    }
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_write)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "memory_write_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/compact-flush")
    def compact_flush_agent_memory(
        agent_id: str,
        payload: MemoryCompactFlushPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical incremental pre-compaction flush with durable MR-maintained watermarks."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        eff_session = payload.session_id.strip() or f"default:{slot.agent_id}"
        eff_profile = (
            payload.compile_profile.strip()
            if isinstance(payload.compile_profile, str) and payload.compile_profile.strip()
            else pool._mr_mem_compile_profile
        )

        def _do_compact_flush() -> tuple[int, dict[str, Any]]:
            memory_enabled = (
                slot.truespan_inline_engine is not None
                or slot.mr_mem_client is not None
                or slot.mr_mem_binding is not None
            )
            if not memory_enabled:
                return 503, {
                    "ok": False,
                    "deferred": True,
                    "reason": "mr_mem_disabled",
                    "detail": "mr_mem_disabled",
                }

            raw_list = [m for m in payload.messages if isinstance(m, Mapping)]
            keep_n = int(payload.keep_recent_turns)
            if keep_n > 0:
                if len(raw_list) <= keep_n:
                    wm = slot.memory_watermark_store.get_watermark(eff_session)
                    return 200, {
                        "ok": True,
                        "agent_id": slot.agent_id,
                        "session_id": eff_session,
                        "status": "below_hot_tail_floor",
                        "flushed_count": 0,
                        "skipped_count": 0,
                        "kept_tail_count": len(raw_list),
                        "deferred_compile": bool(payload.defer_compile),
                        "watermark": wm,
                    }
                to_consider = raw_list[:-keep_n]
            else:
                to_consider = raw_list

            candidates: list[NormalizedFlushTurn] = []
            for m in to_consider:
                role = str(m.get("role") or "").strip().lower()
                if role not in {"user", "assistant", "system", "tool"}:
                    continue
                content = clean_dialogue_text(m.get("content"))
                if not content or "[COMPACTED_SPAN_WINDOW" in content:
                    continue
                ts_iso, ts_epoch = parse_timestamp_utc(
                    m.get("timestamp") or m.get("createdAt") or m.get("occurred_at")
                )
                raw_mid = m.get("message_id") or m.get("id") or ""
                msg_id = str(raw_mid).strip() if raw_mid is not None else ""
                raw_seq = m.get("seq")
                seq_val = (
                    int(raw_seq)
                    if isinstance(raw_seq, int) and not isinstance(raw_seq, bool)
                    else None
                )
                speaker = str(
                    m.get("speaker") or ("User" if role == "user" else "Assistant")
                ).strip()
                candidates.append(
                    NormalizedFlushTurn(
                        role=role,
                        speaker=speaker,
                        content=content,
                        content_sha256=content_fingerprint(role, content),
                        timestamp_iso=ts_iso,
                        timestamp_epoch=ts_epoch,
                        message_id=msg_id,
                        seq=seq_val,
                    )
                )

            if not candidates:
                wm = slot.memory_watermark_store.get_watermark(eff_session)
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": eff_session,
                    "status": "empty",
                    "flushed_count": 0,
                    "skipped_count": 0,
                    "deferred_compile": bool(payload.defer_compile),
                    "watermark": wm,
                }

            unseen, skipped_count = slot.memory_watermark_store.filter_unflushed(
                eff_session, candidates
            )
            if not unseen:
                wm = slot.memory_watermark_store.get_watermark(eff_session)
                t_from = candidates[0].timestamp_iso or (
                    str(wm["last_flushed_timestamp"]) if wm else ""
                )
                t_to = candidates[-1].timestamp_iso or (
                    str(wm["last_flushed_timestamp"]) if wm else ""
                )
                m_from = str(wm["last_msg_from"]) if wm else ""
                m_to = str(wm["last_msg_to"]) if wm else ""
                header = (
                    CompactedSpanWindow(
                        session_id=eff_session,
                        time_from=t_from,
                        time_to=t_to,
                        msg_from=m_from,
                        msg_to=m_to,
                        window_id=str(wm["last_window_id"]) if wm else "",
                        window_sha256=str(wm["last_window_sha256"]) if wm else "",
                    ).format_header()
                    if (t_from or t_to or m_from or m_to)
                    else ""
                )
                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": eff_session,
                    "status": "noop_up_to_date",
                    "flushed_count": 0,
                    "skipped_count": skipped_count,
                    "deferred_compile": bool(payload.defer_compile),
                    "window_id": str(wm["last_window_id"]) if wm else "",
                    "window_sha256": str(wm["last_window_sha256"]) if wm else "",
                    "msg_range": [m_from, m_to] if (m_from or m_to) else [],
                    "time_range": [t_from, t_to] if (t_from or t_to) else [],
                    "compacted_window_header": header,
                    "watermark": wm,
                }

            base_now = datetime.now(UTC)
            mr_messages: list[dict[str, Any]] = []
            hydrated_unseen: list[NormalizedFlushTurn] = []
            for idx, turn in enumerate(unseen):
                fb_dt = base_now + timedelta(seconds=idx)
                fb_iso = fb_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                eff_iso = turn.timestamp_iso or fb_iso
                eff_ep = turn.timestamp_epoch if turn.timestamp_epoch > 0.0 else fb_dt.timestamp()
                mr_messages.append(
                    turn.to_mr_mem_message(session_id=eff_session, fallback_iso=fb_iso)
                )
                hydrated_unseen.append(
                    NormalizedFlushTurn(
                        role=turn.role,
                        speaker=turn.speaker,
                        content=turn.content,
                        content_sha256=turn.content_sha256,
                        timestamp_iso=eff_iso,
                        timestamp_epoch=eff_ep,
                        message_id=turn.message_id,
                        seq=turn.seq,
                    )
                )

            bound_user_id = (
                slot.truespan_inline_engine.user_id
                if slot.truespan_inline_engine is not None
                else (
                    slot.mr_mem_client.user_id
                    if slot.mr_mem_client is not None
                    else slot.user_scope.user_id
                )
            )
            canonical = json.dumps(
                {
                    "user_id": bound_user_id,
                    "session_id": eff_session,
                    "messages": mr_messages,
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            eff_req_id = (
                payload.request_id.strip()
                if isinstance(payload.request_id, str) and payload.request_id.strip()
                else f"mr-compact-flush:{slot.agent_id}:{win_sha[:24]}"
            )

            try:
                add_res: Mapping[str, Any]
                if slot.truespan_inline_engine is not None:
                    if slot.truespan_inline_engine._client is not None:
                        add_res = slot.truespan_inline_engine._client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                            compile_profile=eff_profile,
                            window_sha256=win_sha,
                            defer_compile=bool(payload.defer_compile),
                        )
                    else:
                        assert slot.truespan_inline_engine._service is not None
                        inproc_payload: dict[str, Any] = {
                            "request_id": eff_req_id,
                            "user_id": slot.truespan_inline_engine.user_id,
                            "session_id": eff_session,
                            "messages": mr_messages,
                            "window_sha256": win_sha,
                            "defer_compile": bool(payload.defer_compile),
                        }
                        if eff_profile is not None:
                            inproc_payload["compile_profile"] = eff_profile
                        add_res = slot.truespan_inline_engine._service.add(inproc_payload)
                elif slot.mr_mem_client is not None:
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        add_res = slot.mr_mem_client.truespan_add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                            compile_profile=eff_profile,
                            window_sha256=win_sha,
                            defer_compile=bool(payload.defer_compile),
                        )
                    else:
                        add_res = slot.mr_mem_client.add(
                            request_id=eff_req_id,
                            session_id=eff_session,
                            messages=mr_messages,
                        )
                else:
                    assert slot.mr_mem_binding is not None
                    combined_u = "\n".join(
                        t.content for t in hydrated_unseen if t.role == "user"
                    ) or hydrated_unseen[0].content
                    combined_a = "\n".join(
                        t.content for t in hydrated_unseen if t.role == "assistant"
                    ) or hydrated_unseen[-1].content
                    slot.mr_mem_binding.commit_turn_messages(
                        interaction_id=eff_req_id,
                        session_id=eff_session,
                        user_message=combined_u,
                        assistant_prose=combined_a,
                        occurred_at=base_now,
                    )
                    add_res = {"status": "committed", "window_id": eff_req_id}

                raw_status = str(add_res.get("status") or "")
                if raw_status and raw_status not in {"committed", "duplicate_replayed"}:
                    raise RuntimeError(f"unexpected MR-Mem add status: {raw_status!r}")
            except Exception as exc:  # noqa: BLE001 — fail-closed barrier never advances watermark
                _logger.warning(
                    "MR compact-flush barrier deferred agent=%s session=%s err=%s",
                    slot.agent_id,
                    eff_session,
                    exc,
                )
                return 503, {
                    "ok": False,
                    "deferred": True,
                    "reason": "mr_mem_flush_failed",
                    "detail": {
                        "ok": False,
                        "deferred": True,
                        "reason": "mr_mem_flush_failed",
                        "error": str(exc),
                    },
                }

            window_id = str(add_res.get("window_id") or "")
            raw_mr = add_res.get("msg_range")
            msg_from = ""
            msg_to = ""
            if isinstance(raw_mr, (list, tuple)) and len(raw_mr) == 2:
                msg_from = str(raw_mr[0] or "")
                msg_to = str(raw_mr[1] or "")
            if not msg_from or not msg_to:
                msg_from = "M1"
                msg_to = f"M{len(hydrated_unseen)}"
            time_from = hydrated_unseen[0].timestamp_iso
            time_to = hydrated_unseen[-1].timestamp_iso

            wm = slot.memory_watermark_store.record_flushed(
                session_id=eff_session,
                turns=hydrated_unseen,
                source="compact_flush",
                window_id=window_id,
                window_sha256=win_sha,
                msg_from=msg_from,
                msg_to=msg_to,
            )

            compacted_win = CompactedSpanWindow(
                session_id=eff_session,
                time_from=time_from,
                time_to=time_to,
                msg_from=msg_from,
                msg_to=msg_to,
                window_id=window_id,
                window_sha256=win_sha,
            )
            if slot.truespan_inline_engine is not None:
                seen_set = slot.truespan_inline_engine._committed_turn_keys.setdefault(
                    eff_session, set()
                )
                for t in hydrated_unseen:
                    seen_set.add(t.content_sha256[:24])
                if payload.register_compacted_window:
                    slot.truespan_inline_engine.register_compacted_window(
                        eff_session, compacted_win
                    )

            return 200, {
                "ok": True,
                "agent_id": slot.agent_id,
                "session_id": eff_session,
                "request_id": eff_req_id,
                "status": "flushed",
                "mr_mem_status": str(add_res.get("status") or "committed"),
                "flushed_count": len(hydrated_unseen),
                "skipped_count": skipped_count,
                "deferred_compile": bool(add_res.get("deferred_compile", payload.defer_compile)),
                "compile_status": str(add_res.get("compile_status") or ""),
                "compiler_llm_calls": int(add_res.get("compiler_llm_calls") or 0),
                "window_id": window_id,
                "window_sha256": str(add_res.get("window_sha256") or win_sha),
                "span_ids": [str(s) for s in (add_res.get("span_ids") or ())],
                "msg_range": [msg_from, msg_to],
                "time_range": [time_from, time_to],
                "compacted_window_header": compacted_win.format_header(),
                "watermark": wm,
            }

        code, body = slot.run(_do_compact_flush)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "compact_flush_failed")
            )
        return body

    @app.get("/v1/agents/{agent_id}/memory/watermarks")
    def get_agent_memory_watermarks(
        agent_id: str,
        session_id: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Inspect persisted per-session MR-Mem flush watermarks for an agent."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)

        def _do_get() -> dict[str, Any]:
            if session_id is not None and session_id.strip():
                wm = slot.memory_watermark_store.get_watermark(session_id.strip())
                return {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "session_id": session_id.strip(),
                    "watermark": wm,
                }
            return {
                "ok": True,
                "agent_id": slot.agent_id,
                "watermarks": slot.memory_watermark_store.list_watermarks(),
            }

        return slot.run(_do_get)

    @app.post("/v1/agents/{agent_id}/memory/search")
    def search_agent_memory(
        agent_id: str,
        payload: MemorySearchPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical semantic, bitemporal, and time-window memory search exit via MR."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        eff_dm = payload.decision_mode or pool._mr_mem_decision_mode

        def _do_search() -> tuple[int, dict[str, Any]]:
            try:
                raw: Mapping[str, Any]
                if slot.truespan_inline_engine is not None:
                    if slot.truespan_inline_engine._client is not None:
                        raw = slot.truespan_inline_engine._client.truespan_search(
                            payload.query,
                            preset=payload.preset,
                            as_of=payload.as_of,
                            include_spans=payload.include_spans,
                            include_noop=payload.include_noop,
                            time_from=payload.time_from,
                            time_to=payload.time_to,
                            filter_session_id=payload.filter_session_id,
                            overview_mode=payload.overview_mode,
                            include_standing=payload.include_standing,
                            decision_mode=eff_dm,
                        )
                    else:
                        assert slot.truespan_inline_engine._service is not None
                        spayload: dict[str, Any] = {
                            "user_id": slot.truespan_inline_engine.user_id,
                            "query": payload.query.strip(),
                            "preset": payload.preset,
                            "decision_mode": eff_dm,
                        }
                        if not payload.include_spans:
                            spayload["include_spans"] = False
                        if payload.include_noop:
                            spayload["include_noop"] = True
                        if not payload.include_standing:
                            spayload["include_standing"] = False
                        if payload.time_from:
                            spayload["time_from"] = payload.time_from.strip()
                        if payload.time_to:
                            spayload["time_to"] = payload.time_to.strip()
                        if payload.filter_session_id:
                            spayload["filter_session_id"] = payload.filter_session_id.strip()
                        if payload.overview_mode:
                            spayload["overview_mode"] = payload.overview_mode
                        if payload.as_of:
                            spayload["as_of"] = payload.as_of.strip()
                        raw = slot.truespan_inline_engine._service.search(spayload)
                elif slot.mr_mem_client is not None:
                    if slot.mr_mem_client.api_mode == "truespan_v41":
                        raw = slot.mr_mem_client.truespan_search(
                            payload.query,
                            preset=payload.preset,
                            as_of=payload.as_of,
                            include_spans=payload.include_spans,
                            include_noop=payload.include_noop,
                            time_from=payload.time_from,
                            time_to=payload.time_to,
                            filter_session_id=payload.filter_session_id,
                            overview_mode=payload.overview_mode,
                            include_standing=payload.include_standing,
                            decision_mode=eff_dm,
                        )
                    else:
                        raw = slot.mr_mem_client.search(
                            payload.query,
                            top_k=payload.top_k,
                            as_of=payload.as_of,
                        )
                else:
                    return 503, {"detail": "mr_mem_disabled"}

                if raw.get("retrieval_mode") == "time_window" and isinstance(
                    raw.get("spans"), list
                ):
                    tombstones = [
                        {
                            "id": f"forget:{ft.get('global_id', '')}",
                            "kind": "forget_tombstone",
                            "content": str(ft.get("text") or "").strip(),
                            "text": str(ft.get("text") or "").strip(),
                            "occurred_at": ft.get("timestamp"),
                        }
                        for ft in (raw.get("forget_tombstones") or ())
                        if isinstance(ft, Mapping) and str(ft.get("text") or "").strip()
                    ]
                    if raw.get("abstained") is True:
                        items: list[dict[str, Any]] = tombstones
                    else:
                        span_items = [
                            {
                                "id": f"span:{sp.get('span_id', '')}",
                                "kind": "span",
                                "speaker": sp.get("speaker") or sp.get("role") or "",
                                "content": str(sp.get("full_text") or "").strip(),
                                "text": str(sp.get("full_text") or "").strip(),
                                "occurred_at": sp.get("timestamp"),
                                **(
                                    {"is_noop": sp["is_noop"]}
                                    if isinstance(sp.get("is_noop"), bool)
                                    else {}
                                ),
                            }
                            for sp in raw["spans"][: max(payload.top_k, 80)]
                            if isinstance(sp, Mapping) and str(sp.get("full_text") or "").strip()
                        ]
                        items = [*tombstones, *span_items]
                elif any(
                    k in raw
                    for k in ("summaries", "standing_blocks", "forget_tombstones", "abstained")
                ):
                    items = _select_truespan_rows(
                        raw,
                        query=payload.query,
                        top_k=payload.top_k,
                    )
                else:
                    raw_data = raw.get("data")
                    items = (
                        [dict(r) for r in raw_data[: payload.top_k] if isinstance(r, Mapping)]
                        if isinstance(raw_data, list)
                        else []
                    )

                return 200, {
                    "ok": True,
                    "agent_id": slot.agent_id,
                    "memory_mode": pool.memory_mode,
                    "engine_mode": str(raw.get("engine_mode") or pool._mr_mem_api_mode),
                    "retrieval_mode": str(raw.get("retrieval_mode") or "standard"),
                    "abstained": bool(raw.get("abstained", False)),
                    "items": items,
                    "standing_blocks": list(raw.get("standing_blocks") or ()),
                    "forget_tombstones": list(raw.get("forget_tombstones") or ()),
                    "macro_overview": raw.get("macro_overview"),
                    "summaries": list(raw.get("summaries") or ()),
                    "spans": list(raw.get("spans") or ()),
                    "conflict_pairs": list(raw.get("conflict_pairs") or ()),
                }
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_search)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "memory_search_failed")
            )
        return body

    @app.post("/v1/agents/{agent_id}/memory/session-search")
    def session_search_agent_memory(
        agent_id: str,
        payload: MemorySessionSearchPayload,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical verbatim raw-span session search exit forwarding to MR-Mem."""
        _check_auth(authorization, required_capability="chat", agent_id=agent_id)
        slot = _resolve_slot(agent_id)

        def _do_session_search() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    res = slot.truespan_inline_engine.session_search(
                        query=payload.query,
                        match_mode=payload.match_mode,
                        session_id=payload.session_id,
                        time_from=payload.time_from,
                        time_to=payload.time_to,
                        msg_from=payload.msg_from,
                        msg_to=payload.msg_to,
                        recent_turns=payload.recent_turns,
                        context_turns=payload.context_turns,
                        roles=payload.roles,
                        as_of=payload.as_of,
                        limit=payload.limit,
                        max_chars=payload.max_chars,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.truespan_session_search(
                        query=payload.query,
                        match_mode=payload.match_mode,
                        session_id=payload.session_id,
                        time_from=payload.time_from,
                        time_to=payload.time_to,
                        msg_from=payload.msg_from,
                        msg_to=payload.msg_to,
                        recent_turns=payload.recent_turns,
                        context_turns=payload.context_turns,
                        roles=payload.roles,
                        as_of=payload.as_of,
                        limit=payload.limit,
                        max_chars=payload.max_chars,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_session_search)
        if code != 200:
            raise HTTPException(
                status_code=code, detail=body.get("detail", "session_search_failed")
            )
        return body

    @app.post("/v1/agents/{agent_id}/memory/sleep")
    def sleep_agent_memory(
        agent_id: str,
        payload: MemorySleepPayload | None = None,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Canonical TrueSpan sleep consolidation & inspiration discovery exit via MR."""
        _check_auth(authorization, required_capability="proactive", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        req = payload or MemorySleepPayload()

        def _do_sleep() -> tuple[int, dict[str, Any]]:
            try:
                if slot.truespan_inline_engine is not None:
                    res = slot.truespan_inline_engine.sleep(
                        as_of=req.as_of,
                        auto_wire_high_conf_after=req.auto_wire_high_conf_after,
                        discover_inspirations=req.discover_inspirations,
                        inspiration_mode=req.inspiration_mode,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                if slot.mr_mem_client is not None:
                    res = slot.mr_mem_client.truespan_sleep(
                        as_of=req.as_of,
                        auto_wire_high_conf_after=req.auto_wire_high_conf_after,
                        discover_inspirations=req.discover_inspirations,
                        inspiration_mode=req.inspiration_mode,
                    )
                    return 200, {"ok": True, "agent_id": slot.agent_id, **res}
                return 503, {"detail": "mr_mem_disabled"}
            except ValueError as exc:
                return 400, {"detail": str(exc)}
            except Exception as exc:  # noqa: BLE001
                return 503, {"detail": str(exc)}

        code, body = slot.run(_do_sleep)
        if code != 200:
            raise HTTPException(status_code=code, detail=body.get("detail", "memory_sleep_failed"))
        return body

    @app.post("/v1/agents/{agent_id}/memory/sync")
    def sync_agent_memory(
        agent_id: str,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _check_auth(authorization, required_capability="memory.admin", agent_id=agent_id)
        slot = _resolve_slot(agent_id)
        result = slot.run(
            lambda: flush_memory_sync_outbox(slot, limit=100, ignore_schedule=True)
        )
        return {"ok": True, "agent_id": slot.agent_id, **result}
