"""Behavioral tests for Mind-Runtime Multi-Agent HTTP API (xiyue + kayla isolation)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.state.persistence import SqliteStateBackend


def _wrap(prose: str, units: list[dict[str, object]]) -> str:
    payload = {"schema_version": "semantic_ir_v1", "units": units}
    return f"{prose}\n<mr_ir>{json.dumps(payload, ensure_ascii=False)}</mr_ir>"


def _latest_states(db_path: Path) -> dict[str, tuple[int, object]]:
    backend = SqliteStateBackend(db_path)
    try:
        latest: dict[str, tuple[int, object]] = {}
        for row in backend.load_states():
            prev = latest.get(row.dimension)
            if prev is None or row.version > prev[0]:
                latest[row.dimension] = (row.version, row.value)
        return latest
    finally:
        backend.close()


def test_xiyue_and_kayla_are_physically_isolated_end_to_end(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", default_user_id="jason")
    client = TestClient(create_app(pool))

    # 1. Xiyue experiences friction -> anxiety v2 rises & relationship_security drops to 0.42
    b1 = client.post(
        "/v1/turns/begin",
        json={
            "agent_id": "xiyue",
            "message": "不好意思，明天晚上的晚饭我临时加班去不了了。",
            "channel": "weixin",
            "session_id": "s-xiyue",
            "message_id": "m-1",
        },
    )
    assert b1.status_code == 200
    body1 = b1.json()
    assert "<mr_ir>" in body1["prompt_block"]

    c1 = client.post(
        "/v1/turns/commit",
        json={
            "agent_id": "xiyue",
            "interaction_id": body1["interaction_id"],
            "raw_body_response": _wrap(
                "没事，工作要紧，晚饭改天再约。",
                [
                    {
                        "quote": "明天晚上的晚饭我临时加班去不了了",
                        "kind": "commitment",
                        "status": "retracted",
                        "durable": True,
                        "summary": "用户取消明晚晚饭",
                        "relational_signal": {
                            "polarity": "friction",
                            "intensity": "medium",
                            "facet": "reliability",
                        },
                    }
                ],
            ),
        },
    )
    assert c1.status_code == 200
    res1 = c1.json()
    assert res1["ok"] is True
    assert res1["prose"] == "没事，工作要紧，晚饭改天再约。"
    assert res1["affect_deltas"]["agent.affect.anxiety"] > 0
    assert len(res1["durable_units"]) == 1

    # Kayla has not even been created on disk yet
    assert not (tmp_path / "agents" / "kayla").exists()

    # 2. Kayla experiences warmth -> excitement v2 rises & relationship_security rises to 0.85
    b2 = client.post(
        "/v1/turns/begin",
        json={
            "agent_id": "kayla",
            "message": "出差一周终于回来了，这几天一直挺想你的。",
            "channel": "weixin",
            "session_id": "s-kayla",
            "message_id": "m-1",
        },
    )
    assert b2.status_code == 200
    body2 = b2.json()

    c2 = client.post(
        "/v1/turns/commit",
        json={
            "agent_id": "kayla",
            "interaction_id": body2["interaction_id"],
            "raw_body_response": _wrap(
                "欢迎回来呀，这几天我也一直在等你。",
                [
                    {
                        "quote": "这几天一直挺想你的",
                        "kind": "interpersonal",
                        "status": "settled",
                        "durable": False,
                        "summary": "用户表达思念",
                        "relational_signal": {
                            "polarity": "warm",
                            "intensity": "high",
                            "facet": "closeness",
                        },
                    }
                ],
            ),
        },
    )
    assert c2.status_code == 200
    res2 = c2.json()
    assert res2["ok"] is True
    assert res2["prose"] == "欢迎回来呀，这几天我也一直在等你。"
    assert res2["affect_deltas"]["agent.affect.excitement"] > 0

    # 3. Verify physically separate SQLite DBs have completely independent fast + slow states
    xiyue_states = _latest_states(tmp_path / "agents" / "xiyue" / "cognition_state.sqlite")
    kayla_states = _latest_states(tmp_path / "agents" / "kayla" / "cognition_state.sqlite")

    assert xiyue_states["agent.affect.anxiety"][0] == 2
    assert xiyue_states["agent.affect.anxiety"][1] == pytest.approx(0.3634, abs=1e-3)
    assert xiyue_states["agent.longitudinal.relationship_security"][1] == pytest.approx(0.42)

    assert kayla_states["agent.affect.excitement"][0] == 2
    assert kayla_states["agent.affect.excitement"][1] > 0.45
    assert kayla_states["agent.longitudinal.relationship_security"][1] == pytest.approx(0.85)

    health = client.get("/health").json()
    assert health["agents"] == ["kayla", "xiyue"]


def test_invalid_agent_id_rejected_and_bearer_auth_enforced(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents")
    client = TestClient(create_app(pool, bearer_token="secret-token"))

    unauth = client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "hi"})
    assert unauth.status_code == 401

    bad_id = client.post(
        "/v1/turns/begin",
        headers={"Authorization": "Bearer secret-token"},
        json={"agent_id": "../escape", "message": "hi"},
    )
    assert bad_id.status_code == 400


def test_malformed_mr_ir_still_returns_clean_prose_and_abort_works(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents")
    client = TestClient(create_app(pool))

    b = client.post("/v1/turns/begin", json={"agent_id": "xiyue", "message": "hello"}).json()
    c = client.post(
        "/v1/turns/commit",
        json={
            "agent_id": "xiyue",
            "interaction_id": b["interaction_id"],
            "raw_body_response": "正常回复。\n<mr_ir>{broken json</mr_ir>",
        },
    ).json()
    assert c["ok"] is True
    assert c["prose"] == "正常回复。"
    assert c["applied"] is False
    assert c["parse_error"] is not None

    b2 = client.post("/v1/turns/begin", json={"agent_id": "kayla", "message": "hello 2"}).json()
    ab = client.post(
        "/v1/turns/abort",
        json={"agent_id": "kayla", "interaction_id": b2["interaction_id"], "reason": "timeout"},
    ).json()
    assert ab["ok"] is True
