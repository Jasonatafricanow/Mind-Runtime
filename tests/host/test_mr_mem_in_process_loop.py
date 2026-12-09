"""E2E tests for MR-Mem v0.1.0-gen1 (d8a0a40) direct-write, elastic readout, HTTP, and purge."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("mr_mem_aml.server")

from mind_runtime.expression.renderer import DeterministicContextRenderer  # noqa: E402
from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app  # noqa: E402
from mind_runtime.integrations.mr_mem_host_seam import _OfflinePassThroughCompiler  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_host_home_and_mr_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Isolate tests from machine-local ~/.hermes bindings and MR_* env vars."""
    from mind_runtime import binding_registry_composition, runtime_binding

    isolated_home = tmp_path / "_isolated_home"
    isolated_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    for key in list(os.environ):
        if key.startswith("MR_"):
            monkeypatch.delenv(key, raising=False)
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


def _source_messages(aml_dir: Path) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    if not aml_dir.is_dir():
        return rows
    for db in sorted(aml_dir.rglob("aml_source.sqlite")):
        with sqlite3.connect(str(db)) as conn:
            for rec_id, role, content in conn.execute(
                "SELECT record_id, role, content FROM messages ORDER BY seq ASC"
            ).fetchall():
                rows.append((str(rec_id), str(role), str(content)))
    return rows


