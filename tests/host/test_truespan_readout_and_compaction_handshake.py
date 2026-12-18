"""Tests for TrueSpan full readout preservation, abstained gating, and hot-cold compaction."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.truespan_inline_adapter import (
    TrueSpanInlineMemoryEngine,
    detect_near_term_backref,
    parse_compacted_span_windows,
)


def _start_stub_server(
    reply_state: dict[str, Any],
) -> tuple[
    ThreadingHTTPServer,
    threading.Thread,
    str,
    list[tuple[str, dict[str, Any]]],
]:
    seen: list[tuple[str, dict[str, Any]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return None

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            seen.append((self.path, body))
            responder = reply_state.get(self.path)
            if callable(responder):
                status, resp_body = responder(body)
            else:
                status = int(reply_state.get("status", 200))
                resp_body = reply_state.get("body", {})
            raw = json.dumps(resp_body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{server.server_port}", seen


def test_pre_turn_and_render_preserve_standing_forget_macro_relations_and_abstained() -> None:
    """pre_turn + render_body_context keep all readout sections and enforce abstained=True."""
    state: dict[str, Any] = {
        "/v1/memory/search": lambda _body: (
            200,
            {
                "engine_mode": "truespan_v41",
                "abstained": False,
                "standing_blocks": [
                    {
                        "global_id": "N1",
                        "session_id": "s0",
                        "text": "所有生产发布必须先在本地跑通单测再部署",
                        "timestamp": "2026-10-01T08:00:00Z",
                        "spans": [
                            {
                                "span_id": "M1.1",
                                "speaker": "User",
                                "full_text": "严禁未测先发版",
                            }
                        ],
                    }
                ],
                "forget_tombstones": [
                    {
                        "global_id": "N9",
                        "session_id": "s2",
                        "timestamp": "2026-10-02T09:00:00Z",
                        "text": "[FORGET] 用户已要求彻底遗忘旧测试暗号",
                        "target_ids": ["N4"],
                    }
                ],
                "macro_overview": {
                    "trees": [{"tree_id": "T1", "label": "记忆引擎演进", "sb_count": 3}],
                    "stretches": [],
                    "timeline": [
                        {
                            "global_id": "N2",
                            "timestamp": "2026-10-01T09:00:00Z",
                            "text": "完成原生检索接口设计",
                        }
                    ],
                    "rendered_text": (
                        "[Macro Memory Overview (Chronological Skeleton)]\n"
                        "- [2026-10-01] 完成原生检索接口设计"
                    ),
                },
                "summaries": [
                    {
                        "global_id": "N2",
                        "session_id": "s1",
                        "text": "早期将冷备桶定在新加坡区",
                        "timestamp": "2026-10-01T09:00:00Z",
                        "updated_by": ["N5"],
                        "conflict_with": ["N6"],
                        "z_score": 6.2,
                    },
                    {
                        "global_id": "N5",
                        "session_id": "s3",
                        "text": "冷备桶已切换至香港区 oss-hk-vault",
                        "timestamp": "2026-10-03T10:00:00Z",
                        "updated_by": [],
                        "conflict_with": [],
                        "z_score": 8.4,
                    },
                ],
                "spans": [
                    {
                        "span_id": "M5.1",
                        "speaker": "User",
                        "full_text": "正式把冷备桶切到 oss-hk-vault。",
                    }
                ],
                "conflict_pairs": [["N2", "N6"]],
                "open_frontier": [],
                "wakeup_candidates": [],
                "canonical_facets": [],
                "next_msg_idx": 10,
                "data": [],
            },
        )
    }

    server, thread, base_url, _ = _start_stub_server(state)
    try:
        client = MrMemClient(base_url=base_url, user_id="u_readout", api_mode="truespan_v41")
        engine = TrueSpanInlineMemoryEngine.from_http(client, agent_id="a1", compile_profile="work")

        # 1) Full non-abstained readout preserves all sections + updated_by / conflict_with tags
        ctx = engine.pre_turn(session_id="s3", user_message="帮我整体回顾一下冷备桶和发布规矩")
        assert ctx.abstained is False
        assert len(ctx.standing_blocks) == 1
        assert len(ctx.forget_tombstones) == 1
        assert ctx.macro_overview is not None
        assert ctx.summaries[0]["updated_by"] == ["N5"]
        assert ctx.summaries[0]["conflict_with"] == ["N6"]

        rendered = ctx.render_body_context()
        assert "[STANDING]" in rendered
        assert "所有生产发布必须先在本地跑通单测再部署" in rendered
        assert "严禁未测先发版" in rendered
        assert "[FORGET]" in rendered
        assert "用户已要求彻底遗忘旧测试暗号" in rendered
        assert "[MACRO_OVERVIEW]" in rendered
        assert "完成原生检索接口设计" in rendered
        assert "[HISTORY]" in rendered
        assert "[UPDATED_BY: N5]" in rendered
        assert "[CONFLICT_WITH: N6]" in rendered

        # Also verify MrMemClient.search(api_mode="truespan_v41") preserves standing/forget/macro
        sel = client.search("整体回顾一下冷备桶和发布规矩", top_k=5)
        sel_ids = [r["id"] for r in sel["data"]]
        assert "standing:N1" in sel_ids
        assert "forget:N9" in sel_ids
        assert "macro:overview" in sel_ids
        n2_row = next(r for r in sel["data"] if r["id"] == "sb:N2")
        assert "[UPDATED_BY: N5]" in n2_row["content"]
        assert "[CONFLICT_WITH: N6]" in n2_row["content"]

        # 2) abstained=True strictly clears standing/history/macro_overview, keeping ONLY [FORGET]
        state["/v1/memory/search"] = lambda _body: (
            200,
            {
                "engine_mode": "truespan_v41",
                "abstained": True,
                "standing_blocks": [{"global_id": "N1", "text": "不应在拒答时残留的长期规则"}],
                "forget_tombstones": [
                    {
                        "global_id": "N9",
                        "session_id": "s2",
                        "timestamp": "2026-10-02T09:00:00Z",
                        "text": "[FORGET] 用户已要求彻底遗忘旧测试暗号",
                        "target_ids": ["N4"],
                    }
                ],
                "macro_overview": {"rendered_text": "不应残留的宏观概览"},
                "summaries": [{"global_id": "N2", "text": "不应残留的常规摘要"}],
                "spans": [{"span_id": "M2.1", "speaker": "User", "full_text": "不应残留的原话"}],
                "conflict_pairs": [],
                "data": [],
            },
        )
        ctx_abs = engine.pre_turn(session_id="s3", user_message="旧测试暗号是什么")
        assert ctx_abs.abstained is True
        assert ctx_abs.summaries == ()
        assert ctx_abs.spans == ()
        assert ctx_abs.standing_blocks == ()
        assert ctx_abs.macro_overview is None
        assert len(ctx_abs.forget_tombstones) == 1

        rendered_abs = ctx_abs.render_body_context()
        assert "[FORGET]" in rendered_abs
        assert "用户已要求彻底遗忘旧测试暗号" in rendered_abs
        assert "[STANDING]" not in rendered_abs
        assert "[MACRO_OVERVIEW]" not in rendered_abs
        assert "[HISTORY]" not in rendered_abs
        assert "不应在拒答时残留" not in rendered_abs
        assert "不应残留的宏观概览" not in rendered_abs
        assert "不应残留的常规摘要" not in rendered_abs

        # MrMemClient.search on abstained=True returns ONLY forget_tombstones
        sel_abs = client.search("旧测试暗号是什么", top_k=5)
        assert [r["id"] for r in sel_abs["data"]] == ["forget:N9"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_compaction_handshake_defers_eviction_when_mr_mem_unreachable() -> None:
    """When MR-Mem is unreachable, compaction MUST defer and preserve 100% of hot messages."""
    # Bind and close an ephemeral port so HTTP transport fails deterministically
    probe = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    dead_port = probe.server_port
    probe.server_close()

    client = MrMemClient(base_url=f"http://127.0.0.1:{dead_port}", user_id="u_offline", timeout=2.0)
    engine = TrueSpanInlineMemoryEngine.from_http(client, agent_id="a_off", compile_profile="work")
    messages = [
        {
            "role": "user",
            "timestamp": f"2026-11-01T09:0{i}:00Z",
            "content": f"消息 {i} 参数 --p={i}",
        }
        for i in range(6)
    ]

    res = engine.compact_history_with_handshake(
        session_id="s_offline",
        messages=messages,
        keep_recent_turns=2,
    )
    assert res.compacted is False
    assert res.deferred is True
    assert res.reason == "mr_mem_flush_failed"
    assert len(res.kept_messages) == 6
    assert [m["content"] for m in res.kept_messages] == [m["content"] for m in messages]
    assert engine.active_compacted_windows("s_offline") == ()


def test_end_to_end_flush_handshake_compacted_window_and_verbatim_session_search(
    tmp_path: Path,
) -> None:
    """Full E2E: write -> flush barrier -> [COMPACTED_SPAN_WINDOW] -> backref -> verbatim recall."""
    pytest.importorskip("mr_mem_aml.server")
    from mr_mem_aml.config import RuntimeConfig
    from mr_mem_aml.server import build_truespan_v41_server
    from mr_mem_aml.truespan.service import TrueSpanV41Service

    db_path = tmp_path / "e2e_compaction.sqlite"
    svc = TrueSpanV41Service(
        sqlite_path=db_path,
        compile_profile="work",
        compile_fn=None,
    )
    cfg = RuntimeConfig(
        data_dir=tmp_path / "data",
        compiler={"type": "command", "argv": ["true"]},
        host="127.0.0.1",
        port=0,
        engine_mode="truespan_v41",
        sqlite_path=str(db_path),
        compile_profile="work",
    )
    server, _ = build_truespan_v41_server(cfg, service=svc)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        client = MrMemClient(base_url=base_url, user_id="work:e2e", api_mode="truespan_v41")
        engine = TrueSpanInlineMemoryEngine.from_http(
            client, agent_id="xiyue_e2e", compile_profile="work"
        )

        # 1) Simulate 6 raw turns (first 4 will be compacted, last 2 kept as hot sliding tail).
        # Turns 1-2 were committed via post_turn as NOOP (carrying exact CLI parameters);
        # Turns 3-4 are still only in the hot window (must be synchronously flushed by barrier!).
        t1_user_text = (
            "刚才排查 SQLite 时我跑了 sqlite3 --wal-mode=normal --busy-ms=1750 检查表锁。"
        )
        t1_asst_text = (
            "收到，记录下来了：命令参数是 --wal-mode=normal --busy-ms=1750，全部绿灯。"
        )
        engine.post_turn(
            interaction_id="e2e-t1",
            session_id="sess_hot_cold",
            user_message=t1_user_text,
            raw_assistant_reply=(
                f"{t1_asst_text}\n"
                '<mr_mem_proposal>{"v":1,"items":[{"action":"noop"}]}</mr_mem_proposal>'
            ),
            occurred_at=datetime(2026, 12, 10, 9, 0, 0, tzinfo=UTC),
        )

        hot_history: list[dict[str, Any]] = [
            {
                "role": "user",
                "speaker": "User",
                "timestamp": "2026-12-10T09:00:00Z",
                "content": t1_user_text,
            },
            {
                "role": "assistant",
                "speaker": "Assistant",
                "timestamp": "2026-12-10T09:00:05Z",
                "content": t1_asst_text,
            },
            {
                "role": "user",
                "speaker": "User",
                "timestamp": "2026-12-10T09:05:00Z",
                "content": "另外记一个临时测试开关 --retry-jitter=340ms，口头叫雪松编号。",
            },
            {
                "role": "assistant",
                "speaker": "Assistant",
                "timestamp": "2026-12-10T09:05:10Z",
                "content": "好的，临时测试开关 --retry-jitter=340ms（雪松编号）我记住啦。",
            },
            # Hot sliding tail (must NOT be folded)
            {
                "role": "user",
                "speaker": "User",
                "timestamp": "2026-12-10T09:20:00Z",
                "content": "现在我们切到下一阶段讨论前端布局。",
            },
            {
                "role": "assistant",
                "speaker": "Assistant",
                "timestamp": "2026-12-10T09:20:05Z",
                "content": "好呀，我们来看前端布局。",
            },
        ]

        # 2) Execute atomic compaction handshake keeping 2 hot tail turns
        hc = engine.compact_history_with_handshake(
            session_id="sess_hot_cold",
            messages=hot_history,
            summarize_fn=lambda _msgs: "此前讨论了数据库表锁检查与临时重试开关（已折叠细节）。",
            keep_recent_turns=2,
        )
        assert hc.compacted is True
        assert hc.deferred is False
        assert hc.flushed_count == 2  # Only turns 3-4 were uncommitted; turns 1-2 deduped!
        assert hc.window is not None
        assert hc.compacted_summary is not None

        # Verify line 1 matches the exact [COMPACTED_SPAN_WINDOW ...] machine-readable header
        first_line = hc.compacted_summary.splitlines()[0]
        assert first_line.startswith('[COMPACTED_SPAN_WINDOW session="sess_hot_cold"')
        parsed_wins = parse_compacted_span_windows(hc.compacted_summary)
        assert len(parsed_wins) == 1
        win = parsed_wins[0]
        assert win.session_id == "sess_hot_cold"
        assert win.msg_from == "M1"
        assert win.msg_to == "M4"

        # Verify kept_messages = [compacted_summary_msg, last 2 hot tail messages]
        assert len(hc.kept_messages) == 3
        assert hc.kept_messages[1]["content"] == "现在我们切到下一阶段讨论前端布局。"
        assert hc.kept_messages[2]["content"] == "好呀，我们来看前端布局。"

        # 3) Near-term back-reference in pre_turn automatically supplements warm verbatim context!
        assert detect_near_term_backref("刚才上面那个 --busy-ms 参数原话是多少？") is True
        assert detect_near_term_backref("今天上海天气不错") is False

        pre_ctx = engine.pre_turn(
            session_id="sess_hot_cold",
            user_message="刚才前面说的那个 --busy-ms 参数原话是什么？",
            warm_session_max_chars=2400,
        )
        assert len(pre_ctx.warm_session_windows) >= 1
        body_ctx = pre_ctx.render_body_context()
        assert "[WARM_SESSION_CONTEXT]" in body_ctx
        assert "--busy-ms=1750" in body_ctx
        assert "--wal-mode=normal" in body_ctx
        # Warm supplement obeys <= 2400c budget
        warm_chars = sum(
            len(str(t.get("text") or ""))
            for w in pre_ctx.warm_session_windows
            for t in (w.get("turns") or ())
        )
        assert warm_chars <= 2400

        # 4) Body tool memory_session_search reconstructs the full compacted range via coordinates
        tool_spec = engine.body_session_search_tool_spec()
        assert tool_spec["name"] == "memory_session_search"
        tool_res = engine.handle_body_tool_call(
            "memory_session_search",
            {
                "session_id": win.session_id,
                "time_from": win.time_from,
                "time_to": win.time_to,
                "msg_from": win.msg_from,
                "msg_to": win.msg_to,
            },
        )
        assert len(tool_res["windows"]) == 1
        recalled_turns = tool_res["windows"][0]["turns"]
        joined_recalled = "\n".join(t["text"] for t in recalled_turns)
        assert "--wal-mode=normal --busy-ms=1750" in joined_recalled
        assert "--retry-jitter=340ms" in joined_recalled
        assert "雪松编号" in joined_recalled
    finally:
        server.shutdown()
        server.server_close()
        svc.close()
        th.join(5)


def test_compaction_handshake_uses_defer_compile_under_blocked_online_compiler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compaction pre-flush passes `defer_compile=True`, completes in ms even with a blocked
    MR-Mem online compiler, and immediately recalls folded verbatim lines via `session_search`."""
    mr_mem_server_mod = pytest.importorskip("mr_mem_aml.server")
    mr_mem_config_mod = pytest.importorskip("mr_mem_aml.config")
    mr_mem_service_mod = pytest.importorskip("mr_mem_aml.truespan.service")

    gate = threading.Event()
    compiler_entered = threading.Event()

    def _blocked_compiler(prompt: str) -> str:
        compiler_entered.set()
        gate.wait(timeout=15.0)
        win_section = prompt.split("## WINDOW_SPANS", 1)[-1]
        sids = list(dict.fromkeys(re.findall(r"\bM\d+\.\d+\b", win_section)))
        joined = ", ".join(sids)
        blocks = [
            {
                "id": "B1",
                "text": "用户确认折叠前预刷写参数为 --fast-wal-sync=on 并验证毫秒级返回",
                "standing": False,
                "facets": ["运维配置"],
                "after": [],
                "updates": [],
                "forgets": [],
            }
        ]
        return (
            f"ANALYSIS:\n{joined} -> B1 | deferred background compile\n\n"
            f"JSON:\n{json.dumps(blocks, ensure_ascii=False)}"
        )

    monkeypatch.setenv("MR_TEST_DEFER_TOKEN", "defer-e2e-tok")
    svc = mr_mem_service_mod.TrueSpanV41Service(
        sqlite_path=tmp_path / "defer_e2e.sqlite",
        compile_profile="work",
        compile_fn=_blocked_compiler,
    )
    cfg = mr_mem_config_mod.RuntimeConfig(
        data_dir=tmp_path,
        compiler={"type": "command", "argv": ["true"]},
        host="127.0.0.1",
        port=0,
        engine_mode="truespan_v41",
        auth_token_env="MR_TEST_DEFER_TOKEN",
    )
    server, _ = mr_mem_server_mod.build_truespan_v41_server(cfg, service=svc)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    try:
        client = MrMemClient(
            f"http://127.0.0.1:{port}",
            user_id="jason",
            token_env="MR_TEST_DEFER_TOKEN",
            api_mode="truespan_v41",
            compile_profile="work",
            decision_mode="off",
        )
        engine = TrueSpanInlineMemoryEngine.from_http(
            client,
            agent_id="xiyue",
            compile_profile="work",
        )
        history = [
            {
                "role": "user",
                "speaker": "Jason",
                "timestamp": "2026-12-18T10:00:00Z",
                "content": "启动命令必须带上 --fast-wal-sync=on --max-batch=128，别漏了。",
            },
            {
                "role": "assistant",
                "speaker": "Xiyue",
                "timestamp": "2026-12-18T10:00:10Z",
                "content": "记下了，参数固定为 --fast-wal-sync=on --max-batch=128。",
            },
            {
                "role": "user",
                "speaker": "Jason",
                "timestamp": "2026-12-18T10:05:00Z",
                "content": "最近两轮热尾继续聊界面配色。",
            },
            {
                "role": "assistant",
                "speaker": "Xiyue",
                "timestamp": "2026-12-18T10:05:08Z",
                "content": "好的，界面配色保持深灰极简风格。",
            },
        ]

        t0 = time.monotonic()
        res = engine.compact_history_with_handshake(
            session_id="sess_defer_mr",
            messages=history,
            keep_recent_turns=2,
            summarize_fn=lambda _msgs: "此前确认过服务启动参数。",
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert res.compacted is True
        assert res.deferred is False
        assert elapsed_ms < 1000.0, f"Pre-flush blocked behind compiler: {elapsed_ms:.1f}ms"
        assert res.window is not None
        assert res.window.msg_from == "M1"
        assert res.window.msg_to == "M2"
        assert "[COMPACTED_SPAN_WINDOW" in res.compacted_summary

        # Online compiler is STILL blocked, yet warm-layer recall & tool call recover verbatim flags
        assert compiler_entered.wait(timeout=3.0)
        assert not gate.is_set()

        turn_ctx = engine.pre_turn(
            session_id="sess_defer_mr",
            user_message="前面说的那个启动命令参数原话是什么？",
        )
        rendered = turn_ctx.render_body_context()
        assert "--fast-wal-sync=on" in rendered
        assert "--max-batch=128" in rendered

        gate.set()
        drain = svc.drain_deferred_compile(timeout=10.0)
        assert drain["idle"] is True
        assert drain["remaining_pending"] == 0
    finally:
        gate.set()
        server.shutdown()
        server.server_close()
        svc.close()
        th.join(5)


def test_decision_mode_off_default_in_client_and_http_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MultiAgentRuntimePool` and `MrMemClient` default `decision_mode` to `'off'`."""
    from mind_runtime import binding_registry_composition, runtime_binding
    from mind_runtime.host.http_server import MultiAgentRuntimePool

    isolated_home = tmp_path / "_isolated_home"
    isolated_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    monkeypatch.setattr(
        runtime_binding,
        "DEFAULT_PRODUCTION_ROOT",
        isolated_home / ".hermes" / "profiles" / "xiyue" / "runtime",
    )
    monkeypatch.setattr(
        runtime_binding,
        "DEFAULT_LAB_ROOT",
        isolated_home / ".mind-runtime" / "lab",
    )
    monkeypatch.setattr(
        binding_registry_composition,
        "DEFAULT_PRODUCTION_REGISTRY_ROOT",
        isolated_home / ".mind-runtime" / "registry",
    )
    monkeypatch.setattr(
        binding_registry_composition,
        "DEFAULT_LAB_REGISTRY_ROOT",
        isolated_home / ".mind-runtime" / "lab" / "registry",
    )
    monkeypatch.delenv("MR_MEM_TRUESPAN_DECISION_MODE", raising=False)
    reply_state: dict[str, Any] = {
        "/v1/memory/search": lambda _body: (
            200,
            {"engine_mode": "truespan_v41", "summaries": [], "spans": [], "data": []},
        ),
    }
    server, th, origin, seen = _start_stub_server(reply_state)
    try:
        client = MrMemClient(origin, user_id="jason", api_mode="truespan_v41", decision_mode="off")
        client.search("最近吃饭记录", top_k=5)
        client.truespan_search("最近吃饭记录")
        assert len(seen) == 2
        assert seen[0][1]["decision_mode"] == "off"
        assert seen[1][1]["decision_mode"] == "off"

        pool = MultiAgentRuntimePool(
            storage_root=tmp_path / "agents",
            default_user_id="jason",
            mr_mem_url=origin,
            mr_mem_api_mode="truespan_v41",
        )
        try:
            slot = pool.get_slot("xiyue")
            assert slot.mr_mem_client is not None
            assert slot.mr_mem_client.decision_mode == "off"
        finally:
            pool.close()
    finally:
        server.shutdown()
        server.server_close()
        th.join(5)
