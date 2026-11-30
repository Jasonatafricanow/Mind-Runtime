"""Full end-to-end test: Body <mr_ir> + Fast Affect + Slow Plasticity + MR-Mem + Restart."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from xiyue import mr_seam

from mind_runtime.host.xiyue_adapter import default_adapter
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.runtime_binding import RuntimeBinding, RuntimeEnvironment, resolve_storage_paths
from mind_runtime.state.persistence import SqliteStateBackend


class _InProcessMrMemServer:
    """Minimal HTTP server speaking the real MR-Mem /add and /search contract."""

    def __init__(self) -> None:
        self.added: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []
        store = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/add":
                    store.added.append(body)
                    resp: dict[str, Any] = {
                        "success": True,
                        "request_id": body["request_id"],
                        "user_id": body["user_id"],
                        "session_id": body["session_id"],
                    }
                elif self.path == "/search":
                    store.searches.append(body)
                    items: list[dict[str, str]] = []
                    for idx, batch in enumerate(store.added):
                        if batch["user_id"] != body["user_id"]:
                            continue
                        for msg in batch["messages"]:
                            if msg["role"] == "user":
                                items.append({"id": f"mem-{idx}", "content": msg["content"]})
                    resp = {"data": items}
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

        self._server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_full_end_to_end_body_ir_slow_plasticity_mr_mem_and_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("MR_ENABLED", "true")
    monkeypatch.setenv("MR_FACTS_DB", str(tmp_path / "facts.sqlite"))
    monkeypatch.setenv("MR_STATE_DB", str(tmp_path / "state.sqlite"))
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("APPRAISAL_API_KEY", raising=False)

    mrmem_srv = _InProcessMrMemServer()
    try:
        comp = mr_seam._load_production_composition()
        # ADR-0034: no online side-models constructed by default
        assert comp["semantic_provider"] is None
        assert comp["appraisal_producer"] is None

        dc_cfg = comp["decision_context_config"]
        dc_cfg = replace(
            dc_cfg,  # type: ignore[arg-type]
            allowed_history_kinds=(
                *dc_cfg.allowed_history_kinds,  # type: ignore[attr-defined]
                "memory.mr_mem_projection",
            ),
        )
        binding = RuntimeBinding(
            persona_id="kayla_v0",
            agent_id="xiyue",
            runtime_id="xiyue",
            storage_namespace="production/xiyue",
            environment=RuntimeEnvironment.PRODUCTION,
        )
        client = MrMemClient(mrmem_srv.url, user_id="u-e2e")

        def _make_adapter():
            return default_adapter(
                user_id="u-e2e",
                mr_mem=client,
                binding=binding,
                persona=comp["persona"],  # type: ignore[arg-type]
                situation=comp["situation"],  # type: ignore[arg-type]
                decision_context_config=dc_cfg,  # type: ignore[arg-type]
                effect_rules=comp["effect_rules"],  # type: ignore[arg-type]
                definitions=comp["definitions"],  # type: ignore[arg-type]
                appraisal_producer=None,
                homeostasis_gate=comp["homeostasis_gate"],  # type: ignore[arg-type]
                semantic_provider=None,
                slow_plasticity_window_size=comp["slow_plasticity_window_size"],  # type: ignore[arg-type]
                intent_rules=comp["intent_rules"],  # type: ignore[arg-type]
                action_policy_config=comp["action_policy_config"],  # type: ignore[arg-type]
                policy_resources=comp["policy_resources"],  # type: ignore[arg-type]
                expression_guard=comp["expression_guard"],  # type: ignore[arg-type]
            )

        # --- Turn 1: begin -> Body reply with <mr_ir> -> strip, fast+slow update, MR-Mem add ---
        adapter1 = _make_adapter()
        t1 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
        handle1 = adapter1.begin_turn(
            message="不好意思，明天晚上的晚饭我临时加班去不了了，另外我下周三调去上海组了。",
            channel="weixin",
            session_id="sess-1",
            message_id="msg-1",
            occurred_at=t1,
        )
        assert handle1 is not None

        raw_body_reply = (
            "没事，工作要紧，晚饭改天再约，也祝你去上海组一切顺利。\n"
            "<mr_ir>"
            + json.dumps(
                {
                    "schema_version": "semantic_ir_v1",
                    "units": [
                        {
                            "quote": "明天晚上的晚饭我临时加班去不了了",
                            "kind": "commitment",
                            "status": "retracted",
                            "durable": True,
                            "summary": "用户因加班取消明晚晚饭",
                            "relational_signal": {
                                "polarity": "friction",
                                "intensity": "medium",
                                "facet": "reliability",
                            },
                        },
                        {
                            "quote": "我下周三调去上海组了",
                            "kind": "fact",
                            "status": "settled",
                            "durable": True,
                            "summary": "用户下周三调岗至上海组",
                            "time_expr": "下周三",
                            "relational_signal": None,
                        },
                    ],
                },
                ensure_ascii=False,
            )
            + "</mr_ir>"
        )
        # Stage Body <mr_ir> INSIDE the turn lease BEFORE commit_turn (A1/A2/A3).
        clean_prose, ir_result = mr_seam.process_body_response(adapter1, handle1, raw_body_reply)
        assert adapter1.commit_turn(handle1) is True
        assert clean_prose == "没事，工作要紧，晚饭改天再约，也祝你去上海组一切顺利。"
        assert ir_result is not None and ir_result.applied is True
        assert dict(ir_result.affect_deltas)["agent.affect.anxiety"] > 0
        # ADR-0017 / ADR-0018 superseded: no scalar relationship_security written.
        assert ir_result.longitudinal_proposals == ()
        assert len(ir_result.durable_units) == 2

        # A5: adapter must NOT duplicate MR-Mem writes (NativeMemoryDelivery owns /add).
        assert len(mrmem_srv.added) == 0

        # Single-writer fast affect (v1 updated in-lease) persisted; no superseded slow score.
        paths = resolve_storage_paths(binding)
        check_db = SqliteStateBackend(paths.state_db)
        try:
            anxiety_rows = [
                row for row in check_db.load_states() if row.dimension == "agent.affect.anxiety"
            ]
            assert len(anxiety_rows) == 1
            assert anxiety_rows[0].version == 1
            assert anxiety_rows[0].value == pytest.approx(0.3634, abs=1e-3)
            slow_rows = [
                row
                for row in check_db.load_states()
                if row.dimension == "agent.longitudinal.relationship_security"
            ]
            assert slow_rows == []
        finally:
            check_db.close()

        # --- Restart: fresh adapter reads MR-Mem on Turn 2 ---
        adapter2 = _make_adapter()
        t2 = datetime(2026, 11, 29, 13, 0, tzinfo=UTC)
        handle2 = adapter2.begin_turn(
            message="上海那边租房真贵啊。",
            channel="weixin",
            session_id="sess-1",
            message_id="msg-2",
            occurred_at=t2,
        )
        assert handle2 is not None
        assert len(mrmem_srv.searches) >= 2
        assert adapter2.commit_turn(handle2) is True
    finally:
        mrmem_srv.close()