def test_in_process_full_turn_direct_write_without_mr_ir_recall_isolation_and_purge(
    tmp_path: Path,
) -> None:
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        default_user_id="user",
        mr_mem_in_process=True,
    )
    try:
        token = "batch5-secret"
        hdr = {"Authorization": f"Bearer {token}"}
        client = TestClient(create_app(pool, bearer_token=token))
        assert client.get("/health").json()["memory_mode"] == "in_process"

        contract = client.get("/v1/prompt-contract", headers=hdr).json()
        assert contract["schema_version"] == "semantic_ir_v1"
        assert "<mr_ir>" in contract["static_system_instruction"]
        assert len(contract["static_instruction_sha256"]) == 16

        t0 = datetime(2026, 12, 8, 2, 0, tzinfo=UTC)

        # 1. Fresh turn with empty memory: meta:no_recorded_evidence MUST NOT leak into context.
        b0 = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "message": "你好呀，今天刚起床",
                "channel": "chat",
                "session_id": "s-greet",
                "message_id": "m-0",
                "occurred_at": t0.isoformat(),
            },
        ).json()
        assert b0["static_instruction_sha256"] == contract["static_instruction_sha256"]
        assert b0["static_system_instruction"] not in b0["turn_context_block"]
        assert "[HISTORY]" not in b0["turn_context_block"]
        assert "未检索到" not in b0["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            headers=hdr,
            json={"agent_id": "agent_a", "interaction_id": b0["interaction_id"]},
        )

        # 2. Turn 1 WITHOUT any <mr_ir> block: full {user, assistant} pair is auto-written.
        t1 = t0 + timedelta(minutes=1)
        b1 = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "message": (
                    "2026-11-18 的账单总额是 42.75 元，代码重试函数写的是 "
                    "def retry_backoff(ms=250): return ms * 2"
                ),
                "channel": "chat",
                "session_id": "s-mem",
                "message_id": "m-1",
                "occurred_at": t1.isoformat(),
            },
        ).json()
        c1 = client.post(
            "/v1/turns/commit",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "收到，42.75 元和 retry_backoff(ms=250) 我都记下来了。",
            },
        ).json()
        assert c1["ok"] is True
        assert c1["durable_units"] == []
        assert len(c1["memory_receipts"]) == 1
        receipt = c1["memory_receipts"][0]
        assert receipt["session_id"] == "s-mem"
        assert len(receipt["record_ids"]) == 2

        # 3. Turn 1B WITH <mr_ir> (empty durable_units): stored assistant prose has ZERO <mr_ir>.
        t1b = t0 + timedelta(minutes=2)
        b1b = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "message": "顺便记住我的工位在 18 楼 B 区。",
                "channel": "chat",
                "session_id": "s-other",
                "message_id": "m-1b",
                "occurred_at": t1b.isoformat(),
            },
        ).json()
        raw_with_ir = (
            "好呀，18 楼 B 区记住了。\n"
            '<mr_ir>{"schema_version":"semantic_ir_v1","units":[]}</mr_ir>'
        )
        c1b = client.post(
            "/v1/turns/commit",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "interaction_id": b1b["interaction_id"],
                "raw_body_response": raw_with_ir,
            },
        ).json()
        assert c1b["ok"] is True and len(c1b["memory_receipts"]) == 1

        aml_dir_a = tmp_path / "agents" / "agent_a" / "mr_mem_aml"
        stored = _source_messages(aml_dir_a)
        assert len(stored) == 4
        assert all("<mr_ir>" not in content for _, _, content in stored)

        # 4. Turn 2 recalls Turn 1 concrete numbers & code snippet via elastic path_a readout.
        t2 = t0 + timedelta(minutes=5)
        b2 = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "message": "帮我查一下 42.75 元账单和 retry_backoff 函数的参数？",
                "channel": "chat",
                "session_id": "s-mem",
                "message_id": "m-2",
                "occurred_at": t2.isoformat(),
            },
        ).json()
        ctx2 = b2["turn_context_block"]
        assert "[HISTORY]" in ctx2
        assert "42.75" in ctx2
        assert "retry_backoff" in ctx2
        assert DeterministicContextRenderer.verify_provider_information_isolation(ctx2) is True
        ab = client.post(
            "/v1/turns/abort",
            headers=hdr,
            json={"agent_id": "agent_a", "interaction_id": b2["interaction_id"]},
        ).json()
        assert ab["ok"] is True
        assert len(_source_messages(aml_dir_a)) == 4

        # 5. Cross-agent isolation: agent_b cannot retrieve agent_a's memories.
        b_other = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_b",
                "message": "42.75 元账单和 retry_backoff 函数",
                "channel": "chat",
                "session_id": "s-b",
                "message_id": "m-b1",
                "occurred_at": t2.isoformat(),
            },
        ).json()
        assert "42.75" not in b_other["turn_context_block"]
        assert "retry_backoff" not in b_other["turn_context_block"]

        # 6. /v1/agents/{agent_id}/memory/purge requires Bearer auth and physically erases session.
        unauth = client.post(
            "/v1/agents/agent_a/memory/purge",
            json={"session_id": "s-mem"},
        )
        assert unauth.status_code == 401
        purged = client.post(
            "/v1/agents/agent_a/memory/purge",
            headers=hdr,
            json={"session_id": "s-mem"},
        )
        assert purged.status_code == 200
        p_body = purged.json()
        assert p_body["ok"] is True
        assert p_body["purged_records"] == 2
        assert len(_source_messages(aml_dir_a)) == 2

        # 7. Subsequent search no longer recalls purged session "s-mem", while "s-other" remains.
        t3 = t0 + timedelta(minutes=8)
        b3 = client.post(
            "/v1/turns/begin",
            headers=hdr,
            json={
                "agent_id": "agent_a",
                "message": "再查一次 42.75 元账单和 retry_backoff",
                "channel": "chat",
                "session_id": "s-mem",
                "message_id": "m-3",
                "occurred_at": t3.isoformat(),
            },
        ).json()
        assert "42.75" not in b3["turn_context_block"]
        assert "retry_backoff" not in b3["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            headers=hdr,
            json={"agent_id": "agent_a", "interaction_id": b3["interaction_id"]},
        )
    finally:
        pool.close()


