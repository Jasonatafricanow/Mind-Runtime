"""Current core -> MR context, with bounded scope and commit/restart behavior."""

from datetime import UTC, datetime

import pytest

from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation, SyncFields
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.integrations.mr_mem_core_history import (
    MR_MEM_ELASTIC_SURFACE_BUDGET,
    MrMemCoreHistory,
)
from mind_runtime.memory.retrieval import MemorySurfaceBudget

NOW = datetime(2026, 11, 5, tzinfo=UTC)
SCOPE = Scope(ScopeDomain.USER, user_id="u1")


def read(port, scope=SCOPE):
    situation = Situation("s", scope, "runtime", (), "state", NOW, None, None, (), ())
    observation = Observation(
        "o", "turn", scope, "factual", "user_message.observed", {"text": "reports"},
        1.0, NOW, ("e",), "runtime", SyncFields(scope, "runtime", "o", 1, "o"),
    )
    return port.read(interaction_id="turn", context=situation,
                     observations=(observation,), scope=scope, clock=NOW)


def test_core_order_budget_and_projection_authority(monkeypatch):
    calls = []
    def search(self, text, *, top_k, as_of=None):
        calls.append((text, top_k, as_of))
        return {"data": [{"id": "line:a", "content": "first"},
                         {"id": "thread:b", "content": "second"},
                         {"id": "raw:c", "content": "oversized"}]}
    monkeypatch.setattr(MrMemClient, "search", search)
    client = MrMemClient("http://localhost:8765", "u1")
    default_port = MrMemCoreHistory(client)
    assert default_port.budget == MR_MEM_ELASTIC_SURFACE_BUDGET
    assert MR_MEM_ELASTIC_SURFACE_BUDGET == MemorySurfaceBudget(max_items=8, max_characters=32000)

    port = MrMemCoreHistory(client, budget=MemorySurfaceBudget(3, 11))
    assert port.enforce_bitemporal_cutoff is False
    bundle = read(port)
    assert [i.external_id for i in bundle.episodes] == ["line:a", "thread:b"]
    assert all(i.kind == "memory.mr_mem_projection" for i in bundle.episodes)
    assert all(":result:" in ref for ref in bundle.source_refs)
    assert bundle.stable_facts == ()
    assert read(port, Scope(ScopeDomain.USER, user_id="foreign")) is None
    assert len(calls) == 1
    assert calls[0][2] is None

    cutoff_port = MrMemCoreHistory(
        client, budget=MemorySurfaceBudget(3, 11), enforce_bitemporal_cutoff=True
    )
    assert read(cutoff_port) is not None
    assert len(calls) == 2
    assert calls[1][2] == NOW.isoformat()


def test_default_composition_consumes_core_across_restart_and_replay(tmp_path, monkeypatch):
    from mind_runtime import runtime_binding
    from mind_runtime.host.xiyue_adapter import default_adapter
    from mind_runtime.runtime_binding import RuntimeBinding, RuntimeEnvironment

    calls = []
    def search(self, query, **kwargs):
        calls.append(query)
        return {"data": [{"id": "line:fixture", "content": "Use weekly reports now"}]}
    monkeypatch.setattr(MrMemClient, "search", search)
    monkeypatch.setenv("MR_ENABLED", "true")
    monkeypatch.setattr(runtime_binding, "DEFAULT_PRODUCTION_ROOT", tmp_path)
    binding = RuntimeBinding(persona_id="p", agent_id="a", runtime_id="r",
                             storage_namespace="production/r",
                             environment=RuntimeEnvironment.PRODUCTION)
    client = MrMemClient("http://localhost:8765", "u1")
    for message_id in ("one", "two"):
        adapter = default_adapter(binding=binding, user_id="u1", mr_mem=client)
        handle = adapter.begin_turn(message="reports", channel="test", session_id="s",
                                    message_id=message_id, occurred_at=NOW)
        assert handle is not None
        history = adapter._port.orchestrator._turn.situation.historical_context
        assert history.episodes[0].proposition == "Use weekly reports now"
        assert adapter.memory is client
        assert adapter.commit_turn(handle)
    before = len(calls)
    replay = adapter.begin_turn(message="reports", channel="test", session_id="s",
                                message_id="two", occurred_at=NOW)
    assert replay is not None and len(calls) == before
    with pytest.raises(ValueError, match="legacy"):
        default_adapter(binding=binding, user_id="u1", mr_mem=client, memory_enabled=True)


