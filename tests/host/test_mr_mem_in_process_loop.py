"""End-to-end tests for in-process MR-Mem read/direct-write & prompt cache split."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("mr_mem.integrations.host_seam")

from mr_mem.memory.contracts import MemoryLifecycle  # noqa: E402
from mr_mem.memory.store import CanonicalMemoryStore  # noqa: E402

from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app  # noqa: E402


def _wrap(prose: str, units: list[dict[str, object]]) -> str:
    body = json.dumps({"schema_version": "semantic_ir_v1", "units": units}, ensure_ascii=False)
    return f"{prose}\n<mr_ir>{body}</mr_ir>"


def _canonical_rows(db_path: Path) -> dict[str, MemoryLifecycle]:
    store = CanonicalMemoryStore(db_path, read_only=True)
    try:
        return {m.memory_id: m.lifecycle for m in store.load_all()}
    finally:
        store.close()


def test_in_process_mr_mem_admit_retrieve_retract_abort_and_isolation(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents", default_user_id="user", mr_mem_in_process=True
    )
    try:
        client = TestClient(create_app(pool))
        assert client.get("/health").json()["memory_mode"] == "in_process"
        contract = client.get("/v1/prompt-contract").json()
        assert contract["schema_version"] == "semantic_ir_v1"
        assert "<mr_ir>" in contract["static_system_instruction"]
        assert len(contract["static_instruction_sha256"]) == 16

        t0 = datetime.now(UTC) - timedelta(minutes=10)

        # 1. Turn 1: begin -> commit grounded durable=True fact -> agent_a/mr_mem.sqlite
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_a", "message": "我平时只喝冰美式，从来不加糖。",
                "channel": "chat", "session_id": "s-mem", "message_id": "m-1",
                "occurred_at": t0.isoformat(),
            },
        ).json()
        assert b1["static_instruction_sha256"] == contract["static_instruction_sha256"]
        assert b1["static_system_instruction"] not in b1["turn_context_block"]
        assert b1["turn_context_block"] in b1["prompt_block"]

        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "agent_a", "interaction_id": b1["interaction_id"],
                "raw_body_response": _wrap("记下啦，不加糖冰美式。", [{
                    "quote": "我平时只喝冰美式，从来不加糖", "kind": "fact",
                    "status": "settled", "durable": True, "summary": "用户偏好只喝不加糖的冰美式",
                }]),
            },
        ).json()
        assert c1["ok"] is True and len(c1["memory_receipts"]) == 1
        admit_id = c1["memory_receipts"][0]["memory_id"]
        assert c1["memory_receipts"][0]["action"] == "admit"

        mem_db_a = tmp_path / "agents" / "agent_a" / "mr_mem.sqlite"
        assert mem_db_a.is_file()
        assert _canonical_rows(mem_db_a)[admit_id] is MemoryLifecycle.ACTIVE

        # 2. Turn 2: related question auto-retrieves memory; static hash stays constant
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_a", "message": "帮我点杯冰美式吧，还记得我的口味吗？",
                "channel": "chat", "session_id": "s-mem", "message_id": "m-2",
                "occurred_at": (t0 + timedelta(minutes=2)).isoformat(),
            },
        ).json()
        assert b2["static_instruction_sha256"] == b1["static_instruction_sha256"]
        assert b2["static_system_instruction"] not in b2["turn_context_block"]
        assert "不加糖" in b2["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "agent_a", "interaction_id": b2["interaction_id"]},
        )

        # 3. Turn 3: retract supersedes old memory via supersedes_memory_id
        b3 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "agent_a", "message": "最近换口味了，不喝冰美式了，改喝热拿铁。",
                "channel": "chat", "session_id": "s-mem", "message_id": "m-3",
                "occurred_at": (t0 + timedelta(minutes=4)).isoformat(),
            },
        ).json()
        c3 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "agent_a", "interaction_id": b3["interaction_id"],
                "raw_body_response": _wrap("好的，以后换成热拿铁。", [{
                    "quote": "不喝冰美式了，改喝热拿铁", "kind": "fact",
                    "status": "retracted", "durable": True,
                    "summary": "用户不再喝冰美式，改喝热拿铁",
                }]),
            },
        ).json()
        assert c3["ok"] is True and c3["memory_receipts"][0]["action"] == "retract"
        assert c3["memory_receipts"][0]["supersedes_memory_id"] == admit_id
        rows_after = _canonical_rows(mem_db_a)
        assert rows_after[admit_id] is MemoryLifecycle.SUPERSEDED
        assert rows_after[c3["memory_receipts"][0]["memory_id"]] is MemoryLifecycle.ACTIVE

        # 4. Abort & hallucinated ungrounded quote produce zero dirty writes
        count_before = len(rows_after)
        b_ab = client.post(
            "/v1/turns/begin",
            json={"agent_id": "agent_a", "message": "今天去海边散步", "message_id": "m-ab"},
        ).json()
        ab = client.post(
            "/v1/turns/abort",
            json={"agent_id": "agent_a", "interaction_id": b_ab["interaction_id"]},
        ).json()
        assert ab["ok"] is True and len(_canonical_rows(mem_db_a)) == count_before

        b_hal = client.post(
            "/v1/turns/begin",
            json={"agent_id": "agent_a", "message": "我晚点去公园跑步", "message_id": "m-hal"},
        ).json()
        c_hal = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "agent_a", "interaction_id": b_hal["interaction_id"],
                "raw_body_response": _wrap("跑步注意安全。", [{
                    "quote": "我刚刚买了一辆红色跑车", "kind": "fact",
                    "status": "settled", "durable": True, "summary": "用户买了红色跑车",
                }]),
            },
        ).json()
        assert c_hal["ok"] is True and c_hal["dropped_ungrounded"] == 1
        assert c_hal["memory_receipts"] == [] and len(_canonical_rows(mem_db_a)) == count_before

        # 5. Cross-agent isolation: agent_b cannot retrieve agent_a's memories
        b_other = client.post(
            "/v1/turns/begin",
            json={"agent_id": "agent_b", "message": "冰美式和热拿铁？", "message_id": "m-b1"},
        ).json()
        assert "不加糖" not in b_other["turn_context_block"]
        assert "热拿铁" not in b_other["turn_context_block"]
    finally:
        pool.close()