def test_http_mode_dual_read_write_headers_as_of_and_purge(tmp_path: Path) -> None:
    from mr_mem_aml.compiler import SemanticCompiler
    from mr_mem_aml.config import RuntimeConfig
    from mr_mem_aml.runtime import MemoryRuntime
    from mr_mem_aml.server import RuntimeHost, make_handler

    cfg = RuntimeConfig(
        data_dir=tmp_path / "remote_mrmem",
        compiler={"type": "command", "argv": ["unused"]},
        policy_profile="production_assistant",
        search_mode="path_a",
        tenant_isolation="per_user",
        raw_base=True,
        raw_pieces=True,
        line_read={"profile": "elastic"},
        tz_minutes=480,
        compile_before_search=False,
        keep_raw_on_compile_failure=True,
        port=0,
    )

    def _factory(tenant_cfg: Any) -> Any:
        return MemoryRuntime(
            tenant_cfg,
            compiler=SemanticCompiler(_OfflinePassThroughCompiler()),
        )

    host = RuntimeHost(_factory, config=cfg)
    base_handler = make_handler(host, token=None)
    recorded: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class _RecordingHandler(base_handler):  # type: ignore[valid-type, misc]
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8")) if raw else {}
            recorded.append((self.path, dict(self.headers.items()), body))
            import io

            self.rfile = io.BytesIO(raw)
            super().do_POST()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        default_user_id="user",
        mr_mem_url=f"http://127.0.0.1:{server.server_port}",
    )
    try:
        client = TestClient(create_app(pool))
        assert client.get("/health").json()["memory_mode"] == "http"

        # Turn 1 occurred 10s ago (simulating LLM thinking latency before commit_turn).
        now = datetime.now(UTC)
        t1_occurred_at = now - timedelta(seconds=10)
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_http",
                "message": "我的项目代号是 ORION-9941，部署端口 7443。",
                "channel": "chat",
                "session_id": "s-http",
                "message_id": "h-1",
                "occurred_at": t1_occurred_at.isoformat(),
            },
        ).json()
        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "agent_http",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": (
                    "记下啦，ORION-9941 用 7443 端口。\n"
                    '<mr_ir>{"schema_version":"semantic_ir_v1","units":[]}</mr_ir>'
                ),
            },
        ).json()
        assert c1["ok"] is True
        assert len(c1["memory_receipts"]) == 1

        add_calls = [(p, h, b) for p, h, b in recorded if p == "/add"]
        assert len(add_calls) == 1
        add_msgs = add_calls[0][2]["messages"]
        assert [m["role"] for m in add_msgs] == ["user", "assistant"]
        assert "<mr_ir>" not in add_msgs[1]["content"]

        # Next turn: /search carries production_assistant, path_a, profile="elastic",
        # omits as_of by default (online frontier), and recalls Turn 1 even when Turn 2's
        # queued occurred_at precedes Turn 1's server received_at by 5 seconds.
        turn1_received_at = datetime.now(UTC)
        queued_occurred_at = turn1_received_at - timedelta(seconds=5)
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_http",
                "message": "ORION-9941 的部署端口是多少？",
                "channel": "chat",
                "session_id": "s-http",
                "message_id": "h-2",
                "occurred_at": queued_occurred_at.isoformat(),
            },
        ).json()
        search_calls = [(p, h, b) for p, h, b in recorded if p == "/search"]
        assert len(search_calls) >= 2
        _, last_headers, last_body = search_calls[-1]
        lower_headers = {k.lower(): v for k, v in last_headers.items()}
        assert lower_headers.get("x-mrmem-policy-profile") == "production_assistant"
        assert lower_headers.get("x-mrmem-search-mode") == "path_a"
        assert last_body.get("profile") == "elastic"
        assert "as_of" not in last_body
        assert "ORION-9941" in b2["turn_context_block"]
        assert "7443" in b2["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "agent_http", "interaction_id": b2["interaction_id"]},
        )

        # Explicit enforce_bitemporal_cutoff=True still enforces strict as_of time-travel.
        from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation, SyncFields
        from mind_runtime.integrations.mr_mem_core import MrMemClient
        from mind_runtime.integrations.mr_mem_core_history import MrMemCoreHistory

        raw_client = MrMemClient(
            f"http://127.0.0.1:{server.server_port}",
            user_id="user:agent_http",
        )
        strict_history = MrMemCoreHistory(raw_client, enforce_bitemporal_cutoff=True)
        user_scope = Scope(ScopeDomain.USER, user_id="user:agent_http")

        def _read_at(at: datetime) -> Any:
            sit = Situation("s", user_scope, "agent_http", (), "state", at, None, None, (), ())
            obs = Observation(
                "o",
                "t-cutoff",
                user_scope,
                "factual",
                "user_message.observed",
                {"text": "ORION-9941 的部署端口是多少？"},
                1.0,
                at,
                ("e",),
                "agent_http",
                SyncFields(user_scope, "agent_http", "o", 1, "o"),
            )
            return strict_history.read(
                interaction_id="t-cutoff",
                context=sit,
                observations=(obs,),
                scope=user_scope,
                clock=at,
            )

        before_strict = len([p for p, _, _ in recorded if p == "/search"])
        assert _read_at(queued_occurred_at) is None
        assert recorded[-1][0] == "/search"
        assert recorded[-1][2].get("as_of") == queued_occurred_at.isoformat()

        future_at = turn1_received_at + timedelta(seconds=5)
        future_bundle = _read_at(future_at)
        assert future_bundle is not None
        assert recorded[-1][0] == "/search"
        assert recorded[-1][2].get("as_of") == future_at.isoformat()
        assert len([p for p, _, _ in recorded if p == "/search"]) == before_strict + 2
        assert any("ORION-9941" in ep.proposition for ep in future_bundle.episodes)

        # Purge via Mind-Runtime endpoint forwards to MR-Mem /admin/purge and erases session.
        purged = client.post(
            "/v1/agents/agent_http/memory/purge",
            json={"session_id": "s-http"},
        )
        assert purged.status_code == 200
        assert purged.json()["purged_records"] == 2

        b3 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_http",
                "message": "ORION-9941 的部署端口是多少？",
                "channel": "chat",
                "session_id": "s-http",
                "message_id": "h-3",
                "occurred_at": (now + timedelta(seconds=10)).isoformat(),
            },
        ).json()
        assert "ORION-9941" not in b3["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "agent_http", "interaction_id": b3["interaction_id"]},
        )
    finally:
        pool.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        host.close()