def test_core_history_reaches_existing_body_context_compiler_without_reordering(monkeypatch):
    from dataclasses import replace

    from tests.expression.test_context import make_compiler, make_compiler_input

    from mind_runtime.expression.renderer import DeterministicContextRenderer

    # Deliberately opposite lexical IDs: the core's returned order is authoritative
    # for this derived projection, even through the existing context budget/sort.
    monkeypatch.setattr(MrMemClient, "search", lambda *a, **k: {"data": [
        {"id": "line:z", "content": "FIRST core line"},
        {"id": "raw:a", "content": "SECOND original snippet"},
    ]})
    bundle = read(MrMemCoreHistory(MrMemClient("http://localhost:8765", "u1")))
    from mind_runtime.host.xiyue_adapter import default_adapter

    with pytest.raises(ValueError, match="must allow"):
        default_adapter(user_id="u1", mr_mem=MrMemClient("http://localhost:8765", "u1"),
                        decision_context_config=make_compiler()._config)
    compiler = make_compiler(allowed_history_kinds=("memory.mr_mem_projection",))
    prepared = make_compiler_input(scope=SCOPE)
    situation = replace(prepared.situation, historical_context=replace(
        bundle, origin_runtime_id=prepared.origin_runtime_id,
    ))
    context, _ = compiler.compile(replace(prepared, situation=situation))
    rendered = DeterministicContextRenderer(compiler._config).render(context)
    text = str(rendered)
    assert "FIRST core line" in text and "SECOND original snippet" in text
    assert text.index("FIRST core line") < text.index("SECOND original snippet")


def test_core_client_for_another_user_cannot_be_composed():
    from mind_runtime.host.xiyue_adapter import XiyueMRAdapter, default_adapter

    foreign = MrMemClient("http://localhost:8765", "u2")
    with pytest.raises(ValueError, match="share user_id"):
        default_adapter(user_id="u1", mr_mem=foreign)
    with pytest.raises(ValueError, match="share user_id"):
        XiyueMRAdapter(object(), user_id="u1", memory=foreign)


def test_meta_status_filtering_drops_no_evidence_and_keeps_forgotten_tombstone(monkeypatch):
    client = MrMemClient("http://localhost:8765", "u1")
    port = MrMemCoreHistory(client)

    monkeypatch.setattr(
        MrMemClient,
        "search",
        lambda *a, **k: {
            "data": [
                {
                    "id": "meta:no_recorded_evidence",
                    "content": "【记忆库状态：当前用户的历史记录中未检索到与该问题相关的已存证据】",
                }
            ]
        },
    )
    assert read(port) is None

    tombstone = "【记忆库状态：与当前问题相关的历史记录已按用户此前的遗忘指令封存】"
    monkeypatch.setattr(
        MrMemClient,
        "search",
        lambda *a, **k: {
            "data": [
                {"id": "meta:no_recorded_evidence", "content": "noise"},
                {"id": "meta:forgotten_tombstone", "content": tombstone},
            ]
        },
    )
    bundle = read(port)
    assert bundle is not None
    assert [item.external_id for item in bundle.episodes] == ["meta:forgotten_tombstone"]
    assert bundle.episodes[0].proposition == tombstone


