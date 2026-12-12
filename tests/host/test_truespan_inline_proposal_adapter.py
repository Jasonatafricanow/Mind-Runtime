"""Tests for ADR-0036 TrueSpan inline-proposal client adapter (in-process + HTTP + zero-dep)."""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.truespan_inline_adapter import (
    TrueSpanInlineMemoryEngine,
    strip_body_inline_proposal,
)


def test_strip_body_inline_proposal_pure_stdlib_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tag stripping must work even when `mr_mem_aml` is absent (zero-dependency guarantee)."""
    monkeypatch.setitem(sys.modules, "mr_mem_aml.truespan.body_proposal", None)

    raw = (
        "收到，我已经把生产连接池切换到新方案。\n\n"
        '<mr_mem_proposal>{"v":1,"items":[{"action":"new","anchors":["user"],'
        '"text":"切换生产连接池到独立无锁方案"}]}</mr_mem_proposal>'
    )
    stripped = strip_body_inline_proposal(raw)
    assert stripped.present is True
    assert stripped.parse_error is None
    assert stripped.proposal is not None
    assert stripped.proposal["items"][0]["action"] == "new"
    assert "<mr_mem_proposal>" not in stripped.clean_reply
    assert stripped.clean_reply == "收到，我已经把生产连接池切换到新方案。"

    # Unclosed tag must never leak to end user
    unclosed = "正在为你检查。\n<mr_mem_proposal>{\"v\":1,\"items\":["
    stripped_unclosed = strip_body_inline_proposal(unclosed)
    assert stripped_unclosed.present is True
    assert stripped_unclosed.proposal is None
    assert stripped_unclosed.parse_error == "unclosed_proposal_tag"
    assert "<mr_mem_proposal>" not in stripped_unclosed.clean_reply
    assert stripped_unclosed.clean_reply == "正在为你检查。"


def test_in_process_pre_turn_post_turn_fast_path_repair_and_fallback(tmp_path: Path) -> None:
    pytest.importorskip("mr_mem_aml.truespan.service")

    fallback_calls: list[str] = []

    def fake_compiler(prompt: str) -> str:
        fallback_calls.append(prompt)
        import re

        win_sec = prompt.split("## WINDOW_SPANS", 1)[1]
        sids = re.findall(r"\[(M\d+\.\d+)\s*\|", win_sec)
        return (
            "ANALYSIS:\n"
            f"{', '.join(sids)} -> B1 | fallback compiler commit\n\n"
            "JSON:\n"
            '[{"id":"B1","text":"在线编译器兜底记录用户架构状态切换与配置约束",'
            '"standing":false,"facets":[],"after":[],"updates":[],"forgets":[],"contradicts":[]}]'
        )

    db_path = tmp_path / "mr_truespan_inproc.sqlite"
    with TrueSpanInlineMemoryEngine.from_in_process(
        db_path,
        user_id="work:alpha",
        agent_id="agent_a",
        compile_profile="work",
        compile_fn=fake_compiler,
        compiler_model="gemini-4-hydrogen-low",
    ) as engine:
        assert engine.transport == "in_process"

        # Turn 1 pre-turn
        ctx1 = engine.pre_turn(
            session_id="sess_1",
            user_message="确定实盘归档底座 astra_vault 用 parquet_zstd 与 Ed25519。",
        )
        assert ctx1.open_frontier == ()
        assert "<mr_mem_proposal>" in ctx1.body_piggyback_instruction

        # Turn 1 post-turn: raw reply has BOTH <mr_ir> and <mr_mem_proposal>; both stripped!
        t1 = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
        raw_reply_1 = (
            "收到，已锁定 `astra_vault` 采用 `parquet_zstd` 落盘与 `Ed25519` 签名。\n"
            '<mr_ir>{"schema_version":"semantic_ir_v1","units":[]}</mr_ir>\n'
            '<mr_mem_proposal>{"v":1,"items":[{"action":"new","anchors":["user"],'
            '"text":"确立归档底座 `astra_vault` 契约：`parquet_zstd` 与 `Ed25519`"}]}'
            "</mr_mem_proposal>"
        )
        rcpt1 = engine.post_turn(
            interaction_id="turn-1",
            session_id="sess_1",
            user_message="确定实盘归档底座 `astra_vault` 用 `parquet_zstd` 与 `Ed25519`。",
            raw_assistant_reply=raw_reply_1,
            occurred_at=t1,
        )
        assert rcpt1.admission_path == "body_inline_zero_llm"
        assert rcpt1.compiler_llm_calls == 0
        assert rcpt1.touched_ids == ("N1",)
        assert "<mr_mem_proposal>" not in rcpt1.clean_reply
        assert "<mr_ir>" not in rcpt1.clean_reply
        assert len(fallback_calls) == 0

        # Turn 2 pre-turn pulls N1 in open_frontier and keeps static prefix byte-identical
        ctx2 = engine.pre_turn(
            session_id="sess_1",
            user_message="继续补充 `astra_vault` 的冷备桶参数",
        )
        assert any(f["global_id"] == "N1" for f in ctx2.open_frontier)
        assert ctx2.body_piggyback_static_prefix == ctx1.body_piggyback_static_prefix
        rendered_ctx = ctx2.render_body_context()
        assert "N1" in rendered_ctx

        # Turn 2 post-turn: bare decimal in proposal triggers Tier 2 Auto-Repair (0 LLM)
        rcpt2 = engine.post_turn(
            interaction_id="turn-2",
            session_id="sess_1",
            user_message="把 `astra_vault` 压缩超时阈值调低并记下测试耗时 0.42 秒。",
            raw_assistant_reply=(
                "已记下 `astra_vault` 压缩超时调整。\n"
                '<mr_mem_proposal>{"v":1,"items":[{"action":"extend","target_id":"N1",'
                '"anchors":["user"],'
                '"text":"扩展 `astra_vault` 压缩调优并记录样本耗时 0.42 与归档配置"}]}'
                "</mr_mem_proposal>"
            ),
            occurred_at=datetime(2026, 10, 1, 9, 5, tzinfo=UTC),
        )
        assert rcpt2.admission_path == "body_inline_repaired_zero_llm"
        assert rcpt2.compiler_llm_calls == 0
        assert rcpt2.repaired_block_ids == ("N1",)
        assert len(fallback_calls) == 0

        # Turn 3 post-turn: lazy NOOP on commit verb triggers Tier 3 compiler fallback (1 LLM)
        rcpt3 = engine.post_turn(
            interaction_id="turn-3",
            session_id="sess_2",
            user_message="把每晚冷备桶正式改成阿里云 `oss-hk-vault`！",
            raw_assistant_reply=(
                "已切换冷备桶到 `oss-hk-vault`。\n"
                '<mr_mem_proposal>{"action":"noop"}</mr_mem_proposal>'
            ),
            occurred_at=datetime(2026, 10, 2, 10, 0, tzinfo=UTC),
        )
        assert rcpt3.admission_path == "compiler_fallback"
        assert rcpt3.compiler_llm_calls == 1
        assert rcpt3.fallback_reason == "noop_forbidden_commit_violation"
        assert len(fallback_calls) == 1

        sl = engine.sleep()
        assert sl["healthy"] is True
        assert all(v == 0 for v in sl["integrity"].values())


def test_http_transport_pre_turn_and_post_turn_end_to_end(tmp_path: Path) -> None:
    pytest.importorskip("mr_mem_aml.server")
    from mr_mem_aml.config import RuntimeConfig
    from mr_mem_aml.server import build_truespan_v41_server
    from mr_mem_aml.truespan.service import TrueSpanV41Service

    db_path = tmp_path / "http_mr_truespan.sqlite"
    svc = TrueSpanV41Service(
        sqlite_path=db_path,
        compile_profile="work",
        compile_fn=lambda _p: (_ for _ in ()).throw(AssertionError("0-LLM expected over HTTP")),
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
        client = MrMemClient(base_url=base_url, user_id="work:http_u1")
        engine = TrueSpanInlineMemoryEngine.from_http(
            client, agent_id="agent_http", compile_profile="work"
        )
        assert engine.transport == "http"

        pre1 = engine.pre_turn(session_id="s_http_1", user_message="部署 herd_watch.py 无状态探针")
        assert pre1.open_frontier == ()
        assert pre1.body_piggyback_static_prefix != ""

        proposal_json = json.dumps(
            {
                "v": 1,
                "items": [
                    {
                        "action": "new",
                        "anchors": ["user"],
                        "text": "部署无状态节点存活探针 `herd_watch.py` 取代旧有租约写库模式",
                    }
                ],
            },
            ensure_ascii=False,
        )
        rcpt = engine.post_turn(
            interaction_id="http-turn-1",
            session_id="s_http_1",
            user_message="今天正式部署无状态节点存活探针 `herd_watch.py`。",
            raw_assistant_reply=(
                "已完成 `herd_watch.py` 上线部署。\n"
                f"<mr_mem_proposal>{proposal_json}</mr_mem_proposal>"
            ),
            occurred_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        )
        assert rcpt.admission_path == "body_inline_zero_llm"
        assert rcpt.compiler_llm_calls == 0
        assert rcpt.touched_ids == ("N1",)
        assert "<mr_mem_proposal>" not in rcpt.clean_reply

        # Next turn in another session wakes up N1 in wakeup_candidates!
        pre2 = engine.pre_turn(
            session_id="s_http_2",
            user_message="调整 herd_watch.py 防抖摘流参数",
        )
        assert any(c["global_id"] == "N1" for c in pre2.wakeup_candidates)
        assert pre2.body_piggyback_static_prefix == pre1.body_piggyback_static_prefix

        sl: dict[str, Any] = engine.sleep()
        assert sl["healthy"] is True
        assert all(v == 0 for v in sl["integrity"].values())
    finally:
        server.shutdown()
        server.server_close()
        svc.close()