def test_meta_filtering_and_long_elastic_block_through_http_server(tmp_path: Path) -> None:
    tombstone = (
        "【记忆库状态：与当前问题相关的历史记录已按用户此前的遗忘指令封存；"
        "请勿提及、复述或追问已要求遗忘的事项】"
    )
    long_elastic = (
        "【人在不同时间给出的互斥陈述：以下记录彼此冲突且均未撤回，列出各自时间与原话供核对】\n"
        "[2026-11-01 09:00 S1 #1 用户] 预算定在 3.14 万元，时间 2026-11-01T01:00:00Z。\n"
        + "\n".join(
            f"[2026-11-02 10:{i % 60:02d} S2 #{i}] "
            f"长段落弹性读出条目 {i}，参数 3.14，保持完整无丢包。"
            for i in range(65)
        )
    )
    assert len(long_elastic) > 3500
    state: dict[str, list[dict[str, Any]]] = {
        "rows": [{"id": "meta:no_recorded_evidence", "content": "无已存证据占位噪音"}]
    }

    class _Stub(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/search":
                resp: dict[str, Any] = {"data": state["rows"]}
            elif self.path == "/add":
                resp = {
                    "success": True,
                    "request_id": body["request_id"],
                    "user_id": body["user_id"],
                    "session_id": body["session_id"],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        default_user_id="user",
        mr_mem_url=f"http://127.0.0.1:{srv.server_port}",
    )
    try:
        client = TestClient(create_app(pool))

        # 1. meta:no_recorded_evidence is silently filtered out.
        b1 = client.post(
            "/v1/turns/begin",
            json={"agent_id": "xiyue", "message": "随便聊聊", "message_id": "m-meta-1"},
        ).json()
        assert "[HISTORY]" not in b1["turn_context_block"]
        assert "无已存证据占位噪音" not in b1["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": b1["interaction_id"]},
        )

        # 2. meta:forgotten_tombstone + >3500-char elastic readout both survive into [HISTORY].
        state["rows"] = [
            {"id": "meta:no_recorded_evidence", "content": "drop-me"},
            {"id": "meta:forgotten_tombstone", "content": tombstone},
            {"id": "line:elastic-long", "content": long_elastic},
        ]
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "之前的预算和互斥陈述？",
                "message_id": "m-meta-2",
            },
        ).json()
        ctx2 = b2["turn_context_block"]
        assert "[HISTORY]" in ctx2
        assert "drop-me" not in ctx2
        assert "遗忘指令封存" in ctx2
        assert "【人在不同时间给出的互斥陈述" in ctx2
        assert "长段落弹性读出条目 64" in ctx2
        assert "3.14" in ctx2
        assert DeterministicContextRenderer.verify_provider_information_isolation(ctx2) is True
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": b2["interaction_id"]},
        )
    finally:
        pool.close()
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_in_process_queued_turn_recall_and_explicit_bitemporal_cutoff(tmp_path: Path) -> None:
    """Queued turn with occurred_at earlier than Turn 1's received_at still recalls Turn 1
    under online default (enforce_bitemporal_cutoff=False), while explicit cutoff=True filters."""
    from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation, SyncFields
    from mind_runtime.integrations.mr_mem_host_seam import MrMemInProcessBinding

    binding = MrMemInProcessBinding(
        data_dir=tmp_path / "mrmem_ip",
        agent_id="agent_q",
        user_id="user:agent_q",
    )
    try:
        t1_at = datetime(2026, 12, 9, 10, 0, 12, tzinfo=UTC)
        binding.commit_turn_messages(
            interaction_id="turn-1",
            session_id="s-tg",
            user_message="我的项目密钥代号是 KESTREL-7720。",
            assistant_prose="收到，KESTREL-7720 记住了。",
            occurred_at=t1_at,
        )

        # Queued Turn 2 arrived 5s before Turn 1 committed (occurred_at = 10:00:07 < 10:00:12)
        t2_queued = t1_at - timedelta(seconds=5)
        scope = Scope(ScopeDomain.USER, user_id="user:agent_q")

        def _read_with(history_port: Any, at: datetime) -> Any:
            sit = Situation("s", scope, "agent_q", (), "state", at, None, None, (), ())
            obs = Observation(
                "o",
                "turn-2",
                scope,
                "factual",
                "user_message.observed",
                {"text": "KESTREL-7720 是什么代号？"},
                1.0,
                at,
                ("e",),
                "agent_q",
                SyncFields(scope, "agent_q", "o", 1, "o"),
            )
            return history_port.read(
                interaction_id="turn-2",
                context=sit,
                observations=(obs,),
                scope=scope,
                clock=at,
            )

        online_history = binding.history_provider()
        assert online_history.enforce_bitemporal_cutoff is False
        recalled = _read_with(online_history, t2_queued)
        assert recalled is not None
        assert any("KESTREL-7720" in ep.proposition for ep in recalled.episodes)

        strict_history = binding.history_provider(enforce_bitemporal_cutoff=True)
        assert _read_with(strict_history, t2_queued) is None
        after_bundle = _read_with(strict_history, t1_at + timedelta(seconds=1))
        assert after_bundle is not None
        assert any("KESTREL-7720" in ep.proposition for ep in after_bundle.episodes)
    finally:
        binding.close()


