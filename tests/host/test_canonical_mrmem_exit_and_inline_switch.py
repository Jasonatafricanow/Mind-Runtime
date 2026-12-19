"""Paired real MR-Mem E2E + contract tests for canonical MR-Mem exits & inline compile switch.

Verifies:
1. `MR_TRUESPAN_INSPIRATION_ENABLED=1` activates `TrueSpanInlineMemoryEngine` (zero-LLM
   `<mr_mem_proposal>` fast path) and `TrueSpanInspirationBackgroundWorker` (sleep/inspiration).
2. Canonical explicit write (`POST /v1/agents/{id}/memory/write`) replaces direct host
   `mr_mem_write` and `<memory>` writes with zero external LLM calls (`compiler_llm_calls == 0`).
3. Canonical incremental pre-compaction flush (`POST /v1/agents/{id}/memory/compact-flush`)
   enforces durable SQLite watermarks across turns, sliding windows, and process restarts,
   forwards `defer_compile=True` to MR-Mem, fails closed without advancing watermark on error,
   and registers `[COMPACTED_SPAN_WINDOW]` for automatic warm-layer recall.
4. Canonical read/session-search/sleep exits (`/memory/search`, `/memory/session-search`,
   `/memory/sleep`, `/memory/watermarks`) enforce per-agent isolation & scoped capabilities.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.host.memory_watermark import (
    MemoryWatermarkStore,
    NormalizedFlushTurn,
    content_fingerprint,
)

pytest.importorskip("mr_mem_aml.server")
pytest.importorskip("mr_mem_aml.truespan.tenant_pool")


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from mind_runtime import binding_registry_composition as brc
    from mind_runtime import runtime_binding as rb

    home = tmp_path / "_home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    for key in [k for k in os.environ if k.startswith("MR_")]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(rb, "DEFAULT_PRODUCTION_ROOT", home / ".hermes" / "profiles" / "xiyue")
    monkeypatch.setattr(rb, "DEFAULT_LAB_ROOT", home / ".mind-runtime" / "lab")
    monkeypatch.setattr(brc, "DEFAULT_PRODUCTION_REGISTRY_ROOT", home / ".mr" / "reg")
    monkeypatch.setattr(brc, "DEFAULT_LAB_REGISTRY_ROOT", home / ".mr" / "lab-reg")


@contextmanager
def _live_zero_llm_mrmem_server(
    tmp_path: Path,
    *,
    forbid_deferred_compile: bool = True,
) -> Iterator[tuple[str, Any, list[str]]]:
    """Spin up a real MR-Mem TrueSpan HTTP server with zero paid LLM calls."""
    from mr_mem_aml.server import _Server, make_handler
    from mr_mem_aml.truespan.runtime_modes import local_ngram_encode
    from mr_mem_aml.truespan.security import PrincipalAuthPolicy
    from mr_mem_aml.truespan.tenant_pool import TenantTrueSpanPool

    llm_calls: list[str] = []

    def _forbid_paid_llm(prompt: str) -> str:
        llm_calls.append(prompt[:80])
        raise AssertionError("paid_api: forbidden — external compiler LLM must not be called")

    pool = TenantTrueSpanPool(
        data_dir=tmp_path / "mrmem_data",
        tenant_isolation="per_user",
        compile_profile="companion",
        encode_fn=lambda texts: local_ngram_encode(texts, dim=256),
        compile_fn=_forbid_paid_llm if forbid_deferred_compile else None,
        enable_audit=True,
    )
    auth = PrincipalAuthPolicy(host="127.0.0.1")
    server = _Server(
        ("127.0.0.1", 0),
        make_handler(None, None, truespan_service=pool, auth_policy=auth),
    )
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        yield base_url, pool, llm_calls
    finally:
        server.shutdown()
        server.server_close()
        pool.close()


def test_env_switch_activates_inline_engine_and_zero_llm_turn_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """MR_TRUESPAN_INSPIRATION_ENABLED=1 activates inline engine, worker, and 0-LLM turns."""
    monkeypatch.setenv("MR_TRUESPAN_INSPIRATION_ENABLED", "1")
    with _live_zero_llm_mrmem_server(
        tmp_path, forbid_deferred_compile=False
    ) as (base_url, _ts_pool, llm_calls):
        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="jason",
            mr_mem_url=base_url,
            mr_mem_api_mode="truespan_v41",
            mr_mem_compile_profile="companion",
        )
        try:
            client = TestClient(create_app(pool))

            h = client.get("/health").json()
            assert h["truespan_inspiration_enabled"] is True
            assert h["mr_mem_api_mode"] == "truespan_v41"
            assert h["mr_mem_decision_mode"] == "off"

            pc = client.get("/v1/prompt-contract").json()
            assert pc["truespan_inline_enabled"] is True

            beg = client.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue",
                    "session_id": "tg-main",
                    "message": "记住我以后晚上九点后不喝含咖啡因的饮料。",
                    "occurred_at": "2026-12-19T02:00:00+00:00",
                },
            )
            assert beg.status_code == 200
            bdata = beg.json()
            assert bdata["ok"] is True
            assert "<mr_mem_proposal>" in bdata["truespan_proposal_instruction"]
            assert bdata["truespan_proposal_static_prefix"]
            assert "truespan_proposal_dynamic_tail" in bdata

            slot = pool.get_slot("xiyue")
            assert slot.truespan_inline_engine is not None
            assert slot.truespan_inline_engine.compile_profile == "companion"
            assert slot.truespan_inspiration_worker is not None

            st = client.get("/v1/agents/xiyue/status").json()
            assert st["truespan_inline_active"] is True
            assert st["truespan_inspiration_active"] is True

            raw_reply = (
                "好呀，记在心里啦，晚上睡前给你换温水或花茶。\n"
                '<mr_mem_proposal>{"v":1,"items":[{"action":"new","anchors":["user"],'
                '"text":"用户习惯晚上睡前不喝含咖啡因饮料","standing":true,'
                '"facets":["生活习惯"]}]}</mr_mem_proposal>'
            )
            com = client.post(
                "/v1/turns/commit",
                json={
                    "agent_id": "xiyue",
                    "interaction_id": bdata["interaction_id"],
                    "raw_body_response": raw_reply,
                },
            )
            assert com.status_code == 200
            cdata = com.json()
            assert cdata["ok"] is True
            assert "<mr_mem_proposal>" not in cdata["prose"]
            assert cdata["memory_sync_status"] == "synced"
            assert len(cdata["memory_receipts"]) == 1
            rcpt = cdata["memory_receipts"][0]
            assert rcpt["admission_path"] in (
                "body_inline_zero_llm",
                "body_inline_repaired_zero_llm",
            )
            assert rcpt["compiler_llm_calls"] == 0
            assert rcpt["proposal_present"] is True
            assert llm_calls == []

            # Canonical sleep exit preserves TrueSpan consolidation & inspiration linkage
            slp = client.post(
                "/v1/agents/xiyue/memory/sleep",
                json={"auto_wire_high_conf_after": False, "discover_inspirations": False},
            )
            assert slp.status_code == 200
            assert slp.json()["ok"] is True
            assert llm_calls == []
        finally:
            pool.close()


def test_canonical_explicit_write_and_search_zero_llm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """POST /memory/write handles mr_mem_write & <memory> batches with 0 external LLM calls."""
    monkeypatch.setenv("MR_TRUESPAN_INSPIRATION_ENABLED", "1")
    with _live_zero_llm_mrmem_server(
        tmp_path, forbid_deferred_compile=False
    ) as (base_url, _ts_pool, llm_calls):
        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="jason",
            mr_mem_url=base_url,
            mr_mem_api_mode="truespan_v41",
            mr_mem_compile_profile="companion",
        )
        try:
            client = TestClient(create_app(pool))

            # 1) Single-item shorthand (replaces mr_mem_write tool)
            w1 = client.post(
                "/v1/agents/xiyue/memory/write",
                json={
                    "session_id": "tg-main",
                    "source": "mr_mem_write",
                    "summary": "用户对海鲜贝类过敏，点餐时需要主动避开贝类",
                    "standing": True,
                    "facets": ["饮食禁忌"],
                    "source_message": "记一下我对贝类海鲜过敏，以后点餐帮我避开。",
                    "occurred_at": "2026-12-19T02:10:00+00:00",
                },
            )
            assert w1.status_code == 200
            d1 = w1.json()
            assert d1["ok"] is True
            assert d1["written_count"] == 1
            assert d1["compiler_llm_calls"] == 0
            assert d1["admission_path"] in (
                "body_inline_zero_llm",
                "body_inline_repaired_zero_llm",
            )
            assert len(d1["touched_ids"]) >= 1

            # Idempotent retry produces duplicate_replayed with 0 LLM calls
            w1_dup = client.post(
                "/v1/agents/xiyue/memory/write",
                json={
                    "session_id": "tg-main",
                    "source": "mr_mem_write",
                    "request_id": d1["request_id"],
                    "summary": "用户对海鲜贝类过敏，点餐时需要主动避开贝类",
                    "standing": True,
                    "facets": ["饮食禁忌"],
                    "source_message": "记一下我对贝类海鲜过敏，以后点餐帮我避开。",
                    "occurred_at": "2026-12-19T02:10:00+00:00",
                },
            )
            assert w1_dup.status_code == 200
            assert w1_dup.json()["idempotent_hit"] is True

            # 2) Multi-item batch (replaces <memory> block)
            w2 = client.post(
                "/v1/agents/xiyue/memory/write",
                json={
                    "session_id": "tg-main",
                    "source": "memory_tag",
                    "occurred_at": "2026-12-19T02:15:00+00:00",
                    "items": [
                        {
                            "summary": "用户计划周末去杭州西湖骑行放松",
                            "kind": "event",
                            "facets": ["出行计划"],
                        },
                        {
                            "summary": "用户偏好偏淡少糖的桂花乌龙茶",
                            "kind": "long_term",
                            "facets": ["饮食偏好"],
                        },
                    ],
                },
            )
            assert w2.status_code == 200
            d2 = w2.json()
            assert d2["ok"] is True
            assert d2["written_count"] == 2
            assert d2["compiler_llm_calls"] == 0
            assert d2["admission_path"] in (
                "body_inline_zero_llm",
                "body_inline_repaired_zero_llm",
            )
            assert llm_calls == []

            # 3) Empty write rejected with HTTP 400
            w_bad = client.post(
                "/v1/agents/xiyue/memory/write",
                json={"session_id": "tg-main", "summary": "   "},
            )
            assert w_bad.status_code == 400

            # 4) Canonical search exit retrieves newly written standing + episodic memories
            sr = client.post(
                "/v1/agents/xiyue/memory/search",
                json={"query": "海鲜过敏 西湖骑行", "top_k": 6},
            )
            assert sr.status_code == 200
            sdata = sr.json()
            assert sdata["ok"] is True
            joined = "\n".join(str(it.get("content") or "") for it in sdata["items"])
            assert "贝类" in joined
            assert "西湖骑行" in joined
            assert llm_calls == []
        finally:
            pool.close()


def test_incremental_compact_flush_watermark_restart_and_session_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """compact-flush enforces durable watermarks across turns, sliding windows, and restarts."""
    monkeypatch.setenv("MR_TRUESPAN_INSPIRATION_ENABLED", "1")
    storage_root = tmp_path / "mr_agents"

    with _live_zero_llm_mrmem_server(
        tmp_path, forbid_deferred_compile=False
    ) as (base_url, _ts_pool, llm_calls):
        pool1 = MultiAgentRuntimePool(
            storage_root=storage_root,
            default_user_id="jason",
            mr_mem_url=base_url,
            mr_mem_api_mode="truespan_v41",
            mr_mem_compile_profile="companion",
        )
        try:
            client1 = TestClient(create_app(pool1))

            # Turn 1 committed through normal /v1/turns/begin -> /v1/turns/commit
            t1_user = "先记录一个参数 --wal-sync=fast，方便等会儿排查。"
            t1_asst = "收到，参数 --wal-sync=fast 我先记下了。"
            b1 = client1.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue",
                    "session_id": "sess-wm",
                    "message": t1_user,
                    "occurred_at": "2026-12-19T03:00:00+00:00",
                },
            ).json()
            c1 = client1.post(
                "/v1/turns/commit",
                json={
                    "agent_id": "xiyue",
                    "interaction_id": b1["interaction_id"],
                    "raw_body_response": (
                        f"{t1_asst}\n"
                        '<mr_mem_proposal>{"v":1,"items":[{"action":"noop"}]}</mr_mem_proposal>'
                    ),
                },
            ).json()
            assert c1["memory_sync_status"] == "synced"

            msg_t1_u = {
                "role": "user",
                "message_id": "m1",
                "timestamp": "2026-12-19T03:00:01Z",
                "content": t1_user,
            }
            msg_t1_a = {
                "role": "assistant",
                "message_id": "m2",
                "timestamp": "2026-12-19T03:00:02Z",
                "content": t1_asst,
            }
            msg_t2_u = {
                "role": "user",
                "message_id": "m3",
                "timestamp": "2026-12-19T03:05:00Z",
                "content": "第二轮补充一个特殊口令 cedar-9918 和参数 --retry-cap=7。",
            }
            msg_t2_a = {
                "role": "assistant",
                "message_id": "m4",
                "timestamp": "2026-12-19T03:05:05Z",
                "content": "好，口令 cedar-9918 与 --retry-cap=7 都记住啦。",
            }
            msg_t3_u = {
                "role": "user",
                "message_id": "m5",
                "timestamp": "2026-12-19T03:10:00Z",
                "content": "第三轮再加一个标记 --batch-window=32。",
            }
            msg_t3_a = {
                "role": "assistant",
                "message_id": "m6",
                "timestamp": "2026-12-19T03:10:05Z",
                "content": "收到，--batch-window=32 已记下。",
            }

            # Flush 1: passes [T1, T2] -> T1 skipped (from /turns/commit), ONLY T2 flushed!
            f1 = client1.post(
                "/v1/agents/xiyue/memory/compact-flush",
                json={
                    "session_id": "sess-wm",
                    "messages": [msg_t1_u, msg_t1_a, msg_t2_u, msg_t2_a],
                    "defer_compile": True,
                },
            )
            assert f1.status_code == 200
            fd1 = f1.json()
            assert fd1["ok"] is True
            assert fd1["status"] == "flushed"
            assert fd1["skipped_count"] == 2
            assert fd1["flushed_count"] == 2
            assert fd1["deferred_compile"] is True
            assert fd1["compiler_llm_calls"] == 0
            assert '[COMPACTED_SPAN_WINDOW session="sess-wm"' in fd1["compacted_window_header"]

            # Flush 2: overlapping sliding window [T1, T2, T3] -> 4 skipped, ONLY T3 (2) flushed!
            f2 = client1.post(
                "/v1/agents/xiyue/memory/compact-flush",
                json={
                    "session_id": "sess-wm",
                    "messages": [msg_t1_u, msg_t1_a, msg_t2_u, msg_t2_a, msg_t3_u, msg_t3_a],
                    "defer_compile": True,
                },
            )
            assert f2.status_code == 200
            fd2 = f2.json()
            assert fd2["status"] == "flushed"
            assert fd2["skipped_count"] == 4
            assert fd2["flushed_count"] == 2

            # Flush 3: duplicate sliding window -> 0 flushed, noop_up_to_date
            f3 = client1.post(
                "/v1/agents/xiyue/memory/compact-flush",
                json={
                    "session_id": "sess-wm",
                    "messages": [msg_t1_u, msg_t1_a, msg_t2_u, msg_t2_a, msg_t3_u, msg_t3_a],
                    "defer_compile": True,
                },
            )
            assert f3.status_code == 200
            fd3 = f3.json()
            assert fd3["status"] == "noop_up_to_date"
            assert fd3["flushed_count"] == 0
            assert fd3["skipped_count"] == 6

            # Watermark inspection endpoint
            wm_res = client1.get(
                "/v1/agents/xiyue/memory/watermarks",
                params={"session_id": "sess-wm"},
            ).json()
            assert wm_res["ok"] is True
            assert wm_res["watermark"]["total_flushed"] == 6

            # Canonical session-search immediately finds deferred raw spans verbatim
            ss = client1.post(
                "/v1/agents/xiyue/memory/session-search",
                json={
                    "session_id": "sess-wm",
                    "query": "cedar-9918",
                    "match_mode": "literal",
                },
            )
            assert ss.status_code == 200
            ss_data = ss.json()
            assert ss_data["ok"] is True
            all_turns_txt = "\n".join(
                str(t.get("text") or "")
                for w in ss_data.get("windows", [])
                for t in w.get("turns", [])
            )
            assert "cedar-9918" in all_turns_txt
            assert "--retry-cap=7" in all_turns_txt

            # Near-term back-reference on /v1/turns/begin automatically injects warm context
            b_backref = client1.post(
                "/v1/turns/begin",
                json={
                    "agent_id": "xiyue",
                    "session_id": "sess-wm",
                    "message": "刚才那个 --retry-cap 参数和口令原话是什么？",
                    "occurred_at": "2026-12-19T03:12:00+00:00",
                },
            ).json()
            assert "[WARM_SESSION_CONTEXT]" in b_backref.get("warm_session_context", "")
            assert "cedar-9918" in b_backref["turn_context_block"]
            client1.post(
                "/v1/turns/abort",
                json={"agent_id": "xiyue", "interaction_id": b_backref["interaction_id"]},
            )
            assert llm_calls == []
        finally:
            pool1.close()

        # Simulate container restart: new pool on same storage_root MUST preserve watermarks
        pool2 = MultiAgentRuntimePool(
            storage_root=storage_root,
            default_user_id="jason",
            mr_mem_url=base_url,
            mr_mem_api_mode="truespan_v41",
            mr_mem_compile_profile="companion",
        )
        try:
            client2 = TestClient(create_app(pool2))
            f_after_restart = client2.post(
                "/v1/agents/xiyue/memory/compact-flush",
                json={
                    "session_id": "sess-wm",
                    "messages": [msg_t1_u, msg_t1_a, msg_t2_u, msg_t2_a, msg_t3_u, msg_t3_a],
                    "defer_compile": True,
                },
            )
            assert f_after_restart.status_code == 200
            fdr = f_after_restart.json()
            assert fdr["status"] == "noop_up_to_date"
            assert fdr["flushed_count"] == 0
            assert fdr["skipped_count"] == 6
            assert llm_calls == []

            # Purge clears session watermark cleanly
            p_res = client2.post(
                "/v1/agents/xiyue/memory/purge",
                json={"session_id": "sess-wm"},
            )
            assert p_res.status_code == 200
            wm_after_purge = client2.get(
                "/v1/agents/xiyue/memory/watermarks",
                params={"session_id": "sess-wm"},
            ).json()
            assert wm_after_purge["watermark"] is None
        finally:
            pool2.close()


def test_compact_flush_barrier_fails_closed_without_advancing_watermark(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unreachable MR-Mem returns 503 deferred=True and leaves watermark untouched."""
    monkeypatch.setenv("MR_TRUESPAN_INSPIRATION_ENABLED", "1")
    probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    dead_port = probe.server_port
    probe.server_close()

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "mr_agents",
        default_user_id="jason",
        mr_mem_url=f"http://127.0.0.1:{dead_port}",
        mr_mem_api_mode="truespan_v41",
        mr_mem_timeout_s=2.0,
    )
    try:
        client = TestClient(create_app(pool))
        res = client.post(
            "/v1/agents/xiyue/memory/compact-flush",
            json={
                "session_id": "sess-down",
                "messages": [
                    {
                        "role": "user",
                        "message_id": "d1",
                        "timestamp": "2026-12-19T04:00:00Z",
                        "content": "离线保护测试消息",
                    }
                ],
                "defer_compile": True,
            },
        )
        assert res.status_code == 503
        detail = res.json()["detail"]
        assert detail["deferred"] is True
        assert detail["reason"] == "mr_mem_flush_failed"

        wm = client.get(
            "/v1/agents/xiyue/memory/watermarks",
            params={"session_id": "sess-down"},
        ).json()
        assert wm["watermark"] is None
    finally:
        pool.close()