def test_long_elastic_readout_over_3500_chars_renders_without_omission(monkeypatch):
    from dataclasses import replace

    from tests.expression.test_context import make_compiler_input

    from mind_runtime.expression.context import DecisionContextCompiler
    from mind_runtime.expression.renderer import DeterministicContextRenderer
    from mind_runtime.host.http_server import _default_decision_context_config

    header = (
        "【人在不同时间给出的互斥陈述：以下记录彼此冲突且均未撤回，列出各自时间与原话供核对】\n"
        "[2026-11-01 09:15 S1 #1 用户] 圆周率近似值 3.14，预算 128.50 元，计划周三出发。\n"
        "[2026-11-04 20:42 S2 #4 用户] 改期到周五出发，预算调整为 256.75 元，"
        "时间戳 2026-11-04T12:42:00Z。\n"
    )
    detail_lines = "\n".join(
        f"[2026-11-05 10:{i % 60:02d} S3 #{i}] 详细讨论记录段落 {i}："
        f"版本号 3.14.{i}，确认接口延迟与弹性读出完整性验证。"
        for i in range(60)
    )
    long_block = header + detail_lines
    assert len(long_block) > 3500

    monkeypatch.setattr(
        MrMemClient,
        "search",
        lambda *a, **k: {"data": [{"id": "line:elastic-001", "content": long_block}]},
    )
    bundle = read(MrMemCoreHistory(MrMemClient("http://localhost:8765", "u1")))
    assert bundle is not None
    assert len(bundle.episodes) == 1
    assert bundle.episodes[0].proposition == long_block

    dc_cfg = replace(
        _default_decision_context_config(allow_mr_mem_projection=True),
        mode="LEGACY",
    )
    compiler = DecisionContextCompiler(dc_cfg)
    prepared = make_compiler_input(scope=SCOPE)
    situation = replace(
        prepared.situation,
        historical_context=replace(bundle, origin_runtime_id=prepared.origin_runtime_id),
    )
    context, _ = compiler.compile(replace(prepared, situation=situation))
    rendered = DeterministicContextRenderer(dc_cfg).render(context)

    assert rendered.omitted_item_ids == ()
    assert "[HISTORY]" in rendered.text
    assert "【人在不同时间给出的互斥陈述" in rendered.text
    assert "3.14" in rendered.text
    assert "2026-11-04T12:42:00Z" in rendered.text
    assert "详细讨论记录段落 59" in rendered.text
    assert DeterministicContextRenderer.verify_provider_information_isolation(rendered.text) is True


def test_core_history_sends_elastic_profile_and_respects_bitemporal_toggle():
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen_bodies: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            seen_bodies.append(json.loads(self.rfile.read(length).decode("utf-8")))
            raw = json.dumps({"data": [{"id": "line:1", "content": "remembered"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        client = MrMemClient(f"http://127.0.0.1:{srv.server_port}", "u1")
        assert read(MrMemCoreHistory(client)) is not None
        assert seen_bodies[-1]["profile"] == "elastic"
        assert "as_of" not in seen_bodies[-1]

        assert read(MrMemCoreHistory(client, enforce_bitemporal_cutoff=True)) is not None
        assert seen_bodies[-1]["profile"] == "elastic"
        assert seen_bodies[-1]["as_of"] == NOW.isoformat()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_phatic_chitchat_skips_auto_history_recall(monkeypatch):
    from mind_runtime.integrations.mr_mem_core_history import _is_phatic_chitchat

    for msg in ("早安呀", "哈哈哈哈", "好的收到", "嗯嗯~", "ok!", "😂😂😂"):
        assert _is_phatic_chitchat(msg) is True

    for msg in (
        "6月吃过什么面条",
        "昨天晚上吃了什么",
        "早安，今天搬家的事怎么样了？",
        "好的，顺便查一下葡萄牙那张阳台照片",
        "KinkMap怎么调",
    ):
        assert _is_phatic_chitchat(msg) is False

    called = 0

    def _fail_if_called(*_a, **_k):
        nonlocal called
        called += 1
        return {"data": []}

    monkeypatch.setattr(MrMemClient, "search", _fail_if_called)
    port = MrMemCoreHistory(MrMemClient("http://localhost:8765", "u1"))
    situation = Situation("s", SCOPE, "runtime", (), "state", NOW, None, None, (), ())
    obs = Observation(
        "o-phatic",
        "turn-phatic",
        SCOPE,
        "factual",
        "user_message.observed",
        {"text": "早安呀"},
        1.0,
        NOW,
        ("e",),
        "runtime",
        SyncFields(SCOPE, "runtime", "o-phatic", 1, "o-phatic"),
    )
    assert (
        port.read(
            interaction_id="turn-phatic",
            context=situation,
            observations=(obs,),
            scope=SCOPE,
            clock=NOW,
        )
        is None
    )
    assert called == 0