def test_http_pool_and_create_app_forward_admin_token_to_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    class _Stub(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            seen.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
            resp: dict[str, Any] = (
                {"status": "ok", "purged_records": 1}
                if self.path == "/admin/purge"
                else {"data": []}
            )
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("MRMEM_AML_TOKEN", "user-tok-1")
    monkeypatch.setenv("MR_MEM_ADMIN_TOKEN", "admin-tok-default")
    monkeypatch.setenv("CUSTOM_ADMIN_TOK", "admin-tok-custom")
    try:
        # 1. Default MR_MEM_ADMIN_TOKEN auto-detected when present in environment
        pool1 = MultiAgentRuntimePool(
            storage_root=tmp_path / "agents1",
            mr_mem_url=f"http://127.0.0.1:{srv.server_port}",
            mr_mem_token_env="MRMEM_AML_TOKEN",
        )
        try:
            c1 = TestClient(create_app(pool1))
            r1 = c1.post("/v1/agents/agent_a/memory/purge", json={"session_id": "s1"})
            assert r1.status_code == 200
            assert seen[-1][0] == "/admin/purge"
            assert seen[-1][1]["authorization"] == "Bearer admin-tok-default"
        finally:
            pool1.close()

        # 2. Explicit create_app(..., mr_mem_admin_token_env=...) overrides pool default
        pool2 = MultiAgentRuntimePool(
            storage_root=tmp_path / "agents2",
            mr_mem_url=f"http://127.0.0.1:{srv.server_port}",
            mr_mem_token_env="MRMEM_AML_TOKEN",
        )
        try:
            c2 = TestClient(create_app(pool2, mr_mem_admin_token_env="CUSTOM_ADMIN_TOK"))
            r2 = c2.post("/v1/agents/agent_b/memory/purge", json={"session_id": "s2"})
            assert r2.status_code == 200
            assert seen[-1][0] == "/admin/purge"
            assert seen[-1][1]["authorization"] == "Bearer admin-tok-custom"
        finally:
            pool2.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