def test_canonical_exits_enforce_scoped_auth_and_agent_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Scoped tokens isolate agents & capabilities across all canonical MR-Mem exits."""
    monkeypatch.setenv("MR_TRUESPAN_INSPIRATION_ENABLED", "1")
    with _live_zero_llm_mrmem_server(tmp_path) as (base_url, _ts_pool, _llm_calls):
        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "mr_agents",
            default_user_id="jason",
            mr_mem_url=base_url,
            mr_mem_api_mode="truespan_v41",
        )
        try:
            app = create_app(
                pool,
                scoped_tokens={
                    "tok-xiyue-chat": {"agents": ["xiyue"], "capabilities": ["chat"]},
                    "tok-xiyue-pro": {"agents": ["xiyue"], "capabilities": ["proactive"]},
                },
            )
            client = TestClient(app)
            h_chat = {"Authorization": "Bearer tok-xiyue-chat"}
            h_pro = {"Authorization": "Bearer tok-xiyue-pro"}

            # Cross-agent access denied (403)
            for path, body in (
                ("/v1/agents/kayla/memory/write", {"summary": "跨代理写入测试"}),
                ("/v1/agents/kayla/memory/compact-flush", {"session_id": "s1", "messages": []}),
                ("/v1/agents/kayla/memory/search", {"query": "test"}),
                (
                    "/v1/agents/kayla/memory/session-search",
                    {"session_id": "s1", "recent_turns": 2},
                ),
            ):
                r = client.post(path, json=body, headers=h_chat)
                assert r.status_code == 403, f"expected 403 for {path}"

            # /memory/sleep requires proactive capability
            r_sleep_denied = client.post(
                "/v1/agents/xiyue/memory/sleep", json={}, headers=h_chat
            )
            assert r_sleep_denied.status_code == 403
            r_sleep_ok = client.post("/v1/agents/xiyue/memory/sleep", json={}, headers=h_pro)
            assert r_sleep_ok.status_code == 200
        finally:
            pool.close()


def test_watermark_store_allows_genuinely_new_repeat_phrase_later(tmp_path: Path) -> None:
    """Same short phrase ('好的') 5 minutes later with newer timestamp is NOT falsely dropped."""
    store = MemoryWatermarkStore(tmp_path / "wm.sqlite")
    try:
        fp = content_fingerprint("user", "好的")
        t1 = NormalizedFlushTurn(
            role="user",
            speaker="User",
            content="好的",
            content_sha256=fp,
            timestamp_iso="2026-12-19T01:00:00Z",
            timestamp_epoch=1797642000.0,
        )
        unseen1, skip1 = store.filter_unflushed("s1", [t1])
        assert len(unseen1) == 1 and skip1 == 0
        store.record_flushed(session_id="s1", turns=unseen1)

        # Sliding window re-send of same turn (within tolerance) -> skipped
        unseen_dup, skip_dup = store.filter_unflushed("s1", [t1])
        assert unseen_dup == [] and skip_dup == 1

        # Brand new "好的" 5 minutes later -> kept!
        t2 = NormalizedFlushTurn(
            role="user",
            speaker="User",
            content="好的",
            content_sha256=fp,
            timestamp_iso="2026-12-19T01:05:00Z",
            timestamp_epoch=1797642300.0,
        )
        unseen2, skip2 = store.filter_unflushed("s1", [t2])
        assert len(unseen2) == 1 and skip2 == 0
    finally:
        store.close()
